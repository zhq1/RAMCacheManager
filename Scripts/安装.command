#!/bin/bash
# RAMCacheManager 统一安装入口（唯一安装脚本，包含全部安装步骤，不接受子命令/参数）：
#   1) 构建主 App
#   2) 主 App 安装到规范路径 + 主 LaunchAgent + 自动更新 LaunchAgent（8 个子守护由主程序统一托管）
#   3) 显存卷 root 守护（仅此步需管理员授权一次；无 GPU 自动跳过）
#   4) Chrome 扩展智能识别并安装（本机定制版 / 标准版）
#   5) 配置自检
#   6) 启动主 App（单实例）
# 用法：双击运行，或 `bash Scripts/安装.command`（无需任何参数；全部步骤默认执行）。
# 内部模式：WB_INSTALL_VRAM_ONLY=1 由 App 设置页「安装/更新显存卷守护」按钮以 root 调用，仅做第 3 步。
set -uo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
RAM_HOME="${WB_RAM_HOME:-$HOME/Library/Application Support/RAMCacheManager}"
APP="$REPO/build/Release/RAMCacheManager.app"   # 构建暂存（仅中间产物，安装后由 ui install 清理）
if [ -w /Applications ]; then INST="/Applications/RAMCacheManager.app"; else INST="$HOME/Applications/RAMCacheManager.app"; fi
U="$(id -u)"
export WB_RAM_HOME="$RAM_HOME"
export WB_REPO="$REPO"

# 动态解析 Python 3（与 Scripts/内存盘.command 同口径，避免把 /usr/bin/python3 写死进 LaunchDaemon）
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

# ---------- 显存卷 root 守护（原 安装显存卷.command 合并至此） ----------
install_vram_daemon() {
  local src="$REPO/LaunchAgents/local.wb.ram-vramfs.plist"
  local dst_name="local.wb.ram-vramfs"
  local dst="/Library/LaunchDaemons/${dst_name}.plist"
  local probe
  [ -f "$src" ] || { echo "缺少模板：$src" >&2; return 1; }
  mkdir -p "$RAM_HOME/logs"
  # 无 GPU / 无 OpenCL 设备：不安装守护，按默认内存盘规则运行（不影响其它功能）
  probe="$("$PY" -I -B "$REPO/Engine/.ram_vramfs.py" --probe 2>/dev/null || echo '[]')"
  case "$probe" in
    ""|"[]"|"null")
      echo "未检测到可用 GPU：跳过显存卷守护安装，按默认内存盘规则运行（显存卷不可用，不影响其它功能）。"
      return 0 ;;
  esac
  local tmp
  tmp="$(mktemp "${TMPDIR:-/tmp}/wb-vramfs-plist.XXXXXX")"
  trap 'rm -f "$tmp"' RETURN
  sed -e "s|__REPO__|$REPO|g" -e "s|__RAM_HOME__|$RAM_HOME|g" -e "s|__PY__|$PY|g" "$src" > "$tmp"
  # 引擎指纹写入 plist 注释：显存守护源码/二进制更新后 plist 变化 → 触发 launchd 重启守护并让新参数生效
  local rev
  rev="$({ /usr/bin/shasum -a 256 "$REPO/Engine/.ram_vramfs_daemon.py" "$REPO/Engine/.ram_vramfs.py" "$REPO/Engine/bin/ram-vramfs" 2>/dev/null || true; } | /usr/bin/shasum -a 256 | /usr/bin/cut -c1-16)"
  "$PY" - "$tmp" "$rev" <<'PYEOF'
import sys
path, rev = sys.argv[1], sys.argv[2]
s = open(path, encoding="utf-8").read()
i = s.rfind("</dict>")
if i >= 0 and "WB_ENGINE_REV" not in s:
    s = s[:i] + "    <!-- WB_ENGINE_REV %s -->\n" % rev + s[i:]
open(path, "w", encoding="utf-8").write(s)
PYEOF
  plutil -lint "$tmp" >/dev/null || return 1
  # 已安装且内容完全一致、服务已加载：无需再次授权（幂等）
  if [ -f "$dst" ] && /usr/bin/cmp -s "$tmp" "$dst" && /bin/launchctl print "system/$dst_name" >/dev/null 2>&1; then
    echo "显存卷守护已是最新（${dst}），无需重新授权。"
    return 0
  fi
  if [ "${WB_INSTALL_ALREADY_ROOT:-0}" = "1" ] && [ "$(id -u)" = "0" ]; then
    /bin/cp "$tmp" "$dst"
    /usr/sbin/chown root:wheel "$dst"
    /bin/chmod 644 "$dst"
    /bin/launchctl bootout "system/$dst_name" >/dev/null 2>&1 || true
    /bin/sleep 1
    /bin/launchctl bootstrap system "$dst"
    /bin/launchctl print "system/$dst_name" >/dev/null
  else
    echo "安装显存卷守护（需要一次管理员授权，之后 App 内开关/调容量不再弹密码）…"
    /usr/bin/osascript - "$tmp" "$dst" "$dst_name" <<'APPLESCRIPT'
