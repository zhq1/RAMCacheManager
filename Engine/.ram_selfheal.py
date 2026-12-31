#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""启动/定期统一自纠错：按参数逐类检测并修复已知异常，不动容量调度算法。

设计约束：
  - 通用：全部路径从 HOME/WB_RAM_HOME/WB_RAM_MNT/partition_index.json 推导，禁止硬编码账号。
  - 安全：不 kill -9、不 hdiutil detach -force、不删运营数据、不覆盖活目录。
  - 幂等：重复执行结果一致；只在实际修复/阻塞时写一行节流日志。
  - 逐实例：每类异常独立函数，单实例失败不阻断同类的其它实例。
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, ".."))
HOME = os.path.expanduser("~")
RAM_HOME = os.environ.get("WB_RAM_HOME") or os.path.join(HOME, "Library", "Application Support", "RAMCacheManager")
LOG_DIR = os.path.join(RAM_HOME, "日志")
LOG_FILE = os.path.join(LOG_DIR, "ram_selfheal.log")
MANIFEST = os.path.join(ROOT, "Resources", "daemon_manifest.json")
LEGACY_VOL_NAME = "ChromeRAMCache"


def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def _day():
    return time.strftime("%Y-%m-%d", time.localtime())


def _read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".selfheal.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def _sig(items):
    return sorted("%s:%s:%s:%s" % (x.get("h"), x.get("key") or x.get("dev") or x.get("mount") or "",
                                   x.get("action") or "", x.get("reason") or "")
                  for x in items)


def _log_fix(fixed, blocked, actions):
    if not (fixed or blocked or actions):
        return
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        sig = (tuple(_sig(fixed)), tuple(_sig(blocked)))
        now = time.time()
        if os.path.exists(LOG_FILE):
            with open(LOG_FILE, "rb") as f:
                f.seek(max(0, f.seek(0, 2) - 16384))
                tail = [x for x in f.read().decode("utf-8", "ignore").splitlines() if x.strip()][-12:]
            for line in reversed(tail):
                try:
                    prev = json.loads(line)
                    if (tuple(_sig(prev.get("fixed") or [])), tuple(_sig(prev.get("blocked") or []))) == sig \
                            and now - float(prev.get("epoch", 0)) < 1800:
                        return  # 同一异常 30 分钟内只落一行，降噪且减少 SSD 写入
                except Exception:
                    continue
        row = {"ts": _now(), "epoch": now, "fixed": fixed, "blocked": blocked, "actions": actions[:40]}
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        # 控制日志体积：只保留最近 200 行，读入内存一次性回写
        with open(LOG_FILE, encoding="utf-8") as f:
            lines = f.readlines()
        if len(lines) > 200:
            with open(LOG_FILE, "w", encoding="utf-8") as f:
                f.writelines(lines[-200:])
    except OSError:
        pass


def _mount_lines():
    try:
        return subprocess.run(["mount"], capture_output=True, text=True, timeout=10).stdout.splitlines()
    except Exception:
        return []


def _parse_mounts(lines=None):
    """返回 {挂载点: [设备, ...]}，只取 hfs/nodev 内存盘及所有 /Volumes 挂载。"""
    out = {}
    for line in (lines if lines is not None else _mount_lines()):
        if " on " not in line or " (" not in line:
            continue
        dev, rest = line.split(" on ", 1)
        mp, opt = rest.split(" (", 1)
        if "nodev" in opt or mp.startswith("/Volumes/"):
            out.setdefault(mp, []).append(dev.strip())
    return out


def shared_mount(idx=None, mounts=None):
    """单一共享卷解析：显式 WB_RAM_MNT 优先；索引 shared 已挂载则用之；否则选实际挂载的新卷。"""
    env = os.environ.get("WB_RAM_MNT")
    if env and env.strip():
        return env.strip()
    idx = idx if idx is not None else _read_json(os.path.join(RAM_HOME, "partition_index.json"), {})
    s = (idx.get("volumes") or {}).get("shared") or {}
    candidate = s.get("mount") or ""
    mounts = mounts if mounts is not None else _parse_mounts()
    if candidate and candidate in mounts:
        return candidate
    default = os.path.join("/Volumes", "RAMcache")
    if default in mounts:
        return default
    return candidate or default


