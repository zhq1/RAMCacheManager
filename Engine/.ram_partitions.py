#!/usr/bin/env python3
"""A 方案：每程序独立 ram:// 小卷 + 索引调度 + 临时借用/归还。

第 1 步范围：卷创建/卸载、软链迁移、跨卷借用与归还、分配计划。
现有共享卷路径不受影响；本模块通过 CLI 或后续守护接入使用。

索引文件：$RAM_HOME/partition_index.json（仅状态变化时写，几 KB，零高频写盘）。
卷挂载点：$RAM_HOME/Partitions/<safe_key>，避免 /Volumes 目录 root 权限问题。
"""
import argparse
import glob
import hashlib
import importlib.util
import json
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
RAM_HOME = os.environ.get("WB_RAM_HOME", os.path.join(os.path.expanduser("~"), "Library/Application Support/RAMCacheManager"))
PART_ROOT = os.path.join(RAM_HOME, "Partitions")
INDEX_PATH = os.path.join(RAM_HOME, "partition_index.json")
BACK_ROOT = os.path.join(RAM_HOME, "内存盘应用数据")
TIER_STEP_MIB = 8
MIN_VOL_MIB = 1
MAX_VOL_MIB = 16384
# 初始容量按多次历史学习值预创建：协调器每 5 分钟采样一次，样本 >= 6（约 30 分钟）才采信；
# 目标 = max(p90×1.35, 抗尖峰峰值×1.15, 2MiB)，向上取自适应档位；峰值超过 p90×1.5+8 的部分
# （历史一次性大文件/旧策略尖峰）截断，避免旧峰值永久撑大初始分配。
INIT_LEARN_MIN_SAMPLES = int(os.environ.get("WB_INIT_LEARN_MIN_SAMPLES", "6"))
INIT_P90_SAFETY = float(os.environ.get("WB_INIT_P90_SAFETY", "1.35"))
INIT_PEAK_SAFETY = float(os.environ.get("WB_INIT_PEAK_SAFETY", "1.15"))
INIT_PEAK_CAP_RATIO = float(os.environ.get("WB_INIT_PEAK_CAP_RATIO", "1.5"))
INIT_PEAK_CAP_EXTRA_MIB = float(os.environ.get("WB_INIT_PEAK_CAP_EXTRA_MIB", "8"))
INIT_FLOOR_MIB = float(os.environ.get("WB_INIT_FLOOR_MIB", "2"))


def _coord_state_path():
    p = os.environ.get("WB_RAM_COORD_STATE")
    if p:
        return p
    return os.path.join(RAM_HOME, "日志", "ram_coordinator.json")


_LEARNED_REC_CACHE = {"key": None, "data": None}


def learned_record(key):
    """读取协调器按卷学习的历史使用记录；文件缺失/损坏/字段非法返回 {}。

    按 (路径, mtime_ns, size) 缓存整表，避免每次 ensure 重复解析 JSON。
    """
    try:
        path = _coord_state_path()
        stt = os.stat(path)
        ck = (path, stt.st_mtime_ns, stt.st_size)
        c = _LEARNED_REC_CACHE
        if c["key"] != ck or c["data"] is None:
            with open(path, encoding="utf-8") as f:
                st = json.load(f)
            learned = st.get("learned") if isinstance(st, dict) else None
            c["key"] = ck
            c["data"] = learned if isinstance(learned, dict) else {}
        rec = (c["data"] or {}).get(key)
        return rec if isinstance(rec, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def learned_initial_mib(key, ceiling_mib=None, min_samples=None):
    """由多次历史学习值计算卷初始容量（MiB）；样本不足/无有效记录返回 0。

    key 可为 "part:system" 或短名 "system"。ceiling_mib>0 时结果不超过 ceiling_mib。
    """
    k = str(key or "")
    if not k:
        return 0
    if ":" not in k:
        k = "part:" + k
    rec = learned_record(k)
    if not rec:
        return 0
    need = INIT_LEARN_MIN_SAMPLES if min_samples is None else int(min_samples)
    try:
        samples = int(rec.get("samples") or 0)
        p90 = max(0.0, float(rec.get("p90") or 0.0))
        peak = max(0.0, float(rec.get("peak") or 0.0))
    except (TypeError, ValueError):
        return 0
    if samples < need or (p90 <= 0.0 and peak <= 0.0):
        return 0
    eff_peak = min(peak, p90 * INIT_PEAK_CAP_RATIO + INIT_PEAK_CAP_EXTRA_MIB)
    base = max(p90 * INIT_P90_SAFETY, eff_peak * INIT_PEAK_SAFETY, INIT_FLOOR_MIB)
    mib = int(adaptive_tier_mib(int(math.ceil(base))))
    mib = max(MIN_VOL_MIB, min(MAX_VOL_MIB, mib))
    # 编译热文件专用保留卷 hot_io 有最小工作集 8MiB（unified 自适应缩容亦保底 8MiB），
    # 学习值更小时不得把初始容量压到 8MiB 以下。
    if k in ("part:hot_io", "hot_io"):
        mib = max(mib, int(os.environ.get("WB_INIT_HOT_IO_FLOOR_MIB", "8")))
    if ceiling_mib is not None:
        try:
            ceiling = int(ceiling_mib)
        except (TypeError, ValueError):
            ceiling = 0
        if ceiling > 0:
            mib = min(mib, max(MIN_VOL_MIB, ceiling))
    return int(mib)
FREE_RESERVE_MIB = 1
# 主动扩容水位：不能等free<1MiB（97%满、应用已持有mmap fd无法在线换卷）才扩，
# 剩余低于「25%且至多8MiB」即提前右调；扩容后 30min 内禁止缩容，避免扩缩振荡。
AUTO_GROW_FREE_RATIO = float(os.environ.get("WB_RAM_AUTO_GROW_FREE_RATIO", "0.25"))
AUTO_GROW_MIN_FREE_MIB = float(os.environ.get("WB_RAM_AUTO_GROW_MIN_FREE_MIB", "8"))
SHRINK_AFTER_GROW_S = float(os.environ.get("WB_RAM_SHRINK_AFTER_GROW_S", "1800"))
_GROWN_AT = {}
# 自动切换策略：仅可再生缓存/日志目录纳入专有卷；登录态/聊天库/凭据永不在 TARGETS 内
APP_POLICIES = {
    "QQ": {"vol_key": "qq", "size_mib": 64},
    "WorkBuddy": {"vol_key": "workbuddy", "size_mib": 64},
}
DEV_RE = re.compile(r"/dev/disk\d+")
SHARED_MNT = os.environ.get("WB_RAM_MNT", "/Volumes/RAMcache")
FINDER_ROOT = os.environ.get("WB_RAM_FINDER_ROOT", os.path.join(os.path.expanduser("~"), "内存盘分卷"))
LOGICAL_ROOT = os.path.join(RAM_HOME, "逻辑卷")
SHRINK_THRESHOLD_RATIO = 0.40
SHRINK_HEADROOM_MIB = 1


_MOUNT_GUARD_CACHE = {"mtime": None, "mod": None}


def _mount_guard():
    """跨守护挂载/换卷互斥锁（非阻塞）。"""
    gp = os.path.join(HERE, ".ram_mount_guard.py")
    try:
        mt = os.path.getmtime(gp)
    except OSError:
        return None
    if _MOUNT_GUARD_CACHE["mod"] is None or _MOUNT_GUARD_CACHE["mtime"] != mt:
        sp = importlib.util.spec_from_file_location("wb_mount_guard", gp)
        mod = importlib.util.module_from_spec(sp)
        sp.loader.exec_module(mod)
        _MOUNT_GUARD_CACHE.update({"mtime": mt, "mod": mod})
    return _MOUNT_GUARD_CACHE["mod"]


def _mount_guard_base():
    return os.environ.get("WB_RAM_MOUNT_LOCK_DIR") or os.path.join(RAM_HOME, "日志")


def adaptive_step_mib(need, cap=None):
    """按需求自适应档位步长：小缓存 1MiB 起，逐级放宽到 TIER_STEP_MIB 上限。"""
    cap = cap if cap is not None else TIER_STEP_MIB
    n = max(0, int(need))
    if n <= 16:
        step = 1
    elif n <= 64:
        step = 2
    elif n <= 256:
        step = 4
    elif n <= 1024:
        step = 8
    else:
        step = 16
    return max(1, min(int(cap), step))


def adaptive_tier_mib(need, cap=None):
    n = max(0, int(need))
    if n <= 0:
        return 0
    step = adaptive_step_mib(n, cap)
    return ((n + step - 1) // step) * step
DISPLAY_LABELS = {
    "qq": "QQ",
    "workbuddy": "WorkBuddy",
    "system": "System",
    "system_wetype": "微信输入法",
    "safari": "Safari",
    "shared": "共享卷",
    "browser": "浏览器缓存",
}

# 测试可注入命令执行器：(argv, timeout) -> (rc, stdout, stderr)
RUN = None


def _run(argv, timeout=30):
    if RUN is not None:
        return RUN(argv, timeout)
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout or "", p.stderr or ""
    except Exception as e:
        return 1, "", str(e)


def safe_key(key):
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(key)).strip("._") or "app"


def index_path():
    return os.environ.get("WB_RAM_PARTITION_INDEX", INDEX_PATH)


def part_root():
    return os.environ.get("WB_RAM_PARTITION_ROOT", PART_ROOT)


def load_index(path=None):
    p = path or index_path()
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("volumes"), dict) and isinstance(d.get("targets"), dict):
            return d
    except (OSError, ValueError):
        pass
    return {"version": 1, "volumes": {}, "targets": {}}


def save_index(idx, path=None):
    p = path or index_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(idx, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, p)
    return True


def mount_path(key):
    return os.path.join(part_root(), safe_key(key))


def mounted_mib(mnt):
    if not mnt or not os.path.isdir(mnt):
        return 0.0
    try:
        st = os.statvfs(mnt)
        return st.f_frsize * st.f_blocks / 1048576.0
    except OSError:
        return 0.0


def free_mib(mnt):
    if not mnt or not os.path.isdir(mnt):
        return 0.0
    try:
        st = os.statvfs(mnt)
        return st.f_frsize * st.f_bavail / 1048576.0
    except OSError:
        return 0.0


def is_mounted(mnt):
    if not mnt or not os.path.isdir(mnt):
        return False
    rc, out, _ = _run(["/sbin/mount"], timeout=5)
    return rc == 0 and (" on " + mnt + " ") in out


def _parse_dev(out):
    m = DEV_RE.search(out or "")
    return m.group(0) if m else ""


def _mounted_of_dev(dev):
    rc, out, _ = _run(["/sbin/mount"], timeout=5)
    if rc != 0:
        return ""
    for line in out.splitlines():
        if line.startswith(dev + " on "):
            parts = line.split(" on ", 1)[1].split(" (", 1)
            return parts[0]
    return ""


def _dev_of_mount(mnt):
    """挂载点对应的设备节点（如 /dev/disk18）；找不到返回空串。"""
    rc, out, _ = _run(["/sbin/mount"], timeout=5)
    if rc != 0:
        return ""
    target = os.path.abspath(mnt)
    for line in out.splitlines():
        if " on " not in line:
            continue
        left, rest = line.split(" on ", 1)
        mp = rest.split(" (", 1)[0]
        if os.path.abspath(mp) == target:
            return left.strip()
    return ""


def _mark_no_index(mnt):
    """禁止 Spotlight/FSEvents 索引易失 RAM 卷：避免 mds/fseventsd 在内存盘写索引并长期持有句柄阻塞缩容。"""
    try:
        with open(os.path.join(mnt, ".metadata_never_index"), "wb"):
            pass
    except OSError:
        pass
    try:
        fsd = os.path.join(mnt, ".fseventsd")
        os.makedirs(fsd, exist_ok=True)
        with open(os.path.join(fsd, "no_log"), "wb"):
            pass
    except OSError:
        pass


def create_volume(key, size_mib, idx=None, label_prefix="WBPart"):
    """创建并挂载每程序独立 ram:// 小卷，登记索引。"""
    idx = idx if idx is not None else load_index()
    size = int(size_mib)
    if size <= 0 or size > MAX_VOL_MIB:
        return {"ok": False, "error": "invalid size_mib=%s" % size_mib}
    key = str(key)
    mnt = mount_path(key)
    if is_mounted(mnt):
        rec0 = (idx.get("volumes") or {}).get(key)
        if isinstance(rec0, dict) and rec0.get("status") == "active" and rec0.get("mount") == mnt:
            return {"ok": True, "volume": rec0, "already": True}
        # 孤儿挂载（卷已挂载但索引被并发写覆盖/旧版本残留）：识别设备并接管登记，
        # 不重复创建、不丢卷内数据；避免每次扩容都报 volume already mounted 卡死
        dev0 = _dev_of_mount(mnt)
        if dev0:
            try:
                stv = os.statvfs(mnt)
                real_size = int(round(stv.f_blocks * stv.f_frsize / 1048576.0)) or size
            except OSError:
                real_size = size
            rec = {"key": key, "dev": dev0, "mount": mnt, "size_mib": real_size,
                   "created_at": int(time.time()), "status": "active", "adopted": True}
            idx.setdefault("volumes", {})[key] = rec
            save_index(idx)
            return {"ok": True, "volume": rec, "adopted": True}
        return {"ok": False, "error": "volume already mounted", "key": key, "mount": mnt}
    os.makedirs(part_root(), exist_ok=True)
    os.makedirs(mnt, exist_ok=True)
    sectors = size * 2048
    label = (label_prefix + "_" + safe_key(key))[:27]
    dev = ""
    for _ in range(2):
        rc, out, err = _run(["/usr/bin/hdiutil", "attach", "-nomount", "ram://%d" % sectors], timeout=30)
        dev = _parse_dev(out)
        if dev:
            break
    if not dev:
        return {"ok": False, "error": "hdiutil attach failed: %s" % (err or out or "").strip()[:160]}
    rc, _, err = _run(["/usr/sbin/diskutil", "eraseVolume", "HFS+", label, dev], timeout=60)
    if rc != 0:
        _run(["/usr/bin/hdiutil", "detach", dev], timeout=20)
        return {"ok": False, "error": "eraseVolume failed: %s" % (err or "").strip()[:160]}
    auto_mnt = _mounted_of_dev(dev)
    if auto_mnt and auto_mnt != mnt:
        _run(["/sbin/umount", auto_mnt], timeout=10)
    rc, _, err = _run(["/sbin/mount", "-t", "hfs", "-o", "nobrowse,noowners", dev, mnt], timeout=15)
    if rc != 0 or not is_mounted(mnt):
        # 部分环境 eraseVolume 后已挂好且 umount 失败：尝试在线 remount
        rc2, _, _ = _run(["/sbin/mount", "-u", "-o", "nobrowse,noowners", mnt], timeout=10)
        if not is_mounted(mnt):
            # 关键校验：未真正挂到目标挂载点时绝不返回成功，否则调用方会把数据写进物理目录
            auto2 = _mounted_of_dev(dev)
            if auto2 and auto2 != mnt:
                _run(["/sbin/umount", auto2], timeout=10)
            _run(["/usr/bin/hdiutil", "detach", dev], timeout=20)
            return {"ok": False, "error": "mount failed: %s" % (err or "").strip()[:160]}
    _mark_no_index(mnt)
    rec = {"key": key, "dev": dev, "mount": mnt, "size_mib": size,
           "created_at": int(time.time()), "status": "active"}
    idx["volumes"][key] = rec
    save_index(idx)
    sync_finder_root(idx)
    return {"ok": True, "volume": rec}


def detach_volume(key, idx=None, force=False):
    """卸载独立小卷；存在指向该卷的活跃软链时拒绝，防止悬空。"""
    if key == "hot_io":
        return {"ok": False, "error": "reserved hot_io volume", "key": key}
    idx = idx if idx is not None else load_index()
    rec = idx["volumes"].get(key)
    if not rec:
        return {"ok": False, "error": "unknown volume", "key": key}
    mnt = rec["mount"]
    if not force:
        active = [tk for tk, t in idx["targets"].items()
                  if t.get("vol_key") == key and t.get("src") and os.path.islink(t["src"])]
        if active:
            return {"ok": False, "error": "active symlinks", "targets": active}
    if is_mounted(mnt):
        # 清理跨文件系统搬迁遗留的 .Trashes（含已删除缓存），减少无谓 RAM 占用
        trash = os.path.join(mnt, ".Trashes")
        if os.path.isdir(trash):
            shutil.rmtree(trash, ignore_errors=True)
        rc, _, err = _run(["/usr/bin/hdiutil", "detach", rec["dev"]], timeout=30)
        if rc != 0:
            rc, _, err = _run(["/sbin/umount", mnt], timeout=15)
        if rc != 0:
            return {"ok": False, "error": "detach failed: %s" % (err or "").strip()[:160]}
    rec["status"] = "released"
    idx["volumes"][key] = rec
    save_index(idx)
    sync_finder_root(idx)
    return {"ok": True, "key": key}


_FS_NOISE = frozenset((".TemporaryItems", ".Trashes", ".fseventsd",
                       ".DS_Store", ".Spotlight-V100"))


def _merge_move(src_path, dst_path):
    """移动目录/文件，同名目录递归合并，避免 shutil.move 嵌套。"""
    if (os.path.isdir(src_path) and not os.path.islink(src_path)
            and os.path.isdir(dst_path) and not os.path.islink(dst_path)):
        try:
            names = os.listdir(src_path)
        except OSError:
            return
        for name in names:
            if name in _FS_NOISE:
                continue
            _merge_move(os.path.join(src_path, name), os.path.join(dst_path, name))
        os.rmdir(src_path)
        return
    if os.path.lexists(dst_path):
        if os.path.isdir(dst_path) and not os.path.islink(dst_path):
            shutil.rmtree(dst_path)
        else:
            os.unlink(dst_path)
    shutil.move(src_path, dst_path)


def _resumable_dest(dest, tkey, src, idx):
    """判断非空 dest 是否为本系统托管、且仅含 src 对应残留的中断迁移目录。

    只要 dest 位于 part_root() 下、递归相对路径集合与类型均与 src 匹配（无未知外来内容），
    即使尚未登记到 idx["targets"]（中断的首次迁移）也允许续传。
    """
    if not _under(dest, [part_root()]):
        return False

    def _subset(src_dir, dst_dir):
        try:
            src_names = set(os.listdir(src_dir))
            dst_names = {n for n in os.listdir(dst_dir) if n not in _FS_NOISE}
        except OSError:
            return False
        if not dst_names.issubset(src_names):
            return False
        for name in dst_names:
            sp, dp = os.path.join(src_dir, name), os.path.join(dst_dir, name)
            try:
                ss, ds = os.lstat(sp), os.lstat(dp)
            except OSError:
                return False
            sk, dk = stat.S_IFMT(ss.st_mode), stat.S_IFMT(ds.st_mode)
            if sk != dk:
                return False
            if sk == stat.S_IFDIR:
                if not _subset(sp, dp):
                    return False
            elif sk == stat.S_IFLNK:
                try:
                    if os.readlink(sp) != os.readlink(dp):
                        return False
                except OSError:
                    return False
        return True

    return _subset(src, dest)


def _merge_move_preserve_newer(src_path, dst_path):
    """迁移续传合并：先校验类型，dest 更新者保留，同秒同大小保留两侧冲突副本。"""
    if not os.path.lexists(src_path):
        return
    if not os.path.lexists(dst_path):
        _merge_move(src_path, dst_path)
        return
    try:
        ss, ds = os.lstat(src_path), os.lstat(dst_path)
    except OSError:
        return
    sk, dk = stat.S_IFMT(ss.st_mode), stat.S_IFMT(ds.st_mode)
    if sk != dk:
        # 类型不匹配（dir/file/symlink）：绝不调用 rmtree/_merge_move 删除任一侧
        return
    if sk == stat.S_IFDIR:
        try:
            names = os.listdir(src_path)
        except OSError:
            return
        for name in names:
            if name in _FS_NOISE:
                continue
            _merge_move_preserve_newer(os.path.join(src_path, name),
                                       os.path.join(dst_path, name))
        try:
            os.rmdir(src_path)
        except OSError:
            pass
        return
    # 叶子分支：仅处理同类型的普通文件或符号链接
    if sk == stat.S_IFLNK:
        try:
            same_target = os.readlink(src_path) == os.readlink(dst_path)
        except OSError:
            return
        if same_target:
            try:
                os.unlink(src_path)
            except OSError:
                pass
            return
        newer = ss.st_mtime > ds.st_mtime
    else:
        newer = (ss.st_mtime > ds.st_mtime or
                 (ss.st_mtime == ds.st_mtime and ss.st_size > ds.st_size))
    if ss.st_mtime == ds.st_mtime and ss.st_size == ds.st_size:
        # 同秒同大小：保留两侧，将 src 移到同目录 *.conflict 副本，绝不静默删除
        cand = src_path + ".conflict"
        n = 1
        while os.path.lexists(cand):
            cand = "%s.conflict.%d" % (src_path, n)
            n += 1
        try:
            shutil.move(src_path, cand)
        except (OSError, shutil.Error):
            pass
        return
    if newer:
        _merge_move(src_path, dst_path)
    else:
        # dest 已是较新版本，仅清理 src 的旧副本
        try:
            os.unlink(src_path)
        except OSError:
            pass


