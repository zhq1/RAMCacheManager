#!/usr/bin/env python3
"""编译热文件差异化显存/内存调度（文件级 write-back cache）。

规则（不绑定项目名/软件名/账户，按结构发现 + 内容签名）：
  1. 固定文件、源码、配置、PERSIST/READONLY 文件一律留物理盘；
  2. 文件差异化：仅「写入频繁（内容已变更）或刚被大量写入」的可重建编译产物
     复制到易失层，未变更文件始终直接从物理盘读；原物理文件 rename 为
     `.wb_baseline` 保留基线（0 写盘），原路径改为指向易失层的软链；
  3. 分层：编译产物（含增量会话/构建单元）一律优先显存盘（固定文件留硬盘、
     热点进显存）；显存不可用或余量不足时才回退内存盘；两层均不可用则不嵌入；
  4. 频繁编译期间差异持续留易失层，不写物理盘；编译工具若用 rename 覆盖软链
     （变成真实文件），下一轮自动重新嵌入（reembed），不丢写入热点；
  5. 连续 IDLE_FLUSH_SEC 无写入或关机 --flush 时，仅把与物理基线内容不同的
     文件写回硬盘供下次编译使用；内容相同的只清理易失副本（0 写盘）；
  6. 易失层丢失/软链悬空时自愈回退物理基线（rename，0 写盘）；
  7. 分层总限额（显存按剩余配额收口）与单轮限额防止批量占锁引发 NFS 慢 RPC 转圈；
  8. 显存卷需要支持本地文件锁（locallocks）与硬链接（NFSv3 LINK）才能承载
     编译缓存，否则自动回退内存盘/物理盘，不破坏编译。

用法：
  .ram_build_hotfiles.py --tick [--home PATH] [--vram-root PATH]
  .ram_build_hotfiles.py --flush
  .ram_build_hotfiles.py --status
"""
import argparse
import fcntl
import hashlib
import importlib.util
import json
import os
import shutil
import stat
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
RAM_HOME = os.environ.get("WB_RAM_HOME", os.path.join(HOME, "Library", "Application Support", "RAMCacheManager"))

# 阈值：写入 2 次以上且 15 分钟内活跃视为热文件；大文件刚被写入（增量会话 dep-graph 等）
# 单次观测即可视为热；30 分钟无写入才回写差异
HOT_WRITE_COUNT = int(os.environ.get("WB_BUILD_HOT_WRITES", "2"))
HOT_WINDOW_SEC = float(os.environ.get("WB_BUILD_HOT_WINDOW", "900"))
HOT_RECENT_SEC = float(os.environ.get("WB_BUILD_HOT_RECENT", "180"))
HOT_RECENT_MIN_MIB = float(os.environ.get("WB_BUILD_HOT_RECENT_MIN_MIB", "1"))
IDLE_FLUSH_SEC = float(os.environ.get("WB_BUILD_IDLE_FLUSH", "1800"))
ACTIVE_WINDOW_SEC = 120.0
# 显存限额与单轮限额（防 NFS 全局锁长时占用）
MAX_HOT_FILES = int(os.environ.get("WB_BUILD_HOT_MAX_FILES", "2000"))
MAX_HOT_MIB = float(os.environ.get("WB_BUILD_HOT_MAX_MIB", "880"))
# 显存内其它消费者（社交/日志/_tier）预留：热文件预算不再与 vramfs used_mib 双重计数
VRAM_OTHER_RESERVE_MIB = float(os.environ.get("WB_BUILD_HOT_VRAM_RESERVE_MIB", "280"))
# 历史热编译产物预热常驻：显存空闲时把已证明的热文件提前放入显存（VRAM 丢失后自动回填，
# 下一次编译的首次写入直接落显存而非先写物理盘）；连续无写入超过此时长不再预热。
PREWARM_MAX_AGE_SEC = float(os.environ.get("WB_BUILD_HOT_PREWARM_MAX_AGE", "604800"))
# 增量编译会话内在的高频重写缓存文件名（每次编译都会原地改写，属于结构性热文件）：
# 即使状态历史丢失（显存重建/状态重建）也允许在显存空闲时预热回显存。
HOT_CACHE_BASENAMES = frozenset((
    "query-cache.bin", "dep-graph.bin", "dep-graph.part.bin", "work-products.bin",
))
PREWARM_MIN_FREE_MIB = float(os.environ.get("WB_BUILD_HOT_PREWARM_MIN_FREE_MIB", "96"))
# 常驻显存的热文件连续无写入超过此时长 → 判定已转为「读多/冷」：把差异写回物理基线并释放显存副本
# （编译结束后不再被大量改写的产物回到磁盘，显存留给仍活跃的热写文件/其它消费者）。
IDLE_DEMOTE_SEC = float(os.environ.get("WB_BUILD_HOT_IDLE_DEMOTE", "259200"))
MAX_FILE_MIB = float(os.environ.get("WB_BUILD_HOT_MAX_FILE_MIB", "256"))  # 单个热文件上限：增量 query-cache 可达 190MiB+
TICK_MAX_FILES = int(os.environ.get("WB_BUILD_HOT_TICK_FILES", "200"))
TICK_MAX_MIB = float(os.environ.get("WB_BUILD_HOT_TICK_MIB", "128"))
BASENAME_SUFFIX = ".wb_baseline"
HOT_DIR = "_build_hot"
HOT_VOL_NAME = "hot_io"         # 专用高频写内存卷；无此卷时选净余最大的内存卷
SMALL_HOT_MAX_MIB = 32.0        # 「读写大且体积小」上限：小体积高频写优先内存盘
LARGE_COLD_MIN_MIB = 128.0      # 「读写小且体积大」下限：大体积低频写优先显存

# 通用构建输出目录名与项目根名（不含任何用户名/程序名）
PROJ_ROOTS = ("WorkBuddy", "Projects", "Developer", "code", "src", "workspace")
BUILD_DIR_NAMES = ("target", "build", "dist", "deriveddata", "DerivedData",
                   ".next", ".turbo", "out", "incremental", "deps", "__pycache__",
                   # Go / 通用原生编译输出目录（go build -o bin/、go cache、pkg/）
                   "bin", "pkg", "go-build")
# 无后缀可执行二进制魔数（Go/Cargo/C 直接 go build -o app / gcc -o app 的产物）
EXEC_MAGICS = (b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf",  # Mach-O 64/32
               b"\x7fELF",                                # ELF
               b"MZ")                                     # PE
