#!/usr/bin/env python3
"""新增能力测试：活跃 swap 防线、动态内存、目录知识库、自优化日志、安装/自动更新。"""
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENGINE = os.path.join(ROOT, "Engine")


def read(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


def load_engine(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ENGINE, filename))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class TestActiveSwapAndMemoryGuard(unittest.TestCase):
    def setUp(self):
        self.mg = load_engine("mg_nf", ".ram_memguard.py")
        self.env_keys = ("WB_RAM_MEM_PHYS_MIB", "WB_RAM_MEM_AVAIL_MIB",
                         "WB_RAM_MEM_SWAP_USED_MIB", "WB_RAM_MEM_SWAPOUT_PPS",
                         "WB_RAM_MEM_SWAPIN_PPS", "WB_RAM_MEMGUARD_STATE")
        self.old = {k: os.environ.get(k) for k in self.env_keys}

    def tearDown(self):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _set(self, **kw):
        base = {"WB_RAM_MEM_PHYS_MIB": "16384", "WB_RAM_MEM_AVAIL_MIB": "7000",
                "WB_RAM_MEM_SWAP_USED_MIB": "0", "WB_RAM_MEM_SWAPOUT_PPS": "0",
                "WB_RAM_MEM_SWAPIN_PPS": "0"}
        base.update({k: str(v) for k, v in kw.items()})
        os.environ.update(base)

    def test_f01_swap_used_is_not_active_swap(self):
        self._set(WB_RAM_MEM_SWAP_USED_MIB=2800)
        ok, info = self.mg.allow_grow(256)
        self.assertTrue(ok, info)
        self.assertEqual(info["level"], "NORMAL")
        self.assertFalse(info["swap_active"])
        self.assertEqual(info["swap_used_mib"], 2800.0)
        # 正在频繁换出才拦截，并说明是活跃 swap
        self._set(WB_RAM_MEM_SWAP_USED_MIB=2800, WB_RAM_MEM_SWAPOUT_PPS=300)
        ok2, info2 = self.mg.allow_grow(256)
        self.assertFalse(ok2, info2)
        self.assertTrue(info2["swap_active"])
        self.assertIn("swap", info2["reason"])
        self.assertEqual(info2["level"], "PRESSURE")
        # 单次 >=32MiB/s 直接 CRITICAL
        self._set(WB_RAM_MEM_SWAPOUT_PPS=10000)
        self.assertEqual(self.mg.level(), "CRITICAL")

    def test_f02_delta_swap_rate_from_vm_stat_counters(self):
        td = tempfile.mkdtemp(prefix="ram-mg-")
        st = os.path.join(td, "swap.json")
        # 首次采样只记基线，不因历史累计换出判定活跃
        s0 = {"ts": 1000.0, "swapouts": 10000, "swapins": 100, "busy_streak": 0}
        with open(st, "w") as f:
            json.dump(s0, f)
        os.environ["WB_RAM_MEMGUARD_STATE"] = st
        self._set(WB_RAM_MEM_SWAPOUT_PPS="")
        # 直接构造 sample 逻辑不易控时：验证解析器与 _active_swap 判定
        s = dict(s0, phys_mib=16384, avail_mib=7000, swap_rate_valid=True,
                 swapout_pps=200.0, swapout_mibps=0.78, swap_busy_streak=1)
        self.assertEqual(self.mg.level(s), "PRESSURE")
        s["swapout_pps"] = 0.0; s["swapout_mibps"] = 0.0
        self.assertEqual(self.mg.level(s), "NORMAL")
        # 连续两次换出 -> 持续换出 CRITICAL
        s2 = dict(s, swap_rate_valid=True, swapout_pps=200.0, swapout_mibps=0.78,
                  swap_busy_streak=2)
        self.assertEqual(self.mg.level(s2), "CRITICAL")

    def test_f03_shell_guard_uses_active_swap_not_used(self):
        script = os.path.join(ROOT, "Scripts", "chrome_ram_disk.sh")
        td = tempfile.mkdtemp(prefix="ram-sh-")
        env = dict(os.environ)
        env.update({"WB_RAM_LEARN": "0", "WB_RAM_TEST_NO_CHROME": "1",
                    "WB_RAM_MNT": os.path.join(td, "mnt"),
                    "WB_RAM_STATE_FILE": os.path.join(td, "state"),
                    "WB_RAM_HOME": td})
        os.makedirs(env["WB_RAM_MNT"], exist_ok=True)
        code = 'source "$1" testonly; read_learn; read_state; mb=$(mounted_tier_mib); echo $mb; mem_safe_limit_mib "$2" 16384'
        # 活跃换出 300 页/s -> 返回当前 mounted（不扩容）
        env["WB_RAM_SWAP_OUT_PPS"] = "300"
        r = subprocess.run(["/bin/bash", "-c", code, "bash", script, "7000"],
                           capture_output=True, text=True, env=env, timeout=20)
        lines = (r.stdout.strip().splitlines() or ["-1", "-1"])
        self.assertEqual(int(lines[-1]), int(lines[0]), r.stdout + r.stderr)
        env["WB_RAM_SWAP_OUT_PPS"] = "0"
        r2 = subprocess.run(["/bin/bash", "-c", code, "bash", script, "7000"],
                            capture_output=True, text=True, env=env, timeout=20)
        lines2 = (r2.stdout.strip().splitlines() or ["-1", "-1"])
        self.assertGreater(int(lines2[-1]), 1024, r2.stdout + r2.stderr)
        txt = read(script)
        self.assertIn("swap_out_pps()", txt)
        self.assertIn("Swapouts", txt)

    def test_f04_request_capacity_clamped_by_mem_guard(self):
        td = tempfile.mkdtemp(prefix="ram-cap-")
        big = os.path.join(td, "Big")
        os.makedirs(big, exist_ok=True)
        with open(os.path.join(big, "sparse.bin"), "wb") as f:
            f.truncate(4 * 1024 ** 3)
        code = r'''
import importlib.util, json, os, sys
spec = importlib.util.spec_from_file_location("apps_cap", os.path.join(sys.argv[1], "Engine", ".ram_apps.py"))
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
# 固定物理内存口径，避免 CI 7GB runner 的 40% 上限小于本用例申请的 4GiB 而误判
m._physical_mib = lambda: 16384
t = {"key": "user_auto_t1", "name": "user/auto_t1", "src": sys.argv[2],
     "ram": os.path.join(os.environ["WB_RAM_APPS_ROOT"], "user_auto_t1"),
     "backing": os.path.join(os.environ["WB_RAM_APPS_BACKING"], "user_auto_t1")}
m._write_capacity_floor(0)
r = m.request_capacity(extra_target=t)
print(json.dumps(r, ensure_ascii=False))
'''
        env = dict(os.environ, HOME=td, WB_RAM_HOME=td, WB_RAM_MNT=os.path.join(td, "mnt"),
                   WB_RAM_APPS_ROOT=os.path.join(td, "mnt", "Apps"),
                   WB_RAM_APPS_BACKING=os.path.join(td, "bk"),
                   WB_RAM_MEM_PHYS_MIB="16384", WB_RAM_MEM_AVAIL_MIB="1400",
                   WB_RAM_MEM_SWAPOUT_PPS="0", WB_RAM_MEM_SWAPIN_PPS="0",
                   WB_RAM_MEM_SWAP_USED_MIB="2500")
        r = subprocess.run(["/usr/bin/python3", "-I", "-B", "-c", code, ROOT, big],
                           capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        d = json.loads(r.stdout)
        self.assertIn("mem_guard", d)
        self.assertEqual(d["floor_mib"], 0)
        self.assertEqual(d["cap_mib"], 0)
        self.assertTrue(d["over_cap"])
        # 可用内存充足时（即便 swap used 高）仍允许按需申请
        env["WB_RAM_MEM_AVAIL_MIB"] = "9000"
        env["WB_RAM_HOME"] = os.path.join(td, "home2")
        env["WB_RAM_SETTINGS"] = os.path.join(td, "home2", "settings.json")
        os.makedirs(env["WB_RAM_HOME"], exist_ok=True)
        r2 = subprocess.run(["/usr/bin/python3", "-I", "-B", "-c", code, ROOT, big],
                            capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        d2 = json.loads(r2.stdout)
        self.assertGreaterEqual(d2["floor_mib"], 4096, d2)
        self.assertLessEqual(d2["floor_mib"], d2["cap_mib"])


class TestDirKnowledgeAndAppDelivery(unittest.TestCase):
    def test_f05_dir_kb_builtin_specific_and_fallback(self):
        kb = load_engine("kb_nf", ".ram_dir_kb.py")
        a = kb.lookup(os.path.expanduser("~/Library/Caches/pip"), "pip", ".whl", "压缩包")
        self.assertEqual(a["source"], "builtin")
        self.assertIn("缓存", a["purpose"])
        b = kb.lookup(os.path.expanduser("~/Library/Application Support/Google/Chrome/Default/Cache"), "Cache")
        self.assertIn("浏览器", b["purpose"])
        c = kb.lookup(os.path.expanduser("~/.workbuddy/projects"), "projects")
        self.assertIn("会话", c["purpose"])
        self.assertIn("用户数据", c["purpose"])
        d = kb.lookup("/Users/example/Library/Application Support/SomeApp", "SomeApp")
        self.assertIn("应用持久数据", d["purpose"])
        e = kb.lookup("/Users/x/weird_abc_qqq", "weird_abc_qqq", "", "未知类型")
        self.assertEqual(e["confidence"], "low")
        self.assertNotIn("盲猜", e["purpose"])
        # 在线检索仅在未命中且显式开启时触发；失败静默回退
        calls = []
        orig = kb.online_lookup
        kb.online_lookup = lambda q, timeout=2.5: calls.append(q) or {
            "text": "Temporary files used by foo app cache", "source": "duckduckgo"}
        try:
            off = kb.explain_with_online("/Users/x/weirddir_abc", "weirddir_abc", forced=False)
            self.assertEqual(off["source"], "none")
            self.assertEqual(calls, [])
            on = kb.explain_with_online("/Users/x/weirddir_abc", "weirddir_abc", forced=True)
            self.assertEqual(on["source"], "online")
            self.assertIn("Temporary files", on["purpose"])
            self.assertEqual(len(calls), 1)
        finally:
            kb.online_lookup = orig
        su = read(os.path.join(ENGINE, ".ram_smart_update.py"))
        for needle in ("wb_sf_kb", "kb_source", "kb_recommendation", "知识库说明"):
            self.assertIn(needle, su, needle)

    def test_f06_supervised_daemon_logs_off_by_default(self):
        sw = read(os.path.join(ROOT, "Sources", "App", "DaemonSupervisor.swift"))
        self.assertIn("FileHandle.nullDevice", sw)
        self.assertIn('environment["WB_RAM_SUPERVISED_LOG"] == "1"', sw)
        self.assertIn("seekToEndOfFile()", sw)
        # 重启/更新后清理上次遗留子守护，防止双份守护；PID 复用时须命令行匹配才允许终止
        for needle in ("supervised_pids.json", "cleanupStaleDaemons", "commandLine(of:",
                       "cmd.contains(mk)", "persistPidsLocked", "removeItem(atPath: pidFile)"):
            self.assertIn(needle, sw, needle)

    def test_f07_install_to_applications_and_autoupdate(self):
        sh = read(os.path.join(ROOT, "Scripts", "内存盘.command"))
        for needle in ("/Applications/RAMCacheManager.app", "autoupdate)",
                       "local.wb.ram-autoupdate.plist", "git merge --ff-only",
                       "${old:0:8} -> ${new:0:8}"):
            self.assertIn(needle, sh, needle)
        pl = read(os.path.join(ROOT, "LaunchAgents", "local.wb.ram-autoupdate.plist"))
        self.assertIn("<integer>21600</integer>", pl)
        self.assertIn("__REPO__/Scripts/内存盘.command", pl)
        self.assertIn("<string>autoupdate</string>", pl)
        # 自动更新脚本必须可被 bash 解析
        r = subprocess.run(["/bin/bash", "-n", os.path.join(ROOT, "Scripts", "内存盘.command")],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_f08_single_canonical_install_no_duplicate_app(self):
        """回归：安装入口必须统一到规范安装路径，禁止仓库 build/Release 副本成为第二个 App/实例。"""
        sh = read(os.path.join(ROOT, "Scripts", "内存盘.command"))
        inst = read(os.path.join(ROOT, "Scripts", "安装.command"))
        for needle in ("installed_app_path()", "stop_all_ramcache_instances",
                       "remove_staging_app()", "refresh_launch_services()"):
            self.assertIn(needle, sh, needle)
        # 安装脚本不得再把 LaunchAgent 指向仓库构建暂存副本，必须走 ui install（复制到规范路径）
        self.assertNotIn("s|__APP__|$APP|g", inst)
        self.assertIn('bash "$REPO/Scripts/内存盘.command" ui install', inst)
        # ui start 不得直接打开仓库构建副本，避免与已安装副本双开
        self.assertNotIn('open -g "$app"', sh)
        # 设置页「开机自启」由 App 传入实际运行 bundle 路径，禁止引擎默认回写仓库路径
        core = read(os.path.join(ROOT, "Sources", "App", "RamMonitorCore.swift"))
        self.assertIn('out["WB_RAM_APP_BUNDLE"] = Bundle.main.bundleURL.path', core)
        # 两个安装入口必须语法合法
        for f in ("内存盘.command", "安装.command"):
            r = subprocess.run(["/bin/bash", "-n", os.path.join(ROOT, "Scripts", f)],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
