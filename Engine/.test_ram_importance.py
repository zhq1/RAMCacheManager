#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""通用程序目录重要性评分 + 显存直放逐实例覆盖（G01-G16）。

全部在临时目录隔离运行，不触碰真实微信/QQ/浏览器容器。
"""
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, filename))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


PNG = b"\x89PNG\r\n\x1a\n" + b"P" * 65500
JPG = b"\xff\xd8\xff\xe0" + b"J" * 65500
HTML = b"<!DOCTYPE html><html><body>cache</body></html>"
JS = b"function f(){return 1;}"
SQLITE = b"SQLite format 3\x00" + b"S" * 96
ENCDB = b"\x9d\x12\x4a\x77" + b"E" * 120  # 微信 SQLCipher/WCDB 加密库魔数
MMKV = b"MMKV" + b"M" * 96
PLIST = b"bplist00" + b"P" * 96


class ImportanceTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="wb_imp_", dir="/tmp")
        self.home = os.path.join(self.root, "home")
        self.ram = os.path.join(self.root, "state")
        self.vram = os.path.join(self.root, "vram")
        for d in (self.home, self.ram, self.vram):
            os.makedirs(d, exist_ok=True)
        self.imp = load("wb_importance_test", ".ram_importance.py")
        self.tier = load("wb_vram_tier_for_imp", ".ram_vram_tier.py")
        self.social = load("wb_social_for_imp", ".ram_social.py")
        self._env = dict(os.environ)
        os.environ.update({
            "WB_SOCIAL_HOME": self.home,
            "WB_RAM_HOME": self.ram,
            "WB_VRAM_MNT": self.vram,
            "WB_RAM_MNT": os.path.join(self.root, "ram"),
            "WB_VRAM_TIER_TEST_MOUNT": "1",
            "WB_VRAM_TIER_ONLY_CUSTOM": "1",
            "WB_VRAM_TIER_STATUS": os.path.join(self.ram, "vramfs_status.json"),
            "WB_VRAM_TIER_STATE": os.path.join(self.ram, "vram_tier.json"),
            "WB_VRAM_TIER_REPORT": os.path.join(self.ram, "vram_tier_report.json"),
            "WB_VRAM_TIER_SOCIAL_ROOT": os.path.join(self.vram, "_social"),
        })
        self.now = time.time()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        shutil.rmtree(self.root, ignore_errors=True)

    def _mk(self, path, name, data, age=0):
        p = os.path.join(path, name)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)
        if age:
            t = self.now - age
            os.utime(p, (t, t))
        return p

    def _wx(self, bundle, acct, rel, files):
        base = os.path.join(self.home, "Library/Containers", bundle, "Data",
                            "Documents", "xwechat_files", acct, rel)
        os.makedirs(base, exist_ok=True)
        for i, (fn, data) in enumerate(files):
            self._mk(base, fn, data)
        return base

    def _status(self, quota=512.0, used=0.0):
        d = {"daemon": True, "enabled": True, "mounted": True,
             "quota_mib": quota, "used_mib": used,
             "updated": self.now, "heartbeat": self.now,
             "hard_limit_mib": 1024}
        with open(os.environ["WB_VRAM_TIER_STATUS"], "w", encoding="utf-8") as f:
            json.dump(d, f)

    def _run_enforce(self, active=True):
        orig_status = self.tier._STATUS_CACHE.copy()
        orig_mount = self.tier._STATUS_CACHE.get("val")
        self.addCleanup(self.tier._STATUS_CACHE.clear)
        self.addCleanup(lambda: self.tier._STATUS_CACHE.update(orig_status))
        return self.tier.social_enforce(dry_run=False, active=active, now=self.now)

    # ---------- G01：纯图片 HttpResource（多账户运行中） ----------
    def test_g01_pure_image_http_resource_hot_safe(self):
        for bundle, acct in (("com.tencent.xinWeChat.a", "wxid_a"),
                             ("com.tencent.xinWeChat.b", "wxid_b"),
                             ("com.tencent.xinWeChat.c", "wxid_c")):
            d = self._wx(bundle, acct, "cache/2026-12/HttpResource",
                         [("%032x" % (i + 1), JPG if i % 2 else PNG) for i in range(8)])
            r = self.imp.score_directory(d, now=self.now)
            self.assertEqual(r["tier"], self.imp.CACHE, d)
            self.assertLessEqual(r["importance"], 20, d)
            self.assertTrue(r["hot_safe"], d)
            self.assertEqual(r["image_ratio"], 1.0, d)
            self.assertEqual(r["persist_files"], 0, d)

    # ---------- G02：混合 SQLite 拒绝 ----------
    def test_g02_mixed_sqlite_rejected(self):
        d = self._wx("com.tencent.xinWeChat.mix", "wxid_mix", "cache/2026-12/HttpResource",
                     [("a.jpg", JPG), ("b.png", PNG), ("state.db", SQLITE)])
        r = self.imp.score_directory(d, now=self.now)
        self.assertEqual(r["tier"], self.imp.PERSIST)
        self.assertEqual(r["importance"], 100)
        self.assertFalse(r["hot_safe"])

    # ---------- G03：加密业务库按文件名保护 ----------
    def test_g03_encrypted_db_binary_protected(self):
        for rel in ("applet/data/8", "db_storage/message", "business/xweb/mmkv"):
            d = os.path.join(self.home, "Library/Containers/com.tencent.xinWeChat.enc",
                             "Data/Documents", rel)
            if "applet/data" in rel:
                self._mk(d, "applet.db", ENCDB)
                self._mk(d, "applet.db-wal", ENCDB)
            elif "db_storage" in rel:
                self._mk(d, "message.db", ENCDB)
            else:
                self._mk(d, "mmkv.bin", ENCDB)
            r = self.imp.score_directory(d, now=self.now)
            self.assertEqual(r["tier"], self.imp.PERSIST, rel)
            self.assertFalse(r["hot_safe"], rel)

    # ---------- G04：头像/表情只读资源留盘 ----------
    def test_g04_readonly_static_assets(self):
        for rel, fn, data in (
            ("applet/publicLib/1697", "publicLib.wxapkg", b"W" * 512),
            ("xworker/mpxworker/resources", "a.png", PNG),
            ("all_users/head_imgs", "avatar.png", PNG),
        ):
            d = os.path.join(self.home, "Library/Containers/com.tencent.xinWeChat.ro",
                             "Data/Documents", rel)
            self._mk(d, fn, data, age=3 * 86400)
            r = self.imp.score_directory(d, now=self.now)
            self.assertEqual(r["tier"], self.imp.READONLY, rel)
            self.assertGreaterEqual(r["importance"], 40, rel)
            self.assertFalse(r["hot_safe"], rel)

    # ---------- G05：小程序包缓存 ----------
    def test_g05_xworker_package_cache(self):
        for rel in ("xworker/mpxworker/local", "xworker/liteapp/local",
                    "xworker/wgliteapp/local", "applet/codecache"):
            d = os.path.join(self.home, "Library/Containers/com.tencent.xinWeChat.pkg",
                             "Data/Documents/app_data/radium/users/u1", rel)
            self._mk(d, "index.js", JS)
            self._mk(d, "index.html", HTML)
            r = self.imp.score_directory(d, now=self.now)
            self.assertEqual(r["tier"], self.imp.CACHE, rel)
            self.assertLessEqual(r["importance"], 35, rel)

    # ---------- G06：朋友圈/小程序图标/气泡/缩略图逐实例 ----------
    def test_g06_social_image_cache_per_instance(self):
        cases = (
            ("cache/2026-12/Sns/Img/ab", PNG),
            ("cache/2026-12/Sns/Temp", JPG),
            ("cache/2026-12/WeAppIcon", PNG),
            ("cache/2026-12/Message/h1/Bubble", JPG),
            ("cache/2026-12/Message/h1/Thumb", PNG),
            ("cache/2026-12/Message/h1/ImageTemp", JPG),
            ("cache/2026-12/Emoticon/ab", PNG),
        )
        for rel, img in cases:
            d = self._wx("com.tencent.xinWeChat.sns", "wxid_sns", rel,
                         [("f%02d" % i, img) for i in range(6)])
            r = self.imp.score_directory(d, now=self.now)
            self.assertEqual(r["tier"], self.imp.CACHE, rel)
            self.assertLessEqual(r["importance"], 20, rel)
            self.assertTrue(r["hot_safe"], rel)

    # ---------- G07：QQ 可再生缓存逐实例 ----------
    def test_g07_qq_regenerable_dirs(self):
        base = os.path.join(self.home, "Library/Containers/com.tencent.qq",
                            "Data/Library/Application Support/QQ/nt_qq_x1")
        for rel, fn, data in (
            ("nt_data/log-cache", "a.log", b"log-line\n" * 20),
            ("nt_temp", "tmp.dat", b"tmp" * 40),
            ("nt_data/Log", "b.log", b"log-line\n" * 20),
        ):
            d = os.path.join(base, rel)
            self._mk(d, fn, data)
            r = self.imp.score_directory(d, now=self.now)
            self.assertEqual(r["tier"], self.imp.CACHE, rel)
            self.assertLessEqual(r["importance"], 35, rel)
        for rel in ("nt_db", "nt_data/Pic", "nt_data/Emoji/personal_emoji/Ori"):
            d = os.path.join(base, rel)
            self._mk(d, "a.db" if rel == "nt_db" else "img.jpg",
                     ENCDB if rel == "nt_db" else JPG)
            r = self.imp.score_directory(d, now=self.now)
            self.assertEqual(r["tier"], self.imp.PERSIST, rel)

    # ---------- G08：浏览器/通用程序缓存逐实例 ----------
    def test_g08_browser_cache_dirs(self):
        base = os.path.join(self.home, "Library/Application Support/Google/Chrome")
        for rel, fn, data in (
            ("Default/Code Cache/js", "a.bin", b"V8" * 40),
            ("Default/GPUCache", "data_0", b"G" * 40),
            ("Default/DawnCache", "data_0", b"D" * 40),
            ("Default/Service Worker/CacheStorage", "entry", b"S" * 40),
            ("Safe Browsing", "UrlMalBin.store", b"B" * 40),
            ("CertificateRevocation", "crl-set", b"C" * 40),
            ("component_crx_cache", "crx", b"Z" * 40),
        ):
            d = os.path.join(base, rel)
            self._mk(d, fn, data)
            r = self.imp.score_directory(d, now=self.now)
            self.assertEqual(r["tier"], self.imp.CACHE, rel)
            self.assertLessEqual(r["importance"], 35, rel)
        for rel, fn, data in (
            ("Default/IndexedDB", "a.leveldb", b"I" * 40),
            ("Default/Local Storage/leveldb", "a.log", b"L" * 40),
            ("Default/Cookies", "Cookies", SQLITE),
            ("Default/Preferences", "Preferences", b"{}"),
        ):
            d = os.path.join(base, rel)
            self._mk(d, fn, data)
            r = self.imp.score_directory(d, now=self.now)
            self.assertEqual(r["tier"], self.imp.PERSIST, rel)

    # ---------- G09 / G15：多开多账户隔离 + 新程序自动发现 ----------
    def test_g09_and_g15_multi_instance_and_new_app_discovery(self):
        for bundle, acct in (("com.tencent.xinWeChat.a", "wxid_a"),
                             ("com.tencent.xinWeChat.a", "wxid_a2"),
                             ("com.tencent.xinWeChat.b", "wxid_b"),
                             ("com.unknown.vendor.newapp", "profile_1")):
            self._wx(bundle, acct, "cache/2026-12/HttpResource",
                     [("f1.jpg", JPG), ("f2.png", PNG), ("f3.jpg", JPG), ("f4.jpg", JPG)])
        found = self.imp.discover_directories(home=self.home)
        keys = [e["key"] for e in found]
        self.assertEqual(len(keys), len(set(keys)), "候选 key 必须唯一")
        hits = [e for e in found if e["rel"].endswith("cache/2026-12/HttpResource")]
        self.assertEqual(len(hits), 4, "全部实例/账户/新程序均应自动发现: %r" % hits)
        self.assertEqual(len(set(e["owner"] for e in hits)), 3, "按真实容器隔离")
        self.assertEqual(len(set(e["rel"] for e in hits)), 4, "同容器内多账户独立隔离")

    # ---------- G10 / G11：运行中热安全门控 ----------
    def test_g10_g11_running_hot_safe_gate(self):
        m = self.social
        t = self.tier
        orig_running = m.identity_running_map
        self.addCleanup(setattr, m, "identity_running_map", orig_running)
        m.identity_running_map = lambda roots: {"wechat-a": True, "wechat-b": True}
        # a: 运行中纯图片缓存（hot_safe=True）
        self._wx("com.tencent.xinWeChat.a", "wxid_a", "cache/2026-12/HttpResource",
                 [("%032x" % (i + 1), JPG) for i in range(8)])
        # b: 运行中混合目录（hot_safe=False）
        self._wx("com.tencent.xinWeChat.b", "wxid_b", "cache/2026-12/HttpResource",
                 [("%032x" % (i + 1), JPG) for i in range(8)] + [("state.db", SQLITE)])
        roots = [{"key": "wechat-a", "kind": "wechat", "data_root": os.path.join(
            self.home, "Library/Containers/com.tencent.xinWeChat.a/Data/Documents/xwechat_files")},
            {"key": "wechat-b", "kind": "wechat", "data_root": os.path.join(
                self.home, "Library/Containers/com.tencent.xinWeChat.b/Data/Documents/xwechat_files")}]
        orig_roots = m.roots
        self.addCleanup(setattr, m, "roots", orig_roots)
        m.roots = lambda: roots
        entries = t._social_direct_entries(m, {"wechat-a": True, "wechat-b": True}, self.now)
        self.assertTrue(any(e["rkey"] == "wechat-a" and e["hot_safe"] for e in entries))
        self.assertFalse(any(e["rkey"] == "wechat-b" for e in entries))

    # ---------- G11b：多开运行态精确门控（通用发现器） ----------
    def test_g11b_multi_instance_running_gate(self):
        m = self.social
        t = self.tier
        orig_running = m.identity_running_map
        self.addCleanup(setattr, m, "identity_running_map", orig_running)
        m.identity_running_map = lambda roots: {"wechat-yo": True, "wechat-zhq": False}
        orig_roots = m.roots
        self.addCleanup(setattr, m, "roots", orig_roots)
        roots = [
            {"key": "wechat-yo", "kind": "wechat", "app": "WeChat",
             "bundle": "com.tencent.xinWeChat.yo", "data_root": ""},
            {"key": "wechat-zhq", "kind": "wechat", "app": "WeChat",
             "bundle": "com.tencent.xinWeChat.zhq", "data_root": ""},
        ]
        m.roots = lambda: roots
        for bundle, uid in (("com.tencent.xinWeChat.yo", "u_yo"),
                            ("com.tencent.xinWeChat.zhq", "u_zhq")):
            cc = os.path.join(self.home, "Library/Containers", bundle, "Data",
                              "Documents/app_data/radium/users", uid, "applet/codecache")
            self._mk(cc, "blob", b"V8" * 300000)  # 600 KiB，越过最小纳管体积
        entries = t._general_direct_entries(m, {"wechat-yo": True, "wechat-zhq": False}, self.now)
        cc_hits = [e for e in entries if "applet/codecache" in e["rel"]]
        self.assertEqual(len(cc_hits), 1, "仅退出实例的非热安全 codecache 可迁")
        self.assertIn("com.tencent.xinWeChat.zhq", cc_hits[0]["path"])
        self.assertFalse(cc_hits[0]["running"])

    # ---------- G11c：通用程序进程运行态与多开精确隔离 ----------
    def test_g11c_generic_running_process_detection(self):
        t = self.tier
        procs = [(101, "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
                 (102, "/Applications/Codex.app/Contents/MacOS/Codex")]
        br = {"com.tencent.xinwechat.a": True, "com.tencent.xinwechat.zhq": False,
              "com.tencent.qq": True}
        fr = {"wechat": True, "a": True, "zhq": False, "qq": True, "tang": True}
        cases = (
            ("Google", br, fr, "Chrome/Default/Service Worker", procs, True),
            ("Codex", br, fr, "CertificateRevocation", procs, True),
            ("QQ", br, fr, "Partitions/qqnt_9210/Cache", procs, True),
            ("com.tencent.xinWeChat.a", br, fr, "Documents/app_data/radium/cache", procs, True),
            ("com.tencent.xinWeChat.zhq", br, fr, "Documents/app_data/radium/cache", procs, False),
            ("com.tencent.xinWeChat.tang", br, fr, "Documents/app_data/radium/cache", procs, True),
            ("Google", br, fr, "Chrome/Safe Browsing", [], False),
        )
        for owner, b, f, rel, p, expect in cases:
            self.assertEqual(t._owner_running(owner, b, f, rel=rel, procs=p),
                             expect, "%s / %s" % (owner, rel))

    # ---------- G12-G14：显存直放 / 需求上报 / 自愈 / 回滚 ----------
    def test_g12_to_g14_direct_enforce_demand_heal_rollback(self):
        m = self.social
        t = self.tier
        orig_running = m.identity_running_map
        self.addCleanup(setattr, m, "identity_running_map", orig_running)
        m.identity_running_map = lambda roots: {"wechat-a": True}
        orig_roots = m.roots
        self.addCleanup(setattr, m, "roots", orig_roots)
        root_a = os.path.join(self.home, "Library/Containers/com.tencent.xinWeChat.a",
                              "Data/Documents/xwechat_files")
        root_b = os.path.join(self.home, "Library/Containers/com.tencent.xinWeChat.b",
                              "Data/Documents/xwechat_files")
        m.roots = lambda: [
            {"key": "wechat-a", "kind": "wechat", "data_root": root_a, "annex": {}},
            {"key": "wechat-b", "kind": "wechat", "data_root": root_b, "annex": {}},
        ]
        img_a = self._wx("com.tencent.xinWeChat.a", "wxid_a", "cache/2026-12/HttpResource",
                         [("f%02d.jpg" % i, JPG) for i in range(8)])
        img_b = self._wx("com.tencent.xinWeChat.b", "wxid_b", "cache/2026-12/HttpResource",
                         [("f%02d.png" % i, PNG) for i in range(8)])
        os.environ.pop("WB_VRAM_TIER_ONLY_CUSTOM", None)
        self._status()
        self.addCleanup(os.environ.__setitem__, "WB_VRAM_TIER_ONLY_CUSTOM", "1")

        # G12：active=False 不改链
        rep0 = self._run_enforce(active=False)
        self.assertEqual(rep0["errors"], [])
        self.assertFalse(os.path.islink(img_a))
        self.assertFalse(os.path.islink(img_b))

        # G10：运行中纯图片热切换直放显存
        rep = self._run_enforce(active=True)
        self.assertEqual(rep["errors"], [])
        self.assertTrue(os.path.islink(img_a), "运行中 hot_safe 目录应直放显存")
        self.assertTrue(os.path.islink(img_b), "多开实例均应直放显存")
        self.assertTrue(os.path.isfile(os.path.join(img_a, "f00.jpg")))
        self.assertTrue(os.path.isfile(os.path.join(img_b, "f00.png")))
        self.assertNotIn("内存盘社交数据", os.readlink(img_a))
        dem = json.load(open(t.social_demand_path(), encoding="utf-8"))
        self.assertGreater(dem["demand_mib"], 0.0)

        # G13：显存卷重建后自愈为空目录，不悬空
        tgt_a = os.path.realpath(img_a)
        shutil.rmtree(tgt_a, ignore_errors=True)
        rep2 = self._run_enforce(active=True)
        self.assertEqual(rep2["errors"], [])
        self.assertTrue(os.path.islink(img_a) and os.path.isdir(img_a))

        # G14：复制失败回滚，原目录仍可读
        src_rollback = self._wx("com.tencent.xinWeChat.a", "wxid_rollback",
                                "cache/2026-12/HttpResource",
                                [("r%02d.jpg" % i, JPG) for i in range(6)])
        orig_copy = t._social_copy_to
        def fail_copy(target, src, reuse=False):
            if os.path.abspath(src) == os.path.abspath(src_rollback):
                return False
            return orig_copy(target, src, reuse=reuse)
        self.addCleanup(setattr, t, "_social_copy_to", orig_copy)
        t._social_copy_to = fail_copy
        rep3 = self._run_enforce(active=True)
        self.assertTrue(all("复制到显存失败" in str(err[1]) for err in rep3["errors"]),
                        "仅允许注入的复制失败错误: %r" % rep3["errors"])
        self.assertFalse(os.path.islink(src_rollback))
        self.assertEqual(len(os.listdir(src_rollback)), 6)

    # ---------- G17：禁止 chat/祖先目录整体直放（聊天图片恢复回归） ----------
    def test_g17_chat_and_ancestor_dirs_never_general_direct(self):
        m = self.social
        t = self.tier
        orig_running = m.identity_running_map
        self.addCleanup(setattr, m, "identity_running_map", orig_running)
        m.identity_running_map = lambda roots: {"wechat-a": True}
        orig_roots = m.roots
        self.addCleanup(setattr, m, "roots", orig_roots)
        m.roots = lambda: [{"key": "wechat-a", "kind": "wechat", "app": "WeChat",
                            "bundle": "com.tencent.xinWeChat.a", "data_root": ""}]
        doc = os.path.join(self.home, "Library/Containers/com.tencent.xinWeChat.a",
                           "Data/Documents/xwechat_files/wxid_a")
        for rel in ("cache", "cache/2026-12/Message/h1/Bubble",
                    "cache/2026-12/Message/h1/Thumb", "cache/2026-12/Sns/Img/ab",
                    "temp", "temp/ImageTemp"):
            d = os.path.join(doc, rel)
            self._mk(d, "img.jpg", JPG)
            self._mk(d, "img2.png", PNG)
        entries = t._general_direct_entries(m, {"wechat-a": True}, self.now)
        self.assertEqual(entries, [], "聊天图片/祖先目录禁止通用整体直放: %r" %
                         [e["path"] for e in entries])

    # ---------- G18：TTL 清理绝不触碰聊天缓存 ----------
    def test_g18_ttl_cleanup_excludes_chat_cache(self):
        t = self.tier
        chat = os.path.join(self.ram, "chat", "Message", "h1", "Bubble")
        http = os.path.join(self.ram, "http", "HttpResource")
        old = self.now - 100 * 3600
        f_chat = self._mk(chat, "a.jpg", JPG)
        f_http = self._mk(http, "b.jpg", JPG)
        os.utime(f_chat, (old, old))
        os.utime(f_http, (old, old))
        smap = {"/src/chat": {"direct": True, "target": chat},
                "/src/http": {"direct": True, "target": http}}
        rep = t.cleanup_direct_caches(smap, self.now, dry_run=True, min_interval=0)
        self.assertEqual(rep["deleted"], 1)
        self.assertTrue(os.path.exists(f_chat), "聊天图片缓存不得 TTL 删除")
        self.assertEqual(t.cleanup_direct_caches(
            {"/src/chat": {"direct": True, "target": chat}}, self.now,
            dry_run=True, min_interval=0)["deleted"], 0)

    # ---------- G19：悬空显存直放软链自愈（Chrome 下载挂起回归） ----------
    def test_g19_repair_dangling_vram_links(self):
        t = self.tier
        vgen = os.path.join(self.vram, "_social", t.GENERAL_DIR) + os.sep
        app = os.path.join(self.home, "Library/Application Support/Google/Chrome")
        # 1) 有回滚备份：恢复原目录内容
        with_bak = os.path.join(app, "Safe Browsing")
        os.makedirs(with_bak + ".wb_direct_bak", exist_ok=True)
        self._mk(with_bak + ".wb_direct_bak", "sb.dat", b"safe-browsing-db")
        os.symlink(os.path.join(vgen, "deadbeef"), with_bak)
        # 2) 无回滚备份：重建真实空目录，消除 ENOENT
        no_bak = os.path.join(app, "Crashpad")
        os.symlink(os.path.join(vgen, "cafebabe"), no_bak)
        # 3) 健康软链不得被改动
        healthy = os.path.join(app, "Cache")
        target = os.path.join(vgen, "live")
        os.makedirs(target, exist_ok=True)
        os.symlink(target, healthy)
        rep = t.repair_dangling_vram_links(home=self.home, now=self.now,
                                           dry_run=True, force=True)
        self.assertEqual(len(rep), 2)
        self.assertTrue(os.path.islink(with_bak))
        rep = t.repair_dangling_vram_links(home=self.home, now=self.now, force=True)
        self.assertEqual(len(rep), 2, "恰好修复 2 条悬空软链: %r" % (rep,))
        self.assertTrue(os.path.isdir(with_bak))
        self.assertFalse(os.path.islink(with_bak))
        self.assertEqual(open(os.path.join(with_bak, "sb.dat"), "rb").read(), b"safe-browsing-db")
        self.assertTrue(os.path.isdir(no_bak) and not os.path.islink(no_bak))
        self.assertTrue(os.path.islink(healthy) and os.readlink(healthy) == target)
        self.assertEqual(t.repair_dangling_vram_links(home=self.home, now=self.now, force=True), [])

    # ---------- G20：浏览器安全/崩溃基础设施禁止直放显存 ----------
    def test_g20_critical_browser_dirs_never_general_direct(self):
        m = self.social
        t = self.tier
        orig_roots = m.roots
        orig_running = m.identity_running_map
        self.addCleanup(setattr, m, "roots", orig_roots)
        self.addCleanup(setattr, m, "identity_running_map", orig_running)
        m.roots = lambda: []
        m.identity_running_map = lambda roots: {}
        chrome = os.path.join(self.home, "Library/Application Support/Google/Chrome")
        for name in ("Safe Browsing", "Crashpad", "CertificateRevocation",
                     "ShaderCache", "OptimizationHints"):
            d = os.path.join(chrome, name)
            self._mk(d, "a.jpg", JPG)
            self._mk(d, "b.png", PNG)
            self._mk(d, "c.dat", b"x" * 700000)
            rep = self.imp.score_directory(d, now=self.now)
            self.assertEqual(rep["tier"], self.imp.CACHE, name)
            self.assertLessEqual(rep["importance"], 35, name)
        entries = t._general_direct_entries(m, {}, self.now)
        self.assertEqual(entries, [], "安全/崩溃目录禁止直放显存: %r" %
                         [e["path"] for e in entries])

    # ---------- G16：保护证据逐实例一票否决 ----------
    def test_g16_persist_veto_per_instance(self):
        cases = (
            ("db_storage/message", "message.db", SQLITE),
            ("db_storage/contact", "contact.db", ENCDB),
            ("db_storage/MMKV", "a.mmkv", MMKV),
            ("config", "a.plist", PLIST),
            ("msg/attach/2026-12", "img.jpg", JPG),
            ("msg/video/2026-12", "v.mp4", b"\x00\x00\x00\x18ftypmp42"),
            ("login", "session.dat", b"token"),
        )
        for rel, fn, data in cases:
            d = os.path.join(self.home, "Library/Containers/com.tencent.xinWeChat.v",
                             "Data/Documents/xwechat_files/wxid_v", rel)
            self._mk(d, fn, data)
            r = self.imp.score_directory(d, now=self.now)
            self.assertEqual(r["tier"], self.imp.PERSIST, rel)
            self.assertFalse(r["hot_safe"], rel)


if __name__ == "__main__":
    unittest.main(verbosity=2)