MAX_STATE_RECORDS = int(os.environ.get("WB_BUILD_HOT_MAX_RECORDS", "6000"))
ORPHAN_TTL_SEC = float(os.environ.get("WB_BUILD_HOT_ORPHAN_TTL", "21600"))
ORPHAN_MAX_PER_TICK = int(os.environ.get("WB_BUILD_HOT_ORPHAN_MAX_PER_TICK", "200"))
ORPHAN_GC_INTERVAL_SEC = float(os.environ.get("WB_BUILD_HOT_ORPHAN_GC_INTERVAL", "30"))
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

_IMPORTANCE_CACHE = {"ts": 0.0, "mod": None}
_TIER_CACHE = {}
_VRAM_POSIX = {"ts": 0.0, "ok": False, "mnt": ""}


_MOD_CACHE = {}


def _load_mod(name, filename):
    p = os.path.join(HERE, filename)
    try:
        st = os.stat(p)
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        sig = None
    ent = _MOD_CACHE.get(name)
    if sig is not None and ent and ent[0] == sig:
        return ent[1]
    spec = importlib.util.spec_from_file_location(name, p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    if sig is not None:
        _MOD_CACHE[name] = (sig, mod)
    return mod


def _importance():
    mod = _IMPORTANCE_CACHE.get("mod")
    if mod is not None:
        return mod
    try:
        mod = _load_mod("wb_build_hot_importance", ".ram_importance.py")
        _IMPORTANCE_CACHE["mod"] = mod
        _IMPORTANCE_CACHE["ts"] = time.time()
        return mod
    except Exception:
        return None


def vram_mnt():
    return os.environ.get("WB_VRAM_MNT", "/Volumes/RAMCacheVRAM")


def vram_root():
    return os.path.join(vram_mnt(), HOT_DIR)


_VB_IO_MOD = None


def _vram_io_mod():
    """动态加载 .ram_io（显存⇄盘搬运按天聚合）；失败返回 None，统计绝不阻塞搬运。"""
    global _VB_IO_MOD
    if _VB_IO_MOD is None:
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".ram_io.py")
        try:
            spec = importlib.util.spec_from_file_location("wb_hot_vb_io", p)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _VB_IO_MOD = mod
        except Exception:
            _VB_IO_MOD = False
    return _VB_IO_MOD or None


def _under_vram(p):
    """路径是否落在显存卷热层（_build_hot）之下。"""
    try:
        rp = os.path.realpath(p)
        vm = os.path.realpath(vram_mnt())
        return rp == vm or rp.startswith(vm + os.sep)
    except OSError:
        return False


def _record_vb_paths(src, dst, nbytes, source):
    """按源/目标卷类型记录显存⇄盘搬运字节；只统计物理盘参与的方向，失败静默。"""
    try:
        n = int(nbytes or 0)
        if n <= 0 or not src or not dst:
            return
        src_v = _under_vram(src)
        dst_v = _under_vram(dst)
        if not src_v and not dst_v:
            return
        home = os.environ.get("WB_RAM_HOME") or os.path.expanduser(
            "~/Library/Application Support/RAMCacheManager")
        try:
            home = os.path.realpath(home)
        except OSError:
            pass

        def kind(p):
            rp = os.path.realpath(p)
            if _under_vram(rp):
                return "vram"
            if (rp.startswith("/Volumes/RAMcache" + os.sep) or rp == "/Volumes/RAMcache"
                    or rp.startswith(home + os.sep + "Partitions" + os.sep)
                    or "/.wx_ramdisk" in rp):
                return "ram"
            return "disk"

        a, b = kind(src), kind(dst)
        if a == "vram" and b == "disk":
            _vram_io_mod().record_vram_backing(vram_to_disk=n, disk_to_vram=0, source=source)
        elif a == "disk" and b == "vram":
            _vram_io_mod().record_vram_backing(vram_to_disk=0, disk_to_vram=n, source=source)
    except Exception:
        pass


def vram_posix_ok(now=None, refresh=False):
    """显存卷是否支持编译缓存所需的文件锁与硬链接（需 locallocks 挂载 + LINK 支持）。

    服务端与客户端同机，locallocks 语义等价；result 缓存 120s，挂载变化自动重探。
    """
    now = time.time() if now is None else now
    mnt = vram_mnt()
    c = _VRAM_POSIX
    if not refresh and c.get("mnt") == mnt and now - float(c.get("ts") or 0.0) < 120.0:
        return bool(c.get("ok"))
    ok = False
    probe = os.path.join(mnt, ".wb_hot_posix_%d" % os.getpid())
    try:
        if os.path.isdir(mnt):
            os.makedirs(probe, exist_ok=True)
            lp = os.path.join(probe, "lock")
            with open(lp, "w") as f:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            src = os.path.join(probe, "a")
            with open(src, "w") as f:
                f.write("x")
            os.link(src, os.path.join(probe, "b"))
            ok = True
    except Exception:
        ok = False
    finally:
        try:
            shutil.rmtree(probe, ignore_errors=True)
        except Exception:
            pass
    c.update({"ts": now, "ok": ok, "mnt": mnt})
    return ok


def hot_root(ram_volumes=None):
    """内存盘热层根（专用 hot_io 优先，其次净余最大的内存卷；无内存卷才用显存）。

    构建文件分层由 target_layer_root 决定：优先显存（现支持 locallocks + NFSv3 LINK），
    显存不可用/余量不足才回退本函数返回的内存盘热层。
    """
    if ram_volumes is None:
        try:
            tp = os.path.join(HERE, ".ram_vram_tier.py")
            mt = os.path.getmtime(tp)
            tc = _TIER_CACHE.get("mod")
            if tc is None or tc[0] != mt:
                tc = (mt, _load_mod("wb_build_hot_tier", ".ram_vram_tier.py"))
                _TIER_CACHE["mod"] = tc
            ram_volumes = tc[1]._ram_volumes()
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
    """文件差异化分层：编译产物优先显存（固定文件留硬盘，热点进显存）。

    显存不可用/余量不足时由 target_layer_root 回退内存盘；
    内存盘优先留给「浏览器缓存等小体积高频写」的非构建资源（由 tier 放置层处理）。
    """
    return "vram"


