#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""通用程序目录重要性评分引擎（网络语义知识库 + 本机内容签名验证）。

不绑定单个程序、bundle ID、容器别名或账户名：所有实例/账号由真实目录结构
枚举，逐文件按「魔数 + 路径语义 + 加密库特征 + 写热度」计算重要性分数。

设计依据：
  - 网络公开资料（Apple Library 目录约定、WeChat Inside 4.x 目录分层、
    QQ NT 目录结构、Chromium/Electron/通讯软件缓存语义）：
      * ~/Library/Caches、Code Cache、GPUCache、HttpResource、Sns、WeAppIcon、
        xworker/*/local、applet/codecache、Service Worker/CacheStorage、
        Safe Browsing、CertificateRevocation、component_crx_cache 均可再生；
      * db_storage、nt_db、MMKV、IndexedDB、Local Storage、Cookies、login、
        config、msg/attach、msg/video、nt_data/Pic 可能为唯一副本或登录态，
        必须留物理盘；
      * 头像/表情/静态资源包写一次只读，留盘比进内存盘省 RAM。
  - 本机文件验证：微信 4.x 业务库为 SQLCipher/WCDB 加密库，文件头不一定是
    "SQLite format 3"，但文件名以 .db/.db-wal 结尾或位于 db_storage 等目录；
    HttpResource 实测 100% 为 JPEG/PNG 魔数，属纯图片下载缓存。

输出：
  importance  0..100，越大越重要（越应该留物理盘）
  tier        PERSIST / READONLY / CACHE / UNKNOWN（与 .ram_data_classify 兼容）
  hot_safe    True 表示运行中实例也可安全原子改链直放显存（纯可再生追加型缓存）

用法：
  .ram_importance.py --scan [--json]
  .ram_importance.py --score <dir> [--json]
"""
import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.environ.get("WB_IMPORTANCE_HOME") or os.path.expanduser("~")
try:
    sys.path.insert(0, HERE)
    import importlib.util
    _spec = importlib.util.spec_from_file_location("wb_cls_for_imp", os.path.join(HERE, ".ram_data_classify.py"))
    _cls = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_cls)
except Exception:
    _cls = None

PERSIST = "PERSIST"
READONLY = "READONLY"
CACHE = "CACHE"
UNKNOWN = "UNKNOWN"

# ---------- 网络语义知识库：可再生/垃圾数据（远端可重取或本地可重算） ----------
# 通用段（跨程序生效，不限定 app）
REGENERABLE_DIRS = frozenset((
    "cache", "caches", "code cache", "codecache", "gpucache", "dawncache",
    "dawngraphitecache", "dawnwebgpucache", "cachestorage", "httpcache",
    "httpresource", "temp", "tmp", "crashpad", "crashinfo", "logs", "log",
    "xlog", "log-cache", "nt_temp", "shareddictionary", "shared dictionary",
    "sns", "weappicon", "weappiconcache", "bubble", "thumb", "imagetemp",
    "emoticon", "emoticons", "safe browsing", "certificaterevocation",
    "component_crx_cache", "wmpfcache", "cachedata", "cachedir", "cache_dir",
    "precache", "predownload", "mmxpt", "filecache", "mediacheckcache",
    "differentialfiledownloadcache", "optimizationhints", "shadercache",
    "grshadercache", "gpupersistentcache", "browsermetrics",
    "graphitecache", "service worker", "blob storage",
))
# 命中即判可再生（即使目录名不在上表，例如 xworker/mpxworker/local、versions/*.zip）
REGENERABLE_FRAGMENTS = (
    "xworker/mpxworker/local", "xworker/liteapp/local", "xworker/wgliteapp/local",
    "applet/codecache", "cache/", "/caches/", "library/caches/",
    "service worker/caches", "service worker/cachestorage",
    "partitions/", "httpstorages/", "wmpf/cache", "wxapplet/cache",
    "dynamic_shiply_res", "cachestorage/",
)
REGENERABLE_SUFFIXES = (
    ".log", ".xlog", ".tmp", ".temp", ".cache", ".v8cache", ".old.log",
    ".wbcache", ".bubble", ".thumb",
)
# 纯下载图片缓存：目录名 + 内容签名双证据
IMAGE_CACHE_DIRS = frozenset((
    "httpresource", "sns", "weappicon", "bubble", "thumb", "imagetemp",
    "emoticon", "emoticons", "piccache", "imagecache", "adcache", "ad",
    "channelcache", "qzone", "finder", "searchcache", "metasearch",
    "log-cache", "avatar/cache", "head_image_temp",
))

# ---------- 保护知识库：不可再生/有状态（一票否决） ----------
PROTECTED_DIRS = frozenset((
    "db_storage", "nt_db", "mmkv", "cookies", "indexeddb", "local storage",
    "session storage", "webstorage", "config", "preferences", "keychain",
    "secure", "login", "accounts", "credentials", "shared_proto_db",
    "sessions", "msg", "attach", "attachment", "video", "videos", "file",
    "files", "favorite", "favorites", "business", "nt_data", "personal_emoji",
    "or i", "ori", "keychains", "passwords", "bookmarks", "history",
    "application support/com.apple.tcc",
))
PROTECTED_FRAGMENTS = (
    "/msg/attach", "/msg/video", "/msg/file", "/nt_data/pic", "/nt_data/video",
    "/nt_data/file", "/emojis/personal", "/business/brand_service_box",
    "/applet/data/", "/db_storage/", "/nt_db/", "/mmkv", "/indexeddb/",
    "/local storage/", "/cookies", "/preferences/", "/keychain",
)
PROTECTED_SUFFIXES = (
    ".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm", ".db-journal",
    "-wal", "-shm", "-journal", ".mmkv", ".plist", ".key", ".pem", ".cer",
    ".crt", ".p12", ".mobileprovision", ".lck", ".lock", ".realm",
)
# 加密业务库常见文件名（微信 4.x/SQLCipher 魔数为 binary，需按文件名保护）
PROTECTED_BASENAMES = frozenset((
    "local state", "preferences", "cookies", "login data", "web data",
    "applet.db", "applet.db-wal", "applet.db-shm", "hardlink.db",
    "contact.db", "message.db", "mmkv", "keychain.db",
))
STATIC_KINDS = frozenset((
    "html", "js", "css", "image", "video", "audio", "wasm", "gzip",
    "zstd", "zip", "json", "text", "xml", "riff",
))
IMAGE_KINDS = frozenset(("image",))
MEDIA_KINDS = frozenset(("image", "video", "audio", "riff"))
SKIP_DIRS = frozenset((
    ".TemporaryItems", ".Trashes", ".fseventsd", ".DS_Store", ".git",
    "node_modules", "__pycache__", ".Spotlight-V100", ".wb_direct_bak",
    ".wb_tier_bak", ".wb_direct_tmp", ".tier_tmp", ".wb_tier_restore",
))
BACKUP_SUFFIXES = (".wb_direct_bak", ".wb_tier_bak", ".wb_direct_tmp",
                   ".tier_tmp", ".wb_tier_restore")
# 扫描入口上限（避免全盘遍历，保证守护 tick 轻量）
HOME_SCAN_ROOTS = (
    ("containers", os.path.join("Library", "Containers")),
    ("group", os.path.join("Library", "Group Containers")),
    ("appsupport", os.path.join("Library", "Application Support")),
    ("caches", os.path.join("Library", "Caches")),
)


SYSTEM_PREFIX_SEGS = frozenset(("private", "tmp", "var", "folders", "users", "volumes"))


def _dirs_of(full_low):
    d = os.path.dirname(full_low.replace("\\", "/")).lower()
    return [s for s in d.split("/") if s]


def _semantic_segs(full_low):
    """参与语义判定的目录段；剔除路径开头的系统位置前缀（/tmp、/private/var 等）。"""
    segs = _dirs_of(full_low)
    i = 0
    while i < len(segs) and segs[i] in SYSTEM_PREFIX_SEGS:
        i += 1
    return segs[i:]


def _has_suffix(name, suffixes):
    return any(name == s or name.endswith(s) for s in suffixes)


def sniff(path, limit=64):
    if _cls is not None:
        return _cls.sniff_file(path, limit=limit)
    try:
        with open(path, "rb") as f:
            head = f.read(limit)
    except OSError:
        return "unknown"
    if not head:
        return "empty"
    for magic, kind in (
        (b"SQLite format 3\x00", "sqlite"), (b"\x89PNG\r\n\x1a\n", "image"),
        (b"\xff\xd8\xff", "image"), (b"GIF87a", "image"), (b"GIF89a", "image"),
        (b"RIFF", "riff"), (b"\x1f\x8b\x08", "gzip"), (b"\x28\xb5\x2f\xfd", "zstd"),
        (b"PK\x03\x04", "zip"), (b"\x00asm", "wasm"), (b"bplist00", "plist"),
        (b"MMKV", "mmkv"),
    ):
        if head.startswith(magic):
            return "image" if magic == b"RIFF" and head[8:12] == b"WEBP" else kind
    return "binary"


def score_file(name, content_kind, full_path):
    """单文件重要性评分 + 档位 + 证据。保护证据优先于可再生语义。"""
    low = name.lower()
    full_low = (full_path or "").replace("\\", "/").lower()
    segs = _semantic_segs(full_low)
    if content_kind in ("sqlite", "mmkv", "plist"):
        return 100, PERSIST, "content:" + content_kind
    if _has_suffix(low, PROTECTED_SUFFIXES) or low in PROTECTED_BASENAMES:
        return 100, PERSIST, "name:protected"
    if any(s in PROTECTED_DIRS for s in segs) or any(f in full_low for f in PROTECTED_FRAGMENTS):
        # 保护目录内仅「明确日志目录」的可再生日志可降级；
        # LevelDB/IndexedDB 的 .log 是 WAL 状态文件，必须保护。
        log_dir = any(s in ("logs", "log", "xlog", "log-cache") for s in segs)
        state_dir = any(s in ("leveldb", "indexeddb", "local storage") for s in segs)
        if (log_dir and not state_dir and _has_suffix(low, REGENERABLE_SUFFIXES)
                and content_kind not in ("binary",)):
            return 25, CACHE, "path:protected/regen-log"
        return 100, PERSIST, "path:protected"
    if any(f in full_low for f in REGENERABLE_FRAGMENTS):
        if content_kind in MEDIA_KINDS or _has_suffix(low, REGENERABLE_SUFFIXES):
            return 8, CACHE, "path:regen-download"
        if content_kind in STATIC_KINDS or content_kind == "binary":
            return 20, CACHE, "path:regen-package"
        return 35, CACHE, "path:regen"
    if _has_suffix(low, REGENERABLE_SUFFIXES):
        return 12, CACHE, "name:regen"
    if _has_suffix(low, (".wxapkg", ".pak", ".emoji", ".ttf", ".otf", ".woff", ".woff2")):
        return 55, READONLY, "name:static-package"
    if any(s in REGENERABLE_DIRS for s in segs):
        if content_kind in MEDIA_KINDS:
            return 8, CACHE, "path:image-cache"
        if content_kind in STATIC_KINDS:
            return 18, CACHE, "path:static-cache"
        if content_kind == "empty":
            return 10, CACHE, "path:empty-cache"
        return 30, CACHE, "path:cache"
    if content_kind in IMAGE_KINDS:
        return 50, READONLY, "content:image"
    if content_kind in STATIC_KINDS:
        return 55, READONLY, "content:" + content_kind
    return 75, UNKNOWN, "content:" + content_kind


def _default_walk(path, max_files=400):
    count = 0
    for dp, dns, fns in os.walk(path, followlinks=False):
        dns[:] = [d for d in dns if d not in SKIP_DIRS]
        for fn in fns:
            yield os.path.join(dp, fn)
            count += 1
            if count >= max_files:
                return


def score_directory(path, now=None, max_files=300, walker=None, sniffer=None):
    """目录级重要性评分；返回证据链、写热度、是否运行中可热切换。"""
    now = time.time() if now is None else now
    path = os.path.abspath(os.path.expanduser(path))
    walker = walker or _default_walk
    sniffer = sniffer or sniff
    if not os.path.isdir(path) or os.path.islink(path):
        return {"path": path, "files": 0, "importance": 100, "tier": UNKNOWN,
                "hot_safe": False, "evidence": ["missing-or-symlink"]}
    p_low = path.replace("\\", "/").lower()
    segs = _semantic_segs(p_low)
    base = os.path.basename(p_low)
    total = 0
    size = 0
    weighted = 0
    persist = 0
    cache = 0
    readonly = 0
    unknown = 0
    images = 0
    media = 0
    recent_1h = 0
    recent_24h = 0
    newest = 0.0
    evidence = {}
    for fp in walker(path, max_files):
        try:
            st = os.lstat(fp)
        except OSError:
            continue
        if os.path.islink(fp) or not os.path.isfile(fp):
            continue
        sz = int(st.st_size)
        ck = sniffer(fp)
        imp, tier, why = score_file(os.path.basename(fp), ck, fp)
        total += 1
        size += sz
        weighted += imp * max(1, sz)
        evidence[why.split(":")[0] + ":" + why.split(":")[-1]] = evidence.get(
            why.split(":")[0] + ":" + why.split(":")[-1], 0) + 1
        if tier == PERSIST:
            persist += 1
        elif tier == CACHE:
            cache += 1
        elif tier == READONLY:
            readonly += 1
        else:
            unknown += 1
        if ck in IMAGE_KINDS:
            images += 1
        if ck in MEDIA_KINDS:
            media += 1
        age = now - st.st_mtime
        if age <= 3600:
            recent_1h += sz
        if age <= 86400:
            recent_24h += sz
        if st.st_mtime > newest:
            newest = st.st_mtime
        if total >= max_files:
            break
    if total == 0:
        # 空目录：由路径语义决定是否可再生
        regen_path = (any(s in REGENERABLE_DIRS for s in segs)
                      or base in REGENERABLE_DIRS
                      or any(f in p_low for f in REGENERABLE_FRAGMENTS))
        protected_path = (any(s in PROTECTED_DIRS for s in segs)
                          or any(f in p_low for f in PROTECTED_FRAGMENTS))
        importance = 10 if regen_path and not protected_path else 90
        tier = CACHE if importance <= 35 else UNKNOWN
        return {"path": path, "files": 0, "total_bytes": 0, "importance": importance,
                "tier": tier, "hot_safe": False, "persist_files": 0, "cache_files": 0,
                "readonly_files": 0, "unknown_files": 0, "persist_ratio": 0.0,
                "regen_ratio": 0.0, "image_ratio": 0.0, "media_ratio": 0.0,
                "recent_1h_bytes": 0, "recent_24h_bytes": 0, "newest_mtime": 0.0,
                "hot_ratio": 0.0, "evidence": {"empty": 1}}
    avg = weighted / float(max(1, size))
    persist_ratio = persist / float(total)
    regen_ratio = cache / float(total)
    image_ratio = images / float(total)
    media_ratio = media / float(total)
    path_regen = (base in REGENERABLE_DIRS or any(s in REGENERABLE_DIRS for s in segs)
                  or any(f in p_low for f in REGENERABLE_FRAGMENTS))
    path_protected = (any(s in PROTECTED_DIRS for s in segs)
                      or any(f in p_low for f in PROTECTED_FRAGMENTS))
    if persist > 0 or path_protected and not (path_regen and persist == 0):
        importance = 100
        tier = PERSIST
    elif cache / float(total) >= 0.80 and (path_regen or regen_ratio >= 0.95):
        importance = min(35, int(round(avg)))
        tier = CACHE
    elif readonly / float(total) >= 0.70:
        importance = max(40, min(70, int(round(avg))))
        tier = READONLY
    else:
        importance = max(60, min(100, int(round(avg))))
        tier = UNKNOWN
    # 运行中热切换：仅「纯可再生 + 无保护证据 + 纯图片或纯静态下载缓存」允许
    image_cache_path = (base in IMAGE_CACHE_DIRS
                        or any(s in IMAGE_CACHE_DIRS for s in segs)
                        or "httpresource" in p_low)
    hot_safe = bool(
        tier == CACHE and persist == 0 and unknown == 0
        and cache / float(total) >= 0.98
        and total >= 4
        and (image_ratio >= 0.95 or (path_regen and media_ratio >= 0.90))
        and (image_cache_path or path_regen)
        and newest > 0 and newest <= now + 60
    )
    return {
        "path": path, "files": total, "total_bytes": size,
        "importance": importance, "tier": tier, "hot_safe": hot_safe,
        "persist_files": persist, "cache_files": cache,
        "readonly_files": readonly, "unknown_files": unknown,
        "persist_ratio": round(persist_ratio, 4), "regen_ratio": round(regen_ratio, 4),
        "image_ratio": round(image_ratio, 4), "media_ratio": round(media_ratio, 4),
        "recent_1h_bytes": recent_1h, "recent_24h_bytes": recent_24h,
        "newest_mtime": newest, "hot_ratio": round(recent_24h / max(1, size), 4),
        "evidence": dict(sorted(evidence.items(), key=lambda kv: -kv[1])[:8]),
    }


def _should_prune(d, segs):
    return d in SKIP_DIRS or d in PROTECTED_DIRS or d in ("resources", "publiclib", "emoji", "emoticons", "assets", "static")


def discover_directories(home=None, max_depth=8, max_roots=512):
    """跨程序/跨实例/跨账户枚举可再生缓存目录（不绑定任何程序名或账户名）。

    真实目录结构即身份：owner = 容器/应用数据根名，rel = 相对路径（含账户段），
    因此任意多开、任意账户、任意同类新程序均自动独立发现。
    """
    home = os.path.abspath(os.path.expanduser(home or HOME))
    out = []
    seen = set()
    for tag, sub in HOME_SCAN_ROOTS:
        base = os.path.join(home, sub)
        if not os.path.isdir(base):
            continue
        try:
            owners = sorted(os.listdir(base))
        except OSError:
            continue
        # 按真实活跃度（mtime 降序）排序，活跃应用/多开实例优先，不绑定任何程序名
        ranked = []
        for owner in owners:
            if owner.startswith("."):
                continue
            root = os.path.join(base, owner)
            try:
                ranked.append((os.stat(root).st_mtime, owner, root))
            except OSError:
                continue
        ranked.sort(reverse=True)
        for _, owner, root in ranked[:max_roots]:
            # 容器：下钻到 Data，避免把容器外壳当 owner
            scan = os.path.join(root, "Data") if tag == "containers" and os.path.isdir(os.path.join(root, "Data")) else root
            owner_key = owner
            _walk_for_candidates(scan, tag, owner_key, "", 0, max_depth, out, seen)
    return out


def _walk_for_candidates(cur, tag, owner, rel, depth, max_depth, out, seen):
    if depth > max_depth or len(out) >= 2000:
        return
    try:
        entries = sorted(os.scandir(cur), key=lambda e: e.name)
    except OSError:
        return
    for ent in entries:
        name = ent.name
        if name in SKIP_DIRS or name.startswith(".") or name.endswith(BACKUP_SUFFIXES):
            continue
        low = name.lower()
        is_regen = low in REGENERABLE_DIRS
        is_protected = low in PROTECTED_DIRS
        try:
            is_dir = ent.is_dir(follow_symlinks=False)
            is_link = ent.is_symlink()
        except OSError:
            continue
        sub_rel = (rel + "/" + name) if rel else name
        if is_protected and not is_regen:
            continue
        if is_regen and is_dir and not is_link:
            p = ent.path
            key = tag + ":" + owner + "/" + sub_rel
            if key not in seen:
                seen.add(key)
                try:
                    nonempty = any(True for _ in os.scandir(p))
                except OSError:
                    nonempty = False
                if nonempty:
                    out.append({"key": key, "owner": owner, "rel": sub_rel,
                                "path": p, "tag": tag, "dir": name})
            # 继续下钻：父目录可为可再生但实际只有叶子纯图片缓存
            _walk_for_candidates(p, tag, owner, sub_rel, depth + 1, max_depth, out, seen)
            continue
        if is_dir and not is_link:
            _walk_for_candidates(ent.path, tag, owner, sub_rel, depth + 1, max_depth, out, seen)


def scan_now(home=None, now=None, max_items=120):
    """发现并逐目录评分，返回按重要性升序的候选清单（仅只读）。"""
    now = time.time() if now is None else now
    res = []
    for d in discover_directories(home=home):
        rep = score_directory(d["path"], now=now)
        if rep["tier"] != CACHE or rep["importance"] > 35:
            continue
        if rep.get("total_bytes", 0) <= 0:
            continue  # 空目录无需迁往显存，避免占位
        rep.update({"key": d["key"], "owner": d["owner"], "rel": d["rel"], "tag": d["tag"]})
        res.append(rep)
    res.sort(key=lambda r: (-r.get("recent_1h_bytes", 0), r["importance"], -r.get("total_bytes", 0)))
    return res[:max_items]


def main():
    ap = argparse.ArgumentParser(description="通用程序目录重要性评分（网络语义+内容签名）")
    ap.add_argument("--score", metavar="DIR", default="")
    ap.add_argument("--scan", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    if a.score:
        rep = score_directory(a.score)
        print(json.dumps(rep, ensure_ascii=False, indent=1) if a.json else
              "%s -> %s importance=%d hot_safe=%s files=%d" % (
                  rep["path"], rep["tier"], rep["importance"], rep["hot_safe"], rep["files"]))
        return 0
    if a.scan:
        rows = scan_now()
        if a.json:
            print(json.dumps(rows, ensure_ascii=False, indent=1))
        else:
            for r in rows:
                print("%3d %-7s hot_safe=%-5s %7.2fMiB 1h=%6.2fMiB %s" % (
                    r["importance"], r["tier"], r["hot_safe"],
                    r.get("total_bytes", 0) / 1048576.0,
                    r.get("recent_1h_bytes", 0) / 1048576.0, r["key"]))
        return 0
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
