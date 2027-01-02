#!/bin/bash
# 内存盘域唯一入口：容量策略 / 指标守护 / 状态扩展 / CleanUp 与多应用纳管 / nettop 清理
# 内部引擎 Scripts/chrome_ram_disk.sh 供 LaunchAgent 与拦截器调用，不直接面向用户。
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
RAM_HOME="${WB_RAM_HOME:-$HOME/Library/Application Support/RAMCacheManager}"
export WB_RAM_HOME="$RAM_HOME"
ENGINE="$REPO/Scripts/chrome_ram_disk.sh"
# 任意电脑可移植：解析可用 Python 3（WB_RAM_PYTHON > Homebrew/框架/PATH > 系统 CLT）
# 跳过无 Command Line Tools 时的 /usr/bin/python3 占位（会弹安装提示且无法运行）
resolve_python() {
  local _p
  if [ -n "${WB_RAM_PYTHON:-}" ] && "${WB_RAM_PYTHON}" -c 'import sys; raise SystemExit(0 if sys.version_info[0] >= 3 else 1)' >/dev/null 2>&1; then
    echo "${WB_RAM_PYTHON}"; return 0
  fi
  for _p in /opt/homebrew/bin/python3 /usr/local/bin/python3 \
            /Library/Frameworks/Python.framework/Versions/Current/bin/python3; do
    [ -n "$_p" ] && [ -x "$_p" ] || continue
    "$_p" -c 'import sys; raise SystemExit(0 if sys.version_info[0] >= 3 else 1)' >/dev/null 2>&1 \
      && { echo "$_p"; return 0; }
  done
  # 系统 /usr/bin/python3 仅在已装 Command Line Tools 时可用（否则是弹安装提示的占位）
  if [ -x /usr/bin/python3 ] && { [ -x /Library/Developer/CommandLineTools/usr/bin/python3 ] \
       || /usr/bin/xcode-select -p >/dev/null 2>&1; } \
     && /usr/bin/python3 -c 'import sys; raise SystemExit(0 if sys.version_info[0] >= 3 else 1)' >/dev/null 2>&1; then
    echo /usr/bin/python3; return 0
  fi
  # PATH 里的 python3 放最后（可能是 WorkBuddy 等工具自带解释器，不适合写入 root LaunchDaemon）
  _p="$(command -v python3 2>/dev/null || true)"
  if [ -n "$_p" ] && [ -x "$_p" ] && [ "$_p" != "/usr/bin/python3" ] \
     && "$_p" -c 'import sys; raise SystemExit(0 if sys.version_info[0] >= 3 else 1)' >/dev/null 2>&1; then
    echo "$_p"; return 0
  fi
  command -v python3 2>/dev/null || echo /usr/bin/python3
}
PY="$(resolve_python)"
export WB_RAM_MNT="${WB_RAM_MNT:-/Volumes/${WB_RAM_VOLUME_NAME:-RAMcache}}"
export WB_RAM_VOLUME_NAME="${WB_RAM_VOLUME_NAME:-RAMcache}"

WB="$REPO/Engine/.ram_writeback.py"
APPS="$REPO/Engine/.ram_apps.py"
SOCIAL="$REPO/Engine/.ram_social.py"
LEARN="$REPO/Engine/.ram_learn.py"
PROJECTS="$REPO/Engine/.ram_projects.py"
IO="$REPO/Engine/.ram_io.py"
BLOCKS="$REPO/Engine/.ram_blocks.py"
export WB_REPO="$REPO"

