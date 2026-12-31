#!/usr/bin/env python3
"""浏览器 / Chromium-Electron 内核高速缓存统一放内存盘（不放显存）。

目标：网页加载/内核渲染最敏感的 Cache、Code Cache、GPU/Dawn 缓存全部落在 RAM 盘，
而不是真实 SSD 或显存 NFS 卷（显存只服务大体积编译缓存与社交媒体）。

通用发现（不写死任何软件名/路径）：
  * ~/Library/Caches、~/Library/Application Support
  * ~/Library/Containers/*/Data/Library/{Caches,Application Support}
  * 主目录下的隐藏应用目录（~/.<app>，最多 5 层）
  只操作 Chromium 可再生缓存叶子目录：
  Cache / Code Cache / GPUCache / DawnCache / DawnGraphiteCache / DawnWebGPUCache /
  GrShaderCache / ShaderCache / GraphiteDawnCache。

安全约束：
  1) 只碰上述可再生缓存子目录，绝不触碰 Cookies/Preferences/IndexedDB/Local Storage
     /Service Worker/Session Storage/Shared Dictionary 等状态与数据库目录；
  2) 迁移前用一次 lsof 快照确认目录内无打开句柄，且目录近期无写入（静止窗口）；
     GPU/Dawn 缓存在应用运行期常被 mmap 持有，有句柄时自动跳过，等应用退出后再迁；
  3) 迁移 = 复制到内存盘 → 原目录改名为备份 → 原子换软链 → 合并增量并删备份；
     任一步失败回滚，0 数据丢失（缓存本身可再生，失败也不阻塞应用）；
  4) 已指向内存盘（含 Chrome 共享卷 /Volumes/RAMcache 或本模块卷）的软链直接跳过；
     指向显存卷/失效临时路径的旧链接无损迁回内存盘（并清理显存登记）；
  5) 容量自学习：按待迁移总量创建专用 RAM 卷（键 browser，类型 webcache），
     低余量时按 mtime LRU 清理最旧缓存文件，不参与分区调度器的换卷/借调/缩容。

运行：由 .ram_coordinator.py 守护定期调用 tick()；也可独立 CLI：
  --status / --apply / --restore-all / --discover
"""
import argparse
import hashlib
import importlib.util
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))

CACHE_LEAF_NAMES = frozenset((
    "Cache", "Code Cache", "GPUCache", "DawnCache",
    "DawnGraphiteCache", "DawnWebGPUCache", "GrShaderCache",
    "ShaderCache", "GraphiteDawnCache", "Shared Dictionary",
))
# 这些目录在 Electron/Chromium 运行期常被长期打开/映射：有句柄时绝不换链
GPU_CACHE_NAMES = frozenset((
    "GPUCache", "DawnCache", "DawnGraphiteCache", "DawnWebGPUCache",
    "GrShaderCache", "ShaderCache", "GraphiteDawnCache",
))
VOL_KEY = "browser"
VOL_KIND = "webcache"
BACKUP_SUFFIX = ".wb_ram_bak"
LINK_TMP_SUFFIX = ".wb_ram_link"
DEST_TMP_SUFFIX = ".wb_ram_tmp"

DISCOVER_TTL = float(os.environ.get("WB_BROWSER_DISCOVER_TTL", "60"))
RECENT_WRITE_SEC = float(os.environ.get("WB_BROWSER_RECENT_WRITE_SEC", "3"))
MIN_FREE_MIB = float(os.environ.get("WB_BROWSER_MIN_FREE_MIB", "24"))
TARGET_FREE_MIB = float(os.environ.get("WB_BROWSER_TARGET_FREE_MIB", "64"))
RESERVE_PER_DIR_MIB = float(os.environ.get("WB_BROWSER_RESERVE_PER_DIR_MIB", "12"))
TRIM_MIN_AGE_SEC = float(os.environ.get("WB_BROWSER_TRIM_MIN_AGE_SEC", "120"))
# 高水位自维护：卷占用达到该比例即主动按 mtime 最旧清理，不等 _free_mib < MIN_FREE_MIB
# （tick 无新候选时 early return，末尾的低余量 trim 不执行，卷会长期停在 90%+）。
HIGH_WATER_RATIO = float(os.environ.get("WB_BROWSER_HIGH_WATER_RATIO", "0.88"))
# 清理后可用空间未明显回升（缓存文件仍被浏览器打开，HFS 延迟释放）→ 冷却，避免每 tick 反复删。
# 实测：删 400 个文件（22MiB 逻辑）后 df 可用空间零回升，故冷却取较长值（默认 1 小时）。
HIGH_WATER_COOLDOWN_SEC = float(os.environ.get("WB_BROWSER_HIGH_WATER_COOLDOWN_SEC", "3600"))
_HW_COOLDOWN = {}
MIN_VOL_MIB = 128
SKIP_HOME_DIRS = frozenset((
    ".Trash", ".cache", ".npm", ".gradle", ".cargo", ".rustup", ".nvm",
    ".pyenv", ".local", ".pnpm-store", ".git", ".oh-my-zsh", ".vim",
    ".vscode", ".docker", ".colima", ".orbstack", ".m2", ".sbt",
))
SKIP_WALK_NAMES = frozenset((
    "node_modules", ".git", "DerivedData", "Caches", "Containers",
    ".Trash", ".TemporaryItems", ".fseventsd",
))

_DISCOVER_CACHE = {"ts": 0.0, "paths": []}

# 浏览器退出后自动释放：无浏览器进程持续该时长 → 清理缓存条目并卸载空卷（缓存可再生）
RELEASE_IDLE_SEC = float(os.environ.get("WB_BROWSER_RELEASE_IDLE_SEC", "60"))
# 卷结构：base 固定小容量 + 按需/按学习值预创建的 slice（每个 ≤SLICE_MAX_MIB）。
# 少量常驻应用条目（如 Electron GPU 缓存）只 pin 住所在小卷，其余空卷可独立释放，
# 避免旧版单个 408MiB 大 base 被一个句柄 pin 住就永远无法释放。
BASE_VOL_MIB = int(os.environ.get("WB_BROWSER_BASE_MIB", "64"))
SLICE_MAX_MIB = int(os.environ.get("WB_BROWSER_SLICE_MIB", "128"))
_BROWSER_PROC_CACHE = {"ts": 0.0, "val": None}
_LIBPROC = []
_LSOF_MOD_CACHE = []

# Chromium 系浏览器进程应用名关键词（browser 卷只承载 Chromium 内核缓存；用于判断
# “浏览器是否都已退出”。Firefox/Safari 等不使用这些缓存叶子，不参与阻塞释放）
BROWSER_APP_KEYWORDS = (
    "chrome", "chromium", "microsoft edge", "brave", "vivaldi", "opera", "yandex",
)


# ------------------------------------------------------------------ 路径/状态