def _merge_copy(src_path, dst_path):
    """RAM→RAM 严格复制；任何文件失败都必须抛出，调用方不得卸载唯一完整副本。"""
    _merge_copy_inner(src_path, dst_path)


def _merge_copy_inner(src_path, dst_path):
    if os.path.islink(src_path):
        if os.path.lexists(dst_path):
            os.unlink(dst_path)
        os.symlink(os.readlink(src_path), dst_path)
        return
    if os.path.isdir(src_path):
        # HFS 系统隐藏目录（.TemporaryItems 等）对普通用户不可读，显式跳过；
        # 不依赖 shutil.copytree 的 ignore 回调，避免递归进入时 PermissionError 中断整个切换。
        os.makedirs(dst_path, exist_ok=True)
        names = os.listdir(src_path)
        for name in names:
            if name in _FS_NOISE:
                continue
            _merge_copy(os.path.join(src_path, name), os.path.join(dst_path, name))
        return
    shutil.copy2(src_path, dst_path)


def _tree_mib(path, cap_mib=None):
    if not os.path.isdir(path):
        return 0.0
    total = 0
    cap_bytes = cap_mib * 1048576.0 if cap_mib is not None else None
    for dp, dirs, fn in os.walk(path, followlinks=False):
        dirs[:] = [d for d in dirs if d not in _FS_NOISE]
        for name in fn:
            p = os.path.join(dp, name)
            try:
                total += os.lstat(p).st_size
            except OSError:
                pass
            if cap_bytes is not None and total >= cap_bytes:
                return cap_bytes
    return total / 1048576.0


def _relink(src, dest):
    if os.path.islink(src):
        os.unlink(src)
    elif os.path.exists(src):
        raise OSError("source directory still exists: %s" % src)
    os.symlink(dest, src)


def _do_migrate(t, vol_key, dest, idx, src_override=None):
    """迁移到显式目标路径，并把原路径替换为软链。"""
    tkey = str(t["key"])
    src = src_override or t["src"]
    backing = t.get("backing") or os.path.join(BACK_ROOT, tkey)
    if os.path.islink(src):
        rp = os.path.realpath(src)
        if rp == os.path.realpath(dest):
            return {"ok": True, "already_linked": True, "src": src, "dest": dest, "vol_key": vol_key}
        if rp != os.path.realpath(backing) or not os.path.isdir(backing):
            # 跨独立卷/共享卷调度：RAM→RAM 直接搬运，零真实磁盘写入
            roots = (part_root(), os.environ.get("WB_RAM_MNT", SHARED_MNT))
            if any(_under(rp, [r]) for r in roots if r):
                return _move_linked_dir(t, vol_key, dest, rp, idx)
            return {"ok": False, "error": "external symlink refused", "src": src, "target": rp}
        actual = backing  # 已回退到物理 backing 的托管软链
    else:
        actual = src
    if not os.path.isdir(actual):
        return {"ok": False, "error": "source missing", "src": actual}
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    if os.path.isdir(dest) and os.listdir(dest):
        if not _resumable_dest(dest, tkey, actual, idx):
            return {"ok": False, "error": "destination not empty", "dest": dest}
        # 托管目标中断迁移残留：逐 entry 续传合并且不覆盖 dest 中更新的文件
        for entry in os.listdir(actual):
            _merge_move_preserve_newer(os.path.join(actual, entry), os.path.join(dest, entry))
    else:
        os.makedirs(dest, exist_ok=True)
        for entry in os.listdir(actual):
            _merge_move(os.path.join(actual, entry), os.path.join(dest, entry))
    # 同秒同大小冲突会在 src 留下 *.conflict 副本，使 os.rmdir 失败、
    # _relink 抛 OSError 中断整轮切换。冲突副本不丢数据：移入 dest 下独立
    # .conflicts 子目录，令 src 可清空；未知外来残留仍让 _relink 拒绝改链。
    if os.path.isdir(actual) and os.path.realpath(actual) != os.path.realpath(dest):
        conflicts = [n for n in os.listdir(actual)
                     if ".conflict" in n and os.path.lexists(os.path.join(actual, n))]
        if conflicts:
            cdir = os.path.join(dest, ".conflicts")
            try:
                os.makedirs(cdir, exist_ok=True)
                for name in conflicts:
                    srcp = os.path.join(actual, name)
                    dstp = os.path.join(cdir, name)
                    n = 1
                    while os.path.lexists(dstp):
                        dstp = os.path.join(cdir, "%s.%d" % (name, n))
                        n += 1
                    shutil.move(srcp, dstp)
            except (OSError, shutil.Error):
                pass
    if os.path.isdir(actual) and not os.listdir(actual):
        try:
            os.rmdir(actual)
        except OSError:
            pass
    _relink(src, dest)
    entry = {"src": src, "dest": dest, "vol_key": vol_key, "app_key": t.get("app") or vol_key,
             "name": t.get("name") or tkey, "size_mib": round(_tree_mib(dest), 2),
             "borrowed_from": None, "ts": int(time.time())}
    idx["targets"][tkey] = entry
    save_index(idx)
    return {"ok": True, "src": src, "dest": dest, "vol_key": vol_key, "size_mib": entry["size_mib"]}


def migrate_target(t, vol_key, idx=None, src_override=None):
    """把单个目标目录迁移到程序专有卷，并把原路径替换成指向该卷的软链。"""
    idx = idx if idx is not None else load_index()
    rec = idx["volumes"].get(vol_key)
    if not rec or rec.get("status") != "active" or not is_mounted(rec["mount"]):
        return {"ok": False, "error": "volume not active", "vol_key": vol_key}
    dest = os.path.join(rec["mount"], str(t["key"]))
    return _do_migrate(t, vol_key, dest, idx, src_override=src_override)


def borrow_target(t, donor_key, idx=None, src_override=None):
    """专有卷空间不足时临时借用其它卷的空闲空间，并在索引中标记来源。"""
    idx = idx if idx is not None else load_index()
    rec = idx["volumes"].get(donor_key)
    if not rec or rec.get("status") != "active" or not is_mounted(rec["mount"]):
        return {"ok": False, "error": "donor volume not active", "donor": donor_key}
    tkey = str(t["key"])
    existing = idx["targets"].get(tkey) or {}
    if existing.get("borrowed_from"):
        return {"ok": False, "error": "already borrowed", "donor": existing["borrowed_from"]}
    app_key = safe_key(t.get("app") or existing.get("app_key") or "app")
    dest = os.path.join(rec["mount"], "_borrow", app_key, tkey)
    r = _do_migrate(t, donor_key, dest, idx, src_override=src_override)
    if not r.get("ok"):
        return r
    e = idx["targets"][tkey]
    e["borrowed_from"] = donor_key
    app_name = t.get("app") or ""
    owner = (policies(idx).get(app_name) or {}).get("vol_key")
    if not owner:
        cand = existing.get("owner_key") or existing.get("vol_key")
        owner = cand if cand and cand not in (donor_key, "shared") else safe_key(app_name or donor_key)
    e["owner_key"] = owner
    save_index(idx)
    return {"ok": True, "src": e["src"], "dest": dest, "borrowed_from": donor_key,
            "size_mib": e["size_mib"]}


def return_borrowed(tkey, idx=None):
    """目标专有卷就绪后，把借用的目录搬回对应项目专有卷，清除借用标记。"""
    idx = idx if idx is not None else load_index()
    e = idx["targets"].get(tkey)
    if not e:
        return {"ok": False, "error": "unknown target", "key": tkey}
    if not e.get("borrowed_from"):
        return {"ok": True, "already_owned": True}
    owner = e.get("owner_key") or e.get("app_key")
    rec = idx["volumes"].get(owner)
    if not rec or rec.get("status") != "active" or not is_mounted(rec["mount"]):
        return {"ok": False, "error": "owner volume not ready", "owner": owner}
    need = e.get("size_mib", 0)
    # 归还后须留出足够余量，避免「刚借出又归还」的 30s 周期振荡
    if free_mib(rec["mount"]) < need + 32:
        return {"ok": False, "error": "owner volume lacks space", "need_mib": need,
                "free_mib": round(free_mib(rec["mount"]), 2)}
    dest = os.path.join(rec["mount"], tkey)
    os.makedirs(dest, exist_ok=True)
    for entry in os.listdir(e["dest"]):
        _merge_move(os.path.join(e["dest"], entry), os.path.join(dest, entry))
    # 归还后清理空壳：仅删除空目录，绝不 rmtree 同一应用其它借用目标
    try:
        old_dest = e["dest"]
        if old_dest and os.path.isdir(old_dest) and not os.listdir(old_dest):
            os.rmdir(old_dest)
        parent = os.path.dirname(old_dest)
        if parent and os.path.isdir(parent) and not os.listdir(parent):
            os.rmdir(parent)
        grand = os.path.dirname(parent)
        if grand and os.path.basename(grand) == "_borrow" and os.path.isdir(grand) \
                and not os.listdir(grand):
            os.rmdir(grand)
    except OSError:
        pass
    _relink(e["src"], dest)
    e.update({"dest": dest, "vol_key": owner, "borrowed_from": None,
              "size_mib": round(_tree_mib(dest), 2), "ts": int(time.time())})
    save_index(idx)
    return {"ok": True, "src": e["src"], "dest": dest, "vol_key": owner}


def allocate_plan(items, volumes, reserve_mib=16):
    """索引式调度：优先放入专有卷，不足时选剩余空间最大的卷临时借用。

    items: [{key, app_key, size_mib}]
    volumes: {key: free_mib}
    返回 {key: {vol_key, borrowed_from, size_mib}}
    """
    free = {k: max(0.0, float(v)) for k, v in volumes.items()}
    out = {}
    for it in sorted(items, key=lambda x: -float(x.get("size_mib", 0))):
        key = str(it["key"])
        app = str(it.get("app_key") or key)
        need = float(it.get("size_mib") or 0)
        own = app if app in free else key
        if own in free and free[own] >= need + reserve_mib:
            free[own] -= need
            out[key] = {"vol_key": own, "borrowed_from": None, "size_mib": need}
            continue
        donors = [(v, k) for k, v in free.items() if k != own and v >= need + reserve_mib]
        if donors:
            _, donor = max(donors)
            free[donor] -= need
            out[key] = {"vol_key": donor, "borrowed_from": donor, "size_mib": need}
            continue
        out[key] = {"vol_key": None, "borrowed_from": None, "size_mib": need, "deferred": True}
    return out


def _cleanup_resize_tmp(mnt):
    """清理 __resize 临时卷与目录残留（仅位于 part_root 下、未登记索引的临时副本）。"""
    try:
        root = os.path.realpath(part_root())
        target = os.path.realpath(mnt)
        if not (target != root and target.startswith(root + os.sep)
                and os.path.basename(target).endswith("__resize")):
            return False
        if is_mounted(mnt):
            rc, out, _ = _run(["/sbin/mount"], timeout=5)
            dev = ""
            if rc == 0:
                for line in (out or "").splitlines():
                    parts = line.split(" on ", 1)
                    if len(parts) == 2 and os.path.realpath(parts[1]) == target:
                        dev = parts[0]
                        break
            _run(["/sbin/umount", mnt], timeout=15)
            if dev:
                _run(["/usr/bin/hdiutil", "detach", dev], timeout=20)
        if is_mounted(mnt):
            return False
        if os.path.isdir(mnt):
            shutil.rmtree(mnt)
        return True
    except OSError:
        return False


_ORPHAN_NOISE = frozenset((".DS_Store", ".fseventsd", ".TemporaryItems", ".Trashes"))


def reclaim_orphan_ram_images(idx=None, dry_run=False):
    """回收扩容失败遗留的 ram:// 映像（含已挂载的空 __resize 临时卷），释放真实物理内存。

    仅处理 hdiutil info 中 image-path=ram://、不在当前索引中的 /dev/diskN；
    已挂载者须为 __resize 临时挂载点且目录内无业务数据，避免触碰其它程序映像。
    """
    idx = idx if idx is not None else load_index()
    in_use = {str(v.get("dev") or "") for v in idx["volumes"].values()
              if v.get("status") == "active"}
    in_use_mounts = {str(v.get("mount") or "") for v in idx["volumes"].values()
                     if v.get("status") == "active"}
    rc, out, _ = _run(["/usr/bin/hdiutil", "info"], timeout=15)
    if rc != 0 or not out:
        return {"ok": False, "error": "hdiutil info failed", "ejected": []}
    ejected = []
    for block in out.split("=" * 20):
        if "image-path" not in block or "ram://" not in block:
            continue
        dev = ""
        mount_point = ""
        blocks = 0
        for line in block.splitlines():
            s = line.strip()
            if s.startswith("/dev/disk"):
                parts = s.split()
                if parts:
                    dev = parts[0]
                    mount_point = parts[1] if len(parts) > 1 else ""
            elif s.startswith("blockcount"):
                try:
                    blocks = int(s.split(":", 1)[1].strip())
                except ValueError:
                    pass
        if mount_point:
            # 已挂载者仅允许清理不在索引中的空 __resize 临时副本，或 Partitions/ 下历史遗留空卷
            in_managed = os.path.realpath(mount_point).startswith(
                os.path.realpath(PART_ROOT) + os.sep)
            if (not ("__resize" in os.path.basename(mount_point) or in_managed)
                    or mount_point in in_use_mounts):
                continue
            try:
                names = set(os.listdir(mount_point)) if os.path.isdir(mount_point) else set()
            except OSError:
                continue
            if names - _ORPHAN_NOISE:
                continue
        if not dev or dev in in_use or blocks <= 0:
            continue
        mib = blocks / 2048.0
        if mib < MIN_VOL_MIB or mib > MAX_VOL_MIB * 2 or mib != int(mib):
            continue
        if dry_run:
            ejected.append({"dev": dev, "mib": mib, "dry_run": True})
            continue
        d, _, _ = _run(["/usr/bin/hdiutil", "detach", dev], timeout=20)
        if d == 0:
            ejected.append({"dev": dev, "mib": mib})
    return {"ok": True, "ejected": ejected, "freed_mib": round(sum(x["mib"] for x in ejected), 1)}


def _discard_resize_volume(rec, idx, tmp_key):
    """清理未接管原挂载点的临时卷；不删除索引中的原卷。"""
    if not rec:
        return
    mnt, dev = rec.get("mount") or "", rec.get("dev") or ""
    if mnt and is_mounted(mnt):
        _run(["/sbin/umount", mnt], timeout=15)
    if dev:
        _run(["/usr/bin/hdiutil", "detach", dev], timeout=20)
    idx["volumes"].pop(tmp_key, None)
    save_index(idx)
    if mnt:
        _cleanup_resize_tmp(mnt)


def _restore_old_mount(old, idx):
    """旧卷已 detach 后重新挂回原路径；失败时保留旧记录供下轮自愈。"""
    mnt = old.get("mount") or ""
    try:
        os.makedirs(mnt, exist_ok=True)
    except OSError:
        return False
    rc, _, _ = _run(["/sbin/mount", "-t", "hfs", "-o", "nobrowse,noowners", old.get("dev") or "", mnt], timeout=15)
    if rc == 0 or is_mounted(mnt):
        old["status"] = "active"
        idx["volumes"][old["key"]] = old
        save_index(idx)
        return True
    return False


def _resize_volume_impl(key, new_size_mib, idx=None):
    """独立卷在线换卷实现：严格复制→切换挂载点；任一步失败都优先恢复旧卷。"""
    idx = idx if idx is not None else load_index()
    old = idx["volumes"].get(key)
    if not old or old.get("status") != "active" or not is_mounted(old["mount"]):
        return {"ok": False, "error": "volume not active", "key": key}
    new_size = int(new_size_mib)
    old_size = int(old.get("size_mib") or 0)
    used_mib = max(0.0, old_size - free_mib(old["mount"]))
    if new_size < used_mib + FREE_RESERVE_MIB:
        return {"ok": False, "error": "new size below used data plus reserve", "key": key,
                "used_mib": round(used_mib, 2), "requested_mib": new_size}
    tmp_key = safe_key(key) + "__resize"
    stale = idx["volumes"].get(tmp_key)
    if stale:
        _discard_resize_volume(stale, idx, tmp_key)
    _cleanup_resize_tmp(mount_path(tmp_key))
    r = create_volume(tmp_key, new_size, idx)
    if not r.get("ok"):
        return r
    new = idx["volumes"][tmp_key]
    new.update({"status": "staging", "resize_of": key, "app": old.get("app") or key})
    save_index(idx)
    old_mnt, new_mnt = old["mount"], new["mount"]
    if not is_mounted(new_mnt):
        # 临时卷未落在预期挂载点：立即回收，绝不在物理目录里复制数据
        _discard_resize_volume(new, idx, tmp_key)
        return {"ok": False, "error": "resize staging not mounted: %s" % new_mnt, "key": key}
    try:
        for entry in os.listdir(old_mnt):
            if entry in _FS_NOISE:
                continue
            _merge_copy(os.path.join(old_mnt, entry), os.path.join(new_mnt, entry))
    except OSError as e:
        _discard_resize_volume(new, idx, tmp_key)
        return {"ok": False, "error": "copy failed: %s" % e, "key": key}

    # 先只 umount 旧卷、保留旧设备用于失败回滚；新卷接管挂载点成功后再 detach 旧设备。
    # （旧实现调用 detach_volume 会拒绝保留卷 hot_io，且 detach 后无法回滚挂回旧设备）
    trash = os.path.join(old_mnt, ".Trashes")
    if os.path.isdir(trash):
        shutil.rmtree(trash, ignore_errors=True)
    rc, _, err = _run(["/sbin/umount", old_mnt], timeout=20)
    if rc != 0:
        _discard_resize_volume(new, idx, tmp_key)
        return {"ok": False, "error": "old umount failed: %s" % ((err or "").strip()[:160])}
    rc, _, err = _run(["/sbin/umount", new_mnt], timeout=15)
    if rc != 0:
        if not _restore_old_mount(old, idx):
            return {"ok": False, "error": "tmp umount failed and old rollback failed: %s" % err}
        _discard_resize_volume(new, idx, tmp_key)
        return {"ok": False, "error": "tmp umount failed: %s" % err}
    # 直接在新设备上挂载回原挂载点：无需删除/改名目录（mount 可覆盖有残留文件的目录），
    # 失败时旧设备仍在、可直接挂回，数据零丢失。
    rc, _, err = _run(["/sbin/mount", "-t", "hfs", "-o", "nobrowse,noowners", new["dev"], old_mnt], timeout=15)
    if rc != 0 and not is_mounted(old_mnt):
        if not _restore_old_mount(old, idx):
            return {"ok": False, "error": "remount failed and old rollback failed: %s" % err,
                    "recovery_required": True}
        _discard_resize_volume(new, idx, tmp_key)
        return {"ok": False, "error": "remount failed: %s" % err}
    # 新卷已在原挂载点生效：释放旧 ram 设备（保留卷 hot_io 也必须在换卷后释放旧设备）
    old_dev = old.get("dev") or ""
    if old_dev:
        _run(["/usr/bin/hdiutil", "detach", old_dev, "-force"], timeout=20)
    idx["volumes"].pop(key, None)
    idx["volumes"].pop(tmp_key, None)
    new["key"] = key
    new["mount"] = old_mnt
    new["status"] = "active"
    new.pop("resize_of", None)
    new["app"] = old.get("app") or key
    idx["volumes"][key] = new
    save_index(idx)
    _cleanup_resize_tmp(new_mnt)
    sync_finder_root(idx)
    return {"ok": True, "volume": new, "old_size_mib": old["size_mib"]}



def resize_volume(key, new_size_mib, idx=None):
    """独立卷在线换卷（带跨守护互斥锁，防止并发 hdiutil/umount 造成系统卡顿）。"""
    mg = _mount_guard()
    fd = None
    if mg is not None:
        fd = mg.try_acquire("partition:%s" % key, base_dir=_mount_guard_base())
        if fd is None:
            return {"ok": False, "error": "mount op busy (another resize in progress)", "key": key}
    try:
        return _resize_volume_impl(key, new_size_mib, idx=idx)
    finally:
        if mg is not None and fd is not None:
            mg.release(fd)

def linked_partition(src, idx=None):
    """判断 src 是否为索引托管的独立卷软链，返回目标路径；否则返回空串。"""
    if not os.path.islink(src):
        return ""
    idx = idx if idx is not None else load_index()
    dest = os.readlink(src)
    for e in idx["targets"].values():
        if e.get("src") == src and e.get("dest") == dest:
            rec = idx["volumes"].get(e.get("vol_key") or "")
            if rec and rec.get("status") == "active" and is_mounted(rec["mount"]):
                return dest
    return ""


