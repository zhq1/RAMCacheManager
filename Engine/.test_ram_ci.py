#!/usr/bin/env python3
"""CI 工作流与推送前契约脚本的源码契约回归。"""
import ast
import importlib.util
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
