#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""历史每日差分统计修复工具（.ram_history_repair.py）回归测试。

覆盖：文件定位过滤、全额重计跳变检测（写/读/阈值/多来源隔离）、审计输出、
按证据重算扣减（只动目标日目标来源、备份、manifest、幂等）、越界拒绝、下限 0。
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SPEC = importlib.util.spec_from_file_location(
    "wb_history_repair", os.path.join(HERE, ".ram_history_repair.py"))
HR = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(HR)

DAY = "2026-12-31"
DAY2 = "2027-01-01"


def _w(path, rows):
    with open(path, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n")


def _ram(day, ts, w_mib, r_mib):
    return {"today_r": int(r_mib * 1048576), "today_w": int(w_mib * 1048576),
            "day": day, "source": "ram_kernel", "ts": ts}


def _phys(day, ts, w_mib, r_mib):
    return {"today_r": int(r_mib * 1048576), "today_w": int(w_mib * 1048576),
            "day": day, "source": "phys_kernel", "ts": ts}


class HistoryRepairTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wb-hist-repair-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_r01_daily_wal_files_filter_exact_names(self):
        """R01：只识别 daily_stats.jsonl 与 daily_stats.<day>.jsonl，忽略备份/锁/压缩残留。"""
        for n in ("daily_stats.jsonl", "daily_stats.%s.jsonl" % DAY,
                  "daily_stats.%s.jsonl.bak-ramkernel-20270101" % DAY,
                  "daily_stats.jsonl.lock", "daily_stats.jsonl.pre-repair",
                  "daily_stats.compile.tmp", "notes.txt"):
            open(os.path.join(self.tmp, n), "w").close()
        got = HR.daily_wal_files(self.tmp)
        self.assertEqual([(d, os.path.basename(p)) for d, p in got],
                         [(DAY, "daily_stats.%s.jsonl" % DAY), (None, "daily_stats.jsonl")])

    def test_r02_find_recount_jumps_detects_full_recount_only(self):
        """R02：单步 +9253MiB 全额重计被检出；2.5MiB 心跳与 60MiB 卷重建补计不误报。"""
        rows = [
            (1, "", _ram(DAY2, 1000, 17833.0, 2186.0)),
            (2, "", _ram(DAY2, 1017, 17835.5, 2186.2)),   # +2.5MiB 心跳
            (3, "", _ram(DAY2, 1034, 17896.3, 2186.4)),   # +60.8MiB 卷重建补计
            (4, "", _ram(DAY2, 1051, 27149.7, 2186.6)),   # +9253.4MiB 全额重计
            (5, "", _phys(DAY2, 1051, 5000.0, 4000.0)),   # 其它来源，不参与 ram 跳变
        ]
        jumps = HR.find_recount_jumps(rows, "ram_kernel", threshold_mib=512, day=DAY2)
        self.assertEqual(len(jumps), 1, jumps)
        self.assertEqual(jumps[0]["lineno"], 4)
        self.assertAlmostEqual(jumps[0]["delta_w_mib"], 9253.4, delta=0.2)
        # 阈值放宽到 10000MiB 后不再报
        self.assertEqual(HR.find_recount_jumps(rows, "ram_kernel", threshold_mib=10000, day=DAY2), [])

    def test_r03_find_recount_jumps_read_side_and_source_isolation(self):
        """R03：读侧跳变同样检出；其它来源的跳变不计入 ram_kernel；相邻回退不算正向跳变。"""
        rows = [
            (1, "", _ram(DAY2, 1000, 100.0, 10.0)),
            (2, "", _ram(DAY2, 1017, 102.0, 700.0)),      # 读侧 +690MiB
            (3, "", _ram(DAY2, 1034, 50.0, 20.0)),        # 回退（重置）不计正向跳变
            (4, "", _phys(DAY2, 1034, 9999.0, 9000.0)),   # 其它来源
            (5, "", _phys(DAY2, 1050, 100.0, 100.0)),
        ]
        rj = HR.find_recount_jumps(rows, "ram_kernel", threshold_mib=512, day=DAY2)
        self.assertEqual([j["lineno"] for j in rj], [2])
        self.assertAlmostEqual(rj[0]["delta_r_mib"], 690.0, delta=0.1)
        pj = HR.find_recount_jumps(rows, "phys_kernel", threshold_mib=512, day=DAY2)
        self.assertEqual(pj, [], "phys 回退不应被当成正向跳变")

    def test_r04_audit_reports_per_source_last_and_monotonic(self):
        """R04：audit 输出每来源末值/单调性/跳变，且覆盖当日文件与历史日文件。"""
        _w(os.path.join(self.tmp, "daily_stats.%s.jsonl" % DAY), [
            _ram(DAY, 1000, 100.0, 10.0), _ram(DAY, 1017, 102.5, 10.0),
            _phys(DAY, 1000, 50.0, 5.0), _phys(DAY, 1017, 51.0, 5.0)])
        _w(os.path.join(self.tmp, "daily_stats.jsonl"), [
            _ram(DAY2, 2000, 17833.0, 2186.0),
            _ram(DAY2, 2017, 17835.5, 2186.5),
            _ram(DAY2, 2034, 27087.0, 2186.5),   # +9251.5MiB 跳变
            _ram(DAY2, 2051, 100.0, 1.0)])       # 回退 → mono=N
        rep = HR.audit(self.tmp, threshold_mib=512)
        by = {f["file"]: f for f in rep["files"]}
        self.assertIn("daily_stats.%s.jsonl" % DAY, by)
        self.assertIn("daily_stats.jsonl", by)
        h = by["daily_stats.%s.jsonl" % DAY]["sources"]["ram_kernel"]
        self.assertAlmostEqual(h["last_w_mib"], 102.5, delta=0.01)
        self.assertTrue(h["monotonic"])
        self.assertEqual(h["jumps"], [])
        t = by["daily_stats.jsonl"]["sources"]["ram_kernel"]
        self.assertFalse(t["monotonic"])
        self.assertEqual(len(t["jumps"]), 1)
        self.assertAlmostEqual(t["jumps"][0]["delta_w_mib"], 9251.5, delta=0.2)

    def test_r05_recompute_subtracts_phantom_only_from_target_rows(self):
        """R05：重算只扣目标日目标来源，其余来源/日期行逐字节保留，末值=原值-虚计。"""
        path = os.path.join(self.tmp, "daily_stats.%s.jsonl" % DAY)
        rows = [
            _ram(DAY, 1000, 17577.4, 2157.7),
            _phys(DAY, 1000, 5000.0, 4000.0),
            _ram(DAY, 1017, 17580.0, 2157.9),
            {"source": "vram", "day": DAY, "ts": 1030, "bytes_read": 1, "bytes_written": 2},
            {"source": "ram_kernel", "day": DAY2, "ts": 1040, "today_w": 5, "today_r": 1},
        ]
        _w(path, rows)
        orig_lines = open(path, encoding="utf-8").read().splitlines()
        r = HR.recompute_day(DAY, "ram_kernel", phantom_w_mib=10445.6, phantom_r_mib=1493.2,
                             log_dir=self.tmp, reason="unit-test")
        self.assertTrue(r["ok"], r)
        ent = r["applied"]
        self.assertEqual(ent["rows"], 2)
        self.assertEqual(ent["clamped"], 0)
        self.assertAlmostEqual(ent["before"]["last_w_mib"], 17580.0, delta=0.01)
        self.assertAlmostEqual(ent["after"]["last_w_mib"], 17580.0 - 10445.6, delta=0.02)
        self.assertAlmostEqual(ent["after"]["last_r_mib"], 2157.9 - 1493.2, delta=0.02)
        # 磁盘内容：ram_kernel 目标日两行已扣减；其余三行逐字节不变
        new_lines = open(path, encoding="utf-8").read().splitlines()
        self.assertEqual(len(new_lines), 5)
        self.assertEqual(new_lines[1], orig_lines[1])   # phys
        self.assertEqual(new_lines[3], orig_lines[3])   # vram
        self.assertEqual(new_lines[4], orig_lines[4])   # 其它日 ram_kernel
        o0 = json.loads(new_lines[0]); o2 = json.loads(new_lines[2])
        self.assertEqual(o0["today_w"], rows[0]["today_w"] - int(round(10445.6 * 1048576)))
        self.assertEqual(o2["today_r"], rows[2]["today_r"] - int(round(1493.2 * 1048576)))
        self.assertAlmostEqual((o2["today_w"] - o0["today_w"]) / 1048576.0, 2.6, delta=0.01,
                               msg="扣减常量后轨迹增量不变")
        # 备份与 manifest
        bak = path + ".pre-repair"
        self.assertTrue(os.path.isfile(bak))
        self.assertEqual(open(bak, encoding="utf-8").read().splitlines(), orig_lines)
        man = json.load(open(os.path.join(self.tmp, HR.MANIFEST_NAME), encoding="utf-8"))
        self.assertIn("%s:ram_kernel" % DAY, man["applied"])

    def test_r06_recompute_refuses_phantom_exceeding_recorded(self):
        """R06：虚计大于记录值 → 拒绝，文件/备份/manifest 均不产生。"""
        path = os.path.join(self.tmp, "daily_stats.%s.jsonl" % DAY)
        _w(path, [_ram(DAY, 1000, 100.0, 10.0), _ram(DAY, 1017, 200.0, 20.0)])
        before = open(path, encoding="utf-8").read()
        r = HR.recompute_day(DAY, "ram_kernel", phantom_w_mib=250.0, phantom_r_mib=0.0,
                             log_dir=self.tmp)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "phantom_exceeds_recorded")
        self.assertEqual(open(path, encoding="utf-8").read(), before)
        self.assertFalse(os.path.exists(path + ".pre-repair"))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, HR.MANIFEST_NAME)))

    def test_r07_recompute_idempotent_second_call_refused(self):
        """R07：同一天同来源二次重算被拒（防重复扣减），文件不再变化。"""
        path = os.path.join(self.tmp, "daily_stats.%s.jsonl" % DAY)
        _w(path, [_ram(DAY, 1000, 500.0, 50.0), _ram(DAY, 1017, 520.0, 52.0)])
        r1 = HR.recompute_day(DAY, "ram_kernel", phantom_w_mib=100.0, phantom_r_mib=10.0,
                              log_dir=self.tmp)
        self.assertTrue(r1["ok"])
        snap = open(path, encoding="utf-8").read()
        r2 = HR.recompute_day(DAY, "ram_kernel", phantom_w_mib=100.0, phantom_r_mib=10.0,
                              log_dir=self.tmp)
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["error"], "already_repaired")
        self.assertEqual(open(path, encoding="utf-8").read(), snap)

    def test_r08_recompute_clamps_non_negative(self):
        """R08：扣减后个别行会为负时按 0 收口，并统计 clamped 次数。"""
        path = os.path.join(self.tmp, "daily_stats.%s.jsonl" % DAY)
        _w(path, [_ram(DAY, 1000, 50.0, 90.0), _ram(DAY, 1017, 200.0, 100.0)])
        r = HR.recompute_day(DAY, "ram_kernel", phantom_w_mib=100.0, phantom_r_mib=10.0,
                             log_dir=self.tmp)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["applied"]["clamped"], 1, "首行写计数 50-100 应收口到 0")
        lines = [json.loads(x) for x in open(path, encoding="utf-8") if x.strip()]
        self.assertEqual(lines[0]["today_w"], 0)
        self.assertEqual(lines[0]["today_r"], int(round((90.0 - 10.0) * 1048576)))
        self.assertEqual(lines[1]["today_w"], int(round(100.0 * 1048576)))

    def test_r09_recompute_errors_for_missing_day_or_source(self):
        """R09：缺日文件 / 来源不存在 / 无效虚计 参数均返回 ok=False 且不写任何文件。"""
        _w(os.path.join(self.tmp, "daily_stats.%s.jsonl" % DAY), [_ram(DAY, 1000, 100.0, 10.0)])
        r = HR.recompute_day("2026-12-30", "ram_kernel", 10.0, 0.0, log_dir=self.tmp)
        self.assertEqual(r["error"], "day_file_missing")
        r = HR.recompute_day(DAY, "phys_kernel", 10.0, 0.0, log_dir=self.tmp)
        self.assertEqual(r["error"], "source_not_found")
        r = HR.recompute_day(DAY, "ram_kernel", 0.0, 0.0, log_dir=self.tmp)
        self.assertEqual(r["error"], "invalid_phantom")
        r = HR.recompute_day(DAY, "ram_kernel", -1.0, 0.0, log_dir=self.tmp)
        self.assertEqual(r["error"], "invalid_phantom")
        self.assertEqual(sorted(os.listdir(self.tmp)), ["daily_stats.%s.jsonl" % DAY])

    def test_r10_cli_audit_and_recompute(self):
        """R10：CLI --audit --json 可解析；--recompute-day 生效并返回 0/非 0 退出码。"""
        _w(os.path.join(self.tmp, "daily_stats.%s.jsonl" % DAY),
           [_ram(DAY, 1000, 500.0, 50.0), _ram(DAY, 1017, 520.0, 52.0)])
        script = os.path.join(HERE, ".ram_history_repair.py")
        p = subprocess.run([sys.executable, "-I", "-B", script, "--dir", self.tmp,
                            "--audit", "--json"], capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        rep = json.loads(p.stdout)
        self.assertEqual(rep["files"][0]["sources"]["ram_kernel"]["last_w_mib"], 520.0)
        p = subprocess.run([sys.executable, "-I", "-B", script, "--dir", self.tmp,
                            "--recompute-day", DAY, "--source", "ram_kernel",
                            "--phantom-mib-w", "100", "--phantom-mib-r", "10",
                            "--reason", "cli-test"], capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        out = json.loads(p.stdout)
        self.assertTrue(out["ok"])
        self.assertAlmostEqual(out["applied"]["after"]["last_w_mib"], 420.0, delta=0.02)
        # 二次执行非 0 退出
        p2 = subprocess.run([sys.executable, "-I", "-B", script, "--dir", self.tmp,
                             "--recompute-day", DAY, "--source", "ram_kernel",
                             "--phantom-mib-w", "100"], capture_output=True, text=True, timeout=60)
        self.assertNotEqual(p2.returncode, 0)
        self.assertEqual(json.loads(p2.stdout)["error"], "already_repaired")

    def test_r11_recompute_refuses_existing_backup_without_manifest(self):
        """R11：备份已存在但 manifest 无记录（人工误留）→ 拒绝，不覆盖备份。"""
        path = os.path.join(self.tmp, "daily_stats.%s.jsonl" % DAY)
        _w(path, [_ram(DAY, 1000, 500.0, 50.0)])
        with open(path + ".pre-repair", "w") as f:
            f.write("sentinel")
        r = HR.recompute_day(DAY, "ram_kernel", 100.0, 0.0, log_dir=self.tmp)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "backup_exists")
        with open(path + ".pre-repair", encoding="utf-8") as f:
            self.assertEqual(f.read(), "sentinel")


if __name__ == "__main__":
    unittest.main(verbosity=2)
