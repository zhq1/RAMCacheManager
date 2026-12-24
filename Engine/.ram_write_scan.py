#!/usr/bin/env python3
"""按应用/目录归因写入热点（非 root；日志写内存盘 runtime，零 SSD 写）。

与 .ram_write_trace.py 区别：
- trace 只给内核全局物理盘/内存盘总量 + 本工具 backing source；
- scan 逐目录快照差分（大小/秒级 mtime），把"其他写"拆到具体应用/目录/文件，
  用于判断哪些目录是纯可再生缓存（可进内存盘临时写即删）、哪些是业务数据不能动。

口径：新增文件计全量、已有文件计 size 增量或 mtime 变化（估计下界，不含页缓存合并写）。
按 root 顺序快照并立即差分释放，峰值内存约 50MB（避免加剧 swap）。

用法：
  .ram_write_scan.py --interval 60                # 常驻，每 60s 输出一窗口
  .ram_write_scan.py --interval 30 --seconds 180  # 采样 180s 后退出
日志：/Volumes/ChromeRAMCache/.wb_runtime/write_scan.log（轮转保留 250 行）
"""
import argparse
import importlib.util
import json
import os
import stat
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
RAM_HOME = os.environ.get("WB_RAM_HOME", os.path.join(HOME, "Library", "Application Support", "RAMCacheManager"))
MNT = os.environ.get("WB_RAM_TRACE_MNT", "/Volumes/ChromeRAMCache")
RUNTIME = os.path.join(MNT, ".wb_runtime")
LOG = os.path.join(RUNTIME, "write_scan.log")
SKIP_DIRS = frozenset((".wx_ramdisk", ".Trashes", ".Spotlight-V100", "__pycache__"))


def default_roots():
    out = [
        ("workbuddy", os.path.join(HOME, ".workbuddy")),
        ("workspaces", os.path.join(HOME, "WorkBuddy")),
        ("caches", os.path.join(HOME, "Library/Caches")),
        ("app_support", os.path.join(HOME, "Library/Application Support")),
        ("containers", os.path.join(HOME, "Library/Containers")),
        ("http_storages", os.path.join(HOME, "Library/HTTPStorages")),
        ("logs", os.path.join(HOME, "Library/Logs")),
        ("ram_home", RAM_HOME),
        ("sys_diag", "/private/var/db/diagnostics"),
        ("sys_log", "/private/var/log"),
        ("tmp", os.environ.get("TMPDIR", "/var/folders")),
    ]
    extra = os.environ.get("WB_SCAN_ROOTS", "")
    if extra:
        for item in extra.split(","):
            item = item.strip()
            if item and os.path.isdir(item):
                out.append(("extra:" + item, item))
    return [(k, p) for k, p in out if os.path.isdir(p)]