on run argv
    set srcPath to item 1 of argv
    set dstPath to item 2 of argv
    set labelName to item 3 of argv
    set cmd to "/bin/cp " & quoted form of srcPath & " " & quoted form of dstPath & " && /usr/sbin/chown root:wheel " & quoted form of dstPath & " && /bin/chmod 644 " & quoted form of dstPath & " && (/bin/launchctl bootout system/" & labelName & " >/dev/null 2>&1 || true) && /bin/sleep 1 && /bin/launchctl bootstrap system " & quoted form of dstPath & " && /bin/launchctl print system/" & labelName & " >/dev/null"
    do shell script cmd with administrator privileges
end run
APPLESCRIPT
  fi
  echo "已安装：${dst}（launchctl print system/${dst_name}）"
  return 0
}

# 内部模式：App 设置页显存守护按钮以 root 单步调用（非用户命令行子命令，不接受位置参数）
if [ "${WB_INSTALL_VRAM_ONLY:-0}" = "1" ]; then
  install_vram_daemon
  exit $?
fi

# ---------- 智能识别：Chrome 扩展两份变体 ----------
# 本机定制版：检测到「身份链接拦截器」时使用（与本机 Chrome 多身份/内存盘启动器配套）
# 标准版：未安装身份链接拦截器的普通 Chrome 使用（独立、无本机定制依赖）
detect_identity_interceptor() {
  local p
  for p in "/Applications/身份链接拦截器.app" "$HOME/Applications/身份链接拦截器.app"; do
    [ -d "$p" ] && { printf '%s' "$p"; return 0; }
  done
  return 1
}

