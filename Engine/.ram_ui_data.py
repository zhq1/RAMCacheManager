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
import re
import stat
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))


def fmt_mib(mib):
    """统一容量文案：B/KiB/MiB/GiB/TiB，达到 1024 自动升级。"""
    try:
        b = max(0.0, float(mib or 0)) * 1048576.0
    except (TypeError, ValueError):
        return "0 MiB"
    if b >= 1099511627776.0:
        return "%.2f TiB" % (b / 1099511627776.0)
    if b >= 1073741824.0:
        return "%.2f GiB" % (b / 1073741824.0)
    if b >= 1048576.0:
        return "%.1f MiB" % (b / 1048576.0)
    if b >= 1024.0:
        return "%.0f KiB" % (b / 1024.0)
    return "%.0f B" % b


MNT = os.environ.get("WB_RAM_MNT", "/Volumes/RAMcache")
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
CLEANUP_GROUP = "CleanUp 软件"


def _hotspot():
    """加载当日写入热点归因模块（只读）。"""
    return _load("wb_ui_hotspot", ".ram_hotspot.py")


def _chrome_profile_info_cache():
    state = os.path.join(HOME, "Library", "Application Support", "Google", "Chrome", "Local State")
    try:
        with open(state, encoding="utf-8") as f:
            return (json.load(f).get("profile") or {}).get("info_cache") or {}
    except Exception:
        return {}


def _chrome_profile_display(prof):
    """按 Chrome Local State 中扫描到的真实分身名显示；无记录则回退目录名。"""
    info = _chrome_profile_info_cache().get(prof) or {}
    name = str(info.get("name") or "").strip()
    return name or prof


def _category_of(group="", name="", kind=""):
    if group == CLEANUP_GROUP or (isinstance(name, str) and name.startswith("cleanup:")):
        return CLEANUP_GROUP
    if kind == "chrome" or "Chrome" in group or "Safari" in group:
        return "浏览器"
    if kind == "social" or group == "QQ" or "微信" in name:
        return "社交"
    if group == "开发缓存":
        if any(k in name for k in ("adobe", "wps")):
            return "办公与媒体"
        return "开发"
    if group == "系统缓存":
        return "系统"
    if group == "WorkBuddy":
        return "应用数据"
    return "其它"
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
    "dev/cocoapods": "CocoaPods 仓库缓存",
    "dev/uv": "uv 包缓存",
    "dev/puppeteer": "Puppeteer 浏览器缓存",
    "dev/dart_pub": "Dart Pub 包缓存",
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


_MODULE_CACHE = {}


def _load(name, filename):
    """进程内按 (模块名, 文件 mtime) 缓存动态模块，避免每次查询重复 compile 约 1s。"""
    p = os.path.join(HERE, filename)
    if not os.path.isfile(p):
        return None
    try:
        key = (name, os.path.getmtime(p), os.path.getsize(p))
    except OSError:
        return None
    hit = _MODULE_CACHE.get(key)
    if hit is not None:
        return hit
    spec = importlib.util.spec_from_file_location(name, p)
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception:
        return None
    _MODULE_CACHE[key] = mod
    return mod


def _learn():
    return _load("wb_ui_learn", ".ram_learn.py")


def _apps():
    return _load("wb_ui_apps", ".ram_apps.py")


def _partitions():
    return _load("wb_ui_partitions", ".ram_partitions.py")


def _linked_ram(apps, t):
    """目标已接入独立卷时返回专有卷真实目录，否则共享卷目录。"""
    pm = _partitions()
    try:
        return (pm.linked_partition(t["src"]) if pm else "") or t["ram"]
    except Exception:
        return t["ram"]


def _cache_clean():
    return _load("wb_ui_cache_clean", ".ram_cache_clean.py")


def _social():
    return _load("wb_ui_social", ".ram_social.py")


def _io():
    return _load("wb_ui_io", ".ram_io.py")


def _settings():
    return _load("wb_ui_settings", ".ram_settings.py")


def _dir_size_mib(path, limit=20000):
    """统计真实磁盘占用（MiB），跟随顶层符号链接到真实目录，跳过子符号链接。"""
    if not path or not os.path.exists(path):
        return 0.0
    if os.path.isfile(path):
        try:
            return os.lstat(path).st_size / 1048576.0
        except OSError:
            return 0.0
    total = 0
    seen = 0
    for dirpath, _, filenames in os.walk(path, followlinks=False):
        for fn in filenames:
            p = os.path.join(dirpath, fn)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if os.path.islink(p) or not os.path.isfile(p):
                continue
            total += st.st_size
            seen += 1
            if seen >= limit:
                return total / 1048576.0
    return total / 1048576.0


def _day_since(now=None):
    """当日 00:00 的 Unix 时间戳（本地时区）。"""
    return time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1))


def _dir_stats(path, since, limit=4000):
    """单次遍历同时返回 (总占用 MiB, 当日写入下界 MiB)；跳过符号链接与非普通文件。

    当日写入口径：mtime >= 当日零点且 size > 0 的普通文件大小和（只读、不含页缓存合并写）。
    """
    if not path or not os.path.exists(path):
        return (0.0, 0.0)
    try:
        st = os.lstat(path)
    except OSError:
        return (0.0, 0.0)
    if stat.S_ISREG(st.st_mode):
        mib = st.st_size / 1048576.0
        return (mib, mib if st.st_mtime >= since else 0.0)
    if not stat.S_ISDIR(st.st_mode):
        return (0.0, 0.0)
    total, today, seen = 0, 0, 0
    for dirpath, _, filenames in os.walk(path, followlinks=False):
        for fn in filenames:
            p = os.path.join(dirpath, fn)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            total += st.st_size
            if st.st_mtime >= since and st.st_size > 0:
                today += st.st_size
            seen += 1
            if seen >= limit:
                return (total / 1048576.0, today / 1048576.0)
    return (total / 1048576.0, today / 1048576.0)


def _smart_report():
    """每日智能更新的最近报告与开关状态（只读）。"""
    M = _load("wb_ui_smart_update", ".ram_smart_update.py")
    if not M:
        return {"ok": False, "smart_update_enabled": False, "summary": {}, "top_decisions": []}
    try:
        return M.report_payload()
    except Exception as e:
        return {"ok": False, "error": str(e)}


_SMART_HINT_CACHE = {}
_NEW_SUB_DEFAULTS = {}


def _smart_recommend_map():
    """最近一次分析报告的推荐值：token -> bool；无报告时为空。"""
    M = _load("wb_ui_smart_update", ".ram_smart_update.py")
    raw = M._read_report() if M else {}
    out = {}
    for d in (raw.get("decisions") or []):
        action = d.get("action")
        if action in ("enable", "disable"):
            out["%s|%s" % (d.get("id"), d.get("key"))] = bool(d.get("want"))
        elif action == "manual":
            out["%s|%s" % (d.get("id"), d.get("key"))] = bool(d.get("want"))
        elif action == "protected":
            out["%s|%s" % (d.get("id"), d.get("key"))] = False
    return out


def _commit_new_sub_defaults():
    """把首次扫描到的子目录推荐值一次性持久化；同一进程只写一次。"""
    if not _NEW_SUB_DEFAULTS or not _settings():
        return
    todo = dict(_NEW_SUB_DEFAULTS)
    _NEW_SUB_DEFAULTS.clear()
    try:
        _settings().commit_new_sub_defaults(list(todo.keys()), todo)
    except Exception:
        pass


def _smart_hint(ident, key):
    """返回最近一次智能分析对目标的可解释结论，供悬浮说明展示（按天缓存报告）。"""
    cached = _SMART_HINT_CACHE.get("map")
    if cached is None:
        M = _load("wb_ui_smart_update", ".ram_smart_update.py")
        raw = M._read_report() if M else {}
        day = raw.get("day", "")
        mapping = {"%s|%s" % (d.get("id"), d.get("key")): d
                   for d in (raw.get("decisions") or [])}
        _SMART_HINT_CACHE.clear()
        _SMART_HINT_CACHE["day"] = day
        _SMART_HINT_CACHE["map"] = mapping
    d = _SMART_HINT_CACHE.get("map", {}).get("%s|%s" % (ident, key))
    if not d:
        return ""
    return "\n智能分析：%s（得分 %.2f）" % (
        d.get("reason", ""), float(d.get("score") or 0))


def _proc_io_summary():
    """进程级真实磁盘 I/O 摘要（活动监视器同源，只读；由采样守护每 15s 更新）。"""
    P = _load("wb_ui_proc_io", ".ram_proc_io.py")
    if not P:
        return {"ok": False, "by_app": {}, "total_read_mib": 0.0, "total_write_mib": 0.0,
                "note": "进程级 I/O 模块不可用"}
    try:
        out = P.summary()
        try:
            out["live"] = P.live()
        except Exception:
            pass
        return out
    except Exception:
        return {"ok": False, "by_app": {}, "total_read_mib": 0.0, "total_write_mib": 0.0,
                "note": "进程级 I/O 读取失败"}


def _proc_app_of_group(group="", name=""):
    g = (group or "").lower()
    if g == "qq":
        return "qq"
    if g == "workbuddy":
        return "workbuddy"
    if g == "safari":
        return "safari"
    if "系统" in g:
        return "system"
    if "开发" in g:
        return "dev"
    if "cleanup" in g:
        return "cleanup"
    return "other"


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
        f, s = _walk_files(_linked_ram(apps, t))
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
    if iid == "app:cleanup" or group == CLEANUP_GROUP:
        return (5, 0, title)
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
            disp = _chrome_profile_display(prof)
            it = _make_item("shared:%s/%s" % (prof, sub), "%s · %s" % (disp, label),
                            "系统缓存", kind, root)
            if it:
                items.append(it)
    # CleanUp 为独立软件，不与浏览器缓存混在一组
    it = _make_item("app:cleanup", "CleanUp 缓存", CLEANUP_GROUP, "cache",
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
                                _item_kind(t["name"], t["group"]), _linked_ram(apps, t))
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
    if item_id == "app:cleanup":
        return os.path.join(MNT, "CleanUp/Caches")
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
        "vram_backing_to_disk_mib": 0.0, "vram_backing_from_disk_mib": 0.0,
        "vram_backing_to_disk_rate_mibps": 0.0, "vram_backing_from_disk_rate_mibps": 0.0,
        "phys_today_read_mib": 0.0, "phys_today_write_mib": 0.0,
        "phys_read_rate_mibps": 0.0, "phys_write_rate_mibps": 0.0,
        # 进程逻辑磁盘读写（rusage 级，与 CleanUp/活动监视器同源口径；当日累计）。
        # 与 phys_* 物理块设备口径不同：逻辑量含页缓存重复写/内存盘写/写放大，
        # 二者并列展示，禁止互相代替或当作同一指标。
        "logic_today_read_mib": 0.0, "logic_today_write_mib": 0.0,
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
    # 显存盘⇄真实磁盘搬运：放置层迁入/迁出、编译热文件灌注/回写、社交缓存迁入、冷日志归档/回读
    try:
        vbt = io.vram_backing_today() if hasattr(io, "vram_backing_today") else {}
        out["vram_backing_to_disk_mib"] = float(vbt.get("to_disk_mib", 0.0) or 0.0)
        out["vram_backing_from_disk_mib"] = float(vbt.get("from_disk_mib", 0.0) or 0.0)
    except Exception:
        pass
    try:
        vbr = io.vram_backing_rate() if hasattr(io, "vram_backing_rate") else {}
        out["vram_backing_to_disk_rate_mibps"] = float(vbr.get("to_disk_mibps", 0.0) or 0.0)
        out["vram_backing_from_disk_rate_mibps"] = float(vbr.get("from_disk_mibps", 0.0) or 0.0)
    except Exception:
        pass
    # 进程逻辑口径：从同一次 proc_io.summary() 取当日总量，不额外起子进程。
    # 失败时保持 0 并由 UI 显示"不可用"，不得回退用物理盘值冒充逻辑量。
    try:
        ps = _proc_io_summary()
        if ps and ps.get("ok"):
            out["logic_today_read_mib"] = round(float(ps.get("total_read_mib", 0.0) or 0.0), 2)
            out["logic_today_write_mib"] = round(float(ps.get("total_write_mib", 0.0) or 0.0), 2)
    except Exception:
        pass
    return out


def _link_wrap_state(t, apps):
    """检测子目录是否已随父目录符号链接整体进入内存盘，避免重复建链。"""
    return _parent_covered_target(t, apps) is not None


def _parent_covered_target(t, apps):
    """返回已整体链接、覆盖当前目录的父目标；无则返回 None。"""
    src, ram = t["src"], t["ram"]
    if apps.linked(src, ram):
        return None
    ram_root = os.path.realpath(apps.RAM_ROOT)
    p = os.path.dirname(src)
    home = apps.HOME
    while p and p != os.path.dirname(p) and (p == home or p.startswith(home + os.sep)):
        if os.path.islink(p):
            target = os.path.realpath(p)
            if target == ram_root or target.startswith(ram_root + os.sep):
                for cand in apps.TARGETS:
                    if cand["key"] != t["key"] and os.path.realpath(cand["src"]) == target:
                        return cand
                # 通用覆盖判据：父目录软链已进入内存盘根，即使父目标不在 TARGETS
                # 清单中（如用户手工链接或旧版本迁移残留），仍禁止子目录重复建链
                return {"key": os.path.basename(target), "src": p, "ram": target}
        p = os.path.dirname(p)
    return None


def _default_size_cache_path():
    """目录大小缓存路径：内存盘 runtime 优先（可再生缓存不写真实 SSD）；卷未就绪回退日志目录。"""
    mnt = os.environ.get("WB_RAM_MNT", "/Volumes/RAMcache")
    rt = os.path.join(mnt, ".wb_runtime")
    if os.path.isdir(rt):
        return os.path.join(rt, "link_sizes.json")
    return os.path.join(os.environ.get("WB_RAM_HOME",
                                       os.path.join(os.path.expanduser("~"),
                                                    "Library", "Application Support", "RAMCacheManager")),
                        "logs", "link_sizes.json")


SIZE_CACHE = os.environ.get("WB_RAM_LINK_SIZE_CACHE") or _default_size_cache_path()
SIZE_TTL = int(os.environ.get("WB_RAM_LINK_SIZE_TTL", "60"))
# 物理盘忙时延长复用旧缓存（读取节流）：其它程序大量读写期间不重复遍历目录
SIZE_TTL_BUSY = int(os.environ.get("WB_RAM_LINK_SIZE_TTL_BUSY", "300"))
SCAN_BUSY_READ_MIBPS = float(os.environ.get("WB_RAM_SCAN_BUSY_READ_MIBPS", "16"))
SCAN_BUSY_WRITE_MIBPS = float(os.environ.get("WB_RAM_SCAN_BUSY_WRITE_MIBPS", "8"))


