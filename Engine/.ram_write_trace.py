#!/usr/bin/env python3
"""持续跟踪真实磁盘写入 vs 内存盘流量（只读内核计数，日志写内存盘 runtime，不落 SSD）。

数据源：
- 物理 SSD / ram:// 6 卷：ioreg IOBlockStorageDriver 块设备累计 Bytes (Read/Write) 差分
- 本内存盘系统 backing 搬运：ram_backing_io.json events（按 source 聚合）
- SSD 写入候选：默认 Chrome profile 非软链一级目录字节差分（辅助解释非本工具写入）
- 系统可用内存：vm_stat free+inactive；内存盘剩余：statvfs

用法：
  .ram_write_trace.py                # 常驻，每 15s 采样，每 60s 扫 Chrome profile 目录
  .ram_write_trace.py --once         # 单次输出最近窗口摘要（测试/人工查看）
  .ram_write_trace.py --seconds 60   # 先跟踪 60 秒再退出

日志：/Volumes/RAMcache/.wb_runtime/write_trace.log（超 96 KiB 自动轮转保留最近 250 行）
"""
import argparse
import importlib.util
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
RAM_HOME = os.environ.get("WB_RAM_HOME", os.path.join(HOME, "Library", "Application Support", "RAMCacheManager"))
MNT = os.environ.get("WB_RAM_TRACE_MNT", "/Volumes/RAMcache")
RUNTIME = os.path.join(MNT, ".wb_runtime")
LOG = os.path.join(RUNTIME, "write_trace.log")
def _ram_state_path(name):
    """状态文件兼容 日志/ 与 logs/ 两种目录布局：取已存在的，否则回落 日志/（.ram_io 写入位置）。"""
    for sub in ("日志", "logs"):
        p = os.path.join(RAM_HOME, sub, name)
        if os.path.exists(p):
            return p
    return os.path.join(RAM_HOME, "日志", name)


BACKING = os.environ.get("WB_RAM_TRACE_BACKING", _ram_state_path("ram_backing_io.json"))
PROFILE = os.environ.get("WB_RAM_TRACE_PROFILE",
                         os.path.expanduser("~/Library/Application Support/Google/Chrome/Default"))
SKIP_ROOT = {"Cache", "Code Cache", "GPUCache"}


