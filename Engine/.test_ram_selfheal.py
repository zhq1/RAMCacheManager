#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一自纠错逐实例回归：H01-H09 + 日志节流 + 汇总，全部隔离在临时目录执行。"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("wb_ram_selfheal", os.path.join(HERE, ".ram_selfheal.py"))
SH = importlib.util.module_from_spec(spec)
spec.loader.exec_module(SH)


class SelfHealTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wb-ram-selfheal-")
        self.home = os.path.join(self.tmp, "home")
        self.logs = os.path.join(self.home, "日志")
        os.makedirs(self.logs, exist_ok=True)
        self.old_home = SH.RAM_HOME
        self.old_log = SH.LOG_FILE
        self.old_logdir = SH.LOG_DIR
        SH.RAM_HOME = self.home
        SH.LOG_DIR = self.logs
        SH.LOG_FILE = os.path.join(self.logs, "ram_selfheal.log")

    def tearDown(self):
        SH.RAM_HOME = self.old_home
        SH.LOG_DIR = self.old_logdir
        SH.LOG_FILE = self.old_log
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestH01DuplicateMounts(SelfHealTestBase):
    def test_s01_single_mount_noop(self):
        r = SH.heal_duplicate_mounts({"/Volumes/RAMcache": ["/dev/disk2"]})
        self.assertEqual(r["fixed"], [])
        self.assertEqual(r["blocked"], [])

    def test_s02_duplicate_calls_detach_only_lower(self):
        calls = []
        orig = SH.subprocess.run

        def fake_run(cmd, **kw):
            calls.append(cmd)
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

        SH.subprocess.run = fake_run
        try:
            r = SH.heal_duplicate_mounts({"/Volumes/RAMcache": ["/dev/disk2", "/dev/disk13", "/dev/disk14"]})
        finally:
            SH.subprocess.run = orig
        self.assertEqual(calls, [["hdiutil", "detach", "/dev/disk2"],
                                 ["hdiutil", "detach", "/dev/disk13"]])
        self.assertEqual(len(r["fixed"]), 2)
        self.assertNotIn("-force", str(calls))

    def test_s03_busy_detach_reports_blocked(self):
        orig = SH.subprocess.run

        def fake_run(cmd, **kw):
            return type("R", (), {"returncode": 1, "stdout": "", "stderr": "resource busy"})()

        SH.subprocess.run = fake_run
        try:
            r = SH.heal_duplicate_mounts({"/Volumes/RAMcache": ["/dev/disk2", "/dev/disk14"]})
        finally:
            SH.subprocess.run = orig
        self.assertEqual(r["fixed"], [])
        self.assertEqual(len(r["blocked"]), 1)
        self.assertIn("resource busy", r["blocked"][0]["error"])


class TestH02LegacyVolume(SelfHealTestBase):
    def _idx(self, mount):
        return {"volumes": {"shared": {"mount": mount}}, "targets": {}}

    def test_s04_index_updated_when_new_mounted_old_gone(self):
        idx = self._idx("/Volumes/ChromeRAMCache")
        r = SH.heal_legacy_volume(idx, {"/Volumes/RAMcache": ["/dev/disk2"]})
        self.assertEqual(len(r["fixed"]), 1)
        self.assertEqual(r["fixed"][0]["action"], "index_mount")

    def test_s05_old_still_mounted_blocks(self):
        idx = self._idx("/Volumes/ChromeRAMCache")
        r = SH.heal_legacy_volume(idx, {"/Volumes/ChromeRAMCache": ["/dev/disk2"],
                                        "/Volumes/RAMcache": ["/dev/disk3"]})
        self.assertEqual(r["fixed"], [])
        self.assertEqual(len(r["blocked"]), 2)

    def test_s06_already_new_noop(self):
        idx = self._idx("/Volumes/RAMcache")
        r = SH.heal_legacy_volume(idx, {"/Volumes/RAMcache": ["/dev/disk2"]})
        self.assertEqual(r["fixed"], [])
        self.assertEqual(r["blocked"], [])


