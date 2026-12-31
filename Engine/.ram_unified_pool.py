"""内存盘 + 显存盘统一智能池编排（自学习容量 / 水位线 / 借调 / 写热点驱动）。

准则（不写死软件名、账户名、固定路径）：
  * 写密集 + 小体积 → 内存盘（实测 4K 0.003ms vs 显存 13ms）；
  * 写低频 + 大体积 → 显存盘（实测顺序 27-32 MiB/s 足够冷数据）；
  * 变更文件进易失层、未变更文件读硬盘、空闲仅回写差异 → 交给 .ram_build_hotfiles.py；
  * 内存盘与显存盘作为统一池，按历史水位自学习初始容量并运行中缩容/借调，
    避免「已用几十 MiB 却长期占用数百 MiB 真实内存」推高 swap；
  * 真实磁盘写热点（按目录/进程写量排名）驱动调度优先级，而非机械白名单。

所有决策函数均为纯函数（依赖注入），便于逐实例回归；默认 dry-run，
自动缩容需同时满足静默、无借调、低 swap、冷却期与容量安全门控。
"""

import argparse
import importlib.util
import json
import math
import os
import time

ENGINE = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # 兼容外部覆盖

# 自学习容量
MIN_SAMPLES = 24               # 少于该样本数不缩容
SAFETY_P90 = 1.35              # p90 安全系数
SAFETY_PEAK = 1.15             # peak 安全系数
VOLUME_STEP_MIB = 8            # 容量步进
MIN_VOLUME_MIB = 8             # 卷最小容量
SHRINK_TRIGGER_RATIO = 1.40    # 当前容量 >= 目标 × 该值才触发缩容
SHRINK_RESERVE_MIB = 8.0       # 缩容后至少保留的可用余量
SHRINK_COOLDOWN_SEC = 1800.0   # 同卷缩容冷却
QUIET_AGE_SEC = 300.0          # 卷内最近写入静默时长
# 自适应收缩：低利用卷不等待 300s 静默（活跃写入 1 个文件也会刷新 mtime），
# 以「历史学习低水位 + 当前无进程句柄」为准；仍保留 lsof 忙卷硬门控与冷却，防抖动。
ADAPT_MIN_SAMPLES = 6          # 学习样本达到该值即可按历史水位收缩
ADAPT_RESERVE_MIB = 4.0        # 收缩后至少余量（小卷可缩到 8MiB，避免 16MiB 空占）
ADAPT_LOW_RATIO = 0.35         # 低利用阈值
ADAPT_LOW_QUIET_SEC = 45.0     # 低利用卷的短静默门限（仅用于无历史样本时）
ADAPT_TRIGGER_RATIO = 1.30     # 当前 >= 目标 * 该值触发收缩
ADAPT_HARD_LOW_RATIO = 0.15    # 极低利用 + 历史低水位：无活跃句柄即可缩
ADAPT_HARD_LOW_SIZE_MIB = 32.0 # 仅当卷容量 >= 该值才用极低利用快速收缩
ADAPT_BUSY_COOLDOWN_SEC = float(os.environ.get("WB_RAM_POOL_BUSY_COOLDOWN", "300"))

# 统一水位线
VRAM_HIGH_RATIO = 0.85         # 显存高位：暂停批量迁入，防 NFS 慢 RPC 转圈
VRAM_LOW_RATIO = 0.60          # 显存低位：可承接内存盘冷数据
RAM_HIGH_RATIO = 0.80          # 内存盘高位：优先从显存借位或缩容
SWAP_TIGHT_MIB = 256.0         # swap 收紧阈值
SWAP_CRITICAL_MIB = 512.0      # swap 危险阈值：冻结内存盘增长
MEM_LOW_MIB = 1024.0           # 物理可用内存低位

# 热点分类（结构关键字，非软件名/账户名）
BUILD_PARTS = ("target", "debug", "release", "build", "incremental", "dist",
               "obj", "out", "deriveddata", ".build", "node_modules/.cache")
CACHE_PARTS = ("caches", "cache", "httpcache", "gpuCache", "Code Cache")
LOG_PARTS = ("logs", "log", "diagnostics")


