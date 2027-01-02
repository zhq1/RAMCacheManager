#!/usr/bin/env python3
"""全内存卷统一协同调度：共享卷 / 程序卷 / 微块池 / 社交卷统一水位与跨区借调。

历史问题：.ram_partitions.py（共享/程序/微块）与 .ram_social.py（微信/QQ 独立卷）
各自维护容量与借调，互不感知，导致「共享卷大量空闲，QQ/微信卷满了却借不到」。

本模块只做跨系统协同，不替换任何既有调度器：
  - 统一枚举所有已挂载内存卷，按字节级 statvfs 计算容量/水位；
  - 红条卷（可用 <12%）从富余卷借入最老的静默冷目录（目录级软链重定向，应用透明）；
  - 原卷恢复或 donor 紧张时自动归还，0 悬空、幂等、失败完整回滚。
"""
import argparse
import hashlib
import importlib.util
import json
import os
import shutil
import signal
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
RAM_HOME = os.environ.get("WB_RAM_HOME", os.path.join(
    os.path.expanduser("~"), "Library", "Application Support", "RAMCacheManager"))
STATE = os.environ.get("WB_RAM_COORD_STATE", os.path.join(RAM_HOME, "日志", "ram_coordinator.json"))
RED_RATIO = float(os.environ.get("WB_RAM_COORD_RED", "0.12"))
RECOVER_RATIO = float(os.environ.get("WB_RAM_COORD_RECOVER", "0.25"))
DONOR_RATIO = float(os.environ.get("WB_RAM_COORD_DONOR", "0.35"))
DONOR_MIN_MIB = float(os.environ.get("WB_RAM_COORD_DONOR_MIN_MIB", "4"))
SHARED_KEEP_MIB = float(os.environ.get("WB_RAM_COORD_SHARED_KEEP_MIB", "24"))
IDLE_SEC = float(os.environ.get("WB_RAM_COORD_IDLE_SEC", "120"))
COOLDOWN_SEC = float(os.environ.get("WB_RAM_COORD_COOLDOWN_SEC", "300"))
MIN_MOVE_MIB = float(os.environ.get("WB_RAM_COORD_MIN_MOVE_MIB", "0.5"))
# 高负载保护：系统 load1 达到阈值时跳过常规调度（迁移/扫描），减少与外部构建抢 CPU
# （显存 NFS slow rpc 的主要放大因素是 CPU 饥饿）。<=0 关闭。
LOAD_GUARD = float(os.environ.get("WB_RAM_COORD_LOAD_GUARD", "16"))
SAMPLE_INTERVAL = float(os.environ.get("WB_RAM_COORD_SAMPLE_INTERVAL", "300"))
PURGE_TRASH = os.environ.get("WB_RAM_COORD_TRASH", "1") != "0"
LEARN_MAX_SAMPLES = int(os.environ.get("WB_RAM_COORD_LEARN_SAMPLES", "288"))
# 决策窗口：按最近 24 次采样（默认 2 小时）自学习，避免策略切换后 24h 历史长期滞后；
# 若出现持续性水位骤降（新策略/新缓存布局），2 次确认后重置窗口快速收敛。
LEARN_RECENT_SAMPLES = int(os.environ.get("WB_RAM_COORD_LEARN_RECENT", "24"))
LEARN_REGIME_DROP_RATIO = float(os.environ.get("WB_RAM_COORD_REGIME_DROP_RATIO", "0.35"))
LEARN_REGIME_CONFIRM = int(os.environ.get("WB_RAM_COORD_REGIME_CONFIRM", "2"))
BORROW_DIR = "_cross_borrow"
EXCLUDE_PARTS = frozenset((
    "db_storage", "config", "nt_db", "app_data", "business", "account",
    "Msg", "message", "KV", "CRTX", "Resource", "resources", "databases",
))


_MOD_CACHE = {}


def _load_mod(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _cached_mod(name, filename):
    """模块级缓存：按源码 mtime 失效，常驻协调器更新代码后自动热加载，无需重启。"""
    p = os.path.join(HERE, filename)
    try:
        mt = os.path.getmtime(p)
    except OSError:
        mt = 0.0
    key = (name, mt)
    mod = _MOD_CACHE.get(key)
    if mod is None:
        mod = _load_mod(name, filename)
        _MOD_CACHE.clear()
        _MOD_CACHE[key] = mod
    return mod


def _parts():
    return _cached_mod("wb_coord_parts", ".ram_partitions.py")


def _social():
    return _cached_mod("wb_coord_social", ".ram_social.py")


def _read_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("borrows"), dict):
            return d
    except (OSError, ValueError, TypeError):
        pass
    return {"borrows": {}}


