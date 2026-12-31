#!/usr/bin/env python3
"""跨守护挂载/换卷互斥锁逐实例回归（M01..M06，临时目录隔离）。

覆盖：同进程互斥、跨进程互斥、锁文件路径覆盖、holder 可观测、
分区换卷在线包装在锁被占时返回 busy 且不进入实现、实现异常必释放锁、
社交在线换卷同样受锁与负载门控保护。
"""
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name, fname):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, fname))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class MountGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wb_mg_")
        self.lock = os.path.join(self.tmp, "mount.lock")
        os.environ["WB_RAM_MOUNT_LOCK"] = self.lock
        self.mg = load("wb_mount_guard_test", ".ram_mount_guard.py")
        self.fds = []

    def tearDown(self):
        for fd in self.fds:
            try:
                self.mg.release(fd)
            except Exception:
                pass
        os.environ.pop("WB_RAM_MOUNT_LOCK", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _acq(self, reason="test"):
        fd = self.mg.try_acquire(reason)
        if fd is not None:
            self.fds.append(fd)
        return fd

    def test_m01_same_process_mutual_exclusion(self):
        fd1 = self._acq("partition:system")
        self.assertIsNotNone(fd1)
        self.assertIsNone(self.mg.try_acquire("slice-grow:system"))
        self.assertIn("partition:system", self.mg.holder())
        self.mg.release(fd1)
        self.fds.remove(fd1)
        fd2 = self._acq("after-release")
        self.assertIsNotNone(fd2)

    def test_m02_lock_path_env_override_and_default(self):
        self.assertEqual(self.mg.lock_path(), self.lock)
        with mock.patch.dict(os.environ, {"WB_RAM_MOUNT_LOCK": ""}):
            p = self.mg.lock_path(base_dir=self.tmp)
            self.assertEqual(p, os.path.join(self.tmp, ".mount_op.lock"))
            p2 = self.mg.lock_path()
            self.assertTrue(p2.endswith(".mount_op.lock"))

    def test_m03_cross_process_mutual_exclusion(self):
        code = (
            "import importlib.util,sys\n"
            "spec=importlib.util.spec_from_file_location('mg',sys.argv[1])\n"
            "m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)\n"
            "fd=m.try_acquire('child-daemon')\n"
            "assert fd is not None\n"
            "sys.stdout.write('READY\\n');sys.stdout.flush()\n"
            "sys.stdin.readline()\n"
            "m.release(fd)\n"
        )
        env = dict(os.environ)
        p = subprocess.Popen([sys.executable, "-I", "-B", "-c", code,
                              os.path.join(HERE, ".ram_mount_guard.py")],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, env=env, text=True)
        try:
            line = p.stdout.readline().strip()
            self.assertEqual(line, "READY", p.stderr.read() if line != "READY" else "")
            self.assertIn("child-daemon", self.mg.holder())
            self.assertIsNone(self.mg.try_acquire("other-daemon"))
            p.stdin.write("go\n")
            p.stdin.flush()
            p.wait(timeout=10)
        finally:
            if p.poll() is None:
                p.kill()
            for f in (p.stdin, p.stdout, p.stderr):
                try:
                    f.close()
                except Exception:
                    pass
        fd = self._acq("after-child-exit")
        self.assertIsNotNone(fd)

    def test_m04_partition_resize_busy_and_release(self):
        m = load("wb_partitions_mg_test", ".ram_partitions.py")
        held = self._acq("holder")
        self.assertIsNotNone(held)
        impl = mock.Mock(return_value={"ok": True})
        with mock.patch.object(m, "_resize_volume_impl", impl):
            rr = m.resize_volume("system", 16)
            self.assertFalse(rr["ok"])
            self.assertIn("busy", rr["error"])
            self.assertEqual(rr["key"], "system")
            impl.assert_not_called()
        self.mg.release(held)
        self.fds.remove(held)
        with mock.patch.object(m, "_resize_volume_impl", impl):
            rr2 = m.resize_volume("system", 16)
            self.assertTrue(rr2["ok"])
            impl.assert_called_once_with("system", 16, idx=None)
        # 实现抛异常时锁必须被释放
        with mock.patch.object(m, "_resize_volume_impl", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                m.resize_volume("system", 32)
        fd = self._acq("post-exception")
        self.assertIsNotNone(fd)

    def test_m05_social_live_resize_busy_and_load_gate(self):
        m = load("wb_social_mg_test", ".ram_social.py")
        r = {"key": "wechat_tang", "mount": os.path.join(self.tmp, "mnt")}
        impl = mock.Mock(return_value=(True, ""))
        with mock.patch.object(m, "_resize_load_ok", lambda: False), \
             mock.patch.object(m, "_load_avg_1", lambda: 42.0), \
             mock.patch.object(m, "_live_resize_root_impl", impl):
            ok, msg = m.live_resize_root(r, 32)
            self.assertFalse(ok)
            self.assertIn("too high", msg)
            impl.assert_not_called()
        held = self._acq("holder2")
        with mock.patch.object(m, "_resize_load_ok", lambda: True), \
             mock.patch.object(m, "_live_resize_root_impl", impl):
            ok2, msg2 = m.live_resize_root(r, 32)
            self.assertFalse(ok2)
            self.assertIn("busy", msg2)
            impl.assert_not_called()
        self.mg.release(held)
        self.fds.remove(held)
        with mock.patch.object(m, "_resize_load_ok", lambda: True), \
             mock.patch.object(m, "_live_resize_root_impl", impl):
            ok3, msg3 = m.live_resize_root(r, 32)
            self.assertTrue(ok3, msg3)
            impl.assert_called_once_with(r, 32)
        fd = self._acq("post-social")
        self.assertIsNotNone(fd)

    def test_m06_slice_pool_skips_when_locked(self):
        sp = load("wb_slice_mg_test", ".ram_slice_pool.py")
        mg_mod, base = sp._mount_guard()
        self.assertIsNotNone(mg_mod)
        # 锁被占用时 reconcile 不应产生任何 grow/shrink/split 动作
        held = self._acq("slice-test")
        idx = {"volumes": {}, "targets": {}}
        learned = {}
        with mock.patch.object(sp, "_load_avg", lambda: 0.0), \
             mock.patch.object(sp, "logical_view", return_value={"hot_io": {"slices": [{"key": "s_hot_io_0", "size_mib": 8}], "size_mib": 8, "target_mib": 32}}), \
             mock.patch.object(sp, "plan", return_value={"grow_slices": 1, "grow_mib": 24, "shrink": [], "used_mib": 0.0, "base": None}), \
             mock.patch.object(sp, "effective_target_mib", return_value=64):
            rep = sp.reconcile(idx, learned=learned, apply=True, now=1000.0, state={"last_action": {}})
        self.assertEqual(rep.get("actions"), [])
        self.mg.release(held)
        self.fds.remove(held)


if __name__ == "__main__":
    unittest.main(verbosity=2)