def adopt_from_shared(t, vol_key, shared_ram, idx=None, flush_backing=True):
    """把已在共享卷的目标平滑转入独立小卷。

    flush_backing=False 时直接 RAM→RAM 迁移，零真实磁盘写入；
    True 时先落一份 backing 作为断电恢复兜底（兼容既有调用契约）。
    """
    idx = idx if idx is not None else load_index()
    src = t["src"]
    if not (os.path.islink(src) and os.path.realpath(src) == os.path.realpath(shared_ram)):
        return {"ok": False, "error": "not linked to shared volume", "src": src}
    rec = idx["volumes"].get(vol_key)
    if not rec or rec.get("status") != "active" or not is_mounted(rec["mount"]):
        return {"ok": False, "error": "partition volume not active", "vol_key": vol_key}
    back = t.get("backing") or os.path.join(BACK_ROOT, str(t["key"]))
    if flush_backing:
        os.makedirs(back, exist_ok=True)
        if os.path.isdir(shared_ram):
            try:
                shutil.copytree(shared_ram, back, dirs_exist_ok=True, symlinks=True,
                                ignore=shutil.ignore_patterns(".TemporaryItems", ".Trashes", ".fseventsd"))
            except OSError as e:
                return {"ok": False, "error": "backing flush failed: %s" % e}
        os.unlink(src)
        os.symlink(back, src)
        r = migrate_target(t, vol_key, idx=idx)
    else:
        dest = os.path.join(rec["mount"], str(t["key"]))
        r = _move_linked_dir(t, vol_key, dest, shared_ram, idx)
    if r.get("ok"):
        idx["volumes"][vol_key]["app"] = t.get("app") or vol_key
        save_index(idx)
    return r


def _move_linked_dir(t, vol_key, dest, rp, idx):
    """把软链当前指向的目录内容 RAM→RAM / backing→RAM 迁入目标专有卷，并原子换链。

    迁移前必须确认源/目标目录无进程打开句柄（如运行中的 SQLite -wal/-shm、日志 fd），
    防止运行中目录被搬移造成数据分裂/损坏；忙时返回 busy 由调用方稍后重试。
    """
    src = t["src"]
    # 索引里的 target 可能没有 "key" 字段（历史/借用目标只有 name/dest），不能假设必有 key
    tkey = str(t.get("key") or t.get("name")
               or os.path.basename(str(t.get("dest") or "").rstrip("/")) or "")
    if not os.path.isdir(rp):
        return {"ok": False, "error": "source directory missing", "src": rp}
    if os.path.realpath(src) == os.path.realpath(dest):
        return {"ok": True, "already_linked": True, "src": src, "dest": dest, "vol_key": vol_key}
    if os.environ.get("WB_RAM_PARTITIONS_FAKE") != "1":
        snap = None
        lf = _lsof_mod()
        if lf is not None:
            try:
                snap = lf.snapshot()
            except Exception:
                snap = None
        if _path_open_busy(rp, snap=snap):
            return {"ok": False, "error": "busy (open handles on source)", "busy": True, "src": rp}
        if os.path.exists(dest) and _path_open_busy(dest, snap=snap):
            return {"ok": False, "error": "busy (open handles on destination)", "busy": True, "dest": dest}
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    if os.path.isdir(dest) and os.listdir(dest):
        if not _resumable_dest(dest, tkey, rp, idx):
            return {"ok": False, "error": "destination not empty", "dest": dest}
        for entry in os.listdir(rp):
            _merge_move_preserve_newer(os.path.join(rp, entry), os.path.join(dest, entry))
    else:
        os.makedirs(dest, exist_ok=True)
        for entry in os.listdir(rp):
            _merge_move(os.path.join(rp, entry), os.path.join(dest, entry))
    _relink(src, dest)
    entry = {"src": src, "dest": dest, "vol_key": vol_key, "app_key": t.get("app") or vol_key,
             "name": t.get("name") or tkey, "size_mib": round(_tree_mib(dest), 2),
             "borrowed_from": None, "ts": int(time.time())}
    idx["targets"][tkey] = entry
    save_index(idx)
    return {"ok": True, "src": src, "dest": dest, "vol_key": vol_key, "size_mib": entry["size_mib"]}


def _managed_roots(t):
    """本方案可安全迁移的软链落点：共享卷、backing、独立卷根目录。"""
    return [os.path.realpath(p) for p in (
        os.environ.get("WB_RAM_MNT", SHARED_MNT),
        t.get("backing") or os.path.join(BACK_ROOT, str(t["key"])),
        BACK_ROOT,
        part_root(),
    ) if p]


def _under(path, roots):
    rp = os.path.realpath(path)
    return any(rp == os.path.realpath(r) or rp.startswith(os.path.realpath(r).rstrip("/") + "/")
               for r in roots if r)


def _round_up_mib(value, step=32):
    """向上取整到 step MiB，用于按需紧凑定容与扩容档位对齐。"""
    step = max(1, int(step))
    return int((max(0.0, float(value)) + step - 1.0) // step) * step


SMALL_PACK_TARGET_MIB = float(os.environ.get("WB_RAM_SMALL_PACK_MAX_MIB", "32"))
BUSY_DONOR_MIN_FREE_RATIO = float(os.environ.get("WB_RAM_DONOR_MIN_FREE_RATIO", "0.20"))


def _donor_candidates(idx, own_key, reserve_mib=FREE_RESERVE_MIB, idle_sec=120,
                      exclude=None, include_busy=False):
    """创建阶段可借用的卷 [(key, free_mib)]：已挂载、非共享/临时。
    默认仅自身目标静默的卷；include_busy=True 时也返回活跃卷（由调用方按小块+余量约束使用）。"""
    excluded = set(exclude or ())
    out = []
    for k, rec in idx["volumes"].items():
        if k == own_key or k in excluded or "__resize" in k:
            continue
        if rec.get("status") != "active" or rec.get("kind") in ("shared", "micro"):
            continue
        mnt = rec.get("mount") or ""
        if not is_mounted(mnt):
            continue
        free = free_mib(mnt)
        if free <= reserve_mib:
            continue
        root = os.path.realpath(mnt)
        busy = False
        for e in idx["targets"].values():
            if e.get("vol_key") != k:
                continue
            dest = e.get("dest") or ""
            if not dest:
                continue
            rp = os.path.realpath(dest)
            if not (rp == root or rp.startswith(root + os.sep)):
                continue
            if os.path.exists(dest) and path_max_age(dest) < idle_sec:
                busy = True
                break
        if busy and not include_busy:
            continue
        out.append((k, free, busy))
    # 静默卷优先，其次余量大的；活跃卷仅用于小块合并并预留安全余量
    out.sort(key=lambda x: (x[2], -x[1], x[0]))
    return [(k, free) for k, free, _busy in out]


def plan_creation_placement(idx, own_key, sizes, reserve_mib=FREE_RESERVE_MIB,
                            idle_sec=120):
    """创建/扩容阶段多区分配：先填本卷余量，再借静默卷空闲区，放不下才建/扩自有卷。

    sizes: {target_key: size_mib}，仅包含需要新放置的目标。
    返回 {target_key: vol_key}；值为非 own_key 时表示借调（borrowed_from）。
    """
    own = idx["volumes"].get(own_key)
    own_free = 0.0
    if own and own.get("status") == "active" and is_mounted(own.get("mount") or ""):
        own_free = max(0.0, free_mib(own["mount"]) - reserve_mib)
    idle_candidates = _donor_candidates(idx, own_key, reserve_mib, idle_sec)
    all_candidates = _donor_candidates(idx, own_key, reserve_mib, idle_sec, include_busy=True)
    idle_keys = {k for k, _ in idle_candidates}
    donors = [[k, float(v), k not in idle_keys] for k, v in all_candidates]
    plan = {}
    for tkey, raw_sz in sorted(sizes.items(), key=lambda x: -float(x[1])):
        need = max(0.0, float(raw_sz))
        if own_free >= need:
            own_free -= need
            plan[tkey] = own_key
            continue
        picked = None
        # 1) 优先借用静默卷空闲区（保留 reserve）
        for d in donors:
            if not d[2] and d[1] >= need + reserve_mib:
                picked = d
                break
        # 2) 小目录块允许合并进活跃卷的富余空间：须留足 reserve*2 且不低于卷容量 20%，
        #    避免挤占运行中应用的自有卷；余量不足时由 reconcile 建紧凑自有卷归还。
        if picked is None and need <= SMALL_PACK_TARGET_MIB:
            for d in donors:
                if not d[2]:
                    continue
                vrec = idx["volumes"].get(d[0]) or {}
                vsize = float(vrec.get("size_mib") or 0)
                headroom = max(reserve_mib * 2, vsize * BUSY_DONOR_MIN_FREE_RATIO)
                if d[1] >= need + headroom:
                    picked = d
                    break
        if picked is not None:
            picked[1] -= need
            plan[tkey] = picked[0]
        else:
            # 没有单卷能容纳：交由自有卷创建/扩容（后续可再分拆到多卷）
            own_free = max(0.0, own_free - need)
            plan[tkey] = own_key
    return plan


_GROWTH_GATE_MOD = []


def _growth_gate(delta_mib):
    """新增/扩容内存盘前过内存压力门控：活跃 swap 或可用内存偏低时拒绝，避免 RAM 盘挤占导致系统加 swap。"""
    p = os.path.join(HERE, ".ram_memguard.py")
    try:
        st = os.stat(p)
        sig = (st.st_mtime_ns, st.st_size)
        if _GROWTH_GATE_MOD and _GROWTH_GATE_MOD[0] == sig:
            mg = _GROWTH_GATE_MOD[1]
        else:
            spec = importlib.util.spec_from_file_location("wb_ram_partitions_memguard", p)
            mg = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mg)
            _GROWTH_GATE_MOD[:] = [sig, mg]
        ok, info = mg.allow_grow(float(delta_mib))
        return bool(ok), info
    except Exception as e:
        return True, {"reason": "memguard unavailable: %r" % (e,)}


def _is_own_slice(logical, key):
    """key 是否逻辑卷 logical 的 slice 成员（s_<logical>_<n>）。"""
    k = str(key or "")
    return (k.startswith("s_%s_" % logical) and k.rsplit("_", 1)[-1].isdigit()
            and k != logical)


def _online_slice_grow(idx, key, need_mib):
    """在线扩容：为逻辑卷追加 slice（新挂载点，不触碰/不卸载 base），返回新建 slice key 列表。

    运行中应用持有 base 卷句柄时 resize_volume 会因 busy 失败；追加 slice 不需要任何进程退出。
    """
    try:
        p = os.path.join(HERE, ".ram_slice_pool.py")
        spec = importlib.util.spec_from_file_location("wb_part_slice_grow", p)
        sp = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sp)
        r = sp.ensure_capacity(idx, key, float(need_mib), apply=True)
        if r and r.get("ok"):
            return [k for k in (r.get("created") or []) if k in (idx.get("volumes") or {})]
    except Exception:
        pass
    return []


INDEXER_COMMS = frozenset((
    "mds", "mds_stores", "mdworker", "mdworker_shared", "CoreSpotlight",
    "CoreSpotlightService", "corespotlightd", "Spotlight", "SpotlightService",
    "mdbulkimport", "mdimport", "fseventsd",
))


def prune_stale_pool_targets(idx, key=None):
    """清理旧版微块池遗留的空壳索引目标（dest 在 _pool/ 下且不是真实文件、无 pool 标记），
    并删除 _pool 下纯空目录骨架；有真实文件的目录一律保留。返回移除的索引条目数。"""
    removed = 0
    for tk, e in list((idx.get("targets") or {}).items()):
        if not isinstance(e, dict) or e.get("pool"):
            continue
        dest = str(e.get("dest") or "")
        if "/_pool/" not in dest and not dest.endswith("/_pool"):
            continue
        if key and e.get("vol_key") != key:
            continue
        try:
            if os.path.isfile(dest) and not os.path.isdir(dest):
                continue
        except OSError:
            continue
        src = e.get("src") or ""
        try:
            if os.path.islink(src) and os.path.realpath(src) == os.path.realpath(dest):
                continue
        except OSError:
            pass
        idx["targets"].pop(tk, None)
        removed += 1
    for k, rec in (idx.get("volumes") or {}).items():
        if key and k != key:
            continue
        if not isinstance(rec, dict) or rec.get("status") != "active":
            continue
        pool = os.path.join(rec.get("mount") or "", "_pool")
        if not os.path.isdir(pool) or os.path.islink(pool):
            continue
        for dp, _dn, fns in os.walk(pool, topdown=False, followlinks=False):
            if fns:
                continue
            try:
                os.rmdir(dp)
            except OSError:
                pass
    return removed


def reap_stale_indexer_handles(idx=None):
    """向系统索引进程（mds/CoreSpotlight 等）发送 SIGTERM 释放其持有的陈旧句柄。

    典型：system_helpd 迁走后，CoreSpotlight 仍 pin 着旧路径的 40+ 个 index 文件句柄，
    导致 system 卷永远 busy、无法在线缩容。仅处理「路径已不存在」的句柄持有者，
    且进程名必须在索引器白名单内；索引器被终止后由 launchd 自动按需重启，无数据风险。
    """
    try:
        lf = _lsof_mod()
    except Exception:
        lf = None
    if lf is None or not hasattr(lf, "stale_indexer_pids"):
        return []
    idx = idx if idx is not None else load_index()
    killed = []
    for k, rec in (idx.get("volumes") or {}).items():
        if not isinstance(rec, dict) or rec.get("status") != "active":
            continue
        mnt = rec.get("mount") or ""
        if not mnt or not is_mounted(mnt):
            continue
        try:
            pids = lf.stale_indexer_pids(mnt)
        except Exception:
            pids = []
        for pid, comm in pids:
            if comm not in INDEXER_COMMS:
                continue
            try:
                os.kill(int(pid), signal.SIGTERM)
                killed.append({"vol": k, "pid": int(pid), "comm": comm})
            except OSError:
                pass
    return killed


def _ensure_app_volume(app, policy, idx, auto_grow=True, need_mib=0.0):
    key = policy["vol_key"]
    reserve = FREE_RESERVE_MIB + 1
    learned = learned_initial_mib(key)
    if float(need_mib) > 0:
        # 动态定容：按「待迁移真实体积 + 1MiB 护栏」自适应档位，紧贴需求、不再 32MiB 对齐；
        # 已有多次历史学习记录时取较大值，避免重建后过小反复扩容
        want = max(MIN_VOL_MIB, min(MAX_VOL_MIB,
                   adaptive_tier_mib(float(need_mib) + reserve)))
        if learned > want:
            want = min(MAX_VOL_MIB, learned)
    else:
        # 无待迁移体积：紧凑默认与多次学习初始容量取大，避免每次从最小档反复扩容
        want = max(MIN_VOL_MIB, min(int(policy.get("size_mib") or MIN_VOL_MIB),
                                    adaptive_tier_mib(reserve + 1)))
        if learned > want:
            want = min(MAX_VOL_MIB, learned)
    rec = idx["volumes"].get(key)
    if rec and rec.get("status") == "active" and is_mounted(rec["mount"]):
        if auto_grow:
            target_free = max(FREE_RESERVE_MIB, need_mib + reserve)
            free = free_mib(rec["mount"])
            if free < target_free and int(rec["size_mib"]) < MAX_VOL_MIB:
                # 按「当前已用 + 待迁移体积 + 余量」一次算足目标档位，单轮最多扩一次
                need_total = max(0.0, int(rec["size_mib"]) - free) + target_free
                want_mib = min(MAX_VOL_MIB,
                               max(int(rec["size_mib"]) + adaptive_step_mib(int(rec["size_mib"])),
                                   adaptive_tier_mib(need_total)))
                ok_grow, ginfo = _growth_gate(want_mib - int(rec["size_mib"]))
                if not ok_grow:
                    return None, "memory pressure blocked grow: %s" % (ginfo.get("reason") or "insufficient memory headroom")
                grow = resize_volume(key, want_mib, idx)
                if not grow.get("ok"):
                    return None, grow.get("error")
                rec = idx["volumes"][key]
        rec["app"] = app
        save_index(idx)
        return rec, None
    ok_new, ninfo = _growth_gate(want)
    if not ok_new:
        return None, "memory pressure blocked create: %s" % (ninfo.get("reason") or "insufficient memory headroom")
    r = create_volume(key, want, idx)
    if not r.get("ok"):
        return None, r.get("error")
    idx["volumes"][key]["app"] = app
    # 自动重建卷给足迁移与软链切换窗口，避免同一守护「创建→判空→释放」振荡
    idx["volumes"][key]["auto_rebuild_at"] = time.time()
    save_index(idx)
    return idx["volumes"][key], None


def policies(idx=None):
    """所有托管应用均拥有独立卷策略；未显式配置者按默认 64 MiB 起步并自动扩缩。"""
    idx = idx if idx is not None else load_index()
    custom = idx.get("app_policies") or {}
    out = {}
    for app, base in APP_POLICIES.items():
        p = dict(base)
        p.update(custom.get(app) or {})
        out[app] = p
    for t in _app_targets():
        app = t.get("app") or ""
        if app and app not in out and not t.get("volatile_volume"):
            p = {"vol_key": safe_key(app).lower(), "size_mib": 64}
            p.update(custom.get(app) or {})
            out[app] = p
    return out


def heal_missing_volumes(idx=None):
    """重启自愈：索引标记为 active 但重启后未挂载的卷按原 key/容量重建，软链原路径不变。"""
    idx = idx if idx is not None else load_index()
    healed = []
    failed = []
    for key, rec in list(idx["volumes"].items()):
        if rec.get("status") != "active" or is_mounted(rec["mount"]):
            continue
        size = int(rec.get("size_mib") or 64)
        if rec.get("kind") not in ("micro", "shared", "webcache", "volatile"):
            learned = learned_initial_mib(key)
            if learned > 0:
                size = learned
        r = create_volume(key, size, idx)
        if r.get("ok"):
            idx["volumes"][key]["app"] = rec.get("app") or key
            # 保留微块卷类型/标记，避免重建后退化为普通卷被通用调度误搬
            for meta in ("kind", "pool_block"):
                if rec.get(meta):
                    idx["volumes"][key][meta] = rec[meta]
            idx["volumes"][key]["auto_rebuild_at"] = time.time()
            # 重建卷内目标目录，恢复原有软链；writeback 目标从 backing 回灌
            mnt_rec = idx["volumes"][key]
            mounted_ok = is_mounted(mnt_rec.get("mount") or "")
            for tkey, e in idx["targets"].items():
                if e.get("vol_key") != key:
                    continue
                if e.get("pool"):
                    if mounted_ok:
                        _rebuild_pool_view(e)
                    continue
                dest = e.get("dest") or ""
                if not dest.startswith(mnt_rec["mount"].rstrip("/") + "/"):
                    continue
                os.makedirs(dest, exist_ok=True)
                back = e.get("backing") or os.path.join(BACK_ROOT, tkey)
                if os.path.isdir(back) and not os.listdir(dest):
                    for entry in os.listdir(back):
                        _merge_move(os.path.join(back, entry), os.path.join(dest, entry))
            if mounted_ok:
                # 重建的是分片存储块：为缺失的分片目标建占位空壳，保持 0 悬空
                for e in idx["targets"].values():
                    if not e.get("pool"):
                        continue
                    for sh in e.get("pool_shards") or []:
                        if sh.get("vol_key") != key:
                            continue
                        d = sh.get("dest") or ""
                        if not d or os.path.lexists(d):
                            continue
                        try:
                            if sh.get("is_dir"):
                                os.makedirs(d, exist_ok=True)
                            else:
                                os.makedirs(os.path.dirname(d), exist_ok=True)
                                open(d, "ab").close()
                        except OSError:
                            pass
            save_index(idx)
            healed.append(key)
        else:
            failed.append({"key": key, "error": r.get("error")})
    if healed:
        sync_finder_root(idx)
    fixed = ensure_target_dirs(idx)["fixed"]
    return {"ok": not failed, "healed": healed, "failed": failed, "fixed_links": fixed}


_LSOF_MOD_CACHE = []


