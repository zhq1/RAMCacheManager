#!/bin/bash
# 共享内存盘智能容量管理（Chrome 缓存 + 其它项目共用同一卷）
# 约束：
#   1) 容量档位按整卷实时占用/峰值 + 外部程序可用余量动态计算
#   2) Chrome 缓存上限 = 档位 - 其它项目峰值 - 预留空间，避免挤占其它项目
#   3) RAM disk 不能原地 resize；切盘时全量复制（含 Chrome Default），不丢数据
#   4) 扩容立即触发；收缩需连续 3 次低占用且不低于当前占用+余量目标（迟滞防抖）
#   5) 无法扩容且余量不足时，仅按 mtime 清理过期可再生缓存，不碰项目数据
#   6) 可用内存 < 2 GiB 时卸载回退；< 5 GiB 时只允许满足当前占用所需的最小档位
#   7) 高频可删数据（用户纳入日志 .log/.old.log，128MiB/48h）独立轮转，随时可执行、不绑 Chrome
#   8) 默认 Chrome 运行时不重建整卷（RAM 盘不能原地 resize），记录 pending_resize，退出边沿自动执行
#   9) 任何失败都保留旧盘并输出空值/旧值 → 调用方安全回退
# 用法：chrome_ram_disk.sh [ensure|trim|status|plan|port|clear]
set -u

# 任意电脑可移植：解析可用 Python 3（WB_RAM_PYTHON > Homebrew/框架/PATH > 系统 CLT）
# 跳过无 Command Line Tools 时的 /usr/bin/python3 占位（会弹安装提示且无法运行）
resolve_python() {
  local _p
  if [ -n "${WB_RAM_PYTHON:-}" ] && "${WB_RAM_PYTHON}" -c 'import sys; raise SystemExit(0 if sys.version_info[0] >= 3 else 1)' >/dev/null 2>&1; then
    echo "${WB_RAM_PYTHON}"; return 0
  fi
  for _p in /opt/homebrew/bin/python3 /usr/local/bin/python3 \
            /Library/Frameworks/Python.framework/Versions/Current/bin/python3 \
            "$(command -v python3 2>/dev/null || true)"; do
    [ -n "$_p" ] && [ -x "$_p" ] && [ "$_p" != "/usr/bin/python3" ] || continue
    "$_p" -c 'import sys; raise SystemExit(0 if sys.version_info[0] >= 3 else 1)' >/dev/null 2>&1 \
      && { echo "$_p"; return 0; }
  done
  if [ -x /usr/bin/python3 ] && { [ -x /Library/Developer/CommandLineTools/usr/bin/python3 ] \
       || /usr/bin/xcode-select -p >/dev/null 2>&1; } \
     && /usr/bin/python3 -c 'import sys; raise SystemExit(0 if sys.version_info[0] >= 3 else 1)' >/dev/null 2>&1; then
    echo /usr/bin/python3; return 0
  fi
  command -v python3 2>/dev/null || echo /usr/bin/python3
}
PY="$(resolve_python)"
RAM_HOME="${WB_RAM_HOME:-$HOME/Library/Application Support/RAMCacheManager}"
VOL="${WB_RAM_VOLUME_NAME:-RAMcache}"
MNT="${WB_RAM_MNT:-/Volumes/$VOL}"
export WB_RAM_MNT="$MNT"
# 高频可变日志独立卷：与默认 Chrome、共享卷重建/换链完全解耦
VOLATILE_VOL="${WB_RAM_VOLATILE_VOLUME:-WBVolatileLogs}"
# 挂载点放用户目录：/Volumes 为 root:wheel，普通权限无法创建挂载点（任意电脑无 sudo 可用）
VOLATILE_MNT="${WB_RAM_VOLATILE_MNT:-$RAM_HOME/WBVolatileLogs}"
VOLATILE_TIER_MIB="${WB_RAM_VOLATILE_TIER_MIB:-96}"
export WB_RAM_VOLATILE_MNT="$VOLATILE_MNT"
STATE="${WB_RAM_STATE_FILE:-$RAM_HOME/logs/chrome_ram_disk.state}"
# 学习状态与容量状态同目录；历史版本学习状态落 $RAM_HOME/日志，state 落 $RAM_HOME/logs，
# 目录分裂导致默认路径读不到学习状态（boost/配额/内存压力退避全部静默失效），
# 这里按「显式环境变量 > state 同目录 > 日志 > logs」解析第一个可读文件。
_learn_state_default() {
  local c
  for c in "$(dirname "$STATE")/ram_learn.state" "$RAM_HOME/日志/ram_learn.state" "$RAM_HOME/logs/ram_learn.state"; do
    [ -r "$c" ] && { echo "$c"; return 0; }
  done
  echo "$(dirname "$STATE")/ram_learn.state"
}
LEARN_STATE="${WB_RAM_LEARN_STATE:-$(_learn_state_default)}"
LOG="$RAM_HOME/logs/chrome_ram_disk.log"
# 自身运行日志有界：超过 8MiB 按 UTF-8 行边界保留尾部 4MiB，避免长期单调增长
LOG_MAX_BYTES="${WB_RAM_CHROME_LOG_MAX_BYTES:-8388608}"
LOG_KEEP_BYTES="${WB_RAM_CHROME_LOG_KEEP_BYTES:-4194304}"
DEFAULT_DIR="$HOME/Library/Application Support/Google/Chrome"
TIER_STEP_MIB="${WB_RAM_TIER_STEP_MIB:-8}"   # 自适应档位的最大步长上限
TIER_MIN_MIB="${WB_RAM_TIER_MIN_MIB:-1}"
HEADROOM_MIB="${WB_RAM_HEADROOM_MIB:-1}"
CHROME_CACHE_MIN_MIB=48
# 安全余量：动态扩缩/清理都必须给外部程序留下可写空间，杜绝 100% 写满导致 ENOSPC。
# 硬下限 8MiB + 有效峰值 5% 取大（80MiB 小卷至少 8MiB，1.4GiB 大卷约 70MiB）；
# 余量低于目标时 ensure 会清理过期可再生缓存并推进扩容，不再紧贴 1MiB 把卷写满。
FREE_RESERVE_MIB="${WB_RAM_FREE_RESERVE_MIB:-8}"
FREE_RATIO_PCT="${WB_RAM_FREE_RATIO_PCT:-5}"
LOW_STREAK_NEED="${WB_RAM_LOW_STREAK_NEED:-3}"
# 降档方向一致性窗口：期望目标变动超过该幅度才视为「占用趋势反转」并清零累计，
# 避免可用内存抖动让期望档位在相邻档位间来回翻转时，累计计数每轮归零而永不达标。
SHRINK_DIR_MIB="${WB_RAM_SHRINK_DIR_MIB:-8}"
# 降档防回弹窗口：缩容后该窗口内禁止把卷再扩回「不大于刚缩掉的旧容量」，
# 避免「缩容释放内存 → 期望档位回升 → 再次扩容」的周期性整卷重建。
SHRINK_BOUNCE_S="${WB_RAM_SHRINK_BOUNCE_S:-1800}"
CLEAN_MAX_AGE_HOURS="${WB_RAM_CLEAN_MAX_AGE_HOURS:-24}"
LEARN_BOOST_MIB=0
LEARN_CAP_MIB=0
LEARN_READ=0
LEARN_QUOTA_TARGET_MIB=0
LEARN_QUOTA_ACTION="keep"
BACKOFF_LEVEL="NORMAL"

# 读取自学习决策（写热扩容 + 全局物理内存预算上限 + 空间-时间配额）；缺失/损坏一律 0，不改既有策略
read_learn() {
  LEARN_BOOST_MIB=0
  LEARN_CAP_MIB=0
  LEARN_READ=0
  LEARN_QUOTA_TARGET_MIB=0
  LEARN_QUOTA_ACTION="keep"
  BACKOFF_LEVEL="NORMAL"
  [ "${WB_RAM_LEARN:-1}" = "1" ] || return 0
  [ -r "$LEARN_STATE" ] || return 0
  local out
  out="$("$PY" -B - "$LEARN_STATE" <<'PY' 2>/dev/null
import json, sys
try:
    d = json.load(open(sys.argv[1], encoding="utf-8"))
    b = d.get("backoff", {}) if isinstance(d, dict) else {}
    print("1 %s %s %s %s %s" % (
        max(0, int(d.get("learn_boost_mib", 0) or 0)),
        max(0, int(d.get("backoff_cap_mib", 0) or 0)),
        str(b.get("level", "NORMAL")),
        max(0, int(d.get("quota_shared_target_mib", 0) or 0)),
        str(d.get("quota_shared_action", "keep"))))
except Exception:
    print("0 0 0 NORMAL 0 keep")
PY
)"
  set -- $out
  LEARN_READ="${1:-0}"
  LEARN_BOOST_MIB="$(mib_or_zero "${2:-0}")"
  LEARN_CAP_MIB="$(mib_or_zero "${3:-0}")"
  BACKOFF_LEVEL="${4:-NORMAL}"
  LEARN_QUOTA_TARGET_MIB="$(mib_or_zero "${5:-0}")"
  LEARN_QUOTA_ACTION="${6:-keep}"
  # 非 NORMAL 时学习扩容一律失效，避免压力期虚增档位
  [ "$BACKOFF_LEVEL" = "NORMAL" ] || LEARN_BOOST_MIB=0
  [ "$BACKOFF_LEVEL" = "NORMAL" ] || LEARN_QUOTA_ACTION="hold"
}

log() {
  mkdir -p "$(dirname "$LOG")" 2>/dev/null || true
  printf '[%s] %s\n' "$(date '+%F %T')" "$*" >> "$LOG" 2>/dev/null || true
  local sz
  sz="$(/usr/bin/stat -f%z "$LOG" 2>/dev/null || echo 0)"
  if [ "${sz:-0}" -ge "$LOG_MAX_BYTES" ]; then
    python3 -B -c '
import os, sys
p, keep = sys.argv[1], max(0, int(sys.argv[2]))
with open(p, "rb") as f:
    f.seek(0, os.SEEK_END)
    end = f.tell()
    f.seek(max(0, end - keep))
    tail = f.read()
nl = tail.find(b"\n")
if nl >= 0:
    tail = tail[nl + 1:]
tmp = p + ".wb_rotate.%d" % os.getpid()
with open(tmp, "wb") as f:
    f.write(tail)
os.replace(tmp, p)
' "$LOG" "$LOG_KEEP_BYTES" 2>/dev/null || true
  fi
}

mib_or_zero() {
  case "${1:-}" in ''|*[!0-9]*) echo 0 ;; *) echo "$1" ;; esac
}

# 自适应档位：小卷 1MiB 起（缓存 <1MiB 的程序不浪费），随需求增大逐级放宽到 TIER_STEP_MIB 上限
adaptive_step_mib() {
  local n="$1" s=1
  [ "$n" -gt 16 ] && s=2
  [ "$n" -gt 64 ] && s=4
  [ "$n" -gt 256 ] && s=8
  [ "$n" -gt 1024 ] && s=16
  [ "$s" -gt "$TIER_STEP_MIB" ] && s="$TIER_STEP_MIB"
  echo "$s"
}

ceil_tier() {
  local need="$1" step
  [ "$need" -le 0 ] && { echo 0; return 0; }
  step="$(adaptive_step_mib "$need")"
  echo $((((need + step - 1) / step) * step))
}

