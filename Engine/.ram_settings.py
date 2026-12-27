#!/usr/bin/env python3
"""统一永久配置中心（唯一权威源 + 镜像同步）。

所有设置保存在 $RAM_HOME/settings.json（原子写 + fsync），
并按需要同步到旧镜像文件，供 shell/守护脚本消费：
  manual_tier_mib             手动容量档位
  logs/chrome_profiles.disabled  Chrome 关闭的空间列表（缺省仅 Default 开启）
  social_accounts.disabled     关闭的社交账户列表（缺省全部开启）
  auto_clean.json              自动清理开关
  projects.json                逐项目关机写盘/开机回写/可删除默认值与用户值

镜像 mtime 晚于 settings.json 且内容不同，视为外部脚本修改，回灌配置中心后重写镜像，
保证「不得遗失或者不同步」。
"""
import argparse
import importlib.util
import json
import os
import re
import sys
import time

HOME = os.path.expanduser("~")
RAM_HOME = os.environ.get("WB_RAM_HOME",
                          os.path.join(HOME, "Library", "Application Support", "RAMCacheManager"))
HERE = os.path.dirname(os.path.abspath(__file__))
SETTINGS = os.environ.get("WB_RAM_SETTINGS", os.path.join(RAM_HOME, "settings.json"))
MANUAL_TIER = os.environ.get("WB_RAM_MANUAL_TIER_FILE", os.path.join(RAM_HOME, "manual_tier_mib"))
PROFILE_STATE = os.environ.get("WB_RAM_PROFILE_STATE",
                               os.path.join(RAM_HOME, "logs", "chrome_profiles.disabled"))
SOCIAL_STATE = os.environ.get("WB_RAM_SOCIAL_ACCOUNTS",
                              os.path.join(RAM_HOME, "social_accounts.disabled"))
CHROME_SUB_STATE = os.environ.get("WB_RAM_CHROME_SUBFOLDERS",
                                  os.path.join(RAM_HOME, "logs", "chrome_subfolders.disabled"))
SOCIAL_SUB_STATE = os.environ.get("WB_RAM_SOCIAL_SUBFOLDERS",
                                  os.path.join(RAM_HOME, "logs", "social_subfolders.disabled"))
AUTO_CLEAN = os.environ.get("WB_RAM_AUTO_CLEAN", os.path.join(RAM_HOME, "auto_clean.json"))
PROJECTS_FILE = os.environ.get("WB_RAM_PROJECTS_SETTINGS", os.path.join(RAM_HOME, "projects.json"))

FIELDS = ("shutdown_writeback", "boot_restore", "deletable", "smart_clean", "smart_writeback")
FIELD_LABELS = {
    "shutdown_writeback": "关机自动写入磁盘",
    "boot_restore": "开机自动回写",
    "deletable": "是否可删除",
    "smart_clean": "智能清理",
    "smart_writeback": "智能缓写",
}
CHROME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]*$")
PROFILE_MIRROR_LIMIT = 200
PERIODIC_CLEAN_CHOICES = (0, 15, 30, 60, 120, 360)


_MOD_CACHE = {}


def _load_mod(name, filename):
    """进程内按 (name, mtime, size) 缓存动态模块：-B 模式下避免每次 load() 重编译大模块。"""
    path = os.path.join(HERE, filename)
    if not os.path.isfile(path):
        return None
    try:
        key = (name, filename, os.path.getmtime(path), os.path.getsize(path))
    except OSError:
        return None
    hit = _MOD_CACHE.get(key)
    if hit is not None:
        return hit
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location(name, path)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        _MOD_CACHE[key] = m
        return m
    except Exception:
        return None


def _atomic_write(path, data, binary=False):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "wb" if binary else "w", **({} if binary else {"encoding": "utf-8"})) as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _write_if_changed(path, text):
    try:
        with open(path, encoding="utf-8") as f:
            if f.read() == text:
                return False
    except OSError:
        pass
    _atomic_write(path, text)
    return True


def _read_lines(path):
    if not os.path.isfile(path):
        return []
    try:
        with open(path, encoding="utf-8") as f:
            return [ln.strip() for ln in f if ln.strip()]
    except OSError:
        return []


def _read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else default
    except Exception:
        return default


