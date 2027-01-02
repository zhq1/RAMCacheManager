#!/usr/bin/env python3
"""多应用内存盘纳管契约与端到端测试（全部隔离到临时目录，不触碰真实 HOME）。"""
import importlib.util
import types
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APPS_PY = os.path.join(ROOT, "Engine", ".ram_apps.py")


def load_apps():
    spec = importlib.util.spec_from_file_location("wb_ram_apps_test", APPS_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class TestRamAppsContracts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 隔离真实机器 settings.json（否则动态“用户纳入”目录会使固定目标清单计数漂移）
        cls._env_backup = os.environ.get("WB_RAM_SETTINGS")
        cls._empty_settings = os.path.join(
            tempfile.gettempdir(), "ramcm-test-empty-settings-%d.json" % os.getpid())
        os.environ["WB_RAM_SETTINGS"] = cls._empty_settings
        cls.mod = load_apps()

    @classmethod
    def tearDownClass(cls):
        if cls._env_backup is None:
            os.environ.pop("WB_RAM_SETTINGS", None)
        else:
            os.environ["WB_RAM_SETTINGS"] = cls._env_backup

    def test_c01_target_inventory_complete(self):
        t = self.mod.TARGETS
        groups = {}
        for x in t:
            groups[x["group"]] = groups.get(x["group"], 0) + 1
        self.assertEqual(groups, {"QQ": 4, "WorkBuddy": 4, "系统缓存": 7,
                                  "开发缓存": 15, "Safari": 2}, groups)
        self.assertEqual(len(t), 32)
        # D-01：不得整体链接 ~/.cache（fontconfig 常驻 mmap 会锁死 dev 卷）
        self.assertNotIn("dev/dotcache", {x["name"] for x in t})
        # 上游补齐的 4 个开发者预设逐项在列且限额一致
        by_name = {x["name"]: x for x in t}
        for name, rel in (("dev/cocoapods", ".cocoapods/repos"),
                          ("dev/uv", ".cache/uv"),
                          ("dev/puppeteer", ".cache/puppeteer"),
                          ("dev/dart_pub", ".pub-cache")):
            self.assertIn(name, by_name, name)
            self.assertTrue(by_name[name]["src"].endswith(rel), name)
            self.assertEqual(by_name[name]["max_mib"], 256, name)
            self.assertEqual(by_name[name]["policy"], "cache", name)
        # Chrome 缓存统一由 chrome_ram_disk.sh 管理，禁止 apps 再纳管 ~/Library/Caches/Google/Chrome
        self.assertNotIn("system/chrome_caches", {x["name"] for x in t})
        self.assertFalse(any(x["src"].rstrip("/").endswith("Library/Caches/Google/Chrome")
                             for x in t))
        # 重要状态目录（Cookie/偏好/窗口状态/HTTPStorages）永不纳管
        sensitive = {x[0] for x in self.mod.SENSITIVE_LOCAL}
        self.assertEqual(sensitive, {"qq/cookies", "qq/saved_state", "qq/prefs", "qq/http",
                                     "workbuddy/http"})
        # 运行中 SQLite(-wal/-shm) HTTPStorages 不得再作为普通 target 迁入内存盘
        self.assertNotIn("workbuddy/http", {x["name"] for x in t})
        self.assertFalse(sensitive & {x["name"] for x in t},
                         "敏感状态目录不得出现在 TARGETS")
        self.assertFalse(any(x["name"].startswith("wechat-") for x in t),
                         "微信跨容器 symlink 曾触发 SIGBUS 崩溃，禁止默认纳管")

    def test_c02_no_duplicate_src_or_ram(self):
        t = self.mod.TARGETS
        self.assertEqual(len({x["src"] for x in t}), len(t))
        self.assertEqual(len({x["ram"] for x in t}), len(t))
        self.assertEqual(len({x["name"] for x in t}), len(t))

    def test_c03_protected_paths_never_managed(self):
        banned = ("xwechat_files", "radium/users", "nt_qq_", "BundleMigration/backups",
                  "/QQ/versions", "/QQ/global", "/QQ/Partitions", "xwechat_files", "Keychains")
        for x in self.mod.TARGETS:
            for b in banned:
                self.assertNotIn(b, x["src"], "%s contains %s" % (x["name"], b))
        self.assertIn("xwechat_files", read("Engine/.ram_apps.py"))  # 红线注释与黑名单

    def test_c04_wechat_excluded_after_sigbus_regression(self):
        names = [x["name"] for x in self.mod.TARGETS]
        for wid in ("beta", "alpha", "bravo", "gamma"):
            for sub in ("logs", "net", "caches", "http", "cookies"):
                self.assertNotIn("wechat-%s/%s" % (wid, sub), names)
        self.assertIn("SIGBUS", read("Engine/.ram_apps.py"))

    def test_c05_policy_assignment(self):
        for x in self.mod.TARGETS:
            self.assertIn(x["policy"], ("writeback", "cache"), x["name"])
            if x["policy"] == "writeback":
                # 重要数据同时具备 30s 回写与关机 flush 契约
                self.assertTrue(x["name"].startswith(("qq/", "wechat-")) or
                                x["name"] == "workbuddy/app_support" or
                                x["name"] == "workbuddy/http", x["name"])
            else:
                self.assertGreater(x["max_mib"], 0, x["name"])
                self.assertGreater(x["max_age_hours"], 0, x["name"])

    def test_c06_boot_and_shutdown_wiring(self):
        plist = read("LaunchAgents/local.wb.chrome-ram-disk.plist")
        self.assertIn("__REPO__/Scripts/chrome_ram_disk.sh", plist)
        self.assertIn("<key>RunAtLoad</key>", plist)
        # Chrome 退出（删 SingletonLock）必须立即换链，不能等 300s 定时窗口
        self.assertIn("<string>watch-chrome</string>", plist)
        self.assertIn("<key>WatchPaths</key>", plist)
        self.assertIn("__HOME__/Library/Application Support/Google/Chrome/SingletonLock", plist)
        self.assertIn("<key>StartInterval</key>", plist)
        engine_w = read("Scripts/chrome_ram_disk.sh")
        self.assertIn("watch-chrome)", engine_w)
        self.assertIn("default_chrome_running || break", engine_w)
        self.assertIn("__REPO__/Engine/.ram_apps.py", read("LaunchAgents/local.wb.ram-apps.plist"))
        self.assertIn("<key>RunAtLoad</key>", read("LaunchAgents/local.wb.ram-apps.plist"))
        guard = read("Scripts/ram_shutdown_guard.swift")
        self.assertIn(".ram_writeback.py", guard)
        self.assertIn(".ram_apps.py", guard)
        self.assertIn('flushOne(reason, appsScript, "apps")', guard)

    def test_c07_entry_and_engine_wiring(self):
        entry = read("Scripts/内存盘.command")
        for token in ("apps plan", "apps migrate", "apps rollback", "apps restore-sensitive",
                      "apps flush", "apps clean", "apps env", "local.wb.ram-apps",
                      "local.wb.chrome-ram-disk", 'apps)                 shift; cmd_apps'):
            self.assertIn(token, entry)
        engine = read("Scripts/chrome_ram_disk.sh")
        self.assertIn("ensure_apps_daemon()", engine)
        self.assertIn("ensure_apps_daemon;", engine)
        self.assertIn('.ram_apps.py" --flush', engine)
        clean = read("Engine/.ram_cache_clean.py")
        self.assertIn("Apps/system/", clean)
        self.assertIn("Dev/go-build", clean)

    def test_c12_daemon_signal_constants_qualified(self):
        """回归：守护曾因裸 SIGTERM 未导入而启动即 NameError。"""
        s = read("Engine/.ram_apps.py")
        self.assertIn("(signal.SIGTERM, signal.SIGINT, signal.SIGHUP)", s)
        self.assertNotIn("for s in (SIGTERM,", s)
        soc = read("Engine/.ram_social.py")
        self.assertIn("(signal.SIGTERM, signal.SIGINT, signal.SIGHUP)", soc)
        self.assertNotIn("for s in (SIGTERM,", soc)

    def test_c08_hud_exposes_apps_metrics(self):
        hud = read("Engine/.ram_hud.py")
        self.assertIn("def apps_status():", hud)
        self.assertIn('"ram_apps_linked"', hud)
        self.assertIn('"ram_apps_total"', hud)

    def test_c09_wx_deep_filter_whitelist_blacklist_dedup(self):
        m = self.mod
        base = "/Containers/com.tencent.xinWeChat.beta/Data/Documents/xwechat_files/wxid_a"
        paths = [
            base + "/msg/video",
            base + "/msg/video/cache",          # 父子去重：被 /msg/video 覆盖
            base + "/msg/file",                 # level 0/1 跳过
            base + "/msg/attach",               # level 0 跳过
            base + "/db_storage/message",       # 黑名单
            base + "/favorite/cache",           # 黑名单路径段
            base + "/2026-12/image",            # 月份目录跳过
            base + "/avatar",
            base + "/emoticon",
            base + "/CloudKit/cache",           # 黑名单
        ]
        l0 = m.wx_filter_paths(base, paths, 0)
        self.assertEqual(l0, ["avatar", "emoticon"], l0)
        l1 = m.wx_filter_paths(base, paths, 1)
        self.assertEqual(l1, ["avatar", "emoticon", "msg/attach", "msg/video"], l1)
        l2 = m.wx_filter_paths(base, paths, 2)
        self.assertIn("msg/file", l2)
        self.assertIn("msg/attach", l2)
        self.assertNotIn("db_storage/message", l2)

    def test_c10_relative_symlink_depth(self):
        m = self.mod
        self.assertEqual(m.relative_symlink_target("avatar"), "../.wx_ramdisk/avatar")
        self.assertEqual(m.relative_symlink_target("msg/video"), "../../.wx_ramdisk/msg/video")
        self.assertEqual(m.relative_symlink_target("a/b/c/cache"),
                         "../../../../.wx_ramdisk/a/b/c/cache")

    def test_c11_lock_and_health_check_helpers(self):
        m = self.mod
        self.assertTrue(hasattr(m, "acquire_lock"))
        self.assertTrue(hasattr(m, "release_lock"))
        self.assertTrue(hasattr(m, "health_check"))
        self.assertIn("health_check(mnt)", read("Engine/.ram_apps.py"))
        self.assertIn("SKIP capacity %s", read("Engine/.ram_apps.py"))
        self.assertIn('apps)                 shift; cmd_apps "$@" ;;', read("Scripts/内存盘.command"))
        # health_check 只写+回读不 unlink（反复 unlink 同一路径会被安全删除门禁拦截导致守护退出）
        src = read("Engine/.ram_apps.py")
        hc = src[src.index("def health_check(mnt):"):src.index("_LEARN_MOD = None")]
        self.assertNotIn("os.unlink", hc)
        self.assertNotIn("os.remove", hc)
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, ".wb_ram_apps_health")
            self.assertTrue(m.health_check(td))
            self.assertTrue(os.path.isfile(p), "探针文件保留，不得被删")
            with open(p, encoding="utf-8") as f:
                self.assertEqual(f.read(), "ok")
            self.assertFalse(m.health_check(os.path.join(td, "missing-dir")), "不可写目录必须失败")


