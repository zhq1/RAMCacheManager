#!/usr/bin/env python3
"""编译热文件差异化显存/内存调度（文件级 write-back cache）。

规则（不绑定项目名/软件名/账户，按结构发现 + 内容签名）：
  1. 固定文件、源码、配置、PERSIST/READONLY 文件一律留物理盘；
  2. 文件差异化：仅「写入频繁（内容已变更）」的可重建编译产物复制到易失层，
     未变更文件始终直接从物理盘读；原物理文件 rename 为 `.wb_baseline`
     保留基线（0 写盘），原路径改为指向易失层的软链；
  3. 分层：读写要求大且体积小（≤32MiB）→ 内存盘优先；其余（含大体积低频）
     → 显存盘优先；任一层不可用时自动回退另一层，两层均不可用则不嵌入；
  4. 频繁编译期间差异持续留易失层，不写物理盘；
  5. 连续 IDLE_FLUSH_SEC 无写入或关机 --flush 时，仅把与物理基线内容不同的
     文件写回硬盘供下次编译使用；内容相同的只清理易失副本（0 写盘）；
  6. 易失层丢失/软链悬空时自愈回退物理基线（rename，0 写盘）；
  7. 分层总限额与单轮限额防止批量占锁引发 NFS 慢 RPC 转圈。

用法：
  .ram_build_hotfiles.py --tick [--home PATH] [--vram-root PATH]
  .ram_build_hotfiles.py --status
"""
import argparse
import hashlib
import importlib.util
import json
import os
import shutil
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
RAM_HOME = os.environ.get("WB_RAM_HOME", os.path.join(HOME, "Library", "Application Support", "RAMCacheManager"))

# 阈值：写入 3 次以上且 10 分钟内活跃视为热文件；30 分钟无写入才回写差异
HOT_WRITE_COUNT = int(os.environ.get("WB_BUILD_HOT_WRITES", "3"))
HOT_WINDOW_SEC = float(os.environ.get("WB_BUILD_HOT_WINDOW", "600"))
IDLE_FLUSH_SEC = float(os.environ.get("WB_BUILD_IDLE_FLUSH", "1800"))
# 显存限额与单轮限额（防 NFS 全局锁长时占用）
MAX_HOT_FILES = 200
MAX_HOT_MIB = 256.0
TICK_MAX_FILES = 60
TICK_MAX_MIB = 32.0
BASENAME_SUFFIX = ".wb_baseline"
HOT_DIR = "_build_hot"
HOT_VOL_NAME = "hot_io"         # 专用高频写内存卷；无此卷时选净余最大的内存卷
SMALL_HOT_MAX_MIB = 32.0        # 「读写大且体积小」上限：小体积高频写优先内存盘
LARGE_COLD_MIN_MIB = 128.0      # 「读写小且体积大」下限：大体积低频写优先显存

# 通用构建输出目录名与项目根名（不含任何用户名/程序名）
PROJ_ROOTS = ("WorkBuddy", "Projects", "Developer", "code", "src", "workspace")
BUILD_DIR_NAMES = ("target", "build", "dist", "deriveddata", "DerivedData",
                   ".next", ".turbo", "out", "incremental", "deps")
SKIP_NAMES = frozenset((".git", ".Trash", ".TemporaryItems", ".fseventsd",
                        "node_modules", "Library", "Applications", "Desktop",
                        "Documents", "Downloads", "Movies", "Music", "Pictures"))
# 仅可重建编译产物（不含源码/配置/数据库/凭据）
ARTIFACT_SUFFIXES = (".o", ".obj", ".a", ".lib", ".rlib", ".rmeta", ".d", ".pdb",
                     ".so", ".dylib", ".dll", ".exe", ".bin", ".wasm", ".bc",
                     ".class", ".jar", ".pyc", ".js.map", ".css.map", ".tsbuildinfo")
ARTIFACT_PARTS = ("/incremental/", "/deps/", "/debug/build/", "/release/build/",
                  "/.fingerprint/", "/obj/", "/target/debug/", "/target/release/")