install_chrome_extension() {
  local src="$REPO/Scripts/Chrome缓存状态扩展"
  local interceptor variant variant_dir loaded
  interceptor="$(detect_identity_interceptor || true)"
  if [ -n "$interceptor" ]; then
    variant="custom"; variant_label="本机定制版"
  else
    variant="standard"; variant_label="标准版（普通 Chrome）"
  fi
  variant_dir="$RAM_HOME/chrome_ext/$variant/RAMcache状态扩展"
  mkdir -p "$variant_dir"
  /bin/cp "$src"/manifest.json "$src"/popup.html "$src"/popup.js "$src"/service_worker.js "$src"/content.js "$variant_dir"/ || return 1
  "$PY" -I -B - "$variant_dir/manifest.json" "$variant_label" "$interceptor" <<'PY'
import json, sys
p, label, inter = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    d = json.load(open(p, encoding="utf-8"))
except Exception:
    raise SystemExit(1)
d["name"] = "RAMcache 状态（%s）" % ("本机定制版" if label.startswith("本机") else "标准版")
d["description"] = "在标签栏最右侧工具栏图标显示内存盘已用/剩余（只读本机指标；%s）" % (
    "配套身份链接拦截器" if inter else "普通 Chrome 标准版")
json.dump(d, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
PY
  # 同步已加载的本机扩展路径（Chrome Preferences/Secure Preferences 中登记过的旧路径），避免旧版残留
  loaded="$("$PY" -I -B - "$src" <<'PY'
import json, os, re, shutil, sys
src = sys.argv[1]
names = ("manifest.json", "popup.html", "popup.js", "service_worker.js", "content.js")
base = os.path.expanduser("~/Library/Application Support/Google/Chrome")
seen = []
for root, dirs, files in os.walk(base):
    if root.count(os.sep) - base.count(os.sep) > 2:
        dirs[:] = []
        continue
    for fn in files:
        if fn not in ("Preferences", "Secure Preferences"):
            continue
        try:
            txt = open(os.path.join(root, fn), encoding="utf-8", errors="ignore").read()
        except Exception:
            continue
        for m in re.finditer(r'[^"]*Chrome缓存状态扩展', txt):
            p = m.group(0).strip('"')
            if os.path.isdir(p) and p not in seen and os.path.isfile(os.path.join(p, "manifest.json")):
                seen.append(p)
for p in seen:
    if os.path.realpath(p) == os.path.realpath(src):
        continue
    for n in names:
        try:
            shutil.copy2(os.path.join(src, n), os.path.join(p, n))
        except Exception:
            pass
print("\n".join(seen))
PY
)"
  "$PY" -I -B - "$RAM_HOME/chrome_ext_variant.json" "$variant" "$variant_label" "$variant_dir" "$interceptor" "$loaded" <<'PY'
import json, sys, time
p, variant, label, d, inter, loaded = sys.argv[1:7]
json.dump({"variant": variant, "label": label, "install_dir": d,
           "identity_interceptor": inter, "loaded_paths": [x for x in loaded.splitlines() if x],
           "updated": time.time()}, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
PY
  echo "  Chrome 扩展：$variant_label"
  echo "  - 身份链接拦截器：${interceptor:-未安装 → 使用标准版}"
  echo "  - 部署目录：$variant_dir"
  [ -n "$loaded" ] && echo "  - 已同步已加载扩展路径：$loaded"
  return 0
}

mkdir -p "$RAM_HOME"/{logs,backing,archive,social,writeback,blocks,sink} "$HOME/Library/LaunchAgents"
printf '%s\n' "$REPO" > "$RAM_HOME/install_root"

if [ "$(uname -s)" != "Darwin" ]; then
  echo "仅支持 macOS" >&2
  exit 1
fi

echo "== 1/6 构建 SwiftUI 主 App =="
bash "$REPO/Scripts/内存盘.command" ui build || exit 1

echo "== 2/6 主 App 安装到规范路径 + LaunchAgent（唯一入口，禁止仓库副本再启动） =="
# 历史遗留的独立守护与过期备份统一由 ui install 内的 retire_independent_agents 处理；
# 主 App 安装只走 `内存盘.command ui install`：复制到 /Applications（或 ~/Applications）、
# 写入指向规范副本的 LaunchAgent、清理仓库 build/Release 暂存副本，避免出现两份 App。
rm -f "$HOME"/Library/LaunchAgents/local.wb.*.plist.wb-superseded 2>/dev/null || true
bash "$REPO/Scripts/内存盘.command" ui install || { echo "错误：主 App 安装失败" >&2; exit 1; }
echo "  local.wb.ram-monitor.plist（指向 ${INST}；崩溃自动拉起，手动正常退出不重启）"

echo "== 3/6 显存卷 root 守护（仅此步需一次管理员授权；无 GPU 自动跳过） =="
if install_vram_daemon; then
  echo "  显存卷守护步骤完成；App 内开关/调容量不再弹密码"
else
  echo "  警告：显存卷守护未安装（取消授权或安装失败）；其余功能不受影响，可稍后重跑本脚本补装" >&2
fi

echo "== 4/6 Chrome 扩展（智能识别：身份链接拦截器 → 本机定制版 / 未安装 → 标准版） =="
install_chrome_extension || echo "  警告：Chrome 扩展部署失败（不影响内存盘与守护）" >&2

echo "== 5/6 自检 =="
echo "  状态目录：$RAM_HOME"
echo "  App（规范安装副本）：$([ -d "$INST" ] && echo "就绪 $INST" || echo "缺失 $INST")"
echo "  仓库构建暂存副本：$([ -d "$APP" ] && echo "仍存在（异常，请检查权限）" || echo "已清理（无重复 App）")"
echo "  显存守护：$(launchctl print system/local.wb.ram-vramfs >/dev/null 2>&1 && echo 已加载 || echo 未加载/无GPU跳过)"
echo "  显存卷开关：默认关闭（App → 设置 → 显存卷 打开即挂载，无需密码）"
echo "  Chrome 扩展配置：$RAM_HOME/chrome_ext_variant.json"

echo "== 6/6 确认主 App 运行（单实例，仅规范副本） =="
n="$(pgrep -x RAMCacheManager 2>/dev/null | wc -l | tr -d ' ')"
if [ "$n" = "1" ]; then
  echo "  主 App 已在运行：$(pgrep -fl "RAMCacheManager.app/Contents/MacOS/RAMCacheManager" | head -1 | cut -c1-160)"
else
  if [ "$n" -gt 1 ]; then
    echo "  检测到 ${n} 个主 App 实例，重启为单实例…"
  fi
  bash "$REPO/Scripts/内存盘.command" ui start
fi

echo "完成。全部安装步骤已合并到本脚本（显存守护、内存盘/浏览器扩展示例、主守护与统一托管）。"