class TestRamAppsBehavior(unittest.TestCase):
    def setUp(self):
        self.mod = load_apps()
        self.tmp = tempfile.TemporaryDirectory()
        base = self.tmp.name
        self.m = self.mod
        # 隔离宿主可能设置的 GOCACHE 覆盖，保证 _live_go_cache 判定封闭
        self._env_gocache = os.environ.pop("WB_RAM_GOCACHE", None)
        self.m.HOME = base
        self.m.RAM_ROOT = os.path.join(base, "ram_apps")
        self.m.BACK_ROOT = os.path.join(base, "backing")
        self.m.ARCHIVE_PARENT = os.path.join(base, "archive")
        self.m.STATE = os.path.join(base, "state.json")
        self.m.PROJECTS_SETTINGS = os.path.join(base, "projects.json")
        self.m.AUTO_CLEAN_CONFIG = os.path.join(base, "auto_clean.json")
        self.m.LOG = os.path.join(base, "apps.log")
        self.m.GO_CACHE_RAM = os.path.join(base, "ram_go")
        self.m.ZSHRC = os.path.join(base, ".zshrc")
        self.m.GO_ENV = os.path.join(base, "go_env")
        self.m.MIN_BYTES = 1
        self.m.MAX_INTERVAL = 0
        os.makedirs(base, exist_ok=True)
        self.m.ram_mounted = lambda: True
        self.m.app_running = lambda app: False
        self.m.APP_PROCS = {}
        self.src = os.path.join(base, "src", "Logs")
        os.makedirs(self.src)
        with open(os.path.join(self.src, "a.log"), "wb") as f:
            f.write(b"important log line")
        self.t = self.m._target("qq/logs", self.src, "QQ", "QQ",
                                max_mib=1, max_age_hours=24)
        # 隔离：只让被测代码看到临时目标，禁止触碰真实 HOME
        self.m.TARGETS = [self.t]

    def tearDown(self):
        if self._env_gocache is not None:
            os.environ["WB_RAM_GOCACHE"] = self._env_gocache
        self.tmp.cleanup()

    def test_b01_migrate_flush_change_rollback(self):
        m, t = self.m, self.t
        self.assertEqual(m.migrate([t["name"]]), 0)
        self.assertTrue(m.linked(t["src"], t["ram"]))
        self.assertTrue(os.path.isfile(os.path.join(t["backing"], "a.log")))
        with open(os.path.join(t["src"], "a.log"), "ab") as f:
            f.write(b"new line")
        self.assertTrue(m.flush_target(t, force=True))
        with open(os.path.join(t["backing"], "a.log"), "rb") as f:
            self.assertEqual(f.read(), b"important log line" + b"new line")
        self.assertEqual(m.rollback([t["name"]]), 0)
        self.assertFalse(os.path.islink(t["src"]))
        self.assertTrue(os.path.isfile(os.path.join(t["src"], "a.log")))
        with open(os.path.join(t["src"], "a.log"), "rb") as f:
            self.assertEqual(f.read(), b"important log line" + b"new line")

    def test_b10_snapshot_seconds_and_backing_recorded(self):
        m, t = self.m, self.t
        for d, ns in ((os.path.join(self.tmp.name, "s1"), 1797685489628157307),
                      (os.path.join(self.tmp.name, "s2"), 1797685489000000000)):
            os.makedirs(d, exist_ok=True)
            p = os.path.join(d, "f.bin")
            with open(p, "wb") as f:
                f.write(b"x" * 32)
            os.utime(p, ns=(ns, ns))
        a = m.snapshot(os.path.join(self.tmp.name, "s1"))
        b = m.snapshot(os.path.join(self.tmp.name, "s2"))
        self.assertEqual(a["f.bin"], b["f.bin"], "apps 快照 mtime 必须为秒级")
        self.assertEqual(m.changed_bytes(a, b), 0,
                         "纳秒差异不得导致应用回写重复计数")
        self.assertEqual(m.migrate([t["name"]]), 0)
        with open(os.path.join(t["src"], "a.log"), "ab") as f:
            f.write(b"more-data")
        self.assertTrue(m.flush_target(t, force=True))
        bk = json.load(open(os.path.join(os.path.dirname(m.STATE),
                                         "ram_backing_io.json"), encoding="utf-8"))
        day = time.strftime("%F")
        self.assertGreaterEqual(bk["days"][day]["to_disk"], 9,
                                "apps 回写字节必须计入内存盘往真实磁盘流量")

    def test_b02_running_app_refuses_migration(self):
        m, t = self.m, self.t
        m.app_running = lambda app: True
        self.assertEqual(m.migrate([t["name"]]), 0)
        self.assertFalse(os.path.islink(t["src"]))
        self.assertTrue(os.path.isdir(self.src))

    def test_b03_cache_clean_respects_age_and_protected_files(self):
        m, t = self.m, self.t
        t["policy"] = "cache"
        self.assertEqual(m.migrate([t["name"]]), 0)
        old = os.path.join(t["ram"], "old.tmp")
        new = os.path.join(t["ram"], "new.tmp")
        for p in (old, new):
            with open(p, "wb") as f:
                f.write(b"x" * 1024)
        past = __import__("time").time() - 48 * 3600
        os.utime(old, (past, past))
        m.TARGETS = [t]
        res = m.clean_all(dry_run=False)
        self.assertIn(t["name"], res)
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(new))
        self.assertTrue(os.path.exists(os.path.join(t["ram"], "a.log")))

    def test_b04_writeback_without_cleanup_rule_never_deletes(self):
        m, t = self.m, self.t
        t["max_age_hours"] = 0
        t["max_mib"] = 0
        self.assertEqual(m.migrate([t["name"]]), 0)
        old = os.path.join(t["ram"], "a.log")
        past = __import__("time").time() - 999 * 3600
        os.utime(old, (past, past))
        m.TARGETS = [t]
        self.assertEqual(m.clean_all(), {})
        self.assertTrue(os.path.exists(old))

    def test_b05_env_block_idempotent_and_removable(self):
        m = self.m
        def zshrc():
            with open(m.ZSHRC, encoding="utf-8") as f:
                return f.read()
        self.assertTrue(m.sync_env(True))
        self.assertEqual(m.sync_env(True), True)
        self.assertEqual(zshrc().count(m.ENV_BEGIN), 1)
        self.assertIn("GOCACHE", zshrc())
        self.assertTrue(m.sync_go_env(True))
        with open(m.GO_ENV, encoding="utf-8") as f:
            self.assertIn("GOCACHE=" + m.GO_CACHE_RAM, f.read())
        self.assertTrue(m.sync_go_env(True))
        self.assertTrue(m.sync_env(False))
        self.assertNotIn("GOCACHE", zshrc())
        self.assertTrue(m.sync_go_env(False))
        with open(m.GO_ENV, encoding="utf-8") as f:
            self.assertNotIn("GOCACHE", f.read())

    def test_b07_stale_lock_reclaimed_and_daemon_lock_isolated(self):
        m = self.m
        lock = m.STATE + ".lock"
        dlock = m.STATE + ".daemon.lock"
        os.makedirs(lock, exist_ok=True)
        with open(os.path.join(lock, "pid"), "w", encoding="utf-8") as f:
            f.write("99999999")
        self.assertEqual(m.acquire_lock(lock), lock)  # 陈旧锁接管
        self.assertIsNone(m.acquire_lock(lock))       # 活进程持锁拒绝
        self.assertEqual(m.acquire_lock(dlock), dlock)  # 守护锁独立
        m.release_lock(lock)
        m.release_lock(dlock)
        self.assertEqual(m.acquire_lock(lock), lock)

    def test_b06_plan_reports_linked_and_running(self):
        m, t = self.m, self.t
        m.TARGETS = [t]
        env = dict(os.environ)
        env["WB_RAM_SETTINGS"] = os.path.join(
            tempfile.gettempdir(), "ramcm-test-empty-settings-%d.json" % os.getpid())
        r = subprocess.run([sys.executable, "-B", APPS_PY, "--plan"],
                           capture_output=True, text=True, timeout=10, env=env)
        # 子进程使用隔离的临时 settings，不把真实机器动态用户目录计入固定清单
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertEqual(d["targets"], 32)
        self.assertIn("items", d)
        self.assertEqual(len(d.get("sensitive_local", [])), 5)
        snames = {x["name"] for x in d["sensitive_local"]}
        self.assertIn("workbuddy/http", snames)
        # 敏感状态目录不得出现在可迁移 target 清单（历史已迁移项由 restore_sensitive_local 还原）
        self.assertFalse(snames & {x["name"] for x in d.get("items", [])},
                         "重要状态目录不得作为普通内存盘 target 纳管")

    def test_b08_capacity_guard_skips_oversized_target(self):
        m, t = self.m, self.t
        with open(os.path.join(t["src"], "big.bin"), "wb") as f:
            f.write(b"x" * (1024 * 1024))
        m.ram_avail_bytes = lambda: 512 * 1024  # 可用 0.5 MiB，目标 1 MiB
        self.assertEqual(m.migrate([t["name"]]), 1)
        self.assertFalse(os.path.islink(t["src"]))
        self.assertTrue(os.path.isfile(os.path.join(t["src"], "big.bin")))


    def test_b09_power_loss_empty_ram_restores_backing(self):
        m, t = self.m, self.t
        self.assertEqual(m.migrate([t["name"]]), 0)
        self.assertTrue(os.path.isfile(os.path.join(t["backing"], "a.log")))
        # 模拟突然断电重启：RAM 副本为空、backing 完整
        for name in os.listdir(t["ram"]):
            os.unlink(os.path.join(t["ram"], name))
        self.assertTrue(m.flush_target(t, force=True), "ensure_target 已先回灌，flush 正常完成")
        self.assertTrue(os.path.isfile(os.path.join(t["ram"], "a.log")), "应先从 backing 回灌")
        self.assertTrue(os.path.isfile(os.path.join(t["backing"], "a.log")), "backing 不得被清空")
        # 即使 ensure_target 被绕过，flush_target 自身也必须保护 backing
        for name in os.listdir(t["ram"]):
            os.unlink(os.path.join(t["ram"], name))
        orig_ensure = m.ensure_target
        try:
            m.ensure_target = lambda target: (True, "ok")
            self.assertFalse(m.flush_target(t, force=True))
            self.assertTrue(os.path.isfile(os.path.join(t["backing"], "a.log")), "backing 不得被清空")
            self.assertTrue(os.path.isfile(os.path.join(t["ram"], "a.log")), "guard 应回灌 RAM")
        finally:
            m.ensure_target = orig_ensure

    def test_b11_env_sync_never_writes_dead_target(self):
        """B11：目标卷未挂载时 sync_env/sync_go_env 不得写入死路径。"""
        m = self.m
        dead = "/Volumes/WB_FakeVol/go-build"  # 任何机器都不会挂载的假卷
        saved = (m.GO_CACHE_RAM, m.MNT, os.environ.get("WB_VRAM_MNT"))
        # 把回退链全部候选（覆盖值/显存卷/内存盘）都置死，确保"无活目标"
        m.GO_CACHE_RAM = dead
        m.MNT = "/Volumes/WB_FakeVol2"
        os.environ["WB_VRAM_MNT"] = "/Volumes/WB_FakeVol"
        try:
            self.assertIsNone(m.env_block())
            self.assertTrue(m.sync_env(True))
            with open(m.ZSHRC, encoding="utf-8") as f:
                self.assertNotIn(m.ENV_BEGIN, f.read())
            self.assertTrue(m.sync_go_env(True))
            if os.path.exists(m.GO_ENV):
                with open(m.GO_ENV, encoding="utf-8") as f:
                    self.assertNotIn("GOCACHE", f.read(), "目标死时不得写入 go env 文件")
        finally:
            m.GO_CACHE_RAM, m.MNT, env_vram = saved
            if env_vram is None:
                os.environ.pop("WB_VRAM_MNT", None)
            else:
                os.environ["WB_VRAM_MNT"] = env_vram

    def test_b12_env_sync_shadows_user_gocache_lines(self):
        """B12：受管块之外的用户 GOCACHE= 行（可能是死卷历史值）注释掉，保证受管块生效。"""
        m = self.m
        with open(m.ZSHRC, "w", encoding="utf-8") as f:
            f.write('export GOCACHE="/Volumes/WB_FakeVol/go-build"\n')
            f.write("export EDITOR=vim\n")
        self.assertTrue(m.sync_env(True))
        with open(m.ZSHRC, encoding="utf-8") as f:
            s = f.read()
        self.assertEqual(s.count(m.ENV_BEGIN), 1)
        self.assertEqual(s.count("WB_RAM_GOCACHE_OFF"), 1, "用户死路径行应被注释一次")
        self.assertEqual(s.count("\nexport GOCACHE="), 1, "全文件只允许受管块内 1 行生效")
        self.assertIn("export EDITOR=vim", s, "无关行不得动")
        self.assertTrue(m.sync_env(True), "二次写入必须幂等")
        with open(m.ZSHRC, encoding="utf-8") as f:
            self.assertEqual(f.read().count("WB_RAM_GOCACHE_OFF"), 1)
        # 撤销：块移除后注释行保留（只撤销受管值，不恢复死值）
        self.assertTrue(m.sync_env(False))
        with open(m.ZSHRC, encoding="utf-8") as f:
            s2 = f.read()
        self.assertNotIn(m.ENV_BEGIN, s2)
        self.assertIn("WB_RAM_GOCACHE_OFF", s2)
        for ln in s2.splitlines():
            if "WB_FakeVol" in ln:
                self.assertTrue(ln.lstrip().startswith("#"),
                                "死路径只允许存在于注释行: %s" % ln)

    def test_b13_go_env_dead_target_stripped_not_written(self):
        """B13：go env 文件历史死值必须被移除而非保留/复写。"""
        m = self.m
        with open(m.GO_ENV, "w", encoding="utf-8") as f:
            f.write("GOCACHE=/Volumes/WB_FakeVol/go-build\n")
        self.assertTrue(m.sync_go_env(False))
        with open(m.GO_ENV, encoding="utf-8") as f:
            self.assertNotIn("GOCACHE", f.read())
        saved = (m.GO_CACHE_RAM, m.MNT, os.environ.get("WB_VRAM_MNT"))
        m.GO_CACHE_RAM = "/Volumes/WB_FakeVol/go-build"
        m.MNT = "/Volumes/WB_FakeVol2"
        os.environ["WB_VRAM_MNT"] = "/Volumes/WB_FakeVol"
        try:
            self.assertTrue(m.sync_go_env(True))
            with open(m.GO_ENV, encoding="utf-8") as f:
                self.assertNotIn("GOCACHE", f.read(), "目标死时不得写入")
        finally:
            m.GO_CACHE_RAM, m.MNT, env_vram = saved
            if env_vram is None:
                os.environ.pop("WB_VRAM_MNT", None)
            else:
                os.environ["WB_VRAM_MNT"] = env_vram

    def _setup_fallback_cache(self, count=8, size=1048576, age_sec=0):
        """构造显存离线、GOCACHE 回退内存盘的场景，返回 (m, 回退目录, 文件列表)。"""
        m = self.m
        ram = tempfile.mkdtemp(prefix="ramfb_", dir=self.tmp.name)
        go = os.path.join(ram, "Dev", "go-build")
        os.makedirs(go, exist_ok=True)
        saved = (m.GO_CACHE_RAM, m.MNT, os.environ.get("WB_VRAM_MNT"),
                 m.GO_CACHE_FALLBACK_CAP_MIB, m.GO_CACHE_FALLBACK_TTL_H)
        m.GO_CACHE_RAM = "/Volumes/WB_FakeVol/gocache-local"  # 显存卷离线
        m.MNT = ram
        os.environ["WB_VRAM_MNT"] = "/Volumes/WB_FakeVol"
        paths = []
        past = time.time() - age_sec
        for i in range(count):
            p = os.path.join(go, "cache-%02d" % i)
            with open(p, "wb") as f:
                f.write(b"x" * size)
            if age_sec:
                os.utime(p, (past, past))
            paths.append(p)
        self.addCleanup(lambda: self._restore_fallback(saved))
        return m, go, paths

    def _restore_fallback(self, saved):
        m = self.m
        m.GO_CACHE_RAM, m.MNT, env_vram, cap, ttl = saved
        if env_vram is None:
            os.environ.pop("WB_VRAM_MNT", None)
        else:
            os.environ["WB_VRAM_MNT"] = env_vram
        m.GO_CACHE_FALLBACK_CAP_MIB, m.GO_CACHE_FALLBACK_TTL_H = cap, ttl

    def test_b14_fallback_go_cache_cleanup_cap_ttl_and_high_water(self):
        """B14：显存离线回退内存盘 → 按动态上限/老化清理，低水位加码，干跑不删。"""
        m, go, paths = self._setup_fallback_cache(count=8, age_sec=40000)
        m.GO_CACHE_FALLBACK_TTL_H = 1000.0  # 隔离 TTL，单测容量上限
        m.GO_CACHE_FALLBACK_CAP_MIB = 3.0
        self.assertEqual(m._live_go_cache(), go)
        self.assertTrue(m._is_go_cache_fallback(go))
        dry = m._go_cache_cleanup(dry_run=True)
        self.assertGreater(dry["go-build"]["deleted_files"], 0, "干跑应报告待删")
        self.assertEqual(len([p for p in paths if os.path.exists(p)]), 8, "干跑不得真实删除")
        res = m._go_cache_cleanup()
        gb = res["go-build"]
        self.assertTrue(gb["fallback"])
        self.assertEqual(gb["cap_mib"], 3.0)
        self.assertGreaterEqual(gb["deleted_files"], 5)
        remain = [p for p in paths if os.path.exists(p)]
        self.assertLessEqual(len(remain), 3, "回退缓存应压到动态上限内")
        # 低可用水位（<25%）：额外释放，几乎清空回退缓存
        m2, go2, paths2 = self._setup_fallback_cache(count=6, age_sec=40000)
        m2.GO_CACHE_FALLBACK_TTL_H = 1000.0
        m2.GO_CACHE_FALLBACK_CAP_MIB = 3.0
        st = types.SimpleNamespace(f_blocks=88 * 1024, f_bavail=4 * 1024, f_frsize=1024)
        with mock.patch("os.statvfs", return_value=st):
            res2 = m2._go_cache_cleanup()
        self.assertEqual(res2["go-build"]["deleted_files"], 6, "低水位应额外释放到安全线")
        self.assertEqual([p for p in paths2 if os.path.exists(p)], [])

    def test_b15_vram_online_no_fallback_cleanup(self):
        """B15：显存在线目标不按内存盘回退阈值清理，新鲜缓存不动。"""
        m = self.m
        vram = os.path.join(self.tmp.name, "vram_online")
        go = os.path.join(vram, "gocache-local")
        os.makedirs(go, exist_ok=True)
        saved = (m.GO_CACHE_RAM, m.MNT, os.environ.get("WB_VRAM_MNT"))
        m.GO_CACHE_RAM = go
        m.MNT = os.path.join(self.tmp.name, "ramfb2")
        os.environ["WB_VRAM_MNT"] = vram
        try:
            self.assertEqual(m._live_go_cache(), go)
            self.assertFalse(m._is_go_cache_fallback(go))
            p = os.path.join(go, "fresh")
            with open(p, "wb") as f:
                f.write(b"x" * 4096)
            self.assertEqual(m._go_cache_cleanup(), {}, "新鲜显存缓存不得清理")
            self.assertTrue(os.path.exists(p))
        finally:
            m.GO_CACHE_RAM, m.MNT, env_vram = saved
            if env_vram is None:
                os.environ.pop("WB_VRAM_MNT", None)
            else:
                os.environ["WB_VRAM_MNT"] = env_vram

    def test_b16_smart_and_manual_clean_include_fallback(self):
        """B16：smart_clean_all 与 clean_all 都纳入回退缓存清理（此前完全遗漏）。"""
        m, go, paths = self._setup_fallback_cache(count=6)
        m.GO_CACHE_FALLBACK_TTL_H = 1000.0
        m.GO_CACHE_FALLBACK_CAP_MIB = 2.0
        saved_targets = m.TARGETS
        m.TARGETS = []
        try:
            r1 = m.smart_clean_all()
            self.assertIn("go-build", r1, "守护智能清理必须包含回退缓存")
            self.assertTrue(r1["go-build"]["fallback"])
            self.assertLessEqual(len([p for p in paths if os.path.exists(p)]), 2)
            # 再灌入超出上限，验证手动 clean_all(only_names={'go-build'}) 也生效
            for i in range(4):
                with open(os.path.join(go, "manual-%d" % i), "wb") as f:
                    f.write(b"x" * 1048576)
            r2 = m.clean_all(only_names={"go-build"})
            self.assertIn("go-build", r2)
            self.assertLessEqual(len(os.listdir(go)), 2, "手动清理应同样收紧到上限")
        finally:
            m.TARGETS = saved_targets


