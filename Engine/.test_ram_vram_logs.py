#!/usr/bin/env python3
"""高频日志 → 显存卷（.ram_vram_logs.py）单元测试。"""
import importlib.util
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("wb_vram_logs", os.path.join(HERE, ".ram_vram_logs.py"))
VL = importlib.util.module_from_spec(spec)
spec.loader.exec_module(VL)


class VramLogsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wb_vlog_", dir="/tmp")
        self.old = {k: os.environ.get(k) for k in (
            "HOME", "WB_RAM_HOME", "WB_VRAM_MNT", "WB_RAM_VOLATILE_MNT",
            "WB_VRAM_LOGS_ROOT", "WB_VRAM_LOGS_STATE", "WB_VRAM_LOGS_LOG",
            "WB_VRAM_LOGS_TEST", "WB_RAM_SETTINGS")}
        self.home = os.path.join(self.tmp, "home")
        self.ram_home = os.path.join(self.tmp, "ramhome")
        self.vram = os.path.join(self.tmp, "vram")
        self.volatile = os.path.join(self.ram_home, "WBVolatileLogs")
        for d in (self.home, self.ram_home, self.vram, self.volatile,
                  os.path.join(self.ram_home, "logs"), os.path.join(self.ram_home, "日志")):
            os.makedirs(d, exist_ok=True)
        os.environ.update({
            "HOME": self.home, "WB_RAM_HOME": self.ram_home,
            "WB_VRAM_MNT": self.vram, "WB_RAM_VOLATILE_MNT": self.volatile,
            "WB_VRAM_LOGS_STATE": os.path.join(self.ram_home, "logs", "vram_logs.json"),
            "WB_VRAM_LOGS_LOG": os.path.join(self.ram_home, "logs", "vram_logs.log"),
            "WB_VRAM_LOGS_TEST": "1",
        })
        os.environ.pop("WB_VRAM_LOGS_ROOT", None)
        self.logs = os.path.join(self.home, ".app", "logs")
        os.makedirs(os.path.join(self.logs, "sub"), exist_ok=True)
        with open(os.path.join(self.logs, "daemon.log"), "w", encoding="utf-8") as f:
            f.write("x" * 4096)
        with open(os.path.join(self.logs, "sub", "a.log"), "w", encoding="utf-8") as f:
            f.write("y" * 2048)
        self._settings({"f1ce1e55025": {"enabled": True, "name": "logs", "title": "应用日志",
                               "path": self.logs, "policy": "cache", "app": "App"}})
        self._io_stats({"app:user_auto_f1ce1e55025": {"w": 500 * 1048576, "r": 100}})

    def tearDown(self):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _settings(self, user_folders):
        with open(os.path.join(self.ram_home, "settings.json"), "w", encoding="utf-8") as f:
            json.dump({"user_folders": user_folders, "pending_links": {}}, f)

    def _io_stats(self, stats):
        day = "2026-12-31"
        with open(os.path.join(self.ram_home, "日志", "ram_io_stats.json"), "w", encoding="utf-8") as f:
            json.dump({"days": {day: stats}}, f)

    def test_l01_discover_high_write_log_only(self):
        other = os.path.join(self.home, ".app", "cache")
        os.makedirs(other, exist_ok=True)
        with open(os.path.join(self.ram_home, "settings.json"), encoding="utf-8") as f:
            uf = json.load(f)["user_folders"]
        uf["f2cache12"] = {"enabled": True, "name": "cache", "title": "cache", "path": other, "policy": "cache"}
        uf["f3lowlogs"] = {"enabled": True, "name": "logs2", "title": "低写日志", "path": os.path.join(self.home, "lowlogs"), "policy": "cache"}
        os.makedirs(os.path.join(self.home, "lowlogs"), exist_ok=True)
        self._settings(uf)
        self._io_stats({"app:user_auto_f1ce1e55025": {"w": 500 * 1048576},
                        "app:user_auto_f2cache12": {"w": 900 * 1048576},
                        "app:user_auto_f3lowlogs": {"w": 1024}})
        ts = VL.discover_log_targets()
        keys = [t["key"] for t in ts]
        self.assertIn("user_auto_f1ce1e55025", keys)
        self.assertNotIn("user_auto_f2cache12", keys, "非日志目录即使高写也不纳入")
        self.assertNotIn("user_auto_f3lowlogs", keys, "低于写量阈值不纳入")

    def test_l02_migrate_to_vram_and_deferred_cleanup(self):
        rep = VL.tick(now=1000.0)
        self.assertEqual(len(rep["migrated"]), 1, rep)
        self.assertTrue(os.path.islink(self.logs))
        dest = os.readlink(self.logs)
        self.assertTrue(dest.startswith(os.path.realpath(os.path.join(self.vram, "_logs"))))
        self.assertTrue(os.path.isfile(os.path.join(dest, "daemon.log")))
        self.assertTrue(os.path.isfile(os.path.join(dest, "sub", "a.log")))
        # 本次源为真实目录，旧目录备份在 logs.wb_vlog_bak
        bak = self.logs + ".wb_vlog_bak"
        self.assertTrue(os.path.isdir(bak), "旧目录应延迟清理，不立即删除")
        # 宽限期内不删
        rep2 = VL.tick(now=1010.0)
        self.assertTrue(os.path.isdir(bak))
        # 超过宽限期且无句柄 → 删除旧目录
        rep3 = VL.tick(now=1100.0)
        self.assertFalse(os.path.exists(bak), rep3)
        self.assertEqual(len(rep3.get("cleanup") or []), 1, rep3)
        rep4 = VL.tick(now=1110.0)
        self.assertFalse(rep4.get("cleanup"), "旧目录清理完成后 cleanup 应为空")

    def test_l03_vram_unavailable_keeps_source(self):
        os.environ["WB_VRAM_MNT"] = os.path.join(self.tmp, "no_vram")
        rep = VL.tick(now=1000.0)
        self.assertEqual(rep["migrated"], [])
        self.assertFalse(os.path.islink(self.logs))
        self.assertTrue(rep["skipped"])

    def test_l04_idempotent_after_linked(self):
        VL.tick(now=1000.0)
        rep = VL.tick(now=1010.0)
        self.assertEqual(rep["migrated"], [])
        self.assertEqual(rep["already"], 1, rep)

    def test_l05_ram_apps_recognizes_vram_log_link(self):
        VL.tick(now=1000.0)
        spec2 = importlib.util.spec_from_file_location("wb_apps_vlog_test", os.path.join(HERE, ".ram_apps.py"))
        A = importlib.util.module_from_spec(spec2)
        spec2.loader.exec_module(A)
        try:
            ts = A._user_folder_targets([])
            self.assertEqual(len(ts), 1)
            t = ts[0]
            self.assertTrue(t.get("vram_logs"), t)
            self.assertTrue(t.get("volatile_volume"), t)
            self.assertEqual(os.path.realpath(t["ram"]), os.path.realpath(os.readlink(self.logs)))
        finally:
            pass


    def test_l06_self_logs_symlink_to_vram_and_rotation_relinks(self):
        """管理器自身 .log 迁显存：写入经软链直落显存，轮转替换软链后自动重链，状态 json 不动。"""
        d = os.path.join(self.ram_home, "日志")
        applog = os.path.join(d, "ram_apps.log")
        with open(applog, "w", encoding="utf-8") as f:
            f.write("old-line\n" * 100)
        statejson = os.path.join(d, "ram_social.state")
        with open(statejson, "w", encoding="utf-8") as f:
            f.write("{}")
        daily = os.path.join(d, "daily_stats.jsonl")
        with open(daily, "w", encoding="utf-8") as f:
            f.write("{}\n")
        rep = VL.tick(now=1000.0)
        sl = rep.get("self_logs") or {}
        self.assertEqual(len(sl.get("linked") or []), 1, rep)
        self.assertTrue(os.path.islink(applog))
        dest = os.readlink(applog)
        real_root = os.path.realpath(os.path.join(self.vram, "_logs"))
        self.assertEqual(os.path.abspath(dest),
                         os.path.join(real_root, "ramcache_manager", "ram_apps.log"))
        with open(dest, encoding="utf-8") as f:
            self.assertIn("old-line", f.read())
        self.assertFalse(os.path.islink(statejson), "状态 json 不得软链到显存")
        self.assertFalse(os.path.islink(daily), "daily_stats.jsonl 仍在实盘")
        with open(applog, "a", encoding="utf-8") as f:
            f.write("new-line\n")
        with open(dest, encoding="utf-8") as f:
            self.assertIn("new-line", f.read())
        rep2 = VL.tick(now=1010.0)
        self.assertEqual((rep2.get("self_logs") or {}).get("already"), 1, rep2.get("self_logs"))
        # 模拟日志轮转 os.replace(tmp, LOG)：软链被替换成新的本地文件
        tmp = applog + ".wb_rotate_tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("rotated-line\n")
        os.replace(tmp, applog)
        self.assertFalse(os.path.islink(applog))
        rep3 = VL.tick(now=1020.0)
        self.assertTrue(os.path.islink(applog), rep3)
        with open(os.path.realpath(applog), encoding="utf-8") as f:
            self.assertIn("rotated-line", f.read())

    def test_l07_social_appdata_log_migrates_to_vram(self):
        """社交应用内存卷 <mount>/appdata/log 迁显存日志：目录软链 + 旧目录延迟清理。"""
        mount = os.path.join(self.tmp, "wx_mount")
        src = os.path.join(mount, "appdata", "log")
        os.makedirs(os.path.join(src, "radium"), exist_ok=True)
        with open(os.path.join(src, "mm_1.xlog"), "w", encoding="utf-8") as f:
            f.write("L" * 4096)
        with open(os.path.join(src, "radium", "r.log"), "w", encoding="utf-8") as f:
            f.write("R" * 512)
        roots = [{"key": "wechat-test", "mount": mount, "src": src}]
        with mock.patch.object(VL, "_social_log_roots", lambda: roots):
            ts = VL.discover_log_targets()
            keys = [t["key"] for t in ts]
            self.assertIn("social_wechat-test_appdata_log", keys)
            rep = VL.tick(now=1000.0)
        self.assertTrue(os.path.islink(src), rep)
        dest = os.readlink(src)
        self.assertTrue(dest.endswith("social_wechat-test_appdata_log"), dest)
        self.assertTrue(os.path.isfile(os.path.join(dest, "mm_1.xlog")))
        self.assertTrue(os.path.isfile(os.path.join(dest, "radium", "r.log")))
        bak = src + ".wb_vlog_bak"
        self.assertTrue(os.path.isdir(bak))
        with mock.patch.object(VL, "_social_log_roots", lambda: roots):
            rep2 = VL.tick(now=1100.0)
        self.assertFalse(os.path.exists(bak), rep2)
        cleaned = [c.get("path") for c in (rep2.get("cleanup") or [])]
        self.assertIn(bak, cleaned, rep2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
