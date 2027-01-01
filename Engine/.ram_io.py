#!/usr/bin/env python3
"""按天统计每个项目分区的读取/写入数据量（近似，基于快照差分，不依赖 sudo/fs_usage）。

原理（守护进程内每 60s 采样一次，快照仅存内存，不写盘）：
  - 写：新增文件、size 或 mtime 变化 -> 计入写入字节（按当前文件大小）
  - 读：size/mtime 未变但 atime 前进 -> 计入读取字节（每采样周期最多计一次）
仅把按天聚合后的字节数持久化到 ram_io_stats.json（保留 14 天），避免频繁写物理盘。

用法：
  .ram_io.py --tick          单次采样（守护内调用；独立进程首轮仅建基线）
  .ram_io.py --show [--days N]  输出按天/按项目统计 JSON
  .ram_io.py --reset         清空统计
"""
import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from datetime import date, timedelta

try:
    import fcntl
except ImportError:  # pragma: no cover - 非 POSIX 兜底（内存盘本机仅 macOS）
    fcntl = None

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
RAM_HOME = os.environ.get("WB_RAM_HOME", os.path.join(HOME, "Library", "Application Support", "RAMCacheManager"))
STATE = os.environ.get("WB_RAM_IO_STATE",
                       os.path.join(RAM_HOME, "日志", "ram_io_stats.json"))
DAYS_KEEP = 14
DUMP_INTERVAL = 120
MAX_FILES_PER_PROJECT = 30000

_PREV = None
_LAST_DAY = ""
_LAST_DUMP = 0.0
_MEM_STATE = None
_LAST_SAMPLE_TS = None
SPEED_STALE_SEC = 90.0
BACKING_RATE_WINDOW = 15.0
BACKING_EVENT_KEEP = 120.0
# 内核级块设备统计（ram:// 内存盘 ioreg Statistics）高频刷新：
# 采样在内存盘 runtime 文件（不写 SSD），当日聚合节流落盘到 STATE。
KERNEL_RUNTIME = os.environ.get(
    "WB_RAM_IO_KERNEL_RUNTIME",
    os.path.join(os.environ.get("WB_RAM_MNT", "/Volumes/RAMcache"), ".wb_runtime", "ram_io_kernel.json"))
# 内存盘写满（ENOSPC）时 runtime 无法更新会导致实时速率整屏冻结（source=runtime-stale）。
# 备选目录见 _runtime_fallback_dir()：物理盘上的小型 runtime 目录，仅在内存盘写入失败时兜底，正常时零 SSD 写入。
KERNEL_INTERVAL = float(os.environ.get("WB_RAM_IO_KERNEL_INTERVAL", "2"))
KERNEL_RUNTIME_MAX_AGE = float(os.environ.get("WB_RAM_IO_KERNEL_MAX_AGE", "8"))
KERNEL_PERSIST_INTERVAL = float(os.environ.get("WB_RAM_IO_KERNEL_PERSIST_INTERVAL", "15"))
# ioreg 疑似截断（设备表为空或骤减）连续多少轮后判定为真实卷清理并接受新基线；
# 单轮/前 N-1 轮沿用旧基线避免"消失设备重现"全额重计。轮数内差分为 0 只少计不重计。
TRUNCATED_ROUNDS = max(1, int(float(os.environ.get("WB_RAM_IO_TRUNCATED_ROUNDS", "3"))))
_LAST_KERNEL_PERSIST = 0.0
PHYS_KERNEL_RUNTIME = os.path.join(os.path.dirname(KERNEL_RUNTIME), "ram_io_phys_kernel.json")


def _runtime_fallback_dir():
    """兜底 runtime 目录：优先环境变量；否则与 STATE 同根（RAM_HOME/runtime），测试改 STATE 时自动隔离。"""
    d = os.environ.get("WB_RAM_IO_RUNTIME_FALLBACK_DIR")
    if d:
        return d
    st = globals().get("STATE") or os.path.join(RAM_HOME, "日志", "ram_io_stats.json")
    return os.path.join(os.path.dirname(os.path.dirname(st)), "runtime")


def _kernel_runtime_fallback():
    return os.path.join(_runtime_fallback_dir(), "ram_io_kernel.json")


def _phys_runtime_fallback():
    return os.path.join(_runtime_fallback_dir(), "ram_io_phys_kernel.json")


def _reconcile_runtime_fallback(primary, fallback):
    """主 runtime 恢复可写后收回兜底副本并删除备选文件，停止继续在物理盘留副本。

    仅删已存在的备选 json 与残留 tmp；若备选副本更新则先原子迁回主路径。
    """
    try:
        if os.path.isfile(fallback):
            fb = _json(fallback, {})
            pm = _json(primary, {})
            fb_ts = float(fb.get("ts", 0) or 0) if isinstance(fb, dict) else 0.0
            pm_ts = float(pm.get("ts", 0) or 0) if isinstance(pm, dict) else 0.0
            if isinstance(fb, dict) and fb and fb_ts > pm_ts:
                tmp = primary + ".reconcile.%d" % os.getpid()
                try:
                    with open(tmp, "w", encoding="utf-8") as f:
                        json.dump(fb, f, ensure_ascii=False, separators=(",", ":"))
                    os.replace(tmp, primary)
                except OSError:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
            os.unlink(fallback)
        d = os.path.dirname(fallback)
        if os.path.isdir(d):
            for name in os.listdir(d):
                if name.endswith((".tmp", ".tmp.%d" % os.getpid())) or ".tmp." in name:
                    try:
                        os.unlink(os.path.join(d, name))
                    except OSError:
                        pass
    except OSError:
        pass


