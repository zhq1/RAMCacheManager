#!/usr/bin/env python3
"""桌面控件数据后端：只读采集（内存卷/物理内存/退避/系统缓存/编译缓存）+ 白名单清理。

用法：
  .ram_ui_data.py --collect            输出 JSON（供 RAM 内存盘状态.app 每 5s 调用）
  .ram_ui_data.py --clean system|dev|all   清理可再生缓存，输出 deleted_files/freed_mib

安全红线：
  - 只清理 policy=cache 的纳管目标与共享卷白名单缓存目录；
  - 永不触碰 writeback 目标、聊天图片/视频、Cookie/登录态/数据库；
  - 所有待删根目录必须位于当前内存盘挂载点之下，且跳过符号链接。
"""
import argparse
import importlib.util
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
MNT = os.environ.get("WB_RAM_MNT", "/Volumes/ChromeRAMCache")
SHARED_CACHE_ROOTS = (
    "Default/Default/Cache",
    "Default/Default/Code Cache",
    "Default/Default/GPUCache",
    "Default/def/Cache",
    "CleanUp/Caches",
)
# 4 个身份分身（Ident-*）的数据与缓存一律留真实磁盘，禁止出现在可清理项/项目分区，防止误删
IDENTITY_RAM_PREFIX = "Ident-"
PROTECTED = (
    "Cookies", "Local Storage", "IndexedDB", "Session Storage",
    "Login Data", "Preferences", "Secure Preferences", "records", "HTTPStorages", "Menu",
    "wb-lottery", "databases", "Service Worker", "Network", "Web Data", "History",
    "Bookmarks", "Extensions", "Extension State", "Sync Data", "Visited Links",
    "TransportSecurity", "Shared Dictionary", "Trust Tokens", "Affiliation Database",
    "Network Action Predictor", "Reporting and NEL", "DIPS", "ClientCertificates",
    "Origin Bound Certs", "QuotaManager", "AutofillStrikeDatabase", "BudgetDatabase",
    "SCT Auditing Pending Reports",
)

ITEM_KINDS = {"media": "图片/视频", "compile": "编译缓存", "cache": "缓存"}
TARGET_TITLES = {
    "workbuddy/caches": "WorkBuddy 缓存",
    "workbuddy/wbswitch": "WB Switch 缓存",
    "workbuddy/wb_switch": "WorkBuddy Switch 缓存",
    "system/wetype": "微信输入法缓存",
    "system/helpd": "帮助索引缓存",
    "system/geoservices": "地理服务缓存",
    "system/parsecd": "Siri 建议缓存",
    "system/pip": "pip 缓存",
    "system/node": "Node 缓存",
    "system/flutter": "Flutter 引擎缓存",
    "system/chrome_caches": "Chrome 磁盘缓存",
    "dev/npm": "npm 缓存",
    "dev/gradle": "Gradle 缓存",
    "dev/xcode": "Xcode DerivedData",
    "dev/adobe_media": "Adobe 媒体缓存",
    "dev/adobe_media_files": "Adobe 媒体缓存文件",
    "dev/wps": "WPS 缓存",
    "dev/pnpm_store": "pnpm store",
    "dev/cargo_registry": "Cargo registry 缓存",
    "dev/go_mod_cache": "Go module 缓存",
    "dev/homebrew": "Homebrew 缓存",
    "dev/dotcache": "~/.cache",
    "dev/pnpm_cache": "pnpm 缓存",
    "safari/safari": "Safari 缓存",
    "safari/webkit": "WebKit 缓存",
    "qq/qq_cache": "QQ 缓存",
    "qq/qq_log": "QQ 日志缓存",
    "qq/caches": "QQ 系统缓存",
    "qq/http": "QQ HTTP 缓存",
    "qq/cookies": "QQ Cookie（只读）",
    "qq/prefs": "QQ 偏好设置",
    "qq/logs": "QQ 日志",
    "qq/saved_state": "QQ 窗口状态",
    "workbuddy/http": "WorkBuddy HTTP 缓存",
    "workbuddy/app_support": "WorkBuddy 数据",
}


def _load(name, filename):
    p = os.path.join(HERE, filename)
    if not os.path.isfile(p):
        return None
    spec = importlib.util.spec_from_file_location(name, p)
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception:
        return None
    return mod


