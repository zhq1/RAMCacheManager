#!/usr/bin/env python3
"""项目分区、每日读写统计、文件级智能中转、社交媒体自动清理 契约与行为测试。"""
import importlib.util
import json
import os
import subprocess
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEPS = os.path.join(ROOT, "Engine")


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(DEPS, filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class TestProjects(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = self.tmp.name
        self.m = load("wb_test_projects", ".ram_projects.py")
        self.mnt = os.path.join(self.base, "ram")
        os.makedirs(os.path.join(self.mnt, "Default/Default/Cache"))
        os.makedirs(os.path.join(self.mnt, "Default/def/Cache"))
        os.makedirs(os.path.join(self.mnt, "CleanUp/Caches"))
        for rel, n in (("Default/Default/Cache/a.bin", 2048),
                       ("Default/def/Cache/b.bin", 4096),
                       ("CleanUp/Caches/c.bin", 1024)):
            with open(os.path.join(self.mnt, rel), "wb") as f:
                f.write(b"x" * n)
        self.m.MNT = self.mnt
        self.m._quota_state = lambda: {
            "profile:Default": {"target_mib": 192, "current_mib": 256}}
        self.m._io = lambda: type("IO", (), {
            "today_all": staticmethod(lambda: {
                "chrome:Default": {"read_mib": 1.5, "write_mib": 0.25}})})()
        # 社交假模块：QQ 卷含 2 个账号 + 其他；微信单账号卷
        qq_mount = os.path.join(self.base, "qq/.wx_ramdisk")
        wx_mount = os.path.join(self.base, "wx/.wx_ramdisk")
        for d, n in ((os.path.join(qq_mount, "nt_qq_aaaa1111"), 3000),
                     (os.path.join(qq_mount, "nt_qq_bbbb2222"), 2000),
                     (os.path.join(wx_mount, "wxid_test"), 1000)):
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "f.bin"), "wb") as f:
                f.write(b"x" * n)

        class FakeSocial:
            @staticmethod
            def roots():
                return [
                    {"key": "qq", "kind": "qq", "mount": qq_mount},
                    {"key": "wechat-beta", "kind": "wechat", "mount": wx_mount},
                ]

            @staticmethod
            def mounted(p):
                return True

            @staticmethod
            def mounted_stats(p):
                if p == qq_mount:
                    return 10.0, 8.0   # 卷已用 8MiB，账号合计 ~4.9MiB -> 其他/元数据
                return 5.0, 1.0
        self.m._social = lambda: FakeSocial
        # 应用假模块
        app_ram = os.path.join(self.mnt, "Apps/dev_npm")
        empty_ram = os.path.join(self.mnt, "Apps/empty_app")
        go_ram = os.path.join(self.mnt, "Dev/go-build")
        for d in (app_ram, empty_ram, go_ram):
            os.makedirs(d, exist_ok=True)
        with open(os.path.join(app_ram, "n.bin"), "wb") as f:
            f.write(b"x" * 8192)
        with open(os.path.join(go_ram, "g.bin"), "wb") as f:
            f.write(b"x" * 16384)

        class FakeApps:
            TARGETS = [
                {"name": "dev/npm", "key": "dev_npm", "group": "开发缓存",
                 "policy": "cache", "src": "/x/npm", "ram": app_ram, "max_mib": 256},
                {"name": "system/empty", "key": "empty_app", "group": "系统缓存",
                 "policy": "cache", "src": "/x/empty", "ram": empty_ram, "max_mib": 32},
                {"name": "workbuddy/wb", "key": "wb", "group": "WorkBuddy",
                 "policy": "writeback", "src": "/x/wb", "ram": "/x/not_linked",
                 "max_mib": 0},
            ]
            GO_CACHE_RAM = go_ram

            @staticmethod
            def linked(src, ram):
                return ram != "/x/not_linked"
        self.m._apps = lambda: FakeApps
        self.m._ui_data = lambda: type("UI", (), {"TARGET_TITLES": {"dev/npm": "npm 缓存"}})()

    def tearDown(self):
        self.tmp.cleanup()

    def test_p01_projects_enumerates_all_instances(self):
        ps = self.m.projects(include_io=True)
        by = {p["id"]: p for p in ps}
        # Chrome 各身份独立
        self.assertIn("chrome:Default", by)
        self.assertIn("chrome:def", by)
        self.assertEqual(by["chrome:Default"]["title"], "Chrome 本体")
        self.assertEqual(by["chrome:def"]["title"], "Chrome 分身 · def")
        self.assertEqual(by["chrome:Default"]["limit_mib"], 192)
        self.assertAlmostEqual(by["chrome:Default"]["used_mib"], 0.0, places=2)
        self.assertEqual(by["chrome:Default"]["read_mib"], 1.5)
        self.assertEqual(by["chrome:Default"]["write_mib"], 0.25)
        # QQ 容器卷 + 每个账号 + 其他/元数据；微信单账号卷
        self.assertIn("social:qq", by)
        self.assertFalse(by["social:qq"]["leaf"], "含多账号的父卷不参与 IO 统计避免重复计数")
        self.assertIn("social:qq:nt_qq_aaaa1111", by)
        self.assertIn("social:qq:nt_qq_bbbb2222", by)
        self.assertIn("social:qq:_other", by)
        self.assertTrue(by["social:qq:nt_qq_aaaa1111"]["leaf"])
        self.assertAlmostEqual(by["social:qq:_other"]["used_mib"], 8.0 - (3000 + 2000) / 1048576.0,
                               places=1)
        self.assertIn("social:wechat-beta", by)
        self.assertTrue(by["social:wechat-beta"]["leaf"])
        self.assertEqual(by["social:wechat-beta"]["limit_mib"], 5.0)
        # 应用目标：非空显示，空目标隐藏；编译缓存；CleanUp
        self.assertIn("app:dev_npm", by)
        self.assertEqual(by["app:dev_npm"]["title"], "npm 缓存")
        self.assertEqual(by["app:dev_npm"]["limit_mib"], 256)
        self.assertNotIn("app:empty_app", by, "0 文件应用分区不显示")
        self.assertIn("gocache", by)
        self.assertIn("cleanup", by)
        # 全部可打开且路径存在
        for p in ps:
            if p["id"] != "social:qq:_other":
                self.assertTrue(p["openable"], p["id"])
                self.assertTrue(os.path.isdir(p["path"]), p["id"])
        # 分组顺序：Chrome -> QQ/微信 -> 应用 -> 编译 -> 系统 -> CleanUp 软件（独立）
        groups = [p["group"] for p in ps]
        order = {"Chrome 身份": 0, "QQ/微信": 1, "应用": 2, "编译缓存": 3,
                 "系统缓存": 4, "CleanUp 软件": 5}
        self.assertEqual(groups, sorted(groups, key=lambda g: order[g]))

    def test_p02_open_and_cli(self):
        self.assertEqual(self.m.open_project("unknown-id"), 2)
        calls = []
        orig_run = self.m.subprocess.run
        self.m.subprocess.run = lambda cmd, **kw: calls.append(cmd)
        try:
            self.assertEqual(self.m.open_project("chrome:Default"), 0)
        finally:
            self.m.subprocess.run = orig_run
        self.assertEqual(calls[0][0], "/usr/bin/open")
        self.assertEqual(calls[0][1], os.path.join(self.mnt, "Default/Default"))
        env = os.environ.copy()
        env["WB_RAM_MNT"] = self.mnt
        r = subprocess.run(["/usr/bin/python3", "-B",
                            os.path.join(DEPS, ".ram_ui_data.py"), "--projects"],
                           env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertIn("projects", d)
        ids = {p["id"] for p in d["projects"]}
        self.assertIn("chrome:Default", ids)
        self.assertIn("chrome:def", ids)
        self.assertIn("cleanup", ids)

    def test_p25_identity_profiles_excluded_from_projects(self):
        """4 个身份分身缓存目录不进内存盘、不展示在项目分区，防止点击/清理误删。"""
        for prof in ("Ident-zhq", "Ident-哟", "Ident-哟小", "Ident-唐"):
            d = os.path.join(self.mnt, "Default", prof, "Cache")
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "data.bin"), "wb") as f:
                f.write(b"x" * 1024)
        ids = [p["id"] for p in self.m.projects(include_io=False)]
        self.assertIn("chrome:Default", ids)
        self.assertIn("chrome:def", ids)
        for prof in ("Ident-zhq", "Ident-哟", "Ident-哟小", "Ident-唐"):
            with self.subTest(profile=prof):
                self.assertNotIn("chrome:" + prof, ids, "身份分身不得展示到项目分区")