PROTECTED_SUFFIXES = (".rs", ".c", ".cc", ".cpp", ".h", ".hpp", ".m", ".mm", ".swift",
                      ".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".java", ".toml",
                      ".json", ".lock", ".yaml", ".yml", ".ini", ".cfg", ".conf",
                      ".sqlite", ".db", ".keychain", ".pem", ".p12", ".env")
PROTECTED_PARTS = ("/.git/", "/node_modules/", "/src/", "/source/", "/config/")


def _load_mod(name, filename):
    p = os.path.join(HERE, filename)
    spec = importlib.util.spec_from_file_location(name, p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _importance():
    try:
        return _load_mod("wb_build_hot_importance", ".ram_importance.py")
    except Exception:
        return None


def vram_root():
    return os.path.join(os.environ.get("WB_VRAM_MNT", "/Volumes/RAMCacheVRAM"), HOT_DIR)


def hot_root(ram_volumes=None):
    """高频写小文件目标层：优先专用 hot_io 卷，其次净余最大的内存卷；无内存卷才回退显存。

    返回 (root, layer)，layer 为 'ram' 或 'vram'。内存盘优先避开 NFS 全局锁争用，
    同时保证断电/重启后由物理基线 rename 恢复，重要差异由 --flush 回写。
    """
    if ram_volumes is None:
        try:
            tier = _load_mod("wb_build_hot_tier", ".ram_vram_tier.py")
            ram_volumes = tier._ram_volumes()
        except Exception:
            ram_volumes = []
    preferred = None
    for vp, avail in ram_volumes:
        if os.path.basename(str(vp).rstrip(os.sep)) == HOT_VOL_NAME and float(avail) > 8.0:
            preferred = vp
            break
    if preferred is None and ram_volumes:
        vp, avail = max(ram_volumes, key=lambda x: float(x[1]))
        if float(avail) > 8.0:
            preferred = vp
    if preferred:
        return os.path.join(preferred, HOT_DIR), "ram"
    return vram_root(), "vram"


def layer_for(size_mib, rec=None):
    """文件差异化分层：读写大且体积小→内存盘；其余（含大体积低频）→显存优先。"""
    if size_mib <= SMALL_HOT_MAX_MIB and rec is not None and is_hot(rec):
        return "ram"
    return "vram"


def target_layer_root(size_mib, rec=None, ram_volumes=None):
    """按体积×写强度选目标层并返回 (root, layer, available)；优先显存，小体积高频写优先内存盘。

    任一层不可用时回退另一层；两层均不可用则不嵌入，原物理文件保持可直接读写。
    """
    want = layer_for(size_mib, rec)
    rr, rl = hot_root(ram_volumes)
    ram_root = rr if rl == "ram" else None
    vr = vram_root()
    vram_ok = vram_active(vr)
    ram_ready = bool(ram_root and os.path.isdir(os.path.dirname(ram_root)))
    if want == "vram":
        if vram_ok:
            return vr, "vram", True
        if ram_ready:
            return ram_root, "ram", True
        return None, "none", False
    if ram_ready:
        return ram_root, "ram", True
    if vram_ok:
        return vr, "vram", True
    return None, "none", False


def _is_vram_root(root):
    """判断显式 vroot 是否位于显存挂载点下（兼容测试夹具自定义子目录）。"""
    vr = vram_root()
    mnt = os.environ.get("WB_VRAM_MNT", "/Volumes/RAMCacheVRAM").rstrip(os.sep)
    return (root == vr or root.startswith(vr + os.sep)
            or root == mnt or root.startswith(mnt + os.sep))


def hot_active(root, layer=None):
    """热层可用性：内存盘看目录可写，显存看守护心跳。"""
    if layer is None:
        layer = "vram" if _is_vram_root(root) else "ram"
    return vram_active(root) if layer == "vram" else os.path.isdir(root)


def hot_limits(root, layer=None):
    """按实际目标卷净余收口热文件上限，避免写爆内存盘/显存。"""
    if layer is None:
        layer = "vram" if _is_vram_root(root) else "ram"
    max_mib = MAX_HOT_MIB
    if layer == "ram":
        probe = root if os.path.isdir(root) else os.path.dirname(root)
        try:
            st = os.statvfs(probe)
            avail = st.f_bavail * st.f_frsize / 1048576.0
            max_mib = min(max_mib, max(0.0, avail * 0.6))
        except OSError:
            pass
    return MAX_HOT_FILES, max_mib


def state_path():
    volatile = os.path.join(RAM_HOME, "WBVolatileLogs", "build_hotfiles.json")
    if os.path.isdir(os.path.dirname(volatile)):
        return os.environ.get("WB_BUILD_HOT_STATE", volatile)
    return os.environ.get("WB_BUILD_HOT_STATE", os.path.join(RAM_HOME, "build_hotfiles.json"))


def vram_active(vroot=None):
    """显存卷可用性与心跳检查。"""
    vroot = vroot or vram_root()
    stp = os.path.join(RAM_HOME, "vramfs_status.json")
    try:
        d = json.load(open(stp, encoding="utf-8"))
        hb = float(d.get("heartbeat") or 0)
        if not d.get("daemon") or not d.get("enabled") or not d.get("mounted"):
            return False
        if time.time() - hb > 15.0:
            return False
    except (OSError, ValueError, TypeError):
        return False
    return os.path.isdir(os.path.dirname(vroot))


def load_state(path=None):
    try:
        d = json.load(open(path or state_path(), encoding="utf-8"))
        return d if isinstance(d, dict) else {"files": {}}
    except (OSError, ValueError):
        return {"files": {}}


def save_state(d, path=None):
    p = path or state_path()
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp.%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, p)
        return True
    except OSError:
        return False


