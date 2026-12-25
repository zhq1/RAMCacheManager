#!/usr/bin/env python3
"""智能缓写公共判定 + 写入规律自学习 + 自适应策划 + 电池/读忙安全策略（各回写引擎共用）。

语义：
  - 项目级开关 settings.json -> projects[ident].smart_writeback（默认 True，每个项目默认开启）；
  - 只有「已链接到内存盘（linked）」且该开关为真的目录才走智能缓写；
  - 写入真实磁盘的时机：物理盘低 IO（读/写速率都低于阈值且采样新鲜）、所属应用退出、关机；
  - 读/写双维度保护：物理盘正在被其它程序大规模读取（read_rate >= READ_IO_BUSY_MIBPS）时
    同样视为忙，不主动发起回写（避免叠加本程序 IO 拖慢/损伤真实磁盘）；
  - 电池安全：电量 <= 阈值，或短时间电量异常快速下降（明显偏离正常放电轨迹）时，
    不再等待低 IO 窗口，强制进入「有序低 IO 写回」：仍单轮串行 1 个目标、目标间冷却/重查缩短、
    rsync 限速（URGENT_BWLIMIT_KBPS），确保该写回的数据在断电前落盘且不抢占磁盘；
  - 自学习：按小时桶累积真实物理盘写速率，识别该机器/该时段低 IO 规律（quiet hours），
    自动调整低 IO 阈值；按目标记录「样本数 / 写回次数 / 变更频率」，按目标自适应冷却时间，
    避免频繁小改动反复写盘（写放大），同时保证长变更不会无限期滞留内存盘；
  - 各引擎按优先级 / 冷却 / 单轮并发与预算串行调度，避免集中写盘抢占真实磁盘。
"""
import json
import os
import re
import subprocess
import time

HOME = os.path.expanduser("~")
RAM_HOME = os.environ.get("WB_RAM_HOME",
                          os.path.join(HOME, "Library", "Application Support", "RAMCacheManager"))
MNT = os.environ.get("WB_RAM_MNT", "/Volumes/ChromeRAMCache")
PHYS_RUNTIME = os.environ.get("WB_RAM_PHYS_KERNEL_RUNTIME",
                              os.path.join(MNT, ".wb_runtime", "ram_io_phys_kernel.json"))
LEARN = os.environ.get("WB_RAM_SMART_LEARN", os.path.join(MNT, ".wb_runtime", "smart_learn.json"))
SETTINGS = os.environ.get("WB_RAM_SETTINGS", os.path.join(RAM_HOME, "settings.json"))
PROJECTS = os.environ.get("WB_RAM_PROJECTS_SETTINGS", os.path.join(RAM_HOME, "projects.json"))

# 物理盘写速率 <= 阈值视为低 IO；采样过期无法确认低 IO 时不主动写（等退出/关机）
LOW_IO_MIBPS = float(os.environ.get("WB_RAM_SMART_LOW_IO_MIBPS", "8"))
STALE_SEC = float(os.environ.get("WB_RAM_SMART_IO_STALE_SEC", "30"))
COOLDOWN = float(os.environ.get("WB_RAM_SMART_COOLDOWN", "120"))
EXIT_PRI_WINDOW = float(os.environ.get("WB_RAM_SMART_EXIT_WINDOW", "300"))
# 自适应阈值范围（MiB/s）：安静时段可放宽，繁忙时段收紧
THRESH_MIN = float(os.environ.get("WB_RAM_SMART_TH_MIN", "3"))
THRESH_MAX = float(os.environ.get("WB_RAM_SMART_TH_MAX", "12"))
LEARN_SAVE_INTERVAL = float(os.environ.get("WB_RAM_SMART_LEARN_SAVE", "60"))
_LAST_SAVE = {"ts": 0.0}

# 读取 IO 忙阈值（MiB/s）：其它程序大规模读取时本程序不主动回写/重扫
READ_IO_BUSY_MIBPS = float(os.environ.get("WB_RAM_SMART_READ_BUSY_MIBPS", "16"))
# 电池安全策略：低电量 / 异常掉电（短时间快速下降或明显偏离正常轨迹）触发有序低 IO 写回
BATTERY_RUNTIME = os.environ.get(
    "WB_RAM_SMART_BATT_STATE", os.path.join(MNT, ".wb_runtime", "battery_state.json"))