def _lsof_mod():
    """加载共享 lsof 快照模块（按 mtime 缓存；失败返回 None，调用方回退/保守处理）。"""
    try:
        p = os.path.join(HERE, ".ram_lsof.py")
        st = os.stat(p)
        sig = (st.st_mtime_ns, st.st_size)
        if _LSOF_MOD_CACHE and _LSOF_MOD_CACHE[0] == sig:
            return _LSOF_MOD_CACHE[1]
        spec = importlib.util.spec_from_file_location("wb_part_lsof", p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _LSOF_MOD_CACHE[:] = [sig, mod]
        return mod
    except Exception:
        return None


def _path_open_busy(path, snap=None):
    """路径（含子项）是否存在打开句柄；检测不可用返回 True（保守视为忙）。"""
    if not path:
        return False
    lf = _lsof_mod()
    if lf is not None:
        cnt = lf.count_under(path, snap=snap)
        if cnt >= 0:
            return cnt > 0
    try:
        r = subprocess.run(["/usr/sbin/lsof", "-n", "-P", path],
                           capture_output=True, text=True, timeout=6)
        return len(r.stdout.splitlines()) > 1
    except Exception:
        return True


def _volume_busy(mount):
    """只读检查卷上是否有进程打开句柄；fake 模式或检测失败返回 False，不阻断既有调度。"""
    if os.environ.get("WB_RAM_PARTITIONS_FAKE") == "1":
        return False
    if not mount or not os.path.isdir(mount):
        return False
    try:
        lf = _lsof_mod()
        if lf is not None:
            cnt = lf.count_under(mount)
            if cnt >= 0:
                return cnt > 0
        r = subprocess.run(["/usr/sbin/lsof", "-n", "-P", mount],
                           capture_output=True, text=True, timeout=4)
        return len(r.stdout.splitlines()) > 1
    except Exception:
        return False


def reclaim_idle_volume(key, idx=None, flush=None):
    """空闲彻底释放真实内存：低使用率卷的目标落回 backing 并卸载整卷。

    仅由调用方在「应用已退出 + 连续低负载」后触发；下次该应用运行并退出时自动扩回。
    """
    idx = idx if idx is not None else load_index()
    rec = idx["volumes"].get(key)
    if not rec or rec.get("status") != "active" or rec.get("kind") == "shared" or not is_mounted(rec["mount"]):
        return {"ok": False, "error": "volume not active", "key": key}
    if rec.get("kind") == "micro":
        return {"ok": False, "error": "micro block managed by micro pool", "key": key}
    size = float(rec["size_mib"])
    used = max(0.0, size - free_mib(rec["mount"]))
    if used / max(1.0, size) >= 0.05:
        return {"ok": False, "error": "volume not idle", "used_mib": round(used, 2)}
    if _volume_busy(rec["mount"]):
        return {"ok": False, "error": "volume busy (open handles)", "key": key}
    moved = []
    for tkey, e in list(idx["targets"].items()):
        if e.get("vol_key") != key:
            continue
        src = e.get("src") or ""
        dest = e.get("dest") or ""
        back = e.get("backing") or os.path.join(BACK_ROOT, tkey)
        if not os.path.islink(src) or os.path.realpath(src) != os.path.realpath(dest):
            return {"ok": False, "error": "target link mismatch", "key": tkey}
        if not os.path.isdir(dest):
            return {"ok": False, "error": "volume target missing", "key": tkey}
        if flush and not flush(tkey):
            return {"ok": False, "error": "flush failed", "key": tkey}
        os.makedirs(back, exist_ok=True)
        for entry in os.listdir(dest):
            _merge_move(os.path.join(dest, entry), os.path.join(back, entry))
        _relink(src, back)
        e.update({"dest": back, "vol_key": "", "borrowed_from": None,
                  "size_mib": round(_tree_mib(back), 2), "ts": int(time.time())})
        moved.append(tkey)
    d = detach_volume(key, idx, force=True)
    if not d.get("ok"):
        return {"ok": False, "error": "detach failed: %s" % d.get("error")}
    save_index(idx)
    sync_finder_root(idx)
    return {"ok": True, "key": key, "reclaimed_mib": int(size), "targets": moved}


def switch_app_volume(app, targets, idx=None, auto_grow=True, flush_backing=False):
    """把指定应用全部托管目标切换到其专有卷，逐目标独立处理，不因单项失败中断。

    targets: [{key, src, backing, app, name}]，应由调用方枚举该应用全部 TARGETS。
    运行中的应用由调用方拦截；本函数只做磁盘/软链操作。
    """
    idx = idx if idx is not None else load_index()
    pol = policies(idx).get(app)
    if not pol:
        return {"ok": False, "error": "unknown app policy", "app": app}
    if not targets:
        return {"ok": True, "app": app, "vol_key": pol["vol_key"], "results": [],
                "switched": [], "already": [], "skipped": [], "failed": []}
    # 容量预判：按待迁移真实目录体积预先扩容，避免复制中途 No space left on device
    # 导致「建卷→复制失败→判空→释放→重建」的振荡与 ioreg 抖动。
    cap_mib = float(MAX_VOL_MIB - FREE_RESERVE_MIB - 8)
    need_mib = 0.0
    oversize = set()
    oversize_why = {}
    sizes = {}
    part_real = os.path.realpath(part_root())
    for t in targets:
        if t.get("volatile_volume"):
            continue
        src = t["src"]
        rp = os.path.realpath(src) if os.path.islink(src) else src
        if not os.path.isdir(rp):
            continue
        if os.path.islink(src) and not _under(rp, _managed_roots(t)):
            continue
        # 已在任一独立小卷上的目标由下方 already/already_other 处理，不重复计入新分配
        if os.path.islink(src) and (rp == part_real or rp.startswith(part_real + os.sep)):
            continue
        sz = _tree_mib(rp, cap_mib=cap_mib + 1)
        max_mib = float(t.get("max_mib") or 0.0)
        # 超过缓存容量上限的只读大目录（如依赖包 registry）保留物理盘：
        # 仅"读多写少"的大体积缓存迁入内存盘会占用大量真实内存，且复制中 ENOSPC 反复失败振荡。
        cap_cut = max(max_mib * 2.0, max_mib + 256.0) if max_mib > 0 else 0.0
        if sz > cap_mib or (cap_cut > 0 and sz > cap_cut):
            oversize.add(str(t["key"]))
            if cap_cut > 0 and sz > cap_cut and sz <= cap_mib:
                oversize_why[str(t["key"])] = "超过缓存容量上限（%.1f MiB > %.0f MiB），保留物理盘" % (sz, cap_cut)
        else:
            sizes[str(t["key"])] = sz
            need_mib += sz
    vol_key = pol["vol_key"]
    # 大目录分片池化：超过阈值的目录散放到微块池，不占专用大卷；其余才走借调/自有卷
    mcfg = _micro_cfg()
    pool_sizes = {tk: sz for tk, sz in sizes.items()
                  if mcfg["enabled"] and sz >= mcfg["threshold"] and sz > 0}
    for tk in pool_sizes:
        sizes.pop(tk, None)
    need_mib = sum(sizes.values())
    # 创建阶段多区借调：先填自有卷余量 → 借静默卷空闲区 → 放不下才建/扩自有卷
    placement = plan_creation_placement(idx, vol_key, sizes) if sizes else {}
    own_need = sum(sizes[tk] for tk, vk in placement.items() if vk == vol_key)
    # 运行中无感扩容：自有 base 卷余量不足时优先追加 slice 承接溢出目标（不卸载/不复制 base），
    # 避免 resize_volume 因应用持有打开句柄直接 busy 失败导致无法扩容。
    base_rec0 = idx["volumes"].get(vol_key)
    if (own_need > 0 and base_rec0 and base_rec0.get("status") == "active"
            and is_mounted(base_rec0.get("mount") or "")):
        base_free = max(0.0, free_mib(base_rec0["mount"]) - FREE_RESERVE_MIB)
        if own_need > base_free + 0.5:
            slices = _online_slice_grow(idx, vol_key, own_need - base_free + FREE_RESERVE_MIB)
            if slices:
                cap = {}
                for sk in slices:
                    srec = idx["volumes"].get(sk) or {}
                    if srec.get("status") == "active" and is_mounted(srec.get("mount") or ""):
                        cap[sk] = max(0.0, free_mib(srec["mount"]) - FREE_RESERVE_MIB)
                order = sorted([tk for tk, vk in placement.items() if vk == vol_key],
                               key=lambda tk: -float(sizes.get(tk, 0)))
                remain_base = base_free
                for tk in order:
                    sz = float(sizes.get(tk, 0))
                    if remain_base >= sz:
                        remain_base -= sz
                        continue
                    picked = None
                    for sk in slices:
                        if cap.get(sk, 0) >= sz:
                            picked = sk
                            cap[sk] -= sz
                            break
                    if picked:
                        placement[tk] = picked
                own_need = sum(sizes[tk] for tk, vk in placement.items() if vk == vol_key)
    all_borrowed = bool(placement) and own_need <= 0 and all(
        vk != vol_key for vk in placement.values())
    any_linked_part = False
    for t in targets:
        src = t.get("src") or ""
        if os.path.islink(src):
            rp = os.path.realpath(src)
            if rp == part_real or rp.startswith(part_real + os.sep):
                any_linked_part = True
                break
    rec_c = idx["volumes"].get(vol_key) or {}
    rec = rec_c if rec_c.get("status") == "active" and is_mounted(rec_c.get("mount") or "") else None
    # 仅当仍有未池化的目标需要放置时，才创建/扩容自有卷；全部池化时不得空建专用卷
    if not all_borrowed and sizes:
        rec, err = _ensure_app_volume(app, pol, idx, auto_grow=auto_grow,
                                      need_mib=own_need)
        if not rec:
            return {"ok": False, "error": "volume prepare failed: %s" % err, "app": app,
                    "vol_key": vol_key}
    results, switched, already, skipped, failed = [], [], [], [], []
    borrowed, pooled = [], []
    for t in targets:
        tkey = str(t["key"])
        if t.get("volatile_volume"):
            skipped.append(tkey)
            results.append({"key": tkey, "status": "volatile_external"})
            continue
        if tkey in oversize:
            skipped.append(tkey)
            oe = {"key": tkey, "status": "oversize", "size_mib": cap_mib}
            if oversize_why.get(tkey):
                oe["reason"] = oversize_why[tkey]
            results.append(oe)
            continue
        src = t["src"]
        e = idx["targets"].get(tkey) or {}
        if tkey in pool_sizes:
            pr = pool_target(t, idx)
            if pr.get("ok"):
                switched.append(tkey)
                pooled.append({"key": tkey, "vol_key": pr.get("vol_key"),
                               "blocks": pr.get("blocks") or [], "shards": pr.get("shards", 0)})
                results.append({"key": tkey, "status": "pooled", "vol_key": pr.get("vol_key"),
                                "blocks": pr.get("blocks") or [], "shards": pr.get("shards", 0),
                                "size_mib": pr.get("size_mib", 0)})
                continue
            # 池化失败（如内存门控/单文件超微块/活跃冲突）回退原专用卷/借调流程，不丢目标
            if not (rec and rec.get("status") == "active" and is_mounted(rec.get("mount") or "")):
                rp0 = os.path.realpath(src) if os.path.islink(src) else src
                rec, err = _ensure_app_volume(app, pol, idx, auto_grow=auto_grow,
                                              need_mib=max(0.0, pool_sizes.get(tkey, 0.0)))
                if not rec:
                    failed.append(tkey)
                    results.append({"key": tkey, "status": "error",
                                    "error": "volume prepare failed: %s" % err})
                    continue
        target_vol = placement.get(tkey)
        if target_vol and target_vol != vol_key:
            if _is_own_slice(vol_key, target_vol):
                # 本逻辑卷的新增 slice：按普通自有卷目标迁移（vol_key=slice key，可被 slice_pool 回收）
                try:
                    r = migrate_target(t, target_vol, idx)
                except (OSError, shutil.Error) as e:
                    r = {"ok": False, "error": "migrate exception: %r" % (e,)}
                if r.get("ok"):
                    switched.append(tkey)
                    results.append({"key": tkey, "status": "switched",
                                    "vol_key": target_vol, "size_mib": r.get("size_mib", 0)})
                    continue
            rb = borrow_target(t, target_vol, idx)
            if rb.get("ok"):
                switched.append(tkey)
                borrowed.append({"key": tkey, "donor": target_vol})
                results.append({"key": tkey, "status": "borrowed", "vol_key": target_vol,
                                "donor": target_vol, "size_mib": rb.get("size_mib", 0)})
                continue
            # 借用失败回退自有卷（必要时即时创建紧凑自有卷，保证不丢目标）
            if not (rec and rec.get("status") == "active" and is_mounted(rec["mount"])):
                rec, err = _ensure_app_volume(app, pol, idx, auto_grow=False,
                                              need_mib=max(need_mib, sizes.get(tkey, 0)))
                if not rec:
                    failed.append(tkey)
                    results.append({"key": tkey, "status": "error",
                                    "error": "volume prepare failed: %s" % err})
                    continue
            target_vol = vol_key
        dest = os.path.join(rec["mount"], tkey) if rec and rec.get("mount") else ""
        if os.path.islink(src):
            rp = os.path.realpath(src)
            if rp == os.path.realpath(dest):
                if e.get("vol_key") != vol_key or e.get("borrowed_from"):
                    e.update({"src": src, "dest": dest, "vol_key": vol_key, "borrowed_from": None,
                              "app_key": app, "size_mib": round(_tree_mib(dest), 2), "ts": int(time.time())})
                    idx["targets"][tkey] = e
                    save_index(idx)
                already.append(tkey)
                results.append({"key": tkey, "status": "already", "vol_key": vol_key})
                continue
            # 已在其它有效独立卷上：保持现状，不强制归并到应用默认卷
            cur_vol = e.get("vol_key")
            cur_rec = idx["volumes"].get(cur_vol or "")
            if cur_vol and cur_vol != vol_key and cur_rec and cur_rec.get("status") == "active" \
                    and is_mounted(cur_rec["mount"]) and os.path.isdir(rp):
                already.append(tkey)
                results.append({"key": tkey, "status": "already_other_volume", "vol_key": cur_vol})
                continue
            if e.get("borrowed_from"):
                ret = return_borrowed(tkey, idx)
                if ret.get("ok"):
                    rp = os.path.realpath(src)
                    if rp == os.path.realpath(dest):
                        already.append(tkey)
                        results.append({"key": tkey, "status": "returns", "vol_key": vol_key})
                        continue
            if not _under(rp, _managed_roots(t)):
                failed.append(tkey)
                results.append({"key": tkey, "status": "error", "error": "external symlink refused", "target": rp})
                continue
            try:
                r = _move_linked_dir(t, vol_key, dest, rp, idx)
            except (OSError, shutil.Error) as e:
                r = {"ok": False, "error": "migrate exception: %r" % (e,)}
        elif os.path.isdir(src):
            try:
                r = migrate_target(t, vol_key, idx)
            except (OSError, shutil.Error) as e:
                r = {"ok": False, "error": "migrate exception: %r" % (e,)}
        else:
            skipped.append(tkey)
            results.append({"key": tkey, "status": "missing"})
            continue
        if r.get("ok"):
            switched.append(tkey)
            results.append({"key": tkey, "status": "switched", "vol_key": vol_key,
                            "size_mib": r.get("size_mib", 0)})
        else:
            failed.append(tkey)
            results.append({"key": tkey, "status": "error", "error": r.get("error")})
    sync_finder_root(idx)
    return {"ok": not failed, "app": app, "vol_key": vol_key, "results": results,
            "switched": switched, "already": already, "skipped": skipped, "failed": failed,
            "borrowed": borrowed, "pooled": pooled,
            "size_mib": rec["size_mib"] if rec else 0,
            "free_mib": (round(free_mib(rec["mount"]), 2)
                         if rec and is_mounted(rec.get("mount") or "") else 0.0)}


def reconcile(idx=None, reserve_mib=16):
    """智能归还：专有卷就绪（创建/扩容/腾出）后，把借用的内容自动搬回对应项目专有卷。"""
    idx = idx if idx is not None else load_index()
    returned = []
    for tkey, e in list(idx["targets"].items()):
        if not e.get("borrowed_from"):
            continue
        owner = e.get("owner_key") or e.get("app_key")
        if not owner or owner in ("shared", e.get("borrowed_from")):
            continue  # 共享卷/借用卷本身不是有效自有卷，禁止“借出→退回共享卷”振荡
        rec = idx["volumes"].get(owner)
        if not rec or rec.get("status") != "active" or rec.get("kind") == "shared" \
                or not is_mounted(rec.get("mount") or ""):
            continue
        if free_mib(rec["mount"]) < e.get("size_mib", 0) + max(32, reserve_mib * 2):
            continue
        if return_borrowed(tkey, idx).get("ok"):
            returned.append(tkey)
    # donor 余量吃紧时，为借用方按需建紧凑自有卷并归还，
    # 避免「借用长期占满 donor → donor 无法扩容/回收」的僵局与振荡
    by_group = {}
    for tkey, e in list(idx["targets"].items()):
        if not e.get("borrowed_from"):
            continue
        owner = safe_key(e.get("owner_key") or e.get("app_key") or "")
        if owner:
            by_group.setdefault((owner, e["borrowed_from"]), []).append((tkey, e))
    for (owner, donor_key), items in by_group.items():
        donor = idx["volumes"].get(donor_key)
        if not donor or donor.get("status") != "active" or not is_mounted(donor.get("mount") or ""):
            continue
        donor_free = free_mib(donor["mount"])
        donor_size = float(donor.get("size_mib") or 0)
        total = sum(float(e.get("size_mib") or 0) for _, e in items)
        under_pressure = ((donor_size > 0 and donor_free / donor_size < 0.15)
                          or (donor_free - total < reserve_mib + 8))
        if not under_pressure:
            continue
        rec = idx["volumes"].get(owner)
        if not (rec and rec.get("status") == "active" and is_mounted(rec.get("mount") or "")):
            want = max(MIN_VOL_MIB, min(MAX_VOL_MIB,
                       _round_up_mib(total + 32 * len(items) + reserve_mib, 32)))
            learned = learned_initial_mib(owner)
            if learned > want:
                want = min(MAX_VOL_MIB, learned)
            r = create_volume(owner, want, idx)
            if not r.get("ok"):
                continue
            idx["volumes"][owner]["app"] = items[0][1].get("app_key") or owner
            save_index(idx)
            rec = idx["volumes"][owner]
        for tkey, e in items:
            if free_mib(rec["mount"]) < float(e.get("size_mib") or 0) + 32:
                break
            if return_borrowed(tkey, idx).get("ok"):
                returned.append(tkey)
    return {"ok": True, "returned": returned,
            "borrowed": [k for k, t in idx["targets"].items() if t.get("borrowed_from")]}


def status(idx=None):
    idx = idx if idx is not None else load_index()
    vols = {}
    for k, v in idx["volumes"].items():
        mnt = v["mount"]
        mounted = is_mounted(mnt)
        free = round(free_mib(mnt), 2) if mounted else 0.0
        used = round(max(0.0, float(v["size_mib"]) - free), 2) if mounted else 0.0
        vols[k] = {"size_mib": v["size_mib"], "mounted": mounted,
                   "free_mib": free, "used_mib": used,
                   "app": v.get("app") or "", "device": v.get("dev") or "",
                   "targets": [tk for tk, e in idx["targets"].items() if e.get("vol_key") == k]}
    borrowed = [k for k, t in idx["targets"].items() if t.get("borrowed_from")]
    return {"volumes": vols, "targets": len(idx["targets"]), "borrowed": borrowed,
            "policies": policies(idx), "finder_root": FINDER_ROOT}


def app_status(targets=None, idx=None, running=None):
    """按应用策略聚合状态：卷容量、目标链接数、借用数、待切换数。"""
    idx = idx if idx is not None else load_index()
    pol = policies(idx)
    tgts = targets or []
    running = running or {}
    out = {}
    for app, p in pol.items():
        key = p["vol_key"]
        rec = idx["volumes"].get(key)
        mounted = bool(rec and rec.get("status") == "active" and is_mounted(rec["mount"]))
        # 仅统计本机真实存在且非独立可变卷的目标；未安装条目与已隔离日志卷不计入待切换
        own = [t for t in tgts if t.get("app") == app and not t.get("volatile_volume")
               and (os.path.isdir(t.get("src") or "") or os.path.islink(t.get("src") or ""))]
        linked = [t for t in own if linked_partition(t["src"], idx)]
        borrowed = [t["key"] for t in own if (idx["targets"].get(t["key"]) or {}).get("borrowed_from")]
        free = round(free_mib(rec["mount"]), 2) if mounted else 0.0
        size = int(rec["size_mib"]) if rec else 0
        out[app] = {"app": app, "vol_key": key, "running": bool(running.get(app, False)),
                    "mounted": mounted, "size_mib": size, "free_mib": free,
                    "used_mib": round(max(0.0, size - free), 2) if mounted else 0.0,
                    "target_total": len(own), "linked_count": len(linked),
                    "pending_count": len(own) - len(linked), "borrowed": borrowed,
                    "device": rec.get("dev", "") if rec else "",
                    "mount": rec.get("mount", "") if rec else ""}
    return out


_APP_TARGETS_CACHE = (0.0, [])


# 通用路径发现规则（引擎降级兜底）：按数据布局而非 bundle/软件名枚举 0/1/N 个实例。
# 任意重命名的多开容器只要具备真实数据目录结构（xwechat_files/wxid_*、QQ/nt_qq_*）即被识别。
APP_DISCOVERY_RULES = (
    ("WeChat", "wechat", "微信",
     ("Library/Containers/*/Data/Documents/xwechat_files/wxid_*",
      "Documents/xwechat_files/wxid_*"), "dir"),
    ("QQ", "qq", "QQ",
     ("Library/Containers/*/Data/Library/Application Support/QQ/nt_qq_*",), "dir"),
    ("Chrome", "chrome", "Chrome", (), "chrome_profiles"),
    ("Safari", "safari", "Safari",
     ("Library/Containers/com.apple.Safari/Data/Library/Caches",), "dir"),
    ("WorkBuddy", "workbuddy", "WorkBuddy",
     ("Library/Caches/*workbuddy*",), "dir"),
    ("CleanUp", "cleanup", "CleanUp",
     ("Library/Application Support/CleanUp*",), "dir"),
    ("Dev", "dev", "开发缓存",
     (".npm", ".cargo", "Library/Caches/Homebrew", "Library/pnpm"), "dir"),
)


_DISCOVER_CACHE = {}
_DISCOVER_TTL = 60.0


def _discover_tree_fp(home):
    """浅层目录 mtime 指纹：识别新增/删除容器或 profile，避免缓存遮蔽新身份。"""
    sig = []
    for rel in ("", "Library", "Library/Containers", "Library/Application Support", ".config"):
        d = os.path.join(home, rel) if rel else home
        try:
            st = os.stat(d)
            sig.append((rel, st.st_mtime_ns, st.st_size))
        except OSError:
            sig.append((rel, 0, 0))
    return tuple(sig)


def discover_identities(home=None):
    """跨机通用路径与实例发现：调用通用识别引擎，不绑定本机、不硬编码应用清单。"""
    if home is None and os.environ.get("WB_RAM_PARTITIONS_FAKE") == "1":
        return []
    home = home or os.path.expanduser("~")
    p = os.path.join(HERE, ".ram_discover.py")
    try:
        fp = _discover_tree_fp(home)
        key = (home, os.path.getmtime(p), os.path.getsize(p), fp)
        key_sig = [home, os.path.getmtime(p), os.path.getsize(p), [list(x) for x in fp]]
    except OSError:
        key, key_sig = (home, 0, 0, ()), [home, 0, 0, []]
    hit = _DISCOVER_CACHE.get(key)
    if hit is not None and time.time() - hit[0] < _DISCOVER_TTL:
        return hit[1]
    # 跨进程短 TTL 缓存写到内存盘 WBVolatileLogs（零真实盘写入），
    # 让 UI 快照中 partitions_data 与 identities_data 复用同一次全盘发现。
    disk_cache = None
    if home == os.path.expanduser("~"):
        try:
            vdir = os.path.join(RAM_HOME, "Partitions", "hot_io")
            if not (os.path.isdir(vdir) and os.path.ismount(vdir)):
                vdir = os.path.join(RAM_HOME, "logs")
            if os.path.isdir(vdir):
                disk_cache = os.path.join(vdir, "discover_identities_cache.json")
                with open(disk_cache, encoding="utf-8") as f:
                    dc = json.load(f)
                if dc.get("key") == key_sig and time.time() - float(dc.get("ts", 0)) < _DISCOVER_TTL:
                    uniq = dc.get("items") or []
                    _DISCOVER_CACHE[key] = (time.time(), uniq)
                    return uniq
        except (OSError, ValueError, TypeError):
            pass
    try:
        import importlib.util
        mod_cache = _DISCOVER_CACHE.get(("mod", key))
        if mod_cache is None:
            sp = importlib.util.spec_from_file_location("wb_ram_discover_generic", p)
            mod = importlib.util.module_from_spec(sp)
            sp.loader.exec_module(mod)
            mod_cache = mod
            _DISCOVER_CACHE[("mod", key)] = mod_cache
        mod = mod_cache
        out = []
        managed = set()
        try:
            managed.update(idx.get("app_policies") or {})
            for e in idx.get("targets", {}).values():
                if e.get("app_key"):
                    managed.add(e["app_key"])
        except Exception:
            pass
        for a in mod.discover_apps(home):
            if not a["app"] or a["app"] == "(null)":
                continue
            # 通用显著性过滤：缓存 ≥1MiB、存在可识别身份、或已被本程序纳管
            if not (a.get("cache_mib", 0) >= 1.0 or a["identities"]
                    or a["app"] in managed):
                continue
            ident_list = a["identities"] or (
                [{"id": a["instances"][0]["id"], "name": a["app"],
                  "path": a["instances"][0]["path"], "kind": "instance"}]
                if a["instances"] else [])
            for ident in ident_list:
                out.append({"app": a["app"], "kind": ident.get("kind") or "instance",
                            "id": ident["id"], "name": ident.get("name") or (a["app"] + " · " + ident["id"]),
                            "path": ident["path"],
                            "vol_key": safe_key(a["app"]).lower() + "_" + safe_key(ident["id"]).lower()})
        uniq, seen = [], set()
        for x in out:
            k = (x["app"], x["id"])
            if k not in seen:
                seen.add(k)
                uniq.append(x)
        now = time.time()
        _DISCOVER_CACHE[key] = (now, uniq)
        if disk_cache:
            try:
                tmp = disk_cache + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump({"key": key_sig, "ts": now, "items": uniq}, f, ensure_ascii=False)
                os.replace(tmp, disk_cache)
            except OSError:
                pass
        return uniq
    except Exception:
        pass
    # 引擎不可用时的规则兜底
    out = []
    for app, kind, display, patterns, mode in APP_DISCOVERY_RULES:
        seen = set()
        if mode == "chrome_profiles":
            local_state = os.path.join(home, "Library/Application Support/Google/Chrome/Local State")
            try:
                with open(local_state, encoding="utf-8") as f:
                    info = (json.load(f).get("profile") or {}).get("info_cache") or {}
                for prof in sorted(info):
                    out.append({"app": app, "kind": kind, "id": prof,
                                "name": display + " · " + str((info.get(prof) or {}).get("name") or prof),
                                "path": os.path.join(home, "Library/Application Support/Google/Chrome", prof),
                                "vol_key": kind + "_" + safe_key(prof).lower()})
            except (OSError, ValueError):
                pass
            continue
        for pat in patterns:
            for p in sorted(glob.glob(os.path.join(home, pat))):
                if not os.path.isdir(p):
                    continue
                ident = os.path.basename(p)
                if ident in seen:
                    continue
                seen.add(ident)
                out.append({"app": app, "kind": kind, "id": ident,
                            "name": display + " · " + ident, "path": p,
                            "vol_key": kind + "_" + safe_key(ident).lower()})
    return out


def _app_targets():
    p = os.path.join(HERE, ".ram_apps.py")
    try:
        mt = os.path.getmtime(p)
    except OSError:
        return []
    if _APP_TARGETS_CACHE[0] == mt:
        return _APP_TARGETS_CACHE[1]
    try:
        import importlib.util
        sp = importlib.util.spec_from_file_location("wb_apps_for_finder", p)
        m = importlib.util.module_from_spec(sp)
        sp.loader.exec_module(m)
        out = list(m.TARGETS)
        globals()["_APP_TARGETS_CACHE"] = (mt, out)
        return out
    except Exception:
        return []


def _set_symlink(path, target):
    if os.path.islink(path):
        if os.readlink(path) == target:
            return True
        os.unlink(path)
    elif os.path.exists(path):
        return False  # 绝不覆盖用户真实目录/文件
    os.symlink(target, path)
    return True


def sync_finder_root(idx=None, targets=None, include_identities=True):
    """统一逻辑视图：Finder 只暴露程序级入口；物理分块与跳转对用户完全透明。

    程序打开固定路径，无需知道底层由几块 ram:// 小卷组成；
    扩容/缩容/复制/迁移/借用归还由索引调度层在内部完成并刷新这里的逻辑软链。
    """
    if os.environ.get("WB_RAM_PARTITIONS_FAKE") == "1":
        return {"ok": True, "skipped": "test"}
    idx = idx if idx is not None else load_index()
    targets = targets if targets is not None else _app_targets()
    groups = {}
    for t in targets:
        app = t.get("app") or ""
        src = t.get("src") or ""
        if not app or not (os.path.islink(src) or os.path.isdir(src)):
            continue
        groups.setdefault(app, []).append(t)
    shared = os.environ.get("WB_RAM_MNT", SHARED_MNT)
    if is_mounted(shared):
        for app, rel in (("Chrome", "Default"), ("CleanUp", "CleanUp")):
            d = os.path.join(shared, rel)
            if os.path.isdir(d):
                groups.setdefault(app, [])
                for name in sorted(os.listdir(d)):
                    p = os.path.join(d, name)
                    if name.startswith(".") or os.path.islink(p) or not os.path.isdir(p):
                        continue
                    groups[app].append({"key": app + "/" + name, "src": p})
    root = FINDER_ROOT
    logical = LOGICAL_ROOT
    os.makedirs(root, exist_ok=True)
    os.makedirs(logical, exist_ok=True)
    entries = []
    managed_names = set()
    for app in sorted(groups):
        app_dir = os.path.join(logical, safe_key(app))
        os.makedirs(app_dir, exist_ok=True)
        want = set()
        for t in groups[app]:
            src = t["src"]
            rp = os.path.realpath(src)
            label = safe_key(str(t["key"]).split("/")[-1])
            want.add(label)
            _set_symlink(os.path.join(app_dir, label), rp)
        for name in os.listdir(app_dir):
            if name in want:
                continue
            p = os.path.join(app_dir, name)
            if os.path.islink(p) and _under(os.readlink(p), [part_root(), BACK_ROOT,
                                                             shared, os.path.join(RAM_HOME, "WBVolatileLogs")]):
                os.unlink(p)
        name = DISPLAY_LABELS.get(app, app)
        _set_symlink(os.path.join(root, name), app_dir)
        entries.append(name)
        managed_names.add(name)
    # 跨机发现的微信/QQ/Chrome 多身份逐一入口；无该程序则不产生任何入口
    identity_by_app = {}
    if include_identities:
        for ident in discover_identities():
            identity_by_app.setdefault(ident["app"], []).append(ident)
    for app, items in sorted(identity_by_app.items() if include_identities else []):
        app_dir = os.path.join(logical, safe_key(app))
        os.makedirs(app_dir, exist_ok=True)
        want = set()
        for it in items:
            label = safe_key(it["id"])
            want.add(label)
            target = it["path"]
            ramdisk = os.path.join(target, ".wx_ramdisk")
            if os.path.isdir(ramdisk):
                target = ramdisk
            if os.path.isdir(target):
                _set_symlink(os.path.join(app_dir, label), target)
        for name in os.listdir(app_dir):
            if name in want:
                continue
            p = os.path.join(app_dir, name)
            if os.path.islink(p):
                os.unlink(p)
        name = DISPLAY_LABELS.get(app, app)
        _set_symlink(os.path.join(root, name), app_dir)
        if name not in entries:
            entries.append(name)
        managed_names.add(name)
    removed = []
    stale_roots = (logical, part_root(), shared, os.path.join(RAM_HOME, "WBVolatileLogs"))
    for name in os.listdir(root):
        if name in managed_names:
            continue
        p = os.path.join(root, name)
        if not os.path.islink(p):
            continue
        if _under(os.readlink(p), stale_roots):
            os.unlink(p)
            removed.append(name)
    return {"ok": True, "root": root, "logical_root": logical,
            "entries": sorted(entries), "removed": removed}


_RESIZE_FAIL_AT = {}
_RESIZE_COOLDOWN_SEC = 300
CONSOLIDATE_UTIL_RATIO = 0.30
ANTI_SWAP_THRESHOLD_MIB = 512.0


def _swap_used_mib():
    """读取内核真实 Swap 已用量（MiB），用于反 Swap 扩容门控。"""
    try:
        rc, out, _ = _run(["/usr/sbin/sysctl", "vm.swapusage"], timeout=3)
        if rc != 0:
            return 0.0
        m = re.search(r"used\s*=\s*([\d.]+)M", out or "")
        return float(m.group(1)) if m else 0.0
    except Exception:
        return 0.0


def _swap_pressure():
    """返回 (swap_used_mib, active_pressure)；高压只认活跃换页速率/低可用内存，不认历史存量。"""
    p = os.path.join(HERE, ".ram_memguard.py")
    try:
        spec = importlib.util.spec_from_file_location("wb_ram_partition_memguard", p)
        mg = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mg)
        s = mg.sample()
        b = mg.growth_budget(s)
        active = bool(b.get("swap_active")) or b.get("level") in ("PRESSURE", "CRITICAL")
        return float(s.get("swap_used_mib", 0) or 0), active
    except Exception:
        return _swap_used_mib(), False