def _phys_busy_for_scan(now=None):
    """物理盘是否处于高读/高写（其它程序大规模 IO）：高 IO 时自身延迟/复用陈旧缓存，避免叠加读取。"""
    if os.environ.get("WB_RAM_TEST_NO_READ_BUSY") == "1":
        return False
    now = time.time() if now is None else float(now)
    path = os.environ.get("WB_RAM_PHYS_KERNEL_RUNTIME",
                          os.path.join(MNT, ".wb_runtime", "ram_io_phys_kernel.json"))
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return False
    if not isinstance(d, dict) or not d.get("ok"):
        return False
    ts = float(d.get("ts", 0) or 0)
    if ts <= 0 or abs(now - ts) > 30.0:
        return False
    return (float(d.get("read_rate_mibps", 0) or 0) >= SCAN_BUSY_READ_MIBPS
            or float(d.get("write_rate_mibps", 0) or 0) >= SCAN_BUSY_WRITE_MIBPS)


def _cached_stats(paths, since=None):
    """目录占用 + 当日写入缓存：低 IO 60s 刷新；物理盘忙时复用旧值（最多按 TTL_BUSY 不再重扫）。

    一次遍历同时产出两项指标，避免重复扫盘。返回 {path: (size_mib, today_write_mib)}；
    缓存键含当日日期与零点，跨日自动失效。
    """
    now = time.time()
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    since = _day_since(now) if since is None else since
    busy = _phys_busy_for_scan(now)
    ttl = SIZE_TTL_BUSY if busy else SIZE_TTL
    try:
        with open(SIZE_CACHE, encoding="utf-8") as f:
            d = json.load(f)
        entries = d.get("entries") if isinstance(d.get("entries"), dict) else {}
        fresh = (now - d.get("ts", 0)) < ttl
    except Exception:
        entries, fresh = {}, False
    out = {}
    changed = False
    for p in paths:
        try:
            st = os.stat(p)
            sig = "%s:%d:%d:%d" % (day, int(since), int(st.st_mtime), st.st_size)
        except OSError:
            continue
        e = entries.get(p)
        # 物理盘忙：已有缓存值直接复用（即使 sig 变化/过期），不发起目录遍历读取
        if busy and isinstance(e, list) and len(e) == 4:
            out[p] = (float(e[2]), float(e[3]))
            continue
        if fresh and isinstance(e, list) and len(e) == 4 and e[0] == sig:
            out[p] = (float(e[2]), float(e[3]))
            continue
        if busy and not (isinstance(e, list) and len(e) == 4):
            # 忙时无缓存的新路径也延迟扫描：先返回 0，避免此刻发起大规模遍历
            out[p] = (0.0, 0.0)
            continue
        size_mib, today_mib = _dir_stats(p, since, limit=4000)
        size_mib, today_mib = round(size_mib, 4), round(today_mib, 4)
        out[p] = (size_mib, today_mib)
        entries[p] = [sig, now, size_mib, today_mib]
        changed = True
    if changed:
        try:
            os.makedirs(os.path.dirname(SIZE_CACHE), exist_ok=True)
            tmp = SIZE_CACHE + ".tmp.%d" % os.getpid()
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"ts": now, "entries": entries}, f, ensure_ascii=False)
                f.flush()
            os.replace(tmp, SIZE_CACHE)
        except OSError:
            pass
    return out


def _cached_sizes(paths):
    """兼容旧调用：仅返回目录占用 MiB。"""
    return {p: v[0] for p, v in _cached_stats(paths).items()}


def links_data():
    """逐实例返回全部纳管目标的链接状态（只读，不触碰真实目录）。"""
    apps = _apps()
    if not apps:
        return {"links": [], "count": 0, "linked_count": 0, "error": "引擎不可用"}
    out = []
    S = _settings()
    cfg = S.load() if S else {"auto_clean": _auto_clean_cfg(), "projects": {}}
    acfg = cfg.get("auto_clean", _auto_clean_cfg())
    D = _load("wb_ui_dev_discover", ".ram_dev_discover.py")
    discovered = {}
    if D:
        for item in D.load_cached():
            if isinstance(item, dict) and item.get("name"):
                discovered[item["name"]] = item
    real_mnt = os.path.realpath(MNT)
    proc = _proc_io_summary()
    stat_paths = []
    for t in apps.TARGETS:
        if os.path.exists(t["src"]) or os.path.islink(t["src"]):
            stat_paths.append(os.path.realpath(t["src"]))
        for side in (t["ram"], t["backing"]):
            if os.path.isdir(side):
                stat_paths.append(side)
    stats = _cached_stats(stat_paths)
    for t in apps.TARGETS:
        src, ram = t["src"], t["ram"]
        lk = apps.linked(src, ram)
        covered = _link_wrap_state(t, apps)
        exists = os.path.isdir(src) or os.path.isfile(src)
        app_bound = t.get("app") in ("QQ", "WeChat", "WorkBuddy", "Chrome", "Safari")
        is_running = bool(apps.app_running(t["app"])) if app_bound else False
        running = is_running and not (lk or covered)
        # 对应应用未启动且未纳入/未待生效时不在缓存页展示（配置与手动设置完整保留，启动后自动恢复展示）
        visible = (not app_bound) or is_running or lk or covered
        inactive = bool(app_bound and not visible)
        real_path = os.path.realpath(src) if (exists or os.path.islink(src)) else src
        size_mib, today_mib = (stats.get(real_path, (0.0, 0.0))
                               if (exists or os.path.islink(src)) else (0.0, 0.0))
        on_partition = bool(apps._partition_mod() and apps._partition_mod().linked_partition(src))
        on_ram = on_partition or real_path == real_mnt or real_path.startswith(real_mnt + os.sep)
        # 当日写入归因：当前落在内存盘（共享卷或专有卷）则计入内存盘，真实磁盘侧（backing）回写计入磁盘
        if on_ram:
            ram_write_mib, disk_write_mib = today_mib, stats.get(t["backing"], (0.0, 0.0))[1]
        else:
            disk_write_mib, ram_write_mib = today_mib, stats.get(_linked_ram(apps, t), (0.0, 0.0))[1]
        migrate_rec = (bool(exists) and not on_ram and not running and size_mib >= 8.0)
        if lk:
            reason = "已链接到内存盘"
        elif covered:
            reason = "已随父目录纳入内存盘，独立开关不可用"
        elif not exists:
            reason = "源目录不存在"
        elif running:
            reason = "%s 运行中，退出后可链接" % t["app"]
        else:
            reason = ("智能发现 · 可链接到内存盘" if t["name"] in discovered
                      else "可链接到内存盘")
        pend = cfg.get("pending_links") if isinstance(cfg.get("pending_links"), dict) else {}
        pkey = t["key"] if t["key"] in pend else ("cleanup:" + t["key"] if ("cleanup:" + t["key"]) in pend else "")
        pending_want = bool(pend.get(pkey)) if pkey else None
        if pending_want is True:
            if running:
                reason = "已保存设置，%s 退出后自动生效" % t["app"]
            else:
                reason = "已保存设置，内存盘就绪/自动扩容后独立纳入（不依赖 Chrome）"
        elif pending_want is False:
            reason = "已保存设置，%s 退出后断开并还原" % t["app"]
        out.append({
            "id": t["key"], "key": t["key"], "name": t["name"],
            "title": t.get("title") or discovered.get(t["name"], {}).get("title")
                     or TARGET_TITLES.get(t["name"], t["name"]),
            "group": t["group"], "category": t.get("category") or _category_of(t["group"], t["name"]),
            "pending": pending_want is not None,
            "pending_want": bool(pending_want) if pending_want is not None else False,
            "policy": t["policy"],
            "linked": bool(lk or covered), "direct_link": bool(lk),
            "covered_by_parent": bool(covered), "exists": bool(exists),
            "running": bool(running), "app_running": bool(is_running),
            "visible": bool(visible), "inactive": bool(inactive),
            "reason": reason, "max_mib": t["max_mib"],
            "auto_clean": _effective_auto_clean(acfg, t["key"]),
            "size_mib": size_mib, "real_path": real_path, "on_ram": bool(on_ram),
            "disk_write_mib": disk_write_mib, "ram_write_mib": ram_write_mib,
            "proc_write_mib": (proc.get("by_app", {}).get(_proc_app_of_group(t["group"], t["name"]), {})).get("write_mib", 0.0),
            "proc_read_mib": (proc.get("by_app", {}).get(_proc_app_of_group(t["group"], t["name"]), {})).get("read_mib", 0.0),
            "proc_source": proc.get("source", "none"),
            "src_path": src,
            "src_display": src.replace(os.path.expanduser("~"), "~") if src.startswith(os.path.expanduser("~")) else src,
            "abs_path": real_path,
            "volume": "内存盘" if on_ram else "物理盘",
            "migrate_recommended": bool(migrate_rec),
            "project": (S.effective(cfg, t["key"]) if S else {
                "shutdown_writeback": t["policy"] == "writeback",
                "boot_restore": t["policy"] == "writeback",
                "deletable": True,
                "smart_writeback": True,
                "auto_clean": _effective_auto_clean(acfg, t["key"])}),
            "discovered": t["name"] in discovered,
            "source": discovered.get(t["name"], {}).get("source", ""),
        })
    # 已安装应用但尚未产生缓存的观测项（每应用仅 1 条主候选），不创建目录、不参与迁移
    if D:
        known_src = {os.path.realpath(x.get("src_path") or "") for x in out}
        for item in D.load_observations():
            if not isinstance(item, dict) or item.get("ready") or not item.get("primary"):
                continue
            p = os.path.abspath(str(item.get("path") or ""))
            if not p.startswith(os.path.expanduser("~") + os.sep) or os.path.realpath(p) in known_src:
                continue
            key = "observed_" + str(item.get("name") or os.path.basename(p))
            out.append({
                "id": key, "key": key, "name": item.get("name") or key,
                "title": item.get("title") or (os.path.basename(p) + " 缓存"),
                "group": "cache", "category": item.get("category") or "浏览器",
                "pending": False, "pending_want": False, "policy": "cache",
                "linked": False, "direct_link": False, "covered_by_parent": False,
                "exists": False, "running": False, "app_running": False,
                "visible": True, "inactive": False,
                "reason": "已安装应用 · 待产生缓存后自动纳入（智能发现）",
                "max_mib": 256, "auto_clean": True, "size_mib": 0.0,
                "real_path": p, "on_ram": False,
                "disk_write_mib": 0.0, "ram_write_mib": 0.0,
                "proc_write_mib": 0.0, "proc_read_mib": 0.0,
                "proc_source": "none", "src_path": p,
                "src_display": p.replace(os.path.expanduser("~"), "~"),
                "abs_path": p, "volume": "物理盘", "migrate_recommended": False,
                "project": {"shutdown_writeback": False, "boot_restore": False,
                            "deletable": True, "smart_writeback": True, "auto_clean": True},
                "discovered": True, "source": "installed_app_watch", "observed": True,
            })
            known_src.add(os.path.realpath(p))
    # CleanUp 为独立软件：逐项展示其目录链接状态，不与浏览器缓存混组
    W = _load("wb_ui_writeback", ".ram_writeback.py")
    if W:
        cup_titles = {
            "caches": "CleanUp 缓存",
            "http": "CleanUp 网络存储",
            "records": "CleanUp 记录（受保护）",
            "menu_history": "CleanUp 菜单历史",
        }
        cup_paths = []
        for t in W.TARGETS:
            if os.path.exists(t["src"]) or os.path.islink(t["src"]):
                cup_paths.append(os.path.realpath(t["src"]))
            for side in (t["ram"], t["backing"]):
                if os.path.isdir(side):
                    cup_paths.append(side)
        cup_stats = _cached_stats(cup_paths)
        for t in W.TARGETS:
            src, ram = t["src"], t["ram"]
            key = "cleanup:" + t["name"]
            lk = W.linked(src, ram)
            exists = os.path.isdir(src) or os.path.isfile(src)
            real_path = os.path.realpath(src) if (exists or os.path.islink(src)) else src
            size_mib, today_mib = (cup_stats.get(real_path, (0.0, 0.0))
                                   if (exists or os.path.islink(src)) else (0.0, 0.0))
            on_ram = real_path == real_mnt or real_path.startswith(real_mnt + os.sep)
            if on_ram:
                cup_ram_write, cup_disk_write = today_mib, cup_stats.get(t["backing"], (0.0, 0.0))[1]
            else:
                cup_disk_write, cup_ram_write = today_mib, cup_stats.get(t["ram"], (0.0, 0.0))[1]
            vals = (S.effective(cfg, key) if S else
                    {"shutdown_writeback": True, "boot_restore": True,
                     "deletable": t["name"] not in ("records", "menu_history"),
                     "smart_clean": t["name"] not in ("records", "menu_history"),
                     "smart_writeback": True})
            out.append({
                "id": key, "key": key, "name": key,
                "title": cup_titles.get(t["name"], "CleanUp · " + t["name"]),
                "group": CLEANUP_GROUP, "category": CLEANUP_GROUP, "policy": "writeback",
                "linked": bool(lk), "direct_link": bool(lk), "covered_by_parent": False,
                "exists": bool(exists or lk), "running": False,
                "app_running": False, "visible": True, "inactive": False,
                "reason": "已链接到内存盘" if lk else
                          "已关闭，缓存留在物理盘" if t["name"] in W.disabled_names() else
                          "源目录不存在" if not exists else "可链接到内存盘",
                "max_mib": 0, "auto_clean": _effective_auto_clean(acfg, key),
                "size_mib": size_mib, "real_path": real_path, "on_ram": bool(on_ram),
                "disk_write_mib": cup_disk_write, "ram_write_mib": cup_ram_write,
                "proc_write_mib": (proc.get("by_app", {}).get("cleanup", {})).get("write_mib", 0.0),
                "proc_read_mib": (proc.get("by_app", {}).get("cleanup", {})).get("read_mib", 0.0),
                "proc_source": proc.get("source", "none"),
                "src_path": src,
                "abs_path": real_path,
                "volume": "内存盘" if on_ram else "物理盘",
                "migrate_recommended": False, "project": vals,
                "discovered": False, "source": "",
            })
    return {"links": out, "count": len(out),
            "linked_count": sum(1 for x in out if x["linked"]),
            "hidden_count": sum(1 for x in out if not x.get("visible", True))}