class TestH03DanglingTargets(SelfHealTestBase):
    def test_s07_recreate_dest_when_parent_online(self):
        dest = os.path.join(self.tmp, "RAMcache", "Apps", "chrome")
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        src = os.path.join(self.tmp, "src_chrome")
        os.symlink(dest, src)
        idx = {"volumes": {}, "targets": {"chrome": {"src": src, "dest": dest}}}
        r = SH.heal_dangling_targets(idx)
        self.assertTrue(os.path.isdir(dest))
        self.assertTrue(os.path.exists(src))
        self.assertEqual(r["fixed"][0]["action"], "recreate_dest")

    def test_s08_restore_backing_when_dest_parent_offline(self):
        back = os.path.join(self.home, "backing", "qq")
        os.makedirs(back, exist_ok=True)
        src = os.path.join(self.tmp, "src_qq")
        os.symlink(os.path.join(self.tmp, "offline", "RAMcache", "Apps", "qq"), src)
        idx = {"volumes": {}, "targets": {"qq": {"src": src, "dest": os.readlink(src)}}}
        r = SH.heal_dangling_targets(idx)
        self.assertEqual(os.readlink(src), back)
        self.assertEqual(r["fixed"][0]["action"], "restore_backing")

    def test_s09_sync_index_dest_drift(self):
        dest = os.path.join(self.tmp, "real")
        os.makedirs(dest, exist_ok=True)
        src = os.path.join(self.tmp, "src_drift")
        os.symlink(dest, src)
        idx = {"volumes": {}, "targets": {"drift": {"src": src, "dest": "/Volumes/RAMcache/old"}}}
        SH.heal_dangling_targets(idx)
        saved = json.load(open(os.path.join(self.home, "partition_index.json"), encoding="utf-8"))
        self.assertEqual(saved["targets"]["drift"]["dest"], os.path.realpath(dest))

    def test_s10_unrecoverable_reports_blocked(self):
        src = os.path.join(self.tmp, "src_bad")
        os.symlink(os.path.join(self.tmp, "missing_parent", "x"), src)
        idx = {"volumes": {}, "targets": {"bad": {"src": src, "dest": os.readlink(src)}}}
        r = SH.heal_dangling_targets(idx)
        self.assertEqual(r["blocked"][0]["error"], "dest 与 backing 均不可用")

    def test_s11_unrecoverable_log_recreates_empty_file(self):
        """S11：.log 悬空软链且 dest/backing 均不可用 → 建空真实文件，不建成目录。"""
        dest = os.path.join(self.tmp, "offline", "qq_qq_log", "updater.log")
        src = os.path.join(self.tmp, "borrow", "qq_qq_log", "updater.log")
        os.makedirs(os.path.dirname(src), exist_ok=True)
        os.symlink(dest, src)
        idx = {"volumes": {}, "targets": {"updater.log": {
            "name": "updater.log", "src": src, "dest": dest}}}
        r = SH.heal_dangling_targets(idx)
        self.assertEqual(r["fixed"][0]["action"], "recreate_empty_log")
        self.assertEqual(r["blocked"], [])
        self.assertTrue(os.path.isfile(src))
        self.assertFalse(os.path.islink(src))

    def test_s11b_unrecoverable_cache_dir_recreates_empty_dir(self):
        """S11b：Caches 类悬空且 dest/backing 均不可用 → 回退空真实目录，消除程序路径不可用。"""
        dest = os.path.join(self.tmp, "released", "pool", "_view")
        src = os.path.join(self.tmp, "Library", "Caches", "CloudKit")
        os.makedirs(os.path.dirname(src), exist_ok=True)
        os.symlink(dest, src)
        idx = {"volumes": {}, "targets": {"cache_t": {
            "name": "_view", "src": src, "dest": dest, "vol_key": "mb02"}}}
        r = SH.heal_dangling_targets(idx)
        self.assertEqual(r["fixed"][0]["action"], "recreate_empty_dir")
        self.assertEqual(r["blocked"], [])
        self.assertTrue(os.path.isdir(src))
        self.assertFalse(os.path.islink(src))
        self.assertEqual(idx["targets"]["cache_t"]["vol_key"], "")
        self.assertEqual(idx["targets"]["cache_t"]["dest"], src)

    def test_s11c_non_cache_unrecoverable_still_blocked(self):
        """S11c：非缓存目录悬空仍保守阻塞，不擅自建空覆盖用户数据路径。"""
        dest = os.path.join(self.tmp, "released2", "data")
        src = os.path.join(self.tmp, "Documents", "SomeData")
        os.makedirs(os.path.dirname(src), exist_ok=True)
        os.symlink(dest, src)
        idx = {"volumes": {}, "targets": {"data_t": {"src": src, "dest": dest}}}
        r = SH.heal_dangling_targets(idx)
        self.assertEqual(r["blocked"][0]["error"], "dest 与 backing 均不可用")
        self.assertTrue(os.path.islink(src))


