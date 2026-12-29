#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""目录/文件语义识别：按「内容签名 + 路径语义 + 写热度」判断该怎么放。

三层证据（全部只读，不联网，不依赖扩展名单一判断）：
  1) 内容签名 sniff：魔数/头部判定真实类型（SQLite 头、PNG/JPEG/GIF/WebP/HEIC、
     gzip/zstd/zip、WASM、plist、HTML/JS/CSS/JSON、MMKV/二进制等），扩展名可能被缓存改写成
     .dat/.cache/无后缀，必须看字节。
  2) 路径语义：数据库/登录态/聊天记录/偏好设置永不离开物理盘；cache/log/codecache/Sns 等
     可再生目录可进显存/内存盘；只写一次的静态资源（头像/表情/资源包/本地化资源）留物理盘。
  3) 写热度：统计 24h 内被改写字节占比；「静态资源长相 + 陈旧无写」判 READONLY 留盘，
     「静态资源长相 + 持续高热改写」（如小程序/公众号下载包）判 CACHE 进显存盘，
     避免把每次整包重下都写进 SSD。

输出四种处置档位（Tier）：
  PERSIST  真磁盘直写（不可丢失：SQLite/MMKV/登录态/聊天库/配置/凭据）
  READONLY 真磁盘（写一次后续只读：头像/表情/资源包/本地化资源；放内存盘浪费 RAM）
  CACHE    显存盘优先（可再生、高热、可丢弃：朋友圈/广告/WebView 缓存/小程序包缓存/日志）
  UNKNOWN  证据不足 → 保守留物理盘

用法：
  .ram_data_classify.py --explain <dir> [--json]
  .ram_data_classify.py --plan-wechat [--json]
