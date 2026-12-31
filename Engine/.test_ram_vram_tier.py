#!/usr/bin/env python3
"""显存优先智能缓存放置层回归（临时目录隔离，不触碰真实用户缓存）。"""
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
        # 固定 swap 口径：预算断言不随宿主当前 swap 水位（如主机构建后 300+MiB）波动
        os.environ["WB_VRAM_TIER_SWAP_USED_MIB"] = "0"

    def tearDown(self):
        for k in ("WB_RAM_HOME", "WB_VRAM_MNT", "WB_RAM_MNT", "WB_VRAM_TIER_TEST_MOUNT",
                  "WB_VRAM_TIER_ONLY_CUSTOM", "WB_VRAM_TIER_STATUS", "WB_VRAM_TIER_STATE",
                  "WB_VRAM_TIER_REPORT", "WB_VRAM_TIER_LEARN", "WB_VRAM_TIER_DISCOVERED",
                  "WB_VRAM_TIER_TARGETS", "WB_VRAM_TIER_SCAN_HOME", "WB_VRAM_TIER_AUTO_DISCOVER",
                  "WB_VRAM_TIER_MEM_AVAIL_MIB", "WB_VRAM_TIER_RAM_BUDGET_MIB",
                  "WB_VRAM_TIER_DISCOVER_TTL", "WB_VRAM_TIER_RAM_SHARE",
                  "WB_VRAM_TIER_DISCOVER_MIN_MIB",
                  "WB_VRAM_TIER_DISCOVER_GENERIC_MIN_MIB", "WB_VRAM_TIER_SWAP_USED_MIB"):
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

    # ---------- 智能分析 / 学习 / 平衡 / 自动发现 ----------

    def _files(self, dirpath, files, mtime=None):
        os.makedirs(dirpath, exist_ok=True)
        for name, data in files.items():
            p = os.path.join(dirpath, name)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(data if isinstance(data, bytes) else data.encode("utf-8"))
            if mtime is not None:
                os.utime(p, (mtime, mtime))
        if mtime is not None:
            os.utime(dirpath, (mtime, mtime))
        return dirpath

    def _learn(self):
        with open(os.environ["WB_VRAM_TIER_LEARN"], encoding="utf-8") as f:
            return json.load(f)

    def test_t11_file_type_analysis_realtime_and_vram_fit(self):
        m = self.m
        now = time.time()
        b = self._files(os.path.join(self.home, "t11_build"), {
            "a.o": b"x" * 1000, "lib.rlib": b"x" * 2000, "x.d": b"x" * 10,
            "pk.whl": b"x" * 3000, "img.png": b"x" * 400,
        })
        prof = m.analyze_dir(b, now=now)
        self.assertEqual(prof["groups"]["build"], 3010)
        self.assertEqual(prof["groups"]["archive"], 3000)
        self.assertEqual(prof["groups"]["media"], 400)
        self.assertGreaterEqual(prof["vram_fit"], 0.9)
        self.assertFalse(prof["realtime"])
        self.assertEqual(prof["dominant"], "build")

        db = self._files(os.path.join(self.home, "t11_db"), {"state.sqlite": b"x" * 4096, "b.o": b"x" * 100})
        pdb = m.analyze_dir(db, now=now)
        self.assertTrue(pdb["realtime"])
        self.assertLess(pdb["vram_fit"], 0.5)
        self.assertIsNotNone(m._unsuit_reason(pdb, "cold", False, now))

        lf = self._files(os.path.join(self.home, "t11_log_fresh"), {"app.log": b"x" * 4096, "b.o": b"x" * 100}, mtime=now - 10)
        plf = m.analyze_dir(lf, now=now)
        self.assertTrue(plf["realtime"], "活跃日志属实时写，不进显存")
        lc = self._files(os.path.join(self.home, "t11_log_cold"), {"app.log": b"x" * 4096, "b.o": b"x" * 100}, mtime=now - 3600)
        plc = m.analyze_dir(lc, now=now)
        self.assertFalse(plc["realtime"])
        self.assertGreaterEqual(plc["vram_fit"], 0.9)

        lk = self._files(os.path.join(self.home, "t11_lock"), {"db.lock": b"x" * 4096})
        self.assertTrue(m.analyze_dir(lk, now=now)["realtime"])
        src = self._files(os.path.join(self.home, "t11_src"), {"a.swift": b"x" * 4096, "b.o": b"x" * 100}, mtime=now - 3600)
        psrc = m.analyze_dir(src, now=now)
        self.assertFalse(psrc["realtime"])
        self.assertLess(psrc["vram_fit"], 0.2)
        self.assertIn("非冷缓存", m._unsuit_reason(psrc, "cold", False, now))
        # 构建输出语境（dist/target）：编译生成的 js/html/css 视为构建产物而非源码
        dist = self._files(os.path.join(self.home, "t11_dist"), {"app.js": b"x" * 4096, "index.html": b"x" * 512, "a.png": b"x" * 64}, mtime=now - 3600)
        plain = m.analyze_dir(dist, now=now)
        built = m.analyze_dir(dist, now=now, build_context=True)
        self.assertLess(plain["vram_fit"], 0.5)
        self.assertGreaterEqual(built["vram_fit"], 0.9)
        self.assertTrue(m._build_context("build_out", "/x/proj/dist", False))
        self.assertTrue(m._build_context("auto_x", "/x/anything", True))
        self.assertFalse(m._build_context("custom", "/x/code/src", False))
        # 超大目录：给出明确「超过显存卷上限」原因而不是含混的余量不足
        big = dict(built)
        big["total_bytes"] = 2000 << 20
        t, why = m._plan_target(big, "cold", False, now, 56.0, True, 64.0, 2000.0, cap_mib=460.0)
        self.assertEqual(t, "disk")
        self.assertIn("超过显存卷上限", why)

    def test_t11b_rule_build_cache_uses_file_level_not_whole_dir(self):
        """规则命中的构建缓存（auto=False，如 cargo_registry）也必须文件级差异化，禁止整目录搬显存。"""
        m = self.m
        self._status(quota=128.0, used=0.0)
        src = self._files(os.path.join(self.home, "cargo_registry"),
                          {"pkg/a.crate": b"x" * (64 * 1024), "index/b.json": b"y" * 4096},
                          mtime=time.time() - 7200)
        ent = {"key": "cargo_registry", "category": "构建缓存", "path": src,
               "auto": False, "size_mib": 10.0}
        with mock.patch.object(m, "social_enforce", return_value={
                "candidates": 0, "placed": 0, "demand_mib": 0.0,
                "actions": [], "errors": [], "skipped": []}), \
             mock.patch.object(m, "candidate_entries", return_value=[ent]), \
             mock.patch.object(m, "_migrate_real_to", return_value=(True, "")) as mig:
            rep = m.enforce(now=time.time())
        self.assertEqual(mig.call_args_list, [], "规则构建缓存不得整目录复制到显存")
        self.assertFalse(os.path.islink(src))
        self.assertTrue(os.path.isfile(os.path.join(src, "pkg", "a.crate")))
        st = self._state()
        e = st["entries"]["cargo_registry"]
        self.assertEqual(e["tier"], "disk")
        self.assertEqual(e["status"], "file_level")
        self.assertEqual(rep["errors"], [])

    def test_t12_learning_ewma_hot_cold_and_prune(self):
        m = self.m
        t0 = time.time()
        d = self._files(os.path.join(self.home, "t12"), {"a.o": b"x" * 1024}, mtime=t0 - 10)
        learn = {"items": {}}
        self.assertEqual(m.update_learn(learn, d, m.analyze_dir(d, now=t0), t0), "unknown")
        rec = learn["items"][d]
        self.assertEqual((rec["samples"], rec["heat"], rec["ewma_mib_min"]), (1, "unknown", 0.0))

        # 第二轮：新增文件且 mtime 前进 → 热
        self._files(d, {"b.o": b"x" * 4096}, mtime=t0 + 60)
        self.assertEqual(m.update_learn(learn, d, m.analyze_dir(d, now=t0 + 60), t0 + 60), "hot")
        rec = learn["items"][d]
        self.assertGreaterEqual(rec["hot_streak"], 1)
        self.assertGreater(rec["ewma_mib_min"], 0.0)
        self.assertEqual(rec["samples"], 2)

        # 第三轮：无变化且超过迟滞窗口 → 冷
        h = m.update_learn(learn, d, m.analyze_dir(d, now=t0 + 60 + 200), t0 + 60 + 200)
        self.assertEqual(h, "cold")
        rec = learn["items"][d]
        self.assertGreaterEqual(rec["cold_streak"], 1)
        self.assertEqual(rec["hot_streak"], 0)

        # 第四轮：仅 mtime 前进（触达写）→ 重新判热，ewma 保留正值
        os.utime(os.path.join(d, "b.o"), (t0 + 300, t0 + 300))
        h = m.update_learn(learn, d, m.analyze_dir(d, now=t0 + 300), t0 + 300)
        self.assertEqual(h, "hot")
        self.assertGreater(learn["items"][d]["ewma_mib_min"], 0.0)

        # 过期清理：8 天前记录被移除，新记录保留
        learn["items"]["/tmp/stale"] = {"ts": t0 - 8 * 86400, "bytes": 1}
        m.prune_learn(learn, t0)
        self.assertNotIn("/tmp/stale", learn["items"])
        self.assertIn(d, learn["items"])

    def test_t13_realtime_and_source_dirs_never_go_to_vram(self):
        m = self.m
        db = self._files(os.path.join(self.home, "t13_db"), {"data.sqlite": b"x" * 2048, "a.o": b"x" * 1024})
        src = self._files(os.path.join(self.home, "t13_src"), {"main.swift": b"x" * 4096, "a.o": b"x" * 100})
        with open(os.path.join(self.state, "vram_tier_targets.json"), "w", encoding="utf-8") as f:
            json.dump({"targets": [{"key": "db13", "path": db}, {"key": "src13", "path": src}]}, f)
        self._status(quota=128.0, used=0.0)
        os.environ["WB_VRAM_TIER_MEM_AVAIL_MIB"] = "4096"
        rep = m.enforce()
        self.assertTrue(os.path.islink(db))
        self.assertIn("/_vramfb/db13", os.path.realpath(db))
        ent = self._state()["entries"]["db13"]
        self.assertEqual((ent["tier"], ent["status"], ent["realtime"]), ("ram", "realtime_ram", True))
        self.assertTrue(os.path.isfile(os.path.join(db, "data.sqlite")))
        # 源码占比高的目录不进显存，也不进内存盘预算以外的层
        self.assertNotIn("/_tier/", os.path.realpath(src))
        self.assertEqual(self._state()["entries"]["src13"]["tier"], "ram")
        self.assertEqual(rep["errors"], [])
        self.assertEqual(rep["counts"]["vram"], 0)

    def test_t14_auto_discovery_finds_caches_and_skips_sensitive_own_small(self):
        m = self.m
        fake = os.path.join(self.root, "fakehome")
        big = b"x" * (1200 * 1024)
        pip = self._files(os.path.join(fake, ".cache", "pip"), {"http/a.whl": big})
        nm = self._files(os.path.join(fake, "WorkBuddy", "proj", "node_modules", ".cache"), {"babel/c.json": big})
        tgt = self._files(os.path.join(fake, "WorkBuddy", "proj", "target"), {"debug/lib.rlib": big})
        self._files(os.path.join(fake, "WorkBuddy", "small", "target"), {"tiny.o": b"x" * 10})
        tok = self._files(os.path.join(fake, "Library", "Caches", "token-cache"), {"a.bin": big})
        own = self._files(os.path.join(fake, "WorkBuddy", "proj", "build"), {"app.o": big})
        os.environ.pop("WB_VRAM_TIER_ONLY_CUSTOM", None)
        os.environ["WB_VRAM_TIER_AUTO_DISCOVER"] = "1"
        os.environ["WB_VRAM_TIER_SCAN_HOME"] = fake
        os.environ["WB_VRAM_TIER_DISCOVERED"] = os.path.join(self.state, "vram_tier_discovered.json")
        old_root = m.REPO_BUILD_ROOT
        m.REPO_BUILD_ROOT = own
        try:
            disc = m.discover(force=True)
            paths = {it["path"] for it in disc["items"]}
            self.assertIn(os.path.abspath(pip), paths, "~/.cache/pip 应被发现")
            self.assertIn(os.path.abspath(nm), paths, "node_modules/.cache 应被发现")
            self.assertIn(os.path.abspath(tgt), paths, "项目 target 应被发现")
            self.assertNotIn(os.path.abspath(tok), paths, "敏感名 -cache 不得发现")
            self.assertNotIn(os.path.abspath(own) + "/", paths)
            self.assertNotIn(os.path.abspath(own), paths, "自身 build 目录不得纳入")
            self.assertGreaterEqual(disc["skipped"]["sensitive"], 1)
            self.assertGreaterEqual(disc["skipped"]["small"], 1)
            self.assertGreaterEqual(disc["skipped"]["own_build"], 1)
            for it in disc["items"]:
                self.assertTrue(it["key"].startswith("auto_"))
                self.assertTrue(it["auto"])
            # TTL 缓存：不 force 时复用缓存（新增目录不会立即出现）
            extra = self._files(os.path.join(fake, ".cache", "uv-cache"), {"d.whl": big})
            again = m.discover()
            self.assertNotIn(os.path.abspath(extra), {it["path"] for it in again["items"]})
            self.assertEqual(again["items"], disc["items"])
            # candidate_paths 自动合并自动发现项
            entries = m.candidate_entries()
            autos = [e for e in entries if e.get("auto")]
            self.assertEqual(len(autos), disc["found"])
            # 关闭自动发现后不再返回自动项且不写缓存文件
            os.environ["WB_VRAM_TIER_AUTO_DISCOVER"] = "0"
            os.remove(os.environ["WB_VRAM_TIER_DISCOVERED"])
            off = m.discover()
            self.assertFalse(off["enabled"])
            self.assertEqual(off["found"], 0)
            self.assertFalse(any(e.get("auto") for e in m.candidate_entries()))
            self.assertFalse(os.path.exists(os.environ["WB_VRAM_TIER_DISCOVERED"]))
        finally:
            m.REPO_BUILD_ROOT = old_root

    def test_t15_ram_budget_zero_keeps_disk_and_reports_reason(self):
        m = self.m
        src = self._mkcache("t15_cache")
        self._custom("t15", src)
        self._status(quota=128.0, used=126.0)  # 显存余量 0，只能靠内存盘
        os.environ["WB_VRAM_TIER_RAM_BUDGET_MIB"] = "0"
        rep = m.enforce()
        self.assertFalse(os.path.islink(src), "内存盘预算为 0 时不得迁入内存盘")
        self.assertTrue(os.path.isfile(os.path.join(src, "item.bin")))
        ent = self._state()["entries"]["t15"]
        self.assertEqual((ent["tier"], ent["status"]), ("disk", "kept_disk"))
        self.assertTrue(rep["budgets"]["ram_pressure"])
        self.assertEqual(rep["budgets"]["ram_budget_mib"], 0.0)
        self.assertEqual(rep["errors"], [])
        sk = [s for s in rep["skipped"] if s["key"] == "t15"]
        self.assertTrue(sk and "内存盘" in sk[0]["reason"], rep["skipped"])
        # 放宽预算后同一条目回退内存盘
        os.environ["WB_VRAM_TIER_RAM_BUDGET_MIB"] = "64"
        rep2 = m.enforce()
        self.assertTrue(os.path.islink(src))
        self.assertIn("/_vramfb/t15", os.path.realpath(src))
        self.assertEqual(self._state()["entries"]["t15"]["status"], "fallback_ram_full")
        self.assertEqual(rep2["budgets"]["ram_budget_mib"], 64.0)

    def test_t16_hot_and_realtime_items_demote_from_vram(self):
        m = self.m
        t0 = time.time()
        hot = self._files(os.path.join(self.home, "t16_hot"), {"a.o": b"x" * 4096}, mtime=t0 - 10)
        rt = self._files(os.path.join(self.home, "t16_rt"), {"a.o": b"x" * 4096}, mtime=t0 - 10)
        with open(os.path.join(self.state, "vram_tier_targets.json"), "w", encoding="utf-8") as f:
            json.dump({"targets": [{"key": "hot16", "path": hot}, {"key": "rt16", "path": rt}]}, f)
        self._status(quota=128.0, used=0.0)
        os.environ["WB_VRAM_TIER_MEM_AVAIL_MIB"] = "4096"
        m.enforce(now=t0)
        self.assertIn("/_tier/hot16", os.path.realpath(hot))
        self.assertIn("/_tier/rt16", os.path.realpath(rt))

        # hot：目录增长且 mtime 前进 → 学习判热 → 从显存降回内存盘
        self._files(hot, {"b.o": b"x" * 8192}, mtime=t0 + 2)
        rep = m.enforce(now=t0 + 2)
        self.assertIn("/_vramfb/hot16", os.path.realpath(hot))
        ent = self._state()["entries"]["hot16"]
        self.assertEqual((ent["tier"], ent["status"], ent["heat"]), ("ram", "hot_ram_demoted", "hot"))
        self.assertTrue(os.path.isfile(os.path.join(hot, "b.o")))
        self.assertIn("hot16", [a[0] for a in rep["actions"]])
        # rt：出现 sqlite 文件 → 实时性敏感 → 从显存降回内存盘（即使此前判定冷）
        self._files(rt, {"state.sqlite": b"x" * 8192}, mtime=t0 + 2)
        rep2 = m.enforce(now=t0 + 3)
        self.assertIn("/_vramfb/rt16", os.path.realpath(rt))
        ent2 = self._state()["entries"]["rt16"]
        self.assertEqual((ent2["tier"], ent2["status"], ent2["realtime"]), ("ram", "realtime_ram_demoted", True))
        self.assertEqual(rep2["errors"], [])

    def test_t17_report_budgets_learn_discover_schema(self):
        m = self.m
        src = self._files(os.path.join(self.home, "t17"), {"a.o": b"x" * (64 * 1024)})
        self._custom("t17", src)
        self._status(quota=128.0, used=0.0)
        os.environ["WB_VRAM_TIER_MEM_AVAIL_MIB"] = "4096"
        rep = m.enforce()
        for k in ("budgets", "learn", "discover", "skipped", "bytes_mib", "counts", "entries"):
            self.assertIn(k, rep)
        for k in ("vram_free_mib", "ram_budget_mib", "ram_used_mib", "ram_fs_avail_mib",
                  "mem_avail_mib", "ram_pressure", "ram_share"):
            self.assertIn(k, rep["budgets"])
        self.assertEqual(rep["budgets"]["mem_avail_mib"], 4096.0)
        self.assertAlmostEqual(rep["budgets"]["ram_budget_mib"], 4096.0 * 0.15, places=1)
        for k in ("cold", "hot", "unknown", "realtime"):
            self.assertIn(k, rep["learn"])
        self.assertEqual(rep["learn"]["cold"] + rep["learn"]["hot"] + rep["learn"]["unknown"],
                         rep["counts"]["total"])
        self.assertFalse(rep["discover"]["enabled"])
        self.assertEqual(rep["counts"]["vram"], 1)
        self.assertGreater(rep["bytes_mib"]["vram"], 0.0)
        ent = rep["entries"]["t17"]
        for k in ("vram_fit", "realtime", "heat", "reason", "dominant", "auto"):
            self.assertIn(k, ent)
        self.assertEqual(ent["tier"], "vram")
        self.assertTrue(ent["auto"] is False)
        rep_dry = m.enforce(dry_run=True)
        self.assertTrue(rep_dry["dry_run"])
        # 状态接口汇总
        st = m.status()
        for k in ("budgets", "learn", "discover", "counts", "bytes_mib", "skipped"):
            self.assertIn(k, st)

    def test_t18_discover_migration_respects_cooldown_and_budget(self):
        """自动发现目录：近期有写入(冷却中)不迁移；冷却后按预算进显存；显存不足且内存盘预算 0 时保留物理。"""
        m = self.m
        now = time.time()
        fake = os.path.join(self.root, "fakehome2")
        target_dir = os.path.join(fake, "WorkBuddy", "proj", "target")
        # 1) 冷却期内（最新 mtime=now-10）
        self._files(os.path.join(target_dir, "debug"), {"a.rlib": b"x" * (64 * 1024)}, mtime=now - 10)
        os.environ.pop("WB_VRAM_TIER_ONLY_CUSTOM", None)
        os.environ["WB_VRAM_TIER_AUTO_DISCOVER"] = "1"
        os.environ["WB_VRAM_TIER_SCAN_HOME"] = fake
        os.environ["WB_VRAM_TIER_DISCOVERED"] = os.path.join(self.state, "vram_tier_discovered.json")
        os.environ["WB_VRAM_TIER_DISCOVER_MIN_MIB"] = "0.05"
        self._status(quota=128.0, used=0.0)
        os.environ["WB_VRAM_TIER_RAM_BUDGET_MIB"] = "64"
        # 仅让自动发现项参与：把规则目录指向不存在的临时 home 不可行，这里直接验证候选与单条决策
        disc = m.discover(force=True)
        self.assertEqual(disc["found"], 1, disc)
        item = disc["items"][0]
        prof = m.analyze_dir(item["path"], now=now)
        why = m._plan_target(prof, "unknown", True, now, 56.0, True, 64.0, prof["total_bytes"] / 1048576.0)
        self.assertEqual(why[0], "disk")
        self.assertIn("冷却", why[1])
        # 2) 冷却后（mtime 早于 300s）：冷构建产物 → 显存
        old = now - 3600
        for dp, dns, fns in os.walk(target_dir):
            for fn in fns:
                os.utime(os.path.join(dp, fn), (old, old))
            os.utime(dp, (old, old))
        prof2 = m.analyze_dir(target_dir, now=now)
        t2 = m._plan_target(prof2, "cold", True, now, 56.0, True, 64.0, prof2["total_bytes"] / 1048576.0)
        self.assertEqual(t2[0], "vram")
        # 3) 显存余量不足 + 内存盘预算 0 → 保留物理
        os.environ["WB_VRAM_TIER_RAM_BUDGET_MIB"] = "0"
        t3 = m._plan_target(prof2, "cold", True, now, 0.0, True, 0.0, prof2["total_bytes"] / 1048576.0)
        self.assertEqual(t3[0], "disk")
        self.assertIn("余量", t3[1])

    def test_t19_true_size_used_when_file_sample_truncated(self):
        """文件数超过 1200 采样上限时必须用真实目录大小做显存上限判定（不能拿采样体积误判可放入）。"""
        m = self.m
        big = os.path.join(self.home, "t19_big")
        os.makedirs(big, exist_ok=True)
        payload = b"x" * 4096
        for i in range(1205):
            with open(os.path.join(big, "f%04d.o" % i), "wb") as f:
                f.write(payload)
        prof = m.analyze_dir(big)
        self.assertTrue(prof["sampled"])
        self.assertEqual(prof["files"], 1200)
        true_mib = m._dir_size(big) / 1048576.0
        self.assertGreater(true_mib, prof["total_bytes"] / 1048576.0)
        # 伪造显存卷硬上限 1 MiB（真实 4.7 MiB 超限）：必须判 disk 且跳过原因用真实体积
        self._custom("t19", big)
        with open(os.environ["WB_VRAM_TIER_STATUS"], "w", encoding="utf-8") as f:
            now = time.time()
            json.dump({"daemon": True, "enabled": True, "mounted": True, "quota_mib": 128.0,
                       "used_mib": 0.0, "hard_limit_mib": 1.0,
                       "updated": now, "heartbeat": now}, f)
        os.environ["WB_VRAM_TIER_RAM_BUDGET_MIB"] = "0"
        rep = m.enforce(dry_run=True)
        self.assertEqual(rep["entries"]["t19"]["tier"], "disk")
        self.assertAlmostEqual(rep["entries"]["t19"]["bytes"] / 1048576.0, true_mib, places=2)
        sk = [s for s in rep["skipped"] if s["key"] == "t19"]
        self.assertEqual(len(sk), 1, rep["skipped"])
        self.assertIn("超过显存卷上限", sk[0]["reason"])
        self.assertAlmostEqual(sk[0]["size_mib"], true_mib, places=2)


    def test_t20_discover_top_level_arbitrary_projects_and_generic_caches(self):
        """T20：自动发现覆盖任意顶层项目目录与 ~/Library/Caches 通用应用缓存；系统缓存/小目录排除。"""
        m = self.m
        fake = os.path.join(self.root, "fake20")
        big = b"x" * (1200 * 1024)
        proj = self._files(os.path.join(fake, "ArbitraryProj", "sub", "target"), {"debug/a.rlib": big})
        generic = self._files(os.path.join(fake, "Library", "Caches", "SomeAppData"), {"blob.bin": big})
        denied = self._files(os.path.join(fake, "Library", "Caches", "PassKit"), {"blob.bin": big})
        small = self._files(os.path.join(fake, "Library", "Caches", "TinyAppData"), {"blob.bin": b"x" * 1024})
        hidden = self._files(os.path.join(fake, ".hidden", "target"), {"a.o": big})
        os.environ.pop("WB_VRAM_TIER_ONLY_CUSTOM", None)
        os.environ["WB_VRAM_TIER_AUTO_DISCOVER"] = "1"
        os.environ["WB_VRAM_TIER_SCAN_HOME"] = fake
        os.environ["WB_VRAM_TIER_DISCOVERED"] = os.path.join(self.state, "vram_tier_discovered20.json")
        os.environ["WB_VRAM_TIER_DISCOVER_GENERIC_MIN_MIB"] = "1.0"
        old_root = m.REPO_BUILD_ROOT
        m.REPO_BUILD_ROOT = os.path.join(self.state, "own_build")
        try:
            disc = m.discover(force=True)
            paths = {it["path"]: it for it in disc["items"]}
            self.assertIn(os.path.abspath(proj), paths, "任意顶层项目中的 target 应被发现")
            self.assertEqual(paths[os.path.abspath(proj)]["category"], "自动发现·构建产物")
            self.assertIn(os.path.abspath(generic), paths, "~/Library/Caches 通用应用缓存应被发现")
            self.assertEqual(paths[os.path.abspath(generic)]["category"], "自动发现·应用缓存")
            self.assertNotIn(os.path.abspath(denied), paths, "系统框架缓存（PassKit 等）不得发现")
            self.assertNotIn(os.path.abspath(small), paths, "小于阈值的缓存不得发现")
            self.assertNotIn(os.path.abspath(hidden), paths, "隐藏顶层目录不得扫描")
            self.assertGreaterEqual(disc["skipped"]["small"], 1)
        finally:
            m.REPO_BUILD_ROOT = old_root

    def test_t20b_split_oversized_build_dir_into_cold_units(self):
        """T20b：超过显存上限的超大构建产物按冷编译单元下钻发现，避免整体留物理盘。"""
        m = self.m
        fake = os.path.join(self.root, "fake20b")
        target = os.path.join(fake, "BigProj", "target")
        sess = os.path.join(target, "debug", "incremental", "core-abc", "s-hpfy")
        out = os.path.join(target, "debug", "build", "wb-core", "hash1", "out")
        for p in (sess, out):
            os.makedirs(p, exist_ok=True)
        os.environ.pop("WB_VRAM_TIER_ONLY_CUSTOM", None)
        os.environ["WB_VRAM_TIER_AUTO_DISCOVER"] = "1"
        os.environ["WB_VRAM_TIER_SCAN_HOME"] = fake
        os.environ["WB_VRAM_TIER_DISCOVERED"] = os.path.join(self.state, "vram_tier_discovered20b.json")
        orig_size = m._dir_size
        orig_root = m.REPO_BUILD_ROOT
        m.REPO_BUILD_ROOT = os.path.join(self.state, "own_build")

        def fake_size(path, limit=1 << 34):
            ap = os.path.abspath(path)
            if ap == os.path.abspath(target):
                return 2200 * 1048576
            if ap == os.path.abspath(os.path.dirname(sess)):
                return 700 * 1048576
            if ap == os.path.abspath(sess):
                return 515 * 1048576
            if ap == os.path.abspath(out):
                return 360 * 1048576
            return 0

        m._dir_size = fake_size
        try:
            disc = m.discover(force=True)
            paths = {it["path"]: it["category"] for it in disc["items"]}
            self.assertIn(os.path.abspath(target), paths)
            self.assertEqual(paths[os.path.abspath(target)], "自动发现·构建产物")
            self.assertEqual(paths.get(os.path.abspath(sess)), "自动发现·冷构建单元")
            self.assertEqual(paths.get(os.path.abspath(out)), "自动发现·冷构建单元")
            self.assertLessEqual(next(it["size_mib"] for it in disc["items"]
                                      if it["path"] == os.path.abspath(sess)), m.BUILD_UNIT_MAX_MIB)
        finally:
            m._dir_size = orig_size
            m.REPO_BUILD_ROOT = orig_root


    # --- V34 显存统计口径与复制错误诊断逐实例回归 ---
    def test_v34_01_vram_bytes_uses_status_data_mib_without_double_count(self):
        """V34-1：status data_mib=708.311 且 entries vram=0 → 708.3；entries 更大时取 entries 不重复计量。"""
        m = self.m
        st = {"daemon": True, "enabled": True, "mounted": True, "quota_mib": 1024.0,
              "used_mib": 0.0, "updated": time.time(), "heartbeat": time.time(),
              "data_mib": 708.311}
        with open(os.environ["WB_VRAM_TIER_STATUS"], "w", encoding="utf-8") as f:
            json.dump(st, f)
        rep = m.enforce(dry_run=True)
        self.assertEqual(rep["bytes_mib"]["vram"], 708.3)
        self.assertEqual(rep["counts"]["vram"], 0)
        # entries 已有更大值时取 entries，绝不叠加 status
        with open(os.environ["WB_VRAM_TIER_STATE"], "w", encoding="utf-8") as f:
            json.dump({"entries": {"big": {"tier": "vram", "bytes": 900 * 1048576,
                                           "path": os.path.join(self.root, "missing_vram_entry")}}}, f)
        rep2 = m.enforce(dry_run=True)
        self.assertEqual(rep2["bytes_mib"]["vram"], 900.0)

    def test_v34_02a_copy_contents_error_records_src_dst_and_exception(self):
        """V34-2a：_copy_contents 抛出权限异常 → 记录源/目标路径与 <=200 字符异常摘要。"""
        m = self.m
        src = os.path.join(self.root, "src_copy")
        dst = os.path.join(self.root, "vram", "social", "qq", "Cache.tier_tmp")
        os.makedirs(src)
        with open(os.path.join(src, "blob.bin"), "wb") as f:
            f.write(b"x")
        with mock.patch.object(m.shutil, "copy2",
                               side_effect=PermissionError(13, "Permission denied", src)):
            self.assertFalse(m._copy_contents(src, dst))
        detail = m._last_copy_error()
        self.assertIn(src, detail)
        self.assertIn(dst, detail)
        self.assertIn("PermissionError", detail)
        self.assertLessEqual(len(detail), 200)

    def test_v34_03_status_missing_or_corrupt_falls_back_to_zero(self):
        """V34-3：vramfs_status.json 缺失/损坏 → bytes_mib.vram 回退 0，不抛异常。"""
        m = self.m
        status = os.environ["WB_VRAM_TIER_STATUS"]
        if os.path.exists(status):
            os.remove(status)
        rep = m.enforce(dry_run=True)
        self.assertEqual(rep["bytes_mib"]["vram"], 0.0)
        with open(status, "w", encoding="utf-8") as f:
            f.write("{not-valid-json")
        rep2 = m.enforce(dry_run=True)
        self.assertEqual(rep2["bytes_mib"]["vram"], 0.0)


    # --- V37 第 2 轮长路径错误诊断与心跳新鲜度门控逐实例回归 ---
    def test_v37_01_long_paths_error_summary_puts_exception_first(self):
        """V37-1：两侧 150+ 字符长容器路径注入 PermissionError / ENOSPC → 异常类型与 errno 最前、总长 <=400。"""
        m = self.m
        tail = ("/Library/Containers/com.tencent.xinWeChat.inst/Data/Documents/"
                "xwechat_files/wxid_abcdef123456/cache/2026-12/Sns/segment/part"
                "/subdir/deep/nested/level")
        rel_tail = tail.lstrip("/")
        src = os.path.join(self.root, "home", rel_tail, "Cache")
        dst = os.path.join(self.vram, "显存社交数据", "wechat-inst", rel_tail, "Cache.tier_tmp")
        self.assertGreater(len(src), 150)
        self.assertGreater(len(dst), 150)
        os.makedirs(src, exist_ok=True)
        with open(os.path.join(src, "blob.bin"), "wb") as f:
            f.write(b"X" * 128)
        for exc, prefix, errno in (
            (PermissionError(13, "Permission denied"), "PermissionError", "13"),
            (OSError(28, "No space left on device"), "OSError(28,", "28"),
        ):
            with self.subTest(exc=prefix):
                with mock.patch.object(m.shutil, "copy2", side_effect=exc):
                    self.assertFalse(m._copy_contents(src, dst))
                detail = m._last_copy_error()
                self.assertTrue(detail.startswith(prefix), detail)
                self.assertIn(errno, detail)
                self.assertIn("..." + src[-80:], detail)
                self.assertIn("..." + dst[-80:], detail)
                self.assertLessEqual(len(detail), 400)

    def test_v37_03_status_heartbeat_freshness_gates_data_mib(self):
        """V37-3：心跳过期 + data_mib=708 → bytes_mib.vram=0；心跳新鲜 → 708.3（V34-01 不退化）。"""
        m = self.m
        status = os.environ["WB_VRAM_TIER_STATUS"]
        now = time.time()
        stale = {"daemon": True, "enabled": True, "mounted": True, "quota_mib": 1024.0,
                 "used_mib": 0.0, "updated": now - 120, "heartbeat": now - 120,
                 "data_mib": 708.311}
        with open(status, "w", encoding="utf-8") as f:
            json.dump(stale, f)
        os.utime(status, (now - 120, now - 120))
        rep = m.enforce(dry_run=True, now=now)
        self.assertEqual(rep["bytes_mib"]["vram"], 0.0)
        fresh = dict(stale, updated=now, heartbeat=now)
        with open(status, "w", encoding="utf-8") as f:
            json.dump(fresh, f)
        os.utime(status, (now, now))
        rep2 = m.enforce(dry_run=True, now=now)
        self.assertEqual(rep2["bytes_mib"]["vram"], 708.3)


