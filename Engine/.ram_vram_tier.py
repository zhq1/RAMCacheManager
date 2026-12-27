#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""显存优先的智能缓存放置层（VRAM-first tier placement）。

放置策略（与用户约定一致）：
  1) 显存卷开启且挂载：可重建缓存目录优先放入 /Volumes/RAMCacheVRAM/_tier/<key>；
  2) 显存卷关闭 / 无 GPU / 未挂载：回退 /Volumes/RAMcache/_vramfb/<key>（默认内存盘规则）；
  3) 显存卷满或达到上限：按 LRU（最久未使用先出）迁回内存盘并改链；仍放不下则回退内存盘/保持物理盘；
  4) 任何一步失败都不阻塞程序：确保原路径仍可用（回退物理目录），只记录状态。

只管理「可重建缓存」类目标；登录态/凭据/数据库/文档/聊天记录永不纳管。
仅处理三类源路径：
  - 真实目录（首次迁移，迁入当前最优层）
  - 指向本模块 <vram|ram>/_tier|_vramfb 的受管软链（随显存状态升降层）
  - 其它软链（例如既有的内存盘纳管、应用自身软链）一律跳过，不抢占、不改写。
"""
import argparse
import errno
import json
import os
import shutil
import sys
import time

DEFAULT_VRAM_MNT = "/Volumes/RAMCacheVRAM"
DEFAULT_RAM_MNT = "/Volumes/RAMcache"
VRAM_DIR = "_tier"
RAM_DIR = "_vramfb"
RESERVE_MIB = 8.0
STATUS_FRESH_SEC = 15.0

SENSITIVE_TOKENS = (
    "cookie", "preference", "keychain", "login", "account", "token", "secret",
    "credential", "password", ".db", "sqlite", "chat", "message", "sqllite",
    "document", "desktop", "photos", "mail", "calendar", "contacts", "notes",
)
# 智能匹配规则：仅可重建缓存/构建中间产物/临时解包/归档日志/索引与缩略图缓存
RULES = [
    ("ccache", "编译缓存", ("~/.ccache", "~/Library/Caches/ccache")),
    ("pip", "构建缓存", ("~/Library/Caches/pip", "~/.cache/pip")),
    ("npm", "构建缓存", ("~/.npm/_cacache",)),
    ("pnpm_store", "构建缓存", ("~/Library/pnpm/store",)),
    ("pnpm_cache", "构建缓存", ("~/Library/Caches/pnpm",)),
    ("yarn", "构建缓存", ("~/Library/Caches/Yarn", "~/.yarn/berry/cache")),
    ("uv", "构建缓存", ("~/.cache/uv",)),
    ("cargo_registry", "构建缓存", ("~/.cargo/registry",)),
    ("gradle", "构建缓存", ("~/.gradle/caches",)),
    ("go_mod", "构建缓存", ("~/go/pkg/mod/cache",)),
    ("xcode_derived", "构建中间产物", ("~/Library/Developer/Xcode/DerivedData",)),
    ("cocoapods", "构建缓存", ("~/.cocoapods/repos",)),
    ("homebrew", "构建缓存", ("~/Library/Caches/Homebrew",)),
    ("tmp_unpack", "临时解包", ("~/Library/Caches/ramcache_tmp", "~/Library/Caches/wb_unpack")),
    ("logs_archived", "归档日志", ("~/Library/Logs/ramcache_archived", "~/.ramcache/archived_logs")),
    ("thumbs", "索引/缩略图", ("~/Library/Caches/ramcache_thumbs", "~/Library/Caches/ramcache_index")),
]


def ram_home():
    return os.environ.get("WB_RAM_HOME") or os.path.expanduser(
        "~/Library/Application Support/RAMCacheManager")


def vram_mnt():
    return os.environ.get("WB_VRAM_MNT") or os.environ.get("WB_VRAM_TIER_VRAM_MNT") or DEFAULT_VRAM_MNT


def ram_mnt():
    return os.environ.get("WB_RAM_MNT") or os.environ.get("WB_VRAM_TIER_RAM_MNT") or DEFAULT_RAM_MNT


def status_path():
    return os.environ.get("WB_VRAM_TIER_STATUS") or os.path.join(ram_home(), "vramfs_status.json")


def state_path():
    return os.environ.get("WB_VRAM_TIER_STATE") or os.path.join(ram_home(), "vram_tier.json")


def report_path():
    return os.environ.get("WB_VRAM_TIER_REPORT") or os.path.join(ram_home(), "vram_tier_status.json")


def log_line(msg):
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        sys.stderr.write("[vram_tier %s] %s\n" % (ts, msg))
        sys.stderr.flush()
    except Exception:
        pass


def _load_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, type(default)) else default
    except (OSError, ValueError):
        return default


def _atomic_write(path, data):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp.%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
        os.replace(tmp, path)
    except OSError as e:
        log_line("write %s failed: %r" % (path, e))


def _real_mounted(path):
    """挂载判定：环境变量测试模式允许临时目录模拟挂载点。"""
    if os.environ.get("WB_VRAM_TIER_TEST_MOUNT") == "1":
        return os.path.isdir(path)
    try:
        return os.path.isdir(path) and os.path.ismount(path)
    except OSError:
        return False


def vram_active(now=None):
    """显存优先层是否生效：守护心跳新鲜 + enabled + mounted + 挂载点真实存在。"""
    now = time.time() if now is None else now
    d = _load_json(status_path(), {})
    if not isinstance(d, dict) or not d.get("daemon"):
        return False, "显存守护未就绪"
    if not d.get("enabled"):
        return False, "显存卷未开启"
    if not d.get("mounted"):
        return False, "显存卷未挂载"
    hb = d.get("heartbeat") or d.get("updated") or 0
    try:
        if now - float(hb) > STATUS_FRESH_SEC:
            return False, "显存守护心跳超时"
    except (TypeError, ValueError):
        return False, "显存状态无效"
    if not _real_mounted(vram_mnt()):
        return False, "显存卷挂载点不可用"
    return True, "显存卷已挂载"


def vram_free_mib():
    """按守护状态计算显存卷还可写入的容量（扣除当前已用与安全余量）。"""
    d = _load_json(status_path(), {})
    if not isinstance(d, dict):
        return 0.0
    try:
        quota = float(d.get("quota_mib") or 0)
        used = float(d.get("used_mib") or 0)
    except (TypeError, ValueError):
        return 0.0
    if quota <= 0:
        return 0.0
    return max(0.0, quota - used - RESERVE_MIB)


def is_sensitive(path):
    low = os.path.abspath(os.path.expanduser(path)).lower()
    base = os.path.basename(low)
    for tok in SENSITIVE_TOKENS:
        if tok.startswith("."):
            if tok in base:
                return True
        elif tok in low:
            # 允许目录名包含缓存语义前缀（如 cache）但不允许敏感词
            return True
    return False


def classify(path):
    """智能匹配：返回 (category, rule_key) 或 (None, None)。只匹配白名单语义。"""
    p = os.path.abspath(os.path.expanduser(path))
    if is_sensitive(p):
        return None, None
    for key, cat, pats in RULES:
        for pat in pats:
            q = os.path.abspath(os.path.expanduser(pat))
            if p == q or p.startswith(q + os.sep):
                return cat, key
    base = os.path.basename(p).lower()
    low = p.lower()
    if base in ("ccache", ".ccache") or "/.ccache/" in low:
        return "编译缓存", "ccache"
    if "/pip/" in low and ("cache" in low):
        return "构建缓存", "pip"
    if base in ("_cacache", "npm-cache") or "/.npm/" in low:
        return "构建缓存", "npm"
    if base == "deriveddata" and "/xcode/" in low:
        return "构建中间产物", "xcode_derived"
    if "thumbnail" in low and "cache" in low:
        return "索引/缩略图", "thumbs"
    if "tmp_unpack" in low or "unpack" in base:
        return "临时解包", "tmp_unpack"
    if "archive" in low and ("log" in low or "日志" in p):
        return "归档日志", "logs_archived"
    if base in ("target", "build", "dist") and ("/target" in low or "/build" in low):
        return "构建中间产物", "build_out"
    return None, None


def candidate_paths():
    """规则路径 + 可选自定义目标（vram_tier_targets.json），逐实例展开。"""
    out = []          # [(key, category, path)]
    seen = set()
    if os.environ.get("WB_VRAM_TIER_ONLY_CUSTOM") != "1":
        for key, cat, pats in RULES:
            for pat in pats:
                p = os.path.abspath(os.path.expanduser(pat))
                if p not in seen:
                    seen.add(p)
                    out.append((key, cat, p))
    cfg = _load_json(os.path.join(ram_home(), "vram_tier_targets.json"), {})
    if isinstance(cfg, dict):
        for item in (cfg.get("targets") or []):
            if not isinstance(item, dict):
                continue
            p = os.path.abspath(os.path.expanduser(str(item.get("path") or "")))
            key = str(item.get("key") or "")
            cat = str(item.get("category") or "自定义缓存")
            if not p or not key or not (p.startswith(os.path.expanduser("~") + os.sep) or p.startswith("/tmp/")):
                continue
            if is_sensitive(p) or p in seen:
                continue
            seen.add(p)
            out.append((key, cat, p))
    return out


def _dir_size(path, limit=1 << 34):
    total = 0
    try:
        if os.path.islink(path):
            path = os.path.realpath(path)
        if os.path.isfile(path):
            return os.path.getsize(path)
        for dp, dns, fns in os.walk(path, followlinks=False):
            dns[:] = [d for d in dns if d not in (".TemporaryItems", ".Trashes", ".fseventsd")]
            for fn in fns:
                fp = os.path.join(dp, fn)
                try:
                    if not os.path.islink(fp):
                        total += os.path.getsize(fp)
                except OSError:
                    pass
            if total >= limit:
                break
    except OSError:
        pass
    return total


def _mtime(path):
    """目录最近使用时间：目录自身 mtime 与顶层条目最大 mtime。"""
    try:
        p = os.path.realpath(path) if os.path.islink(path) else path
        if not os.path.isdir(p):
            return 0.0
        ts = os.path.getmtime(p)
        for name in os.listdir(p):
            try:
                ts = max(ts, os.path.getmtime(os.path.join(p, name)))
            except OSError:
                pass
        return ts
    except OSError:
        return 0.0


def _managed_root(path):
    """若 path 是指向本模块管理根的软链，返回 'vram' / 'ram'，否则 None。"""
    if not os.path.islink(path):
        return None
    try:
        rp = os.path.realpath(path)
    except OSError:
        return None
    vroot = os.path.join(os.path.realpath(vram_mnt()), VRAM_DIR)
    rroot = os.path.join(os.path.realpath(ram_mnt()), RAM_DIR)
    if rp == vroot or rp.startswith(vroot + os.sep):
        return "vram"
    if rp == rroot or rp.startswith(rroot + os.sep):
        return "ram"
    return None


def _target_for(key, tier):
    if tier == "vram":
        return os.path.join(vram_mnt(), VRAM_DIR, key)
    return os.path.join(ram_mnt(), RAM_DIR, key)


def _copy_contents(src, dst):
    """把 src 目录内容复制到 dst（dst 已存在则合并）；返回是否成功。保留符号链接与 mtime。"""
    os.makedirs(dst, exist_ok=True)
    try:
        for entry in os.listdir(src):
            s = os.path.join(src, entry)
            d = os.path.join(dst, entry)
            if os.path.isdir(s) and not os.path.islink(s):
                shutil.copytree(s, d, symlinks=True, dirs_exist_ok=True,
                                ignore=shutil.ignore_patterns(".TemporaryItems", ".Trashes"))
            else:
                if os.path.lexists(d):
                    if os.path.isdir(d) and not os.path.islink(d):
                        shutil.rmtree(d, ignore_errors=True)
                    else:
                        os.unlink(d)
                if os.path.islink(s):
                    os.symlink(os.readlink(s), d)
                else:
                    shutil.copy2(s, d)
        return True
    except (OSError, shutil.Error) as e:
        log_line("copy %s -> %s failed: %r" % (src, dst, e))
        return False


def _remove_tree(path):
    try:
        if os.path.islink(path) or os.path.isfile(path):
            os.unlink(path)
        elif os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
    except OSError:
        pass


def _ensure_physical(path):
    """确保原路径存在且不是悬空软链（最终回退，保证程序不被阻塞）。"""
    if os.path.islink(path):
        try:
            if os.path.isdir(path) and os.path.realpath(path) != os.path.abspath(path):
                # 若链接目标不存在则删除悬空链，重建真实目录
                if not os.path.exists(os.path.realpath(path)):
                    os.unlink(path)
                else:
                    return True
            else:
                return True
        except OSError:
            try:
                os.unlink(path)
            except OSError:
                return False
    if not os.path.exists(path):
        try:
            os.makedirs(path, exist_ok=True)
        except OSError:
            return False
    return True


def _repoint(path, target):
    """原子改链：path -> target（目标目录已就绪）。支持 path 为软链/文件/真实目录。"""
    try:
        os.makedirs(target, exist_ok=True)
        tmp = path + ".wb_tier_tmp"
        bak = path + ".wb_tier_bak"
        for junk in (tmp, bak):
            if os.path.lexists(junk):
                if os.path.isdir(junk) and not os.path.islink(junk):
                    shutil.rmtree(junk, ignore_errors=True)
                else:
                    os.unlink(junk)
        os.symlink(target, tmp)
        backup = None
        try:
            if os.path.lexists(path):
                if os.path.isdir(path) and not os.path.islink(path):
                    os.rename(path, bak)
                    backup = bak
                # 文件/软链：os.replace 可原子覆盖
                os.replace(tmp, path)
            else:
                os.replace(tmp, path)
            if backup:
                shutil.rmtree(backup, ignore_errors=True)
            return True
        except OSError:
            # 回滚：恢复原目录
            if backup and not os.path.lexists(path):
                try:
                    os.rename(backup, path)
                except OSError:
                    pass
            raise
    except OSError as e:
        log_line("repoint %s -> %s failed: %r" % (path, target, e))
        try:
            if os.path.lexists(path + ".wb_tier_tmp"):
                os.unlink(path + ".wb_tier_tmp")
        except OSError:
            pass
        return False


def _migrate_real_to(src, tier, key):
    """首次纳管：把真实目录迁到指定层的管理根并改为软链。失败回滚物理目录。"""
    target = _target_for(key, tier)
    if os.path.lexists(target):
        # 目标已有旧数据（例如上次未清理）：合并保留目标旧数据，源仍迁入
        pass
    if os.path.islink(src):
        return False, "源已是软链"
    if not os.path.isdir(src):
        return False, "源目录不存在"
    os.makedirs(os.path.dirname(target), exist_ok=True)
    # 先复制到临时目录，成功后替换；避免跨卷 rename 失败或半途丢数据
    tmp = target + ".tier_tmp"
    _remove_tree(tmp)
    if not _copy_contents(src, tmp):
        _remove_tree(tmp)
        return False, "复制失败"
    if os.path.lexists(target):
        _remove_tree(target)
    try:
        os.rename(tmp, target)
    except OSError:
        if not _copy_contents(tmp, target):
            _remove_tree(tmp)
            return False, "目标落位失败"
        _remove_tree(tmp)
    ok = _repoint(src, target)
    if not ok:
        # 未能改链：删除已复制目标，保留物理源
        _remove_tree(target)
        return False, "改链失败"
    return True, "ok"


def _shift_tier(src, key, from_tier, to_tier, include_source=False):
    """受管软链换层：复制数据到新层目标并改链，保留旧层可作为清理。"""
    old_target = _target_for(key, from_tier)
    if os.path.islink(src):
        try:
            old_target = os.path.realpath(src)
        except OSError:
            pass
    new_target = _target_for(key, to_tier)
    if os.path.realpath(src) == os.path.realpath(new_target) and os.path.isdir(new_target):
        return True, "already"
    os.makedirs(os.path.dirname(new_target), exist_ok=True)
    if os.path.isdir(old_target):
        tmp = new_target + ".tier_tmp"
        _remove_tree(tmp)
        if not _copy_contents(old_target, tmp):
            _remove_tree(tmp)
            return False, "复制失败"
        if os.path.lexists(new_target):
            _remove_tree(new_target)
        try:
            os.rename(tmp, new_target)
        except OSError:
            if not _copy_contents(tmp, new_target):
                _remove_tree(tmp)
                return False, "目标落位失败"
            _remove_tree(tmp)
    else:
        os.makedirs(new_target, exist_ok=True)
    if not _repoint(src, new_target):
        return False, "改链失败"
    if os.path.isdir(old_target) and os.path.realpath(old_target) != os.path.realpath(new_target):
        _remove_tree(old_target)
    return True, "ok"


def _restore_to_physical(src, key, from_tier):
    """显存卷/内存盘都不可用时的最终回退：把管理根数据复制回真实目录并去掉软链。"""
    target = _target_for(key, from_tier) if from_tier else ""
    try:
        rp = os.path.realpath(src) if os.path.islink(src) else ""
    except OSError:
        rp = ""
    if rp and (not target or rp != target) and from_tier is None:
        return False
    src_data = rp if rp and os.path.isdir(rp) else target
    tmp = src + ".wb_tier_restore"
    _remove_tree(tmp)
    os.makedirs(tmp, exist_ok=True)
    ok_copy = True
    if src_data and os.path.isdir(src_data):
        ok_copy = _copy_contents(src_data, tmp)
    if not ok_copy:
        # 旧层不可读（如已卸载的显存卷）：仍以空物理目录恢复，保证程序不被阻塞（缓存可再生）
        _remove_tree(tmp)
        os.makedirs(tmp, exist_ok=True)
    try:
        if os.path.islink(src):
            os.unlink(src)
        elif os.path.isdir(src):
            # 仍是原目录，无需恢复
            _remove_tree(tmp)
            return True
    except OSError:
        _remove_tree(tmp)
        return False
    try:
        os.rename(tmp, src)
    except OSError:
        if not _copy_contents(tmp, src):
            _remove_tree(tmp)
            return False
        _remove_tree(tmp)
    if os.path.isdir(src_data):
        _remove_tree(src_data)
    return True


def _load_state():
    d = _load_json(state_path(), {})
    if not isinstance(d, dict):
        d = {}
    if not isinstance(d.get("entries"), dict):
        d["entries"] = {}
    return d


def _record(entries, key, path, cat, tier, target, status="ok"):
    entries[key] = {
        "path": path,
        "category": cat,
        "tier": tier,
        "target": target,
        "bytes": _dir_size(path) if os.path.exists(path) else 0,
        "last_used": _mtime(path),
        "status": status,
        "updated": time.time(),
    }


def enforce(now=None, dry_run=False, max_items=64):
    """执行一次显存优先放置/回退/LRU。永不抛出：任何单项失败仅记录并保证原路径可用。"""
    now = time.time() if now is None else now
    st = _load_state()
    entries = st["entries"]
    active, active_reason = vram_active(now)
    ram_ok = _real_mounted(ram_mnt())
    actions = []
    errors = []
    cands = []
    seen_paths = set()
    for key, cat, p in candidate_paths():
        cands.append((key, cat, p))
        seen_paths.add(p)
    # 已纳管但规则路径已变化的条目（例如自定义目标删除后仍有软链）也纳入维护
    for key, ent in list(entries.items()):
        p = ent.get("path") if isinstance(ent, dict) else ""
        if p and p not in seen_paths and os.path.islink(p) and _managed_root(p):
            cands.append((key, ent.get("category") or "缓存", p))
    managed_keys = set(entries.keys())
    processed = 0
    for key, cat, p in cands:
        if processed >= max_items:
            break
        try:
            if is_sensitive(p):
                continue
            is_link = os.path.islink(p)
            mroot = _managed_root(p) if is_link else None
            if is_link and not mroot:
                continue  # 其它软链（既有内存盘/应用自身）不抢占
            if not is_link and not os.path.isdir(p):
                # 目录不存在：清理失效条目（不动其它路径）
                if key in entries and not os.path.lexists(p):
                    entries.pop(key, None)
                continue
            processed += 1
            ent = entries.get(key, {})
            # 1) 显存不可用：受管显存链迁回内存盘，内存盘也不可用则恢复物理目录
            if not active:
                if is_link and mroot == "vram":
                    if ram_ok:
                        ok, why = _shift_tier(p, key, "vram", "ram")
                        if ok:
                            _record(entries, key, p, cat, "ram", _target_for(key, "ram"), "fallback_ram")
                            actions.append((key, "vram->ram", why))
                        else:
                            errors.append((key, why))
                    else:
                        ok = _restore_to_physical(p, key, "vram")
                        if ok:
                            _record(entries, key, p, cat, "disk", "", "fallback_disk")
                            actions.append((key, "vram->disk", "ok"))
                        else:
                            _ensure_physical(p)
                            errors.append((key, "恢复物理目录失败"))
                elif is_link and mroot == "ram" and not ram_ok:
                    ok = _restore_to_physical(p, key, "ram")
                    if ok:
                        _record(entries, key, p, cat, "disk", "", "fallback_disk")
                        actions.append((key, "ram->disk", "ok"))
                    else:
                        errors.append((key, "恢复物理目录失败"))
                else:
                    if key in entries and entries[key].get("tier") == "vram":
                        _record(entries, key, p, cat, "disk", "", "inactive_" + active_reason)
                continue
            # 2) 显存可用
            size_mib = _dir_size(p) / 1048576.0
            free = vram_free_mib()
            # 尚未纳管的真实目录：能进显存取显存，满则回退内存盘，再不行保持物理盘（不阻塞）
            if not is_link:
                if size_mib <= free:
                    if dry_run:
                        actions.append((key, "disk->vram", "plan"))
                        continue
                    ok, why = _migrate_real_to(p, "vram", key)
                    if ok:
                        _record(entries, key, p, cat, "vram", _target_for(key, "vram"), "placed_vram")
                        actions.append((key, "disk->vram", "ok"))
                    else:
                        errors.append((key, why))
                    continue
                if ram_ok:
                    if dry_run:
                        actions.append((key, "disk->ram", "plan"))
                        continue
                    ok, why = _migrate_real_to(p, "ram", key)
                    if ok:
                        _record(entries, key, p, cat, "ram", _target_for(key, "ram"), "fallback_ram_full")
                        actions.append((key, "disk->ram", "ok"))
                    else:
                        errors.append((key, why))
                continue
            # 受管软链当前层
            cur = mroot
            cur_target = ""
            try:
                cur_target = os.path.realpath(p)
            except OSError:
                pass
            if cur == "vram":
                # 已在显存：刷新元数据，容量不足不强制迁出（已驻留数据不打断使用者）
                _record(entries, key, p, cat, "vram", cur_target, "ok")
                continue
            # cur == "ram"：尝试升到显存
            if size_mib <= free:
                if dry_run:
                    actions.append((key, "ram->vram", "plan"))
                    continue
                ok, why = _shift_tier(p, key, "ram", "vram")
                if ok:
                    _record(entries, key, p, cat, "vram", _target_for(key, "vram"), "promoted_vram")
                    actions.append((key, "ram->vram", "ok"))
                else:
                    errors.append((key, why))
            else:
                _record(entries, key, p, cat, "ram", cur_target, "ram_vram_full")
        except Exception as e:  # 任何单项异常都不阻塞其它项与程序
            errors.append((key, repr(e)))
            try:
                if not os.path.exists(p):
                    _ensure_physical(p)
            except Exception:
                pass
    # 3) LRU 淘汰：显存占用逼近配额时把最久未用的受管项迁回内存盘（仅在显存层内操作）
    evicted = []
    if active and not dry_run:
        d = _load_json(status_path(), {})
        try:
            quota = float(d.get("quota_mib") or 0)
            used = float(d.get("used_mib") or 0)
        except (TypeError, ValueError, AttributeError):
            quota, used = 0.0, 0.0
        if quota > 0 and used > max(0.0, quota - RESERVE_MIB):
            vram_items = [(ent.get("last_used", 0), k) for k, ent in entries.items()
                          if isinstance(ent, dict) and ent.get("tier") == "vram"
                          and os.path.islink(ent.get("path", "")) and _managed_root(ent.get("path", "")) == "vram"]
            vram_items.sort()
            floor = max(0.0, quota - RESERVE_MIB)
            projected = used
            for _, k in vram_items:
                if projected <= floor or len(evicted) >= 4:
                    break
                ent = entries.get(k, {})
                p = ent.get("path", "")
                if not p or ram_ok is False:
                    break
                size_mib = float(ent.get("bytes") or 0) / 1048576.0
                ok, why = _shift_tier(p, k, "vram", "ram")
                if ok:
                    _record(entries, k, p, ent.get("category") or "缓存", "ram",
                            _target_for(k, "ram"), "evicted_lru_ram")
                    evicted.append(k)
                    actions.append((k, "vram->ram(lru)", "ok"))
                    projected = max(0.0, projected - size_mib)
                else:
                    errors.append((k, why))
    st["entries"] = entries
    st["updated"] = now
    rep = {
        "ts": now,
        "vram_active": active,
        "reason": active_reason,
        "vram_mnt": vram_mnt(),
        "ram_mnt": ram_mnt(),
        "ram_ok": ram_ok,
        "vram_free_mib": round(vram_free_mib(), 1),
        "counts": {
            "total": len(entries),
            "vram": sum(1 for e in entries.values() if e.get("tier") == "vram"),
            "ram": sum(1 for e in entries.values() if e.get("tier") == "ram"),
            "disk": sum(1 for e in entries.values() if e.get("tier") == "disk"),
        },
        "entries": entries,
        "actions": actions,
        "evicted": evicted,
        "errors": errors,
        "dry_run": dry_run,
    }
    if not dry_run:
        _atomic_write(state_path(), st)
        _atomic_write(report_path(), rep)
    _emit_log(actions, evicted, errors, active, active_reason)
    return rep


_last_log_sig = [None]


def _emit_log(actions, evicted, errors, active, reason):
    """日志节流：状态无变化不重复刷屏。"""
    sig = (active, reason, tuple(actions), tuple(evicted), len(errors))
    if sig == _last_log_sig[0]:
        return
    _last_log_sig[0] = sig
    if actions or evicted or errors:
        log_line("active=%s(%s) actions=%s evicted=%s errors=%s" % (
            active, reason, actions[:6], evicted, errors[:3]))


def status():
    st = _load_state()
    active, reason = vram_active()
    rep = _load_json(report_path(), {})
    if not isinstance(rep, dict):
        rep = {}
    return {
        "ts": time.time(),
        "vram_active": active,
        "reason": reason,
        "vram_free_mib": round(vram_free_mib(), 1),
        "entries": st.get("entries", {}),
        "counts": rep.get("counts", {}),
        "last_actions": rep.get("actions", []),
        "last_errors": rep.get("errors", []),
    }


def scan():
    out = []
    active, reason = vram_active()
    free = vram_free_mib()
    ram_ok = _real_mounted(ram_mnt())
    for key, cat, p in candidate_paths():
        if not os.path.lexists(p):
            continue
        if is_sensitive(p):
            continue
        is_link = os.path.islink(p)
        mroot = _managed_root(p) if is_link else None
        if is_link and not mroot:
            continue
        size_mib = _dir_size(p) / 1048576.0
        if is_link:
            tier = mroot
            dest = os.path.realpath(p)
        elif active and size_mib <= free:
            tier, dest = "vram", _target_for(key, "vram")
        elif ram_ok:
            tier, dest = "ram", _target_for(key, "ram")
        else:
            tier, dest = "disk", p
        out.append({"key": key, "category": cat, "path": p, "size_mib": round(size_mib, 2),
                    "tier": tier, "dest": dest, "managed": bool(mroot),
                    "last_used": _mtime(p)})
    return {"ts": time.time(), "vram_active": active, "reason": reason,
            "vram_free_mib": round(free, 1), "ram_ok": ram_ok, "items": out}


def main(argv=None):
    ap = argparse.ArgumentParser(description="显存优先智能缓存放置层")
    ap.add_argument("cmd", nargs="?", default="status",
                    choices=("status", "scan", "enforce", "classify", "report"))
    ap.add_argument("target", nargs="?", default="")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "classify":
        cat, key = classify(a.target)
        print(json.dumps({"path": a.target, "category": cat, "rule": key, "sensitive": is_sensitive(a.target)},
                         ensure_ascii=False))
        return 0
    if a.cmd == "scan":
        print(json.dumps(scan(), ensure_ascii=False, indent=2))
        return 0
    if a.cmd == "enforce":
        rep = enforce(dry_run=a.dry_run)
        if a.json:
            print(json.dumps(rep, ensure_ascii=False))
        return 0
    if a.cmd == "report":
        rep = _load_json(report_path(), {})
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0
    print(json.dumps(status(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
