#!/usr/bin/env python3
"""增量编译缓存（本地文件锁/硬链接）分层与热构建内存盘回退回归。"""
import importlib.util
import json
import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class BuildRamTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = load("wb_vram_tier_build_test", ".ram_vram_tier.py")

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="wb_br_", dir="/tmp")
        self.home = os.path.join(self.root, "home")
        self.vram = os.path.join(self.root, "vram")
        self.ram = os.path.join(self.root, "ram")
        self.state = os.path.join(self.root, "state")
        for d in (self.home, self.vram, self.ram, self.state):
            os.makedirs(d, exist_ok=True)
        os.environ["WB_RAM_HOME"] = self.state
        os.environ["WB_VRAM_MNT"] = self.vram
        os.environ["WB_RAM_MNT"] = self.ram
        os.environ["WB_VRAM_TIER_TEST_MOUNT"] = "1"
        os.environ["WB_VRAM_TIER_ONLY_CUSTOM"] = "1"
        os.environ["WB_VRAM_TIER_STATUS"] = os.path.join(self.state, "vramfs_status.json")
        os.environ["WB_VRAM_TIER_STATE"] = os.path.join(self.state, "vram_tier.json")
        os.environ["WB_VRAM_TIER_REPORT"] = os.path.join(self.state, "vram_tier_report.json")
        os.environ["WB_VRAM_TIER_SCAN_HOME"] = self.home
        os.environ["WB_VRAM_TIER_MEM_AVAIL_MIB"] = "4096"
        os.environ["WB_VRAM_TIER_SWAP_USED_MIB"] = "0"

    def tearDown(self):
        for k in list(os.environ):
            if k.startswith("WB_VRAM_TIER_") or k in ("WB_RAM_HOME", "WB_VRAM_MNT", "WB_RAM_MNT"):
                os.environ.pop(k, None)
        shutil.rmtree(self.root, ignore_errors=True)

    def _status(self, quota=512.0, used=10.0):
        now = time.time()
        d = {"daemon": True, "enabled": True, "mounted": True, "quota_mib": quota,
             "used_mib": used, "updated": now, "heartbeat": now, "hard_limit_mib": quota}
        with open(os.environ["WB_VRAM_TIER_STATUS"], "w", encoding="utf-8") as f:
            json.dump(d, f)

    # ---------- 纯函数/判定 ----------
    def test_01_needs_local_fs_and_dir_contains(self):
        m = self.m
        self.assertTrue(m._needs_local_fs("/x/target/debug/incremental/wb-1"))
        self.assertTrue(m._needs_local_fs("/x/target/debug/incremental"))
        self.assertFalse(m._needs_local_fs("/x/target/debug/build/foo"))
        tgt = os.path.join(self.home, "proj", "target")
        os.makedirs(os.path.join(tgt, "debug", "incremental", "wb-1"), exist_ok=True)
        os.makedirs(os.path.join(tgt, "debug", "build", "foo"), exist_ok=True)
        self.assertTrue(m._dir_contains_local_build(tgt))
        self.assertTrue(m._dir_contains_local_build(os.path.join(tgt, "debug")))
        self.assertFalse(m._dir_contains_local_build(os.path.join(tgt, "debug", "build")))

    def test_02_plan_target_local_fs_never_vram(self):
        m = self.m
        prof = {"total_bytes": 400 << 20, "vram_fit": 0.9}
        tier, why = m._plan_target(prof, "cold", True, 1000.0, 5000.0, True, 5000.0, 400.0,
                                   local_fs=True, build_like=True)
        self.assertEqual(tier, "ram")
        self.assertIn("本地文件锁", why)
        tier, why = m._plan_target(prof, "cold", True, 1000.0, 5000.0, True, 10.0, 400.0,
                                   local_fs=True, build_like=True)
        self.assertEqual(tier, "disk")
        self.assertNotEqual(tier, "vram")

    def test_03_plan_target_build_like_skips_cooldown(self):
        m = self.m
        prof = {"total_bytes": 200 << 20, "vram_fit": 0.9, "newest_mtime": 990.0}
        tier, why = m._plan_target(prof, "cold", True, 1000.0, 5000.0, True, 0.0, 200.0,
                                   build_like=True)
        self.assertEqual(tier, "vram")
        tier, why = m._plan_target(prof, "cold", True, 1000.0, 5000.0, True, 0.0, 200.0,
                                   build_like=False)
        self.assertEqual(tier, "disk")
        self.assertIn("冷却", why)

    def test_04_contains_managed_link_detects_child(self):
        m = self.m
        p = os.path.join(self.home, "proj", "target")
        os.makedirs(os.path.join(p, "debug"), exist_ok=True)
        os.symlink(os.path.join(self.vram, "_tier", "x"), os.path.join(p, "debug", "build"))
        self.assertTrue(m._contains_managed_link(p))
        self.assertFalse(m._contains_managed_link(os.path.join(p, "debug", "build")))

    def test_05_build_ram_budget_gates(self):
        m = self.m
        b = m.build_ram_budget_mib()
        self.assertGreater(b, 0.0)
        self.assertLessEqual(b, m.RAM_BUILD_MAX_MIB)
        os.environ["WB_VRAM_TIER_SWAP_USED_MIB"] = "600"
        self.assertEqual(m.build_ram_budget_mib(), 0.0)
        os.environ["WB_VRAM_TIER_SWAP_USED_MIB"] = "0"
        os.environ["WB_VRAM_TIER_MEM_AVAIL_MIB"] = "100"
        self.assertEqual(m.build_ram_budget_mib(), 0.0)

    def test_06_ensure_capacity_grow_and_gates(self):
        m = self.m
        calls = []

        class PM:
            def load_index(self):
                return {"volumes": {"shared": {"status": "active",
                                               "mount": self.mnt, "size_mib": 64}}}
            def is_mounted(self, mnt):
                return mnt == self.mnt
            def free_mib(self, mnt):
                return 10.0
            def resize_volume(self, key, want, idx=None):
                calls.append((key, want))
                self.size = want
                return {"ok": True}

        pm = PM()
        pm.mnt = self.ram
        with mock.patch.object(m, "_load_pm", return_value=pm):
            with mock.patch.object(m, "_ram_volume_rec", return_value=(pm, pm.load_index(), "shared", {"mount": self.ram, "size_mib": 64})):
                grown = m._ensure_build_ram_capacity(400.0, time.time(), dry_run=True)
                self.assertEqual(calls, [])
                self.assertGreater(grown, 0.0)
                grown = m._ensure_build_ram_capacity(400.0, time.time())
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0][0], "shared")
                self.assertGreaterEqual(calls[0][1], 400)
                os.environ["WB_VRAM_TIER_MEM_AVAIL_MIB"] = "1100"
                calls.clear()
                m._ensure_build_ram_capacity(400.0, time.time())
                self.assertEqual(calls, [])  # 保留余量不足不扩容

    def test_07_shrink_idle_ram_volume(self):
        m = self.m
        calls = []
        old = time.time() - 7200

        class PM:
            def load_index(self):
                return {"volumes": {"shared": {"status": "active", "mount": self.mnt,
                                               "size_mib": 512, "kind": "shared"}}}
            def is_mounted(self, mnt):
                return True
            def free_mib(self, mnt):
                return 480.0
            def _volume_busy(self, mnt):
                return False
            def resize_volume(self, key, want, idx=None):
                calls.append((key, want))
                return {"ok": True}

        pm = PM()
        pm.mnt = self.ram
        with open(os.path.join(self.ram, "a.bin"), "wb") as f:
            f.write(b"x")
        os.utime(os.path.join(self.ram, "a.bin"), (old, old))
        with mock.patch.object(m, "_load_pm", return_value=pm):
            out = m.shrink_idle_ram_volumes()
        self.assertEqual(len(out), 1)
        self.assertTrue(out[0]["ok"])
        self.assertEqual(calls[0][0], "shared")
        self.assertLess(calls[0][1], 512)
        # 新近写入则不缩容
        os.utime(os.path.join(self.ram, "a.bin"), None)
        calls.clear()
        with mock.patch.object(m, "_load_pm", return_value=pm):
            out = m.shrink_idle_ram_volumes()
        self.assertEqual(out, [])
        self.assertEqual(calls, [])

    # ---------- enforce 端到端 ----------
    def _mk_incremental_project(self):
        tgt = os.path.join(self.home, "proj", "target")
        unit = os.path.join(tgt, "debug", "incremental", "wb-1")
        os.makedirs(unit, exist_ok=True)
        os.makedirs(os.path.join(tgt, "debug", "deps"), exist_ok=True)
        with open(os.path.join(unit, "dep-graph.bin"), "wb") as f:
            f.write(b"0" * (17 << 20))
        with open(os.path.join(tgt, "debug", "deps", "blob.rlib"), "wb") as f:
            f.write(b"1" * (40 << 20))
        return tgt, unit

    def test_08_enforce_build_caches_use_file_level_not_whole_dir(self):
        """08：构建/增量目录不再整目录搬进显存或内存盘，统一交给文件级差异化（磁盘保持真实目录）。"""
        m = self.m
        self._status()
        tgt, unit = self._mk_incremental_project()
        os.environ["WB_VRAM_TIER_ONLY_CUSTOM"] = "0"
        os.environ["WB_VRAM_TIER_AUTO_DISCOVER"] = "1"
        os.environ["WB_VRAM_TIER_DISCOVER_TTL"] = "0"
        os.environ["WB_VRAM_TIER_BUILD_SPLIT_MIB"] = "1"
        os.environ["WB_VRAM_TIER_BUILD_UNIT_MAX_MIB"] = "30"
        stub_soc = {"candidates": 0, "placed": 0, "demand_mib": 0.0,
                    "actions": [], "errors": [], "skipped": []}
        with mock.patch.object(m, "_path_open_busy", return_value=False), \
                mock.patch.object(m, "social_enforce", return_value=stub_soc), \
                mock.patch.object(m, "shrink_idle_ram_volumes", return_value=[]):
            rep = m.enforce(dry_run=False)
        # 目录层级：不建任何软链，数据留在物理盘（固定文件不占显存/内存盘）
        self.assertFalse(os.path.islink(tgt))
        self.assertFalse(os.path.islink(os.path.join(tgt, "debug", "incremental")))
        self.assertFalse(os.path.islink(unit))
        self.assertTrue(os.path.isfile(os.path.join(unit, "dep-graph.bin")))
        acts = [a[0] + ":" + a[1] for a in rep["actions"]]
        self.assertFalse(any("disk->ram" in a or "disk->vram" in a for a in acts), acts)
        fl = [e for e in rep["entries"].values() if e.get("status") == "file_level"]
        self.assertTrue(fl, rep["entries"].keys())
        self.assertTrue(any(os.path.abspath(e.get("path", "")) in (os.path.abspath(tgt),
                                                                  os.path.abspath(unit))
                            for e in fl))

    def test_09_legacy_incremental_managed_copy_released_zero_write(self):
        """09：旧版已整目录搬进内存盘的增量缓存→释放易失副本并重建空物理目录（0 回写）。"""
        m = self.m
        tgt, unit = self._mk_incremental_project()
        # 模拟旧版：真实目录被搬到 ram/_vramfb/auto_x，原路径为软链
        mangled = os.path.join(self.ram, "_vramfb", "auto_x")
        os.makedirs(os.path.dirname(mangled), exist_ok=True)
        shutil.move(unit, mangled)
        os.symlink(mangled, unit)
        self.assertTrue(os.path.islink(unit))
        with mock.patch.object(m, "_managed_root", return_value="ram"):
            ok = m._release_managed_copy(unit, "auto_x", "ram")
        self.assertTrue(ok)
        self.assertFalse(os.path.islink(unit))
        self.assertTrue(os.path.isdir(unit))
        self.assertEqual(os.listdir(unit), [])
        self.assertFalse(os.path.exists(mangled))

    def test_10_vram_posix_capability_probe(self):
        """10：显存卷锁/硬链接能力探测（本地测试目录可用；目录不存在时返回 False）。"""
        m = self.m
        self.assertTrue(m._vram_posix_ok(time.time(), refresh=True))
        os.environ["WB_VRAM_MNT"] = os.path.join(self.root, "no_such_vram")
        self.assertFalse(m._vram_posix_ok(time.time(), refresh=True))
        os.environ["WB_VRAM_MNT"] = self.vram

    def test_11_vram_lock_capable_allows_build_local_fs_marker(self):
        """11：显存支持锁/硬链接时，_needs_local_fs 不再强制排除显存（由文件级差异化决定）。"""
        m = self.m
        os.environ["WB_VRAM_MNT"] = self.vram
        self.assertTrue(m._vram_posix_ok(time.time(), refresh=True))
        self.assertTrue(m._needs_local_fs("/x/target/debug/incremental/wb-1"))

    def test_12_rule_paths_isolated_to_scan_home_not_host_home(self):
        """12：RULES 的 ~/... 候选必须绑定 WB_VRAM_TIER_SCAN_HOME（隔离测试不被 CI 真实 HOME 缓存污染）。"""
        m = self.m
        os.environ["WB_VRAM_TIER_ONLY_CUSTOM"] = "0"
        os.environ["WB_VRAM_TIER_AUTO_DISCOVER"] = "1"
        os.environ["WB_VRAM_TIER_DISCOVER_TTL"] = "0"
        # 隔离扫描根内造一个 pip 缓存；真实 HOME 即使有 pip/Homebrew/Yarn 也不得入选
        iso_pip = os.path.join(self.home, "Library", "Caches", "pip")
        os.makedirs(iso_pip, exist_ok=True)
        with open(os.path.join(iso_pip, "wheel.bin"), "wb") as f:
            f.write(b"x" * 4096)
        self.assertEqual(m._rule_path("~/Library/Caches/pip"), iso_pip)
        cands = m.candidate_entries(refresh_discover=False)
        pip_paths = [e["path"] for e in cands if e["key"] == "pip"]
        self.assertIn(iso_pip, pip_paths)
        real_pip = os.path.join(os.path.expanduser("~"), "Library", "Caches", "pip")
        if real_pip != iso_pip:
            self.assertNotIn(real_pip, pip_paths, "真实宿主 HOME 的缓存不得进入隔离候选")
        for e in cands:
            if e.get("auto"):
                continue
            if e["key"] in ("pip", "yarn", "homebrew", "ccache", "npm", "pnpm_cache", "pnpm_store"):
                self.assertTrue(e["path"].startswith(self.home + os.sep),
                                "规则候选必须在隔离扫描根内: %s" % e["path"])
        # 未设置 SCAN_HOME 时回落到真实 HOME（生产语义不变）
        old = os.environ.pop("WB_VRAM_TIER_SCAN_HOME", None)
        try:
            self.assertEqual(m._rule_path("~/Library/Caches/pip"), os.path.abspath(real_pip))
        finally:
            if old is not None:
                os.environ["WB_VRAM_TIER_SCAN_HOME"] = old


if __name__ == "__main__":
    unittest.main(verbosity=2)
