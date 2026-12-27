#!/usr/bin/env python3
"""进程级真实磁盘 I/O（libproc proc_pid_rusage RUSAGE_INFO_V4，活动监视器同源）。

口径：ri_diskio_bytesread / ri_diskio_byteswritten 为进程自启动以来的真实块设备读写字节，
由内核按进程累计，与「活动监视器 → 磁盘」列同源。按 PID + 启动时间差分后按当日累积，
避免进程重启重复计数；无法按目录/子目录归因（内核不提供目录级 I/O 计数）。

用法：
  .ram_proc_io.py --summary   输出当日按应用分组的真实读写 MiB
  .ram_proc_io.py --tick      单次采样（常驻守护每 15s 调用）
"""
import ctypes
import fcntl
import importlib.util
import json
import os
import struct
import time

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
RAM_HOME = os.environ.get("WB_RAM_HOME",
                          os.path.join(HOME, "Library", "Application Support", "RAMCacheManager"))
STATE = os.environ.get("WB_RAM_PROC_IO_STATE",
                       os.path.join(RAM_HOME, "logs", "proc_io_daily.json"))
MIN_INTERVAL = float(os.environ.get("WB_RAM_PROC_IO_MIN_INTERVAL", "60"))  # 多采样进程共存时同一窗口只累积一次（降低状态文件写盘）
MAX_DELTA_BYTES = 2 << 30  # 单进程单窗口异常跳变保护（2 GiB）
# rusage_info_v4: uuid[16]=2×u64, 随后 16 个 u64 字段，ri_diskio_bytesread/written 在索引 18/19
RUSAGE_INFO_V4 = 4
OFF_START = 80       # ri_proc_start_abstime (u64 index 10)
OFF_READ = 144       # ri_diskio_bytesread (u64 index 18)
OFF_WRITE = 152      # ri_diskio_byteswritten (u64 index 19)
_PREV = {}
_LIVE_PREV = {}
_LIVE_TS = 0.0
MAX_PREV_TRACK = 4096  # 进程基线保留上限：过小会在进程多的机器上丢失写入进程基线导致按应用写入漏计

try:
    _libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    _libc.proc_listpids.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]
    _libc.proc_listpids.restype = ctypes.c_int
    _libc.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    _libc.proc_pidpath.restype = ctypes.c_int
    _libc.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
    _libc.proc_pid_rusage.restype = ctypes.c_int
except OSError:
    _libc = None


def _app_key(path):
    low = (path or "").lower()
    name = os.path.basename(low)
    if "google chrome" in low or name == "chrome":
        return "chrome"
    if "cleanup_menu" in low or "cleanup.app" in low or name == "cleanup":
        return "cleanup"
    if "workbuddy" in low:
        return "workbuddy"
    if "qq" == name or "com.tencent.qq" in low or name.startswith("qq"):
        return "qq"
    if "wechat" in low or "xinwechat" in low or "微信" in path:
        return "wechat"
    if "safari" in low:
        return "safari"
    if name in ("mds", "mdworker", "mdworker_shared", "helpd", "geoservicesd", "coreaudiod",
                "window_server", "finder", "loginwindow", "distnoted", "cfprefsd", "launchd"):
        return "system"
    if any(k in name for k in ("node", "npm", "pnpm", "cargo", "rustc", "go", "python",
                               "clang", "git", "ruby", "java", "gradle", "uv", "dart", "flutter")):
        return "dev"
    return "other"


# 系统/网卡/后台守护进程不参与「分软件实时」排名；本程序自身采样开销同样排除
_NETWORK_SYSTEM_NAMES = frozenset({
    "kernel_task", "launchd", "window_server", "mds", "mdworker", "mdworker_shared",
    "mdnsresponder", "networkd", "airportd", "configd", "usbmuxd", "ntpd", "syslogd",
    "logd", "coreaudiod", "geoservicesd", "distnoted", "cfprefsd", "loginwindow",
    "finder", "helpd", "powerd", "thermalmonitord", "wifiagent", "wifid", "bluetoothd",
    "socketfilterfw", "softwareupdated", "sandboxd", "opendirectoryd", "securityd",
    "trustd", "ocspd", "diskarbitrationd", "fseventsd", "notifyd", "sysmond", "assertioned",
})