def _mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def chrome_profile_names():
    """逐空间枚举 Chrome profile（与 .ram_ui_data.py 同口径，严格白名单）。"""
    croot = os.path.join(HOME, "Library", "Application Support", "Google", "Chrome")
    lroot = os.path.join(HOME, "Library", "Caches", "Google", "Chrome")
    names = set()
    for base, need_prefs in ((croot, True), (lroot, False)):
        try:
            for d in os.listdir(base):
                if not CHROME_RE.match(d) or d.startswith(("Ident-", "System")):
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


def social_account_keys():
    social = _load_mod("wb_settings_social", ".ram_social.py")
    if not social:
        return []
    try:
        out = []
        for r in social.roots():
            if not os.path.isdir(r["data_root"]):
                continue
            for acc in social.user_dirs(r):
                if acc.startswith(".") or "/" in acc or acc in (".", ".."):
                    continue
                out.append("%s:%s" % (r["key"], acc))
        return out
    except Exception:
        return []


def _wb_flags(shutdown, boot, deletable, smart_clean):
    """统一项目默认值：智能缓写（smart_writeback）默认每个项目都开启。"""
    return {"shutdown_writeback": shutdown, "boot_restore": boot,
            "deletable": deletable, "smart_clean": smart_clean,
            "smart_writeback": True}


def project_default(item):
    """逐项目预写默认值：(关机写盘, 开机回写, 可删除, 智能清理, 智能缓写)。

    回写策略（重要高频状态）默认关机写盘、开机回写、不可自动删除；
    缓存策略（可再生）默认不写盘、不回写、可删除；
    Chrome 独立空间默认可删除，社交账户媒体默认写盘回写且不可自动删除。
    智能缓写对所有项目默认开启；是否实际生效由「已勾选内存盘（linked）」决定。
    """
    if isinstance(item, str):
        if item.startswith("cleanup:"):
            name = item[len("cleanup:"):]
            safe = name in ("records", "menu_history")
            return _wb_flags(True, True, not safe, not safe)
        if item.startswith("chrome:"):
            # Chrome Guest / 其他分身：独立身份浏览数据，默认不可删除、不清理
            is_default = item == "chrome:Default"
            return _wb_flags(False, False, is_default, is_default)
        if item.startswith("social:"):
            return _wb_flags(True, True, False, False)
        if item.startswith("user/auto_") or item.startswith("user_auto_"):
            # 用户手动纳入的文件夹：默认仅写回、不自动清理，是否可删由用户在缓存页自行勾选
            return _wb_flags(True, True, False, False)
        name = item.split("/", 1)[-1]
        if name in ("app_support", "http", "qq_cache", "qq_log", "caches", "logs"):
            return _wb_flags(True, True, False, False)
        return _wb_flags(False, False, True, True)
    policy = item.get("policy", "cache")
    name = item.get("name", "").split("/")[-1]
    if str(item.get("name", "")).startswith("user/auto_"):
        return _wb_flags(True, True, False, False)
    if policy == "writeback" and name in ("app_support", "http", "qq_cache", "qq_log", "caches", "logs"):
        return _wb_flags(True, True, False, False)
    return _wb_flags(False, False, True, True)