read_state() {
  PEAK_TOTAL_MIB=0
  PEAK_OTHER_MIB=0
  PEAK_MIB=0
  CUR_TOTAL_MIB=0
  CUR_OTHER_MIB=0
  LOW_STREAK=0
  PENDING_RESIZE=0
  STATE_RESET=0
  SHRINK_DIR=0
  SHRINK_TARGET=0
  SHRINK_MOUNT=0
  LAST_RESIZE_TS=0
  LAST_SHRINK_FROM_MIB=0
  local day recorded v
  day="$(date '+%F')"
  if [ -r "$STATE" ]; then
    v="$(awk -F= '/^peak_total_mib=/{print $2; exit}' "$STATE" 2>/dev/null)"
    if [ -z "$v" ]; then
      v="$(awk -F= '/^peak_mib=/{print $2; exit}' "$STATE" 2>/dev/null)"
    fi
    PEAK_TOTAL_MIB="$(mib_or_zero "$v")"
    PEAK_OTHER_MIB="$(mib_or_zero "$(awk -F= '/^peak_other_mib=/{print $2; exit}' "$STATE" 2>/dev/null)")"
    LOW_STREAK="$(mib_or_zero "$(awk -F= '/^low_streak=/{print $2; exit}' "$STATE" 2>/dev/null)")"
    PENDING_RESIZE="$(mib_or_zero "$(awk -F= '/^pending_resize=/{print $2; exit}' "$STATE" 2>/dev/null)")"
    SHRINK_DIR="$(mib_or_zero "$(awk -F= '/^shrink_dir=/{print $2; exit}' "$STATE" 2>/dev/null)")"
    SHRINK_TARGET="$(mib_or_zero "$(awk -F= '/^shrink_target_mib=/{print $2; exit}' "$STATE" 2>/dev/null)")"
    SHRINK_MOUNT="$(mib_or_zero "$(awk -F= '/^shrink_mount_mib=/{print $2; exit}' "$STATE" 2>/dev/null)")"
    LAST_RESIZE_TS="$(mib_or_zero "$(awk -F= '/^last_resize_ts=/{print $2; exit}' "$STATE" 2>/dev/null)")"
    LAST_SHRINK_FROM_MIB="$(mib_or_zero "$(awk -F= '/^last_shrink_from_mib=/{print $2; exit}' "$STATE" 2>/dev/null)")"
    recorded="$(awk -F= '/^peak_date=/{print $2; exit}' "$STATE" 2>/dev/null)"
    # 跨日不把旧峰值永久固化：峰值回落到当天当前占用
    if [ "$recorded" != "$day" ]; then
      STATE_RESET=1
    fi
  fi
  # 测试/外部注入优先，便于容量矩阵验证，不触碰真实 state
  [ -n "${WB_RAM_PEAK_TOTAL_MIB:-}" ] && PEAK_TOTAL_MIB="$(mib_or_zero "$WB_RAM_PEAK_TOTAL_MIB")"
  [ -n "${WB_RAM_PEAK_OTHER_MIB:-}" ] && PEAK_OTHER_MIB="$(mib_or_zero "$WB_RAM_PEAK_OTHER_MIB")"
  [ -n "${WB_RAM_LOW_STREAK:-}" ] && LOW_STREAK="$(mib_or_zero "$WB_RAM_LOW_STREAK")"
  [ -n "${WB_RAM_SHRINK_DIR:-}" ] && SHRINK_DIR="$(mib_or_zero "$WB_RAM_SHRINK_DIR")"
  [ -n "${WB_RAM_SHRINK_TARGET_MIB:-}" ] && SHRINK_TARGET="$(mib_or_zero "$WB_RAM_SHRINK_TARGET_MIB")"
  [ -n "${WB_RAM_SHRINK_MOUNT_MIB:-}" ] && SHRINK_MOUNT="$(mib_or_zero "$WB_RAM_SHRINK_MOUNT_MIB")"
  [ -n "${WB_RAM_LAST_RESIZE_TS:-}" ] && LAST_RESIZE_TS="$(mib_or_zero "$WB_RAM_LAST_RESIZE_TS")"
  [ -n "${WB_RAM_LAST_SHRINK_FROM_MIB:-}" ] && LAST_SHRINK_FROM_MIB="$(mib_or_zero "$WB_RAM_LAST_SHRINK_FROM_MIB")"
  PEAK_MIB="$PEAK_TOTAL_MIB"
}

write_state() {
  mkdir -p "$(dirname "$STATE")" 2>/dev/null || true
  printf 'peak_mib=%s\npeak_total_mib=%s\npeak_other_mib=%s\nlow_streak=%s\npending_resize=%s\nshrink_dir=%s\nshrink_target_mib=%s\nshrink_mount_mib=%s\nlast_resize_ts=%s\nlast_shrink_from_mib=%s\npeak_date=%s\nupdated=%s\n' \
    "$PEAK_TOTAL_MIB" "$PEAK_TOTAL_MIB" "$PEAK_OTHER_MIB" "$LOW_STREAK" "$PENDING_RESIZE" \
    "$SHRINK_DIR" "$SHRINK_TARGET" "$SHRINK_MOUNT" \
    "${LAST_RESIZE_TS:-0}" "${LAST_SHRINK_FROM_MIB:-0}" \
    "$(date '+%F')" "$(date '+%F %T')" \
    > "$STATE" 2>/dev/null || true
}

# 有效峰值：实时占用驱动，历史峰值不再抬高当前档位；
# 未读取当前占用（CUR_TOTAL_MIB=0，如只读 plan/测试注入）时保持原值。
peak_eff_mib() {
  if [ "$CUR_TOTAL_MIB" -le 0 ]; then
    echo "$PEAK_TOTAL_MIB"
    return 0
  fi
  if [ "$PEAK_TOTAL_MIB" -gt "$CUR_TOTAL_MIB" ]; then
    echo "$CUR_TOTAL_MIB"
  else
    echo "$PEAK_TOTAL_MIB"
  fi
}

# 外部程序可见的可用余量目标：硬下限与有效峰值占比取大
free_target_mib() {
  local by_ratio peak_eff
  peak_eff="$(peak_eff_mib)"
  by_ratio=$((peak_eff * FREE_RATIO_PCT / 100))
  if [ "$by_ratio" -gt "$FREE_RESERVE_MIB" ]; then
    echo "$by_ratio"
  else
    echo "$FREE_RESERVE_MIB"
  fi
}

# 当前整卷占用与 Chrome 占用；其它项目占用 = 整卷 - Default
current_usage_mib() {
  CUR_TOTAL_MIB=0
  CUR_OTHER_MIB=0
  # 测试/外部注入优先，便于实时占用驱动的容量矩阵验证
  if [ -n "${WB_RAM_CUR_TOTAL_MIB:-}" ]; then
    CUR_TOTAL_MIB="$(mib_or_zero "$WB_RAM_CUR_TOTAL_MIB")"
    return 0
  fi
  [ -d "$MNT" ] || return 0
  # 仅统计实际挂载的 RAM 卷；普通目录不得误读宿主磁盘占用
  mount | grep -q " on $MNT " || return 0
  local kb chrome_kb
  # df 第 3 列才是 Used；第 2 列是卷总容量
  kb="$(df -k "$MNT" 2>/dev/null | awk 'NR==2{print $3}')"
  CUR_TOTAL_MIB="$(mib_or_zero "$kb")"
  CUR_TOTAL_MIB=$((CUR_TOTAL_MIB / 1024)) 2>/dev/null || CUR_TOTAL_MIB=0
  chrome_kb="$(du -sk "$MNT/Default" 2>/dev/null | awk '{print $1}')"
  chrome_kb="$(mib_or_zero "$chrome_kb")"
  CUR_OTHER_MIB=$((CUR_TOTAL_MIB - chrome_kb / 1024))
  [ "$CUR_OTHER_MIB" -lt 0 ] && CUR_OTHER_MIB=0
}

sample_peak() {
  current_usage_mib
  if [ "${STATE_RESET:-0}" = "1" ]; then
    PEAK_TOTAL_MIB="$CUR_TOTAL_MIB"
    PEAK_OTHER_MIB="$CUR_OTHER_MIB"
  else
    [ "$CUR_TOTAL_MIB" -gt "$PEAK_TOTAL_MIB" ] && PEAK_TOTAL_MIB="$CUR_TOTAL_MIB"
    [ "$CUR_OTHER_MIB" -gt "$PEAK_OTHER_MIB" ] && PEAK_OTHER_MIB="$CUR_OTHER_MIB"
  fi
  PEAK_MIB="$PEAK_TOTAL_MIB"
}

# 余量低于目标即清理过期可再生缓存（不再等到容量上限/内存紧张才清理，
# 否则扩容被运行中程序占用阻塞时 80MiB 卷会被写满到 ENOSPC）。
smart_clean() {
  local avail="$1" phys="$2" mounted="$3" cleaner max free_kb free_now target out deleted freed
  cleaner="$ROOT/Engine/.ram_cache_clean.py"
  [ -x "$cleaner" ] && [ -d "$MNT" ] || return 0
  max="$(max_tier_mib "$phys")"
  free_kb="$(df -k "$MNT" 2>/dev/null | awk 'NR==2{print $4}')"
  free_now=$(( $(mib_or_zero "$free_kb") / 1024 ))
  target="$(free_target_mib)"
  [ "$free_now" -ge "$target" ] && return 0
  case "$BACKOFF_LEVEL" in PRESSURE|CRITICAL) CLEAN_MAX_AGE_HOURS=1 ;; esac
  # 余量已低于目标一半：加速回收 1 小时以上可再生缓存，避免继续滑向写满
  if [ "$free_now" -le $((target / 2)) ] && [ "$CLEAN_MAX_AGE_HOURS" -gt 1 ] 2>/dev/null; then
    CLEAN_MAX_AGE_HOURS=1
  fi
  out="$("$PY" -B "$cleaner" --mnt "$MNT" --reserve-mib "$target" \
          --max-age-hours "$CLEAN_MAX_AGE_HOURS" 2>/dev/null)" || return 0
  deleted="$(printf '%s' "$out" | "$PY" -c 'import sys,json;print(json.load(sys.stdin).get("deleted_files",0))' 2>/dev/null || echo 0)"
  freed="$(printf '%s' "$out" | "$PY" -c 'import sys,json;print(json.load(sys.stdin).get("freed_mib",0))' 2>/dev/null || echo 0)"
  [ "$deleted" -gt 0 ] && log "智能清理过期缓存：删除 ${deleted} 个文件，释放 ${freed} MiB（余量目标 ${target} MiB）"
  return 0
}

# 清理旧版布局残留：$MNT/Apps 下确无引用且超过 24h 无写入的历史副本（迁到分区后遗留，
# 曾占用共享卷约 49MiB 导致 80MiB 卷 100% 写满）。只删确实无人引用的普通目录，不碰软链与当前目标。
# 活跃性保护（目录/子目录/文件/软链 lstat mtime）与托管键保护（配置/ram_apps 状态登记的键）避免误删活跃目录；
# 判定与删除在同一 Python 子进程内完成，消除 plan→rm 的 TOCTOU。
purge_legacy_shared_apps() {
  local apps="$MNT/Apps" out e removed=0 freed_kb=0 kb
  [ -d "$apps" ] || return 0
  out="$("$PY" -B - "$apps" <<'PYREF' 2>/dev/null
import json, os, shutil, stat, sys, time
apps = sys.argv[1]
home = os.path.expanduser("~")
ram_home = os.environ.get("WB_RAM_HOME", os.path.join(home, "Library/Application Support/RAMCacheManager"))
refs, keys = set(), set()
idx, st = {}, {}
try:
    idx = json.load(open(os.path.join(ram_home, "partition_index.json"), encoding="utf-8"))
except Exception:
    pass
try:
    st = json.load(open(os.path.join(ram_home, "settings.json"), encoding="utf-8"))
except Exception:
    pass
if isinstance(idx, dict):
    target_map = idx.get("targets") if isinstance(idx.get("targets"), dict) else {}
    keys.update(str(k) for k in target_map.keys())
    for e in target_map.values():
        if isinstance(e, dict) and e.get("src"):
            p = os.path.expanduser(str(e["src"]))
            if os.path.islink(p):
                refs.add(os.path.realpath(p))
            if e.get("dest"):
                keys.add(os.path.basename(str(e["dest"])))
if isinstance(st, dict):
    uf = st.get("user_folders") if isinstance(st.get("user_folders"), dict) else {}
    keys.update(str(k) for k in uf.keys())
    for meta in uf.values():
        if isinstance(meta, dict) and meta.get("path"):
            p = os.path.expanduser(str(meta["path"]))
            if os.path.islink(p):
                refs.add(os.path.realpath(p))
# ram_apps 状态中登记的活跃键（兼容中文日志目录与独立 state 文件）
state_files = ["logs/ram_apps.state", "日志/ram_apps.state", "ram_apps_state.json"]
env_state = os.environ.get("WB_RAM_APPS_STATE")
if env_state:
    state_files.insert(0, env_state)
for rel in state_files:
    try:
        d = json.load(open(rel if os.path.isabs(rel) else os.path.join(ram_home, rel), encoding="utf-8"))
    except Exception:
        continue
    containers = [d] if isinstance(d, dict) else []
    if isinstance(d, dict):
        containers += [d.get(k) for k in ("targets", "links", "active", "apps", "volumes")]
    for c in containers:
        if isinstance(c, dict):
            keys.update(str(k) for k in c.keys())
            for v in c.values():
                if isinstance(v, dict) and v.get("key"):
                    keys.add(str(v["key"]))
    if isinstance(d, dict):
        for k in ("active_keys", "keys", "managed_keys"):
            v = d.get(k)
            if isinstance(v, (list, tuple, dict)):
                keys.update(str(x) for x in v)
    elif isinstance(d, list):
        for x in d:
            if isinstance(x, dict):
                for k in ("key", "name", "id"):
                    if x.get(k):
                        keys.add(str(x[k]))
cutoff = time.time() - 86400.0

def recent(p):
    try:
        return os.lstat(p).st_mtime >= cutoff
    except OSError:
        return False

def protected_base(base):
    short = base
    for prefix in ("user_auto_", "user_", "dev_auto_", "dev_"):
        if short.startswith(prefix):
            short = short[len(prefix):]
            break
    return (base in keys or short in keys or
            ("user_auto_" + short) in keys or ("user_" + short) in keys)

try:
    names = sorted(os.listdir(apps))
except OSError:
    names = []
for base in names:
    e = os.path.join(apps, base)
    try:
        if os.path.islink(e) or not os.path.isdir(e):
            continue
        if os.path.realpath(e) in refs or protected_base(base):
            continue
        # 活跃性保护：目录自身、子目录、普通文件与符号链接的 lstat mtime 均在 24h 前才可回收
        active, total = recent(e), 0
        for dp, dirs, fn in os.walk(e, followlinks=False):
            for d in dirs:
                if recent(os.path.join(dp, d)):
                    active = True
                    break
            if active:
                break
            for name in fn:
                p = os.path.join(dp, name)
                try:
                    s = os.lstat(p)
                except OSError:
                    continue
                if stat.S_ISREG(s.st_mode):
                    total += s.st_size
                if s.st_mtime >= cutoff:
                    active = True
                    break
            if active:
                break
        if active:
            continue
        # 删除前同一进程内二次复核引用与托管键，随后立即删除（无 plan→rm 时间窗）
        if os.path.islink(e) or not os.path.isdir(e) or os.path.realpath(e) in refs or protected_base(base):
            continue
        shutil.rmtree(e, ignore_errors=True)
        if not os.path.lexists(e):
            print("%d\t%s" % (total // 1024, e))
    except OSError:
        continue
PYREF
)"
  if [ -n "$out" ]; then
    while IFS=$'\t' read -r kb e; do
      [ -n "$e" ] || continue
      removed=$((removed + 1))
      freed_kb=$((freed_kb + $(mib_or_zero "${kb:-0}")))
      log "清理旧版共享卷 Apps 残留：移除 ${e}，释放 $((kb / 1024)) MiB"
    done <<< "$out"
  fi
  rmdir "$apps" 2>/dev/null || true
  if [ "$removed" -gt 0 ]; then
    log "清理旧版共享卷 Apps 残留：合计移除 ${removed} 个无引用目录，释放 $((freed_kb / 1024)) MiB"
  fi
  return 0
}

# 独立可变区轮转：用户纳入的混合目录只轮转 .log/.old.log（128 MiB / 48h）。
# 与 Chrome 进程、共享卷重建/换链完全解耦：任意时刻可执行，不关闭任何程序。
VOLATILE_MAX_MIB="${WB_RAM_VOLATILE_LOG_MAX_MIB:-128}"
VOLATILE_MAX_AGE_HOURS="${WB_RAM_VOLATILE_LOG_MAX_AGE_HOURS:-48}"

mounted_volume_dev() {
  local m="$1" line
  while read -r line; do
    case "$line" in
      *" on ${m} ("*) echo "${line%% on *}"; return 0 ;;
    esac
  done < <(/sbin/mount)
  echo ""
}