class TestH04PendingLinks(SelfHealTestBase):
    def _setup(self, pend, log_text=""):
        sp = os.path.join(self.home, "settings.json")
        lp = os.path.join(self.logs, "ram_apps.log")
        ip = os.path.join(self.home, "partition_index.json")
        json.dump({"pending_links": pend}, open(sp, "w", encoding="utf-8"))
        open(lp, "w", encoding="utf-8").write(log_text)
        src = os.path.join(self.tmp, "browser_cache")
        os.makedirs(src, exist_ok=True)
        json.dump({"targets": {"browser": {"src": src}}}, open(ip, "w", encoding="utf-8"))
        return sp, lp, ip

    def test_s11_inaccessible_moved_to_blocked(self):
        sp, lp, ip = self._setup({"browser": True}, "[2026-12-27 10:00:00] PENDING_FAIL browser PermissionError(13)\n")
        orig = SH.os.listdir
        SH.os.listdir = lambda p: (_ for _ in ()).throw(PermissionError(13, "denied")) if p.endswith("browser_cache") else orig(p)
        try:
            r = SH.heal_pending_links(sp, lp, ip)
        finally:
            SH.os.listdir = orig
        cfg = json.load(open(sp, encoding="utf-8"))
        self.assertIn("browser", cfg["pending_blocked"])
        self.assertNotIn("browser", cfg["pending_links"])
        self.assertEqual(r["blocked"][0]["action"], "moved_to_pending_blocked")

    def test_s12_blocked_restored_when_permission_ok(self):
        sp, lp, ip = self._setup({}, "[2026-12-27 10:00:00] PENDING_FAIL browser PermissionError(13)\n")
        cfg = json.load(open(sp, encoding="utf-8"))
        cfg["pending_blocked"] = {"browser": {"reason": "PermissionError"}}
        json.dump(cfg, open(sp, "w", encoding="utf-8"))
        r = SH.heal_pending_links(sp, lp, ip)
        self.assertEqual(r["fixed"][0]["action"], "restore_pending_after_permission")
        self.assertIn("browser", json.load(open(sp, encoding="utf-8"))["pending_links"])

    def test_s13_daemon_tcc_keeps_pending_and_reports(self):
        sp, lp, ip = self._setup({"browser": True}, "[2026-12-27 10:00:00] PENDING_FAIL browser PermissionError(13)\n")
        r = SH.heal_pending_links(sp, lp, ip)
        self.assertEqual(r["blocked"][0]["reason"], "daemon_PermissionError(TCC)")
        self.assertIn("browser", json.load(open(sp, encoding="utf-8"))["pending_links"])

    def test_s14_pending_not_applied_reports(self):
        sp, lp, ip = self._setup({"browser": True})
        r = SH.heal_pending_links(sp, lp, ip)
        self.assertEqual(r["blocked"][0]["reason"], "pending_not_applied")

    def test_s15_empty_pending_noop(self):
        sp, lp, ip = self._setup({})
        r = SH.heal_pending_links(sp, lp, ip)
        self.assertEqual(r["fixed"], [])
        self.assertEqual(r["blocked"], [])


class TestH05OrphanDaemons(SelfHealTestBase):
    def test_s16_managed_and_self_untouched(self):
        pid = os.getpid()
        pf = os.path.join(self.home, "supervised_pids.json")
        json.dump({"apps": {"pid": pid}}, open(pf, "w", encoding="utf-8"))
        r = SH.heal_orphan_daemons(pf, ["%d /repo/Engine/.ram_apps.py --daemon" % pid])
        self.assertEqual(r["fixed"], [])

    def test_s17_orphan_terminated_with_sigterm(self):
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            pf = os.path.join(self.home, "supervised_pids.json")
            json.dump({}, open(pf, "w", encoding="utf-8"))
            line = "%d /repo/Engine/.ram_apps.py --daemon" % p.pid
            r = SH.heal_orphan_daemons(pf, [line])
            p.wait(timeout=5)
            self.assertEqual(r["fixed"][0]["action"], "TERM_orphan")
            self.assertEqual(p.returncode, -15)
        finally:
            if p.poll() is None:
                p.terminate()

    def test_s18b_legacy_project_path_terminated(self):
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            pf = os.path.join(self.home, "supervised_pids.json")
            json.dump({}, open(pf, "w", encoding="utf-8"))
            line = ("%d /other/workbuddy账户自动登录/运行依赖/.ram_apps.py --daemon" % p.pid)
            r = SH.heal_orphan_daemons(pf, [line])
            p.wait(timeout=5)
            self.assertEqual(r["fixed"][0]["action"], "TERM_orphan")
            self.assertEqual(p.returncode, -15)
        finally:
            if p.poll() is None:
                p.terminate()

    def test_s18_unrelated_process_ignored(self):
        pf = os.path.join(self.home, "supervised_pids.json")
        json.dump({}, open(pf, "w", encoding="utf-8"))
        r = SH.heal_orphan_daemons(pf, ["99999 /usr/bin/safari"])
        self.assertEqual(r["fixed"], [])
        self.assertEqual(r["blocked"], [])


