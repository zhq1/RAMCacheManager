#!/usr/bin/env python3
"""共享轻量指标采集：一次 statvfs/vm_stat/pgrep，供 .ram_apps.py 与 .ram_hud.py 复用。

高频结果写内存盘 runtime JSON（零真实 SSD 写入）；HUD 守护优先读该共享快照，
避免两个守护每 2 秒各自重复启动 df×2 / vm_stat / pgrep 子进程。
"""
import json
import os
import re
import subprocess
import time


def _run(cmd, timeout=3):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout)
        return (r.stdout or "").strip(), r.returncode
    except Exception:
        return "", 1


def statvfs_mib(path):
    """返回 (total_mib, used_mib, avail_mib)，等价于 df -k 的 MiB 取整，零子进程。"""
    try:
        st = os.statvfs(path)
    except OSError:
        return 0, 0, 0
    unit = max(1, st.f_frsize)
    total = st.f_blocks * unit // 1048576
    avail = st.f_bavail * unit // 1048576
    used = (st.f_blocks - st.f_bfree) * unit // 1048576
    return total, used, avail


def vm_stat_free_inactive_mib():
    """可用内存 MiB（free + inactive，与 chrome_ram_disk.sh 同口径）。"""
    if os.uname().sysname != "Darwin":
        return 0
    out, rc = _run(["vm_stat"])
    if rc != 0:
        return 0
    vals = {}
    for line in out.splitlines():
        m = re.match(r"Pages (free|inactive):\s+(\d+)", line)
        if m:
            vals[m.group(1)] = int(m.group(2))
    return (vals.get("free", 0) + vals.get("inactive", 0)) * 4096 // 1048576


def chrome_probe():
    """单次 pgrep 同时给出默认 Chrome 运行状态与调试端口列表。"""
    out, rc = _run(["pgrep", "-fl", "Google Chrome"])
    if rc != 0 or not out:
        return False, []
    running = False
    ports = set()
    for line in out.splitlines():
        if "Google Chrome.app/Contents/MacOS/Google Chrome" in line and "--type=" not in line:
            running = True
        if "--type=" in line or "--remote-debugging-port=" not in line:
            continue
        for m in re.finditer(r"--remote-debugging-port=(\d+)", line):
            ports.add(int(m.group(1)))
    return running, sorted(ports)


def runtime_path():
    mnt = os.environ.get("WB_RAM_MNT", "/Volumes/ChromeRAMCache")
    return os.path.join(mnt, ".wb_runtime", "shared_metrics.json")


def collect(now=None):
    """采集一次共享指标；全部只读，不创建目录。"""
    now = time.time() if now is None else now
    mnt = os.environ.get("WB_RAM_MNT", "/Volumes/ChromeRAMCache")
    home = os.path.expanduser("~")
    ram = statvfs_mib(mnt) if os.path.isdir(mnt) else (0, 0, 0)
    disk = statvfs_mib(home)
    running, ports = chrome_probe()
    return {
        "ts": round(now, 2),
        "ram_mounted": bool(ram[0]),
        "ram_total_mib": ram[0],
        "ram_used_mib": ram[1],
        "ram_avail_mib": ram[2],
        "disk_avail_mib": disk[2],
        "mem_avail_mib": vm_stat_free_inactive_mib(),
        "chrome_running": running,
        "chrome_ports": ports,
    }


def write_runtime(data, path=None):
    """原子写入内存盘 runtime（不写真实磁盘）；内存盘未挂载时直接跳过。"""
    fp = path or runtime_path()
    if not os.path.isdir(os.path.dirname(fp)):
        return False
    tmp = fp + ".tmp.%d" % os.getpid()
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, fp)
        return True
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


def read_runtime(max_age=6.0, path=None, now=None):
    """读取共享快照；过期或无效返回 None，调用方回退自有采集。"""
    fp = path or runtime_path()
    try:
        with open(fp, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict):
        return None
    now = time.time() if now is None else now
    ts = float(d.get("ts", 0) or 0)
    if ts <= 0 or now - ts > max_age:
        return None
    return d
