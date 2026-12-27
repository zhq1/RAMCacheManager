#!/bin/bash
# RAMCacheManager 独立安装入口：构建主 App + 安装 8 个 LaunchAgent + 注入独立状态根目录。
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
RAM_HOME="${WB_RAM_HOME:-$HOME/Library/Application Support/RAMCacheManager}"
APP="$REPO/build/Release/RAMCacheManager.app"
U="$(id -u)"

mkdir -p "$RAM_HOME"/{logs,backing,archive,social,writeback,blocks,sink} "$HOME/Library/LaunchAgents"
printf '%s\n' "$REPO" > "$RAM_HOME/install_root"
export WB_RAM_HOME="$RAM_HOME"
export WB_REPO="$REPO"

echo "== 1/3 构建 SwiftUI 主 App =="
bash "$REPO/Scripts/内存盘.command" ui build

echo "== 2/3 仅安装主 App LaunchAgent（全部守护由主程序统一托管） =="
# 停用旧的独立守护条目（备份改名，不删除），避免与主程序托管重复操作同一内存盘
# 修复：旧备份已存在时也要 bootout 并移走当前 plist，否则旧独立守护仍会在下次登录被 launchd 拉起
for old in "$HOME"/Library/LaunchAgents/local.wb.*.plist; do
  [ -f "$old" ] || continue
  name="$(basename "$old")"
  case "$name" in
    local.wb.ram-monitor.plist|local.wb.ram-autoupdate.plist) continue ;;
  esac
  launchctl bootout "gui/$U/${name%.plist}" 2>/dev/null || true
  mv -f "$old" "$old.wb-superseded"
  echo "  已停用旧守护 $name"
done
tpl="$REPO/LaunchAgents/local.wb.ram-monitor.plist"
dst="$HOME/Library/LaunchAgents/local.wb.ram-monitor.plist"
sed -e "s|__REPO__|$REPO|g" -e "s|__HOME__|$HOME|g" -e "s|__APP__|$APP|g" "$tpl" > "$dst"
launchctl bootout "gui/$U/local.wb.ram-monitor" 2>/dev/null || true
if ! launchctl bootstrap "gui/$U" "$dst" 2>/dev/null; then
  launchctl unload "$dst" 2>/dev/null || true
  launchctl load "$dst" 2>/dev/null || true
fi
echo "  local.wb.ram-monitor.plist（主程序崩溃自动拉起，手动正常退出不重启）"

echo "== 3/3 启动主 App =="
bash "$REPO/Scripts/内存盘.command" ui start

echo "完成。独立状态目录：$RAM_HOME"
echo "注意：若同机仍运行账户登录项目的 local.wb.* 守护，请先停用，避免两套守护同时操作同一内存盘。"
