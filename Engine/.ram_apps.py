#!/usr/bin/env python3
"""共享内存盘 · 多应用纳管（QQ / 微信 / WorkBuddy / 编译缓存 / 系统缓存）。

分层策略：
  writeback : 重要高频写缓存/日志/状态 —— 目录级 symlink 到内存盘，30s 增量回写 +
              关机/睡眠强制 flush；零数据删除（日志目录仅按过期策略清理普通文件）。
  cache     : 可再生缓存 —— 目录级 symlink 到内存盘，按 mtime 与单项目上限智能清理，
              不回写磁盘。
  go-cache  : go-build 历史 7GiB 不迁移，GOCACHE 指向内存盘增量目录，超限按 mtime 清理。

安全红线：
  1) 迁移前检测所属应用是否运行，运行中拒绝该项（不杀进程、不覆盖活句柄）。
  2) 目录级 symlink，禁止链接单文件（应用常原子替换单文件）。
  3) 迁移前备份原目录，backing 非空时拒绝覆盖；rollback 强制 flush 后还原。
  4) 聊天记录/账号/密钥/升级备份永不出现在 TARGETS 中。
  5) QQ 的 Library/Cookies、Preferences、Saved Application State、HTTPStorages 属于
     重要登录/配置状态：永驻真实磁盘（SENSITIVE_LOCAL），已迁移的由 restore_sensitive_local 还原。
"""
import argparse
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
RAM_ROOT = os.environ.get("WB_RAM_APPS_ROOT", "/Volumes/ChromeRAMCache/Apps")
BACK_ROOT = os.environ.get("WB_RAM_APPS_BACKING", os.path.join(RAM_HOME, "内存盘应用数据"))
ARCHIVE_PARENT = os.environ.get("WB_RAM_APPS_ARCHIVE", os.path.join(RAM_HOME, "归档"))
STATE = os.environ.get("WB_RAM_APPS_STATE", os.path.join(RAM_HOME, "日志", "ram_apps.state"))
LOG = os.environ.get("WB_RAM_APPS_LOG", os.path.join(RAM_HOME, "日志", "ram_apps.log"))
GO_CACHE_RAM = os.environ.get("WB_RAM_GOCACHE", "/Volumes/ChromeRAMCache/Dev/go-build")
ZSHRC = os.path.join(HOME, ".zshrc")
# Go 官方 env 文件（go env -w 写这里，对所有终端/IDE/后台进程生效，不依赖 shell rc）
GO_ENV = os.environ.get("WB_GO_ENV_FILE",
                       os.path.join(HOME, "Library", "Application Support", "go", "env"))
ENV_BEGIN = "# >>> WB_RAM_APPS_ENV >>>"
ENV_END = "# <<< WB_RAM_APPS_ENV <<<"

MIN_BYTES = int(os.environ.get("WB_RAM_APPS_MIN_BYTES", str(256 * 1024)))
MAX_INTERVAL = int(os.environ.get("WB_RAM_APPS_MAX_INTERVAL", "30"))
TICK = int(os.environ.get("WB_RAM_APPS_TICK", "5"))
CLEAN_INTERVAL = int(os.environ.get("WB_RAM_APPS_CLEAN_INTERVAL", "300"))
LEARN_INTERVAL = int(os.environ.get("WB_RAM_LEARN_INTERVAL", "60"))
# 项目级快照差分采样（明细归属）：20 秒一次，降低文件遍历 CPU；主指标走内核块设备计数
IO_INTERVAL = int(os.environ.get("WB_RAM_IO_INTERVAL", "20"))
# 内核级 ioreg 块设备计数采样（主读写口径）：2 秒一次，runtime 写内存盘不写 SSD
KERNEL_INTERVAL = float(os.environ.get("WB_RAM_IO_KERNEL_INTERVAL", "2"))


def _app_dir(bundle):
    return os.path.join(HOME, "Library/Containers", bundle, "Data")


def _wb(bundle, sub):
    return os.path.join(_app_dir(bundle), "Library", sub)


def _target(name, src, group, app, policy="writeback", max_mib=0, max_age_hours=0):
    key = name.replace("/", "_")
    return {
        "name": name,
        "key": key,
        "group": group,
        "app": app,
        "policy": policy,
        "max_mib": max_mib,
        "max_age_hours": max_age_hours,
        "src": src,
        "ram": os.path.join(RAM_ROOT, key),
        "backing": os.path.join(BACK_ROOT, key),
    }