# 是否仍有目录需要易失日志卷：已链到该卷的 user folder 或共享卷 Apps/user_auto_* 待切换
volatile_volume_needed() {
  "$PY" -B -c '
import json, os
home = os.path.expanduser("~")
mnt = os.path.realpath(os.environ.get("WB_RAM_MNT", "/Volumes/RAMcache"))
v = os.path.realpath(os.environ.get("WB_RAM_VOLATILE_MNT", ""))
ram_home = os.environ.get("WB_RAM_HOME", os.path.join(home, "Library/Application Support/RAMCacheManager"))
try:
    d = json.load(open(os.path.join(ram_home, "settings.json"), encoding="utf-8"))
except Exception:
    raise SystemExit(1)
for fid, meta in (d.get("user_folders") or {}).items():
    if not isinstance(meta, dict) or not meta.get("enabled"):
        continue
    s = os.path.abspath(os.path.expanduser(str(meta.get("path") or "")))
    if not os.path.islink(s):
        continue
    rp = os.path.realpath(s)
    if v and (rp == v or rp.startswith(v + os.sep)):
        raise SystemExit(0)
    if rp.startswith(mnt + os.sep + "Apps/user_auto_"):
        raise SystemExit(0)
raise SystemExit(1)
' 2>/dev/null
}

ensure_volatile_volume() {
  local dev sectors
  guard_duplicate_mounts || return 1
  [ -n "$(mounted_volume_dev "$VOLATILE_MNT")" ] && return 0
  # 高频日志已迁至显存卷且无待切换目录时不再空占固定 96MiB 内存卷（自动收缩至 0）
  if [ "${WB_RAM_VOLATILE_FORCE:-0}" != "1" ] && ! volatile_volume_needed; then
    return 0
  fi
  sectors=$((VOLATILE_TIER_MIB * 2048))
  dev="$(hdiutil attach -nomount "ram://$sectors" 2>&1 | awk '/\/dev\/disk[0-9]/{print $1; exit}')"
  [ -n "$dev" ] || { log "独立可变卷挂载失败：hdiutil 未返回设备"; return 1; }
  if ! /sbin/newfs_hfs -v "$VOLATILE_VOL" "$dev" >/dev/null 2>&1; then
    hdiutil detach "$dev" >/dev/null 2>&1 || true
    return 1
  fi
  mkdir -p "$VOLATILE_MNT" 2>/dev/null || true
  if /sbin/mount -t hfs -o nobrowse,noowners "$dev" "$VOLATILE_MNT" 2>/dev/null; then
    : > "$VOLATILE_MNT/.metadata_never_index" 2>/dev/null || true
  mkdir -p "$VOLATILE_MNT/.fseventsd" 2>/dev/null && : > "$VOLATILE_MNT/.fseventsd/no_log" 2>/dev/null || true
    log "独立可变卷已挂载：${VOLATILE_MNT}（${VOLATILE_TIER_MIB}MiB，与 Chrome 解耦）"
    return 0
  fi
  hdiutil detach "$dev" >/dev/null 2>&1 || true
  return 1
}

# 把仍在共享卷上的 user_auto_* 高频日志迁至独立卷并原子替换软链；不触碰其他链接/目录。
switch_volatile_logs() {
  local rows fid src old dst tmp
  ensure_volatile_volume || return 1
  rows="$("$PY" -B -c '
import json, os, sys
home = os.path.expanduser("~")
mnt = os.path.realpath(os.environ.get("WB_RAM_MNT", "/Volumes/RAMcache"))
v = os.path.realpath(os.environ.get("WB_RAM_VOLATILE_MNT", ""))
ram_home = os.environ.get("WB_RAM_HOME", os.path.join(home, "Library/Application Support/RAMCacheManager"))
try:
    d = json.load(open(os.path.join(ram_home, "settings.json"), encoding="utf-8"))
except Exception:
    sys.exit(0)
for fid, meta in sorted((d.get("user_folders") or {}).items()):
    if not isinstance(meta, dict) or not meta.get("enabled"):
        continue
    s = os.path.abspath(os.path.expanduser(str(meta.get("path") or "")))
    if not os.path.islink(s):
        continue
    rp = os.path.realpath(s)
    if v and rp.startswith(v + os.sep):
        continue
    if not rp.startswith(mnt + os.sep + "Apps/user_auto_"):
        continue
    print("%s|%s" % (fid, s))
' 2>/dev/null)" || return 0
  [ -z "$rows" ] && return 0
  while IFS='|' read -r fid src; do
    [ -n "$src" ] || continue
    old="$(readlink "$src" 2>/dev/null)" || continue
    [ -n "$old" ] || continue
    dst="$VOLATILE_MNT/Apps/user_auto_$fid"
    mkdir -p "$(dirname "$dst")" 2>/dev/null || continue
    if [ ! -e "$dst" ]; then
      if ! mv "$old" "$dst" 2>/dev/null; then
        mkdir -p "$dst" 2>/dev/null || continue
        cp -Rp "$old/." "$dst/" 2>/dev/null || { rmdir "$dst" 2>/dev/null; continue; }
      fi
    fi
    # BSD ln -h：替换目录符号链接本身，不跟随目标目录
    if ln -sfh "$dst" "$src" 2>/dev/null; then
      log "高频日志已迁至独立可变卷：${src} -> ${dst}（不依赖 Chrome/共享卷）"
      # 旧目录可能仍被活跃进程持有 fd：按同一 48h/128MiB 口径清理旧日志，不删非日志
      "$PY" -B -c '
import os, sys, time
old, mib, hours = sys.argv[1], float(sys.argv[2]), float(sys.argv[3])
if not os.path.isdir(old):
    raise SystemExit(0)
suf = (".log", ".old.log")
protect = ("conversations", "conversation", "sessions", "session", "projects", "workspace",
           "file-history", "clipboard-images", "memory", "tasks", "todos", "skills",
           "extensions", "auth", "security", "storage", "local_storage", "config",
           "settings", "keys", "keychain", "credentials", "cookies")
cut = time.time() - hours * 3600
files = []
for dp, _, fns in os.walk(old, followlinks=False):
    for fn in fns:
        if not fn.lower().endswith(suf):
            continue
        if any(seg in protect for seg in os.path.relpath(dp, old).lower().replace("\\", "/").split("/")):
            continue
        p = os.path.join(dp, fn)
        try:
            st = os.lstat(p)
        except OSError:
            continue
        if os.path.islink(p) or not os.path.isfile(p):
            continue
        files.append((st.st_mtime, st.st_size, p))
files.sort()
total = sum(x[1] for x in files)
limit = mib * 1048576
for mt, sz, p in files:
    if total <= limit and mt > cut:
        break
    try:
        os.unlink(p)
        total -= sz
    except OSError:
        pass
' "$old" "$VOLATILE_MAX_MIB" "$VOLATILE_MAX_AGE_HOURS" 2>/dev/null || true
    fi
  done <<< "$rows"
  return 0
}

trim_volatile() {
  local apps out deleted freed
  apps="$ROOT/Engine/.ram_apps.py"
  [ -x "$apps" ] || return 0
  ensure_volatile_volume || return 0
  switch_volatile_logs || true
  out="$("$PY" -B "$apps" --rotate-logs 2>/dev/null)" || return 0
  deleted="$(printf '%s' "$out" | "$PY" -c 'import sys,json;d=json.load(sys.stdin);print(sum(int(v.get("deleted_files",0)) for v in d.values()))' 2>/dev/null || echo 0)"
  freed="$(printf '%s' "$out" | "$PY" -c 'import sys,json;d=json.load(sys.stdin);print(round(sum(float(v.get("freed_mib",0)) for v in d.values()),2))' 2>/dev/null || echo 0)"
  [ "${deleted:-0}" -gt 0 ] && log "独立可变区轮转（${VOLATILE_MAX_MIB}MiB/${VOLATILE_MAX_AGE_HOURS}h，仅 .log/.old.log）：删除 ${deleted} 个文件，释放 ${freed} MiB"
  return 0
}

# 可用 MiB（free + inactive，保守口径）
available_mib() {
  local v
  if [ -n "${WB_RAM_AVAIL_MIB:-}" ]; then
    mib_or_zero "$WB_RAM_AVAIL_MIB"
    return
  fi
  v="$(vm_stat | awk '
    /Pages free:/ {free=$3}
    /Pages inactive:/ {inactive=$3}
    END {gsub(/\./,"",free); gsub(/\./,"",inactive); print int((free+inactive)*4096/1048576)}')"
  mib_or_zero "$v"
}

# 物理内存 MiB
physical_mib() {
  local v
  if [ -n "${WB_RAM_PHYS_MIB:-}" ]; then
    mib_or_zero "$WB_RAM_PHYS_MIB"
    return
  fi
  v="$(sysctl -n hw.memsize 2>/dev/null)"
  case "$v" in ''|*[!0-9]*) echo 4096 ;; *) echo $((v / 1048576)) ;; esac
}

# 安全上限 MiB：物理内存 12%，硬顶 1536 MiB，下限 512 MiB
max_tier_mib() {
  local phys="$1" cap
  cap=$((phys * 12 / 100))
  [ "$cap" -gt 1536 ] && cap=1536
  [ "$cap" -lt 512 ] && cap=512
  echo "$cap"
}

# 手动档位 MiB：0=自动；来源 WB_RAM_MANUAL_TIER_MIB 或 $RAM_HOME/manual_tier_mib
# 允许 1024..16384（1-16 GB）；非法/缺失一律 0，保证未配置时行为不变
manual_tier_mib() {
  local v="${WB_RAM_MANUAL_TIER_MIB:-}" f="$RAM_HOME/manual_tier_mib"
  if [ -z "$v" ] && [ -r "$f" ]; then
    v="$(tr -d ' \t\r\n' < "$f" 2>/dev/null || true)"
  fi
  case "$v" in
    ''|*[!0-9]*) echo 0; return ;;
  esac
  if [ "$v" -lt 1024 ] || [ "$v" -gt 16384 ]; then
    echo 0; return
  fi
  echo "$v"
}

