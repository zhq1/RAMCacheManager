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

echo "== 2/3 安装 LaunchAgents =="
for tpl in "$REPO"/LaunchAgents/*.plist; do
  name="$(basename "$tpl")"
  dst="$HOME/Library/LaunchAgents/$name"
  sed -e "s|__REPO__|$REPO|g" -e "s|__HOME__|$HOME|g" -e "s|__APP__|$APP|g" "$tpl" > "$dst"
  launchctl bootout "gui/$U/$name" 2>/dev/null || true
  if ! launchctl bootstrap "gui/$U" "$dst" 2>/dev/null; then
    launchctl unload "$dst" 2>/dev/null || true
    launchctl load "$dst" 2>/dev/null || true
  fi
  echo "  $name"
done

echo "== 3/3 启动主 App =="
bash "$REPO/Scripts/内存盘.command" ui start

echo "完成。独立状态目录：$RAM_HOME"
echo "注意：若同机仍运行账户登录项目的 local.wb.* 守护，请先停用，避免两套守护同时操作同一内存盘。"