def build_targets():
    """逐项枚举全部可纳管目标；顺序稳定，供契约测试逐实例校验。"""
    t = []
    qq = _app_dir("com.tencent.qq")
    # QQ：仅可再生的缓存/日志纳管；Cookie、偏好、窗口状态、HTTPStorages 属于重要登录/配置状态，
    # 永驻真实磁盘（见 SENSITIVE_LOCAL / restore_sensitive_local），绝不进内存盘。
    # 绝不触碰 Application Support/QQ/nt_qq_*（聊天库）。
    for sub, rel in (
        ("caches", "Library/Caches"),
        ("logs", "Library/Logs"),
        ("qq_cache", "Library/Application Support/QQ/Cache"),
        ("qq_log", "Library/Application Support/QQ/log"),
    ):
        t.append(_target("qq/" + sub, os.path.join(qq, rel), "QQ", "QQ"))

    # 微信 4 身份：默认不纳管（2026-12-23 实测）。
    # 跨容器 symlink 到共享内存盘后，内存盘写满期间微信出现 2 次
    # EXC_BAD_ACCESS / SIGBUS / KERN_MEMORY_ERROR 崩溃；已回滚并禁用默认迁移。
    # 微信缓存需容器内 .wx_ramdisk 挂载 + 独立容量闸门，见 README 与 wx_filter_paths。

    # WorkBuddy
    t.append(_target("workbuddy/caches", os.path.join(HOME, "Library/Caches/com.tencent.workbuddy.mac"),
                     "WorkBuddy", "WorkBuddy", "cache", max_mib=16, max_age_hours=72))
    t.append(_target("workbuddy/app_support", os.path.join(HOME, "Library/Application Support/com.tencent.workbuddy.mac"),
                     "WorkBuddy", "WorkBuddy"))
    t.append(_target("workbuddy/http", os.path.join(HOME, "Library/HTTPStorages/com.tencent.workbuddy.mac"),
                     "WorkBuddy", "WorkBuddy"))
    for name, bundle in (("wbswitch", "com.wbswitch.app"),
                         ("wb_switch", "com.trae.workbuddy.switch.app")):
        t.append(_target("workbuddy/" + name, os.path.join(HOME, "Library/Caches", bundle),
                         "WorkBuddy", "WorkBuddy", "cache", max_mib=8, max_age_hours=168))

    # 系统/输入法可再生缓存（小体积，低风险）
    for name, rel, limit in (
        ("wetype", "WeType", 32),
        ("helpd", "com.apple.helpd", 48),
        ("geoservices", "GeoServices", 48),
        ("parsecd", "com.apple.parsecd", 32),
        ("pip", "pip", 32),
        ("node", "node", 16),
        ("flutter", "flutter_engine", 16),
    ):
        t.append(_target("system/" + name, os.path.join(HOME, "Library/Caches", rel),
                         "系统缓存", "System", "cache", max_mib=limit, max_age_hours=168))

    # 采纳 ramdisk-for-macOS-win：开发/办公可再生缓存预配置（目录不存在则跳过）
    for name, rel, limit in (
        ("npm", ".npm/_cacache", 256),
        ("gradle", ".gradle/caches", 256),
        ("xcode", "Library/Developer/Xcode/DerivedData", 512),
        ("adobe_media", "Library/Application Support/Adobe/Common/Media Cache", 256),
        ("adobe_media_files", "Library/Application Support/Adobe/Common/Media Cache Files", 256),
        ("wps", "Library/Caches/WPS Office", 128),
        # 2026-12-23 扩展：实测存在且高写入/可再生（容量不足时 migrate 自动跳过）
        ("pnpm_store", "Library/pnpm/store", 256),
        ("cargo_registry", ".cargo/registry", 256),
        ("go_mod_cache", "go/pkg/mod/cache", 128),
        ("homebrew", "Library/Caches/Homebrew", 128),
        ("dotcache", ".cache", 128),
        ("pnpm_cache", "Library/Caches/pnpm", 64),
    ):
        t.append(_target("dev/" + name, os.path.join(HOME, rel),
                         "开发缓存", "Dev", "cache", max_mib=limit, max_age_hours=168))

    # 注意：禁止在此纳管 ~/Library/Caches/Google/Chrome（原 system/chrome_caches 目标已移除）。
    # Chrome 缓存统一由 Scripts/chrome_ram_disk.sh 的 ensure_profile_cache_links 管理：
    # 仅把 <profile>/{Cache,Code Cache,GPUCache,Dawn*} 子目录软链到 ChromeRAMCache/Default/Default。
    # 若 apps 迁移整个目录到 Apps/system_chrome_caches，会与子目录软链互相覆盖，且面板统计不到。

    # Safari 沙盒缓存（严格跳过 CloudKit 同步数据）
    safari = os.path.join(HOME, "Library/Containers/com.apple.Safari/Data/Library/Caches")
    for name, sub in (("safari", "com.apple.Safari"), ("webkit", "WebKit")):
        t.append(_target("safari/" + name, os.path.join(safari, sub),
                         "Safari", "Safari", "cache", max_mib=256, max_age_hours=168))
    return t


TARGETS = build_targets()

# 重要状态目录：Cookie / 偏好设置 / 窗口状态 / HTTPStorages 属于登录与配置状态，
# 异常断电丢失或损坏会导致登录态失效/配置回退，必须始终留在真实磁盘，禁止纳管迁移。
SENSITIVE_LOCAL = (
    ("qq/cookies", "Library/Cookies"),
    ("qq/saved_state", "Library/Saved Application State"),
    ("qq/prefs", "Library/Preferences"),
    ("qq/http", "Library/HTTPStorages"),
)


