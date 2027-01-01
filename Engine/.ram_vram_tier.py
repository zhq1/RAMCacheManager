#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""显存优先的智能缓存放置层（VRAM-first tier placement + 智能分析/学习/平衡）。

放置规则（与用户约定一致）：
  1) 显存卷开启且挂载：冷缓存/构建中间产物优先放入 /Volumes/RAMCacheVRAM/_tier/<key>；
  2) 显存卷关闭 / 无 GPU / 未挂载：回退 /Volumes/RAMcache/_vramfb/<key>（默认内存盘规则）；
  3) 显存卷满或达到上限：按 LRU（最久未使用先出）迁回内存盘并改链；仍放不下则回退物理盘；
  4) 任何一步失败都不阻塞程序：确保原路径仍可用（回退物理目录），只记录状态。

智能化（本文件内全部本地启发式，不联网）：
  - 自动发现（discover）：扫描 ~/.cache、~/Library/Caches 开发缓存、常见项目根下的构建目录
    （target/build/dist/node_modules/.cache/.next 等），排除敏感路径与正在运行的自身构建目录，结果 TTL 缓存；
  - 文件类型分析（analyze_dir）：按扩展名分组统计字节/文件/最新 mtime，判定实时性敏感
    （数据库、活跃日志、锁/临时文件占比）与显存适宜度 vram_fit；
  - 读写规律学习（update_learn）：每次 enforce 采样目录大小与最新 mtime，EWMA 写速率 + 冷热计数 +
    迟滞，持久化到 vram_tier_learn.json；热数据/实时数据不进显存，冷数据优先显存；
  - 平衡（budgets）：显存余量 = quota - used - 8MiB；内存盘预算 = min(物理可用内存 × 15%,
    内存盘可写余量 - 16MiB)，真实内存紧张时不再向内存盘迁入，宁肯留物理盘也不挤占真实内存；
  - 只读热缓存等显存项监测到实时性敏感（数据库/活跃日志出现）时自动降回内存盘/物理盘。

只管理「可重建缓存」类目标；登录态/凭据/数据库/文档/聊天记录永不纳管。
仅处理三类源路径：
  - 真实目录（首次迁移，迁入当前最优层）
  - 指向本模块 <vram|ram>/_tier|_vramfb 的受管软链（随显存状态升降层）
  - 其它软链（例如既有的内存盘纳管、应用自身软链）一律跳过，不抢占、不改写。
