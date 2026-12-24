#!/usr/bin/env python3
"""共享内存盘智能缓存清理：仅清理白名单可再生缓存，按 mtime 从旧到新。

不删除任何项目数据/Cookie/本地存储；仅当容量脚本判定无法扩容且余量不足时调用。
用法：.ram_cache_clean.py [--mnt PATH] [--reserve-mib N] [--max-age-hours H] [--dry-run]
输出 JSON：deleted_files, freed_mib, eligible_mib, kept_recent_mib
"""
import argparse
import json
import os
import sys
import time

# 仅这些相对路径下的普通文件属于可再生缓存；目录本身永不删除
CACHE_ROOTS = (
    "Default/Default/Cache",
    "Default/Default/Code Cache",
    "Default/Default/GPUCache",
    "Default/def/Cache",
    "CleanUp/Caches",
    # 多应用纳管：仅可再生缓存前缀；重要回写数据不在此列
    "Apps/workbuddy/wbswitch/",
    "Apps/workbuddy/wb_switch/",
    "Apps/system/",
    "Dev/go-build",
)
# 目录名/文件名命中即跳过（项目数据、身份态、登录态）
PROTECTED = (
    "Cookies", "Local Storage", "IndexedDB", "Session Storage",
    "Login Data", "Preferences", "records", "HTTPStorages", "Menu",
    "wb-lottery", "databases", "Service Worker",
)


def is_protected(rel):
    parts = rel.replace("\\", "/").split("/")
    return any(p in PROTECTED for p in parts)


def under_cache_root(rel):
    r = rel.replace("\\", "/")
    for root in CACHE_ROOTS:
        if root.endswith("/"):
            if r.startswith(root):
                return True
        elif r.startswith(root + "/"):
            return True
    return False


def scan(mnt, max_age_hours):
    """返回按 mtime 升序排列的 (mtime, size, path) 与近期缓存总量。"""
    now = time.time()
    cutoff = now - max_age_hours * 3600
    candidates = []
    recent_mib = 0
    for root in CACHE_ROOTS:
        base = os.path.join(mnt, root)
        if not os.path.isdir(base):
            continue
        for dirpath, _, filenames in os.walk(base, followlinks=False):
            for fn in filenames:
                p = os.path.join(dirpath, fn)
                rel = os.path.relpath(p, mnt)
                if is_protected(rel) or not under_cache_root(rel):
                    continue
                try:
                    st = os.lstat(p)
                except OSError:
                    continue
                if not os.path.isfile(p) or os.path.islink(p):
                    continue
                mib = st.st_size / 1048576.0
                if st.st_mtime <= cutoff:
                    candidates.append((st.st_mtime, st.st_size, p))
                else:
                    recent_mib += mib
    candidates.sort(key=lambda x: x[0])
    return candidates, recent_mib


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--mnt", default=os.environ.get("WB_RAM_MNT", "/Volumes/ChromeRAMCache"))
    p.add_argument("--reserve-mib", type=int, default=96)
    p.add_argument("--max-age-hours", type=float, default=24.0)
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args()
    if not os.path.isdir(a.mnt):
        print(json.dumps({"deleted_files": 0, "freed_mib": 0,
                          "eligible_mib": 0, "kept_recent_mib": 0}))
        return 0
    cands, recent = scan(a.mnt, a.max_age_hours)
    eligible = sum(x[1] for x in cands) / 1048576.0
    target_bytes = max(32, a.reserve_mib // 2) * 1048576
    freed = 0
    deleted = 0
    for _, size, path in cands:
        if freed >= target_bytes:
            break
        if not a.dry_run:
            try:
                os.unlink(path)
            except OSError:
                continue
        freed += size
        deleted += 1
    print(json.dumps({
        "deleted_files": deleted,
        "freed_mib": round(freed / 1048576.0, 2),
        "eligible_mib": round(eligible, 2),
        "kept_recent_mib": round(recent, 2),
        "dry_run": bool(a.dry_run),
    }))
    return 0


if __name__ == "__main__":
    sys.exit(main())