def discover_build_dirs(home=None, extra_roots=None, max_depth=7, max_dirs=64):
    """通用发现构建输出目录：扫描 home 下任意项目根，按 BUILD_DIR_NAMES 结构识别，0 硬编码项目名。"""
    home = os.path.abspath(home or HOME)
    roots = [home] + [os.path.abspath(r) for r in (extra_roots or [])]
    out = []
    seen = set()
    for root in roots:
        if not os.path.isdir(root):
            continue
        for dp, dns, _fns in os.walk(root, followlinks=False):
            rel = dp[len(root):].strip(os.sep)
            depth = rel.count(os.sep) if rel else 0
            if depth >= max_depth or len(out) >= max_dirs:
                dns[:] = []
                continue
            dns[:] = [d for d in dns if d not in SKIP_NAMES
                      and (not d.startswith(".") or d in BUILD_DIR_NAMES)
                      and not d.endswith(BASENAME_SUFFIX)
                      and not d.endswith(".wb_direct_bak")
                      and not d.endswith(".wb_tier_bak")]
            base = os.path.basename(dp)
            if base in BUILD_DIR_NAMES and dp not in seen:
                seen.add(dp)
                out.append(dp)
    return sorted(out)


def is_build_artifact(path, imp=None):
    """仅允许可重建编译产物；源码/配置/数据库/凭据/PERSIST/READONLY 一律拒绝。"""
    low = os.path.abspath(path).replace("\\", "/").lower()
    if any(part in low for part in PROTECTED_PARTS):
        return False
    if BASENAME_SUFFIX in low or ".wb_direct_bak" in low or ".wb_tier_bak" in low:
        return False
    if low.endswith(PROTECTED_SUFFIXES):
        return False
    if not (low.endswith(ARTIFACT_SUFFIXES) or any(part in low for part in ARTIFACT_PARTS)):
        return False
    if os.path.islink(path):
        return False
    if imp is not None:
        try:
            kind = imp.sniff(path)
            _score, tier, _why = imp.score_file(os.path.basename(path), kind, path)
            # 扩展名白名单已证明是可重建产物：只拒绝 PERSIST 内容（数据库/凭据/状态），
            # 不拒绝 READONLY（.d/.rmeta/.tsbuildinfo 等可能是文本内容）。
            if tier == "PERSIST" or kind in ("sqlite", "mmkv", "plist"):
                return False
        except OSError:
            return False
    return True


