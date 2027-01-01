#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""历史每日差分统计（daily_stats WAL）修复与重算工具。

背景：2027-01-01 前旧版 `kernel_sample` 在 ioreg 空/截断输出时，会把全部内存盘设备
按 boot 级累计值全额重记一次（单次虚增可达数 GiB~十 GiB），并随 WAL 落盘；
`daily_stats.jsonl` 快照缓存也曾跨 0 点残留前一日计数（2026-12-31 20:17 上线）。
采集端已修复；本工具负责历史文件的审计、旧版虚计的定位与重算：

- `audit(log_dir)`：逐日逐来源列出末条计数、单调性与疑似全额重计跳变
  （单步增量 >= 阈值，默认 512 MiB，可调 `WB_RAM_HISTORY_RECOUNT_MIB`）。
- `recompute_day(day, source, phantom_w_mib, phantom_r_mib, ...)`：对已确认含
  旧版虚计、逐条轨迹又已因 WAL 压缩/轮转丢失的历史日，按证据扣减虚计并重写该日
  同源全部行（保持单调、非负），原文件留 `.pre-repair` 备份，扣减记录写入
  `history_repair_manifest.json`，重复调用一律拒绝（幂等，防二次扣减）。

只改目标日目标来源的行，其余来源/日期行原样逐字节保留；写盘前先落备份。

CLI：
  python3 -B .ram_history_repair.py --audit [--dir 日志目录] [--json]
  python3 -B .ram_history_repair.py --recompute-day 2026-12-31 --source ram_kernel \\
      --phantom-mib-w 10445.6 --phantom-mib-r 1493.2 [--dir 日志目录] [--reason 依据]
