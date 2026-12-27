#!/usr/bin/env python3
"""通用软件/身份/路径识别引擎覆盖矩阵 D01–D08。"""
import importlib.util
import json
import os
import shutil
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))


def load_mod():
    s = importlib.util.spec_from_file_location("wb_ram_discover", os.path.join(HERE, ".ram_discover.py"))
    m = importlib.util.module_from_spec(s)
    s.loader.exec_module(m)
    return m


class GenericDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.m = load_mod()
        self.home = tempfile.mkdtemp(prefix="wb-discover-")

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def test_d01_empty_home_zero_apps(self):
        """D01：空 HOME 无软件 → 0 应用/0 身份/0 候选，不报错。"""
        self.assertEqual(self.m.discover_apps(self.home), [])
        self.assertEqual(self.m.build_dynamic_targets(self.home), [])
        self.assertEqual(self.m.partition_plan(self.home), [])

    def test_d02_d03_unknown_app_multi_instance(self):
        """D02/D03：未知软件 0/1/5 个实例自动枚举，不依赖应用名清单。"""
        root = os.path.join(self.home, "Library/Application Support/UnknownSuite")
        self.assertEqual(len(self.m.discover_apps(self.home)), 0)
        os.makedirs(os.path.join(root, "Cache"))
        apps = {a["app"]: a for a in self.m.discover_apps(self.home)}
        self.assertIn("UnknownSuite", apps)
        self.assertEqual(apps["UnknownSuite"]["cache_mib"] >= 0, True)
        for i in range(5):
            os.makedirs(os.path.join(root, "Profile %d" % i))
        with open(os.path.join(root, "profiles.json"), "w", encoding="utf-8") as f:
            json.dump({"profiles": {"Profile %d" % i: {"name": "P%d" % i} for i in range(5)}}, f)
        apps = {a["app"]: a for a in self.m.discover_apps(self.home)}
        self.assertEqual(len(apps["UnknownSuite"]["identities"]), 5)

    def test_d04_d05_classify_protected_and_cache(self):
        """D04/D05：通用语义保护优先，缓存/日志可纳入，不明目录保守留盘。"""
        cases = (
            ("~/Library/Application Support/Unknown/Default/Cookies", "protected"),
            ("~/Library/Application Support/Unknown/Default/Login Data", "protected"),
            ("~/Documents/Unknown/msg/chat.db", "protected"),
            ("~/Library/Application Support/Unknown/sessions/abc", "protected"),
            ("~/Library/Caches/Unknown/Code Cache", "cache"),
            ("~/Library/Application Support/Unknown/Default/GPUCache", "cache"),
            ("~/Library/Application Support/Unknown/logs", "cache"),
            ("~/Library/Application Support/Unknown/MyStuff", "protected"),
        )
        for path, want in cases:
            self.assertEqual(self.m.classify_path(path)["policy"], want, path)

    def test_d06_dynamic_targets_only_cache(self):
        """D06：动态候选仅包含可再生存储，排除凭据/数据库/会话。"""
        root = os.path.join(self.home, "Library/Application Support/NewApp")
        os.makedirs(os.path.join(root, "Cache"))
        os.makedirs(os.path.join(root, "Local Storage"))
        os.makedirs(os.path.join(root, "Database"))
        with open(os.path.join(root, "Cache", "a.bin"), "wb") as f:
            f.write(b"x" * 4096)
        targets = self.m.build_dynamic_targets(self.home)
        self.assertEqual(len(targets), 1)
        self.assertTrue(targets[0]["src"].endswith("Cache"))
        self.assertEqual(targets[0]["policy"], "cache")

    def test_d07_multi_identity_arbitrary_depth(self):
        """D07：任意层级账号目录（wxid_* / nt_qq_* / 自定义 ID）递归发现。"""
        p = os.path.join(self.home, "Library/Containers/com.demo.app/Data/Documents/accounts/account_a")
        os.makedirs(p)
        apps = {a["app"]: a for a in self.m.discover_apps(self.home)}
        self.assertEqual(len(apps["com.demo.app"]["identities"]), 1)
        self.assertEqual(apps["com.demo.app"]["identities"][0]["id"], "account_a")

    def test_d08_partition_plan_per_identity(self):
        """D08：每个发现身份一条独立卷建议；未安装 0 条。"""
        self.assertEqual(self.m.partition_plan(self.home), [])
        for i in range(3):
            os.makedirs(os.path.join(self.home, "Documents", "xwechat_files", "wxid_%d" % i))
        plan = self.m.partition_plan(self.home)
        self.assertEqual(len(plan), 3)
        self.assertEqual(len({x["vol_key"] for x in plan}), 3)


