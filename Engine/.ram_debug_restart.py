#!/usr/bin/env python3
"""调试-系统重启 / 调试-关闭内存盘：常驻轻量采集 + 当天追加日志 + 停止后分析。

正确逻辑（不自动重启系统）：
  1) 打开调试开关 → 仅留下一个轻量采集进程，不触发系统重启；
     「调试-关闭内存盘」先回写并关闭共享内存盘，再让本程序其余守护/主进程退出，只留采集进程。
  2) 采集进程每 10s 追加一行 JSONL 到当天日志 debug_YYYY-MM-DD.jsonl（低占用、超时 1h 自动释放）。
  3) 等用户自己重启电脑、或重启/关闭程序后，采集进程（或下次 App 启动）停止采集并分析当天日志，
     报告追加到 debug_YYYY-MM-DD_report.json 的 reports 数组，供下次分析交割与流程。
  4) 日志只保留当天；当天多次采集全部追加；采集完立即释放资源。
"""
import json
import os
import signal
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
HOME = os.path.expanduser("~")
RAM_HOME = os.environ.get("WB_RAM_HOME",
                          os.path.join(HOME, "Library", "Application Support", "RAMCacheManager"))
SETTINGS = os.environ.get("WB_RAM_SETTINGS", os.path.join(RAM_HOME, "settings.json"))
DEBUG_DIR = os.environ.get("WB_RAM_DEBUG_LOG_DIR", os.path.join(RAM_HOME, "调试日志"))
ARM_FILE = os.path.join(DEBUG_DIR, "debug_arm.json")
SCRIPT = os.path.join(ROOT, "Scripts", "chrome_ram_disk.sh")
KEYS = ("debug_restart", "debug_close_ram_restart")
COLLECT_INTERVAL = float(os.environ.get("WB_RAM_DEBUG_INTERVAL", "10"))
MAX_COLLECT_SEC = float(os.environ.get("WB_RAM_DEBUG_MAX_SEC", "3600"))
PYTHON = sys.executable


def _run(cmd, timeout=20):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           errors="replace", timeout=timeout)
        return (r.stdout or "").strip()
    except Exception:
        return ""


def _json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default if default is not None else {}


def _write(path, obj):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp.%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def today_str():
    return time.strftime("%Y-%m-%d", time.localtime())


def day_log(day=None):
    return os.path.join(DEBUG_DIR, "debug_%s.jsonl" % (day or today_str()))


def day_report(day=None):
    return os.path.join(DEBUG_DIR, "debug_%s_report.json" % (day or today_str()))


def prune():
    """只保留当天日志；删除所有非当天的 debug_* 文件，及时释放磁盘。"""
    keep = today_str()
    removed = 0
    try:
        for fn in os.listdir(DEBUG_DIR):
            if not fn.startswith("debug_"):
                continue
            if ("_%s." % keep) in fn or fn == "debug_arm.json":
                continue
            p = os.path.join(DEBUG_DIR, fn)
            if "_20" in fn:  # 仅日期型调试文件，避免误删其它状态
                try:
                    os.unlink(p)
                    removed += 1
                except OSError:
                    pass
    except OSError:
        pass
    return removed


def settings_load():
    d = _json(SETTINGS, {})
    return d if isinstance(d, dict) else {}


def settings_set(key, value):
    d = settings_load()
    d[key] = bool(value)
    return _write(SETTINGS, d)


def _boot():
    return _run(["/usr/sbin/sysctl", "-n", "kern.boottime"], timeout=5)


def _app_pids():
    out = _run(["/usr/bin/pgrep", "-x", "RAMCacheManager"], timeout=5)
    return [int(x) for x in out.split() if x.strip().isdigit()]


def sample(kind=""):
    """单次轻量采样（只读）：状态、链接、守护、当日读写、boottime。"""
    status_txt = _run(["/bin/bash", SCRIPT, "status"], timeout=20)
    kv = {}
    for line in status_txt.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            kv[k.strip()] = v.strip()
    links = []
    uf = settings_load().get("user_folders") or {}
    if isinstance(uf, dict):
        for fid, meta in sorted(uf.items()):
            if not isinstance(meta, dict) or not meta.get("enabled"):
                continue
            p = os.path.abspath(os.path.expanduser(str(meta.get("path") or "")))
            links.append({"id": fid, "path": p, "islink": os.path.islink(p),
                          "target": os.readlink(p) if os.path.islink(p) else "",
                          "target_exists": os.path.isdir(os.path.realpath(p)) if os.path.islink(p) else os.path.isdir(p)})
    rt = _json(os.path.join(os.environ.get("WB_RAM_MNT", "/Volumes/RAMcache"),
                            ".wb_runtime", "ram_io_kernel.json"), {})
    # .ram_io 的持久化快照写 RAM_HOME/日志；兼容历史 logs/ 布局，避免读到空文件丢指标
    ph = {}
    for _sub in ("日志", "logs"):
        _p = os.path.join(RAM_HOME, _sub, "ram_io_phys_kernel_persist.json")
        if os.path.exists(_p):
            ph = _json(_p, {})
            break
    return {"ts": time.time(), "iso": time.strftime("%F %T"), "day": today_str(),
            "kind": kind, "boot": _boot(), "app_pids": _app_pids(),
            "ram_disk": kv, "links": links,
            "daemons": _run(["/bin/launchctl", "list"], timeout=10).count("local.wb.ram-"),
            "io": {"ram_today_write_mib": rt.get("today_write_mib", 0),
                   "phys_today_write_mib": ph.get("today_write_mib", 0),
                   "ram_day": rt.get("day", ""), "phys_day": ph.get("day", "")}}