class TestSensitiveLocalState(unittest.TestCase):
    """重要状态目录永驻真实磁盘：已迁移的 symlink 安全还原且不丢最新数据。"""

    @classmethod
    def setUpClass(cls):
        cls.m = load_apps()

    def _with_env(self, base, running=False):
        m = self.m
        orig = (m._app_dir, m.RAM_ROOT, m.BACK_ROOT, m.app_running, m._record_backing,
                m.HOME, m.RAM_HOME)
        m._app_dir = lambda bundle: os.path.join(base, "qq")
        m.RAM_ROOT = os.path.join(base, "ram")
        m.BACK_ROOT = os.path.join(base, "back")
        m.HOME = os.path.join(base, "home")
        m.RAM_HOME = os.path.join(base, "ramhome")
        os.makedirs(m.HOME, exist_ok=True)
        m.app_running = lambda app: running
        rec = []
        m._record_backing = lambda to_disk=0, from_disk=0: rec.append((to_disk, from_disk))
        return orig, rec

    def _seed(self):
        m = self.m
        specs = m.sensitive_local_targets()
        for t in specs:
            os.makedirs(os.path.join(t["backing"]), exist_ok=True)
            os.makedirs(os.path.join(t["ram"]), exist_ok=True)
            with open(os.path.join(t["backing"], "a.bin"), "wb") as f:
                f.write(b"old")
            with open(os.path.join(t["ram"], "a.bin"), "wb") as f:
                f.write(b"new-latest-data")
            os.makedirs(os.path.dirname(t["src"]), exist_ok=True)
            os.symlink(t["ram"], t["src"])
        return specs

    def test_s01_restore_sensitive_roundtrip(self):
        import contextlib
        import io
        m = self.m
        with tempfile.TemporaryDirectory() as base:
            orig, rec = self._with_env(base)
            try:
                specs = self._seed()
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = m.restore_sensitive_local()
                self.assertEqual(rc, 0, buf.getvalue())
                out = buf.getvalue()
                self.assertIn("SENSITIVE_SUMMARY restored=5 skipped=0 failures=0", out)
                for t in specs:
                    self.assertFalse(os.path.islink(t["src"]), t["name"])
                    self.assertTrue(os.path.isdir(t["src"]), t["name"])
                    with open(os.path.join(t["src"], "a.bin"), "rb") as f:
                        self.assertEqual(f.read(), b"new-latest-data", t["name"])
                    self.assertFalse(os.path.exists(t["ram"]), t["name"])
                    self.assertFalse(os.path.exists(t["backing"]), t["name"])
                # 最新内存盘数据同步到真实磁盘，记录 backing 写入
                self.assertGreaterEqual(sum(x[0] for x in rec), 15 * 5)
                # 幂等：再次执行为 already-local
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    self.assertEqual(m.restore_sensitive_local(), 0)
                self.assertIn("SENSITIVE_SUMMARY restored=0 skipped=5 failures=0", buf.getvalue())
            finally:
                (m._app_dir, m.RAM_ROOT, m.BACK_ROOT, m.app_running, m._record_backing,
                 m.HOME, m.RAM_HOME) = orig

    def test_s02_restore_sensitive_skips_running_app(self):
        import contextlib
        import io
        m = self.m
        with tempfile.TemporaryDirectory() as base:
            orig, rec = self._with_env(base, running=True)
            try:
                specs = self._seed()
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = m.restore_sensitive_local(dry_run=True)
                self.assertEqual(rc, 0, buf.getvalue())
                self.assertIn("SENSITIVE_SUMMARY restored=0 skipped=5 failures=0", buf.getvalue())
                self.assertEqual(rec, [])
                for t in specs:
                    self.assertTrue(os.path.islink(t["src"]), t["name"])
                    self.assertTrue(os.path.exists(t["backing"]), t["name"])
            finally:
                (m._app_dir, m.RAM_ROOT, m.BACK_ROOT, m.app_running, m._record_backing,
                 m.HOME, m.RAM_HOME) = orig


