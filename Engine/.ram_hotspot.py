#!/usr/bin/env python3
"""当日真实硬盘写入热点归因（只读、限深、带 60s 缓存）。

识别「当日往真实硬盘写入最多的软件」及其对应缓存目录，供刷新按钮与智能清理共用。
口径：按本地 00:00 起的 mtime 命中的普通文件大小下界估计（不含页缓存合并写），
只读 lstat/scandir，不创建目录、不安装软件、不跟随符号链接。
"""
import importlib.util
import json
import os
import stat
import time

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
RAM_HOME = os.environ.get("WB_RAM_HOME",
                          os.path.join(HOME, "Library", "Application Support", "RAMCacheManager"))
CACHE = os.environ.get("WB_RAM_HOTSPOT_CACHE", os.path.join(RAM_HOME, "logs", "hotspot.json"))
TTL = 60.0
MAX_DEPTH = 3
MAX_FILES_PER_DIR = 6000

# 应用 -> 候选缓存目录（只读存在性校验，不存在直接跳过）
APP_DIRS = {
    "Chrome": [
        "~/Library/Caches/Google/Chrome/Default/Cache",
        "~/Library/Caches/Google/Chrome/Default/Code Cache",
        "~/Library/Caches/Google/Chrome/Default/GPUCache",
        "~/Library/Application Support/Google/Chrome/Default/Cache",
        "~/Library/Application Support/Google/Chrome/Default/Code Cache",
        "~/Library/Application Support/Google/Chrome/Default/GPUCache",
    ],
    "微信": [
        "~/Library/Containers/com.tencent.xinWeChat/Data/Library/Caches",
        "~/Library/Application Support/com.tencent.xinWeChat",
    ],
    "QQ": [
        "~/Library/Containers/com.tencent.qq/Data/Library/Caches",
        "~/Library/Application Support/QQ",
    ],
    "WorkBuddy": [
        "~/.workbuddy/logs",
        "~/.workbuddy/projects",
        "~/Library/Application Support/com.tencent.workbuddy.mac",
        "~/Library/Caches/com.tencent.workbuddy.mac",
    ],
    "CleanUp": [
        "~/Library/Caches/com.Aodo365.CleanUpOffline",
        "~/Library/Application Support/com.Aodo365.CleanUpOffline",
    ],
    "Safari": [
        "~/Library/Caches/com.apple.Safari",
    ],
    "npm": ["~/.npm/_cacache"],
    "Cargo": ["~/.cargo/registry"],
    "Go": ["~/Library/Caches/go-build"],
    "pnpm": ["~/Library/pnpm/store", "~/.local/share/pnpm/store"],
    "Gradle": ["~/.gradle/caches"],
    "Xcode": ["~/Library/Developer/Xcode/DerivedData"],
    "Homebrew": ["~/Library/Caches/Homebrew"],
    "uv": ["~/Library/Caches/uv"],
    "Dart Pub": ["~/.pub-cache"],
}


def _wildcard_dirs():
    """微信多容器等带后缀的目录，只读展开。"""
    out = []
    container = os.path.join(HOME, "Library", "Containers")
    try:
        for d in os.listdir(container):
            if d.startswith("com.tencent.xinWeChat."):
                out.append(("微信", os.path.join(container, d, "Data", "Library", "Caches")))
    except OSError:
        pass
    return out


def _dir_stat(path, since):
    """限深统计当日写入下界（字节）与文件数；跳过 symlink 与保护目录。"""
    total = 0
    files = 0
    stack = [(path, 0)]
    skip = frozenset((".Trashes", ".Spotlight-V100", "__pycache__", ".wx_ramdisk"))
    while stack:
        cur, depth = stack.pop()
        try:
            with os.scandir(cur) as it:
                for e in it:
                    if e.name in skip or e.name.startswith("."):
                        continue
                    try:
                        if e.is_symlink():
                            continue
                        if e.is_dir(follow_symlinks=False):
                            if depth < MAX_DEPTH:
                                stack.append((e.path, depth + 1))
                            continue
                        if not e.is_file(follow_symlinks=False):
                            continue
                        st = e.stat(follow_symlinks=False)
                        if st.st_mtime >= since and st.st_size > 0:
                            total += st.st_size
                            files += 1
                            if files >= MAX_FILES_PER_DIR:
                                return total, files
                    except OSError:
                        continue
        except OSError:
            continue
    return total, files


