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
        cls.mod = load_apps()

    def test_c01_target_inventory_complete(self):
        t = self.mod.TARGETS
        groups = {}
        for x in t:
            groups[x["group"]] = groups.get(x["group"], 0) + 1
        self.assertEqual(groups, {"QQ": 4, "WorkBuddy": 5, "系统缓存": 7,
                                  "开发缓存": 12, "Safari": 2}, groups)
        self.assertEqual(len(t), 30)
        # Chrome 缓存统一由 chrome_ram_disk.sh 管理，禁止 apps 再纳管 ~/Library/Caches/Google/Chrome
        self.assertNotIn("system/chrome_caches", {x["name"] for x in t})
        self.assertFalse(any(x["src"].rstrip("/").endswith("Library/Caches/Google/Chrome")
                             for x in t))
        # 重要状态目录（Cookie/偏好/窗口状态/HTTPStorages）永不纳管
        sensitive = {x[0] for x in self.mod.SENSITIVE_LOCAL}
        self.assertEqual(sensitive, {"qq/cookies", "qq/saved_state", "qq/prefs", "qq/http"})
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
        for wid in ("yo", "tang", "yoxiao", "zhq"):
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
        base = "/Containers/com.tencent.xinWeChat.yo/Data/Documents/xwechat_files/wxid_a"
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
        self.m.HOME = base
        self.m.RAM_ROOT = os.path.join(base, "ram_apps")
        self.m.BACK_ROOT = os.path.join(base, "backing")
        self.m.ARCHIVE_PARENT = os.path.join(base, "archive")
        self.m.STATE = os.path.join(base, "state.json")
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
        r = subprocess.run([sys.executable, "-B", APPS_PY, "--plan"],
                           capture_output=True, text=True, timeout=10)
        # 子进程使用真实 HOME，只校验 JSON 结构与目标总数，不触碰真实目录
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertEqual(d["targets"], 30)
        self.assertIn("items", d)
        self.assertEqual(len(d.get("sensitive_local", [])), 4)
        self.assertTrue(all(not x["linked"] for x in d["sensitive_local"]),
                        "重要状态目录不得链接到内存盘")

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


class TestSensitiveLocalState(unittest.TestCase):
    """重要状态目录永驻真实磁盘：已迁移的 symlink 安全还原且不丢最新数据。"""

    @classmethod
    def setUpClass(cls):
        cls.m = load_apps()

    def _with_env(self, base, running=False):
        m = self.m
        orig = (m._app_dir, m.RAM_ROOT, m.BACK_ROOT, m.app_running, m._record_backing)
        m._app_dir = lambda bundle: os.path.join(base, "qq")
        m.RAM_ROOT = os.path.join(base, "ram")
        m.BACK_ROOT = os.path.join(base, "back")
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
                self.assertIn("SENSITIVE_SUMMARY restored=4 skipped=0 failures=0", out)
                for t in specs:
                    self.assertFalse(os.path.islink(t["src"]), t["name"])
                    self.assertTrue(os.path.isdir(t["src"]), t["name"])
                    with open(os.path.join(t["src"], "a.bin"), "rb") as f:
                        self.assertEqual(f.read(), b"new-latest-data", t["name"])
                    self.assertFalse(os.path.exists(t["ram"]), t["name"])
                    self.assertFalse(os.path.exists(t["backing"]), t["name"])
                # 最新内存盘数据同步到真实磁盘，记录 backing 写入
                self.assertGreaterEqual(sum(x[0] for x in rec), 15 * 4)
                # 幂等：再次执行为 already-local
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    self.assertEqual(m.restore_sensitive_local(), 0)
                self.assertIn("SENSITIVE_SUMMARY restored=0 skipped=4 failures=0", buf.getvalue())
            finally:
                m._app_dir, m.RAM_ROOT, m.BACK_ROOT, m.app_running, m._record_backing = orig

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
                self.assertIn("SENSITIVE_SUMMARY restored=0 skipped=4 failures=0", buf.getvalue())
                self.assertEqual(rec, [])
                for t in specs:
                    self.assertTrue(os.path.islink(t["src"]), t["name"])
                    self.assertTrue(os.path.exists(t["backing"]), t["name"])
            finally:
                m._app_dir, m.RAM_ROOT, m.BACK_ROOT, m.app_running, m._record_backing = orig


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


if __name__ == "__main__":
    unittest.main(verbosity=2)
