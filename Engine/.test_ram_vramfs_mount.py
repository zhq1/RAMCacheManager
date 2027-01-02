"""显存卷挂载选项测试：locallocks 优先（编译锁），失败回退 nolocks。"""
import argparse
import importlib.util
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("wb_vramfs_daemon_mount",
                                              os.path.join(HERE, ".ram_vramfs_daemon.py"))
D = importlib.util.module_from_spec(spec)
spec.loader.exec_module(D)


class MountTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wb_vmount_", dir="/tmp")
        self.args = argparse.Namespace(repo=os.path.dirname(HERE), state_dir=self.tmp,
                                       mount_point=os.path.join(self.tmp, "mnt"),
                                       port=30490, mount_port=30491)
        self.d = D.VramfsDaemon(self.args)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_m01_locallocks_first_for_rust(self):
        opts = []
        def fake_run(cmd, **kw):
            opts.append(cmd[cmd.index("-o") + 1])
            return subprocess.CompletedProcess(cmd, 0, "", "")
        with mock.patch.object(self.d, "is_mounted", side_effect=[False, True]), \
             mock.patch.object(self.d, "use_rust", return_value=True), \
             mock.patch.object(self.d, "mount_small_all"), \
             mock.patch.object(D.subprocess, "run", side_effect=fake_run), \
             mock.patch.object(D.time, "sleep"):
            self.assertTrue(self.d.mount())
        self.assertIn("locallocks", opts[0])
        self.assertIn("rsize=1048576", opts[0])
        self.assertIn("wsize=1048576", opts[0])
        self.assertEqual(self.d.mount_io_bytes, 1048576)
        self.assertEqual(self.d.mount_lockmode, "locallocks")

    def test_m03_fallback_size_when_1mib_rejected(self):
        """M03：1MiB 被内核拒绝时按 512/256/128KiB 逐级回退，并记录实际挂载尺寸。"""
        opts = []
        def fake_run(cmd, **kw):
            o = cmd[cmd.index("-o") + 1]
            opts.append(o)
            rc = 1 if "rsize=1048576" in o else 0
            return subprocess.CompletedProcess(cmd, rc, "", "bad rsize" if rc else "")
        with mock.patch.object(self.d, "is_mounted", side_effect=[False, True]), \
             mock.patch.object(self.d, "use_rust", return_value=True), \
             mock.patch.object(self.d, "mount_small_all"), \
             mock.patch.object(D.subprocess, "run", side_effect=fake_run), \
             mock.patch.object(D.time, "sleep"):
            self.assertTrue(self.d.mount())
        self.assertTrue(any("rsize=1048576" in o for o in opts))
        self.assertIn("rsize=524288", opts[-1])
        self.assertEqual(self.d.mount_io_bytes, 524288)

    def test_m02_fallback_to_nolocks(self):
        opts = []
        def fake_run(cmd, **kw):
            o = cmd[cmd.index("-o") + 1]
            opts.append(o)
            rc = 1 if "locallocks" in o else 0
            return subprocess.CompletedProcess(cmd, rc, "", "bad option" if rc else "")
        with mock.patch.object(self.d, "is_mounted", side_effect=[False, True]), \
             mock.patch.object(self.d, "use_rust", return_value=True), \
             mock.patch.object(self.d, "mount_small_all"), \
             mock.patch.object(D.subprocess, "run", side_effect=fake_run), \
             mock.patch.object(D.time, "sleep"):
            self.assertTrue(self.d.mount())
        self.assertIn("locallocks", opts[0])
        self.assertTrue(any("nolocks" in o for o in opts))
        self.assertEqual(self.d.mount_lockmode, "nolocks")

    # ---------- M04–M08：多挂载分流 ----------
    def _nfs_calls(self, fake_run):
        return [(cmd[-1], cmd[cmd.index("-o") + 1]) for cmd in fake_run
                if len(cmd) > 2 and cmd[0] == "/sbin/mount_nfs"]

    def test_m04_small_mounts_created_after_main(self):
        """M04：主挂载成功后自动把 _social/_logs 覆盖挂载为 256KiB 独立连接（路径不变）。"""
        calls = []
        def fake_run(cmd, **kw):
            calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "", "")
        with mock.patch.object(self.d, "is_mounted", side_effect=[False, True]), \
             mock.patch.object(self.d, "use_rust", return_value=True), \
             mock.patch.object(self.d, "is_small_mounted", side_effect=[False, True, False, True]), \
             mock.patch.object(D.subprocess, "run", side_effect=fake_run), \
             mock.patch.object(D.time, "sleep"):
            self.assertTrue(self.d.mount())
        nfs = self._nfs_calls(calls)
        targets = [t for t, _ in nfs]
        self.assertTrue(targets[0].endswith("/mnt"), targets)
        subs = [t for t in targets if t != targets[0]]
        self.assertEqual([os.path.basename(t) for t in subs], ["_social", "_logs"])
        for t, o in nfs[1:]:
            self.assertIn("rsize=262144", o)
            self.assertIn("wsize=262144", o)
            self.assertIn("nobrowse", o)
            self.assertIn("actimeo=5", o)
            self.assertIn("locallocks", o)
        self.assertEqual(self.d.small_mount_state["_social"]["rsize"], 262144)
        self.assertEqual(self.d.small_mount_state["_logs"]["rsize"], 262144)
        # 目录确实被创建（经主挂载点 makedirs）
        self.assertTrue(os.path.isdir(os.path.join(self.tmp, "mnt", "_social")))
        self.assertTrue(os.path.isdir(os.path.join(self.tmp, "mnt", "_logs")))

    def test_m05_small_rsize_fallback(self):
        """M05：小文件挂载 256KiB 被拒时按 128/64KiB 回退，并记录实际尺寸。"""
        calls = []
        def fake_run(cmd, **kw):
            calls.append(list(cmd))
            o = cmd[cmd.index("-o") + 1]
            rc = 1 if "rsize=262144" in o else 0
            return subprocess.CompletedProcess(cmd, rc, "", "bad rsize" if rc else "")
        with mock.patch.object(self.d, "is_small_mounted", return_value=True), \
             mock.patch.object(D.subprocess, "run", side_effect=fake_run), \
             mock.patch.object(D.time, "sleep"):
            self.assertTrue(self.d.mount_small("_social"))
        nfs = self._nfs_calls(calls)
        self.assertEqual(os.path.basename(nfs[-1][0]), "_social")
        self.assertIn("rsize=131072", nfs[-1][1])
        self.assertEqual(self.d.small_mount_state["_social"]["rsize"], 131072)

    def test_m06_unmount_small_first(self):
        """M06：卸载先卸 _social/_logs 子挂载再卸主挂载（避免 EBUSY）。"""
        order = []
        def fake_run(cmd, **kw):
            order.append(cmd[-1])
            return subprocess.CompletedProcess(cmd, 0, "", "")
        with mock.patch.object(self.d, "is_small_mounted", return_value=True), \
             mock.patch.object(self.d, "is_mounted", side_effect=[True, False]), \
             mock.patch.object(D.subprocess, "run", side_effect=fake_run), \
             mock.patch.object(D.time, "sleep"):
            self.assertTrue(self.d.unmount())
        umounts = [p for p in order if p.endswith(("mnt", "_social", "_logs"))]
        # is_small_mounted mock 恒 True：每个子挂载走 umount -f + diskutil force 两步；
        # 关键断言是顺序：_logs → _social（逆序）全部先于主挂载 mnt
        self.assertEqual([os.path.basename(p) for p in umounts],
                         ["_logs", "_logs", "_social", "_social", "mnt"])
        self.assertEqual(os.path.basename(umounts[-1]), "mnt")

    def test_m07_stale_reason_small_rsize_drift(self):
        """M07：分流挂载 rsize 与期望不符时返回 mount_opts_small(...)。"""
        self.d.mount_lockmode = "locallocks"
        self.d.mount_io_bytes = 1048576
        with mock.patch.object(self.d, "binary_fingerprint", return_value="fp"), \
             mock.patch.object(self.d, "mount_opts_signature", return_value="rsize=1048576,wsize=1048576"), \
             mock.patch.object(self.d, "small_mount_opts_signature",
                               side_effect=lambda sub: "rsize=131072,wsize=131072" if sub == "_social" else ""):
            reason = self.d.stale_reason()
        self.assertTrue(reason.startswith("mount_opts_small(_social"), reason)
        # 恢复正常尺寸后不再 stale
        with mock.patch.object(self.d, "binary_fingerprint", return_value="fp"), \
             mock.patch.object(self.d, "mount_opts_signature", return_value="rsize=1048576,wsize=1048576"), \
             mock.patch.object(self.d, "small_mount_opts_signature",
                               side_effect=lambda sub: "rsize=262144,wsize=262144" if sub == "_social" else ""):
            self.assertEqual(self.d.stale_reason(), "")

    def test_m08_already_mounted_backfills_small(self):
        """M08：主挂载已在（如进程遗留）时 mount() 只补挂缺失的分流挂载。"""
        calls = []
        def fake_run(cmd, **kw):
            calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "", "")
        with mock.patch.object(self.d, "is_mounted", return_value=True), \
             mock.patch.object(self.d, "is_small_mounted", side_effect=[False, True, False, True]), \
             mock.patch.object(D.subprocess, "run", side_effect=fake_run), \
             mock.patch.object(D.time, "sleep"):
            self.assertTrue(self.d.mount())
        nfs = self._nfs_calls(calls)
        self.assertEqual([os.path.basename(t) for t, _ in nfs], ["_social", "_logs"])

    def test_m09_small_mounts_env_disabled(self):
        """M09：WB_VRAM_SMALL_MOUNTS=off 关闭分流（回退单挂载，不产生额外连接）。"""
        calls = []
        def fake_run(cmd, **kw):
            calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "", "")
        old = os.environ.get("WB_VRAM_SMALL_MOUNTS")
        os.environ["WB_VRAM_SMALL_MOUNTS"] = "off"
        try:
            self.assertEqual(self.d.small_mount_names(), [])
            with mock.patch.object(self.d, "is_mounted", side_effect=[False, True]), \
                 mock.patch.object(self.d, "use_rust", return_value=True), \
                 mock.patch.object(D.subprocess, "run", side_effect=fake_run), \
                 mock.patch.object(D.time, "sleep"):
                self.assertTrue(self.d.mount())
            self.assertEqual([c for c in calls if c[0] == "/sbin/mount_nfs" and c[-1] != self.args.mount_point], [])
        finally:
            if old is None:
                os.environ.pop("WB_VRAM_SMALL_MOUNTS", None)
            else:
                os.environ["WB_VRAM_SMALL_MOUNTS"] = old


if __name__ == "__main__":
    unittest.main(verbosity=2)
