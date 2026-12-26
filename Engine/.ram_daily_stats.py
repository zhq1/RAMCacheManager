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
                os.fsync(fd)
            finally:
                os.close(fd)
            if path == WAL and os.path.getsize(path) >= WAL_COMPACT_BYTES:
                _compact_current()
            prune(day)
        return {"ok": True, "path": path, "bytes": len(line)}
    except OSError as e:
        return {"ok": False, "error": repr(e)}


def snapshot(day=None):
    """返回当天每个来源的最新一条计数器（损坏行自动跳过）。"""
    day = day or day_stamp()
    path = _paths(day)
    out = {}
    for ln in _read_lines(path):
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


def merge_max(source, current, keys, day=None):
    """把 WAL 中同日同来源计数器与 current 逐项取最大值，防崩溃回退。"""
    cur = dict(current or {})
    row = (snapshot(day) or {}).get(str(source)) or {}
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