def heal_duplicate_mounts(mounts=None):
    """H01：同路径重复挂载 → 逆序尝试普通 detach 被遮蔽下层卷；占用则报阻塞。"""
    mounts = mounts if mounts is not None else _parse_mounts()
    fixed, blocked = [], []
    for mp, devs in sorted(mounts.items()):
        if len(devs) <= 1:
            continue
        # 后挂的在上层；从下层（最先挂载）开始尝试卸载被遮蔽卷
        for dev in devs[:-1]:
            try:
                r = subprocess.run(["hdiutil", "detach", dev], capture_output=True, text=True, timeout=20)
            except Exception as e:
                blocked.append({"h": "H01", "dev": dev, "mount": mp, "error": str(e)[:120]})
                continue
            if r.returncode == 0:
                fixed.append({"h": "H01", "dev": dev, "mount": mp, "action": "detach_shadowed"})
            else:
                blocked.append({"h": "H01", "dev": dev, "mount": mp,
                                "error": " ".join((r.stderr or r.stdout or "").split())[:160]})
    return {"ok": True, "duplicate_groups": {k: v for k, v in mounts.items() if len(v) > 1},
            "fixed": fixed, "blocked": blocked}


def heal_legacy_volume(idx=None, mounts=None):
    """H02：旧卷名残留 → 仅当新卷已挂载且旧卷未挂载时重写索引与软链；绝不盲改。"""
    idx = idx if idx is not None else _read_json(os.path.join(RAM_HOME, "partition_index.json"), {})
    mounts = mounts if mounts is not None else _parse_mounts()
    mnt = shared_mount(idx, mounts=mounts)
    old = os.path.join("/Volumes", LEGACY_VOL_NAME)
    fixed, blocked = [], []
    s = (idx.get("volumes") or {}).get("shared") or {}
    if s.get("mount") == old:
        if mnt in mounts and old not in mounts:
            s["mount"] = mnt
            idx["volumes"]["shared"] = s
            _write_json(os.path.join(RAM_HOME, "partition_index.json"), idx)
            fixed.append({"h": "H02", "action": "index_mount", "from": old, "to": mnt})
        else:
            blocked.append({"h": "H02", "action": "index_mount", "current": old, "target": mnt,
                            "reason": "切卷未完成或新卷未挂载"})
    if old in mounts:
        blocked.append({"h": "H02", "action": "legacy_mount", "mount": old,
                        "reason": "旧卷仍挂载，需退出占用程序后执行切换整理"})
    return {"ok": True, "fixed": fixed, "blocked": blocked}


def _cache_like(path):
    """缓存类路径判定（结构判定，不写死应用名）：Caches/cache 目录。"""
    p = str(path or "").replace("\\", "/").lower()
    return "/caches/" in p or "/cache/" in p