# ---------------------------------------------------------------------------
# 微块池化分片（DB sharding 思路）：把大目录拆成多份散放到多个固定微块卷
# - 每个微块卷固定 MICRO_BLOCK_MIB（默认 32MiB），按需创建并经过内存压力门控；
# - 目标目录保留一个可见目录（anchor 微块上的真实目录），其下每个条目都是
#   指向某个微块存储路径的软链；单个条目仍放不下时继续建真实子目录并下沉一层
#   软链（层层软链），应用按原路径透明读取；
# - 放置使用 Best-Fit Decreasing（按体积降序选最贴合的空闲微块），尽量填满
#   已有块再开新块；高水位块由 micro_balance 把静默分片迁走，低水位块清空后
#   整卷卸载归还物理内存。
# ---------------------------------------------------------------------------
MICRO_PREFIX = "mb"
MICRO_POOL_DIR = "_pool"


class _PoolPlanError(Exception):
    pass


def _micro_cfg():
    def _f(name, default):
        try:
            return float(os.environ.get(name, str(default)))
        except (TypeError, ValueError):
            return float(default)
    try:
        block = int(float(os.environ.get("WB_RAM_MICRO_BLOCK_MIB", "8")))
    except (TypeError, ValueError):
        block = 32
    block = max(1, min(1024, block))
    high = min(0.95, max(0.50, _f("WB_RAM_MICRO_HIGH_WATER", 0.85)))
    low = min(high - 0.05, max(0.05, _f("WB_RAM_MICRO_LOW_WATER", 0.25)))
    reserve = max(0.05, block * max(0.10, 1.0 - high))
    overhead = max(0.002, min(0.05, block * 0.0015))
    threshold = max(0.0, _f("WB_RAM_MICRO_POOL_THRESHOLD_MIB", 8))
    try:
        max_blocks = int(os.environ.get("WB_RAM_MICRO_MAX_BLOCKS", "64"))
    except (TypeError, ValueError):
        max_blocks = 64
    enabled = os.environ.get("WB_RAM_MICRO_POOL", "1") != "0"
    return {"block": float(block), "high": high, "low": low, "reserve": reserve,
            "overhead": overhead, "threshold": threshold, "max_blocks": max(1, max_blocks),
            "enabled": enabled}


# 微块间再平衡迁移冷却：同一分片刚迁走后短期内不得被高水位/低水位调度再搬回来，
# 杜绝同一 0.38MiB 文件在 mb02/mb03/mb04 之间每 30s ping-pong 造成无谓 IO。
MICRO_MOVE_COOLDOWN_SEC = max(0.0, float(os.environ.get("WB_RAM_MICRO_MOVE_COOLDOWN_SEC", "600")))
_LAST_MOVE_TS = {}
# 全卷池化调度同样需要冷却与最小搬移收益：今日 pool.moved 达 15904 次/天，
# 大量 0.01~0.09MiB 小目录被反复搬入/搬出，收益为负且制造持续文件系统开销。
POOL_MOVE_COOLDOWN_SEC = max(0.0, float(os.environ.get("WB_RAM_POOL_MOVE_COOLDOWN_SEC", "1800")))
POOL_MIN_OFFLOAD_MIB = max(0.0, float(os.environ.get("WB_RAM_POOL_MIN_OFFLOAD_MIB", "0.05")))
_POOL_LAST_MOVE_TS = {}
# 微块池再平衡最小收益：RAM→RAM 搬 0~0.4MiB 文件无收益且制造持续 IO/日志
# （实测 16005 次搬移中 14193 次 <0.5MiB，含 2519 次 0MiB 空文件）。
MICRO_MIN_OFFLOAD_MIB = max(0.0, float(os.environ.get("WB_RAM_MICRO_MIN_OFFLOAD_MIB", "0.5")))


def _micro_offload_worthy(item, anti_swap):
    """微块再平衡最小收益判据：Swap 高压时强制分流，否则低于阈值不搬。"""
    if anti_swap:
        return True
    return float(item.get("size") or 0.0) + 1e-9 >= MICRO_MIN_OFFLOAD_MIB


def _pool_cooling(item, now):
    """池化目标是否处于迁移冷却期（索引 last_move_ts 与进程内记录取新）。"""
    if POOL_MOVE_COOLDOWN_SEC <= 0:
        return False
    ts = max(float(item.get("moved_at") or 0.0),
             _POOL_LAST_MOVE_TS.get(item["key"], 0.0))
    return ts > 0 and float(now) - ts < POOL_MOVE_COOLDOWN_SEC


def _pool_offload_worthy(item, anti_swap):
    """搬移最小收益判据（纯函数，逐实例共用）。

    极小目录 RAM→RAM 搬运收益为负且制造文件系统开销；仅在 Swap 高压（anti_swap）
    时强制分流。两个搬移入口（爆满分流 / 低利用合并）必须同时应用，禁止只改一个。
    """
    if anti_swap:
        return True
    return float(item.get("size_mib") or 0.0) + 1e-9 >= POOL_MIN_OFFLOAD_MIB


def _move_cooling(item, now):
    """分片是否处于再平衡冷却期（索引 moved_at + 进程内记录取新，跨重启仍有效）。"""
    if MICRO_MOVE_COOLDOWN_SEC <= 0:
        return False
    ts = max(float(item.get("moved_at") or 0.0),
             _LAST_MOVE_TS.get((item.get("tkey"), item.get("rel")), 0.0))
    return ts > 0 and float(now) - ts < MICRO_MOVE_COOLDOWN_SEC


# 共享卷富余空间可作为借调兜底：仅借出超过自身增长护栏的部分，
# 解决「满的卷没扩容、共享卷大量空闲却借不出去」。
SHARED_BORROW_KEEP_MIB = float(os.environ.get("WB_RAM_SHARED_BORROW_KEEP_MIB", "24"))


def _shared_borrowable_mib(idx, rec=None):
    """共享卷可安全借出的空闲 MiB；未挂载或余量不足返回 0。"""
    rec = rec or (idx.get("volumes") or {}).get("shared")
    if not rec or rec.get("status") != "active" or not is_mounted(rec.get("mount") or ""):
        return 0.0
    free = free_mib(rec["mount"])
    used = max(0.0, float(rec.get("size_mib") or 0) - free)
    keep = max(SHARED_BORROW_KEEP_MIB, used * 0.25)
    return max(0.0, free - keep)


def _micro_blocks(idx):
    out = {}
    for k in sorted(idx["volumes"]):
        rec = idx["volumes"][k]
        if rec.get("status") == "active" and rec.get("kind") == "micro" \
                and is_mounted(rec.get("mount") or ""):
            out[k] = rec
    return out


def _micro_usable_free(idx, rec, cfg=None):
    cfg = cfg or _micro_cfg()
    return max(0.0, free_mib(rec.get("mount") or "") - cfg["reserve"])


def _micro_new_block(idx):
    """按需创建一个固定微块卷；必须通过内存压力门控，失败不留半成品。"""
    cfg = _micro_cfg()
    active = _micro_blocks(idx)
    if len(active) >= cfg["max_blocks"]:
        return None, "micro block limit reached (%d)" % cfg["max_blocks"]
    i = 1
    while i <= 999:
        key = "%s%02d" % (MICRO_PREFIX, i)
        old = idx["volumes"].get(key)
        busy = (old and old.get("status") == "active") or is_mounted(mount_path(key))
        if not busy:
            break
        i += 1
    else:
        return None, "no free micro block key"
    ok, info = _growth_gate(cfg["block"])
    if not ok:
        return None, "memory pressure blocked micro block: %s" % (
            info.get("reason") or "insufficient memory headroom")
    r = create_volume(key, int(cfg["block"]), idx, label_prefix="WBMicro")
    if not r.get("ok"):
        return None, r.get("error") or "create micro block failed"
    rec = idx["volumes"][key]
    rec["kind"] = "micro"
    rec["app"] = "MicroPool"
    rec["pool_block"] = True
    save_index(idx)
    return rec, None


def _micro_release_created(idx, keys):
    """回滚本次事务新建的空微块卷，避免失败后残留预占物理内存。"""
    for key in list(keys):
        rec = idx["volumes"].get(key)
        if not rec or rec.get("kind") != "micro":
            continue
        mnt = rec.get("mount") or ""
        try:
            pdir = os.path.join(mnt, MICRO_POOL_DIR)
            if os.path.isdir(pdir):
                shutil.rmtree(pdir, ignore_errors=True)
        except OSError:
            pass
        detach_volume(key, idx, force=True)
    return True


def _entry_size_mib(path):
    try:
        st = os.lstat(path)
    except OSError:
        return 0.0
    if os.path.islink(path):
        return 0.0
    if os.path.isdir(path):
        return float(_tree_mib(path))
    return st.st_size / 1048576.0


