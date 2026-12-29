#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""分类器回归：内容签名 sniff + 路径语义 + 目录级建议 + 微信直放显存候选枚举。"""
import importlib.util
import os
import shutil
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name, fn):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, fn))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def touch(path, data, mtime=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    if mtime is not None:
        os.utime(path, (mtime, mtime))


class ClassifyTests(unittest.TestCase):
    def setUp(self):
        self.m = load("wb_data_classify_test", ".ram_data_classify.py")
        self.root = tempfile.mkdtemp(prefix="wb_cls_")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_k01_sniff_magic_not_extension(self):
        m = self.m
        self.assertEqual(m.sniff_bytes(b"SQLite format 3\x00" + b"\x00" * 64), "sqlite")
        self.assertEqual(m.sniff_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32), "image")
        self.assertEqual(m.sniff_bytes(b"\x1f\x8b\x08" + b"\x00" * 32), "gzip")
        self.assertEqual(m.sniff_bytes(b"<!DOCTYPE html><html></html>"), "html")
        self.assertEqual(m.sniff_bytes(b"function a(){return 1}"), "js")
        self.assertEqual(m.sniff_bytes(b"{\"a\":1}"), "json")
        self.assertEqual(m.sniff_bytes(b"MMKV\x00\x00"), "mmkv")
        self.assertEqual(m.sniff_bytes(b""), "empty")
        self.assertEqual(m.sniff_bytes(b"\x00\x01\x02\x03\xfe\xff" * 8), "binary")
        # 内容优先：.dat 文件实际是 SQLite 仍判 PERSIST
        p = os.path.join(self.root, "cache", "fake.dat")
        touch(p, b"SQLite format 3\x00" + b"\x00" * 128)
        self.assertEqual(m.sniff_file(p), "sqlite")
        t, _ = m.classify_file("fake.dat", "sqlite", "fake.dat", p)
        self.assertEqual(t, m.PERSIST)

    def test_k02_path_semantics_tiers(self):
        m = self.m
        cases = [
            ("index.html", "html", "cache/2026-12/Sns/a/index.html",
             "/x/cache/2026-12/Sns/a/index.html", m.CACHE),
            ("pkg.js", "js", "xworker/liteapp/local/packages/x/main/1/dist/pkg.js",
             "/x/xworker/liteapp/local/packages/x/main/1/dist/pkg.js", m.CACHE),
            ("liteapp.pem", "text", "packages/x/dist/liteapp.pem",
             "/x/xworker/liteapp/local/packages/x/dist/liteapp.pem", m.CACHE),
            ("blob", "binary", "26333/abc-V0FXZWJ2aWV3",
             "/x/applet/codecache/26333/abc-V0FXZWJ2aWV3", m.CACHE),
            ("publicLib.wxapkg", "binary", "publicLib/1697/publicLib.wxapkg",
             "/x/applet/publicLib/1697/publicLib.wxapkg", m.READONLY),
            ("zh.txt", "text", "zh.txt",
             "/x/cache/2026-12/HttpResource/zh.txt", m.READONLY),
            ("a.png", "image", "ttf/a.png",
             "/x/xworker/mpxworker/resources/ttf/a.png", m.READONLY),
            ("applet.db", "sqlite", "data/8/applet.db",
             "/x/applet/data/8/applet.db", m.PERSIST),
            ("*.dat", "binary", "msg/attach/x/2026-12/abc.dat",
             "/x/wxid_a/msg/attach/x/2026-12/abc.dat", m.PERSIST),
            ("Cookies", "binary", "multitab_abc/Cookies",
             "/x/radium/web/profiles/multitab_abc/Cookies", m.PERSIST),
            ("state.mmkv", "mmkv", "mmkv/state",
             "/x/radium/users/u1/mmkv/state", m.PERSIST),
            ("index.css", "css", "multitab_abc/Local Storage/x/index.css",
             "/x/radium/web/profiles/multitab_abc/Local Storage/x/index.css", m.PERSIST),
            ("x.bin", "binary", "misc/x.bin", "/x/misc/x.bin", m.UNKNOWN),
        ]
        for name, ck, rel, full, want in cases:
            got, why = m.classify_file(name, ck, rel, full)
            self.assertEqual(got, want, "%s (%s) -> %s" % (rel, why, want))

    def test_k03_explain_directory_recommendations(self):
        m = self.m
        cache = os.path.join(self.root, "xworker/liteapp/local")
        touch(os.path.join(cache, "pkg/a.html"), b"<!DOCTYPE html><html></html>")
        touch(os.path.join(cache, "pkg/b.js"), b"function x(){}")
        rep = m.explain(cache)
        self.assertEqual(rep["recommend"], m.CACHE, rep)
        self.assertEqual(rep["tiers"][m.CACHE]["files"], 2)

        ro = os.path.join(self.root, "xworker/mpxworker/resources")
        touch(os.path.join(ro, "a.png"), b"\x89PNG\r\n\x1a\n" + b"0" * 32)
        self.assertEqual(m.explain(ro)["recommend"], m.READONLY)

        mixed = os.path.join(self.root, "applet/data")
        touch(os.path.join(mixed, "applet.db"), b"SQLite format 3\x00" + b"0" * 64)
        touch(os.path.join(mixed, "applet.db-wal"), b"\x01\x02\x03")
        self.assertEqual(m.explain(mixed)["recommend"], m.PERSIST)

        # 含任意不可再生证据 → 不允许进显存/内存盘
        ok, rep = m.is_regenerable_cache_dir(mixed)
        self.assertFalse(ok)
        ok2, _ = m.is_regenerable_cache_dir(cache)
        self.assertTrue(ok2)

    def test_k04_wechat_direct_dirs_enumeration_scope(self):
        m = self.m
        appdata = os.path.join(self.root, "app_data")
        base = os.path.join(appdata, "radium", "users", "u1")
        for rel in ("xworker/mpxworker/local", "xworker/liteapp/local",
                    "xworker/wgliteapp/local", "applet/codecache",
                    "xworker/mpxworker/resources", "applet/publicLib",
                    "applet/data", "mmkv"):
            os.makedirs(os.path.join(base, rel), exist_ok=True)
        os.makedirs(os.path.join(appdata, "radium", "users", "u2", "xworker/liteapp/local"))
        got = sorted((d["uid"], d["rel"]) for d in
                     m.wechat_vram_direct_dirs(os.path.join(self.root, "x"), {"appdata": appdata}))
        want = sorted([("u1", r) for r in m.WX_VRAM_DIRECT_PATTERNS] +
                      [("u2", "xworker/liteapp/local")])
        self.assertEqual(got, want)
        # 不存在 appdata 时安全返回空
        self.assertEqual(m.wechat_vram_direct_dirs("/nonexistent", {}), [])


    def test_k05_http_resource_image_only_acceptance(self):
        """K05：HttpResource 仅纯图片目录（服务号文章图片）直放显存；含本地化文本/DB 拒绝。"""
        m = self.m
        data = os.path.join(self.root, "xwechat_files")
        acct = os.path.join(data, "wxid_test1")
        img = os.path.join(acct, "cache/2026-12/HttpResource")
        text = os.path.join(acct, "cache/2026-11/HttpResource")
        os.makedirs(img, exist_ok=True)
        os.makedirs(text, exist_ok=True)
        for i in range(10):
            with open(os.path.join(img, "%032x" % (i + 1)), "wb") as f:
                f.write(b"\xff\xd8\xff\xe0" + b"IMG" * 20)
        for name, body in (("zh.txt", b"\xe4\xb8\xad\xe6\x96\x87"),
                           ("en.txt", b"localization text")):
            with open(os.path.join(text, name), "wb") as f:
                f.write(body)
        ok, why = m.is_http_image_resource_dir(img)
        self.assertTrue(ok, why)
        ok2, _ = m.is_http_image_resource_dir(text)
        self.assertFalse(ok2)
        got = m.wechat_http_image_dirs(data)
        self.assertEqual([(d["uid"], d["rel"]) for d in got],
                         [("wxid_test1", "cache/2026-12/HttpResource")])
        with open(os.path.join(img, "state.db"), "wb") as f:
            f.write(b"SQLite format 3\x00" + b"0" * 64)
        ok3, _ = m.is_http_image_resource_dir(img)
        self.assertFalse(ok3, "混入数据库必须拒绝整目录")


if __name__ == "__main__":
    unittest.main(verbosity=2)