def target_layer_root(size_mib, rec=None, ram_volumes=None):
    """按体积×写强度选目标层并返回 (root, layer, available)；优先显存，小体积高频写优先内存盘。

    任一层不可用时回退另一层；两层均不可用则不嵌入，原物理文件保持可直接读写。
    显存层需通过文件锁/硬链接探测（locallocks + NFSv3 LINK），避免破坏编译。
    """
    want = layer_for(size_mib, rec)
    rr, rl = hot_root(ram_volumes)
    ram_root = rr if rl == "ram" else None
    vr = vram_root()
    vram_ok = False
    if vram_active(vr):
        p = os.path.dirname(vr)
        if _is_vram_root(vr) and p == vram_mnt().rstrip(os.sep):
            vram_ok = vram_posix_ok()
        else:
            vram_ok = True  # 测试夹具/自定义 vram 根：本地文件系统直接可用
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
    mnt = vram_mnt().rstrip(os.sep)
    return (root == vr or root.startswith(vr + os.sep)
            or root == mnt or root.startswith(mnt + os.sep))


def hot_active(root, layer=None):
    """热层可用性：内存盘看目录可写，显存看守护心跳。"""
    if layer is None:
        layer = "vram" if _is_vram_root(root) else "ram"
    return vram_active(root) if layer == "vram" else os.path.isdir(root)


def vram_room_mib():
    """显存卷当前可再写入余量（quota - used - 预热保留）；状态缺失返回 0（保守不预热）。"""
    try:
        with open(os.path.join(RAM_HOME, "vramfs_status.json"), encoding="utf-8") as f:
            d = json.load(f)
        quota = float(d.get("quota_mib") or 0.0)
        used = float(d.get("used_mib") or 0.0)
        if quota <= 0:
            return 0.0
        return max(0.0, quota - used - PREWARM_MIN_FREE_MIB)
    except (OSError, ValueError, TypeError):
        return 0.0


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
    else:
        # 显存层：热文件自身占用的显存会同时反映在 vramfs used_mib 中，
        # 因此不能再用 used_mib 扣减预算（否则与 used[lay] 双重计数，热层实际只用到一半、显存大量空闲）；
        # 改为按配额给其它消费者（社交/日志/_tier）固定预留后收口总预算。
        try:
            with open(os.path.join(RAM_HOME, "vramfs_status.json"), encoding="utf-8") as f:
                d = json.load(f)
            quota = float(d.get("quota_mib") or 0.0)
            if quota > 0:
                room = max(0.0, quota * 0.90 - VRAM_OTHER_RESERVE_MIB)
                max_mib = min(max_mib, room)
        except (OSError, ValueError, TypeError):
            pass
    return MAX_HOT_FILES, max_mib


def _hot_io_mounted():
    d = os.path.join(RAM_HOME, "Partitions", "hot_io")
    try:
        return os.path.isdir(d) and os.path.ismount(d)
    except OSError:
        return False


def state_path():
    """状态文件优先放 hot_io RAM 卷（每 tick 可能重写，零 SSD 写入），不再占用 96MiB 易失卷。

    旧版状态放在 WBVolatileLogs/build_hotfiles.json，会阻止易失卷自动卸载释放真实内存；
    首次调用时一次性迁移到新路径（保留已学习记录），读不到时回退 logs/。
    """
    env = os.environ.get("WB_BUILD_HOT_STATE")
    if env:
        return env
    log_dir = os.path.join(RAM_HOME, "logs")
    hot = os.path.join(RAM_HOME, "Partitions", "hot_io")
    if _hot_io_mounted():
        new = os.path.join(hot, "build_hotfiles.json")
        fallback = os.path.join(log_dir, "build_hotfiles.json")
    else:
        new = os.path.join(log_dir, "build_hotfiles.json")
        fallback = ""
    legacy = os.path.join(RAM_HOME, "WBVolatileLogs", "build_hotfiles.json")
    if not os.path.isfile(new):
        for src in (legacy, fallback):
            if not src or not os.path.isfile(src):
                continue
            try:
                os.makedirs(os.path.dirname(new), exist_ok=True)
                tmp = new + ".wb_mig_tmp"
                with open(src, "rb") as fi, open(tmp, "wb") as fo:
                    shutil.copyfileobj(fi, fo)
                os.replace(tmp, new)
                if src == legacy:
                    try:
                        os.unlink(src)
                    except OSError:
                        pass
                break
            except OSError:
                pass
    return new


def vram_active(vroot=None):
    """显存卷可用性与心跳检查。"""
    vroot = vroot or vram_root()
    stp = os.path.join(RAM_HOME, "vramfs_status.json")
    try:
        with open(stp, encoding="utf-8") as f:
            d = json.load(f)
        hb = float(d.get("heartbeat") or 0)
        if not d.get("daemon") or not d.get("enabled") or not d.get("mounted"):
            return False
        if time.time() - hb > 15.0:
            return False
    except (OSError, ValueError, TypeError):
        return False
    return os.path.isdir(os.path.dirname(vroot))


def migrate_to_vram(path, rec, used_vram=0.0, count_vram=0, dry_run=False):
    """把已从内存盘嵌入的热文件迁到显存层（RAM→VRAM 内存拷贝，0 物理盘写）。

    仅当显存具备锁/硬链接能力且未超限；通过临时软链原子替换原软链，
    失败时原软链与内存副本保持可用。
    """
    if not isinstance(rec, dict) or rec.get("layer") != "ram":
        return False, "not_ram"
    src = rec.get("vram") or ""
    if not os.path.isfile(src):
        return False, "source_missing"
    vr = vram_root()
    root, lay, ok = target_layer_root(0.0, rec)
    if not ok or lay != "vram":
        return False, "vram_unavailable"
    dst = vram_path_for(path, vr)
    lim_files, lim_mib = hot_limits(vr, "vram")
    size_mib = float(rec.get("size") or 0) / 1048576.0
    if count_vram >= lim_files or used_vram + size_mib > lim_mib:
        return False, "vram_limit"
    if dry_run:
        return True, "dry_run"
    tmp = path + ".wb_relink_%d" % os.getpid()
    try:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
        if os.path.lexists(tmp):
            os.unlink(tmp)
        os.symlink(dst, tmp)
        os.replace(tmp, path)
        rec["vram"] = dst
        rec["layer"] = "vram"
        try:
            os.unlink(src)
        except OSError:
            pass
        return True, "ram->vram"
    except Exception as e:
        try:
            if os.path.lexists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        return False, repr(e)


def load_state(path=None):
    try:
        with open(path or state_path(), encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict):
            return {"files": {}}
        if not isinstance(d.get("files"), dict):
            d["files"] = {}
        return d
    except (OSError, ValueError):
        return {"files": {}}