def _tree_stats(path):
    """统计真实文件字节与条目数（不跟随软链），用于分片前后完整性校验。"""
    if os.path.islink(path):
        return 0, 1
    if os.path.isfile(path):
        try:
            return os.lstat(path).st_size, 1
        except OSError:
            return 0, 1
    total = 0
    count = 0
    if os.path.isdir(path):
        for dp, dirs, files in os.walk(path, followlinks=False):
            dirs[:] = [d for d in dirs if d not in _FS_NOISE
                       and not os.path.islink(os.path.join(dp, d))]
            for fn in files:
                if fn in _FS_NOISE:
                    continue
                p = os.path.join(dp, fn)
                try:
                    st = os.lstat(p)
                except OSError:
                    continue
                if os.path.islink(p):
                    count += 1
                else:
                    total += st.st_size
                    count += 1
    return total, count


def _pool_usage_mib(e):
    """池化目标总占用 = 可见目录真实字节（软链本身）+ 全部分片存储字节。"""
    total = _tree_mib(e.get("dest") or "")
    for sh in e.get("pool_shards") or []:
        d = sh.get("dest") or ""
        if os.path.isdir(d):
            total += _tree_mib(d)
        elif os.path.isfile(d) and not os.path.islink(d):
            try:
                total += os.lstat(d).st_size / 1048576.0
            except OSError:
                pass
    return round(total, 2)


def _item_age_sec(path):
    """文件或目录最近写入距今秒数；目录沿用 path_max_age（截断保守判活跃）。"""
    if os.path.isdir(path) and not os.path.islink(path):
        return path_max_age(path)
    try:
        return max(0.0, round(time.time() - os.lstat(path).st_mtime, 1))
    except OSError:
        return 0.0


def _contains_symlink(path):
    if not os.path.isdir(path) or os.path.islink(path):
        return False
    for dp, dirs, files in os.walk(path, followlinks=False):
        for name in list(dirs) + list(files):
            if os.path.islink(os.path.join(dp, name)):
                return True
    return False


def _plan_pool_children(src_dir, rel, state, cfg, created, plan_nodes, tkey):
    """按 Best-Fit Decreasing 把 src_dir 下的条目分配到微块（只规划，不落盘）。"""
    try:
        names = sorted(os.listdir(src_dir))
    except OSError as e:
        raise _PoolPlanError("listdir failed: %s" % e)
    items = []
    for name in names:
        if name in _FS_NOISE:
            continue
        p = os.path.join(src_dir, name)
        is_dir = os.path.isdir(p) and not os.path.islink(p)
        items.append((name, p, _entry_size_mib(p), is_dir))
    items.sort(key=lambda x: (-x[2], x[0]))
    fresh = cfg["block"] - cfg["reserve"]
    for name, p, size, is_dir in items:
        need = size + (cfg["overhead"] if is_dir else 0.0)
        crel = os.path.join(rel, name) if rel else name
        cands = [k for k, v in state["free"].items() if v + 1e-9 >= need]
        if cands:
            blk = min(cands, key=lambda k: (state["free"][k] - need, k))
            state["free"][blk] -= need
            plan_nodes.append({
                "kind": "shard", "rel": crel, "src": p, "block": blk, "size": size,
                "is_dir": is_dir,
                "dest": os.path.join(state["blocks"][blk]["mount"], MICRO_POOL_DIR, tkey, "_store", crel),
            })
            continue
        if need <= fresh + 1e-9:
            blk, err = _micro_create_for_plan(state, created)
            if not blk:
                raise _PoolPlanError(err or "create micro block failed")
            if state["free"][blk] + 1e-9 < need:
                raise _PoolPlanError("micro block capacity mismatch")
            state["free"][blk] -= need
            plan_nodes.append({
                "kind": "shard", "rel": crel, "src": p, "block": blk, "size": size,
                "is_dir": is_dir,
                "dest": os.path.join(state["blocks"][blk]["mount"], MICRO_POOL_DIR, tkey, "_store", crel),
            })
            continue
        if is_dir:
            anchor = state["anchor"]
            if state["free"][anchor] + 1e-9 < cfg["overhead"]:
                raise _PoolPlanError("anchor block lacks room for shard view dirs")
            state["free"][anchor] -= cfg["overhead"]
            plan_nodes.append({"kind": "dir", "rel": crel})
            _plan_pool_children(p, crel, state, cfg, created, plan_nodes, tkey)
            continue
        raise _PoolPlanError("entry too large for micro block: %s (%.2f MiB)" % (name, size))


def _micro_create_for_plan(state, created):
    idx = state["idx"]
    rec, err = _micro_new_block(idx)
    if not rec:
        return None, err
    cfg = state["cfg"]
    state["blocks"][rec["key"]] = rec
    state["free"][rec["key"]] = _micro_usable_free(idx, rec, cfg)
    created.append(rec["key"])
    return rec["key"], None


def _pool_view_path(block_rec, tkey):
    return os.path.join(block_rec["mount"], MICRO_POOL_DIR, tkey)


def _cleanup_pool_store(idx, tkey, block_keys=None):
    """清理某目标在各微块上的存储目录与可见目录（仅用于回滚/重建前）。"""
    for k in (block_keys if block_keys is not None else list(idx["volumes"])):
        rec = idx["volumes"].get(k) or {}
        mnt = rec.get("mount") or ""
        if mnt:
            shutil.rmtree(os.path.join(mnt, MICRO_POOL_DIR, tkey), ignore_errors=True)
    for rec in idx["volumes"].values():
        if rec.get("kind") == "micro" and rec.get("mount"):
            shutil.rmtree(os.path.join(rec["mount"], MICRO_POOL_DIR, tkey), ignore_errors=True)


def pool_target(t, idx=None, force=False):
    """把单个目标目录树分片散放到微块池；原路径保持透明可读。

    流程：规划（B.F.D. 选块，必要时按内存压力门控建新微块）→ 复制到存储分片 →
    完整字节/条目校验 → 原子切换原路径软链到可见目录 → 清理旧副本。
    任意步骤失败均回滚：原目录/旧卷原样保留，新建空微块卸载，0 数据丢失、0 悬空。
    """
    idx = idx if idx is not None else load_index()
    cfg = _micro_cfg()
    tkey = str(t.get("key") or "")
    src = t.get("src") or ""
    if not tkey or not src:
        return {"ok": False, "error": "missing key/src"}
    e_old = idx["targets"].get(tkey) or {}
    if e_old.get("pool"):
        if os.path.islink(src) and os.path.realpath(src) == os.path.realpath(e_old.get("dest") or ""):
            return {"ok": True, "already_pooled": True, "src": src, "dest": e_old.get("dest"),
                    "vol_key": e_old.get("vol_key")}
        return {"ok": False, "error": "existing pool state mismatch", "key": tkey}
    was_link = os.path.islink(src)
    if was_link:
        content = os.path.realpath(src)
        if not _under(content, _managed_roots(t)):
            return {"ok": False, "error": "external symlink refused", "src": src, "target": content}
    else:
        content = src
    if not os.path.isdir(content):
        return {"ok": False, "error": "source missing", "src": content}
    # 根目录/卷挂载点本身不可被池化（否则切换后清理旧位置会误删整卷/整个状态根）
    c_real = os.path.realpath(content)
    root_guards = [os.path.realpath(x) for x in (
        part_root(), os.environ.get("WB_RAM_MNT", SHARED_MNT), BACK_ROOT, RAM_HOME) if x]
    if c_real in root_guards:
        return {"ok": False, "error": "refuse to pool volume root", "src": src}
    # 同卷内池化也允许（force=True 可跳过活跃检查；自动调度由调用方先做静默门控）
    blocks = _micro_blocks(idx)
    state = {"idx": idx, "cfg": cfg,
             "blocks": dict(blocks),
             "free": {k: _micro_usable_free(idx, r, cfg) for k, r in blocks.items()},
             "anchor": None}
    created = []
    visible_root = ""
    switched = False
    old_tmp = ""
    old_real = content
    plan_nodes = []
    try:
        if not state["blocks"]:
            ak, err = _micro_create_for_plan(state, created)
            if not ak:
                raise _PoolPlanError(err or "create anchor block failed")
            state["anchor"] = ak
        else:
            ak = max(state["free"], key=lambda k: (state["free"][k], k))
            if state["free"][ak] + 1e-9 < cfg["overhead"] * 2:
                nk, err = _micro_create_for_plan(state, created)
                if not nk:
                    raise _PoolPlanError(err or "create anchor block failed")
                ak = nk
            state["anchor"] = ak
        state["free"][ak] -= cfg["overhead"]
        visible_root = os.path.join(state["blocks"][ak]["mount"], MICRO_POOL_DIR, tkey, "_view")
        if os.path.lexists(visible_root):
            raise _PoolPlanError("pool view already exists: %s" % visible_root)
        _plan_pool_children(content, "", state, cfg, created, plan_nodes, tkey)
        # 所有涉及的块上不得残留同名 store 目录（避免与历史失败数据混合）
        for blk, rec in state["blocks"].items():
            sp = os.path.join(rec["mount"], MICRO_POOL_DIR, tkey)
            if os.path.lexists(sp):
                raise _PoolPlanError("pool store already exists on %s" % blk)
        os.makedirs(visible_root, exist_ok=False)
        for node in plan_nodes:
            if node["kind"] == "dir":
                os.makedirs(os.path.join(visible_root, node["rel"]), exist_ok=True)
                continue
            dest = node["dest"]
            if os.path.lexists(dest):
                raise _PoolPlanError("shard destination exists: %s" % dest)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            _merge_copy(node["src"], dest)
            link = os.path.join(visible_root, node["rel"])
            os.makedirs(os.path.dirname(link), exist_ok=True)
            os.symlink(dest, link)
        # 完整性校验：原树真实字节/条目数 == 全部分片之和，不等则整体回滚
        src_bytes, src_count = _tree_stats(content)
        pool_bytes, pool_count = 0, 0
        for node in plan_nodes:
            if node["kind"] != "shard":
                continue
            b, n = _tree_stats(node["dest"])
            pool_bytes += b
            pool_count += n
        if (src_bytes, src_count) != (pool_bytes, pool_count):
            raise _PoolPlanError("verify mismatch src=%d/%d pool=%d/%d"
                                 % (src_bytes, src_count, pool_bytes, pool_count))
        shards = [{"rel": n["rel"], "link": os.path.join(visible_root, n["rel"]),
                   "dest": n["dest"], "vol_key": n["block"],
                   "size_mib": round(n["size"], 2), "is_dir": bool(n["is_dir"])}
                  for n in plan_nodes if n["kind"] == "shard"]
        if not shards:
            # 空目录：保留可见空目录即可（也占一个微块上的目录，便于后续写入）
            pass
        if was_link:
            old_real = os.path.realpath(src)
            _relink(src, visible_root)
        else:
            old_tmp = src + ".wbpool_tmp_%d" % os.getpid()
            os.rename(src, old_tmp)
            try:
                os.symlink(visible_root, src)
            except OSError:
                os.rename(old_tmp, src)
                raise
        switched = True
        owner = e_old.get("owner_key")
        entry = {
            "src": src, "dest": visible_root, "vol_key": ak,
            "app_key": t.get("app") or e_old.get("app_key") or ak,
            "name": t.get("name") or e_old.get("name") or tkey,
            "size_mib": 0.0, "borrowed_from": None, "pool": True,
            "pool_shards": shards, "ts": int(time.time()),
        }
        if owner:
            entry["owner_key"] = owner
        idx["targets"][tkey] = entry
        entry["size_mib"] = _pool_usage_mib(entry)
        save_index(idx)
    except (OSError, shutil.Error, _PoolPlanError) as e:
        # 回滚：恢复原路径 -> 删除可见目录/分片存储 -> 卸载本次新建空微块
        if switched:
            try:
                if was_link:
                    _relink(src, old_real)
                else:
                    if os.path.islink(src):
                        os.unlink(src)
                    if old_tmp and os.path.isdir(old_tmp):
                        os.rename(old_tmp, src)
            except OSError:
                pass
        try:
            if visible_root:
                shutil.rmtree(visible_root, ignore_errors=True)
            _cleanup_pool_store(idx, tkey, list(state["blocks"].keys()))
        except OSError:
            pass
        _micro_release_created(idx, created)
        if tkey not in idx["targets"] or e_old:
            if e_old:
                idx["targets"][tkey] = e_old
        return {"ok": False, "error": str(e), "key": tkey, "rolled_back": True,
                "released_blocks": created}
    # 成功提交后清理旧位置副本（RAM 旧卷/共享卷/旧物理目录），释放旧卷空间
    if was_link:
        try:
            if old_real and os.path.realpath(old_real) != os.path.realpath(visible_root) \
                    and _under(old_real, [part_root(), os.environ.get("WB_RAM_MNT", SHARED_MNT), BACK_ROOT]):
                if os.path.isdir(old_real) and not os.path.islink(old_real):
                    shutil.rmtree(old_real, ignore_errors=True)
                elif os.path.isfile(old_real):
                    os.unlink(old_real)
        except OSError:
            pass
        old_cleanup = "done"
    else:
        try:
            if old_tmp and os.path.isdir(old_tmp):
                shutil.rmtree(old_tmp, ignore_errors=True)
        except OSError:
            pass
        old_cleanup = "done"
    e = idx["targets"][tkey]
    return {"ok": True, "pooled": True, "src": src, "dest": visible_root, "vol_key": ak,
            "blocks": sorted({sh["vol_key"] for sh in e["pool_shards"]} | {ak}),
            "shards": len(e["pool_shards"]), "size_mib": e["size_mib"],
            "created_blocks": created, "old_cleanup": old_cleanup}


def _block_referenced(idx, key):
    """微块是否仍被任何目标引用（含未标记 pool 的逐文件分片目标/遗留目标）。

    历史缺陷：卸载仅检查 pool_shards，逐文件目标（vol_key=block 或 dest 位于块内）
    仍指向该块，整卷卸载后文件直接消失、应用访问悬空。释放前必须全量保守检查。
    """
    rec = (idx.get("volumes") or {}).get(key) or {}
    root = os.path.realpath(rec.get("mount") or "")
    base = os.path.basename(root)
    if not root:
        return False
    for e in (idx.get("targets") or {}).values():
        if not isinstance(e, dict):
            continue
        if e.get("vol_key") == key:
            return True
        for p in (e.get("dest"), e.get("src")):
            if not p:
                continue
            rp = os.path.realpath(p) if os.path.islink(p) else os.path.abspath(p)
            if rp == root or rp.startswith(root + os.sep):
                return True
            # 已卸载块（realpath 解析到未挂载目录本身）下的路径仍按挂载前缀识别
            if base and (os.sep + base + os.sep) in rp and "Partitions" in rp:
                return True
        for sh in e.get("pool_shards") or []:
            if sh.get("vol_key") == key:
                return True
            d = sh.get("dest") or ""
            if d:
                rd = os.path.realpath(d) if os.path.islink(d) else os.path.abspath(d)
                if rd == root or rd.startswith(root + os.sep):
                    return True
    return False


def _pool_items_on_block(idx, key):
    """枚举位于指定微块上的可迁移单元：锚点可见目录里的直写真实文件 + 其它块上的分片。"""
    rec = idx["volumes"].get(key) or {}
    root = os.path.realpath(rec.get("mount") or "")
    out = []
    if not root:
        return out
    for tkey, e in idx["targets"].items():
        if not e.get("pool"):
            continue
        vis = e.get("dest") or ""
        vis_real = os.path.realpath(vis) if vis else ""
        if e.get("vol_key") == key and os.path.isdir(vis):
            for dp, dirs, files in os.walk(vis, followlinks=False):
                dirs[:] = [d for d in dirs if d not in _FS_NOISE
                           and not os.path.islink(os.path.join(dp, d))]
                for fn in files:
                    if fn in _FS_NOISE:
                        continue
                    p = os.path.join(dp, fn)
                    if os.path.islink(p):
                        continue
                    rel = os.path.relpath(p, vis)
                    out.append({"type": "direct", "tkey": tkey, "rel": rel,
                                "link": p, "real": p, "vol_key": key,
                                "size": _entry_size_mib(p), "age": _item_age_sec(p),
                                "moved_at": _LAST_MOVE_TS.get((tkey, rel), 0.0)})
        for i, sh in enumerate(e.get("pool_shards") or []):
            if sh.get("vol_key") != key:
                continue
            dest = sh.get("dest") or ""
            link = sh.get("link") or ""
            if not dest:
                continue
            rp = os.path.realpath(dest)
            if not (rp == root or rp.startswith(root + os.sep)):
                continue
            if not (os.path.isdir(dest) or os.path.isfile(dest)) or os.path.islink(dest):
                continue
            if os.path.isdir(dest) and _contains_symlink(dest):
                continue
            out.append({"type": "shard", "tkey": tkey, "rel": sh.get("rel") or os.path.basename(dest),
                        "link": link, "real": dest, "vol_key": key, "shard_idx": i,
                        "size": _entry_size_mib(dest), "age": _item_age_sec(dest),
                        "moved_at": float(sh.get("moved_at") or 0.0),
                        "is_dir": bool(sh.get("is_dir", os.path.isdir(dest)))})
    return out


def _rebase_shard_links(e, old_prefix, new_prefix):
    """存储目录整体搬迁后，修正嵌套在其中的子分片软链记录路径。"""
    if not old_prefix or not new_prefix or old_prefix == new_prefix:
        return
    for sh in e.get("pool_shards") or []:
        link = sh.get("link") or ""
        if link == old_prefix or link.startswith(old_prefix + os.sep):
            sh["link"] = new_prefix + link[len(old_prefix):]


def _move_pool_item(idx, item, dest_block, cfg):
    """把一个直写文件/分片存储目录搬到目标微块，并维护透明软链与索引。"""
    e = idx["targets"][item["tkey"]]
    drec = idx["volumes"][dest_block]
    old_real = item["real"]
    old_link = item["link"]
    rel = item["rel"]
    orig_rel = rel
    now = time.time()
    new_dest = os.path.join(drec["mount"], MICRO_POOL_DIR, item["tkey"], "_store", rel)
    if os.path.lexists(new_dest):
        base_rel = rel
        n = 1
        while os.path.lexists(new_dest):
            rel = "%s.m%d" % (base_rel, n)
            new_dest = os.path.join(drec["mount"], MICRO_POOL_DIR, item["tkey"], "_store", rel)
            n += 1
    os.makedirs(os.path.dirname(new_dest), exist_ok=True)
    _merge_move(old_real, new_dest)
    if item["type"] == "shard":
        sh = e["pool_shards"][item["shard_idx"]]
        sh.update({"dest": new_dest, "vol_key": dest_block, "rel": rel,
                   "moved_at": now,
                   "size_mib": round(_entry_size_mib(new_dest), 2)})
        _rebase_shard_links(e, old_real, new_dest)
        if old_link and os.path.islink(old_link):
            try:
                os.unlink(old_link)
                os.symlink(new_dest, old_link)
            except OSError:
                pass
    else:
        try:
            if os.path.lexists(old_link):
                os.unlink(old_link)
            os.symlink(new_dest, old_link)
        except OSError:
            pass
        e.setdefault("pool_shards", []).append({
            "rel": rel, "link": old_link, "dest": new_dest, "vol_key": dest_block,
            "moved_at": now,
            "size_mib": round(_entry_size_mib(new_dest), 2),
            "is_dir": bool(item.get("is_dir", os.path.isdir(new_dest))),
        })
    _LAST_MOVE_TS[(item["tkey"], orig_rel)] = now
    if len(_LAST_MOVE_TS) > 4096:
        for k, ts in list(_LAST_MOVE_TS.items()):
            if now - ts > max(600.0, MICRO_MOVE_COOLDOWN_SEC * 2):
                _LAST_MOVE_TS.pop(k, None)
    e["size_mib"] = _pool_usage_mib(e)
    return True


def _gc_orphan_pool_shards(idx):
    """回收应用经可见路径删除/替换后遗留的孤立分片存储，避免微块空间泄漏。"""
    removed = []
    dirty = False
    for tkey, e in idx["targets"].items():
        if not e.get("pool"):
            continue
        keep = []
        for sh in e.get("pool_shards") or []:
            link = sh.get("link") or ""
            dest = sh.get("dest") or ""
            if not dest or not os.path.lexists(dest):
                dirty = True
                continue
            link_ok = os.path.islink(link) and os.path.realpath(link) == os.path.realpath(dest)
            if not link_ok:
                try:
                    if os.path.isdir(dest) and not os.path.islink(dest):
                        shutil.rmtree(dest, ignore_errors=True)
                    else:
                        os.unlink(dest)
                    removed.append({"key": tkey, "rel": sh.get("rel"), "vol_key": sh.get("vol_key")})
                    dirty = True
                    continue
                except OSError:
                    keep.append(sh)
                    continue
            keep.append(sh)
        e["pool_shards"] = keep
        e["size_mib"] = _pool_usage_mib(e)
    if dirty:
        save_index(idx)
    return removed