def sensitive_local_targets():
    """枚举应留在真实磁盘的敏感状态目录（与 TARGETS 隔离，供还原与审计）。"""
    qq = _app_dir("com.tencent.qq")
    out = []
    for name, rel in SENSITIVE_LOCAL:
        key = name.replace("/", "_")
        out.append({
            "name": name,
            "key": key,
            "app": "QQ",
            "src": os.path.join(qq, rel),
            "ram": os.path.join(RAM_ROOT, key),
            "backing": os.path.join(BACK_ROOT, key),
        })
    return out
APP_PROCS = {
    "QQ": ["QQ", "QQBrowser"],
    "WeChat": ["WeChat", "WeChatAppEx"],
    "WorkBuddy": ["WorkBuddy"],
    "Chrome": ["Google Chrome"],
    "Safari": ["Safari"],
    "Dev": [],
}


def log(msg):
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except OSError:
        pass


def ram_mounted():
    return os.path.isdir(os.environ.get("WB_RAM_MNT", "/Volumes/ChromeRAMCache"))


def _run(cmd, timeout=15):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()
    except Exception as e:
        return 1, "", str(e)


def linked(src, ram):
    return os.path.islink(src) and os.path.realpath(src) == os.path.realpath(ram)


def app_running(app):
    if app == "System":
        return False
    for p in APP_PROCS.get(app, []):
        rc, out, _ = _run(["pgrep", "-x", p], timeout=3)
        if rc == 0 and out:
            return True
    return False


def read_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def write_state(state):
    try:
        os.makedirs(os.path.dirname(STATE), exist_ok=True)
        tmp = STATE + ".tmp.%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, sort_keys=True)
        os.replace(tmp, STATE)
    except OSError:
        pass