usage() {
  cat <<'EOF'
用法: Scripts/内存盘.command <子命令> [参数]

容量策略（透传内部引擎 chrome_ram_disk.sh）:
  status                 查看档位/峰值/缓存上限
  plan                   只读输出容量决策（不写 state、不改盘）
  ensure                 按实时占用与余量目标确保内存盘（默认入口自动调用）
  clear                  手动卸载内存盘（不迁移非 Chrome 数据）
  port                   查看 CDP 调试端口

守护与展示:
  agent [hud|writeback|apps|social|trace|all]  安装/刷新 LaunchAgent（默认 all）
  ext                    加载并固定「RAMcache 状态」扩展

CleanUp 纳管:
  cleanup migrate        备份迁移 CleanUp 缓存/高频记录到内存盘
  cleanup rollback       强制回写后撤销符号链接
  cleanup status         查看链接/变更量/上次回写

多应用纳管（QQ / 微信 / WorkBuddy / 编译缓存 / 系统缓存）:
  apps plan              只读枚举全部纳管目标与状态
  apps migrate           备份迁移可纳管目标（应用运行中自动跳过；--only 可指定）
  apps rollback          强制回写后撤销符号链接并还原
  apps restore-sensitive 将 QQ Cookie/偏好/窗口状态/HTTPStorages 从内存盘还原回真实磁盘
  apps flush             立即回写重要目标（--force 忽略阈值）
  apps clean             按 mtime/上限清理可再生缓存（--dry-run 仅预览）
  apps env               输出 GOCACHE 等环境变量

微信/QQ 容器内独立内存盘（图片/视频高频缓存）:
  social plan            只读列出 5 个独立卷与挂载/链接状态
  social migrate         容器内建独立卷并迁移图片/视频与缓存/日志（应用运行中跳过；退出后守护 60s 内自动迁移）
  social rollback        强制回写后撤销相对链接并卸载容器内卷
  social flush           手动强制回写全部图片视频到磁盘（关机/睡眠守护同用；缓存/日志不回写）
  social clean           清理内存盘 cache/log（cache 24h / log 12h TTL；>60% 高水位按最旧删到 40%）
  social clean-media     自动清理过期/超水位聊天图片视频缓存（默认 30 天 TTL + 80% 高水位，--dry-run 预览）
  social daily-clean     立即执行每日清理：内存盘图片/视频 + 缓存(24h TTL) + 日志(1h TTL) + 磁盘残留可下载缓存(1 天 TTL；--dry-run 预览；守护每天自动执行)
  social rebalance       只读评估各卷目标容量（加 --apply 在应用未运行时右调并回收内存）

项目分区与读写统计:
  projects               列出全部项目分区（Chrome 各身份/QQ 各账号/微信/各应用/编译缓存）
  projects open <id>     在 Finder 中打开对应项目分区
  io show [--days N]     查看按天统计的各项目读取/写入数据量
  io reset               清空读写统计
  blocks status          分块内存池只读状态（小块起始/目录索引/块用量；原型，默认不接管在线卷）
  blocks --place NAME [--need-mib N] --apply --backend hdiutil  真实挂载并按需开块（需显式 --apply）
  blocks --remove NAME --shrink --apply --backend hdiutil       删除目录并收缩释放空块

自学习与物理内存退避（读热下沉磁盘 / 写热扩容+定期删除 / 全局内存预算）:
  learn status           查看分类决策、退避级别与下沉/清理统计
  learn plan             只读试算（不写 state、不动文件）
  learn run              立即执行一轮观测与动作
  learn backoff          仅输出真实物理内存退避计算
  learn rebalance        只读输出各卷目标容量与可回收物理内存
  learn quota            只读输出空间-时间学习配额（扩容/缩减/保持）
  learn reset            清除学习状态（已下沉磁盘文件保留）

排障:
  nettop                 强制清理异常 nettop 进程
  help                   显示本帮助

可视化（仅桌面可拖动/可缩放图表控件；项目分区按类型排序、真实磁盘写入、逐项点击直接清理）:
  ui install             构建并安装 LaunchAgent（登录自启，仅桌面控件）
  ui start|stop|status   启动 / 停止 / 查看运行状态
  ui build               仅重新编译通用二进制（x86_64 + arm64）
EOF
}

engine_cmd() {
  local cmd="$1"; shift
  [ -x "$ENGINE" ] || { echo "缺少内部引擎: $ENGINE" >&2; exit 1; }
  exec "$ENGINE" "$cmd" "$@"
}

cmd_ext() {
  local dir="$REPO/Scripts/Chrome缓存状态扩展"
  local ext_id="enamknomooepoooohljcenimkmgkjadc" variant_dir=""
  # 统一安装脚本按「身份链接拦截器是否安装」部署两份变体；优先使用已部署目录，未部署时回退仓库源目录
  if [ -f "$RAM_HOME/chrome_ext_variant.json" ]; then
    variant_dir="$("$PY" -I -B - "$RAM_HOME/chrome_ext_variant.json" <<'PYEOF'
import json, sys
try:
    print(json.load(open(sys.argv[1], encoding="utf-8")).get("install_dir", ""))
except Exception:
    print("")
PYEOF
)"
    [ -n "$variant_dir" ] && [ -f "$variant_dir/manifest.json" ] && dir="$variant_dir"
  fi
  [ -f "$dir/manifest.json" ] || { echo "缺少扩展目录: $dir" >&2; exit 1; }

  # 动态解析真实扩展 ID：扫描全部 Chrome profile 的 Preferences / Secure Preferences，
  # 匹配已加载的同源未打包扩展（路径名与部署目录一致或来自 chrome_ext_variant.json.loaded_paths）；
  # 无法匹配时才回退历史固定 ID。
  ext_id="$("$PY" -I -B - "$dir" "$RAM_HOME/chrome_ext_variant.json" "$ext_id" <<'PY'
import json, os, sys
deploy_dir, variant_json, fallback = sys.argv[1], sys.argv[2], sys.argv[3]
base_name = os.path.basename(deploy_dir.rstrip("/"))
loaded = []
try:
    v = json.load(open(variant_json, encoding="utf-8"))
    loaded = [os.path.realpath(p) for p in (v.get("loaded_paths") or []) if p]
except Exception:
    pass
base = os.path.expanduser("~/Library/Application Support/Google/Chrome")
cands = []
profiles = []
try:
    for name in sorted(os.listdir(base)):
        d = os.path.join(base, name)
        if os.path.isdir(d) and (os.path.isfile(os.path.join(d, "Preferences")) or os.path.isfile(os.path.join(d, "Secure Preferences"))):
            profiles.append((name, d))
except Exception:
    profiles = []
for name, d in profiles:
    for fname, prio in (("Preferences", 2), ("Secure Preferences", 1)):
        p = os.path.join(d, fname)
        if not os.path.isfile(p):
            continue
        try:
            prefs = json.load(open(p, encoding="utf-8"))
        except Exception:
            continue
        settings = (prefs.get("extensions") or {}).get("settings") or {}
        for eid, ent in settings.items():
            if not isinstance(ent, dict):
                continue
            path = ent.get("path") or ""
            if not path:
                continue
            rp = os.path.realpath(path) if os.path.isabs(path) else ""
            match = False
            if os.path.basename(path.rstrip("/")) == base_name:
                match = True
            if rp and (rp == os.path.realpath(deploy_dir) or rp in loaded):
                match = True
            if not match:
                continue
            score = 0
            if rp == os.path.realpath(deploy_dir):
                score += 100
            if rp in loaded:
                score += 80
            if os.path.isdir(path):
                score += 20
            if name == "Default":
                score += 5
            score += prio
            cands.append((score, eid, path))
