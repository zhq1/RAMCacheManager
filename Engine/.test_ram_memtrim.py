#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""守护内存回收模块回归（M01-M03）。"""
import importlib.util
import os
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))


def load():
    spec = importlib.util.spec_from_file_location("wb_memtrim_test", os.path.join(HERE, ".ram_memtrim.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class MemTrimTests(unittest.TestCase):
    def setUp(self):
        self.m = load()
        self.m.reset()

    def test_m01_interval_throttles_and_returns_zero_inside_window(self):
        calls = []
        with mock.patch.object(self.m.gc, "collect", side_effect=lambda: calls.append("gc")), \
             mock.patch.object(self.m, "_relief_fn", return_value=lambda ptr, n: 4096):
            first = self.m.maybe(now=1000.0, interval=60.0)
            second = self.m.maybe(now=1030.0, interval=60.0)
            third = self.m.maybe(now=1061.0, interval=60.0)
        self.assertEqual(first, 4096)
        self.assertEqual(second, 0)
        self.assertEqual(third, 4096)
        self.assertEqual(calls, ["gc", "gc"])

    def test_m02_unavailable_api_is_noop(self):
        with mock.patch.object(self.m.gc, "collect"):
            self.m._PROBED[0] = True
            self.m._FN = None
            self.assertEqual(self.m.maybe(now=2000.0, interval=0), 0)

    def test_m04_recycle_respects_min_uptime_and_threshold(self):
        m = self.m
        with mock.patch.object(m, "rss_mib", return_value=90.0):
            # 运行不足 MIN_UPTIME 不回收（防刚启动就退出循环）
            m.START = 1000.0
            self.assertFalse(m.should_recycle(80, now=1000.0 + m.MIN_UPTIME - 1))
            self.assertTrue(m.should_recycle(80, now=1000.0 + m.MIN_UPTIME + 1))
            self.assertFalse(m.should_recycle(95, now=1000.0 + m.MIN_UPTIME + 1))
            self.assertFalse(m.should_recycle(0, now=10 ** 9))
        with mock.patch.object(m, "rss_mib", return_value=0.0):
            self.assertFalse(m.should_recycle(80, now=10 ** 9))

    def test_m03_daemons_wire_memtrim_in_loops(self):
        """M03：所有常驻 Python 守护主循环都接入内存回收（防回归漏接）。"""
        for fn in (".ram_coordinator.py", ".ram_apps.py", ".ram_social.py",
                   ".ram_writeback.py", ".ram_write_trace.py", ".ram_hud.py",
                   ".ram_vramfs_daemon.py"):
            with open(os.path.join(HERE, fn), encoding="utf-8") as f:
                src = f.read()
            self.assertIn("_MEMTRIM_MOD", src, fn)
            self.assertIn(".ram_memtrim.py", src, fn)
            if fn != ".ram_vramfs_daemon.py":
                self.assertIn("should_recycle(", src, fn)


if __name__ == "__main__":
    unittest.main(verbosity=2)
