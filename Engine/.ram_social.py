#!/usr/bin/env python3
"""微信 / QQ 容器内独立内存盘（参考 ramdisk-v46.command 级别1 媒体子集）。

微信设计（2026-12-23 三次实测后收敛）：
  1) 每个身份挂载独立 ram:// 设备到容器内 .wx_ramdisk，不共享 /Volumes/RAMcache；
     单卷写满只影响该身份，不会导致其它微信/Chrome mmap 崩溃。
  2) 无需 sudo：hdiutil attach -nomount + newfs_hfs + mount -t hfs -o noatime 到用户自有目录，
     挂载后立即 chmod 777 并做写入校验（参考项目关键步骤）。
  3) 仅纳管 msg/attach 与 msg/video（聊天图片/视频缓存），历史内容复制到内存盘 + 磁盘 backing，
     30s + 关机强制回写；聊天图片/视频由 auto_clean_media 自动清理（30 天 TTL + 80% 高水位降到
     65%，24h 内访问/写入保护），删除时同步删除 backing 副本避免回灌复活；cache（含 HttpResource
     本地化资源）、business/xweb、temp、app_data/config、表情/头像/资源等全部保持磁盘真实目录。
  4) 沿用参考项目两级黑名单、月份目录跳过、/msg/file 路径段跳过、父子去重与相对 symlink。
  5) QQ 保留独立 896MiB 卷，图片/视频/表情/日志等目录按策略写入内存盘。
  6) 回写策略（2026-12-23 起）：默认 manual——图片/视频仅写内存盘，
     不再常态 30s 回写 SSD；仅关机/睡眠守护、手动 flush、rollback、rebalance、CRITICAL 退避时
     强制回写（参数 force=True）。设 WB_SOCIAL_FLUSH_MODE=writeback 可回退旧行为。
  7) 缓存/日志入内存盘（2026-12-24 起，“用完即删”）：除 media（msg/attach、msg/video、QQ
     nt_data/Pic|Video|Emoji|avatar，复制历史 + backing）外，新增纳管可再生的垃圾缓存：
       微信 per 身份 cache/<YYYY-MM>/{Sns,Message,Emoticon,WeAppIcon}（朋友圈/聊天预览/表情/
     小程序图标，排除 HttpResource 本地化资源）、business/emoticon/{Persist,PersistStore,
     ThumbStore}（排除 xweb/mmkv）、app_data/log（xlog，12h TTL）、app_data/radium/web/
     profiles/*/Chromium 缓存（Cache/Code Cache/GPUCache/Dawn*Cache/Shared Dictionary；排除
     IndexedDB/Local Storage/Cookies/Service Worker）；
       QQ Partitions/{qq-browser-*,qqnt_*}/Chromium 缓存、nt_data/log、global/nt_data/
     {Emoji,WeatherBgCache,PokeFace,Log}。
     这类 cache/log 迁移时**直接丢弃历史内容、不写 backing、空盘起步**（不再占 SSD 与
     backing）；仅写内存盘，关机也不回写；清理：cache 24h / log 12h TTL + 卷 >60% 高水位按
     mtime 从旧到新删到 40%，daemon 每 30s 做高水位检查。应用运行中绝不改 symlink（历史
     SIGBUS 风险），由 daemon 在应用退出后 60s 内自动迁移，或手动 social migrate。
  8) 每日自动清理（daily-clean，daemon 每天首次循环执行）：内存盘图片/视频（30 天 TTL，
     24h 访问/写入保护，>80% 高水位到 65%）+ 内存盘 cache/log + 残留真实磁盘可下载缓存
     （7 天 TTL 兜底）。

用法：.ram_social.py [--plan|--migrate|--rollback|--flush|--clean|--clean-media|--daily-clean|--daemon|--status]
"""
import argparse
import fnmatch
import hashlib
import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.environ.get("WB_SOCIAL_HOME") or os.path.expanduser("~")
RAM_HOME = os.environ.get("WB_RAM_HOME", os.path.join(HOME, "Library", "Application Support", "RAMCacheManager"))
BACK_ROOT = os.environ.get("WB_SOCIAL_BACKING", os.path.join(RAM_HOME, "内存盘社交数据"))
STATE = os.environ.get("WB_SOCIAL_STATE", os.path.join(RAM_HOME, "日志", "ram_social.state"))
LOG = os.environ.get("WB_SOCIAL_LOG", os.path.join(RAM_HOME, "日志", "ram_social.log"))
# 自身运行日志上限（落物理盘，仅保留尾部，避免长期单调增长）：8MiB 触发截断到 4MiB。
SELF_LOG_MAX_BYTES = int(os.environ.get("WB_RAM_SELF_LOG_MAX_BYTES", str(8 * 1024 * 1024)))
SELF_LOG_KEEP_BYTES = int(os.environ.get("WB_RAM_SELF_LOG_KEEP_BYTES", str(4 * 1024 * 1024)))

SUSPENDED_PATH = os.environ.get("WB_SOCIAL_SUSPENDED",
                                os.path.join(RAM_HOME, "日志", "social_suspended.json"))
ARCHIVE_PARENT = os.environ.get("WB_SOCIAL_ARCHIVE", os.path.join(RAM_HOME, "归档"))
MIN_BYTES = int(os.environ.get("WB_SOCIAL_MIN_BYTES", str(256 * 1024)))
MAX_INTERVAL = int(os.environ.get("WB_SOCIAL_MAX_INTERVAL", "30"))
TICK = int(os.environ.get("WB_SOCIAL_TICK", "10"))
CLEAN_INTERVAL = int(os.environ.get("WB_SOCIAL_CLEAN_INTERVAL", "300"))
MOUNT_NAME = ".wx_ramdisk"
# 显存分层托管根：社交 cache/log 与可重建图片可由 .ram_vram_tier.py 迁至显存卷，
# 减少 .wx_ramdisk / 内存盘对真实物理内存的预占；本守护仍负责 TTL/高水位清理与悬空自愈。
SOCIAL_VRAM_ROOT = os.environ.get("WB_VRAM_TIER_SOCIAL_ROOT") or os.path.join(
    os.environ.get("WB_VRAM_MNT") or "/Volumes/RAMCacheVRAM", "_social")
# 右调：ram:// 挂载即预占全部物理内存（实测 128MiB 卷挂载即消耗 ~135MiB），
# 因此按实际占用 + 余量计算目标容量，避免 192MiB 卷只用 5MiB 也占满 192MiB。
SIZE_MIN_MIB = int(os.environ.get("WB_SOCIAL_SIZE_MIN_MIB", "1"))
SIZE_STEP_MIB = int(os.environ.get("WB_SOCIAL_SIZE_STEP_MIB", "8"))
SIZE_HEADROOM_PCT = int(os.environ.get("WB_SOCIAL_SIZE_HEADROOM_PCT", "5"))
SIZE_HEADROOM_MIN_MIB = int(os.environ.get("WB_SOCIAL_SIZE_HEADROOM_MIN_MIB", "1"))
# 活跃身份的突发写入余量：微信发图/公众号资源一次可写入数十 MiB，
# 旧 5%+1MiB 余量导致 16MiB 卷写入突发直接撑满、应用崩溃、重启才获扩容机会。
ACTIVE_HEADROOM_PCT = int(os.environ.get("WB_SOCIAL_ACTIVE_HEADROOM_PCT", "50"))
ACTIVE_HEADROOM_MIN_MIB = int(os.environ.get("WB_SOCIAL_ACTIVE_HEADROOM_MIN_MIB", "8"))
# 运行中/最近活跃身份的容量下限：发图/缩略图/日志需临时写入空间，
# 禁止把活跃身份卷缩到 1MiB 导致 "No space left on device"（微信发图失败根因）。
SOCIAL_ACTIVE_FLOOR_MIB = int(os.environ.get("WB_SOCIAL_ACTIVE_FLOOR_MIB", "48"))
# 活跃身份最小保底（不再按 48MiB 一刀切预占）：实际容量由占用+历史 p90/peak 自适应
SOCIAL_ACTIVE_MIN_MIB = int(os.environ.get("WB_SOCIAL_ACTIVE_MIN_MIB", "12"))
_LEARNED_SOCIAL_TS = 0.0
_LEARNED_SOCIAL_CACHE = {}
# 退出后的短时重启宽限：只保 12MiB，5min 后归零，空闲卷缩回最小常驻/卸载释放真实物理内存
SOCIAL_EXIT_GRACE_FLOOR_MIB = int(os.environ.get("WB_SOCIAL_EXIT_GRACE_FLOOR_MIB", "12"))
SOCIAL_ACTIVE_RECENT_SEC = float(os.environ.get("WB_SOCIAL_ACTIVE_RECENT_SEC", "300"))
_ACTIVE_SEEN_AT = {}
_LAST_FALLBACK_LINKS = {}
# 运行中安全在线右调 / 显式 detach：0 活跃 fd/mmap 才允许换挂载点，冷却防振荡
LIVE_RESIZE_COOLDOWN_SEC = float(os.environ.get("WB_SOCIAL_LIVE_RESIZE_COOLDOWN", "300"))
LIVE_DETACH_COOLDOWN_SEC = float(os.environ.get("WB_SOCIAL_LIVE_DETACH_COOLDOWN", "300"))
# 卡顿防护：高负载/swap 高压时不做换卷式调容；同卷刚调完进入稳定期，防止刚扩即缩抖动
SOCIAL_RESIZE_MAX_LOAD = float(os.environ.get(
    "WB_SOCIAL_RESIZE_MAX_LOAD", str(max(4, int(os.cpu_count() or 4) * 1.5))))
SOCIAL_RESIZE_GLOBAL_COOLDOWN_SEC = float(os.environ.get("WB_SOCIAL_RESIZE_GLOBAL_COOLDOWN", "300"))
SOCIAL_RESIZE_SETTLE_SEC = float(os.environ.get("WB_SOCIAL_RESIZE_SETTLE", "1800"))
# 缩容/扩容防抖：长时间静默 + 显著差异才执行整卷换卷，避免 1MiB↔12MiB↔48MiB 反复挂载卸载卡顿
SOCIAL_SHRINK_MIN_IDLE_SEC = float(os.environ.get("WB_SOCIAL_SHRINK_MIN_IDLE_SEC", "1800"))
# 运行中低利用卷自适应收缩：占用 <= max(24MiB, 容量*30%) 且无打开句柄/短静默时可在线缩容，
# 媒体迁入显存后释放空余真实内存；活跃收发图片/下载期间不会触发（live_resize_root 逐 fd 门控）
SOCIAL_RUNNING_SHRINK_MAX_RATIO = float(os.environ.get("WB_SOCIAL_RUNNING_SHRINK_MAX_RATIO", "0.30"))
SOCIAL_RUNNING_SHRINK_MAX_USED_MIB = float(os.environ.get("WB_SOCIAL_RUNNING_SHRINK_MAX_USED_MIB", "24"))
SOCIAL_RUNNING_SHRINK_IDLE_SEC = float(os.environ.get("WB_SOCIAL_RUNNING_SHRINK_IDLE_SEC", "60"))
SOCIAL_RESIZE_MIN_DELTA_MIB = int(os.environ.get("WB_SOCIAL_RESIZE_MIN_DELTA_MIB", "12"))
SOCIAL_RESIZE_MIN_RATIO = float(os.environ.get("WB_SOCIAL_RESIZE_MIN_RATIO", "1.25"))
_LIVE_RESIZE_AT = {}
_LIVE_DETACH_AT = {}
_LAST_ANY_RESIZE = [0.0]


def _load_avg_1():
    try:
        return float(os.getloadavg()[0])
    except Exception:
        return 0.0


def _resize_load_ok():
    return _load_avg_1() < SOCIAL_RESIZE_MAX_LOAD


_RESIZE_STATE_CACHE = {"ts": 0.0, "data": None}
_MOUNT_GUARD_CACHE = {"mtime": None, "mod": None}


def _resize_state_path():
    """跨进程共享调容时间戳（缩容/扩容防抖，CLI 与守护进程同样生效）。"""
    return os.path.join(os.path.dirname(STATE), "social_resize_state.json")


def _resize_state_load():
    now = time.time()
    c = _RESIZE_STATE_CACHE
    if c["data"] is not None and now - c["ts"] < 2.0:
        return c["data"]
    data = {"live_at": {}, "last_any": 0.0}
    try:
        with open(_resize_state_path(), encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            if isinstance(d.get("live_at"), dict):
                data["live_at"] = {str(k): float(v or 0) for k, v in d["live_at"].items()}
            data["last_any"] = float(d.get("last_any") or 0)
    except (OSError, ValueError, TypeError):
        pass
    c["data"], c["ts"] = data, now
    return data


def _resize_state_save():
    try:
        p = _resize_state_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp.%d" % os.getpid()
        data = {"live_at": {str(k): float(v) for k, v in _LIVE_RESIZE_AT.items()},
                "last_any": float(_LAST_ANY_RESIZE[0] or 0)}
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, p)
        _RESIZE_STATE_CACHE["data"] = data
        _RESIZE_STATE_CACHE["ts"] = time.time()
    except OSError:
        pass


def _live_resize_at(key):
    ts = float(_LIVE_RESIZE_AT.get(key, 0) or 0)
    dis = float((_resize_state_load().get("live_at") or {}).get(key, 0) or 0)
    return max(ts, dis)


def _last_any_resize_at():
    return max(float(_LAST_ANY_RESIZE[0] or 0),
               float(_resize_state_load().get("last_any") or 0))


def _mount_guard():
    p = os.path.join(HERE, ".ram_mount_guard.py")
    try:
        mt = os.path.getmtime(p)
    except OSError:
        return None
    if _MOUNT_GUARD_CACHE["mod"] is None or _MOUNT_GUARD_CACHE["mtime"] != mt:
        sp = importlib.util.spec_from_file_location("wb_social_mg", p)
        mod = importlib.util.module_from_spec(sp)
        sp.loader.exec_module(mod)
        _MOUNT_GUARD_CACHE.update({"mtime": mt, "mod": mod})
    return _MOUNT_GUARD_CACHE["mod"]


def _mount_guard_base():
    return os.environ.get("WB_RAM_MOUNT_LOCK_DIR") or os.path.dirname(STATE)
_FS_NOISE = frozenset((".TemporaryItems", ".Trashes", ".fseventsd", ".DS_Store"))

# 复用 .ram_apps.py 中已验证的白名单/两级黑名单/父子去重/相对路径计算
_spec = importlib.util.spec_from_file_location("wb_ram_apps_lib", os.path.join(HERE, ".ram_apps.py"))
_apps = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_apps)
WX_LEVEL_EXTRA_SKIP = _apps.WX_LEVEL_EXTRA_SKIP
WX_SKIP_DIRNAME = _apps.WX_SKIP_DIRNAME
WX_CACHE_NAMES = _apps.WX_CACHE_NAMES
WX_LEVEL_EXTRA_WHITELIST = _apps.WX_LEVEL_EXTRA_WHITELIST

# 微信实测：wxid_*/cache 含 2026-12/HttpResource 等本地化资源缓存，迁至空内存盘会导致
# 微信语言回退英文、图片无法自动下载；business/xweb 同样影响内嵌资源。
# 当前仅纳管 msg/attach + msg/video（聊天图片/视频缓存），其余目录维持磁盘真实目录。
WX_CACHE_ONLY_NAMES = frozenset((
    "temp", "tmp", "inputtemp", "crashpad", "crashinfo",
))
WX_MEDIA_PREFIXES = ("msg/attach", "msg/video")
WX_MEDIA_ONLY_NAMES = frozenset(("attach", "attachment", "video", "videos"))
WX_FORBIDDEN_WECHAT_NAMES = frozenset((
    "cache", "caches", "xweb", "httpresource", "weappicon", "opensdk",
))
WX_MEDIA_NAMES = frozenset((
    "image", "images", "photo", "photos", "picture", "pictures", "video", "videos",
    "audio", "media", "attach", "attachment", "avatar", "avator", "head_image",
    "headimages", "emoticon", "sns", "profile", "ann", "resource", "resources",
))
# 内存盘 cache/log 清理：容量本位（用完即删）
#   cache（朋友圈/公众号/QQ空间等可下载缓存）：24h TTL；log（xlog/QQ日志）：12h TTL；
#   卷占用 >60% 时不等 TTL，立即按 mtime 从旧到新删到 40%；daemon 每 30s 做一次高水位检查。
CACHE_CLEAN_AGE_HOURS = int(os.environ.get("WB_SOCIAL_CACHE_AGE_HOURS", "24"))
# 日志不落盘且尽快删除：默认 1 小时 TTL（daemon 每 5 分钟 TTL 扫描 + 30s 高水位）
LOG_CLEAN_AGE_HOURS = int(os.environ.get("WB_SOCIAL_LOG_AGE_HOURS", "1"))
CACHE_HIGH_WATER = 0.60
CACHE_LOW_WATER = 0.40
CACHE_CLEAN_INTERVAL = int(os.environ.get("WB_SOCIAL_CACHE_CLEAN_INTERVAL", "10"))
# 应用退出后自动迁移 interval
AUTO_MIGRATE_INTERVAL = int(os.environ.get("WB_SOCIAL_AUTO_MIGRATE_INTERVAL", "60"))
# 微信 app_data 目录（xlog/radium/web）在 data_root 之外，用 @appdata/ 前缀标记目标 rel
APP_PREFIX = "@appdata/"
WX_CACHE_MONTH_NAMES = frozenset(("sns", "message", "emoticon", "weappicon"))
WX_EMOTICON_CACHE_SUBS = ("Persist", "PersistStore", "ThumbStore")
CHROMIUM_CACHE_DIRS = frozenset((
    "Cache", "Code Cache", "GPUCache",
    "DawnCache", "DawnGraphiteCache", "DawnWebGPUCache",
    "Shared Dictionary",
))
QQ_GLOBAL_CACHE_SUBS = ("Emoji", "WeatherBgCache", "PokeFace", "Log")
# 聊天图片/视频缓存自动清理（微信 msg/attach、msg/video；QQ nt_data/Pic、Video）
MEDIA_CLEAN_AGE_DAYS = int(os.environ.get("WB_SOCIAL_MEDIA_AGE_DAYS", "30"))
MEDIA_PROTECT_HOURS = int(os.environ.get("WB_SOCIAL_MEDIA_PROTECT_HOURS", "24"))
MEDIA_HIGH_WATER = 0.80
MEDIA_LOW_WATER = 0.65
MEDIA_CLEAN_INTERVAL = int(os.environ.get("WB_SOCIAL_MEDIA_CLEAN_INTERVAL", "1800"))
# 回写策略：manual=仅关机/手动 force 回写（默认）；writeback=旧行为（≥256KiB 或 30s 周期回写）
FLUSH_MODE = os.environ.get("WB_SOCIAL_FLUSH_MODE", "manual")
# 智能缓写（social:<rkey>:<acc>.smart_writeback，默认开）：仅已挂内存盘的账号媒体，
# 在物理盘低 IO / 应用退出 / 关机时按优先级串行写回；取消勾选回退 manual（仅关机/手动写）。
SMART_COOLDOWN = float(os.environ.get("WB_RAM_SMART_COOLDOWN", "120"))
SMART_EXIT_PRI_WINDOW = float(os.environ.get("WB_RAM_SMART_EXIT_WINDOW", "300"))
SMART_TICK_INTERVAL = float(os.environ.get("WB_RAM_SMART_SOCIAL_INTERVAL", "15"))
_SMART_MOD = None
_SMART_APP_PREV = {}
_SMART_EXIT_TS = {}
_SMART_TRY = {}
_FLUSH_ERRORS = {}
# 每日自动清理：真实磁盘残留的兜底TTL（正常都已迁入内存盘；未迁移的残留每天清理）
DISK_CACHE_TTL_DAYS = int(os.environ.get("WB_SOCIAL_DISK_CACHE_TTL_DAYS", "1"))
# media（聊天图片/视频）迁移前若真实磁盘总量超容量上限，按最旧删掉超出的部分（近期 1h 保留）
MIGRATE_PRUNE_PROTECT_SEC = int(os.environ.get("WB_SOCIAL_MIGRATE_PRUNE_PROTECT_SEC", "3600"))
WX_DISK_CACHE_NAMES = frozenset(("sns", "message", "emoticon", "weappicon"))
DAILY_MARK_NAME = "social_daily_day"


