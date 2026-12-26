#!/usr/bin/env python3
"""全应用写入归因扫描器契约与行为测试（隔离到临时目录）。"""
import importlib.util
import os
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCAN_PY = os.path.join(ROOT, "Engine", ".ram_write_scan.py")


def load_mod():
    spec = importlib.util.spec_from_file_location("wb_ram_write_scan_test", SCAN_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestWriteScan(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = load_mod()

    def test_w01_group_of_all_kinds(self):
        m = self.m
        cases = [
            ("workbuddy", "projects/a/b.jsonl", "WorkBuddy/会话jsonl"),
            ("workbuddy", "logs/daemon.log", "WorkBuddy/运行日志"),
            ("workbuddy", "other/x", "WorkBuddy/其它"),
            ("workspaces", "lottery-ai-simulator/data/x", "用户项目/lottery-ai-simulator"),
            ("caches", "Google/Chrome/x", "Chrome/旧磁盘缓存"),
            ("caches", "com.tencent.workbuddy.mac/x", "WorkBuddy/缓存"),
            ("caches", "CloudKit/x", "macOS/CloudKit缓存"),
            ("caches", "WeType/x", "系统及应用缓存/WeType"),
            ("app_support", "Google/Chrome/x", "应用支持/Google"),
            ("containers", "com.tencent.xinWeChat.beta/Data/Documents/app_data/log/mm.xlog",
             "微信/beta/日志xlog"),
            ("containers", "com.tencent.xinWeChat.alpha/Data/Documents/xwechat_files/x",
             "微信/alpha/容器"),
            ("containers", "com.tencent.qq/Data/Library/x", "QQ/容器"),
            ("containers", "com.apple.Safari/Data/x", "容器/com.apple.Safari"),
            ("http_storages", "com.tencent.workbuddy.mac/x", "HTTP存储/com.tencent.workbuddy.mac"),
            ("logs", "RustDesk/server/x.log", "应用日志/RustDesk"),
            ("tool_data", "日志/ram_learn.state", "本工具/配置与日志"),
            ("sys_diag", "Persist/0001.tracev3", "macOS/统一日志tracev3"),
            ("sys_log", "com.apple.xpc.launchd/launchd.log", "macOS/系统日志"),
            ("tmp", "save-on-subagent-stop.log", "macOS/临时文件"),
            ("extra:/x", "sub/a.bin", "extra:/x/sub"),
        ]
        for kind, rel, want in cases:
            with self.subTest(kind=kind, rel=rel):
                self.assertEqual(m.group_of(kind, rel), want)

    def test_w02_diff_root_new_growth_mtime_delete(self):
        m = self.m
        prev = {
            "a.log": (100, 1000),
            "append.log": (200, 1000),
            "touch.log": (300, 1000),
            "gone.log": (500, 1000),
            "same.log": (50, 1000),
        }
        cur = {
            "a.log": (100, 1000),
            "append.log": (260, 1010),
            "touch.log": (300, 1010),
            "new.log": (77, 1010),
            "same.log": (50, 1000),
        }
        groups, files = m.diff_root("logs", prev, cur)
        self.assertEqual(groups, {"应用日志/append.log": 60,
                                  "应用日志/touch.log": 300, "应用日志/new.log": 77})
        self.assertTrue(any(k.endswith("/new.log") and v == 77 for k, v in files.items()))
        self.assertNotIn("应用日志/gone.log", groups, "删除不得计为写入")
        self.assertNotIn("应用日志/same.log", groups, "未变文件不得计为写入")

    def test_w03_scan_root_skips_symlinks_and_ram_mount(self):
        m = self.m
        with tempfile.TemporaryDirectory() as outer:
            td = os.path.join(outer, "scan")
            os.makedirs(os.path.join(td, ".wx_ramdisk"))
            with open(os.path.join(td, ".wx_ramdisk", "in_ram.bin"), "wb") as f:
                f.write(b"x" * 999)
            with open(os.path.join(td, "real.log"), "wb") as f:
                f.write(b"y" * 32)
            os.utime(os.path.join(td, "real.log"), ns=(1000 * 1000000000, 1000 * 1000000000))
            outside = os.path.join(outer, "outside.bin")
            with open(outside, "wb") as f:
                f.write(b"z" * 64)
            os.symlink(outside, os.path.join(td, "link.bin"))
            snap = m.scan_root(td)
            self.assertEqual(list(snap.keys()), ["real.log"])
            self.assertEqual(snap["real.log"], (32, 1000))

    def test_w04_log_location_is_ram_runtime_zero_ssd(self):
        m = self.m
        src = open(SCAN_PY, encoding="utf-8").read()
        self.assertIn('MNT = os.environ.get("WB_RAM_TRACE_MNT", "/Volumes/ChromeRAMCache")', src)
        self.assertIn('LOG = os.path.join(RUNTIME, "write_scan.log")', src)
        self.assertNotIn("open(LOG", " ".join(l for l in src.splitlines() if "HOME" in l))
        self.assertIn("def append_log(line):", src)
        self.assertIn("followlinks=False", src)
        self.assertIn("SKIP_DIRS", src)
        self.assertIn('"--interval"', src)
        self.assertIn('"--seconds"', src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