def heal_dangling_targets(idx=None):
    """H03：分区索引软链悬空 → 目标缺失先建目录；不可恢复则回退 backing。"""
    path = os.path.join(RAM_HOME, "partition_index.json")
    idx = idx if idx is not None else _read_json(path, {})
    fixed, blocked = [], []
    for key, e in sorted((idx.get("targets") or {}).items()):
        src = e.get("src") or ""
        dest = e.get("dest") or ""
        if not src or not dest:
            continue
        if os.path.islink(src) and not os.path.exists(src):
            # 链悬空：先确保目标目录存在（共享卷/分区卷在线时安全）
            if os.path.isdir(os.path.dirname(dest) or ""):
                try:
                    os.makedirs(dest, exist_ok=True)
                    fixed.append({"h": "H03", "key": key, "action": "recreate_dest", "dest": dest})
                    continue
                except OSError as ex:
                    blocked.append({"h": "H03", "key": key, "error": str(ex)[:120]})
            back = os.path.join(RAM_HOME, "backing", key)
            if os.path.isdir(back):
                try:
                    os.unlink(src)
                    os.symlink(back, src)
                    e["dest"] = back
                    fixed.append({"h": "H03", "key": key, "action": "restore_backing", "dest": back})
                except OSError as ex:
                    blocked.append({"h": "H03", "key": key, "error": str(ex)[:120]})
            elif str(e.get("name") or "").lower().endswith(".log"):
                # 日志文件软链（如 QQ updater.log）：dest/backing 均不可用时建空真实文件，
                # 避免把日志路径误建成目录导致应用写入失败，且消除每轮自愈阻塞。
                try:
                    os.unlink(src)
                    os.makedirs(os.path.dirname(src), exist_ok=True)
                    with open(src, "ab"):
                        pass
                    fixed.append({"h": "H03", "key": key, "action": "recreate_empty_log", "dest": src})
                except OSError as ex:
                    blocked.append({"h": "H03", "key": key, "error": str(ex)[:120]})
            elif _cache_like(src):
                # 缓存类悬空且 dest/backing 均不可用（目标卷已释放）：回退为空真实目录，
                # 程序按需重建缓存，避免悬空链导致 CloudKit 等系统缓存路径不可用。
                try:
                    os.unlink(src)
                    os.makedirs(src, exist_ok=True)
                    e["dest"] = src
                    e["vol_key"] = ""
                    fixed.append({"h": "H03", "key": key, "action": "recreate_empty_dir", "dest": src})
                except OSError as ex:
                    blocked.append({"h": "H03", "key": key, "error": str(ex)[:120]})
            else:
                blocked.append({"h": "H03", "key": key, "error": "dest 与 backing 均不可用"})
        elif os.path.islink(src) and os.path.exists(src) and not os.path.exists(dest):
            e["dest"] = os.path.realpath(src)
            fixed.append({"h": "H03", "key": key, "action": "sync_index_dest"})
    if any(x.get("action") in ("sync_index_dest", "recreate_empty_dir") for x in fixed):
        _write_json(path, idx)
    # 同类全局排查：社交托管链调用既有自愈
    try:
        import importlib.util
        sp = os.path.join(HERE, ".ram_social.py")
        spec = importlib.util.spec_from_file_location("wb_ram_selfheal_social", sp)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        for r in mod.roots():
            n = mod.heal_dangling_links(r)
            if n:
                fixed.append({"h": "H03", "key": r["key"], "action": "heal_social_links", "count": n})
    except Exception as ex:
        blocked.append({"h": "H03", "scope": "social", "error": str(ex)[:120]})
    return {"ok": True, "fixed": fixed, "blocked": blocked}