def _learn():
    return _load("wb_ui_learn", ".ram_learn.py")


def _apps():
    return _load("wb_ui_apps", ".ram_apps.py")


def _cache_clean():
    return _load("wb_ui_cache_clean", ".ram_cache_clean.py")


def _social():
    return _load("wb_ui_social", ".ram_social.py")


def _io():
    return _load("wb_ui_io", ".ram_io.py")


def _vol_name(path, shared):
    if shared:
        return "共享卷"
    low = path.lower()
    if "com.tencent.qq" in low:
        return "QQ"
    marker = "com.tencent.xinwechat."
    idx = low.find(marker)
    if idx >= 0:
        rest = path[idx + len(marker):]
        wid = rest.split("/", 1)[0]
        return "微信-" + wid
    return os.path.basename(path.rstrip("/")) or "内存卷"


def _protected_path(rel):
    return any(part in PROTECTED for part in rel.replace("\\", "/").split("/"))


def _walk_files(root, skip_protected=False, limit=30000):
    """返回 (files_count, bytes)；跳过符号链接，不跟随目录链接。"""
    files = 0
    size = 0
    if not os.path.isdir(root) or os.path.islink(root):
        return 0, 0
    for dp, _, fns in os.walk(root, followlinks=False):
        for fn in fns:
            p = os.path.join(dp, fn)
            if os.path.islink(p) or not os.path.isfile(p):
                continue
            if skip_protected and _protected_path(os.path.relpath(p, root)):
                continue
            try:
                st = os.lstat(p)
            except OSError:
                continue
            files += 1
            size += st.st_size
            if files >= limit:
                return files, size
    return files, size


def _shared_cache_stats():
    files = 0
    size = 0
    for rel in SHARED_CACHE_ROOTS:
        f, s = _walk_files(os.path.join(MNT, rel), skip_protected=True)
        files += f
        size += s
    return files, size


def _group_stats(apps, group, include_shared=False):
    targets = [t for t in apps.TARGETS if t["group"] == group and t["policy"] == "cache"]
    linked = 0
    files = 0
    size = 0
    limit = 0
    for t in targets:
        limit += int(t.get("max_mib") or 0)
        if not apps.linked(t["src"], t["ram"]):
            continue
        linked += 1
        f, s = _walk_files(t["ram"])
        files += f
        size += s
    if group == "开发缓存" and os.path.isdir(apps.GO_CACHE_RAM):
        f, s = _walk_files(apps.GO_CACHE_RAM)
        files += f
        size += s
        limit += 384
    if include_shared:
        f, s = _shared_cache_stats()
        files += f
        size += s
    return {
        "linked": linked,
        "total": len(targets),
        "files": files,
        "used_mib": round(size / 1048576.0, 2),
        "limit_mib": limit,
        "cleanable": files > 0,
    }


def _item_kind(name, group):
    if group == "开发缓存":
        return "compile"
    low = name.lower()
    if any(k in low for k in ("chrome", "safari", "webkit")):
        return "media"
    return "cache"


def _make_item(item_id, title, group, kind, root):
    if not root or os.path.islink(root) or not _under_allowed(root):
        return None
    files, size = _walk_files(root, skip_protected=True)
    if files <= 0:
        return None
    return {
        "id": item_id,
        "title": title,
        "group": group,
        "kind": kind,
        "kind_title": ITEM_KINDS.get(kind, "缓存"),
        "used_mib": round(size / 1048576.0, 2),
        "files": files,
        "cleanable": True,
    }


def _account_short(root, acc):
    if root.get("kind") == "qq":
        return acc[-8:] if len(acc) > 8 else acc
    return str(root.get("key", "")).split("-", 1)[-1]


def social_media_specs(root):
    """该卷应列入可清理项的聊天图片/视频缓存 [(account, rel, label)]。

    QQ: nt_data/Pic、Video；微信: msg/attach、msg/video。Emoji/头像/资源等不在内。
    """
    social = _social()
    if not social:
        return []
    try:
        accounts = list(social.user_dirs(root))
    except Exception:
        return []
    if root.get("kind") == "qq":
        subs = (("Pic", "聊天图片"), ("Video", "聊天视频"))
        mid = "nt_data"
    elif root.get("kind") == "wechat":
        subs = (("attach", "聊天图片"), ("video", "聊天视频"))
        mid = "msg"
    else:
        return []
    out = []
    for acc in accounts:
        if not acc or acc.startswith(".") or "/" in acc or acc in (".", ".."):
            continue
        for sub, label in subs:
            out.append((acc, "%s/%s/%s" % (acc, mid, sub), label))
    return out


