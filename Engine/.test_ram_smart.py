#!/usr/bin/env python3
"""共享内存盘智能策略测试：扩容/收缩/不丢数据/分级缓存清理。"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCRIPT = os.path.join(ROOT, "Scripts", "chrome_ram_disk.sh")
CLEANER = os.path.join(HERE, ".ram_cache_clean.py")
_spec = importlib.util.spec_from_file_location("ram_cache_clean", CLEANER)
cc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cc)
_spec2 = importlib.util.spec_from_file_location("ram_hud", os.path.join(HERE, ".ram_hud.py"))
rh = importlib.util.module_from_spec(_spec2)
_spec2.loader.exec_module(rh)


def read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def plan(env_extra):
    env = os.environ.copy()
    env.update({
        "WB_RAM_MNT": "/nonexistent_ram_plan",
        "WB_RAM_STATE_FILE": "/nonexistent_ram_plan/state",
        "WB_RAM_HOME": "/nonexistent_ram_plan",
        "WB_RAM_CAPACITY_FLOOR_MIB": "0",
        "WB_RAM_AVAIL_MIB": "8000",
        "WB_RAM_PHYS_MIB": "16384",
    })
    env.update(env_extra)
    r = subprocess.run(["bash", SCRIPT, "plan"], env=env, capture_output=True, text=True, timeout=10)
    assert r.returncode == 0, r.stderr
    return dict(line.split("=", 1) for line in r.stdout.strip().splitlines() if "=" in line)


class RamSmartTest(unittest.TestCase):

    def test_s01_realtime_usage_drives_expansion(self):
        """剩余低于外部程序余量目标时主动扩档。"""
        # 安全余量 max(8, peak*5%)：峰值 100 -> 8，实时 300 -> 需 308 -> 自适应 ceil8 312
        o = plan({"WB_RAM_PEAK_TOTAL_MIB": "100", "WB_RAM_PEAK_OTHER_MIB": "20",
                  "WB_RAM_CUR_TOTAL_MIB": "300"})
        self.assertEqual(int(o["desired_tier_mib"]), 312)
        self.assertEqual(int(o["free_target_mib"]), 8)
        # 实时 600 -> 余量目标 max(8,30)=30，需 600+30=630 -> 自适应 ceil8 632
        o = plan({"WB_RAM_PEAK_TOTAL_MIB": "600", "WB_RAM_CUR_TOTAL_MIB": "600"})
        self.assertEqual(int(o["free_target_mib"]), 30)
        self.assertEqual(int(o["desired_tier_mib"]), 632)

    def test_s02_free_target_ratio_and_hud_parity(self):
        for peak in (0, 64, 100, 400, 1400):
            o = plan({"WB_RAM_PEAK_TOTAL_MIB": str(peak), "WB_RAM_CUR_TOTAL_MIB": "0"})
            self.assertEqual(int(o["free_target_mib"]), rh.free_target_mib(peak))

    def test_s02b_safety_margin_never_one_mib_and_no_full(self):
        """回归：余量目标不得退化为 1MiB 紧贴策略，80MiB 满盘场景期望升档且余量 >=8MiB。"""
        s = read("Scripts/chrome_ram_disk.sh")
        self.assertIn('FREE_RESERVE_MIB="${WB_RAM_FREE_RESERVE_MIB:-8}"', s)
        self.assertIn('FREE_RATIO_PCT="${WB_RAM_FREE_RATIO_PCT:-5}"', s)
        self.assertGreaterEqual(rh.FREE_RESERVE_MIB, 8)
        for peak in (0, 8, 79, 80, 200, 600):
            ft = rh.free_target_mib(peak)
            self.assertGreaterEqual(ft, 8, peak)
            self.assertEqual(ft, max(8, peak * 5 // 100), peak)
        o = plan({"WB_RAM_PEAK_TOTAL_MIB": "79", "WB_RAM_CUR_TOTAL_MIB": "80"})
        self.assertGreaterEqual(int(o["free_target_mib"]), 8)
        self.assertGreaterEqual(int(o["desired_tier_mib"]), 80 + int(o["free_target_mib"]))

    def test_s03_shrink_floor_and_hysteresis_contract(self):
        s = read("Scripts/chrome_ram_disk.sh")
        self.assertIn("LOW_STREAK_NEED=", s)
        self.assertIn('LOW_STREAK=$((LOW_STREAK + 1))', s)
        self.assertIn('shrink_floor="$(ceil_tier $((CUR_TOTAL_MIB + $(free_target_mib))))"', s)
        self.assertIn('[ "$want" -lt "$shrink_floor" ] && want="$shrink_floor"', s)
        self.assertIn('PENDING_RESIZE=1', s)

    def test_s04_resize_copies_all_data_including_default(self):
        s = read("Scripts/chrome_ram_disk.sh")
        self.assertIn('/usr/bin/ditto "$entry" "$new_mnt/$base"', s)
        self.assertNotIn("Default|.DS_Store", s)
        self.assertIn("floor_kb=$((old_kb * 90 / 100))", s)
        self.assertIn('[ ! -d "$new_mnt/Default" ]', s)
        self.assertIn('detach_dev "$dev"', s)
        self.assertIn('new_mnt="$(ram_mount_of_dev "$dev")"', s)
        self.assertIn('remount_nobrowse "$dev" "$new_mnt"', s)
        self.assertIn("保留旧盘", s)

    def test_s05_clean_deletes_only_old_whitelisted_cache(self):
        with tempfile.TemporaryDirectory() as d:
            now = time.time()
            old = now - 48 * 3600
            old_cache = os.path.join(d, "Default/Default/Cache/old_blob")
            recent_cache = os.path.join(d, "Default/Default/Cache/recent_blob")
            old_clean = os.path.join(d, "CleanUp/Caches/old_db")
            data = os.path.join(d, "CleanUp/records/disk-activity.json")
            cookie = os.path.join(d, "Default/Default/Cookies")
            for p, ts, size in ((old_cache, old, 2 * 1048576),
                                (recent_cache, now, 1024),
                                (old_clean, old, 1024),
                                (data, old, 1024),
                                (cookie, old, 1024)):
                os.makedirs(os.path.dirname(p), exist_ok=True)
                with open(p, "wb") as f:
                    f.write(b"x" * size)
                os.utime(p, (ts, ts))
            dry = subprocess.run([sys.executable, "-B", CLEANER, "--mnt", d, "--dry-run"],
                                 capture_output=True, text=True, timeout=10)
            self.assertEqual(dry.returncode, 0, dry.stderr)
            j = json.loads(dry.stdout)
            self.assertEqual(j["deleted_files"], 2)
            self.assertTrue(os.path.exists(old_cache), "dry-run 不得删除")
            out = subprocess.run([sys.executable, "-B", CLEANER, "--mnt", d],
                                 capture_output=True, text=True, timeout=10)
            self.assertEqual(out.returncode, 0, out.stderr)
            j = json.loads(out.stdout)
            self.assertEqual(j["deleted_files"], 2)
            self.assertGreaterEqual(j["freed_mib"], 2)
            self.assertFalse(os.path.exists(old_cache))
            self.assertFalse(os.path.exists(old_clean))
            self.assertTrue(os.path.exists(recent_cache), "近期缓存必须保留")
            self.assertTrue(os.path.exists(data), "records 数据禁止删除")
            self.assertTrue(os.path.exists(cookie), "Cookies 禁止删除")

    def test_s06_clean_protected_paths(self):
        self.assertTrue(cc.is_protected("CleanUp/records/a.json"))
        self.assertTrue(cc.is_protected("Default/Default/Cookies"))
        self.assertTrue(cc.is_protected("wb-lottery/index/.wb-active.json"))
        self.assertFalse(cc.is_protected("Default/Default/Cache/data_0"))
        self.assertFalse(cc.under_cache_root("CleanUp/records/a.json"))
        self.assertTrue(cc.under_cache_root("CleanUp/Caches/Cache.db-wal"))

    def test_s07_clean_when_free_below_safety_target(self):
        """余量低于安全目标即清理（不再要求先达到 max_tier/低内存才清理）。"""
        s = read("Scripts/chrome_ram_disk.sh")
        self.assertIn('smart_clean "$avail" "$phys" "$mounted"', s)
        self.assertNotIn('{ [ "$mounted" -ge "$max" ] || [ "$avail" -lt 5120 ]; } || return 0', s)
        self.assertIn('[ "$free_now" -ge "$target" ] && return 0', s)
        self.assertIn('CLEAN_MAX_AGE_HOURS=1', s)
        self.assertIn('purge_legacy_shared_apps', s)
        self.assertIn("--max-age-hours \"$CLEAN_MAX_AGE_HOURS\"", s)

    def test_s08_recent_cache_never_deleted(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "Default/Default/Cache/recent_blob")
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(b"x" * 1024)
            out = subprocess.run([sys.executable, "-B", CLEANER, "--mnt", d, "--dry-run"],
                                 capture_output=True, text=True, timeout=10)
            self.assertEqual(json.loads(out.stdout)["deleted_files"], 0)
            self.assertTrue(os.path.exists(p))

    def test_s09_shared_volume_scale_decoupled_from_chrome(self):
        """S09：共享卷扩缩容由内部数据量与 mtime 静默决定，不绑定 Chrome 退出。"""
        s = read("Scripts/chrome_ram_disk.sh")
        self.assertIn("shared_mtime_idle()", s)
        self.assertIn('if [ "$want" -lt "$mounted" ] && { [ "$allow_shrink" -ne 1 ] || ! shared_mtime_idle 120; }; then', s)
        self.assertNotIn('if [ "$want" -lt "$mounted" ] && { default_chrome_running', s)
        self.assertIn("不依赖任何程序退出", s)

    def test_s10_existing_capacity_matrix_unchanged(self):
        cases = [
            ("C01", 64, 4, 8000, 16384, 68, 52),
            ("C02", 200, 20, 8000, 16384, 204, 183),
            ("C03", 1400, 1200, 8000, 16384, 1408, 207),
            ("C04", 64, 4, 3000, 16384, 68, 52),
            ("C05", 1000, 900, 3000, 16384, 1008, 107),
            ("C06", 1000, 0, 1000, 16384, 0, 0),
            ("C07", 1400, 100, 8000, 2048, 512, 411),
        ]
        for cid, total, other, avail, phys, want, cache in cases:
            o = plan({"WB_RAM_PEAK_TOTAL_MIB": str(total), "WB_RAM_PEAK_OTHER_MIB": str(other),
                      "WB_RAM_AVAIL_MIB": str(avail), "WB_RAM_PHYS_MIB": str(phys)})
            self.assertEqual(int(o["desired_tier_mib"]), want, cid)
            self.assertEqual(int(o["chrome_cache_limit_mib"]), cache, cid)

    def test_s11_learn_boost_and_quota_capped_by_real_usage(self):
        """S11：学习 boost/配额扩容不得凭写热度脱离真实占用推高档位。"""
        with tempfile.TemporaryDirectory() as d:
            lp = os.path.join(d, "ram_learn.state")
            with open(lp, "w", encoding="utf-8") as f:
                json.dump({"learn_boost_mib": 256, "backoff_cap_mib": 1536,
                           "backoff": {"level": "NORMAL"},
                           "quota_shared_action": "grow",
                           "quota_shared_target_mib": 1024}, f)
            o = plan({"WB_RAM_LEARN_STATE": lp,
                      "WB_RAM_CUR_TOTAL_MIB": "64",
                      "WB_RAM_PEAK_TOTAL_MIB": "200"})
            # peak_eff=64, 余量目标 max(8, 64*5%)=8, boost<=32, quota_cap=ceil4(64+8)=72
            self.assertEqual(int(o["free_target_mib"]), 8)
            self.assertEqual(int(o["desired_tier_mib"]), 72)
            self.assertLess(int(o["desired_tier_mib"]), 1024)


if __name__ == "__main__":
    unittest.main(verbosity=2)
