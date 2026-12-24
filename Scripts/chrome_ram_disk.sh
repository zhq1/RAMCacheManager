#!/bin/bash
# 共享内存盘智能容量管理（Chrome 缓存 + 其它项目共用同一卷）
# 约束：
#   1) 容量档位按整卷实时占用/峰值 + 外部程序可用余量动态计算
#   2) Chrome 缓存上限 = 档位 - 其它项目峰值 - 预留空间，避免挤占其它项目
#   3) RAM disk 不能原地 resize；切盘时全量复制（含 Chrome Default），不丢数据
#   4) 扩容立即触发；收缩需连续 3 次低占用且不低于当前占用+余量目标（迟滞防抖）
#   5) 无法扩容且余量不足时，仅按 mtime 清理过期可再生缓存，不碰项目数据
#   6) 可用内存 < 2 GiB 时卸载回退；< 5 GiB 时只允许满足当前占用所需的最小档位
#   7) 默认 Chrome 运行时不切盘，记录 pending_resize，退出后执行
#   8) 任何失败都保留旧盘并输出空值/旧值 → 调用方安全回退
# 用法：chrome_ram_disk.sh [ensure|status|plan|port|clear]
set -u

RAM_HOME="${WB_RAM_HOME:-$HOME/Library/Application Support/RAMCacheManager}"
VOL="ChromeRAMCache"
MNT="${WB_RAM_MNT:-/Volumes/$VOL}"
STATE="${WB_RAM_STATE_FILE:-$RAM_HOME/logs/chrome_ram_disk.state}"
# 学习状态与容量状态同目录，测试隔离 WB_RAM_STATE_FILE 时自动隔离学习输入
LEARN_STATE="${WB_RAM_LEARN_STATE:-$(dirname "$STATE")/ram_learn.state}"
LOG="$RAM_HOME/logs/chrome_ram_disk.log"
DEFAULT_DIR="$HOME/Library/Application Support/Google/Chrome"
TIER_STEP_MIB=128
TIER_MIN_MIB=128
HEADROOM_MIB=64
CHROME_CACHE_MIN_MIB=48
# 外部程序检测剩余空间的最低可用余量：硬下限 + 峰值比例（越大越不易被程序放弃）
FREE_RESERVE_MIB="${WB_RAM_FREE_RESERVE_MIB:-128}"
FREE_RATIO_PCT="${WB_RAM_FREE_RATIO_PCT:-25}"
LOW_STREAK_NEED="${WB_RAM_LOW_STREAK_NEED:-3}"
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
  out="$(/usr/bin/python3 -B - "$LEARN_STATE" <<'PY' 2>/dev/null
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
}

mib_or_zero() {
  case "${1:-}" in ''|*[!0-9]*) echo 0 ;; *) echo "$1" ;; esac
}

ceil_tier() {
  local need="$1" steps
  steps=$((need / TIER_STEP_MIB))
  [ $((need % TIER_STEP_MIB)) -gt 0 ] && steps=$((steps + 1))
  echo $((steps * TIER_STEP_MIB))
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
  PEAK_MIB="$PEAK_TOTAL_MIB"
}

write_state() {
  mkdir -p "$(dirname "$STATE")" 2>/dev/null || true
  printf 'peak_mib=%s\npeak_total_mib=%s\npeak_other_mib=%s\nlow_streak=%s\npending_resize=%s\npeak_date=%s\nupdated=%s\n' \
    "$PEAK_TOTAL_MIB" "$PEAK_TOTAL_MIB" "$PEAK_OTHER_MIB" "$LOW_STREAK" "$PENDING_RESIZE" \
    "$(date '+%F')" "$(date '+%F %T')" \
    > "$STATE" 2>/dev/null || true
}