# 用户显式纳入（勾选文件夹/缓存项目）申请的容量下限 MiB：0=无；来源 WB_RAM_CAPACITY_FLOOR_MIB 或 $RAM_HOME/capacity_floor_mib
capacity_floor_mib() {
  local v="${WB_RAM_CAPACITY_FLOOR_MIB:-}" f="$RAM_HOME/capacity_floor_mib"
  if [ -z "$v" ] && [ -r "$f" ]; then
    v="$(tr -d ' \t\r\n' < "$f" 2>/dev/null || true)"
  fi
  case "$v" in
    ''|*[!0-9]*) echo 0 ;;
    *) if [ "$v" -gt 16384 ]; then echo 0; else echo "$v"; fi ;;
  esac
}

# 应用用户显式容量下限：仅 NORMAL 退避、且可用内存留有 1024MiB 余量时生效；上限 = max(自动上限, 物理 40%)

# 内存/活跃 swap 防线：返回当前允许挂载的最大总容量 MiB（不新增时返回当前 mounted）
# 只把“正在持续换出到 swap（写磁盘）”视为危险；swap 已用量(used)只表示历史换出页占用，不代表活跃
swap_out_pps() {
  local v="${WB_RAM_SWAP_OUT_PPS:-}" st="$MNT/.wb_runtime/swap_rate.state" now out prev_ts prev_n dt dn pps
  if [ -n "$v" ]; then mib_or_zero "$v"; return; fi
  out="$(vm_stat 2>/dev/null | awk '/^Swapouts:/ {gsub(/\./,"",$2); print $2; exit}')"
  out="$(mib_or_zero "${out:-0}")"
  now="$(date +%s)"
  pps=0
  if [ -r "$st" ]; then
    read -r prev_ts prev_n < "$st" 2>/dev/null || true
    prev_ts="${prev_ts:-0}"; prev_n="${prev_n:-0}"
    dt=$((now - prev_ts))
    if [ "$dt" -ge 2 ] && [ "$out" -ge "$prev_n" ]; then
      dn=$((out - prev_n))
      pps=$((dn / dt))
    fi
  fi
  if [ -d "$MNT/.wb_runtime" ]; then
    printf '%s %s\n' "$now" "$out" > "$st" 2>/dev/null || true
  fi
  echo "$pps"
}

mem_safe_limit_mib() {
  local avail="$1" phys="$2" mounted room reserve low pps
  mounted="$(mounted_tier_mib)"
  reserve=1024
  low=$((phys * 8 / 100)); [ "$low" -lt 1024 ] && low=1024
  pps="$(swap_out_pps)"
  if [ "$avail" -lt "$low" ]; then echo "$mounted"; return 0; fi
  # 正在持续向 swap 换出（>=128 页/秒 ≈0.5MiB/s）时禁止扩档
  if [ "$pps" -ge 128 ]; then echo "$mounted"; return 0; fi
  room=$((avail - reserve))
  [ "$room" -lt 0 ] && room=0
  room=$((room / TIER_STEP_MIB * TIER_STEP_MIB))
  if [ "$pps" -ge 32 ]; then room=$((room / 2)); room=$((room / TIER_STEP_MIB * TIER_STEP_MIB)); fi
  echo $((mounted + room))
}

apply_capacity_floor() {
  local tier="$1" avail="$2" phys="$3" floor cap room mt
  floor="$(capacity_floor_mib)"
  [ "$floor" -le 0 ] && { echo "$tier"; return 0; }
  [ "$floor" -le "$tier" ] && { echo "$tier"; return 0; }
  [ "$BACKOFF_LEVEL" = "NORMAL" ] || { echo "$tier"; return 0; }
  cap=$((phys * 40 / 100))
  cap=$((cap / TIER_STEP_MIB * TIER_STEP_MIB))
  [ "$cap" -gt 16384 ] && cap=16384
  mt="$(max_tier_mib "$phys")"
  [ "$cap" -lt "$mt" ] && cap="$mt"
  [ "$floor" -gt "$cap" ] && floor="$cap"
  if [ "$avail" -le 2048 ]; then echo "$tier"; return 0; fi
  room=$(((avail - 1024) / TIER_STEP_MIB * TIER_STEP_MIB))
  [ "$room" -lt "$TIER_MIN_MIB" ] && room="$TIER_MIN_MIB"
  [ "$floor" -gt "$room" ] && floor="$room"
  [ "$floor" -gt "$tier" ] && tier="$floor"
  echo "$tier"
}

# 期望档位 MiB：手动优先（受退避保护），否则按整卷峰值/实时占用 + 余量目标向上取整；再叠加用户显式下限
desired_tier_mib() {
  local raw
  raw="$(_desired_tier_raw "$1" "$2")"
  if [ "$raw" -le 0 ]; then echo "$raw"; return 0; fi
  apply_capacity_floor "$raw" "$1" "$2"
}

_desired_tier_raw() {
  local avail="$1" phys="$2" max need need_now tier low_floor low_cap manual
  max="$(max_tier_mib "$phys")"
  if [ "$avail" -lt 2048 ] || [ "$BACKOFF_LEVEL" = "CRITICAL" ]; then
    echo 0
    return
  fi
  manual="$(manual_tier_mib)"
  if [ "$manual" -gt 0 ]; then
    # 手动档位优先；仅 NORMAL 允许扩到手动值，PRESSURE/CAUTION 维持当前容量不强行扩档
    if [ "$BACKOFF_LEVEL" = "NORMAL" ]; then
      echo "$manual"
    else
      echo "$(mounted_tier_mib)"
    fi
    return 0
  fi
  # 退避期（CAUTION/PRESSURE）：禁止扩档，保留当前已挂载容量（不卸载不丢数据）
  if [ "$BACKOFF_LEVEL" != "NORMAL" ] && [ "$BACKOFF_LEVEL" != "CRITICAL" ]; then
    local mounted_now
    mounted_now="$(mounted_tier_mib)"
    [ "$mounted_now" -gt 0 ] && { echo "$mounted_now"; return 0; }
  fi
  # 学习状态有效且共享卷无预算余量（NORMAL + cap=0）：不扩档，保留当前挂载容量
  if [ "$LEARN_READ" = "1" ] && [ "$BACKOFF_LEVEL" = "NORMAL" ] && [ "$LEARN_CAP_MIB" -le 0 ]; then
    echo "$(mounted_tier_mib)"
    return 0
  fi
  if [ "$LEARN_CAP_MIB" -gt 0 ] && [ "$LEARN_CAP_MIB" -lt "$max" ]; then
    local mounted_cap
    mounted_cap="$(mounted_tier_mib)"
    # 预算上限只约束扩档；当前已挂载容量高于上限时不强制缩容（避免无谓迁移与 SSD 写入）
    if [ "$mounted_cap" -le 0 ] || [ "$LEARN_CAP_MIB" -gt "$mounted_cap" ]; then
      max="$LEARN_CAP_MIB"
    fi
  fi
  local peak_eff learn_boost boost_cap
  peak_eff="$(peak_eff_mib)"
  # 学习扩容不得凭写热度空转放大容量：boost 上限为当前真实占用的 1/2；
  # 未读取占用时保持原值，兼容离线/测试注入。
  learn_boost="$LEARN_BOOST_MIB"
  if [ "$CUR_TOTAL_MIB" -gt 0 ]; then
    boost_cap=$((CUR_TOTAL_MIB / 2))
    [ "$learn_boost" -gt "$boost_cap" ] && learn_boost="$boost_cap"
  fi
  need=$((peak_eff + HEADROOM_MIB + learn_boost))
  need_now=$((CUR_TOTAL_MIB + $(free_target_mib)))
  [ "$need_now" -gt "$need" ] && need="$need_now"
  tier="$(ceil_tier "$need")"
  [ "$tier" -lt "$TIER_MIN_MIB" ] && tier="$TIER_MIN_MIB"
  [ "$tier" -gt "$max" ] && tier="$max"
  # 内存偏紧时不允许虚增档位，但必须容纳当前实际占用
  if [ "$avail" -lt 5120 ]; then
    low_floor=$((peak_eff + HEADROOM_MIB))
    [ "$low_floor" -lt "$TIER_MIN_MIB" ] && low_floor="$TIER_MIN_MIB"
    low_cap="$(ceil_tier "$low_floor")"
    [ "$low_cap" -gt "$max" ] && low_cap="$max"
    [ "$tier" -gt "$low_cap" ] && tier="$low_cap"
  fi
  # 空间-时间学习配额：稳定低占用 → 缩减；接近上限 → 扩容（受预算上限约束）
  if [ "$LEARN_QUOTA_TARGET_MIB" -gt 0 ]; then
    case "$LEARN_QUOTA_ACTION" in
      shrink)
        if [ "$LEARN_QUOTA_TARGET_MIB" -lt "$tier" ]; then
          tier="$LEARN_QUOTA_TARGET_MIB"
        fi
        ;;
      grow)
        if [ "$LEARN_QUOTA_TARGET_MIB" -gt "$tier" ]; then
          # 学习配额扩容同样受真实占用 + 余量目标约束，防止低占用时凭热度推高档位
          local quota_cap
          quota_cap="$(ceil_tier $((CUR_TOTAL_MIB + $(free_target_mib))))"
          [ "$quota_cap" -lt "$TIER_MIN_MIB" ] && quota_cap="$TIER_MIN_MIB"
          if [ "$LEARN_QUOTA_TARGET_MIB" -le "$quota_cap" ]; then
            tier="$LEARN_QUOTA_TARGET_MIB"
          else
            tier="$quota_cap"
          fi
        fi
        ;;
    esac
    [ "$tier" -gt "$max" ] && tier="$max"
    [ "$tier" -lt "$TIER_MIN_MIB" ] && tier="$TIER_MIN_MIB"
  fi
  # 内存/swap 防线：不得为了转速档位把可用内存吃穿、逼系统写 swap
  local safe_limit
  safe_limit="$(mem_safe_limit_mib "$avail" "$phys")"
  if [ "$tier" -gt "$safe_limit" ]; then
    if [ "$safe_limit" -le 0 ]; then
      tier=0
    else
      tier="$safe_limit"
      [ "$tier" -lt "$TIER_MIN_MIB" ] && tier="$TIER_MIN_MIB"
    fi
  fi
  echo "$tier"
}

# Chrome 缓存上限 MiB：扣除非 Chrome 项目峰值与预留空间
cache_size_mib() {
  local tier="$1" cache hard reserve
  [ "$tier" -le 0 ] && { echo 0; return; }
  cache=$((tier - PEAK_OTHER_MIB - HEADROOM_MIB))
  [ "$cache" -lt "$CHROME_CACHE_MIN_MIB" ] && cache="$CHROME_CACHE_MIN_MIB"
  # 硬上限至少给外部程序留 16MiB 或余量目标（取大），防止 Chrome 写满整卷
  reserve="$(free_target_mib)"
  hard=$((tier - 16))
  [ "$reserve" -gt 16 ] && hard=$((tier - reserve))
  [ "$hard" -lt "$CHROME_CACHE_MIN_MIB" ] && hard="$CHROME_CACHE_MIN_MIB"
  [ "$cache" -gt "$hard" ] && cache="$hard"
  echo "$cache"
}

# 输出给调用方：第 1 行缓存目录，第 2 行 --disk-cache-size 字节数
emit_cache() {
  local tier="$1" mib bytes mounted avail
  mib="$(cache_size_mib "$tier")"
  # 换卷被延迟时（如 Chrome 运行中），缓存上限必须按「当前实际挂载容量」收口，
  # 禁止把 48MiB --disk-cache-size 派给 34MiB 卷，导致 Chrome CacheThread_BlockFile SIGBUS。
  mounted="$(mounted_tier_mib)"
  if [ "$mounted" -gt 0 ]; then
    avail=$((mounted - PEAK_OTHER_MIB - $(free_target_mib)))
    [ "$avail" -lt 0 ] && avail=0
    [ "$mib" -gt "$avail" ] && mib="$avail"
  fi
  [ "$mib" -le 0 ] && return 1
  bytes=$((mib * 1048576))
  printf '%s\n%s\n' "$MNT/Default" "$bytes"
}

# 已挂载容量 MiB（从 df 读）
mounted_tier_mib() {
  local kb
  mount | grep -q " on $MNT " || { echo 0; return; }
  kb="$(df -k "$MNT" 2>/dev/null | awk 'NR==2{print $2}')"
  case "$kb" in ''|*[!0-9]*) echo 0 ;; *) echo $((kb / 1024)) ;; esac
}

# 仅操作指定挂载点，返回设备名
ram_device() {
  diskutil info "${1:-$MNT}" 2>/dev/null | awk -F': *' '/Device Node/{gsub(/[[:space:]]/,"",$2); print $2; exit}'
}

# 按设备号查真实挂载点：diskutil eraseVolume 在同名卷已存在时会挂到 "... 1"，
# 写死 /Volumes/RAMcacheNew 会导致 ditto 失败且遗留一个桌面可见的 browse 卷。
ram_mount_of_dev() {
  [ -n "${1:-}" ] || return 0
  diskutil info "$1" 2>/dev/null | awk -F': *' '/Mount Point/{sub(/[[:space:]]+$/,"",$2); print $2; exit}'
}