def _write_runtime_json(primary, fallback, data):
    """优先写内存盘 runtime；失败（内存盘写满 ENOSPC）时才临时写备选目录。
    主路径恢复可写后立即收回并删除备选副本，物理盘不长期留存 runtime。"""
    for fp in (primary, fallback):
        tmp = fp + ".tmp.%d" % os.getpid()
        try:
            os.makedirs(os.path.dirname(fp), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
            os.replace(tmp, fp)
            if fp == primary:
                _reconcile_runtime_fallback(primary, fallback)
            return True
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            continue
    return False


def _read_runtime_json(primary, fallback):
    """读 runtime：内存盘与备选目录各读一份，按 ts 取较新且有效的一份。"""
    a = _json(primary, {})
    b = _json(fallback, {})
    a_ok = isinstance(a, dict) and bool(a)
    b_ok = isinstance(b, dict) and bool(b)
    if a_ok and b_ok:
        return b if float(b.get("ts", 0) or 0) > float(a.get("ts", 0) or 0) else a
    if b_ok:
        return b
    return a if a_ok else {}
# 重启后内存盘 runtime 会被清空，物理盘当日累计必须在 SSD 低频节流留档（约 300B/60s）
# 才能跨同日重启续接，否则当日读写会在重启瞬间归零。
PHYS_KERNEL_PERSIST = os.environ.get("WB_RAM_IO_PHYS_PERSIST",
                                    os.path.join(os.path.dirname(STATE), "ram_io_phys_kernel_persist.json"))
PHYS_KERNEL_PERSIST_INTERVAL = float(os.environ.get("WB_RAM_IO_PHYS_PERSIST_INTERVAL", "15"))
_LAST_PHYS_PERSIST = 0.0
_WAL_MOD = None


def _wal():
    """延迟加载崩溃安全当日 WAL（仅低频落盘时调用）。"""
    global _WAL_MOD
    if _WAL_MOD is None:
        p = os.path.join(HERE, ".ram_daily_stats.py")
        spec = importlib.util.spec_from_file_location("wb_daily_stats_wal", p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _WAL_MOD = mod
    if os.environ.get("WB_RAM_DAILY_WAL"):
        _WAL_MOD.WAL = os.environ["WB_RAM_DAILY_WAL"]
    else:
        # 跟随 STATE 派生 WAL 目录：隔离测试改 STATE 即自动隔离，避免混入宿主真实累计
        _WAL_MOD.WAL = os.path.join(os.path.dirname(STATE), "daily_stats.jsonl")
    _WAL_MOD.LOG_DIR = os.path.dirname(_WAL_MOD.WAL)
    return _WAL_MOD
PHYS_RATE_WINDOW = 12.0
PHYS_RUNTIME_MAX_AGE = 20.0

IOREG = "/usr/sbin/ioreg"
# ram:// 虚拟盘 IOMedia 名称随系统语言本地化：中文「Apple 读/写 Media」/ 英文「Apple Read/Write Media」
RAM_MEDIA_RE = re.compile(r"^Apple\s+(?:读/写|Read/Write)\s+Media$", re.IGNORECASE)


def is_ram_media(name):
    """按语言无关名称判定 ram:// 内存盘，避免中英文系统把内存盘误计入物理盘。"""
    return bool(RAM_MEDIA_RE.match((name or "").strip()))


def parse_physical_disk_stats(text):
    """解析 ioreg IOBlockStorageDriver 输出，汇总真实物理盘累计读/写字节。

    每个 +=-o IOBlockStorageDriver 顶层块对应一个块设备；`Apple 读/写 Media`
    （英文系统 `Apple Read/Write Media`）为 ram:// 虚拟盘，必须排除，避免把内存盘
    写入误报成物理盘写入。
    """
    read_bytes = 0
    write_bytes = 0
    disks = 0
    blocks = []
    cur = None
    for line in (text or "").splitlines():
        if line.startswith("+-o IOBlockStorageDriver"):
            if cur is not None:
                blocks.append(cur)
            cur = [line]
        elif cur is not None:
            cur.append(line)
    if cur is not None:
        blocks.append(cur)
    for b in blocks:
        body = "\n".join(b)
        m = re.search(r"\+-o\s+(.+?)\s+<class IOMedia", body)
        if not m or is_ram_media(m.group(1)):
            continue
        w = re.search(r'"Bytes \(Write\)"=(\d+)', body)
        r = re.search(r'"Bytes \(Read\)"=(\d+)', body)
        if not w:
            continue
        disks += 1
        write_bytes += int(w.group(1))
        if r:
            read_bytes += int(r.group(1))
    return {"ok": disks > 0, "disks": disks, "read_bytes": read_bytes,
            "write_bytes": write_bytes}


def parse_ram_disk_stats(text):
    """解析 ioreg IOBlockStorageDriver，仅汇总内存盘（Apple 读/写 / Read/Write Media）统计。

    返回 {ok, disks, devices:{id:[read_bytes, write_bytes]}, read_bytes, write_bytes}。
    物理 SSD 盘（媒体名不匹配 ram:// 名称）不计入。
    """
    blocks = []
    cur = None
    for line in (text or "").splitlines():
        if line.startswith("+-o IOBlockStorageDriver"):
            if cur is not None:
                blocks.append(cur)
            cur = [line]
        elif cur is not None:
            cur.append(line)
    if cur is not None:
        blocks.append(cur)
    devices = {}
    total_r = 0
    total_w = 0
    for b in blocks:
        body = "\n".join(b)
        m = re.search(r"\+-o\s+(Apple\s+(?:读/写|Read/Write)\s+Media)\s+<class IOMedia, id (0x[0-9a-fA-F]+)",
                      body, re.IGNORECASE)
        if not m or not is_ram_media(m.group(1)):
            continue
        wr = re.search(r'"Bytes \(Write\)"=(\d+)', body)
        rd = re.search(r'"Bytes \(Read\)"=(\d+)', body)
        if not wr:
            continue
        dev = m.group(2)
        w = int(wr.group(1))
        r = int(rd.group(1)) if rd else 0
        devices[dev] = [r, w]
        total_r += r
        total_w += w
    return {"ok": bool(devices), "disks": len(devices), "devices": devices,
            "read_bytes": total_r, "write_bytes": total_w}


def _kernel_ioreg():
    """读取一次 ioreg 的 IOBlockStorageDriver 输出（约 30~40ms，只读内核属性）。"""
    if not os.path.isfile(IOREG):
        return ""
    try:
        r = subprocess.run([IOREG, "-r", "-c", "IOBlockStorageDriver", "-w", "0"],
                           capture_output=True, text=True, timeout=8)
        return r.stdout if r.returncode == 0 else ""
    except Exception:
        return ""


def _kernel_runtime_path():
    return KERNEL_RUNTIME


def _kernel_state_path():
    return STATE


def _kernel_lock():
    """轻量文件锁（保证守护与 helper 并发不会重复累计）；内存盘写满打不开锁文件时改用备选目录锁。"""
    for lp in (_kernel_runtime_path() + ".lock", _kernel_runtime_fallback() + ".lock"):
        try:
            os.makedirs(os.path.dirname(lp), exist_ok=True)
            f = open(lp, "a+")
        except OSError:
            continue
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f
        except Exception:
            try:
                f.close()
            except OSError:
                pass
            return None
    return None


def _kernel_estimate_today(now):
    """迁移用：旧快照差分口径的当日估算总量（字节），仅首次切内核口径时作为基数。"""
    day = time.strftime("%F", time.localtime(now))
    try:
        state = _json(_kernel_state_path(), {})
        bucket = (state.get("days") or {}).get(day) or {}
        r = sum(int(v.get("r", 0) or 0) for v in bucket.values() if isinstance(v, dict))
        w = sum(int(v.get("w", 0) or 0) for v in bucket.values() if isinstance(v, dict))
        return r, w
    except Exception:
        return 0, 0


def _kernel_write_runtime(now, day, today_r, today_w, rate_r, rate_w, devices):
    fp = _kernel_runtime_path()
    data = {
        "ts": float(now),
        "day": day,
        "today_r": int(today_r),
        "today_w": int(today_w),
        "today_read_mib": round(today_r / 1048576.0, 2),
        "today_write_mib": round(today_w / 1048576.0, 2),
        "read_rate_mibps": round(rate_r / 1048576.0, 3),
        "write_rate_mibps": round(rate_w / 1048576.0, 3),
        "devices": devices,
        "source": "ioreg-kernel",
    }
    return _write_runtime_json(fp, _kernel_runtime_fallback(), data)


def kernel_sample(now=None, raw=None, force_persist=False):
    """内核级采样：读 ioreg ram:// 块设备累计读写字节，计算今日累计与实时速度。

    - 每台内存盘块设备按 IOMedia id 分别做差分；设备计数回退按重置处理（从新值起算）
    - 首次切换口径：沿用当日旧快照估算总量作为起始基数，保证累计不回落
    - 运行时摘要写内存盘 runtime（高频零 SSD 写入）；当日汇总节流写 STATE
    """
    global _LAST_KERNEL_PERSIST
    now = now if now is not None else time.time()
    lock = _kernel_lock()
    if lock is None:
        return kernel_summary(now=now)
    try:
        text = raw if raw is not None else _kernel_ioreg()
        # 复用同一次 ioreg 输出采物理盘（零额外 ioreg 开销）；runtime 写内存盘不写 SSD
        try:
            physical_kernel_sample(now=now, raw=text)
        except Exception:
            pass
        cur = parse_ram_disk_stats(text)
        devices = cur.get("devices") or {}
        day = time.strftime("%F", time.localtime(now))
        state = _state()
        ks = state.get("kernel") if isinstance(state.get("kernel"), dict) else None
        # ioreg 偶发失败/空输出或输出被截断：本轮解析出的设备表为空或数量骤减。
        # 若照常写回，下一轮会把消失的设备当作"新设备"按累计值全额重计一次
        # （空表全额重计 ~9GiB，2027-01-01 生产实测 02:46:31 跳变 +9253MiB 即此根因）。
        # 防御：疑似截断轮次沿用上一轮设备基线，本轮差分自然为 0；连续
        # TRUNCATED_ROUNDS 轮仍未恢复则判定为真实卷清理，接受新基线自愈
        # （真实清理掉的设备不会重现，接受后差分正常、不重复计）。
        # 计数持久化在 ks（跨守护/helper 进程共享），跨日归零时随新 ks 重置。
        prev_baseline = (ks or {}).get("devices") if isinstance((ks or {}).get("devices"), dict) else {}
        _trunc = int((ks or {}).get("truncated_rounds", 0) or 0)
        if not devices and prev_baseline:
            _trunc += 1
            if _trunc < TRUNCATED_ROUNDS:
                devices = dict(prev_baseline)
        elif prev_baseline and len(devices) * 2 <= len(prev_baseline):
            _trunc += 1
            if _trunc < TRUNCATED_ROUNDS:
                devices = dict(prev_baseline)
        else:
            _trunc = 0
        # 重启/并发恢复：内存盘 runtime（最新 2s 摘要）比节流落盘的 STATE 更新时，先接续 runtime，
        # 避免守护重启后把上次落盘以来的增量重复计入
        try:
            rt = _read_runtime_json(_kernel_runtime_path(), _kernel_runtime_fallback())
            rts = float(rt.get("ts", 0) or 0) if isinstance(rt, dict) else 0.0
        except Exception:
            rt, rts = {}, 0.0
        if isinstance(rt, dict) and rt.get("day") == day and rts > float((ks or {}).get("ts", 0) or 0):
            ks = {"day": day, "today_r": int(rt.get("today_r", 0) or 0),
                  "today_w": int(rt.get("today_w", 0) or 0),
                  "today_mib_r": 0, "devices": rt.get("devices") if isinstance(rt.get("devices"), dict) else {},
                  "ts": rts, "rate_r": 0.0, "rate_w": 0.0,
                  "carried_estimates": bool((ks or {}).get("carried_estimates"))}
            try:
                merged = _wal().merge_max("ram_kernel", ks, ("today_r", "today_w"), day=day)
                ks["today_r"], ks["today_w"] = int(merged["today_r"]), int(merged["today_w"])
            except Exception:
                pass
        if not ks or not ks.get("day"):
            est_r, est_w = _kernel_estimate_today(now)
            ks = {"day": day, "today_r": int(est_r), "today_w": int(est_w),
                  "devices": devices, "ts": float(now),
                  "rate_r": 0.0, "rate_w": 0.0, "carried_estimates": True}
            try:
                merged = _wal().merge_max("ram_kernel", ks, ("today_r", "today_w"), day=day)
                ks["today_r"], ks["today_w"] = int(merged["today_r"]), int(merged["today_w"])
            except Exception:
                pass
        elif ks.get("day") != day:
            ks = {"day": day, "today_r": 0, "today_w": 0,
                  "devices": devices, "ts": float(now),
                  "rate_r": 0.0, "rate_w": 0.0, "carried_estimates": False}
            # 跨日零点后守护重启/STATE 滞后时，当日 WAL 已有记录，接续避免回落
            try:
                merged = _wal().merge_max("ram_kernel", ks, ("today_r", "today_w"), day=day)
                ks["today_r"], ks["today_w"] = int(merged["today_r"]), int(merged["today_w"])
            except Exception:
                pass
        else:
            prev_dev = ks.get("devices") if isinstance(ks.get("devices"), dict) else {}
            delta_r = 0
            delta_w = 0
            for dev, pair in devices.items():
                try:
                    cr, cw = int(pair[0]), int(pair[1])
                except (TypeError, ValueError, IndexError):
                    continue
                p = prev_dev.get(dev)
                if p is None:
                    delta_r += cr
                    delta_w += cw
                    continue
                try:
                    pr, pw = int(p[0]), int(p[1])
                except (TypeError, ValueError, IndexError):
                    pr, pw = 0, 0
                delta_r += (cr - pr) if cr >= pr else cr
                delta_w += (cw - pw) if cw >= pw else cw
            prev_ts = float(ks.get("ts", 0) or 0)
            dt = now - prev_ts if prev_ts > 0 else 0.0
            if dt > 0 and dt <= KERNEL_INTERVAL * 15:
                rate_r = delta_r / dt
                rate_w = delta_w / dt
            else:
                rate_r = 0.0
                rate_w = 0.0
            ks["today_r"] = int(ks.get("today_r", 0) or 0) + delta_r
            ks["today_w"] = int(ks.get("today_w", 0) or 0) + delta_w
            ks["devices"] = devices
            ks["ts"] = float(now)
            ks["rate_r"] = float(rate_r)
            ks["rate_w"] = float(rate_w)
        ks["today_mib_r"] = round(int(ks.get("today_r", 0) or 0) / 1048576.0, 2)
        ks["today_mib_w"] = round(int(ks.get("today_w", 0) or 0) / 1048576.0, 2)
        ks["truncated_rounds"] = _trunc
        ks["updated"] = time.strftime("%F %T", time.localtime(now))
        ks["source"] = "ioreg-kernel"
        state["kernel"] = ks
        _kernel_write_runtime(now, day, ks["today_r"], ks["today_w"],
                              ks.get("rate_r", 0.0), ks.get("rate_w", 0.0), devices)
        if force_persist or (now - _LAST_KERNEL_PERSIST >= KERNEL_PERSIST_INTERVAL):
            # WAL 先于 state 落盘并 fsync：崩溃时两者取最大值，当日累计不回退
            try:
                _wal().record("ram_kernel", {"today_r": ks["today_r"], "today_w": ks["today_w"]},
                              day=day, ts=now)
            except Exception:
                pass
            if _dump(_kernel_state_path(), state):
                _LAST_KERNEL_PERSIST = now
        return kernel_summary(now=now)
    finally:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            lock.close()
        except Exception:
            pass


def kernel_summary(now=None, read_state=False):
    """读取内核级今日累计与实时速度（优先内存盘 runtime；过期/缺失回退 state）。"""
    now = now if now is not None else time.time()
    data = {} if read_state else _read_runtime_json(_kernel_runtime_path(), _kernel_runtime_fallback())
    day = time.strftime("%F", time.localtime(now))
    if not data:
        try:
            ks = (_json(_kernel_state_path(), {}).get("kernel") or {})
        except Exception:
            ks = {}
        if isinstance(ks, dict) and ks.get("day") == day:
            return {"available": True,
                    "today_read_mib": round(int(ks.get("today_r", 0) or 0) / 1048576.0, 2),
                    "today_write_mib": round(int(ks.get("today_w", 0) or 0) / 1048576.0, 2),
                    "read_rate_mibps": 0.0, "write_rate_mibps": 0.0,
                    "ts": float(ks.get("ts", 0) or 0), "source": "state"}
        return {"available": False, "today_read_mib": 0.0, "today_write_mib": 0.0,
                "read_rate_mibps": 0.0, "write_rate_mibps": 0.0, "ts": 0.0}
    try:
        ts = float(data.get("ts", 0) or 0)
    except (TypeError, ValueError):
        ts = 0.0
    if data.get("day") != day:
        return {"available": False, "today_read_mib": 0.0, "today_write_mib": 0.0,
                "read_rate_mibps": 0.0, "write_rate_mibps": 0.0, "ts": ts}
    if ts <= 0 or now - ts > max(KERNEL_RUNTIME_MAX_AGE, 15):
        return {"available": True,
                "today_read_mib": float(data.get("today_read_mib", 0.0) or 0.0),
                "today_write_mib": float(data.get("today_write_mib", 0.0) or 0.0),
                "read_rate_mibps": 0.0, "write_rate_mibps": 0.0,
                "ts": ts, "source": "runtime-stale"}
    return {"available": True,
            "today_read_mib": float(data.get("today_read_mib", 0.0) or 0.0),
            "today_write_mib": float(data.get("today_write_mib", 0.0) or 0.0),
            "read_rate_mibps": float(data.get("read_rate_mibps", 0.0) or 0.0),
            "write_rate_mibps": float(data.get("write_rate_mibps", 0.0) or 0.0),
            "ts": ts, "source": str(data.get("source", "ioreg-kernel"))}


def kernel_runtime_fresh(now=None):
    now = now if now is not None else time.time()
    try:
        d = _read_runtime_json(_kernel_runtime_path(), _kernel_runtime_fallback())
        return bool(d) and now - float(d.get("ts", 0) or 0) <= KERNEL_RUNTIME_MAX_AGE \
            and d.get("day") == time.strftime("%F", time.localtime(now))
    except Exception:
        return False


def diskio():
    """返回真实物理盘累计读/写字节（供控件计算今日总量与实时速率）。"""
    if not os.path.isfile(IOREG):
        return {"ok": False, "disks": 0, "read_bytes": 0, "write_bytes": 0,
                "error": "ioreg missing"}
    try:
        r = subprocess.run([IOREG, "-r", "-c", "IOBlockStorageDriver", "-w", "0"],
                           capture_output=True, text=True, timeout=8)
    except Exception as e:
        return {"ok": False, "disks": 0, "read_bytes": 0, "write_bytes": 0,
                "error": repr(e)}
    if r.returncode != 0:
        return {"ok": False, "disks": 0, "read_bytes": 0, "write_bytes": 0,
                "error": (r.stderr or "").strip()[:200]}
    return parse_physical_disk_stats(r.stdout)


def _boot_time():
    """系统开机时间（秒级 Unix 时间戳）；失败返回 0。"""
    try:
        out = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.boottime"],
                             capture_output=True, text=True, timeout=3).stdout
        m = re.search(r"sec\s*=\s*(\d+)", out)
        return float(m.group(1)) if m else 0.0
    except Exception:
        return 0.0


def _phys_persist_file():
    """物理盘当日累计的 SSD 留档路径（随 STATE 变化，便于测试隔离）。"""
    return os.path.join(os.path.dirname(STATE), "ram_io_phys_kernel_persist.json")


def _phys_same_boot(rec, boot):
    """runtime 留档是否属于当前开机；老数据无 boot_ts 时兼容放行。"""
    bt = float((rec or {}).get("boot_ts", 0) or 0)
    return not bt or not boot or abs(bt - boot) <= 2


def physical_kernel_sample(now=None, raw=None, force_persist=False):
    """物理盘内核级累计采样（单次 ioreg，由 kernel_sample 每 2s 复用）。

    今日累计基线：
      - 今日开机（kern.boottime 落在今天）：基线=0，今日=内核自开机累计 + 同日重启前留档；
        IOKit 累计在重启时归零，SSD 低频留档接续重启前当日数据，避免重启后丢失。
      - 跨日未重启：以上一日最后一次累计为今日基线，零点连续不丢。
    速率：最近 PHYS_RATE_WINDOW 秒滑动窗口，避免 2s 单点抖动/App Nap 归零。
    """
    global _LAST_PHYS_PERSIST
    now = now if now is not None else time.time()
    text = raw if raw is not None else _kernel_ioreg()
    ph = parse_physical_disk_stats(text)
    if not ph.get("ok"):
        return {"ok": False, "disks": 0, "read_bytes": 0, "write_bytes": 0}
    cum_r, cum_w = int(ph["read_bytes"]), int(ph["write_bytes"])
    day = time.strftime("%F", time.localtime(now))
    boot = _boot_time()
    boot_today = bool(boot and time.strftime("%F", time.localtime(boot)) == day)
    prev = _read_runtime_json(PHYS_KERNEL_RUNTIME, _phys_runtime_fallback())
    disk_prev = _json(_phys_persist_file(), {})
    valid_prev = (isinstance(prev, dict) and prev.get("day") == day
                  and _phys_same_boot(prev, boot)
                  and int(prev.get("read_bytes", 0) or 0) <= cum_r
                  and int(prev.get("write_bytes", 0) or 0) <= cum_w)
    carry_r = carry_w = 0
    if valid_prev:
        start_r = int(prev.get("start_r", 0) or 0)
        start_w = int(prev.get("start_w", 0) or 0)
        carry_r = int(prev.get("carry_r", 0) or 0)
        carry_w = int(prev.get("carry_w", 0) or 0)
        samples = prev.get("samples") if isinstance(prev.get("samples"), list) else []
        samples.append([float(now), cum_r, cum_w])
        cutoff = now - PHYS_RATE_WINDOW
        samples = [s for s in samples
                   if isinstance(s, list) and len(s) >= 3 and float(s[0]) >= cutoff]
    else:
        # 今日开机从 0 起；同日重启或同开机内内存盘 runtime 丢失均从 SSD 留档续接
        if boot_today:
            start_r, start_w = 0, 0
            if isinstance(disk_prev, dict) and disk_prev.get("day") == day and boot:
                prev_boot = float(disk_prev.get("boot_ts", 0) or 0)
                if prev_boot and prev_boot < boot - 2:
                    # 同日重启：ioreg 自开机归零，直接接续重启前当日累计
                    carry_r = int(disk_prev.get("today_r", 0) or 0)
                    carry_w = int(disk_prev.get("today_w", 0) or 0)
                elif (_phys_same_boot(disk_prev, boot)
                      and int(disk_prev.get("read_bytes", 0) or 0) <= cum_r
                      and int(disk_prev.get("write_bytes", 0) or 0) <= cum_w):
                    # 同一次开机内内存盘被卸载/重建导致 runtime 丢失：
                    # disk_prev 记录了当日累计与自开机基线，反推 carry，避免覆盖成小值丢全天数据
                    p_cum_r = int(disk_prev.get("read_bytes", 0) or 0)
                    p_cum_w = int(disk_prev.get("write_bytes", 0) or 0)
                    p_start_r = int(disk_prev.get("start_r", 0) or 0)
                    p_start_w = int(disk_prev.get("start_w", 0) or 0)
                    carry_r = max(0, int(disk_prev.get("today_r", 0) or 0)
                                  - max(0, p_cum_r - p_start_r))
                    carry_w = max(0, int(disk_prev.get("today_w", 0) or 0)
                                  - max(0, p_cum_w - p_start_w))
        elif (isinstance(prev, dict) and prev.get("day")
              and int(prev.get("read_bytes", 0) or 0) <= cum_r
              and int(prev.get("write_bytes", 0) or 0) <= cum_w):
            start_r, start_w = int(prev.get("read_bytes", 0) or 0), int(prev.get("write_bytes", 0) or 0)
        elif (isinstance(disk_prev, dict) and disk_prev.get("day")
              and int(disk_prev.get("read_bytes", 0) or 0) <= cum_r
              and int(disk_prev.get("write_bytes", 0) or 0) <= cum_w
              and _phys_same_boot(disk_prev, boot)):
            if disk_prev.get("day") == day:
                # 同一开机、同一日内内存盘 runtime 丢失（如内存卷重建）：沿用留档里的
                # 当日基线与 carry，不能把 start 重置为上次累计（否则增量远小于 WAL
                # 已记值，WAL max 会永久冻结）；旧版留档缺字段时退回上次累计。
                start_r = int(disk_prev.get("start_r", disk_prev.get("read_bytes", 0)) or 0)
                start_w = int(disk_prev.get("start_w", disk_prev.get("write_bytes", 0)) or 0)
                carry_r = int(disk_prev.get("carry_r", 0) or 0)
                carry_w = int(disk_prev.get("carry_w", 0) or 0)
            else:
                # 跨日（未重启）且 runtime 缺失：以上一日末次累计为今日基线
                start_r, start_w = int(disk_prev.get("read_bytes", 0) or 0), int(disk_prev.get("write_bytes", 0) or 0)
        else:
            start_r, start_w = cum_r, cum_w
        samples = [[float(now), cum_r, cum_w]]
    rate_r = rate_w = 0.0
    if len(samples) >= 2:
        first = samples[0]
        dt = float(now) - float(first[0])
        if dt >= 1.0:
            inst_r = max(0, cum_r - int(first[1])) / dt
            inst_w = max(0, cum_w - int(first[2])) / dt
            # EMA 平滑（第 3 个样本起）：突发有响应，短暂无写不会突然归 0
            if valid_prev and len(samples) >= 3 and float(prev.get("ts", 0) or 0) > 0:
                pr = float(prev.get("rate_bytes_r", inst_r) or 0)
                pw = float(prev.get("rate_bytes_w", inst_w) or 0)
                rate_r = 0.55 * pr + 0.45 * inst_r
                rate_w = 0.55 * pw + 0.45 * inst_w
            else:
                rate_r, rate_w = inst_r, inst_w
    today_r = carry_r + max(0, cum_r - start_r)
    today_w = carry_w + max(0, cum_w - start_w)
    try:
        # WAL 单调兜底：SSD 留档与 RAM runtime 同时损坏/滞后时恢复当日累计
        merged = _wal().merge_max("phys_kernel", {"today_r": today_r, "today_w": today_w},
                                  ("today_r", "today_w"), day=day)
        today_r, today_w = int(merged["today_r"]), int(merged["today_w"])
    except Exception:
        pass
    out = {
        "ok": True, "disks": int(ph["disks"]),
        "read_bytes": cum_r, "write_bytes": cum_w,
        "today_read_mib": round(today_r / 1048576.0, 2),
        "today_write_mib": round(today_w / 1048576.0, 2),
        "read_rate_mibps": round(rate_r / 1048576.0, 3),
        "write_rate_mibps": round(rate_w / 1048576.0, 3),
        "rate_bytes_r": rate_r, "rate_bytes_w": rate_w,
        "boot_today": boot_today, "day": day, "ts": float(now), "boot_ts": boot,
        "start_r": start_r, "start_w": start_w,
        "carry_r": carry_r, "carry_w": carry_w,
        "samples": samples[-12:], "source": "ioreg-phys-kernel",
    }
    _write_runtime_json(PHYS_KERNEL_RUNTIME, _phys_runtime_fallback(), out)
    # 崩溃安全 WAL + 低频 SSD 留档：重启后接续当日累计
    if force_persist or now - _LAST_PHYS_PERSIST >= PHYS_KERNEL_PERSIST_INTERVAL:
        try:
            _wal().record("phys_kernel", {"today_r": today_r, "today_w": today_w},
                          day=day, ts=now)
        except Exception:
            pass
        rec = {"day": day, "boot_ts": boot, "today_r": today_r, "today_w": today_w,
               "read_bytes": cum_r, "write_bytes": cum_w,
               "start_r": start_r, "start_w": start_w,
               "carry_r": carry_r, "carry_w": carry_w, "ts": float(now)}
        try:
            pp = _phys_persist_file()
            # 同日同开机单调保护：内存盘 runtime 丢失瞬间不得用偏小值覆盖全天累计
            same_boot_prev = (isinstance(disk_prev, dict) and disk_prev.get("day") == day
                              and _phys_same_boot(disk_prev, boot))
            smaller = (same_boot_prev and (today_r < int(disk_prev.get("today_r", 0) or 0)
                                          or today_w < int(disk_prev.get("today_w", 0) or 0)))
            # 多进程（apps 守护 + HUD 面板）共享同一留档，按文件 mtime 去重
            if smaller or (not force_persist and os.path.exists(pp)
                           and time.time() - os.path.getmtime(pp) < PHYS_KERNEL_PERSIST_INTERVAL):
                _LAST_PHYS_PERSIST = now
            else:
                os.makedirs(os.path.dirname(pp), exist_ok=True)
                tmp = pp + ".tmp.%d" % os.getpid()
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(rec, f, ensure_ascii=False, separators=(",", ":"))
                os.replace(tmp, pp)
            _LAST_PHYS_PERSIST = now
        except OSError:
            pass
    return out


def physical_kernel_summary(now=None):
    """读取物理盘内核 runtime 摘要；过期时速率归 0，累计仍保留。

    内存盘 runtime 在重启后清空：回退读 SSD 当日留档，避免面板在守护首次采样前闪 0。
    """
    now = now if now is not None else time.time()
    day = time.strftime("%F", time.localtime(now))
    d = _read_runtime_json(PHYS_KERNEL_RUNTIME, _phys_runtime_fallback())
    fallback = False
    if not isinstance(d, dict) or not d.get("ok") or d.get("day") != day:
        d = _json(_phys_persist_file(), {})
        fallback = True
    base = {"ok": False, "disks": 0, "read_bytes": 0, "write_bytes": 0,
            "today_read_mib": 0.0, "today_write_mib": 0.0,
            "read_rate_mibps": 0.0, "write_rate_mibps": 0.0}
    if not isinstance(d, dict) or d.get("day") != day or (fallback and "today_r" not in d):
        return base
    fresh = (not fallback) and now - float(d.get("ts", 0) or 0) <= PHYS_RUNTIME_MAX_AGE
    tr = float(d.get("today_r", 0) or 0) if fallback else float(d.get("today_read_mib", 0) or 0)
    tw = float(d.get("today_w", 0) or 0) if fallback else float(d.get("today_write_mib", 0) or 0)
    return {
        "ok": True, "disks": int(d.get("disks", 0)),
        "read_bytes": int(d.get("read_bytes", 0)), "write_bytes": int(d.get("write_bytes", 0)),
        "today_read_mib": round(tr / 1048576.0, 2) if fallback else tr,
        "today_write_mib": round(tw / 1048576.0, 2) if fallback else tw,
        "read_rate_mibps": float(d.get("read_rate_mibps", 0) or 0) if fresh else 0.0,
        "write_rate_mibps": float(d.get("write_rate_mibps", 0) or 0) if fresh else 0.0,
        "boot_today": bool(d.get("boot_today")), "ts": float(d.get("ts", 0) or 0),
        "fresh": fresh, "source": str(d.get("source", "ioreg-phys-kernel")),
        # 本次开机累计（与当日累计区分：同日重启后 today_* 会接续重启前数据，
        # 面板若只看 today_* 容易误判为「刚开机就写了几十 GiB」）
        "since_boot_read_mib": round(int(d.get("read_bytes", 0) or 0) / 1048576.0, 2)
        if _phys_same_boot(d, _boot_time()) else 0.0,
        "since_boot_write_mib": round(int(d.get("write_bytes", 0) or 0) / 1048576.0, 2)
        if _phys_same_boot(d, _boot_time()) else 0.0,
    }


def _backing_path():
    """内存盘 <-> 真实磁盘 backing 双向流量按天聚合文件路径。"""
    p = os.environ.get("WB_RAM_BACKING_IO_STATE")
    if p:
        return p
    return os.path.join(os.path.dirname(STATE), "ram_backing_io.json")


def _backing_meta(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("days"), dict):
            return d
    except Exception:
        pass
    return default if default is not None else {"days": {}}


def record_backing(ram_to_disk=0, disk_to_ram=0, now=None, path=None, source=""):
    """记录内存盘↔真实磁盘搬运字节（RAM→盘：回写/下沉；盘→RAM：恢复/回灌）。

    采用短锁 + 读改写 + 原子替换，多守护进程并发调用安全；仅在有流量时写盘。
    source 标记来源（如 social:flush_root / writeback:flush_target / learn:apply_actions），
    随最近 120s 事件窗口保存，供诊断“谁在写真实磁盘”。
    """
    to_disk = int(ram_to_disk or 0)
    to_ram = int(disk_to_ram or 0)
    if to_disk <= 0 and to_ram <= 0:
        return False
    now = now if now is not None else time.time()
    day = time.strftime("%F", time.localtime(now))
    fp = path or _backing_path()
    lock_path = fp + ".lock"
    try:
        os.makedirs(os.path.dirname(fp), exist_ok=True)
        lf = open(lock_path, "a+")
    except OSError:
        return False
    try:
        if fcntl:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        state = _backing_meta(fp)
        days = state.setdefault("days", {})
        cutoff = (date.fromisoformat(day) - timedelta(days=DAYS_KEEP)).isoformat()
        for k in list(days.keys()):
            if not isinstance(k, str) or k < cutoff:
                del days[k]
        rec = days.setdefault(day, {"to_disk": 0, "from_disk": 0})
        rec["to_disk"] = int(rec.get("to_disk", 0) or 0) + to_disk
        rec["from_disk"] = int(rec.get("from_disk", 0) or 0) + to_ram
        # 最近事件滑动窗口（供实时速度计算；仅保留 120 秒，文件体积有界）
        events = state.get("events") if isinstance(state.get("events"), list) else []
        src = str(source or "")[:64]
        events.append([float(now), to_disk, to_ram, src])
        cut = float(now) - BACKING_EVENT_KEEP
        state["events"] = [e for e in events if isinstance(e, list) and len(e) >= 3
                           and float(e[0]) >= cut and float(e[0]) <= float(now) + 5]
        state["updated"] = time.strftime("%F %T", time.localtime(now))
        ok = _dump(fp, state)
        if fcntl:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
        return ok
    except Exception:
        return False
    finally:
        try:
            lf.close()
        except OSError:
            pass


def backing_today(now=None, path=None):
    """今日内存盘↔真实磁盘搬运：(RAM→盘 MiB, 盘→RAM MiB)。"""
    now = now if now is not None else time.time()
    day = time.strftime("%F", time.localtime(now))
    fp = path or _backing_path()
    state = _backing_meta(fp)
    rec = (state.get("days") or {}).get(day) or {}
    return {
        "to_disk_mib": round(int(rec.get("to_disk", 0) or 0) / 1048576.0, 2),
        "from_disk_mib": round(int(rec.get("from_disk", 0) or 0) / 1048576.0, 2),
    }


def backing_rate(now=None, window=None, path=None):
    """内存盘↔真实磁盘实时速度（最近 window 秒滑动事件窗口，MiB/s）。"""
    now = now if now is not None else time.time()
    win = float(window if window is not None else BACKING_RATE_WINDOW)
    if win <= 0:
        win = BACKING_RATE_WINDOW
    fp = path or _backing_path()
    state = _backing_meta(fp)
    to_disk = 0
    from_disk = 0
    for e in (state.get("events") or []):
        try:
            t = float(e[0])
            td = int(e[1])
            fr = int(e[2])
        except (TypeError, ValueError, IndexError):
            continue
        if 0 <= now - t <= win:
            to_disk += td
            from_disk += fr
    return {
        "to_disk_mibps": round(to_disk / win / 1048576.0, 3),
        "from_disk_mibps": round(from_disk / win / 1048576.0, 3),
    }


def backing_sources(now=None, window=300.0, path=None):
    """最近 window 秒 backing 搬运按来源聚合（MiB）；旧 3 元素事件归为 unknown。"""
    now = now if now is not None else time.time()
    win = float(window if window is not None else 300.0)
    if win <= 0:
        win = 300.0
    state = _backing_meta(path or _backing_path())
    agg = {}
    for e in (state.get("events") or []):
        try:
            t = float(e[0])
            td = int(e[1])
            fr = int(e[2])
            src = str(e[3]) if len(e) >= 4 and e[3] else "unknown"
        except (TypeError, ValueError, IndexError):
            continue
        if now - t > win or now - t < -5:
            continue
        rec = agg.setdefault(src, {"to_disk": 0, "from_disk": 0})
        rec["to_disk"] += td
        rec["from_disk"] += fr
    return {k: {"to_disk_mib": round(v["to_disk"] / 1048576.0, 3),
                "from_disk_mib": round(v["from_disk"] / 1048576.0, 3)}
            for k, v in sorted(agg.items(), key=lambda kv: -(kv[1]["to_disk"] + kv[1]["from_disk"]))}


def backing_history(days=7, now=None, path=None):
    now = now if now is not None else time.time()
    fp = path or _backing_path()
    state = _backing_meta(fp)
    all_days = state.get("days") or {}
    keys = sorted(all_days.keys())[-max(1, int(days)):]
    out = {}
    for k in keys:
        rec = all_days.get(k) or {}
        out[k] = {
            "to_disk_mib": round(int(rec.get("to_disk", 0) or 0) / 1048576.0, 2),
            "from_disk_mib": round(int(rec.get("from_disk", 0) or 0) / 1048576.0, 2),
        }
    return out


# ---------- 显存盘 <-> 真实磁盘搬运（显存⇄盘，与内存盘⇄盘同构的按天聚合） ----------

def _vram_backing_path():
    """显存盘 <-> 真实磁盘搬运按天聚合文件路径（与 ram_backing_io.json 同目录）。"""
    p = os.environ.get("WB_RAM_VRAM_BACKING_IO_STATE")
    if p:
        return p
    return os.path.join(os.path.dirname(STATE), "ram_vram_backing_io.json")


def record_vram_backing(vram_to_disk=0, disk_to_vram=0, now=None, path=None, source=""):
    """记录显存盘↔真实磁盘搬运字节（显存→盘：回写/下沉/恢复；盘→显存：迁入/灌注/归档）。

    与 record_backing 同构：短锁 + 读改写 + 原子替换，多守护进程并发调用安全；
    仅在有流量时写盘。source 标记来源（tier:migrate / tier:restore / tier:social_merge /
    social:direct_in / social:in / build_hot:embed / build_hot:flush / vramlogtier:*）。
    只统计与真实物理盘之间的搬运：内存盘(RAM)参与的中转（RAM→显存 / 显存→RAM）不计入。
    """
    to_disk = int(vram_to_disk or 0)
    to_vram = int(disk_to_vram or 0)
    if to_disk <= 0 and to_vram <= 0:
        return False
    now = now if now is not None else time.time()
    day = time.strftime("%F", time.localtime(now))
    fp = path or _vram_backing_path()
    lock_path = fp + ".lock"
    try:
        os.makedirs(os.path.dirname(fp), exist_ok=True)
        lf = open(lock_path, "a+")
    except OSError:
        return False
    try:
        if fcntl:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        state = _backing_meta(fp)
        days = state.setdefault("days", {})
        cutoff = (date.fromisoformat(day) - timedelta(days=DAYS_KEEP)).isoformat()
        for k in list(days.keys()):
            if not isinstance(k, str) or k < cutoff:
                del days[k]
        rec = days.setdefault(day, {"to_disk": 0, "from_disk": 0})
        rec["to_disk"] = int(rec.get("to_disk", 0) or 0) + to_disk
        rec["from_disk"] = int(rec.get("from_disk", 0) or 0) + to_vram
        events = state.get("events") if isinstance(state.get("events"), list) else []
        src = str(source or "")[:64]
        events.append([float(now), to_disk, to_vram, src])
        cut = float(now) - BACKING_EVENT_KEEP
        state["events"] = [e for e in events if isinstance(e, list) and len(e) >= 3
                           and float(e[0]) >= cut and float(e[0]) <= float(now) + 5]
        state["updated"] = time.strftime("%F %T", time.localtime(now))
        ok = _dump(fp, state)
        if fcntl:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
        return ok
    except Exception:
        return False
    finally:
        try:
            lf.close()
        except OSError:
            pass


def vram_backing_today(now=None, path=None):
    """今日显存盘↔真实磁盘搬运：(显存→盘 MiB, 盘→显存 MiB)。"""
    now = now if now is not None else time.time()
    day = time.strftime("%F", time.localtime(now))
    fp = path or _vram_backing_path()
    state = _backing_meta(fp)
    rec = (state.get("days") or {}).get(day) or {}
    return {
        "to_disk_mib": round(int(rec.get("to_disk", 0) or 0) / 1048576.0, 2),
        "from_disk_mib": round(int(rec.get("from_disk", 0) or 0) / 1048576.0, 2),
    }


def vram_backing_rate(now=None, window=None, path=None):
    """显存盘↔真实磁盘实时速度（最近 window 秒滑动事件窗口，MiB/s）。"""
    now = now if now is not None else time.time()
    win = float(window if window is not None else BACKING_RATE_WINDOW)
    if win <= 0:
        win = BACKING_RATE_WINDOW
    fp = path or _vram_backing_path()
    state = _backing_meta(fp)
    to_disk = 0
    from_disk = 0
    for e in (state.get("events") or []):
        try:
            t = float(e[0])
            td = int(e[1])
            fr = int(e[2])
        except (TypeError, ValueError, IndexError):
            continue
        if 0 <= now - t <= win:
            to_disk += td
            from_disk += fr
    return {
        "to_disk_mibps": round(to_disk / win / 1048576.0, 3),
        "from_disk_mibps": round(from_disk / win / 1048576.0, 3),
    }


def _projects():
    p = os.path.join(HERE, ".ram_projects.py")
    if not os.path.isfile(p):
        return None
    spec = importlib.util.spec_from_file_location("wb_io_projects", p)
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception:
        return None
    return mod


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


def _state():
    global _MEM_STATE
    if _MEM_STATE is None:
        _MEM_STATE = _json(STATE, {})
        if not isinstance(_MEM_STATE.get("days"), dict):
            _MEM_STATE["days"] = {}
    return _MEM_STATE


def _prune(state, today):
    try:
        cutoff = (date.fromisoformat(today) - timedelta(days=DAYS_KEEP)).isoformat()
    except ValueError:
        return
    days = state.get("days", {})
    for k in list(days.keys()):
        if not isinstance(k, str) or k < cutoff:
            del days[k]


def snapshot(projects):
    """{project_id: {rel: (size, mtime_s, atime_s)}}；仅 leaf 项目，避免父卷重复计数。"""
    out = {}
    for p in projects:
        if not p.get("leaf", True):
            continue
        root = p.get("path", "")
        if not root or os.path.islink(root) or not os.path.isdir(root):
            continue
        snap = {}
        n = 0
        for dp, _, fns in os.walk(root, followlinks=False):
            for fn in fns:
                if fn.startswith("."):
                    continue
                fp = os.path.join(dp, fn)
                if os.path.islink(fp):
                    continue
                try:
                    st = os.lstat(fp)
                except OSError:
                    continue
                if not os.path.isfile(fp):
                    continue
                rel = os.path.relpath(fp, root).replace("\\", "/")
                snap[rel] = (st.st_size,
                             int(st.st_mtime_ns // 1000000000),
                             int(st.st_atime_ns // 1000000000))
                n += 1
                if n >= MAX_FILES_PER_PROJECT:
                    break
            if n >= MAX_FILES_PER_PROJECT:
                break
        out[p["id"]] = snap
    return out


def diff(cur, prev):
    """返回 {project_id: {"r": bytes, "w": bytes}}；prev 为空表示基线不计数。"""
    res = {}
    for pid, snap in cur.items():
        old = prev.get(pid) if isinstance(prev, dict) else None
        if old is None:
            continue
        r = 0
        w = 0
        for rel, (size, mtime, atime) in snap.items():
            b = old.get(rel)
            if b is None:
                w += size
            elif b[0] != size or b[1] != mtime:
                w += size
            elif atime > b[2]:
                r += size
        if r or w:
            res[pid] = {"r": r, "w": w}
    return res


def sample(now=None, force_dump=False):
    """采样一轮：首轮仅建基线；之后累计到当日项目统计并按节流落盘。"""
    global _PREV, _LAST_DAY, _LAST_DUMP, _MEM_STATE, _LAST_SAMPLE_TS
    now = now if now is not None else time.time()
    day = time.strftime("%F", time.localtime(now))
    projs = _projects()
    if projs is None:
        return {"day": day, "baseline": True, "projects": {}}
    try:
        if hasattr(projs, "io_roots"):
            plist = projs.io_roots()
        else:
            plist = projs.projects(include_io=False)
    except Exception:
        plist = []
    cur = snapshot(plist)
    state = _state()
    baseline = _PREV is None
    delta = {} if baseline else diff(cur, _PREV)
    _PREV = cur
    day_changed = _LAST_DAY != day
    _LAST_DAY = day
    if baseline:
        _LAST_SAMPLE_TS = now
        return {"day": day, "baseline": True, "projects": {}}
    days = state.setdefault("days", {})
    bucket = days.setdefault(day, {})
    total_r = 0
    total_w = 0
    for pid, d in delta.items():
        rec = bucket.setdefault(pid, {"r": 0, "w": 0})
        rec["r"] = int(rec.get("r", 0) or 0) + int(d["r"])
        rec["w"] = int(rec.get("w", 0) or 0) + int(d["w"])
        total_r += int(d.get("r", 0) or 0)
        total_w += int(d.get("w", 0) or 0)
    prev_ts = _LAST_SAMPLE_TS if (_LAST_SAMPLE_TS is not None and now > _LAST_SAMPLE_TS) else now - 1.0
    dt = max(0.5, float(now - prev_ts))
    prev_speed = state.get("speed") if isinstance(state.get("speed"), dict) else {}
    prev_active = bool(prev_speed.get("r") or prev_speed.get("w"))
    state["speed"] = {"ts": int(now), "dt": round(dt, 2),
                      "r": int(total_r / dt), "w": int(total_w / dt)}
    _LAST_SAMPLE_TS = now
    _prune(state, day)
    state["updated"] = time.strftime("%F %T", time.localtime(now))
    new_active = bool(total_r or total_w)
    if (delta or force_dump or (now - _LAST_DUMP >= DUMP_INTERVAL) or day_changed
            or prev_active != new_active):
        if _dump(STATE, state):
            _LAST_DUMP = now
    return {"day": day, "baseline": False,
            "projects": {pid: {"read_mib": round(d["r"] / 1048576.0, 3),
                               "write_mib": round(d["w"] / 1048576.0, 3)}
                         for pid, d in delta.items()}}


def today_all(now=None):
    """读取今日各项目累计读写（MiB），供控件展示。"""
    now = now if now is not None else time.time()
    day = time.strftime("%F", time.localtime(now))
    state = _json(STATE, {})
    bucket = (state.get("days") or {}).get(day) or {}
    out = {}
    for pid, rec in bucket.items():
        if not isinstance(rec, dict):
            continue
        out[pid] = {
            "read_mib": round(int(rec.get("r", 0) or 0) / 1048576.0, 2),
            "write_mib": round(int(rec.get("w", 0) or 0) / 1048576.0, 2),
        }
    return out


def total_today(now=None):
    """今日全部项目（含已清空/已消失项目）累计读写 MiB，保证清理缓存不减少总量。"""
    stats = today_all(now=now)
    read_mib = 0.0
    write_mib = 0.0
    for rec in stats.values():
        if not isinstance(rec, dict):
            continue
        try:
            read_mib += float(rec.get("read_mib", 0) or 0)
            write_mib += float(rec.get("write_mib", 0) or 0)
        except (TypeError, ValueError):
            continue
    return {"read_mib": round(read_mib, 2), "write_mib": round(write_mib, 2)}


def rate(now=None):
    """此内存盘最近一次采样周期的实时读写速度（MiB/s）；过期返回 0。"""
    now = now if now is not None else time.time()
    state = _json(STATE, {})
    sp = state.get("speed") if isinstance(state.get("speed"), dict) else {}
    try:
        ts = float(sp.get("ts", 0) or 0)
        dt = float(sp.get("dt", 0) or 0)
        r = float(sp.get("r", 0) or 0)
        w = float(sp.get("w", 0) or 0)
    except (TypeError, ValueError):
        return {"read_mibps": 0.0, "write_mibps": 0.0}
    if ts <= 0 or now - ts > max(SPEED_STALE_SEC, dt * 3):
        return {"read_mibps": 0.0, "write_mibps": 0.0}
    return {"read_mibps": round(r / 1048576.0, 3),
            "write_mibps": round(w / 1048576.0, 3)}


def history(days=7, now=None):
    now = now if now is not None else time.time()
    state = _json(STATE, {})
    all_days = state.get("days") or {}
    keys = sorted(all_days.keys())[-max(1, int(days)):]
    out = {}
    for k in keys:
        out[k] = {
            pid: {"read_mib": round(int(rec.get("r", 0) or 0) / 1048576.0, 2),
                  "write_mib": round(int(rec.get("w", 0) or 0) / 1048576.0, 2)}
            for pid, rec in (all_days.get(k) or {}).items() if isinstance(rec, dict)
        }
    return out


def reset():
    global _PREV, _MEM_STATE, _LAST_SAMPLE_TS, _LAST_KERNEL_PERSIST
    _PREV = None
    _LAST_SAMPLE_TS = None
    _LAST_KERNEL_PERSIST = 0.0
    _MEM_STATE = {"days": {}}
    for p in (STATE, _kernel_runtime_path()):
        try:
            os.unlink(p)
        except OSError:
            pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tick", action="store_true")
    ap.add_argument("--show", action="store_true")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--reset", action="store_true")
    ap.add_argument("--record-backing", nargs=2, type=int, default=None,
                    metavar=("TO_DISK_BYTES", "FROM_DISK_BYTES"))
    ap.add_argument("--record-vram-backing", nargs=2, type=int, default=None,
                    metavar=("TO_DISK_BYTES", "FROM_DISK_BYTES"),
                    help="记录显存盘↔真实磁盘搬运字节（显存→盘, 盘→显存）")
    ap.add_argument("--kernel-tick", action="store_true")
    ap.add_argument("--backing-sources", nargs="?", const=300.0, type=float, default=None,
                    metavar="WINDOW_SEC")
    a = ap.parse_args()
    if a.backing_sources is not None:
        print(json.dumps({"window_sec": a.backing_sources,
                          "sources": backing_sources(window=a.backing_sources)},
                         ensure_ascii=False, indent=2))
        return 0
    if a.kernel_tick:
        print(json.dumps(kernel_sample(force_persist=True), ensure_ascii=False))
        return 0
    if a.record_backing is not None:
        ok = record_backing(a.record_backing[0], a.record_backing[1])
        print(json.dumps({"ok": bool(ok),
                          "backing_today": backing_today()}, ensure_ascii=False))
        return 0
    if a.record_vram_backing is not None:
        ok = record_vram_backing(vram_to_disk=a.record_vram_backing[0],
                                 disk_to_vram=a.record_vram_backing[1])
        print(json.dumps({"ok": bool(ok),
                          "vram_backing_today": vram_backing_today()}, ensure_ascii=False))
        return 0
    if a.reset:
        reset()
        try:
            os.unlink(_backing_path())
        except OSError:
            pass
        try:
            os.unlink(_vram_backing_path())
        except OSError:
            pass
        print("RESET io stats")
        return 0
    if a.tick:
        print(json.dumps(sample(force_dump=True), ensure_ascii=False))
        return 0
    if a.show:
        print(json.dumps({"history": history(a.days), "today": today_all(),
                          "total_today": total_today(),
                          "kernel": kernel_summary(),
                          "rate": rate(),
                          "backing_today": backing_today(),
                          "backing_rate": backing_rate(),
                          "backing_sources": backing_sources(),
                          "backing_history": backing_history(a.days),
                          "vram_backing_today": vram_backing_today(),
                          "vram_backing_rate": vram_backing_rate()},
                         ensure_ascii=False, indent=2))
        return 0
    print(json.dumps({"today": today_all(), "backing_today": backing_today(),
                      "vram_backing_today": vram_backing_today()},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
