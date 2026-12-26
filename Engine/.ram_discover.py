#!/usr/bin/env python3
"""通用软件/身份/路径自动发现与安全分类引擎（不绑定本机、不硬编码应用清单）。

目标：软件安装到任意电脑，无论装了 0/1/N 个微信、Chrome、未知软件，
都能自动识别「装了什么、有几个实例/身份、哪些目录可安全进内存盘」。

三层通用算法：
  1) discover_apps(home)  : 扫描 macOS 标准数据根，按 bundle/app 聚合，动态枚举多实例/多身份
  2) classify_path(path)  : 基于通用缓存/保护语义词与文件特征判定策略（保护优先）
  3) build_dynamic_targets(home) : 生成候选内存盘目标与每程序独立卷建议
"""
import argparse
import glob
import json
import os
import re

# 通用保护段：任何软件命中即永不迁移/永不自动清理（跨应用语义，非特定应用名）
PROTECTED_TOKENS = (
    "cookie", "login", "keychain", "credential", "token", "auth", "account",
    "session", "conversation", "history", "bookmark", "preference", "identity",
    "private", "wallet", "certificate", "database", "indexeddb", "local storage",
    "web data", "secure", "password", "records", "menu",
)
PROTECTED_SUFFIXES = (".db", ".sqlite", ".sqlite3", ".keychain", ".pem", ".p12", ".cer")
CACHE_TOKENS = (
    "cache", "caches", "gpucache", "code cache", "log", "logs", "tmp", "temp",
    "thumbnail", "avatar", "deriveddata", "_cacache", "registry", "store",
    "httpstorage", "webstorage", "media", "font", "shader", "index",
)
# 通用多身份目录模式（不是针对某个应用）：账号/profile/实例目录
IDENTITY_PATTERNS = (
    "wxid_*", "nt_qq_*", "Profile *", "Default", "Ident-*", "account_*", "user_*",
)
EXTENSION_TOKENS = ("Extension", "Share", "Helper", "Widget", "Action", "Service", "QuickLook")
# 扫描根：全部相对 HOME，自动适配任意用户与任意电脑
SCAN_ROOTS = (
    "Library/Containers", "Library/Application Support", "Library/Caches",
    "Library/HTTPStorages", "Library/Logs", "Documents", ".config", ".cache",
)
MAX_TARGET_MIB = 512.0


def _safe(s):
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(s)).strip("._") or "app"


def _dir_mib(path, cap_files=2000):
    total = 0
    n = 0
    for dp, _, fns in os.walk(path, followlinks=False):
        for name in fns:
            p = os.path.join(dp, name)
            try:
                total += os.lstat(p).st_size
            except OSError:
                pass
            n += 1
            if n >= cap_files:
                return total / 1048576.0
    return total / 1048576.0


def classify_path(path, app_hint=""):
    """通用安全判定：保护优先，其次缓存语义，默认保守不纳入。"""
    low = (path or "").lower()
    name = os.path.basename(low)
    if any(low.endswith(s) for s in PROTECTED_SUFFIXES):
        return {"policy": "protected", "confidence": 1.0, "reason": "数据库/凭据文件"}
    for tok in PROTECTED_TOKENS:
        if tok in low:
            return {"policy": "protected", "confidence": 1.0, "reason": "保护语义:" + tok}
    for tok in CACHE_TOKENS:
        if tok in name or tok in low:
            return {"policy": "cache", "confidence": 0.9, "reason": "缓存/日志语义:" + tok}
    return {"policy": "protected", "confidence": 0.6, "reason": "语义不明，保守留物理盘"}


def _profiles_from_state(path, home):
    """通用 profile 索引文件（Local State / profiles.json）解析任意数量身份。"""
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return []
    info = (d.get("profile") or {}).get("info_cache") or d.get("profiles") or {}
    if not isinstance(info, dict):
        return []
    base = os.path.dirname(path)
    return [{"id": k, "name": str((v or {}).get("name") or k),
             "path": os.path.join(base, k), "source": "profile_index"}
            for k, v in sorted(info.items())]


def _scan_identities(root, app, home, max_depth=4, state_home=""):
    """递归通用身份发现：任意层级匹配账号目录或 profile 索引，不绑定具体软件路径。"""
    out = []
    seen = set()
    if not os.path.isdir(root):
        return out
    for dp, dirs, files in os.walk(root, followlinks=False):
        if state_home and (dp == state_home or dp.startswith(state_home.rstrip("/") + "/")):
            dirs[:] = []
            continue
        depth = len([x for x in dp[len(root):].split(os.sep) if x]) if dp != root else 0
        if depth >= max_depth:
            dirs[:] = []
            break
        for f in files:
            if f in ("Local State", "profiles.json"):
                for prof in _profiles_from_state(os.path.join(dp, f), home):
                    if prof["path"] not in seen and os.path.isdir(prof["path"]):
                        prof["app"] = app
                        prof["kind"] = "profile"
                        seen.add(prof["path"])
                        out.append(prof)
        for d in list(dirs):
            if any(glob.fnmatch.fnmatch(d, pat) for pat in IDENTITY_PATTERNS):
                p = os.path.join(dp, d)
                if p not in seen and os.path.isdir(p):
                    seen.add(p)
                    out.append({"id": d, "name": app + " · " + d,
                                "path": p, "kind": "identity", "app": app})
        dirs[:] = [d for d in dirs if d.lower() not in ("cache", "caches", "tmp", "temp", ".git")]
    return out


