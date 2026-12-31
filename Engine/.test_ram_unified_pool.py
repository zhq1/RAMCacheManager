"""统一智能池编排逐实例回归（U01..U21）。

运行: python3 -B Engine/.test_ram_unified_pool.py
"""

import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))


def load():
    spec = importlib.util.spec_from_file_location("wb_unified_pool_test", os.path.join(HERE, ".ram_unified_pool.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


U = load()


class UnifiedPoolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wb_up_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # --- U01..U06 自学习目标容量逐实例 ---
    def test_u01_insufficient_samples_keeps_current(self):
        self.assertEqual(U.target_size_mib({"p90": 4, "peak": 6, "samples": 23}, 96.0, 4.0), 96.0)

    def test_u02_p90_dominant(self):
        # p90=20 → 20*1.35=27 → 向上取整 32
        self.assertEqual(U.target_size_mib({"p90": 20, "peak": 20, "samples": 100}, 96.0, 4.0), 32.0)

    def test_u03_peak_dominant(self):
        # peak=30 → 30*1.15=34.5 → 40
        self.assertEqual(U.target_size_mib({"p90": 4, "peak": 30, "samples": 100}, 96.0, 4.0), 40.0)

    def test_u04_used_plus_reserve_floor(self):
        # used=60 + reserve=8 = 68 → 72，小于当前 96
        self.assertEqual(U.target_size_mib({"p90": 1, "peak": 2, "samples": 100}, 96.0, 60.0), 72.0)

    def test_u05_min_volume_floor(self):
        self.assertEqual(U.target_size_mib({"p90": 0, "peak": 0, "samples": 100}, 64.0, 0.0), 8.0)

    def test_u06_never_grows_beyond_current(self):
        self.assertEqual(U.target_size_mib({"p90": 100, "peak": 200, "samples": 100}, 48.0, 4.0), 48.0)

    # --- U07..U10 缩容逐实例门控 ---
    def _vol(self, key="part:system", size=96.0, used=4.0, quiet=900.0, kind="app"):
        return {"key": key, "short": key.split(":", 1)[-1], "mount": os.path.join(self.tmp, key.replace(":", "_")),
                "size_mib": size, "used_mib": used, "quiet_age_sec": quiet, "eligible": True, "kind": kind}

    def _learn(self, p90=8.0, peak=24.0, samples=288):
        return {"part:system": {"p90": p90, "peak": peak, "samples": samples}}

    def test_u07_overallocated_quiet_volume_is_shrinkable(self):
        out = U.shrink_candidates([self._vol()], self._learn(), now=1000.0, swap_used_mib=30.0)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["target_mib"], 32.0)
        self.assertEqual(out[0]["current_mib"], 96.0)

    def test_u08_active_write_blocks_shrink(self):
        self.assertEqual(U.shrink_candidates([self._vol(quiet=10.0)], self._learn(), now=1000.0), [])

    def test_u09_active_borrow_blocks_shrink(self):
        borrows = {"x": {"owner": "part:system", "donor": "part:hot_io"}}
        self.assertEqual(U.shrink_candidates([self._vol()], self._learn(), borrows=borrows, now=1000.0), [])

    def test_u10_cooldown_and_swap_not_blocking_and_volatile_block(self):
        self.assertEqual(U.shrink_candidates([self._vol()], self._learn(), now=1000.0,
                                             last_shrink={"part:system": 900.0}), [])
        # 高 swap 不再冻结缩容：swap 只约束增长，缩容用于释放真实内存缓解 swap
        got = U.shrink_candidates([self._vol()], self._learn(), now=1000.0,
                                  swap_used_mib=600.0)
        self.assertEqual(len(got), 1, got)
        self.assertEqual(got[0]["target_mib"], 32.0)
        self.assertEqual(U.shrink_candidates([self._vol(kind="volatile")], self._learn(), now=1000.0), [])

    # --- U11..U14 统一水位线逐实例 ---
    def test_u11_vram_high_pauses_intake(self):
        w = U.unified_watermark([self._vol(size=200, used=20)], 1400, 1474, 30, 6000)
        self.assertTrue(w["pause_vram_intake"])
        self.assertFalse(w["allow_vram_intake"])
        self.assertFalse(w["block_ram_growth"])

    def test_u12_vram_low_allows_intake(self):
        w = U.unified_watermark([self._vol(size=200, used=20)], 600, 1474, 30, 6000)
        self.assertFalse(w["pause_vram_intake"])
        self.assertTrue(w["allow_vram_intake"])

    def test_u13_ram_high_and_vram_low_offloads(self):
        w = U.unified_watermark([self._vol(size=100, used=90)], 500, 1474, 30, 6000)
        self.assertTrue(w["shrink_ram_first"])
        self.assertTrue(w["offload_ram_to_vram"])

    def test_u14_swap_critical_blocks_ram_growth(self):
        w = U.unified_watermark([self._vol(size=100, used=20)], 600, 1474, 700, 6000)
        self.assertTrue(w["block_ram_growth"])
        self.assertFalse(w["offload_ram_to_vram"])

    # --- U15..U18 写热点与通用路径解析 ---
    def test_u15_classify_each_category(self):
        cases = {
            "/Users/any/Proj/target/debug/build/x": "build",
            "/Users/any/Proj/dist/app.js": "build",
            "/Users/any/Library/Caches/com.example": "cache",
            "/Users/any/Library/Logs/App.log": "logs",
            "/Users/any/Documents/notes.txt": "other",
        }
        for p, expect in cases.items():
            self.assertEqual(U.classify_hotspot(p), expect, p)

    def test_u16_write_hotspots_ranking(self):
        io = {"days": {"2026-12-30": {
            "a": {"w": 10 * 1048576}, "b": {"w": 50 * 1048576}, "c": {"w": 0}}}}
        proc = {"days": {"2026-12-30": {"p1": [0, 20 * 1048576], "p2": [0, 80 * 1048576]}}}
        h = U.write_hotspots(io, proc, day="2026-12-30")
        self.assertEqual([d["key"] for d in h["dirs"]], ["b", "a"])
        self.assertEqual([p["proc"] for p in h["procs"]], ["p2", "p1"])
        self.assertEqual(h["by_class"], {"other": 60.0})

    def test_u17_resolve_hotspot_paths_generic(self):
        base = os.path.join(self.tmp, "state")
        os.makedirs(base)
        proj = os.path.join(self.tmp, "AnyProj", "target", "debug")
        idx = {"targets": {"user_auto_abc": {"src": os.path.join(self.tmp, "AppLogs"), "dest": "/Volumes/RAMcache/AppLogs"}}}
        smap = {os.path.join(self.tmp, "wx", "cache"): {"rkey": "wx-1", "rel": "cache"}}
        hot = {"dirs": [
            {"key": "app:user_auto_abc", "write_mib": 100.0},
            {"key": "social:wx-1:cache", "write_mib": 20.0},
            {"key": proj, "write_mib": 30.0},
        ]}
        vols = [{"mount": "/Volumes/RAMcache"}]
        res = U.resolve_hotspot_paths(hot, idx=idx, social_map=smap, base=base, vols=vols)
        by_key = {r["key"]: r for r in res}
        self.assertEqual(by_key["app:user_auto_abc"]["path"], os.path.join(self.tmp, "AppLogs"))
        self.assertTrue(by_key["app:user_auto_abc"]["on_ram"])
        self.assertEqual(by_key["social:wx-1:cache"]["path"], os.path.join(self.tmp, "wx", "cache"))
        self.assertEqual(by_key[proj]["class"], "build")
        roots = U.hot_roots_for_build(hot, resolved=res)
        self.assertEqual(roots, [proj])

    def test_u18_hot_roots_dedup_and_direct(self):
        hot = {"dirs": [{"key": "/p/build", "class": "build", "absolute": True},
                        {"key": "/p/cache", "class": "cache", "absolute": True}]}
        self.assertEqual(U.hot_roots_for_build(hot, extra_roots=["/p/build"]), ["/p/build"])

    # --- U19..U21 统一门控与现场隔离 ---
    def test_u19_pause_gate_env_and_file(self):
        tier = U._load_mod("wb_up_tier_test", ".ram_vram_tier.py")
        p = os.path.join(self.tmp, "WBVolatileLogs", "ram_unified_pool.json")
        os.makedirs(os.path.dirname(p))
        with mock.patch.object(tier, "ram_home", return_value=self.tmp), \
             mock.patch.dict(os.environ, {"WB_UNIFIED_POOL": "1"}):
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"watermark": {"pause_vram_intake": True}}, f)
            self.assertTrue(tier._unified_pause_vram_intake())
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"watermark": {"pause_vram_intake": False}}, f)
            self.assertFalse(tier._unified_pause_vram_intake())
            with mock.patch.dict(os.environ, {"WB_UNIFIED_POOL": "0"}):
                self.assertFalse(tier._unified_pause_vram_intake())

    def test_u20_state_path_env_override(self):
        with mock.patch.dict(os.environ, {"WB_RAM_STATE_DIR": self.tmp}):
            self.assertEqual(U.state_path(), os.path.join(self.tmp, "ram_unified_pool.json"))

    def test_u21_run_once_dry_run_no_resize(self):
        base = os.path.join(self.tmp, "state")
        os.makedirs(os.path.join(base, "日志"))
        os.makedirs(os.path.join(base, "logs"))
        os.makedirs(os.path.join(base, "WBVolatileLogs"))
        json.dump({"learned": {"part:system": {"p90": 8, "peak": 24, "samples": 288}}},
                  open(os.path.join(base, "日志", "ram_coordinator.json"), "w"))
        json.dump({"used_mib": 1400, "quota_mib": 1474}, open(os.path.join(base, "vramfs_status.json"), "w"))
        with mock.patch.object(U, "state_dir", return_value=base), \
             mock.patch.object(U, "_ram_volumes", return_value=[self._vol()]), \
             mock.patch.object(U, "volume_open_files", return_value=0), \
             mock.patch.object(U, "_load_mod", side_effect=lambda n, f: mock.Mock(
                 swap_used_mib=lambda: 30.0, mem_avail_mib=lambda: 6000.0)):
            rep = U.run_once(apply=False, state_dir_override=base, now=1000.0)
        self.assertTrue(rep["watermark"]["pause_vram_intake"])
        self.assertEqual(rep["executed"], [])
        self.assertEqual(len(rep["shrink_plans"]), 1)
        self.assertTrue(os.path.isfile(os.path.join(base, "logs", "ram_unified_pool.json")))

    def test_u22_busy_volume_skipped(self):
        v = self._vol()
        out = U.shrink_candidates([v], self._learn(), now=1000.0,
                                  volume_busy={"part:system": True})
        self.assertEqual(out, [])

    def test_u23_open_files_check_and_failure_cooldown(self):
        # 强制走直接 lsof 回退路径，避免宿主 hot_io 共享快照缓存导致测试不稳定（共享快照路径见 test_ram_lsof）
        with mock.patch.object(U, "load_lsof_module", side_effect=RuntimeError("no-shared")), \
             mock.patch("subprocess.run") as r:
            r.return_value = mock.Mock(stdout="COMMAND PID\nCoreSpotl 1\n")
            self.assertEqual(U.volume_open_files(self.tmp), 1)
            r.return_value = mock.Mock(stdout="COMMAND PID\n")
            self.assertEqual(U.volume_open_files(self.tmp), 0)
        base = os.path.join(self.tmp, "state2")
        os.makedirs(os.path.join(base, "日志"))
        os.makedirs(os.path.join(base, "logs"))
        os.makedirs(os.path.join(base, "WBVolatileLogs"))
        json.dump({"learned": {"part:system": {"p90": 8, "peak": 24, "samples": 288}}},
                  open(os.path.join(base, "日志", "ram_coordinator.json"), "w"))
        json.dump({"used_mib": 600, "quota_mib": 1474}, open(os.path.join(base, "vramfs_status.json"), "w"))
        json.dump({"volumes": {"system": {"size_mib": 96, "status": "active", "mount": "/tmp/system"}},
                   "targets": {}}, open(os.path.join(base, "partition_index.json"), "w"))
        slice_mod = mock.Mock()
        slice_mod.reconcile.return_value = {
            "ok": True, "actions": [{"logical": "system", "action": "shrink", "dropped": []}],
            "last_action": {"system": 1000.0}}
        pm_mod = mock.Mock()
        pm_mod.resize_volume.return_value = {"ok": True}
        def fake_load(name, fname):
            if "tier" in fname:
                return mock.Mock(swap_used_mib=lambda: 30.0, mem_avail_mib=lambda: 6000.0)
            if "partitions" in fname:
                return pm_mod
            return slice_mod
        with mock.patch.object(U, "state_dir", return_value=base), \
             mock.patch.object(U, "_ram_volumes", return_value=[self._vol()]), \
             mock.patch.object(U, "volume_open_files", return_value=0), \
             mock.patch.object(os, "getloadavg", return_value=(1.0, 1.0, 1.0)), \
             mock.patch.object(U, "_load_mod", side_effect=fake_load):
            rep = U.run_once(apply=True, state_dir_override=base, now=1000.0)
        # 统一池不再整卷复制换卷：唯一执行器为小卷池（split=True 允许低利用 base 拆分为 slice）
        self.assertEqual(rep["executed"], [])
        pm_mod.resize_volume.assert_not_called()
        self.assertTrue(slice_mod.reconcile.called)
        self.assertTrue(slice_mod.reconcile.call_args.kwargs.get("split"))
        self.assertTrue(rep["slice_actions"])
        self.assertEqual(rep["last_shrink"].get("part:system"), 1000.0)

    def test_u24_high_load_blocks_shrink_execution(self):
        base = os.path.join(self.tmp, "state3")
        os.makedirs(os.path.join(base, "日志"))
        os.makedirs(os.path.join(base, "logs"))
        os.makedirs(os.path.join(base, "WBVolatileLogs"))
        json.dump({"learned": {"part:system": {"p90": 8, "peak": 24, "samples": 288}}},
                  open(os.path.join(base, "日志", "ram_coordinator.json"), "w"))
        json.dump({"used_mib": 600, "quota_mib": 1474}, open(os.path.join(base, "vramfs_status.json"), "w"))
        pm_mod = mock.Mock()
        pm_mod.resize_volume.return_value = {"ok": True}
        with mock.patch.object(U, "state_dir", return_value=base), \
             mock.patch.object(U, "_ram_volumes", return_value=[self._vol()]), \
             mock.patch.object(U, "volume_open_files", return_value=0), \
             mock.patch.object(os, "getloadavg", return_value=(999.0, 999.0, 999.0)), \
             mock.patch.object(U, "_load_mod", side_effect=lambda n, f: (
                 mock.Mock(swap_used_mib=lambda: 30.0, mem_avail_mib=lambda: 6000.0)
                 if "tier" in f else pm_mod)):
            rep = U.run_once(apply=True, state_dir_override=base, now=1000.0)
        self.assertEqual(rep["executed"], [])
        pm_mod.resize_volume.assert_not_called()
        self.assertEqual(rep["slice_actions"], [])

    def test_u25_low_utilization_shrink_without_full_samples(self):
        """U25：策略切换后样本未满但卷长期低利用，也允许即时缩容还真实内存。"""
        vol = {"key": "part:hot_io", "short": "hot_io", "mount": "/tmp/hot_io",
               "size_mib": 256.0, "used_mib": 6.0, "quiet_age_sec": 900.0, "eligible": True}
        got = U.shrink_candidates([vol], {"part:hot_io": {"samples": 3, "p90": 89.0}},
                                  quiet_age_sec=300.0)
        self.assertEqual(len(got), 1, got)
        self.assertEqual(got[0]["target_mib"], 64.0)
        # 高利用或静默不足不得缩容
        vol2 = dict(vol, used_mib=180.0)
        self.assertEqual(U.shrink_candidates([vol2], {}, quiet_age_sec=300.0), [])
        vol3 = dict(vol, quiet_age_sec=10.0)
        self.assertEqual(U.shrink_candidates([vol3], {}, quiet_age_sec=300.0), [])

    def test_u26_busy_volume_sets_last_busy_not_last_shrink(self):
        """U26：卷被占用时只记 busy 退避，绝不刷新 last_shrink 冷却。"""
        base = os.path.join(self.tmp, "state_busy")
        os.makedirs(os.path.join(base, "日志"))
        os.makedirs(os.path.join(base, "logs"))
        os.makedirs(os.path.join(base, "WBVolatileLogs"))
        json.dump({"learned": {"part:system": {"p90": 8, "peak": 24, "samples": 288}}},
                  open(os.path.join(base, "日志", "ram_coordinator.json"), "w"))
        json.dump({"used_mib": 600, "quota_mib": 1474},
                  open(os.path.join(base, "vramfs_status.json"), "w"))
        pm_mod = mock.Mock()
        pm_mod.resize_volume.return_value = {"ok": True}
        slice_mod = mock.Mock()
        slice_mod.reconcile.return_value = {"ok": True, "actions": [], "last_action": {}}
        def fake_load(name, fname):
            if "tier" in fname:
                return mock.Mock(swap_used_mib=lambda: 30.0, mem_avail_mib=lambda: 6000.0)
            if "partitions" in fname:
                return pm_mod
            return slice_mod
        with mock.patch.object(U, "state_dir", return_value=base), \
             mock.patch.object(U, "_ram_volumes", return_value=[self._vol()]), \
             mock.patch.object(U, "volume_open_files", return_value=3), \
             mock.patch.object(os, "getloadavg", return_value=(1.0, 1.0, 1.0)), \
             mock.patch.object(U, "_load_mod", side_effect=fake_load):
            rep = U.run_once(apply=True, state_dir_override=base, now=1000.0)
        self.assertEqual(rep["busy_volumes"].get("part:system"), 3)
        self.assertNotIn("part:system", rep["last_shrink"])
        self.assertEqual(rep["last_busy"].get("part:system"), 1000.0)
        self.assertEqual(rep["executed"], [])
        pm_mod.resize_volume.assert_not_called()
        st = json.load(open(os.path.join(base, "ram_unified_pool.json")))
        self.assertEqual(st["last_busy"].get("part:system"), 1000.0)
        self.assertNotIn("part:system", st["last_shrink"])

    def test_u27_adaptive_shrink_busy_cooldown_expires(self):
        """U27：busy 退避期内不再是候选，退避到期后恢复候选。"""
        vol = {"key": "part:hot_io", "short": "hot_io", "mount": "/tmp/hot_io",
               "size_mib": 256.0, "used_mib": 6.0, "quiet_age_sec": 900.0, "eligible": True}
        now = 100000.0
        got = U.adaptive_shrink_candidates([vol], {}, now=now, last_busy={"part:hot_io": now - 100.0})
        self.assertEqual(got, [])
        got2 = U.adaptive_shrink_candidates(
            [vol], {}, now=now, last_busy={"part:hot_io": now - U.ADAPT_BUSY_COOLDOWN_SEC - 1.0})
        self.assertEqual(len(got2), 1, got2)
        # 无 busy 记录时正常入选（对照）
        self.assertEqual(len(U.adaptive_shrink_candidates([vol], {}, now=now)), 1)


    def test_u28_slice_volumes_filtered_and_no_whole_volume_resize_with_high_swap(self):
        """U28：slice 卷被过滤；高 swap 下仍产出缩容计划，且 apply 只走小卷池、绝不调用整卷 resize。"""
        base = os.path.join(self.tmp, "state4")
        os.makedirs(os.path.join(base, "日志"))
        os.makedirs(os.path.join(base, "logs"))
        json.dump({"learned": {"part:system": {"p90": 8, "peak": 24, "samples": 288},
                               "part:s_system_0": {"p90": 1, "peak": 1, "samples": 288}}},
                  open(os.path.join(base, "日志", "ram_coordinator.json"), "w"))
        json.dump({"used_mib": 600, "quota_mib": 1474},
                  open(os.path.join(base, "vramfs_status.json"), "w"))
        json.dump({"volumes": {"system": {"size_mib": 96, "status": "active", "mount": "/tmp/system"}},
                   "targets": {}}, open(os.path.join(base, "partition_index.json"), "w"))
        sslice = self._vol(key="part:s_system_0", size=32.0, used=0.5)
        slice_mod = mock.Mock()
        slice_mod.reconcile.return_value = {"ok": True, "actions": [], "last_action": {}}
        pm_mod = mock.Mock()
        def fake_load(name, fname):
            if "tier" in fname:
                return mock.Mock(swap_used_mib=lambda: 1231.0, mem_avail_mib=lambda: 6000.0)
            if "partitions" in fname:
                return pm_mod
            return slice_mod
        st_path = os.path.join(base, "ram_unified_pool_state.json")
        with mock.patch.object(U, "state_dir", return_value=base), \
             mock.patch.object(U, "_ram_volumes", return_value=[self._vol(), sslice]), \
             mock.patch.object(U, "volume_open_files", return_value=0), \
             mock.patch.object(os, "getloadavg", return_value=(1.0, 1.0, 1.0)), \
             mock.patch.object(U, "_load_mod", side_effect=fake_load):
            rep = U.run_once(apply=False, state_dir_override=base, now=1000.0)
        keys = [p["key"] for p in rep["shrink_plans"]]
        self.assertEqual(keys, ["part:system"])
        self.assertTrue(rep["watermark"]["block_ram_growth"])
        self.assertTrue(rep["watermark"]["shrink_ram_first"])
        with mock.patch.object(U, "state_dir", return_value=base), \
             mock.patch.object(U, "_ram_volumes", return_value=[self._vol(), sslice]), \
             mock.patch.object(U, "volume_open_files", return_value=0), \
             mock.patch.object(os, "getloadavg", return_value=(1.0, 1.0, 1.0)), \
             mock.patch.object(U, "_load_mod", side_effect=fake_load):
            rep2 = U.run_once(apply=True, state_dir_override=base, now=1000.0)
        pm_mod.resize_volume.assert_not_called()
        self.assertEqual(rep2["executed"], [])


    def test_u29_swap_active_overrides_stock_threshold(self):
        """U29：显式 swap_active（活跃换页口径）决定增长门控；未提供时兼容存量阈值。"""
        w_stale = U.unified_watermark([self._vol(size=100, used=20)], 600, 1474, 2300, 6000,
                                      swap_active=False)
        self.assertFalse(w_stale["block_ram_growth"])
        self.assertFalse(w_stale["swap_active"])
        w_active = U.unified_watermark([self._vol(size=100, used=20)], 600, 1474, 300, 6000,
                                       swap_active=True)
        self.assertTrue(w_active["block_ram_growth"])
        w_low = U.unified_watermark([self._vol(size=100, used=20)], 600, 1474, 0, 500,
                                    swap_active=False)
        self.assertTrue(w_low["block_ram_growth"])
        w_old = U.unified_watermark([self._vol(size=100, used=20)], 600, 1474, 700, 6000)
        self.assertTrue(w_old["block_ram_growth"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