class TestChromeExitSwitch(unittest.TestCase):
    """c08：Chrome 退出边沿 1s 内触发 chrome_ram_disk.sh ensure（换链不被重开抢跑）。"""

    def test_c08_chrome_exit_edge_triggers_ensure_once(self):
        spec = importlib.util.spec_from_file_location("wb_apps_mod", APPS_PY)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        calls = []
        state = {"ensure": b""}

        class FakePopen:
            def __init__(self, cmd, **kw):
                calls.append((cmd, kw))

        class FakeRun:
            def __init__(self, out):
                self.stdout = out

        def fake_run(cmd, *a, **k):
            if "chrome_ram_disk.sh ensure" in " ".join(cmd):
                return FakeRun(state["ensure"])
            return FakeRun(b"")

        old_sub, old_running = m.subprocess, m.chrome_running
        try:
            m.subprocess = types.SimpleNamespace(Popen=FakePopen, run=fake_run,
                                                DEVNULL=subprocess.DEVNULL, PIPE=subprocess.PIPE)
            m.chrome_running = lambda: True
            self.assertTrue(m.chrome_exit_tick(True), "运行中不触发")
            self.assertEqual(calls, [])
            m.chrome_running = lambda: False
            self.assertFalse(m.chrome_exit_tick(True), "运行→退出必须触发")
            self.assertEqual(len(calls), 1)
            cmd, kw = calls[0]
            self.assertEqual(cmd[0], "/bin/bash")
            self.assertEqual(cmd[-1], "ensure")
            self.assertTrue(cmd[1].endswith("chrome_ram_disk.sh"))
            self.assertTrue(kw.get("start_new_session"))
            self.assertFalse(m.chrome_exit_tick(False), "持续未运行不得重复触发")
            self.assertEqual(len(calls), 1)
            # 已有 ensure 在跑时不得并发启动第二个
            state["ensure"] = b"999 bash chrome_ram_disk.sh ensure\n"
            self.assertFalse(m.chrome_exit_tick(True))
            self.assertEqual(len(calls), 1, "并发 ensure 必须去重")
            state["ensure"] = b""
            self.assertFalse(m.chrome_exit_tick(True))
            self.assertEqual(len(calls), 2, "ensure 完成后再次退出必须可触发")
        finally:
            m.subprocess, m.chrome_running = old_sub, old_running
        src = read("Engine/.ram_apps.py")
        self.assertIn("chrome_prev = chrome_exit_tick(chrome_prev)", src)