def _new_defaults(cfg):
    """只补缺省键，绝不覆盖用户已保存的设置。"""
    apps = _load_mod("wb_settings_apps", ".ram_apps.py")
    targets = apps.TARGETS if apps else []
    profiles = chrome_profile_names()
    accounts = social_account_keys()

    cp = cfg.setdefault("chrome_profiles", {})
    # Chrome 默认策略：仅 Default 勾选，分身空间一律不勾选
    for p in profiles:
        cp.setdefault(p, p == "Default")

    sa = cfg.setdefault("social_accounts", {})
    # 社交默认策略：全部账户勾选
    for k in accounts:
        sa.setdefault(k, True)

    ac = cfg.setdefault("auto_clean", {"default": True, "overrides": {}})
    ac.setdefault("default", True)
    ac.setdefault("overrides", {})

    prj = cfg.setdefault("projects", {})
    for t in targets:
        prj.setdefault(t["key"], project_default(t))
    for p in profiles:
        prj.setdefault("chrome:" + p, project_default("chrome:" + p))
    for k in accounts:
        prj.setdefault("social:" + k, project_default("social:" + k))
    for n in ("caches", "http", "records", "menu_history"):
        prj.setdefault("cleanup:" + n, project_default("cleanup:" + n))

    cfg.setdefault("manual_tier_mib", 0)
    cfg.setdefault("periodic_clean_minutes", 0)
    cfg.setdefault("cleanup_disabled", [])
    cfg.setdefault("smart_update_enabled", 1)
    sm = cfg.setdefault("smart_update_manual", {})
    if not isinstance(sm, dict):
        cfg["smart_update_manual"] = {}
    cfg.setdefault("smart_seen", [])
    pl = cfg.setdefault("pending_links", {})
    if not isinstance(pl, dict):
        cfg["pending_links"] = {}
    uf = cfg.setdefault("user_folders", {})
    if not isinstance(uf, dict):
        cfg["user_folders"] = {}
    sd = cfg.setdefault("subfolder_disabled", {})
    if not isinstance(sd, dict):
        cfg["subfolder_disabled"] = {}
    if cfg.get("periodic_clean_minutes") not in PERIODIC_CLEAN_CHOICES:
        cfg["periodic_clean_minutes"] = 0
    cfg.setdefault("version", 1)
    # 增量补齐新增字段 + 安全策略：Chrome 非默认身份（Guest/分身）一律不可删不清理
    for ident, vals in list(prj.items()):
        for k, v in project_default(ident).items():
            vals.setdefault(k, v)
        if ident.startswith("chrome:") and ident != "chrome:Default":
            vals["deletable"] = False
            vals["smart_clean"] = False
            ac["overrides"][ident] = False
        if vals.get("deletable") is False:
            ac["overrides"][ident] = False
            vals["smart_clean"] = False
    _apply_manual_sub_precedence(cfg)
    return cfg


def _canon_sub_key(ident, key):
    """社交按月缓存目录归一化键（cache/YYYY-MM/X -> cache/*/X）。"""
    if ident.startswith("social:"):
        return re.sub(r"((?:^|/)cache/)\d{4}-\d{2}/", r"\1*/", str(key))
    return str(key)


def _apply_manual_sub_precedence(cfg):
    """用户手动子目录开关优先：与禁用表冲突时以 smart_update_manual 为准并归一同月目录。

    修复历史版本遗留「手动 True 但禁用镜像仍含该键」导致 UI 显示已开启、守护却跳过
    （QQ/微信媒体目录未自动加载）的不一致；返回是否有变更。
    """
    sm = cfg.get("smart_update_manual") or {}
    sd = cfg.get("subfolder_disabled") or {}
    if not isinstance(sm, dict) or not isinstance(sd, dict):
        return False
    changed = False
    for token, want in list(sm.items()):
        if not isinstance(token, str) or "|" not in token:
            continue
        ident, key = token.split("|", 1)
        if not (ident.startswith("social:") or ident.startswith("chrome:")) or not key:
            continue
        cur = [x for x in (sd.get(ident) or []) if isinstance(x, str) and x]
        ck = _canon_sub_key(ident, key)
        matching = [x for x in cur if _canon_sub_key(ident, x) == ck]
        if bool(want):
            if matching:
                sd[ident] = sorted(x for x in cur if _canon_sub_key(ident, x) != ck)
                if not sd[ident]:
                    sd.pop(ident, None)
                changed = True
        else:
            if not matching:
                sd[ident] = sorted(set(cur + [key]))
                changed = True
    return changed


def _sub_mirror_texts(cfg):
    """权威 subfolder_disabled → Chrome/社交两个脚本可读的行式镜像。"""
    sd = cfg.get("subfolder_disabled") or {}
    clines, slines = [], []
    if isinstance(sd, dict):
        for ident, keys in sd.items():
            if not isinstance(keys, list):
                continue
            for k in keys:
                if not isinstance(k, str) or not k:
                    continue
                if ident.startswith("chrome:"):
                    prof = ident[len("chrome:"):]
                    if CHROME_RE.match(prof) and ":" in k:
                        base, sub = k.split(":", 1)
                        if base in ("croot", "lroot") and sub and "/" not in sub:
                            clines.append("%s|%s|%s" % (prof, base, sub))
                elif ident.startswith("social:"):
                    rkey = ident[len("social:"):].split(":")[0]
                    slines.append("%s:%s" % (rkey, k))
    return ("".join(x + "\n" for x in sorted(set(clines))),
            "".join(x + "\n" for x in sorted(set(slines))))