BATTERY_LOW_PCT = float(os.environ.get("WB_RAM_SMART_BATT_LOW", "20"))
BATTERY_CRIT_PCT = float(os.environ.get("WB_RAM_SMART_BATT_CRIT", "10"))
BATTERY_FAST_PCT_PER_MIN = float(os.environ.get("WB_RAM_SMART_BATT_FAST_RATE", "1.0"))
BATTERY_CRIT_RATE = float(os.environ.get("WB_RAM_SMART_BATT_CRIT_RATE", "2.5"))
BATTERY_FAST_MIN_DROP = float(os.environ.get("WB_RAM_SMART_BATT_FAST_DROP", "3"))
BATTERY_DEVIATE_MIN_RATE = float(os.environ.get("WB_RAM_SMART_BATT_DEVIATE_RATE", "0.3"))
BATTERY_DEVIATE_MULT = float(os.environ.get("WB_RAM_SMART_BATT_DEVIATE_MULT", "3.0"))
BATTERY_WINDOW_SEC = float(os.environ.get("WB_RAM_SMART_BATT_WINDOW", "300"))
BATTERY_REFRESH_SEC = float(os.environ.get("WB_RAM_SMART_BATT_REFRESH", "30"))
# 紧急（电池）模式下的有序低 IO 参数：更短冷却/重查，rsync 限速
URGENT_COOLDOWN = float(os.environ.get("WB_RAM_SMART_URGENT_COOLDOWN", "45"))
URGENT_RECHECK = float(os.environ.get("WB_RAM_SMART_URGENT_RECHECK", "30"))
URGENT_BWLIMIT_KBPS = int(os.environ.get("WB_RAM_SMART_URGENT_BWLIMIT_KBPS", "4096"))
_BATT_MEM = {"ts": 0.0, "level": "ok", "info": {}}


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _phys_raw(now=None):
    """读取物理盘采样文件并判定新鲜度，返回 dict（一次读文件供各判定复用）。"""
    now = time.time() if now is None else float(now)
    d = _read_json(PHYS_RUNTIME)
    if not d.get("ok"):
        return {"fresh": False, "read_mibps": 0.0, "write_mibps": 0.0, "reason": "no_sample"}
    ts = float(d.get("ts", 0) or 0)
    if ts <= 0 or now - ts > STALE_SEC:
        return {"fresh": False, "read_mibps": 0.0, "write_mibps": 0.0, "reason": "stale"}
    return {"fresh": True,
            "read_mibps": float(d.get("read_rate_mibps", 0) or 0),
            "write_mibps": float(d.get("write_rate_mibps", 0) or 0),
            "reason": "ok"}


def io_load(now=None):
    """返回 (fresh, read_mibps, write_mibps, reason)：物理盘读+写双维度负载采样。"""
    p = _phys_raw(now)
    return p["fresh"], p["read_mibps"], p["write_mibps"], p["reason"]


def read_io_busy(now=None, read_mibps=None, fresh=None):
    """其它程序是否正在大规模读取（>= READ_IO_BUSY_MIBPS）；返回 (busy, read_mibps)。"""
    if read_mibps is not None and fresh is not None:
        return (bool(fresh) and float(read_mibps) >= READ_IO_BUSY_MIBPS), float(read_mibps)
    f, r, _w, _why = io_load(now)
    return (bool(f) and r >= READ_IO_BUSY_MIBPS), r


def low_io(now=None):
    """返回 (low, write_mibps, reason)：写/读都低才算低 IO。"""
    now = time.time() if now is None else float(now)
    fresh, rate, _reason = io_sample(now)
    if not fresh:
        return False, rate, _reason
    f, r, _w, _why = io_load(now)
    if f and r >= READ_IO_BUSY_MIBPS:
        return False, rate, "busy_read"
    if rate <= LOW_IO_MIBPS:
        return True, rate, "low"
    return False, rate, "busy"


def io_sample(now=None):
    """读取物理盘写采样，返回 (fresh, write_rate, reason)。"""
    p = _phys_raw(now)
    return p["fresh"], p["write_mibps"], p["reason"]