def _home():
    return os.path.abspath(os.environ.get("HOME") or os.path.expanduser("~"))


def _ram_home():
    return os.environ.get(
        "WB_RAM_HOME", os.path.join(_home(), "Library", "Application Support", "RAMCacheManager"))


def _shared_mnt():
    return os.environ.get("WB_RAM_MNT", "/Volumes/RAMcache")


def _vram_mnt():
    return (os.environ.get("WB_VRAM_MNT") or os.environ.get("WB_BROWSER_VRAM_MNT")
            or "/Volumes/RAMCacheVRAM")


def _state_path():
    return os.environ.get("WB_BROWSER_CACHE_STATE", os.path.join(_ram_home(), "logs", "browser_cache.json"))


def _log_path():
    return os.environ.get("WB_BROWSER_CACHE_LOG", os.path.join(_ram_home(), "logs", "browser_cache.log"))


def _test_mode():
    return os.environ.get("WB_BROWSER_RAM_TEST") == "1"


def _total_budget_mib():
    try:
        v = int(os.environ.get("WB_BROWSER_RAM_MIB", "512"))
    except ValueError:
        v = 512
    return max(MIN_VOL_MIB, min(2048, v))


def _log(msg):
    line = "%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        p = _log_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        if os.path.exists(p) and os.path.getsize(p) > 2 * 1024 * 1024:
            with open(p, "rb+") as f:
                f.seek(-1024 * 1024, os.SEEK_END)
                tail = f.read()
                f.seek(0)
                f.truncate()
                f.write(tail)
        with open(p, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def _load_state():
    try:
        with open(_state_path(), encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("entries"), dict):
            return d
    except (OSError, ValueError, TypeError):
        pass
    return {"entries": {}}


def _save_state(st):
    try:
        p = _state_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, sort_keys=True)
        os.replace(tmp, p)
        return True
    except OSError:
        return False


def _load_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if d is not None else default
    except (OSError, ValueError, TypeError):
        return default


def _write_json(path, obj):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, sort_keys=True)
        os.replace(tmp, path)
        return True
    except OSError:
        return False


_PM_CACHE = {}