def _sig(st):
    return (int(st.st_size), int(st.st_mtime_ns))


def sha1_file(path, limit=None):
    h = hashlib.sha1()
    try:
        with open(path, "rb") as f:
            while True:
                b = f.read(65536)
                if not b:
                    break
                h.update(b)
                if limit is not None:
                    limit -= len(b)
                    if limit <= 0:
                        break
    except OSError:
        return ""
    return h.hexdigest()


def differs(a, b):
    """内容差异化判定：size/mtime_ns 相同视为未改；否则全量 sha1 比对。"""
    try:
        sa, sb = os.stat(a), os.stat(b)
    except OSError:
        return True
    if _sig(sa) == _sig(sb):
        return False
    if sa.st_size != sb.st_size:
        return True
    return sha1_file(a) != sha1_file(b)


def record_writes(state, path, now=None, st=None, added_bytes=0):
    """按 (size, mtime_ns) 变化记录文件写入次数与字节，返回是否变化。"""
    now = time.time() if now is None else now
    try:
        st = st or os.stat(path)
    except OSError:
        return False
    sig = list(_sig(st))
    rec = state["files"].get(path)
    if not isinstance(rec, dict):
        state["files"][path] = {"baseline": path + BASENAME_SUFFIX, "vram": "",
                                "writes": 1, "bytes": sig[0], "last_write": now,
                                "size": sig[0], "mtime_ns": sig[1], "sig": sig}
        return False
    prev = rec.get("sig") or [rec.get("size", 0), rec.get("mtime_ns", 0)]
    changed = list(prev) != sig
    if changed:
        delta = max(0, sig[0] - int(prev[0] or 0)) if added_bytes <= 0 else added_bytes
        rec["writes"] = int(rec.get("writes") or 0) + 1
        rec["bytes"] = int(rec.get("bytes") or 0) + delta
        rec["last_write"] = now
        rec["size"], rec["mtime_ns"], rec["sig"] = sig[0], sig[1], sig
    return changed


def is_hot(rec, now=None):
    now = time.time() if now is None else now
    if not isinstance(rec, dict):
        return False
    return (int(rec.get("writes") or 0) >= HOT_WRITE_COUNT
            and now - float(rec.get("last_write") or 0) <= HOT_WINDOW_SEC)


def is_idle(rec, now=None, idle_sec=IDLE_FLUSH_SEC):
    now = time.time() if now is None else now
    if not isinstance(rec, dict):
        return False
    return now - float(rec.get("last_write") or 0) >= idle_sec


def vram_path_for(path, vroot=None):
    vroot = vroot or vram_root()
    key = hashlib.sha1(os.path.abspath(path).encode("utf-8")).hexdigest()[:24]
    return os.path.join(vroot, key)


def embed(path, rec, vroot=None, dry_run=False, layer=None):
    """把热文件嵌入热层（内存盘优先），物理文件 rename 为基线，原路径改为软链。失败无损回滚。"""
    vroot = vroot or hot_root()[0]
    target = vram_path_for(path, vroot)
    baseline = path + BASENAME_SUFFIX
    if dry_run:
        return True, "dry_run"
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        if os.path.lexists(target):
            os.unlink(target)
        shutil.copy2(path, target)
        tmp_link = path + ".wb_hot_tmp"
        if os.path.lexists(tmp_link):
            os.unlink(tmp_link)
        os.rename(path, baseline)
        os.symlink(target, tmp_link)
        os.replace(tmp_link, path)
    except OSError as e:
        if os.path.lexists(tmp_link):
            try:
                os.unlink(tmp_link)
            except OSError:
                pass
        if os.path.lexists(target):
            try:
                os.unlink(target)
            except OSError:
                pass
        if not os.path.lexists(path) and os.path.isfile(baseline):
            try:
                os.rename(baseline, path)
            except OSError:
                pass
        return False, repr(e)
    rec["vram"] = target
    rec["baseline"] = baseline
    if layer:
        rec["layer"] = layer
    return True, "ok"