class VramSocialTierTests(unittest.TestCase):
    """T21–T24：QQ/微信缓存图片、朋友圈广告图、不重要日志入显存逐实例覆盖。"""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="wb_vt_social_")
        self.home = os.path.join(self.root, "home")
        self.vram = os.path.join(self.root, "vram")
        self.ram = os.path.join(self.root, "ram")
        self.state = os.path.join(self.root, "state")
        for d in (self.home, self.vram, self.ram, self.state):
            os.makedirs(d, exist_ok=True)
        os.environ["WB_SOCIAL_HOME"] = self.home
        os.environ["WB_SOCIAL_BACKING"] = os.path.join(self.state, "内存盘社交数据")
        os.environ["WB_RAM_HOME"] = self.state
        os.environ["WB_VRAM_MNT"] = self.vram
        os.environ["WB_RAM_MNT"] = self.ram
        os.environ.pop("WB_VRAM_TIER_ONLY_CUSTOM", None)
        os.environ["WB_VRAM_TIER_SOCIAL"] = "1"
        # 隔离状态文件（守护真实状态不得被测试读取）
        with open(os.path.join(self.state, "vramfs_status.json"), "w", encoding="utf-8") as f:
            json.dump({"daemon": True, "enabled": True, "mounted": True,
                       "quota_mib": 128.0, "used_mib": 0.0,
                       "updated": time.time(), "heartbeat": time.time()}, f)
        cont = os.path.join(self.home, "Library/Containers")
        self.qq = os.path.join(cont, "com.tencent.qq/Data/Library/Application Support/QQ")
        self.wx = os.path.join(cont, "com.tencent.xinWeChat.inst/Data/Documents/xwechat_files")
        # QQ：可再生缓存/日志 + 聊天图片(media)；浏览器内核缓存（Partitions/*/Cache 等）已改由
        # .ram_browser_cache.py 放专用内存盘，不再进入显存层
        self.qq_cache = os.path.join(self.qq, "global/nt_data/Log")
        self.qq_log = os.path.join(self.qq, "nt_qq_test/nt_data/log")
        self.qq_pic = os.path.join(self.qq, "nt_qq_test/nt_data/Pic")
        # 微信：朋友圈/广告图缓存 + 日志 + 聊天图片(media)
        self.wx_sns = os.path.join(self.wx, "wxid_a/cache/2026-12/Sns")
        self.wx_log = os.path.join(self.wx, "wxid_a/app_data/log")
        self.wx_pic = os.path.join(self.wx, "wxid_a/msg/attach")
        for d in (self.qq_cache, self.qq_log, self.qq_pic,
                  self.wx_sns, self.wx_log, self.wx_pic):
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "blob.bin"), "wb") as f:
                f.write(b"X" * 32768)
        self.social = load("wb_social_vram_test", ".ram_social.py")
        self.tier = load("wb_vram_tier_social_test", ".ram_vram_tier.py")

    def tearDown(self):
        for k in ("WB_SOCIAL_HOME", "WB_SOCIAL_BACKING", "WB_VRAM_TIER_SOCIAL",
                  "WB_RAM_HOME", "WB_VRAM_MNT", "WB_RAM_MNT",
                  "WB_VRAM_TIER_STATUS", "WB_VRAM_TIER_STATE", "WB_VRAM_TIER_REPORT"):
            os.environ.pop(k, None)
        shutil.rmtree(self.root, ignore_errors=True)

    def test_t21_social_candidates_per_identity_and_running_media_guard(self):
        """T21：逐身份逐目标枚举；运行中身份只迁 cache/log，media 仅退出后迁；凭据排除。"""
        m, t = self.social, self.tier
        cands = t.social_candidate_entries(m, running_map={"qq": True, "wechat-inst": False})
        by = {(e["rkey"], e["rel"]): e for e in cands}
        self.assertIn(("qq", "global/nt_data/Log"), by)
        self.assertIn(("qq", "nt_qq_test/nt_data/log"), by)
        self.assertNotIn(("qq", "Partitions/qq-browser-1/Cache"), by,
                         "浏览器内核缓存归内存盘 browser 卷，不进显存")
        self.assertNotIn(("qq", "nt_qq_test/nt_data/Pic"), by, "运行中 QQ 的聊天图片不得改链")
        self.assertIn(("wechat-inst", "wxid_a/cache/2026-12/Sns"), by, "朋友圈图片缓存应入选")
        self.assertIn(("wechat-inst", "wxid_a/msg/attach"), by, "退出身份聊天图片可入选")
        # 凭据/数据库永不纳管
        self.assertFalse(t._social_safe("wxid_a/cache/2026-12/token"))
        self.assertFalse(t._social_safe("nt_qq_test/nt_db/index.sqlite"))
        self.assertTrue(t._social_safe("wxid_a/cache/2026-12/Sns"))

    def test_t22_social_enforce_migrate_idempotent_and_demand_report(self):
        """T22：社交 cache/log/图片入显存；重复执行幂等；demand 上报驱动扩容。"""
        t = self.tier
        rep = t.social_enforce(dry_run=False, active=True)
        self.assertEqual(rep["errors"], [])
        self.assertGreater(rep["placed"], 0)
        vroot = t.social_vram_root()
        self.assertTrue(os.path.islink(self.qq_cache))
        self.assertEqual(os.readlink(self.qq_cache),
                         os.path.join(vroot, "qq", "global/nt_data/Log"))
        self.assertTrue(os.path.isfile(os.path.join(os.path.realpath(self.qq_cache), "blob.bin")))
        smap = json.load(open(t.social_map_path(), encoding="utf-8"))
        self.assertIn(self.wx_sns, smap)
        demand = json.load(open(t.social_demand_path(), encoding="utf-8"))
        self.assertGreater(demand["demand_mib"], 0.0)
        rep2 = t.social_enforce(dry_run=False, active=True)
        self.assertEqual(rep2["errors"], [])
        self.assertEqual(rep2["actions"], [], "重复执行必须幂等")

    def test_t27_pause_intake_skips_heavy_candidate_discovery(self):
        """T27：显存暂停迁入时跳过全盘候选发现（不再每 60s 扫容器目录），只保留已登记链自愈。"""
        t = self.tier
        with mock.patch.object(t, "_unified_pause_vram_intake", return_value=True), \
             mock.patch.object(t, "social_candidate_entries", side_effect=AssertionError("heavy scan")), \
             mock.patch.object(t, "_social_direct_entries", side_effect=AssertionError("heavy scan")), \
             mock.patch.object(t, "_general_direct_entries", side_effect=AssertionError("heavy scan")):
            rep = t.social_enforce(dry_run=False, active=True)
        self.assertEqual(rep["errors"], [])
        self.assertEqual(rep["placed"], 0)
        self.assertFalse(os.path.islink(self.qq_cache), "暂停迁入不得新放置")

    def test_t23_social_recognize_clean_and_heal_dangling(self):
        """T23：社交守护认显存链、清理显存缓存、悬空时回退物理 backing（0 悬空）。"""
        m, t = self.social, self.tier
        t.social_enforce(dry_run=False, active=True)
        r = [x for x in m.roots() if x["key"] == "qq"][0]
        rel = "global/nt_data/Log"
        src = os.path.join(r["data_root"], rel)
        self.assertTrue(m.is_linked(src, rel))
        self.assertEqual(os.path.realpath(m.ram_of(r, rel)), os.path.realpath(src))
        # 过期缓存文件可被 clean_root 删除（直接作用于显存目录）
        old = time.time() - 48 * 3600
        os.utime(os.path.join(os.path.realpath(src), "blob.bin"), (old, old))
        with mock.patch.object(m, "mounted", return_value=True):
            deleted, freed = m.clean_root(r, now=time.time())
        self.assertGreaterEqual(deleted, 1)
        self.assertFalse(os.path.exists(os.path.join(os.path.realpath(src), "blob.bin")))
        # 显存目标消失（服务重建）→ heal_dangling_links 回退物理 backing，0 悬空
        shutil.rmtree(t.social_vram_root(), ignore_errors=True)
        self.assertGreaterEqual(len(m.dangling_links(r)), 1)
        fixed = m.heal_dangling_links(r)
        self.assertGreaterEqual(fixed, 1)
        self.assertEqual(m.dangling_links(r), [])
        self.assertTrue(os.path.isdir(src))

    def test_t24_inactive_vram_keeps_physical_and_used_tracks_demand(self):
        """T24：显存不可用时保持物理/内存盘；demand=used+pending 随 used 同步。"""
        t = self.tier
        t.social_enforce(dry_run=False, active=False)
        self.assertFalse(os.path.islink(self.qq_cache))
        # 放大单个 cache 到 1MiB，保证总需求明显大于 used 增量
        with open(os.path.join(self.qq_cache, "big.bin"), "wb") as f:
            f.write(b"Y" * (1 << 20))
        t.social_enforce(dry_run=False, active=True)
        f1 = json.load(open(t.social_demand_path(), encoding="utf-8"))
        d1 = f1["demand_mib"] - f1["pending_mib"]
        st_path = t.status_path()
        with open(st_path, encoding="utf-8") as f:
            st = json.load(f)
        st["used_mib"] = 0.5
        with open(st_path, "w", encoding="utf-8") as f:
            json.dump(st, f)
        t.social_enforce(dry_run=False, active=True)
        f2 = json.load(open(t.social_demand_path(), encoding="utf-8"))
        d2 = f2["demand_mib"] - f2["pending_mib"]
        # demand_mib = used + pending；剥离 pending 后 used 增加 0.5 → 分量增加 0.5
        self.assertAlmostEqual(d2 - d1, 0.5, places=1)

    def test_t26_pending_large_chat_images_drive_quota_growth(self):
        """T26：已迁 used 高于旧总需求时，未迁 40MiB 聊天图仍须上报 demand 并驱动扩容。"""
        t = self.tier
        d = load("wb_vram_daemon_test", ".ram_vramfs_daemon.py")
        # 模拟真实环境：used=100.75MiB / quota=128MiB，未迁聊天图片 40MiB > 余量 27.25MiB
        st_path = t.status_path()
        with open(st_path, encoding="utf-8") as f:
            st = json.load(f) if os.path.exists(st_path) else {}
        st.update({"used_mib": 100.75, "quota_mib": 128.0,
                   "enabled": True, "mounted": True, "updated": time.time(),
                   "heartbeat": time.time()})
        with open(st_path, "w", encoding="utf-8") as f:
            json.dump(st, f)
        with open(os.path.join(self.wx_sns, "chat.jpg"), "wb") as f:
            f.write(b"Z" * (40 << 20))
        rep = t.social_enforce(dry_run=False, active=True)
        self.assertEqual(rep["errors"], [])
        demand_file = json.load(open(t.social_demand_path(), encoding="utf-8"))
        self.assertGreaterEqual(demand_file["demand_mib"], 140.0)
        self.assertGreater(demand_file["pending_mib"], 39.0)
        q, _ = d.plan_auto({"samples": [100.75] * 50}, 100.75, 128, 1024,
                           1000.0, sample=False,
                           demand_mib=demand_file["demand_mib"])
        self.assertGreaterEqual(q, 176, "demand 必须驱动配额突破 128MiB 死锁")

    def test_t25_vram_service_rebuild_recovers_from_backing_zero_dangling(self):
        """T25：显存服务重建清空后，逐条从 backing 恢复；无 backing 回退物理空目录，0 悬空。"""
        m, t = self.social, self.tier
        t.social_enforce(dry_run=False, active=True)
        shutil.rmtree(t.social_vram_root(), ignore_errors=True)
        r = [x for x in m.roots() if x["key"] == "qq"][0]
        self.assertGreaterEqual(len(m.dangling_links(r)), 1)
        rep = t.social_enforce(dry_run=False, active=True)
        self.assertEqual(rep["errors"], [])
        self.assertTrue(any(a[1] == "vram_recover" for a in rep["actions"]))
        self.assertEqual(m.dangling_links(r), [], "服务重建后必须 0 悬空")
        self.assertTrue(os.path.isfile(os.path.join(
            os.path.realpath(self.qq_cache), "blob.bin")))

    def test_t27_cross_borrow_dangling_link_heals_and_keeps_chat_usable(self):
        """T27：历史 _cross_borrow 悬空链自愈回退物理 backing，运行中 QQ 图片目录 0 悬空。"""
        m = self.social
        r = [x for x in m.roots() if x["key"] == "qq"][0]
        shutil.rmtree(self.qq_pic)
        os.symlink("/Volumes/RAMcache/_cross_borrow/dead/beef", self.qq_pic)
        self.assertIn(self.qq_pic, m.dangling_links(r))
        self.assertGreaterEqual(m.heal_dangling_links(r), 1)
        self.assertEqual(m.dangling_links(r), [])
        self.assertTrue(os.path.isdir(self.qq_pic))
        self.assertNotIn("_cross_borrow", os.readlink(self.qq_pic))

    def test_t28_registered_candidate_skips_dir_size_remeasure(self):
        """T28：已登记 smap 且目标存在 → 跳过 _dir_size 重测，信任登记体积；目标消失回退重测。"""
        t = self.tier
        # 第一轮：全量登记（_dir_size 测量 + 写入 size_mib）
        t.social_enforce(dry_run=False, active=True)
        smap_path = t.social_map_path()
        smap = json.load(open(smap_path, encoding="utf-8"))
        self.assertTrue(smap, "首轮必须登记 social_vram_map")
        any_key = next(iter(smap))
        self.assertIn("size_mib", smap[any_key], "登记必须带体积缓存字段")
        self.assertGreater(float(smap[any_key]["size_mib"]), 0.0)
        # 第二轮：mock _dir_size，验证已登记候选不再触发全量 walk
        calls = []
        real = t._dir_size
        def spy(path, limit=1 << 34):
            calls.append(path)
            return real(path, limit=limit)
        t._dir_size = spy
        try:
            t.social_enforce(dry_run=False, active=True)
        finally:
            t._dir_size = real
        self.assertEqual(calls, [], "已登记且目标存在的候选不得重测体积")
        # 第三轮：目标目录消失（显存易失）→ 回退重测
        shutil.rmtree(t.social_vram_root(), ignore_errors=True)
        calls.clear()
        t._dir_size = spy
        try:
            t.social_enforce(dry_run=False, active=True)
        finally:
            t._dir_size = real
        self.assertTrue(calls, "目标消失必须回退重测体积")

    def test_t29_partial_corruption_remeasures_empty_or_zero_target(self):
        """T29：部分损坏——数据全丢（目录空）→ 重测归零；目录非空但数据部分丢 → 信任旧体积；空目录新数据 → 重测捕获。"""
        t = self.tier
        # 第一轮：全量登记
        t.social_enforce(dry_run=False, active=True)
        smap_path = t.social_map_path()
        with open(smap_path, encoding="utf-8") as f:
            smap = json.load(f)
        self.assertTrue(smap, "首轮必须登记")
        any_key = next(iter(smap))
        rec = smap[any_key]
        self.assertGreater(float(rec["size_mib"]), 0.0, "测试候选须有数据")
        target = rec["target"]
        real = t._dir_size
        calls = []
        def spy(path, limit=1 << 34):
            calls.append(path)
            return real(path, limit=limit)
        # 场景 A：目录保留、数据全丢（目录空）→ 重测归零，pending 不虚报
        for fn in os.listdir(target):
            p = os.path.join(target, fn)
            if os.path.isfile(p):
                os.unlink(p)
            else:
                shutil.rmtree(p)
        demand_before = json.load(open(t.social_demand_path(), encoding="utf-8"))["pending_mib"]
        t._dir_size = spy
        try:
            t.social_enforce(dry_run=False, active=True)
        finally:
            t._dir_size = real
        self.assertTrue(calls, "数据全丢（目录空）必须回退重测")
        demand_after = json.load(open(t.social_demand_path(), encoding="utf-8"))["pending_mib"]
        self.assertLess(demand_after, demand_before, "数据全丢后 pending 必须下降")
        with open(smap_path, encoding="utf-8") as f:
            smap2 = json.load(f)
        self.assertAlmostEqual(float(smap2[any_key]["size_mib"]), 0.0, places=2,
                               msg="重测后登记体积必须归零")
        # 场景 B：空目录 + 新数据写入 → 重测捕获（不被 0 体积缓存漏计）
        with open(os.path.join(target, "new.bin"), "wb") as f:
            f.write(b"N" * (1 << 20))
        calls.clear()
        t._dir_size = spy
        try:
            t.social_enforce(dry_run=False, active=True)
        finally:
            t._dir_size = real
        self.assertTrue(calls, "空目录必须重测以捕获新数据")
        with open(smap_path, encoding="utf-8") as f:
            smap3 = json.load(f)
        self.assertGreater(float(smap3[any_key]["size_mib"]), 0.9,
                           "新数据必须被重测捕获并重新登记")
        # 场景 C：目录非空（数据在）但登记体积为旧值 → 信任旧体积，不补测
        with open(os.path.join(target, "keep.bin"), "wb") as f:
            f.write(b"K" * (1 << 20))
        calls.clear()
        t._dir_size = spy
        try:
            t.social_enforce(dry_run=False, active=True)
        finally:
            t._dir_size = real
        self.assertEqual(calls, [], "目录非空（数据在）信任旧体积，不得补测")


    def test_t30_wechat_direct_vram_cache_hot_only_ttl_and_guard(self):
        """T30：微信小程序/公众号下载包与 codecache 直放显存（仅活跃账号、无 backing、
        含 SQLite 证据拒绝、冷账号留盘、VRAM 丢失自愈、TTL 清理、幂等）。"""
        m, t = self.social, self.tier
        # 隔离宿主微信进程：测试 HOME 为临时目录，宿主真实进程不代表被测身份运行中
        orig_running = m.identity_running_map
        self.addCleanup(setattr, m, "identity_running_map", orig_running)
        m.identity_running_map = lambda roots: {}
        appdata = os.path.join(self.home, "Library/Containers/com.tencent.xinWeChat.inst",
                               "Data/Documents/app_data")
        hot = os.path.join(appdata, "radium/users/u_hot")
        bad = os.path.join(appdata, "radium/users/u_bad")
        cold = os.path.join(appdata, "radium/users/u_cold")

        def w(base, rel, data, age=0):
            p = os.path.join(base, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(data)
            if age:
                os.utime(p, (time.time() - age, time.time() - age))

        html = b"<!DOCTYPE html><html><body>" + b"x" * 2000 + b"</body></html>"
        w(hot, "xworker/mpxworker/local/tmpl/4/a.html", html)
        w(hot, "xworker/liteapp/local/packages/p/main/1/dist/liteapp.pem",
          b"-----BEGIN CERTIFICATE-----x")
        w(hot, "xworker/liteapp/local/packages/p/main/1/dist/index.js", b"function a(){}")
        w(hot, "xworker/wgliteapp/local/tmpl/a.html", html)
        w(hot, "applet/codecache/26333/blob-V0FX", b"V8" * 100)
        # 应留物理盘
        w(hot, "xworker/mpxworker/resources/a.png", b"\x89PNG\r\n\x1a\n" + b"0" * 100)
        w(hot, "applet/publicLib/1697/publicLib.wxapkg", b"W" * 2048)
        w(hot, "applet/data/8/applet.db", b"SQLite format 3\x00" + b"0" * 100)
        # 伪装成缓存的 SQLite：分类器必须拒绝整目录
        w(bad, "xworker/wgliteapp/local/fake.pdf", b"SQLite format 3\x00" + b"0" * 200)
        w(bad, "xworker/wgliteapp/local/a.html", html)
        # 冷账号（5 天未写）：留物理盘
        w(cold, "xworker/mpxworker/local/a.html", html, age=5 * 86400)

        # 运行中身份不改链
        run_now = m.identity_running_map(m.roots())
        self.assertNotIn("wechat-inst", [e["rel"] for e in t._social_direct_entries(
            m, {"wechat-inst": True}, time.time()) if e["rkey"] == "wechat-inst"])

        rep = t.social_enforce(dry_run=False, active=True)
        self.assertEqual(rep["errors"], [])
        vroot = t.social_vram_root()
        for rel in ("xworker/mpxworker/local", "xworker/liteapp/local",
                    "xworker/wgliteapp/local", "applet/codecache"):
            src = os.path.join(hot, rel)
            self.assertTrue(os.path.islink(src), "应迁入显存: " + rel)
            self.assertTrue(os.readlink(src).startswith(os.path.join(vroot, "wechat-inst", "_direct")),
                            os.readlink(src))
            self.assertTrue(os.path.isdir(src), "断链: " + rel)
        self.assertTrue(os.path.isfile(os.path.join(
            os.path.realpath(os.path.join(hot, "xworker/liteapp/local")), "packages/p/main/1/dist/liteapp.pem")))
        for rel in ("xworker/mpxworker/resources", "applet/publicLib", "applet/data"):
            self.assertFalse(os.path.islink(os.path.join(hot, rel)), "只读/数据库不得纳管: " + rel)
        self.assertFalse(os.path.islink(os.path.join(bad, "xworker/wgliteapp/local")),
                         "含 SQLite 证据必须拒绝")
        self.assertFalse(os.path.islink(os.path.join(cold, "xworker/mpxworker/local")),
                         "冷账号静态包留盘")
        self.assertFalse(os.path.exists(os.path.join(self.state, "内存盘社交数据", "wechat-inst",
                                                     "xworker")), "直放显存不得写 SSD backing")
        smap = json.load(open(t.social_map_path(), encoding="utf-8"))
        drec = [v for v in smap.values() if v.get("direct")]
        self.assertGreaterEqual(len(drec), 4)
        demand = json.load(open(t.social_demand_path(), encoding="utf-8"))
        self.assertGreater(demand["demand_mib"], 0.0)

        # 幂等：第二次不重复搬迁
        rep2 = t.social_enforce(dry_run=False, active=True)
        self.assertEqual(rep2["errors"], [])
        self.assertNotIn("disk->vram(direct)", [a[1] for a in rep2["actions"]])

        # TTL 清理：48h 前旧文件删除，新文件保留
        mtarget = os.path.realpath(os.path.join(hot, "xworker/mpxworker/local"))
        old_f = os.path.join(mtarget, "tmpl/4/a.html")
        os.utime(old_f, (time.time() - 72 * 3600, time.time() - 72 * 3600))
        cl = t.cleanup_direct_caches(smap, time.time(), min_interval=0)
        self.assertGreaterEqual(cl["deleted"], 1)
        self.assertFalse(os.path.exists(old_f))
        self.assertTrue(os.path.isdir(mtarget))

        # VRAM 服务重启/数据丢失：直放目录重建为空，不悬空
        src = os.path.join(hot, "xworker/wgliteapp/local")
        tgt = os.path.realpath(src)
        shutil.rmtree(tgt, ignore_errors=True)
        rep3 = t.social_enforce(dry_run=False, active=True)
        self.assertEqual(rep3["errors"], [])
        self.assertTrue(os.path.islink(src))
        self.assertTrue(os.path.isdir(src), "VRAM 丢失后必须重建可写目录")


    def test_t31_wechat_service_article_images_to_vram(self):
        """T31：服务号文章图片（HttpResource 纯图片）直放显存；本地化文本目录留盘。"""
        m, t = self.social, self.tier
        orig_running = m.identity_running_map
        self.addCleanup(setattr, m, "identity_running_map", orig_running)
        m.identity_running_map = lambda roots: {}
        doc = os.path.join(self.home, "Library/Containers/com.tencent.xinWeChat.inst",
                           "Data/Documents/xwechat_files")
        img = os.path.join(doc, "wxid_a1", "cache/2026-12/HttpResource")
        txt = os.path.join(doc, "wxid_a1", "cache/2026-11/HttpResource")
        os.makedirs(img, exist_ok=True)
        os.makedirs(txt, exist_ok=True)
        for i in range(10):
            with open(os.path.join(img, "%032x" % (i + 1)), "wb") as f:
                f.write(b"\xff\xd8\xff\xe0" + b"IMG" * 40)
        with open(os.path.join(txt, "zh.txt"), "wb") as f:
            f.write(b"localized text")

        rep = t.social_enforce(dry_run=False, active=True)
        self.assertEqual(rep["errors"], [])
        self.assertTrue(os.path.islink(img), "服务号图片应直放显存")
        self.assertTrue(os.path.isdir(img))
        self.assertIn("_direct", os.readlink(img))
        self.assertFalse(os.path.islink(txt), "本地化目录不得纳管")
        self.assertFalse(os.path.exists(os.path.join(self.state, "内存盘社交数据",
                                                     "wechat-inst", "cache")),
                         "不得落 SSD backing")
        smap = json.load(open(t.social_map_path(), encoding="utf-8"))
        self.assertTrue(any(v.get("direct") and "HttpResource" in v.get("rel", "")
                            for v in smap.values() if isinstance(v, dict)))


    def test_v34_02_copy_error_diagnostic_prefix(self):
        """V34-2：_copy_contents 权限异常 → errors 含「复制到显存失败」前缀+源/目标路径+<=200 字符摘要。"""
        t = self.tier
        short = tempfile.mkdtemp(prefix="v", dir="/tmp")
        self.addCleanup(shutil.rmtree, short, ignore_errors=True)
        src = os.path.join(short, "s", "Cache")
        vroot = os.path.join(short, "v")
        os.makedirs(src)
        with open(os.path.join(src, "blob.bin"), "wb") as f:
            f.write(b"X" * 1024)
        cand = {"path": src, "rkey": "qq", "rel": "Cache", "kind": "cache",
                "key": "qq_cache", "category": "缓存", "root": None}
        back = os.path.join(short, "b", "qq", "Cache")
        stub = mock.Mock(roots=lambda: [], identity_running_map=lambda roots: {},
                         is_linked=lambda src, rel: False,
                         ram_of=lambda root, rel: src,
                         backing_of=lambda root, rel: back)
        real_copy2 = t.shutil.copy2

        def deny(src_path, dst_path, *a, **kw):
            if str(dst_path).startswith(vroot):
                raise PermissionError(13, "Permission denied", src_path)
            return real_copy2(src_path, dst_path, *a, **kw)

        with mock.patch.object(t, "_tier_social_mod_cached", return_value=stub), \
             mock.patch.object(t, "social_candidate_entries", return_value=[cand]), \
             mock.patch.object(t, "social_vram_root", return_value=vroot), \
             mock.patch.object(t.shutil, "copy2", side_effect=deny):
            rep = t.social_enforce(dry_run=False, active=True)
        errs = [msg for _, msg in rep["errors"] if msg.startswith("复制到显存失败 ")]
        self.assertTrue(errs, rep["errors"])
        detail = errs[0].split("复制到显存失败 ", 1)[1]
        self.assertIn(src, detail)
        self.assertIn(os.path.join(vroot, "qq", "Cache.tier_tmp"), detail)
        self.assertIn("PermissionError", detail)
        self.assertLessEqual(len(detail), 200)

    # --- O39 第 3 轮：迁移失败返回值必须携带复制异常摘要（O1） ---
    def test_o39_01_migrate_real_to_copy_failure_carries_summary(self):
        """O39-1：_migrate_real_to 复制失败 → 返回 '复制失败' + 异常类型/errno + src/dst 尾部。"""
        m = self.tier
        src = os.path.join(self.root, "o39_src")
        os.makedirs(src)
        with open(os.path.join(src, "item.bin"), "wb") as f:
            f.write(b"x")
        detail = "OSError(28, 'No space left') | src=%s dst=%s" % (src[-80:], "tmp"[-80:])

        def fail_copy(a, b):
            m._COPY_LAST_ERROR = detail
            return False

        with mock.patch.object(m, "_copy_contents", side_effect=fail_copy):
            ok, why = m._migrate_real_to(src, "vram", "o39_key")
        self.assertFalse(ok)
        self.assertTrue(why.startswith("复制失败 "), why)
        self.assertIn("OSError(28", why)
        self.assertIn("No space left", why)

    def test_o39_02_migrate_real_to_target_failure_carries_summary(self):
        """O39-2：rename 失败且目标落位复制失败 → 返回摘要含第二次异常类型。"""
        m = self.tier
        src = os.path.join(self.root, "o39_src2")
        os.makedirs(src)
        with open(os.path.join(src, "item.bin"), "wb") as f:
            f.write(b"y")
        real_copy = m._copy_contents

        def fail_second(a, b):
            if "tier_tmp" in str(b):
                return real_copy(a, b)  # 首次复制到临时位成功
            m._COPY_LAST_ERROR = "PermissionError(13, 'denied') | src=%s dst=%s" % ("a" * 90, "b" * 90)
            return False

        with mock.patch.object(m, "_copy_contents", side_effect=fail_second), \
             mock.patch.object(m.os, "rename", side_effect=OSError(18, "cross-device")):
            ok, why = m._migrate_real_to(src, "vram", "o39_key2")
        self.assertFalse(ok)
        self.assertTrue(why.startswith("目标落位失败 "), why)
        self.assertIn("PermissionError", why)

    def test_o39_03_shift_tier_copy_failure_carries_summary(self):
        """O39-3：_shift_tier 复制失败 → 返回摘要含异常类型，不是裸 '复制失败'。"""
        m = self.tier
        key = "o39_shift"
        src = os.path.join(self.home, key)
        os.makedirs(src, exist_ok=True)
        with open(os.path.join(src, "item.bin"), "wb") as f:
            f.write(b"shift-bytes")
        target = m._target_for(key, "ram")
        os.makedirs(os.path.dirname(target), exist_ok=True)
        os.makedirs(target, exist_ok=True)
        with open(os.path.join(target, "old.bin"), "wb") as f:
            f.write(b"z")
        detail = "OSError(5, 'I/O error') | src=%s dst=%s" % ("s" * 90, "d" * 90)

        def fail_copy(a, b):
            m._COPY_LAST_ERROR = detail
            return False

        with mock.patch.object(m, "_copy_contents", side_effect=fail_copy):
            ok, why = m._shift_tier(src, key, "disk", "vram")
        self.assertFalse(ok)
        self.assertTrue(why.startswith("复制失败 "), why)
        self.assertIn("OSError(5", why)
        self.assertNotEqual(why, "复制失败")

    def test_o39_04_success_returns_ok_without_stale_summary(self):
        """O39-4：复制成功 → 返回 ok，不残留上次失败摘要。"""
        m = self.tier
        src = os.path.join(self.root, "o39_src4")
        os.makedirs(src)
        with open(os.path.join(src, "item.bin"), "wb") as f:
            f.write(b"ok")
        m._COPY_LAST_ERROR = "STALE"
        ok, why = m._migrate_real_to(src, "ram", "o39_key4")
        self.assertTrue(ok, why)
        self.assertEqual(why, "ok")
        self.assertEqual(m._last_copy_error(), "")

    def test_v37_02_real_long_container_paths_error_prefix_first(self):
        """V37-2：真实长容器路径（两侧 150+ 字符）社交迁移失败 → errors 前缀 + 异常类型/errno 置顶、<=400。"""
        t = self.tier
        src = self.wx_pic
        vroot = t.social_vram_root()
        self.assertGreater(len(src), 150)
        real_copy2 = t.shutil.copy2

        def deny(src_path, dst_path, *a, **kw):
            if str(dst_path).startswith(vroot):
                raise OSError(28, "No space left on device")
            return real_copy2(src_path, dst_path, *a, **kw)

        with mock.patch.object(t.shutil, "copy2", side_effect=deny):
            rep = t.social_enforce(dry_run=False, active=True)
        errs = [msg for _, msg in rep["errors"] if msg.startswith("复制到显存失败 ")]
        self.assertTrue(errs, rep["errors"])
        detail = errs[0].split("复制到显存失败 ", 1)[1]
        self.assertTrue(detail.startswith("OSError(28,"), detail)
        self.assertIn("..." + src[-80:], detail)
        self.assertLessEqual(len(detail), 400)



    def _mk_direct_hot(self, t, m):
        """隔离宿主微信运行态并准备可直放显存的热目录，返回 (src, target)。"""
        orig_running = m.identity_running_map
        self.addCleanup(setattr, m, "identity_running_map", orig_running)
        m.identity_running_map = lambda roots: {}
        orig_lsof = t._lsof_open_paths
        self.addCleanup(setattr, t, "_lsof_open_paths", orig_lsof)
        t._lsof_open_paths = lambda: set()
        orig_idle = t.DIRECT_EVICT_IDLE_SEC
        self.addCleanup(setattr, t, "DIRECT_EVICT_IDLE_SEC", orig_idle)
        appdata = os.path.join(self.home, "Library/Containers/com.tencent.xinWeChat.inst",
                               "Data/Documents/app_data")
        hot = os.path.join(appdata, "radium/users/u_hot")
        src = os.path.join(hot, "xworker/mpxworker/local")
        f = os.path.join(src, "tmpl/4/a.html")
        os.makedirs(os.path.dirname(f), exist_ok=True)
        with open(f, "wb") as fh:
            fh.write(b"<!DOCTYPE html><html><body>" + b"x" * 2000 + b"</body></html>")
        return src, f

    def test_t32_cold_direct_cache_evicts_zero_write_and_tombstone(self):
        """T32：直放显存缓存冷却 6h 无写入 → 零写盘回滚物理目录（bak rename）、释放显存、
        记墓碑不再重复直放；有新写入后重新具备直放资格。"""
        m, t = self.social, self.tier
        src, f = self._mk_direct_hot(t, m)
        html = open(f, "rb").read()
        now = time.time()
        rep = t.social_enforce(now=now, dry_run=False, active=True)
        self.assertEqual(rep["errors"], [])
        self.assertTrue(os.path.islink(src), rep["actions"])
        tgt = os.path.realpath(src)
        bak = src + ".wb_direct_bak"
        self.assertTrue(os.path.isdir(bak))
        smap = json.load(open(t.social_map_path(), encoding="utf-8"))
        self.assertIn(src, smap)
        # 1) 刚写入的热目录不得迁出
        t.DIRECT_EVICT_IDLE_SEC = 3600.0
        t._LAST_DIRECT_SWEEP[0] = 0.0
        t.social_enforce(now=now + 1, dry_run=False, active=True)
        self.assertTrue(os.path.islink(src), "热目录不得迁出")
        self.assertTrue(os.path.isdir(bak))
        # 2) 冷目录（2h 无写入）→ 迁回物理目录
        for dp, dns, fns in os.walk(tgt):
            for fn in fns:
                fp = os.path.join(dp, fn)
                os.utime(fp, (now - 7200, now - 7200))
        t._LAST_DIRECT_SWEEP[0] = 0.0
        rep2 = t.social_enforce(now=now, dry_run=False, active=True)
        self.assertEqual(rep2["errors"], [])
        self.assertIn("vram->disk(cold)", [a[1] for a in rep2["actions"]], rep2["actions"])
        self.assertFalse(os.path.islink(src), "冷目录应迁回物理目录")
        self.assertTrue(os.path.isdir(src))
        self.assertEqual(open(f, "rb").read(), html, "原始备份原样恢复，内容不变")
        self.assertFalse(os.path.exists(bak), "备份位已 rename 回原路径，零写盘")
        self.assertFalse(os.path.exists(tgt), "显存副本应删除以释放显存")
        smap2 = json.load(open(t.social_map_path(), encoding="utf-8"))
        self.assertNotIn(src, smap2)
        ev = json.load(open(t._direct_evicted_path(), encoding="utf-8"))
        self.assertIn(src, ev)
        # 3) 墓碑生效：仍处 72h 活跃窗口内也不再复制上显存
        t._LAST_DIRECT_SWEEP[0] = 0.0
        rep3 = t.social_enforce(now=now, dry_run=False, active=True)
        self.assertFalse(os.path.islink(src), "无新写入不得重复直放")
        self.assertNotIn("disk->vram(direct)", [a[1] for a in rep3["actions"]])
        self.assertTrue(any("冷目录已迁回" in str(sk.get("reason", "")) for sk in rep3["skipped"]))
        # 4) 新写入发生 → 重新具备直放资格
        with open(os.path.join(src, "tmpl/4/b.html"), "wb") as fh:
            fh.write(b"<!DOCTYPE html><html><body>" + b"y" * 2000 + b"</body></html>")
        t._LAST_DIRECT_SWEEP[0] = 0.0
        rep4 = t.social_enforce(now=now + 2, dry_run=False, active=True)
        self.assertTrue(os.path.islink(src), "新写入后应重新直放显存")
        self.assertIn("disk->vram(direct)", [a[1] for a in rep4["actions"]])

    def test_t33_cold_direct_open_refs_blocks_evict(self):
        """T33：冷目录仍有进程打开句柄时不得迁出（避免应用读写中断）。"""
        m, t = self.social, self.tier
        src, f = self._mk_direct_hot(t, m)
        now = time.time()
        t.social_enforce(now=now, dry_run=False, active=True)
        self.assertTrue(os.path.islink(src))
        tgt = os.path.realpath(src)
        for dp, dns, fns in os.walk(tgt):
            for fn in fns:
                fp = os.path.join(dp, fn)
                os.utime(fp, (now - 7200, now - 7200))
        t.DIRECT_EVICT_IDLE_SEC = 3600.0
        t._lsof_open_paths = lambda: {os.path.join(tgt, "tmpl/4/a.html")}
        t._LAST_DIRECT_SWEEP[0] = 0.0
        rep = t.social_enforce(now=now, dry_run=False, active=True)
        self.assertTrue(os.path.islink(src), "有打开句柄不得迁出")
        self.assertNotIn("vram->disk(cold)", [a[1] for a in rep["actions"]])
        # 句柄释放后（下一次扫描冷却外）可正常迁出
        t._lsof_open_paths = lambda: set()
        t._LAST_DIRECT_SWEEP[0] = 0.0
        rep2 = t.social_enforce(now=now, dry_run=False, active=True)
        self.assertFalse(os.path.islink(src))
        self.assertIn("vram->disk(cold)", [a[1] for a in rep2["actions"]])

    def test_t34_cold_direct_evict_dry_run_throttle_and_missing_backup(self):
        """T34：冷迁出 dry-run 仅计划不动作；扫描节流期内不重复扫；缺原始备份时跳过不丢数据。"""
        m, t = self.social, self.tier
        src, f = self._mk_direct_hot(t, m)
        now = time.time()
        t.social_enforce(now=now, dry_run=False, active=True)
        self.assertTrue(os.path.islink(src))
        tgt = os.path.realpath(src)
        for dp, dns, fns in os.walk(tgt):
            for fn in fns:
                fp = os.path.join(dp, fn)
                os.utime(fp, (now - 7200, now - 7200))
        t.DIRECT_EVICT_IDLE_SEC = 3600.0
        smap = json.load(open(t.social_map_path(), encoding="utf-8"))
        acts, errs = [], []
        t._LAST_DIRECT_SWEEP[0] = 0.0
        freed = t._evict_cold_direct(smap, now, lambda: set(), True, acts, errs)
        self.assertEqual(freed, 0.0)
        self.assertTrue(any(a[1] == "vram->disk(cold)" and a[2].startswith("plan") for a in acts), acts)
        self.assertTrue(os.path.islink(src), "dry-run 不得改动")
        self.assertIn(src, smap)
        # 节流期（< DIRECT_EVICT_SWEEP_SEC）内不再扫描
        acts2, errs2 = [], []
        freed2 = t._evict_cold_direct(smap, now + 10, lambda: set(), True, acts2, errs2)
        self.assertEqual(freed2, 0.0)
        self.assertEqual(acts2, [])
        # 缺原始备份（bak 不存在）→ 不迁出（避免丢失数据）
        bak = src + ".wb_direct_bak"
        shutil.rmtree(bak, ignore_errors=True)
        acts3, errs3 = [], []
        t._LAST_DIRECT_SWEEP[0] = 0.0
        freed3 = t._evict_cold_direct(smap, now, lambda: set(), True, acts3, errs3)
        self.assertEqual(freed3, 0.0)
        self.assertEqual(acts3, [])
        self.assertTrue(os.path.islink(src))

    def test_t35_direct_smap_reconcile_restores_backup_and_drops_stale(self):
        """T35：直放登记表与实际目录分歧校正——源缺失/空壳时零写盘恢复原始备份；
        源已在用时清理过期备份位；落墓碑避免无新写入重复直放。"""
        t = self.tier
        now = time.time()
        base = os.path.join(self.state, "reconcile")
        os.makedirs(base)

        def mk(name, files=None, age=0.0):
            p = os.path.join(base, name)
            os.makedirs(p, exist_ok=True)
            for fn, data in (files or {}).items():
                fp = os.path.join(p, fn)
                os.makedirs(os.path.dirname(fp), exist_ok=True)
                with open(fp, "wb") as f:
                    f.write(data)
                if age:
                    os.utime(fp, (now - age, now - age))
            return p

        # a) 源被删除，原始备份仍在 → 备份 rename 回源
        a = os.path.join(base, "a_src")
        a_bak = mk("a_src.wb_direct_bak", {"x/1.bin": b"A" * 100, "x/2.bin": b"B" * 50}, age=3600)
        # b) 源被重建为空壳，原始备份仍在 → 删空壳 + rename 恢复
        b = mk("b_src")
        os.makedirs(os.path.join(b, "old/sub"), exist_ok=True)
        b_bak = mk("b_src.wb_direct_bak", {"1.bin": b"C" * 200}, age=7200)
        # c) 源已被应用重写（非空），旧备份是过期回滚副本 → 清备份、留源
        c = mk("c_src", {"new.bin": b"D" * 30}, age=60)
        c_bak = mk("c_src.wb_direct_bak", {"old.bin": b"E" * 40}, age=90000)
        # d) 真目录 + 无备份 → 仅移除陈旧登记
        d = mk("d_src", {"k.bin": b"F" * 10}, age=60)
        smap = {}
        for p, bak in ((a, a_bak), (b, b_bak), (c, c_bak), (d, "")):
            smap[p] = {"target": os.path.join(base, "vram_missing", os.path.basename(p)),
                       "rkey": "wechat-t", "rel": "direct/x/" + os.path.basename(p),
                       "kind": "vramcache", "size_mib": 1.0, "direct": True,
                       "hot": False, "importance": 0, "bak": bak}
        # dry-run：只计划不改动
        acts0, errs0 = [], []
        n0 = t._reconcile_direct_smap(dict(smap), now, acts0, errs0, dry_run=True)
        self.assertEqual(n0, 0)
        self.assertEqual(len(acts0), 4, acts0)
        self.assertFalse(os.path.lexists(a))
        self.assertTrue(os.path.isdir(a_bak))
        acts, errs = [], []
        n = t._reconcile_direct_smap(smap, now, acts, errs, dry_run=False)
        self.assertEqual(errs, [])
        self.assertEqual(n, 4, acts)
        # a 恢复
        self.assertTrue(os.path.isfile(os.path.join(a, "x/1.bin")))
        self.assertEqual(open(os.path.join(a, "x/2.bin"), "rb").read(), b"B" * 50)
        self.assertFalse(os.path.exists(a_bak))
        # b 空壳被替换为备份内容
        self.assertFalse(os.path.exists(os.path.join(b, "old")))
        self.assertEqual(open(os.path.join(b, "1.bin"), "rb").read(), b"C" * 200)
        self.assertFalse(os.path.exists(b_bak))
        # c 源保留、备份清掉
        self.assertTrue(os.path.isfile(os.path.join(c, "new.bin")))
        self.assertFalse(os.path.exists(c_bak))
        # d 源保留
        self.assertTrue(os.path.isfile(os.path.join(d, "k.bin")))
        self.assertEqual(smap, {})
        self.assertTrue(any(x[1] == "direct_restore_bak" for x in acts))
        self.assertTrue(any(x[1] == "direct_drop_stale_bak" for x in acts))
        # 墓碑生效：恢复后目录在无新写入时不再入选直放；有新写入后可再次入选
        ev = json.load(open(t._direct_evicted_path(), encoding="utf-8"))
        for p in (a, b, c, d):
            self.assertIn(p, ev)
        self.assertTrue(t._direct_recently_evicted(ev, a, None))
        self.assertTrue(t._direct_recently_evicted(ev, c, None))
        with open(os.path.join(c, "newer.bin"), "wb") as f:
            f.write(b"Z" * 10)
        self.assertFalse(t._direct_recently_evicted(ev, c, None))

    def test_t36_reconcile_restores_backup_when_vram_target_empty(self):
        """T36：源链指向已被清空的显存目标、原始备份非空 → 零写盘恢复备份到源目录；
        换链失败时重建软链保证源可用；dry-run 只计划不改动。"""
        t = self.tier
        now = time.time()
        base = os.path.join(self.state, "rec2")
        os.makedirs(base)
        vroot = t.social_vram_root()
        os.makedirs(vroot, exist_ok=True)
        src = os.path.join(base, "crx_cache")
        bak = src + ".wb_direct_bak"
        os.makedirs(bak)
        with open(os.path.join(bak, "blob.bin"), "wb") as f:
            f.write(b"B" * 128)
        tgt = os.path.join(vroot, "_importance", "empty_target")
        os.makedirs(tgt, exist_ok=True)
        os.symlink(tgt, src)
        smap = {src: {"target": tgt, "rkey": "codex", "rel": "component_crx_cache",
                      "kind": "vramcache", "size_mib": 0.0, "direct": True,
                      "hot": False, "importance": 0, "bak": bak}}
        acts0, errs0 = [], []
        t._reconcile_direct_smap(dict(smap), now, acts0, errs0, dry_run=True)
        self.assertTrue(any(a[1] == "direct_restore_bak" for a in acts0), acts0)
        self.assertTrue(os.path.islink(src), "dry-run 不得改动")
        acts, errs = [], []
        n = t._reconcile_direct_smap(smap, now, acts, errs, dry_run=False)
        self.assertEqual(errs, [])
        self.assertEqual(n, 1)
        self.assertFalse(os.path.islink(src), "应恢复为真实目录")
        self.assertTrue(os.path.isfile(os.path.join(src, "blob.bin")))
        self.assertFalse(os.path.exists(bak), "备份已 rename 回源")
        self.assertFalse(os.path.exists(tgt), "空的显存目标副本应清理")
        self.assertEqual(smap, {})
        ev = json.load(open(t._direct_evicted_path(), encoding="utf-8"))
        self.assertIn(src, ev)
        # 目标非空（有效直放）不动
        src2 = os.path.join(base, "valid_cache")
        bak2 = src2 + ".wb_direct_bak"
        tgt2 = os.path.join(vroot, "_importance", "nonempty_target")
        os.makedirs(bak2); os.makedirs(tgt2)
        with open(os.path.join(bak2, "a"), "wb") as f: f.write(b"1")
        with open(os.path.join(tgt2, "a"), "wb") as f: f.write(b"1")
        os.symlink(tgt2, src2)
        smap2 = {src2: smap and {"target": tgt2, "rkey": "x", "rel": "valid", "kind": "vramcache",
                                 "size_mib": 0.0, "direct": True, "bak": bak2}}
        acts2 = []
        t._reconcile_direct_smap(smap2, now, acts2, [], dry_run=False)
        self.assertTrue(os.path.islink(src2))
        self.assertIn(src2, smap2)
        self.assertEqual(acts2, [])


class VramPriorityAndBudgetTests(unittest.TestCase):
    """P1–P3：社交优先、冷构建显存占比上限、预算逐项扣减与多轮临时位清理。"""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="wb_vt_prio_")
        self.home = os.path.join(self.root, "home")
        self.vram = os.path.join(self.root, "vram")
        self.ram = os.path.join(self.root, "ram")
        self.state = os.path.join(self.root, "state")
        for d in (self.home, self.vram, self.ram, self.state):
            os.makedirs(d, exist_ok=True)
        os.environ["WB_SOCIAL_HOME"] = self.home
        os.environ["WB_SOCIAL_BACKING"] = os.path.join(self.state, "内存盘社交数据")
        os.environ["WB_RAM_HOME"] = self.state
        os.environ["WB_VRAM_MNT"] = self.vram
        os.environ["WB_RAM_MNT"] = self.ram
        os.environ.pop("WB_VRAM_TIER_ONLY_CUSTOM", None)
        os.environ["WB_VRAM_TIER_SOCIAL"] = "1"
        os.environ["WB_VRAM_TIER_TEST_MOUNT"] = "1"
        os.environ["WB_VRAM_TIER_STATUS"] = os.path.join(self.state, "vramfs_status.json")
        os.environ["WB_VRAM_TIER_STATE"] = os.path.join(self.state, "vram_tier.json")
        os.environ["WB_VRAM_TIER_REPORT"] = os.path.join(self.state, "vram_tier_report.json")
        os.environ["WB_VRAM_TIER_AUTO_DISCOVER"] = "0"
        self.status_path = os.environ["WB_VRAM_TIER_STATUS"]
        self._write_status(128.0, 0.0)

    def tearDown(self):
        for k in ("WB_VRAM_TIER_TEST_MOUNT", "WB_VRAM_TIER_STATUS", "WB_VRAM_TIER_STATE",
                  "WB_VRAM_TIER_REPORT", "WB_VRAM_TIER_AUTO_DISCOVER", "WB_VRAM_TIER_SOCIAL",
                  "WB_RAM_HOME", "WB_VRAM_MNT", "WB_RAM_MNT", "WB_SOCIAL_HOME",
                  "WB_SOCIAL_BACKING", "WB_VRAM_TIER_ONLY_CUSTOM"):
            os.environ.pop(k, None)
        shutil.rmtree(self.root, ignore_errors=True)

    def _write_status(self, quota, used):
        with open(self.status_path, "w", encoding="utf-8") as f:
            json.dump({"daemon": True, "enabled": True, "mounted": True,
                       "quota_mib": quota, "used_mib": used,
                       "hard_limit_mib": quota,
                       "updated": time.time(), "heartbeat": time.time()}, f)

    def _mkbuild(self, name, mib=8):
        p = os.path.join(self.root, "build_src", name)
        os.makedirs(p, exist_ok=True)
        fp = os.path.join(p, "chunk.bin")
        with open(fp, "wb") as f:
            f.write(b"x" * (mib * 1024 * 1024))
        old_t = time.time() - 3600
        os.utime(fp, (old_t, old_t))
        os.utime(p, (old_t, old_t))
        return p

    def test_p1_a_social_priority_over_cold_build(self):
        """P1-a：社交先占显存；其落位后冷构建仅能用剩余预算，不得挤掉社交。"""
        t = self._tier()
        bp = self._mkbuild("unit", mib=10)
        order = []
        real_social = t.social_enforce

        def social_first(*a, **kw):
            order.append("social")
            self._write_status(128.0, 118.0)  # 社交落位后几乎占满
            return {"candidates": 0, "placed": 1, "demand_mib": 0.0,
                    "actions": [], "errors": [], "skipped": []}

        ent = {"key": "auto_build_unit", "category": "自动发现·冷构建单元",
               "path": bp, "auto": True, "size_mib": 10.0}
        with mock.patch.object(t, "social_enforce", side_effect=social_first), \
             mock.patch.object(t, "candidate_entries", return_value=[ent]), \
             mock.patch.object(t, "_migrate_real_to",
                               side_effect=lambda *a, **kw: (order.append("migrate"), (True, ""))[1]):
            rep = t.enforce(now=time.time())
        self.assertEqual(order, ["social"], "构建目录不再整目录搬运（文件级差异化由 hotfiles 承接）")
        self.assertEqual(rep["vram_active"], True)
        st = json.load(open(t.state_path(), encoding="utf-8"))
        self.assertEqual(st["entries"].get("auto_build_unit", {}).get("tier"), "disk")
        self.assertEqual(st["entries"].get("auto_build_unit", {}).get("status"), "file_level")

    def test_p2_a_build_vram_cap_ratio_blocks_new_unit(self):
        """P2-a：构建已占 ≥70% 显存上限时，新构建单元不进显存（为社交留余量）。"""
        t = self._tier()
        bp = self._mkbuild("unit2", mib=10)
        stp = t.state_path()
        with open(stp, "w", encoding="utf-8") as f:
            json.dump({"entries": {"existing_build": {
                "path": bp, "category": "自动发现·冷构建单元", "tier": "vram",
                "bytes": 80 * 1048576, "auto": True}}}, f)
        ent = {"key": "auto_build_new", "category": "自动发现·冷构建单元",
               "path": bp, "auto": True, "size_mib": 10.0}
        with mock.patch.object(t, "social_enforce", return_value={"candidates": 0, "placed": 0,
                                "demand_mib": 0.0, "actions": [], "errors": [], "skipped": []}), \
             mock.patch.object(t, "candidate_entries", return_value=[ent]), \
             mock.patch.object(t, "_migrate_real_to", return_value=(True, "")) as mig:
            t.enforce(now=time.time())
        tiers = [c.args[1] for c in mig.call_args_list if len(c.args) > 1]
        self.assertNotIn("vram", tiers, tiers)

    def test_p2_b_build_file_level_no_whole_dir_copy(self):
        """P2-b：构建缓存不做整目录搬运；固定文件留物理盘，热点文件由文件级差异化进显存。"""
        t = self._tier()
        bp = self._mkbuild("unit3", mib=10)
        ent = {"key": "auto_build_ok", "category": "自动发现·冷构建单元",
               "path": bp, "auto": True, "size_mib": 10.0}
        with mock.patch.object(t, "social_enforce", return_value={"candidates": 0, "placed": 0,
                                "demand_mib": 0.0, "actions": [], "errors": [], "skipped": []}), \
             mock.patch.object(t, "candidate_entries", return_value=[ent]), \
             mock.patch.object(t, "_migrate_real_to", return_value=(True, "")) as mig:
            t.enforce(now=time.time())
        self.assertEqual(mig.call_args_list, [], "构建目录不整目录复制")
        self.assertFalse(os.path.islink(bp))
        st = json.load(open(t.state_path(), encoding="utf-8"))
        self.assertEqual(st["entries"]["auto_build_ok"]["tier"], "disk")
        self.assertEqual(st["entries"]["auto_build_ok"]["status"], "file_level")

    def test_p3_a_social_budget_decremented_between_candidates(self):
        """P3-a：两个各 70MiB 候选、余量 120MiB → 仅第一个入显存，第二个跳过不 ENOSPC。"""
        t = self._tier()
        src1 = self._mkbuild("soc1", mib=1)
        src2 = self._mkbuild("soc2", mib=1)
        c1 = {"key": "s1", "path": src1, "rkey": "qq", "rel": "a", "kind": "cache",
              "category": "缓存", "direct": True, "hot_safe": True, "importance": 0}
        c2 = {"key": "s2", "path": src2, "rkey": "qq", "rel": "b", "kind": "cache",
              "category": "缓存", "direct": True, "hot_safe": True, "importance": 0}
        called = []
        def fake_copy(target, src, reuse=False):
            called.append(src)
            return True
        with mock.patch.object(t, "social_candidate_entries", return_value=[c1, c2]), \
             mock.patch.object(t, "_social_direct_entries", return_value=[]), \
             mock.patch.object(t, "_general_direct_entries", return_value=[]), \
             mock.patch.object(t, "_dir_size", return_value=70 * 1048576), \
             mock.patch.object(t, "_social_copy_to", side_effect=fake_copy):
            rep = t.social_enforce(dry_run=False, active=True)
        self.assertEqual(len(called), 1)
        self.assertEqual(rep["placed"], 1)
        self.assertTrue(any("显存余量" in str(s.get("reason")) for s in rep["skipped"]))

    def test_p3_b_multi_round_remove_tree_clears_large_tmp(self):
        """P3-b：>40 文件临时位经多轮清理后无残留。"""
        t = self._tier()
        tmp = os.path.join(self.root, "big_tmp")
        os.makedirs(os.path.join(tmp, "sub"), exist_ok=True)
        for i in range(100):
            with open(os.path.join(tmp, "sub", "f%d.bin" % i), "wb") as f:
                f.write(b"x")
        t._remove_tree(tmp, rounds=12)
        self.assertFalse(os.path.lexists(tmp))

    def _vram_build_entry(self, t, key, mib, last_used):
        """构造一个已在显存的冷构建软链条目，供 P4 回退守卫验证。"""
        phys = os.path.join(self.root, "phys_build", key)
        os.makedirs(os.path.dirname(phys), exist_ok=True)
        target = t._target_for(key, "vram")
        os.makedirs(target, exist_ok=True)
        fp = os.path.join(target, "chunk.bin")
        with open(fp, "wb") as f:
            f.write(b"build-data" * 1024)
        old_t = time.time() - 3600
        os.utime(fp, (old_t, old_t))
        os.utime(target, (old_t, old_t))
        os.symlink(target, phys)
        return phys, {"path": phys, "category": "自动发现·冷构建单元", "tier": "vram",
                      "bytes": mib * 1048576, "auto": True, "last_used": last_used}

    def test_p4_a_legacy_vram_build_restored_to_disk_with_data(self):
        """P4-a：旧版整目录进显存的构建项迁回物理盘且数据保留，不阻塞程序。"""
        t = self._tier()
        phys, ent = self._vram_build_entry(t, "build_old", 40, time.time() - 7200)
        with open(t.state_path(), "w", encoding="utf-8") as f:
            json.dump({"entries": {"build_old": ent}}, f)
        with mock.patch.object(t, "social_enforce", return_value={"candidates": 0, "placed": 0,
                                "demand_mib": 0.0, "actions": [], "errors": [], "skipped": []}), \
             mock.patch.object(t, "candidate_entries", return_value=[]), \
             mock.patch.object(t, "_path_open_busy", return_value=False):
            rep = t.enforce(now=time.time())
        self.assertIn(("build_old", "legacy->disk", "restore"), rep["actions"])
        st = json.load(open(t.state_path(), encoding="utf-8"))
        self.assertEqual(st["entries"]["build_old"]["tier"], "disk")
        self.assertEqual(st["entries"]["build_old"]["status"], "file_level_demoted")
        self.assertFalse(os.path.islink(phys))
        self.assertTrue(os.path.isfile(os.path.join(phys, "chunk.bin")))
        self.assertEqual(open(os.path.join(phys, "chunk.bin"), "rb").read(), b"build-data" * 1024)

    def test_p4_b_legacy_vram_build_also_returns_to_disk(self):
        """P4-b：固定构建产物即使显存有余量也回物理盘（不长期占用显存），热文件另由文件级差异承接。"""
        t = self._tier()
        phys, ent = self._vram_build_entry(t, "build_small", 40, time.time() - 7200)
        with open(t.state_path(), "w", encoding="utf-8") as f:
            json.dump({"entries": {"build_small": ent}}, f)
        with mock.patch.object(t, "social_enforce", return_value={"candidates": 0, "placed": 0,
                                "demand_mib": 0.0, "actions": [], "errors": [], "skipped": []}), \
             mock.patch.object(t, "candidate_entries", return_value=[]), \
             mock.patch.object(t, "_path_open_busy", return_value=False):
            rep = t.enforce(now=time.time())
        self.assertIn(("build_small", "legacy->disk", "restore"), rep["actions"])
        self.assertFalse(os.path.islink(phys))
        st = json.load(open(t.state_path(), encoding="utf-8"))
        self.assertEqual(st["entries"]["build_small"]["tier"], "disk")
        self.assertEqual(st["entries"]["build_small"]["status"], "file_level_demoted")

    def test_p5_a_restore_to_physical_clears_large_old_vram_target(self):
        """P5-a：恢复物理目录后旧显存目标（>40 文件）彻底清空，无空间泄漏。"""
        t = self._tier()
        phys, _ = self._vram_build_entry(t, "build_many", 0.02, time.time() - 7200)
        target = os.path.realpath(phys)
        for i in range(120):
            with open(os.path.join(target, "f%d.bin" % i), "wb") as f:
                f.write(b"x")
        self.assertGreaterEqual(len(os.listdir(target)), 120)
        self.assertTrue(t._restore_to_physical(phys, "build_many", "vram"))
        self.assertFalse(os.path.islink(phys))
        self.assertFalse(os.path.lexists(target), "旧显存目标必须彻底清空")
        self.assertGreaterEqual(len(os.listdir(phys)), 120)

    def test_p5_b_shift_tier_clears_large_old_layer_target(self):
        """P5-b：换层后旧层目标（>40 文件）彻底清空，无空间泄漏。"""
        t = self._tier()
        phys, _ = self._vram_build_entry(t, "shift_many", 0.02, time.time() - 7200)
        old_target = os.path.realpath(phys)
        for i in range(120):
            with open(os.path.join(old_target, "f%d.bin" % i), "wb") as f:
                f.write(b"y")
        ok, why = t._shift_tier(phys, "shift_many", "vram", "ram")
        self.assertTrue(ok, why)
        self.assertFalse(os.path.lexists(old_target), "旧显存目标必须彻底清空")
        self.assertGreaterEqual(len(os.listdir(os.path.realpath(phys))), 120)

    def test_p6_a_fresh_backup_clears_large_old_bak(self):
        """P6-a：>40 文件的旧备份经多轮清理后可复用原位，不触发 Directory not empty。"""
        t = self._tier()
        bak = os.path.join(self.root, "old.wb_direct_bak")
        os.makedirs(os.path.join(bak, "sub"), exist_ok=True)
        for i in range(120):
            with open(os.path.join(bak, "sub", "f%d.bin" % i), "wb") as f:
                f.write(b"x")
        self.assertEqual(t._fresh_backup(bak), bak)
        self.assertFalse(os.path.lexists(bak))

    def test_p6_b_fresh_backup_falls_back_to_numbered_slot(self):
        """P6-b：旧备份清不完时改用编号位，改链不中断且旧数据不丢。"""
        t = self._tier()
        bak = os.path.join(self.root, "stuck.wb_direct_bak")
        os.makedirs(bak, exist_ok=True)
        with open(os.path.join(bak, "keep.bin"), "wb") as f:
            f.write(b"keep-me")
        with mock.patch.object(t, "_remove_tree", return_value=None):
            slot = t._fresh_backup(bak)
        self.assertEqual(slot, bak + ".1")
        self.assertFalse(os.path.lexists(slot))
        self.assertEqual(open(os.path.join(bak, "keep.bin"), "rb").read(), b"keep-me")

    @staticmethod
    def _tier():
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".ram_vram_tier.py")
        spec = importlib.util.spec_from_file_location("wb_vram_tier_prio", p)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m




