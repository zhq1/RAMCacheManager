#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""共享只读文件句柄快照：一次全量 lsof 供多卷/多守护复用。

问题：volume_open_files / _volume_busy / slice_pool / social / vram_tier 各自
调用 `lsof -n -P ...`，单次约 300-450ms，多个守护与逐卷检查叠加会反复扫描全系统。

方案：
  * 单次 `lsof -n -P -F pftn` 解析全部打开路径（含是否常规文件与 pid）；
  * 进程内 TTL 缓存 + 可选跨进程缓存文件（放在内存盘 hot_io，TTL 2s，原子替换）；
  * lsof 不可用/失败返回 None，调用方按各自保守策略处理（-1 / 忙）。
"""
import json
import os
import subprocess
import time

TTL = float(os.environ.get("WB_RAM_LSOF_TTL", "2.0"))
LSOF = "/usr/sbin/lsof"
_CACHE = {"ts": 0.0, "snap": None, "pid": os.getpid()}


def _ram_cache_dir():
    env = os.environ.get("WB_RAM_LSOF_CACHE_DIR")
    if env:
        return env if os.path.isdir(env) else None
    home = os.environ.get("WB_RAM_HOME") or os.path.join(
        os.path.expanduser("~"), "Library", "Application Support", "RAMCacheManager")
    hot = os.path.join(home, "Partitions", "hot_io")
    try:
        if os.path.isdir(hot) and os.path.ismount(hot) and os.access(hot, os.W_OK):
            return hot
    except OSError:
        pass
    return None


def _cache_path():
    d = _ram_cache_dir()
    return os.path.join(d, "lsof_snapshot.json") if d else None


def _normalize_snap(ts, items):
    allp, regp = {}, {}
    for it in items or []:
        try:
            path, pids, is_reg = str(it[0]), it[1], int(it[2])
        except (TypeError, ValueError, IndexError):
            continue
        if not path.startswith("/"):
            continue
        pset = set(str(x) for x in (pids or []))
        allp.setdefault(path, set()).update(pset)
        if is_reg:
            regp.setdefault(path, set()).update(pset)
    return {"ts": float(ts), "all": allp, "reg": regp}


def _load_file_cache(now, ttl):
    p = _cache_path()
    if not p:
        return None
    try:
        st = os.stat(p)
        if now - st.st_mtime > max(ttl * 4, 30.0):
            return None
        with open(p, "r", encoding="utf-8") as f:
            d = json.load(f)
        ts = float(d.get("ts") or 0.0)
        if ts <= 0 or now - ts > ttl or ts > now + 5.0:
            return None
        return _normalize_snap(ts, d.get("items"))
    except (OSError, ValueError, TypeError):
        return None


def _save_file_cache(snap):
    p = _cache_path()
    if not p:
        return
    try:
        items = []
        for path, pids in snap["all"].items():
            items.append([path, sorted(pids), 1 if path in snap["reg"] else 0])
        tmp = "%s.tmp.%d" % (p, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"ts": snap["ts"], "items": items}, f, ensure_ascii=False,
                      separators=(",", ":"))
        os.replace(tmp, p)
    except OSError:
        pass


def _run_lsof(now):
    try:
        r = subprocess.run([LSOF, "-n", "-P", "-F", "pftn"],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15)
    except Exception:
        return None
    if getattr(r, "returncode", 0) not in (0, 1):
        return None
    raw = r.stdout or b""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "ignore")
    pid, typ = "", ""
    allp, regp = {}, {}
    for line in raw.splitlines():
        if not line:
            continue
        tag, val = line[0], line[1:]
        if tag == "p":
            pid = val
        elif tag == "t":
            typ = val
        elif tag == "n":
            if not val.startswith("/"):
                continue
            allp.setdefault(val, set()).add(pid)
            if typ == "REG":
                regp.setdefault(val, set()).add(pid)
    return {"ts": float(now), "all": allp, "reg": regp}


def snapshot(now=None, ttl=None, force=False):
    """返回 {"ts", "all": {path: pids}, "reg": {path: pids}}；失败返回 None。"""
    now = time.time() if now is None else float(now)
    ttl = TTL if ttl is None else float(ttl)
    if _CACHE.get("pid") != os.getpid():
        _CACHE.update({"ts": 0.0, "snap": None, "pid": os.getpid()})
    if not force and _CACHE["snap"] is not None and 0 <= now - _CACHE["ts"] <= ttl:
        return _CACHE["snap"]
    if not force:
        fs = _load_file_cache(now, ttl)
        if fs is not None:
            _CACHE.update({"ts": fs["ts"], "snap": fs})
            return fs
    snap = _run_lsof(now)
    if snap is None:
        return None
    _CACHE.update({"ts": snap["ts"], "snap": snap})
    _save_file_cache(snap)
    return snap


def _under(path, root):
    if not path or not root:
        return False
    p = str(path)
    # 删除中的文件在 lsof 中带 " (deleted)" 后缀
    if p.endswith(" (deleted)"):
        p = p[:-len(" (deleted)")]
    r = str(root).rstrip("/") or "/"
    return p == r or p.startswith(r + "/")


def count_under(root, snap=None, now=None):
    """统计挂载点下打开路径数；检测不可用返回 -1。"""
    snap = snapshot(now=now) if snap is None else snap
    if snap is None:
        return -1
    roots = {str(root).rstrip("/") or "/"}
    try:
        roots.add(os.path.realpath(root).rstrip("/") or "/")
    except OSError:
        pass
    n = 0
    for p in snap.get("all") or {}:
        if any(_under(p, r) for r in roots):
            n += 1
    return n


def reg_refs_under(root, snap=None, now=None):
    """统计挂载点下常规文件(REG)引用数与 pid 集合；检测不可用返回 (None, set())。"""
    snap = snapshot(now=now) if snap is None else snap
    if snap is None:
        return None, set()
    roots = {str(root).rstrip("/") or "/"}
    try:
        roots.add(os.path.realpath(root).rstrip("/") or "/")
    except OSError:
        pass
    refs, pids = 0, set()
    for p, ps in (snap.get("reg") or {}).items():
        if any(_under(p, r) for r in roots):
            refs += 1
            pids.update(str(x) for x in ps if x)
    return refs, pids


def paths(snap=None, now=None):
    """全部打开路径集合（含目录/非常规文件）；检测不可用返回 None。"""
    snap = snapshot(now=now) if snap is None else snap
    if snap is None:
        return None
    return set((snap.get("all") or {}).keys())


_LIBPROC = []


def _libproc():
    if _LIBPROC:
        return _LIBPROC[0]
    try:
        import ctypes
        lib = ctypes.CDLL("/usr/lib/libproc.dylib")
        lib.proc_name.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        lib.proc_name.restype = ctypes.c_int
        _LIBPROC.append(lib)
        return lib
    except Exception:
        _LIBPROC.append(None)
        return None


def pid_name(pid):
    """进程短名（libproc proc_name）；失败返回空串。"""
    lib = _libproc()
    if lib is None:
        return ""
    try:
        import ctypes
        b = ctypes.create_string_buffer(64)
        r = lib.proc_name(int(pid), b, 64)
        return b.value.decode("utf-8", "ignore") if r > 0 else ""
    except Exception:
        return ""


def stale_indexer_pids(root, snap=None):
    """root 下持有『路径已不存在』陈旧句柄的进程 [(pid, comm)]。

    典型：system_helpd 迁走后 CoreSpotlight 仍 pin 旧 index 文件句柄，令 RAM 卷永远 busy。
    只返回陈旧句柄持有者（活句柄的进程不会出现在结果里）；进程名由调用方按白名单过滤。
    """
    snap = snapshot() if snap is None else snap
    if not snap:
        return []
    roots = {str(root).rstrip("/") or "/"}
    try:
        roots.add(os.path.realpath(root).rstrip("/") or "/")
    except OSError:
        pass
    out = {}
    for path, pids in (snap.get("all") or {}).items():
        if not any(_under(path, r) for r in roots):
            continue
        p = path[:-len(" (deleted)")] if path.endswith(" (deleted)") else path
        try:
            if os.path.exists(p):
                continue  # 活句柄不视为陈旧
        except OSError:
            pass
        for pid in (pids or ()):
            try:
                ip = int(pid)
            except (TypeError, ValueError):
                continue
            if ip <= 1 or ip == os.getpid() or ip in out:
                continue
            out[ip] = pid_name(ip)
    return [(ip, nm) for ip, nm in out.items() if nm]


def reset_cache():
    """清除进程内缓存（测试用）。"""
    _CACHE.update({"ts": 0.0, "snap": None, "pid": os.getpid()})
