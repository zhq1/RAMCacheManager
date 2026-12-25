#!/usr/bin/env python3
"""本程序自产磁盘残留的智能清理兜底（只清理自身日志/临时/缓存，绝不触碰用户数据）。

策略：
  1) 仅作用于 RAM_HOME 下的 logs / 日志 / 调试日志 三个自产目录；
  2) 受保护状态文件（今日口径与交割报告）保留；调试日志仅保留当天；
  3) 普通日志超过 3 天删除；目录总量超过 16 MiB 时按 mtime 从旧到新裁剪；
  4) 残留 *.tmp.*、超过 1 天的 *.lock、Engine/__pycache__/*.pyc 自动清理；
  5) 跳过符号链接、目录、RAM_HOME 之外任何路径；不修改用户配置与备份。

用法：
  .ram_self_clean.py --run      执行一次清理并输出 JSON
  .ram_self_clean.py --status   只读统计
  .ram_self_clean.py --dry-run  仅列出候选，不删除
"""
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
RAM_HOME = os.environ.get("WB_RAM_HOME",
                          os.path.join(HOME, "Library", "Application Support", "RAMCacheManager"))
KEEP_DAYS = float(os.environ.get("WB_RAM_SELF_CLEAN_KEEP_DAYS", "3"))
MAX_DIR_MIB = float(os.environ.get("WB_RAM_SELF_CLEAN_MAX_DIR_MIB", "16"))
LOCK_MAX_AGE = 86400.0
DEBUG_KEEP_SEC = 86400.0
PROTECTED = frozenset((
    "proc_io_daily.json", "ram_io_stats.json", "ram_io_phys_kernel_persist.json",
    "hotspot.json", "chrome_ram_disk.state", "ram_apps.state", "ram_learn.state",
    "smart_auto_state.json", "debug_last_report.json",
))
LOG_DIRS = ("logs", "日志", "调试日志")


def _safe(p):
    """确保路径严格位于 RAM_HOME 内且不是符号链接。"""
    try:
        root = os.path.realpath(RAM_HOME)
        real = os.path.realpath(p)
        return (real == root or real.startswith(root + os.sep)) and not os.path.islink(p)
    except OSError:
        return False


def _candidates(now=None):
    now = time.time() if now is None else now
    by_dir = {}
    for sub in LOG_DIRS:
        d = os.path.join(RAM_HOME, sub)
        if not os.path.isdir(d) or os.path.islink(d):
            continue
        files = []
        for name in os.listdir(d):
            p = os.path.join(d, name)
            if not _safe(p):
                continue
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if not os.path.isfile(p) or os.path.islink(p):
                continue
            age = now - st.st_mtime
            reason = ""
            if sub == "调试日志":
                if name.startswith("debug_") and age > DEBUG_KEEP_SEC and name != "debug_last_report.json":
                    reason = "debug_1day"
            if not reason and name not in PROTECTED:
                if ".tmp." in name and age > 3600:
                    reason = "tmp"
                elif name.endswith(".lock") and age > LOCK_MAX_AGE:
                    reason = "stale_lock"
                elif age > KEEP_DAYS * 86400:
                    reason = "old_log"
            files.append({"path": p, "name": name, "size": st.st_size, "mtime": st.st_mtime, "reason": reason})
        # 目录总量上限：仅裁剪非保护文件，按最旧优先
        cap = MAX_DIR_MIB * 1048576
        total = sum(f["size"] for f in files)
        if total > cap:
            for f in sorted(files, key=lambda x: x["mtime"]):
                if total <= cap:
                    break
                if f["name"] in PROTECTED or f.get("reason"):
                    continue
                f["reason"] = "dir_cap"
                total -= f["size"]
        by_dir[sub] = files
    # Python 字节码缓存（可再生，非源码）
    cache_dir = os.path.join(HERE, "__pycache__")
    if os.path.isdir(cache_dir) and not os.path.islink(cache_dir):
        files = []
        for name in os.listdir(cache_dir):
            if name.endswith(".pyc"):
                p = os.path.join(cache_dir, name)
                try:
                    st = os.lstat(p)
                except OSError:
                    continue
                if os.path.isfile(p) and not os.path.islink(p):
                    files.append({"path": p, "name": name, "size": st.st_size,
                                  "mtime": st.st_mtime, "reason": "pyc"})
        if files:
            by_dir["__pycache__"] = files
    return by_dir


def run(now=None, dry_run=False):
    by_dir = _candidates(now)
    deleted = 0
    freed = 0
    detailed = {}
    for sub, files in by_dir.items():
        picks = [f for f in files if f.get("reason")]
        detailed[sub] = {"total": len(files), "picked": len(picks),
                         "freed_mib": round(sum(f["size"] for f in picks) / 1048576.0, 3)}
        if not dry_run:
            for f in picks:
                try:
                    if _safe(f["path"]) and os.path.isfile(f["path"]) and not os.path.islink(f["path"]):
                        os.unlink(f["path"])
                        deleted += 1
                        freed += f["size"]
                except OSError:
                    continue
    return {"ok": True, "dry_run": dry_run, "deleted": deleted,
            "freed_mib": round(freed / 1048576.0, 3), "by_dir": detailed}


def status(now=None):
    by_dir = _candidates(now)
    return {"ok": True, "by_dir": {
        k: {"total": len(v), "picked": sum(1 for f in v if f.get("reason")),
            "size_mib": round(sum(f["size"] for f in v) / 1048576.0, 3)}
        for k, v in by_dir.items()}}


def main():
    a = set(sys.argv[1:])
    out = run(dry_run="--dry-run" in a) if ("--run" in a or "--dry-run" in a) else status()
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