_MOD_CACHE = {}


def _load_mod(name, filename):
    """按源码 mtime/size 缓存动态模块：守护每分钟调用不得重复 exec 大模块（避免堆碎片与 CPU）。"""
    import importlib.util
    p = os.path.join(ENGINE, filename)
    try:
        st = os.stat(p)
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        sig = None
    ent = _MOD_CACHE.get(name)
    if sig is not None and ent and ent[0] == p and ent[1] == sig:
        return ent[2]
    spec = importlib.util.spec_from_file_location(name, p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    if sig is not None:
        _MOD_CACHE[name] = (p, sig, mod)
    return mod


def _read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError, TypeError):
        return default


def _write_json(path, obj):
    """小 JSON 原子写，优先落在内存卷；不创建多余目录。"""
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, sort_keys=True)
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def _round_up_step(v, step=VOLUME_STEP_MIB):
    return int(math.ceil(max(0.0, float(v)) / step) * step)


def state_dir():
    """运行状态目录：优先环境变量，其次分区索引所在目录。"""
    env = os.environ.get("WB_RAM_STATE_DIR")
    if env:
        return env
    try:
        pm = _load_mod("wb_up_pm", ".ram_partitions.py")
        return os.path.dirname(os.path.abspath(pm.index_path()))
    except Exception:
        return os.path.expanduser("~/Library/Application Support/RAMCacheManager")


def state_path():
    return os.path.join(state_dir(), "ram_unified_pool.json")


# ---------------------------------------------------------------- 自学习容量

def target_size_mib(learned, current_mib, used_mib=0.0, min_mib=MIN_VOLUME_MIB,
                    step=VOLUME_STEP_MIB, reserve_mib=SHRINK_RESERVE_MIB):
    """由历史水位 p90/peak 自学习目标容量；样本不足返回当前容量，只缩不扩。

    独立判定每个卷：目标 = max(min_mib, used+reserve, p90×1.35, peak×1.15) 向上取整，
    且不超过当前容量，避免「向系统索取更多真实内存」。
    """
    cur = float(current_mib)
    if not isinstance(learned, dict) or int(learned.get("samples") or 0) < MIN_SAMPLES:
        return cur
    try:
        p90 = max(0.0, float(learned.get("p90") or 0.0))
        peak = max(0.0, float(learned.get("peak") or 0.0))
    except (TypeError, ValueError):
        return cur
    base = max(p90 * SAFETY_P90, peak * SAFETY_PEAK, 2.0)
    floor = max(float(min_mib), float(used_mib) + float(reserve_mib))
    return min(cur, float(_round_up_step(max(base, floor), step)))


def is_slice_key(key):
    """slice 小卷键（s_<logical>_<n>）由其逻辑卷统一调度，不参与独立卷缩容。"""
    k = str(key or "")
    if ":" in k:
        k = k.split(":", 1)[-1]
    if not k.startswith("s_") or "__" in k:
        return False
    parts = k.rsplit("_", 1)
    return len(parts) == 2 and parts[1].isdigit()


_LSOF_MOD_CACHE = []