def _write_state(st):
    try:
        os.makedirs(os.path.dirname(STATE), exist_ok=True)
        tmp = STATE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, sort_keys=True)
        os.replace(tmp, STATE)
        return True
    except OSError:
        return False


def _stat(mount):
    """字节级容量 (size_mib, free_mib, used_mib, ratio)；非挂载点返回 None。"""
    try:
        st = os.statvfs(mount)
        total = st.f_blocks * st.f_frsize
        avail = st.f_bavail * st.f_frsize
        if total <= 0:
            return None
        used = max(0, total - avail)
        return (total / 1048576.0, avail / 1048576.0, used / 1048576.0,
                used / float(total))
    except OSError:
        return None


def _safe(s):
    return hashlib.sha1(str(s).encode("utf-8")).hexdigest()[:16]


def all_volumes():
    """统一枚举分区卷 + 社交卷 + 易失日志卷（日志卷仅展示不参与借调）。"""
    pm = _parts()
    sm = _social()
    out = []
    try:
        idx = pm.load_index()
    except Exception:
        idx = {"volumes": {}}
    for key, rec in sorted((idx.get("volumes") or {}).items()):
        mount = rec.get("mount") or ""
        if "__resize" in key or rec.get("status") != "active" or not pm.is_mounted(mount):
            continue
        s = _stat(mount)
        if not s:
            continue
        out.append({"key": "part:" + key, "short": key, "mount": mount, "kind": rec.get("kind") or "app",
                    "size_mib": s[0], "free_mib": s[1], "used_mib": s[2], "ratio": s[3],
                    "eligible": rec.get("kind") != "volatile"})
    for r in sm.roots():
        mount = r["mount"]
        if not sm.mounted(mount):
            continue
        s = _stat(mount)
        if not s:
            continue
        out.append({"key": "social:" + r["key"], "short": r["key"], "mount": mount,
                    "kind": "social", "size_mib": s[0], "free_mib": s[1], "used_mib": s[2],
                    "ratio": s[3], "eligible": True, "root": r})
    return out


def _own_used_mib(v):
    """卷自身占用（扣除借入到该卷的 _cross_borrow 数据），用于学习默认容量。"""
    mount = v.get("mount") or ""
    borrow = os.path.join(mount, BORROW_DIR)
    borrowed = _tree_mib(borrow) if os.path.isdir(borrow) else 0.0
    return max(0.0, float(v.get("used_mib", 0.0)) - borrowed)


def donor_capacity(v):
    """可安全借出的空闲 MiB：共享卷留增长护栏，所有卷按学习峰值留一部分自用余量。"""
    if not v.get("eligible") or v["kind"] in ("volatile", "webcache"):
        return 0.0
    if v["ratio"] > 1.0 - DONOR_RATIO:
        return 0.0
    free = v["free_mib"]
    reserve = 0.5 * float(v.get("learned_mib", 0.0))
    if v["kind"] == "shared":
        reserve = max(reserve, SHARED_KEEP_MIB, _own_used_mib(v) * 0.25)
    free = max(0.0, free - reserve)
    if free < DONOR_MIN_MIB:
        return 0.0
    return free


