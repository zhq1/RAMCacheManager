"""Phase 1 小卷池化：逻辑卷由多个 slice 小卷组合，扩缩容不换卷、不卸载正在使用的挂载点。

设计：
  * 逻辑卷 L（如 system）的 base 卷沿用现有挂载点与索引键，保持兼容；
  * 扩容 = 新建 `s_<L>_<n>` slice 卷并加入池，不触碰现有挂载点（0 卸载、0 卡顿）；
  * 缩容 = 把低利用 slice 内的托管目标原子迁移到同逻辑卷其它 slice，再卸载该 slice；
  * 句柄忙、活跃借调、swap 高压或 load 过高时一律跳过，绝不阻塞程序；
  * 同逻辑卷动作带冷却，同一轮最多一个动作，避免抖动。
"""
import argparse
import json
import math
import os
import shutil
import time

ENGINE = os.path.dirname(os.path.abspath(__file__))

SLICE_MIB_SMALL = 8
SLICE_MIB_MID = 16
SLICE_MIB_LARGE = 32
SLICE_MIB_MAX = 64
MIN_SAMPLES = 24
SAFETY_P90 = 1.35
SAFETY_PEAK = 1.15
STEP_MIB = 8
COOLDOWN_SEC = 600.0
GROW_HYSTERESIS_MIB = 8.0
SHRINK_HYSTERESIS_MIB = 8.0
MAX_SLICES_PER_LV = 8
LOAD_BLOCK = 12.0
BASE_STEP_COOLDOWN_SEC = float(os.environ.get("WB_RAM_SLICE_STEP_COOLDOWN", "30"))

# base 卷根目录噪音项（HFS/系统元数据）：不算不可迁移内容
_BASE_NOISE = frozenset((".fseventsd", ".Trashes", ".TemporaryItems", ".metadata_never_index",
                         ".DS_Store", ".Spotlight-V100"))


_MG_CACHE = {"mtime": None, "mod": None}


def _mount_guard():
    import importlib.util
    gp = os.path.join(ENGINE, ".ram_mount_guard.py")
    try:
        mt = os.path.getmtime(gp)
    except OSError:
        return None, ""
    if _MG_CACHE["mod"] is None or _MG_CACHE["mtime"] != mt:
        sp = importlib.util.spec_from_file_location("wb_slice_mg", gp)
        mod = importlib.util.module_from_spec(sp)
        sp.loader.exec_module(mod)
        _MG_CACHE.update({"mtime": mt, "mod": mod})
    base = os.environ.get("WB_RAM_MOUNT_LOCK_DIR") or os.path.join(
        getattr(_pm(), "RAM_HOME", ""), "日志")
    return _MG_CACHE["mod"], base


_DYN_CACHE = {}