def social_media_items():
    """枚举微信/QQ 聊天图片视频缓存项（逐账号/逐身份独立，可点击直接清理）。"""
    items = []
    social = _social()
    if not social:
        return items
    try:
        roots = list(social.roots())
    except Exception:
        return items
    for r in roots:
        try:
            if not social.mounted(r["mount"]):
                continue
        except Exception:
            continue
        short = str(r.get("key", "")).split("-", 1)[-1]
        for acc, rel, label in social_media_specs(r):
            root = os.path.join(r["mount"], rel)
            if not os.path.isdir(root) or os.path.islink(root):
                continue
            if r.get("kind") == "qq":
                title = "QQ · %s · %s" % (_account_short(r, acc), label)
            else:
                title = "微信 · %s · %s" % (short, label)
            it = _make_item("social:%s:%s" % (r["key"], rel), title, "QQ/微信",
                            "media", root)
            if it:
                items.append(it)
    return items


# 微信/QQ 缓存与日志分组（逐类聚合，可独立点击清理；不含 Cookie/登录态/数据库/聊天记录）
SOCIAL_GROUP_LABELS = {
    "wx_cache": "朋友圈/消息/表情缓存",
    "wx_web": "公众号·小程序网页缓存",
    "wx_log": "运行日志",
    "qq_web": "空间/网页浏览缓存",
    "qq_cache": "表情/天气/戳一戳缓存",
    "qq_log": "运行日志",
}


def _wx_cache_group(rel):
    parts = rel.split("/")
    if rel.startswith("@appdata/"):
        if rel == "@appdata/log":
            return "wx_log"
        if rel.startswith("@appdata/radium/web/"):
            return "wx_web"
        return ""
    if len(parts) < 3 or not parts[0].startswith("wxid_"):
        return ""
    if parts[1] == "cache":
        return "wx_cache"
    if parts[1] == "business" and len(parts) >= 4 and parts[2] == "emoticon":
        return "wx_cache"
    return ""


def _qq_cache_group(rel):
    if rel.startswith("Partitions/"):
        return "qq_web"
    parts = rel.split("/")
    if rel == "global/nt_data/Log":
        return "qq_log"
    if len(parts) >= 3 and parts[1] == "nt_data" and parts[-1] == "log":
        return "qq_log"
    if rel.startswith("global/nt_data/"):
        return "qq_cache"
    return ""


def social_cache_groups(social, r, targets):
    """把已迁移（内存盘有效链接）的 cache/log 目标按类归组：{gid: [rel,...]}。"""
    out = {}
    for rel, kind in targets:
        if kind not in ("cache", "log"):
            continue
        try:
            src = social.resolve_target(r, rel)
        except Exception:
            continue
        if not os.path.islink(src) or not os.path.isdir(src):
            continue
        gid = _wx_cache_group(rel) if r.get("kind") == "wechat" else _qq_cache_group(rel)
        if not gid:
            continue
        out.setdefault(gid, []).append(rel)
    return out


def social_cache_items():
    """枚举微信/QQ 已入内存盘的缓存/日志分组项（朋友圈、表情、网页缓存、运行日志等）。

    只列内存盘上确有文件的组；空组不列。清理只删内存盘目录内普通文件（不跟随链接、不动磁盘真目录）。
    """
    items = []
    social = _social()
    if not social:
        return items
    try:
        roots = list(social.roots())
    except Exception:
        return items
    for r in roots:
        try:
            if not social.mounted(r["mount"]):
                continue
            targets = list(social.plan_targets(r))
        except Exception:
            continue
        short = str(r.get("key", "")).split("-", 1)[-1]
        try:
            groups = social_cache_groups(social, r, targets)
        except Exception:
            continue
        for gid in sorted(groups):
            files = 0
            size = 0
            for rel in groups[gid]:
                root = social.ram_of(r, rel)
                if os.path.islink(root) or not os.path.isdir(root):
                    continue
                f, s = _walk_files(root)
                files += f
                size += s
            if files <= 0:
                continue
            label = SOCIAL_GROUP_LABELS.get(gid, gid)
            if r.get("kind") == "qq":
                title = "QQ · %s" % label
            else:
                title = "微信 · %s · %s" % (short, label)
            items.append({
                "id": "social:%s:g:%s" % (r["key"], gid),
                "title": title,
                "group": "QQ/微信",
                "kind": "cache",
                "kind_title": ITEM_KINDS["cache"],
                "used_mib": round(size / 1048576.0, 2),
                "files": files,
                "cleanable": True,
            })
    return items