def _pm():
    path = os.path.join(HERE, ".ram_partitions.py")
    try:
        key = (path, os.path.getmtime(path), os.environ.get("WB_RAM_HOME", ""),
               os.environ.get("WB_RAM_MNT", ""))
    except OSError:
        key = (path, 0)
    mod = _PM_CACHE.get(key)
    if mod is None:
        spec = importlib.util.spec_from_file_location("wb_browser_pm", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _PM_CACHE.clear()
        _PM_CACHE[key] = mod
    return mod


def _mounted(mnt):
    if not mnt:
        return False
    if _test_mode():
        return os.path.isdir(mnt)
    try:
        return bool(_pm().is_mounted(mnt))
    except Exception:
        return False


def _free_mib(mnt):
    try:
        du = shutil.disk_usage(mnt)
        return du.free / 1048576.0
    except OSError:
        return 0.0


def _under(path, roots):
    p = os.path.abspath(path)
    for r in roots:
        if not r:
            continue
        rp = os.path.abspath(r).rstrip(os.sep)
        if p == rp or p.startswith(rp + os.sep):
            return r
    return None


# ------------------------------------------------------------------ 卷管理

_MOUNTS_CACHE = {"ts": 0.0, "key": None, "mounts": []}
_BUSY_RETRY = {}


def volume_mounts():
    """当前活动浏览器缓存内存卷挂载点（base browser + s_browser_N slice）。"""
    key = (_ram_home(), _shared_mnt())
    now = time.time()
    if (not _test_mode() and _MOUNTS_CACHE["key"] == key
            and now - float(_MOUNTS_CACHE["ts"] or 0) < 5.0):
        return list(_MOUNTS_CACHE["mounts"])
    out = []
    try:
        idx = _pm().load_index()
    except Exception:
        idx = {}
    for k, rec in sorted((idx.get("volumes") or {}).items()):
        if not isinstance(rec, dict) or rec.get("status") != "active":
            continue
        if k != VOL_KEY and not (k.startswith("s_%s_" % VOL_KEY) and k.rsplit("_", 1)[-1].isdigit()):
            continue
        mnt = rec.get("mount") or ""
        if not mnt or not _mounted(mnt):
            continue
        out.append(mnt)
    if not _test_mode():
        _MOUNTS_CACHE.update({"ts": now, "key": key, "mounts": list(out)})
    return out


def _create_volume(key, size_mib):
    """创建并登记内存卷；测试可 monkeypatch 该函数。"""
    pm = _pm()
    idx = pm.load_index()
    r = pm.create_volume(key, int(size_mib), idx)
    if not r or not r.get("ok"):
        return r or {"ok": False, "error": "create_volume failed"}
    try:
        idx2 = pm.load_index()
        rec = (idx2.get("volumes") or {}).get(key)
        if isinstance(rec, dict):
            rec["kind"] = VOL_KIND
            rec["app"] = "BrowserCache"
            pm.save_index(idx2)
            pm.sync_finder_root(idx2)
    except Exception:
        pass
    return r


def _next_slice_key(idx):
    n = 0
    for k in (idx.get("volumes") or {}):
        if k.startswith("s_%s_" % VOL_KEY) and str(k).rsplit("_", 1)[-1].isdigit():
            try:
                n = max(n, int(k.rsplit("_", 1)[-1]) + 1)
            except ValueError:
                pass
    return "s_%s_%d" % (VOL_KEY, n)


def _slice_keys(idx):
    return sorted(k for k in (idx.get("volumes") or {})
                  if k.startswith("s_%s_" % VOL_KEY) and str(k).rsplit("_", 1)[-1].isdigit())


def ensure_volume(pending_mib=0.0):
    """确保浏览器缓存卷存在；返回可用挂载点列表。

    新结构：固定小 base（≤BASE_VOL_MIB=64MiB），其余容量由 _grow_slice 按实际待迁移目录
    大小按需追加 slice（单个目录需要多大就建多大，预算内）。这样：
      * 少量常驻应用条目（如 Electron GPU 缓存）最多 pin 住 64MiB base，不会锁死大卷；
      * 浏览器退出后清空条目即可逐个卸载释放，下次启动按需重建，无需一次预分配 408MiB。
    """
    mounts = volume_mounts()
    if mounts:
        return mounts
    budget = float(_total_budget_mib())
    base_size = int(min(budget, max(16, BASE_VOL_MIB)))
    r = _create_volume(VOL_KEY, base_size)
    if not r or not r.get("ok"):
        _log("BROWSER_VOL_CREATE_FAIL %s" % ((r or {}).get("error") if isinstance(r, dict) else r))
        return []
    _log("BROWSER_VOL_CREATED size=%dMiB mount=%s" % (base_size, (r.get("volume") or {}).get("mount")))
    _MOUNTS_CACHE["ts"] = 0.0
    return volume_mounts()


def _grow_slice(need_mib):
    """总预算内追加一个按需大小的 s_browser_N slice（不换卷、不卸载）；返回新挂载点。

    单个待迁移目录可能大于普通 slice：直接按 need+预留 建一个足够容纳它的 slice，
    避免大目录（如 344MiB 的 session Cache）永远 no_space 无法加速。
    """
    mounts = volume_mounts()
    allocated = 0.0
    for m in mounts:
        try:
            allocated += shutil.disk_usage(m).total / 1048576.0
        except OSError:
            pass
    remain = float(_total_budget_mib()) - allocated
    if remain < 16.0:
        return None
    want = max(16.0, float(need_mib or 0) + RESERVE_PER_DIR_MIB)
    size = int(min(remain, max(16.0, math.ceil(want / 16.0) * 16.0)))
    if size < 16:
        return None
    try:
        idx = _pm().load_index()
    except Exception:
        return None
    key = _next_slice_key(idx)
    r = _create_volume(key, size)
    if not r or not r.get("ok"):
        return None
    _log("BROWSER_VOL_SLICE_CREATED %s %dMiB" % (key, size))
    _MOUNTS_CACHE["ts"] = 0.0
    return (r.get("volume") or {}).get("mount")


def _pick_volume(need_mib):
    """挑空闲最多的浏览器缓存卷；不足时先预算内追加 slice，再按 LRU 清理旧缓存。"""
    mounts = volume_mounts()
    if not mounts:
        return None
    cands = sorted(mounts, key=lambda m: -_free_mib(m))
    for m in cands:
        if _free_mib(m) >= need_mib + RESERVE_PER_DIR_MIB:
            return m
    grown = _grow_slice(need_mib)
    if grown:
        return grown
    for m in cands[:2]:
        trim_volume(m, min_free_mib=max(MIN_FREE_MIB, need_mib + RESERVE_PER_DIR_MIB),
                    target_free_mib=max(TARGET_FREE_MIB, need_mib + RESERVE_PER_DIR_MIB))
        if _free_mib(m) >= need_mib + RESERVE_PER_DIR_MIB:
            return m
    return None


def trim_volume(mount, min_free_mib=None, target_free_mib=None, max_files=400, min_age_sec=None):
    """低余量时按 mtime 从旧到新删除缓存文件（只删文件，保留目录结构）。"""
    min_free = MIN_FREE_MIB if min_free_mib is None else float(min_free_mib)
    target = TARGET_FREE_MIB if target_free_mib is None else float(target_free_mib)
    age_sec = TRIM_MIN_AGE_SEC if min_age_sec is None else float(min_age_sec)
    if not os.path.isdir(mount):
        return {"deleted": 0, "freed_mib": 0.0}
    free = _free_mib(mount)
    if free >= min_free:
        return {"deleted": 0, "freed_mib": 0.0}
    now = time.time()
    files = []
    for dp, _dn, fn in os.walk(mount, followlinks=False):
        for f in fn:
            p = os.path.join(dp, f)
            try:
                if os.path.islink(p):
                    continue
                st = os.lstat(p)
            except OSError:
                continue
            if st.st_size > 0 and now - st.st_mtime >= age_sec:
                files.append((st.st_mtime, p, st.st_size))
    files.sort()
    deleted, freed = 0, 0
    for _m, p, sz in files[:max_files]:
        try:
            os.unlink(p)
            deleted += 1
            freed += sz
        except OSError:
            continue
        if free + freed / 1048576.0 >= target:
            break
    return {"deleted": deleted, "freed_mib": round(freed / 1048576.0, 3)}


def _vol_usage_mib(mnt):
    """卷容量 (total_mib, used_mib, free_mib)；失败返回 None。"""
    try:
        st = os.statvfs(mnt)
    except OSError:
        return None
    total = st.f_blocks * st.f_frsize / 1048576.0
    if total <= 0:
        return None
    free = st.f_bavail * st.f_frsize / 1048576.0
    return total, max(0.0, total - free), free


def trim_high_water(max_files=400, now=None):
    """高水位自维护：卷占用 >= HIGH_WATER_RATIO 时按 mtime 最旧清理到低水位。

    返回被清理卷的记录列表（与 tick 的 summ["trim"] 同形），无动作返回 []。
    删除后 free 未明显回升（文件被进程打开 → HFS 延迟释放）则冷却 HIGH_WATER_COOLDOWN_SEC，
    避免每轮反复删 400 个直到把缓存卷删空。
    """
    now = time.time() if now is None else float(now)
    out = []
    for m in volume_mounts():
        u = _vol_usage_mib(m)
        if not u:
            continue
        total, used, free_before = u
        if used / total < HIGH_WATER_RATIO:
            continue
        if now - float(_HW_COOLDOWN.get(m) or 0.0) < HIGH_WATER_COOLDOWN_SEC:
            continue
        floor_free = total * (1.0 - HIGH_WATER_RATIO)
        target = max(TARGET_FREE_MIB, floor_free * 1.25)
        t = trim_volume(m, min_free_mib=floor_free, target_free_mib=target,
                        max_files=max_files)
        if t.get("deleted"):
            out.append({"mount": m, **t})
            u2 = _vol_usage_mib(m)
            if u2 and u2[2] < free_before + max(4.0, float(t["freed_mib"]) * 0.3):
                _HW_COOLDOWN[m] = now
    return out


# ------------------------------------------------------------------ 发现

def _skip_path(p):
    ap = os.path.abspath(p)
    low = ap.lower()
    for pref in (_ram_home(), _shared_mnt(), _vram_mnt()):
        if pref and _under(ap, [pref]):
            return True
    for marker in ("/内存盘应用数据/", "/内存盘社交数据/", "/.wx_ramdisk/",
                   "/.wb_disk_cache/", "/wbvolatilelogs/", "/ramcachemanager/"):
        if marker in low + "/":
            return True
    return False


def _discovery_roots():
    home = _home()
    roots = [
        (os.path.join(home, "Library", "Caches"), 6),
        (os.path.join(home, "Library", "Application Support"), 6),
    ]
    cont = os.path.join(home, "Library", "Containers")
    if os.path.isdir(cont):
        try:
            names = sorted(os.listdir(cont))
        except OSError:
            names = []
        for b in names:
            lib = os.path.join(cont, b, "Data", "Library")
            for sub, maxd in (("Caches", 6), ("Application Support", 6)):
                rr = os.path.join(lib, sub)
                if os.path.isdir(rr) and not os.path.islink(rr):
                    roots.append((rr, maxd))
            # 沙盒应用内嵌浏览器数据（如 Documents/app_data/.../web/profiles/<p>/<leaf>）
            extra = os.path.join(cont, b, "Data", "Documents", "app_data")
            if os.path.isdir(extra) and not os.path.islink(extra):
                roots.append((extra, 6))
    try:
        for name in sorted(os.listdir(home)):
            if not name.startswith(".") or name in SKIP_HOME_DIRS:
                continue
            p = os.path.join(home, name)
            try:
                if os.path.isdir(p) and not os.path.islink(p):
                    roots.append((p, 6))
            except OSError:
                continue
    except OSError:
        pass
    return roots


def _raw_discover(now=None):
    """遍历发现缓存叶子目录：scandir 直接递归，去掉 os.walk+relpath 的重复字符串/stat 开销。"""
    out = []
    seen = set()
    for base, maxd in _discovery_roots():
        try:
            if not os.path.isdir(base):
                continue
        except OSError:
            continue
        stack = [(base, 0)]
        while stack:
            dp, depth = stack.pop()
            if depth >= maxd:
                continue
            try:
                with os.scandir(dp) as it:
                    entries = list(it)
            except OSError:
                continue
            keep = []
            for e in entries:
                n = e.name
                p = e.path
                if n in CACHE_LEAF_NAMES:
                    # 目录/有效软链/悬空软链均按叶子候选检查（悬空链 is_dir 失败也需纳入自愈）
                    if _skip_path(p) or p in seen:
                        continue
                    seen.add(p)
                    out.append(p)
                    continue
                try:
                    if e.is_symlink() or not e.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                if n in SKIP_WALK_NAMES:
                    continue
                if depth + 1 < maxd:
                    keep.append((p, depth + 1))
            if keep:
                stack.extend(reversed(keep))
    return sorted(out)


def discover_candidates(now=None, refresh=False, ttl=None):
    """发现所有 Chromium 缓存叶子目录（含失效/显存软链）；结果带 TTL 缓存。"""
    now = time.time() if now is None else float(now)
    ttl = DISCOVER_TTL if ttl is None else float(ttl)
    if (not refresh and _DISCOVER_CACHE["paths"]
            and os.environ.get("WB_BROWSER_RAM_TEST") != "1"
            and now - float(_DISCOVER_CACHE["ts"] or 0) < ttl):
        return list(_DISCOVER_CACHE["paths"])
    paths = _raw_discover(now=now)
    _DISCOVER_CACHE["ts"] = now
    _DISCOVER_CACHE["paths"] = paths
    return list(paths)


def _dest_for(src, mount):
    """内存盘目标目录：可读路径片段 + 源绝对路径哈希，保证多开/多 profile 唯一。"""
    home = _home()
    ap = os.path.abspath(src)
    if ap.startswith(home + os.sep):
        rel = ap[len(home) + 1:]
    else:
        rel = ap.lstrip("/")
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", rel.replace(os.sep, "_"))[:80].strip("_")
    digest = hashlib.sha1(ap.encode("utf-8", "surrogateescape")).hexdigest()[:10]
    if not slug:
        slug = "cache"
    return os.path.join(mount, "%s__%s" % (slug, digest))


def _tree_size_bytes(path):
    total = 0
    for dp, _dn, fn in os.walk(path, followlinks=False):
        for f in fn:
            p = os.path.join(dp, f)
            try:
                if not os.path.islink(p):
                    total += os.lstat(p).st_size
            except OSError:
                pass
    return total


def _tree_size_mib(path):
    return _tree_size_bytes(path) / 1048576.0


def _open_paths():
    """一次 lsof 快照（复用共享 .ram_lsof 缓存）；返回打开路径集合；失败返回 None（保守视为全忙）。"""
    if os.environ.get("WB_BROWSER_SKIP_LSOF") == "1":
        return set()
    try:
        p = os.path.join(HERE, ".ram_lsof.py")
        st = os.stat(p)
        sig = (st.st_mtime_ns, st.st_size)
        lf = None
        if _LSOF_MOD_CACHE and _LSOF_MOD_CACHE[0] == sig:
            lf = _LSOF_MOD_CACHE[1]
        else:
            spec = importlib.util.spec_from_file_location("wb_browser_lsof", p)
            lf = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(lf)
            _LSOF_MOD_CACHE[:] = [sig, lf]
        got = lf.paths()
        if got is not None:
            return got
    except Exception:
        pass
    lsof = "/usr/sbin/lsof" if os.path.exists("/usr/sbin/lsof") else (shutil.which("lsof") or "lsof")
    try:
        r = subprocess.run([lsof, "-n", "-P", "-F", "pn"], stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, timeout=12)
    except Exception:
        return None
    paths = set()
    for line in (r.stdout or b"").decode("utf-8", "ignore").splitlines():
        if line.startswith("n/"):
            paths.add(line[1:])
    return paths


def _libproc():
    if _LIBPROC:
        return _LIBPROC[0]
    try:
        import ctypes
        lib = ctypes.CDLL("/usr/lib/libproc.dylib")
        lib.proc_listpids.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]
        lib.proc_listpids.restype = ctypes.c_int
        lib.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        lib.proc_pidpath.restype = ctypes.c_int
        _LIBPROC.append(lib)
    except Exception:
        _LIBPROC.append(None)
    return _LIBPROC[0]