def heal_pending_links(settings_path=None, log_path=None, index_path=None):
    """H04：pending_links 因 TCC/权限拒绝卡死 → 标记阻塞移出队列；权限恢复后自动放回。"""
    settings_path = settings_path or os.path.join(RAM_HOME, "settings.json")
    log_path = log_path or os.path.join(LOG_DIR, "ram_apps.log")
    index_path = index_path or os.path.join(RAM_HOME, "partition_index.json")
    cfg = _read_json(settings_path, {})
    pend = cfg.get("pending_links") or {}
    blocked_state = cfg.get("pending_blocked") or {}
    if not isinstance(pend, dict):
        pend = {}
    if not isinstance(blocked_state, dict):
        blocked_state = {}
    idx = _read_json(index_path, {})
    targets = idx.get("targets") or {}

    def _accessible(key):
        src = (targets.get(key) or {}).get("src") or ""
        if not src:
            return False
        try:
            os.listdir(src)
            return True
        except PermissionError:
            return False
        except OSError:
            return True

    fail_keys = set()
    try:
        if os.path.exists(log_path):
            with open(log_path, encoding="utf-8", errors="ignore") as f:
                tail = f.readlines()[-4000:]
        else:
            tail = []
    except OSError:
        tail = []
    for line in tail:
        if "PENDING_FAIL" not in line or "PermissionError" not in line:
            continue
        m = re.search(r"PENDING_FAIL\s+([A-Za-z0-9_.\-]+)", line)
        if m:
            fail_keys.add(m.group(1))

    fixed, blocked = [], []
    for key in sorted(set(list(pend) + list(blocked_state))):
        if key in blocked_state:
            if _accessible(key):
                blocked_state.pop(key, None)
                pend[key] = True
                fixed.append({"h": "H04", "key": key, "action": "restore_pending_after_permission"})
            else:
                blocked.append({"h": "H04", "key": key, "reason": "PermissionError(TCC)",
                                "hint": "需在「系统设置→隐私与安全性→完全磁盘访问」授权主 App"})
            continue
        if key in fail_keys:
            if not _accessible(key):
                blocked_state[key] = {"reason": "PermissionError", "ts": _now(),
                                      "hint": "系统权限不足：需在「系统设置→隐私与安全性→完全磁盘访问」授权后重新开启"}
                pend.pop(key, None)
                blocked.append({"h": "H04", "key": key, "reason": "PermissionError(TCC)",
                                "action": "moved_to_pending_blocked"})
            else:
                # 当前进程可访问但守护曾有 TCC 拒绝：保留用户意图，明确提示给主 App 授权
                blocked.append({"h": "H04", "key": key, "reason": "daemon_PermissionError(TCC)",
                                "hint": "需给 RAMCacheManager 主 App 授权完全磁盘访问"})
        elif key in pend:
            src = (targets.get(key) or {}).get("src") or ""
            if src and os.path.exists(src) and not os.path.islink(src):
                blocked.append({"h": "H04", "key": key, "reason": "pending_not_applied",
                                "hint": "待生效：对应程序退出且具备容器访问权限后自动迁移"})
    if fixed or any(b.get("action") == "moved_to_pending_blocked" for b in blocked):
        cfg["pending_links"] = pend
        cfg["pending_blocked"] = blocked_state
        _write_json(settings_path, cfg)
    return {"ok": True, "fixed": fixed, "blocked": blocked, "pending_remaining": sorted(pend)}


def heal_orphan_daemons(pid_file=None, proc_lines=None):
    """H05：主 App 托管之外的孤儿守护 → 仅 TERM，禁止 SIGKILL。"""
    pid_file = pid_file or os.path.join(RAM_HOME, "supervised_pids.json")
    managed = _read_json(pid_file, {}) or {}
    managed_pids = set()
    for v in managed.values():
        if isinstance(v, dict) and v.get("pid"):
            try:
                managed_pids.add(int(v["pid"]))
            except (TypeError, ValueError):
                pass
    me = os.getpid()
    if proc_lines is None:
        try:
            proc_lines = subprocess.run(["pgrep", "-fl", r"\.ram_.*--daemon|ram_shutdown_guard|chrome_ram_disk\.sh watch-loop"],
                                        capture_output=True, text=True, timeout=10).stdout.splitlines()
        except Exception:
            proc_lines = []
    fixed, blocked = [], []
    markers = (".ram_apps.py", ".ram_social.py", ".ram_writeback.py", ".ram_hud.py",
               ".ram_write_trace.py", ".ram_io.py", ".ram_learn.py", ".ram_partitions.py",
               ".ram_coordinator.py")
    for line in proc_lines:
        parts = line.split(None, 1)
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        if pid == me or pid in managed_pids:
            continue
        cmd = parts[1]
        if not any(mk in cmd for mk in markers) and "ram_shutdown_guard" not in cmd and "watch-loop" not in cmd:
            continue
        try:
            os.kill(pid, 15)
            fixed.append({"h": "H05", "pid": pid, "action": "TERM_orphan"})
        except OSError as ex:
            blocked.append({"h": "H05", "pid": pid, "error": str(ex)[:120]})
    return {"ok": True, "fixed": fixed, "blocked": blocked, "managed_pids": sorted(managed_pids)}