class TestDailyIo(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = self.tmp.name
        self.m = load("wb_test_io", ".ram_io.py")
        self.m.STATE = os.path.join(self.base, "io_stats.json")
        self.m.reset()
        self.p1 = os.path.join(self.base, "p1")
        self.p2 = os.path.join(self.base, "p2")
        os.makedirs(self.p1)
        os.makedirs(self.p2)
        self.projects = [
            {"id": "proj:a", "path": self.p1, "leaf": True},
            {"id": "proj:b", "path": self.p2, "leaf": True},
            {"id": "vol:parent", "path": self.base, "leaf": False},
        ]
        fake = type("P", (), {"projects": staticmethod(
            lambda include_io=False: self.projects)})()
        self.m._projects = lambda: fake
        self.t0 = time.mktime((2026, 12, 23, 10, 0, 0, 0, 0, -1))

    def tearDown(self):
        self.tmp.cleanup()

    def test_p03_daily_read_write_attribution_and_rollover(self):
        m = self.m
        f1 = os.path.join(self.p1, "a.bin")
        f2 = os.path.join(self.p1, "b.bin")
        with open(f1, "wb") as f:
            f.write(b"a" * 1000)
        with open(f2, "wb") as f:
            f.write(b"b" * 500)
        r0 = m.sample(now=self.t0)
        self.assertTrue(r0["baseline"], "首轮仅建基线，不把存量算作写入")
        self.assertEqual(m.today_all(now=self.t0), {})
        # 写：f1 变长；读：f2 仅 atime 前进；新文件计入写
        with open(f1, "wb") as f:
            f.write(b"a" * 1500)
        st2 = os.stat(f2)
        os.utime(f2, (st2.st_atime + 60, st2.st_mtime))
        f3 = os.path.join(self.p1, "c.bin")
        with open(f3, "wb") as f:
            f.write(b"c" * 200)
        os.utime(f3, (st2.st_atime, st2.st_mtime))  # 固定 mtime 避免依赖当前时间
        m.sample(now=self.t0 + 60)
        today = m.today_all(now=self.t0 + 60)
        self.assertIn("proj:a", today)
        self.assertNotIn("proj:b", today)
        self.assertNotIn("vol:parent", today, "父卷不参与统计")
        # f1 1500 写 + f3 200 写 = 1700；f2 读 500
        self.assertEqual(today["proj:a"]["write_mib"], round(1700 / 1048576.0, 2))
        self.assertEqual(today["proj:a"]["read_mib"], round(500 / 1048576.0, 2))
        # 实时速度：本轮 delta / 60s；未变化后清零
        rt = m.rate(now=self.t0 + 60)
        self.assertAlmostEqual(rt["write_mibps"], round(1700 / 60 / 1048576.0, 3), places=3)
        self.assertAlmostEqual(rt["read_mibps"], round(500 / 60 / 1048576.0, 3), places=3)
        # 未变化文件不重复计数
        m.sample(now=self.t0 + 120)
        today2 = m.today_all(now=self.t0 + 120)
        self.assertEqual(today2["proj:a"]["write_mib"], round(1700 / 1048576.0, 2))
        self.assertEqual(m.rate(now=self.t0 + 120), {"read_mibps": 0.0, "write_mibps": 0.0})
        # 另一项目独立归属
        f4 = os.path.join(self.p2, "x.bin")
        with open(f4, "wb") as f:
            f.write(b"x" * 4096)
        m.sample(now=self.t0 + 180)
        today3 = m.today_all(now=self.t0 + 180)
        self.assertEqual(today3["proj:b"]["write_mib"], round(4096 / 1048576.0, 2))
        self.assertEqual(today3["proj:a"]["write_mib"], round(1700 / 1048576.0, 2))
        # 跨天：新的一天单独计数，旧天保留；超过 14 天清理
        next_day = self.t0 + 86400
        with open(f1, "wb") as f:
            f.write(b"a" * 2000)
        m.sample(now=next_day)
        today4 = m.today_all(now=next_day)
        self.assertEqual(today4["proj:a"]["write_mib"], round(2000 / 1048576.0, 2))
        hist = m.history(days=7, now=next_day)
        self.assertIn(time.strftime("%F", time.localtime(self.t0)), hist)
        self.assertIn(time.strftime("%F", time.localtime(next_day)), hist)
        # 状态文件只保存按天聚合（不含逐文件快照）
        with open(m.STATE, encoding="utf-8") as f:
            st = json.load(f)
        self.assertIn("days", st)
        self.assertNotIn("files", st)
        # 15 天后旧天被清理
        far = next_day + 15 * 86400
        m.sample(now=far)
        hist2 = m.history(days=30, now=far)
        self.assertNotIn(time.strftime("%F", time.localtime(self.t0)), hist2)


class TestSmartRelay(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = self.tmp.name
        self.m = load("wb_test_learn_relay", ".ram_learn.py")
        self.m.DISK_ROOT = os.path.join(self.base, "disk")
        self.m.LOG = os.path.join(self.base, "learn.log")
        self.m.mem_metrics = lambda: {"ok": True, "phys_mib": 16384, "avail_mib": 10000,
                                      "pressure": 1, "swap_used_mib": 0}
        self.m.ram_volumes = lambda: []
        self.mount = os.path.join(self.base, "ram")
        self.scope = {
            "key": "wechat-test", "kind": "wechat", "ram_root": self.mount,
            "watch": [os.path.join(self.mount, "wxid_a")],
            "demote_root": os.path.join(self.base, "container", ".wb_disk_cache"),
        }
        self.m.build_scopes = lambda: [self.scope]
        self.media = os.path.join(self.mount, "wxid_a/msg/attach")
        os.makedirs(self.media)

    def tearDown(self):
        self.tmp.cleanup()

    def _mk(self, name, size, age_sec=3600):
        p = os.path.join(self.media, name)
        with open(p, "wb") as f:
            f.write(b"x" * size)
        past = time.time() - age_sec
        os.utime(p, (past, past))
        return p

    def test_p04_file_read_heavy_demotes_to_disk_absolute_symlink(self):
        m = self.m
        big = self._mk("photo_big.jpg", 100 * 1024)
        small = self._mk("tiny.jpg", 1024)
        now = time.time()
        rel_big = "wxid_a/msg/attach/photo_big.jpg"
        rel_small = "wxid_a/msg/attach/tiny.jpg"
        state = {"file_heat": {"wechat-test": {
            rel_big: {"r": 3, "w": 0, "bytes": 100 * 1024, "first": now - 900, "last": now},
            rel_small: {"r": 5, "w": 0, "bytes": 1024, "first": now - 900, "last": now},
        }}}
        acts = m.apply_actions(state, [self.scope], {"level": "NORMAL"})
        self.assertEqual(acts["demoted_files"], 1)
        self.assertEqual(acts["file_demoted_files"], 1)
        self.assertTrue(os.path.islink(big))
        self.assertTrue(os.path.isabs(os.readlink(big)),
                        "容器卷下沉必须用绝对 symlink，断电从 backing 回灌后仍有效")
        self.assertTrue(os.path.isfile(os.path.join(self.scope["demote_root"], rel_big)))
        with open(big, "rb") as f:
            self.assertEqual(f.read(1), b"x")
        self.assertFalse(os.path.islink(small), "小文件不下沉")
        self.assertNotIn(rel_big, state["file_heat"]["wechat-test"])

    def test_p05_file_demote_guards_protected_evictable_pressure_pinned(self):
        m = self.m
        big = self._mk("big.jpg", 100 * 1024)
        cache = self._mk("data_old", 100 * 1024)
        now = time.time()
        rel_big = "wxid_a/msg/attach/big.jpg"
        rel_cache = "wxid_a/msg/attach/data_old"
        heat = {rel_big: {"r": 3, "w": 0, "bytes": 100 * 1024, "first": now - 900, "last": now},
                rel_cache: {"r": 3, "w": 0, "bytes": 100 * 1024, "first": now - 900, "last": now}}
        # 1) 压力期不下沉
        state = {"file_heat": {"wechat-test": dict(heat)}}
        acts = m.apply_actions(state, [self.scope], {"level": "PRESSURE"})
        self.assertEqual(acts["demoted_files"], 0, "压力期不得下沉")
        self.assertFalse(os.path.islink(big))
        # 2) 冷却目录 pin：高频写入后删除的目录固定内存盘，禁止下沉
        state = {"file_heat": {"wechat-test": dict(heat)},
                 "pinned_dirs": {"wechat-test": {
                     "wxid_a/msg/attach": now + 3600}}}
        acts = m.apply_actions(state, [self.scope], {"level": "NORMAL"})
        self.assertEqual(acts["demoted_files"], 0, "pinned 热写目录禁止下沉")
        self.assertEqual(acts["pinned_dirs"], 1)
        self.assertFalse(os.path.islink(big))
        # 3) 10 分钟内新写文件不下沉
        fresh = self._mk("fresh_big.jpg", 100 * 1024, age_sec=60)
        state = {"file_heat": {"wechat-test": {
            "wxid_a/msg/attach/fresh_big.jpg": {"r": 3, "w": 0, "bytes": 100 * 1024,
                                                "first": now - 60, "last": now}}}}
        acts = m.apply_actions(state, [self.scope], {"level": "NORMAL"})
        self.assertEqual(acts["demoted_files"], 0)
        self.assertFalse(os.path.islink(fresh))

    def test_p06_churn_learning_pins_write_delete_dirs(self):
        m = self.m
        prev = {"qq": {"nt_qq_x/nt_data/Pic/a.jpg": (100, 100, 100),
                       "nt_qq_x/nt_data/Pic/b.jpg": (100, 100, 100),
                       "nt_qq_x/nt_data/Emoji/e.png": (50, 100, 100)}}
        cur = {"qq": {"nt_qq_x/nt_data/Pic/c.jpg": (120, 200, 200),
                      "nt_qq_x/nt_data/Pic/d.jpg": (120, 200, 200),
                      "nt_qq_x/nt_data/Emoji/e.png": (50, 100, 100)}}
        oc = m.observe_churn(cur, prev)
        self.assertEqual(oc["qq"]["nt_qq_x/nt_data/Pic"]["w"], 2)
        self.assertEqual(oc["qq"]["nt_qq_x/nt_data/Pic"]["d"], 2)
        self.assertNotIn("nt_qq_x/nt_data/Emoji", oc["qq"])
        state = {}
        t_now = time.time()
        m.update_churn(state, cur, prev, now=t_now)
        self.assertNotIn("qq", state.get("pinned_dirs", {}), "仅 1 轮样本不固定")
        cur2 = {"qq": {"nt_qq_x/nt_data/Pic/e.jpg": (130, 300, 300),
                       "nt_qq_x/nt_data/Pic/f.jpg": (130, 300, 300),
                       "nt_qq_x/nt_data/Emoji/e.png": (50, 100, 100)}}
        m.update_churn(state, cur2, cur, now=t_now + 60)
        self.assertIn("nt_qq_x/nt_data/Pic", state["pinned_dirs"]["qq"])
        self.assertTrue(m.is_pinned_dir(state["pinned_dirs"], "qq",
                                        "nt_qq_x/nt_data/Pic/x.jpg"))
        self.assertFalse(m.is_pinned_dir(state["pinned_dirs"], "qq",
                                         "nt_qq_x/nt_data/Emoji/e.png"))
        # 只读文件在非 pinned 目录允许下沉，在 pinned 目录禁止
        sc = {"key": "qq", "kind": "qq", "ram_root": os.path.join(self.base, "qqram"),
              "watch": [os.path.join(self.base, "qqram/nt_qq_x/nt_data/Pic"),
                        os.path.join(self.base, "qqram/nt_qq_x/nt_data/Emoji")],
              "demote_root": os.path.join(self.base, "qqdisk")}
        for sub, name in (("Pic", "p_big.jpg"), ("Emoji", "e_big.png")):
            d = os.path.join(sc["ram_root"], "nt_qq_x/nt_data", sub)
            os.makedirs(d, exist_ok=True)
            p = os.path.join(d, name)
            with open(p, "wb") as f:
                f.write(b"y" * (100 * 1024))
            past = time.time() - 3600
            os.utime(p, (past, past))
        now = time.time()
        heat = {"qq": {
            "nt_qq_x/nt_data/Pic/p_big.jpg": {"r": 3, "w": 0, "bytes": 100 * 1024,
                                              "first": now - 900, "last": now},
            "nt_qq_x/nt_data/Emoji/e_big.png": {"r": 3, "w": 0, "bytes": 100 * 1024,
                                                "first": now - 900, "last": now},
        }}
        state["file_heat"] = heat
        acts = m.apply_actions(state, [sc], {"level": "NORMAL"})
        self.assertEqual(acts["demoted_files"], 1, "仅非 pinned 目录的只读文件下沉")
        self.assertTrue(os.path.islink(os.path.join(
            sc["ram_root"], "nt_qq_x/nt_data/Emoji/e_big.png")))
        self.assertFalse(os.path.islink(os.path.join(
            sc["ram_root"], "nt_qq_x/nt_data/Pic/p_big.jpg")))

    def test_p07_cold_read_static_decision(self):
        m = self.m
        backoff = {"level": "NORMAL"}
        cold = {"samples": 3, "write_ewma": 0.0, "read_ewma": 0.0, "bytes_ewma": 0}
        self.assertEqual(m.decide(cold, "qq:read_static", backoff), "demote",
                         "连续零写入零读取的静态资源可下沉")
        hot_write = {"samples": 5, "write_ewma": 4.0, "read_ewma": 0.0, "bytes_ewma": 600000}
        self.assertEqual(m.decide(hot_write, "qq:write_cache", backoff), "grow+evict")
        # QQ 内置表情系统资源=只读静态资源；新收到的表情=高频写媒体缓存
        self.assertEqual(m.classify("nt_qq_x/nt_data/Emoji/BaseEmojiSyastems/a.zip"),
                         "read_static")
        self.assertEqual(m.classify("nt_qq_x/nt_data/Emoji/EmojiSystermResource/1/a.json"),
                         "read_static")
        self.assertEqual(m.classify("nt_qq_x/nt_data/Emoji/emoji-recv/2026-12/a.png"),
                         "write_media")

    def test_p11_builtin_static_resources_demote_without_heat(self):
        m = self.m
        base = os.path.join(self.mount, "nt_qq_x/nt_data/Emoji/BaseEmojiSyastems")
        os.makedirs(base)
        big = os.path.join(base, "PullNormalEmoji_advance.zip")
        with open(big, "wb") as f:
            f.write(b"z" * (100 * 1024))
        past = time.time() - 3600
        os.utime(big, (past, past))
        recv = os.path.join(self.mount, "nt_qq_x/nt_data/Emoji/emoji-recv")
        os.makedirs(recv)
        new_emoji = os.path.join(recv, "new.png")
        with open(new_emoji, "wb") as f:
            f.write(b"p" * (100 * 1024))
        os.utime(new_emoji, (past, past))
        sc = {"key": "qq", "kind": "qq", "ram_root": self.mount,
              "watch": [os.path.join(self.mount, "nt_qq_x/nt_data/Emoji")],
              "demote_root": os.path.join(self.base, "qqdisk")}
        # 无 file_heat、无 class decision：内置只读资源仍下沉；emoji-recv 为 write_media 不满足条件
        state = {}
        acts = m.apply_actions(state, [sc], {"level": "NORMAL"})
        self.assertEqual(acts["demoted_files"], 1)
        self.assertTrue(os.path.islink(big))
        self.assertFalse(os.path.islink(new_emoji), "emoji-recv 新表情固定内存盘不下沉")


class TestMediaAutoClean(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = self.tmp.name
        self.m = load("wb_test_social_media", ".ram_social.py")
        self.m.LOG = os.path.join(self.base, "social.log")
        self.mount = os.path.join(self.base, ".wx_ramdisk")
        self.attach = os.path.join(self.mount, "wxid_a/msg/attach")
        self.emoji = os.path.join(self.mount, "wxid_a/msg/emoji")
        os.makedirs(self.attach)
        os.makedirs(self.emoji)
        self.root = {"key": "wechat-test", "app": "WeChat", "kind": "wechat", "mib": 10,
                     "data_root": self.base, "mount": self.mount}
        self.m.roots = lambda: [self.root]
        self.m.mounted = lambda mp: True
        self.m.plan_targets = lambda r: [("wxid_a/msg/attach", "media"),
                                         ("wxid_a/msg/emoji", "resource")]
        self.now = time.time()

    def tearDown(self):
        self.tmp.cleanup()

    def _mk(self, path, size, age_days=0, atime_age_days=None, mtime_age_days=None):
        with open(path, "wb") as f:
            f.write(b"x" * size)
        at = self.now - (atime_age_days if atime_age_days is not None else age_days) * 86400
        mt = self.now - (mtime_age_days if mtime_age_days is not None else age_days) * 86400
        os.utime(path, (at, mt))
        return path

    def test_p08_media_ttl_high_water_protection(self):
        m = self.m
        old = self._mk(os.path.join(self.attach, "old.jpg"), 1024, age_days=40)
        recent = self._mk(os.path.join(self.attach, "recent.jpg"), 1024, age_days=1)
        recent_read = self._mk(os.path.join(self.attach, "recent_read.jpg"), 1024,
                               atime_age_days=1, mtime_age_days=40)
        old_emoji = self._mk(os.path.join(self.emoji, "e.png"), 1024, age_days=90)
        res = m.auto_clean_media(self.root, now=self.now)
        self.assertEqual(res["deleted_files"], 1)
        self.assertEqual(res["expired"], 1)
        self.assertFalse(os.path.exists(old), "超过 30 天的聊天图片缓存删除")
        self.assertTrue(os.path.exists(recent), "24h 内写入受保护")
        self.assertTrue(os.path.exists(recent_read), "24h 内访问受保护")
        self.assertTrue(os.path.exists(old_emoji), "非 media 目标（表情资源）不删")
        # dry-run 只报告不删
        old2 = self._mk(os.path.join(self.attach, "old2.jpg"), 2048, age_days=50)
        dry = m.auto_clean_media(self.root, dry_run=True, now=self.now)
        self.assertEqual(dry["deleted_files"], 1)
        self.assertTrue(os.path.exists(old2))
        # 高水位：卷上限 10MiB -> 阈值 8MiB；造 9 个 1MiB 文件（2 天前访问），删到 <=6.5MiB
        for i in range(9):
            self._mk(os.path.join(self.attach, "m%d.jpg" % i), 1024 * 1024,
                     atime_age_days=2 + i, mtime_age_days=2 + i)
        res2 = m.auto_clean_media(self.root, now=self.now)
        self.assertGreaterEqual(res2["high_water"], 1)
        remaining = sum(os.path.getsize(os.path.join(self.attach, n))
                        for n in os.listdir(self.attach))
        self.assertLessEqual(remaining, int(10 * 1048576 * 0.65) + 1024,
                             "高水位清理后应降到 65% 以下")
        self.assertTrue(os.path.exists(recent), "高水位清理也不得删 24h 内访问的文件")

    def test_p09_clean_all_media_wiring(self):
        old = self._mk(os.path.join(self.attach, "old.jpg"), 1024, age_days=40)
        res = self.m.clean_all_media(dry_run=False)
        self.assertIn("wechat-test", res)
        self.assertFalse(os.path.exists(old))
        s = read("Engine/.ram_social.py")
        for token in ("def auto_clean_media(", "def clean_all_media(",
                      "MEDIA_CLEAN_AGE_DAYS", "MEDIA_PROTECT_HOURS", "MEDIA_CLEAN",
                      "clean_all_media()", "clean-media"):
            self.assertIn(token, s)
        cmd = read("Scripts/内存盘.command")
        self.assertIn("clean-media)", cmd)
        self.assertIn("social clean-media", cmd)


class TestUiAndWiringContracts(unittest.TestCase):
    def test_p10_widget_projects_click_open_and_rw(self):
        swift = read("Sources/App/RamMonitorCore.swift")
        for token in ("struct ProjectItem", "struct ProjectRow", "loadProjects()",
                      '"--projects"', "NSWorkspace.shared.open",
                      "func openProject", "项目分区（点击打开）",
                      'Text("读 \\(fmtCompact(item.readMiB)) · 写 \\(fmtCompact(item.writeMiB))")',
                      '"今日读 \\(fmtCompact(m.todayReadMiB)) · 写 \\(fmtCompact(m.todayWriteMiB))"',
                      "ResizeGrip", "computeResizedFrame", "SectionCard",
                      "总真实磁盘读写", "此内存盘读写", "此内存盘 ⇄ 真实磁盘读写",
                      "此内存盘往真实磁盘写入", "此内存盘从真实磁盘读回",
                      "ReadWriteRow", "读 ↑ 左 · 写 ↓ 右", "LazyVGrid",
                      "arrow.up.circle.fill", "arrow.down.circle.fill",
                      "--diskio", "preferredColorScheme(.dark)", "cBgTop",
                      "backingToDiskMiB", "backingFromDiskMiB", ".help("):
            self.assertIn(token, swift, token)
        for removed in ("width: 360, height: 660", "NSSize(width: 360, height: 660)",
                        "CacheCard"):
            self.assertNotIn(removed, swift, "旧固定尺寸/旧卡片必须移除: " + removed)
        ui = read("Engine/.ram_ui_data.py")
        self.assertIn('"--projects"', ui)
        self.assertIn(".ram_projects.py", ui)
        cmd = read("Scripts/内存盘.command")
        for token in ("projects)", "cmd_projects", "projects open <id>", "io show",
                      "cmd_io", "io_tick", "io reset"):
            if token == "io_tick":
                continue
            self.assertIn(token, cmd, token)
        apps = read("Engine/.ram_apps.py")
        for token in ("def io_tick", "IO_TICK_ERR", ".ram_io.py", "io_tick()"):
            self.assertIn(token, apps)
        learn = read("Engine/.ram_learn.py")
        for token in ("FILE_READ_MIN", "FILE_HEAT_MAX", "CHURN_WRITE_MIN",
                      "def observe_files", "def observe_churn", "def update_file_heat",
                      "def update_churn", "def file_read_heavy", "pinned_dirs",
                      "file_demoted_files", "absolute=False", "is_pinned_dir"):
            self.assertIn(token, learn, token)
        proj = read("Engine/.ram_projects.py")
        for token in ("def projects(", "def open_project", "social:", "chrome:",
                      "TARGET_TITLES", "read_mib", "write_mib", "leaf"):
            self.assertIn(token, proj, token)


class TestOrderingAndSocialItems(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = self.tmp.name
        self.mnt = os.path.join(self.base, "ram")
        for rel, n in (("Default/Default/Cache/a.bin", 1000),
                       ("Default/aaa/Cache/a.bin", 1000),
                       ("Default/def/Cache/a.bin", 1000),
                       ("CleanUp/Caches/c.bin", 500)):
            os.makedirs(os.path.dirname(os.path.join(self.mnt, rel)), exist_ok=True)
            with open(os.path.join(self.mnt, rel), "wb") as f:
                f.write(b"x" * n)
        self.qq = os.path.join(self.base, "qq/.wx_ramdisk")
        self.wy = os.path.join(self.base, "wy/.wx_ramdisk")
        self.wt = os.path.join(self.base, "wt/.wx_ramdisk")
        for d, files in ((self.qq, ("nt_qq_aaaa1111", "nt_qq_bbbb2222")),
                         (self.wy, ("wxid_y",)), (self.wt, ("wxid_t",))):
            for acc in files:
                os.makedirs(os.path.join(d, acc), exist_ok=True)
                with open(os.path.join(d, acc, "f.bin"), "wb") as f:
                    f.write(b"y" * 2048)
        self.apps = {}
        app_specs = (
            ("dev_npm", "npm 缓存", "dev/npm", "开发缓存"),
            ("qq_qq_cache", "QQ 缓存", "qq/qq_cache", "系统缓存"),
            ("workbuddy_http", "WorkBuddy HTTP 缓存", "workbuddy/http", "系统缓存"),
            ("safari_webkit", "WebKit 缓存", "safari/webkit", "系统缓存"),
            ("system_helpd", "帮助索引缓存", "system/helpd", "系统缓存"),
            ("qq_cookies", "QQ Cookie（只读）", "qq/cookies", "系统缓存"),
        )
        targets = []
        for key, title, name, group in app_specs:
            d = os.path.join(self.mnt, "Apps", key)
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "c.bin"), "wb") as f:
                f.write(b"z" * 1024)
            self.apps[key] = title
            targets.append({"name": name, "key": key, "group": group,
                            "policy": "cache", "src": "/x/" + key, "ram": d,
                            "max_mib": 32})
        go_ram = os.path.join(self.mnt, "Dev/go-build")
        os.makedirs(go_ram, exist_ok=True)
        with open(os.path.join(go_ram, "g.bin"), "wb") as f:
            f.write(b"g" * 2048)

        qq_mount, wy_mount, wt_mount = self.qq, self.wy, self.wt

        class FakeSocial:
            @staticmethod
            def roots():
                return [
                    {"key": "qq", "kind": "qq", "mount": qq_mount},
                    {"key": "wechat-beta", "kind": "wechat", "mount": wy_mount},
                    {"key": "wechat-alpha", "kind": "wechat", "mount": wt_mount},
                ]

            @staticmethod
            def mounted(p):
                return True

            @staticmethod
            def mounted_stats(p):
                return (20.0, 10.0) if p == qq_mount else (6.0, 3.0)
        self.FakeSocial = FakeSocial

        class FakeApps:
            TARGETS = targets
            GO_CACHE_RAM = go_ram

            @staticmethod
            def linked(src, ram):
                return True
        self.FakeApps = FakeApps
        self.targets = targets

        self.m = load("wb_test_order_projects", ".ram_projects.py")
        self.m.MNT = self.mnt
        self.m._quota_state = lambda: {}
        self.m._io = lambda: type("IO", (), {"today_all": staticmethod(lambda: {})})()
        self.m._social = lambda: FakeSocial
        self.m._apps = lambda: FakeApps
        self.m._ui_data = lambda: type("UI", (), {"TARGET_TITLES": self.apps})()

    def tearDown(self):
        self.tmp.cleanup()

    def test_p12_projects_grouped_by_type_adjacent(self):
        ps = self.m.projects(include_io=False)
        ids = [p["id"] for p in ps]
        # Chrome 各身份相邻且本体在前
        chrome = [i for i in ids if i.startswith("chrome:")]
        self.assertEqual(chrome, ["chrome:Default", "chrome:aaa", "chrome:def"])
        self.assertEqual(ids[:3], chrome)
        # QQ 的条目（容器卷/元数据/各账号）全部相邻
        qq_idx = [i for i, x in enumerate(ids) if x.startswith("social:qq")]
        self.assertEqual(qq_idx, list(range(qq_idx[0], qq_idx[0] + len(qq_idx))),
                         "QQ 条目必须相邻: %s" % ids)
        # 微信各身份相邻，位于 QQ 之后/应用之前
        wx_idx = [i for i, x in enumerate(ids) if x.startswith("social:wechat-")]
        self.assertEqual(wx_idx, list(range(wx_idx[0], wx_idx[0] + len(wx_idx))),
                         "微信条目必须相邻: %s" % ids)
        self.assertGreater(wx_idx[0], qq_idx[-1])
        self.assertEqual(len([i for i in ids if i.startswith("social:qq:")]),
                         3, "2 个 QQ 账号 + 1 个卷内回收站/元数据行")
        # 应用按 QQ -> WorkBuddy -> 系统 -> Safari -> 开发聚类
        app = [i for i in ids if i.startswith("app:") or i == "gocache"]
        qq_app = [i for i, x in enumerate(app) if x in ("app:qq_cookies", "app:qq_qq_cache")]
        wb_app = [app.index("app:workbuddy_http")]
        sys_app = [app.index("app:system_helpd")]
        sf_app = [app.index("app:safari_webkit")]
        dev = [app.index("app:dev_npm"), app.index("gocache")]
        self.assertEqual(qq_app, list(range(min(qq_app), max(qq_app) + 1)),
                         "QQ 应用缓存相邻: %s" % app)
        self.assertLess(max(qq_app), min(wb_app))
        self.assertLess(max(wb_app), min(sys_app))
        self.assertLess(max(sys_app), min(sf_app))
        self.assertLess(max(sf_app), min(dev))
        # 编译与系统缓存分在应用之后
        app_idx = [ids.index(x) for x in app]
        self.assertLess(max(app_idx), ids.index("cleanup"))
        self.assertLess(ids.index("app:dev_npm"), ids.index("cleanup"))

    def test_p13_total_used_not_double_counting_parent_and_children(self):
        ps = self.m.projects(include_io=False)
        d = self.m.collect()
        top = [p for p in ps
               if not (p["id"].startswith("social:") and p["id"].count(":") >= 2)]
        self.assertEqual(d["total_used_mib"], round(sum(p["used_mib"] for p in top), 2))
        ids = [p["id"] for p in top]
        self.assertIn("social:qq", ids, "父卷计入一次")
        self.assertNotIn("social:qq:nt_qq_aaaa1111", ids, "账号子行不得重复计入总量")
        self.assertNotIn("social:qq:_other", ids)

    def test_p14_social_media_items_and_click_clean_deletes_ram_and_backing(self):
        h = load("wb_test_ui_social_items", ".ram_ui_data.py")
        mnt = self.mnt
        qq, wy = self.qq, self.wy
        # 准备媒体文件与 backing 副本
        media = {
            "nt_qq_aaaa1111/nt_data/Pic": ("a.jpg", 4096),
            "nt_qq_aaaa1111/nt_data/Video": ("v.mp4", 2048),
            "nt_qq_bbbb2222/nt_data/Pic": ("b.jpg", 1024),
        }
        back_root = os.path.join(self.base, "soc_backing")
        for rel, (fn, size) in media.items():
            p = os.path.join(qq, rel, fn)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(b"m" * size)
            bp = os.path.join(back_root, "qq", rel, fn)
            os.makedirs(os.path.dirname(bp), exist_ok=True)
            with open(bp, "wb") as f:
                f.write(b"m" * size)
        for rel, fn, size in (("wxid_x/msg/attach", "c.jpg", 3000),
                              ("wxid_x/msg/video", "d.mp4", 1000)):
            p = os.path.join(wy, rel, fn)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(b"w" * size)
        # 非 media 目标（Emoji）不得列入/删除
        emoji = os.path.join(qq, "nt_qq_aaaa1111/nt_data/Emoji/e.png")
        os.makedirs(os.path.dirname(emoji), exist_ok=True)
        with open(emoji, "wb") as f:
            f.write(b"e" * 512)
        emoji_wx = os.path.join(wy, "wxid_x/msg/emoji/ew.png")
        os.makedirs(os.path.dirname(emoji_wx), exist_ok=True)
        with open(emoji_wx, "wb") as f:
            f.write(b"e" * 512)
        users = {
            "qq": ["nt_qq_aaaa1111", "nt_qq_bbbb2222"],
            "wechat-beta": ["wxid_x"],
        }

        class FakeSocial:
            BACK_ROOT = back_root

            @staticmethod
            def roots():
                return [
                    {"key": "qq", "kind": "qq", "mount": qq},
                    {"key": "wechat-beta", "kind": "wechat", "mount": wy},
                ]

            @staticmethod
            def mounted(p):
                return True

            @staticmethod
            def user_dirs(r):
                return users[r["key"]]

            @staticmethod
            def backing_of(r, rel):
                return os.path.join(back_root, r["key"], rel)

        class FakeApps:
            TARGETS = []
            GO_CACHE_RAM = os.path.join(self.base, "no_go")

            @staticmethod
            def linked(src, ram):
                return False
        old = (h.MNT, h._social, h._apps)
        try:
            h.MNT = mnt
            h._social = lambda: FakeSocial
            h._apps = lambda: FakeApps
            res = h.collect_items()
            by = {it["id"]: it for it in res["items"]}
            for iid in ("social:qq:nt_qq_aaaa1111/nt_data/Pic",
                        "social:qq:nt_qq_aaaa1111/nt_data/Video",
                        "social:qq:nt_qq_bbbb2222/nt_data/Pic",
                        "social:wechat-beta:wxid_x/msg/attach",
                        "social:wechat-beta:wxid_x/msg/video"):
                self.assertIn(iid, by)
                self.assertEqual(by[iid]["kind"], "media")
                self.assertEqual(by[iid]["group"], "QQ/微信")
            self.assertEqual(by["social:qq:nt_qq_aaaa1111/nt_data/Pic"]["title"],
                             "QQ · aaaa1111 · 聊天图片")
            self.assertEqual(by["social:wechat-beta:wxid_x/msg/attach"]["title"],
                             "微信 · beta · 聊天图片")
            for it in res["items"]:
                self.assertNotIn("Emoji", it["id"])
                self.assertNotIn("emoji", it["id"])
            # 排序：QQ 条目全部相邻并位于微信之前
            ids = [it["id"] for it in res["items"]]
            qq_pos = [i for i, x in enumerate(ids) if x.startswith("social:qq")]
            wx_pos = [i for i, x in enumerate(ids) if x.startswith("social:wechat")]
            self.assertEqual(qq_pos, list(range(0, len(qq_pos))))
            self.assertEqual(wx_pos, list(range(len(qq_pos), len(qq_pos) + len(wx_pos))))
            # 点击清理 QQ 某账号图片缓存：RAM + backing 同删，目录保留
            r1 = h.clean_item("social:qq:nt_qq_aaaa1111/nt_data/Pic")
            self.assertNotIn("error", r1)
            self.assertEqual(r1["deleted_files"], 1)
            self.assertEqual(r1["freed_mib"], round(4096 / 1048576.0, 2))
            self.assertFalse(os.path.exists(os.path.join(qq, "nt_qq_aaaa1111/nt_data/Pic/a.jpg")))
            self.assertFalse(os.path.exists(os.path.join(back_root, "qq", "nt_qq_aaaa1111/nt_data/Pic/a.jpg")))
            self.assertTrue(os.path.isdir(os.path.join(qq, "nt_qq_aaaa1111/nt_data/Pic")))
            # 其它账号/视频/Emoji 不受影响
            self.assertTrue(os.path.exists(os.path.join(qq, "nt_qq_aaaa1111/nt_data/Video/v.mp4")))
            self.assertTrue(os.path.exists(os.path.join(qq, "nt_qq_bbbb2222/nt_data/Pic/b.jpg")))
            self.assertTrue(os.path.exists(emoji))
            # 微信视频可清理
            r2 = h.clean_item("social:wechat-beta:wxid_x/msg/video")
            self.assertEqual(r2["deleted_files"], 1)
            self.assertFalse(os.path.exists(os.path.join(wy, "wxid_x/msg/video/d.mp4")))
            self.assertTrue(os.path.exists(emoji_wx))
            # 非法/非白名单 id 一律拒绝且不删文件
            for bad in ("social:qq:nt_qq_aaaa1111/nt_data/Emoji",
                        "social:qq:nt_qq_aaaa1111/nt_db/x",
                        "social:qq:../nt_qq_aaaa1111/nt_data/Pic",
                        "social:wechat-beta:wxid_x/msg/emoji",
                        "social:wechat-beta:wxid_x/cache/x",
                        "social:qq:nt_qq_zzzz/nt_data/Pic",
                        "social:unknown:wxid_x/msg/attach", ""):
                rb = h.clean_item(bad)
                self.assertIn("error", rb, bad)
                self.assertEqual(rb["deleted_files"], 0, bad)
            self.assertTrue(os.path.exists(emoji))
            self.assertTrue(os.path.exists(emoji_wx))

            # 排序规则：QQ 媒体 -> QQ 应用缓存相邻 -> 微信 -> Chrome 共享 -> 系统 -> 开发
            def mk(iid, title, group, kind):
                return {"id": iid, "title": title, "group": group, "kind": kind}
            mixed = [
                mk("target:dev_npm", "npm 缓存", "开发缓存", "compile"),
                mk("target:system_helpd", "帮助索引缓存", "系统缓存", "cache"),
                mk("target:qq_qq_cache", "QQ 缓存", "系统缓存", "cache"),
                mk("shared:Default/Cache", "Default · 图片/视频缓存", "系统缓存", "media"),
                mk("social:wechat-beta:wxid_x/msg/attach", "微信 · beta · 聊天图片", "QQ/微信", "media"),
                mk("social:qq:nt_qq_aaaa1111/nt_data/Pic", "QQ · aaaa1111 · 聊天图片", "QQ/微信", "media"),
                mk("shared:Default/Code Cache", "Default · 代码缓存", "系统缓存", "cache"),
            ]
            ordered = [x["id"] for x in sorted(mixed, key=h._item_sort_key)]
            self.assertEqual(ordered[0], "social:qq:nt_qq_aaaa1111/nt_data/Pic")
            self.assertEqual(ordered[1], "target:qq_qq_cache", "QQ 应用缓存紧邻 QQ 媒体")
            self.assertEqual(ordered[2], "social:wechat-beta:wxid_x/msg/attach")
            self.assertEqual(ordered[3:5], ["shared:Default/Cache", "shared:Default/Code Cache"])
            self.assertEqual(ordered[5], "target:system_helpd")
            self.assertEqual(ordered[6], "target:dev_npm")
        finally:
            h.MNT, h._social, h._apps = old


class TestBackingAndAggregate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = self.tmp.name
        self.m = load("wb_test_learn_agg", ".ram_learn.py")
        self.m.DISK_ROOT = os.path.join(self.base, "disk")
        self.m.LOG = os.path.join(self.base, "logs", "learn.log")
        self.m.mem_metrics = lambda: {"ok": True, "phys_mib": 16384, "avail_mib": 10000,
                                      "pressure": 1, "swap_used_mib": 0}
        self.m.ram_volumes = lambda: []
        self.mount = os.path.join(self.base, "ram")
        self.watch = os.path.join(self.mount, "wxid_a/msg")
        os.makedirs(self.watch)
        self.scope = {"key": "wechat-test", "kind": "wechat", "ram_root": self.mount,
                      "watch": [self.watch],
                      "demote_root": os.path.join(self.base, "container", ".wb_disk_cache")}
        self.m.build_scopes = lambda: [self.scope]
        self.now = time.time()

    def tearDown(self):
        self.tmp.cleanup()

    def _put(self, sub, name, size=80 * 1024, age_sec=3600):
        d = os.path.join(self.watch, sub)
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, name)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(b"d" * size)
        t = self.now - age_sec
        os.utime(p, (t, t))
        return p

    def _heat(self, state, rel, r=3, w=0):
        state.setdefault("file_heat", {}).setdefault("wechat-test", {})[rel] = {
            "r": r, "w": w, "bytes": 80 * 1024, "first": self.now - 900, "last": self.now}

    def test_p17_read_heavy_dir_aggregated_and_forwarded_with_backing_record(self):
        m = self.m
        p1 = self._put("good", "a.jpg")
        p2 = self._put("good", "b.jpg")
        state = {}
        for rel in ("wxid_a/msg/good/a.jpg", "wxid_a/msg/good/b.jpg"):
            self._heat(state, rel)
        acts = m.apply_actions(state, [self.scope], {"level": "NORMAL"})
        self.assertEqual(acts["agg_dirs"], 1)
        self.assertEqual(acts["agg_files"], 2)
        self.assertGreater(acts["agg_mib"], 0.15)
        self.assertEqual(acts["demoted_files"], 0)
        good = os.path.join(self.watch, "good")
        self.assertTrue(os.path.islink(good), "读热目录应整体下沉为 symlink（内核转发读）")
        self.assertTrue(os.path.isabs(os.readlink(good)), "容器卷目录聚合须用绝对链接")
        disk_good = os.path.join(self.base, "container", ".wb_disk_cache",
                                 "wxid_a/msg/good")
        self.assertEqual(os.path.realpath(good), os.path.realpath(disk_good))
        self.assertTrue(os.path.isfile(os.path.join(disk_good, "a.jpg")))
        # 程序经原路径透明读取（转发到真实磁盘），内容一致
        with open(os.path.join(good, "a.jpg"), "rb") as f:
            self.assertEqual(f.read(10), b"d" * 10)
        self.assertIn("wxid_a/msg/good", state["agg_dirs"]["wechat-test"])
        self.assertNotIn("wxid_a/msg/good/a.jpg", state["file_heat"]["wechat-test"])
        # 下沉写入真实磁盘的字节计入 backing 统计
        bk = json.load(open(os.path.join(os.path.dirname(m.LOG), "ram_backing_io.json"),
                            encoding="utf-8"))
        day = time.strftime("%F", time.localtime(self.now))
        self.assertGreaterEqual(bk["days"][day]["to_disk"], 2 * 80 * 1024)

    def test_p18_aggregate_guards_and_dry_run(self):
        m = self.m
        cases = {
            "good2": [("a.bin", 3600), ("b.bin", 3600)],
            "recent": [("old.bin", 3600), ("new.bin", 0)],
            "protected": [("Cookies", 3600)],
            "cache": [("cache/x.bin", 3600)],
            "pinned": [("a.bin", 3600)],
            "withlink": [("a.bin", 3600)],
        }
        heat_rels = []
        for sub, files in cases.items():
            for name, age in files:
                self._put(sub, name, age_sec=age)
                heat_rels.append("wxid_a/msg/%s/%s" % (sub, name))
                self._heat({}, "x")  # no-op ensure method stable
        os.symlink("/tmp", os.path.join(self.watch, "withlink", "link"))
        state = {"file_heat": {"wechat-test": {}}}
        for rel in heat_rels:
            self._heat(state, rel)
        state["pinned_dirs"] = {"wechat-test": {"wxid_a/msg/pinned": self.now + 3600}}
        # dry-run：只报告不移动、不写 state、不记录 backing
        dry = m.apply_actions(dict(state), [self.scope], {"level": "NORMAL"}, dry_run=True)
        self.assertEqual(dry["agg_dirs"], 1, "仅 good2 满足全部条件")
        self.assertFalse(os.path.islink(os.path.join(self.watch, "good2")))
        self.assertFalse(os.path.exists(os.path.join(os.path.dirname(m.LOG),
                                                     "ram_backing_io.json")))
        # 实际执行：仅 good2 被聚合；其它保护/近期/缓存/pinned/含链接目录保持原目录
        acts = m.apply_actions(state, [self.scope], {"level": "NORMAL"})
        self.assertEqual(acts["agg_dirs"], 1)
        self.assertTrue(os.path.islink(os.path.join(self.watch, "good2")))
        for sub in ("recent", "protected", "cache", "pinned", "withlink"):
            self.assertFalse(os.path.islink(os.path.join(self.watch, sub)), sub)
            self.assertTrue(os.path.isdir(os.path.join(self.watch, sub)), sub)
        # 可清理缓存/受保护/Cookie 文件仍在原路径
        self.assertTrue(os.path.isfile(os.path.join(self.watch, "protected/Cookies")))
        self.assertTrue(os.path.isfile(os.path.join(self.watch, "cache/cache/x.bin")))
        # 压力期不聚合
        self._put("pressure_dir", "a.bin")
        state2 = {"file_heat": {"wechat-test": {
            "wxid_a/msg/pressure_dir/a.bin": {"r": 3, "w": 0, "bytes": 80 * 1024,
                                             "first": self.now - 900, "last": self.now}}}}
        acts2 = m.apply_actions(state2, [self.scope], {"level": "PRESSURE"})
        self.assertEqual(acts2["agg_dirs"], 0)
        self.assertFalse(os.path.islink(os.path.join(self.watch, "pressure_dir")))
        # 源码契约：写路径均已接入 backing 统计
        for rel, token in (("Engine/.ram_social.py", "_record_backing"),
                           ("Engine/.ram_apps.py", "_record_backing"),
                           ("Engine/.ram_writeback.py", "_record_backing"),
                           ("Engine/.ram_learn.py", "_record_backing"),
                           ("Sources/App/RamMonitorCore.swift", "此内存盘 ⇄ 真实磁盘读写"),
                           ("Sources/App/RamMonitorCore.swift", "write_bytes")):
            self.assertIn(token, read(rel), (rel, token))


class TestBackingIo(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = self.tmp.name
        self.m = load("wb_test_backing_io", ".ram_io.py")
        self.m.STATE = os.path.join(self.base, "log", "ram_io_stats.json")
        self.t0 = time.mktime((2026, 12, 23, 10, 0, 0, 0, 0, -1))

    def tearDown(self):
        self.tmp.cleanup()

    def test_p23_backing_source_attribution_and_legacy_events(self):
        m = self.m
        fp = os.path.join(self.base, "src.json")
        t0 = self.t0
        self.assertTrue(m.record_backing(ram_to_disk=1048576, now=t0, path=fp,
                                         source="social:flush_root"))
        self.assertTrue(m.record_backing(ram_to_disk=2 * 1048576, disk_to_ram=1048576,
                                         now=t0 + 1, path=fp, source="writeback:flush_target"))
        self.assertTrue(m.record_backing(ram_to_disk=512, now=t0 + 2, path=fp))  # 无 source → unknown
        # 旧版 3 元素事件仍兼容且归 unknown
        with open(fp, encoding="utf-8") as f:
            raw = json.load(f)
        raw["events"].append([t0 + 3, 4096, 0])
        with open(fp, "w", encoding="utf-8") as f:
            json.dump(raw, f)
        src = m.backing_sources(now=t0 + 3, window=10, path=fp)
        self.assertEqual(src["social:flush_root"], {"to_disk_mib": 1.0, "from_disk_mib": 0.0})
        self.assertEqual(src["writeback:flush_target"],
                         {"to_disk_mib": 2.0, "from_disk_mib": 1.0})
        self.assertEqual(src["unknown"]["to_disk_mib"], round((512 + 4096) / 1048576.0, 3))
        # 窗口外过滤
        self.assertEqual(m.backing_sources(now=t0 + 100, window=60, path=fp), {})
        # 4 元事件不影响 backing_rate 计算
        br = m.backing_rate(now=t0 + 5, window=15.0, path=fp)
        to = 1048576 + 2 * 1048576 + 512 + 4096
        self.assertAlmostEqual(br["to_disk_mibps"], round(to / 15.0 / 1048576.0, 3), places=3)
        self.assertAlmostEqual(br["from_disk_mibps"], round(1048576 / 15.0 / 1048576.0, 3), places=3)
        # 新写入后旧 3 元事件不被清理逻辑丢掉，且 const 截断 source 长度
        self.assertTrue(m.record_backing(ram_to_disk=1, now=t0 + 4, path=fp,
                                         source="x" * 200))
        with open(fp, encoding="utf-8") as f:
            ev = json.load(f)["events"]
        self.assertTrue(all(len(e) in (3, 4) for e in ev), ev)
        self.assertTrue(any(len(e) == 3 for e in ev), "旧事件应保留")
        self.assertTrue(all(len(e[3]) <= 64 for e in ev if len(e) == 4))

    def test_p19_backing_daily_totals_rollover_and_cli(self):
        m = self.m
        self.assertTrue(m.record_backing(ram_to_disk=2 * 1048576, disk_to_ram=1048576,
                                         now=self.t0))
        self.assertEqual(m.backing_today(now=self.t0),
                         {"to_disk_mib": 2.0, "from_disk_mib": 1.0})
        br = m.backing_rate(now=self.t0 + 5, window=15.0)
        self.assertAlmostEqual(br["to_disk_mibps"], round(2.0 / 15.0, 3), places=3)
        self.assertAlmostEqual(br["from_disk_mibps"], round(1.0 / 15.0, 3), places=3)
        # 窗口过期后速度归零
        self.assertEqual(m.backing_rate(now=self.t0 + 30, window=15.0),
                         {"to_disk_mibps": 0.0, "from_disk_mibps": 0.0})
        m.record_backing(ram_to_disk=1024, now=self.t0 + 60)
        self.assertEqual(m.backing_today(now=self.t0)["to_disk_mib"], 2.0)
        # 次日独立
        nxt = self.t0 + 86400
        m.record_backing(disk_to_ram=3 * 1048576, now=nxt)
        self.assertEqual(m.backing_today(now=nxt),
                         {"to_disk_mib": 0.0, "from_disk_mib": 3.0})
        self.assertEqual(m.backing_today(now=self.t0)["to_disk_mib"], 2.0)
        hist = m.backing_history(days=7, now=nxt)
        self.assertEqual(len(hist), 2)
        # 0 值不写文件、不改变结果
        self.assertFalse(m.record_backing(0, 0, now=nxt))
        # CLI 记录（隔离状态路径）
        env = dict(os.environ, WB_RAM_BACKING_IO_STATE=os.path.join(self.base, "cli.json"))
        r = subprocess.run(["/usr/bin/python3", "-B", os.path.join(DEPS, ".ram_io.py"),
                            "--record-backing", "2097152", "1048576"],
                           capture_output=True, text=True, env=env, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertTrue(d["ok"])
        self.assertEqual(d["backing_today"], {"to_disk_mib": 2.0, "from_disk_mib": 1.0})
        # .ram_projects.collect 带出三个层面的今日读写字段（当前日期用 nxt 同日）
        os.environ["WB_RAM_BACKING_IO_STATE"] = m._backing_path()
        try:
            pr = load("wb_test_proj_backing", ".ram_projects.py")
            pr.MNT = os.path.join(self.base, "nomnt")
            pr._quota_state = lambda: {}
            pr._io = lambda: m
            pr._social = lambda: None
            pr._apps = lambda: type("A", (), {"TARGETS": [], "GO_CACHE_RAM": "/none", "linked": staticmethod(lambda s, r: True)})()
            # 将“今日”对齐测试日期：调用真实当前日的记录
            m.record_backing(ram_to_disk=2 * 1048576, disk_to_ram=1048576)
            dd = pr.collect()
            for k in ("today_read_mib", "today_write_mib", "backing_to_disk_mib",
                      "backing_from_disk_mib", "total_used_mib"):
                self.assertIn(k, dd)
            self.assertGreaterEqual(dd["backing_to_disk_mib"], 2.0)
            self.assertGreaterEqual(dd["backing_from_disk_mib"], 1.0)
        finally:
            os.environ.pop("WB_RAM_BACKING_IO_STATE", None)
        # 20 天后旧日期清理（相对真实当前日，避免测试绑定运行日期）
        far = max(nxt, time.time()) + 20 * 86400
        m.record_backing(ram_to_disk=1, now=far)
        hist2 = m.backing_history(days=30, now=far)
        self.assertEqual(len(hist2), 1)


class TestCumulativeAndRates(unittest.TestCase):
    """回归：清理/删除缓存后项目消失，今日累计读写不减少；三类实时速度字段齐全。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = self.tmp.name
        self.m = load("wb_test_io_total", ".ram_io.py")
        self.m.STATE = os.path.join(self.base, "log", "ram_io_stats.json")
        self.m.KERNEL_RUNTIME = os.path.join(self.base, "log", "ram_io_kernel.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_p20_cleaned_project_still_counted_in_totals_and_rates(self):
        m = self.m
        day = time.strftime("%F")
        now = int(time.time())
        # 状态里保留“已被清理/已消失项目”的今日累计；当前项目列表为空
        m._dump(m.STATE, {
            "days": {day: {"app:gone": {"r": 3 * 1048576, "w": 7 * 1048576}}},
            "speed": {"ts": now, "dt": 10.0, "r": 2 * 1048576, "w": 4 * 1048576},
        })
        pr = load("wb_test_proj_total", ".ram_projects.py")
        pr.MNT = os.path.join(self.base, "nomnt")
        pr._quota_state = lambda: {}
        pr._io = lambda: m
        pr._social = lambda: None
        pr._apps = lambda: type("A", (), {"TARGETS": [], "GO_CACHE_RAM": "/none",
                                          "linked": staticmethod(lambda s, r: True)})()
        d = pr.collect()
        self.assertEqual(d["count"], 0, "当前没有存留项目")
        self.assertEqual(d["today_read_mib"], 3.0, "今日累计读取必须保留已清理项目")
        self.assertEqual(d["today_write_mib"], 7.0, "今日累计写入必须保留已清理项目")
        self.assertEqual(d["today_read_rate_mibps"], 2.0)
        self.assertEqual(d["today_write_rate_mibps"], 4.0)
        self.assertIn("backing_to_disk_rate_mibps", d)
        self.assertIn("backing_from_disk_rate_mibps", d)
        # 轻量 --io 汇总与 collect 一致
        spec = importlib.util.spec_from_file_location("wb_test_uidata_io", os.path.join(DEPS, ".ram_ui_data.py"))
        ui = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ui)
        ui._io = lambda: m
        summary = ui.io_summary()
        self.assertEqual(summary["today_read_mib"], 3.0)
        self.assertEqual(summary["today_write_mib"], 7.0)
        self.assertEqual(summary["today_read_rate_mibps"], 2.0)
        self.assertEqual(summary["today_write_rate_mibps"], 4.0)


class TestKernelIo(unittest.TestCase):
    """内核级内存盘读写：解析 ioreg ram:// 块设备统计、累计单调、重置/新设备/重启续算。"""

    def _drv(self, dev, media, r, w, kind="IOBlockStorageDriver"):
        return ("+-o %s  <class IOBlockStorageDriver, id 0x1>\n" % kind
                + "  | {\n"
                + '  |   "Statistics" = {"Bytes (Read)"=%d,"Bytes (Write)"=%d}\n' % (r, w)
                + "  | }\n"
                + "  +-o %s  <class IOMedia, id %s>\n" % (media, dev))

    def test_p21_parse_ram_disk_stats_only_ram(self):
        m = load("wb_test_io_kernel_parse", ".ram_io.py")
        text = (self._drv("0x100028098", "Apple 读/写 Media", 100, 200)
                + self._drv("0x1000002ff", "APPLE SSD AP0512Z", 9000, 8000)
                + self._drv("0x10002a33b", "Apple 读/写 Media", 300, 400))
        r = m.parse_ram_disk_stats(text)
        self.assertTrue(r["ok"])
        self.assertEqual(r["disks"], 2)
        self.assertEqual(r["read_bytes"], 400)
        self.assertEqual(r["write_bytes"], 600)
        self.assertEqual(r["devices"], {"0x100028098": [100, 200], "0x10002a33b": [300, 400]})
        self.assertEqual(m.parse_ram_disk_stats(""), {"ok": False, "disks": 0, "devices": {}, "read_bytes": 0, "write_bytes": 0})

    def test_p22_kernel_sample_cumulative_rate_reset_and_restart(self):
        with tempfile.TemporaryDirectory() as base:
            m = load("wb_test_io_kernel_sample", ".ram_io.py")
            m.STATE = os.path.join(base, "log", "ram_io_stats.json")
            m.KERNEL_RUNTIME = os.path.join(base, "rt", "ram_io_kernel.json")
            m.KERNEL_RUNTIME_MAX_AGE = 8
            t0 = 1798033000.0
            day = time.strftime("%F", time.localtime(t0))
            m._dump(m.STATE, {"days": {day: {"app:x": {"r": 5 * 1048576, "w": 3 * 1048576}}}})
            m._MEM_STATE = None
            # 首次切内核口径：接续旧估算总量，设备读数仅作基线不重复累计
            raw1 = self._drv("0xa", "Apple 读/写 Media", 1000, 2000)
            k1 = m.kernel_sample(now=t0, raw=raw1, force_persist=True)
            self.assertEqual((k1["today_read_mib"], k1["today_write_mib"]), (5.0, 3.0))
            self.assertEqual((k1["read_rate_mibps"], k1["write_rate_mibps"]), (0.0, 0.0))
            # 2 秒后设备增量 2MiB 读 / 4MiB 写 → 累计增加、速度 = 增量/dt
            raw2 = self._drv("0xa", "Apple 读/写 Media", 1000 + 2 * 1048576, 2000 + 4 * 1048576)
            k2 = m.kernel_sample(now=t0 + 2, raw=raw2)
            self.assertEqual((k2["today_read_mib"], k2["today_write_mib"]), (7.0, 7.0))
            self.assertAlmostEqual(k2["read_rate_mibps"], 1.0, places=3)
            self.assertAlmostEqual(k2["write_rate_mibps"], 2.0, places=3)
            self.assertEqual(k2["source"], "ioreg-kernel")
            # 块设备计数回退（卷重建）：不产生负增量，按新值从 0 起算
            raw3 = self._drv("0xa", "Apple 读/写 Media", 10, 20)
            k3 = m.kernel_sample(now=t0 + 4, raw=raw3)
            self.assertGreaterEqual(k3["today_read_mib"], k2["today_read_mib"])
            self.assertGreaterEqual(k3["today_write_mib"], k2["today_write_mib"])
            # 新挂载内存盘设备：把该设备当前已有读写计入今日
            raw4 = raw3 + self._drv("0xb", "Apple 读/写 Media", 1048576, 2 * 1048576)
            k4 = m.kernel_sample(now=t0 + 6, raw=raw4)
            self.assertAlmostEqual(k4["today_read_mib"], k3["today_read_mib"] + 1.0, places=2)
            self.assertAlmostEqual(k4["today_write_mib"], k3["today_write_mib"] + 2.0, places=2)
            # 模拟守护重启（内存态丢失）：从 runtime 续算，不重复计入
            m._MEM_STATE = None
            m._LAST_KERNEL_PERSIST = 0.0
            k5 = m.kernel_sample(now=t0 + 8, raw=raw4)
            self.assertAlmostEqual(k5["today_read_mib"], k4["today_read_mib"], places=2)
            self.assertAlmostEqual(k5["today_write_mib"], k4["today_write_mib"], places=2)
            # 过期 runtime 速度归零、累计保留；跨日重新从 0 起算
            stale = m.kernel_summary(now=t0 + 100)
            self.assertEqual(stale["read_rate_mibps"], 0.0)
            self.assertTrue(stale["available"])
            tomorrow = t0 + 86400
            k6 = m.kernel_sample(now=tomorrow, raw=raw4)
            self.assertEqual((k6["today_read_mib"], k6["today_write_mib"]), (0.0, 0.0))
            # 实时 runtime 摘要（kernel_summary 读内存盘 runtime，零 ioreg）
            k7 = m.kernel_sample(now=tomorrow + 2, raw=raw4)
            self.assertTrue(k7["available"])
            self.assertEqual(k7["source"], "ioreg-kernel")

    def test_p22b_kernel_state_mib_fields_and_cross_day_wal_continue(self):
        """STATE.kernel 的 today_mib_* 必须与 today_* 一致；跨日重启时当日 WAL 高点不得回落。"""
        with tempfile.TemporaryDirectory() as base:
            m = load("wb_test_io_kernel_wal", ".ram_io.py")
            m.STATE = os.path.join(base, "log", "ram_io_stats.json")
            m.KERNEL_RUNTIME = os.path.join(base, "rt", "ram_io_kernel.json")
            m._MEM_STATE = None
            m._LAST_KERNEL_PERSIST = 0.0
            t0 = 1798033000.0
            tomorrow = t0 + 86400
            raw = self._drv("0xa", "Apple 读/写 Media", 1000, 2000)
            k1 = m.kernel_sample(now=t0, raw=raw, force_persist=True)
            st = json.load(open(m.STATE, encoding="utf-8"))["kernel"]
            self.assertAlmostEqual(st["today_mib_r"], k1["today_read_mib"], places=2)
            self.assertAlmostEqual(st["today_mib_w"], k1["today_write_mib"], places=2)
            # 跨日后立即先写 WAL 当日累计（模拟另一进程/守护已计入），再以滞后 STATE 采样
            m._wal().record("ram_kernel", {"today_r": 42 * 1048576, "today_w": 84 * 1048576},
                            day=time.strftime("%F", time.localtime(tomorrow)), ts=tomorrow)
            k2 = m.kernel_sample(now=tomorrow, raw=raw, force_persist=True)
            self.assertAlmostEqual(k2["today_read_mib"], 42.0, places=2)
            self.assertAlmostEqual(k2["today_write_mib"], 84.0, places=2)


    def test_p22c_kernel_runtime_fallback_when_ram_disk_full(self):
        """内存盘写满（runtime 路径不可写）时内核 IO 指标改写物理盘兜底目录，实时速率不冻结。"""
        with tempfile.TemporaryDirectory() as base:
            m = load("wb_test_io_kernel_fallback", ".ram_io.py")
            # 用普通文件占住主 runtime 目录路径 → 所有主路径 open/makedirs 均 ENOTDIR
            blocker = os.path.join(base, "full")
            with open(blocker, "w") as f:
                f.write("x")
            m.STATE = os.path.join(base, "log", "ram_io_stats.json")
            m.KERNEL_RUNTIME = os.path.join(blocker, "ram_io_kernel.json")
            m.PHYS_KERNEL_RUNTIME = os.path.join(blocker, "ram_io_phys_kernel.json")
            fbdir = os.path.join(base, "fb")
            os.environ["WB_RAM_IO_RUNTIME_FALLBACK_DIR"] = fbdir
            self.addCleanup(os.environ.pop, "WB_RAM_IO_RUNTIME_FALLBACK_DIR", None)
            m._MEM_STATE = None
            m._LAST_KERNEL_PERSIST = 0.0
            t0 = time.time()
            ssd = lambda r, w: self._drv("0x100000b5d", "APPLE SSD AP0512Z", r, w)
            raw = self._drv("0xa", "Apple 读/写 Media", 1000, 2000) + ssd(100, 200)
            m.kernel_sample(now=t0, raw=raw, force_persist=True)
            raw2 = self._drv("0xa", "Apple 读/写 Media", 1000 + 2 * 1048576, 2000 + 4 * 1048576) + ssd(100 + 1048576, 200 + 2 * 1048576)
            k = m.kernel_sample(now=t0 + 2, raw=raw2)
            self.assertTrue(os.path.isfile(os.path.join(fbdir, "ram_io_kernel.json")), "主 runtime 不可写时必须写兜底目录")
            self.assertAlmostEqual(k["read_rate_mibps"], 1.0, places=2)
            self.assertAlmostEqual(k["write_rate_mibps"], 2.0, places=2)
            s = m.kernel_summary(now=t0 + 3)
            self.assertEqual(s["source"], "ioreg-kernel")
            self.assertAlmostEqual(s["read_rate_mibps"], 1.0, places=2)
            self.assertTrue(m.kernel_runtime_fresh(now=t0 + 3))
            # 物理盘 runtime 同样落到兜底目录且可被 summary 读到
            self.assertTrue(os.path.isfile(os.path.join(fbdir, "ram_io_phys_kernel.json")))
            ps = m.physical_kernel_summary(now=t0 + 3)
            self.assertTrue(ps.get("ok"))
            # 主路径恢复可写后：自动收回并删除兜底副本，停止在物理盘保留 runtime
            m.KERNEL_RUNTIME = os.path.join(base, "ram", "ram_io_kernel.json")
            m.PHYS_KERNEL_RUNTIME = os.path.join(base, "ram", "ram_io_phys_kernel.json")
            self.addCleanup(os.environ.pop, "WB_RAM_IO_RUNTIME_FALLBACK_DIR", None)
            k3 = m.kernel_sample(now=t0 + 4, raw=raw2)
            self.assertTrue(os.path.isfile(m.KERNEL_RUNTIME), "主路径恢复后应写回内存盘 runtime")
            self.assertFalse(os.path.exists(os.path.join(fbdir, "ram_io_kernel.json")),
                             "主路径恢复后必须清理兜底 runtime，避免持续写物理盘")
            # 兜底目录中已无更新的 kernel 数据：主路径文件为最新且可正常读取
            self.assertAlmostEqual(k3["today_read_mib"], round((2 * 1048576) / 1048576.0, 2), places=2)


class TestDiskIoParse(unittest.TestCase):
    def setUp(self):
        self._wal_bak = os.environ.get("WB_RAM_DAILY_WAL")

    def tearDown(self):
        if self._wal_bak is None:
            os.environ.pop("WB_RAM_DAILY_WAL", None)
        else:
            os.environ["WB_RAM_DAILY_WAL"] = self._wal_bak

    def test_p15_parse_physical_disk_stats_excludes_ram_disks(self):
        m = load("wb_test_io_disk", ".ram_io.py")
        sample = """+-o IOBlockStorageDriver  <class IOBlockStorageDriver>
  |   "Statistics" = {"Operations (Write)"=10,"Bytes (Read)"=1000000,"Bytes (Write)"=2000000}
  +-o KBG40ZNS128G BG4A KIOXIA Media  <class IOMedia>
    +-o IOMediaBSDClient
      "Statistics" = {"Bytes (Read)"=999999999,"Bytes (Write)"=999999999}
+-o IOBlockStorageDriver  <class IOBlockStorageDriver>
  |   "Statistics" = {"Operations (Write)"=1,"Bytes (Read)"=500,"Bytes (Write)"=700}
  +-o Apple 读/写 Media  <class IOMedia>
+-o IOBlockStorageDriver  <class IOBlockStorageDriver>
  |   "Statistics" = {"Bytes (Read)"=10,"Bytes (Write)"=20}
  +-o Apple 读/写 Media  <class IOMedia>
"""
        d = m.parse_physical_disk_stats(sample)
        self.assertTrue(d["ok"])
        self.assertEqual(d["disks"], 1, "仅统计物理盘，排除 Apple 读/写 Media 虚拟盘")
        self.assertEqual(d["read_bytes"], 1000000)
        self.assertEqual(d["write_bytes"], 2000000, "不得累加嵌套子媒体统计")
        bad = m.parse_physical_disk_stats("")
        self.assertFalse(bad["ok"])
        self.assertEqual((bad["disks"], bad["read_bytes"], bad["write_bytes"]), (0, 0, 0))

        seen = {}

        class R:
            returncode = 0
            stdout = sample
            stderr = ""

        orig = m.subprocess.run
        m.subprocess.run = lambda *a, **kw: (seen.setdefault("args", a[0]) and R())
        try:
            res = m.diskio()
            self.assertTrue(res["ok"])
            self.assertEqual(res["write_bytes"], 2000000)
            self.assertIn("IOBlockStorageDriver", seen["args"])
        finally:
            m.subprocess.run = orig

    def test_p16_diskio_cli_contract_live(self):
        if not os.path.isfile("/usr/sbin/ioreg"):
            self.skipTest("非 macOS 无 ioreg")
        r = subprocess.run(["/usr/bin/python3", "-B",
                            os.path.join(DEPS, ".ram_ui_data.py"), "--diskio"],
                           capture_output=True, text=True, timeout=15)
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        for k in ("ok", "disks", "read_bytes", "write_bytes"):
            self.assertIn(k, d)
        self.assertTrue(d["ok"], d)
        self.assertGreater(d["write_bytes"], 0, "物理盘累计写入应大于 0")

    def test_p24_physical_kernel_sample_boot_baseline_and_rate(self):
        """物理盘内核口径：今日开机基线=0（与 CleanUp 对齐）、8s 滑窗速率、跨日续接、回退重置。"""
        m = load("wb_test_phys_io", ".ram_io.py")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = tmp.name
        m.PHYS_KERNEL_RUNTIME = os.path.join(base, "ram_io_phys_kernel.json")
        m.KERNEL_RUNTIME = os.path.join(base, "ram_io_kernel.json")
        m.STATE = os.path.join(base, "ram_io_stats.json")
        os.environ["WB_RAM_DAILY_WAL"] = os.path.join(base, "daily_stats.jsonl")
        m._WAL_MOD = None
        # 固定当日中午为基准：now+1000s 不得跨午夜，避免临近 0 点运行时把同日过期误判为跨日
        lt = time.localtime()
        today0 = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 1, 0, 0, -1))
        now = today0 + 12 * 3600
        day = time.strftime("%F", time.localtime(now))
        m._boot_time = lambda: max(today0, now - 3600)  # 今日开机（跨日 0 点后仍成立）
        ioreg_calls = [0]

        def fake_ioreg():
            ioreg_calls[0] += 1
            return ""
        m._kernel_ioreg = fake_ioreg

        def raw(r, w):
            return ("+-o IOBlockStorageDriver  <class IOBlockStorageDriver>\n"
                    "  | +-o KIOXIA Media  <class IOMedia>\n"
                    "  |   | \"Bytes (Read)\"=%d\n"
                    "  |   | \"Bytes (Write)\"=%d\n"
                    "+-o Apple 读/写 Media  <class IOMedia>\n"
                    "  | \"Bytes (Read)\"=10\n"
                    "  | \"Bytes (Write)\"=20\n") % (r, w)

        # 1) 今日开机：基线=0，今日=内核累计，首样本速率 0
        a = m.physical_kernel_sample(now=now, raw=raw(100 * 1048576, 50 * 1048576))
        self.assertTrue(a["ok"])
        self.assertTrue(a["boot_today"])
        self.assertEqual(a["start_r"], 0)
        self.assertEqual(a["today_read_mib"], 100.0)
        self.assertEqual(a["today_write_mib"], 50.0)
        self.assertEqual(a["write_rate_mibps"], 0.0)
        # 2) 8s 滑动窗口速率
        b = m.physical_kernel_sample(now=now + 3, raw=raw(103 * 1048576, 56 * 1048576))
        self.assertEqual(b["today_write_mib"], 56.0)
        self.assertAlmostEqual(b["write_rate_mibps"], 2.0, places=2)
        c = m.physical_kernel_sample(now=now + 9, raw=raw(103 * 1048576, 56 * 1048576))
        self.assertGreater(c["write_rate_mibps"], 0.0, "EMA+12s 滑窗：短暂无写不得突然归 0")
        self.assertLess(c["write_rate_mibps"], b["write_rate_mibps"])
        # 长时间静默后速率最终归 0
        m.PHYS_KERNEL_RUNTIME = os.path.join(base, "idle_phys.json")
        for t in range(0, 40, 4):
            m.physical_kernel_sample(now=now + t, raw=raw(103 * 1048576, 56 * 1048576))
        idle = m.physical_kernel_sample(now=now + 40, raw=raw(103 * 1048576, 56 * 1048576))
        self.assertEqual(idle["write_rate_mibps"], 0.0, "持续静默应平滑降到 0")
        m.PHYS_KERNEL_RUNTIME = os.path.join(base, "ram_io_phys_kernel.json")
        # 3) runtime 过期：累计保留、速率 0
        stale = m.physical_kernel_summary(now=now + 1000)
        self.assertTrue(stale["ok"])
        self.assertEqual(stale["today_write_mib"], 56.0)
        self.assertEqual(stale["write_rate_mibps"], 0.0)
        self.assertFalse(stale["fresh"])
        # 4) 跨日未重启：以上一日末次累计作今日基线，今日归 0
        tomorrow = now + 86400
        d = m.physical_kernel_sample(now=tomorrow, raw=raw(110 * 1048576, 60 * 1048576))
        self.assertFalse(d["boot_today"])
        self.assertEqual((d["start_r"], d["start_w"]), (103 * 1048576, 56 * 1048576))
        self.assertEqual((d["today_read_mib"], d["today_write_mib"]), (7.0, 4.0))
        # 5) 跨日且设备计数回退：以当前累计为新基线，不产生负增量；
        #    当日已写入崩溃安全 WAL 的 7.0/4.0 MiB 不得因计数回退被清零
        e = m.physical_kernel_sample(now=tomorrow + 2, raw=raw(10 * 1048576, 5 * 1048576))
        self.assertEqual((e["today_read_mib"], e["today_write_mib"]), (7.0, 4.0))
        self.assertEqual((e["start_r"], e["start_w"]), (10 * 1048576, 5 * 1048576))
        # 6) kernel_sample 复用同一次 ioreg，不重复调用
        ioreg_calls[0] = 0
        m.kernel_sample(now=now, raw=raw(120 * 1048576, 70 * 1048576))
        self.assertEqual(ioreg_calls[0], 0, "kernel_sample 传入 raw 时不应再次调用 ioreg")
        with open(m.PHYS_KERNEL_RUNTIME, encoding="utf-8") as f:
            rt = json.load(f)
        self.assertEqual(rt["write_bytes"], 70 * 1048576)


    def test_p26_physical_kernel_carries_today_total_across_same_day_reboot(self):
        """同日重启当日读写不丢失：内存盘 runtime 清空后从 SSD 留档接续；首采样前摘要不闪 0；跨日清零。"""
        m = load("wb_test_phys_reboot", ".ram_io.py")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = tmp.name
        m.PHYS_KERNEL_RUNTIME = os.path.join(base, "ram_io_phys_kernel.json")
        m.KERNEL_RUNTIME = os.path.join(base, "ram_io_kernel.json")
        m.STATE = os.path.join(base, "ram_io_stats.json")
        os.environ["WB_RAM_DAILY_WAL"] = os.path.join(base, "daily_stats.jsonl")
        m._WAL_MOD = None
        m.PHYS_KERNEL_PERSIST_INTERVAL = 0.0
        m._LAST_PHYS_PERSIST = 0.0
        lt = time.localtime()
        today0 = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 1, 0, 0, -1))
        boot1 = today0 + 60
        boot2 = boot1 + 3600
        now = boot1 + 600
        day = time.strftime("%F", time.localtime(now))
        m._boot_time = lambda: boot1
        m._kernel_ioreg = lambda: ""

        def raw(r, w):
            return ("+-o IOBlockStorageDriver  <class IOBlockStorageDriver>\n"
                    "  | +-o KIOXIA Media  <class IOMedia>\n"
                    "  |   | \"Bytes (Read)\"=%d\n"
                    "  |   | \"Bytes (Write)\"=%d\n"
                    "+-o Apple 读/写 Media  <class IOMedia>\n"
                    "  | \"Bytes (Read)\"=10\n"
                    "  | \"Bytes (Write)\"=20\n") % (r, w)

        # 1) 重启前当日累计（IOKit 自开机累计 100/50 MiB）
        a1 = m.physical_kernel_sample(now=now, raw=raw(100 * 1048576, 50 * 1048576))
        self.assertTrue(a1["boot_today"])
        self.assertEqual((a1["today_read_mib"], a1["today_write_mib"]), (100.0, 50.0))
        self.assertEqual(a1["carry_r"], 0)
        persist = os.path.join(base, "ram_io_phys_kernel_persist.json")
        self.assertTrue(os.path.isfile(persist), "当日累计必须低频留档到 SSD")
        # 2) 同日重启：runtime 清空 + IOKit 累计归零，须接续重启前 100/50 MiB
        os.unlink(m.PHYS_KERNEL_RUNTIME)
        m._boot_time = lambda: boot2
        b1 = m.physical_kernel_sample(now=boot2 + 5, raw=raw(10 * 1048576, 4 * 1048576))
        self.assertTrue(b1["boot_today"])
        self.assertEqual((b1["start_r"], b1["start_w"]), (0, 0))
        self.assertEqual((b1["carry_r"], b1["carry_w"]), (100 * 1048576, 50 * 1048576))
        self.assertEqual((b1["today_read_mib"], b1["today_write_mib"]), (110.0, 54.0))
        # 3) 重启后第二次采样不得重复叠加 carry
        b2 = m.physical_kernel_sample(now=boot2 + 8, raw=raw(12 * 1048576, 5 * 1048576))
        self.assertEqual((b2["carry_r"], b2["carry_w"]), (100 * 1048576, 50 * 1048576))
        self.assertEqual((b2["today_read_mib"], b2["today_write_mib"]), (112.0, 55.0))
        # 4) 重启后 runtime 再次缺失时，summary 回退 SSD 留档而非归 0
        os.unlink(m.PHYS_KERNEL_RUNTIME)
        summ = m.physical_kernel_summary(now=boot2 + 9)
        self.assertTrue(summ["ok"], "SSD 留档回退必须可用")
        self.assertGreaterEqual(summ["today_read_mib"], 112.0)
        self.assertGreaterEqual(summ["today_write_mib"], 55.0)
        self.assertFalse(summ["fresh"], "留档回退时速率必须归 0")
        # 5) 跨日（未重启）新的一天从 0 起，不带前一日 carry
        tomorrow = now + 86400
        c = m.physical_kernel_sample(now=tomorrow, raw=raw(15 * 1048576, 7 * 1048576))
        self.assertEqual((c["carry_r"], c["carry_w"]), (0, 0))
        self.assertEqual((c["today_read_mib"], c["today_write_mib"]), (3.0, 2.0))


    def test_p27_physical_kernel_runtime_loss_same_boot_preserves_baseline(self):
        """P27：非今日开机场景下内存盘 runtime 丢失时，必须沿用 SSD 留档的当日基线与 carry，不能重置 start 冻结统计。"""
        m = load("wb_test_phys_rtloss", ".ram_io.py")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = tmp.name
        m.PHYS_KERNEL_RUNTIME = os.path.join(base, "ram_io_phys_kernel.json")
        m.KERNEL_RUNTIME = os.path.join(base, "ram_io_kernel.json")
        m.STATE = os.path.join(base, "ram_io_stats.json")
        os.environ["WB_RAM_DAILY_WAL"] = os.path.join(base, "daily_stats.jsonl")
        m._WAL_MOD = None
        m.PHYS_KERNEL_PERSIST_INTERVAL = 0.0
        m._LAST_PHYS_PERSIST = 0.0
        lt = time.localtime()
        today0 = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 1, 0, 0, -1))
        boot = today0 - 3600  # 昨日开机：boot_today=False，走 disk_prev 恢复分支
        m._boot_time = lambda: boot
        m._kernel_ioreg = lambda: ""

        def raw(r, w):
            return ("+-o IOBlockStorageDriver  <class IOBlockStorageDriver>\n"
                    "  | +-o KIOXIA Media  <class IOMedia>\n"
                    "  |   | \"Bytes (Read)\"=%d\n"
                    "  |   | \"Bytes (Write)\"=%d\n") % (r, w)

        mb = 1048576
        # 昨日最后一笔：90/40 MiB
        m.physical_kernel_sample(now=today0 - 100, raw=raw(90 * mb, 40 * mb))
        # 跨日后：昨日末次累计成为今日基线；今日先写到 120/70（今日 30/30）
        a = m.physical_kernel_sample(now=today0 + 100, raw=raw(120 * mb, 70 * mb))
        self.assertEqual((a["start_r"], a["start_w"]), (90 * mb, 40 * mb))
        self.assertEqual((a["today_read_mib"], a["today_write_mib"]), (30.0, 30.0))
        persist = os.path.join(base, "ram_io_phys_kernel_persist.json")
        with open(persist, encoding="utf-8") as f:
            pr = json.load(f)
        self.assertEqual(pr.get("carry_r"), 0)
        self.assertIn("carry_w", pr)
        # 模拟内存盘重建导致 runtime 丢失；累计继续增长到 130/80（今日真实 40/40）
        os.unlink(m.PHYS_KERNEL_RUNTIME)
        b = m.physical_kernel_sample(now=today0 + 200, raw=raw(130 * mb, 80 * mb))
        self.assertEqual((b["start_r"], b["start_w"]), (90 * mb, 40 * mb),
                         "runtime 丢失后必须沿用留档基线，不能重置为上次累计")
        self.assertEqual((b["today_read_mib"], b["today_write_mib"]), (40.0, 40.0),
                         "WAL 已记 30/30，恢复后应继续累加到 40/40 而非冻结")
        # 再采一次保持单调（不重复叠加）
        c = m.physical_kernel_sample(now=today0 + 203, raw=raw(131 * mb, 81 * mb))
        self.assertEqual((c["today_read_mib"], c["today_write_mib"]), (41.0, 41.0))


    def test_p16_ram_media_locale_independent(self):
        """中英文 macOS 的 ram:// 介质名均须从物理盘排除、计入内存盘。"""
        m = load("wb_test_io_locale", ".ram_io.py")
        self.assertTrue(m.is_ram_media("Apple 读/写 Media"))
        self.assertTrue(m.is_ram_media("Apple Read/Write Media"))
        self.assertFalse(m.is_ram_media("KBG40ZNS128G BG4A KIOXIA Media"))
        def drv(dev, media, r, w):
            return ("+-o IOBlockStorageDriver  <class IOBlockStorageDriver, id 0x1>\n"
                    "  |   \"Statistics\" = {\"Bytes (Read)\"=%d,\"Bytes (Write)\"=%d}\n"
                    "  +-o %s  <class IOMedia, id %s>\n") % (r, w, media, dev)

        zh = drv("0x11", "Apple 读/写 Media", 100, 200)
        en = drv("0x22", "Apple Read/Write Media", 300, 400)
        phys = drv("0x33", "APPLE SSD AP0512Z", 9000, 8000)
        ram = m.parse_ram_disk_stats(zh + en + phys)
        self.assertEqual(ram["disks"], 2)
        self.assertEqual((ram["read_bytes"], ram["write_bytes"]), (400, 600))
        self.assertEqual(set(ram["devices"]), {"0x11", "0x22"})
        real = m.parse_physical_disk_stats(zh + en + phys)
        self.assertEqual(real["disks"], 1)
        self.assertEqual((real["read_bytes"], real["write_bytes"]), (9000, 8000))


if __name__ == "__main__":
    unittest.main(verbosity=2)