def _item_sort_key(it):
    """同类型相邻：QQ 挨着 QQ、微信挨着微信、同 Chrome 身份的缓存相邻，开发缓存最后。"""
    iid, title, group = it["id"], it["title"], it["group"]
    if iid.startswith("social:"):
        rest = iid[len("social:"):]
        is_group = ":g:" in rest
        if rest.startswith("qq:"):
            return (0, 1 if is_group else 0, title)
        return (1, 1 if is_group else 0, title)
    if title.startswith("QQ "):
        # 共享卷内 QQ 应用缓存紧随 QQ 聊天缓存
        return (0, 1, title)
    if title.startswith("微信 ·"):
        return (1, 0, title)
    if iid.startswith("shared:"):
        rest = iid[len("shared:"):]
        if "/" in rest:
            prof, sub = rest.rsplit("/", 1)
        else:
            prof, sub = rest, ""
        sub_order = {"Cache": 0, "Code Cache": 1, "GPUCache": 2}.get(sub, 3)
        return (2, 0, prof, sub_order, title)
    if group == "开发缓存" or it.get("kind") == "compile":
        return (4, 0, title)
    return (3, 0, title)


def collect_items():
    """逐项列出全部可清理的可再生项（每个项可独立点击直接删除）。

    仅包含白名单缓存目录、policy=cache 纳管目标与 QQ/微信聊天图片视频缓存；
    Cookie/登录态/数据库与 Emoji/头像/资源永不列出。
    """
    items = []
    base = os.path.join(MNT, "Default")
    profiles = []
    if os.path.isdir(base) and not os.path.islink(base):
        try:
            profiles = sorted(
                d for d in os.listdir(base)
                if not d.startswith(".") and os.path.isdir(os.path.join(base, d))
                and not os.path.islink(os.path.join(base, d)))
        except OSError:
            profiles = []
    for prof in profiles:
        if prof in PROTECTED or prof.startswith(IDENTITY_RAM_PREFIX):
            continue
        for sub, kind, label in (("Cache", "media", "图片/视频缓存"),
                                 ("Code Cache", "cache", "代码缓存"),
                                 ("GPUCache", "cache", "GPU 缓存")):
            root = os.path.join(base, prof, sub)
            it = _make_item("shared:%s/%s" % (prof, sub), "%s · %s" % (prof, label),
                            "系统缓存", kind, root)
            if it:
                items.append(it)
    it = _make_item("shared:CleanUp/Caches", "CleanUp 缓存", "系统缓存", "cache",
                    os.path.join(MNT, "CleanUp/Caches"))
    if it:
        items.append(it)
    apps = _apps()
    if apps:
        try:
            for t in apps.TARGETS:
                if t["group"] not in ("系统缓存", "开发缓存") or t["policy"] != "cache":
                    continue
                if not apps.linked(t["src"], t["ram"]):
                    continue
                title = TARGET_TITLES.get(t["name"], t["name"])
                it = _make_item("target:" + t["key"], title, t["group"],
                                _item_kind(t["name"], t["group"]), t["ram"])
                if it:
                    items.append(it)
            if os.path.isdir(apps.GO_CACHE_RAM):
                it = _make_item("gocache", "Go 编译缓存", "开发缓存", "compile",
                                apps.GO_CACHE_RAM)
                if it:
                    items.append(it)
        except Exception:
            pass
    try:
        items.extend(social_media_items())
    except Exception:
        pass
    try:
        items.extend(social_cache_items())
    except Exception:
        pass
    items.sort(key=_item_sort_key)
    return {"items": items, "count": len(items),
            "total_mib": round(sum(i["used_mib"] for i in items), 2)}


