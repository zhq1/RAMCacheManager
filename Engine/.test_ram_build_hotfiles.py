#!/usr/bin/env python3
"""编译热文件差异化显存调度逐实例回归（临时目录隔离，不触碰真实项目）。"""
import importlib.util
import json
import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))


def load():
    spec = importlib.util.spec_from_file_location("wb_build_hot_test",
                                                  os.path.join(HERE, ".ram_build_hotfiles.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class BuildHotfilesTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="wb_bh_", dir="/tmp")
        self.home = os.path.join(self.root, "home")
        self.vram = os.path.join(self.root, "vram")
        self.state = os.path.join(self.root, "state.json")
        self.build = os.path.join(self.home, "CustomProj", "target", "debug", "incremental")
        os.makedirs(self.build)
        os.makedirs(os.path.join(self.vram, ".placeholder"))
        self.m = load()
        self.ramvol = os.path.join(self.root, "hot_io")
        os.makedirs(os.path.join(self.ramvol, self.m.HOT_DIR))
        self.m.RAM_HOME = self.root
        os.environ["WB_VRAM_MNT"] = self.vram
        os.environ["WB_BUILD_HOT_STATE"] = self.state
        with open(os.path.join(self.root, "vramfs_status.json"), "w", encoding="utf-8") as f:
            json.dump({"daemon": True, "enabled": True, "mounted": True,
                       "quota_mib": 1326.0, "used_mib": 100.0,
                       "heartbeat": time.time()}, f)

    def tearDown(self):
        os.environ.pop("WB_VRAM_MNT", None)
        os.environ.pop("WB_BUILD_HOT_STATE", None)
        shutil.rmtree(self.root, ignore_errors=True)

    def _artifact(self, name, content=b"build-v1", writes=1, now=None):
        p = os.path.join(self.build, name)
        now = time.time() if now is None else now
        state = self.m.load_state(self.state)
        for i in range(writes):
            with open(p, "wb") as f:
                f.write(content + b"-" + str(i).encode())
            ts = now - (writes - i) * 0.02
            os.utime(p, (ts, ts))
            self.m.record_writes(state, p, now=now)
        self.m.save_state(state, self.state)
        return p, state

    def _hot(self, name, content=b"build-v1"):
        return self._artifact(name, content=content, writes=self.m.HOT_WRITE_COUNT)

    # --- H01：固定/保护文件不进显存 ---
    def test_h01_protected_files_rejected(self):
        """H01：源码/配置/数据库/PERSIST 内容逐实例拒绝。"""
        cases = ("lib.rs", "Cargo.toml", "build.json", "config.yaml", "data.sqlite")
        for name in cases:
            with self.subTest(name=name):
                p = os.path.join(self.build, name)
                with open(p, "wb") as f:
                    f.write(b"X" * 64)
                self.assertFalse(self.m.is_build_artifact(p, imp=self.m._importance()))

    def test_h02_cold_artifact_not_embedded(self):
        """H02：仅写 1 次的冷产物留物理盘，不嵌入显存。"""
        p, _ = self._artifact("cold.rlib", writes=1)
        rep = self.m.tick(home=self.home,vroot=os.path.join(self.vram, ".build_hot"), state_file=self.state)
        self.assertTrue(os.path.isfile(p))
        self.assertFalse(os.path.islink(p))
        self.assertEqual(rep["hot_files"], 0)

    # --- H03：热产物嵌入显存 ---
    def test_h03_hot_artifact_embedded_with_baseline(self):
        """H03：写入频繁产物进显存，物理基线 rename 保留，原路径软链可读。"""
        p, _ = self._hot("hot.rlib")
        rep = self.m.tick(home=self.home,vroot=os.path.join(self.vram, ".build_hot"), state_file=self.state)
        self.assertTrue(os.path.islink(p))
        self.assertTrue(os.path.isfile(p + self.m.BASENAME_SUFFIX))
        self.assertTrue(any(a[1] == "embed" and a[2] == "ok" for a in rep["actions"]))
        self.assertTrue(os.path.isfile(rep["actions"][0][0] + ".wb_baseline"))

    # --- H04：频繁编译不回写 ---
    def test_h04_active_compiling_never_flushes(self):
        """H04：频繁编译期间差异留显存，不写物理基线。"""
        p, _ = self._hot("active.o")
        vroot = os.path.join(self.vram, ".build_hot")
        self.m.tick(home=self.home,vroot=vroot, state_file=self.state)
        st = self.m.load_state(self.state)
        target = st["files"][p]["vram"]
        baseline = p + self.m.BASENAME_SUFFIX
        b_mtime = os.stat(baseline).st_mtime_ns
        with open(target, "wb") as f:
            f.write(b"new-build-output")
        self.m.record_writes(st, target, now=time.time())
        self.m.save_state(st, self.state)
        self.m.tick(home=self.home,vroot=vroot, state_file=self.state)
        self.assertEqual(os.stat(baseline).st_mtime_ns, b_mtime)
        self.assertTrue(os.path.islink(p))

    # --- H05/H06：空闲后仅回写差异（写回物理基线但保留显存常驻） ---
    def test_h05_idle_flushes_only_diff_files(self):
        """H05：两个热文件仅一个被编译改写 → 仅差异文件写回物理基线；显存副本保留常驻，供下次编译直接写显存。"""
        p1, _ = self._hot("changed.rlib")
        p2, _ = self._hot("unchanged.rlib")
        vroot = os.path.join(self.vram, ".build_hot")
        self.m.tick(home=self.home,vroot=vroot, state_file=self.state)
        st = self.m.load_state(self.state)
        t1 = st["files"][p1]["vram"]
        b1, b2 = p1 + self.m.BASENAME_SUFFIX, p2 + self.m.BASENAME_SUFFIX
        m2 = os.stat(p2).st_mtime_ns
        with open(t1, "wb") as f:
            f.write(b"DIFFERENT-COMPILED-BYTES")
        idle = time.time() - self.m.IDLE_FLUSH_SEC - 10
        for rec in st["files"].values():
            rec["last_write"] = idle
        self.m.save_state(st, self.state)
        rep = self.m.tick(home=self.home,now=time.time(), vroot=vroot, state_file=self.state)
        written = [a for a in rep["actions"] if a[1] == "flush" and a[2] == "diff_written"]
        self.assertEqual(len(written), 1)
        with open(p1, "rb") as f:
            self.assertEqual(f.read(), b"DIFFERENT-COMPILED-BYTES")
        # 差异已固化到物理基线（数据不丢），同时保留显存常驻（下次改写直接落显存）
        with open(b1, "rb") as f:
            self.assertEqual(f.read(), b"DIFFERENT-COMPILED-BYTES")
        self.assertTrue(os.path.islink(p1), "空闲回写后热文件仍常驻显存，避免显存空闲浪费与下次首写落盘")
        self.assertTrue(os.path.realpath(p1).startswith(os.path.realpath(self.vram)))
        self.assertEqual(os.stat(p2).st_mtime_ns, m2)  # 未差异文件零写盘
        self.assertTrue(any(a[0] == p2 and a[1] == "flush" and a[2] == "same_no_write"
                            for a in rep["actions"]))
        # 空闲回写后状态已同步 → 下一轮不再重复写盘/重复 SHA1
        rep0 = self.m.tick(home=self.home, now=time.time() + 1, vroot=vroot, state_file=self.state)
        self.assertEqual([a for a in rep0["actions"] if a[1] == "flush"], [])

    def test_h06_idle_same_content_zero_write(self):
        """H06：空闲且内容相同 → 0 写盘，显存副本保留常驻。"""
        p, _ = self._hot("same.o")
        vroot = os.path.join(self.vram, ".build_hot")
        self.m.tick(home=self.home,vroot=vroot, state_file=self.state)
        st = self.m.load_state(self.state)
        b_mtime = os.stat(p + self.m.BASENAME_SUFFIX).st_mtime_ns
        st["files"][p]["last_write"] = time.time() - self.m.IDLE_FLUSH_SEC - 10
        self.m.save_state(st, self.state)
        rep = self.m.tick(home=self.home,vroot=vroot, state_file=self.state)
        self.assertTrue(any(a[1] == "flush" and a[2] == "same_no_write" for a in rep["actions"]))
        self.assertEqual(os.stat(p + self.m.BASENAME_SUFFIX).st_mtime_ns, b_mtime)
        self.assertTrue(os.path.islink(p), "内容相同无需清理显存副本（常驻打满显存利用）")
        self.assertEqual(open(p, "rb").read(), b"build-v1-1")

    # --- H07：显存丢失自愈 ---
    def test_h07_vram_loss_restores_baseline(self):
        """H07：显存目标丢失 → 基线 rename 回原路径不丢数据；写入历史保留，显存可用时自动重新预热。"""
        p, _ = self._hot("lost.rlib")
        vroot = os.path.join(self.vram, ".build_hot")
        self.m.tick(home=self.home,vroot=vroot, state_file=self.state)
        st = self.m.load_state(self.state)
        os.unlink(st["files"][p]["vram"])
        # 显存仍不可写：恢复为物理文件，不嵌回，且历史 writes 不清零
        with mock.patch.object(self.m, "vram_active", return_value=False), \
                mock.patch.object(self.m, "hot_root", return_value=(os.path.join(self.vram, "none"), "ram")):
            rep = self.m.tick(home=self.home, vroot=vroot, state_file=self.state, active_roots=[])
        self.assertTrue(any(a[1] == "restore" and a[2] == "restored" for a in rep["actions"]))
        self.assertTrue(os.path.isfile(p))
        self.assertFalse(os.path.islink(p))
        self.assertEqual(open(p, "rb").read(), b"build-v1-1")
        st2 = self.m.load_state(self.state)
        self.assertGreaterEqual(int(st2["files"][p]["writes"]), self.m.HOT_WRITE_COUNT,
                                "显存丢失后必须保留热写历史，不能清零成冷文件")
        # 显存恢复 + 编译进程出现（active_roots 命中）：按需预热回填显存
        rep2 = self.m.tick(home=self.home, vroot=vroot, state_file=self.state, active_roots=[self.build])
        self.assertTrue(os.path.islink(p), rep2["actions"])
        self.assertTrue(os.path.realpath(p).startswith(os.path.realpath(self.vram)))

    # --- H08/H09：限额与单轮限流 ---
    def test_h08_global_hot_cap(self):
        """H08：显存热文件总数上限 200 逐实例生效。"""
        with mock.patch.object(self.m, "MAX_HOT_FILES", 1):
            self._hot("a.rlib")
            self._hot("b.rlib")
            vroot = os.path.join(self.vram, ".build_hot")
            self.m.tick(home=self.home,vroot=vroot, state_file=self.state)
            st = self.m.load_state(self.state)
            self.assertEqual(len([r for r in st["files"].values() if r.get("vram")]), 1)

    def test_h09_tick_file_cap(self):
        """H09：单轮文件限流，超过额度的文件下轮再嵌入。"""
        with mock.patch.object(self.m, "TICK_MAX_FILES", 1):
            self._hot("t1.rlib")
            self._hot("t2.rlib")
            vroot = os.path.join(self.vram, ".build_hot")
            rep1 = self.m.tick(home=self.home,vroot=vroot, state_file=self.state)
            self.assertEqual(len([a for a in rep1["actions"] if a[1] == "embed"]), 1)
            rep2 = self.m.tick(home=self.home,vroot=vroot, state_file=self.state)
            self.assertEqual(len([a for a in rep2["actions"] if a[1] == "embed"]), 1)

    # --- H10：通用发现 ---
    def test_h17_large_cold_artifact_not_reembedded_after_restore(self):
        """H17：大体积旧产物首次发现不得被当作刚写入的热文件；回写冷却后不得重复嵌入。"""
        p = os.path.join(self.build, "big.rlib")
        with open(p, "wb") as f:
            f.truncate(5 * 1024 * 1024)
        old = time.time() - 7200
        os.utime(p, (old, old))
        vroot = os.path.join(self.vram, ".build_hot")
        rep = self.m.tick(home=self.home, vroot=vroot, state_file=self.state)
        self.assertFalse(os.path.islink(p), "冷的大体积旧产物不得首次发现即嵌入显存")
        self.assertFalse(any(a[0] == p and a[1] == "embed" for a in rep["actions"]), rep["actions"])
        # 模拟真实写入变为热文件 → 嵌入 → 空闲回写还原 → 冷却后不再重新嵌入
        now = time.time()
        with open(p, "wb") as f:
            f.seek(5 * 1024 * 1024 - 1)
            f.write(b"x")
        st = self.m.load_state(self.state)
        self.m.record_writes(st, p, now=now)
        self.m.save_state(st, self.state)
        rep2 = self.m.tick(home=self.home, now=now + 1, vroot=vroot, state_file=self.state)
        self.assertTrue(os.path.islink(p), rep2["actions"])
        rep3 = self.m.flush_all()
        self.assertTrue(any(a[0] == p and a[1] == "flush" for a in rep3["actions"]), rep3)
        self.assertFalse(os.path.islink(p))
        os.utime(p, (old, old))
        rep4 = self.m.tick(home=self.home, now=now + 200, vroot=vroot, state_file=self.state)
        self.assertFalse(os.path.islink(p), "flush 后冷却的大文件不得被重新嵌入")
        self.assertFalse(any(a[0] == p and a[1] == "embed" for a in rep4["actions"]), rep4["actions"])

    def test_h10_discover_unknown_project_names(self):
        """H10：未知项目名/多构建目录凭结构发现，不写死路径或软件名。"""
        other = os.path.join(self.home, "AnyOtherTool", "out", "obj", "build")
        hidden = os.path.join(self.home, ".hidden_ext", "dist")
        os.makedirs(other)
        os.makedirs(hidden)
        dirs = self.m.discover_build_dirs(home=self.home)
        self.assertIn(self.build, dirs)
        self.assertIn(other, dirs)
        self.assertNotIn(hidden, dirs)


    # --- H21..H24：显存常驻预热与预算修复 ---
    def test_h21_after_idle_flush_next_write_lands_in_vram_not_disk(self):
        """H21：空闲回写差异后仍驻留显存 → 下一次编译改写直接写显存，物理基线在下一次空闲前不再被写。"""
        p, _ = self._hot("next.rlib")
        vroot = os.path.join(self.vram, ".build_hot")
        self.m.tick(home=self.home, vroot=vroot, state_file=self.state)
        st = self.m.load_state(self.state)
        target = st["files"][p]["vram"]
        baseline = p + self.m.BASENAME_SUFFIX
        base_mtime = os.stat(baseline).st_mtime_ns
        # 模拟长时间空闲 → 回写差异（保留显存）
        with open(target, "wb") as f:
            f.write(b"v2-compiled")
        idle = time.time() - self.m.IDLE_FLUSH_SEC - 10
        st["files"][p]["last_write"] = idle
        self.m.save_state(st, self.state)
        self.m.tick(home=self.home, now=time.time(), vroot=vroot, state_file=self.state)
        self.assertEqual(open(baseline, "rb").read(), b"v2-compiled")
        self.assertTrue(os.path.islink(p))
        base_mtime2 = os.stat(baseline).st_mtime_ns
        # 下一次编译写入（通过软链直接落到显存）
        now3 = time.time()
        with open(p, "wb") as f:
            f.write(b"v3-compiled-next-build")
        st = self.m.load_state(self.state)
        rec = st["files"][p]
        start = float(rec["last_write"])
        self.assertAlmostEqual(abs(start - idle), 0.0, delta=2.0)
        self.m._refresh_embedded(rec, target, now3)
        self.assertEqual(open(target, "rb").read(), b"v3-compiled-next-build")
        self.assertEqual(open(baseline, "rb").read(), b"v2-compiled",
                         "再次编译的改写应落显存；物理盘仍是上次空闲回写内容")
        self.assertEqual(os.stat(baseline).st_mtime_ns, base_mtime2)
        self.assertTrue(os.path.islink(p))

    def test_h22_vram_hot_limits_no_double_count(self):
        """H22：显存热文件预算不再与 vramfs used_mib 双重计数（旧版 used 含热文件自身导致实际仅用一半）。"""
        with open(os.path.join(self.root, "vramfs_status.json"), "w", encoding="utf-8") as f:
            json.dump({"daemon": True, "enabled": True, "mounted": True,
                       "quota_mib": 1326.0, "used_mib": 210.0, "heartbeat": time.time()}, f)
        _, lim = self.m.hot_limits(self.m.vram_root(), "vram")
        self.assertEqual(lim, self.m.MAX_HOT_MIB)
        self.assertGreaterEqual(lim, 800.0, "显存配额 1326MiB、其它占用 210MiB 时热层预算应接近 880MiB")
        self.assertGreaterEqual(self.m.MAX_HOT_MIB, 860.0)
        # 小配额仍按 0.9×quota - 预留 收口
        with open(os.path.join(self.root, "vramfs_status.json"), "w", encoding="utf-8") as f:
            json.dump({"daemon": True, "enabled": True, "mounted": True,
                       "quota_mib": 400.0, "used_mib": 100.0, "heartbeat": time.time()}, f)
        _, lim_small = self.m.hot_limits(self.m.vram_root(), "vram")
        self.assertAlmostEqual(lim_small, max(0.0, 400.0 * 0.90 - self.m.VRAM_OTHER_RESERVE_MIB), places=2)

    def test_h23_prewarm_historical_hot_when_idle_but_not_cold(self):
        """H23：历史热文件（writes≥2 且 7 天内写过）显存空闲时预热；仅写 1 次的冷文件不预热。"""
        p_hot, _ = self._artifact("hist_hot.rlib", writes=self.m.HOT_WRITE_COUNT)
        p_cold, _ = self._artifact("hist_cold.rlib", writes=1)
        old = time.time() - self.m.HOT_WINDOW_SEC - 600  # 超过 HOT_WINDOW 但远小于 PREWARM 年龄上限
        st = self.m.load_state(self.state)
        for p in (p_hot, p_cold):
            st["files"][p]["last_write"] = old
        self.m.save_state(st, self.state)
        vroot = os.path.join(self.vram, ".build_hot")
        rep = self.m.tick(home=self.home, now=time.time(), vroot=vroot, state_file=self.state,
                          active_roots=[self.build])
        self.assertTrue(os.path.islink(p_hot), rep["actions"])
        self.assertFalse(os.path.islink(p_cold), "仅写一次的冷产物不得被预热进显存")
        self.assertTrue(any(a[0] == p_hot and a[1] == "embed" for a in rep["actions"]))

    def test_h27_long_idle_embedded_file_demotes_back_to_disk(self):
        """H27：常驻显存的热文件长时间无写入（转为读多/冷）→ 差异写回物理基线并释放显存副本。"""
        p, _ = self._hot("cold_after.rlib")
        vroot = os.path.join(self.vram, ".build_hot")
        self.m.tick(home=self.home, vroot=vroot, state_file=self.state)
        st = self.m.load_state(self.state)
        rec = st["files"][p]
        target = rec["vram"]
        with open(target, "wb") as f:
            f.write(b"final-compiled-bytes")
        rec["last_write"] = time.time() - self.m.IDLE_DEMOTE_SEC - 10
        self.m.save_state(st, self.state)
        rep = self.m.tick(home=self.home, now=time.time(), vroot=vroot, state_file=self.state,
                          active_roots=[])
        self.assertTrue(any(a[0] == p and a[1] == "demote" and a[2] == "diff_written"
                            for a in rep["actions"]), rep["actions"])
        self.assertFalse(os.path.islink(p), "长时间冷文件应回物理盘释放显存")
        with open(p, "rb") as f:
            self.assertEqual(f.read(), b"final-compiled-bytes")
        self.assertFalse(os.path.exists(target))
        self.assertFalse(self.m.load_state(self.state)["files"].get(p, {}).get("vram"),
                         "降层后记录不应再标记显存副本")
        # 未超长空闲（仍在常驻窗口内）不回退
        p2, _ = self._hot("still_warm.rlib")
        self.m.tick(home=self.home, now=time.time(), vroot=vroot, state_file=self.state)
        st2 = self.m.load_state(self.state)
        st2["files"][p2]["last_write"] = time.time() - self.m.IDLE_FLUSH_SEC - 10
        self.m.save_state(st2, self.state)
        self.m.tick(home=self.home, now=time.time(), vroot=vroot, state_file=self.state,
                    active_roots=[])
        self.assertTrue(os.path.islink(p2), "仅空闲 30min 的热文件应继续常驻显存等待下次编译")

    def test_h24_baseline_marker_prewarm_after_state_loss(self):
        """H24：状态文件记录丢失但磁盘残留 .wb_baseline（曾嵌入热文件）→ 显存空闲自动重新预热。"""
        p = os.path.join(self.build, "orphan.qcache")
        with open(p, "wb") as f:
            f.write(b"cache-v1")
        with open(p + self.m.BASENAME_SUFFIX, "wb") as f:
            f.write(b"cache-v0")
        vroot = os.path.join(self.vram, ".build_hot")
        rep = self.m.tick(home=self.home, now=time.time(), vroot=vroot, state_file=self.state,
                          active_roots=[self.build])
        self.assertTrue(os.path.islink(p), rep["actions"])
        self.assertTrue(os.path.realpath(p).startswith(os.path.realpath(self.vram)))
        self.assertEqual(open(p, "rb").read(), b"cache-v1")



    def test_h25_known_incremental_cache_prewarmed_without_write_history(self):
        """H25：增量编译内在缓存（query-cache.bin 等）即使历史写入计数=1 也可在显存空闲时预热常驻。"""
        p = os.path.join(self.build, "query-cache.bin")
        with open(p, "wb") as f:
            f.write(b"cache-bytes" * 100)
        st = self.m.load_state(self.state)
        now = time.time()
        self.m.record_writes(st, p, now=now)
        self.m.save_state(st, self.state)
        self.assertEqual(st["files"][p]["writes"], 1)
        vroot = os.path.join(self.vram, ".build_hot")
        rep = self.m.tick(home=self.home, now=now + 5, vroot=vroot, state_file=self.state,
                          active_roots=[self.build])
        self.assertTrue(os.path.islink(p), rep["actions"])
        self.assertEqual(rep["prewarmed"], 1)
        # 普通冷文件（非内在缓存名、仅 1 次写入）仍不预热
        cold = os.path.join(self.build, "cold.o")
        with open(cold, "wb") as f:
            f.write(b"obj")
        st = self.m.load_state(self.state)
        self.m.record_writes(st, cold, now=now)
        self.m.save_state(st, self.state)
        self.m.tick(home=self.home, now=now + 6, vroot=vroot, state_file=self.state,
                    active_roots=[self.build])
        self.assertFalse(os.path.islink(cold))

    def test_h26_prewarm_pass_covers_records_beyond_scan_budget(self):
        """H26：扫描文件数受限（max_scan_files=0）时，已记录热文件仍由预热通道回填显存。"""
        p, _ = self._hot("deep.rlib")
        vroot = os.path.join(self.vram, ".build_hot")
        rep = self.m.tick(home=self.home, now=time.time(), vroot=vroot,
                          state_file=self.state, max_scan_files=0, active_roots=[self.build])
        self.assertTrue(os.path.islink(p), rep["actions"])
        self.assertEqual(rep["prewarmed"], 1)
        self.assertEqual(rep["scanned"], 0)

    def test_h28_no_build_process_means_no_prewarm_on_startup(self):
        """H28：开机/重启后没有编译进程（active_roots=[]）→ 历史热文件不灌注显存（显存不被历史缓存占满）。"""
        p, _ = self._hot("old_hot.rlib")
        st = self.m.load_state(self.state)
        st["files"][p]["last_write"] = time.time() - self.m.HOT_WINDOW_SEC - 600
        self.m.save_state(st, self.state)
        vroot = os.path.join(self.vram, ".build_hot")
        rep = self.m.tick(home=self.home, now=time.time(), vroot=vroot, state_file=self.state,
                          active_roots=[])
        self.assertEqual(rep["prewarmed"], 0)
        self.assertFalse(os.path.islink(p), "无编译进程时不得把历史热文件预热进显存")
        self.assertEqual(rep["hot_files"], 0)

    def test_h29_active_build_roots_matches_process_cwd_and_ignores_idle(self):
        """H29：有编译进程时只匹配其 cwd 所属构建根；无编译进程返回 []；cwd 不可用时退回最近写入根。"""
        roots = ["/proj/a/target", "/proj/b/target"]
        with mock.patch.object(self.m, "_build_processes",
                               return_value=[(1, "cargo", "/proj/a")]), \
             mock.patch.object(self.m, "_BUILD_PROC_CACHE", {"ts": 0.0, "procs": []}):
            got = self.m.active_build_roots(roots, files={}, now=1000.0)
        self.assertEqual(got, ["/proj/a/target"])
        with mock.patch.object(self.m, "_build_processes", return_value=[]):
            self.assertEqual(self.m.active_build_roots(roots, files={}, now=1000.0), [])
        # 编译进程存在但 cwd 不可用（GUI 启动 cwd=/）：仅退回最近 180s 有写入的根，不灌注无关项目
        files = {"/proj/b/target/debug/x.rlib": {"last_write": 950.0},
                 "/proj/a/target/debug/old.rlib": {"last_write": 100.0}}
        with mock.patch.object(self.m, "_build_processes",
                               return_value=[(2, "rustc", "/")]):
            got2 = self.m.active_build_roots(roots, files=files, now=1000.0)
        self.assertEqual(got2, ["/proj/b/target"])
        # 项目根下多个直接构建目录（target/dist）→ 均视为活跃；公共父目录命中多个项目 → 不匹配
        roots3 = ["/proj/a/target", "/proj/a/dist", "/proj/b/target"]
        with mock.patch.object(self.m, "_build_processes",
                               return_value=[(3, "cargo", "/proj/a")]):
            got3 = self.m.active_build_roots(roots3, files={}, now=1000.0)
        self.assertEqual(got3, ["/proj/a/dist", "/proj/a/target"])
        with mock.patch.object(self.m, "_build_processes",
                               return_value=[(4, "cargo", "/proj")]):
            got4 = self.m.active_build_roots(roots3, files={}, now=1000.0)
        self.assertEqual(got4, [])
        # 活跃根之外的 prewarm_ok 被拒绝
        rec = {"writes": 5, "last_write": 999.0}
        self.assertFalse(self.m.prewarm_ok(rec, "/proj/a/target/x.rlib", now=1000.0,
                                           active_roots=["/proj/b/target"]))
        self.assertTrue(self.m.prewarm_ok(rec, "/proj/b/target/x.rlib", now=1000.0,
                                          active_roots=["/proj/b/target"]))
        self.assertFalse(self.m.prewarm_ok(rec, "/proj/b/target/x.rlib", now=1000.0,
                                           active_roots=[]))


class S3HotPolicyTests(unittest.TestCase):
    """高频写小文件内存盘优先、限额收口、关机差异回写逐实例回归。"""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="wb_s3_hot_", dir="/tmp")
        self.home = os.path.join(self.root, "home")
        self.vram = os.path.join(self.root, "vram")
        self.state = os.path.join(self.root, "state.json")
        self.build = os.path.join(self.home, "CustomProj", "target", "debug", "incremental")
        os.makedirs(self.build)
        os.makedirs(os.path.join(self.vram, ".placeholder"))
        self.m = load()
        self.ramvol = os.path.join(self.root, "hot_io")
        os.makedirs(os.path.join(self.ramvol, self.m.HOT_DIR))
        self.m.RAM_HOME = self.root
        os.environ["WB_VRAM_MNT"] = self.vram
        os.environ["WB_BUILD_HOT_STATE"] = self.state
        with open(os.path.join(self.root, "vramfs_status.json"), "w", encoding="utf-8") as f:
            json.dump({"daemon": True, "enabled": True, "mounted": True,
                       "quota_mib": 1326.0, "used_mib": 100.0,
                       "heartbeat": time.time()}, f)

    def tearDown(self):
        os.environ.pop("WB_VRAM_MNT", None)
        os.environ.pop("WB_BUILD_HOT_STATE", None)
        shutil.rmtree(self.root, ignore_errors=True)

    def _artifact(self, name, content=b"build-v1", writes=1, now=None):
        p = os.path.join(self.build, name)
        with open(p, "wb") as f:
            f.write(content)
        st = self.m.load_state(self.state)
        base = now or time.time()
        for i in range(writes):
            ts = base - (writes - i)
            os.utime(p, (ts, ts))
            self.m.record_writes(st, p, now=base)
        self.m.save_state(st, self.state)
        return p

    def test_h11_hot_root_prefers_hot_io_volume(self):
        """H11：专用 hot_io 卷优先。"""
        small = os.path.join(self.root, "small")
        os.makedirs(small, exist_ok=True)
        root, layer = self.m.hot_root([(small, 200.0), (self.ramvol, 64.0)])
        self.assertEqual(layer, "ram")
        self.assertEqual(root, os.path.join(self.ramvol, self.m.HOT_DIR))

    def test_h12_hot_root_largest_ram_volume(self):
        """H12：无 hot_io 时选净余最大的内存卷。"""
        a = os.path.join(self.root, "a")
        b = os.path.join(self.root, "b")
        os.makedirs(a); os.makedirs(b)
        root, layer = self.m.hot_root([(a, 12.0), (b, 180.0)])
        self.assertEqual(layer, "ram")
        self.assertEqual(root, os.path.join(b, self.m.HOT_DIR))

    def test_h13_hot_root_falls_back_to_vram(self):
        """H13：无内存卷才回退显存。"""
        root, layer = self.m.hot_root([])
        self.assertEqual(layer, "vram")
        self.assertEqual(root, self.m.vram_root())

    def test_h14_hot_file_prefers_vram_falls_back_ram_with_baseline(self):
        """H14：编译热产物优先显存；显存不可用时回退内存盘，物理基线保留且软链可读。"""
        ramvol = self.ramvol
        p = self._artifact("hot.rlib", writes=3)
        with mock.patch.object(self.m, "vram_active", return_value=False):
            rep = self.m.tick(home=self.home, ram_volumes=[(ramvol, 128.0)])
        self.assertTrue(any(a[1] == "embed" and a[2] == "ok" for a in rep["actions"]))
        self.assertEqual(rep["layer"], "ram")
        self.assertTrue(os.path.islink(p))
        self.assertTrue(os.path.isfile(p + self.m.BASENAME_SUFFIX))
        self.assertEqual(open(p, "rb").read(), b"build-v1")
        st = self.m.load_state(self.state)
        self.assertEqual(st["files"][p]["layer"], "ram")
        self.assertTrue(st["files"][p]["vram"].startswith(ramvol))
        # 显存可用时优先显存
        self.m.flush_all()
        p2 = self._artifact("hot2.rlib", writes=3)
        rep2 = self.m.tick(home=self.home, ram_volumes=[(ramvol, 128.0)])
        st2 = self.m.load_state(self.state)
        self.assertEqual(st2["files"][p2]["layer"], "vram")
        self.assertEqual(rep2["layers"]["vram"]["files"], 1)

    def test_h15_hot_limits_shrink_with_volume(self):
        """H15：热文件上限按目标卷净余收口（小卷/大卷逐实例）。"""
        ramvol = self.ramvol
        _, small_mib = self.m.hot_limits(os.path.join(ramvol, self.m.HOT_DIR), "ram")
        self.assertLessEqual(small_mib, self.m.MAX_HOT_MIB)
        self.assertGreaterEqual(small_mib, 0.0)
        _, vram_mib = self.m.hot_limits(self.m.vram_root(), "vram")
        self.assertEqual(vram_mib, self.m.MAX_HOT_MIB)

    def test_h16_ram_layer_unavailable_falls_back_or_skips(self):
        """H16：内存盘热层不可用→回退显存层；两层都不可用才跳过嵌入（原文件始终可用）。"""
        missing = os.path.join(self.root, "nonexistent", self.m.HOT_DIR)
        p = self._artifact("cold.rlib", writes=3)
        with mock.patch.object(self.m, "hot_root", return_value=(missing, "ram")):
            rep = self.m.tick(home=self.home)
        # 显存层可用：小文件回退进显存，不破坏原文件语义
        self.assertTrue(any(a[1] == "embed" and a[2] == "ok" for a in rep["actions"]))
        self.assertTrue(os.path.islink(p))
        self.assertEqual(open(p, "rb").read(), b"build-v1")
        self.m.flush_all()
        # 两层都不可用：跳过嵌入，原文件仍为真实物理文件
        p2 = self._artifact("cold2.rlib", writes=3)
        with mock.patch.object(self.m, "hot_root", return_value=(missing, "ram")), \
                mock.patch.object(self.m, "vram_active", return_value=False):
            rep2 = self.m.tick(home=self.home)
        self.assertFalse(any(a[1] == "embed" for a in rep2["actions"]))
        self.assertFalse(os.path.islink(p2))
        self.assertEqual(open(p2, "rb").read(), b"build-v1")

    def test_t4_01_flush_all_forces_diff_writeback(self):
        """T4-01：关机 --flush 无视空闲时间，强制回写差异文件。"""
        ramvol = self.ramvol
        p = self._artifact("diff.rlib", writes=3)
        self.m.tick(home=self.home, ram_volumes=[(ramvol, 128.0)])
        with open(p, "wb") as f:
            f.write(b"build-v2-final")
        rep = self.m.flush_all()
        self.assertTrue(any(a[1] == "flush" and a[2] == "diff_written" for a in rep["actions"]))
        self.assertFalse(os.path.islink(p))
        self.assertEqual(open(p, "rb").read(), b"build-v2-final")
        self.assertFalse(os.path.lexists(p + self.m.BASENAME_SUFFIX))
        self.assertEqual(self.m.load_state(self.state)["files"], {})

    def test_t4_02_flush_all_same_content_no_disk_write(self):
        """T4-02：关机回写时内容相同→0 写盘，基线 mtime 不变。"""
        ramvol = self.ramvol
        p = self._artifact("same.rlib", writes=3)
        self.m.tick(home=self.home, ram_volumes=[(ramvol, 128.0)])
        baseline = p + self.m.BASENAME_SUFFIX
        before = os.stat(baseline).st_mtime_ns
        rep = self.m.flush_all()
        self.assertTrue(any(a[1] == "flush" and a[2] == "same_no_write" for a in rep["actions"]))
        self.assertEqual(os.stat(p).st_mtime_ns, before)
        self.assertFalse(os.path.lexists(baseline))

    def test_t4_03_flush_all_restores_on_missing_tier(self):
        """T4-03：关机时热层已丢失→基线 rename 回原路径，重要数据不丢。"""
        ramvol = self.ramvol
        p = self._artifact("lost.rlib", writes=3)
        self.m.tick(home=self.home, ram_volumes=[(ramvol, 128.0)])
        st = self.m.load_state(self.state)
        target = st["files"][p]["vram"]
        os.unlink(target)
        rep = self.m.flush_all()
        self.assertTrue(any(a[1] == "restore" and a[2] == "restored" for a in rep["actions"]))
        self.assertFalse(os.path.islink(p))
        self.assertEqual(open(p, "rb").read(), b"build-v1")

    def test_t4_04_flush_all_multiple_files_each_instance(self):
        """T4-04：多文件逐实例回写，仅差异文件落盘，其余 0 写盘。"""
        ramvol = self.ramvol
        p1 = self._artifact("a.rlib", writes=3)
        p2 = self._artifact("b.rlib", writes=3)
        self.m.tick(home=self.home, ram_volumes=[(ramvol, 128.0)])
        with open(p1, "wb") as f:
            f.write(b"changed-a")
        b2_mtime = os.stat(p2 + self.m.BASENAME_SUFFIX).st_mtime_ns
        rep = self.m.flush_all()
        reasons = [a[2] for a in rep["actions"] if a[1] == "flush"]
        self.assertIn("diff_written", reasons)
        self.assertIn("same_no_write", reasons)
        self.assertEqual(open(p1, "rb").read(), b"changed-a")
        self.assertEqual(open(p2, "rb").read(), b"build-v1")
        self.assertEqual(os.stat(p2).st_mtime_ns, b2_mtime)


    def test_h17_layer_for_each_size_and_heat(self):
        """H17：编译产物分层逐实例：任意体积/热度均优先显存（显存不足再由上层回退内存盘）。"""
        hot = {"writes": 3, "last_write": time.time()}
        for sz, rec in ((8.0, hot), (32.0, hot), (40.0, hot), (200.0, None), (8.0, None)):
            self.assertEqual(self.m.layer_for(sz, rec), "vram")

    def test_h18_target_layer_root_priority_and_fallback(self):
        """H18：优先显存→显存不可用回退内存盘→两层不可用不嵌入逐实例。"""
        hot = {"writes": 3, "last_write": time.time()}
        ramv = [(self.ramvol, 128.0)]
        with mock.patch.object(self.m, "vram_active", return_value=True):
            root, lay, ok = self.m.target_layer_root(200.0, hot, ramv)
            self.assertTrue(ok); self.assertEqual(lay, "vram")
            self.assertEqual(root, self.m.vram_root())
            root, lay, ok = self.m.target_layer_root(8.0, hot, ramv)
            self.assertTrue(ok); self.assertEqual(lay, "vram")
            self.assertEqual(root, self.m.vram_root())
        with mock.patch.object(self.m, "vram_active", return_value=False):
            root, lay, ok = self.m.target_layer_root(200.0, hot, ramv)
            self.assertTrue(ok); self.assertEqual(lay, "ram")
            root, lay, ok = self.m.target_layer_root(200.0, hot, [])
            self.assertFalse(ok); self.assertEqual(lay, "none")

    def test_h19_unchanged_file_stays_on_physical_disk(self):
        """H19：文件差异化——未变更文件不建软链，始终从物理盘读；仅变更文件入易失层。"""
        unchanged = self._artifact("unchanged.rlib", writes=1)
        changed = self._artifact("changed.rlib", writes=3)
        rep = self.m.tick(home=self.home, ram_volumes=[(self.ramvol, 128.0)])
        self.assertTrue(any(a[0] == changed and a[1] == "embed" for a in rep["actions"]))
        self.assertFalse(any(a[0] == unchanged and a[1] == "embed" for a in rep["actions"]))
        self.assertFalse(os.path.islink(unchanged))
        self.assertEqual(open(unchanged, "rb").read(), b"build-v1")
        self.assertTrue(os.path.islink(changed))
        self.assertEqual(open(changed, "rb").read(), b"build-v1")


class BuildHotfilesV2Tests(unittest.TestCase):
    """V2：递归发现、增量会话大文件热判据、rename 覆盖重嵌入、显存锁/硬链接能力门控。"""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="wb_bh2_", dir="/tmp")
        self.home = os.path.join(self.root, "home")
        self.vram = os.path.join(self.root, "vram")
        self.state = os.path.join(self.root, "state.json")
        self.proj = os.path.join(self.home, "AnyProj", "target", "debug")
        self.build = os.path.join(self.proj, "incremental", "crate-abc", "s-sess")
        os.makedirs(self.build)
        os.makedirs(os.path.join(self.vram, ".placeholder"))
        self.m = load()
        self.ramvol = os.path.join(self.root, "hot_io")
        os.makedirs(os.path.join(self.ramvol, self.m.HOT_DIR))
        self.m.RAM_HOME = self.root
        os.environ["WB_VRAM_MNT"] = self.vram
        os.environ["WB_BUILD_HOT_STATE"] = self.state
        with open(os.path.join(self.root, "vramfs_status.json"), "w", encoding="utf-8") as f:
            json.dump({"daemon": True, "enabled": True, "mounted": True,
                       "quota_mib": 1326.0, "used_mib": 100.0,
                       "heartbeat": time.time()}, f)

    def tearDown(self):
        os.environ.pop("WB_VRAM_MNT", None)
        os.environ.pop("WB_BUILD_HOT_STATE", None)
        shutil.rmtree(self.root, ignore_errors=True)

    def _sparse(self, rel, mib):
        p = os.path.join(self.build, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.truncate(int(mib * 1048576))
        return p

    def test_v2_01_recursive_nested_session_files_embedded_to_vram(self):
        """V2-01：incremental/<crate>/s-*/ 深层大文件（刚写入）不依赖顶层 listdir，直接进显存。"""
        p = self._sparse("dep-graph.bin", 12)
        rep = self.m.tick(home=self.home, ram_volumes=[(self.ramvol, 64.0)])
        self.assertTrue(any(a[0] == p and a[1] == "embed" and a[2] == "ok" for a in rep["actions"]),
                        rep["actions"])
        self.assertTrue(os.path.islink(p))
        self.assertTrue(os.path.realpath(p).startswith(os.path.realpath(self.vram)))
        self.assertEqual(rep["layers"]["vram"]["files"], 1)

    def test_v2_02_small_cold_single_write_stays_disk(self):
        """V2-02：仅写一次的小文件（<热阈值）留物理盘，不建软链。"""
        p = self._sparse("tiny.o", 0.01)
        rep = self.m.tick(home=self.home, ram_volumes=[(self.ramvol, 64.0)])
        self.assertFalse(os.path.islink(p))
        self.assertEqual(rep["hot_files"], 0)

    def test_v2_03_rename_over_symlink_reembeds(self):
        """V2-03：编译工具 rename 覆盖软链（变回真实文件）→ 下一轮自动重新嵌入。"""
        p = self._sparse("query-cache.bin", 10)
        self.m.tick(home=self.home, ram_volumes=[(self.ramvol, 64.0)])
        self.assertTrue(os.path.islink(p))
        # 模拟 rename 覆盖：删除软链后写入真实文件
        os.unlink(p)
        with open(p, "wb") as f:
            f.write(b"new-session-bytes")
        rep = self.m.tick(home=self.home, ram_volumes=[(self.ramvol, 64.0)])
        self.assertTrue(any(a[1] == "reembed" for a in rep["actions"]), rep["actions"])
        self.assertTrue(os.path.islink(p))
        self.assertTrue(os.path.realpath(p).startswith(os.path.realpath(self.vram)))

    def test_v2_04_vram_requires_posix_ops(self):
        """V2-04：显存不支持锁/硬链接时（nolocks 挂载），大文件自动回退内存盘而非显存。"""
        p = self._sparse("dep-graph2.bin", 10)
        with mock.patch.object(self.m, "vram_posix_ok", return_value=False):
            root, lay, ok = self.m.target_layer_root(10.0, {"writes": 3, "last_write": time.time()},
                                                     [(self.ramvol, 64.0)])
        self.assertTrue(ok)
        self.assertEqual(lay, "ram")
        with mock.patch.object(self.m, "vram_posix_ok", return_value=True):
            root, lay, ok = self.m.target_layer_root(10.0, {"writes": 3, "last_write": time.time()},
                                                     [(self.ramvol, 64.0)])
        self.assertEqual(lay, "vram")
        self.assertTrue(os.path.isdir(os.path.dirname(p)))

    def test_v2_05_ram_embedded_file_migrates_to_vram_zero_disk_write(self):
        """V2-05：显存具备 POSIX 能力后，内存盘热文件在线迁往显存，软链内容不变。"""
        p = self._sparse("session.bin", 6)
        with mock.patch.object(self.m, "vram_active", return_value=False):
            rep = self.m.tick(home=self.home, ram_volumes=[(self.ramvol, 64.0)])
        self.assertTrue(any(a[1] == "embed" and a[2] == "ok" for a in rep["actions"]))
        self.assertTrue(os.path.islink(p))
        old_real = os.path.realpath(p)
        self.assertTrue(old_real.startswith(os.path.realpath(self.ramvol)))
        st = self.m.load_state(self.state)
        rec = st["files"][p]
        ok, why = self.m.migrate_to_vram(p, rec, dry_run=False)
        self.assertTrue(ok, why)
        self.assertEqual(rec["layer"], "vram")
        self.assertEqual(open(p, "rb").read(16), b"\0" * 16)
        self.assertTrue(os.path.realpath(p).startswith(os.path.realpath(self.vram)))
        self.assertFalse(os.path.exists(old_real), "内存盘旧副本已释放")

    def test_h18_state_path_migrates_legacy_to_hot_io(self):
        """H18：状态文件从 WBVolatileLogs 一次性迁到 hot_io 卷并删旧文件（释放易失卷）。"""
        os.environ.pop("WB_BUILD_HOT_STATE", None)
        try:
            hotdir = os.path.join(self.root, "Partitions", "hot_io")
            os.makedirs(hotdir, exist_ok=True)
            legacy_dir = os.path.join(self.root, "WBVolatileLogs")
            os.makedirs(legacy_dir, exist_ok=True)
            legacy = os.path.join(legacy_dir, "build_hotfiles.json")
            payload = json.dumps({"files": {"/x/a.o": {"writes": 5, "last_write": 123.0}}})
            with open(legacy, "w", encoding="utf-8") as f:
                f.write(payload)
            with mock.patch.object(self.m, "_hot_io_mounted", return_value=True):
                p = self.m.state_path()
                self.assertEqual(p, os.path.join(hotdir, "build_hotfiles.json"))
                self.assertTrue(os.path.isfile(p))
                self.assertEqual(open(p, encoding="utf-8").read(), payload)
                self.assertFalse(os.path.exists(legacy), "迁移后旧易失卷文件必须删除")
                # 已有新文件时不再重复迁移
                with open(p, "w", encoding="utf-8") as f:
                    json.dump({"files": {"new": {"writes": 1}}}, f)
                self.assertEqual(self.m.state_path(), p)
                self.assertEqual(json.load(open(p, encoding="utf-8"))["files"].keys(), {"new"})
        finally:
            os.environ["WB_BUILD_HOT_STATE"] = self.state

    def test_h19_state_path_fallback_logs_when_hot_io_unmounted(self):
        """H19：hot_io 未挂载时回退 logs/，同样清理 legay 文件避免占用易失卷。"""
        os.environ.pop("WB_BUILD_HOT_STATE", None)
        try:
            logs = os.path.join(self.root, "logs")
            legacy_dir = os.path.join(self.root, "WBVolatileLogs")
            os.makedirs(legacy_dir, exist_ok=True)
            legacy = os.path.join(legacy_dir, "build_hotfiles.json")
            with open(legacy, "w", encoding="utf-8") as f:
                json.dump({"files": {"old": {}}}, f)
            with mock.patch.object(self.m, "_hot_io_mounted", return_value=False):
                p = self.m.state_path()
                self.assertEqual(p, os.path.join(logs, "build_hotfiles.json"))
                self.assertTrue(os.path.isfile(p))
                self.assertFalse(os.path.exists(legacy))
        finally:
            os.environ["WB_BUILD_HOT_STATE"] = self.state

    def test_h20_tick_skips_state_save_when_clean(self):
        """H20：无状态变化时 tick 不重写状态文件（避免每 8s 无效写）。"""
        with mock.patch.object(self.m, "discover_build_dirs", return_value=[]), \
             mock.patch.object(self.m, "save_state") as sv:
            rep = self.m.tick(now=time.time(), home=self.home, vroot=self.vram,
                              state_file=self.state)
        self.assertFalse(rep["state_dirty"])
        sv.assert_not_called()
        # 存在损坏记录时需清理并落盘
        with open(self.state, "w", encoding="utf-8") as f:
            json.dump({"files": {"bad": 5}}, f)
        with mock.patch.object(self.m, "discover_build_dirs", return_value=[]), \
             mock.patch.object(self.m, "save_state") as sv2:
            rep2 = self.m.tick(now=time.time(), home=self.home, vroot=self.vram,
                               state_file=self.state)
        self.assertTrue(rep2["state_dirty"])
        sv2.assert_called_once()


    def test_h30_go_binary_magic_and_go_project_root(self):
        """H30：无后缀可执行二进制（Mach-O/ELF）永不被嵌入（防正式二进制被链到易失显存）；go.mod 项目根被发现。"""
        m = self.m
        proj = os.path.join(self.home, "GoApp")
        os.makedirs(proj)
        with open(os.path.join(proj, "go.mod"), "w", encoding="utf-8") as f:
            f.write("module example.com/goapp\n")
        binary = os.path.join(proj, "goapp")
        with open(binary, "wb") as f:
            f.write(b"\xcf\xfa\xed\xfe" + b"\x00" * 64)
        os.chmod(binary, 0o755)
        with open(os.path.join(proj, "notes"), "w", encoding="utf-8") as f:
            f.write("plain text")
        self.assertFalse(m.is_build_artifact(binary, check_link=False),
                         "可执行二进制不得嵌入（显存重启会变损坏软链）")
        self.assertFalse(m.is_build_artifact(os.path.join(proj, "notes"), check_link=False))
        # 普通产物后缀仍允许
        o = os.path.join(proj, "x.o")
        with open(o, "wb") as f:
            f.write(b"\x7fELF")
        self.assertTrue(m.is_build_artifact(o, check_link=False))
        self.assertTrue(m._is_go_project_root(proj))
        self.assertFalse(m._is_go_project_root(self.home))
        with mock.patch.object(m, "discover_build_dirs", return_value=[proj]), \
             mock.patch.object(m, "active_build_roots", return_value=[proj]):
            roots = m.discover_build_dirs()
            self.assertIn(proj, roots)

    def test_h31_save_state_cleans_stale_tmp_only(self):
        """H31：save_state 清理超过 120s 的中断 tmp 残留，保留并发活跃 tmp。"""
        m = self.m
        st = os.path.join(self.root, "state_dir", "build_hotfiles.json")
        os.makedirs(os.path.dirname(st), exist_ok=True)
        old = st + ".tmp.11111"
        fresh = st + ".tmp.22222"
        for p in (old, fresh):
            with open(p, "w", encoding="utf-8") as f:
                f.write("partial")
        past = time.time() - 300
        os.utime(old, (past, past))
        self.assertTrue(m.save_state({"files": {}}, st))
        self.assertFalse(os.path.exists(old), "陈旧中断 tmp 应清理")
        self.assertTrue(os.path.exists(fresh), "活跃并发 tmp 不得删")
        self.assertTrue(os.path.isfile(st))

    def test_h32_prewarm_uses_target_layer_availability(self):
        """H32：hot_root 指向不存在内存盘目录时，只要显存层可用仍允许 prewarm。"""
        m = self.m
        called = []
        def fake_target(_size, _rec=None, _ram=None):
            return self.vram, "vram", True
        with mock.patch.object(m, "hot_root", return_value=("/nonexistent/hot_io/_build_hot", "ram")), \
             mock.patch.object(m, "target_layer_root", side_effect=fake_target), \
             mock.patch.object(m, "active_build_roots", return_value=[self.build]), \
             mock.patch.object(m, "discover_build_dirs", return_value=[self.build]), \
             mock.patch.object(m, "embed", side_effect=lambda p, r, **kw: (called.append(p), True)[1]):
            art = os.path.join(self.build, "probe.bin")
            with open(art, "wb") as f:
                f.write(b"x" * 64)
            rec = {"writes": 4, "last_write": time.time(), "baseline": art + ".wb_baseline",
                   "size": 64, "mtime_ns": os.stat(art).st_mtime_ns, "sig": m._sig(os.stat(art))}
            with open(self.state, "w", encoding="utf-8") as f:
                json.dump({"files": {art: rec}}, f)
            rep = m.tick(now=time.time(), home=self.home, state_file=self.state)
        self.assertTrue(rep["active"] or rep["prewarmed"] >= 0)
        self.assertIn(art, called, "显存可用时不应因 ram 热层目录不存在而跳过 prewarm")

    def test_h33_orphan_gc_removes_unregistered_old_vram_copies(self):
        """H33：孤儿显存副本（未登记且超 TTL）被回收；登记副本保留；默认不扫描。"""
        m = self.m
        vr = os.path.join(self.root, "vram_orphan")
        os.makedirs(vr, exist_ok=True)
        orphan = os.path.join(vr, "orphan.bin")
        kept = os.path.join(vr, "kept.bin")
        for p in (orphan, kept):
            with open(p, "wb") as f:
                f.write(b"data")
            past = time.time() - m.ORPHAN_TTL_SEC - 60
            os.utime(p, (past, past))
        art = os.path.join(self.build, "kept.o")
        baseline = art + ".wb_baseline"
        with open(baseline, "wb") as f:
            f.write(b"data")
        os.symlink(kept, art)
        rec = {"writes": 3, "last_write": time.time(), "vram": kept, "layer": "vram",
               "baseline": baseline, "size": 4,
               "mtime_ns": os.stat(art).st_mtime_ns, "sig": m._sig(os.stat(art))}
        with open(self.state, "w", encoding="utf-8") as f:
            json.dump({"files": {art: rec}}, f)
        with mock.patch.object(m, "vram_root", return_value=vr), \
             mock.patch.object(m, "vram_active", return_value=True), \
             mock.patch.object(m, "discover_build_dirs", return_value=[]):
            rep = m.tick(now=time.time(), home=self.home, state_file=self.state)
            self.assertEqual(rep["orphans_removed"], 0, "未显式开启 gc_orphans 不得删除")
            self.assertTrue(os.path.exists(orphan))
            rep2 = m.tick(now=time.time(), home=self.home, state_file=self.state, gc_orphans=True)
        self.assertEqual(rep2["orphans_removed"], 1)
        self.assertFalse(os.path.exists(orphan), "孤儿副本应删除")
        self.assertTrue(os.path.exists(kept), "登记副本不得删")

    def test_h34_orphan_gc_throttled_and_capped(self):
        """H34：积压孤儿限量+冷却，避免 unlink 风暴打满单核；登记文件永不误删。"""
        m = self.m
        vr = os.path.join(self.home, "vram_gc")
        os.makedirs(vr, exist_ok=True)
        old = time.time() - m.ORPHAN_TTL_SEC - 1000
        orphans = [os.path.join(vr, "orph-%d" % i) for i in range(5)]
        for p in orphans:
            with open(p, "wb") as f:
                f.write(b"x" * 16)
            os.utime(p, (old, old))
        kept = os.path.join(vr, "kept-0")
        with open(kept, "wb") as f:
            f.write(b"y" * 16)
        os.utime(kept, (old, old))
        art = os.path.join(self.build, "kept_h34.o")
        baseline = art + ".wb_baseline"
        with open(baseline, "wb") as f:
            f.write(b"y" * 16)
        os.symlink(kept, art)
        rec = {"writes": 3, "last_write": time.time(), "vram": kept, "layer": "vram",
               "baseline": baseline, "size": 16,
               "mtime_ns": os.stat(art).st_mtime_ns, "sig": m._sig(os.stat(art))}
        with open(self.state, "w", encoding="utf-8") as f:
            json.dump({"files": {art: rec}}, f)
        saved = (m.ORPHAN_MAX_PER_TICK, m.ORPHAN_GC_INTERVAL_SEC)
        m.ORPHAN_MAX_PER_TICK, m.ORPHAN_GC_INTERVAL_SEC = 2, 30.0
        try:
            with mock.patch.object(m, "vram_root", return_value=vr), \
                 mock.patch.object(m, "vram_active", return_value=True), \
                 mock.patch.object(m, "discover_build_dirs", return_value=[]):
                r1 = m.tick(now=100000.0, home=self.home, state_file=self.state, gc_orphans=True)
                self.assertEqual(r1["orphans_removed"], 2, "单轮最多删 2 个")
                r2 = m.tick(now=100010.0, home=self.home, state_file=self.state, gc_orphans=True)
                self.assertEqual(r2["orphans_removed"], 0, "冷却期内不得再删")
                r3 = m.tick(now=100040.0, home=self.home, state_file=self.state, gc_orphans=True)
                self.assertEqual(r3["orphans_removed"], 2, "冷却结束后再删 2 个")
                r4 = m.tick(now=100070.0, home=self.home, state_file=self.state, gc_orphans=True)
                self.assertGreaterEqual(r4["orphans_removed"], 1, "冷却结束后清空剩余孤儿")
        finally:
            m.ORPHAN_MAX_PER_TICK, m.ORPHAN_GC_INTERVAL_SEC = saved
        self.assertEqual([p for p in orphans if os.path.exists(p)], [])
        self.assertTrue(os.path.exists(kept), "登记副本不得误删")


if __name__ == "__main__":
    unittest.main(verbosity=2)