def _load_io():
    spec = importlib.util.spec_from_file_location("wb_trace_io", os.path.join(HERE, ".ram_io.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def mem_avail_mib():
    try:
        out = subprocess.run(["/usr/bin/vm_stat"], capture_output=True, text=True, timeout=3).stdout
    except Exception:
        return 0
    vals = {}
    for line in out.splitlines():
        if line.startswith("Pages free:"):
            vals["free"] = int(line.split()[2].rstrip("."))
        elif line.startswith("Pages inactive:"):
            vals["inactive"] = int(line.split()[2].rstrip("."))
    return (vals.get("free", 0) + vals.get("inactive", 0)) * 4096 // 1048576


def ram_avail_mib():
    try:
        st = os.statvfs(MNT)
        return int(st.f_bavail * st.f_frsize / 1048576)
    except OSError:
        return 0


def _phys_busy(now=None):
    """物理盘正在被其它程序大规模读写时，跳过本轮 Chrome profile 目录遍历（自身读取节流）。"""
    if os.environ.get("WB_RAM_TEST_NO_READ_BUSY") == "1":
        return False
    now = time.time() if now is None else float(now)
    try:
        with open(os.path.join(RUNTIME, "ram_io_phys_kernel.json"), encoding="utf-8") as f:
            d = json.load(f)
        if not d.get("ok"):
            return False
        ts = float(d.get("ts", 0) or 0)
        if ts <= 0 or abs(now - ts) > 30.0:
            return False
        return (float(d.get("read_rate_mibps", 0) or 0) >= 16.0
                or float(d.get("write_rate_mibps", 0) or 0) >= 8.0)
    except Exception:
        return False


def sources(window, now=None):
    """最近 window 秒 backing 搬运按 source 聚合（MiB）。"""
    now = now if now is not None else time.time()
    try:
        with open(BACKING, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return {}
    agg = {}
    for e in (d.get("events") or []):
        try:
            t = float(e[0])
            td = int(e[1])
            fr = int(e[2])
            src = str(e[3]) if len(e) >= 4 and e[3] else "unknown"
        except (TypeError, ValueError, IndexError):
            continue
        if now - t > window or now - t < -5:
            continue
        rec = agg.setdefault(src, [0, 0])
        rec[0] += td
        rec[1] += fr
    return {k: {"to": round(v[0] / 1048576.0, 3), "from": round(v[1] / 1048576.0, 3)}
            for k, v in sorted(agg.items(), key=lambda kv: -(kv[1][0] + kv[1][1]))}


def profile_dir_sizes():
    """默认 Chrome profile 非软链一级目录字节数（排除 Cache/Code Cache/GPUCache 软链）。"""
    out = {}
    try:
        names = os.listdir(PROFILE)
    except OSError:
        return out
    for name in names:
        root = os.path.join(PROFILE, name)
        if os.path.islink(root):
            continue
        if os.path.isfile(root):
            try:
                out["."] = out.get(".", 0) + os.lstat(root).st_size
            except OSError:
                pass
            continue
        if not os.path.isdir(root):
            continue
        total = 0
        for dp, dns, fns in os.walk(root, followlinks=False):
            dns[:] = [d for d in dns if not os.path.islink(os.path.join(dp, d))]
            for fn in fns:
                fp = os.path.join(dp, fn)
                try:
                    if os.path.islink(fp):
                        continue
                    total += os.lstat(fp).st_size
                except OSError:
                    pass
        out[name] = total
    return out


def dir_delta_mib(prev, cur):
    out = {}
    for k in set(prev) | set(cur):
        d = cur.get(k, 0) - prev.get(k, 0)
        if d:
            out[k] = round(d / 1048576.0, 3)
    return dict(sorted(out.items(), key=lambda kv: -abs(kv[1]))[:6])


def snap(io):
    txt = io._kernel_ioreg()
    ph = io.parse_physical_disk_stats(txt)
    rm = io.parse_ram_disk_stats(txt)
    r = {"t": time.time(), "ph_r": ph["read_bytes"], "ph_w": ph["write_bytes"],
         "ram_r": rm["read_bytes"], "ram_w": rm["write_bytes"]}
    try:
        sysm = os.statvfs("/System/Volumes/Data")
        r["ssd_avail_mib"] = int(sysm.f_bavail * sysm.f_frsize / 1048576)
    except OSError:
        r["ssd_avail_mib"] = 0
    return r


def _append_log(line):
    """追加写而非每 15s 全量重写（减少内存盘/逻辑写入写放大）；仅文件超 96 KiB 时裁剪一次。"""
    try:
        os.makedirs(RUNTIME, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        if os.path.getsize(LOG) > 96 * 1024:
            with open(LOG, encoding="utf-8", errors="ignore") as f:
                lines = f.read().splitlines()
            with open(LOG, "w", encoding="utf-8") as f:
                f.write("\n".join(lines[-250:]) + "\n")
    except OSError:
        pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--interval", type=float, default=15.0)
    ap.add_argument("--ssd-interval", type=float, default=60.0)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--seconds", type=float, default=0.0)
    a = ap.parse_args()
    io = _load_io()
    iso = time.strftime("%F %T")
    if a.once:
        now = time.time()
        s = sources(90, now)
        ks = io.kernel_summary()
        print(json.dumps({"ts": iso, "window_s": 90, "sources": s,
                          "kernel": ks, "ram_avail_mib": ram_avail_mib(),
                          "mem_avail_mib": mem_avail_mib()},
                         ensure_ascii=False, indent=2))
        return 0
    _append_log(json.dumps({"event": "trace_start", "ts": iso,
                            "interval": a.interval, "ssd_interval": a.ssd_interval},
                           ensure_ascii=False))
    prev = snap(io)
    prev_dirs = profile_dir_sizes()
    last_ssd = prev["t"]
    last_smart_day = ""
    last_smart_try = 0.0
    t_end = prev["t"] + a.seconds if a.seconds > 0 else 0
    print("[%s] trace start: 物理盘/内存盘 15s 采样，Chrome profile 目录 60s 差分；log=%s"
          % (iso, LOG), flush=True)
    try:
        while True:
            try:
                _mt = globals().get("_MEMTRIM_MOD")
                if _mt is None:
                    import importlib.util as _ilu
                    _sp = _ilu.spec_from_file_location("wb_memtrim", os.path.join(HERE, ".ram_memtrim.py"))
                    _mt = _ilu.module_from_spec(_sp)
                    _sp.loader.exec_module(_mt)
                    globals()["_MEMTRIM_MOD"] = _mt
                _mt.maybe()
                if _mt.should_recycle(48):
                    os._exit(0)
            except Exception:
                pass
            time.sleep(max(1.0, a.interval))
            try:
                pp = os.path.join(HERE, ".ram_proc_io.py")
                st = os.stat(pp)
                sig = (st.st_mtime_ns, st.st_size)
                ent = globals().get("_PROC_IO_MOD")
                if ent is None or ent[0] != sig:
                    P = importlib.util.spec_from_file_location("wb_proc_io", pp)
                    pm = importlib.util.module_from_spec(P)
                    P.loader.exec_module(pm)
                    globals()["_PROC_IO_MOD"] = (sig, pm)
                else:
                    pm = ent[1]
                pm.tick()
            except Exception:
                pass
            try:
                day = time.strftime("%F", time.localtime())
                if day != last_smart_day and time.time() - last_smart_try >= 120:
                    last_smart_try = time.time()
                    SM = importlib.util.spec_from_file_location(
                        "wb_smart_update", os.path.join(HERE, ".ram_smart_update.py"))
                    if SM:
                        sm = importlib.util.module_from_spec(SM)
                        SM.loader.exec_module(sm)
                        res = sm.daily_tick()
                        # 推迟（非夜间/用户操作中/负载高）不计入当日完成，120s 后重试；仅完成/关闭才标记
                        if res.get("ok") and not res.get("deferred"):
                            last_smart_day = day
            except Exception:
                pass
            cur = snap(io)
            dt = max(0.5, cur["t"] - prev["t"])
            now = cur["t"]
            # backing 事件窗口增量（近 interval+5 秒）
            srcs = sources(max(a.interval + 5.0, 20.0), now)
            bw = sum(v["to"] for v in srcs.values())
            br = sum(v["from"] for v in srcs.values())
            # 更精确的 backing 增量：最近 dt 秒 events
            recent = sources(dt + 1.0, now)
            rbw = sum(v["to"] for v in recent.values())
            rbr = sum(v["from"] for v in recent.values())
            dw = cur["ph_w"] - prev["ph_w"]
            dr = cur["ph_r"] - prev["ph_r"]
            rw = cur["ram_w"] - prev["ram_w"]
            rr = cur["ram_r"] - prev["ram_r"]
            ks = {}
            try:
                ks = io.kernel_summary()
            except Exception:
                pass
            rec = {
                "ts": time.strftime("%F %T", time.localtime(now)),
                "dt": round(dt, 1),
                "phys_w_mibps": round(dw / dt / 1048576.0, 3),
                "phys_r_mibps": round(dr / dt / 1048576.0, 3),
                "ram_w_mibps": round(rw / dt / 1048576.0, 3),
                "ram_r_mibps": round(rr / dt / 1048576.0, 3),
                "backing_w_mibps": round(rbw / dt, 3),
                "backing_r_mibps": round(rbr / dt, 3),
                "other_w_mibps": round(max(0.0, (dw / 1048576.0 - rbw) / dt), 3),
                "sources": srcs,
                "ram_today_r_mib": ks.get("today_read_mib"),
                "ram_today_w_mib": ks.get("today_write_mib"),
                "ssd_avail_mib": cur.get("ssd_avail_mib"),
                "ram_avail_mib": ram_avail_mib(),
                "mem_avail_mib": mem_avail_mib(),
            }
            if now - last_ssd >= a.ssd_interval and not _phys_busy(now):
                dcur = profile_dir_sizes()
                rec["ssd_profile_delta_mib"] = dir_delta_mib(prev_dirs, dcur)
                prev_dirs = dcur
                last_ssd = now
            prev = cur
            line = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))
            _append_log(line)
            src_txt = " ".join("%s=%.2f" % (k.split(":")[-1], v["to"]) for k, v in list(srcs.items())[:3])
            ssd_txt = ""
            if "ssd_profile_delta_mib" in rec:
                ssd_txt = " | Chrome落盘 " + " ".join(
                    "%s%+.2fM" % (k, v) for k, v in list(rec["ssd_profile_delta_mib"].items())[:4])
            print("[%s] SSD写 %.2f MiB/s (本工具 %.2f + 其它 %.2f) R %.2f | 内存盘 W %.2f R %.2f | back %s%s"
                  % (rec["ts"][11:], rec["phys_w_mibps"], rec["backing_w_mibps"],
                     rec["other_w_mibps"], rec["phys_r_mibps"], rec["ram_w_mibps"],
                     rec["ram_r_mibps"], src_txt or "-", ssd_txt), flush=True)
            if t_end and now >= t_end:
                break
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
