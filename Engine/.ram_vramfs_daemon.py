#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""显存卷（VRAM NFS）root 守护：一次安装/一次管理员授权，App 内开关与容量调节不再弹密码。

职责：
  - 监听 App 写入的 vramfs_desired.json（enabled / auto / size_mib）；
  - enabled=true 时启动 Engine/.ram_vramfs.py --serve（OpenCL 显存块 + 用户态 NFSv3），
    以 root 身份执行 mount_nfs 挂载到 /Volumes/RAMCacheVRAM，并写状态/统计给 App 读取；
  - 默认 auto=true：按显存卷实际占用峰值（p90）学习并动态扩/缩配额（写 quota 文件，服务热更新，不卸载）；
  - enabled=false 时先卸载卷再停服务，clReleaseMemObject 立即归还显存；
  - 服务异常退出：卸载后自动重建并重新挂载（显存易失，缓存数据会丢失）。

写入文件（state-dir 由安装脚本传入，通常为 ~/Library/Application Support/RAMCacheManager）：
  vramfs_desired.json   App 写，守护读
  vramfs_status.json    守护写，App 读（含挂载/配额/已用/读写速率/错误）
  vramfs_stats.json     vramfs 服务每秒写
  vramfs_quota.txt      当前配额 MiB，服务每 0.25s 热更新
  vramfs_auto.json      自动调节学习状态（样本/p90/峰值/配额），持久化