class RamVolumeAndDiagnosticsTests(unittest.TestCase):
    """Q1–Q3：内存卷全量纳管、备份目录排除、开机累计口径分离。"""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="wb_vt_vols_")
        self.vols = [os.path.join(self.root, "v%d" % i) for i in range(3)]
        for v in self.vols:
            os.makedirs(os.path.join(v, "_vramfb"), exist_ok=True)
        self.state = os.path.join(self.root, "state")
        os.makedirs(self.state, exist_ok=True)
        self.vram = os.path.join(self.root, "vram")
        os.makedirs(self.vram, exist_ok=True)
        os.environ["WB_RAM_HOME"] = self.state
        os.environ["WB_VRAM_MNT"] = self.vram
        os.environ["WB_RAM_MNT"] = self.vols[0]
        os.environ["WB_VRAM_TIER_RAM_VOLUMES"] = ":".join(self.vols)
        os.environ["WB_VRAM_TIER_TEST_MOUNT"] = "1"
        os.environ["WB_VRAM_TIER_STATUS"] = os.path.join(self.state, "vramfs_status.json")
        os.environ["WB_VRAM_TIER_STATE"] = os.path.join(self.state, "vram_tier.json")
        os.environ["WB_VRAM_TIER_SOCIAL"] = "0"
        os.environ["WB_VRAM_TIER_SWAP_USED_MIB"] = "0"
        self.t = self._tier()
        self._fill(self.vols[0], 20)
        self._fill(self.vols[1], 90)
        self._fill(self.vols[2], 91)
        with open(os.environ["WB_VRAM_TIER_STATUS"], "w", encoding="utf-8") as f:
            json.dump({"daemon": True, "enabled": True, "mounted": True,
                       "quota_mib": 64.0, "used_mib": 0.0, "hard_limit_mib": 64.0,
                       "updated": time.time(), "heartbeat": time.time()}, f)

    def tearDown(self):
        for k in ("WB_RAM_HOME", "WB_VRAM_MNT", "WB_RAM_MNT", "WB_VRAM_TIER_RAM_VOLUMES",
                  "WB_VRAM_TIER_TEST_MOUNT", "WB_VRAM_TIER_STATUS", "WB_VRAM_TIER_STATE",
                  "WB_VRAM_TIER_SOCIAL", "WB_VRAM_TIER_DISCOVER_TTL", "WB_VRAM_TIER_BUILD_SPLIT_MIB", "WB_SOCIAL_HOME",
                  "WB_VRAM_TIER_SWAP_USED_MIB"):
            os.environ.pop(k, None)
        shutil.rmtree(self.root, ignore_errors=True)

    @staticmethod
    def _fill(path, mib):
        fp = os.path.join(path, "fill.bin")
        with open(fp, "wb") as f:
            f.write(b"\0" * (mib * 1024 * 1024))

    @staticmethod
    def _tier():
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".ram_vram_tier.py")
        spec = importlib.util.spec_from_file_location("wb_vram_tier_vols", p)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m

    def test_q1_a_ram_volumes_enumerates_all(self):
        """Q1-a：_ram_volumes 枚举覆盖环境变量指定的全部内存卷。"""
        vols = self.t._ram_volumes()
        self.assertEqual([os.path.realpath(v) for v, _ in vols],
                         [os.path.realpath(v) for v in self.vols])

    def test_q1_b_ram_budget_sums_all_volumes(self):
        """Q1-b：ram_budget_mib 汇总所有卷余量（每卷按容量比例保留，上限 16MiB）。

        三个卷目录位于宿主磁盘，余量必须用确定性桩隔离（否则 CI runner 磁盘余量远大于
        本机/内存上限，fs_budget 与 mem_budget 的 min 结果会随机器变化）。
        """
        avails = {self.vols[0]: 80.0, self.vols[1]: 200.0, self.vols[2]: 400.0}
        with mock.patch.object(self.t, "_fs_avail_mib",
                               side_effect=lambda p: avails.get(p, avails.get(os.path.realpath(p), 0.0))):
            avail = [a for _, a in self.t._ram_volumes()]
            self.assertEqual(avail, [80.0, 200.0, 400.0])
            expect = sum(max(0.0, a - self.t._volume_reserve_mib(a)) for a in avail)
            self.assertGreater(expect, 100.0)
            with mock.patch.object(self.t, "mem_avail_mib", return_value=1000000.0):
                got = self.t.ram_budget_mib()
            self.assertAlmostEqual(got, expect, delta=1.0)
            # 内存预算更紧时取内存预算（两路 min 均覆盖）
            with mock.patch.object(self.t, "mem_avail_mib", return_value=100.0):
                got2 = self.t.ram_budget_mib()
            self.assertLessEqual(got2, 100.0 * self.t.RAM_SHARE + 1.0)

    def test_q1_c_target_for_picks_volume_by_size(self):
        """Q1-c：_target_for 按体积选择装得下的内存卷，超限时回退共享根。"""
        # 测试目录位于真实 APFS 卷，后台写入会改变 statvfs 余量；用确定性余量桩隔离
        fake_vols = [(self.vols[0], 1000.0), (self.vols[1], 200.0), (self.vols[2], 100.0)]
        with mock.patch.object(self.t, "_ram_volumes", return_value=fake_vols):
            small = self.t._target_for("small_item", "ram", 5.0)
            self.assertTrue(small.startswith(self.vols[0] + os.sep))
            big = self.t._target_for("big_item", "ram", 200.0)
            self.assertTrue(any(big.startswith(v + os.sep) for v in self.vols))
            huge = self.t._target_for("huge_item", "ram", 2000.0)
            self.assertEqual(huge, os.path.join(self.t.ram_mnt(), self.t.RAM_DIR, "huge_item"))

    def test_q1_d_managed_root_recognizes_all_ram_volumes(self):
        """Q1-d：_managed_root 识别任意内存卷下的 _vramfb 软链。"""
        for v in self.vols:
            link = os.path.join(self.root, "link_" + os.path.basename(v))
            target = os.path.join(v, self.t.RAM_DIR, "item")
            os.makedirs(target, exist_ok=True)
            os.symlink(target, link)
            self.assertEqual(self.t._managed_root(link), "ram")

    def test_q1_e_ram_pressure_per_volume(self):
        """Q1-e：多卷按容量比例保留后，总净余量低于 4MiB 才判压力（小卷空闲不误判）。"""
        with mock.patch.object(self.t, "_ram_volumes", return_value=[(self.vols[0], 20.0), (self.vols[1], 90.0)]):
            self.assertFalse(self.t.ram_pressure())
        with mock.patch.object(self.t, "_ram_volumes", return_value=[(self.vols[0], 5.0), (self.vols[1], 8.0)]):
            self.assertFalse(self.t.ram_pressure())
        with mock.patch.object(self.t, "_ram_volumes", return_value=[(self.vols[0], 0.5), (self.vols[1], 0.8)]):
            self.assertTrue(self.t.ram_pressure())

    def test_q2_a_discover_excludes_backup_dirs(self):
        """Q2-a：自动发现排除 .wb_tier_bak / .wb_direct_bak 等回滚备份。"""
        proj = os.path.join(self.root, "WorkBuddy", "demo")
        real = os.path.join(proj, "target", "debug", "build", "real_unit")
        bak = os.path.join(proj, "target", "debug", "build", "real_unit.wb_tier_bak")
        for p in (real, bak):
            os.makedirs(p, exist_ok=True)
            with open(os.path.join(p, "chunk.bin"), "wb") as f:
                f.write(b"x" * (20 * 1024 * 1024))
            old = time.time() - 3600
            os.utime(os.path.join(p, "chunk.bin"), (old, old))
        os.environ["WB_SOCIAL_HOME"] = self.root
        os.environ["WB_VRAM_TIER_DISCOVER_TTL"] = "0"
        os.environ["WB_VRAM_TIER_BUILD_SPLIT_MIB"] = "1"
        os.environ["WB_VRAM_TIER_AUTO_DISCOVER"] = "1"
        os.environ["WB_VRAM_TIER_ONLY_CUSTOM"] = "0"
        real_size = lambda p, limit=1 << 34: (20 * 1048576) if p in (real, bak) else (700 * 1048576)
        with mock.patch.object(self.t, "_scan_home", return_value=self.root), \
             mock.patch.object(self.t, "_dir_size", side_effect=real_size):
            disc = self.t.discover(force=True)
        paths = [it["path"] for it in disc["items"]]
        self.assertIn(real, paths)
        self.assertFalse(any(p.endswith((".wb_tier_bak", ".wb_direct_bak")) for p in paths))
        self.assertGreater(disc["skipped"].get("backup", 0), 0)

    def test_q3_a_physical_summary_exposes_since_boot_write(self):
        """Q3-a：physical_kernel_summary 暴露本次开机读/写，与当日累计分离。"""
        sp = importlib.util.spec_from_file_location("wb_io_diag",
            os.path.join(os.path.dirname(os.path.abspath(__file__)), ".ram_io.py"))
        io = importlib.util.module_from_spec(sp)
        sp.loader.exec_module(io)
        rec = {"ok": True, "day": time.strftime("%F"), "boot_today": True,
               "boot_ts": io._boot_time(), "ts": time.time(),
               "read_bytes": 10 * 1048576, "write_bytes": 984 * 1048576,
               "today_read_mib": 80000.0, "today_write_mib": 50303.0,
               "read_rate_mibps": 1.0, "write_rate_mibps": 0.5,
               "disks": 1, "source": "ioreg-phys-kernel"}
        with mock.patch.object(io, "_read_runtime_json", return_value=rec),              mock.patch.object(io, "_phys_same_boot", return_value=True):
            d = io.physical_kernel_summary()
        self.assertEqual(d["since_boot_write_mib"], 984.0)
        self.assertEqual(d["since_boot_read_mib"], 10.0)
        self.assertEqual(d["today_write_mib"], 50303.0)


