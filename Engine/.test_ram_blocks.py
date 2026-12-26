#!/usr/bin/env python3
"""分块内存池测试：小块起始、按需开大块、目录索引分片、读取隔离、收缩释放与只读 CLI。"""
import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEPS = os.path.join(ROOT, "Engine")


def load():
    spec = importlib.util.spec_from_file_location("wb_ram_blocks_test",
                                                  os.path.join(DEPS, ".ram_blocks.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeBackend:
    def __init__(self):
        self.mounts = []
        self.unmounts = []

    def mount(self, block):
        os.makedirs(block["mount"], exist_ok=True)
        block["device"] = "fake-" + block["id"]
        self.mounts.append(block["id"])

    def unmount(self, block):
        self.unmounts.append(block["id"])
        shutil.rmtree(block["mount"], ignore_errors=True)

    def is_mounted(self, block):
        return os.path.isdir(block["mount"])


class TestBlockPool(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "pool")
        self.m = load()
        self.backend = FakeBackend()
        self.pool = self.m.BlockPool(self.root, backend=self.backend,
                                     start_mib=64, tiers=(64, 128, 256, 512))

    def tearDown(self):
        self.tmp.cleanup()

    def test_k01_starts_small_grows_and_shrinks_on_demand(self):
        p = self.pool
        self.assertEqual(p.blocks(), [], "初始不挂载任何块（只读规划）")
        p.ensure_started()
        self.assertEqual([b["size_mib"] for b in p.blocks()], [64], "从小块 64MiB 开始")
        self.assertEqual(self.backend.mounts, ["b0"])
        mib = 1048576
        # 3 个目录各需 20MiB -> 小块装满 60MiB
        for name in ("qq-pic", "qq-emoji", "chrome-default"):
            p.place_dir(name, 20 * mib)
        self.assertEqual(len(p.blocks()), 1, "小块可容纳时不新开大块")
        self.assertEqual(p.status()["blocks"][0]["reserved_mib"], 60.0)
        # 第 4 个目录放不下 -> 自动开下一档 128MiB 大块
        p.place_dir("wechat-beta", 20 * mib)
        self.assertEqual([b["size_mib"] for b in p.blocks()], [64, 128],
                         "小块不够才开大块（64→128）")
        self.assertEqual(p.state["index"]["wechat-beta"]["block"], "b1")
        self.assertEqual(self.backend.mounts, ["b0", "b1"])
        # 读隔离：每个目录通过索引落到各自块的物理目录
        phys = {name: p.resolve(name) for name in ("qq-pic", "wechat-beta")}
        self.assertTrue(phys["qq-pic"].startswith(p.block_by_id("b0")["mount"]))
        self.assertTrue(phys["wechat-beta"].startswith(p.block_by_id("b1")["mount"]))
        for name in phys:
            self.assertTrue(os.path.islink(p.logical_path(name)))
            self.assertEqual(os.readlink(p.logical_path(name)),
                             os.path.join("blocks", p.state["index"][name]["block"], name))
            with open(os.path.join(p.logical_path(name), "data.bin"), "wb") as f:
                f.write(("hello-" + name).encode())
            with open(os.path.join(phys[name], "data.bin"), "rb") as f:
                self.assertEqual(f.read().decode(), "hello-" + name)
        # 清空 b1 目录 -> 收缩卸载/detach 并释放块；基础块保留
        self.assertTrue(p.remove_dir("wechat-beta"))
        released = p.shrink()
        self.assertEqual(released, ["b1"])
        self.assertEqual([b["id"] for b in p.blocks()], ["b0"])
        self.assertIn("b1", self.backend.unmounts)
        self.assertFalse(os.path.lexists(p.logical_path("wechat-beta")))

    def test_k02_shrink_migrates_entries_and_keeps_index_consistent(self):
        p = self.pool
        mib = 1048576
        for name in ("a", "b", "c"):
            p.place_dir(name, 20 * mib)
        p.place_dir("d", 20 * mib)
        self.assertEqual(p.state["index"]["d"]["block"], "b1")
        with open(os.path.join(p.logical_path("d"), "keep.txt"), "wb") as f:
            f.write(b"payload")
        # 释放基础块空间后收缩：b1 的目录迁回 b0，再卸载 b1
        self.assertTrue(p.remove_dir("a"))
        self.assertTrue(p.remove_dir("b"))
        released = p.shrink()
        self.assertEqual(released, ["b1"])
        self.assertEqual(p.state["index"]["d"]["block"], "b0")
        self.assertEqual(p.resolve("d"), os.path.join(p.block_by_id("b0")["mount"], "d"))
        with open(os.path.join(p.logical_path("d"), "keep.txt"), "rb") as f:
            self.assertEqual(f.read(), b"payload")
        self.assertEqual(len(p.blocks()), 1)
        self.assertIn("b1", self.backend.unmounts)
        # 持久化后重新加载索引仍可解析
        p2 = self.m.BlockPool(self.root, backend=FakeBackend(), start_mib=64,
                              tiers=(64, 128, 256, 512))
        self.assertEqual(p2.resolve("d"), p.resolve("d"))
        self.assertEqual(p2.resolve("a"), None)

    def test_k03_gc_invalid_names_cli_readonly_and_persist(self):
        p = self.pool
        for bad in ("", "../escape", "a/b", ".hidden", "blocks", ".."):
            with self.assertRaises(ValueError, msg=bad):
                p.place_dir(bad)
        p.place_dir("ok", 0)
        shutil.rmtree(p.resolve("ok"))
        removed = p.gc()
        self.assertEqual(removed, ["ok"])
        self.assertNotIn("ok", p.state["index"])
        self.assertFalse(os.path.lexists(p.logical_path("ok")))
        # CLI：--status 只读，不创建状态；修改无 --apply 返回 2 且不变更
        state = os.path.join(self.tmp.name, "cli.state.json")
        r = subprocess.run(["/usr/bin/python3", "-B", os.path.join(DEPS, ".ram_blocks.py"),
                            "--root", self.root, "--state", state, "--status"],
                           capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertEqual(d["blocks"], [])
        r2 = subprocess.run(["/usr/bin/python3", "-B", os.path.join(DEPS, ".ram_blocks.py"),
                             "--root", self.root, "--state", state, "--place", "x"],
                            capture_output=True, text=True, timeout=20)
        self.assertEqual(r2.returncode, 2, "未显式 --apply 拒绝修改")
        self.assertIn("dry_run", r2.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.root, "x")))
        # 分块引擎源码契约：不依赖单卷在线 resize；真实后端存在 detach 释放
        with open(os.path.join(DEPS, ".ram_blocks.py"), encoding="utf-8") as sf:
            src = sf.read()
        for token in ("class HdiutilBackend", "hdiutil", "detach", "newfs_hfs",
                      "def shrink", "def gc", "def place_dir", "def resolve",
                      "ram://", "--apply"):
            self.assertIn(token, src)


    def test_k04_borrows_spare_from_existing_blocks_before_adding(self):
        """空间块不够时先借用其它已有块剩余空间（迁移腾挪），不轻易新增块。"""
        p = self.pool
        mib = 1048576
        # b0(64): s=8 + m=40 -> 已用 48，剩 16
        p.place_dir("s", 8 * mib)
        p.place_dir("m", 40 * mib)
        with open(os.path.join(p.logical_path("s"), "keep.txt"), "wb") as f:
            f.write(b"small-payload")
        # b1(128): c+d+e=120 -> 剩 8
        for name in ("c", "d", "e"):
            p.place_dir(name, 40 * mib)
        self.assertEqual([b["id"] for b in p.blocks()], ["b0", "b1"])
        # 新目录需 14MiB(+4MiB 余量=18MiB)：单块都不够，但两块合计空闲 24MiB 足够
        p.place_dir("g", 14 * mib)
        self.assertEqual([b["id"] for b in p.blocks()], ["b0", "b1"],
                         "借用已有块腾挪后不应新增块")
        self.assertEqual(p.state["index"]["g"]["block"], "b0",
                         "把 b0 的小目录迁到 b1 腾出空间后，新目录落入 b0")
        self.assertEqual(p.state["index"]["s"]["block"], "b1",
                         "小目录 s 被借用到 b1 的剩余空间")
        # 迁移后 symlink 与数据保持一致
        for name in ("s", "m", "g"):
            self.assertEqual(os.readlink(p.logical_path(name)),
                             os.path.join("blocks", p.state["index"][name]["block"], name))
        with open(os.path.join(p.logical_path("s"), "keep.txt"), "rb") as f:
            self.assertEqual(f.read(), b"small-payload")
        self.assertIn("free_total_mib", p.status())

    def test_k05_adds_block_only_when_total_free_insufficient(self):
        """所有已有块剩余空间之和也不够时才新开块，且迁移失败不留脏索引。"""
        p = self.pool
        mib = 1048576
        p.place_dir("s", 8 * mib)
        p.place_dir("m", 40 * mib)
        for name in ("c", "d", "e"):
            p.place_dir(name, 40 * mib)
        # 需 40MiB(+4=44)：总空闲 24MiB < 44 -> 必须新开块
        p.place_dir("huge", 40 * mib)
        self.assertEqual(len(p.blocks()), 3, "总空闲不足才新增块")
        self.assertEqual(p.state["index"]["huge"]["block"], p.blocks()[2]["id"])
        self.assertEqual(p.state["index"]["s"]["block"], "b0", "无需借用时不应搬移目录")
        # 持久化重载后索引与物理目录一致
        p2 = self.m.BlockPool(self.root, backend=FakeBackend(), start_mib=64,
                              tiers=(64, 128, 256, 512))
        self.assertEqual(p2.resolve("huge"), p.resolve("huge"))
        self.assertEqual(p2.resolve("s"), p.resolve("s"))


class TestDynamicMemoryAndGuard(unittest.TestCase):
    """动态内存：跨块子项溢出借用 + 收缩卸载 + 内存/swap 防线。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "pool")
        self.m = load()
        self.m.HEADROOM_BYTES = 1 * self.m.MIB
        self.backend = FakeBackend()

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, pool, name, rel, size_mib):
        p = os.path.join(pool.logical_path(name), rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(b"x" * (size_mib * 1024 * 1024))
        return p

    def test_k06_spills_subdirs_to_other_blocks_with_symlink_no_new_block(self):
        m = self.m
        p = m.BlockPool(self.root, backend=self.backend, start_mib=16, tiers=(16, 32, 64))
        p.ensure_started()                       # b0=16
        p.place_dir("a", 8 * m.MIB)
        self._write(p, "a", "f.bin", 8)          # b0 used 8 / free 8
        p.place_dir("big", 20 * m.MIB)           # b0 放不下 -> 新开 b1=32
        self.assertEqual(len(p.blocks()), 2)
        self.assertEqual(p.state["index"]["big"]["block"], "b1")
        self._write(p, "big", "d1/x.bin", 5)
        self._write(p, "big", "d2/y.bin", 15)    # b1 used 20 / free 12
        # c 需要 13(+1 headroom)=14：单块都放不下，但 b0(8)+b1(12) 足够 -> 借用，不新开块
        p.place_dir("c", 13 * m.MIB)
        self.assertEqual(len(p.blocks()), 2, "总剩余足够时不得新增块")
        self.assertEqual(p.state["index"]["c"]["block"], "b1")
        # d1 被溢出迁移到 b0 的 __spill__ 区，原位置是软链，读取不中断
        spilled = p.state.get("spills", [])
        self.assertTrue(any(r["entry"] == "big" and r["dst_block"] == "b0" for r in spilled), spilled)
        d1 = os.path.join(p.logical_path("big"), "d1")
        self.assertTrue(os.path.islink(d1), "溢出子项必须以软链回原路径")
        with open(os.path.join(d1, "x.bin"), "rb") as f:
            self.assertEqual(len(f.read()), 5 * 1024 * 1024)
        # 运行中追加容量也走借用/溢出，不新增块
        g = p.grow("c", 2 * m.MIB)
        self.assertTrue(g["ok"], g)
        self.assertFalse(g["added_block"])
        self.assertEqual(len(p.blocks()), 2)
        # 释放空间后收缩 b1：剩余壳目录（含绝对软链）迁到 b0，b1 卸载释放物理内存
        b1 = p.block_by_id("b1")
        shutil.rmtree(os.path.join(b1["mount"], "big", "d2"), ignore_errors=True)
        p.remove_dir("c")
        released = p.shrink()
        self.assertIn("b1", released, p.status())
        self.assertEqual([b["id"] for b in p.blocks()], ["b0"])
        with open(os.path.join(p.logical_path("big"), "d1", "x.bin"), "rb") as f:
            self.assertEqual(len(f.read()), 5 * 1024 * 1024, "收缩后溢出数据仍可读")

    def test_k07_memory_swap_guard_refuses_new_block(self):
        m = self.m
        env = {"WB_RAM_MEM_PHYS_MIB": "16384", "WB_RAM_MEM_AVAIL_MIB": "1400",
               "WB_RAM_MEM_SWAP_USED_MIB": "0", "WB_RAM_MEM_SWAPOUT_PPS": "0",
               "WB_RAM_MEM_SWAPIN_PPS": "0"}
        old = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        try:
            p = m.BlockPool(self.root, backend=self.backend, guard=True,
                            start_mib=64, tiers=(64, 128))
            with self.assertRaises(MemoryError):
                p.add_block(tier=0)
            self.assertEqual(p.blocks(), [])
            self.assertEqual(p.state.get("memory_refused"), 1)
            # 可用内存恢复后才允许建块
            os.environ["WB_RAM_MEM_AVAIL_MIB"] = "8000"
            b = p.add_block(tier=0)
            self.assertEqual(b["size_mib"], 64)
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        # 总上限约束
        p2 = m.BlockPool(self.root + "2", backend=self.backend, guard=False,
                         start_mib=64, tiers=(64, 128), max_total_mib=64)
        p2.add_block(tier=0)
        with self.assertRaises(MemoryError):
            p2.add_block(tier=1)
        self.assertEqual(len(p2.blocks()), 1)

    def test_k08_memguard_parsers_and_budget(self):
        mg = load_memguard()
        vm = mg.parse_vm_stat(
            "Mach Virtual Memory Statistics: (page size of 4096 bytes)\n"
            "Pages free:                               1000.\n"
            "Pages inactive:                           2000.\n"
            "Pages speculative:                         500.\n"
            "Swapins:                                1160091.\n"
            "Swapouts:                               1912304.\n")
        self.assertEqual(vm["avail_mib"], round(3500 * 4096 / 1048576.0, 1))
        self.assertEqual(vm["swapouts"], 1912304)
        self.assertEqual(vm["swapins"], 1160091)
        sw = mg.parse_swapusage("total = 4096.00M  used = 1024.00M  free = 3072.00M  (encrypted)")
        self.assertEqual(sw["used_mib"], 1024.0)
        env = {"WB_RAM_MEM_PHYS_MIB": "16384", "WB_RAM_MEM_AVAIL_MIB": "6000",
               "WB_RAM_MEM_SWAP_USED_MIB": "0", "WB_RAM_MEM_SWAPOUT_PPS": "0",
               "WB_RAM_MEM_SWAPIN_PPS": "0"}
        old = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        try:
            ok, info = mg.allow_grow(128)
            self.assertTrue(ok, info)
            self.assertEqual(info["level"], "NORMAL")
            ok2, info2 = mg.allow_grow(6000)
            self.assertFalse(ok2, info2)
            # 关键口径：swap 已用存量高 ≠ 正在频繁换页；只要没有活跃换出，不因此禁止扩容
            os.environ["WB_RAM_MEM_SWAP_USED_MIB"] = "2500"
            ok3, info3 = mg.allow_grow(64)
            self.assertTrue(ok3, info3)
            self.assertEqual(info3["level"], "NORMAL")
            self.assertEqual(info3["swap_used_mib"], 2500.0)
            # 活跃向 swap 换出（>=128页/s）才禁止扩容，并给出 swap 原因
            os.environ["WB_RAM_MEM_SWAPOUT_PPS"] = "300"
            ok4, info4 = mg.allow_grow(64)
            self.assertFalse(ok4, info4)
            self.assertIn(info4["level"], ("PRESSURE", "CRITICAL"))
            self.assertTrue(info4["swap_active"])
            self.assertIn("swap", info4["reason"])
            # 轻度换出（50页/s）降为 CAUTION，额度减半但仍非封死
            os.environ["WB_RAM_MEM_SWAPOUT_PPS"] = "50"
            ok5, info5 = mg.allow_grow(64)
            self.assertTrue(ok5, info5)
            self.assertEqual(info5["level"], "CAUTION")

        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def load_memguard():
    spec = importlib.util.spec_from_file_location(
        "wb_ram_memguard_test", os.path.join(ROOT, "Engine", ".ram_memguard.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


if __name__ == "__main__":
    unittest.main(verbosity=2)