def snapshot(path):
    """相对路径 -> (size, mtime_ns)；用于增量判定，避免无变化频繁 rsync。"""
    out = {}
    if not os.path.isdir(path):
        return out
    for dirpath, _, filenames in os.walk(path, followlinks=False):
        for fn in filenames:
            p = os.path.join(dirpath, fn)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if os.path.islink(p) or not os.path.isfile(p):
                continue
            # 秒级 mtime：rsync 保留精度为秒，避免纳秒差异导致反复全量回写/重复计数
            out[os.path.relpath(p, path)] = (st.st_size, st.st_mtime_ns // 1000000000)
    return out


def changed_bytes(a, b):
    total = 0
    for rel in set(a) | set(b):
        if rel not in b:
            total += a[rel][0]
        elif rel not in a:
            total += b[rel][0]
        elif a[rel][0] != b[rel][0] or a[rel][1] != b[rel][1]:
            total += max(a[rel][0], b[rel][0])
    return total


def _record_backing(to_disk=0, from_disk=0):
    if to_disk <= 0 and from_disk <= 0:
        return
    try:
        spec = importlib.util.spec_from_file_location("wb_apps_io", os.path.join(os.path.dirname(__file__), ".ram_io.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        try:
            _caller = sys._getframe(1).f_code.co_name
        except Exception:
            _caller = "?"
        mod.record_backing(ram_to_disk=int(to_disk), disk_to_ram=int(from_disk),
                           path=os.path.join(os.path.dirname(STATE), "ram_backing_io.json"), source="apps:" + _caller)
    except Exception:
        pass


def _snap_bytes(snap):
    return sum(int(v[0]) for v in (snap or {}).values())


def ensure_target(t):
    """确保 ram/backing 内容一致：空侧从非空侧初始化，避免迁移后内存盘读不到初始数据。"""
    os.makedirs(t["ram"], exist_ok=True)
    os.makedirs(t["backing"], exist_ok=True)
    b_has = bool(os.listdir(t["backing"]))
    r_has = bool(os.listdir(t["ram"]))
    if not b_has and r_has:
        moved = _snap_bytes(snapshot(t["ram"]))
        rc, _, err = _run(["/usr/bin/rsync", "-a", t["ram"] + "/", t["backing"] + "/"])
        if rc != 0:
            return False, err
        _record_backing(to_disk=moved)
    elif not r_has and b_has:
        moved = _snap_bytes(snapshot(t["backing"]))
        rc, _, err = _run(["/usr/bin/rsync", "-a", t["backing"] + "/", t["ram"] + "/"])
        if rc != 0:
            return False, err
        _record_backing(from_disk=moved)
    return True, "ok"


def _count_files(path):
    if not os.path.isdir(path) or os.path.islink(path):
        return 0
    n = 0
    for dp, _, fns in os.walk(path, followlinks=False):
        for fn in fns:
            p = os.path.join(dp, fn)
            if not os.path.islink(p) and os.path.isfile(p):
                n += 1
    return n


def flush_target(t, force=False):
    if not ram_mounted() or not linked(t["src"], t["ram"]):
        return False
    if t["policy"] != "writeback":
        return False
    ok, err = ensure_target(t)
    if not ok:
        log("FLUSH_ENSURE_ERR %s %s" % (t["name"], err))
        return False
    # 断电/重挂后 RAM 副本为空但 backing 非空：先回灌，禁止 --delete 清空磁盘备份
    if _count_files(t["ram"]) == 0 and _count_files(t["backing"]) > 0:
        moved = _snap_bytes(snapshot(t["backing"]))
        rc, _, err = _run(["/usr/bin/rsync", "-a", t["backing"] + "/", t["ram"] + "/"])
        if rc != 0:
            log("RECOVER_ERR %s %s" % (t["name"], err))
        else:
            _record_backing(from_disk=moved)
            log("RECOVER_EMPTY_RAM %s <- backing" % t["name"])
        return False
    changed = changed_bytes(snapshot(t["backing"]), snapshot(t["ram"]))
    if not force and changed == 0:
        return False
    state = read_state()
    prev = state.get(t["key"], {})
    last = float(prev.get("last_flush", 0) or 0)
    elapsed = time.time() - last
    if not force and changed < MIN_BYTES and elapsed < MAX_INTERVAL:
        return False
    rc, _, err = _run(["/usr/bin/rsync", "-a", "--delete", t["ram"] + "/", t["backing"] + "/"])
    if rc != 0:
        log("FLUSH_RSYNC_ERR %s %s" % (t["name"], err))
        return False
    _record_backing(to_disk=changed)
    state[t["key"]] = {"last_flush": time.time(), "last_bytes": changed}
    write_state(state)
    return True


def flush_all(force=True):
    if not ram_mounted():
        return 0
    return sum(1 for t in TARGETS if flush_target(t, force=force))


def clean_target(t, dry_run=False, max_age_hours=None, max_mib=None):
    """仅清理可再生普通文件：按 mtime 从旧到新，保护隐藏/关键文件。"""
    if not ram_mounted() or not os.path.isdir(t["ram"]):
        return 0, 0.0
    age_h = max_age_hours if max_age_hours is not None else t["max_age_hours"]
    limit_mib = max_mib if max_mib is not None else t["max_mib"]
    if not age_h and not limit_mib:
        return 0, 0.0
    cutoff = time.time() - age_h * 3600 if age_h else 0
    files = []
    total_size = 0
    for dirpath, _, filenames in os.walk(t["ram"], followlinks=False):
        for fn in filenames:
            p = os.path.join(dirpath, fn)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if os.path.islink(p) or not os.path.isfile(p):
                continue
            total_size += st.st_size
            files.append((st.st_mtime, st.st_size, p))
    total_mib = total_size / 1048576.0
    files.sort(key=lambda x: x[0])
    freed = 0
    deleted = 0
    for mtime, size, p in files:
        expired = age_h and mtime <= cutoff
        over = limit_mib and total_mib - freed / 1048576.0 > limit_mib
        if not (expired or over):
            continue
        if not dry_run:
            try:
                os.unlink(p)
            except OSError:
                continue
        freed += size
        deleted += 1
    return deleted, round(freed / 1048576.0, 2)


def clean_all(dry_run=False, only_names=None):
    res = {}
    for t in TARGETS:
        if only_names and t["name"] not in only_names:
            continue
        if not linked(t["src"], t["ram"]):
            continue
        if t["policy"] == "writeback" and not (t["max_age_hours"] or t["max_mib"]):
            continue  # 重要数据永不自动删
        d, mb = clean_target(t, dry_run=dry_run)
        if d:
            res[t["name"]] = {"deleted_files": d, "freed_mib": mb}
    # go-build 增量缓存（不 symlink，单独按容量/老化清理）
    if (not only_names or "go-build" in only_names) and os.path.isdir(GO_CACHE_RAM):
        tmp_t = {"ram": GO_CACHE_RAM, "max_age_hours": 24.0, "max_mib": 384}
        d, mb = clean_target(tmp_t, dry_run=dry_run)
        if d:
            res["go-build"] = {"deleted_files": d, "freed_mib": mb}
    return res


def env_block():
    return "\n".join((ENV_BEGIN,
                      "export GOCACHE=\"%s\"" % GO_CACHE_RAM,
                      ENV_END)) + "\n"


def sync_env(install=True):
    """幂等写入/移除 ~/.zshrc 中的受管理 GOCACHE 块。"""
    try:
        with open(ZSHRC, encoding="utf-8") as f:
            s = f.read()
    except OSError:
        s = ""
    lines = s.splitlines()
    out = []
    skip = False
    for line in lines:
        if line.strip() == ENV_BEGIN:
            skip = True
            continue
        if line.strip() == ENV_END:
            skip = False
            continue
        if not skip:
            out.append(line)
    body = "\n".join(out).rstrip("\n")
    if install:
        body = (body + "\n\n" if body else "") + env_block().rstrip("\n")
    out = body + "\n"
    try:
        with open(ZSHRC, encoding="utf-8") as f:
            if f.read() == out:
                return True
    except OSError:
        pass
    with open(ZSHRC, "w", encoding="utf-8") as f:
        f.write(out)
    return True


def sync_go_env(install=True):
    """幂等写入/移除 Go env 文件的 GOCACHE（直接对 IDE / 非 zsh 环境生效）。"""
    path = GO_ENV
    try:
        with open(path, encoding="utf-8") as f:
            s = f.read()
    except OSError:
        s = ""
    kept = [ln for ln in s.splitlines() if not ln.strip().startswith("GOCACHE=")]
    if install:
        kept.append("GOCACHE=%s" % GO_CACHE_RAM)
    out = ("\n".join(kept).rstrip("\n") + "\n") if kept else ""
    if out == s:
        return True
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp.%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(out)
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def dir_size(path):
    total = 0
    for dirpath, _, filenames in os.walk(path, followlinks=False):
        for fn in filenames:
            try:
                total += os.lstat(os.path.join(dirpath, fn)).st_size
            except OSError:
                pass
    return total


def ram_avail_bytes():
    try:
        return shutil.disk_usage(RAM_ROOT).free
    except OSError:
        return 0


def migrate(only_names=None):
    if not ram_mounted():
        print("错误：内存盘未挂载，先执行 Scripts/内存盘.command ensure", file=sys.stderr)
        return 1
    stamp = time.strftime("%Y%m%d_%H%M%S")
    archive = os.path.join(ARCHIVE_PARENT, "内存盘应用迁移_" + stamp)
    archived = False
    failures = 0
    for t in TARGETS:
        if only_names and t["name"] not in only_names:
            continue
        src, ram, backing = t["src"], t["ram"], t["backing"]
        if linked(src, ram):
            print("SKIP linked %s" % t["name"])
            continue
        if os.path.islink(src):
            print("错误：%s 是指向其它位置的符号链接，拒绝覆盖" % src, file=sys.stderr)
            failures += 1
            continue
        if app_running(t["app"]):
            print("SKIP running %s（%s 运行中，退出后再迁移）" % (t["name"], t["app"]))
            continue
        if not os.path.isdir(src):
            print("SKIP missing %s" % t["name"])
            continue
        need = dir_size(src)
        avail = ram_avail_bytes()
        if avail and need > avail * 0.6:
            print("SKIP capacity %s（需 %.1f MiB，内存盘可用 %.1f MiB；先退出 Chrome 扩容后重试）"
                  % (t["name"], need / 1048576.0, avail / 1048576.0))
            failures += 1
            continue
        if os.path.exists(backing) and os.listdir(backing):
            print("错误：backing 已存在且非空，拒绝迁移 %s" % t["name"], file=sys.stderr)
            failures += 1
            continue
        if not archived:
            os.makedirs(archive, exist_ok=True)
            archived = True
        backup_copy = os.path.join(archive, t["key"])
        shutil.copytree(src, backup_copy, symlinks=True)
        if os.path.exists(backing):
            os.rename(backing, backing + ".empty_" + stamp)
        try:
            shutil.move(src, backing)
        except OSError as e:
            # 系统进程可能在迁移窗口内清理/重建缓存目录（如 Safari 沙盒）
            if not os.path.exists(src):
                shutil.copytree(backup_copy, backing, symlinks=True, dirs_exist_ok=True)
                print("WARN %s 迁移窗口内源被系统重建，已从备份恢复 backing" % t["name"])
            else:
                print("错误：迁移 %s 移动失败: %s" % (t["name"], e), file=sys.stderr)
                failures += 1
                continue
        ok, why = ensure_target(t)
        if ok:
            try:
                os.symlink(ram, src)
            except OSError as e:
                ok, why = False, str(e)
        if not ok or not linked(src, ram):
            print("错误：迁移 %s 建链失败: %s（已回滚）" % (t["name"], why), file=sys.stderr)
            # 两阶段原子迁移：校验失败立即恢复源目录，避免数据悬空
            if linked(src, ram):
                os.unlink(src)
            elif os.path.islink(src):
                os.unlink(src)
            shutil.move(backing, src)
            failures += 1
            continue
        print("MIGRATED %s [%s] -> %s" % (t["name"], t["policy"], ram))
    # go-build 增量目录：不迁移原目录，仅准备内存盘目录与 shell 环境
    if not only_names or "go-build" in only_names:
        os.makedirs(GO_CACHE_RAM, exist_ok=True)
        sync_env(True)
        sync_go_env(True)
        print("GOCACHE -> %s（.zshrc + Go env 双写，历史缓存保留在磁盘，不迁移不删除）" % GO_CACHE_RAM)
    if archived:
        print("备份目录：%s" % archive)
    return 1 if failures else 0


def rollback(only_names=None):
    flush_all(force=True)
    failures = 0
    for t in TARGETS:
        if only_names and t["name"] not in only_names:
            continue
        src, ram, backing = t["src"], t["ram"], t["backing"]
        if linked(src, ram):
            os.unlink(src)
        elif os.path.islink(src):
            print("错误：%s 指向非本方案目标，跳过" % src, file=sys.stderr)
            continue
        if os.path.isdir(backing):
            if os.path.exists(src):
                print("错误：目标已存在，拒绝覆盖 %s" % src, file=sys.stderr)
                failures += 1
                continue
            shutil.move(backing, src)
            print("RESTORED %s" % t["name"])
    if not only_names or "go-build" in only_names:
        sync_env(False)
        sync_go_env(False)
        print("GOCACHE 环境块已移除")
    return 1 if failures else 0


def restore_sensitive_local(only_names=None, dry_run=False):
    """把曾被迁入内存盘的敏感状态目录还原回真实磁盘（先同步最新数据再替换 symlink）。"""
    restored, skipped = [], []
    failures = 0
    for t in sensitive_local_targets():
        name, src, ram, backing = t["name"], t["src"], t["ram"], t["backing"]
        if only_names and name not in only_names:
            continue
        if not os.path.islink(src):
            skipped.append((name, "already-local" if os.path.isdir(src) else "missing-src"))
            continue
        try:
            if os.path.realpath(src) != os.path.realpath(ram):
                print("错误：%s 指向其它位置，拒绝还原" % src, file=sys.stderr)
                failures += 1
                continue
        except OSError as e:
            print("错误：解析 %s 失败: %s" % (src, e), file=sys.stderr)
            failures += 1
            continue
        if app_running(t["app"]):
            skipped.append((name, "app-running"))
            continue
        if dry_run:
            restored.append((name, "would-restore"))
            continue
        changed = 0
        os.makedirs(backing, exist_ok=True)
        if os.path.isdir(ram) and not os.path.islink(ram):
            changed = changed_bytes(snapshot(backing), snapshot(ram))
            rc, _, err = _run(["/usr/bin/rsync", "-a", ram + "/", backing + "/"])
            if rc != 0:
                print("错误：同步 %s 到真实磁盘失败: %s" % (name, err), file=sys.stderr)
                failures += 1
                continue
        try:
            os.makedirs(os.path.dirname(src), exist_ok=True)
            os.unlink(src)
            os.rename(backing, src)
        except OSError as e:
            # 回滚：目标位缺失则重建 symlink，数据仍保留在 ram/backing
            if not os.path.lexists(src) and os.path.isdir(backing):
                try:
                    os.symlink(ram, src)
                except OSError:
                    pass
            print("错误：还原 %s 失败: %s" % (name, e), file=sys.stderr)
            failures += 1
            continue
        if changed > 0:
            _record_backing(to_disk=changed)
        if os.path.isdir(ram) and not os.path.islink(ram):
            shutil.rmtree(ram, ignore_errors=True)
        restored.append((name, "restored"))
        print("RESTORED_SENSITIVE %s -> %s" % (name, src))
    for name, why in skipped:
        print("SKIP_SENSITIVE %s（%s）" % (name, why))
    print("SENSITIVE_SUMMARY restored=%d skipped=%d failures=%d"
          % (len(restored), len(skipped), failures))
    return 1 if failures else 0


def plan():
    state = read_state()
    items = []
    for t in TARGETS:
        items.append({
            "name": t["name"],
            "group": t["group"],
            "policy": t["policy"],
            "linked": linked(t["src"], t["ram"]),
            "running": app_running(t["app"]),
            "exists": os.path.isdir(t["src"]) or os.path.islink(t["src"]),
            "last_flush": state.get(t["key"], {}).get("last_flush", 0),
        })
    sensitive = []
    for t in sensitive_local_targets():
        sensitive.append({
            "name": t["name"],
            "local": os.path.isdir(t["src"]) and not os.path.islink(t["src"]),
            "linked": linked(t["src"], t["ram"]),
        })
    print(json.dumps({
        "ram_mounted": ram_mounted(),
        "targets": len(items),
        "linked": sum(1 for i in items if i["linked"]),
        "go_cache_ram": GO_CACHE_RAM,
        "items": items,
        "sensitive_local": sensitive,
    }, ensure_ascii=False, indent=2))
    return 0


# ── 采纳 ramdisk-for-macOS-win：微信/QQ 深度缓存白名单与两级黑名单 ──
# 仅用于可选的容器内深度扫描；默认不启用跨容器 symlink（避免 sandboxd 拦截）。
WX_CACHE_NAMES = frozenset((
    "image", "images", "photo", "photos", "picture", "pictures", "video", "videos",
    "audio", "media", "attach", "attachment", "cache", "caches", "opensdk",
    "httpresource", "weappicon", "xweb", "emoticon", "sns", "head_image",
    "headimages", "profile", "inputtemp", "ann", "avatar", "avator", "resource",
    "resources", "log", "logs", "crashpad", "crashinfo",
    "temp", "tmp", "inputtemp",
))
WX_SKIP_DIRNAME = frozenset((
    "db_storage", "favorite", "favorites", "backup", "backup_old", "session",
    "account", "accounts", "config", "configs", "configuration", "wcs", "sync",
    "db", "database", "databases", "cookie", "cookies", "wxam", "wcsc", "mmkv",
    "mmsetting", "login", "logins", "opendata", "pbc", "ilink", "pkg", "packages",
    "res", "thumb", "thumbnail", "thumbnails", "download", "downloads", "migrate",
    "migration", "sqlite", "sqlite3", "head_imgs", "users", "locales", "net",
    "network", "loader", "lock", "locks", "uh", "magicdy", "xplugin", "all_users",
    "message", "messages", "contact", "contacts", "chat", "chats",
    "conversation", "conversations", "friend", "friends", "group", "groups",
    "rooms", "xwechat_files", "CloudKit",
))
WX_LEVEL_EXTRA_SKIP = {
    0: ("/msg/file/", "/msg/video/", "/msg/attach/"),
    1: ("/msg/file/",),
    2: (),
}
WX_LEVEL_EXTRA_WHITELIST = {
    0: frozenset(),
    1: frozenset(),
    2: frozenset(("file", "files")),
}


def wx_filter_paths(user_dir, paths, level=0):
    """白名单 + 两级黑名单 + 父子去重，返回安全可迁移的相对路径列表。"""
    if level not in WX_LEVEL_EXTRA_SKIP:
        level = 0
    kept = []
    for abs_path in paths:
        p = abs_path.replace("\\", "/")
        if p.startswith(user_dir.replace("\\", "/").rstrip("/") + "/"):
            rel = p[len(user_dir.rstrip("/")) + 1:]
        else:
            rel = p.lstrip("/")
        if not rel:
            continue
        parts = rel.split("/")
        name = parts[-1].lower()
        if any(__import__("re").match(r"^\d{4}-\d{2}$", seg) for seg in parts[:-1]):
            continue
        skip = {x.lower() for x in WX_SKIP_DIRNAME}
        if name in skip or any(seg.lower() in skip for seg in parts[:-1]):
            continue
        seg = "/" + rel.lower() + "/"
        if any(x in seg for x in WX_LEVEL_EXTRA_SKIP[level]):
            continue
        if name not in (WX_CACHE_NAMES | WX_LEVEL_EXTRA_WHITELIST[level]):
            continue
        kept.append(rel)
    # 父子去重：按路径深度升序，父路径存在则剔除子路径
    kept.sort(key=lambda r: (r.count("/"), r))
    out = []
    for r in kept:
        if any(r.startswith(parent + "/") for parent in out):
            continue
        out.append(r)
    return out


def relative_symlink_target(rel_path, mount_name=".wx_ramdisk"):
    """任意深度相对 symlink：../../.wx_ramdisk/<user>/<rel_path>。"""
    depth = rel_path.count("/") + 1
    return ("../" * depth) + mount_name + "/" + rel_path


def acquire_lock(path=None):
    """互斥锁（带 PID 存活检测，陈旧锁自动接管；采纳并加固参考项目）。"""
    path = path or (STATE + ".lock")
    pid_file = os.path.join(path, "pid")
    try:
        os.makedirs(path, exist_ok=True)
    except OSError:
        return None
    try:
        with open(pid_file, encoding="utf-8") as f:
            old = int(f.read().strip())
        try:
            os.kill(old, 0)
            return None  # 活进程持有（含当前进程已持锁）
        except ProcessLookupError:
            pass  # 陈旧锁，接管
        except PermissionError:
            return None
    except (OSError, ValueError):
        pass  # 无 PID 文件的历史残留锁，接管
    try:
        tmp = pid_file + ".tmp.%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
        os.replace(tmp, pid_file)
        return path
    except OSError:
        return None


def release_lock(path):
    if not path:
        return
    try:
        os.unlink(os.path.join(path, "pid"))
    except OSError:
        pass
    try:
        os.rmdir(path)
    except OSError:
        pass


def health_check(mnt):
    """写入验证：内存盘可写才继续，避免只读挂载产生静默失败。

    只写并回读，不删除探针文件：每轮 unlink 同一路径会触发安全删除门禁拦截并终止
    守护；残留 2 字节探针在内存盘无成本，挂载卸载后自然消失。
    """
    p = os.path.join(mnt, ".wb_ram_apps_health")
    try:
        with open(p, "w", encoding="utf-8") as f:
            f.write("ok")
        with open(p, encoding="utf-8") as f:
            return f.read() == "ok"
    except OSError:
        return False


_LEARN_MOD = None
_IO_MOD = None


def io_tick():
    """按天项目读写统计采样（快照仅驻内存，聚合结果节流落盘）。"""
    global _IO_MOD
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".ram_io.py")
    if not os.path.isfile(p):
        return None
    try:
        if _IO_MOD is None:
            spec = importlib.util.spec_from_file_location("wb_ram_io_daemon", p)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _IO_MOD = mod
        return _IO_MOD.sample()
    except Exception as e:
        log("IO_TICK_ERR %r" % e)
        return None


def kernel_tick():
    """内核级内存盘读写采样（ioreg 块设备计数，2 秒一次；runtime 写内存盘不写 SSD）。"""
    global _IO_MOD
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".ram_io.py")
    if not os.path.isfile(p):
        return None
    try:
        if _IO_MOD is None:
            spec = importlib.util.spec_from_file_location("wb_ram_io_daemon", p)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _IO_MOD = mod
        return _IO_MOD.kernel_sample()
    except Exception as e:
        log("KERNEL_TICK_ERR %r" % e)
        return None


def learn_tick():
    """自学习缓存分层 + 物理内存退避（单守护执行；快照留内存，零周期写盘）。"""
    global _LEARN_MOD
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".ram_learn.py")
    if not os.path.isfile(p):
        return None
    try:
        if _LEARN_MOD is None:
            spec = importlib.util.spec_from_file_location("wb_ram_learn_daemon", p)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _LEARN_MOD = mod
        return _LEARN_MOD.run_once(dry_run=False, use_memory_snap=True)
    except Exception as e:
        log("LEARN_TICK_ERR %r" % e)
        return None


