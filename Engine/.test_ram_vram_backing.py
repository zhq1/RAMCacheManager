#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""显存盘⇄真实磁盘搬运计量回归（读写卡第 6 行「显存盘⇄盘」）端到端测试。

覆盖：
  - .ram_io.py 数据层 V01–V08：record/today 聚合、滑动窗口速率与事件过期、按天清界、
    零值拒绝、source 事件、并发 flock、CLI --record-vram-backing / 默认输出 / --reset
  - .ram_ui_data.py V09：io_summary 输出 vram_backing_* 四字段
  - .ram_vram_tier.py T01–T04：_record_vb_paths 方向矩阵（disk/vram/ram）、
    _migrate_real_to(disk→vram)、_restore_to_physical(vram→disk)、_merge_missing_from_backup
  - .ram_build_hotfiles.py T05–T06：embed(disk→vram 显存热层)、flush(vram→disk 差异回写)

所有测试通过 WB_RAM_VRAM_BACKING_IO_STATE 指向临时目录，绝不触碰生产聚合文件。

运行：python3 -B Engine/.test_ram_vram_backing.py
"""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import date, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix="wb_vram_backing_test.")
VRAM_MNT = os.path.join(TMP, "vramvol")
# 内存盘路径必须命中 _path_volume_kind 的 ram 判定（$WB_RAM_HOME/Partitions/ 前缀）
RAM_MNT = os.path.join(TMP, "Partitions", "ramvol")
LOGS = os.path.join(TMP, "logs")
os.makedirs(LOGS, exist_ok=True)
os.environ["WB_RAM_HOME"] = TMP
os.environ["WB_RAM_IO_STATE"] = os.path.join(LOGS, "ram_io_stats.json")
VB_PATH = os.path.join(LOGS, "ram_vram_backing_io.json")
os.environ["WB_RAM_VRAM_BACKING_IO_STATE"] = VB_PATH
os.environ["WB_VRAM_MNT"] = VRAM_MNT
os.environ["WB_RAM_MNT"] = RAM_MNT
os.makedirs(VRAM_MNT, exist_ok=True)
os.makedirs(RAM_MNT, exist_ok=True)


def load(name, as_name):
    spec = importlib.util.spec_from_file_location(as_name, os.path.join(HERE, name))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


IO = load(".ram_io.py", "wb_vb_io")
TIER = load(".ram_vram_tier.py", "wb_vb_tier")
HOT = load(".ram_build_hotfiles.py", "wb_vb_hot")
TODAY = time.strftime("%F")


def clear_vb():
    for suffix in ("", ".lock"):
        try:
            os.unlink(VB_PATH + suffix)
        except OSError:
            pass


def vb_days():
    try:
        with open(VB_PATH, encoding="utf-8") as f:
            return (json.load(f).get("days") or {}).get(TODAY) or {}
    except OSError:
        return {}


class DataLayerTests(unittest.TestCase):
    def setUp(self):
        clear_vb()

    def test_v01_record_and_today(self):
        """V01：record_vram_backing 聚合今日双向字节，today 返回 MiB。"""
        self.assertTrue(IO.record_vram_backing(vram_to_disk=1048576, disk_to_vram=2097152,
                                               source="t1"))
        self.assertTrue(IO.record_vram_backing(vram_to_disk=512))
        t = IO.vram_backing_today()
        self.assertEqual(t["to_disk_mib"], 1.0)
        self.assertEqual(t["from_disk_mib"], 2.0)

    def test_v02_rate_window_and_expiry(self):
        """V02：实时速率只统计窗口内事件，过期事件不计入。"""
        now = time.time()
        IO.record_vram_backing(vram_to_disk=3145728, now=now - 200)
        IO.record_vram_backing(disk_to_vram=1572864, now=now)
        r = IO.vram_backing_rate(now=now)
        self.assertEqual(r["to_disk_mibps"], 0.0)
        self.assertEqual(r["from_disk_mibps"], 0.1)

    def test_v03_concurrent_records_no_loss(self):
        """V03：8 线程并发记录（flock 读改写）字节零丢失。"""
        errors = []

        def worker():
            try:
                for _ in range(5):
                    IO.record_vram_backing(vram_to_disk=100000, disk_to_vram=200000)
            except Exception as e:  # noqa: BLE001
                errors.append(repr(e))

        ts = [threading.Thread(target=worker) for _ in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(timeout=30)
        self.assertEqual(errors, [])
        t = IO.vram_backing_today()
        self.assertEqual(t["to_disk_mib"], 3.81)
        self.assertEqual(t["from_disk_mib"], 7.63)

    def test_v04_old_days_pruned(self):
        """V04：超过保留期的旧 day 记录在写入时被清界。"""
        old = (date.today() - timedelta(days=15)).isoformat()
        IO._dump(VB_PATH, {"days": {old: {"to_disk": 999999999, "from_disk": 888888888}},
                           "events": [], "updated": ""})
        IO.record_vram_backing(vram_to_disk=1048576)
        with open(VB_PATH, encoding="utf-8") as f:
            state = json.load(f)
        self.assertNotIn(old, state["days"])
        self.assertIn(TODAY, state["days"])

    def test_v05_zero_and_negative_rejected(self):
        """V05：零/负字节拒绝记录，不产生聚合文件。"""
        self.assertFalse(IO.record_vram_backing(0, 0))
        self.assertFalse(os.path.exists(VB_PATH))
        self.assertFalse(IO.record_vram_backing(-5, 0))
        self.assertFalse(os.path.exists(VB_PATH))

    def test_v06_source_tag_kept(self):
        """V06：来源标记随事件窗口保存（供诊断谁在搬运）。"""
        now = time.time()
        IO.record_vram_backing(vram_to_disk=1048576, now=now, source="tier:migrate")
        with open(VB_PATH, encoding="utf-8") as f:
            ev = json.load(f).get("events") or []
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0][3], "tier:migrate")

    def test_v07_cli_record(self):
        """V07：CLI --record-vram-backing 记录并回显今日聚合。"""
        r = subprocess.run([sys.executable, "-B", os.path.join(HERE, ".ram_io.py"),
                            "--record-vram-backing", "1048576", "2097152"],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertTrue(d["ok"])
        self.assertEqual(d["vram_backing_today"]["to_disk_mib"], 1.0)
        self.assertEqual(d["vram_backing_today"]["from_disk_mib"], 2.0)

    def test_v08_cli_default_and_reset(self):
        """V08：默认输出含 vram_backing_today；--reset 清除聚合文件。"""
        IO.record_vram_backing(vram_to_disk=1048576)
        r = subprocess.run([sys.executable, "-B", os.path.join(HERE, ".ram_io.py")],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("vram_backing_today", json.loads(r.stdout))
        r2 = subprocess.run([sys.executable, "-B", os.path.join(HERE, ".ram_io.py"), "--reset"],
                            capture_output=True, text=True, timeout=30)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertFalse(os.path.exists(VB_PATH))

    def test_v09_ui_summary_fields(self):
        """V09：io_summary 输出显存⇄盘四字段，值来自聚合文件。"""
        UI = load(".ram_ui_data.py", "wb_vb_ui_%d" % int(time.time() * 1000))
        IO.record_vram_backing(vram_to_disk=5242880, disk_to_vram=10485760)
        out = UI.io_summary()
        self.assertEqual(out["vram_backing_to_disk_mib"], 5.0)
        self.assertEqual(out["vram_backing_from_disk_mib"], 10.0)
        self.assertIn("vram_backing_to_disk_rate_mibps", out)
        self.assertIn("vram_backing_from_disk_rate_mibps", out)


class TierHookTests(unittest.TestCase):
    def setUp(self):
        clear_vb()

    def test_t01_direction_matrix(self):
        """T01：_record_vb_paths 只统计物理盘参与的方向；内存盘中转不计入。"""
        phys = os.path.join(TMP, "phys_dir")
        os.makedirs(phys, exist_ok=True)
        vdir = os.path.join(VRAM_MNT, "_tier", "x")
        os.makedirs(vdir, exist_ok=True)
        rdir = os.path.join(RAM_MNT, "_tier", "x")
        os.makedirs(rdir, exist_ok=True)
        n = 1048576
        TIER._record_vb_paths(phys, vdir, n, "t")          # 盘→显存
        self.assertEqual(vb_days()["from_disk"], n)
        TIER._record_vb_paths(vdir, phys, n, "t")          # 显存→盘
        self.assertEqual(vb_days()["to_disk"], n)
        TIER._record_vb_paths(rdir, vdir, n, "t")          # RAM→显存：不计
        TIER._record_vb_paths(vdir, rdir, n, "t")          # 显存→RAM：不计
        TIER._record_vb_paths(phys, rdir, n, "t")          # 盘→RAM：不计
        TIER._record_vb_paths(phys, phys, n, "t")          # 盘内：不计
        d = vb_days()
        self.assertEqual(d["from_disk"], n)
        self.assertEqual(d["to_disk"], n)
        TIER._record_vb_paths(phys, vdir, 0, "t")          # 零字节：不计
        self.assertEqual(vb_days()["from_disk"], n)

    def _mk_phys_dir(self, name, files):
        d = os.path.join(TMP, name)
        os.makedirs(d, exist_ok=True)
        total = 0
        for i, size in enumerate(files):
            p = os.path.join(d, "f%d.bin" % i)
            with open(p, "wb") as f:
                f.write(b"A" * size)
            total += size
        return d, total

    def test_t02_migrate_real_to_vram(self):
        """T02：放置层首次纳管（物理→显存 _tier）计入 盘→显存，且在改链前判源为盘。"""
        src, total = self._mk_phys_dir("vb_mig_src", [700 * 1024, 700 * 1024])
        ok, why = TIER._migrate_real_to(src, "vram", "vb_mig")
        self.assertEqual((ok, why), (True, "ok"))
        self.assertTrue(os.path.islink(src))
        self.assertEqual(vb_days()["from_disk"], total)
        self.assertEqual(vb_days()["to_disk"], 0)

    def test_t03_restore_to_physical(self):
        """T03：显存层回退恢复物理目录（显存→盘）计入 显存→盘。"""
        src, total = self._mk_phys_dir("vb_res_src", [800 * 1024])
        ok, why = TIER._migrate_real_to(src, "vram", "vb_res")
        self.assertEqual((ok, why), (True, "ok"))
        ok = TIER._restore_to_physical(src, "vb_res", "vram")
        self.assertTrue(ok)
        self.assertFalse(os.path.islink(src))
        self.assertEqual(vb_days()["to_disk"], total)

    def test_t04_merge_missing_from_backup(self):
        """T04：显存重建后从物理 backing 补齐缺失文件计入 盘→显存。"""
        back, total = self._mk_phys_dir("vb_merge_back", [300 * 1024, 400 * 1024, 500 * 1024])
        target = os.path.join(VRAM_MNT, "_social", "vb_merge")
        os.makedirs(target, exist_ok=True)
        ok, copied = TIER._merge_missing_from_backup(back, target)
        self.assertTrue(ok)
        self.assertEqual(copied, 3)
        self.assertEqual(vb_days()["from_disk"], total)


class HotHookTests(unittest.TestCase):
    def setUp(self):
        clear_vb()

    def test_t05_embed_to_vram(self):
        """T05：编译热文件嵌入显存热层（物理→显存）计入 盘→显存；path 已变软链仍判源为盘。"""
        d = os.path.join(TMP, "vb_embed_build")
        os.makedirs(d, exist_ok=True)
        src = os.path.join(d, "out.o")
        size = 600 * 1024
        with open(src, "wb") as f:
            f.write(b"B" * size)
        rec = {}
        vroot = HOT.vram_root()
        ok, why = HOT.embed(src, rec, vroot=vroot, layer="vram")
        self.assertEqual((ok, why), (True, "ok"))
        self.assertTrue(os.path.islink(src))
        self.assertTrue(rec.get("vram", "").startswith(vroot))
        self.assertEqual(vb_days()["from_disk"], size)
        self.assertEqual(vb_days()["to_disk"], 0)

    def test_t06_flush_diff_back_to_disk(self):
        """T06：显存副本差异回写物理基线（显存→盘）计入 显存→盘；未变更回写 0 计入。"""
        d = os.path.join(TMP, "vb_flush_build")
        os.makedirs(d, exist_ok=True)
        src = os.path.join(d, "lib.o")
        size = 400 * 1024
        with open(src, "wb") as f:
            f.write(b"C" * size)
        rec = {}
        ok, why = HOT.embed(src, rec, vroot=HOT.vram_root(), layer="vram")
        self.assertEqual((ok, why), (True, "ok"))
        ok, why = HOT.flush(src, rec)
        self.assertEqual((ok, why), (True, "same_no_write"))
        before = vb_days()["to_disk"]
        target = rec["vram"]
        with open(target, "wb") as f:
            f.write(b"Z" * 500000)
        ok, why = HOT.flush(src, rec)
        self.assertEqual((ok, why), (True, "diff_written"))
        self.assertEqual(vb_days()["to_disk"], before + 500000)


if __name__ == "__main__":
    unittest.main(verbosity=2)
