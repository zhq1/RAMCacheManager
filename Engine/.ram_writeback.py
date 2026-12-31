#!/usr/bin/env python3
"""CleanUp 内存盘主副本 + 磁盘延迟回写。

程序通过符号链接读写 /Volumes/RAMcache/CleanUp 下的主副本；
磁盘保留 backing 副本，达到变更量/时间阈值后增量同步。

子命令：
  --migrate   备份并迁移到内存盘（会退出 CleanUp 进程）
  --rollback  回写后撤销符号链接，恢复磁盘原目录
  --ensure    确保内存盘副本与符号链接存在（容量脚本调用）
  --flush     强制回写全部目标（关机/睡眠/切盘前调用）
  --status    输出各目标状态
  --daemon    后台守护，按阈值/周期回写；收到 SIGTERM/SIGINT/SIGHUP 立即强制回写

磁盘读写数据在 records 目标内：
  disk-activity.json（实时采样）、disk-activity-daily.json（按天汇总）、
  DiskProcessHistory/YYYY-MM-DD.json（按进程历史）。
"""
import argparse
import ctypes, ctypes.util
import fcntl
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import time

HOME = os.path.expanduser("~")
RAM_HOME = os.environ.get("WB_RAM_HOME", os.path.join(HOME, "Library", "Application Support", "RAMCacheManager"))
REPO = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
MNT = os.environ.get("WB_RAM_MNT", "/Volumes/RAMcache")
RAM_ROOT = os.path.join(MNT, "CleanUp")
BACK_ROOT = os.path.join(RAM_HOME, "内存盘回写")
STATE = os.path.join(RAM_HOME, "日志", "ram_writeback.state")
LOCK = os.path.join(RAM_HOME, "日志", ".ram_writeback.lock")
ARCHIVE_PARENT = os.path.join(RAM_HOME, "归档")
# 定期写盘频率：大块变更立即写，其余最多 30 秒写一次；关机/睡眠另由信号与通知强制写
MIN_BYTES = int(os.environ.get("WB_RAM_WRITEBACK_MIN_BYTES", str(256 * 1024)))
MAX_INTERVAL = int(os.environ.get("WB_RAM_WRITEBACK_MAX_INTERVAL", "30"))
TICK = int(os.environ.get("WB_RAM_WRITEBACK_TICK", "5"))
# 智能缓写（cleanup:<name>.smart_writeback，默认开）：低 IO / 应用退出 / 关机时才写回
SMART_COOLDOWN = float(os.environ.get("WB_RAM_SMART_COOLDOWN", "120"))
SMART_RECHECK = float(os.environ.get("WB_RAM_SMART_RECHECK", "60"))
SMART_MAX_CHECK = int(os.environ.get("WB_RAM_SMART_MAX_CHECK", "2"))
SMART_EXIT_PRI_WINDOW = float(os.environ.get("WB_RAM_SMART_EXIT_WINDOW", "300"))
_SMART_MOD = None
_SMART_PREV = None
_SMART_EXIT_TS = 0.0
_SMART_QUIET = {}
MENU_APP = "/Applications/CleanUp.app/Contents/Library/LoginItems/CleanUp_Menu.app"
MAIN_APP = "/Applications/CleanUp.app"

# nettop 异常守卫：仅「长时间 + 高 CPU」判定为异常并强制结束，短时正常诊断不误杀
NETTOP_MIN_AGE = int(os.environ.get("WB_NETTOP_GUARD_MIN_AGE", "60"))
NETTOP_MIN_CPU = int(os.environ.get("WB_NETTOP_GUARD_MIN_CPU", "30"))
NETTOP_MIN_PCT = int(os.environ.get("WB_NETTOP_GUARD_MIN_PCT", "50"))
NETTOP_LOG = os.path.join(RAM_HOME, "日志", "nettop_guard.log")
_libc = ctypes.CDLL(ctypes.util.find_library("c"))

TARGETS = [
    {
        "name": "caches",
        "src": os.path.join(HOME, "Library/Caches/com.Aodo365.CleanUpOffline"),
        "ram": os.path.join(RAM_ROOT, "Caches"),
        "backing": os.path.join(BACK_ROOT, "Caches"),
        "kind": "dir",
    },
    # 用户历史统计（records/Menu/HTTPStorages）属于不可再生数据，必须留在物理盘：
    # 内存盘重建/卸载会导致 CleanUp 年度读写热力图与历史统计丢失，仅可再生 caches 纳管。
]