def _item_root(item_id):
    """按 item id 解析可清理根目录；只允许白名单来源，未知/非法返回 None。"""
    if item_id == "gocache":
        apps = _apps()
        return apps.GO_CACHE_RAM if apps else None
    if item_id.startswith("target:"):
        key = item_id[len("target:"):]
        apps = _apps()
        if not apps:
            return None
        for t in apps.TARGETS:
            if (t["key"] == key and t["policy"] == "cache"
                    and t["group"] in ("系统缓存", "开发缓存")):
                return t["ram"]
        return None
    if item_id.startswith("shared:"):
        rel = item_id[len("shared:"):]
        if rel == "CleanUp/Caches":
            return os.path.join(MNT, rel)
        parts = rel.split("/")
        if (len(parts) == 2 and parts[1] in ("Cache", "Code Cache", "GPUCache")
                and not parts[0].startswith(IDENTITY_RAM_PREFIX)
                and not any(p.startswith(".") or p in PROTECTED or not p for p in parts)):
            return os.path.join(MNT, "Default", parts[0], parts[1])
    return None


def social_item_target(item_id):
    """解析 social:<key>:<rel> 项到 (social 模块, root, rel, ram, back)；非法返回 None。"""
    if not item_id.startswith("social:"):
        return None
    key, sep, rel = item_id[len("social:"):].partition(":")
    if not sep or not key or not rel:
        return None
    social = _social()
    if not social:
        return None
    try:
        roots = list(social.roots())
    except Exception:
        return None
    parts = rel.split("/")
    if len(parts) != 3 or any(p in ("", ".", "..") or p.startswith(".") for p in parts):
        return None
    acc, mid, sub = parts
    for r in roots:
        if r.get("key") != key:
            continue
        try:
            if not social.mounted(r["mount"]):
                return None
        except Exception:
            return None
        if r.get("kind") == "qq":
            if not (acc.startswith("nt_qq_") and mid == "nt_data"
                    and sub in ("Pic", "Video")):
                return None
        elif r.get("kind") == "wechat":
            if not (acc.startswith("wxid_") and mid == "msg"
                    and sub in ("attach", "video")):
                return None
        else:
            return None
        ram = os.path.join(r["mount"], rel)
        if os.path.islink(ram) or not os.path.isdir(ram) or not _under_root(ram, [r["mount"]]):
            return None
        back = ""
        try:
            cand = social.backing_of(r, rel)
            broot = getattr(social, "BACK_ROOT", "")
            if broot and os.path.isdir(cand) and not os.path.islink(cand) \
                    and _under_root(cand, [broot]):
                back = cand
        except Exception:
            back = ""
        return {"social": social, "root": r, "rel": rel, "ram": ram, "back": back}
    return None


def social_group_spec(item_id):
    """解析 social:<key>:g:<gid> → {social, root, rels, rams}；只接受 plan_targets 白名单内
    且已迁移到内存盘（规范 symlink 且目标存在）的 cache/log 目标；非法返回 None。"""
    if not item_id.startswith("social:") or ":g:" not in item_id:
        return None
    key, _, gid = item_id[len("social:"):].partition(":g:")
    if not key or not gid:
        return None
    social = _social()
    if not social:
        return None
    try:
        roots = list(social.roots())
    except Exception:
        return None
    for r in roots:
        if r.get("key") != key:
            continue
        try:
            if not social.mounted(r["mount"]):
                return None
            targets = list(social.plan_targets(r))
        except Exception:
            return None
        rels = social_cache_groups(social, r, targets).get(gid)
        if not rels:
            return None
        rams = []
        for rel in rels:
            ram = social.ram_of(r, rel)
            if os.path.islink(ram) or not os.path.isdir(ram) or not _under_root(ram, [r["mount"]]):
                continue
            rams.append(ram)
        if not rams:
            return None
        return {"social": social, "root": r, "rels": rels, "rams": rams}
    return None