if cands:
    cands.sort(key=lambda x: (-x[0], x[1]))
    print(cands[0][1])
else:
    print(fallback)
PY
)" || ext_id="enamknomooepoooohljcenimkmgkjadc"
  [ -n "$ext_id" ] || ext_id="enamknomooepoooohljcenimkmgkjadc"

  # 确保本机指标服务在运行（HTTP 127.0.0.1:18923）
  local hud="$REPO/Engine/.ram_hud.py"
  if ! curl -s --max-time 2 http://127.0.0.1:18923/metrics >/dev/null 2>&1; then
    "$PY" -B "$hud" --daemon >/dev/null 2>&1 &
    disown 2>/dev/null || true
    sleep 1
  fi

  # Chrome 未运行时直接写入 pinned_extensions，确保加载后固定到工具栏
  local pin_msg=""
  if ! pgrep -x "Google Chrome" >/dev/null 2>&1; then
    pin_msg="$("$PY" -B - "$ext_id" <<'PY'
import json, os, sys
p = os.path.expanduser("~/Library/Application Support/Google/Chrome/Default/Preferences")
ext_id = sys.argv[1]
if not os.path.isfile(p):
    sys.exit(0)
try:
    d = json.load(open(p, encoding="utf-8"))
except Exception:
    sys.exit(0)
ext = d.setdefault("extensions", {})
pins = ext.get("pinned_extensions") or []
if ext_id not in pins:
    pins.append(ext_id)
    ext["pinned_extensions"] = pins
    tmp = p + ".wb.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, p)
    print("已写入工具栏固定配置。")
else:
    print("已固定到工具栏。")
PY
)" || pin_msg=""
  fi

  printf '%s' "$dir" | pbcopy
  open -a "Google Chrome" >/dev/null 2>&1 || true

  cat <<EOF
============================================================
已复制扩展目录到剪贴板，并拉起 Chrome。
$pin_msg
扩展 ID：${ext_id}（按 Chrome 首选项动态解析，未命中时回退固定 ID）
已复制扩展目录到剪贴板，并拉起 Chrome。

一次性加载步骤：
  1) 按 Cmd+L 输入 chrome://extensions 回车
  2) 打开右上角「开发者模式」开关
  3) 点「加载已解压的扩展程序」
  4) 在文件选择框按 Cmd+Shift+G，粘贴（Cmd+V）后回车：
     $dir
  5) 点「选择」；若扩展未自动固定，点扩展图标旁的图钉固定到工具栏

工具栏图标：上行白色数字 = 已用 MiB，下行绿色数字 = 剩余 MiB；
悬停显示完整指标，点击弹窗显示详情。不注入网页 DOM。
若 Chrome 当时正在运行导致固定未写入，完全退出 Chrome 后重跑本脚本即可自动固定。
加载后本脚本无需再运行。关闭显示：禁用该扩展即可。
============================================================
EOF
}

cmd_agent_hud() {
  local agent="$HOME/Library/LaunchAgents/local.wb.ram-hud.plist"
  mkdir -p "$HOME/Library/LaunchAgents" "$RAM_HOME/logs"
  sed -e "s|__REPO__|$REPO|g" -e "s|__HOME__|$HOME|g" -e "s|__PY__|$PY|g" \
    "$REPO/LaunchAgents/local.wb.ram-hud.plist" > "$agent"
  launchctl unload "$agent" 2>/dev/null || true
  launchctl load "$agent" 2>/dev/null || true
  if launchctl print "gui/$(id -u)/local.wb.ram-hud" >/dev/null 2>&1; then
    echo "已安装并启动 LaunchAgent 保活：$agent"
  else
    echo "当前环境无法加载 LaunchAgent（沙箱限制），已保留配置；由 chrome_ram_disk.sh ensure 兜底保活。"
  fi
  "$ENGINE" ensure >/dev/null 2>&1 || true
  if curl -s --max-time 2 http://127.0.0.1:18923/metrics >/dev/null 2>&1; then
    echo "指标服务正常：127.0.0.1:18923/metrics"
  else
    echo "指标服务未启动：执行 Scripts/内存盘.command hud 或打开 RAMCacheManager.app 即可拉起。"
  fi
}