def link_action(action, key):
    """白名单逐项链接/断开：委托 .ram_apps.py migrate/rollback --only。"""
    apps = _apps()
    if not apps:
        return {"ok": False, "action": action, "key": key, "error": "引擎不可用"}
    if key.startswith("cleanup:"):
        name = key[len("cleanup:"):]
        W = _load("wb_ui_writeback", ".ram_writeback.py")
        if not W or name not in {t["name"] for t in W.TARGETS}:
            return {"ok": False, "action": action, "key": key, "error": "unknown link id"}
        flag = "--migrate" if action == "link" else "--rollback"
        try:
            r = subprocess.run(
                [sys.executable, "-I", "-B", os.path.join(HERE, ".ram_writeback.py"),
                 flag, "--only", name],
                capture_output=True, text=True, timeout=180)
        except subprocess.TimeoutExpired:
            return {"ok": False, "action": action, "key": key, "error": "操作超时"}
        ok = r.returncode == 0
        err = ((r.stderr or "") or (r.stdout or "")).strip().splitlines()
        return {"ok": ok, "action": action, "key": key, "name": key,
                "error": "" if ok else (err[-1][:160] if err else "操作失败")}
    by = {t["key"]: t for t in apps.TARGETS}
    t = by.get(key)
    if t is None:
        return {"ok": False, "action": action, "key": key, "error": "unknown link id"}
    parent = _parent_covered_target(t, apps)
    S = _settings()
    if S:
        # 缓存页手动操作即视为用户明确意愿，写入 manual 覆盖表，后续智能推荐不得改写
        try:
            S.set_smart_manual(key, action == "link")
        except Exception:
            pass
    if action == "link":
        if apps.linked(t["src"], t["ram"]):
            return {"ok": True, "action": action, "key": key, "name": t["name"]}
        if not (os.path.isdir(t["src"]) or os.path.isfile(t["src"])):
            return {"ok": False, "action": action, "key": key, "error": "源目录不存在"}
        if apps.app_running(t["app"]):
            if S:
                S.set_pending_link(key, True)
            return {"ok": True, "action": action, "key": key, "name": t["name"],
                    "deferred": True, "message": "已保存设置，退出 %s 后自动链接到内存盘" % t["app"]}
        # 未挂载/容量不足：持久保存期望状态并申请扩容，不再报错回弹成未勾选
        if not apps.ram_mounted():
            if S:
                S.set_pending_link(key, True)
            try:
                apps.trigger_ram_ensure()
            except Exception:
                pass
            return {"ok": True, "action": action, "key": key, "name": t["name"],
                    "deferred": True, "message": "已保存设置：内存盘未就绪，就绪后自动纳入"}
        try:
            short, need_mib, avail_mib = apps.capacity_short(t)
        except Exception:
            short, need_mib, avail_mib = False, 0.0, 0.0
        if short:
            if S:
                S.set_pending_link(key, True)
            floor, over, cap = 0, False, 0
            try:
                req = apps.request_capacity(extra_target=t)
                apps.trigger_ram_ensure()
                floor = int(req.get("floor_mib") or 0)
                over = bool(req.get("over_cap"))
                cap = int(req.get("cap_mib") or 0)
            except Exception:
                pass
            chrome_note = "（自动扩容，不需等待 Chrome 或其它程序退出）"
            if over:
                msg = ("内存盘容量不足（需 %.1f MiB，可用 %.1f MiB）：已保存为待生效，但所需容量超过自动扩容上限 %d MiB，"
                       "请减少同时纳入的目录或在设置页调大容量档位" % (need_mib, avail_mib, cap))
            else:
                msg = ("内存盘容量不足（需 %.1f MiB，可用 %.1f MiB）：已保存设置，%s扩容完成后自动纳入%s"
                       % (need_mib, avail_mib, ("已申请扩到 %d MiB，" % floor) if floor else "", chrome_note))
            return {"ok": True, "action": action, "key": key, "name": t["name"],
                    "deferred": True, "floor_mib": floor, "message": msg}
        if parent is not None:
            # 用户独立勾选子目录：先断开父目录整体链接，再单独迁移子目录
            if apps.rollback(only_names=[parent["name"]]) != 0:
                return {"ok": False, "action": action, "key": key,
                        "error": "断开父目录 %s 失败" % parent["name"]}
    else:
        if parent is not None:
            return {"ok": False, "action": action, "key": key, "error": "请先断开父目录链接"}
        if not apps.linked(t["src"], t["ram"]):
            if S:
                S.clear_pending_link(key)
            try:
                apps.release_capacity()
            except Exception:
                pass
            return {"ok": True, "action": action, "key": key, "name": t["name"]}
        if apps.app_running(t["app"]):
            if S:
                S.set_pending_link(key, False)
            return {"ok": True, "action": action, "key": key, "name": t["name"],
                    "deferred": True, "message": "已保存设置，退出 %s 后断开并还原" % t["app"]}
    import subprocess
    flag = "--migrate" if action == "link" else "--rollback"
    want = "MIGRATED" if action == "link" else "RESTORED"
    try:
        r = subprocess.run(
            [sys.executable, "-I", "-B", os.path.join(HERE, ".ram_apps.py"),
             flag, "--only", t["name"]],
            capture_output=True, text=True, timeout=180)
    except subprocess.TimeoutExpired:
        if S:
            S.set_pending_link(key, action == "link")
        return {"ok": True, "action": action, "key": key, "name": t["name"],
                "deferred": True,
                "message": ("迁移超时：已保存设置，由守护后台重试" if action == "link"
                            else "还原超时：已保存设置，由守护后台重试")}
    out = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
    ok = r.returncode == 0 and want in (r.stdout or "")
    if not ok:
        err = next((ln for ln in out.splitlines() if ln.strip()), "操作失败")
        if action == "link" and ("SKIP capacity" in out or "SKIP running" in out
                                 or "内存盘未挂载" in out or "另一实例" in out):
            if S:
                S.set_pending_link(key, True)
            floor = 0
            if "SKIP capacity" in out:
                try:
                    floor = int(apps.request_capacity(extra_target=t).get("floor_mib") or 0)
                    apps.trigger_ram_ensure()
                except Exception:
                    floor = 0
            return {"ok": True, "action": action, "key": key, "name": t["name"],
                    "deferred": True, "floor_mib": floor,
                    "message": "已保存设置：%s%s" % (err[:120], "（扩容完成后自动纳入）" if floor else "（条件满足后自动纳入）")}
        return {"ok": False, "action": action, "key": key, "error": err[:160]}
    if S:
        S.clear_pending_link(key)
    try:
        apps.release_capacity()
    except Exception:
        pass
    return {"ok": True, "action": action, "key": key, "name": t["name"]}


HOME = os.path.expanduser("~")
RAM_HOME = os.environ.get("WB_RAM_HOME", os.path.join(HOME, "Library", "Application Support", "RAMCacheManager"))
LOGIN_LABEL = "local.wb.ram-monitor"
LOGIN_AGENT = os.environ.get("WB_RAM_LOGIN_AGENT",
                             os.path.join(HOME, "Library", "LaunchAgents", LOGIN_LABEL + ".plist"))
LOGIN_TPL = os.environ.get("WB_RAM_LOGIN_TPL",
                           os.path.normpath(os.path.join(HERE, "..", "LaunchAgents", LOGIN_LABEL + ".plist")))
DEFAULT_APP = os.path.normpath(os.path.join(HERE, "..", "build", "Release", "RAMCacheManager.app"))
APP_BUNDLE = os.environ.get("WB_RAM_APP_BUNDLE", DEFAULT_APP)


def _login_expected_program():
    return os.path.normpath(os.path.join(APP_BUNDLE, "Contents", "MacOS", "RAMCacheManager"))


def _launchctl(*args, timeout=8):
    if os.environ.get("WB_RAM_LOGIN_NO_LAUNCHCTL") == "1":
        return 1, "launchctl disabled by test env"
    import subprocess
    try:
        r = subprocess.run(["/bin/launchctl"] + list(args),
                           capture_output=True, text=True, timeout=timeout)
        return r.returncode, ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
    except Exception as e:
        return 1, str(e)


def login_status():
    """只读返回开机自启配置与加载状态。"""
    import plistlib
    enabled = os.path.isfile(LOGIN_AGENT)
    program = ""
    if enabled:
        try:
            with open(LOGIN_AGENT, "rb") as f:
                program = (plistlib.load(f).get("ProgramArguments") or [""])[0]
        except Exception:
            program = ""
    uid = str(os.getuid())
    loaded_rc, _ = _launchctl("print", "gui/%s/%s" % (uid, LOGIN_LABEL))
    return {
        "enabled": enabled,
        "correct": bool(program and os.path.normpath(program) == _login_expected_program()),
        "loaded": loaded_rc == 0,
        "label": LOGIN_LABEL,
        "path": LOGIN_AGENT,
        "program": program,
        "expected": _login_expected_program(),
    }


def login_action(action):
    """写入/移除本机 LaunchAgent；launchctl 受沙箱拒绝时保留持久配置并返回 warning。"""
    import plistlib
    if action not in ("enable", "disable"):
        return {"ok": False, "error": "unknown login action"}
    uid = str(os.getuid())
    warnings = []
    if action == "disable":
        rc, err = _launchctl("bootout", "gui/%s/%s" % (uid, LOGIN_LABEL))
        if rc != 0:
            rc2, _ = _launchctl("unload", LOGIN_AGENT)
            if rc2 != 0 and os.path.exists(LOGIN_AGENT):
                warnings.append("launchctl 卸载失败（下次登录生效）")
        try:
            if os.path.isfile(LOGIN_AGENT):
                os.unlink(LOGIN_AGENT)
        except OSError as e:
            return {"ok": False, "error": "删除开机自启配置失败：%s" % e}
        st = login_status()
        st.update({"ok": True, "action": action, "warning": "；".join(warnings)})
        return st
    if not os.path.isfile(LOGIN_TPL):
        return {"ok": False, "error": "缺少 LaunchAgent 模板：%s" % LOGIN_TPL}
    try:
        with open(LOGIN_TPL, "rb") as f:
            raw = f.read()
        text = raw.decode("utf-8")
        app_dir = os.path.dirname(APP_BUNDLE)
        text = text.replace("__APP__", app_dir).replace("__HOME__", HOME)
        data = plistlib.loads(text.encode("utf-8"))
        data["ProgramArguments"] = [_login_expected_program()]
        os.makedirs(os.path.dirname(LOGIN_AGENT), exist_ok=True)
        tmp = LOGIN_AGENT + ".tmp.%d" % os.getpid()
        with open(tmp, "wb") as f:
            f.write(plistlib.dumps(data))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, LOGIN_AGENT)
    except Exception as e:
        return {"ok": False, "error": "写入开机自启配置失败：%s" % e}
    _launchctl("bootout", "gui/%s/%s" % (uid, LOGIN_LABEL))
    rc, err = _launchctl("bootstrap", "gui/%s" % uid, LOGIN_AGENT)
    if rc != 0:
        rc2, _ = _launchctl("load", LOGIN_AGENT)
        if rc2 != 0:
            warnings.append("当前会话 launchctl 拒绝注册（rc=%d），下次登录自动生效" % rc)
    st = login_status()
    st.update({"ok": True, "action": action, "warning": "；".join(warnings)})
    return st


CHROME_SUBS_CROOT = ("Cache", "Code Cache", "GPUCache", "DawnGraphiteCache", "DawnWebGPUCache")
CHROME_SUBS_LROOT = ("Cache", "Code Cache")
CHROME_PROFILE_STATE = os.environ.get("WB_RAM_PROFILE_STATE",
                                      os.path.join(RAM_HOME, "logs", "chrome_profiles.disabled"))
SOCIAL_ACCOUNT_STATE = os.environ.get("WB_RAM_SOCIAL_ACCOUNTS",
                                      os.path.join(RAM_HOME, "social_accounts.disabled"))
EXT_DIR = os.path.normpath(os.path.join(HERE, "..", "Scripts", "Chrome缓存状态扩展"))


def _read_lines(path):
    if not os.path.isfile(path):
        return []
    try:
        with open(path, encoding="utf-8") as f:
            return [ln.strip() for ln in f if ln.strip()]
    except OSError:
        return []


def _write_lines(path, lines):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp.%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as f:
        for ln in lines:
            f.write(ln + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _chrome_profile_names():
    import re
    pattern = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]*$")
    croot = os.path.join(HOME, "Library", "Application Support", "Google", "Chrome")
    lroot = os.path.join(HOME, "Library", "Caches", "Google", "Chrome")
    names = set()
    for base, need_prefs in ((croot, True), (lroot, False)):
        try:
            for d in os.listdir(base):
                if not pattern.match(d) or d.startswith(("Ident-", "System")):
                    continue
                p = os.path.join(base, d)
                if not os.path.isdir(p) or os.path.islink(p):
                    continue
                if need_prefs and not os.path.isfile(os.path.join(p, "Preferences")):
                    continue
                names.add(d)
        except OSError:
            pass
    return (["Default"] if "Default" in names else []) + sorted(n for n in names if n != "Default")


def _is_ram_symlink(path, target=None):
    if not os.path.islink(path):
        return False
    real = os.path.realpath(path)
    root = os.path.realpath((target or MNT).rstrip("/"))
    return real == root or real.startswith(root + os.sep)


def plugin_status():
    """Chrome 状态扩展与 HUD 服务状态，仅提示，不阻断缓存软链。"""
    import urllib.request
    manifest = os.path.join(EXT_DIR, "manifest.json")
    manifest_ok = os.path.isfile(manifest)
    version = ""
    if manifest_ok:
        try:
            version = json.load(open(manifest, encoding="utf-8")).get("version", "")
        except Exception:
            pass
    hud_ok = False
    try:
        with urllib.request.urlopen("http://127.0.0.1:18923/metrics", timeout=1.2) as r:
            hud_ok = r.status == 200
    except Exception:
        pass
    return {
        "installed": bool(manifest_ok and hud_ok),
        "manifest_ok": manifest_ok,
        "hud_ok": hud_ok,
        "version": version,
        "path": EXT_DIR,
        "install_command": "bash Scripts/内存盘.command ext",
        "hint": ("Chrome 多空间实时指标需加载「RAMcache 状态」扩展："
                 "终端执行 bash Scripts/内存盘.command ext 后，在 chrome://extensions 启用；"
                 "未安装不影响各空间缓存独立开关。"),
    }


