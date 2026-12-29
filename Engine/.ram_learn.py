#!/usr/bin/env python3
"""自学习缓存分层 + 真实物理内存退避（macOS 共享内存盘 / 容器内独立卷通用）。

原理（零内核扩展、零额外守护）：
  1) 两次快照（默认 60s）对比 mtime/atime/size：
       - 新增或 mtime 变化 -> 写入事件（write）
       - mtime 未变但 atime 增长 -> 读取事件（read）
     atime 依赖卷未使用 noatime；容器内卷已改为默认 atime（RAM 卷无物理盘写入）。
  2) 按路径/扩展名特征把文件归入 4 类，EWMA 平滑后给出决策：
       - read_static : 频繁读、几乎不写（头像/表情/本地化资源）-> 下沉真实磁盘，
                       原路径替换为相对 symlink，后续该类新文件继续自动下沉（冷却 24h）
       - write_media : 频繁写的聊天图片/视频 -> 触发共享卷扩容学习，回写保留，不自动删
       - write_cache : 频繁写的可再生缓存 -> 触发扩容学习 + 按 TTL/高水位定期删除
       - protected   : 登录态/数据库/记录 -> 只观测，永不删、永不下沉
  3) 物理内存退避：统一汇总所有内存卷（共享卷 + 5 个容器内卷），按
     available(free+inactive)、pressure level、swap 占用计算总预算与共享卷上限。
     测量失败一律 fail-safe（budget=0，禁止扩容）。

子命令：
  --run       执行一次观测+决策+动作，写 state（守护周期调用）
  --plan      只读计算，不写 state、不做任何文件动作
  --status    输出当前学习 state
  --backoff   仅输出当前物理内存退避决策
  --reset     清除学习 state 与快照（保留已下沉磁盘文件，可用对应 rollback 还原）

环境变量（便于测试/调参）：
  WB_RAM_LEARN_STATE / WB_RAM_LEARN_SNAP / WB_RAM_LEARN_WINDOW
  WB_RAM_LEARN_MEM_JSON / WB_RAM_LEARN_VOLUMES_JSON / WB_RAM_LEARN_DISABLE_ACTION
"""
import argparse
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
HOME = os.path.expanduser("~")
RAM_HOME = os.environ.get("WB_RAM_HOME", os.path.join(HOME, "Library", "Application Support", "RAMCacheManager"))
MNT = os.environ.get("WB_RAM_MNT", "/Volumes/RAMcache")
STATE = os.environ.get("WB_RAM_LEARN_STATE",
                       os.path.join(RAM_HOME, "日志", "ram_learn.state"))
SNAP = os.environ.get("WB_RAM_LEARN_SNAP",
                      os.path.join(RAM_HOME, "日志", "ram_learn.snap.json"))
LOG = os.environ.get("WB_RAM_LEARN_LOG",
                     os.path.join(RAM_HOME, "日志", "ram_learn.log"))
# 自身运行日志上限（落物理盘，仅保留完整尾部行，避免长期单调增长）
SELF_LOG_MAX_BYTES = int(os.environ.get("WB_RAM_SELF_LOG_MAX_BYTES", str(8 * 1024 * 1024)))
SELF_LOG_KEEP_BYTES = int(os.environ.get("WB_RAM_SELF_LOG_KEEP_BYTES", str(4 * 1024 * 1024)))
DISK_ROOT = os.environ.get("WB_RAM_LEARN_DISK_ROOT",
                           os.path.join(RAM_HOME, "内存盘下沉"))
WINDOW_SEC = int(os.environ.get("WB_RAM_LEARN_WINDOW", "60"))
EWMA_ALPHA = 0.35
MIN_SAMPLES = 3
READ_MIN = 2.0
WRITE_MIN = 2.0
WRITE_BYTES_MIN = 256 * 1024
WRITE_MAX_FOR_READ = 0.5
MAX_SCAN_FILES = 12000

# 物理内存退避参数（按物理内存比例自适应；实际占用为硬约束，容量只限制扩容空间）
PHYS_CAP_PCT = 16
PHYS_CAP_MAX_MIB = 3072
SAFETY_FLOOR_MIB = 1024
AVAIL_FACTOR = 0.5
CAUTION_AVAIL_PCT = 25
CAUTION_AVAIL_MIN_MIB = 2048
PRESSURE_AVAIL_PCT = 12
PRESSURE_AVAIL_MIN_MIB = 1536
CRITICAL_AVAIL_PCT = 6
CRITICAL_AVAIL_MIN_MIB = 768
SWAP_WARN_PCT = 10
SWAP_WARN_MIN_MIB = 1024
SWAP_PENALTY = 0.7
LEARN_BOOST_MAX_MIB = 256
DISK_ONLY_COOLDOWN = int(os.environ.get("WB_RAM_LEARN_COOLDOWN", "86400"))
EVICT_TTL_HOURS = 24
PRESSURE_TTL_HOURS = 1
DISK_FREE_RESERVE_MIB = 128
STATE_MIN_WRITE_INTERVAL = 1800  # 无决策变化时刻意降低状态写盘频率（~774KB/次，30 分钟兜底）
HYST_RELAX_SAMPLES = 3          # 退避放宽（更宽松级别）需连续 3 轮确认，收紧立即生效
HOT_READ_MAX = 3000             # 每 scope 记录的读热文件上限
SIZE_MIN_MIB = 64               # 右调最小卷容量
SIZE_STEP_MIB = 32
SIZE_HEADROOM_PCT = 35
SIZE_HEADROOM_MIN_MIB = 32
EVICT_MIN_AGE_SEC = 600           # 任何清理都不得删除 10 分钟内仍在写的缓存

# 空间-时间占用规律学习与配额（每轮 60s 采样：滑动窗口 + 小时 EWMA）
QUOTA_RECENT_MAX = 48
QUOTA_MIN_SAMPLES = 6
QUOTA_STABLE_SECS = 300
QUOTA_STABLE_BAND_PCT = 20
QUOTA_STABLE_BAND_MIN_MIB = 16
QUOTA_SHRINK_RATIO = 0.70
QUOTA_SHRINK_STREAK = 3
QUOTA_GROW_RATIO = 0.85
QUOTA_HISTORY_TTL = 7 * 86400
SHARED_STEP_MIB = 128
SHARED_MIN_MIB = 128
PROFILE_CACHE_SUBDIRS = (
    "Cache", "Code Cache", "GPUCache", "DawnCache", "DawnGraphiteCache",
    "DawnWebGPUCache", "GrShaderCache", "ShaderCache",
)

# 文件级智能中转学习：只读热文件下沉磁盘；高频写入又删除的类型固定内存盘
FILE_HEAT_MAX = 4000            # 每 scope 跟踪的文件热度上限
FILE_READ_MIN = 2               # 至少 2 个采样周期读到
FILE_WRITE_MAX_FOR_READ = 1     # 写入次数 <= 1 视为“很少写”
FILE_DEMOTE_MIN_BYTES = 64 * 1024
FILE_DEMOTE_MIN_AGE_SEC = 600   # 10 分钟内新写的文件不下沉
FILE_HEAT_TTL = 7 * 86400
CHURN_WRITE_MIN = 1.0           # 目录写事件 EWMA 阈值
CHURN_DELETE_MIN = 0.5          # 目录删除事件 EWMA 阈值
CHURN_MIN_SAMPLES = 2
CHURN_TTL = 7 * 86400
# 读聚合：经常读取的目录整体搬到真实磁盘，原目录保留 symlink（由内核转发读取）
FILE_AGG_MIN_BYTES = 64 * 1024
FILE_AGG_TTL = 30 * 86400

# 守护常驻内存快照：避免每 60s 把 ~1MB 快照写回物理盘
_LAST_SNAP = None
_LAST_STATE_DUMP = 0.0
_LAST_DUMP_SIG = ""

READ_BIAS_SUBSTR = (
    "avatar", "avator", "head_image", "headimage", "head_img", "emoji", "emoticon",
    "profile", "icon", "resource", "skin", "theme", "locale", "httpresource",
    "weappicon", "opensdk", "sticker", "badge", "logo",
)
# QQ 内置表情系统资源（BaseEmojiSyastems/EmojiSystermResource）：应用自带只读资源，可下沉磁盘
STATIC_RESOURCE_SUBSTR = ("baseemojisyastems", "emojisystemresource")
# QQ 收到的新表情（emoji-recv）属于高频写入的聊天缓存，固定内存盘，不下沉
EMOJI_RECV_SUBSTR = ("emoji-recv", "emoji_recv")
MEDIA_SUBSTR = (
    "msg/attach", "msg/video", "nt_data/pic", "nt_data/video", "nt_data/emoji",
    "nt_data/avatar", "image", "images", "photo", "photos", "picture", "pictures",
    "video", "videos", "audio", "media", "attach", "attachment", "sns", "moments",
)
EVICT_SUBSTR = (
    "/cache/", "/caches/", "code cache", "gpucache", "go-build", "/log/", "/logs/",
    "/temp/", "/tmp/", "inputtemp", "crashpad", "crashinfo", "cache.db", "data_",
)
# rel 是相对内存卷根的路径（不含容器路径或账号目录名），故不在此匹配 nt_qq_/xwechat_files
PROTECTED_SUBSTR = (
    "cookies", "local storage", "session storage", "indexeddb", "login data",
    "preferences", "/records", "httpstorages", "/menu/", "service worker",
    "databases", "db_storage", "favorite", "backup", "/config", "account",
    "sqlite", "keychain", ".wb_disk_cache", "wb-lottery",
    "extensions", "bookmarks", "history", "web data", "visited links", "sync data",
)