cmd_agent_writeback() {
  local agent_dir="$HOME/Library/LaunchAgents"
  mkdir -p "$agent_dir" "$RAM_HOME/logs"

  local guard="$REPO/Scripts/ram_shutdown_guard"
  local arch; arch="$(uname -m)"
  if [ ! -x "$guard" ] || ! file "$guard" 2>/dev/null | grep -q "$arch"; then
    if command -v swiftc >/dev/null 2>&1; then
      echo "编译关机写盘守卫（通用二进制）..."
      # EXIT trap 在脚本顶层执行，必须用全局变量而非函数 local，否则退出时 $TMP 为空
      TMP="$(mktemp -d "${TMPDIR:-/tmp}/wb-shutdown-guard.XXXXXX")"
      trap 'rm -rf "${TMP:-}"' EXIT
      if command -v lipo >/dev/null 2>&1 \
        && swiftc -O -target x86_64-apple-macos12.0 "$REPO/Scripts/ram_shutdown_guard.swift" -o "$TMP/g.x86_64" >/dev/null 2>&1 \
        && swiftc -O -target arm64-apple-macos12.0 "$REPO/Scripts/ram_shutdown_guard.swift" -o "$TMP/g.arm64" >/dev/null 2>&1; then
        lipo -create "$TMP/g.x86_64" "$TMP/g.arm64" -output "$guard"
      else
        swiftc -O "$REPO/Scripts/ram_shutdown_guard.swift" -o "$guard"
      fi
      chmod +x "$guard"
    else
      echo "警告：预编译守卫不支持当前架构 ($arch) 且未找到 swiftc。" >&2
    fi
  fi

  local expect=4 loaded=0 name u
  u="$(id -u)"
  for name in local.wb.ram-writeback local.wb.ram-shutdown-guard local.wb.ram-apps local.wb.social-ram; do
    [ -f "$REPO/LaunchAgents/$name.plist" ] || continue
    sed -e "s|__REPO__|$REPO|g" -e "s|__HOME__|$HOME|g" -e "s|__PY__|$PY|g" \
      "$REPO/LaunchAgents/$name.plist" > "$agent_dir/$name.plist"
    launchctl bootout "gui/$u/$name" 2>/dev/null || true
    if launchctl bootstrap "gui/$u" "$agent_dir/$name.plist" 2>/dev/null; then
      loaded=$((loaded + 1))
    else
      launchctl unload "$agent_dir/$name.plist" 2>/dev/null || true
      launchctl load "$agent_dir/$name.plist" 2>/dev/null || true
      if launchctl print "gui/$u/$name" >/dev/null 2>&1; then
        loaded=$((loaded + 1))
      fi
    fi
  done

  if [ "$loaded" -eq "$expect" ]; then
    echo "已安装并启动回写守护、关机写盘守卫、多应用守护与微信/QQ 社交缓存守护。"
  else
    echo "当前环境无法完整加载 LaunchAgent（${loaded}/${expect}，沙箱限制），已保留配置；请从 Finder 双击本文件。"
  fi
  "$ENGINE" ensure >/dev/null 2>&1 || true
  "$PY" -B "$WB" --status
}

# 开机自动挂载内存盘 + 多应用回写守护保活
cmd_agent_apps() {
  local agent_dir="$HOME/Library/LaunchAgents"
  mkdir -p "$agent_dir" "$RAM_HOME/logs"
  local expect=2 loaded=0 name u
  u="$(id -u)"
  for name in local.wb.chrome-ram-disk local.wb.ram-apps; do
    [ -f "$REPO/LaunchAgents/$name.plist" ] || continue
    sed -e "s|__REPO__|$REPO|g" -e "s|__HOME__|$HOME|g" -e "s|__PY__|$PY|g" \
      "$REPO/LaunchAgents/$name.plist" > "$agent_dir/$name.plist"
    launchctl bootout "gui/$u/$name" 2>/dev/null || true
    if launchctl bootstrap "gui/$u" "$agent_dir/$name.plist" 2>/dev/null; then
      loaded=$((loaded + 1))
    else
      launchctl unload "$agent_dir/$name.plist" 2>/dev/null || true
      launchctl load "$agent_dir/$name.plist" 2>/dev/null || true
      if launchctl print "gui/$u/$name" >/dev/null 2>&1; then
        loaded=$((loaded + 1))
      fi
    fi
  done
  echo "开机挂载与应用守护已安装（${loaded}/${expect}）；已保留配置，沙箱限制时请从 Finder 双击。"
}

cmd_agent_social() {
  local agent_dir="$HOME/Library/LaunchAgents" name="local.wb.social-ram"
  mkdir -p "$agent_dir" "$RAM_HOME/logs"
  [ -f "$REPO/LaunchAgents/$name.plist" ] || return 0
  sed -e "s|__REPO__|$REPO|g" -e "s|__HOME__|$HOME|g" -e "s|__PY__|$PY|g" \
    "$REPO/LaunchAgents/$name.plist" > "$agent_dir/$name.plist"
  local u; u="$(id -u)"
  launchctl bootout "gui/$u/$name" 2>/dev/null || true
  if launchctl bootstrap "gui/$u" "$agent_dir/$name.plist" 2>/dev/null; then
    echo "已安装并启动微信/QQ 社交缓存守护。"
  else
    launchctl unload "$agent_dir/$name.plist" 2>/dev/null || true
    launchctl load "$agent_dir/$name.plist" 2>/dev/null || true
    echo "已保留微信/QQ 社交缓存守护配置（沙箱限制时请从 Finder 双击）。"
  fi
}