def flush(path, rec, dry_run=False):
    """空闲后仅把与基线不同的文件写回硬盘；内容相同则 0 写盘。"""
    target = rec.get("vram") or ""
    baseline = rec.get("baseline") or (path + BASENAME_SUFFIX)
    if not target or not os.path.isfile(target) or not os.path.isfile(baseline):
        return False, "missing_target_or_baseline"
    if not differs(target, baseline):
        if dry_run:
            return True, "same_dry_run"
        try:
            os.unlink(path) if os.path.islink(path) else None
            os.rename(baseline, path)
            os.unlink(target)
        except OSError as e:
            return False, repr(e)
        return True, "same_no_write"
    if dry_run:
        return True, "diff_dry_run"
    tmp = baseline + ".wb_flush_tmp"
    try:
        shutil.copy2(target, tmp)
        os.replace(tmp, baseline)
        os.unlink(path) if os.path.islink(path) else None
        os.rename(baseline, path)
        os.unlink(target)
    except OSError as e:
        if os.path.lexists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
        return False, repr(e)
    return True, "diff_written"


def restore_on_missing(path, rec):
    """显存丢失/软链悬空 → 物理基线 rename 回原路径（0 写盘）。"""
    baseline = rec.get("baseline") or (path + BASENAME_SUFFIX)
    if os.path.exists(path) and not os.path.islink(path):
        return True, "already_physical"
    if not os.path.isfile(baseline):
        try:
            os.unlink(path)
        except OSError:
            pass
        return False, "no_baseline"
    try:
        if os.path.islink(path):
            os.unlink(path)
        os.rename(baseline, path)
        return True, "restored"
    except OSError as e:
        return False, repr(e)


def tick(now=None, dry_run=False, home=None, extra_roots=None, vroot=None, state_file=None,
         imp=None, max_scan_files=2000, ram_volumes=None):
    """一轮文件级差异化调度。返回摘要 dict。绝不抛出。"""
    now = time.time() if now is None else now
    if vroot is None:
        vroot, layer = hot_root(ram_volumes)
    else:
        layer = "vram" if _is_vram_root(vroot) else "ram"
    st_path = state_file or state_path()
    state = load_state(st_path)
    files = state["files"]
    imp = imp if imp is not None else _importance()
    active = hot_active(vroot, layer)
    max_files, max_mib = hot_limits(vroot, layer)
    actions = []
    errors = []
    tick_files = 0
    tick_mib = 0.0

    # 1) 已嵌入文件的自愈与差异回写
    for path, rec in list(files.items()):
        if not isinstance(rec, dict):
            files.pop(path, None)
            continue
        if not rec.get("vram"):
            continue  # 尚未嵌入：仅累计写入热度，不能清除记录
        target = rec["vram"]
        if os.path.islink(path) and not os.path.exists(path):
            ok, why = restore_on_missing(path, rec)
            (actions if ok else errors).append((path, "restore", why))
            files.pop(path, None)
            continue
        if not os.path.islink(path):
            files.pop(path, None)
            continue
        # 文件正在被编译写入：刷新活跃时间，活跃期间绝不回写
        if record_writes(state, target, now=now):
            continue
        if not is_idle(rec, now):
            continue
        if dry_run:
            actions.append((path, "flush", "dry_run"))
            continue
        ok, why = flush(path, rec, dry_run=False)
        (actions if ok else errors).append((path, "flush", why))
        files.pop(path, None)

    # 2) 文件差异化：仅「变更过」的热产物进易失层，未变更文件始终从物理盘读；
    #    小体积高频写→内存盘，其余（大体积/低频）→显存优先。
    used = {"ram": 0.0, "vram": 0.0}
    count = {"ram": 0, "vram": 0}
    for path, rec in files.items():
        if not isinstance(rec, dict) or not rec.get("vram"):
            continue
        lay = rec.get("layer") or ("vram" if _is_vram_root(rec["vram"]) else "ram")
        if lay in used:
            used[lay] += float(rec.get("size") or 0) / 1048576.0
            count[lay] += 1
    scanned = 0
    for bdir in discover_build_dirs(home=home, extra_roots=extra_roots):
        if scanned >= max_scan_files:
            break
        if not os.path.isdir(bdir):
            continue
        try:
            names = os.listdir(bdir)
        except OSError:
            continue
        for name in names:
            p = os.path.join(bdir, name)
            if not os.path.isfile(p) or os.path.islink(p):
                continue
            scanned += 1
            if scanned > max_scan_files:
                break
            if not is_build_artifact(p, imp=imp):
                continue
            try:
                st = os.stat(p)
            except OSError:
                continue
            changed = record_writes(state, p, now=now, st=st)
            rec = files.get(p)
            if not is_hot(rec, now):
                continue
            size_mib = st.st_size / 1048576.0
            if vroot is not None:
                root, layer, available = vroot, layer, active
            else:
                root, layer, available = target_layer_root(size_mib, rec, ram_volumes)
            if not available or layer == "none":
                continue
            lay_files, lay_mib = hot_limits(root, layer)
            if count[layer] >= lay_files or used[layer] + size_mib > lay_mib:
                continue
            if tick_files >= TICK_MAX_FILES or tick_mib + size_mib > TICK_MAX_MIB:
                continue
            ok, why = embed(p, rec, vroot=root, dry_run=dry_run, layer=layer)
            (actions if ok else errors).append((p, "embed", why))
            if ok and not dry_run:
                count[layer] += 1
                used[layer] += size_mib
                tick_files += 1
                tick_mib += size_mib

    hot_count = count["ram"] + count["vram"]
    hot_used = used["ram"] + used["vram"]
    if not dry_run:
        save_state(state, st_path)
    return {"ts": now, "active": active, "layer": layer,
            "layers": {"ram": {"files": count["ram"], "mib": round(used["ram"], 2)},
                       "vram": {"files": count["vram"], "mib": round(used["vram"], 2)}},
            "hot_files": hot_count, "hot_mib": round(hot_used, 2), "actions": actions,
            "errors": errors, "state": st_path}