"""
import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")

PERSIST = "PERSIST"
READONLY = "READONLY"
CACHE = "CACHE"
UNKNOWN = "UNKNOWN"
TIER_ORDER = (PERSIST, READONLY, CACHE, UNKNOWN)

# 目录段命中即视为不可再生（数据库/登录态/配置/凭据/聊天库）
PERSIST_DIRS = frozenset((
    "db_storage", "mmkv", "cookies", "indexeddb", "local storage", "session storage",
    "service worker", "webstorage", "config", "preferences", "keychain", "secure",
    "login", "accounts", "credentials", "shared_proto_db", "sessions",
    "msg", "attach", "nt_data", "db_storage",
))
PERSIST_TOKENS = ("db_storage", "mmkv", "cookie", "login", "keychain", "credential",
                  "password", "preference", "local state", "keychain", "sqlite")
PERSIST_SUFFIXES = (
    ".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm", ".db-journal",
    "-wal", "-shm", "-journal", ".mmkv", ".plist", ".key", ".pem", ".cer",
    ".crt", ".p12", ".mobileprovision", ".lck", ".lock",
)
PERSIST_BASENAMES = ("local state", "preferences", "cookies", "login data", "web data")

# 可再生缓存/日志语义（目录段或路径片段）
CACHE_DIRS = frozenset((
    "cache", "caches", "codecache", "code cache", "gpucache", "dawncache",
    "dawngraphitecache", "dawnwebgpucache", "shared dictionary", "sns",
    "httpcache", "cachestorage", "temp", "tmp", "crashpad", "crashinfo",
    "logs", "log", "xlog",
))
CACHE_PATH_FRAGMENTS = (
    "xworker/mpxworker/local", "xworker/liteapp/local", "xworker/wgliteapp/local",
    "applet/codecache", "applet/codecache/",
)
CACHE_SUFFIXES = (".log", ".xlog", ".old.log", ".tmp", ".temp", ".cache", ".v8cache")

# 只写一次的静态资源（目录段）
READONLY_DIRS = frozenset((
    "httpresource", "resources", "resource", "publiclib", "emoji", "emoticons",
    "emoticon", "avatar", "avatars", "icons", "fonts", "assets", "static",
    "persist", "persiststore", "thumbstore",
))
READONLY_SUFFIXES = (".wxapkg", ".pak", ".emoji", ".ttf", ".otf", ".woff", ".woff2")

_MAGIC = (
    (b"SQLite format 3\x00", "sqlite"),
    (b"\x89PNG\r\n\x1a\n", "image"),
    (b"\xff\xd8\xff", "image"),
    (b"GIF87a", "image"),
    (b"GIF89a", "image"),
    (b"RIFF", "riff"),
    (b"\x1f\x8b\x08", "gzip"),
    (b"\x28\xb5\x2f\xfd", "zstd"),
    (b"PK\x03\x04", "zip"),
    (b"\x00asm", "wasm"),
    (b"bplist00", "plist"),
    (b"<?xml", "xml"),
    (b"<html", "html"),
    (b"<!DOCTYPE html", "html"),
    (b"<!doctype html", "html"),
    (b"{\\rtf", "text"),
    (b"MMKV", "mmkv"),
)
STATIC_LIKE = ("html", "js", "css", "image", "video", "audio", "wasm", "gzip",
               "zstd", "zip", "json", "text", "xml", "riff")


def sniff_bytes(head):
    """按文件头判断真实类型；无扩展名/.dat/.cache 文件同样按内容判。"""
    if not head:
        return "empty"
    for magic, kind in _MAGIC:
        if head.startswith(magic):
            return kind
    if head[0:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image"
    if head[0:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "audio"
    if head[4:8] == b"ftyp":
        return "video"
    low = head[:80].lstrip().lower()
    if low.startswith((b"{", b"[")) and (b":" in head[:200] or b"}" in head[:200]):
        return "json"
    if low.startswith(b"<svg"):
        return "xml"
    stripped = head.lstrip()
    if stripped.startswith((b"//", b"/*", b"function ", b"var ", b"let ", b"const ",
                            b"import ", b"export ", b"\"use strict\"")):
        return "js"
    sample = head[:128]
    printable = sum(1 for b in sample if 32 <= b < 127 or b in (9, 10, 13))
    if len(sample) >= 8 and printable >= len(sample) * 0.85:
        s2 = stripped[:120].lower()
        if s2.startswith(b"@charset") or b"html{" in s2 or b"body{" in s2:
            return "css"
        if b"<div" in s2 or b"<script" in s2 or b"<head" in s2:
            return "html"
        return "text"
    return "binary"


def sniff_file(path, limit=512):
    try:
        with open(path, "rb") as f:
            return sniff_bytes(f.read(limit))
    except OSError:
        return "unknown"


def _dirs_of(rel):
    """相对路径的目录段（小写，不含文件名）。"""
    d = os.path.dirname(rel.replace("\\", "/")).lower()
    return [s for s in d.split("/") if s]


def _matches_suffix(name, suffixes):
    return any(name == s or name.endswith(s) for s in suffixes)


def classify_file(name, content_kind, rel, full_path=""):
    """单文件档位判定：内容签名 > 路径语义；不可再生证据一票否决缓存档。

    rel 为相对分析根的路径；full_path 为绝对路径（用于识别 xworker/*/local 等
    「目录名在分析根之上」的语义）。下载包缓存内的证书/密钥只是包内静态载荷，
    随包重下即可再生，不做 PERSIST 否决（SQLite/MMKV/plist 状态除外）。
    """
    low = name.lower()
    full_low = (full_path or rel).replace("\\", "/").lower()
    rel_low = rel.replace("\\", "/").lower()
    segs = _dirs_of(full_low if full_path else rel_low)
    if content_kind in ("sqlite", "mmkv", "plist"):
        return PERSIST, "content:" + content_kind
    if any(frag in full_low for frag in CACHE_PATH_FRAGMENTS):
        return CACHE, "path:package-cache"
    if _matches_suffix(low, PERSIST_SUFFIXES) or low in PERSIST_BASENAMES:
        return PERSIST, "name:" + low
    if any(s in PERSIST_DIRS for s in segs):
        return PERSIST, "path:persist"
    if _matches_suffix(low, READONLY_SUFFIXES):
        return READONLY, "name:readonly"
    if _matches_suffix(low, CACHE_SUFFIXES):
        return CACHE, "name:cache"
    if any(s in READONLY_DIRS for s in segs):
        return READONLY, "path:readonly"
    if any(s in CACHE_DIRS for s in segs) or "xlog" in full_low:
        return CACHE, "path:cache"
    if content_kind in STATIC_LIKE:
        return READONLY, "content:" + content_kind
    return UNKNOWN, "content:" + str(content_kind)


def _default_walk(path, max_files=4000):
    for dp, dns, fns in os.walk(path, followlinks=False):
        dns[:] = [d for d in dns if d not in (".TemporaryItems", ".Trashes", ".fseventsd")]
        for fn in fns:
            yield os.path.join(dp, fn)


def explain(path, max_files=4000, now=None, walker=None):
    """只读分析目录，返回逐文件档位汇总与处置建议（供 UI/CLI/放置决策）。"""
    now = time.time() if now is None else now
    path = os.path.abspath(os.path.expanduser(path))
    tiers = {t: {"bytes": 0, "files": 0} for t in TIER_ORDER}
    kinds = {}
    recent_bytes = 0
    total = 0
    files = 0
    samples = []
    walker = walker or _default_walk
    for fp in walker(path, max_files):
        try:
            st = os.lstat(fp)
        except OSError:
            continue
        if os.path.islink(fp) or not os.path.isfile(fp):
            continue
        sz = int(st.st_size)
        ck = sniff_file(fp)
        rel = os.path.relpath(fp, path)
        tier, why = classify_file(os.path.basename(fp), ck, rel, fp)
        tiers[tier]["bytes"] += sz
        tiers[tier]["files"] += 1
        kinds[ck] = kinds.get(ck, 0) + sz
        total += sz
        files += 1
        if now - st.st_mtime <= 86400:
            recent_bytes += sz
        if len(samples) < 12:
            samples.append({"path": rel[:120], "size": sz, "kind": ck,
                            "tier": tier, "why": why, "mtime": int(st.st_mtime)})
        if files >= max_files:
            break
    persist_b = tiers[PERSIST]["bytes"]
    cache_b = tiers[CACHE]["bytes"]
    readonly_b = tiers[READONLY]["bytes"]
    unknown_b = tiers[UNKNOWN]["bytes"]
    hot_ratio = round(recent_bytes / total, 3) if total else 0.0
    if persist_b > 0:
        rec, reason = PERSIST, "含数据库/登录态/配置等不可再生文件，必须真磁盘直写"
    elif cache_b > 0 and cache_b >= readonly_b * 0.5:
        rec, reason = CACHE, "可再生高热缓存/日志/下载包，优先显存盘（不可用回退内存盘）"
    elif readonly_b > 0 and unknown_b <= readonly_b * 0.2:
        rec, reason = READONLY, "静态只读资源，写一次后只读，留物理盘节省内存"
    else:
        rec, reason = UNKNOWN, "证据不足，保守留物理盘"
    return {
        "path": path, "files": files, "total_bytes": total,
        "recent_24h_bytes": recent_bytes, "hot_ratio": hot_ratio,
        "tiers": tiers, "kinds": kinds,
        "recommend": rec, "reason": reason, "samples": samples,
    }


def is_regenerable_cache_dir(path, now=None, max_files=600, min_ratio=0.98):
    """放置前校验：目录几乎不含 PERSIST 证据才允许进显存盘/内存盘。"""
    rep = explain(path, max_files=max_files, now=now)
    total = rep["total_bytes"]
    if total <= 0:
        return True, rep
    persist = rep["tiers"][PERSIST]["bytes"]
    return persist <= total * (1.0 - min_ratio), rep


# ---------- 微信目录语义规则（显存直管缓存候选，不落 .wx_ramdisk） ----------
# 微信 4.x：xworker 下 */local 为小程序/公众号/LiteApp 下载包缓存（内容像静态资源，
# 但整包会反复重下，写热度高）；applet/codecache 为 V8 字节码缓存。
# 其余(xworker/*/resources、applet/publicLib、applet/data、db_storage、HttpResource)留盘。
WX_VRAM_DIRECT_PATTERNS = (
    "xworker/mpxworker/local",
    "xworker/liteapp/local",
    "xworker/wgliteapp/local",
    "applet/codecache",
)


