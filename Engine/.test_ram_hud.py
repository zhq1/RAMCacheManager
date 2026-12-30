#!/usr/bin/env python3
"""右上角缓存/内存盘状态浮层单元测试。运行: python3 -B Engine/.test_ram_hud.py"""
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SPEC = importlib.util.spec_from_file_location("ram_hud", os.path.join(HERE, ".ram_hud.py"))
rh = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(rh)


def read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class RamHudTest(unittest.TestCase):

    def test_format_text_mounted(self):
        m = {"ram_mounted": True, "ram_total_mib": 128, "ram_avail_mib": 122,
             "cache_mib": 2, "disk_avail_mib": 30000, "mem_avail_mib": 6451}
        t = rh.format_text(m)
        self.assertIn("缓存 2 MiB", t)
        self.assertIn("内存盘剩余 122 MiB / 128 MiB", t)
        self.assertIn("可用内存 6.3 GiB", t)

    def test_format_text_unmounted(self):
        m = {"ram_mounted": False, "ram_total_mib": 0, "ram_avail_mib": 0,
             "cache_mib": 12, "disk_avail_mib": 30720, "mem_avail_mib": 4096}
        t = rh.format_text(m)
        self.assertIn("缓存 12 MiB", t)
        self.assertIn("内存盘未启用", t)
        self.assertIn("磁盘剩余 30.0 GiB", t)

    def test_fmt_size_boundary(self):
        self.assertEqual(rh.fmt_size(1023), "1023 MiB")
        self.assertEqual(rh.fmt_size(1024), "1.0 GiB")
        self.assertEqual(rh.fmt_size(0), "0 MiB")

    def test_collect_metrics_no_exception(self):
        m = rh.collect_metrics()
        for k in ("ram_mounted", "ram_total_mib", "ram_avail_mib", "cache_mib",
                  "disk_avail_mib", "mem_avail_mib", "chrome_running", "ram_active", "cache_dir"):
            self.assertIn(k, m)
        self.assertIsInstance(m["ram_active"], bool)
        self.assertIsInstance(rh.format_text(m), str)

    def test_chrome_cache_status_fields(self):
        s = rh.chrome_cache_status()
        self.assertEqual(set(s), {"chrome_running", "ram_active", "cache_dir"})
        if s["ram_active"]:
            self.assertTrue(os.path.normpath(s["cache_dir"]).startswith(os.path.normpath(rh.MNT)))

    def test_df_mib_bad_path(self):
        self.assertEqual(rh.df_mib("/nonexistent/wb/path"), (0, 0, 0))

    def test_du_mib_bad_path(self):
        self.assertEqual(rh.du_mib("/nonexistent/wb/path"), 0)

    def test_hud_js_shadow_dom_and_position(self):
        js = rh.hud_js("缓存 2 MiB | 内存盘剩余 122 MiB")
        self.assertIn("attachShadow", js)
        self.assertIn("position:fixed;top:8px;right:8px", js)
        self.assertIn("pointer-events:none", js)
        self.assertIn("z-index:2147483647", js)
        self.assertIn("'wb-ram-hud'", js)
        self.assertIn("缓存 2 MiB", js)

    def test_hud_js_escapes_text(self):
        js = rh.hud_js('a "b" <c>')
        self.assertIn(json.dumps('a "b" <c>', ensure_ascii=False), js)

    def test_inject_once_no_server_safe(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        self.assertEqual(rh.inject_once(port, "test"), 0)

    def test_discover_ports_no_exception(self):
        ports = rh.discover_ports()
        self.assertIsInstance(ports, list)
        for p in ports:
            self.assertIsInstance(p, int)

    def test_ram_disk_port_subcommand(self):
        s = read("Scripts/chrome_ram_disk.sh")
        self.assertIn("port) debug_port ;;", s)
        self.assertIn("[ensure|trim|status|plan|port|clear]", s)
        self.assertIn("--remote-debugging-port=", s)

    def test_installer_enables_debug_port_and_hud(self):
        s = read("Scripts/内存盘.command")
        self.assertIn('"$ENGINE"', s)
        self.assertIn('Engine/.ram_hud.py', s)
        self.assertIn("WB_RAM_HOME", s)
        sh = read("Scripts/chrome_ram_disk.sh")
        self.assertIn("--remote-debugging-port=", sh)
        self.assertIn("ensure_hud()", sh)

    def test_extension_targets_hud_port(self):
        s = read("Scripts/Chrome缓存状态扩展/service_worker.js")
        self.assertIn("127.0.0.1:18923/metrics", s)
        self.assertIn("<string>--daemon</string>", read("LaunchAgents/local.wb.ram-hud.plist"))
        self.assertNotIn("Chrome账户配置", read("LaunchAgents/local.wb.ram-hud.plist"))

    def test_volume_label_name(self):
        m = {"ram_mounted": True, "ram_total_mib": 128, "ram_avail_mib": 122,
             "cache_mib": 6, "disk_avail_mib": 30000, "mem_avail_mib": 6451}
        name = rh.volume_label(m)
        self.assertEqual(name, "已用 6 MiB · 剩余 122 MiB（共 128 MiB）.txt")
        self.assertNotIn("/", name)

    def test_sync_volume_label_unmounted_safe(self):
        self.assertEqual(rh.sync_volume_label({}, "/nonexistent/wb/mnt"), "")

    def test_sync_volume_label_rename_only(self):
        import tempfile
        m1 = {"ram_mounted": True, "ram_total_mib": 128, "ram_avail_mib": 122}
        m2 = {"ram_mounted": True, "ram_total_mib": 128, "ram_avail_mib": 120}
        with tempfile.TemporaryDirectory() as d:
            n1 = rh.sync_volume_label(m1, d)
            self.assertEqual(n1, "已用 6 MiB · 剩余 122 MiB（共 128 MiB）.txt")
            self.assertEqual(os.listdir(d), [n1])
            self.assertEqual(os.path.getsize(os.path.join(d, n1)), 0)
            n2 = rh.sync_volume_label(m1, d)
            self.assertEqual(n2, n1)
            n3 = rh.sync_volume_label(m2, d)
            self.assertEqual(n3, "已用 8 MiB · 剩余 120 MiB（共 128 MiB）.txt")
            self.assertEqual(os.listdir(d), [n3])

    def test_inject_once_over_fake_cdp(self):
        """内存起最小 CDP 服务，验证 addScriptToEvaluateOnNewDocument + Runtime.evaluate 送达。"""
        import base64
        import hashlib
        import socketserver
        import struct
        import threading

        got = []

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                s = self.request
                s.settimeout(3)
                buf = b""
                while b"\r\n\r\n" not in buf:
                    buf += s.recv(4096)
                head, rest = buf.split(b"\r\n\r\n", 1)
                key = [l.split(b":", 1)[1].strip() for l in head.split(b"\r\n")
                       if l.lower().startswith(b"sec-websocket-key:")][0]
                accept = base64.b64encode(hashlib.sha1(
                    key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest()).decode()
                s.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                           "Connection: Upgrade\r\nSec-WebSocket-Accept: %s\r\n\r\n" % accept).encode()
                          + rest)
                rbuf = rest
                while True:
                    while len(rbuf) < 2:
                        c = s.recv(4096)
                        if not c:
                            return
                        rbuf += c
                    b1, b2 = rbuf[0], rbuf[1]
                    n = b2 & 0x7F
                    p = 2
                    if n == 126:
                        while len(rbuf) < 4:
                            rbuf += s.recv(4096)
                        n = struct.unpack(">H", rbuf[2:4])[0]
                        p = 4
                    while len(rbuf) < p + n + 4:
                        c = s.recv(4096)
                        if not c:
                            return
                        rbuf += c
                    mask = rbuf[p:p + 4]
                    data = bytes(b ^ mask[i % 4] for i, b in enumerate(rbuf[p + 4:p + 4 + n]))
                    rbuf = rbuf[p + 4 + n:]
                    obj = json.loads(data.decode("utf-8"))
                    got.append(obj)
                    resp = json.dumps({"id": obj["id"], "result": {"result": {"value": "ok"}}}).encode()
                    s.sendall(bytes([0x81, len(resp)]) + resp)

        # 起最小 WebSocket 服务，monkeypatch cdp_pages 指向该 target
        ws_srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        ws_srv.daemon_threads = True
        threading.Thread(target=ws_srv.serve_forever, daemon=True).start()
        ws_port = ws_srv.server_address[1]
        orig = rh.cdp_pages
        rh.cdp_pages = lambda port, timeout=2: [{"type": "page",
            "webSocketDebuggerUrl": "ws://127.0.0.1:%d/devtools/page/t1" % ws_port}]
        try:
            injected = set()
            n = rh.inject_once(19999, "缓存 2 MiB", injected)
            self.assertEqual(n, 1)
            self.assertEqual(len(injected), 1)
            methods = [o.get("method") for o in got]
            self.assertIn("Page.addScriptToEvaluateOnNewDocument", methods)
            self.assertIn("Runtime.evaluate", methods)
            evals = [o["params"]["expression"] for o in got if o.get("method") == "Runtime.evaluate"]
            self.assertTrue(any("缓存 2 MiB" in e for e in evals))
            # 第二轮复用 injected，不再重复注入新文档脚本
            n2 = rh.inject_once(19999, "缓存 3 MiB", injected)
            self.assertEqual(n2, 1)
            self.assertEqual(len([o for o in got if o.get("method") == "Page.addScriptToEvaluateOnNewDocument"]), 1)
        finally:
            rh.cdp_pages = orig
            ws_srv.shutdown()
            ws_srv.server_close()

    def test_desktop_label_and_sync(self):
        import tempfile
        m1 = {"ram_mounted": True, "ram_total_mib": 128, "ram_avail_mib": 122}
        m2 = {"ram_mounted": True, "ram_total_mib": 128, "ram_avail_mib": 120}
        self.assertEqual(rh.desktop_label(m1), "已用6 剩122.txt")
        with tempfile.TemporaryDirectory() as d:
            n1 = rh.sync_desktop_label(m1, d)
            self.assertEqual(n1, "已用6 剩122.txt")
            self.assertEqual(os.listdir(d), [n1])
            self.assertEqual(os.path.getsize(os.path.join(d, n1)), 0)
            n2 = rh.sync_desktop_label(m2, d)
            self.assertEqual(n2, "已用8 剩120.txt")
            self.assertEqual(os.listdir(d), [n2])
            # 旧长文件名自动更名，不残留
            with open(os.path.join(d, "RAMcache 已用 9 MiB · 剩余 119 MiB.txt"), "w"):
                pass
            n3 = rh.sync_desktop_label({"ram_total_mib": 128, "ram_avail_mib": 118}, d)
            self.assertEqual(n3, "已用10 剩118.txt")
            self.assertEqual(os.listdir(d), [n3])

    def test_desktop_sync_unmounted_safe(self):
        self.assertEqual(rh.sync_desktop_label({}, "/nonexistent/wb/desktop"), "")

    def test_http_metrics_endpoint(self):
        import time
        import urllib.request
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        srv = rh.start_http_server(port)
        if srv is None:
            self.skipTest("port unavailable")
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/metrics" % port, timeout=2) as r:
                d = json.loads(r.read().decode("utf-8"))
            self.assertIn("text", d)
            self.assertIn("缓存", d["text"])
            self.assertIn("ram_avail_mib", d)
            self.assertIn("label", d)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_extension_files_valid(self):
        ext = os.path.join(ROOT, "Scripts", "Chrome缓存状态扩展")
        manifest = json.loads(read("Scripts/Chrome缓存状态扩展/manifest.json"))
        self.assertEqual(manifest["manifest_version"], 3)
        self.assertIn("http://127.0.0.1/*", manifest["host_permissions"])
        self.assertIn("action", manifest)
        self.assertEqual(manifest["action"]["default_popup"], "popup.html")
        sw = read("Scripts/Chrome缓存状态扩展/service_worker.js")
        cs = read("Scripts/Chrome缓存状态扩展/content.js")
        self.assertIn("18923/metrics", sw)
        self.assertIn("chrome.action.setIcon", sw)
        self.assertIn("OffscreenCanvas", sw)
        self.assertIn("chrome.action.setTitle", sw)
        self.assertIn("ram_active", sw)
        self.assertIn("当前标签页缓存", read("Scripts/Chrome缓存状态扩展/popup.js"))
        # 不注入网页浮层，避免遮挡页面操作
        self.assertNotIn("pointer-events:none", cs)
        self.assertNotIn("position:fixed", cs)
        self.assertIn("chrome.runtime.reload()", cs)
        self.assertTrue(os.path.isfile(os.path.join(ext, "popup.html")))
        self.assertTrue(os.path.isfile(os.path.join(ext, "popup.js")))
        installer = os.path.join(ROOT, "Scripts", "内存盘.command")
        self.assertTrue(os.access(installer, os.X_OK))
        self.assertIn("cmd_ext()", read("Scripts/内存盘.command"))
        self.assertIn("ext)", read("Scripts/内存盘.command"))

    def test_ensure_hud_fallback(self):
        s = read("Scripts/chrome_ram_disk.sh")
        self.assertIn("ensure_hud()", s)
        self.assertIn("ensure) ensure; ensure_writeback_daemon; ensure_writeback_guard; ensure_apps_daemon; ensure_chrome_bundle; ensure_hud ;;", s)
        self.assertIn("127.0.0.1:18923/metrics", s)
        self.assertIn("BASH_SOURCE", s)
        self.assertTrue(os.path.isfile(os.path.join(ROOT, "LaunchAgents", "local.wb.ram-hud.plist")))

    def test_standalone_launchagents_are_decoupled(self):
        agent = read("LaunchAgents/local.wb.ram-hud.plist")
        self.assertIn("Engine/.ram_hud.py", agent)
        self.assertIn("Library/Application Support/RAMCacheManager/logs", agent)
        self.assertNotIn("Chrome账户配置", agent)

    def test_collect_metrics_shared_volume_fields(self):
        m = rh.collect_metrics()
        for k in ("ram_used_mib", "ram_other_mib", "ram_peak_total_mib",
                  "ram_peak_other_mib", "chrome_cache_limit_mib"):
            self.assertIn(k, m)
        self.assertGreaterEqual(m["ram_used_mib"], 0)
        self.assertGreaterEqual(m["ram_other_mib"], 0)
        self.assertGreaterEqual(m["chrome_cache_limit_mib"], 0)

    def test_format_text_shared_usage(self):
        m = {"ram_mounted": True, "ram_total_mib": 128, "ram_avail_mib": 57,
             "cache_mib": 2, "ram_other_mib": 69, "disk_avail_mib": 30000,
             "mem_avail_mib": 4096}
        t = rh.format_text(m)
        self.assertIn("Chrome缓存 2 MiB", t)
        self.assertIn("其它 69 MiB", t)
        self.assertIn("内存盘剩余 57 MiB / 128 MiB", t)

    def test_chrome_cache_limit_mib(self):
        self.assertEqual(rh.chrome_cache_limit_mib(128, 4), 112)
        self.assertEqual(rh.chrome_cache_limit_mib(384, 20), 363)
        self.assertEqual(rh.chrome_cache_limit_mib(1536, 1200), 335)
        self.assertEqual(rh.chrome_cache_limit_mib(512, 100), 411)
        self.assertEqual(rh.chrome_cache_limit_mib(0, 0), 0)

    def test_ram_disk_capacity_matrix(self):
        """容量决策矩阵：C01-C07，全部走 plan 只读接口，不写 state、不改挂载。"""
        script = os.path.join(ROOT, "Scripts", "chrome_ram_disk.sh")
        cases = [
            ("C01", 64, 4, 8000, 16384, 68, 52),
            ("C02", 200, 20, 8000, 16384, 204, 183),
            ("C03", 1400, 1200, 8000, 16384, 1408, 207),
            ("C04", 64, 4, 3000, 16384, 68, 52),
            ("C05", 1000, 900, 3000, 16384, 1008, 107),
            ("C06", 1000, 0, 1000, 16384, 0, 0),
            ("C07", 1400, 100, 8000, 2048, 512, 411),
        ]
        with tempfile.TemporaryDirectory() as d:
            for cid, total, other, avail, phys, want, cache in cases:
                env = os.environ.copy()
                env.update({
                    "WB_RAM_MNT": d,
                    "WB_RAM_STATE_FILE": os.path.join(d, "state"),
                    "WB_RAM_HOME": d,
                    "WB_RAM_CAPACITY_FLOOR_MIB": "0",
                    "WB_RAM_PEAK_TOTAL_MIB": str(total),
                    "WB_RAM_PEAK_OTHER_MIB": str(other),
                    "WB_RAM_AVAIL_MIB": str(avail),
                    "WB_RAM_PHYS_MIB": str(phys),
                })
                r = subprocess.run(["bash", script, "plan"], env=env,
                                   capture_output=True, text=True, timeout=10)
                self.assertEqual(r.returncode, 0, "%s: %s" % (cid, r.stderr))
                out = dict(line.split("=", 1) for line in r.stdout.strip().splitlines()
                           if "=" in line)
                self.assertEqual(int(out["peak_total_mib"]), total, cid)
                self.assertEqual(int(out["peak_other_mib"]), other, cid)
                self.assertEqual(int(out["desired_tier_mib"]), want, cid)
                self.assertEqual(int(out["chrome_cache_limit_mib"]), cache, cid)
                self.assertFalse(os.path.exists(os.path.join(d, "state")), cid)

    def test_ram_disk_shared_source_contract(self):
        s = read("Scripts/chrome_ram_disk.sh")
        for token in ("peak_total_mib", "peak_other_mib", "WB_RAM_HEADROOM_MIB:-1", "peak_eff_mib()",
                      "resize_ram()", "/usr/bin/ditto", "plan) print_plan ;;",
                      "printf '%s\\n%s\\n' \"$MNT/Default\" \"$bytes\"",
                      "remount_nobrowse", "-o nobrowse,noowners",
                      "mount -u -o nobrowse,noowners",
                      '! -path "$MNT/.wb_runtime/*"', "peak_eff_mib()",
                      "LEARN_QUOTA_ACTION", "quota_shared_target_mib"):
            self.assertIn(token, s)
        self.assertNotIn("sample_peak() {\n  [ -d \"$MNT/Default\" ] || return 0", s)
        self.assertIn("awk 'NR==2{print $3}'", s)  # df Used 列，不是总容量
        popup = read("Scripts/Chrome缓存状态扩展/popup.js")
        self.assertIn("其它项目", popup)
        self.assertIn("缓存上限", popup)
        manifest = json.loads(read("Scripts/Chrome缓存状态扩展/manifest.json"))
        sw = read("Scripts/Chrome缓存状态扩展/service_worker.js")
        self.assertEqual(manifest["version"], "1.3.2")
        self.assertIn("const VERSION = '1.3.2'", sw)


    def test_extension_connection_resilience_and_manifest_version(self):
        """扩展断连修复：content.js 版本从 manifest 读取（不再写死 1.2.1）、popup/SW fetch 带超时、
        指标 HTTP 服务多线程且返回守护最新缓存（不逐请求重复采集）。"""
        ext = "Scripts/Chrome缓存状态扩展/"
        cs = read(ext + "content.js")
        self.assertIn("chrome.runtime.getManifest", cs)
        self.assertNotIn("1.2.1", cs)
        self.assertIn("setInterval(checkUpgrade, 30000)", cs)
        popup = read(ext + "popup.js")
        for token in ("AbortController", "FETCH_TIMEOUT_MS = 2500", "lastData",
                      "指标服务响应慢，重试中", "未连接本机指标服务 127.0.0.1:18923"):
            self.assertIn(token, popup, token)
        sw = read(ext + "service_worker.js")
        for token in ("FETCH_TIMEOUT_MS = 3000", "AbortController", "signal: ctl.signal"):
            self.assertIn(token, sw, token)
        hud = read("Engine/.ram_hud.py")
        for token in ("ThreadingHTTPServer", 'latest.get("metrics")',
                      'latest["metrics"] = metrics', "start_http_server(http_port, latest=latest)"):
            self.assertIn(token, hud, token)
        # 直接验证 HTTP 返回 latest 缓存（不触发 collect_metrics）
        import socket, threading, urllib.request
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        called = [0]
        old_collect = rh.collect_metrics
        old_fmt, old_lbl = rh.format_text, rh.volume_label
        try:
            def boom():
                called[0] += 1
                return {}
            rh.collect_metrics = boom
            rh.format_text = lambda m: "cached-text"
            rh.volume_label = lambda m: "lbl"
            latest = {"metrics": {"ram_active": True, "ram_avail_mib": 10}}
            srv = rh.start_http_server(port, latest=latest)
            self.assertIsNotNone(srv)
            results = []
            def get():
                with urllib.request.urlopen("http://127.0.0.1:%d/metrics" % port, timeout=5) as r:
                    results.append(json.loads(r.read().decode("utf-8")))
            ts = [threading.Thread(target=get) for _ in range(5)]
            for t in ts: t.start()
            for t in ts: t.join()
            srv.shutdown()
            srv.server_close()
            self.assertEqual(len(results), 5)
            self.assertEqual(called[0], 0, "有缓存时不得在请求线程重复采集")
            for d in results:
                self.assertEqual(d["text"], "cached-text")
                self.assertTrue(d["ram_active"])
                self.assertGreaterEqual(d["hits"], 1)
        finally:
            rh.collect_metrics = old_collect
            rh.format_text, rh.volume_label = old_fmt, old_lbl


    def test_chrome_swap_tick_triggers_ensure_on_exit_edge_only(self):
        """HUD 兜底：Chrome 运行→退出边沿只触发一次 ensure；持续未运行不重复；运行中不触发。"""
        calls = []
        state = {"out": ""}

        class FakeRun:
            def __init__(self, out):
                self.stdout = out

        def fake_run(cmd, *a, **k):
            if "chrome_ram_disk.sh ensure" in " ".join(cmd):
                return FakeRun(state.get("ensure", ""))
            return FakeRun(state["out"])

        old_run, old_popen = rh.subprocess.run, rh.subprocess.Popen
        try:
            rh.subprocess.run = fake_run
            rh.subprocess.Popen = lambda cmd, **k: calls.append((cmd, k))
            state["out"] = "123 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome\n"
            self.assertTrue(rh.chrome_swap_tick(None), "运行中")
            self.assertTrue(rh.chrome_swap_tick(True), "运行中")
            self.assertEqual(calls, [])
            state["out"] = ""
            self.assertFalse(rh.chrome_swap_tick(True), "运行→退出必须触发")
            self.assertEqual(len(calls), 1)
            cmd, kw = calls[0]
            self.assertEqual(cmd[0], "/bin/bash")
            self.assertEqual(cmd[-1], "ensure")
            self.assertTrue(cmd[1].endswith("chrome_ram_disk.sh"), cmd)
            self.assertTrue(os.path.isfile(cmd[1]), "目标脚本必须存在: %s" % cmd[1])
            self.assertTrue(kw.get("start_new_session"))
            self.assertFalse(rh.chrome_swap_tick(False), "持续未运行不得重复触发")
            self.assertEqual(len(calls), 1)
            # 只有 --type= 子进程残留（主进程已退）也算退出
            state["out"] = "456 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome --type=gpu-process\n"
            self.assertFalse(rh.chrome_swap_tick(False))
            self.assertFalse(rh.chrome_swap_tick(True), "仅子进程残留→触发")
            self.assertEqual(len(calls), 2)
            # 已有 ensure 在跑（去重探测命中）不得重复启动
            state["ensure"] = "999 /bin/bash chrome_ram_disk.sh ensure\n"
            self.assertFalse(rh.chrome_swap_tick(True))
            self.assertEqual(len(calls), 2, "并发 ensure 必须被去重")
            state["ensure"] = ""
            self.assertFalse(rh.chrome_swap_tick(True))
            self.assertEqual(len(calls), 3, "ensure 完成后再次退出仍可触发")
        finally:
            rh.subprocess.run, rh.subprocess.Popen = old_run, old_popen
        src = read("Engine/.ram_hud.py")
        self.assertIn("chrome_prev = chrome_swap_tick(chrome_prev)", src)

    def test_desktop_labels_removed_by_default(self):
        self.assertFalse(rh.DESKTOP_LABEL_ENABLED, "默认不再生成桌面状态 txt")
        src = read("Engine/.ram_hud.py")
        self.assertIn("def cleanup_legacy_labels(", src)
        self.assertIn("if DESKTOP_LABEL_ENABLED:", src)
        self.assertIn("cleanup_legacy_labels()", src)
        with tempfile.TemporaryDirectory() as d:
            desk = os.path.join(d, "Desktop")
            mnt = os.path.join(d, "mnt")
            os.makedirs(desk)
            os.makedirs(mnt)
            own = ["已用63 剩449.txt", "已用221 剩163.txt",
                   "已用 63 MiB · 剩余 449 MiB（共 512 MiB）.txt",
                   "RAMcache 已用 63 剩 449.txt"]
            for n in own:
                for base in (desk, mnt):
                    open(os.path.join(base, n), "w").close()
            for base in (desk, mnt):
                with open(os.path.join(base, "keep.txt"), "w") as f:
                    f.write("user data")
            removed = rh.cleanup_legacy_labels(desk, mnt)
            self.assertEqual(removed, len(own) * 2)
            for base in (desk, mnt):
                self.assertTrue(os.path.isfile(os.path.join(base, "keep.txt")),
                                "只删自身状态 txt，不碰用户文件")
                for n in own:
                    self.assertFalse(os.path.exists(os.path.join(base, n)))


    def _with_fake_chrome(self, cmdline_lines, profile_links, disk_arg_base=None, http_cache=None):
        """临时替换 MNT/DEFAULT_PROFILE/subprocess，返回 chrome_cache_status()。"""
        import types
        base = tempfile.mkdtemp(prefix="wb_hud_chrome_")
        ram = os.path.join(base, "ram")
        ud = os.path.join(base, "ud")
        profile = os.path.join(ud, "Default")
        os.makedirs(ram, exist_ok=True)
        os.makedirs(profile, exist_ok=True)
        for sub in ("Cache", "Code Cache", "GPUCache"):
            mode = profile_links.get(sub) if profile_links else None
            if mode is True or mode == "dangling":
                if mode is True:
                    os.makedirs(os.path.join(ram, sub), exist_ok=True)
                os.symlink(os.path.join(ram, sub), os.path.join(profile, sub))
        fake_out = "\n".join(cmdline_lines)
        fake = types.SimpleNamespace(
            run=lambda *a, **k: types.SimpleNamespace(stdout=fake_out))
        orig = (rh.MNT, rh.DEFAULT_PROFILE, rh.DEFAULT_USER_DATA, rh.subprocess,
                getattr(rh, "DEFAULT_HTTP_CACHE", None))
        try:
            rh.MNT = ram
            rh.DEFAULT_USER_DATA = ud
            rh.DEFAULT_PROFILE = profile
            rh.DEFAULT_HTTP_CACHE = os.path.join(base, "caches", "Default")
            if http_cache is not None:
                hc_dir = rh.DEFAULT_HTTP_CACHE
                os.makedirs(hc_dir, exist_ok=True)
                for sub, mode in http_cache.items():
                    p = os.path.join(hc_dir, sub)
                    if mode == "ram":
                        os.makedirs(os.path.join(ram, sub), exist_ok=True)
                        os.symlink(os.path.join(ram, sub), p)
                    elif mode == "other":
                        o = os.path.join(base, "other-" + sub)
                        os.makedirs(o, exist_ok=True)
                        os.symlink(o, p)
                    elif mode == "dangling":
                        os.symlink(os.path.join(ram, sub), p)
                    elif mode == "disk":
                        os.makedirs(p, exist_ok=True)
            rh.subprocess = fake
            if disk_arg_base:
                # 需要真 MNT 路径的用例由调用放回默认值测试
                rh.MNT = disk_arg_base
            return rh.chrome_cache_status(), ram, profile
        finally:
            (rh.MNT, rh.DEFAULT_PROFILE, rh.DEFAULT_USER_DATA, rh.subprocess,
             old_hc) = orig
            if old_hc is not None:
                rh.DEFAULT_HTTP_CACHE = old_hc

    def test_chrome_status_http_cache_must_really_be_on_ramdisk(self):
        """回归：macOS 的 HTTP 缓存在 ~/Library/Caches/Google/Chrome/Default/Cache。
        该目录是真实磁盘目录时，即使 Application Support 下旧软链存在也必须判定为磁盘缓存。"""
        lines = ["42633 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome --profile-directory=Default"]
        links = {"Cache": True, "Code Cache": True, "GPUCache": True}
        s, _, _ = self._with_fake_chrome(lines, links, http_cache={"Cache": "disk"})
        self.assertTrue(s["chrome_running"])
        self.assertFalse(s["ram_active"], "HTTP 缓存真实目录在磁盘时不得误报内存盘: %r" % (s,))
        self.assertEqual(s["cache_dir"], "")
        s, ram, _ = self._with_fake_chrome(lines, links, http_cache={"Cache": "ram"})
        self.assertTrue(s["ram_active"], s)
        self.assertEqual(os.path.realpath(s["cache_dir"]),
                         os.path.realpath(os.path.join(ram, "Cache")))
        s, _, _ = self._with_fake_chrome(lines, links, http_cache={"Cache": "other"})
        self.assertFalse(s["ram_active"], "指向非内存盘位置不得算内存盘")

    def test_chrome_status_profile_links_recognized_without_arg(self):
        # 从 Dock 直接启动（无 --disk-cache-dir），但默认 profile 缓存已软链到内存盘 → 必须识别为内存盘
        s, ram, _ = self._with_fake_chrome(
            ["42633 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome --profile-directory=Default --new-window",
             "42640 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome --type=renderer --user-data-dir=/x"],
            {"Cache": True, "Code Cache": True, "GPUCache": True})
        self.assertTrue(s["chrome_running"])
        self.assertTrue(s["ram_active"], s)
        self.assertEqual(os.path.realpath(s["cache_dir"]), os.path.realpath(os.path.join(ram, "Cache")))

    def test_chrome_status_no_arg_no_links_is_disk(self):
        # 无缓存参数、无软链（旧真实目录）→ 磁盘缓存
        s, _, _ = self._with_fake_chrome(
            ["42633 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome --profile-directory=Default"],
            {"Cache": False, "Code Cache": False, "GPUCache": False})
        self.assertTrue(s["chrome_running"])
        self.assertFalse(s["ram_active"])
        self.assertEqual(s["cache_dir"], "")

    def test_chrome_status_no_process(self):
        s, _, _ = self._with_fake_chrome([], {})
        self.assertEqual(s, {"chrome_running": False, "ram_active": False, "cache_dir": ""})

    def test_chrome_status_disk_cache_arg_and_identity_skip(self):
        # 带内存盘参数的默认实例 → 内存盘；无软链也成立
        real_mnt = rh.MNT
        s, _, _ = self._with_fake_chrome(
            ["42633 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome --profile-directory=Default "
             "--disk-cache-dir=%s/Default --disk-cache-size=239075328" % real_mnt],
            {"Cache": False, "Code Cache": False, "GPUCache": False}, disk_arg_base=real_mnt)
        self.assertTrue(s["ram_active"])
        self.assertEqual(s["cache_dir"], real_mnt + "/Default")
        # 第一行是身份实例（独立 user-data-dir），第二行默认实例：只按默认实例判定
        s, ram, _ = self._with_fake_chrome(
            ["100 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome --user-data-dir=%s/Ident-唐 "
             "--profile-directory=Default --disk-cache-dir=%s/Ident-唐" % (real_mnt, real_mnt),
             "200 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome --profile-directory=Default"],
            {"Cache": True, "Code Cache": True, "GPUCache": True})
        self.assertTrue(s["ram_active"], s)
        self.assertNotIn("Ident-唐", s["cache_dir"])
        self.assertTrue(os.path.realpath(s["cache_dir"]).startswith(os.path.realpath(ram)))
        # 只有身份实例时回退参考它
        s, _, _ = self._with_fake_chrome(
            ["100 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome --user-data-dir=%s/Ident-唐 "
             "--profile-directory=Default --disk-cache-dir=%s/Ident-唐" % (real_mnt, real_mnt)],
            {}, disk_arg_base=real_mnt)
        self.assertTrue(s["ram_active"])
        self.assertEqual(s["cache_dir"], real_mnt + "/Ident-唐")

    def test_chrome_status_dangling_http_cache_link_is_not_ram(self):
        """回归：HTTP 缓存软链指向内存盘内不存在目录（卷重建/遮蔽）不得误报已启用。"""
        lines = ["42633 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome --profile-directory=Default"]
        s, _, _ = self._with_fake_chrome(lines, {}, http_cache={"Cache": "dangling"})
        self.assertTrue(s["chrome_running"])
        self.assertFalse(s["ram_active"], "悬空链必须报磁盘缓存，不得假阳性: %r" % (s,))
        self.assertEqual(s["cache_dir"], "")

    def test_chrome_status_all_dangling_profile_links_are_not_ram(self):
        """回归：fallback 默认 profile 全部悬空链不得算内存盘。"""
        s, _, _ = self._with_fake_chrome(
            ["42633 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome --profile-directory=Default"],
            {"Cache": "dangling", "Code Cache": "dangling", "GPUCache": "dangling"})
        self.assertTrue(s["chrome_running"])
        self.assertFalse(s["ram_active"], s)
        self.assertEqual(s["cache_dir"], "")

    def test_chrome_status_partial_dangling_profile_links_pick_valid(self):
        """逐实例：多条 fallback 链中 1 条悬空、1 条有效时应返回有效目录。"""
        s, ram, _ = self._with_fake_chrome(
            ["42633 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome --profile-directory=Default"],
            {"Cache": "dangling", "Code Cache": True})
        self.assertTrue(s["ram_active"], s)
        self.assertEqual(os.path.realpath(s["cache_dir"]),
                         os.path.realpath(os.path.join(ram, "Code Cache")))


