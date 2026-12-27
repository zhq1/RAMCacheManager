#!/usr/bin/env python3
"""显存优先智能缓存放置层回归（临时目录隔离，不触碰真实用户缓存）。"""
import importlib.util
import json
import os
import shutil
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class VramTierTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = load("wb_vram_tier_test", ".ram_vram_tier.py")

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="wb_vt_", dir="/tmp")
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

    def tearDown(self):
        for k in ("WB_RAM_HOME", "WB_VRAM_MNT", "WB_RAM_MNT", "WB_VRAM_TIER_TEST_MOUNT",
                  "WB_VRAM_TIER_ONLY_CUSTOM", "WB_VRAM_TIER_STATUS", "WB_VRAM_TIER_STATE",
                  "WB_VRAM_TIER_REPORT"):
            os.environ.pop(k, None)
        shutil.rmtree(self.root, ignore_errors=True)

    # helpers
    def _status(self, enabled=True, mounted=True, quota=128.0, used=0.0, fresh=True):
        now = time.time()
        d = {"daemon": True, "enabled": enabled, "mounted": mounted, "quota_mib": quota,
             "used_mib": used, "updated": now if fresh else now - 3600,
             "heartbeat": now if fresh else now - 3600}
        with open(os.environ["WB_VRAM_TIER_STATUS"], "w", encoding="utf-8") as f:
            json.dump(d, f)

    def _custom(self, key, path, cat="自定义缓存"):
        cfg = {"targets": [{"key": key, "path": path, "category": cat}]}
        with open(os.path.join(self.state, "vram_tier_targets.json"), "w", encoding="utf-8") as f:
            json.dump(cfg, f)

    def _mkcache(self, name, text=b"cache-bytes", size=0):
        p = os.path.join(self.home, name)
        os.makedirs(p, exist_ok=True)
        with open(os.path.join(p, "item.bin"), "wb") as f:
            f.write(text if not size else os.urandom(size))
        return p

    def _state(self):
        with open(os.environ["WB_VRAM_TIER_STATE"], encoding="utf-8") as f:
            return json.load(f)

    def _report(self):
        with open(os.environ["WB_VRAM_TIER_REPORT"], encoding="utf-8") as f:
            return json.load(f)

    def test_t01_classify_whitelist_and_sensitive_guard(self):
        m = self.m
        self.assertEqual(m.classify("~/.ccache")[0], "编译缓存")
        self.assertEqual(m.classify("~/Library/Caches/pip")[1], "pip")
        self.assertEqual(m.classify("~/Library/Caches/ramcache_thumbs")[0], "索引/缩略图")
        self.assertEqual(m.classify("~/Library/Caches/ramcache_thumbs/x")[0], "索引/缩略图")
        self.assertEqual(m.classify("~/Library/Caches/ramcache_tmp")[0], "临时解包")
        # 敏感路径永不纳管（逐类验证）
        for p in ("~/Library/Cookies/x", "~/Library/Keychains/login.keychain",
                  "~/.ssh/known_hosts", "~/Library/Accounts/Accounts3.sqlite",
                  "~/Documents/cache", "~/Desktop/cache", "~/.config/chat/cache"):
            self.assertEqual(m.classify(p), (None, None), p)
        self.assertTrue(m.is_sensitive("~/Library/Cookies/x"))

    def test_t02_inactive_vram_leaves_real_cache_on_disk(self):
        src = self._mkcache("cache_a")
        self._custom("a", src)
        self._status(enabled=False)
        rep = self.m.enforce()
        self.assertFalse(rep["vram_active"])
        self.assertFalse(os.path.islink(src))
        self.assertEqual(open(os.path.join(src, "item.bin"), "rb").read(), b"cache-bytes")
        self.assertEqual(rep["errors"], [])

    def test_t03_active_vram_migrates_to_vram_tier_with_data_intact(self):
        src = self._mkcache("cache_b", size=4096)
        self._custom("b", src)
        self._status(quota=128.0, used=0.0)
        rep = self.m.enforce()
        self.assertTrue(rep["vram_active"])
        self.assertTrue(os.path.islink(src))
        tgt = os.path.realpath(src)
        self.assertTrue(tgt.startswith(os.path.realpath(self.vram) + "/_tier/"))
        self.assertTrue(os.path.isfile(os.path.join(tgt, "item.bin")))
        ent = self._state()["entries"]["b"]
        self.assertEqual(ent["tier"], "vram")
        self.assertIn("b", [a[0] for a in rep["actions"]])
        self.assertEqual(self._report()["counts"]["vram"], 1)

    def test_t04_vram_full_falls_back_to_ram_disk_not_blocking(self):
        src = self._mkcache("cache_c")
        self._custom("c", src)
        self._status(quota=128.0, used=126.0)  # 可用 128-126-8 < 0
        rep = self.m.enforce()
        self.assertTrue(os.path.islink(src))
        tgt = os.path.realpath(src)
        self.assertTrue(tgt.startswith(os.path.realpath(self.ram) + "/_vramfb/"), tgt)
        self.assertTrue(os.path.isfile(os.path.join(tgt, "item.bin")))
        self.assertEqual(self._state()["entries"]["c"]["status"], "fallback_ram_full")
        self.assertEqual(rep["errors"], [])

    def test_t05_vram_off_demotes_vram_link_to_ram_with_data(self):
        src = self._mkcache("cache_d")
        self._custom("d", src)
        self._status(quota=128.0, used=0.0)
        self.m.enforce()
        self.assertTrue(os.path.islink(src))
        self.assertIn("/_tier/", os.path.realpath(src))
        # 关闭显存卷后：回退内存盘，数据保留
        self._status(enabled=False)
        rep = self.m.enforce()
        self.assertTrue(os.path.islink(src))
        self.assertIn("/_vramfb/", os.path.realpath(src))
        self.assertTrue(os.path.isfile(os.path.join(src, "item.bin")))
        self.assertEqual(self._state()["entries"]["d"]["tier"], "ram")
        self.assertEqual(self._state()["entries"]["d"]["status"], "fallback_ram")
        self.assertEqual(rep["errors"], [])

    def test_t06_vram_and_ram_unavailable_restores_physical_dir(self):
        src = self._mkcache("cache_e")
        self._custom("e", src)
        self._status(quota=128.0, used=0.0)
        self.m.enforce()
        self.assertTrue(os.path.islink(src))
        # 显存关闭且内存盘挂载点不存在：必须恢复真实目录（不悬空、不阻塞）
        self._status(enabled=False)
        os.rmdir(self.ram)
        rep = self.m.enforce()
        self.assertFalse(os.path.islink(src))
        self.assertTrue(os.path.isdir(src))
        self.assertTrue(os.path.isfile(os.path.join(src, "item.bin")))
        self.assertEqual(self._state()["entries"]["e"]["tier"], "disk")
        self.assertEqual(rep["errors"], [])

    def test_t07_lru_evicts_oldest_vram_entry_when_quota_tight(self):
        a = self._mkcache("cache_old", size=512 * 1024)
        b = self._mkcache("cache_new", size=512 * 1024)
        self._custom("old", a)
        with open(os.path.join(self.state, "vram_tier_targets.json"), "w", encoding="utf-8") as f:
            json.dump({"targets": [{"key": "old", "path": a}, {"key": "new", "path": b}]}, f)
        self._status(quota=128.0, used=0.0)
        self.m.enforce()
        self.assertEqual(self._state()["entries"]["old"]["tier"], "vram")
        self.assertEqual(self._state()["entries"]["new"]["tier"], "vram")
        # 让 old 明显更久未使用，然后模拟显存占用超阈值触发 LRU 淘汰
        old_ts = time.time() - 3600
        for root, _, fns in os.walk(os.path.join(self.vram, "_tier", "old")):
            for fn in fns:
                os.utime(os.path.join(root, fn), (old_ts, old_ts))
            os.utime(root, (old_ts, old_ts))
        os.utime(os.path.join(self.vram, "_tier", "old"), (old_ts, old_ts))
        self._status(quota=128.0, used=120.3)  # floor=120，淘汰 old(0.5MiB) 后 119.8 足够
        rep = self.m.enforce()
        self.assertEqual(rep["evicted"], ["old"])
        self.assertEqual(self._state()["entries"]["old"]["tier"], "ram")
        self.assertIn("/_vramfb/old", os.path.realpath(a))
        self.assertEqual(self._state()["entries"]["new"]["tier"], "vram")
        self.assertTrue(os.path.isfile(os.path.join(a, "item.bin")))

    def test_t08_foreign_symlink_is_never_stolen(self):
        real = self._mkcache("cache_real")
        other = os.path.join(self.root, "other")
        os.makedirs(other, exist_ok=True)
        src = os.path.join(self.home, "cache_foreign")
        os.symlink(other, src)
        self._custom("foreign", src)
        self._status(quota=128.0, used=0.0)
        rep = self.m.enforce()
        self.assertTrue(os.path.islink(src))
        self.assertEqual(os.path.realpath(src), os.path.realpath(other))
        self.assertNotIn("foreign", self._state()["entries"])
        self.assertEqual(rep["errors"], [])

    def test_t09_stale_heartbeat_or_missing_gpu_treated_inactive(self):
        self._status(quota=128.0, used=0.0, fresh=False)
        active, reason = self.m.vram_active()
        self.assertFalse(active)
        self.assertIn("心跳", reason)
        self._status(enabled=False)
        active2, reason2 = self.m.vram_active()
        self.assertFalse(active2)
        self.assertIn("未开启", reason2)

    def test_t10_enforce_never_raises_on_broken_candidate(self):
        src = self._mkcache("cache_ok")
        self._custom("ok", src)
        # 追加一个非法/不存在的自定义目标，确认不抛异常且正常项仍成功
        with open(os.path.join(self.state, "vram_tier_targets.json"), "w", encoding="utf-8") as f:
            json.dump({"targets": [
                {"key": "ok", "path": src},
                {"key": "../bad", "path": "/etc/passwd"},
                {"key": "cookies", "path": os.path.join(self.home, "Cookies")},
            ]}, f)
        self._status(quota=128.0, used=0.0)
        rep = self.m.enforce()   # 不抛异常
        self.assertEqual(self._state()["entries"]["ok"]["tier"], "vram")
        self.assertNotIn("cookies", self._state()["entries"])
        self.assertTrue(rep["ok"] if "ok" in rep else True)
        # dry-run 不产生任何移动/改链
        src2 = self._mkcache("cache_dry")
        self._custom("dry", src2)
        rep2 = self.m.enforce(dry_run=True)
        self.assertFalse(os.path.islink(src2))
        self.assertTrue(rep2["dry_run"])
        self.assertIn("dry", [a[0] for a in rep2["actions"]])


if __name__ == "__main__":
    unittest.main(verbosity=2)
