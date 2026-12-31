#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""崩溃安全的当日读写统计 WAL（仅记当天，低频单行 append + fsync）。

背景：UserDefaults / 节流 state 在 SIGKILL、崩溃或同日重启时可能丢失
最后数秒至 60 秒的累计；本模块按「当天 + 来源」记录单调计数器快照，
写入为单行 JSON + fsync，恢复时与既有 state 取 max，保证：
1. 同一天崩溃/重启 App/重启电脑，当日累计不回退、不重算；
2. 跨天自动切新文件，最多保留 2 天，磁盘写入量极低（约 200B/次）。
"""
import json
import os
import sys
import time
from contextlib import contextmanager

try:
    import fcntl
except ImportError:  # pragma: no cover - 本项目运行于 macOS
    fcntl = None

HOME = os.path.expanduser("~")
RAM_HOME = os.environ.get("WB_RAM_HOME", os.path.join(HOME, "Library", "Application Support", "RAMCacheManager"))
LOG_DIR = os.environ.get("WB_RAM_DAILY_LOG_DIR", os.path.join(RAM_HOME, "日志"))
WAL = os.environ.get("WB_RAM_DAILY_WAL", os.path.join(LOG_DIR, "daily_stats.jsonl"))
KEEP_DAYS = 2
WAL_COMPACT_BYTES = 1024 * 1024
# 高频 record 的 fsync 节流：同进程内最短间隔（秒），仍保持单行原子 append；
# 崩溃最多丢失该窗口内的最后一条快照（state/下一采样取 max 兜底，计数不回退）。
FSYNC_MIN_INTERVAL = float(os.environ.get("WB_RAM_DAILY_FSYNC_MIN", "10"))
_LAST_SYNC = {"ts": 0.0}
# snapshot 增量解析缓存：按 path 记录 (inode, size, mtime_ns, 已解析字节偏移, 结果)
_SNAP_CACHE = {}


@contextmanager
def _wal_lock():
    """Python 与 Swift 写入端共用文件锁，避免轮转/压缩时丢行。"""
    if fcntl is None:
        yield
        return
    os.makedirs(os.path.dirname(WAL), exist_ok=True)
    f = open(WAL + ".lock", "a+")
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        finally:
            f.close()


def _write_all(fd, data):
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        if n <= 0:
            raise OSError("short write")
        view = view[n:]


def _compact_current():
    """原子压缩当天 WAL，仅保留每个来源最新快照。"""
    latest = {}
    for ln in _read_lines(WAL):
        try:
            obj = json.loads(ln)
            src = str(obj.get("source") or "")
            if not src:
                continue
            prev = latest.get(src)
            if prev is None or float(obj.get("ts") or 0) >= float(prev.get("ts") or 0):
                latest[src] = obj
        except Exception:
            continue
    tmp = WAL + ".compact.%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as f:
        for obj in latest.values():
            f.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, WAL)


def day_stamp(ts=None):
    return time.strftime("%F", time.localtime(ts if ts is not None else time.time()))


def _paths(day=None):
    day = day or day_stamp()
    cur = WAL if day == day_stamp() else os.path.join(os.path.dirname(WAL), "daily_stats.%s.jsonl" % day)
    return cur


def _read_lines(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return [ln for ln in f if ln.strip()]
    except OSError:
        return []


def prune(day=None):
    """仅保留当天与前一天 WAL，避免长期堆积。"""
    day = day or day_stamp()
    d = os.path.dirname(WAL)
    try:
        names = os.listdir(d)
    except OSError:
        return []
    removed = []
    for n in names:
        if not (n == "daily_stats.jsonl" or (n.startswith("daily_stats.") and n.endswith(".jsonl"))):
            continue
        file_day = day_stamp() if n == "daily_stats.jsonl" else n[len("daily_stats."):-len(".jsonl")]
        if file_day != day and file_day != time.strftime("%F", time.localtime(time.time() - 86400)):
            try:
                os.unlink(os.path.join(d, n))
                removed.append(n)
            except OSError:
                pass
    return removed


def _rotate_if_needed(day):
    path = _paths(day)
    if path == WAL and os.path.exists(WAL):
        lines = _read_lines(WAL)
        old_day = ""
        for ln in reversed(lines):
            try:
                old_day = json.loads(ln).get("day") or ""
                break
            except Exception:
                continue
        if old_day and old_day != day:
            dest = os.path.join(os.path.dirname(WAL), "daily_stats.%s.jsonl" % old_day)
            try:
                os.replace(WAL, dest)
            except OSError:
                pass
    return path


def record(source, metrics, day=None, ts=None):
    """原子单行 append + fsync；metrics 仅含数值型单调计数器。"""
    day = day or day_stamp(ts)
    ts = ts if ts is not None else time.time()
    clean = {}
    for k, v in (metrics or {}).items():
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        clean[k] = int(v) if isinstance(v, int) else round(float(v), 4)
    if not clean:
        return {"ok": False, "error": "empty metrics"}
    clean.update({"day": day, "source": str(source), "ts": round(float(ts), 3)})
    line = (json.dumps(clean, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    try:
        with _wal_lock():
            path = _rotate_if_needed(day)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
            try:
                _write_all(fd, line)
                wall = time.time()
                if os.environ.get("WB_RAM_DAILY_FSYNC_ALWAYS") == "1" or \
                        wall - _LAST_SYNC["ts"] >= FSYNC_MIN_INTERVAL:
                    os.fsync(fd)
                    _LAST_SYNC["ts"] = wall
            finally:
                os.close(fd)
            if path == WAL and os.path.getsize(path) >= WAL_COMPACT_BYTES:
                _compact_current()
            prune(day)
        return {"ok": True, "path": path, "bytes": len(line)}
    except OSError as e:
        return {"ok": False, "error": repr(e)}


def _apply_wal_lines(snap, text, day):
    out = snap
    for ln in text.splitlines():
        if not ln.strip():
            continue
        try:
            obj = json.loads(ln)
        except Exception:
            continue
        if obj.get("day") != day or not obj.get("source"):
            continue
        src = str(obj["source"])
        prev = out.get(src) or {}
        if float(obj.get("ts") or 0) >= float(prev.get("ts") or 0):
            out[src] = obj
    return out


def invalidate_snapshot_cache(path=None):
    """清除快照增量缓存（测试或外部替换文件后调用）。"""
    if path is None:
        _SNAP_CACHE.clear()
    else:
        _SNAP_CACHE.pop(path, None)


def snapshot(day=None):
    """返回当天每个来源的最新一条计数器（损坏行自动跳过）。

    WAL 按 (inode, size, mtime_ns) 缓存解析结果：未变化直接命中；
    仅尾部追加时只解析新增字节（高频调用由每次全量解析 ~600KB 降到 μs 级）；
    文件被压缩/轮转替换时自动全量重建。
    """
    day = day or day_stamp()
    path = _paths(day)
    try:
        st = os.stat(path)
    except OSError:
        _SNAP_CACHE.pop(path, None)
        return {}
    ent = _SNAP_CACHE.get(path)
    # 同一 WAL 文件跨 0 点会被先后按不同 day 过滤：缓存必须带 day，
    # day 变化时强制全量重建，否则会把前一天的计数残留进新一天的 snapshot，
    # 导致跨日归零被 merge_max 的防回退机制顶回（今日累计带昨天旧账）。
    if ent and ent.get("day") == day and ent["ino"] == st.st_ino \
            and ent["size"] == st.st_size and ent["mtime_ns"] == st.st_mtime_ns:
        return dict(ent["snap"])
    if (ent and ent.get("day") == day and ent["ino"] == st.st_ino
            and st.st_size > ent["size"]
            and ent.get("pos") is not None and ent["pos"] <= st.st_size):
        try:
            with open(path, "rb") as f:
                f.seek(ent["pos"])
                raw = f.read()
        except OSError:
            raw = None
        if raw is not None:
            nl = raw.rfind(b"\n")
            usable = raw[:nl + 1] if nl >= 0 else b""
            snap = dict(ent["snap"])
            if usable:
                _apply_wal_lines(snap, usable.decode("utf-8", "ignore"), day)
            pos = ent["pos"] + len(usable)
            _SNAP_CACHE[path] = {"ino": st.st_ino, "size": st.st_size,
                                 "mtime_ns": st.st_mtime_ns, "pos": pos,
                                 "snap": snap, "day": day}
            return dict(snap)
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        _SNAP_CACHE.pop(path, None)
        return {}
    nl = data.rfind(b"\n")
    complete_end = nl + 1 if nl >= 0 else 0
    snap = _apply_wal_lines({}, data[:complete_end].decode("utf-8", "ignore"), day)
    _SNAP_CACHE[path] = {"ino": st.st_ino, "size": st.st_size,
                         "mtime_ns": st.st_mtime_ns, "pos": complete_end,
                         "snap": snap, "day": day}
    return dict(snap)


def merge_max(source, current, keys, day=None):
    """把 WAL 中同日同来源计数器与 current 逐项取最大值，防崩溃回退。

    防御：仅采纳 day 与目标日一致的记录，杜绝跨日旧账顶回新一天归零值。
    """
    cur = dict(current or {})
    row = (snapshot(day) or {}).get(str(source)) or {}
    if day and str(row.get("day") or "") != str(day):
        row = {}
    for k in keys:
        try:
            wv = float(row.get(k) or 0)
            cv = float(cur.get(k) or 0)
            if wv > cv:
                cur[k] = row[k]
        except (TypeError, ValueError):
            continue
    return cur


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "record":
        src, payload = sys.argv[2], json.loads(sys.argv[3]) if len(sys.argv) > 3 else {}
        print(json.dumps(record(src, payload), ensure_ascii=False))
    else:
        print(json.dumps({"ok": True, "day": day_stamp(), "snapshot": snapshot()}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
