#!/usr/bin/env python3
"""微信/QQ 容器内独立内存盘契约与行为测试（隔离到临时 HOME）。"""
import importlib.util
import io
import json
import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SOCIAL_PY = os.path.join(ROOT, "Engine", ".ram_social.py")
# 测试环境高负载不可控：契约用例默认放开 load/冷却门控，门控本身由专项用例 patch 验证
os.environ.setdefault("WB_SOCIAL_RESIZE_MAX_LOAD", "999999")
os.environ.setdefault("WB_SOCIAL_RESIZE_GLOBAL_COOLDOWN", "0")
os.environ.setdefault("WB_SOCIAL_RESIZE_SETTLE", "0")
# 旧契约用例验证 rebalance 数学口径，稳定性防抖门控由 .test_ram_stability.py 专项覆盖
os.environ.setdefault("WB_SOCIAL_SHRINK_MIN_IDLE_SEC", "0")
os.environ.setdefault("WB_SOCIAL_RESIZE_MIN_DELTA_MIB", "0")
os.environ.setdefault("WB_SOCIAL_RESIZE_MIN_RATIO", "1.0")


def load_mod(name="wb_ram_social_test"):
    spec = importlib.util.spec_from_file_location(name, SOCIAL_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class TestSocialContracts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = load_mod()

    def test_c01_dynamic_roots_zero_one_five_and_qq_opt_in(self):
        """C01：跨机通用发现——0/1/5 个任意后缀微信与 QQ 全部按真实安装动态生成，无硬编码别名。"""
        m = self.m
        old_home, old_dis = m.HOME, os.environ.get("WB_SOCIAL_DISABLE_WECHAT")
        tmp = tempfile.mkdtemp(prefix="wb-social-roots-")
        try:
            m.HOME = tmp
            containers = os.path.join(tmp, "Library/Containers")
            os.makedirs(containers)
            # 0 个安装：不得生成任何空卷
            self.assertEqual(m.roots(), [])
            # 5 个任意后缀微信 + QQ：全部动态发现
            for i in range(5):
                os.makedirs(os.path.join(containers, "com.tencent.xinWeChat.inst%d/Data" % i))
            qq = os.path.join(containers, "com.tencent.qq/Data/Library/Application Support/QQ")
            os.makedirs(qq)
            r = m.roots()
            self.assertEqual({x["key"] for x in r},
                             {"wechat-inst%d" % i for i in range(5)} | {"qq"})
            for x in r:
                self.assertTrue(x["mount"].endswith("/.wx_ramdisk"))
                self.assertGreater(x["mib"], 0)
            self.assertEqual(len({x["mount"] for x in r}), 6)
            # 禁用微信开关：仅保留 QQ
            os.environ["WB_SOCIAL_DISABLE_WECHAT"] = "1"
            self.assertEqual({x["key"] for x in m.roots()}, {"qq"})
            os.environ.pop("WB_SOCIAL_DISABLE_WECHAT", None)
            # 1 个微信、未安装 QQ：仅 1 个 root
            for i in range(1, 5):
                shutil.rmtree(os.path.join(containers, "com.tencent.xinWeChat.inst%d" % i))
            shutil.rmtree(os.path.join(containers, "com.tencent.qq"))
            self.assertEqual({x["key"] for x in m.roots()}, {"wechat-inst0"})
        finally:
            m.HOME = old_home
            if old_dis is None:
                os.environ.pop("WB_SOCIAL_DISABLE_WECHAT", None)
            else:
                os.environ["WB_SOCIAL_DISABLE_WECHAT"] = old_dis
            shutil.rmtree(tmp, ignore_errors=True)

    def test_c02_relative_symlink_depth(self):
        m = self.m
        # rel 已含一级账号目录；回退层数 = rel.count("/")，多一层会越过 data_root
        self.assertEqual(m.rel_symlink("wxid_a/msg/video"), "../../.wx_ramdisk/wxid_a/msg/video")
        self.assertEqual(m.rel_symlink("wxid_a/msg/attach"), "../../.wx_ramdisk/wxid_a/msg/attach")
        self.assertEqual(m.rel_symlink("nt_qq_test/nt_data/Pic"),
                         "../../.wx_ramdisk/nt_qq_test/nt_data/Pic")
        self.assertEqual(m.rel_symlink("nt_qq_test/nt_data/Pic/2026-12"),
                         "../../../.wx_ramdisk/nt_qq_test/nt_data/Pic/2026-12")

    def test_c03_blacklist_never_matches(self):
        m = self.m
        paths = ["/u/db_storage/message", "/u/config/xlab", "/u/favorite/data",
                 "/u/msg/file", "/u/msg/text", "/u/account/login", "/u/sqlite/db",
                 "/u/Backup/wxid_a", "/u/CloudKit/cache"]
        self.assertEqual(m._apps.wx_filter_paths("/u", paths, 1), [])

    def test_c04_wechat_media_only_attach_and_video(self):
        m = self.m
        self.assertEqual(m.WX_MEDIA_PREFIXES, ("msg/attach", "msg/video"))
        for forbidden in ("cache", "caches", "xweb", "httpresource", "weappicon", "opensdk"):
            self.assertIn(forbidden, m.WX_FORBIDDEN_WECHAT_NAMES)
        raw = m._apps.wx_filter_paths("/u", ["/u/msg/attach", "/u/msg/video", "/u/msg/file",
                                             "/u/cache", "/u/business/xweb", "/u/temp",
                                             "/u/resource", "/u/config/db", "/u/2026-12/video"], 1)
        self.assertNotIn("msg/file", raw)
        self.assertNotIn("2026-12/video", raw)
        self.assertNotIn("config/db", raw)
        kept = [r for r in raw if r.split("/")[-1].lower() in m.WX_MEDIA_ONLY_NAMES
                and any(r.startswith(p) for p in m.WX_MEDIA_PREFIXES)]
        self.assertEqual(kept, ["msg/attach", "msg/video"])

    def test_c05_wiring_and_mount_chmod(self):
        self.assertIn("__REPO__/Engine/.ram_social.py", read("LaunchAgents/local.wb.social-ram.plist"))
        self.assertIn("<key>RunAtLoad</key>", read("LaunchAgents/local.wb.social-ram.plist"))
        guard = read("Scripts/ram_shutdown_guard.swift")
        self.assertIn(".ram_social.py", guard)
        self.assertIn('flushOne(reason, socialScript, "social")', guard)
        entry = read("Scripts/内存盘.command")
        for token in ("social plan", "social migrate", "social rollback", "social flush",
                      "social clean", "social daily-clean", "local.wb.social-ram",
                      'social)               shift; cmd_social "$@" ;;'):
            self.assertIn(token, entry)
        s = read("Engine/.ram_social.py")
        self.assertIn('"/bin/chmod", "777", mp', s)
        self.assertIn(".wb_write_test", s)
        self.assertIn("HttpResource", s)
        self.assertNotIn('if r["kind"] == "wechat" or not mounted(r["mount"]):', s)
        self.assertIn("(signal.SIGTERM, signal.SIGINT, signal.SIGHUP)", s)
        self.assertNotIn("for s in (SIGTERM,", s)
        self.assertIn("nobrowse,noowners", s, "容器内卷必须 nobrowse（不在桌面显示）且 noowners（回收站可清理）")
        self.assertIn("def recover_empty_targets(r):", s)
        self.assertIn("RECOVER_EMPTY_RAM", s)
        self.assertIn("def apply_learned_quotas():", s)
        self.assertIn("def learned_quota(r):", s)
        self.assertIn("def volume_used_bytes(r):", s)
        self.assertIn("def _unlink_backing_copy(", s)
        # 内存盘内部清理/删除一律直接 unlink，禁止经 Finder 回收站二次搬运占空间
        self.assertNotIn("send2trash", s)
        self.assertNotIn("trashItemAtURL", s)


    def test_c36_social_growth_gate_blocks_create_and_live_grow_but_not_shrink(self):
        """C36：社交卷创建与在线扩容必须过内存门控；缩容/回滚不受门控阻塞。"""
        m = load_mod("wb_ram_social_gate_test")
        tmp = tempfile.mkdtemp(prefix="wb-social-gate-")
        env_keys = ("WB_RAM_MEM_PHYS_MIB", "WB_RAM_MEM_AVAIL_MIB", "WB_RAM_MEM_SWAP_USED_MIB",
                    "WB_RAM_MEM_SWAPOUT_PPS", "WB_RAM_MEM_SWAPIN_PPS")
        bak = {k: os.environ.get(k) for k in env_keys}
        try:
            os.environ.update({"WB_RAM_MEM_PHYS_MIB": "16384", "WB_RAM_MEM_AVAIL_MIB": "200",
                               "WB_RAM_MEM_SWAP_USED_MIB": "0", "WB_RAM_MEM_SWAPOUT_PPS": "0",
                               "WB_RAM_MEM_SWAPIN_PPS": "0"})
            r = {"key": "gate", "app": "WeChat", "kind": "wechat", "mib": 192,
                 "mount": os.path.join(tmp, "mp"), "data_root": tmp,
                 "annex": {"appdata": os.path.join(tmp, "appdata")}}
            m.mounted = lambda p: False
            with mock.patch.object(m, "_run", side_effect=AssertionError("must not attach under pressure")):
                ok, why = m.mount_root(r)
            self.assertFalse(ok)
            self.assertIn("memory pressure blocked create", why)
            # 在线扩容（grow）同样在 attach 之前被门控拦截
            m.mounted = lambda p: True
            m.mounted_stats = lambda p: (64, 10)
            m.live_open_refs = lambda p: (0, set())
            m.dangling_links = lambda rr: []
            m._media_backing_complete = lambda rr: (True, 0)
            m._LIVE_RESIZE_AT.clear()
            with mock.patch.object(m, "_run", side_effect=AssertionError("must not attach on grow")):
                ok2, why2 = m.live_resize_root(r, 128)
            self.assertFalse(ok2)
            self.assertIn("memory pressure blocked grow", why2)
            self.assertNotIn(r["key"], m._LIVE_RESIZE_AT)
            # 缩容不得被内存门控拦住：有活跃引用时应报 live refs 而非 memory pressure
            m.live_open_refs = lambda p: (2, {"123"})
            ok3, why3 = m.live_resize_root(r, 32)
            self.assertFalse(ok3)
            self.assertIn("live refs=2", why3)
            self.assertNotIn("memory pressure", why3)
            # 换卷统一走 RAM→RAM 在线替换（不再卸载回退软链）；增长门控仍在 attach 前拦截
            src = read("Engine/.ram_social.py")
            self.assertIn("def live_resize_root(r, want_mib):", src)
            self.assertIn("memory pressure blocked grow", src)
            self.assertIn("def _growth_gate(delta_mib):", src)
        finally:
            for k, v in bak.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            shutil.rmtree(tmp, ignore_errors=True)


    def test_c39_manual_sub_pref_wins_over_stale_disabled_mirror(self):
        """C39：手动子目录开关优先于旧禁用表并归一跨月键，避免 UI 开启但守护跳过不加载。"""
        spec = importlib.util.spec_from_file_location(
            "wb_ram_settings_c39", os.path.join(ROOT, "Engine", ".ram_settings.py"))
        S = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(S)
        sid = "social:wechat-yo:wxid_a"
        cfg = {
            "smart_update_manual": {
                sid + "|wxid_a/cache/2026-11/Sns": True,
                sid + "|wxid_a/msg/video": True,
                sid + "|wxid_a/msg/attach": False,
            },
            "subfolder_disabled": {
                sid: ["wxid_a/cache/2026-12/Sns", "wxid_a/msg/video", "wxid_a/cache/*/Message"],
            },
        }
        self.assertTrue(S._apply_manual_sub_precedence(cfg))
        left = cfg["subfolder_disabled"][sid]
        self.assertNotIn("wxid_a/cache/2026-12/Sns", left, "跨月手动开启应清除所有同月禁用键")
        self.assertNotIn("wxid_a/msg/video", left, "手动开启必须压过禁用表旧键")
        self.assertIn("wxid_a/cache/*/Message", left, "无手动覆盖的禁用项保持")
        self.assertIn("wxid_a/msg/attach", left, "手动关闭必须写回禁用表")
        # 再跑一次幂等，不继续膨胀
        snap = json.dumps(cfg, sort_keys=True, ensure_ascii=False)
        S._apply_manual_sub_precedence(cfg)
        self.assertEqual(json.dumps(cfg, sort_keys=True, ensure_ascii=False), snap)
        # 禁用镜像文本同步反映手动优先结果
        _, social_text = S._sub_mirror_texts(cfg)
        self.assertNotIn("wechat-yo:wxid_a/msg/video", social_text)
        self.assertIn("wechat-yo:wxid_a/msg/attach", social_text)


class TestSocialBehavior(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = self.tmp.name
        m = load_mod()
        self.m = m
        m.HOME = base
        m.BACK_ROOT = os.path.join(base, "backing")
        m.STATE = os.path.join(base, "state.json")
        m.LOG = os.path.join(base, "social.log")
        m.SUSPENDED_PATH = os.path.join(base, "social_suspended.json")
        m.SUB_STATE = os.path.join(base, "social_subfolders.disabled")
        m.ACCOUNT_STATE = os.path.join(base, "social_accounts.disabled")
        m.ARCHIVE_PARENT = os.path.join(base, "archive")
        m._SOCIAL_SUSPENDED.clear()
        m._SOCIAL_IDLE_ROUNDS.clear()
        m._SOCIAL_SIGNATURES.clear()
        m.MIN_BYTES = 1
        m.MAX_INTERVAL = 0
        m.mounted = lambda mp: os.path.isdir(mp)
        m.mount_root = lambda r, size_mib=None: (True, "mock")
        m.unmount_root = lambda r: True
        m.app_running = lambda app: False
        self.root = {
            "key": "wechat-test", "app": "WeChat", "kind": "wechat", "mib": 64,
            "data_root": os.path.join(base, "xwechat_files"),
            "mount": os.path.join(base, "xwechat_files", ".wx_ramdisk"),
        }
        os.makedirs(self.root["mount"])
        self.user = "wxid_test_1234"
        self.vdir = os.path.join(self.root["data_root"], self.user, "msg/video")
        os.makedirs(self.vdir)
        with open(os.path.join(self.vdir, "a.mp4"), "wb") as f:
            f.write(b"video-data")
        self.adir = os.path.join(self.root["data_root"], self.user, "msg/attach")
        os.makedirs(self.adir)
        with open(os.path.join(self.adir, "a.jpg"), "wb") as f:
            f.write(b"image-data")
        self.cdir = os.path.join(self.root["data_root"], self.user, "cache")
        os.makedirs(self.cdir)
        with open(os.path.join(self.cdir, "HttpResource.dat"), "wb") as f:
            f.write(b"localization-resource")
        self.tdir = os.path.join(self.root["data_root"], self.user, "temp")
        os.makedirs(self.tdir)
        with open(os.path.join(self.tdir, "old.tmp"), "wb") as f:
            f.write(b"x" * 1024)
        past = time.time() - 200 * 3600
        os.utime(os.path.join(self.tdir, "old.tmp"), (past, past))
        m.roots = lambda: [self.root]

    def tearDown(self):
        self.tmp.cleanup()

    def test_b01_migrate_media_only_writeback_rollback(self):
        m, r = self.m, self.root
        self.assertEqual(m.migrate(), 0)
        rel = self.user + "/msg/video"
        src = os.path.join(r["data_root"], rel)
        self.assertTrue(m.is_linked(src, rel))
        self.assertEqual(os.readlink(src), m.rel_symlink(rel))
        # 关键回归：symlink 必须真实解析到内存盘目标，不得断链
        self.assertTrue(os.path.isdir(src), "微信 symlink 断链")
        self.assertEqual(os.path.realpath(src), os.path.realpath(m.ram_of(r, rel)))
        self.assertTrue(m.is_linked(os.path.join(r["data_root"], self.user, "msg/attach"),
                                    self.user + "/msg/attach"))
        self.assertTrue(os.path.isdir(os.path.join(r["data_root"], self.user, "msg/attach")))
        # cache(HttpResource)、temp 保持磁盘真实目录
        self.assertFalse(os.path.islink(self.cdir))
        self.assertFalse(os.path.islink(self.tdir))
        self.assertTrue(os.path.isfile(os.path.join(self.cdir, "HttpResource.dat")))
        # 历史图片视频已复制到内存盘 + backing，新增附件按 30s 回写
        self.assertTrue(os.path.isfile(os.path.join(m.ram_of(r, rel), "a.mp4")))
        with open(os.path.join(m.ram_of(r, rel), "new.mp4"), "wb") as f:
            f.write(b"new-video")
        self.assertGreater(m.flush_root(r, force=True), 0)
        self.assertTrue(os.path.isfile(os.path.join(m.backing_of(r, rel), "new.mp4")))
        bk_path = os.path.join(os.path.dirname(m.STATE), "ram_backing_io.json")
        import json as _json
        bk = _json.load(open(bk_path, encoding="utf-8"))
        day = time.strftime("%F")
        self.assertGreaterEqual(bk["days"][day]["to_disk"], 8,
                                "回写字节必须计入内存盘往真实磁盘流量")
        self.assertEqual(m.rollback(), 0)
        self.assertFalse(os.path.islink(src))
        self.assertTrue(os.path.isfile(os.path.join(src, "a.mp4")))

    def test_b02_running_app_refuses_migration(self):
        m = self.m
        m.app_running = lambda app: True
        self.assertEqual(m.migrate(), 0)
        self.assertFalse(os.path.islink(os.path.join(self.root["data_root"], self.user, "msg/video")))

    def test_b03_capacity_guard(self):
        m = self.m
        self.root["mib"] = 1
        with open(os.path.join(self.vdir, "big.mp4"), "wb") as f:
            f.write(b"x" * (900 * 1024))
        self.assertEqual(m.migrate(), 1)
        self.assertFalse(os.path.islink(os.path.join(self.root["data_root"], self.user, "msg/video")))

    def test_b04_clean_never_deletes_media(self):
        m, r = self.m, self.root
        self.assertEqual(m.migrate(), 0)
        p = os.path.join(m.ram_of(r, self.user + "/msg/video"), "a.mp4")
        past = time.time() - 200 * 3600
        os.utime(p, (past, past))
        d, mb = m.clean_root(r)
        self.assertEqual(d, 0)
        self.assertTrue(os.path.isfile(p))
        self.assertTrue(os.path.isfile(os.path.join(self.cdir, "HttpResource.dat")))
        # QQ 的 cache 类（log）按高水位清理
        r["kind"] = "qq"
        r["app"] = "QQ"
        r["mib"] = 2
        logdir = os.path.join(r["data_root"], "nt_qq_test", "nt_data", "log")
        os.makedirs(logdir)
        for i in range(2):
            fp = os.path.join(logdir, "l%d.log" % i)
            with open(fp, "wb") as f:
                f.write(b"y" * (300 * 1024))
        self.assertEqual(m.migrate(), 0)
        ram_log = m.ram_of(r, "nt_qq_test/nt_data/log")
        # 迁移时旧 log 已丢弃（cache/log 空盘起步），此处写 5 个新日志触发 >60% 高水位
        for i in range(2, 7):
            fp = os.path.join(ram_log, "l%d.log" % i)
            with open(fp, "wb") as f:
                f.write(b"y" * (300 * 1024))
            now = time.time() - (6 - i) * 10
            os.utime(fp, (now, now))
        d2, _ = m.clean_root(r)
        self.assertGreater(d2, 0)
        self.assertLess(m.dir_size(r["mount"]), r["mib"] * 1048576 * 0.75)

    def test_c06_manual_flush_only_on_force_or_writeback_mode(self):
        """默认 manual：日常不回写 SSD，仅 force（关机/手动 flush/回滚/退避）才写磁盘。"""
        m = self.m
        src = read("Engine/.ram_social.py")
        self.assertIn('os.environ.get("WB_SOCIAL_FLUSH_MODE", "manual")', src)
        self.assertIn("def daily_due(today=None):", src)
        self.assertIn("def run_daily_clean(dry_run=False, now=None):", src)
        self.assertIn("def clean_disk_caches(dry_run=False, now=None):", src)
        self.assertIn('print("FLUSHED", flush_all(force=True))', src,
                      "手动/关机 --flush 必须强制回写")
        self.assertIn("if mounted(r[\"mount\"]) and FLUSH_MODE == \"writeback\":", src,
                      "daemon 日常仅 writeback 模式才调用 flush_root")
        self.assertIn("run_daily_clean()\n                mark_daily(today)", src)

    def test_c06b_clean_disk_caches_scope_ttl_and_symlink(self):
        m, r = self.m, self.root
        now = time.time()
        old = now - 8 * 86400
        rel_cache = os.path.join(self.user, "cache", "2026-12")

        def mk(rel, old_file=True, data=b"x" * 32):
            p = os.path.join(r["data_root"], rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(data)
            if old_file:
                os.utime(p, (old, old))
            return p

        wx_old = [mk(rel_cache + "/Sns/old.jpg"), mk(rel_cache + "/Message/old.mp4"),
                  mk(rel_cache + "/Emoticon/old.gif"), mk(rel_cache + "/WeAppIcon/old.png")]
        wx_new = mk(rel_cache + "/Sns/new.jpg", old_file=False)
        wx_http = mk(rel_cache + "/HttpResource/loc.txt")
        wx_non_month = mk(self.user + "/cache/foo/Sns/old.jpg")
        wx_biz = mk(self.user + "/business/sns/keep.dat")
        # 例外目录名（大小写不敏感）与 symlink 文件不得跟随删除
        target = os.path.join(self.tmp.name, "outside.dat")
        with open(target, "wb") as f:
            f.write(b"target")
        os.utime(target, (old, old))
        linkp = os.path.join(r["data_root"], rel_cache, "Sns", "link.jpg")
        os.symlink(target, linkp)
        os.utime(linkp, (old, old), follow_symlinks=False)

        qq = {"key": "qq-test", "app": "QQ", "kind": "qq", "mib": 64,
              "data_root": os.path.join(self.tmp.name, "QQ"),
              "mount": os.path.join(self.tmp.name, "QQ", ".wx_ramdisk")}
        os.makedirs(qq["mount"], exist_ok=True)
        q = qq["data_root"]

        def mkq(rel, old_file=True):
            p = os.path.join(q, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(b"q" * 32)
            if old_file:
                os.utime(p, (old, old))
            return p

        qq_old = [mkq("nt_qq_x/nt_data/log-cache/old.log"),
                  mkq("Partitions/qq-browser-1/Cache/old.bin"),
                  mkq("Partitions/qq-browser-1/Code Cache/old.js"),
                  mkq("Partitions/qq-browser-1/IndexedDB/old.db"),
                  mkq("Partitions/qqnt_1/Cache/old.bin")]
        qq_new = mkq("Partitions/qq-browser-1/Cache/new.bin", old_file=False)
        m.roots = lambda: [r, qq]

        # dry-run 只统计不删除
        d0 = m.clean_disk_caches(dry_run=True, now=now)
        self.assertEqual(d0["deleted_files"], 6)
        for p in wx_old + qq_old[:2]:
            self.assertTrue(os.path.isfile(p), "dry-run 不得删除: " + p)

        d = m.clean_disk_caches(now=now)
        self.assertEqual(d["deleted_files"], 6)
        for p in wx_old:
            self.assertFalse(os.path.exists(p), "过期微信 Sns/Message/Emoticon/WeAppIcon 应删: " + p)
        for p in qq_old[:2]:
            self.assertFalse(os.path.exists(p), "过期 QQ log-cache / qq-browser Cache 应删: " + p)
        for p in (wx_new, wx_http, wx_non_month, wx_biz, qq_new) + tuple(qq_old[2:]):
            self.assertTrue(os.path.isfile(p), "不在清理范围/未过期不得删除: " + p)
        self.assertTrue(os.path.isfile(target), "symlink 目标不得被删")
        self.assertTrue(os.path.islink(linkp))

    def test_c06c_daily_clean_includes_media_and_backing_sync(self):
        m, r = self.m, self.root
        self.assertEqual(m.migrate(), 0)
        rel = self.user + "/msg/video"
        ram_p = os.path.join(m.ram_of(r, rel), "a.mp4")
        back_p = os.path.join(m.backing_of(r, rel), "a.mp4")
        old = time.time() - 200 * 86400
        os.utime(ram_p, (old, old))
        res = m.run_daily_clean()
        self.assertGreaterEqual(res["media"].get(r["key"], {}).get("deleted_files", 0), 1)
        self.assertFalse(os.path.exists(ram_p), "过期媒体应从内存盘删除")
        self.assertFalse(os.path.exists(back_p), "同步删除 backing 副本防止回灌复活")
        self.assertIn("disk_cache", res)
        self.assertIn("cache", res)

    def test_c06d_daily_mark_prevents_repeat_same_day(self):
        m = self.m
        rt = os.path.join(self.tmp.name, "runtime")
        old_env = os.environ.get("WB_RAM_RUNTIME_DIR")
        os.environ["WB_RAM_RUNTIME_DIR"] = rt
        try:
            self.assertTrue(m.daily_due("2026-12-23"))
            m.mark_daily("2026-12-23")
            self.assertFalse(m.daily_due("2026-12-23"))
            self.assertTrue(m.daily_due("2026-12-24"), "跨日必须再次触发")
            with open(os.path.join(rt, m.DAILY_MARK_NAME), encoding="utf-8") as f:
                self.assertEqual(f.read().strip(), "2026-12-23")
        finally:
            if old_env is None:
                os.environ.pop("WB_RAM_RUNTIME_DIR", None)
            else:
                os.environ["WB_RAM_RUNTIME_DIR"] = old_env

    def test_c06_manual_flush_runtime_behavior(self):
        m, r = self.m, self.root
        self.assertEqual(m.migrate(), 0)
        rel = self.user + "/msg/video"
        ram_new = os.path.join(m.ram_of(r, rel), "manual_only.mp4")
        back_new = os.path.join(m.backing_of(r, rel), "manual_only.mp4")
        with open(ram_new, "wb") as f:
            f.write(b"only-in-ram")
        old_mode = m.FLUSH_MODE
        try:
            m.FLUSH_MODE = "manual"
            self.assertEqual(m.flush_root(r), 0, "manual 模式非 force 不得回写")
            self.assertEqual(m.flush_root(r, force=False), 0)
            self.assertFalse(os.path.exists(back_new), "未 force 时不得落盘")
            self.assertGreaterEqual(m.flush_root(r, force=True), 1, "force 必须回写")
            self.assertTrue(os.path.isfile(back_new))
            # writeback 模式回退旧行为
            m.FLUSH_MODE = "writeback"
            ram_b = os.path.join(m.ram_of(r, rel), "wb_mode.mp4")
            back_b = os.path.join(m.backing_of(r, rel), "wb_mode.mp4")
            with open(ram_b, "wb") as f:
                f.write(b"x" * 2048)
            self.assertGreaterEqual(m.flush_root(r), 1)
            self.assertTrue(os.path.isfile(back_b))
        finally:
            m.FLUSH_MODE = old_mode

    def test_b06_restore_root_recovers_media_from_backing(self):
        m, r = self.m, self.root
        self.assertEqual(m.migrate(), 0)
        rel = self.user + "/msg/video"
        back = m.backing_of(r, rel)
        with open(os.path.join(back, "history.mp4"), "wb") as f:
            f.write(b"history")
        shutil.rmtree(m.ram_of(r, rel))
        m.mounted = lambda mp: False
        seen = {}

        def fake_mount(root, size_mib=None):
            seen["size"] = size_mib
            return True, "mock remount"

        m.mount_root = fake_mount
        self.assertTrue(m.restore_root(r))
        self.assertIsNotNone(seen.get("size"), "恢复挂载必须按实际占用右调容量")
        self.assertLessEqual(seen["size"], r["mib"])
        self.assertGreaterEqual(seen["size"], m.SIZE_MIN_MIB)
        self.assertTrue(os.path.isfile(os.path.join(m.ram_of(r, rel), "history.mp4")))

    def test_b07_right_size_mib_matrix(self):
        m = self.m
        cases = [
            (0, 192, 1), (5, 192, 6), (12, 192, 13), (20, 192, 22),
            (58, 192, 60), (100, 192, 108), (160, 192, 168), (672, 896, 712),
            (30, 64, 32), (500, 256, 256),
        ]
        for used, ceiling, want in cases:
            with self.subTest(used=used, ceiling=ceiling):
                self.assertEqual(m.right_size_mib(used, ceiling), want)
        # 目标容量必须能容纳当前占用 + 至少 1MiB 护栏（未触顶时）
        for used in (0, 10, 50, 100):
            t = m.right_size_mib(used, 1024)
            self.assertGreaterEqual(t, used + 1 if t < 1024 else t)

    def test_b08_rebalance_dry_run_reports_reclaim_without_touching(self):
        m, r = self.m, self.root
        self.assertEqual(m.migrate(), 0)
        r["mib"] = 192
        m.mounted_stats = lambda mp: (192, 10)
        m.app_running = lambda app: False
        calls = {"umount": 0, "flush": 0}
        m.unmount_root = lambda root: calls.__setitem__("umount", calls["umount"] + 1) or True
        m.flush_root = lambda root, force=False: calls.__setitem__("flush", calls["flush"] + 1) or 0
        res = m.rebalance(apply=False)
        item = [x for x in res if x["key"] == r["key"]][0]
        self.assertEqual(item["current_mib"], 192)
        self.assertEqual(item["target_mib"], 11)
        self.assertEqual(item["reclaim_mib"], 181)
        self.assertFalse(item["applied"])
        self.assertEqual(calls, {"umount": 0, "flush": 0}, "试算不得卸载或回写")
        # 应用态：身份运行中必须跳过
        m.app_running = lambda app: True
        m.identity_running = lambda r: True
        res2 = m.rebalance(apply=True)
        self.assertFalse([x for x in res2 if x["key"] == r["key"]][0]["applied"])
        self.assertEqual(calls["umount"], 0)

    def test_b05_qq_targets_persist_after_link(self):
        m, r = self.m, self.root
        r["kind"] = "qq"
        r["app"] = "QQ"
        nd = os.path.join(r["data_root"], "nt_qq_test", "nt_data")
        os.makedirs(os.path.join(nd, "Pic"))
        os.makedirs(os.path.join(nd, "Video"))
        with open(os.path.join(nd, "Pic", "a.jpg"), "wb") as f:
            f.write(b"img")
        rels = [p for p, _ in m.plan_targets(r)]
        self.assertIn("nt_qq_test/nt_data/Pic", rels)
        self.assertIn("nt_qq_test/nt_data/Video", rels)
        self.assertEqual(m.migrate(), 0)
        after = [p for p, _ in m.plan_targets(r)]
        self.assertIn("nt_qq_test/nt_data/Pic", after)
        self.assertIn("nt_qq_test/nt_data/Video", after)
        for rel in ("nt_qq_test/nt_data/Pic", "nt_qq_test/nt_data/Video"):
            src = os.path.join(r["data_root"], rel)
            self.assertTrue(os.path.isdir(src), "QQ symlink 断链: " + rel)
            self.assertEqual(os.path.realpath(src), os.path.realpath(m.ram_of(r, rel)))
        with open(os.path.join(m.ram_of(r, "nt_qq_test/nt_data/Pic"), "b.jpg"), "wb") as f:
            f.write(b"img2")
        self.assertGreaterEqual(m.flush_root(r, force=True), 1)


    def test_b06_learned_quota_drives_rebalance(self):
        m, r = self.m, self.root
        r["mib"] = 192
        m.mounted = lambda mp: True
        m.mounted_stats = lambda mp: (192, 58)
        st = os.path.join(self.tmp.name, "learn_quota.state")
        with open(st, "w", encoding="utf-8") as f:
            import json
            json.dump({"quota": {"spaces": {
                "wechat-test": {"action": "shrink", "target_mib": 64}}}}, f)
        old_env = os.environ.get("WB_RAM_LEARN_STATE")
        os.environ["WB_RAM_LEARN_STATE"] = st
        try:
            res = m.rebalance(apply=False)
            item = [x for x in res if x["key"] == "wechat-test"][0]
            self.assertEqual(item["quota_action"], "shrink")
            self.assertEqual(item["target_mib"], 64, "学习配额优先于即时右调 96")
            self.assertEqual(item["reclaim_mib"], 128)
            # 无学习配额时回退即时右调
            with open(st, "w", encoding="utf-8") as f:
                json.dump({}, f)
            res2 = m.rebalance(apply=False)
            item2 = [x for x in res2 if x["key"] == "wechat-test"][0]
            self.assertEqual(item2["target_mib"], m.right_size_mib(58, 192))
        finally:
            if old_env is None:
                os.environ.pop("WB_RAM_LEARN_STATE", None)
            else:
                os.environ["WB_RAM_LEARN_STATE"] = old_env

    def test_b08_snapshot_seconds_ignore_nanosecond_jitter(self):
        m = self.m
        d1 = os.path.join(self.tmp.name, "snap1")
        d2 = os.path.join(self.tmp.name, "snap2")
        os.makedirs(d1)
        os.makedirs(d2)
        base = 1797685489
        for d, ns in ((d1, base * 1000000000 + 628157307),
                      (d2, base * 1000000000)):
            p = os.path.join(d, "f.bin")
            with open(p, "wb") as f:
                f.write(b"x" * 512)
            os.utime(p, ns=(ns, ns))
        a, b = m.snapshot(d1), m.snapshot(d2)
        self.assertEqual(a["f.bin"], b["f.bin"], "快照 mtime 必须为秒级整数")
        self.assertEqual(m.changed_bytes(a, b), 0,
                         "仅纳秒差异不得误判为变更（否则每次回写重复计数/全量 rsync）")
        with open(os.path.join(d2, "f.bin"), "wb") as f:
            f.write(b"y" * 600)
        m2 = m.snapshot(d2)
        self.assertEqual(m.changed_bytes(a, m2), 600)

    def test_b07_power_loss_empty_ram_restores_backing(self):
        m, r = self.m, self.root
        self.assertEqual(m.migrate(), 0)
        ram_video = m.ram_of(r, self.user + "/msg/video")
        back_video = m.backing_of(r, self.user + "/msg/video")
        self.assertTrue(os.path.isfile(os.path.join(ram_video, "a.mp4")))
        # 模拟突然断电重启：RAM 卷内容全空，磁盘 backing 完整
        for name in os.listdir(ram_video):
            os.unlink(os.path.join(ram_video, name))
        self.assertEqual(m.recover_empty_targets(r), 1)
        self.assertTrue(os.path.isfile(os.path.join(ram_video, "a.mp4")), "应从 backing 恢复")
        # 再次清空后直接 flush：不得用空目录 --delete 抹掉 backing
        for name in os.listdir(ram_video):
            os.unlink(os.path.join(ram_video, name))
        m.flush_root(r, force=True)
        self.assertTrue(os.path.isfile(os.path.join(back_video, "a.mp4")), "backing 不得被清空")
        self.assertTrue(os.path.isfile(os.path.join(ram_video, "a.mp4")), "flush 前先恢复 RAM")

    def test_b08_unmount_root_detaches_ram_device(self):
        # 使用独立模块实例：setUp 将 self.m.unmount_root 替换为 mock
        m = load_mod()
        r = self.root
        calls = []

        def fake_run(args, **kw):
            calls.append(list(args))
            if args[:3] == ["/usr/bin/hdiutil", "info"]:
                return 0, ("image-path      : ram://393216\n"
                           "/dev/disk16\t\t%s\n" % r["mount"]), ""
            return 0, "", ""

        m._run = fake_run
        m.mounted = lambda mp: True
        self.assertEqual(m._ram_device_for(r["mount"]), "/dev/disk16")
        self.assertTrue(m.unmount_root(r))
        self.assertIn(["/sbin/umount", r["mount"]], calls)
        self.assertIn(["/usr/bin/hdiutil", "detach", "/dev/disk16", "-force"], calls,
                      "umount 后必须 detach，避免残留 ram 设备占用内存")
        # 未挂载时不动作
        calls.clear()
        m.mounted = lambda mp: False
        self.assertTrue(m.unmount_root(r))
        self.assertEqual(calls, [])

    # ---------- 2026-12-24：微信/QQ 垃圾缓存与日志入内存盘（用完即删） ----------

    def _make_wx_cache_fixture(self):
        m, r, base = self.m, self.root, self.tmp.name
        appdata = os.path.join(base, "app_data")
        r["annex"] = {"appdata": appdata}

        def mk(path, data=b"cache-data"):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(data)

        udir = os.path.join(r["data_root"], self.user)
        mk(os.path.join(udir, "cache/2026-12/Sns/s.jpg"))
        mk(os.path.join(udir, "cache/2026-12/Message/m.mp4"))
        mk(os.path.join(udir, "cache/2026-12/Emoticon/e.gif"))
        mk(os.path.join(udir, "cache/2026-12/WeAppIcon/w.png"))
        mk(os.path.join(udir, "cache/2026-12/HttpResource/zh.txt"))
        mk(os.path.join(udir, "cache/other/Sns/x.jpg"))
        for sub in m.WX_EMOTICON_CACHE_SUBS:
            mk(os.path.join(udir, "business/emoticon", sub, "x.dat"))
        mk(os.path.join(udir, "business/xweb/mmkv/state"))
        mk(os.path.join(udir, "business/sns/feed.dat"))
        mk(os.path.join(appdata, "log/mm_20261224.xlog"))
        webprof = os.path.join(appdata, "radium/web/profiles/multitab_abc")
        for sub in ("Cache", "Code Cache", "GPUCache", "DawnCache", "DawnGraphiteCache",
                    "DawnWebGPUCache", "Shared Dictionary", "IndexedDB", "Local Storage",
                    "Cookies", "Service Worker"):
            mk(os.path.join(webprof, sub, "f.bin"))
        return appdata, udir, webprof

    def test_c07_wechat_cache_and_appdata_targets_scope(self):
        m, r = self.m, self.root
        appdata, udir, webprof = self._make_wx_cache_fixture()
        rels = dict(m.plan_targets(r))
        u = self.user
        for sub in ("Sns", "Message", "Emoticon", "WeAppIcon"):
            rel = "%s/cache/2026-12/%s" % (u, sub)
            self.assertEqual(rels.get(rel), "cache", rel)
        # 表情缩略图/持久化资源只写一次后续只读，不自动纳入内存盘（未勾选不得进 RAM）
        for sub in m.WX_EMOTICON_CACHE_SUBS:
            self.assertIsNone(rels.get("%s/business/emoticon/%s" % (u, sub)), sub)
        self.assertEqual(rels.get(m.APP_PREFIX + "log"), "log")
        for sub in ("Cache", "Code Cache", "GPUCache", "DawnCache", "DawnGraphiteCache",
                    "DawnWebGPUCache", "Shared Dictionary"):
            self.assertEqual(
                rels.get(m.APP_PREFIX + "radium/web/profiles/multitab_abc/" + sub), "cache", sub)
        joined = "\n".join(rels)
        for banned in ("HttpResource", "cache/other", "xweb", "business/sns",
                       "IndexedDB", "Local Storage", "Cookies", "Service Worker"):
            self.assertNotIn(banned, joined, "禁止纳管: " + banned)
        self.assertNotIn("temp", joined)

    def test_c08_appdata_symlink_and_cache_empty_start_migration(self):
        m, r = self.m, self.root
        appdata, udir, webprof = self._make_wx_cache_fixture()
        # 相对 symlink 必须解析到内存盘真实目标（无断链）
        for rel in (m.APP_PREFIX + "log",
                    m.APP_PREFIX + "radium/web/profiles/multitab_abc/Cache",
                    "%s/cache/2026-12/Sns" % self.user,
                    "%s/business/emoticon/Persist" % self.user):
            src = m.resolve_target(r, rel)
            link = m.rel_symlink(rel)
            self.assertTrue(link.startswith("../"), link)
            self.assertEqual(os.path.normpath(os.path.join(os.path.dirname(src), link)),
                             os.path.normpath(m.ram_of(r, rel)), rel)
        self.assertEqual(m.migrate(), 0)
        for rel, kind in m.plan_targets(r):
            src = m.resolve_target(r, rel)
            self.assertTrue(m.is_linked(src, rel), "未迁移: " + rel)
            self.assertTrue(os.path.isdir(src), "断链: " + rel)
            self.assertEqual(os.path.realpath(src), os.path.realpath(m.ram_of(r, rel)), rel)
            if kind in ("cache", "log"):
                self.assertFalse(os.path.exists(m.backing_of(r, rel)),
                                 "cache/log 不得写 backing: " + rel)
        # 旧缓存已丢弃（空盘起步）；状态目录仍在真实磁盘且未被链接
        sns_ram = m.ram_of(r, "%s/cache/2026-12/Sns" % self.user)
        self.assertFalse(os.path.exists(os.path.join(sns_ram, "s.jpg")))
        idb = os.path.join(webprof, "IndexedDB")
        self.assertFalse(os.path.islink(idb))
        self.assertTrue(os.path.isfile(os.path.join(idb, "f.bin")))
        self.assertTrue(os.path.isfile(os.path.join(webprof, "Cookies", "f.bin")))
        # media 仍复制历史 + backing
        self.assertTrue(os.path.isfile(
            os.path.join(m.backing_of(r, self.user + "/msg/video"), "a.mp4")))
        # 新写入的缓存/日志 force flush 不回写 SSD
        log_ram = m.ram_of(r, m.APP_PREFIX + "log")
        with open(os.path.join(log_ram, "new.xlog"), "wb") as f:
            f.write(b"log-new")
        with open(os.path.join(sns_ram, "new.jpg"), "wb") as f:
            f.write(b"img-new")
        m.flush_root(r, force=True)
        self.assertFalse(os.path.exists(m.backing_of(r, m.APP_PREFIX + "log")))
        self.assertFalse(os.path.exists(m.backing_of(r, "%s/cache/2026-12/Sns" % self.user)))
        self.assertTrue(os.path.isfile(os.path.join(log_ram, "new.xlog")))

    def test_c09_clean_root_cache_log_ttl_and_high_water(self):
        m, r = self.m, self.root
        self._make_wx_cache_fixture()
        self.assertEqual(m.migrate(), 0)
        now = time.time()
        sns = m.ram_of(r, "%s/cache/2026-12/Sns" % self.user)
        logd = m.ram_of(r, m.APP_PREFIX + "log")

        def put(d, name, age_h, size=100):
            p = os.path.join(d, name)
            with open(p, "wb") as f:
                f.write(b"x" * size)
            os.utime(p, (now - age_h * 3600, now - age_h * 3600))
            return p

        old_cache = put(sns, "old.jpg", 25)
        fresh_cache = put(sns, "fresh.jpg", 1)
        old_log = put(logd, "old.xlog", 2)
        fresh_log = put(logd, "fresh.xlog", 0.2)
        media_old = os.path.join(m.ram_of(r, self.user + "/msg/video"), "a.mp4")
        os.utime(media_old, (now - 200 * 86400, now - 200 * 86400))
        d, _ = m.clean_root(r, now=now)
        self.assertEqual(d, 2)
        self.assertFalse(os.path.exists(old_cache), "cache 24h TTL 应删")
        self.assertFalse(os.path.exists(old_log), "log 12h TTL 应删")
        self.assertTrue(os.path.isfile(fresh_cache))
        self.assertTrue(os.path.isfile(fresh_log))
        self.assertTrue(os.path.isfile(media_old), "clean_root 不得删 media")
        # 高水位：mib=1 → 占用 >60% 触发，按 mtime 最旧删到 <=40%
        r["mib"] = 1
        for p in (fresh_cache, fresh_log):
            os.unlink(p)
        for i in range(10):
            put(sns, "c%02d.bin" % i, 0.5 - i * 0.01, 100 * 1024)
        self.assertGreater(m.dir_size(r["mount"]), int(1048576 * m.CACHE_HIGH_WATER))
        d2, _ = m.clean_root(r, now=now)
        self.assertGreater(d2, 0)
        self.assertLessEqual(m.dir_size(r["mount"]), int(1048576 * m.CACHE_LOW_WATER))
        self.assertFalse(os.path.exists(os.path.join(sns, "c00.bin")), "最旧应先删")
        self.assertTrue(os.path.isfile(os.path.join(sns, "c09.bin")), "最新应保留")
        # daemon 高频高水位钩子可独立调用
        if hasattr(m, "clean_all_high_water"):
            self.assertIsInstance(m.clean_all_high_water(), dict)

    def test_c10_qq_cache_targets_and_state_excluded(self):
        m, r = self.m, self.root
        r["kind"] = "qq"
        r["app"] = "QQ"
        base = r["data_root"]

        def mk(rel, data=b"q" * 64):
            p = os.path.join(base, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(data)
            return p

        mk("nt_qq_test/nt_data/Pic/a.jpg")
        mk("nt_qq_test/nt_data/log/l.log")
        for sub in ("Cache", "Code Cache", "GPUCache", "DawnGraphiteCache",
                    "DawnWebGPUCache", "Shared Dictionary"):
            mk("Partitions/qq-browser-1/%s/f.bin" % sub)
        for sub in ("IndexedDB", "Local Storage", "Cookies", "Session Storage"):
            mk("Partitions/qq-browser-1/%s/f.bin" % sub)
        mk("Partitions/qq-browser-1/Preferences")
        mk("Partitions/qqnt_2/Cache/f.bin")
        mk("Partitions/qqnt_2/IndexedDB/x.db")
        mk("Partitions/other/Cache/f.bin")
        for sub in ("Emoji", "WeatherBgCache", "PokeFace", "Log"):
            mk("global/nt_data/%s/f.bin" % sub)
        mk("global/nt_data/mmkv/state.bin")
        rels = dict(m.plan_targets(r))
        # 浏览器内核缓存（QQ 内嵌浏览器 Partitions 的 Cache/Code Cache/GPU/Dawn/Shared Dictionary）
        # 已改由 .ram_browser_cache.py 统一放专用内存盘 browser，不再由社交模块迁入显存层
        for sub in ("Cache", "Code Cache", "GPUCache", "DawnGraphiteCache",
                    "DawnWebGPUCache", "Shared Dictionary"):
            self.assertNotIn("Partitions/qq-browser-1/" + sub, rels, sub)
        self.assertNotIn("Partitions/qqnt_2/Cache", rels)
        # 只写一次后续只读资源不自动进内存盘
        for sub in ("Emoji", "WeatherBgCache", "PokeFace"):
            self.assertIsNone(rels.get("global/nt_data/" + sub), sub)
        for sub in ("Emoji", "avatar"):
            self.assertIsNone(rels.get("nt_qq_test/nt_data/" + sub), sub)
        self.assertEqual(rels.get("global/nt_data/Log"), "log")
        self.assertEqual(rels.get("nt_qq_test/nt_data/log"), "log")
        for banned in ("Partitions/qq-browser-1/IndexedDB",
                       "Partitions/qq-browser-1/Local Storage",
                       "Partitions/qq-browser-1/Cookies",
                       "Partitions/qq-browser-1/Preferences",
                       "Partitions/qqnt_2/IndexedDB", "Partitions/other/Cache",
                       "global/nt_data/mmkv"):
            self.assertNotIn(banned, rels, "禁止纳管: " + banned)
        self.assertEqual(m.migrate(), 0)
        # 状态目录仍为真实磁盘且文件保留
        for sub in ("IndexedDB", "Local Storage", "Cookies", "Session Storage"):
            p = os.path.join(base, "Partitions/qq-browser-1", sub)
            self.assertFalse(os.path.islink(p), sub)
            self.assertTrue(os.path.isfile(os.path.join(p, "f.bin")), sub)
        self.assertTrue(os.path.isfile(os.path.join(base, "Partitions/qq-browser-1/Preferences")))
        self.assertTrue(os.path.isfile(os.path.join(base, "Partitions/other/Cache/f.bin")))
        # QQ 内嵌浏览器缓存保持真实目录，交由浏览器缓存层（内存盘）处理，社交层不碰
        qb_cache = os.path.join(base, "Partitions/qq-browser-1/Cache")
        self.assertFalse(os.path.islink(qb_cache))
        self.assertTrue(os.path.isfile(os.path.join(qb_cache, "f.bin")))
        self.assertTrue(os.path.isfile(
            os.path.join(m.backing_of(r, "nt_qq_test/nt_data/Pic"), "a.jpg")))

    def test_c11_pending_detect_daemon_wiring_and_rollback_cache(self):
        m, r = self.m, self.root
        self._make_wx_cache_fixture()
        self.assertIn(r["key"], m.pending_migrate_keys())
        m.identity_running_map = lambda items=None: {r["key"]: True}
        self.assertEqual(m.pending_migrate_keys(), [], "应用运行中不得自动迁移/改 symlink")
        m.identity_running_map = lambda items=None: {r["key"]: False}
        src = read("Engine/.ram_social.py")
        for token in ("clean_all_high_water()", "pending_migrate_keys()", "AUTO_MIGRATE_INTERVAL",
                      "CACHE_CLEAN_INTERVAL", "MIGRATE_CACHE", 'kind in ("cache", "log")'):
            self.assertIn(token, src, token)
        self.assertEqual(m.migrate(), 0)
        self.assertEqual(m.pending_migrate_keys(), [])
        self.assertEqual(m.rollback(), 0)
        for rel in (m.APP_PREFIX + "log", "%s/cache/2026-12/Sns" % self.user):
            p = m.resolve_target(r, rel)
            self.assertFalse(os.path.islink(p), rel)
            self.assertTrue(os.path.isdir(p), "rollback 后应为真实空目录: " + p)
        self.assertTrue(os.path.isfile(os.path.join(r["data_root"], self.user, "msg/video/a.mp4")),
                        "media 应从 backing 恢复历史")

    def test_c12_oversize_prunes_media_and_discards_cache(self):
        m, r = self.m, self.root
        appdata, udir, webprof = self._make_wx_cache_fixture()
        r["mib"] = 1
        old = time.time() - 7200
        files = []
        for i in range(2):
            p = os.path.join(self.vdir, "old%d.mp4" % i)
            with open(p, "wb") as f:
                f.write(b"x" * (500 * 1024))
            os.utime(p, (old, old))
            files.append(p)
        # 2MiB 缓存 > 整卷 1MiB：也必须直接丢弃原目录，不阻塞迁移
        big = os.path.join(udir, "cache/2026-12/Sns/big.bin")
        with open(big, "wb") as f:
            f.write(b"y" * (2 * 1024 * 1024))
        self.assertEqual(m.migrate(), 0)
        ram_v = m.ram_of(r, self.user + "/msg/video")
        self.assertFalse(os.path.exists(files[0]), "最旧超限文件应直接删除")
        self.assertFalse(os.path.exists(os.path.join(ram_v, "old0.mp4")))
        self.assertTrue(os.path.isfile(os.path.join(ram_v, "old1.mp4")), "放得下的保留并迁移")
        self.assertTrue(os.path.isfile(os.path.join(ram_v, "a.mp4")), "近期文件不得删除")
        self.assertFalse(os.path.exists(big), "超大缓存原数据直接删除")
        self.assertEqual(os.listdir(m.ram_of(r, "%s/cache/2026-12/Sns" % self.user)), [])
        self.assertFalse(os.path.exists(m.backing_of(r, "%s/cache/2026-12/Sns" % self.user)))
        self.assertTrue(m.is_linked(os.path.join(udir, "cache/2026-12/Sns"),
                                    "%s/cache/2026-12/Sns" % self.user))


    def test_c13_rebalance_remount_heals_cache_links_and_plan_reports_broken(self):
        import contextlib
        import io
        import json
        import shutil
        m, r = self.m, self.root
        appdata, udir, webprof = self._make_wx_cache_fixture()
        self.assertEqual(m.migrate(), 0)
        cache_rel = self.user + "/cache/2026-12/Sns"
        cache_src = os.path.join(r["data_root"], cache_rel)
        applog_src = os.path.join(appdata, "log")
        self.assertTrue(os.path.isdir(cache_src), "迁移后缓存链接必须有效")
        self.assertTrue(os.path.isdir(applog_src), "appdata/log 链接必须有效")

        # 新契约：缩容走 RAM→RAM 在线换卷，不卸载、不回退软链（因此链接全程有效）
        replaced = []
        m.live_resize_root = lambda rr, want: replaced.append(want) or (True, "resized")
        m.unmount_root = lambda rr: (_ for _ in ()).throw(
            AssertionError("缩容不得卸载回退软链"))
        m.live_open_refs = lambda mp: (0, set())
        m.mounted_stats = lambda mp: (192, 58)
        st = os.path.join(self.tmp.name, "learn_c13.state")
        with open(st, "w", encoding="utf-8") as f:
            json.dump({"quota": {"spaces": {"wechat-test": {"action": "shrink",
                                                           "target_mib": 64}}}}, f)
        old_env = os.environ.get("WB_RAM_LEARN_STATE")
        os.environ["WB_RAM_LEARN_STATE"] = st
        try:
            res = m.rebalance(apply=True)
            item = [x for x in res if x["key"] == "wechat-test"][0]
            self.assertTrue(item["applied"], item)
            self.assertEqual(replaced, [64], "缩容目标应为 64MiB 且走在线换卷")
            # 在线换卷不卸载不回退：cache/log 链接全程有效、media 不丢
            self.assertTrue(os.path.isdir(cache_src), "缩容后 cache symlink 不得断链")
            self.assertTrue(os.path.isdir(applog_src), "缩容后 appdata/log symlink 不得断链")
            self.assertTrue(os.path.isdir(m.ram_of(r, self.user + "/msg/video")))
            self.assertTrue(os.path.isfile(os.path.join(m.ram_of(r, self.user + "/msg/video"),
                                                        "a.mp4")))
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                m.plan()
            pr = json.loads(buf.getvalue())["roots"][0]
            self.assertEqual(pr["broken"], 0)
            self.assertEqual(pr["linked"], pr["targets"])

            # 模拟异常清空卷后：plan 必须暴露 broken，_ensure_cache_dirs 一键自愈
            shutil.rmtree(r["mount"])
            os.makedirs(r["mount"])
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                m.plan()
            pr2 = json.loads(buf.getvalue())["roots"][0]
            self.assertGreater(pr2["broken"], 0, "断链必须在 plan 中可见")
            self.assertLess(pr2["linked"], pr2["targets"])
            self.assertGreater(m._ensure_cache_dirs(r), 0)
            self.assertGreaterEqual(m.recover_empty_targets(r), 0)
            # media 断链必须由自愈从 backing 回灌真实文件，而非只建空目录（QQ 头像丢失回归）
            media_rel = self.user + "/msg/video"
            media_ram = m.ram_of(r, media_rel)
            shutil.rmtree(media_ram)
            self.assertFalse(os.path.isfile(os.path.join(media_ram, "a.mp4")))
            self.assertGreater(m._ensure_cache_dirs(r), 0)
            self.assertTrue(os.path.isfile(os.path.join(media_ram, "a.mp4")),
                            "media 断链自愈必须恢复 backing 内数据")
            self.assertTrue(os.path.isdir(cache_src))
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                m.plan()
            pr3 = json.loads(buf.getvalue())["roots"][0]
            self.assertEqual(pr3["broken"], 0)
        finally:
            if old_env is None:
                os.environ.pop("WB_RAM_LEARN_STATE", None)
            else:
                os.environ["WB_RAM_LEARN_STATE"] = old_env
        src = read("Engine/.ram_social.py")
        for token in ("def _ensure_cache_dirs(", "HEAL_LINK", '"broken": broken',
                      "_ensure_cache_dirs(r)"):
            self.assertIn(token, src, token)

    def test_cXX_high_water_uses_mounted_capacity_not_ceiling(self):
        """动态右调后挂载容量小于配置上限时，cache/log 与 media 高水位必须按实际卷容量触发。"""
        import unittest.mock as mock
        m, r = self.m, self.root
        self._make_wx_cache_fixture()
        self.assertEqual(m.volume_capacity_bytes(r), 64 * 1048576)
        r["mib"] = 192  # 配置上限 192，实际只挂载 64MiB
        now = time.time()
        mp = r["mount"].rstrip("/")
        real_stat = os.stat

        def fake_stat(p, *a, **kw):
            st = real_stat(p, *a, **kw)
            if p == mp:
                return os.stat_result((st.st_mode, st.st_ino, 999, st.st_nlink, st.st_uid,
                                       st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime))
            return st

        sns = m.ram_of(r, "%s/cache/2026-12/Sns" % self.user)
        vram = m.ram_of(r, "%s/msg/video" % self.user)
        os.makedirs(sns, exist_ok=True)
        os.makedirs(vram, exist_ok=True)
        for i in range(10):
            p = os.path.join(sns, "f%02d.bin" % i)
            with open(p, "wb") as f:
                f.truncate(4 * 1048576)
            os.utime(p, (now - 600, now - 600))
        for i in range(6):
            p = os.path.join(vram, "m%02d.mp4" % i)
            with open(p, "wb") as f:
                f.truncate(10 * 1048576)
            os.utime(p, (now - 48 * 3600, now - 48 * 3600))
        with mock.patch.object(m, "mounted_stats", lambda _mp: (64, 62)), \
             mock.patch.object(m, "volume_used_bytes", lambda _r: 62 * 1048576), \
             mock.patch.object(m.os, "stat", fake_stat):
            self.assertEqual(m.volume_capacity_bytes(r), 64 * 1048576)
            d, mb = m.clean_root(r, now=now)
            self.assertGreaterEqual(d, 10)
            self.assertGreaterEqual(mb, 36.0)
            out = m.auto_clean_media(r, now=now)
            self.assertGreater(out["deleted_files"], 0)
            self.assertGreater(out["high_water"], 0)
            self.assertLessEqual(62 * 1048576 - out["freed_mib"] * 1048576,
                                 64 * 1048576 * m.MEDIA_LOW_WATER + 1048576)
        src = read("Engine/.ram_social.py")
        self.assertIn("def volume_capacity_bytes(r):", src)
        self.assertGreaterEqual(src.count("limit = volume_capacity_bytes(r)"), 3)

    def test_c14_identity_running_per_wid(self):
        """P67/C41：按身份动态 bundle/data_root 识别，不硬编码微信前缀；任意分身通用。"""
        m = self.m
        def ident(key, bundle, root):
            return {"key": key, "app": "CustomApp", "kind": "wechat",
                    "bundle": bundle, "data_root": root}
        def fake_run(argv, timeout=30):
            if argv[:2] == ["pgrep", "-fl"]:
                needle = argv[2]
                if needle in ("com.tencent.xinWeChat.alpha", "/tmp/data-alpha"):
                    return 0, "28145 WeChatHelper --base-bundle-id=5A4RE8SF68.com.tencent.xinWeChat.alpha\n", ""
                if needle in ("com.example.vendor.custom9", "/tmp/data-custom9"):
                    return 0, "31001 Helper --bundle=com.example.vendor.custom9 --path=/tmp/data-custom9\n", ""
                return 1, "", ""
            return 0, "", ""
        class FakePM:
            def match_identity(self, ident, all_identities=None):
                return {"running": False, "confidence": "exact_idle"}
        with mock.patch.object(m, "_proc_map", lambda: FakePM()), \
             mock.patch.object(m, "_run", fake_run):
            for wid in ("beta", "bravo", "gamma"):
                self.assertFalse(m.identity_running(ident(
                    "wechat-" + wid, "com.tencent.xinWeChat." + wid, "/tmp/data-" + wid)))
            self.assertTrue(m.identity_running(ident(
                "wechat-alpha", "com.tencent.xinWeChat.alpha", "/tmp/data-alpha")))
            # 非微信前缀的任意克隆实例同样精确识别，证明未绑定本机容器命名
            self.assertTrue(m.identity_running(ident(
                "wechat-custom9", "com.example.vendor.custom9", "/tmp/data-custom9")))
            self.assertFalse(m.identity_running(ident(
                "wechat-other", "com.example.vendor.other", "/tmp/data-other")))
            src = read("Engine/.ram_social.py")
            fn = src[src.index("def identity_running(r):"):src.index("def identity_running_map", src.index("def identity_running(r):"))]
            self.assertNotIn("com.tencent.xinWeChat", fn,
                             "identity_running 不得再硬编码微信容器前缀")
            self.assertNotIn("wxid_", fn)

    def test_c15_reclaim_idle_roots_mtime_and_three_rounds(self):
        """P68/C43：身份退出低载 3 轮→默认缩到最小常驻保持挂载；内存紧张才卸载并挂起。"""
        m, r = self.m, self.root
        r["key"] = "wechat-beta"
        m._SOCIAL_IDLE_ROUNDS.clear()
        m._SOCIAL_SIGNATURES.clear()
        m._SOCIAL_SUSPENDED.clear()
        m.SOCIAL_IDLE_KEEP_MOUNTED = True
        stats = {"cap": 96, "used": 1}
        calls = []
        m.mounted_stats = lambda mp: (stats["cap"], stats["used"])
        m.identity_running = lambda rr: False
        m._growth_gate = lambda delta: (True, {"reason": ""})
        m._volume_fingerprint = lambda mp: (300.0, "COLD-SIG")
        m.flush_root = lambda rr, force=False: 0
        m.relink_ram_links = lambda rr: 0
        m._restore_from_backing = lambda rr: 0
        m._ensure_cache_dirs = lambda rr: 0
        def fake_unmount(rr):
            calls.append(("unmount", rr["key"]))
            stats["cap"] = 0
            return True
        def fake_mount(rr, size_mib=None, gate=True):
            calls.append(("mount", rr["key"], size_mib))
            stats["cap"] = int(size_mib or 32)
            return True, "mock"
        m.unmount_root = fake_unmount
        m.mount_root = fake_mount
        def fake_live_resize(rr, want, _r=None):
            calls.append(("replace", rr["key"], int(want)))
            stats["cap"] = int(want)
            return True, "resized"
        m.live_resize_root = fake_live_resize
        m.live_open_refs = lambda mp: (0, set())
        r1 = m.reclaim_idle_roots(apply=True)
        self.assertEqual(r1[0]["rounds"], 1)
        self.assertFalse(r1[0]["reclaimed"])
        self.assertFalse(r1[0]["shrunk"])
        m.reclaim_idle_roots(apply=True)
        r3 = m.reclaim_idle_roots(apply=True)  # 连续 3 轮
        self.assertTrue(r3[0]["shrunk"], r3)
        self.assertFalse(r3[0]["reclaimed"])
        self.assertEqual(r3[0]["freed_mib"], 96 - 2)
        self.assertEqual(calls, [("replace", "wechat-beta", 2)],
                         "缩容必须走 RAM→RAM 在线换卷，不卸载不回写")
        self.assertNotIn("wechat-beta", m._SOCIAL_SUSPENDED, "缩容常驻不得挂起")
        self.assertEqual(m._SOCIAL_IDLE_ROUNDS.get("wechat-beta"), None)
        # 已到最小卷后再次轮询：不卸载、不回写、不再重复动作
        m._SOCIAL_IDLE_ROUNDS.clear()
        stats.update({"cap": 2, "used": 1})  # 已到最小常驻卷 2MiB
        calls.clear()
        for _ in range(4):
            res = m.reclaim_idle_roots(apply=True)
        self.assertEqual(calls, [])
        self.assertFalse(any(x.get("reclaimed") or x.get("shrunk") for x in res))
        # 内存压力/关闭常驻开关：卸载并挂起释放真实内存
        stats.update({"cap": 96, "used": 1})
        m._growth_gate = lambda delta: (False, {"reason": "低内存"})
        m._SOCIAL_IDLE_ROUNDS.clear()
        calls.clear()
        for _ in range(3):
            rp = m.reclaim_idle_roots(apply=True)
        self.assertTrue(rp[0]["reclaimed"])
        self.assertEqual(rp[0]["freed_mib"], 96)
        self.assertIn("wechat-beta", m._SOCIAL_SUSPENDED)
        self.assertIn(("unmount", "wechat-beta"), calls)

    def test_c17_empty_volume_fingerprint_is_idle(self):
        """P70：空卷 mtime 指纹返回极大静默值，避免 0 导致永不释放。"""
        m = self.m
        empty = os.path.join(self.tmp.name, "empty_vol")
        os.makedirs(empty)
        age, sig = m._volume_fingerprint(empty)
        self.assertGreaterEqual(age, 120)
        self.assertEqual(sig, "EMPTY")

    def test_c17b_volume_fingerprint_uses_newest_file(self):
        """C33：目录同时含旧文件与刚写入文件时，必须返回最新写入年龄，不能被旧文件掩盖。"""
        m = self.m
        d = os.path.join(self.tmp.name, "mixed_age_vol")
        os.makedirs(d)
        old = os.path.join(d, "old.dat")
        new = os.path.join(d, "new.dat")
        open(old, "wb").write(b"old")
        open(new, "wb").write(b"new")
        now = time.time()
        os.utime(old, (now - 3600, now - 3600))
        os.utime(new, (now - 5, now - 5))
        age, sig = m._volume_fingerprint(d)
        self.assertGreaterEqual(age, 4.0)
        self.assertLess(age, 15.0)
        self.assertNotEqual(sig, "EMPTY")

    def test_c17c_truncated_fingerprint_is_active(self):
        """C35：卷扫描上限截断时不得判空闲，未覆盖文件可能正在写入。"""
        m = self.m
        d = os.path.join(self.tmp.name, "many_age_vol")
        os.makedirs(d)
        old = os.path.join(d, "a_old.dat")
        new = os.path.join(d, "b_new.dat")
        with open(old, "wb") as f:
            f.write(b"old")
        with open(new, "wb") as f:
            f.write(b"new")
        now = time.time()
        os.utime(old, (now - 3600, now - 3600))
        age, _ = m._volume_fingerprint(d, max_files=1)
        self.assertEqual(age, 0.0)

    def test_c16_daemon_wiring_suspended_and_restore(self):
        """P69：daemon 接入 P68 释放与恢复，suspended 期间不自动重挂。"""
        code = read("Engine/.ram_social.py")
        self.assertIn("reclaim_idle_roots(apply=True)", code)
        self.assertIn("r[\"key\"] not in _SOCIAL_SUSPENDED", code)
        self.assertIn("SOCIAL_RESTORE %s", code)
        self.assertIn("SOCIAL_RECLAIM %s", code)
        # P77：按需挂载门控——只有精确归属该身份才创建 ram 设备，禁止同应用连带挂载
        self.assertIn("def exact_running_map(items=None):", code)
        self.assertIn("exact_run = exact_running_map(rs)", code)
        self.assertIn("if exact_run.get(r[\"key\"]):", code)
        self.assertNotIn("if r[\"key\"] not in _SOCIAL_SUSPENDED:\n                        restore_root(r)", code)

    def test_c18_heal_dangling_fallback_to_backing(self):
        """P73：卸载后托管软链回退物理 backing，0 悬空，微信可启动。"""
        m, r = self.m, self.root
        m.migrate()
        rel = self.user + "/msg/video"
        back = m.backing_of(r, rel)
        self.assertTrue(os.path.isdir(back))
        shutil.rmtree(r["mount"])
        self.assertTrue(len(m.dangling_links(r)) > 0)
        fixed = m.heal_dangling_links(r)
        self.assertGreater(fixed, 0)
        self.assertEqual(m.dangling_links(r), [])
        self.assertEqual(os.path.realpath(os.path.join(r["data_root"], rel)),
                         os.path.realpath(back))

    def test_c19_relink_ram_and_restore(self):
        """P74：卷就绪后托管软链切回内存盘且 0 悬空。"""
        m, r = self.m, self.root
        m.migrate()
        rel = self.user + "/msg/video"
        shutil.rmtree(r["mount"])
        m.heal_dangling_links(r)
        os.makedirs(r["mount"])
        n = m.relink_ram_links(r)
        self.assertGreater(n, 0)
        self.assertEqual(m.dangling_links(r), [])
        self.assertEqual(os.path.realpath(os.path.join(r["data_root"], rel)),
                         os.path.realpath(m.ram_of(r, rel)))

    def test_c20_unmount_root_zero_dangling(self):
        """P73/P75：真实 unmount_root 卸载后 0 悬空；悬空不可修复时拒绝卸载。"""
        m, r = self.m, self.root
        m.migrate()
        clean = load_mod("wb_ram_social_clean")
        clean.HOME = m.HOME
        clean.BACK_ROOT = m.BACK_ROOT
        clean.LOG = m.LOG
        clean.mounted = m.mounted
        clean._ram_device_for = lambda _mp: ""
        clean._run = lambda argv, timeout=20: (0, "", "")
        # os.rmdir 由 unmount_root 执行；软链必须回退 backing
        self.assertTrue(clean.unmount_root(r))
        self.assertEqual(clean.dangling_links(r), [])

    def test_c21_suspended_persistent(self):
        """P76：suspended 状态跨进程落盘，CLI 释放与守护状态一致。"""
        m = self.m
        m.SUSPENDED_PATH = os.path.join(self.tmp.name, "suspended.json")
        m._SOCIAL_SUSPENDED.clear()
        m.suspend_key("wechat-beta")
        m._SOCIAL_SUSPENDED.clear()
        m.load_suspended()
        self.assertIn("wechat-beta", m._SOCIAL_SUSPENDED)
        m.resume_key("wechat-beta")
        m._SOCIAL_SUSPENDED.clear()
        m.load_suspended()
        self.assertNotIn("wechat-beta", m._SOCIAL_SUSPENDED)


    def test_c22_exact_running_map_single_identity(self):
        """P77：仅 1 个微信身份运行，exact_running_map 只标记该身份；模糊/快照失败全 False。"""
        m = self.m
        # 使用通用身份标识，不绑定任何本机应用别名或个人账号
        items = [
            {"key": "app-inst-a", "app": "GenericApp", "kind": "instance", "bundle": "com.example.app.instA"},
            {"key": "app-inst-b", "app": "GenericApp", "kind": "instance", "bundle": "com.example.app.instB"},
            {"key": "app-inst-c", "app": "GenericApp", "kind": "instance", "bundle": "com.example.app.instC"},
        ]
        fake_pm = type("PM", (), {
            "match_all": lambda self, its: {i["key"]: {
                "running": i["key"] == "app-inst-a",
                "confidence": "exact" if i["key"] == "app-inst-a" else "exact_idle",
            } for i in its},
        })()
        with mock.patch.object(m, "_isolated_home", lambda: False), \
             mock.patch.object(m, "_proc_map", lambda: fake_pm):
            self.assertEqual(m.exact_running_map(items),
                             {"app-inst-a": True, "app-inst-b": False, "app-inst-c": False})
        # 快照失败 / ambiguous 一律不得触发按需挂载
        amb_pm = type("PMA", (), {
            "match_all": lambda self, its: {i["key"]: {"running": True, "confidence": "ambiguous"} for i in its},
        })()
        with mock.patch.object(m, "_isolated_home", lambda: False), \
             mock.patch.object(m, "_proc_map", lambda: amb_pm):
            self.assertEqual(m.exact_running_map(items), {i["key"]: False for i in items})
        with mock.patch.object(m, "_isolated_home", lambda: False), \
             mock.patch.object(m, "_proc_map", lambda: None):
            self.assertEqual(m.exact_running_map(items), {i["key"]: False for i in items})

    def test_c23_plan_running_per_identity_not_global_app(self):
        """P77：plan()/--status 的 running 必须按身份精确判定，禁止全局应用名一刀切。"""
        m = self.m
        items = [dict(self.root, key="app-inst-a"), dict(self.root, key="app-inst-b")]
        m.roots = lambda: items
        with mock.patch.object(m, "identity_running_map",
                               lambda its=None: {"app-inst-a": True, "app-inst-b": False}):
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                m.plan()
        data = json.loads(buf.getvalue())
        by_key = {r["key"]: r["running"] for r in data["roots"]}
        self.assertEqual(by_key, {"app-inst-a": True, "app-inst-b": False})


    def test_c24_mount_root_dynamic_size_not_full_ceiling(self):
        """C24：挂载按 backing 实际占用+余量定容，禁止预占 r['mib'] 全部标称物理内存。"""
        m, r = self.m, self.root
        real = load_mod("wb_ram_social_size_test")
        real.HOME, real.BACK_ROOT, real.LOG = m.HOME, m.BACK_ROOT, m.LOG
        r["mib"] = 192
        back = real.backing_of(r, self.user + "/msg/video")
        os.makedirs(back, exist_ok=True)
        with open(os.path.join(back, "a.mp4"), "wb") as f:
            f.write(b"x" * (8 * 1024 * 1024))
        with mock.patch.object(real, "mounted", lambda mp: False):
            want = real.target_mib(r)
        self.assertLess(want, r["mib"])
        cmds = []
        def fake_run(argv, timeout=20):
            cmds.append(argv)
            if argv[:2] == ["/usr/bin/hdiutil", "attach"]:
                return 0, "/dev/disk99\n", ""
            return 0, "", ""
        with mock.patch.object(real, "_run", fake_run), \
             mock.patch.object(real, "mounted", lambda mp: False):
            real.mount_root(r)
        attach = [c for c in cmds if c[:2] == ["/usr/bin/hdiutil", "attach"]]
        self.assertEqual(len(attach), 1)
        mib = int(attach[0][3].split("ram://")[1]) // 2048
        self.assertEqual(mib, want)
        self.assertLess(mib, 192)

    def test_c25_reconcile_unmanaged_falls_back_to_backing(self):
        """C25：只读资源软链回退物理盘，内容不丢、0 悬空。"""
        m, r = self.m, self.root
        m.plan_targets = lambda _r: []
        rel = self.user + "/business/emoticon/ThumbStore"
        ram_dir = m.ram_of(r, rel)
        os.makedirs(ram_dir, exist_ok=True)
        with open(os.path.join(ram_dir, "thumb.dat"), "wb") as f:
            f.write(b"THUMB-DATA")
        src = os.path.join(r["data_root"], rel)
        os.makedirs(os.path.dirname(src), exist_ok=True)
        os.symlink(os.path.relpath(ram_dir, os.path.dirname(src)), src)
        fixed = m.reconcile_unmanaged(r)
        self.assertEqual(fixed, 1)
        self.assertEqual(m.dangling_links(r), [])
        back = m.backing_of(r, rel)
        self.assertTrue(os.path.isfile(os.path.join(back, "thumb.dat")))
        self.assertEqual(os.path.realpath(src), os.path.realpath(back))


    def test_c26_live_open_refs_detects_real_mmap_and_failure(self):
        """C26：运行中活跃 REG/mmap 精确计数；检测失败保守禁止换挂载点。"""
        m, r = self.m, self.root
        mp = r["mount"]
        out = ("p101\nftxt\ntREG\nn%s/mmap.bin\n"
               "f3\ntREG\nn%s/mmap.bin\n"
               "p102\nftxt\ntDIR\nn%s\n") % (mp, mp, mp)
        with mock.patch.object(m, "_shared_lsof", return_value=None):
            with mock.patch.object(m, "_run", lambda argv, timeout=20: (0, out, "")):
                refs, pids = m.live_open_refs(mp)
            self.assertEqual(refs, 2)
            self.assertEqual(pids, {"101"})
            with mock.patch.object(m, "_run", lambda argv, timeout=20: (1, "", "denied")):
                self.assertIsNone(m.live_open_refs(mp)[0])

    def test_c27_live_resize_root_swaps_volume_keeping_path_and_data(self):
        """C27：0 活跃引用时在线换卷缩容，挂载点与软链不变、数据完整、旧设备释放。"""
        m, r = self.m, self.root
        mp = r["mount"]
        tmp = mp + "__live_resize"
        with open(os.path.join(mp, "data.bin"), "wb") as f:
            f.write(b"PAYLOAD")
        state = {"mounted": {mp: True}, "detached": []}

        def fake_run(argv, timeout=20):
            if argv[:2] == ["/usr/bin/hdiutil", "attach"]:
                return 0, "/dev/disk99\n", ""
            if argv[:2] == ["/sbin/mount", "-t"]:
                state["mounted"][argv[-1]] = True
            if argv[:1] == ["/sbin/umount"]:
                state["mounted"][argv[-1]] = False
            if argv[:2] == ["/usr/bin/hdiutil", "detach"]:
                state["detached"].append(argv[2])
            return 0, "", ""

        m._LIVE_RESIZE_AT.clear()
        with mock.patch.object(m, "mounted", lambda p: state["mounted"].get(p, False)), \
             mock.patch.object(m, "mounted_stats", lambda p: (192, 10)), \
             mock.patch.object(m, "live_open_refs", lambda p: (0, set())), \
             mock.patch.object(m, "_media_backing_complete", lambda rr: (True, 0)), \
             mock.patch.object(m, "dangling_links", lambda rr: []), \
             mock.patch.object(m, "_ram_device_for", lambda p: "/dev/disk98"), \
             mock.patch.object(m, "_run", fake_run):
            ok, why = m.live_resize_root(r, 64)
        self.assertTrue(ok, why)
        self.assertTrue(state["mounted"][mp])
        self.assertEqual(open(os.path.join(mp, "data.bin"), "rb").read(), b"PAYLOAD")
        self.assertIn("/dev/disk98", state["detached"])
        self.assertFalse(os.path.exists(tmp))
        self.assertGreater(m._LIVE_RESIZE_AT.get(r["key"], 0), 0)

    def test_c28_rebalance_running_skips_when_active_mmap(self):
        """C28：运行中卷有活跃 mmap 时 rebalance 跳过，旧卷与数据不变。"""
        m, r = self.m, self.root
        mp = r["mount"]
        with open(os.path.join(mp, "mmap.bin"), "wb") as f:
            f.write(b"LIVE")
        m.identity_running = lambda rr: True
        m.mounted_stats = lambda p: (192, 10)
        m.live_open_refs = lambda p: (3, {"89373"})
        m._media_backing_complete = lambda rr: (True, 0)
        res = m.rebalance(apply=True, allow_running=True)
        item = [x for x in res if x["key"] == r["key"]][0]
        self.assertFalse(item["applied"])
        self.assertIn("running shrink", item.get("error", ""))
        self.assertEqual(open(os.path.join(mp, "mmap.bin"), "rb").read(), b"LIVE")

    def test_c29_live_resize_rolls_back_on_umount_busy(self):
        """C29：运行中在线换卷 umount 忙时回滚，旧卷在线、临时设备 detach、0 悬空。"""
        m, r = self.m, self.root
        mp = r["mount"]
        tmp = mp + "__live_resize"
        with open(os.path.join(mp, "data.bin"), "wb") as f:
            f.write(b"KEEP")
        state = {"mounted": {mp: True}, "detached": []}

        def fake_run(argv, timeout=20):
            if argv[:2] == ["/usr/bin/hdiutil", "attach"]:
                return 0, "/dev/disk99\n", ""
            if argv[:2] == ["/sbin/mount", "-t"]:
                state["mounted"][argv[-1]] = True
            if argv[:1] == ["/sbin/umount"] and argv[-1] == mp:
                return 1, "", "Resource busy"
            if argv[:1] == ["/sbin/umount"] and argv[-1] == tmp:
                state["mounted"][tmp] = False
            if argv[:2] == ["/usr/bin/hdiutil", "detach"]:
                state["detached"].append(argv[2])
            return 0, "", ""

        m._LIVE_RESIZE_AT.clear()
        with mock.patch.object(m, "mounted", lambda p: state["mounted"].get(p, False)), \
             mock.patch.object(m, "mounted_stats", lambda p: (192, 10)), \
             mock.patch.object(m, "live_open_refs", lambda p: (0, set())), \
             mock.patch.object(m, "_media_backing_complete", lambda rr: (True, 0)), \
             mock.patch.object(m, "dangling_links", lambda rr: []), \
             mock.patch.object(m, "_ram_device_for", lambda p: "/dev/disk98"), \
             mock.patch.object(m, "_run", fake_run):
            ok, why = m.live_resize_root(r, 64)
        self.assertFalse(ok)
        self.assertTrue(state["mounted"][mp])
        self.assertEqual(open(os.path.join(mp, "data.bin"), "rb").read(), b"KEEP")
        self.assertIn("/dev/disk99", state["detached"])
        self.assertFalse(os.path.exists(tmp))

    def test_c29b_live_resize_copy_error_keeps_old_volume(self):
        """C34：复制异常不得被吞掉；旧卷必须保持挂载与数据完整，临时设备清理。"""
        m, r = self.m, self.root
        mp = r["mount"]
        with open(os.path.join(mp, "small.bin"), "wb") as f:
            f.write(b"SMALL")
        detached = []
        orig_copy = m.shutil.copy2
        orig_run = m._run
        def fail_copy(src, dst, *args, **kwargs):
            raise OSError("injected copy failure")
        def fake_run(argv, timeout=30):
            if argv[:2] == ["/usr/bin/hdiutil", "detach"]:
                detached.append(argv[2])
            return orig_run(argv, timeout)
        try:
            with mock.patch.object(m.shutil, "copy2", fail_copy), mock.patch.object(m, "_run", fake_run), \
                 mock.patch.object(m, "live_open_refs", return_value=(0, set())), \
                 mock.patch.object(m, "_media_backing_complete", return_value=(True, 0)):
                ok, why = m.live_resize_root(r, 64)
            self.assertFalse(ok)
            self.assertIn("copy failure", why)
            self.assertTrue(m.mounted(mp))
            self.assertEqual(open(os.path.join(mp, "small.bin"), "rb").read(), b"SMALL")
            self.assertTrue(detached)
        finally:
            m.shutil.copy2 = orig_copy
            m._run = orig_run

    def test_c30_detach_root_running_requires_safe_window_and_cooldown(self):
        """C30：运行中 detach 默认拒绝；0 活跃引用+静默+backing 完整才允许并设冷却。"""
        m, r = self.m, self.root
        m.identity_running = lambda rr: True
        m.live_open_refs = lambda p: (2, {"89373"})
        m._media_backing_complete = lambda rr: (True, 0)
        calls = []
        m.unmount_root = lambda rr: calls.append(rr["key"]) or True
        self.assertFalse(m.detach_root(r)[0])
        self.assertFalse(m.detach_root(r, allow_running=True)[0])
        self.assertEqual(calls, [])
        m.live_open_refs = lambda p: (0, set())
        m._volume_fingerprint = lambda p: (300.0, "sig")
        ok, why = m.detach_root(r, allow_running=True)
        self.assertTrue(ok, why)
        self.assertEqual(calls, [r["key"]])
        self.assertGreater(m._LIVE_DETACH_AT.get(r["key"], 0), 0)

    def test_c31_running_rebalance_wiring_and_cli_detach(self):
        """C31：daemon/backoff 接入运行中安全右调，CLI 暴露 --detach。"""
        src = read("Engine/.ram_social.py")
        self.assertIn("rebalance(apply=True, allow_running=True)", src)
        self.assertIn("LIVE_DETACH_COOLDOWN_SEC", src)
        self.assertIn('"rebalance", "clean-media", "daily-clean", "reclaim", "detach"', src)

    def test_c32_reclaim_running_never_shrinks_or_suspends(self):
        """C32：运行中卷回收流程不缩容换卷（避免 umount/mount 卡顿），也不进入 suspended。"""
        m, r = self.m, self.root
        m.identity_running = lambda rr: True
        m.mounted_stats = lambda p: (192, 10)
        m.target_mib = lambda rr, used_mib=None: 64
        calls = []
        m.live_resize_root = lambda rr, want: calls.append((rr["key"], want)) or (True, "resized")
        m.reclaim_idle_roots(apply=True)
        self.assertEqual(calls, [], "运行中身份禁止缩容换卷")
        self.assertNotIn(r["key"], m._SOCIAL_SUSPENDED)


    def test_c37_is_linked_accepts_absolute_ram_symlink_and_plan_counts_linked(self):
        """C37：绝对 .wx_ramdisk 软链必须判定为已链接（状态/UI/清理/回写不再误判 0 加载）。"""
        m, r = self.m, self.root
        self.assertEqual(m.migrate(), 0)
        rel = self.user + "/msg/video"
        src = os.path.join(r["data_root"], rel)
        # 模拟历史/在线恢复路径的绝对软链
        os.unlink(src)
        os.symlink(m.ram_of(r, rel), src)
        self.assertTrue(m.is_linked(src, rel))
        # 外部目标软链仍必须拒绝
        ext = os.path.join(self.tmp.name, "external");
        os.makedirs(ext, exist_ok=True)
        os.unlink(src)
        os.symlink(ext, src)
        self.assertFalse(m.is_linked(src, rel))
        os.unlink(src)
        os.symlink(m.ram_of(r, rel), src)
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            m.plan()
        d = json.loads(buf.getvalue())
        item = d["roots"][0]
        self.assertGreater(item["targets"], 0)
        self.assertEqual(item["linked"], item["targets"], item)
        self.assertEqual(item["broken"], 0)

    def test_c38_absolute_links_not_skipped_by_flush_and_restore(self):
        """C38：绝对软链不得跳过回写/回灌；关机回写与重挂恢复必须真实生效。"""
        m, r = self.m, self.root
        self.assertEqual(m.migrate(), 0)
        rel = self.user + "/msg/video"
        src = os.path.join(r["data_root"], rel)
        ram, back = m.ram_of(r, rel), m.backing_of(r, rel)
        os.unlink(src)
        os.symlink(ram, src)  # 绝对托管软链
        self.assertTrue(m.is_linked(src, rel))
        with open(os.path.join(ram, "new.mp4"), "wb") as f:
            f.write(b"NEWMEDIA")
        m.flush_root(r, force=True)
        self.assertTrue(os.path.isfile(os.path.join(back, "new.mp4")),
                        "绝对软链媒体必须能回写到 backing")
        # 模拟重挂后 RAM 为空：回灌必须恢复媒体
        shutil.rmtree(ram)
        m._restore_from_backing(r)
        self.assertTrue(os.path.isfile(os.path.join(ram, "new.mp4")),
                        "绝对软链媒体必须能从 backing 回灌")
        with open(os.path.join(ram, "new.mp4"), "rb") as f:
            self.assertEqual(f.read(), b"NEWMEDIA")
        # relink 新写入的链接应为相对规范目标：先把链接回退到 backing 再切回 RAM
        os.unlink(src)
        os.symlink(os.path.relpath(back, os.path.dirname(src)), src)
        os.makedirs(ram, exist_ok=True)
        with open(os.path.join(ram, "a.mp4"), "wb") as f:
            f.write(b"A")
        n = m.relink_ram_links(r)
        self.assertGreater(n, 0)
        self.assertEqual(os.readlink(src), m.rel_symlink(rel))
        self.assertTrue(m.is_linked(src, rel))


    def test_c40_exit_safe_relink_backing_targets_to_ram(self):
        """C40：身份退出后将指向 backing 的托管软链安全回切内存盘，先回灌媒体不丢数据。"""
        m, r = self.m, self.root
        self.assertEqual(m.migrate(), 0)
        rel = self.user + "/msg/video"
        src = os.path.join(r["data_root"], rel)
        ram, back = m.ram_of(r, rel), m.backing_of(r, rel)
        os.makedirs(back, exist_ok=True)
        with open(os.path.join(back, "hist.mp4"), "wb") as f:
            f.write(b"HIST")
        os.unlink(src)
        os.symlink(os.path.relpath(back, os.path.dirname(src)), src)
        self.assertFalse(m.is_linked(src, rel))
        n = m.relink_backing_targets(r)
        self.assertGreater(n, 0)
        self.assertTrue(m.is_linked(src, rel))
        self.assertEqual(os.readlink(src), m.rel_symlink(rel))
        with open(os.path.join(ram, "hist.mp4"), "rb") as f:
            self.assertEqual(f.read(), b"HIST")
        # 卷未挂载时不得改链
        os.unlink(src)
        os.symlink(os.path.relpath(back, os.path.dirname(src)), src)
        m.mounted = lambda mp: False
        self.assertEqual(m.relink_backing_targets(r), 0)
        self.assertTrue(os.path.islink(src))


    def test_c41_generic_discovery_any_clone_and_account_layout(self):
        """C41：任意容器名/副本命名/新账号目录结构均可动态发现，不绑定本机账号或固定前缀。"""
        m = load_mod("wb_ram_social_discover")
        tmp = tempfile.mkdtemp(prefix="wb-social-discover-")
        old_home = m.HOME
        env_keys = ("WB_SOCIAL_DISABLE_WECHAT", "WB_SOCIAL_QQ_DISABLE")
        bak = {k: os.environ.get(k) for k in env_keys}
        try:
            m.HOME = tmp
            os.environ.pop("WB_SOCIAL_DISABLE_WECHAT", None)
            os.environ.pop("WB_SOCIAL_QQ_DISABLE", None)
            containers = os.path.join(tmp, "Library", "Containers")

            def mk(path):
                os.makedirs(path, exist_ok=True)

            # 1) 标准前缀但任意后缀分身 + 任意新 wxid 账号（含未来新增账号）
            wx2 = os.path.join(containers, "com.tencent.xinWeChat.machine2",
                               "Data/Documents/xwechat_files")
            mk(os.path.join(wx2, "wxid_brandnew_777", "msg/attach"))
            mk(os.path.join(wx2, "wxid_brandnew_777", "db_storage"))
            # 2) 非标准 bundle 名称但拥有真实 xwechat_files 布局（其他电脑/改名容器）
            wxc = os.path.join(containers, "com.example.wechat.clone",
                               "Data/Documents/xwechat_files")
            mk(os.path.join(wxc, "custom_account_42", "db_storage"))
            mk(os.path.join(wxc, "custom_account_42", "msg/video"))
            mk(os.path.join(wxc, "all_users", "config"))
            mk(os.path.join(wxc, "Backup", "x"))
            # 3) 辅助扩展容器不得生成独立卷
            mk(os.path.join(containers, "com.tencent.xinWeChat.WeChatFileProviderExtension", "Data"))
            # 4) QQ 标准/自定义副本：账号可按 nt_qq_ 或结构布局发现
            qq2 = os.path.join(containers, "com.tencent.qq.work",
                               "Data/Library/Application Support/QQ")
            mk(os.path.join(qq2, "nt_qq_newwork_123/nt_data/Pic"))
            mk(os.path.join(qq2, "nt_qq_newwork_123/nt_db"))
            qqc = os.path.join(containers, "com.example.qq.clone",
                               "Data/Library/Application Support/QQ")
            mk(os.path.join(qqc, "nt_qq_custom_9/nt_data/Pic"))
            mk(os.path.join(qqc, "nt_qq_custom_9/nt_db"))
            roots = {r["key"]: r for r in m.roots()}
            self.assertIn("wechat-machine2", roots)
            self.assertIn("wechat-x-com-example-wechat-clone", roots)
            self.assertNotIn("wechat-x-com-tencent-xinWeChat-WeChatFileProviderExtension", roots)
            self.assertIn("qq-work", roots)
            self.assertIn("qq-x-com-example-qq-clone", roots)
            # 账号按目录结构发现：新 wxid、自定义账号都在；内部目录不在
            wx2_accs = m.user_dirs(roots["wechat-machine2"])
            self.assertEqual(wx2_accs, ["wxid_brandnew_777"])
            wxc_accs = m.user_dirs(roots["wechat-x-com-example-wechat-clone"])
            self.assertEqual(wxc_accs, ["custom_account_42"])
            self.assertEqual(m.user_dirs(roots["qq-work"]), ["nt_qq_newwork_123"])
            self.assertEqual(m.user_dirs(roots["qq-x-com-example-qq-clone"]), ["nt_qq_custom_9"])
            # 全部字段自包含：bundle 为真实容器名，挂载点派生自数据根
            self.assertEqual(roots["wechat-x-com-example-wechat-clone"]["bundle"],
                             "com.example.wechat.clone")
            self.assertTrue(roots["wechat-x-com-example-wechat-clone"]["mount"].endswith(".wx_ramdisk"))
            # 无本机旧账号/旧路径参与
            for r in roots.values():
                self.assertNotIn("tang", r["key"])
                self.assertNotIn("zhq", r["key"])
        finally:
            m.HOME = old_home
            for k, v in bak.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            shutil.rmtree(tmp, ignore_errors=True)

    def test_c42_disabled_dangling_link_healed_to_physical(self):
        """C42：设置已关闭的子目录即使残留 .wx_ramdisk 悬空软链，卸载/自愈也必须还原真实物理目录。"""
        m, r = self.m, self.root
        rel = self.user + "/cache/2026-12/Message"
        src = os.path.join(r["data_root"], rel)
        os.makedirs(os.path.dirname(src), exist_ok=True)
        os.symlink(m.rel_symlink(rel), src)  # 指向未挂载 .wx_ramdisk 的悬空托管链
        with open(m.SUB_STATE, "w", encoding="utf-8") as f:
            f.write("%s:%s\n" % (r["key"], rel))
        self.assertFalse(os.path.exists(src))
        self.assertIn(src, m.dangling_links(r))
        self.assertEqual(m.heal_dangling_links(r), 1)
        self.assertFalse(os.path.islink(src))
        self.assertTrue(os.path.isdir(src))
        self.assertEqual(m.dangling_links(r), [])
        # 再次自愈幂等
        self.assertEqual(m.heal_dangling_links(r), 0)

    def test_c43_restore_disabled_targets_from_ram_without_loss(self):
        """C43：关闭已迁入内存盘的子目录→未运行时还原为物理真实目录，内容不丢、内存盘副本释放。"""
        m, r = self.m, self.root
        rel = self.user + "/cache/2026-12/Message"
        src = os.path.join(r["data_root"], rel)
        ram = m.ram_of(r, rel)
        os.makedirs(ram, exist_ok=True)
        with open(os.path.join(ram, "keep.dat"), "wb") as f:
            f.write(b"KEEP-DATA")
        os.makedirs(os.path.dirname(src), exist_ok=True)
        os.symlink(m.rel_symlink(rel), src)
        with open(m.SUB_STATE, "w", encoding="utf-8") as f:
            f.write("%s:%s\n" % (r["key"], rel))
        m.identity_running = lambda rr: False
        self.assertEqual(m.restore_disabled_targets(r), 1)
        self.assertFalse(os.path.islink(src))
        self.assertTrue(os.path.isdir(src))
        with open(os.path.join(src, "keep.dat"), "rb") as f:
            self.assertEqual(f.read(), b"KEEP-DATA")
        self.assertFalse(os.path.exists(ram), "还原物理目录后需清理内存盘副本")
        self.assertEqual(m.dangling_links(r), [])

    def test_c44_premount_idle_root_memory_aware_budget(self):
        """C44：未运行分身也按内存门控预热挂载；内存压力/预算不足时跳过并保持挂起。"""
        m, r = self.m, self.root
        r["key"] = "wechat-idle-standby"
        m.roots = lambda: [r]
        m.mounted = lambda mp: False
        m.SOCIAL_PREMOUNT = True
        m._SOCIAL_SUSPENDED.clear()
        restored = []
        m.restore_root = lambda rr: (restored.append(rr["key"]), True)[1]
        # 正常内存：挂起态也会被恢复，按最小容量预热
        m.suspend_key(r["key"])
        m._growth_gate = lambda delta: (True, {"reason": ""})
        res = m.premount_roots(apply=True, budget_mib=64)
        self.assertEqual(restored, ["wechat-idle-standby"])
        self.assertTrue(res[0]["mounted"])
        self.assertEqual(res[0]["mib"], 1)
        self.assertNotIn(r["key"], m._SOCIAL_SUSPENDED)
        # 内存压力：跳过且不得清除挂起
        restored.clear()
        m._SOCIAL_SUSPENDED.clear()
        m.suspend_key(r["key"])
        m._growth_gate = lambda delta: (False, {"reason": "可用内存偏低"})
        res2 = m.premount_roots(apply=True, budget_mib=64)
        self.assertEqual(restored, [])
        self.assertFalse(res2[0]["mounted"])
        self.assertIn("memory pressure", res2[0]["reason"])
        self.assertIn(r["key"], m._SOCIAL_SUSPENDED)
        # 预算不足：跳过，不触碰挂起态
        m._growth_gate = lambda delta: (True, {"reason": ""})
        res3 = m.premount_roots(apply=True, budget_mib=0)
        self.assertEqual(restored, [])
        self.assertEqual(res3[0]["reason"], "premount budget")
        self.assertIn(r["key"], m._SOCIAL_SUSPENDED)

    def test_c45_prune_stale_suspended_and_no_real_state_pollution(self):
        """C45：未知挂起键自动清理；测试隔离路径不与真实运行态互相覆盖。"""
        m = self.m
        m.SUSPENDED_PATH = os.path.join(self.tmp.name, "susp.json")
        m._SOCIAL_SUSPENDED.clear()
        m.suspend_key("wechat-ghost-legacy")
        m.suspend_key("wechat-keep")
        stale = m.prune_suspended({"wechat-keep"})
        self.assertEqual(stale, ["wechat-ghost-legacy"])
        self.assertEqual(sorted(m._SOCIAL_SUSPENDED), ["wechat-keep"])
        with open(m.SUSPENDED_PATH, encoding="utf-8") as f:
            self.assertEqual(json.load(f), ["wechat-keep"])
        self.assertNotEqual(os.path.realpath(m.SUSPENDED_PATH),
                            os.path.realpath(os.path.join(os.path.expanduser("~"),
                                                          "Library/Application Support/RAMCacheManager/日志/social_suspended.json")))


    def test_c46_learn_quota_never_inflates_above_real_usage(self):
        """C46：学习配额 grow 不得凭写热度把 2MiB 卷推回 64MiB；shrink 不得低于真实占用。"""
        m, r = self.m, self.root
        m.mounted = lambda mp: True
        m.mounted_stats = lambda mp: (2.0, 1.0)
        m.learned_quota = lambda rr: (64, "grow")
        item = [x for x in m.rebalance(apply=False) if x["key"] == r["key"]][0]
        self.assertEqual(item["target_mib"], 2)
        self.assertEqual(item["grow_mib"], 0)
        m.learned_quota = lambda rr: (1, "shrink")
        item2 = [x for x in m.rebalance(apply=False) if x["key"] == r["key"]][0]
        self.assertEqual(item2["target_mib"], 2, "缩容配额不得小于真实占用 + 护栏")
        m.learned_quota = lambda rr: (0, "keep")
        item3 = [x for x in m.rebalance(apply=False) if x["key"] == r["key"]][0]
        self.assertEqual(item3["target_mib"], 2)

    def test_c63_active_floor_prevents_1mib_full_volume_on_image_send(self):
        """C63：活跃保底自适应（不固定 48MiB）：按占用+历史 p90/peak 给空间，空闲可缩回。"""
        m, r = self.m, self.root
        m._ACTIVE_SEEN_AT.clear()
        m.mounted = lambda mp: True
        m.mounted_stats = lambda mp: (1, 0)
        m.learned_quota = lambda rr: (0, "keep")
        with mock.patch.object(m, "_learned_social_stats", lambda rr: {}):
            with mock.patch.object(m, "identity_running", lambda rr: True):
                # 无历史样本、占用 0MiB：只保底最小活跃容量，不向系统索取 48MiB
                self.assertEqual(m.active_floor_mib(r), min(m.SOCIAL_ACTIVE_MIN_MIB, int(r["mib"])))
                self.assertLess(m.active_floor_mib(r), min(48, int(r["mib"])))
                self.assertGreaterEqual(m.target_mib(r), min(m.SOCIAL_ACTIVE_MIN_MIB, int(r["mib"])))
                item = [x for x in m.rebalance(apply=False) if x["key"] == r["key"]][0]
                self.assertLess(item["target_mib"], min(48, int(r["mib"])))
                m.learned_quota = lambda rr: (1, "shrink")
                item2 = [x for x in m.rebalance(apply=False) if x["key"] == r["key"]][0]
                self.assertGreaterEqual(item2["target_mib"], min(m.SOCIAL_ACTIVE_MIN_MIB, int(r["mib"])))
            # 有历史高水位样本：按 p90/peak 自适应抬升，足以承接过去峰值突发
            with mock.patch.object(m, "_learned_social_stats",
                                   lambda rr: {"samples": 100, "p90": 40.0, "peak": 50.0}):
                with mock.patch.object(m, "identity_running", lambda rr: True):
                    self.assertGreaterEqual(m.active_floor_mib(r), 48)
                    self.assertGreaterEqual(m.target_mib(r), 48)
        m._ACTIVE_SEEN_AT.clear()
        with mock.patch.object(m, "_learned_social_stats", lambda rr: {}), \
             mock.patch.object(m, "identity_running", lambda rr: False):
            m._ACTIVE_SEEN_AT[r["key"]] = time.time() - m.SOCIAL_ACTIVE_RECENT_SEC - 10
            self.assertEqual(m.active_floor_mib(r), 0)
            self.assertEqual(m.target_mib(r), 1)
            self.assertEqual(m.right_size_mib(0, 128, floor_mib=16), 16)
            self.assertEqual(m.right_size_mib(20, 192, active=True), 30)

    def test_c64_offline_resize_blocked_when_live_refs_unknown_or_active(self):
        """C64：离线缩容在活跃引用或 lsof 不可用时必须跳过，不得卸载/回退软链。"""
        m, r = self.m, self.root
        m.mounted = lambda mp: True
        m.mounted_stats = lambda mp: (32, 1)
        m.learned_quota = lambda rr: (1, "shrink")
        m._ACTIVE_SEEN_AT.clear()
        with mock.patch.object(m, "identity_running", lambda rr: False):
            m._ACTIVE_SEEN_AT[r["key"]] = 0
            for refs in (2, None):
                m.live_open_refs = lambda mp, v=refs: (v, {"123"} if v else set())
                with mock.patch.object(m, "unmount_root", side_effect=AssertionError("must not unmount")):
                    item = [x for x in m.rebalance(apply=True) if x["key"] == r["key"]][0]
                    self.assertFalse(item["applied"], item)
                    self.assertIn("live refs", item["error"])
                    ok, why = m._shrink_idle_root(r, 1)
                    self.assertFalse(ok, why)
                    self.assertIn("live refs", why)

    def test_c65_fallback_links_restored_after_remount(self):
        """C65：卸载回退的托管软链在重挂后按清单精确恢复，杜绝嵌套链丢失导致内存盘空挂。"""
        m, r = self.m, self.root
        rel = self.user + "/msg/attach"
        src = m.resolve_target(r, rel)
        ram = m.ram_of(r, rel)
        back = m.backing_of(r, rel)
        if os.path.islink(ram):
            os.unlink(ram)
        if os.path.islink(src):
            os.unlink(src)
        elif os.path.isdir(src):
            shutil.rmtree(src, ignore_errors=True)
        os.makedirs(ram, exist_ok=True)
        os.makedirs(back, exist_ok=True)
        os.makedirs(os.path.dirname(src), exist_ok=True)
        os.symlink(os.path.relpath(ram, os.path.dirname(src)), src)
        m._LAST_FALLBACK_LINKS.clear()
        # 卸载态：内存盘子目录消失，托管链变悬空
        shutil.rmtree(ram, ignore_errors=True)
        with mock.patch.object(m, "mounted", lambda mp: False), \
             mock.patch.object(m, "plan_targets", lambda rr: [(rel, "media")]), \
             mock.patch.object(m, "_discover_managed_links",
                               lambda rr: [(rel, src, back, ram, os.readlink(src))]):
            self.assertGreaterEqual(m.heal_dangling_links(r), 1)
        self.assertEqual(os.path.realpath(src), os.path.realpath(back))
        self.assertIn(src, m._LAST_FALLBACK_LINKS.get(r["key"], {}))
        with mock.patch.object(m, "mounted", lambda mp: True):
            self.assertEqual(m._restore_fallback_links(r), 1)
        self.assertEqual(os.path.realpath(src), os.path.realpath(ram))
        self.assertEqual(m.dangling_links(r), [])

    def test_c66_byte_level_free_prevents_stuck_1mib_social_volume(self):
        """C66：HFS+ 1MiB 卷元数据占满导致字节级可用 <512KiB 时自动升到 2MiB，避免红条满却不扩容。"""
        m, r = self.m, self.root
        m.mounted = lambda mp: True
        m.mounted_stats = lambda mp: (1, 0)
        m._ACTIVE_SEEN_AT.clear()
        with mock.patch.object(m, "identity_running", lambda rr: False):
            m._ACTIVE_SEEN_AT[r["key"]] = 0
            class LowFree:
                f_blocks = 256  # 1 MiB
                f_bavail = 50   # 50 * 4096 = 200 KiB < 512 KiB
                f_frsize = 4096
            with mock.patch("os.statvfs", lambda p: LowFree()):
                self.assertGreaterEqual(m.target_mib(r), 2)
            class AmpleFree:
                f_blocks = 256
                f_bavail = 225  # 225 * 4096 = 900 KiB > 512 KiB
                f_frsize = 4096
            with mock.patch("os.statvfs", lambda p: AmpleFree()):
                self.assertEqual(m.target_mib(r), 1)

    def test_c67_lsof_no_matches_is_zero_refs_not_unavailable(self):
        """C67：lsof 无匹配 fd（rc=1、无 stderr）应判 0 引用，不得误判检测不可用挡住扩容/缩容。"""
        m, r = self.m, self.root
        mp = r["mount"]
        with mock.patch.object(m, "_shared_lsof", return_value=None):
            with mock.patch.object(m, "_run", lambda argv, timeout=20: (1, "", "")):
                self.assertEqual(m.live_open_refs(mp), (0, set()))
            with mock.patch.object(m, "_run", lambda argv, timeout=20: (1, "", "denied")):
                self.assertIsNone(m.live_open_refs(mp)[0])
            with mock.patch.object(m, "_run", lambda argv, timeout=20: (2, "", "")):
                self.assertIsNone(m.live_open_refs(mp)[0])

    def test_c67b_shared_lsof_snapshot_reused(self):
        """C67b：共享 lsof 快照路径正确返回常规文件引用数与 pid 集合。"""
        m, r = self.m, self.root
        mp = r["mount"]
        class FakeLsof:
            @staticmethod
            def reg_refs_under(root):
                return (3, {"11", "22"})
        with mock.patch.object(m, "_shared_lsof", return_value=FakeLsof):
            self.assertEqual(m.live_open_refs(mp), (3, {"11", "22"}))

    def test_c68_rebalance_applies_byte_free_floor(self):
        """C68：rebalance 必须共用字节级可用护栏，不能只靠 target_mib 导致满卷永不扩容。"""
        m, r = self.m, self.root
        m.mounted = lambda mp: True
        m.mounted_stats = lambda mp: (1, 0)
        m._ACTIVE_SEEN_AT.clear()
        with mock.patch.object(m, "identity_running", lambda rr: False):
            m._ACTIVE_SEEN_AT[r["key"]] = 0
            class LowFree:
                f_blocks = 256
                f_bavail = 50
                f_frsize = 4096
            with mock.patch("os.statvfs", lambda p: LowFree()):
                item = [x for x in m.rebalance(apply=False) if x["key"] == r["key"]][0]
                self.assertGreaterEqual(item["target_mib"], 2)

    def test_c69_mounted_red_pressure_grows_one_tier(self):
        """C69：已挂载卷可用比例 <12%（UI 红条）时至少扩一档，修复 23/24MiB 95% 仍不扩。"""
        m, r = self.m, self.root
        m.mounted = lambda mp: True
        m.mounted_stats = lambda mp: (24, 23)
        m._ACTIVE_SEEN_AT.clear()
        with mock.patch.object(m, "identity_running", lambda rr: False):
            m._ACTIVE_SEEN_AT[r["key"]] = 0
            class St:
                f_blocks = 24 * 256
                f_bavail = int(1.3 * 256)
                f_frsize = 4096
            with mock.patch("os.statvfs", lambda p: St()):
                self.assertGreaterEqual(m.mounted_pressure_floor_mib(r), 26)
                item = [x for x in m.rebalance(apply=False) if x["key"] == r["key"]][0]
                self.assertGreaterEqual(item["target_mib"], 26)

    def test_c70_active_window_persists_across_daemon_restart(self):
        """C70：活跃窗口落盘持久化，守护重启/退出短宽限保 12MiB（不长期预占 48MiB），超窗归零。"""
        m, r = self.m, self.root
        m.STATE = os.path.join(self.tmp.name, "social.state")
        m._ACTIVE_SEEN_AT.clear()
        m._ACTIVE_FLUSH_AT = 0
        with mock.patch.object(m, "identity_running", lambda rr: True):
            self.assertGreaterEqual(m.active_floor_mib(r), 48)
        m._ACTIVE_SEEN_AT.clear()
        with mock.patch.object(m, "identity_running", lambda rr: False):
            self.assertEqual(m.active_floor_mib(r), min(m.SOCIAL_EXIT_GRACE_FLOOR_MIB, int(r["mib"])))
            m._ACTIVE_SEEN_AT[r["key"]] = time.time() - m.SOCIAL_ACTIVE_RECENT_SEC - 10
            self.assertEqual(m.active_floor_mib(r), 0)

    def test_self_log_bounded_rotation_two_instances(self):
        """自身运行日志有界截断：两个阈值边界逐点覆盖，未超不动、超限保留尾部。"""
        m = load_mod()
        m.LOG = os.path.join(tempfile.mkdtemp(prefix="wb-social-log-"), "self.log")
        m.SELF_LOG_MAX_BYTES = 100
        m.SELF_LOG_KEEP_BYTES = 40
        with open(m.LOG, "wb") as f:
            f.write(b"OLD" * 10)
        self.assertFalse(m.rotate_self_log()["rotated"])
        self.assertEqual(os.path.getsize(m.LOG), 30)
        with open(m.LOG, "wb") as f:
            f.write(b"0123456789" * 10)
        r = m.rotate_self_log()
        self.assertTrue(r["rotated"])
        self.assertEqual(r["kept_bytes"], 40)
        self.assertEqual(open(m.LOG, "rb").read(), b"0123456789" * 4)

        # UTF-8 多行边界：截断不得落在中文字符中间，且保留完整尾部行
        m.SELF_LOG_MAX_BYTES = 200
        m.SELF_LOG_KEEP_BYTES = 179
        lines = ["第一行中文日志内容" * 3, "第二行中文日志内容" * 3, "第三行中文日志内容" * 3]
        with open(m.LOG, "wb") as f:
            f.write(("\n".join(lines) + "\n").encode("utf-8"))
        r2 = m.rotate_self_log()
        self.assertTrue(r2["rotated"])
        left = open(m.LOG, "rb").read().decode("utf-8")
        self.assertEqual(left, "\n".join(lines[1:]) + "\n", left)


    def test_c71_proactive_burst_headroom_on_active_volume(self):
        """C71：活跃身份按占用+历史水位主动定容（30%/8MiB 突发余量），避免卷被写入突发撑满。"""
        m, r = self.m, self.root
        m._ACTIVE_SEEN_AT.clear()
        m.mounted = lambda mp: True
        m.learned_quota = lambda rr: (0, "keep")
        # 活跃身份 used=11MiB 无历史：目标 >= 11+8=19MiB（自适应，不再固定 48MiB）
        m.mounted_stats = lambda mp: (16, 11)
        with mock.patch.object(m, "_learned_social_stats", lambda rr: {}), \
             mock.patch.object(m, "identity_running", lambda rr: True):
            item = [x for x in m.rebalance(apply=False) if x["key"] == r["key"]][0]
            self.assertGreaterEqual(item["target_mib"], 19)
            self.assertLess(item["target_mib"], 48)
            self.assertGreaterEqual(m.right_size_mib(40, 256, floor_mib=48), 60)
            self.assertEqual(m.right_size_mib(40, 256, active=True), 60)
            # 空闲身份仍紧贴 5%+1MiB，不预占物理内存
            self.assertEqual(m.right_size_mib(20, 192), 22)
        # 高水位字节护栏：余量 20% 时已触发提前扩容（旧阈值 12%）
        cur, used = 16, 13
        class St:
            f_blocks = 16 * 256
            f_bavail = int(3.2 * 256)
            f_frsize = 4096
        m.mounted_stats = lambda mp: (cur, used)
        with mock.patch.object(m, "identity_running", lambda rr: True), mock.patch("os.statvfs", lambda p: St()):
            self.assertGreaterEqual(m.mounted_pressure_floor_mib(r), used + m.ACTIVE_HEADROOM_MIN_MIB)
        # 空闲身份按紧贴余量，不预占突发缓冲
        with mock.patch.object(m, "identity_running", lambda rr: False), mock.patch("os.statvfs", lambda p: St()):
            self.assertLess(m.mounted_pressure_floor_mib(r), used + m.ACTIVE_HEADROOM_MIN_MIB)


    def test_c72_dynamic_exit_grace_releases_idle_ram(self):
        """C72：活跃保底按占用自适应（不固定 48MiB）；退出宽限 12MiB；超窗归零紧贴定容。"""
        m, r = self.m, self.root
        m._ACTIVE_SEEN_AT.clear()
        m.mounted = lambda mp: True
        m.mounted_stats = lambda mp: (1, 1)
        m.learned_quota = lambda rr: (0, "keep")
        with mock.patch.object(m, "_learned_social_stats", lambda rr: {}), \
             mock.patch.object(m, "identity_running", lambda rr: True):
            self.assertEqual(m.active_floor_mib(r), min(m.SOCIAL_ACTIVE_MIN_MIB, int(r["mib"])))
            self.assertEqual(m.target_mib(r, used_mib=1), min(m.SOCIAL_ACTIVE_MIN_MIB, int(r["mib"])))
        # 退出宽限期内只保 12MiB，不长期占 48MiB
        m._ACTIVE_SEEN_AT.clear()
        with mock.patch.object(m, "_learned_social_stats", lambda rr: {}), \
             mock.patch.object(m, "identity_running", lambda rr: False):
            m._ACTIVE_SEEN_AT[r["key"]] = time.time() - 60
            self.assertEqual(m.active_floor_mib(r), min(12, int(r["mib"])))
            self.assertLessEqual(m.target_mib(r, used_mib=1), 12)
            # 5min 后归零，目标 2MiB
            m._ACTIVE_SEEN_AT[r["key"]] = time.time() - m.SOCIAL_ACTIVE_RECENT_SEC - 10
            self.assertEqual(m.active_floor_mib(r), 0)
            self.assertLessEqual(m.target_mib(r, used_mib=1), 2)


    def test_c73_target_mib_ignores_large_archived_media(self):
        """C73：历史归档 media 留在 SSD 不逼着内存卷按全量体积预占（防 48MiB 空占）。"""
        m, r = self.m, self.root
        m._ACTIVE_SEEN_AT.clear()
        m.mounted = lambda mp: True
        m.mounted_stats = lambda mp: (48, 2)
        m.plan_targets = lambda rr: [("u/msg/attach", "media")]
        m.backing_of = lambda rr, rel: "/tmp/backing-" + rel
        m.dir_size = lambda p: 31 * 1048576
        with mock.patch.object(m, "_learned_social_stats",
                               lambda rr: {"samples": 288, "p90": 7.2, "peak": 9.98}), \
             mock.patch.object(m, "identity_running", lambda rr: True):
            t = m.target_mib(r)
        self.assertGreaterEqual(t, 12)
        self.assertLessEqual(t, 24, "归档 media 不应把活跃卷推回 48MiB")
        # 无历史样本时也不因 31MiB 归档 media 预占 32MiB 以上
        with mock.patch.object(m, "_learned_social_stats", lambda rr: {}), \
             mock.patch.object(m, "identity_running", lambda rr: True):
            t2 = m.target_mib(r)
        self.assertLessEqual(t2, 24)

    def test_c74_adaptive_sizing_no_large_oscillation(self):
        """C74：高用量身份 active/idle 目标差小于防抖门限，不因退出/启动反复 48↔1 换卷。"""
        m, r = self.m, self.root
        m._ACTIVE_SEEN_AT.clear()
        m.mounted = lambda mp: True
        m.learned_quota = lambda rr: (0, "keep")
        m.mounted_stats = lambda mp: (48, 37)
        with mock.patch.object(m, "_learned_social_stats",
                               lambda rr: {"samples": 288, "p90": 44.05, "peak": 48.8}), \
             mock.patch.object(m, "identity_running", lambda rr: True):
            t_act = [x for x in m.rebalance(apply=False) if x["key"] == r["key"]][0]["target_mib"]
        m._ACTIVE_SEEN_AT[r["key"]] = time.time() - m.SOCIAL_ACTIVE_RECENT_SEC - 10
        with mock.patch.object(m, "_learned_social_stats",
                               lambda rr: {"samples": 288, "p90": 44.05, "peak": 48.8}), \
             mock.patch.object(m, "identity_running", lambda rr: False):
            t_idle = [x for x in m.rebalance(apply=False) if x["key"] == r["key"]][0]["target_mib"]
        self.assertGreaterEqual(t_act, t_idle)
        self.assertLess(t_act - t_idle, 8,
                        "active/idle 目标差必须小于生产防抖门限，避免挂载/卸载振荡")
        self.assertGreaterEqual(t_idle, 48, "高水位历史保留足够容量")


class TestDemoteDanglingHeal(unittest.TestCase):
    """下沉软链自愈：仅清 .wb_disk_cache 断链，有效链与非托管链不动。"""

    @classmethod
    def setUpClass(cls):
        cls.m = load_mod("wb_ram_social_demote_test")

    def test_s73_heal_demote_dangling_links_selective(self):
        m = self.m
        tmp = tempfile.mkdtemp(prefix="wb-demote-heal-")
        try:
            ram = os.path.join(tmp, "mp")
            disk = os.path.join(tmp, ".wb_disk_cache")
            os.makedirs(os.path.join(ram, "Pic", "2026-12", "Thumb"))
            os.makedirs(os.path.join(disk, "Pic", "2026-12", "Thumb"))
            thumb_ram = os.path.join(ram, "Pic", "2026-12", "Thumb")
            thumb_disk = os.path.join(disk, "Pic", "2026-12", "Thumb")
            with open(os.path.join(thumb_disk, "ok.jpg"), "wb") as f:
                f.write(b"JPG")
            os.symlink(os.path.join(thumb_disk, "ok.jpg"), os.path.join(thumb_ram, "ok.jpg"))
            os.symlink(os.path.join(thumb_disk, "gone.jpg"), os.path.join(thumb_ram, "gone.jpg"))
            os.symlink(os.path.join(tmp, "other_missing.jpg"), os.path.join(thumb_ram, "other.jpg"))
            with open(os.path.join(thumb_ram, "plain.jpg"), "wb") as f:
                f.write(b"RAW")
            r = {"key": "qq", "mount": ram}
            with mock.patch.object(m, "mounted", return_value=True):
                fixed = m.heal_demote_dangling_links(r)
            self.assertEqual(fixed, 1)
            self.assertFalse(os.path.lexists(os.path.join(thumb_ram, "gone.jpg")))
            self.assertTrue(os.path.islink(os.path.join(thumb_ram, "ok.jpg")))
            self.assertTrue(os.path.islink(os.path.join(thumb_ram, "other.jpg")))
            self.assertTrue(os.path.isfile(os.path.join(thumb_ram, "plain.jpg")))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_s74_heal_demote_dangling_links_unmounted_noop(self):
        m = self.m
        tmp = tempfile.mkdtemp(prefix="wb-demote-unmounted-")
        try:
            mp = os.path.join(tmp, "mp")
            os.makedirs(mp)
            os.symlink(os.path.join(tmp, ".wb_disk_cache", "gone.jpg"), os.path.join(mp, "gone.jpg"))
            with mock.patch.object(m, "mounted", return_value=False):
                self.assertEqual(m.heal_demote_dangling_links({"key": "qq", "mount": mp}), 0)
            self.assertTrue(os.path.islink(os.path.join(mp, "gone.jpg")))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_s77_heal_container_demote_links_restores_and_cleans(self):
        """容器真实目录遗留下沉链：有效链搬回真实文件、断链删除、缓存残留回收。"""
        m = self.m
        tmp = tempfile.mkdtemp(prefix="wb-container-demote-")
        try:
            container = os.path.join(tmp, "QQ")
            avatar = os.path.join(container, "nt_qq_x", "nt_data", "avatar")
            cache = os.path.join(container, ".wb_disk_cache", "nt_qq_x", "nt_data", "avatar")
            mount = os.path.join(tmp, "mp")
            os.makedirs(avatar)
            os.makedirs(cache)
            os.makedirs(os.path.join(mount, "Pic"))
            # 有效链：目标存在 -> 应搬回真实文件
            ok_tgt = os.path.join(cache, "s_ok")
            with open(ok_tgt, "wb") as f:
                f.write(b"AVATAR-OK")
            os.symlink(ok_tgt, os.path.join(avatar, "s_ok"))
            # 断链：目标缺失 -> 应删除
            os.symlink(os.path.join(cache, "s_gone"), os.path.join(avatar, "s_gone"))
            # 真实文件与非托管链不动
            with open(os.path.join(avatar, "s_real"), "wb") as f:
                f.write(b"REAL")
            os.symlink(os.path.join(tmp, "other_missing"), os.path.join(avatar, "other"))
            # 无引用旧缓存文件 -> 回收
            stale = os.path.join(cache, "s_stale")
            with open(stale, "wb") as f:
                f.write(b"STALE" * 100)
            old = time.time() - 3600
            os.utime(stale, (old, old))
            # 挂载卷内有效下沉链（现行机制）引用的目标必须保留
            mount_tgt = os.path.join(cache, "s_mount")
            with open(mount_tgt, "wb") as f:
                f.write(b"MOUNT-OK")
            os.utime(mount_tgt, (old, old))
            os.symlink(mount_tgt, os.path.join(mount, "Pic", "s_mount"))
            r = {"key": "qq", "data_root": container, "mount": mount}
            with mock.patch.object(m, "mounted", return_value=True):
                res = m.heal_container_demote_links(r)
            self.assertEqual(res["restored"], 1)
            self.assertEqual(res["removed"], 1)
            self.assertGreaterEqual(res["freed"], 500)
            ok_p = os.path.join(avatar, "s_ok")
            self.assertFalse(os.path.islink(ok_p))
            self.assertEqual(open(ok_p, "rb").read(), b"AVATAR-OK")
            self.assertFalse(os.path.lexists(os.path.join(avatar, "s_gone")))
            self.assertEqual(open(os.path.join(avatar, "s_real"), "rb").read(), b"REAL")
            self.assertTrue(os.path.islink(os.path.join(avatar, "other")))
            self.assertFalse(os.path.exists(stale))
            self.assertTrue(os.path.islink(os.path.join(mount, "Pic", "s_mount")))
            self.assertTrue(os.path.isfile(mount_tgt))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_s78_heal_container_demote_links_idempotent(self):
        m = self.m
        tmp = tempfile.mkdtemp(prefix="wb-container-demote2-")
        try:
            container = os.path.join(tmp, "QQ")
            avatar = os.path.join(container, "nt_data", "avatar")
            os.makedirs(avatar)
            os.makedirs(os.path.join(container, ".wb_disk_cache"))
            os.symlink(os.path.join(container, ".wb_disk_cache", "missing"),
                       os.path.join(avatar, "s_x"))
            r = {"key": "qq", "data_root": container, "mount": os.path.join(tmp, "mp")}
            with mock.patch.object(m, "mounted", return_value=False):
                res = m.heal_container_demote_links(r)
            self.assertEqual(res["removed"], 1)
            with mock.patch.object(m, "mounted", return_value=False):
                res2 = m.heal_container_demote_links(r)
            self.assertEqual(res2["removed"], 0)
            self.assertEqual(res2["restored"], 0)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestCopyToRam(unittest.TestCase):
    """显存卷 NFS 回灌改用 cp -R；普通内存盘沿用 rsync -a。"""

    @classmethod
    def setUpClass(cls):
        cls.m = load_mod("wb_ram_social_copy_test")

    def test_s75_nfs_target_uses_cp_r_content_identical(self):
        m = self.m
        tmp = tempfile.mkdtemp(prefix="wb-copy-nfs-")
        try:
            src = os.path.join(tmp, "back")
            vram = os.path.join(tmp, "RAMCacheVRAM", "_social", "qq", "Pic")
            os.makedirs(os.path.join(src, "2026-12", "Thumb"))
            for i in range(20):
                with open(os.path.join(src, "2026-12", "Thumb", "f%02d.jpg" % i), "wb") as f:
                    f.write(("IMG%02d" % i).encode() * 16)
            old = m.SOCIAL_VRAM_ROOT
            m.SOCIAL_VRAM_ROOT = os.path.join(tmp, "RAMCacheVRAM")
            try:
                rc, _, err = m._copy_to_ram(src, vram)
            finally:
                m.SOCIAL_VRAM_ROOT = old
            self.assertEqual(rc, 0, err)
            for i in range(20):
                a = open(os.path.join(src, "2026-12", "Thumb", "f%02d.jpg" % i), "rb").read()
                b = open(os.path.join(vram, "2026-12", "Thumb", "f%02d.jpg" % i), "rb").read()
                self.assertEqual(a, b)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_s76_plain_target_uses_rsync(self):
        m = self.m
        tmp = tempfile.mkdtemp(prefix="wb-copy-plain-")
        try:
            src = os.path.join(tmp, "back")
            dst = os.path.join(tmp, "ram")
            os.makedirs(src)
            with open(os.path.join(src, "a.txt"), "wb") as f:
                f.write(b"hello")
            rc, _, err = m._copy_to_ram(src, dst)
            self.assertEqual(rc, 0, err)
            self.assertEqual(open(os.path.join(dst, "a.txt"), "rb").read(), b"hello")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestResizeLoadGuard(unittest.TestCase):
    """K01..K03：动态扩缩容卡顿防护（高负载跳过 / 刚调容稳定期 / 单轮一次）。"""

    def setUp(self):
        self.m = load_mod("wb_ram_social_guard")
        self.root = {"key": "wechat-k", "mount": "/tmp/wb_fake_mnt_k", "mib": 48}
        self.p = mock.patch.object(self.m, "roots", return_value=[self.root])
        self.p.start()
        self.addCleanup(self.p.stop)
        p2 = mock.patch.object(self.m, "mounted", return_value=True)
        p2.start()
        self.addCleanup(p2.stop)

    def test_k01_high_load_skips_rebalance(self):
        with mock.patch.object(self.m, "_resize_load_ok", return_value=False), \
             mock.patch.object(self.m, "mounted_stats", side_effect=AssertionError("不应读取卷")):
            out = self.m.rebalance(apply=True)
        self.assertEqual(out, [])

    def test_k02_settle_blocks_rebalance_after_live_resize(self):
        self.m.SOCIAL_RESIZE_SETTLE_SEC = 1800.0
        self.m._LIVE_RESIZE_AT[self.root["key"]] = time.time()
        with mock.patch.object(self.m, "_resize_load_ok", return_value=True):
            out = self.m.rebalance(apply=True)
        self.assertEqual(out, [])

    def test_k03_single_resize_per_round_and_idle_guard(self):
        src = read("Engine/.ram_social.py")
        self.assertIn("_resize_load_ok()", src)
        self.assertIn("SOCIAL_RESIZE_SETTLE_SEC", src.split("def rebalance(")[1])
        self.assertIn("单轮最多一次调容", src)
        self.assertNotIn("单轮最多一次离线换卷", src)
        # 空闲缩容入口同样受负载门控
        with mock.patch.object(self.m, "mounted_stats", return_value=(48, 1)), \
             mock.patch.object(self.m, "active_floor_mib", return_value=0), \
             mock.patch.object(self.m, "mounted_pressure_floor_mib", return_value=0), \
             mock.patch.object(self.m, "_resize_load_ok", return_value=False):
            ok, why = self.m._shrink_idle_root(self.root, 12)
        self.assertFalse(ok)
        self.assertIn("load", why)

    def test_k04_resize_cooldown_persists_across_process_restart(self):
        """K04：调容时间戳落盘，进程重启/另一守护读取后仍生效（防止跨进程反复换卷）。"""
        m = self.m
        tmp = tempfile.mkdtemp(prefix="wb_soc_rs_")
        self.addCleanup(shutil.rmtree, tmp, True)
        with mock.patch.object(m, "STATE", os.path.join(tmp, "ram_social.state")):
            m._LIVE_RESIZE_AT.clear()
            m._LAST_ANY_RESIZE[0] = 0.0
            m._RESIZE_STATE_CACHE["data"] = None
            m._RESIZE_STATE_CACHE["ts"] = 0
            m._LIVE_RESIZE_AT["wechat-k"] = 1777000000.0
            m._LAST_ANY_RESIZE[0] = 1777000123.0
            m._resize_state_save()
            self.assertTrue(os.path.isfile(os.path.join(tmp, "social_resize_state.json")))
            # 模拟新进程：内存态清空，仅靠磁盘状态
            m._LIVE_RESIZE_AT.clear()
            m._LAST_ANY_RESIZE[0] = 0.0
            m._RESIZE_STATE_CACHE["data"] = None
            m._RESIZE_STATE_CACHE["ts"] = 0
            self.assertEqual(m._live_resize_at("wechat-k"), 1777000000.0)
            self.assertEqual(m._live_resize_at("other"), 0.0)
            self.assertEqual(m._last_any_resize_at(), 1777000123.0)
            # 内存值更新时取 max，不被旧磁盘值回退
            m._LIVE_RESIZE_AT["wechat-k"] = 1777000999.0
            self.assertEqual(m._live_resize_at("wechat-k"), 1777000999.0)


class LegacyBackingAndVramLinkTests(unittest.TestCase):
    """X1–X2：旧 backing 链恢复与显存层托管链隔离（不得回灌/回写/还原物理目录）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = self.tmp.name
        m = load_mod("wb_social_x_%d" % int(time.time() * 1e6))
        self.m = m
        m.HOME = base
        m.BACK_ROOT = os.path.join(base, "backing")
        m.STATE = os.path.join(base, "state.json")
        m.LOG = os.path.join(base, "social.log")
        m.SUSPENDED_PATH = os.path.join(base, "social_suspended.json")
        m.SUB_STATE = os.path.join(base, "social_subfolders.disabled")
        m.ACCOUNT_STATE = os.path.join(base, "social_accounts.disabled")
        m.ARCHIVE_PARENT = os.path.join(base, "archive")
        m.MIN_BYTES = 1
        m.MAX_INTERVAL = 0
        m.mounted = lambda mp: os.path.isdir(mp)
        self.root = {
            "key": "wechat-test", "app": "WeChat", "kind": "wechat", "mib": 64,
            "data_root": os.path.join(base, "xwechat_files"),
            "mount": os.path.join(base, "xwechat_files", ".wx_ramdisk"),
        }
        os.makedirs(self.root["mount"])
        self.user = "wxid_test_1234"
        m.roots = lambda: [self.root]

    def tearDown(self):
        self.tmp.cleanup()

    def test_x01_restore_legacy_backing_link_prefers_backing_over_stale_ram(self):
        m, r = self.m, self.root
        rel = self.user + "/business/emoticon/Persist"
        src = os.path.join(r["data_root"], rel)
        back = m.backing_of(r, rel)
        ram = m.ram_of(r, rel)
        os.makedirs(back, exist_ok=True)
        with open(os.path.join(back, "new.bin"), "wb") as f:
            f.write(b"NEW")
        os.makedirs(ram, exist_ok=True)
        with open(os.path.join(ram, "old.bin"), "wb") as f:
            f.write(b"OLD")
        os.makedirs(os.path.dirname(src), exist_ok=True)
        os.symlink(os.path.relpath(back, os.path.dirname(src)), src)
        m.identity_running = lambda rr: False
        self.assertEqual(m.restore_disabled_targets(r), 1)
        self.assertFalse(os.path.islink(src))
        self.assertTrue(os.path.isfile(os.path.join(src, "new.bin")))
        self.assertFalse(os.path.exists(os.path.join(src, "old.bin")))
        self.assertFalse(os.path.exists(back))
        self.assertFalse(os.path.exists(ram))

    def test_x02_vram_linked_targets_skipped_by_ram_maintenance(self):
        m, r = self.m, self.root
        vroot = os.path.join(self.tmp.name, "RAMCacheVRAM")
        m.SOCIAL_VRAM_ROOT = vroot
        rel = self.user + "/msg/video"
        src = os.path.join(r["data_root"], rel)
        vtarget = os.path.join(vroot, r["key"], rel)
        os.makedirs(vtarget, exist_ok=True)
        with open(os.path.join(vtarget, "v.mp4"), "wb") as f:
            f.write(b"VRAM-NEW")
        os.makedirs(os.path.dirname(src), exist_ok=True)
        os.symlink(vtarget, src)
        back = m.backing_of(r, rel)
        os.makedirs(back, exist_ok=True)
        with open(os.path.join(back, "v.mp4"), "wb") as f:
            f.write(b"SSD-OLD")
        ram = os.path.join(r["mount"], rel)  # 真实内存盘路径（ram_of 对显存链会返回显存目标）
        os.makedirs(ram, exist_ok=True)
        self.assertEqual(m.recover_empty_targets(r), 0)
        self.assertEqual(os.listdir(ram), [], "显存链目标不得回灌内存盘")
        self.assertEqual(m.flush_root(r, force=True), 0)
        self.assertEqual(open(os.path.join(back, "v.mp4"), "rb").read(), b"SSD-OLD",
                         "不得用内存盘旧副本覆盖 backing")
        rel2 = self.user + "/cache/2026-12/HttpResource"
        src2 = os.path.join(r["data_root"], rel2)
        os.makedirs(os.path.dirname(src2), exist_ok=True)
        vt2 = os.path.join(vroot, r["key"], "_direct", "soc_x")
        os.makedirs(vt2, exist_ok=True)
        os.symlink(vt2, src2)
        m.identity_running = lambda rr: False
        self.assertEqual(m.restore_disabled_targets(r), 0)
        self.assertTrue(os.path.islink(src2), "显存层直放链不得被还原为物理目录")


class TestNoIndexMarker(unittest.TestCase):
    def test_m01_mark_no_index_file_created_and_best_effort(self):
        m = load_mod("wb_ram_social_noidx")
        tmp = tempfile.mkdtemp(prefix="wb_soc_noidx_")
        try:
            m._mark_no_index(tmp)
            p = os.path.join(tmp, ".metadata_never_index")
            self.assertTrue(os.path.isfile(p))
            self.assertEqual(os.path.getsize(p), 0)
            m._mark_no_index(tmp)
            m._mark_no_index(os.path.join(tmp, "missing"))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

class TestLearnedInitialCapacity(unittest.TestCase):
    """L01–L03：社交卷初始容量按多次学习值预创建（样本门槛/公式/峰值截断/上限）。"""

    def _mod(self):
        return load_mod("wb_ram_social_learn_init")

    def _learn_file(self, tmp, learned):
        p = os.path.join(tmp, "ram_coordinator.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"learned": learned}, f)
        return p

    def test_l01_requires_multiple_samples(self):
        m = self._mod()
        tmp = tempfile.mkdtemp(prefix="wb_soc_learn_")
        try:
            r = {"key": "wx-t", "mib": 192}
            p = self._learn_file(tmp, {"social:wx-t": {"samples": 5, "p90": 50, "peak": 60, "mib": 55}})
            with mock.patch.object(m, "LEARN_STATE", p):
                self.assertEqual(m.learned_floor_mib(r), 0, "样本 <6 不采信历史")
                # 样本达标后按公式：max(mib, p90*1.30, peak*1.05)
                self._learn_file(tmp, {"social:wx-t": {"samples": 6, "p90": 10, "peak": 11, "mib": 12}})
                with mock.patch.object(m, "LEARN_STATE", p):
                    self.assertEqual(m.learned_floor_mib(r), 13)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_l02_peak_burst_capped_and_ceiling(self):
        m = self._mod()
        tmp = tempfile.mkdtemp(prefix="wb_soc_learn2_")
        try:
            r = {"key": "wx-b", "mib": 192}
            p = self._learn_file(tmp, {"social:wx-b": {"samples": 10, "p90": 5, "peak": 1000, "mib": 1}})
            with mock.patch.object(m, "LEARN_STATE", p):
                # eff_peak=min(1000, 5*1.5+8=15.5)*1.05=16.275 → round 16
                self.assertEqual(m.learned_floor_mib(r), 16)
                r2 = {"key": "wx-b", "mib": 8}
                self.assertEqual(m.learned_floor_mib(r2), 8, "受 r['mib'] 上限封顶")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_l03_missing_or_bad_learn_state_returns_zero(self):
        m = self._mod()
        tmp = tempfile.mkdtemp(prefix="wb_soc_learn3_")
        try:
            r = {"key": "wx-x", "mib": 64}
            with mock.patch.object(m, "LEARN_STATE", os.path.join(tmp, "missing.json")):
                self.assertEqual(m.learned_floor_mib(r), 0)
            bad = os.path.join(tmp, "bad.json")
            with open(bad, "w", encoding="utf-8") as f:
                f.write("{bad")
            with mock.patch.object(m, "LEARN_STATE", bad):
                self.assertEqual(m.learned_floor_mib(r), 0)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_s01_daemon_cpu_baseline(self):
        """S01：守护 TICK 默认 10s；单轮仅调用一次 exact_running_map（省进程快照开销）。"""
        src = open(SOCIAL_PY, encoding="utf-8").read()
        self.assertIn('TICK = int(os.environ.get("WB_SOCIAL_TICK", "10"))', src)
        body = src[src.index("def daemon():"):]
        self.assertEqual(body.count("exact_running_map("), 1,
                         "每轮守护只应做一次进程快照，按需挂载复用结果")


if __name__ == "__main__":
    unittest.main(verbosity=2)
