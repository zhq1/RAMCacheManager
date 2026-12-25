#!/usr/bin/env python3
"""内存压力 / 活跃 swap 防线：内存盘扩容前必须先过这一关。

重要口径修正：`sysctl vm.swapusage` 的 used 只是“已换出的页仍占着交换文件”，
并不代表系统正在频繁换页。真正危险的是**持续的 swap 换出（写磁盘）活动**。
因此本模块以 vm_stat 的 Swapins/Swapouts 计数器增量计算速率（页/秒 -> MiB/s），
只有“明显在频繁读写 swap（尤其写入 swap）”或可用内存逼近安全线时才限制扩容。
本模块只读系统指标，状态文件仅用于跨进程计算差值，优先放内存盘。
"""
import json
import os
import re
import subprocess
import sys
import time

MIB = 1048576


def _env_float(name, default=None):
    v = os.environ.get(name)
    if v is None or v == "":
        return default
    try:
        return float(v)
    except ValueError:
        return default


def parse_vm_stat(text):
    """解析 macOS vm_stat 输出，返回 MiB 口径与 swap 累计页数。"""
    page_size = 4096
    m = re.search(r"page size of (\d+) bytes", text or "")
    if m:
        page_size = int(m.group(1))
    vals = {}
    for line in (text or "").splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        key = k.strip().lower().strip('"').replace("pages ", "").replace(" ", "_")
        v = v.strip().rstrip(".")
        if v.isdigit():
            vals[key] = int(v)
    def mib(name):
        return vals.get(name, 0) * page_size / float(MIB)
    free = mib("free")
    inactive = mib("inactive")
    speculative = mib("speculative")
    return {"free_mib": round(free, 1), "inactive_mib": round(inactive, 1),
            "speculative_mib": round(speculative, 1),
            "avail_mib": round(free + inactive + speculative, 1),
            "conservative_avail_mib": round(free + inactive, 1),
            "page_size": page_size,
            "swapins": int(vals.get("swapins", 0)),
            "swapouts": int(vals.get("swapouts", 0))}


def parse_swapusage(text):
    """解析 sysctl vm.swapusage（仅作信息展示，不作为“正在换页”判据）。"""
    def grab(label):
        m = re.search(label + r"\s*=\s*([0-9.]+)([KMGTP]?)", text or "")
        if not m:
            return 0.0
        val = float(m.group(1))
        unit = m.group(2).upper()
        scale = {"K": 1 / 1024.0, "M": 1.0, "G": 1024.0, "T": 1048576.0,
                 "P": 1073741824.0, "": 1 / 1024.0 / 1024.0}.get(unit, 1.0)
        return round(val * scale, 1)
    return {"total_mib": grab("total"), "used_mib": grab("used"),
            "free_mib": grab("free")}


def _run(cmd, timeout=3):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.stdout or ""
    except Exception:
        return ""


def _state_path():
    p = os.environ.get("WB_RAM_MEMGUARD_STATE")
    if p:
        return p
    mnt = os.environ.get("WB_RAM_MNT", "/Volumes/ChromeRAMCache")
    d = os.path.join(mnt, ".wb_runtime")
    if os.path.isdir(d):
        return os.path.join(d, "memguard_swap_state.json")
    return None


def _load_state(path):
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_state(path, data):
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp.%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, separators=(",", ":"))
        os.replace(tmp, path)
    except Exception:
        pass