cmd_agent_trace() {
  local agent="$HOME/Library/LaunchAgents/local.wb.ram-write-trace.plist" u
  mkdir -p "$HOME/Library/LaunchAgents"
  sed -e "s|__REPO__|$REPO|g" -e "s|__HOME__|$HOME|g" -e "s|__PY__|$PY|g" \
    "$REPO/LaunchAgents/local.wb.ram-write-trace.plist" > "$agent"
  u="$(id -u)"
  launchctl bootout "gui/$u/local.wb.ram-write-trace" 2>/dev/null || true
  launchctl bootstrap "gui/$u" "$agent" 2>/dev/null || launchctl load "$agent" 2>/dev/null || true
  if launchctl print "gui/$u/local.wb.ram-write-trace" >/dev/null 2>&1; then
    echo "已安装并启动写入跟踪守护：${agent}（日志 /Volumes/RAMcache/.wb_runtime/write_trace.log）"
  else
    echo "当前环境无法加载 LaunchAgent（沙箱限制）；配置已写入 ${agent}，请在真实终端执行：bash Scripts/内存盘.command agent trace"
  fi
}

cmd_agent() {
  local which="${1:-all}"
  case "$which" in
    hud)       cmd_agent_hud ;;
    writeback) cmd_agent_writeback ;;
    apps)      cmd_agent_apps ;;
    social)    cmd_agent_social ;;
    trace)     cmd_agent_trace ;;
    all)       cmd_agent_apps; cmd_agent_hud; cmd_agent_writeback; cmd_agent_social ;;  # 跟踪仅手动 agent trace
    *) echo "未知 agent 子命令: ${which}（可选 hud|writeback|apps|social|trace|all）" >&2; usage; exit 2 ;;
  esac
}

cmd_social() {
  local op="${1:-plan}"; shift || true
  [ -x "$SOCIAL" ] || { echo "缺少社交缓存引擎: $SOCIAL" >&2; exit 1; }
  case "$op" in
    plan|status) exec "$PY" -B "$SOCIAL" --plan ;;
    migrate)     exec "$PY" -B "$SOCIAL" --migrate "$@" ;;
    rollback)    exec "$PY" -B "$SOCIAL" --rollback "$@" ;;
    flush)       exec "$PY" -B "$SOCIAL" --flush "$@" ;;
    clean)       exec "$PY" -B "$SOCIAL" --clean "$@" ;;
    clean-media) exec "$PY" -B "$SOCIAL" --clean-media "$@" ;;
    daily-clean) exec "$PY" -B "$SOCIAL" --daily-clean "$@" ;;
    rebalance)   exec "$PY" -B "$SOCIAL" --rebalance "$@" ;;
    *) echo "未知 social 子命令: ${op}（可选 plan|migrate|rollback|flush|clean|clean-media|daily-clean|rebalance）" >&2; usage; exit 2 ;;
  esac
}

cmd_projects() {
  local op="${1:-list}"; shift || true
  [ -x "$PROJECTS" ] || { echo "缺少项目分区模块: $PROJECTS" >&2; exit 1; }
  case "$op" in
    list|status) exec "$PY" -B "$PROJECTS" --list ;;
    json)        exec "$PY" -B "$PROJECTS" --projects ;;
    open)        exec "$PY" -B "$PROJECTS" --open "${1:-}" ;;
    *) echo "未知 projects 子命令: ${op}（可选 list|json|open <id>）" >&2; exit 2 ;;
  esac
}

cmd_io() {
  local op="${1:-show}"; shift || true
  [ -x "$IO" ] || { echo "缺少读写统计模块: $IO" >&2; exit 1; }
  case "$op" in
    show|status) exec "$PY" -B "$IO" --show "$@" ;;
    tick)        exec "$PY" -B "$IO" --tick ;;
    reset)       exec "$PY" -B "$IO" --reset ;;
    *) echo "未知 io 子命令: ${op}（可选 show [--days N]|tick|reset）" >&2; exit 2 ;;
  esac
}

cmd_apps() {
  local op="${1:-plan}"; shift || true
  [ -x "$APPS" ] || { echo "缺少多应用纳管引擎: $APPS" >&2; exit 1; }
  case "$op" in
    plan)    exec "$PY" -B "$APPS" --plan ;;
    migrate) "$ENGINE" ensure >/dev/null 2>&1 || true; exec "$PY" -B "$APPS" --migrate "$@" ;;
    rollback) exec "$PY" -B "$APPS" --rollback "$@" ;;
    restore-sensitive) exec "$PY" -B "$APPS" --restore-sensitive "$@" ;;
    flush)   exec "$PY" -B "$APPS" --flush "$@" ;;
    clean)   exec "$PY" -B "$APPS" --clean "$@" ;;
    env)     exec "$PY" -B "$APPS" --env ;;
    *) echo "未知 apps 子命令: ${op}（可选 plan|migrate|rollback|restore-sensitive|flush|clean|env）" >&2; usage; exit 2 ;;
  esac
}

cmd_cleanup() {
  local op="${1:-status}"
  case "$op" in
    migrate)
      "$ENGINE" ensure >/dev/null 2>&1 || true
      exec "$PY" -B "$WB" --migrate ;;
    rollback)
      exec "$PY" -B "$WB" --rollback ;;
    status)
      exec "$PY" -B "$WB" --status ;;
    *) echo "未知 cleanup 子命令: ${op}（可选 migrate|rollback|status）" >&2; usage; exit 2 ;;
  esac
}

