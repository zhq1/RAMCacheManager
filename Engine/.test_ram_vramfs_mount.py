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
             mock.patch.object(D.subprocess, "run", side_effect=fake_run), \
             mock.patch.object(D.time, "sleep"):
            self.assertTrue(self.d.mount())
        self.assertIn("locallocks", opts[0])
        self.assertTrue(any("nolocks" in o for o in opts))
        self.assertEqual(self.d.mount_lockmode, "nolocks")


if __name__ == "__main__":
    unittest.main(verbosity=2)
