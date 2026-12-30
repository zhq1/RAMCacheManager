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


if __name__ == "__main__":
    unittest.main(verbosity=2)