def clean_item(item_id):
    """清理单个可再生项：点击即直接删除（跳过受保护路径与越界目录）。

    social:<key>:<rel> 同步删除 backing 副本，避免 flush 回灌或断电后复活；
    social:<key>:g:<gid> 为聚合缓存/日志组：只清该组在内存盘上的目录内文件。
    """
    if item_id.startswith("social:"):
        if ":g:" in item_id:
            spec = social_group_spec(item_id)
            if not spec:
                return {"item": item_id, "deleted_files": 0, "freed_mib": 0.0,
                        "error": "unknown item"}
            f = 0
            s = 0
            for ram in spec["rams"]:
                df, ds = _unlink_tree(ram, skip_protected=False, roots=[spec["root"]["mount"]])
                f += df
                s += ds
            return {"item": item_id, "deleted_files": f,
                    "freed_mib": round(s / 1048576.0, 2)}
        t = social_item_target(item_id)
        if not t:
            return {"item": item_id, "deleted_files": 0, "freed_mib": 0.0,
                    "error": "unknown item"}
        f, s = _unlink_tree(t["ram"], skip_protected=False, roots=[t["root"]["mount"]])
        if t["back"]:
            broot = getattr(t["social"], "BACK_ROOT", "")
            _unlink_tree(t["back"], skip_protected=False, roots=[broot])
        return {"item": item_id, "deleted_files": f,
                "freed_mib": round(s / 1048576.0, 2)}
    root = _item_root(item_id)
    if not root or not _under_mnt(root) or os.path.islink(root):
        return {"item": item_id, "deleted_files": 0, "freed_mib": 0.0,
                "error": "unknown item"}
    f, s = _unlink_tree(root, skip_protected=True)
    return {"item": item_id, "deleted_files": f,
            "freed_mib": round(s / 1048576.0, 2)}


def collect_groups():
    """仅采集系统缓存/编译缓存分组（供控件每 15s 刷新，避免频繁枚举卷）。"""
    apps = _apps()
    groups = []
    if apps:
        try:
            sysg = _group_stats(apps, "系统缓存", include_shared=True)
            sysg.update({"key": "system", "title": "系统缓存"})
            devg = _group_stats(apps, "开发缓存")
            devg.update({"key": "dev", "title": "编译缓存"})
            groups = [sysg, devg]
        except Exception:
            groups = []
    return {"groups": groups}


def collect():
    learn = _learn()
    apps = _apps()
    volumes = []
    if learn:
        try:
            for v in learn.ram_volumes():
                size = int(v.get("size_mib", 0) or 0)
                used = int(v.get("used_mib", 0) or 0)
                volumes.append({
                    "name": _vol_name(str(v.get("path", "")), bool(v.get("shared"))),
                    "path": str(v.get("path", "")),
                    "used_mib": used,
                    "total_mib": size,
                    "free_mib": max(0, size - used),
                    "shared": bool(v.get("shared")),
                })
        except Exception:
            volumes = []
    total = sum(v["total_mib"] for v in volumes)
    used = sum(v["used_mib"] for v in volumes)
    level = "NORMAL"
    budget = 0
    cap = 0
    phys = avail = swap = 0
    updated = "-"
    if learn:
        try:
            b = learn.backoff_decision()
            level = str(b.get("level") or "NORMAL")
            budget = int(b.get("budget_mib", 0) or 0)
            cap = int(b.get("shared_cap_mib", 0) or 0)
            phys = int(b.get("phys_mib", 0) or 0)
            avail = int(b.get("avail_mib", 0) or 0)
            swap = int(b.get("swap_used_mib", 0) or 0)
        except Exception:
            pass
        try:
            st = learn._json(learn.STATE, {})
            updated = str(st.get("updated") or "-")
        except Exception:
            pass
    groups = []
    if apps:
        try:
            sysg = _group_stats(apps, "系统缓存", include_shared=True)
            sysg.update({"key": "system", "title": "系统缓存"})
            devg = _group_stats(apps, "开发缓存")
            devg.update({"key": "dev", "title": "编译缓存"})
            groups = [sysg, devg]
        except Exception:
            groups = []
    return {
        "time": time.strftime("%F %T"),
        "level": level,
        "budget_mib": budget,
        "shared_cap_mib": cap,
        "phys_mib": phys,
        "mem_avail_mib": avail,
        "swap_used_mib": swap,
        "updated": updated,
        "volumes": volumes,
        "total_mib": total,
        "used_mib": used,
        "free_mib": max(0, total - used),
        "groups": groups,
    }