class TestH06CorruptState(SelfHealTestBase):
    def test_s19_valid_json_noop(self):
        p = os.path.join(self.home, "a.json")
        json.dump({"ok": 1}, open(p, "w", encoding="utf-8"))
        r = SH.heal_corrupt_state([(p, {})])
        self.assertEqual(r["fixed"], [])

    def test_s20_restore_from_backup(self):
        p = os.path.join(self.home, "b.json")
        open(p, "w").write("{broken")
        json.dump({"ok": 2}, open(p + ".bak", "w", encoding="utf-8"))
        r = SH.heal_corrupt_state([(p, {})])
        self.assertEqual(json.load(open(p))["ok"], 2)
        self.assertEqual(r["fixed"][0]["action"], "restore_backup")

    def test_s21_quarantine_and_rebuild_without_backup(self):
        p = os.path.join(self.home, "c.json")
        open(p, "w").write("{broken")
        r = SH.heal_corrupt_state([(p, {"volumes": {}, "targets": {}})])
        self.assertEqual(json.load(open(p)), {"volumes": {}, "targets": {}})
        self.assertTrue(any(f.startswith(os.path.basename(p) + ".corrupt.") for f in os.listdir(self.home)))
        self.assertEqual(r["fixed"][0]["action"], "quarantine_and_rebuild")

    def test_s22_missing_file_skipped(self):
        r = SH.heal_corrupt_state([(os.path.join(self.home, "absent.json"), {})])
        self.assertEqual(r["fixed"], [])
        self.assertEqual(r["blocked"], [])


class TestH07DaemonHealth(SelfHealTestBase):
    def test_s23_all_managed_alive(self):
        pid = os.getpid()
        pf = os.path.join(self.home, "supervised_pids.json")
        orig = SH.MANIFEST
        mf = os.path.join(self.tmp, "manifest.json")
        json.dump({"daemons": [{"id": "a"}, {"id": "b"}]}, open(mf, "w"))
        SH.MANIFEST = mf
        try:
            json.dump({"a": {"pid": pid}, "b": {"pid": pid}}, open(pf, "w"))
            self.assertEqual(SH.check_daemon_health()["missing"], [])
        finally:
            SH.MANIFEST = orig

    def test_s24_missing_reported_without_respawn(self):
        pf = os.path.join(self.home, "supervised_pids.json")
        orig = SH.MANIFEST
        mf = os.path.join(self.tmp, "manifest.json")
        json.dump({"daemons": [{"id": "a"}, {"id": "b"}]}, open(mf, "w"))
        SH.MANIFEST = mf
        try:
            json.dump({"a": {"pid": os.getpid()}, "b": {"pid": 999999}}, open(pf, "w"))
            self.assertEqual(SH.check_daemon_health()["missing"], ["b"])
        finally:
            SH.MANIFEST = orig


class TestH08IODaily(SelfHealTestBase):
    def test_s25_same_day_noop(self):
        mnt = os.path.join(self.tmp, "RAMcache")
        os.makedirs(os.path.join(mnt, ".wb_runtime"), exist_ok=True)
        p = os.path.join(mnt, ".wb_runtime", "ram_io_phys_kernel.json")
        json.dump({"day": SH._day(), "today_read_mib": 1.0, "today_write_mib": 2.0}, open(p, "w"))
        self.assertEqual(SH.check_io_daily(io_mod=object(), mnt=mnt)["fixed"], [])

    def test_s26_day_mismatch_triggers_carry(self):
        mnt = os.path.join(self.tmp, "RAMcache")
        os.makedirs(os.path.join(mnt, ".wb_runtime"), exist_ok=True)
        p = os.path.join(mnt, ".wb_runtime", "ram_io_phys_kernel.json")
        json.dump({"day": "2000-01-01", "today_read_mib": 1.0, "today_write_mib": 2.0}, open(p, "w"))
        calls = []
        fake = type("M", (), {"kernel_sample": staticmethod(lambda **kw: calls.append(kw))})
        r = SH.check_io_daily(io_mod=fake, mnt=mnt)
        self.assertEqual(r["fixed"][0]["h"], "H08")
        self.assertEqual(calls, [{"force_persist": True}])


