#!/usr/bin/env python3
"""路径守卫回归：死路径识别/自动迁移/备份幂等/干跑/白名单外不动/状态输出（全部隔离临时目录）。"""
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GUARD_PY = os.path.join(ROOT, "Engine", ".ram_path_guard.py")
DEAD = "/Volumes/WB_FakeVol"  # 任何机器都不会挂载的假卷名，保证用例封闭


def load_guard():
    spec = importlib.util.spec_from_file_location("wb_path_guard_test", GUARD_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestPathGuard(unittest.TestCase):
    def setUp(self):
        self.m = load_guard()
        self.tmp = tempfile.TemporaryDirectory()
        base = self.tmp.name
        self.m.HOME = base
        self.m.RAM_HOME = base
        self.m.STATUS_PATH = os.path.join(base, "path_guard.json")
        self.m.GO_ENV_FILE = os.path.join(base, "go_env")
        # 目标"活卷"用非 /Volumes 临时目录（path_alive 对非 /Volumes 恒 True），保证 CI 封闭
        self.vram = os.path.join(base, "vram")
        self.ram = os.path.join(base, "ram")
        os.makedirs(self.vram)
        os.makedirs(self.ram)
        self.m.VRAM_MNT = self.vram
        self.m.RAM_MNT = self.ram
        self._saved_env = {k: os.environ.get(k) for k in ("WB_RAM_GOCACHE",)}
        os.environ.pop("WB_RAM_GOCACHE", None)
        self.rc = os.path.join(base, ".zshrc")

    def tearDown(self):
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def write(self, path, text):
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def read(self, path):
        with open(path, encoding="utf-8") as f:
            return f.read()

    def test_g1_dead_detection_and_auto_flag(self):
        self.write(self.rc,
                   'export GOCACHE="%s/go-build"\n'
                   'MY_CACHE=%s/cache\n'
                   'export GOCACHE="%s/ok"\n'
                   % (DEAD, DEAD, self.vram))
        fnd = self.m.scan([self.rc])
        self.assertEqual({(f["var"], f["lineno"]) for f in fnd},
                         {("GOCACHE", 1), ("MY_CACHE", 2)}, "活路径（第3行）不得报死")
        by_var = {f["var"]: f for f in fnd}
        self.assertTrue(by_var["GOCACHE"]["auto"])
        self.assertFalse(by_var["MY_CACHE"]["auto"], "白名单外变量不得自动迁移")
        fnd2 = self.m.scan([self.write(os.path.join(self.tmp.name, ".zprofile"),
                                       "MY_CACHE=%s/cache\n" % DEAD)])
        self.assertEqual(len(fnd2), 1)
        self.assertEqual(fnd2[0]["var"], "MY_CACHE")
        self.assertFalse(fnd2[0]["auto"], "白名单外变量不得自动迁移")

    def test_g2_fix_rewrites_backup_and_idempotent(self):
        self.write(self.rc, 'export GOCACHE="%s/go-build"\nMY_CACHE=%s/cache\n'
                   % (DEAD, DEAD))
        fnd = self.m.scan([self.rc])
        fixed, skipped, backups = self.m.fix(fnd)
        self.assertEqual(len(fixed), 1)
        self.assertEqual(fixed[0]["new"], os.path.join(self.vram, "gocache-local"))
        self.assertEqual(len(skipped), 1, "MY_CACHE 只报告不改")
        self.assertTrue(backups, "改写前必须有备份")
        content = self.read(self.rc)
        self.assertNotIn('export GOCACHE="%s/go-build"' % DEAD, content,
                         "GOCACHE 死行必须已改写")
        self.assertIn(os.path.join(self.vram, "gocache-local"), content)
        self.assertIn("MY_CACHE=%s/cache" % DEAD, content, "白名单外行必须原样保留")
        self.assertTrue(os.path.isdir(os.path.join(self.vram, "gocache-local")),
                        "目标父目录应自动创建")
        rep = self.m.run_once()
        self.assertEqual(rep["fixed"], [], "修复后必须幂等（零动作）")

    def test_g3_dry_run_never_writes(self):
        text = 'export GOCACHE="%s/go-build"\n' % DEAD
        self.write(self.rc, text)
        rep = self.m.run_once(dry_run=True)
        self.assertEqual(len(rep["fixed"]), 1)
        self.assertEqual(self.read(self.rc), text, "干跑不得改文件")
        self.assertFalse(rep["backups"])
        self.assertFalse(os.path.exists(self.m.STATUS_PATH), "干跑不写状态")

    def test_g4_go_env_file_plain_form(self):
        self.write(self.m.GO_ENV_FILE, "GOCACHE=%s/go-build\n" % DEAD)
        rep = self.m.run_once()
        self.assertEqual(len(rep["fixed"]), 1)
        self.assertIn("GOCACHE=" + os.path.join(self.vram, "gocache-local"),
                      self.read(self.m.GO_ENV_FILE))

    def test_g5_quote_forms_preserve_comment(self):
        self.write(self.rc,
                   "export GOCACHE='%s/a'\n"
                   'GOMODCACHE="%s/mod" # keep comment\n'
                   % (DEAD, DEAD))
        fnd = self.m.scan([self.rc])
        self.assertEqual({f["var"] for f in fnd}, {"GOCACHE", "GOMODCACHE"})
        self.m.fix(fnd)
        lines = self.read(self.rc).splitlines()
        self.assertTrue(lines[0].startswith("export GOCACHE="))
        self.assertTrue(lines[1].startswith("GOMODCACHE="))
        self.assertTrue(lines[1].endswith("# keep comment"), "行尾注释必须保留")

    def test_g6_no_live_target_reports_not_fixes(self):
        self.m.VRAM_MNT = DEAD  # 两个候选卷都不活
        self.m.RAM_MNT = DEAD
        self.write(self.rc, 'export GOCACHE="%s/go-build"\n' % DEAD)
        rep = self.m.run_once()
        self.assertEqual(rep["fixed"], [], "无活目标时绝不能改写")
        self.assertEqual(len(rep["skipped"]), 1)
        self.assertEqual(rep["dead"], rep["skipped"], "报告与跳过必须一致")

    def test_g7_status_json_written(self):
        self.write(self.rc, 'export GOCACHE="%s/go-build"\n' % DEAD)
        self.m.run_once()
        with open(self.m.STATUS_PATH, encoding="utf-8") as f:
            rep = json.load(f)
        self.assertEqual(len(rep["fixed"]), 1)
        self.assertIn("ts", rep)
        self.assertTrue(rep["scanned"])

    def test_g8_fallback_migration_triggers_apps_cleanup(self):
        """G8：显存离线 → GOCACHE 迁到内存盘回退目标时，立即触发回退清理；干跑/非回退不触发。"""
        self.m.VRAM_MNT = DEAD  # 显存卷离线
        ram = os.path.join(self.tmp.name, "ram")
        os.makedirs(ram, exist_ok=True)
        self.m.RAM_MNT = ram
        cb = mock.Mock(return_value={"go-build": {"deleted_files": 2}})
        self.write(self.rc, 'export GOCACHE="%s/go-build"\n' % DEAD)
        rep = self.m.run_once(apps_clean=cb)
        self.assertEqual(cb.call_count, 1, "迁到内存盘回退目标后应立刻收紧清理")
        self.assertEqual(rep["fallback_clean"], cb.return_value)
        self.assertIn(os.path.join(ram, "Dev", "go-build"), rep["fixed"][0]["new"])
        # 幂等复跑不再触发
        rep2 = self.m.run_once(apps_clean=cb)
        self.assertEqual(cb.call_count, 1)
        self.assertNotIn("fallback_clean", rep2)
        # 干跑不触发
        self.write(self.rc, 'export GOCACHE="%s/go-build"\n' % DEAD)
        self.m.run_once(dry_run=True, apps_clean=cb)
        self.assertEqual(cb.call_count, 1, "干跑不得触发真实清理")


if __name__ == "__main__":
    unittest.main(verbosity=2)
