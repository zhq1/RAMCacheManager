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


    def test_s09_snapshot_incremental_cache_and_partial_tail(self):
        """S09：快照增量缓存仅解析新增字节；半行尾等待换行补齐后再计入；重写/替换自动全量重建。"""
        day = self.m.day_stamp()
        self.m.record("ram_kernel", {"today_r": 100, "today_w": 10}, day=day)
        self.assertEqual(self.m.snapshot(day)["ram_kernel"]["today_r"], 100)
        # 命中缓存（同 inode/size/mtime）
        self.assertEqual(self.m.snapshot(day)["ram_kernel"]["today_r"], 100)
        # 追加新行 → 增量解析
        self.m.record("ram_kernel", {"today_r": 200, "today_w": 20}, day=day)
        self.assertEqual(self.m.snapshot(day)["ram_kernel"]["today_r"], 200)
        # 半行尾：不推进到半行，补齐后能读到
        with open(self.m.WAL, "ab") as f:
            f.write(b'{"day":"%s","source":"ram_kernel","today_r":30' % day.encode())
        self.assertEqual(self.m.snapshot(day)["ram_kernel"]["today_r"], 200)
        with open(self.m.WAL, "ab") as f:
            f.write(b'0,"today_w":30,"ts":9999999999}\n')
        self.assertEqual(self.m.snapshot(day)["ram_kernel"]["today_r"], 300)
        # 原子替换（inode 变化）→ 全量重建
        tmp = self.m.WAL + ".swap"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write('{"day":"%s","source":"ram_kernel","today_r":42,"today_w":4,"ts":2}\n' % day)
        os.replace(tmp, self.m.WAL)
        self.assertEqual(self.m.snapshot(day)["ram_kernel"]["today_r"], 42)

    def test_s10_record_fsync_throttled(self):
        """S10：高频 record 按最短间隔节流 fsync，仍保持每行完整写入并可读。"""
        calls = [0]
        real_fsync = self.m.os.fsync
        try:
            def counting(fd):
                calls[0] += 1
                return real_fsync(fd)
            self.m.os.fsync = counting
            self.m._LAST_SYNC["ts"] = 0.0
            self.m.FSYNC_MIN_INTERVAL = 3600.0
            for i in range(5):
                r = self.m.record("ram_kernel", {"today_r": i})
                self.assertTrue(r["ok"])
            self.assertLessEqual(calls[0], 1, "同窗口内不应每次都 fsync")
            self.assertEqual(self.m.snapshot()["ram_kernel"]["today_r"], 4)
        finally:
            self.m.os.fsync = real_fsync

    def test_s11_snapshot_cache_not_leaking_prev_day(self):
        """S11：同一 WAL 文件跨 0 点（day 参数变化）时，snapshot 不得携带前一日计数。

        生产场景：23:59 snapshot(昨天) 填充缓存；00:00 后 snapshot(今天) 读同一
        文件（尚未轮转）。缓存若不带 day 会残留昨天 ram_kernel 计数，
        导致 kernel_sample 跨日归零被 merge_max 顶回（今日累计带昨天旧账）。
        """
        real_day_stamp = self.m.day_stamp
        yday = "2026-12-31"
        tday = "2027-01-01"
        try:
            self.m.day_stamp = lambda ts=None: yday  # 冻结在"昨天"：record/snapshot 都落到当前 WAL 文件
            self.m.record("ram_kernel", {"today_r": 100, "today_w": 900}, day=yday, ts=1700000000)
            snap_y = self.m.snapshot(yday)
            self.assertEqual(snap_y["ram_kernel"]["today_w"], 900)
            self.m.day_stamp = lambda ts=None: tday  # 跨过 0 点，WAL 文件尚未轮转
            snap_t = self.m.snapshot(tday)
            self.assertNotIn("ram_kernel", snap_t,
                             "跨日后同一文件的 snapshot 不得返回前一日来源计数")
        finally:
            self.m.day_stamp = real_day_stamp

    def test_s12_merge_max_rejects_other_day_records(self):
        """S12：merge_max 仅采纳 day 与目标日一致的记录（防御层）。"""
        real_day_stamp = self.m.day_stamp
        try:
            self.m.day_stamp = lambda ts=None: "2026-12-31"
            self.m.record("ram_kernel", {"today_r": 100, "today_w": 900}, day="2026-12-31", ts=1700000000)
        finally:
            self.m.day_stamp = real_day_stamp
        merged = self.m.merge_max("ram_kernel", {"today_r": 0, "today_w": 0},
                                  ("today_r", "today_w"), day="2027-01-01")
        self.assertEqual(merged["today_r"], 0)
        self.assertEqual(merged["today_w"], 0)

    def test_s13_kernel_sample_resets_at_midnight(self):
        """S13：跨 0 点首个采样必须从 0 开始累计，不把昨日旧账顶回今日。

        完整复现生产：STATE/runtime/WAL 均为"昨天"数据（同文件缓存已预热），
        新一天首次 kernel_sample（设备计数无新增）→ 今日必须为 0；
        设备新增写入后按增量累计。
        """
        import os as _os  # noqa: F401（保持与其它用例一致的局部导入风格）
        base = tempfile.mkdtemp(prefix="wb-wal-s13-")
        old_fb = os.environ.get("WB_RAM_DAILY_WAL")
        try:
            logs = os.path.join(base, "logs")
            rt_dir = os.path.join(base, "runtime")
            os.makedirs(logs)
            os.makedirs(rt_dir)
            spec = importlib.util.spec_from_file_location("wb_io_s13", os.path.join(HERE, ".ram_io.py"))
            io = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(io)
            io.STATE = os.path.join(logs, "ram_io_stats.json")
            io.KERNEL_RUNTIME = os.path.join(rt_dir, "ram_io_kernel.json")
            os.environ["WB_RAM_IO_RUNTIME_FALLBACK_DIR"] = rt_dir
            os.environ["WB_RAM_DAILY_WAL"] = os.path.join(logs, "daily_stats.jsonl")

            now_y = time.time() - 86400
            now_t = time.time()
            day_y = time.strftime("%F", time.localtime(now_y))
            day_t = time.strftime("%F", time.localtime(now_t))
            self.assertNotEqual(day_y, day_t, "测试需要跨日时间差")

            with open(io.STATE, "w", encoding="utf-8") as f:
                json.dump({"kernel": {"day": day_y, "today_r": 50 << 20, "today_w": 100 << 20,
                                      "devices": {"0xA": [50 << 20, 100 << 20]}, "ts": now_y}}, f)
            with open(io.KERNEL_RUNTIME, "w", encoding="utf-8") as f:
                json.dump({"day": day_y, "today_read_mib": 50.0, "today_write_mib": 100.0,
                           "read_rate_mibps": 0, "write_rate_mibps": 0,
                           "devices": {"0xA": [50 << 20, 100 << 20]},
                           "ts": now_y, "source": "ioreg-kernel"}, f)
            # 冻结 day_stamp=昨天，把昨天记录写进当前 WAL 文件并预热缓存（复现生产同文件跨日）
            wal_mod = io._wal()
            real_day_stamp = wal_mod.day_stamp
            wal_mod.day_stamp = lambda ts=None: day_y
            wal_mod.record("ram_kernel", {"today_r": 50 << 20, "today_w": 100 << 20},
                           day=day_y, ts=now_y)
            wal_mod.snapshot(day_y)
            wal_mod.day_stamp = real_day_stamp

            raw = ('+-o IOBlockStorageDriver  <class IOBlockStorageDriver, id 0x1>\n'
                   '  {\n    "Stats": {\n'
                   '      "Bytes (Read)"=52428800,\n'
                   '      "Bytes (Write)"=104857600\n    }\n  }\n'
                   '    +-o Apple 读/写 Media  <class IOMedia, id 0xA>\n'
                   '      {\n        "Bytes (Read)"=52428800,\n'
                   '        "Bytes (Write)"=104857600\n      }\n')
            r = io.kernel_sample(now=now_t, raw=raw)
            self.assertEqual(r.get("today_write_mib"), 0.0,
                             "跨 0 点首个采样不得携带昨日旧账")
            self.assertEqual(r.get("today_read_mib"), 0.0)
            # 设备新增 2MiB 写入 → 今日按增量累计（替换块内全部计数，含 Stats 段）
            raw2 = raw.replace("104857600", "106954752")
            r2 = io.kernel_sample(now=now_t + 16, raw=raw2)
            self.assertGreater(r2.get("today_write_mib") or 0, 1.5)
            self.assertLess(r2.get("today_write_mib") or 0, 2.5)

            # S14 关联：ioreg 空输出（失败）不得清空设备基线 → 下一轮全额重计
            io.kernel_sample(now=now_t + 32, raw="")  # 空输出：应沿用基线
            r3 = io.kernel_sample(now=now_t + 48, raw=raw2)
            self.assertLess(r3.get("today_write_mib") or 0, 3.0,
                            "ioreg 空输出后下一轮不得把全部设备按累计值全额重计")
        finally:
            if old_fb is None:
                os.environ.pop("WB_RAM_DAILY_WAL", None)
            else:
                os.environ["WB_RAM_DAILY_WAL"] = old_fb
            shutil.rmtree(base, ignore_errors=True)

    def test_s15_truncated_ioreg_output_defense(self):
        """S15：ioreg 截断输出（设备表骤减）单轮沿用基线不重计，连续 TRUNCATED_ROUNDS 轮后自愈接受新基线。"""
        base = tempfile.mkdtemp(prefix="wb-wal-s15-")
        old_fb = os.environ.get("WB_RAM_DAILY_WAL")
        try:
            logs = os.path.join(base, "logs")
            rt_dir = os.path.join(base, "runtime")
            os.makedirs(logs)
            os.makedirs(rt_dir)
            spec = importlib.util.spec_from_file_location("wb_io_s15", os.path.join(HERE, ".ram_io.py"))
            io = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(io)
            io.STATE = os.path.join(logs, "ram_io_stats.json")
            io.KERNEL_RUNTIME = os.path.join(rt_dir, "ram_io_kernel.json")
            os.environ["WB_RAM_IO_RUNTIME_FALLBACK_DIR"] = rt_dir
            os.environ["WB_RAM_DAILY_WAL"] = os.path.join(logs, "daily_stats.jsonl")

            now0 = time.time()
            day = time.strftime("%F", time.localtime(now0))
            # 首轮：2 台内存盘设备各 100MiB 累计 → 无基线时今日从 0 起步（不计 boot 级累计），仅建立基线
            # 构造与真实 ioreg 一致的可解析块（仅 IOMedia 计数，无干扰段）
            raw_full = (
                '+-o IOBlockStorageDriver  <class IOBlockStorageDriver, id 0x1>\n'
                '    +-o Apple 读/写 Media  <class IOMedia, id 0xA>\n'
                '      {\n        "Bytes (Read)"=0,\n        "Bytes (Write)"=104857600\n      }\n'
                '+-o IOBlockStorageDriver  <class IOBlockStorageDriver, id 0x2>\n'
                '    +-o Apple 读/写 Media  <class IOMedia, id 0xB>\n'
                '      {\n        "Bytes (Read)"=0,\n        "Bytes (Write)"=104857600\n      }\n')
            io.kernel_sample(force_persist=True, now=now0, raw=raw_full)
            st = json.load(open(io.STATE, encoding="utf-8"))
            self.assertEqual(len(st["kernel"]["devices"]), 2)
            self.assertEqual(st["kernel"]["today_w"], 0)
            # 第二轮：两设备各 +1MiB → 正常差分 +2MiB
            raw_rec = raw_full.replace("104857600", "105906176")
            io.kernel_sample(force_persist=True, now=now0 + 4, raw=raw_rec)
            st = json.load(open(io.STATE, encoding="utf-8"))
            self.assertAlmostEqual(st["kernel"]["today_w"] / 1048576, 2.0, delta=0.1)

            # 单次截断：只有 0xA 且计数 +8MiB（0xB 消失）→ 沿用基线，差分为 0
            raw_trunc = raw_full.split('+-o IOBlockStorageDriver  <class IOBlockStorageDriver, id 0x2>')[0] \
                .replace("104857600", "113246208")
            io.kernel_sample(force_persist=True, now=now0 + 8, raw=raw_trunc)
            st = json.load(open(io.STATE, encoding="utf-8"))
            self.assertEqual(st["kernel"]["truncated_rounds"], 1)
            self.assertEqual(len(st["kernel"]["devices"]), 2, "截断轮应沿用 2 设备基线")
            self.assertAlmostEqual(st["kernel"]["today_w"] / 1048576, 2.0, delta=0.1,
                                   msg="截断轮差分应为 0")

            # 恢复完整输出（两设备各 +1MiB）→ 正常差分，不全额重计 0xB
            raw_rec2 = raw_full.replace("104857600", "106954752")
            io.kernel_sample(force_persist=True, now=now0 + 12, raw=raw_rec2)
            st = json.load(open(io.STATE, encoding="utf-8"))
            self.assertAlmostEqual(st["kernel"]["today_w"] / 1048576, 4.0, delta=0.1,
                                   msg="恢复后只加真实增量 ~2MiB，不得重计 0xB 累计值")

            # 连续 TRUNCATED_ROUNDS 轮截断 → 判定真实清理，接受新基线自愈
            io.kernel_sample(force_persist=True, now=now0 + 16, raw=raw_trunc.replace("113246208", "114034688"))
            io.kernel_sample(force_persist=True, now=now0 + 20, raw=raw_trunc.replace("113246208", "114823168"))
            st = json.load(open(io.STATE, encoding="utf-8"))
            self.assertEqual(st["kernel"]["truncated_rounds"], io.TRUNCATED_ROUNDS - 1)
            self.assertEqual(len(st["kernel"]["devices"]), 2, "未达轮数上限前仍沿用基线")
            io.kernel_sample(force_persist=True, now=now0 + 24, raw=raw_trunc.replace("113246208", "115611648"))
            st = json.load(open(io.STATE, encoding="utf-8"))
            self.assertEqual(st["kernel"]["truncated_rounds"], io.TRUNCATED_ROUNDS)
            self.assertEqual(len(st["kernel"]["devices"]), 1,
                             "连续 %d 轮截断后应接受新基线" % io.TRUNCATED_ROUNDS)
            # 接受后差分正常：0xA 增量 0.75MiB 计入，today 继续
            prev_w = st["kernel"]["today_w"]
            io.kernel_sample(force_persist=True, now=now0 + 28, raw=raw_trunc.replace("113246208", "116400128"))
            st = json.load(open(io.STATE, encoding="utf-8"))
            self.assertGreater(st["kernel"]["today_w"], prev_w)
        finally:
            if old_fb is None:
                os.environ.pop("WB_RAM_DAILY_WAL", None)
            else:
                os.environ["WB_RAM_DAILY_WAL"] = old_fb
            shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
