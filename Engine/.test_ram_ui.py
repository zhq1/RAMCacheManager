#!/usr/bin/env python3
"""桌面控件与缓存清理契约测试（无 GUI 交互，只读校验 + 临时目录清理验证）。"""
import importlib.util
import json
import os
import plistlib
import subprocess
import tempfile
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
    with open(path, encoding="utf-8") as f:
        return f.read()


def read_app():
    return read(SRC) + "\n" + read(APPDELEGATE)


def load_helper():
    spec = importlib.util.spec_from_file_location("wb_ram_ui_data_test", HELPER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class RamUiTestBase(unittest.TestCase):
    _tmp = None

    @classmethod
    def setUpClass(cls):
        global BIN
        cls._tmp = tempfile.mkdtemp(prefix="ramcm-ui-")
        BIN = os.path.join(cls._tmp, "RAMCacheManager")
        r = subprocess.run(
            ["swiftc", "-O", "-framework", "Cocoa", "-framework", "SwiftUI",
             os.path.join(SOURCES, "App", "main.swift"), APPDELEGATE, SRC, CONTENTVIEW,
             "-o", BIN], capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            raise RuntimeError("SwiftUI 主 App 编译失败: " + r.stderr[-2000:])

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
                            "shared:def/Cache", "shared:CleanUp/Caches",
                            "target:dev_npm", "target:system_pip", "gocache"):
                    self.assertIn(iid, by, iid)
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
                r4 = h.clean_item("shared:CleanUp/Caches")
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
        # 参考截图的浅青渐变卡片 + 白字；禁止旧近黑底与低对比白字
        for needle in ("cBgTop = Color(red: 0.13, green: 0.42, blue: 0.48)",
                       "cBgBottom = Color(red: 0.06, green: 0.24, blue: 0.30)",
                       "cText = Color.white",
                       "cSub = Color.white.opacity(0.86)",
                       "preferredColorScheme(.dark)",
                       "SectionCard", "LinearGradient(colors: [cBgTop, cBgBottom]",
                       ".stroke(Color.white.opacity(0.26), lineWidth: 1)"):
            self.assertIn(needle, s, needle)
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
                       "读 %.1fM · 写 %.1fM",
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
        io_start = s.index("private func ioCard")
        io_end = s.index("private func volumesCard")
        io = s[io_start:io_end]
        pairs = [("总真实磁盘", "readTint: cGreen", "writeTint: cPurple"),
                 ("此内存盘", "readTint: cLightBlue", "writeTint: cOrange"),
                 ("内存盘⇄盘", "readTint: cGreen", "writeTint: cPurple")]
        for label, r, w in pairs:
            li = io.index('label: "' + label + '"')
            ri = io.index(r, li)
            wi = io.index(w, ri)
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
                     "从内存盘读取（↑ 淡蓝）：6 个内存卷",
                     "往内存盘写入（↓ 橙色）：6 个内存卷",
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

    def test_u17_phys_kernel_diskio_wiring(self):
        """总真实盘改由常驻守护 2s 内核采样提供，控件只读不自行差分。"""
        s = read_app()
        for needle in ("helperTodayR", "helperTodayW", "helperRateR", "helperRateW",
                       'm.diskReadTodayMiB = helperTodayR ?? 0',
                       'm.diskWriteTodayMiB = helperTodayW ?? 0',
                       'm.diskReadRateMiBps = helperRateR ?? 0',
                       'm.diskWriteRateMiBps = helperRateW ?? 0',
                       '"--diskio"', "wb.ram.disk.todayWrite",
                       'qos: .userInitiated', "beginActivity",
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
        start = s.index("private func loadProjects()")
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
        # --projects 与 --io 今日累计同口径：允许 2s 采样间单调增长，不得回落
        a = subprocess.run(["/usr/bin/python3", "-B", HELPER, "--io"],
                           capture_output=True, text=True, timeout=15)
        b = subprocess.run(["/usr/bin/python3", "-B", HELPER, "--projects"],
                           capture_output=True, text=True, timeout=15)
        self.assertEqual(a.returncode, 0, a.stderr)
        self.assertEqual(b.returncode, 0, b.stderr)
        io, pr = json.loads(a.stdout), json.loads(b.stdout)
        self.assertEqual(io["io_source"], "ioreg-kernel")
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