cmd_learn() {
  local op="${1:-status}"; shift || true
  [ -x "$LEARN" ] || { echo "缺少自学习引擎: $LEARN" >&2; exit 1; }
  case "$op" in
    status|backoff|rebalance|quota) exec "$PY" -B "$LEARN" "--$op" ;;
    run)            exec "$PY" -B "$LEARN" --run ;;
    plan)           exec "$PY" -B "$LEARN" --plan ;;
    reset)          exec "$PY" -B "$LEARN" --reset ;;
    *) echo "未知 learn 子命令: ${op}（可选 status|plan|run|backoff|rebalance|quota|reset）" >&2; usage; exit 2 ;;
  esac
}

retire_independent_agents() {
  # 主 App DaemonSupervisor 统一托管全部子守护：停用并备份任何独立 local.wb.* 守护，
  # 避免重启后 launchd 与主 App 双重拉起（重复关机守卫/守护抢锁）与旧配置回流。
  local u f name
  u="$(id -u)"
  for f in "$HOME"/Library/LaunchAgents/local.wb.*.plist; do
    [ -f "$f" ] || continue
    name="$(basename "$f")"
    case "$name" in
      local.wb.ram-monitor.plist|local.wb.ram-autoupdate.plist) continue ;;
    esac
    launchctl bootout "gui/$u/${name%.plist}" 2>/dev/null || true
    launchctl unload "$f" 2>/dev/null || true
    mv -f "$f" "$f.wb-superseded" 2>/dev/null || true
  done
}

# 规范安装路径：所有入口（安装.command / ui install / ui start / ui autoupdate）唯一真源。
# 禁止再让仓库 build/Release/RAMCacheManager.app 成为可启动/被 LaunchAgent 引用的副本，
# 否则同一 bundleId 会出现两份 App、两个状态栏图标并各自拉起一套守护。
installed_app_path() {
  if [ -w /Applications ]; then
    printf '%s' "/Applications/RAMCacheManager.app"
  else
    printf '%s' "$HOME/Applications/RAMCacheManager.app"
  fi
}

# 停掉本机所有实例（含仓库构建副本与已安装副本），等进程真正退出后再继续，
# 防止新旧实例并存造成重复图标/双份托管守护。
stop_all_ramcache_instances() {
  pkill -x RAMCacheManager 2>/dev/null || true
  local i
  for i in 1 2 3 4 5 6 7 8 9 10; do
    pgrep -x RAMCacheManager >/dev/null 2>&1 || return 0
    sleep 0.2
  done
  pkill -9 -x RAMCacheManager 2>/dev/null || true
  sleep 0.2
}

# 删除仓库内构建暂存 App（绝不删规范安装副本）；避免 Finder/Spotlight/启动台
# 把 build/Release 与 /Applications 识别成两个软件。
remove_staging_app() {
  local staging="$1" inst="$2"
  [ -d "$staging" ] || return 0
  [ "$(cd "$staging" 2>/dev/null && pwd -P)" = "$(cd "$inst" 2>/dev/null && pwd -P)" ] && return 0
  /bin/rm -rf "$staging" 2>/dev/null || true
}

# 向 LaunchServices 重新登记规范副本（清理暂存副本后避免启动台/Spotlight 残留旧条目）
refresh_launch_services() {
  local inst="$1" lsr
  lsr="/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
  [ -x "$lsr" ] || return 0
  "$lsr" -f "$inst" >/dev/null 2>&1 || true
}

