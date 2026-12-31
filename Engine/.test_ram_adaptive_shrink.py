#!/usr/bin/env python3
"""其他内存盘卷容量自学习与自适应收缩测试（.ram_unified_pool 自适应策略）。"""
import importlib.util
import os
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("wb_up_adaptive_test", os.path.join(HERE, ".ram_unified_pool.py"))
U = importlib.util.module_from_spec(spec)
spec.loader.exec_module(U)


def vol(key, size, used, quiet=1.0, kind="app"):
    return {"key": "part:" + key, "short": key, "mount": "/tmp/" + key, "size_mib": size,
            "used_mib": used, "quiet_age_sec": quiet, "eligible": True, "kind": kind}


class AdaptiveShrinkTests(unittest.TestCase):
    def learned(self, p90, peak, samples=24):
        return {"part:system": {"p90": p90, "peak": peak, "samples": samples}}

    def test_a01_stale_large_base_shrinks_even_with_recent_mtime(self):
        reps = U.adaptive_shrink_candidates([vol("system", 96, 9.3, quiet=0.5)],
                                            self.learned(9.25, 9.27), now=1000.0)
        self.assertEqual(len(reps), 1, reps)
        self.assertEqual(reps[0]["target_mib"], 16.0)

    def test_a02_small_overallocated_shrinks_to_8(self):
        reps = U.adaptive_shrink_candidates([vol("hot_io", 16, 0.4, quiet=0.5)],
                                            {"part:hot_io": {"p90": 0.4, "peak": 0.4, "samples": 24}},
                                            now=1000.0)
        self.assertEqual(len(reps), 1, reps)
        self.assertEqual(reps[0]["target_mib"], 8.0)

    def test_a03_shared_browser_and_volatile_excluded(self):
        vols = [vol("shared", 56, 9.0, kind="shared"), vol("browser", 408, 369.0, kind="webcache"),
                vol("s_browser_0", 64, 0.1, kind="webcache"), vol("volatile", 96, 0.1, kind="volatile")]
        self.assertEqual(U.adaptive_shrink_candidates(vols, {}, now=1000.0), [])

    def test_a04_no_history_but_extreme_low_use_shrinks(self):
        reps = U.adaptive_shrink_candidates([vol("mb01", 34, 0.8, quiet=100.0)], {}, now=1000.0)
        self.assertEqual(len(reps), 1, reps)
        self.assertEqual(reps[0]["target_mib"], 8.0)

    def test_a05_busy_gate_skips(self):
        reps = U.adaptive_shrink_candidates(
            [vol("system", 96, 9.3, quiet=0.5)], self.learned(9.25, 9.27), now=1000.0,
            volume_busy={"part:system": True})
        self.assertEqual(reps, [])

    def test_a06_cooldown_and_high_swap_does_not_freeze_shrink(self):
        self.assertEqual(U.adaptive_shrink_candidates(
            [vol("system", 96, 9.3)], self.learned(9.25, 9.27), now=1000.0,
            last_shrink={"part:system": 900.0}), [])
        # swap 高压只约束增长（unified_watermark.block_ram_growth），缩容释放真实内存应被允许
        got = U.adaptive_shrink_candidates(
            [vol("system", 96, 9.3)], self.learned(9.25, 9.27), now=1000.0,
            swap_used_mib=600.0)
        self.assertEqual(len(got), 1, got)
        self.assertEqual(got[0]["target_mib"], 16.0)

    def test_a07_well_utilized_volume_not_shrunk(self):
        reps = U.adaptive_shrink_candidates(
            [vol("wx", 48, 37.0, quiet=100.0)],
            {"part:wx": {"p90": 36.0, "peak": 37.0, "samples": 24}}, now=1000.0)
        self.assertEqual(reps, [])

    def test_a08_fresh_low_use_still_waits_short_quiet_without_history(self):
        # 无历史样本且低利用但未到 45s 静默，不立即换卷（防正在写盘瞬间）
        reps = U.adaptive_shrink_candidates([vol("wx", 48, 1.0, quiet=5.0)], {}, now=1000.0)
        self.assertEqual(reps, [])

    def test_a09_slice_volumes_excluded_from_independent_shrink(self):
        """A09：s_<logical>_<n> slice 卷由小卷池统一调度，不得再被独立卷缩容重复处理后端。"""
        sv = {"key": "part:s_system_0", "short": "s_system_0", "mount": "/tmp/s_system_0",
              "size_mib": 32.0, "used_mib": 0.5, "quiet_age_sec": 900.0, "eligible": True}
        self.assertEqual(U.adaptive_shrink_candidates([sv], {}, now=1000.0), [])
        self.assertEqual(U.shrink_candidates([sv], {"part:s_system_0": {
            "p90": 0.4, "peak": 0.5, "samples": 288}}, now=1000.0), [])
        # 非 slice 键仍正常入选（对照）
        ok = {"key": "part:system", "short": "system", "mount": "/tmp/system",
              "size_mib": 96.0, "used_mib": 9.3, "quiet_age_sec": 900.0, "eligible": True}
        self.assertEqual(len(U.adaptive_shrink_candidates([ok], self.learned(9.25, 9.27), now=1000.0)), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
