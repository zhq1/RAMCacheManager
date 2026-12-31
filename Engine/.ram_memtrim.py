#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""守护进程常驻内存回收（macOS malloc_zone_pressure_relief + 周期性 gc）。

Python 守护长期运行后，短生命周期 dict/JSON/解析对象会让 pymalloc 区域碎片化：
实测 coordinator 实际分配约 8.6 MiB 却常驻约 40 MiB MallocHelperZone 页，
HUD 分配约 5 MiB 常驻约 35 MiB。定时 gc + 内存压力回收把空闲页归还内核，
降低全部常驻守护的真实内存占用（对 swap 高压场景直接释放物理页）。

无该 API 的平台/调用失败时静默 no-op；按间隔节流，默认 60s。
"""
import gc
import os
import time

INTERVAL = float(os.environ.get("WB_RAM_MEMTRIM_INTERVAL", "60"))
# 自回收兜底：Python 3.9 pymalloc 区域在长时间小对象分配后只增不减（allocated ~8MiB 却常驻 90MiB+），
# 监督守护（DaemonSupervisor 会自动重启失败/退出的子守护）在常驻内存超过阈值且运行足够久时主动退出重启。
MIN_UPTIME = float(os.environ.get("WB_RAM_MEMTRIM_MIN_UPTIME", "900"))
START = time.time()
_LAST = [0.0]
_FN = None
_PROBED = [False]
_LIBPROC = []


def _relief_fn():
    if _PROBED[0]:
        return _FN
    _PROBED[0] = True
    try:
        import ctypes
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        fn = lib.malloc_zone_pressure_relief
        fn.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        fn.restype = ctypes.c_size_t
        _FN = fn
    except Exception:
        _FN = None
    return _FN


def maybe(now=None, interval=None, collect=True):
    """到间隔则执行 gc + 压力回收；返回释放字节数（不可用/未到间隔返回 0）。"""
    now = time.time() if now is None else float(now)
    iv = INTERVAL if interval is None else float(interval)
    if iv > 0 and now - _LAST[0] < iv:
        return 0
    _LAST[0] = now
    try:
        if collect:
            gc.collect()
        fn = _relief_fn()
        if not fn:
            return 0
        return int(fn(None, 0))
    except Exception:
        return 0


def rss_mib(pid=None):
    """当前进程常驻物理内存（MiB）；查询失败返回 0（不触发回收）。"""
    try:
        import ctypes
        import struct
        lib = _LIBPROC[0] if _LIBPROC else None
        if lib is None:
            lib = ctypes.CDLL("/usr/lib/libproc.dylib")
            lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64,
                                         ctypes.c_void_p, ctypes.c_int]
            lib.proc_pidinfo.restype = ctypes.c_int
            _LIBPROC.append(lib)
        buf = (ctypes.c_ubyte * 128)()
        r = lib.proc_pidinfo(int(pid or os.getpid()), 4, 0, buf, ctypes.sizeof(buf))
        if r <= 0:
            return 0.0
        return struct.unpack_from("<Q", bytes(buf), 8)[0] / 1048576.0
    except Exception:
        return 0.0


def should_recycle(limit_mib, now=None):
    """常驻内存超过 limit_mib 且已运行 MIN_UPTIME 秒 → 建议守护在安全点退出由监督器重启。"""
    try:
        limit = float(limit_mib or 0)
    except (TypeError, ValueError):
        return False
    if limit <= 0:
        return False
    now = time.time() if now is None else float(now)
    if now - START < MIN_UPTIME:
        return False
    return rss_mib() >= limit


def reset():
    """测试用：重置节流状态。"""
    _LAST[0] = 0.0
