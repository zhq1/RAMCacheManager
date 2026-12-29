#!/usr/bin/env python3
"""自学习缓存分层 + 物理内存退避测试（L01-L16，全部隔离到临时目录）。
运行: python3 -B Engine/.test_ram_learn.py
"""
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
LEARN_PY = os.path.join(HERE, ".ram_learn.py")
ENGINE = os.path.join(ROOT, "Scripts", "chrome_ram_disk.sh")
ENTRY = os.path.join(ROOT, "Scripts", "内存盘.command")


def load_mod():
    spec = importlib.util.spec_from_file_location("wb_ram_learn_test", LEARN_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class TestLearnContracts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = load_mod()

    def test_l01_read_static_features(self):
        m = self.m
        for rel in ("wxid_a/msg/attach/avatar.jpg", "nt_qq_1/nt_data/emoji/e.png",
                    "wxid_a/cache/HttpResource.dat", "Default/icon.png",
                    "wxid_a/profile/head_image_1.jpg", "emoji/sticker.webp"):
            with self.subTest(rel=rel):
                self.assertEqual(m.classify(rel), "read_static", rel)

    def test_l02_write_media_and_cache_features(self):
        m = self.m
        for rel in ("wxid_a/msg/attach/2026-12/img.jpg", "wxid_a/msg/video/a.mp4",
                    "nt_qq_1/nt_data/Pic/2026-12/p.jpg", "nt_qq_1/nt_data/Video/v.mp4"):
            with self.subTest(rel=rel):
                self.assertEqual(m.classify(rel), "write_media", rel)
        for rel in ("Default/Default/Cache/data_0", "Default/Default/Code Cache/x",
                    "Dev/go-build/a", "CleanUp/Caches/Cache.db", "qq/log/a.log",
                    "wxid_a/temp/a.tmp"):
            with self.subTest(rel=rel):
                self.assertEqual(m.classify(rel), "write_cache", rel)

    def test_l03_protected_never_evictable(self):
        m = self.m
        for rel in ("Default/Default/Cookies", "Default/Default/Local Storage/a",
                    "CleanUp/records/disk-activity.json", "CleanUp/HTTPStorages/a",
                    "wxid_a/db_storage/message.db", "wxid_a/favorite/f.db",
                    "wxid_a/config/xlab", "CleanUp/Menu/history.json"):
            with self.subTest(rel=rel):
                self.assertTrue(m.is_protected(rel), rel)
                self.assertFalse(m.evictable(rel), rel)
        self.assertFalse(m.evictable("wxid_a/msg/attach/2026-12/img.jpg"), "聊天图片永不自动删")
        self.assertFalse(m.evictable("wxid_a/msg/video/a.mp4"), "聊天视频永不自动删")
        self.assertTrue(m.evictable("Default/Default/Cache/data_0"))
        self.assertTrue(m.evictable("CleanUp/Caches/Cache.db"))

    def test_l04_observe_write_read_bytes(self):
        m = self.m
        prev = {"shared": {"a/Cache/w1": (100, 100, 100),
                           "a/Cache/r1": (200, 100, 100),
                           "a/Cache/d1": (300, 100, 100)}}
        cur = {"shared": {"a/Cache/w1": (150, 200, 200),      # mtime 变化 = 写
                          "a/Cache/r1": (200, 100, 150),      # 仅 atime 变化 = 读
                          "a/Cache/w2": (50, 200, 200)}}       # 新增 = 写
        d = m.observe(cur, prev)
        c = d["shared:write_cache"]
        self.assertEqual(c["writes"], 2)
        self.assertEqual(c["reads"], 1)
        self.assertEqual(c["bytes"], 150 + 50 + 200)

    def test_l05_decide_warming_demote_grow(self):
        m = self.m
        backoff = {"level": "NORMAL"}
        st = {"samples": 1, "write_ewma": 0.0, "read_ewma": 100.0, "bytes_ewma": 0}
        self.assertEqual(m.decide(st, "wechat-beta:read_static", backoff), "warming")
        st["samples"] = 3
        self.assertEqual(m.decide(st, "wechat-beta:read_static", backoff), "demote")
        st2 = {"samples": 5, "write_ewma": 4.0, "read_ewma": 0.0, "bytes_ewma": 600000}
        self.assertEqual(m.decide(st2, "qq:write_media", backoff), "grow")
        self.assertEqual(m.decide(st2, "shared:write_cache", backoff), "grow+evict")
        st3 = {"samples": 5, "write_ewma": 0.0, "read_ewma": 0.0, "bytes_ewma": 0}
        self.assertEqual(m.decide(st3, "shared:write_cache", backoff), "keep")

    def test_l06_backoff_blocks_expansion(self):
        m = self.m
        st = {"samples": 5, "write_ewma": 4.0, "read_ewma": 0.0, "bytes_ewma": 600000}
        for level in ("CAUTION", "PRESSURE", "CRITICAL"):
            self.assertEqual(m.decide(st, "qq:write_media", {"level": level}), "backoff", level)

    def test_l10_backoff_levels_and_monotonic_budget(self):
        m = self.m
        vols = [{"path": "/Volumes/RAMcache", "size_mib": 128, "used_mib": 0, "shared": True}]
        # A 组：可用内存递减，预算单调不增（阈值按 16GiB 物理内存比例：25%/12%/6%）
        cases = [
            ("NORMAL", 10000, 1, 0, 2621),
            ("CAUTION", 4000, 1, 0, 1488),
            ("PRESSURE", 1900, 1, 0, 438),
            ("CRITICAL", 900, 1, 0, 0),
        ]
        prev_budget = 10 ** 9
        for level, avail, pressure, swap, budget in cases:
            mem = {"ok": True, "phys_mib": 16384, "avail_mib": avail,
                   "pressure": pressure, "swap_used_mib": swap}
            b = m.backoff_decision(mem, vols)
            with self.subTest(case=(level, avail, pressure, swap)):
                self.assertEqual(b["level"], level, b)
                self.assertEqual(b["budget_mib"], budget, b)
                self.assertLessEqual(b["budget_mib"], prev_budget)
            prev_budget = b["budget_mib"]
        # B 组：系统压力等级独立触发退避
        for level, pressure, budget in (("PRESSURE", 2, 1310), ("CRITICAL", 3, 0)):
            b = m.backoff_decision({"ok": True, "phys_mib": 16384, "avail_mib": 10000,
                                    "pressure": pressure, "swap_used_mib": 0}, vols)
            self.assertEqual(b["level"], level, b)
            self.assertEqual(b["budget_mib"], budget, b)
        swap_b = m.backoff_decision({"ok": True, "phys_mib": 16384, "avail_mib": 10000,
                                     "pressure": 1, "swap_used_mib": 2048}, vols)
        self.assertEqual(swap_b["level"], "CAUTION", "swap 高触发退避")
        self.assertEqual(swap_b["budget_mib"], 1834)
        # C 组：全部内存卷容量超过预算分级退避（按最坏预占容量保守口径）
        for size, level in ((2700, "CAUTION"), (3300, "PRESSURE"), (5300, "CRITICAL")):
            v = [{"path": "/Volumes/RAMcache", "size_mib": size,
                  "used_mib": 100, "shared": True}]
            b = m.backoff_decision({"ok": True, "phys_mib": 16384, "avail_mib": 10000,
                                    "pressure": 1, "swap_used_mib": 0}, v)
            self.assertEqual(b["level"], level, (size, b))
            self.assertEqual(b["total_ram_disk_mib"], size)

    def test_l10b_capacity_over_budget_low_usage_stays_normal(self):
        m = self.m
        vols = [{"path": "/Volumes/RAMcache", "size_mib": 384, "used_mib": 217, "shared": True},
                {"path": "/u/qq/.wx_ramdisk", "size_mib": 896, "used_mib": 673, "shared": False},
                {"path": "/u/wx/.wx_ramdisk", "size_mib": 192, "used_mib": 20, "shared": False},
                {"path": "/u/wy/.wx_ramdisk", "size_mib": 192, "used_mib": 58, "shared": False},
                {"path": "/u/wz/.wx_ramdisk", "size_mib": 192, "used_mib": 12, "shared": False},
                {"path": "/u/wo/.wx_ramdisk", "size_mib": 192, "used_mib": 4, "shared": False}]
        mem = {"ok": True, "phys_mib": 16384, "avail_mib": 4700,
               "pressure": 1, "swap_used_mib": 687}
        b = m.backoff_decision(mem, vols)
        self.assertEqual(b["level"], "CAUTION", "容量 2048MiB 略超预算 1838MiB：注意而非误报紧张")
        self.assertEqual(b["total_ram_disk_mib"], 2048)
        self.assertEqual(b["used_ram_disk_mib"], 984)
        self.assertEqual(b["shared_cap_mib"], 1838 - 1664, "预算仅剩 174MiB 扩容余量")
        self.assertEqual(m.learned_boost_mib(
            {"classes": {"shared:write_cache": {"decision": "grow+evict", "bytes_ewma": 2 * 1048576}}},
            {"level": "CAUTION", "shared_cap_mib": 0}), 0, "退避期不得学习扩容")
        # 可用内存充裕时预算 2621MiB > 总容量 2048MiB → NORMAL 且共享卷有扩容余量
        b2 = m.backoff_decision({**mem, "avail_mib": 10000}, vols)
        self.assertEqual(b2["level"], "NORMAL", b2)
        self.assertEqual(b2["shared_cap_mib"], 2621 - 1664)

    def test_l11_fail_safe_when_memory_unreadable(self):
        m = self.m
        b = m.backoff_decision({"ok": False, "avail_mib": 0, "phys_mib": 0,
                                "pressure": 3, "swap_used_mib": 0}, [])
        self.assertEqual(b["level"], "CRITICAL")
        self.assertEqual(b["budget_mib"], 0)
        self.assertEqual(b["shared_cap_mib"], 0)

    def test_l12_shared_cap_deducts_other_volumes(self):
        m = self.m
        vols = [{"path": "/Volumes/RAMcache", "size_mib": 384, "shared": True},
                {"path": "/u/qq/.wx_ramdisk", "size_mib": 896, "shared": False},
                {"path": "/u/wx/.wx_ramdisk", "size_mib": 192, "shared": False}]
        mem = {"ok": True, "phys_mib": 16384, "avail_mib": 10000,
               "pressure": 1, "swap_used_mib": 0}
        b = m.backoff_decision(mem, vols)
        self.assertEqual(b["total_ram_disk_mib"], 1472)
        self.assertEqual(b["other_volume_mib"], 1088)
        self.assertEqual(b["shared_cap_mib"], b["budget_mib"] - 1088)

    def test_l14_wiring_contracts(self):
        social = read("Engine/.ram_social.py")
        self.assertNotIn('"-o", "noatime"', social)
        self.assertIn("def backoff_guard():", social)
        self.assertIn("backoff_guard()", social)
        apps = read("Engine/.ram_apps.py")
        self.assertIn("def learn_tick():", apps)
        self.assertIn("learn_tick()", apps)
        engine = read("Scripts/chrome_ram_disk.sh")
        self.assertIn("read_learn()", engine)
        self.assertIn("LEARN_STATE=", engine)
        self.assertIn("learn_boost_mib=", engine)
        self.assertIn("backoff_cap_mib=", engine)
        self.assertIn('[ "$BACKOFF_LEVEL" != "NORMAL" ] && [ "$BACKOFF_LEVEL" != "CRITICAL" ]', engine)
        self.assertIn('[ "$LEARN_READ" = "1" ] && [ "$BACKOFF_LEVEL" = "NORMAL" ] && [ "$LEARN_CAP_MIB" -le 0 ]', engine)
        entry = read("Scripts/内存盘.command")
        for token in ("cmd_learn()", "learn status", "learn plan", "learn run",
                      "learn backoff", "learn reset", 'learn)                shift; cmd_learn "$@" ;;'):
            self.assertIn(token, entry)

    def test_l15_hud_learn_metrics(self):
        spec = importlib.util.spec_from_file_location("wb_hud_learn_test", os.path.join(HERE, ".ram_hud.py"))
        hud = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hud)
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "ram_learn.state")
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"backoff": {"level": "PRESSURE", "budget_mib": 512,
                                       "total_ram_disk_mib": 2048},
                           "learn_boost_mib": 128,
                           "actions": {"demoted_files": 3, "evicted_files": 7}}, f)
            old = hud.STATE_FILE
            try:
                hud.STATE_FILE = os.path.join(d, "chrome_ram_disk.state")
                s = hud.learn_status()
                self.assertEqual(s["ram_backoff_level"], "PRESSURE")
                self.assertEqual(s["ram_budget_mib"], 512)
                self.assertEqual(s["learn_demoted_files"], 3)
                self.assertIn("内存退避:PRESSURE", hud.format_text({**s, "ram_mounted": True,
                    "ram_total_mib": 128, "ram_avail_mib": 64, "cache_mib": 2,
                    "disk_avail_mib": 30000, "mem_avail_mib": 4096}))
            finally:
                hud.STATE_FILE = old


