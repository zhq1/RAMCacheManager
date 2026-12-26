#!/usr/bin/env python3
"""CleanUp 内存盘主副本 + 磁盘延迟回写测试。运行: python3 -B Engine/.test_ram_writeback.py"""
import importlib.util
import os
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SPEC = importlib.util.spec_from_file_location("ram_writeback", os.path.join(HERE, ".ram_writeback.py"))
wb = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(wb)


def read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class RamWritebackTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.saved = {k: getattr(wb, k) for k in
                      ("MNT", "RAM_ROOT", "BACK_ROOT", "STATE", "LOCK", "ARCHIVE_PARENT", "TARGETS", "MIN_BYTES", "MAX_INTERVAL")}
        wb.MNT = os.path.join(d, "mnt")
        wb.RAM_ROOT = os.path.join(wb.MNT, "CleanUp")
        wb.BACK_ROOT = os.path.join(d, "backing")
        wb.STATE = os.path.join(d, "state.json")
        wb.LOCK = os.path.join(d, "lock")
        wb.ARCHIVE_PARENT = os.path.join(d, "archive")
        wb.MIN_BYTES = 1024 * 1024
        wb.MAX_INTERVAL = 1800
        os.makedirs(wb.MNT, exist_ok=True)

    def tearDown(self):
        self.tmp.cleanup()
        for k, v in self.saved.items():
            setattr(wb, k, v)

    def target(self, name="caches", kind="dir"):
        return {
            "name": name,
            "src": os.path.join(self.tmp.name, "src", name),
            "ram": os.path.join(wb.RAM_ROOT, name),
            "backing": os.path.join(wb.BACK_ROOT, name),
            "kind": kind,
        }

    def test_ensure_dir_restores_and_links(self):
        t = self.target()
        os.makedirs(t["backing"], exist_ok=True)
        with open(os.path.join(t["backing"], "a.json"), "w") as f:
            f.write("{}")
        ok, why = wb.ensure_target(t)
        self.assertTrue(ok, why)
        self.assertTrue(os.path.islink(t["src"]))
        self.assertEqual(os.path.realpath(t["src"]), os.path.realpath(t["ram"]))
        self.assertTrue(os.path.isfile(os.path.join(t["ram"], "a.json")))

    def test_ensure_file_links(self):
        t = self.target("history", "file")
        os.makedirs(os.path.dirname(t["backing"]), exist_ok=True)
        with open(t["backing"], "w") as f:
            f.write("{}")
        ok, why = wb.ensure_target(t)
        self.assertTrue(ok, why)
        self.assertTrue(os.path.islink(t["src"]))
        self.assertTrue(os.path.isfile(t["ram"]))

    def test_ensure_file_restores_empty_ram(self):
        t = self.target("history", "file")
        os.makedirs(os.path.dirname(t["backing"]), exist_ok=True)
        with open(t["backing"], "w") as f:
            f.write('{"restored":true}')
        os.makedirs(os.path.dirname(t["ram"]), exist_ok=True)
        with open(t["ram"], "w"):
            pass
        ok, why = wb.ensure_target(t)
        self.assertTrue(ok, why)
        with open(t["ram"], encoding="utf-8") as f:
            self.assertEqual(f.read(), '{"restored":true}')

    def test_ensure_refuses_real_src(self):
        t = self.target()
        os.makedirs(t["src"], exist_ok=True)
        ok, why = wb.ensure_target(t)
        self.assertFalse(ok)
        self.assertEqual(why, "src_real_exists")
        self.assertFalse(os.path.islink(t["src"]))

    def test_changed_bytes_dir(self):
        t = self.target()
        os.makedirs(t["ram"], exist_ok=True)
        os.makedirs(t["backing"], exist_ok=True)
        p = os.path.join(t["ram"], "a.json")
        b = os.path.join(t["backing"], "a.json")
        with open(p, "w") as f:
            f.write("old")
        with open(b, "w") as f:
            f.write("old")
        self.assertEqual(wb.changed_bytes(t), 0)
        with open(p, "w") as f:
            f.write("new-longer")
        self.assertGreater(wb.changed_bytes(t), 0)
        with open(os.path.join(t["ram"], "b.json"), "w") as f:
            f.write("x" * 100)
        self.assertGreaterEqual(wb.changed_bytes(t), 110)
        wb.flush_target(t, force=True)
        self.assertEqual(wb.changed_bytes(t), 0)

    def test_changed_bytes_file(self):
        t = self.target("history", "file")
        os.makedirs(os.path.dirname(t["ram"]), exist_ok=True)
        os.makedirs(os.path.dirname(t["backing"]), exist_ok=True)
        for p in (t["ram"], t["backing"]):
            with open(p, "w") as f:
                f.write("{}")
        self.assertEqual(wb.changed_bytes(t), 0)
        with open(t["ram"], "w") as f:
            f.write('{"n":1}')
        self.assertGreater(wb.changed_bytes(t), 0)

    def test_flush_threshold_and_interval(self):
        t = self.target("history", "file")
        wb.MIN_BYTES = 100
        wb.MAX_INTERVAL = 999999
        os.makedirs(os.path.dirname(t["ram"]), exist_ok=True)
        os.makedirs(os.path.dirname(t["backing"]), exist_ok=True)
        with open(t["ram"], "w") as f:
            f.write("x" * 200)
        self.assertTrue(wb.flush_target(t, force=False))
        self.assertEqual(os.path.getsize(t["backing"]), 200)
        self.assertFalse(wb.flush_target(t, force=False))
        wb.MIN_BYTES = 10 ** 9
        wb.MAX_INTERVAL = 0
        self.assertFalse(wb.flush_target(t, force=False),
                         "无任何变更时即使到周期也不应写盘/扫描")
        with open(t["ram"], "a") as f:
            f.write("y")
        self.assertTrue(wb.flush_target(t, force=False),
                        "有少量变更且到周期应回写")

    def test_flush_all_force(self):
        t = self.target()
        old = wb.TARGETS
        wb.TARGETS = [t]
        try:
            os.makedirs(t["ram"], exist_ok=True)
            with open(os.path.join(t["ram"], "a"), "w") as f:
                f.write("a")
            self.assertEqual(wb.flush_all(force=True), 1)
            self.assertTrue(os.path.isfile(os.path.join(t["backing"], "a")))
        finally:
            wb.TARGETS = old

    def test_migrate_backs_up_and_links(self):
        t = self.target()
        os.makedirs(t["src"], exist_ok=True)
        with open(os.path.join(t["src"], "a"), "w") as f:
            f.write("original")
        old = wb.TARGETS
        wb.TARGETS = [t]
        old_flush, old_stop, old_start = wb.flush_all, wb.stop_cleanup, wb.start_cleanup_menu
        wb.flush_all = lambda force=True: 0
        wb.stop_cleanup = lambda: None
        wb.start_cleanup_menu = lambda: None
        try:
            rc = wb.migrate()
            self.assertEqual(rc, 0)
            self.assertTrue(os.path.islink(t["src"]))
            self.assertTrue(os.path.isfile(os.path.join(t["ram"], "a")))
            self.assertTrue(os.path.isfile(os.path.join(t["backing"], "a")))
            archives = [os.path.join(dp, f) for dp, _, fn in os.walk(wb.ARCHIVE_PARENT) for f in fn]
            self.assertTrue(any(f.endswith(os.path.join("caches", "a")) for f in archives))
        finally:
            wb.TARGETS = old
            wb.flush_all, wb.stop_cleanup, wb.start_cleanup_menu = old_flush, old_stop, old_start

    def test_shell_and_installer_contract(self):
        s = read("Scripts/chrome_ram_disk.sh")
        self.assertIn("writeback()", s)
        self.assertIn("writeback flush", s)
        self.assertIn("writeback ensure", s)
        self.assertIn("ensure_writeback_daemon()", s)
        self.assertIn("ensure_writeback_guard()", s)
        self.assertIn("ensure; ensure_writeback_daemon; ensure_writeback_guard; ensure_apps_daemon; ensure_chrome_bundle; ensure_hud", s)
        for rel in ("LaunchAgents/local.wb.ram-writeback.plist", "LaunchAgents/local.wb.ram-shutdown-guard.plist",
                    "Scripts/ram_shutdown_guard.swift", "Scripts/ram_shutdown_guard",
                    "Scripts/内存盘.command"):
            self.assertTrue(os.path.isfile(os.path.join(ROOT, rel)), rel)
        m = read("Scripts/内存盘.command")
        for token in ("cmd_agent_writeback()", "cmd_cleanup()", "cmd_nettop()",
                      "--migrate", "--rollback", "--status"):
            self.assertIn(token, m)

    def test_high_frequency_flush_defaults(self):
        import subprocess
        env = {k: v for k, v in os.environ.items() if not k.startswith("WB_RAM_WRITEBACK_")}
        out = subprocess.check_output([
            "/usr/bin/python3", "-B", "-c",
            "import importlib.util,sys;"
            "s=importlib.util.spec_from_file_location('wb',sys.argv[1]);"
            "m=importlib.util.module_from_spec(s);s.loader.exec_module(m);"
            "print(m.MIN_BYTES,m.MAX_INTERVAL,m.TICK)",
            os.path.join(HERE, ".ram_writeback.py"),
        ], env=env, text=True).strip()
        self.assertEqual(out, "262144 30 5")

    def test_shutdown_signal_flush_contract(self):
        s = open(os.path.join(HERE, ".ram_writeback.py"), encoding="utf-8").read()
        for token in ("signal.SIGTERM", "signal.SIGINT", "signal.SIGHUP",
                      "WRITEBACK_SHUTDOWN_FLUSH", "flush_all(force=True)"):
            self.assertIn(token, s)

    def test_shutdown_guard_contract(self):
        sw = read("Scripts/ram_shutdown_guard.swift")
        for token in ("NSWorkspace.willPowerOffNotification", "NSWorkspace.willSleepNotification",
                      "SIGTERM", "--flush", "waitUntilExit"):
            self.assertIn(token, sw)
        plist = read("LaunchAgents/local.wb.ram-shutdown-guard.plist")
        self.assertIn("local.wb.ram-shutdown-guard", plist)
        self.assertIn("ram_shutdown_guard", plist)
        self.assertIn("<true/>", plist)
        installer = read("Scripts/内存盘.command")
        self.assertIn("local.wb.ram-shutdown-guard", installer)
        self.assertIn("ram_shutdown_guard.swift", installer)

    def test_user_history_kept_on_physical_disk(self):
        """CleanUp 用户历史统计不得迁到易失内存盘；仅可再生 caches 纳管。"""
        names = {os.path.basename(t["name"]) for t in wb.TARGETS}
        self.assertEqual(names, {"caches"})
        for forbidden in ("records", "menu_history", "http"):
            self.assertNotIn(forbidden, names)
        s = open(os.path.join(HERE, ".ram_writeback.py"), encoding="utf-8").read()
        self.assertIn("属于不可再生数据，必须留在物理盘", s)
        self.assertIn("仅可再生 caches 纳管", s)




class TestRunDecodeRobustness(unittest.TestCase):
    """回归：子进程输出含非法 UTF-8 字节（中文文件名被 rsync 截断等）不得导致 _run 抛异常/吞失败。"""

    def test_decode_replace_all_engines(self):
        import importlib.util
        here = os.path.dirname(os.path.abspath(__file__))
        code = ("import subprocess,sys;"
                "sys.stderr.buffer.write(b'bad \\xe5 byte\\n');"
                "sys.stdout.buffer.write(b'ok \\xff out\\n');"
                "sys.exit(3)")
        for fname in (".ram_writeback.py", ".ram_apps.py", ".ram_social.py"):
            spec = importlib.util.spec_from_file_location("m_" + fname, os.path.join(here, fname))
            m = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(m)
            rc, out, err = m._run(["/usr/bin/python3", "-c", code], timeout=10)
            self.assertEqual(rc, 3, (fname, rc, out, err))
            self.assertIn("bad", err, (fname, err))
            self.assertIn("ok", out, (fname, out))
            self.assertIn("\ufffd", err, (fname, err))


if __name__ == "__main__":
    unittest.main(verbosity=2)