def _daily_mark_path():
    """每日清理标记放内存盘 runtime（不写 SSD）；可用 WB_RAM_RUNTIME_DIR 覆盖。"""
    rt = os.environ.get("WB_RAM_RUNTIME_DIR",
                        os.path.join(os.environ.get("WB_RAM_MNT", "/Volumes/RAMcache"), ".wb_runtime"))
    return os.path.join(rt, DAILY_MARK_NAME)


def daily_due(today=None):
    """当天是否尚未执行每日清理（无标记视为到期）。"""
    today = today or time.strftime("%Y-%m-%d")
    try:
        with open(_daily_mark_path(), encoding="utf-8") as f:
            return f.read().strip() != today
    except OSError:
        return True


def mark_daily(today=None):
    today = today or time.strftime("%Y-%m-%d")
    try:
        p = _daily_mark_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(today)
    except OSError:
        pass


_HELPER_ROLE_TOKENS = ("Extension", "Share", "Helper", "Widget", "Action", "Service")


def _looks_helper_bundle(name):
    """扩展/分享/小组件等辅助容器不生成独立社交卷（大小写不敏感，覆盖 .share/.helper 等）。"""
    tail = name.rsplit(".", 1)[-1].lower()
    return any(tok.lower() in tail for tok in _HELPER_ROLE_TOKENS)


def _clone_token(name, base_bundle):
    """从容器 bundle 标识派生稳定身份 token：标准分身保留原后缀，未知布局用脱敏全名。"""
    if name == base_bundle:
        return "default"
    if name.startswith(base_bundle + "."):
        suffix = name[len(base_bundle) + 1:]
        if suffix and not _looks_helper_bundle(name):
            return suffix
    safe = re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-").lower()
    return "x-" + (safe[:48] or "instance")


def _container_layout(cdir, rel):
    """检查容器 Data 下的数据布局是否存在（结构发现不依赖容器/账号固定名称）。"""
    try:
        return os.path.isdir(os.path.join(cdir, "Data", rel))
    except OSError:
        return False


def roots(include_wechat=None):
    """跨机通用发现任意数量微信/QQ 分身与账号目录（结构+标识混合算法）。

    不绑定本机账户、容器别名或安装数量：
      1) 以真实容器布局为主线索：任意 `~/Library/Containers/<bundle>/Data/Documents/xwechat_files`
         或 `<bundle>/Data/Library/Application Support/QQ` 存在即识别为该应用实例；
      2) 兼容新装尚无数据的官方/分身容器：bundle 属于对应应用家族前缀（扩展/分享等辅助角色除外）；
      3) 实例 key 由真实 bundle 稳定派生，新分身加入/旧分身移除会在下次枚举自动反映；
         每个实例下具体账号由 `user_dirs()` 按数据目录结构实时枚举，账号增减无需改代码。
    微信仅纳管缓存/图片/视频子集；QQ 按白名单纳管。未安装时不生成空卷。
    """
    if include_wechat is None:
        include_wechat = os.environ.get("WB_SOCIAL_DISABLE_WECHAT", "0") != "1"
    containers = os.path.join(HOME, "Library", "Containers")
    try:
        names = sorted(os.listdir(containers))
    except OSError:
        names = []
    out = []
    if include_wechat:
        for name in names:
            if name.startswith("."):
                continue
            cdir = os.path.join(containers, name)
            if not os.path.isdir(cdir):
                continue
            layout = _container_layout(cdir, os.path.join("Documents", "xwechat_files"))
            family = name == "com.tencent.xinWeChat" or name.startswith("com.tencent.xinWeChat.")
            if not (layout or (family and not _looks_helper_bundle(name))):
                continue
            # 有真实 xwechat_files 布局的任意命名容器也接管（其他机器改过 bundle/容器名）；
            # 辅助角色容器即使存在同名壳目录也不建卷。
            if _looks_helper_bundle(name) and not layout:
                continue
            tok = _clone_token(name, "com.tencent.xinWeChat")
            if tok == "default":
                key = "wechat-default"
            elif tok.startswith("x-"):
                key = "wechat-" + tok
            else:
                key = "wechat-" + tok
            base = os.path.join(cdir, "Data")
            out.append({
                "key": key,
                "app": "WeChat",
                "kind": "wechat",
                "bundle": name,
                "wxid": tok,
                "mib": int(os.environ.get("WB_SOCIAL_WECHAT_MIB", "192")),
                "data_root": os.path.join(base, "Documents", "xwechat_files"),
                "mount": os.path.join(base, "Documents", "xwechat_files", MOUNT_NAME),
                # 公共数据目录（xlog 日志 / radium web 缓存）不在 data_root 下，经 @appdata/ 前缀映射
                "annex": {"appdata": os.path.join(base, "Documents", "app_data")},
            })
    if os.environ.get("WB_SOCIAL_QQ_DISABLE", "0") != "1":
        for name in names:
            if name.startswith("."):
                continue
            cdir = os.path.join(containers, name)
            if not os.path.isdir(cdir):
                continue
            qq_root = os.path.join(cdir, "Data", "Library", "Application Support", "QQ")
            layout = os.path.isdir(qq_root)
            family = name == "com.tencent.qq" or name.startswith("com.tencent.qq.")
            if not (layout or (family and not _looks_helper_bundle(name))):
                continue
            if _looks_helper_bundle(name) and not layout:
                continue
            tok = _clone_token(name, "com.tencent.qq")
            key = "qq" if tok == "default" else "qq-" + tok
            out.append({
                "key": key,
                "app": "QQ",
                "kind": "qq",
                "bundle": name,
                "mib": int(os.environ.get("WB_SOCIAL_QQ_MIB", "896")),
                "data_root": qq_root,
                "mount": os.path.join(qq_root, MOUNT_NAME),
            })
    return out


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
        spec = importlib.util.spec_from_file_location("wb_ram_proc_map", p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _PROC_MAP_MOD_CACHE.clear()
        _PROC_MAP_MOD_CACHE[key] = mod
        return mod
    except Exception:
        return None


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


def log_throttled(key, msg, interval=600):
    """同一键高频重复事件去抖，避免长日志刷盘（HEAL_LINK 等）。"""
    now = time.time()
    last = _LOG_THROTTLE.get(key, 0)
    if now - last < interval:
        return False
    _LOG_THROTTLE[key] = now
    log(msg)
    return True


def _mark_no_index(mp):
    """禁止 Spotlight/FSEvents 索引易失 RAM 卷（避免 mds/fseventsd 写索引并长期持有句柄阻塞缩容）。"""
    try:
        with open(os.path.join(mp, ".metadata_never_index"), "wb"):
            pass
    except OSError:
        pass
    try:
        fsd = os.path.join(mp, ".fseventsd")
        os.makedirs(fsd, exist_ok=True)
        with open(os.path.join(fsd, "no_log"), "wb"):
            pass
    except OSError:
        pass


def _run(cmd, timeout=20):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout)
        return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()
    except Exception as e:
        return 1, "", str(e)


_RUN_ORIGINAL = _run


def _isolated_home():
    """测试将模块 HOME 重定向到临时目录时，不读取宿主真实进程。"""
    try:
        import pwd
        return os.path.realpath(HOME) != os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir)
    except Exception:
        return False


def mounted(mount_path):
    rc, out, _ = _run(["/sbin/mount"], timeout=5)
    return rc == 0 and (" on %s (" % mount_path) in out


def app_running(app):
    for p in _apps.APP_PROCS.get(app, []):
        rc, out, _ = _run(["pgrep", "-x", p], timeout=3)
        if rc == 0 and out:
            return True
    return False


def identity_running(r):
    """按身份精确判定社交实例是否运行（统一多进程占用识别 + 身份级交叉验证）。

    只允许「精确判定未运行」时返回 False；进程快照失败或存在未归属的同应用进程时
    一律保守返回 True，绝不允许误释放正在运行的实例。
    """
    pm = _proc_map()
    if pm is None:
        return app_running(r.get("app") or "")
    if _isolated_home() and _run is _RUN_ORIGINAL:
        return False  # 隔离测试且未注入 pgrep 桩：不读取宿主真实进程
    m = pm.match_identity(r, all_identities=roots())
    if m["running"]:
        return True
    if m["confidence"] != "exact_idle":
        return True  # ambiguous / unknown 一律保守
    # 交叉验证：用该身份动态发现的 bundle/data_root/mount 线索 pgrep，覆盖命令行形态差异
    # 与极端捕获失败；禁止硬编码应用名/本机容器前后缀，任意分身与新应用实例都通用。
    needles = []
    for key_name in ("bundle", "data_root", "mount", "path"):
        val = r.get(key_name)
        if isinstance(val, str) and val:
            needles.append(val)
    if not needles:
        # 调用方仅提供 key/app 的兼容路径：不按硬编码账号推断，只回退应用级判定
        return app_running(r.get("app") or "")
    for needle in dict.fromkeys(needles):
        rc, out, _ = _run(["pgrep", "-fl", needle], timeout=3)
        if rc > 1:
            return True
        lines = [l for l in (out or "").splitlines()
                 if l.strip() and not l.strip().split(" ", 1)[-1].lstrip().startswith(
                     ("pgrep", "/usr/bin/pgrep"))]
        if lines:
            return True
    return False


def identity_running_map(items=None):
    """一次进程快照批量判定全部身份，避免多次 pgrep 与状态漂移。"""
    items = items if items is not None else roots()
    if _isolated_home() and _run is _RUN_ORIGINAL:
        return {r["key"]: False for r in items}
    pm = _proc_map()
    if pm is None:
        return {r["key"]: app_running(r.get("app") or "") for r in items}
    res = pm.match_all(items)
    return {r["key"]: res[r["key"]]["running"] for r in items}


def exact_running_map(items=None):
    """仅「精确归属到该身份」才返回 True；ambiguous/unknown/快照失败一律 False。

    用于按需挂载：绝不允许因一个微信实例运行、进程快照模糊或全局应用名命中
    而把全部同应用身份卷都预分配挂载（每个 ram:// 挂载即预占全部物理内存）。
    """
    items = items if items is not None else roots()
    pm = _proc_map()
    if pm is None:
        return {r["key"]: False for r in items}
    if _isolated_home() and _run is _RUN_ORIGINAL:
        return {r["key"]: False for r in items}
    res = pm.match_all(items)
    return {r["key"]: res[r["key"]]["confidence"] == "exact" and res[r["key"]]["running"]
            for r in items}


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