class O40ResourceOptimizationTests(unittest.TestCase):
    """O40：显存孤儿回收、按卷比例保留、深路径社交死链自愈（逐实例覆盖）。"""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="wb_o40_", dir="/tmp")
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
        os.environ["WB_VRAM_TIER_SWAP_USED_MIB"] = "0"
        self.t = load("wb_o40_tier", ".ram_vram_tier.py")

    def tearDown(self):
        for k in ("WB_RAM_HOME", "WB_VRAM_MNT", "WB_RAM_MNT", "WB_VRAM_TIER_TEST_MOUNT",
                  "WB_VRAM_TIER_ONLY_CUSTOM", "WB_VRAM_TIER_STATUS", "WB_VRAM_TIER_STATE",
                  "WB_SOCIAL_HOME", "WB_VRAM_TIER_RAM_VOLUMES", "WB_VRAM_TIER_SWAP_USED_MIB"):
            os.environ.pop(k, None)
        self.t._LAST_DANGLING_REPAIR[0] = 0.0
        shutil.rmtree(self.root, ignore_errors=True)

    def _set_state(self, entries):
        with open(os.environ["WB_VRAM_TIER_STATE"], "w", encoding="utf-8") as f:
            json.dump({"entries": entries}, f)

    def _mk(self, path, age_sec=0.0):
        os.makedirs(path, exist_ok=True)
        p = os.path.join(path, "blob.bin")
        with open(p, "wb") as f:
            f.write(b"X" * 4096)
        if age_sec:
            ts = time.time() - age_sec
            os.utime(path, (ts, ts))
            os.utime(p, (ts, ts))

    # --- O2：单卷保留逐实例 ---
    def test_o40_01_volume_reserve_per_instance(self):
        """O40-01：1/8/96/256MiB 卷逐实例按 12% 保留且不超过 16MiB。"""
        cases = ((1.0, 0.12), (8.0, 0.96), (96.0, 11.52), (256.0, 16.0))
        for avail, expect in cases:
            with self.subTest(avail=avail):
                self.assertAlmostEqual(self.t._volume_reserve_mib(avail), expect, places=2)

    def test_o40_02_budget_uses_small_volume_space(self):
        """O40-02：多小卷空闲时预算不再被逐卷 16MiB 固定扣减吞掉。"""
        vols = [("/v1", 1.0), ("/v2", 8.0), ("/v3", 96.0), ("/v4", 200.0)]
        with mock.patch.object(self.t, "_ram_volumes", return_value=vols), \
             mock.patch.object(self.t, "mem_avail_mib", return_value=100000.0):
            got = self.t.ram_budget_mib()
        expect = sum(a - self.t._volume_reserve_mib(a) for _, a in vols)
        self.assertAlmostEqual(got, expect, places=2)
        self.assertGreater(got, sum(max(0.0, a - 16.0) for _, a in vols))

    def test_o40_03_target_for_accepts_small_volume(self):
        """O40-03：_target_for 大卷优先，且允许小卷承接小于其净余量的目标。"""
        v1 = os.path.join(self.root, "tiny")
        v2 = os.path.join(self.root, "big")
        os.makedirs(v1, exist_ok=True)
        os.makedirs(v2, exist_ok=True)
        with mock.patch.object(self.t, "_ram_volumes", return_value=[(v1, 8.0), (v2, 96.0)]):
            self.assertEqual(self.t._target_for("k", "ram", 6.0),
                             os.path.join(v2, self.t.RAM_DIR, "k"))
        with mock.patch.object(self.t, "_ram_volumes", return_value=[(v1, 8.0)]):
            self.assertEqual(self.t._target_for("k", "ram", 6.0),
                             os.path.join(v1, self.t.RAM_DIR, "k"))
            self.assertEqual(self.t._target_for("too_big", "ram", 7.5),
                             os.path.join(self.t.ram_mnt(), self.t.RAM_DIR, "too_big"))

    # --- O1：显存孤儿逐实例 ---
    def test_o40_04_reclaim_expired_tmp(self):
        """O40-04：过期 .tier_tmp 无引用 → 回收并报告体积。"""
        troot = os.path.join(self.vram, self.t.VRAM_DIR)
        p = os.path.join(troot, "dead_key.tier_tmp")
        self._mk(p, age_sec=600.0)
        self._set_state({})
        out = self.t.reclaim_vram_orphans()
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0][0], "dead_key.tier_tmp")
        self.assertEqual(out[0][1], "orphan_tmp")
        self.assertFalse(os.path.lexists(p))

    def test_o40_05_reclaim_state_disk_residue(self):
        """O40-05：状态已回退 disk 的显存残留 → 回收。"""
        troot = os.path.join(self.vram, self.t.VRAM_DIR)
        p = os.path.join(troot, "old_key")
        self._mk(p, age_sec=600.0)
        self._set_state({"old_key": {"tier": "disk", "status": "kept_disk", "path": ""}})
        out = self.t.reclaim_vram_orphans()
        self.assertEqual(out[0][1], "state_disk")
        self.assertFalse(os.path.lexists(p))

    def test_o40_06_reclaim_protects_active_link_and_vram_state(self):
        """O40-06：活跃软链引用、tier=vram 状态与未登记目录逐实例保护。"""
        troot = os.path.join(self.vram, self.t.VRAM_DIR)
        linked = os.path.join(troot, "linked_key")
        active = os.path.join(troot, "active_key")
        unknown = os.path.join(troot, "unknown_key")
        for p in (linked, active, unknown):
            self._mk(p, age_sec=600.0)
        src = os.path.join(self.root, "managed_src")
        os.makedirs(os.path.dirname(src), exist_ok=True)
        os.symlink(linked, src)
        self._set_state({
            "active_key": {"tier": "vram", "status": "ok", "path": ""},
            "linked_key": {"tier": "disk", "status": "kept_disk", "path": src},
        })
        out = self.t.reclaim_vram_orphans()
        self.assertEqual(out, [])
        self.assertTrue(os.path.isdir(linked))
        self.assertTrue(os.path.isdir(active))
        self.assertTrue(os.path.isdir(unknown))

    def test_o40_07_reclaim_protects_fresh_and_dry_run(self):
        """O40-07：未过 TTL 与 dry_run 逐实例不删除。"""
        troot = os.path.join(self.vram, self.t.VRAM_DIR)
        fresh = os.path.join(troot, "fresh.tier_tmp")
        old = os.path.join(troot, "old.tier_tmp")
        self._mk(fresh, age_sec=0.0)
        self._mk(old, age_sec=600.0)
        self._set_state({})
        out = self.t.reclaim_vram_orphans(dry_run=True)
        self.assertEqual([x[0] for x in out], ["old.tier_tmp"])
        self.assertTrue(os.path.isdir(old))
        self.assertTrue(os.path.isdir(fresh))

    # --- O3：深路径社交死链逐实例 ---
    def _deep_link(self, name, target, bak=False):
        rel = os.path.join("com.tencent.xinWeChat.tang", "Data", "Documents",
                           "xwechat_files", "wxid_test", "cache", "2013-12", name)
        src = os.path.join(self.home, "Library", "Containers", rel)
        os.makedirs(os.path.dirname(src), exist_ok=True)
        os.symlink(target, src)
        if bak:
            self._mk(src + ".wb_direct_bak")
        return src

    def test_o40_08_repair_deep_social_link_with_bak(self):
        """O40-08：深路径 _social Sns 死链 + bak → 无损回滚。"""
        os.environ["WB_SOCIAL_HOME"] = self.home
        target = os.path.join(self.vram, self.t.SOCIAL_DIR, "wechat-tang", "Sns")
        src = self._deep_link("Sns", target, bak=True)
        self.t._LAST_DANGLING_REPAIR[0] = 0.0
        rep = self.t.repair_dangling_vram_links(force=True)
        self.assertIn((src, "restore_bak"), rep)
        self.assertTrue(os.path.isdir(src))
        self.assertTrue(os.path.isfile(os.path.join(src, "blob.bin")))

    def test_o40_09_repair_deep_social_link_without_bak(self):
        """O40-09：深路径 _social Sns 死链无 bak → 重建空真实目录，0 悬空。"""
        os.environ["WB_SOCIAL_HOME"] = self.home
        target = os.path.join(self.vram, self.t.SOCIAL_DIR, "wechat-tang", "Sns2")
        src = self._deep_link("Sns2", target, bak=False)
        self.t._LAST_DANGLING_REPAIR[0] = 0.0
        rep = self.t.repair_dangling_vram_links(force=True)
        self.assertIn((src, "recreate_empty"), rep)
        self.assertTrue(os.path.isdir(src))
        self.assertFalse(os.path.islink(src))

    def test_o40_10_repair_importance_link_and_skip_foreign(self):
        """O40-10：_importance 链照常修复，非本系统显存目标绝不接管。"""
        os.environ["WB_SOCIAL_HOME"] = self.home
        imp = os.path.join(self.vram, self.t.SOCIAL_DIR, self.t.GENERAL_DIR, "imp_key")
        foreign = os.path.join(self.root, "foreign_vram", "other")
        a = self._deep_link("Imp", imp, bak=False)
        b = self._deep_link("Other", foreign, bak=False)
        self.t._LAST_DANGLING_REPAIR[0] = 0.0
        rep = self.t.repair_dangling_vram_links(force=True)
        self.assertIn((a, "recreate_empty"), rep)
        self.assertNotIn(b, [x[0] for x in rep])
        self.assertTrue(os.path.islink(b))