def wechat_vram_direct_dirs(data_root, annex=None):
    """枚举某微信数据根下可进显存直管的缓存目录（含已链接目标，保持幂等）。"""
    out = []
    appdata = (annex or {}).get("appdata") or ""
    users = os.path.join(appdata, "radium", "users") if appdata else ""
    if not os.path.isdir(users):
        return out
    try:
        ids = sorted(os.listdir(users))
    except OSError:
        return out
    for uid in ids:
        if not uid or uid.startswith("."):
            continue
        ubase = os.path.join(users, uid)
        if not os.path.isdir(ubase):
            continue
        for rel in WX_VRAM_DIRECT_PATTERNS:
            p = os.path.join(ubase, rel)
            if os.path.isdir(p) or os.path.islink(p):
                out.append({"uid": uid, "rel": rel, "path": p})
    return out


def is_http_image_resource_dir(path, max_files=200, min_image_ratio=0.95, min_files=8):
    """判定微信 cache/<YYYY-MM>/HttpResource 是否为纯图片下载缓存（服务号文章图片）。

    旧规则把 HttpResource 整体当本地化资源排除在内存/显存盘之外；实测近 20min
    新增 477 个文件为 463 JPEG + 14 PNG（32 位哈希命名），属于服务号文章图片，
    浏览即重写 SSD。仅当采样 ≥95% 为图片魔数且无 SQLite/MMKV/plist/文本本地化
    文件时才允许迁往显存盘；含本地化文本/状态文件的目录一律留物理盘。
    """
    total = 0
    images = 0
    for dp, dns, fns in os.walk(path, followlinks=False):
        dns[:] = [d for d in dns if d not in (".TemporaryItems", ".Trashes")]
        for fn in fns:
            fp = os.path.join(dp, fn)
            try:
                if os.path.islink(fp) or not os.path.isfile(fp):
                    continue
                ck = sniff_file(fp, limit=32)
            except OSError:
                continue
            total += 1
            if ck in ("image", "riff"):
                images += 1
            elif ck in ("sqlite", "mmkv", "plist", "text", "json", "html", "xml",
                        "gzip", "zstd", "zip", "wasm", "binary", "unknown"):
                return False, "non-image:" + ck
            if total >= max_files:
                break
        if total >= max_files:
            break
    if total < min_files or images / float(total) < min_image_ratio:
        return False, "image_ratio=%.2f/%d" % (images / max(1, total), total)
    return True, "image:%d/%d" % (images, total)