def heal_corrupt_state(state_files=None, mnt=None):
    """H06：关键状态 JSON 损坏 → 优先 .bak/.last_good 恢复，否则隔离并重建最小结构。"""
    mnt = mnt or shared_mount()
    files = state_files if state_files is not None else [
        (os.path.join(RAM_HOME, "partition_index.json"), {"volumes": {}, "targets": {}}),
        (os.path.join(RAM_HOME, "settings.json"), {"projects": {}, "pending_links": {}}),
        (os.path.join(RAM_HOME, "supervised_pids.json"), {}),
        (os.path.join(LOG_DIR, "ram_io_stats.json"), {"days": {}}),
        (os.path.join(mnt, ".wb_runtime", "ram_io_phys_kernel.json"), {"ok": False, "disks": 0}),
    ]
    fixed, blocked = [], []
    for path, empty in files:
        if not os.path.exists(path):
            continue
        if isinstance(_read_json(path, None), dict):
            continue
        restored = None
        for suffix in (".bak", ".last_good"):
            cand = path + suffix
            if isinstance(_read_json(cand, None), dict):
                restored = cand
                break
        if restored:
            try:
                shutil.copyfile(restored, path)
                fixed.append({"h": "H06", "file": os.path.basename(path), "action": "restore_backup", "from": os.path.basename(restored)})
                continue
            except OSError as ex:
                blocked.append({"h": "H06", "file": path, "error": str(ex)[:120]})
                continue
        try:
            os.replace(path, path + ".corrupt.%d" % int(time.time()))
            _write_json(path, empty)
            fixed.append({"h": "H06", "file": os.path.basename(path), "action": "quarantine_and_rebuild"})
        except OSError as ex:
            blocked.append({"h": "H06", "file": path, "error": str(ex)[:120]})
    return {"ok": True, "fixed": fixed, "blocked": blocked}


def check_daemon_health():
    """H07：对照清单报告缺失守护；拉起交由 DaemonSupervisor，避免双份守护。"""
    d = _read_json(MANIFEST, {})
    pid_file = os.path.join(RAM_HOME, "supervised_pids.json")
    managed = _read_json(pid_file, {}) or {}
    missing = []
    for e in d.get("daemons", []):
        v = managed.get(e["id"])
        pid = v.get("pid") if isinstance(v, dict) else None
        alive = False
        if pid:
            try:
                os.kill(int(pid), 0)
                alive = True
            except OSError:
                alive = False
        if not alive:
            missing.append(e["id"])
    return {"ok": True, "missing": missing,
            "blocked": [{"h": "H07", "ids": missing, "reason": "交由 DaemonSupervisor 拉起"}] if missing else []}


def check_io_daily(io_mod=None, mnt=None):
    """H08：物理盘当日统计 day 错位/字段缺失 → 触发既有 kernel_sample carry，不改口径。"""
    path = os.path.join(mnt or shared_mount(), ".wb_runtime", "ram_io_phys_kernel.json")
    d = _read_json(path, {})
    today = _day()
    bad = (not isinstance(d, dict) or d.get("day") != today
           or "today_read_mib" not in d or "today_write_mib" not in d)
    fixed = []
    if bad:
        try:
            if io_mod is None:
                import importlib.util
                sp = os.path.join(HERE, ".ram_io.py")
                spec = importlib.util.spec_from_file_location("wb_ram_selfheal_io", sp)
                io_mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(io_mod)
            io_mod.kernel_sample(force_persist=True)
            fixed.append({"h": "H08", "action": "kernel_sample_carry", "day": today})
        except Exception as ex:
            return {"ok": True, "fixed": [], "blocked": [{"h": "H08", "error": str(ex)[:120]}]}
    return {"ok": True, "fixed": fixed, "blocked": []}


def _ram_volumes(lines=None):
    """仅返回带 nodev 的 hfs/apfs 内存盘 [(dev, mount, opts)]，绝不触碰真实磁盘/网络卷。"""
    out = []
    for line in (lines if lines is not None else _mount_lines()):
        if " on " not in line or " (" not in line:
            continue
        dev, rest = line.split(" on ", 1)
        mp, opt = rest.rsplit(" (", 1)
        if "nodev" in opt and ("hfs" in opt or "apfs" in opt):
            out.append((dev.strip(), mp, opt))
    return out