def _browser_proc_match(path):
    if not path:
        return False
    if ".app/" in path:
        app = path.split(".app/", 1)[0].rsplit("/", 1)[-1].lower()
    else:
        app = os.path.basename(path).lower()
    if app == "arc" or app.startswith("arc "):
        return True
    return any(k in app for k in BROWSER_APP_KEYWORDS)


def browser_running(now=None, ttl=2.0):
    """是否有浏览器进程在运行；True/False，检测不可用返回 None（保守按运行中处理）。"""
    now = time.time() if now is None else float(now)
    if (now - float(_BROWSER_PROC_CACHE["ts"] or 0) < ttl
            and _BROWSER_PROC_CACHE["val"] is not None):
        return _BROWSER_PROC_CACHE["val"]
    lib = _libproc()
    if lib is None:
        return None
    val = None
    try:
        import ctypes
        n = lib.proc_listpids(1, 0, None, 0)
        if n <= 0:
            val = False
        else:
            buf = (ctypes.c_uint32 * (n // 4 + 64))()
            got = lib.proc_listpids(1, 0, buf, ctypes.sizeof(buf))
            val = False
            for i in range(max(0, got // 4)):
                pid = buf[i]
                if pid <= 0 or pid == os.getpid():
                    continue
                pb = ctypes.create_string_buffer(4096)
                if lib.proc_pidpath(pid, pb, 4096) <= 0:
                    continue
                if _browser_proc_match(pb.value.decode("utf-8", "ignore")):
                    val = True
                    break
    except Exception:
        val = None
    _BROWSER_PROC_CACHE.update({"ts": now, "val": val})
    return val


def _entry_busy(open_paths, src, dest):
    probes = [os.path.abspath(src)] if src else []
    if dest:
        probes.append(os.path.abspath(dest))
    for op in open_paths:
        for pr in probes:
            if op == pr or op.startswith(pr + os.sep):
                return True
    return False


def _release_empty_volumes(entries, open_paths, dry_run=False):
    """卸载没有任何登记条目、且无打开句柄的 browser 卷（先 slice 后 base）。"""
    out = []
    try:
        pm = _pm()
        idx = pm.load_index()
    except Exception:
        return out
    keys = []
    for k, rec in (idx.get("volumes") or {}).items():
        if not isinstance(rec, dict) or rec.get("status") != "active":
            continue
        if k == VOL_KEY or k in _slice_keys(idx):
            keys.append(k)
    keys.sort(key=lambda k: (k == VOL_KEY, k))
    for key in keys:
        rec = (idx.get("volumes") or {}).get(key) or {}
        mnt = rec.get("mount") or ""
        if not mnt:
            continue
        has_entries = any(
            isinstance(r, dict) and _under(str(r.get("dest") or ""), [mnt])
            for r in (entries or {}).values())
        if has_entries:
            continue
        busy = any(op == mnt or op.startswith(mnt + os.sep) for op in open_paths)
        if busy:
            out.append({"key": key, "skipped": "busy"})
            continue
        if dry_run:
            out.append({"key": key, "plan": True})
            continue
        try:
            r = pm.detach_volume(key, idx)
        except Exception as e:
            r = {"ok": False, "error": repr(e)}
        if r and r.get("ok"):
            out.append({"key": key, "released": True})
            _MOUNTS_CACHE["ts"] = 0.0
        else:
            out.append({"key": key, "error": (r or {}).get("error", "detach failed")})
    return out


def release_idle(now=None, dry_run=False, max_entries=80):
    """浏览器全部退出后自动释放空间。

    - 有浏览器进程（或检测不可用）→ 不清理，仅记录最近活跃时间；
    - 无浏览器进程持续 RELEASE_IDLE_SEC → 清理所有无打开句柄的缓存条目（恢复空物理目录、
      删除内存盘副本；缓存可再生）；有句柄条目保留（pinned）；
    - 卷内已无条目且无打开句柄 → 卸载并 detach（释放真实内存），下次浏览器启动再按学习值重建。
    """
    now = time.time() if now is None else float(now)
    out = {"released": [], "pinned": [], "volumes": [], "errors": [],
           "browser_running": None, "skipped": ""}
    running = browser_running(now=now)
    out["browser_running"] = running
    st = _load_state()
    entries = st.setdefault("entries", {})
    if running is None:
        out["skipped"] = "detect_unavailable"
        return out
    if running:
        prev = float(st.get("last_browser_alive") or 0.0)
        if "last_browser_alive" not in st or now - prev >= 5.0:
            st["last_browser_alive"] = now
            _save_state(st)
        out["skipped"] = "browser_running"
        return out
    last_alive = float(st.get("last_browser_alive") or st.get("updated") or 0.0)
    if last_alive > 0 and now - last_alive < RELEASE_IDLE_SEC:
        out["skipped"] = "idle_wait"
        return out
    open_paths = _open_paths()
    if open_paths is None:
        out["skipped"] = "open_detect_unavailable"
        return out
    changed = False
    released_n = 0
    for src, rec in list(entries.items()):
        if released_n >= int(max_entries):
            break  # 分批清理，避免一次 tick 删除过多缓存目录造成调度停顿；下轮继续
        if not isinstance(rec, dict):
            entries.pop(src, None)
            changed = True
            continue
        dest = str(rec.get("dest") or "")
        if not os.path.islink(src):
            entries.pop(src, None)
            out["released"].append({"src": src, "reason": "not_link"})
            changed = True
            continue
        if _entry_busy(open_paths, src, dest):
            out["pinned"].append(src)
            continue
        if dest and os.path.isdir(dest) and RECENT_WRITE_SEC > 0:
            try:
                if now - os.stat(dest).st_mtime < RECENT_WRITE_SEC:
                    out["pinned"].append(src)
                    continue
            except OSError:
                pass
        if dry_run:
            out["released"].append({"src": src, "dry_run": True})
            continue
        try:
            os.unlink(src)
            os.makedirs(src, exist_ok=True)
            if dest and os.path.isdir(dest):
                _remove_tree(dest)
            entries.pop(src, None)
            changed = True
            released_n += 1
            out["released"].append({"src": src})
        except OSError as e:
            out["errors"].append({"src": src, "error": repr(e)})
    if changed and not dry_run:
        st["entries"] = entries
        st["updated"] = now
        _save_state(st)
    out["volumes"] = _release_empty_volumes(entries, open_paths, dry_run=dry_run)
    return out


def _is_busy(src, open_paths, now):
    if open_paths is None:
        return True
    ap = os.path.abspath(src)
    probes = [ap]
    if os.path.islink(ap):
        try:
            rp = os.path.realpath(ap)
            if rp != ap:
                probes.append(rp)
        except OSError:
            pass
    for probe in probes:
        for op in open_paths:
            if op == probe or op.startswith(probe + os.sep):
                return True
    # 目录或其直接子目录刚被写入 → 等一个静止窗口
    if RECENT_WRITE_SEC > 0:
        for probe in probes:
            for q in (probe, os.path.join(probe, "Cache_Data")):
                try:
                    if now - os.stat(q).st_mtime < RECENT_WRITE_SEC:
                        return True
                except OSError:
                    pass
    return False


# ------------------------------------------------------------------ 文件搬运

def _remove_tree(path):
    """直接 unlink/rmdir 递归清理（不经系统回收站，避免拦截失败）；失败忽略。"""
    if not os.path.lexists(path):
        return
    if os.path.islink(path) or os.path.isfile(path):
        try:
            os.unlink(path)
        except OSError:
            pass
        return
    for dp, dn, fn in os.walk(path, topdown=False, followlinks=False):
        for f in fn:
            q = os.path.join(dp, f)
            try:
                os.unlink(q)
            except OSError:
                try:
                    os.chmod(q, 0o600)
                    os.unlink(q)
                except OSError:
                    pass
        for d in dn:
            q = os.path.join(dp, d)
            try:
                if os.path.islink(q):
                    os.unlink(q)
                else:
                    os.rmdir(q)
            except OSError:
                pass
    try:
        os.rmdir(path)
    except OSError:
        pass


def _merge_backup(bak, dest):
    """把换链窗口期写入备份目录的新文件合并进内存盘目标，避免丢正在写入的缓存。"""
    if not os.path.isdir(bak):
        return
    for dp, _dn, fn in os.walk(bak, followlinks=False):
        rel = os.path.relpath(dp, bak)
        out_dir = dest if rel == "." else os.path.join(dest, rel)
        for f in fn:
            sp = os.path.join(dp, f)
            dpth = os.path.join(out_dir, f)
            try:
                st = os.lstat(sp)
                if os.path.islink(sp):
                    continue
                newer = (not os.path.exists(dpth)) or os.path.getmtime(sp) > os.path.getmtime(dpth)
                if not newer:
                    continue
                os.makedirs(out_dir, exist_ok=True)
                with open(sp, "rb") as rf, open(dpth, "wb") as wf:
                    shutil.copyfileobj(rf, wf, 1024 * 1024)
            except OSError:
                pass


def _drop_vram_map(src):
    """从显存登记表移除该源路径（避免显存层再回迁/自愈）。"""
    vroot = os.path.abspath(_vram_mnt())
    p = os.path.join(_ram_home(), "social_vram_map.json")
    d = _load_json(p, None)
    if not isinstance(d, dict):
        return
    rec = d.get(src)
    if not isinstance(rec, dict):
        return
    tgt = os.path.abspath(str(rec.get("target") or ""))
    if tgt == vroot or tgt.startswith(vroot + os.sep):
        d.pop(src, None)
        _write_json(p, d)


def _swap_in_symlink(src, dest, bak=None):
    """原子把 src 换成指向 dest 的软链；bak 为已移走的原目录（可空）。"""
    tmp = src + LINK_TMP_SUFFIX
    if os.path.lexists(tmp):
        try:
            os.unlink(tmp)
        except OSError:
            pass
    try:
        os.symlink(dest, tmp)
        if os.path.isdir(src) and not os.path.islink(src):
            # 窗口期应用又建了真实目录：尝试合并后清理
            _merge_backup(src, dest)
            _remove_tree(src)
        os.replace(tmp, src)
        return True
    except OSError:
        try:
            if os.path.lexists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        if bak is not None and os.path.isdir(bak) and not os.path.lexists(src):
            try:
                os.rename(bak, src)
            except OSError:
                pass
        return False


def _link_to_ram(src, old_target, mount, now, open_paths):
    """迁移单个真实目录或显存/失效软链到内存盘；返回 (status, detail)。"""
    if not _mounted(mount):
        return "skip", "volume_unmounted"
    if _is_busy(src, open_paths, now):
        return "skip", "busy"
    is_link = os.path.islink(src)
    src_dir = old_target if (is_link and old_target and os.path.isdir(old_target)) else (
        src if os.path.isdir(src) else "")
    size_mib = _tree_size_mib(src_dir) if (src_dir and os.path.isdir(src_dir)) else 0.0
    if _free_mib(mount) < size_mib + RESERVE_PER_DIR_MIB:
        trim_volume(mount, target_free_mib=max(TARGET_FREE_MIB, size_mib + RESERVE_PER_DIR_MIB))
        if _free_mib(mount) < size_mib + RESERVE_PER_DIR_MIB:
            return "skip", "no_space"
    dest = _dest_for(src, mount)
    tmp_dest = dest + DEST_TMP_SUFFIX
    if os.path.lexists(tmp_dest):
        _remove_tree(tmp_dest)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    if src_dir and os.path.isdir(src_dir):
        try:
            shutil.copytree(src_dir, tmp_dest, symlinks=True,
                            ignore=shutil.ignore_patterns(".TemporaryItems", ".Trashes", ".fseventsd"))
        except (OSError, shutil.Error) as e:
            _remove_tree(tmp_dest)
            return "error", "copy_failed: %r" % (e,)
        if _is_busy(src, open_paths, now):
            _remove_tree(tmp_dest)
            return "skip", "busy_after_copy"
    else:
        os.makedirs(tmp_dest, exist_ok=True)
    if os.path.lexists(dest):
        _remove_tree(dest)
    try:
        os.rename(tmp_dest, dest)
    except OSError as e:
        _remove_tree(tmp_dest)
        return "error", "dest_rename_failed: %r" % (e,)

    bak = None
    if is_link:
        try:
            tmp = src + LINK_TMP_SUFFIX
            if os.path.lexists(tmp):
                os.unlink(tmp)
            os.symlink(dest, tmp)
            os.replace(tmp, src)
        except OSError as e:
            _remove_tree(dest)
            return "error", "relink_failed: %r" % (e,)
        if old_target and old_target != dest:
            tgt_abs = os.path.abspath(old_target)
            if _under(tgt_abs, [_vram_mnt()]) and os.path.isdir(tgt_abs):
                _remove_tree(tgt_abs)
        _drop_vram_map(src)
    else:
        bak = src + BACKUP_SUFFIX
        if os.path.lexists(bak):
            _remove_tree(bak)
        try:
            os.rename(src, bak)
        except OSError as e:
            _remove_tree(dest)
            return "error", "backup_rename_failed: %r" % (e,)
        if not _swap_in_symlink(src, dest, bak=bak):
            _remove_tree(dest)
            return "error", "symlink_failed"
        _merge_backup(bak, dest)
        _remove_tree(bak)
    # 清理可能残留的旧显存登记（此前已迁回/失效的条目），避免显存层再回迁
    _drop_vram_map(src)
    return "migrated", {"dest": dest, "size_mib": round(size_mib, 2)}


def _classify(path):
    """返回 (kind, detail)：dir / vram_link / dangling / already_ram / heal_ram / skip。"""
    mounts = volume_mounts()
    ram_roots = [_shared_mnt()] + mounts
    vroot = _vram_mnt()
    if os.path.islink(path):
        try:
            raw = os.readlink(path)
        except OSError:
            return "skip", None
        tgt = raw if os.path.isabs(raw) else os.path.normpath(os.path.join(os.path.dirname(path), raw))
        tgt_abs = os.path.abspath(tgt)
        if _under(tgt_abs, ram_roots):
            if os.path.isdir(path):
                return "already_ram", tgt_abs
            return "heal_ram", tgt_abs
        if _under(tgt_abs, [vroot]):
            return "vram_link", tgt_abs
        if not os.path.exists(path):
            return "dangling", tgt_abs
        return "skip", None
    if os.path.isdir(path):
        return "dir", None
    return "skip", None


# ------------------------------------------------------------------ 主流程

def _heal_state(st, now):
    """对齐状态与现状：卷重建后补建目标目录；应用抢回本地目录则释放登记。"""
    mounts = volume_mounts()
    entries = st.get("entries") or {}
    changed = False
    for src, rec in list(entries.items()):
        if not isinstance(rec, dict):
            entries.pop(src, None)
            changed = True
            continue
        dest = str(rec.get("dest") or "")
        if not dest:
            entries.pop(src, None)
            changed = True
            continue
        mounted_here = bool(_under(dest, mounts))
        if os.path.islink(src):
            try:
                raw = os.readlink(src)
                tgt = raw if os.path.isabs(raw) else os.path.normpath(
                    os.path.join(os.path.dirname(src), raw))
                same = os.path.abspath(tgt) == os.path.abspath(dest)
            except OSError:
                same = False
            if same:
                if not os.path.isdir(dest) and mounted_here:
                    try:
                        os.makedirs(dest, exist_ok=True)
                    except OSError:
                        pass
                continue
            entries.pop(src, None)
            changed = True
            continue
        # src 已是真实目录/不存在：状态失效，清理内存盘旧副本防止泄漏
        if os.path.isdir(dest):
            _remove_tree(dest)
        entries.pop(src, None)
        changed = True
    return changed


def _cleanup_stale_tier_baks(cands, max_files=120):
    """清理浏览器缓存叶子旁残留的旧显存直放备份目录（.wb_direct_bak / .wb_direct_bak.N）。

    仅删除已失效的回滚副本：
      - 源为真实目录（已回到物理盘/内存盘直管，备份位不再需要）；
      - 源为软链但目标不是显存卷（例如已改由内存盘 browser 卷接管，或源已自愈为真实目录）。
    保留：源软链仍指向显存卷（显存直放的回滚位仍有效）或源缺失（保留备份用于悬空恢复）。
    每轮限量删除（默认 120 个文件），避免一次性批量删除引发系统卡顿。
    """
    out = {"files": 0, "mib": 0.0}
    budget = int(max_files)
    if budget <= 0:
        return out
    try:
        vreal = os.path.realpath(_vram_mnt() or "/Volumes/RAMCacheVRAM")
    except OSError:
        vreal = "/Volumes/RAMCacheVRAM"
    vpref = vreal.rstrip("/") + os.sep
    for p in cands:
        if budget <= 0:
            break
        d = os.path.dirname(p)
        bn = os.path.basename(p)
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for nm in names:
            if nm != bn + ".wb_direct_bak" and not nm.startswith(bn + ".wb_direct_bak."):
                continue
            bak = os.path.join(d, nm)
            try:
                if os.path.islink(bak) or not os.path.isdir(bak):
                    continue
            except OSError:
                continue
            if os.path.islink(p):
                try:
                    tgt = os.path.realpath(p)
                except OSError:
                    continue
                if tgt == vreal.rstrip("/") or tgt.startswith(vpref):
                    continue  # 仍指向显存：回滚位有效
            elif not os.path.lexists(p):
                continue  # 源缺失：保留备份供悬空链恢复
            for dp, dns, fns in os.walk(bak, topdown=False, followlinks=False):
                for fn in fns:
                    if budget <= 0:
                        break
                    fp = os.path.join(dp, fn)
                    try:
                        sz = os.lstat(fp).st_size
                        if os.path.islink(fp) or not os.path.isfile(fp):
                            continue
                        os.unlink(fp)
                        budget -= 1
                        out["files"] += 1
                        out["mib"] += sz / 1048576.0
                    except OSError:
                        pass
                for dn in dns:
                    try:
                        os.rmdir(os.path.join(dp, dn))
                    except OSError:
                        pass
            if budget > 0:
                try:
                    os.rmdir(bak)
                except OSError:
                    pass
    out["mib"] = round(out["mib"], 2)
    return out


def tick(now=None, dry_run=False, max_items=40, max_move_mib=192.0, refresh=False):
    """执行一轮：发现 → 安全换链到内存盘 → 低余量 LRU 清理 → 状态对齐。"""
    now = time.time() if now is None else float(now)
    summ = {"ok": True, "migrated": [], "skipped": [], "errors": [], "trim": [],
            "already_ram": 0, "healed": 0}
    if not os.path.isdir(_shared_mnt()):
        summ["skipped_reason"] = "memory_disk_unmounted"
        return summ
    st = _load_state()
    if _heal_state(st, now):
        _save_state(st)
        summ["healed"] = 1
    entries = st.setdefault("entries", {})
    # 高水位自维护：不依赖 pending（无新候选时 early return 会跳过末尾的低余量 trim）
    if not dry_run:
        for r in trim_high_water():
            summ["trim"].append(r)
            _log("BROWSER_TRIM_HIGH %s deleted=%s freed=%.1fMiB" % (
                r["mount"], r["deleted"], r["freed_mib"]))
    # 浏览器退出后自动释放：无浏览器进程持续 RELEASE_IDLE_SEC → 清理无句柄缓存并卸载空卷
    rel = release_idle(now=now, dry_run=dry_run)
    if rel.get("released") or rel.get("volumes") or rel.get("pinned") or rel.get("skipped") not in ("", "browser_running"):
        summ["release"] = rel
        if rel.get("released"):
            _log("BROWSER_RELEASE released=%d pinned=%d volumes=%s" % (
                len(rel.get("released") or []), len(rel.get("pinned") or []),
                ",".join(str(v.get("key")) for v in (rel.get("volumes") or []) if v.get("released"))))
    if rel.get("browser_running") is False:
        # 浏览器未运行：不新建卷、不迁移新缓存（等浏览器再次启动后按需纳管），避免退出后又被重建
        return summ
    cands = discover_candidates(now=now, refresh=refresh)
    try:
        summ["stale_baks"] = _cleanup_stale_tier_baks(cands)
    except Exception as e:
        summ["errors"].append({"stale_bak": repr(e)})
    actions = []  # (path, kind, detail)
    pending = []
    for p in cands:
        kind, detail = _classify(p)
        if kind in ("already_ram", "skip"):
            if kind == "already_ram":
                summ["already_ram"] += 1
            continue
        if kind == "heal_ram":
            # 指向内存盘的悬空链：目标目录重建即可（不搬真实数据）
            try:
                os.makedirs(detail, exist_ok=True)
                summ["healed"] += 1
            except OSError:
                pass
            continue
        pending.append((p, kind, detail))
    if not pending:
        return summ
    # 忙/被占用的目录冷却重试，避免每 20s 反复 lsof
    if not _test_mode():
        ready = []
        for item in pending:
            if now < float(_BUSY_RETRY.get(item[0], 0) or 0):
                summ["skipped"].append({"src": item[0], "reason": "busy_cooldown"})
                continue
            ready.append(item)
        pending = ready
        if not pending:
            return summ
    # 首次为待迁移总量申请合适容量
    mounts = volume_mounts()
    if not mounts:
        total = 0.0
        for p, kind, detail in pending:
            src_dir = detail if kind == "vram_link" else p
            if os.path.isdir(src_dir):
                total += _tree_size_mib(src_dir)
        if dry_run:
            summ["skipped"].append({"src": "*", "reason": "would_create_volume",
                                    "need_mib": round(total, 1)})
            return summ
        mounts = ensure_volume(total)
        if not mounts:
            summ["ok"] = False
            summ["skipped_reason"] = "volume_unavailable"
            return summ
    # 小目录优先（快速覆盖多 webview 分区），大目录单独占一轮额度
    sized = []
    for p, kind, detail in pending:
        src_dir = detail if kind == "vram_link" else p
        try:
            sz = _tree_size_mib(src_dir) if os.path.isdir(src_dir) and not os.path.islink(src_dir) else 0.0
        except OSError:
            sz = 0.0
        sized.append((sz, p, kind, detail))
    sized.sort(key=lambda x: (x[0], x[1]))
    open_paths = _open_paths()
    moved_mib = 0.0
    moved_count = 0
    for sz, p, kind, detail in sized:
        if kind == "dir" and sz <= 0.0:
            # 空缓存目录（0 字节）不迁移：没有可加速的数据，迁移只会增加条目与卷 churn；
            # 等应用真正写入缓存后再纳管（悬空旧链仍需修复，不走此分支）
            summ["skipped"].append({"src": p, "reason": "empty"})
            continue
        if moved_count >= max_items:
            summ["skipped"].append({"src": p, "reason": "round_item_limit"})
            continue
        if moved_count > 0 and moved_mib + sz > max_move_mib:
            summ["skipped"].append({"src": p, "reason": "round_byte_limit",
                                    "size_mib": round(sz, 1)})
            continue
        # 先检查占用，再决定是否扩容/迁移：避免为忙目录白建 slice 空占内存
        if _is_busy(p, open_paths, now):
            reason = ("gpu_in_use" if (os.path.basename(p) in GPU_CACHE_NAMES
                                       and not _test_mode()) else "busy")
            summ["skipped"].append({"src": p, "reason": reason})
            _BUSY_RETRY[p] = now + 120.0
            continue
        mount = _pick_volume(sz)
        if not mount:
            summ["skipped"].append({"src": p, "reason": "no_space", "size_mib": round(sz, 1)})
            _BUSY_RETRY[p] = now + 60.0
            continue
        if dry_run:
            summ["skipped"].append({"src": p, "reason": "dry_run",
                                    "kind": kind, "size_mib": round(sz, 1),
                                    "mount": mount,
                                    "dest": _dest_for(p, mount)})
            continue
        status, info = _link_to_ram(p, detail if kind == "vram_link" else None, mount, now, open_paths)
        if status == "migrated":
            entries[p] = {"dest": info["dest"], "vol": os.path.basename(mount),
                          "size_mib": info["size_mib"], "linked_ts": now,
                          "kind": kind}
            moved_count += 1
            moved_mib += float(info["size_mib"])
            summ["migrated"].append({"src": p, "dest": info["dest"],
                                     "size_mib": info["size_mib"], "kind": kind})
            _log("BROWSER_MIGRATE %s -> %s (%.1fMiB, %s)" % (
                p, info["dest"], info["size_mib"], kind))
        elif status == "skip":
            summ["skipped"].append({"src": p, "reason": info})
            if info in ("busy", "busy_after_copy", "gpu_in_use"):
                _BUSY_RETRY[p] = now + 120.0
            elif info == "no_space":
                _BUSY_RETRY[p] = now + 60.0
        else:
            summ["errors"].append({"src": p, "error": info})
            _log("BROWSER_MIGRATE_ERR %s %s" % (p, info))
    if moved_count:
        st["updated"] = now
        _save_state(st)
    # 低余量 LRU 清理：让缓存卷在 Chromium 自动淘汰之外仍有缓冲，不触发 ENOSPC
    for m in volume_mounts():
        if _free_mib(m) < MIN_FREE_MIB:
            t = trim_volume(m)
            if t.get("deleted"):
                summ["trim"].append({"mount": m, **t})
                _log("BROWSER_TRIM %s deleted=%s freed=%.1fMiB" % (
                    m, t["deleted"], t["freed_mib"]))
    return summ


def restore(all_=True, only=None, copy_back=True):
    """回滚：把内存盘缓存搬回真实目录并移除软链；默认处理全部登记项。"""
    st = _load_state()
    entries = st.get("entries") or {}
    out = {"ok": True, "restored": [], "skipped": [], "errors": []}
    for src, rec in list(entries.items()):
        if only and src != only:
            continue
        dest = str((rec or {}).get("dest") or "")
        try:
            if os.path.islink(src) and dest:
                raw = os.readlink(src)
                tgt = raw if os.path.isabs(raw) else os.path.normpath(
                    os.path.join(os.path.dirname(src), raw))
                if os.path.abspath(tgt) == os.path.abspath(dest):
                    tmp = src + LINK_TMP_SUFFIX
                    if copy_back and os.path.isdir(dest):
                        os.unlink(src)
                        os.makedirs(src, exist_ok=True)
                        shutil.copytree(dest, src, symlinks=True, dirs_exist_ok=True,
                                        ignore=shutil.ignore_patterns(".TemporaryItems", ".Trashes", ".fseventsd"))
                    else:
                        os.unlink(src)
                        os.makedirs(src, exist_ok=True)
                    if os.path.lexists(tmp):
                        try:
                            os.unlink(tmp)
                        except OSError:
                            pass
                else:
                    out["skipped"].append({"src": src, "reason": "not_our_link"})
                    continue
            elif os.path.islink(src):
                out["skipped"].append({"src": src, "reason": "no_dest"})
                continue
            elif not os.path.isdir(src):
                os.makedirs(src, exist_ok=True)
            if dest and os.path.isdir(dest):
                _remove_tree(dest)
            entries.pop(src, None)
            out["restored"].append(src)
        except (OSError, shutil.Error) as e:
            out["errors"].append({"src": src, "error": repr(e)})
    if out["restored"]:
        _save_state(st)
    if only and not entries:
        pass
    return out


def status():
    st = _load_state()
    mounts = volume_mounts()
    vols = []
    for m in mounts:
        try:
            du = shutil.disk_usage(m)
            vols.append({"mount": m, "total_mib": round(du.total / 1048576.0, 1),
                         "used_mib": round(du.used / 1048576.0, 1),
                         "free_mib": round(du.free / 1048576.0, 1)})
        except OSError:
            pass
    return {"ok": True, "volumes": vols, "entries": len(st.get("entries") or {}),
            "browser_running": browser_running(),
            "release_idle_sec": RELEASE_IDLE_SEC,
            "base_vol_mib": BASE_VOL_MIB, "state": st}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--discover", action="store_true")
    ap.add_argument("--restore-all", action="store_true")
    ap.add_argument("--restore", default="")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--refresh", action="store_true")
    a = ap.parse_args()
    if a.status:
        print(json.dumps(status(), ensure_ascii=False, indent=2))
        return 0
    if a.discover:
        paths = _raw_discover()
        print(json.dumps([{"path": p, "kind": _classify(p)[0]}
                          for p in paths], ensure_ascii=False, indent=2))
        return 0
    if a.restore_all or a.restore:
        print(json.dumps(restore(only=a.restore or None), ensure_ascii=False, indent=2))
        return 0
    if a.apply or a.dry_run:
        print(json.dumps(tick(dry_run=a.dry_run, refresh=a.refresh),
                         ensure_ascii=False, indent=2))
        return 0
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