def flush_all(state_file=None, dry_run=False):
    """关机/退出前强制回写所有差异文件到物理基线；热层丢失时基线 rename 回原路径（0 写盘）。"""
    st_path = state_file or state_path()
    state = load_state(st_path)
    actions = []
    errors = []
    for path, rec in list(state["files"].items()):
        if not isinstance(rec, dict) or not rec.get("vram"):
            continue
        if os.path.islink(path) and not os.path.exists(path):
            ok, why = restore_on_missing(path, rec)
            (actions if ok else errors).append((path, "restore", why))
            if ok and not dry_run:
                state["files"].pop(path, None)
            continue
        if not os.path.islink(path):
            state["files"].pop(path, None)
            continue
        if dry_run:
            actions.append((path, "flush", "dry_run"))
            continue
        ok, why = flush(path, rec, dry_run=False)
        (actions if ok else errors).append((path, "flush", why))
        if ok:
            state["files"].pop(path, None)
    if not dry_run:
        save_state(state, st_path)
    return {"ts": time.time(), "actions": actions, "errors": errors, "state": st_path}


def main():
    g = argparse.ArgumentParser()
    g.add_argument("--tick", action="store_true")
    g.add_argument("--flush", action="store_true", help="关机前强制回写所有差异文件")
    g.add_argument("--status", action="store_true")
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--home", default=None)
    a = g.parse_args()
    if a.status:
        print(json.dumps(load_state(), ensure_ascii=False, indent=2))
        return 0
    if a.flush:
        rep = flush_all(dry_run=a.dry_run)
    else:
        rep = tick(dry_run=a.dry_run, home=a.home)
    print(json.dumps({k: v for k, v in rep.items() if k != "state"}, ensure_ascii=False))
    return 0 if not rep["errors"] else 1


if __name__ == "__main__":
    sys.exit(main())