def _p90(values):
    xs = sorted(float(x) for x in values)
    if not xs:
        return 0.0
    idx = max(0, min(len(xs) - 1, int((len(xs) * 9 + 9) // 10) - 1))
    return xs[idx]


def record_samples(vols, st, now):
    """后台学习：采样各卷自身占用，p90 × 1.15 作为下次挂载/扩容默认容量。

    保留 LEARN_MAX_SAMPLES 条长历史供审计，但决策只取最近 LEARN_RECENT_SAMPLES 条；
    当调度策略切换导致水位持续骤降（如整目录缓存改为文件级差异化），
    确认 LEARN_REGIME_CONFIRM 次后收缩历史窗口，避免旧水位空占真实内存/触发 swap。
    """
    last = float(st.get("last_sample", 0))
    if now - last < SAMPLE_INTERVAL:
        return False
    hist = st.setdefault("history", {})
    learned = st.setdefault("learned", {})
    regime = st.setdefault("regime_drop", {})
    for v in vols:
        own = round(_own_used_mib(v), 2)
        key = v["key"]
        arr = hist.setdefault(key, [])
        p90_long = _p90(arr) if arr else 0.0
        if arr and p90_long > 8.0 and own < p90_long * LEARN_REGIME_DROP_RATIO:
            n = int(regime.get(key) or 0) + 1
            regime[key] = n
            if n >= LEARN_REGIME_CONFIRM:
                # 策略切换确认：清空过期高水位，从当前样本重新累积学习窗口
                del arr[:]
                regime[key] = 0
        else:
            regime[key] = 0
        arr.append(own)
        if len(arr) > LEARN_MAX_SAMPLES:
            del arr[:-LEARN_MAX_SAMPLES]
        window = arr[-max(1, LEARN_RECENT_SAMPLES):]
        p90 = _p90(window)
        peak = max(window)
        target = max(1.0 if peak < 2 else 2.0, p90 * 1.15)
        cap = max(1.0, float(v.get("size_mib", target)))
        learned[key] = {
            "mib": round(min(cap, target), 1),
            "p90": round(p90, 2), "peak": round(peak, 2),
            "samples": len(window), "updated": now,
        }
    st["last_sample"] = now
    return True


def _tree_mib(path):
    total = 0
    for dp, _dirs, files in os.walk(path, followlinks=False):
        for n in files:
            p = os.path.join(dp, n)
            if os.path.islink(p):
                continue
            try:
                total += os.path.getsize(p)
            except OSError:
                pass
    return total / 1048576.0


def _max_age(path):
    latest = 0.0
    try:
        latest = max(latest, os.path.getmtime(path))
    except OSError:
        pass
    for dp, dirs, files in os.walk(path, followlinks=False):
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(dp, d))]
        for n in files:
            p = os.path.join(dp, n)
            if os.path.islink(p):
                continue
            try:
                latest = max(latest, os.path.getmtime(p))
            except OSError:
                pass
    return max(0.0, time.time() - latest)


def _allowed_rel(rel):
    parts = [p for p in str(rel).replace("\\", "/").split("/") if p]
    return bool(parts) and not any(p in EXCLUDE_PARTS for p in parts)


def candidates(v):
    """枚举该卷上可借出的静默冷目录（只取软链指向本卷的托管目录）。"""
    out = []
    mount = os.path.realpath(v["mount"])
    if v["kind"] == "social":
        sm = _social()
        r = v["root"]
        for rel, kind in sm.plan_targets(r):
            if kind not in ("media", "cache", "log") or not _allowed_rel(rel):
                continue
            src = sm.resolve_target(r, rel)
            if not os.path.islink(src) or not os.path.isdir(src):
                continue
            dest = os.path.realpath(src)
            if not (dest == mount or dest.startswith(mount + os.sep)):
                continue
            sz = _tree_mib(dest)
            age = _max_age(dest)
            if sz >= MIN_MOVE_MIB and age >= IDLE_SEC:
                out.append({"owner": v["key"], "rel": rel, "src": src, "dest": dest,
                            "size_mib": sz, "age": age, "kind": kind,
                            "ram_link": os.path.relpath(sm.ram_of(r, rel), os.path.dirname(src))})
    else:
        pm = _parts()
        idx = pm.load_index()
        for tkey, e in sorted((idx.get("targets") or {}).items()):
            if e.get("vol_key") != v["short"] or e.get("borrowed_from"):
                continue
            src = e.get("src") or ""
            dest = e.get("dest") or ""
            if not src or not dest or not os.path.islink(src) or not os.path.isdir(dest):
                continue
            rd = os.path.realpath(dest)
            if not (rd == mount or rd.startswith(mount + os.sep)):
                continue
            if not _allowed_rel(tkey):
                continue
            sz = _tree_mib(dest)
            age = _max_age(dest)
            if sz >= MIN_MOVE_MIB and age >= IDLE_SEC:
                out.append({"owner": v["key"], "rel": tkey, "src": src, "dest": dest,
                            "size_mib": sz, "age": age, "kind": "part",
                            "ram_link": os.readlink(src)})
    out.sort(key=lambda x: (-x["size_mib"], x["rel"]))
    return out


def do_borrow(cand, donor, st):
    """把冷目录搬到 donor 卷的 _cross_borrow 下，并原子替换应用可见软链。"""
    dest_dir = os.path.join(donor["mount"], BORROW_DIR, _safe(cand["owner"]), _safe(cand["rel"]))
    src = cand["src"]
    old_link = os.readlink(src)
    if os.path.lexists(dest_dir):
        return False, "borrow target exists"
    try:
        os.makedirs(os.path.dirname(dest_dir), exist_ok=True)
        shutil.copytree(cand["dest"], dest_dir, symlinks=True,
                        ignore=shutil.ignore_patterns(".TemporaryItems", ".Trashes", ".fseventsd"))
        if _tree_mib(dest_dir) + 0.05 < cand["size_mib"]:
            raise RuntimeError("copy incomplete")
        os.unlink(src)
        os.symlink(dest_dir, src)
        # 软链已切换且副本校验通过，删除源目录释放压力卷空间（失败则回滚）
        if os.path.isdir(cand["dest"]) and os.path.realpath(cand["dest"]) != os.path.realpath(dest_dir):
            shutil.rmtree(cand["dest"])
        st["borrows"][src] = {
            "owner": cand["owner"], "rel": cand["rel"], "src": src,
            "old_link": old_link, "ram_link": cand["ram_link"],
            "old_dest": cand["dest"],
            "donor": donor["key"], "donor_mount": donor["mount"],
            "borrow_dir": dest_dir, "size_mib": round(cand["size_mib"], 2),
            "ts": time.time(),
        }
        _write_state(st)
        return True, "borrowed %.2fMiB -> %s" % (cand["size_mib"], donor["key"])
    except (OSError, shutil.Error, RuntimeError) as e:
        if not os.path.lexists(src):
            try:
                os.symlink(old_link, src)
            except OSError:
                pass
        shutil.rmtree(dest_dir, ignore_errors=True)
        return False, str(e)


def do_return(src, st, volumes=None):
    """把已借出的目录搬回所属卷并恢复规范软链；失败回滚保持借调态。"""
    entry = st["borrows"].get(src)
    if not entry:
        return False, "unknown borrow"
    vols = {v["key"]: v for v in (volumes if volumes is not None else all_volumes())}
    owner = vols.get(entry["owner"])
    if not owner:
        return False, "owner volume missing"
    borrow_dir = entry["borrow_dir"]
    old_link = entry["old_link"]
    if entry["owner"].startswith("social:"):
        sm = _social()
        key = entry["owner"].split(":", 1)[1]
        matches = [r for r in sm.roots() if r["key"] == key]
        if not matches:
            return False, "social root missing"
        back_dir = sm.ram_of(matches[0], entry["rel"])
        link_target = sm.rel_symlink(entry["rel"])
    else:
        back_dir = entry.get("old_dest") or ""
        link_target = entry.get("ram_link") or old_link
    if not back_dir:
        return False, "return target missing"
    if not os.path.isdir(borrow_dir):
        # 借调目录已消失（卷重建/清理）：只删记录会留下悬空软链，必须把应用可见路径
        # 改回原卷内的可用位置（back_dir 可能已随借调删除，重建空目录兜底）
        try:
            os.makedirs(back_dir, exist_ok=True)
            if os.path.islink(src) or not os.path.exists(src):
                tmp_link = src + ".wb_coord_tmp"
                if os.path.lexists(tmp_link):
                    os.unlink(tmp_link)
                os.symlink(link_target, tmp_link)
                os.replace(tmp_link, src)
        except OSError as e:
            return False, "borrow dir gone, link restore failed: %r" % (e,)
        st["borrows"].pop(src, None)
        _write_state(st)
        return True, "borrow dir gone, link restored"
    # 归还前预检空间：原卷未必放得下整笔借调（如 16MiB QQ 卷归还 18.58MiB Pic），
    # 否则 copytree 会在 ENOSPC 时留下半截目录并反复重试写满原卷。
    if not os.path.isdir(back_dir):
        need = 0
        for dp, _dn, fns in os.walk(borrow_dir, followlinks=False):
            for fn in fns:
                try:
                    need += os.lstat(os.path.join(dp, fn)).st_size
                except OSError:
                    pass
        probe = os.path.dirname(back_dir)
        while probe and not os.path.exists(probe):
            probe = os.path.dirname(probe)
        try:
            free = shutil.disk_usage(probe).free
        except OSError:
            free = 0
        if need > free:
            return False, "insufficient space: need %.2fMiB free %.2fMiB" % (
                need / 1048576.0, free / 1048576.0)
    try:
        os.makedirs(os.path.dirname(back_dir), exist_ok=True)
        if not os.path.isdir(back_dir):
            shutil.copytree(borrow_dir, back_dir, symlinks=True,
                            ignore=shutil.ignore_patterns(".TemporaryItems", ".Trashes", ".fseventsd"))
        else:
            # 合并归还期间在借调目录新增的文件，不覆盖已有较新版本
            shutil.copytree(borrow_dir, back_dir, symlinks=True, dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns(".TemporaryItems", ".Trashes", ".fseventsd"))
        tmp_link = src + ".wb_coord_tmp"
        if os.path.lexists(tmp_link):
            os.unlink(tmp_link)
        os.symlink(link_target, tmp_link)
        os.replace(tmp_link, src)
        shutil.rmtree(borrow_dir, ignore_errors=True)
        st["borrows"].pop(src, None)
        _write_state(st)
        return True, "returned %.2fMiB -> %s" % (entry.get("size_mib", 0), owner["key"])
    except (OSError, shutil.Error) as e:
        return False, str(e)


def purge_trash_all():
    """清空全部 nodev 内存盘卷的 .Trashes：删除的文件直接从内存释放，不驻留回收站。"""
    out = []
    if not PURGE_TRASH:
        return out
    try:
        sh = _cached_mod("wb_coord_selfheal", ".ram_selfheal.py")
        lines = sh._mount_lines()
        for _dev, mp, _opt in sh._ram_volumes(lines):
            freed, removed = sh.purge_trash_dir(mp)
            if removed:
                out.append({"mount": mp, "removed": removed,
                            "freed_mib": round(freed / 1048576.0, 4)})
    except Exception:
        pass
    return out


def run_once(now=None, do_purge=True):
    """一轮协同：清内存盘回收站 → 学习容量样本 → 归还借调 → 红条卷跨区借调。"""
    now = now if now is not None else time.time()
    st = _read_state()
    purged = purge_trash_all() if (PURGE_TRASH and do_purge) else []
    vols = all_volumes()
    for v in vols:
        v["learned_mib"] = float((st.get("learned", {}).get(v["key"]) or {}).get("mib", 0.0))
    by_key = {v["key"]: v for v in vols}
    events = []
    if record_samples(vols, st, now):
        _write_state(st)
    # 1) 归还：原卷余量恢复 >= RECOVER_RATIO，或 donor 自身吃紧
    for src, entry in list(st["borrows"].items()):
        owner = by_key.get(entry["owner"])
        donor = by_key.get(entry["donor"])
        if not owner or not donor:
            continue
        donor_free = donor_capacity(donor)
        need_mib = float(entry.get("size_mib") or 0.0) * 1.05
        owner_room = float(owner.get("free_mib") or 0.0)
        owner_can_fit = owner_room + 0.1 >= need_mib
        if owner_can_fit and (owner["ratio"] <= 1.0 - RECOVER_RATIO or donor_free < 0.5):
            ok, why = do_return(src, st, vols)
            events.append({"action": "return", "owner": entry["owner"], "src": src,
                           "ok": ok, "reason": why})
    # 2) 借调：红条卷从任意富余卷借静默冷目录；每次成功后刷新 donor 余量，避免多笔借调挤爆同一卷
    for v in vols:
        # RED_RATIO 是「可用比例」阈值：used_ratio >= 1 - RED_RATIO 才是红条卷
        if v["ratio"] <= 1.0 - RED_RATIO or v["size_mib"] < 2:
            continue
        cooldown = st.setdefault("cooldown", {})
        if now - float(cooldown.get(v["key"], 0)) < COOLDOWN_SEC:
            continue
        cands = candidates(v)
        if not cands:
            continue
        placed = False
        for cand in cands:
            donors = [(donor_capacity(d), d) for d in vols
                      if d["key"] != v["key"] and donor_capacity(d) > 0]
            fit = [(cap, d) for cap, d in donors if cap + 0.1 >= cand["size_mib"]]
            if not fit:
                continue
            # 优先选富余最多且非共享卷的 donor，避免把共享缓存挤满
            fit.sort(key=lambda x: (x[1]["kind"] == "shared", -x[0]))
            _, donor = fit[0]
            ok, why = do_borrow(cand, donor, st)
            events.append({"action": "borrow", "owner": v["key"], "donor": donor["key"],
                           "rel": cand["rel"], "size_mib": round(cand["size_mib"], 2),
                           "ok": ok, "reason": why})
            if ok:
                moved = float(cand["size_mib"])
                for vol, delta in ((v, -moved), (donor, moved)):
                    vol["used_mib"] = max(0.0, vol["used_mib"] + delta)
                    vol["free_mib"] = max(0.0, vol["free_mib"] - delta)
                    total = vol["used_mib"] + vol["free_mib"]
                    vol["ratio"] = vol["used_mib"] / total if total > 0 else 0.0
                cooldown[v["key"]] = now
                _write_state(st)
                placed = True
                break
        if not placed:
            cooldown[v["key"]] = now
            _write_state(st)
    return {"ok": True, "volumes": len(vols), "borrows": len(st["borrows"]),
            "purged": purged, "events": events,
            "learned": {k: x.get("mib") for k, x in sorted(st.get("learned", {}).items())}}


def load_guard_skip(load1, threshold=None):
    """高负载保护：load1 >= 阈值返回 True（跳过本轮常规调度）。阈值 <= 0 关闭。"""
    t = LOAD_GUARD if threshold is None else float(threshold)
    if t <= 0:
        return False
    try:
        return float(load1) >= t
    except (TypeError, ValueError):
        return False


def hot_tick_interval(active_roots, busy_interval=8.0, idle_interval=30.0):
    """编译热文件调度间隔：有活跃编译根用高频（默认 8s），空闲降到低频（默认 30s）省 CPU。"""
    try:
        busy = float(busy_interval)
        idle = float(idle_interval)
    except (TypeError, ValueError):
        busy, idle = 8.0, 30.0
    if idle < busy:
        idle = busy
    return busy if active_roots else idle


def daemon(interval=60):
    """守护：每 15s 快速清回收站（删除即释放），每 interval 秒做一轮完整协同调度。"""
    running = [True]
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, lambda *_: running.__setitem__(0, False))
    last_full = 0.0
    last_purge = 0.0
    last_hot = 0.0
    last_hot_check = 0.0
    last_browser = 0.0
    last_vlog = 0.0
    last_pg = 0.0
    hot_roots = []
    hot_interval = max(4.0, float(os.environ.get("WB_BUILD_HOT_INTERVAL", "8")))
    hot_idle_interval = max(hot_interval, float(os.environ.get("WB_BUILD_HOT_IDLE_INTERVAL", "30")))
    browser_interval = max(8.0, float(os.environ.get("WB_BROWSER_CACHE_INTERVAL", "20")))
    vlog_interval = max(10.0, float(os.environ.get("WB_VRAM_LOGS_INTERVAL", "30")))
    pg_interval = max(60.0, float(os.environ.get("WB_PATH_GUARD_INTERVAL", "600")))
    while running[0]:
        now = time.time()
        try:
            _mt = globals().get("_MEMTRIM_MOD")
            if _mt is None:
                import importlib.util as _ilu
                _sp = _ilu.spec_from_file_location("wb_memtrim", os.path.join(HERE, ".ram_memtrim.py"))
                _mt = _ilu.module_from_spec(_sp)
                _sp.loader.exec_module(_mt)
                globals()["_MEMTRIM_MOD"] = _mt
            _mt.maybe(now)
            if _mt.should_recycle(104):
                os._exit(0)
        except Exception:
            pass
        try:
            _load1 = os.getloadavg()[0]
        except OSError:
            _load1 = 0.0
        if load_guard_skip(_load1):
            time.sleep(1)
            continue
        if now - last_purge >= 15:
            try:
                purge_trash_all()
            except Exception:
                pass
            last_purge = now
        if now - last_full >= interval:
            try:
                run_once(now=now, do_purge=False)
            except Exception as e:
                sys.stderr.write("[coordinator] %s\n" % e)
            # 统一智能池编排：自学习容量/运行缩容/写热点驱动/内存+显存水位线
            hot_roots = []
            try:
                _up_mod = _cached_mod("wb_unified_pool", ".ram_unified_pool.py")
                _up_rep = _up_mod.run_once(apply=True)
                hot_roots = (_up_rep.get("watermark") or {}).get("hot_build_roots") or []
            except Exception as e:
                sys.stderr.write("[coordinator] unified_pool: %s\n" % e)
            # 显存优先智能缓存放置层：随显存卷状态自动升/降层与 LRU；任何异常不阻塞协同调度
            if os.environ.get("WB_RAM_VRAM_TIER", "1") != "0":
                try:
                    _tier_mod = _cached_mod("wb_vram_tier", ".ram_vram_tier.py")
                    _tier_mod.enforce()
                except Exception as e:
                    sys.stderr.write("[coordinator] vram_tier: %s\n" % e)
            last_full = now
        # 编译热文件差异化：活跃编译每 8s 接入显存，空闲降到 30s（活跃度每 8s 检查一次）
        if (os.environ.get("WB_RAM_VRAM_TIER", "1") != "0"
                and now - last_hot_check >= hot_interval):
            last_hot_check = now
            try:
                _hot_mod = _cached_mod("wb_build_hotfiles", ".ram_build_hotfiles.py")
                _active = hot_roots or _hot_mod.active_build_roots(_hot_mod.discover_build_dirs())
                if now - last_hot >= hot_tick_interval(_active, hot_interval, hot_idle_interval):
                    _hot_mod.tick(now=now, extra_roots=hot_roots, gc_orphans=True)
                    last_hot = now
            except Exception as e:
                sys.stderr.write("[coordinator] build_hotfiles: %s\n" % e)
        # 浏览器/Chromium 内核高速缓存 → 内存盘（非显存）：最多 20s 一轮，新缓存快速接管
        if now - last_browser >= browser_interval:
            try:
                _bc_mod = _cached_mod("wb_browser_cache", ".ram_browser_cache.py")
                _bc_mod.tick(now=now)
            except Exception as e:
                sys.stderr.write("[coordinator] browser_cache: %s\n" % e)
            last_browser = now
        # 高频日志 → 显存卷（释放内存盘/RAM 占用）：迁移 + 旧目录延迟清理
        if now - last_vlog >= vlog_interval:
            try:
                _vl_mod = _cached_mod("wb_vram_logs", ".ram_vram_logs.py")
                _vl_mod.tick(now=now)
            except Exception as e:
                sys.stderr.write("[coordinator] vram_logs: %s\n" % e)
            last_vlog = now
        # 路径守卫：shell rc / Go env 里指向已消失卷的死路径自动迁移（备份+幂等，白名单变量）
        if os.environ.get("WB_PATH_GUARD", "1") != "0" and now - last_pg >= pg_interval:
            try:
                _pg = _cached_mod("wb_path_guard", ".ram_path_guard.py")
                _pg_rep = _pg.run_once()
                if _pg_rep.get("fixed"):
                    sys.stderr.write("[coordinator] path_guard fixed %d: %s\n" % (
                        len(_pg_rep["fixed"]),
                        "; ".join("%s->%s" % (f["var"], f["new"]) for f in _pg_rep["fixed"])))
                _gb = ((_pg_rep.get("fallback_clean") or {}).get("go-build") or {})
                if _gb.get("deleted_files"):
                    sys.stderr.write("[coordinator] path_guard fallback clean: %s\n" % json.dumps(
                        _gb, ensure_ascii=False))
            except Exception as e:
                sys.stderr.write("[coordinator] path_guard: %s\n" % e)
            last_pg = now
        for _ in range(1):
            if not running[0]:
                break
            time.sleep(1)
    return 0


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--once", action="store_true")
    p.add_argument("--daemon", action="store_true")
    p.add_argument("--status", action="store_true")
    p.add_argument("--interval", type=int, default=60)
    a = p.parse_args()
    if a.status:
        st = _read_state()
        vols = all_volumes()
        for v in vols:
            v["learned_mib"] = (st.get("learned", {}).get(v["key"]) or {}).get("mib")
        print(json.dumps({"volumes": vols, "borrows": st["borrows"],
                          "learned": st.get("learned", {})},
                         ensure_ascii=False, indent=2))
        return 0
    if a.daemon:
        return daemon(a.interval)
    print(json.dumps(run_once(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
