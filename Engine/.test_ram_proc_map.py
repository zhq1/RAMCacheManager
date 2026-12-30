#!/usr/bin/env python3
"""统一多进程 / 多身份占用识别回归（P71/P72/P77）。"""
import importlib.util
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("wb_ram_proc_map", os.path.join(HERE, ".ram_proc_map.py"))
pm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pm)


class ProcMapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wb-procmap-")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _identity(self, wid, app="WeChat"):
        bundle = "com.tencent.xinWeChat." + wid
        root = os.path.join(self.tmp, "Library/Containers", bundle, "Data/Documents/xwechat_files")
        return {"key": "wechat-" + wid, "app": app, "kind": "wechat",
                "bundle": bundle, "wxid": wid,
                "data_root": root, "mount": os.path.join(root, ".wx_ramdisk")}

    def _by_bundle(self):
        return {"com.tencent.xinWeChat.alpha": "/Applications/微信-唐.app",
                "com.tencent.xinWeChat.beta": "/Applications/微信-Beta.app",
                "com.tencent.xinWeChat.bravo": "/Applications/微信-Beta小.app",
                "com.tencent.xinWeChat.gamma": "/Applications/微信-gamma.app",
                "com.tencent.qq": "/Applications/QQ.app"}

    def test_d01_four_wechat_instances_exact(self):
        """P71：4 微信实例并行，仅 alpha 运行，逐身份精确定位不串号。"""
        ids = [self._identity(w) for w in ("alpha", "beta", "bravo", "gamma")]
        by = self._by_bundle()
        procs = [
            ("100", "/Applications/微信-唐.app/Contents/MacOS/WeChat"),
            ("101", "WeChatHelper --base-bundle-id=5A4RE8SF68.com.tencent.xinWeChat.alpha"),
            ("102", "WeChatAppEx --wechat-files-path=" + os.path.join(ids[0]["data_root"], "wxid_alpha")),
        ]
        # monkeypatch 动态 bundle 与 exec 表
        orig_b, orig_e = pm.app_bundles, pm.app_bundles
        pm.app_bundles = lambda force=False: (by, {})
        try:
            res = pm.match_all(ids, procs=procs)
            self.assertEqual(res["wechat-alpha"]["pids"], ["100", "101", "102"])
            self.assertEqual(res["wechat-alpha"]["confidence"], "exact")
            for w in ("beta", "bravo", "gamma"):
                self.assertFalse(res["wechat-" + w]["running"])
                self.assertEqual(res["wechat-" + w]["confidence"], "exact_idle")
        finally:
            pm.app_bundles = orig_b

    def test_d02_snapshot_failure_conservative(self):
        """P72：进程快照失败时必须保守判运行中，禁止释放。"""
        ident = self._identity("beta")
        res = pm.match_identity(ident, procs=[], all_identities=[ident])
        self.assertFalse(res["conservative"])  # 空进程快照时 yo 未运行
        orig = pm.snapshot
        pm.snapshot = lambda force=False: (False, [])
        try:
            m = pm.match_identity(ident)
            self.assertTrue(m["running"])
            self.assertTrue(m["conservative"])
            self.assertEqual(m["confidence"], "unknown")
            self.assertFalse(pm.safe_to_touch(ident))
        finally:
            pm.snapshot = orig

    def test_d03_unassigned_sibling_process_blocks_all(self):
        """P72：同应用存在无法归属的进程 -> 全组保守判运行中，不误释放。"""
        ids = [self._identity(w) for w in ("alpha", "beta")]
        by = self._by_bundle()
        orig = pm.app_bundles
        pm.app_bundles = lambda force=False: (by, {})
        procs = [("200", "WeChatHelper --base-bundle-id=5A4RE8SF68.com.tencent.xinWeChat.unknown")]
        try:
            res = pm.match_all(ids, procs=procs)
            for ident in ids:
                self.assertTrue(res[ident["key"]]["conservative"])
                self.assertEqual(res[ident["key"]]["confidence"], "ambiguous")
        finally:
            pm.app_bundles = orig

    def test_d04_app_process_count_multi_instance(self):
        """P77：按应用统计全部实例进程数，无宽泛子串误伤。"""
        by = {"com.tencent.xinWeChat.beta": "/Applications/微信-Beta.app",
              "com.tencent.xinWeChat.alpha": "/Applications/微信-唐.app",
              "com.demo.devtool": "/Applications/DevTool.app"}
        orig = pm.app_bundles
        pm.app_bundles = lambda force=False: (by, {"WeChat": "/Applications/微信-Beta.app"})
        procs = [("1", "/Applications/微信-Beta.app/Contents/MacOS/WeChat"),
                 ("2", "WeChatHelper --base-bundle-id=5A4RE8SF68.com.tencent.xinWeChat.alpha")]
        try:
            self.assertEqual(pm.app_process_count("WeChat", procs=procs), 2)
            self.assertEqual(pm.app_process_count("Dev", procs=procs), 0)
        finally:
            pm.app_bundles = orig

    def test_d05_unknown_app_generic(self):
        """通用识别：任意未知软件按 bundle/路径精确判定，零硬编码。"""
        ident = {"key": "demo-a", "app": "DemoSuite", "bundle": "com.demo.suite.a",
                 "data_root": "/tmp/demo/a", "mount": "/tmp/demo/a/.ram"}
        orig = pm.app_bundles
        pm.app_bundles = lambda force=False: ({"com.demo.suite.a": "/Applications/Demo A.app"}, {})
        procs = [("9", "/Applications/Demo A.app/Contents/MacOS/DemoA --root=/tmp/demo/a")]
        try:
            self.assertEqual(pm.match_identity(ident, procs=procs)["pids"], ["9"])
            self.assertTrue(pm.safe_to_touch(ident, procs=[]))
        finally:
            pm.app_bundles = orig

    def test_d06_bundle_suffix_does_not_match_other_identity(self):
        """D06：身份 alpha 不得命中 alpha2；前缀关系必须按完整 token 判定。"""
        ids = [self._identity("alpha"), self._identity("alpha2")]
        orig = pm.app_bundles
        pm.app_bundles = lambda force=False: (self._by_bundle(), {})
        try:
            res = pm.match_all(ids, procs=[("300", "WeChatHelper --bundle=com.tencent.xinWeChat.alpha2")])
            self.assertFalse(res["wechat-alpha"]["running"])
            self.assertEqual(res["wechat-alpha"]["confidence"], "exact_idle")
            self.assertEqual(res["wechat-alpha2"]["pids"], ["300"])
        finally:
            pm.app_bundles = orig

    def test_d07_shared_data_root_never_proves_specific_identity(self):
        """D07：多个身份共享 data_root 时，仅共享根线索必须保守阻止全部释放。"""
        ids = [self._identity("alpha"), self._identity("beta")]
        shared_root = os.path.join(self.tmp, "shared_xwechat_files")
        for ident in ids:
            ident["data_root"] = shared_root
            ident["mount"] = os.path.join(shared_root, ".wx_ramdisk")
        orig = pm.app_bundles
        pm.app_bundles = lambda force=False: (self._by_bundle(), {})
        try:
            res = pm.match_all(ids, procs=[("301", "WeChatAppEx --root=" + ids[0]["data_root"])])
            for ident in ids:
                self.assertTrue(res[ident["key"]]["running"])
                self.assertEqual(res[ident["key"]]["confidence"], "ambiguous")
        finally:
            pm.app_bundles = orig

    def test_d08_single_identity_unknown_process_is_conservative(self):
        """D08：只有一个身份时，同应用未归属进程仍须阻塞释放。"""
        ident = self._identity("alpha")
        orig = pm.app_bundles
        pm.app_bundles = lambda force=False: (self._by_bundle(), {})
        try:
            res = pm.match_all([ident], procs=[("302", "WeChatHelper --base-bundle-id=x.com.tencent.xinWeChat.unknown")])
            self.assertTrue(res[ident["key"]]["running"])
            self.assertEqual(res[ident["key"]]["confidence"], "ambiguous")
            self.assertFalse(pm.safe_to_touch(ident, procs=[("302", "WeChatHelper --bundle=com.tencent.xinWeChat.unknown")]))
        finally:
            pm.app_bundles = orig

    def test_d09_account_id_in_terminal_command_is_not_process_match(self):
        """D09：终端/脚本文本中的账号 ID 不得冒充应用进程。"""
        ident = self._identity("alpha")
        orig = pm.app_bundles
        pm.app_bundles = lambda force=False: (self._by_bundle(), {})
        try:
            res = pm.match_all([ident], procs=[("303", "/bin/zsh -c echo com.tencent.xinWeChat.alpha")])
            self.assertFalse(res[ident["key"]]["running"])
        finally:
            pm.app_bundles = orig

    def test_d10_safari_background_services_not_app_running(self):
        """D10：Safari 退出后常驻 XPC/appex/服务不得判为 Safari 运行中，阻塞缓存迁移。"""
        by = {"com.apple.Safari": "/Applications/Safari.app"}
        execs = {}
        main = ("/Applications/Safari.app/Contents/MacOS/Safari -psn_0_123")
        services = [
            ("/System/Library/PrivateFrameworks/SafariSafeBrowsing.framework/"
             "com.apple.Safari.SafeBrowsing.Service"),
            ("/Library/Apple/System/Library/StagedFrameworks/Safari/SafariShared.framework/"
             "Versions/A/XPCServices/com.apple.Safari.History.xpc/Contents/MacOS/com.apple.Safari.History"),
            ("/Applications/Safari.app/Contents/PlugIns/CacheDeleteExtension.appex/"
             "Contents/MacOS/CacheDeleteExtension"),
        ]
        cases = [
            ("main_only", [("401", main)], 1),
            ("safebrowsing_only", [("402", services[0])], 0),
            ("history_xpc_only", [("403", services[1])], 0),
            ("appex_only", [("404", services[2])], 0),
            ("all_services", [("402", services[0]), ("403", services[1]), ("404", services[2])], 0),
            ("main_plus_services", [("401", main), ("402", services[0]), ("403", services[1])], 1),
        ]
        for cid, procs, want in cases:
            with self.subTest(case=cid):
                self.assertEqual(pm.app_process_count("Safari", procs=procs,
                                                      by_bundle=by, execs=execs), want, cid)

    def test_d11_background_services_excluded_from_identity_match(self):
        """D11：身份匹配同样排除系统 XPC/appex，但保留微信 Helper 等活跃实例。"""
        ident = self._identity("alpha")
        orig = pm.app_bundles
        pm.app_bundles = lambda force=False: (self._by_bundle(), {})
        xpc = [("405", "/Library/Apple/System/Library/StagedFrameworks/Safari/"
                       "SafariShared.framework/Versions/A/XPCServices/com.apple.Safari.History.xpc/"
                       "Contents/MacOS/com.apple.Safari.History")]
        helper = [("406", "/Applications/微信-唐.app/Contents/MacOS/WeChatAppEx.app/Contents/MacOS/"
                          "WeChatAppEx --wechat-files-path=" + ident["data_root"])]
        try:
            self.assertFalse(pm.match_identity(ident, procs=xpc)["running"])
            self.assertFalse(pm.match_all([ident], procs=xpc)[ident["key"]]["running"])
            self.assertTrue(pm.match_identity(ident, procs=helper)["running"])
            self.assertTrue(pm.match_all([ident], procs=helper)[ident["key"]]["running"])
        finally:
            pm.app_bundles = orig

    def test_d12_three_part_bundle_token_is_app_not_vendor(self):
        """D12：com.vendor.app 三段 bundle 的应用 token 取 app 而非 vendor，微信运行不阻塞 QQ 空闲判定。"""
        wx = self._identity("alpha")
        qq = {"key": "qq", "app": "QQ", "kind": "qq", "bundle": "com.tencent.qq",
              "data_root": os.path.join(self.tmp, "Library/Containers/com.tencent.qq/Data/Library/Application Support/QQ"),
              "mount": os.path.join(self.tmp, "Library/Containers/com.tencent.qq/Data/Library/Application Support/QQ/.wx_ramdisk")}
        by = self._by_bundle()
        procs = [("100", "/Applications/微信-唐.app/Contents/MacOS/WeChat"),
                 ("102", "WeChatAppEx --wechat-files-path=" + os.path.join(wx["data_root"], "wxid_alpha"))]
        orig = pm.app_bundles
        pm.app_bundles = lambda force=False: (by, {})
        try:
            toks = pm.app_tokens(qq, by, {})
            self.assertIn("qq", [t.lower() for t in toks])
            self.assertNotIn("tencent", [t.lower() for t in toks])
            res = pm.match_all([wx, qq], procs=procs)
            self.assertTrue(res[wx["key"]]["running"])
            self.assertFalse(res["qq"]["running"], "微信运行不得把同厂商 QQ 判为运行中")
            self.assertEqual(res["qq"]["confidence"], "exact_idle")
        finally:
            pm.app_bundles = orig



if __name__ == "__main__":
    unittest.main(verbosity=2)
