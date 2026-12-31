#!/usr/bin/env python3
"""高频日志 → 显存卷（/Volumes/RAMCacheVRAM/_logs/<key>）。

背景：高频日志（如 ~/.workbuddy/logs 每天数 GB 追加写）此前放在独立 HFS 内存卷
WBVolatileLogs（96 MiB 常驻真实内存）。本模块把高写入日志目录热切到显存卷：
  * 只处理「用户纳入的日志类目录」：路径/名称含 log 且当日写量达到阈值，
    或当前已链接到 WBVolatileLogs/Apps/* 的目录（不写死软件名/账户）；
  * 复制现有日志到显存 → 原子替换软链 → 旧目录延迟清理（先查 lsof 无句柄）；
    运行中的应用已打开的旧日志 fd 继续可写旧 inode，不打断业务、不丢历史；
  * 软链切换后 .ram_apps 的易失日志轮转自动识别显存目标（128MiB/48h，
    仅 .log/.old.log），显存日志同样有界；
  * 显存不可用时跳过，原目录保持原位（回退 WBVolatileLogs 链路不受影响）。
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))

HIGH_WRITE_MIB = float(os.environ.get("WB_VRAM_LOGS_MIN_WRITE_MIB", "64"))
CLEANUP_GRACE_SEC = float(os.environ.get("WB_VRAM_LOGS_CLEANUP_GRACE", "45"))
CLEANUP_INTERVAL = float(os.environ.get("WB_VRAM_LOGS_CLEANUP_INTERVAL", "30"))


def _home():
    return os.path.abspath(os.environ.get("HOME") or os.path.expanduser("~"))


def _ram_home():
    return os.environ.get("WB_RAM_HOME", os.path.join(
        _home(), "Library", "Application Support", "RAMCacheManager"))


def _vram_mnt():
    return (os.environ.get("WB_VRAM_MNT") or os.environ.get("WB_RAM_VRAM_MNT")
            or "/Volumes/RAMCacheVRAM")


def _vram_logs_root():
    return os.environ.get("WB_VRAM_LOGS_ROOT") or os.path.join(_vram_mnt(), "_logs")


def _volatile_mnt():
    return os.environ.get("WB_RAM_VOLATILE_MNT", os.path.join(_ram_home(), "WBVolatileLogs"))


def _state_path():
    return os.environ.get("WB_VRAM_LOGS_STATE", os.path.join(_ram_home(), "logs", "vram_logs.json"))


def _log_path():
    return os.environ.get("WB_VRAM_LOGS_LOG", os.path.join(_ram_home(), "logs", "vram_logs.log"))


def _test_mode():
    return os.environ.get("WB_VRAM_LOGS_TEST") == "1"


def _log(msg):
    try:
        p = _log_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except OSError:
        pass


def _load_state():
    try:
        with open(_state_path(), encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            d.setdefault("entries", {})
            d.setdefault("cleanup", {})
            return d
    except (OSError, ValueError, TypeError):
        pass
    return {"entries": {}, "cleanup": {}}


def _save_state(st):
    try:
        p = _state_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, sort_keys=True)
        os.replace(tmp, p)
        return True
    except OSError:
        return False


def _read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError, TypeError):
        return default


def _vram_writable():
    root = _vram_mnt()
    return os.path.isdir(root) and os.access(root, os.W_OK)


def _rm_tree(path):
    if not os.path.lexists(path):
        return
    if os.path.islink(path) or os.path.isfile(path):
        try:
            os.unlink(path)
        except OSError:
            pass
        return
    for dp, dn, fn in os.walk(path, topdown=False, followlinks=False):
        for f in fn:
            q = os.path.join(dp, f)
            try:
                os.unlink(q)
            except OSError:
                pass
        for d in dn:
            q = os.path.join(dp, d)
            try:
                if os.path.islink(q):
                    os.unlink(q)
                else:
                    os.rmdir(q)
            except OSError:
                pass
    try:
        os.rmdir(path)
    except OSError:
        pass


def _open_paths():
    """一次 lsof 快照；失败返回 None（保守不清理）。"""
    if os.environ.get("WB_VRAM_LOGS_SKIP_LSOF") == "1" or _test_mode():
        return set()
    try:
        r = subprocess.run(["/usr/sbin/lsof", "-n", "-P", "-F", "pn"],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15)
    except Exception:
        return None
    out = set()
    for line in (r.stdout or b"").decode("utf-8", "ignore").splitlines():
        if line.startswith("n/"):
            out.add(line[1:])
    return out


def _has_open_refs(path, refs):
    if refs is None:
        return True
    p = os.path.abspath(path)
    try:
        rp = os.path.realpath(p)
    except OSError:
        rp = p
    for base in {p, rp}:
        for op in refs:
            if op == base or op.startswith(base + os.sep):
                return True
    return False


def _file_open(path, refs):
    if not refs:
        return False
    p = os.path.abspath(path)
    try:
        rp = os.path.realpath(p)
    except OSError:
        rp = p
    return p in refs or rp in refs


def _prune_unlocked(old, refs):
    """旧目录仍有进程打开个别日志时：删除未被打开的文件释放内存，保留活跃 fd 对应文件。"""
    changed = False
    keep = set()
    for dp, dn, fn in os.walk(old, topdown=False, followlinks=False):
        for f in fn:
            q = os.path.join(dp, f)
            if os.path.islink(q) or _file_open(q, refs):
                keep.add(q)
                continue
            try:
                os.unlink(q)
                changed = True
            except OSError:
                keep.add(q)
        for d in dn:
            q = os.path.join(dp, d)
            try:
                if os.path.islink(q):
                    os.unlink(q)
                else:
                    os.rmdir(q)
                changed = True
            except OSError:
                pass
    return changed


def _tree_stats(path):
    n = 0
    size = 0
    if not os.path.isdir(path):
        return 0, 0
    for dp, _dn, fn in os.walk(path, followlinks=False):
        for f in fn:
            q = os.path.join(dp, f)
            try:
                if os.path.islink(q):
                    continue
                st = os.lstat(q)
                n += 1
                size += st.st_size
            except OSError:
                pass
    return n, size


def _today_write_bytes(key):
    p = os.path.join(_ram_home(), "日志", "ram_io_stats.json")
    d = _read_json(p, None)
    if not isinstance(d, dict):
        return 0
    days = d.get("days")
    if not isinstance(days, dict) or not days:
        return 0
    day = sorted(days)[-1]
    rec = (days.get(day) or {}).get("app:" + key)
    try:
        return int((rec or {}).get("w") or 0)
    except (TypeError, ValueError):
        return 0


def _looks_log(meta, path):
    low = " ".join(str(meta.get(k) or "") for k in ("name", "title", "category")).lower()
    base = os.path.basename(path.rstrip("/")).lower()
    plow = path.lower().replace("\\", "/")
    return ("log" in base or "log" in low or "/logs/" in plow or plow.endswith("/logs"))


def discover_log_targets(now=None):
    """枚举高写入日志目录：日志类 user_folder 且当日写量超阈值，或已落在易失日志卷。"""
    settings = _read_json(os.path.join(_ram_home(), "settings.json"), {}) or {}
    uf = settings.get("user_folders") if isinstance(settings.get("user_folders"), dict) else {}
    vol_root = os.path.realpath(_volatile_mnt())
    out = []
    for fid, meta in sorted(uf.items()):
        if not isinstance(meta, dict) or not meta.get("enabled"):
            continue
        src = os.path.abspath(os.path.expanduser(str(meta.get("path") or "")))
        if not src.startswith(_home() + os.sep):
            continue
        if not (os.path.isdir(src) or os.path.islink(src)):
            continue
        key = "user_auto_%s" % fid
        on_volatile = False
        if os.path.islink(src):
            try:
                rp = os.path.realpath(src)
                on_volatile = rp.startswith(vol_root + os.sep)
            except OSError:
                pass
        writes = _today_write_bytes(key)
        if not ((_looks_log(meta, src) and writes >= HIGH_WRITE_MIB * 1048576)
                or on_volatile):
            continue
        out.append({"key": key, "src": src, "fid": fid, "writes": writes,
                    "on_volatile": on_volatile})
    return out


def _copy_tree(src, dest):
    tmp = dest + ".wb_vlog_tmp"
    _rm_tree(tmp)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    if os.path.isdir(tmp):
        _rm_tree(tmp)
    try:
        shutil.copytree(src, tmp, symlinks=True,
                        ignore=shutil.ignore_patterns(".TemporaryItems", ".Trashes", ".fseventsd"))
    except (OSError, shutil.Error) as e:
        _rm_tree(tmp)
        return False, "copy_failed: %r" % (e,)
    if os.path.lexists(dest):
        _rm_tree(dest)
    try:
        os.rename(tmp, dest)
    except OSError as e:
        _rm_tree(tmp)
        return False, "rename_failed: %r" % (e,)
    return True, "ok"


def _cleanup_old(st, refs, now, actions, errors):
    changed = False
    cleanup = st.setdefault("cleanup", {})
    for path, rec in list(cleanup.items()):
        if not isinstance(rec, dict):
            cleanup.pop(path, None)
            changed = True
            continue
        if not os.path.lexists(path):
            cleanup.pop(path, None)
            changed = True
            continue
        grace = float(rec.get("grace") or CLEANUP_GRACE_SEC)
        if now - float(rec.get("ts") or 0) < grace:
            continue
        if os.path.islink(path):
            try:
                os.unlink(path)
            except OSError:
                pass
            if not os.path.lexists(path):
                cleanup.pop(path, None)
                changed = True
                actions.append({"action": "cleanup", "path": path, "ok": True})
            continue
        if refs is None:
            continue
        # 仍有活跃句柄：先清理未被打开的文件释放内存；全部关闭后整目录移除
        _prune_unlocked(path, refs)
        if _has_open_refs(path, refs):
            continue
        _rm_tree(path)
        if not os.path.lexists(path):
            cleanup.pop(path, None)
            changed = True
            actions.append({"action": "cleanup", "path": path, "ok": True})
        else:
            errors.append({"action": "cleanup", "path": path, "error": "incomplete"})
    return changed


def _maybe_release_volatile(summ, refs, now):
    """易失日志卷已无链接/无待清理旧目录/无句柄时自动卸载释放（自动收缩到 0）。"""
    mnt = os.path.abspath(_volatile_mnt())
    if not os.path.isdir(mnt):
        return
    if not os.path.join(os.path.dirname(mnt), "") or not os.path.isdir(mnt):
        return
    # 1) 仍有待清理的旧日志目录在卷上 → 保留
    for path in list((_load_state().get("cleanup") or {}).keys()):
        if path.startswith(mnt + os.sep) and os.path.lexists(path):
            return
    # 2) 仍有用户目录软链指向该卷 → 保留
    settings = _read_json(os.path.join(_ram_home(), "settings.json"), {}) or {}
    vreal = os.path.realpath(mnt)
    for fid, meta in (settings.get("user_folders") or {}).items():
        if not isinstance(meta, dict) or not meta.get("enabled"):
            continue
        p = os.path.abspath(os.path.expanduser(str(meta.get("path") or "")))
        if os.path.islink(p):
            try:
                rp = os.path.realpath(p)
                if rp == vreal or rp.startswith(vreal + os.sep):
                    return
            except OSError:
                pass
    # 3) 仍有文件或打开句柄 → 保留
    if refs is None or _has_open_refs(mnt, refs):
        return
    for dp, dn, fn in os.walk(mnt, followlinks=False):
        dn[:] = [d for d in dn if d not in (".fseventsd", ".Trashes")]
        for f in fn:
            q = os.path.join(dp, f)
            if not f.startswith("."):
                return
    # 4) 仅当确实是已挂载内存盘时才卸载（测试目录/普通目录不触碰）
    try:
        mt = subprocess.run(["/sbin/mount"], stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=8).stdout.decode("utf-8", "ignore")
    except Exception:
        return
    if (" on %s (" % mnt) not in mt:
        return
    try:
        r = subprocess.run(["/usr/bin/hdiutil", "detach", mnt, "-force"],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=25)
        if r.returncode == 0:
            summ.setdefault("released", []).append(mnt)
            _log("VLOG_VOLATILE_RELEASED %s" % mnt)
    except Exception:
        pass


def tick(now=None, dry_run=False, refresh=True):
    now = time.time() if now is None else float(now)
    summ = {"ok": True, "migrated": [], "skipped": [], "errors": [],
            "cleanup": [], "already": 0}
    st = _load_state()
    actions, errors = [], []
    try:
        changed = _cleanup_old(st, _open_paths(), now, actions, errors)
        if changed:
            _save_state(st)
    except Exception as e:
        errors.append({"action": "cleanup", "error": repr(e)})
    summ["cleanup"] = [a for a in actions if a.get("action") == "cleanup"]
    summ["errors"].extend(errors)
    try:
        _maybe_release_volatile(summ, _open_paths(), now)
    except Exception as e:
        errors.append({"action": "release_volatile", "error": repr(e)})
    if not _vram_writable():
        summ["skipped"].append({"reason": "vram_unmounted"})
        return summ
    root = os.path.realpath(_vram_logs_root())
    targets = discover_log_targets(now=now)
    for t in targets:
        src, key = t["src"], t["key"]
        dest = os.path.join(root, key)
        cur = os.path.realpath(src) if os.path.islink(src) else src
        if os.path.islink(src) and os.path.abspath(cur) == os.path.abspath(dest):
            try:
                os.makedirs(dest, exist_ok=True)
            except OSError:
                pass
            summ["already"] += 1
            continue
        if not os.path.isdir(cur):
            summ["skipped"].append({"src": src, "reason": "source_missing"})
            continue
        if dry_run:
            summ["skipped"].append({"src": src, "reason": "dry_run", "dest": dest})
            continue
        n0, b0 = _tree_stats(cur)
        ok, why = _copy_tree(cur, dest)
        if not ok:
            summ["errors"].append({"src": src, "error": why})
            _log("VLOG_COPY_ERR %s %s" % (src, why))
            continue
        n1, b1 = _tree_stats(dest)
        if n0 > 0 and n1 + 2 < n0 and b1 + 65536 < b0:
            _rm_tree(dest)
            summ["errors"].append({"src": src, "error": "copy_verify_failed"})
            continue
        old_path = cur
        old_backup = None
        tmp = src + ".wb_vlog_link"
        try:
            if os.path.lexists(tmp):
                os.unlink(tmp)
            os.symlink(dest, tmp)
            if os.path.islink(src):
                os.replace(tmp, src)
            else:
                bak = src + ".wb_vlog_bak"
                if os.path.lexists(bak):
                    _rm_tree(bak)
                os.rename(src, bak)
                old_backup = bak
                old_path = bak
                try:
                    os.replace(tmp, src)
                except OSError:
                    if not os.path.lexists(src):
                        try:
                            os.rename(bak, src)
                        except OSError:
                            pass
                    raise
        except OSError as e:
            try:
                if os.path.lexists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass
            _rm_tree(dest)
            summ["errors"].append({"src": src, "error": "relink_failed: %r" % (e,)})
            continue
        st.setdefault("entries", {})[src] = {"dest": dest, "ts": now, "key": key}
        if old_path and os.path.isdir(old_path):
            st.setdefault("cleanup", {})[old_path] = {"ts": now, "src": src,
                                                      "kind": "old_log_dir"}
        _save_state(st)
        summ["migrated"].append({"src": src, "dest": dest, "files": n1,
                                 "mib": round(b1 / 1048576.0, 2)})
        _log("VLOG_MIGRATE %s -> %s (%d files %.1fMiB)" % (
            src, dest, n1, b1 / 1048576.0))
    return summ


def status():
    st = _load_state()
    return {"ok": True, "vram_logs_root": _vram_logs_root(),
            "entries": st.get("entries", {}), "cleanup": st.get("cleanup", {})}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--status", action="store_true")
    a = ap.parse_args()
    if a.status:
        print(json.dumps(status(), ensure_ascii=False, indent=2))
        return 0
    if a.apply or a.dry_run:
        print(json.dumps(tick(dry_run=a.dry_run), ensure_ascii=False, indent=2))
        return 0
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