def save_state(d, path=None):
    p = path or state_path()
    try:
        dp = os.path.dirname(p)
        os.makedirs(dp, exist_ok=True)
        # 清理历史进程中断残留的 tmp.<pid>（>120s 未改动，避免误删并发进程的活跃写）：
        # 否则 hot_io 这种 8MiB 小卷会被数 MB 残留堆积写满，导致状态永久无法落盘。
        prefix = os.path.basename(p) + ".tmp."
        now_t = time.time()
        try:
            for name in os.listdir(dp):
                if not name.startswith(prefix):
                    continue
                fp = os.path.join(dp, name)
                try:
                    if now_t - os.path.getmtime(fp) > 120.0:
                        os.unlink(fp)
                except OSError:
                    pass
        except OSError:
            pass
        tmp = p + ".tmp.%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, p)
        return True
    except OSError:
        return False


_DISCOVER_CACHE = {}


def _is_go_project_root(path):
    """Go 项目根：含 go.mod 且根下存在无后缀可执行二进制（go build 默认输出形态）。"""
    try:
        if not os.path.isfile(os.path.join(path, "go.mod")):
            return False
        with os.scandir(path) as it:
            for e in it:
                if (e.is_file(follow_symlinks=False) and "." not in e.name
                        and os.access(e.path, os.X_OK)):
                    with open(e.path, "rb") as f:
                        if f.read(4) in EXEC_MAGICS:
                            return True
    except OSError:
        pass
    return False


def discover_build_dirs(home=None, extra_roots=None, max_depth=7, max_dirs=64):
    """通用发现构建输出目录：扫描 home 下任意项目根，按 BUILD_DIR_NAMES 结构识别，0 硬编码项目名。

    目录发现结果按 (home, extra_roots) 缓存 45s（可调 WB_BUILD_HOT_DISCOVER_TTL），
    避免每 15s 全量遍历 home 造成持续 CPU 占用。
    """
    home = os.path.abspath(home or HOME)
    extra = tuple(os.path.abspath(r) for r in (extra_roots or []) if os.path.isdir(r))
    ttl = float(os.environ.get("WB_BUILD_HOT_DISCOVER_TTL", "45"))
    ckey = (home, extra, max_depth, max_dirs)
    now = time.time()
    hit = _DISCOVER_CACHE.get(ckey)
    if hit and ttl > 0 and now - hit[0] < ttl:
        return list(hit[1])
    roots = [home] + list(extra)
    out = []
    seen = set()
    # 直接用 scandir 迭代（不再 os.walk + relpath + 每目录 islink 多次 lstat）：
    # 4.9 万目录扫描从 ~0.7s 降到 ~0.25s，降低协调器 45s 周期 CPU 峰值。
    for root in roots:
        if not os.path.isdir(root):
            continue
        stack = [(root, 0)]
        while stack:
            dp, depth = stack.pop()
            if depth >= max_depth or len(out) >= max_dirs:
                continue
            try:
                with os.scandir(dp) as it:
                    entries = list(it)
            except OSError:
                continue
            subdirs = []
            for e in entries:
                n = e.name
                if n in SKIP_NAMES or n.endswith(BASENAME_SUFFIX) \
                        or n.endswith(".wb_direct_bak") or n.endswith(".wb_tier_bak"):
                    continue
                if n.startswith(".") and n not in BUILD_DIR_NAMES:
                    continue
                try:
                    if e.is_symlink() or not e.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                subdirs.append((e.path, depth + 1))
            for cp, cd in subdirs:
                if cd >= max_depth:
                    continue
                if (os.path.basename(cp) in BUILD_DIR_NAMES or _is_go_project_root(cp)) and cp not in seen:
                    seen.add(cp)
                    out.append(cp)
                stack.append((cp, cd))
    out = sorted(out)
    if ttl > 0:
        _DISCOVER_CACHE[ckey] = (now, list(out))
    return out


def is_build_artifact(path, imp=None, check_link=True):
    """仅允许可重建编译产物；源码/配置/数据库/凭据/PERSIST/READONLY 一律拒绝。

    保护正式可执行二进制：无后缀可执行文件（如 `go build -o wb2api` 的发布产物、
    `target/debug/<app>` 等）永不嵌入——一旦改为软链指向易失显存，显存重启即悬空，
    会导致应用无法启动（真实故障：wb2api 曾被嵌入后显存重启变损坏软链）。
    """
    low = os.path.abspath(path).replace("\\", "/").lower()
    if any(part in low for part in PROTECTED_PARTS):
        return False
    if BASENAME_SUFFIX in low or ".wb_direct_bak" in low or ".wb_tier_bak" in low:
        return False
    if low.endswith(PROTECTED_SUFFIXES):
        return False
    # 无后缀可执行二进制（魔数 Mach-O/ELF/PE）→ 直接拒绝嵌入，留物理盘。
    if os.path.basename(low).find(".") < 0:
        try:
            with open(path, "rb") as f:
                if f.read(4) in EXEC_MAGICS:
                    return False
        except OSError:
            pass
    suffix_ok = low.endswith(ARTIFACT_SUFFIXES)
    if not (suffix_ok or any(part in low for part in ARTIFACT_PARTS)):
        return False
    if check_link and os.path.islink(path):
        return False
    # 不再逐个打开文件嗅探内容：构建目录内后缀白名单/构建路径特征已足够判定为可重建产物，
    # 源码/配置/数据库/凭据/备份文件已由上面的路径与后缀规则一票否决；
    # 数千文件逐个 open 在安全扫描/沙箱下耗时可达数秒，会拖慢 15s 周期调度。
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
        # 首次发现：last_write 取文件真实 mtime，而非扫描时刻。否则任意大体积旧产物
        # 首次被扫到都会落入「大文件刚写入」判定 → 嵌入显存 → 空闲 30min 回写 → 再嵌入，
        # 形成冷文件周期性抖动占显存；真实刚刚写入（mtime 在 HOT_RECENT_SEC 内）仍会被判定为热。
        try:
            last_w = min(now, float(st.st_mtime))
        except (TypeError, ValueError, OSError):
            last_w = now
        state["files"][path] = {"baseline": path + BASENAME_SUFFIX, "vram": "",
                                "writes": 1, "bytes": sig[0], "last_write": last_w,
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
    """热文件判定：观测到多次改写，或大文件刚被写入（如增量编译会话的核心缓存）。"""
    now = time.time() if now is None else now
    if not isinstance(rec, dict):
        return False
    writes = int(rec.get("writes") or 0)
    age = now - float(rec.get("last_write") or 0)
    if writes >= HOT_WRITE_COUNT and age <= HOT_WINDOW_SEC:
        return True
    if (float(rec.get("size") or 0) >= HOT_RECENT_MIN_MIB * 1048576.0
            and age <= HOT_RECENT_SEC):
        return True
    return False


def is_idle(rec, now=None, idle_sec=IDLE_FLUSH_SEC):
    now = time.time() if now is None else now
    if not isinstance(rec, dict):
        return False
    return now - float(rec.get("last_write") or 0) >= idle_sec


# 活跃编译进程识别：只用于「调用编译时按需预热」——开机/重启程序无编译进程时绝不灌注历史缓存
BUILD_PROC_NAMES = frozenset((
    "cargo", "rustc", "rustdoc", "rust-lld",
    "go", "compile", "link", "asm",
    "gcc", "g++", "cc", "c++", "clang", "clang++", "clang-cl",
    "ld", "ld64", "lld", "lld-link", "ar", "libtool",
    "ninja", "make", "gmake", "cmake", "scons", "bazel", "buck2",
    "swiftc", "swift-frontend", "xcodebuild",
    "javac", "kotlinc", "gradle", "mvn", "dotnet", "msbuild",
    "tsc", "esbuild", "webpack", "rollup", "vite",
))
_BUILD_PROC_CACHE = {"ts": 0.0, "procs": []}
_LIBPROC = []


def _libproc():
    if _LIBPROC:
        return _LIBPROC[0]
    try:
        import ctypes
        lib = ctypes.CDLL("/usr/lib/libproc.dylib")
        lib.proc_listpids.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]
        lib.proc_listpids.restype = ctypes.c_int
        lib.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        lib.proc_pidpath.restype = ctypes.c_int
        lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64,
                                     ctypes.c_void_p, ctypes.c_int]
        lib.proc_pidinfo.restype = ctypes.c_int
        _LIBPROC.append(lib)
    except Exception:
        _LIBPROC.append(None)
    return _LIBPROC[0]