def micro_balance(idx=None, idle_sec=120, max_moves=32):
    """微块池智能再平衡：孤立分片回收 + 高水位迁出 + 低水位合并卸载（仅静默分片，RAM→RAM）。"""
    idx = idx if idx is not None else load_index()
    cfg = _micro_cfg()
    now = time.time()
    moved, released, created, blocked = [], [], [], []
    gc = _gc_orphan_pool_shards(idx)
    try:
        _swap_mib, anti_swap = _swap_pressure()
    except Exception:
        anti_swap = False
    blocks = _micro_blocks(idx)
    if not blocks:
        return {"ok": True, "moved": moved, "released": released, "created": created,
                "blocked": blocked, "gc": gc}
    # 1) 高水位 / 余量不足：迁出静默单元到其它有空间微块，没有空间才按门控建新块
    order = sorted(blocks, key=lambda k: (free_mib(blocks[k]["mount"]) / max(1.0, float(blocks[k].get("size_mib") or cfg["block"])), k))
    for key in order:
        if len(moved) >= max_moves:
            break
        rec = idx["volumes"].get(key)
        if not rec or rec.get("status") != "active" or not is_mounted(rec.get("mount") or ""):
            continue
        size = float(rec.get("size_mib") or cfg["block"])
        used = max(0.0, size - free_mib(rec["mount"]))
        ratio = used / max(1.0, size)
        usable = _micro_usable_free(idx, rec, cfg)
        # 余量低于半份 reserve 即需分流，不等到 85% 绝对高水位才动（避免 8MiB 卷 82% 无路可走）
        if ratio <= cfg["high"] + 1e-9 and usable >= cfg["reserve"] * 0.5:
            continue
        items = [it for it in _pool_items_on_block(idx, key)
                 if it["age"] >= float(idle_sec) and not _move_cooling(it, now)
                 and _micro_offload_worthy(it, anti_swap)]
        items.sort(key=lambda x: (-x["size"], x["tkey"], x["rel"]))
        for item in items:
            if len(moved) >= max_moves:
                break
            other = [(k, _micro_usable_free(idx, idx["volumes"][k], cfg))
                     for k in _micro_blocks(idx) if k != key]
            # 微块都装不下时优先借共享卷富余空间，不新开物理卷
            shared_free = _shared_borrowable_mib(idx)
            if shared_free > 0.5 and "shared" not in dict(other):
                other.append(("shared", shared_free))
            fit = [(u, k) for k, u in other if u + 1e-9 >= item["size"]]
            dest_key = None
            if fit:
                # 选最贴合（剩余空间最小）的块，保持其它块有整块空闲便于卸载
                fit.sort(key=lambda x: (x[0] - item["size"], x[1]))
                dest_key = fit[0][1]
            elif len(_micro_blocks(idx)) < cfg["max_blocks"]:
                nrec, err = _micro_new_block(idx)
                if nrec:
                    created.append(nrec["key"])
                    dest_key = nrec["key"]
                else:
                    blocked.append({"vol": key, "item": item["rel"], "reason": err})
            if not dest_key:
                blocked.append({"vol": key, "item": item["rel"], "reason": "no free micro block"})
                break
            try:
                _move_pool_item(idx, item, dest_key, cfg)
                moved.append({"key": item["tkey"], "from": key, "to": dest_key,
                              "unit": item["rel"], "size_mib": round(item["size"], 2)})
                save_index(idx)
            except (OSError, shutil.Error) as e:
                blocked.append({"vol": key, "item": item["rel"], "reason": str(e)})
                continue
            # 迁出后重新评估本块压力：一旦低于高水位且余量恢复即停止搬迁本块
            rec_now = idx["volumes"].get(key) or {}
            if rec_now.get("status") == "active" and is_mounted(rec_now.get("mount") or ""):
                sz_now = float(rec_now.get("size_mib") or cfg["block"])
                u_now = max(0.0, sz_now - free_mib(rec_now["mount"]))
                if u_now / max(1.0, sz_now) <= cfg["high"] + 1e-9 \
                        and _micro_usable_free(idx, rec_now, cfg) >= cfg["reserve"] * 0.5:
                    break
    # 2) 低水位数据块：清空全部分片后整卷卸载归还真实内存（保留锚点块）
    anchors = {e.get("vol_key") for e in idx["targets"].values() if e.get("pool")}
    for _round in range(4):
        progressed = False
        low_with_items = []
        for key, rec in _micro_blocks(idx).items():
            if key in anchors:
                continue
            size = float(rec.get("size_mib") or cfg["block"])
            used = max(0.0, size - free_mib(rec["mount"]))
            if used / max(1.0, size) > cfg["low"] + 1e-9:
                continue
            items = _pool_items_on_block(idx, key)
            if items:
                low_with_items.append((used, key, items))
        for used, key, items in sorted(low_with_items):
            if key not in _micro_blocks(idx):
                continue
            # 低水位合并需清空整块才能卸载归还物理内存，仅受静默/冷却约束，不设最小收益阈值
            if any(it["age"] < float(idle_sec) or _move_cooling(it, now) for it in items):
                continue  # 活跃写入或迁移冷却期内：不强行搬动，避免 ping-pong 与干扰应用
            if not all(_micro_offload_worthy(it, anti_swap) for it in items):
                continue  # 存在低于迁移收益阈值的单元：整块无法清空，部分搬迁只会制造抖动
            for item in sorted(items, key=lambda x: -x["size"]):
                others = []
                for k in _micro_blocks(idx):
                    if k == key:
                        continue
                    u = _micro_usable_free(idx, idx["volumes"][k], cfg)
                    if u + 1e-9 >= item["size"]:
                        krec = idx["volumes"][k]
                        kused = max(0.0, float(krec.get("size_mib") or cfg["block"])
                                    - free_mib(krec["mount"]))
                        # 锚点块优先长期保留；其次选已用较多的块，避免搬进空块后又反复搬
                        others.append(((0 if k in anchors else 1, -kused, k), k))
                if not others:
                    break
                others.sort()
                dk = others[0][1]
                try:
                    _move_pool_item(idx, item, dk, cfg)
                    moved.append({"key": item["tkey"], "from": key, "to": dk,
                                  "unit": item["rel"], "size_mib": round(item["size"], 2)})
                    save_index(idx)
                    progressed = True
                except (OSError, shutil.Error):
                    break
        # 卸载已清空的非锚点微块（确认无任何软链指向该块挂载点）
        for key in sorted(list(_micro_blocks(idx)),
                          key=lambda k: (free_mib(_micro_blocks(idx)[k]["mount"]), k), reverse=True):
            if key in anchors or key not in _micro_blocks(idx):
                continue
            rec = idx["volumes"][key]
            if _pool_items_on_block(idx, key) or _block_referenced(idx, key):
                continue
            root = os.path.realpath(rec["mount"])
            refs = 0
            for e in idx["targets"].values():
                if not e.get("pool"):
                    continue
                for p in [e.get("dest")] + [s.get("link") for s in (e.get("pool_shards") or [])]:
                    if p and os.path.islink(p):
                        rp = os.path.realpath(p)
                        if rp == root or rp.startswith(root + os.sep):
                            refs += 1
            if refs:
                continue
            d = detach_volume(key, idx, force=True)
            if d.get("ok"):
                released.append({"key": key, "mib": int(rec.get("size_mib") or cfg["block"])})
                progressed = True
        if not progressed:
            break
    if moved or released:
        for e in idx["targets"].values():
            if e.get("pool"):
                e["size_mib"] = _pool_usage_mib(e)
        save_index(idx)
    return {"ok": True, "moved": moved, "released": released, "created": created,
            "blocked": blocked, "gc": gc}


def micro_status(idx=None):
    idx = idx if idx is not None else load_index()
    cfg = _micro_cfg()
    blocks = {}
    for k, rec in _micro_blocks(idx).items():
        size = float(rec.get("size_mib") or cfg["block"])
        used = max(0.0, size - free_mib(rec["mount"]))
        blocks[k] = {"size_mib": size, "used_mib": round(used, 2),
                     "used_ratio": round(used / max(1.0, size), 3),
                     "targets_anchored": [tk for tk, e in idx["targets"].items()
                                          if e.get("pool") and e.get("vol_key") == k],
                     "shards": sum(1 for e in idx["targets"].values()
                                   for s in (e.get("pool_shards") or []) if s.get("vol_key") == k)}
    pools = {tk: {"dest": e.get("dest"), "vol_key": e.get("vol_key"),
                  "shards": len(e.get("pool_shards") or []), "size_mib": e.get("size_mib")}
             for tk, e in idx["targets"].items() if e.get("pool")}
    return {"ok": True, "block_mib": cfg["block"], "blocks": blocks, "pools": pools}


def _rebuild_pool_view(e):
    """卷重建后按索引分片记录重建可见目录与软链，避免悬空。"""
    vis = e.get("dest") or ""
    if not vis:
        return 0
    os.makedirs(vis, exist_ok=True)
    n = 0
    for sh in e.get("pool_shards") or []:
        dest = sh.get("dest") or ""
        link = sh.get("link") or ""
        if not dest or not link:
            continue
        try:
            if not os.path.lexists(dest):
                if sh.get("is_dir"):
                    os.makedirs(dest, exist_ok=True)
                else:
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    open(dest, "ab").close()
            os.makedirs(os.path.dirname(link), exist_ok=True)
            if os.path.lexists(link) and not os.path.islink(link):
                continue
            if os.path.islink(link):
                if os.readlink(link) == dest:
                    continue
                os.unlink(link)
            os.symlink(dest, link)
            n += 1
        except OSError:
            pass
    return n


def micro_pool_tick(idx=None, idle_sec=120):
    """守护周期：把静默的大目标池化为微块分片，再执行微块再平衡/回收。"""
    idx = idx if idx is not None else load_index()
    cfg = _micro_cfg()
    if not cfg["enabled"]:
        return {"ok": True, "pooled": [], "failed": [], "moved": [], "released": [],
                "created": [], "blocked": []}
    pooled, failed = [], []
    part_real = os.path.realpath(part_root())
    for tkey, e in list(idx["targets"].items()):
        if e.get("pool"):
            continue
        src = e.get("src") or ""
        if not src or not os.path.islink(src):
            continue
        rp = os.path.realpath(src)
        dest = e.get("dest") or ""
        if not dest or rp != os.path.realpath(dest):
            continue
        # 仅处理挂载内存盘上的静默目录，物理 backing/空闲卷回退不自动池化
        # 共享卷为多程序共用大池、不能单独缩容：从中迁出会新增微块而旧卷仍占内存，不自动池化
        if (e.get("vol_key") or "shared") == "shared":
            continue
        mounted_ram = _under(rp, [part_real, os.environ.get("WB_RAM_MNT", SHARED_MNT)])
        if not mounted_ram or not os.path.isdir(rp):
            continue
        size = _entry_size_mib(rp)
        if size < cfg["threshold"] or size <= 0:
            continue
        if path_max_age(rp) < float(idle_sec):
            continue
        t = {"key": tkey, "src": src, "backing": os.path.join(BACK_ROOT, tkey),
             "app": e.get("app_key") or "", "name": e.get("name") or tkey}
        r = pool_target(t, idx)
        if r.get("ok"):
            pooled.append({"key": tkey, "vol_key": r.get("vol_key"),
                           "blocks": r.get("blocks") or [], "shards": r.get("shards", 0),
                           "size_mib": r.get("size_mib", 0)})
        else:
            failed.append({"key": tkey, "error": r.get("error")})
    bal = micro_balance(idx, idle_sec=idle_sec)
    return {"ok": True, "pooled": pooled, "failed": failed, "moved": bal.get("moved") or [],
            "released": bal.get("released") or [], "created": bal.get("created") or [],
            "blocked": bal.get("blocked") or []}


def pool_rebalance(idx=None, reserve_mib=FREE_RESERVE_MIB, idle_sec=120,
                   swap_mib=None, max_moves=16):
    """全卷池化智能调度：所有分区统一视作可借用/承接的内存池。

    1. 爆满卷优先把静默目标 RAM→RAM 分流到多个富余卷（不限单区），先分流后扩容；
    2. 低利用卷把静默目标合并到其它卷，腾空后整卷卸载归还真实物理内存；
    3. 全程仅 RAM→RAM 搬运 + 原子换链，零 backing/SSD 写入、0 悬空；
    4. Swap 压力 >= ANTI_SWAP_THRESHOLD_MIB 时缩短静默门限并加速回收。
    """
    idx = idx if idx is not None else load_index()
    if swap_mib is None:
        swap_mib, anti_swap = _swap_pressure()
    else:
        swap_mib = float(swap_mib)
        anti_swap = swap_mib >= ANTI_SWAP_THRESHOLD_MIB
    idle = min(float(idle_sec), 30.0) if anti_swap else float(idle_sec)
    now = time.time()
    vols = {}
    for k, rec in idx["volumes"].items():
        if k == "hot_io":
            continue  # 编译热文件差异化专用卷，不参与池化合并/释放
        if rec.get("kind") == "webcache":
            continue  # 浏览器内核缓存专用卷：由 .ram_browser_cache 自管理容量/清理
        if "__resize" in k or rec.get("kind") == "micro" \
                or rec.get("status") != "active" or not is_mounted(rec["mount"]):
            continue
        # slice 成员由小卷池统一增减/卸载；这里再按低利用整卷释放会与 slice_pool
        # 的 grow 形成「建 slice → 池释放 → 再建」的无限抖动。
        if k.startswith("s_") and "__" not in k and k.rsplit("_", 1)[-1].isdigit():
            continue
        size = float(rec.get("size_mib") or 0)
        vols[k] = {"size": size, "free": free_mib(rec["mount"]), "mount": rec["mount"],
                   "kind": rec.get("kind", "partition"), "root": os.path.realpath(rec["mount"]),
                   "auto_rebuild_at": float(rec.get("auto_rebuild_at") or 0)}
    t_by_vol = {k: [] for k in vols}
    for tkey, e in idx["targets"].items():
        vk = e.get("vol_key")
        if vk not in vols:
            continue
        src, dest = e.get("src") or "", e.get("dest") or ""
        if not (os.path.islink(src) and os.path.realpath(src) == os.path.realpath(dest)):
            continue
        rp = os.path.realpath(dest)
        root = vols[vk]["root"]
        if rp != root and not rp.startswith(root + os.sep):
            continue
        t_by_vol[vk].append({"key": tkey, "src": src, "dest": dest,
                             "backing": e.get("backing") or "",
                             "app": e.get("app_key") or vk,
                             "size_mib": max(0.01, round(_tree_mib(dest), 2)),
                             "age": path_max_age(dest),
                             "moved_at": float(e.get("last_move_ts") or 0)})
    moved, released = [], []
    touched_dest = set()

    def pick_donor(need, exclude):
        cands = [(v["free"] - need - reserve_mib, -v["free"], k)
                 for k, v in vols.items() if k not in exclude
                 and v["free"] >= need + reserve_mib]
        if not cands:
            return None
        cands.sort(reverse=True)
        return cands[0][2]

    def move_one(item, from_key, to_key):
        dest = os.path.join(vols[to_key]["mount"], item["key"])
        if os.path.isdir(dest) and os.listdir(dest):
            return False
        t = {"key": item["key"], "src": item["src"], "backing": item["backing"], "app": item["app"]}
        r = _move_linked_dir(t, to_key, dest, item["dest"], idx)
        if not r.get("ok"):
            return False
        vols[to_key]["free"] = max(0.0, vols[to_key]["free"] - item["size_mib"])
        vols[from_key]["free"] = min(vols[from_key]["size"], vols[from_key]["free"] + item["size_mib"])
        t_by_vol[from_key] = [x for x in t_by_vol[from_key] if x["key"] != item["key"]]
        item["dest"] = dest
        t_by_vol[to_key].append(item)
        idx["targets"].setdefault(item["key"], {})["last_move_ts"] = now
        _POOL_LAST_MOVE_TS[item["key"]] = now
        touched_dest.add(to_key)
        moved.append({"key": item["key"], "from": from_key, "to": to_key,
                      "size_mib": item["size_mib"]})
        return True

    # 1) 爆满卷 → 全池多个富余卷分流（按静默目标从大到小）
    for vk in sorted(vols, key=lambda k: vols[k]["free"]):
        if len(moved) >= max_moves:
            break
        if vols[vk]["free"] >= reserve_mib + 8:
            continue
        for item in sorted(t_by_vol[vk], key=lambda x: -x["size_mib"]):
            if len(moved) >= max_moves or vols[vk]["free"] >= reserve_mib + 8:
                break
            if item["age"] < idle or _pool_cooling(item, now):
                continue
            if not _pool_offload_worthy(item, anti_swap):
                continue  # 极小目录搬移收益为负，只在 Swap 高压时强制分流
            dk = pick_donor(item["size_mib"], {vk})
            if dk:
                move_one(item, vk, dk)

    # 2) 低利用卷 → 合并到其它卷并整卷卸载回收真实内存
    for vk in sorted(t_by_vol,
                     key=lambda k: (vols[k]["size"] - vols[k]["free"]) / max(1.0, vols[k]["size"])):
        if len(moved) >= max_moves or vk not in vols:
            break
        if vols[vk]["kind"] == "shared" or vk in touched_dest:
            continue  # 本轮接收过分流数据的卷不立即合并，避免同一目录被搬回原卷振荡
        util = (vols[vk]["size"] - vols[vk]["free"]) / max(1.0, vols[vk]["size"])
        if util >= (0.55 if anti_swap else CONSOLIDATE_UTIL_RATIO):
            continue
        items = sorted(t_by_vol[vk], key=lambda x: -x["size_mib"])
        if any(i["age"] < idle or _pool_cooling(i, now) for i in items):
            continue
        if not all(_pool_offload_worthy(i, anti_swap) for i in items):
            continue  # 卷内存在不搬/过小目标时整卷无法释放，禁止部分搬迁导致与它卷来回振荡
        ok_all = True
        moved_keys = {x["key"] for x in moved}
        for item in items:
            if item["key"] in moved_keys:
                ok_all = False
                break
            if not _pool_offload_worthy(item, anti_swap):
                # 极小目录收益为负：不搬。剩余项仍继续合并；整卷因该项残留而保留，属保守正确。
                continue
            dk = pick_donor(item["size_mib"], {vk})
            if not dk or not move_one(item, vk, dk):
                ok_all = False
                break
        if (ok_all and not [e for e in idx["targets"].values() if e.get("vol_key") == vk]
                and time.time() - vols[vk]["auto_rebuild_at"] >= 300
                and not _volume_busy(vols[vk]["mount"])):
            d = detach_volume(vk, idx, force=True)
            if d.get("ok"):
                released.append({"key": vk, "mib": int(vols[vk]["size"])})
                vols.pop(vk, None)
    if moved or released:
        save_index(idx)
        sync_finder_root(idx)
    return {"ok": True, "moved": moved, "released": released,
            "freed_mib": round(sum(r["mib"] for r in released), 1),
            "swap_mib": swap_mib, "anti_swap": anti_swap}


def auto_scale_volumes(idx=None, swap_mib=None):
    """周期自扩容与低负载缩容：先池化调度，Swap 高压时禁止新增真实内存占用。

    卡顿防护：运行中整卷复制+卸载换卷（resize_volume）会造成挂载点短暂不可用与内存峰值，
    默认委托给小卷池（.ram_slice_pool）增量增减 slice；仅显式 WB_VOLUME_RESIZE=1 或
    fake 测试模式保留旧换卷路径。
    """
    if (os.environ.get("WB_RAM_PARTITIONS_FAKE") != "1"
            and os.environ.get("WB_VOLUME_RESIZE", "0") != "1"):
        return {"ok": True, "events": [], "delegated": "slice_pool"}
    idx = idx if idx is not None else load_index()
    if swap_mib is None:
        swap_mib, anti_swap = _swap_pressure()
    else:
        swap_mib = float(swap_mib)
        anti_swap = swap_mib >= ANTI_SWAP_THRESHOLD_MIB
    events = []
    now = time.time()
    for key, rec in list(idx["volumes"].items()):
        if ("__resize" in key or rec.get("status") != "active"
                or rec.get("kind") in ("shared", "micro", "webcache")
                or not is_mounted(rec["mount"])):
            continue
        if now - _RESIZE_FAIL_AT.get(key, 0) < _RESIZE_COOLDOWN_SEC:
            continue  # 卷忙导致 detach 失败时冷却，避免每周期反复建/删临时卷
        size = int(rec["size_mib"])
        free = free_mib(rec["mount"])
        used = max(0.0, size - free)
        grow_floor = max(FREE_RESERVE_MIB, min(size * AUTO_GROW_FREE_RATIO, AUTO_GROW_MIN_FREE_MIB))
        if free < grow_floor and size < MAX_VOL_MIB:
            if anti_swap:
                continue  # 系统 Swap 高压：不再扩张内存盘，交给 pool_rebalance 分流/回收
            nxt = min(MAX_VOL_MIB, max(size + adaptive_step_mib(size), int(size * 1.5)))
            ok_grow, _ = _growth_gate(nxt - size)
            if not ok_grow:
                continue  # 物理内存压力：不记失败冷却，内存恢复后可立即右调
            r = resize_volume(key, nxt, idx)
            if r.get("ok"):
                _RESIZE_FAIL_AT.pop(key, None)
                _GROWN_AT[key] = now
                events.append({"key": key, "action": "grow", "from": size, "to": nxt})
            else:
                _RESIZE_FAIL_AT[key] = now
            continue
        has_targets = any(isinstance(t, dict) and t.get("vol_key") == key
                          and t.get("src") and os.path.islink(t["src"])
                          for t in (idx.get("targets") or {}).values())
        if (size > MIN_VOL_MIB * 2 and not has_targets
                and now - _GROWN_AT.get(key, 0) >= SHRINK_AFTER_GROW_S
                and used / max(1.0, size) < SHRINK_THRESHOLD_RATIO):
            headroom = max(FREE_RESERVE_MIB, SHRINK_HEADROOM_MIB)
            target = max(MIN_VOL_MIB, adaptive_tier_mib(used + headroom))
            if target < size:
                r = resize_volume(key, target, idx)
                if r.get("ok"):
                    _RESIZE_FAIL_AT.pop(key, None)
                    events.append({"key": key, "action": "shrink", "from": size, "to": target})
                else:
                    _RESIZE_FAIL_AT[key] = now
    if events:
        sync_finder_root(idx)
    return {"ok": True, "events": events}