# ------------------------- 电池感知（低电/异常掉电 → 有序低 IO 立即写回） -------------------------

def parse_pmset_batt(text):
    """解析 `pmset -g batt` 输出 → {ok, on_ac, pct, state}。无电池/解析失败 ok=False。"""
    s = str(text or "")
    on_ac = "Now drawing from 'AC Power'" in s
    pct = -1.0
    state = ""
    for ln in s.splitlines():
        if "%" not in ln:
            continue
        m = re.search(r"(\d+(?:\.\d+)?)%", ln)
        if not m:
            continue
        pct = float(m.group(1))
        parts = [x.strip() for x in ln.split(";")]
        if len(parts) >= 2:
            state = parts[1].lower()
        break
    if pct < 0:
        return {"ok": False, "on_ac": True, "pct": 100.0, "state": "no_battery"}
    low_state = state.lower()
    if "discharging" in low_state:
        on_ac = False
    elif ("charging" in low_state or "charged" in low_state
          or "ac attached" in low_state or "finishing charge" in low_state):
        on_ac = True
    return {"ok": True, "on_ac": bool(on_ac), "pct": pct, "state": state or ("ac" if on_ac else "discharging")}


def read_battery():
    """读取当前电池状态（只读；支持 WB_RAM_TEST_BATT 注入测试）。"""
    inj = os.environ.get("WB_RAM_TEST_BATT", "")
    if inj:
        if inj.strip().lower() in ("off", "none", "no_battery", "ac"):
            return {"ok": False, "on_ac": True, "pct": 100.0, "state": "no_battery"}
        d = {"ok": True, "on_ac": True, "pct": 100.0, "state": ""}
        for kv in inj.split(";"):
            if "=" not in kv:
                continue
            k, v = kv.split("=", 1)
            k = k.strip().lower()
            v = v.strip()
            if k == "pct":
                try:
                    d["pct"] = float(v)
                except ValueError:
                    pass
            elif k == "on_ac":
                d["on_ac"] = v not in ("0", "false", "False", "no")
            elif k == "state":
                d["state"] = v.lower()
        if "discharging" in d["state"]:
            d["on_ac"] = False
        return d
    try:
        r = subprocess.run(["/usr/bin/pmset", "-g", "batt"], capture_output=True,
                           text=True, errors="replace", timeout=3)
        return parse_pmset_batt(r.stdout)
    except Exception:
        return {"ok": False, "on_ac": True, "pct": 100.0, "state": "no_battery"}