def _build_processes(now=None, ttl=2.0):
    """当前活跃的编译进程 [(pid, comm, cwd)]；无/不可用返回 []。"""
    now = time.time() if now is None else float(now)
    if now - float(_BUILD_PROC_CACHE["ts"] or 0) < ttl:
        return list(_BUILD_PROC_CACHE["procs"])
    out = []
    lib = _libproc()
    if lib is not None:
        try:
            import ctypes
            n = lib.proc_listpids(1, 0, None, 0)
            if n > 0:
                buf = (ctypes.c_uint32 * (n // 4 + 64))()
                got = lib.proc_listpids(1, 0, buf, ctypes.sizeof(buf))
                for i in range(max(0, got // 4)):
                    pid = buf[i]
                    if pid <= 0 or pid == os.getpid():
                        continue
                    pb = ctypes.create_string_buffer(4096)
                    if lib.proc_pidpath(pid, pb, 4096) <= 0:
                        continue
                    comm = pb.value.decode("utf-8", "ignore")
                    base = os.path.basename(comm)
                    if base not in BUILD_PROC_NAMES:
                        continue
                    cwd = ""
                    cb = (ctypes.c_ubyte * 4096)()
                    if lib.proc_pidinfo(pid, 9, 0, cb, ctypes.sizeof(cb)) > 0:
                        raw = bytes(cb)
                        seg = raw[152:].split(b"\0", 1)[0]
                        try:
                            cwd = seg.decode("utf-8", "ignore")
                        except Exception:
                            cwd = ""
                        if not cwd.startswith("/"):
                            cwd = ""
                    out.append((int(pid), base, cwd))
        except Exception:
            out = []
    _BUILD_PROC_CACHE.update({"ts": now, "procs": list(out)})
    return list(out)


def active_build_roots(roots, files=None, now=None):
    """存在活跃编译进程时返回其对应的构建根目录；无编译进程返回 []。

    编译进程 cwd 匹配：root 在 cwd 下（cargo 在项目根执行 → target 在 cwd 下）或
    cwd 在 root 下（编译子进程在 target 内）。cwd 不可用/不匹配时退回最近 180s 内
    有写入的根（仍要求存在编译进程）。绝不在无编译进程时预热历史缓存。
    """
    now = time.time() if now is None else float(now)
    roots = [os.path.abspath(r).rstrip("/") for r in (roots or []) if r]
    if not roots:
        return []
    procs = _build_processes(now=now)
    if not procs:
        return []
    home = os.path.abspath(HOME).rstrip("/")
    skip = {"/", "/Users", "/private", "/tmp", "/var", home, os.path.dirname(home)}
    cwds = []
    for _pid, _comm, cwd in procs:
        if not cwd:
            continue
        c = os.path.abspath(cwd).rstrip("/")
        if not c or c in skip:
            continue
        cwds.append(c)
    active = set()
    for cwd in cwds:
        # 只在 cwd 自身层级匹配：root 在 cwd 下（cargo 在项目根执行）或 cwd 在 root 下（编译子进程在 target 内）。
        # 一个项目根下可能有多个构建目录（target/dist/build，均为 cwd 的直接子目录）→ 全部视为活跃；
        # 若命中多个「非直接子目录」的 root，说明 cwd 是多个项目的公共父目录（如 WorkBuddy/），不据此全量预热。
        direct, deeper = [], []
        for r in roots:
            if r == cwd or cwd.startswith(r + "/"):
                direct.append(r)
            elif r.startswith(cwd + "/"):
                rel = r[len(cwd) + 1:]
                (direct if "/" not in rel else deeper).append(r)
        if direct:
            active.update(direct)
        elif len(deeper) == 1:
            active.add(deeper[0])
    if not active:
        cut = now - 180.0
        for path, rec in (files or {}).items():
            if not isinstance(rec, dict):
                continue
            if float(rec.get("last_write") or 0) < cut:
                continue
            ap = os.path.abspath(path)
            for r in roots:
                if ap == r or ap.startswith(r + "/"):
                    active.add(r)
    return sorted(active)


def prewarm_ok(rec, path, now=None, active_roots=None):
    """当前是否可把历史热编译产物预热常驻显存（按需：仅编译调用时）。

    依据：文件旁存在 .wb_baseline（此前已嵌入过 → 确认是热写产物），或写入次数达热阈值
    且最近 PREWARM_MAX_AGE_SEC 内仍有写入。active_roots 非 None 时要求 path 位于活跃
    编译根目录下（空列表 = 无编译活动 → 不预热）；预热后文件软链指向显存，下一次编译
    首次改写即直接落显存；显存丢失时已由 restore 从基线无写盘恢复。
    """
    if os.environ.get("WB_BUILD_HOT_PREWARM", "1") == "0":
        return False
    if not isinstance(rec, dict):
        return False
    if active_roots is not None:
        roots = [os.path.abspath(r).rstrip("/") for r in active_roots if r]
        if not roots:
            return False
        ap = os.path.abspath(path)
        if not any(ap == r or ap.startswith(r + "/") for r in roots):
            return False
    try:
        baseline = rec.get("baseline") or (path + BASENAME_SUFFIX)
        if os.path.isfile(baseline):
            return True
    except OSError:
        pass
    now = time.time() if now is None else float(now)
    age = now - float(rec.get("last_write") or 0)
    if age > PREWARM_MAX_AGE_SEC:
        return False
    if int(rec.get("writes") or 0) >= HOT_WRITE_COUNT:
        return True
    # 增量编译内在缓存：文件名本身即结构性热文件（每次编译原地改写），不依赖写入计数
    if os.path.basename(path) in HOT_CACHE_BASENAMES:
        return True
    return False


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
    rec["root"] = vroot
    if layer:
        rec["layer"] = layer
    rec["embedded_at"] = time.time()
    try:
        # baseline 是被 rename 保留下来的原物理文件（物理盘）；path 此刻已改为软链指向
        # 显存 target，realpath 会误判方向，必须用 baseline 判源卷
        _record_vb_paths(baseline, target, os.path.getsize(target), "build_hot:embed")
    except Exception:
        pass
    return True, "ok"


def flush(path, rec, dry_run=False, restore=False):
    """把与物理基线不同的内容写回硬盘（内容相同则 0 写盘）。

    restore=False（默认，空闲回写）：只把差异固化到物理基线，**保留显存副本与软链**，
    下次编译的改写仍直接落显存（频繁编译常驻显存，显存空闲时持续被利用）；
    restore=True（关机/退出 --flush）：额外恢复为物理文件，避免易失卷丢失后悬空。
    """
    target = rec.get("vram") or ""
    baseline = rec.get("baseline") or (path + BASENAME_SUFFIX)
    if not target or not os.path.isfile(target) or not os.path.isfile(baseline):
        return False, "missing_target_or_baseline"
    if not differs(target, baseline):
        if dry_run:
            return True, "same_dry_run"
        if not restore:
            return True, "same_no_write"
        try:
            if os.path.islink(path):
                os.unlink(path)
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
        if restore:
            if os.path.islink(path):
                os.unlink(path)
            os.rename(baseline, path)
            os.unlink(target)
        try:
            _record_vb_paths(target, baseline, os.path.getsize(baseline), "build_hot:flush")
        except Exception:
            pass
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
            if os.path.islink(path):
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


# ---------- 递归发现候选产物 ----------

def _dedupe_roots(roots):
    """去掉被其它根包含的子根（如 target 与 target/debug/incremental 同时发现），避免重复扫描。"""
    out = []
    for r in sorted(set(os.path.abspath(x) for x in (roots or []) if x), key=len):
        if any(r == p or r.startswith(p + os.sep) for p in out):
            continue
        out.append(r)
    return out


def _skip_dir_name(name):
    return (name in SKIP_NAMES or name.startswith(".")
            or name.endswith(BASENAME_SUFFIX) or name.endswith(".wb_direct_bak")
            or name.endswith(".wb_tier_bak") or name.endswith(".wb_tier_restore"))


def iter_build_artifacts(roots, max_files=4000, imp=None, seen_out=None):
    """递归枚举构建目录内的可重建产物（跳过软链目录/受管层/备份目录），产出 (path, stat)。"""
    count = 0
    for root in roots:
        if count >= max_files:
            break
        if not root or not os.path.isdir(root) or os.path.islink(root):
            continue
        stack = [root]
        while stack and count < max_files:
            dp = stack.pop()
            try:
                with os.scandir(dp) as it:
                    entries = list(it)
            except OSError:
                continue
            subdirs = []
            for e in entries:
                fn = e.name
                p = e.path
                try:
                    if e.is_symlink():
                        continue
                except OSError:
                    continue
                try:
                    if e.is_dir(follow_symlinks=False):
                        if not _skip_dir_name(fn):
                            subdirs.append(p)
                        continue
                    if not e.is_file(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                if fn.endswith(BASENAME_SUFFIX) or ".wb_" in fn:
                    continue
                if not is_build_artifact(p, imp=imp, check_link=False):
                    continue
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                count += 1
                if seen_out is not None:
                    seen_out.add(p)
                yield p, st
            if subdirs:
                stack.extend(reversed(subdirs))


def _refresh_embedded(rec, target, now):
    """已嵌入文件内容是否被改写（直接更新记录，不产生旁路 key）。

    内容变化发生在活跃窗口内（上次写入 ≤2 分钟）→ 刷新活跃时间，持续编译不回写；
    已空闲很久后才发现变化 → 保留原空闲计时，让本轮按差异回写落盘。
    """
    try:
        st = os.stat(target)
    except OSError:
        return False
    sig = list(_sig(st))
    prev = rec.get("sig") or [rec.get("size", 0), rec.get("mtime_ns", 0)]
    if sig != list(prev):
        last = float(rec.get("last_write") or 0)
        rec["writes"] = int(rec.get("writes") or 0) + 1
        if now - last <= ACTIVE_WINDOW_SEC:
            rec["last_write"] = now
        rec["size"], rec["mtime_ns"], rec["sig"] = sig[0], sig[1], sig
        return True
    return False


def tick(now=None, dry_run=False, home=None, extra_roots=None, vroot=None, state_file=None,
         imp=None, max_scan_files=12000, ram_volumes=None, active_roots=None,
         gc_orphans=False):
    """一轮文件级差异化调度。返回摘要 dict。绝不抛出。"""
    now = time.time() if now is None else now
    explicit_vroot = vroot is not None
    if vroot is None:
        vroot, layer = hot_root(ram_volumes)
    else:
        layer = "vram" if _is_vram_root(vroot) else "ram"
    st_path = state_file or state_path()
    state = load_state(st_path)
    files = state["files"]
    dirty = False
    imp = imp if imp is not None else _importance()
    active = hot_active(vroot, layer)
    # 实际目标层由 target_layer_root() 决定（优先显存）；hot_root() 选中的内存盘热层
    # 目录可能不存在，不能用它判断整体可用性，否则 prewarm 通道会被误关。
    target_available = active if explicit_vroot else target_layer_root(0.0, None, ram_volumes)[2]
    actions = []
    errors = []
    tick_files = 0
    tick_mib = 0.0
    used = {"ram": 0.0, "vram": 0.0}
    count = {"ram": 0, "vram": 0}

    # 1) 已嵌入文件的自愈、重嵌入与差异回写
    for path, rec in list(files.items()):
        if not isinstance(rec, dict):
            files.pop(path, None)
            dirty = True
            continue
        if not rec.get("vram"):
            continue  # 尚未嵌入：仅累计写入热度，不能清除记录
        target = rec["vram"]
        lay = rec.get("layer") or ("vram" if _is_vram_root(target) else "ram")
        if os.path.islink(path):
            if not os.path.exists(path):
                # 易失副本丢失/悬空：物理基线 rename 回原路径（0 写盘）。
                # 保留写入历史（不 pop 记录）：显存恢复/空闲时按历史热文件重新预热回填，
                # 避免一次显存重启就把热写知识清零、下次编译重新先写物理盘。
                ok, why = restore_on_missing(path, rec)
                (actions if ok else errors).append((path, "restore", why))
                if ok:
                    rec["vram"] = ""
                    rec["root"] = ""
                    rec.pop("layer", None)
                    rec.pop("flushed_sig", None)
                    try:
                        st = os.stat(path)
                        rec["size"], rec["mtime_ns"] = st.st_size, st.st_mtime_ns
                        rec["sig"] = list(_sig(st))
                    except OSError:
                        pass
                    rec["restored_at"] = now
                dirty = True
                continue
            if lay in used:
                used[lay] += float(rec.get("size") or 0) / 1048576.0
                count[lay] += 1
            # 文件正在被编译写入：刷新活跃时间，活跃期间绝不回写
            if _refresh_embedded(rec, target, now):
                dirty = True
            # 显存已具备本地锁/硬链接能力时，把旧版落在内存盘的副本迁往显存，释放真实内存
            if lay == "ram" and used["vram"] <= MAX_HOT_MIB and count["vram"] <= MAX_HOT_FILES:
                ok_m, why_m = migrate_to_vram(path, rec, used["vram"], count["vram"], dry_run=dry_run)
                if ok_m and not dry_run:
                    dirty = True
                    used["ram"] = max(0.0, used["ram"] - float(rec.get("size") or 0) / 1048576.0)
                    count["ram"] = max(0, count["ram"] - 1)
                    used["vram"] += float(rec.get("size") or 0) / 1048576.0
                    count["vram"] += 1
                    actions.append((path, "migrate", why_m))
                    continue
            if not is_idle(rec, now):
                continue
            if now - float(rec.get("last_write") or 0) >= IDLE_DEMOTE_SEC:
                # 长时间无写入（读多/冷）：差异写回物理基线并恢复物理文件，释放显存副本
                if dry_run:
                    actions.append((path, "demote", "dry_run"))
                    continue
                ok, why = flush(path, rec, dry_run=False, restore=True)
                (actions if ok else errors).append((path, "demote", why))
                if ok:
                    files.pop(path, None)
                    dirty = True
                    if lay in used:
                        used[lay] = max(0.0, used[lay] - float(rec.get("size") or 0) / 1048576.0)
                        count[lay] = max(0, count[lay] - 1)
                continue
            if rec.get("flushed_sig") == [rec.get("size"), rec.get("mtime_ns")]:
                continue  # 本轮空闲基线已同步，保留显存常驻不重复写盘
            if dry_run:
                actions.append((path, "flush", "dry_run"))
                continue
            ok, why = flush(path, rec, dry_run=False, restore=False)
            (actions if ok else errors).append((path, "flush", why))
            if ok:
                rec["flushed_sig"] = [rec.get("size"), rec.get("mtime_ns")]
                dirty = True
            continue
        # 路径不再是软链：编译工具以 rename 覆盖了软链（变成真实物理文件）
        if os.path.isfile(path) and os.path.isfile(rec.get("baseline") or (path + BASENAME_SUFFIX)):
            root = rec.get("root") or (vroot if explicit_vroot else None)
            if root and hot_active(root, lay):
                ok, why = embed(path, rec, vroot=root, dry_run=dry_run, layer=lay)
                (actions if ok else errors).append((path, "reembed", why))
                if ok and not dry_run:
                    dirty = True
                    try:
                        st = os.stat(path)
                        rec["size"], rec["mtime_ns"], rec["sig"] = st.st_size, st.st_mtime_ns, list(_sig(st))
                    except OSError:
                        pass
                if ok:
                    if lay in used:
                        used[lay] += float(rec.get("size") or 0) / 1048576.0
                        count[lay] += 1
                    continue
        # 无法重嵌入：以物理文件为准，结束追踪
        files.pop(path, None)
        dirty = True

    # 1b) 按需预热：仅在检测到活跃编译进程时，把对应构建根目录下的历史热文件放回显存
    #     （下一次编译首次改写直接经软链落显存，不先写物理盘）。开机/重启程序/空闲期间
    #     没有编译进程 → active_roots 为空 → 不灌注任何历史缓存，显存留给真实需要。
    #     按最近写入优先，受显存热层预算与单轮限额约束；不改变物理文件语义。
    try:
        roots = _dedupe_roots(discover_build_dirs(home=home, extra_roots=extra_roots))
    except Exception:
        roots = []
    if active_roots is None:
        try:
            active_roots = active_build_roots(roots, files=files, now=now)
        except Exception:
            active_roots = []
    else:
        active_roots = [os.path.abspath(r) for r in active_roots if r]
    seen = set()
    prewarm_n = 0
    if target_available and active_roots:
        try:
            pre_cands = []
            for path, rec in files.items():
                if not isinstance(rec, dict) or rec.get("vram"):
                    continue
                if not prewarm_ok(rec, path, now, active_roots=active_roots):
                    continue
                try:
                    if os.path.islink(path) or not os.path.isfile(path):
                        continue
                    st = os.stat(path)
                except OSError:
                    continue
                pre_cands.append((float(rec.get("last_write") or 0), path, rec, st))
            pre_cands.sort(key=lambda x: -x[0])
            for _lw, path, rec, st in pre_cands:
                if tick_files >= TICK_MAX_FILES:
                    break
                size_mib = st.st_size / 1048576.0
                if size_mib <= 0 or size_mib > MAX_FILE_MIB:
                    continue
                if not is_build_artifact(path, imp=imp, check_link=True):
                    continue
                if explicit_vroot:
                    root, lay, available = vroot, layer, active
                else:
                    root, lay, available = target_layer_root(size_mib, rec, ram_volumes)
                if not available or lay == "none" or not root:
                    continue
                lay_files, lay_mib = hot_limits(root, lay)
                if count[lay] >= lay_files or used[lay] + size_mib > lay_mib:
                    continue
                if lay == "vram" and size_mib > vram_room_mib():
                    continue  # 显存余量不足（高水位/其它消费者增长）时暂停预热，避免与驱逐互相抖动
                if tick_files > 0 and tick_mib + size_mib > TICK_MAX_MIB:
                    continue
                ok, why = embed(path, rec, vroot=root, dry_run=dry_run, layer=lay)
                (actions if ok else errors).append((path, "embed", why))
                if ok and not dry_run:
                    dirty = True
                    prewarm_n += 1
                    rec["last_write"] = max(float(rec.get("last_write") or 0), now)
                    count[lay] += 1
                    used[lay] += size_mib
                    tick_files += 1
                    tick_mib += size_mib
        except Exception as e:
            errors.append(("prewarm", repr(e)))

    # 2) 文件差异化：仅「变更过/刚写入」的热产物进易失层，未变更文件始终从物理盘读；
    #    小体积高频写→内存盘，其余（大体积/增量会话）→显存优先。
    scanned = 0
    try:
        for path, st in iter_build_artifacts(roots, max_files=max_scan_files, imp=imp, seen_out=seen):
            scanned += 1
            rec0 = files.get(path)
            if isinstance(rec0, dict) and rec0.get("vram"):
                continue
            had = path in files
            if record_writes(state, path, now=now, st=st) or not had:
                dirty = True
            rec = files.get(path)
            hot_now = is_hot(rec, now)
            if not hot_now and not prewarm_ok(rec, path, now, active_roots=active_roots):
                continue
            size_mib = st.st_size / 1048576.0
            if size_mib <= 0 or size_mib > MAX_FILE_MIB:
                continue
            if explicit_vroot:
                root, lay, available = vroot, layer, active
            else:
                root, lay, available = target_layer_root(size_mib, rec, ram_volumes)
            if not available or lay == "none" or not root:
                continue
            lay_files, lay_mib = hot_limits(root, lay)
            if count[lay] >= lay_files or used[lay] + size_mib > lay_mib:
                continue
            if tick_files >= TICK_MAX_FILES:
                continue
            # 单文件可大于单轮预算：每轮至少允许嵌入 1 个文件，避免大热文件（如 190MiB query-cache）
            # 因 tick_mib+size > TICK_MAX_MIB 永远无法嵌入、长期滞留物理盘
            if tick_files > 0 and tick_mib + size_mib > TICK_MAX_MIB:
                continue
            ok, why = embed(path, rec, vroot=root, dry_run=dry_run, layer=lay)
            (actions if ok else errors).append((path, "embed", why))
            if ok and not dry_run:
                dirty = True
                count[lay] += 1
                used[lay] += size_mib
                tick_files += 1
                tick_mib += size_mib
    except Exception as e:
        errors.append(("scan", repr(e)))

    # 3) 清理陈旧记录（未嵌入且 24h 未再被扫到 / 文件已不存在），避免状态无限膨胀
    stale_cut = now - 86400.0
    for path in list(files.keys()):
        rec = files.get(path)
        if not isinstance(rec, dict):
            files.pop(path, None)
            dirty = True
            continue
        if rec.get("vram"):
            continue
        if path not in seen or float(rec.get("last_write") or 0) < stale_cut:
            files.pop(path, None)
            dirty = True

    # 3b) 状态记录上限治理：防止 hot_io 等小卷被状态文件自身写满（账实分离根因之一）。
    if len(files) > MAX_STATE_RECORDS:
        stale = [(float(r.get("last_write") or 0), k) for k, r in files.items()
                 if isinstance(r, dict) and not r.get("vram")]
        stale.sort()
        for _lw, k in stale[:len(files) - MAX_STATE_RECORDS]:
            files.pop(k, None)
            dirty = True

    # 3c) 孤儿显存副本回收：显存卷内不在任何登记记录里、且超过 ORPHAN_TTL_SEC 无写入的
    # 文件（中断/账实分离遗留）→ 删除释放显存。积压期限量+冷却，避免 unlink 风暴打满单核。
    orphans = 0
    last_gc = float(state.get("last_orphan_gc") or 0.0)
    if (not dry_run and gc_orphans and ORPHAN_TTL_SEC > 0
            and ORPHAN_MAX_PER_TICK > 0 and now - last_gc >= ORPHAN_GC_INTERVAL_SEC):
        state["last_orphan_gc"] = now
        dirty = True
        vr = vram_root()
        try:
            registered = set()
            for rec in files.values():
                if isinstance(rec, dict) and rec.get("vram"):
                    registered.add(os.path.realpath(rec["vram"]))
            vroot_real = os.path.realpath(vr)
            if os.path.isdir(vroot_real) and vram_active(vr):
                now_t = time.time()
                for dp, _dns, fns in os.walk(vroot_real, followlinks=False):
                    for fn in fns:
                        p = os.path.join(dp, fn)
                        try:
                            st = os.lstat(p)
                            if not stat.S_ISREG(st.st_mode):
                                continue
                            if now_t - st.st_mtime < ORPHAN_TTL_SEC:
                                continue
                            if os.path.realpath(p) in registered:
                                continue
                            os.unlink(p)
                            orphans += 1
                            if orphans >= ORPHAN_MAX_PER_TICK:
                                break
                        except OSError:
                            continue
                    if orphans >= ORPHAN_MAX_PER_TICK:
                        break
        except Exception as e:
            errors.append(("orphan_gc", repr(e)))

    hot_count = count["ram"] + count["vram"]
    hot_used = used["ram"] + used["vram"]
    prewarmed = prewarm_n
    if not dry_run and dirty:
        save_state(state, st_path)
    return {"ts": now, "active": active, "layer": layer, "state_dirty": bool(dirty),
            "prewarmed": prewarmed,
            "layers": {"ram": {"files": count["ram"], "mib": round(used["ram"], 2)},
                       "vram": {"files": count["vram"], "mib": round(used["vram"], 2)}},
            "hot_files": hot_count, "hot_mib": round(hot_used, 2),
            "orphans_removed": orphans,
            "scanned": scanned, "actions": actions,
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
        ok, why = flush(path, rec, dry_run=False, restore=True)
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