SUB_KIND_DESC = {
    "Cache": "HTTP 页面与资源缓存（HTML / JS / CSS / 图片）",
    "Code Cache": "V8 编译后的脚本字节码缓存",
    "GPUCache": "GPU 着色器与图形资源缓存",
    "DawnGraphiteCache": "Dawn 图形管线缓存",
    "DawnWebGPUCache": "Dawn WebGPU 管线缓存",
    "Shared Dictionary": "HTTP 压缩字典缓存",
    "attach": "聊天图片与文件附件（媒体缓存）",
    "video": "聊天视频缓存",
    "log": "应用运行日志（可再生）",
    "logs": "应用运行日志（可再生）",
    "emoticon": "表情资源缓存",
    "Persist": "表情持久化缓存",
    "PersistStore": "表情存储缓存",
    "ThumbStore": "表情缩略图缓存",
    "Sns": "朋友圈预览缓存",
    "Message": "聊天消息预览缓存",
    "WeAppIcon": "小程序图标缓存",
    "Pic": "QQ 图片缓存",
    "Video": "QQ 视频缓存",
    "Emoji": "QQ 表情缓存",
    "avatar": "QQ 头像缓存",
    "WeatherBgCache": "天气背景缓存",
    "PokeFace": "戳一戳表情缓存",
}


def _sub_description(name, rel=""):
    """按目录名/路径给出可读的内容说明（只读推断，不扫描文件类型）。"""
    for token in (name, rel.rsplit("/", 1)[-1] if rel else ""):
        if token in SUB_KIND_DESC:
            return SUB_KIND_DESC[token]
    low = (name + " " + rel).lower()
    if "cache" in low:
        return "应用可再生缓存目录（HTML/资源/字节码等）"
    if "log" in low or "xlog" in low:
        return "应用运行日志目录（可再生）"
    if "media" in low or "attach" in low or "video" in low:
        return "媒体附件缓存（图片/视频/文件）"
    return "应用自动生成的缓存/日志目录"


FIXED_RESOURCE_TOKENS = ("avatar", "emoticon", "emoji", "persist", "thumbstore",
                         "weappicon", "pokeface", "sticker", "portrait", "icon")
_EXT_KIND = {
    "image": (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".heic", ".avif", ".tiff"),
    "video": (".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi", ".flv"),
    "compiled": (".o", ".obj", ".a", ".so", ".dylib", ".class", ".jar", ".dex",
                 ".swiftmodule", ".swiftdoc", ".pdb", ".ilk", ".pyc", ".wasm", ".map"),
    "log": (".log", ".xlog", ".trace", ".txt"),
    "audio": (".mp3", ".m4a", ".aac", ".wav", ".ogg"),
    "archive": (".zip", ".tar", ".gz", ".crx", ".pak", ".br"),
}
_KIND_LABEL = {"image": "图片缓存", "video": "视频缓存", "compiled": "编译缓存",
               "log": "运行日志", "audio": "音频缓存", "archive": "打包资源",
               "http": "HTTP 缓存", "other": "其它文件"}
_SUB_SCAN_CACHE = {}