def _sub_cfg_from_mirrors(chrome_text, social_text):
    """行式镜像 → 权威 subfolder_disabled（白名单校验，忽略非法行）。"""
    out = {}
    for ln in chrome_text.splitlines():
        parts = ln.strip().split("|")
        if len(parts) != 3 or not CHROME_RE.match(parts[0]) or parts[1] not in ("croot", "lroot"):
            continue
        if not parts[2] or "/" in parts[2] or "\\" in parts[2] or parts[2] in (".", ".."):
            continue
        out.setdefault("chrome:" + parts[0], []).append(parts[1] + ":" + parts[2])
    for ln in social_text.splitlines():
        line = ln.strip()
        if ":" not in line:
            continue
        rkey, rel = line.split(":", 1)
        acc = rel.split("/", 1)[0] if "/" in rel else ""
        if not rkey or not acc or not rel or "/" in acc or ".." in rel or ".." in acc:
            continue
        out.setdefault("social:" + rkey + ":" + acc, []).append(rel)
    return {k: sorted(set(v)) for k, v in out.items()}


def _expected_mirrors(cfg):
    cp = cfg.get("chrome_profiles", {})
    sa = cfg.get("social_accounts", {})
    disabled = [p for p in chrome_profile_names() if not cp.get(p, p == "Default")]
    sdis = [k for k in social_account_keys() if not sa.get(k, True)]
    ac = cfg.setdefault("auto_clean", {"default": True, "overrides": {}})
    ct, st = _sub_mirror_texts(cfg)
    return {
        MANUAL_TIER: "%d\n" % int(cfg.get("manual_tier_mib") or 0),
        PROFILE_STATE: "".join(x + "\n" for x in disabled),
        SOCIAL_STATE: "".join(x + "\n" for x in sdis),
        CHROME_SUB_STATE: ct,
        SOCIAL_SUB_STATE: st,
        AUTO_CLEAN: json.dumps(ac, ensure_ascii=False, sort_keys=True) + "\n",
        PROJECTS_FILE: json.dumps(
            {"version": 1, "projects": cfg.get("projects", {})}, ensure_ascii=False, sort_keys=True) + "\n",
    }