def _append_line(path, obj):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
        return True
    except OSError:
        return False


def _load_lines(path):
    out = []
    try:
        with open(path, encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    out.append(json.loads(ln))
                except ValueError:
                    pass
    except OSError:
        pass
    return out


def analyze(day=None, kind=""):
    """分析当天采集日志：boottime 变化、链接恢复、守护、容量、读写累计，追加报告。"""
    day = day or today_str()
    rows = _load_lines(day_log(day))
    if not rows:
        return {"ok": False, "error": "no_samples"}
    first, last = rows[0], rows[-1]
    issues = []
    reboot = bool(first.get("boot") and last.get("boot") and first["boot"] != last["boot"])
    if not reboot:
        issues.append("采样期间未检测到系统重启（可能为程序重启/关闭场景）")
    b_links = {x["id"]: x for x in first.get("links", [])}
    for x in last.get("links", []):
        b = b_links.get(x["id"])
        if b and b["islink"] and not (x["islink"] and x["target_exists"]):
            issues.append("链接未恢复或目标不存在：" + x["path"])
    if last.get("daemons", 0) <= 0 and reboot:
        issues.append("重启后未检测到 local.wb.ram-* 守护")
    if kind == "debug_close_ram_restart":
        lows = [r for r in rows if r.get("ram_disk", {}).get("mounted_tier_mib", "0") in ("", "0")]
        if not lows:
            issues.append("未观察到内存盘关闭状态")
    b_io, a_io = first.get("io", {}), last.get("io", {})
    if b_io.get("ram_day") == a_io.get("ram_day") and b_io.get("ram_day"):
        try:
            if float(a_io.get("phys_today_write_mib", 0)) + 1.0 < float(b_io.get("phys_today_write_mib", 0)):
                issues.append("重启后物理盘当日写低于重启前（可能重复归零）")
        except (TypeError, ValueError):
            pass
    entry = {"ok": True, "ts": time.time(), "iso": time.strftime("%F %T"), "day": day,
             "kind": kind, "samples": len(rows),
             "analysis": {"verdict": "ok" if not issues else "attention",
                          "reboot_detected": reboot, "issues": issues,
                          "links_before": sum(1 for x in first.get("links", []) if x["islink"]),
                          "links_after": sum(1 for x in last.get("links", []) if x["islink"] and x["target_exists"]),
                          "daemons_before": first.get("daemons", 0),
                          "daemons_after": last.get("daemons", 0),
                          "mounted_before": first.get("ram_disk", {}).get("mounted_tier_mib", "0"),
                          "mounted_after": last.get("ram_disk", {}).get("mounted_tier_mib", "0")}}
    rp = day_report(day)
    d = _json(rp, {"day": day, "reports": []})
    if not isinstance(d.get("reports"), list):
        d = {"day": day, "reports": []}
    d["reports"].append(entry)
    _write(rp, d)
    return entry


def _kill_pid(pid):
    try:
        os.kill(int(pid), signal.SIGTERM)
        return True
    except (OSError, ValueError, TypeError):
        return False


def stop_collector():
    """停止遗留采集进程并释放资源。"""
    arm = _json(ARM_FILE, {})
    pid = arm.get("pid")
    if pid and int(pid) != os.getpid():
        _kill_pid(pid)
    arm["pid"] = 0
    _write(ARM_FILE, arm)
    return True


def status():
    prune()
    arm = _json(ARM_FILE, {})
    pid = arm.get("pid", 0)
    alive = False
    if pid:
        try:
            os.kill(int(pid), 0)
            alive = int(pid) != os.getpid()
        except OSError:
            alive = False
    cfg = settings_load()
    return {"ok": True, "keep": "today_only",
            "debug_restart": bool(cfg.get("debug_restart", False)),
            "debug_close_ram_restart": bool(cfg.get("debug_close_ram_restart", False)),
            "collector_pid": pid if alive else 0, "collector_alive": alive,
            "day": today_str(), "log_file": day_log(), "report_file": day_report(),
            "samples_today": len(_load_lines(day_log())),
            "last_report": (_json(day_report(), {}).get("reports") or [])[-1:],
            "arm": arm}


def collect(kind, max_seconds=MAX_COLLECT_SEC):
    """常驻采集循环：每 10s 追加一行；用户重启/程序退出/超时即停止并分析。"""
    arm = _json(ARM_FILE, {})
    start = time.time()
    boot0 = arm.get("boot") or _boot()
    stop_on = arm.get("stop_on", "boot_or_app_exit")
    stopped_reason = "timeout"
    while time.time() - start < max_seconds:
        s = sample(kind)
        _append_line(day_log(), s)
        if s["boot"] and boot0 and s["boot"] != boot0:
            stopped_reason = "system_restart"
            break
        if stop_on in ("boot_or_app_exit", "app_exit") and not s["app_pids"]:
            stopped_reason = "app_exit"
            break
        time.sleep(COLLECT_INTERVAL)
    res = analyze(kind=kind)
    arm = _json(ARM_FILE, {})
    arm["pid"] = 0
    arm["stopped_reason"] = stopped_reason
    arm["stopped_at"] = time.time()
    _write(ARM_FILE, arm)
    prune()
    return {"ok": True, "stopped_reason": stopped_reason, "analysis": res.get("analysis", {})}


def _spawn_collector(kind, stop_on, boot):
    """独立会话启动采集进程，脱离 App 生命周期。"""
    os.makedirs(DEBUG_DIR, exist_ok=True)
    cmd = [PYTHON, "-I", "-B", os.path.abspath(__file__),
           "--collect", kind, "--stop-on", stop_on]
    kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
          "stderr": subprocess.DEVNULL, "close_fds": True}
    if hasattr(subprocess, "START_NEW_SESSION"):
        kw["start_new_session"] = True
    else:  # pragma: no cover - macOS Python 3.9 支持 start_new_session
        kw["preexec_fn"] = os.setsid
    p = subprocess.Popen(cmd, **kw)
    _write(ARM_FILE, {"kind": kind, "pid": p.pid, "boot": boot,
                      "stop_on": stop_on, "armed_at": time.time(), "day": today_str()})
    return p.pid


