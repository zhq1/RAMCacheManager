#!/usr/bin/env python3
"""CleanUp 内存盘主副本 + 磁盘延迟回写。

程序通过符号链接读写 /Volumes/ChromeRAMCache/CleanUp 下的主副本；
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
import ctypes
import ctypes.util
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
MNT = os.environ.get("WB_RAM_MNT", "/Volumes/ChromeRAMCache")
RAM_ROOT = os.path.join(MNT, "CleanUp")
BACK_ROOT = os.path.join(RAM_HOME, "内存盘回写")
STATE = os.path.join(RAM_HOME, "日志", "ram_writeback.state")
LOCK = os.path.join(RAM_HOME, "日志", ".ram_writeback.lock")
ARCHIVE_PARENT = os.path.join(RAM_HOME, "归档")
# 定期写盘频率：大块变更立即写，其余最多 30 秒写一次；关机/睡眠另由信号与通知强制写
MIN_BYTES = int(os.environ.get("WB_RAM_WRITEBACK_MIN_BYTES", str(256 * 1024)))
MAX_INTERVAL = int(os.environ.get("WB_RAM_WRITEBACK_MAX_INTERVAL", "30"))
TICK = int(os.environ.get("WB_RAM_WRITEBACK_TICK", "5"))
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
    {
        "name": "http",
        "src": os.path.join(HOME, "Library/HTTPStorages/com.Aodo365.CleanUpOffline"),
        "ram": os.path.join(RAM_ROOT, "HTTPStorages"),
        "backing": os.path.join(BACK_ROOT, "HTTPStorages"),
        "kind": "dir",
    },
    {
        "name": "records",
        "src": os.path.join(HOME, "Library/Application Support/com.Aodo365.CleanUpOffline/records"),
        "ram": os.path.join(RAM_ROOT, "records"),
        "backing": os.path.join(BACK_ROOT, "records"),
        "kind": "dir",
    },
    {
        # 该 JSON 会被 CleanUp 原子替换，必须按目录做符号链接，不能链接单文件
        "name": "menu_history",
        "src": os.path.join(HOME, "Library/Application Support/com.Aodo365.CleanUpOffline.Menu"),
        "ram": os.path.join(RAM_ROOT, "Menu"),
        "backing": os.path.join(BACK_ROOT, "Menu"),
        "kind": "dir",
    },
]


def _run(cmd, timeout=10):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()
    except Exception as e:
        return 1, "", str(e)


def _parent(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)


def _copy(src, dst):
    """复制目录或文件；dst 不存在时创建。"""
    _parent(dst)
    if os.path.isdir(src):
        shutil.copytree(src, dst, dirs_exist_ok=True)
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


def linked(src, ram):
    if not os.path.islink(src):
        return False
    try:
        return os.path.realpath(src) == os.path.realpath(ram)
    except OSError:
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


def flush_target(t, force=False):
    if not ram_mounted():
        return False
    ok, _ = ensure_target(t)
    if not ok:
        return False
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


def flush_all(force=True):
    if not ram_mounted():
        return 0
    return sum(1 for t in TARGETS if flush_target(t, force=force))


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


def migrate():
    if not ram_mounted():
        print("错误：内存盘未挂载，先执行 chrome_ram_disk.sh ensure", file=sys.stderr)
        return 1
    flush_all(force=True)
    stop_cleanup()
    stamp = time.strftime("%Y%m%d_%H%M%S")
    archive = os.path.join(ARCHIVE_PARENT, "CleanUp内存盘回写_" + stamp)
    os.makedirs(archive, exist_ok=True)
    for t in TARGETS:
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
    start_cleanup_menu()
    print("备份目录：%s" % archive)
    return 0


def rollback():
    flush_all(force=True)
    stop_cleanup()
    for t in TARGETS:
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
    for t in TARGETS:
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
                nettop_guard_check()
            except Exception as e:
                print("NETTOP_GUARD_ERR %r" % (e,), flush=True)
            try:
                ensure_all()
                flush_all(force=False)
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
        return migrate()
    return rollback()


if __name__ == "__main__":
    sys.exit(main())