def _display_app(path):
    """可读应用名：优先 .app 包名 / 已知应用，否则取可执行文件名。"""
    low = (path or "").lower()
    name = os.path.basename(low)
    if "google chrome" in low or name == "chrome":
        return "Google Chrome"
    if "cleanup_menu" in low or "cleanup.app" in low or name == "cleanup":
        return "CleanUp"
    if "workbuddy" in low:
        return "WorkBuddy"
    if name == "qq" or "com.tencent.qq" in low or name.startswith("qq"):
        return "QQ"
    if "wechat" in low or "xinwechat" in low or "微信" in path:
        return "微信"
    if "safari" in low:
        return "Safari"
    if "visual studio code" in low or name == "code":
        return "VS Code"
    if "cursor" in low:
        return "Cursor"
    if "ramcachemanager" in low:
        return "RAMCacheManager"
    if ".app/" in low:
        bundle = low.split(".app/")[0].rsplit("/", 1)[-1]
        return bundle.replace("_", " ").title() if bundle else name
    return name or "unknown"


def _skip_infra(path, display):
    low = (path or "").lower()
    name = os.path.basename(low)
    if name in _NETWORK_SYSTEM_NAMES or display.lower() in _NETWORK_SYSTEM_NAMES:
        return True
    if low.startswith(("/usr/sbin/", "/usr/libexec/", "/system/library/")):
        return True
    if "ramcachemanager" in low:
        return True  # 排除本程序自身采样与守护开销，避免自身逻辑写淹没真实应用
    return False


def live_snapshot(now=None):
    """纯内存进程快照（零磁盘写入），供 Swift 常驻进程做精确窗口差分。"""
    now = time.time() if now is None else now
    cur = snapshot()
    by_pid = {}
    for pid, (start, rd, wr, path) in cur.items():
        disp = _display_app(path)
        if _skip_infra(path, disp):
            continue
        by_pid[str(pid)] = [int(start), int(rd), int(wr), disp]
    return {
        "ok": bool(_libc), "source": "rusage-v4-snapshot", "ts": round(now, 2),
        "by_pid": by_pid,
        "note": "进程逻辑读写快照（已排除系统/网卡后台与本程序自身采样开销），由主程序按真实窗口差分。",
    }


