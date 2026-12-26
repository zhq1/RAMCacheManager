#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""崩溃安全当日统计 WAL 回归：S01-S06。"""
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))


def load_mod():
    spec = importlib.util.spec_from_file_location("wb_daily_stats", os.path.join(HERE, ".ram_daily_stats.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class DailyStatsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wb-wal-")
        self.m = load_mod()
        self.m.LOG_DIR = self.tmp
        self.m.WAL = os.path.join(self.tmp, "daily_stats.jsonl")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_s01_record_and_snapshot(self):
        """S01：单行 append + fsync，同日快照可读最后一条。"""
        day = self.m.day_stamp()
        r = self.m.record("vram", {"writes": 10, "bytes_written": 1024}, day=day)
        self.assertTrue(r["ok"])
        self.assertTrue(os.path.exists(self.m.WAL))
        snap = self.m.snapshot(day)
        self.assertEqual(snap["vram"]["writes"], 10)
        self.assertEqual(snap["vram"]["source"], "vram")

    def test_s02_crash_recovery_monotonic_max(self):
        """S02：同日崩溃/重启后，state 与 WAL 取最大值，当日累计不回退。"""
        day = self.m.day_stamp()
        self.m.record("ram_kernel", {"today_r": 500, "today_w": 900}, day=day)
        self.m.record("ram_kernel", {"today_r": 800, "today_w": 1200}, day=day)
        recovered = self.m.merge_max("ram_kernel", {"today_r": 700, "today_w": 1500},
                                     ("today_r", "today_w"), day=day)
        self.assertEqual(recovered["today_r"], 800)
        self.assertEqual(recovered["today_w"], 1500)

    def test_s03_corrupt_tail_ignored(self):
        """S03：崩溃导致的半行/坏行被跳过，不破坏完整快照。"""
        day = self.m.day_stamp()
        self.m.record("vram", {"writes": 42}, day=day)
        with open(self.m.WAL, "a", encoding="utf-8") as f:
            f.write('{"day":"%s","source":"vram","writes":999' % day)
        self.assertEqual(self.m.snapshot(day)["vram"]["writes"], 42)

    def test_s04_day_rotation_and_prune(self):
        """S04：跨天轮转旧 WAL，仅保留当天与前一天。"""
        old = time.time() - 86400  # 前一天需保留
        old_day = self.m.day_stamp(old)
        self.m.record("vram", {"writes": 1}, day=old_day, ts=old)
        self.m.record("vram", {"writes": 2}, day=old_day, ts=old + 1)
        stale = time.time() - 86400 * 5  # 5 天前须清理
        stale_day = self.m.day_stamp(stale)
        stale_path = os.path.join(self.tmp, "daily_stats.%s.jsonl" % stale_day)
        with open(stale_path, "w", encoding="utf-8") as f:
            f.write('{"day":"%s","source":"vram","writes":99}\n' % stale_day)
        today = self.m.day_stamp()
        self.m.record("vram", {"writes": 3}, day=today)
        self.assertEqual(self.m.snapshot(today)["vram"]["writes"], 3)
        self.assertEqual(self.m.snapshot(old_day)["vram"]["writes"], 2)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "daily_stats.%s.jsonl" % old_day)))
        self.assertFalse(os.path.exists(stale_path))

    def test_s05_non_numeric_filtered(self):
        """S05：仅持久化数值型单调计数器，字符串/布尔值忽略。"""
        self.m.record("phys_kernel", {"today_r": 12, "note": "x", "ok": True})
        row = self.m.snapshot()["phys_kernel"]
        self.assertEqual(row["today_r"], 12)
        self.assertNotIn("note", row)
        self.assertNotIn("ok", row)

    def test_s07_short_write_is_retried(self):
        """S07：os.write 短写必须循环补齐，不能留下半行 JSON。"""
        real_write = self.m.os.write
        calls = [0]
        def short_write(fd, data):
            calls[0] += 1
            return real_write(fd, data[:max(1, len(data) // 3)])
        try:
            self.m.os.write = short_write
            r = self.m.record("vram", {"writes": 7})
            self.assertTrue(r["ok"])
            self.assertGreater(calls[0], 1)
            self.assertEqual(self.m.snapshot()["vram"]["writes"], 7)
        finally:
            self.m.os.write = real_write

    def test_s08_wal_compaction_keeps_latest_per_source(self):
        """S08：WAL 超过阈值后压缩为每来源最新一行，恢复值不丢失。"""
        for i in range(50):
            self.m.record("vram", {"writes": i})
            self.m.record("ram_kernel", {"today_r": i * 10})
        self.m.WAL_COMPACT_BYTES = 1024
        self.m.record("vram", {"writes": 50})
        self.assertLess(os.path.getsize(self.m.WAL), 4096)
        self.assertEqual(self.m.snapshot()["vram"]["writes"], 50)
        self.assertEqual(self.m.snapshot()["ram_kernel"]["today_r"], 490)

    def test_s06_multiple_sources_isolated(self):
        """S06：显存/内存盘/物理盘三类来源互不覆盖。"""
        day = self.m.day_stamp()
        self.m.record("vram", {"writes": 5}, day=day)
        self.m.record("ram_kernel", {"today_r": 7}, day=day)
        self.m.record("phys_kernel", {"today_r": 9}, day=day)
        snap = self.m.snapshot(day)
        self.assertEqual(set(snap.keys()), {"vram", "ram_kernel", "phys_kernel"})
        self.assertEqual(snap["phys_kernel"]["today_r"], 9)


if __name__ == "__main__":
    unittest.main(verbosity=2)