detach_dev() {
  local dev="${1:-}"
  [ -n "$dev" ] || return 0
  hdiutil detach "$dev" -force >/dev/null 2>&1 || diskutil eject "$dev" >/dev/null 2>&1 || true
}

# 严格卸载：失败必须显式返回非 0，供换卷路径中止并保留旧盘，避免同路径叠卷
detach_dev_strict() {
  local dev="${1:-}"
  [ -n "$dev" ] || return 0
  if hdiutil detach "$dev" -force >/dev/null 2>&1; then
    return 0
  fi
  if diskutil eject "$dev" >/dev/null 2>&1; then
    return 0
  fi
  return 1
}

detach_ram() {
  local mount="${1:-$MNT}" dev
  dev="$(ram_device "$mount")"
  [ -z "$dev" ] && return 0
  detach_dev "$dev"
}

# 同路径重复挂载检测：多套守护并行时 hdiutil attach 可能把新卷叠在同一挂载点，
# 上层卷遮蔽下层卷内容与 Chrome 缓存软链目标；检测后拒绝继续换卷/扩容，避免问题扩大。
duplicate_mount_count() {
  mount | awk -v m=" on $MNT " 'index($0, m) > 0 { n++ } END { print n + 0 }'
}

guard_duplicate_mounts() {
  local mp n
  for mp in "$MNT" "$VOLATILE_MNT"; do
    n="$(duplicate_mount_count "$mp")"
    if [ "$n" -gt 1 ]; then
      log "警告：检测到 ${n} 重同路径挂载 ${mp}，拒绝换卷/扩容/挂可变卷（上层卷会遮蔽下层缓存）；请先停用并行守护并整理重复卷"
      return 1
    fi
  done
  return 0
}

# 挂载为 nobrowse：仅 /Volumes 下供程序使用，不在 Finder 桌面/侧边栏显示图标
remount_nobrowse() {
  local dev="$1" mp="$2"
  [ -n "$mp" ] || return 1
  # 优先在线 remount：不卸载、不中断正在使用内存盘的程序；保留 noowners 避免卷根归属限制
  if /sbin/mount -u -o nobrowse,noowners "$mp" 2>/dev/null; then
    return 0
  fi
  [ -n "$dev" ] || return 1
  /sbin/umount "$mp" 2>/dev/null || true
  mkdir -p "$mp" 2>/dev/null || true
  if /sbin/mount -t hfs -o nobrowse,noowners "$dev" "$mp" 2>/dev/null; then
    return 0
  fi
  diskutil mount "$dev" >/dev/null 2>&1 || true
  return 1
}

mount_ram() {
  local tier="$1" dev sectors real_mnt
  guard_duplicate_mounts || return 1
  sectors=$((tier * 2048))
  dev="$(hdiutil attach -nomount "ram://$sectors" 2>&1 | awk '/\/dev\/disk[0-9]/{print $1; exit}')"
  if [ -z "$dev" ]; then
    # 刚卸载/重建卷时 diskimages-helper 偶发竞争，间隔 1s 重试一次
    sleep 1
    dev="$(hdiutil attach -nomount "ram://$sectors" 2>&1 | awk '/\/dev\/disk[0-9]/{print $1; exit}')"
  fi
  if [ -z "$dev" ]; then
    log "错误：hdiutil attach ram://$sectors 未返回设备"
    return 1
  fi
  if ! diskutil eraseVolume HFS+ "$VOL" "$dev" >/dev/null 2>&1; then
    log "错误：格式化 $dev 失败"
    detach_dev "$dev"
    return 1
  fi
  # eraseVolume 会自动挂载一次（browse，Finder 桌面可见）：立刻按真实挂载点 remount nobrowse
  real_mnt="$(ram_mount_of_dev "$dev")"
  [ -n "$real_mnt" ] && remount_nobrowse "$dev" "$real_mnt" || true
  if [ -n "$real_mnt" ] && [ "$real_mnt" != "$MNT" ]; then
    /sbin/umount "$real_mnt" 2>/dev/null || true
    mkdir -p "$MNT" 2>/dev/null || true
    /sbin/mount -t hfs -o nobrowse,noowners "$dev" "$MNT" 2>/dev/null || remount_nobrowse "$dev" "$MNT" || true
  fi
  # 空卷必须预建 Default/Default：ensure_profile_cache_links 依赖该目录，
  # 否则卸载后重建卷会导致 Chrome 缓存永久滞留物理盘
  mkdir -p "$MNT/Default/Default" "$MNT/ChromeProfiles" 2>/dev/null || true
  : > "$MNT/.metadata_never_index" 2>/dev/null || true
  mkdir -p "$MNT/.fseventsd" 2>/dev/null && : > "$MNT/.fseventsd/no_log" 2>/dev/null || true
  log "已挂载 ${tier}MiB 共享内存盘（${dev}，整卷峰值 ${PEAK_TOTAL_MIB}MiB，其它项目峰值 ${PEAK_OTHER_MIB}MiB）"
  return 0
}

