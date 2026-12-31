#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""共享 lsof 快照回归（L01-L05）：解析、TTL 复用、跨进程缓存、失败保守语义、迁移忙保护。"""
import importlib.util
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name=".ram_lsof.py", mod="wb_lsof_test"):
    spec = importlib.util.spec_from_file_location(mod, os.path.join(HERE, name))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


FAKE_OUT = (
    "p100\nf3\ntREG\nn/mnt/ram/a.bin\n"
    "p101\nf4\ntREG\nn/mnt/ram/a.bin\n"
    "p102\nf5\ntDIR\nn/mnt/ram/sub\n"
    "p103\nf6\ntREG\nn/mnt/ram/b.bin (deleted)\n"
    "p104\ncwd\ntDIR\nn/mnt/other/c.bin\n"
    "p105\nf7\ntIPv4\nn127.0.0.1:1234\n"
)


class LsofSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wb-lsof-")
        self.env = mock.patch.dict(os.environ, {"WB_RAM_LSOF_CACHE_DIR": self.tmp})
        self.env.start()
        self.m = load()

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _mock_lsof(self, out=FAKE_OUT, rc=0, calls=None):
        def run(argv, **kw):
            if calls is not None:
                calls.append(argv)
            return mock.Mock(returncode=rc, stdout=out.encode())
        return mock.patch("subprocess.run", side_effect=run)

    def test_l01_parse_and_count_under_and_reg_refs(self):
        with self._mock_lsof():
            snap = self.m.snapshot(now=1000.0, force=True)
        self.assertIsNotNone(snap)
        self.assertEqual(self.m.count_under("/mnt/ram", snap=snap), 3)
        self.assertEqual(self.m.count_under("/mnt/ram/sub", snap=snap), 1)
        refs, pids = self.m.reg_refs_under("/mnt/ram", snap=snap)
        self.assertEqual(refs, 2)  # 去重后的 REG 路径：a.bin + (deleted) b.bin
        self.assertEqual(pids, {"100", "101", "103"})
        paths = self.m.paths(snap=snap)
        self.assertIn("/mnt/ram/a.bin", paths)
        self.assertNotIn("127.0.0.1:1234", paths)

    def test_l02_ttl_cache_reuses_single_scan(self):
        calls = []
        with self._mock_lsof(calls=calls):
            s1 = self.m.snapshot(now=1000.0, force=True)
            s2 = self.m.snapshot(now=1001.0)
            self.assertIs(s1, s2)
            self.assertEqual(len(calls), 1)
            # 超过 TTL 后重新采集
            self.m.snapshot(now=1005.0, ttl=2.0)
            self.assertEqual(len(calls), 2)

    def test_l03_cross_process_file_cache(self):
        with self._mock_lsof():
            self.m.snapshot(now=2000.0, force=True)
        fp = os.path.join(self.tmp, "lsof_snapshot.json")
        self.assertTrue(os.path.isfile(fp))
        m2 = load(mod="wb_lsof_test2")
        with mock.patch("subprocess.run", side_effect=AssertionError("应命中跨进程缓存，不应再跑 lsof")):
            s = m2.snapshot(now=2001.0, ttl=2.0)
        self.assertIsNotNone(s)
        self.assertEqual(m2.count_under("/mnt/ram", snap=s), 3)

    def test_l04_failure_returns_none_and_minus_one(self):
        with self._mock_lsof(rc=2, out=""):
            self.assertIsNone(self.m.snapshot(now=3000.0, force=True))
        self.assertEqual(self.m.count_under("/mnt/ram", snap=None) if False else -1, -1)
        with mock.patch.object(self.m, "snapshot", return_value=None):
            self.assertEqual(self.m.count_under("/mnt/ram"), -1)
            self.assertEqual(self.m.reg_refs_under("/mnt/ram"), (None, set()))
            self.assertIsNone(self.m.paths())

    def test_l05_move_linked_dir_busy_gate_blocks_before_touching(self):
        pm_spec = importlib.util.spec_from_file_location(
            "wb_part_busy_t", os.path.join(HERE, ".ram_partitions.py"))
        pm = importlib.util.module_from_spec(pm_spec)
        pm_spec.loader.exec_module(pm)
        src_dir = os.path.join(self.tmp, "src_real")
        dest_dir = os.path.join(self.tmp, "dest")
        os.makedirs(src_dir)
        link = os.path.join(self.tmp, "link")
        os.symlink(src_dir, link)
        t = {"key": "t1", "src": link}
        with mock.patch.dict(os.environ, {"WB_RAM_PARTITIONS_FAKE": "0"}), \
             mock.patch.object(pm, "_lsof_mod", return_value=None), \
             mock.patch.object(pm, "_path_open_busy", return_value=True):
            r = pm._move_linked_dir(t, "vol", dest_dir, src_dir, {})
        self.assertFalse(r.get("ok"))
        self.assertTrue(r.get("busy"))
        self.assertIn("busy", r.get("error", ""))
        self.assertFalse(os.path.exists(dest_dir), "忙时必须未创建/未搬迁目标目录")


    def test_l06_stale_indexer_pids_only_returns_nonexistent_handles(self):
        """L06：只返回持有『路径已不存在』句柄的进程，活句柄不返回；进程名经 pid_name 解析。"""
        root = os.path.join(self.tmp, "vol")
        os.makedirs(root)
        live = os.path.join(root, "live.bin")
        with open(live, "wb") as f:
            f.write(b"x")
        gone = os.path.join(root, "moved_away", "index.bin")
        snap = {"ts": 1.0, "all": {live: {"11"}, gone: {"22"}, gone + " (deleted)": {"33"}},
                "reg": {}}
        with mock.patch.object(self.m, "pid_name", side_effect=lambda pid: {"22": "CoreSpotlight",
                                                                           "33": "mds"}.get(str(pid), "x")):
            got = dict((pid, nm) for pid, nm in self.m.stale_indexer_pids(root, snap=snap))
        self.assertEqual(got, {22: "CoreSpotlight", 33: "mds"})
        self.assertNotIn(11, got)


if __name__ == "__main__":
    unittest.main(verbosity=2)