def snapshot():
    """返回 {pid: (start_abstime, read_bytes, write_bytes, path)}；只读，不创建目录。"""
    if not _libc:
        return {}
    buf = ctypes.create_string_buffer(16384)
    n = _libc.proc_listpids(1, 0, buf, len(buf))
    if n <= 0:
        return {}
    pids = struct.unpack("<%dI" % (n // 4), buf.raw[:n])
    out = {}
    rb = ctypes.create_string_buffer(1024)
    pb = ctypes.create_string_buffer(1024)
    for pid in pids:
        if pid <= 0:
            continue
        if _libc.proc_pid_rusage(pid, RUSAGE_INFO_V4, rb) != 0:
            continue
        try:
            # 三个字段不连续：start=80，diskio_read=144，diskio_written=152；
            # 之前从 80 连续解包会误把 child_user_time(96) 当成写盘字节，导致逻辑写虚高几个数量级。
            start = struct.unpack_from("<Q", rb.raw, OFF_START)[0]
            rd = struct.unpack_from("<Q", rb.raw, OFF_READ)[0]
            wr = struct.unpack_from("<Q", rb.raw, OFF_WRITE)[0]
        except struct.error:
            continue
        m = _libc.proc_pidpath(pid, pb, len(pb))
        path = pb.value.decode("utf-8", "ignore") if m > 0 else ""
        out[int(pid)] = (int(start), int(rd), int(wr), path)
    return out


def _read_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _write_state(d):
    try:
        os.makedirs(os.path.dirname(STATE), exist_ok=True)
        tmp = STATE + ".tmp.%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
            f.flush()
        os.replace(tmp, STATE)
    except OSError:
        pass


def live(now=None):
    """在线分软件实时读写速率（纯内存差分，不写任何文件）。

    供 UI 每 5s 调用；首次调用若无内存基线，尝试从当日持久化状态继承最近一次快照，
    保证程序重启后立刻有在线速率而不是长时间显示 0。
    """
    global _LIVE_PREV, _LIVE_TS
    now = time.time() if now is None else now
    cur = snapshot()
    if not _LIVE_PREV:
        # CLI 每次为独立进程，内存基线不可跨进程复用：回退到当日持久快照差分
        # （tick 每 60s 更新，零额外写盘；程序关闭重开后仍能立即给出真实平均速率）
        st = _read_state()
        prev = st.get("prev") or {}
        ts = float(st.get("ts", 0) or 0)
        if isinstance(prev, dict) and ts > 0 and 0 < now - ts <= 86400:
            _LIVE_PREV = {int(k): tuple(v) for k, v in prev.items()
                          if isinstance(v, list) and len(v) == 4}
            _LIVE_TS = ts
    dt = max(0.2, now - _LIVE_TS) if _LIVE_TS > 0 else 0.0
    by_app = {}
    for pid, (start, rd, wr, path) in cur.items():
        old = _LIVE_PREV.get(pid)
        if old and old[0] == start and dt > 0:
            dr = min(max(0, rd - old[1]), MAX_DELTA_BYTES)
            dw = min(max(0, wr - old[2]), MAX_DELTA_BYTES)
            k = _app_key(path)
            ent = by_app.setdefault(k, {"read_bytes": 0, "write_bytes": 0})
            ent["read_bytes"] += dr
            ent["write_bytes"] += dw
    _LIVE_PREV = cur
    _LIVE_TS = now
    out = {}
    for k, v in by_app.items():
        out[k] = {
            "read_mib": round(v["read_bytes"] / 1048576.0, 3),
            "write_mib": round(v["write_bytes"] / 1048576.0, 3),
            "read_rate_mibps": round(v["read_bytes"] / 1048576.0 / dt, 4),
            "write_rate_mibps": round(v["write_bytes"] / 1048576.0 / dt, 4),
        }
    return {
        "ok": bool(_libc), "source": "rusage-v4-live", "ts": round(now, 2),
        "window_sec": round(dt, 2), "by_app": out,
        "total_read_rate_mibps": round(sum(x["read_rate_mibps"] for x in out.values()), 4),
        "total_write_rate_mibps": round(sum(x["write_rate_mibps"] for x in out.values()), 4),
        "metric": "logical-io-rate",
        "note": "在线分软件速率（进程逻辑读写，含页缓存合并与内存盘写，仅作活跃度与排名参考；真实物理盘写以 ioreg 为准）。",
    }


def tick(now=None):
    """单次差分采样并累积到当日按应用分组；文件锁 + 时间窗避免重复进程双计。"""
    global _PREV
    now = time.time() if now is None else now
    day = time.strftime("%F", time.localtime(now))
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    gap_sec = 0.0
    with open(STATE + ".lock", "a+", encoding="utf-8") as lk:
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
        d = _read_state()
        last_ts = float(d.get("ts", 0) or 0)
        gap_sec = max(0.0, now - last_ts) if last_ts > 0 else 0.0
        if d.get("day") == day and now - last_ts < MIN_INTERVAL:
            fcntl.flock(lk.fileno(), fcntl.LOCK_UN)
            return summary(now=now)
        cur = snapshot()
        days = d.get("days") if isinstance(d.get("days"), dict) else {}
        today = days.get(day) if isinstance(days.get(day), dict) else {}
        prev = d.get("prev") or {}
        _PREV = {int(k): tuple(v) for k, v in prev.items()
                 if isinstance(v, list) and len(v) == 4}
        matched = 0
        for pid, (start, rd, wr, path) in cur.items():
            old = _PREV.get(pid)
            if old and old[0] == start:
                dr = min(max(0, rd - old[1]), MAX_DELTA_BYTES)
                dw = min(max(0, wr - old[2]), MAX_DELTA_BYTES)
                key = _app_key(path)
                ent = today.setdefault(key, [0, 0])
                ent[0] += dr
                ent[1] += dw
                matched += 1
            _PREV[pid] = (start, rd, wr, path)
        for pid in list(_PREV):
            if pid not in cur:
                _PREV.pop(pid, None)
        # 离线缺口兜底：程序关闭期间未存活的进程无法由 rusage 归属，用内核块设备差分提供真实物理写参考
        phys_now = float(_physical_summary().get("physical_write_mib", 0.0) or 0.0)
        gap_phys = max(0.0, phys_now - float(d.get("last_phys_total", phys_now) or 0.0))
        gap_detected = gap_sec >= 600
        if gap_detected and gap_phys > 0:
            ent = today.setdefault("offline_unattributed", [0, 0])
            ent[1] += int(gap_phys * 1048576)
        days = {k: v for k, v in days.items() if k == day}
        days[day] = today
        keep_prev = dict(list(_PREV.items())[-MAX_PREV_TRACK:])
        _write_state({"day": day, "days": days,
                      "prev": {str(k): list(v) for k, v in keep_prev.items()},
                      "ts": now, "source": "rusage-v4",
                      "gap_sec": round(gap_sec, 1),
                      "coverage": round(matched / max(1, len(prev)), 3),
                      "gap_physical_write_mib": round(gap_phys, 2),
                      "last_phys_total": phys_now})
        fcntl.flock(lk.fileno(), fcntl.LOCK_UN)
    return summary(now=now)


def _physical_summary():
    """真实块设备写入（ioreg IOBlockStorageDriver，与「状态」页同源），只读不落盘。"""
    out = {"physical_write_mib": 0.0, "ram_write_mib": 0.0, "available": False}
    try:
        spec = importlib.util.spec_from_file_location("wb_proc_io_ramio", os.path.join(HERE, ".ram_io.py"))
        io = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(io)
        ps = io.physical_kernel_summary() or {}
        ks = io.kernel_summary() or {}
        if ps.get("available", True) and isinstance(ps, dict):
            out["physical_write_mib"] = round(float(ps.get("today_write_mib", 0.0) or 0.0), 2)
            out["available"] = bool(ps.get("ok", True))
        if isinstance(ks, dict):
            out["ram_write_mib"] = round(float(ks.get("today_write_mib", 0.0) or 0.0), 2)
    except Exception:
        pass
    return out


def summary(now=None):
    """返回当日进程级逻辑读写（rusage）与真实块设备写（ioreg）。

    重要口径说明：rusage 的 ri_diskio_byteswritten 是内核按进程记账的磁盘写入字节
    （块设备层，活动监视器同源；RAM 盘写入也计入），不等于物理 SSD 净写入。因此：
      - 真实物理盘写入只看 physical_write_mib（ioreg 块设备 Bytes (Write) 差分）
      - by_app 仅作进程活跃度参考，不得当作「真实磁盘写入量」展示
    """
    now = time.time() if now is None else now
    day = time.strftime("%F", time.localtime(now))
    d = _read_state()
    today = ((d.get("days") or {}).get(day) or {})
    by_app = {}
    for k, v in today.items():
        if isinstance(v, list) and len(v) == 2:
            by_app[k] = {"read_mib": round(float(v[0]) / 1048576.0, 2),
                         "write_mib": round(float(v[1]) / 1048576.0, 2)}
    phys = _physical_summary()
    return {
        "ok": bool(_libc),
        "source": "rusage-v4",
        "day": day,
        "by_app": by_app,
        "total_read_mib": round(sum(x["read_mib"] for x in by_app.values()), 2),
        "total_write_mib": round(sum(x["write_mib"] for x in by_app.values()), 2),
        "physical_write_mib": phys["physical_write_mib"],
        "ram_write_mib": phys["ram_write_mib"],
        "physical_available": phys["available"],
        "gap_sec": round(float(d.get("gap_sec", 0) or 0), 1),
        "coverage": float(d.get("coverage", 1.0) if d.get("coverage") is not None else 1.0),
        "gap_physical_write_mib": round(float(d.get("gap_physical_write_mib", 0) or 0), 2),
        "metric": "logical-io-vs-physical",
        "note": "by_app 为进程逻辑写入（rusage，含页缓存重复写/内存盘写入/写放大，不是物理盘写入，禁止当真实磁盘写展示）；真实物理盘写入为 physical_write_mib（ioreg 块设备 Bytes (Write) 差分，与状态页同源）。",
        "fallback_note": "关闭程序期间已退出进程无法归属；当采样间隔 ≥600s 时以内核 ioreg 物理盘差分作为 offline_unattributed 兜底参考，不伪造分软件归属。",
    }


def main():
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("--tick", action="store_true")
    p.add_argument("--summary", action="store_true")
    p.add_argument("--live", action="store_true")
    p.add_argument("--live-snapshot", action="store_true")
    a = p.parse_args()
    out = live_snapshot() if a.live_snapshot else (live() if a.live else (tick() if a.tick else summary()))
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