cmd_ui() {
  local op="${1:-status}"; shift || true
  local app="$REPO/build/Release/RAMCacheManager.app"
  local bin="$app/Contents/MacOS/RAMCacheManager"
  local tpl="$REPO/LaunchAgents/local.wb.ram-monitor.plist"
  local agent="$HOME/Library/LaunchAgents/local.wb.ram-monitor.plist"
  local u; u="$(id -u)"
  case "$op" in
    build)
      mkdir -p "$app/Contents/MacOS"
      cp "$REPO/Sources/App/Info.plist" "$app/Contents/Info.plist"
      mkdir -p "$app/Contents/Resources"
      cp "$REPO/Resources/daemon_manifest.json" "$app/Contents/Resources/daemon_manifest.json"
      cp "$REPO/Resources/AppIcon.icns" "$app/Contents/Resources/AppIcon.icns"
      if command -v swiftc >/dev/null 2>&1; then
        local tmp; tmp="$(mktemp -d "${TMPDIR:-/tmp}/wb-ram-ui.XXXXXX")"
        if swiftc -O -framework Cocoa -framework SwiftUI \
          "$REPO"/Sources/App/*.swift "$REPO"/Sources/Views/*.swift \
          -o "$tmp/RAMCacheManager" >/dev/null 2>&1; then
          cp "$tmp/RAMCacheManager" "$bin"
          chmod +x "$bin"
          # 编译完成后写入真实编译日期；同步更新 .app 目录 mtime，避免 Finder 仍显示旧日期
          plutil -replace WBBuildDate -string "$(date '+%Y-%m-%d %H:%M:%S')" "$app/Contents/Info.plist" >/dev/null 2>&1 || true
          touch "$app/Contents/MacOS" "$app/Contents" "$app"
          codesign --force --deep --sign - "$app" >/dev/null 2>&1 || true
          echo "已构建主 App: $bin"
        else
          echo "错误：SwiftUI 主 App 编译失败" >&2
          rm -rf "$tmp"; return 1
        fi
        rm -rf "$tmp"
      else
        echo "未找到 swiftc，请先通过 GitHub Actions 构建 RAMCacheManager.app" >&2
        return 1
      fi
      ;;
    install)
      [ -x "$bin" ] || cmd_ui build
      retire_independent_agents
      mkdir -p "$HOME/Library/LaunchAgents" "$RAM_HOME/logs"
      # 唯一规范安装路径（/Applications，无权限则 ~/Applications）；自启与自动更新都指向它
      local inst
      inst="$(installed_app_path)"
      mkdir -p "$(dirname "$inst")"
      stop_all_ramcache_instances
      rm -rf "$inst"
      cp -R "$app" "$inst" || { echo "错误：复制 App 到 $inst 失败" >&2; return 1; }
      xattr -dr com.apple.quarantine "$inst" 2>/dev/null || true
      codesign --force --deep --sign - "$inst" >/dev/null 2>&1 || true
      # 修复重复 App：构建暂存副本只作中间产物，安装成功后删除，避免机器上同时存在两个 .app
      remove_staging_app "$app" "$inst"
      refresh_launch_services "$inst"
      sed -e "s|__APP__|$inst|g" -e "s|__HOME__|$HOME|g" "$tpl" > "$agent"
      launchctl bootout "gui/$u/local.wb.ram-monitor" 2>/dev/null || true
      if launchctl bootstrap "gui/$u" "$agent" 2>/dev/null; then
        echo "已安装并启动主 App：${inst}（自启：${agent}）"
      else
        launchctl unload "$agent" 2>/dev/null || true
        launchctl load "$agent" 2>/dev/null || true
        sleep 1
        if ! pgrep -x RAMCacheManager >/dev/null 2>&1; then
          open -g "$inst" 2>/dev/null || true
        fi
        echo "已安装到 ${inst}（LaunchAgent 受沙箱限制时请从 Finder/启动台双击或重新登录自启）"
      fi
      echo "仓库构建暂存副本已清理：$( [ -d "$app" ] && echo "仍存在（请检查权限）" || echo "无" )"
      # 注册自动更新 LaunchAgent：每 6 小时检查远端，有新提交则拉取、重建并替换已安装 App
      local utpl="$REPO/LaunchAgents/local.wb.ram-autoupdate.plist"
      local uagent="$HOME/Library/LaunchAgents/local.wb.ram-autoupdate.plist"
      if [ -f "$utpl" ]; then
        sed -e "s|__REPO__|$REPO|g" -e "s|__HOME__|$HOME|g" "$utpl" > "$uagent"
        launchctl bootout "gui/$u/local.wb.ram-autoupdate" 2>/dev/null || true
        launchctl bootstrap "gui/$u" "$uagent" 2>/dev/null || launchctl load "$uagent" 2>/dev/null || true
        echo "已启用自动更新：每 6 小时检查远端更新（日志：$RAM_HOME/logs/autoupdate.log）"
      fi
      ;;
    autoupdate)
      # 自动更新：仅当远端有新提交时拉取、重建并替换已安装 App，失败保留现有版本
      retire_independent_agents
      local inst log rc
      log="$RAM_HOME/logs/autoupdate.log"
      inst="$(installed_app_path)"
      mkdir -p "$RAM_HOME/logs"
      cd "$REPO" || return 1
      git rev-parse --is-inside-work-tree >/dev/null 2>&1 || { echo "$(date '+%F %T') 非 git 仓库，跳过自动更新"; return 0; }
      local old new
      old="$(git rev-parse HEAD 2>/dev/null || true)"
      # 支持通过 WB_RAM_GIT_PROXY 指定 GitHub 代理（例如 socks5h://127.0.0.1:12348）
      rc=0
      git fetch --quiet origin 2>/dev/null || {
        if [ -n "${WB_RAM_GIT_PROXY:-}" ]; then
          git -c http.proxy="$WB_RAM_GIT_PROXY" fetch --quiet origin 2>/dev/null || rc=1
        else
          rc=1
        fi
      }
      if [ "$rc" -ne 0 ]; then echo "$(date '+%F %T') 检查更新失败（网络不可用或代理未配置），保留当前版本"; return 0; fi
      # --verify --quiet：origin/HEAD 缺失时 git rev-parse 会回显字面量并返回 0，
      # 导致把 "origin/HEAD" 当作提交哈希传给 merge 而误报「本地有未提交改动或分叉」
      new="$(git rev-parse --verify --quiet origin/HEAD 2>/dev/null || true)"
      [ -n "$new" ] || new="$(git rev-parse --verify --quiet origin/main 2>/dev/null || true)"
      [ -n "$new" ] || new="$(git rev-parse --verify --quiet origin/master 2>/dev/null || true)"
      if [ -z "$new" ] || [ "$new" = "$old" ]; then echo "$(date '+%F %T') 已是最新版本（${old:0:8}）"; return 0; fi
      if ! git merge --ff-only "$new" >/dev/null 2>&1; then echo "$(date '+%F %T') 本地有未提交改动或分叉，跳过自动更新"; return 0; fi
      if cmd_ui build >/dev/null 2>&1 && [ -x "$bin" ]; then
        mkdir -p "$(dirname "$inst")"
        stop_all_ramcache_instances
        rm -rf "$inst.new" && cp -R "$app" "$inst.new" && rm -rf "$inst" && mv "$inst.new" "$inst"
        xattr -dr com.apple.quarantine "$inst" 2>/dev/null || true
        codesign --force --deep --sign - "$inst" >/dev/null 2>&1 || true
        # 构建暂存副本不得留存，否则会出现第二个 App 图标/可被误启动
        remove_staging_app "$app" "$inst"
        refresh_launch_services "$inst"
        launchctl kickstart -k "gui/$u/local.wb.ram-monitor" 2>/dev/null || open -g "$inst" 2>/dev/null || true
        echo "$(date '+%F %T') 已自动更新 ${old:0:8} -> ${new:0:8} 并重启 $inst"
      else
        echo "$(date '+%F %T') 新版本构建失败，保留旧版本（${old:0:8}）"
        git reset --hard "$old" >/dev/null 2>&1 || true
        return 1
      fi
      ;;
    start)
      local inst
      inst="$(installed_app_path)"
      if [ ! -d "$inst" ]; then
        # 尚未安装（或只有仓库构建暂存）：统一走 install，复制到规范路径并清理暂存
        [ -x "$bin" ] || cmd_ui build
        cmd_ui install
        return $?
      fi
      stop_all_ramcache_instances
      retire_independent_agents
      remove_staging_app "$app" "$inst"
      refresh_launch_services "$inst"
      if launchctl print "gui/$u/local.wb.ram-monitor" >/dev/null 2>&1; then
        launchctl kickstart -k "gui/$u/local.wb.ram-monitor" 2>/dev/null || open -g "$inst" 2>/dev/null || true
      elif launchctl bootstrap "gui/$u" "$agent" 2>/dev/null; then
        :
      else
        launchctl unload "$agent" 2>/dev/null || true
        launchctl load "$agent" 2>/dev/null || true
        sleep 1
        pgrep -x RAMCacheManager >/dev/null 2>&1 || open -g "$inst" 2>/dev/null || true
      fi
      ;;
    stop)
      launchctl bootout "gui/$u/local.wb.ram-monitor" 2>/dev/null || true
      stop_all_ramcache_instances
      ;;
    status)
      pgrep -fl RAMCacheManager || echo "RAMCacheManager 主 App 未运行"
      ;;
    *)
      echo "未知 ui 子命令: ${op}（可选 build|install|autoupdate|start|stop|status）" >&2
      usage; exit 2
      ;;
  esac
}

cmd_nettop() {
  export PATH="/usr/bin:/bin:/usr/sbin:/sbin"
  echo "=== 强制清理 nettop ==="
  echo "时间: $(date '+%F %T')"

  local pids pid cmd killed=0 failed=0 left
  pids="$(pgrep -x nettop 2>/dev/null | tr '\n' ' ' || true)"
  if [ -z "$(printf '%s' "$pids" | tr -d ' ')" ]; then
    echo "无 nettop 进程，无需清理。"
    return 0
  fi

  for pid in $pids; do
    cmd="$("$PY" -B - "$pid" <<'PY' 2>/dev/null || true
import ctypes, ctypes.util, sys
pid = int(sys.argv[1])
libc = ctypes.CDLL(ctypes.util.find_library('c'))
m = (ctypes.c_int * 3)(1, 49, pid)
n = ctypes.c_size_t(0)
if libc.sysctl(m, 3, None, ctypes.byref(n), None, 0) != 0:
    sys.exit()
b = ctypes.create_string_buffer(n.value)
if libc.sysctl(m, 3, b, ctypes.byref(n), None, 0) != 0:
    sys.exit()
raw = b.raw
argc = int.from_bytes(raw[:4], 'little')
parts = [p.decode('utf-8', 'replace') for p in raw[4:].split(b'\0') if p][:argc + 2]
print(' '.join(parts[1:argc + 1])[:240])
PY
)"
    printf 'PID %-7s %s\n' "$pid" "${cmd:-/usr/bin/nettop}"
    if kill -9 "$pid" 2>/dev/null; then
      killed=$((killed + 1))
      echo "  -> 已强制终止 (SIGKILL)"
    else
      echo "  -> 终止失败（已退出或权限不足）"
      failed=$((failed + 1))
    fi
  done

  sleep 0.3
  left="$(pgrep -x nettop 2>/dev/null | tr '\n' ' ' || true)"
  echo "---"
  echo "已终止: $killed  失败: $failed"
  if [ -n "$(printf '%s' "$left" | tr -d ' ')" ]; then
    echo "残留 PID: $left"
    echo "提示：CleanUp_Menu 可能反复拉起；需关闭登录项 CleanUp_Menu 才能根治。"
  else
    echo "残留: 0（清理完成）"
  fi
}

case "${1:-help}" in
  status|plan|ensure|clear|port) engine_cmd "$@" ;;
  ext)                  shift; cmd_ext "$@" ;;
  agent)                shift; cmd_agent "${1:-all}" ;;
  cleanup)              shift; cmd_cleanup "${1:-status}" ;;
  apps)                 shift; cmd_apps "$@" ;;
  social)               shift; cmd_social "$@" ;;
  learn)                shift; cmd_learn "$@" ;;
  projects)             shift; cmd_projects "$@" ;;
  io)                   shift; cmd_io "$@" ;;
  blocks)               shift; exec "$PY" -B "$BLOCKS" "$@" ;;
  ui)                   shift; cmd_ui "$@" ;;
  nettop)               shift; cmd_nettop "$@" ;;
  help|-h|--help)       usage ;;
  *) echo "未知子命令: $1" >&2; usage; exit 2 ;;
esac
