#!/usr/bin/env python3
"""CI 工作流与推送前契约脚本的源码契约回归。"""
import ast
import importlib.util
import json
import os
import re
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKFLOW = os.path.join(ROOT, ".github", "workflows", "retry-macos.yml")
SCRIPT = os.path.join(ROOT, "Scripts", "推送前契约回归.command")
UI_TESTS = os.path.join(ROOT, "Engine", ".test_ram_ui.py")


class TestRetryWorkflowCapacityOnly(unittest.TestCase):
    def test_retry_workflow_only_retries_capacity_annotations(self):
        src = open(WORKFLOW, encoding="utf-8").read()
        self.assertIn("checks: read", src)
        self.assertIn("attempts/{attempt}/jobs", src)
        self.assertIn("/annotations", src)
        for marker in ("runner_id", "steps", "annotation_level", "manual-cancel",
                       "unsupported-config", "non-capacity-failure", "capacity_re"):
            self.assertIn(marker, src, marker)
        self.assertNotIn("runner_missing", src)
        self.assertNotIn("jobs targeti", src)  # 不依赖成功/取消都存在的 notice
        self.assertIn("run_attempt < 4", src)

    def test_pre_push_contract_subset_names_exist_and_are_source_only(self):
        script = open(SCRIPT, encoding="utf-8").read()
        self.assertIn("WB_RAM_CONTRACT_ONLY=1", script)
        names = re.findall(r'"(Test\w+\.test_\w+)"', script)
        self.assertGreaterEqual(len(names), 60, len(names))
        self.assertEqual(len(names), len(set(names)), "契约子集不得重复")
        tree = ast.parse(open(UI_TESTS, encoding="utf-8").read())
        classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
        for full in names:
            cls_name, method = full.split(".", 1)
            cls = classes.get(cls_name)
            self.assertIsNotNone(cls, full)
            node = next((n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == method), None)
            self.assertIsNotNone(node, full)
            calls = {n.func.attr for n in ast.walk(node) if isinstance(n, ast.Call)
                     and isinstance(n.func, ast.Attribute)}
            used = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
            for bad_call in ("run", "check_output", "Popen", "mkdtemp", "TemporaryDirectory",
                             "write", "symlink", "unlink", "rmtree", "load_helper"):
                self.assertNotIn(bad_call, calls, f"{full} 非纯源码契约: .{bad_call}")
            for bad_name in ("BIN", "tempfile", "subprocess", "_tmp"):
                self.assertNotIn(bad_name, used, f"{full} 非纯源码契约: {bad_name}")

    def test_pre_push_script_shell_syntax_and_executable(self):
        self.assertTrue(os.access(SCRIPT, os.X_OK))
        r = subprocess.run(["bash", "-n", SCRIPT], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_ram_ui_base_compiles_per_class_and_cleans_up(self):
        src = open(UI_TESTS, encoding="utf-8").read()
        base = src.split("class RamUiTestBase(unittest.TestCase):", 1)[1].split(
            "class TestRamUiContracts(RamUiTestBase):", 1)[0]
        self.assertIn('cls._tmp = tempfile.mkdtemp(prefix="ramcm-ui-")', base)
        self.assertIn("shutil.rmtree(cls._tmp, ignore_errors=True)", base)
        self.assertNotIn("_SHARED_BIN", src)
        self.assertNotIn("atexit", base)

    def test_ci_complete_regression_script_covers_u119_u154_u162(self):
        script_path = os.path.join(ROOT, "Scripts", "CI完整回归.command")
        self.assertTrue(os.access(script_path, os.X_OK))
        script = open(script_path, encoding="utf-8").read()
        self.assertIn("unset WB_RAM_CONTRACT_ONLY", script)
        self.assertNotIn("export WB_RAM_CONTRACT_ONLY=1", script)
        self.assertIn("--full", script)
        self.assertIn("Engine/.test_*.py", script)
        names = re.findall(r'"(Test\w+\.test_\w+)"', script)
        expected = [
            "TestDailySmartUpdate.test_u119_cli_and_ui_settings_for_daily_smart_update",
            "TestAppearanceCustomizationAndPerf.test_u154_tab_switch_repaint_and_lazy_list_optimizations",
            "TestNightlySmartSubdivPortability.test_u162_nightly_smart_update_gate_and_manual_bypass",
        ]
        self.assertEqual(names, expected)
        tree = ast.parse(open(UI_TESTS, encoding="utf-8").read())
        classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
        for full in expected:
            cls_name, method = full.split(".", 1)
            cls = classes.get(cls_name)
            self.assertIsNotNone(cls, full)
            self.assertTrue(any(isinstance(n, ast.FunctionDef) and n.name == method for n in cls.body), full)
        r = subprocess.run(["bash", "-n", script_path], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


    def test_all_production_copytree_calls_ignore_hfs_noise(self):
        """全局逐实例检查：所有生产 copytree 跳过 HFS 不可读隐藏目录，避免 PermissionError。"""
        engine = os.path.join(ROOT, "Engine")
        files = sorted(f for f in os.listdir(engine)
                       if f.startswith(".ram_") and f.endswith(".py") and not f.startswith(".test_"))
        self.assertGreaterEqual(len(files), 20)
        checked = 0
        for name in files:
            tree = ast.parse(open(os.path.join(engine, name), encoding="utf-8").read())
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fn = node.func
                if not isinstance(fn, ast.Attribute) or fn.attr != "copytree":
                    continue
                checked += 1
                kw = {k.arg: k.value for k in node.keywords}
                self.assertIn("ignore", kw, f"{name}:{node.lineno} 未设置 ignore")
                seg = ast.get_source_segment(open(os.path.join(engine, name), encoding="utf-8").read(), kw["ignore"]) or ""
                self.assertIn(".TemporaryItems", seg, f"{name}:{node.lineno} 未排除 .TemporaryItems")
                self.assertIn(".Trashes", seg, f"{name}:{node.lineno} 未排除 .Trashes")
        self.assertGreaterEqual(checked, 8, checked)

    def test_p1_log_denoise_and_backoff_contracts(self):
        social = open(os.path.join(ROOT, "Engine", ".ram_social.py"), encoding="utf-8").read()
        hw = social.split("def clean_all_high_water():", 1)[1].split("def pending_migrate_keys():", 1)[0]
        self.assertIn("if mb >= 0.1:", hw)
        self.assertIn("log_throttled(\"high_water_\"", hw)
        self.assertIn("interval=600", hw)
        self.assertIn('log_throttled("live_resize_" + r["key"],', social)
        self.assertIn('"LIVE_RESIZE_SKIP %s %s" % (r["key"], why), interval=1800', social)
        apps = open(os.path.join(ROOT, "Engine", ".ram_apps.py"), encoding="utf-8").read()
        sw = apps.split("def partition_switch_tick(", 1)[1].split("def daemon(", 1)[0]
        for marker in ("_PARTITION_SWITCH_FAIL_STREAK", "_PARTITION_SWITCH_FAIL_MAX_COOLDOWN",
                       "2 ** min(streak, 3)", "_PARTITION_SWITCH_FAIL_STREAK[app] = 0"):
            self.assertIn(marker, sw, marker)
        self.assertNotIn('log_throttled("switch_fail_"', sw)

    def test_shared_volume_name_and_switch_script_safety(self):
        """卷名统一为 RAMcache；切卷脚本必须占用门禁、迁移数据、重写软链且禁止强杀。"""
        with open(os.path.join(ROOT, "Scripts", "chrome_ram_disk.sh"), encoding="utf-8") as f:
            self.assertIn('VOL="${WB_RAM_VOLUME_NAME:-RAMcache}"', f.read())
        with open(os.path.join(ROOT, "Sources", "App", "RamMonitorCore.swift"), encoding="utf-8") as f:
            self.assertIn('let vol = (env["WB_RAM_VOLUME_NAME"]?.isEmpty == false) ? env["WB_RAM_VOLUME_NAME"]! : "RAMcache"',
                          f.read())
        # 一次性切卷脚本已归档移除；保留卷名/核心脚本安全约束
        self.assertIn("RAMcache", open(os.path.join(ROOT, "Scripts", "chrome_ram_disk.sh"), encoding="utf-8").read())
        # cmd_ext 扩展 ID 必须按 Chrome 首选项动态解析，固定 ID 仅作无法匹配时的回退
        ext_sh = open(os.path.join(ROOT, "Scripts", "内存盘.command"), encoding="utf-8").read()
        seg = ext_sh.split("cmd_ext()", 1)[1].split("cmd_agent_hud()", 1)[0]
        for marker in ("Secure Preferences", "pinned_extensions", "loaded_paths", "动态解析",
                       "os.path.realpath(deploy_dir)", "print(fallback)"):
            self.assertIn(marker, seg, marker)

    def test_build_date_display_converts_utc_to_local(self):
        """CI 写 UTC 编译时间，UI 展示层必须换算为本机时区（北京时间）。"""
        with open(os.path.join(ROOT, "Sources", "App", "RamMonitorCore.swift"), encoding="utf-8") as f:
            src = f.read()
        fn = src.split("static func localizedBuildDate(", 1)[1].split("static var buildDate:", 1)[0]
        for marker in ('hasSuffix(" UTC")', "String(s.dropLast(4))",
                       "TimeZone(secondsFromGMT: 0)", "TimeZone.current", "en_US_POSIX"):
            self.assertIn(marker, fn, marker)
        bd = src.split("static var buildDate:", 1)[1].split("static var summary:", 1)[0]
        self.assertIn("return localizedBuildDate(raw)", bd)
        self.assertIn('WB_RAM_UI_SELFTEST_BUILD_DATE', src)
        self.assertIn('SELFTEST_BUILD_DATE " + AppBuildInfo.summary', src)

    def test_duplicate_mount_guard_covers_shared_and_volatile_volumes(self):
        """重复挂载守卫必须逐实例覆盖共享卷与独立可变卷，且挂可变卷前先守卫。"""
        with open(os.path.join(ROOT, "Scripts", "chrome_ram_disk.sh"), encoding="utf-8") as f:
            src = f.read()
        guard = src.split("guard_duplicate_mounts() {", 1)[1].split("# 挂载为 nobrowse", 1)[0]
        self.assertIn('for mp in "$MNT" "$VOLATILE_MNT"; do', guard)
        self.assertIn('duplicate_mount_count "$mp"', guard)
        volatile = src.split("ensure_volatile_volume() {", 1)[1].split("# 把仍在共享卷上的", 1)[0]
        self.assertIn("guard_duplicate_mounts || return 1", volatile)
        for fn in ("mount_ram() {", "resize_ram() {"):
            body = src.split(fn, 1)[1].split("\n}\n", 1)[0]
            self.assertIn("guard_duplicate_mounts || return 1", body, fn)

    def test_self_heal_wired_to_startup_and_periodic(self):
        """统一自纠错必须挂接启动与定期入口，且禁止强杀/强制卸载。"""
        with open(os.path.join(ROOT, "Resources", "daemon_manifest.json"), encoding="utf-8") as f:
            m = json.load(f)
        self.assertIn(["--self-heal"], [c.get("args") for c in m["startup"]])
        self.assertIn(["--self-heal"], [c.get("args") for c in m["periodic"]])
        with open(os.path.join(ROOT, "Engine", ".ram_selfheal.py"), encoding="utf-8") as f:
            sh = f.read()
        for h in ("H01", "H02", "H03", "H04", "H05", "H06", "H07", "H08"):
            self.assertIn('"%s"' % h, sh, h)
        code = re.sub(r'""".*?"""', "", sh, flags=re.S)
        code = "\n".join(l for l in code.splitlines()
                         if l.strip() and not l.strip().startswith("#"))
        for forbidden in ("kill -9", "SIGKILL", "detach -force", "'-force'", '"-force"'):
            self.assertNotIn(forbidden, code, forbidden)
        with open(os.path.join(ROOT, "Engine", ".ram_ui_data.py"), encoding="utf-8") as f:
            ui = f.read()
        self.assertIn('p.add_argument("--self-heal", action="store_true")', ui)
        self.assertIn("if a.self_heal:", ui)

    def test_partitions_card_shows_only_mounted_volumes(self):
        """程序卷卡片只渲染实际挂载（占真实内存）的卷，released 卷不得显示 0B/容量条误导。"""
        with open(os.path.join(ROOT, "Sources", "App", "RamMonitorCore.swift"), encoding="utf-8") as f:
            src = f.read()
        self.assertIn("ForEach(p.volumes.filter { $0.mounted })", src)


    def test_c23_adaptive_grain_shell_python_parity(self):
        """1MiB 起自适应档位：shell 与 Python 逐点一致，且所有核心护栏 <=1MiB。"""
        import importlib.util
        spec = importlib.util.spec_from_file_location("wb_grain_pm", os.path.join(ROOT, "Engine", ".ram_partitions.py"))
        pm = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pm)
        vals = (0, 1, 5, 12, 16, 17, 40, 64, 65, 130, 256, 257, 600, 1024, 1025, 3000)
        out = subprocess.run(["/bin/bash", "-c",
                              'source "$1" testonly; for n in "$@"; do :; done; '
                              'for n in 0 1 5 12 16 17 40 64 65 130 256 257 600 1024 1025 3000; '
                              'do printf "%s=%s\n" "$n" "$(ceil_tier "$n")"; done',
                              "bash", os.path.join(ROOT, "Scripts", "chrome_ram_disk.sh")],
                             capture_output=True, text=True, timeout=10)
        self.assertEqual(out.returncode, 0, out.stderr)
        got = dict(l.split("=") for l in out.stdout.strip().splitlines() if "=" in l)
        for n in vals:
            with self.subTest(n=n):
                self.assertEqual(int(got[str(n)]), pm.adaptive_tier_mib(n))
        self.assertEqual(pm.MIN_VOL_MIB, 1)
        self.assertEqual(pm.FREE_RESERVE_MIB, 1)
        self.assertEqual(pm.adaptive_step_mib(5), 1)
        self.assertEqual(pm.adaptive_step_mib(300), 8)


if __name__ == "__main__":
    unittest.main(verbosity=2)
