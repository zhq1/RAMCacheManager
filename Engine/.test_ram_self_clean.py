#!/usr/bin/env python3
"""自产磁盘残留清理回归：S01-S06（旧日志/临时/锁/__resize/符号链接/干跑）。"""
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, ".ram_self_clean.py")


class SelfCleanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wb-selfclean-")
        self.ram = os.path.join(self.tmp, "RAMCacheManager")
        for sub in ("logs", "日志", "调试日志", "Partitions"):
            os.makedirs(os.path.join(self.ram, sub), exist_ok=True)
        self.now = time.time()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _mk(self, rel, age_sec, body="x", mode="file"):
        p = os.path.join(self.ram, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        if mode == "dir":
            os.makedirs(p, exist_ok=True)
        else:
            with open(p, "w", encoding="utf-8") as f:
                f.write(body)
        os.utime(p, (self.now - age_sec, self.now - age_sec))
        return p

    def _run(self, *args):
        env = dict(os.environ, HOME=self.tmp, WB_RAM_HOME=self.ram)
        r = subprocess.run([sys.executable, "-B", SCRIPT] + list(args),
                           env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_s01_logs_and_root_tmp_cleanup(self):
        old_log = self._mk("logs/old.log", 5 * 86400)
        fresh_log = self._mk("logs/fresh.log", 60)
        root_tmp = self._mk("partition_index.json.tmp", 7200)
        root_compact = self._mk("daily_stats.jsonl.compact.999", 7200)
        root_fresh_tmp = self._mk("fresh.tmp.1", 120)
        protected = self._mk("settings.json", 9 * 86400, "{}")
        state = self._mk("partition_index.json", 9 * 86400, "{}")
        out = self._run("--run")
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["deleted"], 3, out)
        self.assertFalse(os.path.exists(old_log))
        self.assertFalse(os.path.exists(root_tmp))
        self.assertFalse(os.path.exists(root_compact))
        self.assertTrue(os.path.exists(fresh_log))
        self.assertTrue(os.path.exists(root_fresh_tmp))
        self.assertTrue(os.path.exists(protected), "protected config must not be deleted")
        self.assertTrue(os.path.exists(state), "partition index must not be deleted")
        by = out["by_dir"]
        self.assertIn("root", by)
        self.assertIn("logs", by)

    def test_s02_lock_cleanup_only_when_unheld(self):
        stale_free = self._mk("日志/old.lock", 3 * 86400, "")
        stale_root = self._mk("legacy.lock", 3 * 86400, "")
        fresh_lock = self._mk("日志/fresh.lock", 60, "")
        held = self._mk("日志/held.lock", 3 * 86400, "")
        f = open(held, "a+")
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            out = self._run("--run")
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            f.close()
        self.assertTrue(out["ok"], out)
        self.assertFalse(os.path.exists(stale_free))
        self.assertFalse(os.path.exists(stale_root))
        self.assertTrue(os.path.exists(fresh_lock))
        self.assertTrue(os.path.exists(held), "flock 持有的锁不得删除")

    def test_s03_resize_dirs_only_old_unmounted(self):
        old_resize = self._mk("Partitions/system__resize", 7200, mode="dir")
        fresh_resize = self._mk("Partitions/dev__resize", 60, mode="dir")
        normal = self._mk("Partitions/qq", 30 * 86400, mode="dir")
        normal_file = self._mk("Partitions/notdir__resize", 7200, "data")
        out = self._run("--run")
        self.assertTrue(out["ok"], out)
        self.assertFalse(os.path.exists(old_resize))
        self.assertTrue(os.path.exists(fresh_resize), "新目录不得删除")
        self.assertTrue(os.path.exists(normal), "正常分卷目录不得删除")
        self.assertTrue(os.path.exists(normal_file), "同名普通文件不属于 __resize 目录，不得删除")

    def test_s04_symlink_escape_never_deleted(self):
        outside = os.path.join(self.tmp, "user-data.txt")
        with open(outside, "w", encoding="utf-8") as f:
            f.write("KEEP")
        link = os.path.join(self.ram, "evil.tmp.1")
        os.symlink(outside, link)
        old = time.time() - 9 * 86400
        os.utime(link, (old, old), follow_symlinks=False)
        out = self._run("--run")
        self.assertTrue(out["ok"], out)
        self.assertTrue(os.path.lexists(link), "库存内符号链接不得被清理")
        self.assertTrue(os.path.exists(outside))
        with open(outside, encoding="utf-8") as f:
            self.assertEqual(f.read(), "KEEP")

    def test_s05_dry_run_and_status_do_not_modify(self):
        old_tmp = self._mk("x.tmp.1", 7200)
        old_resize = self._mk("Partitions/dev__resize", 7200, mode="dir")
        st = self._run("--status")
        self.assertTrue(st["ok"], st)
        self.assertEqual(st["by_dir"]["root"]["picked"], 1)
        self.assertEqual(st["by_dir"]["Partitions"]["picked"], 1)
        dry = self._run("--dry-run")
        self.assertTrue(dry["dry_run"], dry)
        self.assertEqual(dry["deleted"], 0, dry)
        self.assertGreaterEqual(dry["by_dir"]["root"]["picked"], 1)
        self.assertTrue(os.path.exists(old_tmp))
        self.assertTrue(os.path.exists(old_resize))

    def test_s06_clean_runtime_no_candidates_for_protected_only_tree(self):
        self._mk("settings.json", 9 * 86400, "{}")
        self._mk("projects.json", 9 * 86400, "{}")
        self._mk("logs/today.log", 30)
        out = self._run("--run")
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["deleted"], 0, out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
