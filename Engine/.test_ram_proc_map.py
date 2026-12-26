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
        return {"com.tencent.xinWeChat.tang": "/Applications/微信-唐.app",
                "com.tencent.xinWeChat.yo": "/Applications/微信-哟.app",
                "com.tencent.xinWeChat.yoxiao": "/Applications/微信-哟小.app",
                "com.tencent.xinWeChat.zhq": "/Applications/微信-zhq.app",
                "com.tencent.qq": "/Applications/QQ.app"}

    def test_d01_four_wechat_instances_exact(self):
        """P71：4 微信实例并行，仅 tang 运行，逐身份精确定位不串号。"""
        ids = [self._identity(w) for w in ("tang", "yo", "yoxiao", "zhq")]
        by = self._by_bundle()
        procs = [
            ("100", "/Applications/微信-唐.app/Contents/MacOS/WeChat"),
            ("101", "WeChatHelper --base-bundle-id=5A4RE8SF68.com.tencent.xinWeChat.tang"),
            ("102", "WeChatAppEx --wechat-files-path=" + ids[0]["data_root"]),
        ]
        # monkeypatch 动态 bundle 与 exec 表
        orig_b, orig_e = pm.app_bundles, pm.app_bundles
        pm.app_bundles = lambda force=False: (by, {})
        try:
            res = pm.match_all(ids, procs=procs)
            self.assertEqual(res["wechat-tang"]["pids"], ["100", "101", "102"])
            self.assertEqual(res["wechat-tang"]["confidence"], "exact")
            for w in ("yo", "yoxiao", "zhq"):
                self.assertFalse(res["wechat-" + w]["running"])
                self.assertEqual(res["wechat-" + w]["confidence"], "exact_idle")
        finally:
            pm.app_bundles = orig_b

    def test_d02_snapshot_failure_conservative(self):
        """P72：进程快照失败时必须保守判运行中，禁止释放。"""
        ident = self._identity("yo")
        ok, procs = pm.snapshot(force=True)
        if not ok:
            return
        res = pm.match_identity(ident, procs=None, all_identities=[ident])
        self.assertFalse(res["conservative"])  # 快照正常时 yo 未运行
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
        ids = [self._identity(w) for w in ("tang", "yo")]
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
        by = {"com.tencent.xinWeChat.yo": "/Applications/微信-哟.app",
              "com.tencent.xinWeChat.tang": "/Applications/微信-唐.app",
              "com.demo.devtool": "/Applications/DevTool.app"}
        orig = pm.app_bundles
        pm.app_bundles = lambda force=False: (by, {"WeChat": "/Applications/微信-哟.app"})
        procs = [("1", "/Applications/微信-哟.app/Contents/MacOS/WeChat"),
                 ("2", "WeChatHelper --base-bundle-id=5A4RE8SF68.com.tencent.xinWeChat.tang")]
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
