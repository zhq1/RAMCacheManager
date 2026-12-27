#!/usr/bin/env python3
"""常驻动态内存监控采集：30s/轮，记录 P58 静默/3 轮回收、卷状态、软链与调度能力。

日志：$RAM_HOME/logs/monitor_watch2.jsonl，按天轮转（仅保留 1 天），低磁盘写入。
停止条件：仅用户明确要求停止；未收到停止指令时持续运行。
"""
import argparse
import importlib.util
import json
import os
import time

HERE = os.path.dirname(os.path.abspath(__file__))
RAM_HOME = os.environ.get("WB_RAM_HOME", os.path.join(os.path.expanduser("~"), "Library/Application Support/RAMCacheManager"))
LOG_DIR = os.path.join(RAM_HOME, "日志")
OUT = os.environ.get("WB_RAM_MONITOR_LOG", os.path.join(LOG_DIR, "monitor_watch2.jsonl"))
INTERVAL = float(os.environ.get("WB_RAM_MONITOR_INTERVAL", "30"))
RECLAIM_STATE = os.environ.get("WB_RAM_RECLAIM_STATE", os.path.join(LOG_DIR, "reclaim_state.json"))
APPS_LOG = os.path.join(LOG_DIR, "ram_apps.log")


def _load(name, filename):
    sp = importlib.util.spec_from_file_location(name, os.path.join(HERE, filename))
    m = importlib.util.module_from_spec(sp)
    sp.loader.exec_module(m)
    return m


def _read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _rotate_if_needed(path):
    """跨天或超过 1 天自动轮转，避免日志无限增长。"""
    try:
        st = os.stat(path)
    except OSError:
        return
    if time.time() - st.st_mtime <= 86400 and time.strftime("%Y-%m-%d", time.localtime(st.st_mtime)) == time.strftime("%Y-%m-%d"):
        return
    try:
        os.replace(path, path + ".old")
    except OSError:
        pass


def _capabilities():
    """静态审计关键动态内存能力是否落代码。"""
    try:
        parts = open(os.path.join(HERE, ".ram_partitions.py"), encoding="utf-8").read()
        apps = open(os.path.join(HERE, ".ram_apps.py"), encoding="utf-8").read()
        sh = open(os.path.join(HERE, "..", "Scripts", "chrome_ram_disk.sh"), encoding="utf-8").read()
    except OSError:
        return {}
    return {
        "auto_grow": "def auto_scale_volumes" in parts and "FREE_RESERVE_MIB" in parts,
        "auto_shrink": "SHRINK_THRESHOLD_RATIO" in parts,
        "reclaim_real_memory": "def reclaim_idle_volume" in parts and "def _reclaim_flow" in apps,
        "mtime_reclaim_p58": "RECLAIM_MTIME_IDLE_SEC" in apps and "RECLAIM_IDLE_ROUNDS" in apps,
        "cross_volume_borrow": "def auto_balance" in parts and "def reconcile" in parts,
        "shared_unified": "def ensure_shared_volume" in parts and "def reconcile_links" in parts,
        "shared_decoupled_chrome": "shared_mtime_idle()" in sh and "default_chrome_running" not in sh.split("ensure() {")[1].split("\n# 输出默认 Chrome")[0],
        "resize_copy_safe": "def _merge_copy" in parts,
        "reboot_heal": "def heal_missing_volumes" in parts,
        "active_dir_guard": "path_max_age" in parts and "latest = max(latest, st.st_mtime)" in parts,
        "pool_scheduling": "def pool_rebalance" in parts and "pm.pool_rebalance(idx)" in apps,
        "anti_swap_gate": "ANTI_SWAP_THRESHOLD_MIB" in parts and "_swap_used_mib" in parts,
        "orphan_ram_reclaim": "def reclaim_orphan_ram_images" in parts,
        "crash_safe_daily_wal": "def record(source" in open(os.path.join(HERE, ".ram_daily_stats.py"), encoding="utf-8").read(),
    }


def _recent_errors(since):
    try:
        with open(APPS_LOG, encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()[-400:]
    except OSError:
        return []
    out = []
    for line in lines:
        if not line.startswith("["):
            continue
        try:
            ts = time.mktime(time.strptime(line[1:20], "%Y-%m-%d %H:%M:%S"))
        except ValueError:
            continue
        if ts >= since and ("FAIL" in line or "ERR" in line):
            out.append(line.strip()[:220])
    return out[-10:]


def sample():
    pm = _load("wb_monitor_parts", ".ram_partitions.py")
    idx = pm.load_index()
    vols = []
    for key, rec in sorted(idx["volumes"].items()):
        mounted = pm.is_mounted(rec["mount"])
        size = float(rec.get("size_mib") or 0)
        free = round(pm.free_mib(rec["mount"]), 2) if mounted else 0.0
        vols.append({"key": key, "kind": rec.get("kind", "partition"),
                     "app": rec.get("app") or "", "mounted": mounted,
                     "size_mib": size, "used_mib": round(max(0.0, size - free), 2) if mounted else 0.0,
                     "free_mib": free})
    dangling = [k for k, e in idx["targets"].items()
                if e.get("src") and not os.path.isdir(os.path.realpath(e["src"]))]
    borrowed = [k for k, e in idx["targets"].items() if e.get("borrowed_from")]
    rc, mnt_out, _ = pm._run(["/sbin/mount"], timeout=5)
    social_vols = [ln.split(" on ", 1)[0] for ln in (mnt_out or "").splitlines()
                   if ".wx_ramdisk" in ln] if rc == 0 else []
    return {
        "ts": int(time.time()),
        "iso": time.strftime("%Y-%m-%d %H:%M:%S"),
        "partVols": sum(1 for v in vols if v["mounted"] and v["kind"] not in ("shared", "micro")),
        "microBlocks": sum(1 for v in vols if v["mounted"] and v["kind"] == "micro"),
        "socialVols": len(social_vols),
        "socialDevs": social_vols,
        "volumes": vols,
        "targets": len(idx["targets"]),
        "dangling": dangling,
        "borrowed": borrowed,
        "reclaim": _read_json(RECLAIM_STATE, {}),
        "capabilities": _capabilities(),
        "errors": _recent_errors(time.time() - INTERVAL * 2),
    }


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--once", action="store_true")
    a = p.parse_args()
    os.makedirs(LOG_DIR, exist_ok=True)
    while True:
        _rotate_if_needed(OUT)
        try:
            row = sample()
            with open(OUT, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        except Exception as e:
            try:
                with open(OUT, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"ts": int(time.time()), "error": repr(e)}, ensure_ascii=False) + "\n")
            except OSError:
                pass
        if a.once:
            return 0
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