"""
import argparse
import json
import math
import os
import signal
import socket
import stat
import subprocess
import sys
import time

AUTO_MIN_MIB = 64
AUTO_STEP_MIB = 32
AUTO_MAX_MIB = 2048  # 自动配额最多到设备可用上限（由 hard_limit 裁剪；独显 2048 MiB 默认比例 50% → 上限 1024 MiB）
AUTO_HARD_SAFE_RATIO = float(os.environ.get("WB_RAM_VRAM_AUTO_SAFE_RATIO", "0.90"))  # 自动配额留 10% 余量，避免 chunk 分配顶满触发 NFS 慢 RPC
AUTO_GROW_RATIO = 0.85
AUTO_SHRINK_RATIO = 0.25
AUTO_SHRINK_HOLD_S = 30.0
AUTO_SAMPLE_INTERVAL_S = 2.0
AUTO_MAX_SAMPLES = 288

# 高水位驱逐：外部进程直写显存卷的可重建构建缓存（如 Go GOCACHE）无预算约束，
# 配额打满会产生 NFS ENOSPC（VramStore.alloc -> MemoryError -> NFSERR_NOSPC）。
# 配额已达 0.9×hard 自动上限无法再扩时，按 mtime 最旧优先驱逐到目标水位。
EVICT_RATIO = float(os.environ.get("WB_RAM_VRAM_EVICT_RATIO", "0.88"))
EVICT_TARGET_RATIO = float(os.environ.get("WB_RAM_VRAM_EVICT_TARGET_RATIO", "0.75"))
EVICT_MIN_FREE_MIB = float(os.environ.get("WB_RAM_VRAM_EVICT_MIN_FREE_MIB", "64"))
EVICT_INTERVAL_S = float(os.environ.get("WB_RAM_VRAM_EVICT_INTERVAL_S", "10"))
EVICT_MAX_MIB = float(os.environ.get("WB_RAM_VRAM_EVICT_MAX_MIB", "128"))
EVICT_EMPTY_BACKOFF_S = float(os.environ.get("WB_RAM_VRAM_EVICT_EMPTY_BACKOFF_S", "60"))
# 显存卷外部直写的可重建编译缓存前缀：Go 构建缓存（gocache*）、模块缓存（gomod*）、
# 构建热文件占位（_build_hot）。按 mtime 最旧优先驱逐，绝不触碰 _social/_tier/_logs/_vramfb。
EVICT_DIR_PREFIXES = tuple(s.strip() for s in
                           os.environ.get("WB_RAM_VRAM_EVICT_DIRS",
                                          "gocache,gomod,gomod2,_build_hot").split(",") if s.strip())
# 配额变更迟滞：真实故障为 21:15–21:22 之间配额在 96/128/160 间每 1–3 秒来回抖动（60 次调配额）。
# 两道闸门：① 任何变更距上次变更 ≥ AUTO_CHANGE_MIN_INTERVAL_S；
# ② 方向确认：缩容需连续 AUTO_SHRINK_CONFIRM 轮同向；gate_quota 默认 growth_confirm=AUTO_SHRINK_CONFIRM
# 保留双方向确认（V24 直接调用语义）；守护基于真实 p90/需求提出的扩容传 growth_confirm=AUTO_GROWTH_CONFIRM
# （默认 1），仅受 120s 变更间隔闸门约束，秒级抖动同样被该间隔闸门拦下。
# urgent（占用逼近配额，防 ENOSPC）绕过两道闸门。
AUTO_CHANGE_MIN_INTERVAL_S = float(os.environ.get("WB_RAM_VRAM_CHANGE_MIN_INTERVAL_S", "120"))
AUTO_SHRINK_CONFIRM = int(os.environ.get("WB_RAM_VRAM_SHRINK_CONFIRM", "3"))
AUTO_GROWTH_CONFIRM = int(os.environ.get("WB_RAM_VRAM_GROWTH_CONFIRM", "1"))
PY = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else sys.executable


def now_ts():
    return time.time()


def read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json_atomic(path, obj, mode=0o644):
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    try:
        os.chmod(tmp, mode)
    except OSError:
        pass
    os.replace(tmp, path)


def write_text_atomic(path, text, mode=0o644):
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    try:
        os.chmod(tmp, mode)
    except OSError:
        pass
    os.replace(tmp, path)


def p90(values):
    xs = sorted(float(v) for v in values)
    if not xs:
        return 0.0
    idx = int(math.ceil(0.9 * len(xs))) - 1
    return xs[max(0, min(len(xs) - 1, idx))]


def round_up_step(v, step=AUTO_STEP_MIB):
    return int(math.ceil(float(v) / step) * step)


def plan_auto(state, used_mib, quota_mib, hard_mib, now, sample=True, demand_mib=0.0):
    """自动配额决策（纯函数，可单测）。

    - 记录 used_mib 样本（≤288 条），学习 p90（st["p90_mib"] 供参考/首次默认）；
    - 需求驱动：demand_mib（分层待迁入社交缓存/图片/日志量）计入目标下限，
      解决「used=0 → p90=0 → 恒 64MiB，冷数据无法迁入显存」的死锁；
    - 占用 ≥ 85% 配额或配额低于目标下限：立即扩容（上限 hard）；
    - 占用 < 25% 配额且持续 ≥30s：按当前占用缩容，但不低于待迁入需求下限；
    - 返回 (new_quota_mib, new_state)。
    """
    st = dict(state or {})
    hard = max(AUTO_MIN_MIB, int(hard_mib))
    samples = list(st.get("samples") or [])
    if sample:
        samples.append(round(float(used_mib), 2))
        samples = samples[-AUTO_MAX_SAMPLES:]
    st["samples"] = samples
    st["peak_mib"] = round(max(float(st.get("peak_mib") or 0.0), float(used_mib)), 2)
    p = p90(samples)
    st["p90_mib"] = round(p, 2)
    want = max(AUTO_MIN_MIB, min(hard, round_up_step(max(0.0, float(demand_mib or 0.0)) + 32.0)))
    base = round_up_step(max(AUTO_MIN_MIB, min(hard, p * 1.5 + 32.0)))
    base = max(base, want)
    base = max(AUTO_MIN_MIB, min(hard, base))
    q = int(quota_mib) if quota_mib and quota_mib > 0 else min(base, hard)
    q = max(AUTO_MIN_MIB, min(hard, q))
    new_q = q
    if (q < base or used_mib >= AUTO_GROW_RATIO * q) and q < hard:
        grown = round_up_step(max(q + AUTO_STEP_MIB, used_mib * 1.5 + 32.0, base))
        new_q = max(q, min(hard, grown))
        st["low_since"] = 0.0
    elif used_mib < AUTO_SHRINK_RATIO * q and q > AUTO_MIN_MIB:
        low_since = float(st.get("low_since") or 0.0)
        if low_since <= 0.0:
            st["low_since"] = float(now)
        elif float(now) - low_since >= AUTO_SHRINK_HOLD_S:
            floor_now = max(want, round_up_step(used_mib * 1.5 + 32.0))
            floor_now = max(AUTO_MIN_MIB, min(hard, floor_now))
            new_q = max(AUTO_MIN_MIB, min(q, floor_now))
            st["low_since"] = float(now)
    else:
        st["low_since"] = 0.0
    new_q = max(AUTO_MIN_MIB, min(hard, int(new_q)))
    st["quota_mib"] = new_q
    st["updated"] = float(now)
    return new_q, st


def gate_quota(new_q, old_q, state, now, urgent=False, growth_confirm=None):
    """配额变更迟滞闸门（纯函数，可单测）。

    真实故障：vramfs_server.log 中 96/128/160 每 1–3 秒来回抖动，21:15–21:22 共 60 次调配额，
    服务反复 set_quota 造成显存块反复申请/释放。两道闸门（按序）：
      ① 方向确认：缩容需连续 AUTO_SHRINK_CONFIRM 轮同向；扩容需连续 growth_confirm 轮同向
         （默认 AUTO_SHRINK_CONFIRM，保留双方向确认；守护基于真实 p90/需求扩容时传
         AUTO_GROWTH_CONFIRM，默认 1，仅受间隔闸门约束），持平/反向清零两个计数。
      ② 变更间隔：距上次实际变更 < AUTO_CHANGE_MIN_INTERVAL_S 则本轮不变更。
    两道闸门都按序通过才生效；守护扩容虽跳过方向确认，但 120s 间隔闸门同样拦下秒级来回抖动。
    urgent=True 表示占用已逼近配额（防 ENOSPC），此时跳过两道闸门立即生效。
    返回 (生效配额, 新状态)。
    """
    st = dict(state or {})
    old = int(old_q or 0)
    new = int(new_q or 0)
    need = AUTO_SHRINK_CONFIRM if growth_confirm is None else int(growth_confirm)
    if new == old:
        st["shrink_streak"] = 0
        st["growth_streak"] = 0
        st["last_quota_change"] = float(st.get("last_quota_change") or 0.0)
        return old, st
    if urgent:
        st["shrink_streak"] = 0
        st["growth_streak"] = 0
        st["last_quota_change"] = float(now)
        return new, st
    streak = int(st.get("shrink_streak") or 0)
    gstreak = int(st.get("growth_streak") or 0)
    if new < old:
        streak += 1
        gstreak = 0
        confirm = AUTO_SHRINK_CONFIRM
    else:
        gstreak += 1
        streak = 0
        confirm = need
    if (streak if new < old else gstreak) < confirm:
        st["shrink_streak"] = streak
        st["growth_streak"] = gstreak
        return old, st
    last = float(st.get("last_quota_change") or 0.0)
    if last > 0.0 and float(now) - last < AUTO_CHANGE_MIN_INTERVAL_S:
        st["shrink_streak"] = streak
        st["growth_streak"] = gstreak
        return old, st
    st["shrink_streak"] = 0
    st["growth_streak"] = 0
    st["last_quota_change"] = float(now)
    return new, st


class VramfsDaemon(object):
    def __init__(self, args):
        self.repo = os.path.abspath(args.repo)
        self.state_dir = os.path.abspath(args.state_dir)
        self.mount_point = args.mount_point
        self.nfs_port = int(args.port)
        self.mount_port = int(args.mount_port)
        self.interval = 0.5
        self.vramfs = os.path.join(self.repo, "Engine", ".ram_vramfs.py")
        # 数据面优先使用 Rust 实现（Engine/bin/ram-vramfs）：slab 合并 DMA + 异步写回 + 无全局锁；
        # 缺失或 WB_RAM_VRAMFS_RUST=0 时回退 Python 实现（协议完全兼容）。
        self.vramfs_rs = os.environ.get("WB_RAM_VRAMFS_BIN") or os.path.join(
            self.repo, "Engine", "bin", "ram-vramfs")
        self.desired_path = os.path.join(self.state_dir, "vramfs_desired.json")
        self.status_path = os.path.join(self.state_dir, "vramfs_status.json")
        self.stats_path = os.path.join(self.state_dir, "vramfs_stats.json")
        self.quota_path = os.path.join(self.state_dir, "vramfs_quota.txt")
        self.auto_path = os.path.join(self.state_dir, "vramfs_auto.json")
        self.demand_path = os.path.join(self.state_dir, "vramfs_demand.json")
        self.demand_mib = 0.0
        self.last_demand_read = 0.0
        self.pid_path = os.path.join(self.state_dir, "vramfs_server.pid")
        self.log_path = os.path.join(self.state_dir, "vramfs_server.log")
        self.proc = None
        self.server_started = 0.0
        self.quota_mib = 0
        self.auto_state = read_json(self.auto_path, {}) or {}
        self.last_status = {}
        self.last_status_write = 0.0
        self.last_auto_sample = 0.0
        self.last_auto_persist = 0.0
        # 迟滞状态（last_quota_change / shrink_streak / growth_streak）统一保存在 self.auto_state
        self.mount_error = ""
        self.last_error = ""
        # 本次成功挂载的 rsize/wsize 字节数（用于 stale_reason 判定漂移；0=尚未挂载，回退旧口径）
        self.mount_io_bytes = 0
        # 多挂载分流：主挂载（大文件/通用，1MiB）之上，把小文件目录覆盖挂载为独立
        # NFS 连接（256KiB）。每个挂载点 = 一条独立 TCP 连接 = 服务端一个处理线程，
        # 元数据/小文件 RPC 不再与大数据 RPC 抢同一连接；路径不变，软链 target 无需改。
        self.small_mount_state = {}  # name -> {"rsize": int, "lockmode": str}
        self._small_mounted_cache = {}  # name -> (ts, bool)，1s TTL
        # 大文件并行挂载：_build_hot（编译热文件）覆盖挂载为独立 1MiB 连接——
        # 尺寸与主挂载相同，目的是独立 TCP 连接/服务线程（编译期大数据流与
        # 其它流量互不阻塞），而非尺寸分流。
        self.build_mount_state = {}  # name -> {"rsize": int, "lockmode": str}
        self._big_mounted_cache = {}  # name -> (ts, bool)，1s TTL
        self.device_info = {}
        self.last_probe = 0.0
        self.stopping = False
        self.last_gc = 0.0
        self.last_evict = 0.0
        self.known_hard_mib = 0
        self.was_auto = True
        os.makedirs(self.state_dir, exist_ok=True)
        os.makedirs(os.path.join(self.state_dir, "logs"), exist_ok=True)

    # ---------- logging ----------
    def log(self, msg):
        try:
            sys.stderr.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
            sys.stderr.flush()
        except Exception:
            pass

    def use_rust(self):
        if os.environ.get("WB_RAM_VRAMFS_RUST", "1") == "0":
            return False
        return os.path.isfile(self.vramfs_rs) and os.access(self.vramfs_rs, os.X_OK)

    def binary_fingerprint(self):
        """当前磁盘上的数据面二进制/脚本指纹（升级替换后用于识别需安全重启）。"""
        rust = self.use_rust()
        p = self.vramfs_rs if rust else self.vramfs
        try:
            st = os.stat(p)
        except OSError:
            return ""
        return "%s:%d:%d:%d" % ("rust" if rust else "py", int(getattr(st, "st_ino", 0)),
                                int(st.st_size), int(st.st_mtime))

    def mount_opts_signature(self):
        """解析当前 NFS 挂载行里的传输尺寸参数（若内核输出暴露）。"""
        try:
            out = subprocess.run(["/sbin/mount"], capture_output=True, text=True, timeout=6).stdout or ""
        except Exception:
            return ""
        for line in out.splitlines():
            if (" on %s (nfs" % self.mount_point) in line:
                import re as _re
                opts = _re.findall(r"(rsize|wsize)=([0-9]+)", line)
                return ",".join("%s=%s" % (k, v) for k, v in opts)
        return ""

    def small_mount_opts_signature(self, sub):
        """解析分流挂载行里的 rsize/wsize（若已挂载）；未挂载返回空串。"""
        try:
            out = subprocess.run(["/sbin/mount"], capture_output=True, text=True, timeout=6).stdout or ""
        except Exception:
            return ""
        for line in out.splitlines():
            if (" on %s (nfs" % self.small_mount_point(sub)) in line:
                import re as _re
                opts = _re.findall(r"(rsize|wsize)=([0-9]+)", line)
                return ",".join("%s=%s" % (k, v) for k, v in opts)
        return ""

    def stale_reason(self):
        """返回需要重挂/重启的原因：二进制指纹变化或挂载传输尺寸与期望不符；正常返回空串。"""
        fp = self.binary_fingerprint()
        run_fp = getattr(self, "running_fp", "") or ""
        if run_fp and fp and fp != run_fp:
            return "binary_changed"
        sig = self.mount_opts_signature()
        if sig:
            opts = dict(x.split("=", 1) for x in sig.split(",") if "=" in x)
            want = str(int(getattr(self, "mount_io_bytes", 0) or 262144))
            for k in ("rsize", "wsize"):
                v = opts.get(k)
                if v and v != want:
                    return "mount_opts(%s)" % sig
        # 分流挂载：已挂载但 rsize/wsize 与当前期望不符（如 WB_VRAM_SMALL_RSIZE_KIB 调整）
        want_small = str(self.small_io_kib() * 1024)
        for sub in self.small_mount_names():
            ssig = self.small_mount_opts_signature(sub)
            if not ssig:
                continue
            sopts = dict(x.split("=", 1) for x in ssig.split(",") if "=" in x)
            for k in ("rsize", "wsize"):
                v = sopts.get(k)
                if v and v != want_small:
                    return "mount_opts_small(%s:%s)" % (sub, ssig)
        # 编译热文件并行挂载：期望与主挂载实际尺寸一致
        want_big = str(int(getattr(self, "mount_io_bytes", 0) or self.mount_io_kib() * 1024))
        for sub in self.big_mount_names():
            bsig = self.build_mount_opts_signature(sub)
            if not bsig:
                continue
            bopts = dict(x.split("=", 1) for x in bsig.split(",") if "=" in x)
            for k in ("rsize", "wsize"):
                v = bopts.get(k)
                if v and v != want_big:
                    return "mount_opts_big(%s:%s)" % (sub, bsig)
        return ""

    def mount_io_kib(self):
        """期望的 rsize/wsize（KiB）：默认 1024（1MiB，冲击 GB/s 级吞吐），可用
        `WB_VRAM_NFS_RSIZE_KIB` 覆盖；夹在 [64, 4096]。"""
        raw = os.environ.get("WB_VRAM_NFS_RSIZE_KIB", "1024")
        try:
            v = int(str(raw).strip())
        except Exception:
            v = 1024
        return max(64, min(4096, v))

    def mount_sizes(self):
        """挂载 rsize/wsize 候选：优先期望值（默认 1MiB），逐级回退到 512/256/128KiB。"""
        prefer = self.mount_io_kib()
        vals = [prefer]
        for v in (1024, 512, 256, 128):
            if 64 <= v < prefer and v not in vals:
                vals.append(v)
        return tuple("rsize=%d,wsize=%d" % (v * 1024, v * 1024) for v in vals)

    # ---------- small (dual-mount) helpers ----------
    def readahead(self):
        """主挂载/编译热文件挂载的客户端预读块数（每块 = rsize）：默认 16。

        macOS NFS 客户端 buffered 顺序读靠预读并行发在途 READ；单挂载单连接
        串行下，加大 readahead 是绕过单流串行的唯一现实手段（16×1MiB=16MiB 在途，
        服务端读流水线批量消化）。可用 `WB_VRAM_NFS_READAHEAD` 覆盖，夹在 [0, 64]，
        0 = 不带该参数（客户端默认）。小文件分流挂载不加（随机/小文件预读纯浪费）。
        """
        raw = os.environ.get("WB_VRAM_NFS_READAHEAD", "16")
        try:
            v = int(str(raw).strip())
        except Exception:
            v = 16
        return max(0, min(64, v))

    def _readahead_opt(self):
        v = self.readahead()
        return ("readahead=%d" % v) if v > 0 else ""

    def small_io_kib(self):
        """小文件挂载点的 rsize/wsize（KiB）：默认 256（4K 小文件/元数据最优），
        可用 `WB_VRAM_SMALL_RSIZE_KIB` 覆盖；夹在 [64, 4096]。"""
        raw = os.environ.get("WB_VRAM_SMALL_RSIZE_KIB", "256")
        try:
            v = int(str(raw).strip())
        except Exception:
            v = 256
        return max(64, min(4096, v))

    def small_mount_names(self):
        """需要独立 256KiB 连接的子目录列表；`WB_VRAM_SMALL_MOUNTS` 可覆盖，
        设为 0/off/空 关闭分流（回退单挂载）。默认 `_social`（微信/QQ 小文件日志）
        与 `_logs`（显存卷自身日志）。"""
        raw = os.environ.get("WB_VRAM_SMALL_MOUNTS", "_social,_logs").strip()
        if not raw or raw.lower() in ("0", "off", "none", "false"):
            return []
        names = [x.strip().strip("/") for x in raw.split(",") if x.strip().strip("/")]
        return names

    def small_mount_point(self, sub):
        return os.path.join(self.mount_point, sub)

    def small_sizes(self):
        """小文件挂载尺寸候选：优先 256KiB，回退 128/64KiB。"""
        prefer = self.small_io_kib()
        vals = [prefer]
        for v in (128, 64):
            if 64 <= v < prefer and v not in vals:
                vals.append(v)
        return tuple("rsize=%d,wsize=%d" % (v * 1024, v * 1024) for v in vals)

    def is_small_mounted(self, sub):
        # 1s TTL 缓存：status 心跳/多挂载流程高频调用，避免反复 spawn /sbin/mount
        cache = getattr(self, "_small_mounted_cache", None)
        if cache is None:
            cache = self._small_mounted_cache = {}
        now = time.time()
        ent = cache.get(sub)
        if ent is not None and now - ent[0] < 1.0:
            return ent[1]
        try:
            out = subprocess.run(["/sbin/mount"], capture_output=True, text=True, timeout=6).stdout
        except Exception:
            return False
        ok = (" on %s (nfs" % self.small_mount_point(sub)) in out
        cache[sub] = (now, ok)
        return ok

    def mount_small(self, sub):
        """把子目录覆盖挂载为独立 256KiB NFS 连接（小文件/元数据分流）。

        要求主挂载已就绪（目录经主挂载创建）。失败仅记录并返回 False，
        不影响主挂载（自动降级回单挂载）。成功返回 True。
        """
        target = self.small_mount_point(sub)
        try:
            os.makedirs(target, exist_ok=True)
        except OSError as e:
            self.log("小文件挂载 %s 前置目录创建失败: %r" % (target, e))
            return False
        base_fmt = ("vers=3,proto=tcp,mountport=%d,port=%d,%s,"
                    "hard,timeo=100,retrans=5,"
                    "noatime,nodiratime,actimeo=5,nobrowse")
        lockmodes = (self.mount_lockmode,) if getattr(self, "mount_lockmode", "") in ("locallocks", "nolocks") \
            else ("locallocks", "nolocks")
        last_err = ""
        for lockmode in lockmodes:
            base = base_fmt % (self.mount_port, self.nfs_port, lockmode)
            for sz in self.small_sizes():
                opts = base + "," + sz
                try:
                    r = subprocess.run(["/sbin/mount_nfs", "-o", opts, "127.0.0.1:/", target],
                                       capture_output=True, text=True, timeout=25)
                except Exception as e:
                    last_err = repr(e)
                    continue
                if r.returncode != 0:
                    last_err = (r.stderr or r.stdout or "mount_nfs rc=%d" % r.returncode).strip()[:200]
                    continue
                time.sleep(0.15)
                self._small_mounted_cache.pop(sub, None)  # 挂载动作后失效缓存
                if self.is_small_mounted(sub):
                    try:
                        rsize = int(sz.split(",")[0].split("=")[1])
                    except Exception:
                        rsize = 0
                    self.small_mount_state[sub] = {"rsize": rsize, "lockmode": lockmode}
                    self.log("小文件挂载已建立 %s rsize/wsize=%d %s（独立连接分流）"
                             % (target, rsize // 1024, lockmode))
                    return True
                last_err = "mount_nfs 返回成功但挂载点未出现"
        self.log("小文件挂载失败（不影响主挂载）%s: %s" % (target, last_err))
        return False

    def unmount_small(self, sub):
        target = self.small_mount_point(sub)
        if not self.is_small_mounted(sub):
            self.small_mount_state.pop(sub, None)
            return True
        for cmd in (["/sbin/umount", "-f", target],
                    ["/usr/sbin/diskutil", "unmount", "force", target]):
            try:
                subprocess.run(cmd, capture_output=True, timeout=15)
            except Exception:
                pass
            time.sleep(0.2)
            self._small_mounted_cache.pop(sub, None)  # 卸载动作后失效缓存
            if not self.is_small_mounted(sub):
                self.small_mount_state.pop(sub, None)
                return True
        return False

    def mount_small_all(self):
        """按序建立全部小文件分流挂载；已挂载的跳过（不重复 mount）。"""
        for sub in self.small_mount_names():
            if not self.is_small_mounted(sub):
                self.mount_small(sub)

    def unmount_small_all(self):
        """逆序卸载全部分流挂载；失败不阻塞主挂载卸载（尽力而为）。"""
        for sub in reversed(self.small_mount_names()):
            self.unmount_small(sub)

    # ---------- build (parallel big-file) helpers ----------
    def big_mount_names(self):
        """需要独立 1MiB 并行连接的大文件目录；`WB_VRAM_BIG_MOUNTS` 可覆盖，
        设为 0/off/空 关闭。默认 `_build_hot`（编译热文件按需灌注目录）。"""
        raw = os.environ.get("WB_VRAM_BIG_MOUNTS", "_build_hot").strip()
        if not raw or raw.lower() in ("0", "off", "none", "false"):
            return []
        return [x.strip().strip("/") for x in raw.split(",") if x.strip().strip("/")]

    def big_mount_point(self, sub):
        return os.path.join(self.mount_point, sub)

    def is_big_mounted(self, sub):
        cache = getattr(self, "_big_mounted_cache", None)
        if cache is None:
            cache = self._big_mounted_cache = {}
        now = time.time()
        ent = cache.get(sub)
        if ent is not None and now - ent[0] < 1.0:
            return ent[1]
        try:
            out = subprocess.run(["/sbin/mount"], capture_output=True, text=True, timeout=6).stdout
        except Exception:
            return False
        ok = (" on %s (nfs" % self.big_mount_point(sub)) in out
        cache[sub] = (now, ok)
        return ok

    def build_mount_opts_signature(self, sub):
        """解析编译热文件并行挂载行里的 rsize/wsize（若已挂载）；未挂载返回空串。"""
        try:
            out = subprocess.run(["/sbin/mount"], capture_output=True, text=True, timeout=6).stdout or ""
        except Exception:
            return ""
        for line in out.splitlines():
            if (" on %s (nfs" % self.big_mount_point(sub)) in line:
                import re as _re
                opts = _re.findall(r"(rsize|wsize)=([0-9]+)", line)
                return ",".join("%s=%s" % (k, v) for k, v in opts)
        return ""

    def mount_big(self, sub):
        """把大文件目录覆盖挂载为独立 1MiB 连接（尺寸同主挂载，回退序列一致）。

        目的是编译期大数据流独占连接/服务线程，与主挂载流量并行；actimeo=2
        与主挂载一致（cargo/rustc 依赖 mtime 判断增量，不能放大属性缓存）。
        失败仅记录并返回 False，不影响主挂载。
        """
        target = self.big_mount_point(sub)
        try:
            os.makedirs(target, exist_ok=True)
        except OSError as e:
            self.log("编译热文件挂载 %s 前置目录创建失败: %r" % (target, e))
            return False
        base_fmt = ("vers=3,proto=tcp,mountport=%d,port=%d,%s,"
                    "hard,timeo=100,retrans=5,"
                    "noatime,nodiratime,actimeo=2,nobrowse")
        lockmodes = (self.mount_lockmode,) if getattr(self, "mount_lockmode", "") in ("locallocks", "nolocks") \
            else ("locallocks", "nolocks")
        last_err = ""
        for lockmode in lockmodes:
            base = base_fmt % (self.mount_port, self.nfs_port, lockmode)
            for sz in self.mount_sizes():
                opts = base + "," + sz
                ra = self._readahead_opt()
                if ra:
                    opts += "," + ra
                try:
                    r = subprocess.run(["/sbin/mount_nfs", "-o", opts, "127.0.0.1:/", target],
                                       capture_output=True, text=True, timeout=25)
                except Exception as e:
                    last_err = repr(e)
                    continue
                if r.returncode != 0:
                    last_err = (r.stderr or r.stdout or "mount_nfs rc=%d" % r.returncode).strip()[:200]
                    continue
                time.sleep(0.15)
                self._big_mounted_cache.pop(sub, None)
                if self.is_big_mounted(sub):
                    try:
                        rsize = int(sz.split(",")[0].split("=")[1])
                    except Exception:
                        rsize = 0
                    self.build_mount_state[sub] = {"rsize": rsize, "lockmode": lockmode}
                    self.log("编译热文件挂载已建立 %s rsize/wsize=%d %s（独立并行连接）"
                             % (target, rsize // 1024, lockmode))
                    return True
                last_err = "mount_nfs 返回成功但挂载点未出现"
        self.log("编译热文件挂载失败（不影响主挂载）%s: %s" % (target, last_err))
        return False

    def unmount_big(self, sub):
        target = self.big_mount_point(sub)
        if not self.is_big_mounted(sub):
            self.build_mount_state.pop(sub, None)
            return True
        for cmd in (["/sbin/umount", "-f", target],
                    ["/usr/sbin/diskutil", "unmount", "force", target]):
            try:
                subprocess.run(cmd, capture_output=True, timeout=15)
            except Exception:
                pass
            time.sleep(0.2)
            self._big_mounted_cache.pop(sub, None)
            if not self.is_big_mounted(sub):
                self.build_mount_state.pop(sub, None)
                return True
        return False

    def mount_big_all(self):
        for sub in self.big_mount_names():
            if not self.is_big_mounted(sub):
                self.mount_big(sub)

    def unmount_big_all(self):
        for sub in reversed(self.big_mount_names()):
            self.unmount_big(sub)

    def _mount_idle(self):
        """卷内除易失 `_logs/` 外无打开文件句柄才允许自动重启/重挂。

        `_logs/` 是本软件自身与日志守护持续写入的可重建日志；若把这些句柄计入占用，
        每次二进制升级都会因自身日志而永远等待空闲，无法自动生效。
        """
        try:
            r = subprocess.run(["/usr/sbin/lsof", "-n", "-P", self.mount_point],
                               capture_output=True, text=True, timeout=8)
            if r.returncode != 0:
                return False
            lines = (r.stdout or "").splitlines()
            if not lines:
                return True
            return not any("/_logs/" not in l for l in lines[1:])
        except Exception:
            return False

    # ---------- mount helpers ----------
    def is_mounted(self):
        try:
            out = subprocess.run(["/sbin/mount"], capture_output=True, text=True, timeout=6).stdout
        except Exception:
            return False
        return (" on %s (nfs" % self.mount_point) in out

    def unmount(self):
        # 先卸叠加子挂载（分流 + 并行），否则主挂载 umount 会因子挂载 EBUSY
        self.unmount_big_all()
        self.unmount_small_all()
        if not self.is_mounted():
            return True
        for cmd in (["/sbin/umount", "-f", self.mount_point],
                    ["/usr/sbin/diskutil", "unmount", "force", self.mount_point]):
            try:
                subprocess.run(cmd, capture_output=True, timeout=15)
            except Exception:
                pass
            time.sleep(0.2)
            if not self.is_mounted():
                return True
        return not self.is_mounted()

    def mount(self):
        if self.is_mounted():
            # 主挂载已在（如上一进程遗留）：补齐缺失的分流/并行挂载后返回
            self.mount_small_all()
            self.mount_big_all()
            return True
        try:
            os.makedirs(self.mount_point, exist_ok=True)
            # noatime/nodiratime/actimeo=2 减少元数据回写与属性缓存抖动；
            # hard + timeo=100(10s) + retrans=5 覆盖批量迁移尖峰，避免「服务器连接已中断」。
            # locallocks：NFSv2/v3 在客户端本地完成文件锁（服务端同为本机，语义等价）。
            # rustc/cargo 增量编译对输出目录做 flock/lockf，nolocks 会直接 ENOTSUP 报错
            # "filesystem does not appear to support locking"，导致编译缓存无法落显存卷。
            # 若内核/环境不接受 locallocks 参数，回退 nolocks 保证仍可挂载。
            base_fmt = ("vers=3,proto=tcp,mountport=%d,port=%d,%s,"
                        "hard,timeo=100,retrans=5,"
                        "noatime,nodiratime,actimeo=2")
            # 传输尺寸：2027-01-02 原始 NFS 基准（64MiB、批深度 4~8）显示 1MiB 将
            # 顺序读写从 ~0.3-0.5 GiB/s 提升到 ~0.8-0.9 GiB/s（256K→1M RPC 数减 4 倍，
            # 单次 TCP/OpenCL 等待开销摊薄）。默认优先 1MiB，内核或客户端拒绝则逐级
            # 回退 512KiB/256KiB/128KiB；如更重视 4K 随机/小文件可设 WB_VRAM_NFS_RSIZE_KIB=256。
            if self.use_rust():
                sizes = self.mount_sizes()
            else:
                sizes = ("rsize=262144,wsize=262144",)
            last_err = ""
            for lockmode in ("locallocks", "nolocks"):
                base = base_fmt % (self.mount_port, self.nfs_port, lockmode)
                for sz in sizes:
                    opts = base + "," + sz
                    ra = self._readahead_opt()
                    if ra:
                        opts += "," + ra
                    r = subprocess.run(["/sbin/mount_nfs", "-o", opts, "127.0.0.1:/", self.mount_point],
                                       capture_output=True, text=True, timeout=25)
                    if r.returncode != 0:
                        last_err = (r.stderr or r.stdout or "mount_nfs rc=%d" % r.returncode).strip()[:200]
                        continue
                    time.sleep(0.15)
                    if self.is_mounted():
                        self.mount_error = ""
                        self.mount_lockmode = lockmode
                        try:
                            self.mount_io_bytes = int(sz.split(",")[0].split("=")[1])
                        except Exception:
                            self.mount_io_bytes = 0
                        self.log("显存卷已挂载 rsize/wsize=%s %s" % (sz.split(",")[0].split("=")[1], lockmode))
                        # 主挂载就绪后建立子挂载：小文件分流（256KiB）+ 编译热文件并行（1MiB）
                        self.mount_small_all()
                        self.mount_big_all()
                        return True
                    last_err = "mount_nfs 返回成功但挂载点未出现"
            self.mount_error = last_err
            return False
        except Exception as e:
            self.mount_error = "mount_nfs 异常: %r" % (e,)
            return False

    # ---------- server helpers ----------
    def _port_open(self, port):
        s = socket.socket()
        s.settimeout(0.4)
        try:
            return s.connect_ex(("127.0.0.1", port)) == 0
        except OSError:
            return False
        finally:
            s.close()

    def _pid_alive(self, pid, must_contain=None):
        if not pid or pid <= 1:
            return False
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        try:
            out = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "command="],
                                 capture_output=True, text=True, timeout=5).stdout
        except Exception:
            return False
        if must_contain is None:
            tokens = (".ram_vramfs.py", "ram-vramfs", "ram_vramfs")
            return any(t in out for t in tokens)
        return must_contain in out

    def cleanup_orphan_server(self):
        """上一次守护退出遗留的 vramfs 服务：先杀服务再卸载，避免端口占用。"""
        try:
            with open(self.pid_path, "r", encoding="utf-8") as f:
                pid = int(f.read().strip())
        except (OSError, ValueError):
            return
        if self._pid_alive(pid):
            self.log("清理遗留显存服务 pid=%d" % pid)
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
            for _ in range(20):
                if not self._pid_alive(pid):
                    break
                time.sleep(0.1)
            if self._pid_alive(pid):
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        try:
            os.unlink(self.pid_path)
        except OSError:
            pass

    def stop_server(self):
        if self.proc is not None:
            if self.proc.poll() is None:
                try:
                    self.proc.terminate()
                except OSError:
                    pass
                try:
                    self.proc.wait(timeout=5)
                except Exception:
                    try:
                        self.proc.kill()
                        self.proc.wait(timeout=3)
                    except Exception:
                        pass
            self.proc = None
        self.server_started = 0.0
        try:
            os.unlink(self.pid_path)
        except OSError:
            pass

    def start_server(self):
        rust = self.use_rust()
        if not rust and not os.path.exists(self.vramfs):
            self.last_error = "缺少 %s" % self.vramfs
            return False
        if rust and not os.path.exists(self.vramfs_rs):
            self.last_error = "缺少 %s" % self.vramfs_rs
            return False
        if self._port_open(self.nfs_port) or self._port_open(self.mount_port):
            self.last_error = "端口 %d/%d 被其它进程占用" % (self.nfs_port, self.mount_port)
            return False
        if not self.quota_mib:
            self.quota_mib = int(self.auto_state.get("quota_mib") or 128)
        write_text_atomic(self.quota_path, "%d\n" % self.quota_mib)
        if rust:
            cmd = [self.vramfs_rs, "--serve", "--store", "vram",
                   "--size-mib", "4096", "--port", str(self.nfs_port),
                   "--mount-port", str(self.mount_port),
                   "--quota-file", self.quota_path, "--stats-file", self.stats_path]
        else:
            cmd = [PY, "-I", "-B", self.vramfs, "--serve", "--store", "vram",
                   "--size-mib", "4096", "--port", str(self.nfs_port),
                   "--mount-port", str(self.mount_port),
                   "--quota-file", self.quota_path, "--stats-file", self.stats_path]
        logf = open(self.log_path, "ab")
        try:
            nice_val = int(os.environ.get("WB_RAM_VRAMFS_NICE", "-10"))
        except ValueError:
            nice_val = -10

        def _boost_child(_v=nice_val):
            # 服务子进程（ram-vramfs）提升调度优先级：root 守护可设负 nice，
            # 系统高负载（构建/测试并发 load 30）时减少 NFS RPC 线程被 CPU 饥饿（slow rpc）。
            try:
                if _v:
                    os.nice(_v)
            except OSError:
                pass

        try:
            self.proc = subprocess.Popen(cmd, stdout=logf, stderr=logf,
                                         stdin=subprocess.DEVNULL, start_new_session=True,
                                         preexec_fn=_boost_child if nice_val else None)
        except Exception as e:
            self.last_error = "启动显存服务失败: %r" % (e,)
            logf.close()
            return False
        finally:
            try:
                logf.close()
            except Exception:
                pass
        self.server_started = now_ts()
        self.running_fp = self.binary_fingerprint()
        try:
            write_text_atomic(self.pid_path, "%d\n" % self.proc.pid)
        except OSError:
            pass
        self.log("已启动显存服务 pid=%d quota=%dMiB backend=%s"
                 % (self.proc.pid, self.quota_mib, "rust" if rust else "python"))
        return True

    def server_ready(self):
        if self.proc is None or self.proc.poll() is not None:
            return False
        if not self._port_open(self.nfs_port):
            return False
        stats = read_json(self.stats_path, None)
        if not stats:
            return False
        if float(stats.get("updated") or 0) < self.server_started - 1.5:
            return False
        return True

    def probe_device(self):
        """关闭状态也给出显卡信息；仅在守护启动时探测一次（非 root 无效则忽略）。"""
        if self.device_info or time.time() - self.last_probe < 30:
            return
        self.last_probe = time.time()
        try:
            probe_cmd = [self.vramfs_rs, "--probe"] if self.use_rust() else [PY, "-I", "-B", self.vramfs, "--probe"]
            r = subprocess.run(probe_cmd, capture_output=True, text=True, timeout=10)
            devs = json.loads(r.stdout or "[]")
            if devs:
                d = sorted(devs, key=lambda x: -int(x.get("global_mib") or 0))[0]
                self.device_info = {"device": d.get("device") or d.get("name") or "",
                                    "gpu_global_mib": int(d.get("global_mib") or 0)}
        except Exception:
            pass

    def cleanup_legacy_artifacts(self, now):
        """清理显存卷内历史测试/异常中断遗留文件（root 才能删的 .bench* 基准残留、tmp 文件）。"""
        if now - self.last_gc < 60.0:
            return
        self.last_gc = now
        removed = 0
        freed = 0
        try:
            names = os.listdir(self.mount_point)
        except OSError:
            return
        for name in names:
            if not (name.startswith(".bench") or ".tmp." in name or name.endswith(".tmp")):
                continue
            p = os.path.join(self.mount_point, name)
            try:
                if os.path.isdir(p) and not os.path.islink(p):
                    continue
                sz = os.lstat(p).st_size
                os.unlink(p)
                removed += 1
                freed += sz
            except OSError:
                continue
        if removed:
            self.log("清理显存卷遗留文件 %d 个，释放 %.1f MiB" % (removed, freed / 1048576.0))

    def evict_rebuildable(self, stats, now):
        """显存卷高水位驱逐：外部进程直写的可重建编译缓存（默认 gocache*，如 Go GOCACHE）
        在配额逼近打满时按 mtime 最旧优先删除，降到目标水位，防 NFS 写 ENOSPC。

        - 只删白名单前缀目录内的普通文件（绝不碰社交/日志/软链目标/用户数据）；
        - 配额已达 0.9×hard 自动上限不可再扩时的唯一防线；
        - 每轮限量 EVICT_MAX_MIB，避免长时占用 NFS 锁；间隔 EVICT_INTERVAL_S 节流。
        """
        if not EVICT_DIR_PREFIXES:
            return
        if now - self.last_evict < EVICT_INTERVAL_S:
            return
        if now < float(getattr(self, "next_evict_at", 0.0) or 0.0):
            return
        try:
            quota = float(stats.get("quota_mib") or 0.0)
            used = float(stats.get("used_mib") or 0.0)
        except (TypeError, ValueError):
            return
        if quota <= 0:
            return
        avail = quota - used
        if used < quota * EVICT_RATIO and avail >= EVICT_MIN_FREE_MIB:
            return
        self.last_evict = now
        target_used = quota * EVICT_TARGET_RATIO
        need = used - target_used
        if need <= 0:
            return
        try:
            names = os.listdir(self.mount_point)
        except OSError:
            return
        cands = []
        for name in names:
            if not any(name.startswith(p) for p in EVICT_DIR_PREFIXES):
                continue
            root = os.path.join(self.mount_point, name)
            if os.path.islink(root) or not os.path.isdir(root):
                continue
            for dp, _dns, fns in os.walk(root, followlinks=False):
                for fn in fns:
                    p = os.path.join(dp, fn)
                    try:
                        st = os.lstat(p)
                        if stat.S_ISREG(st.st_mode):
                            cands.append((st.st_mtime, st.st_size, p))
                    except OSError:
                        continue
        if not cands:
            # 无候选时退避，避免每轮全树遍历反复空扫产生大量 NFS 元数据 RPC
            self.next_evict_at = now + EVICT_EMPTY_BACKOFF_S
            _ll = getattr(self, "last_evict_log", 0.0)
            if now - _ll >= 60.0:
                self.last_evict_log = now
                self.log("显存卷高水位 %.0f/%.0f MiB 但无可驱逐编译缓存候选" % (used, quota))
            return
        cands.sort(key=lambda x: x[0])
        need_b = need * 1048576.0
        cap = EVICT_MAX_MIB * 1048576.0
        freed = 0.0
        removed = 0
        for _mt, sz, p in cands:
            if freed >= need_b or freed >= cap:
                break
            try:
                os.unlink(p)
                freed += sz
                removed += 1
            except OSError:
                continue
        if removed:
            self.next_evict_at = 0.0
            self.last_evict_log = now
            self.log("显存卷高水位驱逐可重建缓存 %d 个 / %.1f MiB（used %.0f/%.0f -> 目标 %.0f）" % (
                removed, freed / 1048576.0, used, quota, target_used))

    def read_demand(self, now):
        """读取分层上报的待迁入显存需求（≤2s 缓存，文件缺失视为 0）。"""
        if now - self.last_demand_read < 2.0:
            return self.demand_mib
        self.last_demand_read = now
        d = read_json(self.demand_path, {}) or {}
        try:
            self.demand_mib = max(0.0, min(float(self.known_hard_mib or AUTO_MAX_MIB or 2048),
                                           float(d.get("demand_mib") or 0.0)))
        except (TypeError, ValueError):
            self.demand_mib = 0.0
        return self.demand_mib

    # ---------- status ----------
    def base_status(self, desired, enabled, mounted, stats, now):
        stats = stats or {}
        auto = bool(desired.get("auto", True))
        manual = int(desired.get("size_mib") or 256)
        hard = int(stats.get("hard_limit_mib") or self.known_hard_mib or 0)
        return {
            "daemon": True, "version": 1,
            "enabled": bool(enabled), "mounted": bool(mounted),
            "mount_point": self.mount_point,
            "small_mounts": [{"sub": sub,
                              "point": self.small_mount_point(sub),
                              "rsize": int(self.small_mount_state.get(sub, {}).get("rsize") or 0),
                              "mounted": self.is_small_mounted(sub)}
                             for sub in self.small_mount_names()],
            "build_mounts": [{"sub": sub,
                              "point": self.big_mount_point(sub),
                              "rsize": int(self.build_mount_state.get(sub, {}).get("rsize") or 0),
                              "mounted": self.is_big_mounted(sub)}
                             for sub in self.big_mount_names()],
            "auto": auto, "manual_mib": manual,
            "quota_mib": (int(self.quota_mib or stats.get("quota_mib") or 0) if enabled else 0),
            "hard_limit_mib": hard,
            "used_mib": float(stats.get("used_mib") or 0.0) if enabled else 0.0,
            "allocated_mib": float(stats.get("allocated_mib") or 0.0) if enabled else 0.0,
            "allocated_chunks": int(stats.get("allocated_chunks") or 0) if enabled else 0,
            "device": stats.get("device") or self.device_info.get("device", ""),
            "gpu_global_mib": int(stats.get("gpu_global_mib") or self.device_info.get("gpu_global_mib") or 0),
            "kind": stats.get("kind") or "vram",
            "reads": int(stats.get("reads") or 0) if enabled else 0,
            "writes": int(stats.get("writes") or 0) if enabled else 0,
            "read_bytes": int(stats.get("read_bytes") or 0) if enabled else 0,
            "write_bytes": int(stats.get("write_bytes") or 0) if enabled else 0,
            "read_bps": float(stats.get("read_bps") or 0.0) if enabled else 0.0,
            "write_bps": float(stats.get("write_bps") or 0.0) if enabled else 0.0,
            "day": str(stats.get("day") or "") if enabled else "",
            "today_read_bytes": int(stats.get("today_read_bytes") or 0) if enabled else 0,
            "today_write_bytes": int(stats.get("today_write_bytes") or 0) if enabled else 0,
            "data_mib": float(stats.get("data_mib") or 0.0) if enabled else 0.0,
            "files": int(stats.get("files") or 0) if enabled else 0,
            "uptime_s": float(stats.get("uptime_s") or 0.0) if enabled else 0.0,
            "server_pid": int(stats.get("pid") or 0) if enabled else 0,
            "demand_mib": round(float(self.demand_mib), 1),
            "last_error": self.last_error or self.mount_error,
            "updated": now, "heartbeat": now,
        }

    def write_status(self, st, force=False):
        now = now_ts()
        if not force and now - self.last_status_write < 1.5:
            return
        try:
            write_json_atomic(self.status_path, st)
            self.last_status = st
            self.last_status_write = now
        except OSError as e:
            self.log("写状态文件失败: %r" % (e,))

    # ---------- main tick ----------
    def stop_service(self, reason="已关闭"):
        # 先卸载，再停服务：mount 上的客户端引用必须先消失，避免 NFS 僵死
        if self.is_mounted():
            if not self.unmount():
                self.mount_error = "卸载失败（仍有文件被占用）"
                self.last_error = self.mount_error
                return False
        self.mount_error = ""
        self.last_error = ""
        self.stop_server()
        return True

    def tick(self):
        desired = read_json(self.desired_path, {}) or {}
        enabled = bool(desired.get("enabled", False))
        now = now_ts()
        if not enabled:
            if self.stop_service():
                self.probe_device()
                st = self.base_status(desired, False, False, {}, now)
                # 关闭状态也要有设备信息；心跳每 5s 更新一次
                st["hard_limit_mib"] = self.known_hard_mib
                if (not self.last_status or self.last_status.get("enabled") or
                        now - self.last_status_write >= 5.0):
                    self.write_status(st, force=True)
            return

        # --- enabled ---
        # 无 GPU 回退：未检测到 OpenCL 设备时不启动服务、不挂载、不占用主机内存，按默认内存盘规则运行
        self.probe_device()
        if not self.device_info.get("device"):
            st = self.base_status(desired, True, False, {}, now)
            st["last_error"] = "未检测到支持 OpenCL 的可用 GPU：显存卷不可用（按默认内存盘规则运行）"
            self.write_status(st, force=True)
            return
        if self.proc is not None and self.proc.poll() is not None:
            self.log("显存服务已退出 rc=%s，准备重建" % (self.proc.returncode,))
            self.last_error = "显存服务异常退出，正在重建（缓存数据已丢失）"
            self.unmount()
            self.stop_server()
            self.quota_mib = 0
        if self.proc is None:
            if self.is_mounted():
                self.unmount()
            if not self.start_server():
                st = self.base_status(desired, True, False, {}, now)
                self.write_status(st, force=True)
                return
        if not self.server_ready():
            st = self.base_status(desired, True, self.is_mounted(), {}, now)
            st["last_error"] = self.last_error or "显存服务启动中…"
            self.write_status(st, force=True)
            return

        if self.is_mounted():
            # 指纹/挂载参数检查每 30s 一次（不随 0.5s tick 反复 spawn /sbin/mount）
            if now - float(getattr(self, "last_stale_check", 0.0) or 0.0) >= 30.0:
                self.last_stale_check = now
                reason = self.stale_reason()
                if reason:
                    last_try = float(getattr(self, "last_upgrade_try", 0.0) or 0.0)
                    if now - last_try >= 60.0:
                        self.last_upgrade_try = now
                        if self._mount_idle():
                            self.log("检测到显存服务/挂载参数更新（%s），卷空闲，安全重启并重挂" % reason)
                            self.stop_service()
                            return
                        _ll = float(getattr(self, "last_upgrade_log", 0.0) or 0.0)
                        if now - _ll >= 300.0:
                            self.last_upgrade_log = now
                            self.log("检测到显存服务/挂载参数更新（%s），卷内仍有打开句柄，等待空闲后重挂" % reason)
            self.cleanup_legacy_artifacts(now)
        stats = read_json(self.stats_path, {}) or {}
        if self.is_mounted():
            self.evict_rebuildable(stats, now)
        hard = int(stats.get("hard_limit_mib") or 0)
        if hard > 0:
            self.known_hard_mib = hard
        hard_eff = max(AUTO_MIN_MIB, min(AUTO_MAX_MIB, hard or AUTO_MAX_MIB))
        used = float(stats.get("used_mib") or 0.0)
        auto = bool(desired.get("auto", True))
        manual = int(desired.get("size_mib") or 256)
        if auto:
            if not self.was_auto:
                # 从手动切回自动：从学习到的配额（而非手动上限）重新开始，避免沿用旧手动大值
                self.quota_mib = 0
            if not self.quota_mib:
                self.quota_mib = int(self.auto_state.get("quota_mib") or 128)
                self.quota_mib = max(AUTO_MIN_MIB, min(hard_eff, self.quota_mib))
            self.was_auto = True
            if now - self.last_auto_sample >= AUTO_SAMPLE_INTERVAL_S:
                old = self.quota_mib
                demand = self.read_demand(now)
                self.demand_mib = demand
                hard_safe = max(AUTO_MIN_MIB, int(hard_eff * AUTO_HARD_SAFE_RATIO))
                new_q, self.auto_state = plan_auto(
                    self.auto_state, used, self.quota_mib, hard_safe, now,
                    sample=True, demand_mib=demand)
                # 迟滞闸门：urgent 跳过两道闸门防 ENOSPC；守护基于真实 p90/需求的扩容
                # growth_confirm=AUTO_GROWTH_CONFIRM（默认 1）仅受 120s 变更间隔约束，
                # 抖动由该间隔闸门拦下；其余变更仍需连续 ≥3 轮同向确认。
                urgent = used >= AUTO_GROW_RATIO * old and new_q > old
                growth_confirm = AUTO_GROWTH_CONFIRM if (
                    new_q > old and (demand > 0 or float(self.auto_state.get("p90_mib") or 0) > 0)
                ) else None
                gated_q, self.auto_state = gate_quota(
                    new_q, old, self.auto_state, now, urgent=urgent,
                    growth_confirm=growth_confirm)
                self.quota_mib = gated_q
                # 持久化与生效配额保持一致，避免 plan_auto 的提议值残留导致重启配额跳变
                self.auto_state["quota_mib"] = gated_q
                self.last_auto_sample = now
                if gated_q != old:
                    self.log("自动配额 %d -> %d MiB (used=%.1f demand=%.1f p90=%.1f%s)" %
                             (old, gated_q, used, demand,
                              float(self.auto_state.get("p90_mib") or 0),
                              " urgent" if urgent else ""))
                    # 立即落盘，消除 30s 崩溃窗口绕过间隔闸门导致重启配额跳变
                    try:
                        write_json_atomic(self.auto_path, self.auto_state)
                    except OSError:
                        pass
                if now - self.last_auto_persist >= 30.0:
                    self.last_auto_persist = now
                    try:
                        write_json_atomic(self.auto_path, self.auto_state)
                    except OSError:
                        pass
        else:
            self.was_auto = False
            self.quota_mib = max(AUTO_MIN_MIB, min(hard_eff, manual))
        try:
            old_txt = ""
            try:
                with open(self.quota_path, "r", encoding="utf-8") as f:
                    old_txt = f.read().strip()
            except OSError:
                pass
            if old_txt != str(self.quota_mib):
                write_text_atomic(self.quota_path, "%d\n" % self.quota_mib)
        except OSError:
            pass

        mounted = self.is_mounted()
        if not mounted:
            if not self.mount():
                st = self.base_status(desired, True, False, stats, now)
                st["last_error"] = self.last_error or self.mount_error or "挂载失败"
                self.write_status(st, force=True)
                return
            mounted = True
            self.log("已挂载显存卷 %s quota=%dMiB" % (self.mount_point, self.quota_mib))
            self.last_error = ""
            self.cleanup_legacy_artifacts(now)

        st = self.base_status(desired, True, mounted, stats, now)
        st["quota_mib"] = self.quota_mib
        st["last_error"] = self.last_error
        self.write_status(st)

    def run(self):
        self.log("显存卷守护启动 repo=%s state=%s mount=%s" %
                 (self.repo, self.state_dir, self.mount_point))
        self.cleanup_orphan_server()
        if self.is_mounted():
            self.unmount()
        while not self.stopping:
            try:
                _mt = globals().get("_MEMTRIM_MOD")
                if _mt is None:
                    import importlib.util as _ilu
                    _sp = _ilu.spec_from_file_location("wb_memtrim", os.path.join(os.path.dirname(os.path.abspath(__file__)), ".ram_memtrim.py"))
                    _mt = _ilu.module_from_spec(_sp)
                    _sp.loader.exec_module(_mt)
                    globals()["_MEMTRIM_MOD"] = _mt
                _mt.maybe()
            except Exception:
                pass
            try:
                self.tick()
            except Exception as e:
                self.last_error = "守护异常: %r" % (e,)
                self.log(self.last_error)
            time.sleep(self.interval)
        # 退出清理
        try:
            if self.is_mounted():
                self.unmount()
        finally:
            self.stop_server()
            try:
                write_json_atomic(self.auto_path, self.auto_state)
            except OSError:
                pass
            self.log("显存卷守护退出")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    ap.add_argument("--state-dir", default=os.path.expanduser("~/Library/Application Support/RAMCacheManager"))
    ap.add_argument("--mount-point", default="/Volumes/RAMCacheVRAM")
    ap.add_argument("--port", type=int, default=30490)
    ap.add_argument("--mount-port", type=int, default=30491)
    a = ap.parse_args()
    d = VramfsDaemon(a)

    def _stop(*_):
        d.stopping = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    d.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