class TestLearnBehavior(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = self.tmp.name
        self.m = load_mod()
        m = self.m
        m.STATE = os.path.join(base, "ram_learn.state")
        m.SNAP = os.path.join(base, "ram_learn.snap.json")
        m.LOG = os.path.join(base, "ram_learn.log")
        m.DISK_ROOT = os.path.join(base, "disk_cache")
        m.MNT = os.path.join(base, "ram")
        m.build_scopes = lambda: [{
            "key": "shared", "kind": "shared", "ram_root": m.MNT,
            "watch": [os.path.join(m.MNT, "Default/Default/Cache")],
            "demote_root": os.path.join(m.DISK_ROOT, "shared"),
        }]
        m.mem_metrics = lambda: {"ok": True, "phys_mib": 16384, "avail_mib": 10000,
                                 "pressure": 1, "swap_used_mib": 0}
        m.ram_volumes = lambda: [{"path": m.MNT, "size_mib": 384, "shared": True}]
        self.cache = os.path.join(m.MNT, "Default/Default/Cache")
        os.makedirs(self.cache)
        self.avatar = os.path.join(self.cache, "avatar_1.jpg")
        self.img = os.path.join(self.cache, "msg_attach_img.jpg")
        self.old_cache = os.path.join(self.cache, "data_old")
        for p, body in ((self.avatar, b"AVATAR"), (self.img, b"IMAGE"),
                        (self.old_cache, b"OLD")):
            with open(p, "wb") as f:
                f.write(body)
        past = time.time() - 72 * 3600
        os.utime(self.old_cache, (past, past))

    def tearDown(self):
        self.tmp.cleanup()

    def test_l07_demote_relative_symlink_and_idempotent(self):
        m = self.m
        sc = m.build_scopes()[0]
        rel = "Default/Default/Cache/avatar_1.jpg"
        sz = m.demote_file(self.avatar, sc["demote_root"], rel)
        self.assertEqual(sz, 6)
        self.assertTrue(os.path.islink(self.avatar))
        self.assertFalse(os.path.isabs(os.readlink(self.avatar)))
        self.assertEqual(os.path.realpath(self.avatar),
                         os.path.realpath(os.path.join(sc["demote_root"], rel)))
        with open(self.avatar, "rb") as f:
            self.assertEqual(f.read(), b"AVATAR")
        self.assertEqual(m.demote_file(self.avatar, sc["demote_root"], rel), 0)

    def test_l08_demote_conflict_and_disk_full_keep_original(self):
        m = self.m
        sc = m.build_scopes()[0]
        rel = "Default/Default/Cache/avatar_1.jpg"
        target = os.path.join(sc["demote_root"], rel)
        os.makedirs(os.path.dirname(target))
        with open(target, "wb") as f:
            f.write(b"OTHER")
        self.assertEqual(m.demote_file(self.avatar, sc["demote_root"], rel), 0)
        self.assertTrue(os.path.isfile(self.avatar))
        with open(target, "rb") as f:
            self.assertEqual(f.read(), b"OTHER")
        os.unlink(target)
        orig = m.shutil.disk_usage
        try:
            m.shutil.disk_usage = lambda p: type("U", (), {"free": 0})()
            self.assertEqual(m.demote_file(self.avatar, sc["demote_root"], rel), 0)
            self.assertTrue(os.path.isfile(self.avatar))
        finally:
            m.shutil.disk_usage = orig

    def test_l09_apply_demote_read_hot_evict_cache_only(self):
        m = self.m
        sc = m.build_scopes()[0]
        state = {"classes": {
            "shared:read_static": {"decision": "demote"},
            "shared:write_cache": {"decision": "grow+evict"},
            "shared:write_media": {"decision": "grow"},
        }, "disk_only": {}}
        backoff = {"level": "NORMAL"}
        a = m.apply_actions(state, [sc], backoff)
        self.assertEqual(a["demoted_files"], 1, "avatar 下沉")
        self.assertFalse(os.path.islink(self.img), "聊天图片不下沉")
        self.assertFalse(os.path.exists(self.old_cache), "过期可再生缓存清理")
        self.assertTrue(os.path.exists(self.img), "聊天图片永不自动删")
        self.assertTrue(os.path.islink(self.avatar))
        self.assertIn("shared:read_static", state["disk_only"])
        # 冷却期内新出现的头像类文件也自动下沉
        avatar2 = os.path.join(self.cache, "avatar_2.jpg")
        with open(avatar2, "wb") as f:
            f.write(b"AVATAR2")
        a2 = m.apply_actions(state, [sc], backoff)
        self.assertEqual(a2["demoted_files"], 1)
        self.assertTrue(os.path.islink(avatar2))
        # 压力期 TTL 缩短为 1h：超过 1h 的缓存被清理，刚写入的缓存保留
        recent = os.path.join(self.cache, "data_recent")
        with open(recent, "wb") as f:
            f.write(b"RECENT")
        old2 = os.path.join(self.cache, "data_two_hours")
        with open(old2, "wb") as f:
            f.write(b"OLD2")
        past2 = time.time() - 2 * 3600
        os.utime(old2, (past2, past2))
        fresh = os.path.join(self.cache, "data_fresh")
        with open(fresh, "wb") as f:
            f.write(b"FRESH")
        a3 = m.apply_actions(state, [sc], {"level": "PRESSURE"})
        self.assertGreaterEqual(a3["evicted_files"], 1)
        self.assertFalse(os.path.exists(old2), "压力期超过 1h TTL 的缓存应清理")
        self.assertTrue(os.path.exists(recent), "刚写入的缓存不得在压力期被立即删除")
        self.assertTrue(os.path.exists(fresh), "10 分钟内仍在写的缓存必须保留")
        self.assertTrue(os.path.exists(self.img), "CRITICAL/PRESSURE 也不删媒体")

    def test_l22_pressure_never_force_demotes_read_static(self):
        m = self.m
        icon_dir = os.path.join(m.MNT, "Default/Default/Cache/Icon")
        os.makedirs(icon_dir)
        old_icon = os.path.join(icon_dir, "old_icon.png")
        new_icon = os.path.join(icon_dir, "new_icon.png")
        for p in (old_icon, new_icon):
            with open(p, "wb") as f:
                f.write(b"ICON")
        past = time.time() - 2 * 3600
        os.utime(old_icon, (past, past))
        sc = {"key": "shared", "kind": "shared", "ram_root": m.MNT,
              "watch": [os.path.join(m.MNT, "Default/Default/Cache")],
              "demote_root": os.path.join(m.DISK_ROOT, "shared")}
        state = {"classes": {}, "disk_only": {}, "disk_only_dirs": {}}
        acts = m.apply_actions(state, [sc], {"level": "PRESSURE"})
        self.assertEqual(acts["demoted_files"], 0,
                         "ram:// 预分配不因移文件释放，压力期不得强制下沉读静态文件")
        self.assertFalse(os.path.islink(old_icon))
        self.assertTrue(os.path.isfile(old_icon))
        self.assertTrue(os.path.isfile(new_icon))
        # 压力期只按 1h TTL 清理可再生缓存（且保留最近 10 分钟）
        cache_dir = os.path.join(m.MNT, "Default/Default/Cache")
        old_cache = os.path.join(cache_dir, "data_3h")
        with open(old_cache, "wb") as f:
            f.write(b"CACHE")
        past3 = time.time() - 3 * 3600
        os.utime(old_cache, (past3, past3))
        state["classes"] = {"shared:write_cache": {"decision": "backoff"}}
        acts2 = m.apply_actions(state, [sc], {"level": "PRESSURE"})
        self.assertGreaterEqual(acts2["evicted_files"], 1)
        self.assertFalse(os.path.exists(old_cache))

    def test_l16_run_once_end_to_end_and_corrupt_state(self):
        m = self.m
        # 首轮仅建快照
        s1 = m.run_once(dry_run=False)
        self.assertEqual(s1["backoff"]["level"], "NORMAL")
        self.assertTrue(os.path.isfile(m.STATE))
        self.assertTrue(os.path.isfile(m.SNAP))
        # 损坏 state/snap 不崩
        with open(m.STATE, "w", encoding="utf-8") as f:
            f.write("{bad json")
        with open(m.SNAP, "w", encoding="utf-8") as f:
            f.write("[]")
        s2 = m.run_once(dry_run=False)
        self.assertEqual(s2["scopes"], ["shared"])
        self.assertEqual(s2["actions"]["demoted_files"], 0)
        # --plan 不写 state
        with open(m.STATE, "rb") as f:
            before = f.read()
        m.run_once(dry_run=True)
        with open(m.STATE, "rb") as f:
            self.assertEqual(f.read(), before)
        # 卷不存在时安全
        import shutil
        shutil.rmtree(m.MNT)
        s3 = m.run_once(dry_run=False)
        self.assertEqual(s3["actions"]["demoted_files"], 0)

    def test_l13_shell_engine_consumes_learn_decisions(self):
        with tempfile.TemporaryDirectory() as d:
            env = os.environ.copy()
            env.update({
                "WB_RAM_MNT": "/nonexistent_ram_plan",
                "WB_RAM_STATE_FILE": os.path.join(d, "state"),
                "WB_RAM_AVAIL_MIB": "10000",
                "WB_RAM_PHYS_MIB": "16384",
                "WB_RAM_PEAK_TOTAL_MIB": "200",
                "WB_RAM_PEAK_OTHER_MIB": "20",
                "WB_RAM_CAPACITY_FLOOR_MIB": "128",  # 与本机状态解耦，固定容量下限
                "WB_RAM_LEARN_STATE": os.path.join(d, "ram_learn.state"),
            })

            def call():
                r = subprocess.run(["bash", ENGINE, "plan"], env=env,
                                   capture_output=True, text=True, timeout=10)
                self.assertEqual(r.returncode, 0, r.stderr)
                return dict(l.split("=", 1) for l in r.stdout.strip().splitlines() if "=" in l)

            o = call()
            self.assertEqual(o["desired_tier_mib"], "204")
            self.assertEqual(o["learn_boost_mib"], "0")
            self.assertEqual(o["backoff_level"], "NORMAL")
            with open(env["WB_RAM_LEARN_STATE"], "w", encoding="utf-8") as f:
                json.dump({"learn_boost_mib": 256, "backoff_cap_mib": 1536,
                           "backoff": {"level": "NORMAL"}}, f)
            o = call()
            self.assertEqual(o["learn_boost_mib"], "256")
            self.assertEqual(o["backoff_cap_mib"], "1536")
            self.assertEqual(int(o["desired_tier_mib"]), 464, "写热学习扩容 +256")
            with open(env["WB_RAM_LEARN_STATE"], "w", encoding="utf-8") as f:
                json.dump({"learn_boost_mib": 256, "backoff_cap_mib": 256,
                           "backoff": {"level": "PRESSURE"}}, f)
            o = call()
            self.assertEqual(o["learn_boost_mib"], "0", "压力期禁止学习扩容")
            self.assertEqual(o["backoff_level"], "PRESSURE")
            self.assertEqual(int(o["desired_tier_mib"]), 204, "共享卷受全局预算上限约束")
            with open(env["WB_RAM_LEARN_STATE"], "w", encoding="utf-8") as f:
                json.dump({"learn_boost_mib": 0, "backoff_cap_mib": 0,
                           "backoff": {"level": "CRITICAL"}}, f)
            o = call()
            self.assertEqual(o["desired_tier_mib"], "0", "CRITICAL 完全回退")
            with open(env["WB_RAM_LEARN_STATE"], "w", encoding="utf-8") as f:
                json.dump({"learn_boost_mib": 256, "backoff_cap_mib": 0,
                           "backoff": {"level": "NORMAL"}}, f)
            o = call()
            self.assertEqual(o["desired_tier_mib"], "0", "NORMAL 但预算余量为 0 时禁止扩档")

    def test_l15_entry_subcommands(self):
        r = subprocess.run([ENTRY, "learn", "backoff"], capture_output=True,
                           text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertIn(d["level"], ("NORMAL", "CAUTION", "PRESSURE", "CRITICAL"))
        r = subprocess.run([ENTRY, "learn", "__unknown__"], capture_output=True,
                           text=True, timeout=30)
        self.assertEqual(r.returncode, 2)
        self.assertIn("未知 learn 子命令", r.stderr)
        r = subprocess.run([ENTRY, "help"], capture_output=True, text=True, timeout=30)
        self.assertIn("learn status", r.stdout)

    def test_l16_daemon_memory_snap_no_periodic_disk_write(self):
        m = self.m
        s1 = m.run_once(dry_run=False, use_memory_snap=True)
        t1 = os.path.getmtime(m.SNAP) if os.path.exists(m.SNAP) else -1
        s2 = m.run_once(dry_run=False, use_memory_snap=True)
        t2 = os.path.getmtime(m.SNAP) if os.path.exists(m.SNAP) else -1
        self.assertEqual(t1, t2, "守护模式不得每轮写 ~1MB 快照到物理盘")
        self.assertFalse(any(v in ("grow", "grow+evict") for v in s2["classes"].values()),
                         "第二轮不应把同一批文件误判为新写入")
        self.assertIn("use_memory_snap=True", read("Engine/.ram_apps.py"))

    def test_l16_learned_boost_normal_only(self):
        m = self.m
        state = {"classes": {"shared:write_cache": {"decision": "grow+evict", "bytes_ewma": 2 * 1048576}}}
        self.assertEqual(m.learned_boost_mib(state, {"level": "NORMAL", "shared_cap_mib": 512}), 4,
                         "2MiB 写热按 1MiB 起自适应档位量化为 4MiB，不再强跳 128MiB")
        self.assertEqual(m.learned_boost_mib(state, {"level": "CAUTION", "shared_cap_mib": 512}), 0)
        self.assertEqual(m.learned_boost_mib(state, {"level": "NORMAL", "shared_cap_mib": 384}), 0,
                         "已到全局预算上限不再扩容")
        self.assertEqual(m.learned_boost_mib(state, {"level": "NORMAL", "shared_cap_mib": 0}), 0,
                         "预算已被其它卷占满时禁止扩容")

    def test_l16b_predict_usage_growth_and_adaptive_boost(self):
        """L16b：占用历史 EWMA 趋势预测与 1MiB 起自适应 boost 量化逐实例覆盖。"""
        m = self.m
        rising = {"history": {"shared": {"recent": [[0, 10], [60, 12], [120, 15], [180, 19]]}}}
        falling = {"history": {"shared": {"recent": [[0, 30], [60, 25], [120, 20], [180, 15]]}}}
        sparse = {"history": {"shared": {"recent": [[0, 10], [60, 12]]}}}
        capped = {"history": {"shared": {"recent": [[i * 60, i * 20] for i in range(8)]}}}
        self.assertGreater(m.predict_usage_growth_mib(rising), 0)
        self.assertEqual(m.predict_usage_growth_mib(falling), 0)
        self.assertEqual(m.predict_usage_growth_mib(sparse), 0)
        self.assertEqual(m.predict_usage_growth_mib(capped), 19.0)
        for need, want in ((0, 0), (0.2, 1), (5, 5), (20, 20), (100, 100), (500, 504)):
            with self.subTest(need=need):
                self.assertEqual(m._adaptive_boost_mib(need), want)

    def test_l17_observe_reads_only_read_static(self):
        m = self.m
        cur = {"shared": {"Default/Default/Cache/avatar_1.jpg": (10, 100, 120),
                          "Default/Default/Cache/msg_attach_img.jpg": (10, 100, 120),
                          "Default/Default/Cache/data_1": (10, 100, 120),
                          "Default/Default/Cache/avatar_new.jpg": (10, 100, 100)}}
        prev = {"shared": {"Default/Default/Cache/avatar_1.jpg": (10, 100, 100),
                           "Default/Default/Cache/msg_attach_img.jpg": (10, 100, 100),
                           "Default/Default/Cache/data_1": (10, 100, 100),
                           "Default/Default/Cache/avatar_new.jpg": (10, 100, 100)}}
        self.assertEqual(m.observe_reads(cur, prev),
                         {"shared": ["Default/Default/Cache/avatar_1.jpg"]})

    def test_l18_dir_level_demote_not_blanket(self):
        m = self.m
        a_dir = os.path.join(m.MNT, "Default/Default/Cache/Avatar")
        b_dir = os.path.join(m.MNT, "Default/Default/Cache/Icon")
        os.makedirs(a_dir)
        os.makedirs(b_dir)
        a1 = os.path.join(a_dir, "head.jpg")
        b1 = os.path.join(b_dir, "app_icon.png")
        for p in (a1, b1):
            with open(p, "wb") as f:
                f.write(b"X")
        sc = {"key": "shared", "kind": "shared", "ram_root": m.MNT,
              "watch": [os.path.join(m.MNT, "Default/Default/Cache")],
              "demote_root": os.path.join(m.DISK_ROOT, "shared")}
        state = {"classes": {"shared:read_static": {"decision": "demote"}},
                 "hot_reads": {"shared": {"Default/Default/Cache/Avatar/head.jpg": time.time() + 999}}}
        acts = m.apply_actions(state, [sc], {"level": "NORMAL"})
        self.assertEqual(acts["demoted_files"], 1)
        self.assertTrue(os.path.islink(a1))
        self.assertFalse(os.path.islink(b1), "未读热目录不得被整类下沉")
        a2 = os.path.join(a_dir, "head2.jpg")
        with open(a2, "wb") as f:
            f.write(b"Y")
        acts2 = m.apply_actions(state, [sc], {"level": "NORMAL"})
        self.assertEqual(acts2["demoted_files"], 1, "已学习目录内新文件继续下沉")
        self.assertTrue(os.path.islink(a2))
        self.assertFalse(os.path.islink(b1))

    def test_l19_backoff_hysteresis_relax_requires_3_rounds(self):
        m = self.m
        with open(m.STATE, "w", encoding="utf-8") as f:
            json.dump({"backoff": {"level": "PRESSURE", "budget_mib": 1000}}, f)
        s1 = m.run_once()
        self.assertEqual(s1["backoff"]["level"], "PRESSURE")
        self.assertEqual(s1["backoff"]["raw_level"], "NORMAL")
        self.assertEqual(s1["backoff"]["shared_cap_mib"], 0)
        self.assertEqual(s1["backoff"]["budget_mib"], 1000)
        s2 = m.run_once()
        self.assertEqual(s2["backoff"]["level"], "PRESSURE")
        s3 = m.run_once()
        self.assertEqual(s3["backoff"]["level"], "NORMAL")
        self.assertNotIn("raw_level", s3["backoff"])

    def test_l20_rebalance_plan_reclaims_social_slack(self):
        m = self.m
        social = m._social_module()
        self.assertIsNotNone(social)
        used = {"wechat-beta": 58, "wechat-alpha": 20, "wechat-bravo": 12,
                "wechat-gamma": 4, "qq": 672}
        roots = [{"key": k, "mount": "/synthetic/" + k,
                  "mib": 896 if k == "qq" else 192} for k in used]
        vols = [{"path": m.MNT, "size_mib": 384, "used_mib": 203, "shared": True}]
        for r in roots:
            vols.append({"path": r["mount"], "size_mib": r["mib"],
                         "used_mib": used[r["key"]], "shared": False})
        orig_social = m._social_module
        social.roots = lambda: roots
        m._social_module = lambda: social
        try:
            plan = m.rebalance_plan(vols)
        finally:
            m._social_module = orig_social
        self.assertEqual(plan["reclaim_mib"], 480)
        by = {os.path.normpath(v["path"]): v for v in plan["volumes"]}
        self.assertEqual(by[os.path.normpath(m.MNT)]["reclaim_mib"], 0)
        for r in roots:
            v = by[os.path.normpath(r["mount"])]
            if r["key"] == "qq":
                self.assertEqual(v["target_mib"], 896)
            else:
                self.assertLess(v["target_mib"], r["mib"])
                self.assertGreaterEqual(v["target_mib"], used[r["key"]] + 32)

    def test_l21_compressor_pressure_shrinks_budget(self):
        m = self.m
        vols = [{"path": "/x", "size_mib": 384, "shared": True}]
        base = {"ok": True, "phys_mib": 16384, "avail_mib": 10000, "pressure": 1,
                "swap_used_mib": 0}
        b0 = m.backoff_decision(base, vols)
        b1 = m.backoff_decision({**base, "compressor_mib": 4096}, vols)
        self.assertEqual(b0["level"], "NORMAL")
        self.assertEqual(b1["budget_mib"], int(b0["budget_mib"] * 0.85))

    def test_l15_entry_learn_rebalance(self):
        r = subprocess.run([ENTRY, "learn", "rebalance"], capture_output=True,
                           text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertIn("reclaim_mib", d)
        self.assertIn("volumes", d)


    def test_l34_heat_split_to_heat_file_not_main_state(self):
        """回归：file_heat(738KB) 拆出主 STATE（生产写内存盘 runtime），SSD 只落 ~35KB 主状态。"""
        m = self.m
        for _ in range(2):
            m.run_once(dry_run=False, use_memory_snap=True)
        hp = m._heat_path()
        self.assertTrue(hp.endswith(".heat.json"), hp)
        self.assertTrue(os.path.isfile(hp), hp)
        with open(m.STATE, encoding="utf-8") as f:
            st = json.load(f)
        self.assertNotIn("file_heat", st, "主 STATE 不应再夹带 738KB file_heat")
        self.assertLess(os.path.getsize(m.STATE), 150 * 1024,
                        "主 STATE 应小于 150KB（原 ~775KB）")
        with open(hp, encoding="utf-8") as f:
            self.assertIsInstance(json.load(f), dict, "heat 文件应为合法 JSON 对象")
        src = read("Engine/.ram_learn.py")
        for token in ("def _heat_path()", "def save_state(", "ram_learn_heat.json",
                      "if save_state(state):", 'state["file_heat"] = _h'):
            self.assertIn(token, src, token)
        # 生产路径规则：STATE 位于 ~/Library/Application Support/RAMCacheManager/logs 且内存盘挂载时写内存盘 runtime
        self.assertIn('os.path.abspath(os.path.dirname(STATE)) == os.path.abspath(log_dir)', src)
        # 第三轮仍正常运行（从 heat 文件合并，无 file_heat 丢失异常）
        s3 = m.run_once(dry_run=False, use_memory_snap=True)
        self.assertIn("backoff", s3)
        self.assertTrue(os.path.isfile(hp))

    def test_l33_state_not_rewritten_when_only_ewma_drifts(self):
        """回归：仅 ewma 变化（决策不变）不得每轮重写 ~800KB ram_learn.state；决策类字段仍参与签名。"""
        m = self.m
        for _ in range(3):
            m.run_once(dry_run=False, use_memory_snap=True)
        self.assertTrue(os.path.isfile(m.STATE))
        with open(m.STATE, encoding="utf-8") as f:
            st = json.load(f)
        for k, v in (st.get("classes") or {}).items():
            if isinstance(v, dict):
                v["write_ewma"] = float(v.get("write_ewma", 0) or 0) + 0.001
                v["read_ewma"] = float(v.get("read_ewma", 0) or 0) + 0.5
        m._dump(m.STATE, st)
        t0 = os.stat(m.STATE).st_mtime_ns
        time.sleep(0.05)
        m.run_once(dry_run=False, use_memory_snap=True)
        self.assertEqual(os.stat(m.STATE).st_mtime_ns, t0,
                         "仅 ewma 漂移不应重写 ~800KB STATE（会放大 SSD 写入）")
        src = read("Engine/.ram_learn.py")
        self.assertIn('"c": {k: v.get("decision") for k, v in sorted(classes.items())}', src)
        self.assertNotIn('"a": acts,', src, "动作计数不得参与写盘签名（evict 每轮变化会触发 60s 落盘 770KB）")
        self.assertIn("STATE_MIN_WRITE_INTERVAL = 1800", src)
        # 写盘签名仅保留低频关键字段：budget/ewma/actions/quota target 不参与
        self.assertNotIn('"bud"', src)
        self.assertNotIn('"boost"', src)
        self.assertNotIn('"cap": state["backoff_cap_mib"]', src)
        self.assertIn('"q": {k: v.get("action") for k, v in sorted(state["quota"]["spaces"].items())}', src)
        # 仅清理动作发生（acts 计数变化）时 STATE 不应重写
        with open(m.STATE, encoding="utf-8") as f:
            before = json.load(f)
        state = m._json(m.STATE, {})
        state["actions"] = {"evicted_files": 99, "demoted_files": 7, "evicted_mib": 1.0, "demoted_mib": 0.0}
        m._dump(m.STATE, state)
        t1 = os.stat(m.STATE).st_mtime_ns
        time.sleep(0.05)
        m.run_once(dry_run=False, use_memory_snap=True)
        self.assertEqual(os.stat(m.STATE).st_mtime_ns, t1,
                         "仅历史 actions 计数不同不应触发整份 STATE 重写")


class TestQuotaLearning(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = self.tmp.name
        self.m = load_mod()
        m = self.m
        m.STATE = os.path.join(self.base, "ram_learn.state")
        m.SNAP = os.path.join(self.base, "ram_learn.snap.json")
        m.LOG = os.path.join(self.base, "ram_learn.log")
        m.MNT = os.path.join(self.base, "ram")
        os.makedirs(m.MNT)

    def tearDown(self):
        self.tmp.cleanup()

    def _stable(self, used, n=8, step=60, start=1000000):
        return {"recent": [[start + i * step, used] for i in range(n)]}

    def test_q01_volume_quota_shrink_streak_grow_backoff(self):
        m = self.m
        sp = {"key": "wechat-gamma", "kind": "social", "path": "/x", "current_mib": 192,
              "used_mib": 4, "step": 32, "floor": 64, "ceiling": 192}
        entry = self._stable(5)
        r1 = m.quota_for_space(sp, entry, {"level": "NORMAL"})
        self.assertEqual(r1["action"], "hold")
        self.assertEqual(r1["target_mib"], 64)
        self.assertEqual(r1["reason"], "缩减待确认 1/3")
        r2 = m.quota_for_space(sp, entry, {"level": "NORMAL"})
        self.assertEqual(r2["action"], "hold")
        r3 = m.quota_for_space(sp, entry, {"level": "NORMAL"})
        self.assertEqual(r3["action"], "shrink")
        self.assertEqual(r3["target_mib"], 64)
        self.assertEqual(r3["reclaim_mib"], 128)
        # 波动大不缩减
        vol = {"recent": [[1000000 + i * 60, 4 if i % 2 else 150] for i in range(8)]}
        sp2 = {"key": "wechat-beta", "kind": "social", "path": "/y", "current_mib": 192,
               "used_mib": 4, "step": 32, "floor": 64, "ceiling": 192}
        rv = m.quota_for_space(sp2, vol, {"level": "NORMAL"})
        self.assertEqual(rv["action"], "keep")
        self.assertFalse(rv["stable"])
        # 接近上限 → 扩容；退避期禁止扩容
        spg = {"key": "qq", "kind": "social", "path": "/q", "current_mib": 192,
               "used_mib": 180, "step": 32, "floor": 64, "ceiling": 512}
        eg = self._stable(180)
        rg = m.quota_for_space(spg, dict(eg), {"level": "NORMAL"})
        self.assertEqual(rg["action"], "grow")
        self.assertEqual(rg["target_mib"], 256)
        rb = m.quota_for_space(spg, dict(eg), {"level": "PRESSURE"})
        self.assertEqual(rb["action"], "hold")
        self.assertIn("退避", rb["reason"])
        # 共享卷：预算余量 0 禁止扩容；目标按 128 步长计算
        sps = {"key": "shared", "kind": "shared", "path": "/s", "current_mib": 384,
               "used_mib": 350, "step": 128, "floor": 128, "ceiling": 0}
        es = self._stable(350)
        rs0 = m.quota_for_space(sps, dict(es), {"level": "NORMAL"})
        self.assertEqual(rs0["action"], "hold")
        self.assertIn("预算", rs0["reason"])
        sps2 = dict(sps, ceiling=512)
        rs1 = m.quota_for_space(sps2, dict(es), {"level": "NORMAL"})
        self.assertEqual(rs1["action"], "grow")
        self.assertEqual(rs1["target_mib"], 512)
        self.assertEqual(m.quota_target_mib(350, 128, 128, 512), 512)

    def test_q02_profile_spaces_and_quota_eviction(self):
        m = self.m
        mnt = m.MNT
        pdir = os.path.join(mnt, "Default/Default")
        old = os.path.join(pdir, "Cache", "old.bin")
        fresh = os.path.join(pdir, "Cache", "fresh.bin")
        cookie = os.path.join(pdir, "Cache", "Cookies", "keep.db")
        code = os.path.join(pdir, "Code Cache", "code.bin")
        defdir = os.path.join(mnt, "Default/def/Cache")
        for p in (old, fresh, cookie, code, os.path.join(defdir, "v.bin")):
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(b"x" * (1024 * 1024))
        past = time.time() - 7200
        os.utime(old, (past, past))
        os.utime(code, (past, past))
        vols = [{"path": mnt, "size_mib": 384, "used_mib": 10, "shared": True}]
        spaces = m.managed_spaces(vols)
        keys = {s["key"] for s in spaces}
        self.assertIn("shared", keys)
        self.assertIn("profile:Default", keys)
        self.assertIn("profile:def", keys)
        by = {s["key"]: s for s in spaces}
        self.assertAlmostEqual(by["profile:Default"]["used_mib"], 4.0, places=1)
        # profile 配额：稳定后由 192 下调至 64
        sp = by["profile:Default"]
        sp["current_mib"] = 192
        h = {"recent": [[1000000 + i * 60, 2.0] for i in range(8)], "last_target": 192}
        r = m.quota_for_space(sp, h, {"level": "NORMAL"})
        self.assertEqual(r["action"], "shrink")
        self.assertEqual(r["target_mib"], 64)
        self.assertEqual(h["last_target"], 64)
        # 超配额清理：仅删最旧可再生缓存，Cookie 与 10 分钟内新文件保留
        state = {"quota": {"spaces": {
            "profile:Default": {"kind": "profile", "path": pdir, "target_mib": 2,
                                "action": "shrink"}}}}
        dry = m.apply_profile_quotas(state, dry_run=True)
        self.assertEqual(dry["deleted_files"], 1, "dry-run 报告计划删除数")
        self.assertTrue(os.path.exists(old), "dry-run 不实际删除")
        res = m.apply_profile_quotas(state, dry_run=False)
        self.assertEqual(res["deleted_files"], 1)
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(fresh), "10 分钟内新缓存不得删除")
        self.assertTrue(os.path.exists(cookie), "Cookie 永不触碰")
        self.assertTrue(os.path.exists(code), "非 Cache 子目录（Code Cache 未超配额）不动")
        self.assertTrue(os.path.exists(os.path.join(defdir, "v.bin")))
        # 非 MNT 路径拒绝
        bad = {"quota": {"spaces": {"profile:x": {"kind": "profile", "path": "/tmp",
                                                   "target_mib": 1}}}}
        self.assertEqual(m.apply_profile_quotas(bad)["deleted_files"], 0)

    def test_q03_quota_plan_records_history_and_cli(self):
        m = self.m
        os.makedirs(os.path.join(m.MNT, "Default/Default/Cache"))
        with open(os.path.join(m.MNT, "Default/Default/Cache/a.bin"), "wb") as f:
            f.write(b"x" * 4096)
        vols = [{"path": m.MNT, "size_mib": 384, "used_mib": 20, "shared": True}]
        state = {}
        q = m.quota_plan(state=state, volumes=vols,
                         backoff={"level": "NORMAL", "shared_cap_mib": 1024}, record=True)
        self.assertIn("history", state)
        self.assertIn("shared", q["spaces"])
        self.assertIn("profile:Default", q["spaces"])
        self.assertEqual(q["spaces"]["shared"]["action"], "warming")
        self.assertEqual(q["spaces"]["shared"]["samples"], 1)
        # 只读模式不记录
        state2 = {}
        m.quota_plan(state=state2, volumes=vols,
                     backoff={"level": "NORMAL", "shared_cap_mib": 1024}, record=False)
        self.assertNotIn("history", state2)
        r = subprocess.run([ENTRY, "learn", "quota"], capture_output=True,
                           text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertIn("spaces", d)
        self.assertIn("reclaim_mib", d)

    def test_q04_engine_consumes_learned_quota(self):
        with tempfile.TemporaryDirectory() as d:
            env = os.environ.copy()
            env.update({
                "WB_RAM_MNT": "/nonexistent_ram_plan",
                "WB_RAM_STATE_FILE": os.path.join(d, "state"),
                "WB_RAM_AVAIL_MIB": "10000",
                "WB_RAM_PHYS_MIB": "16384",
                "WB_RAM_PEAK_TOTAL_MIB": "600",
                "WB_RAM_PEAK_OTHER_MIB": "20",
                "WB_RAM_CAPACITY_FLOOR_MIB": "128",  # 与本机状态解耦
                "WB_RAM_LEARN_STATE": os.path.join(d, "ram_learn.state"),
            })

            def call():
                r = subprocess.run(["bash", ENGINE, "plan"], env=env,
                                   capture_output=True, text=True, timeout=10)
                self.assertEqual(r.returncode, 0, r.stderr)
                return dict(l.split("=", 1) for l in r.stdout.strip().splitlines() if "=" in l)

            with open(env["WB_RAM_LEARN_STATE"], "w", encoding="utf-8") as f:
                json.dump({"learn_boost_mib": 0, "backoff_cap_mib": 1536,
                           "backoff": {"level": "NORMAL"},
                           "quota_shared_action": "shrink",
                           "quota_shared_target_mib": 256}, f)
            o = call()
            self.assertEqual(o["quota_shared_action"], "shrink")
            self.assertEqual(o["quota_shared_target_mib"], "256")
            self.assertEqual(o["desired_tier_mib"], "256", "学习配额缩减覆盖峰值档位")
            with open(env["WB_RAM_LEARN_STATE"], "w", encoding="utf-8") as f:
                json.dump({"learn_boost_mib": 0, "backoff_cap_mib": 1536,
                           "backoff": {"level": "NORMAL"},
                           "quota_shared_action": "grow",
                           "quota_shared_target_mib": 1024}, f)
            env["WB_RAM_PEAK_TOTAL_MIB"] = "200"
            o = call()
            self.assertEqual(o["desired_tier_mib"], "128",
                             "学习配额扩容受真实占用+余量目标约束，未知占用时只保留容量下限")
            with open(env["WB_RAM_LEARN_STATE"], "w", encoding="utf-8") as f:
                json.dump({"learn_boost_mib": 0, "backoff_cap_mib": 1536,
                           "backoff": {"level": "PRESSURE"},
                           "quota_shared_action": "grow",
                           "quota_shared_target_mib": 1024}, f)
            o = call()
            self.assertEqual(o["quota_shared_action"], "hold", "退避期学习配额只允许缩减/保持")
            self.assertEqual(o["desired_tier_mib"], "204",
                             "退避期不得应用学习扩容档位 1024，仅按基础公式 200+1 自适应取整到 204")

    def test_q05_run_once_writes_quota_fields(self):
        m = self.m
        m.build_scopes = lambda: []
        m.mem_metrics = lambda: {"ok": True, "phys_mib": 16384, "avail_mib": 10000,
                                 "pressure": 1, "swap_used_mib": 0}
        m.ram_volumes = lambda: [{"path": m.MNT, "size_mib": 384, "used_mib": 10,
                                  "shared": True}]
        s = m.run_once(dry_run=False)
        self.assertIn("quota", s)
        self.assertIn("quota_reclaim_mib", s)
        st = json.load(open(m.STATE, encoding="utf-8"))
        self.assertIn("quota", st)
        self.assertIn("history", st)
        self.assertEqual(st["quota_shared_action"], "warming")

    def test_q06_self_log_bounded_rotation_utf8_line_boundary(self):
        """学习日志与 apps/social 同类有界截断：未超/超限/UTF-8 行边界逐点覆盖。"""
        m = load_mod()
        m.LOG = os.path.join(tempfile.mkdtemp(prefix="wb-learn-log-"), "self.log")
        m.SELF_LOG_MAX_BYTES = 100
        m.SELF_LOG_KEEP_BYTES = 40
        with open(m.LOG, "wb") as f:
            f.write(b"OLD" * 10)
        self.assertFalse(m.rotate_self_log()["rotated"])
        self.assertEqual(os.path.getsize(m.LOG), 30)
        with open(m.LOG, "wb") as f:
            f.write(b"0123456789" * 10)
        r = m.rotate_self_log()
        self.assertTrue(r["rotated"])
        self.assertEqual(r["kept_bytes"], 40)
        self.assertEqual(open(m.LOG, "rb").read(), b"0123456789" * 4)
        m.SELF_LOG_MAX_BYTES = 200
        m.SELF_LOG_KEEP_BYTES = 179
        lines = ["第一行中文日志内容" * 3, "第二行中文日志内容" * 3, "第三行中文日志内容" * 3]
        with open(m.LOG, "wb") as f:
            f.write(("\n".join(lines) + "\n").encode("utf-8"))
        r2 = m.rotate_self_log()
        self.assertTrue(r2["rotated"])
        self.assertEqual(open(m.LOG, "rb").read().decode("utf-8"), "\n".join(lines[1:]) + "\n")

if __name__ == "__main__":
    unittest.main(verbosity=2)