def _dyn(filename, name):
    import importlib.util
    p = os.path.join(ENGINE, filename)
    try:
        st = os.stat(p)
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        sig = None
    ent = _DYN_CACHE.get(name)
    if sig is not None and ent and ent[0] == sig:
        return ent[1]
    spec = importlib.util.spec_from_file_location(name, p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    if sig is not None:
        _DYN_CACHE[name] = (sig, mod)
    return mod


def _pm():
    return _dyn(".ram_partitions.py", "wb_slice_pm")


def _up():
    return _dyn(".ram_unified_pool.py", "wb_slice_up")


def slice_size_for(want_mib):
    """按目标体量选择单 slice 大小（8/16/32/64 MiB），避免单片过大造成缩容粒度粗。"""
    want = max(0.0, float(want_mib or 0))
    if want <= 32:
        return SLICE_MIB_SMALL
    if want <= 128:
        return SLICE_MIB_MID
    if want <= 512:
        return SLICE_MIB_LARGE
    return SLICE_MIB_MAX


def slice_key(logical, n):
    return "s_%s_%d" % (str(logical).replace("__", "_"), int(n))


def is_slice_key(key):
    k = str(key or "")
    if not k.startswith("s_") or "__" in k:
        return False
    parts = k.rsplit("_", 1)
    return len(parts) == 2 and parts[1].isdigit()


def logical_of(vol_key):
    """slice 键还原为逻辑卷名；非 slice 键原样返回。"""
    k = str(vol_key or "")
    if is_slice_key(k):
        return k[2:].rsplit("_", 1)[0]
    return k


def _used_mib(mount):
    try:
        du = shutil.disk_usage(mount)
        return round(du.used / 1048576.0, 2), round(du.total / 1048576.0, 2)
    except OSError:
        return 0.0, 0.0


def members(idx, logical):
    """返回逻辑卷的 slice 成员（base 卷 + s_<logical>_N）。"""
    out = []
    vols = (idx or {}).get("volumes") or {}
    base = vols.get(logical)
    if isinstance(base, dict) and base.get("status") == "active":
        used, size = _used_mib(base.get("mount") or "")
        out.append({"key": logical, "is_base": True,
                    "size_mib": float(base.get("size_mib") or size or 0.0),
                    "used_mib": used, "mount": base.get("mount") or "",
                    "dev": base.get("dev") or ""})
    prefix = "s_%s_" % logical
    for k, rec in vols.items():
        if not isinstance(rec, dict) or not k.startswith(prefix) or not is_slice_key(k):
            continue
        if rec.get("status") != "active":
            continue
        used, size = _used_mib(rec.get("mount") or "")
        out.append({"key": k, "is_base": False,
                    "size_mib": float(rec.get("size_mib") or size or 0.0),
                    "used_mib": used, "mount": rec.get("mount") or "",
                    "dev": rec.get("dev") or ""})
    out.sort(key=lambda x: (not x["is_base"], x["key"]))
    return out


def logical_view(idx):
    """按逻辑卷聚合视图，覆盖所有 base 卷与 slice 成员。"""
    vols = (idx or {}).get("volumes") or {}
    names = []
    for k, rec in vols.items():
        if not isinstance(rec, dict) or rec.get("status") != "active":
            continue
        if rec.get("kind") in ("micro", "webcache") or "__resize" in k:
            continue
        lv = logical_of(k)
        if lv not in names:
            names.append(lv)
    view = {}
    for lv in sorted(names):
        ms = members(idx, lv)
        view[lv] = {
            "slices": ms,
            "slice_count": len(ms),
            "total_size_mib": round(sum(m["size_mib"] for m in ms), 1),
            "total_used_mib": round(sum(m["used_mib"] for m in ms), 1),
        }
    return view


def plan(idx, logical, want_mib):
    """按目标容量给出 slice 增减计划（只算不执行）。"""
    ms = members(idx, logical)
    cur = sum(m["size_mib"] for m in ms)
    want = max(0.0, float(want_mib or 0))
    delta = want - cur
    size = slice_size_for(max(want, cur))
    out = {"logical": logical, "current_mib": round(cur, 1), "want_mib": round(want, 1),
           "slice_mib": size, "members": [m["key"] for m in ms]}
    # 回差 = 单 slice 大小：不足一个 slice 的缺口不新增（避免为 8MiB 缺口多开 16MiB
    # 后又被池回收形成 s_shared_N 每分钟创建/卸载的抖动）；缩容同样要至少省出一个 slice。
    non_base = sum(1 for m in ms if not m["is_base"])
    if delta >= max(GROW_HYSTERESIS_MIB, size) and len(ms) < MAX_SLICES_PER_LV:
        out["grow_slices"] = int((delta + size - 1) // size)
        out["shrink_slices"] = 0
    elif -delta >= max(SHRINK_HYSTERESIS_MIB, size) and non_base > 0:
        out["grow_slices"] = 0
        out["shrink_slices"] = min(non_base, max(1, int((-delta) // size)))
    else:
        out["grow_slices"] = 0
        out["shrink_slices"] = 0
    return out


def _target_mib(learned_rec):
    """由历史水位计算目标容量（p90/peak 安全系数）；样本不足返回 0（不动作）。"""
    if not isinstance(learned_rec, dict) or int(learned_rec.get("samples") or 0) < MIN_SAMPLES:
        return 0.0
    try:
        p90 = max(0.0, float(learned_rec.get("p90") or 0))
        peak = max(0.0, float(learned_rec.get("peak") or 0))
    except (TypeError, ValueError):
        return 0.0
    base = max(p90 * SAFETY_P90, peak * SAFETY_PEAK, 2.0)
    return float(int((base + STEP_MIB - 1) // STEP_MIB) * STEP_MIB)


def _actual_need_mib(lv_members):
    """按当前实际占用 + 合理增长余量给出容量上限，防止过期历史水位凭空造空 slice 空占内存。"""
    used = sum(max(0.0, float(m.get("used_mib") or 0.0)) for m in (lv_members or []))
    return float(max(32.0, int(math.ceil((used * 1.5 + 24.0) / 8.0) * 8)))


def effective_target_mib(learned_rec, lv_members):
    """历史目标上限与现实占用双约束：历史未收敛时也不放任空 slice 长期占内存。"""
    want = _target_mib(learned_rec)
    real = _actual_need_mib(lv_members)
    if want > 0:
        return min(want, real)
    # 样本不足但已存在空置 slice（例如旧版整目录缓存迁移后的残留）：按现实占用回收
    non_base = [m for m in (lv_members or []) if not m.get("is_base")]
    if non_base:
        return real
    return 0.0


def next_slice_index(idx, logical):
    n = 0
    for k in ((idx or {}).get("volumes") or {}):
        if not is_slice_key(k) or not k.startswith("s_%s_" % logical):
            continue
        try:
            n = max(n, int(k.rsplit("_", 1)[1]) + 1)
        except ValueError:
            pass
    return n


def grow(idx, logical, want_mib, apply=False, pm=None):
    """新增 slice 承接扩容，不触碰现有挂载点。"""
    pl = plan(idx, logical, want_mib)
    created = []
    if pl["grow_slices"] <= 0:
        return {"ok": True, "created": [], "plan": pl}
    if not apply:
        return {"ok": True, "created": ["plan:%s+%d" % (logical, pl["grow_slices"])], "plan": pl}
    pm = pm or _pm()
    # 扩容前必须过内存压力/活跃 swap 门控（与分区卷/社交卷同口径），
    # 避免 slice 无限新建把真实内存吃掉、反过来触发系统 swap 写入。
    gg = getattr(pm, "_growth_gate", None)
    if callable(gg):
        try:
            ok_g, info_g = gg(float(pl["slice_mib"]))
        except Exception as e:
            ok_g, info_g = True, {"reason": repr(e)}
        if not ok_g:
            return {"ok": False, "created": created, "skipped": "growth_gate",
                    "error": "memory pressure blocked grow: %s" % (
                        (info_g or {}).get("reason") or "insufficient memory headroom"),
                    "plan": pl}
    for _ in range(pl["grow_slices"]):
        key = slice_key(logical, next_slice_index(idx, logical))
        r = pm.create_volume(key, int(pl["slice_mib"]), idx)
        if not r or not r.get("ok"):
            return {"ok": False, "created": created, "error": str((r or {}).get("error")), "plan": pl}
        created.append(key)
    return {"ok": True, "created": created, "plan": pl}


def _busy(mount):
    try:
        up = _up()
        return up.volume_open_files(mount) != 0  # -1（检测失败）也视为忙
    except Exception:
        return True


def _is_micro_pool_entry(t):
    """微块池/_pool 存储内容由 .ram_blocks/.ram_partitions 管理，切片迁移不得触碰。

    _borrow 下的普通托管目标（borrowed_from 为空、有 src 软链）是已迁移的借用目标，
    可以像普通目标一样原子迁移到新 slice（mb01 等卷的收缩依赖它）；只有真正带
    borrowed_from 借约或 pool 标记的条目才排除。
    """
    dest = str((t or {}).get("dest") or "")
    if bool((t or {}).get("pool")) or "/_pool/" in dest or dest.endswith("/_pool"):
        return True
    if "/_borrow/" in dest or dest.endswith("/_borrow"):
        return bool((t or {}).get("borrowed_from"))
    return False


def _base_targets(idx, logical, base):
    """挂在 base 卷根目录内、可通过软链原子迁移的托管目标（不含微块池存储）。"""
    bm = os.path.realpath(base.get("mount") or "")
    if not bm:
        return []
    out = []
    for tk, t in (idx.get("targets") or {}).items():
        if not isinstance(t, dict) or t.get("vol_key") != logical:
            continue
        if _is_micro_pool_entry(t):
            continue
        src = t.get("src") or ""
        if not src or not os.path.islink(src):
            continue
        try:
            rp = os.path.realpath(src)
            dp = os.path.realpath(t.get("dest") or "")
        except OSError:
            continue
        if rp == bm or rp.startswith(bm + os.sep) or dp == bm or dp.startswith(bm + os.sep):
            out.append((tk, t))
    return out


def _base_non_movable(idx, logical, base):
    """base 根目录里除噪音与可迁移目标外的实际内容（如 _pool/_borrow/未知文件）→ 阻断卸载。"""
    bm = os.path.realpath(base.get("mount") or "")
    if not bm:
        return ["<no-mount>"]
    allowed = set()
    for _tk, t in _base_targets(idx, logical, base):
        for val in (t.get("dest") or "", t.get("src") or ""):
            if not val:
                continue
            try:
                rp = os.path.realpath(val)
            except OSError:
                continue
            if rp.startswith(bm + os.sep):
                allowed.add(rp[len(bm) + 1:].split(os.sep, 1)[0])
    # 任何微块池条目落在 base 下：其目录不可通过软链目标迁移
    for t in (idx.get("targets") or {}).values():
        if not isinstance(t, dict):
            continue
        d = t.get("dest") or ""
        if not d:
            continue
        try:
            dp = os.path.realpath(d)
        except OSError:
            continue
        if dp.startswith(bm + os.sep):
            allowed.add(dp[len(bm) + 1:].split(os.sep, 1)[0])
    # 可迁移目标 dest 的绝对路径集合：_pool/_borrow 下被托管目标覆盖的真实文件可随目标迁移，不算阻断
    managed_dests = []
    for t in (idx.get("targets") or {}).values():
        if not isinstance(t, dict) or t.get("pool"):
            continue
        d = str(t.get("dest") or "")
        if not d:
            continue
        try:
            dp = os.path.realpath(d)
        except OSError:
            dp = os.path.abspath(d)
        if dp.startswith(bm + os.sep):
            managed_dests.append(dp)
    blockers = []
    try:
        entries = os.listdir(bm)
    except OSError:
        return ["<unreadable>"]
    for name in entries:
        if name in _BASE_NOISE:
            continue
        if name in ("_pool", "_borrow"):
            # 仅当池目录里仍有「不属于任何可迁移目标」的真实文件才阻断；
            # 空骨架/纯空目录/全部由 _borrow 目标覆盖（如 mb01 的 QQ 目标）可随 base 卸载
            unmanaged = False
            for dp2, _dn2, fns2 in os.walk(os.path.join(bm, name), followlinks=False):
                for fn2 in fns2:
                    fp = os.path.realpath(os.path.join(dp2, fn2))
                    if not any(fp == d or fp.startswith(d + os.sep) for d in managed_dests):
                        unmanaged = True
                        break
                if unmanaged:
                    break
            if unmanaged:
                blockers.append(name)
            continue
        if name in allowed:
            continue
        p = os.path.join(bm, name)
        try:
            if os.path.islink(p):
                blockers.append(name)
                continue
            if os.path.isdir(p):
                has = False
                for _dp, _dn, fns in os.walk(p, followlinks=False):
                    if fns:
                        has = True
                        break
                if has:
                    blockers.append(name)
            else:
                blockers.append(name)
        except OSError:
            blockers.append(name)
    return blockers


def shrink_base_step(idx, logical, want_mib, apply=False, pm=None, max_moves=16,
                     time_budget=1.5):
    """把低利用大 base 卷内可迁移目标分批迁入小 slice，全部迁空后卸载 base。

    不整卷复制、不卸载正在使用的目标：逐目标 RAM→RAM 原子换链；
    有 _pool/_borrow 等不可迁移内容或目标有打开句柄时拒绝/跳过，绝不丢数据。
    """
    pm = pm or _pm()
    want = max(0.0, float(want_mib or 0))
    ms = members(idx, logical)
    base = next((m for m in ms if m["is_base"]), None)
    if not base:
        return {"ok": True, "skipped": "no_base"}
    if want <= 0 or base["size_mib"] <= want * 1.3 or base["used_mib"] > base["size_mib"] * 0.5:
        return {"ok": True, "skipped": "base_not_overallocated"}
    prune = getattr(pm, "prune_stale_pool_targets", None)
    if callable(prune):
        try:
            prune(idx, logical)
        except Exception:
            pass
    movable = _base_targets(idx, logical, base)
    blockers = _base_non_movable(idx, logical, base)
    if blockers:
        return {"ok": True, "skipped": "non_movable_content", "blockers": blockers[:6]}
    if not movable:
        if _busy(base["mount"]):
            return {"ok": True, "skipped": "busy"}
        if not apply:
            return {"ok": True, "detached_base": logical, "plan": True}
        r = pm.detach_volume(logical, idx)
        ok = bool(r and r.get("ok"))
        return {"ok": ok, "detached_base": logical if ok else None,
                "error": "" if ok else (r or {}).get("error", "detach failed")}
    # 预检所有待迁移目标目录：任一目标有打开句柄（如运行中的 SQLite/日志）则整轮跳过，
    # 不建新 slice、不搬半截，避免 base 未卸下反而多占内存。
    busy_targets = []
    for tk, t in movable:
        rp = os.path.realpath(t.get("dest") or t.get("src") or "")
        if rp and _busy(rp):
            busy_targets.append(tk)
    if busy_targets:
        return {"ok": True, "skipped": "target_busy", "busy_targets": busy_targets[:8]}
    need = sum(max(0.0, float((t or {}).get("size_mib") or 0.0)) for _tk, t in movable)
    if need <= 0:
        need = max(0.0, float(base.get("used_mib") or 0.0))
    others = [m for m in ms if not m["is_base"]]
    dest = None
    for m in sorted(others, key=lambda m: -(m["size_mib"] - m["used_mib"])):
        if m["size_mib"] - m["used_mib"] >= need + 1.0:
            dest = m
            break
    create_key = None
    new_size = int(max(8.0, min(64.0, math.ceil(max(want, need + 1.0, 8.0) / 8.0) * 8)))
    if dest is None:
        if len(ms) >= MAX_SLICES_PER_LV:
            return {"ok": True, "skipped": "too_many_slices", "movable": len(movable)}
        create_key = slice_key(logical, next_slice_index(idx, logical))
        if not apply:
            return {"ok": True, "plan": {
                "logical": logical, "targets": [tk for tk, _ in movable],
                "new_slice": create_key, "slice_mib": new_size}}
        gg = getattr(pm, "_growth_gate", None)
        if callable(gg):
            try:
                ok_g, info_g = gg(float(new_size))
            except Exception as e:
                ok_g, info_g = True, {"reason": repr(e)}
            if not ok_g:
                return {"ok": False, "error": "memory pressure blocked grow: %s" % (
                    (info_g or {}).get("reason") or "insufficient memory headroom")}
        r = pm.create_volume(create_key, new_size, idx)
        if not (r and r.get("ok")):
            return {"ok": False, "error": str((r or {}).get("error"))}
        dest = next((m for m in members(idx, logical) if m["key"] == create_key), None)
        if dest is None:
            return {"ok": False, "error": "slice missing after create"}
    if not apply:
        return {"ok": True, "plan": {
            "logical": logical, "targets": [tk for tk, _ in movable],
            "to_slice": dest["key"], "new_slice": create_key,
            "slice_mib": new_size if create_key else None}}
    moved, failed = [], None
    origin = {}
    t0 = time.time()
    for tk, t in movable[:max(1, int(max_moves))]:
        if time.time() - t0 > time_budget:
            break
        try:
            origin[tk] = {"dest": t.get("dest") or "", "vol_key": t.get("vol_key") or logical}
            r = pm._move_linked_dir(t, dest["key"], os.path.join(dest["mount"], tk),
                                    os.path.realpath(t.get("src") or ""), idx)
        except Exception as e:
            r = {"ok": False, "error": repr(e)}
        if not r or not r.get("ok"):
            failed = {"target": tk, "error": (r or {}).get("error", "move failed")}
            break
        moved.append(tk)
        try:
            dest["used_mib"] = min(dest["size_mib"], float(dest.get("used_mib") or 0.0) +
                                   float((t or {}).get("size_mib") or 0.0))
        except (TypeError, ValueError):
            pass
        if dest["size_mib"] - dest["used_mib"] < 1.0 and len(moved) < len(movable):
            break
    remaining = [tk for tk, _ in _base_targets(idx, logical, base)]
    out = {"ok": failed is None, "moved": moved, "remaining": len(remaining),
           "to_slice": dest["key"], "created_slice": create_key}
    if failed:
        out["error"] = failed.get("error")
        return out
    if remaining:
        return out
    r = pm.detach_volume(logical, idx)
    if r and r.get("ok"):
        out["detached_base"] = logical
        return out
    # 卸载 base 失败（如仍有系统索引/陈旧句柄占用）：把已迁目标原子搬回 base 并回收新 slice，
    # 保证不出现「base 未释放 + 额外 slice」的负优化；数据全程 RAM→RAM 无损。
    rolled = 0
    for tk in reversed(moved):
        cur = idx["targets"].get(tk) if isinstance(idx.get("targets"), dict) else None
        if not isinstance(cur, dict):
            continue
        old_dest = origin.get(tk, {}).get("dest") or os.path.join(base["mount"], tk)
        try:
            rb = pm._move_linked_dir(dict(cur), logical, old_dest,
                                     os.path.realpath(cur.get("src") or ""), idx)
        except Exception as e:
            rb = {"ok": False, "error": repr(e)}
        if rb and rb.get("ok"):
            rolled += 1
        else:
            out["rollback_error"] = (rb or {}).get("error", "rollback failed")
            break
    if rolled == len(moved) and create_key:
        try:
            cur_idx = idx.get("targets") or {}
            still = [tk for tk, t in cur_idx.items()
                     if isinstance(t, dict) and t.get("vol_key") == create_key]
            if not still:
                pm.detach_volume(create_key, idx)
        except Exception:
            pass
    out["rolled_back"] = rolled
    out["error"] = (r or {}).get("error", "detach failed")
    out["ok"] = False
    out["skipped"] = "detach_failed"
    return out


def shrink(idx, logical, want_mib, apply=False, pm=None, now=None):
    """迁出低利用 slice 内目标后卸载该 slice；忙卷/有活跃目标时跳过。"""
    pl = plan(idx, logical, want_mib)
    dropped = []
    if pl["shrink_slices"] <= 0:
        return {"ok": True, "dropped": [], "plan": pl}
    ms = members(idx, logical)
    droppable = [m for m in ms if not m["is_base"]]
    droppable.sort(key=lambda m: (m["used_mib"], m["key"]))
    pm = pm or _pm()
    for _ in range(pl["shrink_slices"]):
        if not droppable:
            break
        victim = droppable.pop(0)
        vkey = victim["key"]
        targets = [(tk, t) for tk, t in (idx.get("targets") or {}).items()
                   if isinstance(t, dict) and t.get("vol_key") == vkey]
        others = [m for m in members(idx, logical) if m["key"] != vkey]
        if not apply:
            dropped.append({"key": vkey, "plan": True, "targets": len(targets)})
            continue
        if _busy(victim["mount"]):
            dropped.append({"key": vkey, "skipped": "busy"})
            continue
        moved = 0
        for tk, t in targets:
            if not others:
                break
            dest_vol = min(others, key=lambda m: (m["size_mib"] - m["used_mib"]) * -1)
            try:
                r = pm._move_linked_dir(t, dest_vol["key"],
                                        os.path.join(dest_vol["mount"], tk),
                                        os.path.realpath(t.get("src") or ""), idx)
            except Exception as e:
                r = {"ok": False, "error": repr(e)}
            if not r or not r.get("ok"):
                break
            moved += 1
        if any(t.get("vol_key") == vkey for t in (idx.get("targets") or {}).values()):
            dropped.append({"key": vkey, "skipped": "targets_remain"})
            continue
        r = pm.detach_volume(vkey, idx)
        dropped.append({"key": vkey, "detached": bool(r and r.get("ok")),
                        "moved": moved, "error": (r or {}).get("error", "")})
        if not (r and r.get("ok")):
            break
    return {"ok": True, "dropped": dropped, "plan": pl}


def ensure_capacity(idx, logical, need_mib, apply=False, pm=None):
    """需求驱动：当前 slice 成员总空闲不足 need_mib 时新增 slice。"""
    ms = members(idx, logical)
    free = sum(max(0.0, m["size_mib"] - m["used_mib"]) for m in ms)
    if free >= float(need_mib or 0):
        return {"ok": True, "created": [], "free_mib": round(free, 1)}
    size = slice_size_for(max(float(need_mib or 0), 16.0))
    n = int((float(need_mib) - free + size - 1) // size)
    if not apply:
        return {"ok": True, "created": ["plan:%s+%d" % (logical, n)], "free_mib": round(free, 1)}
    pm = pm or _pm()
    gg = getattr(pm, "_growth_gate", None)
    if callable(gg):
        try:
            ok_g, info_g = gg(float(size) * min(n, 4))
        except Exception as e:
            ok_g, info_g = True, {"reason": repr(e)}
        if not ok_g:
            return {"ok": False, "created": [], "skipped": "growth_gate",
                    "error": "memory pressure blocked grow: %s" % (
                        (info_g or {}).get("reason") or "insufficient memory headroom")}
    keys = []
    for _ in range(min(n, 4)):
        key = slice_key(logical, next_slice_index(idx, logical))
        r = pm.create_volume(key, int(size), idx)
        if not (r and r.get("ok")):
            return {"ok": False, "created": keys, "error": str((r or {}).get("error"))}
        keys.append(key)
    return {"ok": True, "created": keys, "free_mib": round(free, 1)}


def _load_avg():
    try:
        return float(os.getloadavg()[0])
    except Exception:
        return 0.0


def reconcile(idx=None, learned=None, apply=False, now=None, state=None,
              pm=None, load_avg=None, split=False):
    """每轮至多一个 slice 动作；同逻辑卷冷却，防抖且绝不阻塞。

    split=True 时允许对低利用大 base 卷执行分批迁移目标并卸载 base（shrink_base_step），
    不整卷复制；忙卷/高负载/不可迁移内容（_pool/_borrow）一律跳过。split_base_step 仍保留为单步工具。
    """
    now = time.time() if now is None else now
    pm = pm or _pm()
    idx = idx if idx is not None else pm.load_index()
    state = state if isinstance(state, dict) else {}
    last = state.setdefault("last_action", {})
    if (load_avg if load_avg is not None else _load_avg()) >= LOAD_BLOCK:
        return {"ok": True, "actions": [], "skipped": "load"}
    learned = learned or {}
    actions = []
    view = logical_view(idx)
    for lv in view:
        want = effective_target_mib(learned.get("part:" + lv), view[lv]["slices"])
        if want <= 0:
            continue
        if now - float(last.get(lv, 0) or 0) < COOLDOWN_SEC:
            continue
        base_m = next((m for m in view[lv]["slices"] if m.get("is_base")), None)
        if (split and base_m and want > 0 and base_m["size_mib"] > want * 1.3
                and base_m["used_mib"] <= base_m["size_mib"] * 0.5):
            mg, mg_base = _mount_guard()
            fd = mg.try_acquire("slice-shrink-base:" + lv, base_dir=mg_base) if mg else None
            if mg and fd is None:
                continue
            try:
                rb = shrink_base_step(idx, lv, want, apply=apply, pm=pm)
            finally:
                if mg and fd is not None:
                    mg.release(fd)
            if apply and (rb.get("moved") or rb.get("detached_base") or rb.get("error")
                          or rb.get("skipped") == "detach_failed"):
                if rb.get("error"):
                    last[lv] = now
                elif rb.get("moved") and rb.get("remaining"):
                    # 分批迁移：短冷却后继续下一步，避免 600s 冷却导致几十个目标永远拆不完
                    last[lv] = now - COOLDOWN_SEC + BASE_STEP_COOLDOWN_SEC
                else:
                    last[lv] = now
                actions.append({"logical": lv, "action": "shrink_base", "result": rb})
                break
            if (not apply) and rb.get("plan"):
                actions.append({"logical": lv, "action": "shrink_base", "plan": rb["plan"]})
                break
        pl = plan(idx, lv, want)
        mg, mg_base = _mount_guard()
        if pl["grow_slices"] > 0:
            fd = mg.try_acquire("slice-grow:" + lv, base_dir=mg_base) if mg else None
            if mg and fd is None:
                continue
            try:
                r = grow(idx, lv, want, apply=apply, pm=pm)
            finally:
                if mg and fd is not None:
                    mg.release(fd)
            if r.get("created"):
                last[lv] = now
                actions.append({"logical": lv, "action": "grow", "created": r["created"]})
                if apply:
                    break
        elif pl["shrink_slices"] > 0:
            fd = mg.try_acquire("slice-shrink:" + lv, base_dir=mg_base) if mg else None
            if mg and fd is None:
                continue
            try:
                r = shrink(idx, lv, want, apply=apply, pm=pm, now=now)
            finally:
                if mg and fd is not None:
                    mg.release(fd)
            if r.get("dropped"):
                last[lv] = now
                actions.append({"logical": lv, "action": "shrink", "dropped": r["dropped"]})
                if apply:
                    break
    return {"ok": True, "actions": actions, "last_action": last}


def split_base_step(idx, logical, apply=False, pm=None, slice_mib=None):
    """Phase 1 拆分：把 base 卷内托管目标分批迁入小 slice（每次最多 1 个），全部迁完且 base 空闲则卸载。

    单步执行保证不制造长时间停顿；忙卷（有打开句柄）一律跳过。
    """
    ms = members(idx, logical)
    base = next((m for m in ms if m["is_base"]), None)
    if not base:
        return {"ok": False, "error": "no base volume", "logical": logical}
    bm = os.path.realpath(base["mount"])
    targets = []
    for tk, t in (idx.get("targets") or {}).items():
        if not isinstance(t, dict) or t.get("vol_key") != logical:
            continue
        if not t.get("src") or not os.path.islink(t["src"]):
            continue
        rp = os.path.realpath(t["src"])
        dp = os.path.realpath(t.get("dest") or "")
        if rp.startswith(bm + os.sep) or dp.startswith(bm + os.sep):
            targets.append((tk, t))
    if not targets:
        idle_ok = base["used_mib"] <= max(2.0, base["size_mib"] * 0.05)
        if idle_ok and not _busy(base["mount"]):
            if apply:
                pm = pm or _pm()
                r = pm.detach_volume(logical, idx)
                return {"ok": bool(r and r.get("ok")), "detached_base": logical,
                        "error": (r or {}).get("error", "")}
            return {"ok": True, "detached_base": logical, "plan": True}
        return {"ok": False, "error": "base not idle", "used_mib": base["used_mib"]}
    # 小目标（<4MiB）与池化分片目标不做拆分迁移：逐个搬几十上百个 map/png 小文件只有抖动没有收益
    big = [(tk, t) for tk, t in targets
           if not t.get("pool") and float(t.get("size_mib") or 0) >= 4.0]
    if not big:
        return {"ok": False, "error": "no large target", "logical": logical,
                "small_targets": len(targets)}
    if _busy(base["mount"]):
        return {"ok": False, "error": "base busy", "logical": logical}
    tk, t = sorted(big, key=lambda kv: float((kv[1] or {}).get("size_mib") or 0))[0]
    pm = pm or _pm()
    dest_slice = next((m for m in ms if not m["is_base"]
                       and (m["size_mib"] - m["used_mib"]) > 1.0), None)
    created = None
    if dest_slice is None:
        size = int(slice_mib or slice_size_for(max(16.0, float(t.get("size_mib") or 0))))
        key = slice_key(logical, next_slice_index(idx, logical))
        if not apply:
            return {"ok": True, "plan": {"logical": logical, "target": tk,
                                         "new_slice": key, "slice_mib": size}}
        gg = getattr(pm, "_growth_gate", None)
        if callable(gg):
            try:
                ok_g, info_g = gg(float(size))
            except Exception as e:
                ok_g, info_g = True, {"reason": repr(e)}
            if not ok_g:
                return {"ok": False, "error": "memory pressure blocked grow: %s" % (
                    (info_g or {}).get("reason") or "insufficient memory headroom")}
        r = pm.create_volume(key, size, idx)
        if not (r and r.get("ok")):
            return {"ok": False, "error": str((r or {}).get("error"))}
        created = key
        dest_slice = next((m for m in members(idx, logical) if m["key"] == key), None)
        if dest_slice is None:
            return {"ok": False, "error": "slice missing after create"}
    if not apply:
        return {"ok": True, "plan": {"logical": logical, "target": tk,
                                     "to_slice": dest_slice["key"]}}
    r = pm._move_linked_dir(t, dest_slice["key"],
                            os.path.join(dest_slice["mount"], tk),
                            os.path.realpath(t["src"]), idx)
    return {"ok": bool(r and r.get("ok")), "logical": logical, "target": tk,
            "to_slice": dest_slice["key"], "created_slice": created,
            "error": (r or {}).get("error", "")}


def main():
    g = argparse.ArgumentParser()
    g.add_argument("--view", action="store_true", help="输出逻辑卷聚合视图")
    g.add_argument("--plan", action="store_true", help="输出 slice 增减计划")
    g.add_argument("--apply", action="store_true", help="允许执行 slice 创建/迁移/卸载")
    g.add_argument("--split", action="store_true", help="允许把低利用大 base 卷单步拆为小 slice")
    a = g.parse_args()
    pm = _pm()
    idx = pm.load_index()
    if a.plan or a.apply:
        base = os.path.dirname(pm.index_path())
        coord_p = os.path.join(base, "日志", "ram_coordinator.json")
        learned = {}
        try:
            with open(coord_p, encoding="utf-8") as f:
                learned = (json.load(f) or {}).get("learned") or {}
        except (OSError, ValueError):
            pass
        rep = reconcile(idx, learned, apply=a.apply, split=a.split)
        print(json.dumps(rep, ensure_ascii=False, indent=2)[:4000])
        return 0
    print(json.dumps(logical_view(idx), ensure_ascii=False, indent=2)[:6000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