def disabled_names():
    """读取 settings.json 中被用户关闭的 CleanUp 子项；默认空集。"""
    try:
        with open(os.path.join(RAM_HOME, "settings.json"), encoding="utf-8") as f:
            return set(json.load(f).get("cleanup_disabled") or [])
    except Exception:
        return set()


def active_targets():
    dis = disabled_names()
    return [t for t in TARGETS if t["name"] not in dis]


def _set_disabled(name, disabled):
    path = os.path.join(RAM_HOME, "settings.json")
    try:
        with open(path, encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception:
        cfg = {}
    cur = set(cfg.get("cleanup_disabled") or [])
    if disabled:
        cur.add(name)
    else:
        cur.discard(name)
    cfg["cleanup_disabled"] = sorted(cur)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _run(cmd, timeout=10):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout)
        return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()
    except Exception as e:
        return 1, "", str(e)


def _parent(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)


def _copy(src, dst):
    """复制目录或文件；dst 不存在时创建。"""
    _parent(dst)
    if os.path.isdir(src):
        shutil.copytree(src, dst, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns(".TemporaryItems", ".Trashes", ".fseventsd"))
    else:
        shutil.copy2(src, dst)


def _record_backing(to_disk=0, from_disk=0):
    if to_disk <= 0 and from_disk <= 0:
        return
    try:
        spec = importlib.util.spec_from_file_location(
            "wb_writeback_io", os.path.join(os.path.dirname(os.path.abspath(__file__)), ".ram_io.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        try:
            _caller = sys._getframe(1).f_code.co_name
        except Exception:
            _caller = "?"
        mod.record_backing(ram_to_disk=int(to_disk), disk_to_ram=int(from_disk),
                           path=os.path.join(os.path.dirname(STATE), "ram_backing_io.json"), source="writeback:" + _caller)
    except Exception:
        pass


def _tree_bytes(path):
    total = 0
    if not os.path.isdir(path):
        return 0
    for dp, _, fns in os.walk(path, followlinks=False):
        for fn in fns:
            p = os.path.join(dp, fn)
            if os.path.islink(p):
                continue
            try:
                total += os.lstat(p).st_size
            except OSError:
                pass
    return total


def _size(path):
    try:
        return os.path.getsize(path) if os.path.isfile(path) else 0
    except OSError:
        return 0


def read_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def write_state(state):
    try:
        _parent(STATE)
        with open(STATE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, sort_keys=True)
    except OSError:
        pass


def ram_mounted():
    return os.path.isdir(MNT)


_PART_MOD = None
_PART_MOD_MTIME = 0.0


def linked(src, ram):
    if not os.path.islink(src):
        return False
    try:
        if os.path.realpath(src) == os.path.realpath(ram):
            return True
    except OSError:
        return False
    # A 方案：识别每程序独立小卷的托管软链（按 mtime 缓存模块）
    global _PART_MOD, _PART_MOD_MTIME
    try:
        import importlib.util
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".ram_partitions.py")
        mt = os.path.getmtime(p)
        if _PART_MOD is None or mt != _PART_MOD_MTIME:
            spec = importlib.util.spec_from_file_location("wb_ram_partitions_wb", p)
            if spec is None:
                return False
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _PART_MOD, _PART_MOD_MTIME = mod, mt
        return bool(_PART_MOD.linked_partition(src))
    except Exception:
        return False


def ensure_target(t, allow_migrate=False):
    """确保 RAM 副本、磁盘 backing、原路径符号链接存在。"""
    if not ram_mounted():
        return False, "ram_unmounted"
    src, ram, backing = t["src"], t["ram"], t["backing"]
    if t["kind"] == "dir":
        os.makedirs(backing, exist_ok=True)
        empty = not os.path.isdir(ram) or not os.listdir(ram)
        if empty and os.path.isdir(backing):
            moved = _tree_bytes(backing)
            _copy(backing, ram)
            _record_backing(from_disk=moved)
        os.makedirs(ram, exist_ok=True)
    else:
        _parent(ram)
        _parent(backing)
        empty = (not os.path.exists(ram)) or \
                (os.path.isfile(ram) and os.path.getsize(ram) == 0 and
                 os.path.isfile(backing) and os.path.getsize(backing) > 0)
        if empty:
            if os.path.exists(backing):
                moved = os.path.getsize(backing)
                _copy(backing, ram)
                _record_backing(from_disk=moved)
            else:
                with open(ram, "w"):
                    pass

    if linked(src, ram):
        return True, "linked"
    if os.path.islink(src):
        return False, "symlink_mismatch"
    if os.path.exists(src):
        if not allow_migrate:
            return False, "src_real_exists"
        shutil.move(src, backing)
        _parent(src)
        os.symlink(ram, src)
        return True, "migrated"
    _parent(src)
    os.symlink(ram, src)
    return True, "linked"


def _snapshot(root):
    out = {}
    if not os.path.isdir(root):
        return out
    for dp, _, fn in os.walk(root):
        for name in fn:
            p = os.path.join(dp, name)
            try:
                st = os.stat(p)
            except OSError:
                continue
            out[os.path.relpath(p, root)] = (st.st_size, st.st_mtime_ns // 1000000000)
    return out


def changed_bytes(t):
    ram, backing = t["ram"], t["backing"]
    if t["kind"] == "file":
        if not os.path.exists(ram):
            return _size(backing)
        if not os.path.exists(backing):
            return _size(ram)
        s1, m1 = _size(ram), int(os.path.getmtime(ram))
        s2, m2 = _size(backing), int(os.path.getmtime(backing))
        return max(s1, s2) if (s1 != s2 or m1 != m2) else 0
    a, b = _snapshot(ram), _snapshot(backing)
    total = 0
    for rel in set(a) | set(b):
        if rel not in a:
            total += b[rel][0]
        elif rel not in b:
            total += a[rel][0]
        elif a[rel][0] != b[rel][0] or a[rel][1] != b[rel][1]:
            total += max(a[rel][0], b[rel][0])
    return total


def flush_target(t, force=False, changed=None):
    if not ram_mounted():
        return False
    ok, _ = ensure_target(t)
    if not ok:
        return False
    if changed is None:
        changed = changed_bytes(t)
    if not force and changed == 0:
        return False
    state = read_state()
    prev = state.get(t["name"], {})
    last = float(prev.get("last_flush", 0) or 0)
    elapsed = time.time() - last
    if not force and changed < MIN_BYTES and elapsed < MAX_INTERVAL:
        return False
    if t["kind"] == "dir":
        rc, _, err = _run(["/usr/bin/rsync", "-a", "--delete", t["ram"] + "/", t["backing"] + "/"])
        if rc != 0:
            print("WRITEBACK_RSYNC_ERR %s %s" % (t["name"], err), flush=True)
            return False
    else:
        try:
            shutil.copy2(t["ram"], t["backing"])
        except OSError as e:
            print("WRITEBACK_COPY_ERR %s %r" % (t["name"], e), flush=True)
            return False
    _record_backing(to_disk=changed)
    state[t["name"]] = {"last_flush": time.time(), "last_bytes": changed}
    write_state(state)
    return True


def _smart_mod():
    global _SMART_MOD
    if _SMART_MOD is None:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".ram_smartwb.py")
        if not os.path.isfile(path):
            _SMART_MOD = False
        else:
            try:
                spec = importlib.util.spec_from_file_location("wb_smartwb_cleanup", path)
                m = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(m)
                _SMART_MOD = m
            except Exception:
                _SMART_MOD = False
    return _SMART_MOD or None


def _smart_projects():
    m = _smart_mod()
    if m:
        try:
            return m.read_projects()
        except Exception:
            pass
    try:
        with open(os.path.join(RAM_HOME, "settings.json"), encoding="utf-8") as f:
            return (json.load(f) or {}).get("projects") or {}
    except Exception:
        return {}


def _smart_on(projects, t):
    v = (projects or {}).get("cleanup:" + t["name"])
    if isinstance(v, dict) and "smart_writeback" in v:
        return bool(v.get("smart_writeback"))
    return True  # 默认每个项目都开


def _cleanup_running():
    try:
        r = subprocess.run(["pgrep", "-f", "CleanUp.app/Contents/MacOS/"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2)
        return r.returncode == 0
    except Exception:
        return False


def smart_flush_tick(now=None, low_override=None):
    """智能缓写：仅已链接内存盘且开启 smart_writeback 的 CleanUp 目标；
    物理盘低 IO 或 CleanUp 退出后的优先窗口内，按距上次写回最久优先串行写回 1 个。"""
    global _SMART_PREV, _SMART_EXIT_TS
    if not ram_mounted():
        return []
    now = time.time() if now is None else float(now)
    m = _smart_mod()
    learn = None
    rate = 0.0
    why = ""
    urgent = False
    fresh = False
    if low_override is None:
        low = False
        if m:
            try:
                fresh, rate, why = m.io_sample(now)
                prof = m.load_profile()
                low, rate, why, _th = m.adaptive_low(now, prof, sample_rate=rate, fresh=fresh)
                learn = (m, prof)
                urgent = isinstance(why, str) and why.startswith("battery_")
            except Exception:
                low = False
    else:
        low = bool(low_override)
    running = _cleanup_running()
    exited_now = (_SMART_PREV is True and not running)
    if _SMART_PREV is None:
        _SMART_PREV = running
    else:
        _SMART_PREV = running
    if exited_now:
        _SMART_EXIT_TS = now
    pri_window = exited_now or (now - _SMART_EXIT_TS) <= SMART_EXIT_PRI_WINDOW
    if not (low or pri_window):
        return []
    projects = _smart_projects()
    try:
        state = read_state()
    except Exception:
        state = {}
    cands = []
    for t in active_targets():
        if not linked(t["src"], t["ram"]):
            continue  # 只有勾选了内存盘的项目才走缓写
        if not _smart_on(projects, t):
            continue
        prev = state.get(t["name"]) if isinstance(state.get(t["name"]), dict) else {}
        last = float(prev.get("last_flush", 0) or 0)
        cd = SMART_COOLDOWN
        if learn:
            try:
                cd = m.target_cooldown("cleanup:" + t["name"], learn[1], SMART_COOLDOWN, now)
            except Exception:
                cd = SMART_COOLDOWN
            if urgent:
                try:
                    cd = min(cd, float(getattr(m, "URGENT_COOLDOWN", 45) or 45))
                except Exception:
                    cd = min(cd, 45.0)
        if now - last < cd:
            continue
        cands.append((last, t["name"], t))
    cands.sort(key=lambda x: (x[0], x[1]))
    _quiet_ttl = SMART_RECHECK
    if urgent and m is not None:
        try:
            _quiet_ttl = min(_quiet_ttl, float(getattr(m, "URGENT_RECHECK", 30) or 30))
        except Exception:
            _quiet_ttl = min(_quiet_ttl, 30.0)
    for name in list(_SMART_QUIET):
        if now - _SMART_QUIET[name] >= _quiet_ttl:
            _SMART_QUIET.pop(name, None)
    written = []
    checks = 0
    for _last, _name, t in cands:
        if checks >= SMART_MAX_CHECK or written:
            break  # 单轮串行最多写 1 个任务，避免抢占真实磁盘
        if t["name"] in _SMART_QUIET:
            continue
        checks += 1
        try:
            ch = changed_bytes(t)
        except Exception:
            continue
        if ch == 0:
            _SMART_QUIET[t["name"]] = now
            continue
        if flush_target(t, force=False, changed=ch):
            written.append(t["name"])
            _SMART_QUIET.pop(t["name"], None)
    if learn and fresh:
        try:
            # 电池紧急写回不代表该时段写 IO 低：不把强制写样本标成 low
            m.observe(learn[1], now, rate, low=(False if urgent else low))
            for name in written:
                m.observe_target(learn[1], "cleanup:" + name, now, 0, flushed=True)
            m.save_profile_throttled(learn[1], now)
        except Exception:
            pass
    if written:
        print("SMART_WB low=%d pri=%d urgent=%d written=%s"
              % (1 if low else 0, 1 if pri_window else 0, 1 if urgent else 0,
                 ",".join(written)), flush=True)
    return written


def flush_all(force=True):
    if not ram_mounted():
        return 0
    if force:
        return sum(1 for t in active_targets() if flush_target(t, force=True))
    projects = _smart_projects()
    n = 0
    for t in active_targets():
        if _smart_on(projects, t):
            continue  # 智能缓写接管：低 IO / 退出 / 关机时由 smart_flush_tick 写回
        if flush_target(t, force=False):
            n += 1
    return n


def stop_cleanup():
    _run(["osascript", "-e", 'tell application "CleanUp" to quit'], timeout=5)
    _run(["pkill", "-f", MAIN_APP + "/Contents/MacOS/CleanUp"], timeout=5)
    _run(["pkill", "-f", MENU_APP + "/Contents/MacOS/CleanUp_Menu"], timeout=5)
    for _ in range(10):
        rc, out, _ = _run(["pgrep", "-f", MENU_APP + "/Contents/MacOS/CleanUp_Menu"], timeout=3)
        if rc != 0 or not out:
            break
        time.sleep(0.3)


def start_cleanup_menu():
    rc, _, err = _run(["open", "-a", MENU_APP], timeout=8)
    if rc != 0:
        rc, _, err = _run(["open", "-n", MENU_APP], timeout=8)
    if rc != 0:
        rc, _, err = _run([MENU_APP + "/Contents/MacOS/CleanUp_Menu",
                           "--network-traffic-collector"], timeout=8)
    if rc != 0:
        print("RELAUNCH_WARN %s" % err, flush=True)


def migrate(only=None):
    if not ram_mounted():
        print("错误：内存盘未挂载，先执行 chrome_ram_disk.sh ensure", file=sys.stderr)
        return 1
    flush_all(force=True)
    stop_cleanup()
    stamp = time.strftime("%Y%m%d_%H%M%S")
    archive = os.path.join(ARCHIVE_PARENT, "CleanUp内存盘回写_" + stamp)
    os.makedirs(archive, exist_ok=True)
    for t in TARGETS:
        if only and t["name"] != only:
            continue
        src, backing = t["src"], t["backing"]
        if linked(src, t["ram"]):
            print("SKIP linked %s" % t["name"])
            continue
        if os.path.islink(src):
            print("错误：%s 是指向其它位置的符号链接，拒绝覆盖" % src, file=sys.stderr)
            return 1
        if os.path.exists(src):
            _copy(src, os.path.join(archive, t["name"]))
            if os.path.exists(backing):
                empty = (os.path.isdir(backing) and not os.listdir(backing)) or \
                        (os.path.isfile(backing) and os.path.getsize(backing) == 0)
                if not empty:
                    print("错误：backing 已存在且非空，拒绝迁移 %s" % t["name"], file=sys.stderr)
                    return 1
                # 沙箱禁止 rmdir/unlink；空 backing 改名让位，不删除数据
                os.rename(backing, backing + ".empty_" + stamp)
            shutil.move(src, backing)
        ok, why = ensure_target(t, allow_migrate=True)
        print("%s %s -> %s" % (t["name"], why, t["ram"]))
        if not ok:
            return 1
    if only:
        _set_disabled(only, False)
    start_cleanup_menu()
    print("备份目录：%s" % archive)
    return 0


def rollback(only=None):
    flush_all(force=True)
    stop_cleanup()
    for t in TARGETS:
        if only and t["name"] != only:
            continue
        src, backing = t["src"], t["backing"]
        if linked(src, t["ram"]):
            os.unlink(src)
        elif os.path.islink(src):
            print("错误：%s 指向非本方案目标，跳过" % src, file=sys.stderr)
            continue
        if os.path.exists(backing):
            _parent(src)
            shutil.move(backing, src)
            print("RESTORED %s" % t["name"])
    if only:
        _set_disabled(only, True)
    start_cleanup_menu()
    return 0


def _proc_bsd_info(pid):
    """返回 (ppid, start_sec, user_ns, sys_ns)；失败返回 None。"""
    buf = ctypes.create_string_buffer(4096)
    n = ctypes.c_uint32(4096)
    if _libc.proc_pidinfo(pid, 2, 0, buf, n) < 200:
        return None
    u32 = ctypes.cast(buf, ctypes.POINTER(ctypes.c_uint32))
    u64 = ctypes.cast(buf, ctypes.POINTER(ctypes.c_uint64))
    return (u32[4], u64[15], u64[19], u64[20])


def _log_nettop(msg):
    line = "%s %s\n" % (time.strftime("%F %T"), msg)
    try:
        os.makedirs(os.path.dirname(NETTOP_LOG), exist_ok=True)
        with open(NETTOP_LOG, "a") as f:
            f.write(line)
    except Exception:
        pass


def nettop_guard_check():
    """检测长时间高 CPU 的 nettop 并 SIGKILL；仅异常时写一行日志。"""
    try:
        out = subprocess.check_output(["pgrep", "-x", "nettop"], text=True, timeout=2)
        pids = [int(x) for x in out.split()]
    except Exception:
        return 0
    now = time.time()
    killed = 0
    for pid in pids:
        info = _proc_bsd_info(pid)
        if not info:
            continue
        _, start, user_ns, sys_ns = info
        age = max(0.0, now - start)
        cpu = (user_ns + sys_ns) / 1e9
        if age < NETTOP_MIN_AGE or cpu < NETTOP_MIN_CPU:
            continue
        pct = cpu / age * 100.0
        if pct < NETTOP_MIN_PCT:
            continue
        try:
            os.kill(pid, signal.SIGKILL)
            killed += 1
            _log_nettop("KILL pid=%d age=%.0fs cpu=%.0fs avg_pct=%.0f%%" % (pid, age, cpu, pct))
        except ProcessLookupError:
            pass
        except Exception as e:
            _log_nettop("KILL_FAIL pid=%d err=%r" % (pid, e))
    return killed


def status():
    state = read_state()
    print("ram_mounted=%s min_bytes=%d max_interval=%d" % (ram_mounted(), MIN_BYTES, MAX_INTERVAL))
    print("nettop_guard min_age=%ds min_cpu=%ds min_pct=%d%%" % (
        NETTOP_MIN_AGE, NETTOP_MIN_CPU, NETTOP_MIN_PCT))
    for t in TARGETS:
        why = "linked" if linked(t["src"], t["ram"]) else (
            "symlink_mismatch" if os.path.islink(t["src"]) else
            "src_real_exists" if os.path.exists(t["src"]) else "missing")
        print("%s link=%s ram=%s backing=%s changed=%d last_flush=%s" % (
            t["name"], why, os.path.exists(t["ram"]), os.path.exists(t["backing"]),
            changed_bytes(t), state.get(t["name"], {}).get("last_flush", 0)))


def ensure_all():
    if not ram_mounted():
        return 1
    ok = True
    for t in active_targets():
        good, why = ensure_target(t)
        if not good:
            print("ENSURE_WARN %s %s" % (t["name"], why), flush=True)
            ok = False
    return 0 if ok else 1


def daemon():
    os.makedirs(os.path.dirname(LOCK), exist_ok=True)
    with open(LOCK, "w") as f:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        f.write("%d\n" % os.getpid())
        f.flush()
        stop = {"v": False}

        def on_signal(_signum, _frame):
            stop["v"] = True

        # 关机/注销时 launchd 发送 SIGTERM；SIGHUP 用于手动触发落盘退出
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, on_signal)
        while not stop["v"]:
            try:
                _mt = globals().get("_MEMTRIM_MOD")
                if _mt is None:
                    import importlib.util as _ilu
                    _sp = _ilu.spec_from_file_location("wb_memtrim", os.path.join(os.path.dirname(os.path.abspath(__file__)), ".ram_memtrim.py"))
                    _mt = _ilu.module_from_spec(_sp)
                    _sp.loader.exec_module(_mt)
                    globals()["_MEMTRIM_MOD"] = _mt
                _mt.maybe()
                if _mt.should_recycle(48):
                    os._exit(0)
            except Exception:
                pass
            try:
                nettop_guard_check()
            except Exception as e:
                print("NETTOP_GUARD_ERR %r" % (e,), flush=True)
            try:
                ensure_all()
                flush_all(force=False)
                smart_flush_tick()
            except Exception as e:
                print("WRITEBACK_LOOP_ERR %r" % (e,), flush=True)
            # 分段等待，保证关机信号 0.25s 内响应并进入最终强制回写
            for _ in range(max(1, int(TICK * 4))):
                if stop["v"]:
                    break
                time.sleep(0.25)
        print("WRITEBACK_SHUTDOWN_FLUSH", flush=True)
        flush_all(force=True)
    return 0


def main():
    p = argparse.ArgumentParser()
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--daemon", action="store_true")
    g.add_argument("--ensure", action="store_true")
    g.add_argument("--flush", action="store_true")
    g.add_argument("--status", action="store_true")
    g.add_argument("--migrate", action="store_true")
    g.add_argument("--rollback", action="store_true")
    g.add_argument("--nettop-check", action="store_true")
    p.add_argument("--only", default=None)
    args = p.parse_args()
    if args.daemon:
        return daemon()
    if args.ensure:
        return ensure_all()
    if args.flush:
        return 0 if flush_all(force=True) >= 0 else 1
    if args.nettop_check:
        print("nettop_killed=%d" % nettop_guard_check())
        return 0
    if args.status:
        status()
        return 0
    if args.migrate:
        return migrate(only=args.only)
    return rollback(only=args.only)


if __name__ == "__main__":
    sys.exit(main())