def purge_trash_dir(mount):
    """清空内存盘卷的 .Trashes（应用回收站缓存占位，非持久业务数据）；
    返回 (释放字节, 删除文件数)。仅按文件删除再收空目录，不跟随符号链接。"""
    trash = os.path.join(mount, ".Trashes")
    if os.path.islink(trash) or not os.path.isdir(trash):
        return 0, 0
    freed = 0
    removed = 0
    try:
        os.chmod(trash, 0o700)
    except OSError:
        pass
    for dp, dirs, files in os.walk(trash, topdown=False, followlinks=False):
        try:
            os.chmod(dp, 0o700)
        except OSError:
            pass
        for n in files:
            p = os.path.join(dp, n)
            try:
                st = os.lstat(p)
                os.unlink(p)
                freed += st.st_size
                removed += 1
            except OSError:
                pass
        for n in dirs:
            p = os.path.join(dp, n)
            try:
                if not os.path.islink(p):
                    os.rmdir(p)
            except OSError:
                pass
    return freed, removed


def heal_volume_trash(lines=None):
    """H09：内存盘 .Trashes 回收站残留（QQ 等把已删图片移入卷回收站）→ 清空释放空间。
    只处理 nodev 内存盘；真实磁盘/备份卷永不处理。
    旧挂载缺 noowners 时先在线 mount -u -o nobrowse,noowners：否则用户态删不动 .Trashes 内
    root 创建的只读文件，删除又会经 Finder 再进回收站浪费一次写入。"""
    fixed, blocked, checked = [], [], []
    for dev, mp, opt in _ram_volumes(lines):
        checked.append(mp)
        if "noowners" not in opt:
            try:
                subprocess.run(["/sbin/mount", "-u", "-o", "nobrowse,noowners", mp],
                               capture_output=True, timeout=5)
                fixed.append({"h": "H09", "mount": mp, "action": "add_noowners"})
            except (OSError, subprocess.SubprocessError):
                pass
        freed, removed = purge_trash_dir(mp)
        if removed:
            item = {"h": "H09", "mount": mp, "action": "purge_volume_trash",
                    "removed": removed, "freed_mib": round(freed / 1048576.0, 4)}
            if not freed and os.path.isdir(os.path.join(mp, ".Trashes")):
                blocked.append(item)
            else:
                fixed.append(item)
    return {"ok": True, "fixed": fixed, "blocked": blocked, "checked": checked}


def self_heal():
    """一次完整巡检：启动与每 300s 定期执行；结果汇总并节流写日志。"""
    t0 = time.time()
    idx = _read_json(os.path.join(RAM_HOME, "partition_index.json"), {})
    mounts = _parse_mounts()
    checks = {
        "H01": heal_duplicate_mounts(mounts),
        "H02": heal_legacy_volume(idx, mounts),
        "H03": heal_dangling_targets(idx),
        "H04": heal_pending_links(),
        "H05": heal_orphan_daemons(),
        "H06": heal_corrupt_state(),
        "H07": check_daemon_health(),
        "H08": check_io_daily(),
        "H09": heal_volume_trash(),
    }
    fixed = [x for r in checks.values() for x in r.get("fixed", [])]
    blocked = [x for r in checks.values() for x in r.get("blocked", [])]
    actions = ["%s:%s" % (x.get("h"), x.get("action") or x.get("reason") or "") for x in fixed + blocked]
    _log_fix(fixed, blocked, actions)
    return {"ok": True, "ts": _now(), "elapsed_ms": int((time.time() - t0) * 1000),
            "checks": {k: {"ok": v.get("ok", True),
                           "fixed": len(v.get("fixed", [])),
                           "blocked": len(v.get("blocked", []))}
                       for k, v in checks.items()},
            "fixed": fixed, "blocked": blocked,
            "details": checks}


def main():
    res = self_heal()
    compact = {k: v for k, v in res.items() if k != "details"}
    print(json.dumps(compact, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
