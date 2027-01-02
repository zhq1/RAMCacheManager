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
import contextlib
import importlib.util
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time

HOME = os.path.expanduser("~")
HERE = os.path.dirname(os.path.abspath(__file__))
RAM_HOME = os.environ.get("WB_RAM_HOME", os.path.join(HOME, "Library", "Application Support", "RAMCacheManager"))
MNT = os.environ.get("WB_RAM_MNT", "/Volumes/RAMcache")
VOLATILE_MNT = os.environ.get("WB_RAM_VOLATILE_MNT", os.path.join(RAM_HOME, "WBVolatileLogs"))


def _vram_logs_root():
    """高频日志显存目录（.ram_vram_logs.py 管理）；测试/部署可用环境变量覆盖。"""
    return os.environ.get("WB_VRAM_LOGS_ROOT") or os.path.join(
        os.environ.get("WB_VRAM_MNT") or os.environ.get("WB_RAM_VRAM_MNT")
        or "/Volumes/RAMCacheVRAM", "_logs")
RAM_ROOT = os.environ.get("WB_RAM_APPS_ROOT", os.path.join(MNT, "Apps"))
BACK_ROOT = os.environ.get("WB_RAM_APPS_BACKING", os.path.join(RAM_HOME, "内存盘应用数据"))
ARCHIVE_PARENT = os.environ.get("WB_RAM_APPS_ARCHIVE", os.path.join(RAM_HOME, "归档"))
STATE = os.environ.get("WB_RAM_APPS_STATE", os.path.join(RAM_HOME, "日志", "ram_apps.state"))
LOG = os.environ.get("WB_RAM_APPS_LOG", os.path.join(RAM_HOME, "日志", "ram_apps.log"))
PROJECTS_SETTINGS = os.environ.get("WB_RAM_PROJECTS_SETTINGS", os.path.join(RAM_HOME, "projects.json"))


def _go_cache_ram():
    """GOCACHE 默认目标：显存卷 gocache-local 优先（独享配额+守护驱逐白名单），
    显存未挂载再退回内存盘 Dev/go-build。可用 WB_RAM_GOCACHE 覆盖。"""
    vram = (os.environ.get("WB_VRAM_MNT") or os.environ.get("WB_RAM_VRAM_MNT")
            or "/Volumes/RAMCacheVRAM")
    if os.path.ismount(vram):
        return os.path.join(vram, "gocache-local")
    return os.path.join(MNT, "Dev/go-build")


def _target_alive(path):
    """目标是否落在活着的位置：/Volumes 路径看卷是否挂载，其余看目录存在（可写）。"""
    if path.startswith("/Volumes/"):
        vol = path.split("/", 3)[2]
        return os.path.ismount(os.path.join("/Volumes", vol))
    return os.path.isdir(path) or os.path.isdir(os.path.dirname(path))


def _live_go_cache():
    """env_block 输出目标：显式覆盖优先，其次按存活探测逐级回退；全死返回 None。"""
    ov = os.environ.get("WB_RAM_GOCACHE")
    if ov and _target_alive(ov):
        return ov
    for cand in (GO_CACHE_RAM,
                 os.path.join((os.environ.get("WB_VRAM_MNT")
                               or os.environ.get("WB_RAM_VRAM_MNT")
                               or "/Volumes/RAMCacheVRAM"), "gocache-local"),
                 os.path.join(MNT, "Dev/go-build")):
        if cand and _target_alive(cand):
            return cand
    return None


GO_CACHE_RAM = os.environ.get("WB_RAM_GOCACHE", "") or _go_cache_ram()
# 显存离线回退内存盘时的自动清理阈值：共享内存盘仅 ~88MiB，回退缓存必须收紧
GO_CACHE_VRAM_CAP_MIB = float(os.environ.get("WB_RAM_GOCACHE_VRAM_CAP_MIB", "384"))
GO_CACHE_VRAM_TTL_H = float(os.environ.get("WB_RAM_GOCACHE_VRAM_TTL_H", "24"))
GO_CACHE_FALLBACK_CAP_MIB = float(os.environ.get("WB_RAM_GOCACHE_FALLBACK_CAP_MIB", "24"))
GO_CACHE_FALLBACK_TTL_H = float(os.environ.get("WB_RAM_GOCACHE_FALLBACK_TTL_H", "6"))
GO_CACHE_FALLBACK_VOL_RATIO = float(os.environ.get("WB_RAM_GOCACHE_FALLBACK_VOL_RATIO", "0.30"))
GO_CACHE_FALLBACK_FREE_RATIO = float(os.environ.get("WB_RAM_GOCACHE_FALLBACK_FREE_RATIO", "0.25"))


def _is_go_cache_fallback(path):
    """GOCACHE 是否落在内存盘回退目录（显存卷离线后的 Dev/go-build）。"""
    try:
        mnt = os.path.abspath(MNT)
        p = os.path.abspath(path)
        return p == mnt or p.startswith(mnt + os.sep)
    except Exception:
        return False


def _go_cache_cleanup(dry_run=False):
    """GOCACHE 自动清理：显存在线用宽限额度；显存离线回退内存盘时按卷容量
    动态压缩上限 + 老化清理 + 低可用水位提前释放，防止写爆共享内存盘。"""
    p = _live_go_cache()
    if not p or not os.path.isdir(p):
        return {}
    fallback = _is_go_cache_fallback(p)
    age_h = GO_CACHE_FALLBACK_TTL_H if fallback else GO_CACHE_VRAM_TTL_H
    cap = GO_CACHE_FALLBACK_CAP_MIB if fallback else GO_CACHE_VRAM_CAP_MIB
    need_free = 0.0
    if fallback:
        try:
            st = os.statvfs(p)
            total = st.f_blocks * st.f_frsize / 1048576.0
            free = st.f_bavail * st.f_frsize / 1048576.0
            cap = min(GO_CACHE_FALLBACK_CAP_MIB, max(4.0, total * GO_CACHE_FALLBACK_VOL_RATIO))
            if total > 0 and free / total < GO_CACHE_FALLBACK_FREE_RATIO:
                need_free = max(1.0, total * GO_CACHE_FALLBACK_FREE_RATIO - free + 2.0)
                age_h = min(age_h, 2.0)
        except OSError:
            cap = GO_CACHE_FALLBACK_CAP_MIB
    d, mb = clean_target({"ram": p, "max_age_hours": age_h, "max_mib": cap},
                         dry_run=dry_run, need_free_mib=need_free)
    if d:
        return {"go-build": {"deleted_files": d, "freed_mib": mb,
                             "fallback": fallback, "cap_mib": round(cap, 1), "ttl_h": age_h}}
    return {}


ZSHRC = os.path.join(HOME, ".zshrc")
# Go 官方 env 文件（go env -w 写这里，对所有终端/IDE/后台进程生效，不依赖 shell rc）
GO_ENV = os.environ.get("WB_GO_ENV_FILE",
                       os.path.join(HOME, "Library", "Application Support", "go", "env"))
ENV_BEGIN = "# >>> WB_RAM_APPS_ENV >>>"
ENV_END = "# <<< WB_RAM_APPS_ENV <<<"

MIN_BYTES = int(os.environ.get("WB_RAM_APPS_MIN_BYTES", str(256 * 1024)))
ARCHIVE_KEEP = int(os.environ.get("WB_RAM_APPS_ARCHIVE_KEEP", "2"))
MAX_INTERVAL = int(os.environ.get("WB_RAM_APPS_MAX_INTERVAL", "30"))
TICK = int(os.environ.get("WB_RAM_APPS_TICK", "15"))
CLEAN_INTERVAL = int(os.environ.get("WB_RAM_APPS_CLEAN_INTERVAL", "1800"))
# 用户纳入目录（如 ~/.workbuddy/logs）独立有界日志轮转：128 MiB / 48h，仅 .log/.old.log
VOLATILE_LOG_MAX_MIB = int(os.environ.get("WB_RAM_VOLATILE_LOG_MAX_MIB", "128"))
VOLATILE_LOG_MAX_AGE_HOURS = float(os.environ.get("WB_RAM_VOLATILE_LOG_MAX_AGE_HOURS", "48"))
# 自身运行日志上限（落物理盘，仅保留尾部，避免长期单调增长）：8MiB 触发截断到 4MiB。
SELF_LOG_MAX_BYTES = int(os.environ.get("WB_RAM_SELF_LOG_MAX_BYTES", str(8 * 1024 * 1024)))
SELF_LOG_KEEP_BYTES = int(os.environ.get("WB_RAM_SELF_LOG_KEEP_BYTES", str(4 * 1024 * 1024)))

VOLATILE_LOG_SUFFIXES = tuple(
    s.strip().lower() for s in os.environ.get(
        "WB_RAM_VOLATILE_LOG_SUFFIXES", ".log,.old.log").split(",") if s.strip())
# 用户纳入的混合目录里可能存在 .log 后缀的会话/凭据/配置文件（如 sdk/conversations/*.log），
# 轮转必须按路径保护，绝不能只凭后缀删除。
CONVERSATION_PROTECT_PARTS = (
    "conversations", "conversation", "sessions", "session", "projects", "workspace",
    "file-history", "clipboard-images", "memory", "tasks", "todos", "skills",
    "extensions", "auth", "security", "storage", "local_storage", "localstorage",
    "config", "settings", "keys", "keychain", "credentials", "cookies",
)
LEARN_INTERVAL = int(os.environ.get("WB_RAM_LEARN_INTERVAL", "300"))
# 项目级快照差分采样（明细归属）：60 秒一次，降低文件遍历 CPU；主指标走内核块设备计数
IO_INTERVAL = int(os.environ.get("WB_RAM_IO_INTERVAL", "60"))
# 内核级 ioreg 块设备计数采样（主读写口径）：5 秒一次，runtime 写内存盘不写 SSD
KERNEL_INTERVAL = float(os.environ.get("WB_RAM_IO_KERNEL_INTERVAL", "2"))
# 回写快照最小间隔（错峰降 CPU）
FLUSH_MIN_INTERVAL = float(os.environ.get("WB_RAM_APPS_FLUSH_MIN_INTERVAL", "30"))
DAEMON_SLEEP = float(os.environ.get("WB_RAM_APPS_DAEMON_SLEEP", "2"))
_FLUSH_TS = {}
# 智能缓写调度：冷却 / 复查间隔 / 每轮最多检查与写入任务数 / 退出优先窗口 / 可选限速
SMART_COOLDOWN = float(os.environ.get("WB_RAM_SMART_COOLDOWN", "120"))
SMART_RECHECK = float(os.environ.get("WB_RAM_SMART_RECHECK", "60"))
SMART_MAX_CHECK = int(os.environ.get("WB_RAM_SMART_MAX_CHECK", "4"))
SMART_MAX_WRITE = int(os.environ.get("WB_RAM_SMART_MAX_WRITE", "1"))
SMART_EXIT_PRI_WINDOW = float(os.environ.get("WB_RAM_SMART_EXIT_WINDOW", "300"))
SMART_BWLIMIT_KBPS = int(os.environ.get("WB_RAM_SMART_BWLIMIT_KBPS", "0"))
FLUSH_RSYNC_TIMEOUT = int(os.environ.get("WB_RAM_APPS_FLUSH_TIMEOUT", "120"))
_SMART_MOD = None
_SMART_APP_PREV = {}
_SMART_EXIT_PRI = {}
_SMART_TRY = {}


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
    # HTTPStorages（含 SQLite -wal/-shm）属于运行中持续打开的登录/会话状态，不纳入内存盘；
    # 统一列入 SENSITIVE_LOCAL，已迁移的由 restore_sensitive_local 在应用退出后安全还原。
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
        # 不再整体链接 ~/.cache：WorkBuddy editor_sd 等常驻进程会 mmap
        # ~/.cache/fontconfig 长期持有 dev 卷，导致扩容/回收 detach 失败（Resource busy）。
        # uv / puppeteer 已按子目录独立纳管，fontconfig 留真实磁盘。
        ("pnpm_cache", "Library/Caches/pnpm", 64),
        # 上游预设补齐（2026-12-24）：CocoaPods / uv / Puppeteer / Dart Pub
        ("cocoapods", ".cocoapods/repos", 256),
        ("uv", ".cache/uv", 256),
        ("puppeteer", ".cache/puppeteer", 256),
        ("dart_pub", ".pub-cache", 256),
    ):
        t.append(_target("dev/" + name, os.path.join(HOME, rel),
                         "开发缓存", "Dev", "cache", max_mib=limit, max_age_hours=168))

    # 注意：禁止在此纳管 ~/Library/Caches/Google/Chrome（原 system/chrome_caches 目标已移除）。
    # Chrome 缓存统一由 Scripts/chrome_ram_disk.sh 的 ensure_profile_cache_links 管理：
    # 仅把 <profile>/{Cache,Code Cache,GPUCache,Dawn*} 子目录软链到 RAMcache/Default/Default。
    # 若 apps 迁移整个目录到 Apps/system_chrome_caches，会与子目录软链互相覆盖，且面板统计不到。

    # Safari 沙盒缓存（严格跳过 CloudKit 同步数据）
    safari = os.path.join(HOME, "Library/Containers/com.apple.Safari/Data/Library/Caches")
    for name, sub in (("safari", "com.apple.Safari"), ("webkit", "WebKit")):
        t.append(_target("safari/" + name, os.path.join(safari, sub),
                         "Safari", "Safari", "cache", max_mib=256, max_age_hours=168))
    return t