def load_lsof_module():
    p = os.path.join(ENGINE, ".ram_lsof.py")
    try:
        st = os.stat(p)
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        sig = None
    if _LSOF_MOD_CACHE and sig is not None and _LSOF_MOD_CACHE[0] == sig:
        return _LSOF_MOD_CACHE[1]
    spec = importlib.util.spec_from_file_location("wb_up_lsof", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    if sig is not None:
        _LSOF_MOD_CACHE[:] = [sig, mod]
    return mod


def volume_open_files(mount, timeout=6, snap=None):
    """只读检测卷上是否存在打开的文件句柄；-1 表示检测失败（保守视为忙）。

    优先复用共享 lsof 快照（一次全量采集供多卷/多守护复用），失败回退直接调用。
    """
    import subprocess
    if not mount or not os.path.isdir(mount):
        return -1
    try:
        lf = load_lsof_module()
        cnt = lf.count_under(mount, snap=snap)
        if cnt >= 0:
            return cnt
    except Exception:
        pass
    try:
        r = subprocess.run(["/usr/sbin/lsof", "-n", "-P", mount],
                           capture_output=True, text=True, timeout=timeout)
        return max(0, len(r.stdout.splitlines()) - 1)
    except Exception:
        return -1


def adaptive_shrink_candidates(vols, learned, borrows=None, now=None, last_shrink=None,
                               swap_used_mib=0.0, quiet_age_sec=ADAPT_LOW_QUIET_SEC,
                               volume_busy=None, last_busy=None):
    """智能自适应收缩：历史低水位 + 实际占用 + 极低利用快速收缩。

    与旧 shrink_candidates 的区别：
      * 收缩目标按 min(当前, max(p90*1.35, peak*1.15, used+4)) 计算，小卷可缩到 8MiB；
      * 当历史样本显示持续低水位（>=6 样本且 p90*1.35 <= cur/2）且当前占用 <=35%，
        不再因 1 个活跃文件刷新 mtime 而永久挡住收缩（仍有 lsof 句柄门控）；
      * 极低利用（<=15%、容量 >=32MiB）无历史样本时，静默 45s 即可收缩。
    """
    now = time.time() if now is None else now
    borrows = borrows or {}
    last_shrink = last_shrink or {}
    # swap 高压只约束「增长/新建卷」（见 unified_watermark.block_ram_growth），
    # 缩容是释放真实内存、缓解 swap 的正向动作，绝不能被历史 swap 存量反向冻结。
    active_borrow_keys = set()
    for entry in borrows.values():
        if isinstance(entry, dict):
            for k in ("owner", "donor"):
                if entry.get(k):
                    active_borrow_keys.add(str(entry[k]))
    out = []
    for v in vols:
        key = str(v.get("key") or v.get("short") or "")
        short = str(v.get("short") or key)
        if not key or v.get("eligible") is False or v.get("kind") in ("volatile", "webcache"):
            continue
        if short in ("browser", "shared", "volatile") or short.startswith("s_browser_"):
            continue
        if is_slice_key(key) or is_slice_key(short):
            continue
        if "__resize" in key or key in active_borrow_keys or short in active_borrow_keys:
            continue
        if volume_busy is not None and volume_busy.get(key, volume_busy.get(short, False)):
            continue
        if last_busy and (now - float(last_busy.get(key) or 0)) < ADAPT_BUSY_COOLDOWN_SEC:
            continue
        if last_shrink.get(key) and now - float(last_shrink.get(key) or 0) < SHRINK_COOLDOWN_SEC:
            continue
        cur = float(v.get("size_mib") or 0.0)
        used = float(v.get("used_mib") or 0.0)
        if cur <= 8.0 or cur <= 0:
            continue
        age = float(v.get("quiet_age_sec", quiet_age_sec))
        rec = (learned or {}).get(key) or {}
        samples = int(rec.get("samples") or 0)
        try:
            p90 = max(0.0, float(rec.get("p90") or 0.0))
            peak = max(0.0, float(rec.get("peak") or 0.0))
        except (TypeError, ValueError):
            p90 = peak = 0.0
        base = max(used + ADAPT_RESERVE_MIB, 2.0)
        if samples >= ADAPT_MIN_SAMPLES:
            base = max(base, p90 * SAFETY_P90, peak * SAFETY_PEAK)
        target = min(cur, float(max(8.0, _round_up_step(base))))
        if cur < target * ADAPT_TRIGGER_RATIO or cur - target < 4.0:
            continue
        low_ratio = used / cur if cur > 0 else 1.0
        history_low = (samples >= ADAPT_MIN_SAMPLES and p90 * SAFETY_P90 <= cur * 0.5
                       and low_ratio <= ADAPT_LOW_RATIO)
        hard_low = (cur >= ADAPT_HARD_LOW_SIZE_MIB and low_ratio <= ADAPT_HARD_LOW_RATIO)
        if history_low:
            # 历史持续低水位 + 无打开句柄（run_once 的 lsof 门控）即可收缩，不受单文件 mtime 干扰
            pass
        elif age < quiet_age_sec:
            # 无历史样本的极低利用卷仍需短静默窗口（默认 45s）再缩，防写入瞬间换卷
            continue
        out.append({
            "key": key, "short": short, "mount": v.get("mount") or "",
            "current_mib": round(cur, 1), "target_mib": round(target, 1),
            "used_mib": round(used, 2), "p90_mib": rec.get("p90"),
            "peak_mib": rec.get("peak"), "samples": samples,
            "reason": "自适应收缩（用 %.1f/%.1f MiB，p90 %.1f MiB，%d 样本）" % (
                used, cur, p90, samples),
        })
    return out


def shrink_candidates(vols, learned, borrows=None, now=None, last_shrink=None,
                      swap_used_mib=0.0, quiet_age_sec=QUIET_AGE_SEC, volume_busy=None):
    """逐卷判定可安全缩容的列表；任一门控不满足即跳过该卷。"""
    now = time.time() if now is None else now
    borrows = borrows or {}
    last_shrink = last_shrink or {}
    # 同 adaptive_shrink_candidates：swap 高压不阻断缩容，仅由 unified_watermark 约束增长
    active_borrow_keys = set()
    for entry in borrows.values():
        if isinstance(entry, dict):
            for k in ("owner", "donor"):
                if entry.get(k):
                    active_borrow_keys.add(str(entry[k]))
    out = []
    for v in vols:
        key = str(v.get("key") or v.get("short") or "")
        short = str(v.get("short") or key)
        if not key or v.get("eligible") is False or v.get("kind") == "volatile":
            continue
        if is_slice_key(key) or is_slice_key(short):
            continue
        if "__resize" in key or key in active_borrow_keys or short in active_borrow_keys:
            continue
        if volume_busy is not None and volume_busy.get(key, volume_busy.get(short, False)):
            continue
        last = float(last_shrink.get(key, 0) or 0)
        if last and now - last < SHRINK_COOLDOWN_SEC:
            continue
        cur = float(v.get("size_mib") or 0.0)
        used = float(v.get("used_mib") or 0.0)
        if cur <= 0:
            continue
        rec = (learned or {}).get(key) or {}
        age = float(v.get("quiet_age_sec", quiet_age_sec))
        if int(rec.get("samples") or 0) < MIN_SAMPLES:
            # 样本不足兜底：策略切换/文件级差异化后卷可能长期极低利用，
            # 不能因「学习未满」一直空占几百 MiB 真实内存并推高 swap。
            if cur >= 128.0 and cur > 0 and used / cur < 0.25 and age >= quiet_age_sec:
                target = min(cur, float(_round_up_step(max(MIN_VOLUME_MIB,
                                                           used * 1.5 + 32.0), 64)))
                if target < cur / SHRINK_TRIGGER_RATIO:
                    out.append({
                        "key": key, "short": short, "mount": v.get("mount") or "",
                        "current_mib": round(cur, 1), "target_mib": round(target, 1),
                        "used_mib": round(used, 2), "p90_mib": rec.get("p90"),
                        "peak_mib": rec.get("peak"), "samples": rec.get("samples"),
                        "reason": "低利用即时缩容（当前 %.1f/%.1f MiB，静默 %.0fs）" % (used, cur, age),
                    })
            continue
        target = target_size_mib(rec, cur, used_mib=used)
        if target >= cur / SHRINK_TRIGGER_RATIO:
            continue
        if age < quiet_age_sec:
            continue
        out.append({
            "key": key, "short": short, "mount": v.get("mount") or "",
            "current_mib": round(cur, 1), "target_mib": round(target, 1),
            "used_mib": round(used, 2), "p90_mib": rec.get("p90"),
            "peak_mib": rec.get("peak"), "samples": rec.get("samples"),
            "reason": "历史水位 %.1fMiB(p90)/%.1fMiB(peak)，当前分配 %.1fMiB，静默 %.0fs"
                      % (float(rec.get("p90") or 0), float(rec.get("peak") or 0), cur, age),
        })
    return out


# ---------------------------------------------------------------- 统一水位线

def unified_watermark(vols, vram_used_mib, vram_quota_mib, swap_used_mib=0.0,
                      mem_avail_mib=0.0, swap_active=None):
    """内存盘 + 显存盘统一水位线决策，返回可审计的动作门控。"""
    size = sum(max(0.0, float(v.get("size_mib") or 0)) for v in vols)
    used = sum(max(0.0, float(v.get("used_mib") or 0)) for v in vols)
    ram_ratio = used / size if size > 0 else 0.0
    quota = max(0.0, float(vram_quota_mib or 0))
    vram_ratio = max(0.0, float(vram_used_mib or 0)) / quota if quota > 0 else 0.0
    swap = max(0.0, float(swap_used_mib or 0))
    mem = max(0.0, float(mem_avail_mib or 0))
    high = vram_ratio >= VRAM_HIGH_RATIO
    # 增长门控：swap 只认活跃换页（swap_active 由 memguard 速率口径给出）；未提供时退回存量阈值（兼容旧调用/测试）
    swap_block = (swap >= SWAP_CRITICAL_MIB) if swap_active is None else bool(swap_active)
    return {
        "ram_used_mib": round(used, 1), "ram_size_mib": round(size, 1),
        "ram_ratio": round(ram_ratio, 3),
        "vram_used_mib": round(float(vram_used_mib or 0), 1),
        "vram_quota_mib": round(quota, 1), "vram_ratio": round(vram_ratio, 3),
        "swap_used_mib": round(swap, 1), "mem_avail_mib": round(mem, 1),
        "pause_vram_intake": high,
        "allow_vram_intake": not high,
        "prefer_ram_for_small_hot": True,
        "prefer_vram_for_large_cold": True,
        "shrink_ram_first": swap >= SWAP_TIGHT_MIB or ram_ratio >= RAM_HIGH_RATIO,
        "offload_ram_to_vram": ram_ratio >= RAM_HIGH_RATIO and vram_ratio <= VRAM_LOW_RATIO,
        "block_ram_growth": swap_block or (mem > 0 and mem < MEM_LOW_MIB),
        "swap_active": None if swap_active is None else bool(swap_active),
    }


# ---------------------------------------------------------------- 写热点驱动

def classify_hotspot(path):
    """按路径结构分类热点（0 硬编码软件名/账户名）。"""
    low = str(path or "").replace("\\", "/").lower()
    if any(part in low for part in BUILD_PARTS):
        return "build"
    if any(part in low for part in LOG_PARTS):
        return "logs"
    if any(part in low for part in CACHE_PARTS):
        return "cache"
    return "other"


def write_hotspots(io_stats=None, proc_io=None, day=None, limit=10):
    """从真实写统计中提取写入量最大的目录与进程，供智能调度消费。"""
    io_stats = io_stats or {}
    proc_io = proc_io or {}
    if day is None:
        day = time.strftime("%Y-%m-%d")
    days = io_stats.get("days") if isinstance(io_stats, dict) else None
    rows = (days or {}).get(day, {}) if isinstance(days, dict) else {}
    dirs = []
    if isinstance(rows, dict):
        for k, v in rows.items():
            w = float((v or {}).get("w", 0)) if isinstance(v, dict) else 0.0
            if w <= 0:
                continue
            dirs.append({"key": str(k), "write_mib": round(w / 1048576.0, 2),
                         "class": classify_hotspot(k),
                         "absolute": str(k).startswith("/")})
    dirs.sort(key=lambda x: -x["write_mib"])
    procs = []
    pdays = proc_io.get("days") if isinstance(proc_io, dict) else None
    prow = (pdays or {}).get(day, {}) if isinstance(pdays, dict) else {}
    if isinstance(prow, dict):
        for k, v in prow.items():
            w = float(v[1]) if isinstance(v, (list, tuple)) and len(v) > 1 else 0.0
            if w <= 0:
                continue
            procs.append({"proc": str(k), "write_mib": round(w / 1048576.0, 2)})
    procs.sort(key=lambda x: -x["write_mib"])
    by_class = {}
    for d in dirs:
        c = d["class"]
        by_class[c] = round(by_class.get(c, 0.0) + d["write_mib"], 2)
    return {"day": day, "dirs": dirs[:limit], "procs": procs[:limit], "by_class": by_class}


def _on_ram_vol(path, vols=None):
    p = os.path.realpath(path or "")
    for v in (vols if vols is not None else _ram_volumes()):
        m = os.path.realpath(v.get("mount") or "")
        if m and (p == m or p.startswith(m + os.sep)):
            return True
    return False


def resolve_hotspot_paths(hotspots, idx=None, social_map=None, base=None, vols=None):
    """把写热点短键解析为真实路径（通用按索引/映射，不写死程序名或账户名）。"""
    base = base or state_dir()
    idx = idx if idx is not None else (_read_json(os.path.join(base, "partition_index.json"), {}) or {})
    social_map = social_map if social_map is not None else (
        _read_json(os.path.join(base, "social_vram_map.json"), {}) or {})
    targets = idx.get("targets") or {}
    out = []
    for d in (hotspots or {}).get("dirs", []):
        k = str(d.get("key") or "")
        p = None
        if k.startswith("/"):
            p = k
        elif k.startswith("app:"):
            rec = targets.get(k[4:])
            if isinstance(rec, dict):
                p = rec.get("src") or rec.get("dest")
        elif k.startswith("social:"):
            parts = k.split(":", 2)
            rkey = parts[1] if len(parts) > 1 else ""
            rel = parts[2] if len(parts) > 2 else ""
            for src, rec in (social_map or {}).items():
                if isinstance(rec, dict) and rec.get("rkey") == rkey \
                        and (not rel or str(rec.get("rel") or "").endswith(rel)):
                    p = src
                    break
        if p and os.path.isabs(p):
            extra = None
            if k.startswith("app:"):
                rec = targets.get(k[4:])
                if isinstance(rec, dict):
                    extra = rec.get("dest")
            on_ram = _on_ram_vol(p, vols) or (isinstance(extra, str)
                                              and _on_ram_vol(extra, vols))
            out.append({"key": k, "path": p, "write_mib": d.get("write_mib"),
                        "class": classify_hotspot(p), "on_ram": on_ram})
    return out


def hot_roots_for_build(hotspots, extra_roots=None, resolved=None):
    """把写热点中的构建目录转成文件差异化调度的扫描根（通用路径）。"""
    out = []
    for r in (extra_roots or []):
        if isinstance(r, str) and r.startswith("/") and r not in out:
            out.append(r)
    for d in (resolved or []):
        p = d.get("path") or ""
        if d.get("class") == "build" and p.startswith("/") and p not in out:
            out.append(p)
    if not resolved:
        for d in (hotspots or {}).get("dirs", []):
            p = d.get("key") or ""
            if d.get("absolute") and d.get("class") == "build" and p not in out:
                out.append(p)
    return out


# ---------------------------------------------------------------- 统一编排

def _vol_key(mount):
    """把挂载点映射到协调器学习键（共享卷 / 分区卷），不写死软件名。"""
    name = os.path.basename(os.path.realpath(mount))
    if name == "RAMcache":
        return "shared", "shared"
    if "WBVolatileLogs" in mount:
        return "volatile", "volatile"
    return "part:" + name, name


def _ram_volumes():
    """逐卷枚举内存盘并计算静默时长，供缩容门控。"""
    import shutil
    out = []
    try:
        tier = _load_mod("wb_up_tier", ".ram_vram_tier.py")
        for mount, _avail in tier._ram_volumes():
            try:
                du = shutil.disk_usage(mount)
                total, used, free = du.total / 1048576.0, du.used / 1048576.0, du.free / 1048576.0
            except OSError:
                total = used = free = 0.0
            stamps = [os.path.getmtime(mount)]
            try:
                for dp, _dn, fn in os.walk(mount, followlinks=False):
                    for n in fn[:20]:
                        p = os.path.join(dp, n)
                        if not os.path.islink(p):
                            stamps.append(os.path.getmtime(p))
                        if len(stamps) >= 81:
                            break
                    if len(stamps) >= 81:
                        break
            except OSError:
                pass
            age = max(0.0, time.time() - max(stamps))
            key, short = _vol_key(mount)
            out.append({"key": key, "short": short, "mount": mount,
                        "size_mib": round(total, 1), "used_mib": round(used, 2),
                        "free_mib": round(free, 2), "quiet_age_sec": age,
                        "eligible": short != "volatile"})
    except Exception:
        pass
    return out


def _runtime_report_path(base=None):
    """运行报告路径：优先 hot_io RAM 卷（避免写实盘/占用 96MiB 易失卷），否则 logs/。"""
    base = base or state_dir()
    hot = os.path.join(base, "Partitions", "hot_io")
    try:
        if os.path.isdir(hot) and os.path.ismount(hot):
            return os.path.join(hot, "ram_unified_pool.json")
    except OSError:
        pass
    return os.path.join(base, "logs", "ram_unified_pool.json")


def run_once(apply=False, state_dir_override=None, now=None):
    """一轮统一池编排：读学习/热点/显存/swap → 决策 → 门控内执行缩容 → 落审计状态。"""
    now = time.time() if now is None else now
    base = state_dir_override or state_dir()
    coord = _read_json(os.path.join(base, "日志", "ram_coordinator.json"), {}) or {}
    vram = _read_json(os.path.join(base, "vramfs_status.json"), {}) or {}
    io_stats = _read_json(os.path.join(base, "日志", "ram_io_stats.json"), {}) or {}
    proc_io = _read_json(os.path.join(base, "logs", "proc_io_daily.json"), {}) or {}
    state = _read_json(state_path(), {}) or {}
    try:
        tier = _load_mod("wb_up_tier", ".ram_vram_tier.py")
        swap_used = tier.swap_used_mib()
        mem_avail = tier.mem_avail_mib()
    except Exception:
        swap_used = mem_avail = 0.0

    vols = _ram_volumes()
    learned = coord.get("learned") or {}
    borrows = coord.get("borrows") or {}
    last_shrink = state.get("last_shrink") or {}
    last_busy = state.get("last_busy") or {}
    # 浏览器内核缓存卷/共享卷（Chrome 脚本管理）不参与统一池换卷缩容；
    # 其余卷按历史学习水位 + 实际占用 + 句柄门控自适应收缩
    cand_vols = [v for v in vols if v.get("short") not in ("browser", "shared", "volatile")
                 and not str(v.get("short") or "").startswith("s_browser_")
                 and not is_slice_key(v.get("key")) and not is_slice_key(v.get("short"))]
    pre_plans = adaptive_shrink_candidates(
        cand_vols, learned, borrows=borrows, now=now,
        last_shrink=last_shrink, swap_used_mib=swap_used,
        last_busy=last_busy)
    # 换卷/迁移前必须确认无进程持有该卷文件句柄；整轮只采集一次共享 lsof 快照
    try:
        _lf = load_lsof_module()
        lsof_snap = _lf.snapshot(now=now)
    except Exception:
        lsof_snap = None
    if apply:
        # 释放系统索引进程持有的陈旧句柄（文件已迁走/不存在），避免 mds/CoreSpotlight 长期 pin 住内存卷
        try:
            pm0 = _load_mod("wb_up_pm", ".ram_partitions.py")
            if hasattr(pm0, "reap_stale_indexer_handles"):
                pm0.reap_stale_indexer_handles()
        except Exception:
            pass
    busy_volumes = {}
    plans = []
    for p in pre_plans:
        n = volume_open_files(p.get("mount"), snap=lsof_snap)
        if n == 0:
            plans.append(p)
        else:
            busy_volumes[p["key"]] = n
            # 忙卷只记录忙退避，不能刷新 last_shrink 冷却（否则一直忙会永久推迟收缩）
            last_busy[p["key"]] = now
    try:
        swap_active = bool(tier.swap_pressure())
    except Exception:
        swap_active = None
    wm = unified_watermark(vols, vram.get("used_mib", 0), vram.get("quota_mib", 0),
                           swap_used, mem_avail, swap_active=swap_active)
    hot = write_hotspots(io_stats, proc_io)
    resolved = resolve_hotspot_paths(hot, base=base, vols=vols)
    wm["hot_build_roots"] = hot_roots_for_build(hot, resolved=resolved)
    wm["physical_write_targets"] = [d["path"] for d in resolved
                                    if d["class"] in ("build", "cache", "logs") and not d["on_ram"]][:8]
    wm["top_write_dirs"] = [d["key"] for d in hot["dirs"][:5]]
    wm["top_write_procs"] = [p["proc"] for p in hot["procs"][:5]]

    executed = []
    slice_actions = []
    slice_state = state.get("slice_state") if isinstance(state.get("slice_state"), dict) else {}
    if apply:
        # 卡顿防护：统一池不再做运行中整卷复制+卸载换卷（pm.resize_volume）；
        # 唯一执行器是小卷池：增长=新增 slice，收缩=迁空 slice/拆分 base，按小步增量执行。
        # RAM 高位 + 显存低位：把 RAM 层冷缓存迁往显存（释放真实内存、利用空闲显存）
        if wm.get("offload_ram_to_vram"):
            try:
                orep = tier.offload_ram_to_vram(now=now)
                if orep.get("moved"):
                    executed.append({"action": "offload_ram_to_vram", "moved": orep["moved"]})
            except Exception as e:
                executed.append({"ok": False, "error": "offload_ram_to_vram: %r" % (e,)})
        try:
            load_avg = float(os.getloadavg()[0])
        except Exception:
            load_avg = 0.0
        try:
            max_load = float(os.environ.get(
                "WB_RAM_POOL_RESIZE_MAX_LOAD",
                str(max(4.0, int(os.cpu_count() or 4) * 1.5))))
        except ValueError:
            max_load = max(4.0, int(os.cpu_count() or 4) * 1.5)
        if load_avg < max_load:
            try:
                sp = _load_mod("wb_up_slice", ".ram_slice_pool.py")
                idx = _read_json(os.path.join(base, "partition_index.json"), {}) or {}
                if idx.get("volumes"):
                    srep = sp.reconcile(idx, learned=learned, apply=True, now=now,
                                        state=slice_state, split=True)
                    slice_actions = srep.get("actions") or []
                    if srep.get("last_action"):
                        slice_state.update(srep["last_action"])
                    if slice_actions:
                        # 合并而非覆盖：slice 冷却记录同时映射逻辑卷学习键（part:<lv>），
                        # 避免 adaptive_shrink_candidates 的冷却门控因键名不一致被绕过
                        _la = srep.get("last_action") or {}
                        if isinstance(_la, dict):
                            for _k, _v in _la.items():
                                keys = [str(_k)]
                                if not str(_k).startswith("part:") and not str(_k).startswith("social:"):
                                    keys.append("part:" + str(_k))
                                for _kk in keys:
                                    try:
                                        last_shrink[_kk] = max(float(last_shrink.get(_kk) or 0), float(_v))
                                    except (TypeError, ValueError):
                                        continue
            except Exception as e:
                executed.append({"ok": False, "error": "slice_pool: %r" % (e,)})

    out = {"ts": now, "watermark": wm, "shrink_plans": plans,
           "busy_volumes": busy_volumes, "last_shrink": last_shrink, "last_busy": last_busy,
           "executed": executed, "slice_actions": slice_actions,
           "hotspots": hot, "resolved_hotspots": resolved}
    _write_json(_runtime_report_path(base), out)
    # 冷却/切片状态必须落盘：否则每轮都是空 state，冷却门控形同虚设、slice 会被反复创建。
    _write_json(state_path(), {"ts": now, "last_shrink": last_shrink,
                               "last_busy": last_busy, "slice_state": slice_state})
    return out


def main():
    g = argparse.ArgumentParser()
    g.add_argument("--apply", action="store_true", help="允许在门控内执行缩容换卷")
    g.add_argument("--dry-run", action="store_true", help="仅输出决策（默认）")
    a = g.parse_args()
    rep = run_once(apply=bool(a.apply) and not a.dry_run)
    brief = {"watermark": rep["watermark"],
             "shrink_plans": rep["shrink_plans"],
             "executed": rep["executed"],
             "top_write_dirs": rep["hotspots"]["dirs"][:5]}
    print(json.dumps(brief, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    main()