class TestLogThrottleAndSummary(SelfHealTestBase):
    def test_s27_repeated_same_blocked_written_once(self):
        items = [{"h": "H04", "key": "safari", "reason": "pending_not_applied"}]
        SH._log_fix([], items, ["H04:pending_not_applied"])
        SH._log_fix([], items, ["H04:pending_not_applied"])
        lines = open(SH.LOG_FILE, encoding="utf-8").read().strip().splitlines()
        self.assertEqual(len(lines), 1)

    def test_s28_summary_has_all_nine_checks(self):
        orig = (SH.heal_duplicate_mounts, SH.heal_legacy_volume, SH.heal_dangling_targets,
                SH.heal_pending_links, SH.heal_orphan_daemons, SH.heal_corrupt_state,
                SH.check_daemon_health, SH.check_io_daily, SH.heal_volume_trash)
        noop = lambda *a, **k: {"ok": True, "fixed": [], "blocked": []}
        (SH.heal_duplicate_mounts, SH.heal_legacy_volume, SH.heal_dangling_targets,
         SH.heal_pending_links, SH.heal_orphan_daemons, SH.heal_corrupt_state,
         SH.check_daemon_health, SH.check_io_daily, SH.heal_volume_trash) = (noop,) * 9
        try:
            r = SH.self_heal()
        finally:
            (SH.heal_duplicate_mounts, SH.heal_legacy_volume, SH.heal_dangling_targets,
             SH.heal_pending_links, SH.heal_orphan_daemons, SH.heal_corrupt_state,
             SH.check_daemon_health, SH.check_io_daily, SH.heal_volume_trash) = orig
        self.assertTrue(r["ok"])
        self.assertEqual(sorted(r["checks"]), ["H0%d" % i for i in range(1, 10)])
        self.assertEqual(r["fixed"], [])


class TestH09VolumeTrash(SelfHealTestBase):
    def test_s29_ram_volume_trash_purged_and_disk_untouched(self):
        vol = os.path.join(self.tmp, "ramvol")
        os.makedirs(os.path.join(vol, ".Trashes", "501", "Pic"))
        p = os.path.join(vol, ".Trashes", "501", "Pic", "a.jpg")
        with open(p, "wb") as f:
            f.write(b"x" * 4096)
        # mount -t hfs -o nobrowse,noowners ... (hfs, local, nodev, nosuid, ...)
        line = "/dev/disk99 on %s (hfs, local, nodev, nosuid, noowners, nobrowse)" % vol
        r = SH.heal_volume_trash([line])
        self.assertEqual(len(r["fixed"]), 1)
        self.assertEqual(r["fixed"][0]["h"], "H09")
        self.assertGreater(r["fixed"][0]["freed_mib"], 0)
        self.assertFalse(os.path.exists(p))
        # 真实磁盘卷（无 nodev）不得触碰
        real = os.path.join(self.tmp, "realvol")
        os.makedirs(os.path.join(real, ".Trashes"))
        keep = os.path.join(real, ".Trashes", "keep.txt")
        with open(keep, "w") as f:
            f.write("keep")
        r2 = SH.heal_volume_trash(["/dev/disk98 on %s (hfs, local, nosuid, noowners)" % real])
        self.assertEqual(r2["fixed"], [])
        self.assertTrue(os.path.exists(keep))


    def test_s31_missing_noowners_is_added_online_before_purge(self):
        vol = os.path.join(self.tmp, "ramvol2")
        os.makedirs(os.path.join(vol, ".Trashes", "501"))
        with open(os.path.join(vol, ".Trashes", "501", "x.bin"), "wb") as f:
            f.write(b"y" * 1024)
        line = "/dev/disk97 on %s (hfs, local, nodev, nosuid, nobrowse)" % vol
        calls = []
        orig = SH.subprocess.run
        SH.subprocess.run = lambda cmd, **kw: calls.append(list(cmd)) or None
        try:
            r = SH.heal_volume_trash([line])
        finally:
            SH.subprocess.run = orig
        self.assertTrue(any(c[:3] == ["/sbin/mount", "-u", "-o"] and c[-1] == vol for c in calls), calls)
        self.assertTrue(any(x.get("action") == "add_noowners" for x in r["fixed"]))
        self.assertTrue(any(x.get("action") == "purge_volume_trash" for x in r["fixed"]))

    def test_s30_h05_marker_covers_coordinator(self):
        # H05 孤儿守护识别必须覆盖统一协同守护
        with open(os.path.join(HERE, ".ram_selfheal.py"), encoding="utf-8") as f:
            self.assertIn('".ram_coordinator.py"', f.read())


if __name__ == "__main__":
    unittest.main(verbosity=2)