def _read_text(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def _reconcile_mirrors(cfg):
    """镜像与权威源内容不一致即视为外部脚本修改，先回灌配置中心再重写镜像。"""
    exp = _expected_mirrors(cfg)
    mt = _read_text(MANUAL_TIER)
    if mt is not None and mt != exp[MANUAL_TIER]:
        try:
            v = int(mt.strip() or "0")
            if v == 0 or 1024 <= v <= 16384:
                cfg["manual_tier_mib"] = v
        except Exception:
            pass
    ps = _read_text(PROFILE_STATE)
    if ps is not None and ps != exp[PROFILE_STATE]:
        disabled = set(_read_lines(PROFILE_STATE))
        cp = cfg.setdefault("chrome_profiles", {})
        for p in chrome_profile_names():
            cp[p] = p not in disabled
    ss = _read_text(SOCIAL_STATE)
    if ss is not None and ss != exp[SOCIAL_STATE]:
        disabled = set(_read_lines(SOCIAL_STATE))
        sa = cfg.setdefault("social_accounts", {})
        for k in social_account_keys():
            sa[k] = k not in disabled
    ac = _read_text(AUTO_CLEAN)
    if ac is not None and ac != exp[AUTO_CLEAN]:
        d = _read_json(AUTO_CLEAN, {})
        if "default" in d:
            cfg["auto_clean"]["default"] = bool(d["default"])
        if isinstance(d.get("overrides"), dict):
            cfg["auto_clean"]["overrides"].update(
                {str(k): bool(v) for k, v in d["overrides"].items()})
    ct = _read_text(CHROME_SUB_STATE)
    st = _read_text(SOCIAL_SUB_STATE)
    if (ct is not None or st is not None) and (ct != exp[CHROME_SUB_STATE] or st != exp[SOCIAL_SUB_STATE]):
        sd = cfg.setdefault("subfolder_disabled", {})
        for k in list(sd):
            if k.startswith("chrome:") or k.startswith("social:"):
                sd.pop(k, None)
        sd.update(_sub_cfg_from_mirrors(ct or "", st or ""))
    return cfg


def _sync_mirrors(cfg):
    for path, text in _expected_mirrors(cfg).items():
        _write_if_changed(path, text)


def load(reconcile=True):
    try:
        with open(SETTINGS, encoding="utf-8") as f:
            old_text = f.read()
    except OSError:
        old_text = ""
    cfg = _read_json(SETTINGS, {})
    fresh = not cfg.get("initialized")
    if reconcile:
        _reconcile_mirrors(cfg)
    _new_defaults(cfg)
    cfg["initialized"] = True
    text = json.dumps(cfg, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    # 仅在内容实际变化时落盘：避免每次 helper 调用都原子重写 settings.json（降低真实磁盘写入）
    if text != old_text:
        _atomic_write(SETTINGS, text)
    if reconcile or fresh:
        _sync_mirrors(cfg)
    return cfg


def _save(cfg):
    _atomic_write(SETTINGS, json.dumps(cfg, ensure_ascii=False, sort_keys=True, indent=2) + "\n")


def save(cfg, sync=True):
    _new_defaults(cfg)
    _save(cfg)
    if sync:
        _sync_mirrors(cfg)
    return cfg


def known_ids(cfg=None):
    cfg = cfg or load(reconcile=False)
    apps = _load_mod("wb_settings_apps", ".ram_apps.py")
    ids = [t["key"] for t in (apps.TARGETS if apps else [])]
    ids += ["chrome:" + p for p in chrome_profile_names()]
    ids += ["social:" + k for k in social_account_keys()]
    ids += ["cleanup:" + n for n in ("caches", "http", "records", "menu_history")]
    return ids


def effective(cfg, ident):
    ac = cfg["auto_clean"]
    vals = dict(cfg["projects"].get(ident) or project_default(ident))
    vals["auto_clean"] = bool(ac["overrides"].get(ident, ac["default"])) and vals.get("deletable", True)
    vals["smart_clean"] = bool(vals.get("smart_clean", False)) and vals.get("deletable", True)
    vals["smart_writeback"] = bool(vals.get("smart_writeback", True))
    return vals


def project_set(ident, field, enabled):
    if field not in FIELDS:
        return {"ok": False, "error": "unknown field"}
    cfg = load()
    if ident not in known_ids(cfg):
        return {"ok": False, "error": "unknown project id"}
    vals = cfg["projects"].setdefault(ident, project_default(ident))
    if field == "smart_clean" and enabled and vals.get("deletable") is False:
        return {"ok": False, "error": "该项目已设为不可删除，不能开启智能清理"}
    vals[field] = bool(enabled)
    if field == "deletable" and not enabled:
        cfg["auto_clean"]["overrides"][ident] = False
        vals["smart_clean"] = False
    save(cfg)
    return {"ok": True, "id": ident, "field": field, "value": bool(enabled),
            "project": effective(cfg, ident)}


def set_chrome_profile(prof, enabled):
    cfg = load()
    if not CHROME_RE.match(prof) or prof in (".", ".."):
        return {"ok": False, "error": "非法 Chrome 空间名"}
    cfg["chrome_profiles"][prof] = bool(enabled)
    save(cfg)
    return {"ok": True, "id": "chrome:" + prof, "enabled": bool(enabled)}


def set_social_account(key, enabled):
    cfg = load()
    if key not in social_account_keys():
        return {"ok": False, "error": "未知社交账户"}
    cfg["social_accounts"][key] = bool(enabled)
    save(cfg)
    return {"ok": True, "id": "social:" + key, "enabled": bool(enabled)}


def set_subfolder(ident, key, enabled):
    """持久化单个子目录是否走内存盘；enabled=True 表示从禁用表移除。"""
    cfg = load()
    sd = cfg.setdefault("subfolder_disabled", {})
    if not isinstance(sd, dict):
        sd = cfg["subfolder_disabled"] = {}
    cur = set(sd.get(ident) or [])
    if enabled:
        cur.discard(key)
    else:
        cur.add(key)
    if cur:
        sd[ident] = sorted(cur)
    else:
        sd.pop(ident, None)
    save(cfg)
    return {"ok": True, "id": ident, "sub": key, "enabled": bool(enabled)}


def set_sub_pref(ident, key, enabled):
    """一次 load/save 原子写入子目录开关：禁用表 + 用户手动覆盖表同时生效，避免并发丢更新。"""
    cfg = load()
    sd = cfg.setdefault("subfolder_disabled", {})
    if not isinstance(sd, dict):
        sd = cfg["subfolder_disabled"] = {}
    cur = set(sd.get(ident) or [])
    if enabled:
        cur.discard(key)
    else:
        cur.add(key)
    if cur:
        sd[ident] = sorted(cur)
    else:
        sd.pop(ident, None)
    sm = cfg.setdefault("smart_update_manual", {})
    if not isinstance(sm, dict):
        sm = cfg["smart_update_manual"] = {}
    sm["%s|%s" % (ident, key)] = bool(enabled)
    save(cfg)
    return {"ok": True, "id": ident, "sub": key, "enabled": bool(enabled)}


def set_smart_update_enabled(enabled):
    """每日智能更新开关（持久化权威源）。"""
    cfg = load()
    cfg["smart_update_enabled"] = 1 if enabled else 0
    save(cfg)
    return {"ok": True, "smart_update_enabled": bool(cfg["smart_update_enabled"])}


def set_smart_manual(ident, key, want):
    """记录用户手动覆盖的目标状态（True/False），避免每日智能算法覆盖用户选择。"""
    cfg = load()
    sm = cfg.setdefault("smart_update_manual", {})
    if not isinstance(sm, dict):
        sm = cfg["smart_update_manual"] = {}
    sm["%s|%s" % (ident, key)] = bool(want)
    save(cfg)
    return {"ok": True, "manual_count": len(sm)}


def commit_new_sub_defaults(tokens, disabled):
    """记录首次扫描到的子目录并按推荐值写入禁用表；仅处理未见过的 token。"""
    cfg = load()
    seen = set(cfg.get("smart_seen") or [])
    fresh = [t for t in tokens if t not in seen]
    if not fresh:
        return 0
    seen.update(fresh)
    cfg["smart_seen"] = sorted(seen)
    sd = cfg.setdefault("subfolder_disabled", {})
    if not isinstance(sd, dict):
        sd = cfg["subfolder_disabled"] = {}
    for token in fresh:
        ident, key = token.split("|", 1)
        cur = set(sd.get(ident) or [])
        if disabled.get(token):
            cur.add(key)
        else:
            cur.discard(key)
        if cur:
            sd[ident] = sorted(cur)
        else:
            sd.pop(ident, None)
    save(cfg)
    return len(fresh)


def set_pending_link(key, want):
    """记录运行中应用/未挂载时用户期望的链接状态，待退出/挂载后由守护生效。"""
    cfg = load()
    pl = cfg.setdefault("pending_links", {})
    if not isinstance(pl, dict):
        pl = cfg["pending_links"] = {}
    pl[str(key)] = bool(want)
    save(cfg)
    return {"ok": True, "key": str(key), "want": bool(want)}


def clear_pending_link(key):
    cfg = load()
    pl = cfg.get("pending_links")
    if isinstance(pl, dict) and str(key) in pl:
        pl.pop(str(key), None)
        save(cfg)
    return {"ok": True, "key": str(key)}


def set_user_folder(fid, meta, enabled=True):
    """用户勾选纳入/取消纳入的扫描文件夹（永久保存，作为缓存页动态项目的来源）。"""
    import hashlib
    fid = str(fid)
    if not re.match(r"^[A-Za-z0-9_-]{4,40}$", fid):
        return {"ok": False, "error": "非法文件夹 ID"}
    path = os.path.abspath(str((meta or {}).get("path") or ""))
    home = os.path.expanduser("~")
    if not path.startswith(home + os.sep) or path == home:
        return {"ok": False, "error": "仅允许用户主目录内的文件夹"}
    low = path.lower()
    if any(tok in low for tok in ("/library/keychains", "/cookies", "/login data", "keychain")):
        return {"ok": False, "error": "敏感目录不纳入内存盘"}
    cfg = load()
    uf = cfg.setdefault("user_folders", {})
    if not isinstance(uf, dict):
        uf = cfg["user_folders"] = {}
    policy = str((meta or {}).get("policy") or "writeback")
    if policy not in ("cache", "writeback"):
        policy = "writeback"
    rec = {
        "path": path,
        "name": str((meta or {}).get("name") or os.path.basename(path)),
        "title": str((meta or {}).get("title") or (meta or {}).get("name") or os.path.basename(path)),
        "category": str((meta or {}).get("category") or "应用数据"),
        "app": str((meta or {}).get("app") or "User"),
        "policy": policy,
        "enabled": bool(enabled),
        "added": int(time.time()),
    }
    uf[fid] = rec
    save(cfg)
    return {"ok": True, "id": fid, "folder": rec}


def remove_user_folder(fid):
    cfg = load()
    uf = cfg.get("user_folders")
    if isinstance(uf, dict) and str(fid) in uf:
        uf.pop(str(fid), None)
        pl = cfg.get("pending_links")
        if isinstance(pl, dict):
            pl.pop("user_auto_" + str(fid), None)
        save(cfg)
    return {"ok": True, "id": str(fid)}


def add_custom_folder(fid, meta):
    """登记用户自定义目录（仅进入候选列表，尚未加入缓存/内存盘；不移动任何文件）。"""
    fid = str(fid)
    if not re.match(r"^[A-Za-z0-9_-]{4,40}$", fid):
        return {"ok": False, "error": "非法文件夹 ID"}
    path = os.path.abspath(str((meta or {}).get("path") or ""))
    home = os.path.expanduser("~")
    if not path.startswith(home + os.sep) or path == home:
        return {"ok": False, "error": "仅允许用户主目录内的文件夹"}
    low = path.lower()
    if any(tok in low for tok in ("/library/keychains", "/cookies", "/login data", "keychain")):
        return {"ok": False, "error": "敏感目录不纳入内存盘"}
    cfg = load()
    cf = cfg.setdefault("custom_folders", {})
    if not isinstance(cf, dict):
        cf = cfg["custom_folders"] = {}
    rec = {
        "path": path,
        "name": str((meta or {}).get("name") or os.path.basename(path)),
        "title": str((meta or {}).get("title") or (meta or {}).get("name") or os.path.basename(path)),
        "category": str((meta or {}).get("category") or "应用数据"),
        "app": str((meta or {}).get("app") or "User"),
        "added": int(time.time()),
    }
    cf[fid] = rec
    save(cfg)
    return {"ok": True, "id": fid, "folder": rec}


def remove_custom_folder(fid):
    """仅从自定义目录候选列表移除登记；不触碰 user_folders（已加入缓存的需先移出缓存）。"""
    cfg = load()
    cf = cfg.get("custom_folders")
    if isinstance(cf, dict) and str(fid) in cf:
        cf.pop(str(fid), None)
        save(cfg)
    return {"ok": True, "id": str(fid)}


def clear_smart_manual():
    cfg = load()
    cfg["smart_update_manual"] = {}
    save(cfg)
    return {"ok": True, "manual_count": 0}


def set_manual_tier(mib):
    cfg = load()
    val = 0 if int(mib) == 0 else min(max(int(mib), 1024), 16384)
    cfg["manual_tier_mib"] = val
    save(cfg)
    return {"ok": True, "manual_tier_mib": val}


def set_periodic_clean(minutes):
    """设置循环定时智能清理周期（分钟）；0=关闭，非法值回退关闭。"""
    try:
        val = int(minutes)
    except (TypeError, ValueError):
        val = 0
    if val not in PERIODIC_CLEAN_CHOICES:
        val = 0
    cfg = load()
    cfg["periodic_clean_minutes"] = val
    save(cfg)
    return {"ok": True, "periodic_clean_minutes": val,
            "choices": list(PERIODIC_CLEAN_CHOICES)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--init", action="store_true")
    ap.add_argument("--dump", action="store_true")
    ap.add_argument("--sync", action="store_true")
    ap.add_argument("--set", default="", help="<id>:<field>:0|1")
    a = ap.parse_args()
    if a.set:
        parts = a.set.rsplit(":", 1)
        if len(parts) != 2 or parts[1] not in ("0", "1"):
            print(json.dumps({"ok": False, "error": "格式应为 <id>:<field>:0|1"}, ensure_ascii=False))
            return 2
        ident, field = parts[0].rsplit(":", 1)
        print(json.dumps(project_set(ident, field, parts[1] == "1"), ensure_ascii=False))
        return 0
    cfg = load(reconcile=True)
    if a.dump:
        print(json.dumps({
            "path": SETTINGS, "initialized": cfg["initialized"],
            "manual_tier_mib": cfg["manual_tier_mib"],
            "chrome_profiles": cfg["chrome_profiles"],
            "social_accounts": cfg["social_accounts"],
            "auto_clean": cfg["auto_clean"],
            "projects": {k: effective(cfg, k) for k in cfg["projects"]},
            "project_count": len(cfg["projects"]),
        }, ensure_ascii=False, sort_keys=True))
    else:
        print(json.dumps({"ok": True, "path": SETTINGS,
                          "projects": len(cfg["projects"]),
                          "chrome_profiles": cfg["chrome_profiles"],
                          "social_accounts": cfg["social_accounts"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