def rotate_self_log():
    """自身运行日志有界截断：超过上限保留尾部完整行，原子替换，失败不影响主流程。"""
    try:
        if not os.path.isfile(LOG) or os.path.getsize(LOG) < SELF_LOG_MAX_BYTES:
            return {"rotated": False}
        keep = max(0, int(SELF_LOG_KEEP_BYTES))
        with open(LOG, "rb") as f:
            if keep <= 0:
                tail = b""
            else:
                f.seek(max(0, os.path.getsize(LOG) - keep))
                tail = f.read()
        nl = tail.find(b"\n")
        if nl >= 0:
            tail = tail[nl + 1:]
        tmp = LOG + ".wb_rotate.%d" % os.getpid()
        with open(tmp, "wb") as f:
            f.write(tail)
        os.replace(tmp, LOG)
        return {"rotated": True, "kept_bytes": len(tail)}
    except OSError:
        return {"rotated": False}


def log(msg):
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        rotate_self_log()
        with open(LOG, "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (time.strftime("%F %T"), msg))
    except OSError:
        pass


def _run(cmd, timeout=4):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()
    except Exception as e:
        return 1, "", str(e)


def _json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else (default if default is not None else {})
    except Exception:
        return default if default is not None else {}


def _dump(path, obj):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp.%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def classify(rel):
    """按相对路径特征归入 4 类；protected 优先级最高。"""
    low = rel.replace("\\", "/").lower()
    if any(s in low for s in PROTECTED_SUBSTR):
        return "protected"
    if any(s in low for s in STATIC_RESOURCE_SUBSTR):
        return "read_static"
    if any(s in low for s in EMOJI_RECV_SUBSTR):
        return "write_media"
    if any(s in low for s in READ_BIAS_SUBSTR):
        return "read_static"
    if any(s in low for s in MEDIA_SUBSTR):
        return "write_media"
    if any(s in low for s in EVICT_SUBSTR):
        return "write_cache"
    return "write_other"


def is_protected(rel):
    return classify(rel) == "protected"


def evictable(rel):
    """仅可再生缓存可定期删除：聊天图片/视频/附件永不自动删。"""
    kind = classify(rel)
    return kind == "write_cache" and any(s in rel.lower() for s in EVICT_SUBSTR)


def mem_metrics():
    """采集真实物理内存指标；任一关键项失败返回 ok=False（fail-safe）。"""
    env_override = os.environ.get("WB_RAM_LEARN_MEM_JSON")
    if env_override:
        d = _json(env_override, {})
        d.setdefault("ok", True)
        return d
    rc, out, _ = _run(["/usr/bin/vm_stat"])
    if rc != 0 or not out:
        return {"ok": False, "avail_mib": 0, "phys_mib": 0,
                "pressure": 3, "swap_used_mib": 0}
    vals = {}
    for line in out.splitlines():
        m = re.match(r"Pages (free|inactive|compressor):\s+(\d+)", line)
        if m:
            vals[m.group(1)] = int(m.group(2))
    avail = (vals.get("free", 0) + vals.get("inactive", 0)) * 4096 // 1048576
    compressor = vals.get("compressor", 0) * 4096 // 1048576
    rc2, s, _ = _run(["/usr/sbin/sysctl", "-n", "hw.memsize"])
    try:
        phys = int(s) // 1048576 if rc2 == 0 else 0
    except ValueError:
        phys = 0
    rc3, p, _ = _run(["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"])
    try:
        pressure = int(p) if rc3 == 0 else 3
    except ValueError:
        pressure = 3
    rc4, sw, _ = _run(["/usr/sbin/sysctl", "vm.swapusage"])
    ms = re.search(r"used\s*=\s*([\d.]+)([MGK])", sw)
    swap_used = 0
    if ms:
        mult = {"G": 1024, "M": 1, "K": 1 / 1024.0}[ms.group(2)]
        swap_used = int(float(ms.group(1)) * mult)
    return {"ok": bool(phys > 0 and vals), "avail_mib": avail, "phys_mib": phys,
            "pressure": pressure, "swap_used_mib": swap_used,
            "compressor_mib": compressor}


def ram_volumes():
    """枚举全部内存卷（共享 + 容器内 .wx_ramdisk），含容量与已用 MiB。"""
    env_override = os.environ.get("WB_RAM_LEARN_VOLUMES_JSON")
    if env_override:
        try:
            with open(env_override, encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, list) else []
        except Exception:
            return []
    rc, out, _ = _run(["/sbin/mount"])
    if rc != 0:
        return []
    paths = []
    for line in out.splitlines():
        # 挂载路径可能含空格（如 QQ 的 "Application Support"），以 " (hfs," 定界
        m = re.search(r" on (.+?) \(hfs,", line)
        if not m:
            continue
        p = m.group(1)
        if p == MNT or p.endswith("/.wx_ramdisk"):
            paths.append(p)
    vols = []
    for p in sorted(set(paths)):
        rc2, df_out, _ = _run(["/bin/df", "-k", p])
        if rc2 != 0:
            continue
        lines = df_out.splitlines()
        if len(lines) < 2:
            continue
        parts = lines[1].split()
        try:
            size_mib = int(parts[1]) // 1024
            used_mib = int(parts[2]) // 1024
        except (ValueError, IndexError):
            continue
        vols.append({"path": p, "size_mib": size_mib, "used_mib": used_mib,
                     "shared": p == os.path.normpath(MNT)})
    return vols


def backoff_decision(mem=None, volumes=None):
    """真实物理内存退避：计算总预算、共享卷上限与退避级别。"""
    mem = mem if mem is not None else mem_metrics()
    volumes = volumes if volumes is not None else ram_volumes()
    avail = max(0, int(mem.get("avail_mib", 0) or 0))
    phys = max(0, int(mem.get("phys_mib", 0) or 0))
    pressure = int(mem.get("pressure", 3) or 3)
    swap_used = max(0, int(mem.get("swap_used_mib", 0) or 0))
    compressor = max(0, int(mem.get("compressor_mib", 0) or 0))
    ok = bool(mem.get("ok", False))
    total = sum(int(v.get("size_mib", 0) or 0) for v in volumes)
    used = sum(int(v.get("used_mib", 0) or 0) for v in volumes)
    other = sum(int(v.get("size_mib", 0) or 0) for v in volumes if not v.get("shared"))

    # 物理内存预算：保守按全部内存卷容量计入最坏占用；容量超过预算即收紧，预算只约束扩容空间
    phys_cap = min(phys * PHYS_CAP_PCT // 100, PHYS_CAP_MAX_MIB)
    avail_cap = max(0, int((avail - SAFETY_FLOOR_MIB) * AVAIL_FACTOR))
    budget = min(phys_cap, avail_cap)
    if pressure >= 2:
        budget //= 2
    if pressure >= 3:
        budget = 0
    swap_warn = max(SWAP_WARN_MIN_MIB, phys * SWAP_WARN_PCT // 100)
    if swap_used > swap_warn:
        budget = int(budget * SWAP_PENALTY)
    # 压缩内存占比过高说明匿名页已吃紧，进一步收紧预算（测试注入无该字段时为 0 不生效）
    if phys > 0 and compressor > phys * 20 // 100:
        budget = int(budget * 0.85)
    if not ok:
        budget = 0

    caution_avail = max(CAUTION_AVAIL_MIN_MIB, phys * CAUTION_AVAIL_PCT // 100)
    pressure_avail = max(PRESSURE_AVAIL_MIN_MIB, phys * PRESSURE_AVAIL_PCT // 100)
    critical_avail = max(CRITICAL_AVAIL_MIN_MIB, phys * CRITICAL_AVAIL_PCT // 100)

    if (not ok or avail < critical_avail or pressure >= 3
            or (budget > 0 and total > budget * 2)):
        level = "CRITICAL"
    elif (avail < pressure_avail or pressure == 2
          or (budget > 0 and total > budget * 5 // 4)):
        level = "PRESSURE"
    elif (avail < caution_avail or swap_used > swap_warn
          or (budget > 0 and total > budget)):
        level = "CAUTION"
    else:
        level = "NORMAL"
    shared_cap = max(0, budget - other) if level != "CRITICAL" else 0
    return {
        "level": level, "ok": ok, "phys_mib": phys, "avail_mib": avail,
        "pressure": pressure, "swap_used_mib": swap_used,
        "budget_mib": budget, "total_ram_disk_mib": total,
        "used_ram_disk_mib": used, "other_volume_mib": other,
        "shared_cap_mib": shared_cap, "compressor_mib": compressor,
    }


def right_size_mib(used_mib, ceiling_mib):
    """与 .ram_social.py 同口径：占用 + 35%（至少 32MiB）向上取整到 32MiB，夹在 [64, 上限]。"""
    used = max(0, int(used_mib))
    want = used + max(SIZE_HEADROOM_MIN_MIB, used * SIZE_HEADROOM_PCT // 100)
    step = max(1, SIZE_STEP_MIB)
    size = ((want + step - 1) // step) * step
    return min(int(ceiling_mib), max(SIZE_MIN_MIB, size))


def rebalance_plan(volumes=None):
    """右调计划（只读）：容器内卷按实际占用给出目标容量与可回收 MiB。

    ram:// 挂载即预占全部物理内存，192MiB 卷只用 5MiB 也占 192MiB；
    共享卷由 chrome_ram_disk.sh 按峰值/预算切盘，这里只评估容器内独立卷。
    """
    vols = volumes if volumes is not None else ram_volumes()
    social = _social_module()
    ceiling = {}
    if social:
        try:
            for r in social.roots():
                ceiling[os.path.normpath(r["mount"])] = int(r["mib"])
        except Exception:
            ceiling = {}
    items, reclaim = [], 0
    for v in vols:
        path = os.path.normpath(str(v.get("path", "")))
        cur = int(v.get("size_mib", 0) or 0)
        used = int(v.get("used_mib", 0) or 0)
        target = right_size_mib(used, ceiling[path]) if path in ceiling else cur
        rec = max(0, cur - target)
        reclaim += rec
        items.append({"path": path, "kind": "social" if path in ceiling else "shared",
                      "current_mib": cur, "used_mib": used,
                      "target_mib": target, "reclaim_mib": rec})
    return {"volumes": items, "reclaim_mib": reclaim}


def _dir_bytes(root):
    total = 0
    if not os.path.isdir(root) or os.path.islink(root):
        return 0
    for dp, _, fns in os.walk(root, followlinks=False):
        for fn in fns:
            p = os.path.join(dp, fn)
            if os.path.islink(p):
                continue
            try:
                total += os.lstat(p).st_size
            except OSError:
                pass
    return total


def quota_target_mib(peak_mib, step=SIZE_STEP_MIB, floor=SIZE_MIN_MIB, ceiling=0):
    """按峰值占用 + 35% 余量（至少 32MiB）向上取整到步长，夹在 [floor, ceiling]。"""
    used = max(0, int(math.ceil(float(peak_mib or 0))))
    want = used + max(SIZE_HEADROOM_MIN_MIB, used * SIZE_HEADROOM_PCT // 100)
    st = max(1, int(step))
    size = ((want + st - 1) // st) * st
    size = max(int(floor), size)
    if ceiling and int(ceiling) > 0:
        size = min(int(ceiling), size)
    return size


def managed_spaces(volumes=None):
    """枚举配额学习空间：共享卷 + 容器内卷 + 共享卷内各 Chrome 身份缓存目录。"""
    vols = volumes if volumes is not None else ram_volumes()
    social = _social_module()
    smap = {}
    if social:
        try:
            for r in social.roots():
                smap[os.path.normpath(r["mount"])] = (r["key"], int(r["mib"]))
        except Exception:
            smap = {}
    spaces = []
    for v in vols:
        path = os.path.normpath(str(v.get("path", "")))
        size = int(v.get("size_mib", 0) or 0)
        used = int(v.get("used_mib", 0) or 0)
        if v.get("shared"):
            key, kind = "shared", "shared"
            step, floor, ceiling = SHARED_STEP_MIB, SHARED_MIN_MIB, 0
        elif path in smap:
            key, ceiling = smap[path]
            kind, step, floor = "social", SIZE_STEP_MIB, SIZE_MIN_MIB
        else:
            key = "vol:" + (os.path.basename(path.rstrip("/")) or "ram")
            kind, step, floor, ceiling = "volume", SIZE_STEP_MIB, SIZE_MIN_MIB, size
        spaces.append({"key": key, "kind": kind, "path": path, "current_mib": size,
                       "used_mib": used, "step": step, "floor": floor, "ceiling": ceiling})
    base = os.path.join(MNT, "Default")
    if os.path.isdir(base) and not os.path.islink(base):
        try:
            names = sorted(os.listdir(base))
        except OSError:
            names = []
        for name in names:
            pdir = os.path.join(base, name)
            if name.startswith(".") or os.path.islink(pdir) or not os.path.isdir(pdir):
                continue
            used = 0
            has_cache = False
            for sub in PROFILE_CACHE_SUBDIRS:
                d = os.path.join(pdir, sub)
                if os.path.isdir(d) and not os.path.islink(d):
                    has_cache = True
                    used += _dir_bytes(d)
            if not has_cache:
                continue
            spaces.append({"key": "profile:" + name, "kind": "profile", "path": pdir,
                           "current_mib": 0, "used_mib": round(used / 1048576.0, 2),
                           "step": SIZE_STEP_MIB, "floor": SIZE_MIN_MIB, "ceiling": 0})
    return spaces


def record_history(state, spaces, now):
    hist = state.get("history")
    if not isinstance(hist, dict):
        hist = {}
    for sp in spaces:
        key = sp["key"]
        h = hist.get(key)
        if not isinstance(h, dict):
            h = {}
        rec = h.get("recent")
        if not isinstance(rec, list):
            rec = []
        rec.append([int(now), round(float(sp.get("used_mib", 0) or 0), 2)])
        if len(rec) > QUOTA_RECENT_MAX:
            rec = rec[-QUOTA_RECENT_MAX:]
        h["recent"] = rec
        h["samples"] = int(h.get("samples", 0) or 0) + 1
        h["first_ts"] = h.get("first_ts") or int(now)
        h["last_ts"] = int(now)
        hrs = h.get("hours")
        if not isinstance(hrs, list) or len(hrs) != 24:
            hrs = [None] * 24
        hr = time.localtime(now).tm_hour
        prev = hrs[hr]
        cur = float(sp.get("used_mib", 0) or 0)
        hrs[hr] = round(cur if prev is None else 0.3 * cur + 0.7 * float(prev), 2)
        h["hours"] = hrs
        hist[key] = h
    for k in list(hist.keys()):
        h = hist[k]
        if not isinstance(h, dict) or now - float(h.get("last_ts", now) or now) > QUOTA_HISTORY_TTL:
            del hist[k]
    state["history"] = hist
    return hist


def quota_for_space(sp, entry, backoff):
    """按时间序列给出配额动作：warming/keep/hold/shrink/grow。"""
    kind = sp["kind"]
    cur = int(sp.get("current_mib", 0) or 0)
    used = float(sp.get("used_mib", 0) or 0)
    step = int(sp.get("step", SIZE_STEP_MIB) or SIZE_STEP_MIB)
    floor = int(sp.get("floor", SIZE_MIN_MIB) or SIZE_MIN_MIB)
    ceiling = int(sp.get("ceiling", 0) or 0)
    h = entry if isinstance(entry, dict) else {}
    recent = h.get("recent") if isinstance(h.get("recent"), list) else []
    res = {"key": sp["key"], "kind": kind, "path": sp.get("path", ""),
           "current_mib": cur, "used_mib": round(used, 2), "samples": len(recent),
           "peak_mib": round(used, 2), "steady_mib": round(used, 2),
           "action": "warming", "target_mib": cur, "reclaim_mib": 0, "grow_mib": 0,
           "stable": False, "reason": "采样不足"}
    if kind == "profile":
        res["target_mib"] = quota_target_mib(used, step, floor)
        res["action"] = "keep"
        res["reason"] = "采样不足，沿用目标"
    if len(recent) < QUOTA_MIN_SAMPLES:
        return res
    useds = [float(u) for _, u in recent]
    peak = max(useds)
    steady = sorted(useds)[len(useds) // 2]
    span = float(recent[-1][0]) - float(recent[0][0])
    band = max(QUOTA_STABLE_BAND_MIN_MIB, peak * QUOTA_STABLE_BAND_PCT / 100.0)
    stable = span >= QUOTA_STABLE_SECS and (peak - min(useds)) <= band
    target = quota_target_mib(peak, step, floor, ceiling)
    res.update({"peak_mib": round(peak, 2), "steady_mib": round(steady, 2), "stable": stable})
    if kind == "profile":
        prev_target = int(h.get("last_target", 0) or 0)
        target = max(floor, target)
        res["target_mib"] = target
        if not stable:
            res["action"] = "keep"
            res["reason"] = "波动中/观察"
        elif prev_target and target < prev_target:
            res["action"] = "shrink"
            res["reason"] = "身份缓存占用稳定，配额下调"
        elif prev_target and target > prev_target:
            res["action"] = "grow"
            res["reason"] = "身份缓存峰值上升，配额上调"
        else:
            res["action"] = "keep"
            res["reason"] = "占用稳定"
        h["last_target"] = target
        return res
    if not stable:
        res["action"] = "keep"
        res["target_mib"] = cur if cur > 0 else target
        res["reason"] = "波动中/观察"
        return res
    if cur > 0 and target <= cur - step and peak <= cur * QUOTA_SHRINK_RATIO:
        streak = int(h.get("shrink_streak", 0) or 0) + 1
        h["shrink_streak"] = streak
        if streak >= QUOTA_SHRINK_STREAK:
            res["action"] = "shrink"
            res["target_mib"] = target
            res["reclaim_mib"] = cur - target
            res["reason"] = "占用长期稳定低于配额，自动缩减"
        else:
            res["action"] = "hold"
            res["target_mib"] = target
            res["reason"] = "缩减待确认 %d/%d" % (streak, QUOTA_SHRINK_STREAK)
        return res
    h["shrink_streak"] = 0
    if cur > 0 and (peak >= cur * QUOTA_GROW_RATIO or used >= cur * QUOTA_GROW_RATIO):
        grow_target = quota_target_mib(max(peak, used), step, floor, ceiling)
        if grow_target > cur:
            if backoff.get("level") == "NORMAL":
                if kind == "shared" and ceiling <= 0:
                    res["action"] = "hold"
                    res["reason"] = "共享卷无预算余量，禁止扩容"
                else:
                    res["action"] = "grow"
                    res["target_mib"] = grow_target
                    res["grow_mib"] = grow_target - cur
                    res["reason"] = "占用接近配额，自动扩容"
            else:
                res["action"] = "hold"
                res["reason"] = "内存退避中禁止扩容"
            return res
    res["action"] = "keep"
    res["target_mib"] = cur if cur > 0 else target
    res["reason"] = "配额充足"
    return res


def quota_plan(state=None, volumes=None, backoff=None, record=True):
    """只读/记录型配额计划：每个空间给出 action 与 target_mib。"""
    state = state if state is not None else _json(STATE, {})
    backoff = backoff if backoff is not None else backoff_decision()
    vols = volumes if volumes is not None else ram_volumes()
    now = time.time()
    spaces = managed_spaces(vols)
    hist = record_history(state, spaces, now) if record else (state.get("history") or {})
    items = []
    for sp in spaces:
        if sp["kind"] == "shared":
            sp["ceiling"] = max(0, int(backoff.get("shared_cap_mib", 0) or 0))
        h = hist.get(sp["key"], {}) if isinstance(hist, dict) else {}
        if sp["kind"] == "profile" and isinstance(h, dict):
            sp["current_mib"] = int(h.get("last_target", 0) or 0)
        items.append(quota_for_space(sp, h, backoff))
    by = {x["key"]: x for x in items}
    return {"updated": time.strftime("%F %T", time.localtime(now)),
            "spaces": by, "items": items,
            "reclaim_mib": sum(int(x.get("reclaim_mib", 0) or 0) for x in items),
            "grow_mib": sum(int(x.get("grow_mib", 0) or 0) for x in items)}


def apply_profile_quotas(state, dry_run=False, now=None):
    """按学习配额清理 Chrome 身份缓存目录中最旧的可再生缓存（永不触碰 Cookie/登录态）。"""
    now = now if now is not None else time.time()
    quota = state.get("quota") if isinstance(state.get("quota"), dict) else {}
    spaces = quota.get("spaces") if isinstance(quota.get("spaces"), dict) else {}
    deleted = 0
    freed = 0
    try:
        mnt_real = os.path.realpath(MNT)
    except OSError:
        return {"deleted_files": 0, "freed_mib": 0.0}
    for _, q in spaces.items():
        if not isinstance(q, dict) or q.get("kind") != "profile":
            continue
        target_bytes = int(q.get("target_mib", 0) or 0) * 1048576
        pdir = str(q.get("path", ""))
        if target_bytes <= 0 or not pdir:
            continue
        try:
            if not os.path.realpath(pdir).startswith(mnt_real.rstrip("/") + "/"):
                continue
        except OSError:
            continue
        files = []
        total = 0
        for sub in PROFILE_CACHE_SUBDIRS:
            root = os.path.join(pdir, sub)
            if not os.path.isdir(root) or os.path.islink(root):
                continue
            for dp, _, fns in os.walk(root, followlinks=False):
                for fn in fns:
                    p = os.path.join(dp, fn)
                    if os.path.islink(p) or not os.path.isfile(p):
                        continue
                    rel = os.path.relpath(p, MNT).replace("\\", "/")
                    if is_protected(rel) or not evictable(rel):
                        continue
                    try:
                        st = os.lstat(p)
                    except OSError:
                        continue
                    files.append((st.st_mtime, st.st_size, p))
                    total += st.st_size
        if total <= target_bytes:
            continue
        files.sort(key=lambda x: x[0])
        for mtime, size, p in files:
            if total - freed <= target_bytes:
                break
            if mtime > now - EVICT_MIN_AGE_SEC:
                continue
            if not dry_run:
                try:
                    os.unlink(p)
                except OSError:
                    continue
            deleted += 1
            freed += size
    return {"deleted_files": deleted, "freed_mib": round(freed / 1048576.0, 2)}


def _social_module():
    p = os.path.join(HERE, ".ram_social.py")
    if not os.path.isfile(p):
        return None
    try:
        spec = importlib.util.spec_from_file_location("wb_ram_learn_social", p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception:
        return None


def build_scopes():
    """逐实例枚举全部可观测内存卷与其磁盘下沉根。"""
    scopes = [{
        "key": "shared", "kind": "shared", "ram_root": MNT,
        "watch": [os.path.join(MNT, sub) for sub in
                  ("Default", "CleanUp/Caches", "Apps", "Dev")],
        "demote_root": os.path.join(DISK_ROOT, "shared"),
    }]
    social = _social_module()
    if social:
        for r in social.roots():
            if not social.mounted(r["mount"]):
                continue
            watch = [social.ram_of(r, rel) for rel, _ in social.plan_targets(r)]
            # 容器内真实磁盘目录：同容器路径，微信/QQ 沙盒可读，不跨容器
            scopes.append({
                "key": r["key"], "kind": r["kind"], "ram_root": r["mount"],
                "watch": watch,
                "demote_root": os.path.join(r["data_root"], ".wb_disk_cache"),
            })
    return scopes


def snapshot(scopes, max_files=MAX_SCAN_FILES):
    """采集每个 scope 下白名单目录的普通文件 (size, mtime_s, atime_s)。"""
    out = {}
    count = 0
    for sc in scopes:
        base = sc["ram_root"]
        snap = {}
        for root in sc["watch"]:
            if not os.path.isdir(root):
                continue
            for dp, _, fns in os.walk(root, followlinks=False):
                for fn in fns:
                    if count >= max_files:
                        return out
                    p = os.path.join(dp, fn)
                    try:
                        st = os.lstat(p)
                    except OSError:
                        continue
                    if not os.path.isfile(p) or os.path.islink(p):
                        continue
                    rel = os.path.relpath(p, base).replace("\\", "/")
                    if is_protected(rel):
                        continue
                    snap[rel] = (st.st_size, int(st.st_mtime_ns // 1000000000),
                                 int(st.st_atime_ns // 1000000000))
                    count += 1
        out[sc["key"]] = snap
    return out


def observe_reads(cur, prev):
    """返回本轮发生读取事件（mtime 未变、atime 增长）的 read_static 文件，按 scope 分组。"""
    out = {}
    for key, snap in cur.items():
        old = prev.get(key, {})
        rels = []
        for rel, (size, mtime, atime) in snap.items():
            if classify(rel) != "read_static":
                continue
            before = old.get(rel)
            if before is not None and before[1] == mtime and atime > before[2]:
                rels.append(rel)
        if rels:
            out[key] = rels
    return out


def observe(cur, prev):
    """两快照差分：新增/mtime 变化 = 写；仅 atime 增长 = 读。"""
    delta = {}
    for key, snap in cur.items():
        old = prev.get(key, {})
        cls = {}
        for rel, (size, mtime, atime) in snap.items():
            kind = classify(rel)
            d = cls.setdefault(key + ":" + kind,
                               {"writes": 0, "reads": 0, "bytes": 0, "files": 0})
            d["files"] += 1
            before = old.get(rel)
            if before is None or before[1] != mtime:
                d["writes"] += 1
                d["bytes"] += size
            elif atime > before[2]:
                d["reads"] += 1
                d["bytes"] += size
        delta.update(cls)
    return delta


def _dir_prefix(rel, depth=3):
    """目录模式前缀（如 Default/Default/Cache、nt_qq_x/nt_data/Pic），用于热写/删除模式学习。"""
    parts = [p for p in rel.replace("\\", "/").split("/") if p]
    if len(parts) <= 1:
        return "."
    return "/".join(parts[:min(depth, len(parts) - 1)])


def observe_files(cur, prev):
    """逐文件事件：{scope: {rel: {"r": 0/1, "w": 0/1, "size": n}}}（mtime 变=写，仅 atime 增=读）。"""
    out = {}
    for key, snap in cur.items():
        old = prev.get(key, {}) if isinstance(prev, dict) else {}
        if not old:
            continue
        ev = {}
        for rel, (size, mtime, atime) in snap.items():
            before = old.get(rel)
            if before is None or before[0] != size or before[1] != mtime:
                ev[rel] = {"r": 0, "w": 1, "size": size}
            elif atime > before[2]:
                ev[rel] = {"r": 1, "w": 0, "size": size}
        if ev:
            out[key] = ev
    return out


def observe_churn(cur, prev):
    """目录级写入/删除频次：{scope: {dir_prefix: {"w": n, "d": n, "wb": b, "db": b}}}。"""
    out = {}
    for key, snap in cur.items():
        old = prev.get(key, {}) if isinstance(prev, dict) else {}
        if not old:
            continue
        dirs = {}
        for rel, (size, mtime, atime) in snap.items():
            before = old.get(rel)
            if before is None or before[0] != size or before[1] != mtime:
                d = dirs.setdefault(_dir_prefix(rel), {"w": 0, "d": 0, "wb": 0, "db": 0})
                d["w"] += 1
                d["wb"] += size
        for rel, before in old.items():
            if rel not in snap:
                d = dirs.setdefault(_dir_prefix(rel), {"w": 0, "d": 0, "wb": 0, "db": 0})
                d["d"] += 1
                d["db"] += int(before[0] or 0)
        if dirs:
            out[key] = dirs
    return out


def update_file_heat(state, cur, prev, now=None):
    """维护文件级读写热度（驻 state，条数受限、7 天过期），供文件级下沉判定。"""
    now = now if now is not None else time.time()
    heat = state.get("file_heat")
    if not isinstance(heat, dict):
        heat = {}
    for scope in list(heat.keys()):
        if not isinstance(heat[scope], dict):
            del heat[scope]
            continue
        for rel in list(heat[scope].keys()):
            ent = heat[scope].get(rel)
            if not isinstance(ent, dict) or float(ent.get("last", 0) or 0) < now - FILE_HEAT_TTL:
                heat[scope].pop(rel, None)
        if not heat[scope]:
            del heat[scope]
    for scope, evs in observe_files(cur, prev).items():
        d = heat.setdefault(scope, {})
        for rel, e in evs.items():
            if is_protected(rel):
                continue
            ent = d.get(rel)
            if ent is None:
                ent = {"r": 0, "w": 0, "bytes": int(e.get("size", 0) or 0),
                       "first": now, "last": now}
                d[rel] = ent
            ent["r"] = int(ent.get("r", 0) or 0) + int(e.get("r", 0) or 0)
            ent["w"] = int(ent.get("w", 0) or 0) + int(e.get("w", 0) or 0)
            ent["bytes"] = int(e.get("size", ent.get("bytes", 0)) or 0)
            ent["last"] = now
        if len(d) > FILE_HEAT_MAX:
            keep = sorted(d.items(), key=lambda kv: float((kv[1] or {}).get("last", 0)),
                          reverse=True)[:FILE_HEAT_MAX]
            heat[scope] = dict(keep)
    state["file_heat"] = heat
    return heat


def update_churn(state, cur, prev, now=None):
    """学习目录写入/删除频次；高频写后删的目录标记 pinned（固定内存盘，禁止下沉）。"""
    now = now if now is not None else time.time()
    churn = state.get("churn")
    if not isinstance(churn, dict):
        churn = {}
    alpha = EWMA_ALPHA
    obs = observe_churn(cur, prev)
    for scope in list(churn.keys()):
        if not isinstance(churn[scope], dict):
            del churn[scope]
    for scope, dirs in churn.items():
        for dname in list(dirs.keys()):
            ent = dirs.get(dname)
            if not isinstance(ent, dict):
                dirs.pop(dname, None)
                continue
            if scope in obs and dname in obs[scope]:
                continue
            ent["w"] = round(float(ent.get("w", 0) or 0) * (1 - alpha), 3)
            ent["d"] = round(float(ent.get("d", 0) or 0) * (1 - alpha), 3)
            ent["wb"] = int(float(ent.get("wb", 0) or 0) * (1 - alpha))
            ent["db"] = int(float(ent.get("db", 0) or 0) * (1 - alpha))
            if float(ent.get("last", 0) or 0) < now - CHURN_TTL:
                dirs.pop(dname, None)
    for scope, dirs in obs.items():
        dst = churn.setdefault(scope, {})
        for dname, d in dirs.items():
            ent = dst.get(dname)
            if ent is None:
                ent = {"w": 0.0, "d": 0.0, "wb": 0, "db": 0, "samples": 0,
                       "first": now, "last": now}
                dst[dname] = ent
            ent["samples"] = int(ent.get("samples", 0) or 0) + 1
            ent["w"] = round(alpha * d["w"] + (1 - alpha) * float(ent.get("w", 0) or 0), 3)
            ent["d"] = round(alpha * d["d"] + (1 - alpha) * float(ent.get("d", 0) or 0), 3)
            ent["wb"] = int(alpha * d["wb"] + (1 - alpha) * float(ent.get("wb", 0) or 0))
            ent["db"] = int(alpha * d["db"] + (1 - alpha) * float(ent.get("db", 0) or 0))
            ent["last"] = now
    pinned = {}
    for scope, dirs in churn.items():
        for dname, ent in dirs.items():
            if (int(ent.get("samples", 0) or 0) >= CHURN_MIN_SAMPLES
                    and float(ent.get("w", 0) or 0) >= CHURN_WRITE_MIN
                    and float(ent.get("d", 0) or 0) >= CHURN_DELETE_MIN):
                pinned.setdefault(scope, {})[dname] = now + CHURN_TTL
    state["churn"] = churn
    state["pinned_dirs"] = pinned
    return pinned


def is_pinned_dir(pinned, scope, rel):
    dirs = (pinned or {}).get(scope) or {}
    for d in dirs:
        if d == "." or rel == d or rel.startswith(d + "/"):
            return True
    return False


def file_read_heavy(state, scope, rel, now=None):
    """文件级判定：多次读取、几乎不写、体积够大、非受保护、非可再生缓存。"""
    now = now if now is not None else time.time()
    heat = state.get("file_heat") or {}
    ent = ((heat.get(scope) or {}) if isinstance(heat, dict) else {}).get(rel)
    if not isinstance(ent, dict):
        return False
    if is_protected(rel) or evictable(rel):
        return False
    if float(ent.get("last", 0) or 0) < now - FILE_HEAT_TTL:
        return False
    if int(ent.get("bytes", 0) or 0) < FILE_DEMOTE_MIN_BYTES:
        return False
    return (int(ent.get("r", 0) or 0) >= FILE_READ_MIN
            and int(ent.get("w", 0) or 0) <= FILE_WRITE_MAX_FOR_READ)


def decide(st, key, backoff):
    """EWMA 决策：样本不足不判定；读热下沉；写热扩容；压力期禁止扩容。"""
    if st["samples"] < MIN_SAMPLES:
        return "warming"
    kind = key.split(":", 1)[-1]
    w, r, b = st["write_ewma"], st["read_ewma"], st["bytes_ewma"]
    if kind == "read_static" and w <= WRITE_MAX_FOR_READ:
        if r >= READ_MIN:
            return "demote"
        # 连续多轮零写入零读取的静态资源（如表情包/内置资源）同样属于只读，可下沉磁盘
        if (st.get("samples", 0) >= MIN_SAMPLES and w == 0 and b == 0 and r == 0):
            return "demote"
    if kind in ("write_media", "write_cache") and (w >= WRITE_MIN or b >= WRITE_BYTES_MIN):
        if backoff["level"] == "NORMAL":
            return "grow" if kind == "write_media" else "grow+evict"
        return "backoff"
    return "keep"


def update_classes(state, delta, backoff):
    classes = state.get("classes", {})
    for key, d in delta.items():
        st = classes.setdefault(key, {"samples": 0, "write_ewma": 0.0,
                                      "read_ewma": 0.0, "bytes_ewma": 0.0,
                                      "files": 0})
        st["samples"] += 1
        st["write_ewma"] = round(EWMA_ALPHA * d["writes"] + (1 - EWMA_ALPHA) * st["write_ewma"], 3)
        st["read_ewma"] = round(EWMA_ALPHA * d["reads"] + (1 - EWMA_ALPHA) * st["read_ewma"], 3)
        st["bytes_ewma"] = int(EWMA_ALPHA * d["bytes"] + (1 - EWMA_ALPHA) * st["bytes_ewma"])
        st["files"] = d["files"]
        st["decision"] = decide(st, key, backoff)
    # 衰减未观测类别：避免旧写热/读热永久固化
    for key, st in classes.items():
        if key in delta:
            continue
        st["write_ewma"] = round(st["write_ewma"] * (1 - EWMA_ALPHA), 3)
        st["read_ewma"] = round(st["read_ewma"] * (1 - EWMA_ALPHA), 3)
        st["bytes_ewma"] = int(st["bytes_ewma"] * (1 - EWMA_ALPHA))
        st["decision"] = decide(st, key, backoff)
    state["classes"] = classes
    return classes


def predict_usage_growth_mib(state, alpha=0.35, max_growth_mib=32):
    """按占用历史做 EWMA 增长趋势预测（下降趋势返回 0），避免只凭写热度空转扩容。"""
    history = (state or {}).get("history") or {}
    ewma_sum = 0.0
    for rec in history.values():
        pts = (rec or {}).get("recent") or []
        vals = [float(p[1]) for p in pts[-8:]
                if isinstance(p, (list, tuple)) and len(p) >= 2 and p[1] is not None]
        if len(vals) < 3:
            continue
        ewma = 0.0
        for a, b in zip(vals, vals[1:]):
            ewma = alpha * max(0.0, b - a) + (1.0 - alpha) * ewma
        ewma_sum += ewma
    return round(min(max_growth_mib, ewma_sum), 1)


def _adaptive_boost_mib(need_mib):
    need = max(0.0, float(need_mib))
    if need <= 0:
        return 0
    step = 1 if need <= 16 else 2 if need <= 64 else 4 if need <= 256 else 8
    return int(math.ceil(need / step) * step)


def learned_boost_mib(state, backoff):
    """写热增量与占用增长趋势取大，按 1MiB 起自适应档位量化（仅 NORMAL 且预算有余量）。"""
    if backoff["level"] != "NORMAL":
        return 0
    shared_cap = backoff["shared_cap_mib"]
    if shared_cap <= 0:
        return 0
    current = sum(int(v.get("size_mib", 0) or 0) for v in ram_volumes() if v.get("shared"))
    if current >= shared_cap:
        return 0
    total = 0
    for key, st in state.get("classes", {}).items():
        if st.get("decision") in ("grow", "grow+evict") and key.startswith("shared:"):
            total += int(st.get("bytes_ewma", 0) or 0)
    write_boost = total * 2 / 1048576.0
    trend_boost = predict_usage_growth_mib(state)
    return min(_adaptive_boost_mib(max(write_boost, trend_boost)), LEARN_BOOST_MAX_MIB)


def _record_backing(to_disk=0, from_disk=0):
    if to_disk <= 0 and from_disk <= 0:
        return
    try:
        spec = importlib.util.spec_from_file_location("wb_learn_io", os.path.join(HERE, ".ram_io.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        try:
            _caller = sys._getframe(1).f_code.co_name
        except Exception:
            _caller = "?"
        mod.record_backing(ram_to_disk=int(to_disk), disk_to_ram=int(from_disk),
                           path=os.path.join(os.path.dirname(LOG), "ram_backing_io.json"), source="learn:" + _caller)
    except Exception:
        pass


def _heat_path():
    """file_heat（~738KB 大块）独立路径：生产环境写内存盘 runtime（零 SSD 写入）；
    测试/自定义 STATE 路径则写同目录 .heat.json，避免污染真实内存盘。"""
    log_dir = os.path.join(RAM_HOME, "日志")
    if (os.path.abspath(os.path.dirname(STATE)) == os.path.abspath(log_dir)
            and os.path.isdir(MNT)):
        return os.path.join(MNT, ".wb_runtime", "ram_learn_heat.json")
    return STATE + ".heat.json"


def save_state(state):
    """写主 STATE（~35KB，拆出 file_heat 大字段）；file_heat 单独写内存盘 heat 文件。

    返回主 STATE 是否写入成功；heat 写失败时自动把 file_heat 留在主 STATE 兜底。
    """
    st = dict(state)
    heat = st.pop("file_heat", None)
    if isinstance(heat, dict):
        hp = _heat_path()
        try:
            os.makedirs(os.path.dirname(hp), exist_ok=True)
            if not _dump(hp, heat):
                st["file_heat"] = heat
        except OSError:
            st["file_heat"] = heat
    return _dump(STATE, st)


def demote_file(ram_path, disk_root, rel, absolute=False):
    """把读热文件移到真实磁盘，原路径换 symlink；失败保留原文件。

    absolute=True 用于容器内卷：磁盘副本位于 data_root/.wb_disk_cache，
    断电后从 backing 回灌时相对链接会失效，必须用绝对路径链接。
    """
    if os.path.islink(ram_path) or not os.path.isfile(ram_path):
        return 0
    disk_path = os.path.join(disk_root, rel)
    if os.path.exists(disk_path) or os.path.islink(disk_path):
        return 0
    try:
        st = os.lstat(ram_path)
        os.makedirs(os.path.dirname(disk_path), exist_ok=True)
        free = shutil.disk_usage(os.path.dirname(disk_path)).free
        if free < st.st_size + DISK_FREE_RESERVE_MIB * 1048576:
            return 0
        shutil.move(ram_path, disk_path)
        link = os.path.abspath(disk_path) if absolute else os.path.relpath(
            disk_path, os.path.dirname(ram_path))
        os.symlink(link, ram_path)
        if os.path.realpath(ram_path) != os.path.realpath(disk_path):
            os.unlink(ram_path)
            shutil.move(disk_path, ram_path)
            return 0
        return st.st_size
    except OSError:
        return 0


def _tree_stats(path):
    """返回 (files, bytes)；遇到符号链接返回 None（读聚合拒绝含链接的目录）。"""
    files = 0
    size = 0
    if not os.path.isdir(path) or os.path.islink(path):
        return None
    for dp, dns, fns in os.walk(path, followlinks=False):
        for d in dns:
            if os.path.islink(os.path.join(dp, d)):
                return None
        for fn in fns:
            p = os.path.join(dp, fn)
            if os.path.islink(p) or not os.path.isfile(p):
                return None
            try:
                size += os.lstat(p).st_size
            except OSError:
                return None
            files += 1
    return files, size


def demote_dir(ram_dir, disk_root, rel_dir, absolute=False):
    """读聚合：把经常读取的目录整体搬到真实磁盘，原路径换 symlink（内核透明转发读）。

    先复制到磁盘并逐文件校验，再原子换链；任一步失败回滚，原目录保留。返回搬运字节数。
    """
    if os.path.islink(ram_dir) or not os.path.isdir(ram_dir):
        return 0
    disk_dir = os.path.join(disk_root, rel_dir)
    if os.path.exists(disk_dir) or os.path.islink(disk_dir):
        return 0
    stats = _tree_stats(ram_dir)
    if not stats or stats[0] <= 0:
        return 0
    files, size = stats
    try:
        os.makedirs(os.path.dirname(disk_dir), exist_ok=True)
        free = shutil.disk_usage(os.path.dirname(disk_dir)).free
        if free < size + DISK_FREE_RESERVE_MIB * 1048576:
            return 0
    except OSError:
        return 0
    tmp = disk_dir + ".wb_tmp.%d" % os.getpid()
    old = ram_dir + ".wb_old.%d" % os.getpid()
    try:
        shutil.copytree(ram_dir, tmp, symlinks=False,
                        ignore=shutil.ignore_patterns(".TemporaryItems", ".Trashes", ".fseventsd"))
        chk = _tree_stats(tmp)
        if not chk or chk[0] != files or chk[1] != size:
            shutil.rmtree(tmp, ignore_errors=True)
            return 0
        os.rename(tmp, disk_dir)
        os.rename(ram_dir, old)
        link = os.path.abspath(disk_dir) if absolute else os.path.relpath(
            disk_dir, os.path.dirname(ram_dir))
        try:
            os.symlink(link, ram_dir)
        except OSError:
            os.rename(old, ram_dir)
            shutil.rmtree(disk_dir, ignore_errors=True)
            return 0
        if os.path.realpath(ram_dir) != os.path.realpath(disk_dir):
            try:
                os.unlink(ram_dir)
            except OSError:
                pass
            os.rename(old, ram_dir)
            shutil.rmtree(disk_dir, ignore_errors=True)
            return 0
        shutil.rmtree(old, ignore_errors=True)
        return size
    except OSError:
        try:
            if os.path.lexists(tmp):
                shutil.rmtree(tmp, ignore_errors=True)
            if os.path.islink(ram_dir) and not os.path.exists(ram_dir):
                os.unlink(ram_dir)
            if os.path.isdir(old) and not os.path.exists(ram_dir):
                os.rename(old, ram_dir)
        except OSError:
            pass
        return 0


def aggregate_read_dirs(state, scopes, backoff, now, dry_run=False):
    """读热目录聚合：扫描各 watch 目录下的子目录，满足全部条件则整目录下沉。

    条件：至少 1 个读热文件（r>=FILE_READ_MIN 且 w<=FILE_WRITE_MAX_FOR_READ）、
    总大小 >= FILE_AGG_MIN_BYTES、目录内所有文件均非受保护/非可再生缓存/非 pinned、
    非 symlink 且 mtime 早于 FILE_DEMOTE_MIN_AGE_SEC；watch 根目录本身不搬（保持观测点）。
    """
    out = {"agg_dirs": 0, "agg_files": 0, "agg_mib": 0.0, "_bytes": 0}
    if backoff.get("level") not in ("NORMAL", "CAUTION"):
        return out
    heat_map = state.get("file_heat") or {}
    pinned_map = state.get("pinned_dirs") or {}
    agg_state = state.get("agg_dirs") if isinstance(state.get("agg_dirs"), dict) else {}
    for scope in list(agg_state.keys()):
        ds = agg_state.get(scope)
        if not isinstance(ds, dict):
            agg_state.pop(scope, None)
            continue
        for k in list(ds.keys()):
            at = ds[k].get("at", 0) if isinstance(ds[k], dict) else 0
            if float(at or 0) + FILE_AGG_TTL <= now:
                del ds[k]
        if not ds:
            agg_state.pop(scope, None)
    state["agg_dirs"] = agg_state
    for sc in scopes:
        base = sc["ram_root"]
        if not os.path.isdir(base):
            continue
        heat = heat_map.get(sc["key"]) if isinstance(heat_map.get(sc["key"]), dict) else {}
        for watch_root in sc["watch"]:
            if not os.path.isdir(watch_root) or os.path.islink(watch_root):
                continue
            real_base = os.path.realpath(base)
            real_watch = os.path.realpath(watch_root)
            candidates = []
            for dp, dns, _ in os.walk(watch_root, followlinks=False):
                dns[:] = sorted(d for d in dns
                                if not d.startswith(".") and not os.path.islink(os.path.join(dp, d)))
                if os.path.realpath(dp) == real_watch:
                    continue
                candidates.append(dp)
            for cand in candidates:
                if os.path.islink(cand) or not os.path.isdir(cand):
                    continue
                # 父目录已被搬到磁盘（cand 经 symlink 解析）时跳过，避免嵌套重复搬运
                real_parent = os.path.realpath(os.path.dirname(cand))
                if not (real_parent == real_base or real_parent.startswith(real_base + "/")):
                    continue
                stats = _tree_stats(cand)
                if not stats or stats[0] <= 0 or stats[1] < FILE_AGG_MIN_BYTES:
                    continue
                files, size = stats
                heavy = 0
                ok = True
                for wdp, _, wfns in os.walk(cand, followlinks=False):
                    for fn in wfns:
                        p = os.path.join(wdp, fn)
                        rel = os.path.relpath(p, base).replace("\\", "/")
                        try:
                            st = os.lstat(p)
                        except OSError:
                            ok = False
                            break
                        if (st.st_size < FILE_DEMOTE_MIN_BYTES
                                or is_protected(rel) or evictable(rel)
                                or is_pinned_dir(pinned_map, sc["key"], rel)
                                or st.st_mtime > now - FILE_DEMOTE_MIN_AGE_SEC):
                            ok = False
                            break
                        ent = heat.get(rel)
                        if (isinstance(ent, dict)
                                and int(ent.get("r", 0) or 0) >= FILE_READ_MIN
                                and int(ent.get("w", 0) or 0) <= FILE_WRITE_MAX_FOR_READ):
                            heavy += 1
                    if not ok:
                        break
                if not ok or heavy <= 0:
                    continue
                rel_dir = os.path.relpath(cand, base).replace("\\", "/")
                if rel_dir in (".", "") or rel_dir.startswith("../"):
                    continue
                if dry_run:
                    out["agg_dirs"] += 1
                    out["agg_files"] += files
                    out["agg_mib"] += size / 1048576.0
                    out["_bytes"] += size
                    continue
                moved = demote_dir(cand, sc["demote_root"], rel_dir,
                                   absolute=(sc.get("kind") != "shared"))
                if not moved:
                    continue
                out["agg_dirs"] += 1
                out["agg_files"] += files
                out["agg_mib"] += moved / 1048576.0
                out["_bytes"] += moved
                agg_state.setdefault(sc["key"], {})[rel_dir] = {
                    "at": now, "files": files, "bytes": moved}
                for rel in list(heat.keys()):
                    if rel == rel_dir or rel.startswith(rel_dir + "/"):
                        heat.pop(rel, None)
    out["agg_mib"] = round(out["agg_mib"], 2)
    return out


def _prune_expired(d, now):
    for k in list(d.keys()):
        if float(d[k] or 0) <= now:
            del d[k]


def apply_actions(state, scopes, backoff, dry_run=False):
    """执行目录级下沉与定期删除；受保护路径与媒体永不删除。

    下沉精确到目录：读热文件所在目录进入冷却后，该目录内新文件也下沉；
    首次判定只对读热文件所在目录生效，不再整类一刀切。
    """
    now = time.time()
    disk_only = state.setdefault("disk_only", {})
    dir_map = state.setdefault("disk_only_dirs", {})
    hot_map = state.get("hot_reads", {}) if isinstance(state.get("hot_reads"), dict) else {}
    pinned_map = state.get("pinned_dirs") if isinstance(state.get("pinned_dirs"), dict) else {}
    for scope in list(pinned_map.keys()):
        dirs = pinned_map.get(scope)
        if not isinstance(dirs, dict):
            pinned_map.pop(scope, None)
            continue
        _prune_expired(dirs, now)
        if not dirs:
            pinned_map.pop(scope, None)
    state["pinned_dirs"] = pinned_map
    _prune_expired(disk_only, now)
    for key in list(dir_map.keys()):
        if not isinstance(dir_map[key], dict):
            del dir_map[key]
            continue
        _prune_expired(dir_map[key], now)
        if not dir_map[key]:
            del dir_map[key]

    # 决策为 demote 的类：把读热文件所在目录纳入 24h 下沉策略
    for key, st in state.get("classes", {}).items():
        if st.get("decision") != "demote":
            continue
        scope = key.split(":", 1)[0]
        disk_only[key] = now + DISK_ONLY_COOLDOWN
        dirs = dir_map.setdefault(key, {})
        for rel in (hot_map.get(scope, {}) or {}):
            if classify(rel) == "read_static":
                dirs[os.path.dirname(rel) or "."] = now + DISK_ONLY_COOLDOWN
        if not dirs:
            # 兼容无读事件（旧 noatime 卷/历史 state）：回退到该 scope 读静态文件所在目录
            for sc in scopes:
                if sc["key"] != scope or not os.path.isdir(sc["ram_root"]):
                    continue
                for root in sc["watch"]:
                    if not os.path.isdir(root):
                        continue
                    for dp, _, fns in os.walk(root, followlinks=False):
                        for fn in fns:
                            p = os.path.join(dp, fn)
                            rel = os.path.relpath(p, sc["ram_root"]).replace("\\", "/")
                            if classify(rel) == "read_static" and not os.path.islink(p):
                                dirs[os.path.dirname(rel) or "."] = now + DISK_ONLY_COOLDOWN
                if dirs:
                    break

    ttl_h = PRESSURE_TTL_HOURS if backoff["level"] in ("PRESSURE", "CRITICAL") else EVICT_TTL_HOURS
    cutoff = now - ttl_h * 3600
    aggressive = backoff["level"] in ("PRESSURE", "CRITICAL")
    normal_level = backoff["level"] in ("NORMAL", "CAUTION")
    acts = {"demoted_files": 0, "demoted_mib": 0.0,
            "file_demoted_files": 0,
            "evicted_files": 0, "evicted_mib": 0.0,
            "quota_evicted_files": 0, "quota_evicted_mib": 0.0,
            "agg_dirs": 0, "agg_files": 0, "agg_mib": 0.0,
            "pinned_dirs": sum(len(v) for v in pinned_map.values() if isinstance(v, dict))}
    agg = aggregate_read_dirs(state, scopes, backoff, now, dry_run=dry_run)
    written_bytes = int(agg.pop("_bytes", 0))
    acts["agg_dirs"] = agg["agg_dirs"]
    acts["agg_files"] = agg["agg_files"]
    acts["agg_mib"] = agg["agg_mib"]

    for sc in scopes:
        base = sc["ram_root"]
        if not os.path.isdir(base):
            continue
        hot = set((hot_map.get(sc["key"], {}) or {}).keys())
        for root in sc["watch"]:
            if not os.path.isdir(root):
                continue
            for dp, _, fns in os.walk(root, followlinks=False):
                for fn in fns:
                    p = os.path.join(dp, fn)
                    try:
                        st = os.lstat(p)
                    except OSError:
                        continue
                    if not os.path.isfile(p) or os.path.islink(p):
                        continue
                    rel = os.path.relpath(p, base).replace("\\", "/")
                    if is_protected(rel):
                        continue
                    key = sc["key"] + ":" + classify(rel)
                    dirs = dir_map.get(key, {})
                    in_dir = any(d == "." or rel == d or rel.startswith(d + "/") for d in dirs)
                    until = float(disk_only.get(key, 0) or 0)
                    cls = state.get("classes", {}).get(key, {})
                    pinned = is_pinned_dir(pinned_map, sc["key"], rel)
                    # 文件级只读热判定：多次读取、几乎不写 -> 下沉磁盘（保留原路径 symlink）
                    heavy = (normal_level and not pinned
                             and file_read_heavy(state, sc["key"], rel, now)
                             and st.st_mtime <= now - FILE_DEMOTE_MIN_AGE_SEC)
                    # 冷静态资源（多轮零读写，如表情包/内置资源）：正常期下沉，释放内存盘；
                    # 内置只读资源目录（BaseEmojiSyastems/EmojiSystermResource）只要文件近期无写入即下沉
                    static_res = any(s in rel.lower() for s in STATIC_RESOURCE_SUBSTR)
                    heat_ent = ((state.get("file_heat") or {}).get(sc["key"]) or {}).get(rel)
                    heat_writes = int((heat_ent or {}).get("w", 0) or 0) if isinstance(heat_ent, dict) else 0
                    cold = (normal_level and not pinned
                            and not evictable(rel)
                            and st.st_size >= FILE_DEMOTE_MIN_BYTES
                            and st.st_mtime <= now - FILE_DEMOTE_MIN_AGE_SEC
                            and ((cls.get("decision") == "demote"
                                  and classify(rel) == "read_static")
                                 or (static_res and heat_writes <= FILE_WRITE_MAX_FOR_READ)))
                    # 下沉只由读热学习或已学习目录决定；压力期不下沉读静态文件
                    # （ram:// 预分配容量不因删/移文件而释放，强制下沉只会增加 SSD 写入）
                    should_demote = (not pinned) and (
                        in_dir
                        or (rel in hot and (until > now or cls.get("decision") == "demote"))
                        or heavy or cold)
                    if should_demote:
                        if not dry_run:
                            sz = demote_file(p, sc["demote_root"], rel,
                                             absolute=(sc.get("kind") != "shared"))
                        else:
                            sz = st.st_size
                        if sz:
                            acts["demoted_files"] += 1
                            acts["demoted_mib"] += sz / 1048576.0
                            if not dry_run:
                                written_bytes += int(sz)
                            if heavy:
                                acts["file_demoted_files"] += 1
                            if not dry_run:
                                heat = state.get("file_heat", {}).get(sc["key"])
                                if isinstance(heat, dict):
                                    heat.pop(rel, None)
                        continue
                    # 清理只按 TTL（压力期 1h / 常规 24h）并保留最近 10 分钟仍在写的缓存，
                    # 避免压力期把正在使用的缓存立即删光
                    if cls.get("decision") in ("grow+evict", "backoff") and evictable(rel):
                        if st.st_mtime <= cutoff and st.st_mtime <= now - EVICT_MIN_AGE_SEC:
                            if not dry_run:
                                try:
                                    os.unlink(p)
                                except OSError:
                                    continue
                            acts["evicted_files"] += 1
                            acts["evicted_mib"] += st.st_size / 1048576.0
    acts["demoted_mib"] = round(acts["demoted_mib"], 2)
    acts["evicted_mib"] = round(acts["evicted_mib"], 2)
    if written_bytes > 0 and not dry_run:
        _record_backing(to_disk=written_bytes)
    pq = apply_profile_quotas(state, dry_run=dry_run, now=now)
    acts["quota_evicted_files"] = pq["deleted_files"]
    acts["quota_evicted_mib"] = pq["freed_mib"]
    return acts


def run_once(dry_run=False, do_apply=True, use_memory_snap=False):
    global _LAST_SNAP, _LAST_STATE_DUMP, _LAST_DUMP_SIG
    vols = ram_volumes()
    backoff = backoff_decision(volumes=vols)
    scopes = build_scopes()
    if use_memory_snap:
        if _LAST_SNAP is None:
            _LAST_SNAP = _json(SNAP, {})
        prev = _LAST_SNAP
    else:
        prev = _json(SNAP, {})
    cur = snapshot(scopes)
    delta = observe(cur, prev)
    reads = observe_reads(cur, prev)
    state = _json(STATE, {})
    try:
        _hp = _heat_path()
        if os.path.isfile(_hp):
            _h = _json(_hp, {})
            if isinstance(_h, dict) and _h:
                state["file_heat"] = _h
    except Exception:
        pass
    now = time.time()
    update_file_heat(state, cur, prev, now)
    update_churn(state, cur, prev, now)

    # 记录读热文件（供目录级下沉策略使用），过期自动清理并限制条数
    hot = state.get("hot_reads")
    if not isinstance(hot, dict):
        hot = {}
    for scope in list(hot.keys()):
        if not isinstance(hot[scope], dict):
            del hot[scope]
            continue
        _prune_expired(hot[scope], now)
        if not hot[scope]:
            del hot[scope]
    for scope, rels in reads.items():
        d = hot.setdefault(scope, {})
        for rel in rels:
            d[rel] = now + DISK_ONLY_COOLDOWN
        if len(d) > HOT_READ_MAX:
            keep = sorted(d.items(), key=lambda kv: kv[1], reverse=True)[:HOT_READ_MAX]
            hot[scope] = dict(keep)
    state["hot_reads"] = hot

    # 退避滞回：收紧立即生效；放宽（回到更宽松级别）需连续 3 轮确认，期间禁止扩容
    raw_level = backoff["level"]
    prev_backoff = state.get("backoff") if isinstance(state.get("backoff"), dict) else {}
    prev_level = str(prev_backoff.get("level") or raw_level)
    order = {"NORMAL": 0, "CAUTION": 1, "PRESSURE": 2, "CRITICAL": 3}
    relax_streak = int(state.get("backoff_relax_streak", 0) or 0)
    if order.get(raw_level, 0) < order.get(prev_level, 0):
        relax_streak += 1
        if relax_streak < HYST_RELAX_SAMPLES:
            backoff["raw_level"] = raw_level
            backoff["level"] = prev_level
            backoff["shared_cap_mib"] = 0
            backoff["budget_mib"] = min(
                int(prev_backoff.get("budget_mib", backoff["budget_mib"]) or 0),
                int(backoff["budget_mib"]))
        else:
            relax_streak = 0
    else:
        relax_streak = 0
    state["backoff_relax_streak"] = relax_streak

    state["updated"] = time.strftime("%F %T")
    state["window_sec"] = WINDOW_SEC
    state["samples"] = int(state.get("samples", 0) or 0) + 1
    state["backoff"] = backoff
    state["quota"] = quota_plan(state=state, volumes=vols, backoff=backoff, record=True)
    sq = state["quota"]["spaces"].get("shared", {})
    state["quota_shared_target_mib"] = int(sq.get("target_mib", 0) or 0)
    state["quota_shared_action"] = str(sq.get("action", "keep"))
    classes = update_classes(state, delta, backoff)
    acts = apply_actions(state, scopes, backoff, dry_run=dry_run) if do_apply else {
        "demoted_files": 0, "demoted_mib": 0.0, "file_demoted_files": 0,
        "evicted_files": 0, "evicted_mib": 0.0,
        "quota_evicted_files": 0, "quota_evicted_mib": 0.0,
        "pinned_dirs": sum(len(v) for v in (state.get("pinned_dirs") or {}).values()
                           if isinstance(v, dict))}
    state["actions"] = acts
    state["learn_boost_mib"] = learned_boost_mib(state, backoff)
    state["backoff_cap_mib"] = backoff["shared_cap_mib"]
    state["rebalance"] = rebalance_plan()
    summary = {
        "backoff": backoff, "learn_boost_mib": state["learn_boost_mib"],
        "backoff_cap_mib": state["backoff_cap_mib"],
        "rebalance_reclaim_mib": state["rebalance"]["reclaim_mib"],
        "quota": {k: {"action": v.get("action"), "target_mib": v.get("target_mib")}
                  for k, v in state["quota"]["spaces"].items()},
        "quota_reclaim_mib": state["quota"]["reclaim_mib"],
        "actions": acts, "classes": {k: v.get("decision") for k, v in classes.items()},
        "pinned_dirs": sorted("%s:%s" % (s, d) for s, ds in
                              (state.get("pinned_dirs") or {}).items()
                              if isinstance(ds, dict) for d in ds),
        "read_heavy_files": sum(
            1 for s, hs in (state.get("file_heat") or {}).items() if isinstance(hs, dict)
            for r in hs if file_read_heavy(state, s, r, now)),
        "scopes": [s["key"] for s in scopes], "dry_run": bool(dry_run),
    }
    if not dry_run:
        if use_memory_snap:
            _LAST_SNAP = cur  # 守护模式零快照写盘
        elif cur:
            _dump(SNAP, cur)
        # 写盘签名只保留低频关键状态：level / 退避放宽计数 / 配额动作 / 类别决策 / pinned 数。
        # budget（avail 波动）、ewma、actions 计数、quota target 每轮微变，不参与签名；
        # 其余学习数值走 STATE_MIN_WRITE_INTERVAL（1800s）兜底或关键状态变化时随 state 一并落盘。
        sig = json.dumps({
            "b": backoff["level"],
            "rel": int(state.get("backoff_relax_streak", 0) or 0),
            "q": {k: v.get("action") for k, v in sorted(state["quota"]["spaces"].items())},
            "c": {k: v.get("decision") for k, v in sorted(classes.items())},
            "pin": sum(len(v) for v in (state.get("pinned_dirs") or {}).values()
                       if isinstance(v, dict)),
        }, sort_keys=True, ensure_ascii=False)
        now = time.time()
        if sig != _LAST_DUMP_SIG or now - _LAST_STATE_DUMP >= STATE_MIN_WRITE_INTERVAL:
            if save_state(state):
                _LAST_DUMP_SIG = sig
                _LAST_STATE_DUMP = now
        if acts["demoted_files"] or acts["evicted_files"] or acts.get("agg_dirs"):
            log("LEARN level=%s budget=%dMiB total=%dMiB demote=%d(%.1fMiB) agg=%d(%.1fMiB) evict=%d(%.1fMiB)" % (
                backoff["level"], backoff["budget_mib"], backoff["total_ram_disk_mib"],
                acts["demoted_files"], acts["demoted_mib"],
                acts.get("agg_dirs", 0), acts.get("agg_mib", 0.0),
                acts["evicted_files"], acts["evicted_mib"]))
    return summary


def main():
    p = argparse.ArgumentParser()
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--run", action="store_true")
    g.add_argument("--plan", action="store_true")
    g.add_argument("--status", action="store_true")
    g.add_argument("--backoff", action="store_true")
    g.add_argument("--rebalance", action="store_true")
    g.add_argument("--quota", action="store_true")
    g.add_argument("--reset", action="store_true")
    a = p.parse_args()
    if a.run:
        print(json.dumps(run_once(dry_run=False), ensure_ascii=False, indent=2))
        return 0
    if a.plan:
        print(json.dumps(run_once(dry_run=True), ensure_ascii=False, indent=2))
        return 0
    if a.backoff:
        print(json.dumps(backoff_decision(), ensure_ascii=False, indent=2))
        return 0
    if a.rebalance:
        print(json.dumps(rebalance_plan(), ensure_ascii=False, indent=2))
        return 0
    if a.quota:
        print(json.dumps(quota_plan(state=_json(STATE, {}), record=False),
                         ensure_ascii=False, indent=2))
        return 0
    if a.status:
        st = _json(STATE, {})
        print(json.dumps(st if st else {"status": "no_state"}, ensure_ascii=False, indent=2))
        return 0
    for path in (STATE, SNAP):
        try:
            os.unlink(path)
        except OSError:
            pass
    print("RESET learning state (已下沉磁盘文件保留)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