def mounted_stats(mount_path):
    """返回已挂载卷 (总容量 MiB, 已用 MiB)；失败返回 (0, 0)。"""
    try:
        st = os.statvfs(mount_path)
        total = int(st.f_blocks * st.f_frsize // 1048576)
        used = int((st.f_blocks - st.f_bfree) * st.f_frsize // 1048576)
        return total, max(0, used)
    except OSError:
        return 0, 0


_ACTIVE_FLUSH_AT = 0.0


def _active_state_path():
    return STATE + ".active.json"


def _load_active_seen():
    try:
        with open(_active_state_path(), encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            for k, v in d.items():
                if isinstance(v, (int, float)) and v > _ACTIVE_SEEN_AT.get(k, 0):
                    _ACTIVE_SEEN_AT[k] = float(v)
    except (OSError, ValueError, TypeError):
        pass


def _learned_social_stats(r):
    """读取协调器按历史水位学习到的该身份用量（p90/peak，MiB）；无样本返回空。"""
    global _LEARNED_SOCIAL_TS, _LEARNED_SOCIAL_CACHE
    now = time.time()
    if _LEARNED_SOCIAL_CACHE and now - _LEARNED_SOCIAL_TS < 60:
        rec = _LEARNED_SOCIAL_CACHE.get(r["key"]) or {}
        return rec if isinstance(rec, dict) else {}
    try:
        with open(LEARN_STATE, encoding="utf-8") as f:
            st = json.load(f)
        learned = st.get("learned") or {}
        cache = {}
        for k, v in learned.items():
            if isinstance(k, str) and k.startswith("social:") and isinstance(v, dict):
                cache[k[len("social:"):]] = v
        _LEARNED_SOCIAL_CACHE = cache
        _LEARNED_SOCIAL_TS = now
    except (OSError, ValueError, TypeError):
        _LEARNED_SOCIAL_CACHE = _LEARNED_SOCIAL_CACHE or {}
    rec = _LEARNED_SOCIAL_CACHE.get(r["key"]) or {}
    return rec if isinstance(rec, dict) else {}


def _adaptive_active_floor_mib(r):
    """活跃身份容量下限：由真实占用 + 历史水位自适应，不再给每个运行账号固定预占 48MiB。

    仅保留最小安全缓冲（SOCIAL_ACTIVE_MIN_MIB）与突发余量；历史 p90/peak 决定峰值空间，
    使只用 2MiB 的账号不会向系统索取 48MiB 真实内存。
    """
    cur = 0
    used = 0.0
    mp = r.get("mount")
    if mp and mounted(mp):
        try:
            cur, used = mounted_stats(mp)
        except OSError:
            cur, used = 0, 0.0
    rec = _learned_social_stats(r)
    try:
        p90 = float(rec.get("p90") or 0)
        peak = float(rec.get("peak") or 0)
        samples = int(rec.get("samples") or 0)
    except (TypeError, ValueError):
        p90 = peak = 0.0
        samples = 0
    # 占用 + 突发余量 / 历史水位取最大，避免重复叠加余量把活跃目标推高造成退出-启动振荡
    want = max(float(used) + max(8.0, float(used) * 0.30),
               p90 * 1.20 if samples else 0.0,
               peak * 1.05 if samples else 0.0,
               float(SOCIAL_ACTIVE_MIN_MIB))
    step = 2 if want <= 64 else 4
    size = int(((want + step - 1) // step) * step)
    return min(int(r["mib"]), max(SOCIAL_ACTIVE_MIN_MIB, size))


def _learned_idle_baseline_mib(r):
    """空闲身份按历史水位保留的常驻下限（p90*1.15 / peak*0.80），与活跃保底同源。"""
    rec = _learned_social_stats(r)
    try:
        p90 = float(rec.get("p90") or 0)
        peak = float(rec.get("peak") or 0)
        samples = int(rec.get("samples") or 0)
    except (TypeError, ValueError):
        return 0
    if samples <= 0:
        return 0
    base = max(p90 * 1.15, peak * 0.80)
    if base <= 0:
        return 0
    return max(0, min(int(r["mib"]), int(round(base))))


def active_floor_mib(r):
    """运行中或最近活跃身份的最小保底容量（发图/临时文件写入护栏）。

    活跃窗口落盘持久化：守护重启或短暂退出空档不得把刚用过的身份缩回 1MiB，
    否则应用启动后持有 mmap fd 无法在线换卷，卷直接写满。
    """
    global _ACTIVE_FLUSH_AT
    if SOCIAL_ACTIVE_FLOOR_MIB <= 0:
        return 0
    key = r["key"]
    now = time.time()
    if key not in _ACTIVE_SEEN_AT:
        _load_active_seen()
    try:
        running = identity_running(r)
    except Exception:
        running = True  # 判定失败保守视为活跃
    if running:
        _ACTIVE_SEEN_AT[key] = now
        if now - _ACTIVE_FLUSH_AT >= 60:
            try:
                with open(_active_state_path(), "w", encoding="utf-8") as f:
                    json.dump(_ACTIVE_SEEN_AT, f)
                _ACTIVE_FLUSH_AT = now
            except OSError:
                pass
    if running:
        return min(int(r["mib"]), _adaptive_active_floor_mib(r))
    # 退出短宽限只留最小重启缓冲，避免 48MiB 空卷长期预占物理内存
    if now - _ACTIVE_SEEN_AT.get(key, 0) < SOCIAL_ACTIVE_RECENT_SEC:
        return min(int(r["mib"]), SOCIAL_EXIT_GRACE_FLOOR_MIB)
    return 0


def right_size_mib(used_mib, ceiling_mib, floor_mib=0, active=None):
    """实际占用 + 余量按自适应档位向上取整，夹在 [max(SIZE_MIN_MIB, floor_mib), ceiling]。

    active=None 时沿用旧契约：仅 floor_mib>=SOCIAL_ACTIVE_FLOOR_MIB 视为活跃；
    调用方显式传 active 时按真实运行态采用突发余量（30%+8MiB），空闲身份 5%+1MiB 紧贴缩容。
    """
    used = max(0, int(used_mib))
    if active is None:
        active = int(floor_mib) >= SOCIAL_ACTIVE_FLOOR_MIB
    pct = ACTIVE_HEADROOM_PCT if active else SIZE_HEADROOM_PCT
    min_h = ACTIVE_HEADROOM_MIN_MIB if active else SIZE_HEADROOM_MIN_MIB
    want = used + max(min_h, used * pct // 100)
    cap = max(1, SIZE_STEP_MIB)
    step = 1 if want <= 16 else 2 if want <= 64 else 4 if want <= 256 else 8 if want <= 1024 else 16
    step = min(cap, step)
    size = ((want + step - 1) // step) * step
    return min(int(ceiling_mib), max(SIZE_MIN_MIB, int(floor_mib), size))


def mounted_pressure_floor_mib(r):
    """字节级可用量护栏：修复整数 MiB 截断导致的「红条满、调度认为空、永不扩容」。
    - 1MiB 卷元数据占 ~0.8MiB：可用 <512KiB 抬到 2MiB 以上；
    - 任意已挂载卷可用比例 <25%（远早于 UI 红色阈值）：一步留足 50% 突发余量，
      避免应用已持有 fd/mmap 无法在线换卷时直接写满崩溃。"""
    if not mounted(r["mount"]):
        return 0
    try:
        st = os.statvfs(r["mount"])
        total = st.f_blocks * st.f_frsize
        avail = st.f_bavail * st.f_frsize
        if total <= 0:
            return 0
        cur, _ = mounted_stats(r["mount"])
        if avail < 512 * 1024 and int(r["mib"]) > 1:
            return min(int(r["mib"]), max(4, cur + 4))
        if avail / float(total) < 0.25:
            step = 2 if cur <= 16 else 4 if cur <= 64 else 8 if cur <= 256 else 16
            _, used = mounted_stats(r["mount"])
            try:
                running = bool(identity_running(r))
            except Exception:
                running = active_floor_mib(r) > 0
            if running:
                need = int(used + max(ACTIVE_HEADROOM_MIN_MIB, used * ACTIVE_HEADROOM_PCT // 100))
            else:
                need = int(used + max(SIZE_HEADROOM_MIN_MIB, used * SIZE_HEADROOM_PCT // 100))
            return min(int(r["mib"]), max(cur + step, need))
    except OSError:
        pass
    return 0


def target_mib(r, used_mib=None):
    """该卷的目标容量：按当前占用/历史水位自适应，活跃身份保底但不再一刀切 48MiB。"""
    floor = max(active_floor_mib(r), mounted_pressure_floor_mib(r))
    if used_mib is None:
        if mounted(r["mount"]):
            _, used_mib = mounted_stats(r["mount"])
        else:
            used_mib = sum(dir_size(backing_of(r, rel))
                           for rel, kind in plan_targets(r) if kind == "media") // 1048576
    # 只按「活跃/近期水位」预留回灌空间：历史媒体归档（可能在 SSD 上数十 MiB）不应逼着
    # 内存卷按全量历史图片体积预占真实内存；实际需要时由在线扩容按需补足。
    try:
        back_media = sum(dir_size(backing_of(r, rel))
                         for rel, kind in plan_targets(r) if kind == "media") // 1048576
    except Exception:
        back_media = 0
    if back_media > 0:
        rec = _learned_social_stats(r)
        try:
            p90 = float(rec.get("p90") or 0)
            peak = float(rec.get("peak") or 0)
        except (TypeError, ValueError):
            p90 = peak = 0.0
        cap = max(int(used_mib or 0) + 4, int(max(p90 * 1.30, peak * 1.05)))
        if cap > 0:
            back_media = min(back_media, cap)
    used_mib = max(int(used_mib or 0), int(back_media))
    active = floor > 0
    return right_size_mib(used_mib, r["mib"], floor_mib=floor, active=active)


def _growth_gate(delta_mib):
    """新增/扩容社交卷前过内存压力门控：活跃 swap 或可用内存偏低时拒绝，避免 RAM 盘挤占内存。"""
    p = os.path.join(HERE, ".ram_memguard.py")
    try:
        spec = importlib.util.spec_from_file_location("wb_ram_social_memguard", p)
        mg = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mg)
        ok, info = mg.allow_grow(float(delta_mib))
        return bool(ok), info
    except Exception as e:
        return True, {"reason": "memguard unavailable: %r" % (e,)}


LEARN_STATE = os.environ.get("WB_RAM_COORD_STATE", os.path.join(RAM_HOME, "日志", "ram_coordinator.json"))
# 初始容量按多次学习值预创建：样本 >= 6（约 30 分钟）才采信历史水位
SOCIAL_INIT_LEARN_MIN_SAMPLES = int(os.environ.get("WB_SOCIAL_INIT_LEARN_SAMPLES", "6"))


def learned_floor_mib(r):
    """后台学习到的该社交身份容量下限（coordinator 写入的 p90 用量）；无样本返回 0。

    仅用于下次挂载/创建时给足默认容量，避免刚开卷过小反复写满；上限仍受 r["mib"] 约束。
    """
    try:
        with open(LEARN_STATE, encoding="utf-8") as f:
            st = json.load(f)
        rec = ((st.get("learned") or {}).get("social:" + r["key"]) or {})
        # 样本不足（刚出现/刚重建）不凭 1 次采样预占；当前 mib 可能因媒体落在物理
        # backing 而接近 0（自学习反馈环），用历史 p90/peak 兜底，峰值超 p90×1.5+8 截断。
        if int(rec.get("samples", 0) or 0) < SOCIAL_INIT_LEARN_MIN_SAMPLES:
            return 0
        p90 = float(rec.get("p90", 0) or 0)
        peak = float(rec.get("peak", 0) or 0)
        eff_peak = min(peak, p90 * 1.5 + 8.0)
        est = max(float(rec.get("mib", 0) or 0), p90 * 1.30, eff_peak * 1.05)
        mib = int(round(est))
    except (OSError, ValueError, TypeError, KeyError):
        return 0
    if mib <= 0:
        return 0
    return max(0, min(int(r["mib"]), mib))


def mount_root(r, size_mib=None, gate=True):
    """创建并挂载容器内独立 ram 设备；已挂载则复用。

    默认按 backing 实际数据量 + 余量动态定容（Redis 式按需渐进扩容），
    禁止挂载即预占 r["mib"] 全部标称物理内存；gate=False 仅用于回滚恢复旧卷。
    """
    mp = r["mount"]
    if mounted(mp):
        return True, "already mounted"
    os.makedirs(mp, exist_ok=True)
    size = int(size_mib or max(target_mib(r), learned_floor_mib(r)))
    if gate:
        ok_gate, ginfo = _growth_gate(size)
        if not ok_gate:
            return False, "memory pressure blocked create: %s" % (
                ginfo.get("reason") or "insufficient memory headroom")
    sectors = size * 2048
    rc, out, err = _run(["/usr/bin/hdiutil", "attach", "-nomount", "ram://%d" % sectors])
    dev = ""
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("/dev/disk") and line[9:].isdigit():
            dev = line
            break
    if not dev:
        return False, "hdiutil attach failed: %s %s" % (err, out)
    # 等待 IOKit 注册
    for _ in range(15):
        rc2, _, _ = _run(["/usr/sbin/diskutil", "list", dev], timeout=3)
        if rc2 == 0:
            break
        time.sleep(0.3)
    rc2, _, err2 = _run(["/sbin/newfs_hfs", "-v", "WBRAM_" + r["key"], dev])
    if rc2 != 0:
        _run(["/usr/bin/hdiutil", "detach", dev, "-force"])
        return False, "newfs_hfs failed: %s" % err2
    # 不设 noatime：自学习算法依赖 atime 区分只读(头像/资源)与高频写(图片/视频)；
    # 卷位于 RAM，atime 更新不产生物理磁盘写入。
    # nobrowse：卷只挂载给容器内路径使用，不在 Finder 桌面/侧边栏显示图标。
    # noowners：与分区卷一致，使 .Trashes 等隐藏目录可被用户态清理（QQ 回收站曾占满 19MiB）
    rc2, _, err2 = _run(["/sbin/mount", "-t", "hfs", "-o", "nobrowse,noowners", dev, mp])
    if rc2 != 0 or not mounted(mp):
        _run(["/usr/bin/hdiutil", "detach", dev, "-force"])
        return False, "mount failed: %s" % err2
    # 参考项目关键步骤：挂载后 ram 卷默认属主/权限偏严，chmod 777 + 写入校验
    _run(["/bin/chmod", "777", mp])
    _mark_no_index(mp)
    probe = os.path.join(mp, ".wb_write_test")
    try:
        with open(probe, "w", encoding="utf-8") as f:
            f.write("ok")
        os.unlink(probe)
    except OSError as e:
        _run(["/sbin/umount", mp])
        _run(["/usr/bin/hdiutil", "detach", dev, "-force"])
        return False, "mount not writable: %s" % e
    return True, "mounted %s (%d MiB) on %s" % (dev, size, mp)


def _ram_device_for(mp):
    """解析挂载在 mp 上的 ram 设备（/dev/diskN）；找不到返回空串。"""
    rc, out, _ = _run(["/usr/bin/hdiutil", "info"])
    if rc != 0:
        return ""
    for line in out.splitlines():
        line = line.strip()
        if not line.startswith("/dev/disk"):
            continue
        parts = line.split(None, 1)
        if len(parts) == 2 and parts[1].strip() == mp:
            return parts[0]
    return ""


def _rel_of_path(r, path):
    """把真实路径映射回内部 rel（含 @appdata 前缀）；不在托管根下返回空。"""
    base = r.get("data_root") or ""
    for root, prefix in ((base, ""), ((r.get("annex") or {}).get("appdata") or "", APP_PREFIX)):
        if not root:
            continue
        rp, rr = os.path.abspath(path), os.path.abspath(root)
        if rp == rr:
            return ""
        if rp.startswith(rr.rstrip(os.sep) + os.sep):
            return prefix + os.path.relpath(rp, rr)
    return ""


def _discover_managed_links(r, include_backing=False):
    """全量发现指向 .wx_ramdisk 的托管软链（含禁用/已移出计划的目录）。

    返回 [(rel, src, back, ram, link)]。修复「禁用子目录在卷卸载后遗留悬空软链」
    与状态/自愈只覆盖 plan_targets 的盲区。
    include_backing=True 时同时纳入指向物理 backing 的旧布局软链（如头像/表情等
    已移出计划但残留的链接），供恢复/自愈还原为容器内真实目录。
    """
    out = []
    seen = set()
    roots = [("data", r.get("data_root") or ""),
             ("appdata", (r.get("annex") or {}).get("appdata") or "")]
    for _tag, base in roots:
        if not base or not os.path.isdir(base):
            continue
        for dp, dirs, files in os.walk(base, followlinks=False):
            # 不进入内存盘挂载点、内部缓存与备份目录
            dirs[:] = [d for d in dirs
                       if d not in (MOUNT_NAME, ".wb_disk_cache", ".wb_ramtest")
                       and not d.startswith(".wb_bak_")]
            for name in list(dirs) + list(files):
                p = os.path.join(dp, name)
                if p in seen or not os.path.islink(p):
                    continue
                try:
                    link = os.readlink(p)
                except OSError:
                    continue
                if (MOUNT_NAME not in link and SOCIAL_VRAM_ROOT not in link
                        and "/_cross_borrow/" not in link
                        and not (include_backing and _is_backing_link(p, link))):
                    continue
                rel = _rel_of_path(r, p)
                if not rel:
                    continue
                seen.add(p)
                out.append((rel, p, backing_of(r, rel), ram_of(r, rel), link))
    return out


def _link_targets(r):
    """返回该身份全部托管软链 [(src, backing, ram)]：计划目标 ∪ 实际遗留托管链。"""
    out = []
    seen = set()
    try:
        pairs = plan_targets(r)
    except Exception:
        pairs = []
    for rel, _kind in pairs:
        src = resolve_target(r, rel)
        if os.path.islink(src) and src not in seen:
            seen.add(src)
            out.append((src, backing_of(r, rel), ram_of(r, rel)))
    try:
        extra = _discover_managed_links(r)
    except Exception:
        extra = []
    for _rel, src, back, ram, _link in extra:
        if src in seen:
            continue
        seen.add(src)
        out.append((src, back, ram))
    return out


def dangling_links(r):
    """返回托管软链中悬空的路径（0 悬空不变量，含禁用/未规划遗留链）。"""
    out = []
    for src, _b, _ram in _link_targets(r):
        rp = os.path.realpath(src)
        if not (os.path.isdir(rp) or os.path.isfile(rp)):
            out.append(src)
    return out


def _restore_link_to_physical(r, rel, src, back, ram):
    """把指向内存盘/backing 的托管软链只还原为原路径真实物理目录，复制失败保留软链。"""
    srcdata = ""
    # 链接当前指向 backing（旧布局/回退态）时以 backing 为准：内存盘副本可能是旧子集，
    # 用它覆盖 backing 会丢头像/表情等文件；指向内存盘时才用内存盘最新内容。
    if _is_backing_link(src):
        srcdata = back if os.path.isdir(back) else ""
    elif mounted(r["mount"]) and os.path.isdir(ram):
        srcdata = ram
    elif os.path.isdir(back):
        srcdata = back
    # 同卷 backing（如容器与内存盘社交数据同在系统数据卷）：元数据原子换位零拷贝，
    # 避免头像/表情等目录在运行中按字节复制造成卡顿与额外真实盘写。
    try:
        if (srcdata and os.path.realpath(srcdata) == os.path.realpath(back)
                and os.path.isdir(back)
                and os.stat(back).st_dev == os.stat(os.path.dirname(src)).st_dev):
            link_bak = src + ".wb_link_tmp_%d" % os.getpid()
            if os.path.lexists(link_bak):
                os.unlink(link_bak)
            os.rename(src, link_bak)
            try:
                os.rename(back, src)
            except OSError:
                os.rename(link_bak, src)
                raise
            try:
                os.unlink(link_bak)
            except OSError:
                pass
            # 清理内存盘里的旧副本（若有），释放 RAM；backing 已原子迁回原路径，不丢数据
            if mounted(r["mount"]) and os.path.isdir(ram):
                try:
                    if os.path.realpath(ram).startswith(os.path.realpath(r["mount"]) + os.sep):
                        shutil.rmtree(ram, ignore_errors=True)
                except OSError:
                    pass
            return True
    except OSError:
        pass
    tmp = src + ".wb_restore_tmp_%d" % os.getpid()
    try:
        if os.path.lexists(tmp):
            if os.path.isdir(tmp) and not os.path.islink(tmp):
                shutil.rmtree(tmp, ignore_errors=True)
            else:
                os.unlink(tmp)
        os.makedirs(tmp, exist_ok=True)
        if srcdata:
            # 显存卷为自定义用户态 NFS：大目录（40MiB+/1500 文件）rsync 扫描+传输会超过默认 20s 超时
            rc, _, _ = _run(["/usr/bin/rsync", "-a", srcdata.rstrip(os.sep) + "/", tmp + "/"], timeout=120)
            if rc != 0:
                shutil.rmtree(tmp, ignore_errors=True)
                return False
        os.unlink(src)  # 此时确认不再需要旧软链
        os.rename(tmp, src)
    except OSError:
        if os.path.isdir(tmp) and not os.path.islink(tmp):
            shutil.rmtree(tmp, ignore_errors=True)
        return False
    # 数据已落到真实目录：清理内部副本释放内存/磁盘（失败无所谓，不丢数据）
    if mounted(r["mount"]) and os.path.isdir(ram):
        try:
            rp_ram = os.path.realpath(ram)
            rp_mnt = os.path.realpath(r["mount"])
            if rp_ram.startswith(rp_mnt + os.sep):
                shutil.rmtree(ram, ignore_errors=True)
        except OSError:
            pass
    if back and os.path.isdir(back):
        try:
            rp_back = os.path.realpath(back)
            rp_root = os.path.realpath(BACK_ROOT)
            if rp_back.startswith(rp_root + os.sep):
                shutil.rmtree(back, ignore_errors=True)
        except OSError:
            pass
    return True


def heal_dangling_links(r):
    """自愈托管软链：挂载时指向内存盘，未挂载时回退物理 backing/真实目录，杜绝悬空。

    覆盖所有遗留托管链（包括设置已关闭、不再出现在 plan_targets 的目录）：
    禁用目录直接还原为原路径真实物理目录，避免永久指向 .wx_ramdisk 形成悬空。
    """
    mp = r["mount"]
    on = mounted(mp)
    fixed = 0
    try:
        planned = {rel for rel, _k in plan_targets(r)}
    except Exception:
        planned = set()
    for rel, src, back, ram, link in _discover_managed_links(r):
        rp = os.path.realpath(src)
        if os.path.isdir(rp) or os.path.isfile(rp):
            continue
        if rel not in planned:
            if _restore_link_to_physical(r, rel, src, back, ram):
                fixed += 1
            continue
        if "_cross_borrow/" in link:
            # 历史 coordinator 跨卷借调链：内存盘重建后目标永久丢失，导致运行中 QQ 图片
            # 加载失败（ENOENT）。直接回退物理 backing，保证聊天读写永不悬空。
            dest = back
            if not os.path.isdir(dest):
                try:
                    os.makedirs(dest, exist_ok=True)
                except OSError:
                    continue
            try:
                os.unlink(src)
                os.symlink(os.path.relpath(dest, os.path.dirname(src)), src)
                fixed += 1
            except OSError:
                pass
            continue
        if MOUNT_NAME not in link and SOCIAL_VRAM_ROOT not in link:
            continue  # 非本程序托管软链，绝不接管
        if SOCIAL_VRAM_ROOT in link and rel in planned:
            # 显存分层链：显存卷随时可能重建/卸载，悬空即回退物理 backing（0 悬空不变量）
            target = os.path.normpath(os.path.join(os.path.dirname(src), link))
            if os.path.isdir(target):
                continue
            dest = back
            if not os.path.isdir(dest):
                try:
                    os.makedirs(dest, exist_ok=True)
                except OSError:
                    continue
            try:
                os.unlink(src)
                os.symlink(os.path.relpath(dest, os.path.dirname(src)), src)
                fixed += 1
            except OSError:
                pass
            continue
        dest = ram if (on and os.path.isdir(ram)) else back
        if not os.path.isdir(dest):
            if on:
                continue
            # cache/log 无 backing：建立真实空目录（0 字节文件）作为回退落点，
            # 保证卸载后软链仍有效、0 悬空，微信/QQ 启动不报错。
            try:
                os.makedirs(dest, exist_ok=True)
            except OSError:
                continue
        try:
            os.unlink(src)
            os.symlink(dest, src)
            fixed += 1
            if dest != ram:
                _LAST_FALLBACK_LINKS.setdefault(r["key"], {})[src] = (back, ram)
        except OSError:
            pass
    return fixed


def heal_demote_dangling_links(r):
    """清理容器内内存盘中由 .ram_learn.py demote_file 留下的悬空下沉软链。

    仅删除指向 .wb_disk_cache 且目标已不存在的断链（QQ 聊天图片加载失败根因之一）：
    有效下沉链、非 .wb_disk_cache 软链、未挂载卷一律不动；不跟随目录软链。
    """
    mp = r["mount"]
    if not mounted(mp):
        return 0
    fixed = 0
    for dp, dirs, files in os.walk(mp, followlinks=False):
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(dp, d))]
        for name in files:
            p = os.path.join(dp, name)
            if not os.path.islink(p):
                continue
            try:
                target = os.readlink(p)
            except OSError:
                continue
            if ".wb_disk_cache" not in target or os.path.exists(p):
                continue
            try:
                os.unlink(p)
                fixed += 1
            except OSError:
                pass
    return fixed


def _restore_demote_file_link(p, target):
    """把容器内指向 .wb_disk_cache 的有效下沉链还原为原路径真实文件/目录（零拷贝优先）。"""
    try:
        if os.stat(os.path.dirname(p)).st_dev == os.stat(target).st_dev:
            os.rename(target, p)  # 同卷原子替换软链为真实文件/目录
            return True
    except OSError:
        pass
    tmp = p + ".wb_demote_tmp_%d" % os.getpid()
    try:
        if os.path.isdir(target):
            if os.path.lexists(tmp):
                shutil.rmtree(tmp, ignore_errors=True)
            shutil.copytree(target, tmp, symlinks=True,
                            ignore=shutil.ignore_patterns(".TemporaryItems", ".Trashes", ".fseventsd"))
            os.unlink(p)
            os.rename(tmp, p)
            shutil.rmtree(target, ignore_errors=True)
            return True
        if os.path.lexists(tmp):
            os.unlink(tmp)
        shutil.copy2(target, tmp)
        os.replace(tmp, p)
        os.unlink(target)
        return True
    except OSError:
        try:
            if os.path.lexists(tmp):
                if os.path.isdir(tmp) and not os.path.islink(tmp):
                    shutil.rmtree(tmp, ignore_errors=True)
                else:
                    os.unlink(tmp)
        except OSError:
            pass
        return False


def _disk_cache_refs(r):
    """收集仍被软链引用的 .wb_disk_cache 目标（容器真实目录 + 内存盘挂载卷）。"""
    refs = set()
    roots = [r.get("data_root") or "", (r.get("annex") or {}).get("appdata") or ""]
    if mounted(r["mount"]):
        roots.append(r["mount"])
    for base in roots:
        if not base or not os.path.isdir(base):
            continue
        for dp, dirs, files in os.walk(base, followlinks=False):
            dirs[:] = [d for d in dirs
                       if not os.path.islink(os.path.join(dp, d))
                       and d not in (".wb_disk_cache", ".wb_ramtest")]
            for name in list(dirs) + list(files):
                p = os.path.join(dp, name)
                if not os.path.islink(p):
                    continue
                try:
                    link = os.readlink(p)
                except OSError:
                    continue
                if ".wb_disk_cache" not in link:
                    continue
                tgt = link if os.path.isabs(link) else os.path.normpath(
                    os.path.join(os.path.dirname(p), link))
                refs.add(os.path.realpath(tgt))
    return refs


def heal_container_demote_links(r):
    """还原/清理容器真实目录内残留的逐文件下沉软链（.wb_disk_cache）。

    历史 demote_file 把内存盘内文件搬到 data_root/.wb_disk_cache 并留绝对软链；目录
    还原为容器真实目录后这些软链成为遗留：悬空链导致 QQ 头像/表情加载失败（不显示），
    有效链让文件继续滞留在旧缓存目录。本函数只处理容器真实目录（不含挂载卷——挂载卷
    内有效下沉链是现行机制，由 heal_demote_dangling_links 负责断链清理）：
    有效链同卷原子搬回原路径，悬空链删除，最后回收 .wb_disk_cache 内无引用残留。
    """
    restored = 0
    removed = 0
    freed = 0
    cache_dirs = []
    roots = [r.get("data_root") or "", (r.get("annex") or {}).get("appdata") or ""]
    mreal = os.path.realpath(r["mount"]) if r.get("mount") else ""
    for base in roots:
        if not base or not os.path.isdir(base):
            continue
        if mreal and os.path.realpath(base).startswith(mreal.rstrip("/") + "/"):
            continue
        cache_dir = os.path.join(base, ".wb_disk_cache")
        if os.path.isdir(cache_dir):
            cache_dirs.append(cache_dir)
        for dp, dirs, files in os.walk(base, followlinks=False):
            dirs[:] = [d for d in dirs
                       if not os.path.islink(os.path.join(dp, d))
                       and d not in (MOUNT_NAME, ".wb_disk_cache", ".wb_ramtest")
                       and not d.startswith(".wb_bak_")]
            for name in list(dirs) + list(files):
                p = os.path.join(dp, name)
                if not os.path.islink(p):
                    continue
                try:
                    link = os.readlink(p)
                except OSError:
                    continue
                if ".wb_disk_cache" not in link:
                    continue
                tgt = link if os.path.isabs(link) else os.path.normpath(
                    os.path.join(os.path.dirname(p), link))
                if os.path.exists(tgt):
                    if _restore_demote_file_link(p, tgt):
                        restored += 1
                else:
                    try:
                        os.unlink(p)
                        removed += 1
                    except OSError:
                        pass
    # 回收 .wb_disk_cache 内无引用残留（跳过刚写入文件避免与正在进行的下沉竞态）
    refs = _disk_cache_refs(r)
    now = time.time()
    for cache_dir in cache_dirs:
        for dp, dirs, files in os.walk(cache_dir, topdown=False):
            for name in files:
                p = os.path.join(dp, name)
                try:
                    rp = os.path.realpath(p)
                    if rp in refs:
                        continue
                    st = os.lstat(p)
                    if os.path.islink(p) or now - st.st_mtime < 300:
                        continue
                    os.unlink(p)
                    freed += st.st_size
                except OSError:
                    pass
            for name in dirs:
                p = os.path.join(dp, name)
                try:
                    if not os.path.islink(p) and not os.listdir(p):
                        os.rmdir(p)
                except OSError:
                    pass
        try:
            if os.path.isdir(cache_dir) and not os.listdir(cache_dir):
                os.rmdir(cache_dir)
        except OSError:
            pass
    return {"restored": restored, "removed": removed, "freed": freed}


def _restore_fallback_links(r):
    """按卸载期间记录的回退清单精确恢复托管软链，避免嵌套链因不跟随 symlink 扫描而丢失。"""
    mp = r["mount"]
    if not mounted(mp):
        return 0
    pending = _LAST_FALLBACK_LINKS.get(r["key"], {})
    if not pending:
        return 0
    restored = 0
    for src, (back, ram) in list(pending.items()):
        if not os.path.islink(src):
            pending.pop(src, None)
            continue
        link = os.readlink(src)
        if MOUNT_NAME in link or os.path.realpath(src) == os.path.realpath(ram):
            pending.pop(src, None)
            continue
        try:
            os.makedirs(os.path.dirname(ram), exist_ok=True)
            if not os.path.isdir(ram):
                if back and os.path.isdir(back):
                    shutil.copytree(back, ram, dirs_exist_ok=True, symlinks=True,
                                    ignore=shutil.ignore_patterns(".TemporaryItems", ".Trashes", ".fseventsd"))
                else:
                    os.makedirs(ram, exist_ok=True)
            os.unlink(src)
            os.symlink(os.path.relpath(ram, os.path.dirname(src)), src)
            restored += 1
            pending.pop(src, None)
        except OSError:
            continue
    return restored


def restore_disabled_targets(r):
    """身份未运行时把设置已关闭的托管软链还原为物理目录（让开关真实生效、释放内存盘空间）。"""
    if not os.path.isdir(r.get("data_root") or ""):
        return 0
    try:
        if identity_running(r):
            return 0
    except Exception:
        return 0
    try:
        planned = {rel for rel, _k in plan_targets(r)}
    except Exception:
        planned = set()
    fixed = 0
    for rel, src, back, ram, _link in _discover_managed_links(r, include_backing=True):
        if rel in planned or not os.path.islink(src):
            continue
        if _is_vram_link_target(r, rel, src):
            continue  # 显存层托管链由 vram_tier 自愈，禁止还原物理目录造成往返搬运
        if _restore_link_to_physical(r, rel, src, back, ram):
            fixed += 1
    return fixed


def relink_ram_links(r):
    """卷就绪后把回退到 backing 的托管软链切回内存盘，恢复加速且 0 悬空。"""
    mp = r["mount"]
    if not mounted(mp):
        return 0
    fixed = 0
    ram_real = os.path.realpath(mp)
    for src, back, ram in _link_targets(r):
        rp = os.path.realpath(src)
        if rp == os.path.realpath(ram) or rp == ram_real or rp.startswith(ram_real + os.sep):
            continue
        link = os.readlink(src)
        back_real = os.path.realpath(back)
        is_back = rp == back_real or rp.startswith(back_real + os.sep)
        if MOUNT_NAME not in link and not is_back:
            continue
        try:
            os.makedirs(os.path.dirname(ram), exist_ok=True)
            if not os.path.isdir(ram):
                if os.path.isdir(back):
                    shutil.copytree(back, ram, dirs_exist_ok=True, symlinks=True,
                                    ignore=shutil.ignore_patterns(".TemporaryItems", ".Trashes", ".fseventsd"))
                else:
                    os.makedirs(ram, exist_ok=True)
            os.unlink(src)
            # 统一写成相对规范目标：容器/挂载点迁移后仍有效，且与 is_linked 规范一致
            os.symlink(os.path.relpath(ram, os.path.dirname(src)), src)
            fixed += 1
        except OSError:
            pass
    return fixed


def reconcile_unmanaged(r):
    """只写一次后续只读的资源（表情缩略图/头像/天气背景等）回退物理盘。

    仅在该身份未运行时执行；先把内存盘内容合并回 backing，再切软链，保证 0 悬空、0 数据丢失。
    """
    mp = os.path.realpath(r["mount"])
    if not mounted(r["mount"]) or not os.path.isdir(r["data_root"]):
        return 0
    managed = {rel for rel, _ in plan_targets(r)}
    fixed = 0
    for dp, dirs, _ in os.walk(r["data_root"], followlinks=False):
        for name in list(dirs):
            p = os.path.join(dp, name)
            if not os.path.islink(p):
                continue
            rp = os.path.realpath(p)
            if rp != mp and not rp.startswith(mp + os.sep):
                continue
            rel = os.path.relpath(p, r["data_root"])
            if rel in managed:
                continue
            back = os.path.join(BACK_ROOT, r["key"], rel)
            try:
                if os.path.isdir(rp):
                    os.makedirs(back, exist_ok=True)
                    shutil.copytree(rp, back, dirs_exist_ok=True, symlinks=True,
                                    ignore=shutil.ignore_patterns(".TemporaryItems", ".Trashes", ".fseventsd"))
                os.unlink(p)
                os.symlink(os.path.relpath(back, os.path.dirname(p)), p)
                fixed += 1
            except (OSError, shutil.Error):
                continue
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(dp, d))]
    return fixed


def unmount_root(r):
    mp = r["mount"]
    if not mounted(mp):
        n = heal_dangling_links(r)
        if n:
            log("HEAL_DANGLING %s %d" % (r["key"], n))
        return True
    dev = _ram_device_for(mp)
    rc, _, err = _run(["/sbin/umount", mp])
    if rc != 0:
        return False
    # umount 后必须 detach ram 设备，否则旧盘继续占用物理内存并残留在 diskutil 列表
    if dev:
        _run(["/usr/bin/hdiutil", "detach", dev, "-force"])
    try:
        os.rmdir(mp)
    except OSError:
        pass
    # 0 悬空不变量：卸载后所有托管软链必须回退 backing，否则微信/QQ 启动即失败
    healed = heal_dangling_links(r)
    left = len(dangling_links(r))
    if left:
        log("DANGLING_GUARD %s left=%d" % (r["key"], left))
        return False
    if healed:
        log("LINK_FALLBACK %s %d -> backing" % (r["key"], healed))
    return True


_WX_NON_ACCOUNT_DIRS = frozenset((
    "all_users", "backup", "cloudkit", "app_data", "config", "db_storage",
    "msg", "cache", "temp", "resource", "business", "apm_record",
))
_QQ_NON_ACCOUNT_DIRS = frozenset((
    "partitions", "global", "nt_data", "misc", "avatar", "config", "temp",
    "crashinfo", "log", "ntsdk", "plugin", "miniapp", "qzone", "videoprocess",
))


def _looks_wechat_account(path):
    """结构识别微信账号目录：不绑定 wxid_ 固定前缀，兼容未来/自定义账号 ID。"""
    return (os.path.isdir(os.path.join(path, "db_storage"))
            or (os.path.isdir(os.path.join(path, "msg"))
                and os.path.isdir(os.path.join(path, "config"))))


def _looks_qq_account(path):
    """结构识别 QQ 账号目录：典型布局含 nt_data + nt_db。"""
    return (os.path.isdir(os.path.join(path, "nt_data"))
            and os.path.isdir(os.path.join(path, "nt_db")))


def user_dirs(r):
    """返回该数据根下需要扫描的用户/账号目录相对路径。

    结构优先：任意新账号/新分身/改名账号目录只要具备对应应用数据布局即纳管；
    同时兼容已知前缀（wxid_ / nt_qq_）用于刚创建、尚未落盘布局的新账号。
    """
    base = r["data_root"]
    if not os.path.isdir(base):
        return []
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return []
    out = []
    if r["kind"] == "wechat":
        for d in names:
            if not d or d.startswith(".") or "/" in d:
                continue
            p = os.path.join(base, d)
            if not os.path.isdir(p) or os.path.islink(p):
                continue
            if d.startswith("wxid_"):
                out.append(d)
            elif d.lower() in _WX_NON_ACCOUNT_DIRS:
                continue
            elif _looks_wechat_account(p):
                out.append(d)
        return out
    for d in names:
        if not d or d.startswith(".") or "/" in d:
            continue
        p = os.path.join(base, d)
        if not os.path.isdir(p) or os.path.islink(p):
            continue
        if d.startswith("nt_qq_"):
            out.append(d)
        elif d.lower() in _QQ_NON_ACCOUNT_DIRS:
            continue
        elif _looks_qq_account(p):
            out.append(d)
    return out


def resolve_target(r, rel):
    """目标在真实磁盘上的源路径；@appdata/ 前缀映射微信容器 Documents/app_data。"""
    if rel.startswith(APP_PREFIX):
        base = (r.get("annex") or {}).get("appdata") or ""
        if not base:
            return os.path.join(r["data_root"], rel.lstrip("@"))
        return os.path.join(base, rel[len(APP_PREFIX):])
    return os.path.join(r["data_root"], rel)


def _present(p):
    """目录存在或是 symlink（已迁移）均需纳入枚举，保证回写/清理/回滚覆盖。"""
    return os.path.isdir(p) or os.path.islink(p)


# 逐账户独立开关：disabled 文件每行 "<root_key>:<account>"，缺省全部启用（向后兼容）
ACCOUNT_STATE = os.environ.get("WB_RAM_SOCIAL_ACCOUNTS",
                               os.path.join(RAM_HOME, "social_accounts.disabled"))
# 逐子目录开关：<root_key>:<rel>（rel 已含账户目录），由 settings.json 权威源同步
SUB_STATE = os.environ.get("WB_RAM_SOCIAL_SUBFOLDERS",
                           os.path.join(RAM_HOME, "logs", "social_subfolders.disabled"))


def sub_disabled_set():
    try:
        with open(SUB_STATE, encoding="utf-8") as f:
            return {ln.strip() for ln in f if ln.strip()}
    except OSError:
        return set()


def _rel_disabled(rkey, rel):
    """支持规范通配键（如 wxid/cache/*/Sns）匹配任意月份实际目录。"""
    pre = rkey + ":"
    for line in sub_disabled_set():
        if not line.startswith(pre):
            continue
        pat = line[len(pre):]
        if pat == rel:
            return True
        if "*" in pat and fnmatch.fnmatchcase(rel, pat):
            return True
    return False


def set_sub_enabled(rkey, acc, rel, enabled):
    """持久化单个社交子目录是否走内存盘；返回是否禁用。"""
    if not rkey or not acc or not rel or "/" in acc or ".." in rel or ".." in acc:
        return False
    line = "%s:%s" % (rkey, rel)
    cur = sub_disabled_set()
    if enabled:
        cur.discard(line)
    else:
        cur.add(line)
    os.makedirs(os.path.dirname(SUB_STATE), exist_ok=True)
    tmp = SUB_STATE + ".tmp.%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as f:
        for x in sorted(cur):
            f.write(x + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, SUB_STATE)
    return True


def _account_enabled(rkey, acc):
    if not os.path.isfile(ACCOUNT_STATE):
        return True
    key = "%s:%s" % (rkey, acc)
    try:
        with open(ACCOUNT_STATE, encoding="utf-8") as f:
            return all(line.strip() != key for line in f)
    except OSError:
        return True


def plan_targets(r, level=1, include_disabled=False):
    """枚举纳管目录：media（复制+backing+30 天 TTL）与 cache/log（空盘起步+用完即删）。

    微信：
      media = msg/attach、msg/video；
      cache/log = cache/<YYYY-MM>/{Sns,Message,Emoticon,WeAppIcon}（排除 HttpResource 与非月份目录）、
                  business/emoticon/{Persist,PersistStore,ThumbStore}（排除 xweb/mmkv 状态）、
                  app_data/log（xlog 日志）、app_data/radium/web/profiles/*/Chromium 缓存
                  （Cache/Code Cache/GPUCache/Dawn*Cache/Shared Dictionary；排除 IndexedDB/
                  Local Storage/Cookies/Session Storage/Service Worker）。
    QQ：
      media = nt_qq_*/nt_data/{Pic,Video,Emoji,avatar}；
      cache/log = nt_qq_*/nt_data/log、Partitions/{qq-browser-*,qqnt_*}/Chromium 缓存目录、
                  global/nt_data/{Emoji,WeatherBgCache,PokeFace,Log}。
    """
    base = r["data_root"]
    out = []
    if not os.path.isdir(base):
        return out
    if r["kind"] == "wechat":
        for u in user_dirs(r):
            if not _account_enabled(r["key"], u):
                continue
            udir = os.path.join(base, u)
            paths = []
            for dp, dn, fn in os.walk(udir, followlinks=False):
                # 已迁移的目录是 symlink；os.walk 会将其放入 filenames 而非 dirnames
                for d in dn:
                    paths.append(os.path.join(dp, d))
                for f in fn:
                    p = os.path.join(dp, f)
                    if os.path.islink(p):
                        paths.append(p)
            for rel in _apps.wx_filter_paths(udir, paths, 1):
                if rel.split("/")[-1].lower() not in WX_MEDIA_ONLY_NAMES:
                    continue
                if not any(rel.startswith(p) for p in WX_MEDIA_PREFIXES):
                    continue
                out.append((os.path.join(u, rel), "media"))
            # 朋友圈/消息预览/表情/小程序图标缓存
            croot = os.path.join(udir, "cache")
            if os.path.isdir(croot) and not os.path.islink(croot):
                try:
                    months = sorted(os.listdir(croot))
                except OSError:
                    months = []
                for month in months:
                    if not (len(month) == 7 and month[4] == "-"
                            and month[:4].isdigit() and month[5:].isdigit()):
                        continue
                    mdir = os.path.join(croot, month)
                    if not os.path.isdir(mdir) or os.path.islink(mdir):
                        continue
                    try:
                        subs = sorted(os.listdir(mdir))
                    except OSError:
                        continue
                    for sub in subs:
                        if sub.lower() not in WX_CACHE_MONTH_NAMES:
                            continue
                        sp = os.path.join(mdir, sub)
                        if _present(sp):
                            out.append((os.path.join(u, "cache", month, sub), "cache"))
            # 表情缩略图/持久化资源（Persist/PersistStore/ThumbStore）：
            # 只写一次、后续只读，留物理盘，避免未勾选却长期预占 RAM（见 reconcile_unmanaged 回退）
        # 微信公共数据目录：xlog 日志 + 公众号/小程序 webview Chromium 缓存
        abase = (r.get("annex") or {}).get("appdata")
        if abase and os.path.isdir(abase):
            if _present(os.path.join(abase, "log")):
                out.append((APP_PREFIX + "log", "log"))
            webp = os.path.join(abase, "radium", "web", "profiles")
            if os.path.isdir(webp) and not os.path.islink(webp):
                try:
                    profs = sorted(os.listdir(webp))
                except OSError:
                    profs = []
                for prof in profs:
                    pd = os.path.join(webp, prof)
                    if not os.path.isdir(pd) or os.path.islink(pd):
                        continue
                    for sub in sorted(CHROMIUM_CACHE_DIRS):
                        sp = os.path.join(pd, sub)
                        if _present(sp):
                            out.append((APP_PREFIX + "radium/web/profiles/%s/%s" % (prof, sub), "cache"))
    else:
        for u in user_dirs(r):
            if not _account_enabled(r["key"], u):
                continue
            nd = os.path.join(base, u, "nt_data")
            if not os.path.isdir(nd):
                continue
            # 仅高频写媒体（Pic/Video）与日志（log）进内存盘；
            # Emoji/avatar 属只写一次后续只读资源，留物理盘
            for sub in ("Pic", "Video", "log"):
                p = os.path.join(nd, sub)
                # 迁移后为 symlink，仍须枚举以保证回写/清理/回滚覆盖
                if _present(p):
                    out.append((os.path.join(u, "nt_data", sub),
                                "media" if sub != "log" else "log"))
        # QQ 内嵌浏览器 Chromium 缓存（Partitions/{qq-browser-*,qqnt_*}/Cache 等）已改由
        # .ram_browser_cache.py 统一托管进专用内存卷 browser（不进显存），此处不再重复纳管。
        # QQ 全局资源/日志（表情包、天气背景、戳一戳动画、日志）
        gnd = os.path.join(base, "global", "nt_data")
        if os.path.isdir(gnd) and not os.path.islink(gnd):
            # 仅 Log（高频写）进内存盘；Emoji/WeatherBgCache/PokeFace 只写一次后续只读，留物理盘
            for sub in ("Log",):
                sp = os.path.join(gnd, sub)
                if _present(sp):
                    out.append(("global/nt_data/" + sub, "log"))
    if include_disabled:
        return out
    return [(rel, kind) for rel, kind in out if not _rel_disabled(r["key"], rel)]


def rel_symlink(rel):
    """相对 symlink 目标。

    普通 rel（含一级账号目录，如 wxid_*/msg/attach）：从 dirname(data_root/<rel>) 回退
    rel.count("/") 层到 data_root，再进 .wx_ramdisk/<rel>；
    @appdata/ 前缀（微信公共目录）：源在 Documents/app_data/<inner>，目标在
    Documents/xwechat_files/.wx_ramdisk/appdata/<inner>，回退 1 + inner.count("/") 层。
    """
    if rel.startswith(APP_PREFIX):
        inner = rel[len(APP_PREFIX):]
        return ("../" * (1 + inner.count("/"))) + "xwechat_files/" + MOUNT_NAME + "/appdata/" + inner
    depth = rel.count("/")
    return ("../" * depth) + MOUNT_NAME + "/" + rel


def _cross_borrow_linked(src):
    """跨区协同借调链：目标在其它内存卷，仍属已托管，禁止社交守护重复迁移/回退。"""
    try:
        with open(os.path.join(os.path.dirname(STATE), "ram_coordinator.json"), encoding="utf-8") as f:
            d = json.load(f)
        return os.path.islink(src) and os.path.isdir(src) and src in (d.get("borrows") or {})
    except (OSError, ValueError, TypeError):
        return False


def _is_social_vram_link(src, rel):
    """是否为显存分层托管的软链（指向 /Volumes/RAMCacheVRAM/_social/<rkey>/<rel>）。"""
    try:
        if not os.path.islink(src):
            return False
        link = os.readlink(src).replace("\\", "/")
        return link.startswith(SOCIAL_VRAM_ROOT + "/") and link.endswith("/" + rel)
    except OSError:
        return False


def _is_vram_link_target(r, rel, src):
    """目标是否由显存层（_social/_importance/_direct）托管。

    显存层软链的易失恢复、回写与清理由 vram_tier 负责；社交守护不得把它当成内存盘目标
    回灌/回写/还原物理目录，否则会把显存里的新数据用内存盘旧副本覆盖并造成来回搬运。
    """
    try:
        if _is_social_vram_link(src, rel):
            return True
        if not os.path.islink(src):
            return False
        link = os.readlink(src)
        if not os.path.isabs(link):
            link = os.path.normpath(os.path.join(os.path.dirname(src), link))
        vroot = SOCIAL_VRAM_ROOT.rstrip("/") + "/"
        return link.startswith(vroot)
    except OSError:
        return False


def _is_backing_link(src, link=None):
    """软链是否指向物理 backing 根（旧版/回退布局），通用识别不写死软件名。"""
    try:
        link = os.readlink(src) if link is None else link
        tgt = link if os.path.isabs(link) else os.path.normpath(
            os.path.join(os.path.dirname(src), link))
        broot = os.path.realpath(BACK_ROOT).rstrip("/") + "/"
        return os.path.realpath(tgt).startswith(broot) or tgt.startswith(broot)
    except OSError:
        return False


def is_linked(src, rel):
    """是否为指向本方案内存盘/显存目标的托管软链：相对规范写法与绝对路径写法均认可。

    历史/在线恢复路径可能写入绝对 .wx_ramdisk 软链；仅按字符串比较相对目标会把
    已挂载目标误判为未链接（状态 linked=0、回写/清理/回滚全部跳过）。
    外部软链因解析目标不等于规范内存盘路径仍被拒绝。
    """
    if not os.path.islink(src):
        return False
    if _cross_borrow_linked(src) or _is_social_vram_link(src, rel):
        return True
    base = os.path.dirname(src)
    want = os.path.normpath(os.path.join(base, rel_symlink(rel)))
    got = os.path.normpath(os.path.join(base, os.readlink(src)))
    if got == want:
        return True
    try:
        return os.path.realpath(got) == os.path.realpath(want)
    except OSError:
        return False


def _unlink_backing_copy(r, rel, ram_dir, ram_file):
    """同步删除 backing 中对应副本，避免 flush 回灌/断电恢复把已清理文件复活。"""
    try:
        broot = backing_of(r, rel)
        sub = os.path.relpath(ram_file, ram_dir)
        if not sub or sub.startswith("../"):
            return False
        back = os.path.join(broot, sub)
        real_root = os.path.realpath(broot)
        real_back = os.path.realpath(back)
        if not (real_back == real_root or real_back.startswith(real_root.rstrip("/") + "/")):
            return False
        if os.path.islink(back) or not os.path.isfile(back):
            return False
        os.unlink(back)
        return True
    except OSError:
        return False


def volume_used_bytes(r):
    """卷实际已用字节：仅当 mount 是独立挂载点（st_dev 与父目录不同）时采信 statvfs，
    否则回退目录求和（测试临时目录与容器目录同盘时避免把宿主盘用量当卷用量）。"""
    mp = r["mount"].rstrip("/")
    try:
        total_m, used_m = mounted_stats(mp)
        if total_m > 0:
            parent = os.path.dirname(mp) or "/"
            if os.stat(mp).st_dev != os.stat(parent).st_dev:
                return max(0, used_m) * 1048576
    except OSError:
        pass
    return dir_size(mp)


def volume_capacity_bytes(r):
    """卷实际容量字节：仅独立挂载点采信 statvfs，否则回退配置上限（避免动态右调后高水位失真）。"""
    mp = r["mount"].rstrip("/")
    try:
        total_m, _ = mounted_stats(mp)
        parent = os.path.dirname(mp) or "/"
        if total_m > 0 and os.stat(mp).st_dev != os.stat(parent).st_dev:
            return total_m * 1048576
    except OSError:
        pass
    return max(0, int(r["mib"])) * 1048576


def dir_size(path):
    total = 0
    for dp, _, fns in os.walk(path, followlinks=False):
        for fn in fns:
            try:
                total += os.lstat(os.path.join(dp, fn)).st_size
            except OSError:
                pass
    return total


def snapshot(path):
    out = {}
    if not os.path.isdir(path):
        return out
    for dp, _, fns in os.walk(path, followlinks=False):
        for fn in fns:
            p = os.path.join(dp, fn)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if os.path.islink(p) or not os.path.isfile(p):
                continue
            # 存秒级 mtime：rsync 拷贝会截断纳秒，避免每次回写被误判为全量变更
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


def backing_of(r, rel):
    if rel.startswith(APP_PREFIX):
        return os.path.join(BACK_ROOT, r["key"], "appdata", rel[len(APP_PREFIX):])
    return os.path.join(BACK_ROOT, r["key"], rel)


def ram_of(r, rel):
    src = os.path.join(r["data_root"], rel)
    if _is_social_vram_link(src, rel):
        try:
            return os.path.normpath(os.path.join(os.path.dirname(src), os.readlink(src)))
        except OSError:
            pass
    if rel.startswith(APP_PREFIX):
        return os.path.join(r["mount"], "appdata", rel[len(APP_PREFIX):])
    return os.path.join(r["mount"], rel)


def _ram_learn_state():
    p = os.environ.get("WB_RAM_LEARN_STATE",
                       os.path.join(RAM_HOME, "日志", "ram_learn.state"))
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def learned_quota(r):
    """读取自学习配额计划：返回 (target_mib, action)；无有效计划返回 (0, "keep")。"""
    st = _ram_learn_state()
    q = (st.get("quota") or {}).get("spaces") if isinstance(st.get("quota"), dict) else {}
    item = q.get(r["key"]) if isinstance(q, dict) else None
    if not isinstance(item, dict):
        return 0, "keep"
    action = str(item.get("action") or "keep")
    target = int(item.get("target_mib", 0) or 0)
    if action in ("shrink", "grow") and target > 0:
        return max(SIZE_MIN_MIB, min(int(r["mib"]), target)), action
    return 0, action


def _files_in(path):
    """返回目录下普通文件数（不跟随 symlink）。"""
    if not os.path.isdir(path) or os.path.islink(path):
        return 0
    n = 0
    for dp, _, fns in os.walk(path, followlinks=False):
        for fn in fns:
            p = os.path.join(dp, fn)
            if not os.path.islink(p) and os.path.isfile(p):
                n += 1
    return n


def _record_backing(to_disk=0, from_disk=0):
    """记录内存盘<->真实磁盘搬运字节（供桌面控件三类读写拆分统计）。"""
    if to_disk <= 0 and from_disk <= 0:
        return
    try:
        spec = importlib.util.spec_from_file_location("wb_social_io", os.path.join(HERE, ".ram_io.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        try:
            _caller = sys._getframe(1).f_code.co_name
        except Exception:
            _caller = "?"
        mod.record_backing(ram_to_disk=int(to_disk), disk_to_ram=int(from_disk),
                           path=os.path.join(os.path.dirname(STATE), "ram_backing_io.json"), source="social:" + _caller)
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


def _copy_to_ram(src, dst):
    """回灌历史媒体到内存/显存目录。

    显存卷为自定义用户态 NFSv3：macOS rsync 2.6.9 的 mkstemp 在批量 EXCLUSIVE CREATE 时
    会反复触发 RPC struct is bad (72)（实测 25012 次），而 cp -R 20/20 一致且 0 错误。
    仅对显存卷目标改用 cp -R；普通 hfs 内存盘沿用 rsync -a 保持增量语义。
    """
    if (SOCIAL_VRAM_ROOT and (dst == SOCIAL_VRAM_ROOT
                              or dst.startswith(SOCIAL_VRAM_ROOT + os.sep))):
        os.makedirs(dst, exist_ok=True)
        return _run(["/bin/cp", "-R", src.rstrip(os.sep) + "/.", dst.rstrip(os.sep) + "/"])
    return _run(["/usr/bin/rsync", "-a", src.rstrip(os.sep) + "/", dst.rstrip(os.sep) + "/"])


def recover_empty_targets(r):
    """断电/重挂保护：RAM 目录为空但磁盘 backing 非空时先回灌，禁止后续回写清空 backing。"""
    if not mounted(r["mount"]):
        return 0
    restored = 0
    restored_bytes = 0
    for rel, kind in plan_targets(r):
        if kind != "media":
            continue  # cache/log 无 backing（用完即删，空盘起步）
        src = resolve_target(r, rel)
        if not is_linked(src, rel) or _is_vram_link_target(r, rel, src):
            continue  # 显存层托管的目标不走内存盘回灌，避免重复拷贝与旧副本覆盖
        ram, back = ram_of(r, rel), backing_of(r, rel)
        if _files_in(ram) == 0 and _files_in(back) > 0:
            sz = _tree_bytes(back)
            os.makedirs(os.path.dirname(ram), exist_ok=True)
            rc, _, err = _copy_to_ram(back, ram)
            if rc == 0:
                restored += 1
                restored_bytes += sz
                log("RECOVER_EMPTY_RAM %s/%s <- backing" % (r["key"], rel))
            else:
                log("RECOVER_ERR %s/%s %s" % (r["key"], rel, err))
    _record_backing(from_disk=restored_bytes)
    return restored


def _smart_mod():
    global _SMART_MOD
    if _SMART_MOD is None:
        path = os.path.join(HERE, ".ram_smartwb.py")
        if not os.path.isfile(path):
            _SMART_MOD = False
        else:
            try:
                spec = importlib.util.spec_from_file_location("wb_smartwb_social", path)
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
    return {}


def _smart_account_on(projects, rkey, rel):
    acc = rel.split("/", 1)[0]
    v = (projects or {}).get("social:%s:%s" % (rkey, acc))
    if isinstance(v, dict) and "smart_writeback" in v:
        return bool(v.get("smart_writeback"))
    return True  # 默认每个项目都开


def smart_flush_tick(now=None, low_override=None):
    """智能缓写：仅已挂内存盘且开启 smart_writeback 的社交账号媒体。

    物理盘低 IO 或所属应用退出后的优先窗口内，按距上次写回最久优先，串行写回 1 个 root。
    """
    if FLUSH_MODE == "writeback":
        return []  # 旧 writeback 模式已由 flush_root 周期写回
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
    roots_list = [r for r in roots() if mounted(r["mount"])]
    if not roots_list:
        return []
    exited_apps = set()
    for app in set(r["app"] for r in roots_list):
        running = bool(_apps.app_running(app))
        prev = _SMART_APP_PREV.get(app)
        _SMART_APP_PREV[app] = running
        if prev is True and not running:
            exited_apps.add(app)
            _SMART_EXIT_TS[app] = now
    pri = any((r["app"] in exited_apps
               or now - _SMART_EXIT_TS.get(r["app"], -1e12) <= SMART_EXIT_PRI_WINDOW)
              for r in roots_list)
    if not (low or pri):
        return []
    projects = _smart_projects()
    try:
        state = read_state()
    except Exception:
        state = {}
    cands = []
    _ucd = 45.0
    _try_gap = SMART_COOLDOWN
    if urgent and m is not None:
        try:
            _ucd = float(getattr(m, "URGENT_COOLDOWN", 45) or 45)
            _try_gap = min(SMART_COOLDOWN, _ucd)
        except Exception:
            _ucd = 45.0
            _try_gap = min(SMART_COOLDOWN, 45.0)
    for r in roots_list:
        cd = SMART_COOLDOWN
        if learn:
            try:
                cd = m.target_cooldown("social:" + r["key"], learn[1], SMART_COOLDOWN, now)
            except Exception:
                cd = SMART_COOLDOWN
        if urgent:
            cd = min(cd, _ucd)
        if now - _SMART_TRY.get(r["key"], -1e12) < _try_gap:
            continue
        last = float((state.get(r["key"]) or {}).get("last_flush", 0) or 0)
        if now - last < cd:
            continue
        p = 0 if (r["app"] in exited_apps
                  or now - _SMART_EXIT_TS.get(r["app"], -1e12) <= SMART_EXIT_PRI_WINDOW) else 1
        cands.append((p, last, r["key"], r))
    cands.sort(key=lambda x: (x[0], x[1], x[2]))
    written = []
    for _p, _last, key, r in cands[:1]:  # 单轮串行最多 1 个任务，避免抢占真实磁盘
        _SMART_TRY[key] = now
        if flush_root(r, force=False, smart=True, projects=projects):
            written.append(r["key"])
    if learn and fresh:
        try:
            # 电池紧急写回不代表该时段写 IO 低：不把强制写样本标成 low
            m.observe(learn[1], now, rate, low=(False if urgent else low))
            for key in written:
                m.observe_target(learn[1], "social:" + key, now, 0, flushed=True)
            m.save_profile_throttled(learn[1], now)
        except Exception:
            pass
    if written:
        log("SMART_WB low=%d pri=%d urgent=%d written=%s"
            % (1 if low else 0, 1 if pri else 0, 1 if urgent else 0, ",".join(written)))
    return written


def flush_root(r, force=False, smart=False, projects=None):
    # manual 模式：缓存只写内存盘，日常不回写；仅 force（关机守护/手动 flush/rollback/退避）落盘
    # smart 模式：智能缓写按账号开关在低 IO/退出/关机时写回 media
    if not force and FLUSH_MODE != "writeback" and not smart:
        return 0
    if not mounted(r["mount"]):
        return 0
    state = read_state()
    day = time.strftime("%Y-%m-%d")
    prev = state.get(r["key"], {})
    last = float(prev.get("last_flush", 0) or 0)
    elapsed = time.time() - last
    flushed = 0
    written_bytes = 0
    restored_bytes = 0
    errors = []
    _FLUSH_ERRORS[r["key"]] = errors
    for rel, kind in plan_targets(r):
        if kind != "media":
            continue  # cache/log 永不回写 SSD（空盘起步 + 用完即删）
        if smart and not force and not _smart_account_on(projects, r["key"], rel):
            continue  # 该账号未勾选智能缓写：保持 manual，仅关机/手动强制写回
        src = resolve_target(r, rel)
        ram, back = ram_of(r, rel), backing_of(r, rel)
        if not is_linked(src, rel) or _is_vram_link_target(r, rel, src):
            continue  # 显存层托管：不得用内存盘旧副本回写覆盖 backing
        if not os.path.isdir(ram):
            continue
        os.makedirs(back, exist_ok=True)
        # 断电/异常重挂后 RAM 为空：先回灌，绝不用空目录 --delete 抹掉磁盘备份
        if _files_in(ram) == 0 and _files_in(back) > 0:
            sz = _tree_bytes(back)
            rc, _, err = _copy_to_ram(back, ram)
            if rc != 0:
                errors.append(rel)
                log("RECOVER_ERR %s/%s %s" % (r["key"], rel, err))
            else:
                restored_bytes += sz
                log("RECOVER_EMPTY_RAM %s/%s <- backing" % (r["key"], rel))
            continue
        changed = changed_bytes(snapshot(back), snapshot(ram))
        # 无任何变更则完全跳过 rsync（避免空闲时仍每 30s 扫描/更新目录元数据写 SSD）
        if not force and changed == 0:
            continue
        if not force and changed < MIN_BYTES and elapsed < MAX_INTERVAL:
            continue
        # 源为显存卷（用户态 NFS）时全量扫描 1500+ 文件可能超 20s，放宽超时避免半途失败
        rc, _, err = _run(["/usr/bin/rsync", "-a", "--delete", ram + "/", back + "/"], timeout=120)
        if rc != 0:
            errors.append(rel)
            log("RSYNC_ERR %s/%s %s" % (r["key"], rel, err))
            continue
        flushed += 1
        written_bytes += changed
    _record_backing(to_disk=written_bytes, from_disk=restored_bytes)
    if flushed:
        state[r["key"]] = {"last_flush": time.time(), "last_bytes": flushed, "day": day}
        write_state(state)
    return flushed


def flush_all(force=True):
    return sum(flush_root(r, force=force) for r in roots())


def clean_root(r, dry_run=False, now=None):
    """清理内存盘 cache/log（用完即删）：cache 24h、log 12h TTL；卷占用 >60% 时按 mtime 从旧到新删到 40%。

    仅处理 cache/log 目标；media（聊天图片/视频）由 auto_clean_media 单独管理，永不在此删除。
    """
    if not mounted(r["mount"]):
        return 0, 0.0
    now = now if now is not None else time.time()
    limit = volume_capacity_bytes(r)
    used = volume_used_bytes(r)
    high_water = used > limit * CACHE_HIGH_WATER
    target_bytes = int(limit * CACHE_LOW_WATER)
    cut_cache = now - CACHE_CLEAN_AGE_HOURS * 3600
    cut_log = now - LOG_CLEAN_AGE_HOURS * 3600
    freed = 0
    deleted = 0
    files = []
    for rel, kind in plan_targets(r):
        if kind not in ("cache", "log"):
            continue
        ram = ram_of(r, rel)
        if not os.path.isdir(ram):
            continue
        for dp, _, fns in os.walk(ram, followlinks=False):
            for fn in fns:
                p = os.path.join(dp, fn)
                try:
                    st = os.lstat(p)
                except OSError:
                    continue
                if os.path.islink(p) or not os.path.isfile(p):
                    continue
                files.append((st.st_mtime, st.st_size, p, rel, ram, kind))
    # 过期文件先删；高水位时按 mtime 从旧到新补删，直到降到低水位
    for mtime, size, p, rel, ram, kind in sorted(files, key=lambda x: x[0]):
        expired = mtime <= (cut_log if kind == "log" else cut_cache)
        over = high_water and used - freed > target_bytes
        if not expired and not over:
            continue
        if not dry_run:
            try:
                os.unlink(p)
            except OSError:
                continue
            _unlink_backing_copy(r, rel, ram, p)
        freed += size
        deleted += 1
    return deleted, round(freed / 1048576.0, 2)


def clean_all(dry_run=False, now=None):
    res = {}
    for r in roots():
        d, mb = clean_root(r, dry_run=dry_run, now=now)
        if d:
            res[r["key"]] = {"deleted_files": d, "freed_mib": mb}
            if not dry_run:
                log("CACHE_CLEAN %s files=%d freed=%.1fMiB" % (r["key"], d, mb))
    return res


def clean_all_high_water():
    """高频高水位保护（daemon 每 CACHE_CLEAN_INTERVAL 秒）：仅卷占用超过高水位才触发清理。

    Chromium 网页缓存写速快（微信 radium/web Cache 单身份可到 500MiB），不能等 5 分钟周期。
    """
    res = {}
    for r in roots():
        if not mounted(r["mount"]):
            continue
        limit = volume_capacity_bytes(r)
        if volume_used_bytes(r) <= limit * CACHE_HIGH_WATER:
            continue
        d, mb = clean_root(r)
        if d:
            res[r["key"]] = {"deleted_files": d, "freed_mib": mb}
            # 高水位每分钟巡检：仅释放显著空间时记录，去抖避免 freed=0.0MiB 刷屏
            if mb >= 0.1:
                log_throttled("high_water_" + r["key"],
                              "CACHE_HIGH_WATER %s files=%d freed=%.1fMiB" % (r["key"], d, mb),
                              interval=600)
    return res


def pending_migrate_keys():
    """应用未运行且仍有未迁移目标（真实目录）的数据根 key；运行中的 App 绝不改 symlink。"""
    keys = []
    run_map = identity_running_map(roots())
    for r in roots():
        if not mounted(r["mount"]) or run_map.get(r["key"]):
            continue
        for rel, _ in plan_targets(r):
            src = resolve_target(r, rel)
            if os.path.isdir(src) and not os.path.islink(src):
                keys.append(r["key"])
                break
    return keys


def auto_clean_media(r, dry_run=False, now=None):
    """聊天图片/视频缓存自动清理（仅 media 目标：微信 msg/attach+msg/video；QQ Pic/Video）。

    规则：
      1) 过期：最后访问/修改早于 MEDIA_CLEAN_AGE_DAYS 天（默认 30 天）→ 删除；
      2) 高水位：卷占用 > 80% 时按最后访问时间从旧到新删到 65%；
      3) 保护：最近 MEDIA_PROTECT_HOURS 小时（默认 24h）内写入或访问的文件永不删除；
      4) 仅普通文件、不跟随 symlink；Emoji/avatar/资源目录不在 media 目标内。
    """
    if not mounted(r["mount"]):
        return {"deleted_files": 0, "freed_mib": 0.0, "expired": 0, "high_water": 0}
    now = now if now is not None else time.time()
    protect_cut = now - MEDIA_PROTECT_HOURS * 3600
    age_cut = now - MEDIA_CLEAN_AGE_DAYS * 86400
    limit = volume_capacity_bytes(r)
    used = volume_used_bytes(r)
    high_water = used > limit * MEDIA_HIGH_WATER
    target = int(limit * MEDIA_LOW_WATER)
    files = []
    for rel, kind in plan_targets(r):
        if kind != "media":
            continue
        ram = ram_of(r, rel)
        if not os.path.isdir(ram):
            continue
        for dp, _, fns in os.walk(ram, followlinks=False):
            for fn in fns:
                p = os.path.join(dp, fn)
                try:
                    st = os.lstat(p)
                except OSError:
                    continue
                if os.path.islink(p) or not os.path.isfile(p):
                    continue
                if st.st_mtime > protect_cut or st.st_atime > protect_cut:
                    continue
                files.append((max(st.st_mtime, st.st_atime), st.st_size, p))
    files.sort(key=lambda x: x[0])
    freed = 0
    deleted = expired = hw = 0
    for last, size, p in files:
        is_expired = last <= age_cut
        over = high_water and used - freed > target
        if not is_expired and not over:
            continue
        if not dry_run:
            try:
                os.unlink(p)
            except OSError:
                continue
            _unlink_backing_copy(r, rel, ram, p)
        freed += size
        deleted += 1
        if is_expired:
            expired += 1
        else:
            hw += 1
    return {"deleted_files": deleted, "freed_mib": round(freed / 1048576.0, 2),
            "expired": expired, "high_water": hw}


def clean_all_media(dry_run=False):
    res = {}
    for r in roots():
        out = auto_clean_media(r, dry_run=dry_run)
        if out.get("deleted_files"):
            res[r["key"]] = out
            if not dry_run:
                log("MEDIA_CLEAN %s files=%d freed=%.1fMiB expired=%d high_water=%d" % (
                    r["key"], out["deleted_files"], out["freed_mib"],
                    out["expired"], out["high_water"]))
    return res


def _iter_expired_files(path, cutoff):
    """产出 path 下 mtime 早于 cutoff 的普通文件 (p, size)；不跟随 symlink。"""
    if os.path.islink(path) or not os.path.isdir(path):
        return
    for dp, dns, fns in os.walk(path, followlinks=False):
        dns[:] = [d for d in dns if not os.path.islink(os.path.join(dp, d))]
        for fn in fns:
            p = os.path.join(dp, fn)
            try:
                if os.path.islink(p) or not os.path.isfile(p):
                    continue
                st = os.lstat(p)
            except OSError:
                continue
            if st.st_mtime <= cutoff:
                yield p, st.st_size


def _clean_tree_expired(path, cutoff, dry_run=False):
    deleted = 0
    freed = 0
    for p, sz in _iter_expired_files(path, cutoff):
        if not dry_run:
            try:
                os.unlink(p)
            except OSError:
                continue
        deleted += 1
        freed += sz
    return deleted, freed


def clean_disk_caches(dry_run=False, now=None):
    """清理真实磁盘上的可再下载缓存（每日一次，默认 7 天未修改；只删文件不删目录）。

    范围（均未进内存盘，属于落 SSD 的可下载缓存）：
      - 微信每身份 cache/YYYY-MM/{Sns,Message,Emoticon,WeAppIcon}：朋友圈图片/聊天图片视频预览/表情/
        小程序图标；**排除 HttpResource（本地化资源，删改会影响语言/资源加载）**与其它月份外目录；
      - QQ 每身份 nt_qq_*/nt_data/log-cache 与 Partitions/qq-browser-*/Cache（QQ空间/内嵌网页缓存）；
        排除 IndexedDB/Local Storage/Code Cache/数据库/配置。
    不触碰 db_storage、config、business、app_data、versions、nt_db；symlink 目录一律跳过。
    """
    now = now if now is not None else time.time()
    cutoff = now - DISK_CACHE_TTL_DAYS * 86400
    deleted = 0
    freed = 0
    touched = 0
    for r in roots():
        base = r["data_root"]
        if r["kind"] == "wechat":
            for u in user_dirs(r):
                croot = os.path.join(base, u, "cache")
                if os.path.islink(croot) or not os.path.isdir(croot):
                    continue
                try:
                    months = sorted(os.listdir(croot))
                except OSError:
                    continue
                for month in months:
                    if not (len(month) == 7 and month[4] == "-"
                            and month[:4].isdigit() and month[5:].isdigit()):
                        continue
                    mdir = os.path.join(croot, month)
                    if os.path.islink(mdir) or not os.path.isdir(mdir):
                        continue
                    try:
                        subs = sorted(os.listdir(mdir))
                    except OSError:
                        continue
                    for sub in subs:
                        if sub.lower() not in WX_DISK_CACHE_NAMES:
                            continue
                        p = os.path.join(mdir, sub)
                        d, f = _clean_tree_expired(p, cutoff, dry_run)
                        if d:
                            touched += 1
                            deleted += d
                            freed += f
        elif r["kind"] == "qq":
            for u in user_dirs(r):
                p = os.path.join(base, u, "nt_data", "log-cache")
                d, f = _clean_tree_expired(p, cutoff, dry_run)
                if d:
                    touched += 1
                    deleted += d
                    freed += f
            part = os.path.join(base, "Partitions")
            if os.path.isdir(part) and not os.path.islink(part):
                try:
                    parts = sorted(os.listdir(part))
                except OSError:
                    parts = []
                for nm in parts:
                    if not nm.startswith("qq-browser-"):
                        continue
                    p = os.path.join(part, nm, "Cache")
                    d, f = _clean_tree_expired(p, cutoff, dry_run)
                    if d:
                        touched += 1
                        deleted += d
                        freed += f
    if deleted and not dry_run:
        log("DAILY_DISK_CLEAN dirs=%d files=%d freed=%.1fMiB ttl=%dd" % (
            touched, deleted, freed / 1048576.0, DISK_CACHE_TTL_DAYS))
    return {"deleted_files": deleted, "freed_mib": round(freed / 1048576.0, 2),
            "dirs_touched": touched}


def run_daily_clean(dry_run=False, now=None):
    """每日自动清理：内存盘图片/视频(TTL+高水位) + 日志缓存 + 磁盘可下载缓存(TTL)。"""
    res = {
        "media": clean_all_media(dry_run=dry_run),
        "cache": clean_all(dry_run=dry_run),
        "disk_cache": clean_disk_caches(dry_run=dry_run, now=now),
    }
    if not dry_run:
        log("DAILY_CLEAN media=%d cache=%d disk_files=%d dry=%s" % (
            sum(v.get("deleted_files", 0) for v in res["media"].values()),
            sum(v.get("deleted_files", 0) for v in res["cache"].values()),
            res["disk_cache"]["deleted_files"], dry_run))
    return res


def _prune_media_to_fit(r, rels, limit, dry_run=False):
    """真实磁盘 media 总量超容量上限时，按 mtime 从旧到新删文件直到可迁入内存盘。

    返回 (removed_files, remaining_bytes)。最近 MIGRATE_PRUNE_PROTECT_SEC 秒内写入的文件不删；
    仍超限则调用方跳过迁移（不冒险丢正在使用的文件）。
    """
    files = []
    total = 0
    for rel in rels:
        src = resolve_target(r, rel)
        if os.path.islink(src) or not os.path.isdir(src):
            continue
        for dp, _, fns in os.walk(src, followlinks=False):
            for fn in fns:
                p = os.path.join(dp, fn)
                try:
                    if os.path.islink(p) or not os.path.isfile(p):
                        continue
                    st = os.lstat(p)
                except OSError:
                    continue
                total += st.st_size
                files.append((st.st_mtime, st.st_size, p))
    if total <= limit:
        return 0, total
    protect_cut = time.time() - MIGRATE_PRUNE_PROTECT_SEC
    freed = 0
    removed = 0
    for mtime, size, p in sorted(files):
        if total - freed <= limit:
            break
        if mtime > protect_cut:
            continue
        if not dry_run:
            try:
                os.unlink(p)
            except OSError:
                continue
        freed += size
        removed += 1
    return removed, max(0, total - freed)


def migrate(only_keys=None):
    stamp = time.strftime("%Y%m%d_%H%M%S")
    archive = os.path.join(ARCHIVE_PARENT, "内存盘社交迁移_" + stamp)
    archived = False
    failures = 0
    for r in roots():
        if only_keys and r["key"] not in only_keys:
            continue
        if app_running(r["app"]):
            print("SKIP running %s（%s 运行中，退出后再迁移）" % (r["key"], r["app"]))
            continue
        if not os.path.isdir(r["data_root"]):
            print("SKIP missing %s" % r["key"])
            continue
        # 容量闸门：仅 media（需复制历史内容）不得超过该卷 75%；cache/log 空盘起步不占历史空间
        targets = plan_targets(r)
        media_rels = [rel for rel, kind in targets if kind == "media"]
        need = sum(dir_size(resolve_target(r, rel)) for rel in media_rels)
        limit = r["mib"] * 1048576 * 0.75
        if need > limit:
            # 太大搬不进内存盘：按最旧直接删除原缓存数据直到放得下
            removed, remain = _prune_media_to_fit(r, media_rels, limit)
            if removed:
                print("PRUNED %s media files=%d remaining=%.1f MiB (limit %.1f MiB)" % (
                    r["key"], removed, remain / 1048576.0, limit / 1048576.0))
                log("PRUNE_MEDIA %s files=%d remaining=%.1fMiB limit=%.1fMiB discarded=%.1fMiB" % (
                    r["key"], removed, remain / 1048576.0, limit / 1048576.0,
                    (need - remain) / 1048576.0))
                need = remain
        if need > limit:
            print("SKIP capacity %s（需 %.1f MiB > 上限 %.1f MiB；调高 WB_SOCIAL_*_MIB）"
                  % (r["key"], need / 1048576.0, limit / 1048576.0))
            failures += 1
            continue
        ok, why = mount_root(r)
        if not ok:
            print("错误：挂载 %s 失败: %s" % (r["key"], why), file=sys.stderr)
            failures += 1
            continue
        _ensure_cache_dirs(r)
        for rel, kind in targets:
            src = resolve_target(r, rel)
            ram, back = ram_of(r, rel), backing_of(r, rel)
            if is_linked(src, rel):
                continue
            if os.path.islink(src):
                print("错误：%s 是指向其它位置的 symlink，拒绝覆盖" % src, file=sys.stderr)
                failures += 1
                continue
            if not os.path.isdir(src):
                continue
            if kind in ("cache", "log"):
                # 纯缓存/日志：不保留历史、不写 backing（用完即删）。删旧目录后空盘起步再链到内存盘。
                old_bytes = dir_size(src)
                try:
                    shutil.rmtree(src)
                    os.makedirs(ram, exist_ok=True)
                    os.symlink(rel_symlink(rel), src)
                except OSError as e:
                    print("错误：缓存迁移失败 %s/%s: %s" % (r["key"], rel, e), file=sys.stderr)
                    failures += 1
                    continue
                if not is_linked(src, rel) or not os.path.isdir(src):
                    print("错误：cache symlink 校验失败 %s/%s" % (r["key"], rel), file=sys.stderr)
                    failures += 1
                    continue
                print("MIGRATED %s/%s [%s:discarded %.1fMiB] -> %s" % (
                    r["key"], rel, kind, old_bytes / 1048576.0, rel_symlink(rel)))
                log("MIGRATE_CACHE %s/%s kind=%s discarded=%.1fMiB" % (
                    r["key"], rel, kind, old_bytes / 1048576.0))
                continue
            if os.path.exists(back) and os.listdir(back):
                print("错误：backing 非空，拒绝覆盖 %s" % back, file=sys.stderr)
                failures += 1
                continue
            if not archived:
                os.makedirs(archive, exist_ok=True)
                archived = True
            safe = rel.replace("/", "__")
            bak = os.path.join(r["data_root"], ".wb_bak_" + safe + "_" + stamp)
            # 微信图片/视频与 QQ 媒体同策略：历史内容复制到内存盘 + 磁盘 backing，30s 回写不丢附件
            os.makedirs(os.path.dirname(back), exist_ok=True)
            shutil.copytree(src, back, symlinks=True,
                            ignore=shutil.ignore_patterns(".TemporaryItems", ".Trashes", ".fseventsd"))
            try:
                shutil.copytree(src, ram, symlinks=True, dirs_exist_ok=True,
                                ignore=shutil.ignore_patterns(".TemporaryItems", ".Trashes", ".fseventsd"))
            except OSError as e:
                print("错误：复制到内存盘失败 %s/%s: %s" % (r["key"], rel, e), file=sys.stderr)
                failures += 1
                continue
            try:
                shutil.move(src, bak)
            except OSError as e:
                print("错误：移动源目录失败 %s/%s: %s" % (r["key"], rel, e), file=sys.stderr)
                failures += 1
                continue
            try:
                os.symlink(rel_symlink(rel), src)
            except OSError as e:
                shutil.move(bak, src)
                print("错误：建链失败已回滚 %s/%s: %s" % (r["key"], rel, e), file=sys.stderr)
                failures += 1
                continue
            if not is_linked(src, rel):
                os.unlink(src)
                shutil.move(bak, src)
                print("错误：symlink 校验失败已回滚 %s/%s" % (r["key"], rel), file=sys.stderr)
                failures += 1
                continue
            print("MIGRATED %s/%s [%s] -> %s" % (r["key"], rel, kind, rel_symlink(rel)))
        flush_root(r, force=True)
    if archived:
        print("备份目录：%s" % archive)
    return 1 if failures else 0


def rollback(only_keys=None):
    flush_all(force=True)
    failures = 0
    for r in roots():
        if only_keys and r["key"] not in only_keys:
            continue
        for rel, kind in plan_targets(r):
            src = resolve_target(r, rel)
            back = backing_of(r, rel)
            if is_linked(src, rel):
                os.unlink(src)
            elif os.path.islink(src):
                print("错误：非本方案链接，跳过 %s" % src, file=sys.stderr)
                continue
            if kind in ("cache", "log"):
                # cache/log 无 backing：恢复为空真实目录（应用启动会重新生成缓存/日志）
                try:
                    os.makedirs(src, exist_ok=True)
                except OSError as e:
                    print("错误：重建目录失败 %s: %s" % (src, e), file=sys.stderr)
                    failures += 1
                continue
            restore_from = back
            if r["kind"] == "wechat" and not os.path.isdir(back):
                safe = rel.replace("/", "__")
                cands = sorted(
                    (p for p in __import__("glob").glob(
                        os.path.join(r["data_root"], ".wb_bak_" + safe + "_*")) if os.path.isdir(p)),
                    reverse=True)
                if cands:
                    restore_from = cands[0]
            if os.path.isdir(restore_from):
                if os.path.exists(src):
                    print("错误：目标已存在，拒绝覆盖 %s" % src, file=sys.stderr)
                    failures += 1
                    continue
                shutil.move(restore_from, src)
                print("RESTORED %s/%s" % (r["key"], rel))
        unmount_root(r)
    return 1 if failures else 0


def plan():
    state = read_state()
    run_map = identity_running_map(roots())
    out = []
    for r in roots():
        targets = plan_targets(r)
        linked = broken = 0
        for rel, _ in targets:
            src = resolve_target(r, rel)
            if is_linked(src, rel):
                if os.path.isdir(src):
                    linked += 1
                else:
                    broken += 1
        cur_mib, used_mib = mounted_stats(r["mount"]) if mounted(r["mount"]) else (0, 0)
        want = right_size_mib(used_mib, r["mib"]) if cur_mib else target_mib(r)
        out.append({
            "key": r["key"], "mib": r["mib"], "mount": r["mount"],
            "mounted": mounted(r["mount"]), "running": run_map.get(r["key"], False),
            "mounted_mib": cur_mib, "used_mib": used_mib, "target_mib": want,
            "reclaim_mib": max(0, cur_mib - want) if cur_mib else 0,
            "targets": len(targets), "linked": linked, "broken": broken,
            "last_flush": state.get(r["key"], {}).get("last_flush", 0),
        })
    print(json.dumps({"roots": out}, ensure_ascii=False, indent=2))
    return 0


def _ensure_cache_dirs(r):
    """重挂/缩容后修复指向内存盘但目标缺失的断链。

    cache/log 空盘起步：重建空目录；media（头像/表情/图片等）必须从磁盘 backing 回灌，
    否则只建空目录会让 QQ 头像、表情等用户数据消失（2026-12-26 头像不显示根因）。
    只处理“真实路径是规范 rel_symlink 指向内存盘、但目标目录缺失”的断链；不动未迁移目录。
    """
    if not mounted(r["mount"]):
        return 0
    entries = [(rel, kind, resolve_target(r, rel)) for rel, kind in plan_targets(r)]
    # plan_targets 会漏掉已迁走的符号链接（os.walk 不跟随、wx_filter_paths 过滤链接），
    # 必须再全量扫描断链，否则重挂/缩容后这些目录会永久悬空（QQ 头像、微信视频/表情）。
    seen = {rel for rel, _ in plan_targets(r)}
    base = r["data_root"]
    if os.path.isdir(base):
        for dp, dn, fn in os.walk(base, followlinks=False):
            for name in dn + fn:
                p = os.path.join(dp, name)
                if not os.path.islink(p) or os.path.isdir(p):
                    continue
                link = os.readlink(p)
                idx = link.find(".wx_ramdisk/")
                if idx < 0:
                    continue
                rel = link[idx + len(".wx_ramdisk/"):]
                if rel.startswith("appdata/"):
                    rel = APP_PREFIX + rel[len("appdata/"):]
                if not rel or rel in seen:
                    continue
                seen.add(rel)
                kind = "media" if os.path.isdir(backing_of(r, rel)) else "cache"
                entries.append((rel, kind, p))
    healed = 0
    for rel, kind, src in entries:
        if not os.path.islink(src):
            continue
        if ".wx_ramdisk" not in os.readlink(src):
            continue
        if os.path.isdir(src):
            continue
        ram = ram_of(r, rel)
        try:
            os.makedirs(os.path.dirname(ram), exist_ok=True)
            if kind == "media":
                back = backing_of(r, rel)
                if os.path.isdir(back):
                    os.makedirs(ram, exist_ok=True)
                    _copy_to_ram(back, ram)
            else:
                os.makedirs(ram, exist_ok=True)
        except OSError:
            continue
        if os.path.isdir(src):
            healed += 1
            log_throttled(("heal", r["key"], rel),
                          "HEAL_LINK %s/%s -> %s" % (r["key"], rel, os.readlink(src)))
    return healed


def _restore_from_backing(r):
    """把 backing 里的历史图片/视频回灌到已挂载内存卷；重建 cache/log 空目录保持链接有效。"""
    restored_bytes = 0
    _ensure_cache_dirs(r)
    for rel, kind in plan_targets(r):
        if kind != "media":
            continue  # cache/log 无 backing
        src = resolve_target(r, rel)
        back, ram = backing_of(r, rel), ram_of(r, rel)
        if not is_linked(src, rel) or _is_vram_link_target(r, rel, src):
            continue
        os.makedirs(os.path.dirname(ram), exist_ok=True)
        if os.path.isdir(back):
            sz = _tree_bytes(back)
            rc, _, _ = _copy_to_ram(back, ram)
            if rc == 0:
                restored_bytes += sz
    _record_backing(from_disk=restored_bytes)


def relink_backing_targets(r):
    """身份未运行时把指向物理 backing 的托管软链安全切回已挂载内存盘。

    仅处理当前卷已挂载、尚未运行的场景（运行中绝不改链）：media 先把 backing
    回灌内存盘再换相对软链；cache/log 重建空目录后换链。返回修复数量。
    """
    if not mounted(r["mount"]) or not os.path.isdir(r["data_root"]):
        return 0
    fixed = 0
    for rel, kind in plan_targets(r):
        src = resolve_target(r, rel)
        if not os.path.islink(src):
            continue
        back, ram = backing_of(r, rel), ram_of(r, rel)
        rp, brp = os.path.realpath(src), os.path.realpath(back)
        if not (rp == brp or rp.startswith(brp + os.sep)):
            continue
        try:
            os.makedirs(ram, exist_ok=True)
            if kind == "media" and os.path.isdir(back):
                rc, _, _ = _copy_to_ram(back, ram)
                if rc != 0:
                    continue
            os.unlink(src)
            os.symlink(os.path.relpath(ram, os.path.dirname(src)), src)
            fixed += 1
        except OSError:
            continue
    return fixed


def restore_root(r):
    """开机/掉盘自愈：按配置容量挂载并回灌历史图片/视频附件（cache/log 空盘起步）。

    挂载成功后把回退到 backing 的托管软链切回内存盘；挂载失败也必须保证 0 悬空，
    确保任何时刻微信/QQ 都能正常启动。
    """
    ok, why = mount_root(r, size_mib=target_mib(r))
    if not ok:
        log("MOUNT_FAIL %s %s" % (r["key"], why))
        n = heal_dangling_links(r)
        if n:
            log("HEAL_DANGLING %s %d" % (r["key"], n))
        return False
    n = relink_ram_links(r)
    if n:
        log("LINK_RELINK %s %d -> ram" % (r["key"], n))
    _restore_from_backing(r)
    left = len(dangling_links(r))
    if left:
        log("DANGLING_GUARD_RESTORE %s left=%d" % (r["key"], left))
    return left == 0


_SHARED_LSOF_CACHE = []


def _shared_lsof():
    """加载共享 lsof 快照模块（按 mtime 缓存）；失败返回 None（回退本模块原有 _run 调用，保持可测）。"""
    try:
        p = os.path.join(HERE, ".ram_lsof.py")
        st = os.stat(p)
        sig = (st.st_mtime_ns, st.st_size)
        if _SHARED_LSOF_CACHE and _SHARED_LSOF_CACHE[0] == sig:
            return _SHARED_LSOF_CACHE[1]
        spec = importlib.util.spec_from_file_location("wb_social_lsof", p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _SHARED_LSOF_CACHE[:] = [sig, mod]
        return mod
    except Exception:
        return None


def live_open_refs(mp):
    """统计挂载点内活跃打开/映射的常规文件引用。返回 (refs, pids)；None 表示检测不可用需保守禁止。"""
    if not os.path.isdir(mp):
        return 0, set()
    lf = _shared_lsof()
    if lf is not None:
        try:
            refs, pids = lf.reg_refs_under(mp)
            if refs is not None:
                return refs, pids
        except Exception:
            pass
    rc, out, err = _run(["/usr/sbin/lsof", "-F", "pftn", "+f", "--", mp], timeout=15)
    # lsof 在「0 个匹配 fd」时正常返回 rc=1 且 stdout/stderr 均空；
    # 只有非零退出且带错误输出（或无权限）才是检测不可用，不得把空闲卷误判为不可用。
    if rc not in (0, 1) or (rc == 1 and err and err.strip()):
        return None, set()
    prefixes = set()
    for base in (mp, os.path.realpath(mp)):
        prefixes.add(base)
        prefixes.add(base.rstrip(os.sep) + os.sep)
    refs, pids, pid, typ = 0, set(), "", ""
    for line in out.splitlines():
        if not line:
            continue
        tag, val = line[0], line[1:]
        if tag == "p":
            pid = val
        elif tag == "t":
            typ = val
        elif tag == "n" and typ == "REG":
            if val in prefixes or any(val.startswith(p) for p in prefixes if p.endswith(os.sep)):
                refs += 1
                if pid:
                    pids.add(pid)
    return refs, pids


def _copy_ram_tree(src, dst):
    """RAM→RAM 严格复制整卷内容；任何失败直接抛出，禁止带不完整副本切换。"""
    total = 0
    os.makedirs(dst, exist_ok=True)
    for name in os.listdir(src):
        if name in _FS_NOISE:
            continue
        sp, dp = os.path.join(src, name), os.path.join(dst, name)
        if os.path.isdir(sp) and not os.path.islink(sp):
            total += _copy_ram_tree(sp, dp)
        elif os.path.islink(sp):
            if os.path.lexists(dp):
                os.unlink(dp)
            os.symlink(os.readlink(sp), dp)
        else:
            shutil.copy2(sp, dp)
            total += os.path.getsize(dp)
    return total


def _attach_ram_at(r, size_mib, mp):
    """创建 ram 设备并挂载到指定目录，返回 (ok, dev, why)。"""
    os.makedirs(mp, exist_ok=True)
    sectors = int(size_mib) * 2048
    rc, out, err = _run(["/usr/bin/hdiutil", "attach", "-nomount", "ram://%d" % sectors])
    dev = ""
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("/dev/disk") and line[9:].isdigit():
            dev = line
            break
    if not dev:
        return False, "", "hdiutil attach failed: %s %s" % (err, out)
    for _ in range(15):
        rc2, _, _ = _run(["/usr/sbin/diskutil", "list", dev], timeout=3)
        if rc2 == 0:
            break
        time.sleep(0.3)
    rc2, _, err2 = _run(["/sbin/newfs_hfs", "-v", "WBRAM_" + r["key"], dev])
    if rc2 != 0:
        _run(["/usr/bin/hdiutil", "detach", dev, "-force"])
        return False, "", "newfs_hfs failed: %s" % err2
    # noowners：与分区卷一致，使 .Trashes 等隐藏目录可被用户态清理（QQ 回收站曾占满 19MiB）
    rc2, _, err2 = _run(["/sbin/mount", "-t", "hfs", "-o", "nobrowse,noowners", dev, mp])
    if rc2 != 0:
        _run(["/usr/bin/hdiutil", "detach", dev, "-force"])
        return False, "", "mount failed: %s" % err2
    _run(["/bin/chmod", "777", mp])
    _mark_no_index(mp)
    return True, dev, ""


def _media_backing_complete(r):
    """回写并逐目标校验 media backing；任一 rsync 失败或目标缺量都禁止 detach。"""
    flush_root(r, force=True)
    if _FLUSH_ERRORS.get(r["key"]):
        return False, 0
    media_rels = [rel for rel, kind in plan_targets(r) if kind == "media"]
    back_bytes = 0
    for rel in media_rels:
        rb = dir_size(ram_of(r, rel))
        bb = dir_size(backing_of(r, rel))
        back_bytes += bb
        if bb + 1048576 < rb:
            return False, back_bytes
    return True, back_bytes


def live_resize_root(r, want_mib):
    """在线换卷入口：高负载/跨守护互斥门控 + 内部实现（失败完整回滚）。"""
    if not _resize_load_ok():
        return False, "load %.1f too high" % _load_avg_1()
    mg = _mount_guard()
    fd = None
    if mg is not None:
        fd = mg.try_acquire("social:%s" % r.get("key"), base_dir=_mount_guard_base())
        if fd is None:
            return False, "mount op busy (another resize/hdiutil in progress)"
    try:
        return _live_resize_root_impl(r, want_mib)
    finally:
        if mg is not None and fd is not None:
            mg.release(fd)


def _live_resize_root_impl(r, want_mib):
    """运行中在线右调：仅 0 活跃 fd/mmap 时建新卷→RAM→RAM 复制→切挂载点，失败完整回滚。

    挂载点与所有托管软链保持不变，应用无感知；任何一步异常均恢复旧设备，0 悬空。
    """
    mp = r["mount"]
    if not mounted(mp):
        return False, "not mounted"
    cur, used = mounted_stats(mp)
    want = int(want_mib)
    if want == cur:
        return True, "unchanged"
    if want < SIZE_MIN_MIB or want > int(r["mib"]):
        return False, "out of range"
    if time.time() - _live_resize_at(r["key"]) < LIVE_RESIZE_COOLDOWN_SEC:
        return False, "cooldown"
    if time.time() - _last_any_resize_at() < SOCIAL_RESIZE_GLOBAL_COOLDOWN_SEC:
        return False, "global cooldown"
    if want > cur:
        ok_gate, ginfo = _growth_gate(want - cur)
        if not ok_gate:
            return False, "memory pressure blocked grow: %s" % (
                ginfo.get("reason") or "insufficient memory headroom")
    refs, pids = live_open_refs(mp)
    if refs is None:
        return False, "live refs=unknown (lsof unavailable)"
    if refs:
        return False, "live refs=%d pids=%s" % (refs, ",".join(sorted(pids)[:4]))
    if dangling_links(r):
        return False, "dangling before resize"
    old_dev = _ram_device_for(mp)
    tmp_mp = mp + "__live_resize"
    new_dev = ""
    old_mounted = True
    try:
        shutil.rmtree(tmp_mp, ignore_errors=True)
        ok, new_dev, why = _attach_ram_at(r, want, tmp_mp)
        if not ok:
            return False, why
        src_bytes = _tree_bytes(mp)
        copied = _copy_ram_tree(mp, tmp_mp)
        if copied + 1048576 < src_bytes:
            raise RuntimeError("copy incomplete %d < %d" % (copied, src_bytes))
        refs3, _ = live_open_refs(mp)
        if refs3 is None or refs3:
            raise RuntimeError("live refs appeared during copy")
        rc, _, err = _run(["/sbin/umount", mp], timeout=30)
        if rc != 0:
            raise RuntimeError("umount busy: %s" % err)
        old_mounted = False
        rc, _, err = _run(["/sbin/umount", tmp_mp], timeout=30)
        if rc != 0:
            raise RuntimeError("tmp umount failed: %s" % err)
        rc, _, err = _run(["/sbin/mount", "-t", "hfs", "-o", "nobrowse,noowners", new_dev, mp], timeout=30)
        if rc != 0 or not mounted(mp):
            raise RuntimeError("remount new failed: %s" % err)
        _run(["/bin/chmod", "777", mp])
        _mark_no_index(mp)
        if dangling_links(r):
            raise RuntimeError("dangling after resize")
        if old_dev:
            _run(["/usr/bin/hdiutil", "detach", old_dev, "-force"], timeout=20)
        _LIVE_RESIZE_AT[r["key"]] = time.time()
        _LAST_ANY_RESIZE[0] = time.time()
        _resize_state_save()
        log("LIVE_RESIZE %s %dMiB -> %dMiB (used %dMiB)" % (r["key"], cur, want, used))
        return True, "resized"
    except (OSError, RuntimeError) as e:
        # 回滚：优先恢复旧设备（未 detach），否则保持新卷在线，确保 mp 始终可用
        if old_dev and not old_mounted:
            rc, _, _ = _run(["/sbin/mount", "-t", "hfs", "-o", "nobrowse,noowners", old_dev, mp], timeout=30)
            if rc == 0 and mounted(mp):
                if new_dev:
                    _run(["/usr/bin/hdiutil", "detach", new_dev, "-force"], timeout=20)
                return False, "rollback: %s" % e
        if new_dev and mounted(tmp_mp):
            _run(["/sbin/umount", tmp_mp], timeout=20)
            _run(["/usr/bin/hdiutil", "detach", new_dev, "-force"], timeout=20)
        return False, str(e)
    finally:
        shutil.rmtree(tmp_mp, ignore_errors=True)


def detach_root(r, allow_running=False):
    """安全卸载社交卷；运行中默认拒绝，显式允许须 0 活跃 fd/mmap + 静默 + backing 完整。"""
    mp = r["mount"]
    if not mounted(mp):
        return True, "not mounted"
    if identity_running(r):
        if not allow_running:
            return False, "running"
        refs, pids = live_open_refs(mp)
        if refs is None or refs:
            return False, "live refs=%s" % (refs if refs is not None else "unknown")
        idle_sec, _ = _volume_fingerprint(mp)
        if idle_sec < SOCIAL_IDLE_MTIME_SEC:
            return False, "not idle"
    complete, _ = _media_backing_complete(r)
    if not complete:
        return False, "backing incomplete"
    if not unmount_root(r):
        return False, "unmount blocked or dangling"
    if identity_running(r):
        _LIVE_DETACH_AT[r["key"]] = time.time()
        log("LIVE_DETACH %s" % r["key"])
    return True, "detached"


def rebalance(only_keys=None, apply=False, allow_running=False):
    """按学习配额/实际占用右调已挂载容器内卷；allow_running 时仅 0 活跃引用在线换卷，失败回滚。"""
    out = []
    for r in roots():
        if only_keys and r["key"] not in only_keys:
            continue
        if not mounted(r["mount"]):
            continue
        if not _resize_load_ok():
            break  # 高负载时不做任何换卷式调容，避免系统卡顿
        # 刚做过在线调容的卷进入稳定期，禁止立刻 REBALANCE 缩回造成抖动
        if time.time() - _live_resize_at(r["key"]) < SOCIAL_RESIZE_SETTLE_SEC:
            continue
        cur, used = mounted_stats(r["mount"])
        lq, la = learned_quota(r)
        running = identity_running(r)
        active = bool(running) or (
            time.time() - _ACTIVE_SEEN_AT.get(r["key"], 0) < SOCIAL_ACTIVE_RECENT_SEC)
        afloor = active_floor_mib(r) if active else 0
        floor = max(afloor, mounted_pressure_floor_mib(r))
        real_need = right_size_mib(used, r["mib"], floor_mib=floor, active=active)
        if floor == 0:
            # 空闲身份：目标至少容纳历史水位与落在 backing 的 media，修复缩到 1MiB 后
            # 媒体长期留在 SSD、重启又无法在线扩容的陷阱。
            need_mib = max(real_need, int(round(learned_floor_mib(r))),
                           _learned_idle_baseline_mib(r), int(target_mib(r, used_mib=used)))
            if need_mib > cur:
                # 需要扩容但差值小于防抖门限时，至少补足门限，避免永远卡在 1MiB 不动作
                md0 = max(SOCIAL_RESIZE_MIN_DELTA_MIB,
                          int(cur * max(0.0, SOCIAL_RESIZE_MIN_RATIO - 1.0)))
                need_mib = max(need_mib, cur + md0)
            real_need = min(int(r["mib"]), max(SIZE_MIN_MIB, need_mib))
        if lq > 0 and la == "shrink":
            # 学习配额缩容不得小于真实占用 + 1MiB 护栏，也不得低于活跃保底
            want = max(real_need, min(lq, cur), floor)
        elif lq > 0 and la == "grow":
            # 学习配额扩容不得凭写热度脱离真实占用推高（与共享卷同口径，防振荡）
            want = max(min(lq, real_need), floor)
        else:
            want = real_need
        low_running = (running and cur > 0
                       and used <= max(SOCIAL_RUNNING_SHRINK_MAX_USED_MIB,
                                       cur * SOCIAL_RUNNING_SHRINK_MAX_RATIO))
        low_target = None
        if low_running:
            # 活跃卷极低利用（媒体已迁显存等）：按当前实际占用重算紧目标，忽略陈旧历史水位
            want_raw = used + max(float(SOCIAL_ACTIVE_MIN_MIB),
                                  float(used) * 0.30 + 8.0)
            step = 2 if want_raw <= 64 else 4
            low_target = int(((want_raw + step - 1) // step) * step)
            low_target = max(SOCIAL_ACTIVE_MIN_MIB, low_target)
            if low_target < want and low_target < cur:
                want = low_target
        item = {
            "key": r["key"], "current_mib": cur, "used_mib": used,
            "target_mib": want, "reclaim_mib": max(0, cur - want),
            "grow_mib": max(0, want - cur), "quota_action": la,
            "running": running, "applied": False,
        }
        out.append(item)
        if not apply or want == cur:
            continue
        delta = want - cur
        # 调容防抖门限：差异过小不换卷（避免 1/5/12MiB 级来回挂载卸载）
        min_delta = max(SOCIAL_RESIZE_MIN_DELTA_MIB,
                        int(cur * max(0.0, SOCIAL_RESIZE_MIN_RATIO - 1.0)))
        if running:
            if not allow_running:
                continue
            if delta < 0:
                # 运行中低利用卷允许在线缩容：必须无打开句柄（live_resize_root 内再校验）+ 短静默
                if not low_running:
                    item["error"] = "running shrink skipped"
                    continue
                idle_sec, _sig = _volume_fingerprint(r["mount"])
                if idle_sec < SOCIAL_RUNNING_SHRINK_IDLE_SEC:
                    item["error"] = "running shrink not idle (%.0fs)" % idle_sec
                    continue
            # 增长防抖只约束扩容；缩容增量为负，不能套用 grow hysteresis（否则运行中缩容
            # 永远被误判为 grow hysteresis 而无法执行，低利用卷长期空占真实内存）。
            if delta > 0 and delta < min_delta:
                item["error"] = "grow hysteresis"
                continue
            try:
                st = os.statvfs(r["mount"])
                free_ratio = (st.f_bavail * st.f_frsize) / max(1.0, st.f_blocks * st.f_frsize)
            except OSError:
                free_ratio = 1.0
            if free_ratio >= 0.25 and abs(delta) < max(16, int(cur * 0.5)):
                item["error"] = "headroom sufficient"
                continue
        else:
            if abs(delta) < min_delta:
                item["error"] = "resize hysteresis"
                continue
            if delta < 0:
                # 缩容前要求长时间静默；换卷只做 RAM→RAM 复制，不向真实盘回写/回灌
                idle_sec, _sig = _volume_fingerprint(r["mount"])
                if idle_sec < SOCIAL_SHRINK_MIN_IDLE_SEC:
                    item["error"] = "not idle (%.0fs)" % idle_sec
                    continue
        # 统一在线换卷（RAM→RAM 复制 + 原子切设备，不碰 backing/SSD，不切软链）：
        # 旧离线路径会先 flush 全量 media 到 SSD 再卸载重挂、回灌，既产生大量真实盘写
        # 又在 LINK_FALLBACK 窗口让运行中的微信/QQ 读到 SSD 并卡顿。
        ok, why = live_resize_root(r, want)
        if not ok:
            item["error"] = why
            log_throttled("live_resize_" + r["key"],
                          "LIVE_RESIZE_SKIP %s %s" % (r["key"], why), interval=1800)
            continue
        item["applied"] = True
        item["mode"] = "live"
        _LAST_ANY_RESIZE[0] = time.time()
        break  # 单轮最多一次调容，避免连续换卷拖慢系统
    return out


# P68：社交卷退出释放（身份进程已退出即无业务写入；连续 3 轮确认 + media backing 完整校验）
# 已退出身份的卷内缓存为可再生数据、media 有 backing，占用 <80% 均可回写并释放；
# mtime 静默仅作观测指标，不作为硬阻塞（守护自身清理/补链会碰文件使 mtime 持续刷新）。
SOCIAL_IDLE_RATIO = float(os.environ.get("WB_SOCIAL_RECLAIM_IDLE_RATIO", "0.80"))
SOCIAL_IDLE_MTIME_SEC = float(os.environ.get("WB_SOCIAL_RECLAIM_MTIME_IDLE_SEC", "120"))
SOCIAL_IDLE_ROUNDS = max(1, int(os.environ.get("WB_SOCIAL_RECLAIM_IDLE_ROUNDS", "3")))
# 退出后默认「缩到最小常驻」而不是整卷卸载：账号保持已加入/可读，避免 0 悬空与反复挂载振荡；
# 仅内存门控不允许保留最小卷时才整卷卸载并挂起，待内存恢复/应用启动自动重挂。
SOCIAL_IDLE_KEEP_MOUNTED = os.environ.get("WB_SOCIAL_IDLE_KEEP_MOUNTED", "1") != "0"
# 空闲账号预热挂载（按需最小容量）：让未运行分身也提前加入内存盘；受内存门控与预算约束。
SOCIAL_PREMOUNT = os.environ.get("WB_SOCIAL_PREMOUNT", "1") != "0"
SOCIAL_PREMOUNT_BUDGET_MIB = float(os.environ.get("WB_SOCIAL_PREMOUNT_BUDGET_MIB", "192"))
_SOCIAL_IDLE_ROUNDS = {}
_SOCIAL_SIGNATURES = {}
_SOCIAL_SUSPENDED = set()


def load_suspended():
    """跨进程共享已释放身份集合，避免 CLI 释放与守护重挂相互打架。"""
    try:
        with open(SUSPENDED_PATH, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, list):
            _SOCIAL_SUSPENDED.clear()
            _SOCIAL_SUSPENDED.update(str(x) for x in d)
    except Exception:
        pass
    return _SOCIAL_SUSPENDED


def save_suspended():
    try:
        os.makedirs(os.path.dirname(SUSPENDED_PATH), exist_ok=True)
        tmp = SUSPENDED_PATH + ".tmp.%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(sorted(_SOCIAL_SUSPENDED), f)
        os.replace(tmp, SUSPENDED_PATH)
    except OSError:
        pass


def suspend_key(key):
    if key not in _SOCIAL_SUSPENDED:
        _SOCIAL_SUSPENDED.add(key)
        save_suspended()


def resume_key(key):
    if key in _SOCIAL_SUSPENDED:
        _SOCIAL_SUSPENDED.discard(key)
        save_suspended()


def prune_suspended(known_keys):
    """移除已不存在的身份挂起键（防旧版本/测试遗留污染真实状态），返回被清理键。"""
    stale = sorted(set(_SOCIAL_SUSPENDED) - set(known_keys))
    if stale:
        _SOCIAL_SUSPENDED.difference_update(stale)
        save_suspended()
    return stale


load_suspended()


def _volume_fingerprint(path, max_files=300):
    """返回 (最近写入距今秒数, 路径/大小/mtime 摘要)，用于静默判定。"""
    now = time.time()
    latest = 0.0
    items = []
    count = 0
    for dp, _, names in os.walk(path, followlinks=False):
        for fn in names:
            p = os.path.join(dp, fn)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            latest = max(latest, st.st_mtime)
            items.append((os.path.relpath(p, path), int(st.st_size), int(st.st_mtime_ns)))
            count += 1
            if count >= max_files:
                break
        if count >= max_files:
            break
    if not items:
        return 1e9, "EMPTY"  # 空卷视为完全静默，不得返回 0 导致永远无法释放
    sig = hashlib.sha1(repr(sorted(items)).encode("utf-8")).hexdigest()[:16]
    if count >= max_files:
        return 0.0, sig  # 截断时未扫描文件可能活跃，保守判热
    return round(max(0.0, now - latest), 1), sig


def _shrink_idle_root(r, want):
    """把已退出身份的卷缩到目标容量：RAM→RAM 在线换卷，不向 SSD 回写/回灌。"""
    mp = r["mount"]
    cur, used = mounted_stats(mp)
    floor = max(active_floor_mib(r), mounted_pressure_floor_mib(r))
    want = max(int(want), floor)
    if want >= cur:
        return True, "floor=%dMiB" % floor if floor and want == floor else "noop"
    if not _resize_load_ok():
        return False, "load %.1f too high" % _load_avg_1()
    ok, why = live_resize_root(r, want)
    if not ok:
        log_throttled("offline_idle_" + r["key"],
                      "OFFLINE_RESIZE_SKIP %s %s" % (r["key"], why), interval=300)
        return False, why
    log("IDLE_SHRINK %s %dMiB -> %dMiB (used %dMiB)" % (r["key"], cur, want, used))
    return True, "shrunk"


def reclaim_idle_roots(apply=False):
    """身份退出后低载处理：默认缩到最小常驻（保持已加入内存盘）；内存紧张才整卷释放挂起。

    连续 3 轮确认 + media backing 完整校验；运行中身份仅 0 活跃引用在线缩容。
    """
    out = []
    for r in roots():
        key = r["key"]
        mp = r["mount"]
        if not mounted(mp):
            _SOCIAL_IDLE_ROUNDS.pop(key, None)
            _SOCIAL_SIGNATURES.pop(key, None)
            continue
        if identity_running(r):
            _SOCIAL_IDLE_ROUNDS.pop(key, None)
            _SOCIAL_SIGNATURES.pop(key, None)
            resume_key(key)
            # 运行中身份绝不缩容换卷（在线换卷需 umount/mount，是卡顿与回写来源），
            # 容量不足由 rebalance 的低余量扩容路径处理
            continue
        cur, used = mounted_stats(mp)
        if cur <= 0 or used / float(cur) >= SOCIAL_IDLE_RATIO:
            _SOCIAL_IDLE_ROUNDS.pop(key, None)
            _SOCIAL_SIGNATURES.pop(key, None)
            continue
        want = target_mib(r, used_mib=used)
        # 已缩到最小常驻：保持挂载不卸载、不重复回写，避免 mount/unmount 振荡
        if SOCIAL_IDLE_KEEP_MOUNTED and want >= cur and _growth_gate(SIZE_MIN_MIB)[0]:
            _SOCIAL_IDLE_ROUNDS.pop(key, None)
            _SOCIAL_SIGNATURES.pop(key, None)
            continue
        idle_sec, sig = _volume_fingerprint(mp)
        _SOCIAL_SIGNATURES[key] = sig
        rounds = _SOCIAL_IDLE_ROUNDS.get(key, 0) + 1
        _SOCIAL_IDLE_ROUNDS[key] = rounds
        item = {"key": key, "current_mib": cur, "used_mib": used,
                "idle_sec": idle_sec, "rounds": rounds, "reclaimed": False,
                "shrunk": False}
        if rounds < SOCIAL_IDLE_ROUNDS:
            out.append(item)
            continue
        if apply:
            keep = SOCIAL_IDLE_KEEP_MOUNTED and _growth_gate(SIZE_MIN_MIB)[0]
            if keep and want < cur:
                # 缩容前要求长时间静默 + 显著差异，避免刚退出就整卷换卷/回写造成卡顿与写盘
                idle_gate, _sig_g = _volume_fingerprint(mp)
                min_delta = max(SOCIAL_RESIZE_MIN_DELTA_MIB,
                                int(cur * max(0.0, SOCIAL_RESIZE_MIN_RATIO - 1.0)))
                if idle_gate < SOCIAL_SHRINK_MIN_IDLE_SEC or (cur - want) < min_delta:
                    item["error"] = "idle_gate idle=%.0fs delta=%d" % (idle_gate, cur - want)
                    out.append(item)
                    continue
                ok, why = _shrink_idle_root(r, want)
                if ok:
                    item["shrunk"] = True
                    item["freed_mib"] = cur - want
                    _SOCIAL_IDLE_ROUNDS.pop(key, None)
                    _SOCIAL_SIGNATURES.pop(key, None)
                else:
                    item["error"] = why
                out.append(item)
                continue
            flush_root(r, force=True)
            media_rels = [rel for rel, kind in plan_targets(r) if kind == "media"]
            back_bytes = sum(dir_size(backing_of(r, rel)) for rel in media_rels)
            ram_media = sum(dir_size(ram_of(r, rel)) for rel in media_rels)
            if back_bytes + 1048576 < ram_media:
                item["error"] = "backing incomplete"
                out.append(item)
                continue
            if unmount_root(r):
                _SOCIAL_IDLE_ROUNDS.pop(key, None)
                _SOCIAL_SIGNATURES.pop(key, None)
                suspend_key(key)
                item["reclaimed"] = True
                item["freed_mib"] = cur
                log("SOCIAL_RECLAIM %s %dMiB -> 0 (used %dMiB, idle_sec=%s, rounds=%d)"
                    % (key, cur, used, idle_sec, rounds))
            else:
                heal_dangling_links(r)
                item["error"] = "unmount blocked or dangling"
        out.append(item)
    return out


def premount_roots(apply=True, budget_mib=None):
    """内存感知预热挂载：让已启用但尚未运行的分身账号也提前加入内存盘。

    仅挂载有实际账号/启用目标且不在内存压力下的卷；每次最多新增 budget_mib 容量；
    默认按最小目标容量（32MiB 起）挂载，应用运行后再按真实占用在线扩容。
    """
    if not SOCIAL_PREMOUNT:
        return []
    rs = roots()
    out = []
    budget = SOCIAL_PREMOUNT_BUDGET_MIB if budget_mib is None else float(budget_mib)
    for r in rs:
        mp = r["mount"]
        if mounted(mp):
            continue
        if not os.path.isdir(r.get("data_root") or ""):
            continue
        try:
            if not user_dirs(r) or not plan_targets(r):
                continue
            want = max(SIZE_MIN_MIB, int(target_mib(r)))
        except Exception:
            continue
        if budget >= 0 and want > budget:
            out.append({"key": r["key"], "mounted": False, "mib": want, "reason": "premount budget"})
            continue
        ok, info = _growth_gate(want)
        if not ok:
            out.append({"key": r["key"], "mounted": False, "mib": want,
                        "reason": "memory pressure: %s" % (info.get("reason") or "")})
            continue
        if not apply:
            out.append({"key": r["key"], "mounted": False, "mib": want, "would_mount": True})
            continue
        if r["key"] in _SOCIAL_SUSPENDED:
            resume_key(r["key"])
        if restore_root(r):
            budget -= want
            log("SOCIAL_PREMOUNT %s %dMiB" % (r["key"], want))
            out.append({"key": r["key"], "mounted": True, "mib": want})
        else:
            out.append({"key": r["key"], "mounted": False, "mib": want,
                        "reason": "mount failed"})
    return out


def backoff_guard():
    """真实物理内存退避：CRITICAL 时强制回写，仅在应用未运行时卸载容器内卷。"""
    p = os.path.join(HERE, ".ram_learn.py")
    if not os.path.isfile(p):
        return {}
    try:
        spec = importlib.util.spec_from_file_location("wb_ram_learn_backoff", p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        b = mod.backoff_decision()
    except Exception as e:
        log("BACKOFF_ERR %r" % e)
        return {}
    if b.get("level") == "CRITICAL":
        flush_all(force=True)
        for r in roots():
            if not identity_running(r):
                if unmount_root(r):
                    suspend_key(r["key"])
                    log("BACKOFF_UNMOUNT %s" % r["key"])
    elif b.get("level") in ("CAUTION", "PRESSURE"):
        # 内存偏紧：离线卷与满足 0 活跃 fd/mmap 的运行中卷均按实际占用右调，释放预分配浪费
        lock = _apps.acquire_lock(STATE + ".lock")
        if lock:
            try:
                rebalance(apply=True, allow_running=True)
            finally:
                _apps.release_lock(lock)
    return b


def apply_learned_quotas():
    """按学习配额自动右调（运行中仅 0 活跃 fd/mmap 时在线缩容，不打断活进程）。"""
    pending = False
    for r in roots():
        if not mounted(r["mount"]):
            continue
        lq, la = learned_quota(r)
        if lq <= 0 or la not in ("shrink", "grow"):
            continue
        cur, _ = mounted_stats(r["mount"])
        if lq != cur:
            pending = True
            break
    if not pending:
        return []
    lock = _apps.acquire_lock(STATE + ".lock")
    if not lock:
        return []
    try:
        res = rebalance(apply=True, allow_running=True)
    finally:
        _apps.release_lock(lock)
    applied = [x["key"] for x in res if x.get("applied")]
    if applied:
        log("LEARN_QUOTA_APPLY %s" % ",".join(applied))
    return res


def daemon():
    lock = _apps.acquire_lock(STATE + ".daemon.lock")
    if not lock:
        return 0
    running = [True]
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, lambda *_: running.__setitem__(0, False))
    last_clean = 0.0
    last_fast = 0.0
    last_migrate = 0.0
    last_backoff = 0.0
    last_quota = 0.0
    last_media = 0.0
    last_smart = 0.0
    last_daily = ""
    last_reclaim = 0.0
    last_heal = 0.0
    last_container_heal = {}
    last_rebalance = 0.0
    last_premount = 0.0
    while running[0]:
        try:
            try:
                _mt = globals().get("_MEMTRIM_MOD")
                if _mt is None:
                    import importlib.util as _ilu
                    _sp = _ilu.spec_from_file_location("wb_memtrim", os.path.join(HERE, ".ram_memtrim.py"))
                    _mt = _ilu.module_from_spec(_sp)
                    _sp.loader.exec_module(_mt)
                    globals()["_MEMTRIM_MOD"] = _mt
                _mt.maybe()
                if _mt.should_recycle(56):
                    os._exit(0)
            except Exception:
                pass
            load_suspended()
            rs = roots()
            # 清理历史/测试遗留的未知 suspended 键，避免污染真实运行态判断
            prune_suspended({r["key"] for r in rs})
            exact_run = exact_running_map(rs)
            # 单轮只做一次进程快照（_proc_map 约 0.26s），同轮后续按需挂载复用同一结果；
            # 已释放身份再次精确运行：按精确多进程判据恢复挂载，避免反复重建振荡
            for r in rs:
                if r["key"] in _SOCIAL_SUSPENDED and exact_run.get(r["key"]):
                    resume_key(r["key"])
                    if restore_root(r):
                        log("SOCIAL_RESTORE %s" % r["key"])
            # 退出后静默 + 3 轮低载释放社交卷（与 P58 统一）；全量目录自愈降到 120s 一次，
            # 避免每 30s 遍历所有容器拖高 CPU（自愈不紧急，业务读写路径另有即时 0 悬空保护）
            now_t = time.time()
            if now_t - last_reclaim >= 30:
                last_reclaim = now_t
                do_heal = now_t - last_heal >= 120
                if do_heal:
                    last_heal = now_t
                for r in rs:
                    if do_heal:
                        n = heal_dangling_links(r)
                        if n:
                            log("HEAL_DANGLING %s %d" % (r["key"], n))
                        nd = heal_demote_dangling_links(r)
                        if nd:
                            log("HEAL_DEMOTE_DANGLING %s %d" % (r["key"], nd))
                        if time.time() - last_container_heal.get(r["key"], 0) >= 1800:
                            last_container_heal[r["key"]] = time.time()
                            hc = heal_container_demote_links(r)
                            if hc["restored"] or hc["removed"] or hc["freed"]:
                                log("HEAL_CONTAINER_DEMOTE %s restored=%d removed=%d freed=%.1fMiB"
                                    % (r["key"], hc["restored"], hc["removed"],
                                       hc["freed"] / 1048576.0))
                    if do_heal and not exact_run.get(r["key"]):
                        n4 = restore_disabled_targets(r)
                        if n4:
                            log("RESTORE_DISABLED %s %d -> physical" % (r["key"], n4))
                        n2 = reconcile_unmanaged(r)
                        if n2:
                            log("UNMANAGED_FALLBACK %s %d -> backing" % (r["key"], n2))
                        n3 = relink_backing_targets(r)
                        if n3:
                            log("RELINK_BACKING %s %d -> ram" % (r["key"], n3))
                reclaim_idle_roots(apply=True)
            # 每日自动清理（图片/视频/日志/磁盘可下载缓存）：按自然日一次，标记写内存盘 runtime
            today = time.strftime("%Y-%m-%d")
            if today != last_daily and daily_due(today):
                run_daily_clean()
                mark_daily(today)
                last_daily = today
            # 高频高水位保护：内存盘缓存/日志写满前按最旧删除（Chromium 网页缓存写速快）
            if time.time() - last_fast >= CACHE_CLEAN_INTERVAL:
                cleaned = clean_all_high_water()
                last_fast = time.time()
                # 突发写入应急：任何已挂载卷余量 <25% 立即触发在线右调/清理，
                # 不等 60s 常规 rebalance（应用已持有 fd 时越晚越无法在线换卷）。
                urgent = bool(cleaned) or any(
                    mounted(r["mount"]) and (lambda st: st.f_bavail * st.f_frsize < st.f_blocks * st.f_frsize * 0.25)(
                        os.statvfs(r["mount"]))
                    for r in rs if mounted(r["mount"]))
                if urgent:
                    lock = _apps.acquire_lock(STATE + ".lock")
                    if lock:
                        try:
                            rebalance(apply=True, allow_running=True)
                            last_rebalance = time.time()
                        finally:
                            _apps.release_lock(lock)
            # 应用退出后自动迁移：把未纳管的 cache/log 并入对应内存盘（运行中绝不改 symlink）
            if time.time() - last_migrate >= AUTO_MIGRATE_INTERVAL:
                keys = pending_migrate_keys()
                if keys:
                    lock = _apps.acquire_lock(STATE + ".lock")
                    if lock:
                        try:
                            migrate(only_keys=set(keys))
                        finally:
                            _apps.release_lock(lock)
                last_migrate = time.time()
            if time.time() - last_backoff >= 30:
                backoff_guard()
                last_backoff = time.time()
            if time.time() - last_quota >= 300:
                for r in roots():
                    if mounted(r["mount"]):
                        _ensure_cache_dirs(r)
                        recover_empty_targets(r)
                apply_learned_quotas()
                last_quota = time.time()
            # 运行中安全窗口右调：仅 0 活跃 fd/mmap 时在线换卷，释放运行中预占的富余容量
            if time.time() - last_rebalance >= 300:
                lock = _apps.acquire_lock(STATE + ".lock")
                if lock:
                    try:
                        rebalance(apply=True, allow_running=True)
                    finally:
                        _apps.release_lock(lock)
                last_rebalance = time.time()
            # 按需挂载：未挂载卷仅在该身份「精确运行」时创建 ram 设备，
            # 禁止因同应用其它实例运行而预分配全部身份卷（每个挂载即占满标称物理内存）。
            candidates = [r for r in rs if not mounted(r["mount"])
                          and r["key"] not in _SOCIAL_SUSPENDED]
            if candidates:
                for r in candidates:
                    if exact_run.get(r["key"]):
                        if time.time() - _LIVE_DETACH_AT.get(r["key"], 0) < LIVE_DETACH_COOLDOWN_SEC:
                            continue
                        restore_root(r)
            # 内存感知预热：让已启用的空闲分身也加入内存盘（最小容量，受门控/预算约束）；
            # 内存不足自动跳过，待内存恢复或应用启动时再挂载，避免高内存压力下雪上加霜。
            if time.time() - last_premount >= 60:
                last_premount = time.time()
                premount_roots(apply=True)
            for r in rs:
                if mounted(r["mount"]) and FLUSH_MODE == "writeback":
                    # manual（默认）不回写，仅写入内存盘；关机/手动 flush 强制回写
                    flush_root(r, force=False)
            if time.time() - last_smart >= SMART_TICK_INTERVAL:
                last_smart = time.time()
                try:
                    smart_flush_tick()
                except Exception as e:
                    log("SMART_WB_ERR %r" % e)
            if time.time() - last_clean >= CLEAN_INTERVAL:
                clean_all()
                last_clean = time.time()
            if time.time() - last_media >= MEDIA_CLEAN_INTERVAL:
                clean_all_media()
                last_media = time.time()
        except Exception as e:
            log("DAEMON_ERR %r" % e)
        for _ in range(max(1, int(TICK))):
            if not running[0]:
                break
            time.sleep(1)
    flush_all(force=True)
    _apps.release_lock(lock)
    return 0


def main():
    p = argparse.ArgumentParser()
    for flag in ("plan", "migrate", "rollback", "flush", "clean", "daemon", "status",
                 "rebalance", "clean-media", "daily-clean", "reclaim", "detach"):
        p.add_argument("--" + flag, action="store_true")
    p.add_argument("--force", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--only", default="")
    a = p.parse_args()
    only = set(x.strip() for x in a.only.split(",") if x.strip()) or None
    if a.plan or a.status:
        return plan()
    if a.rebalance:
        lock = _apps.acquire_lock(STATE + ".lock")
        if not lock:
            print("错误：另一实例正在迁移/回滚/右调", file=sys.stderr)
            return 1
        try:
            res = rebalance(only, apply=bool(a.apply) and not bool(a.dry_run),
                            allow_running=True)
        finally:
            _apps.release_lock(lock)
        print(json.dumps({"volumes": res,
                          "reclaim_mib": sum(x["reclaim_mib"] for x in res),
                          "applied": [x["key"] for x in res if x["applied"]]},
                         ensure_ascii=False, indent=2))
        return 0
    if a.detach:
        lock = _apps.acquire_lock(STATE + ".lock")
        if not lock:
            print("错误：另一实例正在迁移/回滚/右调", file=sys.stderr)
            return 1
        try:
            out = []
            for r in roots():
                if only and r["key"] not in only:
                    continue
                ok, why = detach_root(r, allow_running=bool(a.force))
                out.append({"key": r["key"], "ok": ok, "reason": why})
        finally:
            _apps.release_lock(lock)
        print(json.dumps({"volumes": out}, ensure_ascii=False, indent=2))
        return 0 if all(x["ok"] for x in out) else 1
    if a.migrate or a.rollback:
        lock = _apps.acquire_lock(STATE + ".lock")
        if not lock:
            print("错误：另一实例正在迁移/回滚", file=sys.stderr)
            return 1
        try:
            return migrate(only) if a.migrate else rollback(only)
        finally:
            _apps.release_lock(lock)
    if a.flush:
        # 手动/关机守护调用（ram_shutdown_guard 传 --flush 无 --force）：一律强制回写
        print("FLUSHED", flush_all(force=True))
        return 0
    if a.clean:
        print(json.dumps(clean_all(dry_run=a.dry_run), ensure_ascii=False))
        return 0
    if a.reclaim:
        print(json.dumps(reclaim_idle_roots(apply=bool(a.apply) and not bool(a.dry_run)),
                         ensure_ascii=False, indent=2))
        return 0
    if a.clean_media:
        print(json.dumps(clean_all_media(dry_run=a.dry_run), ensure_ascii=False))
        return 0
    if a.daily_clean:
        print(json.dumps(run_daily_clean(dry_run=a.dry_run), ensure_ascii=False))
        return 0
    if a.daemon:
        return daemon()
    p.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