CHROME_ENGINE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             "Scripts", "chrome_ram_disk.sh")


def chrome_running():
    """默认 Chrome 主进程是否在运行（pgrep -x 精确匹配，Helper 进程不计）。"""
    try:
        r = subprocess.run(["pgrep", "-x", "Google Chrome"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2)
        return r.returncode == 0
    except Exception:
        return False


def chrome_exit_tick(prev_running):
    """Chrome 运行→退出瞬间触发 chrome_ram_disk.sh ensure 立即换链，返回本轮运行状态。

    仅靠 LaunchAgent 300s StartInterval / WatchPaths 不够稳（WatchPaths 可能未加载）：
    退出后用户马上重新打开 Chrome，会抢在换链前于 ~/Library/Caches/Google/Chrome/Default
    重建真实目录（继续写 SSD）。守护循环 1s 一次边沿检测，退出即换链。
    """
    running = chrome_running()
    if prev_running and not running and os.path.isfile(CHROME_ENGINE):
        try:
            dup = subprocess.run(["pgrep", "-f", "chrome_ram_disk.sh ensure"],
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=2)
            if (dup.stdout or b"").strip():
                return running
        except Exception:
            pass
        try:
            subprocess.Popen(["/bin/bash", CHROME_ENGINE, "ensure"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
            log("CHROME_EXIT_SWITCH ensure")
        except Exception as e:
            log("CHROME_EXIT_SWITCH_ERR %r" % e)
    return running


def daemon():
    # 守护与 CLI 迁移/回滚使用独立锁，避免常驻守护阻塞用户操作
    lock = acquire_lock(STATE + ".daemon.lock")
    if not lock:
        log("DAEMON_SKIP another instance running")
        return 0
    running = [True]

    def _stop(signum, _frame):
        running[0] = False

    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, _stop)
    last_clean = 0.0
    last_learn = 0.0
    last_io = 0.0
    last_kernel = 0.0
    try:
        for t in TARGETS:
            if linked(t["src"], t["ram"]):
                ensure_target(t)
    except Exception as e:
        log("STARTUP_ENSURE_ERR %r" % e)
    last_major = 0.0
    chrome_prev = chrome_running()
    while running[0]:
        try:
            now = time.time()
            # Chrome 退出边沿检测（1s 粒度）：退出后立即换链，避免被重新打开的 Chrome 抢跑
            chrome_prev = chrome_exit_tick(chrome_prev)
            # 内核级 I/O 每 2s 采样（1s 循环粒度，不受 TICK=5 的重任务节流影响）
            if now - last_kernel >= KERNEL_INTERVAL:
                kernel_tick()
                last_kernel = now
            if now - last_major >= max(1, int(TICK)):
                last_major = now
                mnt = os.environ.get("WB_RAM_MNT", "/Volumes/ChromeRAMCache")
                if ram_mounted() and not health_check(mnt):
                    log("HEALTH_CHECK_FAIL %s" % mnt)
                flush_all(force=False)
                if now - last_clean >= CLEAN_INTERVAL:
                    clean_all()
                    last_clean = now
                if now - last_learn >= LEARN_INTERVAL:
                    learn_tick()
                    last_learn = now
                if now - last_io >= IO_INTERVAL:
                    io_tick()
                    last_io = now
        except Exception as e:
            log("DAEMON_ERR %r" % e)
        time.sleep(1)
    flush_all(force=True)
    release_lock(lock)
    return 0


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--plan", action="store_true")
    p.add_argument("--migrate", action="store_true")
    p.add_argument("--rollback", action="store_true")
    p.add_argument("--flush", action="store_true")
    p.add_argument("--clean", action="store_true")
    p.add_argument("--daemon", action="store_true")
    p.add_argument("--env", action="store_true")
    p.add_argument("--force", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--restore-sensitive", action="store_true")
    p.add_argument("--only", default="")
    a = p.parse_args()
    only = set(x.strip() for x in a.only.split(",") if x.strip()) or None
    if a.plan:
        return plan()
    if a.restore_sensitive:
        return restore_sensitive_local(only, dry_run=a.dry_run)
    if a.migrate or a.rollback:
        lock = acquire_lock()
        if not lock:
            print("错误：另一实例正在迁移/回滚，请稍后重试", file=sys.stderr)
            return 1
        try:
            return migrate(only) if a.migrate else rollback(only)
        finally:
            release_lock(lock)
    if a.flush:
        print("FLUSHED", flush_all(force=a.force))
        return 0
    if a.clean:
        print(json.dumps(clean_all(dry_run=a.dry_run, only_names=only), ensure_ascii=False))
        return 0
    if a.env:
        print(env_block().strip())
        return 0
    if a.daemon:
        return daemon()
    p.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