def _under_root(path, roots):
    try:
        p = os.path.realpath(path)
    except OSError:
        return False
    for root in roots:
        if not root:
            continue
        try:
            rp = os.path.realpath(root)
        except OSError:
            continue
        if p == rp or p.startswith(rp.rstrip("/") + "/"):
            return True
    return False


def _under_mnt(path):
    return _under_root(path, [MNT])


def _allowed_roots():
    roots = [MNT]
    try:
        social = _social()
        if social:
            for r in social.roots():
                roots.append(r.get("mount", ""))
    except Exception:
        pass
    return [r for r in roots if r]


def _under_allowed(path):
    return _under_root(path, _allowed_roots())


def _unlink_tree(root, skip_protected=False, roots=None):
    """删除 root 下普通文件（保留目录结构、跳过 symlink）；返回 (files, bytes)。"""
    files = 0
    size = 0
    if not os.path.isdir(root) or os.path.islink(root):
        return 0, 0
    if not _under_root(root, roots if roots is not None else [MNT]):
        return 0, 0
    for dp, _, fns in os.walk(root, followlinks=False):
        for fn in fns:
            p = os.path.join(dp, fn)
            if os.path.islink(p) or not os.path.isfile(p):
                continue
            if skip_protected and _protected_path(os.path.relpath(p, root)):
                continue
            try:
                st = os.lstat(p)
                os.unlink(p)
            except OSError:
                continue
            files += 1
            size += st.st_size
    return files, size


def clean(key):
    apps = _apps()
    if apps is None:
        return {"deleted_files": 0, "freed_mib": 0.0, "error": "apps module missing"}
    if key == "all":
        deleted = 0
        freed = 0.0
        cleaned = 0
        for it in collect_items()["items"]:
            res = clean_item(it["id"])
            if not res.get("error"):
                deleted += int(res.get("deleted_files", 0) or 0)
                freed += float(res.get("freed_mib", 0.0) or 0.0)
                cleaned += 1
        return {"group": "all", "deleted_files": deleted,
                "freed_mib": round(freed, 2), "cleaned_items": cleaned}
    groups = []
    if key in ("system", "all"):
        groups.append("系统缓存")
    if key in ("dev", "all"):
        groups.append("开发缓存")
    deleted = 0
    freed = 0
    for group in groups:
        for t in apps.TARGETS:
            if t["group"] != group or t["policy"] != "cache":
                continue
            if not apps.linked(t["src"], t["ram"]):
                continue
            f, s = _unlink_tree(t["ram"])
            deleted += f
            freed += s
        if group == "开发缓存":
            f, s = _unlink_tree(apps.GO_CACHE_RAM)
            deleted += f
            freed += s
        if group == "系统缓存":
            for rel in SHARED_CACHE_ROOTS:
                f, s = _unlink_tree(os.path.join(MNT, rel), skip_protected=True)
                deleted += f
                freed += s
    return {"group": key, "deleted_files": deleted,
            "freed_mib": round(freed / 1048576.0, 2)}