def auto_balance(idx=None, reserve_mib=FREE_RESERVE_MIB, idle_sec=120):
    """跨区文件索引调度：专有卷不足时借最大空闲卷，空闲后自动归还。"""
    idx = idx if idx is not None else load_index()
    pol = policies(idx)
    moved = []
    vols = {k: free_mib(v["mount"]) for k, v in idx["volumes"].items()
            if "__resize" not in k and v.get("status") == "active"
            and v.get("kind") != "micro" and is_mounted(v["mount"])}
    # 共享卷仅以「扣除自身增长护栏后的富余」参与借调，不能把共享缓存挤爆
    shared_can = _shared_borrowable_mib(idx)
    if shared_can > 0:
        vols["shared"] = shared_can
    for app, p in pol.items():
        key = p["vol_key"]
        if key not in vols:
            continue
        own = [(tk, e) for tk, e in idx["targets"].items()
               if e.get("vol_key") == key and e.get("src") and os.path.islink(e["src"])
               and not e.get("borrowed_from")]
        if not own:
            continue
        own.sort(key=lambda x: -float(x[1].get("size_mib") or 0))
        need = max(float(e.get("size_mib") or 0) for _, e in own)
        if vols[key] >= need + reserve_mib:
            continue
        donors = [(v, k) for k, v in vols.items() if k != key and v >= need + reserve_mib]
        if not donors:
            continue
        _, donor = max(donors)
        for tk, e in own:
            if float(e.get("size_mib") or 0) < need * 0.5:
                break
            # 禁止跨卷搬运正在写入的活目录；由本卷自扩容承接热点数据
            if path_max_age(e.get("dest") or "") < idle_sec:
                continue
            t = {"key": tk, "src": e["src"], "dest": e["dest"], "backing": "",
                 "app": app, "name": e.get("name") or tk}
            r = borrow_target(t, donor, idx)
            if r.get("ok"):
                vols[donor] -= float(e.get("size_mib") or 0)
                moved.append({"key": tk, "from": key, "to": donor})
                break
    ret = reconcile(idx, reserve_mib=reserve_mib)
    if moved:
        sync_finder_root(idx)
    return {"ok": True, "borrowed": moved, "returned": ret.get("returned") or []}


def total_mib(mnt):
    """返回挂载点总容量 MiB（statvfs，零外部命令）。"""
    if not mnt or not os.path.isdir(mnt):
        return 0.0
    try:
        st = os.statvfs(mnt)
        return st.f_frsize * st.f_blocks / 1048576.0
    except OSError:
        return 0.0


def path_max_age(path, max_files=300):
    """目录内最近写入距今秒数；用于跨卷搬运前禁止触碰活跃目录。"""
    if not path or not os.path.isdir(path):
        return 0.0
    latest = 0.0  # 取最近一次写入（max mtime），不得被历史旧文件误判为静默
    count = 0
    for dp, _, names in os.walk(path, followlinks=False):
        for fn in names:
            try:
                st = os.lstat(os.path.join(dp, fn))
            except OSError:
                continue
            latest = max(latest, st.st_mtime)
            count += 1
            if count >= max_files:
                break
        if count >= max_files:
            break
    if count >= max_files:
        return 0.0  # 扫描截断：未覆盖文件可能正在写入，保守判活跃
    if latest <= 0:
        return 1e9  # 空目录视为静默
    return round(max(0.0, time.time() - latest), 1)


def volume_activity(idx, key, max_files=300):
    """按文件 mtime 与签名判定卷活跃度，替代无可靠进程判据的应用（System/Dev）。

    返回 max_age_sec（最近写入距今秒数）、signature（路径/大小/mtime 摘要）、files。
    """
    now = time.time()
    roots = [e.get("dest") or "" for e in idx["targets"].values()
             if e.get("vol_key") == key and e.get("dest")]
    latest = 0.0  # 最近写入时间；旧文件不得掩盖活跃写入
    items = []
    for root in roots:
        if not os.path.isdir(root):
            continue
        count = 0
        for dp, _, names in os.walk(root, followlinks=False):
            for fn in names:
                p = os.path.join(dp, fn)
                try:
                    st = os.lstat(p)
                except OSError:
                    continue
                latest = max(latest, st.st_mtime)
                items.append((os.path.relpath(p, root), int(st.st_size), int(st.st_mtime_ns)))
                count += 1
                if count >= max_files:
                    break
            if count >= max_files:
                break
    truncated = len(items) >= max_files
    sig = hashlib.sha1(repr(sorted(items)).encode("utf-8")).hexdigest()[:16]
    age = 0.0 if truncated else round(max(0.0, now - latest), 1)
    return {"max_age_sec": age, "signature": sig,
            "files": len(items), "roots": len(roots), "truncated": truncated}


def reconcile_links(idx=None, targets=None):
    """以真实软链为准回写索引，修复 watch-loop/缓存重建导致的索引漂移。

    场景：空闲回收把软链改到 backing 后，外部重建又把软链指回共享卷；
    索引若仍记 backing，统一调度器会漏掉共享卷上的活跃目标。
    """
    idx = idx if idx is not None else load_index()
    targets = targets if targets is not None else _app_targets()
    shared = os.path.realpath(os.environ.get("WB_RAM_MNT", SHARED_MNT))
    part_root_real = os.path.realpath(part_root())
    back_real = os.path.realpath(BACK_ROOT)
    fixed = []
    added = []
    for t in targets:
        tkey = str(t["key"])
        src = t.get("src") or ""
        if not os.path.islink(src):
            continue
        rp = os.path.realpath(src)
        managed_link = (rp == shared or rp.startswith(shared + os.sep)
                        or rp == back_real or rp.startswith(back_real + os.sep)
                        or rp == part_root_real or rp.startswith(part_root_real + os.sep))
        e = idx["targets"].get(tkey)
        if e is None:
            if not managed_link:
                continue  # 独立可变日志卷等外部软链不纳入程序卷索引
            vol_key = ""
            if rp.startswith(part_root_real + os.sep):
                vol_key = rp[len(part_root_real) + 1:].split(os.sep, 1)[0]
            e = {"src": src, "dest": rp, "vol_key": vol_key, "app_key": t.get("app") or "",
                 "name": t.get("name") or tkey, "size_mib": round(_tree_mib(rp), 2),
                 "borrowed_from": None, "ts": int(time.time())}
            idx["targets"][tkey] = e
            added.append(tkey)
            continue
        if os.path.realpath(e.get("dest") or "") == rp:
            continue
        if not managed_link:
            continue  # 外部软链绝不接管
        vol_key = ""
        if rp.startswith(part_root_real + os.sep):
            vol_key = rp[len(part_root_real) + 1:].split(os.sep, 1)[0]
        e.update({"src": src, "dest": rp, "vol_key": vol_key, "borrowed_from": None,
                  "app_key": t.get("app") or e.get("app_key") or "",
                  "size_mib": round(_tree_mib(rp), 2), "ts": int(time.time())})
        e.pop("pool", None)
        e.pop("pool_shards", None)
        fixed.append(tkey)
    if fixed or added:
        save_index(idx)
    return {"ok": True, "fixed": fixed, "added": added}


def ensure_shared_volume(idx=None):
    """把共享内存盘登记进统一索引，使其容量/占用/调度对上层透明。"""
    idx = idx if idx is not None else load_index()
    mnt = os.environ.get("WB_RAM_MNT", SHARED_MNT)
    if not is_mounted(mnt):
        if "shared" in idx["volumes"]:
            idx["volumes"].pop("shared", None)
            save_index(idx)
        return {"ok": True, "registered": False}
    rc, out, _ = _run(["/sbin/mount"], timeout=5)
    dev = ""
    if rc == 0:
        for line in out.splitlines():
            if line.startswith("/dev/") and (" on " + mnt + " ") in line:
                dev = line.split()[0]
                break
    rec = idx["volumes"].get("shared") or {}
    rec.update({"key": "shared", "app": "Shared", "kind": "shared",
                "mount": mnt, "dev": dev, "status": "active",
                "size_mib": round(total_mib(mnt), 2), "managed_by": "unified"})
    idx["volumes"]["shared"] = rec
    for tkey, e in idx["targets"].items():
        dest = e.get("dest") or ""
        if dest.startswith(os.path.realpath(mnt) + os.sep):
            e["shared_volume"] = True
    save_index(idx)
    return {"ok": True, "registered": True, "size_mib": rec["size_mib"]}


def _active_vol_mount(idx, key):
    rec = (idx.get("volumes") or {}).get(key) or {}
    mnt = rec.get("mount") or ""
    if rec.get("status") == "active" and is_mounted(mnt):
        return mnt
    return ""


def _vol_key_for_mount(idx, mnt):
    for k, rec in (idx.get("volumes") or {}).items():
        if isinstance(rec, dict) and rec.get("mount") == mnt:
            return k
    return ""


def repair_dangling_targets(idx=None):
    """修复索引中指向已释放/缺失微块的悬空托管目标，恢复应用可用目录/文件（0 悬空）。

    根因：旧版释放微块时只检查 pool_shards，逐文件目标/遗留内部目标的存储块被卸载后
    文件消失、应用访问断链。本函数：重建池化可见目录、剔除丢失分片并补空条目、
    把悬空普通目标恢复为真实空目录/文件、清理不再可达的内部陈旧索引。
    """
    idx = idx if idx is not None else load_index()
    repaired, removed, dirty = [], [], False
    vols = idx.get("volumes") or {}
    fallback = _active_vol_mount(idx, "system")
    if not fallback:
        for k in sorted(vols):
            rec = vols.get(k) or {}
            if rec.get("kind") in ("micro", "shared"):
                continue
            if _active_vol_mount(idx, k):
                fallback = rec.get("mount")
                break
    part_real = os.path.realpath(part_root())
    for tkey, e in list((idx.get("targets") or {}).items()):
        if not isinstance(e, dict):
            continue
        src = e.get("src") or ""
        dest = e.get("dest") or ""
        # 1) 内部遗留逐文件分片目标（src 位于 _pool/_borrow 内）且 dest 已丢失：清理陈旧索引
        if src and ("/_pool/" in src or "/_borrow/" in src) and dest and not os.path.lexists(dest):
            if os.path.islink(src) and not os.path.exists(src):
                try:
                    os.unlink(src)
                except OSError:
                    pass
            idx["targets"].pop(tkey, None)
            removed.append(tkey)
            dirty = True
            continue
        # 2) 池化目标：重建可见目录，逐分片校验；丢失分片在可见目录原地补空目录/文件
        if e.get("pool"):
            vis = dest
            cur_mnt = _active_vol_mount(idx, e.get("vol_key") or "")
            if not os.path.isdir(vis):
                base = cur_mnt or fallback
                if not base:
                    continue
                vis = os.path.join(base, MICRO_POOL_DIR, tkey, "_view")
                e["dest"] = vis
                e["vol_key"] = _vol_key_for_mount(idx, base)
                dirty = True
                repaired.append(tkey)
            try:
                os.makedirs(vis, exist_ok=True)
            except OSError:
                continue
            keep = []
            changed = False
            for sh in e.get("pool_shards") or []:
                d = sh.get("dest") or ""
                rel = sh.get("rel") or (os.path.basename(d) if d else "")
                lnk = os.path.join(vis, rel) if rel else ""
                if d and os.path.exists(d):
                    keep.append(sh)
                    if lnk:
                        try:
                            os.makedirs(os.path.dirname(lnk), exist_ok=True)
                            rp = os.path.realpath(d)
                            if os.path.islink(lnk):
                                if os.path.realpath(lnk) != rp:
                                    os.unlink(lnk)
                                    os.symlink(d, lnk)
                            elif not os.path.lexists(lnk):
                                os.symlink(d, lnk)
                        except OSError:
                            pass
                else:
                    changed = True
                    if lnk and not os.path.lexists(lnk):
                        try:
                            os.makedirs(os.path.dirname(lnk), exist_ok=True)
                            if sh.get("is_dir"):
                                os.makedirs(lnk, exist_ok=True)
                            else:
                                open(lnk, "ab").close()
                        except OSError:
                            pass
            if changed:
                e["pool_shards"] = keep
                e["size_mib"] = _pool_usage_mib(e)
                dirty = True
                if tkey not in repaired:
                    repaired.append(tkey)
            if src:
                try:
                    if os.path.islink(src):
                        if not os.path.isdir(src) or os.path.realpath(src) != os.path.realpath(vis):
                            os.unlink(src)
                            os.symlink(vis, src)
                            dirty = True
                            if tkey not in repaired:
                                repaired.append(tkey)
                    elif not os.path.exists(src):
                        os.makedirs(os.path.dirname(src), exist_ok=True)
                        os.symlink(vis, src)
                        dirty = True
                        if tkey not in repaired:
                            repaired.append(tkey)
                except OSError:
                    pass
            continue
        # 3) 普通目标：dest 缺失
        if not src or not dest or os.path.exists(dest):
            continue
        if os.path.islink(src) and os.path.realpath(src) == os.path.realpath(dest):
            try:
                is_dir = not os.path.splitext(os.path.basename(src))[1]
                os.unlink(src)
                if is_dir:
                    os.makedirs(src, exist_ok=True)
                else:
                    os.makedirs(os.path.dirname(src), exist_ok=True)
                    open(src, "ab").close()
                e.update({"dest": src, "vol_key": "", "borrowed_from": None,
                          "size_mib": 0.0, "ts": int(time.time())})
                repaired.append(tkey)
                dirty = True
            except OSError:
                pass
        elif not os.path.exists(src):
            if os.path.realpath(src).startswith(part_real + os.sep) or "/Partitions/" in src:
                idx["targets"].pop(tkey, None)
                removed.append(tkey)
                dirty = True
            else:
                try:
                    os.makedirs(src, exist_ok=True)
                    e.update({"dest": src, "vol_key": "", "size_mib": 0.0, "ts": int(time.time())})
                    repaired.append(tkey)
                    dirty = True
                except OSError:
                    pass
        elif not os.path.islink(src) and os.path.exists(src):
            # 源已恢复为真实目录（此前自愈重建）：索引回指真实路径，避免持续误报 source missing
            e.update({"dest": src, "vol_key": "", "borrowed_from": None,
                      "size_mib": round(_tree_mib(src), 2), "ts": int(time.time())})
            repaired.append(tkey)
            dirty = True
    if dirty:
        save_index(idx)
        sync_finder_root(idx)
    return {"ok": True, "repaired": repaired, "removed": removed}


def ensure_target_dirs(idx=None):
    """卷已挂载但卷内目标目录丢失（重启后空卷）时补建，并修复指向已释放块的悬空目标。"""
    idx = idx if idx is not None else load_index()
    fixed = []
    for tkey, e in idx["targets"].items():
        dest = e.get("dest") or ""
        src = e.get("src") or ""
        rec = idx["volumes"].get(e.get("vol_key") or "")
        if not (rec and rec.get("status") == "active" and is_mounted(rec["mount"])):
            continue
        if not dest.startswith(rec["mount"].rstrip("/") + "/"):
            continue
        if os.path.islink(src) and not os.path.exists(src):
            os.makedirs(dest, exist_ok=True)
            fixed.append(tkey)
    if fixed:
        save_index(idx)
        sync_finder_root(idx)
    repaired = repair_dangling_targets(idx)
    if repaired.get("repaired") and fixed:
        fixed.extend(x for x in repaired["repaired"] if x not in fixed)
    return {"ok": True, "fixed": fixed, "removed": repaired.get("removed") or []}


def main():
    p = argparse.ArgumentParser(description="每程序独立内存盘分区与借用调度")
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create"); c.add_argument("--key", required=True); c.add_argument("--size", type=int, required=True)
    d = sub.add_parser("detach"); d.add_argument("--key", required=True); d.add_argument("--force", action="store_true")
    m = sub.add_parser("migrate"); m.add_argument("--key", required=True); m.add_argument("--vol", required=True)
    m.add_argument("--src", required=True); m.add_argument("--backing", default=""); m.add_argument("--app", default="")
    b = sub.add_parser("borrow"); b.add_argument("--key", required=True); b.add_argument("--donor", required=True)
    b.add_argument("--src", required=True); b.add_argument("--app", default=""); b.add_argument("--backing", default="")
    ad = sub.add_parser("adopt"); ad.add_argument("--key", required=True); ad.add_argument("--vol", required=True)
    ad.add_argument("--src", required=True); ad.add_argument("--shared", required=True)
    ad.add_argument("--backing", default=""); ad.add_argument("--app", default="")
    r = sub.add_parser("return"); r.add_argument("--key", required=True)
    g = sub.add_parser("resize"); g.add_argument("--key", required=True); g.add_argument("--size", type=int, required=True)
    sub.add_parser("reconcile")
    sub.add_parser("status")
    sub.add_parser("policies")
    sub.add_parser("finder")
    sub.add_parser("heal")
    sub.add_parser("sync-links")
    sub.add_parser("shared")
    sub.add_parser("scale")
    sub.add_parser("balance")
    sub.add_parser("pool")
    mi = sub.add_parser("micro"); mi.add_argument("--idle", type=float, default=120.0)
    ms = sub.add_parser("micro-status")
    pt = sub.add_parser("pool-target"); pt.add_argument("--key", required=True)
    pt.add_argument("--src", required=True); pt.add_argument("--app", default="")
    pt.add_argument("--backing", default="")
    sub.add_parser("orphans")
    rc = sub.add_parser("reclaim")
    rc.add_argument("--key", required=True)
    sw = sub.add_parser("switch")
    sw.add_argument("--app", required=True)
    a = p.parse_args()
    idx = load_index()
    if a.cmd == "policies":
        res = {"ok": True, "policies": policies(idx)}
    elif a.cmd == "finder":
        res = sync_finder_root(idx)
    elif a.cmd == "heal":
        res = heal_missing_volumes(idx)
    elif a.cmd == "sync-links":
        res = reconcile_links(idx)
    elif a.cmd == "shared":
        res = ensure_shared_volume(idx)
    elif a.cmd == "reclaim":
        res = reclaim_idle_volume(a.key, idx)
    elif a.cmd == "scale":
        res = auto_scale_volumes(idx)
    elif a.cmd == "pool":
        res = pool_rebalance(idx)
    elif a.cmd == "micro":
        res = micro_pool_tick(idx, idle_sec=a.idle)
    elif a.cmd == "micro-status":
        res = micro_status(idx)
    elif a.cmd == "pool-target":
        res = pool_target({"key": a.key, "src": a.src, "app": a.app, "backing": a.backing}, idx)
    elif a.cmd == "orphans":
        res = reclaim_orphan_ram_images(idx)
    elif a.cmd == "balance":
        res = auto_balance(idx)
    elif a.cmd == "switch":
        import importlib.util
        sp = importlib.util.spec_from_file_location("wb_apps_for_switch", os.path.join(HERE, ".ram_apps.py"))
        m = importlib.util.module_from_spec(sp)
        sp.loader.exec_module(m)
        if a.app not in policies(idx):
            res = {"ok": False, "error": "unknown app policy", "app": a.app}
        elif m.app_running(a.app):
            res = {"ok": False, "error": "app running", "app": a.app}
        else:
            tgs = [t for t in m.TARGETS if t.get("app") == a.app and not t.get("volatile_volume")]
            res = switch_app_volume(a.app, tgs, idx)
    elif a.cmd == "create":
        res = create_volume(a.key, a.size, idx)
    elif a.cmd == "detach":
        res = detach_volume(a.key, idx, force=a.force)
    elif a.cmd == "migrate":
        res = migrate_target({"key": a.key, "src": a.src, "backing": a.backing, "app": a.app}, a.vol, idx)
    elif a.cmd == "borrow":
        res = borrow_target({"key": a.key, "src": a.src, "backing": a.backing, "app": a.app}, a.donor, idx)
    elif a.cmd == "adopt":
        res = adopt_from_shared({"key": a.key, "src": a.src, "backing": a.backing, "app": a.app},
                                a.vol, a.shared, idx)
    elif a.cmd == "return":
        res = return_borrowed(a.key, idx)
    elif a.cmd == "resize":
        res = resize_volume(a.key, a.size, idx)
    elif a.cmd == "reconcile":
        res = reconcile(idx)
    else:
        res = status(idx)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
