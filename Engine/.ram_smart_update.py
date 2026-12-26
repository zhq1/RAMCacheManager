#!/usr/bin/env python3
"""每日智能更新算法：按真实写入分析并更新可设置项目与文件夹。

数据源（全部只读采样，决策后仅写 settings.json 权威源与必要还原）：
  1. .ram_proc_io.py：RUSAGE_INFO_V4 进程级真实块 I/O（活动监视器同源，ri_diskio_byteswritten）
  2. .ram_ui_data.py：CleanUp / 各缓存目录当日写入与占用（mtime 口径估算）及逐子目录扫描结果
  3. .ram_hotspot.py：当日真实写入最多软件及其缓存目录归因

决策规则：
  - 头像/表情/图标等固定资源、敏感数据、Guest/分身、CleanUp 历史记录：强制不纳入内存盘
  - 用户手动覆盖（settings.json.smart_update_manual）永远优先，不被自动改写
  - 得分 = (min(进程真实写,200)*0.20 + min(目录当日写,200)*0.35 + min(占用,200)*0.05) * 类型权重
  - score >= 2.0 且可纳入 → 自动开启；score < 0.6 → 自动关闭（留物理盘）；中间保持现状防抖
  - 每天至多运行一次；报告写入 logs/smart_update_report.json，供 UI 展示与审计

用法：
  .ram_smart_update.py --run       执行当日分析并更新设置
  .ram_smart_update.py --force     忽略当日幂等强制重算
  .ram_smart_update.py --report    只读返回最近报告与开关状态
  .ram_smart_update.py --daily     守护调用（每日一次，尊重开关）
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
RAM_HOME = os.environ.get("WB_RAM_HOME",
                          os.path.join(HOME, "Library", "Application Support", "RAMCacheManager"))
SETTINGS = os.environ.get("WB_RAM_SETTINGS", os.path.join(RAM_HOME, "settings.json"))
REPORT = os.environ.get("WB_RAM_SMART_REPORT",
                        os.path.join(RAM_HOME, "logs", "smart_update_report.json"))
PROC_STATE = os.environ.get("WB_RAM_PROC_IO_STATE",
                            os.path.join(RAM_HOME, "logs", "proc_io_daily.json"))
ENABLE_THRESHOLD = 2.0
DISABLE_THRESHOLD = 0.6
KIND_HIGH = ("编译缓存", "HTTP 缓存", "图片缓存", "视频缓存")
KIND_MID = ("运行日志", "音频缓存", "打包资源")
SENSITIVE_TOKENS = ("cookie", "session", "account", "login", "keychain", "token", "password")
# 每日统计门控：固定午夜 00:00–01:00 优先；关机/错过时改为长时间未操作且系统低负载补执行；
# 每天最多自动执行 MAX_AUTO_PER_DAY 次，避免反复统计浪费资源。手动「立即分析」不受限。
NIGHT_START_HOUR = int(os.environ.get("WB_RAM_SMART_NIGHT_START", "0"))
NIGHT_END_HOUR = int(os.environ.get("WB_RAM_SMART_NIGHT_END", "1"))
IDLE_NEED_SEC = float(os.environ.get("WB_RAM_SMART_IDLE_NEED", "120"))
LOAD_MAX_RATIO = float(os.environ.get("WB_RAM_SMART_LOAD_MAX_RATIO", "0.6"))
FALLBACK_IDLE_NEED_SEC = float(os.environ.get("WB_RAM_SMART_FALLBACK_IDLE_NEED", "600"))
FALLBACK_LOAD_MAX_RATIO = float(os.environ.get("WB_RAM_SMART_FALLBACK_LOAD_MAX_RATIO", "0.3"))
MAX_AUTO_PER_DAY = max(1, int(os.environ.get("WB_RAM_SMART_MAX_AUTO_PER_DAY", "1")))
AUTO_STATE = os.environ.get("WB_RAM_SMART_AUTO_STATE",
                            os.path.join(RAM_HOME, "logs", "smart_auto_state.json"))
# CleanUp 用户历史（records/menu_history）已回物理盘，不再由内存盘智能更新纳管
PROTECTED_IDS = ()


_MODULE_CACHE = {}


def _load(name, fname):
    """进程内按 (模块名, 文件 mtime, size) 缓存，避免 -B 模式下重复 compile 拖慢 UI。"""
    path = os.path.join(HERE, fname)
    if not os.path.isfile(path):
        return None
    try:
        key = (name, fname, os.path.getmtime(path), os.path.getsize(path))
    except OSError:
        return None
    hit = _MODULE_CACHE.get(key)
    if hit is not None:
        return hit
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
        _MODULE_CACHE[key] = mod
        return mod
    except Exception:
        return None


def _day(now=None):
    return time.strftime("%F", time.localtime(time.time() if now is None else now))


def _read_report():
    try:
        with open(REPORT, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_report(d):
    try:
        os.makedirs(os.path.dirname(REPORT), exist_ok=True)
        tmp = REPORT + ".tmp.%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, REPORT)
    except OSError:
        pass


def _proc_io():
    p = _load("wb_smart_proc_io", ".ram_proc_io.py")
    if p:
        try:
            return p.summary()
        except Exception:
            pass
    return {"ok": False, "source": "none", "by_app": {}, "total_write_mib": 0.0,
            "total_read_mib": 0.0}


def _hotspot():
    h = _load("wb_smart_hotspot", ".ram_hotspot.py")
    if h:
        try:
            return h.compute(force=False)
        except Exception:
            pass
    return {}


def _app_write(by_app, target):
    t = (target or "").lower()
    if "chrome" in t:
        return round(float((by_app.get("chrome") or {}).get("write_mib", 0)), 2)
    if "wechat" in t or "xinwechat" in t or "微信" in target:
        return round(float((by_app.get("wechat") or {}).get("write_mib", 0)), 2)
    if "qq" in t:
        return round(float((by_app.get("qq") or {}).get("write_mib", 0)), 2)
    if "cleanup" in t:
        return round(float((by_app.get("cleanup") or {}).get("write_mib", 0)), 2)
    if any(k in t for k in ("npm", "cargo", "pnpm", "go", "uv", "pip", "maven", "gradle", "xcode", "deriveddata")):
        return round(float((by_app.get("dev") or {}).get("write_mib", 0)), 2)
    return 0.0


def _kind_weight(kind_summary, file_count):
    k = kind_summary or ""
    if any(x in k for x in KIND_HIGH):
        return 1.0, "高价值可再生缓存"
    if any(x in k for x in KIND_MID):
        return 0.6, "中价值可再生数据"
    if file_count > 0:
        return 0.35, "类型未明确，保守降权"
    return 0.2, "未扫描到普通文件，保守降权"


def score_of(app_write, dir_write, size_mib, kind_summary, file_count, eligible):
    """返回 (得分, 类型权重, 权重说明)；固定资源永远 0 分。

    目录当日写与占用为主，进程真实写仅作活跃度加成；无目录写且无文件时大幅降权，
    避免「应用写过盘」把其下所有空目录一律纳入内存盘。
    """
    if not eligible:
        return 0.0, 0.0, "固定资源或不可再生，禁止纳入内存盘"
    w, note = _kind_weight(kind_summary, file_count)
    activity = 1.0 if (dir_write > 0 or file_count > 0) else 0.15
    raw = (min(max(dir_write, 0.0), 200.0) * 0.35
           + min(max(size_mib, 0.0), 200.0) * 0.05
           + min(max(app_write, 0.0), 200.0) * 0.10 * activity)
    return round(raw * w, 2), w, note


def _is_protected(ident, key, name, path):
    if ident in PROTECTED_IDS or (ident + ":" + key) in PROTECTED_IDS:
        return True, "受保护的历史/配置数据，不参与自动变更"
    if ident.startswith("chrome:") and ident != "chrome:Default":
        return True, "Chrome Guest/分身独立空间，默认不自动纳入"
    text = ("%s %s %s" % (ident, name, path)).lower()
    if any(tok in text for tok in SENSITIVE_TOKENS):
        return True, "含敏感身份凭据目录，禁止自动纳入"
    return False, ""


def _settings_mod():
    return _load("wb_smart_settings", ".ram_settings.py")


def _manual_map(cfg):
    m = cfg.get("smart_update_manual") if isinstance(cfg, dict) else {}
    return m if isinstance(m, dict) else {}


def _decide(ident, key, name, path, app_write, dir_write, size_mib,
            kind_summary, file_count, eligible, current_enabled, manual):
    protected, preason = _is_protected(ident, key, name, path)
    if protected:
        return {"action": "protected", "score": 0.0, "reason": preason, "changed": False}
    if manual is not None:
        # 用户手动勾选永远优先：固定资源也可由用户自行纳入，智能算法不改写
        return {"action": "manual", "score": score_of(app_write, dir_write, size_mib,
                                                      kind_summary, file_count, True)[0],
                "reason": "用户手动覆盖为%s，智能算法不改写" % ("开启" if manual else "关闭"),
                "changed": False, "want": bool(manual)}
    if not eligible:
        if current_enabled:
            return {"action": "disable", "score": 0.0,
                    "reason": "扫描判定为固定资源/不可再生，自动关闭并留在物理盘", "changed": True}
        return {"action": "protected", "score": 0.0,
                "reason": "扫描判定为固定资源/不可再生，禁止纳入内存盘", "changed": False}
    sc, w, wnote = score_of(app_write, dir_write, size_mib, kind_summary, file_count, True)
    if app_write < 0.5 and dir_write < 0.5:
        return {"action": "keep", "score": sc, "want": current_enabled,
                "reason": "对应软件当日无真实写入且目录无写入，保持现有设置不抖动",
                "changed": False}
    if sc >= ENABLE_THRESHOLD:
        return {"action": "enable", "score": sc, "want": True,
                "reason": "进程真实写 %.2f MiB + 目录当日写 %.2f MiB + 占用 %.2f MiB，%s，判定活跃可纳入"
                          % (app_write, dir_write, size_mib, wnote),
                "changed": not current_enabled}
    if sc < DISABLE_THRESHOLD:
        return {"action": "disable", "score": sc, "want": False,
                "reason": "当日写入低（进程 %.2f / 目录 %.2f MiB，得分 %.2f），留在物理盘"
                          % (app_write, dir_write, sc),
                "changed": current_enabled}
    return {"action": "keep", "score": sc, "want": current_enabled,
            "reason": "得分 %.2f 处于中间区间，保持现状避免抖动" % sc, "changed": False}


def run(force=False, dry_run=False, apply=False, now=None):
    """执行一次当日分析生成推荐；仅 apply=True（用户点「恢复推荐设置」）才改写设置。"""
    day = _day(now)
    S = _settings_mod()
    ui = _load("wb_smart_ui", ".ram_ui_data.py")
    if not S or not ui:
        return {"ok": False, "error": "配置中心或 UI 引擎不可用"}
    cfg = S.load()
    if not force and not int(cfg.get("smart_update_enabled", 1)):
        return {"ok": True, "skipped": True, "reason": "每日智能分析已关闭", "day": day}
    old = _read_report()
    if not force and not apply and old.get("day") == day and old.get("status") == "done":
        out = dict(old)
        out["skipped"] = True
        return out

    proc = _proc_io()
    by_app = proc.get("by_app") or {}
    hotspot = _hotspot()
    manual = _manual_map(cfg)
    identities = (ui.identities_data() or {}).get("identities") or []
    links = (ui.links_data() or {}).get("links") or []
    cleanup_items = [x for x in links if (x.get("id") or "").startswith("cleanup:")]

    decisions = []
    for it in identities:
        ident = it["id"]
        app_w = float(it.get("proc_write_mib") or 0)
        for sub in it.get("sub_links") or []:
            key = sub["key"]
            token = "%s|%s" % (ident, key)
            m = manual.get(token)
            if m is not None:
                m = bool(m)
            dir_w = float(sub.get("disk_write_mib") or 0) + float(sub.get("ram_write_mib") or 0)
            d = _decide(ident, key, sub.get("name", ""), sub.get("abs_path", ""),
                        app_w, dir_w, float(sub.get("size_mib") or 0),
                        sub.get("kind_summary", ""), int(sub.get("file_count") or 0),
                        bool(sub.get("ram_eligible", True)), bool(sub.get("enabled")), m)
            rec = {"scope": "sublink", "id": ident, "key": key,
                   "name": sub.get("short") or sub.get("name", ""),
                   "path": sub.get("path", ""),
                   "app_write_mib": app_w, "dir_write_mib": round(dir_w, 2),
                   "size_mib": float(sub.get("size_mib") or 0),
                   "kind": sub.get("kind_summary", ""),
                   "ram_eligible": bool(sub.get("ram_eligible", True)),
                   "before": bool(sub.get("enabled")), "linked": bool(sub.get("linked"))}
            rec.update(d)
            rec["applied"] = False
            decisions.append(rec)
            if apply and not dry_run and d.get("changed"):
                want = bool(d.get("want"))
                if not want and bool(sub.get("ram_eligible", True)) is False and sub.get("linked"):
                    r = ui.sublink_action(ident, key, False)
                    rec["applied"] = bool(r.get("ok"))
                    rec["error"] = r.get("error", "")
                else:
                    S.set_subfolder(ident, key, want)
                    rec["applied"] = True

    # CleanUp 顶层项目：按 CleanUp 写入量与进程真实写更新 cleanup_disabled
    cleanup_disabled = set(cfg.get("cleanup_disabled") or [])
    for x in cleanup_items:
        ident = x["id"]
        key = ident[len("cleanup:"):]
        m = manual.get(ident)
        if m is not None:
            m = bool(m)
        app_w = _app_write(by_app, "cleanup") / max(1, len(cleanup_items))
        dir_w = float(x.get("disk_write_mib") or 0) + float(x.get("ram_write_mib") or 0)
        d = _decide(ident, key, x.get("title") or key, x.get("src_path", ""),
                    app_w, dir_w, float(x.get("size_mib") or 0),
                    "HTTP 缓存" if "http" in key else "运行日志" if "records" in key else "可再生缓存",
                    10, bool(x.get("exists")) and ident not in PROTECTED_IDS,
                    key not in cleanup_disabled, m)
        rec = {"scope": "cleanup", "id": ident, "key": key,
               "name": x.get("title") or key, "path": x.get("src_path", ""),
               "app_write_mib": round(app_w, 2), "dir_write_mib": round(dir_w, 2),
               "size_mib": float(x.get("size_mib") or 0), "kind": "CleanUp 软件缓存",
               "ram_eligible": True, "before": key not in cleanup_disabled,
               "linked": bool(x.get("linked"))}
        rec.update(d)
        rec["applied"] = False
        decisions.append(rec)
        if apply and not dry_run and d.get("changed"):
            want = bool(d.get("want"))
            if want:
                cleanup_disabled.discard(key)
            else:
                cleanup_disabled.add(key)
            rec["applied"] = True
    if apply and not dry_run and cleanup_disabled != set(cfg.get("cleanup_disabled") or []):
        cfg = S.load()
        cfg["cleanup_disabled"] = sorted(cleanup_disabled)
        S.save(cfg)

    summary = {"analyzed": len(decisions)}
    for d in decisions:
        k = d["action"]
        summary[k] = summary.get(k, 0) + 1
    summary["changed"] = sum(1 for d in decisions if d.get("changed"))
    top_apps = [{"app": a.get("app") or "", "write_mib": float(a.get("write_mib") or 0),
                 "files": int(a.get("files") or 0)}
                for a in (hotspot.get("apps") or [])[:6]]
    out = {
        "ok": True, "status": "done", "skipped": False, "day": day,
        "ts": time.time(), "dry_run": bool(dry_run), "applied": bool(apply),
        "sources": {
            "proc_io": proc.get("source", "none"),
            "proc_by_app": by_app,
            "proc_total_write_mib": proc.get("total_write_mib", 0.0),
            "proc_physical_write_mib": proc.get("physical_write_mib", 0.0),
            "proc_note": proc.get("note", ""),
            "top_write_apps": top_apps,
            "top_write_total_mib": float(hotspot.get("total_mib") or 0),
            "hotspot_top": hotspot.get("top") or hotspot.get("top_app") or "",
            "mtime_estimate": "top_write_apps 为目录 mtime 当日写入下界估计（真实物理侧口径）；proc_by_app 仅为进程逻辑写活跃度参考，不是物理盘写入",
        },
        "thresholds": {"enable": ENABLE_THRESHOLD, "disable": DISABLE_THRESHOLD,
                       "manual_overrides": len(manual)},
        "summary": summary,
        "decisions": decisions,
    }
    if not dry_run:
        _write_report(out)
        if force and not apply:
            try:
                _scan_folders(force=True)
            except Exception:
                pass
    return out


def _hid_idle_seconds():
    """当前用户 HID 空闲秒数（ioreg HIDIdleTime 纳秒→秒）；读取失败返回 -1（未知，不阻塞判定）。"""
    env = os.environ.get("WB_RAM_SMART_IDLE_OVERRIDE")
    if env not in (None, ""):
        try:
            return max(0.0, float(env))
        except ValueError:
            pass
    try:
        r = subprocess.run(["/usr/sbin/ioreg", "-c", "IOHIDSystem", "-d", "4"],
                           capture_output=True, text=True, timeout=3)
        m = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', r.stdout or "")
        if m:
            return int(m.group(1)) / 1e9
    except Exception:
        pass
    return -1.0


def _load1():
    ov = os.environ.get("WB_RAM_SMART_LOAD_OVERRIDE")
    if ov not in (None, ""):
        try:
            return max(0.0, float(ov))
        except ValueError:
            pass
    try:
        return float(os.getloadavg()[0])
    except (OSError, AttributeError):
        return 0.0


def night_idle_gate(now=None, already_today=False):
    """午夜固定窗口优先；错过则长时间未操作 + 低负载补执行。

    返回值保留 night/window/hour/idle_sec/idle_need/load1/ncpu/load_ok/idle_ok/reason，
    并新增 mode（midnight / idle_catchup / wait）、max_per_day、already_today。
    """
    ts = time.time() if now is None else now
    lt = time.localtime(ts)
    h = lt.tm_hour
    if NIGHT_START_HOUR <= NIGHT_END_HOUR:
        night = NIGHT_START_HOUR <= h < NIGHT_END_HOUR
    else:
        night = h >= NIGHT_START_HOUR or h < NIGHT_END_HOUR
    idle = _hid_idle_seconds()
    load1 = _load1()
    ncpu = os.cpu_count() or 1
    idle_need = IDLE_NEED_SEC if night else FALLBACK_IDLE_NEED_SEC
    load_limit = max(0.8, ncpu * LOAD_MAX_RATIO) if night else max(0.6, ncpu * FALLBACK_LOAD_MAX_RATIO)
    idle_ok = idle < 0 or idle >= idle_need
    load_ok = load1 <= load_limit
    timing_ok = bool(idle_ok and load_ok)
    ok = bool(timing_ok and not already_today)
    if already_today:
        mode = "wait"
        why = "今日自动统计已达上限（%d 次/天）" % MAX_AUTO_PER_DAY
    elif not idle_ok:
        mode = "wait"
        why = "用户正在操作（空闲 %.0fs < %.0fs）" % (idle, idle_need)
    elif not load_ok:
        mode = "wait"
        why = "系统负载偏高（load1 %.2f > %.2f）" % (load1, load_limit)
    elif night:
        mode = "midnight"
        why = "午夜固定窗口且用户空闲（空闲 %.0fs，load1 %.2f/%d 核）" % (max(0.0, idle), load1, ncpu)
    else:
        mode = "idle_catchup"
        why = "错过午夜，长时间未操作且系统低负载补统计（空闲 %.0fs ≥ %.0fs，load1 %.2f/%.2f）" % (
            max(0.0, idle), idle_need, load1, load_limit)
    return {"ok": ok, "night": night, "window": "%02d:00–%02d:00" % (NIGHT_START_HOUR, NIGHT_END_HOUR),
            "mode": mode, "max_per_day": MAX_AUTO_PER_DAY, "already_today": bool(already_today),
            "hour": h, "idle_sec": round(max(0.0, idle), 1), "idle_need": idle_need,
            "load1": round(load1, 2), "ncpu": ncpu, "load_ok": load_ok, "idle_ok": idle_ok,
            "reason": why}


def _auto_run_state():
    try:
        d = json.load(open(AUTO_STATE, encoding="utf-8"))
        if isinstance(d, dict):
            return d
    except (OSError, ValueError):
        pass
    return {}


def _auto_run_count(day):
    d = _auto_run_state()
    return int(d.get("count", 0) or 0) if d.get("day") == day else 0


def _mark_auto_run(day, mode):
    d = _auto_run_state()
    if d.get("day") != day:
        d = {"day": day, "count": 0}
    d["count"] = int(d.get("count", 0) or 0) + 1
    d["ts"] = time.time()
    d["mode"] = mode
    try:
        os.makedirs(os.path.dirname(AUTO_STATE), exist_ok=True)
        tmp = AUTO_STATE + ".tmp.%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, AUTO_STATE)
    except OSError:
        pass
    return d["count"]


def daily_tick(now=None):
    """守护每日调用：午夜优先/空闲补执行，每天最多自动统计 MAX_AUTO_PER_DAY 次；只生成推荐，不改写设置。"""
    try:
        S = _settings_mod()
        cfg = S.load() if S else {}
        if not int(cfg.get("smart_update_enabled", 1)):
            return {"ok": True, "skipped": True, "deferred": False, "reason": "disabled"}
        day = time.strftime("%F", time.localtime(time.time() if now is None else now))
        cnt = _auto_run_count(day)
        gate = night_idle_gate(now, already_today=(cnt >= MAX_AUTO_PER_DAY))
        if not gate["ok"]:
            return {"ok": True, "skipped": True, "deferred": not gate["already_today"],
                    "reason": ("等待自动统计窗口：" if not gate["already_today"] else "今日已完成：")
                              + gate["reason"], "gate": gate}
        out = run(force=False, apply=False, now=now)
        if out.get("ok"):
            out["auto_run_count"] = _mark_auto_run(day, gate["mode"])
        out["gate"] = gate
        return out
    except Exception as e:
        return {"ok": False, "error": str(e)}


def apply_recommendations():
    """用户点击「恢复推荐设置」：重算并应用智能推荐。"""
    return run(force=True, apply=True)


def report_payload():
    S = _settings_mod()
    cfg = S.load() if S else {}
    r = _read_report()
    recs = [d for d in (r.get("decisions") or [])
            if d.get("action") in ("enable", "disable") and d.get("changed")]
    cached_folders = _read_folders_cache()
    return {
        "ok": True, "day": _day(),
        "smart_update_enabled": bool(int(cfg.get("smart_update_enabled", 1))),
        "schedule": {"window": "%02d:00–%02d:00" % (NIGHT_START_HOUR, NIGHT_END_HOUR),
                     "night_start": NIGHT_START_HOUR, "night_end": NIGHT_END_HOUR,
                     "idle_need_sec": IDLE_NEED_SEC,
                     "fallback_idle_need_sec": FALLBACK_IDLE_NEED_SEC,
                     "fallback_load_max_ratio": FALLBACK_LOAD_MAX_RATIO,
                     "max_auto_per_day": MAX_AUTO_PER_DAY,
                     "auto_runs_today": _auto_run_count(_day()),
                     "note": "每日固定午夜窗口执行；若夜间关机/错过，则在长时间未操作（≥%.0fs）且系统低负载时补做一次，每天最多自动 %d 次；手动点击「立即分析」随时执行并显示进度、不占配额" % (
                         FALLBACK_IDLE_NEED_SEC, MAX_AUTO_PER_DAY)},
        "manual_overrides": len(_manual_map(cfg)),
        "last_day": r.get("day", ""),
        "status": r.get("status", ""),
        "applied": r.get("applied", False),
        "summary": r.get("summary", {}),
        "sources": r.get("sources", {}),
        "top_decisions": recs[:12],
        "pending_changes": [
            {"id": d.get("id", ""), "key": d.get("key", ""), "name": d.get("name", ""),
             "path": d.get("path", ""), "action": d.get("action", ""),
             "reason": d.get("reason", ""), "before": bool(d.get("before")),
             "want": bool(d.get("want", False)), "scope": d.get("scope", "")}
            for d in recs[:20]],
        "recommendation_count": len(recs),
        "decision_count": len(r.get("decisions") or []),
        "folders": cached_folders.get("folders", []),
        "folders_day": cached_folders.get("day", ""),
        "folders_total_write_mib": cached_folders.get("total_write_mib", 0.0),
        "ram": cached_folders.get("ram", {}),
    }


# MARK: 扫描到的文件夹列表（可勾选纳入内存盘，纳入后出现在缓存页）

FOLDERS_CACHE = os.environ.get("WB_RAM_SMART_FOLDERS",
                               os.path.join(RAM_HOME, "logs", "smart_folders.json"))
FOLDERS_TTL = 300.0
FOLDERS_LIMIT = 30
_SENSITIVE_FOLDER_TOKENS = ("cookie", "cookies", "session", "keychain", "login data",
                            "login_data", "token", "password", "/local state")
_PROTECTED_ROOTS = ("Library", "Desktop", "Documents", "Downloads", "Library/Keychains")


def _folder_id(path):
    return "f" + hashlib.sha1(os.path.abspath(path).encode("utf-8")).hexdigest()[:10]


def _day_since(now=None):
    now = time.time() if now is None else now
    return time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1))


def _folder_allowed(path):
    """文件夹能否被纳入内存盘：仅用户主目录内、非敏感、非顶层个人目录。"""
    p = os.path.abspath(os.path.expanduser(path or ""))
    if not p or not p.startswith(HOME + os.sep) or p == HOME:
        return False, "仅允许用户主目录内的文件夹"
    low = p.lower()
    if any(tok in low for tok in _SENSITIVE_FOLDER_TOKENS):
        return False, "含登录态/凭据的敏感目录，禁止纳入内存盘"
    for root in _PROTECTED_ROOTS:
        if os.path.normpath(p) == os.path.normpath(os.path.join(HOME, root)):
            return False, "顶层个人/系统目录不纳入内存盘"
    if os.path.realpath(p) in ("/", HOME):
        return False, "系统根目录不纳入内存盘"
    return True, ""


def _physical_mem_mib():
    try:
        pages = int(os.sysconf("SC_PHYS_PAGES"))
        page = int(os.sysconf("SC_PAGE_SIZE"))
        return int(pages * page // 1048576)
    except Exception:
        return 0


def _ram_cap_mib(phys_mib):
    if not phys_mib:
        return 16384
    return max(512, min(16384, (int(phys_mib * 0.4) // 128) * 128))


def _available_mem_mib():
    """系统当前可用内存（free + inactive + speculative），只读 vm_stat。"""
    try:
        out = subprocess.run(["/usr/bin/vm_stat"], capture_output=True, text=True, timeout=3).stdout
    except Exception:
        return 0
    vals = {}
    for line in out.splitlines():
        for key, name in (("Pages free", "free"), ("Pages inactive", "inactive"),
                          ("Pages speculative", "spec")):
            if line.startswith(key + ":"):
                try:
                    vals[name] = int(line.split(":")[1].strip().split()[0].rstrip("."))
                except (ValueError, IndexError):
                    pass
    if not vals:
        return 0
    return (vals.get("free", 0) + vals.get("inactive", 0) + vals.get("spec", 0)) * 4096 // 1048576


def folder_safety(path, size_mib, file_types="", kind_summary="", app=""):
    """加入内存盘前的安全评估：返回 {level: ok|warn|block, reason, cap_mib, avail_mib, phys_mib}。

    目标：提前识别「纳入后可能导致内存耗尽/系统卡死/崩溃」的候选目录并阻止。
    """
    try:
        size = float(size_mib or 0.0)
    except (TypeError, ValueError):
        size = 0.0
    phys = _physical_mem_mib()
    cap = _ram_cap_mib(phys)
    avail = _available_mem_mib()
    reasons = []
    level = "ok"
    if size > cap:
        level = "block"
        reasons.append("目录占用 %.1f MiB 超过内存盘自动扩容上限 %d MiB（物理内存的 40%%），"
                       "纳入后可能耗尽可用内存，导致系统卡顿、内存压力崩溃或强制退出；已阻止加入"
                       % (size, cap))
    elif size > cap * 0.65:
        level = "warn"
        reasons.append("目录占用 %.1f MiB 已接近内存盘上限 %d MiB，建议先清理或确认可用内存充足" % (size, cap))
    if avail and size > max(512.0, avail * 0.5) and level != "block":
        level = "warn"
        reasons.append("系统当前可用内存约 %d MiB，纳入 %.1f MiB 可能造成内存压力/卡顿，建议关闭占用内存的程序后再加入"
                       % (avail, size))
    low_kind = (str(kind_summary or "") + " " + str(file_types or "")).lower()
    if any(tok in low_kind for tok in ("sqlite", ".db", "database", "数据库")):
        if level == "ok":
            level = "warn"
        reasons.append("检测到数据库类文件，可能是应用活跃写入数据；迁移时若应用未退出可能损坏数据或迁移失败，"
                       "建议退出对应应用后再加入")
    return {"level": level, "reason": "；".join(reasons) if reasons else
            "大小与可用内存安全（内存盘上限 %d MiB，可用内存约 %d MiB）" % (cap, avail),
            "cap_mib": cap, "avail_mib": avail, "phys_mib": phys}


def _folder_category(app, path):
    low = (str(app or "") + " " + path).lower()
    if any(k in low for k in ("npm", "pnpm", "cargo", "go-build", "gradle", "deriveddata",
                              "xcode", "pub-cache", "uv", "puppeteer", "cocoapods",
                              "homebrew", ".cache", "dev")):
        return "开发"
    if "/library/caches/" in low or "/library/logs" in low or "cleanup" in low:
        return "系统"
    if "workbuddy" in low or "/library/application support/" in low or "/.workbuddy/" in low:
        return "应用数据"
    return "其它"


# AI 应用数据根目录（按子目录用途细分：会话/日志/缓存/运行时/受保护）
AI_ROOT_NAMES = (".workbuddy", ".claude", ".cursor", ".codex", ".trae")
_AI_PROTECT_NAMES = ("auth", "security", "storage", "local_storage", "localstorage",
                     "config", "settings", "keys", "keychain", "credentials", "cookies")
_AI_SESSION_NAMES = ("projects", "workspace", "file-history", "clipboard-images",
                     "skills", "tasks", "extensions", "conversations", "sessions",
                     "history", "memory", "todos", "workflows", "agents")
_AI_LOG_NAMES = ("logs", "log", "audit-log", "audit", "traces", "trace", "output-logs")
_AI_CACHE_NAMES = ("cache", "caches", "blobs", "artifact-index", "changes-index",
                   "changes-detail", "file-tree-manifests", "connectors-marketplace-sources",
                   "external-packages", "computer-use", "ima-file-viewer", "ai-doc-paper",
                   "tencent-docx", "plugins", "tmp", "temp", "downloads")
_AI_RUNTIME_NAMES = ("binaries", "native-runtimes", "remote", "remote-package", "app",
                     "models", "runtime", "runtimes", "vendor", "node_modules")


def classify_subdir(name, path="", generic=False):
    """按目录名/路径细分 AI 与其他多子目录的内容用途。

    返回 {kind, label, policy, eligible, desc, auto_clean}：
      kind: protect | session | log | cache | runtime | media | db | other
      policy: writeback（用户数据，写回不自动清理）| cache（可再生，可清理）| keep（禁止迁移）
    """
    n = str(name or os.path.basename(str(path or "").rstrip("/"))).strip()
    low = n.lower()
    full = str(path or "").lower()
    if (low in _AI_PROTECT_NAMES or low.endswith((".db", ".sqlite", ".sqlite3"))
            or low.startswith("workbuddy.db") or "/.workbuddy/storage" in full):
        return {"kind": "protect", "label": "凭据/本地数据库", "policy": "keep",
                "eligible": False, "auto_clean": False,
                "desc": "登录态/密钥/本地数据库（不可再生，禁止纳入内存盘）"}
    if (low in _AI_SESSION_NAMES or low.startswith("deleted-sessions")
            or low.startswith("file-history")):
        return {"kind": "session", "label": "会话/工作区数据", "policy": "writeback",
                "eligible": True, "auto_clean": False,
                "desc": "AI 会话/工作区数据（.jsonl/文件历史，用户数据，写回不自动清理）"}
    if low in _AI_LOG_NAMES or any(t in low for t in ("log", "audit", "trace")):
        if not low.startswith(("catalog", "dialog", "changelog")):
            return {"kind": "log", "label": "运行日志", "policy": "cache",
                    "eligible": True, "auto_clean": True,
                    "desc": "AI 运行日志/审计追踪（.log/.jsonl，可再生，可清理）"}
    if low in _AI_CACHE_NAMES or any(t in low for t in ("cache", "index", "blob",
                                                         "package", "plugins")):
        return {"kind": "cache", "label": "缓存/索引/运行时", "policy": "cache",
                "eligible": True, "auto_clean": True,
                "desc": "AI 缓存/索引/插件/下载包（可再生，可清理）"}
    if low in _AI_RUNTIME_NAMES or any(t in low for t in ("binaries", "runtime", "models")):
        return {"kind": "runtime", "label": "运行时/模型二进制", "policy": "writeback",
                "eligible": True, "auto_clean": False,
                "desc": "AI 运行时/模型/二进制（读多写少，可重新下载，不建议自动纳入内存盘）"}
    if generic:
        return _generic_subdir_kind(n, path)
    return {"kind": "other", "label": n, "policy": "cache", "eligible": True,
            "auto_clean": False, "desc": ""}


_GENERIC_KIND_RULES = (
    ("protect", ("auth", "security", "keychain", "credential", "cookie", "secret", "token",
                 "config", "settings", "key")),
    ("db", ("db", "database", "sqlite", "data")),
    ("session", ("session", "sessions", "conversation", "conversations", "chat", "chats",
                 "history", "workspace", "project", "projects", "todo", "todos", "memory")),
    ("log", ("log", "logs", "audit", "trace", "traces")),
    ("cache", ("cache", "caches", "tmp", "temp", "blob", "blobs", "index", "indexes",
               "build", "dist", "target", "node_modules", "downloads", "plugins")),
    ("runtime", ("bin", "binaries", "runtime", "runtimes", "models", "model", "app",
                 "vendor", "lib")),
    ("media", ("image", "images", "img", "photo", "photos", "video", "videos", "media",
               "audio", "music", "thumbnail", "thumbnails", "attachment", "attachments")),
    ("backup", ("backup", "backups", "archive", "archives", "trash", "deleted")),
)


def _generic_subdir_kind(name, path=""):
    low = str(name or "").strip().lower()
    for kind, toks in _GENERIC_KIND_RULES:
        if low in toks or any(low == t or low.startswith(t + "_") or low.startswith(t + "-")
                              or low.endswith("_" + t) or low.endswith("-" + t)
                              for t in toks):
            if kind == "protect":
                return {"kind": "protect", "label": "凭据/配置/数据库", "policy": "keep",
                        "eligible": False, "auto_clean": False,
                        "desc": "凭据/配置/数据库类子目录（不可再生，禁止纳入内存盘）"}
            if kind == "db":
                return {"kind": "db", "label": "数据库/持久数据", "policy": "writeback",
                        "eligible": False, "auto_clean": False,
                        "desc": "数据库/持久数据（强一致落盘，不建议纳入内存盘）"}
            if kind == "session":
                return {"kind": "session", "label": "会话/项目数据", "policy": "writeback",
                        "eligible": True, "auto_clean": False,
                        "desc": "会话/项目数据（用户数据，建议写回不自动清理）"}
            if kind == "log":
                return {"kind": "log", "label": "运行日志", "policy": "cache",
                        "eligible": True, "auto_clean": True,
                        "desc": "运行日志（追加写入，可再生，可清理）"}
            if kind == "cache":
                return {"kind": "cache", "label": "缓存/临时/构建产物", "policy": "cache",
                        "eligible": True, "auto_clean": True,
                        "desc": "缓存/临时/构建产物（可再生，可清理）"}
            if kind == "runtime":
                return {"kind": "runtime", "label": "运行时/二进制/模型", "policy": "writeback",
                        "eligible": True, "auto_clean": False,
                        "desc": "运行时/二进制/模型（读多写少，不建议自动纳入内存盘）"}
            if kind == "media":
                return {"kind": "media", "label": "媒体文件", "policy": "writeback",
                        "eligible": False, "auto_clean": False,
                        "desc": "图片/音视频媒体（用户数据、读多写少，建议留物理盘）"}
            return {"kind": "backup", "label": "备份/归档", "policy": "writeback",
                    "eligible": True, "auto_clean": False,
                    "desc": "备份/归档数据（读多写少，按需手动处理）"}
    return _sample_subdir_kind(name, path)


def _sample_subdir_kind(name, path="", limit=80):
    """名称未命中时抽样子目录一级文件扩展名，识别会话/日志/媒体/数据库/编译缓存。"""
    exts = {}
    cnt = 0
    try:
        with os.scandir(path) as it:
            for e in it:
                if cnt >= limit:
                    break
                if e.name.startswith("."):
                    continue
                try:
                    if e.is_dir(follow_symlinks=False) or e.is_symlink():
                        continue
                    ext = os.path.splitext(e.name)[1].lower() or "(none)"
                except OSError:
                    continue
                cnt += 1
                exts[ext] = exts.get(ext, 0) + 1
    except OSError:
        return {"kind": "other", "label": name, "policy": "cache", "eligible": False,
                "auto_clean": False, "desc": ""}
    if not cnt:
        return {"kind": "other", "label": name, "policy": "cache", "eligible": False,
                "auto_clean": False, "desc": ""}
    def frac(keys):
        return sum(exts.get(k, 0) for k in keys) / float(cnt)
    if frac((".jsonl", ".json")) >= 0.5:
        return {"kind": "session", "label": "记录/会话数据（.jsonl）", "policy": "writeback",
                "eligible": True, "auto_clean": False,
                "desc": "以 .jsonl/.json 记录为主（会话/日志数据，按内容确认前不自动清理）"}
    if frac((".log", ".txt", ".trace", ".out")) >= 0.6:
        return {"kind": "log", "label": "运行日志", "policy": "cache",
                "eligible": True, "auto_clean": True,
                "desc": "以日志文本为主（可再生，可清理）"}
    if frac((".db", ".sqlite", ".sqlite3")) >= 0.2:
        return {"kind": "db", "label": "数据库文件", "policy": "writeback",
                "eligible": False, "auto_clean": False,
                "desc": "含 SQLite/数据库文件（强一致落盘，不建议纳入内存盘）"}
    if frac((".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic", ".mp4", ".mov", ".mp3")) >= 0.6:
        return {"kind": "media", "label": "媒体文件", "policy": "writeback",
                "eligible": False, "auto_clean": False,
                "desc": "图片/音视频媒体（用户数据、读多写少，建议留物理盘）"}
    if frac((".o", ".obj", ".a", ".so", ".dylib", ".class", ".jar", ".pyc", ".wasm",
             ".bin", ".dmg", ".zip", ".tar", ".gz")) >= 0.5:
        return {"kind": "runtime", "label": "二进制/归档产物", "policy": "writeback",
                "eligible": True, "auto_clean": False,
                "desc": "二进制/归档产物（读多写少，不建议自动纳入内存盘）"}
    return {"kind": "other", "label": name, "policy": "cache", "eligible": False,
            "auto_clean": False, "desc": ""}


def subview(path, limit=8):
    """按一级子目录用途细分（只读、最多 8 项；大目录只抽样文件名不统计全量大小）。"""
    out = []
    try:
        with os.scandir(path) as it:
            entries = sorted(e.name for e in it if not e.name.startswith("."))
    except OSError:
        return out
    for nm in entries:
        if len(out) >= limit:
            break
        p = os.path.join(path, nm)
        try:
            if not os.path.isdir(p) or os.path.islink(p):
                continue
        except OSError:
            continue
        info = classify_subdir(nm, p, generic=True)
        if info.get("kind") in (None, "", "other"):
            continue
        out.append({"name": nm, "kind": info["kind"], "label": info.get("label", ""),
                    "policy": info.get("policy", "cache"),
                    "desc": info.get("desc", ""),
                    "auto_clean": bool(info.get("auto_clean"))})
    return out


def _read_folders_cache():
    try:
        with open(FOLDERS_CACHE, encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict) or not isinstance(d.get("folders"), list):
            return {}
        return d
    except (OSError, ValueError):
        return {}


def _write_folders_cache(d):
    try:
        os.makedirs(os.path.dirname(FOLDERS_CACHE), exist_ok=True)
        tmp = FOLDERS_CACHE + ".tmp.%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
            f.flush()
        os.replace(tmp, FOLDERS_CACHE)
    except OSError:
        pass


def _candidate_folder_dirs(hot):
    """候选文件夹：热点扫描到的缓存目录 + 常见写入目录（只读存在性检查）。"""
    cand = {}
    for a in (hot.get("apps") or []):
        for d in (a.get("cache_dirs") or []):
            p = os.path.abspath(os.path.expanduser(d.get("path") or ""))
            if p and os.path.isdir(p):
                cand.setdefault(p, {"app": a.get("app") or "User"})
    for app, rel in (("WorkBuddy", "~/.workbuddy"), ("AI", "~/.claude"),
                     ("AI", "~/.cursor"), ("AI", "~/.codex"), ("AI", "~/.trae")):
        root = os.path.abspath(os.path.expanduser(rel))
        if not os.path.isdir(root) or os.path.islink(root):
            continue
        try:
            names = sorted(os.listdir(root))
        except OSError:
            continue
        for nm in names:
            if nm.startswith("."):
                continue
            p = os.path.join(root, nm)
            if not os.path.isdir(p):
                continue
            cand.setdefault(p, {"app": app})
    logs = os.path.join(HOME, "Library", "Logs")
    try:
        for name in sorted(os.listdir(logs))[:40]:
            p = os.path.join(logs, name)
            if os.path.isdir(p) and not os.path.islink(p):
                cand.setdefault(p, {"app": "User"})
    except OSError:
        pass
    caches = os.path.join(HOME, "Library", "Caches")
    try:
        items = []
        for name in os.listdir(caches):
            if name.startswith("com.apple."):
                continue
            p = os.path.join(caches, name)
            if not os.path.isdir(p) or os.path.islink(p):
                continue
            try:
                items.append((os.stat(p).st_mtime, p))
            except OSError:
                continue
        items.sort(reverse=True)
        for _, p in items[:25]:
            cand.setdefault(p, {"app": "User"})
    except OSError:
        pass
    apps = _load("wb_sf_apps", ".ram_apps.py")
    if apps:
        for t in apps.TARGETS:
            p = os.path.abspath(t["src"])
            if p.startswith(HOME + os.sep) and (os.path.isdir(p) or os.path.islink(p)):
                cand.setdefault(p, {"app": t.get("app") or "User"})
    S = _settings_mod()
    cfg = S.load() if S else {}
    uf = cfg.get("user_folders") if isinstance(cfg.get("user_folders"), dict) else {}
    for meta in uf.values():
        if isinstance(meta, dict) and meta.get("path"):
            p = os.path.abspath(os.path.expanduser(meta["path"]))
            cand.setdefault(p, {"app": meta.get("app") or "User"})
    cf = cfg.get("custom_folders") if isinstance(cfg.get("custom_folders"), dict) else {}
    for meta in cf.values():
        if isinstance(meta, dict) and meta.get("path"):
            p = os.path.abspath(os.path.expanduser(meta["path"]))
            if os.path.isdir(p) or os.path.islink(p):
                cand.setdefault(p, {"app": meta.get("app") or "User"})
    return cand, cfg, uf, cf


def _folder_state(fid, path, app, cfg, uf, apps):
    """实时计算：是否已纳管/已链接/已登记启用/待生效。"""
    apps = apps or _load("wb_sf_apps_state", ".ram_apps.py")
    t = None
    rp = os.path.realpath(path) if (os.path.exists(path) or os.path.islink(path)) else path
    if apps:
        for x in apps.TARGETS:
            if os.path.realpath(x["src"]) == rp or os.path.abspath(x["src"]) == os.path.abspath(path):
                t = x
                break
    uf_entry = None
    for k, m in (uf or {}).items():
        if isinstance(m, dict) and os.path.abspath(os.path.expanduser(m.get("path", ""))) == os.path.abspath(path):
            uf_entry = (k, m)
            break
    pend = cfg.get("pending_links") if isinstance(cfg.get("pending_links"), dict) else {}
    link_key = ""
    if uf_entry:
        link_key = "user_auto_" + uf_entry[0]
    elif t:
        link_key = t["key"]
    linked = False
    try:
        if apps and t is not None:
            linked = bool(apps.linked(t["src"], t["ram"]))
        if not linked and os.path.islink(path):
            rp2 = os.path.realpath(path)
            if "ChromeRAMCache" in rp2 or rp2.startswith(os.path.realpath(
                    os.environ.get("WB_RAM_MNT", "/Volumes/ChromeRAMCache")) + os.sep):
                linked = True
    except Exception:
        linked = False
    pending = pend.get(link_key) if link_key in pend else None
    if uf_entry:
        enabled = bool(uf_entry[1].get("enabled")) and (pending is not False)
    elif t is not None:
        enabled = bool(pending) if pending is not None else linked
    else:
        enabled = False
    return {"managed": bool(t is not None), "linked": bool(linked),
            "enabled": bool(enabled), "pending": pending is not None,
            "pending_want": bool(pending) if pending is not None else False,
            "link_key": link_key, "user_id": uf_entry[0] if uf_entry else ""}


def _build_folders(cand, cfg, uf, apps, now=None, ram=None, custom=None):
    ui = _load("wb_sf_ui2", ".ram_ui_data.py")
    now = time.time() if now is None else now
    since = _day_since(now)
    ram_free = float((ram or {}).get("free_mib") or 0.0)
    ram_mounted = bool((ram or {}).get("mounted"))
    if not isinstance(custom, dict):
        custom = cfg.get("custom_folders") if isinstance(cfg.get("custom_folders"), dict) else {}
    custom_paths = {}
    for k, m in (custom or {}).items():
        if isinstance(m, dict) and m.get("path"):
            custom_paths[os.path.abspath(os.path.expanduser(m["path"]))] = str(k)
    paths = [p for p in cand.keys() if p.startswith(HOME + os.sep) and p != HOME]
    # 自定义目录优先参与扫描与截断，确保添加后始终出现在列表中
    cpaths = [p for p in custom_paths if p in cand]
    paths = cpaths + [p for p in paths if p not in custom_paths]
    paths = paths[:max(100, len(cpaths) + 100)]
    stats = ui._cached_stats(paths, since) if ui else {}
    out = []
    for p in paths:
        if not os.path.isdir(p) and not os.path.islink(p):
            continue
        rp = os.path.realpath(p)
        is_custom = p in custom_paths
        if any(tok in p for tok in ("/Google/Chrome/", "/Containers/com.tencent.")) and not is_custom:
            # Chrome 与社交由缓存页「身份与空间」逐子目录管理，此处不重复列项
            continue
        app = (cand.get(p) or {}).get("app") or "User"
        name = os.path.basename(p) or p
        size_mib, today_mib = stats.get(p, (0.0, 0.0))
        if size_mib <= 0 and today_mib <= 0:
            size_mib, today_mib = stats.get(rp, (0.0, 0.0))
        st = _folder_state(custom_paths.get(p) or _folder_id(p), p, app, cfg, uf, apps)
        allowed, deny = _folder_allowed(p)
        fc, top_ext, top_kind = (0, "", "")
        desc = ""
        if ui:
            fc, top_ext, top_kind = ui._sub_scan(p)
            desc = ui._sub_description(name, p[len(HOME):])
        rel_path = p[len(HOME):]
        low_path = p.lower()
        in_cache_log = low_path.startswith(os.path.join(HOME, "Library", "Caches").lower() + os.sep) \
            or low_path.startswith(os.path.join(HOME, "Library", "Logs").lower() + os.sep)
        is_wb_projects = low_path.endswith("/.workbuddy/projects")
        is_wb_logs = low_path.endswith("/.workbuddy/logs")
        ai_root = next((d for d in AI_ROOT_NAMES
                        if low_path.startswith(os.path.join(HOME, d).lower() + os.sep)), "")
        purpose = classify_subdir(name, p) if ai_root else {}
        # 内容简析：已知目录给准确说明，其余按扫描类型
        if is_wb_projects:
            desc = "WorkBuddy 项目会话记录（.jsonl 对话历史，用户数据）"
        elif is_wb_logs:
            desc = "WorkBuddy 运行日志与写入追踪（.jsonl/.log，可再生）"
        elif in_cache_log and ("cache" not in (desc or "").lower()):
            desc = "系统缓存/日志目录：" + (desc or name)
        kb_info = {}
        try:
            kb = _load("wb_sf_kb", ".ram_dir_kb.py")
            if kb:
                kb_info = kb.explain_with_online(
                    p, name, top_ext, top_kind,
                    forced=bool((cfg or {}).get("kb_online"))) or {}
                if kb_info.get("source") in ("builtin", "builtin-name") and kb_info.get("purpose"):
                    desc = kb_info["purpose"]
        except Exception:
            kb_info = {}
        if ai_root and purpose.get("desc"):
            desc = purpose["desc"]
        subdiv = []
        subdiv_summary = ""
        if not ai_root and ui and size_mib >= 8.0:
            try:
                subdiv = subview(p)
            except Exception:
                subdiv = []
            # 至少 2 类不同用途子目录才算“内容混合”，给出细分建议
            if len({x.get("kind") for x in subdiv}) >= 2:
                subdiv_summary = "；".join("%s（%s）" % (x["name"], x["label"])
                                          for x in subdiv)
            else:
                subdiv = []
        if ui and not is_wb_projects and not is_wb_logs:
            eligible, why = ui._sub_eligibility(name, rel_path, fc, top_kind)
        else:
            eligible, why = True, "可再生日志/缓存，适合纳入内存盘"
        if is_wb_projects:
            eligible, why = True, "用户会话数据：纳入内存盘可减少真实盘写入，默认仅写回、不自动清理"
        elif in_cache_log and not (ui and ui._sub_eligibility(name, rel_path, fc, top_kind)[0]):
            eligible, why = True, "位于系统缓存/日志目录，可再生，可纳入内存盘"
        if not allowed:
            eligible, why = False, deny
        policy = "writeback" if (is_wb_projects or "application support" in low_path
                                 or low_path.endswith("/.workbuddy/projects")) else "cache"
        if is_wb_projects:
            policy = "writeback"
        if ai_root:
            pk = purpose.get("kind", "other")
            if pk == "protect":
                allowed, deny = False, purpose["desc"]
            if pk == "session":
                eligible, why = True, "AI 会话/工作区数据（用户数据）：建议写回模式，禁止自动清理"
                policy = "writeback"
            elif pk in ("log", "cache"):
                eligible, why = True, purpose["desc"] + "（可再生，可纳入缓存并按需清理）"
                if not is_wb_projects:
                    policy = "cache"
            elif pk == "runtime":
                eligible, why = True, "读多写少（运行时/模型/二进制）：不建议自动纳入内存盘，可手动勾选并写回"
                policy = "writeback"
            elif pk == "protect":
                eligible, why = False, purpose["desc"]
        if not allowed:
            eligible, why = False, deny
        is_ram_write = st["linked"]
        disk_write = 0.0 if is_ram_write else round(float(today_mib), 2)
        ram_write = round(float(today_mib), 2) if is_ram_write else 0.0
        category = _folder_category(app, p)
        title = name
        if is_wb_projects:
            title = "WorkBuddy 会话数据（用户数据）"
        elif is_wb_logs:
            title = "WorkBuddy 日志"
        elif ai_root and purpose.get("kind") not in (None, "", "other"):
            title = "%s · %s（%s）" % (app, purpose["label"], name)
        elif app not in ("User", "Dev"):
            title = app + " · " + name
        analysis = "%s；扫描 %d 个文件（%s）；%s；占用 %.2f MiB" % (
            desc or "目录内容未识别", fc, top_ext or "无普通文件", top_kind or "未知类型", size_mib)
        if is_ram_write:
            analysis += "；已落内存盘（当日内存盘写 %.2f MiB）" % ram_write
        elif disk_write > 0:
            analysis += "；当日真实磁盘写 %.2f MiB" % disk_write
        selectable = bool(allowed and (is_custom or eligible or st["managed"] or st["linked"] or st["enabled"]))
        if not selectable:
            continue
        if not (is_custom or st["managed"] or st["linked"] or st["enabled"]
                or disk_write >= 0.2 or size_mib >= 0.5):
            continue
        safety = folder_safety(p, size_mib, top_ext, top_kind, app)
        recommended = bool(eligible and allowed and not is_wb_projects
                           and not (ai_root and purpose.get("kind") in ("session", "runtime", "protect"))
                           and (disk_write >= 8.0 or size_mib >= 32.0)
                           and safety["level"] != "block")
        if safety["level"] == "block":
            suggestion = "涉及内存安全风险，已阻止加入：" + safety["reason"]
        elif recommended:
            suggestion = ("建议加入：当日真实盘写入 %.1f MiB / 占用 %.1f MiB（阈值 ≥8 MiB 写入或 ≥32 MiB 占用）%s"
                          % (disk_write, size_mib,
                             "；安全提示：" + safety["reason"] if safety["level"] == "warn" else ""))
        elif ai_root and purpose.get("kind") == "session":
            suggestion = "用户数据：可手动勾选纳入（写回模式，退出/关机时回写，不自动清理）；自动分析不主动迁移"
        elif ai_root and purpose.get("kind") == "runtime":
            suggestion = "读多写少（运行时/模型/二进制）：不建议自动纳入，确需可手动勾选并配合写回"
        elif ai_root and purpose.get("kind") == "protect":
            suggestion = "受保护：" + (purpose.get("desc") or "凭据/数据库禁止纳入")
        elif not eligible:
            suggestion = "不建议自动纳入：%s（仍可由用户确认后手动加入）" % why
        else:
            suggestion = "暂不推荐：当日写入 %.1f MiB、占用 %.1f MiB 未达推荐阈值" % (disk_write, size_mib)
        kb_note = ""
        if kb_info.get("source") in ("builtin", "builtin-name", "online"):
            kb_note = "\n知识库说明（%s）：%s" % (
                {"builtin": "内置规则", "builtin-name": "名称推断", "online": "联网检索"}.get(
                    kb_info.get("source"), kb_info.get("source")),
                kb_info.get("recommendation") or kb_info.get("purpose") or "")
        tooltip = ("%s\n目录：%s\n内容说明：%s\n扫描：%d 个文件，%s（%s）\n%s建议：%s\n%s%s%s"
                   % (title, p.replace(HOME, "~"), desc or "目录内容未识别", fc,
                      top_ext or "未扫描到普通文件", top_kind or "未知类型",
                      ("子目录细分：%s\n" % subdiv_summary) if subdiv_summary else "",
                      suggestion,
                      "来源：用户自定义添加（仅登记到候选列表，勾选并点「加入缓存」后才迁移）\n" if is_custom else "",
                      "安全评估：" + safety["reason"] + "\n" if safety["level"] != "ok" else "",
                      kb_note))
        # 当前可用内存盘是否装不下（未链接时）：与 apps.capacity_fits_bytes 同一口径
        capacity_short = False
        if ram_mounted and not is_ram_write and ram_free > 0:
            if apps is not None and hasattr(apps, "capacity_fits_bytes"):
                capacity_short = not apps.capacity_fits_bytes(
                    int(float(size_mib) * 1048576), int(ram_free * 1048576))
            else:
                capacity_short = float(size_mib) > ram_free * 0.6
        out.append({
            "id": _folder_id(p), "name": name, "title": title, "path": p,
            "path_display": p.replace(HOME, "~"), "app": app, "category": category,
            "size_mib": round(float(size_mib), 2),
            "disk_write_mib": disk_write, "ram_write_mib": ram_write,
            "file_count": int(fc), "file_types": top_ext, "kind_summary": top_kind,
            "description": desc, "analysis": analysis,
            "ram_eligible": bool(eligible), "eligibility_reason": why,
            "allowed": bool(allowed), "deny_reason": deny,
            "managed": st["managed"], "linked": st["linked"], "enabled": st["enabled"],
            "pending": st["pending"], "pending_want": st["pending_want"],
            "capacity_short": capacity_short,
            "link_key": st["link_key"], "user_id": st["user_id"],
            "policy": policy, "selectable": selectable,
            "recommended": recommended,
            "safe": safety["level"] != "block",
            "safety_level": safety["level"], "safety_reason": safety["reason"],
            "suggest_reason": suggestion, "tooltip": tooltip,
            "kb_source": kb_info.get("source", "none"),
            "kb_confidence": kb_info.get("confidence", "low"),
            "kb_purpose": kb_info.get("purpose", ""),
            "kb_recommendation": kb_info.get("recommendation", ""),
            "custom": bool(is_custom),
            "purpose_kind": (purpose.get("kind", "") if ai_root else ""),
            "purpose_label": (purpose.get("label", "") if ai_root else ""),
            "subdiv": subdiv,
            "subdiv_summary": subdiv_summary,
        })
    out.sort(key=lambda x: (0 if x.get("custom") else 1,
                            -float(x["disk_write_mib"]), -float(x["size_mib"]), x["path"]))
    custom_n = sum(1 for x in out if x.get("custom"))
    return out[:max(FOLDERS_LIMIT, custom_n)]


def _scan_folders(force=False):
    now = time.time()
    day = _day(now)
    if not force:
        c = _read_folders_cache()
        if c.get("day") == day and now - float(c.get("ts", 0) or 0) <= FOLDERS_TTL:
            return c
    hot = _hotspot()
    apps = _load("wb_sf_apps2", ".ram_apps.py")
    try:
        ram = apps.ram_disk_info() if apps and hasattr(apps, "ram_disk_info") else {}
    except Exception:
        ram = {}
    cand, cfg, uf, cf = _candidate_folder_dirs(hot)
    folders = _build_folders(cand, cfg, uf, apps, now, ram=ram, custom=cf)
    out = {"ok": True, "day": day, "ts": now, "folders": folders, "count": len(folders),
           "total_write_mib": round(sum(f["disk_write_mib"] for f in folders), 2),
           "ram": ram,
           "source": "hotspot+dirs",
           "note": "只读扫描；当日写盘为 mtime 下界估计；勾选纳入后写入缓存页动态项目，容量不足自动申请扩容"}
    _write_folders_cache(out)
    return out


def scan_folders(force=False):
    """返回扫描到的可纳管文件夹列表（只读，300s 缓存；force 重扫）。"""
    try:
        d = _scan_folders(force=force)
    except Exception as e:
        return {"ok": False, "error": str(e), "folders": [], "count": 0}
    d["ok"] = True
    return d


def _mounted():
    apps = _load("wb_sf_apps_m", ".ram_apps.py")
    try:
        return bool(apps and apps.ram_mounted())
    except Exception:
        return False


def folder_action(fid, enabled):
    """勾选/取消纳入内存盘：登记动态项目 → 立即迁移（运行中/未挂载则保存待生效）→ 缓存页出现项目。"""
    enabled = bool(enabled)
    S = _settings_mod()
    if not S:
        return {"ok": False, "error": "配置中心不可用"}
    cfg = S.load()
    uf = cfg.get("user_folders") if isinstance(cfg.get("user_folders"), dict) else {}
    scan = _scan_folders(force=False)
    item = next((f for f in (scan.get("folders") or []) if f["id"] == fid), None)
    if item is None:
        for k, m in uf.items():
            if k == fid and isinstance(m, dict):
                p = os.path.abspath(os.path.expanduser(m.get("path", "")))
                item = {"id": k, "path": p, "name": m.get("name") or os.path.basename(p),
                        "title": m.get("title") or os.path.basename(p),
                        "category": m.get("category") or "应用数据",
                        "app": m.get("app") or "User", "managed": True,
                        "link_key": "user_auto_" + k, "user_id": k}
                break
    if item is None:
        cf_map = cfg.get("custom_folders") if isinstance(cfg.get("custom_folders"), dict) else {}
        m = cf_map.get(fid)
        if isinstance(m, dict) and m.get("path"):
            p = os.path.abspath(os.path.expanduser(m["path"]))
            item = {"id": fid, "path": p, "name": m.get("name") or os.path.basename(p),
                    "title": m.get("title") or m.get("name") or os.path.basename(p),
                    "category": m.get("category") or "应用数据",
                    "app": m.get("app") or "User", "managed": False,
                    "link_key": "user_auto_" + fid, "user_id": "", "custom": True}
    if item is None:
        # 缓存可能过期（刚添加自定义目录/刚发生迁移）：强制重扫一次
        scan = _scan_folders(force=True)
        item = next((f for f in (scan.get("folders") or []) if f["id"] == fid), None)
    if item is None:
        return {"ok": False, "error": "未找到该文件夹，请先重新扫描"}
    path = os.path.abspath(os.path.expanduser(item["path"]))
    allowed, deny = _folder_allowed(path)
    if not allowed:
        return {"ok": False, "error": deny}
    if not os.path.isdir(path) and not os.path.islink(path):
        return {"ok": False, "error": "目录不存在"}
    safety = folder_safety(path, item.get("size_mib"), item.get("file_types", ""),
                           item.get("kind_summary", ""), item.get("app", ""))
    if enabled and safety["level"] == "block":
        return {"ok": False, "error": "安全校验未通过：" + safety["reason"]}

    def _result(ok, extra=None):
        res = {"ok": ok, "id": fid, "enabled": enabled}
        if extra:
            res.update(extra)
        try:
            sc = _scan_folders(force=True)
            res["folders"] = sc.get("folders", [])
            res["ram"] = sc.get("ram", {})
        except Exception:
            res["folders"] = []
        return res

    is_user = bool(item.get("user_id")) or (not item.get("managed"))
    # 内置/发现目标（非用户登记）走既有 link_action，保留父目录嵌套校验
    if not is_user:
        ui = _load("wb_sf_ui_link", ".ram_ui_data.py")
        if not ui:
            return {"ok": False, "error": "UI 引擎不可用"}
        r = ui.link_action("link" if enabled else "unlink", item.get("link_key") or "")
        if not r.get("ok"):
            return {"ok": False, "error": r.get("error", "操作失败")}
        msg = r.get("message") or ("已纳入内存盘" if enabled else "已留在物理盘")
        return _result(True, {"deferred": bool(r.get("deferred")), "message": msg})

    # 用户登记文件夹
    if enabled:
        r = S.set_user_folder(fid, {"path": path, "name": item.get("name"),
                                    "title": item.get("title") or item.get("name"),
                                    "category": item.get("category"),
                                    "policy": item.get("policy") or "writeback",
                                    "app": item.get("app") or "User"}, True)
        if not r.get("ok"):
            return r
        apps = _load("wb_sf_apps_f", ".ram_apps.py")
        t = next((x for x in (apps.TARGETS if apps else [])
                  if x["key"] == "user_auto_" + fid), None)
        if t is None:
            return {"ok": False, "error": "注册纳管目标失败"}
        if apps.app_running(t["app"]) or not _mounted():
            S.set_pending_link(t["key"], True)
            if not _mounted():
                try:
                    apps.trigger_ram_ensure()
                except Exception:
                    pass
            msg = ("已保存设置并加入缓存页，%s 退出后自动纳入" % t["app"]) \
                if apps.app_running(t["app"]) else "已保存设置并加入缓存页，内存盘就绪后自动纳入"
            return _result(True, {"deferred": True, "linked": False, "message": msg})
        # 容量不足：保留勾选 + 申请扩容（不再报错回弹）
        try:
            short, need_mib, avail_mib = apps.capacity_short(t)
        except Exception:
            short, need_mib, avail_mib = False, 0.0, 0.0
        if short:
            S.set_pending_link(t["key"], True)
            floor, over, cap = 0, False, 0
            try:
                req = apps.request_capacity(extra_target=t)
                apps.trigger_ram_ensure()
                floor = int(req.get("floor_mib") or 0)
                over = bool(req.get("over_cap"))
                cap = int(req.get("cap_mib") or 0)
            except Exception:
                pass
            chrome_note = "（自动扩容，不需等待 Chrome 或其它程序退出）"
            if over:
                msg = ("已勾选并加入缓存页（待生效）：需 %.1f MiB，可用 %.1f MiB，超过自动扩容上限 %d MiB；"
                       "请减少同时纳入的目录或在设置页调大容量档位" % (need_mib, avail_mib, cap))
            else:
                msg = ("已勾选并加入缓存页：需 %.1f MiB，内存盘可用 %.1f MiB，%s扩容完成后自动纳入%s"
                       % (need_mib, avail_mib, ("已申请扩到 %d MiB，" % floor) if floor else "", chrome_note))
            return _result(True, {"deferred": True, "linked": False, "floor_mib": floor, "message": msg})
        try:
            p = subprocess.run([sys.executable, "-I", "-B",
                                os.path.join(HERE, ".ram_apps.py"), "--migrate", "--only", t["name"]],
                               capture_output=True, text=True, timeout=180)
        except subprocess.TimeoutExpired:
            S.set_pending_link(t["key"], True)
            return _result(True, {"deferred": True, "message": "迁移超时，已保存设置待守护重试"})
        out = ((p.stdout or "") + "\n" + (p.stderr or "")).strip()
        if p.returncode == 0 and "MIGRATED" in (p.stdout or ""):
            S.clear_pending_link(t["key"])
            try:
                apps.release_capacity()
            except Exception:
                pass
            return _result(True, {"deferred": False, "linked": True,
                                  "message": "已纳入内存盘并加入缓存页"})
        last = next((ln for ln in reversed(out.splitlines()) if ln.strip()), "迁移未完成")
        if "SKIP capacity" in out or "SKIP running" in out or "内存盘未挂载" in out or "另一实例" in out:
            S.set_pending_link(t["key"], True)
            floor = 0
            if "SKIP capacity" in out:
                try:
                    floor = int(apps.request_capacity(extra_target=t).get("floor_mib") or 0)
                    apps.trigger_ram_ensure()
                except Exception:
                    floor = 0
            return _result(True, {"deferred": True, "linked": False, "floor_mib": floor,
                                  "message": "已保存设置并加入缓存页，%s后自动纳入（%s）"
                                             % (("已申请扩到 %d MiB，" % floor) if floor else "",
                                                last[:120])})
        # 运行态失败（符号链接冲突/备份冲突/应用占用/移动失败）：保留用户登记与待生效设置，不回滚不加假项目，
        # 由守护按退避自动重试，避免“勾选了过一会又没了”
        S.set_pending_link(t["key"], True)
        return _result(True, {"deferred": True, "linked": False,
                              "message": "已保存设置并加入缓存页，立即迁移未完成：%s（稍后自动重试）" % last[:120]})

    # 取消纳入
    apps = _load("wb_sf_apps_u", ".ram_apps.py")
    t = next((x for x in (apps.TARGETS if apps else [])
              if x["key"] == "user_auto_" + fid), None)
    if t is not None and apps.app_running(t["app"]):
        S.set_pending_link(t["key"], False)
        S.set_user_folder(fid, {"path": path, "name": item.get("name"),
                                "title": item.get("title") or item.get("name"),
                                "category": item.get("category"),
                                "app": item.get("app") or "User"}, False)
        return _result(True, {"deferred": True, "linked": t and apps.linked(t["src"], t["ram"]),
                              "message": "已保存设置，%s 退出后断开并还原" % t["app"]})
    if t is not None and apps and apps.linked(t["src"], t["ram"]):
        try:
            p = subprocess.run([sys.executable, "-I", "-B",
                                os.path.join(HERE, ".ram_apps.py"), "--rollback", "--only", t["name"]],
                               capture_output=True, text=True, timeout=180)
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "还原超时"}
        if p.returncode != 0 or "RESTORED" not in (p.stdout or ""):
            out = ((p.stdout or "") + "\n" + (p.stderr or "")).strip()
            last = next((ln for ln in reversed(out.splitlines()) if ln.strip()), "还原失败")
            return {"ok": False, "error": last[:160]}
    S.remove_user_folder(fid)
    try:
        apps.release_capacity()
    except Exception:
        pass
    is_custom_item = bool(item.get("custom")) or fid in (
        cfg.get("custom_folders") if isinstance(cfg.get("custom_folders"), dict) else {})
    msg = ("已移出缓存并还原到物理盘（自定义目录保留在候选列表，可再次加入或点「移除自定义」）"
           if is_custom_item else "已移出内存盘并从缓存页移除")
    return _result(True, {"deferred": False, "linked": False, "message": msg})


def add_custom_folder(path):
    """自定义添加目录到候选列表：仅登记（不改动真实目录/不迁移）。

    与扫描项同等安全评估与悬浮说明；添加后需勾选并点「加入缓存」才会纳入内存盘。
    """
    S = _settings_mod()
    if not S:
        return {"ok": False, "error": "配置中心不可用"}
    raw = str(path or "").strip().strip('"').strip("'")
    if not raw:
        return {"ok": False, "error": "未选择目录"}
    raw = os.path.expanduser(raw)
    if not os.path.isabs(raw):
        return {"ok": False, "error": "请输入绝对路径或以 ~ 开头的路径"}
    p = os.path.abspath(raw)
    if not (os.path.isdir(p) or os.path.islink(p)):
        return {"ok": False, "error": "目录不存在：%s" % p}
    if os.path.islink(p):
        rp = os.path.realpath(p)
        mnt = os.path.abspath(os.environ.get("WB_RAM_MNT", "/Volumes/ChromeRAMCache"))
        try:
            mnt_rp = os.path.realpath(mnt)
        except OSError:
            mnt_rp = mnt
        if "ChromeRAMCache" in rp or rp == mnt or rp.startswith(mnt + os.sep) \
                or rp == mnt_rp or rp.startswith(mnt_rp + os.sep):
            return {"ok": False, "error": "该目录已在内存盘中，无需重复添加"}
        p = rp
    allowed, deny = _folder_allowed(p)
    if not allowed:
        return {"ok": False, "error": deny}
    fid = _folder_id(p)
    cfg = S.load()
    cf = cfg.get("custom_folders") if isinstance(cfg.get("custom_folders"), dict) else {}
    uf_map = cfg.get("user_folders") if isinstance(cfg.get("user_folders"), dict) else {}
    for k, m in uf_map.items():
        if isinstance(m, dict) and os.path.abspath(os.path.expanduser(m.get("path") or "")) == p:
            return {"ok": True, "id": str(k), "already": True, "custom": k == fid or fid in cf,
                    "message": "该目录已在缓存列表中：%s" % p.replace(HOME, "~")}
    for k, m in cf.items():
        if isinstance(m, dict) and os.path.abspath(os.path.expanduser(m.get("path") or "")) == p:
            return {"ok": True, "id": str(k), "already": True, "custom": True,
                    "message": "该目录已是自定义目录：%s" % p.replace(HOME, "~")}
    base = os.path.basename(p) or p
    r = S.add_custom_folder(fid, {"path": p, "name": base, "title": base,
                                  "app": "User", "category": _folder_category("User", p)})
    if not r.get("ok"):
        return r
    sc = _scan_folders(force=True)
    item = next((f for f in (sc.get("folders") or []) if f["id"] == fid), None)
    if item is None:
        # 极端情形（目录在添加后立即被删除/过滤）：回滚登记
        try:
            S.remove_custom_folder(fid)
        except Exception:
            pass
        return {"ok": False, "error": "目录未能加入候选列表（可能不存在或不允许纳入）"}
    msg = "已添加自定义目录：%s（%s）" % (item["path"].replace(HOME, "~"), item["title"])
    if item.get("safety_level") == "block":
        msg += "；安全校验未通过，已禁止加入内存盘：" + str(item.get("safety_reason") or "")
    elif item.get("safety_level") == "warn":
        msg += "；安全提示：" + str(item.get("safety_reason") or "")
    msg += "。勾选后点「加入缓存」才会真正迁移到内存盘"
    return {"ok": True, "id": fid, "already": False, "custom": True,
            "folder": item,
            "safety_level": item.get("safety_level", "ok"),
            "safety_reason": item.get("safety_reason", ""),
            "folders": sc.get("folders", []), "ram": sc.get("ram", {}),
            "message": msg}


def remove_custom_folder(fid):
    """从候选列表移除自定义目录登记（不触碰磁盘数据）；已加入/待生效缓存时要求先移出缓存。"""
    S = _settings_mod()
    if not S:
        return {"ok": False, "error": "配置中心不可用"}
    fid = str(fid or "")
    cfg = S.load()
    cf = cfg.get("custom_folders") if isinstance(cfg.get("custom_folders"), dict) else {}
    if fid not in cf:
        return {"ok": False, "error": "未找到该自定义目录"}
    uf = cfg.get("user_folders") if isinstance(cfg.get("user_folders"), dict) else {}
    pend = cfg.get("pending_links") if isinstance(cfg.get("pending_links"), dict) else {}
    if (fid in uf and isinstance(uf[fid], dict) and uf[fid].get("enabled")) \
            or pend.get("user_auto_" + fid) is True:
        return {"ok": False, "error": "该目录已加入缓存或待生效，请先点「移出缓存」再移除自定义目录"}
    S.remove_custom_folder(fid)
    sc = _scan_folders(force=True)
    name = os.path.basename(str((cf.get(fid) or {}).get("path") or "")) or fid
    return {"ok": True, "id": fid, "folders": sc.get("folders", []),
            "ram": sc.get("ram", {}),
            "message": "已移除自定义目录：%s（未改动磁盘上的目录）" % name}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--run", action="store_true")
    p.add_argument("--force", action="store_true")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--daily", action="store_true")
    p.add_argument("--report", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--folders", action="store_true", help="扫描可纳入内存盘的文件夹列表")
    p.add_argument("--folder-action", default="", help="<文件夹ID>|0|1")
    p.add_argument("--add-folder", default="", help="自定义添加目录到候选列表（仅登记，不迁移）")
    p.add_argument("--remove-custom-folder", default="", help="<文件夹ID> 从候选列表移除自定义目录")
    a = p.parse_args()
    if a.folders:
        d = scan_folders(force=True)
    elif a.add_folder:
        d = add_custom_folder(a.add_folder)
    elif a.remove_custom_folder:
        d = remove_custom_folder(a.remove_custom_folder)
    elif a.folder_action:
        parts = a.folder_action.split("|")
        if len(parts) != 2 or parts[1] not in ("0", "1"):
            d = {"ok": False, "error": "格式应为 <文件夹ID>|0|1"}
        else:
            d = folder_action(parts[0], parts[1] == "1")
    elif a.daily:
        d = daily_tick()
    elif a.apply:
        d = apply_recommendations()
    elif a.run or a.force or a.dry_run:
        d = run(force=a.force, dry_run=a.dry_run, apply=False)
    else:
        d = report_payload()
    print(json.dumps(d, ensure_ascii=False))
    return 0 if d.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