def sample():
    """采集当前内存/活跃 swap 状态；环境变量注入仅用于测试/模拟。

    环境变量：WB_RAM_MEM_PHYS_MIB / WB_RAM_MEM_AVAIL_MIB / WB_RAM_MEM_SWAP_USED_MIB
    （仅展示）/ WB_RAM_MEM_SWAPOUT_PPS / WB_RAM_MEM_SWAPIN_PPS（页/秒，直接注入活跃度）。
    """
    phys_override = _env_float("WB_RAM_MEM_PHYS_MIB")
    avail_override = _env_float("WB_RAM_MEM_AVAIL_MIB")
    swap_override = _env_float("WB_RAM_MEM_SWAP_USED_MIB")
    pps_out = _env_float("WB_RAM_MEM_SWAPOUT_PPS")
    pps_in = _env_float("WB_RAM_MEM_SWAPIN_PPS")
    if phys_override is None:
        try:
            phys = int(os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") / MIB)
        except Exception:
            phys = 0
    else:
        phys = int(phys_override)
    need_vm = avail_override is None or pps_out is None or pps_in is None
    vm = parse_vm_stat(_run(["/usr/bin/vm_stat"])) if need_vm else {}
    swap = parse_swapusage(_run(["/usr/sbin/sysctl", "vm.swapusage"])) \
        if swap_override is None else {}
    avail = float(avail_override) if avail_override is not None else vm.get("avail_mib", 0.0)
    swap_used = float(swap_override) if swap_override is not None \
        else swap.get("used_mib", 0.0)
    page_size = vm.get("page_size", 4096) or 4096
    now = time.time()
    state_path = None if (pps_out is not None and pps_in is not None) else _state_path()
    prev = _load_state(state_path)
    rate_out = rate_in = 0.0
    rate_valid = False
    streak = int(prev.get("busy_streak", 0) or 0)
    if pps_out is not None or pps_in is not None:
        rate_out = float(pps_out or 0.0)
        rate_in = float(pps_in or 0.0)
        rate_valid = True
        src_rate = "env"
    elif state_path and vm and vm.get("swapouts", 0) >= 0:
        pts = float(prev.get("ts", 0) or 0)
        dt = now - pts
        if pts > 0 and dt >= 2.0 and "swapouts" in prev:
            d_out = max(0, vm["swapouts"] - int(prev.get("swapouts", 0)))
            d_in = max(0, vm["swapins"] - int(prev.get("swapins", 0)))
            rate_out = d_out / dt
            rate_in = d_in / dt
            rate_valid = True
        src_rate = "delta" if rate_valid else "baseline"
        if rate_valid:
            # 连续两次明显换出才算“持续频繁换页”
            if rate_out >= 128.0:
                streak += 1
            else:
                streak = 0
            try:
                if state_path:
                    os.makedirs(os.path.dirname(state_path), exist_ok=True)
                    _save_state(state_path, {"ts": now, "swapouts": vm["swapouts"],
                                             "swapins": vm["swapins"], "busy_streak": streak})
            except Exception:
                pass
    else:
        src_rate = "unavailable" if not state_path else "baseline"
        streak = 0
    mibps_out = round(rate_out * page_size / float(MIB), 3)
    mibps_in = round(rate_in * page_size / float(MIB), 3)
    return {"phys_mib": int(phys), "avail_mib": round(avail, 1),
            "swap_used_mib": round(swap_used, 1),
            "swap_total_mib": round(swap.get("total_mib", 0.0), 1),
            "swapout_pps": round(rate_out, 1), "swapin_pps": round(rate_in, 1),
            "swapout_mibps": mibps_out, "swapin_mibps": mibps_in,
            "swap_rate_valid": bool(rate_valid), "swap_rate_source": src_rate,
            "swap_busy_streak": int(streak),
            "source": "env" if (avail_override is not None or pps_out is not None
                                or pps_in is not None) else "system"}


def _active_swap(s):
    """返回 (正在频繁换出?, 持续换出?, 说明)。只看速率，不看 swap used 存量。"""
    if not s.get("swap_rate_valid"):
        return False, False, ""
    out = float(s.get("swapout_mibps", 0) or 0)
    pps = float(s.get("swapout_pps", 0) or 0)
    streak = int(s.get("swap_busy_streak", 0) or 0)
    persistent = streak >= 2 or pps >= 8192.0  # 连续两次 >=128页/s 或单次 >=32MiB/s
    active = pps >= 128.0 or persistent
    if persistent:
        why = "系统持续向 swap 换出（%.2f MiB/s，连续 %d 次）" % (out, max(streak, 2))
    elif active:
        why = "系统正在向 swap 换出（%.2f MiB/s）" % out
    elif pps >= 32.0:
        why = "检测到 swap 换出活动（%.2f MiB/s）" % out
    else:
        why = ""
    return active, persistent, why


def level(s=None):
    """NORMAL / CAUTION / PRESSURE / CRITICAL（只读判定；swap 依据活跃速率）。"""
    s = s or sample()
    avail = float(s.get("avail_mib", 0) or 0)
    phys = float(s.get("phys_mib", 0) or 0)
    active, persistent, _why = _active_swap(s)
    if avail < 512 or persistent:
        return "CRITICAL"
    if avail < max(1024.0, phys * 0.08) or active:
        return "PRESSURE"
    if avail < max(2048.0, phys * 0.15) or float(s.get("swapout_pps", 0) or 0) >= 32.0:
        return "CAUTION"
    return "NORMAL"


def growth_budget(s=None):
    """返回当前允许新增的内存盘容量（MiB）与判定详情；swap 存量仅展示不参与限制。"""
    s = s or sample()
    lvl = level(s)
    phys = float(s.get("phys_mib", 0) or 0)
    avail = float(s.get("avail_mib", 0) or 0)
    reserve = max(1024.0, phys * 0.10)
    room = max(0.0, avail - reserve)
    factor = {"NORMAL": 1.0, "CAUTION": 0.5, "PRESSURE": 0.0,
              "CRITICAL": 0.0}.get(lvl, 0.0)
    active, persistent, why = _active_swap(s)
    if active:
        factor = 0.0
    allow = int(room * factor)
    return {"level": lvl, "allow_mib": allow, "room_mib": int(room),
            "reserve_mib": int(reserve), "phys_mib": int(phys),
            "avail_mib": round(avail, 1),
            "swap_used_mib": round(float(s.get("swap_used_mib", 0) or 0), 1),
            "swapout_mibps": s.get("swapout_mibps", 0.0),
            "swapout_pps": s.get("swapout_pps", 0.0),
            "swap_rate_valid": bool(s.get("swap_rate_valid")),
            "swap_active": bool(active), "swap_persistent": bool(persistent),
            "swap_reason": why}


def allow_grow(delta_mib, s=None):
    """新增/扩容 delta_mib 是否安全；返回 (bool, reason_dict)。"""
    b = growth_budget(s)
    delta = max(0.0, float(delta_mib))
    ok = delta <= b["allow_mib"]
    b["requested_mib"] = round(delta, 1)
    b["ok"] = bool(ok)
    if not ok:
        if b["swap_active"]:
            b["reason"] = "检测到活跃 swap 写入（%s），禁止扩容内存盘" % (
                b.get("swap_reason") or "%.2f MiB/s" % b["swapout_mibps"])
        elif b["level"] in ("PRESSURE", "CRITICAL"):
            b["reason"] = "可用内存偏低（%s，可用 %.0f MiB），禁止扩容" \
                % (b["level"], b["avail_mib"])
        else:
            b["reason"] = "扩容 %d MiB 超出安全余量（可用 %.0f MiB，保留 %.0f MiB，最多可增 %d MiB）" \
                % (int(delta), b["avail_mib"], b["reserve_mib"], b["allow_mib"])
    return ok, b


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    s = sample()
    out = {"sample": s, "level": level(s), "budget": growth_budget(s)}
    if "--grow" in argv:
        i = argv.index("--grow")
        try:
            delta = float(argv[i + 1])
        except (IndexError, ValueError):
            delta = 0.0
        ok, info = allow_grow(delta, s)
        out["growth"] = info
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