def load_dev_mod():
    s = importlib.util.spec_from_file_location("wb_ram_dev_discover", os.path.join(HERE, ".ram_dev_discover.py"))
    m = importlib.util.module_from_spec(s)
    s.loader.exec_module(m)
    return m


class InstalledAppCandidateTests(unittest.TestCase):
    """D09–D13：已安装应用缓存候选逐实例发现（不绑定本机账号/应用）。"""

    def setUp(self):
        self.m = load_dev_mod()
        self.home = tempfile.mkdtemp(prefix="wb-appwatch-")
        self.apps = os.path.join(self.home, "Applications")
        os.makedirs(self.apps)

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def _install(self, appname, bid, display=None):
        root = os.path.join(self.apps, appname + ".app", "Contents")
        os.makedirs(root)
        plist = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
            '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">'
            '<plist version="1.0"><dict>'
            '<key>CFBundleIdentifier</key><string>%s</string>'
            '<key>CFBundleName</key><string>%s</string>'
            '</dict></plist>' % (bid, display or appname))
        with open(os.path.join(root, "Info.plist"), "w", encoding="utf-8") as f:
            f.write(plist)

    def test_d09_sandbox_browser_ready_and_missing(self):
        self._install("DemoBrowser", "com.demo.litebrowser", "Demo 浏览器")
        cands = self.m.installed_app_candidates(self.home, [self.apps])
        main = [x for x in cands if x["path"].endswith("Library/Containers/com.demo.litebrowser/Data/Library/Caches")]
        self.assertEqual(len(main), 1)
        self.assertFalse(main[0]["ready"])
        self.assertTrue(main[0]["primary"])
        self.assertEqual(main[0]["category"], "浏览器")
        os.makedirs(main[0]["path"])
        again = self.m.installed_app_candidates(self.home, [self.apps])
        self.assertTrue([x for x in again if x["path"] == main[0]["path"]][0]["ready"])

    def test_d10_non_cache_app_root_excluded(self):
        self._install("PlainTool", "com.demo.plaintool")
        cands = self.m.installed_app_candidates(self.home, [self.apps])
        self.assertEqual(cands, [], "无缓存语义的普通应用不得凭空生成候选")

    def test_d11_protected_paths_never_candidates(self):
        self._install("DemoBrowser", "com.demo.cookies.browser")
        cands = self.m.installed_app_candidates(self.home, [self.apps])
        self.assertTrue(cands)
        for c in cands:
            self.assertNotIn("cookies", c["path"].lower())

    def test_d12_single_primary_per_bundle_and_no_duplicates(self):
        self._install("DemoBrowser", "com.demo.litebrowser")
        cands = self.m.installed_app_candidates(self.home, [self.apps])
        prim = [x for x in cands if x.get("primary")]
        self.assertEqual(len(prim), 1)
        paths = [x["path"] for x in cands]
        self.assertEqual(len(paths), len(set(paths)))

    def test_d13_broken_plist_and_missing_root_ignored(self):
        root = os.path.join(self.apps, "Broken.app", "Contents")
        os.makedirs(root)
        with open(os.path.join(root, "Info.plist"), "w", encoding="utf-8") as f:
            f.write("not-a-plist")
        self.assertEqual(self.m.installed_app_candidates(self.home, [self.apps, "/nonexistent_apps_root"]), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