def _candidate_dirs():
    """返回 [(app, path)]，只列本机真实存在的目录。"""
    out = []
    for app, dirs in APP_DIRS.items():
        for rel in dirs:
            p = os.path.normpath(os.path.expanduser(rel))
            if os.path.isdir(p) and not os.path.islink(p):
                out.append((app, p))
    out.extend((app, p) for app, p in _wildcard_dirs() if os.path.isdir(p))
    # 合并其它 Chrome 分身（以 Local State 的真实分身目录名为准，逐项独立统计）
    state = os.path.join(HOME, "Library", "Application Support", "Google", "Chrome", "Local State")
    try:
        with open(state, encoding="utf-8") as f:
            ic = ((json.load(f).get("profile") or {}).get("info_cache") or {})
        for prof in ic:
            if not prof or prof.startswith(".") or "/" in prof or ".." in prof:
                continue
            for sub in ("Cache", "Code Cache", "GPUCache"):
                for base in ("~/Library/Caches/Google/Chrome",
                             "~/Library/Application Support/Google/Chrome"):
                    p = os.path.normpath(os.path.expanduser(base + "/" + prof + "/" + sub))
                    if os.path.isdir(p) and not os.path.islink(p):
                        out.append(("Chrome", p))
    except Exception:
        pass
    return out


def _target_keys_for(app, path):
    """把热点目录映射到受管目标 ID（最长的路径优先）。"""
    keys = []
    try:
        spec = importlib.util.spec_from_file_location("wb_hot_apps", os.path.join(HERE, ".ram_apps.py"))
        apps = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(apps)
        for t in apps.TARGETS:
            src, ram = os.path.realpath(t["src"]), os.path.realpath(t["ram"])
            rp = os.path.realpath(path)
            if rp == src or rp.startswith(src + os.sep) or rp == ram or rp.startswith(ram + os.sep):
                keys.append(t["key"])
    except Exception:
        pass
    return sorted(set(keys))


def compute(force=False):
    """返回当日写入热点；60s 内命中缓存，force=True 强制重算。"""
    now = time.time()
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    if not force and os.path.isfile(CACHE):
        try:
            with open(CACHE, encoding="utf-8") as f:
                c = json.load(f)
            if c.get("day") == day and now - float(c.get("ts", 0)) <= TTL:
                c["cached"] = True
                return c
        except Exception:
            pass
    since = time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1))
    by_app = {}
    for app, path in _candidate_dirs():
        size, files = _dir_stat(path, since)
        if size <= 0:
            continue
        rec = by_app.setdefault(app, {"app": app, "bytes": 0, "files": 0, "dirs": []})
        rec["bytes"] += size
        rec["files"] += files
        rec["dirs"].append({"path": path, "mib": round(size / 1048576.0, 2), "files": files})
    apps = []
    for rec in by_app.values():
        rec["dirs"].sort(key=lambda d: -d["mib"])
        keys = set()
        for d in rec["dirs"]:
            keys.update(_target_keys_for(rec["app"], d["path"]))
        apps.append({
            "app": rec["app"],
            "write_mib": round(rec["bytes"] / 1048576.0, 2),
            "files": rec["files"],
            "cache_dirs": rec["dirs"][:8],
            "target_keys": sorted(keys),
        })
    apps.sort(key=lambda x: -x["write_mib"])
    out = {
        "ok": True, "day": day, "ts": now, "cached": False,
        "scope": "当日 mtime 文件大小下界估计（只读、不含页缓存合并写）",
        "total_mib": round(sum(x["write_mib"] for x in apps), 2),
        "apps": apps,
        "top": apps[0] if apps else None,
    }
    try:
        os.makedirs(os.path.dirname(CACHE), exist_ok=True)
        tmp = CACHE + ".tmp.%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, CACHE)
    except OSError:
        pass
    return out


def main():
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("--force", action="store_true")
    a = p.parse_args()
    print(json.dumps(compute(force=a.force), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