def io_summary():
    """轻量读写汇总（只读 state JSON，不遍历文件）：今日累计 + 实时速度，供控件 10s 刷新。"""
    io = _io()
    out = {
        "today_read_mib": 0.0, "today_write_mib": 0.0,
        "today_read_rate_mibps": 0.0, "today_write_rate_mibps": 0.0,
        "io_source": "none",
        "backing_to_disk_mib": 0.0, "backing_from_disk_mib": 0.0,
        "backing_to_disk_rate_mibps": 0.0, "backing_from_disk_rate_mibps": 0.0,
        "phys_today_read_mib": 0.0, "phys_today_write_mib": 0.0,
        "phys_read_rate_mibps": 0.0, "phys_write_rate_mibps": 0.0,
    }
    if not io:
        return out
    try:
        ps = io.physical_kernel_summary() if hasattr(io, "physical_kernel_summary") else {}
        if ps.get("ok"):
            out["phys_today_read_mib"] = float(ps.get("today_read_mib", 0) or 0)
            out["phys_today_write_mib"] = float(ps.get("today_write_mib", 0) or 0)
            out["phys_read_rate_mibps"] = float(ps.get("read_rate_mibps", 0) or 0)
            out["phys_write_rate_mibps"] = float(ps.get("write_rate_mibps", 0) or 0)
    except Exception:
        pass
    # 主口径：内核级 ioreg 块设备计数（ram:// 内存盘累计 + 2s 速度，runtime 零 SSD 写入）
    kernel_ok = False
    try:
        ks = io.kernel_summary() if hasattr(io, "kernel_summary") else {}
        if ks.get("available"):
            out["today_read_mib"] = float(ks.get("today_read_mib", 0.0) or 0.0)
            out["today_write_mib"] = float(ks.get("today_write_mib", 0.0) or 0.0)
            out["today_read_rate_mibps"] = float(ks.get("read_rate_mibps", 0.0) or 0.0)
            out["today_write_rate_mibps"] = float(ks.get("write_rate_mibps", 0.0) or 0.0)
            out["io_source"] = str(ks.get("source", "kernel"))
            kernel_ok = True
    except Exception:
        pass
    if not kernel_ok:
        # 兼容回退：旧项目快照差分口径（内核 runtime 尚未生成时）
        try:
            tot = io.total_today() if hasattr(io, "total_today") else {"read_mib": 0.0, "write_mib": 0.0}
            out["today_read_mib"] = float(tot.get("read_mib", 0.0) or 0.0)
            out["today_write_mib"] = float(tot.get("write_mib", 0.0) or 0.0)
        except Exception:
            pass
        try:
            rt = io.rate() if hasattr(io, "rate") else {}
            out["today_read_rate_mibps"] = float(rt.get("read_mibps", 0.0) or 0.0)
            out["today_write_rate_mibps"] = float(rt.get("write_mibps", 0.0) or 0.0)
            out["io_source"] = "snapshot-estimate"
        except Exception:
            pass
    try:
        bt = io.backing_today() if hasattr(io, "backing_today") else {}
        out["backing_to_disk_mib"] = float(bt.get("to_disk_mib", 0.0) or 0.0)
        out["backing_from_disk_mib"] = float(bt.get("from_disk_mib", 0.0) or 0.0)
    except Exception:
        pass
    try:
        br = io.backing_rate() if hasattr(io, "backing_rate") else {}
        out["backing_to_disk_rate_mibps"] = float(br.get("to_disk_mibps", 0.0) or 0.0)
        out["backing_from_disk_rate_mibps"] = float(br.get("from_disk_mibps", 0.0) or 0.0)
    except Exception:
        pass
    return out


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--collect", action="store_true")
    p.add_argument("--groups", action="store_true")
    p.add_argument("--items", action="store_true")
    p.add_argument("--projects", action="store_true")
    p.add_argument("--diskio", action="store_true")
    p.add_argument("--io", action="store_true")
    p.add_argument("--clean", default="")
    a = p.parse_args()
    if a.io:
        print(json.dumps(io_summary(), ensure_ascii=False))
        return 0
    if a.projects:
        mod = _load("wb_ui_projects", ".ram_projects.py")
        print(json.dumps(mod.collect() if mod else {"projects": [], "count": 0},
                         ensure_ascii=False))
        return 0
    if a.diskio:
        io = _io()
        ps = {}
        try:
            # 现采现算（单次 ioreg 约 36ms）：控件每 2s 拉取均为新鲜数据，不依赖守护 runtime 新鲜度
            ps = io.physical_kernel_sample() if io else {}
        except Exception:
            try:
                ps = io.physical_kernel_summary() if io else {}
            except Exception:
                pass
        if ps.get("ok"):
            print(json.dumps(ps, ensure_ascii=False))
        else:
            print(json.dumps(io.diskio() if io else {"ok": False, "disks": 0,
                                                    "read_bytes": 0, "write_bytes": 0},
                             ensure_ascii=False))
        return 0
    if a.groups:
        print(json.dumps(collect_groups(), ensure_ascii=False))
        return 0
    if a.items:
        print(json.dumps(collect_items(), ensure_ascii=False))
        return 0
    if a.clean:
        if a.clean.startswith("item:"):
            res = clean_item(a.clean[len("item:"):])
            print(json.dumps(res, ensure_ascii=False))
            return 2 if res.get("error") else 0
        if a.clean not in ("system", "dev", "all"):
            print(json.dumps({"error": "unknown group"}, ensure_ascii=False))
            return 2
        print(json.dumps(clean(a.clean), ensure_ascii=False))
        return 0
    print(json.dumps(collect(), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