def observe_battery(state, now, pct, on_ac, state_str="discharging"):
    """纯函数：累积电池样本并判定低电/异常掉电。返回 (new_state, info)。

    判定（非外接电源时）：
      - critical：电量 <= BATTERY_CRIT_PCT，或短窗口掉电速率 >= BATTERY_CRIT_RATE 且掉电 >= BATTERY_FAST_MIN_DROP；
      - low：电量 <= BATTERY_LOW_PCT，或窗口内掉电速率 >= BATTERY_FAST_PCT_PER_MIN 且掉电 >= BATTERY_FAST_MIN_DROP，
        或相对历史正常放电轨迹 norm_rate 明显偏离（速率 >= max(FAST_RATE, 2*norm_rate) 且掉电 >= FAST_MIN_DROP）。
    外接电源（on_ac）不触发且清空采样窗口。
    """
    now = time.time() if now is None else float(now)
    st = state if isinstance(state, dict) else {}
    norm = float(st.get("norm_rate", 0.0) or 0.0)
    pct = float(pct)
    samples = []
    for x in (st.get("samples") or []):
        if isinstance(x, (list, tuple)) and len(x) == 2:
            try:
                samples.append([float(x[0]), float(x[1])])
            except (TypeError, ValueError):
                continue
    if on_ac:
        info = {"ok": True, "level": "ok", "on_ac": True, "pct": pct, "rate": 0.0, "drop": 0.0,
                "why": "ac", "fast": False, "norm_rate": round(norm, 3), "samples": 0}
        ns = {"ts": now, "pct": pct, "on_ac": True, "state": str(state_str or ""),
              "samples": [], "norm_rate": norm, "level": "ok", "why": "ac", "rate": 0.0, "drop": 0.0}
        return ns, info
    samples.append([now, pct])
    samples = [s for s in samples if now - s[0] <= BATTERY_WINDOW_SEC][-12:]
    rate = 0.0
    drop = 0.0
    elapsed = 0.0
    if len(samples) >= 2:
        t0, p0 = samples[0]
        elapsed = max(0.0, now - t0)
        drop = max(0.0, p0 - pct)
        if elapsed >= 20.0:
            rate = drop / (elapsed / 60.0)
    fast = bool(drop >= BATTERY_FAST_MIN_DROP and rate >= BATTERY_FAST_PCT_PER_MIN)
    # 明显偏离历史正常放电轨迹：掉电 >= 3% 且速率 >= max(0.3%/min, 3×历史正常速率)
    dev_thr = max(BATTERY_DEVIATE_MIN_RATE, norm * BATTERY_DEVIATE_MULT)
    deviated = bool(norm > 0 and drop >= BATTERY_FAST_MIN_DROP and rate >= dev_thr)
    very_fast = bool(drop >= BATTERY_FAST_MIN_DROP and rate >= BATTERY_CRIT_RATE)
    low = bool(pct <= BATTERY_LOW_PCT)
    crit = bool(pct <= BATTERY_CRIT_PCT) or very_fast
    if crit:
        level = "critical"
        why = "critical" if pct <= BATTERY_CRIT_PCT else "fast_drop"
    elif low or fast or deviated:
        level = "low"
        why = "low" if low else ("fast_drop" if fast else "fast_drop_deviate")
    else:
        level = "ok"
        why = "ok"
    # 仅在正常放电时学习正常轨迹（异常/低电样本不污染基线）
    if level == "ok" and rate > 0:
        norm = rate if norm <= 0 else round(0.7 * norm + 0.3 * rate, 3)
    info = {"ok": True, "level": level, "on_ac": False, "pct": pct, "rate": round(rate, 3),
            "drop": round(drop, 2), "elapsed_sec": round(elapsed, 1),
            "why": why, "fast": bool(fast or deviated or very_fast),
            "norm_rate": round(norm, 3), "samples": len(samples)}
    ns = {"ts": now, "pct": pct, "on_ac": False, "state": str(state_str or ""),
          "samples": samples, "norm_rate": norm, "level": level, "why": why,
          "rate": round(rate, 3), "drop": round(drop, 2)}
    return ns, info


def _battery_save(ns):
    """写电池状态到内存盘 runtime（不主动创建卷外目录；失败静默）。"""
    try:
        d = os.path.dirname(BATTERY_RUNTIME)
        if not d or not os.path.isdir(d):
            return False
        tmp = BATTERY_RUNTIME + ".tmp.%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(ns, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, BATTERY_RUNTIME)
        return True
    except OSError:
        return False


def battery_urgency(now=None, force=False):
    """返回 (level, info)：level = ok | low | critical；info 含 why/pct/rate/drop/on_ac。

    30s 缓存（优先内存盘状态文件，其次进程内），避免每 tick 反复 spawn pmset。
    """
    global _BATT_MEM
    now = time.time() if now is None else float(now)
    if not force:
        prev = _read_json(BATTERY_RUNTIME)
        p_ts = float(prev.get("ts", 0) or 0)
        if p_ts > 0 and 0 <= now - p_ts < BATTERY_REFRESH_SEC:
            return str(prev.get("level") or "ok"), prev
        m = _BATT_MEM
        m_ts = float(m.get("ts", 0) or 0)
        if m_ts > 0 and 0 <= now - m_ts < BATTERY_REFRESH_SEC:
            return str(m.get("level") or "ok"), m.get("info") or {}
    raw = read_battery()
    if not raw.get("ok"):
        info = {"ok": False, "level": "ok", "on_ac": True, "pct": 100.0, "why": "no_battery",
                "rate": 0.0, "drop": 0.0, "fast": False, "norm_rate": 0.0}
        _BATT_MEM = {"ts": now, "level": "ok", "info": info}
        return "ok", info
    prev = _read_json(BATTERY_RUNTIME)
    ns, info = observe_battery(prev, now, raw["pct"], bool(raw["on_ac"]), raw.get("state") or "")
    info = dict(info, ts=now)
    _BATT_MEM = {"ts": now, "level": info.get("level", "ok"), "info": info}
    _battery_save(ns)
    return str(info.get("level") or "ok"), info