"""
import argparse
import json
import os
import re
import shutil
import sys
import time

MIB = 1048576.0
HOME = os.path.expanduser("~")
RAM_HOME = os.environ.get(
    "WB_RAM_HOME", os.path.join(HOME, "Library", "Application Support", "RAMCacheManager"))
LOG_DIR = os.environ.get("WB_RAM_DAILY_LOG_DIR", os.path.join(RAM_HOME, "日志"))
RECOUNT_JUMP_MIB = float(os.environ.get("WB_RAM_HISTORY_RECOUNT_MIB", "512"))
MANIFEST_NAME = "history_repair_manifest.json"
_DAY_FILE_RE = re.compile(r"^daily_stats\.(\d{4}-\d{2}-\d{2})\.jsonl$")
_COUNTER_KEYS = ("today_r", "today_w")


def daily_wal_files(log_dir=None):
    """返回 [(day|None, path)]：当日 WAL（day=None）与 `daily_stats.<day>.jsonl`。

    只认精确命名的两个形态，`*.bak-*`/`*.pre-repair`/`*.lock`/`*.compact.*` 均不匹配。
    """
    d = log_dir or LOG_DIR
    out = []
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return out
    for n in names:
        if n == "daily_stats.jsonl":
            out.append((None, os.path.join(d, n)))
            continue
        m = _DAY_FILE_RE.match(n)
        if m:
            out.append((m.group(1), os.path.join(d, n)))
    return out


def _read_lines(path):
    """[(lineno_1based, raw_line_without_newline, obj|None)]；空行跳过，坏行保留占位。"""
    out = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for i, ln in enumerate(f, 1):
                raw = ln.rstrip("\n")
                if not raw.strip():
                    continue
                try:
                    obj = json.loads(raw)
                except Exception:
                    obj = None
                if not isinstance(obj, dict):
                    obj = None
                out.append((i, raw, obj))
    except OSError:
        pass
    return out


def _mib(v):
    try:
        return round(float(v or 0) / MIB, 2)
    except (TypeError, ValueError):
        return 0.0


def _iso(ts):
    try:
        return time.strftime("%F %T", time.localtime(float(ts)))
    except (TypeError, ValueError, OSError):
        return ""


def find_recount_jumps(rows, source, threshold_mib=None, day=None):
    """逐条差分找旧版「全额重计」特征：单步 today_r/today_w 增量 >= 阈值。

    rows 为 [(lineno, raw, obj)]；只比较同一 source（且指定 day 时同一 day）的相邻记录。
    正常心跳（约 2.5MiB/16s）与卷重建补计（数十~二百 MiB 单步）低于阈值不误报。
    """
    thr = MIB * float(RECOUNT_JUMP_MIB if threshold_mib is None else threshold_mib)
    seq = []
    for lineno, _raw, obj in rows:
        if not obj or str(obj.get("source") or "") != str(source):
            continue
        if day and str(obj.get("day") or "") != str(day):
            continue
        seq.append((lineno, obj))
    jumps = []
    prev = None
    for lineno, obj in seq:
        try:
            ts = float(obj.get("ts") or 0)
        except (TypeError, ValueError):
            ts = 0.0
        cur = {}
        for k in _COUNTER_KEYS:
            try:
                cur[k] = int(obj.get(k, 0) or 0)
            except (TypeError, ValueError):
                cur[k] = 0
        if prev is not None:
            dw = cur["today_w"] - prev[1]["today_w"]
            dr = cur["today_r"] - prev[1]["today_r"]
            if dw >= thr or dr >= thr:
                jumps.append({
                    "lineno": lineno, "ts": ts, "iso": _iso(ts),
                    "delta_w_mib": round(dw / MIB, 2), "delta_r_mib": round(dr / MIB, 2),
                    "today_w_mib": round(cur["today_w"] / MIB, 2),
                    "today_r_mib": round(cur["today_r"] / MIB, 2),
                    "prev_w_mib": round(prev[1]["today_w"] / MIB, 2),
                    "prev_r_mib": round(prev[1]["today_r"] / MIB, 2),
                })
        prev = (ts, cur)
    return jumps


def audit(log_dir=None, threshold_mib=None):
    """审计全部每日差分 WAL：逐来源末值、单调性、疑似全额重计跳变。"""
    d = log_dir or LOG_DIR
    report = {"dir": d, "threshold_mib": float(RECOUNT_JUMP_MIB if threshold_mib is None else threshold_mib),
              "files": []}
    for fday, path in daily_wal_files(d):
        rows = _read_lines(path)
        by_src = {}
        for lineno, _raw, obj in rows:
            if not obj:
                continue
            src = str(obj.get("source") or "")
            if not src:
                continue
            by_src.setdefault(src, []).append((lineno, obj))
        entries = {}
        for src, seq in sorted(by_src.items()):
            last = seq[-1][1]
            if "today_w" in last or "today_r" in last:
                mono = True
                prev_w = prev_r = None
                for _ln, o in seq:
                    try:
                        w = int(o.get("today_w", 0) or 0)
                        r = int(o.get("today_r", 0) or 0)
                    except (TypeError, ValueError):
                        continue
                    if prev_w is not None and (w < prev_w or r < prev_r):
                        mono = False
                        break
                    prev_w, prev_r = w, r
                ent = {
                    "rows": len(seq),
                    "first": _iso(seq[0][1].get("ts")),
                    "last": _iso(last.get("ts")),
                    "last_w_mib": _mib(last.get("today_w")),
                    "last_r_mib": _mib(last.get("today_r")),
                    "monotonic": mono,
                    "jumps": find_recount_jumps(rows, src, threshold_mib=threshold_mib,
                                                day=str(last.get("day") or "") or None),
                }
            else:
                ent = {"rows": len(seq), "first": _iso(seq[0][1].get("ts")),
                       "last": _iso(last.get("ts")), "fields": last}
            entries[src] = ent
        report["files"].append({"file": os.path.basename(path), "day": fday,
                                "rows": len(rows), "sources": entries})
    return report


def _manifest_path(log_dir):
    return os.path.join(log_dir, MANIFEST_NAME)


def _load_manifest(log_dir):
    try:
        with open(_manifest_path(log_dir), encoding="utf-8") as f:
            m = json.load(f)
        if isinstance(m, dict) and isinstance(m.get("applied"), dict):
            return m
    except Exception:
        pass
    return {"applied": {}}


def _dump_json(path, obj):
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def recompute_day(day, source, phantom_w_mib, phantom_r_mib, log_dir=None,
                  reason="", now=None):
    """按已确认的虚计扣减重算某一历史日的同源 WAL 行。

    扣减对目标日目标来源的每一行减去同一常量（保持轨迹形状与尾段真实增量），
    结果下限 0。备份 → 原子重写 → 写 manifest；同一天同来源只允许执行一次。
    """
    d = log_dir or LOG_DIR
    path = os.path.join(d, "daily_stats.%s.jsonl" % day)
    if not os.path.isfile(path):
        return {"ok": False, "error": "day_file_missing", "path": path}
    pw = float(phantom_w_mib or 0) * MIB
    pr = float(phantom_r_mib or 0) * MIB
    if pw < 0 or pr < 0 or (pw == 0 and pr == 0):
        return {"ok": False, "error": "invalid_phantom"}
    pw, pr = int(round(pw)), int(round(pr))
    manifest = _load_manifest(d)
    key = "%s:%s" % (day, source)
    if key in manifest["applied"]:
        return {"ok": False, "error": "already_repaired", "manifest": manifest["applied"][key]}
    rows = _read_lines(path)
    target = [(ln, raw, obj) for ln, raw, obj in rows
              if obj and str(obj.get("source") or "") == str(source)
              and str(obj.get("day") or "") == str(day)]
    if not target:
        return {"ok": False, "error": "source_not_found", "path": path,
                "source": source, "day": day}
    last = target[-1][2]
    try:
        last_w = int(last.get("today_w", 0) or 0)
        last_r = int(last.get("today_r", 0) or 0)
    except (TypeError, ValueError):
        return {"ok": False, "error": "bad_counter"}
    if last_w < pw or last_r < pr:
        return {"ok": False, "error": "phantom_exceeds_recorded",
                "recorded_w_mib": _mib(last_w), "recorded_r_mib": _mib(last_r),
                "phantom_w_mib": round(pw / MIB, 2), "phantom_r_mib": round(pr / MIB, 2)}
    backup = path + ".pre-repair"
    if os.path.exists(backup):
        return {"ok": False, "error": "backup_exists", "backup": backup}
    clamped = 0
    repl = {}
    for ln, _raw, obj in target:
        try:
            w = int(obj.get("today_w", 0) or 0)
            r = int(obj.get("today_r", 0) or 0)
        except (TypeError, ValueError):
            w = r = 0
        nw, nr = w - pw, r - pr
        if nw < 0:
            nw, clamped = 0, clamped + 1
        if nr < 0:
            nr, clamped = 0, clamped + 1
        obj2 = dict(obj)
        if "today_w" in obj2:
            obj2["today_w"] = nw
        if "today_r" in obj2:
            obj2["today_r"] = nr
        if "today_mib_w" in obj2:
            obj2["today_mib_w"] = round(nw / MIB, 2)
        if "today_mib_r" in obj2:
            obj2["today_mib_r"] = round(nr / MIB, 2)
        repl[ln] = json.dumps(obj2, ensure_ascii=False, separators=(",", ":"))
    shutil.copy2(path, backup)
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        for ln, raw, _obj in rows:
            f.write(repl.get(ln, raw) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    entry = {
        "day": day, "source": source,
        "phantom_w_mib": round(pw / MIB, 2), "phantom_r_mib": round(pr / MIB, 2),
        "phantom_w_bytes": pw, "phantom_r_bytes": pr,
        "before": {"last_w_mib": _mib(last_w), "last_r_mib": _mib(last_r)},
        "after": {"last_w_mib": _mib(last_w - pw), "last_r_mib": _mib(last_r - pr)},
        "rows": len(target), "clamped": clamped, "backup": os.path.basename(backup),
        "reason": str(reason or ""), "ts": float(now if now is not None else time.time()),
    }
    manifest["applied"][key] = entry
    manifest["updated"] = time.strftime("%F %T", time.localtime())
    _dump_json(_manifest_path(d), manifest)
    return {"ok": True, "applied": entry}


def _fmt_audit_text(rep):
    lines = ["threshold_mib=%.1f dir=%s" % (rep["threshold_mib"], rep["dir"])]
    for f in rep["files"]:
        lines.append("[%s] day=%s rows=%d" % (f["file"], f["day"] or "today", f["rows"]))
        for src, e in f["sources"].items():
            if "last_w_mib" in e:
                lines.append("  %-12s rows=%-5d last_w=%.1fMiB last_r=%.1fMiB mono=%s jumps=%d %s"
                             % (src, e["rows"], e["last_w_mib"], e["last_r_mib"],
                                "Y" if e["monotonic"] else "N", len(e["jumps"]),
                                e["last"]))
                for j in e["jumps"]:
                    lines.append("    JUMP %s dw=%.1fMiB dr=%.1fMiB -> w=%.1fMiB"
                                 % (j["iso"], j["delta_w_mib"], j["delta_r_mib"], j["today_w_mib"]))
            else:
                lines.append("  %-12s rows=%-5d %s" % (src, e["rows"], e["last"]))
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description="历史每日差分统计审计与虚计重算")
    ap.add_argument("--dir", default=None, help="日志目录（默认 RAM_HOME/日志）")
    ap.add_argument("--audit", action="store_true", help="审计每日 WAL")
    ap.add_argument("--json", action="store_true", help="JSON 输出")
    ap.add_argument("--recompute-day", metavar="YYYY-MM-DD", default=None)
    ap.add_argument("--source", default="ram_kernel")
    ap.add_argument("--phantom-mib-w", type=float, default=0.0)
    ap.add_argument("--phantom-mib-r", type=float, default=0.0)
    ap.add_argument("--reason", default="")
    a = ap.parse_args(argv)
    if a.audit:
        rep = audit(a.dir)
        print(json.dumps(rep, ensure_ascii=False, indent=2) if a.json else _fmt_audit_text(rep))
        return 0
    if a.recompute_day:
        r = recompute_day(a.recompute_day, a.source, a.phantom_mib_w, a.phantom_mib_r,
                          log_dir=a.dir, reason=a.reason)
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return 0 if r.get("ok") else 1
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
