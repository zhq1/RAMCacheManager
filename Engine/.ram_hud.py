#!/usr/bin/env python3
"""共享内存盘状态指标（Chrome 扩展 + 只读 CDP 浮层，不改 cookie）。

仅读取本机指标：
- Chrome 缓存占用：内存盘 /Volumes/RAMcache/Default（挂载时），否则默认 Chrome 缓存目录
- 整卷已用 / 剩余 / 总容量：df -k /Volumes/RAMcache
- 其它项目占用：整卷已用 - Chrome 缓存占用
- 系统可用内存：vm_stat（macOS）
- 系统磁盘剩余：df -k $HOME

入口：
  .ram_hud.py --once          单次采集并输出文本（测试用）
  .ram_hud.py --daemon        后台守护，注入/刷新全部 Chrome 页面（单实例锁）
  .ram_hud.py --port N --once 指定端口注入一次
"""
import argparse
import fcntl
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
RAM_HOME = os.environ.get("WB_RAM_HOME", os.path.join(HOME, "Library", "Application Support", "RAMCacheManager"))
MNT = os.environ.get("WB_RAM_MNT", "/Volumes/RAMcache")
DEFAULT_USER_DATA = os.path.join(HOME, "Library/Application Support/Google/Chrome")
DEFAULT_PROFILE = os.path.join(DEFAULT_USER_DATA, "Default")
PROFILE_CACHE_SUBS = ("Cache", "Code Cache", "GPUCache", "DawnGraphiteCache", "DawnWebGPUCache")
# macOS 上 Chrome 真正的 HTTP 磁盘缓存与代码缓存目录（不在 Application Support 下）
DEFAULT_HTTP_CACHE = os.path.join(HOME, "Library/Caches/Google/Chrome/Default")
def _state_file_in(name):
    """状态文件可能在 日志/ 或 logs/（历史目录分裂）：优先已存在的，其次 日志/。"""
    for sub in ("日志", "logs"):
        p = os.path.join(RAM_HOME, sub, name)
        if os.path.exists(p):
            return p
    return os.path.join(RAM_HOME, "日志", name)


STATE_FILE = os.environ.get(
    "WB_RAM_STATE_FILE", _state_file_in("chrome_ram_disk.state"))
RAM_RESERVE_MIB = 1
# 与 chrome_ram_disk.sh 同口径：外部程序安全余量 = max(8MiB, 有效峰值 5%)
FREE_RESERVE_MIB = int(os.environ.get("WB_RAM_FREE_RESERVE_MIB", "8"))
FREE_RATIO_PCT = int(os.environ.get("WB_RAM_FREE_RATIO_PCT", "5"))
CHROME_CACHE_MIN_MIB = 48
LOCK_FILE = os.path.join(RAM_HOME, "日志", ".ram_hud.lock")
DESKTOP = os.path.join(HOME, "Desktop")
HTTP_PORT = 18923
HUD_ID = "wb-ram-hud"
# 桌面/卷根状态 txt 已废弃：仅保留桌面图表控件显示；设为 1 才恢复旧 txt 标签
DESKTOP_LABEL_ENABLED = os.environ.get("WB_RAM_DESKTOP_LABEL", "0") == "1"
EXT_MANIFEST = os.path.normpath(os.path.join(HERE, "..", "Scripts", "Chrome缓存状态扩展", "manifest.json"))

_spec = importlib.util.spec_from_file_location("cdp_ws", os.path.join(HERE, ".cdp_ws.py"))
cg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cg)


def _run(cmd, timeout=3):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return (r.stdout or "").strip(), r.returncode
    except Exception:
        return "", 1