# 外部程序可见的可用余量目标：硬下限与峰值占比取大
free_target_mib() {
  local by_ratio
  by_ratio=$((PEAK_TOTAL_MIB * FREE_RATIO_PCT / 100))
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

# 仅当已达容量上限（或内存紧张）且剩余低于余量目标时清理过期可再生缓存
smart_clean() {
  local avail="$1" phys="$2" mounted="$3" cleaner max free_kb free_now target out deleted freed
  cleaner="$ROOT/Engine/.ram_cache_clean.py"
  [ -x "$cleaner" ] && [ -d "$MNT" ] || return 0
  max="$(max_tier_mib "$phys")"
  { [ "$mounted" -ge "$max" ] || [ "$avail" -lt 5120 ]; } || return 0
  free_kb="$(df -k "$MNT" 2>/dev/null | awk 'NR==2{print $4}')"
  free_now=$(( $(mib_or_zero "$free_kb") / 1024 ))
  target="$(free_target_mib)"
  [ "$free_now" -ge "$target" ] && return 0
  case "$BACKOFF_LEVEL" in PRESSURE|CRITICAL) CLEAN_MAX_AGE_HOURS=1 ;; esac
  out="$(/usr/bin/python3 -B "$cleaner" --mnt "$MNT" --reserve-mib "$target" \
          --max-age-hours "$CLEAN_MAX_AGE_HOURS" 2>/dev/null)" || return 0
  deleted="$(printf '%s' "$out" | /usr/bin/python3 -c 'import sys,json;print(json.load(sys.stdin).get("deleted_files",0))' 2>/dev/null || echo 0)"
  freed="$(printf '%s' "$out" | /usr/bin/python3 -c 'import sys,json;print(json.load(sys.stdin).get("freed_mib",0))' 2>/dev/null || echo 0)"
  [ "$deleted" -gt 0 ] && log "智能清理过期缓存：删除 ${deleted} 个文件，释放 ${freed} MiB（余量目标 ${target} MiB）"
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

# 期望档位 MiB：按整卷峰值/实时占用 + 外部程序可用余量目标向上取整
desired_tier_mib() {
  local avail="$1" phys="$2" max need need_now tier low_floor low_cap
  max="$(max_tier_mib "$phys")"
  if [ "$avail" -lt 2048 ] || [ "$BACKOFF_LEVEL" = "CRITICAL" ]; then
    echo 0
    return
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
  need=$((PEAK_TOTAL_MIB + HEADROOM_MIB + LEARN_BOOST_MIB))
  need_now=$((CUR_TOTAL_MIB + $(free_target_mib)))
  [ "$need_now" -gt "$need" ] && need="$need_now"
  tier="$(ceil_tier "$need")"
  [ "$tier" -lt "$TIER_MIN_MIB" ] && tier="$TIER_MIN_MIB"
  [ "$tier" -gt "$max" ] && tier="$max"
  # 内存偏紧时不允许虚增档位，但必须容纳当前实际占用
  if [ "$avail" -lt 5120 ]; then
    low_floor=$((PEAK_TOTAL_MIB + 16))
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
          tier="$LEARN_QUOTA_TARGET_MIB"
        fi
        ;;
    esac
    [ "$tier" -gt "$max" ] && tier="$max"
    [ "$tier" -lt "$TIER_MIN_MIB" ] && tier="$TIER_MIN_MIB"
  fi
  echo "$tier"
}

# Chrome 缓存上限 MiB：扣除非 Chrome 项目峰值与预留空间
cache_size_mib() {
  local tier="$1" cache hard
  [ "$tier" -le 0 ] && { echo 0; return; }
  cache=$((tier - PEAK_OTHER_MIB - HEADROOM_MIB))
  [ "$cache" -lt "$CHROME_CACHE_MIN_MIB" ] && cache="$CHROME_CACHE_MIN_MIB"
  hard=$((tier - 16))
  [ "$hard" -lt "$CHROME_CACHE_MIN_MIB" ] && hard="$CHROME_CACHE_MIN_MIB"
  [ "$cache" -gt "$hard" ] && cache="$hard"
  echo "$cache"
}

# 输出给调用方：第 1 行缓存目录，第 2 行 --disk-cache-size 字节数
emit_cache() {
  local tier="$1" mib bytes
  mib="$(cache_size_mib "$tier")"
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
# 写死 /Volumes/ChromeRAMCacheNew 会导致 ditto 失败且遗留一个桌面可见的 browse 卷。
ram_mount_of_dev() {
  [ -n "${1:-}" ] || return 0
  diskutil info "$1" 2>/dev/null | awk -F': *' '/Mount Point/{sub(/[[:space:]]+$/,"",$2); print $2; exit}'
}

detach_dev() {
  local dev="${1:-}"
  [ -n "$dev" ] || return 0
  hdiutil detach "$dev" -force >/dev/null 2>&1 || diskutil eject "$dev" >/dev/null 2>&1 || true
}

detach_ram() {
  local mount="${1:-$MNT}" dev
  dev="$(ram_device "$mount")"
  [ -z "$dev" ] && return 0
  detach_dev "$dev"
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
  sectors=$((tier * 2048))
  dev="$(hdiutil attach -nomount "ram://$sectors" 2>&1 | awk '/\/dev\/disk[0-9]/{print $1; exit}')"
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
  mkdir -p "$MNT/Default" 2>/dev/null || true
  log "已挂载 ${tier}MiB 共享内存盘（${dev}，整卷峰值 ${PEAK_TOTAL_MIB}MiB，其它项目峰值 ${PEAK_OTHER_MIB}MiB）"
  return 0
}

# 扩容/降档：新建盘后全量复制（含 Chrome Default 缓存与项目数据），不丢数据
resize_ram() {
  local old_tier="$1" new_tier="$2" new_vol="${VOL}New" new_mnt="/Volumes/${VOL}New"
  local dev old_dev sectors old_kb new_kb floor_kb p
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
  detach_dev "$old_dev"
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
  log "容量调整：${old_tier}MiB -> ${new_tier}MiB（整卷峰值 ${PEAK_TOTAL_MIB}MiB，余量目标 $(free_target_mib)MiB）"
  return 0
}

# 默认 Chrome profile 缓存目录软链到共享内存盘：
# 无论从 Dock 官方 Chrome 直接启动（不带 --disk-cache-dir），还是经内存盘启动器启动，
# 默认 profile 的离线缓存/代码缓存/GPU 缓存都落内存盘，避免点 Dock 图标时缓存回到 SSD。
# 只操作可再生缓存目录；Cookie/登录态/数据库/Preferences 永不触碰；Chrome 运行中跳过。
profile_cache_root() {
  printf '%s/Default/Default\n' "$MNT"
}

# 单个缓存目录 -> 内存盘软链：已有本地目录先 ditto 合并再原子替换；已是软链则跳过
_link_cache_dir() {
  local src="$1" dst="$2" bak
  [ -e "$dst" ] || mkdir -p "$dst" 2>/dev/null || return 1
  [ -L "$src" ] && return 1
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
  [ -d "$MNT/Default/Default" ] || return 0
  default_chrome_running && return 0
  local croot="$HOME/Library/Application Support/Google/Chrome"
  local lroot="$HOME/Library/Caches/Google/Chrome"
  local prof base sub src dst linked=0
  for base in "$croot" "$lroot"; do
    for prof in "$base"/*; do
      [ -d "$prof" ] || continue
      [ -L "$prof" ] && continue
      case "$(basename "$prof")" in Ident-*|System*) continue ;; esac
      if [ "$base" = "$croot" ]; then
        [ -f "$prof/Preferences" ] || continue
        for sub in "Cache" "Code Cache" "GPUCache" "DawnGraphiteCache" "DawnWebGPUCache"; do
          src="$prof/$sub"
          dst="$MNT/Default/Default/$sub"
          if _link_cache_dir "$src" "$dst"; then linked=1; fi
        done
      else
        for sub in "Cache" "Code Cache"; do
          src="$prof/$sub"
          dst="$MNT/Default/Default/$sub"
          if _link_cache_dir "$src" "$dst"; then linked=1; fi
        done
      fi
    done
  done
  # 首次启动前 ~/Library/Caches/Google/Chrome/Default 可能尚不存在：主动预建软链，避免 Chrome 自建真实目录写盘
  local ldef="$lroot/Default"
  [ -d "$ldef" ] || mkdir -p "$ldef" 2>/dev/null || true
  for sub in "Cache" "Code Cache"; do
    if _link_cache_dir "$ldef/$sub" "$MNT/Default/Default/$sub"; then linked=1; fi
  done
  [ "$linked" = 1 ] && log "Chrome 默认 profile 缓存已软链到内存盘（Cache/Code Cache/GPUCache/Dawn* -> $MNT/Default/Default）"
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

ensure() {
  local avail phys want mounted shrink_floor allow_shrink
  read_learn
  read_state
  sample_peak
  avail="$(available_mib)"
  phys="$(physical_mib)"
  want="$(desired_tier_mib "$avail" "$phys")"
  mounted="$(mounted_tier_mib)"

  if [ "$want" -eq 0 ]; then
    if [ "$mounted" -gt 0 ]; then
      if default_chrome_running; then
        PENDING_RESIZE=1
        write_state
        log "可用内存 ${avail}MiB 偏低，但默认 Chrome 在运行，暂不卸载（退出后降档）"
      else
        writeback flush
        restore_profile_cache_links
        detach_ram "$MNT"
        PENDING_RESIZE=0
        LOW_STREAK=0
        write_state
        log "可用内存 ${avail}MiB < 2048MiB，已回写并卸载共享内存盘，回退默认磁盘缓存"
      fi
    fi
    return 1
  fi

  if [ "$mounted" -gt 0 ]; then
    # 已达容量上限且余量不足时，仅清理过期可再生缓存（不碰项目数据）
    smart_clean "$avail" "$phys" "$mounted"
    current_usage_mib
    # 收缩下限：不得低于当前实际占用 + 外部程序余量目标
    if [ "$want" -lt "$mounted" ]; then
      shrink_floor="$(ceil_tier $((CUR_TOTAL_MIB + $(free_target_mib))))"
      [ "$shrink_floor" -lt "$TIER_MIN_MIB" ] && shrink_floor="$TIER_MIN_MIB"
      [ "$want" -lt "$shrink_floor" ] && want="$shrink_floor"
      [ "$want" -gt "$mounted" ] && want="$mounted"
    fi
    if [ "$mounted" -eq "$want" ]; then
      LOW_STREAK=0
      PENDING_RESIZE=0
      write_state
      mkdir -p "$MNT/Default" 2>/dev/null || true
      ensure_profile_cache_links
      writeback ensure
      emit_cache "$mounted"
      return 0
    fi
    if [ "$want" -lt "$mounted" ]; then
      LOW_STREAK=$((LOW_STREAK + 1))
      allow_shrink=0
      [ "$LOW_STREAK" -ge "$LOW_STREAK_NEED" ] && allow_shrink=1
    else
      LOW_STREAK=0
      allow_shrink=1
    fi
    if default_chrome_running || { [ "$want" -lt "$mounted" ] && [ "$allow_shrink" -ne 1 ]; }; then
      PENDING_RESIZE=1
      write_state
      log "期望 ${want}MiB / 当前 ${mounted}MiB，${LOW_STREAK}/${LOW_STREAK_NEED} 次低占用或 Chrome 运行中，暂不重建（pending_resize=1）"
      mkdir -p "$MNT/Default" 2>/dev/null || true
      ensure_profile_cache_links
      writeback ensure
      emit_cache "$mounted"
      return 0
    fi
    writeback flush
    if resize_ram "$mounted" "$want"; then
      LOW_STREAK=0
      PENDING_RESIZE=0
      write_state
      ensure_profile_cache_links
      writeback ensure
      emit_cache "$want"
      return 0
    fi
    PENDING_RESIZE=1
    write_state
    emit_cache "$mounted"
    return 0
  fi

  PENDING_RESIZE=0
  LOW_STREAK=0
  if mount_ram "$want"; then
    write_state
    ensure_profile_cache_links
    writeback ensure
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
  /usr/bin/python3 -c 'import socket;s=socket.socket();s.bind(("127.0.0.1",0));print(s.getsockname()[1]);s.close()' 2>/dev/null || true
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
  printf 'physical_mib=%s\nmax_tier_mib=%s\navailable_mib=%s\npeak_total_mib=%s\npeak_other_mib=%s\nfree_target_mib=%s\nlow_streak=%s\npending_resize=%s\ndesired_tier_mib=%s\nchrome_cache_limit_mib=%s\nmounted_tier_mib=%s\nlearn_boost_mib=%s\nbackoff_cap_mib=%s\nbackoff_level=%s\nquota_shared_action=%s\nquota_shared_target_mib=%s\n' \
    "$phys" "$(max_tier_mib "$phys")" "$avail" "$PEAK_TOTAL_MIB" "$PEAK_OTHER_MIB" \
    "$(free_target_mib)" "$LOW_STREAK" "$PENDING_RESIZE" \
    "$want" "$(cache_size_mib "$want")" "$mounted" \
    "$LEARN_BOOST_MIB" "$LEARN_CAP_MIB" "$BACKOFF_LEVEL" \
    "$LEARN_QUOTA_ACTION" "$LEARN_QUOTA_TARGET_MIB"
}

status() {
  read_learn
  read_state
  local avail phys want mounted
  avail="$(available_mib)"
  phys="$(physical_mib)"
  want="$(desired_tier_mib "$avail" "$phys")"
  mounted="$(mounted_tier_mib)"
  printf 'physical_mib=%s\nmax_tier_mib=%s\navailable_mib=%s\npeak_mib=%s\npeak_total_mib=%s\npeak_other_mib=%s\nfree_target_mib=%s\nlow_streak=%s\npending_resize=%s\ndesired_tier_mib=%s\nchrome_cache_limit_mib=%s\nmounted_tier_mib=%s\nlearn_boost_mib=%s\nbackoff_cap_mib=%s\nbackoff_level=%s\nquota_shared_action=%s\nquota_shared_target_mib=%s\n' \
    "$phys" "$(max_tier_mib "$phys")" "$avail" "$PEAK_MIB" "$PEAK_TOTAL_MIB" "$PEAK_OTHER_MIB" \
    "$(free_target_mib)" "$LOW_STREAK" "$PENDING_RESIZE" \
    "$want" "$(cache_size_mib "$want")" "$mounted" \
    "$LEARN_BOOST_MIB" "$LEARN_CAP_MIB" "$BACKOFF_LEVEL" \
    "$LEARN_QUOTA_ACTION" "$LEARN_QUOTA_TARGET_MIB"
}

# 共享内存盘上的 CleanUp 主副本：切盘前强制回写，挂载后确保链接/恢复
writeback() {
  [ -x "$ROOT/Engine/.ram_writeback.py" ] || return 0
  /usr/bin/python3 -B "$ROOT/Engine/.ram_writeback.py" "$1" >/dev/null 2>&1 || true
}

# 回写守护兜底保活：LaunchAgent 不可用时，由任一 Chrome 入口 ensure 时拉起
ensure_writeback_daemon() {
  [ -x "$ROOT/Engine/.ram_writeback.py" ] || return 0
  pgrep -f "$ROOT/Engine/.ram_writeback.py --daemon" >/dev/null 2>&1 && return 0
  /usr/bin/python3 -B "$ROOT/Engine/.ram_writeback.py" --daemon >/dev/null 2>&1 &
  disown 2>/dev/null || true
}

# 关机/睡眠写盘守卫兜底保活
ensure_writeback_guard() {
  [ -x "$ROOT/Scripts/ram_shutdown_guard" ] || return 0
  pgrep -f "$ROOT/Scripts/ram_shutdown_guard" >/dev/null 2>&1 && return 0
  "$ROOT/Scripts/ram_shutdown_guard" "$ROOT" >/dev/null 2>&1 &
  disown 2>/dev/null || true
}

# 多应用纳管回写/清理守护兜底保活
ensure_apps_daemon() {
  [ -x "$ROOT/Engine/.ram_apps.py" ] || return 0
  pgrep -f "$ROOT/Engine/.ram_apps.py --daemon" >/dev/null 2>&1 && return 0
  /usr/bin/python3 -B "$ROOT/Engine/.ram_apps.py" --daemon >/dev/null 2>&1 &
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
  [ "${WB_RAM_HUD:-1}" = "1" ] || return 0
  local hud="$ROOT/Engine/.ram_hud.py"
  [ -x "$hud" ] || return 0
  curl -s --max-time 2 http://127.0.0.1:18923/metrics >/dev/null 2>&1 && return 0
  /usr/bin/python3 -B "$hud" --daemon >/dev/null 2>&1 &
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
  ensure) ensure; ensure_writeback_daemon; ensure_writeback_guard; ensure_apps_daemon; ensure_chrome_bundle; ensure_hud ;;
  status) status ;;
  plan) print_plan ;;
  port) debug_port ;;
  clear)
    writeback flush
    [ -x "$ROOT/Engine/.ram_apps.py" ] && /usr/bin/python3 -B "$ROOT/Engine/.ram_apps.py" --flush >/dev/null 2>&1 || true
    restore_profile_cache_links
    detach_ram "$MNT"
    log "已回写并手动卸载共享内存盘（非 Chrome 数据未迁移，默认 Chrome 回退磁盘缓存）"
    ;;
  *) echo "用法: $0 [ensure|status|plan|port|clear]" >&2; exit 2 ;;
esac