"""
import argparse
import fcntl
import importlib.util
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time

DEFAULT_VRAM_MNT = "/Volumes/RAMCacheVRAM"
DEFAULT_RAM_MNT = "/Volumes/RAMcache"
VRAM_DIR = "_tier"
SOCIAL_DIR = "_social"      # 微信/QQ 缓存图片、朋友圈广告图、日志在显存卷的托管根
RAM_DIR = "_vramfb"
RESERVE_MIB = 8.0
STATUS_FRESH_SEC = 15.0
LOG_FRESH_SEC = 120.0          # 日志文件最近修改在此窗口内视为活跃写（实时性高）
HOT_HOLD_SEC = 180.0           # 观测到写入后维持「热」的迟滞窗口
AUTO_COOLDOWN_SEC = 300.0      # 自动发现目录最近修改在此窗口内不迁移（可能正在构建）
ACTIVE_HOLD_SEC = 600.0        # 活跃写入保护：自动发现目录（尤其构建单元）在写入后此窗口内不做整目录搬运/回写
DEMOTE_HOLD_SEC = 6 * 3600.0   # 显存降层回物理盘后的再升层冷却（防显存↔磁盘往返搬运）
BUILD_CAP_HYSTERESIS = 1.02    # 构建显存占比上限回差，避免边界抖动
RAM_SHARE = 0.15               # 内存盘回退层最多占用物理可用内存的比例
RAM_RESERVE_MIB = 16.0         # 单卷保留余量上限（按卷比例计算，避免小卷逐卷扣 16MiB 浪费）
VOLUME_RESERVE_RATIO = 0.12    # 单卷保留比例，与上限共同取小
RAM_PRESSURE_FLOOR_MIB = 4.0   # 内存盘总净余量低于此值才判压力
# 二维分层：读写大且体积小 → 内存盘优先；读写小且体积庞大 → 显存优先
SMALL_HOT_MAX_MIB = 32.0       # 「小体积」上限：高频写小文件优先内存盘（低延迟、无 NFS 锁争用）
LARGE_COLD_MIN_MIB = 128.0     # 「庞大」下限：低频大体积冷缓存优先显存
SWAP_USED_MAX_MIB = 256.0      # swap 已用超过此值收紧内存盘预算，避免挤占物理内存再换出
SWAP_CRITICAL_MIB = 512.0      # swap 危险阈值：停止热构建内存盘扩容/迁入（与统一池同口径）
ORPHAN_TTL_SEC = 180.0         # 显存孤儿/临时目录未被引用且超过此时长才回收
DANGLING_SCAN_DEPTH = 9        # 覆盖微信 xwechat_files/wxid_*/cache/YYYY-MM/Sns 深路径
MEM_LOW_MIB = 400.0            # 物理可用内存低于此值视为紧张
VRAM_FIT_MIN = 0.6             # 显存适宜度下限
REALTIME_RATIO_MAX = 0.10      # 实时性字节占比阈值
DISCOVER_TTL = 600.0           # 自动发现缓存 TTL
DISCOVER_MIN_MIB = 1.0         # 自动发现最小目录体积
DISCOVER_MAX_ITEMS = 96        # 容纳超大构建产物拆分出的冷编译单元
BUILD_UNIT_SPLIT_MIB = 512.0   # 超过此体积的构建产物下钻拆分，避免整体超显存上限被跳过
BUILD_UNIT_MAX_MIB = 640.0     # 单个冷编译单元上限（需低于显存可分配上限）
BUILD_VRAM_CAP_RATIO = 0.70    # 构建缓存单元在显存中的占比上限（为社交缓存留 30%）
# 增量编译缓存（*/incremental/*）需要本地文件锁与硬链接：显存 NFS 不支持 fcntl 锁/LINK，
# cargo 会直接报错拒绝编译。这类高频写目录绝不进显存；显存放不下时按需适度回退内存盘，
# 空闲/内存紧张时缩容释放（显存→大体积冷构建；内存盘→高速热构建；物理盘兜底）。
LOCAL_FS_BUILD_TOKENS = ("/incremental/",)
RAM_BUILD_SHARE = 0.12         # 显存放不下时，热构建回退内存盘最多占物理可用内存比例（少用真实内存，防 swap）
RAM_BUILD_MAX_MIB = 512.0      # 热构建回退内存盘总量上限（避免长期占用过多真实内存）
RAM_BUILD_GROW_STEP_MIB = 256  # 内存盘按需扩容步进（大步进减少换卷复制次数）
RAM_BUILD_GROW_MAX_MIB = 1792.0  # 热构建按需扩容后单卷容量上限
RAM_BUILD_MEM_HEADROOM_MIB = 1024.0  # 扩容后至少保留的物理可用内存余量
RAM_VOL_MIN_KEEP_MIB = 64.0    # 内存盘缩容后保底容量
RAM_VOL_IDLE_SHRINK_MIB = 256.0  # 超过此容量且低利用静默的卷才缩容
RAM_VOL_IDLE_SHRINK_SEC = 1800.0  # 低利用卷缩容静默窗口
RAM_IDLE_DEMOTE_SEC = 1800.0   # 内存压力下热构建内存盘项空闲多久才回写物理盘
SOCIAL_TICK_MAX_MIB = 96.0     # 单轮社交迁入显存字节上限，防止长时占用 NFS 全局锁引发 UI 转圈
SOCIAL_TICK_MAX_FILES = 300    # 单轮社交迁入显存文件数上限
LEARN_KEEP_SEC = 7 * 86400.0
REPO_BUILD_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__))) + os.sep + "build"
# 浏览器安全/崩溃上报/证书校验基础设施：体积小、必须留盘，禁止改链到易失显存，
# 否则悬空软链会令下载安全校验与崩溃上报挂起（Chrome 下载永久停留在「下载中」）。
CRITICAL_APP_DIRS = frozenset((
    "safe browsing", "crashpad", "certificaterevocation", "shadercache",
    "optimizationhints", "filetypepolicies", "pkimetadata", "crowd deny",
    "safetytips", "sslerrorassistant", "firstpartysets", "meipreload",
    "actor safetylists", "amount extraction heuristic regexes",
    "privacy sandbox attestations preloaded", "origintrials",
))
DANGLING_REPAIR_TTL_SEC = 300.0
_LAST_DANGLING_REPAIR = [0.0]

SENSITIVE_TOKENS = (
    "cookie", "preference", "keychain", "login", "account", "token", "secret",
    "credential", "password", ".db", "sqlite", "chat", "message", "sqllite",
    "document", "desktop", "photos", "mail", "calendar", "contacts", "notes",
)
# 智能匹配规则：仅可重建缓存/构建中间产物/临时解包/归档日志/索引与缩略图缓存
RULES = [
    ("ccache", "编译缓存", ("~/.ccache", "~/Library/Caches/ccache")),
    ("pip", "构建缓存", ("~/Library/Caches/pip", "~/.cache/pip")),
    ("npm", "构建缓存", ("~/.npm/_cacache",)),
    ("pnpm_store", "构建缓存", ("~/Library/pnpm/store",)),
    ("pnpm_cache", "构建缓存", ("~/Library/Caches/pnpm",)),
    ("yarn", "构建缓存", ("~/Library/Caches/Yarn", "~/.yarn/berry/cache")),
    ("uv", "构建缓存", ("~/.cache/uv",)),
    ("cargo_registry", "构建缓存", ("~/.cargo/registry",)),
    ("gradle", "构建缓存", ("~/.gradle/caches",)),
    ("go_mod", "构建缓存", ("~/go/pkg/mod/cache",)),
    ("xcode_derived", "构建中间产物", ("~/Library/Developer/Xcode/DerivedData",)),
    ("cocoapods", "构建缓存", ("~/.cocoapods/repos",)),
    ("homebrew", "构建缓存", ("~/Library/Caches/Homebrew",)),
    ("tmp_unpack", "临时解包", ("~/Library/Caches/ramcache_tmp", "~/Library/Caches/wb_unpack")),
    ("logs_archived", "归档日志", ("~/Library/Logs/ramcache_archived", "~/.ramcache/archived_logs")),
    ("thumbs", "索引/缩略图", ("~/Library/Caches/ramcache_thumbs", "~/Library/Caches/ramcache_index")),
]

# 自动发现：~/.cache、~/Library/Caches 下的已知开发/工具缓存名（小写）
DEV_CACHE_NAMES = {
    "pip", "pnpm", "yarn", "homebrew", "ccache", "node-gyp", "electron",
    "ms-playwright", "typescript", "cypress", "go-build", "jest", "puppeteer",
    "deno", "bun", "esbuild", "vite", "rollup", "webpack", "parcel",
    "parcel-cache", "turbo", "nx", "selenium", "geckodriver", "jetbrains",
    "uv", "pip-tools", "poetry", "ruff", "mypy", "pytest", "gradle",
    "cargo", "rustup", "golangci-lint", "pre-commit", "black", "clangd",
    "swiftpm", "org.swift.swiftpm", "com.apple.dt.xcodebuild",
}
# 自动发现：项目根与构建目录名
PROJ_ROOTS = ("WorkBuddy", "Projects", "Developer", "code", "src", "workspace")
BUILD_DIR_NAMES = {
    "target", "build", "dist", ".next", ".turbo", ".parcel-cache",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", "__pycache__",
    ".gradle", ".dart_tool", "DerivedData", "__build__",
}
DISCOVER_SKIP_NAMES = {
    ".git", ".Trash", ".DS_Store", ".TemporaryItems", ".fseventsd",
    "Library", "Applications", "Desktop", "Documents", "Downloads",
    "Movies", "Music", "Pictures", "Public", "Containers",
}
# 06:20 自动发现扩面：~/Library/Caches 通用应用缓存（Caches 为系统可回收目录）
# 仅纳入 ≥8MiB 且非系统框架缓存；带敏感词/登录态/数据库仍由 is_sensitive 拦截。
CACHE_DENY_NAMES = {
    "passkit", "gamekit", "animoji", "itunes", "itunescloud", "appstore",
    "cloudkit", "icloud", "mobileme", "broadband", "applemediaservices",
    "amsengagementd", "amsaccountsd", "appstoreagent", "amsonlineservices",
    "applemedia", "applessed", "com.apple.python", "adprivacyd", "appleid",
    "accounts", "identityservices", "akd", "authkit", "familycircle",
    "findmy", "locationd", "weather", "maps", "siri", "shortcuts",
}

# 文件类型分组（按后缀，最长优先匹配）
EXT_GROUPS = (
    ("db", (".sqlite-wal", ".sqlite-shm", ".sqlite3", ".sqlite", ".db-wal", ".db-shm",
            ".db", ".mdb", ".realm", ".ldb", ".sst")),
    ("temp", (".partial", ".tmp", ".temp", ".lock", ".pid", ".sock", ".swp", ".part", ".lck")),
    ("log", (".log", ".err", ".trace", ".old")),
    ("archive", (".whl", ".tar.gz", ".tar.bz2", ".tar.xz", ".tgz", ".tar", ".gz", ".xz",
                 ".zst", ".bz2", ".zip", ".crate", ".7z", ".rar", ".jar", ".war", ".egg",
                 ".vsix", ".nupkg", ".apk", ".ipa")),
    ("build", (".rlib", ".rmeta", ".obj", ".pyc", ".pyo", ".gcda", ".gcno", ".wasm",
               ".class", ".pdb", ".dylib", ".dll", ".lib", ".lo", ".la", ".bc",
               ".o", ".a", ".d", ".so", ".exe")),
    ("state", (".json", ".plist", ".yaml", ".yml", ".toml", ".ini", ".conf",
               ".cfg", ".properties", ".xml")),
    ("source", (".swift", ".py", ".pyi", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx",
                ".c", ".h", ".cc", ".cpp", ".hpp", ".rs", ".go", ".java", ".kt",
                ".m", ".mm", ".rb", ".php", ".sh", ".bash", ".zsh", ".md", ".txt", ".rst")),
    ("media", (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".svg",
               ".mp4", ".mov", ".webm", ".mp3", ".wav", ".pdf")),
)
GROUP_LABELS = {
    "build": "构建产物", "archive": "压缩包/安装包", "db": "数据库", "log": "日志",
    "temp": "锁/临时文件", "state": "状态配置", "source": "源码/文本",
    "media": "媒体/缩略图", "other": "其它缓存数据",
}


def ram_home():
    return os.environ.get("WB_RAM_HOME") or os.path.expanduser(
        "~/Library/Application Support/RAMCacheManager")


def vram_mnt():
    return os.environ.get("WB_VRAM_MNT") or os.environ.get("WB_VRAM_TIER_VRAM_MNT") or DEFAULT_VRAM_MNT


_VB_IO_MOD = None


def _vram_io_mod():
    """动态加载 .ram_io（显存⇄盘搬运按天聚合）；失败返回 None，统计绝不阻塞搬运。"""
    global _VB_IO_MOD
    if _VB_IO_MOD is None:
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".ram_io.py")
        try:
            spec = importlib.util.spec_from_file_location("wb_tier_vb_io", p)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _VB_IO_MOD = mod
        except Exception:
            _VB_IO_MOD = False
    return _VB_IO_MOD or None


def _path_volume_kind(p):
    """路径归属卷类型：'vram' 显存卷 / 'ram' 内存盘 / 'disk' 物理盘。"""
    try:
        rp = os.path.realpath(p)
    except OSError:
        rp = p or ""
    try:
        vm = os.path.realpath(vram_mnt())
    except OSError:
        vm = vram_mnt()
    try:
        home = os.path.realpath(ram_home())
    except OSError:
        home = ram_home()
    if rp == vm or rp.startswith(vm + os.sep):
        return "vram"
    if (rp == "/Volumes/RAMcache" or rp.startswith("/Volumes/RAMcache" + os.sep)
            or rp.startswith(home + os.sep + "Partitions" + os.sep)
            or "/.wx_ramdisk" in rp):
        return "ram"
    return "disk"


def _record_vb_paths(src, dst, nbytes, source):
    """按源/目标卷类型记录显存⇄盘搬运字节；任何失败静默（统计不阻塞搬运）。

    只统计物理盘参与的方向：盘→显存（迁入/灌注/归档）与显存→盘（回写/恢复）；
    内存盘(RAM)参与的中转（RAM→显存 / 显存→RAM 内存拷贝）不计入，避免与内存盘⇄盘口径重复。
    """
    try:
        n = int(nbytes or 0)
        if n <= 0 or not src or not dst:
            return
        a = _path_volume_kind(src)
        b = _path_volume_kind(dst)
        if a == "vram" and b == "disk":
            _vram_io_mod().record_vram_backing(vram_to_disk=n, disk_to_vram=0, source=source)
        elif a == "disk" and b == "vram":
            _vram_io_mod().record_vram_backing(vram_to_disk=0, disk_to_vram=n, source=source)
    except Exception:
        pass


def ram_mnt():
    return os.environ.get("WB_RAM_MNT") or os.environ.get("WB_VRAM_TIER_RAM_MNT") or DEFAULT_RAM_MNT


def _ram_volumes():
    """枚举本系统真实挂载的全部内存盘卷（排除显存卷与易失日志专用卷）。

    返回按「共享卷优先、可用空间降序」排列的 [(path, avail_mib), ...]。
    仅认 hfs + local + nodev 且挂载点位于共享卷或 RAM_HOME 下的内存卷，
    绝不把真实 SSD 计入内存盘预算。测试模式可用 WB_VRAM_TIER_RAM_VOLUMES 覆盖。
    """
    override = os.environ.get("WB_VRAM_TIER_RAM_VOLUMES")
    if override:
        out = []
        for part in override.split(":"):
            q = part.strip()
            if q and os.path.isdir(q):
                out.append((q, _fs_avail_mib(q)))
        return out
    primary = os.path.realpath(ram_mnt())
    if os.environ.get("WB_VRAM_TIER_TEST_MOUNT") == "1":
        return [(ram_mnt(), _fs_avail_mib(ram_mnt()))] if _real_mounted(ram_mnt()) else []
    try:
        text = subprocess.run(["/sbin/mount"], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        text = ""
    home = os.path.realpath(ram_home())
    vols = []
    for line in text.splitlines():
        if "(hfs, local, nodev" not in line:
            continue
        m = re.search(r" on (.+?) \(hfs", line)
        if not m:
            continue
        path = m.group(1)
        rp = os.path.realpath(path)
        if "WBVolatileLogs" in rp:
            continue  # 易失日志专用卷，避免冷构建/缓存挤掉日志
        if rp != primary and not (rp.startswith(home + os.sep) and "Partitions" in rp):
            continue
        vols.append((path, _fs_avail_mib(path)))
    vols.sort(key=lambda x: (0 if os.path.realpath(x[0]) == primary else 1, -x[1]))
    return vols


def status_path():
    return os.environ.get("WB_VRAM_TIER_STATUS") or os.path.join(ram_home(), "vramfs_status.json")


def state_path():
    return os.environ.get("WB_VRAM_TIER_STATE") or os.path.join(ram_home(), "vram_tier.json")


def report_path():
    return os.environ.get("WB_VRAM_TIER_REPORT") or os.path.join(ram_home(), "vram_tier_status.json")


def learn_path():
    return os.environ.get("WB_VRAM_TIER_LEARN") or os.path.join(ram_home(), "vram_tier_learn.json")


def discover_path():
    return os.environ.get("WB_VRAM_TIER_DISCOVERED") or os.path.join(ram_home(), "vram_tier_discovered.json")


def targets_path():
    return os.environ.get("WB_VRAM_TIER_TARGETS") or os.path.join(ram_home(), "vram_tier_targets.json")


def _env_flag(name, default):
    v = os.environ.get(name)
    if v is None:
        return default
    return v not in ("0", "", "false", "False", "no")


def _env_float(name, default):
    try:
        v = os.environ.get(name)
        return float(v) if v not in (None, "") else float(default)
    except (TypeError, ValueError):
        return float(default)


def log_line(msg):
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        sys.stderr.write("[vram_tier %s] %s\n" % (ts, msg))
        sys.stderr.flush()
    except Exception:
        pass


def _load_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, type(default)) else default
    except (OSError, ValueError):
        return default


def _atomic_write(path, data):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp.%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
        os.replace(tmp, path)
    except OSError as e:
        log_line("write %s failed: %r" % (path, e))


def _real_mounted(path):
    """挂载判定：环境变量测试模式允许临时目录模拟挂载点。"""
    if os.environ.get("WB_VRAM_TIER_TEST_MOUNT") == "1":
        return os.path.isdir(path)
    try:
        return os.path.isdir(path) and os.path.ismount(path)
    except OSError:
        return False


_STATUS_CACHE = {"ts": 0.0, "val": None}
_STATUS_CACHE_TTL = 3.0


def _status_cached(now=None):
    """vramfs_status.json 微缓存：单轮 enforce 会重复读 10+ 次，3s 内复用同一份。

    守护每 2s 才写一次状态，3s 缓存不会掩盖配额/占用的真实变化；测试隔离模式下
    每个用例重写状态文件，缓存键含 mtime 以避免跨用例串数据。
    """
    now = time.time() if now is None else now
    path = status_path()
    try:
        mt = os.path.getmtime(path)
    except OSError:
        mt = 0.0
    key = "%s|%s" % (path, mt)
    if (_STATUS_CACHE["val"] is not None
            and _STATUS_CACHE.get("key") == key
            and now - _STATUS_CACHE["ts"] < _STATUS_CACHE_TTL):
        return _STATUS_CACHE["val"]
    d = _load_json(path, {})
    _STATUS_CACHE["ts"] = now
    _STATUS_CACHE["key"] = key
    _STATUS_CACHE["val"] = d
    return d


def vram_active(now=None):
    """显存优先层是否生效：守护心跳新鲜 + enabled + mounted + 挂载点真实存在。"""
    now = time.time() if now is None else now
    d = _status_cached(now)
    if not isinstance(d, dict) or not d.get("daemon"):
        return False, "显存守护未就绪"
    if not d.get("enabled"):
        return False, "显存卷未开启"
    if not d.get("mounted"):
        return False, "显存卷未挂载"
    hb = d.get("heartbeat") or d.get("updated") or 0
    try:
        if now - float(hb) > STATUS_FRESH_SEC:
            return False, "显存守护心跳超时"
    except (TypeError, ValueError):
        return False, "显存状态无效"
    if not _real_mounted(vram_mnt()):
        return False, "显存卷挂载点不可用"
    return True, "显存卷已挂载"


def _unified_pause_vram_intake():
    """统一池水位线门控：显存高位时暂停批量迁入与需求上报，防 NFS 慢 RPC 转圈。"""
    if os.environ.get("WB_UNIFIED_POOL") == "0":
        return False
    try:
        cands = (
            os.path.join(ram_home(), "Partitions", "hot_io", "ram_unified_pool.json"),
            os.path.join(ram_home(), "logs", "ram_unified_pool.json"),
            os.path.join(ram_home(), "WBVolatileLogs", "ram_unified_pool.json"),
        )
        for p in cands:
            d = _load_json(p, {})
            if isinstance(d, dict) and isinstance(d.get("watermark"), dict):
                return bool(d["watermark"].get("pause_vram_intake"))
        return False
    except Exception:
        return False


def vram_free_mib():
    """按守护状态计算显存卷还可写入的容量（扣除当前已用与安全余量）。"""
    d = _status_cached()
    if not isinstance(d, dict):
        return 0.0
    try:
        quota = float(d.get("quota_mib") or 0)
        used = float(d.get("used_mib") or 0)
    except (TypeError, ValueError):
        return 0.0
    if quota <= 0:
        return 0.0
    return max(0.0, quota - used - RESERVE_MIB)


_MEM_CACHE = {"ts": 0.0, "val": 0.0}


def mem_avail_mib(now=None):
    """物理可用内存 MiB（free + inactive + speculative，与系统同口径）。"""
    now = time.time() if now is None else now
    override = os.environ.get("WB_VRAM_TIER_MEM_AVAIL_MIB")
    if override not in (None, ""):
        try:
            return max(0.0, float(override))
        except ValueError:
            pass
    if _MEM_CACHE["ts"] and now - _MEM_CACHE["ts"] < 3.0:
        return _MEM_CACHE["val"]
    val = 0.0
    try:
        if os.uname().sysname == "Darwin":
            r = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=3)
            vals = {}
            for line in (r.stdout or "").splitlines():
                m = re.match(r"Pages (free|inactive|speculative):\s+(\d+)", line)
                if m:
                    vals[m.group(1)] = int(m.group(2))
            val = (vals.get("free", 0) + vals.get("inactive", 0) + vals.get("speculative", 0)) * 4096 / 1048576.0
    except Exception:
        val = 0.0
    _MEM_CACHE["ts"] = now
    _MEM_CACHE["val"] = val
    return val


def _fs_avail_mib(path):
    try:
        st = os.statvfs(path)
        return st.f_bavail * max(1, st.f_frsize) / 1048576.0
    except OSError:
        return 0.0


def _volume_reserve_mib(avail):
    """单卷保留余量：按卷容量比例 12% 且不超过 RAM_RESERVE_MIB。

    小卷（1~8MiB）原先每卷固定扣 16MiB 使全部可用空间作废；按卷比例保留
    后既给每卷留出安全写余量，又不浪费纳管卷的真实空闲空间。
    """
    return min(RAM_RESERVE_MIB, max(0.0, float(avail)) * VOLUME_RESERVE_RATIO)


def swap_used_mib():
    """当前 swap 已用量 MiB；读取失败返回 0。支持环境变量覆盖便于测试。"""
    override = os.environ.get("WB_VRAM_TIER_SWAP_USED_MIB")
    if override not in (None, ""):
        try:
            return max(0.0, float(override))
        except ValueError:
            pass
    try:
        out = subprocess.check_output(["/usr/sbin/sysctl", "vm.swapusage"],
                                      text=True, timeout=3)
        m = re.search(r"used\s*=\s*([\d.]+)M", out)
        return max(0.0, float(m.group(1))) if m else 0.0
    except Exception:
        return 0.0


_MEMGUARD_MOD = []


def _memguard_mod():
    """加载 .ram_memguard（活跃 swap 速率判定）；失败返回 None 由调用方回退存量口径。"""
    if _MEMGUARD_MOD:
        return _MEMGUARD_MOD[0]
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".ram_memguard.py")
    try:
        spec = importlib.util.spec_from_file_location("wb_vram_tier_memguard", p)
        mg = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mg)
        _MEMGUARD_MOD[:] = [mg]
        return mg
    except Exception:
        return None


def _swap_gate_legacy():
    """测试/显式注入 WB_VRAM_TIER_SWAP_USED_MIB 时沿用存量阈值模型（保持可测与显式语义）。"""
    return os.environ.get("WB_VRAM_TIER_SWAP_USED_MIB") not in (None, "")


def swap_pressure(now=None):
    """活跃 swap/低可用内存压力。

    `sysctl vm.swapusage used` 只是历史换出页仍占用交换文件，macOS 不会主动回收，
    存量高不代表正在换页（实测 used 2.3GiB 时写 0 B/s、可用物理内存 5.5GiB）。
    生产口径复用 .ram_memguard：只有活跃换出（vm_stat Swapouts 速率）或可用内存低才算压力；
    否则历史存量不得阻断内存盘增长/迁入，避免 5GiB 空闲内存白白闲置、缓存被赶去写 SSD。
    """
    if _swap_gate_legacy():
        return swap_used_mib() >= SWAP_CRITICAL_MIB
    mg = _memguard_mod()
    if mg is not None:
        try:
            b = mg.growth_budget()
            return bool(b.get("swap_active")) or b.get("level") in ("PRESSURE", "CRITICAL")
        except Exception:
            pass
    return swap_used_mib() >= SWAP_CRITICAL_MIB


def _swap_budget_factor(now=None):
    """内存盘预算 swap 系数：活跃压力时为 0，CAUTION 减半；历史存量不收紧。"""
    if _swap_gate_legacy():
        swap = swap_used_mib()
        if swap > SWAP_USED_MAX_MIB:
            return max(0.0, 1.0 - (swap - SWAP_USED_MAX_MIB) / SWAP_USED_MAX_MIB)
        return 1.0
    mg = _memguard_mod()
    if mg is not None:
        try:
            b = mg.growth_budget()
            if bool(b.get("swap_active")) or b.get("level") in ("PRESSURE", "CRITICAL"):
                return 0.0
            if b.get("level") == "CAUTION":
                return 0.5
            return 1.0
        except Exception:
            pass
    swap = swap_used_mib()
    if swap > SWAP_USED_MAX_MIB:
        return max(0.0, 1.0 - (swap - SWAP_USED_MAX_MIB) / SWAP_USED_MAX_MIB)
    return 1.0


def ram_budget_mib(now=None):
    """内存盘回退层可用预算：min(物理可用内存×15%×swap系数, 各卷按容量比例保留后可写余量)。"""
    override = os.environ.get("WB_VRAM_TIER_RAM_BUDGET_MIB")
    if override not in (None, ""):
        try:
            return max(0.0, float(override))
        except ValueError:
            pass
    vols = _ram_volumes()
    if not vols:
        return 0.0
    share = _env_float("WB_VRAM_TIER_RAM_SHARE", RAM_SHARE)
    mem_budget = max(0.0, mem_avail_mib(now) * share)
    mem_budget *= _swap_budget_factor(now)
    fs_budget = sum(max(0.0, avail - _volume_reserve_mib(avail)) for _, avail in vols)
    return min(mem_budget, fs_budget)


def ram_pressure(now=None):
    """真实内存紧张：可用内存低、swap 持续攀升，或内存盘剩余不足保留余量。"""
    if os.environ.get("WB_VRAM_TIER_RAM_BUDGET_MIB") not in (None, ""):
        return ram_budget_mib(now) <= 0.0
    if mem_avail_mib(now) < MEM_LOW_MIB:
        return True
    if swap_pressure(now):
        return True
    vols = _ram_volumes()
    return bool(vols) and sum(max(0.0, avail - _volume_reserve_mib(avail))
                              for _, avail in vols) < RAM_PRESSURE_FLOOR_MIB


def is_sensitive(path):
    low = os.path.abspath(os.path.expanduser(path)).lower()
    base = os.path.basename(low)
    for tok in SENSITIVE_TOKENS:
        if tok.startswith("."):
            if tok in base:
                return True
        elif tok in low:
            # 允许目录名包含缓存语义前缀（如 cache）但不允许敏感词
            return True
    return False


def classify(path):
    """智能匹配：返回 (category, rule_key) 或 (None, None)。只匹配白名单语义。"""
    p = os.path.abspath(os.path.expanduser(path))
    if is_sensitive(p):
        return None, None
    for key, cat, pats in RULES:
        for pat in pats:
            q = _rule_path(pat)
            if p == q or p.startswith(q + os.sep):
                return cat, key
    base = os.path.basename(p).lower()
    low = p.lower()
    if base in ("ccache", ".ccache") or "/.ccache/" in low:
        return "编译缓存", "ccache"
    if "/pip/" in low and ("cache" in low):
        return "构建缓存", "pip"
    if base in ("_cacache", "npm-cache") or "/.npm/" in low:
        return "构建缓存", "npm"
    if base == "deriveddata" and "/xcode/" in low:
        return "构建中间产物", "xcode_derived"
    if "thumbnail" in low and "cache" in low:
        return "索引/缩略图", "thumbs"
    if "tmp_unpack" in low or "unpack" in base:
        return "临时解包", "tmp_unpack"
    if "archive" in low and ("log" in low or "日志" in p):
        return "归档日志", "logs_archived"
    if base in ("target", "build", "dist") and ("/target" in low or "/build" in low):
        return "构建中间产物", "build_out"
    return None, None


# ---------- 文件类型分析（实时性分级） ----------

def _ext_group(filename):
    low = filename.lower()
    for group, exts in EXT_GROUPS:
        for e in exts:
            if low.endswith(e):
                return group
    return "other"


def vram_cap_mib():
    """显存卷单条目体积上限：取实际生效配额与设备硬上限较小值，避免按未收口硬上限超写。"""
    d = _status_cached()
    try:
        hard = max(0.0, float(d.get("hard_limit_mib") or 0)) if isinstance(d, dict) else 0.0
        quota = max(0.0, float(d.get("quota_mib") or 0)) if isinstance(d, dict) else 0.0
    except (TypeError, ValueError):
        return 0.0
    return min(quota, hard) if quota > 0 else hard


def analyze_dir(path, max_files=1200, now=None, build_context=False):
    """按扩展名统计目录内容并给出显存适宜度；只读、最多采样 max_files 个文件。

    build_context=True 表示目录本身是构建输出（target/build/dist/node_modules/.cache 等），
    其中的 .js/.html/.css 等编译产物按构建产物计（仍可重建），不算源码。
    """
    now = time.time() if now is None else now
    groups = {}
    gnew = {}
    total = 0
    files = 0
    newest = 0.0
    try:
        for dp, dns, fns in os.walk(path, followlinks=False):
            dns[:] = [d for d in dns if d not in (".TemporaryItems", ".Trashes", ".fseventsd")]
            for fn in fns:
                fp = os.path.join(dp, fn)
                try:
                    if os.path.islink(fp):
                        continue
                    st = os.stat(fp)
                except OSError:
                    continue
                sz = int(st.st_size)
                grp = _ext_group(fn)
                if build_context and grp == "source":
                    grp = "build"
                g = groups.get(grp) or [0, 0]
                g[0] += sz
                g[1] += 1
                groups[grp] = g
                gnew[grp] = max(gnew.get(grp, 0.0), st.st_mtime)
                total += sz
                files += 1
                if st.st_mtime > newest:
                    newest = st.st_mtime
                if files >= max_files:
                    break
            if files >= max_files:
                break
        if files == 0:
            newest = _mtime(path)
    except OSError:
        pass
    gbytes = {k: v[0] for k, v in groups.items()}
    live_log = gbytes.get("log", 0) if now - gnew.get("log", 0.0) <= LOG_FRESH_SEC else 0
    cold_log = gbytes.get("log", 0) - live_log
    vram_bytes = (gbytes.get("build", 0) + gbytes.get("archive", 0) + gbytes.get("media", 0)
                  + gbytes.get("other", 0) + gbytes.get("state", 0) + cold_log)
    realtime_bytes = gbytes.get("db", 0) + gbytes.get("temp", 0) + live_log
    source_bytes = gbytes.get("source", 0)
    denom = max(1, total)
    db = gbytes.get("db", 0)
    temp = gbytes.get("temp", 0)
    realtime_sensitive = (
        db > 0
        or (temp > 0 and temp / denom > 0.10)
        or (live_log > 0 and live_log / denom > REALTIME_RATIO_MAX)
    )
    vram_fit = vram_bytes / denom
    dominant = "other"
    if gbytes:
        dominant = max(gbytes.items(), key=lambda kv: kv[1])[0]
    if total <= 0:
        dominant = "other"
    return {
        "total_bytes": total,
        "files": files,
        "sampled": files >= max_files,
        "groups": {k: v[0] for k, v in sorted(groups.items(), key=lambda kv: -kv[1][0])},
        "group_files": {k: v[1] for k, v in groups.items()},
        "newest_mtime": newest,
        "vram_bytes": vram_bytes,
        "realtime_bytes": realtime_bytes,
        "source_bytes": source_bytes,
        "vram_fit": round(vram_fit, 3),
        "realtime": bool(realtime_sensitive),
        "realtime_ratio": round(realtime_bytes / denom, 3),
        "dominant": dominant,
        "dominant_label": GROUP_LABELS.get(dominant, dominant),
        "build_context": bool(build_context),
    }


# ---------- 读写规律学习 ----------

def _load_learn():
    d = _load_json(learn_path(), {})
    if not isinstance(d, dict):
        d = {}
    if not isinstance(d.get("items"), dict):
        d["items"] = {}
    return d


def update_learn(learn, path, profile, now):
    """采样一次目录读写活动，返回 heat（unknown/cold/hot）。EWMA 写速率单位 MiB/min。"""
    items = learn.setdefault("items", {})
    prev = items.get(path)
    size = int(profile.get("total_bytes") or 0)
    newest = float(profile.get("newest_mtime") or 0.0)
    if isinstance(prev, dict):
        prev_size = int(prev.get("bytes") or 0)
        prev_newest = float(prev.get("newest") or 0.0)
        prev_ts = float(prev.get("ts") or now)
        dt = max(1.0, now - prev_ts)
        growth = max(0, size - prev_size)
        mtime_adv = newest > prev_newest + 0.05
        # 兼容历史字段：旧版只写了 ewma_mib_min，从未回读导致 EWMA 恒 0（热度退化为只看 mtime）
        ewma_prev = float(prev.get("ewma", prev.get("ewma_mib_min", 0.0)) or 0.0)
        if growth > 0 or mtime_adv:
            rate = (growth / 1048576.0) / (dt / 60.0)
            if growth == 0:
                rate = max(ewma_prev * 0.5, 0.01)
            hot = min(99, int(prev.get("hot_streak") or 0) + 1)
            cold = 0
            last_write = now
        else:
            rate = 0.0
            hot = 0
            cold = min(9999, int(prev.get("cold_streak") or 0) + 1)
            last_write = float(prev.get("last_write_ts") or 0.0)
        ewma = 0.5 * ewma_prev + 0.5 * rate
        samples = int(prev.get("samples") or 1) + 1
    else:
        # 首次观测：尚无写入变化证据，heat=unknown（首次可按冷缓存放置，下一轮起按学习结果判定）
        rate = 0.0
        ewma = 0.0
        hot = 0
        cold = 0
        last_write = 0.0
        samples = 1
    if samples < 2:
        heat = "unknown"
    elif hot >= 1 or (last_write > 0 and now - last_write < HOT_HOLD_SEC):
        heat = "hot"
    else:
        heat = "cold"
    items[path] = {
        "bytes": size,
        "newest": newest,
        "ts": now,
        "samples": samples,
        "hot_streak": hot,
        "cold_streak": cold,
        "ewma_mib_min": round(ewma, 4),
        "last_write_ts": last_write,
        "heat": heat,
    }
    return heat


def prune_learn(learn, now):
    items = learn.get("items")
    if not isinstance(items, dict):
        return
    for p, v in list(items.items()):
        try:
            if now - float(v.get("ts") or 0) > LEARN_KEEP_SEC:
                items.pop(p, None)
        except (TypeError, ValueError, AttributeError):
            items.pop(p, None)


def _heat_of(learn, path):
    it = (learn.get("items") or {}).get(path)
    return (it or {}).get("heat") or "unknown"


# ---------- 自动发现 ----------

def _scan_home():
    return os.path.abspath(os.environ.get("WB_VRAM_TIER_SCAN_HOME") or os.path.expanduser("~"))


def _rule_path(pat):
    """规则内 `~/...` 统一绑定到扫描根（生产=真实 HOME；测试可隔离到临时目录）。

    旧的 expanduser 直接读进程 HOME，CI runner 真实 HOME 下的 pip/Homebrew/Yarn 缓存
    会漏进隔离测试并被当成候选迁入显存，导致测试结果依赖机器环境。
    """
    if pat == "~":
        return _scan_home()
    if pat.startswith("~/"):
        return os.path.abspath(os.path.join(_scan_home(), pat[2:]))
    return os.path.abspath(os.path.expanduser(pat))


def auto_key(path):
    h = hashlib.sha1(os.path.abspath(path).encode("utf-8")).hexdigest()[:8]
    base = re.sub(r"[^a-z0-9]+", "_", os.path.basename(path).lower()).strip("_")[:16] or "dir"
    return "auto_%s_%s" % (base, h)


BACKUP_SUFFIXES = (".wb_direct_bak", ".wb_tier_bak", ".wb_direct_tmp",
                   ".tier_tmp", ".wb_tier_restore")
_BACKUP_RE = re.compile(
    r"\.(?:wb_direct_bak|wb_tier_bak|wb_direct_tmp|wb_tier_tmp|wb_tier_restore|tier_tmp)(?:\.\d+)?$")


def _is_backup_path(path):
    """排除本系统回滚备份/临时位（含 .bak.1 编号位），避免当成缓存/构建单元重复迁移。"""
    low = (path or "").replace("\\", "/").lower()
    return any(_BACKUP_RE.search(seg) for seg in low.split("/") if seg)


def _backup_base(path):
    """备份/临时目录对应的主路径（去掉后缀）。"""
    return _BACKUP_RE.sub("", path or "")


def _active_hold_sec():
    return max(0.0, _env_float("WB_VRAM_TIER_ACTIVE_HOLD_SEC", ACTIVE_HOLD_SEC))


def _demote_hold_sec():
    return max(0.0, _env_float("WB_VRAM_TIER_DEMOTE_HOLD_SEC", DEMOTE_HOLD_SEC))


def _path_recently_written(path, now, profile=None, window=None):
    """目录是否处于活跃写入窗口：取目录/实际层 mtime 与采样 newest_mtime 的较大值。

    活跃写入期间绝不整目录搬运（编译产物被复制回 SSD 既产生大量真实写，也与编译进程竞态）。
    """
    w = _active_hold_sec() if window is None else float(window)
    newest = 0.0
    if w <= 0:
        return False
    try:
        newest = float(os.stat(path).st_mtime)
    except OSError:
        pass
    if isinstance(profile, dict):
        try:
            newest = max(newest, float(profile.get("newest_mtime") or 0.0))
        except (TypeError, ValueError):
            pass
    return newest > 0 and (now - newest) < w


def _base_usable(base):
    """主路径是否处于可用状态（含空目录判断，避免误删唯一副本备份）。"""
    try:
        if os.path.islink(base):
            return os.path.exists(base)
        if os.path.isdir(base):
            return bool(os.listdir(base))
        return os.path.lexists(base)
    except OSError:
        return False


def cleanup_tier_backups(st=None, dry_run=False, max_remove=6, rounds=20):
    """回收/回滚本模块的 .wb_tier_bak/.wb_tier_restore/.wb_tier_tmp 残留。

    - 主路径可用：残留备份是重复副本，安全清理；
    - 主路径缺失/为空：把备份改名回滚到主路径（崩溃于改链窗口时恢复原目录，不丢数据）；
    - 同步剔除指向备份路径的陈旧 state/learn 条目。
    """
    st = st if isinstance(st, dict) else _load_state()
    entries = st.get("entries")
    if not isinstance(entries, dict):
        entries = {}
        st["entries"] = entries
    dirs = set()
    for ent in entries.values():
        p = ent.get("path") if isinstance(ent, dict) else ""
        if p:
            dirs.add(os.path.dirname(p))
    disc = _load_json(discover_path(), {})
    if isinstance(disc, dict):
        for it in (disc.get("items") or []):
            if isinstance(it, dict) and it.get("path"):
                dirs.add(os.path.dirname(str(it.get("path"))))
    removed, recovered = [], []
    acted = 0
    for d in sorted(x for x in dirs if x and os.path.isdir(x)):
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for nm in names:
            if acted >= max_remove:
                break
            if not _BACKUP_RE.search(nm):
                continue
            bp = os.path.join(d, nm)
            base = _backup_base(bp)
            if not base or base == bp or _is_backup_path(base):
                continue
            if _base_usable(base):
                if not dry_run:
                    _remove_tree(bp, rounds=rounds)
                    if os.path.lexists(bp):
                        acted += 1
                        continue  # 大目录下轮继续
                removed.append(bp)
                acted += 1
            else:
                if not dry_run:
                    try:
                        if os.path.isdir(base) and not os.path.islink(base):
                            try:
                                os.rmdir(base)  # 仅空目录可删；非空则放弃回滚
                            except OSError:
                                continue
                        elif os.path.lexists(base):
                            os.unlink(base)
                        os.rename(bp, base)
                        recovered.append(bp)
                        acted += 1
                    except OSError:
                        continue
                else:
                    recovered.append(bp)
                    acted += 1
        if acted >= max_remove:
            break
    pruned = []
    learn = _load_learn() if not dry_run else None
    learn_dirty = False
    for key, ent in list(entries.items()):
        p = ent.get("path") if isinstance(ent, dict) else ""
        if not p or not _is_backup_path(p):
            continue
        if dry_run:
            pruned.append(key)
            continue
        if os.path.lexists(p):
            continue  # 未清完，下轮再清条目
        entries.pop(key, None)
        pruned.append(key)
        if isinstance(learn, dict):
            items = learn.get("items")
            if isinstance(items, dict) and p in items:
                items.pop(p, None)
                learn_dirty = True
    if learn_dirty:
        try:
            _atomic_write(learn_path(), learn)
        except Exception:
            pass
    return {"removed": removed, "recovered": recovered, "pruned_entries": pruned}


def discover(now=None, force=False):
    """自动发现可纳入的缓存/构建目录；结果缓存到 vram_tier_discovered.json。"""
    now = time.time() if now is None else now
    if os.environ.get("WB_VRAM_TIER_ONLY_CUSTOM") == "1" or not _env_flag("WB_VRAM_TIER_AUTO_DISCOVER", True):
        return {"enabled": False, "ts": now, "found": 0, "items": [], "reason": "自动发现关闭"}
    path = discover_path()
    ttl = _env_float("WB_VRAM_TIER_DISCOVER_TTL", DISCOVER_TTL)
    cached = _load_json(path, {})
    if (not force and isinstance(cached, dict) and cached.get("enabled") is not False
            and now - float(cached.get("ts") or 0) < ttl
            and isinstance(cached.get("items"), list)):
        return cached
    home = _scan_home()
    items = []
    seen = set()
    skipped = {"sensitive": 0, "small": 0, "own_build": 0}
    min_bytes = int(_env_float("WB_VRAM_TIER_DISCOVER_MIN_MIB", DISCOVER_MIN_MIB) * 1048576)
    generic_bytes = int(_env_float("WB_VRAM_TIER_DISCOVER_GENERIC_MIN_MIB", 8.0) * 1048576)

    def _add(p, cat, min_b=None):
        ap = os.path.abspath(p)
        if ap in seen or os.path.islink(ap) or not os.path.isdir(ap):
            return
        if _is_backup_path(ap):
            skipped["backup"] = skipped.get("backup", 0) + 1
            return
        if is_sensitive(ap):
            skipped["sensitive"] += 1
            return
        if ap == REPO_BUILD_ROOT or ap.startswith(REPO_BUILD_ROOT + os.sep):
            skipped["own_build"] += 1
            return
        size = _dir_size(ap, limit=4 << 30)
        if size < (min_bytes if min_b is None else max(min_bytes, min_b)):
            skipped["small"] += 1
            return
        seen.add(ap)
        items.append({"key": auto_key(ap), "category": cat, "path": ap,
                      "size_mib": round(size / 1048576.0, 2), "auto": True})

    split_min = int(_env_float("WB_VRAM_TIER_BUILD_SPLIT_MIB", BUILD_UNIT_SPLIT_MIB) * 1048576)
    unit_min = int(16 * 1048576)
    unit_max = int(_env_float("WB_VRAM_TIER_BUILD_UNIT_MAX_MIB", BUILD_UNIT_MAX_MIB) * 1048576)

    def _add_build_units(root, root_size):
        """超大构建产物（如 Rust target >512MiB）按冷编译单元下钻拆分纳管。

        原逻辑命中 target 即剪枝，2GiB 构建目录因超过显存上限 100% 留物理盘；
        下钻到 incremental/<session>、build/<crate>/<hash>/out 等叶子单元后，
        每个单元 < 显存上限，可在冷却后逐个迁往显存，编译期哈希命中且零 SSD 写。
        """
        if root_size < split_min:
            return
        cands = []
        stack = [(root, 0)]
        while stack:
            cur, depth = stack.pop()
            if depth >= 5:
                continue
            try:
                ents = list(os.scandir(cur))
            except OSError:
                continue
            for e in ents:
                try:
                    if not e.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                p2 = os.path.abspath(e.path)
                low2 = p2.replace("\\", "/").lower()
                if not any(tok in low2 for tok in ("/debug/", "/release/")):
                    stack.append((p2, depth + 1))
                    continue
                sz2 = _dir_size(p2, limit=unit_max + 1)
                if unit_min <= sz2 <= unit_max:
                    cands.append((p2, sz2))
                stack.append((p2, depth + 1))
        # 祖先优先：父单元已入选则跳过后代，避免同一批编译产物重复计量与重复搬迁
        cands.sort(key=lambda x: (x[0].count("/"), len(x[0])))
        accepted = []
        for p2, sz2 in cands:
            pref = p2.rstrip("/") + "/"
            if any(pref.startswith(a.rstrip("/") + "/") for a in accepted):
                continue
            accepted.append(p2)
            _add(p2, "自动发现·冷构建单元", min_b=unit_min)

    # 1) ~/.cache 与 ~/Library/Caches 下的开发/工具缓存（+ ~/Library/Caches 通用应用缓存 ≥8MiB）
    for root in (os.path.join(home, ".cache"), os.path.join(home, "Library", "Caches")):
        try:
            names = sorted(os.listdir(root))
        except OSError:
            continue
        is_lib_cache = os.path.basename(root) == "Caches"
        for name in names:
            p = os.path.join(root, name)
            if os.path.islink(p) or not os.path.isdir(p):
                continue
            low = name.lower()
            if low.startswith("com.apple.") or name in DISCOVER_SKIP_NAMES:
                continue
            if low in DEV_CACHE_NAMES or low.endswith("-cache") or "-cache-" in low:
                _add(p, "自动发现·工具缓存")
            elif is_lib_cache and low not in CACHE_DENY_NAMES and not name.startswith("."):
                _add(p, "自动发现·应用缓存", min_b=generic_bytes)

    # 2) 项目根下的构建目录（深度 ≤4，命中即剪枝，不进入其内部继续找）
    #    扫描全部顶层非隐藏目录（而不只固定 PROJ_ROOTS），覆盖任意命名的项目根。
    roots = []
    seen_roots = set()
    for rn in PROJ_ROOTS:
        rp = os.path.abspath(os.path.join(home, rn))
        if rp not in seen_roots and os.path.isdir(rp) and not os.path.islink(rp):
            seen_roots.add(rp)
            roots.append(rp)
    try:
        for name in sorted(os.listdir(home)):
            if name.startswith(".") or name in DISCOVER_SKIP_NAMES or name in PROJ_ROOTS:
                continue
            rp = os.path.abspath(os.path.join(home, name))
            if rp in seen_roots or os.path.islink(rp) or not os.path.isdir(rp):
                continue
            seen_roots.add(rp)
            roots.append(rp)
    except OSError:
        pass
    for root in roots:
        stack = [(root, 0)]
        while stack:
            cur, depth = stack.pop()
            if depth > 4:
                continue
            try:
                ents = sorted(os.scandir(cur), key=lambda e: e.name)
            except OSError:
                continue
            for e in ents:
                try:
                    if not e.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                name = e.name
                p = e.path
                if name in DISCOVER_SKIP_NAMES or (name.startswith(".") and name not in (
                        ".next", ".turbo", ".parcel-cache", ".pytest_cache", ".mypy_cache",
                        ".ruff_cache", ".gradle", ".dart_tool")):
                    continue
                if name == "node_modules":
                    nc = os.path.join(p, ".cache")
                    if os.path.isdir(nc):
                        _add(nc, "自动发现·构建缓存")
                    continue
                if name in BUILD_DIR_NAMES:
                    before = len(items)
                    _add(p, "自动发现·构建产物")
                    if len(items) > before:
                        _add_build_units(p, float(items[-1].get("size_mib") or 0) * 1048576.0)
                    continue  # 命中构建目录即剪枝（子项由 _add_build_units 显式下钻）
                stack.append((p, depth + 1))
    items.sort(key=lambda it: -float(it.get("size_mib") or 0))
    if len(items) > DISCOVER_MAX_ITEMS:
        items = items[:DISCOVER_MAX_ITEMS]
    out = {"enabled": True, "ts": now, "found": len(items), "items": items, "skipped": skipped}
    _atomic_write(path, out)
    return out


# ---------- 候选枚举 ----------

def candidate_entries(refresh_discover=False):
    """规则路径 + 自定义目标 + 自动发现，逐实例展开为 dict 列表。"""
    out = []
    seen = set()
    only_custom = os.environ.get("WB_VRAM_TIER_ONLY_CUSTOM") == "1"
    cfg = _load_json(targets_path(), {})
    if isinstance(cfg, dict):
        for item in (cfg.get("targets") or []):
            if not isinstance(item, dict):
                continue
            p = os.path.abspath(os.path.expanduser(str(item.get("path") or "")))
            key = str(item.get("key") or "")
            cat = str(item.get("category") or "自定义缓存")
            _homes = (os.path.expanduser("~") + os.sep, _scan_home().rstrip(os.sep) + os.sep)
            if not p or not key or not (any(p.startswith(h) for h in _homes) or p.startswith("/tmp/")):
                continue
            if is_sensitive(p) or p in seen or _is_backup_path(p):
                continue
            seen.add(p)
            out.append({"key": key, "category": cat, "path": p, "auto": False})
    if not only_custom:
        disc = discover(force=refresh_discover)
        for it in (disc.get("items") or []):
            if not isinstance(it, dict):
                continue
            p = os.path.abspath(str(it.get("path") or ""))
            key = str(it.get("key") or "")
            cat = str(it.get("category") or "自动发现")
            if not p or not key or p in seen or is_sensitive(p) or _is_backup_path(p):
                continue
            seen.add(p)
            out.append({"key": key, "category": cat, "path": p, "auto": True})
    # 固定规则兜底：自动发现已覆盖同一路径时保留发现项（带 auto 标记与体积），避免重复
    if not only_custom:
        for key, cat, pats in RULES:
            for pat in pats:
                p = _rule_path(pat)
                if p not in seen:
                    seen.add(p)
                    out.append({"key": key, "category": cat, "path": p, "auto": False})
    return out


def candidate_paths():
    """兼容旧接口：[(key, category, path)]。"""
    return [(e["key"], e["category"], e["path"]) for e in candidate_entries()]


def _dir_size(path, limit=1 << 34):
    total = 0
    try:
        if os.path.islink(path):
            path = os.path.realpath(path)
        if os.path.isfile(path):
            return os.path.getsize(path)
        for dp, dns, fns in os.walk(path, followlinks=False):
            dns[:] = [d for d in dns if d not in (".TemporaryItems", ".Trashes", ".fseventsd")]
            for fn in fns:
                fp = os.path.join(dp, fn)
                try:
                    if not os.path.islink(fp):
                        total += os.path.getsize(fp)
                except OSError:
                    pass
            if total >= limit:
                break
    except OSError:
        pass
    return total


def _mtime(path):
    """目录最近使用时间：目录自身 mtime 与顶层条目最大 mtime。"""
    try:
        p = os.path.realpath(path) if os.path.islink(path) else path
        if not os.path.isdir(p):
            return 0.0
        ts = os.path.getmtime(p)
        for name in os.listdir(p):
            try:
                ts = max(ts, os.path.getmtime(os.path.join(p, name)))
            except OSError:
                pass
        return ts
    except OSError:
        return 0.0


def _managed_root(path):
    """若 path 是指向本模块管理根的软链，返回 'vram' / 'ram'，否则 None。"""
    if not os.path.islink(path):
        return None
    try:
        rp = os.path.realpath(path)
    except OSError:
        return None
    vroot = os.path.join(os.path.realpath(vram_mnt()), VRAM_DIR)
    if rp == vroot or rp.startswith(vroot + os.sep):
        return "vram"
    for vp, _ in _ram_volumes():
        rroot = os.path.join(os.path.realpath(vp), RAM_DIR)
        if rp == rroot or rp.startswith(rroot + os.sep):
            return "ram"
    return None


def _target_for(key, tier, size_mib=0.0):
    if tier == "vram":
        return os.path.join(vram_mnt(), VRAM_DIR, key)
    vols = _ram_volumes()
    need = max(0.0, float(size_mib or 0.0))
    if need > 0:
        vols.sort(key=lambda x: -x[1])
    for vp, avail in vols:
        if avail - _volume_reserve_mib(avail) >= need:
            return os.path.join(vp, RAM_DIR, key)
    return os.path.join(ram_mnt(), RAM_DIR, key)


# ---------- 增量编译缓存（需本地文件锁/硬链接）与热构建内存盘回退 ----------

def _load_pm():
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".ram_partitions.py")
    spec = importlib.util.spec_from_file_location("wb_tier_pm", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _needs_local_fs(path):
    """路径是否属于需要本地文件系统语义的构建目录（目录锁/硬链接）。"""
    low = os.path.abspath(str(path or "")).replace("\\", "/").lower().rstrip("/") + "/"
    return any(tok in low for tok in LOCAL_FS_BUILD_TOKENS)


def _dir_contains_local_build(path, max_depth=4):
    """目录内是否包含增量编译缓存子目录：整目录不可进显存，避免破坏增量编译的文件锁。"""
    base = os.path.abspath(str(path or ""))
    if _needs_local_fs(base):
        return True
    try:
        if not os.path.isdir(base):
            return False
        for dp, dns, _fns in os.walk(base, followlinks=False):
            rel = os.path.relpath(dp, base)
            depth = 0 if rel == "." else rel.count(os.sep) + 1
            keep = []
            for d in dns:
                s = os.path.join(dp, d)
                if os.path.islink(s):
                    continue
                if d.lower() == "incremental":
                    return True
                keep.append(d)
            dns[:] = keep if depth < max_depth else []
    except OSError:
        pass
    return False


def _contains_managed_link(path, max_depth=4):
    """目录内是否已有受管层软链：父容器不整目录搬运，交给子单元分别调度。"""
    base = os.path.abspath(str(path or ""))
    try:
        if not os.path.isdir(base) or os.path.islink(base):
            return False
        for dp, dns, fns in os.walk(base, followlinks=False):
            rel = os.path.relpath(dp, base)
            depth = 0 if rel == "." else rel.count(os.sep) + 1
            keep = []
            for d in dns:
                s = os.path.join(dp, d)
                if os.path.islink(s):
                    if _managed_root(s):
                        return True
                    continue
                keep.append(d)
            for fn in fns:
                s = os.path.join(dp, fn)
                if os.path.islink(s) and _managed_root(s):
                    return True
            dns[:] = keep if depth < max_depth else []
    except OSError:
        pass
    return False


def _path_open_busy(path, timeout=6.0):
    """目录内是否被进程打开文件句柄（活跃编译/运行保护，不写死进程名）。

    lsof +D 无匹配返回码 1 且无输出；有输出即有活跃句柄必须等待空闲再搬运。
    lsof 不可用/异常时保守视为忙，绝不冒险迁移。
    """
    try:
        r = subprocess.run(["/usr/sbin/lsof", "-n", "-P", "-F", "p", "+D", str(path)],
                           capture_output=True, text=True, timeout=timeout)
    except Exception:
        return True
    if r.returncode not in (0, 1):
        return True
    return bool((r.stdout or "").strip())


def _managed_ancestor(path):
    """返回路径上方的受管层软链祖先（如 target/debug/build 软链内的子单元）。"""
    try:
        cur = os.path.dirname(os.path.abspath(str(path or "")))
    except Exception:
        return None
    for _ in range(16):
        if not cur or cur == os.path.dirname(cur):
            break
        try:
            if os.path.islink(cur) and _managed_root(cur):
                return cur
        except OSError:
            pass
        cur = os.path.dirname(cur)
    return None


_VRAM_POSIX_CACHE = {"ts": 0.0, "ok": False, "mnt": ""}


def _vram_posix_ok(now=None, refresh=False):
    """显存卷是否支持编译所需的本地文件锁与硬链接（locallocks 挂载 + NFSv3 LINK）。

    支持后增量编译/构建缓存可优先落显存（容量大）；不支持时回退内存盘。
    结果按挂载点缓存 120s，挂载切换自动重探。
    """
    now = time.time() if now is None else now
    mnt = vram_mnt()
    c = _VRAM_POSIX_CACHE
    if not refresh and c.get("mnt") == mnt and now - float(c.get("ts") or 0.0) < 120.0:
        return bool(c.get("ok"))
    ok = False
    probe = os.path.join(mnt, ".wb_posix_probe_%d" % os.getpid())
    try:
        if os.path.isdir(mnt):
            os.makedirs(probe, exist_ok=True)
            lp = os.path.join(probe, "lock")
            with open(lp, "w") as f:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            src = os.path.join(probe, "a")
            with open(src, "w") as f:
                f.write("x")
            os.link(src, os.path.join(probe, "b"))
            ok = True
    except Exception:
        ok = False
    finally:
        try:
            shutil.rmtree(probe, ignore_errors=True)
        except Exception:
            pass
    c.update({"ts": now, "ok": ok, "mnt": mnt})
    return ok


def _target_tier_of(target):
    """目标真实路径属于哪个受管层（vram/ram/None）；不要求路径本身是软链。"""
    try:
        rp = os.path.realpath(str(target or ""))
    except OSError:
        return None
    if not rp:
        return None
    vroot = os.path.join(os.path.realpath(vram_mnt()), VRAM_DIR)
    if rp == vroot or rp.startswith(vroot + os.sep):
        return "vram"
    for vp, _ in _ram_volumes():
        rroot = os.path.join(os.path.realpath(vp), RAM_DIR)
        if rp == rroot or rp.startswith(rroot + os.sep):
            return "ram"
    return None


def _release_managed_copy(path, key, tier):
    """可重建的增量编译会话缓存：直接释放易失副本并重建空物理目录。

    增量会话缓存由工具链自动重建；整目录回写会一次性向 SSD 写入~1GB，
    因此释放旧副本（0 写盘），后续按文件级差异化仅承接热文件。
    """
    try:
        target = os.path.realpath(path) if os.path.islink(path) else ""
    except OSError:
        target = ""
    try:
        if os.path.islink(path):
            os.unlink(path)
        elif os.path.isdir(path):
            return True
        os.makedirs(path, exist_ok=True)
    except OSError:
        return False
    if target and _target_tier_of(target) == tier:
        _remove_tree(target, rounds=25)
    return True


def build_ram_budget_mib(now=None):
    """热构建回退内存盘实时预算：内存紧张/swap 危险时为 0；显存放不下才适度用内存。"""
    if ram_pressure(now):
        return 0.0
    if swap_pressure(now):
        return 0.0
    share = _env_float("WB_VRAM_TIER_RAM_BUILD_SHARE", RAM_BUILD_SHARE)
    cap = _env_float("WB_VRAM_TIER_RAM_BUILD_MAX_MIB", RAM_BUILD_MAX_MIB)
    return max(0.0, min(cap, mem_avail_mib(now) * share))


def _ram_volume_rec():
    """热构建回退可扩容的内存卷：(pm, idx, key, rec)。

    优先高频写专用卷 hot_io（无应用长持句柄，换卷不 busy），其次其它独立分区卷，
    最后才用共享卷；共享卷常被 Chrome 等应用持有打开文件，换卷会 Resource busy。
    """
    try:
        pm = _load_pm()
        idx = pm.load_index()
    except Exception:
        return None
    vols = idx.get("volumes") or {}
    order = []
    if isinstance(vols.get("hot_io"), dict):
        order.append("hot_io")
    for k in sorted(vols):
        rec = vols.get(k)
        if k == "hot_io" or not isinstance(rec, dict):
            continue
        if rec.get("kind") in ("shared", "volatile"):
            continue
        if "/Partitions/" in str(rec.get("mount") or ""):
            order.append(k)
    for k in sorted(vols):
        if k not in order and isinstance(vols.get(k), dict):
            order.append(k)
    for key in order:
        rec = vols.get(key)
        if not isinstance(rec, dict) or rec.get("status") != "active":
            continue
        mnt = rec.get("mount") or ""
        if not mnt:
            continue
        try:
            if pm.is_mounted(mnt):
                return pm, idx, key, rec
        except Exception:
            continue
    return None


def _mounted_size_mib(mnt):
    try:
        st = os.statvfs(mnt)
        return round(st.f_blocks * st.f_frsize / 1048576.0, 1)
    except OSError:
        return 0.0


def _volume_size_for(rec):
    """卷容量：测试挂载模式信任索引记录，生产以实际挂载容量为准（防索引滞后）。"""
    size = float((rec or {}).get("size_mib") or 0.0)
    if os.environ.get("WB_VRAM_TIER_TEST_MOUNT") == "1":
        return size
    actual = _mounted_size_mib((rec or {}).get("mount") or "")
    return actual if actual > 0 else size


def _repair_resize_index(pm, key, mount):
    """换卷后修复索引：多守护并发保存可能把 size/status 回退成 staging 快照。"""
    try:
        idx = pm.load_index()
        rec = idx["volumes"].get(key)
        if not isinstance(rec, dict):
            return
        changed = False
        actual = _mounted_size_mib(mount)
        if actual > 0 and int(rec.get("size_mib") or 0) != int(actual):
            rec["size_mib"] = int(actual)
            changed = True
        if rec.get("status") != "active":
            rec["status"] = "active"
            changed = True
        for tkey in (key + "__resize", str(key) + "__resize"):
            stg = idx["volumes"].get(tkey)
            if isinstance(stg, dict):
                if stg.get("dev") and actual and int(stg.get("size_mib") or 0) == int(actual):
                    rec["dev"] = stg.get("dev")
                idx["volumes"].pop(tkey, None)
                changed = True
        if changed:
            pm.save_index(idx)
    except Exception:
        pass


def _ensure_build_ram_capacity(need_mib, now, dry_run=False):
    """显存放不下时按需扩容内存卷承接热构建；返回可写入的净余空间 MiB。"""
    need = max(0.0, float(need_mib))
    ctx = _ram_volume_rec()
    if not ctx:
        return 0.0
    pm, idx, key, rec = ctx
    try:
        size = _volume_size_for(rec)
        free = float(pm.free_mib(rec["mount"]))
    except Exception:
        return 0.0
    avail = max(0.0, free - _volume_reserve_mib(free))
    if avail >= need:
        return avail
    if ram_pressure(now) or swap_pressure(now):
        return avail
    step = int(_env_float("WB_VRAM_TIER_RAM_GROW_STEP_MIB", RAM_BUILD_GROW_STEP_MIB))
    max_mib = _env_float("WB_VRAM_TIER_RAM_GROW_MAX_MIB", RAM_BUILD_GROW_MAX_MIB)
    headroom = _env_float("WB_VRAM_TIER_RAM_MEM_HEADROOM_MIB", RAM_BUILD_MEM_HEADROOM_MIB)
    used = max(0.0, size - free)
    want = int(math.ceil((used + need + RAM_RESERVE_MIB + 16.0) / step) * step)
    want = min(want, int(max_mib))
    grow = max(0.0, want - size)
    if grow <= 0:
        return avail
    if mem_avail_mib(now) - grow < headroom:
        return avail
    if dry_run:
        return max(avail, want - used - _volume_reserve_mib(max(0.0, want - used)))
    try:
        r = pm.resize_volume(key, want, idx)
    except Exception as e:
        log_line("ram grow %s -> %d failed: %r" % (key, want, e))
        return avail
    if not isinstance(r, dict) or not r.get("ok"):
        log_line("ram grow %s -> %d failed: %s" % (key, want, str((r or {}).get("error"))[:120]))
        return avail
    _repair_resize_index(pm, key, rec["mount"])
    try:
        free2 = float(pm.free_mib(rec["mount"]))
        return max(0.0, free2 - _volume_reserve_mib(free2))
    except Exception:
        return avail


def _vol_key_for_target(target, idx):
    """把易失层目标路径映射回所属内存卷 key（用于释放构建缓存后及时缩容还内存）。"""
    try:
        rp = os.path.realpath(target)
    except OSError:
        return None
    for k, rec in (idx.get("volumes") or {}).items():
        if not isinstance(rec, dict):
            continue
        m = rec.get("mount") or ""
        if not m:
            continue
        try:
            mr = os.path.realpath(m)
        except OSError:
            continue
        if rp == mr or rp.startswith(mr + os.sep):
            return k
    return None


def shrink_freed_ram_volumes(keys, now=None, dry_run=False):
    """构建缓存从内存盘释放后，若卷低利用则立即缩容（还真实内存，防 swap）。"""
    keys = [k for k in (keys or []) if k]
    if not keys:
        return []
    out = []
    try:
        max_load = float(os.environ.get("WB_RAM_POOL_RESIZE_MAX_LOAD") or max(4.0, (os.cpu_count() or 4) * 1.5))
        try:
            load = os.getloadavg()[0]
        except OSError:
            load = 0.0
        if load >= max_load:
            return out
    except Exception:
        pass
    try:
        pm = _load_pm()
        idx = pm.load_index()
    except Exception:
        return out
    for key in keys:
        rec = (idx.get("volumes") or {}).get(key)
        if not isinstance(rec, dict) or rec.get("status") != "active":
            continue
        mnt = rec.get("mount") or ""
        if not mnt:
            continue
        try:
            if not pm.is_mounted(mnt):
                continue
            size = float(rec.get("size_mib") or 0.0)
            free = float(pm.free_mib(mnt))
        except Exception:
            continue
        if size <= RAM_VOL_MIN_KEEP_MIB or size < 128.0:
            continue
        used = max(0.0, size - free)
        if used / size >= 0.25:
            continue
        busy = getattr(pm, "_volume_busy", None)
        if callable(busy):
            try:
                if busy(mnt):
                    continue
            except Exception:
                continue
        target = int(max(RAM_VOL_MIN_KEEP_MIB,
                         math.ceil((used * 1.5 + 32.0) / 64.0) * 64.0))
        if target >= size / 1.4:
            continue
        if dry_run:
            out.append({"key": key, "from": size, "to": target, "used_mib": round(used, 2)})
            continue
        try:
            r = pm.resize_volume(key, target, idx)
        except Exception as e:
            r = {"ok": False, "error": repr(e)}
        ok = bool(isinstance(r, dict) and r.get("ok"))
        item = {"key": key, "from": size, "to": target, "used_mib": round(used, 2), "ok": ok}
        if ok:
            _repair_resize_index(pm, key, mnt)
        else:
            item["error"] = str((r or {}).get("error") or "")[:120]
        out.append(item)
    return out


def shrink_idle_ram_volumes(now=None, dry_run=False, min_size_mib=None):
    """内存盘卷低利用且长时间静默后运行中缩容，把真实内存还给系统。"""
    now = time.time() if now is None else now
    min_size = RAM_VOL_IDLE_SHRINK_MIB if min_size_mib is None else float(min_size_mib)
    out = []
    try:
        pm = _load_pm()
        idx = pm.load_index()
    except Exception:
        return out
    for key, rec in list((idx.get("volumes") or {}).items()):
        if not isinstance(rec, dict) or rec.get("status") != "active":
            continue
        if rec.get("kind") == "volatile":
            continue
        mnt = rec.get("mount") or ""
        if not mnt or not pm.is_mounted(mnt):
            continue
        try:
            size = float(rec.get("size_mib") or 0.0)
            free = float(pm.free_mib(mnt))
        except Exception:
            continue
        if size < min_size or size <= 0:
            continue
        used = max(0.0, size - free)
        if used / size >= 0.25:
            continue
        newest = 0.0
        try:
            for dp, dns, fns in os.walk(mnt, followlinks=False):
                dns[:] = [d for d in dns if d not in (".TemporaryItems", ".Trashes", ".fseventsd")][:8]
                for fn in fns[:16]:
                    p = os.path.join(dp, fn)
                    try:
                        if not os.path.islink(p):
                            newest = max(newest, os.path.getmtime(p))
                    except OSError:
                        pass
                if newest and now - newest < RAM_VOL_IDLE_SHRINK_SEC:
                    break
        except OSError:
            continue
        if newest and now - newest < RAM_VOL_IDLE_SHRINK_SEC:
            continue
        busy = getattr(pm, "_volume_busy", None)
        if callable(busy):
            try:
                if busy(mnt):
                    continue
            except Exception:
                continue
        step = int(_env_float("WB_VRAM_TIER_RAM_GROW_STEP_MIB", RAM_BUILD_GROW_STEP_MIB))
        target = int(min(size, max(RAM_VOL_MIN_KEEP_MIB,
                                   math.ceil((used * 1.5 + 24.0) / max(1, step)) * step)))
        if target >= size:
            continue
        item = {"key": key, "from": size, "to": target, "used_mib": round(used, 2)}
        if dry_run:
            out.append(item)
            continue
        try:
            r = pm.resize_volume(key, target, idx)
        except Exception as e:
            r = {"ok": False, "error": repr(e)}
        ok = bool(isinstance(r, dict) and r.get("ok"))
        item["ok"] = ok
        if ok:
            _repair_resize_index(pm, key, mnt)
        else:
            item["error"] = str((r or {}).get("error") or "")[:120]
        out.append(item)
    return out


_COPY_LAST_ERROR = ""


def _tail80(path):
    """长路径仅保留尾部 80 字符，避免挤出异常类型与 errno。"""
    s = str(path)
    return ("..." + s[-80:]) if len(s) > 80 else s


def _set_copy_error(e, src, dst):
    """异常 %r 置于最前，src/dst 各留尾部 80 字符，总长上限 400。"""
    global _COPY_LAST_ERROR
    _COPY_LAST_ERROR = ("%r | src=%s dst=%s" % (e, _tail80(src), _tail80(dst)))[:400]
    return _COPY_LAST_ERROR


def _last_copy_error():
    """返回最近一次复制失败的异常摘要与路径尾部（限 400 字符）。"""
    return _COPY_LAST_ERROR[:400]


def _copy_contents(src, dst):
    """把 src 目录内容复制到 dst（dst 已存在则合并）；返回是否成功。保留符号链接与 mtime。"""
    global _COPY_LAST_ERROR
    _COPY_LAST_ERROR = ""
    os.makedirs(dst, exist_ok=True)
    try:
        for entry in os.listdir(src):
            s = os.path.join(src, entry)
            d = os.path.join(dst, entry)
            if os.path.isdir(s) and not os.path.islink(s):
                shutil.copytree(s, d, symlinks=True, dirs_exist_ok=True,
                                ignore=shutil.ignore_patterns(".TemporaryItems", ".Trashes"))
            else:
                if os.path.lexists(d):
                    if os.path.isdir(d) and not os.path.islink(d):
                        _remove_tree(d)
                    else:
                        os.unlink(d)
                if os.path.islink(s):
                    os.symlink(os.readlink(s), d)
                else:
                    shutil.copy2(s, d)
        return True
    except (OSError, shutil.Error) as e:
        _set_copy_error(e, src, dst)
        log_line("copy %s -> %s failed: %r" % (src, dst, e))
        return False


_REMOVE_TREE_MAX_FILES = 40


def _remove_tree(path, rounds=1):
    """分批清理临时目录：每轮最多删 40 文件，避免触发系统批量删除保护闸门。

    rounds>1 时重复多轮直至清空，用于清理失败复制留下的大临时位；
    每轮仍受 _REMOVE_TREE_MAX_FILES 限制，不产生一次性批量删除。
    """
    for _ in range(max(1, int(rounds))):
        try:
            if os.path.islink(path) or os.path.isfile(path):
                os.unlink(path)
                return
            if not os.path.isdir(path):
                return
            removed = 0
            for dp, dns, fns in os.walk(path, topdown=False, followlinks=False):
                for fn in fns:
                    if removed >= _REMOVE_TREE_MAX_FILES:
                        break
                    try:
                        os.unlink(os.path.join(dp, fn))
                        removed += 1
                    except OSError:
                        pass
                for d in dns:
                    if removed >= _REMOVE_TREE_MAX_FILES:
                        break
                    try:
                        os.rmdir(os.path.join(dp, d))
                    except OSError:
                        pass
                if removed >= _REMOVE_TREE_MAX_FILES:
                    break
            try:
                os.rmdir(path)
            except OSError:
                pass
            if not os.path.lexists(path):
                return
        except OSError:
            return


def _fresh_backup(bak):
    """确保改链备份位可用：多轮分批清理旧备份；清不完则换编号位，绝不因非空目录中断改链。"""
    _remove_tree(bak, rounds=12)
    if not os.path.lexists(bak):
        return bak
    for n in range(1, 6):
        cand = "%s.%d" % (bak, n)
        _remove_tree(cand, rounds=12)
        if not os.path.lexists(cand):
            return cand
    return None


def _ensure_physical(path):
    """确保原路径存在且不是悬空软链（最终回退，保证程序不被阻塞）。"""
    if os.path.islink(path):
        try:
            if os.path.isdir(path) and os.path.realpath(path) != os.path.abspath(path):
                # 若链接目标不存在则删除悬空链，重建真实目录
                if not os.path.exists(os.path.realpath(path)):
                    os.unlink(path)
                else:
                    return True
            else:
                return True
        except OSError:
            try:
                os.unlink(path)
            except OSError:
                return False
    if not os.path.exists(path):
        try:
            os.makedirs(path, exist_ok=True)
        except OSError:
            return False
    return True


def _repoint(path, target):
    """原子改链：path -> target（目标目录已就绪）。支持 path 为软链/文件/真实目录。"""
    try:
        os.makedirs(target, exist_ok=True)
        tmp = path + ".wb_tier_tmp"
        bak = path + ".wb_tier_bak"
        for junk in (tmp, bak):
            if os.path.lexists(junk):
                if os.path.isdir(junk) and not os.path.islink(junk):
                    _remove_tree(junk)
                else:
                    os.unlink(junk)
        os.symlink(target, tmp)
        backup = None
        try:
            if os.path.lexists(path):
                if os.path.isdir(path) and not os.path.islink(path):
                    os.rename(path, bak)
                    backup = bak
                # 文件/软链：os.replace 可原子覆盖
                os.replace(tmp, path)
            else:
                os.replace(tmp, path)
            if backup:
                _remove_tree(backup)
            return True
        except OSError:
            # 回滚：恢复原目录；若写入方在改链窗口重建了原目录，则把备份内容按名合并回去
            # （同盘 rename 不拷贝数据）并清理备份，避免残留 .wb_tier_bak 重复占用真实盘。
            if backup and os.path.lexists(backup):
                if not os.path.lexists(path):
                    try:
                        os.rename(backup, path)
                    except OSError:
                        pass
                elif os.path.isdir(path) and not os.path.islink(path):
                    try:
                        for nm in os.listdir(backup):
                            sp = os.path.join(backup, nm)
                            dp = os.path.join(path, nm)
                            if not os.path.lexists(dp):
                                os.rename(sp, dp)
                        _remove_tree(backup, rounds=12)
                    except OSError:
                        pass
            raise
    except OSError as e:
        log_line("repoint %s -> %s failed: %r" % (path, target, e))
        try:
            if os.path.lexists(path + ".wb_tier_tmp"):
                os.unlink(path + ".wb_tier_tmp")
        except OSError:
            pass
        return False


def _migrate_real_to(src, tier, key, size_mib=0.0):
    """首次纳管：把真实目录迁到指定层的管理根并改为软链。失败回滚物理目录。"""
    target = _target_for(key, tier, size_mib)
    if os.path.islink(src):
        return False, "源已是软链"
    if not os.path.isdir(src):
        return False, "源目录不存在"
    os.makedirs(os.path.dirname(target), exist_ok=True)
    # 先复制到临时目录，成功后替换；避免跨卷 rename 失败或半途丢数据
    tmp = target + ".tier_tmp"
    _remove_tree(tmp, rounds=12)
    if not _copy_contents(src, tmp):
        why = _last_copy_error()
        _remove_tree(tmp)
        # 摘要必须先取：_remove_tree 不写 _COPY_LAST_ERROR，但后续调用会覆盖
        return False, ("复制失败 %s" % why).strip()
    if os.path.lexists(target):
        _remove_tree(target, rounds=12)
    try:
        os.rename(tmp, target)
    except OSError as e:
        _set_copy_error(e, tmp, target)
        if not _copy_contents(tmp, target):
            why = _last_copy_error()
            _remove_tree(tmp)
            return False, ("目标落位失败 %s" % why).strip()
        _remove_tree(tmp)
    # 改链前记录：src 此刻仍是物理目录，改链后 realpath 会指向显存目标导致方向误判
    _record_vb_paths(src, target, _dir_size(target), "tier:migrate")
    ok = _repoint(src, target)
    if not ok:
        # 未能改链：删除已复制目标，保留物理源
        _remove_tree(target, rounds=12)
        return False, "改链失败"
    return True, "ok"


def _shift_tier(src, key, from_tier, to_tier, include_source=False):
    """受管软链换层：复制数据到新层目标并改链，保留旧层可作为清理。"""
    old_target = _target_for(key, from_tier)
    if os.path.islink(src):
        try:
            old_target = os.path.realpath(src)
        except OSError:
            pass
    size_mib = _dir_size(old_target) / 1048576.0 if os.path.isdir(old_target) else 0.0
    new_target = _target_for(key, to_tier, size_mib)
    if os.path.realpath(src) == os.path.realpath(new_target) and os.path.isdir(new_target):
        return True, "already"
    os.makedirs(os.path.dirname(new_target), exist_ok=True)
    if os.path.isdir(old_target):
        tmp = new_target + ".tier_tmp"
        _remove_tree(tmp)
        if not _copy_contents(old_target, tmp):
            why = _last_copy_error()
            _remove_tree(tmp)
            return False, ("复制失败 %s" % why).strip()
        if os.path.lexists(new_target):
            _remove_tree(new_target, rounds=12)
        try:
            os.rename(tmp, new_target)
        except OSError as e:
            _set_copy_error(e, tmp, new_target)
            if not _copy_contents(tmp, new_target):
                why = _last_copy_error()
                _remove_tree(tmp)
                return False, ("目标落位失败 %s" % why).strip()
            _remove_tree(tmp)
    else:
        os.makedirs(new_target, exist_ok=True)
    if not _repoint(src, new_target):
        return False, "改链失败"
    if os.path.isdir(old_target) and os.path.realpath(old_target) != os.path.realpath(new_target):
        _remove_tree(old_target, rounds=25)
    return True, "ok"


def _restore_to_physical(src, key, from_tier):
    """显存卷/内存盘都不可用时的最终回退：把管理根数据复制回真实目录并去掉软链。"""
    target = _target_for(key, from_tier) if from_tier else ""
    try:
        rp = os.path.realpath(src) if os.path.islink(src) else ""
    except OSError:
        rp = ""
    if rp and (not target or rp != target) and from_tier is None:
        return False
    src_data = rp if rp and os.path.isdir(rp) else target
    tmp = src + ".wb_tier_restore"
    _remove_tree(tmp)
    os.makedirs(tmp, exist_ok=True)
    ok_copy = True
    if src_data and os.path.isdir(src_data):
        ok_copy = _copy_contents(src_data, tmp)
    if not ok_copy:
        # 旧层不可读（如已卸载的显存卷）：仍以空物理目录恢复，保证程序不被阻塞（缓存可再生）
        _remove_tree(tmp)
        os.makedirs(tmp, exist_ok=True)
    try:
        if os.path.islink(src):
            os.unlink(src)
        elif os.path.isdir(src):
            # 仍是原目录，无需恢复
            _remove_tree(tmp)
            return True
    except OSError:
        _remove_tree(tmp)
        return False
    moved_bytes = _dir_size(tmp) if os.path.isdir(tmp) else 0
    try:
        os.rename(tmp, src)
    except OSError:
        if not _copy_contents(tmp, src):
            _remove_tree(tmp)
            return False
        _remove_tree(tmp)
    _record_vb_paths(src_data or target, src, moved_bytes, "tier:restore")
    if os.path.isdir(src_data):
        _remove_tree(src_data, rounds=25)  # 彻底清旧显存目标，避免大目录残留泄漏显存
    return True


def offload_ram_to_vram(now=None, dry_run=False, max_items=2):
    """RAM 高位 / VRAM 低位时把 RAM 层条目迁往显存：释放真实内存、利用空闲显存（RAM→VRAM 内存拷贝，0 盘写）。

    只处理 vram_tier 状态中 tier=ram 的受管软链；有打开句柄/显存余量不足则跳过。
    """
    now = time.time() if now is None else float(now)
    st = _load_state()
    entries = st.get("entries") or {}
    moved, errors = [], []
    free = vram_free_mib()
    if free <= 0:
        return {"ok": True, "moved": moved, "errors": errors, "skipped": "vram_full"}
    cands = []
    for key, ent in entries.items():
        if not isinstance(ent, dict) or ent.get("tier") != "ram":
            continue
        p = ent.get("path") or ""
        if not p or not os.path.islink(p):
            continue
        try:
            if _managed_root(p) != "ram":
                continue
            size = _dir_size(os.path.realpath(p)) / 1048576.0
        except OSError:
            continue
        if _path_open_busy(p):
            continue
        cands.append((float(ent.get("bytes") or 0), key, p, ent, size))
    cands.sort(key=lambda x: -x[0])
    for _b, key, p, ent, size in cands[:max(1, int(max_items))]:
        if size > free:
            continue
        if dry_run:
            moved.append({"key": key, "path": p, "size_mib": round(size, 2), "dry_run": True})
            continue
        ok, why = _shift_tier(p, key, "ram", "vram")
        if ok:
            free = max(0.0, free - size)
            meta = {k: ent.get(k) for k in ("vram_fit", "realtime", "heat", "reason", "auto", "dominant")}
            _record(entries, key, p, ent.get("category") or "缓存", "vram", os.path.realpath(p),
                    "ram_offloaded_vram", meta)
            moved.append({"key": key, "path": p, "size_mib": round(size, 2)})
        else:
            errors.append((key, why))
    if moved and not dry_run:
        st["entries"] = entries
        st["updated"] = now
        try:
            _atomic_write(state_path(), st)
        except OSError:
            pass
    return {"ok": not errors, "moved": moved, "errors": errors}


def _load_state():
    d = _load_json(state_path(), {})
    if not isinstance(d, dict):
        d = {}
    if not isinstance(d.get("entries"), dict):
        d["entries"] = {}
    return d


def _record(entries, key, path, cat, tier, target, status="ok", extra=None):
    prev = entries.get(key) if isinstance(entries.get(key), dict) else {}
    ent = {
        "path": path,
        "category": cat,
        "tier": tier,
        "target": target,
        "bytes": _dir_size(path) if os.path.exists(path) else 0,
        "last_used": _mtime(path),
        "status": status,
        "updated": time.time(),
    }
    if prev.get("last_demoted"):
        ent["last_demoted"] = prev.get("last_demoted")
    if isinstance(extra, dict):
        for k in ("vram_fit", "realtime", "heat", "reason", "auto", "dominant", "last_demoted"):
            if k in extra:
                ent[k] = extra[k]
    entries[key] = ent


def _unsuit_reason(profile, heat, is_auto, now, allow_hot=False):
    """不适合放显存的原因（实时性/非冷缓存/热写）；适合则返回 None。

    allow_hot=True 用于构建产物单元：编译活跃写入期正是需要显存承接写入的场景，
    不能因 heat=hot 把刚放入显存的大目录再整目录复制回物理盘。
    """
    fit = float(profile.get("vram_fit") or 0.0)
    if profile.get("realtime"):
        return "实时性高（数据库/活跃日志/临时写），不进显存"
    if fit < VRAM_FIT_MIN:
        return "非冷缓存占比高（源码/文本），不进显存"
    if heat == "hot" and not allow_hot:
        return "写活跃（热缓存），不占显存"
    return None


def _build_context(key, path, is_auto):
    """目录是否属于构建输出语境（其中编译生成的 js/html/css 视为构建产物而非源码）。"""
    if is_auto:
        return True
    base = os.path.basename(os.path.abspath(path).rstrip(os.sep)).lower()
    if key in ("xcode_derived",):
        return True
    if base in ("target", "build", "dist", ".next", ".turbo", ".parcel-cache",
                "__pycache__", "deriveddata", "out"):
        return True
    low = os.path.abspath(path).lower().replace("\\", "/")
    return "/node_modules/.cache" in low or "/dist/" in low


def _plan_target(profile, heat, is_auto, now, vram_left, ram_ok, ram_room, size_mib, cap_mib=0.0,
                 allow_vram=True, build_like=False, local_fs=False):
    """二维分层 + 预算给出目标层与原因。返回 (tier, reason)。

    读写要求大且体积小 → 内存盘优先（低延迟、无 NFS 全局锁争用）；
    读写要求小且体积庞大 → 显存盘优先（容量大、写频次低，构建缓存默认优先显存）；
    文件差异化由 .ram_build_hotfiles.py 执行：仅变更文件进易失层，未变更文件留物理盘。
    local_fs=True：增量编译缓存等需要本地文件锁/硬链接的目录，NFS 显存不支持 → 不进显存。
    """
    if local_fs:
        if ram_ok and ram_room >= size_mib:
            return "ram", "增量编译需本地文件锁/硬链接，不进显存→内存盘优先"
        return "disk", "增量编译需本地文件锁/硬链接，不进显存；内存盘余量不足保持物理盘"
    # 小体积高频写：即使显存有余量也优先内存盘
    if size_mib <= SMALL_HOT_MAX_MIB and (heat == "hot" or bool(profile.get("realtime"))):
        if ram_ok and ram_room >= size_mib:
            return "ram", "小体积高频写（%.1f MiB≤%.0f MiB）→内存盘优先" % (size_mib, SMALL_HOT_MAX_MIB)
        return "disk", "小体积高频写但内存盘余量不足，留物理盘"
    why = _unsuit_reason(profile, heat, is_auto, now, allow_hot=build_like)
    if why:
        if ram_ok and ram_room >= size_mib:
            return "ram", why + "·放内存盘"
        return "disk", why + "（内存盘余量不足，留物理盘）"
    if is_auto and not build_like and now - float(profile.get("newest_mtime") or 0.0) < AUTO_COOLDOWN_SEC:
        return "disk", "自动发现·近期仍有写入，等待冷却"
    if cap_mib > 0 and size_mib > cap_mib:
        if ram_ok and ram_room >= size_mib:
            return "ram", "体积 %.0f MiB 超过显存卷上限 %.0f MiB→回退内存盘" % (size_mib, cap_mib)
        return "disk", "体积 %.0f MiB 超过显存卷上限 %.0f MiB 且内存盘余量不足，保持物理盘" % (size_mib, cap_mib)
    if not allow_vram or local_fs:
        # 显式禁止显存（外部调用/测试）：回退内存盘或物理盘
        if ram_ok and ram_room >= size_mib:
            return "ram", "显式禁用显存→放内存盘"
        return "disk", "显式禁用显存且内存盘余量不足，留物理盘"
    if vram_left >= size_mib:
        if size_mib >= LARGE_COLD_MIN_MIB and heat in ("cold", "unknown"):
            return "vram", "大体积低频写（%.1f MiB≥%.0f MiB）→显存优先" % (size_mib, LARGE_COLD_MIN_MIB)
        return "vram", "冷缓存·优先显存"
    if ram_ok and ram_room >= size_mib:
        return "ram", "显存余量不足→回退内存盘"
    return "disk", "显存与内存盘余量均不足，保持物理盘"


def _kv(key, tier, reason, profile, heat, is_auto):
    return {"vram_fit": float(profile.get("vram_fit") or 0.0),
            "realtime": bool(profile.get("realtime")),
            "heat": heat, "reason": reason, "auto": bool(is_auto),
            "dominant": profile.get("dominant") or "other"}


# ---------- 社交缓存（QQ / 微信图片、朋友圈广告图、不重要日志）入显存 ----------
# 仅复用 .ram_social.py 已严格白名单过滤的 plan_targets()；再兜底排除凭据/数据库 token，
# 登录态、聊天记录、文档永不纳管。显存易失，数据仅作可重建缓存，服务重建时由 social 自愈。
SOCIAL_CREDENTIAL_TOKENS = (
    "cookie", "keychain", "token", "secret", "credential", "password",
    ".db", "sqlite", "login", "account",
)


def _tier_social_mod():
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".ram_social.py")
    spec = importlib.util.spec_from_file_location("wb_vram_tier_social_lib", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_TIER_SOCIAL_MOD_CACHE = {}


def _tier_social_mod_cached():
    """社交模块实例缓存：daemon 每轮都 exec_module(.ram_social.py) 浪费编译/初始化。

    缓存键含 .ram_social.py 的 mtime：源码更新后自动重编译，不影响开发迭代。
    测试用例以独立实例加载（load("wb_social_vram_test", ...)），不经过本函数。
    """
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".ram_social.py")
    try:
        mt = os.path.getmtime(p)
    except OSError:
        mt = 0.0
    key = "%s|%s" % (p, mt)
    mod = _TIER_SOCIAL_MOD_CACHE.get(key)
    if mod is None:
        mod = _tier_social_mod()
        _TIER_SOCIAL_MOD_CACHE.clear()
        _TIER_SOCIAL_MOD_CACHE[key] = mod
    return mod


def social_vram_root():
    return os.path.join(vram_mnt(), SOCIAL_DIR)


def social_map_path():
    return os.path.join(ram_home(), "social_vram_map.json")


def social_demand_path():
    return os.path.join(ram_home(), "vramfs_demand.json")


def social_key(rkey, rel):
    return "soc_" + hashlib.sha1(("%s|%s" % (rkey, rel)).encode("utf-8")).hexdigest()[:10]


def _social_safe(rel):
    low = rel.lower()
    return not any(tok in low for tok in SOCIAL_CREDENTIAL_TOKENS)


def _target_has_data(path, limit=64):
    """目标目录是否含任意文件（部分损坏检测：目录在但数据全丢/目录空）。"""
    try:
        for _dp, _dns, fns in os.walk(path, followlinks=False):
            if fns:
                return True
            limit -= 1
            if limit <= 0:
                return False
    except OSError:
        return False
    return False


def _classifier_mod():
    """内容签名+路径语义分类器（懒加载，源码 mtime 变更自动重载）。"""
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".ram_data_classify.py")
    try:
        mt = os.path.getmtime(p)
    except OSError:
        return None
    global _CLASSIFIER_CACHE
    key = ("cls", p, mt)
    hit = _CLASSIFIER_CACHE.get(key)
    if hit is not None:
        return hit
    try:
        spec = importlib.util.spec_from_file_location("wb_data_classify", p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    except Exception:
        return None
    _CLASSIFIER_CACHE[key] = mod
    return mod


_CLASSIFIER_CACHE = {}


def _importance_mod():
    """通用程序目录重要性评分引擎（网络语义+内容签名，懒加载）。"""
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".ram_importance.py")
    try:
        mt = os.path.getmtime(p)
    except OSError:
        return None
    global _CLASSIFIER_CACHE
    key = ("imp", p, mt)
    hit = _CLASSIFIER_CACHE.get(key)
    if hit is not None:
        return hit
    try:
        spec = importlib.util.spec_from_file_location("wb_importance", p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    except Exception:
        return None
    _CLASSIFIER_CACHE[key] = mod
    return mod


DIRECT_DIR = "_direct"
GENERAL_DIR = "_importance"
# 浏览器/Chromium 内核可再生缓存（Cache/Code Cache/GPU/Dawn/Shader）统一由
# .ram_browser_cache.py 放内存盘（网页加载最敏感，内存盘延迟远低于显存 NFS）；
# 显存层不再把这些目录直放显存，也不接管已迁回内存盘的旧记录。
WEB_KERNEL_CACHE_NAMES = frozenset((
    "Cache", "Code Cache", "GPUCache", "DawnCache",
    "DawnGraphiteCache", "DawnWebGPUCache", "GrShaderCache",
    "ShaderCache", "GraphiteDawnCache", "Shared Dictionary",
))


def _is_browser_kernel_cache(path):
    return os.path.basename(str(path or "").rstrip("/")) in WEB_KERNEL_CACHE_NAMES
DIRECT_ACTIVE_SEC = float(os.environ.get("WB_VRAM_SOCIAL_DIRECT_ACTIVE_H", "72")) * 3600.0
DIRECT_TTL_HOURS = float(os.environ.get("WB_VRAM_SOCIAL_DIRECT_TTL_H", "72"))
# 显存只留高频写：直放缓存目录长时间（默认 6h）无任何写入即零写盘回滚到原始物理目录（bak rename），
# 释放显存与 SSD 备份副本；记录墓碑避免冷却后立刻被重新复制上显存（有新的写入才可再次直放）。
DIRECT_EVICT_IDLE_SEC = float(os.environ.get("WB_VRAM_DIRECT_EVICT_IDLE_H", "6")) * 3600.0
DIRECT_EVICT_SWEEP_SEC = float(os.environ.get("WB_VRAM_DIRECT_EVICT_SWEEP", "300"))
DIRECT_EVICT_KEEP_SEC = float(os.environ.get("WB_VRAM_DIRECT_EVICT_KEEP_H", "168")) * 3600.0
_LAST_DIRECT_SWEEP = [0.0]


def _social_direct_entries(m, run, now):
    """微信小程序/公众号下载包缓存 + applet codecache：直达显存（不经 .wx_ramdisk）。

    只收「近 72h 有写入」的活跃目录（冷账号的静态包留物理盘，不占显存）；
    放置前用分类器逐文件采样确认不含 SQLite/登录态等 PERSIST 证据。
    运行中身份仅对「纯可再生追加型下载缓存」（importance.hot_safe=True）热切换，
    其余仍等退出后迁入，避免持有句柄的有状态目录被替换。
    """
    c = _classifier_mod()
    if c is None:
        return []
    imp = _importance_mod()
    out = []
    for r in m.roots():
        if r.get("kind") != "wechat":
            continue
        rkey = r["key"]
        running = bool(run.get(rkey))
        dirs = list(c.wechat_vram_direct_dirs(r.get("data_root"), r.get("annex")))
        try:
            # 服务号文章图片（HttpResource 纯图片目录）同样直放显存，避免浏览服务号狂写 SSD
            dirs += c.wechat_http_image_dirs(r.get("data_root"))
        except Exception:
            pass
        for d in dirs:
            src = d["path"]
            try:
                newest = 0.0
                seen = 0
                for dp, dns, fns in os.walk(src, followlinks=False):
                    for fn in fns:
                        try:
                            mt = os.lstat(os.path.join(dp, fn)).st_mtime
                        except OSError:
                            continue
                        seen += 1
                        if mt > newest:
                            newest = mt
                # 悬空软链（VRAM 服务重建/卷丢失）必须继续入选以便自愈；空目录/冷目录不入选
                if seen == 0:
                    if not os.path.islink(src):
                        continue
                elif now - newest > DIRECT_ACTIVE_SEC:
                    continue
            except OSError:
                continue
            ok, rep = c.is_regenerable_cache_dir(src, now=now, max_files=200)
            if not ok:
                continue
            linked = os.path.islink(src)
            hot_safe = linked  # 已纳管软链保留自愈资格，无需对显存软链重新内容评分
            if running and not linked:
                if imp is None:
                    continue
                ir = imp.score_directory(src, now=now, max_files=200)
                hot_safe = bool(ir.get("hot_safe"))
                if not hot_safe:
                    continue
            rel = "direct/" + d["uid"] + "/" + d["rel"]
            out.append({"key": social_key(rkey, rel), "category": "社交缓存直放显存",
                        "path": src, "auto": True, "social": True, "direct": True,
                        "rkey": rkey, "rel": rel, "kind": "vramcache",
                        "linked": linked, "running": running, "newest": newest,
                        "hot_safe": hot_safe, "root": r})
    return out


def _general_direct_entries(m, run, now, seen_src=None):
    """通用程序级重要性引擎发现的可再生缓存目录，直放显存。

    不绑定任何程序/bundle/账户名：从真实目录结构 + 内容签名逐目录评分，
    天然覆盖多开、多账户与新增同类程序。运行中实例仅限 hot_safe=True 的
    纯图片/静态下载缓存；其余按退出后调度。
    """
    imp = _importance_mod()
    if imp is None:
        return []
    seen_src = seen_src if seen_src is not None else set()
    home = os.environ.get("WB_SOCIAL_HOME") or os.path.expanduser("~")
    try:
        discovered = imp.discover_directories(home=home)
    except Exception:
        return []
    # 真实容器 -> 运行中身份精确映射（不依赖字符串近似，避免多开误判运行中）
    bundle_running = {}
    family_running = {}
    for r in m.roots():
        b = (r.get("bundle") or "").lower()
        is_run = bool(run.get(r["key"]))
        if b:
            bundle_running[b] = is_run
        # 非沙箱同名数据根（例如 ~/Library/Application Support/QQ/Partitions）
        for tok in set([b.rsplit(".", 1)[-1] if b else "", (r.get("app") or "").lower()]):
            if tok and len(tok) >= 2:
                family_running[tok] = family_running.get(tok, False) or is_run
    # 通用运行中进程快照（覆盖非社交程序，如 Chrome/Codex；隔离测试下返回空列表）
    procs = []
    try:
        pm = m._proc_map()
        if pm:
            ok_p, procs = pm.snapshot()
            if not ok_p:
                procs = []
    except Exception:
        procs = []
    ranked = []
    for d in discovered:
        src = os.path.abspath(d["path"])
        if src in seen_src:
            continue
        if _is_browser_kernel_cache(src):
            continue
        low = src.replace("\\", "/").lower()
        # 排除本系统自身 backing/日志与显存卷，避免自指循环
        if "/ramcachemanager/" in low or "/volumes/ramcache" in low or "/.wx_ramdisk/" in low:
            continue
        # 祖先 cache/temp 目录混合聊天图片与状态缓存，整体热切换+TTL 清理会导致
        # 微信提示「图片已过期或被清理」：只允许明确的纯可再生叶子目录。
        base_low = os.path.basename(src).lower()
        if base_low in ("cache", "caches", "temp", "tmp"):
            continue
        if base_low in CRITICAL_APP_DIRS:
            continue
        chat_segs = ("message", "bubble", "thumb", "imagetemp", "emoticon",
                     "sns", "weappicon", "head_image", "msg", "attach")
        if any("/" + seg + "/" in low + "/" for seg in chat_segs):
            continue
        if os.path.islink(src):
            continue
        rep = imp.score_directory(src, now=now, max_files=200)
        if rep.get("tier") != imp.CACHE or rep.get("importance", 100) > 35:
            continue
        if rep.get("persist_files", 0) > 0 or rep.get("unknown_files", 0) > 0:
            continue
        # 只管有实际写入/有体积的目录；空目录交给应用按需在显存中重建
        if rep.get("recent_1h_bytes", 0) < (64 * 1024) and rep.get("total_bytes", 0) < (512 * 1024):
            continue
        # 单目录上限，避免超大组件包一次吃满显存影响 GPU
        if rep.get("total_bytes", 0) > (96 * 1048576):
            continue
        owner = d["owner"].replace("/", "_")
        rel = d["rel"]
        rkey = "gen-" + owner[:48]
        key = "importance:" + hashlib.sha1(src.encode("utf-8")).hexdigest()[:16]
        ranked.append({
            "src": src, "rep": rep, "key": key, "rkey": rkey, "rel": rel,
            "owner": d["owner"],
            "target": os.path.abspath(os.path.join(social_vram_root(), GENERAL_DIR,
                                                   key.split(":")[-1])),
            "category": "通用重要性缓存直放显存",
            "importance": rep["importance"], "hot_safe": bool(rep.get("hot_safe")),
        })
    # 祖先优先：父目录已入选则跳过后代，避免重复搬迁与双重计数
    ranked.sort(key=lambda e: (e["src"].count("/"), len(e["src"])))
    chosen = []
    accepted = []
    for e in ranked:
        p = e["src"].rstrip("/") + "/"
        if any(p.startswith(a.rstrip("/") + "/") for a in accepted):
            continue
        accepted.append(e["src"])
        chosen.append(e)
    out = []
    for e in chosen:
        running = _owner_running(e["owner"], bundle_running, family_running,
                                 rel=e["rel"], procs=procs)
        if running and not e["hot_safe"]:
            continue
        out.append({
            "key": e["key"], "category": e["category"], "path": e["src"],
            "auto": True, "social": True, "direct": True, "general": True,
            "rkey": e["rkey"], "rel": e["rel"], "kind": "vramcache",
            "target": e["target"], "linked": False, "running": running,
            "hot_safe": e["hot_safe"], "importance": e["importance"],
            "root": {"key": e["rkey"], "data_root": os.path.dirname(os.path.dirname(e["src"]))},
        })
    # 已纳管的通用直放软链继续入选，保证显存服务重建/数据丢失时能自愈（不留悬空）
    try:
        smap = _load_json(social_map_path(), {})
        vgen_root = os.path.join(social_vram_root(), GENERAL_DIR) + os.sep
        have = set(e["key"] for e in out)
        for src0, rec in list(smap.items()):
            if not isinstance(rec, dict) or not rec.get("direct"):
                continue
            tgt0 = os.path.abspath(str(rec.get("target") or ""))
            if not tgt0.startswith(vgen_root):
                continue
            src0 = os.path.abspath(src0)
            if not os.path.islink(src0):
                continue
            if _is_browser_kernel_cache(src0):
                continue
            key0 = "importance:" + hashlib.sha1(src0.encode("utf-8")).hexdigest()[:16]
            if key0 in have:
                continue
            have.add(key0)
            owner0 = str(rec.get("rkey") or "gen")[4:]
            out.append({
                "key": key0, "category": "通用重要性缓存直放显存", "path": src0,
                "auto": True, "social": True, "direct": True, "general": True,
                "rkey": str(rec.get("rkey") or "gen"), "rel": str(rec.get("rel") or ""),
                "kind": "vramcache", "target": tgt0, "linked": True,
                "running": _owner_running(owner0, bundle_running, family_running,
                                          rel=str(rec.get("rel") or ""), procs=procs),
                "hot_safe": True, "importance": int(rec.get("importance") or 8),
                "root": {"key": str(rec.get("rkey") or "gen"), "data_root": ""},
            })
    except Exception:
        pass
    return out


_APP_TOKEN_STOP = frozenset((
    "default", "cache", "caches", "data", "library", "application", "support",
    "profiles", "partitions", "service", "worker", "code", "gpu", "shared",
    "dictionary", "crashpad", "component", "safe", "browsing", "certificate",
    "revocation", "optimization", "hints", "shader", "google", "microsoft",
    "tencent", "apple", "users", "documents", "containers", "app", "def",
))


def _owner_running(owner, bundle_running, family_running=None, rel="", procs=None):
    """按真实容器/应用名/运行进程判定通用目录所属实例是否在运行。

    多开容器（com.tencent.xinWeChat.yo 等）各自独立求值，绝不按近似字符串
    把运行中实例误判为已退出而热切换非 hot_safe 目录。
    """
    low = (owner or "").lower()
    # 精确容器命中时直接信任该实例的运行态，不让家族 token 覆盖已退出分身
    for bundle, running in bundle_running.items():
        if low == bundle or low.startswith(bundle + ".") or bundle.startswith(low + "."):
            return bool(running)
    tokens = low.replace("/", ".").split(".")
    for tok in tokens:
        if tok and family_running and family_running.get(tok):
            return True
    # 非沙箱应用数据根（~/Library/Application Support/Google/Chrome/...）：
    # 用 rel 中的真实应用名段匹配进程命令行，运行中只允许 hot_safe 目录热切换。
    if procs:
        segs = list((rel or "").replace("\\", "/").split("/"))
        if not low.startswith("com."):
            segs += low.replace("/", ".").split(".")
        for seg in segs:
            s = seg.lower()
            if len(s) < 4 or s in _APP_TOKEN_STOP or "." in s:
                continue
            for _, cmd in procs:
                if s in cmd.lower():
                    return True
    return False


def _direct_evicted_path():
    return os.path.join(ram_home(), "logs", "vram_direct_evict.json")


def _load_direct_evicted():
    d = _load_json(_direct_evicted_path(), {})
    return d if isinstance(d, dict) else {}


def _save_direct_evicted(d):
    try:
        _atomic_write(_direct_evicted_path(), d)
    except Exception:
        pass


def _dir_newest_mtime(path, limit=20000):
    """目录内最新文件 mtime（不含软链），无文件返回 0；超上限停止遍历返回已见最大值。"""
    newest = 0.0
    seen = 0
    try:
        for dp, dns, fns in os.walk(path, followlinks=False):
            for fn in fns:
                fp = os.path.join(dp, fn)
                try:
                    st = os.lstat(fp)
                except OSError:
                    continue
                if os.path.islink(fp) or not os.path.isfile(fp):
                    continue
                seen += 1
                if st.st_mtime > newest:
                    newest = st.st_mtime
                if seen >= limit:
                    return newest
    except OSError:
        pass
    return newest


def _dir_quick_stats(path, limit=5000):
    """快速统计目录内普通文件数与字节数（不含软链），超上限提前返回。"""
    n = 0
    total = 0
    try:
        for dp, dns, fns in os.walk(path, followlinks=False):
            for fn in fns:
                fp = os.path.join(dp, fn)
                try:
                    if os.path.islink(fp) or not os.path.isfile(fp):
                        continue
                    st = os.lstat(fp)
                except OSError:
                    continue
                n += 1
                total += st.st_size
                if n >= limit:
                    return n, total
    except OSError:
        pass
    return n, total


def _rmdir_empty_tree(path):
    """删除只含空目录的树（任何文件存在则抛 OSError，不丢数据）。"""
    for dp, dns, fns in os.walk(path, topdown=False, followlinks=False):
        if fns:
            raise OSError("not empty: %s" % dp)
        for d in dns:
            os.rmdir(os.path.join(dp, d))
    os.rmdir(path)


def _direct_bak_slots(src, rec_bak=""):
    """列出源目录旁的所有直放回滚备份槽（.wb_direct_bak 及 .wb_direct_bak.N）。"""
    out = []
    d = os.path.dirname(src)
    bn = os.path.basename(src) + ".wb_direct_bak"
    try:
        for nm in os.listdir(d):
            if nm == bn or nm.startswith(bn + "."):
                p = os.path.join(d, nm)
                try:
                    if os.path.isdir(p) and not os.path.islink(p):
                        out.append(p)
                except OSError:
                    pass
    except OSError:
        pass
    if rec_bak and rec_bak != src and rec_bak not in out:
        try:
            if os.path.isdir(rec_bak) and not os.path.islink(rec_bak):
                out.append(rec_bak)
        except OSError:
            pass
    return out


def _retire_bak_slot(bak, now, errors, label=""):
    """分批清理过期备份槽：先小批删（≤80 文件），剩余入后台慢删队列，避免批量删除卡顿。"""
    try:
        _remove_tree(bak, rounds=2)
        if os.path.lexists(bak):
            mc = _load_media_cleanup()
            mc[bak] = {"ts": now, "src": label, "kind": "direct_bak"}
            _save_media_cleanup(mc)
    except Exception as e:
        errors.append((label, "直放旧备份清理失败: %r" % (e,)))


def _pick_nonempty_bak(slots):
    best, best_n, best_b = "", 0, 0
    for b in slots:
        n, tot = _dir_quick_stats(b, limit=5000)
        if n > best_n or (n == best_n and tot > best_b):
            best, best_n, best_b = b, n, tot
    return (best if best_n > 0 else ""), best_n, best_b


def _reconcile_direct_smap(smap, now, actions, errors, dry_run=False):
    """校正直放显存登记表与实际源目录的分歧（显存丢失/悬空链修复后的残留）。

    典型场景：显存卷重建后直放源被回滚/应用重建为空目录，而 smap 仍登记为 direct，
    旧 `.wb_direct_bak[.N]` 成为占用真实磁盘的过期回滚副本。处理原则（零写盘优先）：
      - 源缺失/空壳或显存目标为空壳、原始备份仍在 → 删空壳/直接 rename 备份回源（0 写盘恢复数据）；
      - 源已由应用重写（非空真目录）→ 清理全部过期备份槽（小批删除 + 后台慢删队列），保留源；
      - 均落墓碑（以恢复后源目录最新 mtime 为准），无新写入不再重复复制上显存。
    """
    if not isinstance(smap, dict):
        return 0
    try:
        evicted = _load_direct_evicted()
    except Exception:
        evicted = {}
    ev_changed = False
    fixed = 0
    for src, rec in list(smap.items()):
        if not isinstance(rec, dict) or not rec.get("direct"):
            continue
        label = rec.get("rel") or src
        if os.path.islink(src):
            # 源链指向的显存目标已成空壳、而原始备份非空 → 零写盘恢复备份到源目录
            tgt = rec.get("target") or ""
            try:
                same_tgt = bool(tgt) and os.path.realpath(src) == os.path.realpath(tgt)
            except OSError:
                same_tgt = False
            if not (same_tgt and os.path.isdir(tgt)):
                continue
            tn, _tb = _dir_quick_stats(tgt, limit=1)
            if tn > 0:
                continue
            slots = _direct_bak_slots(src, rec.get("bak") or "")
            pick, bn, bb = _pick_nonempty_bak(slots)
            if not pick:
                continue
            if dry_run:
                actions.append((label, "direct_restore_bak", "plan"))
                continue
            try:
                os.unlink(src)
                os.rename(pick, src)
            except OSError as e:
                try:
                    if not os.path.lexists(src) and os.path.isdir(tgt):
                        os.symlink(tgt, src)
                except OSError:
                    pass
                errors.append((label, "直放源恢复失败: %r" % (e,)))
                continue
            _remove_tree(tgt, rounds=4)
            for other in slots:
                if other != pick and os.path.isdir(other):
                    _retire_bak_slot(other, now, errors, label)
            smap.pop(src, None)
            evicted[src] = {"mtime": _dir_newest_mtime(src), "ts": now}
            ev_changed = True
            fixed += 1
            actions.append((label, "direct_restore_bak", "ok (%.2fMiB)" % (bb / 1048576.0)))
            continue
        if os.path.lexists(src) and (os.path.islink(src) or not os.path.isdir(src)):
            continue
        slots = _direct_bak_slots(src, rec.get("bak") or "")
        if not os.path.lexists(src):
            pick, bn, bb = _pick_nonempty_bak(slots)
            if pick:
                if dry_run:
                    actions.append((label, "direct_restore_bak", "plan"))
                    continue
                try:
                    os.rename(pick, src)
                except OSError as e:
                    errors.append((label, "直放源恢复失败: %r" % (e,)))
                    continue
                for other in slots:
                    if other != pick and os.path.isdir(other):
                        _retire_bak_slot(other, now, errors, label)
                smap.pop(src, None)
                evicted[src] = {"mtime": _dir_newest_mtime(src), "ts": now}
                ev_changed = True
                fixed += 1
                actions.append((label, "direct_restore_bak", "ok (%.2fMiB)" % (bb / 1048576.0)))
                continue
            if dry_run:
                actions.append((label, "direct_smap_drop", "plan"))
                continue
            for b in slots:
                _retire_bak_slot(b, now, errors, label)
            smap.pop(src, None)
            evicted[src] = {"mtime": 0.0, "ts": now}
            ev_changed = True
            fixed += 1
            actions.append((label, "direct_smap_drop", "ok"))
            continue
        # 源为真实目录
        sn, sb = _dir_quick_stats(src, limit=1)
        if sn == 0 and slots:
            pick, bn, bb = _pick_nonempty_bak(slots)
            if pick:
                if dry_run:
                    actions.append((label, "direct_restore_bak", "plan"))
                    continue
                try:
                    _rmdir_empty_tree(src)
                    os.rename(pick, src)
                except OSError as e:
                    errors.append((label, "直放源恢复失败: %r" % (e,)))
                    continue
                for other in slots:
                    if other != pick and os.path.isdir(other):
                        _retire_bak_slot(other, now, errors, label)
                smap.pop(src, None)
                evicted[src] = {"mtime": _dir_newest_mtime(src), "ts": now}
                ev_changed = True
                fixed += 1
                actions.append((label, "direct_restore_bak", "ok (%.2fMiB)" % (bb / 1048576.0)))
                continue
        if slots:
            if dry_run:
                actions.append((label, "direct_drop_stale_bak", "plan"))
                continue
            for b in slots:
                _retire_bak_slot(b, now, errors, label)
            actions.append((label, "direct_drop_stale_bak", "ok (%d slots)" % len(slots)))
        else:
            if dry_run:
                actions.append((label, "direct_smap_drop", "plan"))
                continue
            actions.append((label, "direct_smap_drop", "ok"))
        smap.pop(src, None)
        evicted[src] = {"mtime": _dir_newest_mtime(src), "ts": now}
        ev_changed = True
        fixed += 1
    if ev_changed and not dry_run:
        try:
            _save_direct_evicted(evicted)
        except Exception:
            pass
    return fixed


def _direct_recently_evicted(evicted, src, newest=None):
    """墓碑判定：自上次冷迁出后无新写入（newest <= 墓碑 mtime）则不再入选直放。"""
    ev = (evicted or {}).get(src)
    if not isinstance(ev, dict):
        return False
    cut_m = float(ev.get("mtime") or 0.0)
    if newest is None:
        newest = _dir_newest_mtime(src)
    return float(newest or 0.0) <= cut_m


def _evict_cold_direct(smap, now, refs_fn, dry_run, actions, errors):
    """冷直放缓存零写盘迁回物理盘：删除软链 → 原始备份目录 rename 回原路径 → 删显存副本。

    仅对「显存目标内仍有文件且最新写入已超过 DIRECT_EVICT_IDLE_SEC」「无进程打开句柄」
    「原始备份目录存在」的直放条目执行；先落墓碑，避免下一轮候选再次复制到显存。
    """
    if DIRECT_EVICT_IDLE_SEC <= 0 or not isinstance(smap, dict):
        return 0.0
    if _LAST_DIRECT_SWEEP[0] and now - _LAST_DIRECT_SWEEP[0] < DIRECT_EVICT_SWEEP_SEC:
        return 0.0
    _LAST_DIRECT_SWEEP[0] = now
    try:
        refs = refs_fn()
    except Exception:
        refs = None
    if refs is None:
        return 0.0  # 无法确认句柄时保守不迁出
    refs = list(refs)
    evicted = _load_direct_evicted()
    changed = False
    freed = 0.0
    for src, rec in list(smap.items()):
        if not isinstance(rec, dict) or not rec.get("direct"):
            continue
        target = rec.get("target") or ""
        if not target or not os.path.islink(src):
            continue
        try:
            if os.path.realpath(src) != os.path.realpath(target):
                continue
        except OSError:
            continue
        if not os.path.isdir(target) or os.path.islink(target):
            continue
        bak = rec.get("bak") or (src + ".wb_direct_bak")
        if not bak or not os.path.isdir(bak) or os.path.islink(bak):
            continue
        newest = 0.0
        nfiles = 0
        total = 0
        try:
            for dp, dns, fns in os.walk(target, followlinks=False):
                for fn in fns:
                    fp = os.path.join(dp, fn)
                    try:
                        st = os.lstat(fp)
                    except OSError:
                        continue
                    if os.path.islink(fp) or not os.path.isfile(fp):
                        continue
                    nfiles += 1
                    total += st.st_size
                    if st.st_mtime > newest:
                        newest = st.st_mtime
        except OSError:
            continue
        if nfiles == 0 or now - newest < DIRECT_EVICT_IDLE_SEC:
            continue
        try:
            prefixes = tuple(x.rstrip(os.sep) + os.sep for x in
                             {target, os.path.realpath(target), src, os.path.realpath(src)})
            exact = {target, os.path.realpath(target), src, os.path.realpath(src)}
        except OSError:
            prefixes = (target.rstrip(os.sep) + os.sep, src.rstrip(os.sep) + os.sep)
            exact = {target, src}
        open_hit = False
        for rp in refs:
            if rp in exact or rp.startswith(prefixes):
                open_hit = True
                break
        if open_hit:
            continue
        label = rec.get("rel") or src
        if dry_run:
            actions.append((label, "vram->disk(cold)", "plan freed=%.1fMiB" % (total / 1048576.0)))
            continue
        try:
            os.unlink(src)
            os.rename(bak, src)
        except OSError as e:
            try:
                if not os.path.lexists(src) and os.path.isdir(target):
                    os.symlink(target, src)
            except OSError:
                pass
            errors.append((label, "显存直放冷迁出失败: %r" % (e,)))
            continue
        _remove_tree(target, rounds=4)
        smap.pop(src, None)
        # 墓碑取「显存副本最新写入」与「恢复后的物理目录最新 mtime」的较大值：
        # 仅当后续出现更新的写入（恢复到物理盘之后又被写）才允许再次直放，避免来回搬移抖动。
        restored_newest = _dir_newest_mtime(src)
        evicted[src] = {"mtime": max(newest, restored_newest), "ts": now}
        changed = True
        freed += total / 1048576.0
        actions.append((label, "vram->disk(cold)", "freed=%.1fMiB" % (total / 1048576.0)))
    # 清理过期/失效墓碑，避免状态无限增长
    for k in list(evicted.keys()):
        v = evicted.get(k)
        if not isinstance(v, dict) or float(v.get("ts") or 0) < now - DIRECT_EVICT_KEEP_SEC \
                or not os.path.exists(k):
            evicted.pop(k, None)
            changed = True
    if changed and not dry_run:
        _save_direct_evicted(evicted)
    return freed


def cleanup_direct_caches(smap, now, dry_run=False, min_interval=600):
    """显存直放缓存 TTL 清理（默认 72h）：仅淘汰明确可再生的下载包/HTTP 图片/字节码。

    严禁清理聊天图片与朋友圈展示缓存（Message/Bubble/Thumb/Sns/Emoticon/WeAppIcon/
    temp），否则微信会提示「图片已过期或被清理」。
    """
    if not isinstance(smap, dict):
        return {"deleted": 0, "freed_mib": 0.0}
    marker = os.path.join(ram_home(), "logs", "vram_direct_clean.ts")
    if not dry_run:
        try:
            with open(marker, "r", encoding="utf-8") as f:
                if now - float(f.read().strip() or 0) < min_interval:
                    return {"deleted": 0, "freed_mib": 0.0, "throttled": True}
        except (OSError, ValueError):
            pass
    cutoff = now - DIRECT_TTL_HOURS * 3600.0
    deleted = 0
    freed = 0
    max_per_run = 40  # 单轮删除上限，避免触发系统批量删除保护
    for src, rec in list(smap.items()):
        if not isinstance(rec, dict) or not rec.get("direct"):
            continue
        target = rec.get("target") or ""
        if not target or os.path.islink(target) or not os.path.isdir(target):
            continue
        low_t = (str(src) + " " + target).replace("\\", "/").lower()
        ttl_safe = ("httpresource", "/xworker/", "/applet/codecache", "codecache",
                    "gpucache", "dawncache", "safe browsing", "certificaterevocation",
                    "component_crx_cache", "/cachestorage")
        blocked = ("/message/", "/bubble/", "/thumb/", "/imagetemp/", "/emoticon/",
                   "/sns/", "/weappicon/", "/head_image", "/temp/", "radium/cache")
        if any(b in low_t for b in blocked) or not any(s in low_t for s in ttl_safe):
            continue
        files = []
        total = 0
        for dp, dns, fns in os.walk(target, followlinks=False):
            for fn in fns:
                fp = os.path.join(dp, fn)
                try:
                    st = os.lstat(fp)
                except OSError:
                    continue
                if os.path.islink(fp) or not os.path.isfile(fp):
                    continue
                total += st.st_size
                if st.st_mtime <= cutoff:
                    files.append((st.st_size, fp))
        if files:
            for sz, fp in files:
                if deleted >= max_per_run:
                    break
                if dry_run:
                    deleted += 1
                    freed += sz
                    continue
                try:
                    os.unlink(fp)
                    deleted += 1
                    freed += sz
                    total -= sz
                except OSError:
                    pass
            if not dry_run:
                for dp, dns, fns in os.walk(target, topdown=False, followlinks=False):
                    for d in dns:
                        dpth = os.path.join(dp, d)
                        try:
                            if not os.listdir(dpth):
                                os.rmdir(dpth)
                        except OSError:
                            pass
                rec["size_mib"] = round(max(0, total) / 1048576.0, 2)
    if not dry_run:
        try:
            _atomic_write(marker, now)
        except Exception:
            pass
    return {"deleted": deleted, "freed_mib": round(freed / 1048576.0, 2)}


def _merge_missing_from_backup(back, target, limit=5001):
    """从物理 backing 补齐显存目标缺失文件（不覆盖已存在文件）。

    显存卷易失：服务重建后 `_social` 下可能被清空；应用也可能在空目录里先写入新文件
    导致“目标目录存在但内容不全”。仅补缺失文件，避免覆盖应用新写入/正在查看的文件。
    返回 (ok, copied)。
    """
    copied = 0
    copied_bytes = 0
    try:
        os.makedirs(target, exist_ok=True)
        for dp, dns, fns in os.walk(back, followlinks=False):
            rel_dir = os.path.relpath(dp, back)
            outp = target if rel_dir == "." else os.path.join(target, rel_dir)
            os.makedirs(outp, exist_ok=True)
            for fn in fns:
                if copied >= limit:
                    _record_vb_paths(back, target, copied_bytes, "tier:social_merge")
                    return True, copied
                if fn in (".TemporaryItems", ".Trashes"):
                    continue
                s = os.path.join(dp, fn)
                d = os.path.join(outp, fn)
                if os.path.lexists(d):
                    continue
                try:
                    if os.path.islink(s):
                        os.symlink(os.readlink(s), d)
                    else:
                        shutil.copy2(s, d)
                    copied += 1
                    try:
                        copied_bytes += os.lstat(s).st_size
                    except OSError:
                        pass
                except OSError:
                    continue
        _record_vb_paths(back, target, copied_bytes, "tier:social_merge")
        return True, copied
    except OSError as e:
        log_line("merge missing %s -> %s failed: %r" % (back, target, e))
        return False, copied


def _is_social_vram_link(src, rel, vroot=None):
    vroot = (vroot or social_vram_root()).rstrip("/")
    try:
        if not os.path.islink(src):
            return False
        link = os.readlink(src).replace("\\", "/")
        return link.startswith(vroot + "/") and link.endswith("/" + rel)
    except OSError:
        return False


def _social_copy_to(target, src, reuse=False):
    """复制到临时位后原子落位；任何失败都清理临时位，不动原路径。

    reuse=True 时若目标已存在且有数据（上次中断已复制完成），直接复用，
    避免重复复制与重复清理，实现中断后可幂等收敛。
    """
    global _COPY_LAST_ERROR
    _COPY_LAST_ERROR = ""
    if reuse and os.path.isdir(target) and not os.path.islink(target) and _target_has_data(target):
        return True
    tmp = target + ".tier_tmp"
    _remove_tree(tmp, rounds=12)
    if os.path.isdir(tmp):
        # 单轮删除上限未清完：换干净临时位，避免旧残留污染目标
        for n in range(1, 6):
            cand = target + ".tier_tmp.%d" % n
            _remove_tree(cand, rounds=12)
            if not os.path.exists(cand):
                tmp = cand
                break
        else:
            _COPY_LAST_ERROR = ("临时位清理失败 | tmp=%s" % _tail80(tmp))[:400]
            log_line(_COPY_LAST_ERROR)
            return False
    if not _copy_contents(src, tmp):
        _remove_tree(tmp)
        return False
    if os.path.lexists(target):
        _remove_tree(target, rounds=12)
        if os.path.lexists(target):
            _COPY_LAST_ERROR = ("目标清理失败 | target=%s" % _tail80(target))[:400]
            log_line(_COPY_LAST_ERROR)
            return False
    try:
        os.rename(tmp, target)
    except OSError as e:
        _set_copy_error(e, tmp, target)
        log_line(_COPY_LAST_ERROR)
        if not _copy_contents(tmp, target):
            _remove_tree(tmp)
            return False
        _remove_tree(tmp)
    return True


MEDIA_MOVE_IDLE_SEC = float(os.environ.get("WB_VRAM_MEDIA_IDLE_SEC", "15"))
MEDIA_CLEANUP_GRACE_SEC = float(os.environ.get("WB_VRAM_MEDIA_CLEANUP_GRACE", "45"))


def _media_cleanup_path():
    return os.environ.get("WB_VRAM_MEDIA_CLEANUP") or os.path.join(
        ram_home(), "logs", "vram_media_cleanup.json")


def _load_media_cleanup():
    d = _load_json(_media_cleanup_path(), {})
    return d if isinstance(d, dict) else {}


def _save_media_cleanup(d):
    try:
        _atomic_write(_media_cleanup_path(), d)
    except Exception:
        pass


def _lsof_open_paths():
    """一次性 lsof 路径快照（共享 TTL 缓存，跨调用/多守护复用）；失败返回 None（调用方保守视为忙）。"""
    try:
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".ram_lsof.py")
        st = os.stat(p)
        sig = (st.st_mtime_ns, st.st_size)
        ent = globals().get("_LSOF_MOD_CACHE")
        if ent is not None and ent[0] == sig:
            lf = ent[1]
        else:
            spec = importlib.util.spec_from_file_location("wb_tier_lsof", p)
            lf = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(lf)
            globals()["_LSOF_MOD_CACHE"] = (sig, lf)
        return lf.paths()
    except Exception:
        pass
    try:
        r = subprocess.run(["/usr/sbin/lsof", "-n", "-P", "-F", "pn"],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15)
    except Exception:
        return None
    if r.returncode not in (0, 1):
        return None
    out = set()
    for line in (r.stdout or b"").decode("utf-8", "ignore").splitlines():
        if line.startswith("n/"):
            out.add(line[1:])
    return out


def _has_open_refs(path, refs):
    if refs is None:
        return True
    p = os.path.abspath(path)
    try:
        rp = os.path.realpath(p)
    except OSError:
        rp = p
    for base in {p, rp}:
        for op in refs:
            if op == base or op.startswith(base + os.sep):
                return True
    return False


def _dir_recent_mtime(path, max_dirs=200):
    """取目录及浅层子目录最近修改时间：新文件/改名会更新所属目录 mtime。"""
    latest = 0.0
    try:
        latest = os.stat(path).st_mtime
    except OSError:
        return time.time()
    n = 0
    for dp, dn, _fn in os.walk(path, followlinks=False):
        depth = 0 if dp == path else dp[len(path):].count(os.sep)
        if depth >= 2:
            dn[:] = []
        for name in dn:
            q = os.path.join(dp, name)
            try:
                if os.path.islink(q):
                    continue
                latest = max(latest, os.stat(q).st_mtime)
            except OSError:
                pass
            n += 1
            if n >= max_dirs:
                return latest
    return latest


def _media_idle_ok(src, cur, refs, now, idle_sec=None):
    """媒体目录迁移安全门禁：无打开句柄 + 近期无写入/改名。"""
    idle = MEDIA_MOVE_IDLE_SEC if idle_sec is None else float(idle_sec)
    if refs is None:
        return False, "lsof_unavailable"
    for p in (src, cur):
        if p and _has_open_refs(p, refs):
            return False, "open_refs"
    if cur and os.path.isdir(cur):
        age = now - _dir_recent_mtime(cur)
        if age < idle:
            return False, "recent_write(%.1fs)" % age
    return True, "ok"


def _remove_media_pending(refs, now, actions, errors):
    """清理已迁出但仍留在 RAM 盘/备份里的旧媒体目录（延迟 + 无句柄后再删）。"""
    st = _load_media_cleanup()
    if not st:
        return
    changed = False
    for path, rec in list(st.items()):
        if not isinstance(rec, dict):
            st.pop(path, None)
            changed = True
            continue
        if not os.path.lexists(path):
            st.pop(path, None)
            changed = True
            continue
        ts = float(rec.get("ts") or 0)
        grace = float(rec.get("grace") or MEDIA_CLEANUP_GRACE_SEC)
        if now - ts < grace:
            continue
        if os.path.islink(path) or _has_open_refs(path, refs):
            continue
        try:
            _remove_tree(path, rounds=8)
        except Exception as e:
            errors.append(("media_ram_cleanup", "%s: %r" % (path, e)))
            continue
        if not os.path.lexists(path):
            st.pop(path, None)
            changed = True
            actions.append(("media_ram_cleanup", os.path.basename(path), "ok"))
    if changed:
        _save_media_cleanup(st)


def _ensure_media_backing(m, root, rel, cur):
    """切换到显存前确保物理 backing 完整（查看/下载兜底），失败则不切换。"""
    try:
        back = m.backing_of(root, rel)
    except Exception:
        return False
    try:
        need = _dir_size(cur, limit=4 << 30)
        have = _dir_size(back, limit=4 << 30) if os.path.isdir(back) else 0
    except Exception:
        need, have = 1, 0
    if have + 1048576 >= need and os.path.isdir(back):
        return True
    try:
        os.makedirs(back, exist_ok=True)
        r = subprocess.run(["/usr/bin/rsync", "-a", os.path.join(cur, ""), os.path.join(back, "")],
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=180)
        return r.returncode == 0
    except Exception:
        return False


def social_candidate_entries(m=None, running_map=None, allow_running_cache=True,
                             include_running_media=False):
    """逐身份逐目标枚举社交 cache/log 与图片候选（不硬编码路径）。

    运行中身份默认只允许 cache/log（可重建、用完即删）；media（聊天图片/视频）
    仅在应用退出后迁移，避免收发图片写句柄与显存易失造成不一致。
    include_running_media=True 时纳入运行中 media，但 social_enforce 会逐目录做
    「无活跃句柄 + 静默」安全门禁后才迁移，活跃看/下载中的目录一律跳过。
    """
    m = m or _tier_social_mod()
    roots = m.roots()
    run = running_map if running_map is not None else m.identity_running_map(roots)
    out = []
    for r in roots:
        rkey = r["key"]
        running = bool(run.get(rkey))
        for rel, kind in m.plan_targets(r, include_disabled=False):
            if kind not in ("cache", "log", "media"):
                continue
            if _is_browser_kernel_cache(rel):
                continue  # 浏览器内核缓存归内存盘 .ram_browser_cache 统一管理，不进显存
            if not _social_safe(rel):
                continue
            if running and kind == "media" and allow_running_cache and not include_running_media:
                continue
            src = os.path.join(r["data_root"], rel)
            linked = m.is_linked(src, rel)
            if not linked and not os.path.isdir(src):
                continue
            out.append({"key": social_key(rkey, rel), "category": "社交%s" % kind,
                        "path": src, "auto": True, "social": True,
                        "rkey": rkey, "rel": rel, "kind": kind,
                        "linked": linked, "running": running, "root": r})
    return out


def _quick_file_count(path, limit):
    """只读快速计数（达到 limit 即停），用于单轮批量迁移文件额度控制。"""
    n = 0
    for _dp, _dns, fns in os.walk(path, followlinks=False):
        n += len(fns)
        if n >= limit:
            return n
    return n


def _tick_copy_quota(src, size, tick_mib, tick_files):
    """单轮迁移额度判定；返回 (是否允许, 拒绝原因, 文件数)。"""
    if tick_mib + size > SOCIAL_TICK_MAX_MIB:
        return False, "单轮迁移字节上限 %.0f MiB" % SOCIAL_TICK_MAX_MIB, 0
    if tick_files >= SOCIAL_TICK_MAX_FILES:
        return False, "单轮迁移文件上限 %d" % SOCIAL_TICK_MAX_FILES, 0
    n = _quick_file_count(src, SOCIAL_TICK_MAX_FILES - tick_files + 1) if size > 0 else 0
    if tick_files + n > SOCIAL_TICK_MAX_FILES:
        return False, "单轮迁移文件上限 %d" % SOCIAL_TICK_MAX_FILES, n
    return True, "", n


def reclaim_vram_orphans(now=None, dry_run=False, ttl_sec=ORPHAN_TTL_SEC):
    """回收显存 `_tier` 下的 `.tier_tmp` 残留与状态已回退的孤儿目录。

    `_migrate_real_to` / `_shift_tier` 异常中断会留下 `.tier_tmp`；
    条目回退物理盘或超上限被跳过时旧显存目标可能未回收。二者合计可达数百 MiB，
    直接挤占社交缓存与冷构建空间，迫使其落回物理盘。
    仅删除「无任何软链引用 + 无活跃状态登记 + 超过 TTL」的目录，分批清理避免系统删除闸门。
    返回 [(name, reason, size_mib), ...]。
    """
    now = time.time() if now is None else now
    troot = os.path.realpath(os.path.join(vram_mnt(), VRAM_DIR))
    if not os.path.isdir(troot):
        return []
    entries = (_load_state().get("entries") or {})
    protected = set()
    # 受管软链当前 realpath 必须保留
    for key, e in entries.items():
        if not isinstance(e, dict):
            continue
        src = e.get("path") or ""
        if src and os.path.islink(src):
            try:
                rp = os.path.realpath(src)
            except OSError:
                continue
            if rp.startswith(troot + os.sep):
                protected.add(rp)
    # 社交直放映射若指向 _tier 也不得删除
    smap = _load_json(social_map_path(), {})
    if isinstance(smap, dict):
        for rec in smap.values():
            tgt = rec.get("target") if isinstance(rec, dict) else ""
            if isinstance(tgt, str) and os.path.realpath(tgt).startswith(troot + os.sep):
                protected.add(os.path.realpath(tgt))
    out = []
    try:
        names = sorted(os.listdir(troot))
    except OSError:
        return []
    for name in names:
        p = os.path.join(troot, name)
        if not os.path.isdir(p) or os.path.islink(p):
            continue
        rp = os.path.realpath(p)
        if rp in protected:
            continue
        try:
            st = os.stat(p)
        except OSError:
            continue
        age = now - float(st.st_mtime)
        if age < ttl_sec:
            continue
        is_tmp = name.endswith(".tier_tmp")
        rec = entries.get(name) if not is_tmp else None
        if not is_tmp and not (isinstance(rec, dict) and rec.get("tier") in ("disk", "ram")):
            continue  # 未登记目录不盲删：避免状态缺失时误删活跃显存数据
        reason = "orphan_tmp" if is_tmp else ("state_%s" % rec.get("tier"))
        size_mib = _dir_size(p) / 1048576.0
        if dry_run:
            out.append((name, reason + "_dry_run", round(size_mib, 3)))
            continue
        _remove_tree(p, rounds=25)
        if not os.path.lexists(p):
            out.append((name, reason, round(size_mib, 3)))
        else:
            out.append((name, reason + "_retry_later", 0.0))
    return out


def repair_dangling_vram_links(home=None, now=None, dry_run=False, force=False):
    """自愈指向显存 `_importance` / `_social` 但目标已丢失的悬空软链（不依赖 smap 记录）。

    显存服务重启/配额回缩后，未登记在 social_vram_map 的旧软链会悬空；
    浏览器安全校验、崩溃上报等目录一旦悬空会让下载永久停留在「下载中」，
    微信朋友圈 `cache/YYYY-MM/Sns` 深路径悬空会令图片加载失败。
    存在 `.wb_direct_bak` 时无损回滚，否则重建空真实目录。
    """
    now = time.time() if now is None else now
    if not force and now - _LAST_DANGLING_REPAIR[0] < DANGLING_REPAIR_TTL_SEC:
        return []
    _LAST_DANGLING_REPAIR[0] = now
    home = os.path.abspath(os.path.expanduser(home or os.environ.get("WB_SOCIAL_HOME") or "~"))
    vroot = os.path.abspath(social_vram_root())
    vgen = os.path.join(vroot, GENERAL_DIR) + os.sep
    vsoc = vroot + os.sep
    roots = (os.path.join(home, "Library", "Application Support"),
             os.path.join(home, "Library", "Containers"))
    smap = _load_json(social_map_path(), {})
    repaired = []
    for root in roots:
        if not os.path.isdir(root):
            continue
        for parent, dirs, files in os.walk(root, followlinks=False):
            if parent[len(root):].count(os.sep) > DANGLING_SCAN_DEPTH:
                dirs[:] = []
                continue
            for name in list(dirs) + list(files):
                p = os.path.join(parent, name)
                if not os.path.islink(p) or os.path.exists(p):
                    continue
                try:
                    tgt = os.readlink(p)
                except OSError:
                    continue
                if not os.path.isabs(tgt):
                    tgt = os.path.normpath(os.path.join(parent, tgt))
                if not (tgt.startswith(vgen) or tgt.startswith(vsoc)):
                    continue
                if dry_run:
                    repaired.append((p, "dry_run"))
                    continue
                rec = smap.get(p) if isinstance(smap, dict) else None
                bak = p + ".wb_direct_bak"
                if not os.path.isdir(bak) and isinstance(rec, dict):
                    cand = rec.get("bak")
                    if isinstance(cand, str) and cand and os.path.isdir(cand):
                        bak = cand
                try:
                    os.unlink(p)
                    if os.path.isdir(bak):
                        os.rename(bak, p)
                        repaired.append((p, "restore_bak"))
                    else:
                        os.makedirs(p, exist_ok=True)
                        repaired.append((p, "recreate_empty"))
                except OSError as e:
                    repaired.append((p, "error:%r" % (e,)))
    return repaired


def social_enforce(now=None, dry_run=False, active=None, actions=None,
                   errors=None, skipped=None):
    """把 QQ/微信可重建 cache/log 与冷图片迁至显存卷，减少 .wx_ramdisk 对真实 RAM 的预占。

    规则：
      - 仅改链未运行身份的 media；运行中身份只允许 cache/log；
      - 首次从真实物理目录迁入时先复制一份 backing，显存易失/卸载后由 social 自愈恢复；
      - 显存不可用、容量不足或改链失败均安全跳过，原路径始终可用；
      - 向 vramfs_demand.json 上报待迁入总需求，驱动守护自动扩容配额（避免 used=0 死锁）。
    """
    now = time.time() if now is None else now
    actions = actions if actions is not None else []
    errors = errors if errors is not None else []
    skipped = skipped if skipped is not None else []
    # ONLY_CUSTOM=1 为常规/契约测试隔离模式，绝不触碰真实微信/QQ 容器；
    # WB_VRAM_TIER_SOCIAL=0 可显式关闭社交入显存。
    if (not _env_flag("WB_VRAM_TIER_SOCIAL", True)
            or os.environ.get("WB_VRAM_TIER_ONLY_CUSTOM") == "1"):
        return {"candidates": 0, "placed": 0, "demand_mib": 0.0,
                "actions": actions, "errors": errors, "skipped": skipped}
    try:
        repairs = repair_dangling_vram_links(now=now)
        if repairs:
            actions.append(("dangling_vram_link", "repaired", len(repairs)))
    except Exception as e:
        errors.append(("dangling_vram_link", repr(e)))
    if active is None:
        active, _ = vram_active(now)
    m = _tier_social_mod_cached()
    run = m.identity_running_map(m.roots())
    smap = _load_json(social_map_path(), {})
    if not isinstance(smap, dict):
        smap = {}
    try:
        _reconcile_direct_smap(smap, now, actions, errors, dry_run=dry_run)
    except Exception as e:
        errors.append(("direct_smap_reconcile", repr(e)))
    vroot = social_vram_root()
    st = _status_cached(now) or {}
    try:
        quota = float(st.get("quota_mib") or 0.0)
        used = float(st.get("used_mib") or 0.0)
    except (TypeError, ValueError):
        quota, used = 0.0, 0.0
    pause_intake = _unified_pause_vram_intake()
    fast_mode = (not active) or pause_intake
    if fast_mode:
        # 显存不可用或水位线暂停迁入：跳过全盘候选发现（社交目录 walk + 重要性评分，
        # 在 16GB/swap 压力下每 60s 消耗数秒 CPU 并触发大量元数据读），
        # 只对已登记的显存链做轻量自愈（目标丢失重建/回退 backing）。
        roots_by_key = {}
        try:
            roots_by_key = {rr["key"]: rr for rr in m.roots()}
        except Exception:
            roots_by_key = {}
        cands = []
        for src, rec in smap.items():
            if not isinstance(rec, dict) or not os.path.islink(src):
                continue
            if _is_browser_kernel_cache(src):
                continue
            tgt = rec.get("target") or ""
            if not tgt or not (tgt == vroot or tgt.startswith(vroot.rstrip("/") + os.sep)):
                continue
            rkey = rec.get("rkey") or ""
            cands.append({
                "key": social_key(rkey, rec.get("rel") or "") if rkey else os.path.basename(src),
                "category": "社交显存", "path": src, "auto": True, "social": True,
                "rkey": rkey, "rel": rec.get("rel") or "",
                "kind": rec.get("kind") or "cache", "linked": True,
                "running": bool(run.get(rkey)), "root": roots_by_key.get(rkey),
                "direct": bool(rec.get("direct")), "target": tgt,
                "hot_safe": bool(rec.get("hot")),
                "importance": int(rec.get("importance") or 0),
            })
    else:
        cands = social_candidate_entries(m, run, include_running_media=True)
        seen_src = set()
        try:
            direct = _social_direct_entries(m, run, now)
            cands = list(cands) + direct
            seen_src.update(os.path.abspath(e["path"]) for e in direct)
        except Exception as e:
            errors.append(("social_direct", repr(e)))
        try:
            cands = list(cands) + _general_direct_entries(m, run, now, seen_src)
        except Exception as e:
            errors.append(("general_direct", repr(e)))
    left = 0.0 if pause_intake else max(0.0, vram_free_mib())
    cap = max(0.0, vram_cap_mib())
    pending = 0.0        # 尚未入显存的候选体积（需额外配额）
    placed = 0
    tick_mib = 0.0       # 单轮迁移字节额度，避免长时占用 NFS 全局锁
    tick_files = 0       # 单轮迁移文件额度
    _refs_cache = {"v": None, "loaded": False}

    def _refs():
        if not _refs_cache["loaded"]:
            _refs_cache["v"] = _lsof_open_paths()
            _refs_cache["loaded"] = True
        return _refs_cache["v"]

    # 先清理已迁走且过了宽限期、无进程句柄的旧 RAM 媒体副本（失败不影响主流程）
    try:
        _remove_media_pending(_refs(), now, actions, errors)
    except Exception as e:
        errors.append(("media_ram_cleanup", repr(e)))
    try:
        evicted_direct = _load_direct_evicted()
    except Exception:
        evicted_direct = {}
    for ent in cands:
        src, rkey, rel, kind = ent["path"], ent["rkey"], ent["rel"], ent["kind"]
        key = ent["key"]
        if ent.get("direct"):
            target = ent.get("target") or os.path.abspath(os.path.join(vroot, rkey, DIRECT_DIR, key))
            rec = smap.get(src)
            if os.path.islink(src) and os.path.realpath(src) == os.path.realpath(target):
                size = float(rec.get("size_mib") or 0.0) if isinstance(rec, dict) else 0.0
                if not dry_run and not os.path.isdir(target):
                    # 显存服务重建/卸载：目标易失 → 重建空目录（应用按需重下），不可用时退回空真实目录
                    try:
                        if active:
                            os.makedirs(target, exist_ok=True)
                            actions.append((key, "vram_rebuild_empty", "ok"))
                        else:
                            os.unlink(src)
                            os.makedirs(src, exist_ok=True)
                            smap.pop(src, None)
                            actions.append((key, "vram->disk_empty", "ok"))
                    except OSError as e:
                        errors.append((key, "显存直放自愈失败: %r" % (e,)))
                elif isinstance(rec, dict):
                    rec["size_mib"] = round(size, 2)
                smap[src] = {"target": target, "rkey": rkey, "rel": rel, "kind": kind,
                             "size_mib": round(size, 2), "direct": True,
                             "hot": bool(ent.get("hot_safe")),
                             "importance": int(ent.get("importance") or 0),
                             "bak": str(rec.get("bak") or "") if isinstance(rec, dict) else ""}
                placed += 1
                continue
            if not os.path.isdir(src) or os.path.islink(src):
                continue
            if _direct_recently_evicted(evicted_direct, src, ent.get("newest")):
                skipped.append({"key": key, "path": src, "category": ent["category"],
                                "size_mib": 0.0,
                                "reason": "冷目录已迁回物理盘，等待新写入再直放"})
                continue
            if fast_mode:
                continue  # 暂停迁入/显存不可用：不做新放置
            if isinstance(rec, dict) and rec.get("target") == target and os.path.isdir(target) \
                    and _target_has_data(target) and float(rec.get("size_mib") or 0.0) > 0.0:
                size = float(rec.get("size_mib") or 0.0)
            else:
                size = _dir_size(src, limit=4 << 30) / 1048576.0
            if not active:
                continue
            pending += size
            if cap > 0 and size > cap:
                skipped.append({"key": key, "path": src, "category": ent["category"],
                                "size_mib": round(size, 2),
                                "reason": "体积超过显存卷上限 %.0f MiB" % cap})
                continue
            if size > left and (placed > 0 or ent.get("general")):
                skipped.append({"key": key, "path": src, "category": ent["category"],
                                "size_mib": round(size, 2),
                                "reason": "本次显存余量 %.1f MiB 不足，待需求驱动扩容" % left})
                continue
            ok_tick, why_tick, nfiles = _tick_copy_quota(src, size, tick_mib, tick_files)
            if not ok_tick:
                skipped.append({"key": key, "path": src, "category": ent["category"],
                                "size_mib": round(size, 2), "reason": why_tick})
                continue
            if dry_run:
                actions.append((key, "disk->vram(direct)", "plan"))
                continue
            if not _social_copy_to(target, src, reuse=True):
                errors.append((key, "复制到显存失败 %s" % _last_copy_error()))
                continue
            _record_vb_paths(src, target, _dir_size(target), "social:direct_in")
            bak = _fresh_backup(src + ".wb_direct_bak")
            if not bak:
                errors.append((key, "改链失败: 备份位不可用"))
                continue
            tmp = src + ".wb_direct_tmp"
            try:
                if os.path.lexists(tmp):
                    os.unlink(tmp)
                os.rename(src, bak)
                os.symlink(target, tmp)
                os.replace(tmp, src)
                # 保留回滚备份，避免一次性批量删除触发系统安全闸门；
                # 后续由用户确认或低频分批清理。
            except OSError as e:
                if os.path.lexists(tmp):
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                if not os.path.lexists(src) and os.path.isdir(bak):
                    try:
                        os.rename(bak, src)
                    except OSError:
                        pass
                _remove_tree(target, rounds=12)
                errors.append((key, "改链失败: %r" % (e,)))
                continue
            size = _dir_size(target, limit=4 << 30) / 1048576.0 if size <= 0 else size
            left = max(0.0, left - size)  # 预算随实际落位扣减，避免连续迁入导致 ENOSPC
            smap[src] = {"target": target, "rkey": rkey, "rel": rel, "kind": kind,
                         "size_mib": round(size, 2), "direct": True,
                         "hot": bool(ent.get("hot_safe")),
                         "importance": int(ent.get("importance") or 0),
                         "bak": bak if os.path.isdir(bak) else ""}
            placed += 1
            tick_mib += size
            tick_files += nfiles
            left = max(0.0, left - size)
            actions.append((key, "disk->vram(direct)", "ok"))
            continue
        target = os.path.abspath(os.path.join(vroot, rkey, rel))
        # O2 体积缓存：已登记 smap 且目标目录存在且目录非空且登记体积>0 → 信任登记体积。
        # 显存易失由 backing 恢复保障（目标消失→回退重测/恢复），不掩盖数据丢失。
        # 例外：目标目录为空（从未写入/数据全丢）或登记体积为 0 → 重测，避免新数据漏计。
        rec = smap.get(src)
        if (isinstance(rec, dict) and rec.get("target") == target
                and os.path.isdir(target) and _target_has_data(target)
                and float(rec.get("size_mib") or 0.0) > 0.0):
            size = float(rec.get("size_mib") or 0.0)
        else:
            size = _dir_size(src, limit=4 << 30) / 1048576.0
        if _is_social_vram_link(src, rel, vroot):
            if isinstance(rec, dict):
                rec["size_mib"] = round(size, 2)
            smap[src] = {"target": target, "rkey": rkey, "rel": rel, "kind": kind,
                         "size_mib": round(size, 2)}
            placed += 1
            # 显存卷服务重建后数据易失：目标缺失/为空/内容少于 backing 时从 backing 补齐，
            # 补不了再改链回 backing，保证 0 悬空、聊天图片视频始终可看可下载
            if not dry_run and ent.get("root") is not None:
                back = m.backing_of(ent["root"], rel)
                back_has = os.path.isdir(back) and _target_has_data(back)
                t_missing = not os.path.isdir(target)
                t_empty = (not t_missing) and (not _target_has_data(target))
                count_short = False
                if back_has and not t_missing and not t_empty:
                    try:
                        count_short = _quick_file_count(target, 5001) < _quick_file_count(back, 5001)
                    except OSError:
                        count_short = False
                need_recover = t_missing or t_empty or count_short
                # 目标缺失：所有类型从 backing 补；目标存在但内容不全（空/少文件）：仅 media
                # （聊天图片/视频，丢了影响用户查看/下载）从 backing 补齐；cache/log 可再生，
                # 保持原逻辑（重测体积、由应用重建），避免把旧缓存快照重新写回显存。
                want_recover = t_missing or (kind == "media" and (t_empty or count_short))
                if want_recover and active and back_has:
                    try:
                        ok_rec, n_rec = _merge_missing_from_backup(back, target)
                    except Exception:
                        ok_rec, n_rec = False, 0
                    if ok_rec and os.path.isdir(target):
                        actions.append((key, "vram_recover", "ok(+%d)" % n_rec))
                        sz = _dir_size(target, limit=4 << 30) / 1048576.0
                        if isinstance(rec, dict):
                            rec["size_mib"] = round(sz, 2)
                        smap[src]["size_mib"] = round(sz, 2)
                        need_recover = False
                # 仅在确有数据丢失风险时改链回 backing：目标缺失，或 media 有 backing 数据但显存
                # 目标补不齐（merge 失败）。目标只是空目录且 backing 也为空时保持显存链，避免无谓抖动。
                if (need_recover and want_recover
                        and (t_missing or t_empty or active) and (t_missing or back_has)):
                    try:
                        os.makedirs(back, exist_ok=True)
                        tmp = src + ".wb_tier_tmp"
                        if os.path.lexists(tmp):
                            os.unlink(tmp)
                        os.symlink(os.path.relpath(back, os.path.dirname(src)), tmp)
                        os.replace(tmp, src)
                        actions.append((key, "vram->backing", "ok"))
                    except OSError as e:
                        errors.append((key, "显存悬空自愈失败: %r" % (e,)))
            continue
        if fast_mode or not active:
            continue
        running_media = (kind == "media" and bool(ent.get("running")))
        if running_media:
            cur_probe = os.path.realpath(src) if os.path.islink(src) else src
            safe_ok, why_safe = _media_idle_ok(src, cur_probe, _refs(), now)
            if not safe_ok:
                skipped.append({"key": key, "path": src, "category": ent["category"],
                                "size_mib": round(size, 2),
                                "reason": "媒体正在使用/写入(%s)，保持原位" % why_safe})
                continue
        pending += size  # 待迁入体积：与已迁 used 相加得到显存卷目标总容量
        if cap > 0 and size > cap:
            skipped.append({"key": key, "path": src, "category": ent["category"],
                            "size_mib": round(size, 2),
                            "reason": "体积超过显存卷上限 %.0f MiB" % cap})
            continue
        if size > left and placed > 0:
            skipped.append({"key": key, "path": src, "category": ent["category"],
                            "size_mib": round(size, 2),
                            "reason": "本次显存余量 %.1f MiB 不足，待需求驱动扩容" % left})
            continue
        cur_probe = os.path.realpath(src) if os.path.islink(src) else src
        probe = cur_probe if os.path.isdir(cur_probe) else src
        ok_tick, why_tick, nfiles = _tick_copy_quota(probe, size, tick_mib, tick_files)
        if not ok_tick and kind == "media" and tick_files == 0 and tick_mib == 0:
            # 单个聊天媒体目录（数百~两千张小图）是原子迁入单位：首项允许超单轮额度，
            # 但仍限制单目录文件数上限避免一次拖死 NFS；后续目录按正常单轮配额。
            n_all = _quick_file_count(probe, 5001)
            if n_all <= 5000:
                ok_tick, why_tick, nfiles = True, "", n_all
        if not ok_tick:
            skipped.append({"key": key, "path": src, "category": ent["category"],
                            "size_mib": round(size, 2), "reason": why_tick})
            continue
        if dry_run:
            actions.append((key, "wx_ramdisk->vram", "plan"))
            continue
        was_linked = m.is_linked(src, rel)
        # 真实物理目录首次纳管：保留 backing 副本，显存易失后 social 可从 backing 恢复
        if not was_linked and os.path.isdir(src):
            back = m.backing_of(ent["root"], rel)
            if not os.path.isdir(back):
                if not _social_copy_to(back, src):
                    errors.append((key, "物理 backing 备份失败"))
                    continue
        cur = m.ram_of(ent["root"], rel) if was_linked else src
        if not os.path.isdir(cur):
            continue
        # 运行中媒体：保证物理 backing 完整（查看/下载/显存抖动兜底）后再复制
        if running_media:
            if not _ensure_media_backing(m, ent["root"], rel, cur):
                errors.append((key, "媒体物理备份不完整，跳过迁移"))
                continue
        if not _social_copy_to(target, cur):
            errors.append((key, "复制到显存失败 %s" % _last_copy_error()))
            continue
        _record_vb_paths(cur, target, _dir_size(target), "social:in")
        # 复制期间应用可能新写入/打开媒体：再次检查，失败回滚新目标（保留原目录）
        if running_media:
            refs_now = _lsof_open_paths()
            safe2, why2 = _media_idle_ok(src, cur, refs_now, time.time())
            if not safe2:
                _remove_tree(target, rounds=12)
                skipped.append({"key": key, "path": src, "category": ent["category"],
                                "size_mib": round(size, 2),
                                "reason": "复制期间媒体被使用/写入(%s)，已回滚保持原位" % why2})
                continue
            _refs_cache["v"] = refs_now
            _refs_cache["loaded"] = True
        backup = None
        old_ram_dir = cur if (was_linked and os.path.isdir(cur) and os.path.realpath(cur) != os.path.realpath(target)) else None
        try:
            # 真实目录不能 os.replace(symlink, dir)：先备份 rename，失败可回滚
            if os.path.isdir(src) and not os.path.islink(src):
                bak = _fresh_backup(src + ".wb_tier_bak")
                if not bak:
                    errors.append((key, "改链失败: 备份位不可用"))
                    continue
                os.rename(src, bak)
                backup = bak
            tmp = src + ".wb_tier_tmp"
            if os.path.lexists(tmp):
                os.unlink(tmp)
            os.symlink(target, tmp)
            os.replace(tmp, src)
            if backup:
                if running_media:
                    # 运行中媒体：旧物理目录延迟清理，避免窗口期仍有打开句柄
                    mc = _load_media_cleanup()
                    mc[backup] = {"ts": time.time(), "src": src, "kind": "media_bak"}
                    _save_media_cleanup(mc)
                else:
                    _remove_tree(backup, rounds=12)
                    if os.path.lexists(backup):
                        # 分批删除未清空（目录文件多/个别被占用）：入队后续轮次继续，
                        # 避免残留 .wb_tier_bak 永久占用空间
                        mc = _load_media_cleanup()
                        mc[backup] = {"ts": time.time(), "src": src, "kind": "media_bak"}
                        _save_media_cleanup(mc)
                backup = None
        except OSError as e:
            if backup and not os.path.lexists(src):
                try:
                    os.rename(backup, src)
                except OSError:
                    pass
            errors.append((key, "改链失败: %r" % (e,)))
            _remove_tree(target)
            continue
        # 运行中媒体：旧 .wx_ramdisk 副本延迟清理（先保证查看/下载不中断，随后自动释放 RAM）
        if old_ram_dir and running_media:
            mc = _load_media_cleanup()
            mc[old_ram_dir] = {"ts": time.time(), "src": src, "kind": "media_ram"}
            _save_media_cleanup(mc)
        elif old_ram_dir:
            try:
                _remove_tree(old_ram_dir, rounds=12)
            except Exception:
                pass
            if os.path.lexists(old_ram_dir):
                # 旧 .wx_ramdisk 副本文件多（数百~两千）分批删未完：入队后续轮次继续清理
                try:
                    mc = _load_media_cleanup()
                    mc[old_ram_dir] = {"ts": time.time(), "src": src, "kind": "media_ram"}
                    _save_media_cleanup(mc)
                except Exception:
                    pass
        smap[src] = {"target": target, "rkey": rkey, "rel": rel, "kind": kind,
                     "size_mib": round(size, 2)}
        placed += 1
        tick_mib += size
        tick_files += nfiles
        left = max(0.0, left - size)
        actions.append((key, "wx_ramdisk->vram" if was_linked else "disk->vram", "ok"))
    # demand_mib 语义 = 显存卷目标总容量 = 已迁占用 used + 尚未迁入的候选体积 pending。
    # 旧口径 total_demand - used 会把已迁占用扣掉：已迁满后 demand 归零，大体积未迁候选
    # （如 40MiB 聊天图片）永远等不到需求驱动扩容，形成死锁。
    # demand = used + pending：status.used_mib 已包含直放显存卷内的全部文件，
    # 不再叠加 smap 中的 direct 体积，避免「配额涨→used 涨→demand 涨」正反馈。
    demand = used if pause_intake else max(used, used + pending)
    if not dry_run:
        try:
            _evict_cold_direct(smap, now, _refs, dry_run, actions, errors)
        except Exception as e:
            errors.append(("direct_cold_evict", repr(e)))
        try:
            cl = cleanup_direct_caches(smap, now)
            if cl.get("deleted"):
                actions.append(("direct_cache_ttl", "cleanup", "deleted=%d freed=%.1fMiB" % (
                    cl["deleted"], cl.get("freed_mib", 0.0))))
        except Exception as e:
            errors.append(("direct_cleanup", repr(e)))
        _atomic_write(social_map_path(), smap)
        _atomic_write(social_demand_path(),
                      {"demand_mib": round(demand, 1), "ts": now,
                       "candidates": len(cands), "placed": placed,
                       "pending_mib": round(pending, 1)})
    return {"candidates": len(cands), "placed": placed,
            "demand_mib": round(demand, 1), "actions": actions,
            "errors": errors, "skipped": skipped}


def enforce(now=None, dry_run=False, max_items=64, refresh_discover=False):
    """执行一次显存优先放置/回退/LRU + 学习/平衡。永不抛出：失败仅记录并保证原路径可用。"""
    now = time.time() if now is None else now
    st = _load_state()
    entries = st["entries"]
    active, active_reason = vram_active(now)
    ram_ok = _real_mounted(ram_mnt())
    actions = []
    errors = []
    skipped = []
    learn = _load_learn()
    backup_cleanup = {"removed": [], "recovered": [], "pruned_entries": []}
    try:
        backup_cleanup = cleanup_tier_backups(st, dry_run=dry_run)
    except Exception as e:
        errors.append(("backup_cleanup", repr(e)))

    # 0) 先回收显存孤儿/临时残留，让后续社交与冷构建使用真实可用空间
    try:
        for name, why, mib in reclaim_vram_orphans(now=now, dry_run=dry_run):
            actions.append(("vram_orphan", name, "%s:%.1fMiB" % (why, mib)))
        _STATUS_CACHE["ts"] = 0.0
    except Exception as e:
        errors.append(("vram_orphan", repr(e)))

    # 预算：显存可写余量、内存盘回退预算（物理内存 15% ∩ 内存盘余量）
    vram_left = 0.0 if _unified_pause_vram_intake() else vram_free_mib()
    ram_budget = ram_budget_mib(now)
    ram_used = sum(float(e.get("bytes") or 0) for e in entries.values()
                   if isinstance(e, dict) and e.get("tier") == "ram") / 1048576.0
    ram_room = max(0.0, ram_budget - ram_used)
    pressure = ram_pressure(now)
    # 热构建回退内存盘独立预算：显存放不下时适度用内存，受物理内存比例/上限/swap 门控
    build_ram_used = sum(
        float(e.get("bytes") or 0) / 1048576.0 for e in entries.values()
        if isinstance(e, dict) and e.get("tier") == "ram"
        and ("构建" in str(e.get("category") or "") or e.get("auto")))
    build_ram_budget = build_ram_budget_mib(now)
    build_ram_room = max(0.0, build_ram_budget - build_ram_used)

    # 2a) 社交缓存优先入显存 + 需求上报 社交缓存（QQ/微信缓存图片、朋友圈广告图、不重要日志）入显存 + 需求上报
    try:
        social_rep = social_enforce(now=now, dry_run=dry_run, active=active,
                                    actions=actions, errors=errors, skipped=skipped)
    except Exception as e:  # 社交模块异常绝不影响常规分层
        social_rep = {"candidates": 0, "placed": 0, "demand_mib": 0.0,
                      "errors": [("social", repr(e))]}
        errors.append(("social", repr(e)))
    # 社交落位后刷新常规分层预算，避免沿用旧余量超写
    if active:
        vram_left = 0.0 if _unified_pause_vram_intake() else vram_free_mib()
    cands = []
    seen_paths = set()
    for ent in candidate_entries(refresh_discover=refresh_discover):
        cands.append(ent)
        seen_paths.add(ent["path"])
    # 已纳管但规则路径已变化的条目（例如自定义目标删除后仍有软链）也纳入维护
    for key, ent in list(entries.items()):
        p = ent.get("path") if isinstance(ent, dict) else ""
        if p and p not in seen_paths and os.path.islink(p) and _managed_root(p) \
                and not _is_backup_path(p):
            cat_old = str(ent.get("category") or "")
            cands.append({"key": key, "category": cat_old or "缓存", "path": p,
                          "auto": bool(ent.get("auto")) or ("构建" in cat_old) or ("自动发现" in cat_old)})

    def note_skip(key, path, cat, size_mib, reason, profile, heat, auto):
        if len(skipped) < 24:
            skipped.append({"key": key, "path": path, "category": cat,
                            "size_mib": round(size_mib, 2), "reason": reason,
                            "vram_fit": float(profile.get("vram_fit") or 0.0),
                            "realtime": bool(profile.get("realtime")),
                            "heat": heat, "auto": bool(auto)})

    build_vram_used = sum(
        float(e.get("bytes") or 0) / 1048576.0 for e in entries.values()
        if isinstance(e, dict) and e.get("tier") == "vram"
        and ("构建" in str(e.get("category") or "") or e.get("auto")))
    processed = 0
    freed_ram_vols = set()
    legacy_restored = 0
    for ent in cands:
        key, cat, p = ent["key"], ent["category"], ent["path"]
        is_auto = bool(ent.get("auto"))
        if processed >= max_items:
            break
        try:
            if is_sensitive(p):
                continue
            is_link = os.path.islink(p)
            mroot = _managed_root(p) if is_link else None
            if is_link and not mroot:
                continue  # 其它软链（既有内存盘/应用自身）不抢占
            if not is_link and not os.path.isdir(p):
                # 目录不存在：清理失效条目（不动其它路径）
                if key in entries and not os.path.lexists(p):
                    entries.pop(key, None)
                continue
            processed += 1

            # 1) 显存不可用：受管显存链迁回内存盘（受预算约束），内存盘也不可用则恢复物理目录
            if not active:
                if is_link and mroot == "vram":
                    if ram_ok and not pressure:
                        ok, why = _shift_tier(p, key, "vram", "ram")
                        if ok:
                            size_mib = _dir_size(p) / 1048576.0
                            ram_used += size_mib
                            ram_room = max(0.0, ram_room - size_mib)
                            _record(entries, key, p, cat, "ram", os.path.realpath(p) if is_link else _target_for(key, "ram"), "fallback_ram")
                            actions.append((key, "vram->ram", why))
                        else:
                            errors.append((key, why))
                    else:
                        ok = _restore_to_physical(p, key, "vram")
                        if ok:
                            _record(entries, key, p, cat, "disk", "", "fallback_disk")
                            actions.append((key, "vram->disk", "ok"))
                        else:
                            _ensure_physical(p)
                            errors.append((key, "恢复物理目录失败"))
                elif is_link and mroot == "ram" and not ram_ok:
                    ok = _restore_to_physical(p, key, "ram")
                    if ok:
                        _record(entries, key, p, cat, "disk", "", "fallback_disk")
                        actions.append((key, "ram->disk", "ok"))
                    else:
                        errors.append((key, "恢复物理目录失败"))
                else:
                    if key in entries and entries[key].get("tier") == "vram":
                        _record(entries, key, p, cat, "disk", "", "inactive_" + active_reason)
                continue

            # 2) 显存可用：先做文件类型分析 + 读写学习采样
            prof = analyze_dir(p, now=now, build_context=_build_context(key, p, is_auto))
            if prof.get("sampled"):
                real_bytes = _dir_size(p)
                if real_bytes > int(prof.get("total_bytes") or 0):
                    prof = dict(prof)
                    prof["total_bytes"] = real_bytes
                    prof["sampled"] = False
            size_mib = float(prof.get("total_bytes") or 0) / 1048576.0
            if size_mib <= 0:
                real_size = _dir_size(p)
                if real_size > 0:
                    prof = dict(prof)
                    prof["total_bytes"] = real_size
                    size_mib = real_size / 1048576.0
            heat = update_learn(learn, p, prof, now)
            # 规则命中的构建缓存（RULES 的 pip/cargo_registry/yarn/homebrew 等，auto=False）
            # 同样必须走文件级差异化：整目录搬进显存会因大量小文件按块取整膨胀到 2 倍以上，
            # 1.1GiB cargo registry 会把 1.3GiB 显存卷撑满失败并残留 .tier_tmp，形成反复重试。
            build_like = ("构建" in str(cat)) or _build_context(key, p, is_auto)
            if build_like:
                # 构建/编译缓存统一走文件级差异化（.ram_build_hotfiles）：
                # 固定文件留物理盘、只把热写文件放进显存/内存盘并按差异回写；
                # 不再整目录搬运，避免固定资源也长期占用显存/真实内存。
                why_f = "文件级差异化：固定文件留物理盘，热写文件按需进显存/内存盘"
                kv_f = _kv(key, "disk", why_f, prof, heat, is_auto)
                if not is_link:
                    _record(entries, key, p, cat, "disk", "", "file_level", kv_f)
                    continue
                if mroot in ("vram", "ram"):
                    # 旧版整目录搬运的构建缓存：迁回物理盘，后续交由文件级差异化
                    if not dry_run and _path_open_busy(p):
                        _record(entries, key, p, cat, mroot,
                                os.path.realpath(p) if is_link else "",
                                "legacy_build_busy",
                                _kv(key, mroot, "旧版整目录构建缓存待迁回物理盘（编译进行中，稍后处理）",
                                    prof, heat, is_auto))
                        continue
                    if dry_run:
                        actions.append((key, "legacy->disk", "plan"))
                        _record(entries, key, p, cat, "disk", "", "file_level", kv_f)
                        continue
                    pending_meta = _kv(key, mroot, "旧版整目录构建缓存待迁回物理盘（稍后处理）",
                                       prof, heat, is_auto)
                    if _managed_ancestor(p):
                        # 祖先目录本身是受管软链（嵌套）：等祖先迁回物理盘后再处理子单元，避免在显存目录里操作
                        _record(entries, key, p, cat, mroot,
                                os.path.realpath(p) if is_link else "", "legacy_build_pending",
                                pending_meta)
                        continue
                    if not _needs_local_fs(p) and legacy_restored >= 1:
                        # 大体积固定产物每次最多迁回一个，避免瞬时大量写真实盘
                        _record(entries, key, p, cat, mroot,
                                os.path.realpath(p) if is_link else "", "legacy_build_pending",
                                pending_meta)
                        continue
                    try:
                        old_target = os.path.realpath(p) if is_link else ""
                    except OSError:
                        old_target = ""
                    if _needs_local_fs(p):
                        ok = _release_managed_copy(p, key, mroot)
                        how = "discard_rebuildable"
                    else:
                        ok = _restore_to_physical(p, key, mroot)
                        how = "restore"
                        legacy_restored += 1
                    if ok:
                        if mroot == "ram" and old_target:
                            try:
                                pm_i = _load_pm().load_index()
                                vk = _vol_key_for_target(old_target, pm_i)
                                if vk:
                                    freed_ram_vols.add(vk)
                            except Exception:
                                pass
                        _record(entries, key, p, cat, "disk", "", "file_level_demoted", kv_f)
                        actions.append((key, "legacy->disk", how))
                        note_skip(key, p, cat, size_mib,
                                  "旧版整目录构建缓存迁回物理盘，改文件级差异化", prof, heat, is_auto)
                    else:
                        errors.append((key, "旧版构建缓存迁回物理盘失败"))
                    continue
            if not is_link and build_like and _contains_managed_link(p):
                why_c = "包含已纳管子目录，按子单元分别调度"
                _record(entries, key, p, cat, "disk", "", "container_skip",
                        _kv(key, "disk", why_c, prof, heat, is_auto))
                note_skip(key, p, cat, size_mib, why_c, prof, heat, is_auto)
                continue
            local_fs = (not is_link) and build_like and (
                _needs_local_fs(p) or _dir_contains_local_build(p)) and not _vram_posix_ok(now)
            build_budget = BUILD_VRAM_CAP_RATIO * max(vram_cap_mib(), float((_status_cached(now) or {}).get("quota_mib") or 0.0))
            vram_left_eff = vram_left
            if build_like and build_budget > 0 and build_vram_used + size_mib > build_budget:
                vram_left_eff = 0.0  # 冷构建超出占比上限：回退内存盘或物理盘
            plan_tier, reason = _plan_target(prof, heat, is_auto, now, vram_left_eff, ram_ok, ram_room,
                                             size_mib, vram_cap_mib(), allow_vram=True,
                                             build_like=build_like, local_fs=local_fs)
            if build_like and plan_tier == "ram" and "冷构建" in reason:
                reason = reason + "·冷构建显存占比上限"
            # 热构建回退：显存放不下时按需扩容内存盘承接高频写（增量编译另需本地文件锁/硬链接，不进显存）
            if not is_link and build_like:
                need_cap = False
                if local_fs:
                    plan_tier = "ram"
                    reason = "增量编译需本地文件锁/硬链接，不进显存→内存盘优先"
                    need_cap = True
                elif plan_tier == "disk" and ("余量不足" in reason or "超过显存卷上限" in reason
                                              or "占比上限" in reason):
                    plan_tier = "ram"
                    reason = "显存放不下（%s）→热构建回退内存盘" % reason
                    need_cap = True
                if plan_tier == "ram" and (need_cap or ram_room < size_mib):
                    if ram_ok and not pressure and build_ram_room >= size_mib:
                        grown = _ensure_build_ram_capacity(size_mib + RAM_RESERVE_MIB, now,
                                                           dry_run=dry_run)
                        if grown >= size_mib:
                            ram_room = max(ram_room, grown)
                            reason = reason + "（按需扩容）"
                        else:
                            plan_tier, reason = "disk", reason + "；内存余量不足，暂留物理盘"
                    else:
                        plan_tier, reason = "disk", reason + "；内存盘预算不足，暂留物理盘"
            if not is_link and is_auto and plan_tier in ("vram", "ram"):
                prev_ent = entries.get(key) if isinstance(entries.get(key), dict) else {}
                hold_until = float(prev_ent.get("last_demoted") or 0.0) + _demote_hold_sec()
                if hold_until > now:
                    plan_tier, reason = "disk", "近期已降层，冷却期内不重复升层（避免搬运乒乓）"
                elif build_like and plan_tier == "ram":
                    # 热构建回退内存盘：活跃写入期正是要承接的对象，仅在无进程持有文件句柄时搬运
                    if _path_open_busy(p):
                        plan_tier, reason = "disk", "编译/占用进行中（目录内有打开句柄），等待空闲再迁入内存盘"
                elif _path_recently_written(p, now, prof):
                    plan_tier, reason = "disk", "近期仍有写入（活跃编译/运行），暂不搬运"
            meta = _kv(key, plan_tier, reason, prof, heat, is_auto)

            # 2a) 尚未纳管的真实目录
            if not is_link:
                if plan_tier == "vram":
                    if dry_run:
                        actions.append((key, "disk->vram", "plan"))
                        note_skip(key, p, cat, size_mib, "dry-run 计划进显存", prof, heat, is_auto)
                        continue
                    ok, why = _migrate_real_to(p, "vram", key)
                    if ok:
                        vram_left = max(0.0, vram_left - size_mib)
                        if build_like:
                            build_vram_used += size_mib
                        _record(entries, key, p, cat, "vram", _target_for(key, "vram"),
                                "placed_vram", meta)
                        actions.append((key, "disk->vram", "ok"))
                    else:
                        errors.append((key, why))
                    continue
                if plan_tier == "ram":
                    if dry_run:
                        actions.append((key, "disk->ram", "plan"))
                        note_skip(key, p, cat, size_mib, "dry-run 计划进内存盘", prof, heat, is_auto)
                        continue
                    ok, why = _migrate_real_to(p, "ram", key, size_mib)
                    if ok:
                        ram_used += size_mib
                        ram_room = max(0.0, ram_room - size_mib)
                        if build_like:
                            build_ram_used += size_mib
                            build_ram_room = max(0.0, build_ram_budget - build_ram_used)
                        if prof.get("realtime"):
                            status = "realtime_ram"
                        elif local_fs:
                            status = "build_local_ram"
                        elif heat == "hot":
                            status = "hot_ram"
                        else:
                            status = "fallback_ram_full"
                        _record(entries, key, p, cat, "ram", os.path.realpath(p), status, meta)
                        actions.append((key, "disk->ram", "ok"))
                    else:
                        errors.append((key, why))
                    continue
                # 保持物理盘：仅记录原因，不移动
                _record(entries, key, p, cat, "disk", "", "kept_disk", meta)
                note_skip(key, p, cat, size_mib, reason, prof, heat, is_auto)
                continue

            # 2b) 受管软链
            cur = mroot
            cur_target = ""
            try:
                cur_target = os.path.realpath(p)
            except OSError:
                pass
            if cur == "vram":
                needs_local_now = _needs_local_fs(p) or _dir_contains_local_build(p)
                unsuit = ("增量编译需本地文件锁/硬链接，显存 NFS 不支持→降层" if needs_local_now
                          else _unsuit_reason(prof, heat, is_auto, now, allow_hot=build_like))
                # build_vram_used 已包含本项自身字节：已驻留项按总量是否超上限（带回差）判断，
                # 不能再加一次 size_mib，否则大单元会刚进显存就被重复计数误判超限→回写 SSD。
                if build_like and not unsuit and build_budget > 0 \
                        and build_vram_used > build_budget * BUILD_CAP_HYSTERESIS:
                    unsuit = "构建缓存超出显存占比上限→降层（为社交缓存留余量）"
                if unsuit:
                    # 活跃写入中的构建单元：整目录回写 SSD 既产生大量真实写又与编译进程竞态，
                    # 留在显存等待冷却后再处理（编译期零物理盘回写）。
                    # 增量编译目录绝不能留显存（NFS 无锁/硬链接），必须立即降层。
                    if build_like and not needs_local_now and not prof.get("realtime") \
                            and _path_recently_written(p, now, prof):
                        _record(entries, key, p, cat, "vram", cur_target, "active_hold_vram", meta)
                        note_skip(key, p, cat, size_mib,
                                  unsuit + "（活跃写入保护：暂留显存，不整目录回写）",
                                  prof, heat, is_auto)
                        continue
                    # 实时性敏感/变为热数据/非冷缓存：从显存降层（内存盘优先，否则物理盘），绝不阻塞
                    if ram_ok and ram_room >= size_mib:
                        if dry_run:
                            actions.append((key, "vram->ram", "plan"))
                            note_skip(key, p, cat, size_mib, "dry-run 计划降层内存盘", prof, heat, is_auto)
                            continue
                        ok, why = _shift_tier(p, key, "vram", "ram")
                        if ok:
                            ram_used += size_mib
                            ram_room = max(0.0, ram_room - size_mib)
                            if build_like:
                                build_vram_used = max(0.0, build_vram_used - size_mib)
                            stt = "realtime_ram_demoted" if prof.get("realtime") else "hot_ram_demoted"
                            _record(entries, key, p, cat, "ram", os.path.realpath(p) if is_link else _target_for(key, "ram"), stt, meta)
                            actions.append((key, "vram->ram", "ok"))
                        else:
                            errors.append((key, why))
                    else:
                        if dry_run:
                            actions.append((key, "vram->disk", "plan"))
                            continue
                        ok = _restore_to_physical(p, key, "vram")
                        if ok:
                            dem_meta = dict(meta)
                            dem_meta["last_demoted"] = now
                            _record(entries, key, p, cat, "disk", "", "demoted_disk", dem_meta)
                            if build_like:
                                build_vram_used = max(0.0, build_vram_used - size_mib)
                            actions.append((key, "vram->disk", "ok"))
                        else:
                            errors.append((key, "降层恢复物理目录失败"))
                        note_skip(key, p, cat, size_mib,
                                  unsuit + "（内存盘余量不足，恢复物理盘）", prof, heat, is_auto)
                    continue
                # 已在显存且仍适宜：刷新元数据（已驻留数据不打断使用者；超限由下方 LRU 处理）
                _record(entries, key, p, cat, "vram", cur_target, "ok", meta)
                continue
            # cur == "ram"：冷缓存且显存有余量则升到显存；否则保持内存盘
            if plan_tier == "vram" and not pressure:
                if is_auto and _path_recently_written(p, now, prof):
                    _record(entries, key, p, cat, "ram", cur_target, "active_hold_ram", meta)
                    note_skip(key, p, cat, size_mib, "活跃写入保护：暂留内存盘，不整目录搬层",
                              prof, heat, is_auto)
                    continue
                if dry_run:
                    actions.append((key, "ram->vram", "plan"))
                    continue
                ok, why = _shift_tier(p, key, "ram", "vram")
                if ok:
                    vram_left = max(0.0, vram_left - size_mib)
                    if build_like:
                        build_vram_used += size_mib
                    ram_used = max(0.0, ram_used - size_mib)
                    ram_room = max(0.0, ram_budget - ram_used)
                    _record(entries, key, p, cat, "vram", _target_for(key, "vram"), "promoted_vram", meta)
                    actions.append((key, "ram->vram", "ok"))
                else:
                    errors.append((key, why))
            else:
                if prof.get("realtime"):
                    stt = "realtime_ram"
                elif heat == "hot":
                    stt = "hot_ram"
                else:
                    stt = "ram_vram_full"
                _record(entries, key, p, cat, "ram", cur_target, stt, meta)
                if plan_tier == "disk" and not build_like:
                    note_skip(key, p, cat, size_mib, reason, prof, heat, is_auto)
        except Exception as e:  # 任何单项异常都不阻塞其它项与程序
            errors.append((key, repr(e)))
            try:
                if not os.path.exists(p):
                    _ensure_physical(p)
            except Exception:
                pass

    # 2c) 释放构建缓存后的内存卷立即缩容：真实内存还回系统，避免空占 1GB+ 导致 swap
    if freed_ram_vols:
        try:
            for item in shrink_freed_ram_volumes(sorted(freed_ram_vols), now=now, dry_run=dry_run):
                if item.get("ok") or dry_run:
                    actions.append((item["key"], "ram_shrink",
                                    "%d->%dMiB" % (item["from"], item["to"])))
                else:
                    errors.append((item["key"], "缩容失败 %s" % item.get("error", "")))
        except Exception as e:
            errors.append(("ram_shrink", repr(e)))

    # 3) LRU 淘汰：显存占用逼近配额时把最久未用的受管项迁回内存盘（受内存盘预算约束）
    evicted = []
    if active and not dry_run:
        d = _status_cached(now)
        try:
            quota = float(d.get("quota_mib") or 0)
            used = float(d.get("used_mib") or 0)
        except (TypeError, ValueError, AttributeError):
            quota, used = 0.0, 0.0
        if quota > 0 and used > max(0.0, quota - RESERVE_MIB):
            vram_items = [(ent.get("last_used", 0), k) for k, ent in entries.items()
                          if isinstance(ent, dict) and ent.get("tier") == "vram"
                          and os.path.islink(ent.get("path", "")) and _managed_root(ent.get("path", "")) == "vram"]
            vram_items.sort()
            floor = max(0.0, quota - RESERVE_MIB)
            projected = used
            for _, k in vram_items:
                if projected <= floor or len(evicted) >= 4:
                    break
                ent = entries.get(k, {})
                p = ent.get("path", "")
                if not p or not ram_ok or pressure:
                    break
                size_mib = float(ent.get("bytes") or 0) / 1048576.0
                if size_mib > ram_room:
                    note_skip(k, p, ent.get("category") or "缓存", size_mib,
                              "显存超限且内存盘预算不足，未能淘汰迁出", {}, ent.get("heat") or "", False)
                    continue
                ok, why = _shift_tier(p, k, "vram", "ram")
                if ok:
                    ram_used += size_mib
                    ram_room = max(0.0, ram_room - size_mib)
                    _record(entries, k, p, ent.get("category") or "缓存", "ram",
                            _target_for(k, "ram"), "evicted_lru_ram")
                    evicted.append(k)
                    actions.append((k, "vram->ram(lru)", "ok"))
                    projected = max(0.0, projected - size_mib)
                else:
                    errors.append((k, why))


    # 4) 冷构建超占比回退物理盘：大体积构建单元不能因内存盘不足而永久霸占显存，
    #    挤掉高频社交缓存。仅处理冷构建自动纳管项，按最久未用排序，单轮最多 2 项，
    #    避免一次性大量写物理盘；回退后 P2 占比闸门锁死其再次进入显存，收敛不抖动。
    if active:
        _sd = _status_cached(now) or {}
        try:
            _quota = float(_sd.get("quota_mib") or 0.0)
        except (TypeError, ValueError, AttributeError):
            _quota = 0.0
        cap_build = BUILD_VRAM_CAP_RATIO * max(_quota, vram_cap_mib())
        cur_build = sum(
            float(e.get("bytes") or 0) / 1048576.0 for e in entries.values()
            if isinstance(e, dict) and e.get("tier") == "vram"
            and ("构建" in str(e.get("category") or "") or e.get("auto")))
        if cap_build > 0 and cur_build > cap_build * BUILD_CAP_HYSTERESIS:
            build_items = [(float(e.get("last_used") or 0), k) for k, e in entries.items()
                           if isinstance(e, dict) and e.get("tier") == "vram"
                           and ("构建" in str(e.get("category") or "") or e.get("auto"))
                           and os.path.islink(e.get("path", ""))
                           and _managed_root(e.get("path", "")) == "vram"]
            build_items.sort()
            demoted = 0
            for _, k in build_items:
                if cur_build <= cap_build or demoted >= 2:
                    break
                ent = entries.get(k, {})
                pth = ent.get("path", "")
                size_mib = float(ent.get("bytes") or 0) / 1048576.0
                if _path_recently_written(pth, now):
                    continue  # 活跃编译单元不回写 SSD，待冷却后再评估
                if dry_run:
                    actions.append((k, "vram->disk(build_cap)", "plan"))
                    demoted += 1
                    cur_build -= size_mib
                    continue
                if _restore_to_physical(pth, k, "vram"):
                    _record(entries, k, pth, ent.get("category") or "自动发现·冷构建单元",
                            "disk", "", "build_vram_cap_demoted", {"last_demoted": now})
                    actions.append((k, "vram->disk(build_cap)", "ok"))
                    build_vram_used = max(0.0, build_vram_used - size_mib)
                    evicted.append(k)
                    cur_build -= size_mib
                    demoted += 1
                else:
                    errors.append((k, "冷构建回退物理盘失败"))

    # 5) 内存紧张/swap 危险时，把空闲的热构建内存盘项回写物理盘释放真实内存（运行中缩容）
    if active and not dry_run and pressure:
        for k, ent in list(entries.items()):
            if not isinstance(ent, dict) or ent.get("tier") != "ram":
                continue
            if not (ent.get("auto") or "构建" in str(ent.get("category") or "")):
                continue
            pth = ent.get("path") or ""
            if not pth or not os.path.islink(pth) or _managed_root(pth) != "ram":
                continue
            if _path_recently_written(pth, now, window=RAM_IDLE_DEMOTE_SEC):
                continue
            if _restore_to_physical(pth, k, "ram"):
                _record(entries, k, pth, ent.get("category") or "自动发现·冷构建单元",
                        "disk", "", "ram_pressure_demoted", {"last_demoted": now})
                actions.append((k, "ram->disk(pressure)", "ok"))

    # 6) 低利用空闲内存盘卷运行中缩容，避免「用几十 MiB 却长期占用数百 MiB 真实内存」
    ram_shrink = []
    if not dry_run:
        try:
            ram_shrink = shrink_idle_ram_volumes(now=now)
            for it in ram_shrink:
                if it.get("ok"):
                    actions.append(("ram_volume:" + str(it.get("key")), "ram_shrink",
                                    "%s->%s MiB" % (it.get("from"), it.get("to"))))
                elif it.get("error"):
                    errors.append(("ram_volume:" + str(it.get("key")), "shrink: " + it["error"]))
        except Exception as e:
            errors.append(("ram_volume_shrink", repr(e)))

    # 学习数据落盘（dry-run 不写状态）
    prune_learn(learn, now)
    if not dry_run:
        _atomic_write(learn_path(), learn)
    st["entries"] = entries
    st["updated"] = now

    counts = {
        "total": len(entries),
        "vram": sum(1 for e in entries.values() if isinstance(e, dict) and e.get("tier") == "vram"),
        "ram": sum(1 for e in entries.values() if isinstance(e, dict) and e.get("tier") == "ram"),
        "disk": sum(1 for e in entries.values() if isinstance(e, dict) and e.get("tier") == "disk"),
    }
    tier_bytes = {"vram": 0.0, "ram": 0.0, "disk": 0.0}
    learn_counts = {"cold": 0, "hot": 0, "unknown": 0}
    for e in entries.values():
        if not isinstance(e, dict):
            continue
        t = e.get("tier")
        if t in tier_bytes:
            tier_bytes[t] += float(e.get("bytes") or 0) / 1048576.0
        h = e.get("heat")
        if h in learn_counts:
            learn_counts[h] += 1
    # 显存社交数据由 social 模块直接写入显存卷、不进入 entries；
    # 仅显存激活时取 entries 汇总与守护 data_mib 的较大值，避免重复计量且真实显存用量不再误报 0。
    data_mib = 0.0
    if active:
        try:
            _sv = _status_cached(now)
            data_mib = float(_sv.get("data_mib") or 0.0) if isinstance(_sv, dict) else 0.0
        except (TypeError, ValueError):
            data_mib = 0.0
    tier_bytes["vram"] = max(tier_bytes["vram"], data_mib)
    learn_counts["realtime"] = sum(1 for e in entries.values()
                                   if isinstance(e, dict) and e.get("realtime"))
    disc = _load_json(discover_path(), {})
    if not isinstance(disc, dict):
        disc = {}
    if os.environ.get("WB_VRAM_TIER_ONLY_CUSTOM") == "1" or not _env_flag("WB_VRAM_TIER_AUTO_DISCOVER", True):
        disc_info = {"enabled": False, "found": 0, "items": []}
    else:
        disc_items = disc.get("items") if isinstance(disc.get("items"), list) else []
        disc_info = {
            "enabled": True,
            "found": len(disc_items),
            "items": [{"key": it.get("key"), "path": it.get("path"),
                       "size_mib": it.get("size_mib"), "category": it.get("category")}
                      for it in disc_items[:12] if isinstance(it, dict)],
        }
    rep = {
        "ts": now,
        "vram_active": active,
        "reason": active_reason,
        "vram_mnt": vram_mnt(),
        "ram_mnt": ram_mnt(),
        "ram_ok": ram_ok,
        "vram_free_mib": round(vram_free_mib(), 1),
        "budgets": {
            "vram_free_mib": round(vram_left, 1),
            "vram_cap_mib": round(vram_cap_mib(), 1),
            "ram_budget_mib": round(ram_budget, 1),
            "ram_used_mib": round(ram_used, 1),
            "ram_fs_avail_mib": round(sum(a for _, a in _ram_volumes()), 1) if ram_ok else 0.0,
            "ram_volumes": [{"path": vp, "avail_mib": round(a, 1)} for vp, a in _ram_volumes()],
            "mem_avail_mib": round(mem_avail_mib(now), 1),
            "ram_pressure": bool(pressure),
            "ram_share": _env_float("WB_VRAM_TIER_RAM_SHARE", RAM_SHARE),
            "build_ram_budget_mib": round(build_ram_budget, 1),
            "build_ram_used_mib": round(build_ram_used, 1),
            "build_ram_room_mib": round(build_ram_room, 1),
        },
        "ram_shrink": ram_shrink,
        "counts": counts,
        "bytes_mib": {k: round(v, 1) for k, v in tier_bytes.items()},
        "learn": learn_counts,
        "discover": disc_info,
        "social": {"candidates": social_rep.get("candidates", 0),
                   "placed": social_rep.get("placed", 0),
                   "demand_mib": social_rep.get("demand_mib", 0.0)},
        "entries": entries,
        "actions": actions,
        "evicted": evicted,
        "skipped": skipped,
        "errors": errors,
        "backup_cleanup": backup_cleanup,
        "dry_run": dry_run,
    }
    if not dry_run:
        _atomic_write(state_path(), st)
        _atomic_write(report_path(), rep)
    _emit_log(actions, evicted, errors, active, active_reason)
    return rep


_last_log_sig = [None]


def _emit_log(actions, evicted, errors, active, reason):
    """日志节流：状态无变化不重复刷屏。"""
    sig = (active, reason, tuple(actions), tuple(evicted), len(errors))
    if sig == _last_log_sig[0]:
        return
    _last_log_sig[0] = sig
    if actions or evicted or errors:
        log_line("active=%s(%s) actions=%s evicted=%s errors=%s" % (
            active, reason, actions[:6], evicted, errors[:3]))


def status():
    st = _load_state()
    active, reason = vram_active()
    rep = _load_json(report_path(), {})
    if not isinstance(rep, dict):
        rep = {}
    return {
        "ts": time.time(),
        "vram_active": active,
        "reason": reason,
        "vram_free_mib": round(vram_free_mib(), 1),
        "budgets": rep.get("budgets", {}),
        "learn": rep.get("learn", {}),
        "discover": (rep.get("discover") or {}).get("found", 0),
        "entries": st.get("entries", {}),
        "counts": rep.get("counts", {}),
        "bytes_mib": rep.get("bytes_mib", {}),
        "last_actions": rep.get("actions", []),
        "skipped": rep.get("skipped", []),
        "last_errors": rep.get("errors", []),
    }


def scan(refresh_discover=False):
    out = []
    now = time.time()
    active, reason = vram_active(now)
    free = vram_free_mib()
    cap = vram_cap_mib()
    ram_ok = _real_mounted(ram_mnt())
    ram_budget = ram_budget_mib(now)
    ram_used = sum(float(e.get("bytes") or 0) for e in _load_state()["entries"].values()
                   if isinstance(e, dict) and e.get("tier") == "ram") / 1048576.0
    ram_room = max(0.0, ram_budget - ram_used)
    pressure = ram_pressure(now)
    learn = _load_learn()
    for ent in candidate_entries(refresh_discover=refresh_discover):
        key, cat, p = ent["key"], ent["category"], ent["path"]
        if not os.path.lexists(p) or is_sensitive(p):
            continue
        is_link = os.path.islink(p)
        mroot = _managed_root(p) if is_link else None
        if is_link and not mroot:
            continue
        is_auto = bool(ent.get("auto"))
        prof = analyze_dir(p, build_context=_build_context(key, p, is_auto))
        if not is_link and prof.get("sampled"):
            real_bytes = _dir_size(p)
            if real_bytes > int(prof.get("total_bytes") or 0):
                prof = dict(prof)
                prof["total_bytes"] = real_bytes
                prof["sampled"] = False
        size_mib = float(prof.get("total_bytes") or 0) / 1048576.0
        heat = _heat_of(learn, p)
        if is_link:
            tier, dest = mroot, os.path.realpath(p)
            plan_tier, why = tier, "已纳管"
        else:
            if active:
                plan_tier, why = _plan_target(prof, heat, is_auto, now, free, ram_ok,
                                              ram_room, size_mib, cap,
                                              build_like=is_auto and "构建" in cat)
            else:
                plan_tier, why = "disk", "显存卷未挂载，按默认规则"
            if plan_tier == "vram":
                dest, tier = _target_for(key, "vram"), "vram"
            elif plan_tier == "ram" and not pressure:
                dest, tier = _target_for(key, "ram"), "ram"
            else:
                tier, dest = "disk", p
        out.append({"key": key, "category": cat, "path": p, "size_mib": round(size_mib, 2),
                    "tier": tier, "dest": dest, "managed": bool(mroot),
                    "auto": is_auto, "reason": why,
                    "last_used": _mtime(p), "heat": heat,
                    "vram_fit": prof.get("vram_fit"), "realtime": prof.get("realtime"),
                    "dominant": prof.get("dominant_label")})
    disc = _load_json(discover_path(), {})
    return {"ts": time.time(), "vram_active": active, "reason": reason,
            "vram_free_mib": round(free, 1), "vram_cap_mib": round(cap, 1), "ram_ok": ram_ok,
            "ram_budget_mib": round(ram_budget, 1), "ram_pressure": bool(pressure),
            "discover_found": (disc.get("found") if isinstance(disc, dict) else 0) or 0,
            "items": out}


def main(argv=None):
    ap = argparse.ArgumentParser(description="显存优先智能缓存放置层（分析/学习/平衡/自动发现）")
    ap.add_argument("cmd", nargs="?", default="status",
                    choices=("status", "scan", "enforce", "classify", "report", "discover"))
    ap.add_argument("target", nargs="?", default="")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--refresh", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "classify":
        cat, key = classify(a.target)
        prof = analyze_dir(a.target) if os.path.isdir(os.path.expanduser(a.target)) else {}
        print(json.dumps({"path": a.target, "category": cat, "rule": key,
                          "sensitive": is_sensitive(a.target), "profile": prof}, ensure_ascii=False))
        return 0
    if a.cmd == "scan":
        print(json.dumps(scan(refresh_discover=a.refresh), ensure_ascii=False, indent=2))
        return 0
    if a.cmd == "discover":
        print(json.dumps(discover(force=a.refresh), ensure_ascii=False, indent=2))
        return 0
    if a.cmd == "enforce":
        rep = enforce(dry_run=a.dry_run, refresh_discover=a.refresh)
        if a.json:
            print(json.dumps(rep, ensure_ascii=False))
        return 0
    if a.cmd == "report":
        rep = _load_json(report_path(), {})
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0
    print(json.dumps(status(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