def discover_apps(home=None):
    """通用应用与身份发现：0/1/N 个安装与多身份自动适配。"""
    home = home or os.path.expanduser("~")
    state_home = os.environ.get("WB_RAM_HOME", os.path.join(home, "Library/Application Support/RAMCacheManager"))
    apps = {}
    containers = os.path.join(home, "Library/Containers")
    if os.path.isdir(containers):
        for name in sorted(os.listdir(containers)):
            if any(tok in name for tok in EXTENSION_TOKENS):
                continue
            data = os.path.join(containers, name, "Data")
            if not os.path.isdir(data):
                continue
            app = apps.setdefault(name, {"app": name, "instances": [], "identities": []})
            app["instances"].append({"id": name, "path": data, "kind": "container"})
            app["identities"].extend(_scan_identities(data, name, home, state_home=state_home))
    for rel in SCAN_ROOTS[1:]:
        root = os.path.join(home, rel)
        if not os.path.isdir(root):
            continue
        for name in sorted(os.listdir(root)):
            if any(tok in name for tok in EXTENSION_TOKENS):
                continue
            p = os.path.join(root, name)
            if not os.path.isdir(p):
                continue
            app = apps.setdefault(name, {"app": name, "instances": [], "identities": []})
            app["instances"].append({"id": name, "path": p, "kind": rel})
            app["identities"].extend(_scan_identities(p, name, home, state_home=state_home))
    # Documents 下的多账号数据根（递归识别，任意层级）
    docs = os.path.join(home, "Documents")
    if os.path.isdir(docs):
        for name in sorted(os.listdir(docs)):
            p = os.path.join(docs, name)
            if os.path.isdir(p):
                found = _scan_identities(p, name, home, state_home=state_home)
                if found:
                    app = apps.setdefault(name, {"app": name, "instances": [], "identities": []})
                    app["identities"].extend(found)
    # 通用有效性判定：仅保留存在可纳入缓存目录或存在多身份的应用，过滤系统内部噪声
    for a in apps.values():
        cache_dirs = []
        for inst in a["instances"]:
            root = inst["path"]
            try:
                children = sorted(os.listdir(root))
            except OSError:
                continue
            for name in children:
                p = os.path.join(root, name)
                if os.path.islink(p) or not os.path.isdir(p):
                    continue
                if classify_path(p, a["app"])["policy"] == "cache" and _dir_mib(p) <= MAX_TARGET_MIB:
                    cache_dirs.append(p)
        a["cache_dirs"] = cache_dirs
        a["cache_mib"] = round(sum(_dir_mib(d) for d in cache_dirs), 2)
        seen = set()
        a["identities"] = [x for x in a["identities"]
                           if not (x["path"] in seen or seen.add(x["path"]))]
    return sorted(apps.values(), key=lambda a: a["app"])


def build_dynamic_targets(home=None):
    """按通用语义生成可安全纳入内存盘的候选目录（保护优先、体积有界）。"""
    home = home or os.path.expanduser("~")
    out = []
    for app in discover_apps(home):
        for inst in app["instances"]:
            root = inst["path"]
            if not os.path.isdir(root):
                continue
            try:
                children = sorted(os.listdir(root))
            except OSError:
                continue
            for name in children:
                p = os.path.join(root, name)
                if os.path.islink(p) or not os.path.isdir(p):
                    continue
                verdict = classify_path(p, app["app"])
                if verdict["policy"] != "cache":
                    continue
                size = _dir_mib(p)
                if size > MAX_TARGET_MIB:
                    continue
                out.append({"key": _safe(app["app"]) + "/" + _safe(name),
                            "src": p, "app": app["app"], "identity": "",
                            "policy": "cache", "size_mib": round(size, 2),
                            "reason": verdict["reason"]})
    return out


def partition_plan(home=None):
    """按应用/身份给出独立卷建议（未安装 0 个，多身份逐个独立）。"""
    home = home or os.path.expanduser("~")
    plan = []
    for app in discover_apps(home):
        ids = app["identities"] or [{"id": "default", "path": app["instances"][0]["path"]}] if app["instances"] else []
        for ident in ids:
            plan.append({"app": app["app"], "identity": ident["id"],
                         "vol_key": _safe(app["app"]).lower() + "_" + _safe(ident["id"]).lower(),
                         "path": ident["path"], "size_mib": 64})
    return plan


def main():
    p = argparse.ArgumentParser(description="通用软件/身份/路径自动发现与安全分类")
    p.add_argument("--home", default=None)
    p.add_argument("--scan", action="store_true")
    p.add_argument("--plan", action="store_true")
    p.add_argument("--classify", default="")
    a = p.parse_args()
    if a.classify:
        res = classify_path(a.classify)
    elif a.plan:
        res = {"ok": True, "count": len(partition_plan(a.home)), "plan": partition_plan(a.home)}
    else:
        apps = discover_apps(a.home)
        res = {"ok": True, "apps": len(apps),
               "identities": sum(len(x["identities"]) for x in apps),
               "targets": len(build_dynamic_targets(a.home)),
               "discovered": apps}
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
