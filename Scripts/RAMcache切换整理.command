#!/bin/bash
# 一次性切卷整理：清理同路径重复挂载的旧共享卷，迁移数据并切换到 RAMcache 单卷。
# 执行前请退出 Chrome 和 WorkBuddy（它们持有旧卷上的缓存文件，在线无法卸载）。
# 用法：bash Scripts/RAMcache切换整理.command [--dry-run]
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO"
export WB_RAM_VOLUME_NAME="${WB_RAM_VOLUME_NAME:-RAMcache}"
OLD_VOL="${WB_RAM_OLD_VOLUME_NAME:-ChromeRAMCache}"
NEW_VOL="$WB_RAM_VOLUME_NAME"
OLD_MNT="/Volumes/$OLD_VOL"
NEW_MNT="/Volumes/$NEW_VOL"
RAM_HOME="${WB_RAM_HOME:-$HOME/Library/Application Support/RAMCacheManager}"
DRY=0
[ "${1:-}" = "--dry-run" ] && DRY=1

echo "旧卷: $OLD_MNT ($(mount | grep -c " on $OLD_MNT " || true) 重挂载)"
echo "新卷: $NEW_MNT"

if [ "$DRY" = 1 ]; then
  python3 - "$OLD_MNT" "$NEW_MNT" <<'PY'
import os, sys
old, new = sys.argv[1], sys.argv[2]
roots = [os.path.expanduser("~/Library/Application Support"),
         os.path.expanduser("~/Library/Caches"),
         os.path.expanduser("~/Library/Containers"),
         os.path.expanduser("~/.cache"),
         os.path.expanduser("~/WorkBuddy")]
links = []
for r in roots:
    if not os.path.isdir(r):
        continue
    for dp, dn, fn in os.walk(r):
        for n in dn + fn:
            p = os.path.join(dp, n)
            try:
                if os.path.islink(p) and old in os.readlink(p):
                    links.append((p, os.readlink(p)))
            except OSError:
                pass
print("待重写软链:", len(links))
for p, t in links:
    print(" ", p, "->", t)
PY
  echo "[dry-run] 未修改任何状态"
  exit 0
fi

# 1) 占用门禁：有进程持有旧卷文件则拒绝，禁止强杀
busy="$(fuser -c "$OLD_MNT" 2>/dev/null | tr ' ' '\n' | grep -E '^[0-9]+$' | sort -un || true)"
if [ -n "$busy" ]; then
  echo "错误：旧卷仍被进程占用，请先退出 Chrome / WorkBuddy 等程序后重跑：" >&2
  for p in $busy; do
    echo "  PID $p: $(lsof -p "$p" 2>/dev/null | grep "$OLD_MNT" | head -1 || true)" >&2
  done
  exit 2
fi

# 2) 停止本 App 与托管守护
if [ -f "$RAM_HOME/supervised_pids.json" ]; then
  python3 - "$RAM_HOME/supervised_pids.json" <<'PY'
import json, os, signal, sys
try:
    d = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    sys.exit(0)
for k, v in d.items():
    pid = v.get("pid") if isinstance(v, dict) else None
    if isinstance(pid, int) and pid > 1:
        try:
            os.kill(pid, signal.SIGTERM)
            print("已停止守护", k, pid)
        except OSError:
            pass
PY
fi
pkill -x RAMCacheManager 2>/dev/null || true
sleep 1

# 3) 备份当前可见内容（含活跃缓存），再逐层卸载旧卷
STAGE="$RAM_HOME/.ram_cache_migrate"
rm -rf "$STAGE"
mkdir -p "$STAGE"
for entry in "$OLD_MNT"/* "$OLD_MNT"/.[!.]* "$OLD_MNT"/..?*; do
  [ -e "$entry" ] || continue
  base="$(basename "$entry")"
  case "$base" in .DS_Store|.Trashes|.TemporaryItems|.fseventsd) continue ;; esac
  /usr/bin/ditto "$entry" "$STAGE/$base" || { echo "错误：备份 $base 失败" >&2; exit 3; }
done
echo "已备份 $(du -sh "$STAGE" | awk '{print $1}') 到临时暂存区"

devs="$(mount | awk -v m=" on $OLD_MNT " 'index($0, m) > 0 { print $1 }' | tail -r)"
for dev in $devs; do
  hdiutil detach "$dev" -force >/dev/null 2>&1 || { echo "错误：卸载 $dev 失败" >&2; exit 4; }
  echo "已卸载重复卷 $dev"
done
rmdir "$OLD_MNT" 2>/dev/null || true

# 4) 指数与软链切换到新卷名，再重建单卷
python3 - "$RAM_HOME/partition_index.json" "$OLD_MNT" "$NEW_MNT" <<'PY'
import json, os, sys
idx_path, old, new = sys.argv[1], sys.argv[2], sys.argv[3]
if os.path.isfile(idx_path):
    d = json.load(open(idx_path, encoding="utf-8"))
    vol = (d.get("volumes") or {}).get("shared") or {}
    if vol:
        vol["mount"] = new
        vol.pop("dev", None)
        vol.pop("size_mib", None)
    for e in (d.get("targets") or {}).values():
        for k in ("dest",):
            if isinstance(e.get(k), str) and e[k].startswith(old + os.sep):
                e[k] = new + e[k][len(old):]
    tmp = idx_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(tmp, idx_path)

roots = [os.path.expanduser("~/Library/Application Support"),
         os.path.expanduser("~/Library/Caches"),
         os.path.expanduser("~/Library/Containers"),
         os.path.expanduser("~/.cache"),
         os.path.expanduser("~/WorkBuddy")]
n = 0
for r in roots:
    if not os.path.isdir(r):
        continue
    for dp, dn, fn in os.walk(r):
        for name in dn + fn:
            p = os.path.join(dp, name)
            try:
                if os.path.islink(p):
                    t = os.readlink(p)
                    if t.startswith(old + os.sep) or t == old:
                        os.unlink(p)
                        os.symlink(new + t[len(old):], p)
                        n += 1
            except OSError:
                pass
print("已重写软链:", n)
PY

export WB_RAM_MNT="$NEW_MNT"
bash "$REPO/Scripts/chrome_ram_disk.sh" ensure || true
for entry in "$STAGE"/*; do
  [ -e "$entry" ] || continue
  /usr/bin/ditto "$entry" "$NEW_MNT/$(basename "$entry")" || echo "警告：还原 $(basename "$entry") 失败" >&2
done
rm -rf "$STAGE"

python3 -B "$REPO/Engine/.ram_partitions.py" shared >/dev/null 2>&1 || true
python3 -B "$REPO/Engine/.ram_partitions.py" sync-links >/dev/null 2>&1 || true
python3 -B "$REPO/Engine/.ram_partitions.py" heal >/dev/null 2>&1 || true
bash "$REPO/Scripts/chrome_ram_disk.sh" ensure >/dev/null 2>&1 || true
open -g /Applications/RAMCacheManager.app 2>/dev/null || true

echo "完成：共享卷已切换为 $NEW_MNT"
echo "请在 Finder 侧边栏删除旧 $OLD_VOL 条目，重新拖入 $NEW_VOL"
echo "当前挂载："
mount | grep "$NEW_MNT" || true