class O41SpinFixTests(unittest.TestCase):
    """O41：构建缓存不进易失显存、社交单轮限流、显存配额收口（逐实例覆盖）。"""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="wb_o41_", dir="/tmp")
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
        os.environ["WB_VRAM_TIER_SOCIAL"] = "1"
        os.environ["WB_SOCIAL_HOME"] = self.home
        self.t = load("wb_o41_tier", ".ram_vram_tier.py")

    def tearDown(self):
        for k in ("WB_RAM_HOME", "WB_VRAM_MNT", "WB_RAM_MNT", "WB_VRAM_TIER_TEST_MOUNT",
                  "WB_VRAM_TIER_ONLY_CUSTOM", "WB_VRAM_TIER_STATUS", "WB_VRAM_TIER_STATE",
                  "WB_VRAM_TIER_SOCIAL", "WB_SOCIAL_HOME", "WB_SOCIAL_BACKING",
                  "WB_VRAM_TIER_RAM_BUDGET_MIB"):
            os.environ.pop(k, None)
        shutil.rmtree(self.root, ignore_errors=True)

    def _status(self, quota=1474.0, used=0.0, hard=1474.0):
        with open(os.environ["WB_VRAM_TIER_STATUS"], "w", encoding="utf-8") as f:
            json.dump({"daemon": True, "enabled": True, "mounted": True,
                       "quota_mib": quota, "used_mib": used, "hard_limit_mib": hard,
                       "updated": time.time(), "heartbeat": time.time()}, f)
        self.t._STATUS_CACHE["ts"] = 0.0

    def _profile(self, size_mib=10.0):
        return {"vram_fit": 1.0, "realtime": False, "total_bytes": int(size_mib * 1048576),
                "newest_mtime": time.time() - 3600, "dominant": "build"}

    # --- A1：显式禁用显存回退，构建默认优先显存 ---
    def test_o41_01_explicit_no_vram_uses_ram_when_budget_enough(self):
        """O41-01：显式禁用显存且内存盘预算足 → 走内存盘。"""
        tier, why = self.t._plan_target(self._profile(), "cold", True, time.time(),
                                        1000.0, True, 64.0, 10.0, 1326.0, allow_vram=False)
        self.assertEqual(tier, "ram")
        self.assertIn("显式禁用显存", why)

    def test_o41_02_explicit_no_vram_uses_disk_when_ram_short(self):
        """O41-02：显式禁用显存且内存盘不足 → 留物理盘。"""
        tier, why = self.t._plan_target(self._profile(), "cold", True, time.time(),
                                        1000.0, True, 4.0, 10.0, 1326.0, allow_vram=False)
        self.assertEqual(tier, "disk")
        self.assertIn("显式禁用显存", why)

    def test_o41_03_build_default_prefers_vram(self):
        """O41-03：构建缓存默认优先显存（文件差异化仅迁移变更文件）。"""
        tier, _ = self.t._plan_target(self._profile(256.0), "cold", True, time.time(),
                                      1000.0, True, 64.0, 256.0, 1326.0)
        self.assertEqual(tier, "vram")

    # --- C1：显存上限收口 ---
    def test_o41_04_vram_cap_uses_min_quota_and_hard(self):
        """O41-04：vram_cap_mib 取生效配额与硬上限较小值（逐实例）。"""
        for quota, hard, expect in ((1326.0, 1474.0, 1326.0), (1474.0, 1474.0, 1474.0),
                                    (0.0, 1474.0, 1474.0), (1600.0, 1474.0, 1474.0)):
            with self.subTest(quota=quota, hard=hard):
                self._status(quota=quota, used=0.0, hard=hard)
                self.assertEqual(self.t.vram_cap_mib(), expect)

    def test_o41_05_daemon_auto_safe_ratio(self):
        """O41-05：显存守护自动配额上限收口 90%，留 10% 给 chunk 分配。"""
        d = load("wb_o41_daemon", ".ram_vramfs_daemon.py")
        self.assertAlmostEqual(d.AUTO_HARD_SAFE_RATIO, 0.90)
        q, _ = d.plan_auto({}, 1320.0, 1326, int(1474 * d.AUTO_HARD_SAFE_RATIO), 1000.0,
                           sample=True, demand_mib=1398.5)
        self.assertLessEqual(q, int(1474 * d.AUTO_HARD_SAFE_RATIO))

    # --- B1：单轮迁移限流逐实例 ---
    def _mkfiles(self, name, n, bytes_each=1024):
        p = os.path.join(self.root, name)
        os.makedirs(p, exist_ok=True)
        for i in range(n):
            with open(os.path.join(p, "f%d.bin" % i), "wb") as f:
                f.write(b"X" * bytes_each)
        return p

    def test_o41_06_tick_quota_byte_limit(self):
        """O41-06：单轮字节上限 96MiB 逐实例判定。"""
        p = self._mkfiles("q_bytes", 1)
        ok, _, _ = self.t._tick_copy_quota(p, 40.0, 40.0, 0)
        self.assertTrue(ok)
        ok, why, _ = self.t._tick_copy_quota(p, 40.0, 60.0, 0)
        self.assertFalse(ok)
        self.assertIn("字节上限", why)

    def test_o41_07_tick_quota_file_limit(self):
        """O41-07：单轮文件上限 300 逐实例判定。"""
        p = self._mkfiles("q_files", 280)
        ok, _, n = self.t._tick_copy_quota(p, 0.5, 0.0, 0)
        self.assertTrue(ok)
        self.assertEqual(n, 280)
        ok, why, _ = self.t._tick_copy_quota(p, 0.5, 0.0, 280)
        self.assertFalse(ok)
        self.assertIn("文件上限", why)
        p310 = self._mkfiles("q_files_310", 310)
        ok, why, n3 = self.t._tick_copy_quota(p310, 0.5, 0.0, 0)
        self.assertFalse(ok)
        self.assertIn("文件上限", why)
        self.assertGreaterEqual(n3, 301)

    def test_o41_09_shift_tier_picks_volume_by_size(self):
        """O41-09：_shift_tier 换层时按体积选内存卷，不落小主卷导致 ENOSPC。"""
        small = os.path.join(self.root, "small_vol")
        big = os.path.join(self.root, "big_vol")
        os.makedirs(small)
        os.makedirs(big)
        src = os.path.join(self.root, "src")
        os.makedirs(src)
        with open(os.path.join(src, "blob.bin"), "wb") as f:
            f.write(b"X" * 4096)
        vram_tier = os.path.join(self.vram, self.t.VRAM_DIR, "k")
        os.makedirs(vram_tier)
        with open(os.path.join(vram_tier, "blob.bin"), "wb") as f:
            f.write(b"X" * 4096)
        link = os.path.join(self.root, "link")
        os.symlink(vram_tier, link)
        with mock.patch.object(self.t, "_ram_volumes", return_value=[(small, 8.0), (big, 96.0)]):
            ok, why = self.t._shift_tier(link, "k", "vram", "ram")
        self.assertTrue(ok, why)
        self.assertEqual(os.path.realpath(link),
                         os.path.realpath(os.path.join(big, self.t.RAM_DIR, "k")))

    def test_o41_08_tick_quota_accumulates(self):
        """O41-08：多目标累计不超过额度，超限项 skipped 且原路径不动。"""
        p1 = self._mkfiles("q1", 2)
        ok1, _, n1 = self.t._tick_copy_quota(p1, 50.0, 0.0, 0)
        ok2, why2, _ = self.t._tick_copy_quota(p1, 50.0, 50.0, n1)
        self.assertTrue(ok1)
        self.assertFalse(ok2)
        self.assertIn("字节上限", why2)