def scan_root(path):
    """返回 {relpath: (size, mtime_sec)}；单次 lstat，不跟随 symlink，跳过内存盘挂载点。"""
    out = {}
    prefix = len(path) + 1
    try:
        for dp, dns, fns in os.walk(path, followlinks=False):
            dns[:] = [d for d in dns if d not in SKIP_DIRS
                      and not os.path.islink(os.path.join(dp, d))]
            for fn in fns:
                p = os.path.join(dp, fn)
                try:
                    st = os.lstat(p)
                    # S_ISREG 直接排除 symlink(软链不是普通文件)，省两次 stat 系统调用
                    if not stat.S_ISREG(st.st_mode):
                        continue
                    out[p[prefix:]] = (st.st_size, st.st_mtime_ns // 1000000000)
                except OSError:
                    continue
    except OSError:
        pass
    return out


def group_of(kind, rel):
    """把目录差分映射到可读的应用/用途分组。"""
    parts = rel.split("/")
    top = parts[0] if parts else ""
    if kind == "workbuddy":
        if top == "projects":
            return "WorkBuddy/会话jsonl"
        if top == "logs":
            return "WorkBuddy/运行日志"
        return "WorkBuddy/其它"
    if kind == "workspaces":
        return "用户项目/" + top
    if kind == "caches":
        if top == "Google":
            return "Chrome/旧磁盘缓存"
        if top == "com.tencent.workbuddy.mac":
            return "WorkBuddy/缓存"
        if top == "CloudKit":
            return "macOS/CloudKit缓存"
        return "系统及应用缓存/" + top
    if kind == "app_support":
        return "应用支持/" + top
    if kind == "containers":
        if top.startswith("com.tencent.xinWeChat."):
            wid = top.split(".")[-1]
            if "/app_data/log/" in rel or "/Documents/app_data/log/" in rel:
                return "微信/%s/日志xlog" % wid
            return "微信/%s/容器" % wid
        if top == "com.tencent.qq":
            return "QQ/容器"
        return "容器/" + top
    if kind == "http_storages":
        return "HTTP存储/" + top
    if kind == "logs":
        return "应用日志/" + top
    if kind == "tool_data":
        return "本工具/配置与日志"
    if kind == "sys_diag":
        return "macOS/统一日志tracev3"
    if kind == "sys_log":
        return "macOS/系统日志"
    if kind == "tmp":
        return "macOS/临时文件"
    return kind + "/" + top


def diff_root(kind, prev, cur):
    """返回 (groups_mib, files_mib)：按应用分组的写入字节和 top 文件增量。"""
    groups = {}
    files = {}
    for rel, now in cur.items():
        old = prev.get(rel)
        if old is None:
            delta = now[0]
        else:
            dsize = now[0] - old[0]
            delta = dsize if dsize > 0 else (now[0] if now[1] != old[1] else 0)
        if delta <= 0:
            continue
        g = group_of(kind, rel)
        groups[g] = groups.get(g, 0) + delta
        files[g + "/" + rel] = files.get(g + "/" + rel, 0) + delta
    return groups, files


def _load_io():
    spec = importlib.util.spec_from_file_location("wb_scan_io", os.path.join(HERE, ".ram_io.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def kernel_phys_w_mibps(io, t0, t1):
    try:
        txt = io._kernel_ioreg()
        ph = io.parse_physical_disk_stats(txt)
        # ioreg 累计字节无时间戳；此处仅返回当前累计值供人工对照，不作为窗口速度
        return round(ph["write_bytes"] / 1048576.0, 1)
    except Exception:
        return None


def append_log(line):
    try:
        os.makedirs(RUNTIME, exist_ok=True)
        lines = []
        if os.path.isfile(LOG):
            with open(LOG, encoding="utf-8", errors="ignore") as f:
                lines = f.read().splitlines()
        lines.append(line)
        if len(lines) > 400:
            lines = lines[-250:]
        with open(LOG, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except OSError:
        pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--interval", type=float, default=60.0)
    ap.add_argument("--seconds", type=float, default=0.0)
    a = ap.parse_args()
    io = _load_io()
    roots = default_roots()
    prev = {k: scan_root(p) for k, p in roots}
    t_end = time.time() + a.seconds if a.seconds > 0 else 0
    print("[%s] write scan start: %d roots, interval=%.0fs, log=%s"
          % (time.strftime("%F %T"), len(roots), a.interval, LOG), flush=True)
    while True:
        time.sleep(max(2.0, a.interval))
        t0 = time.time()
        groups = {}
        files = {}
        for k, p in roots:
            cur = scan_root(p)
            g, f = diff_root(k, prev[k], cur)
            prev[k] = cur
            for name, b in g.items():
                groups[name] = groups.get(name, 0) + b
            for name, b in f.items():
                files[name] = files.get(name, 0) + b
        dt = max(1.0, time.time() - t0)
        rec = {
            "ts": time.strftime("%F %T"),
            "window_s": round(a.interval, 1),
            "app_write_total_mib": round(sum(groups.values()) / 1048576.0, 3),
            "groups_top": [{"group": k, "mib": round(v / 1048576.0, 3)}
                           for k, v in sorted(groups.items(), key=lambda kv: -kv[1])[:20]],
            "files_top": [{"path": k, "mib": round(v / 1048576.0, 3)}
                          for k, v in sorted(files.items(), key=lambda kv: -kv[1])[:15]],
            "kernel_phys_write_cum_mib": kernel_phys_w_mibps(io, t0, t0 + dt),
        }
        line = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))
        append_log(line)
        top = " ".join("%s=%.2f" % (x["group"], x["mib"]) for x in rec["groups_top"][:6])
        print("[%s] 应用/目录写入 %.2f MiB / %.0fs | %s"
              % (rec["ts"], rec["app_write_total_mib"], a.interval, top or "-"), flush=True)
        if t_end and time.time() >= t_end:
            break
    return 0


if __name__ == "__main__":
    sys.exit(main())