class TestChromeDuplicateMountGuard(unittest.TestCase):
    """逐实例验证 chrome_ram_disk.sh 同路径重复挂载检测与挂载入口防护。"""

    SCRIPT = os.path.join(ROOT, "Scripts", "chrome_ram_disk.sh")

    def _run_guard(self, mount_lines):
        import subprocess
        tmp = tempfile.mkdtemp(prefix="wb_chrome_guard_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        bindir = os.path.join(tmp, "bin")
        os.makedirs(bindir)
        fake_mount = os.path.join(bindir, "mount")
        with open(fake_mount, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\ncat <<'EOF'\n" + "\n".join(mount_lines) + "\nEOF\n")
        os.chmod(fake_mount, 0o755)
        env = os.environ.copy()
        env["WB_RAM_HOME"] = os.path.join(tmp, "home")
        env["WB_RAM_MNT"] = "/Volumes/TestRAMCache"
        env["PATH"] = bindir + ":" + env.get("PATH", "")
        code = ('SRC="$1"; set -- testonly; source "$SRC" "$@"; '
                'echo "count=$(duplicate_mount_count)"; '
                'guard_duplicate_mounts; echo "guard=$?"')
        r = subprocess.run(["bash", "-c", code, "_", self.SCRIPT],
                           capture_output=True, text=True, env=env, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)
        log_path = os.path.join(env["WB_RAM_HOME"], "logs", "chrome_ram_disk.log")
        log_text = open(log_path, encoding="utf-8").read() if os.path.isfile(log_path) else ""
        return int(out["count"]), int(out["guard"]), log_text

    def test_guard_each_mount_count_instance(self):
        other = "/dev/disk9 on /Volumes/OtherRAM (hfs, local, nodev)"
        one = "/dev/disk1 on /Volumes/TestRAMCache (hfs, local, nodev)"
        two = "/dev/disk2 on /Volumes/TestRAMCache (hfs, local, nodev)"
        three = "/dev/disk3 on /Volumes/TestRAMCache (hfs, local, nodev)"
        for lines, want_count, want_guard in [
            ([], 0, 0),
            ([other], 0, 0),
            ([other, one], 1, 0),
            ([one, two], 2, 1),
            ([other, one, two, three], 3, 1),
        ]:
            with self.subTest(lines=lines):
                count, guard, log_text = self._run_guard(lines)
                self.assertEqual(count, want_count)
                self.assertEqual(guard, want_guard)
                if want_count > 1:
                    self.assertIn("同路径挂载", log_text)
                else:
                    self.assertNotIn("同路径挂载", log_text)

    def test_mount_entrypoints_call_duplicate_guard(self):
        with open(self.SCRIPT, encoding="utf-8") as f:
            src = f.read()
        for fn in ("mount_ram", "resize_ram"):
            with self.subTest(fn=fn):
                body = src.split("%s() {" % fn, 1)[1].split("\n}\n", 1)[0]
                self.assertIn("guard_duplicate_mounts || return 1", body)

    def test_resize_ram_aborts_when_old_volume_detach_fails(self):
        """回归：旧盘被进程占用而卸载失败时，必须丢弃新盘并返回 1，禁止同路径叠卷。"""
        with open(self.SCRIPT, encoding="utf-8") as f:
            src = f.read()
        body = src.split("resize_ram() {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("if ! detach_dev_strict \"$old_dev\"; then", body)
        self.assertIn("detach_dev \"$dev\"", body)
        self.assertIn("return 1", body)

    def test_detach_dev_strict_return_code_each_case(self):
        """逐实例验证严格卸载：hdiutil 成功 / diskutil 兜底成功 / 两者均失败。"""
        tmp = tempfile.mkdtemp(prefix="ramcm-detach-")
        try:
            bindir = os.path.join(tmp, "bin")
            home = os.path.join(tmp, "home")
            os.makedirs(bindir)
            os.makedirs(os.path.join(home, "logs"))
            env = os.environ.copy()
            env["WB_RAM_HOME"] = home
            env["WB_RAM_MNT"] = "/Volumes/TestRAMCache"
            env["PATH"] = bindir + ":" + env.get("PATH", "")
            code = ('SRC="$1"; set -- testonly; source "$SRC" "$@"; '
                    'detach_dev_strict /dev/disk9; echo "rc=$?"')
            cases = [
                ("hdiutil_ok", '#!/bin/sh\nexit 0\n', '#!/bin/sh\nexit 1\n', 0),
                ("diskutil_fallback", '#!/bin/sh\nexit 1\n', '#!/bin/sh\nexit 0\n', 0),
                ("both_fail", '#!/bin/sh\nexit 1\n', '#!/bin/sh\nexit 1\n', 1),
            ]
            for name, hdiutil_sh, diskutil_sh, want in cases:
                with self.subTest(case=name):
                    for tool, body in (("hdiutil", hdiutil_sh), ("diskutil", diskutil_sh)):
                        p = os.path.join(bindir, tool)
                        with open(p, "w", encoding="utf-8") as f:
                            f.write(body)
                        os.chmod(p, 0o755)
                    r = subprocess.run(["bash", "-c", code, "_", self.SCRIPT],
                                       capture_output=True, text=True, env=env, timeout=20)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    self.assertIn("rc=%d" % want, r.stdout)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestChromeDownloadMmapGuard(unittest.TestCase):
    """Chrome 下载中断根因回归：换卷触发 CacheThread_BlockFile SIGBUS 与缓存上限越界。

    用例矩阵：
      V01 resize_allowed 运行态逐实例（运行中 / 已退出）
      V02 ensure 换卷门前 guard 契约（扩/缩均不得在 Chrome 运行时换卷）
      V03 emit_cache 缓存上限按实际挂载容量收口（34/48/96MiB 逐实例）
      V04 chrome_min_tier_mib 最小安全容量逐实例（峰值 0/26/64/200MiB）
    """

    SCRIPT = os.path.join(ROOT, "Scripts", "chrome_ram_disk.sh")

    def _bash(self, body, env_extra=None):
        tmp = tempfile.mkdtemp(prefix="wb_chrome_mmap_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        env = os.environ.copy()
        env["WB_RAM_HOME"] = os.path.join(tmp, "home")
        env["WB_RAM_MNT"] = os.path.join(tmp, "mnt")
        env["WB_RAM_STATE_FILE"] = os.path.join(tmp, "state")
        env["WB_RAM_TEST_NO_CHROME"] = "1"
        if env_extra:
            env.update(env_extra)
        code = 'SRC="$1"; set -- testonly; source "$SRC" "$@"; ' + body
        r = subprocess.run(["bash", "-c", code, "_", self.SCRIPT],
                           capture_output=True, text=True, env=env, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip(), env

    def test_v01_resize_allowed_each_running_state(self):
        for name, stub, want in (
            ("chrome_running", "default_chrome_running() { return 0; }", "rc=1"),
            ("chrome_exited", "default_chrome_running() { return 1; }", "rc=0"),
        ):
            with self.subTest(case=name):
                out, _ = self._bash(stub + '; resize_allowed; echo "rc=$?"')
                self.assertEqual(out.splitlines()[-1], want)

    def test_v02_ensure_blocks_resize_when_chrome_running(self):
        src = read("Scripts/chrome_ram_disk.sh")
        ensure_body = src.split("ensure() {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("if ! resize_allowed; then", ensure_body)
        guard = ensure_body.split("if ! resize_allowed; then", 1)[1].split("\n    fi", 1)[0]
        self.assertIn("PENDING_RESIZE=1", guard)
        self.assertIn("write_state", guard)
        self.assertIn('emit_cache "$mounted"', guard)
        self.assertIn("return 0", guard)
        self.assertLess(guard.find('emit_cache "$mounted"'),
                        ensure_body.find('if resize_ram "$mounted" "$want"'))

    def test_v03_emit_cache_clamped_by_mounted_tier_each_case(self):
        cases = [
            ("34m_mount_48_tier", 34, 48, 0, 8, 26),
            ("34m_mount_96_tier", 34, 96, 0, 8, 26),
            ("48m_mount_96_tier", 48, 96, 0, 8, 40),
            ("80m_mount_96_tier_other16", 80, 96, 16, 8, 56),
        ]
        for name, mounted, tier, other, reserve, want_mib in cases:
            with self.subTest(case=name):
                body = (
                    'mounted_tier_mib() { echo %d; }\n'
                    'free_target_mib() { echo %d; }\n'
                    'PEAK_OTHER_MIB=%d\n'
                    'emit_cache %d | tail -1\n' % (mounted, reserve, other, tier)
                )
                out, _ = self._bash(body)
                self.assertEqual(int(out) // 1048576, want_mib, name)

    def test_v04_chrome_min_tier_each_peak(self):
        for peak, want in ((0, 56), (26, 56), (64, 56), (200, 58)):
            with self.subTest(peak=peak):
                out, _ = self._bash('read_state; chrome_min_tier_mib',
                                    {"WB_RAM_PEAK_TOTAL_MIB": str(peak)})
                self.assertEqual(int(out.splitlines()[-1]), want)


class TestPurgeLegacySharedApps(unittest.TestCase):
    """V32：purge_legacy_shared_apps 逐实例保护与孤儿清理（全隔离到临时 HOME/MNT）。"""

    SCRIPT = os.path.join(ROOT, "Scripts", "chrome_ram_disk.sh")

    def _run_purge(self):
        tmp = tempfile.mkdtemp(prefix="wb_purge_apps_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        env = os.environ.copy()
        home = os.path.join(tmp, "home")
        mnt = os.path.join(tmp, "mnt")
        apps = os.path.join(mnt, "Apps")
        env["HOME"] = home
        env["WB_RAM_HOME"] = home
        env["WB_RAM_MNT"] = mnt
        env["WB_RAM_STATE_FILE"] = os.path.join(tmp, "state")
        env["WB_RAM_TEST_NO_CHROME"] = "1"
        os.makedirs(apps, exist_ok=True)
        os.makedirs(home, exist_ok=True)
        old = time.time() - 48 * 3600
        now = time.time()

        def old_file(path, data=b"stale"):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(data)
            os.utime(path, (old, old))
            return path

        # 实例 1：24h 内普通文件 mtime 更新的活跃目录
        active = os.path.join(apps, "active_recent")
        old_file(os.path.join(active, "old.bin"))
        fresh = os.path.join(active, "fresh.bin")
        with open(fresh, "wb") as f:
            f.write(b"active")
        os.utime(fresh, (now, now))
        # 实例 2：三处托管配置/状态登记的活跃键
        for name in ("managed_idx", "managed_set", "managed_state"):
            old_file(os.path.join(apps, name, "blob.bin"))
        with open(os.path.join(home, "partition_index.json"), "w", encoding="utf-8") as f:
            json.dump({"targets": {"managed_idx": {"dest": "unused"}}}, f)
        with open(os.path.join(home, "settings.json"), "w", encoding="utf-8") as f:
            json.dump({"user_folders": {"managed_set": {"enabled": True}}}, f)
        os.makedirs(os.path.join(home, "logs"), exist_ok=True)
        with open(os.path.join(home, "logs", "ram_apps.state"), "w", encoding="utf-8") as f:
            json.dump({"active_keys": ["managed_state"]}, f)
        # 实例 3：>24h 无引用无托管键的孤儿目录（目录自身 mtime 也须 >24h）
        orphan = os.path.join(apps, "legacy_orphan")
        old_file(os.path.join(orphan, "stale.bin"), b"O" * 2048)
        os.utime(orphan, (old, old))
        # 实例 4：空目录且无引用（目录自身 mtime >24h）
        empty = os.path.join(apps, "legacy_empty")
        os.makedirs(empty, exist_ok=True)
        os.utime(empty, (old, old))
        # 实例 5：软链（指向 Apps 之外的隔离目录，不得跟随删除）
        outside = os.path.join(home, "outside")
        old_file(os.path.join(outside, "keep.bin"), b"keep")
        link = os.path.join(apps, "a_link")
        os.symlink(outside, link)
        # 实例 6：目录自身 mtime=now 但内部文件 48h 旧 → 活跃保护
        dir_mtime_recent = os.path.join(apps, "dir_mtime_recent")
        old_file(os.path.join(dir_mtime_recent, "stale.bin"))
        os.utime(dir_mtime_recent, (now, now))
        # 实例 7：仅含软链（软链 lstat mtime 新鲜，目标内容为 48h 旧）的目录 → 保留且不跟随删除
        old_target = os.path.join(home, "old_target")
        old_file(os.path.join(old_target, "stale.bin"), b"old-target")
        symlink_dir = os.path.join(apps, "symlink_only_dir")
        os.makedirs(symlink_dir, exist_ok=True)
        inner_link = os.path.join(symlink_dir, "inner_link")
        os.symlink(old_target, inner_link)
        os.utime(symlink_dir, (old, old))

        code = 'SRC="$1"; set -- testonly; source "$SRC" "$@"; purge_legacy_shared_apps'
        r = subprocess.run(["bash", "-c", code, "_", self.SCRIPT],
                           capture_output=True, text=True, env=env, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        log_path = os.path.join(home, "logs", "chrome_ram_disk.log")
        if os.path.isfile(log_path):
            with open(log_path, encoding="utf-8") as f:
                log = f.read()
        else:
            log = ""
        self.dir_mtime_recent = dir_mtime_recent
        self.symlink_dir = symlink_dir
        self.inner_link = inner_link
        self.old_target = old_target
        return log, apps, active, orphan, empty, link, outside

    def test_v32_01_active_mtime_dir_preserved(self):
        """V32-1：24h 内有普通文件 mtime 更新的活跃目录 → 保留。"""
        log, apps, active, _, _, _, _ = self._run_purge()
        self.assertTrue(os.path.isdir(active))
        self.assertTrue(os.path.isfile(os.path.join(active, "fresh.bin")))
        self.assertNotIn(active, log)

    def test_v32_02_managed_key_dirs_preserved(self):
        """V32-2：basename 命中 partition_index / settings / ram_apps.state 活跃键 → 保留。"""
        log, apps, _, _, _, _, _ = self._run_purge()
        for name in ("managed_idx", "managed_set", "managed_state"):
            d = os.path.join(apps, name)
            self.assertTrue(os.path.isdir(d), name)
            self.assertNotIn(d, log)

    def test_v32_03_old_orphan_deleted_with_path_log(self):
        """V32-3：mtime >24h 且无引用无托管键的孤儿目录 → 删除，日志含具体路径。"""
        log, _, _, orphan, _, _, _ = self._run_purge()
        self.assertFalse(os.path.exists(orphan))
        self.assertIn(orphan, log)
        self.assertIn("移除 " + orphan, log)

    def test_v32_04_empty_unreferenced_dir_deleted(self):
        """V32-4：空目录且无引用 → 删除，日志含具体路径。"""
        log, _, _, _, empty, _, _ = self._run_purge()
        self.assertFalse(os.path.exists(empty))
        self.assertIn("移除 " + empty, log)

    def test_v32_05_symlink_preserved_and_target_intact(self):
        """V32-5：软链保留不被跟随删除，目标目录内容完好。"""
        log, _, _, _, _, link, outside = self._run_purge()
        self.assertTrue(os.path.islink(link))
        self.assertEqual(os.readlink(link), outside)
        self.assertTrue(os.path.isfile(os.path.join(outside, "keep.bin")))
        self.assertNotIn(link, log)

    def test_v32_06_dir_mtime_recent_preserved(self):
        """V32-6：目录自身 mtime=now、内部文件 48h 旧 → 按目录 mtime 活跃性保留。"""
        log = self._run_purge()[0]
        d = self.dir_mtime_recent
        self.assertTrue(os.path.isdir(d))
        self.assertTrue(os.path.isfile(os.path.join(d, "stale.bin")))
        self.assertNotIn(d, log)

    def test_v32_07_symlink_only_dir_preserved_without_following(self):
        """V32-7：仅含软链（lstat 新鲜、目标 48h 旧）的目录 → 保留且不跟随删除目标。"""
        log = self._run_purge()[0]
        symlink_dir, inner_link, old_target = self.symlink_dir, self.inner_link, self.old_target
        self.assertTrue(os.path.isdir(symlink_dir))
        self.assertTrue(os.path.islink(inner_link))
        self.assertEqual(os.readlink(inner_link), old_target)
        self.assertTrue(os.path.isfile(os.path.join(old_target, "stale.bin")))
        self.assertNotIn(symlink_dir, log)


if __name__ == "__main__":
    unittest.main(verbosity=2)