# 扩容/降档：新建盘后全量复制（含 Chrome Default 缓存与项目数据），不丢数据
resize_ram() {
  local old_tier="$1" new_tier="$2" new_vol="${VOL}New" new_mnt="/Volumes/${VOL}New"
  local dev old_dev sectors old_kb new_kb floor_kb p
  guard_duplicate_mounts || return 1
  # 清理历史遗留 New 卷（实际挂载点可能是 "...New 1"）：否则桌面显示图标且 ditto 目标错位
  for p in /Volumes/"${VOL}"New*; do
    [ -e "$p" ] || continue
    detach_ram "$p"
  done
  old_dev="$(ram_device "$MNT")"
  sectors=$((new_tier * 2048))
  dev="$(hdiutil attach -nomount "ram://$sectors" 2>&1 | awk '/\/dev\/disk[0-9]/{print $1; exit}')"
  if [ -z "$dev" ]; then
    log "错误：容量调整 ${old_tier}->${new_tier}MiB 失败，hdiutil 未返回设备"
    return 1
  fi
  if ! diskutil eraseVolume HFS+ "$new_vol" "$dev" >/dev/null 2>&1; then
    log "错误：容量调整 ${old_tier}->${new_tier}MiB 格式化失败"
    detach_dev "$dev"
    return 1
  fi
  new_mnt="$(ram_mount_of_dev "$dev")"
  if [ -z "$new_mnt" ]; then
    new_mnt="/Volumes/${VOL}New"
    mkdir -p "$new_mnt" 2>/dev/null || true
    /sbin/mount -t hfs -o nobrowse,noowners "$dev" "$new_mnt" 2>/dev/null || true
  fi
  remount_nobrowse "$dev" "$new_mnt" || true
  if [ -d "$MNT" ]; then
    local entry base copied=0
    for entry in "$MNT"/* "$MNT"/.[!.]* "$MNT"/..?*; do
      [ -e "$entry" ] || continue
      base="$(basename "$entry")"
      case "$base" in
        .DS_Store|.Trashes|.TemporaryItems|.fseventsd|已用\ *.txt) continue ;;
      esac
      if ! /usr/bin/ditto "$entry" "$new_mnt/$base" >/dev/null 2>&1; then
        log "错误：容量调整 ${old_tier}->${new_tier}MiB 复制 $base 失败，保留旧盘"
        detach_dev "$dev"
        return 1
      fi
      copied=$((copied + 1))
    done
    # 复制完整性校验：允许 10% 元信息/稀疏文件差异，明显缺失则保留旧盘
    old_kb="$(mib_or_zero "$(du -sk "$MNT" 2>/dev/null | awk '{print $1}')")"
    new_kb="$(mib_or_zero "$(du -sk "$new_mnt" 2>/dev/null | awk '{print $1}')")"
    floor_kb=$((old_kb * 90 / 100))
    if [ "$new_kb" -lt "$floor_kb" ] || { [ -d "$MNT/Default" ] && [ ! -d "$new_mnt/Default" ]; }; then
      log "错误：容量调整 ${old_tier}->${new_tier}MiB 校验失败（旧 ${old_kb}KB / 新 ${new_kb}KB），保留旧盘"
      detach_dev "$dev"
      return 1
    fi
    log "已全量迁移 ${copied} 项（含 Chrome Default 缓存与其它项目，旧 ${old_kb}KB / 新 ${new_kb}KB）"
  fi
  if ! detach_dev_strict "$old_dev"; then
    log "错误：容量调整 ${old_tier}->${new_tier}MiB 旧盘 $old_dev 卸载失败（仍被进程占用），丢弃新盘并保留旧盘，避免同路径重复挂载"
    detach_dev "$dev"
    return 1
  fi
  if ! diskutil rename "$dev" "$VOL" >/dev/null 2>&1; then
    diskutil rename "$new_mnt" "$VOL" >/dev/null 2>&1 || true
  fi
  if [ "$new_mnt" != "$MNT" ]; then
    /sbin/umount "$new_mnt" 2>/dev/null || true
    mkdir -p "$MNT" 2>/dev/null || true
    /sbin/mount -t hfs -o nobrowse,noowners "$dev" "$MNT" 2>/dev/null || true
  fi
  if [ ! -d "$MNT" ]; then
    log "错误：容量调整后挂载点 $MNT 不存在，新盘仍在 ${new_mnt}"
    return 1
  fi
  remount_nobrowse "$dev" "$MNT" || true
  mkdir -p "$MNT/Default" 2>/dev/null || true
  PENDING_RESIZE=0
  LAST_RESIZE_TS="$(date +%s)"
  if [ "$new_tier" -lt "$old_tier" ]; then
    LAST_SHRINK_FROM_MIB="$old_tier"
  else
    LAST_SHRINK_FROM_MIB=0
  fi
  log "容量调整：${old_tier}MiB -> ${new_tier}MiB（整卷峰值 ${PEAK_TOTAL_MIB}MiB，余量目标 $(free_target_mib)MiB）"
  return 0
}

# 默认 Chrome profile 缓存目录软链到共享内存盘：
# 无论从 Dock 官方 Chrome 直接启动（不带 --disk-cache-dir），还是经内存盘启动器启动，
# 默认 profile 的离线缓存/代码缓存/GPU 缓存都落内存盘，避免点 Dock 图标时缓存回到 SSD。
# 只操作可再生缓存目录；Cookie/登录态/数据库/Preferences 永不触碰；Chrome 运行中跳过。
PROFILE_STATE="${WB_RAM_PROFILE_STATE:-$RAM_HOME/logs/chrome_profiles.disabled}"
# 逐子目录开关（行式：<profile>|croot|lroot|<sub>），由 settings.json 权威源同步
SUB_STATE="${WB_RAM_CHROME_SUBFOLDERS:-$RAM_HOME/logs/chrome_subfolders.disabled}"

# profile 名称白名单：仅允许字母数字空格 . _ -，禁止路径穿越与换行
_valid_profile_name() {
  [ -n "${1:-}" ] || return 1
  printf '%s' "$1" | /usr/bin/grep -Eq '^[A-Za-z0-9][A-Za-z0-9 _.-]*$' || return 1
  [ "$1" != "." ] && [ "$1" != ".." ]
}

# 每个 Chrome 空间独立分区，避免多身份共享同一 Cache 目录串缓存；Default 保持原路径兼容
profile_cache_root() {
  local p="${1:-Default}" safe
  if [ "$p" = "Default" ]; then
    printf '%s/Default/Default\n' "$MNT"
  else
    safe="$(printf '%s' "$p" | tr ' /' '__')"
    printf '%s/ChromeProfiles/%s\n' "$MNT" "$safe"
  fi
}

# 被禁用的 profile 记入 chrome_profiles.disabled（每行一个）；
# 首次无文件时默认仅 Default 开启，分身空间一律不自动上缓存盘
_profile_enabled() {
  local p="$1"
  [ -f "$PROFILE_STATE" ] || { [ "$p" = "Default" ]; return; }
  grep -Fxq -- "$p" "$PROFILE_STATE" && return 1
  return 0
}

_profile_set_enabled() {
  local p="$1" on="$2" tmp
  mkdir -p "$(dirname "$PROFILE_STATE")" 2>/dev/null || return 1
  tmp="$PROFILE_STATE.tmp.$$"
  if [ "$on" = "1" ]; then
    [ -f "$PROFILE_STATE" ] && grep -Fxv -- "$p" "$PROFILE_STATE" > "$tmp" 2>/dev/null || : > "$tmp"
  else
    { [ -f "$PROFILE_STATE" ] && grep -Fxv -- "$p" "$PROFILE_STATE"; printf '%s\n' "$p"; } > "$tmp" 2>/dev/null
  fi
  mv "$tmp" "$PROFILE_STATE"
}

# 逐子目录禁用表：<profile>|<croot|lroot>|<sub>
_sub_enabled() {
  local prof="$1" base="$2" sub="$3"
  [ -f "$SUB_STATE" ] || return 0
  grep -Fxq -- "$prof|$base|$sub" "$SUB_STATE" && return 1
  return 0
}

_sub_set_enabled() {
  local prof="$1" base="$2" sub="$3" on="$4" line="$1|$2|$3" tmp
  mkdir -p "$(dirname "$SUB_STATE")" 2>/dev/null || return 1
  tmp="$SUB_STATE.tmp.$$"
  if [ "$on" = "1" ]; then
    [ -f "$SUB_STATE" ] && grep -Fxv -- "$line" "$SUB_STATE" > "$tmp" 2>/dev/null || : > "$tmp"
  else
    { [ -f "$SUB_STATE" ] && grep -Fxv -- "$line" "$SUB_STATE"; printf '%s\n' "$line"; } > "$tmp" 2>/dev/null
  fi
  mv "$tmp" "$SUB_STATE"
}

_profile_link_one() {
  local prof="$1" croot="$HOME/Library/Application Support/Google/Chrome" lroot="$HOME/Library/Caches/Google/Chrome"
  local dst_root sub src dst linked=0
  dst_root="$(profile_cache_root "$prof")"
  mkdir -p "$dst_root" 2>/dev/null || return 1
  if [ -d "$croot/$prof" ] && [ ! -L "$croot/$prof" ]; then
    for sub in "Cache" "Code Cache" "GPUCache" "DawnGraphiteCache" "DawnWebGPUCache"; do
      _sub_enabled "$prof" "croot" "$sub" || continue
      src="$croot/$prof/$sub"
      _link_cache_dir "$src" "$dst_root/$sub" && linked=1
    done
  fi
  if [ -d "$lroot/$prof" ] && [ ! -L "$lroot/$prof" ]; then
    for sub in "Cache" "Code Cache"; do
      _sub_enabled "$prof" "lroot" "$sub" || continue
      src="$lroot/$prof/$sub"
      _link_cache_dir "$src" "$dst_root/$sub" && linked=1
    done
  fi
  return $((1 - linked))
}

_profile_unlink_one() {
  local prof="$1" croot="$HOME/Library/Application Support/Google/Chrome" lroot="$HOME/Library/Caches/Google/Chrome"
  local base sub src tgt ok=0
  for base in "$croot/$prof" "$lroot/$prof"; do
    [ -d "$base" ] || continue
    for sub in "Cache" "Code Cache" "GPUCache" "DawnGraphiteCache" "DawnWebGPUCache"; do
      src="$base/$sub"
      [ -L "$src" ] || continue
      tgt="$(readlink "$src" 2>/dev/null || true)"
      case "$tgt" in "$MNT"/*) ;; *) continue ;; esac
      rm -f "$src" 2>/dev/null || continue
      mkdir -p "$src" 2>/dev/null || true
      ok=1
    done
  done
  return $((1 - ok))
}

# 单个缓存目录 -> 内存盘软链：已有本地目录先 ditto 合并再原子替换；已是内存盘软链则自愈目标目录
_link_cache_dir() {
  local src="$1" dst="$2" bak cur
  if [ -L "$src" ]; then
    # 内存盘重启/重建后软链仍在但目标目录消失（悬空链）：只补建目录，不动真实磁盘数据；
    # Chrome 运行中也可安全执行（仅 mkdir 内存盘目标，不替换软链）。
    cur="$(readlink "$src" 2>/dev/null || true)"
    case "$cur" in
      "$MNT"/*)
        [ -d "$cur" ] || mkdir -p "$cur" 2>/dev/null || return 1
        return 0 ;;
      *) return 1 ;;
    esac
  fi
  [ -e "$dst" ] || mkdir -p "$dst" 2>/dev/null || return 1
  if [ -d "$src" ]; then
    /usr/bin/ditto "$src" "$dst" >/dev/null 2>&1 || true
    bak="$(dirname "$src")/.$(basename "$src").wb_disk_backup"
    [ -e "$bak" ] && rm -rf "$bak" 2>/dev/null || true
    mv "$src" "$bak" 2>/dev/null || return 1
    if ln -s "$dst" "$src" 2>/dev/null; then
      rm -rf "$bak" 2>/dev/null || true
    else
      mv "$bak" "$src" 2>/dev/null || true
      return 1
    fi
  else
    ln -s "$dst" "$src" 2>/dev/null || return 1
  fi
  return 0
}

# 默认 Chrome profile 缓存目录软链到共享内存盘：
# 1) 用户数据目录 ~/Library/Application Support/Google/Chrome/<profile>/：
#    Cache / Code Cache / GPUCache / DawnGraphiteCache / DawnWebGPUCache；
# 2) macOS 真正的 HTTP 磁盘缓存与代码缓存 ~/Library/Caches/Google/Chrome/<profile>/{Cache,Code Cache}
#    （Chrome 默认写这里；不软链会 100% 写 SSD，之前漏掉导致共享内存盘只有陈旧 1MiB）。
# 只操作可再生缓存目录；Cookie/登录态/数据库/Preferences 永不触碰；Ident-* 身份分身不碰；Chrome 运行中跳过。
ensure_profile_cache_links() {
  mount | grep -q " on $MNT " || return 0
  mkdir -p "$MNT/Default/Default" 2>/dev/null || return 0
  # 悬空软链自愈（在 Chrome 运行中判定之前）：卷重建后目标目录缺失会导致 Chrome 回退磁盘缓存
  local heal_base heal_prof heal_src heal_tgt healed=0
  for heal_base in "$HOME/Library/Caches/Google/Chrome" "$HOME/Library/Application Support/Google/Chrome"; do
    [ -d "$heal_base" ] || continue
    for heal_prof in "$heal_base"/*; do
      [ -d "$heal_prof" ] || continue
      for heal_src in "$heal_prof/Cache" "$heal_prof/Code Cache" "$heal_prof/GPUCache" "$heal_prof/DawnGraphiteCache" "$heal_prof/DawnWebGPUCache"; do
        [ -L "$heal_src" ] || continue
        heal_tgt="$(readlink "$heal_src" 2>/dev/null || true)"
        case "$heal_tgt" in
          "$MNT"/*) [ -d "$heal_tgt" ] || { mkdir -p "$heal_tgt" 2>/dev/null && healed=1; } ;;
        esac
      done
    done
  done
  [ "$healed" = 1 ] && log "Chrome 缓存悬空软链已自愈（重建内存盘目标目录）"
  default_chrome_running && return 0
  mkdir -p "$MNT/ChromeProfiles" 2>/dev/null || true
  local croot="$HOME/Library/Application Support/Google/Chrome"
  local lroot="$HOME/Library/Caches/Google/Chrome"
  local prof base name linked=0
  for base in "$croot" "$lroot"; do
    for prof in "$base"/*; do
      [ -d "$prof" ] || continue
      [ -L "$prof" ] && continue
      name="$(basename "$prof")"
      case "$name" in Ident-*|System*) continue ;; esac
      if [ "$base" = "$croot" ] && [ ! -f "$prof/Preferences" ]; then continue; fi
      _profile_enabled "$name" || continue
      _profile_link_one "$name" && linked=1
    done
  done
  # 首次启动前 ~/Library/Caches/Google/Chrome/Default 可能尚不存在：主动预建软链
  if _profile_enabled "Default"; then
    local ldef="$lroot/Default"
    [ -d "$ldef" ] || mkdir -p "$ldef" 2>/dev/null || true
    local sub
    for sub in "Cache" "Code Cache"; do
      _sub_enabled "Default" "lroot" "$sub" || continue
      _link_cache_dir "$ldef/$sub" "$MNT/Default/Default/$sub" && linked=1
    done
  fi
  [ "$linked" = 1 ] && log "Chrome 多空间缓存已按 profile 独立软链到内存盘（Default 与 Profile N 分区隔离）"
  return 0
}

# 显式按空间开启/关闭：更新禁用表并立即执行，守护不会覆盖用户选择
cmd_profile_link() {
  local on="$1" prof="${2:-}"
  _valid_profile_name "$prof" || { echo "错误：非法 Chrome 空间名" >&2; return 2; }
  if [ "${WB_RAM_TEST_MOUNTED:-0}" != "1" ] && ! mount | grep -q " on $MNT "; then
    echo "错误：共享内存盘未挂载" >&2; return 2
  fi
  default_chrome_running && { echo "错误：Chrome 运行中，退出后再切换空间缓存" >&2; return 2; }
  _profile_set_enabled "$prof" "$on" || { echo "错误：写入空间配置失败" >&2; return 1; }
  if [ "$on" = "1" ]; then
    _profile_link_one "$prof" || { echo "错误：链接 $prof 失败" >&2; return 1; }
    echo "PROFILE_LINKED $prof"
  else
    _profile_unlink_one "$prof" || { echo "错误：断开 $prof 失败" >&2; return 1; }
    echo "PROFILE_RESTORED $prof"
  fi
  return 0
}

# 单个子目录开关：<on 1|0> <profile> <croot|lroot> <sub>
cmd_profile_sublink() {
  local on="$1" prof="$2" base="$3" sub="$4" croot="$HOME/Library/Application Support/Google/Chrome"
  local lroot="$HOME/Library/Caches/Google/Chrome" root src dst tgt
  _valid_profile_name "$prof" || { echo "错误：非法 Chrome 空间名" >&2; return 2; }
  case "$base" in croot) root="$croot";; lroot) root="$lroot";; *) echo "错误：非法目录根" >&2; return 2;; esac
  case "$sub" in "Cache"|"Code Cache"|"GPUCache"|"DawnGraphiteCache"|"DawnWebGPUCache") ;; *) echo "错误：非法子目录" >&2; return 2;; esac
  if [ "${WB_RAM_TEST_MOUNTED:-0}" != "1" ] && ! mount | grep -q " on $MNT "; then
    echo "错误：共享内存盘未挂载" >&2; return 2
  fi
  default_chrome_running && { echo "错误：Chrome 运行中，退出后再切换子目录" >&2; return 2; }
  src="$root/$prof/$sub"
  dst="$(profile_cache_root "$prof")/$sub"
  _sub_set_enabled "$prof" "$base" "$sub" "$on" || { echo "错误：写入子目录配置失败" >&2; return 1; }
  if [ "$on" = "1" ]; then
    _link_cache_dir "$src" "$dst" || { echo "错误：链接 $sub 失败" >&2; return 1; }
    echo "SUBLINKED $prof $base $sub"
  else
    if [ -L "$src" ]; then
      tgt="$(readlink "$src" 2>/dev/null || true)"
      case "$tgt" in "$MNT"/*) ;; *) echo "错误：非本方案链接，拒绝覆盖" >&2; return 1;; esac
      rm -f "$src" || return 1
      mkdir -p "$src" 2>/dev/null || true
    fi
    echo "SUBRESTORED $prof $base $sub"
  fi
  return 0
}

restore_profile_cache_links() {
  local base prof sub src tgt
  for base in "$HOME/Library/Application Support/Google/Chrome" "$HOME/Library/Caches/Google/Chrome"; do
    for prof in "$base"/*; do
      [ -d "$prof" ] || continue
      [ -L "$prof" ] && continue
      case "$(basename "$prof")" in Ident-*|System*) continue ;; esac
      for sub in "Cache" "Code Cache" "GPUCache" "DawnGraphiteCache" "DawnWebGPUCache"; do
        src="$prof/$sub"
        [ -L "$src" ] || continue
        tgt="$(readlink "$src" 2>/dev/null || true)"
        case "$tgt" in "$MNT"/*) ;; *) continue ;; esac
        rm -f "$src" 2>/dev/null || true
        mkdir -p "$src" 2>/dev/null || true
      done
    done
  done
}

# 默认 Chrome 主进程是否在运行（排除 4 个身份实例）
default_chrome_running() {
  [ "${WB_RAM_TEST_NO_CHROME:-0}" = "1" ] && return 1
  local pids pid cmd
  pids="$(pgrep -x "Google Chrome" 2>/dev/null || true)"
  [ -n "$pids" ] || return 1
  for pid in $pids; do
    cmd="$(ps -ww -p "$pid" -o command= 2>/dev/null || true)"
    case "$cmd" in *"--type="*) continue ;; esac
    if [[ "$cmd" == *"--user-data-dir="* ]] && [[ "$cmd" != *"--user-data-dir=$DEFAULT_DIR"* ]]; then
      continue
    fi
    return 0
  done
  return 1
}

# Chrome 运行中严禁换卷：Chrome CacheThread_BlockFile 以 mmap 持有内存盘缓存文件，
# 卸载/替换底层 hdiutil 卷会令映射页失效，触发 EXC_BAD_ACCESS/SIGBUS(KERN_MEMORY_ERROR)
# 崩溃，并把下载中断为 USER_SHUTDOWN(41)、残留 .com.google.Chrome.* 临时文件。
resize_allowed() {
  ! default_chrome_running
}

# Chrome 默认空间缓存的最小安全卷容量：CHROME_CACHE_MIN_MIB + 安全余量
chrome_min_tier_mib() {
  ceil_tier $((CHROME_CACHE_MIN_MIB + $(free_target_mib)))
}

# 共享卷内文件 mtime 静默判定：不依赖任何程序退出，只看数据是否停止写入
shared_mtime_idle() {
  local sec="${1:-120}" newest=0 now m f
  [ -d "$MNT" ] || return 0
  now="$(date +%s)"
  while IFS= read -r f; do
    m="$(stat -f %m "$f" 2>/dev/null || echo 0)"
    [ "$m" -gt "$newest" ] && newest="$m"
  done < <(find "$MNT" -type f \
    ! -path "$MNT/.wb_runtime/*" ! -path "$MNT/.fseventsd/*" \
    ! -path "$MNT/.TemporaryItems/*" ! -path "$MNT/.Trashes/*" \
    ! -name '.DS_Store' ! -name '.wb_ram_apps_health' 2>/dev/null | head -300)
  [ "$newest" -eq 0 ] && return 0
  [ $((now - newest)) -ge "$sec" ]
}

# 降档防回弹：缩容后 SHRINK_BOUNCE_S 窗口内，拒绝把卷扩回「不大于刚缩掉的旧容量」；
# 真实占用增长把 want 推到旧容量之上时放行，避免缩容释放的内存立刻被再次征用形成振荡。
shrink_bounce_blocked() {
  local want="$1" mounted="$2" now_ts
  [ "$want" -gt "$mounted" ] || return 1
  [ "${LAST_SHRINK_FROM_MIB:-0}" -gt 0 ] || return 1
  [ "$want" -le "$LAST_SHRINK_FROM_MIB" ] || return 1
  now_ts="$(date +%s)"
  [ $((now_ts - ${LAST_RESIZE_TS:-0})) -lt "${SHRINK_BOUNCE_S:-1800}" ]
}

ensure() {
  local avail phys want want_new mounted shrink_floor allow_shrink now_ts
  read_learn
  read_state
  sample_peak
  avail="$(available_mib)"
  phys="$(physical_mib)"
  want="$(desired_tier_mib "$avail" "$phys")"
  mounted="$(mounted_tier_mib)"

  if [ "$want" -eq 0 ]; then
    if [ "$mounted" -gt 0 ]; then
      if ! shared_mtime_idle 120; then
        trim_volatile
        PENDING_RESIZE=1
        write_state
        log "可用内存 ${avail}MiB 偏低；共享卷近 120s 仍有写入，独立可变区已清理，待数据静默后自动内部回写并卸载（无需等待任何程序退出）"
      else
        writeback flush
        restore_profile_cache_links
        detach_ram "$MNT"
        PENDING_RESIZE=0
        LOW_STREAK=0
        SHRINK_DIR=0
        SHRINK_TARGET=0
        SHRINK_MOUNT=0
        write_state
        log "可用内存 ${avail}MiB < 2048MiB，已回写并卸载共享内存盘，回退默认磁盘缓存"
      fi
    fi
    return 1
  fi

  if [ "$mounted" -gt 0 ]; then
    # 独立可变区轮转优先：与 Chrome 运行状态无关，随时释放高频可删日志
    trim_volatile
    # 根因级清理：旧版共享卷遗留副本（无引用才删）不再占用共享卷
    purge_legacy_shared_apps
    # 余量低于目标时清理过期可再生缓存（不碰项目数据）
    smart_clean "$avail" "$phys" "$mounted"
    current_usage_mib
    # 清理（旧版残留/过期缓存/可变日志）后必须按最新占用与可用内存重算期望档位：
    # 否则沿用清理前的高占用算出偏大 want，清理释放的容量反而触发扩容，
    # 下一轮占用回落又开始降档计数，形成「扩→缩→扩」的周期性整卷重建。
    avail="$(available_mib)"
    want_new="$(desired_tier_mib "$avail" "$phys")"
    [ "$want_new" -gt 0 ] && want="$want_new"
    # 降档防回弹：缩容后的窗口期内，不允许把卷扩回不大于刚缩掉旧容量，抑制振荡
    if shrink_bounce_blocked "$want" "$mounted"; then
      want="$mounted"
    fi
    # 收缩下限：不得低于当前实际占用 + 外部程序余量目标
    if [ "$want" -lt "$mounted" ]; then
      shrink_floor="$(ceil_tier $((CUR_TOTAL_MIB + $(free_target_mib))))"
      [ "$shrink_floor" -lt "$TIER_MIN_MIB" ] && shrink_floor="$TIER_MIN_MIB"
      [ "$want" -lt "$shrink_floor" ] && want="$shrink_floor"
      [ "$want" -gt "$mounted" ] && want="$mounted"
    fi
    # Chrome 缓存已软链到共享卷时，期望档位不得低于 CHROME_CACHE_MIN_MIB + 安全余量，
    # 避免动态降档把卷压到 34MiB 令 Chrome 缓存写满 / mmap 失效。
    if [ -d "$MNT/Default" ]; then
      chrome_floor="$(chrome_min_tier_mib)"
      [ "$want" -gt 0 ] && [ "$want" -lt "$chrome_floor" ] && want="$chrome_floor"
    fi
    if [ "$mounted" -eq "$want" ]; then
      # 档位已达标：清零方向锚点与待办，但保留累计计数本身（下一轮若再次需要降档可续接）
      SHRINK_DIR=0
      SHRINK_TARGET=0
      SHRINK_MOUNT=0
      PENDING_RESIZE=0
      write_state
      mkdir -p "$MNT/Default" 2>/dev/null || true
      ensure_profile_cache_links
      writeback ensure
      emit_cache "$mounted"
      return 0
    fi
    if [ "$want" -lt "$mounted" ]; then
      # 期望目标方向判定：挂载档位变化时重置锚点；期望目标反转且幅度超过 SHRINK_DIR_MIB
      # 才视为占用趋势真的改变并清零累计；小幅抖动（如 50→46→48→50）只更新锚点不清零，
      # 使小幅降档能在后续轮次续接到达 LOW_STREAK_NEED，不再永久停在 1/3。
      # 方向锚点持久化到 state 文件，进程重启后仍能续接累计，不因重启丢进度。
      if [ "$SHRINK_MOUNT" != "$mounted" ] || [ "$SHRINK_TARGET" -le 0 ]; then
        SHRINK_DIR=1
        SHRINK_TARGET="$want"
        SHRINK_MOUNT="$mounted"
      elif [ "$want" -lt "$SHRINK_TARGET" ]; then
        SHRINK_DIR=1
        SHRINK_TARGET="$want"
      elif [ "$want" -gt "$SHRINK_TARGET" ]; then
        if [ $((want - SHRINK_TARGET)) -ge "$SHRINK_DIR_MIB" ]; then
          SHRINK_DIR=-1
        fi
        SHRINK_TARGET="$want"
      fi
      if [ "$SHRINK_DIR" -gt 0 ]; then
        LOW_STREAK=$((LOW_STREAK + 1))
      elif [ "$SHRINK_DIR" -lt 0 ]; then
        LOW_STREAK=0
      fi
      allow_shrink=0
      [ "$LOW_STREAK" -ge "$LOW_STREAK_NEED" ] && allow_shrink=1
    else
      SHRINK_DIR=0
      SHRINK_TARGET=0
      SHRINK_MOUNT=0
      LOW_STREAK=0
      allow_shrink=1
    fi
    # 扩缩容完全由内存盘内部数据量与 mtime 活跃度决定，不绑定任何程序退出；
    # 扩容即时执行；降档要求连续低占用且共享卷近 120s 无写入，避免复制窗口丢失活跃缓存。
    if [ "$want" -lt "$mounted" ] && { [ "$allow_shrink" -ne 1 ] || ! shared_mtime_idle 120; }; then
      PENDING_RESIZE=1
      write_state
      log "期望 ${want}MiB / 当前 ${mounted}MiB，占用 ${CUR_TOTAL_MIB}MiB；待低占用连续且共享卷 120s 静默后自动内部复制降档（不依赖任何程序退出，${LOW_STREAK}/${LOW_STREAK_NEED}）"
      mkdir -p "$MNT/Default" 2>/dev/null || true
      ensure_profile_cache_links
      writeback ensure
      emit_cache "$mounted"
      return 0
    fi
    writeback flush
    if ! resize_allowed; then
      PENDING_RESIZE=1
      write_state
      log "Chrome 运行中，暂停 ${mounted}MiB -> ${want}MiB 换卷（防止缓存 mmap SIGBUS / 下载中断），待 Chrome 退出后执行"
      mkdir -p "$MNT/Default" 2>/dev/null || true
      ensure_profile_cache_links
      emit_cache "$mounted"
      return 0
    fi
    if resize_ram "$mounted" "$want"; then
      LOW_STREAK=0
      SHRINK_DIR=0
      SHRINK_TARGET=0
      SHRINK_MOUNT=0
      PENDING_RESIZE=0
      write_state
      ensure_profile_cache_links
      writeback ensure
      emit_cache "$want"
      return 0
    fi
    PENDING_RESIZE=1
    write_state
    log "容量调整未完成：当前 ${mounted}MiB / 期望 ${want}MiB（目标 ${CUR_TOTAL_MIB}MiB + 余量 $(free_target_mib)MiB）；旧盘仍被占用时保留旧盘，余量不足会先清理过期缓存，待占用释放后自动换卷"
    emit_cache "$mounted"
    return 0
  fi

  PENDING_RESIZE=0
  LOW_STREAK=0
  SHRINK_DIR=0
  SHRINK_TARGET=0
  SHRINK_MOUNT=0
  if mount_ram "$want"; then
    write_state
    ensure_profile_cache_links
    writeback ensure
    # 开机首次挂载共享卷时同步建立独立可变卷，避免重启后长期缺失需手动 volatile-switch
    ensure_volatile_volume || true
    emit_cache "$want"
    return 0
  fi
  log "内存盘不可用，回退默认磁盘缓存"
  return 1
}

# 输出默认 Chrome 的 CDP 调试端口：复用已运行实例，否则分配空闲端口。
# 供 SwiftUI 主 App / 桌面控件 / Chrome 扩展读取状态指标。
debug_port() {
  local pids pid cmd port
  pids="$(pgrep -x "Google Chrome" 2>/dev/null || true)"
  if [ -n "$pids" ]; then
    for pid in $pids; do
      cmd="$(ps -ww -p "$pid" -o command= 2>/dev/null || true)"
      case "$cmd" in *"--type="*) continue ;; esac
      if [[ "$cmd" == *"--user-data-dir="* ]] && [[ "$cmd" != *"--user-data-dir=$DEFAULT_DIR"* ]]; then
        continue
      fi
      port="$(printf '%s' "$cmd" | grep -oE -- '--remote-debugging-port=[0-9]+' | head -1 | cut -d= -f2)"
      if [ -n "$port" ]; then
        printf '%s\n' "$port"
        return 0
      fi
    done
  fi
  "$PY" -c 'import socket;s=socket.socket();s.bind(("127.0.0.1",0));print(s.getsockname()[1]);s.close()' 2>/dev/null || true
}

volatile_links_on_volume() {
  "$PY" -B -c '
import json, os
home = os.path.expanduser("~")
v = os.path.realpath(os.environ.get("WB_RAM_VOLATILE_MNT", ""))
ram_home = os.environ.get("WB_RAM_HOME", os.path.join(home, "Library/Application Support/RAMCacheManager"))
try:
    d = json.load(open(os.path.join(ram_home, "settings.json"), encoding="utf-8"))
except Exception:
    print(0)
    raise SystemExit
n = 0
for fid, meta in (d.get("user_folders") or {}).items():
    if not isinstance(meta, dict) or not meta.get("enabled"):
        continue
    s = os.path.abspath(os.path.expanduser(str(meta.get("path") or "")))
    if os.path.islink(s) and v and os.path.realpath(s).startswith(v + os.sep):
        n += 1
print(n)
' 2>/dev/null || echo 0
}

volatile_status_fields() {
  local mounted
  if [ -n "$(mounted_volume_dev "$VOLATILE_MNT")" ]; then mounted=1; else mounted=0; fi
  printf 'volatile_volume_mib=%s\nvolatile_mounted=%s\nvolatile_mnt=%s\nvolatile_links_on_volume=%s\n' \
    "$VOLATILE_TIER_MIB" "$mounted" "$VOLATILE_MNT" "$(volatile_links_on_volume)"
}

print_plan() {
  local avail phys want mounted
  read_learn
  read_state
  current_usage_mib
  avail="$(available_mib)"
  phys="$(physical_mib)"
  want="$(desired_tier_mib "$avail" "$phys")"
  mounted="$(mounted_tier_mib)"
  printf 'physical_mib=%s\nmax_tier_mib=%s\navailable_mib=%s\npeak_total_mib=%s\npeak_other_mib=%s\nfree_target_mib=%s\nlow_streak=%s\npending_resize=%s\ndesired_tier_mib=%s\nmanual_tier_mib=%s\nchrome_cache_limit_mib=%s\nmounted_tier_mib=%s\nlearn_boost_mib=%s\nbackoff_cap_mib=%s\nbackoff_level=%s\nquota_shared_action=%s\nquota_shared_target_mib=%s\ncapacity_floor_mib=%s\nvolatile_max_mib=%s\nvolatile_max_age_hours=%s\nvolatile_trim_ready=1\n' \
    "$phys" "$(max_tier_mib "$phys")" "$avail" "$PEAK_TOTAL_MIB" "$PEAK_OTHER_MIB" \
    "$(free_target_mib)" "$LOW_STREAK" "$PENDING_RESIZE" \
    "$want" "$(manual_tier_mib)" "$(cache_size_mib "$want")" "$mounted" \
    "$LEARN_BOOST_MIB" "$LEARN_CAP_MIB" "$BACKOFF_LEVEL" \
    "$LEARN_QUOTA_ACTION" "$LEARN_QUOTA_TARGET_MIB" "$(capacity_floor_mib)" \
    "$VOLATILE_MAX_MIB" "$VOLATILE_MAX_AGE_HOURS"
  volatile_status_fields
}

status() {
  read_learn
  read_state
  current_usage_mib
  local avail phys want mounted
  avail="$(available_mib)"
  phys="$(physical_mib)"
  want="$(desired_tier_mib "$avail" "$phys")"
  mounted="$(mounted_tier_mib)"
  printf 'physical_mib=%s\nmax_tier_mib=%s\navailable_mib=%s\npeak_mib=%s\npeak_total_mib=%s\npeak_other_mib=%s\nfree_target_mib=%s\nlow_streak=%s\npending_resize=%s\ndesired_tier_mib=%s\nmanual_tier_mib=%s\nchrome_cache_limit_mib=%s\nmounted_tier_mib=%s\nlearn_boost_mib=%s\nbackoff_cap_mib=%s\nbackoff_level=%s\nquota_shared_action=%s\nquota_shared_target_mib=%s\ncapacity_floor_mib=%s\nvolatile_max_mib=%s\nvolatile_max_age_hours=%s\nvolatile_trim_ready=1\n' \
    "$phys" "$(max_tier_mib "$phys")" "$avail" "$PEAK_MIB" "$PEAK_TOTAL_MIB" "$PEAK_OTHER_MIB" \
    "$(free_target_mib)" "$LOW_STREAK" "$PENDING_RESIZE" \
    "$want" "$(manual_tier_mib)" "$(cache_size_mib "$want")" "$mounted" \
    "$LEARN_BOOST_MIB" "$LEARN_CAP_MIB" "$BACKOFF_LEVEL" \
    "$LEARN_QUOTA_ACTION" "$LEARN_QUOTA_TARGET_MIB" "$(capacity_floor_mib)" \
    "$VOLATILE_MAX_MIB" "$VOLATILE_MAX_AGE_HOURS"
  volatile_status_fields
}

# 共享内存盘上的 CleanUp 主副本：切盘前强制回写，挂载后确保链接/恢复
writeback() {
  [ -x "$ROOT/Engine/.ram_writeback.py" ] || return 0
  "$PY" -B "$ROOT/Engine/.ram_writeback.py" "$1" >/dev/null 2>&1 || true
}

# 回写守护兜底保活：LaunchAgent 不可用时，由任一 Chrome 入口 ensure 时拉起
ensure_writeback_daemon() {
  # 主程序已统一托管时不再散落拉起，避免重复守护
  [ "${WB_RAM_SUPERVISED:-0}" = "1" ] && return 0
  [ -x "$ROOT/Engine/.ram_writeback.py" ] || return 0
  pgrep -f "$ROOT/Engine/.ram_writeback.py --daemon" >/dev/null 2>&1 && return 0
  "$PY" -B "$ROOT/Engine/.ram_writeback.py" --daemon >/dev/null 2>&1 &
  disown 2>/dev/null || true
}

# 关机/睡眠写盘守卫兜底保活
ensure_writeback_guard() {
  # 主程序已统一托管时不再散落拉起，避免重复守护
  [ "${WB_RAM_SUPERVISED:-0}" = "1" ] && return 0
  [ -x "$ROOT/Scripts/ram_shutdown_guard" ] || return 0
  pgrep -f "$ROOT/Scripts/ram_shutdown_guard" >/dev/null 2>&1 && return 0
  "$ROOT/Scripts/ram_shutdown_guard" "$ROOT" >/dev/null 2>&1 &
  disown 2>/dev/null || true
}

# 多应用纳管回写/清理守护兜底保活
ensure_apps_daemon() {
  # 主程序已统一托管时不再散落拉起，避免重复守护
  [ "${WB_RAM_SUPERVISED:-0}" = "1" ] && return 0
  [ -x "$ROOT/Engine/.ram_apps.py" ] || return 0
  pgrep -f "$ROOT/Engine/.ram_apps.py --daemon" >/dev/null 2>&1 && return 0
  "$PY" -B "$ROOT/Engine/.ram_apps.py" --daemon >/dev/null 2>&1 &
  disown 2>/dev/null || true
}

# 保持官方 Chrome bundle 签名有效：禁止替换主二进制/app.icns
# 替换会破坏 Google 代码签名，Chrome 无法读取 Keychain "Chrome Safe Storage"，
# 触发「请重新启动浏览器，以加载个人资料数据并确保其始终处于加密状态」并导致无法登录。
ensure_chrome_bundle() {
  local app="/Applications/Google Chrome.app"
  local bin="$app/Contents/MacOS/Google Chrome"
  local real="$bin.real"
  local icon="$app/Contents/Resources/app.icns"
  local icon_backup="$RAM_HOME/logs/Chrome原图标备份_20261222.icns"
  [ -d "$app" ] || return 0
  if codesign --verify --strict "$app" >/dev/null 2>&1 && [ ! -e "$real" ]; then
    return 0
  fi
  default_chrome_running && return 0
  local fixed=0
  if [ -e "$real" ]; then
    local archive="$RAM_HOME/archive/Chrome签名修复_$(date '+%Y%m%d_%H%M%S')"
    mkdir -p "$archive" 2>/dev/null || true
    if mv "$real" "$archive/GoogleChrome.real" 2>/dev/null; then
      fixed=1
    fi
  fi
  if head -1 "$bin" 2>/dev/null | grep -q '^#!/bin/bash'; then
    local src=""
    for c in "$RAM_HOME/archive"/Chrome签名修复_*/GoogleChrome.real \
             "$RAM_HOME/archive"/Chrome单图标_*/GoogleChrome_real_恢复备份 \
             "$RAM_HOME/archive"/Chrome单图标_*/GoogleChrome_原始主二进制; do
      [ -x "$c" ] && { src="$c"; break; }
    done
    if [ -n "$src" ] && cp -p "$src" "$bin" 2>/dev/null; then
      chmod 755 "$bin" 2>/dev/null || true
      fixed=1
    fi
  fi
  if [ -f "$icon_backup" ] && [ ! "$(shasum -a 256 "$icon" 2>/dev/null | awk '{print $1}')" = "$(shasum -a 256 "$icon_backup" 2>/dev/null | awk '{print $1}')" ]; then
    if ! codesign --verify --strict "$app" >/dev/null 2>&1; then
      cp -p "$icon_backup" "$icon" 2>/dev/null && fixed=1
    fi
  fi
  local p
  for p in "$app" "$app/Contents/Frameworks" \
           "$app/Contents/Frameworks/Google Chrome Framework.framework" \
           "$app/Contents/Frameworks/Google Chrome Framework.framework/Versions"; do
    [ -e "$p" ] && xattr -c "$p" 2>/dev/null || true
  done
  if codesign --verify --strict "$app" >/dev/null 2>&1; then
    [ "$fixed" -eq 1 ] && log "Chrome bundle 签名已自愈（官方主二进制与图标，无 shim）"
  else
    log "警告：Chrome bundle 签名仍异常，请重新签名 Google Chrome.app 后重试"
  fi
}

