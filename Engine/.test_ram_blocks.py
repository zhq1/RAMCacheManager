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
        p.place_dir("wechat-yo", 20 * mib)
        self.assertEqual([b["size_mib"] for b in p.blocks()], [64, 128],
                         "小块不够才开大块（64→128）")
        self.assertEqual(p.state["index"]["wechat-yo"]["block"], "b1")
        self.assertEqual(self.backend.mounts, ["b0", "b1"])
        # 读隔离：每个目录通过索引落到各自块的物理目录
        phys = {name: p.resolve(name) for name in ("qq-pic", "wechat-yo")}
        self.assertTrue(phys["qq-pic"].startswith(p.block_by_id("b0")["mount"]))
        self.assertTrue(phys["wechat-yo"].startswith(p.block_by_id("b1")["mount"]))
        for name in phys:
            self.assertTrue(os.path.islink(p.logical_path(name)))
            self.assertEqual(os.readlink(p.logical_path(name)),
                             os.path.join("blocks", p.state["index"][name]["block"], name))
            with open(os.path.join(p.logical_path(name), "data.bin"), "wb") as f:
                f.write(("hello-" + name).encode())
            with open(os.path.join(phys[name], "data.bin"), "rb") as f:
                self.assertEqual(f.read().decode(), "hello-" + name)
        # 清空 b1 目录 -> 收缩卸载/detach 并释放块；基础块保留
        self.assertTrue(p.remove_dir("wechat-yo"))
        released = p.shrink()
        self.assertEqual(released, ["b1"])
        self.assertEqual([b["id"] for b in p.blocks()], ["b0"])
        self.assertIn("b1", self.backend.unmounts)
        self.assertFalse(os.path.lexists(p.logical_path("wechat-yo")))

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
