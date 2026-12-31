#!/usr/bin/env python3
"""聊天社交图片/视频迁显存的运行中安全门禁测试。"""
import importlib.util
import json
import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name, fn):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, fn))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class MediaSafetyTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="wb_vt_media_", dir="/tmp")
        self.home = os.path.join(self.root, "home")
        self.vram = os.path.join(self.root, "vram")
        self.ram = os.path.join(self.root, "ram")
        self.state = os.path.join(self.root, "state")
        for d in (self.home, self.vram, self.ram, self.state):
            os.makedirs(d, exist_ok=True)
        self.env_old = {k: os.environ.get(k) for k in (
            "WB_SOCIAL_HOME", "WB_SOCIAL_BACKING", "WB_RAM_HOME", "WB_VRAM_MNT",
            "WB_RAM_MNT", "WB_VRAM_TIER_SOCIAL", "WB_VRAM_TIER_ONLY_CUSTOM")}
        os.environ["WB_SOCIAL_HOME"] = self.home
        os.environ["WB_SOCIAL_BACKING"] = os.path.join(self.state, "内存盘社交数据")
        os.environ["WB_RAM_HOME"] = self.state
        os.environ["WB_VRAM_MNT"] = self.vram
        os.environ["WB_RAM_MNT"] = self.ram
        os.environ["WB_VRAM_TIER_SOCIAL"] = "1"
        os.environ.pop("WB_VRAM_TIER_ONLY_CUSTOM", None)
        with open(os.path.join(self.state, "vramfs_status.json"), "w", encoding="utf-8") as f:
            json.dump({"daemon": True, "enabled": True, "mounted": True,
                       "quota_mib": 512.0, "used_mib": 0.0,
                       "updated": time.time(), "heartbeat": time.time()}, f)
        cont = os.path.join(self.home, "Library/Containers")
        self.qq = os.path.join(cont, "com.tencent.qq/Data/Library/Application Support/QQ")
        self.wx = os.path.join(cont, "com.tencent.xinWeChat.inst/Data/Documents/xwechat_files")
        self.wx_pic = os.path.join(self.wx, "wxid_a/msg/attach")
        self.qq_pic = os.path.join(self.qq, "nt_qq_t/nt_data/Pic")
        for d in (self.wx_pic, self.qq_pic):
            os.makedirs(d, exist_ok=True)
            p = os.path.join(d, "blob.bin")
            with open(p, "wb") as f:
                f.write(b"X" * 32768)
            old = time.time() - 3600
            os.utime(p, (old, old))
            os.utime(d, (old, old))
        self.m = load("wb_social_media_test", ".ram_social.py")
        self.t = load("wb_tier_media_test", ".ram_vram_tier.py")
        self.m.identity_running_map = lambda roots=None: {"qq": True, "wechat-inst": True}

    def tearDown(self):
        for k, v in self.env_old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.root, ignore_errors=True)

    def _enforce(self, refs, now=None):
        with mock.patch.object(self.t, "_tier_social_mod_cached", return_value=self.m), \
             mock.patch.object(self.t, "_lsof_open_paths", return_value=refs), \
             mock.patch.object(self.t, "_unified_pause_vram_intake", return_value=False), \
             mock.patch.object(self.t, "vram_active", return_value=(True, "test")):
            return self.t.social_enforce(now=now or time.time(), dry_run=False, active=True)

    def test_m01_running_media_with_open_handle_stays_put(self):
        refs = {os.path.join(self.wx_pic, "blob.bin")}
        rep = self._enforce(refs)
        self.assertFalse(os.path.islink(self.wx_pic), "有打开句柄不得迁移媒体")
        self.assertTrue(any("媒体" in (s.get("reason") or "") for s in rep["skipped"]), rep["skipped"])

    def test_m02_running_media_recent_write_stays_put(self):
        now = time.time()
        os.utime(self.wx_pic, (now, now))
        rep = self._enforce(set(), now=now)
        self.assertFalse(os.path.islink(self.wx_pic), "刚写入的媒体不得迁移")
        self.assertTrue(any("recent_write" in (s.get("reason") or "") for s in rep["skipped"]),
                        rep["skipped"])

    def test_m03_idle_running_media_migrates_with_backing_and_delayed_cleanup(self):
        rep = self._enforce(set(), now=time.time())
        self.assertTrue(os.path.islink(self.wx_pic), rep)
        self.assertTrue(os.path.islink(self.qq_pic), rep)
        link = os.readlink(self.wx_pic)
        self.assertTrue(link.startswith(os.path.join(self.vram, "_social", "wechat-inst")))
        self.assertTrue(os.path.isfile(os.path.join(os.path.realpath(self.wx_pic), "blob.bin")))
        back = self.m.backing_of(self.m.roots()[0] if False else {
            "key": "wechat-inst", "bundle": "com.tencent.xinWeChat.inst",
            "data_root": self.wx}, "wxid_a/msg/attach")
        self.assertTrue(os.path.isfile(os.path.join(back, "blob.bin")))
        # 旧目录先保留在 cleanup 队列，宽限期内不删除
        cpath = self.t._media_cleanup_path()
        with open(cpath, encoding="utf-8") as f:
            cleanup = json.load(f)
        self.assertTrue(cleanup, cleanup)
        old_bak = [p for p in cleanup if p.endswith(".wb_tier_bak")]
        self.assertTrue(old_bak, cleanup)
        actions, errors = [], []
        self.t._remove_media_pending(set(), time.time() + 2, actions, errors)
        self.assertTrue(all(os.path.exists(p) for p in old_bak), "宽限期内不得清理旧目录")
        self.t._remove_media_pending(set(), time.time() + 10000, actions, errors)
        self.assertTrue(all(not os.path.exists(p) for p in old_bak), actions)
        self.assertFalse(errors)

    def test_m04_vram_reset_recovers_media_from_backing_but_not_cache(self):
        """显存卷重建清空后：聊天媒体从物理 backing 自动补齐（可看可下载），可重建 cache 不写回旧快照。"""
        sns = os.path.join(self.wx, "wxid_a/cache/2026-12/Sns")
        os.makedirs(sns, exist_ok=True)
        with open(os.path.join(sns, "blob.bin"), "wb") as f:
            f.write(b"X" * 32768)
        old = time.time() - 3600
        os.utime(os.path.join(sns, "blob.bin"), (old, old))
        os.utime(sns, (old, old))
        self._enforce(set(), now=time.time())
        vtarget = os.path.realpath(self.wx_pic)
        vcache = os.path.realpath(sns)
        self.assertTrue(os.path.isfile(os.path.join(vtarget, "blob.bin")))
        self.assertTrue(os.path.isfile(os.path.join(vcache, "blob.bin")))
        for d in (vtarget, vcache):
            for fn in os.listdir(d):
                p = os.path.join(d, fn)
                if os.path.isfile(p):
                    os.unlink(p)
                else:
                    shutil.rmtree(p)
        rep = self._enforce(set(), now=time.time() + 10)
        self.assertTrue(os.path.islink(self.wx_pic))
        self.assertTrue(os.path.isfile(os.path.join(vtarget, "blob.bin")),
                        "显存易失后聊天媒体必须从 backing 自动恢复")
        with open(os.path.join(vtarget, "blob.bin"), "rb") as f:
            self.assertEqual(len(f.read()), 32768)
        self.assertTrue(any(a[1] == "vram_recover" for a in rep["actions"]), rep["actions"])
        self.assertFalse(os.path.exists(os.path.join(vcache, "blob.bin")),
                         "可重建 cache 清空后不得把旧快照写回显存，应由应用重建")
        self.assertTrue(os.path.islink(sns))


if __name__ == "__main__":
    unittest.main(verbosity=2)