# 指标守护兜底保活：仅当 127.0.0.1:18923 无响应时拉起（现有 LaunchAgent 每 300 秒调用 ensure）
ensure_hud() {
  # 主程序已统一托管时不再散落拉起，避免重复守护
  [ "${WB_RAM_SUPERVISED:-0}" = "1" ] && return 0
  [ "${WB_RAM_HUD:-1}" = "1" ] || return 0
  local hud="$ROOT/Engine/.ram_hud.py"
  [ -x "$hud" ] || return 0
  curl -s --max-time 2 http://127.0.0.1:18923/metrics >/dev/null 2>&1 && return 0
  "$PY" -B "$hud" --daemon >/dev/null 2>&1 &
  disown 2>/dev/null || true
}

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")/.." && pwd)"
export WB_REPO="$ROOT"

case "${1:-ensure}" in
  testonly) : ;;  # 测试：仅加载函数定义，不执行动作
  # Chrome 退出事件（SingletonLock 删除）由 launchd WatchPaths 触发：
  # 旧实现只有 300s StartInterval，用户退出后马上重开 Chrome 会抢在轮询前重建真实磁盘缓存目录。
  # 这里先短暂等待主进程真正退出（退出瞬间锁先删、进程后消失），再立即 ensure 完成换链；
  # 若 Chrome 仍在运行（启动事件触发）则照常走 ensure，运行中跳过换链不影响写入。
  watch-chrome)
    _i=""
    for _i in 1 2 3 4 5 6 7 8 9 10; do
      default_chrome_running || break
      sleep 0.2
    done
    ensure; ensure_writeback_daemon; ensure_writeback_guard; ensure_apps_daemon; ensure_chrome_bundle; ensure_hud ;;
  # 由主程序 DaemonSupervisor 托管的常驻循环：监听 Chrome SingletonLock 退出边沿并立即换链
  watch-loop)
    _lock="$HOME/Library/Application Support/Google/Chrome/SingletonLock"
    _prev=0
    _last_ensure="$(date +%s)"
    while :; do
      if [ -e "$_lock" ]; then _cur=1; else _cur=0; fi
      if [ "$_prev" = "1" ] && [ "$_cur" = "0" ]; then
        "$0" watch-chrome >/dev/null 2>&1 || true
      fi
      _prev="$_cur"
      # 周期自检（300s）：Chrome 长时间不退出时也要推进扩容/清理过期缓存，避免动态容量停滞把卷写满
      _now="$(date +%s)"
      if [ $((_now - _last_ensure)) -ge 300 ]; then
        _last_ensure="$_now"
        "$0" ensure >/dev/null 2>&1 || true
      fi
      sleep 2
    done ;;
  ensure) ensure; ensure_writeback_daemon; ensure_writeback_guard; ensure_apps_daemon; ensure_chrome_bundle; ensure_hud ;;
  # 独立可变区即时轮转：不检查 Chrome、不重建卷、不换链；任意时刻可安全清理高频可删数据
  trim)
    read_learn
    read_state
    sample_peak
    current_usage_mib
    trim_volatile
    purge_legacy_shared_apps
    avail="$(available_mib)"; phys="$(physical_mib)"; mounted="$(mounted_tier_mib)"
    smart_clean "$avail" "$phys" "$mounted"
    current_usage_mib
    printf 'trim_done=1 current_mib=%s mounted_mib=%s volatile_max_mib=%s volatile_max_age_hours=%s\n' \
      "$CUR_TOTAL_MIB" "$mounted" "$VOLATILE_MAX_MIB" "$VOLATILE_MAX_AGE_HOURS"
    ;;
  volatile-switch)
    ensure_volatile_volume && switch_volatile_logs && trim_volatile
    volatile_status_fields ;;
  status) status ;;
  plan) print_plan ;;
  port) debug_port ;;
  clear)
    writeback flush
    [ -x "$ROOT/Engine/.ram_apps.py" ] && "$PY" -B "$ROOT/Engine/.ram_apps.py" --flush >/dev/null 2>&1 || true
    restore_profile_cache_links
    detach_ram "$MNT"
    log "已回写并手动卸载共享内存盘（非 Chrome 数据未迁移，默认 Chrome 回退磁盘缓存）"
    ;;
  profile-link) shift; cmd_profile_link 1 "${1:-}"; exit $? ;;
  profile-unlink) shift; cmd_profile_link 0 "${1:-}"; exit $? ;;
  profile-sublink) shift; cmd_profile_sublink "${1:-}" "${2:-}" "${3:-}" "${4:-}"; exit $? ;;
  *) echo "用法: $0 [ensure|trim|volatile-switch|status|plan|port|clear|profile-link <空间>|profile-unlink <空间>|profile-sublink <1|0> <空间> <croot|lroot> <子目录>]" >&2; exit 2 ;;
esac