def df_mib(path):
    """返回 (total_mib, used_mib, avail_mib)；路径不存在返回 (0,0,0)。"""
    out, rc = _run(["df", "-k", path])
    if rc != 0:
        return 0, 0, 0
    lines = out.splitlines()
    if len(lines) < 2:
        return 0, 0, 0
    parts = lines[1].split()
    if len(parts) < 5:
        return 0, 0, 0
    try:
        return tuple(int(parts[i]) // 1024 for i in (1, 2, 3))
    except ValueError:
        return 0, 0, 0


def du_mib(path):
    """目录占用 MiB（只读）。"""
    out, rc = _run(["du", "-sk", path], timeout=5)
    if rc != 0:
        return 0
    m = re.match(r"(\d+)", out.splitlines()[0] if out else "")
    return int(m.group(1)) // 1024 if m else 0


_SHARED_MOD = None
_CACHE_MIB_TS = 0.0
_CACHE_MIB_VAL = 0


def _shared():
    """加载共享采样模块（.ram_apps.py 与 .ram_hud.py 共用同一份 statvfs/vm_stat/pgrep 口径）。"""
    global _SHARED_MOD
    if _SHARED_MOD is None:
        p = os.path.join(HERE, ".ram_shared_metrics.py")
        if not os.path.isfile(p):
            return None
        spec = importlib.util.spec_from_file_location("wb_ram_hud_shared", p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _SHARED_MOD = mod
    return _SHARED_MOD


def cache_used_mib(now=None):
    """当前缓存占用 MiB：内存盘挂载时取内存盘 Default，否则取默认 profile 缓存目录；10s 缓存避免重复 du。"""
    global _CACHE_MIB_TS, _CACHE_MIB_VAL
    now = time.time() if now is None else now
    if _CACHE_MIB_TS and now - _CACHE_MIB_TS < 10.0:
        return _CACHE_MIB_VAL
    target = os.path.join(MNT, "Default") if os.path.isdir(MNT) else None
    if target:
        _CACHE_MIB_TS, _CACHE_MIB_VAL = now, du_mib(target)
        return _CACHE_MIB_VAL
    total = 0
    for base, subs in ((DEFAULT_PROFILE, PROFILE_CACHE_SUBS),
                       (DEFAULT_HTTP_CACHE, ("Cache", "Code Cache"))):
        for sub in subs:
            p = os.path.join(base, sub)
            if os.path.isdir(p) and not os.path.islink(p):
                total += du_mib(p)
    _CACHE_MIB_TS, _CACHE_MIB_VAL = now, total
    return total


def read_ram_state():
    """读取容量管理 state；字段缺失/非法一律 0。"""
    out = {"peak_total_mib": 0, "peak_other_mib": 0, "low_streak": 0, "pending_resize": 0}
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            for line in f:
                if "=" not in line:
                    continue
                k, v = line.strip().split("=", 1)
                if k in out and v.isdigit():
                    out[k] = int(v)
    except OSError:
        pass
    return out


def free_target_mib(peak_total_mib):
    """与 chrome_ram_disk.sh 同口径的外部程序可用余量目标：max(8MiB, 峰值 5%)。"""
    return max(FREE_RESERVE_MIB, int(peak_total_mib or 0) * FREE_RATIO_PCT // 100)


def chrome_cache_limit_mib(total_mib, other_mib):
    """与 chrome_ram_disk.sh cache_size_mib 同口径的 Chrome 缓存上限。"""
    total = max(0, int(total_mib or 0))
    other = max(0, int(other_mib or 0))
    if total <= 0:
        return 0
    cache = max(CHROME_CACHE_MIN_MIB, total - other - RAM_RESERVE_MIB)
    reserve = max(16, free_target_mib(total))
    hard = max(CHROME_CACHE_MIN_MIB, total - reserve)
    return min(cache, hard)


def available_mem_mib():
    """macOS 可用内存 MiB（free + inactive，与 chrome_ram_disk.sh 同口径）。"""
    if sys.platform != "darwin":
        return 0
    out, rc = _run(["vm_stat"])
    if rc != 0:
        return 0
    vals = {}
    for line in out.splitlines():
        m = re.match(r"Pages (free|inactive):\s+(\d+)", line)
        if m:
            vals[m.group(1)] = int(m.group(2))
    return (vals.get("free", 0) + vals.get("inactive", 0)) * 4096 // 1048576


def fmt_size(mib):
    """统一容量显示：达到 1024 自动升级 GiB / TiB。"""
    mib = max(0.0, float(mib or 0))
    if mib >= 1024 * 1024:
        return "%.2f TiB" % (mib / 1048576.0)
    if mib >= 1024:
        return "%.1f GiB" % (mib / 1024.0)
    return "%.0f MiB" % mib


def _profile_ram_cache_dir():
    """默认 profile 的可再生缓存是否真的走内存盘；返回指向内存盘的缓存目录，否则 ""。

    判据：macOS 上 Chrome 的 HTTP 磁盘缓存与代码缓存位于 ~/Library/Caches/Google/Chrome/Default
    （不是 Application Support 下的同名目录）。该 Cache 必须是软链且指向内存盘；若是真实磁盘
    目录则判定未走内存盘（即使 Application Support 下旧软链存在也不得误报为已启用）。
    仅当 HTTP 缓存目录尚未生成（首次启动前）才回退参考 Application Support 内的缓存软链。
    """
    mnts = (os.path.normpath(MNT), os.path.realpath(MNT))

    def _under_mnt(p):
        return any(p == m or p.startswith(m + os.sep) for m in mnts)

    hc = os.path.join(DEFAULT_HTTP_CACHE, "Cache")
    if os.path.islink(hc):
        try:
            tgt = os.path.realpath(hc)
        except OSError:
            tgt = ""
        # 悬空链（内存盘被重建/遮蔽后目标不存在）不算已启用，避免状态假阳性
        return tgt if tgt and os.path.isdir(tgt) and _under_mnt(tgt) else ""
    if os.path.isdir(hc):
        return ""  # 真实磁盘目录：HTTP 缓存写 SSD，未启用内存盘
    linked = []
    for sub in PROFILE_CACHE_SUBS:
        p = os.path.join(DEFAULT_PROFILE, sub)
        try:
            if not os.path.islink(p):
                continue
            tgt = os.path.realpath(p)
        except OSError:
            continue
        if os.path.isdir(tgt) and _under_mnt(tgt):
            linked.append((sub, tgt))
    if not linked:
        return ""
    for sub, tgt in linked:
        if sub == "Cache":
            return tgt
    return linked[0][1]


def chrome_cache_status():
    """判断默认 Chrome 当前是否使用内存盘缓存。

    两种生效方式（任一命中即 ram_active=True）：
    1) 默认主进程带 `--disk-cache-dir=<内存盘路径>`（由统一启动器/RAM.app 入口启动）；
    2) 默认 profile 的 Cache/Code Cache/GPUCache 已软链到内存盘（从 Dock 直接启动官方 Chrome 也生效）。
    身份实例（独立 --user-data-dir）不代表默认浏览器，跳过；只有身份实例时才回退参考第一个。
    """
    info = {"chrome_running": False, "ram_active": False, "cache_dir": ""}
    try:
        r = subprocess.run(["pgrep", "-fl", "Google Chrome.app/Contents/MacOS/Google Chrome"],
                           capture_output=True, text=True, timeout=3)
        lines = (r.stdout or "").splitlines()
    except Exception:
        return info
    candidates = [ln for ln in lines
                  if "Google Chrome.app/Contents/MacOS/Google Chrome" in ln and "--type=" not in ln]
    if not candidates:
        return info
    info["chrome_running"] = True
    chosen = ""
    for ln in candidates:
        ud = re.search(r"--user-data-dir=(?:\"([^\"]+)\"|'([^']+)'|(\S+))", ln)
        if ud:
            path = (ud.group(1) or ud.group(2) or ud.group(3) or "").rstrip("/")
            if os.path.normpath(path) != os.path.normpath(DEFAULT_USER_DATA):
                continue  # 身份/隔离实例，非默认浏览器
        chosen = ln
        break
    if not chosen:
        chosen = candidates[0]
    m = re.search(r"--disk-cache-dir=(?:\"([^\"]+)\"|'([^']+)'|(\S+))", chosen)
    if m:
        info["cache_dir"] = (m.group(1) or m.group(2) or m.group(3) or "").rstrip("/")
        norm = os.path.normpath(info["cache_dir"])
        mnts = (os.path.normpath(MNT), os.path.realpath(MNT))
        if any(norm == m or norm.startswith(m + os.sep) for m in mnts):
            info["ram_active"] = True
            return info
    # 无参数（从 Dock 直接启动官方 Chrome）或参数未指向内存盘：看默认 profile 缓存软链
    link_dir = _profile_ram_cache_dir()
    if link_dir:
        info["ram_active"] = True
        if not info["cache_dir"]:
            info["cache_dir"] = link_dir
    return info


def apps_status():
    """轻量统计多应用纳管链接数；加载失败返回零值。"""
    try:
        path = os.path.join(HERE, ".ram_apps.py")
        spec = importlib.util.spec_from_file_location("wb_ram_apps_hud", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        linked = sum(1 for t in mod.TARGETS if mod.linked(t["src"], t["ram"]))
        return {"ram_apps_linked": linked, "ram_apps_total": len(mod.TARGETS)}
    except Exception:
        return {"ram_apps_linked": 0, "ram_apps_total": 0}


def learn_status():
    """只读学习/退避指标；state 缺失或损坏返回零值，不触发采集。"""
    # 学习状态固定由 .ram_learn.py 写 RAM_HOME/日志；state 同目录只是兼容旧布局
    path = os.path.join(os.path.dirname(STATE_FILE), "ram_learn.state")
    if not os.path.exists(path):
        path = _state_file_in("ram_learn.state")
    out = {"ram_backoff_level": "NORMAL", "ram_budget_mib": 0,
           "ram_total_volumes_mib": 0, "learn_boost_mib": 0,
           "learn_demoted_files": 0, "learn_evicted_files": 0,
           "ram_reclaim_mib": 0}
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict):
            return out
        b = d.get("backoff", {}) if isinstance(d.get("backoff"), dict) else {}
        a = d.get("actions", {}) if isinstance(d.get("actions"), dict) else {}
        out["ram_backoff_level"] = str(b.get("level", "NORMAL"))
        out["ram_budget_mib"] = int(b.get("budget_mib", 0) or 0)
        out["ram_total_volumes_mib"] = int(b.get("total_ram_disk_mib", 0) or 0)
        out["learn_boost_mib"] = int(d.get("learn_boost_mib", 0) or 0)
        out["learn_demoted_files"] = int(a.get("demoted_files", 0) or 0)
        out["learn_evicted_files"] = int(a.get("evicted_files", 0) or 0)
        rb = d.get("rebalance", {}) if isinstance(d.get("rebalance"), dict) else {}
        out["ram_reclaim_mib"] = int(rb.get("reclaim_mib", 0) or 0)
    except (OSError, ValueError, TypeError):
        pass
    return out


def collect_metrics():
    """采集全部指标，返回 dict。优先复用共享 runtime 快照，避免重复 df/vm_stat/pgrep；任何失败返回零值。"""
    mod = _shared()
    shared = mod.read_runtime() if mod else None
    if shared:
        ram_total = int(shared.get("ram_total_mib", 0) or 0)
        ram_used = int(shared.get("ram_used_mib", 0) or 0)
        ram_avail = int(shared.get("ram_avail_mib", 0) or 0)
        disk_avail = int(shared.get("disk_avail_mib", 0) or 0)
        mem_avail = int(shared.get("mem_avail_mib", 0) or 0)
    else:
        ram_total, ram_used, ram_avail = df_mib(MNT) if os.path.isdir(MNT) else (0, 0, 0)
        disk_total, _, disk_avail = df_mib(HOME)
        mem_avail = available_mem_mib()
    cache = cache_used_mib()
    other = max(0, ram_used - cache) if ram_total else 0
    state = read_ram_state()
    return {
        "ram_mounted": bool(ram_total),
        "ram_total_mib": ram_total,
        "ram_used_mib": ram_used,
        "ram_avail_mib": ram_avail,
        "ram_other_mib": other,
        "ram_peak_total_mib": state["peak_total_mib"],
        "ram_peak_other_mib": state["peak_other_mib"],
        "ram_free_target_mib": free_target_mib(state["peak_total_mib"]),
        "ram_low_streak": state["low_streak"],
        "ram_pending_resize": state["pending_resize"],
        "chrome_cache_limit_mib": chrome_cache_limit_mib(ram_total, state["peak_other_mib"]),
        "cache_mib": cache,
        "disk_avail_mib": disk_avail,
        "mem_avail_mib": mem_avail,
        **apps_status(),
        **learn_status(),
        **chrome_cache_status(),
    }


def format_text(m):
    """生成 HUD 文本：Chrome 缓存 + 其它项目 + 内存盘剩余 + 可用内存。"""
    cache = "Chrome缓存 %s" % fmt_size(m["cache_mib"])
    other = max(0, int(m.get("ram_other_mib", 0) or 0))
    parts = [cache]
    if other:
        parts.append("其它 %s" % fmt_size(other))
    if m["ram_mounted"]:
        parts.append("内存盘剩余 %s / %s" % (fmt_size(m["ram_avail_mib"]), fmt_size(m["ram_total_mib"])))
    else:
        parts.append("内存盘未启用 · 磁盘剩余 %s" % fmt_size(m["disk_avail_mib"]))
    if m["mem_avail_mib"]:
        parts.append("可用内存 %s" % fmt_size(m["mem_avail_mib"]))
    level = m.get("ram_backoff_level", "NORMAL")
    if level in ("CAUTION", "PRESSURE", "CRITICAL"):
        parts.append("内存退避:%s" % level)
    reclaim = int(m.get("ram_reclaim_mib", 0) or 0)
    if reclaim > 0:
        parts.append("可回收 %s" % fmt_size(reclaim))
    return " | ".join(parts)


def volume_label(m):
    """生成桌面 RAMcache 卷内的状态文件名（Finder 直接可见）。"""
    used = max(0, m["ram_total_mib"] - m["ram_avail_mib"])
    return "已用 %s · 剩余 %s（共 %s）.txt" % (
        fmt_size(used), fmt_size(m["ram_avail_mib"]), fmt_size(m["ram_total_mib"]))


def desktop_label(m):
    """桌面状态文件名：短名避免 Finder 截断，数字一行可见。"""
    total = float(m.get("ram_total_mib", 0))
    free = float(m.get("ram_avail_mib", 0))
    return "已用%d 剩%d.txt" % (max(0, round(total - free)), round(free))


def sync_desktop_label(m, desktop=DESKTOP):
    """在桌面维护 0 字节状态文件，文件名即实时占用/剩余；数值不变不写盘。"""
    if not os.path.isdir(desktop):
        return ""
    name = desktop_label(m)
    target = os.path.join(desktop, name)
    if os.path.exists(target):
        return name
    try:
        olds = []
        for old in os.listdir(desktop):
            is_own = ((old.startswith("已用") and " 剩" in old and old.endswith(".txt"))
                      or (old.startswith("RAMcache 已用 ") and old.endswith(".txt")))
            if is_own and old != name:
                olds.append(old)
        if olds and not os.path.exists(target):
            try:
                os.rename(os.path.join(desktop, olds[0]), target)
                olds = olds[1:]
            except OSError:
                pass
        for old in olds:
            try:
                os.unlink(os.path.join(desktop, old))
            except OSError:
                pass
        if not os.path.exists(target):
            with open(target, "w"):
                pass
        return name
    except OSError:
        return ""


def sync_volume_label(m, mount=MNT):
    """在内存盘根目录维护 0 字节状态文件，文件名即实时占用/剩余。

    仅操作 RAM 盘根目录（不碰 Default 缓存目录），数值不变时不写盘。
    返回状态文件名；卷未挂载返回空串。
    """
    if not os.path.isdir(mount):
        return ""
    name = volume_label(m)
    target = os.path.join(mount, name)
    if os.path.exists(target):
        return name
    try:
        for old in os.listdir(mount):
            if old.startswith("已用 ") and old.endswith(".txt") and old != name:
                try:
                    os.rename(os.path.join(mount, old), target)
                    return name
                except OSError:
                    break
        if not os.path.exists(target):
            with open(target, "w"):
                pass
        return name
    except OSError:
        return ""


def _is_label_name(name):
    return (((name.startswith("已用") and (" 剩" in name or "剩余" in name))
             or name.startswith("RAMcache 已用 ")) and name.endswith(".txt"))


def cleanup_legacy_labels(desktop=DESKTOP, mount=MNT):
    """删除旧版桌面/卷根状态 txt：新方案不再生成任何桌面标签文件。"""
    removed = 0
    for d in (desktop, mount):
        if not os.path.isdir(d) or os.path.islink(d):
            continue
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for name in names:
            if not _is_label_name(name):
                continue
            p = os.path.join(d, name)
            if os.path.islink(p) or not os.path.isfile(p):
                continue
            try:
                os.unlink(p)
                removed += 1
            except OSError:
                pass
    return removed


HUD_JS_TPL = r"""
(function(){
  var txt = %s;
  var id = '%s';
  var host = document.getElementById(id);
  if (!host) {
    host = document.createElement('div');
    host.id = id;
    (document.documentElement || document.body || document).appendChild(host);
  }
  var sr = host.shadowRoot;
  if (!sr) {
    try { sr = host.attachShadow({mode:'closed'}); } catch(e) { return 'attach_error:' + e; }
  }
  if (!sr.querySelector('style')) {
    var st = document.createElement('style');
    st.textContent = ':host{all:initial}' +
      '.wb-hud{position:fixed;top:8px;right:8px;z-index:2147483647;' +
      'padding:5px 10px;border-radius:7px;background:rgba(20,22,26,.78);' +
      'color:#f2f4f8;font:11px/1.4 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;' +
      'font-variant-numeric:tabular-nums;white-space:nowrap;pointer-events:none;' +
      'box-shadow:0 2px 10px rgba(0,0,0,.22);letter-spacing:.1px}';
    sr.appendChild(st);
  }
  var el = sr.querySelector('.wb-hud');
  if (!el) {
    el = document.createElement('div');
    el.className = 'wb-hud';
    sr.appendChild(el);
  }
  if (el.textContent !== txt) el.textContent = txt;
  return 'ok';
})()
"""


def hud_js(text):
    return HUD_JS_TPL % (json.dumps(text, ensure_ascii=False), HUD_ID)


def discover_ports():
    """枚举本机所有带 --remote-debugging-port 的 Chrome 主进程端口（优先复用共享快照）。"""
    mod = _shared()
    shared = mod.read_runtime() if mod else None
    if shared and isinstance(shared.get("chrome_ports"), list):
        return sorted(int(x) for x in shared["chrome_ports"])
    out, rc = _run(["pgrep", "-fl", "Google Chrome"], timeout=3)
    if rc != 0 or not out:
        return []
    ports = set()
    for line in out.splitlines():
        if "--type=" in line or "--remote-debugging-port=" not in line:
            continue
        for m in re.finditer(r"--remote-debugging-port=(\d+)", line):
            ports.add(int(m.group(1)))
    return sorted(ports)


def cdp_pages(port, timeout=2):
    """返回该端口上 type=page 的 target 列表。"""
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/json/list" % port, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
        return [t for t in data if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
    except Exception:
        return []


def inject_once(port, text, injected=None, timeout=3):
    """向指定端口的全部页面注入/更新 HUD。返回成功页面数。"""
    pages = cdp_pages(port, timeout)
    if not pages:
        return 0
    expr = hud_js(text)
    ok = 0
    for t in pages:
        ws = t["webSocketDebuggerUrl"]
        c = None
        try:
            c = cg.CDPClient(ws, timeout=timeout)
            if injected is not None and ws not in injected:
                try:
                    c.call("Page.enable")
                    c.call("Page.addScriptToEvaluateOnNewDocument", {"source": expr})
                except Exception:
                    pass
                injected.add(ws)
            c.call("Runtime.evaluate", {"expression": expr, "returnByValue": True})
            ok += 1
        except Exception:
            continue
        finally:
            if c:
                try:
                    c.close()
                except Exception:
                    pass
    return ok


def start_http_server(port=HTTP_PORT, latest=None):
    """仅监听 127.0.0.1 的只读指标服务，供 Chrome 扩展使用；失败不阻断守护。

    多线程处理请求 + 优先返回守护最新缓存的指标（latest["metrics"]），不在请求线程里
    重复跑 du/pgrep 等子进程；防止单线程 HTTPServer 被某次慢采集卡住导致扩展判“未连接”。
    """
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    hits = [0]
    ver_cache = [""]
    latest = latest if latest is not None else {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits[0] += 1
            m = latest.get("metrics")
            if m is None:
                m = collect_metrics()
            try:
                if not ver_cache[0]:
                    with open(EXT_MANIFEST, encoding="utf-8") as f:
                        v = json.load(f).get("version", "")
                    if v:
                        ver_cache[0] = v
            except Exception:
                pass
            ext_ver = ver_cache[0]
            body = json.dumps({"text": format_text(m), "label": volume_label(m),
                               "hits": hits[0], "ext_version": ext_ver,
                               **m}, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    try:
        srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv
    except OSError:
        return None


CHROME_SWAP_SCRIPT = os.path.normpath(os.path.join(HERE, "..", "Scripts", "chrome_ram_disk.sh"))


def chrome_swap_tick(prev_running):
    """Chrome 运行→退出边沿触发换链脚本（把 Cache/Code Cache 切到内存盘）。

    作为 LaunchAgent WatchPaths 的兜底：launchd 拒绝 bootstrap 或 WatchPaths
    未触发时，左下角常驻 HUD 守护仍能在 ≤interval 内启动 ensure，避免用户退出
    后马上重开 Chrome 抢跑。返回本次采样是否在运行。
    """
    running = False
    try:
        r = subprocess.run(["pgrep", "-fl", "Google Chrome.app/Contents/MacOS/Google Chrome"],
                           capture_output=True, text=True, timeout=3)
        running = any("Google Chrome.app/Contents/MacOS/Google Chrome" in ln and "--type=" not in ln
                      for ln in (r.stdout or "").splitlines())
    except Exception:
        return False
    if prev_running and not running:
        try:
            dup = subprocess.run(["pgrep", "-f", "chrome_ram_disk.sh ensure"],
                                 capture_output=True, text=True, timeout=2)
            if (dup.stdout or "").strip():
                return running  # 已有 ensure 在跑（apps 守护/定时/上一轮），避免并发改链
        except Exception:
            pass
        try:
            subprocess.Popen(["/bin/bash", CHROME_SWAP_SCRIPT, "ensure"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             stdin=subprocess.DEVNULL, start_new_session=True)
        except Exception:
            pass
    return running


def daemon(interval=2.0, idle_exit=60.0, http_port=HTTP_PORT):
    """单实例守护：持续刷新所有 Chrome 页面 HUD。无 Chrome 超时自动退出。"""
    os.makedirs(os.path.dirname(LOCK_FILE), exist_ok=True)
    with open(LOCK_FILE, "w") as f:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0  # 已有实例
        f.write("%d\n" % os.getpid())
        f.flush()
        latest = {}
        srv = start_http_server(http_port, latest=latest)
        cleanup_legacy_labels()
        last_active = time.time()
        chrome_prev = None
        while True:
            try:
                _mt = globals().get("_MEMTRIM_MOD")
                if _mt is None:
                    import importlib.util as _ilu
                    _sp = _ilu.spec_from_file_location("wb_memtrim", os.path.join(HERE, ".ram_memtrim.py"))
                    _mt = _ilu.module_from_spec(_sp)
                    _sp.loader.exec_module(_mt)
                    globals()["_MEMTRIM_MOD"] = _mt
                _mt.maybe()
                if _mt.should_recycle(92):
                    os._exit(0)
            except Exception:
                pass
            try:
                metrics = collect_metrics()
                chrome_prev = chrome_swap_tick(chrome_prev)
                latest["metrics"] = metrics
                if DESKTOP_LABEL_ENABLED:
                    sync_volume_label(metrics)
                    sync_desktop_label(metrics)
                if discover_ports():
                    last_active = time.time()
                elif not os.path.isdir(MNT) and time.time() - last_active > idle_exit:
                    cleanup_legacy_labels()
                    break
            except Exception as e:
                print("RAM_HUD_LOOP_ERR %r" % (e,), flush=True)
            time.sleep(interval)
    return 0


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--daemon", action="store_true", help="后台守护模式")
    p.add_argument("--once", action="store_true", help="单次采集并输出文本")
    p.add_argument("--port", type=int, default=0, help="指定 CDP 端口（配合 --once）")
    p.add_argument("--interval", type=float, default=2.0)
    p.add_argument("--sync-label", action="store_true", help="配合 --once 同步卷内与桌面状态文件名")
    p.add_argument("--http-port", type=int, default=HTTP_PORT, help="本地指标 HTTP 端口")
    args = p.parse_args()

    if args.once:
        metrics = collect_metrics()
        if args.sync_label:
            sync_volume_label(metrics)
            sync_desktop_label(metrics)
        text = format_text(metrics)
        if args.port:
            print("injected=%d" % inject_once(args.port, text))
        else:
            print(text)
        return 0
    return daemon(args.interval, http_port=args.http_port)


if __name__ == "__main__":
    sys.exit(main())
