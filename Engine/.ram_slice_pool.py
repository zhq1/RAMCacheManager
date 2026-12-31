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


def _pm():
    import importlib.util
    p = os.path.join(ENGINE, ".ram_partitions.py")
    spec = importlib.util.spec_from_file_location("wb_slice_pm", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _up():
    import importlib.util
    p = os.path.join(ENGINE, ".ram_unified_pool.py")
    spec = importlib.util.spec_from_file_location("wb_slice_up", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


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

    split=True 时对低利用 base 卷执行一次「拆分 base → 小 slice」单步迁移（仍受 load/忙卷门控）。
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
    # 拆分既有大 base 卷为小 slice（每轮最多一个逻辑卷、单步迁移，忙卷/高负载跳过）
    if split and not actions:
        for lv in view:
            if lv in ("shared", "hot_io") or lv.startswith("volatile"):
                continue
            ms = view[lv]["slices"]
            base = next((m for m in ms if m["is_base"]), None)
            if not base or base["size_mib"] < SLICE_MIB_MID:
                continue
            if base["used_mib"] > base["size_mib"] * 0.5:
                continue
            if now - float(last.get(lv, 0) or 0) < COOLDOWN_SEC:
                continue
            mg, mg_base = _mount_guard()
            fd = mg.try_acquire("slice-split:" + lv, base_dir=mg_base) if mg else None
            if mg and fd is None:
                continue
            try:
                r = split_base_step(idx, lv, apply=apply, pm=pm)
            finally:
                if mg and fd is not None:
                    mg.release(fd)
            if r.get("detached_base") or r.get("to_slice"):
                last[lv] = now
                actions.append({"logical": lv, "action": "split", "result": r})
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