class S2TierPolicyTests(unittest.TestCase):
    """二维分层（读写强度×体积）与 swap 防线逐实例回归。"""

    def setUp(self):
        self.t = load("wb_vram_tier_s2", ".ram_vram_tier.py")
        self.tmp = tempfile.mkdtemp(prefix="wb_s2_tier_")
        self.vols = [os.path.join(self.tmp, "v%d" % i) for i in range(3)]
        for v in self.vols:
            os.makedirs(v, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _plan(self, size_mib, heat, profile=None, vram_left=500.0, ram_ok=True,
              ram_room=400.0, allow_vram=True, cap_mib=0.0):
        return self.t._plan_target(profile or {"vram_fit": 0.9}, heat, False, time.time(),
                                   vram_left, ram_ok, ram_room, size_mib, cap_mib, allow_vram)

    def test_t1_01_small_hot_prefers_ram(self):
        """T1-01：读写大且体积小（8MiB hot）优先内存盘，即使显存充足。"""
        tier, why = self._plan(8.0, "hot")
        self.assertEqual(tier, "ram")
        self.assertIn("内存盘优先", why)

    def test_t1_02_small_realtime_prefers_ram(self):
        """T1-02：小体积实时写目录优先内存盘。"""
        tier, why = self._plan(12.0, "unknown", {"realtime": True, "vram_fit": 0.9})
        self.assertEqual(tier, "ram")
        self.assertIn("内存盘优先", why)

    def test_t1_03_small_hot_no_ram_room_stays_disk(self):
        """T1-03：小体积高频写但内存盘余量不足→物理盘，不进显存。"""
        tier, _ = self._plan(8.0, "hot", ram_room=4.0)
        self.assertEqual(tier, "disk")

    def test_t1_04_large_cold_prefers_vram(self):
        """T1-04：读写小且体积庞大（256MiB cold）优先显存。"""
        tier, why = self._plan(256.0, "cold")
        self.assertEqual(tier, "vram")
        self.assertIn("显存优先", why)

    def test_t1_05_large_unknown_prefers_vram(self):
        """T1-05：大体积未学习（unknown）按冷缓存优先显存。"""
        tier, why = self._plan(200.0, "unknown")
        self.assertEqual(tier, "vram")
        self.assertIn("显存优先", why)

    def test_t1_06_large_cold_vram_short_falls_back_ram(self):
        """T1-06：大体积冷缓存显存不足→内存盘。"""
        tier, _ = self._plan(256.0, "cold", vram_left=100.0, ram_room=300.0)
        self.assertEqual(tier, "ram")

    def test_t1_07_build_prefers_vram(self):
        """T1-07：构建需要用到的文件默认优先显存（占比上限内），文件差异化另由热文件层处理。"""
        tier, why = self._plan(256.0, "cold", allow_vram=True)
        self.assertEqual(tier, "vram")
        self.assertIn("显存优先", why)

    def test_t2_01_swap_below_threshold_no_pressure(self):
        """T2-01：swap 未超阈值不收紧预算。"""
        with mock.patch.dict(os.environ, {"WB_VRAM_TIER_SWAP_USED_MIB": "64"}), \
             mock.patch.object(self.t, "_ram_volumes", return_value=[(self.vols[0], 400.0)]), \
             mock.patch.object(self.t, "mem_avail_mib", return_value=8000.0):
            budget = self.t.ram_budget_mib()
            self.assertFalse(self.t.ram_pressure())
            self.assertAlmostEqual(budget, 400.0 - self.t._volume_reserve_mib(400.0), places=2)

    def test_t2_02_swap_over_threshold_shrinks_budget(self):
        """T2-02：swap 超过 256MiB 按比例收紧内存盘预算（384MiB→系数 0.5）。"""
        with mock.patch.dict(os.environ, {"WB_VRAM_TIER_SWAP_USED_MIB": "384"}), \
             mock.patch.object(self.t, "_ram_volumes", return_value=[(self.vols[0], 2000.0)]), \
             mock.patch.object(self.t, "mem_avail_mib", return_value=8000.0):
            self.assertAlmostEqual(self.t.ram_budget_mib(), 600.0, places=2)

    def test_t2_03_swap_double_threshold_is_pressure(self):
        """T2-03：swap 达到 2× 阈值判内存压力，停止向内存盘迁入。"""
        with mock.patch.dict(os.environ, {"WB_VRAM_TIER_SWAP_USED_MIB": "512"}), \
             mock.patch.object(self.t, "_ram_volumes", return_value=[(self.vols[0], 400.0)]), \
             mock.patch.object(self.t, "mem_avail_mib", return_value=8000.0):
            self.assertTrue(self.t.ram_pressure())

    def test_t2_04_swap_used_env_override(self):
        """T2-04：swap_used_mib 环境变量覆盖与非法值回退。"""
        with mock.patch.dict(os.environ, {"WB_VRAM_TIER_SWAP_USED_MIB": "128.5"}):
            self.assertEqual(self.t.swap_used_mib(), 128.5)
        with mock.patch.dict(os.environ, {"WB_VRAM_TIER_SWAP_USED_MIB": "bad"}):
            self.assertGreaterEqual(self.t.swap_used_mib(), 0.0)

    def _prod_swap_env(self, avail=5200.0, swap_used=2300.0, pps_out=0.0, pps_in=0.0):
        """生产口径（未注入 WB_VRAM_TIER_SWAP_USED_MIB）：用 WB_RAM_MEM_* 驱动真实 memguard。"""
        saved = {k: os.environ.pop(k) for k in list(os.environ)
                 if k.startswith("WB_VRAM_TIER_SWAP_USED_MIB") or k.startswith("WB_RAM_MEM_")}
        env = {"WB_RAM_MEM_PHYS_MIB": "16384", "WB_RAM_MEM_AVAIL_MIB": str(avail),
               "WB_RAM_MEM_SWAP_USED_MIB": str(swap_used),
               "WB_RAM_MEM_SWAPOUT_PPS": str(pps_out), "WB_RAM_MEM_SWAPIN_PPS": str(pps_in)}
        d = mock.patch.dict(os.environ, env)
        d.start()
        def _restore():
            d.stop()
            for k in list(os.environ):
                if k.startswith("WB_RAM_MEM_"):
                    os.environ.pop(k, None)
            os.environ.update(saved)
        self.addCleanup(_restore)

    def test_t2_05_stale_swap_stock_does_not_block_ram_tier(self):
        """T2-05：swap 历史存量 2300MiB 但写 0B/s、可用 5.2GiB → 不判内存压力、预算不收紧。"""
        self._prod_swap_env(avail=5200.0, swap_used=2300.0, pps_out=0.0)
        with mock.patch.object(self.t, "_ram_volumes", return_value=[(self.vols[0], 2000.0)]), \
             mock.patch.object(self.t, "mem_avail_mib", return_value=5200.0):
            self.assertFalse(self.t.swap_pressure())
            self.assertFalse(self.t.ram_pressure())
            # fs 余量 2000 - reserve(16) = 1984 > 5200*0.15=780 → 应是 780 而非被存量打到 0
            self.assertAlmostEqual(self.t.ram_budget_mib(), 5200.0 * self.t.RAM_SHARE, places=1)

    def test_t2_06_active_swap_still_blocks_ram_tier(self):
        """T2-06：真实活跃换出（swapout 500页/s）仍判压力、预算降为 0。"""
        self._prod_swap_env(avail=5200.0, swap_used=900.0, pps_out=500.0)
        with mock.patch.object(self.t, "_ram_volumes", return_value=[(self.vols[0], 2000.0)]), \
             mock.patch.object(self.t, "mem_avail_mib", return_value=5200.0):
            self.assertTrue(self.t.swap_pressure())
            self.assertTrue(self.t.ram_pressure())
            self.assertEqual(self.t.ram_budget_mib(), 0.0)

    def test_t2_07_low_available_memory_still_pressure(self):
        """T2-07：可用物理内存低于 400MiB 判压力、预算 0（即使 swap 无活动）。"""
        self._prod_swap_env(avail=200.0, swap_used=0.0, pps_out=0.0)
        with mock.patch.object(self.t, "_ram_volumes", return_value=[(self.vols[0], 2000.0)]), \
             mock.patch.object(self.t, "mem_avail_mib", return_value=200.0):
            self.assertTrue(self.t.ram_pressure())
            self.assertEqual(self.t.ram_budget_mib(), 0.0)

    def test_t2_08_build_ram_budget_uses_active_swap_not_stock(self):
        """T2-08：热构建回退内存盘预算不再被 swap 存量冻结（活跃时仍为 0）。"""
        with mock.patch.object(self.t, "ram_pressure", return_value=False), \
             mock.patch.object(self.t, "mem_avail_mib", return_value=5000.0):
            self._prod_swap_env(avail=5200.0, swap_used=2300.0, pps_out=0.0)
            self.assertGreater(self.t.build_ram_budget_mib(), 0.0)
        with mock.patch.object(self.t, "ram_pressure", return_value=False), \
             mock.patch.object(self.t, "mem_avail_mib", return_value=5000.0):
            self._prod_swap_env(avail=5200.0, swap_used=900.0, pps_out=500.0)
            self.assertEqual(self.t.build_ram_budget_mib(), 0.0)

    def test_t2_10_update_learn_ewma_persists_and_decays(self):
        """T2-10：写速率 EWMA 必须跨采样回读（旧版误读不存在的 ewma 字段导致恒 0、热度只看 mtime）。"""
        m = self.t
        learn = {}
        now = 1000.0
        m.update_learn(learn, "/x", {"total_bytes": 100 * 1048576, "newest_mtime": 100.0}, now)
        heat = m.update_learn(learn, "/x", {"total_bytes": 160 * 1048576, "newest_mtime": now + 1}, now + 60)
        rec = learn["items"]["/x"]
        self.assertEqual(heat, "hot")
        self.assertGreater(rec["ewma_mib_min"], 1.0, rec)
        m.update_learn(learn, "/x", {"total_bytes": 160 * 1048576, "newest_mtime": now + 1}, now + 120)
        self.assertGreater(learn["items"]["/x"]["ewma_mib_min"], 0.5,
                           "无新增写入时应按上次 EWMA 衰减，而不是回读缺失字段归零")

    def test_t2_11_offload_ram_to_vram_moves_ram_entry(self):
        """T2-11：RAM 层条目在显存有余量且无打开句柄时迁往显存（dry-run 不动盘）。"""
        m = self.t
        root = self.tmp
        ramv = os.path.join(root, "ramvol")
        vram = os.path.join(root, "vram")
        target_ram = os.path.join(ramv, "_vramfb", "k1")
        os.makedirs(target_ram, exist_ok=True)
        with open(os.path.join(target_ram, "a.bin"), "wb") as f:
            f.write(b"x" * 4096)
        link = os.path.join(root, "src_k1")
        os.symlink(target_ram, link)
        state = os.path.join(root, "tier_state.json")
        status = os.path.join(root, "tier_status.json")
        with open(state, "w", encoding="utf-8") as f:
            json.dump({"entries": {"k1": {"path": link, "category": "缓存", "tier": "ram",
                                          "target": target_ram, "bytes": 4096, "status": "ok"}}}, f)
        with open(status, "w", encoding="utf-8") as f:
            json.dump({"daemon": True, "enabled": True, "mounted": True, "quota_mib": 1326,
                       "used_mib": 100, "heartbeat": time.time()}, f)
        env = {"WB_RAM_HOME": root, "WB_VRAM_MNT": vram, "WB_RAM_MNT": ramv,
               "WB_VRAM_TIER_STATE": state, "WB_VRAM_TIER_STATUS": status}
        with mock.patch.dict(os.environ, env), \
             mock.patch.object(m, "_managed_root", return_value="ram"), \
             mock.patch.object(m, "_path_open_busy", return_value=False), \
             mock.patch.object(m, "vram_free_mib", return_value=1000.0), \
             mock.patch.object(m, "_shift_tier", return_value=(True, "ok")) as sh:
            dry = m.offload_ram_to_vram(now=1000.0, dry_run=True)
            self.assertEqual(len(dry["moved"]), 1)
            self.assertFalse(sh.called)
            rep = m.offload_ram_to_vram(now=1000.0)
        self.assertEqual(len(rep["moved"]), 1, rep)
        sh.assert_called_once_with(link, "k1", "ram", "vram")
        st = json.load(open(state, encoding="utf-8"))
        self.assertEqual(st["entries"]["k1"]["tier"], "vram")
        # 显存余量不足时不迁移
        with mock.patch.dict(os.environ, env), \
             mock.patch.object(m, "_managed_root", return_value="ram"), \
             mock.patch.object(m, "_path_open_busy", return_value=False), \
             mock.patch.object(m, "vram_free_mib", return_value=0.0), \
             mock.patch.object(m, "_shift_tier", return_value=(True, "ok")) as sh2:
            rep2 = m.offload_ram_to_vram(now=1000.0)
        self.assertEqual(rep2.get("skipped"), "vram_full")
        self.assertFalse(sh2.called)

    def test_t2_09_ram_demote_gate_uses_active_pressure_only(self):
        """T2-09：RAM 层热构建缓存降层只看活跃压力（pressure），不再被 swap 存量触发赶回物理盘。"""
        import inspect
        self._prod_swap_env(avail=5200.0, swap_used=2300.0, pps_out=0.0)
        self.assertFalse(self.t.ram_pressure())
        src = inspect.getsource(self.t.enforce)
        self.assertNotIn("swap_used_mib() >= SWAP_CRITICAL_MIB", src)
        self.assertIn("active and not dry_run and pressure", src)
        # 活跃压力时仍会进入降层（pressure=True → 段内动作分支存在）
        self.assertIn('"ram->disk(pressure)"', src)


class BuildHotWriteStabilityTests(unittest.TestCase):
    """B1–B6：构建热写稳定——禁双计数误降层/禁活跃期整目录回写 SSD/降层冷却/备份回收。"""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="wb_vt_bhw_", dir="/tmp")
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
        self._prev_swap = os.environ.get("WB_VRAM_TIER_SWAP_USED_MIB")
        os.environ["WB_VRAM_TIER_SWAP_USED_MIB"] = "512"
        self._status(1326.0, 100.0)

    def tearDown(self):
        for k in ("WB_RAM_HOME", "WB_VRAM_MNT", "WB_RAM_MNT", "WB_VRAM_TIER_TEST_MOUNT",
                  "WB_VRAM_TIER_ONLY_CUSTOM", "WB_VRAM_TIER_STATUS", "WB_VRAM_TIER_STATE",
                  "WB_VRAM_TIER_REPORT", "WB_VRAM_TIER_LEARN", "WB_VRAM_TIER_DISCOVERED",
                  "WB_VRAM_TIER_TARGETS",
                  "WB_VRAM_TIER_ACTIVE_HOLD_SEC", "WB_VRAM_TIER_DEMOTE_HOLD_SEC"):
            os.environ.pop(k, None)
        if self._prev_swap is None:
            os.environ.pop("WB_VRAM_TIER_SWAP_USED_MIB", None)
        else:
            os.environ["WB_VRAM_TIER_SWAP_USED_MIB"] = self._prev_swap
        shutil.rmtree(self.root, ignore_errors=True)

    def _status(self, quota, used):
        with open(os.environ["WB_VRAM_TIER_STATUS"], "w", encoding="utf-8") as f:
            json.dump({"daemon": True, "enabled": True, "mounted": True,
                       "quota_mib": quota, "used_mib": used, "hard_limit_mib": quota,
                       "updated": time.time(), "heartbeat": time.time()}, f)

    def _tier(self):
        return load("wb_vt_bhw_%d" % int(time.time() * 1e6), ".ram_vram_tier.py")

    def _profile(self, mib, newest, realtime=False, vram_fit=1.0):
        b = int(mib * 1048576)
        return {"total_bytes": b, "sampled": False, "vram_fit": vram_fit,
                "realtime": realtime, "newest_mtime": newest, "groups": {"other": b}}

    def _empty_social(self):
        return {"candidates": 0, "placed": 0, "demand_mib": 0.0,
                "actions": [], "errors": [], "skipped": []}

    def _vram_build_entry(self, t, key, mib, newest):
        phys = os.path.join(self.home, key)
        target = t._target_for(key, "vram")
        os.makedirs(target, exist_ok=True)
        os.makedirs(os.path.dirname(phys), exist_ok=True)
        fp = os.path.join(target, "chunk.bin")
        with open(fp, "wb") as f:
            f.write(b"build-data")
        os.utime(fp, (newest, newest))
        os.utime(target, (newest, newest))
        os.symlink(target, phys)
        ent = {"path": phys, "category": "自动发现·冷构建单元", "tier": "vram",
               "bytes": int(mib * 1048576), "auto": True,
               "last_used": time.time() - 7200, "target": target}
        with open(t.state_path(), "w", encoding="utf-8") as f:
            json.dump({"entries": {key: ent}}, f)
        return phys, target

    def test_b1_legacy_vram_build_restored_to_disk_file_level(self):
        """B1：旧版整目录进显存的构建单元迁回物理盘（数据保留），改由文件级差异化承接热写。"""
        t = self._tier()
        now = time.time()
        phys, _ = self._vram_build_entry(t, "build_big", 495.0, now - 7200)
        with mock.patch.object(t, "social_enforce", return_value=self._empty_social()), \
             mock.patch.object(t, "candidate_entries", return_value=[]), \
             mock.patch.object(t, "reclaim_vram_orphans", return_value=[]), \
             mock.patch.object(t, "_path_open_busy", return_value=False), \
             mock.patch.object(t, "analyze_dir",
                               return_value=self._profile(495.0, now - 7200)):
            rep = t.enforce(now=now)
        self.assertIn(("build_big", "legacy->disk", "restore"), rep["actions"])
        self.assertFalse(os.path.islink(phys))
        self.assertEqual(open(os.path.join(phys, "chunk.bin"), "rb").read(), b"build-data")
        st = json.load(open(t.state_path(), encoding="utf-8"))
        self.assertEqual(st["entries"]["build_big"]["tier"], "disk")
        self.assertEqual(st["entries"]["build_big"]["status"], "file_level_demoted")

    def test_b2_busy_legacy_build_kept_in_vram_no_ssd_write(self):
        """B2：编译占用中（有打开句柄）的旧版构建单元暂留显存，不整目录回写 SSD，空闲后再迁。"""
        t = self._tier()
        now = time.time()
        phys, _ = self._vram_build_entry(t, "build_hot", 2000.0, now)
        restore_calls = []
        with mock.patch.object(t, "social_enforce", return_value=self._empty_social()), \
             mock.patch.object(t, "candidate_entries", return_value=[]), \
             mock.patch.object(t, "reclaim_vram_orphans", return_value=[]), \
             mock.patch.object(t, "_path_open_busy", return_value=True), \
             mock.patch.object(t, "_restore_to_physical",
                               side_effect=lambda *a, **k: restore_calls.append(a) or True), \
             mock.patch.object(t, "analyze_dir",
                               return_value=self._profile(2000.0, now)):
            rep = t.enforce(now=now)
        self.assertEqual(restore_calls, [], "编译占用中禁止整目录回写物理盘")
        self.assertTrue(os.path.islink(phys))
        st = json.load(open(t.state_path(), encoding="utf-8"))
        self.assertEqual(st["entries"]["build_hot"]["tier"], "vram")
        self.assertEqual(st["entries"]["build_hot"]["status"], "legacy_build_busy")

    def test_b3_build_dir_never_whole_dir_migrated(self):
        """B3：构建目录不再整目录迁入显存/内存盘，无论新旧都记为 file_level 交由文件级差异化。"""
        t = self._tier()
        now = time.time()
        bp = os.path.join(self.home, "build_unit")
        os.makedirs(bp, exist_ok=True)
        with open(os.path.join(bp, "chunk.bin"), "wb") as f:
            f.write(b"x" * 1024)
        mig = []
        ent = {"key": "auto_build_mt", "category": "自动发现·冷构建单元", "path": bp, "auto": True}
        with mock.patch.object(t, "social_enforce", return_value=self._empty_social()), \
             mock.patch.object(t, "candidate_entries", return_value=[ent]), \
             mock.patch.object(t, "reclaim_vram_orphans", return_value=[]), \
             mock.patch.object(t, "analyze_dir", return_value=self._profile(1.0, now - 7200)), \
             mock.patch.object(t, "_migrate_real_to",
                               side_effect=lambda *a, **k: mig.append(a) or (True, "ok")):
            t.enforce(now=now)
        self.assertEqual(mig, [], "构建目录不整目录搬运")
        self.assertFalse(os.path.islink(bp))
        st = json.load(open(t.state_path(), encoding="utf-8"))
        self.assertEqual(st["entries"]["auto_build_mt"]["tier"], "disk")
        self.assertEqual(st["entries"]["auto_build_mt"]["status"], "file_level")
        self.assertIn("文件级差异化", st["entries"]["auto_build_mt"].get("reason", ""))

    def test_b4_legacy_build_stays_file_level_no_repromote(self):
        """B4：即便旧状态标记 last_demoted/disk，构建目录也保持 file_level，不再整目录升层搬运。"""
        t = self._tier()
        now = time.time()
        bp = os.path.join(self.home, "build_demoted")
        os.makedirs(bp, exist_ok=True)
        with open(os.path.join(bp, "chunk.bin"), "wb") as f:
            f.write(b"y" * 1024)
        old = now - 7200
        for root, _, fns in os.walk(bp):
            for fn in fns:
                os.utime(os.path.join(root, fn), (old, old))
            os.utime(root, (old, old))
        ent_state = {"path": bp, "category": "自动发现·冷构建单元", "tier": "disk",
                     "bytes": 1024, "auto": True, "last_demoted": now - 60}
        with open(t.state_path(), "w", encoding="utf-8") as f:
            json.dump({"entries": {"auto_build_cd": ent_state}}, f)
        ent = {"key": "auto_build_cd", "category": "自动发现·冷构建单元", "path": bp, "auto": True}
        mig = []
        with mock.patch.object(t, "social_enforce", return_value=self._empty_social()), \
             mock.patch.object(t, "candidate_entries", return_value=[ent]), \
             mock.patch.object(t, "reclaim_vram_orphans", return_value=[]), \
             mock.patch.object(t, "analyze_dir", return_value=self._profile(0.1, old)), \
             mock.patch.object(t, "_migrate_real_to",
                               side_effect=lambda *a, **k: mig.append(a) or (True, "ok")):
            t.enforce(now=now)
        self.assertEqual(mig, [], "构建目录不整目录搬运")
        st = json.load(open(t.state_path(), encoding="utf-8"))
        self.assertEqual(st["entries"]["auto_build_cd"]["tier"], "disk")
        self.assertEqual(st["entries"]["auto_build_cd"]["status"], "file_level")

    def test_b5_cleanup_backups_removes_duplicate_and_recovers_missing(self):
        """B5：主路径可用时删除 .wb_tier_bak 重复副本；主路径缺失时从备份回滚恢复并清理条目。"""
        t = self._tier()
        parent = os.path.join(self.home, "cache_root")
        os.makedirs(parent, exist_ok=True)
        base1 = os.path.join(parent, "unit_a")
        os.makedirs(base1, exist_ok=True)
        with open(os.path.join(base1, "f"), "w") as f:
            f.write("new")
        bak1 = base1 + ".wb_tier_bak"
        os.makedirs(bak1, exist_ok=True)
        with open(os.path.join(bak1, "f"), "w") as f:
            f.write("old")
        base2 = os.path.join(parent, "unit_b")
        bak2 = base2 + ".wb_tier_bak"
        os.makedirs(bak2, exist_ok=True)
        with open(os.path.join(bak2, "g"), "w") as f:
            f.write("recover-me")
        st = {"entries": {
            "k1": {"path": base1},
            "k2": {"path": bak1},
            "k3": {"path": bak2},
        }}
        dry = t.cleanup_tier_backups(st, dry_run=True)
        self.assertTrue(os.path.isdir(bak1) and os.path.isdir(bak2), "dry-run 不得删除")
        self.assertIn(bak1, dry["removed"])
        res = t.cleanup_tier_backups(st, dry_run=False)
        self.assertIn(bak1, res["removed"])
        self.assertFalse(os.path.lexists(bak1), "主路径可用时应清理重复备份")
        self.assertEqual(open(os.path.join(base1, "f")).read(), "new")
        self.assertFalse(os.path.lexists(bak2), "主路径缺失时应回滚恢复")
        self.assertEqual(open(os.path.join(base2, "g")).read(), "recover-me")
        self.assertIn("k2", res["pruned_entries"])
        self.assertIn("k3", res["pruned_entries"])
        self.assertIn("k1", st["entries"])
        self.assertNotIn("k2", st["entries"])
        self.assertNotIn("k3", st["entries"])

    def test_b6_backup_paths_excluded_from_candidates_and_numbered_suffix(self):
        """B6：配置与发现候选排除 .wb_tier_bak/.wb_tier_bak.1 等备份路径。"""
        t = self._tier()
        normal = os.path.join(self.home, "normal_cache")
        os.makedirs(normal, exist_ok=True)
        bak = os.path.join(self.home, "x.wb_tier_bak")
        os.makedirs(bak, exist_ok=True)
        with open(os.path.join(self.state, "vram_tier_targets.json"), "w", encoding="utf-8") as f:
            json.dump({"targets": [
                {"key": "ok", "path": normal, "category": "缓存"},
                {"key": "bak", "path": bak, "category": "缓存"},
                {"key": "bak1", "path": normal + ".wb_tier_bak.1", "category": "缓存"},
            ]}, f)
        cands = t.candidate_entries()
        keys = [c["key"] for c in cands]
        self.assertIn("ok", keys)
        self.assertNotIn("bak", keys)
        self.assertNotIn("bak1", keys)
        self.assertTrue(t._is_backup_path("/x/y.wb_tier_bak.1"))
        self.assertTrue(t._is_backup_path("/x/y.wb_tier_restore"))
        self.assertFalse(t._is_backup_path("/x/y/zbak"))
        self.assertEqual(t._backup_base("/x/y.wb_tier_bak.1"), "/x/y")


if __name__ == "__main__":
    unittest.main(verbosity=2)