def wechat_http_image_dirs(data_root):
    """枚举微信各账号 cache/<YYYY-MM>/HttpResource 中确认为纯图片下载的目录。"""
    out = []
    if not os.path.isdir(data_root or ""):
        return out
    try:
        accts = sorted(os.listdir(data_root))
    except OSError:
        return out
    for acct in accts:
        if not acct.startswith("wxid_"):
            continue
        cdir = os.path.join(data_root, acct, "cache")
        if not os.path.isdir(cdir):
            continue
        try:
            months = sorted(os.listdir(cdir))
        except OSError:
            continue
        for month in months:
            p = os.path.join(cdir, month, "HttpResource")
            if os.path.islink(p):
                # 已迁移目录：保留入选以便悬空自愈/容量校验
                out.append({"uid": acct, "rel": "cache/" + month + "/HttpResource", "path": p})
                continue
            if not os.path.isdir(p):
                continue
            ok, _ = is_http_image_resource_dir(p)
            if ok:
                out.append({"uid": acct, "rel": "cache/" + month + "/HttpResource", "path": p})
    return out


def _plan_wechat():
    rows = []
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "wb_social_for_classify", os.path.join(HERE, ".ram_social.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        roots = mod.roots()
    except Exception as e:
        return {"error": repr(e), "rows": rows}
    for r in roots:
        if r.get("kind") != "wechat":
            continue
        for d in wechat_vram_direct_dirs(r.get("data_root"), r.get("annex")):
            rep = explain(d["path"], max_files=800)
            rows.append({"root": r["key"], "uid": d["uid"], "rel": d["rel"],
                         "recommend": rep["recommend"],
                         "total_mib": round(rep["total_bytes"] / 1048576.0, 2),
                         "recent_24h_mib": round(rep["recent_24h_bytes"] / 1048576.0, 2),
                         "tiers": rep["tiers"]})
    return {"rows": rows}


def main():
    ap = argparse.ArgumentParser(description="目录数据语义识别（内容签名+路径语义+写热度）")
    ap.add_argument("--explain", metavar="DIR", default="")
    ap.add_argument("--plan-wechat", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    if a.explain:
        rep = explain(a.explain)
        if a.json:
            print(json.dumps(rep, ensure_ascii=False, indent=1))
        else:
            print("%s -> %s (%s)" % (rep["path"], rep["recommend"], rep["reason"]))
            print("  files=%d total=%.2fMiB recent24h=%.2fMiB hot=%.0f%%" % (
                rep["files"], rep["total_bytes"] / 1048576.0,
                rep["recent_24h_bytes"] / 1048576.0, rep["hot_ratio"] * 100))
            for t in TIER_ORDER:
                v = rep["tiers"][t]
                if v["files"]:
                    print("  %-8s %7.2f MiB  %d files" % (
                        t, v["bytes"] / 1048576.0, v["files"]))
        return 0
    if a.plan_wechat:
        rep = _plan_wechat()
        if a.json:
            print(json.dumps(rep, ensure_ascii=False, indent=1))
        else:
            for r in rep.get("rows", []):
                print("%-12s %-10s %-32s %-8s %7.2f MiB (24h写 %6.2f MiB)" % (
                    r["root"], r["uid"][:10], r["rel"], r["recommend"],
                    r["total_mib"], r["recent_24h_mib"]))
            if rep.get("error"):
                print("error:", rep["error"])
        return 0
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