def _discovered_targets(static):
    """只读加载智能发现缓存，把已交叉验证存在的开发缓存目录接入迁移引擎。

    不创建任何目录、不安装软件；发现项与静态预设/敏感目录严格去重。
    """
    cache = os.environ.get(
        "WB_RAM_DEV_DISCOVER_CACHE",
        os.path.join(RAM_HOME, "logs", "dev_discovered.json"))
    try:
        with open(cache, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return []
    if not isinstance(d, dict) or not isinstance(d.get("found"), list):
        return []
    try:
        if time.time() - float(d.get("ts", 0)) > 3600:
            return []
    except (TypeError, ValueError):
        return []
    existing = {os.path.realpath(t["src"]) for t in static}
    # 同一 name 会生成同一 key/ram/backing，发现的重复项只保留首个，避免反复迁移同一目标
    seen_names = {t.get("name") for t in static if t.get("name")}
    out = []
    for item in d["found"]:
        if not isinstance(item, dict):
            continue
        name = item.get("name", "")
        p = os.path.abspath(item.get("path", ""))
        if not (isinstance(name, str) and name.startswith("dev/auto_")):
            continue
        if name in seen_names:
            continue
        rest = name[len("dev/"):]
        if any(c in rest for c in ("/", "\\", "..", " ")) or not rest.strip("_"):
            continue
        if not p.startswith(HOME + os.sep) or p == HOME:
            continue
        low = p.lower()
        if any(s in low for s in ("cookies", "preferences", "keychain", "login", "accounts",
                                  "signal", "message", "httpstorages")):
            continue
        rp = os.path.realpath(p)
        # 已链接到本方案内存盘的发现项须继续保留在 TARGETS，否则界面无法断开
        if os.path.islink(p) and not rp.startswith(os.path.realpath(RAM_ROOT) + os.sep):
            continue
        if not os.path.isdir(rp):
            continue
        if rp in existing or any(rp.startswith(e + os.sep) for e in existing):
            continue
        out.append(_target(name, p, "开发缓存", "Dev", "cache",
                           max_mib=256, max_age_hours=168))
        existing.add(rp)
        seen_names.add(name)
    return out


def _user_folder_targets(static):
    """读取 settings.json.user_folders：用户勾选纳入内存盘的扫描文件夹 → 动态纳管目标。

    只读配置、不创建目录；路径严格限定用户主目录内、非敏感目录；enabled=False 的项不生成目标。
    """
    settings = os.environ.get("WB_RAM_SETTINGS", os.path.join(RAM_HOME, "settings.json"))
    try:
        with open(settings, encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        return []
    uf = cfg.get("user_folders") if isinstance(cfg, dict) else None
    if not isinstance(uf, dict):
        return []
    existing = set()
    for t in static:
        try:
            existing.add(os.path.realpath(t["src"]))
        except OSError:
            pass
    out = []
    for fid, meta in sorted(uf.items()):
        if not isinstance(meta, dict) or not meta.get("enabled"):
            continue
        if not re.match(r"^[A-Za-z0-9_-]{4,40}$", str(fid)):
            continue
        p = os.path.abspath(os.path.expanduser(str(meta.get("path") or "")))
        if not p.startswith(HOME + os.sep) or p == HOME:
            continue
        low = p.lower()
        if any(tok in low for tok in ("/library/keychains", "/cookies", "keychain",
                                      "/login data", "/local state", "/httpstorages")):
            continue
        rp = os.path.realpath(p)
        if rp in existing or not os.path.isdir(p):
            # 已纳入项即使当前目录是软链也需保留在 TARGETS 中以便断开/回滚
            if not (os.path.isdir(p) or os.path.islink(p)):
                continue
        if rp in existing:
            continue
        name = "user/auto_" + fid
        policy = str(meta.get("policy") or "writeback")
        if policy not in ("cache", "writeback"):
            policy = "writeback"
        t = _target(name, p, "用户纳入", str(meta.get("app") or "User"),
                    policy, max_mib=VOLATILE_LOG_MAX_MIB,
                    max_age_hours=VOLATILE_LOG_MAX_AGE_HOURS)
        t["title"] = str(meta.get("title") or meta.get("name") or os.path.basename(p))
        t["category"] = str(meta.get("category") or "应用数据")
        t["user_folder"] = True
        # 用户纳入目录可能混有会话/数据库/凭据：有界轮转只碰 .log/.old.log，其余永不删
        t["clean_suffixes"] = VOLATILE_LOG_SUFFIXES
        t["volatile"] = True
        # 若软链已切到独立可变卷/显存日志目录，轮转与链接校验跟随新位置
        if os.path.islink(p):
            rp = os.path.realpath(p)
            if VOLATILE_MNT and rp.startswith(os.path.realpath(VOLATILE_MNT) + os.sep):
                t["ram"] = rp
                t["volatile_volume"] = True
            else:
                try:
                    vlog = os.path.realpath(_vram_logs_root())
                    if rp == vlog or rp.startswith(vlog + os.sep):
                        t["ram"] = rp
                        t["volatile_volume"] = True
                        t["vram_logs"] = True
                except OSError:
                    pass
        out.append(t)
        existing.add(rp)
    return out


STATIC_TARGETS = build_targets()
_DEV_DISCOVERED_TARGETS = _discovered_targets(STATIC_TARGETS)


def _fresh_targets():
    """按当前 settings.json 重建目标列表（用户自选文件夹可动态增删，不依赖 import 时快照）。"""
    base = STATIC_TARGETS + _DEV_DISCOVERED_TARGETS
    return base + _user_folder_targets(base)


def _refresh_targets():
    """守护进程内刷新全局 TARGETS（挽回写、清理、待生效消费对新建用户目录的可见性）。"""
    global TARGETS
    TARGETS = _fresh_targets()
    return TARGETS


TARGETS = _fresh_targets()

# 重要状态目录：Cookie / 偏好设置 / 窗口状态 / HTTPStorages 属于登录与配置状态，
# 异常断电丢失或损坏会导致登录态失效/配置回退，必须始终留在真实磁盘，禁止纳管迁移。
SENSITIVE_LOCAL = (
    ("qq/cookies", "Library/Cookies", "app"),
    ("qq/saved_state", "Library/Saved Application State", "app"),
    ("qq/prefs", "Library/Preferences", "app"),
    ("qq/http", "Library/HTTPStorages", "app"),
    ("workbuddy/http", "Library/HTTPStorages/com.tencent.workbuddy.mac", "home"),
)


def sensitive_local_targets():
    """枚举应留在真实磁盘的敏感状态目录（与 TARGETS 隔离，供还原与审计）。"""
    qq = _app_dir("com.tencent.qq")
    out = []
    for item in SENSITIVE_LOCAL:
        name, rel = item[0], item[1]
        scope = item[2] if len(item) > 2 else "app"
        key = name.replace("/", "_")
        app = "WorkBuddy" if name.startswith("workbuddy/") else "QQ"
        base = os.path.join(HOME, "") if scope == "home" else qq
        out.append({
            "name": name,
            "key": key,
            "app": app,
            "src": os.path.join(base, rel),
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


_LOG_THROTTLE = {}


def rotate_self_log():
    """自身运行日志有界截断：超过上限保留尾部，原子替换，失败不影响主流程。"""
    try:
        if not os.path.isfile(LOG) or os.path.getsize(LOG) < SELF_LOG_MAX_BYTES:
            return {"rotated": False}
        keep = max(0, int(SELF_LOG_KEEP_BYTES))
        with open(LOG, "rb") as f:
            if keep <= 0:
                f.seek(0, os.SEEK_END)
                tail = b""
            else:
                f.seek(max(0, os.path.getsize(LOG) - keep))
                tail = f.read()
        # 对齐到完整行首，避免从 UTF-8 多字节字符中间截断产生半个字符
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
            f.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except OSError:
        pass


def log_throttled(key, msg, interval=60):
    """高频重复事件去抖，避免长日志刷盘。"""
    now = time.time()
    if now - _LOG_THROTTLE.get(key, 0) < interval:
        return False
    _LOG_THROTTLE[key] = now
    log(msg)
    return True


def ram_mounted():
    return os.path.isdir(os.environ.get("WB_RAM_MNT", "/Volumes/RAMcache"))


def _run(cmd, timeout=15):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout)
        return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()
    except Exception as e:
        return 1, "", str(e)


_PART_MOD = None
_PART_MOD_MTIME = 0.0


def _partition_mod():
    """按 mtime 懒加载独立卷模块，避免守护 1s 循环重复 import。"""
    global _PART_MOD, _PART_MOD_MTIME
    p = os.path.join(HERE, ".ram_partitions.py")
    try:
        mt = os.path.getmtime(p)
    except OSError:
        return None
    if _PART_MOD is None or mt != _PART_MOD_MTIME:
        try:
            spec = importlib.util.spec_from_file_location("wb_ram_partitions_linked", p)
            if spec is None:
                return None
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _PART_MOD, _PART_MOD_MTIME = mod, mt
        except Exception:
            return None
    return _PART_MOD


def linked(src, ram):
    if os.path.islink(src) and os.path.realpath(src) == os.path.realpath(ram):
        return True
    # A 方案：每程序独立小卷的托管软链同样视为「已在内存盘」，
    # 保证 pending_tick / flush / rollback / UI 无需逐处改动即可识别。
    pm = _partition_mod()
    return bool(pm and pm.linked_partition(src))


def linked_ram(t):
    """返回目标当前实际落盘目录：独立卷软链时解析为专有卷路径，否则共享卷路径。"""
    src = t.get("src") or ""
    pm = _partition_mod() if src else None
    dest = pm.linked_partition(src) if pm else ""
    return dest or t["ram"]


_PROC_MAP_MOD_CACHE = {}


def _proc_map():
    p = os.path.join(HERE, ".ram_proc_map.py")
    if not os.path.isfile(p):
        return None
    try:
        key = (p, os.path.getmtime(p), os.path.getsize(p))
    except OSError:
        return None
    hit = _PROC_MAP_MOD_CACHE.get(key)
    if hit is not None:
        return hit
    try:
        spec = importlib.util.spec_from_file_location("wb_ram_proc_map_apps", p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _PROC_MAP_MOD_CACHE.clear()
        _PROC_MAP_MOD_CACHE[key] = mod
        return mod
    except Exception:
        return None


def app_processes(app):
    """返回应用真实进程数（支持多实例）；-1 表示进程快照失败，必须保守判运行中。"""
    pm = _proc_map()
    return pm.app_process_count(app) if pm else -1


def _host_proc_isolated():
    """临时 HOME 自动化测试环境：HOME 被重定向到临时目录，宿主真实进程不代表被模拟环境。"""
    try:
        import pwd
        real_home = pwd.getpwuid(os.getuid()).pw_dir
    except Exception:
        return False
    return os.path.realpath(os.path.expanduser("~")) != os.path.realpath(real_home)


def _pgrep_stubbed():
    """隔离测试注入了 pgrep 桩（PATH 前置自定义 pgrep）时允许读取桩结果。"""
    try:
        p = shutil.which("pgrep") or ""
    except Exception:
        return False
    return bool(p) and not p.startswith("/usr/bin/") and not p.startswith("/bin/")


def app_running(app):
    """多进程占用判定：任一实例运行或快照失败即判运行中，禁止误释放活目录。

    隔离测试环境（HOME 重定向）不读取宿主真实进程；若测试显式注入 pgrep 桩，
    则以桩结果为准，保证运行态可控。
    """
    if app == "System":
        return False
    isolated = _host_proc_isolated()
    if not isolated:
        pm = _proc_map()
        if pm is not None:
            n = pm.app_process_count(app)
            if n != 0:
                return True
    if isolated and not _pgrep_stubbed():
        return False
    if app == "WorkBuddy":
        # WorkBuddy 桌面进程实际位于 WorkBuddy.app/Contents/Frameworks（Helper/Electron）
        # 与 Contents/Resources；仅匹配 Contents/MacOS/ 检测不到，曾导致守护在 WorkBuddy
        # 运行中迁移 ~/.workbuddy/logs（活目录）产生嵌套恢复目录。
        rc, out, _ = _run(["pgrep", "-f", "WorkBuddy.app/Contents/"], timeout=3)
        if rc == 0 and out:
            return True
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


def prune_archives(keep=None):
    """迁移归档只保留最新 keep 份，删除更早备份，避免每次迁移在真实磁盘累积垃圾。"""
    try:
        n_keep = max(0, int(ARCHIVE_KEEP if keep is None else keep))
    except (TypeError, ValueError):
        n_keep = 2
    try:
        names = sorted((n for n in os.listdir(ARCHIVE_PARENT)
                        if os.path.isdir(os.path.join(ARCHIVE_PARENT, n))), reverse=True)
    except OSError:
        return []
    removed = []
    for name in names[n_keep:]:
        try:
            shutil.rmtree(os.path.join(ARCHIVE_PARENT, name))
            removed.append(name)
        except OSError:
            pass
    return removed


def _record_backing(to_disk=0, from_disk=0):
    if to_disk <= 0 and from_disk <= 0:
        return
    try:
        _io_p = os.path.join(os.path.dirname(__file__), ".ram_io.py")
        _st = os.stat(_io_p)
        _sig = (_st.st_mtime_ns, _st.st_size)
        _ent = globals().get("_APPS_IO_MOD")
        if _ent is None or _ent[0] != _sig:
            spec = importlib.util.spec_from_file_location("wb_apps_io", _io_p)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            globals()["_APPS_IO_MOD"] = (_sig, mod)
        else:
            mod = _ent[1]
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
    ram = linked_ram(t)
    os.makedirs(ram, exist_ok=True)
    os.makedirs(t["backing"], exist_ok=True)
    b_has = bool(os.listdir(t["backing"]))
    r_has = bool(os.listdir(ram))
    if not b_has and r_has:
        # cache 策略可再生：RAM 有数据而 backing 为空时不回写真实盘，避免白写 SSD 并重新长出 backing 垃圾
        if t.get("policy") == "cache":
            return True, "ok"
        moved = _snap_bytes(snapshot(ram))
        rc, _, err = _run(["/usr/bin/rsync", "-a", ram + "/", t["backing"] + "/"])
        if rc != 0:
            return False, err
        _record_backing(to_disk=moved)
    elif not r_has and b_has:
        moved = _snap_bytes(snapshot(t["backing"]))
        try:
            free = shutil.disk_usage(ram).free
        except OSError:
            free = 0
        if moved > free:
            # 目标卷放不下整份备份：拒绝半截复制，避免把内存盘写满后产生不完整目录
            return False, "insufficient space: need %.2fMiB free %.2fMiB" % (
                moved / 1048576.0, free / 1048576.0)
        rc, _, err = _run(["/usr/bin/rsync", "-a", t["backing"] + "/", ram + "/"])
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


def flush_target(t, force=False, bwlimit_kbps=0):
    if not ram_mounted() or not linked(t["src"], t["ram"]):
        return False
    # 仅 writeback（需回写）目标写回真实磁盘；cache（可再生缓存）永不回写
    if t["policy"] != "writeback":
        return False
    now = time.time()
    # 错峰：同一目标 FLUSH_MIN_INTERVAL 内仅做一次全目录快照，避免 4 次遍历/5s 的高 CPU
    if not force and now - _FLUSH_TS.get(t["key"], 0.0) < FLUSH_MIN_INTERVAL:
        return False
    _FLUSH_TS[t["key"]] = now
    ram = linked_ram(t)
    ok, err = ensure_target(t)
    if not ok:
        log("FLUSH_ENSURE_ERR %s %s" % (t["name"], err))
        return False
    snap_b = snapshot(t["backing"])
    snap_r = snapshot(ram)
    # 断电/重挂后 RAM 副本为空但 backing 非空：先回灌，禁止 --delete 清空磁盘备份
    if not snap_r and snap_b:
        moved = _snap_bytes(snap_b)
        rc, _, err = _run(["/usr/bin/rsync", "-a", t["backing"] + "/", ram + "/"])
        if rc != 0:
            log("RECOVER_ERR %s %s" % (t["name"], err))
        else:
            _record_backing(from_disk=moved)
            log("RECOVER_EMPTY_RAM %s <- backing" % t["name"])
        return False
    changed = changed_bytes(snap_b, snap_r)
    if not force and changed == 0:
        return False
    state = read_state()
    prev = state.get(t["key"], {})
    last = float(prev.get("last_flush", 0) or 0)
    elapsed = now - last
    if not force and changed < MIN_BYTES and elapsed < MAX_INTERVAL:
        return False
    cmd = ["/usr/bin/rsync", "-a", "--delete"]
    if bwlimit_kbps and int(bwlimit_kbps) > 0:
        cmd.append("--bwlimit=%d" % int(bwlimit_kbps))
    cmd += [ram + "/", t["backing"] + "/"]
    rc, _, err = _run(cmd, timeout=FLUSH_RSYNC_TIMEOUT)
    if rc != 0:
        log("FLUSH_RSYNC_ERR %s %s" % (t["name"], err))
        return False
    _record_backing(to_disk=changed)
    state[t["key"]] = {"last_flush": time.time(), "last_bytes": changed}
    write_state(state)
    return True


def _smart_mod():
    global _SMART_MOD
    if _SMART_MOD is None:
        path = os.path.join(HERE, ".ram_smartwb.py")
        if not os.path.isfile(path):
            _SMART_MOD = False
        else:
            try:
                spec = importlib.util.spec_from_file_location("wb_smartwb_apps", path)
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
    return _project_settings()


def _smart_enabled(projects, t):
    v = (projects or {}).get(t["key"])
    if isinstance(v, dict) and "smart_writeback" in v:
        return bool(v.get("smart_writeback"))
    return True  # 默认每个项目都开


def smart_writeback_tick(now=None, low_override=None):
    """智能缓写：仅处理「已链接内存盘 + 开启 smart_writeback」的目标。

    触发：真实磁盘低 IO；所属应用刚退出（优先窗口内）；（关机由 --flush-shutdown 强制）。
    资源分配：串行写入、每轮最多写 SMART_MAX_WRITE 个、每轮最多检查 SMART_MAX_CHECK 个候选，
    同目标 SMART_COOLDOWN 内不重复写，无变化/未到期的目标 SMART_RECHECK 内不再重查快照。
    优先级：刚退出的应用 > 距上次写回最久 > 上次写回字节更多（增量规模更大）。
    """
    if not ram_mounted():
        return []
    now = time.time() if now is None else float(now)
    m = _smart_mod()
    learn = None
    rate = 0.0
    th = None
    why = ""
    urgent = False
    fresh = False
    if low_override is None:
        low = False
        if m:
            try:
                fresh, rate, why = m.io_sample(now)
                prof = m.load_profile()
                # 电池低电/异常掉电时 adaptive_low 直接返回 low=True（不依赖磁盘采样新鲜度）
                low, rate, why, th = m.adaptive_low(now, prof, sample_rate=rate, fresh=fresh)
                learn = (m, prof)
                urgent = isinstance(why, str) and why.startswith("battery_")
            except Exception:
                low = False
    else:
        low = bool(low_override)
    # 应用退出边沿检测（运行 True -> False），退出后其目录进入高优先级窗口
    exited = set()
    apps = set(t.get("app") for t in TARGETS if t.get("app") and t.get("app") != "System")
    for app in apps:
        running = bool(app_running(app))
        prev = _SMART_APP_PREV.get(app)
        _SMART_APP_PREV[app] = running
        if prev is True and not running:
            exited.add(app)
    projects = _smart_projects()
    try:
        state = read_state()
    except Exception:
        state = {}
    cands = []
    for t in TARGETS:
        if not linked(t["src"], t["ram"]):
            continue  # 只有勾选了内存盘的项目才走缓写
        if t["policy"] != "writeback":
            continue  # 可再生缓存不写回真实磁盘（勾选状态保存，策略变化后生效）
        if not _smart_enabled(projects, t):
            continue
        if not os.path.isdir(linked_ram(t)):
            continue
        if t["app"] in exited:
            _SMART_EXIT_PRI[t["key"]] = now
        pri = (t["app"] in exited
               or now - _SMART_EXIT_PRI.get(t["key"], -1e12) <= SMART_EXIT_PRI_WINDOW)
        if not (low or pri):
            continue
        _recheck = SMART_RECHECK
        if urgent and m is not None:
            try:
                _recheck = min(_recheck, float(getattr(m, "URGENT_RECHECK", 30) or 30))
            except Exception:
                _recheck = min(_recheck, 30.0)
        if now - _SMART_TRY.get(t["key"], -1e12) < _recheck:
            continue
        prev = state.get(t["key"]) if isinstance(state.get(t["key"]), dict) else {}
        last = float(prev.get("last_flush", 0) or 0)
        cd = SMART_COOLDOWN
        if learn:
            try:
                cd = m.target_cooldown(t["key"], learn[1], SMART_COOLDOWN, now)
            except Exception:
                cd = SMART_COOLDOWN
            if urgent:
                try:
                    cd = min(cd, float(getattr(m, "URGENT_COOLDOWN", 45) or 45))
                except Exception:
                    cd = min(cd, 45.0)
        if now - last < cd:
            continue
        last_bytes = int(prev.get("last_bytes", 0) or 0)
        prio = 0 if pri else 1
        if learn:
            try:
                prio = m.priority_score(t["key"], learn[1], now, exited=(t["app"] in exited),
                                        last_flush=last, last_bytes=last_bytes,
                                        base_pri=(0 if pri else 1))
            except Exception:
                pass
        cands.append((prio, last, -last_bytes, t["key"], t))
    cands.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
    written = []
    checks = 0
    checked = []
    for _pri, _last, _lb, key, t in cands:
        if checks >= SMART_MAX_CHECK or len(written) >= SMART_MAX_WRITE:
            break
        checks += 1
        checked.append(key)
        _SMART_TRY[key] = now
        _bw = SMART_BWLIMIT_KBPS
        if urgent and not _bw and m is not None:
            try:
                _bw = int(getattr(m, "URGENT_BWLIMIT_KBPS", 4096) or 4096)
            except Exception:
                _bw = 4096
        if flush_target(t, force=False, bwlimit_kbps=_bw):
            _SMART_EXIT_PRI.pop(key, None)
            written.append(key)
    if learn and fresh:
        try:
            # 电池紧急写回不代表该时段写 IO 低：不把强制写样本标成 low，避免污染安静时段学习
            m.observe(learn[1], now, rate, low=(False if urgent else low))
            for key in checked:
                changed = 0
                if key in written:
                    prev = state.get(key) if isinstance(state.get(key), dict) else {}
                    changed = int(prev.get("last_bytes", 0) or 0)
                m.observe_target(learn[1], key, now, changed_bytes=changed, flushed=(key in written))
            m.save_profile_throttled(learn[1], now)
        except Exception:
            pass
    if written:
        log("SMART_WB low=%d exited=%s written=%s thr=%s urgent=%d why=%s"
            % (1 if low else 0, ",".join(sorted(exited)) or "-", ",".join(written),
               ("%.1f" % th) if th is not None else "-", 1 if urgent else 0, why or "-"))
    return written


def flush_all(force=True, targets=None):
    if not ram_mounted():
        return 0
    n = 0
    projects = None if force else _smart_projects()
    for t in (targets if targets is not None else TARGETS):
        if force:
            ok = flush_target(t, force=True)
        else:
            # 开启智能缓写的目标由 smart_writeback_tick 按低 IO/退出/关机的时机写回
            if _smart_enabled(projects, t):
                continue
            ok = flush_target(t, force=False)
        if ok:
            n += 1
    return n


def clean_target(t, dry_run=False, max_age_hours=None, max_mib=None, need_free_mib=None):
    """仅清理可再生普通文件：按 mtime 从旧到新，保护隐藏/关键文件。

    若目标带 clean_suffixes（用户纳入的混合目录），只把匹配后缀的文件计入候选与容量上限，
    其余数据库/会话/凭据/配置永不删除，也不占用日志轮转额度。
    need_free_mib：卷剩余空间低于安全水位时，额外按需清理最旧文件释放指定空间。
    """
    ram = linked_ram(t)
    if not os.path.isdir(ram):
        return 0, 0.0
    if not (t.get("volatile_volume") or ram_mounted()):
        return 0, 0.0
    age_h = max_age_hours if max_age_hours is not None else t["max_age_hours"]
    limit_mib = max_mib if max_mib is not None else t["max_mib"]
    if not age_h and not limit_mib:
        return 0, 0.0
    suffixes = tuple(s.lower() for s in (t.get("clean_suffixes") or ()))
    cutoff = time.time() - age_h * 3600 if age_h else 0
    files = []
    total_size = 0
    for dirpath, _, filenames in os.walk(ram, followlinks=False):
        for fn in filenames:
            p = os.path.join(dirpath, fn)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if os.path.islink(p) or not os.path.isfile(p):
                continue
            if suffixes and not fn.lower().endswith(suffixes):
                continue
            if suffixes:
                rel_parts = os.path.relpath(p, ram).lower().replace("\\", "/").split("/")
                if any(seg in CONVERSATION_PROTECT_PARTS for seg in rel_parts[:-1]):
                    continue
            total_size += st.st_size
            files.append((st.st_mtime, st.st_size, p))
    total_mib = total_size / 1048576.0
    if need_free_mib and need_free_mib > 0 and limit_mib is not None:
        # 卷内不可清理数据（会话/数据库）也占用容量：按可用水位额外压缩可清理上限
        limit_mib = max(0.0, min(float(limit_mib), total_mib - float(need_free_mib)))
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


AUTO_CLEAN_CONFIG = os.environ.get("WB_RAM_AUTO_CLEAN",
                                   os.path.join(RAM_HOME, "auto_clean.json"))


def _read_auto_clean():
    """逐项自动清理开关：默认全部开启，overrides 按 id 覆盖（含 34 项与身份空间）。"""
    try:
        with open(AUTO_CLEAN_CONFIG, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            return {"default": bool(d.get("default", True)),
                    "overrides": {str(k): bool(v) for k, v in (d.get("overrides") or {}).items()}}
    except Exception:
        pass
    return {"default": True, "overrides": {}}


def _clean_auto_clean_identities(acfg, dry_run=False):
    """按自动清理开关逐身份空间/逐社交账户清理过期可再生普通文件。"""
    res = {}
    proj = _project_settings()
    for ident, on in acfg["overrides"].items():
        if not on or proj.get(ident, {}).get("deletable") is False:
            continue
        paths = []
        age_h, limit_mib = 24.0, 256
        mnt = os.environ.get("WB_RAM_MNT", "/Volumes/RAMcache")
        if ident.startswith("chrome:"):
            prof = ident[len("chrome:"):]
            if prof == "Default":
                paths = [os.path.join(mnt, "Default/Default")]
            elif prof and "/" not in prof and ".." not in prof:
                safe = prof.replace(" ", "_").replace("/", "_")
                paths = [os.path.join(mnt, "ChromeProfiles", safe)]
        elif ident.startswith("social:") and ident.count(":") == 2 and "/" not in ident and ".." not in ident:
            try:
                here = os.path.dirname(os.path.abspath(__file__))
                spec = importlib.util.spec_from_file_location("wb_social_clean", os.path.join(here, ".ram_social.py"))
                soc = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(soc)
                _, rkey, acc = ident.split(":")
                roots = {r["key"]: r for r in soc.roots()}
                if rkey in roots and acc in soc.user_dirs(roots[rkey]):
                    r = roots[rkey]
                    paths = [soc.ram_of(r, rel) for rel, kind in soc.plan_targets(r)
                             if kind in ("cache", "log")
                             and (rel == acc or rel.startswith(acc + "/"))]
                    limit_mib = 0
            except Exception:
                paths = []
        for p in paths:
            d, mb = clean_target({"ram": p, "max_age_hours": age_h, "max_mib": limit_mib},
                                 dry_run=dry_run)
            if d:
                res[ident] = {"deleted_files": res.get(ident, {}).get("deleted_files", 0) + d,
                              "freed_mib": round(res.get(ident, {}).get("freed_mib", 0) + mb, 2)}
    return res


def _project_settings():
    p = PROJECTS_SETTINGS
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f).get("projects") or {}
    except Exception:
        return {}


def clean_all(dry_run=False, only_names=None):
    res = {}
    acfg = _read_auto_clean()
    proj = _project_settings()
    for t in TARGETS:
        if only_names and t["name"] not in only_names:
            continue
        if acfg["overrides"].get(t["key"]) is False or acfg["overrides"].get(t["name"]) is False:
            continue
        if proj.get(t["key"], {}).get("deletable") is False:
            continue
        if not linked(t["src"], t["ram"]):
            continue
        if t["policy"] == "writeback" and not (t["max_age_hours"] or t["max_mib"]):
            continue  # 重要数据永不自动删
        d, mb = clean_target(t, dry_run=dry_run)
        if d:
            res[t["name"]] = {"deleted_files": d, "freed_mib": mb}
    # go-build 增量缓存（动态判定显存/内存盘回退，按卷容量+老化自动清理）
    if not only_names or "go-build" in only_names:
        res.update(_go_cache_cleanup(dry_run=dry_run))
    if not only_names:
        res.update(_clean_auto_clean_identities(acfg, dry_run=dry_run))
    return res


def smart_clean_all():
    """守护期智能清理：按内存压力与目标上限/老化算法清理，不看「退出后自动清理」开关。"""
    proj = _project_settings()
    st = {}
    try:
        import importlib.util as _ilu
        lp = os.path.join(HERE, ".ram_learn.py")
        if os.path.isfile(lp):
            sp = _ilu.spec_from_file_location("wb_apps_learn", lp)
            lm = _ilu.module_from_spec(sp)
            sp.loader.exec_module(lm)
            st = lm.read_state()
    except Exception:
        pass
    level = (st.get("level") or "NORMAL").upper()
    age_h = {"CRITICAL": 6.0, "PRESSURE": 12.0, "CAUTION": 24.0}.get(level, 48.0)
    cap_factor = {"CRITICAL": 0.25, "PRESSURE": 0.4, "CAUTION": 0.6}.get(level, 0.8)
    # 与刷新按钮共用当日写入热点算法，热点命中的缓存目录优先清理
    hot_rank = {}
    try:
        hp = os.path.join(HERE, ".ram_hotspot.py")
        if os.path.isfile(hp):
            spec = importlib.util.spec_from_file_location("wb_apps_hotspot", hp)
            hm = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(hm)
            for idx, a in enumerate(hm.compute().get("apps") or []):
                for k in a.get("target_keys") or []:
                    hot_rank.setdefault(k, idx)
    except Exception:
        pass
    res = {}
    ordered = sorted(TARGETS, key=lambda t: (hot_rank.get(t["key"], 9999), t["key"]))
    for t in ordered:
        if t.get("volatile"):
            continue  # 独立可变区由 rotate_volatile_logs 按固定上限/时长单独轮转
        p = proj.get(t["key"], {})
        if p.get("deletable") is False or p.get("smart_clean") is False:
            continue
        if not (t["max_age_hours"] or t["max_mib"]):
            continue
        cap = round(t["max_mib"] * cap_factor, 2) if t["max_mib"] else 0
        d, mb = clean_target(t, max_age_hours=age_h, max_mib=cap)
        if d:
            res[t["name"]] = {"deleted_files": d, "freed_mib": mb,
                              "hotspot": t["key"] in hot_rank}
    gc = _go_cache_cleanup()
    if gc:
        res.update(gc)
        log("SMART_CLEAN_GOCACHE %s" % json.dumps(gc, ensure_ascii=False))
    if res:
        log("SMART_CLEAN level=%s age=%.1fh factor=%.2f hotspot=%s %s"
            % (level, age_h, cap_factor, sorted(hot_rank), json.dumps(res, ensure_ascii=False)))
    return res


def _volatile_effective_cap_mib(path=None):
    """易失日志卷有效轮转上限：不得超过所在卷容量 75%（避免 96MiB 卷写满到 100% 写失败）。"""
    try:
        st = os.statvfs(path or VOLATILE_MNT)
        total = st.f_blocks * st.f_frsize / 1048576.0
        if total > 0:
            return min(VOLATILE_LOG_MAX_MIB, max(8, int(total * 0.75)))
    except OSError:
        pass
    return VOLATILE_LOG_MAX_MIB


def _volatile_need_free_mib(ram):
    """卷可用空间低于 20% 时返回需要额外释放的 MiB（留 2MiB 余量）。"""
    try:
        st = os.statvfs(ram)
        total = st.f_blocks * st.f_frsize / 1048576.0
        free = st.f_bavail * st.f_frsize / 1048576.0
        if total > 0 and free / total < 0.20:
            return max(1.0, total * 0.20 - free + 2.0)
    except OSError:
        pass
    return 0.0


def rotate_volatile_logs(dry_run=False):
    """独立可变区有界轮转：仅用户纳入目录的 .log/.old.log，按卷容量 75%（≤128 MiB）/48h。

    与 Chrome 运行状态、共享卷重建/换链完全解耦；数据库、会话、凭据、配置永不触碰。
    """
    res = {}
    proj = _project_settings()
    acfg = _read_auto_clean()
    for t in _refresh_targets():
        if not t.get("volatile") or not t.get("clean_suffixes"):
            continue
        if acfg["overrides"].get(t["key"]) is False or acfg["overrides"].get(t["name"]) is False:
            continue
        if proj.get(t["key"], {}).get("deletable") is False:
            continue
        if not linked(t["src"], t["ram"]):
            continue
        ram = linked_ram(t)
        cap_mib = _volatile_effective_cap_mib(ram)
        need_free = _volatile_need_free_mib(ram)
        d, mb = clean_target(t, dry_run=dry_run,
                             max_age_hours=VOLATILE_LOG_MAX_AGE_HOURS,
                             max_mib=cap_mib,
                             need_free_mib=need_free or None)
        if d:
            res[t["name"]] = {"deleted_files": d, "freed_mib": mb}
    if res:
        log("VOLATILE_ROTATE %s" % json.dumps(res, ensure_ascii=False))
    return res


def env_block():
    tgt = _live_go_cache()
    if not tgt:
        return None
    return "\n".join((ENV_BEGIN,
                      "export GOCACHE=\"%s\"" % tgt,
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
        blk = env_block()
        if blk is None:
            # 目标卷全部未挂载：宁可不写，也不留下死路径（否则 shell/IDE 拿到失效目录）。
            log("sync_env: GOCACHE 目标卷未挂载，跳过写入避免死路径")
        else:
            # 遮蔽治理：受管块之外用户自写的 GOCACHE= 行（zsh 后赋值生效）会覆盖受管值，
            # 且历史值可能是死卷路径（如旧 ChromeRAMCache）。注释掉保证受管块生效；
            # WB_RAM_ENV_SHADOW=0 可关闭。已注释行不重复处理，幂等。
            if os.environ.get("WB_RAM_ENV_SHADOW", "1") != "0":
                body = "\n".join(
                    (("# WB_RAM_GOCACHE_OFF %s " % time.strftime("%Y-%m-%d")) + ln
                     if re.match(r'^\s*(export\s+)?GOCACHE=', ln) else ln)
                    for ln in body.splitlines())
            body = (body + "\n\n" if body else "") + blk.rstrip("\n")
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
        tgt = _live_go_cache()
        if tgt:
            kept.append("GOCACHE=%s" % tgt)
        else:
            # 目标卷未挂载时不写入死路径；GOCACHE 行保持移除状态（走 install=False 同样语义）。
            log("sync_go_env: GOCACHE 目标卷未挂载，跳过写入避免死路径")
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
    # 测试隔离：可用容量可注入（触发容量不足/扩容申请矩阵），生产不设置
    v = os.environ.get("WB_RAM_TEST_RAM_AVAIL_MIB")
    if v:
        try:
            return max(0, int(float(v))) * 1048576
        except ValueError:
            pass
    try:
        return shutil.disk_usage(RAM_ROOT).free
    except OSError:
        return 0


# ---- 内存盘容量驱动（按需扩容，修复「内存盘只有 256MiB 导致勾选全部失败」）----
CAP_TIER_STEP_MIB = 8
CAP_HEADROOM_MIB = 8
CAP_MAX_MIB = 16384
CAP_RESERVE_MIN_MIB = 1
CAP_RESERVE_MAX_MIB = 256


def capacity_reserve_mib(need_mib):
    """迁移后为内存盘保留的余量（节省内存：need 的 20%，夹在 64–256 MiB，替代固定 40% 门槛）。"""
    try:
        need = float(need_mib)
    except (TypeError, ValueError):
        need = 0.0
    return max(CAP_RESERVE_MIN_MIB, min(CAP_RESERVE_MAX_MIB, need * 0.2))


def capacity_reserve_bytes(need_bytes):
    return int(capacity_reserve_mib(float(need_bytes) / 1048576.0) * 1048576)


def capacity_fits_bytes(need_bytes, avail_bytes):
    """need 能装入 avail 且迁移后仍保留 reserve（可用空间够就直接用，不轻易新增/扩容内存盘）。"""
    if not avail_bytes:
        return True
    need = max(0.0, float(need_bytes))
    return need <= float(avail_bytes) - capacity_reserve_bytes(need)
FLOOR_FILE_DEFAULT = os.path.join(RAM_HOME, "capacity_floor_mib")


def capacity_floor_path():
    return os.environ.get("WB_RAM_CAPACITY_FLOOR", FLOOR_FILE_DEFAULT)


def _physical_mib():
    try:
        return max(0, int(os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") / 1048576))
    except (ValueError, OSError, AttributeError):
        return 0


def memory_guard_budget():
    """内存/swap 防线：返回当前允许新增的内存盘容量；模块不可用时保守返回 None。"""
    try:
        spec = importlib.util.spec_from_file_location(
            "wb_ram_memguard_apps", os.path.join(HERE, ".ram_memguard.py"))
        mg = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mg)
        return mg.growth_budget()
    except Exception:
        return None


def capacity_cap_mib(phys_mib=None):
    """用户显式纳入可申请的内存盘上限：物理内存 40%，封顶 16 GiB。"""
    phys = int(phys_mib if phys_mib is not None else _physical_mib())
    if phys <= 0:
        return 2048
    cap = int(phys * 40 / 100 / CAP_TIER_STEP_MIB) * CAP_TIER_STEP_MIB
    return max(CAP_TIER_STEP_MIB * 4, min(CAP_MAX_MIB, cap))


def tier_ceil_mib(mib):
    v = int(mib)
    if v <= 0:
        return 0
    return ((v + CAP_TIER_STEP_MIB - 1) // CAP_TIER_STEP_MIB) * CAP_TIER_STEP_MIB


def read_capacity_floor():
    try:
        with open(capacity_floor_path(), encoding="utf-8") as f:
            v = int((f.read() or "0").strip() or "0")
        return v if 0 <= v <= CAP_MAX_MIB else 0
    except (OSError, ValueError):
        return 0


def _write_capacity_floor(mib):
    v = max(0, min(CAP_MAX_MIB, int(mib)))
    if v == read_capacity_floor():
        return v
    p = capacity_floor_path()
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write("%d\n" % v)
    except OSError:
        pass
    return v


def ram_used_mib():
    """当前内存盘已用容量（整卷口径，含 Chrome cache 与所有 Apps 目标）。"""
    try:
        u = shutil.disk_usage(RAM_ROOT)
        return max(0.0, (u.total - u.free) / 1048576.0)
    except OSError:
        return 0.0


def ram_total_mib():
    try:
        return shutil.disk_usage(RAM_ROOT).total / 1048576.0
    except OSError:
        return 0.0


def _pending_targets(targets, extra_target=None):
    """待生效(want=True)且尚未链接的目标 + 可选额外目标。"""
    d = _settings_read()
    pend = d.get("pending_links") if isinstance(d.get("pending_links"), dict) else {}
    out = []
    seen = set()
    for t in (targets or TARGETS):
        if pend.get(t["key"]) is True and not linked(t["src"], t["ram"]):
            # 应用仍运行时不做扩容预留：退出前不会迁移，预留只会白占物理内存
            try:
                if app_running(t.get("app") or ""):
                    continue
            except Exception:
                pass
            out.append(t)
            seen.add(t["key"])
    if extra_target is not None and extra_target["key"] not in seen:
        out.append(extra_target)
    return out


def request_capacity(extra_target=None, targets=None):
    """按「已用 + 待纳入目录大小 + 余量」申请内存盘下限，返回 {floor_mib, cap_mib, ...}。"""
    targets = targets if targets is not None else _fresh_targets()
    need_pending = 0.0
    for t in _pending_targets(targets, extra_target=extra_target):
        try:
            need_pending += dir_size(t["src"]) / 1048576.0
        except OSError:
            pass
    # 只需「当前已用 + 待纳入目录 + 保留余量」：避免固定 40% 门槛造成过度申请内存盘
    want = ram_used_mib() + need_pending + capacity_reserve_mib(need_pending)
    cap = capacity_cap_mib()
    # 内存/swap 防线：新增容量不得超过当前已挂载总量 + 当前安全可增额度，防止把系统压进 swap
    guard = memory_guard_budget()
    safe_cap = cap
    if guard is not None:
        mounted = ram_total_mib()
        allowed = int(mounted + max(0, int(guard.get("allow_mib", 0))))
        safe_cap = max(0, min(cap, allowed))
    need_floor = tier_ceil_mib(want)
    floor = min(need_floor, safe_cap)
    cur = read_capacity_floor()
    if floor > cur:
        _write_capacity_floor(floor)
    return {"floor_mib": max(floor, min(cur, safe_cap)),
            "cap_mib": safe_cap, "hard_cap_mib": cap,
            "mem_guard": guard,
            "over_cap": bool(need_floor > safe_cap),
            "used_mib": round(ram_used_mib(), 1), "pending_need_mib": round(need_pending, 1)}


def release_capacity(targets=None):
    """取消/完成后重算下限（只降不误伤：不低于当前已用 + 余量）。"""
    targets = targets if targets is not None else _fresh_targets()
    need = 0.0
    for t in _pending_targets(targets):
        try:
            need += dir_size(t["src"]) / 1048576.0
        except OSError:
            pass
    used = ram_used_mib()
    if need <= 0 and used <= 0:
        floor = 0
    else:
        want = used + need + capacity_reserve_mib(need)
        floor = max(CAP_TIER_STEP_MIB, min(tier_ceil_mib(want), capacity_cap_mib()))
    cur = read_capacity_floor()
    if cur and floor < cur:
        _write_capacity_floor(floor)
    return {"floor_mib": min(cur, floor) if cur else 0, "cap_mib": capacity_cap_mib()}


def capacity_short(t):
    """当前可用内存盘是否装不下该目标（与 migrate 同一 capacity_fits 门槛）。"""
    try:
        need = dir_size(t["src"])
    except OSError:
        return False, 0.0, 0.0
    avail = ram_avail_bytes()
    need_mib = need / 1048576.0
    avail_mib = avail / 1048576.0
    return bool(avail and not capacity_fits_bytes(need, avail)), round(need_mib, 1), round(avail_mib, 1)


def trigger_ram_ensure():
    """申请扩容后触发 chrome_ram_disk.sh ensure（后台、去重；测试环境禁用）。"""
    if os.environ.get("WB_RAM_TEST_NO_ENSURE") == "1" or not os.path.isfile(CHROME_ENGINE):
        return False
    try:
        dup = subprocess.run(["pgrep", "-f", "chrome_ram_disk.sh ensure"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=2)
        if (dup.stdout or b"").strip():
            return False
    except Exception:
        pass
    try:
        subprocess.Popen(["/bin/bash", CHROME_ENGINE, "ensure"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
        return True
    except Exception:
        return False


def ram_disk_info():
    """内存盘容量快照（供文件夹列表/设置页展示与容量提示）。"""
    mounted = ram_mounted()
    total = ram_total_mib()
    used = ram_used_mib()
    free = max(0.0, total - used)
    inj = os.environ.get("WB_RAM_TEST_RAM_AVAIL_MIB")
    if inj:
        try:
            free = float(int(float(inj)))
            total = used + free
        except ValueError:
            pass
    return {"mounted": bool(mounted), "total_mib": round(total, 1),
            "used_mib": round(used, 1), "free_mib": round(free, 1),
            "floor_mib": read_capacity_floor(), "cap_mib": capacity_cap_mib()}


def _restore_backing_no_nest(backing, src):
    """迁移失败回滚：把 backing 内容原地合并回 src，绝不把 backing 目录嵌套进已存在的 src。

    历史缺陷：`shutil.move(backing, src)` 在 src 已被应用重建为目录时会把 backing 移到
    src/<backing basename>，造成日志等数据嵌套且主目录为空壳。此函数只做同卷 rename 合并，
    同名文件冲突时保留 backing 侧为 `原名.recovered-<时间>`，确保零数据丢失。
    """
    if not os.path.isdir(backing):
        return True
    if not os.path.exists(src):
        try:
            shutil.move(backing, src)
            return True
        except OSError:
            pass
    os.makedirs(src, exist_ok=True)
    if os.path.islink(src) or not os.path.isdir(src):
        return False
    stamp = time.strftime("%Y%m%d_%H%M%S")

    def _merge(bdir, sdir):
        ok_all = True
        for name in os.listdir(bdir):
            b = os.path.join(bdir, name)
            d = os.path.join(sdir, name)
            if not os.path.lexists(d):
                try:
                    shutil.move(b, d)
                except OSError:
                    ok_all = False
                continue
            if (os.path.isdir(b) and not os.path.islink(b)
                    and os.path.isdir(d) and not os.path.islink(d)):
                if not _merge(b, d):
                    ok_all = False
                try:
                    os.rmdir(b)
                except OSError:
                    pass
                continue
            alt = d + ".recovered-" + stamp
            n = 1
            while os.path.lexists(alt):
                alt = "%s.recovered-%s_%d" % (d, stamp, n)
                n += 1
            try:
                shutil.move(b, alt)
            except OSError:
                ok_all = False
        return ok_all

    return _merge(backing, src)


def _merge_move(src_path, dst_path):
    """移动目录/文件并在同名目录冲突时递归合并，避免 shutil.move 把子目录塞进同名目录。"""
    if os.path.isdir(src_path) and not os.path.islink(src_path) and os.path.isdir(dst_path) and not os.path.islink(dst_path):
        for name in os.listdir(src_path):
            _merge_move(os.path.join(src_path, name), os.path.join(dst_path, name))
        os.rmdir(src_path)
        return
    if os.path.lexists(dst_path):
        if os.path.isdir(dst_path) and not os.path.islink(dst_path):
            shutil.rmtree(dst_path)
        else:
            os.unlink(dst_path)
    shutil.move(src_path, dst_path)


def migrate(only_names=None, targets=None):
    if not ram_mounted():
        print("错误：内存盘未挂载，先执行 Scripts/内存盘.command ensure", file=sys.stderr)
        return 1
    stamp = time.strftime("%Y%m%d_%H%M%S")
    archive = os.path.join(ARCHIVE_PARENT, "内存盘应用迁移_" + stamp)
    archived = False
    failures = 0
    for t in (targets if targets is not None else TARGETS):
        if only_names and t["name"] not in only_names:
            continue
        src, ram, backing = t["src"], t["ram"], t["backing"]
        if linked(src, ram):
            print("SKIP linked %s" % t["name"])
            continue
        if os.path.islink(src):
            # 已回退到物理 backing 的托管软链：每个程序可独立再次纳入内存盘，
            # 不再因「拒绝覆盖符号链接」永久卡在待生效（与 Chrome 或其它程序无关）。
            if os.path.realpath(src) == os.path.realpath(backing) and os.path.isdir(backing):
                need = dir_size(backing)
                avail = ram_avail_bytes()
                if avail and not capacity_fits_bytes(need, avail):
                    print("SKIP capacity %s（需 %.1f MiB，内存盘可用 %.1f MiB；自动扩容完成后重试，不依赖 Chrome）"
                          % (t["name"], need / 1048576.0, avail / 1048576.0))
                    failures += 1
                    continue
                ok, why = ensure_target(t)
                if not ok:
                    print("错误：迁移 %s 准备目录失败: %s" % (t["name"], why), file=sys.stderr)
                    failures += 1
                    continue
                try:
                    for entry in os.listdir(backing):
                        _merge_move(os.path.join(backing, entry), os.path.join(ram, entry))
                    os.unlink(src)
                    os.symlink(ram, src)
                except OSError as e:
                    # 中途失败：把已移入内存盘的内容搬回 backing 并恢复原软链，不丢数据
                    for entry in list(os.listdir(ram)):
                        try:
                            _merge_move(os.path.join(ram, entry), os.path.join(backing, entry))
                        except OSError:
                            pass
                    if not os.path.lexists(src):
                        os.symlink(backing, src)
                    print("错误：迁移 %s 从 backing 恢复失败: %s" % (t["name"], e), file=sys.stderr)
                    failures += 1
                    continue
                print("MIGRATED %s [%s] -> %s（从物理 backing 独立纳入）" % (t["name"], t["policy"], ram))
                continue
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
        if avail and not capacity_fits_bytes(need, avail):
            print("SKIP capacity %s（需 %.1f MiB，内存盘可用 %.1f MiB；自动扩容完成后重试，不依赖 Chrome）"
                  % (t["name"], need / 1048576.0, avail / 1048576.0))
            failures += 1
            continue
        if os.path.exists(backing) and os.listdir(backing):
            print("错误：backing 已存在且非空，拒绝迁移 %s" % t["name"], file=sys.stderr)
            failures += 1
            continue
        backup_copy = ""
        # cache 策略数据可再生：不复制全量归档到真实磁盘（1.4GiB 级缓存每次迁移复制会白写 SSD，
        # 违背“最大化减少真实磁盘写入”目标）；writeback 策略仍保留完整归档。
        if t["policy"] != "cache":
            if not archived:
                os.makedirs(archive, exist_ok=True)
                archived = True
            backup_copy = os.path.join(archive, t["key"])
            shutil.copytree(src, backup_copy, symlinks=True,
                            ignore=shutil.ignore_patterns(".TemporaryItems", ".Trashes", ".fseventsd"))
        if os.path.exists(backing):
            os.rename(backing, backing + ".empty_" + stamp)
        try:
            shutil.move(src, backing)
        except OSError as e:
            # 系统进程可能在迁移窗口内清理/重建缓存目录（如 Safari 沙盒）
            if backup_copy and not os.path.exists(src):
                shutil.copytree(backup_copy, backing, symlinks=True, dirs_exist_ok=True,
                                ignore=shutil.ignore_patterns(".TemporaryItems", ".Trashes", ".fseventsd"))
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
            _restore_backing_no_nest(backing, src)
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
        prune_archives()
    return 1 if failures else 0


def rollback(only_names=None, targets=None):
    flush_all(force=True, targets=targets)
    failures = 0
    for t in (targets if targets is not None else TARGETS):
        if only_names and t["name"] not in only_names:
            continue
        src, ram, backing = t["src"], t["ram"], t["backing"]
        if linked(src, ram):
            os.unlink(src)
        elif os.path.islink(src) and os.path.realpath(src) == os.path.realpath(backing):
            # 已回退到物理 backing：无需再操作，属于已断开状态
            continue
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


def restore_sensitive_local(only_names=None, dry_run=False, quiet=False):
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
            cur = os.path.realpath(src)
            rm = os.path.realpath(ram)
            allowed_roots = [rm]
            # 允许指到内存盘目录或独立分区卷目录（历史 workbuddy_http 等曾被迁入 Partitions/<vol>/）
            try:
                allowed_roots.append(os.path.realpath(os.path.join(RAM_HOME, "Partitions")))
            except OSError:
                pass
            try:
                pm_p = os.path.join(HERE if "HERE" in globals() else os.path.dirname(os.path.abspath(__file__)),
                                    ".ram_partitions.py")
                spec = importlib.util.spec_from_file_location("wb_apps_restore_pm", pm_p)
                pm_mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(pm_mod)
                allowed_roots.append(os.path.realpath(pm_mod.part_root()))
            except Exception:
                pass
            ok_loc = cur == rm
            for root in allowed_roots:
                if root and (cur == root or cur.startswith(root.rstrip(os.sep) + os.sep)):
                    ok_loc = True
                    break
            if not ok_loc:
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
        if os.path.isdir(cur) and not os.path.islink(cur):
            changed = changed_bytes(snapshot(backing), snapshot(cur))
            rc, _, err = _run(["/usr/bin/rsync", "-a", cur.rstrip("/") + "/", backing + "/"])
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
        # 原目标位于独立分区卷时：删除旧副本并清理 partition_index 残留目标，防止再链接回内存盘
        rm = os.path.realpath(ram)
        try:
            part_root_real = os.path.realpath(os.path.join(RAM_HOME, "Partitions"))
            if cur != rm and cur.startswith(part_root_real + os.sep):
                shutil.rmtree(cur, ignore_errors=True)
                try:
                    pm_p = os.path.join(HERE if "HERE" in globals() else os.path.dirname(os.path.abspath(__file__)),
                                        ".ram_partitions.py")
                    spec = importlib.util.spec_from_file_location("wb_apps_restore_pm2", pm_p)
                    pm_mod = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(pm_mod)
                    idx = pm_mod.load_index()
                    changed_idx = False
                    for tk, e in list((idx.get("targets") or {}).items()):
                        if not isinstance(e, dict):
                            continue
                        if e.get("src") == src or (e.get("dest") and os.path.realpath(e.get("dest")) == cur):
                            idx["targets"].pop(tk, None)
                            changed_idx = True
                    if changed_idx:
                        pm_mod.save_index(idx)
                except Exception:
                    pass
        except Exception:
            pass
        restored.append((name, "restored"))
        if not quiet:
            print("RESTORED_SENSITIVE %s -> %s" % (name, src))
    if not quiet:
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
_SHARED_MOD = None


def shared_metrics_tick():
    """共享轻量指标采样（statvfs/vm_stat/pgrep 各一次）写内存盘 runtime，供 HUD 守护复用。"""
    global _SHARED_MOD
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".ram_shared_metrics.py")
    if not os.path.isfile(p):
        return None
    try:
        if _SHARED_MOD is None:
            spec = importlib.util.spec_from_file_location("wb_ram_shared_metrics", p)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _SHARED_MOD = mod
        data = _SHARED_MOD.collect()
        _SHARED_MOD.write_runtime(data)
        return data
    except Exception as e:
        log("SHARED_METRICS_ERR %r" % e)
        return None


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
            log_throttled("chrome_exit_ensure", "CHROME_EXIT_SWITCH ensure", interval=60)
        except Exception as e:
            log("CHROME_EXIT_SWITCH_ERR %r" % e)
    return running


def _settings_file():
    return os.environ.get("WB_RAM_SETTINGS", os.path.join(RAM_HOME, "settings.json"))


def _settings_sig():
    try:
        st = os.stat(_settings_file())
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return (0, 0)


def _settings_read():
    try:
        with open(_settings_file(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _settings_edit(fn):
    d = _settings_read()
    if not d:
        return
    before = json.dumps(d, sort_keys=True, ensure_ascii=False)
    fn(d)
    if json.dumps(d, sort_keys=True, ensure_ascii=False) == before:
        return
    path = _settings_file()
    tmp = path + ".pending.%d" % os.getpid()
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, sort_keys=True, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    except OSError:
        pass


_PENDING_LAST = {}
_PENDING_FAIL = {}


def boot_guard():
    """开机/异常断电保护：RAM 盘未挂载且管理目标还是悬空软链时，立即回退到磁盘备份。

    防止断电重启后内存盘未及时挂载（或挂载失败）导致应用/系统启动阶段读到悬空软链而异常。
    不删除任何数据：有磁盘备份 → 软链临时指向备份；无备份 → 建空真实目录并记 pending。
    """
    if ram_mounted():
        return {"ok": True, "mounted": True, "restored": []}
    mnt = os.path.realpath(os.environ.get("WB_RAM_MNT", "/Volumes/RAMcache"))
    restored = []
    for t in TARGETS:
        src = t["src"]
        if not os.path.islink(src):
            continue
        rp = os.path.realpath(src)
        if not (rp == mnt or rp.startswith(mnt + os.sep) or "RAMcache" in rp):
            continue
        try:
            back = t["backing"]
            os.makedirs(back, exist_ok=True)
            if os.listdir(back):
                os.unlink(src)
                os.symlink(back, src)
            else:
                os.unlink(src)
                os.makedirs(src, exist_ok=True)
            restored.append(t["key"])
            try:
                def _mark(dd, key=t["key"]):
                    pl = dd.get("pending_links")
                    if not isinstance(pl, dict):
                        pl = dd["pending_links"] = {}
                    pl[key] = True
                _settings_edit(_mark)
            except Exception:
                pass
        except OSError:
            log("BOOT_GUARD_ERR %s" % t["key"])
    if restored:
        log("BOOT_GUARD_RESTORED %s" % ",".join(restored))
    return {"ok": True, "mounted": False, "restored": restored}


def pending_tick():
    """消费运行中/未挂载时保存的待生效开关（settings.json.pending_links）。

    修复：
      1) 使用 _fresh_targets()（含用户自选文件夹），不再只认 import 时快照；
      2) 容量不足时申请扩容（request_capacity + 后台 ensure），保留 pending 等扩容完成后自动纳入；
      3) 守护内对同一 key 最多每 30s 尝试一次，避免每 5s 反复遍历大目录。
    """
    d = _settings_read()
    pend = d.get("pending_links") if isinstance(d.get("pending_links"), dict) else {}
    if not pend:
        return []
    if not ram_mounted():
        trigger_ram_ensure()
        return []
    targets = _fresh_targets()
    done = []
    now = time.time()
    for key, want in list(pend.items()):
        want = bool(want)
        t = next((x for x in targets if x["key"] == key or x["name"] == key), None)
        if t is None:
            continue
        if app_running(t["app"]):
            continue
        if now - _PENDING_LAST.get(key, 0) < 30:
            continue
        _PENDING_LAST[key] = now
        if want and not linked(t["src"], t["ram"]):
            short, need, avail = capacity_short(t)
            if short:
                request_capacity(extra_target=t, targets=targets)
                trigger_ram_ensure()
                continue
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                rc = migrate(only_names=[t["name"]], targets=targets)
        elif (not want) and linked(t["src"], t["ram"]):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                rc = rollback(only_names=[t["name"]], targets=targets)
        else:
            rc = 0
        if rc != 0:
            # 失败退避：60s → 300s → 1800s → 3600s，避免活目录/权限问题每 30s 重复扫描拷贝
            fails = _PENDING_FAIL.get(key, 0) + 1
            _PENDING_FAIL[key] = fails
            cooldown = min(3600, 60 * (5 ** min(fails - 1, 2)))
            _PENDING_LAST[key] = now + cooldown - 30
            detail = " ".join((buf.getvalue() or "").split())[:240]
            log("PENDING_FAIL %s n=%d cooldown=%ds %s" % (key, fails, cooldown, detail))
            continue
        _PENDING_FAIL.pop(key, None)
        done.append({"key": key, "want": want})
        _PENDING_LAST.pop(key, None)

        def _fix(dd, key=key, want=want):
            pl = dd.get("pending_links")
            if isinstance(pl, dict):
                pl.pop(key, None)
            if key.startswith("user_auto_") and not want:
                uf = dd.get("user_folders")
                if isinstance(uf, dict):
                    uf.pop(key[len("user_auto_"):], None)

        _settings_edit(_fix)
        try:
            release_capacity(targets=targets)
        except Exception:
            pass
    if not done and pend:
        # 待生效仅剩运行中应用时，不为其保留扩容下限（释放多余内存盘档位）
        try:
            release_capacity(targets=targets)
        except Exception:
            pass
    return done


def _self_clean_mod():
    """惰性加载自产残留清理模块；不存在时静默跳过。"""
    import importlib.util
    p = os.path.join(HERE, ".ram_self_clean.py")
    if not os.path.isfile(p):
        return None
    try:
        sp = importlib.util.spec_from_file_location("wb_apps_self_clean", p)
        m = importlib.util.module_from_spec(sp)
        sp.loader.exec_module(m)
        return m
    except Exception:
        return None


# P58 空闲回收显式流程参数（无需改代码即可调优，默认 120s 静默 + 连续 3 轮 <5%）
RECLAIM_INTERVAL_SEC = 30
RECLAIM_IDLE_RATIO = float(os.environ.get("WB_RAM_RECLAIM_IDLE_RATIO", "0.05"))
RECLAIM_IDLE_ROUNDS = max(1, int(os.environ.get("WB_RAM_RECLAIM_IDLE_ROUNDS", "3")))
RECLAIM_MTIME_IDLE_SEC = float(os.environ.get("WB_RAM_RECLAIM_MTIME_IDLE_SEC", "120"))
# 非 System/Dev 应用退出后的整卷回写卸载需长时间静默（默认 30min）：避免退出 90s 即把缓存
# 写回真实盘并卸载，随后又被池化调度新一轮装载造成乒乓与卡顿。
RECLAIM_MIN_IDLE_SEC = float(os.environ.get("WB_RAM_RECLAIM_MIN_IDLE_SEC", "1800"))
RECLAIM_STATE_PATH = os.path.join(os.path.dirname(LOG), "reclaim_state.json")
_RECLAIM_STATE_LAST = ""


def _write_reclaim_state(state):
    """仅在状态变化时落盘，供常驻监控读取 P58 静默与轮次证据（低磁盘写入）。"""
    global _RECLAIM_STATE_LAST
    path = os.environ.get("WB_RAM_RECLAIM_STATE", RECLAIM_STATE_PATH)
    payload = json.dumps(state, ensure_ascii=False, sort_keys=True)
    if payload == _RECLAIM_STATE_LAST:
        return
    _RECLAIM_STATE_LAST = payload
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp.%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(payload)
        os.replace(tmp, path)
    except OSError:
        pass


def _reclaim_flow(idx, pm, pol, reclaimed):
    """P58 三阶段回收：低载(<5%) → mtime 静默(≥120s)+签名稳定 → 连续 3 轮 → 落 backing 卸载释放真实内存。

    有可靠进程判据的应用（QQ/WorkBuddy/Safari）以 app_running 为硬门禁；
    System/Dev 无可靠进程判据，改用文件 mtime 活跃度 + 签名稳定判定，不看其它程序。
    """
    state = {"updated": int(time.time()),
             "config": {"interval_sec": RECLAIM_INTERVAL_SEC,
                        "idle_ratio": RECLAIM_IDLE_RATIO,
                        "mtime_idle_sec": RECLAIM_MTIME_IDLE_SEC,
                        "idle_rounds": RECLAIM_IDLE_ROUNDS},
             "volumes": {}}
    for key, rec in list(idx["volumes"].items()):
        if rec.get("status") != "active" or rec.get("kind") in ("shared", "micro") or not pm.is_mounted(rec["mount"]):
            _RECLAIM_IDLE_ROUNDS.pop(key, None)
            _MTIME_SIGNATURE.pop(key, None)
            continue
        app = rec.get("app") or key
        if app not in pol:
            _RECLAIM_IDLE_ROUNDS.pop(key, None)
            _MTIME_SIGNATURE.pop(key, None)
            continue
        size = float(rec["size_mib"])
        ratio = max(0.0, size - pm.free_mib(rec["mount"])) / max(1.0, size)
        active = [tk for tk, e in idx["targets"].items()
                  if e.get("vol_key") == key and e.get("src") and os.path.islink(e["src"])]
        # 刚被池化调入（last_move_ts）的卷给足静置窗口，禁止 90s 后就回收造成来回搬迁
        if any(float((idx["targets"].get(tk) or {}).get("last_move_ts") or 0) > time.time() - RECLAIM_MIN_IDLE_SEC
               for tk in active if not (idx["targets"].get(tk) or {}).get("pool")):
            _RECLAIM_IDLE_ROUNDS.pop(key, None)
            _MTIME_SIGNATURE.pop(key, None)
            continue
        # 阶段 1：卷使用率 <5% 且有活跃托管目标
        if not active or ratio >= RECLAIM_IDLE_RATIO:
            _RECLAIM_IDLE_ROUNDS.pop(key, None)
            _MTIME_SIGNATURE.pop(key, None)
            continue
        # 阶段 2：mtime 静默 + 签名稳定（System/Dev）或进程已退出（其它应用）
        mtime_ok = True
        idle_sec = None
        if app in ("System", "Dev"):
            act = pm.volume_activity(idx, key)
            idle_sec = act["max_age_sec"]
            prev = _MTIME_SIGNATURE.get(key)
            _MTIME_SIGNATURE[key] = act["signature"]
            mtime_ok = (idle_sec >= RECLAIM_MTIME_IDLE_SEC and prev == act["signature"])
            state["volumes"][key] = {"app": app, "ratio": round(ratio, 4),
                                     "idle_sec": idle_sec, "signature": act["signature"],
                                     "signature_stable": (prev == act["signature"]),
                                     "rounds": _RECLAIM_IDLE_ROUNDS.get(key, 0),
                                     "gate": "mtime"}
        elif app_running(app):
            mtime_ok = False
        else:
            # 应用退出后也需长时间静默：避免刚退出就整卷写回真实盘造成卡顿与无效写盘
            act = pm.volume_activity(idx, key)
            idle_sec = act["max_age_sec"]
            if idle_sec < RECLAIM_MIN_IDLE_SEC:
                mtime_ok = False
            state["volumes"][key] = {"app": app, "ratio": round(ratio, 4),
                                     "idle_sec": idle_sec, "signature": "",
                                     "signature_stable": True,
                                     "rounds": _RECLAIM_IDLE_ROUNDS.get(key, 0),
                                     "gate": "app_running"}
        if not mtime_ok:
            _RECLAIM_IDLE_ROUNDS.pop(key, None)
            if key in state["volumes"]:
                state["volumes"][key]["rounds"] = 0
            continue
        # 阶段 3：连续 3 轮（90s）满足前两阶段 → 落 backing + 卸载整卷，释放真实内存
        rounds = _RECLAIM_IDLE_ROUNDS.get(key, 0) + 1
        _RECLAIM_IDLE_ROUNDS[key] = rounds
        if key in state["volumes"]:
            state["volumes"][key]["rounds"] = rounds
        if rounds < RECLAIM_IDLE_ROUNDS:
            continue
        def _flush(tkey, active_keys=active):
            t = next((x for x in TARGETS if x["key"] == tkey), None)
            return True if not t or t.get("policy") != "writeback" else flush_target(t, force=True)
        r = pm.reclaim_idle_volume(key, idx, flush=_flush)
        if r.get("ok"):
            _RECLAIM_IDLE_ROUNDS.pop(key, None)
            _MTIME_SIGNATURE.pop(key, None)
            _RECLAIM_WAIT_RUNNING.add(app)
            reclaimed.append(key)
            log("PARTITION_RECLAIM key=%s app=%s idle_sec=%s rounds=%d ratio=%.4f released_mib=%s"
                % (key, app, idle_sec, rounds, ratio, r.get("reclaimed_mib")))
            state["volumes"][key] = {"app": app, "reclaimed": True,
                                     "released_mib": r.get("reclaimed_mib"),
                                     "idle_sec": idle_sec, "rounds": rounds}
    _write_reclaim_state(state)
    return reclaimed


def partition_tick():
    """A 方案独立卷调度：归还借用内容；应用退出且卷无活跃软链时立即释放该卷。"""
    pm = _partition_mod()
    if not pm:
        return {"ok": False, "error": "partition module unavailable"}
    idx = pm.load_index()
    if not idx["volumes"] and not idx["targets"]:
        return {"ok": True, "idle": True}
    healed = pm.heal_missing_volumes(idx)
    pm.ensure_target_dirs(idx)
    # 清理旧版微块池空壳索引目标 + 向索引进程释放陈旧句柄（让内存卷可在线缩容/卸载）
    try:
        if pm.prune_stale_pool_targets(idx):
            pm.save_index(idx)
    except Exception:
        pass
    try:
        pm.reap_stale_indexer_handles(idx)
    except Exception:
        pass
    sync = pm.reconcile_links(idx)
    # ensure_shared_volume 返回 registered=True 表示「当前已登记」而非「本轮新登记」；
    # 仅当此前未登记（新挂载/新发现）才算事件，否则共享卷挂载期间每轮 tick 都误判有事发生而刷日志。
    had_shared = "shared" in (idx.get("volumes") or {})
    sh = pm.ensure_shared_volume(idx)
    shared_new = bool(sh.get("registered")) and not had_shared
    orphans = pm.reclaim_orphan_ram_images(idx)
    micro = pm.micro_pool_tick(idx)
    pool = pm.pool_rebalance(idx)
    scale = pm.auto_scale_volumes(idx)
    bal = pm.auto_balance(idx)
    pm.sync_finder_root(idx)
    res = pm.reconcile(idx)
    # P58 三阶段空闲回收（静默 + 连续 3 轮），详见 _reclaim_flow()
    pol = pm.policies(idx)
    reclaimed = _reclaim_flow(idx, pm, pol, [])
    released = []
    now_ts = time.time()
    mnt_active_guard = 300.0  # 刚重建/扩容的卷给足迁移与挂载窗口，防止「重建→判空→释放」振荡
    for key, rec in list(idx["volumes"].items()):
        if "__resize" in key or rec.get("status") != "active" or rec.get("kind") in ("shared", "micro", "webcache"):
            continue
        mnt = os.path.realpath(rec["mount"])
        # 真实软链落点优先于索引 vol_key，避免索引漂移把活卷误判为空卷
        active = [tk for tk, e in idx["targets"].items()
                  if e.get("src") and os.path.islink(e["src"])
                  and (e.get("vol_key") == key
                       or os.path.realpath(e["src"]).startswith(mnt + os.sep))]
        if active:
            continue
        if now_ts - float(rec.get("auto_rebuild_at") or 0) < mnt_active_guard:
            continue
        app = rec.get("app") or key
        if app not in ("System", "Dev"):
            try:
                if app_running(app):
                    continue
            except Exception:
                continue
        if pm.detach_volume(key, idx, force=True).get("ok"):
            released.append(key)
    micro_active = (micro.get("pooled") or micro.get("moved") or micro.get("released")
                    or micro.get("created"))
    if released or res.get("returned") or scale.get("events") or bal.get("borrowed") or healed.get("healed") or reclaimed or sync.get("fixed") or sync.get("added") or shared_new or orphans.get("ejected") or pool.get("moved") or pool.get("released") or micro_active:
        log("PARTITION_TICK returned=%s released=%s scaled=%s borrowed=%s healed=%s reclaimed=%s synced=%s orphans=%s pool=%s micro=%s"
            % (",".join(res.get("returned") or []), ",".join(released),
               json.dumps(scale.get("events") or [], ensure_ascii=False),
               json.dumps(bal.get("borrowed") or [], ensure_ascii=False),
               ",".join(healed.get("healed") or []), ",".join(reclaimed),
               ",".join((sync.get("fixed") or []) + (sync.get("added") or [])),
               json.dumps(orphans.get("ejected") or [], ensure_ascii=False),
               json.dumps({"moved": pool.get("moved") or [], "released": pool.get("released") or []},
                          ensure_ascii=False),
               json.dumps({"pooled": micro.get("pooled") or [], "moved": micro.get("moved") or [],
                           "released": micro.get("released") or [],
                           "created": micro.get("created") or []}, ensure_ascii=False)))
    return {"ok": True, "returned": res.get("returned") or [], "released": released,
            "scaled": scale.get("events") or [], "borrowed": bal.get("borrowed") or [],
            "orphans": orphans.get("ejected") or [],
            "pool": {"moved": pool.get("moved") or [], "released": pool.get("released") or []},
            "micro": {"pooled": micro.get("pooled") or [], "moved": micro.get("moved") or [],
                      "released": micro.get("released") or [],
                      "created": micro.get("created") or []},
            "healed": healed.get("healed") or [], "reclaimed": reclaimed,
            "synced": (sync.get("fixed") or []) + (sync.get("added") or []),
            "shared": sh.get("registered", False)}


_CHROME_EXIT_SWITCH_LAST = 0.0
_PARTITION_SWITCH_PREV = {}
_PARTITION_SWITCH_LAST = {}
_PARTITION_SWITCH_FAIL_AT = {}
_PARTITION_SWITCH_FAIL_STREAK = {}
_PARTITION_SWITCH_FAIL_COOLDOWN = 300.0
_PARTITION_SWITCH_FAIL_MAX_COOLDOWN = 1800.0
_RECLAIM_IDLE_ROUNDS = {}
_RECLAIM_WAIT_RUNNING = set()
_MTIME_IDLE_SEC = RECLAIM_MTIME_IDLE_SEC
_MTIME_SIGNATURE = {}


def _partition_needs_switch(app, tgs, idx, pm):
    pol = pm.policies(idx).get(app) or {}
    key = pol.get("vol_key")
    for t in tgs:
        src = t["src"]
        if not (os.path.isdir(src) or os.path.islink(src)):
            continue
        e = idx["targets"].get(t["key"]) or {}
        if (pm.linked_partition(src, idx) and e.get("vol_key") == key
                and not e.get("borrowed_from")):
            continue
        # 已池化且可见分片视图完好：属于微块池托管，不再反复触发整目标切换
        if e.get("pool") and pm.linked_partition(src, idx):
            continue
        return True
    return False


def partition_switch_tick(now=None):
    """应用退出边沿自动将 QQ/WorkBuddy 的全部托管目标切至专有小卷。

    运行中绝不触碰活目录；冷启动应用未运行时补齐；失败 30s 冷却后重试。
    """
    pm = _partition_mod()
    if not pm:
        return {"ok": False, "error": "partition module unavailable"}
    now = time.time() if now is None else now
    idx = pm.load_index()
    pol = pm.policies(idx)
    out = {"ok": True, "switched": [], "skipped": [], "failed": []}
    for app in sorted(pol):
        running = app_running(app)
        prev = _PARTITION_SWITCH_PREV.get(app)
        _PARTITION_SWITCH_PREV[app] = running
        if running:
            _RECLAIM_WAIT_RUNNING.discard(app)
            out["skipped"].append({"app": app, "reason": "running"})
            continue
        if app in _RECLAIM_WAIT_RUNNING:
            out["skipped"].append({"app": app, "reason": "reclaimed_idle"})
            continue
        streak = int(_PARTITION_SWITCH_FAIL_STREAK.get(app, 0) or 0)
        cooldown = min(_PARTITION_SWITCH_FAIL_MAX_COOLDOWN,
                       _PARTITION_SWITCH_FAIL_COOLDOWN * (2 ** min(streak, 3)))
        if now - _PARTITION_SWITCH_FAIL_AT.get(app, 0.0) < cooldown:
            out["skipped"].append({"app": app, "reason": "fail_cooldown"})
            continue
        # 独立可变日志卷（如 ~/.workbuddy/logs）已自带隔离容量与轮转，不参与程序卷切换
        tgs = [t for t in TARGETS if t.get("app") == app and not t.get("volatile_volume")]
        if prev is not True and prev is not None and not _partition_needs_switch(app, tgs, idx, pm):
            continue
        if now - _PARTITION_SWITCH_LAST.get(app, 0.0) < 30:
            continue
        _PARTITION_SWITCH_LAST[app] = now
        res = pm.switch_app_volume(app, tgs, idx=idx)
        if not res.get("ok"):
            _PARTITION_SWITCH_FAIL_AT[app] = now
            _PARTITION_SWITCH_FAIL_STREAK[app] = streak + 1
            detail = res.get("error") or json.dumps(
                [r for r in (res.get("results") or []) if r.get("status") == "error"],
                ensure_ascii=False)
            out["failed"].append({"app": app, "error": detail,
                                  "failed_targets": res.get("failed") or []})
            log("PARTITION_SWITCH_FAIL %s %s" % (app, detail))
            continue
        _PARTITION_SWITCH_FAIL_STREAK[app] = 0
        if res.get("switched"):
            out["switched"].append({"app": app, "vol_key": res["vol_key"],
                                    "targets": res["switched"]})
            log("PARTITION_SWITCH %s vol=%s switched=%s already=%s skipped=%s"
                % (app, res["vol_key"], ",".join(res["switched"]),
                   ",".join(res["already"]), ",".join(res["skipped"])))
    return out


def daemon():
    # 守护与 CLI 迁移/回滚使用独立锁，避免常驻守护阻塞用户操作
    lock = acquire_lock(STATE + ".daemon.lock")
    if not lock:
        # 已有守护实例：静默退出，不重复写日志（避免守护重启探测持续制造磁盘写入）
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
    last_self_clean = 0.0
    try:
        for t in TARGETS:
            try:
                if linked(t["src"], t["ram"]):
                    ensure_target(t)
            except Exception as e:
                # 单项权限/占用异常不得中断其余目标维护
                log("STARTUP_ENSURE_ITEM_ERR %s %r" % (t.get("name"), e))
    except Exception as e:
        log("STARTUP_ENSURE_ERR %r" % e)
    if not ram_mounted():
        try:
            boot_guard()
        except Exception as e:
            log("BOOT_GUARD_ERR %r" % e)
    last_major = 0.0
    last_pending = 0.0
    last_partition = 0.0
    last_ram_check = 0.0
    last_volatile = 0.0
    last_sensitive = 0.0
    last_targets_sig = _settings_sig()
    chrome_prev = chrome_running()
    while running[0]:
        try:
            now = time.time()
            try:
                _mt = globals().get("_MEMTRIM_MOD")
                if _mt is None:
                    import importlib.util as _ilu
                    _sp = _ilu.spec_from_file_location("wb_memtrim", os.path.join(HERE, ".ram_memtrim.py"))
                    _mt = _ilu.module_from_spec(_sp)
                    _sp.loader.exec_module(_mt)
                    globals()["_MEMTRIM_MOD"] = _mt
                _mt.maybe(now)
                if _mt.should_recycle(72):
                    os._exit(0)
            except Exception:
                pass
            # 配置变更（如用户新勾选文件夹）后刷新 TARGETS：保证回写/清理/待生效消费覆盖新目标
            sig = _settings_sig()
            if sig != last_targets_sig:
                last_targets_sig = sig
                try:
                    fresh = _refresh_targets()
                    for t in fresh:
                        try:
                            if linked(t["src"], t["ram"]):
                                ensure_target(t)
                        except Exception as e:
                            log("TARGETS_REFRESH_ITEM_ERR %s %r" % (t.get("name"), e))
                    log("TARGETS_REFRESH n=%d" % len(fresh))
                except Exception as e:
                    log("TARGETS_REFRESH_ERR %r" % e)
            # Chrome 退出边沿检测（1s 粒度）：退出后立即换链，避免被重新打开的 Chrome 抢跑
            chrome_prev = chrome_exit_tick(chrome_prev)
            # 待生效开关：应用退出/内存盘就绪后自动执行（仅 pending 非空时读配置）
            if now - last_pending >= 5:
                last_pending = now
                try:
                    pending_tick()
                except Exception as e:
                    log("PENDING_TICK_ERR %r" % e)
                try:
                    partition_switch_tick(now=now)
                except Exception as e:
                    import traceback as _tb
                    _last = [ln.strip() for ln in _tb.format_exc().splitlines() if ln.strip()][-2:]
                    log("PARTITION_SWITCH_TICK_ERR %r | %s" % (e, " / ".join(_last)))
            # 共享卷容量/余量周期自检（300s）：Chrome 长时间运行不退出时也要推进扩容/过期缓存清理，
            # 否动态容量决策长期停在旧档位，80MiB 卷会被写满到 ENOSPC。
            if now - last_ram_check >= 300:
                last_ram_check = now
                try:
                    trigger_ram_ensure()
                except Exception as e:
                    log("RAM_ENSURE_TICK_ERR %r" % e)
            # 独立小卷调度（30s）：借用归还 + 应用退出即释放空闲卷，不依赖 Chrome
            if now - last_partition >= 30:
                last_partition = now
                try:
                    partition_tick()
                except Exception as e:
                    log("PARTITION_TICK_ERR %r" % e)
            # 敏感状态目录（Cookie/HTTPStorages 等）还原：应用退出后 60s 内安全回迁真实磁盘
            if now - last_sensitive >= 60:
                last_sensitive = now
                try:
                    restore_sensitive_local(quiet=True)
                except Exception as e:
                    log("SENSITIVE_RESTORE_ERR %r" % e)
            # 易失日志卷轮转（120s）：高频日志卷小，不能等 30 分钟常规清理，写满后应用写入会失败
            if now - last_volatile >= 120:
                last_volatile = now
                try:
                    rotate_volatile_logs()
                except Exception as e:
                    log("VOLATILE_ROTATE_ERR %r" % e)
            # 显存离线回退内存盘时，回退缓存每 120s 收紧清理（共享内存盘余量仅 ~40MiB）
            if now - last_volatile >= 120:
                try:
                    if _is_go_cache_fallback(_live_go_cache() or ""):
                        _gc = _go_cache_cleanup()
                        if _gc:
                            log("GOCACHE_FALLBACK_CLEAN %s" % json.dumps(_gc, ensure_ascii=False))
                except Exception as e:
                    log("GOCACHE_CLEAN_ERR %r" % e)
            # 内核级 I/O 每 2s 采样（1s 循环粒度，不受 TICK=5 的重任务节流影响）
            if now - last_kernel >= KERNEL_INTERVAL:
                kernel_tick()
                shared_metrics_tick()
                last_kernel = now
            if now - last_major >= max(1, int(TICK)):
                last_major = now
                mnt = os.environ.get("WB_RAM_MNT", "/Volumes/RAMcache")
                if ram_mounted() and not health_check(mnt):
                    log("HEALTH_CHECK_FAIL %s" % mnt)
                flush_all(force=False)
                try:
                    smart_writeback_tick()
                except Exception as e:
                    log("SMART_WB_ERR %r" % e)
                if now - last_clean >= CLEAN_INTERVAL:
                    smart_clean_all()
                    rotate_volatile_logs()
                    last_clean = now
                if now - last_learn >= LEARN_INTERVAL:
                    learn_tick()
                    last_learn = now
                if now - last_io >= IO_INTERVAL:
                    io_tick()
                    last_io = now
                if now - last_self_clean >= 3600:
                    try:
                        sc = _self_clean_mod()
                        if sc:
                            res = sc.run(now=now)
                            if res.get("deleted", 0):
                                log("SELF_CLEAN deleted=%d freed=%.2fMiB" % (
                                    res["deleted"], res["freed_mib"]))
                    except Exception as e:
                        log("SELF_CLEAN_ERR %r" % e)
                    last_self_clean = now
        except Exception as e:
            log("DAEMON_ERR %r" % e)
        time.sleep(DAEMON_SLEEP)
    flush_all(force=True)
    release_lock(lock)
    return 0


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--plan", action="store_true")
    p.add_argument("--migrate", action="store_true")
    p.add_argument("--rollback", action="store_true")
    p.add_argument("--flush", action="store_true")
    p.add_argument("--flush-shutdown", action="store_true")
    p.add_argument("--clean", action="store_true")
    p.add_argument("--smart-clean", action="store_true")
    p.add_argument("--rotate-logs", action="store_true")
    p.add_argument("--self-clean", action="store_true")
    p.add_argument("--daemon", action="store_true")
    p.add_argument("--pending-tick", action="store_true")
    p.add_argument("--partition-switch", action="store_true")
    p.add_argument("--boot-guard", action="store_true")
    p.add_argument("--env", action="store_true")
    p.add_argument("--force", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--restore-sensitive", action="store_true")
    p.add_argument("--only", default="")
    a = p.parse_args()
    only = set(x.strip() for x in a.only.split(",") if x.strip()) or None
    if a.boot_guard:
        print(json.dumps(boot_guard(), ensure_ascii=False))
        return 0
    if a.pending_tick:
        done = pending_tick()
        print(json.dumps({"ok": True, "done": done, "count": len(done)}, ensure_ascii=False))
        return 0
    if a.partition_switch:
        print(json.dumps(partition_switch_tick(), ensure_ascii=False))
        return 0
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
    if a.flush_shutdown:
        projects = _smart_projects()
        n = 0
        for t in TARGETS:
            if not linked(t["src"], t["ram"]):
                continue
            pv = projects.get(t["key"]) if isinstance(projects.get(t["key"]), dict) else {}
            # 关机写盘开关（默认 writeback=True）；仅 writeback 目标可写回真实磁盘
            if pv.get("shutdown_writeback", t["policy"] == "writeback"):
                if flush_target(t, force=True):
                    n += 1
        print("FLUSHED_SHUTDOWN", n)
        return 0
    if a.clean:
        print(json.dumps(clean_all(dry_run=a.dry_run, only_names=only), ensure_ascii=False))
        return 0
    if a.smart_clean:
        print(json.dumps(smart_clean_all(), ensure_ascii=False))
        return 0
    if a.rotate_logs:
        print(json.dumps(rotate_volatile_logs(dry_run=a.dry_run), ensure_ascii=False))
        return 0
    if a.self_clean:
        sc = _self_clean_mod()
        print(json.dumps(sc.run(dry_run=a.dry_run) if sc else {"ok": False}, ensure_ascii=False))
        return 0
    if a.env:
        blk = env_block()
        print(blk.strip() if blk else
              "# GOCACHE 目标卷未挂载（内存盘/显存卷均离线）：先执行 内存盘.command ensure 再取 env")
        return 0
    if a.daemon:
        return daemon()
    p.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
