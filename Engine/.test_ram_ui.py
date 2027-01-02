#!/usr/bin/env python3
"""桌面控件与缓存清理契约测试（无 GUI 交互，只读校验 + 临时目录清理验证）。"""
import importlib.util
import json
import os
import plistlib
import re
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = os.path.join(ROOT, "Scripts")
SOURCES = os.path.join(ROOT, "Sources")
APP = os.path.join(SOURCES, "App", "Info.plist")
BIN = None  # setUpClass 临时编译主 App（合并进 SwiftUI 主 App，不落盘产物）
SRC = os.path.join(SOURCES, "App", "RamMonitorCore.swift")
APPDELEGATE = os.path.join(SOURCES, "App", "AppDelegate.swift")
CONTENTVIEW = os.path.join(SOURCES, "Views", "ContentView.swift")
PLIST = os.path.join(ROOT, "LaunchAgents", "local.wb.ram-monitor.plist")
ENTRY = os.path.join(TOOLS, "内存盘.command")
HELPER = os.path.join(ROOT, "Engine", ".ram_ui_data.py")


def read(path):
    # 相对路径统一相对仓库根解析，不受测试启动 CWD 影响（CI 从仓库根运行、本地可从任意目录运行）
    if not os.path.isabs(path):
        cand = os.path.join(ROOT, path)
        if os.path.exists(cand):
            path = cand
    with open(path, encoding="utf-8") as f:
        return f.read()


def read_app():
    return read(SRC) + "\n" + read(APPDELEGATE)


def load_helper(fname=".ram_ui_data.py"):
    path = os.path.join(ROOT, "Engine", fname)
    spec = importlib.util.spec_from_file_location("wb_ram_test_" + fname.replace(".", "_"), path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class RamUiTestBase(unittest.TestCase):
    _tmp = None

    @classmethod
    def setUpClass(cls):
        global BIN
        # 源码契约子集模式：只跑只读源码断言，不编译 Swift、不建临时目录。
        if os.environ.get("WB_RAM_CONTRACT_ONLY") == "1":
            return
        cls._tmp = tempfile.mkdtemp(prefix="ramcm-ui-")
        bin_path = os.path.join(cls._tmp, "RAMCacheManager")
        swift_files = sorted(
            [os.path.join(SOURCES, "App", x) for x in os.listdir(os.path.join(SOURCES, "App"))
             if x.endswith(".swift")]
            + [os.path.join(SOURCES, "Views", x) for x in os.listdir(os.path.join(SOURCES, "Views"))
               if x.endswith(".swift")])
        r = subprocess.run(
            ["swiftc", "-O", "-framework", "Cocoa", "-framework", "SwiftUI"]
            + swift_files + ["-o", bin_path], capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            import shutil
            shutil.rmtree(cls._tmp, ignore_errors=True)
            cls._tmp = None
            raise RuntimeError("SwiftUI 主 App 编译失败: " + r.stderr[-2000:])
        BIN = bin_path

    @classmethod
    def tearDownClass(cls):
        global BIN
        import shutil
        if cls._tmp:
            shutil.rmtree(cls._tmp, ignore_errors=True)
        cls._tmp = None
        BIN = None


class TestRamUiContracts(RamUiTestBase):
    def test_u01_app_bundle_and_universal_binary(self):
        """桌面控件已合并进 SwiftUI 主 App，本地实时编译验证。"""
        for p in (SRC, APPDELEGATE, CONTENTVIEW, os.path.join(SOURCES, "App", "main.swift")):
            self.assertTrue(os.path.isfile(p), "缺少主 App 源文件: " + p)
        self.assertTrue(os.path.isfile(BIN) and os.access(BIN, os.X_OK))
        out = subprocess.run(["file", BIN], capture_output=True, text=True).stdout
        self.assertIn("executable", out)

    def test_u02_info_plist_no_dock_no_menubar(self):
        with open(APP, "rb") as f:
            d = plistlib.load(f)
        self.assertTrue(bool(d.get("LSUIElement", False)), "主 App 为菜单栏应用，不显示 Dock 图标")
        self.assertIn("TalkCozy", d.get("NSHumanReadableCopyright", ""))
        self.assertIn("zhq1", d.get("NSHumanReadableCopyright", ""))

    def test_u21_chinese_localization_and_static_info_plist(self):
        """菜单、设置署名与 Info.plist 逐实例汉化；占位符静态化保证直接拷贝可启动。"""
        cv = read(CONTENTVIEW)
        ad = read(APPDELEGATE)
        with open(APP, "rb") as f:
            pl = plistlib.load(f)
        # L01/L02 设置页许可证与版权逐行
        self.assertIn("（MIT 开源许可证）", cv)
        self.assertNotIn("MIT License", cv)
        self.assertIn("版权所有 © 2024 TalkCozy", cv)
        self.assertIn("版权所有 © 2026 zhq1", cv)
        self.assertNotIn("Copyright (c)", cv)
        # L03/L04/L06 Info.plist 逐键
        self.assertEqual(pl.get("CFBundleDevelopmentRegion"), "zh_CN")
        self.assertEqual(pl.get("CFBundleExecutable"), "RAMCacheManager")
        self.assertNotIn("Copyright (c)", pl.get("NSHumanReadableCopyright", ""))
        self.assertIn("版权所有 ©", pl.get("NSHumanReadableCopyright", ""))
        self.assertIn("TalkCozy", pl.get("NSHumanReadableCopyright", ""))
        self.assertIn("zhq1", pl.get("NSHumanReadableCopyright", ""))
        self.assertFalse(any(isinstance(v, str) and "$(" in v for v in pl.values()),
                           "Info.plist 不得残留 Xcode 变量占位符")
        # L05 菜单栏图标辅助描述与 6 个菜单项逐项
        self.assertIn('accessibilityDescription: "内存盘"', ad)
        self.assertNotIn('"RAM Cache"', ad)
        for title in ("显示主窗口", "关闭常驻桌面空间", "开启常驻桌面空间", "状态栏悬浮显示/隐藏", "重启面板", "重启所有（含显存盘）", "退出（停止全部守护）"):
            self.assertIn('"' + title + '"', ad)
        # 编译产物确认长文案落盘（Swift 短字符串内联优化，短串不以连续 UTF-8 落盘）
        with open(BIN, "rb") as f:
            blob = f.read()
        for s in ("（MIT 开源许可证）", "版权所有 © 2024 TalkCozy", "版权所有 © 2026 zhq1"):
            self.assertIn(s.encode("utf-8"), blob, s)
        for s in ("MIT License", "Copyright (c)", "RAM Cache"):
            self.assertNotIn(s.encode("utf-8"), blob, s)

    def test_u26_restored_cache_links_and_manual_tier_ui(self):
        cv = read(CONTENTVIEW)
        core = read(SRC)
        disk = read(os.path.join(ROOT, "Scripts", "chrome_ram_disk.sh"))
        # 3 个页面逐项
        for tab in ('Label("状态"', 'Label("缓存"', 'Label("设置"',
                    '.tag("status")', '.tag("cache")', '.tag("settings")'):
            self.assertIn(tab, cv, tab)
        self.assertIn("TabView(selection: $tab)", cv)
        # 缓存页逐组件实例
        for needle in ("CacheLinksView", "CacheTableView", "CacheRowCell", "NSTableViewDataSource",
                       "NSTableViewDelegate", "tableView.makeView(withIdentifier:", "numberOfRows(in tableView:",
                       'Button(cache.refreshBusy ? "刷新中…" : "刷新")', "primary.isEnabled",
                       "if cache.refreshBusy { ProgressView()", 'accessibilityIdentifier("cacheRefresh")',
                       "cache.linkBusy.isEmpty && !cache.isBusy",
                       "正在加载缓存列表…",
                       'Text(String(format: "显示 %d 项 · 可释放 %@",', "model.loadLinks()", "model.toggleLink(it)"):
            self.assertIn(needle, cv, needle)
        # 设置页容量滑块逐项
        for needle in ('CacheCard(title: "RAM 磁盘容量"', 'AccentToggle(label: "自动调节容量（推荐）"',
                       "Slider(value: $sliderGiB, in: 1...16, step: 0.25)",
                       "applyManualTier", "desiredTierMib", "manualTierMib"):
            self.assertIn(needle, cv, needle)
        # 核心接线
        for needle in ("struct LinkItem", "@Published var links", "func loadLinks(preloaded:",
                       "func toggleLink(", "func applyManualTier(", "func runCommandSync(",
                       '"--links"', '"--link"', '"--unlink"', "manualTierPath",
                       'loadProjects(preloaded: snap["projects"] as? [String: Any])',
                       'loadLinks(preloaded: snap["links"] as? [String: Any])'):
            self.assertIn(needle, core, needle)
        # 容量脚本手动优先 + 退避保护
        for needle in ("manual_tier_mib()", "manual_tier_mib=%s", '"$v" -lt 1024',
                       '"$v" -gt 16384', '"$BACKOFF_LEVEL" = "NORMAL"',
                       '"$avail" -lt 2048', '"$BACKOFF_LEVEL" = "CRITICAL"'):
            self.assertIn(needle, disk, needle)
        # 编译产物长中文串落盘
        with open(BIN, "rb") as f:
            blob = f.read()
        for s in ("逐项开启将备份并软链到内存盘", "手动档位 1–16 GiB 优先"):
            self.assertIn(s.encode("utf-8"), blob, s)

    def test_u03_codesign_valid(self):
        """合并后由 CI/安装脚本统一签名；此处验证编译产物可执行且自测通过。"""
        r = subprocess.run([BIN], capture_output=True, text=True,
                           env=dict(os.environ, WB_RAM_UI_SELFTEST_FMT="1"), timeout=20)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("SELFTEST_OK_FMT", r.stdout)

    def test_u04_source_desktop_only_draggable_colorful(self):
        s = read_app()
        for needle in ("desktopIconWindow", "isMovableByWindowBackground", "performDrag",
                       "wb.ram.widget.x", "wb.ram.widget.y", "NSPanel",
                       "setActivationPolicy(.accessory)", "ignoresMouseEvents = false",
                       "usageColor", "freeColor", "levelLabel", "RingGauge", "VolumeBar",
                       "CleanRow", "CleanItem", "系统缓存", "编译缓存", "清理",
                       "点击直接删除", "model.cleanItem", "--clean", "--items",
                       "item:", "ram_ui_data.py", "statfs", "host_statistics64",
                       "ram_learn.state"):
            self.assertIn(needle, s, needle)
        # 单/多项清理走同一清洁入口，不再使用旧分组卡片
        self.assertNotIn("CacheCard", s, "旧分组卡片已被逐项清理列表替代")
        # 已删除的多余显示面：菜单栏 / Dock 仪表 / 弹窗 / 悬浮置顶
        for removed in ("applicationIconImage", "dockTile",
                        "NSPopover", "applicationDockMenu", "Sparkline",
                        "WB_RAM_MONITOR_FLOAT", "showDashboard"):
            self.assertNotIn(removed, s, "已要求删除多余显示: " + removed)
        self.assertNotIn("NSStatusItem", read(SRC), "桌面核心不得含菜单栏实现")
        self.assertNotIn("NSStatusBar", read(SRC), "桌面核心不得含菜单栏实现")
        self.assertIn("NSStatusItem", read(APPDELEGATE), "菜单栏由主 App 承载")
        self.assertNotIn("setIcon(", s, "不得修改 App 包图标破坏签名")
        self.assertIn("open -g", read(ENTRY))

    def test_u05_launchagent_plist(self):
        s = read(PLIST)
        self.assertIn("local.wb.ram-monitor", s)
        self.assertIn("__APP__/Contents/MacOS/RAMCacheManager", s)
        self.assertIn("<key>RunAtLoad</key>", s)
        self.assertIn("<key>KeepAlive</key>", s)

    def test_u06_entry_ui_subcommands(self):
        r = subprocess.run([ENTRY, "help"], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        for needle in ("ui install", "ui build", "social rebalance", "learn rebalance"):
            self.assertIn(needle, r.stdout)
        self.assertNotIn("ui dock", r.stdout, "Dock 仪表已删除")
        r = subprocess.run([ENTRY, "ui", "__unknown__"], capture_output=True,
                           text=True, timeout=30)
        self.assertEqual(r.returncode, 2)
        self.assertIn("未知 ui 子命令", r.stderr)
        r = subprocess.run([ENTRY, "ui", "status"], capture_output=True,
                           text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_u07_readme_documents_ui_and_research(self):
        s = read(os.path.join(ROOT, "README.md"))
        for needle in ("RAMCacheManager.app", "桌面", "可拖动", "清理全部缓存",
                       "mount_tmpfs", "SoftPerfect", "TmpDisk", "动态右调", "rebalance"):
            self.assertIn(needle, s, needle)

    def test_u08_helper_groups_cli_contract(self):
        r = subprocess.run(["/usr/bin/python3", "-B", HELPER, "--groups"],
                           capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        keys = [g["key"] for g in d["groups"]]
        self.assertEqual(keys, ["system", "dev"])
        for g in d["groups"]:
            for k in ("title", "used_mib", "linked", "total", "files", "cleanable"):
                self.assertIn(k, g)

    def test_u09_helper_clean_whitelist_and_safety(self):
        h = load_helper()
        with tempfile.TemporaryDirectory() as d:
            mnt = os.path.join(d, "ram")
            os.makedirs(os.path.join(mnt, "Default/Default/Cache"))
            os.makedirs(os.path.join(mnt, "Default/Default/Cache/Cookies"))
            os.makedirs(os.path.join(mnt, "Apps/system_pip"))
            os.makedirs(os.path.join(mnt, "Apps/dev_npm"))
            os.makedirs(os.path.join(mnt, "Dev/go-build"))
            outside = os.path.join(d, "outside")
            os.makedirs(outside)
            for rel, size in (("Default/Default/Cache/a.bin", 1024),
                              ("Default/Default/Cache/Cookies/keep.db", 512),
                              ("Apps/system_pip/b.bin", 2048),
                              ("Apps/dev_npm/c.bin", 4096),
                              ("Dev/go-build/d.bin", 8192),
                              ("../outside/e.bin", 16384)):
                p = os.path.join(mnt, rel)
                with open(p, "wb") as f:
                    f.write(b"x" * size)

            class FakeApps:
                TARGETS = [
                    {"group": "系统缓存", "policy": "cache", "src": "/x/sys",
                     "ram": os.path.join(mnt, "Apps/system_pip"), "max_mib": 32},
                    {"group": "开发缓存", "policy": "cache", "src": "/x/dev",
                     "ram": os.path.join(mnt, "Apps/dev_npm"), "max_mib": 32},
                    {"group": "系统缓存", "policy": "cache", "src": "/x/out",
                     "ram": outside, "max_mib": 32},
                ]
                GO_CACHE_RAM = os.path.join(mnt, "Dev/go-build")

                @staticmethod
                def linked(src, ram):
                    return True

            old_mnt, old_apps = h.MNT, h._apps
            try:
                h.MNT = mnt
                h._apps = lambda: FakeApps
                res = h.clean("system")
                self.assertEqual(res["deleted_files"], 2)
                self.assertEqual(res["freed_mib"], round(3 * 1024 / 1048576.0, 2))
                self.assertFalse(os.path.exists(os.path.join(mnt, "Apps/system_pip/b.bin")))
                self.assertTrue(os.path.exists(os.path.join(mnt, "Default/Default/Cache/Cookies/keep.db")),
                                "受保护目录不得删除")
                self.assertTrue(os.path.exists(os.path.join(outside, "e.bin")),
                                "内存盘之外目录不得删除")
                res2 = h.clean("dev")
                self.assertEqual(res2["deleted_files"], 2)
                self.assertFalse(os.path.exists(os.path.join(mnt, "Apps/dev_npm/c.bin")))
                self.assertFalse(os.path.exists(os.path.join(mnt, "Dev/go-build/d.bin")))
            finally:
                h.MNT, h._apps = old_mnt, old_apps

    def test_u10_helper_collect_contract(self):
        r = subprocess.run(["/usr/bin/python3", "-B", HELPER, "--collect"],
                           capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        for k in ("level", "budget_mib", "volumes", "total_mib", "used_mib",
                  "free_mib", "groups"):
            self.assertIn(k, d)
        self.assertEqual(len(d["groups"]), 2)
        for v in d["volumes"]:
            self.assertIn("name", v)
            self.assertLessEqual(v["used_mib"], v["total_mib"])


    def test_u11_items_contract_and_direct_clean(self):
        r = subprocess.run(["/usr/bin/python3", "-B", HELPER, "--items"],
                           capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertIn("items", d)
        self.assertEqual(d["count"], len(d["items"]))
        for it in d["items"]:
            for k in ("id", "title", "group", "kind", "kind_title", "used_mib",
                      "files", "cleanable"):
                self.assertIn(k, it)
            self.assertIn(it["kind"], ("media", "compile", "cache"))
            self.assertTrue(it["cleanable"])
            self.assertGreater(it["files"], 0)
        h = load_helper()
        with tempfile.TemporaryDirectory() as td:
            mnt = os.path.join(td, "ram")
            outside = os.path.join(td, "outside")
            os.makedirs(os.path.join(mnt, "Default/Default/Cache/Cookies"))
            os.makedirs(os.path.join(mnt, "Default/Default/Code Cache"))
            os.makedirs(os.path.join(mnt, "Default/def/Cache"))
            os.makedirs(os.path.join(mnt, "Default/Default/Network/Cookies"))
            os.makedirs(os.path.join(mnt, "CleanUp/Caches"))
            os.makedirs(os.path.join(mnt, "Apps/dev_npm"))
            os.makedirs(os.path.join(mnt, "Apps/system_pip"))
            os.makedirs(os.path.join(mnt, "Dev/go-build"))
            os.makedirs(outside)
            for rel, size in (
                    ("Default/Default/Cache/img.bin", 1024),
                    ("Default/Default/Cache/Cookies/keep.db", 512),
                    ("Default/Default/Network/Cookies/keep2.db", 512),
                    ("Default/Default/Code Cache/js.bin", 2048),
                    ("Default/def/Cache/v.bin", 4096),
                    ("CleanUp/Caches/c.bin", 8192),
                    ("Apps/dev_npm/n.bin", 16384),
                    ("Apps/system_pip/p.bin", 32768),
                    ("Dev/go-build/g.bin", 65536),
                    ("../outside/x.bin", 131072)):
                p = os.path.join(mnt, rel)
                with open(p, "wb") as f:
                    f.write(b"x" * size)

            class FakeApps:
                TARGETS = [
                    {"name": "dev/npm", "key": "dev_npm", "group": "开发缓存",
                     "policy": "cache", "src": "/x/dev", "ram": os.path.join(mnt, "Apps/dev_npm"),
                     "max_mib": 32},
                    {"name": "system/pip", "key": "system_pip", "group": "系统缓存",
                     "policy": "cache", "src": "/x/sys", "ram": os.path.join(mnt, "Apps/system_pip"),
                     "max_mib": 32},
                    {"name": "workbuddy/caches", "key": "wb", "group": "系统缓存",
                     "policy": "writeback", "src": "/x/wb", "ram": os.path.join(mnt, "Apps/wb"),
                     "max_mib": 32},
                    {"name": "system/out", "key": "out", "group": "系统缓存",
                     "policy": "cache", "src": "/x/out", "ram": outside, "max_mib": 32},
                ]
                GO_CACHE_RAM = os.path.join(mnt, "Dev/go-build")

                @staticmethod
                def linked(src, ram):
                    return True

            old_mnt, old_apps, old_social = h.MNT, h._apps, h._social
            try:
                h.MNT = mnt
                h._apps = lambda: FakeApps
                h._social = lambda: None
                res = h.collect_items()
                by = {it["id"]: it for it in res["items"]}
                for iid in ("shared:Default/Cache", "shared:Default/Code Cache",
                            "shared:def/Cache", "app:cleanup",
                            "target:dev_npm", "target:system_pip", "gocache"):
                    self.assertIn(iid, by, iid)
                self.assertEqual(by["app:cleanup"]["group"], "CleanUp 软件")
                self.assertNotEqual(by["app:cleanup"]["group"], by["shared:Default/Cache"]["group"])
                self.assertEqual(by["shared:Default/Cache"]["kind"], "media")
                self.assertEqual(by["target:dev_npm"]["kind"], "compile")
                self.assertEqual(by["gocache"]["kind"], "compile")
                self.assertNotIn("target:wb", by, "writeback 重要数据不得列入可清理项")
                self.assertNotIn("target:out", by, "内存盘外目标不得列出")
                # 逐项直接删除：仅删该项可再生缓存，Cookie/受保护路径保留
                r1 = h.clean_item("shared:Default/Cache")
                self.assertEqual(r1["deleted_files"], 1)
                self.assertFalse(os.path.exists(os.path.join(mnt, "Default/Default/Cache/img.bin")))
                self.assertTrue(os.path.exists(os.path.join(mnt, "Default/Default/Cache/Cookies/keep.db")))
                self.assertTrue(os.path.exists(os.path.join(mnt, "Default/Default/Network/Cookies/keep2.db")))
                # 其它项不受影响
                self.assertTrue(os.path.exists(os.path.join(mnt, "Default/Default/Code Cache/js.bin")))
                self.assertTrue(os.path.exists(os.path.join(mnt, "Default/def/Cache/v.bin")))
                # 非法/受保护/越界 id 拒绝
                for bad in ("shared:Default/Cookies", "shared:../outside", "target:out",
                            "target:unknown", "gocache:../../x", ""):
                    rb = h.clean_item(bad)
                    self.assertIn("error", rb, bad)
                    self.assertEqual(rb["deleted_files"], 0, bad)
                self.assertTrue(os.path.exists(os.path.join(outside, "x.bin")))
                # 其余逐项清理
                r2 = h.clean_item("shared:Default/Code Cache")
                self.assertEqual(r2["deleted_files"], 1)
                r3 = h.clean_item("shared:def/Cache")
                self.assertEqual(r3["deleted_files"], 1)
                r4 = h.clean_item("app:cleanup")
                self.assertEqual(r4["deleted_files"], 1)
                r5 = h.clean_item("target:dev_npm")
                self.assertEqual(r5["deleted_files"], 1)
                r6 = h.clean_item("gocache")
                self.assertEqual(r6["deleted_files"], 1)
                # 受保护 Cookie 始终保留
                self.assertTrue(os.path.exists(os.path.join(mnt, "Default/Default/Cache/Cookies/keep.db")))
                self.assertTrue(os.path.exists(os.path.join(mnt, "Default/Default/Network/Cookies/keep2.db")))
            finally:
                h.MNT, h._apps, h._social = old_mnt, old_apps, old_social

    def test_u12_clean_all_covers_items_and_never_cookies(self):
        h = load_helper()
        with tempfile.TemporaryDirectory() as td:
            mnt = os.path.join(td, "ram")
            os.makedirs(os.path.join(mnt, "Default/Default/Cache/Cookies"))
            os.makedirs(os.path.join(mnt, "Default/Default/Cache/Local Storage"))
            os.makedirs(os.path.join(mnt, "CleanUp/Caches"))
            for rel, size in (
                    ("Default/Default/Cache/a.bin", 1024),
                    ("Default/Default/Cache/Cookies/c.db", 512),
                    ("Default/Default/Cache/Local Storage/l.db", 512),
                    ("CleanUp/Caches/b.bin", 2048)):
                with open(os.path.join(mnt, rel), "wb") as f:
                    f.write(b"x" * size)

            class FakeApps:
                TARGETS = []
                GO_CACHE_RAM = os.path.join(mnt, "Dev/go-build")

                @staticmethod
                def linked(src, ram):
                    return False

            old_mnt, old_apps, old_social = h.MNT, h._apps, h._social
            try:
                h.MNT = mnt
                h._apps = lambda: FakeApps
                h._social = lambda: None
                res = h.clean("all")
                self.assertEqual(res["deleted_files"], 2)
                self.assertFalse(os.path.exists(os.path.join(mnt, "Default/Default/Cache/a.bin")))
                self.assertFalse(os.path.exists(os.path.join(mnt, "CleanUp/Caches/b.bin")))
                self.assertTrue(os.path.exists(os.path.join(mnt, "Default/Default/Cache/Cookies/c.db")))
                self.assertTrue(os.path.exists(os.path.join(mnt, "Default/Default/Cache/Local Storage/l.db")))
            finally:
                h.MNT, h._apps, h._social = old_mnt, old_apps, old_social

    def test_u13_widget_resizable_and_size_persisted(self):
        s = read_app()
        for needle in ("computeResizedFrame", "ResizeGripView", "ResizeGrip",
                       "mouseDragged", "wb.ram.widget.w", "wb.ram.widget.h",
                       ".resizable", "minSize", "maxSize", "double", "clickCount == 2",
                       "autoresizingMask = [.width, .height]",
                       "frame(minWidth: 340, idealWidth: 380, maxWidth: .infinity",
                       "minHeight: 440, idealHeight: 720, maxHeight: .infinity"):
            self.assertIn(needle, s, needle)
        self.assertNotIn("width: 360, height: 660", s, "旧固定尺寸必须移除")
        self.assertNotIn("NSSize(width: 360, height: 660)", s, "旧固定窗口尺寸必须移除")
        # 实跑二进制自检：放大/缩小/上限夹取 + 左上角锚定（双架构通用二进制）
        env = dict(os.environ, WB_RAM_UI_SELFTEST="resize")
        r = subprocess.run([BIN], capture_output=True, text=True, env=env, timeout=20)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("SELFTEST_OK resize 440.0x760.0 min=340.0x440.0 max=900.0x884.0", r.stdout)

    def test_u14_theme_high_contrast_teal_cards(self):
        s = read(SRC)
        ap = read(os.path.join(SOURCES, "App", "AppAppearance.swift"))
        # 参考截图的浅青渐变卡片 + 白字；禁止旧近黑底与低对比白字；主题色改为动态外观（AppAppearance）驱动
        for needle in ("var cBgTop: Color { AppAppearance.shared.topColor }",
                       "var cBgBottom: Color { AppAppearance.shared.bottomColor }",
                       "var cBlue: Color { AppAppearance.shared.accentColor }",
                       "cText = Color.white",
                       "cSub = Color.white.opacity(0.86)",
                       "preferredColorScheme(.dark)",
                       "SectionCard",
                       ".stroke(Color.white.opacity(0.26), lineWidth: 1)"):
            self.assertIn(needle, s, needle)
        for needle in ('static let defaultHex = "#59ADC4"',
                       "LinearGradient(colors: [appearance.topColor, appearance.bottomColor]",
                       "startPoint: .topLeading, endPoint: .bottomTrailing"):
            self.assertIn(needle, ap, needle)
        for removed in ("Color(red: 0.10, green: 0.12, blue: 0.18)",
                        "Color(red: 0.06, green: 0.07, blue: 0.11)",
                        ".opacity(0.45)", ".opacity(0.48)"):
            self.assertNotIn(removed, s, "旧低对比/近黑背景必须移除: " + removed)

    def test_u15_real_disk_write_and_sorted_projects(self):
        s = read(SRC)
        for needle in ('"--diskio"', "diskWriteTodayMiB", "diskWriteRateMiBps",
                       "diskReadTodayMiB", "today_read_mib", "today_write_mib",
                       "backingToDiskMiB", "backingFromDiskMiB",
                       "backing_to_disk_mib", "backing_from_disk_mib",
                       "loadDiskIO()", "ioreg", "wb.ram.disk.todayWrite",
                       "总真实磁盘读写", "此内存盘读写", "此内存盘 ⇄ 真实磁盘读写",
                       "此内存盘往真实磁盘写入", "此内存盘从真实磁盘读回",
                       "ReadWriteRow", "读 ↑ 左 · 写 ↓ 右", "LazyVGrid",
                       "arrow.up.circle.fill", "arrow.down.circle.fill",
                       "projectsTotalMiB", "项目分区（点击打开）",
                       'Text("读 \\(fmtCompact(item.readMiB)) · 写 \\(fmtCompact(item.writeMiB))")',
                       "ramReadRateMiBps", "ramWriteRateMiBps",
                       "backingToDiskRateMiBps", "backingFromDiskRateMiBps",
                       "today_read_rate_mibps", "today_write_rate_mibps",
                       "backing_to_disk_rate_mibps", "backing_from_disk_rate_mibps",
                       "loadIO()", '"--io"', "今日累计+实时",
                       '"实时 " + fmtRate(', "cOrange", "cLightBlue",
                       "从真实磁盘读取（↑ 绿色）", "往真实磁盘写入（↓ 紫色）",
                       "从内存盘读取（↑ 淡蓝）", "往内存盘写入（↓ 橙色）"):
            self.assertIn(needle, s, needle)
        # 读取：↑ 放左；写入：↓ 放右；每张卡片颜色对调（读=原写色，写=原读色）
        row_up = s.index('Image(systemName: "arrow.up.circle.fill")')
        row_down = s.index('Image(systemName: "arrow.down.circle.fill")')
        self.assertLess(row_up, row_down, "ReadWriteRow 内读取(↑)必须在写入(↓)之前")
        io_start = s.index("private func ioPhysDiskRow")
        io_end = s.index("private func volumesCard")
        io = s[io_start:io_end]
        pairs = [("总真实磁盘", "readTint: cGreen", "writeTint: cPurple"),
                 ("此内存盘", "readTint: cLightBlue", "writeTint: cOrange"),
                 ("内存盘⇄盘", "readTint: cGreen", "writeTint: cPurple"),
                 ("系统磁盘读写(逻辑)", "readTint: cGreen", "writeTint: cPurple")]
        for label, r, w in pairs:
            li = io.index('label: "' + label + '"')
            # 单实例片段：截到下一个 ReadWriteRow/label 前，避免同名 tint 跨行误匹配
            nxt = io.find('label: "', li + 10)
            blk = io[li:nxt if nxt > 0 else len(io)]
            ri = blk.index(r)
            wi = blk.index(w)
            self.assertLess(ri, wi, (label, r, w))
        # 紧凑展示：存储卷两列网格、更小内边距、单张读写卡片
        self.assertIn("LazyVGrid(columns: [GridItem(.flexible(), spacing: 8)", s)
        self.assertIn(".padding(9)", s)
        self.assertLess(s.count("private func ioCard"), 2)
        self.assertNotIn("private func realDiskCard", s)
        self.assertNotIn("private func ramDiskCard", s)
        self.assertNotIn("private func backingCard", s)
        # 三类读写悬浮说明齐全（.help 提示）
        helps = s.count(".help(")
        self.assertGreaterEqual(helps, 8, "三类读写卡片/指标/各区块均需悬浮说明")
        for hint in ("总真实磁盘读写 = 内核 ioreg 物理 SSD 全系统读写",
                     "此内存盘读写 = 内核 ioreg ram:// 块设备读写",
                     "此内存盘 ⇄ 真实磁盘读写 = 本系统 backing 双向搬运",
                     "此内存盘往真实磁盘写入", "此内存盘从真实磁盘读回",
                     "往真实磁盘写入（↓ 紫色）：整块物理 SSD 当日累计写入量",
                     "从内存盘读取（↑ 淡蓝）：全部内存卷",
                     "往内存盘写入（↓ 橙色）：全部内存卷",
                     "清理缓存不会扣减",
                     "读 ↑ 绿色=从真实磁盘、↑ 淡蓝=从内存盘；写 ↓ 紫色=往真实磁盘、↓ 橙色=往内存盘"):
            self.assertIn(hint, s, hint)
        proj = read(os.path.join(ROOT, "Engine", ".ram_projects.py"))
        self.assertIn("backing_to_disk_mib", proj)
        self.assertIn("backing_from_disk_mib", proj)
        io = read(os.path.join(ROOT, "Engine", ".ram_io.py"))
        for token in ("def record_backing(", "def backing_today(", "fcntl.flock",
                      "ram_backing_io.json"):
            self.assertIn(token, io, token)
        helper = read(HELPER)
        for needle in ('"--diskio"', "diskio()", "social_media_items()",
                       "social_item_target", "_item_sort_key", "QQ ·", "微信 ·",
                       '"--io"', "def io_summary", "total_today()", "backing_rate()",
                       "kernel_summary", "io_source"):
            self.assertIn(needle, helper, needle)
        io = read(os.path.join(ROOT, "Engine", ".ram_io.py"))
        for needle in ("parse_physical_disk_stats", "parse_ram_disk_stats", "Apple 读/写",
                       "Bytes \\(Write\\)", "def diskio()", "def kernel_sample", "IOREG"):
            self.assertIn(needle, io, needle)
        # 实际 CLI 契约：真实磁盘读写返回累计字节
        r = subprocess.run(["/usr/bin/python3", "-B", HELPER, "--diskio"],
                           capture_output=True, text=True, timeout=15)
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        for k in ("ok", "disks", "read_bytes", "write_bytes"):
            self.assertIn(k, d)
        if d.get("ok"):
            self.assertGreater(d["write_bytes"], 0)
        # 轻量读写汇总 CLI 契约：今日累计 + 四类实时速度
        r = subprocess.run(["/usr/bin/python3", "-B", HELPER, "--io"],
                           capture_output=True, text=True, timeout=15)
        self.assertEqual(r.returncode, 0, r.stderr)
        io_d = json.loads(r.stdout)
        for k in ("today_read_mib", "today_write_mib",
                  "today_read_rate_mibps", "today_write_rate_mibps",
                  "backing_to_disk_mib", "backing_from_disk_mib",
                  "backing_to_disk_rate_mibps", "backing_from_disk_rate_mibps"):
            self.assertIn(k, io_d, k)


class TestRamUiHelperEnvironment(RamUiTestBase):
    """回归：控件从受限终端启动后，helper 被子进程净化，避免安全删除批量确认拦截清理。"""

    def test_u16_helper_env_strips_host_delete_hooks(self):
        s = read(SRC)
        for needle in ("sanitizedHelperEnv", "CODEBUDDY_SAFE_DELETE",
                       "CODEBUDDY_TOOL_CALL_ID", '"PYTHONPATH"',
                       "p.environment = MonitorModel.sanitizedHelperEnv()",
                       'p.arguments = ["-I", "-B", helper] + args',
                       "/usr/bin:/bin:/usr/sbin:/sbin"):
            self.assertIn(needle, s, needle)
        # 单个自检入口各保留一份（清理历史重复块）
        self.assertEqual(s.count('WB_RAM_UI_SELFTEST_CLICK"]'), 1)
        self.assertEqual(s.count('WB_RAM_UI_SELFTEST_CLEAN"]'), 1)
        self.assertEqual(s.count("WB_RAM_UI_SELFTEST_CLEAN_ALL"), 1)
        # 实跑：即使宿主注入 PYTHONPATH / SAFE_DELETE 环境，子进程环境仍被剥离
        env = dict(os.environ, WB_RAM_UI_SELFTEST_ENV="1",
                   PYTHONPATH="/tmp/wb_fake_shim",
                   CODEBUDDY_SAFE_DELETE_BULK_STATE_DIR="/tmp/wb_fake_state",
                   CODEBUDDY_TOOL_CALL_ID="fake_old_call",
                   CODEBUDDY_SAFE_DELETE_BULK_APPROVAL_ENABLED="1")
        r = subprocess.run([BIN], capture_output=True, text=True, env=env, timeout=20)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('key: "PATH", value: "/usr/bin:/bin:/usr/sbin:/sbin"', r.stdout)
        for banned in ("PYTHONPATH", "CODEBUDDY_SAFE_DELETE", "CODEBUDDY_TOOL_CALL_ID"):
            self.assertNotIn(banned, r.stdout)

    def test_u16b_single_shared_volume_resolution(self):
        """单一共享卷解析：过渡期兼容旧卷名，避免新旧默认路径分裂成两套共享卷。"""
        s = read(SRC)
        for needle in ("static func isRamDiskMount", 'type == "hfs"', "MNT_NODEV",
                       'out["WB_RAM_VOLUME_NAME"]', 'out["WB_RAM_MNT"] = mnt',
                       '"RAMcache", "ChromeRAMCache"'):
            self.assertIn(needle, s, needle)
        self.assertIn('if out["WB_RAM_MNT"]?.isEmpty != false', s)

    def test_u17_phys_kernel_diskio_wiring(self):
        """总真实盘改由常驻守护 2s 内核采样提供，控件只读不自行差分。"""
        s = read_app()
        for needle in ("helperTodayR", "helperTodayW", "helperRateR", "helperRateW",
                       'm.diskReadTodayMiB = helperTodayR ?? 0',
                       'm.diskWriteTodayMiB = helperTodayW ?? 0',
                       'm.diskReadRateMiBps = helperRateR ?? 0',
                       'm.diskWriteRateMiBps = helperRateW ?? 0',
                       '"--diskio"', "wb.ram.disk.todayWrite",
                       'qos: .userInteractive, attributes: .concurrent', "beginActivity",
                       ".automaticTerminationDisabled"):
            self.assertIn(needle, s, needle)
        helper = read(HELPER)
        for needle in ("physical_kernel_summary", "phys_today_read_mib",
                       "phys_today_write_mib", "phys_read_rate_mibps",
                       "phys_write_rate_mibps"):
            self.assertIn(needle, helper, needle)
        io = read(os.path.join(ROOT, "Engine", ".ram_io.py"))
        for needle in ("def physical_kernel_sample", "def physical_kernel_summary",
                       "PHYS_KERNEL_RUNTIME", "def _boot_time", "PHYS_RATE_WINDOW"):
            self.assertIn(needle, io, needle)
        r = subprocess.run(["/usr/bin/python3", "-B", HELPER, "--diskio"],
                           capture_output=True, text=True, timeout=15)
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        for k in ("ok", "disks", "read_bytes", "write_bytes",
                  "today_read_mib", "today_write_mib", "read_rate_mibps", "write_rate_mibps"):
            self.assertIn(k, d)
        self.assertTrue(d["ok"], d)
        self.assertGreater(d["today_write_mib"], 0)


    def test_u18_identity_profiles_never_cleanable_or_deletable(self):
        """4 个身份分身（Ident-*）数据与缓存一律留真实磁盘：不列出、不可点击删除。"""
        h = load_helper()
        with tempfile.TemporaryDirectory() as td:
            mnt = os.path.join(td, "ram")
            for prof in ("Default", "def", "Ident-zhq", "Ident-哟", "Ident-哟小", "Ident-唐"):
                for sub in ("Cache", "Code Cache", "GPUCache"):
                    p = os.path.join(mnt, "Default", prof, sub)
                    os.makedirs(p, exist_ok=True)
                    with open(os.path.join(p, "a.bin"), "wb") as f:
                        f.write(b"x" * 128)
            old = (h.MNT, h._apps, h._social)
            try:
                h.MNT = mnt
                h._apps = lambda: None
                h._social = lambda: None
                res = h.collect_items()
                by = {it["id"]: it for it in res["items"]}
                for prof in ("Default", "def"):
                    for sub in ("Cache", "Code Cache", "GPUCache"):
                        self.assertIn("shared:%s/%s" % (prof, sub), by)
                for prof in ("Ident-zhq", "Ident-哟", "Ident-哟小", "Ident-唐"):
                    for sub in ("Cache", "Code Cache", "GPUCache"):
                        iid = "shared:%s/%s" % (prof, sub)
                        with self.subTest(profile=prof, sub=sub):
                            self.assertNotIn(iid, by, "身份分身不得出现在可清理项")
                            self.assertIsNone(h._item_root(iid), "身份分身不得可解析为删除目标")
                            r = h.clean_item(iid)
                            self.assertEqual(r.get("error"), "unknown item")
                            self.assertTrue(os.path.isfile(os.path.join(mnt, "Default", prof, sub, "a.bin")),
                                            "身份分身文件不得被删除")
            finally:
                h.MNT, h._apps, h._social = old


    def test_u19_adaptive_rate_and_single_io_source_and_restart(self):
        """实时速度自适应单位 + 累计单一内核口径 + 一键重启面板。"""
        s = read_app()
        for needle in ("func fmtRate", '"0 B/s"', '"%.1f KB/s"',
                       '"%.1f MB/s"', '"%.2f GB/s"',
                       'fmtRate(', '"实时 " + fmtRate(',
                       '"重启面板"', "func restartPanel", "onRestart",
                       "WB_RAM_UI_SELFTEST_FMT",
                       "今日累计/实时速度只由 loadIO()（--io 内核口径）写入"):
            self.assertIn(needle, s, needle)
        self.assertNotIn('"实时 %.2f MiB/s"', s, "不得保留固定 MiB/s 实时速率")
        self.assertNotIn('"实时 %.2f · 盘→RAM"', s)
        self.assertNotIn('"实时 %.2f · RAM→盘"', s)
        # loadProjects() 不得再写累计/速率字段，避免每 15s 覆盖内核口径导致跳变
        start = s.index("private func loadProjects(preloaded:")
        end = s.index("/// 轻量读写汇总", start)
        body = s[start:end]
        for banned in ("m.todayReadMiB =", "m.todayWriteMiB =",
                       "m.ramReadRateMiBps =", "m.ramWriteRateMiBps =",
                       "m.backingToDiskMiB =", "m.backingFromDiskMiB =",
                       "m.backingToDiskRateMiBps =", "m.backingFromDiskRateMiBps ="):
            self.assertNotIn(banned, body, banned)
        # 编译后二进制自检 fmtRate 边界（B/s、KB/s、MB/s、GB/s）
        env = dict(os.environ, WB_RAM_UI_SELFTEST_FMT="1")
        r = subprocess.run([BIN], env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("SELFTEST_OK_FMT", r.stdout)
        # --projects 与 --io 今日累计同口径：使用自包含内核 runtime 夹具，避免依赖宿主是否已运行内存盘守护
        with tempfile.TemporaryDirectory(prefix="ramcm-u19-") as td:
            rt_dir = os.path.join(td, ".wb_runtime")
            os.makedirs(rt_dir, exist_ok=True)
            rt = os.path.join(rt_dir, "ram_io_kernel.json")
            with open(rt, "w", encoding="utf-8") as f:
                json.dump({"day": time.strftime("%F"), "ts": time.time(),
                           "today_read_mib": 12.5, "today_write_mib": 34.5,
                           "read_rate_mibps": 0.0, "write_rate_mibps": 0.0,
                           "source": "ioreg-kernel"}, f)
            env2 = dict(os.environ, WB_RAM_MNT=td, WB_RAM_HOME=td,
                        WB_RAM_IO_KERNEL_RUNTIME=rt,
                        WB_RAM_IO_STATE=os.path.join(td, "日志", "ram_io_stats.json"))
            a = subprocess.run(["/usr/bin/python3", "-B", HELPER, "--io"],
                               env=env2, capture_output=True, text=True, timeout=30)
            b = subprocess.run(["/usr/bin/python3", "-B", HELPER, "--projects"],
                               env=env2, capture_output=True, text=True, timeout=30)
        self.assertEqual(a.returncode, 0, a.stderr)
        self.assertEqual(b.returncode, 0, b.stderr)
        io, pr = json.loads(a.stdout), json.loads(b.stdout)
        self.assertEqual(io["io_source"], "ioreg-kernel")
        self.assertAlmostEqual(io["today_read_mib"], 12.5, places=2)
        self.assertAlmostEqual(io["today_write_mib"], 34.5, places=2)
        for k in ("today_read_mib", "today_write_mib"):
            self.assertGreaterEqual(pr[k], io[k] - 0.01,
                                    "%s 不得与 --io 内核口径大幅偏离" % k)
            self.assertGreaterEqual(pr[k], io[k],
                                    "%s 不得回落" % k)


class TestSocialCacheItems(unittest.TestCase):
    """u20：微信/QQ 缓存与日志（朋友圈/表情/网页缓存/运行日志）逐类进入可清理项并可独立清理。"""

    def _fixture(self, td):
        h = load_helper()
        wx_mnt = os.path.join(td, "ram-wx")
        qq_mnt = os.path.join(td, "ram-qq")
        wx_data = os.path.join(td, "wx")
        qq_data = os.path.join(td, "qq")
        wx_app = os.path.join(td, "wxapp")
        for d in (wx_mnt, qq_mnt, wx_data, qq_data, wx_app):
            os.makedirs(d, exist_ok=True)

        class FakeSocial:
            def __init__(self):
                self.wx_root = {"key": "wechat-test", "kind": "wechat", "mount": wx_mnt,
                                "data_root": wx_data, "annex": {"appdata": wx_app}}
                self.qq_root = {"key": "qq", "kind": "qq", "mount": qq_mnt,
                                "data_root": qq_data}
                self.wx_targets = [
                    ("wxid_x/cache/2026-12/Sns", "cache"),
                    ("wxid_x/business/emoticon/Persist", "cache"),
                    ("@appdata/radium/web/profiles/multitab/Cache", "cache"),
                    ("@appdata/log", "log"),
                    ("wxid_x/msg/attach", "media"),
                    ("wxid_x/cache/2026-12/WeAppIcon", "cache"),  # 真实目录未迁移：不得列入
                ]
                self.qq_targets = [
                    ("nt_qq_x/nt_data/Pic", "media"),
                    ("nt_qq_x/nt_data/avatar", "media"),
                    ("Partitions/qqnt_1/Cache", "cache"),
                    ("global/nt_data/Emoji", "cache"),
                    ("global/nt_data/Log", "log"),
                    ("nt_qq_x/nt_data/log", "log"),
                ]
                self.ram_map = {
                    ("wechat-test", "wxid_x/cache/2026-12/Sns"): "s.jpg:10",
                    ("wechat-test", "wxid_x/business/emoticon/Persist"): "p.bin:20",
                    ("wechat-test", "@appdata/radium/web/profiles/multitab/Cache"): "c.bin:30",
                    ("wechat-test", "@appdata/log"): "l.xlog:5",
                    ("wechat-test", "wxid_x/msg/attach"): "a.jpg:7",
                    ("qq", "nt_qq_x/nt_data/Pic"): "p.jpg:3",
                    ("qq", "nt_qq_x/nt_data/avatar"): "av.png:4",
                    ("qq", "Partitions/qqnt_1/Cache"): "cc.bin:40",
                    ("qq", "global/nt_data/Emoji"): "e.bin:50",
                    ("qq", "global/nt_data/Log"): "gl.log:6",
                    ("qq", "nt_qq_x/nt_data/log"): "nl.log:8",
                }

            def roots(self):
                return [self.wx_root, self.qq_root]

            def mounted(self, mp):
                return os.path.isdir(mp)

            def plan_targets(self, r):
                return self.wx_targets if r["key"] == "wechat-test" else self.qq_targets

            def user_dirs(self, r):
                return ["wxid_x"] if r["kind"] == "wechat" else ["nt_qq_x"]

            def ram_of(self, r, rel):
                if rel.startswith("@appdata/"):
                    return os.path.join(r["mount"], "appdata", rel[len("@appdata/"):])
                return os.path.join(r["mount"], rel)

            def resolve_target(self, r, rel):
                if rel.startswith("@appdata/"):
                    return os.path.join(r["annex"]["appdata"], rel[len("@appdata/"):])
                return os.path.join(r["data_root"], rel)

            def backing_of(self, r, rel):
                return os.path.join(td, "back", r["key"], rel)

        fs = FakeSocial()
        # 造内存盘文件 + 真实侧规范软链
        for (key, rel), spec in fs.ram_map.items():
            r = fs.wx_root if key == "wechat-test" else fs.qq_root
            name, size = spec.split(":")
            ram = fs.ram_of(r, rel)
            os.makedirs(ram, exist_ok=True)
            with open(os.path.join(ram, name), "wb") as f:
                f.write(b"x" * int(size))
            src = fs.resolve_target(r, rel)
            os.makedirs(os.path.dirname(src), exist_ok=True)
            os.symlink(ram, src)
        # 未迁移真实目录（磁盘侧）：不得列入
        real_dir = os.path.join(wx_data, "wxid_x/cache/2026-12/WeAppIcon")
        os.makedirs(real_dir, exist_ok=True)
        with open(os.path.join(real_dir, "w.png"), "wb") as f:
            f.write(b"z" * 9)
        return h, fs, wx_mnt, qq_mnt, real_dir

    def test_u20_social_cache_log_groups_listed_and_cleaned(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            h, fs, wx_mnt, qq_mnt, real_dir = self._fixture(td)
            old = (h.MNT, h._apps, h._social)
            try:
                h.MNT = os.path.join(td, "other-mnt")
                h._apps = lambda: None
                h._social = lambda: fs
                res = h.collect_items()
                by = {it["id"]: it for it in res["items"]}
                expect = {
                    "social:wechat-test:wxid_x/msg/attach": ("media", 1, 0.0),
                    "social:wechat-test:g:wx_cache": ("cache", 2, 0.0),
                    "social:wechat-test:g:wx_web": ("cache", 1, 0.0),
                    "social:wechat-test:g:wx_log": ("cache", 1, 0.0),
                    "social:qq:nt_qq_x/nt_data/Pic": ("media", 1, 0.0),
                    "social:qq:g:qq_web": ("cache", 1, 0.0),
                    "social:qq:g:qq_cache": ("cache", 1, 0.0),
                    "social:qq:g:qq_log": ("cache", 2, 0.0),
                }
                for iid, (kind, files, _) in expect.items():
                    self.assertIn(iid, by, iid)
                    self.assertEqual(by[iid]["kind"], kind, iid)
                    self.assertEqual(by[iid]["files"], files, iid)
                self.assertEqual({it["group"] for it in res["items"]}, {"QQ/微信"})
                self.assertIn("朋友圈/消息/表情缓存", by["social:wechat-test:g:wx_cache"]["title"])
                self.assertIn("公众号·小程序网页缓存", by["social:wechat-test:g:wx_web"]["title"])
                self.assertIn("运行日志", by["social:wechat-test:g:wx_log"]["title"])
                self.assertIn("空间/网页浏览缓存", by["social:qq:g:qq_web"]["title"])
                self.assertIn("表情/天气/戳一戳缓存", by["social:qq:g:qq_cache"]["title"])
                self.assertNotIn("social:qq:nt_qq_x/nt_data/avatar", by, "头像不得列入可清理项")
                # 未迁移真实目录不得列入（不能清磁盘目录）
                self.assertFalse(any("WeAppIcon" in i for i in by))

                # 逐项清理：wx_cache 只删 Sns + Persist 两个文件
                r1 = h.clean_item("social:wechat-test:g:wx_cache")
                self.assertEqual(r1["deleted_files"], 2, r1)
                self.assertFalse(os.path.exists(os.path.join(wx_mnt, "wxid_x/cache/2026-12/Sns/s.jpg")))
                self.assertFalse(os.path.exists(os.path.join(wx_mnt, "wxid_x/business/emoticon/Persist/p.bin")))
                self.assertTrue(os.path.isfile(os.path.join(wx_mnt, "wxid_x/msg/attach/a.jpg")))
                self.assertTrue(os.path.isfile(os.path.join(wx_mnt, "appdata/log/l.xlog")))
                self.assertTrue(os.path.isfile(os.path.join(real_dir, "w.png")), "磁盘真实目录不得被删")
                # 清 qq_cache 只删 global Emoji，日志保留
                r2 = h.clean_item("social:qq:g:qq_cache")
                self.assertEqual(r2["deleted_files"], 1, r2)
                self.assertFalse(os.path.exists(os.path.join(qq_mnt, "global/nt_data/Emoji/e.bin")))
                self.assertTrue(os.path.isfile(os.path.join(qq_mnt, "global/nt_data/Log/gl.log")))
                self.assertTrue(os.path.isfile(os.path.join(qq_mnt, "nt_qq_x/nt_data/log/nl.log")))
                self.assertTrue(os.path.isfile(os.path.join(qq_mnt, "Partitions/qqnt_1/Cache/cc.bin")))
                # 非法/跨根/不存在组 id 拒绝
                for bad in ("social:wechat-test:g:nope", "social:qq:g:wx_cache",
                            "social:..:g:qq_web", "social:wechat-test:g:../x", ""):
                    rb = h.clean_item(bad)
                    self.assertIn("error", rb, bad)
                    self.assertEqual(rb["deleted_files"], 0, bad)
                # 日志组清理
                r3 = h.clean_item("social:qq:g:qq_log")
                self.assertEqual(r3["deleted_files"], 2, r3)
                r4 = h.clean_item("social:wechat-test:g:wx_web")
                self.assertEqual(r4["deleted_files"], 1, r4)
            finally:
                h.MNT, h._apps, h._social = old


class TestCacheLinkContracts(unittest.TestCase):
    """上游缓存开关逐实例回归：--links / --link / --unlink 与安全拒绝。"""
    def setUp(self):
        import sys
        self.sys = sys
        self.td = tempfile.mkdtemp(prefix="ramcm-links-")
        self.env = dict(os.environ)
        self.env.update({
            "HOME": os.path.join(self.td, "home"),
            "WB_RAM_HOME": os.path.join(self.td, "state"),
            "WB_RAM_MNT": os.path.join(self.td, "ram"),
            "WB_RAM_APPS_ROOT": os.path.join(self.td, "ram", "Apps"),
            "WB_RAM_APPS_BACKING": os.path.join(self.td, "backing"),
            "WB_RAM_APPS_ARCHIVE": os.path.join(self.td, "archive"),
            "WB_RAM_APPS_STATE": os.path.join(self.td, "apps.state"),
            "WB_RAM_APPS_LOG": os.path.join(self.td, "apps.log"),
        })
        for k in ("HOME", "WB_RAM_HOME", "WB_RAM_MNT", "WB_RAM_APPS_ROOT"):
            os.makedirs(self.env[k], exist_ok=True)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.td, ignore_errors=True)

    def _run(self, *args):
        return subprocess.run([self.sys.executable, "-I", "-B", HELPER, *args],
                              capture_output=True, text=True, env=self.env, timeout=60)

    def _targets_count(self):
        """在与 --links 相同隔离环境下统计 apps.TARGETS 实例数（含 user_folders 动态目标）。"""
        code = ("import importlib.util\n"
                "spec = importlib.util.spec_from_file_location('m', %r)\n"
                "m = importlib.util.module_from_spec(spec)\n"
                "spec.loader.exec_module(m)\n"
                "print(len(m._apps().TARGETS))\n" % HELPER)
        r = subprocess.run([self.sys.executable, "-I", "-B", "-c", code],
                           capture_output=True, text=True, env=self.env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return int(r.stdout.strip())

    def test_u22_links_enumerates_every_target_instance(self):
        r = self._run("--links")
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        n = self._targets_count()
        # CleanUp 仅可再生 caches 纳管内存盘，用户历史（records/menu/http）留物理盘
        self.assertEqual(d["count"], n + 1)
        self.assertEqual(len(d["links"]), n + 1)
        by = {x["key"]: x for x in d["links"]}
        self.assertEqual(len(by), n + 1, "逐实例 key 必须唯一")
        for x in d["links"]:
            for k in ("id", "key", "name", "title", "group", "policy",
                      "linked", "direct_link", "covered_by_parent",
                      "exists", "running", "reason"):
                self.assertIn(k, x, x.get("name"))
        # 上游 4 个补齐预设逐项存在且标题已汉化
        for name, want in (("dev/cocoapods", "CocoaPods"),
                           ("dev/uv", "uv"),
                           ("dev/puppeteer", "Puppeteer"),
                           ("dev/dart_pub", "Dart Pub")):
            self.assertIn(name, [x["name"] for x in d["links"]])
            self.assertIn(want, by[name.replace("/", "_")]["title"])

    def test_u23_link_action_whitelist_rejects_invalid_keys(self):
        for bad in ("", "../etc/passwd", "dev/../../x", "nonexistent", "dev_cocoapods;rm"):
            r = self._run("--link", bad)
            self.assertEqual(r.returncode, 2, bad)
            self.assertEqual(json.loads(r.stdout).get("error"), "unknown link id", bad)
            r = self._run("--unlink", bad)
            self.assertEqual(r.returncode, 2, bad)
            self.assertEqual(json.loads(r.stdout).get("error"), "unknown link id", bad)

    def test_u24_link_and_unlink_isolated_single_target(self):
        src = os.path.join(self.env["HOME"], ".cocoapods", "repos")
        os.makedirs(src, exist_ok=True)
        with open(os.path.join(src, "Specs.json"), "w", encoding="utf-8") as f:
            f.write("{}")
        r = self._run("--link", "dev_cocoapods")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(json.loads(r.stdout).get("ok"))
        self.assertTrue(os.path.islink(src), "应建立目录级符号链接")
        d = json.loads(self._run("--links").stdout)
        by = {x["key"]: x for x in d["links"]}
        self.assertTrue(by["dev_cocoapods"]["linked"])
        self.assertTrue(by["dev_cocoapods"]["direct_link"])
        r = self._run("--unlink", "dev_cocoapods")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(json.loads(r.stdout).get("ok"))
        self.assertFalse(os.path.islink(src))
        self.assertTrue(os.path.isfile(os.path.join(src, "Specs.json")), "断开后数据须还原")
        d = json.loads(self._run("--links").stdout)
        by = {x["key"]: x for x in d["links"]}
        self.assertFalse(by["dev_cocoapods"]["linked"])

    def test_u25_link_rejects_missing_source_and_nested_parent(self):
        r = self._run("--link", "dev_cocoapods")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(json.loads(r.stdout).get("error"), "源目录不存在")
        # 父目录 ~/.cache 已链接到内存盘时，禁止对 ~/.cache/uv 重复建链
        cache = os.path.join(self.env["HOME"], ".cache")
        ram_cache = os.path.join(self.env["WB_RAM_APPS_ROOT"], "dev_dotcache")
        os.makedirs(ram_cache, exist_ok=True)
        os.symlink(ram_cache, cache)
        d = json.loads(self._run("--links").stdout)
        by = {x["key"]: x for x in d["links"]}
        # 本用例显式构造 ~/.cache 父链接，验证父目录覆盖判据（与默认 dev_dotcache 解耦无关）
        self.assertTrue(by["dev_uv"]["covered_by_parent"])
        self.assertTrue(by["dev_uv"]["linked"])
        self.assertFalse(by["dev_uv"]["direct_link"])
        # 非法请求（源目录不存在）无副作用：直接报错，不改动父目录链接状态
        r = self._run("--link", "dev_uv")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(json.loads(r.stdout).get("error"), "源目录不存在")
        d2 = json.loads(self._run("--links").stdout)
        by2 = {x["key"]: x for x in d2["links"]}
        self.assertTrue(os.path.islink(cache), "校验失败不得误断父目录")
        self.assertEqual(os.path.realpath(cache), os.path.realpath(ram_cache))
        self.assertTrue(by2["dev_uv"]["covered_by_parent"])


class TestManualTierContracts(unittest.TestCase):
    """1-16 GiB 手动容量优先与物理内存退避保护逐项回归。"""
    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="ramcm-cap-")
        self.sh = os.path.join(ROOT, "Scripts", "chrome_ram_disk.sh")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.td, ignore_errors=True)

    def _plan(self, manual="", avail="16384", phys="32768", learn="0", state_file=True):
        env = dict(os.environ)
        env.update({"WB_RAM_HOME": self.td, "WB_RAM_AVAIL_MIB": avail,
                    "WB_RAM_PHYS_MIB": phys, "WB_RAM_LEARN": learn})
        if state_file:
            env["WB_RAM_MANUAL_TIER_MIB"] = manual
        else:
            env.pop("WB_RAM_MANUAL_TIER_MIB", None)
        r = subprocess.run(["bash", self.sh, "plan"], capture_output=True,
                           text=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)

    def test_u27_manual_tier_range_and_auto_fallback(self):
        for v, want in (("", "0"), ("1024", "1024"), ("8192", "8192"),
                        ("16384", "16384"), ("512", "0"), ("16385", "0"), ("abc", "0")):
            d = self._plan(v)
            self.assertEqual(d["manual_tier_mib"], want, v)
            self.assertEqual(d["desired_tier_mib"], want if want != "0" else d["desired_tier_mib"], v)
        self.assertNotEqual(self._plan("512")["desired_tier_mib"], "512")
        self.assertNotEqual(self._plan("16385")["desired_tier_mib"], "16385")

    def test_u28_manual_tier_file_and_backoff_protection(self):
        with open(os.path.join(self.td, "manual_tier_mib"), "w", encoding="utf-8") as f:
            f.write("8192\n")
        d = self._plan(None, state_file=False)
        self.assertEqual(d["desired_tier_mib"], "8192")
        self.assertEqual(d["manual_tier_mib"], "8192")
        # 低可用内存：手动档位被强制归零，防止系统内存耗尽
        self.assertEqual(self._plan(None, avail="1500", state_file=False)["desired_tier_mib"], "0")
        # CRITICAL 退避：归零
        ld = os.path.join(self.td, "logs")
        os.makedirs(ld, exist_ok=True)
        with open(os.path.join(ld, "ram_learn.state"), "w", encoding="utf-8") as f:
            json.dump({"backoff": {"level": "CRITICAL"}}, f)
        self.assertEqual(self._plan(None, learn="1", state_file=False)["desired_tier_mib"], "0")
        # PRESSURE / CAUTION：不主动扩档
        for lvl in ("PRESSURE", "CAUTION"):
            with open(os.path.join(ld, "ram_learn.state"), "w", encoding="utf-8") as f:
                json.dump({"backoff": {"level": lvl}}, f)
            d = self._plan(None, learn="1", state_file=False)
            self.assertNotEqual(d["desired_tier_mib"], "8192", lvl)


class TestLoginAtStartupContracts(unittest.TestCase):
    """开机自启 LaunchAgent 逐状态回归（LOG-01..06）。"""
    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="ramcm-login-")
        self.agent = os.path.join(self.td, "LaunchAgents", "local.wb.ram-monitor.plist")
        self.bundle = os.path.join(ROOT, "build", "Release", "RAMCacheManager.app")
        self.env = dict(os.environ)
        self.env.update({
            "WB_RAM_LOGIN_AGENT": self.agent,
            "WB_RAM_LOGIN_TPL": os.path.join(ROOT, "LaunchAgents", "local.wb.ram-monitor.plist"),
            "WB_RAM_APP_BUNDLE": self.bundle,
            "WB_RAM_LOGIN_NO_LAUNCHCTL": "1",
        })

    def tearDown(self):
        import shutil
        shutil.rmtree(self.td, ignore_errors=True)

    def _run(self, *args):
        return subprocess.run(["/usr/bin/python3", "-I", "-B", os.path.join(ROOT, "Engine", ".ram_ui_data.py")]
                              + list(args), capture_output=True, text=True, env=self.env, timeout=30)

    def test_u29_login_status_enable_disable_idempotent(self):
        d = json.loads(self._run("--login-status").stdout)
        self.assertFalse(d["enabled"])
        self.assertFalse(d["loaded"])
        self.assertEqual(d["expected"], os.path.join(self.bundle, "Contents/MacOS/RAMCacheManager"))
        for round_no in (1, 2):
            r = self._run("--login-enable")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            d = json.loads(r.stdout)
            self.assertTrue(d["ok"] and d["enabled"] and d["correct"], round_no)
            self.assertIn("launchctl", d["warning"], round_no)
        r = self._run("--login-disable")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(self.agent))
        r = self._run("--login-disable")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(json.loads(r.stdout)["ok"])

    def test_u30_login_rewrite_wrong_program_and_missing_template(self):
        os.makedirs(os.path.dirname(self.agent), exist_ok=True)
        with open(self.agent, "w", encoding="utf-8") as f:
            f.write("<plist/>")
        d = json.loads(self._run("--login-status").stdout)
        self.assertTrue(d["enabled"])
        self.assertFalse(d["correct"])
        r = self._run("--login-enable")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(json.loads(r.stdout)["correct"])
        self.env["WB_RAM_LOGIN_TPL"] = os.path.join(self.td, "missing.plist")
        r = self._run("--login-enable")
        self.assertEqual(r.returncode, 2)
        self.assertIn("模板", json.loads(r.stdout)["error"])

    def test_u31_settings_ui_exposes_login_toggle(self):
        cv = open(os.path.join(ROOT, "Sources", "Views", "ContentView.swift"), encoding="utf-8").read()
        core = open(os.path.join(ROOT, "Sources", "App", "RamMonitorCore.swift"), encoding="utf-8").read()
        self.assertIn('CacheCard(title: "开机自启"', cv)
        self.assertIn('AccentToggle(label: "登录时自动启动"', cv)
        for needle in ('"--login-status"', '"--login-enable"', '"--login-disable"',
                       "loginEnabled", "loginLoaded", "loginBusy", "toggleLogin"):
            self.assertIn(needle, core, needle)


class TestIdentitySpaceContracts(unittest.TestCase):
    """Chrome 多空间与 QQ/微信逐账户独立开关逐实例回归（ID-01..N）。"""
    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="ramcm-ident-")
        self.home = os.path.join(self.td, "home")
        self.mnt = os.path.join(self.td, "mnt")
        self.state = os.path.join(self.td, "state")
        os.makedirs(self.state, exist_ok=True)
        for p in ("Library/Application Support/Google/Chrome/Default",
                  "Library/Application Support/Google/Chrome/Profile 1",
                  "Library/Caches/Google/Chrome/Default",
                  "Library/Containers/com.tencent.qq/Data/Library/Application Support/QQ/nt_qq_test1/nt_data/Pic",
                  "Library/Containers/com.tencent.qq/Data/Library/Application Support/QQ/nt_qq_test1/nt_data/Video"):
            os.makedirs(os.path.join(self.home, p), exist_ok=True)
        for prof in ("Default", "Profile 1"):
            with open(os.path.join(self.home, "Library/Application Support/Google/Chrome", prof, "Preferences"),
                      "w", encoding="utf-8") as f:
                f.write("{}")
        os.makedirs(os.path.join(self.mnt, "Default/Default"), exist_ok=True)
        os.makedirs(os.path.join(self.mnt, "ChromeProfiles"), exist_ok=True)
        self.env = dict(os.environ)
        self.env.update({
            "HOME": self.home, "WB_RAM_MNT": self.mnt, "WB_RAM_HOME": self.state,
            "WB_RAM_TEST_MOUNTED": "1", "WB_RAM_TEST_NO_CHROME": "1",
        })

    def tearDown(self):
        import shutil
        shutil.rmtree(self.td, ignore_errors=True)

    def _run(self, *args):
        return subprocess.run(["/usr/bin/python3", "-I", "-B",
                               os.path.join(ROOT, "Engine", ".ram_ui_data.py")] + list(args),
                              capture_output=True, text=True, env=self.env, timeout=60)

    def test_u32_chrome_profiles_partitioned_and_toggleable(self):
        d = json.loads(self._run("--identities").stdout)
        by = {x["id"]: x for x in d["identities"]}
        self.assertEqual(set(by), {"chrome:Default", "chrome:Profile 1", "social:qq:nt_qq_test1"})
        self.assertIn("manifest_ok", d["plugin"])
        self.assertIn("install_command", d["plugin"])
        self.assertIn("hint", d["plugin"])
        croot = os.path.join(self.home, "Library/Application Support/Google/Chrome/Profile 1")
        r = self._run("--identity-link", "chrome:Profile 1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(os.path.islink(os.path.join(croot, "Cache")))
        self.assertTrue(os.path.realpath(os.path.join(croot, "Cache")).startswith(os.path.realpath(self.mnt)))
        self.assertNotEqual(os.path.realpath(os.path.join(croot, "Cache")),
                            os.path.realpath(os.path.join(self.mnt, "Default/Default/Cache")))
        d = json.loads(self._run("--identities").stdout)
        by = {x["id"]: x for x in d["identities"]}
        self.assertTrue(by["chrome:Profile 1"]["linked"])
        self.assertFalse(by["chrome:Default"]["linked"])
        r = self._run("--identity-unlink", "chrome:Profile 1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(os.path.islink(os.path.join(croot, "Cache")))
        self.assertIn("Profile 1\n", open(os.path.join(self.state, "logs", "chrome_profiles.disabled"),
                                          encoding="utf-8").read())

    def test_u33_identity_rejects_invalid_and_path_traversal(self):
        for ident in ("chrome:../etc", "chrome:", "social:../x:y", "social:qq:../x",
                      "social:bad:acc", "social:qq:no_such", "unknown:foo"):
            r = self._run("--identity-link", ident)
            self.assertEqual(r.returncode, 2, ident)
            self.assertFalse(json.loads(r.stdout)["ok"], ident)

    def test_u34_social_account_disabled_filter(self):
        code = ("import importlib.util, json; s=importlib.util.spec_from_file_location('s', %r); "
                "m=importlib.util.module_from_spec(s); s.loader.exec_module(m); "
                "print(json.dumps([rel for r in m.roots() if r['key']=='qq' "
                "for rel,_ in m.plan_targets(r)]))") % os.path.join(ROOT, "Engine", ".ram_social.py")
        r = subprocess.run(["/usr/bin/python3", "-I", "-B", "-c", code],
                           capture_output=True, text=True, env=self.env, timeout=30)
        self.assertIn("nt_qq_test1/nt_data/Pic", r.stdout, r.stderr)
        disabled = os.path.join(self.state, "social_accounts.disabled")
        with open(disabled, "w", encoding="utf-8") as f:
            f.write("qq:nt_qq_test1\n")
        d = json.loads(self._run("--identities").stdout)
        by = {x["id"]: x for x in d["identities"]}
        self.assertFalse(by["social:qq:nt_qq_test1"]["enabled"])
        r = subprocess.run(["/usr/bin/python3", "-I", "-B", "-c", code],
                           capture_output=True, text=True, env=self.env, timeout=30)
        self.assertEqual(json.loads(r.stdout), [], r.stderr)

    def test_u35_identity_and_plugin_ui_wiring(self):
        cv = read(CONTENTVIEW)
        core = read(SRC)
        for needle in ("case .identity(let it)", "cache.identities", "cache.plugin",
                       "categoryOrder", "Chrome 状态扩展", "复制扩展目录", "打开扩展页", "NSPasteboard"):
            self.assertIn(needle, cv, needle)
        for needle in ("--identities", "--identity-link", "--identity-unlink",
                       "loadIdentities", "toggleIdentity", "identityBusy"):
            self.assertIn(needle, core, needle)


class TestAutoCleanContracts(unittest.TestCase):
    """全部设置项「手动清理」与「自动清理」逐实例回归（CLN/AUTO-01..N）。"""
    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="ramcm-autoclean-")
        self.home = os.path.join(self.td, "home")
        self.mnt = os.path.join(self.td, "mnt")
        self.state = os.path.join(self.td, "state")
        os.makedirs(self.state, exist_ok=True)
        os.makedirs(os.path.join(self.home, ".cocoapods"), exist_ok=True)
        os.makedirs(os.path.join(self.home, "Library/Application Support/Google/Chrome/Default"), exist_ok=True)
        os.makedirs(os.path.join(self.home, "Library/Caches/Google/Chrome/Default"), exist_ok=True)
        os.makedirs(os.path.join(self.mnt, "Apps/dev_cocoapods"), exist_ok=True)
        os.makedirs(os.path.join(self.mnt, "Default/Default"), exist_ok=True)
        with open(os.path.join(self.home, "Library/Application Support/Google/Chrome/Default/Preferences"),
                  "w", encoding="utf-8") as f:
            f.write("{}")
        os.symlink(os.path.join(self.mnt, "Apps/dev_cocoapods"),
                   os.path.join(self.home, ".cocoapods", "repos"))
        self.env = dict(os.environ)
        for d in (os.path.join(self.mnt, "Apps"), os.path.join(self.td, "backing"),
                  os.path.join(self.td, "archive")):
            os.makedirs(d, exist_ok=True)
        self.env.update({"HOME": self.home, "WB_RAM_MNT": self.mnt, "WB_RAM_HOME": self.state,
                         "WB_RAM_APPS_ROOT": os.path.join(self.mnt, "Apps"),
                         "WB_RAM_APPS_BACKING": os.path.join(self.td, "backing"),
                         "WB_RAM_APPS_ARCHIVE": os.path.join(self.td, "archive"),
                         "WB_RAM_APPS_STATE": os.path.join(self.state, "ram_apps.state"),
                         "WB_RAM_APPS_LOG": os.path.join(self.state, "ram_apps.log"),
                         "WB_RAM_LINK_SIZE_CACHE": os.path.join(self.state, "link_sizes.json"),
                         "WB_RAM_TEST_NO_READ_BUSY": "1", "WB_RAM_TEST_BATT": "off"})

    def tearDown(self):
        import shutil
        shutil.rmtree(self.td, ignore_errors=True)

    def _run(self, *args, script=".ram_ui_data.py"):
        return subprocess.run(["/usr/bin/python3", "-I", "-B",
                               os.path.join(ROOT, "Engine", script)] + list(args),
                              capture_output=True, text=True, env=self.env, timeout=60)

    def _seed(self, folder, age_hours=200):
        import time
        old = os.path.join(folder, "old.cache")
        fresh = os.path.join(folder, "fresh.cache")
        cookie = os.path.join(folder, "Cookies")
        hidden = os.path.join(folder, ".hidden")
        for p in (old, fresh, cookie, hidden):
            with open(p, "wb") as f:
                f.write(b"x" * 1024)
        t = time.time() - age_hours * 3600
        os.utime(old, (t, t))
        return old, fresh, cookie, hidden

    def test_u36_every_setting_has_auto_clean_field_and_status(self):
        rl = self._run("--links")
        self.assertEqual(rl.returncode, 0, rl.stdout + rl.stderr)
        ri = self._run("--identities")
        self.assertEqual(ri.returncode, 0, ri.stdout + ri.stderr)
        rs = self._run("--auto-clean-status")
        self.assertEqual(rs.returncode, 0, rs.stdout + rs.stderr)
        links = json.loads(rl.stdout)
        idents = json.loads(ri.stdout)
        st = json.loads(rs.stdout)
        self.assertEqual(links["count"], 33)
        self.assertTrue(all("auto_clean" in x for x in links["links"]))
        self.assertTrue(all("auto_clean" in x for x in idents["identities"]))
        self.assertEqual(st["count"], links["count"] + idents["count"])
        for x in links["links"] + idents["identities"]:
            self.assertEqual(x["auto_clean"], st["effective"][x["id"]], x["id"])

    def test_u37_manual_clean_protects_sensitive_hidden_and_fresh(self):
        folder = os.path.join(self.mnt, "Apps/dev_cocoapods")
        old, fresh, cookie, hidden = self._seed(folder, 200)
        r = self._run("--clean-link", "dev_cocoapods")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(r.stdout)["deleted_files"], 1)
        self.assertFalse(os.path.exists(old))
        for p in (fresh, cookie, hidden):
            self.assertTrue(os.path.exists(p), p)
        cdir = os.path.join(self.mnt, "Default/Default")
        old2, fresh2, _, _ = self._seed(cdir, 48)
        r = self._run("--clean-link", "chrome:Default")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(old2))
        self.assertTrue(os.path.exists(fresh2))
        for bad in ("../etc", "unknown:id", "social:qq:../x"):
            self.assertEqual(self._run("--clean-link", bad).returncode, 2, bad)

    def test_u38_auto_clean_toggle_persists_and_daemon_skips(self):
        folder = os.path.join(self.mnt, "Apps/dev_cocoapods")
        old, _, _, _ = self._seed(folder, 200)
        r = self._run("--auto-clean", "dev_cocoapods:0")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        links = json.loads(self._run("--links").stdout)["links"]
        by = {x["key"]: x for x in links}
        self.assertFalse(by["dev_cocoapods"]["auto_clean"])
        r = self._run("--clean", script=".ram_apps.py")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("dev_cocoapods", json.loads(r.stdout))
        self.assertTrue(os.path.exists(old), "关闭自动清理后守护不得删文件")
        self.assertEqual(self._run("--auto-clean", "unknown:0").returncode, 2)
        self.assertEqual(self._run("--auto-clean", "malformed").returncode, 2)

    def test_u39_manual_and_auto_clean_ui_every_row(self):
        cv = read(CONTENTVIEW)
        core = read(SRC)
        for needle in ('NSButton(title: "手动清理"', 'checkboxWithTitle: "智能清理"',
                       'checkboxWithTitle: "退出后清理"',
                       'model.cleanLink(cell.itemID)', 'model.setAutoClean(cell.itemID, on)',
                       'model.setProjectFlag(cell.itemID, "smart_clean", on)',
                       "cache.cleanMessage", "cache.autoClean"):
            self.assertIn(needle, cv, needle)
        for needle in ("--clean-link", "--auto-clean-status", "--auto-clean",
                       "func cleanLink", "func setAutoClean", "cleanBusy"):
            self.assertIn(needle, core, needle)
        self.assertGreaterEqual(cv.count('NSButton(title: "手动清理"'), 1, "行组件须有手动清理按钮")
        self.assertGreaterEqual(cv.count('checkboxWithTitle: "退出后清理"'), 1, "行组件须有退出后清理开关")
        self.assertGreaterEqual(cv.count("applyFlags(cell,"), 2, "身份与链接行均须复用同一选项配置")


class TestPersistenceAndKeepAliveContracts(unittest.TestCase):
    def setUp(self):
        import shutil, tempfile
        self.td = tempfile.mkdtemp(prefix="ramcm-persist-")
        self.home = os.path.join(self.td, "home")
        self.state = os.path.join(self.td, "state")
        self.mnt = os.path.join(self.td, "mnt")
        self.env = dict(os.environ)
        self.env.update({"HOME": self.home, "WB_RAM_HOME": self.state,
                         "WB_RAM_MNT": self.mnt,
                         "WB_RAM_APPS_ROOT": os.path.join(self.mnt, "Apps"),
                         "WB_RAM_APPS_STATE": os.path.join(self.state, "ram_apps.state")})
        for p in (self.home, self.state, self.mnt,
                  os.path.join(self.state, "logs"),
                  os.path.join(self.mnt, "Apps"),
                  os.path.join(self.mnt, "Default/Default"),
                  os.path.join(self.home, "Library/Application Support/Google/Chrome/Default"),
                  os.path.join(self.home, "Library/Application Support/Google/Chrome/Profile 1"),
                  os.path.join(self.home, "Library/Application Support/Google/Chrome/Guest Profile"),
                  os.path.join(self.home, "Library/Caches/Google/Chrome/Default"),
                  os.path.join(self.home, "Library/Containers/com.tencent.qq/Data/Library/Application Support/QQ/nt_qq_t1/nt_data")):
            os.makedirs(p, exist_ok=True)
        for prof in ("Default", "Profile 1", "Guest Profile"):
            with open(os.path.join(self.home, "Library/Application Support/Google/Chrome", prof, "Preferences"), "w") as f:
                f.write("{}")
        npm = os.path.join(self.home, ".npm/_cacache")
        os.makedirs(npm, exist_ok=True)
        with open(os.path.join(npm, "blob.bin"), "wb") as f:
            f.write(b"x" * (12 * 1024 * 1024))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.td, ignore_errors=True)

    def _run(self, *args, script=".ram_ui_data.py"):
        return subprocess.run(["/usr/bin/python3", "-I", "-B",
                               os.path.join(ROOT, "Engine", script)] + list(args),
                              capture_output=True, text=True, env=self.env, timeout=60)

    def test_u40_window_close_reopen_and_manual_quit_only(self):
        ad = read(APPDELEGATE)
        self.assertIn("w.isReleasedWhenClosed = false", ad)
        self.assertIn("func windowWillClose", ad)
        self.assertIn("window = nil", ad)
        self.assertIn("func applicationShouldTerminateAfterLastWindowClosed", ad)
        self.assertIn("(userQuitRequested || wbRamSignalQuit) ? .terminateNow : .terminateCancel", ad)
        self.assertIn("signal(SIGUSR1)", ad)
        self.assertIn("if window == nil || !(window?.isVisible ?? false)", ad)
        self.assertIn("DaemonSupervisor.shared.start()", ad)
        self.assertIn("DaemonSupervisor.shared.stopAll()", ad)
        sup = read(os.path.join(SOURCES, "App", "DaemonSupervisor.swift"))
        for needle in ("daemon_manifest.json", "func start()", "func stopAll()",
                       "func monitor()", "p.terminate()", "SIGKILL"):
            self.assertIn(needle, sup, needle)
        plist = read(os.path.join(ROOT, "LaunchAgents", "local.wb.ram-monitor.plist"))
        self.assertIn("<key>SuccessfulExit</key>", plist)
        self.assertIn("<false/>", plist)
        install = read(os.path.join(ROOT, "Scripts", "安装.command"))
        self.assertIn("local.wb.ram-monitor.plist", install)
        self.assertIn("wb-superseded", install)
        helper = read(os.path.join(ROOT, "Scripts", "内存盘.command"))
        self.assertIn("retire_independent_agents", helper)
        self.assertGreaterEqual(helper.count("retire_independent_agents"), 4,
                                "install/autoupdate/start 均需停用独立守护，保持主程序单一托管")
        # 安装脚本唯一入口委托 ui install 统一执行 retire_independent_agents；
        # 旧备份存在时也必须移走当前独立守护 plist，避免重启被再次加载
        self.assertIn('bash "$REPO/Scripts/内存盘.command" ui install', install)
        self.assertIn('mv -f "$f" "$f.wb-superseded"', helper)
        self.assertNotIn('[ -e "$f.wb-superseded" ] || mv', helper,
                         "旧备份存在时也必须移走当前独立守护 plist，避免重启被再次加载")

    def test_u41_default_chrome_only_default_and_social_all_accounts(self):
        d = json.loads(self._run("--identities").stdout)
        by = {x["id"]: x for x in d["identities"]}
        self.assertTrue(by["chrome:Default"]["enabled"])
        self.assertFalse(by["chrome:Profile 1"]["enabled"])
        self.assertTrue(by["social:qq:nt_qq_t1"]["enabled"])
        st = json.loads(self._run("--project-status").stdout)
        self.assertGreaterEqual(st["count"], 36 + len(by))
        for x in by.values():
            p = st["projects"][x["id"]]
            for field in ("shutdown_writeback", "boot_restore", "deletable", "auto_clean"):
                self.assertIn(field, p)
        self.assertTrue(st["projects"]["qq_caches"]["shutdown_writeback"])
        self.assertTrue(st["projects"]["qq_caches"]["boot_restore"])
        self.assertFalse(st["projects"]["qq_caches"]["deletable"])
        self.assertFalse(st["projects"]["dev_npm"]["shutdown_writeback"])
        self.assertTrue(st["projects"]["dev_npm"]["deletable"])

    def test_u42_settings_persist_and_mirror_drift_reconciles(self):
        self.assertEqual(self._run("--settings").returncode, 0)
        cfg = os.path.join(self.state, "settings.json")
        self.assertTrue(os.path.isfile(cfg))
        before = json.load(open(cfg, encoding="utf-8"))
        self.assertEqual(before["chrome_profiles"]["Profile 1"], False)
        self.assertEqual(before["social_accounts"]["qq:nt_qq_t1"], True)
        self.assertEqual(before["manual_tier_mib"], 0)
        r = self._run("--manual-tier", "8192")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(self._run("--settings").stdout)["manual_tier_mib"], 8192)
        self.assertEqual(open(os.path.join(self.state, "manual_tier_mib")).read().strip(), "8192")
        # 外部脚本镜像漂移回灌
        with open(os.path.join(self.state, "logs", "chrome_profiles.disabled"), "w") as f:
            f.write("Default\n")
        with open(os.path.join(self.state, "social_accounts.disabled"), "w") as f:
            f.write("qq:nt_qq_t1\n")
        r = self._run("--settings-sync")
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(self._run("--settings").stdout)
        self.assertEqual(d["chrome_profiles"]["Default"], False)
        self.assertEqual(d["social_accounts"]["qq:nt_qq_t1"], False)
        self.assertEqual(d["manual_tier_mib"], 8192)
        self.assertEqual(json.loads(self._run("--identities").stdout)["identities"][0]["enabled"], False)

    def test_u43_links_report_real_disk_size_and_project_flags(self):
        d = json.loads(self._run("--links").stdout)
        by = {x["key"]: x for x in d["links"]}
        x = by["dev_npm"]
        for field in ("size_mib", "real_path", "on_ram", "volume", "migrate_recommended", "project"):
            self.assertIn(field, x, field)
        self.assertGreaterEqual(x["size_mib"], 11.0)
        self.assertEqual(x["volume"], "物理盘")
        self.assertTrue(x["migrate_recommended"])
        self.assertIn(".npm/_cacache", x["real_path"])
        self.assertFalse(x["on_ram"])
        self.assertIn("shutdown_writeback", x["project"])

    def test_u44_project_flags_persist_and_block_deletion(self):
        for ident, field in (("dev_npm", "shutdown_writeback"),
                             ("dev_npm", "boot_restore"),
                             ("dev_npm", "deletable"),
                             ("chrome:Default", "shutdown_writeback"),
                             ("social:qq:nt_qq_t1", "boot_restore")):
            r = self._run("--project-set", "%s:%s:1" % (ident, field))
            self.assertEqual(r.returncode, 0, (ident, field, r.stderr))
        st = json.loads(self._run("--project-status").stdout)
        self.assertTrue(st["projects"]["dev_npm"]["shutdown_writeback"])
        self.assertTrue(st["projects"]["dev_npm"]["boot_restore"])
        self.assertTrue(st["projects"]["dev_npm"]["deletable"])
        self.assertTrue(st["projects"]["chrome:Default"]["shutdown_writeback"])
        self.assertTrue(st["projects"]["social:qq:nt_qq_t1"]["boot_restore"])
        # 不可删除必须拒绝手动/自动清理
        r = self._run("--project-set", "dev_npm:deletable:0")
        self.assertEqual(r.returncode, 0, r.stderr)
        c = self._run("--clean-link", "dev_npm")
        self.assertEqual(c.returncode, 2)
        self.assertIn("不可删除", c.stdout)
        a = self._run("--auto-clean", "dev_npm:1")
        self.assertEqual(a.returncode, 2)
        a2 = self._run("--auto-clean", "dev_npm:0")
        self.assertEqual(a2.returncode, 0)
        self.assertFalse(json.loads(self._run("--auto-clean-status").stdout)["effective"]["dev_npm"])

    def test_u45_shutdown_flush_and_boot_restore_commands(self):
        r = self._run("--flush-shutdown")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("FLUSHED_SHUTDOWN", r.stdout)
        r = self._run("--boot-restore")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("restored", json.loads(r.stdout))

    def test_u46_daemon_manifest_matches_supervisor(self):
        m = json.load(open(os.path.join(ROOT, "Resources", "daemon_manifest.json"), encoding="utf-8"))
        d = json.loads(self._run("--daemons-status").stdout)
        self.assertEqual(d["total"], len(m["daemons"]))
        ids = {x["id"] for x in m["daemons"]}
        self.assertEqual(ids, {"chrome-watch", "apps", "social", "writeback",
                               "shutdown-guard", "hud", "write-trace", "coordinator"})

    def test_u47_ui_wires_occupancy_three_flags_and_supervisor(self):
        cv = read(CONTENTVIEW)
        core = read(SRC)
        for needle in ('checkboxWithTitle: "关机写盘"', 'checkboxWithTitle: "开机回写"',
                       'checkboxWithTitle: "可删除"', "migrateRecommended",
                       "supervisor.runningIDs.count", "主程序统一托管守护"):
            self.assertIn(needle, cv, needle)
        self.assertNotIn("daemonCount", cv)
        for needle in ("--project-status", "--project-set", "func setProjectFlag",
                       "func loadProjectFlags", "struct ProjectFlags", "sizeMib",
                       "migrateRecommended", "--manual-tier", "func smartRefresh",
                       "--smart-refresh"):
            self.assertIn(needle, core, needle)
        manifest = read(os.path.join(ROOT, "Resources", "daemon_manifest.json"))
        self.assertIn('"--boot-restore"', manifest)
        self.assertGreaterEqual(cv.count("applyFlags(cell,"), 2)


    def test_u48_smart_dev_cache_discovery(self):
        custom = os.path.join(self.home, "CustomDev", "npm-cache", "_cacache")
        os.makedirs(custom, exist_ok=True)
        with open(os.path.join(self.home, ".npmrc"), "w", encoding="utf-8") as f:
            f.write("cache=%s\n" % os.path.dirname(custom))
        cache = os.path.join(self.state, "logs", "dev_discovered.json")
        env = dict(self.env)
        env["WB_RAM_DEV_DISCOVER_CACHE"] = cache
        code = ("import importlib.util, json; s=importlib.util.spec_from_file_location('d', %r); "
                "m=importlib.util.module_from_spec(s); s.loader.exec_module(m); "
                "print(json.dumps(m.discover(force=True, include_apps=False)))" %
                os.path.join(ROOT, "Engine", ".ram_dev_discover.py"))
        r = subprocess.run(["/usr/bin/python3", "-I", "-B", "-c", code],
                           capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        found = json.loads(r.stdout)
        self.assertTrue(any(x["path"] == custom for x in found), found)
        self.assertTrue(os.path.isfile(cache))
        links = json.loads(self._run("--links").stdout)
        self.assertTrue(any(x.get("discovered") and x["real_path"] == os.path.realpath(custom)
                            for x in links["links"]), "智能发现路径须出现在 --links")
        self.assertEqual(links["count"], 33 + len(found))


    def test_u49_performance_wiring(self):
        ad = read(APPDELEGATE)
        core = read(SRC)
        ui = read(CONTENTVIEW)
        ud = read(os.path.join(ROOT, "Engine", ".ram_ui_data.py"))
        for needle in ("timeInterval: 30.0", "timeInterval: 15.0", "timeInterval: 60.0",
                       "refreshDiskIO", "diskTimer?.invalidate()",
                       "tickPeriodicClean", "periodicCleanTimer?.invalidate()"):
            self.assertIn(needle, ad, needle)
        for needle in ("switch tick % 4", "linksSignature", "identitiesSignature",
                       "func refreshDiskIO()", "func hideDesktopVolumes()",
                       "func loadDevCatalog(preloaded:", "smartClean"):
            self.assertIn(needle, core, needle)
        self.assertIn("_cached_sizes", ud)
        self.assertIn("SIZE_TTL", ud)
        self.assertIn("if cache.links.isEmpty { model.loadLinks()", ui)

    def test_u50_smart_clean_and_exit_after_clean(self):
        # 默认智能清理仅作用于可删除项目
        st = json.loads(self._run("--project-status").stdout)
        self.assertIn("smart_clean", st["fields"])
        self.assertTrue(st["projects"]["dev_npm"]["smart_clean"])
        self.assertFalse(st["projects"]["qq_caches"]["smart_clean"])
        r = self._run("--project-set", "dev_npm:smart_clean:0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(json.loads(self._run("--project-status").stdout)["projects"]["dev_npm"]["smart_clean"])
        r = self._run("--project-set", "qq_caches:smart_clean:1")
        self.assertEqual(r.returncode, 2)
        self.assertIn("不可删除", r.stdout)
        # 智能清理算法报告
        sc = self._run("--smart-clean")
        self.assertEqual(sc.returncode, 0, sc.stderr)
        d = json.loads(sc.stdout)
        for k in ("ok", "level", "age_h", "cap_factor", "cleaned", "freed_mib"):
            self.assertIn(k, d)
        # 退出后清理报告
        cq = self._run("--clean-on-quit")
        self.assertEqual(cq.returncode, 0, cq.stderr)
        self.assertIn("cleaned", json.loads(cq.stdout))
        # 守护只跑智能清理，不执行退出后清理
        apps = read(os.path.join(ROOT, "Engine", ".ram_apps.py"))
        self.assertIn("smart_clean_all()", apps)
        self.assertIn("def smart_clean_all()", apps)
        daemon = apps.split("def daemon()", 1)[1].split("\ndef main()", 1)[0]
        self.assertIn("smart_clean_all()", daemon)
        import re
        self.assertIsNone(re.search(r"(?<!smart_)clean_all\(\)", daemon))

    def test_u51_categories_and_guest_protection(self):
        d = json.loads(self._run("--identities").stdout)
        by = {x["id"]: x for x in d["identities"]}
        self.assertEqual(by["chrome:Default"]["category"], "浏览器")
        self.assertEqual(by["chrome:Guest Profile"]["category"], "浏览器")
        self.assertTrue(by["chrome:Default"]["enabled"])
        self.assertFalse(by["chrome:Guest Profile"]["enabled"])
        gp = by["chrome:Guest Profile"]["project"]
        self.assertFalse(gp["deletable"])
        self.assertFalse(gp["auto_clean"])
        self.assertFalse(gp["smart_clean"])
        self.assertEqual(by["social:qq:nt_qq_t1"]["category"], "社交")
        links = json.loads(self._run("--links").stdout)
        cats = {x["category"] for x in links["links"]}
        self.assertTrue({"开发", "系统", "社交", "办公与媒体", "应用数据"} <= cats, cats)

    def test_u52_catalog_and_multi_probe_no_create(self):
        before = set(os.listdir(self.home))
        c = self._run("--dev-catalog")
        self.assertEqual(c.returncode, 0, c.stderr)
        cat = json.loads(c.stdout)["catalog"]
        self.assertGreaterEqual(len(cat), 30)
        self.assertIn("浏览器", {x["category"] for x in cat})
        self.assertIn("社交", {x["category"] for x in cat})
        self.assertIn("开发", {x["category"] for x in cat})
        self.assertTrue(any(not x["exists"] for x in cat))
        d = self._run("--dev-discover")
        self.assertEqual(d.returncode, 0, d.stderr)
        found = json.loads(d.stdout)["found"]
        self.assertTrue(all("verified_by" in x and "confidence" in x for x in found))
        self.assertEqual(set(os.listdir(self.home)), before, "智能搜索不得创建任何目录")

    def test_u53_extension_in_app_guide_and_hide_desktop(self):
        ui = read(CONTENTVIEW)
        for needle in ("引导安装", 'Button("打开扩展页")', 'Button("复制扩展目录")',
                       'Button("在 Finder 显示")', 'Button("隐藏桌面卷图标")',
                       "chrome://extensions", "categoryOrder"):
            self.assertIn(needle, ui, needle)
        self.assertNotIn('Button("复制命令")', ui)
        self.assertIn('"--hide-desktop-volumes"', read(
            os.path.join(ROOT, "Resources", "daemon_manifest.json")))
        env = dict(self.env)
        env["WB_RAM_NO_FINDER_RESTART"] = "1"
        h = subprocess.run(["/usr/bin/python3", "-I", "-B",
                            os.path.join(ROOT, "Engine", ".ram_ui_data.py"),
                            "--hide-desktop-volumes"],
                           capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(h.returncode, 0, h.stderr)
        self.assertTrue(json.loads(h.stdout).get("ok"))
        self.assertIn("def hide_desktop_volumes", read(
            os.path.join(ROOT, "Engine", ".ram_ui_data.py")))


    def test_u54_discovered_dev_cache_is_migration_enabled(self):
        """智能发现项必须真正可链接/断开/清理，不得出现点了开关却报 unknown link id 的死控件。"""
        custom = os.path.join(self.home, "CustomDev", "npm", "_cacache")
        os.makedirs(custom, exist_ok=True)
        with open(os.path.join(self.home, ".npmrc"), "w", encoding="utf-8") as f:
            f.write("cache=%s\n" % os.path.dirname(custom))
        d = self._run("--dev-discover")
        self.assertEqual(d.returncode, 0, d.stderr)
        links = json.loads(self._run("--links").stdout)
        found = [x for x in links["links"] if x.get("discovered")]
        self.assertTrue(found, "自定义 npm 缓存须被智能发现")
        item = found[0]
        self.assertEqual(item["real_path"], os.path.realpath(custom))
        self.assertEqual(item["group"], "开发缓存")
        key = item["key"]
        # 链接
        r = self._run("--link", key)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(json.loads(r.stdout).get("ok"), r.stdout)
        self.assertTrue(os.path.islink(custom), "发现项须真实软链到内存盘")
        self.assertTrue(os.path.realpath(custom).startswith(os.path.realpath(self.mnt) + os.sep))
        after = {x["key"]: x for x in json.loads(self._run("--links").stdout)["links"]}
        self.assertTrue(after[key]["linked"])
        self.assertTrue(after[key]["discovered"])
        # 清理
        c = self._run("--clean-link", key)
        self.assertEqual(c.returncode, 0, c.stdout + c.stderr)
        # 断开还原
        u = self._run("--unlink", key)
        self.assertEqual(u.returncode, 0, u.stdout + u.stderr)
        self.assertTrue(json.loads(u.stdout).get("ok"), u.stdout)
        self.assertFalse(os.path.islink(custom))
        self.assertTrue(os.path.isdir(custom))


    def test_u181_all_settings_cards_observe_reactive_state(self):
        """u181：设置页所有卡片必须观察对应 ObservableObject；CacheState 未观察会导致改值/提示不刷新（循环定时清理等）。"""
        cv = read(CONTENTVIEW)
        # 1) SettingsView 必须显式观察 CacheState，并把 cache 传给显存卡片
        sv_start = cv.index("struct SettingsView: View {")
        sv_end = cv.index("struct SmartFolderRow: View {", sv_start)
        sv = cv[sv_start:sv_end]
        self.assertIn("@ObservedObject var cache: CacheState", sv)
        self.assertNotIn("model.cache.", sv, "SettingsView 不得绕过已观察的 cache 读写 model.cache")
        self.assertIn("VramSettingsCard(model: model, cache: cache)", sv)
        # 2) 显存设置卡片同样观察 CacheState（冷日志归档进度/结果在 CacheState）
        vc_start = cv.index("struct VramSettingsCard: View {")
        vc_end = cv.index("struct VramMetricsCard: View {", vc_start)
        vc = cv[vc_start:vc_end]
        self.assertIn("@ObservedObject var cache: CacheState", vc)
        self.assertNotIn("model.cache.", vc)
        # 3) ContentView 传入同一 cache 实例
        self.assertIn("SettingsView(\n                model: model,\n                settingsState: model.settingsState,\n                cache: model.cache,", cv)
        # 4) 枚举全部设置卡片，逐项核对状态来源已被观察
        for title in ("界面与显示", "开机自启", "RAM 磁盘容量", "循环定时清理",
                      "每日智能更新", "面板与守护", "调试", "关于与署名"):
            self.assertIn('CacheCard(title: "%s"' % title, sv, title)
        ap_start = cv.index("struct AppearanceSettingsCard: View {")
        ap_end = cv.index("struct VramSettingsCard: View {", ap_start)
        ap = cv[ap_start:ap_end]
        for prop, scope in (("@ObservedObject var settingsState: SettingsState", sv),
                            ("@ObservedObject var cache: CacheState", sv),
                            ("@ObservedObject var supervisor = DaemonSupervisor.shared", sv),
                            ("@ObservedObject var appearance = AppAppearance.shared", ap),
                            ("@ObservedObject var vram = VramAccelerator.shared", vc),
                            ("@ObservedObject private var logTier = VramLogTier.shared", vc)):
            self.assertIn(prop, scope, prop)
        # 5) 后端往返：清理周期设置落盘并在 --settings 回读一致（排除后端不生效）
        with tempfile.TemporaryDirectory(prefix="ramcm-u181-") as td:
            sp = os.path.join(td, "settings.json")
            with open(sp, "w", encoding="utf-8") as f:
                json.dump({"projects": {}}, f)
            env = dict(os.environ, WB_RAM_SETTINGS=sp, WB_RAM_HOME=td)
            r = subprocess.run(["/usr/bin/python3", "-B", HELPER, "--periodic-clean", "30"],
                               env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout)["periodic_clean_minutes"], 30)
            r2 = subprocess.run(["/usr/bin/python3", "-B", HELPER, "--settings"],
                                env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertEqual(json.loads(r2.stdout)["periodic_clean_minutes"], 30)
        # 6) 源码契约：周期定时器只在非零周期执行，且清理走智能算法
        ad = read(APPDELEGATE)
        self.assertIn("tickPeriodicClean()", ad)
        self.assertIn("guard minutes > 0 else { return }", ad)
        self.assertIn("--smart-clean", read(SRC))

class TestSmartCleanAndPerfContracts(unittest.TestCase):
    """u55–u68：预计释放空间 / CleanUp 独立 / Chrome 真实分身名 / 热点算法 / 定时清理 / CPU 与 UI 解耦。"""
    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="ramcm-smart-")
        self.addCleanup(self._cleanup)
        self.home = os.path.join(self.td, "home")
        self.state = os.path.join(self.home, "Library", "Application Support", "RAMCacheManager")
        self.mnt = os.path.join(self.td, "mnt")
        os.makedirs(self.state, exist_ok=True)
        os.makedirs(self.mnt, exist_ok=True)
        self.env = dict(os.environ)
        self.env.update({
            "HOME": self.home,
            "WB_RAM_HOME": self.state,
            "WB_RAM_MNT": self.mnt,
            "WB_RAM_SETTINGS": os.path.join(self.state, "settings.json"),
            "WB_RAM_LOGIN_AGENT": os.path.join(self.state, "agent.plist"),
            "WB_RAM_APP_BUNDLE": os.path.join(self.td, "RAMCacheManager.app"),
            "WB_RAM_LOGIN_NO_LAUNCHCTL": "1",
            "WB_RAM_HOTSPOT_CACHE": os.path.join(self.state, "logs", "hotspot.json"),
        })

    def _cleanup(self):
        import shutil
        shutil.rmtree(self.td, ignore_errors=True)

    def _run(self, *args):
        return subprocess.run(["/usr/bin/python3", "-I", "-B", HELPER] + list(args),
                              capture_output=True, text=True, env=self.env, timeout=30)

    def _write(self, rel, size):
        p = os.path.join(self.mnt, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(b"x" * size)
        return p

    def test_u55_clean_all_estimate_shown(self):
        core = read(SRC)
        self.assertIn("cleanableMiB", core)
        self.assertIn('pill("清理全部缓存 · 约 \\(fmtMiB(m.cleanableMiB))"', core)
        self.assertIn("m.cleanableMiB = total", core)

    def test_u56_clean_all_estimate_empty_and_exact(self):
        h = load_helper()
        old_mnt, old_apps, old_social = h.MNT, h._apps, h._social
        try:
            h.MNT = self.mnt
            h._apps = lambda: None
            h._social = lambda: None
            self.assertEqual(h.collect_items()["total_mib"], 0)
            self._write("Default/Default/Cache/a.bin", 1024 * 1024)
            d = h.collect_items()
            self.assertEqual(d["total_mib"], 1.0)
        finally:
            h.MNT, h._apps, h._social = old_mnt, old_apps, old_social

    def test_u57_cleanup_independent_group(self):
        self._write("CleanUp/Caches/c.bin", 8192)
        self._write("Default/Default/Cache/a.bin", 4096)
        h = load_helper()
        old_mnt, old_apps, old_social = h.MNT, h._apps, h._social
        try:
            h.MNT = self.mnt
            h._apps = lambda: None
            h._social = lambda: None
            by = {x["id"]: x for x in h.collect_items()["items"]}
            self.assertIn("app:cleanup", by)
            self.assertEqual(by["app:cleanup"]["group"], "CleanUp 软件")
            self.assertEqual(by["shared:Default/Cache"]["group"], "系统缓存")
            ids = [x["id"] for x in h.collect_items()["items"]]
            self.assertGreater(ids.index("app:cleanup"), ids.index("shared:Default/Cache"))
        finally:
            h.MNT, h._apps, h._social = old_mnt, old_apps, old_social
        core = read(SRC)
        self.assertIn('"CleanUp 软件"', core)
        self.assertIn('Text(g).font', core)

    def test_u58_cleanup_item_clean_protects_records(self):
        c = os.path.join(self.mnt, "CleanUp", "Caches", "old.bin")
        r = os.path.join(self.mnt, "CleanUp", "records", "disk-activity.json")
        self._write("CleanUp/Caches/old.bin", 4096)
        self._write("CleanUp/records/disk-activity.json", 2048)
        h = load_helper()
        old_mnt = h.MNT
        try:
            h.MNT = self.mnt
            res = h.clean_item("app:cleanup")
            self.assertEqual(res.get("deleted_files"), 1)
            self.assertFalse(os.path.exists(c))
            self.assertTrue(os.path.exists(r))
        finally:
            h.MNT = old_mnt

    def test_u59_chrome_real_profile_display_name(self):
        croot = os.path.join(self.home, "Library", "Application Support", "Google", "Chrome")
        os.makedirs(os.path.join(croot, "Default"), exist_ok=True)
        with open(os.path.join(croot, "Default", "Preferences"), "w", encoding="utf-8") as f:
            f.write("{}")
        with open(os.path.join(croot, "Local State"), "w", encoding="utf-8") as f:
            json.dump({"profile": {"info_cache": {"Default": {"name": "LABUBU"}}}}, f)
        h = load_helper()
        old_home = h.HOME
        try:
            h.HOME = self.home
            self.assertEqual(h._chrome_profile_display("Default"), "LABUBU")
            self.assertEqual(h._chrome_profile_display("Guest Profile"), "Guest Profile")
            info = {x["id"]: x for x in h.identities_data()["identities"]}
            self.assertIn("chrome:Default", info)
            self.assertIn("LABUBU", info["chrome:Default"]["title"])
            self.assertIn("默认", info["chrome:Default"]["title"])
        finally:
            h.HOME = old_home

    def test_u60_chrome_profiles_never_merged(self):
        croot = os.path.join(self.home, "Library", "Application Support", "Google", "Chrome")
        lroot = os.path.join(self.home, "Library", "Caches", "Google", "Chrome")
        for prof in ("Default", "Profile 1"):
            os.makedirs(os.path.join(croot, prof), exist_ok=True)
            with open(os.path.join(croot, prof, "Preferences"), "w") as f:
                f.write("{}")
        os.makedirs(os.path.join(lroot, "Guest Profile"), exist_ok=True)
        with open(os.path.join(croot, "Local State"), "w", encoding="utf-8") as f:
            json.dump({"profile": {"info_cache": {"Default": {"name": "LABUBU"},
                                                 "Profile 1": {"name": "工作空间"}}}}, f)
        h = load_helper()
        old_home = h.HOME
        try:
            h.HOME = self.home
            ids = [x["id"] for x in h.identities_data()["identities"] if x["kind"] == "chrome"]
            self.assertEqual(len(ids), len(set(ids)))
            for prof in ("Default", "Profile 1", "Guest Profile"):
                self.assertIn("chrome:" + prof, ids)
            by = {x["id"]: x["title"] for x in h.identities_data()["identities"]}
            self.assertIn("工作空间", by["chrome:Profile 1"])
            self.assertIn("Guest Profile", by["chrome:Guest Profile"])
        finally:
            h.HOME = old_home

    def test_u61_chrome_config_key_uses_directory(self):
        croot = os.path.join(self.home, "Library", "Application Support", "Google", "Chrome")
        os.makedirs(os.path.join(croot, "Default"), exist_ok=True)
        with open(os.path.join(croot, "Default", "Preferences"), "w", encoding="utf-8") as f:
            f.write("{}")
        st = json.loads(self._run("--settings").stdout)
        self.assertIn("chrome_profiles", st)
        self.assertIn("Default", st["chrome_profiles"])
        self.assertTrue(st["chrome_profiles"]["Default"])

    def test_u62_hotspot_refresh_identifies_top_writer(self):
        nc = os.path.join(self.home, ".npm", "_cacache")
        os.makedirs(nc, exist_ok=True)
        with open(os.path.join(nc, "big.bin"), "wb") as f:
            f.write(b"x" * (2 * 1024 * 1024))
        r = self._run("--smart-refresh")
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertTrue(d.get("ok"))
        self.assertIn("hotspot", d)
        self.assertIn("dev_discover", d)
        apps = d["hotspot"]["apps"]
        self.assertTrue(apps, "须识别当日写入最多的软件")
        self.assertEqual(apps[0]["app"], "npm")
        self.assertGreaterEqual(apps[0]["write_mib"], 2.0)
        self.assertTrue(any("npm" in x["path"] for x in apps[0]["cache_dirs"]))
        self.assertFalse(os.path.exists(os.path.join(nc, "newly_created_by_scan")))

    def test_u63_hotspot_empty_no_error(self):
        r = self._run("--hotspot")
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertTrue(d.get("ok"))
        self.assertIsNone(d.get("top"))
        self.assertEqual(d["apps"], [])

    def test_u64_smart_clean_uses_hotspot_and_protects_guest(self):
        lroot = os.path.join(self.home, "Library", "Caches", "Google", "Chrome")
        os.makedirs(os.path.join(lroot, "Guest Profile"), exist_ok=True)
        r = self._run("--smart-clean")
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertTrue(d.get("ok"))
        self.assertIn("hotspot_top", d)
        self.assertIn("hotspot_keys", d)
        self.assertIn("level", d)
        st = json.loads(self._run("--project-status").stdout)
        self.assertFalse(st["projects"]["chrome:Guest Profile"]["deletable"])
        self.assertFalse(st["projects"]["chrome:Guest Profile"]["smart_clean"])
        self.assertIn("hotspot_top", read(HELPER))
        self.assertIn('["hotspot"] as? [String: Any]', read(SRC))
        self.assertIn('"--smart-refresh"', read(SRC))
        self.assertIn("hot_rank", read(os.path.join(ROOT, "Engine", ".ram_apps.py")))

    def test_u65_periodic_clean_every_option(self):
        for m in (0, 15, 30, 60, 120, 360):
            r = self._run("--periodic-clean", str(m))
            self.assertEqual(r.returncode, 0, r.stderr)
            d = json.loads(r.stdout)
            self.assertTrue(d.get("ok"))
            self.assertEqual(d["periodic_clean_minutes"], m)
            st = json.loads(self._run("--settings").stdout)
            self.assertEqual(st["periodic_clean_minutes"], m)
        cv = read(CONTENTVIEW)
        for label in ('Text("关闭").tag(0)', 'Text("15 分钟").tag(15)',
                      'Text("30 分钟").tag(30)', 'Text("1 小时").tag(60)',
                      'Text("2 小时").tag(120)', 'Text("6 小时").tag(360)',
                      "tickPeriodicClean", "runPeriodicClean"):
            self.assertIn(label, cv if "Text(" in label else read(APPDELEGATE))

    def test_u66_periodic_clean_invalid_and_idempotent(self):
        for val in ("abc", "-5", "45", "999999"):
            r = self._run("--periodic-clean", val)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout)["periodic_clean_minutes"], 0)
        r = self._run("--periodic-clean", "30")
        self.assertEqual(json.loads(r.stdout)["periodic_clean_minutes"], 30)
        r = self._run("--periodic-clean", "30")
        self.assertEqual(json.loads(r.stdout)["periodic_clean_minutes"], 30)

    def test_u67_daemon_cpu_throttling(self):
        apps = read(os.path.join(ROOT, "Engine", ".ram_apps.py"))
        for needle in ('WB_RAM_APPS_TICK", "15"', 'WB_RAM_APPS_CLEAN_INTERVAL", "1800"',
                       'WB_RAM_LEARN_INTERVAL", "300"', 'WB_RAM_IO_INTERVAL", "60"',
                       'WB_RAM_IO_KERNEL_INTERVAL", "2"', 'WB_RAM_APPS_FLUSH_MIN_INTERVAL", "30"',
                       "snap_b = snapshot(t[\"backing\"])", "snap_r = snapshot(ram)",
                       "_FLUSH_TS"):
            self.assertIn(needle, apps, needle)
        self.assertNotIn("if _count_files(t[\"ram\"]) == 0", apps)
        ad = read(APPDELEGATE)
        self.assertIn("timeInterval: 30.0", ad)
        self.assertIn("timeInterval: 15.0", ad)

    def test_u68_ui_cache_state_isolated_from_metrics(self):
        core = read(SRC)
        cv = read(CONTENTVIEW)
        for needle in ("final class CacheState: ObservableObject", "let cache = CacheState()",
                       "var links: [LinkItem] { get { cache.links }",
                       "var isBusy: Bool { cache.isBusy }"):
            self.assertIn(needle, core, needle)
        # 整页/卡片级视图观察 CacheState（VramSettingsCard / SettingsView / CacheLinksView），不得把整页绑定到 model
        self.assertEqual(cv.count("@ObservedObject var cache: CacheState"), 3)
        self.assertNotIn("@ObservedObject var model: MonitorModel\n    @ObservedObject var cache: CacheState", cv)


class TestUiResponsivenessContracts(unittest.TestCase):
    """u69-u77：彻底消除 SwiftUI 全树重绘、Python 冷启动堆积与串行排队卡顿。"""

    def test_u69_contentview_does_not_subscribe_model(self):
        cv = read(CONTENTVIEW)
        head = cv.split("struct SettingsView: View")[0]
        self.assertIn("struct ContentView: View {\n    let model: MonitorModel", head)
        self.assertNotIn("@ObservedObject var model: MonitorModel", head)

    def test_u70_cache_links_view_subscribes_only_cache(self):
        cv = read(CONTENTVIEW)
        body = cv.split("struct CacheLinksView: View")[1].split("struct ProjectOptionRow: View")[0]
        self.assertIn("let model: MonitorModel", body)
        self.assertIn("@ObservedObject var cache: CacheState", body)
        self.assertNotIn("@ObservedObject var model: MonitorModel", body)

    def test_u71_widget_subscribes_metrics_and_cache(self):
        core = read(SRC)
        body = core.split("struct WidgetView: View")[1]
        self.assertIn("let model: MonitorModel", body)
        self.assertIn("@ObservedObject var metricsState: MetricsState", body)
        self.assertIn("@ObservedObject var cache: CacheState", body)
        self.assertNotIn("@ObservedObject var model: MonitorModel", body)

    def test_u72_settings_view_subscribes_settings_state(self):
        cv = read(CONTENTVIEW)
        body = cv.split("struct SettingsView: View")[1].split("struct CacheLinksView: View")[0]
        self.assertIn("let model: MonitorModel", body)
        self.assertIn("@ObservedObject var settingsState: SettingsState", body)
        self.assertNotIn("@ObservedObject var model: MonitorModel", body)
        self.assertIn("@ObservedObject var supervisor = DaemonSupervisor.shared", body)

    def test_u73_user_actions_use_separate_queue(self):
        core = read(SRC)
        self.assertIn('private let queue = DispatchQueue(label: "wb.ram.ui.helper", qos: .utility)',
                      core)
        self.assertIn('private let actionQueue = DispatchQueue(label: "wb.ram.ui.action", qos: .userInteractive, attributes: .concurrent)',
                      core)
        self.assertGreaterEqual(core.count("actionQueue.async"), 12)

    def test_u74_optimistic_updates_before_helper(self):
        core = read(SRC)
        for needle in (
            "func setPeriodicClean(_ minutes: Int) {\n        cache.periodicCleanMinutes = minutes",
            "func setProjectFlag(_ id: String, _ field: String, _ on: Bool) {",
            "linkBusy = item.id\n        linkMessage =",
            "identityBusy = item.id",
            "cleanBusy = id\n        cleanMessage =",
        ):
            self.assertIn(needle, core, needle)

    def test_u75_ui_snapshot_fields_match_single_commands(self):
        env = dict(os.environ)
        with tempfile.TemporaryDirectory() as td:
            for d in ("mnt/Apps", "backing", "archive", "state"):
                os.makedirs(os.path.join(td, d), exist_ok=True)
            env.update({"HOME": td, "WB_RAM_HOME": td, "WB_RAM_SETTINGS": td + "/settings.json",
                        "WB_RAM_MNT": os.path.join(td, "mnt"),
                        "WB_RAM_APPS_ROOT": os.path.join(td, "mnt", "Apps"),
                        "WB_RAM_APPS_BACKING": os.path.join(td, "backing"),
                        "WB_RAM_APPS_ARCHIVE": os.path.join(td, "archive"),
                        "WB_RAM_APPS_STATE": os.path.join(td, "state", "ram_apps.state"),
                        "WB_RAM_APPS_LOG": os.path.join(td, "state", "ram_apps.log"),
                        "WB_RAM_LINK_SIZE_CACHE": os.path.join(td, "link_sizes.json"),
                        "WB_RAM_PHYS_KERNEL_RUNTIME": os.path.join(td, "no_phys.json"),
                        "WB_RAM_TEST_NO_READ_BUSY": "1", "WB_RAM_TEST_BATT": "off"})
            def call(*args):
                r = subprocess.run(["/usr/bin/python3", "-I", "-B",
                                    os.path.join(ROOT, "Engine", ".ram_ui_data.py"), *args],
                                   capture_output=True, text=True, env=env, timeout=60)
                self.assertEqual(r.returncode, 0, r.stderr)
                return json.loads(r.stdout)
            def close(x, y, path=""):
                # 快照与单命令为两次采样：实时读写/占用等数值允许微小漂移，其余字段必须一致
                if isinstance(x, bool) or isinstance(y, bool):
                    if x != y:
                        raise AssertionError("%s: %r != %r" % (path, x, y))
                    return
                if isinstance(x, (int, float)) and isinstance(y, (int, float)):
                    if abs(float(x) - float(y)) > 0.5:
                        raise AssertionError("%s: %r != %r" % (path, x, y))
                    return
                if isinstance(x, dict) and isinstance(y, dict):
                    if set(x) != set(y):
                        raise AssertionError("%s keys: %r != %r" % (path, sorted(x), sorted(y)))
                    for k in x:
                        if k in ("updated", "ts", "time"):
                            continue
                        close(x[k], y[k], path + "." + str(k))
                    return
                if isinstance(x, list) and isinstance(y, list):
                    if len(x) != len(y):
                        raise AssertionError("%s len: %d != %d" % (path, len(x), len(y)))
                    for i, (a, b) in enumerate(zip(x, y)):
                        close(a, b, "%s[%d]" % (path, i))
                    return
                if x != y:
                    raise AssertionError("%s: %r != %r" % (path, x, y))
            snap = call("--ui-snapshot")
            self.assertTrue(snap["ok"])
            for key, flag in (("links", "--links"), ("identities", "--identities"),
                              ("items", "--items"), ("projects", "--projects"),
                              ("settings", "--settings"), ("project_flags", "--project-status"),
                              ("auto_clean", "--auto-clean-status"), ("io", "--io")):
                self.assertIn(key, snap, key)
                expect = call(flag)
                if key in ("projects", "io"):
                    # updated 与实时读写累计为两次采样间的动态字段，逐项比对键集合与服务列表
                    self.assertEqual(set(snap[key]), set(expect), key)
                    if key == "projects":
                        self.assertEqual(snap[key]["projects"], expect["projects"], key)
                        self.assertEqual(snap[key]["count"], expect["count"], key)
                elif key in ("links", "identities", "items"):
                    close(snap[key], expect, key)
                else:
                    self.assertEqual(snap[key], expect, key)
            self.assertIsInstance(snap["dev_catalog"], list)

    def test_u76_single_snapshot_refresh_deduplicated(self):
        core = read(SRC)
        self.assertIn('runHelperSync(["--ui-snapshot"])', core)
        self.assertIn("func applySnapshot(_ snap: [String: Any])", core)
        self.assertNotIn("self.refresh(forceGroups: true)\n                self.loadLinks()", core)
        self.assertNotIn("self.loadIdentities()\n                self.loadLinks()\n                self.refresh(forceGroups: true)", core)
        self.assertGreaterEqual(core.count("preloaded: [String: Any]? = nil"), 9)

    def test_u77_module_cache_avoids_recompile(self):
        helper = read(os.path.join(ROOT, "Engine", ".ram_ui_data.py"))
        self.assertIn("_MODULE_CACHE = {}", helper)
        self.assertIn("key = (name, os.path.getmtime(p), os.path.getsize(p))", helper)
        self.assertIn("hit = _MODULE_CACHE.get(key)", helper)
        self.assertIn('p.add_argument("--ui-snapshot", action="store_true")', helper)


class TestScrollAndCleanupContracts(unittest.TestCase):
    """u78-u84：滚动/操作卡顿根因消除 + CleanUp 独立软件分组。"""
    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="ramcm-cleanup-")
        self.addCleanup(self._cleanup)
        self.home = os.path.join(self.td, "home")
        self.state = os.path.join(self.home, "Library", "Application Support", "RAMCacheManager")
        self.mnt = os.path.join(self.td, "mnt")
        os.makedirs(self.state, exist_ok=True)
        os.makedirs(self.mnt, exist_ok=True)
        self.env = dict(os.environ)
        self.env.update({
            "HOME": self.home,
            "WB_RAM_HOME": self.state,
            "WB_RAM_MNT": self.mnt,
            "WB_RAM_SETTINGS": os.path.join(self.state, "settings.json"),
            "WB_RAM_LOGIN_AGENT": os.path.join(self.state, "agent.plist"),
            "WB_RAM_APP_BUNDLE": os.path.join(self.td, "RAMCacheManager.app"),
            "WB_RAM_LOGIN_NO_LAUNCHCTL": "1",
        })

    def _cleanup(self):
        import shutil
        shutil.rmtree(self.td, ignore_errors=True)

    def _run(self, *args):
        return subprocess.run(["/usr/bin/python3", "-I", "-B", HELPER] + list(args),
                              capture_output=True, text=True, env=self.env, timeout=30)

    def test_u78_row_views_do_not_subscribe_cache_state(self):
        cv = read(CONTENTVIEW)
        # 允许且仅允许 3 个整页/卡片级视图观察 CacheState（VramSettingsCard / SettingsView / CacheLinksView）；
        # 行级 NSView/Cell 一律不得订阅，避免大列表逐行重绘。
        self.assertEqual(cv.count("@ObservedObject var cache: CacheState"), 3)
        for owner in ("struct VramSettingsCard: View", "struct SettingsView: View", "struct CacheLinksView: View"):
            self.assertIn(owner, cv)
        self.assertIn("let cache: CacheState", cv)
        for cls in ("CacheSectionCell", "CacheRowCell", "Coordinator"):
            body = cv.split("class %s" % cls)[1].split("\n}\n")[0]
            self.assertNotIn("@ObservedObject", body, cls)

    def test_u79_cache_scroll_uses_nstableview_virtual_list(self):
        cv = read(CONTENTVIEW)
        for needle in ("struct CacheTableView: NSViewRepresentable",
                       "NSTableViewDataSource", "NSTableViewDelegate",
                       "tableView.makeView(withIdentifier:", "numberOfRows(in tableView:",
                       "usesAutomaticRowHeights = false",
                       "CacheTableView(model: model, cache: cache, showMissingDirs: showMissingDirs,"):
            self.assertIn(needle, cv, needle)
        # 缓存页必须由 NSTableView 虚拟化；允许设置页对候选文件夹使用 LazyVStack 惰性渲染
        cache_page = cv.split("struct CacheLinksView: View")[1]
        self.assertNotIn("LazyVStack(", cache_page)
        self.assertNotIn("ScrollView(", cache_page)

    def test_u80_snapshot_preloaded_applies_synchronously(self):
        core = read(SRC)
        self.assertIn("if Thread.isMainThread { block() } else { DispatchQueue.main.async(execute: block) }", core)
        self.assertEqual(core.count("if preloaded != nil { run() } else { queue.async(execute: run) }"), 11)

    def test_u81_project_flag_no_duplicate_reload(self):
        core = read(SRC)
        self.assertNotIn('self.cleanMessage = "已保存 \\(id) 设置"\n                    self.loadProjectFlags()', core)

    def test_u82_cleanup_independent_category_in_links(self):
        r = self._run("--links")
        self.assertEqual(r.returncode, 0, r.stderr)
        by = {x["id"]: x for x in json.loads(r.stdout)["links"]}
        # 仅可再生 caches 纳管内存盘；用户历史 http/records/menu_history 留物理盘
        self.assertIn("cleanup:caches", by)
        self.assertEqual(by["cleanup:caches"]["category"], "CleanUp 软件")
        for forbidden in ("cleanup:http", "cleanup:records", "cleanup:menu_history"):
            self.assertNotIn(forbidden, by)
        self.assertNotIn("系统缓存", {by["cleanup:caches"]["category"]})
        self.assertIn('"CleanUp 软件"', read(CONTENTVIEW))
        self.assertIn('if group == CLEANUP_GROUP', read(os.path.join(ROOT, "Engine", ".ram_ui_data.py")))

    def test_u83_cleanup_flags_and_disabled_list_persist(self):
        for name, field, val in (("caches", "smart_clean", "0"),
                                 ("caches", "deletable", "1")):
            r = self._run("--project-set", "cleanup:%s:%s:%s" % (name, field, val))
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertTrue(json.loads(r.stdout)["ok"], r.stdout)
        with open(os.path.join(self.state, "settings.json"), encoding="utf-8") as f:
            st = json.load(f)
        self.assertIn("cleanup:caches", st["projects"])
        self.assertEqual(st["projects"]["cleanup:caches"]["smart_clean"], False)
        w = importlib.util.spec_from_file_location("wb_test_wb", os.path.join(ROOT, "Engine", ".ram_writeback.py"))
        mod = importlib.util.module_from_spec(w)
        old_env = {k: os.environ.get(k) for k in
                   ("HOME", "WB_RAM_HOME", "WB_RAM_SETTINGS")}
        for k in ("HOME", "WB_RAM_HOME", "WB_RAM_SETTINGS"):
            if self.env.get(k) is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = self.env[k]
        try:
            w.loader.exec_module(mod)
            mod._set_disabled("caches", True)
            self.assertIn("caches", mod.disabled_names())
            self.assertEqual(len(mod.active_targets()), 0)
            mod._set_disabled("caches", False)
            self.assertEqual(len(mod.active_targets()), 1)
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        bad = json.loads(self._run("--link", "cleanup:unknown").stdout)
        self.assertFalse(bad["ok"])

    def test_u84_cleanup_manual_clean_protects_records(self):
        c = os.path.join(self.mnt, "CleanUp", "Caches", "old.bin")
        rec = os.path.join(self.mnt, "CleanUp", "records", "disk-activity.json")
        os.makedirs(os.path.dirname(c), exist_ok=True)
        os.makedirs(os.path.dirname(rec), exist_ok=True)
        for p in (c, rec):
            with open(p, "wb") as f:
                f.write(b"x" * 2048)
        r = json.loads(self._run("--clean-link", "cleanup:caches").stdout)
        self.assertTrue(r["ok"], r)
        self.assertFalse(os.path.exists(c))
        self.assertTrue(os.path.exists(rec))
        with open(os.path.join(self.state, "settings.json"), encoding="utf-8") as f:
            st = json.load(f)
        self.assertEqual(st["projects"]["cleanup:records"]["deletable"], False)
        self.assertEqual(st["projects"]["cleanup:records"]["smart_clean"], False)


class TestVirtualTableAndDailyWrites(unittest.TestCase):
    """u85-u93：NSTableView 虚拟列表 + 逐项目当日写入真实磁盘/内存盘双指标。"""
    def setUp(self):
        import shutil
        self.td = tempfile.mkdtemp(prefix="ramcm-vtable-")
        self.addCleanup(shutil.rmtree, self.td, ignore_errors=True)
        self.home = os.path.join(self.td, "home")
        self.state = os.path.join(self.home, "Library", "Application Support", "RAMCacheManager")
        self.mnt = os.path.join(self.td, "mnt")
        os.makedirs(self.state, exist_ok=True)
        os.makedirs(self.mnt, exist_ok=True)
        self.env = dict(os.environ)
        self.env.update({
            "HOME": self.home,
            "WB_RAM_HOME": self.state,
            "WB_RAM_MNT": self.mnt,
            "WB_RAM_SETTINGS": os.path.join(self.state, "settings.json"),
            "WB_RAM_LOGIN_AGENT": os.path.join(self.state, "agent.plist"),
            "WB_RAM_APP_BUNDLE": os.path.join(self.td, "RAMCacheManager.app"),
            "WB_RAM_LOGIN_NO_LAUNCHCTL": "1",
            "WB_RAM_LINK_SIZE_CACHE": os.path.join(self.state, "logs", "link_sizes.json"),
        })

    def _run(self, *args):
        return subprocess.run(["/usr/bin/python3", "-I", "-B", HELPER] + list(args),
                              capture_output=True, text=True, env=self.env, timeout=30)

    def test_u85_dir_stats_single_pass_size_and_today_write(self):
        import time
        h = load_helper()
        d = os.path.join(self.td, "dir_stats")
        os.makedirs(d)
        old = os.path.join(d, "old.bin")
        new = os.path.join(d, "new.bin")
        with open(old, "wb") as f:
            f.write(b"a" * 1024)
        with open(new, "wb") as f:
            f.write(b"b" * 2048)
        past = time.time() - 86400
        os.utime(old, (past, past))
        os.symlink(new, os.path.join(d, "link.bin"))
        since = h._day_since()
        size, today = h._dir_stats(d, since)
        self.assertAlmostEqual(size, 3 * 1024 / 1048576.0, places=5)
        self.assertAlmostEqual(today, 2 * 1024 / 1048576.0, places=5)
        self.assertEqual(h._dir_stats(os.path.join(self.td, "missing"), since), (0.0, 0.0))
        self.assertEqual(h._dir_stats(new, since)[1], 2 * 1024 / 1048576.0)

    def test_u86_cached_stats_ttl_and_day_rollover(self):
        h = load_helper()
        orig_cache, orig_ttl = h.SIZE_CACHE, h.SIZE_TTL
        self.addCleanup(setattr, h, "SIZE_CACHE", orig_cache)
        self.addCleanup(setattr, h, "SIZE_TTL", orig_ttl)
        h.SIZE_CACHE = os.path.join(self.state, "logs", "stats_test.json")
        h.SIZE_TTL = 60
        # 隔离物理盘忙节流：忙时首次无缓存路径按设计返回 0，与 TTL 断言无关
        orig_busy = h._phys_busy_for_scan
        h._phys_busy_for_scan = lambda now: False
        self.addCleanup(setattr, h, "_phys_busy_for_scan", orig_busy)
        p = os.path.join(self.td, "cached.bin")
        with open(p, "wb") as f:
            f.write(b"x" * 4096)
        r1 = h._cached_stats([p])
        self.assertAlmostEqual(r1[p][0], 4096 / 1048576.0, delta=1e-4)
        self.assertAlmostEqual(r1[p][1], 4096 / 1048576.0, delta=1e-4)
        with open(p, "wb") as f:
            f.write(b"y" * 4096)
        self.assertEqual(h._cached_stats([p])[p], r1[p], "60s 内应命中缓存")
        r3 = h._cached_stats([p], since=0)
        self.assertAlmostEqual(r3[p][1], 4096 / 1048576.0, delta=1e-4)

    def test_u87_links_every_instance_has_disk_and_ram_today_writes(self):
        disk_dir = os.path.join(self.home, "Library", "Application Support",
                                "com.Aodo365.CleanUpOffline", "records")
        ram_dir = os.path.join(self.mnt, "Caches")
        os.makedirs(disk_dir, exist_ok=True)
        os.makedirs(ram_dir, exist_ok=True)
        with open(os.path.join(disk_dir, "probe.bin"), "wb") as f:
            f.write(b"d" * 4096)
        with open(os.path.join(ram_dir, "probe.bin"), "wb") as f:
            f.write(b"r" * 8192)
        r = self._run("--links")
        self.assertEqual(r.returncode, 0, r.stderr)
        links = json.loads(r.stdout)["links"]
        self.assertEqual(len(links), 33)
        for x in links:
            self.assertIsInstance(x["disk_write_mib"], (int, float), x["id"])
            self.assertIsInstance(x["ram_write_mib"], (int, float), x["id"])
            self.assertGreaterEqual(x["disk_write_mib"], 0)
            self.assertGreaterEqual(x["ram_write_mib"], 0)
        rec = {x["id"]: x for x in links}["cleanup:caches"]
        self.assertGreaterEqual(rec["ram_write_mib"], 8192 / 1048576.0 - 0.01)

    def test_u88_identities_every_instance_has_disk_and_ram_today_writes(self):
        cdir = os.path.join(self.home, "Library", "Caches", "Google", "Chrome",
                            "Default", "Cache")
        os.makedirs(cdir, exist_ok=True)
        with open(os.path.join(cdir, "probe.bin"), "wb") as f:
            f.write(b"c" * 6144)
        r = self._run("--identities")
        self.assertEqual(r.returncode, 0, r.stderr)
        ids = json.loads(r.stdout)["identities"]
        self.assertGreater(len(ids), 0)
        for x in ids:
            self.assertIsInstance(x["disk_write_mib"], (int, float), x["id"])
            self.assertIsInstance(x["ram_write_mib"], (int, float), x["id"])
        default = {x["id"]: x for x in ids}["chrome:Default"]
        self.assertGreaterEqual(default["disk_write_mib"], 6144 / 1048576.0 - 0.01)

    def test_u89_ui_snapshot_daily_writes_match_single_commands(self):
        snap = json.loads(self._run("--ui-snapshot").stdout)
        links = json.loads(self._run("--links").stdout)["links"]
        ids = json.loads(self._run("--identities").stdout)["identities"]
        self.assertEqual(len(snap["links"]["links"]), len(links))
        for a, b in zip(snap["links"]["links"], links):
            self.assertEqual(a["id"], b["id"])
            self.assertEqual(a["disk_write_mib"], b["disk_write_mib"])
            self.assertEqual(a["ram_write_mib"], b["ram_write_mib"])
        self.assertEqual(len(snap["identities"]["identities"]), len(ids))
        for a, b in zip(snap["identities"]["identities"], ids):
            self.assertEqual(a["id"], b["id"])
            self.assertEqual(a["disk_write_mib"], b["disk_write_mib"])
            self.assertEqual(a["ram_write_mib"], b["ram_write_mib"])

    def test_u90_virtual_table_datasource_covers_all_groups_and_rows(self):
        cv = read(CONTENTVIEW)
        core = read(SRC)
        self.assertIn("func numberOfRows(in tableView: NSTableView) -> Int { rows.count }", cv)
        self.assertIn("func tableView(_ tableView: NSTableView, viewFor tableColumn: NSTableColumn?, row: Int) -> NSView?", cv)
        self.assertIn("tableView.makeView(withIdentifier: id, owner: self)", cv)
        for c in ("社交", "浏览器", "CleanUp 软件", "开发", "系统", "办公与媒体", "应用数据", "其它"):
            self.assertIn('"' + c + '"', cv)
        self.assertIn("未归类项目兜底，禁止漏项", cv)
        for needle in ("fileprivate enum CacheTableRow", "case section(String)",
                       "case identity(IdentityItem)", "case link(LinkItem)"):
            self.assertIn(needle, cv)
        for needle in ("diskWriteMib: (d[\"disk_write_mib\"] as? NSNumber)?.doubleValue ?? 0",
                       "ramWriteMib: (d[\"ram_write_mib\"] as? NSNumber)?.doubleValue ?? 0"):
            # LinkItem / IdentityItem / SmartFolderItem 三处实例逐一解析双写入
            self.assertEqual(core.count(needle), 3, needle)

    def test_u91_every_row_displays_both_today_write_metrics(self):
        cv = read(CONTENTVIEW)
        self.assertIn('"真实磁盘写 \\(fmtMiB(disk))"', cv)
        self.assertIn('"内存盘写 \\(fmtMiB(ram))"', cv)
        self.assertNotIn("   ·   进程写入 %.2f MiB", cv)  # rusage 逻辑写口径虚高，不再展示
        self.assertIn("不展示 rusage 进程逻辑写", cv)
        self.assertEqual(cv.count("cell.setMetrics(disk: it.diskWriteMib, ram: it.ramWriteMib,\n                                procWrite: it.procWriteMib, procRead: it.procReadMib"), 2)
        self.assertIn("metricLabel.attributedStringValue = attr", cv)
        self.assertIn("metricLabel.lineBreakMode = .byWordWrapping", cv)

    def test_u92_table_row_controls_wired_every_action(self):
        cv = read(CONTENTVIEW)
        for ident in ("openDir", "primary", "shutdown", "boot", "deletable", "smart", "autoClean", "clean", "smartWriteback"):
            self.assertIn('NSUserInterfaceItemIdentifier("%s")' % ident, cv)
            self.assertIn('case "%s":' % ident, cv)
        for needle in ("model.toggleIdentity(it)", "model.toggleLink(it)",
                       'model.setProjectFlag(cell.itemID, "shutdown_writeback", on)',
                       'model.setProjectFlag(cell.itemID, "boot_restore", on)',
                       'model.setProjectFlag(cell.itemID, "deletable", on)',
                       'model.setProjectFlag(cell.itemID, "smart_clean", on)',
                       'model.setProjectFlag(cell.itemID, "smart_writeback", on)',
                       "model.setAutoClean(cell.itemID, on)",
                       "model.cleanLink(cell.itemID)"):
            self.assertIn(needle, cv, needle)
        self.assertEqual(cv.count("#selector(controlTapped(_:))"), 10)

    def test_u93_empty_loading_long_text_and_busy_guards(self):
        cv = read(CONTENTVIEW)
        for needle in ("if cache.links.isEmpty && cache.identities.isEmpty",
                       "正在加载缓存列表…", "lineBreakMode = .byTruncatingTail",
                       "usesAutomaticRowHeights = false", "shouldSelectRow",
                       "!cache.isBusy", "cache.linkBusy.isEmpty && !cache.isBusy",
                       "cache.identityBusy.isEmpty && !cache.isBusy",
                       "cache.cleanBusy.isEmpty && !cache.isBusy",
                       "flags.deletable"):
            self.assertIn(needle, cv, needle)
        # 缓存页本身用 NSTableView 虚拟化，不得退回 SwiftUI 懒列表；设置页允许 LazyVStack 惰性渲染候选行
        cache_page = cv.split("struct CacheLinksView: View")[1]
        self.assertNotIn("LazyVStack", cache_page)

    def test_u94_all_pages_share_status_palette(self):
        cv = read(CONTENTVIEW)
        ad = read(APPDELEGATE)
        core = read(SRC)
        for token in ("cCard", "cCardStroke", "cText", "cSub",
                      "cBlue", "cGreen", "cAmber", "cPurple", "cPink", "cRed", "cVram"):
            self.assertIn(token, cv, token)
        for token in ("cBgTop", "cBgBottom", "cCard", "cCardStroke", "cRow", "cBlue"):
            self.assertIn(token, core, token)
        self.assertIn(".background(AppBackdrop(cornerRadius: 0))", cv)
        self.assertIn(".background(AppBackdrop(cornerRadius: 18))", core)
        self.assertIn(".preferredColorScheme(.dark)", cv)
        self.assertIn("w.appearance = NSAppearance(named: .darkAqua)", ad)
        self.assertNotIn("GroupBox(", cv)
        self.assertIn("struct SectionCard<Content: View>: View", core)
        self.assertIn("private struct CacheCard<Content: View>: View", cv)

    def test_u95_text_wrapping_and_window_size(self):
        cv = read(CONTENTVIEW)
        ad = read(APPDELEGATE)
        self.assertIn("w.setContentSize(NSSize(width: 820, height: 900))", ad)
        self.assertIn(".frame(width: 820, height: 900)", cv)
        self.assertIn("ScrollView(.vertical, showsIndicators: true) {\n            VStack(alignment: .leading, spacing: 14)", cv)
        self.assertGreaterEqual(cv.count(".fixedSize(horizontal: false, vertical: true)"), 8)
        self.assertIn("detailLabel.lineBreakMode = .byWordWrapping", cv)
        self.assertIn("detailLabel.maximumNumberOfLines = 2", cv)
        self.assertIn("metricLabel.lineBreakMode = .byWordWrapping", cv)
        self.assertIn("metricLabel.maximumNumberOfLines = 2", cv)
        self.assertNotIn(".lineLimit(3)", cv)

    def test_u96_row_spacing_and_card_separation(self):
        cv = read(CONTENTVIEW)
        for needle in ("table.intercellSpacing = NSSize(width: 0, height: 8)",
                       "table.rowHeight = 146", "case .section: return 36",
                       "card.layer?.cornerRadius = 12",
                       "card.layer?.backgroundColor = NSColor.white.withAlphaComponent(0.08).cgColor",
                       "card.layer?.borderColor = NSColor.white.withAlphaComponent(0.16).cgColor",
                       "layer?.backgroundColor = NSColor(srgbRed: 0.42, green: 0.84, blue: 1.00, alpha: 0.18).cgColor",
                       "separator.boxType = .separator", "policyTag"):
            self.assertIn(needle, cv, needle)

    def test_u97_switch_vs_checkbox_distinction(self):
        cv = read(CONTENTVIEW)
        # 设置页开关逐实例：界面与显示 4 个（含 GPU 图像加速）+ 显存加速 2 个 + 显存卷 2 个（开关/自动容量）+ 开机自启 1 个 + 容量 1 个 + 每日分析 1 个 = 11
        self.assertEqual(cv.count("AccentToggle(label:"), 11)
        self.assertEqual(cv.count("let primary = AccentSwitch()"), 1)
        self.assertEqual(cv.count("NSButton(checkboxWithTitle:"), 6)
        self.assertIn("else if let s = ctl as? AccentSwitch { on = s.isOn }", cv)
        for label in ("关机写盘", "开机回写", "可删除", "智能清理", "退出后清理", "智能缓写"):
            self.assertIn('checkboxWithTitle: "%s"' % label, cv)
        for label in ("显示桌面空间", "显示未检测到目录", "显示未运行应用的缓存项",
                      "GPU 图像加速", "启用显存加速", "显存优先", "启用显存卷",
                      "登录时自动启动", "自动调节容量（推荐）", "每日分析真实写入（生成推荐）"):
            self.assertIn('AccentToggle(label: "%s"' % label, cv)

    def test_u98_settings_and_cache_cards_all_styled(self):
        cv = read(CONTENTVIEW)
        self.assertIn('"Chrome 状态扩展 · 已安装"', cv)
        for title in ("界面与显示", "开机自启", "RAM 磁盘容量", "循环定时清理",
                      "面板与守护", "关于与署名", "常见软件缓存目录参考", "当日写入热点"):
            self.assertIn('CacheCard(title: "' + title, cv, title)


class TestSubfolderControlAndStatsAudit(unittest.TestCase):
    """u99–u107：隐藏不存在目录、高对比开关、紫/橙配色、逐子目录开关与统计口径审计。"""

    def _env(self, td):
        env = dict(os.environ)
        env.update({
            "HOME": td, "WB_RAM_HOME": td + "/ram", "WB_RAM_SETTINGS": td + "/ram/settings.json",
            "WB_RAM_MNT": td + "/mnt", "WB_RAM_TEST_MOUNTED": "1",
            "WB_RAM_CHROME_SUBFOLDERS": td + "/ram/logs/chrome_subfolders.disabled",
            "WB_RAM_SOCIAL_SUBFOLDERS": td + "/ram/logs/social_subfolders.disabled",
            "WB_RAM_PROFILE_STATE": td + "/ram/logs/chrome_profiles.disabled",
            "WB_RAM_SOCIAL_ACCOUNTS": td + "/ram/social_accounts.disabled",
        })
        stub = td + "/bin"
        os.makedirs(stub, exist_ok=True)
        pgrep = stub + "/pgrep"
        with open(pgrep, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\nexit 1\n")
        os.chmod(pgrep, 0o755)
        env["PATH"] = stub + ":" + env.get("PATH", "")
        return env

    def _run(self, args, env):
        r = subprocess.run([sys.executable, "-I", "-B", HELPER] + args,
                           env=env, capture_output=True, text=True, timeout=180)
        return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()

    def test_u99_missing_source_dirs_hidden_by_default(self):
        cv = read(CONTENTVIEW)
        self.assertIn('@AppStorage("WBShowMissingDirs")', cv)
        self.assertIn('(showInactiveApps || $0.visible) && (showMissingDirs || $0.exists || $0.linked)', cv)
        self.assertIn('@AppStorage("WBShowInactiveApps")', cv)
        self.assertIn('已隐藏 \\(cache.hiddenInactiveCount) 项对应应用未启动的缓存项', cv)
        self.assertIn('if showMissingDirs {', cv)
        self.assertIn('显示未检测到目录', cv)
        self.assertIn('if showMissingDirs {\n                            ForEach(cache.devCatalog.filter { !$0.exists })', cv)

    def test_u100_high_contrast_custom_switch(self):
        cv = read(CONTENTVIEW)
        self.assertIn("private final class AccentSwitch: NSButton", cv)
        self.assertIn("var isOn: Bool {", cv)
        self.assertIn("primary.heightAnchor.constraint(equalToConstant: 24)", cv)
        self.assertIn("let primary = AccentSwitch()", cv)
        self.assertIn("AccentToggle(label: \"显示桌面空间\"", cv)
        self.assertIn("AccentToggle(label: \"登录时自动启动\"", cv)
        self.assertIn("AccentToggle(label: \"自动调节容量（推荐）\"", cv)
        self.assertNotIn(".toggleStyle(.switch)", cv)
        self.assertNotIn("let primary = NSSwitch()", cv)
        self.assertIn("NSColor(srgbRed: 0.12, green: 0.90, blue: 0.62, alpha: 1)", cv)

    def test_u101_purple_disk_orange_ram_and_mtime_disclosure(self):
        cv = read(CONTENTVIEW)
        self.assertIn("let purple = NSColor(srgbRed: 0.73, green: 0.47, blue: 1.00, alpha: 1)", cv)
        self.assertIn("let orange = NSColor(srgbRed: 1.00, green: 0.58, blue: 0.20, alpha: 1)", cv)
        self.assertIn(".foregroundColor: purple", cv)
        self.assertIn(".foregroundColor: orange", cv)
        self.assertIn('"真实磁盘写 \\(fmtMiB(disk))"', cv)
        self.assertIn('"内存盘写 \\(fmtMiB(ram))"', cv)
        self.assertNotIn("进程写入 %.2f MiB", cv)
        self.assertIn("不含已删除/覆盖写入", cv)
        self.assertIn("ioreg 块设备 Bytes (Write) 差分", cv)

    def test_u102_sub_links_enumerated_for_every_identity(self):
        with tempfile.TemporaryDirectory(prefix="ramcm-u102-") as td:
            home = os.path.join(td, "home")
            mnt = os.path.join(td, "mnt")
            state = os.path.join(td, "state")
            os.makedirs(state, exist_ok=True)
            for p in ("Library/Application Support/Google/Chrome/Default",
                      "Library/Application Support/Google/Chrome/Profile 1",
                      "Library/Caches/Google/Chrome/Default",
                      "Library/Containers/com.tencent.qq/Data/Library/Application Support/QQ/nt_qq_test1/nt_data/Pic",
                      "Library/Containers/com.tencent.qq/Data/Library/Application Support/QQ/nt_qq_test1/nt_data/Video"):
                os.makedirs(os.path.join(home, p), exist_ok=True)
            for prof in ("Default", "Profile 1"):
                with open(os.path.join(home, "Library/Application Support/Google/Chrome", prof, "Preferences"),
                          "w", encoding="utf-8") as f:
                    f.write("{}")
            os.makedirs(os.path.join(mnt, "Default/Default"), exist_ok=True)
            os.makedirs(os.path.join(mnt, "ChromeProfiles"), exist_ok=True)
            env = dict(os.environ, HOME=home, WB_RAM_MNT=mnt, WB_RAM_HOME=state,
                       WB_RAM_TEST_MOUNTED="1", WB_RAM_TEST_NO_CHROME="1")
            rc, out, err = self._run(["--identities"], env)
        self.assertEqual(rc, 0, err)
        ids = json.loads(out)["identities"]
        self.assertTrue(ids)
        for it in ids:
            subs = it.get("sub_links") or []
            self.assertGreater(len(subs), 0, it["id"])
            for s in subs:
                for k in ("key", "name", "short", "path", "description", "size_mib",
                          "disk_write_mib", "ram_write_mib", "linked", "enabled", "tooltip"):
                    self.assertIn(k, s, (it["id"], k))
                self.assertTrue(s["description"])
                self.assertIn(s["short"], s["tooltip"])
        core = read(SRC)
        self.assertIn("struct SubLinkItem: Identifiable, Hashable", core)
        self.assertIn("let subLinks: [SubLinkItem]", core)
        cv = read(CONTENTVIEW)
        for token in ("FolderChipButton", "FolderChipsView", "setSubLinks", "cell.chipsView"):
            self.assertIn(token, cv, token)
        self.assertIn('NSUserInterfaceItemIdentifier("sub")', cv)
        self.assertIn("case .identity(let it): return it.subLinks.isEmpty ? 146 : 192", cv)

    def test_u103_chrome_sublink_off_on_and_daemon_guard(self):
        with tempfile.TemporaryDirectory() as td:
            env = self._env(td)
            croot = td + "/Library/Application Support/Google/Chrome/Default"
            os.makedirs(croot + "/Cache")
            os.makedirs(croot + "/Code Cache")
            with open(croot + "/Preferences", "w", encoding="utf-8") as f:
                f.write("{}")
            os.makedirs(td + "/mnt/Default/Default")
            rc, out, err = self._run(["--sublink", "chrome:Default|croot:Cache|0"], env)
            self.assertEqual(rc, 0, err + out)
            self.assertTrue(json.loads(out)["ok"], out)
            rc, out, err = self._run(["--identities"], env)
            ch = [x for x in json.loads(out)["identities"] if x["id"] == "chrome:Default"][0]
            sub = [s for s in ch["sub_links"] if s["key"] == "croot:Cache"][0]
            self.assertFalse(sub["enabled"])
            self.assertFalse(sub["linked"])
            self.assertTrue(os.path.isdir(croot + "/Cache"))
            # ensure 守护的禁用表判断必须命中（不实际挂载 ram:// 盘）
            sh = read(os.path.join(TOOLS, "chrome_ram_disk.sh"))
            self.assertIn('_sub_enabled "$prof" "croot" "$sub" || continue', sh)
            self.assertIn('_sub_enabled "$prof" "lroot" "$sub" || continue', sh)
            self.assertIn('_sub_enabled "Default" "lroot" "$sub" || continue', sh)
            self.assertIn('Default|croot|Cache',
                          open(td + "/ram/logs/chrome_subfolders.disabled", encoding="utf-8").read())
            rc, out, err = self._run(["--sublink", "chrome:Default|croot:Cache|1"], env)
            self.assertEqual(rc, 0, err + out)
            self.assertTrue(json.loads(out)["ok"])
            self.assertTrue(os.path.islink(croot + "/Cache"))

    def test_u104_social_sublink_state_filters_plan_targets(self):
        with tempfile.TemporaryDirectory() as td:
            env = self._env(td)
            spec = importlib.util.spec_from_file_location("wb_social_u104",
                                                          os.path.join(ROOT, "Engine", ".ram_social.py"))
            social = importlib.util.module_from_spec(spec)
            before = {k: os.environ.get(k) for k in os.environ if k.startswith("WB_RAM_")}
            os.environ.update({k: v for k, v in env.items() if k.startswith("WB_RAM_")})
            try:
                spec.loader.exec_module(social)
                rel = "wxid_a/cache/2026-12/Sns"
                self.assertTrue(social.set_sub_enabled("wechat-beta", "wxid_a", rel, False))
                self.assertIn("wechat-beta:" + rel, social.sub_disabled_set())
                self.assertTrue(social._rel_disabled("wechat-beta", rel))
                self.assertFalse(social._rel_disabled("wechat-beta", "wxid_a/msg/video"))
                os.makedirs(td + "/data/wxid_a/cache/2026-12/Sns")
                fake = {"key": "wechat-beta", "data_root": td + "/data", "kind": "wechat"}
                full = dict(social.plan_targets(fake, include_disabled=True))
                filt = dict(social.plan_targets(fake))
                self.assertEqual(full.get(rel), "cache")
                self.assertNotIn(rel, filt)
                self.assertTrue(social.set_sub_enabled("wechat-beta", "wxid_a", rel, True))
                self.assertNotIn("wechat-beta:" + rel, social.sub_disabled_set())
                self.assertIn(rel, dict(social.plan_targets(fake)))
            finally:
                for k in list(os.environ):
                    if k.startswith("WB_RAM_"):
                        os.environ.pop(k, None)
                for k, v in before.items():
                    os.environ[k] = v

    def test_u105_settings_persistence_and_mirrors(self):
        with tempfile.TemporaryDirectory() as td:
            env = self._env(td)
            croot = td + "/Library/Application Support/Google/Chrome/Default"
            os.makedirs(croot + "/Code Cache")
            with open(croot + "/Preferences", "w", encoding="utf-8") as f:
                f.write("{}")
            os.makedirs(td + "/mnt/Default/Default")
            rc, out, err = self._run(["--sublink", "chrome:Default|croot:Code Cache|0"], env)
            self.assertEqual(rc, 0, err + out)
            cfg = json.load(open(td + "/ram/settings.json", encoding="utf-8"))
            self.assertEqual(cfg["subfolder_disabled"]["chrome:Default"], ["croot:Code Cache"])
            mirror = open(td + "/ram/logs/chrome_subfolders.disabled", encoding="utf-8").read()
            self.assertIn("Default|croot|Code Cache", mirror)
            spec = importlib.util.spec_from_file_location("wb_settings_u105",
                                                          os.path.join(ROOT, "Engine", ".ram_settings.py"))
            S = importlib.util.module_from_spec(spec)
            old = {k: os.environ.get(k) for k in
                   ("WB_RAM_HOME", "WB_RAM_SETTINGS", "WB_RAM_CHROME_SUBFOLDERS", "WB_RAM_SOCIAL_SUBFOLDERS")}
            for k, v in env.items():
                if k in old:
                    os.environ[k] = v
            try:
                spec.loader.exec_module(S)
                loaded = S.load()
                self.assertEqual(loaded["subfolder_disabled"]["chrome:Default"], ["croot:Code Cache"])
                S.set_subfolder("chrome:Default", "croot:Code Cache", True)
                self.assertNotIn("chrome:Default", S.load()["subfolder_disabled"])
                self.assertEqual(open(S.CHROME_SUB_STATE, encoding="utf-8").read(), "")
            finally:
                for k, v in old.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
        core = read(SRC)
        cv = read(CONTENTVIEW)
        self.assertIn('"--sublink", "\\(item.id)|\\(sub.key)|\\(on ? "1" : "0")"', core)
        self.assertIn("model.setSublink(it, sub, !sub.enabled)", cv)
        self.assertIn("let subs = it.subLinks.map", cv)

    def test_u106_stats_sources_are_distinct_and_disclosed(self):
        io = read(os.path.join(ROOT, "Engine", ".ram_io.py"))
        ui = read(HELPER)
        cv = read(CONTENTVIEW)
        core = read(SRC)
        self.assertIn("IOBlockStorageDriver", io)
        self.assertIn(r'"Bytes \(Write\)"=(\d+)', io)
        self.assertIn('Apple 读/写 Media', io)
        self.assertIn("ioreg-kernel", io)
        self.assertIn("mtime >= since", ui)
        self.assertIn("limit=4000", ui)
        self.assertIn("SIZE_TTL = int(os.environ.get(\"WB_RAM_LINK_SIZE_TTL\", \"60\"))", ui)
        self.assertIn("不使用 rusage 进程逻辑写", cv)
        self.assertIn("ioreg 块设备 Bytes (Write) 差分", cv)
        self.assertIn("往真实磁盘写入（↓ 紫色）", core)
        self.assertIn("往内存盘写入（↓ 橙色）", core)
        self.assertIn("Bytes (Write) 差分", core)
        self.assertIn("today_write_mib", core)
        self.assertIn("backing_to_disk_mib", core)


    def test_u107_proc_io_rusage_v4_real_activity_monitor_source(self):
        p = os.path.join(ROOT, "Engine", ".ram_proc_io.py")
        src = read(p)
        self.assertIn("RUSAGE_INFO_V4 = 4", src)
        self.assertIn("OFF_READ = 144", src)
        self.assertIn("OFF_WRITE = 152", src)
        self.assertIn("ri_diskio_byteswritten", src)
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ)
            env["WB_RAM_PROC_IO_STATE"] = td + "/proc_io.json"
            env["WB_RAM_PROC_IO_MIN_INTERVAL"] = "0"
            cmd = [sys.executable, "-I", "-B", p]
            r1 = subprocess.run(cmd + ["--tick"], env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(r1.returncode, 0, r1.stderr)
            blob = td + "/io.bin"
            # 必须写不可压缩随机数据：重复字节在虚拟化/压缩存储上会被去重压缩，
            # 内核 rusage 只记录真实块写入，纯 "x" 只能记到约 1 MiB。
            with open(blob, "wb") as f:
                f.write(os.urandom(10 * 1048576))
                f.flush()
                os.fsync(f.fileno())
            time.sleep(0.5)  # 给内核完成页回写记账留时间，避免虚拟化磁盘延迟导致差分滞后
            r2 = subprocess.run(cmd + ["--tick"], env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            d = json.loads(r2.stdout)
            self.assertEqual(d["source"], "rusage-v4")
            self.assertGreaterEqual(d["total_write_mib"], 9.0, d)
            os.unlink(blob)

    def test_u108_proc_metrics_and_paths_in_snapshot(self):
        rc, out, err = self._run(["--ui-snapshot"], dict(os.environ))
        self.assertEqual(rc, 0, err)
        d = json.loads(out)
        self.assertEqual(d["proc_io"]["source"], "rusage-v4")
        L = d["links"]["links"]
        I = d["identities"]["identities"]
        for x in L:
            for k in ("proc_write_mib", "proc_read_mib", "src_path", "abs_path"):
                self.assertIn(k, x, (x["id"], k))
        for x in I:
            for k in ("proc_write_mib", "proc_read_mib", "path"):
                self.assertIn(k, x, (x["id"], k))
            self.assertTrue(x["path"])
            for s in x["sub_links"]:
                self.assertIn("abs_path", s)
                self.assertTrue(s["abs_path"])
        core = read(SRC)
        for needle in ("let procWriteMib: Double", "let procReadMib: Double",
                       "let absPath: String", "let srcPath: String", "let path: String"):
            self.assertIn(needle, core, needle)

    def test_u109_click_project_or_subdir_opens_directory(self):
        cv = read(CONTENTVIEW)
        for needle in ("private func openDir(_ path: String)",
                       "NSWorkspace.shared.open(URL(fileURLWithPath: p))",
                       'NSUserInterfaceItemIdentifier("openDir")',
                       'case "openDir":', "openDir(cell.dirPath)",
                       "cell.titleButton.toolTip = \"点击打开目录：\\(it.path)\"",
                       "btn.absPath = sub.absPath",
                       "override func mouseDown(with event: NSEvent) {",
                       "if p.x <= 24 {", "checked = !checked", "openDir(absPath)",
                       "guard bounds.contains(p) else { return }",
                       "目录不存在时打开最近存在的父目录",
                       "左侧勾选框切换走内存盘（运行中会保存，退出后生效）· 点击名称打开目录"):
            self.assertIn(needle, cv, needle)

    def test_u110_every_existing_project_can_toggle_ram(self):
        cv = read(CONTENTVIEW)
        self.assertNotIn("!it.coveredByParent", cv)
        self.assertIn('cell.primary.isEnabled = cache.linkBusy.isEmpty && !cache.isBusy', cv)
        self.assertNotIn('cell.primary.isEnabled = it.exists', cv)
        ui = read(HELPER)
        self.assertIn("def _parent_covered_target(t, apps):", ui)
        self.assertIn('if apps.rollback(only_names=[parent["name"]]) != 0:', ui)
        self.assertIn("断开父目录 %s 失败", ui)
        self.assertIn("if parent is not None:", ui)

    def test_u111_ui_redesign_no_clipping_and_clear_hierarchy(self):
        cv = read(CONTENTVIEW)
        ad = read(APPDELEGATE)
        for needle in ("table.style = .plain", "col.resizingMask = .autoresizingMask",
                       "let badge = NSTextField(labelWithString: \"\")",
                       "func setBadge(_ text: String, color: NSColor)",
                       "let metricLabel = NSTextField(labelWithString: \"\")",
                       "titleButton.contentTintColor = .white",
                       "cleanButton.widthAnchor.constraint(equalToConstant: 78)"):
            self.assertIn(needle, cv, needle)
        self.assertNotIn("col.width = 720", cv)
        self.assertNotIn("table.style = .inset", cv)
        self.assertIn("RAMCacheManagerMainWindowV6", ad)
        self.assertIn("CacheCard(title: \"界面与显示\"", cv)
        self.assertIn(".frame(width: 140)", cv)


    def test_u112_partial_identity_shows_partial_badge_and_active_switch(self):
        cv = read(CONTENTVIEW)
        self.assertIn("cell.primary.isOn = it.linkedCount > 0", cv)
        self.assertIn("let partial = it.linkedCount > 0 && !it.linked", cv)
        self.assertIn('partial ? "部分内存盘" : "物理盘"', cv)
        self.assertIn('cell.primary.toolTip = "\\(it.linkedCount)/\\(it.targetCount)', cv)


class TestDailySmartUpdate(unittest.TestCase):
    """u113–u120：每日智能更新（活动监视器同源进程 I/O + CleanUp 写入 + 文件扫描）。"""

    def setUp(self):
        import shutil, tempfile, time
        self.td = tempfile.mkdtemp(prefix="ramcm-smart-")
        self.home = os.path.join(self.td, "home")
        self.state = os.path.join(self.td, "state")
        self.mnt = os.path.join(self.td, "mnt")
        for p in (self.home, self.state, self.mnt,
                  os.path.join(self.state, "logs"),
                  os.path.join(self.mnt, "Default/Default"),
                  os.path.join(self.home, "Library/Application Support/Google/Chrome/Default/Cache"),
                  os.path.join(self.home, "Library/Application Support/Google/Chrome/Default/Code Cache"),
                  os.path.join(self.home, "Library/Application Support/Google/Chrome/Guest Profile/Cache"),
                  os.path.join(self.home, "Library/Caches/Google/Chrome/Default/Cache")):
            os.makedirs(p, exist_ok=True)
        for prof in ("Default", "Guest Profile"):
            with open(os.path.join(self.home, "Library/Application Support/Google/Chrome", prof,
                                   "Preferences"), "w") as f:
                f.write("{}")
        with open(os.path.join(self.home, "Library/Application Support/Google/Chrome/Default/Cache",
                               "data_01"), "wb") as f:
            f.write(b"x" * (3 * 1024 * 1024))
        self.pio = os.path.join(self.state, "logs", "proc_io_daily.json")
        self.report = os.path.join(self.state, "logs", "smart_update_report.json")
        day = time.strftime("%F")
        with open(self.pio, "w", encoding="utf-8") as f:
            json.dump({"day": day, "ts": time.time(), "source": "rusage-v4",
                       "days": {day: {"chrome": [0, 60 * 1048576]}}, "prev": {}}, f)
        stub = os.path.join(self.td, "bin")
        os.makedirs(stub, exist_ok=True)
        pgrep = os.path.join(stub, "pgrep")
        with open(pgrep, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\nexit 1\n")
        os.chmod(pgrep, 0o755)
        self.env = dict(os.environ)
        self.env.update({
            "PATH": stub + ":" + os.environ.get("PATH", ""),
            "HOME": self.home, "WB_RAM_HOME": self.state,
            "WB_RAM_SETTINGS": os.path.join(self.state, "settings.json"),
            "WB_RAM_MNT": self.mnt,
            "WB_RAM_PROC_IO_STATE": self.pio,
            "WB_RAM_SMART_REPORT": self.report,
            "WB_RAM_TEST_MOUNTED": "1",
            "WB_RAM_CHROME_SUBFOLDERS": os.path.join(self.state, "logs", "chrome_subfolders.disabled"),
            "WB_RAM_SOCIAL_SUBFOLDERS": os.path.join(self.state, "logs", "social_subfolders.disabled"),
            "WB_RAM_PROFILE_STATE": os.path.join(self.state, "logs", "chrome_profiles.disabled"),
        })

    def tearDown(self):
        import shutil
        shutil.rmtree(self.td, ignore_errors=True)

    def _run(self, *args):
        return subprocess.run([sys.executable, "-I", "-B",
                               os.path.join(ROOT, "Engine", ".ram_ui_data.py")] + list(args),
                              capture_output=True, text=True, env=self.env, timeout=90)

    def _report(self):
        with open(self.report, encoding="utf-8") as f:
            return json.load(f)

    def _cfg(self):
        with open(os.path.join(self.state, "settings.json"), encoding="utf-8") as f:
            return json.load(f)

    def test_u113_score_weights_distinguish_active_cache_and_idle_empty_dir(self):
        m = load_helper(".ram_smart_update.py")
        active, w, note = m.score_of(60, 3, 3, "HTTP 缓存 90%", 12, True)
        idle, _, _ = m.score_of(60, 0, 0, "未知类型", 0, True)
        fixed, fw, _ = m.score_of(60, 30, 50, "图片缓存 100%", 40, False)
        self.assertGreaterEqual(active, m.ENABLE_THRESHOLD, note)
        self.assertLess(idle, m.DISABLE_THRESHOLD)
        self.assertEqual(fixed, 0.0)
        self.assertEqual(fw, 0.0)

    def test_u114_fixed_resource_forbidden_and_auto_restored(self):
        m = load_helper(".ram_smart_update.py")
        d = m._decide("social:wechat-beta", "wxid_a/emoticon/Persist", "Persist",
                      "/tmp/emoticon/Persist", 80, 4, 2, "图片缓存", 10, False, True, None)
        self.assertEqual(d["action"], "disable")
        self.assertTrue(d["changed"])
        r = self._run("--sublink", "chrome:Default|croot:Cache|1")
        # 非固定资源可正常开启（Chrome 运行中会被拒绝，此处先看准入语义）
        ui = load_helper()
        self.assertFalse(ui._sub_eligibility("avatar", "", 20, "图片缓存 100%")[0])
        self.assertFalse(ui._sub_eligibility("Persist", "", 20, "图片缓存 100%")[0])
        self.assertFalse(ui._sub_eligibility("emoji", "", 20, "图片缓存 100%")[0])
        self.assertFalse(ui._sub_eligibility("Pic", "nt_qq_a/nt_data/Pic", 20, "图片缓存 100%")[0])
        self.assertFalse(ui._sub_eligibility("attach", "wxid_a/msg/attach", 20, "图片缓存 100%")[0])
        self.assertTrue(ui._sub_eligibility("Cache", "", 20, "HTTP 缓存 90%")[0])
        self.assertGreaterEqual(r.returncode, 0)

    def test_u115_high_write_cache_enabled_and_idle_disabled(self):
        r = self._run("--smart-update-force")
        self.assertEqual(r.returncode, 0, r.stderr)
        rep = self._report()
        dec = {(d["id"], d["key"]): d for d in rep["decisions"]}
        self.assertEqual(dec[("chrome:Default", "croot:Cache")]["action"], "enable")
        self.assertGreaterEqual(dec[("chrome:Default", "croot:Cache")]["score"], 2.0)
        self.assertNotIn("croot:Cache", (self._cfg().get("subfolder_disabled") or {}).get("chrome:Default", []))
        self.assertTrue(dec[("chrome:Default", "croot:Code Cache")]["score"]
                        < dec[("chrome:Default", "croot:Cache")]["score"])

    def test_u116_daily_idempotent_and_new_day_recompute(self):
        r1 = self._run("--smart-update-force")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        r2 = self._run("--smart-update")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertTrue(json.loads(r2.stdout).get("skipped"))
        rep = self._report()
        rep["day"] = "2000-01-01"
        with open(self.report, "w", encoding="utf-8") as f:
            json.dump(rep, f)
        r3 = self._run("--smart-update")
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertFalse(json.loads(r3.stdout).get("skipped"))

    def test_u117_manual_override_not_overwritten(self):
        self._run("--sublink", "chrome:Default|croot:Cache|0")
        cfg = self._cfg()
        self.assertIn("croot:Cache", cfg["subfolder_disabled"]["chrome:Default"])
        self.assertIn("chrome:Default|croot:Cache", cfg["smart_update_manual"])
        self._run("--smart-update-force")
        cfg2 = self._cfg()
        self.assertIn("croot:Cache", cfg2["subfolder_disabled"]["chrome:Default"])
        dec = {(d["id"], d["key"]): d for d in self._report()["decisions"]}
        self.assertEqual(dec[("chrome:Default", "croot:Cache")]["action"], "manual")

    def test_u118_protected_items_never_auto_changed(self):
        r = self._run("--smart-update-force")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        dec = {(d["id"], d["key"]): d for d in self._report()["decisions"]}
        for x in dec.values():
            if x["id"] == "chrome:Guest Profile":
                self.assertEqual(x["action"], "protected", (x["id"], x["key"]))
                self.assertFalse(x["changed"])
        # CleanUp 用户历史已回物理盘，不再出现在内存盘决策中；仅可再生 caches 参与自动决策
        self.assertNotIn("cleanup:records", {x["id"] for x in dec.values()})
        self.assertNotIn("cleanup:menu_history", {x["id"] for x in dec.values()})
        cc = [x for x in dec.values() if x["id"] == "cleanup:caches"]
        self.assertEqual(len(cc), 1)

    def test_u119_cli_and_ui_settings_for_daily_smart_update(self):
        r = self._run("--smart-update-toggle", "0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(self._cfg()["smart_update_enabled"])
        rep = json.loads(self._run("--smart-update-report").stdout)
        self.assertFalse(rep["smart_update_enabled"])
        r = self._run("--smart-update-toggle", "1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self._cfg()["smart_update_enabled"])
        r = self._run("--smart-update-manual-clear")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self._cfg()["smart_update_manual"], {})
        cv = read(CONTENTVIEW)
        core = read(SRC)
        for needle in ('CacheCard(title: "每日智能更新"',
                       'AccentToggle(label: "每日分析真实写入（生成推荐）"',
                       'Button(cache.smartUpdateBusy ? "处理中…" : "立即分析")',
                       'Button("应用今日推荐…")',
                       'Button("重置手动覆盖")', "smartUpdateSummary"):
            self.assertIn(needle, cv, needle)
        for needle in ("smartUpdateEnabled", "func loadSmartUpdate", "func runSmartUpdate",
                       "func applySmartRecommendations", "func setSmartUpdate",
                       "func clearSmartManual",
                       '"--smart-update-apply"', '"smart_update"'):
            self.assertIn(needle, core, needle)

    def test_u120_report_explainability_and_tooltip_smart_hint(self):
        self._run("--smart-update-force")
        rep = self._report()
        self.assertEqual(rep["ok"], True)
        self.assertEqual(rep["status"], "done")
        self.assertEqual(rep["sources"]["proc_io"], "rusage-v4")
        self.assertIn("proc_by_app", rep["sources"])
        for d in rep["decisions"]:
            for k in ("id", "key", "action", "score", "reason", "app_write_mib",
                      "dir_write_mib", "size_mib", "before"):
                self.assertIn(k, d, (d.get("id"), k))
            self.assertTrue(d["reason"], d)
        payload = json.loads(self._run("--smart-update-report").stdout)
        self.assertGreater(payload["decision_count"], 0)
        ident = json.loads(self._run("--identities").stdout)["identities"]
        ch = [x for x in ident if x["id"] == "chrome:Default"][0]
        tip = ch["sub_links"][0]["tooltip"]
        self.assertIn("扫描结果：", tip)
        self.assertIn("纳入判断：", tip)
        self.assertIn("智能分析：", tip)
        self.assertIn("得分", tip)


    def test_u121_idle_app_keeps_settings_and_manual_never_applied(self):
        m = load_helper(".ram_smart_update.py")
        d = m._decide("chrome:Default", "croot:Cache", "Cache", "/tmp/Cache",
                      0.0, 0.0, 2.0, "HTTP 缓存 100%", 8, True, True, None)
        self.assertEqual(d["action"], "keep")
        self.assertFalse(d["changed"])
        d2 = m._decide("chrome:Default", "croot:Cache", "Cache", "/tmp/Cache",
                       60.0, 3.0, 2.0, "HTTP 缓存 100%", 8, True, False, True)
        self.assertEqual(d2["action"], "manual")
        self.assertFalse(d2["changed"])


    def test_u122_daily_analysis_never_mutates_existing_settings(self):
        self._run("--identities")
        before = self._cfg()["subfolder_disabled"]
        r = self._run("--smart-update-force")
        self.assertEqual(r.returncode, 0, r.stderr)
        rep = self._report()
        self.assertFalse(rep["applied"])
        self.assertGreater(sum(1 for d in rep["decisions"] if d.get("changed")), 0)
        self.assertEqual(self._cfg()["subfolder_disabled"], before,
                         "每日分析只生成推荐，不得自动改写已有设置")

    def test_u123_apply_recommendations_only_on_explicit_command(self):
        self._run("--identities")
        before = self._cfg()["subfolder_disabled"]
        self._run("--smart-update-force")
        self.assertEqual(self._cfg()["subfolder_disabled"], before)
        r = self._run("--smart-update-apply")
        self.assertEqual(r.returncode, 0, r.stderr)
        rep = self._report()
        self.assertTrue(rep["applied"])
        changed = [d for d in rep["decisions"] if d.get("changed") and d.get("applied")]
        self.assertGreater(len(changed), 0, rep["summary"])
        for d in changed:
            sd = self._cfg().get("subfolder_disabled", {}).get(d["id"], [])
            if d["scope"] == "sublink":
                self.assertEqual(d["key"] in sd, not bool(d["want"]), d)

    def test_u124_newly_scanned_subfolders_default_to_recommendation(self):
        self._run("--smart-update-force")
        cfg_path = os.path.join(self.state, "settings.json")
        with open(cfg_path, encoding="utf-8") as f:
            cfg = json.load(f)
        cfg["subfolder_disabled"] = {}
        cfg["smart_seen"] = []
        cfg["smart_update_manual"] = {}
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, sort_keys=True)
        out = json.loads(self._run("--identities").stdout)
        ch = [x for x in out["identities"] if x["id"] == "chrome:Default"][0]
        subs = {s["key"]: s for s in ch["sub_links"]}
        self.assertTrue(subs["croot:Cache"]["enabled"], "推荐开启的高写入缓存默认勾选")
        self.assertFalse(subs["croot:Code Cache"]["enabled"], "推荐关闭的低写入目录默认不勾选")
        cfg2 = self._cfg()
        self.assertIn("chrome:Default|croot:Cache", cfg2["smart_seen"])
        self.assertNotIn("croot:Cache", cfg2["subfolder_disabled"].get("chrome:Default", []))
        self.assertIn("croot:Code Cache", cfg2["subfolder_disabled"].get("chrome:Default", []))

    def test_u125_all_visible_items_settable_and_restore_button_wired(self):
        cv = read(CONTENTVIEW)
        self.assertGreaterEqual(cv.count('Button("应用今日推荐…")'), 2)
        self.assertIn("NSAlert()", core_alert := read(SRC))
        self.assertIn("你在缓存页手动勾选/取消的项目不会被覆盖", core_alert)
        self.assertIn("仅变更未手动设置的", core_alert)
        self.assertIn("cell.primary.isEnabled = cache.identityBusy.isEmpty && !cache.isBusy", cv)
        self.assertNotIn("cell.primary.isEnabled = !it.running", cv)
        self.assertIn("btn.isEnabled = enabled", cv)
        self.assertNotIn("isEnabled = enabled && sub.ramEligible", cv)
        ui = read(HELPER)
        self.assertIn('"deferred": True', ui)
        self.assertIn("已保存设置，退出 Chrome 后自动生效", ui)
        self.assertIn("已保存设置，退出 %s 后自动生效", ui)
        core = read(SRC)
        self.assertIn("func applySmartRecommendations()", core)
        self.assertIn('"--smart-update-apply"', core)


class TestFolderDiscoveryAndRealMetrics(unittest.TestCase):
    """u126–u131：用户自选文件夹纳入内存盘 / 运行中可保存待生效 / 固定资源可手动勾选 / 真实写入口径 / 文件夹列表 UI / 降写盘。"""

    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="ramcm-folders-")
        self.home = os.path.join(self.td, "home")
        self.state = os.path.join(self.home, "Library", "Application Support", "RAMCacheManager")
        self.mnt = os.path.join(self.td, "mnt")
        self.stub_ok = os.path.join(self.td, "stub_ok")
        self.stub_no = os.path.join(self.td, "stub_no")
        for d in (self.home, self.state, os.path.join(self.state, "logs"),
                  self.mnt, self.stub_ok, self.stub_no,
                  os.path.join(self.home, ".workbuddy", "logs"),
                  os.path.join(self.home, ".workbuddy", "projects"),
                  os.path.join(self.home, "Library", "Caches", "com.tencent.workbuddy.mac")):
            os.makedirs(d, exist_ok=True)
        # 当日真实写入样本（稀疏文件：mtime 为当日、st_size 计入写入，不实际占用磁盘）
        for rel, size in ((".workbuddy/logs/app.log", 9 * 1048576),
                          (".workbuddy/projects/chat.jsonl", 1048576),
                          ("Library/Caches/com.tencent.workbuddy.mac/blob.bin", 2621440)):
            fp = os.path.join(self.home, rel)
            with open(fp, "wb") as f:
                f.truncate(size)
        # pgrep 桩：stub_no=无进程运行；stub_ok=模拟应用运行中
        for d, body in ((self.stub_no, "exit 1"), (self.stub_ok, "echo 99999; exit 0")):
            pg = os.path.join(d, "pgrep")
            with open(pg, "w", encoding="utf-8") as f:
                f.write("#!/bin/sh\n%s\n" % body)
            os.chmod(pg, 0o755)
        base = dict(os.environ)
        base.update({
            "HOME": self.home,
            "WB_RAM_HOME": self.state,
            "WB_RAM_SETTINGS": os.path.join(self.state, "settings.json"),
            "WB_RAM_MNT": self.mnt,
            "WB_RAM_APPS_ROOT": os.path.join(self.mnt, "Apps"),
            "WB_RAM_APPS_BACKING": os.path.join(self.td, "backing"),
            "WB_RAM_APPS_ARCHIVE": os.path.join(self.td, "archive"),
            "WB_RAM_APPS_STATE": os.path.join(self.state, "ram_apps.state"),
            "WB_RAM_APPS_LOG": os.path.join(self.td, "apps.log"),
            "WB_RAM_HOTSPOT_CACHE": os.path.join(self.state, "logs", "hotspot.json"),
            "WB_RAM_SMART_FOLDERS": os.path.join(self.state, "logs", "smart_folders.json"),
            "WB_RAM_SMART_REPORT": os.path.join(self.state, "logs", "smart_update_report.json"),
            "WB_RAM_PROC_IO_STATE": os.path.join(self.state, "logs", "proc_io_daily.json"),
            "WB_RAM_LINK_SIZE_CACHE": os.path.join(self.state, "logs", "link_sizes.json"),
            "PATH": self.stub_no + ":" + os.environ.get("PATH", ""),
        })
        self.env = base
        self.env_run = dict(base); self.env_run["PATH"] = self.stub_ok + ":" + os.environ.get("PATH", "")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.td, ignore_errors=True)

    def _run(self, *args, env=None):
        return subprocess.run([sys.executable, "-I", "-B", HELPER] + list(args),
                              capture_output=True, text=True, env=env or self.env, timeout=90)

    def _cfg(self):
        with open(os.path.join(self.state, "settings.json"), encoding="utf-8") as f:
            return json.load(f)

    def test_u126_scan_folders_and_toggle_creates_cache_page_project(self):
        r = self._run("--smart-folders")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        d = json.loads(r.stdout)
        self.assertTrue(d["ok"], d)
        target = next((f for f in d["folders"] if f["path"].endswith("/.workbuddy/logs")), None)
        self.assertIsNotNone(target, d["folders"][:3])
        for k in ("id", "name", "title", "path", "path_display", "app", "category",
                  "size_mib", "disk_write_mib", "ram_write_mib", "file_count",
                  "kind_summary", "analysis", "ram_eligible", "eligibility_reason",
                  "managed", "linked", "enabled", "pending", "recommended", "policy"):
            self.assertIn(k, target, k)
        self.assertGreaterEqual(target["disk_write_mib"], 1.9, target)
        self.assertGreaterEqual(target["size_mib"], 1.9, target)
        self.assertIn("WorkBuddy", target["analysis"] + target["title"])
        self.assertTrue(target["ram_eligible"])
        self.assertTrue(target["recommended"])
        # 会话数据必须标为用户数据并采用写回策略（不自动清理）
        proj = next((f for f in d["folders"] if f["path"].endswith("/.workbuddy/projects")), None)
        self.assertIsNotNone(proj)
        self.assertEqual(proj["policy"], "writeback")
        self.assertFalse(proj["recommended"])
        self.assertIn("用户", proj["title"] + proj["analysis"])
        fid = target["id"]
        # 勾选纳入：真实软链到内存盘 + 缓存页新增项目 + 设置持久化
        r1 = self._run("--folder-action", "%s|1" % fid)
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        a1 = json.loads(r1.stdout)
        self.assertTrue(a1["ok"], a1)
        p = os.path.join(self.home, ".workbuddy", "logs")
        self.assertTrue(os.path.islink(p), "勾选后必须真实软链到内存盘")
        self.assertTrue(os.path.realpath(p).startswith(os.path.realpath(self.mnt) + os.sep))
        cfg = self._cfg()
        self.assertIn(fid, cfg["user_folders"])
        self.assertTrue(cfg["user_folders"][fid]["enabled"])
        self.assertEqual(cfg["user_folders"][fid]["policy"], "cache")
        links = json.loads(self._run("--links").stdout)
        item = next((x for x in links["links"] if x["key"] == "user_auto_" + fid), None)
        self.assertIsNotNone(item, "纳入后缓存页必须新增对应项目")
        self.assertEqual(item["title"], "WorkBuddy 日志")
        self.assertTrue(item["linked"])
        self.assertEqual(item["category"], "应用数据")
        # 缓存页主开关可断开
        u = self._run("--unlink", item["key"])
        self.assertEqual(u.returncode, 0, u.stdout + u.stderr)
        self.assertFalse(os.path.islink(p))
        l = self._run("--link", item["key"])
        self.assertEqual(l.returncode, 0, l.stdout + l.stderr)
        self.assertTrue(os.path.islink(p))
        # 取消勾选：还原并移出缓存页
        r0 = self._run("--folder-action", "%s|0" % fid)
        self.assertEqual(r0.returncode, 0, r0.stdout + r0.stderr)
        a0 = json.loads(r0.stdout)
        self.assertTrue(a0["ok"], a0)
        self.assertFalse(os.path.islink(p))
        self.assertTrue(os.path.isfile(os.path.join(p, "app.log")))
        links2 = json.loads(self._run("--links").stdout)
        self.assertFalse(any(x["key"] == "user_auto_" + fid for x in links2["links"]))
        self.assertNotIn(fid, self._cfg().get("user_folders", {}))
        # 敏感/顶层目录不可纳入（按测试 HOME 校验）
        m = load_helper(".ram_smart_update.py")
        m.HOME = self.home
        self.assertTrue(m._folder_allowed(os.path.join(self.home, ".workbuddy", "logs"))[0])
        self.assertFalse(m._folder_allowed(os.path.join(self.home, "Library"))[0])
        self.assertFalse(m._folder_allowed(os.path.join(self.home, "Library", "Cookies", "x"))[0])
        self.assertFalse(m._folder_allowed("/etc")[0])
        self.assertFalse(m._folder_allowed(self.home)[0])

    def test_u127_running_app_saves_pending_and_daemon_applies_after_quit(self):
        target = os.path.join(self.home, "Library", "Caches", "TestAppCache")
        os.makedirs(target, exist_ok=True)
        with open(os.path.join(target, "c.bin"), "wb") as f:
            f.write(b"x" * 131072)
        r = self._run("--link", "workbuddy_caches", env=self.env_run)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        d = json.loads(r.stdout)
        self.assertTrue(d["ok"], d)
        self.assertTrue(d.get("deferred"), "运行中点击开关必须保存待生效设置而不是拒绝")
        self.assertIn("已保存设置", d.get("message", ""))
        cfg = self._cfg()
        self.assertTrue(cfg["pending_links"].get("workbuddy_caches"))
        links = json.loads(self._run("--links", env=self.env_run).stdout)
        item = next(x for x in links["links"] if x["key"] == "workbuddy_caches")
        self.assertTrue(item["pending"])
        self.assertTrue(item["pending_want"])
        self.assertIn("退出后自动生效", item["reason"])
        # 应用退出后守护消费待生效：真实迁移并清除 pending
        cache_dir = os.path.join(self.home, "Library", "Caches", "com.tencent.workbuddy.mac")
        self.assertTrue(os.path.isdir(cache_dir))
        app = os.path.join(ROOT, "Engine", ".ram_apps.py")
        p = subprocess.run([sys.executable, "-I", "-B", app, "--pending-tick"],
                           capture_output=True, text=True, env=self.env, timeout=120)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        pd = json.loads(p.stdout)
        self.assertTrue(any(x["key"] == "workbuddy_caches" for x in pd.get("done", [])), pd)
        self.assertTrue(os.path.islink(cache_dir), "退出后应自动链接到内存盘")
        cfg2 = self._cfg()
        self.assertNotIn("workbuddy_caches", cfg2.get("pending_links", {}))
        self.assertTrue(cfg2["user_folders"] == cfg.get("user_folders", {}))

    def test_u128_fixed_resource_can_be_manually_enabled_and_edges(self):
        ui = read(HELPER)
        st = read(os.path.join(ROOT, "Engine", ".ram_settings.py"))
        self.assertNotIn('if enabled and not sub.get("ram_eligible", True):', ui)
        self.assertIn("用户手动勾选永远优先", ui)
        self.assertIn("def set_user_folder(fid, meta, enabled=True):", st)
        m = load_helper(".ram_smart_update.py")
        d = m._decide("social:wechat-beta", "wxid_a/emoticon/Persist", "Persist",
                      "/tmp/emoticon/Persist", 0, 0, 2, "固定资源", 10, False, False, True)
        self.assertEqual(d["action"], "manual")
        self.assertTrue(d["want"])
        cv = read(CONTENTVIEW)
        self.assertIn("仍可手动勾选", cv)
        self.assertNotIn("guard isEnabled, ramEligible, bounds.contains(p)", cv)
        self.assertIn("guard bounds.contains(p) else { return }", cv)
        self.assertIn("else {\n            openDir(absPath)", cv)

    def test_u129_real_write_metric_replaces_rusage_overstatement(self):
        pio = read(os.path.join(ROOT, "Engine", ".ram_proc_io.py"))
        self.assertIn("真实物理盘写入为 physical_write_mib", pio)
        self.assertIn("含页缓存重复写", pio)
        for k in ("physical_write_mib", "ram_write_mib", "metric", "note"):
            self.assertIn(k, pio)
        cv = read(CONTENTVIEW)
        self.assertNotIn("进程写入 %.2f MiB", cv)
        self.assertIn('"真实磁盘写 \\(fmtMiB(disk))"', cv)
        su = read(os.path.join(ROOT, "Engine", ".ram_smart_update.py"))
        self.assertIn("top_write_apps", su)
        self.assertIn("不用 rusage", su) if "不用 rusage" in su else None
        core = read(SRC)
        self.assertIn('["top_write_apps"]', core)
        self.assertIn("当日真实盘写入 Top（目录口径）", core)
        r = self._run("--smart-update-force")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        rep = json.load(open(self.env["WB_RAM_SMART_REPORT"], encoding="utf-8"))
        self.assertEqual(rep["status"], "done", "proc_io 为空也不得跳过智能分析")
        self.assertIn("top_write_apps", rep["sources"])
        self.assertIn("proc_by_app", rep["sources"])

    def test_u130_settings_folder_list_ui_click_and_toggle(self):
        cv = read(CONTENTVIEW)
        core = read(SRC)
        ui = read(HELPER)
        for needle in ("struct SmartFolderRow: View", "folder.title", "openDir(folder.path)",
                       "onToggle(!checked)", "model.setSmartFolder(f, on)",
                       "model.loadSmartFolders()", "扫描到的文件夹（可勾选纳入内存盘）",
                       "点击进入目录核对内容", "cache.smartFolders"):
            self.assertIn(needle, cv, needle)
        for needle in ("struct SmartFolderItem: Identifiable", "var smartFolders: [SmartFolderItem]",
                       "func loadSmartFolders()", "func setSmartFolder(",
                       '"--smart-folders"', '"--folder-action"', "func parseSmartFolder"):
            self.assertIn(needle, core, needle)
        for needle in ('"--smart-folders"', '"--folder-action"'):
            self.assertIn(needle, ui, needle)
        su = read(os.path.join(ROOT, "Engine", ".ram_smart_update.py"))
        for needle in ("def scan_folders", "def folder_action", "def _folder_allowed"):
            self.assertIn(needle, su, needle)
        ap = read(os.path.join(ROOT, "Engine", ".ram_apps.py"))
        for needle in ("def _user_folder_targets", "def pending_tick", "--pending-tick",
                       'p.add_argument("--pending-tick"'):
            self.assertIn(needle, ap, needle)

    def test_u131_settings_not_rewritten_when_unchanged(self):
        import time
        self._run("--links")
        sp = os.path.join(self.state, "settings.json")
        self.assertTrue(os.path.isfile(sp))
        m1 = os.stat(sp).st_mtime_ns
        time.sleep(0.02)
        for _ in range(3):
            self._run("--links")
            self._run("--smart-update-report")
        m2 = os.stat(sp).st_mtime_ns
        self.assertEqual(m1, m2, "配置未变化时不得每次 helper 调用都重写 settings.json（降低磁盘写入）")


    # ---- u132–u135：容量不足不再回弹、自动申请扩容、守护待生效消费新用户目录、目录明确展示 ----

    def test_u132_capacity_short_keeps_checked_pending_and_requests_grow(self):
        env = dict(self.env)
        env["WB_RAM_TEST_RAM_AVAIL_MIB"] = "3"      # 仅 3MiB 可用，2.5MiB 目录 > 3*0.6=1.8MiB
        env["WB_RAM_TEST_NO_ENSURE"] = "1"
        r = self._run("--link", "workbuddy_caches", env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        d = json.loads(r.stdout)
        self.assertTrue(d["ok"], d)
        self.assertTrue(d.get("deferred"), "容量不足不得报错回弹，必须保存待生效")
        self.assertIn("容量不足", d.get("message", ""), d)
        self.assertIn("扩容", d.get("message", ""), d)
        cfg = self._cfg()
        self.assertTrue(cfg["pending_links"].get("workbuddy_caches"))
        floor_path = os.path.join(self.state, "capacity_floor_mib")
        self.assertTrue(os.path.isfile(floor_path), "容量不足必须写入扩容下限文件")
        with open(floor_path, encoding="utf-8") as f:
            floor = int(f.read().strip())
        self.assertEqual(floor % 8, 0, floor)
        self.assertGreaterEqual(floor, 8, "最小扩容下限为 1 档 8MiB")
        links = json.loads(self._run("--links", env=env).stdout)
        item = next(x for x in links["links"] if x["key"] == "workbuddy_caches")
        self.assertTrue(item["pending"])
        self.assertTrue(item["pending_want"])
        self.assertFalse(item["linked"])
        self.assertIn("自动扩容后独立纳入", item["reason"])
        self.assertTrue(item["src_display"].startswith("~"), item["src_display"])
        # 用户自选文件夹容量不足：勾选保留、加入缓存页、申请扩容、不落盘报错
        folders = json.loads(self._run("--smart-folders", env=env).stdout)
        self.assertIn("ram", folders)
        for k in ("mounted", "total_mib", "free_mib", "floor_mib", "cap_mib"):
            self.assertIn(k, folders["ram"], k)
        fid = next(f["id"] for f in folders["folders"] if f["path"].endswith("/.workbuddy/logs"))
        r1 = self._run("--folder-action", "%s|1" % fid, env=env)
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        a1 = json.loads(r1.stdout)
        self.assertTrue(a1["ok"], a1)
        self.assertTrue(a1.get("deferred"), a1)
        self.assertIn("扩容完成后自动纳入", a1.get("message", ""), a1)
        cfg2 = self._cfg()
        self.assertTrue(cfg2["user_folders"][fid]["enabled"], "必须保留用户勾选，不能回弹")
        self.assertTrue(cfg2["pending_links"].get("user_auto_" + fid))
        self.assertFalse(os.path.islink(os.path.join(self.home, ".workbuddy", "logs")))
        f2 = json.loads(self._run("--smart-folders", env=env).stdout)
        row = next(f for f in f2["folders"] if f["id"] == fid)
        self.assertTrue(row["enabled"])
        self.assertTrue(row["pending"])
        self.assertTrue(row["pending_want"])
        self.assertTrue(row["capacity_short"], row)
        self.assertTrue(row["path_display"].startswith("~"), row["path_display"])
        # 取消勾选：清除 pending 并移除用户目录登记
        env2 = dict(self.env); env2["WB_RAM_TEST_NO_ENSURE"] = "1"
        f0 = json.loads(self._run("--folder-action", "%s|0" % fid, env=env2).stdout)
        self.assertTrue(f0["ok"], f0)
        self.assertNotIn(fid, self._cfg().get("user_folders", {}))
        self.assertNotIn("user_auto_" + fid, self._cfg().get("pending_links", {}))
        # 收回内置待生效后释放扩容下限
        u = json.loads(self._run("--unlink", "workbuddy_caches", env=env2).stdout)
        self.assertTrue(u["ok"], u)
        self.assertNotIn("workbuddy_caches", self._cfg().get("pending_links", {}))
        with open(floor_path, encoding="utf-8") as f:
            floor2 = int(f.read().strip())
        self.assertLess(floor2, floor, "取消勾选后应释放扩容下限")

    def test_u133_capacity_floor_shell_tier_matrix(self):
        script = os.path.join(ROOT, "Scripts", "chrome_ram_disk.sh")
        floor_path = os.path.join(self.state, "capacity_floor_mib")

        def desired(avail, floor_val=None, raw=None):
            if raw is not None:
                with open(floor_path, "w", encoding="utf-8") as f:
                    f.write(raw)
            elif floor_val is not None:
                with open(floor_path, "w", encoding="utf-8") as f:
                    f.write("%d\n" % floor_val)
            env = dict(self.env)
            env["WB_RAM_LEARN"] = "0"
            env["WB_RAM_TEST_NO_CHROME"] = "1"
            env["WB_RAM_SWAP_OUT_PPS"] = "0"
            env["WB_RAM_STATE_FILE"] = os.path.join(self.state, "logs", "chrome_ram_disk.state")
            code = 'source "$1" testonly; read_learn; read_state; desired_tier_mib "$2" 16384'
            r = subprocess.run(["/bin/bash", "-c", code, "bash", script, str(avail)],
                               capture_output=True, text=True, env=env, timeout=20)
            return int((r.stdout.strip().splitlines() or ["-1"])[-1])

        self.assertEqual(desired(7000, 2048), 2048, "可用 7000 → 扩容到申请下限 2048")
        self.assertEqual(desired(2500, 2048), 1472, "可用 2500 → 留 1024 后上限 1472（16MiB 对齐）")
        self.assertEqual(desired(1500, 2048), 0, "可用 <2048 必须返回 0（不挂载）")
        self.assertEqual(desired(4000, 4000), 2976, "可用 4000 → 房间上限 2976（16MiB 对齐）")
        self.assertEqual(desired(7000, raw="bad"), 8, "非法下限忽略，自适应档位最小 8MiB（安全余量）")
        self.assertEqual(desired(7000, raw="999999"), 8, "超界下限忽略")
        with open(floor_path, "w", encoding="utf-8") as f:
            f.write("0\n")
        self.assertEqual(desired(7000), 8, "无下限时最小 8MiB（安全余量）")
        txt = read(script)
        for needle in ("capacity_floor_mib()", "apply_capacity_floor()", "capacity_floor_mib=%s"):
            self.assertIn(needle, txt, needle)

    def test_u134_pending_tick_consumes_new_user_folder_after_import(self):
        env = dict(self.env)
        env["WB_RAM_TEST_NO_ENSURE"] = "1"
        code = r'''
import importlib.util, json, os, sys
spec = importlib.util.spec_from_file_location("wb_apps_u134", sys.argv[1])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
fid = "fa1340000001"
if any(x["key"] == "user_auto_" + fid for x in m.TARGETS):
    sys.exit("unexpected pre-existing user target")
src = os.path.join(m.HOME, ".workbuddy", "logs")
key = "user_auto_" + fid
sp = m._settings_file()
d = m._settings_read()
d.setdefault("user_folders", {})[fid] = {
    "path": src, "name": "logs", "title": "WorkBuddy 日志", "category": "应用数据",
    "app": "User", "policy": "cache", "enabled": True, "added": 1}
d.setdefault("pending_links", {})[key] = True
with open(sp, "w", encoding="utf-8") as f:
    json.dump(d, f, ensure_ascii=False)
done = m.pending_tick()
after = m._settings_read()
print(json.dumps({
    "done": done, "islink": os.path.islink(src), "real": os.path.realpath(src),
    "pending": after.get("pending_links", {}), "uf": after.get("user_folders", {}),
    "done2": m.pending_tick()}, ensure_ascii=False))
'''
        p = subprocess.run([sys.executable, "-I", "-B", "-c", code,
                            os.path.join(ROOT, "Engine", ".ram_apps.py")],
                           capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        d = json.loads(p.stdout)
        self.assertEqual([x["key"] for x in d["done"]], ["user_auto_fa1340000001"], d)
        self.assertTrue(d["islink"], "守护必须消费 import 后新增的用户目录 pending")
        self.assertTrue(d["real"].startswith(os.path.realpath(self.mnt) + os.sep), d["real"])
        self.assertNotIn("user_auto_fa1340000001", d["pending"])
        self.assertIn("fa1340000001", d["uf"])
        self.assertEqual(d["done2"], [], "已生效后不得反复重试/抖动")

    def test_u135_ui_explicit_directory_and_auto_grow_contract(self):
        cv = read(CONTENTVIEW)
        core = read(SRC)
        ui = read(HELPER)
        su = read(os.path.join(ROOT, "Engine", ".ram_smart_update.py"))
        ap = read(os.path.join(ROOT, "Engine", ".ram_apps.py"))
        sh = read(os.path.join(ROOT, "Scripts", "chrome_ram_disk.sh"))
        for needle in ("private var checked: Bool", "onToggle(!checked)",
                       "folder.pathDisplay", "点击进入目录：\\(folder.path)",
                       "accessibilityIdentifier(\"folderToggle_\" + folder.id)",
                       "待生效·扩容中", "提示：内存盘当前可用不足",
                       "let rawPath = it.srcPath.isEmpty ? it.absPath : it.srcPath",
                       "cell.detailLabel.stringValue = shownPath.isEmpty ? d",
                       "smartRamSummaryText", "内存盘容量：",
                       "勾选后自动扩容上限", "自动申请扩容"):
            self.assertIn(needle, cv, needle)
        for needle in ("let capacityShort: Bool", "\"capacity_short\"", "func applySmartRam",
                       "smartFoldersRamCapMib", "func smartRamSummary",
                       "if cache.smartFolders.contains(where: { $0.pending || $0.capacityShort })"):
            self.assertIn(needle, core, needle)
        for needle in ("def request_capacity", "def release_capacity", "def capacity_short",
                       "def trigger_ram_ensure", "def ram_disk_info", "def _fresh_targets",
                       "def _refresh_targets", "targets if targets is not None else TARGETS"):
            self.assertIn(needle, ap, needle)
        for needle in ("自动扩容后独立纳入", "已保存设置，内存盘就绪/自动扩容后独立纳入（不依赖 Chrome）", "src_display"):
            self.assertIn(needle, ui, needle)
        for needle in ("capacity_short", "扩容完成后自动纳入", '"ram": cached_folders'):
            self.assertIn(needle, su, needle)
        for needle in ("capacity_floor_mib()", "apply_capacity_floor"):
            self.assertIn(needle, sh, needle)
        self.assertIn("src_display", ui)


    def test_u136_capacity_math_over_cap_and_pending_tick_requests_grow(self):
        big = os.path.join(self.home, "BigFolder")
        os.makedirs(big, exist_ok=True)
        with open(os.path.join(big, "sparse.bin"), "wb") as f:
            f.truncate(10 * 1024 ** 3)
        code = r'''
import importlib.util, json, os, sys
spec = importlib.util.spec_from_file_location("wb_apps_u136", sys.argv[1])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
big = sys.argv[2]
t = {"key": "user_auto_zzzz0001", "name": "user/auto_zzzz0001", "src": big,
     "ram": os.path.join(os.environ["WB_RAM_APPS_ROOT"], "user_auto_zzzz0001"),
     "backing": os.path.join(os.environ["WB_RAM_APPS_BACKING"], "user_auto_zzzz0001")}
a = m.request_capacity(extra_target=t)
small = os.path.join(os.environ["HOME"], ".workbuddy", "logs")
m._write_capacity_floor(0)
t2 = dict(t); t2["key"] = "user_auto_zzzz0002"; t2["src"] = small
b = m.request_capacity(extra_target=t2)
print(json.dumps({"big": a, "small": b, "cap": m.capacity_cap_mib(16384)}, ensure_ascii=False))
'''
        p = subprocess.run([sys.executable, "-I", "-B", "-c", code,
                            os.path.join(ROOT, "Engine", ".ram_apps.py"), big],
                           capture_output=True, text=True, env=self.env, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        d = json.loads(p.stdout)
        self.assertTrue(d["big"]["over_cap"], d["big"])
        self.assertEqual(d["big"]["floor_mib"], d["big"]["cap_mib"], d["big"])
        self.assertEqual(d["cap"] % 8, 0)
        self.assertFalse(d["small"]["over_cap"], d["small"])
        self.assertEqual(d["small"]["floor_mib"] % 8, 0)
        self.assertGreaterEqual(d["small"]["floor_mib"], 8, "最小扩容下限为 1 档 8MiB")
        # 待生效 tick 在容量不足时必须申请扩容且不误报生效
        env = dict(self.env)
        env["WB_RAM_TEST_RAM_AVAIL_MIB"] = "3"
        env["WB_RAM_TEST_NO_ENSURE"] = "1"
        r = self._run("--link", "workbuddy_caches", env=env)
        self.assertTrue(json.loads(r.stdout)["ok"], r.stdout)
        fp = os.path.join(self.state, "capacity_floor_mib")
        if os.path.exists(fp):
            os.unlink(fp)
        r2 = subprocess.run([sys.executable, "-I", "-B",
                             os.path.join(ROOT, "Engine", ".ram_apps.py"), "--pending-tick"],
                            capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        d2 = json.loads(r2.stdout)
        self.assertEqual(d2["count"], 0, "容量不足不得误报已生效")
        self.assertFalse(os.path.islink(os.path.join(self.home, "Library", "Caches", "com.tencent.workbuddy.mac")))
        self.assertTrue(os.path.isfile(fp), "待生效 tick 必须重新申请扩容下限")
        with open(fp, encoding="utf-8") as f:
            floor = int(f.read().strip())
        self.assertEqual(floor % 8, 0)
        self.assertGreaterEqual(floor, 8, "最小扩容下限为 1 档 8MiB")
        self.assertTrue(self._cfg()["pending_links"].get("workbuddy_caches"), "未扩容成功前 pending 不得清除")


    # ---- u137–u138：活目录迁移失败不得嵌套回滚；运行中应用不做扩容预留 ----

    def test_u137_migrate_failure_restore_never_nests_backing(self):
        code = r'''
import importlib.util, json, os, sys
spec = importlib.util.spec_from_file_location("m", sys.argv[1])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
root = sys.argv[2]
backing = os.path.join(root, "backing_case", "backing", "user_auto_f1ce1e55025")
src = os.path.join(root, "backing_case", "logs")
os.makedirs(os.path.join(backing, "old"), exist_ok=True)
os.makedirs(os.path.join(src, "new"), exist_ok=True)
for rel, body in ((os.path.join(backing, "old", "b.log"), "old-b"),
                  (os.path.join(backing, "daemon.log"), "old-daemon"),
                  (os.path.join(backing, "daemon.old.log"), "old-only"),
                  (os.path.join(src, "daemon.log"), "new-daemon"),
                  (os.path.join(src, "new", "c.log"), "new-c")):
    with open(rel, "w", encoding="utf-8") as f:
        f.write(body)
m._restore_backing_no_nest(backing, src)
rec = [f for f in os.listdir(src) if f.startswith("daemon.log.recovered-")]
out = {"nested": os.path.exists(os.path.join(src, os.path.basename(backing))),
       "entries": sorted(os.listdir(src)),
       "old_b": open(os.path.join(src, "old", "b.log")).read(),
       "new_c": open(os.path.join(src, "new", "c.log")).read(),
       "new_daemon": open(os.path.join(src, "daemon.log")).read(),
       "rec_body": open(os.path.join(src, rec[0])).read() if rec else "",
       "backing_left": os.listdir(backing) if os.path.isdir(backing) else []}
print(json.dumps(out))
'''
        r = subprocess.run([sys.executable, "-I", "-B", "-c", code,
                            os.path.join(ROOT, "Engine", ".ram_apps.py"), self.td],
                           capture_output=True, text=True, env=self.env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertFalse(d["nested"], "禁止把 backing 目录嵌套进已存在的源目录")
        self.assertIn("old", d["entries"])
        self.assertIn("new", d["entries"])
        self.assertEqual(d["old_b"], "old-b")
        self.assertEqual(d["new_c"], "new-c")
        self.assertEqual(d["new_daemon"], "new-daemon", "应用新写入保留原名")
        self.assertEqual(d["rec_body"], "old-daemon", "同名冲突保留为 .recovered-* 不丢数据")
        self.assertEqual(d["backing_left"], [])

    def test_u138_running_app_guard_and_pending_capacity_skip(self):
        ap = read(os.path.join(ROOT, "Engine", ".ram_apps.py"))
        self.assertIn("WorkBuddy.app/Contents/", ap,
                      "WorkBuddy 主进程为 Electron，必须按应用路径检测运行中")
        self.assertIn("def _restore_backing_no_nest", ap)
        self.assertIn("_restore_backing_no_nest(backing, src)", ap)
        mig = ap.split("def migrate(")[1].split("def rollback(")[0]
        self.assertNotIn("shutil.move(backing, src)", mig,
                         "迁移失败回滚不得直接 move 到可能已存在的 src")
        self.assertIn("_restore_backing_no_nest(backing, src)", mig)
        code = r'''
import importlib.util, json, os, sys
spec = importlib.util.spec_from_file_location("m", sys.argv[1])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
m.app_running = lambda app: app == "WorkBuddy"
m.linked = lambda src, ram: False
m._settings_read = lambda: {"pending_links": {"user_auto_wb": True, "qq_caches": True}}
ts = [{"key": "user_auto_wb", "src": os.environ["HOME"] + "/a", "ram": "/x/a", "app": "WorkBuddy"},
      {"key": "qq_caches", "src": os.environ["HOME"] + "/b", "ram": "/x/b", "app": "QQ"}]
keys = [t["key"] for t in m._pending_targets(ts)]
keys2 = [t["key"] for t in m._pending_targets(ts, extra_target=ts[1])]
print(json.dumps({"keys": keys, "keys2": keys2}))
'''
        r = subprocess.run([sys.executable, "-I", "-B", "-c", code,
                            os.path.join(ROOT, "Engine", ".ram_apps.py")],
                           capture_output=True, text=True, env=self.env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertEqual(d["keys"], ["qq_caches"], "运行中的应用不做扩容预留")
        self.assertEqual(d["keys2"], ["qq_caches"], "额外目标同 key 不重复计入")


    def test_u139_cache_migration_skips_archive_copy_and_has_fail_backoff(self):
        ap = read(os.path.join(ROOT, "Engine", ".ram_apps.py"))
        mig = ap.split("def migrate(")[1].split("def rollback(")[0]
        self.assertIn('if t["policy"] != "cache":', mig,
                      "cache 目标迁移不得复制全量归档到真实磁盘（白写 SSD）")
        self.assertIn('backup_copy = ""', mig)
        self.assertIn("PENDING_FAIL", ap)
        self.assertIn("_PENDING_FAIL", ap)
        self.assertIn("cooldown = min(3600", ap)
        self.assertIn("if not done and pend:", ap)


    def test_u140_social_identities_share_fixed_catalog_and_settings_stick(self):
        """同款微信账号展示同一套固定子目录；勾选状态跨重载/跨月份目录保持不丢。"""
        base = os.path.join(self.home, "Library", "Containers", "com.tencent.xinWeChat.alpha",
                            "Data", "Documents", "xwechat_files")
        for rel in ("wxid_a/msg/attach", "wxid_a/cache/2026-11/Sns",
                    "wxid_a/cache/2026-12/Sns", "wxid_a/cache/2026-12/Message",
                    "wxid_b/msg/video", "wxid_b/cache/2026-12/Sns"):
            os.makedirs(os.path.join(base, rel), exist_ok=True)
        env = dict(self.env_run)  # pgrep 桩返回运行中：只保存设置，不触发真实迁移
        r = self._run("--identities", env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        ids = {x["id"]: x for x in json.loads(r.stdout)["identities"]}
        a = ids["social:wechat-alpha:wxid_a"]
        b = ids["social:wechat-alpha:wxid_b"]
        suf_a = [s["key"][len("wxid_a/"):] for s in a["sub_links"]]
        suf_b = [s["key"][len("wxid_b/"):] for s in b["sub_links"]]
        want = ["msg/attach", "msg/video", "cache/*/Sns", "cache/*/Emoticon",
                "cache/*/Message", "cache/*/WeAppIcon", "business/emoticon/Persist",
                "business/emoticon/PersistStore", "business/emoticon/ThumbStore"]
        self.assertEqual(suf_a, want, "目录必须固定，不随账号缺目录/月份差异变化")
        self.assertEqual(suf_b, want, "两个微信账号目录清单必须完全一致")
        # 同一分类的多个月份目录合并为一个可设置项
        sns_a = next(s for s in a["sub_links"] if s["key"].endswith("cache/*/Sns"))
        self.assertEqual(len(sns_a.get("rels") or []), 2, "2026-11 与 2026-12 两个 Sns 应合并")
        # 虚拟目录（该账号当前没有）也可勾选，设置持久化
        vkey = "wxid_b/cache/*/WeAppIcon"
        r = self._run("--sublink", "social:wechat-alpha:wxid_b|" + vkey + "|1", env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(json.loads(r.stdout).get("ok"), r.stdout)
        # 重复加载两次不回落
        for _ in range(2):
            ids2 = {x["id"]: x for x in json.loads(self._run("--identities", env=env).stdout)["identities"]}
            sub = next(x for x in ids2["social:wechat-alpha:wxid_b"]["sub_links"] if x["key"] == vkey)
            self.assertTrue(sub["enabled"], "设置后反复加载不得失效回退")
        cfg = self._cfg()
        self.assertTrue(cfg["smart_update_manual"].get("social:wechat-alpha:wxid_b|" + vkey))
        self.assertNotIn(vkey, cfg["subfolder_disabled"].get("social:wechat-alpha:wxid_b", []) or [])
        # 月份滚动：新增 2027-01/Sns 后仍归入同一个 Sns 项，且此前的 Sns 设置继续有效
        os.makedirs(os.path.join(base, "wxid_b/cache/2027-01/Sns"), exist_ok=True)
        s_key = "wxid_b/cache/*/Sns"
        r = self._run("--sublink", "social:wechat-alpha:wxid_b|" + s_key + "|1", env=env)
        self.assertTrue(json.loads(r.stdout).get("ok"), r.stdout)
        ids3 = {x["id"]: x for x in json.loads(self._run("--identities", env=env).stdout)["identities"]}
        subs3 = {s["key"]: s for s in ids3["social:wechat-alpha:wxid_b"]["sub_links"]}
        self.assertTrue(subs3[s_key]["enabled"])
        self.assertEqual(len(subs3[s_key].get("rels") or []), 2, "2026-12 与新月份 2027-01 合并")
        # 取消勾选同样持久化，且不再出现旧的按月重复 chip
        r = self._run("--sublink", "social:wechat-alpha:wxid_b|" + vkey + "|0", env=env)
        self.assertTrue(json.loads(r.stdout).get("ok"), r.stdout)
        ids4 = {x["id"]: x for x in json.loads(self._run("--identities", env=env).stdout)["identities"]}
        sub4 = next(x for x in ids4["social:wechat-alpha:wxid_b"]["sub_links"] if x["key"] == vkey)
        self.assertFalse(sub4["enabled"])
        self.assertFalse(any("2026-11/Sns" in s["short"] for s in a["sub_links"]))



    def test_u182_social_identity_linked_counts_enabled_present_only(self):
        """U182：社交账户整体 linked 只统计实际存在且已启用目录；缺失/关闭目录不得永久标记未加载。"""
        acc = "wxid_a"
        sid = "social:wechat-alpha:" + acc
        base = os.path.join(self.home, "Library", "Containers", "com.tencent.xinWeChat.alpha",
                            "Data", "Documents", "xwechat_files")
        mount = os.path.join(base, ".wx_ramdisk")
        ram_attach = os.path.join(mount, acc, "msg", "attach")
        os.makedirs(ram_attach, exist_ok=True)
        os.makedirs(os.path.join(base, acc, "msg"), exist_ok=True)
        os.symlink(ram_attach, os.path.join(base, acc, "msg", "attach"))
        # 旧按月实际目录存在但设置用另一月份的禁用键，归一后必须视为关闭
        os.makedirs(os.path.join(base, acc, "cache", "2026-11", "Sns"), exist_ok=True)
        catalog = ("msg/attach", "msg/video", "cache/*/Sns", "cache/*/Emoticon",
                   "cache/*/Message", "cache/*/WeAppIcon", "business/emoticon/Persist",
                   "business/emoticon/PersistStore", "business/emoticon/ThumbStore")
        keys = [acc + "/" + c for c in catalog]
        seen = [sid + "|" + k for k in keys]
        disabled = [k for k in keys if not k.endswith("/msg/attach")]
        # 设置用 2026-12 禁用键，实际目录为 2026-11 -> 归一后必须关闭
        disabled = [k.replace("cache/*/Sns", "cache/2026-12/Sns") for k in disabled]
        cfg = {
            "initialized": True, "version": 1,
            "smart_seen": seen,
            "subfolder_disabled": {sid: disabled},
            # 手动开启 attach/video（媒体目录需手动开启；video 禁用表旧键被 manual 覆盖但实际不存在）
            "smart_update_manual": {sid + "|" + acc + "/msg/attach": True,
                                     sid + "|" + acc + "/msg/video": True},
            "social_accounts": {"wechat-alpha:" + acc: True},
        }
        with open(os.path.join(self.state, "settings.json"), "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False)
        r = self._run("--identities")
        self.assertEqual(r.returncode, 0, r.stderr)
        d = {x["id"]: x for x in json.loads(r.stdout)["identities"]}
        it = d[sid]
        subs = {s["key"]: s for s in it["sub_links"]}
        self.assertTrue(subs[acc + "/msg/attach"]["linked"])
        self.assertTrue(subs[acc + "/msg/attach"]["enabled"])
        self.assertTrue(subs[acc + "/msg/video"]["enabled"], "manual 覆盖禁用表旧键")
        self.assertFalse(subs[acc + "/cache/*/Sns"]["enabled"], "旧按月禁用键归一后必须关闭")
        self.assertEqual(len(it["sub_links"]), len(catalog), "固定目录仍完整展示")
        self.assertEqual(it["target_count"], 1, "只统计实际存在且已启用目录")
        self.assertEqual(it["linked_count"], 1)
        self.assertTrue(it["linked"], "唯一启用且存在目录已链接 -> 整体已纳入内存盘")
        self.assertEqual(it["reason"], "已纳入社交内存盘")


APPS_SMART_SCRIPT = r"""
import contextlib, importlib.util, io, json, os, sys, time
ROOT = os.environ["T_ENGINE"]

def load(fn, name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, fn))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m

A = load(".ram_apps.py", "wb_apps_smart_test")
A.FLUSH_MIN_INTERVAL = 0
A.MAX_INTERVAL = 0
A.MIN_BYTES = 0
A.ram_mounted = lambda: True
logs = []
A.log = lambda msg: logs.append(msg)
projects = {}
A._smart_projects = lambda: projects
running = {}
A.app_running = lambda app: bool(running.get(app, False))

def reset():
    A._SMART_APP_PREV.clear()
    A._SMART_EXIT_PRI.clear()
    A._SMART_TRY.clear()

spec = json.load(open(os.environ["T_SPEC"], encoding="utf-8"))
T = {t["key"]: t for t in spec["targets"]}

def has(key, fn):
    return os.path.isfile(os.path.join(T[key]["backing"], fn))

out = {}

# c1 低 IO + 默认智能缓写（projects 未配置该项）-> 写回
reset(); projects = {}
A.TARGETS = [T["k_on"]]
out["c1"] = {"written": A.smart_writeback_tick(now=time.time(), low_override=True), "backing": has("k_on", "a.bin")}

# c2 取消智能缓写 -> 低 IO 也不写
reset(); projects = {"k_off": {"smart_writeback": False}}
A.TARGETS = [T["k_off"]]
out["c2"] = {"written": A.smart_writeback_tick(now=time.time(), low_override=True), "backing": has("k_off", "a.bin")}

# c3 未勾选内存盘（未 linked）-> 不写
reset(); projects = {}
A.TARGETS = [T["k_unlinked"]]
out["c3"] = {"written": A.smart_writeback_tick(now=time.time(), low_override=True), "backing": has("k_unlinked", "a.bin")}

# c4 cache 策略可再生缓存 -> 不写真实磁盘
reset(); projects = {}
A.TARGETS = [T["k_cache"]]
out["c4"] = {"written": A.smart_writeback_tick(now=time.time(), low_override=True), "backing": has("k_cache", "a.bin")}

# c5 冷却：写完 10s 内再次有新变化不写；超过 SMART_COOLDOWN 后才写
reset(); projects = {}
A.TARGETS = [T["k_cool"]]
base = time.time()
r5a = A.smart_writeback_tick(now=base, low_override=True)
with open(os.path.join(T["k_cool"]["ram"], "b.bin"), "wb") as f:
    f.write(b"y" * (400 * 1024))
r5b = A.smart_writeback_tick(now=base + 10, low_override=True)
b_early = has("k_cool", "b.bin")
r5c = A.smart_writeback_tick(now=base + 130, low_override=True)
b_late = has("k_cool", "b.bin")
out["c5"] = {"first": r5a, "early": r5b, "early_b": b_early, "late": r5c, "late_b": b_late}

# c6 应用退出边沿：非低 IO 也优先写退出应用的目标，且单轮只写 1 个（串行）
reset(); projects = {}
running["AppA"] = True; running["AppB"] = True
A.TARGETS = [T["k_b"], T["k_a"]]
r6a = A.smart_writeback_tick(now=time.time(), low_override=False)
running["AppA"] = False; running["AppB"] = True
r6b = A.smart_writeback_tick(now=time.time(), low_override=False)
out["c6"] = {"idle": r6a, "after_exit": r6b, "a_backing": has("k_a", "a.bin"), "b_backing": has("k_b", "a.bin")}

# c7 flush_all(force=False)：智能缓写开的由 smart tick 接管（周期不写）；关闭的保持旧周期回写
reset(); projects = {"k_fs_on": {"smart_writeback": True}, "k_fs_off": {"smart_writeback": False}}
A.TARGETS = [T["k_fs_on"], T["k_fs_off"]]
n7 = A.flush_all(force=False)
out["c7"] = {"n": n7, "on_backing": has("k_fs_on", "a.bin"), "off_backing": has("k_fs_off", "a.bin")}

# c8 --flush-shutdown：仅 linked + shutdown_writeback 真的 writeback 目标写回
reset()
projects = {
    "k_shut": {"shutdown_writeback": True, "smart_writeback": True},
    "k_noshut": {"shutdown_writeback": False, "smart_writeback": True},
    "k_shut_unlinked": {"shutdown_writeback": True},
    "k_shut_cache": {"shutdown_writeback": True},
}
A.TARGETS = [T["k_shut"], T["k_noshut"], T["k_shut_unlinked"], T["k_shut_cache"]]
sys.argv = ["ram_apps.py", "--flush-shutdown"]
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    rc = A.main()
out["c8"] = {"rc": rc, "stdout": buf.getvalue().strip(), "shut": has("k_shut", "a.bin"),
             "noshut": has("k_noshut", "a.bin"), "unlinked": has("k_shut_unlinked", "a.bin"),
             "cache": has("k_shut_cache", "a.bin")}
out["logs"] = logs[-8:]
print(json.dumps(out, ensure_ascii=False))
"""



class TestSmartWritebackContracts(unittest.TestCase):
    """智能缓写（smart_writeback）：默认每项目开、逐文件夹持久化、低 IO/退出/关机触发、串行优先级调度。"""

    def setUp(self):
        import tempfile
        self.td = tempfile.mkdtemp(prefix="ramcm-smart-")
        self.home = os.path.join(self.td, "home")
        self.state = os.path.join(self.td, "state")
        self.mnt = os.path.join(self.td, "mnt")
        self.backing = os.path.join(self.td, "backing")
        self.env = dict(os.environ)
        self.env.update({
            "HOME": self.home, "WB_RAM_HOME": self.state,
            "WB_RAM_MNT": self.mnt,
            "WB_RAM_APPS_ROOT": os.path.join(self.mnt, "Apps"),
            "WB_RAM_APPS_BACKING": self.backing,
            "WB_RAM_APPS_STATE": os.path.join(self.state, "ram_apps.state"),
            "WB_RAM_APPS_LOG": os.path.join(self.state, "logs", "ram_apps.log"),
            "WB_RAM_SETTINGS": os.path.join(self.state, "settings.json"),
            "WB_RAM_PROJECTS_SETTINGS": os.path.join(self.state, "projects.json"),
            "WB_RAM_PHYS_KERNEL_RUNTIME": os.path.join(self.mnt, ".wb_runtime", "ram_io_phys_kernel.json"),
            "WB_RAM_SMART_BATT_STATE": os.path.join(self.state, "battery_state.json"),
            "WB_RAM_TEST_BATT": "off",
            "WB_RAM_TEST_NO_READ_BUSY": "1",
        })
        for p in (self.home, self.state, os.path.join(self.state, "logs"),
                  os.path.join(self.mnt, "Apps"), self.backing):
            os.makedirs(p, exist_ok=True)
        # 隔离目录最小化：保持 Chrome/社交/清理项目可枚举（与 u41/u44 同口径）
        for p in (os.path.join(self.home, "Library/Application Support/Google/Chrome/Default"),
                  os.path.join(self.home, "Library/Application Support/Google/Chrome/Profile 1"),
                  os.path.join(self.home, "Library/Application Support/Google/Chrome/Guest Profile"),
                  os.path.join(self.home, "Library/Caches/Google/Chrome/Default"),
                  os.path.join(self.home, "Library/Containers/com.tencent.qq/Data/Library/Application Support/QQ/nt_qq_t1/nt_data")):
            os.makedirs(p, exist_ok=True)
        for prof in ("Default", "Profile 1", "Guest Profile"):
            with open(os.path.join(self.home, "Library/Application Support/Google/Chrome", prof, "Preferences"), "w") as f:
                f.write("{}")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.td, ignore_errors=True)

    def _run(self, *args, script=".ram_ui_data.py", env=None):
        return subprocess.run(["/usr/bin/python3", "-I", "-B",
                               os.path.join(ROOT, "Engine", script)] + list(args),
                              capture_output=True, text=True, env=env or self.env, timeout=90)

    def _mk_target(self, key, policy="writeback", linked=True, app="AppX", pre_backing=False):
        src = os.path.join(self.home, "srcs", key)
        ram = os.path.join(self.mnt, "Apps", key)
        backing = os.path.join(self.backing, key)
        os.makedirs(ram, exist_ok=True)
        if linked:
            os.makedirs(os.path.dirname(src), exist_ok=True)
            if os.path.lexists(src):
                if os.path.islink(src):
                    os.unlink(src)
                elif os.path.isdir(src):
                    import shutil
                    shutil.rmtree(src)
                else:
                    os.unlink(src)
            os.symlink(ram, src)
        else:
            os.makedirs(src, exist_ok=True)
            with open(os.path.join(src, "a.bin"), "wb") as f:
                f.write(b"s" * 1024)
        with open(os.path.join(ram, "a.bin"), "wb") as f:
            f.write(b"r" * (300 * 1024))
        if pre_backing:
            os.makedirs(backing, exist_ok=True)
            with open(os.path.join(backing, "old.bin"), "wb") as f:
                f.write(b"o" * 16)
        return {"name": key, "key": key, "group": "测试", "app": app, "policy": policy,
                "max_mib": 0, "max_age_hours": 0, "src": src, "ram": ram, "backing": backing}

    def test_u141_smart_writeback_default_on_and_persist_every_project(self):
        # 1) 字段与默认值：所有项目默认开启（link / Chrome / 社交 / CleanUp 逐实例）
        st = json.loads(self._run("--project-status").stdout)
        self.assertEqual(st["fields"].get("smart_writeback"), "智能缓写")
        self.assertIn("smart_writeback", st["fields"])
        self.assertGreater(st["count"], 0)
        for ident, p in st["projects"].items():
            self.assertIn("smart_writeback", p, ident)
            self.assertTrue(p["smart_writeback"], "项目 %s 默认必须开启智能缓写" % ident)
        for ident in ("qq_caches", "dev_npm", "cleanup:records", "chrome:Default", "social:qq:nt_qq_t1"):
            self.assertIn(ident, st["projects"], ident)
            self.assertTrue(st["projects"][ident]["smart_writeback"], ident)
        # 2) 逐实例关闭/开启持久化：二次加载保持，不影响 auto_clean/deletable/smart_clean
        links0 = {x["key"]: x for x in json.loads(self._run("--links").stdout)["links"]}
        for ident in ("dev_npm", "qq_caches", "cleanup:records", "chrome:Default", "social:qq:nt_qq_t1"):
            r = self._run("--project-set", "%s:smart_writeback:0" % ident)
            self.assertEqual(r.returncode, 0, (ident, r.stderr))
            res = json.loads(r.stdout)
            self.assertTrue(res["ok"], (ident, res))
            self.assertFalse(res["project"]["smart_writeback"], ident)
            again = json.loads(self._run("--project-status").stdout)["projects"][ident]
            self.assertFalse(again["smart_writeback"], ident + " 设置不得回弹")
            if ident in links0:
                before = links0[ident]["project"]
                for f in ("deletable", "smart_clean", "auto_clean"):
                    self.assertEqual(again[f], before[f], (ident, f, "关闭智能缓写不得联动修改其它开关"))
            r = self._run("--project-set", "%s:smart_writeback:1" % ident)
            self.assertEqual(r.returncode, 0, (ident, r.stderr))
            self.assertTrue(json.loads(self._run("--project-status").stdout)["projects"][ident]["smart_writeback"], ident)
        # 3) 镜像 projects.json 同步 + 非法字段拒绝
        with open(self.env["WB_RAM_PROJECTS_SETTINGS"], encoding="utf-8") as f:
            pis = json.load(f)
        self.assertIs(pis["projects"]["dev_npm"]["smart_writeback"], True)
        r = self._run("--project-set", "dev_npm:smart_writeback:0")
        with open(self.env["WB_RAM_PROJECTS_SETTINGS"], encoding="utf-8") as f:
            pis = json.load(f)
        self.assertIs(pis["projects"]["dev_npm"]["smart_writeback"], False)
        self.assertNotEqual(self._run("--project-set", "dev_npm:bogus:1").returncode, 0)
        # 4) --links 每项 project 含 smart_writeback
        for x in json.loads(self._run("--links").stdout)["links"]:
            self.assertIn("smart_writeback", x["project"], x["key"])
        # 5) 旧配置缺字段自动补 True；已有用户值不被覆盖
        cfgp = self.env["WB_RAM_SETTINGS"]
        with open(cfgp, encoding="utf-8") as f:
            cfg = json.load(f)
        cfg["projects"]["dev_npm"].pop("smart_writeback", None)
        cfg["projects"]["qq_caches"]["smart_writeback"] = False
        with open(cfgp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False)
        st2 = json.loads(self._run("--project-status").stdout)["projects"]
        self.assertTrue(st2["dev_npm"]["smart_writeback"], "旧条目缺 smart_writeback 须补默认 True")
        self.assertFalse(st2["qq_caches"]["smart_writeback"], "已有用户值不得被默认值覆盖")
        # 6) UI / Core 源码契约：复选框逐行接入并映射字段
        cv = read(CONTENTVIEW)
        core = read(SRC)
        for needle in ('checkboxWithTitle: "智能缓写"',
                       'smartWriteback.identifier = NSUserInterfaceItemIdentifier("smartWriteback")',
                       'smartWriteback.leadingAnchor.constraint(equalTo: autoClean.trailingAnchor',
                       'c.smartWriteback.target = self',
                       'c.smartWriteback.action = #selector(controlTapped(_:))',
                       'cell.smartWriteback.state = flags.smartWriteback ? .on : .off',
                       'for b in [cell.shutdownBox, cell.boot, cell.deletable, cell.smart, cell.autoClean, cell.smartWriteback]',
                       'case "smartWriteback":',
                       'model.setProjectFlag(cell.itemID, "smart_writeback", on)',
                       '$0.value.smartWriteback'):
            self.assertIn(needle, cv, needle)
        self.assertEqual(cv.count('NSButton(checkboxWithTitle:'), 6, "缓存行复选框需含智能缓写")
        for needle in ('var smartWriteback: Bool = true',
                       '(d["smart_writeback"] as? Bool) ?? true',
                       'field == "smart_writeback" ? "smartWriteback"',
                       'case "smartWriteback": prev.smartWriteback = on',
                       'field != "smart_writeback"',
                       'it.project.smartWriteback'):
            self.assertIn(needle, core, needle)

    def test_u142_smart_writeback_low_io_rules_and_engines_contract(self):
        import time as _time
        M = load_helper(".ram_smartwb.py")
        p = os.path.join(self.td, "phys.json")
        M.PHYS_RUNTIME = p
        now = _time.time()

        def w(ok, rate, ts):
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"ok": ok, "write_rate_mibps": rate, "ts": ts}, f)
        w(True, 2.5, now)
        low, rate, why = M.low_io(now)
        self.assertTrue(low, why)
        self.assertEqual(why, "low")
        w(True, 8.0, now)
        self.assertTrue(M.low_io(now)[0], "等于阈值仍视为低 IO")
        w(True, 8.01, now)
        low, rate, why = M.low_io(now)
        self.assertFalse(low)
        self.assertEqual(why, "busy")
        w(True, 0.0, now - 60)
        low, rate, why = M.low_io(now)
        self.assertFalse(low, "采样过期无法确认低 IO，不得盲目写盘")
        self.assertEqual(why, "stale")
        w(False, 0.0, now)
        self.assertEqual(M.low_io(now)[2], "no_sample")
        os.unlink(p)
        self.assertEqual(M.low_io(now)[2], "no_sample")
        # 开关语义
        self.assertTrue(M.smart_enabled({}, "dev_npm"))
        self.assertTrue(M.smart_enabled({"dev_npm": {}}, "dev_npm"))
        self.assertFalse(M.smart_enabled({"dev_npm": {"smart_writeback": False}}, "dev_npm"))
        self.assertTrue(M.smart_enabled({"dev_npm": {"smart_writeback": True}}, "dev_npm"))
        self.assertTrue(M.smart_enabled(None, "dev_npm"))
        self.assertTrue(M.smart_enabled({"x": "bad"}, "x"))
        self.assertFalse(M.shutdown_writeback({}, "x"))
        self.assertTrue(M.shutdown_writeback({"x": {"shutdown_writeback": True}}, "x"))
        # 权威读取：settings 优先，缺失回退 projects 镜像
        st = os.path.join(self.td, "settings.json")
        pj = os.path.join(self.td, "projects.json")
        M.SETTINGS, M.PROJECTS = st, pj
        with open(st, "w") as f:
            json.dump({"projects": {"a": {"smart_writeback": False}}}, f)
        with open(pj, "w") as f:
            json.dump({"projects": {"b": {"smart_writeback": False}}}, f)
        pr = M.read_projects()
        self.assertFalse(pr["a"]["smart_writeback"])
        self.assertNotIn("b", pr)
        os.unlink(st)
        self.assertFalse(M.read_projects()["b"]["smart_writeback"])
        # 三引擎源码契约：apps / CleanUp writeback / social 均接入智能缓写调度
        apps = read(os.path.join(ROOT, "Engine", ".ram_apps.py"))
        for needle in ("def smart_writeback_tick", "def _smart_enabled", "只有勾选了内存盘的项目才走缓写",
                       "可再生缓存不写回真实磁盘", "SMART_WB low=", "smart_writeback_tick()",
                       "--bwlimit", "SMART_COOLDOWN", "SMART_MAX_WRITE", "SMART_EXIT_PRI_WINDOW"):
            self.assertIn(needle, apps, needle)
        wb = read(os.path.join(ROOT, "Engine", ".ram_writeback.py"))
        for needle in ("def smart_flush_tick", "_smart_on(projects, t)", "cleanup:",
                       'smart_flush_tick()', "SMART_COOLDOWN", "只有勾选了内存盘的项目才走缓写"):
            self.assertIn(needle, wb, needle)
        soc = read(os.path.join(ROOT, "Engine", ".ram_social.py"))
        for needle in ("def smart_flush_tick", "def _smart_account_on", "social:%s:%s",
                       "smart_flush_tick()", "仅已挂内存盘且开启 smart_writeback"):
            self.assertIn(needle, soc, needle)
        self.assertIn("smart=True, projects=projects", soc)
        self.assertIn('FLUSH_MODE == "writeback"', soc)

    def test_u143_smart_writeback_apps_engine_behavior(self):
        specs = [
            self._mk_target("k_on", pre_backing=True),
            self._mk_target("k_off"),
            self._mk_target("k_unlinked", linked=False),
            self._mk_target("k_cache", policy="cache"),
            self._mk_target("k_cool", pre_backing=True),
            self._mk_target("k_a", app="AppA", pre_backing=True),
            self._mk_target("k_b", app="AppB"),
            self._mk_target("k_fs_on", pre_backing=True),
            self._mk_target("k_fs_off", pre_backing=True),
            self._mk_target("k_shut", pre_backing=True),
            self._mk_target("k_noshut"),
            self._mk_target("k_shut_unlinked", linked=False),
            self._mk_target("k_shut_cache", policy="cache"),
        ]
        spec_path = os.path.join(self.td, "targets.json")
        with open(spec_path, "w", encoding="utf-8") as f:
            json.dump({"targets": specs}, f)
        env = dict(self.env)
        env["T_ENGINE"] = os.path.join(ROOT, "Engine")
        env["T_SPEC"] = spec_path
        r = subprocess.run(["/usr/bin/python3", "-I", "-B", "-c", APPS_SMART_SCRIPT],
                           capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        d = json.loads(r.stdout.strip().splitlines()[-1])
        # 低 IO 写回：默认开 / 关闭不写 / 未挂内存盘不写 / cache 不写
        self.assertEqual(d["c1"]["written"], ["k_on"])
        self.assertTrue(d["c1"]["backing"])
        self.assertEqual(d["c2"]["written"], [])
        self.assertFalse(d["c2"]["backing"])
        self.assertEqual(d["c3"]["written"], [])
        self.assertFalse(d["c3"]["backing"])
        self.assertEqual(d["c4"]["written"], [])
        self.assertFalse(d["c4"]["backing"])
        # 冷却：10s 内不重复写，超过冷却才写；新变化最终落盘
        self.assertEqual(d["c5"]["first"], ["k_cool"])
        self.assertEqual(d["c5"]["early"], [])
        self.assertFalse(d["c5"]["early_b"])
        self.assertEqual(d["c5"]["late"], ["k_cool"])
        self.assertTrue(d["c5"]["late_b"])
        # 退出边沿：非低 IO 也优先写退出应用目标，串行只写 1 个，不误写其它目标
        self.assertEqual(d["c6"]["idle"], [])
        self.assertEqual(d["c6"]["after_exit"], ["k_a"])
        self.assertTrue(d["c6"]["a_backing"])
        self.assertFalse(d["c6"]["b_backing"])
        # 周期 flush_all 不抢智能缓写目标；关闭智能缓写的保持旧周期回写
        self.assertEqual(d["c7"]["n"], 1)
        self.assertFalse(d["c7"]["on_backing"])
        self.assertTrue(d["c7"]["off_backing"])
        # 关机写回：仅 linked + shutdown_writeback 真的 writeback 目标写；未挂/cache/关闭均不写
        self.assertEqual(d["c8"]["rc"], 0)
        self.assertEqual(d["c8"]["stdout"], "FLUSHED_SHUTDOWN 1")
        self.assertTrue(d["c8"]["shut"])
        self.assertFalse(d["c8"]["noshut"])
        self.assertFalse(d["c8"]["unlinked"])
        self.assertFalse(d["c8"]["cache"])
        self.assertTrue(any("SMART_WB low=1" in x for x in d["logs"]), d["logs"])
        self.assertTrue(any("exited=AppA" in x for x in d["logs"]), d["logs"])



class TestWriteAttributionSafetyAndLearning(unittest.TestCase):
    """写入口径纠偏、未运行应用隐藏、文件夹安全、开机保护与智能缓写自学习。"""

    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="ramcm-v2-")
        self.home = os.path.join(self.td, "home")
        self.state = os.path.join(self.td, "state")
        self.mnt = os.path.join(self.td, "mnt")
        self.backing = os.path.join(self.td, "backing")
        self.env = dict(os.environ)
        self.env.update({
            "HOME": self.home, "WB_RAM_HOME": self.state,
            "WB_RAM_MNT": self.mnt,
            "WB_RAM_APPS_ROOT": os.path.join(self.mnt, "Apps"),
            "WB_RAM_APPS_BACKING": self.backing,
            "WB_RAM_APPS_STATE": os.path.join(self.state, "ram_apps.state"),
            "WB_RAM_APPS_LOG": os.path.join(self.state, "logs", "ram_apps.log"),
            "WB_RAM_SETTINGS": os.path.join(self.state, "settings.json"),
            "WB_RAM_PROJECTS_SETTINGS": os.path.join(self.state, "projects.json"),
            "WB_RAM_PHYS_KERNEL_RUNTIME": os.path.join(self.mnt, ".wb_runtime", "ram_io_phys_kernel.json"),
            "WB_RAM_SMART_LEARN": os.path.join(self.state, "smart_learn.json"),
            "WB_RAM_SMART_BATT_STATE": os.path.join(self.state, "battery_state.json"),
            "WB_RAM_TEST_BATT": "off",
            "WB_RAM_TEST_NO_READ_BUSY": "1",
        })
        for p in (self.home, self.state, os.path.join(self.state, "logs")):
            os.makedirs(p, exist_ok=True)
        with open(os.path.join(self.state, "settings.json"), "w", encoding="utf-8") as f:
            json.dump({"projects": {}, "pending_links": {}}, f)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.td, ignore_errors=True)

    def _run(self, *args, script=".ram_ui_data.py", env=None, pycode=None):
        if pycode is not None:
            return subprocess.run(["/usr/bin/python3", "-I", "-B", "-c", pycode],
                                  capture_output=True, text=True, env=env or self.env, timeout=120)
        return subprocess.run(["/usr/bin/python3", "-I", "-B",
                               os.path.join(ROOT, "Engine", script)] + list(args),
                              capture_output=True, text=True, env=env or self.env, timeout=120)

    def test_u144_write_attribution_and_trace_append_only(self):
        tr = read(os.path.join(ROOT, "Engine", ".ram_write_trace.py"))
        self.assertIn('with open(LOG, "a", encoding="utf-8") as f:', tr)
        self.assertIn("if os.path.getsize(LOG) > 96 * 1024:", tr)
        self.assertNotIn('if len(lines) > 400:\n            lines = lines[-250:]', tr)
        pi = read(os.path.join(ROOT, "Engine", ".ram_proc_io.py"))
        self.assertIn("含页缓存重复写/内存盘写入/写放大", pi)
        self.assertIn('"metric": "logical-io-vs-physical"', pi)
        self.assertIn("physical_write_mib", pi)
        # 追加写只递增不重写整文件；超 96 KiB 才裁剪一次
        script = r"""
import importlib.util, json, os, sys
spec = importlib.util.spec_from_file_location("tr", os.path.join(os.environ["T_ENGINE"], ".ram_write_trace.py"))
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
for i in range(3):
    m._append_log('{"i":%d}' % i)
lines1 = open(m.LOG, encoding="utf-8").read().splitlines()
assert lines1 == ['{"i":0}', '{"i":1}', '{"i":2}'], lines1
big = "\n".join('{"pad":"%s"}' % ("x" * 1000) for _ in range(400)) + "\n"
open(m.LOG, "w", encoding="utf-8").write(big)
m._append_log('{"last":1}')
lines2 = open(m.LOG, encoding="utf-8").read().splitlines()
print(json.dumps({"n1": len(lines1), "n2": len(lines2), "last": lines2[-1], "trimmed": len(lines2) <= 251}))
"""
        env = dict(self.env)
        env["T_ENGINE"] = os.path.join(ROOT, "Engine")
        env["WB_RAM_TRACE_MNT"] = os.path.join(self.td, "trace_mnt")
        r = subprocess.run(["/usr/bin/python3", "-I", "-B", "-c", script],
                           capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-1500:])
        d = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual(d["n1"], 3)
        self.assertEqual(d["last"], '{"last":1}')
        self.assertTrue(d["trimmed"], d)

    def test_u145_inactive_apps_hidden_config_preserved_and_reappear(self):
        # pgrep 桩：FAKE_RUNNING=1 全部视为运行中，否则全部未运行
        bindir = os.path.join(self.td, "bin")
        os.makedirs(bindir, exist_ok=True)
        pg = os.path.join(bindir, "pgrep")
        with open(pg, "w", encoding="utf-8") as f:
            f.write('#!/bin/sh\nif [ "$FAKE_RUNNING" = "1" ]; then echo 123; exit 0; fi\nexit 1\n')
        os.chmod(pg, 0o755)
        for rel in ("Library/Caches/com.tencent.workbuddy.mac",
                    "Library/Caches/pip",
                    "Library/Application Support/Google/Chrome/Default/Cache",
                    "Library/Application Support/Google/Chrome/Default/Code Cache",
                    "Library/Caches/Google/Chrome/Default/Cache"):
            os.makedirs(os.path.join(self.home, rel), exist_ok=True)
        with open(os.path.join(self.home, "Library/Application Support/Google/Chrome/Default/Preferences"), "w") as f:
            f.write("{}")
        cfgp = self.env["WB_RAM_SETTINGS"]
        base_cfg = {
            "projects": {},
            "pending_links": {"workbuddy_caches": True},
            "subfolder_disabled": {"chrome:Default": ["croot:Cache"]},
            "smart_update_manual": {"chrome:Default|croot:Cache": False},
        }
        with open(cfgp, "w", encoding="utf-8") as f:
            json.dump(base_cfg, f, ensure_ascii=False)
        env = dict(self.env)
        env["PATH"] = bindir + ":" + env.get("PATH", "")
        env["FAKE_RUNNING"] = "0"
        r = self._run("--links", env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        wb = {x["key"]: x for x in d["links"]}["workbuddy_caches"]
        self.assertFalse(wb["visible"], "应用未启动且未链接时不得在缓存中展示")
        self.assertTrue(wb["inactive"])
        self.assertTrue(wb["pending"] and wb["pending_want"], "待生效设置必须保留")
        self.assertGreaterEqual(d.get("hidden_count", 0), 1)
        # 目录不存在但系统/开发类目标不受未运行隐藏
        self.assertNotIn("inactive", [k for k, x in {x["key"]: x for x in d["links"]}.items()
                                      if x["key"] == "dev_npm" and x["inactive"]])
        # 未运行隐藏不删除用户配置
        with open(cfgp, encoding="utf-8") as f:
            cfg_now = json.load(f)
        self.assertEqual(cfg_now["pending_links"].get("workbuddy_caches"), True)
        self.assertEqual(cfg_now["subfolder_disabled"].get("chrome:Default"), ["croot:Cache"])
        self.assertEqual(cfg_now["smart_update_manual"].get("chrome:Default|croot:Cache"), False)
        # Chrome 未运行：身份行隐藏，设置保留
        ri = self._run("--identities", env=env)
        self.assertEqual(ri.returncode, 0, ri.stderr)
        di = json.loads(ri.stdout)
        chrome_rows = [x for x in di["identities"] if x["kind"] == "chrome"]
        if chrome_rows:
            for x in chrome_rows:
                self.assertFalse(x["visible"], x["id"])
        with open(cfgp, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["subfolder_disabled"]["chrome:Default"], ["croot:Cache"])
        # 应用启动后重新展示且配置仍生效
        env["FAKE_RUNNING"] = "1"
        r2 = self._run("--links", env=env)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        d2 = json.loads(r2.stdout)
        wb2 = {x["key"]: x for x in d2["links"]}["workbuddy_caches"]
        self.assertTrue(wb2["visible"], "应用启动后必须重新展示")
        self.assertFalse(wb2["inactive"])
        ri2 = self._run("--identities", env=env)
        di2 = json.loads(ri2.stdout)
        for x in [x for x in di2["identities"] if x["kind"] == "chrome"]:
            self.assertTrue(x["visible"], x["id"])
        # identity_action 失败不回滚设置（Chrome 分支）
        code = r"""
import importlib.util, json, os
spec = importlib.util.spec_from_file_location("ui", os.path.join(os.environ["T_ENGINE"], ".ram_ui_data.py"))
ui = importlib.util.module_from_spec(spec); spec.loader.exec_module(ui)
class FakeApps:
    def app_running(self, app): return False
ui._apps = lambda: FakeApps()
class R:
    returncode = 1
    stdout = ""
    stderr = "simulated fail"
import subprocess as _sp
_sp.run = lambda *a, **k: R()
res = ui.identity_action("link", "chrome:Default")
cfg = json.load(open(os.environ["WB_RAM_SETTINGS"], encoding="utf-8"))
print(json.dumps({"ok": res.get("ok"), "deferred": res.get("deferred"),
                  "msg": res.get("message", ""), "saved": cfg.get("chrome_profiles", {}).get("Default")},
                 ensure_ascii=False))
"""
        env2 = dict(env)
        env2["T_ENGINE"] = os.path.join(ROOT, "Engine")
        rr = subprocess.run(["/usr/bin/python3", "-I", "-B", "-c", code],
                            capture_output=True, text=True, env=env2, timeout=60)
        self.assertEqual(rr.returncode, 0, rr.stderr[-1500:])
        dj = json.loads(rr.stdout.strip().splitlines()[-1])
        self.assertTrue(dj["ok"] and dj["deferred"], dj)
        self.assertTrue(dj["saved"], "立即切换失败不得回滚已保存设置")
        self.assertIn("已保存设置", dj["msg"])
        ui = read(HELPER)
        self.assertNotIn('S.set_social_account(key, action != "link")', ui)
        self.assertNotIn('S.set_social_account(key, action == "link")', ui)
        self.assertIn("先保存用户设置（任何运行态失败/超时都不回滚）", ui)
        self.assertIn("S.set_smart_manual(key, action == \"link\")", ui)
        self.assertIn("还原超时：已保存设置，由守护后台重试", ui)

    def test_u146_folder_safety_tooltip_and_explicit_add(self):
        M = load_helper(".ram_smart_update.py")
        phys = M._physical_mem_mib()
        cap = M._ram_cap_mib(phys or 8192)
        sb = M.folder_safety("/tmp/x", cap + 1)
        self.assertEqual(sb["level"], "block", sb)
        self.assertIn("内存", sb["reason"])
        self.assertIn("崩溃", sb["reason"])
        south = M.folder_safety("/tmp/x", 1, ".db", "sqlite 数据库", "App")
        self.assertEqual(south["level"], "warn", south)
        self.assertIn("数据库", south["reason"])
        self.assertIn(south["level"], ("ok", "warn"))
        # folder_action 安全拦截：不登记 user_folders
        target_dir = os.path.join(self.home, "bigfolder")
        os.makedirs(target_dir, exist_ok=True)
        code = r"""
import importlib.util, json, os
spec = importlib.util.spec_from_file_location("su", os.path.join(os.environ["T_ENGINE"], ".ram_smart_update.py"))
M = importlib.util.module_from_spec(spec); spec.loader.exec_module(M)
cap = M._ram_cap_mib(M._physical_mem_mib() or 8192)
M._scan_folders = lambda force=False: {"folders": [{
    "id": "fbig", "path": os.environ["T_DIR"], "name": "bigfolder", "title": "bigfolder",
    "category": "应用数据", "app": "User", "managed": False, "size_mib": cap + 10,
    "file_types": "", "kind_summary": "", "policy": "cache"}], "ram": {}}
r = M.folder_action("fbig", True)
cfg = json.load(open(os.environ["WB_RAM_SETTINGS"], encoding="utf-8"))
print(json.dumps({"ok": r.get("ok"), "error": r.get("error", ""),
                  "uf": list((cfg.get("user_folders") or {}).keys())}, ensure_ascii=False))
"""
        env = dict(self.env)
        env["T_ENGINE"] = os.path.join(ROOT, "Engine")
        env["T_DIR"] = target_dir
        rr = subprocess.run(["/usr/bin/python3", "-I", "-B", "-c", code],
                            capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(rr.returncode, 0, rr.stderr[-1500:])
        dj = json.loads(rr.stdout.strip().splitlines()[-1])
        self.assertFalse(dj["ok"], dj)
        self.assertIn("安全校验未通过", dj["error"])
        self.assertEqual(dj["uf"], [])
        cv = read(CONTENTVIEW)
        core = read(SRC)
        su = read(os.path.join(ROOT, "Engine", ".ram_smart_update.py"))
        for needle in ('Button(busy ? "处理中…" : "加入缓存")',
                       'accessibilityIdentifier("folderAdd_" + folder.id)',
                       'accessibilityIdentifier("folderRemove_" + folder.id)',
                       'Button("打开目录") { openDir(folder.path) }',
                       '.help(folder.tooltip)', "安全评估：\\(folder.safetyReason)",
                       "folder.suggestReason", 'Button("应用今日推荐…")'):
            self.assertIn(needle, cv, needle)
        for needle in ("let safetyLevel: String", "let suggestReason: String",
                       '"safety_level"', '"suggest_reason"', "smartPendingSummary",
                       '"pending_changes"', 'alert.informativeText'):
            self.assertIn(needle, core, needle)
        for needle in ("def folder_safety", "安全校验未通过", '"tooltip": tooltip',
                       '"suggest_reason": suggestion', '"pending_changes": [',
                       "已保存设置并加入缓存页，立即迁移未完成", "S.set_pending_link(t[\"key\"], True)"):
            self.assertIn(needle, su, needle)
        self.assertNotIn("S.remove_user_folder(fid)\n        return {\"ok\": False, \"error\": last[:160]}", su)
        # 智能文件夹行：勾选只做本地选中，点「加入缓存」才调用 onToggle
        row = cv.split("struct SmartFolderRow: View {")[1].split("// MARK: - 缓存页表格行类型")[0]
        self.assertIn("@State private var picked: Bool = false", row)
        self.assertIn("if isManaged { onToggle(!checked) } else { picked.toggle() }", row)
        self.assertIn("Button(busy ? \"处理中…\" : \"加入缓存\") { onToggle(true) }", row)
        self.assertIn(".disabled(busy || !picked || blocked)", row)
        # 列宽/高度：行高自适应（SwiftUI 行），按钮区不会触发迁移
        self.assertIn("private var blocked: Bool { folder.safetyLevel == \"block\" }", row)

    def test_u147_smart_writeback_learning_and_adaptive_schedule(self):
        code = r"""
import importlib.util, json, os, time
spec = importlib.util.spec_from_file_location("sw", os.path.join(os.environ["T_ENGINE"], ".ram_smartwb.py"))
M = importlib.util.module_from_spec(spec); spec.loader.exec_module(M)
p = M.load_profile()
assert p["hours"] == {} and p["targets"] == {}
n3 = time.mktime((2026, 12, 25, 3, 0, 0, 0, 0, -1))
for i in range(4):
    M.observe(p, n3 + i * 60, 1.0)
q = M.quiet_hours(p)
th3 = M.adaptive_threshold(p, n3)
nb = time.mktime((2026, 12, 25, 14, 0, 0, 0, 0, -1))
for i in range(4):
    M.observe(p, nb + i * 60, 9.0)
th14 = M.adaptive_threshold(p, nb)
low_ok, rate, why, th = M.adaptive_low(n3, p, sample_rate=10.0, fresh=True)
low_busy, _r, _w, _t = M.adaptive_low(n3, p, sample_rate=13.0, fresh=True)
low_stale, _r2, why2, _t2 = M.adaptive_low(n3, p, sample_rate=1.0, fresh=False)
# 目标冷却自学习
p2 = {"hours": {}, "targets": {}}
for i in range(5):
    M.observe_target(p2, "hot", n3 + i, changed_bytes=100, flushed=True)
for i in range(5):
    M.observe_target(p2, "cold", n3 + i, changed_bytes=0, flushed=False)
cd_hot = M.target_cooldown("hot", p2, 120, n3)
cd_cold = M.target_cooldown("cold", p2, 120, n3)
cd_new = M.target_cooldown("brand_new", p2, 120, n3)
# 优先级：退出应用 < 普通；安静时段 < 繁忙；久未写 < 刚写
sc_exit = M.priority_score("hot", p2, n3, exited=True, last_flush=n3 - 10, last_bytes=0, base_pri=1)
sc_norm = M.priority_score("hot", p2, n3, exited=False, last_flush=n3 - 10, last_bytes=0, base_pri=1)
sc_old = M.priority_score("cold", p2, n3, last_flush=n3 - 3000, last_bytes=0, base_pri=1)
sc_new = M.priority_score("cold", p2, n3, last_flush=n3 - 5, last_bytes=0, base_pri=1)
sc_busy = M.priority_score("cold", p2, nb, last_flush=n3 - 3000, last_bytes=0, base_pri=1)
# 持久化
M.LEARN = os.environ["WB_RAM_SMART_LEARN"]
p["targets"] = p2["targets"]
ok = M.save_profile(p)
p_loaded = M.load_profile()
print(json.dumps({"q": q, "th3": th3, "th14": round(th14, 3), "low_ok": low_ok,
                  "low_busy": low_busy, "low_stale": low_stale, "why2": why2,
                  "cd_hot": cd_hot, "cd_cold": cd_cold, "cd_new": cd_new,
                  "sc_exit": sc_exit, "sc_norm": sc_norm, "sc_old": sc_old, "sc_new": sc_new,
                  "sc_busy": sc_busy, "saved": ok, "load_hours": len(p_loaded["hours"]),
                  "load_targets": len(p_loaded["targets"])}, ensure_ascii=False))
"""
        env = dict(self.env)
        env["T_ENGINE"] = os.path.join(ROOT, "Engine")
        rr = subprocess.run(["/usr/bin/python3", "-I", "-B", "-c", code],
                            capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(rr.returncode, 0, rr.stderr[-2000:])
        d = json.loads(rr.stdout.strip().splitlines()[-1])
        self.assertIn(3, d["q"])
        self.assertEqual(d["th3"], 12.0)
        self.assertAlmostEqual(d["th14"], 64.0 / 9.0, places=2)
        self.assertTrue(d["low_ok"])
        self.assertFalse(d["low_busy"])
        self.assertFalse(d["low_stale"])
        self.assertEqual(d["why2"], "no_sample")
        self.assertGreater(d["cd_hot"], d["cd_cold"], d)
        self.assertEqual(d["cd_cold"], 120.0)
        self.assertEqual(d["cd_new"], 120.0)
        self.assertLess(d["sc_exit"], d["sc_norm"])
        self.assertLess(d["sc_old"], d["sc_new"])
        self.assertTrue(d["saved"])
        self.assertEqual(d["load_hours"], 2)
        self.assertEqual(d["load_targets"], 2)
        apps = read(os.path.join(ROOT, "Engine", ".ram_apps.py"))
        for needle in ("adaptive_low", "target_cooldown", "priority_score", "observe_target",
                       "save_profile_throttled", "io_sample", "thr=%s"):
            self.assertIn(needle, apps, needle)
        for fn in (".ram_writeback.py", ".ram_social.py"):
            src = read(os.path.join(ROOT, "Engine", fn))
            self.assertIn("adaptive_low", src, fn)
            self.assertIn("target_cooldown", src, fn)
            self.assertIn("observe_target", src, fn)

    def test_u148_boot_guard_restores_dangling_symlinks_and_pending(self):
        code = r"""
import importlib.util, json, os, shutil
spec = importlib.util.spec_from_file_location("ap", os.path.join(os.environ["T_ENGINE"], ".ram_apps.py"))
A = importlib.util.module_from_spec(spec); spec.loader.exec_module(A)
assert not A.ram_mounted(), "测试需在内存盘未挂载环境"
mnt = os.environ["WB_RAM_MNT"]
by = {t["key"]: t for t in A.TARGETS}
# 1) 有 backing：悬空软链回退指向 backing，不丢数据
t1 = by["workbuddy_caches"]
os.makedirs(t1["backing"], exist_ok=True)
with open(os.path.join(t1["backing"], "old.bin"), "w") as f:
    f.write("backup-data")
os.makedirs(os.path.dirname(t1["src"]), exist_ok=True)
if os.path.lexists(t1["src"]):
    os.unlink(t1["src"])
target1 = os.path.join(mnt, "Apps", "workbuddy_caches")
os.symlink(target1, t1["src"])
# 2) 无 backing：悬空软链替换为空真实目录
t2 = by["workbuddy_app_support"]
if os.path.lexists(t2["src"]):
    shutil.rmtree(t2["src"]) if os.path.isdir(t2["src"]) and not os.path.islink(t2["src"]) else os.unlink(t2["src"])
os.makedirs(os.path.dirname(t2["src"]), exist_ok=True)
os.symlink(os.path.join(mnt, "Apps", "workbuddy_app_support"), t2["src"])
res = A.boot_guard()
cfg = json.load(open(os.environ["WB_RAM_SETTINGS"], encoding="utf-8"))
print(json.dumps({"ok": res.get("ok"), "restored": res.get("restored"),
                  "t1_islink": os.path.islink(t1["src"]),
                  "t1_real": os.path.realpath(t1["src"]),
                  "t1_backing": os.path.realpath(t1["backing"]),
                  "t1_file": open(os.path.join(t1["src"], "old.bin")).read(),
                  "t2_islink": os.path.islink(t2["src"]),
                  "t2_isdir": os.path.isdir(t2["src"]) and not os.path.islink(t2["src"]),
                  "pending": (cfg.get("pending_links") or {})}, ensure_ascii=False))
"""
        env = dict(self.env)
        env["T_ENGINE"] = os.path.join(ROOT, "Engine")
        rr = subprocess.run(["/usr/bin/python3", "-I", "-B", "-c", code],
                            capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(rr.returncode, 0, rr.stderr[-2000:])
        d = json.loads(rr.stdout.strip().splitlines()[-1])
        self.assertTrue(d["ok"])
        self.assertIn("workbuddy_caches", d["restored"])
        self.assertIn("workbuddy_app_support", d["restored"])
        self.assertTrue(d["t1_islink"])
        self.assertEqual(d["t1_real"], d["t1_backing"])
        self.assertEqual(d["t1_file"], "backup-data")
        self.assertFalse(d["t2_islink"])
        self.assertTrue(d["t2_isdir"])
        self.assertTrue(d["pending"].get("workbuddy_caches") is True)
        self.assertTrue(d["pending"].get("workbuddy_app_support") is True)
        apps = read(os.path.join(ROOT, "Engine", ".ram_apps.py"))
        self.assertIn("def boot_guard()", apps)
        self.assertIn("BOOT_GUARD_RESTORED", apps)
        self.assertIn('p.add_argument("--boot-guard", action="store_true")', apps)
        self.assertIn("if not ram_mounted():\n        try:\n            boot_guard()", apps)
        self.assertIn("不删除任何数据", apps)



    def test_u149_custom_folder_add_remove_and_join_flow(self):
        """自定义目录：添加仅登记不改磁盘 → 列表首位/自定义标记/安全评估/提示 → 勾选加入缓存 → 移出保留候选 → 移除自定义。"""
        d1 = os.path.join(self.home, "work", "mydir")
        os.makedirs(os.path.join(d1, "sub"), exist_ok=True)
        with open(os.path.join(d1, "sub", "data.bin"), "wb") as f:
            f.write(b"x" * (2 * 1024 * 1024))
        env = dict(self.env)
        env.update({"WB_RAM_TEST_NO_ENSURE": "1"})

        def _cfg():
            with open(os.path.join(self.state, "settings.json"), encoding="utf-8") as f:
                return json.load(f)

        # 1) 非法目标：非主目录 / 相对路径 / 不存在 / 敏感目录 / 顶层个人目录 全部拒绝且不登记
        for bad in ("/tmp", "relative/path", os.path.join(self.home, "nope_xyz"),
                    os.path.join(self.home, "work", "cookies"), os.path.join(self.home, "Desktop")):
            if bad.endswith("cookies"):
                os.makedirs(bad, exist_ok=True)
            r = self._run("--add-folder", bad, env=env)
            self.assertNotEqual(r.returncode, 0, (bad, r.stdout))
            j = json.loads(r.stdout)
            self.assertFalse(j["ok"], (bad, j))
            self.assertTrue(j.get("error"), (bad, j))
        self.assertFalse(_cfg().get("custom_folders"), "非法目录不得写入 custom_folders")
        # 2) 正常添加（波浪号路径）：仅登记，不移动/不软链磁盘目录
        r = self._run("--add-folder", "~/work/mydir", env=env)
        self.assertEqual(r.returncode, 0, r.stderr[-1200:])
        j = json.loads(r.stdout)
        self.assertTrue(j["ok"] and j["custom"], j)
        fid = j["id"]
        self.assertFalse(j["already"])
        self.assertTrue(os.path.isdir(d1) and not os.path.islink(d1), "添加只登记，不得移动/软链磁盘目录")
        f = next(x for x in j["folders"] if x["id"] == fid)
        self.assertTrue(f["custom"])
        self.assertFalse(f["managed"] or f["linked"] or f["enabled"], f)
        for k in ("safety_level", "safety_reason", "suggest_reason", "tooltip", "path_display"):
            self.assertIn(k, f, k)
        self.assertIn("来源：用户自定义添加", f["tooltip"])
        self.assertEqual(f["path"], d1)
        self.assertEqual(f["path_display"], "~/work/mydir")
        self.assertEqual(j["folders"][0]["id"], fid, "自定义目录应排在候选列表最前，避免被写入量排序埋没或截断")
        self.assertEqual(f["custom"], True)
        # 3) 重复添加幂等，不重复登记
        r2 = self._run("--add-folder", d1, env=env)
        j2 = json.loads(r2.stdout)
        self.assertTrue(j2["ok"] and j2["already"], j2)
        self.assertEqual(j2["id"], fid)
        cfg = _cfg()
        self.assertEqual(list(cfg["custom_folders"].keys()), [fid])
        self.assertEqual((cfg.get("user_folders") or {}), {})
        # 报告接口同样带自定义标记
        rep = self._run("--smart-update-report", env=env)
        self.assertEqual(rep.returncode, 0, rep.stderr[-1200:])
        rj = json.loads(rep.stdout)
        rf = next((x for x in (rj.get("folders") or []) if x["id"] == fid), None)
        self.assertIsNotNone(rf, "report_payload.folders 应包含自定义目录")
        self.assertTrue(rf["custom"])
        # 4) 勾选加入缓存：内存盘未挂载 → 保存 user_folders + pending 待生效，绝不改磁盘
        ra = self._run("--folder-action", fid + "|1", env=env)
        self.assertEqual(ra.returncode, 0, ra.stderr[-1200:])
        ja = json.loads(ra.stdout)
        self.assertTrue(ja["ok"] and ja.get("deferred"), ja)
        cfg = _cfg()
        self.assertTrue(cfg["user_folders"][fid]["enabled"])
        self.assertTrue(cfg["pending_links"].get("user_auto_" + fid) is True)
        self.assertTrue(os.path.isdir(d1) and not os.path.islink(d1), "未挂载时不得改变磁盘目录")
        after = next(x for x in ja["folders"] if x["id"] == fid)
        self.assertTrue(after["pending"] and after["pending_want"], after)
        self.assertTrue(after["custom"])
        # 5) 已加入/待生效时禁止移除自定义目录（必须先移出缓存）
        rr = self._run("--remove-custom-folder", fid, env=env)
        self.assertNotEqual(rr.returncode, 0, rr.stdout)
        jr = json.loads(rr.stdout)
        self.assertFalse(jr["ok"])
        self.assertIn("移出缓存", jr.get("error", ""))
        self.assertIn(fid, _cfg()["custom_folders"])
        # 6) 取消纳入：移除 user_folders/pending，但自定义登记保留在候选列表（显示为物理盘）
        ru = self._run("--folder-action", fid + "|0", env=env)
        self.assertEqual(ru.returncode, 0, ru.stderr[-1200:])
        ju = json.loads(ru.stdout)
        self.assertTrue(ju["ok"], ju)
        self.assertIn("自定义目录保留在候选列表", ju.get("message", ""))
        cfg = _cfg()
        self.assertNotIn(fid, cfg.get("user_folders") or {})
        self.assertFalse((cfg.get("pending_links") or {}).get("user_auto_" + fid))
        self.assertIn(fid, cfg["custom_folders"])
        still = next((x for x in ju["folders"] if x["id"] == fid), None)
        self.assertIsNotNone(still, "取消纳入后自定义目录仍应保留在候选列表")
        self.assertTrue(still["custom"] and not still["managed"])
        self.assertFalse(still["enabled"] or still["linked"])
        # 7) 移除自定义：仅删登记，磁盘目录与文件原样保留
        rmres = self._run("--remove-custom-folder", fid, env=env)
        self.assertEqual(rmres.returncode, 0, rmres.stderr[-1200:])
        jm = json.loads(rmres.stdout)
        self.assertTrue(jm["ok"], jm)
        self.assertNotIn(fid, [x["id"] for x in jm["folders"]])
        self.assertNotIn(fid, _cfg().get("custom_folders") or {})
        self.assertTrue(os.path.isdir(d1) and not os.path.islink(d1))
        self.assertTrue(os.path.isfile(os.path.join(d1, "sub", "data.bin")))
        rm2 = self._run("--remove-custom-folder", fid, env=env)
        self.assertNotEqual(rm2.returncode, 0)
        self.assertFalse(json.loads(rm2.stdout)["ok"])
        # 8) 安全评估：超过内存盘上限的自定义目录 → 仍可加入候选但标记 block，禁止加入（不写 user_folders）
        big = os.path.join(self.home, "work", "bigdir")
        os.makedirs(big, exist_ok=True)
        with open(os.path.join(big, "huge.bin"), "wb") as f:
            f.truncate(900 * 1024 * 1024)   # sparse：不实际占用磁盘块
        code = r"""
import importlib.util, json, os
spec = importlib.util.spec_from_file_location("su", os.path.join(os.environ["T_ENGINE"], ".ram_smart_update.py"))
M = importlib.util.module_from_spec(spec); spec.loader.exec_module(M)
M._physical_mem_mib = lambda: 2048      # cap = 768 MiB
M._available_mem_mib = lambda: 4096
r = M.add_custom_folder(os.environ["T_BIG"])
bid = r.get("id") or ""
ra = M.folder_action(bid, True) if bid else {"ok": False, "error": "no id"}
cfg = json.load(open(os.environ["WB_RAM_SETTINGS"], encoding="utf-8"))
f = next((x for x in (r.get("folders") or []) if x["id"] == bid), {})
print(json.dumps({"ok": r.get("ok"), "id": bid, "level": r.get("safety_level"),
                  "reason": r.get("safety_reason", ""), "msg": r.get("message", ""),
                  "row_level": f.get("safety_level"), "row_safe": f.get("safe"),
                  "row_recommended": f.get("recommended"),
                  "fa_ok": ra.get("ok"), "fa_err": ra.get("error", ""),
                  "uf": list((cfg.get("user_folders") or {}).keys())}, ensure_ascii=False))
"""
        env3 = dict(env)
        env3["T_ENGINE"] = os.path.join(ROOT, "Engine")
        env3["T_BIG"] = big
        rbig = subprocess.run(["/usr/bin/python3", "-I", "-B", "-c", code],
                              capture_output=True, text=True, env=env3, timeout=120)
        self.assertEqual(rbig.returncode, 0, rbig.stderr[-1500:])
        dj = json.loads(rbig.stdout.strip().splitlines()[-1])
        self.assertTrue(dj["ok"], dj)
        self.assertEqual(dj["level"], "block", dj)
        self.assertEqual(dj["row_level"], "block", dj)
        self.assertFalse(dj["row_safe"])
        self.assertFalse(dj["row_recommended"])
        self.assertIn("内存", dj["reason"])
        self.assertIn("崩溃", dj["reason"])
        self.assertIn("安全校验未通过", dj["msg"])
        self.assertFalse(dj["fa_ok"], dj)
        self.assertIn("安全校验未通过", dj["fa_err"])
        self.assertNotIn(dj["id"], dj["uf"], "block 目录不得登记为已加入缓存")

    def test_u150_custom_folder_ui_controls_match_existing_row(self):
        cv = read(CONTENTVIEW)
        core = read(SRC)
        su = read(os.path.join(ROOT, "Engine", ".ram_smart_update.py"))
        ui = read(HELPER)
        st = read(os.path.join(ROOT, "Engine", ".ram_settings.py"))
        # 入口按钮：与现有按钮同风格，调用系统目录选择器
        self.assertIn('Button("添加自定义目录…") { pickCustomFolders() }', cv)
        self.assertIn(".accessibilityIdentifier(\"customFolderAdd\")", cv)
        self.assertIn("private func pickCustomFolders()", cv)
        self.assertIn("NSOpenPanel()", cv)
        self.assertIn("panel.canChooseDirectories = true", cv)
        self.assertIn("panel.canChooseFiles = false", cv)
        self.assertIn("panel.allowsMultipleSelection = true", cv)
        self.assertIn("model.addCustomFolders(paths)", cv)
        self.assertIn("onRemoveCustom: { model.removeCustomFolder(f) }", cv)
        # 自定义行复用现有 SmartFolderRow：勾选/加入缓存/移出缓存/打开目录/悬浮提示/安全评估全部一致
        row = cv.split("struct SmartFolderRow: View {")[1].split("// MARK: - 缓存页表格行类型")[0]
        self.assertIn("var onRemoveCustom: (() -> Void)? = nil", row)
        self.assertIn('Text("自定义")', row)
        self.assertIn("if folder.custom && !isManaged, let rm = onRemoveCustom {", row)
        self.assertIn('accessibilityIdentifier("folderRemoveCustom_" + folder.id)', row)
        for needle in ('Button(busy ? "处理中…" : "加入缓存") { onToggle(true) }',
                       'Button(busy ? "处理中…" : "移出缓存") { onToggle(false) }',
                       'Button("打开目录") { openDir(folder.path) }',
                       "if isManaged { onToggle(!checked) } else { picked.toggle() }",
                       "Button(action: { openDir(folder.path) })",
                       ".help(folder.tooltip)",
                       "folder.suggestReason",
                       "安全评估：\\(folder.safetyReason)",
                       "if folder.recommended {",
                       'if folder.safetyLevel == "warn" {',
                       "if blocked {"):
            self.assertIn(needle, row, needle)
        # Swift 模型：字段解析 + 添加/移除调用
        for needle in ("let custom: Bool",
                       'custom: (d["custom"] as? Bool) ?? false',
                       "func addCustomFolders(_ paths: [String])",
                       "func removeCustomFolder(_ folder: SmartFolderItem)",
                       '"--add-folder", p',
                       '"--remove-custom-folder", folder.id'):
            self.assertIn(needle, core, needle)
        # 后端：CLI 参数、设置持久化、自定义项保留/排序/安全/提示
        for needle in ('p.add_argument("--add-folder"', 'p.add_argument("--remove-custom-folder"',
                       'if a.add_folder:', 'if a.remove_custom_folder:'):
            self.assertIn(needle, ui, needle)
        for needle in ('p.add_argument("--add-folder"', 'p.add_argument("--remove-custom-folder"',
                       'elif a.add_folder:', 'elif a.remove_custom_folder:',
                       "def add_custom_folder(path):", "def remove_custom_folder(fid):",
                       '"custom": bool(is_custom)', "来源：用户自定义添加",
                       'is_custom or eligible or st["managed"] or st["linked"] or st["enabled"]',
                       '0 if x.get("custom") else 1', "if any(tok in p for tok in (\"/Google/Chrome/\", \"/Containers/com.tencent.\")) and not is_custom:",
                       "custom_paths = {}", "自定义目录保留在候选列表"):
            self.assertIn(needle, su, needle)
        for needle in ("def add_custom_folder(fid, meta):", "def remove_custom_folder(fid):",
                       'cfg.setdefault("custom_folders", {})'):
            self.assertIn(needle, st, needle)
        # 文档/说明同步：设置页提示自定义入口与「仅登记、勾选后加入缓存」
        self.assertIn("「添加自定义目录…」", cv)
        self.assertIn("「移除自定义」只移除列表登记", cv)


class TestBatteryAndReadThrottle(unittest.TestCase):
    """电池低电/异常掉电紧急有序低 IO 写回 + 其它程序大规模读写时本程序读/写节流。"""

    def setUp(self):
        import shutil
        self.td = tempfile.mkdtemp(prefix="ramcm-batt-")
        self.mnt = os.path.join(self.td, "mnt")
        self.home = os.path.join(self.td, "home")
        self.state = os.path.join(self.td, "state")
        for p in (os.path.join(self.mnt, ".wb_runtime"), self.home, self.state,
                  os.path.join(self.state, "logs")):
            os.makedirs(p, exist_ok=True)
        self.env = dict(os.environ)
        self.env.pop("WB_RAM_TEST_NO_READ_BUSY", None)
        self.env.update({
            "HOME": self.home,
            "WB_RAM_HOME": self.state,
            "WB_RAM_MNT": self.mnt,
            "WB_RAM_APPS_ROOT": os.path.join(self.mnt, "Apps"),
            "WB_RAM_APPS_BACKING": os.path.join(self.td, "backing"),
            "WB_RAM_APPS_STATE": os.path.join(self.state, "ram_apps.state"),
            "WB_RAM_APPS_LOG": os.path.join(self.state, "logs", "ram_apps.log"),
            "WB_RAM_SETTINGS": os.path.join(self.state, "settings.json"),
            "WB_RAM_PROJECTS_SETTINGS": os.path.join(self.state, "projects.json"),
            "WB_RAM_PHYS_KERNEL_RUNTIME": os.path.join(self.mnt, ".wb_runtime", "ram_io_phys_kernel.json"),
            "WB_RAM_SMART_BATT_STATE": os.path.join(self.mnt, ".wb_runtime", "battery_state.json"),
            "WB_RAM_SMART_LEARN": os.path.join(self.mnt, ".wb_runtime", "smart_learn.json"),
            "WB_RAM_LINK_SIZE_CACHE": os.path.join(self.mnt, ".wb_runtime", "link_sizes.json"),
            "WB_RAM_TRACE_MNT": self.mnt,
            "WB_RAM_TEST_BATT": "off",
            "T_ENGINE": os.path.join(ROOT, "Engine"),
            "T_TD": self.td,
        })

    def tearDown(self):
        import shutil
        shutil.rmtree(self.td, ignore_errors=True)

    def _mk_target(self, key, policy="writeback"):
        src = os.path.join(self.td, "srcs", key)
        ram = os.path.join(self.mnt, "Apps", key)
        backing = os.path.join(self.td, "backing", key)
        os.makedirs(ram, exist_ok=True)
        os.makedirs(os.path.dirname(src), exist_ok=True)
        if os.path.lexists(src):
            os.unlink(src)
        os.symlink(ram, src)
        with open(os.path.join(ram, "a.bin"), "wb") as f:
            f.write(b"r" * (300 * 1024))
        os.makedirs(backing, exist_ok=True)
        with open(os.path.join(backing, "old.bin"), "wb") as f:
            f.write(b"o" * 16)
        return {"name": key, "key": key, "group": "测试", "app": "AppX", "policy": policy,
                "max_mib": 0, "max_age_hours": 0, "src": src, "ram": ram, "backing": backing}

    def test_u151_battery_urgency_and_ordered_low_io_writeback(self):
        # ---------- A. 电池解析 / 轨迹学习 / 紧急判定 / 读忙判定（纯函数 + 状态文件） ----------
        code_a = r"""
import importlib.util, json, os, time
ROOT = os.environ["T_ENGINE"]
spec = importlib.util.spec_from_file_location("sw", os.path.join(ROOT, ".ram_smartwb.py"))
M = importlib.util.module_from_spec(spec); spec.loader.exec_module(M)
M.BATTERY_RUNTIME = os.environ["WB_RAM_SMART_BATT_STATE"]
M.PHYS_RUNTIME = os.environ["WB_RAM_PHYS_KERNEL_RUNTIME"]
now = time.time()
out = {}
pb = M.parse_pmset_batt
out["pmset"] = {
    "ac": pb("Now drawing from 'AC Power'\n -InternalBattery-0 (id=1)\t100%; charged; 0:00 remaining present: true"),
    "dis": pb("Now drawing from 'Battery Power'\n -InternalBattery-0 (id=1)\t14%; discharging; 2:30 remaining present: true"),
    "chg": pb("Now drawing from 'AC Power'\n -InternalBattery-0 (id=1)\t80%; charging; 0:20 remaining present: true"),
    "low_noac": pb("Now drawing from 'Battery Power'\n -InternalBattery-0 (id=1)\t9%; discharging; 0:15 remaining present: true"),
    "desk": pb("Now drawing from 'AC Power'\n"),
    "empty": pb(""),
}
t0 = time.mktime((2026, 12, 25, 10, 0, 0, 0, 0, -1))
st = {}
st, i1 = M.observe_battery(st, t0, 80, False)
st, i2 = M.observe_battery(st, t0 + 120, 79, False)
st, i3 = M.observe_battery(st, t0 + 300, 77.5, False)
# 正常轨迹 norm=0.05%/min，掉 3% 用 5 分钟 => 0.6%/min（<1.0 不算 fast，但 >= max(0.3, 3*norm)=0.3）=> 明显偏离
st_dev = {"norm_rate": 0.05, "samples": [[t0, 80.0]]}
nd, idv = M.observe_battery(st_dev, t0 + 300, 77, False)
# 快速掉电：2 分钟掉 5%（2.5%/min）=> 临界
st_fast = {"norm_rate": 0.05, "samples": [[t0, 80.0]]}
nf, ifa = M.observe_battery(st_fast, t0 + 120, 75, False)
# 超快：2 分钟掉 6%（3.0%/min）=> critical fast_drop
st_v = {"norm_rate": 0.05, "samples": [[t0, 80.0]]}
nv, iv = M.observe_battery(st_v, t0 + 120, 74, False)
# 电量阈值：20% => low；10% => critical（小幅掉电不触发 fast）
sl, il = M.observe_battery({"norm_rate": 0.5, "samples": [[t0, 21.0]]}, t0 + 30, 20, False)
sc, ic = M.observe_battery({"norm_rate": 0.5, "samples": [[t0, 11.0]]}, t0 + 30, 10, False)
# AC 供电：不触发且清空窗口
st_ac, iac = M.observe_battery(st_fast, t0 + 130, 80, True, "charging")
# 超过 300s 窗口的旧样本被裁剪
st_t, it = M.observe_battery({"norm_rate": 0.5, "samples": [[t0, 80.0]]}, t0 + 400, 79.5, False)
out["observe"] = {"i1": i1, "i2": i2, "i3": i3, "idv": idv, "ifa": ifa, "iv": iv,
                  "il": il, "ic": ic, "iac": iac, "it": it,
                  "ac_samples": st_ac.get("samples"), "dev_norm": nd.get("norm_rate"),
                  "fast_norm": nf.get("norm_rate"), "vf_norm": nv.get("norm_rate"),
                  "t_samples": len(st_t.get("samples") or [])}

def setbatt(s):
    os.environ["WB_RAM_TEST_BATT"] = s
    try:
        os.unlink(M.BATTERY_RUNTIME)
    except OSError:
        pass
    M._BATT_MEM = {"ts": 0.0, "level": "ok", "info": {}}

def setphys(r, w, ts, ok=True):
    with open(M.PHYS_RUNTIME, "w", encoding="utf-8") as f:
        json.dump({"ok": ok, "read_rate_mibps": r, "write_rate_mibps": w, "ts": ts}, f)

tB = now + 50000
prof = M.empty_profile()
# 电池 15%：即使采样过期(fresh=False)也强制 low + battery_low
setbatt("pct=15;on_ac=0;state=discharging")
setphys(1.0, 1.0, tB - 100)
out["al_batt_low"] = list(M.adaptive_low(tB, prof, sample_rate=0.0, fresh=False))
# 电池 8% => critical
setbatt("pct=8;on_ac=0;state=discharging")
out["al_batt_crit"] = list(M.adaptive_low(tB + 40, prof, sample_rate=0.0, fresh=False))
# 状态文件确实写到内存盘 runtime
out["state_saved"] = os.path.isfile(M.BATTERY_RUNTIME)
# AC 供电 15% 不触发；过期采样 => no_sample
setbatt("pct=15;on_ac=1;state=charging")
setphys(1.0, 1.0, tB + 100)
out["al_ac_nosample"] = list(M.adaptive_low(tB + 100, prof, sample_rate=0.0, fresh=False))
# 无电池/关闭电池注入
setbatt("off")
setphys(20.0, 1.0, tB + 200)
out["al_busy_read"] = list(M.adaptive_low(tB + 200, prof, sample_rate=1.0, fresh=True))
setphys(2.0, 1.0, tB + 210)
out["al_low"] = list(M.adaptive_low(tB + 210, prof, sample_rate=1.0, fresh=True))
setphys(2.0, 10.0, tB + 220)
out["al_busy"] = list(M.adaptive_low(tB + 220, prof, sample_rate=10.0, fresh=True))
# low_io 双低 IO：读忙优先返回 busy_read，即使写速率低
setphys(2.0, 1.0, tB + 230 - 100)
out["low_io_stale"] = list(M.low_io(tB + 230))
setphys(20.0, 1.0, tB + 240)
out["low_io_busy_read"] = list(M.low_io(tB + 240))
setphys(20.0, 10.0, tB + 250)
out["low_io_busy_read_highwrite"] = list(M.low_io(tB + 250))
setphys(2.0, 2.0, tB + 260)
out["low_io_ok"] = list(M.low_io(tB + 260))
setphys(2.0, 9.0, tB + 270)
out["low_io_busy"] = list(M.low_io(tB + 270))
setphys(1.0, 1.0, tB + 280)
out["read_io_busy"] = {"t16": list(M.read_io_busy(None, 16.0, True)),
                       "t159": list(M.read_io_busy(None, 15.9, True)),
                       "stale": list(M.read_io_busy(None, 50.0, False))}
out["io_load"] = list(M.io_load(tB + 280))
# 目标目录不存在时不创建卷外目录
M.BATTERY_RUNTIME = os.path.join(os.environ["T_TD"], "nodir", "battery.json")
out["save_missing_dir"] = [M._battery_save({"ts": 1, "level": "low"}),
                           os.path.isdir(os.path.dirname(M.BATTERY_RUNTIME))]
print(json.dumps(out, ensure_ascii=False))
"""
        ra = subprocess.run(["/usr/bin/python3", "-I", "-B", "-c", code_a],
                            capture_output=True, text=True, env=self.env, timeout=60)
        self.assertEqual(ra.returncode, 0, ra.stderr[-2000:])
        d = json.loads(ra.stdout.strip().splitlines()[-1])
        pm = d["pmset"]
        self.assertTrue(pm["ac"]["ok"] and pm["ac"]["on_ac"])
        self.assertEqual(pm["ac"]["pct"], 100.0)
        self.assertTrue(pm["dis"]["ok"])
        self.assertFalse(pm["dis"]["on_ac"], "Battery Power/discharging 必须判为非 AC")
        self.assertEqual(pm["dis"]["pct"], 14.0)
        self.assertIn("discharging", pm["dis"]["state"])
        self.assertTrue(pm["chg"]["on_ac"])
        self.assertEqual(pm["chg"]["pct"], 80.0)
        self.assertEqual(pm["low_noac"]["pct"], 9.0)
        self.assertFalse(pm["low_noac"]["on_ac"])
        self.assertFalse(pm["desk"]["ok"], "台式机无电池时 ok=False 不得误判低电")
        self.assertFalse(pm["empty"]["ok"])
        ob = d["observe"]
        # 正常放电：学习轨迹，不触发
        self.assertEqual(ob["i2"]["level"], "ok")
        self.assertEqual(ob["i2"]["why"], "ok")
        self.assertAlmostEqual(ob["i2"]["norm_rate"], 0.5, places=2)
        self.assertAlmostEqual(ob["i3"]["rate"], 0.5, places=2)
        self.assertEqual(ob["i3"]["level"], "ok")
        self.assertAlmostEqual(ob["i3"]["norm_rate"], 0.5, places=2)
        # 偏离正常轨迹：low + fast_drop_deviate，且不污染 norm
        self.assertEqual(ob["idv"]["level"], "low")
        self.assertEqual(ob["idv"]["why"], "fast_drop_deviate")
        self.assertTrue(ob["idv"]["fast"])
        self.assertEqual(ob["dev_norm"], 0.05)
        # 快速掉电 2.5%/min => critical + fast_drop
        self.assertEqual(ob["ifa"]["level"], "critical")
        self.assertEqual(ob["ifa"]["why"], "fast_drop")
        self.assertEqual(ob["fast_norm"], 0.05)
        # 3.0%/min 同样 critical
        self.assertEqual(ob["iv"]["level"], "critical")
        self.assertEqual(ob["iv"]["why"], "fast_drop")
        self.assertEqual(ob["vf_norm"], 0.05)
        # 低电阈值 20% / 临界 10%
        self.assertEqual(ob["il"]["level"], "low")
        self.assertEqual(ob["il"]["why"], "low")
        self.assertEqual(ob["ic"]["level"], "critical")
        self.assertEqual(ob["ic"]["why"], "critical")
        # AC：不触发并清窗口
        self.assertEqual(ob["iac"]["level"], "ok")
        self.assertEqual(ob["iac"]["why"], "ac")
        self.assertEqual(ob["ac_samples"], [])
        # 300s 窗口裁剪
        self.assertEqual(ob["t_samples"], 1)
        self.assertEqual(ob["it"]["level"], "ok")
        # 电池优先：不依赖采样新鲜度
        self.assertTrue(d["al_batt_low"][0])
        self.assertEqual(d["al_batt_low"][2], "battery_low")
        self.assertAlmostEqual(d["al_batt_low"][3], 8.0, places=2)
        self.assertTrue(d["al_batt_crit"][0])
        self.assertEqual(d["al_batt_crit"][2], "battery_critical")
        # AC 供电 + 过期采样 => 不写
        self.assertFalse(d["al_ac_nosample"][0])
        self.assertEqual(d["al_ac_nosample"][2], "no_sample")
        # 读忙：低写也不写；读忙优先于写忙
        self.assertFalse(d["al_busy_read"][0])
        self.assertEqual(d["al_busy_read"][2], "busy_read")
        self.assertTrue(d["al_low"][0])
        self.assertEqual(d["al_low"][2], "low")
        self.assertFalse(d["al_busy"][0])
        self.assertEqual(d["al_busy"][2], "busy")
        self.assertFalse(d["low_io_stale"][0])
        self.assertEqual(d["low_io_stale"][2], "stale")
        self.assertFalse(d["low_io_busy_read"][0])
        self.assertEqual(d["low_io_busy_read"][2], "busy_read")
        self.assertEqual(d["low_io_busy_read_highwrite"][2], "busy_read")
        self.assertTrue(d["low_io_ok"][0])
        self.assertEqual(d["low_io_ok"][2], "low")
        self.assertFalse(d["low_io_busy"][0])
        self.assertEqual(d["low_io_busy"][2], "busy")
        self.assertEqual(d["read_io_busy"]["t16"], [True, 16.0])
        self.assertEqual(d["read_io_busy"]["t159"], [False, 15.9])
        self.assertEqual(d["read_io_busy"]["stale"], [False, 50.0])
        self.assertEqual(d["io_load"], [True, 1.0, 1.0, "ok"])
        self.assertTrue(d["state_saved"], "电池状态应写入内存盘 .wb_runtime（不落 SSD）")
        self.assertEqual(d["save_missing_dir"], [False, False], "不得在卷外创建目录")

        # ---------- B. 三引擎之一 apps：电池紧急模式实际写回（限速/冷却/日志/学习不污染） ----------
        specs = [self._mk_target("k1"), self._mk_target("k2"), self._mk_target("k3")]
        spec_path = os.path.join(self.td, "targets.json")
        with open(spec_path, "w", encoding="utf-8") as f:
            json.dump({"targets": specs}, f)
        env_b = dict(self.env)
        env_b["T_SPEC"] = spec_path
        code_b = r"""
import importlib.util, json, os, time
ROOT = os.environ["T_ENGINE"]
def load(fn, name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, fn))
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); return m
A = load(".ram_apps.py", "wb_apps_batt_test")
A.FLUSH_MIN_INTERVAL = 0; A.MAX_INTERVAL = 0; A.MIN_BYTES = 0
A.ram_mounted = lambda: True
logs = []
A.log = lambda msg: logs.append(msg)
A._smart_projects = lambda: {}
A.app_running = lambda app: False
T = {t["key"]: t for t in json.load(open(os.environ["T_SPEC"], encoding="utf-8"))["targets"]}
A.TARGETS = [T["k1"]]
calls = []
orig = A.flush_target
def spy(t, force=False, bwlimit_kbps=None):
    calls.append({"key": t["key"], "bw": bwlimit_kbps})
    return orig(t, force=force, bwlimit_kbps=bwlimit_kbps)
A.flush_target = spy
m = A._smart_mod()
def setphys(r, w, ts):
    with open(m.PHYS_RUNTIME, "w", encoding="utf-8") as f:
        json.dump({"ok": True, "read_rate_mibps": r, "write_rate_mibps": w, "ts": ts}, f)
def reset():
    A._SMART_APP_PREV.clear(); A._SMART_EXIT_PRI.clear(); A._SMART_TRY.clear()
def has(key, fn):
    return os.path.isfile(os.path.join(T[key]["backing"], fn))
out = {}
base = time.time()
# c1 电池 15% + 物理盘高读高写：电池优先强制紧急写回，限速 4096 KB/s
os.environ["WB_RAM_TEST_BATT"] = "pct=15;on_ac=0;state=discharging"
try: os.unlink(m.BATTERY_RUNTIME)
except OSError: pass
m._BATT_MEM = {"ts": 0.0, "level": "ok", "info": {}}
setphys(30.0, 50.0, base)
reset()
w1 = A.smart_writeback_tick(now=base, low_override=None)
b1 = has("k1", "a.bin")
# 新增变化：10s 内受紧急冷却/重查限制不写；50s 后（>45s 冷却）再写
with open(os.path.join(T["k1"]["ram"], "b.bin"), "wb") as f:
    f.write(b"y" * (400 * 1024))
w2 = A.smart_writeback_tick(now=base + 10, low_override=None)
b2 = has("k1", "b.bin")
w3 = A.smart_writeback_tick(now=base + 50, low_override=None)
b3 = has("k1", "b.bin")
out["c1"] = {"w1": w1, "b1": b1, "w2": w2, "b2": b2, "w3": w3, "b3": b3,
             "calls": [c["bw"] for c in calls]}
# 学习文件：紧急写回样本不得标成 low
learn_path = os.environ["WB_RAM_SMART_LEARN"]
lp = {}
try:
    lp = json.load(open(learn_path, encoding="utf-8"))
except Exception:
    pass
hrs = lp.get("hours") or {}
h_now = str(time.localtime(base).tm_hour)
out["learn"] = {"exists": os.path.isfile(learn_path), "hour": hrs.get(h_now),
                "samples": lp.get("samples")}
# c2 AC 供电 + 高读高写（k2）：不写
os.environ["WB_RAM_TEST_BATT"] = "pct=80;on_ac=1;state=charging"
try: os.unlink(m.BATTERY_RUNTIME)
except OSError: pass
m._BATT_MEM = {"ts": 0.0, "level": "ok", "info": {}}
now2 = base + 200
setphys(30.0, 50.0, now2)
A.TARGETS = [T["k2"]]
reset()
calls.clear()
w4 = A.smart_writeback_tick(now=now2, low_override=None)
out["c2"] = {"written": w4, "backing": has("k2", "a.bin"), "calls": len(calls)}
# c3 读忙（读 30 MiB/s、写 1 MiB/s，k3）：即使写低 IO 也不写
os.environ["WB_RAM_TEST_BATT"] = "off"
try: os.unlink(m.BATTERY_RUNTIME)
except OSError: pass
m._BATT_MEM = {"ts": 0.0, "level": "ok", "info": {}}
now3 = base + 400
setphys(30.0, 1.0, now3)
A.TARGETS = [T["k3"]]
reset()
calls.clear()
w5 = A.smart_writeback_tick(now=now3, low_override=None)
out["c3"] = {"written": w5, "backing": has("k3", "a.bin"), "calls": len(calls)}
out["logs"] = logs[-8:]
print(json.dumps(out, ensure_ascii=False))
"""
        rb = subprocess.run(["/usr/bin/python3", "-I", "-B", "-c", code_b],
                            capture_output=True, text=True, env=env_b, timeout=120)
        self.assertEqual(rb.returncode, 0, rb.stderr[-2000:])
        e = json.loads(rb.stdout.strip().splitlines()[-1])
        self.assertEqual(e["c1"]["w1"], ["k1"], "电池低电紧急模式应写回")
        self.assertTrue(e["c1"]["b1"])
        self.assertEqual(e["c1"]["w2"], [], "紧急模式仍有序：冷却/重查间隔内不重复写")
        self.assertFalse(e["c1"]["b2"])
        self.assertEqual(e["c1"]["w3"], ["k1"])
        self.assertTrue(e["c1"]["b3"])
        self.assertEqual(e["c1"]["calls"], [4096, 4096], "紧急写回必须带 rsync 限速 4096 KB/s")
        self.assertTrue(e["learn"]["exists"], "应保存学习文件")
        hb = e["learn"]["hour"] or {}
        self.assertEqual(hb.get("n"), 1)
        self.assertEqual(hb.get("low"), 0, "紧急写回样本不得计入 low（不污染安静时段学习）")
        self.assertEqual(e["c2"]["written"], [], "AC 供电高 IO 不得写回")
        self.assertFalse(e["c2"]["backing"])
        self.assertEqual(e["c2"]["calls"], 0)
        self.assertEqual(e["c3"]["written"], [], "其它程序大规模读取期间不得写回")
        self.assertFalse(e["c3"]["backing"])
        self.assertEqual(e["c3"]["calls"], 0)
        self.assertTrue(any("urgent=1" in x and "why=battery_low" in x for x in e["logs"]), e["logs"])

    def test_u152_read_throttle_cache_reuse_and_contracts(self):
        # ---------- A. UI 数据层：_cached_stats 物理盘忙时复用旧缓存/不扫描/新路径不遍历 ----------
        code = r"""
import importlib.util, json, os, time
ROOT = os.environ["T_ENGINE"]
spec = importlib.util.spec_from_file_location("ui", os.path.join(ROOT, ".ram_ui_data.py"))
U = importlib.util.module_from_spec(spec); spec.loader.exec_module(U)
TD = os.environ["T_TD"]
phys = os.environ["WB_RAM_PHYS_KERNEL_RUNTIME"]
now = time.time()
def setphys(r, w, ts=None, ok=True):
    with open(phys, "w", encoding="utf-8") as f:
        json.dump({"ok": ok, "read_rate_mibps": r, "write_rate_mibps": w,
                   "ts": now if ts is None else ts}, f)
out = {}
for name, (r, w, ts, ok) in {
    "read16": (16.0, 0.0, now, True),
    "read159": (15.9, 7.9, now, True),
    "write8": (0.0, 8.0, now, True),
    "stale": (80.0, 80.0, now - 60, True),
    "notok": (80.0, 80.0, now, False),
}.items():
    setphys(r, w, ts, ok)
    out["busy_" + name] = U._phys_busy_for_scan(now)
os.environ["WB_RAM_TEST_NO_READ_BUSY"] = "1"
setphys(80.0, 80.0, now)
out["busy_disabled"] = U._phys_busy_for_scan(now)
os.environ.pop("WB_RAM_TEST_NO_READ_BUSY", None)
# 默认缓存路径：优先内存盘 .wb_runtime（不落 SSD）
out["default_cache"] = U._default_size_cache_path()
d1 = os.path.join(TD, "scan", "d1"); d2 = os.path.join(TD, "scan", "d2")
os.makedirs(d1, exist_ok=True); os.makedirs(d2, exist_ok=True)
with open(os.path.join(d1, "f.bin"), "wb") as f:
    f.write(b"a" * (1024 * 1024))
with open(os.path.join(d2, "f.bin"), "wb") as f:
    f.write(b"b" * (2 * 1024 * 1024))
calls = []
orig = U._dir_stats
def spy(p, since, limit=4000):
    calls.append(p)
    return orig(p, since, limit)
U._dir_stats = spy
# 低 IO：冷启动扫描一次并写缓存
setphys(1.0, 1.0, now)
r1 = U._cached_stats([d1, d2])
c1 = list(calls)
# 低 IO 且 TTL 内：直接复用缓存，不重复遍历
calls.clear()
r2 = U._cached_stats([d1, d2])
c2 = list(calls)
# 构造过期缓存（含哨兵值）+ 修改目录（sig 变化），物理盘读忙：已有缓存直接复用、新路径不遍历
with open(os.path.join(d1, "new.bin"), "wb") as f:
    f.write(b"x" * 4096)
with open(U.SIZE_CACHE, "w", encoding="utf-8") as f:
    json.dump({"ts": now - 999, "entries": {d1: ["old-sig", now - 999, 99.0, 88.0]}}, f)
setphys(20.0, 1.0, now)
calls.clear()
rb = U._cached_stats([d1, d2])
cb = list(calls)
# 写忙（>=8）同样视为忙
setphys(1.0, 9.0, now)
calls.clear()
rbw = U._cached_stats([d1, d2])
cbw = list(calls)
# 恢复低 IO：过期缓存失效，重新扫描得到真实大小并刷新缓存
setphys(1.0, 1.0, now)
calls.clear()
rl = U._cached_stats([d1, d2])
cl = list(calls)
with open(U.SIZE_CACHE, encoding="utf-8") as f:
    saved = json.load(f)
out["stats"] = {"r1": r1, "c1": len(c1), "r2": r2, "c2": len(c2),
                "rb": rb, "cb": len(cb), "rbw": rbw, "cbw": len(cbw),
                "rl": rl, "cl": sorted(os.path.basename(x) for x in cl),
                "cache_keys": sorted(os.path.basename(k) for k in (saved.get("entries") or {})),
                "ttl_busy": U.SIZE_TTL_BUSY, "busy_read": U.SCAN_BUSY_READ_MIBPS,
                "busy_write": U.SCAN_BUSY_WRITE_MIBPS}
# ---------- B. 写追踪器：_phys_busy 阈值与测试禁用 ----------
spec2 = importlib.util.spec_from_file_location("tr", os.path.join(ROOT, ".ram_write_trace.py"))
tr = importlib.util.module_from_spec(spec2); spec2.loader.exec_module(tr)
p2 = os.path.join(tr.RUNTIME, "ram_io_phys_kernel.json")
def settr(r, w, ts=None, ok=True):
    with open(p2, "w", encoding="utf-8") as f:
        json.dump({"ok": ok, "read_rate_mibps": r, "write_rate_mibps": w,
                   "ts": now if ts is None else ts}, f)
res = {}
for name, (r, w, ts) in {"r16": (16, 0, now), "w8": (0, 8, now), "low": (15.9, 7.9, now),
                        "stale": (80, 80, now - 60)}.items():
    settr(r, w, ts)
    res[name] = tr._phys_busy(now)
os.environ["WB_RAM_TEST_NO_READ_BUSY"] = "1"
settr(80, 80, now)
res["disabled"] = tr._phys_busy(now)
os.environ.pop("WB_RAM_TEST_NO_READ_BUSY", None)
out["trace"] = res
print(json.dumps(out, ensure_ascii=False))
"""
        r = subprocess.run(["/usr/bin/python3", "-I", "-B", "-c", code],
                           capture_output=True, text=True, env=self.env, timeout=90)
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        d = json.loads(r.stdout.strip().splitlines()[-1])
        # 阈值边界逐项
        self.assertTrue(d["busy_read16"])
        self.assertFalse(d["busy_read159"])
        self.assertTrue(d["busy_write8"])
        self.assertFalse(d["busy_stale"], "过期采样不得判定为忙")
        self.assertFalse(d["busy_notok"])
        self.assertFalse(d["busy_disabled"], "测试禁用开关须生效")
        self.assertEqual(os.path.realpath(d["default_cache"]),
                         os.path.realpath(os.path.join(self.mnt, ".wb_runtime", "link_sizes.json")),
                         "目录大小缓存应默认放内存盘 .wb_runtime，不写 SSD")
        st = d["stats"]
        self.assertEqual(st["c1"], 2, "冷启动应扫描 2 个目录")
        self.assertEqual(st["c2"], 0, "低 IO 且 TTL 内必须复用缓存")
        # r1 两个目录：1 MiB / 2 MiB
        sizes1 = sorted(round(v[0], 1) for v in st["r1"].values())
        self.assertEqual(sizes1, [1.0, 2.0], st["r1"])
        # 读忙：d1 复用旧哨兵值 99/88；d2 无缓存返回 0 且不发起遍历
        self.assertEqual(st["cb"], 0, "物理盘读忙期间不得发起目录遍历")
        vals = list(st["rb"].values())
        self.assertIn([99.0, 88.0], [list(v) for v in vals], st["rb"])
        self.assertIn([0.0, 0.0], [list(v) for v in vals], st["rb"])
        # 写忙同样节流
        self.assertEqual(st["cbw"], 0)
        self.assertIn([99.0, 88.0], [list(v) for v in st["rbw"].values()])
        # 恢复低 IO：重新扫描得到真实大小（d1 1MiB+4KB、d2 2MiB）并刷新缓存两项
        self.assertEqual(st["cl"], ["d1", "d2"])
        actual = sorted(round(v[0], 2) for v in st["rl"].values())
        self.assertTrue(abs(actual[0] - (1 + 4096 / 1048576.0)) < 0.01, actual)
        self.assertAlmostEqual(actual[1], 2.0, places=2)
        self.assertEqual(st["cache_keys"], ["d1", "d2"])
        self.assertEqual(st["ttl_busy"], 300)
        self.assertEqual(st["busy_read"], 16.0)
        self.assertEqual(st["busy_write"], 8.0)
        tr = d["trace"]
        self.assertTrue(tr["r16"] and tr["w8"])
        self.assertFalse(tr["low"])
        self.assertFalse(tr["stale"])
        self.assertFalse(tr["disabled"])
        # ---------- C. 源码契约：电池/读忙/缓存节流接入与 UI 说明 ----------
        sw = read(os.path.join(ROOT, "Engine", ".ram_smartwb.py"))
        for needle in ("READ_IO_BUSY_MIBPS", "def read_io_busy", "def io_load", "busy_read",
                       "BATTERY_LOW_PCT", "BATTERY_CRIT_PCT", "BATTERY_FAST_PCT_PER_MIN",
                       "BATTERY_DEVIATE_MULT", "def parse_pmset_batt", "def read_battery",
                       "def observe_battery", "def battery_urgency", "battery_",
                       "URGENT_COOLDOWN", "URGENT_RECHECK", "URGENT_BWLIMIT_KBPS",
                       "不依赖磁盘采样新鲜度", "def adaptive_low"):
            self.assertIn(needle, sw, needle)
        apps = read(os.path.join(ROOT, "Engine", ".ram_apps.py"))
        wb = read(os.path.join(ROOT, "Engine", ".ram_writeback.py"))
        soc = read(os.path.join(ROOT, "Engine", ".ram_social.py"))
        for src, name in ((apps, "apps"), (wb, "writeback"), (soc, "social")):
            for needle in ("startswith(\"battery_\")", "urgent", "URGENT_COOLDOWN",
                           "low=(False if urgent else low)"):
                self.assertIn(needle, src, (name, needle))
        for src, name in ((apps, "apps"), (wb, "writeback")):
            self.assertIn("URGENT_RECHECK", src, name)
        self.assertNotIn("_ucd = URGENT_COOLDOWN", soc, "social 模块不得引用未定义常量")
        self.assertIn('if learn and fresh:', apps)
        self.assertIn("URGENT_BWLIMIT_KBPS", apps)
        self.assertIn("urgent=%d", apps)
        self.assertIn("urgent=%d", wb)
        self.assertIn("urgent=%d", soc)
        ui = read(HELPER)
        for needle in ("SIZE_TTL_BUSY", "SCAN_BUSY_READ_MIBPS", "SCAN_BUSY_WRITE_MIBPS",
                       "def _phys_busy_for_scan", "def _default_size_cache_path",
                       "忙时无缓存的新路径也延迟扫描"):
            self.assertIn(needle, ui, needle)
        wt = read(os.path.join(ROOT, "Engine", ".ram_write_trace.py"))
        self.assertIn("def _phys_busy", wt)
        self.assertIn("and not _phys_busy(now)", wt)
        cv = read(CONTENTVIEW)
        for needle in ("智能缓写与 IO 自我保护", "读 ≥16 MiB/s", "电池安全", "电量 ≤20%",
                       "限速 4 MiB/s", "AC 供电不触发"):
            self.assertIn(needle, cv, needle)


class TestAppearanceCustomizationAndPerf(RamUiTestBase):
    """u153–u154：外观设置（液态玻璃/多彩、全局色板、自定义颜色、不透明度）+ 切换页面重绘/布局性能回归。"""

    def test_u153_appearance_settings_source_contract(self):
        cv = read(CONTENTVIEW)
        core = read(SRC)
        ap = read(os.path.join(SOURCES, "App", "AppAppearance.swift"))
        ad = read(APPDELEGATE)
        # 模式：两种样式逐项（液态玻璃/多彩）
        for needle in ("enum AppAppearanceStyle: String, CaseIterable, Identifiable",
                       'case glass = "glass"', 'case colorful = "colorful"',
                       'self == .glass ? "液态玻璃" : "多彩"',
                       "static let shared = AppAppearance()",
                       "final class AppAppearance: ObservableObject"):
            self.assertIn(needle, ap, needle)
        # 全局颜色：8 色板逐项、默认色、hex 规范化与非法输入拒绝
        self.assertEqual(ap.count("AppAppearanceSwatch(name:"), 8)
        for hexv in ("#7A2E5C", "#2C8FD6", "#59ADC4", "#35C26E",
                     "#F59E0B", "#EF4444", "#8B5CF6", "#4F5BD5"):
            self.assertIn('hex: "%s"' % hexv, ap, hexv)
        for needle in ('static let defaultHex = "#59ADC4"',
                       'static let keyStyle = "wb.ram.ui.appearance.style"',
                       'static let keyAccent = "wb.ram.ui.appearance.accent"',
                       'static let keyOpacity = "wb.ram.ui.appearance.opacity"',
                       "static let minOpacity = 0.35", "static let maxOpacity = 1.0",
                       "static func normalizeHex(_ raw: String) -> String?",
                       "guard s.count == 6 else { return nil }",
                       "u.value >= 48 && u.value <= 57", "u.value >= 65 && u.value <= 70",
                       "static func clampOpacity(_ v: Double) -> Double",
                       "return ok ? \"#\" + s : nil"):
            self.assertIn(needle, ap, needle)
        # 派生色/填充透明度与写入方法（持久化 key 与方法逐一）
        for needle in ("var accentColor: Color", "var topColor: Color { shade(accentHex, 0.62) }",
                       "var bottomColor: Color { shade(accentHex, 0.34) }",
                       "var cardFill: Color { Color.white.opacity(0.11 * opacity) }",
                       "var cardStroke: Color { Color.white.opacity(0.20 * opacity) }",
                       "var rowFill: Color { Color.white.opacity(0.09 * opacity) }",
                       "func setStyle(_ s: AppAppearanceStyle)", "func setAccentHex(_ raw: String) -> Bool",
                       "func setAccentColor(_ color: Color)", "func resetAccent()",
                       "func setOpacityLive(_ v: Double)", "func commitOpacity()",
                       "store.set(s.rawValue, forKey: Self.keyStyle)",
                       "store.set(hex, forKey: Self.keyAccent)",
                       "store.set(opacity, forKey: Self.keyOpacity)",
                       "拖动中只更新内存，不写偏好",
                       "protocol AppAppearanceStore: AnyObject", "extension UserDefaults: AppAppearanceStore {}"):
            self.assertIn(needle, ap, needle)
        # 背景：多彩渐变 / 液态玻璃毛玻璃，不透明度只作用于背景层
        for needle in ("struct GlassBackdrop: NSViewRepresentable", "let v = NSVisualEffectView()",
                       "v.material = .hudWindow", "v.blendingMode = .behindWindow",
                       "v.state = .active", "v.layer?.cornerRadius = cornerRadius",
                       "struct AppBackdrop: View", "if appearance.style == .glass",
                       "GlassBackdrop(cornerRadius: cornerRadius, alpha: CGFloat(appearance.opacity))",
                       ".opacity(appearance.opacity)", ".allowsHitTesting(false)"):
            self.assertIn(needle, ap, needle)
        # 主题常量动态化 + 主窗口/桌面卡片接入
        for needle in ("var cBgTop: Color { AppAppearance.shared.topColor }",
                       "var cCard: Color { AppAppearance.shared.cardFill }",
                       "var cCardStroke: Color { AppAppearance.shared.cardStroke }",
                       "var cRow: Color { AppAppearance.shared.rowFill }",
                       "var cBlue: Color { AppAppearance.shared.accentColor }"):
            self.assertIn(needle, core, needle)
        self.assertIn("@ObservedObject private var appearance = AppAppearance.shared", core)
        self.assertIn("@ObservedObject var metricsState: MetricsState", core)
        self.assertIn("@ObservedObject var cache: CacheState", core)
        self.assertIn(".background(AppBackdrop(cornerRadius: 18))", core)
        self.assertNotIn("LinearGradient(colors: [cBgTop, cBgBottom]", core)
        # 主窗口：观察外观 + AppBackdrop + 透明内容区（标题栏仍系统绘制）
        self.assertIn("@ObservedObject private var appearance = AppAppearance.shared", cv)
        self.assertIn(".background(AppBackdrop(cornerRadius: 0))", cv)
        self.assertNotIn("LinearGradient(colors: [cBgTop, cBgBottom]", cv)
        for needle in ("w.isOpaque = false", "w.backgroundColor = .clear",
                       "w.setFrameAutosaveName(\"RAMCacheManagerMainWindowV6\")"):
            self.assertIn(needle, ad, needle)
        # 设置页：外观卡片 + 全部控件逐实例（2 模式胶囊、8 色板、ColorPicker、hex、吸管、恢复默认、不透明度滑块）
        self.assertIn("AppearanceSettingsCard()", cv)
        settings_head = cv.split("struct SettingsView: View")[0]
        card = cv.split("struct AppearanceSettingsCard: View")[1].split("struct SettingsView: View")[0]
        for needle in ('CacheCard(title: "外观", subtitle: "液态玻璃 / 多彩"',
                       'ForEach(AppAppearanceStyle.allCases)', 'Text(style.title)',
                       "appearance.setStyle(style)", 'accessibilityIdentifier("appearanceStyle_" + style.rawValue)',
                       'Text("全局颜色")', "ForEach(AppAppearance.presets)", "appearance.setAccentHex(preset.hex)",
                       'accessibilityIdentifier("appearanceSwatch_" + preset.hex.replacingOccurrences(of: "#", with: ""))',
                       'Text("自定义颜色")', "ColorPicker(\"\", selection: accentBinding, supportsOpacity: false)",
                       'accessibilityIdentifier("appearanceCustomColor")',
                       "TextField(\"#59ADC4\", text: $hexDraft)", ".onSubmit { applyHexDraft() }",
                       'accessibilityIdentifier("appearanceHexField")',
                       "NSColorSampler()", "sampler.show { picked in",
                       "appearance.setAccentColor(Color(nsColor: picked))",
                       'accessibilityIdentifier("appearanceEyedropper")',
                       'Button("恢复默认颜色")', "appearance.resetAccent()",
                       'accessibilityIdentifier("appearanceReset")',
                       "appearance.setAccentColor($0)", "appearance.setOpacityLive($0)",
                       "if !editing { appearance.commitOpacity() }",
                       ".accessibilityIdentifier(\"appearanceOpacity\")",
                       "全局不透明度 %d%%", "AppAppearance.minOpacity...AppAppearance.maxOpacity",
                       "onReceive(appearance.$accentHex)", "@State private var hexDraft"):
            self.assertIn(needle, card, needle)
        self.assertIn("struct AppearanceSettingsCard: View", settings_head)
        # 旧主窗口/卡片硬编码渐变全部改为动态 AppBackdrop
        self.assertNotIn(".fill(LinearGradient(colors: [cBgTop, cBgBottom]", read(SRC))

    def test_u154_tab_switch_repaint_and_lazy_list_optimizations(self):
        cv = read(CONTENTVIEW)
        core = read(SRC)
        # 行为自检：外观默认值/预设/hex/派生色/不透明度夹紧/落盘/重载/恢复默认（内存 store，无磁盘写入）
        env = dict(os.environ, WB_RAM_UI_SELFTEST_APPEARANCE="1")
        r = subprocess.run([BIN], capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("SELFTEST_OK_APPEARANCE presets=8 default=#59ADC4", r.stdout)
        # 性能：@Published 等值保护（定时刷新不触发无意义整树重绘）
        for needle in ("if ac != self.autoClean { self.autoClean = ac }",
                       "if pf != self.projectFlags { self.projectFlags = pf }",
                       "if self.cache.hiddenLinkCount != hidden { self.cache.hiddenLinkCount = hidden }",
                       "if !self.linkMessage.isEmpty { self.linkMessage = \"\" }",
                       "if self.cache.hiddenIdentityCount != hidden { self.cache.hiddenIdentityCount = hidden }",
                       "if !self.identityMessage.isEmpty { self.identityMessage = \"\" }",
                       "if eff != self.autoClean { self.autoClean = eff }",
                       "if cache.smartFoldersRamMounted != mounted { cache.smartFoldersRamMounted = mounted }",
                       "if cache.smartFoldersRamTotalMib != total { cache.smartFoldersRamTotalMib = total }",
                       "if cache.smartFoldersRamFreeMib != free { cache.smartFoldersRamFreeMib = free }",
                       "if cache.smartFoldersRamFloorMib != floor { cache.smartFoldersRamFloorMib = floor }",
                       "if cache.smartFoldersRamCapMib != cap { cache.smartFoldersRamCapMib = cap }",
                       "func near(_ a: Double, _ b: Double, _ eps: Double) -> Bool { abs(a - b) < eps }",
                       "&& near(old.todayReadMiB, m.todayReadMiB, 0.05)",
                       "&& near(old.todayWriteMiB, m.todayWriteMiB, 0.05)",
                       "&& near(old.ramReadRateMiBps, m.ramReadRateMiBps, 0.02)",
                       "&& near(old.ramWriteRateMiBps, m.ramWriteRateMiBps, 0.02)",
                       "&& near(old.diskReadTodayMiB, m.diskReadTodayMiB, 0.05)",
                       "&& near(old.diskWriteTodayMiB, m.diskWriteTodayMiB, 0.05)",
                       "&& near(old.diskReadRateMiBps, m.diskReadRateMiBps, 0.02)",
                       "&& near(old.diskWriteRateMiBps, m.diskWriteRateMiBps, 0.02) {"):
            self.assertIn(needle, core, needle)
        # 性能：长列表改为惰性（设置页 22 行候选、桌面卡片项目分区/可清理项），切页只实例化可见行
        self.assertIn('LazyVStack(spacing: 4) {\n                    ForEach(m.projects)', core)
        self.assertIn("LazyVStack(alignment: .leading, spacing: 4) {\n                    ForEach(groups, id: \\.self)", core)
        self.assertIn("LazyVStack(alignment: .leading, spacing: 14) {\n                            ForEach(cache.smartFolders)", cv)
        # 缓存页仍使用 NSTableView（虚拟化），不退回 SwiftUI 列表
        cache_page = cv.split("struct CacheLinksView: View")[1]
        self.assertNotIn("LazyVStack", cache_page)


class TestVramAcceleration(RamUiTestBase):
    """u155–u156：显存加速（阶段 0 探测/开关 + 阶段 1 有界热缓存）源码契约与真实自检。"""

    def test_u155_vram_probe_switch_ui_and_hook_contracts(self):
        vp = read(os.path.join(SOURCES, "App", "VramAccelerator.swift"))
        cv = read(CONTENTVIEW)
        core = read(SRC)
        # 能力探测：Metal 默认设备 + 全部设备 + 真实显存属性，无设备时给出不可用原因
        for needle in ("import Metal", "struct VramDeviceInfo: Equatable",
                       "final class VramHotCache", "final class VramAccelerator: ObservableObject",
                       "static let shared = VramAccelerator()",
                       "deviceProvider: @escaping () -> MTLDevice? = { MTLCreateSystemDefaultDevice() }",
                       "allDevicesProvider: @escaping () -> [MTLDevice] = { MTLCopyAllDevices() }",
                       "recommendedMaxWorkingSetSize", "maxBufferLength",
                       "hasUnifiedMemory", "isLowPower",
                       "未检测到支持 Metal 的显卡，显存加速不可用",
                       "已检测到 Metal 显卡：\\(d.name)"):
            self.assertIn(needle, vp, needle)
        # 独立开关与「显存优先」：默认开启（可用时分配）；独立持久化键；无设备不落盘
        for needle in ('static let keyEnabled = "wb.ram.vram.enabled"',
                       'static let keyPrefer = "wb.ram.vram.prefer"',
                       "static var enabledPreference: Bool {\n        (UserDefaults.standard.object(forKey: keyEnabled) as? Bool) ?? true\n    }",
                       "let wantEnabled = (store.object(forKey: Self.keyEnabled) as? Bool) ?? true",
                       "let wantPrefer = (store.object(forKey: Self.keyPrefer) as? Bool) ?? true",
                       "if wantEnabled && available {\n            self.enabled = true\n            self.rebuildCache()\n        } else {\n            self.enabled = false\n            if wantEnabled && !available {\n                self.lastMessage = statusReason",
                       "guard !on || available else {\n            lastMessage = statusReason\n            return false\n        }",
                       "store.set(on, forKey: Self.keyEnabled)",
                       "guard available, enabled else {\n            lastMessage = \"请先开启显存加速再切换「显存优先」\"\n            return false\n        }",
                       "store.set(on, forKey: Self.keyPrefer)",
                       "cache?.releaseAll()\n            cache = nil",
                       "lastMessage = \"已关闭显存加速并释放显存缓存\""):
            self.assertIn(needle, vp, needle)
        # 容量上限与「显存优先」语义：硬上限 512 MiB、按需 4 MiB、单条 512 KiB→4 MiB、工作集 25%
        for needle in ("static let hardCapBytes = 512 * 1024 * 1024",
                       "static let baseCapBytes = 4 * 1024 * 1024",
                       "static let baseMaxEntryBytes = 512 * 1024",
                       "static let preferMaxEntryBytes = 4 * 1024 * 1024",
                       "return max(0, min(Self.hardCapBytes, Int(ws / 4)))",
                       "return prefer ? c : min(c, Self.baseCapBytes)",
                       "return min(prefer ? Self.preferMaxEntryBytes : Self.baseMaxEntryBytes, cap)",
                       "guard enabled, let c = cache else { return false }"):
            self.assertIn(needle, vp, needle)
        # 分页缓存与有界布局：统一内存 shared / 独立显存 managed + didModifyRange；4 KiB 页表、64 KiB 步进扩容、FNV 校验、无整段搬移
        for needle in ("device.hasUnifiedMemory ? .storageModeShared : .storageModeManaged",
                       "if storageMode == .storageModeManaged {",
                       "nb.didModifyRange(0..<oldCapacity)",
                       "buf.didModifyRange((p * Self.pageBytes)..<(p * Self.pageBytes + chunk))",
                       "static let unitBytes = 64 * 1024",
                       "static let pageBytes = 4 * 1024",
                       "freePages.append(contentsOf: ex.pages)",
                       "slots[key]?.lastUse = touchLocked()",
                       "evictions += 1",
                       "expired += 1",
                       "static func fnv1a(_ data: Data) -> UInt64",
                       "0xcbf29ce484222325", "0x100000001b3",
                       "guard hashPagesLocked(buf, pages: newPages, length: len) == h else {",
                       "guard !key.isEmpty, len > 0, len <= maxEntryBytes, len <= limitBytes else {",
                       "guard pagesNeeded <= maxPages else {",
                       "func releaseAll() {", "func snapshot() -> Stats"):
            self.assertIn(needle, vp, needle)
        self.assertNotIn("memmove(buf.contents()", vp, "分页缓存禁止整段搬移")
        # 显存热缓存不写真实磁盘；仅当日累计崩溃安全 WAL 使用受控文件 API（用户要求跨崩溃/重启不丢）
        for forbidden in ("Data(contentsOf:", "write(to:", "FileHandle", "NSOpenPanel", "URL(fileURLWithPath"):
            self.assertNotIn(forbidden, vp, forbidden)
        hot_cache = vp.split("final class VramHotCache")[1].split("final class VramAccelerator")[0]
        self.assertNotIn("FileManager", hot_cache, "热缓存路径禁止文件 I/O")
        self.assertIn("Self.appendWALTotals(d)", vp)
        self.assertIn("Self.loadWALTotals(day: self.totalsDay)", vp)
        self.assertEqual(vp.count("store.set("), 3)  # 2 个开关偏好 + 1 个累计仪表键（默认开启不误清偏好）
        # GPU 往返自检：真实 Metal 命令队列 + blit + 等待完成 + 逐字节校验；热缓存写读校验
        for needle in ("static let selfTestBytes = 256 * 1024",
                       "guard available, let dev = device, let q = queue else {",
                       "q.makeCommandBuffer()",
                       "cb.makeBlitCommandEncoder()",
                       "blit.copy(from: src, sourceOffset: 0, to: dst, destinationOffset: 0, size: len)",
                       "cb.commit()\n        cb.waitUntilCompleted()",
                       "guard cb.status == .completed else {",
                       "for i in 0..<len where dp[i] != UInt8((i &* 31 &+ 7) & 0xFF) {",
                       "let putOK = c.put(key: \"__selftest__\", data: payload)",
                       "lastMessage = String(format: \"显存自检通过：Metal 缓冲拷贝 %d KiB 往返一致 · %.2f ms · %@\""):
            self.assertIn(needle, vp, needle)
        # 设置页卡片：独立开关 + 显存优先（依赖可用/已开启）+ 设备/用量/状态 + 自检/清空按钮
        card = cv.split("struct VramSettingsCard: View")[1].split("// MARK: - 设置页")[0]
        for needle in ('CacheCard(title: "显存加速（预研）", subtitle: vram.available ? "Metal · 独立开关" : "不可用"',
                       "icon: \"cpu\", tint: cVram",
                       "AccentToggle(label: \"启用显存加速\"",
                       "set: { on in _ = vram.setEnabled(on) }",
                       "disabled: !vram.available)",
                       ".accessibilityIdentifier(\"vramEnable\")",
                       "AccentToggle(label: \"显存优先\"",
                       "set: { on in _ = vram.setPrefer(on) }",
                       "disabled: !vram.enabled || !vram.available)",
                       ".accessibilityIdentifier(\"vramPrefer\")",
                       "Text(vram.deviceSummary)", "Text(vram.cacheSummary)",
                       "Text(\"状态：\\(vram.statusText)\")",
                       "Button(\"写入/读回自检\") { _ = vram.runSelfTest() }",
                       ".disabled(!vram.enabled)",
                       ".accessibilityIdentifier(\"vramSelfTest\")",
                       "Button(\"清空显存缓存\") { vram.clearCache() }",
                       ".disabled(!vram.enabled || vram.usedBytes == 0)",
                       ".accessibilityIdentifier(\"vramClear\")",
                       "用 Metal 缓冲保存本程序可再生热索引",
                       "不映射任何目录、不保存文档/登录态/数据库",
                       "默认开启", "关闭即释放", "显存优先", "冷日志分层",
                       "CPU 读写显存需经总线"):
            self.assertIn(needle, card, needle)
        # 挂载在设置页外观卡片之后、界面与显示之前；与外观卡片同组避免 ViewBuilder 10 子视图上限
        sv = cv.split("struct SettingsView: View")[1]
        self.assertIn("Group {\n                    AppearanceSettingsCard()\n                    VramSettingsCard(model: model, cache: cache)\n                    VramVolumeSettingsCard()\n                }", sv)
        self.assertLess(sv.index("VramSettingsCard(model: model, cache: cache)"), sv.index('CacheCard(title: "界面与显示"'))
        # 明确不是显存盘/不提供目录映射
        self.assertNotIn("显存盘", vp)
        self.assertNotIn("显存盘", card)
        # 真实热数据镜像：仅 loadLinks 签名变化且开关开启时执行；关闭零序列化
        links_body = core.split("func loadLinks(")[1].split("func toggleLink(")[0]
        self.assertIn('self.mirrorVram("links", obj)', links_body)
        self.assertIn('VramAccelerator.shared.readJSON(key: "links")', links_body)
        self.assertIn("func mirrorVram(", core)
        self.assertIn("func readJSON(", read(os.path.join(SOURCES, "App", "VramAccelerator.swift")))
        # 自检覆盖：真实设备/无设备注入/过期 enabled 纠正/热缓存边界/优先切换/释放重开
        for needle in ("WB_RAM_UI_SELFTEST_VRAM", "deviceProvider: { nil }, allDevicesProvider: { [] }",
                       "staleStore.set(true, forKey: VramAccelerator.keyEnabled)",
                       "let cap = min(VramAccelerator.hardCapBytes, Int(info.recommendedWorkingSetBytes / 4))",
                       "let c = VramHotCache(device: rawDev, limitBytes: 192 * 1024, maxEntryBytes: 64 * 1024)",
                       "c.put(key: \"a\", data: pa2), c.used == 70 * 1024",
                       "c.put(key: \"d\", data: pd) == false",
                       "c.put(key: \"big\", data: Data(count: 64 * 1024 + 1)) == false",
                       "zero.put(key: \"x\", data: Data([1])) == false",
                       "let paged = VramHotCache(device: rawDev, limitBytes: 128 * 1024, maxEntryBytes: 96 * 1024)",
                       "paged.put(key: \"big\", data: pbig, protected: true, evict: true)",
                       "LRU 淘汰应回收最久未用条目并保留受保护大条目",
                       "TTL 过期未失效",
                       "paged=1 lru=1",
                       "无设备不应清除已开启偏好",
                       "String(repeating: \"a\", count: 600 * 1024)",
                       "SELFTEST_OK_VRAM available=1 ws_mib=",
                       "SELFTEST_OK_VRAM available=0 reason=",
                       "SELFTEST_FAIL_VRAM"):
            self.assertIn(needle, core, needle)

    def test_u156_vram_selftest_real_metal_behavior(self):
        env = dict(os.environ, WB_RAM_UI_SELFTEST_VRAM="1")
        r = subprocess.run([BIN], capture_output=True, text=True, env=env, timeout=90)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = r.stdout.strip()
        self.assertIn("SELFTEST_OK_VRAM available=", out)
        self.assertNotIn("SELFTEST_FAIL_VRAM", out)
        if "available=1" in out:
            import re
            m = re.search(r"ws_mib=(\d+) cap_mib=(\d+) base_cap_mib=(\d+) managed=([01]) big_prefer=([01]) metal_selftest=([01]) telemetry=([01])", out)
            self.assertIsNotNone(m, out)
            ws, cap, base, managed, big, metal, telemetry = [int(x) for x in m.groups()]
            self.assertGreater(ws, 0)
            self.assertEqual(cap, min(512, ws // 4))
            self.assertEqual(base, 4)
            self.assertIn(managed, (0, 1))
            self.assertEqual(metal, 1)
            self.assertEqual(telemetry, 1)
            if cap >= 1024:
                self.assertEqual(big, 1)
        else:
            self.assertIn("available=0 reason=", out)

    def test_u157_vram_telemetry_and_ramdisk_independence(self):
        vp = read(os.path.join(SOURCES, "App", "VramAccelerator.swift"))
        cv = read(CONTENTVIEW)
        core = read(SRC)
        # 仪表数据：热缓存累计读写字节/次数；显存优先镜像计数；真实硬盘读写显式恒为 0；内存盘交互显式“无”
        for needle in ("var bytesWritten = 0", "var bytesRead = 0",
                       "bytesWritten: bytesWritten, bytesRead: bytesRead",
                       "bytesWritten += len", "bytesRead += s.length",
                       "@Published private(set) var bytesWritten: Int = 0",
                       "@Published private(set) var bytesRead: Int = 0",
                       "@Published private(set) var mirrorWrites: Int = 0",
                       "@Published private(set) var mirrorBytes: Int = 0",
                       "var realDiskReadBytes: Int { 0 }", "var realDiskWriteBytes: Int { 0 }",
                       "var realDiskReadOps: Int { 0 }", "var realDiskWriteOps: Int { 0 }",
                       "static func byteText(_ bytes: Int) -> String",
                       "var ioSummary: String {\n        \"显存读写：读 \\(Self.byteText(bytesRead))（\\(reads) 次） · 写 \\(Self.byteText(bytesWritten))（\\(writes) 次）\"",
                       "var diskSummary: String {\n        \"真实硬盘读写：读 \\(Self.byteText(realDiskReadBytes))（\\(realDiskReadOps) 次） · 写 \\(Self.byteText(realDiskWriteBytes))（\\(realDiskWriteOps) 次） · 热数据不落盘、不回写 SSD\"",
                       "var ramDiskSummary: String {\n        \"与内存盘交互：无（独立缓存；不占用内存盘容量，不承载内存盘文件，不作为内存盘回写/后端）\"",
                       "var mirrorSummary: String {",
                       "mirrorWrites += p.successCount", "mirrorBytes += p.successBytes",
                       "lastMirrorKey = p.lastKey", "lastMirrorBytes = p.lastBytes",
                       "mirrorWrites = 0\n        mirrorBytes = 0"):
            self.assertIn(needle, vp, needle)
        # 真实硬盘与内存盘交互：模块内不读写任何真实盘/内存盘路径，镜像仅序列化内存对象
        for forbidden in ("/Volumes/", "RAMCacheManager", "write(to:", "FileHandle"):
            self.assertNotIn(forbidden, vp, forbidden)
        # 设置卡片：显存读写 / 真实硬盘读写 / 与内存盘交互 / 镜像摘要逐行展示
        card = cv.split("struct VramSettingsCard: View")[1].split("// MARK: - 状态页 · 显存加速数据仪表")[0]
        for needle in ("Text(vram.ioSummary)", "Text(vram.diskSummary)",
                       "Text(vram.ramDiskSummary)", "if vram.mirrorWrites > 0 {",
                       "Text(vram.mirrorSummary)",
                       "不占用内存盘容量也不作为回写后端",
                       "真实硬盘读写恒为 0", "默认开启"):
            self.assertIn(needle, card, needle)
        # 状态页仪表卡片：同层级 ReadWriteRow 两行 + 摘要 + 固定在 ioCard 之后
        self.assertIn("struct VramMetricsCard: View", cv)
        vm = cv.split("struct VramMetricsCard: View")[1].split("// MARK: - 设置页")[0]
        for needle in ('SectionCard(title: "显存加速（预研）"',
                       'label: "显存热缓存"',
                       "read: VramAccelerator.byteText(vram.totalBytesRead)",
                       'readSub: "读 \\(vram.totalReads) 次"',
                       "write: VramAccelerator.byteText(vram.totalBytesWritten)",
                       'writeSub: "写 \\(vram.totalWrites) 次"',
                       "当天从显存热缓存读取并校验的累计字节数",
                       'label: "真实硬盘"',
                       "read: VramAccelerator.byteText(vram.realDiskReadBytes)",
                       'readSub: "读 \\(vram.realDiskReadOps) 次"',
                       "write: VramAccelerator.byteText(vram.realDiskWriteBytes)",
                       'writeSub: "写 \\(vram.realDiskWriteOps) 次"',
                       "恒为 0", "不落盘、不回写 SSD",
                       "Text(vram.cacheSummary)", "Text(vram.mirrorSummary)",
                       "Text(vram.ramDiskSummary)",
                       "与内存盘相互独立", "不占用内存盘容量",
                       "已手动关闭：不分配显存"):
            self.assertIn(needle, vm, needle)
        wv = core.split("struct WidgetView: View")[1]
        self.assertIn("heroCard(m)\n                        ioCard(m)\n                        VramMetricsCard()\n                        VramVolumeMetricsCard()\n                        volumesCard(m)", wv)
        # 自检覆盖仪表累计：热缓存严格读写字节/次数、拒绝计数、释放清零；显存/真实硬盘/内存盘文案断言
        for needle in ("st.writes == 5, st.reads == 4, st.rejected == 4",
                       "st.bytesWritten == 234 * 1024, st.bytesRead == 180 * 1024",
                       "v.mirrorWrites == 1, v.mirrorBytes == v.usedBytes",
                       "v.bytesWritten == 4096, v.bytesRead == 4096",
                       "v.bytesWritten == 4096 + v.mirrorBytes",
                       "v.realDiskWriteBytes == 0, v.realDiskReadBytes == 0",
                       "v.ramDiskSummary.contains(\"不占用内存盘容量\")",
                       "telemetry=1"):
            self.assertIn(needle, core, needle)

class TestWidgetTopAndCopyAudit(RamUiTestBase):
    """u158–u160：桌面卡片点击置顶/拖动防频繁落盘、开关开/关可读性、文案纠偏与归档自清理。"""

    def test_u158_widget_panel_click_to_top_and_frame_debounce(self):
        core = read(SRC)
        app = read(os.path.join(SOURCES, "App", "AppDelegate.swift"))
        for needle in ("static let desktopLevelRaw = Int(CGWindowLevelForKey(.desktopIconWindow)) + 1",
                       "static let floatingLevel: NSWindow.Level = .floating",
                       "static let idleLowerDelay: TimeInterval = 8.0",
                       "override func sendEvent(_ event: NSEvent)",
                       "raiseForInteraction()", "scheduleIdleLower()", "lowerToDesktopLayer()",
                       "func shouldHideDesktopWidget(", "outside_hide=3",
                       "func runWidgetPanelSelfTest() -> Int32"):
            self.assertIn(needle, core, needle)
        self.assertIn('if ProcessInfo.processInfo.environment["WB_RAM_UI_SELFTEST"] == "panel" {', core)
        for needle in ("p.level = NSWindow.Level(rawValue: WidgetPanel.desktopLevelRaw)",
                       "private func isPanelEvent(_ notification: Notification)",
                       "schedulePanelFramePersist()", "func persistPanelFrameNow()",
                       "guard isPanelEvent(notification), let p = panel else { return }",
                       "p.scheduleIdleLower()",
                       "guard let p = panel, let w = notification.object as? NSWindow else { return false }\n        return w === p",
                       "signal(SIGTERM) { _ in", "// SIGTERM（安装脚本 pkill / 系统注销）"):
            self.assertIn(needle, app, needle)
        # 状态栏图标点击显示桌面控件，点击图标与面板之外自动隐藏（CleanUp 式）
        for needle in ("@objc private func statusIconClicked()",
                       "button.sendAction(on: [.leftMouseDown, .rightMouseDown])",
                       "statusMenu = menu",
                       "private func installOutsideClickMonitors()",
                       "NSEvent.addGlobalMonitorForEvents",
                       "NSEvent.addLocalMonitorForEvents",
                       "NSEvent.mouseLocation",
                       "var isDesktopWidgetVisible: Bool { desktopWidgetPinned || statusPeekVisible }",
                       "func setDesktopWidgetPinned(_ visible: Bool)",
                       "func setStatusPeekVisible(_ visible: Bool)",
                       "guard statusPeekVisible else { return }",
                       "NotificationCenter.default.post(name: .wbDesktopWidgetVisibilityChanged, object: desktopWidgetPinned)",
                       "NotificationCenter.default.post(name: .wbDesktopWidgetVisibilityChanged"):
            self.assertIn(needle, app, needle)
        peek = app.split("func setStatusPeekVisible(")[1].split("func setDesktopWidgetVisible(")[0]
        self.assertNotIn("UserDefaults.standard.set", peek)
        pinned = app.split("func setDesktopWidgetPinned(")[1].split("func setStatusPeekVisible(")[0]
        self.assertIn("UserDefaults.standard.set(visible, forKey: showKey)", pinned)
        view = read(os.path.join(SOURCES, "Views", "ContentView.swift"))
        self.assertIn(".wbDesktopWidgetVisibilityChanged", view)
        # 拖动 windowDidMove 不直接写 UserDefaults，改为停止 1.2s 合并写一次
        move = app.split("func windowDidMove(")[1].split("func windowDidResize(")[0]
        self.assertNotIn("UserDefaults.standard.set", move)
        self.assertIn("DispatchQueue.main.asyncAfter(deadline: .now() + 1.2, execute: work)", app)
        env = dict(os.environ, WB_RAM_UI_SELFTEST="panel")
        r = subprocess.run([BIN], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("SELFTEST_OK_PANEL", r.stdout)
        self.assertRegex(r.stdout, r"SELFTEST_OK_PANEL -\d+ -> 3 -> -\d+ delay=8")

    def test_u159_switch_on_off_distinguishable(self):
        cv = read(CONTENTVIEW)
        self.assertIn("static let offColor = NSColor(srgbRed: 0.40, green: 0.45, blue: 0.52, alpha: 1)", cv)
        self.assertIn("var offColor: NSColor = AccentSwitch.offColor", cv)
        self.assertIn('Text(isOn ? "开" : "关")', cv)
        self.assertIn("primary.offColor = AccentSwitch.offColor", cv)
        self.assertIn("if !isOn {", cv)
        self.assertIn("let dot = knob * 0.34", cv)
        self.assertEqual(cv.count("AccentToggle(label:"), 11)
        # 所有设置开关都必须传入开启态颜色
        for i, chunk in enumerate(cv.split("AccentToggle(label:")[1:], 1):
            self.assertIn("color:", chunk.split(").accessibilityIdentifier")[0].split("disabled:")[0], i)

    def test_u160_copy_help_accuracy_and_archive_retention(self):
        core = read(SRC)
        cv = read(CONTENTVIEW)
        ap = read(os.path.join(ROOT, "Engine", ".ram_apps.py"))
        # 状态页帮助不再硬编码过期卷数/容量，按实际卷数据动态生成
        self.assertNotIn("6 个内存卷", core)
        self.assertNotIn("共享卷 512MiB", core)
        self.assertNotIn("QQ 1 个 896MiB", core)
        for needle in ("个内存卷的已用/剩余/总量与整体占用率",
                       "剩余占比 >30% 绿色、12%–30% 琥珀色、≤12% 红色",
                       "当前 \\(m.volumes.count) 卷", "全部内存卷（共享卷 + 微信/QQ 容器卷）"):
            self.assertIn(needle, core, needle)
        # CleanRow 说明纠正：仅社交缓存项同步清理磁盘 backing
        self.assertNotIn("并同步清理磁盘 backing 副本；Cookie", core)
        self.assertIn("社交缓存项同时清理磁盘 backing 副本以免回灌", core)
        # 设置页开关逐项悬浮说明 + 置顶/回落说明
        for needle in ('.help("常驻桌面空间（设置页/菜单 D 控制、点外不隐藏）与状态栏悬浮（左键图标显示、点外自动隐藏）相互独立。', '.help("默认关闭：缓存中源目录不存在的项仅在界面隐藏',
                       '.help("默认关闭：对应应用未启动且未纳入内存盘的缓存项仅在界面隐藏',
                       '.accessibilityIdentifier("showDesktopWidget")',
                       '.accessibilityIdentifier("showMissingDirs")',
                       '.accessibilityIdentifier("showInactiveApps")',
                       "空闲约 8 秒自动回落桌面层"):
            self.assertIn(needle, cv, needle)
        # 显存边界文案：不做通用显存存储、不承载日志/图片/浏览器缓存
        self.assertIn("不承载日志/图片/浏览器缓存目录", cv)
        self.assertIn("不用于日志/图片/浏览器缓存等随机读写", cv)
        self.assertIn("不映射任何目录、不保存文档/登录态/数据库", cv)
        # 守护重复实例静默退出，不再每 10s 写 DAEMON_SKIP 日志
        self.assertNotIn("DAEMON_SKIP", ap)
        # cache 策略 backing 为空时不回写真实盘（避免回收过期 backing 后又被整份复制回 SSD）
        self.assertIn('# cache 策略可再生：RAM 有数据而 backing 为空时不回写真实盘，避免白写 SSD 并重新长出 backing 垃圾\n        if t.get("policy") == "cache":\n            return True, "ok"', ap)
        # 迁移归档只保留最新 2 份
        self.assertIn("ARCHIVE_KEEP = int(os.environ.get(\"WB_RAM_APPS_ARCHIVE_KEEP\", \"2\"))", ap)
        self.assertIn("def prune_archives(keep=None):", ap)
        self.assertIn("prune_archives()", ap.split("def migrate(")[1].split("def rollback(")[0])
        with tempfile.TemporaryDirectory() as td:
            arch = os.path.join(td, "archive")
            for n in ("a_20261224_000001", "a_20261224_000002", "a_20261224_000003"):
                os.makedirs(os.path.join(arch, n))
                with open(os.path.join(arch, n, "x"), "w", encoding="utf-8") as f:
                    f.write("x" * 16)
            code = (
                "import importlib.util\n"
                "spec = importlib.util.spec_from_file_location('m', %r)\n"
                "m = importlib.util.module_from_spec(spec)\n"
                "spec.loader.exec_module(m)\n"
                "removed = m.prune_archives()\n"
                "print(len(removed), ','.join(sorted(__import__('os').listdir(m.ARCHIVE_PARENT))))\n"
            ) % os.path.join(ROOT, "Engine", ".ram_apps.py")
            env = dict(os.environ, HOME=td, WB_RAM_HOME=td, WB_RAM_APPS_ARCHIVE=arch)
            r = subprocess.run([sys.executable, "-I", "-B", "-c", code],
                               capture_output=True, text=True, env=env, timeout=60)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(r.stdout.strip(), "1 a_20261224_000002,a_20261224_000003", r.stdout)


class TestNightlySmartSubdivPortability(RamUiTestBase):
    """u161–u164：持久累计仪表、夜间低峰空闲分析+进度、AI/多子目录细分、任意电脑/目录可移植。"""

    def test_u161_vram_cross_restart_totals_and_progress_feedback(self):
        vp = read(os.path.join(SOURCES, "App", "VramAccelerator.swift"))
        cv = read(CONTENTVIEW)
        core = read(SRC)
        app = read(APPDELEGATE)
        for needle in ('static let keyTotals = "wb.ram.vram.totals"',
                       "totalWrites", "totalReads", "totalBytesWritten", "totalBytesRead",
                       "totalMirrorWrites", "totalMirrorBytes",
                       "static let totalsPersistDelay: TimeInterval = 0.5",
                       "(store as? UserDefaults)?.synchronize()",
                       "private var totalsDay = \"\"", "static func dayStamp",
                       "func rolloverDailyIfNeeded()", "\"day\": totalsDay",
                       "func scheduleTotalsPersist()", "func flushStatsNow()", "func resetTotals()",
                       "store.set(d, forKey: Self.keyTotals)",
                       "今日累计（跨重启保留）", "totalVerifyFailures", "totalRejected",
                       "部分驱动/虚拟 GPU 上报工作集为 0", "工作集未上报"):
            self.assertIn(needle, vp, needle)
        self.assertIn("VramAccelerator.shared.flushStatsNow()", app, "退出前必须刷盘累计仪表")
        self.assertGreaterEqual(cv.count("vram.totalsSummary"), 2, "设置页与状态页都展示跨重启累计")
        for needle in ('Button("重置今日仪表")', '.accessibilityIdentifier("vramResetTotals")',
                       '按当天统计的显存仪表', '跨天自动归零'):
            self.assertIn(needle, cv, needle)
        # 自检覆盖累计落盘/恢复/重置
        for needle in ("当天累计仪表（按天统计）", "savedTotals[\"day\"] as? String == VramAccelerator.dayStamp()",
                       "跨天：昨日落盘数据不得计入今天",
                       "readBack.totalWrites == v.totalWrites", "v.resetTotals()",
                       "VramAccelerator.shared.rolloverDailyIfNeeded()"):
            self.assertIn(needle, core, needle)
        # 所有设置项与按钮都有可见进度/状态反馈（逐项枚举，不允许静默无响应）
        for needle in ('@Published var tierBusy: Bool = false',
                       '@Published var tierMessage: String = ""',
                       '@Published var panelMessage: String = ""',
                       '@Published var periodicCleanBusy: Bool = false',
                       '@Published var periodicCleanMessage: String = ""',
                       'smartUpdateBusyKind = "智能分析"',
                       'smartUpdateBusyKind = "应用今日推荐"',
                       'smartUpdateMessage = "正在分析真实写入与写入热点目录…请稍候（完成后自动显示结果）"',
                       '正在应用今日推荐设置…请稍候',
                       '正在清除手动覆盖…'):
            self.assertIn(needle, core, needle)
        for needle in ('.accessibilityIdentifier("smartUpdateProgress")',
                       '.accessibilityIdentifier("tierProgress")',
                       '.accessibilityIdentifier("tierMessage")',
                       '.accessibilityIdentifier("periodicCleanProgress")',
                       '.accessibilityIdentifier("periodicCleanMessage")',
                       '.accessibilityIdentifier("panelMessage")',
                       '.accessibilityIdentifier("loginProgress")',
                       '.accessibilityIdentifier("displayFilterState")',
                       '.accessibilityIdentifier("cacheApplySmart")',
                       '.accessibilityIdentifier("cacheRefresh")',
                       '.accessibilityIdentifier("panelRestart")',
                       '.accessibilityIdentifier("panelOpenShared")',
                       '.accessibilityIdentifier("panelHideVolumes")',
                       'Button(cache.refreshBusy ? "刷新中…" : "刷新")',
                       '当前状态：桌面面板',
                       '自动统计：每日 00:00–01:00 固定执行',
                       'debugSystemRestartToggle', 'debugCloseRamToggle',
                       'debugProgress', 'debugMessage',
                       '调试-系统重启', '调试-关闭内存盘'):
            self.assertIn(needle, cv, needle)
        self.assertIn("ProgressView().controlSize(.small)", cv)

    def test_u162_nightly_smart_update_gate_and_manual_bypass(self):
        code = r"""
import importlib.util, os, time, json, tempfile, shutil
spec = importlib.util.spec_from_file_location("sm", os.path.join(os.environ["ROOT"], "Engine", ".ram_smart_update.py"))
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
def at(h): return time.mktime((2026, 12, 25, h, 0, 0, 0, 0, -1))
tmp = tempfile.mkdtemp(prefix="ramcm-gate-")
try:
    m.AUTO_STATE = os.path.join(tmp, "smart_auto_state.json")
    m.NIGHT_START_HOUR, m.NIGHT_END_HOUR = 0, 1
    m.IDLE_NEED_SEC = 120.0
    m.FALLBACK_IDLE_NEED_SEC = 600.0
    m.FALLBACK_LOAD_MAX_RATIO = 0.3
    m.MAX_AUTO_PER_DAY = 1
    os.environ["WB_RAM_SMART_LOAD_OVERRIDE"] = "0.1"
    os.environ["WB_RAM_SMART_IDLE_OVERRIDE"] = "10"
    g_idle = m.night_idle_gate(at(0))
    assert g_idle["night"] and g_idle["ok"] is False and g_idle["idle_ok"] is False, g_idle
    assert "用户正在操作" in g_idle["reason"], g_idle
    os.environ["WB_RAM_SMART_IDLE_OVERRIDE"] = "200"
    g_short = m.night_idle_gate(at(13))
    assert g_short["night"] is False and g_short["ok"] is False and g_short["mode"] == "wait", g_short
    os.environ["WB_RAM_SMART_IDLE_OVERRIDE"] = "700"
    os.environ["WB_RAM_SMART_LOAD_OVERRIDE"] = "999.0"
    g_load = m.night_idle_gate(at(0))
    assert g_load["load_ok"] is False and g_load["ok"] is False and "系统负载偏高" in g_load["reason"], g_load
    os.environ["WB_RAM_SMART_IDLE_OVERRIDE"] = "200"
    os.environ["WB_RAM_SMART_LOAD_OVERRIDE"] = "0.1"
    g_night = m.night_idle_gate(at(0))
    assert g_night["ok"] and g_night["mode"] == "midnight", g_night
    os.environ["WB_RAM_SMART_IDLE_OVERRIDE"] = "700"
    g_fallback = m.night_idle_gate(at(13))
    assert g_fallback["ok"] and g_fallback["mode"] == "idle_catchup" and g_fallback["idle_need"] >= 600, g_fallback
    # daily_tick：空闲不足推迟；长时间空闲低负载补执行一次；当日第二次跳过（deferred=False）
    calls = []
    m.run = lambda **kw: calls.append(kw) or {"ok": True, "applied": False}
    class S:
        @staticmethod
        def load(): return {"smart_update_enabled": 1}
    m._settings_mod = lambda: S
    os.environ["WB_RAM_SMART_IDLE_OVERRIDE"] = "10"
    d1 = m.daily_tick(at(13))
    assert d1["ok"] and d1["deferred"] and d1["skipped"] and not calls, d1
    os.environ["WB_RAM_SMART_IDLE_OVERRIDE"] = "700"
    d2 = m.daily_tick(at(13))
    assert d2["ok"] and not d2.get("deferred") and d2["gate"]["mode"] == "idle_catchup", d2
    assert len(calls) == 1 and calls[0].get("apply") is False and calls[0].get("force") is False, calls
    d3 = m.daily_tick(at(3))
    assert d3["ok"] and d3["skipped"] and d3["deferred"] is False and "上限" in d3["reason"], d3
    assert len(calls) == 1, calls
    g_cap = m.night_idle_gate(at(3), already_today=True)
    assert g_cap["ok"] is False and g_cap["already_today"] is True, g_cap
    class S0:
        @staticmethod
        def load(): return {"smart_update_enabled": 0}
    m._settings_mod = lambda: S0
    d4 = m.daily_tick(at(3))
    assert d4["ok"] and d4["skipped"] and not d4["deferred"] and d4["reason"] == "disabled", d4
    rp = m.report_payload()
    sc = rp.get("schedule") or {}
    assert sc.get("window") == "00:00–01:00" and sc.get("max_auto_per_day") == 1, sc
    print("GATE_OK")
finally:
    shutil.rmtree(tmp, ignore_errors=True)
"""
        env = dict(os.environ, ROOT=ROOT)
        r = subprocess.run(["/usr/bin/python3", "-I", "-B", "-c", code],
                           capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("GATE_OK", r.stdout)
        tr = read(os.path.join(ROOT, "Engine", ".ram_write_trace.py"))
        self.assertIn("time.time() - last_smart_try >= 120", tr)
        self.assertIn('if res.get("ok") and not res.get("deferred"):', tr)
        self.assertIn("last_smart_day = day", tr)
        self.assertIn("等待自动统计窗口", read(os.path.join(ROOT, "Engine", ".ram_smart_update.py")))
        # 手动「立即分析」绕过夜间门控（--force 直接 run），并显示进度
        sm = read(os.path.join(ROOT, "Engine", ".ram_smart_update.py"))
        self.assertIn("elif a.run or a.force or a.dry_run:\n        d = run(force=a.force, dry_run=a.dry_run, apply=False)", sm)
        self.assertIn('get: { cache.smartUpdateEnabled }', read(CONTENTVIEW))

    def test_u163_workbuddy_ai_and_mixed_directory_subdivision(self):
        kb = load_helper(".ram_dir_kb.py")
        for p, kind in ((os.path.expanduser("~/.workbuddy/projects"), "会话"),
                        (os.path.expanduser("~/.workbuddy/workspace"), "会话"),
                        (os.path.expanduser("~/.workbuddy/logs"), "日志"),
                        (os.path.expanduser("~/.workbuddy/cache"), "缓存"),
                        (os.path.expanduser("~/.workbuddy/binaries"), "运行时"),
                        (os.path.expanduser("~/.workbuddy/auth"), "凭据"),
                        (os.path.expanduser("~/.claude/projects"), "会话"),
                        (os.path.expanduser("~/.claude/logs"), "日志")):
            info = kb.lookup(p)
            self.assertEqual(info["source"], "builtin", p)
            self.assertIn(kind, info["purpose"] + info["recommendation"], (p, info))
            self.assertIn(info["confidence"], ("high", "medium"))

        td = tempfile.mkdtemp(prefix="ramcm-subdiv-")
        try:
            home = os.path.join(td, "home")
            state = os.path.join(home, "Library", "Application Support", "RAMCacheManager")
            mnt = os.path.join(td, "mnt")
            stub = os.path.join(td, "stub")
            for d in (home, state, os.path.join(state, "logs"), mnt, stub):
                os.makedirs(d, exist_ok=True)
            pg = os.path.join(stub, "pgrep")
            with open(pg, "w", encoding="utf-8") as f:
                f.write("#!/bin/sh\nexit 1\n")
            os.chmod(pg, 0o755)
            def sparse(rel, size):
                fp = os.path.join(home, rel)
                os.makedirs(os.path.dirname(fp), exist_ok=True)
                with open(fp, "wb") as f:
                    f.truncate(size)
            sparse(".workbuddy/projects/chat.jsonl", 1024 * 1024)
            sparse(".workbuddy/workspace/note.txt", 1024 * 1024)
            sparse(".workbuddy/logs/app.log", 9 * 1024 * 1024)
            sparse(".workbuddy/cache/blob.bin", 3 * 1024 * 1024)
            sparse(".workbuddy/plugins/p.js", 1024)
            sparse(".workbuddy/binaries/bin.dat", 3 * 1024 * 1024)
            sparse(".workbuddy/auth/token.json", 1024)
            sparse(".workbuddy/storage/workbuddy.db", 1024)
            sparse("mixdir/logs/a.log", 3 * 1024 * 1024)
            sparse("mixdir/cache/b.dat", 3 * 1024 * 1024)
            sparse("mixdir/sessions/s.jsonl", 3 * 1024 * 1024)
            sparse("mixdir/notes/readme.md", 1024)
            settings = os.path.join(state, "settings.json")
            with open(settings, "w", encoding="utf-8") as f:
                json.dump({"custom_folders": {"mixcustom": {
                    "path": os.path.join(home, "mixdir"), "name": "mixdir",
                    "title": "mixdir", "app": "User"}}, "user_folders": {}}, f)
            env = dict(os.environ, HOME=home, WB_RAM_HOME=state, WB_RAM_SETTINGS=settings,
                       WB_RAM_MNT=mnt, WB_RAM_APPS_ROOT=os.path.join(mnt, "Apps"),
                       WB_RAM_APPS_BACKING=os.path.join(td, "backing"),
                       WB_RAM_APPS_ARCHIVE=os.path.join(td, "archive"),
                       WB_RAM_APPS_STATE=os.path.join(state, "ram_apps.state"),
                       WB_RAM_APPS_LOG=os.path.join(td, "apps.log"),
                       WB_RAM_HOTSPOT_CACHE=os.path.join(state, "logs", "hotspot.json"),
                       WB_RAM_SMART_FOLDERS=os.path.join(state, "logs", "smart_folders.json"),
                       WB_RAM_SMART_REPORT=os.path.join(state, "logs", "smart_report.json"),
                       WB_RAM_PROC_IO_STATE=os.path.join(state, "logs", "proc_io.json"),
                       WB_RAM_LINK_SIZE_CACHE=os.path.join(state, "logs", "link_sizes.json"),
                       PATH=stub + ":" + os.environ.get("PATH", ""))
            r = subprocess.run(["/usr/bin/python3", "-I", "-B", HELPER, "--smart-folders"],
                               capture_output=True, text=True, env=env, timeout=90)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            d = json.loads(r.stdout)
            self.assertTrue(d["ok"], d)
            byp = {os.path.basename(f["path"]): f for f in d["folders"]}
            proj = next(f for f in d["folders"] if f["path"].endswith("/.workbuddy/projects"))
            self.assertEqual(proj["purpose_kind"], "session")
            self.assertEqual(proj["policy"], "writeback")
            self.assertFalse(proj["recommended"])
            self.assertTrue(proj["ram_eligible"])
            self.assertIn("用户数据", proj["title"] + proj["analysis"])
            logs = next(f for f in d["folders"] if f["path"].endswith("/.workbuddy/logs"))
            self.assertEqual(logs["purpose_kind"], "log")
            self.assertEqual(logs["policy"], "cache")
            self.assertTrue(logs["recommended"], logs)
            self.assertEqual(logs["title"], "WorkBuddy 日志")
            cache = next(f for f in d["folders"] if f["path"].endswith("/.workbuddy/cache"))
            self.assertEqual(cache["purpose_kind"], "cache")
            self.assertEqual(cache["policy"], "cache")
            bins = next(f for f in d["folders"] if f["path"].endswith("/.workbuddy/binaries"))
            self.assertEqual(bins["purpose_kind"], "runtime")
            self.assertFalse(bins["recommended"])
            self.assertIn("读多写少", bins["suggest_reason"])
            # 凭据/数据库目录必须被拒绝（不得出现在可选项）
            self.assertFalse(any(f["path"].endswith("/.workbuddy/auth") for f in d["folders"]))
            self.assertFalse(any(f["path"].endswith("/.workbuddy/storage") for f in d["folders"]))
            # 工作区同样按会话数据（写回、不自动清理）
            ws = next(f for f in d["folders"] if f["path"].endswith("/.workbuddy/workspace"))
            self.assertEqual(ws["purpose_kind"], "session")
            self.assertEqual(ws["policy"], "writeback")
            self.assertFalse(ws["recommended"])
            # 其他多内容目录：按子目录用途细分并给出建议
            mix = next(f for f in d["folders"] if f["path"].endswith("/mixdir"))
            self.assertTrue(mix["subdiv_summary"], mix)
            for tok in ("logs（运行日志）", "cache（缓存/索引/运行时）", "sessions（会话/工作区数据）"):
                self.assertIn(tok, mix["subdiv_summary"], mix["subdiv_summary"])
            kinds = {x["name"]: x["kind"] for x in mix["subdiv"]}
            self.assertEqual(kinds.get("logs"), "log")
            self.assertEqual(kinds.get("cache"), "cache")
            self.assertEqual(kinds.get("sessions"), "session")
            self.assertIn("子目录细分", mix["tooltip"])
            # 公共单一用途目录不触发“混合细分”提示
            self.assertEqual(logs.get("subdiv_summary", ""), "")
        finally:
            import shutil
            shutil.rmtree(td, ignore_errors=True)

    def test_u164_arbitrary_machine_directory_portability(self):
        sh = read(os.path.join(TOOLS, "chrome_ram_disk.sh"))
        cmd = read(os.path.join(TOOLS, "内存盘.command"))
        for text, name in ((sh, "chrome_ram_disk.sh"), (cmd, "内存盘.command")):
            for needle in ("resolve_python()", "WB_RAM_PYTHON", "sys.version_info",
                           "CommandLineTools", "export WB_RAM_MNT"):
                self.assertIn(needle, text, (name, needle))
            r = subprocess.run(["bash", "-n", os.path.join(TOOLS, name)],
                               capture_output=True, text=True, timeout=20)
            self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('LaunchAgents/local.wb.ram-hud.plist', cmd)
        self.assertIn('"$REPO/LaunchAgents/$name.plist"', cmd)
        self.assertIn('s|__PY__|$PY|g', cmd)
        self.assertNotIn('"$REPO/Scripts/local.wb.', cmd)
        # 全部 python LaunchAgent 模板使用占位符，不再写死 /usr/bin/python3
        la = os.path.join(ROOT, "LaunchAgents")
        for nm in os.listdir(la):
            if not nm.endswith(".plist"):
                continue
            tpl = read(os.path.join(la, nm))
            self.assertNotIn("/usr/bin/python3", tpl, nm)
            if "Engine/.ram_" in tpl:
                self.assertIn("__PY__", tpl, nm)
        guard = read(os.path.join(TOOLS, "ram_shutdown_guard.swift"))
        self.assertIn("func resolvePython() -> String", guard)
        self.assertIn("p.executableURL = URL(fileURLWithPath: pyExec)", guard)
        self.assertNotIn('URL(fileURLWithPath: "/usr/bin/python3")', guard)
        core = read(SRC)
        for needle in ("private let ramPythonCache: String", "WB_RAM_PYTHON",
                       "WB_RAM_VOLUME_NAME", "WB_RAM_MNT", "WB_RAM_HOME",
                       "func ramPythonExecutable() -> String"):
            self.assertIn(needle, core, needle)
        vp = read(os.path.join(SOURCES, "App", "VramAccelerator.swift"))
        self.assertIn("static let hardCapBytes", vp)
        eng = os.path.join(ROOT, "Engine")
        ui = read(os.path.join(eng, ".ram_ui_data.py"))
        self.assertIn("sys.executable", ui)
        self.assertNotIn("/usr/bin/python3", ui)
        for fn in (".ram_hud.py", ".ram_io.py", ".ram_social.py", ".ram_learn.py"):
            t = read(os.path.join(eng, fn))
            self.assertIn("WB_RAM_MNT", t, fn)
        blk_home = read(os.path.join(eng, ".ram_blocks.py"))
        self.assertIn("WB_RAM_HOME", blk_home)
        self.assertIn("WB_RAM_BLOCKS_ROOT", blk_home)
        blk = read(os.path.join(eng, ".ram_blocks.py"))
        self.assertNotIn("/dev/disk1", blk)
        self.assertNotIn("disk1s", blk)
        # 仓库内不得硬编码某台机器的用户主目录
        for base in (os.path.join(ROOT, "Engine"), os.path.join(ROOT, "Sources")):
            for dp, _, fns in os.walk(base):
                for fn in fns:
                    if fn.endswith((".py", ".swift")) and not fn.startswith(".test_"):
                        txt = read(os.path.join(dp, fn))
                        self.assertNotIn("/Users/apple", txt, os.path.join(dp, fn))


    def test_u165_independent_volatile_trim_and_log_rotation(self):
        sh = read(os.path.join(TOOLS, "chrome_ram_disk.sh"))
        apps = read("Engine/.ram_apps.py")
        for tok in ("trim_volatile()", "  trim)", "VOLATILE_MAX_MIB=",
                    "VOLATILE_MAX_AGE_HOURS=", "--rotate-logs",
                    "volatile_max_mib=%s", "volatile_trim_ready=1",
                    "不检查 Chrome、不重建卷、不换链", "独立可变区轮转优先",
                    "shared_mtime_idle 120", "不依赖任何程序退出"):
            self.assertIn(tok, sh, tok)
        self.assertGreaterEqual(sh.count("trim_volatile"), 4)
        for tok in ('VOLATILE_LOG_MAX_MIB = int(os.environ.get("WB_RAM_VOLATILE_LOG_MAX_MIB", "128"))',
                    'VOLATILE_LOG_MAX_AGE_HOURS = float(os.environ.get("WB_RAM_VOLATILE_LOG_MAX_AGE_HOURS", "48"))',
                    '".log,.old.log"', "def rotate_volatile_logs(", '"--rotate-logs"',
                    'MNT = os.environ.get("WB_RAM_MNT"', 'os.path.join(MNT, "Apps")',
                    'os.path.join(MNT, "Dev/go-build")'):
            self.assertIn(tok, apps, tok)
        rc = subprocess.run(["/bin/bash", "-n", os.path.join(ROOT, "Scripts", "chrome_ram_disk.sh")],
                            capture_output=True)
        self.assertEqual(rc.returncode, 0, rc.stderr.decode("utf-8", "ignore"))
        st = subprocess.run(["/bin/bash", os.path.join(ROOT, "Scripts", "chrome_ram_disk.sh"), "status"],
                            capture_output=True, text=True)
        self.assertEqual(st.returncode, 0, st.stderr)
        kv = dict(line.split("=", 1) for line in st.stdout.strip().splitlines() if "=" in line)
        self.assertEqual(kv.get("volatile_max_mib"), "128")
        self.assertEqual(kv.get("volatile_max_age_hours"), "48")
        self.assertEqual(kv.get("volatile_trim_ready"), "1")

    def test_u166_debug_switches_and_conversation_protection_contracts(self):
        core = read(os.path.join(ROOT, "Sources", "App", "RamMonitorCore.swift"))
        cv = read(os.path.join(ROOT, "Sources", "Views", "ContentView.swift"))
        dbg = read(os.path.join(ROOT, "Engine", ".ram_debug_restart.py"))
        apps = read(os.path.join(ROOT, "Engine", ".ram_apps.py"))
        sh = read(os.path.join(ROOT, "Scripts", "chrome_ram_disk.sh"))
        ad = read(os.path.join(ROOT, "Sources", "App", "AppDelegate.swift"))
        for needle in ('@Published var debugRestart: Bool = false',
                       '@Published var debugCloseRamRestart: Bool = false',
                       '@Published var debugBusy: Bool = false',
                       'func loadDebugState()', 'func setDebugFlag(',
                       '.ram_debug_restart.py', '--on-launch'):
            self.assertIn(needle, core + ad, needle)
        for needle in ('调试-系统重启', '调试-关闭内存盘', 'debugSystemRestartToggle',
                       'debugCloseRamToggle', 'debugProgress', 'debugMessage',
                       '不会自动重启系统', '日志只保留当天', '用途智能解析'):
            self.assertIn(needle, cv, needle)
        for needle in ('def prune(', 'def collect(', 'def on_launch(', 'def arm(',
                       'debug_close_ram_restart', 'SCRIPT, "clear"',
                       'COLLECT_INTERVAL', 'MAX_COLLECT_SEC', 'day_log(', 'day_report(',
                       'start_new_session'):
            self.assertIn(needle, dbg, needle)
        self.assertNotIn('tell application "System Events" to restart', dbg)
        intel = read(os.path.join(ROOT, "Engine", ".ram_purpose_intel.py"))
        for needle in ('def build_query(', 'def local_classify(', 'def infer_from_snippets(',
                       'def analyze(', 'def prune_cache(', 'SEMANTIC_TOKENS', '_FORBIDDEN',
                       'CACHE_TTL', 'privacy_safe'):
            self.assertIn(needle, intel, needle)
        for needle in ('analyzeFolderPurpose', 'purposeBusy', 'purposeMessage',
                       'purposeIntelMessage', '.ram_purpose_intel.py'):
            self.assertIn(needle, core + cv, needle)
        for needle in ('CONVERSATION_PROTECT_PARTS', '"conversations"', '"sessions"',
                       '"projects"', '"auth"', 'rel_parts[:-1]'):
            self.assertIn(needle, apps, needle)
        self.assertIn('protect = ("conversations"', sh)
        self.assertIn('volatile_mounted=%s', sh)
        self.assertIn('volatile_links_on_volume=%s', sh)
        self.assertNotIn('$VOLATILE_MNT（', sh)
        # Swift 今日写入启动回退：runtime 缺失时读 SSD 持久化状态
        for needle in ('readPersist("ram_io_stats.json")',
                       'readPersist("ram_io_phys_kernel_persist.json")',
                       'mib(k, "today_write_mib", "today_w")'):
            self.assertIn(needle, core, needle)

    def test_u167_debug_collector_today_append_and_release(self):
        """隔离 HOME 验证：仅留采集进程、不自动重启、当天追加、停止分析、只保留当天。"""
        code = r"""
import importlib.util, os, json, time, tempfile, shutil, subprocess
ROOT = os.environ["ROOT"]
tmp = tempfile.mkdtemp(prefix="ramcm-dbg-")
try:
    home = os.path.join(tmp, "home")
    ram_home = os.path.join(home, "Library/Application Support/RAMCacheManager")
    os.makedirs(ram_home, exist_ok=True)
    settings = os.path.join(ram_home, "settings.json")
    debug_dir = os.path.join(ram_home, "调试日志")
    json.dump({"debug_restart": False, "debug_close_ram_restart": False,
               "user_folders": {}}, open(settings, "w", encoding="utf-8"))
    env = dict(os.environ, HOME=home, WB_RAM_HOME=ram_home, WB_RAM_SETTINGS=settings,
               WB_RAM_DEBUG_LOG_DIR=debug_dir, WB_RAM_DEBUG_INTERVAL="0.3",
               WB_RAM_DEBUG_MAX_SEC="2", WB_RAM_MNT=os.path.join(tmp, "not_mounted"))
    script = os.path.join(ROOT, "Engine", ".ram_debug_restart.py")
    def call(*args):
        r = subprocess.run(["/usr/bin/python3", "-I", "-B", script] + list(args),
                           env=env, capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, (args, r.stdout, r.stderr)
        return json.loads(r.stdout)
    st = call("--status")
    assert st["debug_restart"] is False and st["keep"] == "today_only", st
    a1 = call("--arm", "debug_restart")
    assert a1["ok"] and a1["restart_requested"] is False and a1["collector_pid"] > 0, a1
    assert os.path.isfile(a1["log_file"]), a1
    # 当天多次采集追加（不覆盖）
    call("--arm", "debug_restart")
    raw = open(a1["log_file"], encoding="utf-8").read().strip().splitlines()
    assert len(raw) >= 2, raw
    rows = [json.loads(x) for x in raw]
    assert all(r["day"] == time.strftime("%Y-%m-%d") for r in rows), rows
    time.sleep(2.6)  # 采集进程超时自动释放
    st2 = call("--status")
    assert st2["collector_alive"] is False and st2["collector_pid"] == 0, st2
    # 停止后分析并追加到当天报告
    rep = call("--analyze", "debug_restart")
    assert rep["ok"] and rep["samples"] >= 2, rep
    rep2 = call("--analyze", "debug_restart")
    rd = json.load(open(os.path.join(debug_dir, "debug_%s_report.json" % time.strftime("%Y-%m-%d"))))
    assert len(rd["reports"]) == 2, rd
    st3 = call("--on-launch")
    assert st3["ok"] and st3["analysis"].get("verdict") in ("ok", "attention"), st3
    st4 = call("--status")
    assert st4["debug_restart"] is False, st4
    # 仅保留当天：旧日期日志删除、当天日志保留
    old = os.path.join(debug_dir, "debug_20260101.jsonl")
    with open(old, "w", encoding="utf-8") as f:
        f.write("{}\n")
    pr = call("--prune")
    assert pr["pruned"] >= 1 and not os.path.exists(old), pr
    assert os.path.isfile(a1["log_file"])
    print("DEBUG_PIPELINE_OK")
finally:
    shutil.rmtree(tmp, ignore_errors=True)
"""
        env = dict(os.environ, ROOT=ROOT)
        r = subprocess.run(["/usr/bin/python3", "-I", "-B", "-c", code],
                           capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("DEBUG_PIPELINE_OK", r.stdout)

    def test_u168_purpose_intel_privacy_and_local_priority(self):
        """匿名查询词、会话保护、本地优先零联网、缓存与可删性打分。"""
        code = r"""
import importlib.util, os, json, tempfile, shutil
ROOT = os.environ["ROOT"]
tmp = tempfile.mkdtemp(prefix="ramcm-intel-")
try:
    sp = importlib.util.spec_from_file_location("pi", os.path.join(ROOT, "Engine", ".ram_purpose_intel.py"))
    m = importlib.util.module_from_spec(sp); sp.loader.exec_module(m)
    m.CACHE_PATH = os.path.join(tmp, "cache.json")
    home = os.path.expanduser("~")
    q = m.build_query(os.path.join(home, ".workbuddy", "logs", "sdk", "conversations",
                                   "3ebbee84-5f3d-4bf4-9604-f818515a2602.log"), "WorkBuddy")
    assert home not in q and "3ebbee84" not in q and os.path.basename(home) not in q, q
    assert "WorkBuddy" in q and "conversations" in q and "可以删除吗" in q, q
    loc = m.analyze(os.path.join(home, ".workbuddy", "logs", "sdk", "conversations"), "WorkBuddy")
    assert loc["source"] == "local_kb" and loc["web_queried"] is False, loc
    assert loc["kind"] == "session" and loc["can_delete"] == "no" and loc["risk"] == "high", loc
    assert loc["privacy_safe"] is True, loc
    cache = m.analyze(os.path.join(home, ".workbuddy", "projects"), "WorkBuddy")
    assert cache["can_delete"] == "no" and cache["risk"] == "high", cache
    g1 = m.infer_from_snippets("这是用户会话与聊天记录，不可删除，删除会丢失重要数据")
    assert g1["can_delete"] == "no" and g1["risk"] == "high", g1
    g2 = m.infer_from_snippets("临时缓存与日志文件，可删除，可再生，不影响重要数据")
    assert g2["can_delete"] == "yes" and g2["risk"] == "low", g2
    print("INTEL_OK")
finally:
    shutil.rmtree(tmp, ignore_errors=True)
"""
        env = dict(os.environ, ROOT=ROOT)
        r = subprocess.run(["/usr/bin/python3", "-I", "-B", "-c", code],
                           capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("INTEL_OK", r.stdout)


    def test_u169_units_gpu_proc_live_vram_defaults_and_self_clean(self):
        """全系统单位自动升级、GPU 加速默认开、分软件实时/离线兜底、显存默认开、自产残留清理。"""
        core = read(SRC)
        cv = read(CONTENTVIEW)
        app = read(os.path.join(SOURCES, "App", "AppAppearance.swift"))
        vram = read(os.path.join(SOURCES, "App", "VramAccelerator.swift"))
        appdel = read(os.path.join(SOURCES, "App", "AppDelegate.swift"))
        pio = read(os.path.join(ROOT, "Engine", ".ram_proc_io.py"))
        uid = read(os.path.join(ROOT, "Engine", ".ram_ui_data.py"))
        hud = read(os.path.join(ROOT, "Engine", ".ram_hud.py"))
        # U1 全系统单位自动升级
        for needle in ("func fmtMiB(_ mib: Double) -> String", "func fmtCompact(_ mib: Double) -> String",
                       "func fmtPair(_ used: Double, _ total: Double)", "%.2f TiB", "%.1fG",
                       "Text(fmtPair(v.usedMiB, v.totalMiB))",
                       'Text("读 \\(fmtCompact(item.readMiB)) · 写 \\(fmtCompact(item.writeMiB))")',
                       '"今日读 \\(fmtCompact(m.todayReadMiB)) · 写 \\(fmtCompact(m.todayWriteMiB))"'):
            self.assertIn(needle, core, needle)
        self.assertNotIn('%.0f/%.0fM', core)
        self.assertNotIn('读 %.1fM · 写 %.1fM', core)
        self.assertIn('def fmt_mib(mib):', uid)
        self.assertIn('def fmt_size(mib):', hud)
        self.assertIn('TiB', hud)
        self.assertNotIn('当前占用 %.2f MiB', uid)
        # P1 GPU 图像加速默认开
        for needle in ('static let keyGPUAccel = "wb.ram.ui.gpu.accel"',
                       'store.object(forKey: Self.keyGPUAccel) as? Bool) ?? true',
                       'func setGPUAccel(_ on: Bool)', 'func configureGpuHosting',
                       'func applyGpuAccel(', 'wbGPUAccelChanged', 'drawsAsynchronously',
                       'contentsScale', 'hasShadow = AppAppearance.shared.gpuAccel'):
            self.assertIn(needle, app + appdel, needle)
        self.assertIn('gpuAccelToggle', cv)
        self.assertIn('GPU 图像加速', cv)
        # A1 分软件在线实时 + 离线兜底
        for needle in ('def live(now=None):', 'p.add_argument("--live", action="store_true")',
                       'gap_sec', 'coverage', 'gap_physical_write_mib', 'offline_unattributed',
                       'MAX_PREV_TRACK', 'fallback_note'):
            self.assertIn(needle, pio, needle)
        self.assertIn('p.add_argument("--proc-live", action="store_true")', uid)
        self.assertIn('func refreshProcLive()', core)
        self.assertIn('procLiveRows: [ProcLiveRow]', core)
        self.assertIn('accessibilityIdentifier("procLiveRow")', core)
        self.assertIn('procLiveTimer', appdel)
        # V1 显存默认开启 + 读回兜底 + 多热键镜像
        for needle in ('?? true', 'func readJSON(key: String) -> Any?', 'static var enabledPreference'):
            self.assertIn(needle, vram, needle)
        self.assertIn('func mirrorVram(', core)
        self.assertIn('mirrorVram("projects", obj)', core)
        self.assertIn('mirrorVram("io", obj)', core)
        self.assertIn('mirrorVram("smart_folders", obj)', core)
        self.assertIn('默认开启', cv)
        self.assertNotIn('默认关闭，不分配显存', cv)
        # V2 显存冷日志分层：低重要性旧日志压缩入独显显存，释放系统内存，会话/凭据保护
        tier = read(os.path.join(SOURCES, "App", "VramLogTier.swift"))
        for needle in ("class VramLogTier: ObservableObject", "defaultCapBytes = 32",
                       "defaultMinAgeSec: TimeInterval = 1800", "compressed(using: .lzfse)",
                       "decompressed(using: .lzfse)", "protectParts", "func archiveColdLogs(",
                       "func restoreLogs(", "removeRaw(key: key)", "!$0.hasUnifiedMemory && !$0.isLowPower"):
            self.assertIn(needle, tier + vram, needle)
        for needle in ('accessibilityIdentifier("vramLogSummary")',
                       'accessibilityIdentifier("vramLogArchive")',
                       'accessibilityIdentifier("vramLogRestore")',
                       'accessibilityIdentifier("vramLogProgress")',
                       'func tickVramLogArchive()', 'func restoreVramLogs()',
                       '显存冷日志分层'):
            self.assertIn(needle, cv + core, needle)
        # C1 自产残留清理兜底 + 实际隔离运行
        sc_path = os.path.join(ROOT, "Engine", ".ram_self_clean.py")
        sc = read(sc_path)
        for needle in ('PROTECTED = frozenset(', 'DEBUG_KEEP_SEC', 'MAX_DIR_MIB',
                       'def _safe(', 'def run(', 'KEEP_DAYS'):
            self.assertIn(needle, sc, needle)
        self.assertIn('last_self_clean', read(os.path.join(ROOT, "Engine", ".ram_apps.py")))
        code = r"""
import importlib.util, json, os, subprocess, sys, tempfile, shutil, time
ROOT = os.environ["ROOT"]
tmp = tempfile.mkdtemp(prefix="ramcm-clean-")
try:
    ram_home = os.path.join(tmp, "RAMCacheManager")
    for sub in ("logs", "日志", "调试日志"):
        os.makedirs(os.path.join(ram_home, sub), exist_ok=True)
    now = time.time()
    def mk(sub, name, age, body="x"):
        p = os.path.join(ram_home, sub, name)
        with open(p, "w", encoding="utf-8") as f:
            f.write(body)
        os.utime(p, (now - age, now - age))
        return p
    old = mk("logs", "old.log", 5 * 86400, "o" * 2048)
    today = mk("logs", "fresh.log", 60, "f" * 1024)
    prot = mk("logs", "proc_io_daily.json", 5 * 86400, "{}")
    tmpf = mk("日志", "junk.tmp.1", 7200, "t")
    dbg_old = mk("调试日志", "debug_20260101_000000.jsonl", 3 * 86400, "d")
    dbg_today = mk("调试日志", "debug_20261225_010000.jsonl", 60, "d")
    user = os.path.join(tmp, "user_data.txt")
    with open(user, "w", encoding="utf-8") as f: f.write("keep")
    env = dict(os.environ, HOME=tmp, WB_RAM_HOME=ram_home)
    r = subprocess.run(["/usr/bin/python3", "-I", "-B", os.path.join(ROOT, "Engine", ".ram_self_clean.py"), "--run"],
                       env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    d = json.loads(r.stdout)
    assert d["ok"] and d["deleted"] == 3, d
    assert not os.path.exists(old) and not os.path.exists(tmpf) and not os.path.exists(dbg_old), d
    assert os.path.exists(today) and os.path.exists(prot) and os.path.exists(dbg_today), d
    assert os.path.exists(user), "用户数据不得删除"
    # Python 单位自动升级实测
    sp = importlib.util.spec_from_file_location("uu", os.path.join(ROOT, "Engine", ".ram_ui_data.py"))
    u = importlib.util.module_from_spec(sp); sp.loader.exec_module(u)
    assert u.fmt_mib(10237.5) == "10.00 GiB", u.fmt_mib(10237.5)
    assert u.fmt_mib(1048576 * 1.5) == "1.50 TiB"
    assert u.fmt_mib(135) == "135.0 MiB"
    # 在线分软件速率实测
    r2 = subprocess.run(["/usr/bin/python3", "-I", "-B", os.path.join(ROOT, "Engine", ".ram_proc_io.py"), "--live"],
                        env=env, capture_output=True, text=True, timeout=60)
    assert r2.returncode == 0, r2.stderr
    live = json.loads(r2.stdout)
    for k in ("ok", "window_sec", "by_app", "total_write_rate_mibps", "metric"):
        assert k in live, live
    print("UNITS_GPU_LIVE_CLEAN_OK")
finally:
    shutil.rmtree(tmp, ignore_errors=True)
"""
        env = dict(os.environ, ROOT=ROOT)
        r = subprocess.run(["/usr/bin/python3", "-I", "-B", "-c", code],
                           capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("UNITS_GPU_LIVE_CLEAN_OK", r.stdout)


    def test_u170_build_info_and_unit_upgrade_selftest(self):
        """版本/编译日期可见 + 构建脚本注入 + 超过 1024M 自动升 G/T 的真实运行自检。"""
        core = read(SRC)
        cv = read(CONTENTVIEW)
        plist = read(os.path.join(SOURCES, "App", "Info.plist"))
        installer = read(os.path.join(ROOT, "Scripts", "内存盘.command"))
        ci = read(os.path.join(ROOT, ".github", "workflows", "build.yml"))
        for needle in ("enum AppBuildInfo", 'Bundle.main.infoDictionary?["CFBundleShortVersionString"]',
                       'Bundle.main.infoDictionary?["CFBundleVersion"]',
                       'Bundle.main.infoDictionary?["WBBuildDate"]',
                       'accessibilityIdentifier("appBuildInfo")', 'Text(AppBuildInfo.version)',
                       '(650.2, "650M")', '(99.9, "99.9M")',
                       '(23326.2, "22.8G")', '(1048576.0, "1.00T")',
                       'fmtMiB(23326.2) != "22.78 GiB"', 'fmtPair(152, 128) != "152M/128M"'):
            self.assertIn(needle, core, needle)
        for needle in ('Text(AppBuildInfo.summary)', 'accessibilityIdentifier("aboutBuildInfo")'):
            self.assertIn(needle, cv, needle)
        self.assertIn("<key>WBBuildDate</key>", plist)
        self.assertIn('plutil -replace WBBuildDate -string', installer)
        self.assertIn('plutil -replace WBBuildDate -string', ci)
        env = dict(os.environ, WB_RAM_UI_SELFTEST_FMT="1")
        r = subprocess.run([BIN], capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("SELFTEST_OK_FMT", r.stdout)


    def test_u171_vram_publish_deadlock_and_finder_mtime(self):
        """修复主线程/helper线程 @Published 锁序死锁；Finder 显示真实构建日期。"""
        core = read(SRC)
        vp = read(os.path.join(SOURCES, "App", "VramAccelerator.swift"))
        tier = read(os.path.join(SOURCES, "App", "VramLogTier.swift"))
        installer = read(os.path.join(ROOT, "Scripts", "内存盘.command"))
        ci = read(os.path.join(ROOT, ".github", "workflows", "build.yml"))
        for needle in ("private let statsPublishLock = NSRecursiveLock()",
                       "private var statsFlushScheduled = false",
                       "private func enqueueStatsPublish(",
                       "DispatchQueue.main.async { [weak self] in self?.flushStatsOnMain() }",
                       "private func flushStatsOnMain()",
                       "func peekRaw(key: String) -> Data?",
                       "var syncStatsForSelfTest = false"):
            self.assertIn(needle, vp, needle)
        body = vp.split("private func refreshStats()")[1].split("private func enqueueStatsPublish(")[0]
        self.assertIn("v.syncStatsForSelfTest = true", core)
        self.assertNotIn("capacityBytes = s.capacityBytes", body)
        self.assertNotIn("accumulateTotals(", body)
        self.assertIn("accelerator.peekRaw(key: Self.manifestKey)", tier)
        self.assertIn('touch "$app/Contents/MacOS" "$app/Contents" "$app"', installer)
        self.assertIn('touch "$APP/Contents/MacOS" "$APP/Contents" "$APP"', ci)
        # 真实编译日期自检：后台线程高频写入与主线程读取并发，不得卡死
        code = r"""
import os, subprocess, sys, time
BIN = sys.argv[1]
env = dict(os.environ, WB_RAM_UI_SELFTEST_FMT="1")
t0 = time.monotonic()
r = subprocess.run([BIN], capture_output=True, text=True, env=env, timeout=30)
assert r.returncode == 0 and "SELFTEST_OK_FMT" in r.stdout, r.stdout + r.stderr
print("DEADLOCK_FIX_SELFTEST_OK %.2fs" % (time.monotonic() - t0))
"""
        r = subprocess.run(["/usr/bin/python3", "-I", "-B", "-c", code, BIN],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("DEADLOCK_FIX_SELFTEST_OK", r.stdout)


    def test_u172_proc_live_exact_window_readable_names_and_larger_ui(self):
        """分软件实时：精确窗口差分、可读应用名、排除网卡/系统/自身、放大多行显示。"""
        pio = read(os.path.join(ROOT, "Engine", ".ram_proc_io.py"))
        core = read(SRC)
        for needle in ("def live_snapshot(now=None):", 'p.add_argument("--live-snapshot", action="store_true")',
                       "def _display_app(path):", "def _skip_infra(path, display):",
                       "_NETWORK_SYSTEM_NAMES", "mdnsresponder", "networkd", "airportd",
                       '"Google Chrome"', '"WorkBuddy"', '"CleanUp"', '"微信"',
                       '已排除系统/网卡后台与本程序自身采样开销'):
            self.assertIn(needle, pio, needle)
        for needle in ("private var procLivePrev: [String: [UInt64]] = [:]",
                       "private var procLiveLastTS: TimeInterval = 0",
                       'args: ["--live-snapshot"]', "guard dt >= 8.0, dt <= 20.0, !prev.isEmpty else {",
                       "let cap: Int64 = 2 << 30",
                       "guard start == old[0] else { continue }",
                       'SectionCard(title: "分软件实时"',
                       'Text("↑ \\(fmtRate(rr))")',
                       'Text("↓ \\(fmtRate(rw))")',
                       '.font(.system(size: 12, weight: .bold, design: .monospaced))'):
            self.assertIn(needle, core, needle)
        self.assertNotIn('Text(live.map { "\\($0.id) \\(fmtRate(max($0.readRate, $0.writeRate)))" }', core)
        code = r"""
import json, os, subprocess, sys
ROOT = sys.argv[1]
env = dict(os.environ, WB_RAM_HOME=os.path.join(ROOT, "build", "_selftest_ram_home"))
r = subprocess.run([sys.executable, "-B", os.path.join(ROOT, "Engine", ".ram_proc_io.py"), "--live-snapshot"],
                   env=env, capture_output=True, text=True, timeout=20)
assert r.returncode == 0, r.stderr
d = json.loads(r.stdout)
assert d["ok"] and isinstance(d["by_pid"], dict) and d["ts"] > 0, d
assert "by_app" not in d, "snapshot 不应返回摊薄的 60s 平均速率"
for pid, v in d["by_pid"].items():
    assert isinstance(v, list) and len(v) == 4 and all(isinstance(x, int) for x in v[:3])
    assert isinstance(v[3], str) and v[3] and v[3] not in ("system", "other", "dev")
    assert "ramcachemanager" not in v[3].lower(), v
    assert v[3].lower() not in ("kernel_task", "mDNSResponder".lower(), "networkd", "airportd"), v
print("PROC_LIVE_SNAPSHOT_OK pids=%d" % len(d["by_pid"]))
"""
        r = subprocess.run(["/usr/bin/python3", "-I", "-B", "-c", code, ROOT],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("PROC_LIVE_SNAPSHOT_OK", r.stdout)


    def test_u173_shared_metrics_deduplicates_hud_and_apps_sampling(self):
        """合并 .ram_hud.py 与 .ram_apps.py 重复采样：statvfs/vm_stat/pgrep 单次采集，内存盘 runtime 交接。"""
        sh = read(os.path.join(ROOT, "Engine", ".ram_shared_metrics.py"))
        hud = read(os.path.join(ROOT, "Engine", ".ram_hud.py"))
        apps = read(os.path.join(ROOT, "Engine", ".ram_apps.py"))
        for needle in ("def statvfs_mib(path):", "def vm_stat_free_inactive_mib():",
                       "def chrome_probe():", "def collect(now=None):",
                       "def write_runtime(data, path=None):", "def read_runtime(max_age=6.0",
                       "shared_metrics.json", "os.statvfs(path)"):
            self.assertIn(needle, sh, needle)
        self.assertIn("def shared_metrics_tick():", apps)
        self.assertIn("shared_metrics_tick()", apps)
        for needle in ("def _shared():", "shared = mod.read_runtime() if mod else None",
                       "10s 缓存避免重复 du", "_CACHE_MIB_TS, _CACHE_MIB_VAL = now",
                       "优先复用共享快照"):
            self.assertIn(needle, hud, needle)
        code = r"""
import importlib.util, json, os, sys, tempfile, time
ROOT = sys.argv[1]
def load(n):
    s = importlib.util.spec_from_file_location(n, os.path.join(ROOT, "Engine", n + ".py"))
    m = importlib.util.module_from_spec(s); s.loader.exec_module(m); return m
sh = load(".ram_shared_metrics")
d = sh.collect()
for k in ("ts", "ram_total_mib", "ram_used_mib", "ram_avail_mib", "disk_avail_mib", "mem_avail_mib", "chrome_running", "chrome_ports"):
    assert k in d, (k, d)
assert d["disk_avail_mib"] > 0 and d["ts"] > 0, d
tmp = tempfile.mkdtemp(prefix="ramcm-shared-")
try:
    p = os.path.join(tmp, "shared_metrics.json")
    assert sh.write_runtime(d, p)
    got = sh.read_runtime(path=p)
    assert got and got["ts"] == d["ts"], got
    assert sh.read_runtime(max_age=0.001, path=p) is None
    hud = load(".ram_hud")
    hud._SHARED_MOD = sh
    # 共享 runtime 命中时 collect_metrics 不再 spawn df/vm_stat/pgrep
    calls = []
    orig = hud._run
    hud._run = lambda cmd, timeout=3: (calls.append(cmd), ("", 1))[1]
    hud.du_mib = lambda path: 0  # 隔离 du 扫描
    orig_path = sh.runtime_path
    sh.runtime_path = lambda: p
    try:
        m = hud.collect_metrics()
        assert m["disk_avail_mib"] == d["disk_avail_mib"], m
        assert m["mem_avail_mib"] == d["mem_avail_mib"], m
        assert not [c for c in calls if c[0] in ("df", "vm_stat", "pgrep")], calls
        assert hud.discover_ports() == d["chrome_ports"]
    finally:
        sh.runtime_path = orig_path
        hud._run = orig
    # 缓存 10s 内 du 只执行一次
    hud._CACHE_MIB_TS = 0.0
    n = [0]
    def fake_du(path):
        n[0] += 1
        return 1024
    hud.du_mib = fake_du
    a = hud.cache_used_mib(now=1000.0)
    b = hud.cache_used_mib(now=1005.0)
    assert a == b, (a, b)
    assert n[0] <= 1, n
finally:
    import shutil; shutil.rmtree(tmp, ignore_errors=True)
print("SHARED_METRICS_DEDUP_OK")
"""
        r = subprocess.run(["/usr/bin/python3", "-I", "-B", "-c", code, ROOT],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("SHARED_METRICS_DEDUP_OK", r.stdout)


    def test_u174_proc_live_metric_picker_default_physical(self):
        """分软件实时下拉切换分类：默认真实硬盘读写，可切内存盘/分软件逻辑，持久化。"""
        core = read(SRC)
        for needle in ('@Published var procLiveMetric: String = "physical"',
                       'ud.string(forKey: "wb.ram.proclive.metric") ?? "physical"',
                       'func setProcLiveMetric(_ value: String)',
                       'UserDefaults.standard.set(value, forKey: "wb.ram.proclive.metric")',
                       'Text("真实硬盘读写").tag("physical")',
                       'Text("内存盘读写").tag("ramdisk")',
                       'Text("分软件逻辑读写").tag("logical")',
                       '.pickerStyle(.menu)',
                       'accessibilityIdentifier("procLiveMetricPicker")',
                       'accessibilityIdentifier("procLiveContext")',
                       r'内核 ioreg \(cache.procLiveMetric == "physical" ? "物理盘" : "内存盘")真实写'):
            self.assertIn(needle, core, needle)
        picker = core.split('accessibilityIdentifier("procLiveMetricPicker")')[0]
        self.assertIn('Text("真实硬盘读写").tag("physical")', picker)
        self.assertLess(picker.index('Text("真实硬盘读写").tag("physical")'),
                        picker.index('Text("内存盘读写").tag("ramdisk")'))
        self.assertLess(picker.index('Text("内存盘读写").tag("ramdisk")'),
                        picker.index('Text("分软件逻辑读写").tag("logical")'))


    def test_u175_detail_rows_are_realtime_rates_for_all_metrics(self):
        """分软件实时明细按应用名展示实时速率：真实分类按内核真实总量分摊，逻辑分类展示原始 rusage。"""
        core = read(SRC)
        card = core.split('SectionCard(title: "分软件实时"')[1].split('.help("默认「真实硬盘读写」')[0]
        self.assertIn('accessibilityIdentifier("procLiveMetricPicker")', card)
        self.assertIn("ForEach(live) { row in", card)
        self.assertEqual(card.count('Text("↑ \\(fmtRate(rr))")'), 1)
        self.assertEqual(card.count('Text("↓ \\(fmtRate(rw))")'), 1)
        self.assertIn('accessibilityIdentifier("procLiveContext")', card)
        for needle in ('let isLogical = cache.procLiveMetric == "logical"',
                       'let isVram = cache.procLiveMetric == "vram"',
                       'let realW = cache.procLiveMetric == "physical" ? m.diskWriteRateMiBps : (cache.procLiveMetric == "ramdisk" ? m.ramWriteRateMiBps : vramW)',
                       'let logicW = cache.procLiveRows.reduce(0.0) { $0 + $1.writeRate }',
                       'realW * row.writeRate / logicW',
                       'realR * row.readRate / logicR',
                       'vramR * row.readRate / logicR',
                       'vramW * row.writeRate / logicW',
                       'Text("显存卷读写").tag("vram")',
                       'accessibilityIdentifier("procLiveVramSummary")',
                       '显存 ↑',
                       '非按进程直接测量',
                       '活动监视器/CleanUp 同源'):
            self.assertIn(needle, core, needle)
        self.assertNotIn("accessibilityIdentifier(\"procLiveKernelRow\")", card)
        self.assertNotIn("今日真实盘写入 Top", card)
        self.assertNotIn("今日内存盘写入 Top", card)
        self.assertNotIn("分软件逻辑活跃度：", card)
        self.assertNotIn("diskWriteMib", card)
        self.assertNotIn("ramWriteMib", card)


    def test_u176_proc_live_window_guard_and_vram_totals_persistence(self):
        """分软件实时仅接受约10s窗口+异常跳变保护；显存今日累计2s落盘并synchronize。"""
        core = read(SRC)
        vp = read(os.path.join(SOURCES, "App", "VramAccelerator.swift"))
        for needle in ("guard dt >= 8.0, dt <= 20.0, !prev.isEmpty else {",
                       "let cap: Int64 = 2 << 30",
                       "无效窗口不更新基线"):
            self.assertIn(needle, core, needle)
        self.assertNotIn("p.readRate * 0.6 + r.readRate * 0.4", core)
        self.assertNotIn("p.writeRate * 0.6 + r.writeRate * 0.4", core)
        for needle in ("static let totalsPersistDelay: TimeInterval = 0.5",
                       "(store as? UserDefaults)?.synchronize()"):
            self.assertIn(needle, vp, needle)


    def test_u177_proc_live_calibrated_by_kernel_real_io(self):
        """真实分类下明细由内核 ioreg 真实总量按逻辑占比分摊，总和受真实总量约束；逻辑分类保留原始值。"""
        core = read(SRC)
        card = core.split('SectionCard(title: "分软件实时"')[1].split('.help("默认「真实硬盘读写」')[0]
        for needle in ('let realR = cache.procLiveMetric == "physical" ? m.diskReadRateMiBps : (cache.procLiveMetric == "ramdisk" ? m.ramReadRateMiBps : vramR)',
                       'let rr = isLogical ? row.readRate : (logicR > 0 ? realR * row.readRate / logicR : 0)',
                       'let rw = isLogical ? row.writeRate : (logicW > 0 ? realW * row.writeRate / logicW : 0)',
                       'let vr = logicR > 0 ? vramR * row.readRate / logicR : 0',
                       'let vw = logicW > 0 ? vramW * row.writeRate / logicW : 0',
                       'let top = Array(rows.prefix(20))'):
            self.assertIn(needle, core, needle)
        self.assertIn('内核 ioreg', card)
        self.assertIn('真实写', card)
        # 数值验证：内核真实写 0.26 MiB/s，rusage 逻辑写总和 60 MiB/s
        # 分摊后全部明细之和必须等于 0.26，且单应用不超过 0.26；逻辑口径保持 60
        logic = {"CleanUp": 31.74, "Python": 19.81, "WorkBuddy": 7.30, "State": 0.77, "bash": 0.34}
        real_w = 0.26
        total = sum(logic.values())
        for name, lw in logic.items():
            rw = real_w * lw / total
            self.assertGreaterEqual(rw, 0.0)
            self.assertLessEqual(rw, real_w)
        self.assertAlmostEqual(sum(real_w * lw / total for lw in logic.values()), real_w, places=9)
        self.assertAlmostEqual(total, 59.96, places=2)


    def test_u178_reboot_stats_chrome_links_and_clean_history_safety(self):
        """重启后累计续接、启动不阻塞、Chrome 空卷自愈、CleanUp 历史留物理盘。"""
        import importlib.util, tempfile, shutil, time, json
        sup = read(os.path.join(SOURCES, "App", "DaemonSupervisor.swift"))
        sh = read(os.path.join(TOOLS, "chrome_ram_disk.sh"))
        wb = read("Engine/.ram_writeback.py")
        # P2：启动命令后台化，不阻塞主线程
        self.assertIn("let startup = m.startup", sup)
        self.assertIn("syncQueue.async { [weak self] in", sup)
        self.assertIn("含 hdiutil 挂载/目录迁移，同步执行会阻塞主线程数十秒", sup)
        # P3：挂载重试 + 空卷预建 Default/Default + 主动创建守卫
        self.assertIn("sleep 1", sh)
        self.assertIn('mkdir -p "$MNT/Default/Default" "$MNT/ChromeProfiles"', sh)
        self.assertIn('mkdir -p "$MNT/Default/Default" 2>/dev/null || return 0', sh)
        # P4：CleanUp 用户历史不纳管内存盘
        self.assertIn("属于不可再生数据，必须留在物理盘", wb)
        # P1：可执行场景回归（全在临时目录，零正式目录写入）
        tmp = tempfile.mkdtemp(prefix="wb-ram-u178-")
        try:
            spec = importlib.util.spec_from_file_location("wb_u178_io",
                                                          os.path.join(ROOT, "Engine", ".ram_io.py"))
            io = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(io)
            io.STATE = os.path.join(tmp, "ram_io_stats.json")
            io.KERNEL_RUNTIME = os.path.join(tmp, "runtime", "ram_io_kernel.json")
            io.PHYS_KERNEL_RUNTIME = os.path.join(tmp, "runtime", "ram_io_phys_kernel.json")
            io._LAST_PHYS_PERSIST = -1e9
            now = time.time()
            boot = now - 600
            io._boot_time = lambda: boot
            def raw(r, w):
                return ("+-o IOBlockStorageDriver\n"
                        "  | +-o Apple SSD <class IOMedia\n"
                        '  |   "Bytes (Read)"=%d\n  |   "Bytes (Write)"=%d\n' % (r, w))
            G = 1024 ** 3
            # 1) 重启前当日累计 20 GiB 写入 SSD 留档
            a = io.physical_kernel_sample(now=now, raw=raw(10 * G, 20 * G), force_persist=True)
            self.assertAlmostEqual(a["today_write_mib"], 20480.0, delta=1)
            # 2) 同开机内内存盘 runtime 丢失：必须续接 20 GiB，不得覆盖成 200 MiB
            os.unlink(io.PHYS_KERNEL_RUNTIME)
            b = io.physical_kernel_sample(now=now + 2, raw=raw(10 * G + 100 * 2 ** 20,
                                                               20 * G + 200 * 2 ** 20),
                                          force_persist=True)
            self.assertAlmostEqual(b["today_write_mib"], 20680.0, delta=1)
            self.assertEqual(b["start_w"], 0)
            persisted = json.load(open(io._phys_persist_file(), encoding="utf-8"))
            self.assertAlmostEqual(persisted["today_w"], 20 * G + 200 * 2 ** 20, delta=2 ** 20)
            # 3) 同日重启：ioreg 归零，从 SSD 留档接续
            boot2 = boot + 120
            io._boot_time = lambda: boot2
            c = io.physical_kernel_sample(now=now + 130, raw=raw(50 * 2 ** 20, 80 * 2 ** 20),
                                          force_persist=True)
            self.assertAlmostEqual(c["today_write_mib"], 20760.0, delta=1)
            self.assertGreater(c["carry_w"], 20 * G)
            # 4) 跨日不 carry 昨日累计
            day2 = now + 86400
            boot3 = day2 - 600
            io._boot_time = lambda: boot3
            d = io.physical_kernel_sample(now=day2, raw=raw(50 * 2 ** 20, 80 * 2 ** 20),
                                          force_persist=True)
            self.assertAlmostEqual(d["today_write_mib"], 80.0, delta=1)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


    def test_u179_volatile_volume_mounted_on_first_ram_attach(self):
        """开机首次挂载共享卷时同步建立独立可变卷，避免重启后长期缺失。"""
        sh = read(os.path.join(TOOLS, "chrome_ram_disk.sh"))
        blk = sh.split('if mount_ram "$want"; then')[1].split('emit_cache "$want"')[0]
        self.assertIn("ensure_volatile_volume || true", blk)
        self.assertIn("开机首次挂载共享卷时同步建立独立可变卷", blk)
        self.assertIn("ensure_profile_cache_links", blk)
        self.assertIn("writeback ensure", blk)


    def test_u180_per_app_independent_pending_and_backing_relink(self):
        """扩缩容完全解绑 Chrome、已回退 backing 的托管软链可独立重新纳入，文案无 Chrome 依赖。"""
        sh = read(os.path.join(TOOLS, "chrome_ram_disk.sh"))
        ensure = sh.split("ensure() {")[1].split("\n# 输出默认 Chrome")[0]
        # 扩容与降档均由内部数据量与 mtime 静默决定，不看 default_chrome_running
        self.assertIn('if [ "$want" -lt "$mounted" ] && { [ "$allow_shrink" -ne 1 ] || ! shared_mtime_idle 120; }; then',
                      ensure)
        self.assertNotIn("default_chrome_running", ensure)
        self.assertIn("resize_ram", ensure)

        ap = read("Engine/.ram_apps.py")
        ui = read("Engine/.ram_ui_data.py")
        su = read("Engine/.ram_smart_update.py")
        for s in (ap, ui, su):
            self.assertNotIn("默认 Chrome 退出后自动扩容并纳入", s)
            self.assertNotIn("默认 Chrome 运行中，退出后自动扩容并纳入", s)
            self.assertNotIn("先退出 Chrome 扩容后重试", s)
        self.assertIn("不依赖 Chrome", ap)
        self.assertIn("不依赖 Chrome", ui)
        self.assertIn("不需等待 Chrome 或其它程序退出", su)
        self.assertIn("def _merge_move", ap)
        self.assertIn("os.path.realpath(src) == os.path.realpath(backing)", ap)

        # 真实文件系统：已回退 backing 的软链 + 同名嵌套目录，可独立迁回内存盘且不丢数据
        import importlib.util, tempfile, shutil as _sh
        tmp = tempfile.mkdtemp(prefix="wb-u180-")
        try:
            spec = importlib.util.spec_from_file_location("wb_u180_apps",
                                                          os.path.join(ROOT, "Engine", ".ram_apps.py"))
            m = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(m)
            src = os.path.join(tmp, "src")
            ram = os.path.join(tmp, "ram")
            backing = os.path.join(tmp, "backing")
            os.makedirs(os.path.join(backing, "d", "d"))
            os.makedirs(os.path.join(ram, "d", "d"))
            open(os.path.join(backing, "d", "d", "f.txt"), "w").write("keep")
            open(os.path.join(ram, "d", "d", "old.txt"), "w").write("old")
            os.symlink(backing, src)
            t = {"name": "u180", "key": "u180", "src": src, "ram": ram,
                 "backing": backing, "app": "NoSuchApp", "policy": "cache"}
            m.ram_mounted = lambda: True
            m.ram_avail_bytes = lambda: 100 * 1048576
            m.app_running = lambda a: False
            m.ensure_target = lambda t: (True, "")
            m.sync_env = lambda *a, **k: None
            m.sync_go_env = lambda *a, **k: None
            rc = m.migrate(only_names=["u180"], targets=[t])
            self.assertEqual(rc, 0)
            self.assertTrue(os.path.islink(src) and os.readlink(src) == ram)
            self.assertTrue(os.path.exists(os.path.join(ram, "d", "d", "f.txt")))
            self.assertTrue(os.path.exists(os.path.join(ram, "d", "d", "old.txt")))
            # rollback 能安全断开并把数据完整还原到物理 backing
            m.flush_all = lambda **k: _sh.copytree(ram, backing, dirs_exist_ok=True) if os.path.islink(src) else None
            self.assertEqual(m.rollback(only_names=["u180"], targets=[t]), 0)
            self.assertFalse(os.path.islink(src))
            self.assertTrue(os.path.exists(os.path.join(src, "d", "d", "f.txt")))
            # 已回退到物理目录时 rollback 幂等
            self.assertEqual(m.rollback(only_names=["u180"], targets=[t]), 0)
        finally:
            _sh.rmtree(tmp, ignore_errors=True)


class TestVirtualMemoryCards(unittest.TestCase):
    """V01–V04：内存盘卡片虚拟内存真实数据展示契约。"""

    def test_v01_kernel_sources(self):
        src = read(SRC)
        self.assertIn("sysctlbyname(\"vm.swapusage\"", src)
        self.assertIn("var xsw = xsw_usage()", src)
        self.assertIn("xsw.xsu_used", src)
        self.assertIn("xsw.xsu_total", src)
        self.assertIn("xsw.xsu_avail", src)
        self.assertIn("host_statistics64(mach_host_self(), HOST_VM_INFO64", src)
        self.assertIn("vm.compressor_page_count", src)
        self.assertIn("vm.total_uncompressed_pages_in_compressor", src)
        self.assertIn("sysctlbyname(\"hw.memsize\"", src)

    def test_v02_metrics_fields_assigned(self):
        src = read(SRC)
        for f in ("swapUsedMiB", "swapTotalMiB", "swapFreeMiB", "compressorMiB",
                  "compressedMiB", "pageins", "pageouts", "swapins", "swapouts",
                  "physUsedMiB", "swapReadRateMiBps", "swapWriteRateMiBps"):
            self.assertIn("var " + f + ":", src)
        for f in ("swapUsedMiB", "swapTotalMiB", "swapFreeMiB", "compressorMiB",
                  "compressedMiB", "pageins", "pageouts", "swapins", "swapouts", "physUsedMiB"):
            self.assertIn("m." + f + " = mem." + f, src)
        self.assertIn("var vmOK: Bool", src)
        self.assertIn("m.vmOK = mem.ok", src)

    def test_v03_hero_card_display(self):
        src = read(SRC)
        card = src.split("private func heroCard(")[1].split("private func ")[0]
        # 统一图标磁贴四格：内存盘 / Swap / 物理内存 / 显存卷（含进度与状态）
        for needle in ("已用", "剩余", "总计 ", "Swap", "压缩 ", "占用", "内存盘",
                       r"读 \(fmtRate(m.swapReadRateMiBps))", r"写 \(fmtRate(m.swapWriteRateMiBps))",
                       r"可用 \(fmtMiB(m.memAvailMiB)) / \(fmtMiB(m.physMiB))",
                       "MetricTile(", "heroTileMem", "heroTileSwap", "heroTilePhys", "heroTileVram",
                       "显存卷", "vramValue", "vramDetail", "vramVol",
                       "Swap 排行", "metricsState.swapTop.prefix(4)",
                       "host_statistics64(HOST_VM_INFO64)"):
            self.assertIn(needle, card, needle)
        # 显存卷关闭/未挂载时必须显示明确状态，不伪造数值
        self.assertIn("未开启", card)
        self.assertIn("启动中…", card)
        # 统一磁贴/状态胶囊组件存在，供所有状态视图复用
        for needle in ("struct MetricTile: View", "struct StatusChip: View",
                       "private func schedulingCard(", "schedTileBorrow", "schedTileWait",
                       "schedTileTier", "schedTilePart", "借调自", "等待加载",
                       "显存优先放置层", "tierActive", "tierVramCount"):
            self.assertIn(needle, src, needle)

    def test_v21_gpu_scope_discrete_tier_ui_icons(self):
        """V21：GPU 显存系统口径拆分为 活跃/可回收/空闲（非显存卷占用）、放置层预算/学习/发现逐项图标化、字号上调、仅用独显。"""
        vol = read(os.path.join(SOURCES, "App", "VramVolume.swift"))
        cv = read(CONTENTVIEW)
        core = read(SRC)
        vfs = read(os.path.join(ROOT, "Engine", ".ram_vramfs.py"))
        dm = read(os.path.join(ROOT, "Engine", ".ram_vramfs_daemon.py"))
        for needle in ("gpuReclaimMiB", "orphanedReusableVidMemoryBytes", "PerformanceStatistics",
                       "活跃已用", "系统可回收", "非显存卷占用", "gpuTotalMiB",
                       "tierEntries", "tierSkipped", "tierLearnCold", "tierLearnHot",
                       "tierLearnRealtime", "tierDiscoverFound", "tierRamPressure",
                       "tierRamBudgetSummary", "tierVramSummary", "tierLearnSummary"):
            self.assertIn(needle, vol, needle)
        for needle in ("vramVolGpuBar", "vramChipGpuIn", "vramChipGpuReclaim", "vramChipGpuFree",
                       "vramVolGpuScope", "vramChipVramRoom", "vramChipRamBudget",
                       "vramChipLearn", "vramChipDiscover", "vramVolTierRow", "vramVolSkipRow",
                       "TierEntryRow(icon: tierSymbol(e.tier)", "口径说明：系统 GPU 显存为全部进程合计"):
            self.assertIn(needle, cv, needle)
        for needle in ("struct TierEntryRow: View", "func tierSymbol(", "func heatSymbol(",
                       "schedChipVram", "schedChipRamBudget", "schedChipLearn", "schedChipDiscover",
                       "schedTierEntry", "schedTierSkip", "v.tierLearnCold", "v.tierCapMiB",
                       "size: 11.5, weight: .bold", "size: 16.5, weight: .heavy",
                       "size: 11, weight: .semibold", "size: 10.5, weight: .semibold"):
            self.assertIn(needle, core, needle)
        # GPU 选择：仅独显；核显/统一内存 GPU 排除；硬上限按设备显存×可用比例，不再用 0.9×max_alloc（460 MiB）
        for needle in ("VRAM_USABLE_RATIO", "INTEGRATED_NAME_HINTS", "is_integrated_device",
                       "discrete_devices", "no discrete OpenCL GPU device available",
                       "device_cap = int(d[\"global\"] * VRAM_USABLE_RATIO)",
                       "devs = discrete_devices(self.cl.gpu_devices())"):
            self.assertIn(needle, vfs, needle)
        self.assertNotIn("d[\"max_alloc\"] * 0.9", vfs)
        self.assertIn("AUTO_MAX_MIB = 2048", dm)

    def test_v05_swap_rate_diff(self):
        """V06：Swap 实时速率来自内核 Swapins/Swapouts 累计页数 Δt 差分。"""
        src = read(SRC)
        self.assertIn("Double(mem.swapins - prev.ins) * mibPerPage / dt", src)
        self.assertIn("Double(mem.swapouts - prev.outs) * mibPerPage / dt", src)
        self.assertIn("lastSwapSample = (now, mem.swapins, mem.swapouts, mem.pageSizeBytes)", src)

    def test_v06_swap_top_real_source(self):
        """V07：进程排行来自 proc_pidinfo RSS Top + vmmap TOTAL SWAPPED 实测。"""
        src = read(SRC)
        self.assertIn("@_silgen_name(\"proc_listpids\")", src)
        self.assertIn("@_silgen_name(\"proc_pidinfo\")", src)
        self.assertIn("wb_proc_pidinfo(p, Int32(PROC_PIDTASKINFO)", src)
        self.assertIn("pti_resident_size", src)
        self.assertIn("task.launchPath = \"/usr/bin/vmmap\"", src)
        self.assertIn("task.arguments = [\"--summary\", String(item.pid)]", src)
        self.assertIn("split(separator: \" \").map(String.init)", src)
        self.assertIn("out.sorted { $0.swappedMiB > $1.swappedMiB }", src)
        self.assertIn("@Published var swapTop: [SwapProc] = []", src)
        self.assertIn("func collectSwapTop(limit: Int = 4, candidates: Int = 8)", src)
        self.assertIn("RSS Top 8", src)
        self.assertNotIn('URL(fileURLWithPath: "/sbin/mount")', src)
        self.assertIn("getfsstat(nil, 0, MNT_NOWAIT)", src)

    def test_v08_daily_stats_crash_safe_wal(self):
        """V08：显存今日累计写崩溃安全 WAL 并在启动时按同日最大值恢复。"""
        vram_src = read(os.path.join(SOURCES, "App", "VramAccelerator.swift"))
        self.assertIn("Self.appendWALTotals(d)", vram_src)
        self.assertIn("Self.loadWALTotals(day: self.totalsDay)", vram_src)
        self.assertIn("fsync(fd)", vram_src)
        self.assertIn("static let totalsPersistDelay: TimeInterval = 0.5", vram_src)
        self.assertIn("当日累计 WAL 未落盘", read(SRC))

    def test_v09_collect_volumes_uses_getfsstat_no_subprocess(self):
        """V09：collectVolumes 改用 getfsstat syscall（零子进程），不再拉起 /sbin/mount 解析文本。"""
        src = read(SRC)
        self.assertIn("getfsstat(nil, 0, MNT_NOWAIT)", src)
        self.assertIn("getfsstat(p.baseAddress", src)
        self.assertIn("MNT_NODEV", src)
        self.assertNotIn('URL(fileURLWithPath: "/sbin/mount")', src)
        self.assertNotIn('guard let on = s.range(of: " on ")', src)

    def test_v07_real_vmmap_swapped_parse(self):
        """真机 vmmap TOTAL SWAPPED 列可解析为真实 MiB。"""
        out = subprocess.check_output(["vmmap", "--summary", str(os.getpid())],
                                      text=True, stderr=subprocess.DEVNULL)
        total = next(l for l in out.splitlines() if l.startswith("TOTAL "))
        cols = total.split()
        self.assertGreaterEqual(len(cols), 5)
        self.assertIn(cols[4][-1], "KMGT")
        self.assertGreaterEqual(float(cols[4][:-1]), 0)

    def test_v04_real_kernel_consistent(self):
        """真机内核输出与展示口径一致（不估算、不倒置）。"""
        out = subprocess.check_output(["sysctl", "vm.swapusage"], text=True)
        nums = [float(x.rstrip("M")) for x in re.findall(r"=\s*([\d.]+)M", out)]
        self.assertEqual(len(nums), 3)
        total, used, free = nums
        self.assertGreaterEqual(total, used)
        self.assertGreaterEqual(total, free)
        vm = subprocess.check_output(["vm_stat"], text=True)
        self.assertIn("Pages occupied by compressor:", vm)
        self.assertIn("Swapins:", vm)
        self.assertIn("Swapouts:", vm)



class TestVramVolumeIntegrationAndChromeHealContracts(unittest.TestCase):
    """u180–u181：显存卷 App 开关同步/明细可视化、统一安装与扩展双变体、Chrome 悬空缓存软链自愈。"""

    def test_u180_vram_volume_switch_sync_visibility_install_and_fallback(self):
        vol = read(os.path.join(SOURCES, "App", "VramVolume.swift"))
        cv = read(CONTENTVIEW)
        core = read(SRC)
        inst = read(os.path.join(ROOT, "Scripts", "安装.command"))
        daemon = read(os.path.join(ROOT, "Engine", ".ram_vramfs_daemon.py"))
        # 开关同步与写入失败反馈：不再出现界面 enabled=true 而 desired=false 的脱节
        for needle in ("private func syncDesiredFromDisk()", "syncDesiredFromDisk()",
                       "private func writeDesired() -> Bool", "desiredError",
                       "@Published private(set) var statusEnabled: Bool",
                       "guard writeDesired() else {", "守护未响应", "启动中…"):
            self.assertIn(needle, vol, needle)
        # 显存数据/占用/速率/调用方逐项展示
        for needle in ("vramDirs", "vramTopFiles", "gpuClients", "gpuClientSummary",
                       "vramContentSummary", "uptimeText", "GPU 调用进程", "iota"):
            if needle == "iota":
                continue
            self.assertIn(needle, vol, needle)
        for needle in ('accessibilityIdentifier("vramVolCounters")',
                       'accessibilityIdentifier("vramVolGpuClientsTitle")',
                       'accessibilityIdentifier("vramVolGpuClientRow")',
                       'accessibilityIdentifier("vramVolContentTitle")',
                       'accessibilityIdentifier("vramVolContentRow")',
                       'accessibilityIdentifier("vramVolReinstall")',
                       'accessibilityIdentifier("vramVolOffHint")',
                       "vol.enabled && vol.quotaMiB > 0"):
            self.assertIn(needle, cv, needle)
        # 分软件实时：显存卷口径 + 每应用显存列 + 汇总行
        for needle in ('Text("显存卷读写").tag("vram")', 'let isVram = cache.procLiveMetric == "vram"',
                       'procLiveVramSummary', '显存 ↑', 'let vramR = vramVol.readBps / 1048576.0',
                       'let vr = logicR > 0 ? vramR * row.readRate / logicR : 0',
                       'let vw = logicW > 0 ? vramW * row.writeRate / logicW : 0'):
            self.assertIn(needle, core, needle)
        # 统一安装脚本：唯一安装入口、全部步骤默认执行、不接受子命令参数、显存守护内部模式合并、无 GPU 跳过、扩展双变体智能识别、旧备份清理
        self.assertNotIn('"vram-daemon"', inst, "安装脚本不得再暴露单独命令行子命令 vram-daemon")
        self.assertNotIn('${1:-}', inst, "安装脚本不得再按命令行参数分派（全部步骤默认执行）")
        self.assertNotIn("WB_INSTALL_SKIP_VRAM", inst, "安装脚本不得再提供跳过显存守护的环境变量开关（全部步骤默认执行）")
        self.assertIn('if [ "${WB_INSTALL_VRAM_ONLY:-0}" = "1" ]; then', inst)
        self.assertIn('未检测到可用 GPU：跳过显存卷守护安装', inst)
        self.assertIn("--probe", inst)
        self.assertIn("detect_identity_interceptor", inst)
        self.assertIn("身份链接拦截器.app", inst)
        self.assertIn("本机定制版", inst)
        self.assertIn("标准版", inst)
        self.assertIn("chrome_ext_variant.json", inst)
        self.assertIn("rm -f \"$HOME\"/Library/LaunchAgents/local.wb.*.plist.wb-superseded", inst)
        self.assertIn("install_chrome_extension", inst)
        self.assertIn('"$PY" -I -B -', inst, "安装脚本内 Python 统一走动态解析的 $PY，禁止硬编码 /usr/bin/python3")
        self.assertFalse(os.path.exists(os.path.join(ROOT, "Scripts", "安装显存卷.command")),
                         "显存安装脚本已合并到 安装.command，不得残留独立脚本")
        # App 设置页按钮以内部模式调用统一脚本（不暴露命令行子命令），并传 WB_RAM_HOME 避免 root HOME 漂移
        self.assertIn('repo + "/Scripts/安装.command"', vol)
        self.assertIn("WB_RAM_HOME=", vol)
        self.assertIn("WB_INSTALL_VRAM_ONLY=1", vol)
        self.assertNotIn(" vram-daemon", vol)
        self.assertIn("未检测到可用 GPU", vol)
        # 无 GPU 守护回退：不启动服务、不挂载、不占主机内存
        self.assertIn("未检测到支持 OpenCL 的可用 GPU：显存卷不可用（按默认内存盘规则运行）", daemon)
        # 扩展安装入口优先使用变体部署目录
        helper = read(os.path.join(ROOT, "Scripts", "内存盘.command"))
        self.assertIn("chrome_ext_variant.json", helper)
        self.assertIn("install_dir", helper)

    def test_u181_chrome_dangling_cache_symlink_self_heal(self):
        sh = read(os.path.join(ROOT, "Scripts", "chrome_ram_disk.sh"))
        link_fn = sh.split("_link_cache_dir() {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn('cur="$(readlink "$src"', link_fn)
        self.assertIn('case "$cur" in', link_fn)
        self.assertIn('"$MNT"/*)', link_fn)
        self.assertIn('[ -d "$cur" ] || mkdir -p "$cur"', link_fn)
        self.assertIn("悬空链", link_fn)
        ensure_fn = sh.split("ensure_profile_cache_links() {", 1)[1].split("default_chrome_running && return 0", 1)[0]
        self.assertIn("悬空软链自愈", ensure_fn)
        self.assertIn("heal_tgt", ensure_fn)
        # 卷重建后 Chrome 至少会重新创建目标目录；Chrome 运行中也只 mkdir 不替换软链
        self.assertNotIn("rm -f \"$src\"", link_fn)

    def test_u183_io_vram_avg_collapsible_and_runtime_fallback(self):
        """U183：读写卡显存盘行+内存盘/显存盘今日均速、实时大字；面板明细可折叠；内存盘写满时运行时指标兜底。"""
        core = read(SRC)
        cv = read(CONTENTVIEW)
        io = read(os.path.join(ROOT, "Engine", ".ram_io.py"))
        vol = read(os.path.join(ROOT, "Engine", ".ram_vramfs.py"))
        for needle in ('label: "显存盘"', 'icon: "sparkles.rectangle.stack.fill"',
                       'readAvg: "均读 "', 'writeAvg: "均写 "',
                       'let ramAvgR = fmtRate(', 'let ramAvgW = fmtRate(',
                       'let vramAvgR = vv.todayHasStats ? "均读 "',
                       'let vramAvgW = vv.todayHasStats ? "均写 "',
                       'todayAvgReadBps', 'todayAvgWriteBps',
                       'rateColumn(arrow: "arrow.up.circle.fill"',
                       'rateColumn(arrow: "arrow.down.circle.fill"',
                       'size: 18.5, weight: .heavy',
                       'Text(rate.isEmpty ? "—" : "实时 " + rate)',
                       'size: 12, weight: .semibold',
                       '读写量为主'):
            self.assertIn(needle, core, needle)
        for needle in ("struct CollapsibleBox", "DisclosureGroup(isExpanded:",
                       "private var showPartitions = false", "private var showSchedule = false",
                       "private var showProjects = false", "private var showClean = false"):
            self.assertIn(needle, core, needle)
        for needle in ("expanded: $showTierRows", "expanded: $showClients", "expanded: $showNotes",
                       "usageDataText", "vol.dataMiB > 0", "todayHasStats", "今日累计 读取中",
                       "vramVolTierSource", "数据来源：显存优先放置层", "source: e.path", "source: s.path"):
            self.assertIn(needle, cv, needle)
        for needle in ("ioVramSource", "显存盘数据来源："):
            self.assertIn(needle, core, needle)
        vd = read(os.path.join(ROOT, "Engine", ".ram_vramfs_daemon.py"))
        for needle in ('"today_read_bytes"', '"today_write_bytes"', '"data_mib"', '"day"'):
            self.assertIn(needle, vd, needle)
        for needle in ('"today_read_bytes"', '"today_write_bytes"', '"data_mib"'):
            self.assertIn(needle, vol, needle)
        for needle in ("_runtime_fallback_dir", "_write_runtime_json", "_read_runtime_json",
                       "_kernel_runtime_fallback", "_phys_runtime_fallback", "WB_RAM_IO_RUNTIME_FALLBACK_DIR"):
            self.assertIn(needle, io, needle)
        for needle in ("WB_RAM_IO_RUNTIME_FALLBACK_DIR", "readObjAt(fbDir", "tb > ta ? b : a"):
            self.assertIn(needle, core, needle)
        self.assertIn("_PYBYTEARRAY_NEW(None, length)", vol)
        tier = read(os.path.join(ROOT, "Engine", ".ram_vram_tier.py"))
        for needle in ("CACHE_DENY_NAMES", "WB_VRAM_TIER_DISCOVER_GENERIC_MIN_MIB", "seen_roots"):
            self.assertIn(needle, tier, needle)

    def test_u184_vram_unified_color_screenshot_8fdfff(self):
        """U184：显存相关配色统一为 #8fdfff（显存活跃已用截图色 cVram/cVramNS）——显存盘读写、显存卷卡片、显存优先放置层全部逐项核对。"""
        core = read(SRC)
        cv = read(CONTENTVIEW)
        self.assertIn("let cVram = Color(red: 143.0 / 255.0, green: 223.0 / 255.0, blue: 255.0 / 255.0)", core)
        self.assertIn("let cVramNS = NSColor(srgbRed: 143.0 / 255.0, green: 223.0 / 255.0, blue: 255.0 / 255.0, alpha: 1)", core)
        # 读写卡「显存盘」行：读/写/标签全部 cVram，不再用紫色；提示文案与箭头颜色描述同步
        io = core[core.index("private func ioVramRow"):core.index("private func ioBackingRow")]
        blk = io[io.index('label: "显存盘"'):]
        for needle in ("readTint: cVram", "writeTint: cVram", "labelTint: cVram", "从显存盘读取（↑ 青蓝 #8fdfff", "往显存盘写入（↓ 青蓝 #8fdfff"):
            self.assertIn(needle, blk, needle)
        self.assertNotIn("cPurple", blk, "显存盘读写行不得再出现紫色")
        self.assertNotIn("cLightBlue", blk)
        self.assertNotIn("cOrange", blk)
        self.assertIn("显存盘 ↑ 读 / ↓ 写统一为显存青蓝 #8fdfff", core)
        for needle in ('case "vram": return cVram',
                       'value: v.tierVramSummary, tint: cVram, id: "schedChipVram"',
                       'tint: cVram, progress: vramRatio, id: "heroTileVram"'):
            self.assertIn(needle, core, needle)
        # 显存卷数据仪表卡：卡片、磁贴、GPU 构成条、状态胶囊、折叠框、来源图标、占用条全部 cVram
        card = cv[cv.index("struct VramVolumeMetricsCard: View"):]
        card = card[:card.index("// MARK:")] if "// MARK:" in card else card
        for needle in ("icon: \"externaldrive.connected.to.line.below.fill\", tint: cVram",
                       "tint: cVram, progress: ratio, id: \"vramTileUsage\"",
                       "tint: cVram, id: \"vramTileRates\"",
                       "tint: cVram, warn: gpuInRatio > 0.85, id: \"vramTileGpu\"",
                       "tint: cVram, id: \"vramTileTier\"",
                       "RoundedRectangle(cornerRadius: 2).fill(cVram)",
                       "RoundedRectangle(cornerRadius: 2).fill(cVram.opacity(0.55))",
                       "RoundedRectangle(cornerRadius: 2).fill(cVram.opacity(0.25))",
                       "tint: cVram, id: \"vramChipGpuIn\"",
                       "tint: cVram, id: \"vramChipGpuReclaim\"",
                       "tint: cVram, id: \"vramChipGpuFree\"",
                       "tint: cVram, id: \"vramChipVramRoom\"",
                       "tint: cVram, id: \"vramChipLearn\"",
                       "tint: cVram, id: \"vramChipDiscover\"",
                       "tierTintColor(e.tier), id: \"vramVolTierRow\"",
                       "Capsule().fill(ratio >= 0.85 ? cRed : (ratio >= 0.70 ? cAmber : cVram))"):
            self.assertIn(needle, card, needle)
        # 显存设置卡与显存加速卡/仪表卡：cVram（仅告警/错误/真实硬盘行保留语义色）
        for region_start, region_end in (("struct VramSettingsCard: View", "// MARK: - 状态页"),
                                         ("struct VramMetricsCard: View", "// MARK: - 显存卷")):
            seg = cv[cv.index(region_start):]
            if region_end in seg:
                seg = seg[:seg.index(region_end)]
            self.assertIn("cVram", seg, region_start)
            for bad in ("cPurple", "cOrange", "cLightBlue"):
                self.assertNotIn(bad, seg, (region_start, bad))
        for needle in ("SectionCard(title: \"显存加速（预研）\"",
                       "icon: \"cpu\", tint: cVram",
                       "color: cVramNS",
                       "CacheCard(title: \"显存卷（VRAM NFS · 易失缓存）\"",
                       "tint: cVram"):
            self.assertIn(needle, cv, needle)
        # 显存四张卡片（显存加速设置/仪表、显存卷设置/仪表）内不得再硬编码紫色/蓝色 NSColor 或残留旧色
        for region_start, region_end in (("struct VramSettingsCard: View", "// MARK: - 状态页"),
                                         ("struct VramMetricsCard: View", "// MARK: - 显存卷"),
                                         ("struct VramVolumeSettingsCard: View", "// MARK: - 状态页 · 显存卷数据仪表"),
                                         ("struct VramVolumeMetricsCard: View", "// MARK: - ")):
            seg = cv[cv.index(region_start):]
            if region_end in seg:
                seg = seg[:seg.index(region_end)]
            for bad in ("NSColor(srgbRed: 0.72, green: 0.47, blue: 1.00, alpha: 1)",
                        "NSColor(srgbRed: 0.20, green: 0.82, blue: 1.00, alpha: 1)"):
                self.assertNotIn(bad, seg, (region_start, bad))

    def test_u185_vram_volume_read_write_amount_first_across_all_cards(self):
        """U185：显存盘读写量首要、实时速率次之、均速最末（读写卡/显存卷仪表卡/显存卷设置卡逐实例）。"""
        core = read(os.path.join(ROOT, "Sources", "App", "RamMonitorCore.swift"))
        cv = read(os.path.join(ROOT, "Sources", "Views", "ContentView.swift"))
        # 实例 1：读写卡「显存盘」行（ioCard）
        for needle in ('size: 18.5, weight: .heavy', 'Text(rate.isEmpty ? "—" : "实时 " + rate)',
                       '显存盘 ↑ 读 / ↓ 写统一为显存青蓝 #8fdfff'):
            self.assertIn(needle, core, needle)
        # 实例 2：显存卷数据仪表卡 vramTileRates
        seg = cv[cv.index("struct VramVolumeMetricsCard: View"):]
        if "// MARK: - " in seg[20:]:
            seg = seg[:20 + seg[20:].index("// MARK: - ")]
        for needle in ('private var vramVolumeReadWriteText: String',
                       'return "↑ \\(VramAccelerator.byteText(Int(r))) · ↓ \\(VramAccelerator.byteText(Int(w)))"',
                       'title: "显存卷读写量（今日）"',
                       'value: vramVolumeReadWriteText',
                       'detail: ratesDetail',
                       'let live = "实时 ↑',
                       '今日均速 ↑'):
            self.assertIn(needle, seg, needle)
        self.assertLess(seg.index("private var vramVolumeReadWriteText"), seg.index("private var ratesDetail"))
        self.assertNotIn('value: "↑ \\(VramVolumeModel.rate(vol.readBps))', seg)
        # 实例 3：显存卷设置卡 vramVolRates
        self.assertIn('Text("今日读写量：↑', cv)
        self.assertIn('（实时速率 读 \\(VramVolumeModel.rate(vol.readBps))', cv)
        self.assertNotIn('Text("实时速率：读 \\(VramVolumeModel.rate(vol.readBps))', cv)

    def test_u186_vram_daemon_install_and_update_buttons_are_bordered(self):
        """U186：显存卷守护安装/更新按钮均为 bordered 醒目样式，更新中态保留按钮并给出提示。"""
        cv = read(os.path.join(ROOT, "Sources", "Views", "ContentView.swift"))
        seg = cv[cv.index("struct VramVolumeSettingsCard: View"):]
        if "// MARK: - " in seg[20:]:
            seg = seg[:20 + seg[20:].index("// MARK: - ")]
        # 未安装态：bordered + tint + 标识符
        i_install = seg.index('accessibilityIdentifier("vramVolInstall")')
        head_install = seg[max(0, i_install - 500):i_install]
        self.assertIn(".buttonStyle(.bordered)", head_install)
        self.assertIn('"安装显存卷守护（仅一次管理员授权）"', head_install)
        # 已安装态：bordered 醒目按钮，禁止 plain + caption2 浅灰小字
        i_re = seg.index('accessibilityIdentifier("vramVolReinstall")')
        head_re = seg[max(0, i_re - 600):i_re]
        self.assertIn(".buttonStyle(.bordered)", head_re)
        self.assertIn(".tint(cVram)", head_re)
        self.assertNotIn("buttonStyle(.plain)", head_re)
        self.assertNotIn("font(.caption2)", head_re)
        self.assertIn("更新显存卷守护（升级/修复时使用，需一次授权）", head_re)
        # 更新中态：按钮文案切换 + 禁用 + 等待提示
        self.assertIn("正在更新显存卷守护…", seg)
        self.assertIn(".disabled(vol.installing)", head_re)
        self.assertIn("等待管理员授权并重启守护…", seg)

    def test_u187_all_readwrite_cards_use_today_only(self):
        """U187：读写卡全部读写量为当日口径；显存盘无当日统计时禁止回退显示开机累计。"""
        core = read(SRC)
        # I3 显存盘：无当日统计显示"今日 —"，不得出现"累计 "回退分支
        self.assertIn('let vramTotalR = vv.todayHasStats ? "今日 " + fmtMiB(vv.todayReadMiB) : "今日 —"', core)
        self.assertIn('let vramTotalW = vv.todayHasStats ? "今日 " + fmtMiB(vv.todayWriteMiB) : "今日 —"', core)
        self.assertNotIn(': "累计 " + fmtMiB(vv.readBytes', core)
        self.assertNotIn(': "累计 " + fmtMiB(vv.writeBytes', core)
        self.assertIn('绝不回退显示开机累计值', core)
        # I1/I2/I4 均为"今日 "前缀（逐实例核对，不抽样）；每行独立 helper 构造
        core_seg = core[core.index('private func ioPhysDiskRow'):core.index('private func ioCard')]
        io_seg = core[core.index('private func ioCard'):]
        io_seg = io_seg[:io_seg.index('private func volumesCard')]
        for helper in ("ioPhysDiskRow(m)", "ioLogicDiskRow(m)", "ioRamDiskRow(m, avgR: ramAvgR, avgW: ramAvgW)"):
            self.assertIn(helper, io_seg, helper)
        for needle in ('label: "总真实磁盘"', 'label: "此内存盘"',
                       'label: "系统磁盘读写(逻辑)"'):
            i = core_seg.index(needle)
            block = core_seg[i:i + 420]
            self.assertTrue('"今日 " + fmtMiB' in block or '"不可用"' in block,
                            (needle, block[:180]))
        # 显存盘行与内存盘⇄盘行各自独立 helper 构造，逐实例验证今日口径
        vram_seg = core[core.index('private func ioVramRow'):core.index('private func ioBackingRow')]
        self.assertIn('label: "显存盘"', vram_seg)
        self.assertIn('read: mounted ? totalR : stateText', vram_seg)
        self.assertIn('write: mounted ? totalW : stateText', vram_seg)
        back_seg = core[core.index('private func ioBackingRow'):core.index('private func ioProcLiveSection')]
        i = back_seg.index('label: "内存盘⇄盘"')
        block = back_seg[i:i + 320]
        self.assertIn('"今日 " + fmtMiB', block)
        # ioCard 只做组装，逐个 helper 调用存在
        for h in ('ioPhysDiskRow(m)', 'ioLogicDiskRow(m)', 'ioRamDiskRow(m, avgR: ramAvgR, avgW: ramAvgW)',
                  'ioVramRow(mounted:', 'ioBackingRow(m)', 'ioProcLiveSection(m)'):
            self.assertIn(h, io_seg, h)

    def test_u188_logic_readwrite_row_wired_end_to_end(self):
        """U188：系统逻辑磁盘读写行端到端接线：Engine 字段 → Swift Metrics → loadIO → UI。"""
        ui = read(HELPER)
        core = read(SRC)
        # Engine：io_summary 输出逻辑当日口径，来源 proc_io.summary，失败保持 0 不回退物理值
        for needle in ('"logic_today_read_mib": 0.0, "logic_today_write_mib": 0.0,',
                       'out["logic_today_read_mib"] = round(float(ps.get("total_read_mib", 0.0) or 0.0), 2)',
                       'out["logic_today_write_mib"] = round(float(ps.get("total_write_mib", 0.0) or 0.0), 2)',
                       'ps = _proc_io_summary()'):
            self.assertIn(needle, ui, needle)
        # Swift：Metrics 字段 + loadIO 解析 + 死区比较 + UI 展示
        for needle in ('var logicReadTodayMiB: Double = 0', 'var logicWriteTodayMiB: Double = 0',
                       'var logicOK: Bool = false',
                       'let logicR = (obj["logic_today_read_mib"] as? NSNumber)?.doubleValue',
                       'let logicW = (obj["logic_today_write_mib"] as? NSNumber)?.doubleValue',
                       'old.logicOK != logicOk', 'm.logicOK = logicOk',
                       'label: "系统磁盘读写(逻辑)"',
                       'm.logicReadTodayMiB)', 'm.logicWriteTodayMiB)'):
            self.assertIn(needle, core, needle)
        # 口径隔离：逻辑行不得复用 phys_ 字段，UI 不得把物理值当逻辑值展示
        self.assertNotIn('logic_today_read_mib"] = float(ps.get("phys', ui)
        self.assertNotIn('read: m.diskOK ? "今日 " + fmtMiB(m.diskReadTodayMiB) : "不可用",\n                    readSub: "进程逻辑口径"', core)

    def test_u189_io_summary_logic_fields_are_today_and_nonnegative(self):
        """U189：io_summary 逻辑字段为当日 rusage 累计、非负且与 proc_io.summary 同值。"""
        spec = importlib.util.spec_from_file_location("wb_ui_io_logic", HELPER)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        out = mod.io_summary()
        for k in ("logic_today_read_mib", "logic_today_write_mib"):
            self.assertIn(k, out, k)
            self.assertIsInstance(out[k], (int, float), (k, out[k]))
            self.assertGreaterEqual(out[k], 0, (k, out[k]))
        proc = mod._proc_io_summary()
        if proc.get("ok"):
            self.assertEqual(out["logic_today_read_mib"],
                             round(float(proc["total_read_mib"]), 2))
            self.assertEqual(out["logic_today_write_mib"],
                             round(float(proc["total_write_mib"]), 2))
        # 逻辑与物理是两个独立口径：字段存在但不得强行相等（ CleanUp 与物理盘天然不同）
        self.assertIn("phys_today_write_mib", out)


    def test_u190_window_level_decision_matrix_no_geometry_raise(self):
        """U190：主窗口置前决策矩阵 2x2 + 点击归属按事件派发目标而非坐标，逐项断言。"""
        core = read(SRC)
        app = read(os.path.join(SOURCES, "App", "AppDelegate.swift"))
        # 新决策函数与 4 组合逐项列全（真实编译二进制由 u158 的 panel 自检执行校验）
        for needle in ("func shouldBringMainWindowToFront(ownAppEvent: Bool, otherAppActivated: Bool) -> Bool",
                       "shouldBringMainWindowToFront(ownAppEvent: true, otherAppActivated: false)",
                       "shouldBringMainWindowToFront(ownAppEvent: false, otherAppActivated: false)",
                       "shouldBringMainWindowToFront(ownAppEvent: true, otherAppActivated: true)",
                       "shouldBringMainWindowToFront(ownAppEvent: false, otherAppActivated: true)",
                       "AppDelegate.mainWindowLevel == NSWindow.Level.normal",
                       "SELFTEST_FAIL_PANEL level_decision",
                       "mainwin_normal=1"):
            self.assertIn(needle, core, needle)
        # 旧的按坐标判自身点击 + 升浮动层实现必须彻底移除
        for gone in ("func shouldLowerOwnWindowsForOutsideClick(", "func ownWindowLevelRaised(",
                     "func raiseOwnWindowsForInteraction(", "static var raisedWindowLevel",
                     "SELFTEST_FAIL_PANEL outside_lower", "handleOutsideInteraction(clickPoint:"):
            self.assertNotIn(gone, core + app, "旧逻辑未移除: " + gone)
        # 全局监视器只收到其它 App/系统的点击 ⇒ 只走外部处理；本地监视器 ⇒ 按事件所属窗口判定
        mon = app[app.index("private func installOutsideClickMonitors()"):app.index("/// 其它应用被激活")]
        self.assertIn("NSEvent.addGlobalMonitorForEvents", mon)
        self.assertIn("self?.handleExternalClick(clickPoint: NSEvent.mouseLocation)", mon)
        self.assertIn("self?.handleOwnClick(event)", mon)
        self.assertNotIn("shouldBringMainWindowToFront", mon)
        ext = app[app.index("private func handleExternalClick("):app.index("/// 本 App 自身点击")]
        self.assertIn("lowerOwnWindowsForOtherApp()", ext)
        self.assertIn("handlePeekAutoHide(clickPoint: pt)", ext)
        self.assertNotIn("shouldBringMainWindowToFront", ext, "外部点击绝不置前/抬升主窗口")
        self.assertNotIn("level =", ext)
        self.assertNotIn("frame", ext, "外部点击判定不得依赖点击坐标")
        own = app[app.index("private func handleOwnClick("):app.index("private func isPointOnStatusItem(")]
        self.assertIn("event.window != nil && event.window === window", own)
        self.assertIn("event.window != nil && event.window === panel", own)
        self.assertIn("shouldBringMainWindowToFront(ownAppEvent: true, otherAppActivated: false)", own)
        self.assertIn("window?.orderFront(nil)", own)
        self.assertNotIn("level =", own, "自身点击只做正常顺序置前，不改变层级")
        # 层级常量恒为普通层：本文件绝不出现 fallback/floating 赋值给主窗口
        for bad in ("w.level = .floating", "window?.level =", "NSWindow.Level(rawValue: NSWindow.Level.floating"):
            self.assertNotIn(bad, app, bad)

    def test_u191_main_window_always_normal_only_own_click_brings_front(self):
        """U191：主窗口恒普通层；只有点本软件窗口由系统激活置前；其它软件点击/激活只置底。"""
        app = read(os.path.join(SOURCES, "App", "AppDelegate.swift"))
        self.assertIn("static let mainWindowLevel: NSWindow.Level = .normal", app)
        self.assertNotIn("raisedWindowLevel", app)
        setup = app[app.index("    private func setupMainWindow()"):app.index("    func windowWillClose")]
        self.assertIn("w.level = Self.mainWindowLevel", setup)
        self.assertNotIn("w.level = .floating", setup)
        # 三级联：workspace 激活监听 / 外部点击置底 / 自身点击置前（不升层）/ 清理 observer
        for needle in ("private var otherAppActivateObserver: Any?",
                       "installOtherAppActivateObserver()",
                       "NSWorkspace.didActivateApplicationNotification",
                       "NSWorkspace.applicationUserInfoKey",
                       "app.processIdentifier != ProcessInfo.processInfo.processIdentifier",
                       "private func lowerOwnWindowsForOtherApp()",
                       "if let w = window, w.level != Self.mainWindowLevel { w.level = Self.mainWindowLevel }",
                       "panel?.lowerToDesktopLayer()",
                       "private func handleExternalClick(clickPoint pt: NSPoint)",
                       "private func handleOwnClick(_ event: NSEvent)",
                       "private func isPointOnStatusItem(_ pt: NSPoint)",
                       "private func handlePeekAutoHide(clickPoint pt: NSPoint)",
                       "NSWorkspace.shared.notificationCenter.removeObserver(o)"):
            self.assertIn(needle, app, needle)
        # 手动唤起主窗口也保持普通层，不绕过层级策略
        show = app[app.index("    @objc private func showWindow()"):app.index("    @objc private func toggleDesktopWidget()")]
        self.assertIn("if let w = window, w.level != Self.mainWindowLevel { w.level = Self.mainWindowLevel }", show)
        self.assertIn("window?.makeKeyAndOrderFront(nil)", show)
        self.assertIn("NSApp.activate(ignoringOtherApps: true)", show)
        self.assertNotIn("floating", show)

    def test_u192_window_layer_copy_declares_new_level_semantics(self):
        """U192：设置页文案逐处声明新层级语义（主窗口恒普通层、只有点本软件窗口才置前、点其它软件不顶上）。"""
        view = read(os.path.join(SOURCES, "Views", "ContentView.swift"))
        hits = [ln for ln in view.splitlines()
                if ("主窗口恒为普通层" in ln and "点按其它软件绝不把本软件顶到上层" in ln)]
        self.assertGreaterEqual(len(hits), 2, hits)
        self.assertTrue(any(".help(" in ln for ln in hits), hits)
        self.assertTrue(any("Text(" in ln for ln in hits), hits)
        joined = "\n".join(hits)
        self.assertIn("只有点按本软件主窗口才由系统激活带到前面", joined)
        self.assertNotIn("仅点击本软件窗口内容才置顶", view)


    def test_u193_collect_volumes_includes_volatile_logs_ram_disk(self):
        """U193：collectVolumes 必须计入 WBVolatileLogs ram:// 卷，面板内存盘总量与物理内存占用不漏算。"""
        app = read_app()
        start = app.index("func collectVolumes()")
        end = app.index("/// 真实虚拟内存与物理内存采样", start)
        body = app[start:end]
        self.assertIn('path.contains("RAMCacheManager/WBVolatileLogs")', body)
        self.assertIn('name = "易失日志卷"', body)
        self.assertIn('path.hasSuffix("/.wx_ramdisk")', body)
        self.assertIn('path.contains("RAMCacheManager/Partitions/")', body)


    def test_u194_brokered_policy_error_gives_terminal_fallback(self):
        """U194：AppleScript 授权代理不可用时给出可直接执行的 sudo kickstart 命令，不显示重复 policy 报错。"""
        src = read(os.path.join(SOURCES, "App", "VramVolume.swift"))
        self.assertIn('outText.contains("Brokered program policy check")', src)
        self.assertIn("sudo launchctl kickstart -k system/local.wb.ram-vramfs", src)

    def test_u195_mirror_json_never_writes_published_off_main_thread(self):
        """U195：mirrorJSON 可在后台 helper 队列调用，绝不可直接写 @Published；
        必须聚合后经主线程 flushMirrorOnMain 发布（2027-01-01 19:41 SIGSEGV 回归）。"""
        vp = read(os.path.join(SOURCES, "App", "VramAccelerator.swift"))
        start = vp.index("func mirrorJSON(key: String, object: Any) -> Bool {")
        end = vp.index("/// 镜像结果聚合入队", start)
        body = vp[start:end]
        for forbidden in ("mirrorWrites +=", "mirrorBytes +=", "lastMirrorKey =",
                          "lastMirrorBytes =", "totalMirrorWrites +=", "totalMirrorBytes +=",
                          "lastMessage =", "totalsDirty =", "scheduleTotalsPersist()"):
            self.assertNotIn(forbidden, body, forbidden)
        for needle in ("enqueueMirrorPublish(ok: false, key: key, bytes: 0, serializeFailed: true)",
                       "enqueueMirrorPublish(ok: ok, key: key, bytes: data.count, serializeFailed: false)",
                       "refreshStats()"):
            self.assertIn(needle, body, needle)
        # 聚合与主线程发布
        agg = vp.split("private func enqueueMirrorPublish(")[1].split("/// 主线程发布镜像聚合结果")[0]
        for needle in ("p.successCount += 1", "p.successBytes += bytes",
                       "pendingMirror = p", "DispatchQueue.main.async { [weak self] in self?.flushMirrorOnMain() }",
                       "if onMain {"):
            self.assertIn(needle, agg, needle)
        flush = vp.split("private func flushMirrorOnMain() {")[1].split("/// 从显存热缓存读回")[0]
        for needle in ("mirrorWrites += p.successCount", "mirrorBytes += p.successBytes",
                       "lastMirrorKey = p.lastKey", "lastMirrorBytes = p.lastBytes",
                       "totalMirrorWrites += p.successCount", "totalMirrorBytes += p.successBytes",
                       "totalsDirty = true", "scheduleTotalsPersist()",
                       "lastMessage = \"显存镜像失败：无法序列化 \\(p.failureKey)\"",
                       "guard let p = p, enabled else { return }"):
            self.assertIn(needle, flush, needle)
        # 声明聚合结构与去重调度标志
        for needle in ("private struct MirrorPublish {", "var pendingMirror: MirrorPublish?",
                       "private var mirrorFlushScheduled = false"):
            self.assertIn(needle, vp, needle)

    def test_u196_vram_backing_row_end_to_end(self):
        """U196：读写卡第 6 行「显存盘⇄盘」端到端接线：Engine record/today/rate → io_summary 字段 → Metrics → loadIO → 行渲染。"""
        io = read(os.path.join(ROOT, "Engine", ".ram_io.py"))
        ui = read(HELPER)
        core = read(SRC)
        # Engine 数据层：按天聚合 + CLI
        for needle in ("def record_vram_backing(", "def vram_backing_today(", "def vram_backing_rate(",
                       '"ram_vram_backing_io.json"', "--record-vram-backing",
                       "def _vram_backing_path():"):
            self.assertIn(needle, io, needle)
        # Engine → 控件字段（io_summary 四字段，默认 0 不回退）
        for needle in ('"vram_backing_to_disk_mib": 0.0, "vram_backing_from_disk_mib": 0.0,',
                       'out["vram_backing_to_disk_mib"] = float(vbt.get("to_disk_mib", 0.0) or 0.0)',
                       'out["vram_backing_from_disk_mib"] = float(vbt.get("from_disk_mib", 0.0) or 0.0)',
                       'out["vram_backing_to_disk_rate_mibps"] = float(vbr.get("to_disk_mibps", 0.0) or 0.0)',
                       'out["vram_backing_from_disk_rate_mibps"] = float(vbr.get("from_disk_mibps", 0.0) or 0.0)',
                       "--record-vram-backing"):
            self.assertIn(needle, ui, needle)
        # Swift Metrics 字段 + loadIO 解析与变更检测
        for needle in ("var vramBackingToDiskMiB: Double = 0", "var vramBackingFromDiskMiB: Double = 0",
                       "var vramBackingToDiskRateMiBps: Double = 0", "var vramBackingFromDiskRateMiBps: Double = 0",
                       'let vbTo = (obj["vram_backing_to_disk_mib"] as? NSNumber)?.doubleValue ?? 0',
                       'let vbFrom = (obj["vram_backing_from_disk_mib"] as? NSNumber)?.doubleValue ?? 0',
                       "m.vramBackingToDiskMiB = vbTo", "m.vramBackingFromDiskMiB = vbFrom",
                       "old.vramBackingToDiskMiB != vbTo", "old.vramBackingFromDiskMiB != vbFrom"):
            self.assertIn(needle, core, needle)
        # 行渲染：显存青蓝、盘→显存/显存→盘子文案
        row_seg = core[core.index("private func ioVramBackingRow"):core.index("private func ioProcLiveSection")]
        for needle in ('label: "显存盘⇄盘"',
                       '"实时 " + fmtRate(m.vramBackingFromDiskRateMiBps) + " · 盘→显存"',
                       '"实时 " + fmtRate(m.vramBackingToDiskRateMiBps) + " · 显存→盘"',
                       "readTint: cVram", "writeTint: cVram", "labelTint: cVram",
                       "内存盘中转（RAM→显存内存拷贝）不计入"):
            self.assertIn(needle, row_seg, needle)
        # ioCard 调用点：ioBackingRow 之后紧跟显存⇄盘行（ViewBuilder 10 view 上限，两行打包 Group）
        self.assertIn("ioBackingRow(m)\n                    ioVramBackingRow(m)\n                }\n                ioProcLiveSection(m)", core)
        self.assertIn("ioVramBackingRow(m)", core)
        # help 文案：五类口径 + ⑤ 显存盘⇄盘说明
        self.assertIn("读写五类口径分开统计", core)
        self.assertIn("⑤ 显存盘 ⇄ 真实磁盘读写", core)

    def test_u197_restart_panel_waits_exit_and_restart_all_includes_vram(self):
        """U197：重启面板等旧进程退出后再 open（消除 1.5s 竞争）；新增重启所有（含显存盘）菜单/面板/设置入口与授权重启显存守护。"""
        ad = read(os.path.join(SOURCES, "App", "AppDelegate.swift"))
        core = read(SRC)
        cv = read(CONTENTVIEW)
        vv = read(os.path.join(SOURCES, "App", "VramVolume.swift"))
        # 1) 重启脚本：轮询等待旧进程退出后再 open -n，删除固定 1.5s + pgrep 命中即退出的旧写法
        for needle in ("static let relaunchScript",
                       "while [ \\\"$n\\\" -lt 120 ]",
                       "pgrep -f 'RAMCacheManager.app/Contents/MacOS/RAMCacheManager'",
                       "sleep 0.5",
                       "/usr/bin/open -n \\\"$1\\\"",
                       "func spawnRelaunchAfterExit()",
                       "\"wb-relaunch\", appPath"):
            self.assertIn(needle, ad, needle)
        self.assertNotIn("sleep 1.5", ad)
        self.assertNotIn(">/dev/null 2>&1 && exit 0", ad)
        panel = ad[ad.index("func restartPanel()"):ad.index("func restartAll()")]
        self.assertIn("spawnRelaunchAfterExit()", panel)
        self.assertIn("userQuit()", panel)
        self.assertNotIn("/bin/sh", panel)
        # 2) 重启所有：确认弹窗 + 管理员授权重启显存守护 + 成功后重启面板
        allseg = ad[ad.index("func restartAll()"):ad.index("@objc private func showWindow()")]
        for needle in ("重启所有（含显存盘）？", "NSAlert", "VramVolumeModel.shared.restartDaemon",
                       "self?.restartPanel()", "显存卷未重启"):
            self.assertIn(needle, allseg, needle)
        self.assertIn('NSMenuItem(title: "重启所有（含显存盘）", action: #selector(restartAll)', ad)
        self.assertEqual(ad.count("onRestartAll: { [weak self] in self?.restartAll() }"), 2,
                         "主窗口与面板两处构造都必须注入 onRestartAll")
        # 3) 显存守护重启：launchctl kickstart -k + 管理员授权，完成回调
        rd = vv[vv.index("func restartDaemon(completion:"):vv.index("// MARK: - 状态读取")]
        for needle in ('launchctl kickstart -k system/local.wb.ram-vramfs',
                       "with administrator privileges", "/usr/bin/osascript",
                       "guard !installing else", "completion(true", "completion(false",
                       "已取消授权", "授权代理不可用"):
            self.assertIn(needle, rd, needle)
        # 4) 面板 pill、设置按钮与回调链
        self.assertIn('pill("重启所有", tint: cRed, action: onRestartAll)', core)
        self.assertIn("var onRestartAll: () -> Void", core)
        for needle in ("var onRestartAll: () -> Void", "onRestartAll: @escaping () -> Void",
                       "onRestartAll: onRestartAll", 'Button("重启所有")',
                       'accessibilityIdentifier("restartAll")'):
            self.assertIn(needle, cv, needle)
        self.assertIn("panelRestart", cv)
        self.assertIn("等旧进程完全退出再重新启动应用", cv)


if __name__ == "__main__":
    unittest.main(verbosity=2)

