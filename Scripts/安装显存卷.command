#!/bin/bash
# 安装/更新「显存卷（VRAM NFS）」root 守护：整个流程只在这里要求一次管理员授权。
# 安装后 App 内的显存卷开关、自动/手动容量调节均由守护执行，不再输入密码。
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
RAM_HOME="${WB_RAM_HOME:-$HOME/Library/Application Support/RAMCacheManager}"
SRC="$REPO/LaunchAgents/local.wb.ram-vramfs.plist"
DST_NAME="local.wb.ram-vramfs"
DST="/Library/LaunchDaemons/${DST_NAME}.plist"

[ -f "$SRC" ] || { echo "缺少模板：$SRC" >&2; exit 1; }
mkdir -p "$RAM_HOME/logs" "$RAM_HOME"
TMP="$(mktemp "${TMPDIR:-/tmp}/wb-vramfs-plist.XXXXXX")"
trap 'rm -f "$TMP"' EXIT
sed -e "s|__REPO__|$REPO|g" -e "s|__RAM_HOME__|$RAM_HOME|g" "$SRC" > "$TMP"
plutil -lint "$TMP" >/dev/null

if [ "${WB_INSTALL_ALREADY_ROOT:-0}" = "1" ] && [ "$(id -u)" = "0" ]; then
  # App 按钮已通过 osascript 以管理员身份启动本脚本：直接安装，避免二次授权
  /bin/cp "$TMP" "$DST"
  /usr/sbin/chown root:wheel "$DST"
  /bin/chmod 644 "$DST"
  /bin/launchctl bootout "system/$DST_NAME" >/dev/null 2>&1 || true
  /bin/sleep 1
  /bin/launchctl bootstrap system "$DST"
  /bin/launchctl print "system/$DST_NAME" >/dev/null
else
  echo "安装显存卷守护（需要一次管理员授权，之后 App 内开关不再弹密码）…"
  /usr/bin/osascript - "$TMP" "$DST" "$DST_NAME" <<'APPLESCRIPT'
on run argv
    set srcPath to item 1 of argv
    set dstPath to item 2 of argv
    set labelName to item 3 of argv
    set cmd to "/bin/cp " & quoted form of srcPath & " " & quoted form of dstPath & " && /usr/sbin/chown root:wheel " & quoted form of dstPath & " && /bin/chmod 644 " & quoted form of dstPath & " && (/bin/launchctl bootout system/" & labelName & " >/dev/null 2>&1 || true) && /bin/sleep 1 && /bin/launchctl bootstrap system " & quoted form of dstPath & " && /bin/launchctl print system/" & labelName & " >/dev/null"
    do shell script cmd with administrator privileges
end run
APPLESCRIPT
fi

echo "已安装：$DST"
echo "守护状态：launchctl print system/$DST_NAME | head"