# ------------------------- 写入规律学习 -------------------------

def empty_profile():
    return {"v": 1, "hours": {}, "targets": {}, "updated": 0.0,
            "samples": 0, "quiet_hours": []}


def load_profile(path=None):
    d = _read_json(path or LEARN)
    p = empty_profile()
    for k in ("hours", "targets"):
        if isinstance(d.get(k), dict):
            p[k] = d[k]
    for k in ("updated", "samples"):
        try:
            p[k] = float(d.get(k, 0) or 0)
        except (TypeError, ValueError):
            p[k] = 0.0
    if isinstance(d.get("quiet_hours"), list):
        p["quiet_hours"] = [int(x) for x in d["quiet_hours"] if isinstance(x, (int, float))]
    return p


def save_profile(profile, path=None):
    """原子写入学习结果；仅由引擎按节流间隔调用，避免高频写盘。"""
    try:
        dst = path or LEARN
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        tmp = dst + ".tmp.%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(profile, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, dst)
        return True
    except OSError:
        return False


def save_profile_throttled(profile, now=None, interval=None, path=None):
    now = time.time() if now is None else float(now)
    gap = LEARN_SAVE_INTERVAL if interval is None else float(interval)
    if now - float(_LAST_SAVE.get("ts", 0) or 0) < gap:
        return False
    if save_profile(profile, path):
        _LAST_SAVE["ts"] = now
        return True
    return False


def observe(profile, now, rate, low=None):
    """记录一次物理盘写速率采样到当前小时桶。"""
    now = time.time() if now is None else float(now)
    h = str(time.localtime(now).tm_hour)
    b = profile.setdefault("hours", {}).setdefault(h, {"n": 0, "sum": 0.0, "low": 0})
    b["n"] = int(b.get("n", 0)) + 1
    b["sum"] = round(float(b.get("sum", 0.0)) + max(0.0, float(rate)), 4)
    is_low = (float(rate) <= LOW_IO_MIBPS) if low is None else bool(low)
    if is_low:
        b["low"] = int(b.get("low", 0)) + 1
    profile["samples"] = int(profile.get("samples", 0)) + 1
    profile["updated"] = now
    profile["quiet_hours"] = quiet_hours(profile)
    return profile


def hour_means(profile):
    means = {}
    for h, b in (profile.get("hours") or {}).items():
        try:
            n = int(b.get("n", 0))
            if n > 0:
                means[int(h)] = float(b.get("sum", 0.0)) / n
        except (TypeError, ValueError, AttributeError):
            continue
    return means


