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

    # --- H05/H06：空闲后仅回写差异 ---
    def test_h05_idle_flushes_only_diff_files(self):
        """H05：两个热文件仅一个被编译改写 → 只有差异化文件写回硬盘。"""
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
        self.assertFalse(os.path.islink(p1))
        self.assertEqual(os.stat(p2).st_mtime_ns, m2)  # 未差异文件零写盘
        self.assertTrue(any(a[0] == p2 and a[1] == "flush" and a[2] == "same_no_write"
                            for a in rep["actions"]))

    def test_h06_idle_same_content_zero_write(self):
        """H06：空闲且内容相同 → 0 写盘，仅清理显存副本。"""
        p, _ = self._hot("same.o")
        vroot = os.path.join(self.vram, ".build_hot")
        self.m.tick(home=self.home,vroot=vroot, state_file=self.state)
        st = self.m.load_state(self.state)
        b_mtime = os.stat(p + self.m.BASENAME_SUFFIX).st_mtime_ns
        st["files"][p]["last_write"] = time.time() - self.m.IDLE_FLUSH_SEC - 10
        self.m.save_state(st, self.state)
        rep = self.m.tick(home=self.home,vroot=vroot, state_file=self.state)
        self.assertTrue(any(a[1] == "flush" and a[2] == "same_no_write" for a in rep["actions"]))
        self.assertEqual(os.stat(p).st_mtime_ns, b_mtime)
        self.assertFalse(os.path.islink(p))

    # --- H07：显存丢失自愈 ---
    def test_h07_vram_loss_restores_baseline(self):
        """H07：显存目标丢失 → 基线 rename 回原路径，程序不中断。"""
        p, _ = self._hot("lost.rlib")
        vroot = os.path.join(self.vram, ".build_hot")
        self.m.tick(home=self.home,vroot=vroot, state_file=self.state)
        st = self.m.load_state(self.state)
        os.unlink(st["files"][p]["vram"])
        rep = self.m.tick(home=self.home,vroot=vroot, state_file=self.state)
        self.assertTrue(any(a[1] == "restore" and a[2] == "restored" for a in rep["actions"]))
        self.assertTrue(os.path.isfile(p))
        self.assertFalse(os.path.islink(p))
        self.assertTrue(os.path.isfile(p))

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