def arm(kind):
    """打开调试开关：不重启系统；仅留下轻量采集进程，必要时停止其余进程。"""
    if kind not in KEYS:
        return {"ok": False, "error": "unknown kind"}
    prune()
    stop_collector()
    settings_set(kind, True)
    boot = _boot()
    if kind == "debug_close_ram_restart":
        # 关闭共享内存盘（回写+卸载），再让本程序其余进程退出，仅留采集进程
        _run(["/bin/bash", SCRIPT, "clear"], timeout=90)
        for pid in _app_pids():
            _kill_pid(pid)
        stop_on = "boot_or_app_exit"
    else:
        stop_on = "boot_or_app_exit"
    pid = _spawn_collector(kind, stop_on, boot)
    _append_line(day_log(), sample(kind))
    cfg = settings_load()
    return {"ok": True, "kind": kind, "restart_requested": False,
            "collector_pid": pid, "log_file": day_log(),
            "debug_restart": bool(cfg.get("debug_restart", False)),
            "debug_close_ram_restart": bool(cfg.get("debug_close_ram_restart", False))}


def on_launch():
    """程序启动/重启时：停止遗留采集、分析当天日志、复位开关、清理非当天日志。"""
    prune()
    arm = _json(ARM_FILE, {})
    pid = arm.get("pid", 0)
    if pid and int(pid) != os.getpid():
        _kill_pid(pid)
    res = None
    if arm.get("day") == today_str() or _load_lines(day_log()):
        res = analyze(day=today_str(), kind=arm.get("kind", ""))
    for k in KEYS:
        settings_set(k, False)
    arm["pid"] = 0
    arm["last_on_launch"] = time.time()
    _write(ARM_FILE, arm)
    prune()
    return {"ok": True, "pending": bool(res), "analysis": (res or {}).get("analysis", {}),
            "report_file": day_report(), "pruned": True}


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "--status"
    if cmd == "--status":
        d = status()
    elif cmd == "--arm":
        d = arm(sys.argv[2] if len(sys.argv) > 2 else "")
    elif cmd == "--disable":
        k = sys.argv[2] if len(sys.argv) > 2 else ""
        stop_collector()
        d = {"ok": k in KEYS and settings_set(k, False), "key": k}
    elif cmd == "--collect":
        kind = sys.argv[2] if len(sys.argv) > 2 else "debug_restart"
        d = collect(kind)
    elif cmd == "--on-launch":
        d = on_launch()
    elif cmd == "--analyze":
        d = analyze(kind=sys.argv[2] if len(sys.argv) > 2 else "")
    elif cmd == "--prune":
        d = {"ok": True, "pruned": prune()}
    else:
        d = {"ok": False, "error": "unknown command"}
    print(json.dumps(d, ensure_ascii=False))
    return 0 if d.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