def _sub_scan(path, limit=120):
    """只读限深扫描子目录内文件类型分布（120 文件上限，60s 内存缓存）。"""
    if not path or not os.path.isdir(path):
        return 0, "", ""
    rp = os.path.realpath(path)
    try:
        sig = (int(os.stat(rp).st_mtime), os.stat(rp).st_size)
    except OSError:
        return 0, "", ""
    cached = _SUB_SCAN_CACHE.get(rp)
    if cached and time.time() - cached[0] < 60 and cached[1] == sig:
        return cached[2]
    exts, kinds, count = {}, {}, 0
    stack = [(rp, 0)]
    while stack and count < limit:
        cur, depth = stack.pop()
        try:
            with os.scandir(cur) as it:
                for e in it:
                    if count >= limit:
                        break
                    if e.name.startswith(".") or e.name in ("__pycache__", ".Trashes"):
                        continue
                    try:
                        if e.is_symlink():
                            continue
                        if e.is_dir(follow_symlinks=False):
                            if depth < 2:
                                stack.append((e.path, depth + 1))
                            continue
                        if not e.is_file(follow_symlinks=False):
                            continue
                        count += 1
                        ext = os.path.splitext(e.name)[1].lower()
                        if e.name.startswith(("data_", "f_")) or e.name == "index" and not ext:
                            ext = "http-cache"
                            kind = "http"
                        else:
                            kind = next((k for k, candidates in _EXT_KIND.items() if ext in candidates), "other")
                        exts[ext or "(无扩展名)"] = exts.get(ext or "(无扩展名)", 0) + 1
                        kinds[kind] = kinds.get(kind, 0) + 1
                    except OSError:
                        continue
        except OSError:
            continue
    top_ext = " · ".join("%s %d%%" % (k, v * 100 // max(1, count))
                         for k, v in sorted(exts.items(), key=lambda kv: -kv[1])[:3])
    top_kind = " · ".join("%s %d%%" % (_KIND_LABEL[k], v * 100 // max(1, count))
                          for k, v in sorted(kinds.items(), key=lambda kv: -kv[1])[:2])
    res = (count, top_ext, top_kind)
    if len(_SUB_SCAN_CACHE) > 512:
        _SUB_SCAN_CACHE.clear()
    _SUB_SCAN_CACHE[rp] = (time.time(), sig, res)
    return res


def _sub_eligibility(name, rel, file_count, top_kind):
    """判断该目录是否适合纳入内存盘：头像/表情/图标等固定资源一律排除。"""
    low = (name or "").lower()
    low_rel = (rel or "").lower()
    if any(tok in low for tok in FIXED_RESOURCE_TOKENS):
        return False, "识别为头像/表情/图标等固定资源，需常驻物理盘，不纳入内存盘"
    if ("/msg/" in low_rel or "/nt_data/" in low_rel) and any(
            tok in low_rel for tok in ("attach", "pic", "video", "voice", "file")):
        return False, "识别为聊天附件/用户媒体，属不可再生用户数据，不纳入内存盘"
    if "cache" in low or "attach" in low or "video" in low or "pic" in low or "log" in low:
        label = ("编译缓存" if "code cache" in low or "compiled" in top_kind.lower()
                 else "图片缓存" if "图片" in top_kind
                 else "视频缓存" if "视频" in top_kind
                 else "HTTP 缓存" if "HTTP" in top_kind
                 else "运行日志" if "log" in low or "日志" in top_kind
                 else "可再生缓存")
        return True, "识别为%s（%s），可按需重建，适合纳入内存盘" % (label, top_kind or "目录名语义")
    if file_count > 0 and ("图片缓存" in top_kind or "视频缓存" in top_kind or "编译缓存" in top_kind):
        return True, "扫描为%s，可再生，适合纳入内存盘" % top_kind
    return False, "未识别为可再生缓存，保守留在物理盘"


def _sub_stats(path, backing, ram, on_ram, real_mnt):
    """单个子目录的 (占用 MiB, 当日写真实磁盘 MiB, 当日写内存盘 MiB)。

    当日写入为 mtime 口径估算；已链到内存盘时，磁盘侧只统计 backing 回写，
    不把 stale ram 目录或 backing 副本重复计入另一侧。
    """
    rp = os.path.realpath(path) if (os.path.exists(path) or os.path.islink(path)) else path
    is_ram = (rp == real_mnt or rp.startswith(real_mnt + os.sep)
              or ".wx_ramdisk" in rp.split(os.sep))
    paths = [rp]
    if backing and os.path.isdir(backing):
        paths.append(backing)
    if ram and os.path.isdir(ram) and not is_ram:
        paths.append(ram)
    st = _cached_stats(paths)
    size_mib, today = st.get(rp, (0.0, 0.0))
    if is_ram:
        return size_mib, st.get(backing, (0.0, 0.0))[1] if backing else 0.0, today
    return size_mib, today, st.get(ram, (0.0, 0.0))[1] if ram else 0.0


def _identity_write_stats(paths):
    """按路径当前真实落点汇总当日写入：(真实磁盘 MiB, 内存盘 MiB)。

    共享卷（$MNT）与社交容器内 .wx_ramdisk 均归入内存盘；其余归入真实磁盘。
    同一路径去重，避免重复计数；只读统计，60s 缓存复用 _cached_stats。
    """
    real_mnt = os.path.realpath(MNT)
    seen, collect = set(), []
    for p in paths:
        if not p or p in seen:
            continue
        seen.add(p)
        rp = os.path.realpath(p) if (os.path.exists(p) or os.path.islink(p)) else p
        on_ram = (rp == real_mnt or rp.startswith(real_mnt + os.sep)
                  or ".wx_ramdisk" in rp.split(os.sep))
        collect.append((rp, on_ram))
    stats = _cached_stats([rp for rp, _ in collect])
    disk = ram = 0.0
    for rp, on_ram in collect:
        today = stats.get(rp, (0.0, 0.0))[1]
        if on_ram:
            ram += today
        else:
            disk += today
    return round(disk, 2), round(ram, 2)


_MONTH_CACHE_RE = re.compile(r"(^|/)cache/\d{4}-\d{2}/")

# 同类型社交账号的统一分类清单（账户内相对路径；cache/*/ 匹配任意月份目录）。
# 目的：同一款应用在不同账号、不同月份下展示完全一致的可设置项，避免“同样微信目录不一样”。
SOCIAL_REL_CATALOG = {
    "wechat": (
        "msg/attach", "msg/video",
        "cache/*/Sns", "cache/*/Emoticon", "cache/*/Message", "cache/*/WeAppIcon",
        "business/emoticon/Persist", "business/emoticon/PersistStore",
        "business/emoticon/ThumbStore",
    ),
    "qq": (
        "nt_data/Pic", "nt_data/Video", "nt_data/Emoji", "nt_data/avatar", "nt_data/log",
    ),
}


def _canon_social_rel(rel):
    """把按月目录 cache/YYYY-MM/X 归一为 cache/*/X，使设置跨月持续生效。"""
    return _MONTH_CACHE_RE.sub(r"\1cache/*/", str(rel or ""))


def _manual_lookup(manual, sid, key, canon=None):
    """读取用户手动设置：先精确匹配，再兼容旧按月/旧键（归一后相等）。"""
    t = sid + "|" + key
    if isinstance(manual, dict) and t in manual:
        return bool(manual[t])
    if not canon or not isinstance(manual, dict):
        return None
    target = canon(key)
    vals = []
    pre = sid + "|"
    for k, v in manual.items():
        if not isinstance(k, str) or not k.startswith(pre):
            continue
        if canon(k[len(pre):]) == target:
            vals.append(bool(v))
    if not vals:
        return None
    return any(vals)


def identities_data():
    """逐空间/逐账户枚举 Chrome 多空间与 QQ/微信多账户（只读）。"""
    out = []
    S = _settings()
    cfg = S.load() if S else _auto_clean_cfg()
    chrome_profiles = cfg.get("chrome_profiles", {})
    social_accounts = cfg.get("social_accounts", {})
    sub_disabled = cfg.get("subfolder_disabled") or {}
    if not isinstance(sub_disabled, dict):
        sub_disabled = {}
    seen_subs = set(cfg.get("smart_seen") or [])
    manual_subs = cfg.get("smart_update_manual") or {}
    if not isinstance(manual_subs, dict):
        manual_subs = {}
    rec_subs = _smart_recommend_map()
    real_mnt = os.path.realpath(MNT)
    proc = _proc_io_summary()
    croot = os.path.join(HOME, "Library", "Application Support", "Google", "Chrome")
    lroot = os.path.join(HOME, "Library", "Caches", "Google", "Chrome")
    for prof in _chrome_profile_names():
        identity_enabled = bool(chrome_profiles.get(prof, prof == "Default"))
        cparts = [(os.path.join(croot, prof, s), "croot", s) for s in CHROME_SUBS_CROOT
                  if os.path.isdir(os.path.join(croot, prof))]
        ldir = os.path.join(lroot, prof)
        lparts = [(os.path.join(ldir, s), "lroot", s) for s in CHROME_SUBS_LROOT
                  if os.path.isdir(ldir) or prof == "Default"]
        parts = [p for p, _, _ in cparts + lparts]
        total = len(parts)
        linked_count = sum(1 for p in parts if _is_ram_symlink(p))
        linked = total > 0 and linked_count == total
        running = False
        try:
            apps = _apps()
            if apps:
                running = apps.app_running("Chrome")
        except Exception:
            pass
        disp = _chrome_profile_display(prof)
        title = ("Chrome 默认空间" if disp == "Default" else "Chrome · %s（默认）" % disp) \
            if prof == "Default" else "Chrome · " + disp
        write_paths = []
        for p in parts:
            write_paths.append(p)
            bak = os.path.join(os.path.dirname(p), "." + os.path.basename(p) + ".wb_disk_backup")
            if os.path.isdir(bak):
                write_paths.append(bak)
        disk_write_mib, ram_write_mib = _identity_write_stats(write_paths)
        cid = "chrome:" + prof
        disabled_subs = set(sub_disabled.get(cid) or [])
        sub_links = []
        for p, base, sub in cparts + lparts:
            skey = base + ":" + sub
            is_lk = _is_ram_symlink(p)
            bak = os.path.join(os.path.dirname(p), "." + sub + ".wb_disk_backup")
            size_mib, d_write, r_write = _sub_stats(p, bak, None, is_lk, real_mnt)
            desc = _sub_description(sub)
            fc, top_ext, top_kind = _sub_scan(p)
            eligible, why = _sub_eligibility(sub, "", fc, top_kind)
            token = cid + "|" + skey
            m = manual_subs.get(token)
            if m is not None:
                sub_enabled = bool(m)  # 用户手动勾选永远优先，固定资源也可手动纳入
            elif token in seen_subs:
                sub_enabled = (skey not in disabled_subs) and eligible
            else:
                rec = rec_subs.get(token)
                sub_enabled = (bool(rec) if rec is not None else True) and eligible
                _NEW_SUB_DEFAULTS[token] = not sub_enabled
                if sub_enabled:
                    disabled_subs.discard(skey)
                else:
                    disabled_subs.add(skey)
            sub_links.append({
                "key": skey, "name": sub, "short": sub, "base": base,
                "path": p.replace(HOME, "~"), "abs_path": p, "description": desc,
                "size_mib": size_mib, "disk_write_mib": d_write, "ram_write_mib": r_write,
                "file_count": fc, "file_types": top_ext, "kind_summary": top_kind,
                "ram_eligible": eligible, "eligibility_reason": why,
                "linked": is_lk, "enabled": sub_enabled,
                "exists": os.path.exists(p) or os.path.islink(p),
                "tooltip": "%s（%s）\n%s\n内容说明：%s\n扫描结果：%d 个文件，%s（%s）\n纳入判断：%s\n当前占用 %s · 当日写磁盘 %s · 当日写内存盘 %s\n%s%s" % (
                    sub, "内存盘" if is_lk else "物理盘", p.replace(HOME, "~"),
                    desc, fc, top_ext or "未扫描到普通文件", top_kind or "未知类型", why,
                    fmt_mib(size_mib), fmt_mib(d_write), fmt_mib(r_write),
                    "已开启走内存盘" if sub_enabled else "已关闭，留在物理盘",
                    _smart_hint(cid, skey)),
            })
        out.append({
            "id": cid, "kind": "chrome", "root": "chrome", "name": prof,
            "display_name": disp, "category": "浏览器",
            "title": title,
            "enabled": identity_enabled, "linked": linked, "linked_count": linked_count,
            "target_count": total, "exists": True, "running": running,
            "visible": bool(running or linked_count > 0),
            "inactive": bool(not (running or linked_count > 0)),
            "disk_write_mib": disk_write_mib, "ram_write_mib": ram_write_mib,
            "proc_write_mib": (proc.get("by_app", {}).get("chrome", {})).get("write_mib", 0.0),
            "proc_read_mib": (proc.get("by_app", {}).get("chrome", {})).get("read_mib", 0.0),
            "proc_source": proc.get("source", "none"),
            "path": os.path.join(croot, prof),
            "sub_links": sub_links,
            "partition": os.path.join(MNT, "Default/Default" if prof == "Default"
                                      else "ChromeProfiles/" + prof.replace(" ", "_").replace("/", "_")),
            "reason": ("已纳入内存盘" if linked else
                       "已关闭，缓存留在物理盘" if not identity_enabled else
                       "Chrome 运行中，退出后可切换" if running else "可开启独立空间缓存"),
            "auto_clean": _effective_auto_clean(
                cfg.get("auto_clean", _auto_clean_cfg()), "chrome:" + prof),
            "project": (S.effective(cfg, "chrome:" + prof) if S else
                        {"shutdown_writeback": False, "boot_restore": False,
                         "deletable": True, "auto_clean": True}),
        })
    social = _load("wb_ui_social", ".ram_social.py")
    if social:
        try:
            social_roots = list(social.roots())
            try:
                exact_run = social.exact_running_map(social_roots)
            except Exception:
                exact_run = {}
            for r in social_roots:
                rkey, data_root = r["key"], r["data_root"]
                if not os.path.isdir(data_root):
                    continue
                # 多账号微信不能按通用应用名判定运行中：逐身份精确匹配，未启动的身份不得显示运行中
                running = bool(exact_run.get(rkey, False))
                mounted = social.mounted(r["mount"])
                targets = [(rel, kind) for rel, kind in social.plan_targets(r, include_disabled=True)
                           if not rel.startswith("@")]
                accs = [a for a in social.user_dirs(r)
                        if not a.startswith(".") and "/" not in a and a not in (".", "..")]
                by_acc = {}
                for acc in accs:
                    rels = []
                    for rel, kind in targets:
                        if rel == acc or rel.startswith(acc + "/"):
                            rels.append((rel, kind))
                    by_acc[acc] = rels
                # 规范分类清单：固定目录表优先，再并入其它账号发现的额外目录
                order = list(SOCIAL_REL_CATALOG.get(r["kind"], ()))
                for acc in accs:
                    for rel, _k in by_acc[acc]:
                        suffix = rel[len(acc) + 1:] if rel.startswith(acc + "/") else rel
                        cs = _canon_social_rel(suffix)
                        if cs not in order:
                            order.append(cs)
                if not order:
                    order = list(SOCIAL_REL_CATALOG.get(r["kind"], ()))
                for acc in accs:
                    rels = by_acc.get(acc, [])
                    grouped = {}
                    for rel, kind in rels:
                        suffix = rel[len(acc) + 1:] if rel.startswith(acc + "/") else rel
                        grouped.setdefault(_canon_social_rel(suffix), []).append((rel, kind))
                    sid = "social:" + rkey + ":" + acc
                    prefix = "微信" if r["kind"] == "wechat" else "QQ"
                    # 历史设置可能保存按月实际路径（cache/YYYY-MM/X）或规范通配键，统一归一后比较
                    disabled_subs = {_canon_social_rel(x) for x in (sub_disabled.get(sid) or [])}
                    sub_links = []
                    computed = []
                    for suffix in order:
                        actual = grouped.get(suffix, [])
                        key = acc + "/" + suffix
                        links = [social.is_linked(social.resolve_target(r, rel), rel)
                                 for rel, _k in actual]
                        is_lk = bool(links) and all(links)
                        name = suffix.rsplit("/", 1)[-1]
                        short = name[:26]
                        desc = _sub_description(name, suffix)
                        if actual:
                            size_mib, d_write, r_write, fc = 0.0, 0.0, 0.0, 0
                            exts, kinds, elig_any, why = [], "", False, ""
                            paths = []
                            for rel, _k in actual:
                                p = social.resolve_target(r, rel)
                                paths.append(p)
                                sz, dw, rw = _sub_stats(
                                    p, social.backing_of(r, rel), social.ram_of(r, rel),
                                    social.is_linked(p, rel), real_mnt)
                                size_mib += sz
                                d_write += dw
                                r_write += rw
                                fci, te, tk = _sub_scan(p)
                                fc += fci
                                if te:
                                    exts.append(te)
                                if tk:
                                    kinds = tk
                                el, wy = _sub_eligibility(name, rel, fci, tk)
                                elig_any = elig_any or el
                                if wy and not why:
                                    why = wy
                            exists = any(os.path.exists(p) or os.path.islink(p) for p in paths)
                            abs_path = paths[0]
                            disp_path = abs_path.replace(HOME, "~")
                            top_ext = ", ".join(dict.fromkeys(exts))
                            top_kind = kinds or "未知类型"
                            eligible, why = elig_any, why or "可纳入内存盘"
                            rel_note = "\n".join("· " + p.replace(HOME, "~") for p in paths)
                        else:
                            size_mib = d_write = r_write = 0.0
                            fc = 0
                            top_ext = ""
                            top_kind = "当前账号暂无此目录"
                            exists = False
                            eligible, why = True, "当前账号暂无此目录；勾选设置会保留，目录出现后自动生效"
                            abs_path = os.path.join(data_root, acc)
                            disp_path = os.path.join("~", os.path.relpath(abs_path, HOME),
                                                     suffix.replace("cache/*", "cache/<YYYY-MM>"))
                            rel_note = "· " + disp_path
                        token = sid + "|" + key
                        m = _manual_lookup(manual_subs, sid, key, _canon_social_rel)
                        if m is not None:
                            sub_enabled = bool(m)  # 用户手动设置永远优先，不随智能分析/跨月变化
                        elif token in seen_subs:
                            sub_enabled = (key not in disabled_subs) and eligible and bool(actual)
                        else:
                            # 兼容旧版按“实际月份路径”记录的设置：只要任一旧键已初始化，就沿用其状态
                            legacy_flags = []
                            for rel, _k in actual:
                                if (sid + "|" + rel) in seen_subs:
                                    el_r, _w = _sub_eligibility(name, rel, 0, "")
                                    legacy_flags.append((_canon_social_rel(rel) not in disabled_subs) and el_r)
                            if legacy_flags:
                                sub_enabled = any(legacy_flags)
                            else:
                                rec = rec_subs.get(token)
                                if rec is None and actual:
                                    legacy_recs = [rec_subs.get(sid + "|" + rel) for rel, _k in actual
                                                   if rec_subs.get(sid + "|" + rel) is not None]
                                    rec = any(legacy_recs) if legacy_recs else None
                                sub_enabled = ((bool(rec) if rec is not None else True)
                                               and eligible and bool(actual))
                            _NEW_SUB_DEFAULTS[token] = not sub_enabled
                            if sub_enabled:
                                disabled_subs.discard(key)
                            else:
                                disabled_subs.add(key)
                        computed.append((bool(actual), bool(sub_enabled), bool(is_lk)))
                        sub_links.append({
                            "key": key, "name": name, "short": short, "base": "social",
                            "rels": [rel for rel, _k in actual],
                            "path": disp_path, "abs_path": abs_path, "description": desc,
                            "size_mib": size_mib, "disk_write_mib": d_write, "ram_write_mib": r_write,
                            "file_count": fc, "file_types": top_ext, "kind_summary": top_kind,
                            "ram_eligible": eligible, "eligibility_reason": why,
                            "linked": is_lk, "enabled": sub_enabled,
                            "exists": exists,
                            "tooltip": "%s（%s）\n目录：%s\n%s\n内容说明：%s\n扫描结果：%d 个文件，%s（%s）\n纳入判断：%s\n当前占用 %s · 当日写磁盘 %s · 当日写内存盘 %s\n%s%s" % (
                                short, "内存盘" if is_lk else "物理盘", rel_note,
                                disp_path, desc, fc, top_ext or "未扫描到普通文件", top_kind,
                                why, fmt_mib(size_mib), fmt_mib(d_write), fmt_mib(r_write),
                                "已开启走内存盘" if sub_enabled else "已关闭，留在物理盘",
                                _smart_hint(sid, key)),
                        })
                    # 账户整体加载状态只看「实际存在且已启用」的子目录；缺失/关闭的目录不得
                    # 把整账户永久标成未加载/部分加载（否则 QQ/微信永远显示未自动加载）。
                    expected = [c for c in computed if c[0] and c[1]]
                    total = len(expected)
                    linked_count = sum(1 for c in expected if c[2])
                    linked = total > 0 and linked_count == total
                    key_acct = "%s:%s" % (rkey, acc)
                    identity_enabled = bool(social_accounts.get(key_acct, True))
                    mapped_rels = [rel for rel, _k in rels]
                    write_paths = []
                    for rel in mapped_rels:
                        p = social.resolve_target(r, rel)
                        if social.is_linked(p, rel):
                            write_paths.extend([social.ram_of(r, rel), social.backing_of(r, rel)])
                        else:
                            write_paths.append(p)
                    disk_write_mib, ram_write_mib = _identity_write_stats(write_paths)
                    out.append({
                        "id": sid, "kind": "social",
                        "category": "社交",
                        "root": rkey, "account": acc, "name": acc,
                        "title": "%s · %s" % (prefix, acc),
                        "enabled": identity_enabled, "linked": linked,
                        "linked_count": linked_count, "target_count": total,
                        "exists": True, "running": running, "mounted": mounted,
                        "visible": bool(running or linked_count > 0),
                        "inactive": bool(not (running or linked_count > 0)),
                        "disk_write_mib": disk_write_mib, "ram_write_mib": ram_write_mib,
                        "proc_write_mib": (proc.get("by_app", {}).get(
                            "wechat" if r["kind"] == "wechat" else "qq", {})).get("write_mib", 0.0),
                        "proc_read_mib": (proc.get("by_app", {}).get(
                            "wechat" if r["kind"] == "wechat" else "qq", {})).get("read_mib", 0.0),
                        "proc_source": proc.get("source", "none"),
                        "path": os.path.join(data_root, acc),
                        "sub_links": sub_links,
                        "reason": ("已纳入社交内存盘" if linked else
                                   "部分子目录已纳入内存盘" if linked_count > 0 else
                                   "已关闭，仅留物理盘" if not identity_enabled else
                                   "无启用的可纳管子目录" if total == 0 else
                                   "%s 运行中，退出后自动切换" % r["app"] if running else
                                   "待机（%s 启动后自动挂载）" % r["app"] if not mounted else
                                   "已挂载，等待自动切换"),
                        "auto_clean": _effective_auto_clean(
                            cfg.get("auto_clean", _auto_clean_cfg()), "social:" + key_acct),
                        "project": (S.effective(cfg, "social:" + key_acct) if S else
                                    {"shutdown_writeback": True, "boot_restore": True,
                                     "deletable": False, "auto_clean": False,
                                     "smart_writeback": True}),
                    })
        except Exception:
            pass
    _commit_new_sub_defaults()
    return {"identities": out, "count": len(out),
            "hidden_count": sum(1 for x in out if not x.get("visible", True)),
            "plugin": plugin_status()}


def identity_action(action, ident):
    """按空间/账户独立开启或关闭缓存链接（严格白名单，不触碰真实敏感目录）。"""
    import re
    import subprocess
    if action not in ("link", "unlink"):
        return {"ok": False, "error": "unknown identity action"}
    if not ident or "\n" in ident or "\r" in ident:
        return {"ok": False, "action": action, "id": ident, "error": "非法身份 ID"}
    if ident.startswith("chrome:"):
        prof = ident[len("chrome:"):]
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9 _.-]*$", prof) or prof in (".", ".."):
            return {"ok": False, "action": action, "id": ident, "error": "非法 Chrome 空间名"}
        script = os.path.normpath(os.path.join(HERE, "..", "Scripts", "chrome_ram_disk.sh"))
        apps = _apps()
        want_on = action == "link"
        S = _settings()
        # 先保存用户设置，运行态失败/超时绝不回滚，避免"勾选后过一会又变回去"
        if S:
            S.set_chrome_profile(prof, want_on)
        _sim_no_chrome = os.environ.get("WB_RAM_TEST_NO_CHROME") == "1"
        if apps and not _sim_no_chrome and apps.app_running("Chrome"):
            return {"ok": True, "action": action, "id": ident, "deferred": True,
                    "message": "已保存设置，退出 Chrome 后自动生效"}
        flag = "profile-link" if action == "link" else "profile-unlink"
        try:
            r = subprocess.run(["/bin/bash", script, flag, prof],
                               capture_output=True, text=True, timeout=180)
        except subprocess.TimeoutExpired:
            return {"ok": True, "action": action, "id": ident, "deferred": True,
                    "message": "已保存设置，立即切换超时，稍后自动重试"}
        out = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
        want = "PROFILE_LINKED" if action == "link" else "PROFILE_RESTORED"
        ok = r.returncode == 0 and want in out
        if not ok:
            err = out.splitlines()[-1][:120] if out else "操作失败"
            return {"ok": True, "action": action, "id": ident, "deferred": True,
                    "message": "已保存设置，立即切换未成功：%s（稍后自动重试）" % err}
        return {"ok": True, "action": action, "id": ident}
    if ident.startswith("social:"):
        parts = ident.split(":")
        if len(parts) != 3 or any("/" in p or ".." in p or not p for p in parts):
            return {"ok": False, "action": action, "id": ident, "error": "非法社交账户 ID"}
        rkey, acc = parts[1], parts[2]
        social = _load("wb_ui_social", ".ram_social.py")
        if not social:
            return {"ok": False, "action": action, "id": ident, "error": "社交引擎不可用"}
        roots = {r["key"]: r for r in social.roots()}
        if rkey not in roots or acc not in social.user_dirs(roots[rkey]):
            return {"ok": False, "action": action, "id": ident, "error": "未知社交账户"}
        key = "%s:%s" % (rkey, acc)
        want_on = action == "link"
        S = _settings()
        # 先保存用户设置（任何运行态失败/超时都不回滚）
        if S:
            S.set_social_account(key, want_on)
        else:
            lines = [x for x in _read_lines(SOCIAL_ACCOUNT_STATE) if x != key]
            if not want_on:
                lines.append(key)
            try:
                _write_lines(SOCIAL_ACCOUNT_STATE, lines)
            except OSError as e:
                return {"ok": False, "action": action, "id": ident, "error": "写入账户配置失败：%s" % e}
        if social.app_running(roots[rkey]["app"]):
            return {"ok": True, "action": action, "id": ident, "deferred": True,
                    "message": "已保存设置，退出 %s 后自动生效" % roots[rkey]["app"]}
        flag = "--migrate" if action == "link" else "--rollback"
        try:
            r = subprocess.run([sys.executable, "-I", "-B",
                                os.path.join(HERE, ".ram_social.py"), flag, "--only", rkey],
                               capture_output=True, text=True, timeout=300)
        except subprocess.TimeoutExpired:
            return {"ok": True, "action": action, "id": ident, "deferred": True,
                    "message": "已保存设置，立即切换超时，稍后自动重试"}
        if r.returncode != 0:
            out = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
            err = out.splitlines()[-1][:120] if out else "操作失败"
            return {"ok": True, "action": action, "id": ident, "deferred": True,
                    "message": "已保存设置，立即切换未成功：%s（稍后自动重试）" % err}
        return {"ok": True, "action": action, "id": ident}
    return {"ok": False, "action": action, "id": ident, "error": "未知身份类型"}


def sublink_action(ident, subkey, enabled):
    """逐子目录开关：白名单校验 + settings.json 持久化 + 立即生效。

    规则：
      - 用户设置先落盘（禁用表 + manual 覆盖表原子写入），任何运行态失败都不回滚设置，
        避免“点完过一会又变回去”；
      - 社交账号使用统一规范键（cache/*/X），设置同时写入规范化键与当前实际目录键，
        跨月份目录继续生效；
      - 应用运行中只保存设置，退出后由守护迁移/断开。
    """
    import glob
    import shutil
    import subprocess
    enabled = bool(enabled)
    by_id = {x["id"]: x for x in identities_data()["identities"]}
    it = by_id.get(ident)
    if not it:
        return {"ok": False, "error": "未知身份"}
    sub = next((s for s in it.get("sub_links", []) if s["key"] == subkey), None)
    if not sub:
        return {"ok": False, "error": "未知子目录"}
    S = _settings()
    apps = _apps()
    rels = list(sub.get("rels") or [])

    def _persist(val):
        if not S:
            return
        keys = [subkey] + [r for r in rels if r != subkey]
        for k in keys:
            if hasattr(S, "set_sub_pref"):
                S.set_sub_pref(ident, k, bool(val))
            else:
                S.set_subfolder(ident, k, bool(val))
                S.set_smart_manual(ident, k, bool(val))

    if enabled == sub["enabled"] and enabled == sub["linked"]:
        return {"ok": True, "id": ident, "sub": subkey, "enabled": enabled}

    if it["kind"] == "chrome":
        _persist(enabled)
        if apps and apps.app_running("Chrome"):
            return {"ok": True, "id": ident, "sub": subkey, "enabled": enabled,
                    "deferred": True, "message": "已保存设置，退出 Chrome 后自动生效"}
        script = os.path.normpath(os.path.join(HERE, "..", "Scripts", "chrome_ram_disk.sh"))
        flag = "1" if enabled else "0"
        want = "SUBLINKED" if enabled else "SUBRESTORED"
        try:
            r = subprocess.run(["/bin/bash", script, "profile-sublink", flag,
                                ident[len("chrome:"):], sub["base"], sub["name"]],
                               capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired:
            return {"ok": True, "id": ident, "sub": subkey, "enabled": enabled,
                    "deferred": True, "message": "已保存设置，切换超时将由守护稍后重试"}
        out = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
        ok = r.returncode == 0 and want in out
        if not ok:
            err = out.splitlines()[-1][:120] if out else "操作失败"
            return {"ok": True, "id": ident, "sub": subkey, "enabled": enabled,
                    "deferred": True,
                    "message": "已保存设置，立即切换未成功：%s（稍后自动重试）" % err}
        return {"ok": True, "id": ident, "sub": subkey, "enabled": enabled}

    if it["kind"] == "social":
        parts = ident.split(":")
        if len(parts) != 3:
            return {"ok": False, "error": "非法社交身份"}
        rkey, acc = parts[1], parts[2]
        social = _load("wb_ui_social", ".ram_social.py")
        if not social:
            return {"ok": False, "error": "社交引擎不可用"}
        roots = {r["key"]: r for r in social.roots()}
        if rkey not in roots:
            return {"ok": False, "error": "未知社交数据根"}
        root = roots[rkey]
        _persist(enabled)
        if enabled:
            if not rels:
                return {"ok": True, "id": ident, "sub": subkey, "enabled": True,
                        "deferred": True,
                        "message": "已保存设置：该账号当前没有此目录，目录出现后自动生效"}
            if social.app_running(root["app"]):
                return {"ok": True, "id": ident, "sub": subkey, "enabled": True,
                        "deferred": True,
                        "message": "已保存设置，退出 %s 后自动生效" % root["app"]}
            try:
                r = subprocess.run(
                    [sys.executable, "-I", "-B", os.path.join(HERE, ".ram_social.py"),
                     "--migrate", "--only", rkey],
                    capture_output=True, text=True, timeout=300)
            except subprocess.TimeoutExpired:
                return {"ok": True, "id": ident, "sub": subkey, "enabled": True,
                        "deferred": True, "message": "已保存设置，迁移超时将由守护稍后重试"}
            if r.returncode != 0:
                out = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
                err = out.splitlines()[-1][:120] if out else "迁移失败"
                return {"ok": True, "id": ident, "sub": subkey, "enabled": True,
                        "deferred": True,
                        "message": "已保存设置，迁移未完成：%s（稍后自动重试）" % err}
            return {"ok": True, "id": ident, "sub": subkey, "enabled": True}
        # 关闭：只还原该分类的实际目录，不影响同账户其它目录
        if social.app_running(root["app"]):
            return {"ok": True, "id": ident, "sub": subkey, "enabled": False,
                    "deferred": True,
                    "message": "已保存设置，退出 %s 后自动断开并还原" % root["app"]}
        kinds = dict(social.plan_targets(root, include_disabled=True))
        failed = ""
        for rel in (rels or [subkey]):
            src = social.resolve_target(root, rel)
            try:
                if not social.is_linked(src, rel):
                    continue
                social.flush_root(root, force=True)
                kind = kinds.get(rel, "cache")
                os.unlink(src)
                if kind in ("cache", "log"):
                    os.makedirs(src, exist_ok=True)
                else:
                    back = social.backing_of(root, rel)
                    restore_from = back if os.path.isdir(back) else None
                    if not restore_from:
                        safe = rel.replace("/", "__")
                        cands = sorted(glob.glob(os.path.join(
                            root["data_root"], ".wb_bak_" + safe + "_*")), reverse=True)
                        if cands and os.path.isdir(cands[0]):
                            restore_from = cands[0]
                    if restore_from and not os.path.exists(src):
                        shutil.move(restore_from, src)
                    else:
                        os.makedirs(src, exist_ok=True)
            except OSError as e:
                failed = str(e)
        if failed:
            return {"ok": True, "id": ident, "sub": subkey, "enabled": False,
                    "deferred": True,
                    "message": "已保存关闭设置，部分目录还原失败：%s（稍后自动重试）" % failed}
        return {"ok": True, "id": ident, "sub": subkey, "enabled": False}
    return {"ok": False, "error": "未知身份类型"}


def sublink_audit():
    """一次性审计：固定资源（头像/表情/图标等）自动还原到物理盘并持久化禁用（用户手动纳入的例外）。"""
    S = _settings()
    manual_map = {}
    try:
        manual_map = (S.load() if S else {}).get("smart_update_manual") or {}
    except Exception:
        manual_map = {}
    fixed = []
    for ident in identities_data()["identities"]:
        for sub in ident.get("sub_links", []):
            if sub.get("ram_eligible", True):
                continue
            canon = _canon_social_rel if str(ident["id"]).startswith("social:") else None
            if _manual_lookup(manual_map, ident["id"], sub["key"], canon) is True:
                continue
            if sub.get("linked") or sub.get("enabled"):
                r = sublink_action(ident["id"], sub["key"], False)
                fixed.append({"id": ident["id"], "sub": sub["key"],
                              "ok": bool(r.get("ok")), "reason": sub.get("eligibility_reason", "")})
    return {"ok": True, "fixed": fixed, "count": len(fixed)}


AUTO_CLEAN_CONFIG = os.environ.get("WB_RAM_AUTO_CLEAN",
                                   os.path.join(RAM_HOME, "auto_clean.json"))
SENSITIVE_FILE_TOKENS = ("cookie", "session", "account", "login", "keychain", "token", "password")


def _auto_clean_cfg():
    if os.path.isfile(AUTO_CLEAN_CONFIG):
        try:
            with open(AUTO_CLEAN_CONFIG, encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                return {"default": bool(d.get("default", True)),
                        "overrides": {str(k): bool(v) for k, v in (d.get("overrides") or {}).items()}}
        except Exception:
            pass
    return {"default": True, "overrides": {}}


def _auto_clean_save(cfg):
    os.makedirs(os.path.dirname(AUTO_CLEAN_CONFIG), exist_ok=True)
    tmp = AUTO_CLEAN_CONFIG + ".tmp.%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, AUTO_CLEAN_CONFIG)


def _effective_auto_clean(cfg, ident):
    return bool(cfg["overrides"].get(ident, cfg["default"]))


def _clean_tree(path, age_h=24.0, limit_mib=0):
    """只删内存盘内过期/超限的普通文件：跳过符号链接、隐藏项、Cookie/登录态等敏感命名。"""
    root = os.path.realpath(MNT)
    real = os.path.realpath(path)
    if not (real == root or real.startswith(root + os.sep)):
        return 0, 0.0
    if not os.path.isdir(real):
        return 0, 0.0
    cutoff = time.time() - age_h * 3600 if age_h else 0  # age_h<0 表示不限年龄，手动立即清理
    files = []
    total_size = 0
    for dp, dn, fns in os.walk(real, followlinks=False):
        dn[:] = [d for d in dn if not d.startswith(".")]
        for fn in fns:
            low = fn.lower()
            if fn.startswith(".") or fn in PROTECTED or any(tok in low for tok in SENSITIVE_FILE_TOKENS):
                continue
            p = os.path.join(dp, fn)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if os.path.islink(p) or not os.path.isfile(p):
                continue
            total_size += st.st_size
            files.append((st.st_mtime, st.st_size, p))
    total_mib = total_size / 1048576.0
    files.sort(key=lambda x: x[0])
    freed = 0
    deleted = 0
    for mtime, size, p in files:
        expired = age_h and mtime <= cutoff
        over = limit_mib and total_mib - freed / 1048576.0 > limit_mib
        if not (expired or over):
            continue
        try:
            os.unlink(p)
        except OSError:
            continue
        freed += size
        deleted += 1
    return deleted, round(freed / 1048576.0, 2)


def _resolve_clean_target(ident):
    """严格白名单解析「手动清理」目标，返回 (paths, age_h, limit_mib, label) 或错误。"""
    apps = _apps()
    if not apps:
        return None, "引擎不可用"
    key = ident[5:] if ident.startswith("link:") else ident
    by = {t["key"]: t for t in apps.TARGETS}
    if key in by:
        t = by[key]
        if not apps.linked(t["src"], t["ram"]):
            return None, "该项未链接到内存盘"
        age_h = t["max_age_hours"] or (24.0 if t["policy"] == "writeback" else 0)
        return ([t["ram"]], age_h, t["max_mib"] or 0,
                TARGET_TITLES.get(t["name"], t["name"])), ""
    if ident == "cleanup:caches" or ident == "app:cleanup":
        return ([os.path.join(MNT, "CleanUp/Caches")], -1.0, 0, "CleanUp 缓存"), ""
    if ident.startswith("chrome:") and ident[len("chrome:"):] in _chrome_profile_names():
        prof = ident[len("chrome:"):]
        safe = "Default/Default" if prof == "Default" else "ChromeProfiles/" + prof.replace(" ", "_").replace("/", "_")
        return ([os.path.join(MNT, safe)], 24.0, 256,
                "Chrome 默认空间" if prof == "Default" else "Chrome · " + prof), ""
    if ident.startswith("social:"):
        parts = ident.split(":")
        if len(parts) == 3 and all(parts) and "/" not in ident and ".." not in ident:
            social = _load("wb_ui_social", ".ram_social.py")
            if social:
                roots = {r["key"]: r for r in social.roots()}
                rkey, acc = parts[1], parts[2]
                if rkey in roots and acc in social.user_dirs(roots[rkey]):
                    r = roots[rkey]
                    paths = [social.ram_of(r, rel) for rel, kind in social.plan_targets(r)
                             if kind in ("cache", "log")
                             and (rel == acc or rel.startswith(acc + "/"))]
                    return (paths, 24.0, 0, "%s · %s" % ("微信" if r["kind"] == "wechat" else "QQ", acc)), ""
    return None, "未知清理目标"


def clean_link_action(ident):
    S = _settings()
    if S:
        cfg = S.load()
        ident_key = ident[5:] if (ident or "").startswith("link:") else ident
        vals = cfg["projects"].get(ident_key) or S.project_default(ident_key)
        if vals.get("deletable") is False:
            return {"ok": False, "id": ident, "error": "该项目已设为不可删除"}
    res, err = _resolve_clean_target(ident or "")
    if err:
        return {"ok": False, "id": ident, "error": err}
    paths, age_h, limit_mib, label = res
    deleted = 0
    freed = 0.0
    for p in paths:
        d, mb = _clean_tree(p, age_h=age_h, limit_mib=limit_mib)
        deleted += d
        freed += mb
    return {"ok": True, "id": ident, "title": label,
            "deleted_files": deleted, "freed_mib": round(freed, 2)}


def smart_clean_action():
    """智能清理：与刷新共用热点算法，按当日写入热点 + 内存压力/年龄/上限决策。

    仅作用于「智能清理」开启且可删除的项目；热点命中的缓存目录优先处理。
    """
    S = _settings()
    apps = _apps()
    if not S or not apps:
        return {"ok": False, "error": "配置中心或引擎不可用"}
    cfg = S.load()
    level = "NORMAL"
    L = _learn()
    if L:
        try:
            level = (L.read_state().get("level") or "NORMAL").upper()
        except Exception:
            pass
    age_h = {"CRITICAL": 6.0, "PRESSURE": 12.0, "CAUTION": 24.0}.get(level, 48.0)
    cap_factor = {"CRITICAL": 0.25, "PRESSURE": 0.4, "CAUTION": 0.6}.get(level, 0.8)
    H = _hotspot()
    hot = H.compute() if H else {}
    top = hot.get("top") or {}
    hot_rank = {}
    for idx, a in enumerate(hot.get("apps") or []):
        for k in a.get("target_keys") or []:
            hot_rank.setdefault(k, idx)
    ordered = sorted(apps.TARGETS, key=lambda t: (hot_rank.get(t["key"], 9999), t["key"]))
    cleaned = []
    for t in ordered:
        vals = S.effective(cfg, t["key"])
        if not vals["smart_clean"] or not vals["deletable"]:
            continue
        if not os.path.isdir(t["ram"]):
            continue
        cap = round(t["max_mib"] * cap_factor, 2) if t["max_mib"] else 0.0
        d, mb = _clean_tree(t["ram"], age_h=age_h, limit_mib=cap)
        if d:
            cleaned.append({"id": t["key"], "deleted_files": d, "freed_mib": mb,
                            "hotspot": t["key"] in hot_rank})
    total = round(sum(x["freed_mib"] for x in cleaned), 2)
    return {"ok": True, "level": level, "age_h": age_h, "cap_factor": cap_factor,
            "hotspot_top": {"app": top.get("app", ""), "write_mib": top.get("write_mib", 0.0)},
            "hotspot_keys": sorted(hot_rank),
            "cleaned": cleaned, "count": len(cleaned), "freed_mib": total}


def clean_on_quit():
    """程序退出后自动清理：仅处理「退出后自动清理」开启且可删除的项目。"""
    S = _settings()
    if not S:
        return {"ok": False, "error": "配置中心不可用"}
    cfg = S.load()
    ac = cfg["auto_clean"]
    cleaned = []
    for ident, on in list(ac["overrides"].items()):
        if not on:
            continue
        vals = S.effective(cfg, ident)
        if not vals["deletable"]:
            continue
        res = clean_link_action(ident)
        if res.get("ok") and res.get("deleted_files", 0) > 0:
            cleaned.append({"id": ident, "deleted_files": res["deleted_files"],
                            "freed_mib": res["freed_mib"]})
    return {"ok": True, "cleaned": cleaned, "count": len(cleaned),
            "freed_mib": round(sum(x["freed_mib"] for x in cleaned), 2)}


def _valid_auto_clean_id(ident):
    if ident.startswith("link:"):
        ident = ident[5:]
    apps = _apps()
    if apps and ident in {t["key"] for t in apps.TARGETS}:
        return True
    if ident.startswith("chrome:") and ident[len("chrome:"):] in _chrome_profile_names():
        return True
    if ident.startswith("social:"):
        parts = ident.split(":")
        if len(parts) == 3 and all(parts) and "/" not in ident and ".." not in ident:
            social = _load("wb_ui_social", ".ram_social.py")
            if social:
                roots = {r["key"]: r for r in social.roots()}
                return parts[1] in roots and parts[2] in social.user_dirs(roots[parts[1]])
    return False


def auto_clean_status():
    S = _settings()
    cfg = S.load() if S else _auto_clean_cfg()
    ids = [t["key"] for t in (_apps().TARGETS if _apps() else [])]
    ids += ["chrome:" + p for p in _chrome_profile_names()]
    wb = _load("wb_ui_writeback", ".ram_writeback.py")
    ids += ["cleanup:" + t["name"] for t in (wb.TARGETS if wb else [])]
    social = _load("wb_ui_social", ".ram_social.py")
    if social:
        try:
            for r in social.roots():
                if os.path.isdir(r["data_root"]):
                    for acc in social.user_dirs(r):
                        if not (acc.startswith(".") or "/" in acc or acc in (".", "..")):
                            ids.append("social:%s:%s" % (r["key"], acc))
        except Exception:
            pass
    if S:
        eff = {i: (bool(cfg["auto_clean"]["overrides"].get(i, cfg["auto_clean"]["default"]))
                   and cfg["projects"].get(i, {}).get("deletable", True)) for i in ids}
        return {"default": cfg["auto_clean"]["default"],
                "overrides": cfg["auto_clean"]["overrides"],
                "effective": eff, "count": len(ids)}
    return {"default": cfg["default"], "overrides": cfg["overrides"],
            "effective": {i: _effective_auto_clean(cfg, i) for i in ids},
            "count": len(ids)}


def auto_clean_action(ident, enabled):
    ident = ident or ""
    if ident.startswith("link:"):
        ident = ident[5:]
    if not _valid_auto_clean_id(ident):
        return {"ok": False, "error": "未知自动清理目标"}
    S = _settings()
    if S:
        if enabled and S.load()["projects"].get(ident, {}).get("deletable") is False:
            return {"ok": False, "error": "该项目已设为不可删除，不能开启自动清理"}
        cfg = S.load()
        cfg["auto_clean"]["overrides"][ident] = bool(enabled)
        try:
            S.save(cfg)
        except OSError as e:
            return {"ok": False, "error": "写入自动清理配置失败：%s" % e}
        return {"ok": True, "id": ident, "auto_clean": bool(enabled)}
    cfg = _auto_clean_cfg()
    cfg["overrides"][ident] = bool(enabled)
    try:
        _auto_clean_save(cfg)
    except OSError as e:
        return {"ok": False, "error": "写入自动清理配置失败：%s" % e}
    return {"ok": True, "id": ident, "auto_clean": bool(enabled)}


def self_heal():
    """启动/定期统一自纠错：重复挂载、旧卷残留、悬空链、pending 卡死、孤儿守护、状态损坏等。"""
    import importlib.util
    p = os.path.join(HERE, ".ram_selfheal.py")
    if not os.path.exists(p):
        return {"ok": False, "error": "自愈模块缺失"}
    try:
        spec = importlib.util.spec_from_file_location("wb_ram_selfheal", p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.self_heal()
    except Exception as e:
        return {"ok": False, "error": str(e)[:160]}


def boot_restore():
    """开机按「开机自动回写」配置把磁盘备份恢复到内存盘（仅空目录恢复，不覆盖现有数据）。"""
    import shutil
    S = _settings()
    if not S:
        return {"ok": False, "error": "配置中心不可用"}
    apps = _apps()
    if not apps:
        return {"ok": False, "error": "引擎不可用"}
    cfg = S.load()
    done, skipped = [], []
    for t in apps.TARGETS:
        vals = cfg["projects"].get(t["key"]) or S.project_default(t)
        if not vals.get("boot_restore"):
            continue
        src, ram, back = t["src"], t["ram"], t["backing"]
        if not apps.linked(src, ram) or not os.path.isdir(back):
            continue
        try:
            entries = os.listdir(ram) if os.path.isdir(ram) else []
        except OSError:
            continue
        if entries:
            skipped.append(t["key"])
            continue
        try:
            os.makedirs(ram, exist_ok=True)
            if os.listdir(back):
                shutil.copytree(back, ram, dirs_exist_ok=True, symlinks=True,
                                ignore=shutil.ignore_patterns(".TemporaryItems", ".Trashes", ".fseventsd"))
                done.append(t["key"])
        except Exception:
            skipped.append(t["key"])
    return {"ok": True, "restored": done, "skipped": skipped, "count": len(done)}


def flush_shutdown():
    """关机/睡眠按「关机自动写入磁盘」配置回写；子进程未配置时回退强制回写。"""
    import subprocess
    apps = _apps()
    if not apps:
        return {"ok": False, "error": "引擎不可用"}
    # 关机前强制把内核当日累计落盘，避免重启后 60s 节流窗口内丢数据
    try:
        io = _io()
        if io:
            io.kernel_sample(force_persist=True)
    except Exception:
        pass
    r = subprocess.run([sys.executable, "-I", "-B", os.path.join(HERE, ".ram_apps.py"),
                        "--flush-shutdown"], capture_output=True, text=True, timeout=120)
    return {"ok": r.returncode == 0, "stdout": (r.stdout or "").strip(),
            "stderr": (r.stderr or "").strip()}


def daemons_status():
    """对照统一清单核对托管守护运行状态。"""
    import subprocess
    manifest = os.path.normpath(os.path.join(HERE, "..", "Resources", "daemon_manifest.json"))
    try:
        d = json.load(open(manifest, encoding="utf-8"))
    except Exception:
        return {"ok": False, "error": "守护清单缺失"}
    items = []
    for e in d.get("daemons", []):
        args = [a.replace("__REPO__", os.path.normpath(os.path.join(HERE, "..")))
                .replace("__HOME__", HOME) for a in e["args"]]
        needle = " ".join(args[-2:])
        try:
            r = subprocess.run(["/usr/bin/pgrep", "-fl", "--", needle],
                               capture_output=True, text=True, timeout=3)
            running = r.returncode == 0
        except Exception:
            running = False
        items.append({"id": e["id"], "label": e.get("label", e["id"]), "running": running})
    return {"ok": True, "managed": os.environ.get("WB_RAM_SUPERVISED") == "1",
            "running": sum(1 for x in items if x["running"]),
            "total": len(items), "items": items}


def hide_desktop_volumes():
    """隐藏桌面 RAM 卷图标：Finder 关闭外部/可移动卷显示，并强制 nobrowse 重挂。"""
    import subprocess
    changed = []
    for key in ("ShowExternalHardDrivesOnDesktop", "ShowRemovableMediaOnDesktop",
                "ShowMountedServersOnDesktop"):
        r = subprocess.run(["/usr/bin/defaults", "write", "com.apple.finder", key, "-bool", "false"],
                           capture_output=True, text=True, timeout=5)
        changed.append([key, r.returncode == 0])
    remounted = False
    try:
        mp = os.path.realpath(MNT)
        m = subprocess.run(["/sbin/mount"], capture_output=True, text=True, timeout=5).stdout
        for line in m.splitlines():
            if " on %s " % mp in line and "nobrowse" not in line:
                dev = line.split()[0]
                r = subprocess.run(["/sbin/mount", "-u", "-o", "nobrowse,noowners", mp],
                                   capture_output=True, text=True, timeout=8)
                remounted = r.returncode == 0
                break
    except Exception:
        pass
    if os.environ.get("WB_RAM_NO_FINDER_RESTART") != "1":
        subprocess.run(["/usr/bin/killall", "Finder"], capture_output=True, timeout=5)
    return {"ok": all(ok for _, ok in changed), "finder": changed,
            "remounted_nobrowse": remounted}


def settings_payload(sync=False):
    S = _settings()
    cfg = S.load() if S else {}
    if sync and S:
        S.save(cfg)
    return {"ok": S is not None, "path": (S.SETTINGS if S else ""),
            "initialized": cfg.get("initialized"),
            "project_count": len(cfg.get("projects", {})),
            "chrome_profiles": cfg.get("chrome_profiles", {}),
            "social_accounts": cfg.get("social_accounts", {}),
            "manual_tier_mib": cfg.get("manual_tier_mib", 0),
            "periodic_clean_minutes": cfg.get("periodic_clean_minutes", 0),
            "smart_update_enabled": bool(int(cfg.get("smart_update_enabled", 1))),
            "smart_update_manual_count": len(cfg.get("smart_update_manual") or {}),
            "subfolder_disabled": cfg.get("subfolder_disabled", {}),
            "auto_clean": cfg.get("auto_clean", {})}


def logical_views(pm, apps, idx):
    """统一逻辑视图：按程序聚合，物理分块对用户透明。"""
    groups = {}
    for t in apps.TARGETS:
        app = t.get("app") or ""
        src = t.get("src") or ""
        if not app or not (os.path.islink(src) or os.path.isdir(src)):
            continue
        groups.setdefault(app, []).append(t)
    shared = os.environ.get("WB_RAM_MNT", pm.SHARED_MNT)
    if pm.is_mounted(shared):
        for app, rel in (("Chrome", "Default"), ("CleanUp", "CleanUp")):
            d = os.path.join(shared, rel)
            if os.path.isdir(d):
                arr = groups.setdefault(app, [])
                for name in sorted(os.listdir(d)):
                    p = os.path.join(d, name)
                    if not name.startswith(".") and not os.path.islink(p) and os.path.isdir(p):
                        arr.append({"src": p})
    pol = pm.policies(idx)
    roots = [pm.part_root(), shared, os.path.join(pm.RAM_HOME, "WBVolatileLogs")]
    out = []
    for app in sorted(groups):
        name = pm.DISPLAY_LABELS.get(app, app)
        tgts = groups[app]
        on_ram = sum(1 for t in tgts if pm._under(os.path.realpath(t["src"]), roots)
                     or bool(pm.linked_partition(t["src"], idx)))
        out.append({"app": app, "name": name,
                    "entry": os.path.join(pm.FINDER_ROOT, name),
                    "target_total": len(tgts), "on_ram": on_ram,
                    "vol_key": pol.get(app, {}).get("vol_key", "")})
    return out


def partitions_data():
    """A 方案每程序独立 ram:// 小卷状态：逐卷、逐应用策略、逐目标、借用与待切换。"""
    pm = _partitions()
    apps = _apps()
    if not pm or not apps:
        return {"ok": False, "volumes": [], "apps": {}, "targets": [], "policies": {},
                "total_mib": 0, "used_mib": 0, "free_mib": 0, "borrowed": [],
                "count": 0, "target_count": 0, "borrowed_count": 0}
    idx = pm.load_index()
    pol = pm.policies(idx)
    target_list = []
    for key, e in sorted(idx["targets"].items()):
        src = e.get("src") or ""
        dest = e.get("dest") or ""
        linked = os.path.islink(src) and os.path.realpath(src) == os.path.realpath(dest)
        target_list.append({"key": key, "name": e.get("name") or key,
                            "app": e.get("app_key") or e.get("vol_key") or "",
                            "vol_key": e.get("vol_key") or "",
                            "borrowed_from": e.get("borrowed_from"),
                            "size_mib": round(float(e.get("size_mib") or 0), 2),
                            "linked": linked, "src": src, "dest": dest})
    vols = []
    for key, rec in sorted(idx["volumes"].items()):
        mnt = rec.get("mount") or ""
        mounted = pm.is_mounted(mnt)
        size = float(rec.get("size_mib") or 0)
        free = round(pm.free_mib(mnt), 2) if mounted else 0.0
        used = round(max(0.0, size - free), 2) if mounted else 0.0
        vols.append({"key": key, "app": rec.get("app") or "", "device": rec.get("dev") or "",
                     "mount": mnt, "size_mib": size, "free_mib": free, "used_mib": used,
                     "mounted": mounted,
                     "targets": [t["key"] for t in target_list if t["vol_key"] == key]})
    running = {a: bool(apps.app_running(a)) for a in pol}
    app_state = pm.app_status(targets=apps.TARGETS, idx=idx, running=running)
    total = sum(v["size_mib"] for v in vols if v["mounted"])
    used = sum(v["used_mib"] for v in vols if v["mounted"])
    borrowed = [t["key"] for t in target_list if t["borrowed_from"]]
    return {"ok": True, "volumes": vols, "apps": app_state, "targets": target_list,
            "policies": pol, "finder_root": pm.FINDER_ROOT, "logical_root": pm.LOGICAL_ROOT,
            "logical": logical_views(pm, apps, idx),
            "identities": pm.discover_identities(),
            "auto": {"grow_step_mib": pm.TIER_STEP_MIB, "reserve_mib": pm.FREE_RESERVE_MIB,
                     "shrink_ratio": pm.SHRINK_THRESHOLD_RATIO,
                     "shrink_headroom_mib": pm.SHRINK_HEADROOM_MIB,
                     "cross_volume_balance": True, "app_independent": True},
            "count": len(vols), "target_count": len(target_list),
            "total_mib": round(total, 2), "used_mib": round(used, 2),
            "free_mib": round(max(0.0, total - used), 2), "borrowed": borrowed,
            "borrowed_count": len(borrowed)}


def ui_snapshot():
    """单次进程内聚合 UI 全部只读数据，复用 _MODULE_CACHE 消除重复 compile 与 Python 冷启动。"""
    out = {"ok": True}
    S = _settings()
    cfg = S.load() if S else {}
    jobs = (
        ("links", lambda: links_data()),
        ("identities", lambda: identities_data()),
        ("items", lambda: collect_items()),
        ("projects", lambda: _load("wb_ui_projects", ".ram_projects.py").collect()),
        ("settings", lambda: settings_payload()),
        ("project_flags", lambda: ({"ok": True, "fields": S.FIELD_LABELS,
                                    "projects": {k: S.effective(cfg, k) for k in cfg["projects"]},
                                    "count": len(cfg["projects"])}
                                   if S else {"ok": False, "error": "配置中心不可用"})),
        ("auto_clean", lambda: auto_clean_status()),
        ("io", lambda: io_summary()),
        ("proc_io", lambda: _proc_io_summary()),
        ("smart_update", lambda: _smart_report()),
        ("dev_catalog", lambda: (lambda d: d.catalog() if d else [])(_load("wb_ui_dev_discover", ".ram_dev_discover.py"))),
        ("partitions", lambda: partitions_data()),
    )
    for key, fn in jobs:
        try:
            out[key] = fn()
        except Exception as e:
            out[key] = {"ok": False, "error": str(e)}
    return out


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--collect", action="store_true")
    p.add_argument("--ui-snapshot", action="store_true")
    p.add_argument("--groups", action="store_true")
    p.add_argument("--items", action="store_true")
    p.add_argument("--projects", action="store_true")
    p.add_argument("--diskio", action="store_true")
    p.add_argument("--io", action="store_true")
    p.add_argument("--links", action="store_true")
    p.add_argument("--partitions", action="store_true")
    p.add_argument("--identities", action="store_true")
    p.add_argument("--identity-link", default=None)
    p.add_argument("--identity-unlink", default=None)
    p.add_argument("--sublink", default="", help="<身份ID>|<子目录key>|0|1")
    p.add_argument("--sublink-audit", action="store_true")
    p.add_argument("--smart-update", action="store_true")
    p.add_argument("--smart-update-force", action="store_true")
    p.add_argument("--smart-update-apply", action="store_true")
    p.add_argument("--smart-update-report", action="store_true")
    p.add_argument("--smart-update-toggle", default=None)
    p.add_argument("--smart-update-manual-clear", action="store_true")
    p.add_argument("--smart-folders", action="store_true")
    p.add_argument("--folder-action", default="")
    p.add_argument("--add-folder", default="", help="自定义添加目录到候选列表（仅登记，不迁移）")
    p.add_argument("--remove-custom-folder", default="", help="从候选列表移除自定义目录")
    p.add_argument("--clean-link", default=None)
    p.add_argument("--auto-clean-status", action="store_true")
    p.add_argument("--auto-clean", default="")
    p.add_argument("--link", default=None)
    p.add_argument("--unlink", default=None)
    p.add_argument("--login-status", action="store_true")
    p.add_argument("--login-enable", action="store_true")
    p.add_argument("--login-disable", action="store_true")
    p.add_argument("--clean", default="")
    p.add_argument("--settings", action="store_true")
    p.add_argument("--settings-sync", action="store_true")
    p.add_argument("--project-status", action="store_true")
    p.add_argument("--project-set", default="")
    p.add_argument("--manual-tier", default=None)
    p.add_argument("--dev-discover", action="store_true")
    p.add_argument("--dev-catalog", action="store_true")
    p.add_argument("--hotspot", action="store_true")
    p.add_argument("--smart-refresh", action="store_true")
    p.add_argument("--periodic-clean", default=None)
    p.add_argument("--smart-clean", action="store_true")
    p.add_argument("--clean-on-quit", action="store_true")
    p.add_argument("--hide-desktop-volumes", action="store_true")
    p.add_argument("--daemons-status", action="store_true")
    p.add_argument("--boot-restore", action="store_true")
    p.add_argument("--self-heal", action="store_true")
    p.add_argument("--flush-shutdown", action="store_true")
    p.add_argument("--proc-live", action="store_true")
    p.add_argument("--record-vram-backing", nargs=2, type=int, default=None,
                   metavar=("TO_DISK_BYTES", "FROM_DISK_BYTES"),
                   help="记录显存盘↔真实磁盘搬运字节（显存→盘, 盘→显存），转发 .ram_io")
    a = p.parse_args()
    if a.record_vram_backing is not None:
        io = _io()
        if io is None or not hasattr(io, "record_vram_backing"):
            print(json.dumps({"ok": False, "error": "ram_io unavailable"}, ensure_ascii=False))
            return 2
        ok = io.record_vram_backing(vram_to_disk=a.record_vram_backing[0],
                                    disk_to_vram=a.record_vram_backing[1],
                                    source="vramlogtier")
        print(json.dumps({"ok": bool(ok),
                          "vram_backing_today": io.vram_backing_today()}, ensure_ascii=False))
        return 0
    if a.proc_live:
        P = _load("wb_ui_proc_io", ".ram_proc_io.py")
        print(json.dumps(P.live() if P else {"ok": False, "by_app": {}}, ensure_ascii=False))
        return 0
    S = _settings()
    if a.settings or a.settings_sync:
        payload = settings_payload(sync=a.settings_sync)
        print(json.dumps(payload, ensure_ascii=False))
        return 0 if payload["ok"] else 2
    if a.periodic_clean is not None:
        if not S:
            print(json.dumps({"ok": False, "error": "配置中心不可用"}, ensure_ascii=False))
            return 2
        print(json.dumps(S.set_periodic_clean(a.periodic_clean), ensure_ascii=False))
        return 0
    if a.project_status:
        if not S:
            print(json.dumps({"ok": False, "error": "配置中心不可用"}, ensure_ascii=False))
            return 2
        cfg = S.load()
        print(json.dumps({"ok": True,
                          "fields": S.FIELD_LABELS,
                          "projects": {k: S.effective(cfg, k) for k in cfg["projects"]},
                          "count": len(cfg["projects"])}, ensure_ascii=False))
        return 0
    if a.smart_clean:
        print(json.dumps(smart_clean_action(), ensure_ascii=False))
        return 0
    if a.clean_on_quit:
        res = clean_on_quit()
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 2
    if a.hide_desktop_volumes:
        print(json.dumps(hide_desktop_volumes(), ensure_ascii=False))
        return 0
    if a.dev_catalog:
        D = _load("wb_ui_dev_discover", ".ram_dev_discover.py")
        print(json.dumps({"ok": D is not None, "catalog": D.catalog() if D else []}, ensure_ascii=False))
        return 0 if D else 2
    if a.hotspot:
        H = _hotspot()
        if not H:
            print(json.dumps({"ok": False, "error": "热点归因模块不可用"}, ensure_ascii=False))
            return 2
        print(json.dumps(H.compute(force=True), ensure_ascii=False))
        return 0
    if a.smart_refresh:
        H = _hotspot()
        D = _load("wb_ui_dev_discover", ".ram_dev_discover.py")
        hot = H.compute(force=True) if H else {"ok": False, "apps": [], "top": None, "total_mib": 0.0}
        found = D.discover(force=True, include_apps=True) if D else []
        print(json.dumps({"ok": True, "hotspot": hot,
                          "dev_discover": {"count": len(found), "found": found}}, ensure_ascii=False))
        return 0
    if a.dev_discover:
        D = _load("wb_ui_dev_discover", ".ram_dev_discover.py")
        if not D:
            print(json.dumps({"ok": False, "error": "智能搜索模块不可用"}, ensure_ascii=False))
            return 2
        found = D.discover(force=True, include_apps=True)
        print(json.dumps({"ok": True, "count": len(found), "found": found}, ensure_ascii=False))
        return 0
    if a.manual_tier is not None:
        if not S:
            print(json.dumps({"ok": False, "error": "配置中心不可用"}, ensure_ascii=False))
            return 2
        try:
            res = S.set_manual_tier(int(a.manual_tier))
        except ValueError:
            res = {"ok": False, "error": "容量必须为整数"}
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 2
    if a.project_set:
        if not S:
            print(json.dumps({"ok": False, "error": "配置中心不可用"}, ensure_ascii=False))
            return 2
        parts = a.project_set.rsplit(":", 1)
        if len(parts) != 2 or parts[1] not in ("0", "1"):
            print(json.dumps({"ok": False, "error": "格式应为 <项目ID>:<字段>:0|1"}, ensure_ascii=False))
            return 2
        ident, field = parts[0].rsplit(":", 1)
        res = S.project_set(ident, field, parts[1] == "1")
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 2
    if a.daemons_status:
        print(json.dumps(daemons_status(), ensure_ascii=False))
        return 0
    if a.boot_restore:
        print(json.dumps(boot_restore(), ensure_ascii=False))
        return 0
    if a.self_heal:
        print(json.dumps(self_heal(), ensure_ascii=False))
        return 0
    if a.flush_shutdown:
        res = flush_shutdown()
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 2
    if a.login_status:
        print(json.dumps(login_status(), ensure_ascii=False))
        return 0
    if a.login_enable or a.login_disable:
        res = login_action("enable" if a.login_enable else "disable")
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 2
    if a.links:
        print(json.dumps(links_data(), ensure_ascii=False))
        return 0
    if a.partitions:
        print(json.dumps(partitions_data(), ensure_ascii=False))
        return 0
    if a.identities:
        print(json.dumps(identities_data(), ensure_ascii=False))
        return 0
    if a.identity_link is not None or a.identity_unlink is not None:
        action, ident = (("link", a.identity_link) if a.identity_link is not None
                         else ("unlink", a.identity_unlink))
        res = identity_action(action, ident or "")
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 2
    if a.sublink_audit:
        print(json.dumps(sublink_audit(), ensure_ascii=False))
        return 0
    M = _load("wb_ui_smart_update", ".ram_smart_update.py")
    if a.smart_update_apply:
        res = (M.apply_recommendations() if M
               else {"ok": False, "error": "智能更新模块不可用"})
        print(json.dumps({"ok": bool(res.get("ok")), "day": res.get("day"),
                          "applied": True, "summary": res.get("summary"),
                          "error": res.get("error", "")}, ensure_ascii=False))
        return 0 if res.get("ok") else 2
    if a.smart_update or a.smart_update_force:
        res = (M.run(force=bool(a.smart_update_force), apply=False) if M
               else {"ok": False, "error": "智能更新模块不可用"})
        print(json.dumps({"ok": bool(res.get("ok")), "day": res.get("day"),
                          "skipped": res.get("skipped"),
                          "summary": res.get("summary"), "error": res.get("error", "")},
                         ensure_ascii=False))
        return 0 if res.get("ok") else 2
    if a.smart_update_report:
        print(json.dumps(_smart_report(), ensure_ascii=False))
        return 0
    if a.smart_update_toggle is not None:
        S = _settings()
        if not S or a.smart_update_toggle not in ("0", "1"):
            print(json.dumps({"ok": False, "error": "参数应为 0 或 1"}, ensure_ascii=False))
            return 2
        print(json.dumps(S.set_smart_update_enabled(a.smart_update_toggle == "1"),
                         ensure_ascii=False))
        return 0
    if a.smart_update_manual_clear:
        S = _settings()
        print(json.dumps(S.clear_smart_manual() if S else {"ok": False},
                         ensure_ascii=False))
        return 0
    if a.smart_folders:
        res = (M.scan_folders(force=True) if M else {"ok": False, "error": "智能更新模块不可用"})
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 2
    if a.add_folder:
        res = (M.add_custom_folder(a.add_folder) if M
               else {"ok": False, "error": "智能更新模块不可用"})
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 2
    if a.remove_custom_folder:
        res = (M.remove_custom_folder(a.remove_custom_folder) if M
               else {"ok": False, "error": "智能更新模块不可用"})
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 2
    if a.folder_action:
        parts = a.folder_action.split("|")
        if len(parts) != 2 or parts[1] not in ("0", "1"):
            print(json.dumps({"ok": False, "error": "格式应为 <文件夹ID>|0|1"}, ensure_ascii=False))
            return 2
        res = (M.folder_action(parts[0], parts[1] == "1") if M
               else {"ok": False, "error": "智能更新模块不可用"})
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 2
    if a.sublink:
        parts = a.sublink.split("|")
        if len(parts) != 3 or parts[2] not in ("0", "1"):
            print(json.dumps({"ok": False, "error": "格式应为 <身份ID>|<子目录key>|0|1"}, ensure_ascii=False))
            return 2
        res = sublink_action(parts[0], parts[1], parts[2] == "1")
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 2
    if a.clean_link is not None:
        res = clean_link_action(a.clean_link)
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 2
    if a.auto_clean_status:
        print(json.dumps(auto_clean_status(), ensure_ascii=False))
        return 0
    if a.auto_clean:
        if ":" not in a.auto_clean:
            print(json.dumps({"ok": False, "error": "格式应为 <目标ID>:0|1"}, ensure_ascii=False))
            return 2
        ident, val = a.auto_clean.rsplit(":", 1)
        res = auto_clean_action(ident, val in ("1", "true", "True", "on"))
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 2
    if a.link is not None or a.unlink is not None:
        action, key = ("link", a.link) if a.link is not None else ("unlink", a.unlink)
        res = link_action(action, key or "")
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 2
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
    if a.ui_snapshot:
        print(json.dumps(ui_snapshot(), ensure_ascii=False))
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