class TestVolatileLogRotation(unittest.TestCase):
    """用户纳入混合目录的有界日志轮转 + 与 Chrome 解耦的独立清理通道。"""

    def test_v01_contracts(self):
        apps = read("Engine/.ram_apps.py")
        sh = read("Scripts/chrome_ram_disk.sh")
        for tok in ('VOLATILE_LOG_MAX_MIB = int(os.environ.get("WB_RAM_VOLATILE_LOG_MAX_MIB", "128"))',
                    'VOLATILE_LOG_MAX_AGE_HOURS = float(os.environ.get("WB_RAM_VOLATILE_LOG_MAX_AGE_HOURS", "48"))',
                    '".log,.old.log"', 't["clean_suffixes"] = VOLATILE_LOG_SUFFIXES',
                    't["volatile"] = True', "if suffixes and not fn.lower().endswith(suffixes):",
                    "def rotate_volatile_logs(", '"--rotate-logs"',
                    "rotate_volatile_logs(dry_run=a.dry_run)",
                    "                    rotate_volatile_logs()",
                    'if t.get("volatile"):'):
            self.assertIn(tok, apps, tok)
        for tok in ("trim_volatile()", "  trim)", "VOLATILE_MAX_MIB=",
                    "volatile_max_mib=%s", "volatile_trim_ready=1",
                    "--rotate-logs", "独立可变区轮转"):
            self.assertIn(tok, sh, tok)
        self.assertGreaterEqual(sh.count("trim_volatile"), 4, "ensure 三处 + 定义 + trim")
        self.assertIn("不检查 Chrome", sh)
        rc = subprocess.run(["/bin/bash", "-n", os.path.join(ROOT, "Scripts", "chrome_ram_disk.sh")],
                            capture_output=True)
        self.assertEqual(rc.returncode, 0, rc.stderr.decode("utf-8", "ignore"))

    def test_v02_clean_target_only_rotates_log_suffixes(self):
        m = load_apps()
        tmp = tempfile.mkdtemp(prefix="ramcm-vrot-")
        try:
            old_mounted = m.ram_mounted
            m.ram_mounted = lambda: True
            now = time.time()
            for name, age_h, mib in (("a.old.log", 72, 1), ("b.log", 72, 0.8),
                                     ("c.log", 1, 0.5), ("session.jsonl", 100, 2),
                                     ("state.db", 100, 2), ("note.txt", 100, 1)):
                p = os.path.join(tmp, name)
                with open(p, "wb") as f:
                    f.truncate(int(mib * 1048576))
                ts = now - age_h * 3600
                os.utime(p, (ts, ts))
            t = {"ram": tmp, "max_age_hours": 48, "max_mib": 128,
                 "clean_suffixes": (".log", ".old.log")}
            d, mb = m.clean_target(t)
            self.assertEqual(d, 2, "仅删除 2 个超龄日志")
            self.assertGreater(mb, 1.7)
            for keep in ("c.log", "session.jsonl", "state.db", "note.txt"):
                self.assertTrue(os.path.isfile(os.path.join(tmp, keep)), keep)
            # 超量（上限 0.4 MiB）：按 mtime 从旧到新删日志，非日志仍不动
            d2, _ = m.clean_target(t, max_age_hours=0, max_mib=0.4)
            self.assertEqual(d2, 1, "c.log 0.5MiB 超 0.4MiB 上限须被删")
            for keep in ("session.jsonl", "state.db", "note.txt"):
                self.assertTrue(os.path.isfile(os.path.join(tmp, keep)), keep)
        finally:
            m.ram_mounted = old_mounted
            shutil.rmtree(tmp, ignore_errors=True)

    def test_v03_rotate_cli_without_chrome(self):
        tmp = tempfile.mkdtemp(prefix="ramcm-vcli-")
        try:
            home = os.path.join(tmp, "home")
            mnt = os.path.join(tmp, "mnt")
            src = os.path.join(home, ".workbuddy", "logs")
            ram = os.path.join(mnt, "Apps", "user_auto_test01")
            os.makedirs(os.path.dirname(src), exist_ok=True)
            os.makedirs(ram, exist_ok=True)
            os.symlink(ram, src)
            now = time.time()
            for name, age_h, mib in (("old.old.log", 72, 0.8), ("mid.log", 30, 0.8),
                                     ("new.log", 1, 0.4), ("history.jsonl", 100, 2),
                                     ("auth.db", 100, 2)):
                p = os.path.join(ram, name)
                with open(p, "wb") as f:
                    f.truncate(int(mib * 1048576))
                ts = now - age_h * 3600
                os.utime(p, (ts, ts))
            settings = os.path.join(tmp, "settings.json")
            with open(settings, "w", encoding="utf-8") as f:
                json.dump({"user_folders": {"test01": {
                    "enabled": True, "path": src, "policy": "cache",
                    "app": "WorkBuddy", "title": "Test Logs"}}}, f)
            env = dict(os.environ)
            env.update({"HOME": home, "WB_RAM_HOME": os.path.join(tmp, "state"),
                        "WB_RAM_MNT": mnt, "WB_RAM_SETTINGS": settings,
                        "WB_RAM_AUTO_CLEAN": os.path.join(tmp, "auto_clean.json"),
                        "WB_RAM_VOLATILE_LOG_MAX_MIB": "1",
                        "WB_RAM_VOLATILE_LOG_MAX_AGE_HOURS": "48",
                        "WB_RAM_TEST_NO_CHROME": "1"})
            r = subprocess.run(["/usr/bin/python3", "-I", "-B", APPS_PY, "--rotate-logs"],
                               env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            res = json.loads(r.stdout)
            self.assertIn("user/auto_test01", res)
            self.assertGreaterEqual(res["user/auto_test01"]["deleted_files"], 2)
            self.assertFalse(os.path.exists(os.path.join(ram, "old.old.log")))
            self.assertTrue(os.path.isfile(os.path.join(ram, "new.log")))
            self.assertTrue(os.path.isfile(os.path.join(ram, "history.jsonl")))
            self.assertTrue(os.path.isfile(os.path.join(ram, "auth.db")))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_v04_conversation_logs_never_rotated(self):
        """会话/凭据等目录下的 .log 文件即使超龄/超量也绝不删除（v03 后缀白名单补齐路径保护）。"""
        import importlib.util
        tmp = tempfile.mkdtemp(prefix="ramcm-conv-")
        try:
            sp = importlib.util.spec_from_file_location("wb_apps_v04", APPS_PY)
            m = importlib.util.module_from_spec(sp)
            sp.loader.exec_module(m)
            now = time.time()
            keepers = ["sdk/conversations/chat.log", "sessions/s1.log",
                       "projects/workspace/run.log", "auth/login.log"]
            victims = ["2026-12-20/daemon.log", "startup/old.old.log"]
            for rel in keepers + victims:
                p = os.path.join(tmp, rel)
                os.makedirs(os.path.dirname(p), exist_ok=True)
                with open(p, "wb") as f:
                    f.truncate(1024 * 512)
                ts = now - 96 * 3600
                os.utime(p, (ts, ts))
            # volatile_volume=True 让 clean_target 不依赖宿主是否挂载内存盘，仅验证路径保护与后缀轮转
            t = {"ram": tmp, "max_age_hours": 48, "max_mib": 0.1, "volatile_volume": True,
                 "clean_suffixes": (".log", ".old.log")}
            d, _ = m.clean_target(t)
            self.assertEqual(d, len(victims), "仅轮转普通运行日志")
            for rel in keepers:
                self.assertTrue(os.path.isfile(os.path.join(tmp, rel)), "会话/凭据路径须保护：" + rel)
            for rel in victims:
                self.assertFalse(os.path.exists(os.path.join(tmp, rel)), rel)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestPartitionSwitchCooldown(unittest.TestCase):
    def test_c09_partition_switch_fail_cooldown(self):
        """P80：分区切换失败后 300s 冷却，禁止每轮反复建删临时卷与刷错误日志。"""
        m = load_apps()
        src = read("Engine/.ram_apps.py")
        self.assertIn("_PARTITION_SWITCH_FAIL_AT", src)
        self.assertIn("_PARTITION_SWITCH_FAIL_COOLDOWN = 300.0", src)
        m._PARTITION_SWITCH_FAIL_AT.clear()
        m._PARTITION_SWITCH_LAST.clear()
        m._partition_mod = lambda: type("PM", (), {
            "policies": lambda self, idx=None: {"Dev": {"vol_key": "dev"}},
            "load_index": lambda self: {},
        })()
        m.app_running = lambda app: False
        m._partition_needs_switch = lambda app, tgs, idx, pm: True
        orig = m.TARGETS
        m.TARGETS = [{"key": "dev_npm", "app": "Dev", "src": "/nonexistent/src"}]
        try:
            now = time.time()
            m._PARTITION_SWITCH_LAST["Dev"] = now - 40
            m._PARTITION_SWITCH_FAIL_AT["Dev"] = now - 10
            r = m.partition_switch_tick(now=now)
            self.assertEqual(r["failed"], [])
            self.assertIn({"app": "Dev", "reason": "fail_cooldown"}, r["skipped"])
        finally:
            m.TARGETS = orig
            m._PARTITION_SWITCH_FAIL_AT.clear()

    def test_self_log_bounded_rotation_two_instances(self):
        """自身运行日志有界截断：两个阈值边界逐点覆盖，未超不动、超限保留尾部。"""
        m = load_apps()
        m.LOG = os.path.join(tempfile.mkdtemp(prefix="wb-apps-log-"), "self.log")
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

        # UTF-8 多行边界：截断不得落在中文字符中间，且保留完整尾部行
        m.SELF_LOG_MAX_BYTES = 200
        m.SELF_LOG_KEEP_BYTES = 179
        lines = ["第一行中文日志内容" * 3, "第二行中文日志内容" * 3, "第三行中文日志内容" * 3]
        with open(m.LOG, "wb") as f:
            f.write(("\n".join(lines) + "\n").encode("utf-8"))
        r2 = m.rotate_self_log()
        self.assertTrue(r2["rotated"])
        left = open(m.LOG, "rb").read().decode("utf-8")
        self.assertEqual(left, "\n".join(lines[1:]) + "\n", left)


class TestDevDedupRegression(unittest.TestCase):
    """V33-1/2：Dev 发现按 name 去重与 _discovered_targets 单一 target 回归。"""

    def test_v33_01_discover_dedups_same_name_keeps_higher_confidence(self):
        """V33-1：同 name 双路径（conf 1 vs 2）→ 仅 1 项，选中高 confidence 且合并 verified_by。"""
        tmp = tempfile.mkdtemp(prefix="wb_disc_dedup_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        p1 = os.path.join(tmp, "low", "Cache")
        p2 = os.path.join(tmp, "high", "Cache")
        os.makedirs(p1)
        os.makedirs(p2)
        spec = importlib.util.spec_from_file_location(
            "wb_dev_discover_v33", os.path.join(ROOT, "Engine", ".ram_dev_discover.py"))
        d = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(d)
        d.CACHE_FILE = os.path.join(tmp, "dev_discovered.json")
        d.TTL = 300
        d._config_paths = lambda: []
        d._env_paths = lambda: []
        d._app_internal_paths = lambda: []
        d.installed_app_candidates = lambda: []
        d._catalog_paths = lambda: [
            {"name": "dev/auto_app_dup", "path": p1, "confidence": 1, "verified_by": ["v1"]},
            {"name": "dev/auto_app_dup", "path": p2, "confidence": 2, "verified_by": ["v2"]},
        ]
        found = d.discover(force=True, include_apps=False)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["path"], p2)
        self.assertIn("v1", found[0]["verified_by"])
        self.assertIn("v2", found[0]["verified_by"])

    def test_v33_02_discovered_targets_single_target_for_duplicate_found(self):
        """V33-2：_discovered_targets 读重复 found → 仅生成 1 个 target。"""
        tmp = tempfile.mkdtemp(prefix="wb_disc_targets_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        p1 = os.path.join(tmp, "low", "Cache")
        p2 = os.path.join(tmp, "high", "Cache")
        os.makedirs(p1)
        os.makedirs(p2)
        cache = os.path.join(tmp, "dev_discovered.json")
        with open(cache, "w", encoding="utf-8") as f:
            json.dump({"ts": time.time(), "found": [
                {"name": "dev/auto_app_dup", "path": p1},
                {"name": "dev/auto_app_dup", "path": p2},
            ]}, f)
        bak = os.environ.get("WB_RAM_DEV_DISCOVER_CACHE")
        os.environ["WB_RAM_DEV_DISCOVER_CACHE"] = cache
        self.addCleanup(lambda: os.environ.pop("WB_RAM_DEV_DISCOVER_CACHE", None)
                        if bak is None else os.environ.__setitem__("WB_RAM_DEV_DISCOVER_CACHE", bak))
        m = load_apps()
        m.HOME = tmp
        m.RAM_ROOT = os.path.join(tmp, "ram_apps")
        targets = m._discovered_targets([])
        self.assertEqual([t["name"] for t in targets], ["dev/auto_app_dup"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