def quiet_hours(profile, limit=None):
    """从学习结果给出安静时段（真实盘写速率较低的整点集合）。"""
    means = hour_means(profile)
    if not means:
        return []
    th = LOW_IO_MIBPS if limit is None else float(limit)
    q = [h for h, m in means.items() if m <= th]
    if not q:
        q = sorted(means, key=lambda h: means[h])[:max(1, len(means) // 4)]
    return sorted(q)


def adaptive_threshold(profile, now=None):
    """自适应低 IO 阈值：安静时段适度放宽（更敢批量写），繁忙时段收紧（不抢盘）。"""
    now = time.time() if now is None else float(now)
    h = time.localtime(now).tm_hour
    base = LOW_IO_MIBPS
    if h in quiet_hours(profile):
        return round(min(THRESH_MAX, base * 1.5), 3)
    m = hour_means(profile).get(h)
    if m is not None and m > base:
        # 繁忙时段按「反比」收紧：越忙阈值越低（base²/m），最低不低于 THRESH_MIN
        return round(max(THRESH_MIN, min(base, base * base / m)), 3)
    return round(base, 3)


def adaptive_low(now=None, profile=None, sample_rate=None, fresh=True):
    """返回 (low, rate, reason, threshold)。

    优先级：
      1. 电池低电/异常掉电 → 强制 low=True，reason="battery_low"/"battery_critical"
         （不依赖磁盘采样新鲜度：断电丢数据风险高于低 IO 等待；引擎仍按单轮 1 目标限速写回）；
      2. 采样过期/缺失 → 不写（no_sample）；
      3. 其它程序在大规模读取（>= READ_IO_BUSY_MIBPS）→ 不写（busy_read）；
      4. 写速率 <= 自适应阈值 → low。
    """
    now = time.time() if now is None else float(now)
    prof = profile if profile is not None else load_profile()
    th = adaptive_threshold(prof, now)
    rate = float(sample_rate or 0.0)
    try:
        blevel, _binfo = battery_urgency(now)
        if blevel in ("low", "critical"):
            return True, rate, "battery_" + blevel, th
    except Exception:
        pass
    if not fresh:
        return False, rate, "no_sample", th
    f, r, _w, _why = io_load(now)
    if f and r >= READ_IO_BUSY_MIBPS:
        return False, rate, "busy_read", th
    if rate <= th:
        return True, rate, "low", th
    return False, rate, "busy", th


def target_cooldown(key, profile, base=None, now=None):
    """按目标学习结果调整冷却：写回越频繁（小改动多）冷却越长，最多 base*2。

    低频变更目标保持 base；从未出现过变化的目标也保持 base（避免新目标久等）。
    """
    base = COOLDOWN if base is None else float(base)
    t = (profile.get("targets") or {}).get(key)
    if not isinstance(t, dict):
        return max(30.0, base)
    n = int(t.get("samples", 0) or 0)
    fl = int(t.get("flushes", 0) or 0)
    if n < 3:
        return max(30.0, base)
    ratio = min(1.0, fl / float(n))
    # 每次采样都写回（ratio≈1）→ 2x；偶尔写回 → 1x~1.5x
    cd = base * (1.0 + ratio)
    return round(max(30.0, min(base * 2.0, cd)), 1)


def observe_target(profile, key, now, changed_bytes=0, flushed=False):
    """记录目标级规律：采样次数、写回次数、累计变更量、活动 EWMA。"""
    now = time.time() if now is None else float(now)
    t = profile.setdefault("targets", {}).setdefault(
        key, {"samples": 0, "flushes": 0, "changed": 0, "last": 0.0, "activity": 0.0})
    t["samples"] = int(t.get("samples", 0)) + 1
    if changed_bytes:
        t["changed"] = int(t.get("changed", 0)) + int(changed_bytes)
    if flushed:
        t["flushes"] = int(t.get("flushes", 0)) + 1
        t["last"] = now
    prev = float(t.get("activity", 0.0) or 0.0)
    t["activity"] = round(0.8 * prev + 0.2 * (1.0 if changed_bytes else 0.0), 3)
    return profile


def priority_score(key, profile, now, exited=False, last_flush=0.0, last_bytes=0,
                   base_pri=0):
    """综合优先级（数值越小越先写）：退出应用 > 安静时段 > 久未写 > 变更量大。"""
    prof = profile or empty_profile()
    hour_quiet = time.localtime(now).tm_hour in quiet_hours(prof)
    old_s = min(3600.0, max(0.0, now - float(last_flush or 0))) / 3600.0
    t = (prof.get("targets") or {}).get(key) or {}
    act = float(t.get("activity", 0.0) or 0.0)
    score = 100.0 * base_pri
    if exited:
        score -= 100.0
    if hour_quiet:
        score -= 12.0
    score -= old_s * 20.0
    score -= min(5.0, float(last_bytes or 0) / (64.0 * 1048576.0)) * 4.0
    score += act * 6.0
    return round(score, 2)


# ------------------------- 项目开关读取 -------------------------

def read_projects():
    """项目开关权威源：settings.json 优先，回退 projects.json 镜像。"""
    for path in (SETTINGS, PROJECTS):
        d = _read_json(path)
        pr = d.get("projects")
        if isinstance(pr, dict) and pr:
            return pr
    return {}


def smart_enabled(projects, ident, default=True):
    v = (projects or {}).get(ident)
    if isinstance(v, dict) and "smart_writeback" in v:
        return bool(v.get("smart_writeback"))
    return bool(default)


def shutdown_writeback(projects, ident, default=False):
    v = (projects or {}).get(ident)
    if isinstance(v, dict) and "shutdown_writeback" in v:
        return bool(v.get("shutdown_writeback"))
    return bool(default)
