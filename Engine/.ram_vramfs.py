#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OpenCL 显存块存储 + 用户态 NFSv3 服务（A 方案原型，零系统扩展）。

定位：
  - 把显存按固定大块（默认 1MiB）分配为块设备池，仅占项目可迁移的冷/热缓存分片；
  - 在用户态导出 NFSv3（TCP，绕开 portmapper，显式 port/mountport），
    由 macOS 自带 mount_nfs 挂成透明目录；文件数据真实落在显存 cl_mem 块中，
    元数据（inode/目录树）只放主机内存，不写 SSD、不落盘；
  - 显存易失：服务退出/休眠即丢，因此只适合缓存/临时数据，不做持久化。

挂载建议（macOS，loopback 不走物理网卡；mount_nfs 需管理员权限）：
  /sbin/mount_nfs -o vers=3,proto=tcp,mountport=30491,port=30490,locallocks,rsize=262144,wsize=262144 127.0.0.1:/ <挂载点>
  默认不要加 noac：属性缓存打开后 stat 命中约 0.01ms；去掉 noac 后小文件创建写约 0.6ms（保留 noac 约 1.5ms）。

安全边界：
  - 默认仅监听 127.0.0.1；默认不自动挂载（mount_nfs 需要 root 权限，由调用方显式授权）；
  - 不替换系统 swap（macOS 无 NBD/ublk，dynamic_pager 不可替换），不劫持进程匿名内存；
  - 文件数据不写 SSD；本进程仅读取/写入 GPU 显存缓冲。

用法：
  .ram_vramfs.py --probe                     # 枚举 GPU/显存并测 64MiB 读写带宽
  .ram_vramfs.py --selftest                  # 启动临时 NFSv3 服务做协议自检（需 GPU）
  .ram_vramfs.py --serve --size-mib 512 --port 30490 --mount-port 30491 \
      --quota-file <配额MiB文件> --stats-file <统计JSON>
    # --size-mib 是设备硬上限；运行时配额由 --quota-file 动态调整（扩/缩容均不卸载）
    # 删除文件/截断/退出服务时 clReleaseMemObject 立即归还显存，不池化占用
  .ram_vramfs.py --selftest --store host     # 无 GPU 环境/CI 仅验证 NFSv3 协议层
"""
import argparse
import ctypes

try:  # CPython 公开 C-API：分配未初始化 bytearray（省去 1 MiB 清零；随后整段 memmove 覆盖）
    _PYBYTEARRAY_NEW = ctypes.pythonapi.PyByteArray_FromStringAndSize
    _PYBYTEARRAY_NEW.restype = ctypes.py_object
    _PYBYTEARRAY_NEW.argtypes = [ctypes.c_void_p, ctypes.c_ssize_t]
except Exception:  # pragma: no cover - 非 CPython 兜底
    _PYBYTEARRAY_NEW = None
import errno
import json
import os
import signal
import socket
import struct
import sys
import threading
import time
from dataclasses import dataclass, field

HOST = "127.0.0.1"
# 64KiB 块：微信/QQ 缓存图片、朋友圈广告图、日志多为 10~200KiB，1MiB 块单文件浪费 >90% 显存；
# 64KiB 同时把每次 OpenCL map/DMA 与主机 pinned stage 缩小 16 倍，小文件读写延迟显著下降。
CHUNK_BYTES = int(os.environ.get("WB_VRAM_CHUNK_BYTES", str(1 << 16)))
# HostStore 仅用于无 GPU 环境的 NFSv3 协议层验证，保持 1MiB 块基线
HOST_CHUNK_BYTES = int(os.environ.get("WB_VRAM_HOST_CHUNK_BYTES", str(1 << 20)))
DEFAULT_MAX_MIB = int(os.environ.get("WB_VRAM_MAX_MIB", "256"))
# 独显可用比例：默认 72%（2048 MiB 设备 → 1474 MiB 上限）。
# 实测本机桌面由核显承担、独显按需切换，83 项社交直放仅占 ~474 MiB（整卡 23%），
# 预留 ~574 MiB 给渲染/其它程序即可，避免显存超卖被驱动回落到主机内存；可用环境变量覆盖。
VRAM_USABLE_RATIO = float(os.environ.get("WB_VRAM_USABLE_RATIO", "0.72"))
# 核显/共享内存设备（走系统 RAM，不走独显显存）：一律不使用
INTEGRATED_NAME_HINTS = ("intel", "iris", "uhd", "hd graphics", "apple", "mali", "adreno", "videocore")


def is_integrated_device(name):
    n = (name or "").lower()
    return any(h in n for h in INTEGRATED_NAME_HINTS)


def discrete_devices(devs):
    """仅保留独立显卡（排除核显/统一内存 GPU，避免把系统 RAM 当显存用）。"""
    return [d for d in devs if not is_integrated_device(d.get("name", ""))]

# ---------------------------------------------------------------------------
# XDR
# ---------------------------------------------------------------------------
def p32(v):
    return struct.pack(">I", int(v) & 0xFFFFFFFF)


def p64(v):
    return struct.pack(">Q", int(v) & 0xFFFFFFFFFFFFFFFF)


def pstr(b):
    if isinstance(b, str):
        b = b.encode("utf-8")
    return p32(len(b)) + b + b"\0" * ((-len(b)) % 4)


def pop_(b):
    return pstr(b)


def pad4(n):
    return (-int(n)) & 3


def u32(buf, off):
    if off + 4 > len(buf):
        raise ValueError("xdr short u32")
    return struct.unpack_from(">I", buf, off)[0], off + 4


def u64(buf, off):
    if off + 8 > len(buf):
        raise ValueError("xdr short u64")
    return struct.unpack_from(">Q", buf, off)[0], off + 8


def uopaque(buf, off):
    n, off = u32(buf, off)
    if off + n > len(buf):
        raise ValueError("xdr short opaque")
    out = buf[off:off + n]
    if not isinstance(out, (bytes, bytearray)):
        out = out.tobytes()  # memoryview → bytes（目录名/链接目标等小对象，需可哈希）
    return out, off + n + pad4(n)


def uopaque_view(buf, off):
    """零拷贝读取变长 opaque，返回 memoryview（仅用于 WRITE 大块文件数据，勿用于目录名）。"""
    n, off = u32(buf, off)
    if off + n > len(buf):
        raise ValueError("xdr short opaque")
    return memoryview(buf)[off:off + n], off + n + pad4(n)


def nfstime(ts):
    sec = int(ts)
    nsec = int((ts - sec) * 1e9)
    if nsec < 0:
        nsec = 0
    return p32(sec) + p32(nsec)


# ---------------------------------------------------------------------------
# OpenCL 显存块存储
# ---------------------------------------------------------------------------
CL_SUCCESS = 0
CL_DEVICE_TYPE_GPU = 1 << 2
CL_DEVICE_NAME = 0x102B
CL_DEVICE_GLOBAL_MEM_SIZE = 0x101F
CL_DEVICE_MAX_MEM_ALLOC_SIZE = 0x1010
CL_MEM_READ_WRITE = 1 << 0
CL_MEM_ALLOC_HOST_PTR = 1 << 4
CL_MAP_READ = 1 << 0
CL_MAP_WRITE = 1 << 1


class OpenCL(object):
    def __init__(self):
        self.lib = ctypes.CDLL("/System/Library/Frameworks/OpenCL.framework/OpenCL")
        lib = self.lib
        lib.clGetPlatformIDs.argtypes = [ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p),
                                        ctypes.POINTER(ctypes.c_uint)]
        lib.clGetPlatformIDs.restype = ctypes.c_int
        lib.clGetPlatformInfo.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t,
                                          ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t)]
        lib.clGetPlatformInfo.restype = ctypes.c_int
        lib.clGetDeviceIDs.argtypes = [ctypes.c_void_p, ctypes.c_ulonglong, ctypes.c_uint,
                                       ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint)]
        lib.clGetDeviceIDs.restype = ctypes.c_int
        lib.clGetDeviceInfo.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t,
                                        ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t)]
        lib.clGetDeviceInfo.restype = ctypes.c_int
        lib.clCreateContext.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                        ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p,
                                        ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
        lib.clCreateContext.restype = ctypes.c_void_p
        lib.clCreateCommandQueue.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulonglong,
                                             ctypes.POINTER(ctypes.c_int)]
        lib.clCreateCommandQueue.restype = ctypes.c_void_p
        lib.clCreateBuffer.argtypes = [ctypes.c_void_p, ctypes.c_ulonglong, ctypes.c_size_t,
                                       ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
        lib.clCreateBuffer.restype = ctypes.c_void_p
        for fn in (lib.clEnqueueWriteBuffer, lib.clEnqueueReadBuffer):
            fn.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t,
                           ctypes.c_size_t, ctypes.c_void_p, ctypes.c_uint,
                           ctypes.c_void_p, ctypes.c_void_p]
            fn.restype = ctypes.c_int
        lib.clEnqueueMapBuffer.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint,
                                           ctypes.c_ulonglong, ctypes.c_size_t, ctypes.c_size_t,
                                           ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p,
                                           ctypes.POINTER(ctypes.c_int)]
        lib.clEnqueueMapBuffer.restype = ctypes.c_void_p
        lib.clEnqueueUnmapMemObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                                                ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p]
        lib.clEnqueueUnmapMemObject.restype = ctypes.c_int
        lib.clFinish.argtypes = [ctypes.c_void_p]
        lib.clFinish.restype = ctypes.c_int
        for fn in (lib.clReleaseMemObject, lib.clReleaseCommandQueue, lib.clReleaseContext):
            fn.argtypes = [ctypes.c_void_p]
            fn.restype = ctypes.c_int

    def platforms(self):
        n = ctypes.c_uint(0)
        r = self.lib.clGetPlatformIDs(0, None, ctypes.byref(n))
        if r != CL_SUCCESS or n.value == 0:
            return []
        arr = (ctypes.c_void_p * n.value)()
        r = self.lib.clGetPlatformIDs(n.value, arr, ctypes.byref(n))
        if r != CL_SUCCESS:
            return []
        return [arr[i] for i in range(n.value)]

    def platform_name(self, plat):
        buf = ctypes.create_string_buffer(256)
        sz = ctypes.c_size_t(0)
        r = self.lib.clGetPlatformInfo(plat, 0x0902, 256, buf, ctypes.byref(sz))
        return buf.value.decode("utf-8", "replace") if r == CL_SUCCESS else ""

    def gpu_devices(self):
        out = []
        for pi, plat in enumerate(self.platforms()):
            n = ctypes.c_uint(0)
            r = self.lib.clGetDeviceIDs(plat, CL_DEVICE_TYPE_GPU, 0, None, ctypes.byref(n))
            if r != CL_SUCCESS or n.value == 0:
                continue
            arr = (ctypes.c_void_p * n.value)()
            self.lib.clGetDeviceIDs(plat, CL_DEVICE_TYPE_GPU, n.value, arr, ctypes.byref(n))
            for i in range(n.value):
                dev = arr[i]
                name = ctypes.create_string_buffer(256)
                sz = ctypes.c_size_t(0)
                self.lib.clGetDeviceInfo(dev, CL_DEVICE_NAME, 256, name, ctypes.byref(sz))
                gmem = ctypes.c_ulonglong(0)
                mmax = ctypes.c_ulonglong(0)
                self.lib.clGetDeviceInfo(dev, CL_DEVICE_GLOBAL_MEM_SIZE, 8,
                                         ctypes.byref(gmem), ctypes.byref(sz))
                self.lib.clGetDeviceInfo(dev, CL_DEVICE_MAX_MEM_ALLOC_SIZE, 8,
                                         ctypes.byref(mmax), ctypes.byref(sz))
                out.append({"plat": plat, "plat_idx": pi, "platform": self.platform_name(plat),
                            "dev": dev, "name": name.value.decode("utf-8", "replace"),
                            "global": int(gmem.value), "max_alloc": int(mmax.value)})
        return out


def buffer_address(data):
    """返回 bytes/bytearray/memoryview 的连续内存地址（不复制），(addr, keepalive)。"""
    n = len(data)
    if isinstance(data, bytes):
        return ctypes.cast(ctypes.c_char_p(data), ctypes.c_void_p).value, data
    if isinstance(data, memoryview) and data.readonly:
        raw = data.tobytes()
        return ctypes.cast(ctypes.c_char_p(raw), ctypes.c_void_p).value, raw
    arr = (ctypes.c_char * n).from_buffer(data)
    return ctypes.addressof(arr), arr


class VramStore(object):
    """显存块池：块大小固定，按需懒分配；数据仅存在 GPU cl_mem 中。"""
    kind = "vram"

    def __init__(self, max_bytes=DEFAULT_MAX_MIB << 20, chunk_bytes=CHUNK_BYTES,
                 prefer_name=None):
        if chunk_bytes <= 0 or chunk_bytes % 4096:
            raise ValueError("chunk_bytes must be 4KiB aligned")
        self.cl = OpenCL()
        # 只选独显：核显与统一内存 GPU 用的是主机内存，不能当显存用
        devs = discrete_devices(self.cl.gpu_devices())
        if not devs:
            raise RuntimeError("no discrete OpenCL GPU device available (integrated GPU excluded)")
        if prefer_name:
            hit = [d for d in devs if prefer_name.lower() in d["name"].lower()]
            devs = hit or devs
        devs.sort(key=lambda d: (-d["global"], -d["max_alloc"]))
        d = devs[0]
        self.device = d
        self.chunk_bytes = int(chunk_bytes)
        if self.chunk_bytes > int(d["max_alloc"]):
            raise RuntimeError("chunk_bytes larger than device max_alloc")
        # 总量上限 = 设备显存 × 可用比例（默认 50%，2048 → 1024 MiB；可用 WB_VRAM_USABLE_RATIO 调整）；
        # 每个 1 MiB 块是独立 cl_mem，不受单次 max_alloc (512 MiB) 限制，旧实现误用 0.9×max_alloc 导致上限仅 460 MiB。
        device_cap = int(d["global"] * VRAM_USABLE_RATIO)
        limit = min(int(max_bytes), device_cap)
        if limit < self.chunk_bytes:
            raise RuntimeError("max_bytes smaller than chunk_bytes")
        self.hard_limit = limit          # 设备允许的硬上限（geomem × 可用比例）
        self.device_cap = device_cap
        self.max_bytes = limit           # 动态配额（可由 set_quota 调整，<= hard_limit）
        self.max_chunks = max(1, limit // self.chunk_bytes)
        err = ctypes.c_int(0)
        self.ctx = self.cl.lib.clCreateContext(None, 1, ctypes.byref(ctypes.c_void_p(d["dev"])),
                                               None, None, ctypes.byref(err))
        if not self.ctx or err.value != CL_SUCCESS:
            raise RuntimeError("clCreateContext failed: %d" % err.value)
        self.queue = self.cl.lib.clCreateCommandQueue(self.ctx, d["dev"], 0, ctypes.byref(err))
        if not self.queue or err.value != CL_SUCCESS:
            raise RuntimeError("clCreateCommandQueue failed: %d" % err.value)
        self._lock = threading.RLock()
        self._bufs = {}
        self._refs = {}
        self._pending_free = set()
        self._next_idx = 0
        self._used_bytes = 0
        # 两个主机侧 pinned 暂存块（CL_MEM_ALLOC_HOST_PTR 映射一次长期复用）：
        #   stage：WRITE 时先 memcpy 到此再阻塞 DMA 到显存；read 用 map/memmove 直接拷入 bytearray。
        #   zero ：alloc 清零用，首次映射后 memset(0) 一次，之后 DMA 写零。
        self._stage_buf = self._new_host_stage()
        self._zero_buf = self._new_host_stage()
        self._stage_ptr = self._map_stage(self._stage_buf)
        self._zero_ptr = self._map_stage(self._zero_buf)
        ctypes.memset(self._zero_ptr, 0, self.chunk_bytes)

    def _check(self, rc, what):
        if rc != CL_SUCCESS:
            raise RuntimeError("%s failed: %d" % (what, rc))

    def _new_host_stage(self):
        err = ctypes.c_int(0)
        buf = self.cl.lib.clCreateBuffer(self.ctx,
                                         CL_MEM_READ_WRITE | CL_MEM_ALLOC_HOST_PTR,
                                         self.chunk_bytes, None, ctypes.byref(err))
        if not buf or err.value != CL_SUCCESS:
            raise RuntimeError("clCreateBuffer(stage) failed: %d" % err.value)
        return buf

    def _map_stage(self, buf):
        err = ctypes.c_int(0)
        ptr = self.cl.lib.clEnqueueMapBuffer(self.queue, buf, 1, CL_MAP_READ | CL_MAP_WRITE,
                                             0, self.chunk_bytes, 0, None, None,
                                             ctypes.byref(err))
        if not ptr or err.value != CL_SUCCESS:
            raise RuntimeError("clEnqueueMapBuffer(stage) failed: %d" % err.value)
        return ptr

    def _write_zero(self, buf):
        rc = self.cl.lib.clEnqueueWriteBuffer(self.queue, buf, 1, 0, self.chunk_bytes,
                                              ctypes.c_void_p(self._zero_ptr), 0, None, None)
        self._check(rc, "clEnqueueWriteBuffer(zero)")

    def _release_host_stage(self, buf, ptr):
        if buf and ptr:
            self.cl.lib.clEnqueueUnmapMemObject(self.queue, buf, ctypes.c_void_p(ptr),
                                                0, None, None)
        if buf:
            self.cl.lib.clReleaseMemObject(buf)

    def alloc(self, zero=True):
        with self._lock:
            if len(self._bufs) >= self.max_chunks:
                raise MemoryError("VRAM quota exceeded (%d MiB)" % (self.max_bytes >> 20))
            idx = self._next_idx
            self._next_idx += 1
            err = ctypes.c_int(0)
            buf = self.cl.lib.clCreateBuffer(self.ctx, CL_MEM_READ_WRITE,
                                             self.chunk_bytes, None, ctypes.byref(err))
            self._check(err.value, "clCreateBuffer")
            self._bufs[idx] = buf
            self._refs[idx] = 0
            self._used_bytes += self.chunk_bytes
        # 新块清零，保证稀疏文件读回 0（pinned 全零块 DMA，免 pageable 拷贝）。
        # zero=False 仅由 Vfs.write 在「整块将被立即完整覆盖」时传：省掉一次 1MiB DMA，写吞吐约 +40%。
        if zero:
            self._write_zero(buf)
        return idx

    def _actual_free(self, idx):
        buf = self._bufs.pop(idx, None)
        if buf is not None:
            self._used_bytes -= self.chunk_bytes
            self.cl.lib.clReleaseMemObject(buf)
        self._refs.pop(idx, None)
        self._pending_free.discard(idx)

    def pin(self, idx):
        """锁外 DMA 期间固定块生命周期，防止并发 unlink/truncate 提前释放 cl_mem。"""
        with self._lock:
            if idx not in self._bufs or idx in self._pending_free:
                return False
            self._refs[idx] = int(self._refs.get(idx, 0)) + 1
            return True

    def unpin(self, idx):
        with self._lock:
            n = int(self._refs.get(idx, 0)) - 1
            if n > 0:
                self._refs[idx] = n
                return
            if idx in self._pending_free:
                self._actual_free(idx)
            else:
                self._refs.pop(idx, None)

    def free(self, idx):
        """释放块；若锁外 DMA 正持有引用则延迟到最后一个 unpin 再 clReleaseMemObject。"""
        with self._lock:
            if idx not in self._bufs:
                return
            if int(self._refs.get(idx, 0)) > 0:
                self._pending_free.add(idx)
                return
            self._actual_free(idx)

    def set_quota(self, max_bytes):
        """动态调整配额（<= 设备硬上限，且不低于当前已占用块数*块大小）。"""
        with self._lock:
            limit = max(self.chunk_bytes, min(int(max_bytes), self.hard_limit))
            limit = max(limit, self._used_bytes)
            self.max_bytes = limit
            self.max_chunks = max(1, limit // self.chunk_bytes)
            return self.max_bytes

    def write(self, idx, off, data):
        n = len(data)
        if n == 0:
            return
        if off < 0 or off + n > self.chunk_bytes:
            raise ValueError("chunk range overflow")
        with self._lock:
            buf = self._bufs.get(idx)
            if buf is None:
                raise KeyError(idx)
            addr, _keep = buffer_address(data)
            ctypes.memmove(self._stage_ptr, addr, n)
            rc = self.cl.lib.clEnqueueWriteBuffer(self.queue, buf, 1, off, n,
                                                  ctypes.c_void_p(self._stage_ptr),
                                                  0, None, None)
            self._check(rc, "clEnqueueWriteBuffer")

    def read(self, idx, off, length):
        if length <= 0:
            return bytearray()
        if off < 0 or off + length > self.chunk_bytes:
            raise ValueError("chunk range overflow")
        with self._lock:
            buf = self._bufs.get(idx)
            if buf is None:
                raise KeyError(idx)
            err = ctypes.c_int(0)
            ptr = self.cl.lib.clEnqueueMapBuffer(self.queue, buf, 1, CL_MAP_READ,
                                                 off, length, 0, None, None,
                                                 ctypes.byref(err))
            if not ptr or err.value != CL_SUCCESS:
                raise RuntimeError("clEnqueueMapBuffer failed: %d" % err.value)
            # 未初始化 bytearray：免去 1 MiB 先清零再被 memmove 全量覆盖（单块读 0.30ms → 0.16ms）
            if _PYBYTEARRAY_NEW is not None:
                try:
                    out = _PYBYTEARRAY_NEW(None, length)
                except Exception:
                    out = bytearray(length)
            else:
                out = bytearray(length)
            ctypes.memmove((ctypes.c_char * length).from_buffer(out), ptr, length)
            self.cl.lib.clEnqueueUnmapMemObject(self.queue, buf, ctypes.c_void_p(ptr),
                                                0, None, None)
            return out

    def close(self):
        with self._lock:
            # 先解除 staging 映射再释放，避免释放仍被映射的 cl_mem
            if self.queue:
                self._release_host_stage(self._stage_buf, self._stage_ptr)
                self._release_host_stage(self._zero_buf, self._zero_ptr)
                self.cl.lib.clFinish(self.queue)
            self._stage_buf = self._zero_buf = None
            self._stage_ptr = self._zero_ptr = None
            for buf in self._bufs.values():
                self.cl.lib.clReleaseMemObject(buf)
            self._bufs.clear()
            self._refs.clear()
            self._pending_free.clear()
            self._used_bytes = 0
            if self.queue:
                self.cl.lib.clReleaseCommandQueue(self.queue)
                self.queue = None
            if self.ctx:
                self.cl.lib.clReleaseContext(self.ctx)
                self.ctx = None

    @property
    def used_bytes(self):
        return self._used_bytes

    @property
    def info(self):
        return {"kind": "vram", "device": self.device["name"],
                "platform": self.device["platform"], "gpu_global_mib": self.device["global"] >> 20,
                "chunk_kib": self.chunk_bytes >> 10, "quota_mib": self.max_bytes >> 20,
                "used_mib": round(self._used_bytes / 1048576.0, 2),
                "allocated_chunks": len(self._bufs)}


class HostStore(object):
    """仅用于无 GPU 环境验证 NFSv3 协议层；数据放主机内存，不冒充显存。"""
    kind = "host"

    def __init__(self, max_bytes=DEFAULT_MAX_MIB << 20, chunk_bytes=HOST_CHUNK_BYTES, **kw):
        self.chunk_bytes = int(chunk_bytes)
        self.hard_limit = int(max_bytes)
        self.max_bytes = int(max_bytes)
        self.max_chunks = max(1, self.max_bytes // self.chunk_bytes)
        self._bufs = {}
        self._refs = {}
        self._pending_free = set()
        self._next_idx = 0
        self._used_bytes = 0
        self._lock = threading.Lock()

    def alloc(self, zero=True):
        with self._lock:
            if len(self._bufs) >= self.max_chunks:
                raise MemoryError("host store quota exceeded")
            idx = self._next_idx
            self._next_idx += 1
            self._bufs[idx] = bytearray(self.chunk_bytes)  # 主机内存本就零初始化，无需分支
            self._refs[idx] = 0
            self._used_bytes += self.chunk_bytes
            return idx

    def _actual_free(self, idx):
        if self._bufs.pop(idx, None) is not None:
            self._used_bytes -= self.chunk_bytes
        self._refs.pop(idx, None)
        self._pending_free.discard(idx)

    def pin(self, idx):
        with self._lock:
            if idx not in self._bufs or idx in self._pending_free:
                return False
            self._refs[idx] = int(self._refs.get(idx, 0)) + 1
            return True

    def unpin(self, idx):
        with self._lock:
            n = int(self._refs.get(idx, 0)) - 1
            if n > 0:
                self._refs[idx] = n
                return
            if idx in self._pending_free:
                self._actual_free(idx)
            else:
                self._refs.pop(idx, None)

    def free(self, idx):
        """删掉主机块；锁外 DMA 持有引用时延迟到最后一个 unpin。"""
        with self._lock:
            if idx not in self._bufs:
                return
            if int(self._refs.get(idx, 0)) > 0:
                self._pending_free.add(idx)
                return
            self._actual_free(idx)

    def set_quota(self, max_bytes):
        with self._lock:
            limit = max(self.chunk_bytes, min(int(max_bytes), self.hard_limit))
            limit = max(limit, self._used_bytes)
            self.max_bytes = limit
            self.max_chunks = max(1, limit // self.chunk_bytes)
            return self.max_bytes

    def write(self, idx, off, data):
        with self._lock:
            self._bufs[idx][off:off + len(data)] = data

    def read(self, idx, off, length):
        with self._lock:
            return bytes(self._bufs[idx][off:off + length])

    def close(self):
        with self._lock:
            self._bufs.clear()
            self._refs.clear()
            self._pending_free.clear()
            self._used_bytes = 0

    @property
    def used_bytes(self):
        return self._used_bytes

    @property
    def info(self):
        return {"kind": "host", "chunk_kib": self.chunk_bytes >> 10,
                "quota_mib": self.max_bytes >> 20,
                "used_mib": round(self._used_bytes / 1048576.0, 2),
                "allocated_chunks": len(self._bufs)}


# ---------------------------------------------------------------------------
# 内存目录树（数据块全部走 store）
# ---------------------------------------------------------------------------
FATTR_TYPE = {"file": 1, "dir": 2, "symlink": 5}


@dataclass
class Node:
    ino: int
    kind: str
    mode: int = 0o644
    uid: int = 0
    gid: int = 0
    atime: float = field(default_factory=time.time)
    mtime: float = field(default_factory=time.time)
    ctime: float = field(default_factory=time.time)
    parent: int = 1
    children: dict = None
    chunks: list = None
    size: int = 0
    target: bytes = b""

    def touch(self):
        t = time.time()
        self.mtime = t
        self.ctime = t


class Vfs(object):
    def __init__(self, store):
        self.store = store
        self.cb = store.chunk_bytes
        self.lock = threading.RLock()
        self.nodes = {}
        self.next_ino = 2
        self.counters = {"reads": 0, "read_bytes": 0, "writes": 0, "write_bytes": 0}
        root = Node(1, "dir", 0o777, children={})
        root.nlink = 2
        self.nodes[1] = root

    # --- helpers ---
    def _ino(self):
        i = self.next_ino
        self.next_ino += 1
        return i

    def get(self, fh_bytes):
        if len(fh_bytes) != 8:
            return None
        ino = struct.unpack(">Q", fh_bytes)[0]
        return self.nodes.get(ino)

    def fh(self, node):
        return p64(node.ino)

    def fattr(self, n):
        nlink = 2 + len([c for c in (n.children or {}).values()
                         if self.nodes[c].kind == "dir"]) if n.kind == "dir" else 1
        if n.kind == "symlink":
            size = len(n.target)
        elif n.kind == "dir":
            size = 512
        else:
            size = n.size
        used = size
        if n.kind == "file":
            used = sum(1 for c in (n.chunks or []) if c is not None) * self.cb
        return (p32(FATTR_TYPE[n.kind]) + p32(n.mode) + p32(nlink) + p32(n.uid) + p32(n.gid)
                + p64(size) + p64(used) + p32(0) + p32(0) + p64(1) + p64(n.ino)
                + nfstime(n.atime) + nfstime(n.mtime) + nfstime(n.ctime))

    def post_attr(self, n):
        if n is None:
            return p32(0)
        return p32(1) + self.fattr(n)

    def post_fh(self, n):
        """post_op_fh3：READDIRPLUS entry3.name_handle 使用（含 present 布尔）。"""
        if n is None:
            return p32(0)
        return p32(1) + pop_(self.fh(n))

    def fh3(self, n):
        """裸 nfs_fh3：CREATE/MKDIR/SYMLINK3resok.obj 使用，无 present 布尔。

        RFC 1813：CREATE3resok = nfs_fh3 obj + post_op_attr + wcc_data；
        多写一个 p32(1) 会让 macOS NFS 客户端解析报 RPC struct is bad (72)。
        """
        return pop_(self.fh(n)) if n is not None else p32(0)

    def wcc(self, n, pre=None):
        # wcc_data = pre_op_attr + post_op_attr（RFC 1813）。
        # 缺省 pre 仍 absent，兼容既有契约；CREATE/MKDIR/SYMLINK 传父目录
        # 修改前属性，macOS 客户端在父目录有属性缓存时要求 pre 存在，
        # 否则解析报 errno 72 RPC struct is bad（mkdir -p/批量复制全失败）。
        if pre is None:
            pre_attr = p32(0)
        elif isinstance(pre, (bytes, bytearray)):
            pre_attr = bytes(pre)  # 调用前捕获的 post_op_attr 快照（含 present 布尔）
        else:
            pre_attr = self.post_attr(pre)
        return pre_attr + self.post_attr(n)

    def lookup_child(self, d, name):
        if d is None or d.kind != "dir":
            return None
        return self.nodes.get((d.children or {}).get(name))

    def create(self, d, name, kind, mode=0o644, uid=0, gid=0):
        if name in (b".", b"..") or b"/" in name or b"\0" in name:
            raise ValueError("bad name")
        if name in (d.children or {}):
            raise FileExistsError(name)
        n = Node(self._ino(), kind, mode, parent=d.ino)
        n.uid = int(uid)
        n.gid = int(gid)
        if kind == "dir":
            n.children = {}
            n.mode = 0o755
        if kind == "file":
            n.chunks = []
        self.nodes[n.ino] = n
        d.children[name] = n.ino
        d.touch()
        return n

    def unlink(self, d, name):
        ino = (d.children or {}).get(name)
        if ino is None:
            raise FileNotFoundError(name)
        n = self.nodes[ino]
        if n.kind == "dir":
            if n.children:
                raise IsADirectoryError(name)
            n.children = None
        else:
            for c in (n.chunks or []):
                if c is not None:
                    self.store.free(c)
        d.children.pop(name, None)
        self.nodes.pop(ino, None)
        d.touch()
        return n

    # --- file data ---
    def _ensure_chunk(self, n, idx, zero=True):
        while len(n.chunks) <= idx:
            n.chunks.append(None)
        if n.chunks[idx] is None:
            n.chunks[idx] = self.store.alloc(zero=zero)
        return n.chunks[idx]

    def read(self, n, off, count):
        if off >= n.size:
            return bytearray()
        count = min(count, n.size - off)
        total = count
        idx0, coff0 = divmod(off, self.cb)
        # 单块读（常见 1MiB READ）：直接返回 store 生成的 bytearray，避免再拼接拷贝一次
        if idx0 < len(n.chunks) and n.chunks[idx0] is not None and min(count, self.cb - coff0) == count \
                and coff0 + count <= self.cb:
            out = self.store.read(n.chunks[idx0], coff0, count)
            n.atime = time.time()
            self.counters["reads"] += 1
            self.counters["read_bytes"] += len(out)
            return out
        # 跨块读：一次预分配目标缓冲，逐块写入，避免 bytearray += 反复扩容拷贝
        out = bytearray(total)
        pos_out = 0
        while count > 0:
            idx, coff = divmod(off, self.cb)
            take = min(count, self.cb - coff)
            blk = n.chunks[idx] if idx < len(n.chunks) else None
            if blk is None:
                out[pos_out:pos_out + take] = b"\0" * take
            else:
                out[pos_out:pos_out + take] = self.store.read(blk, coff, take)
            off += take
            pos_out += take
            count -= take
        n.atime = time.time()
        self.counters["reads"] += 1
        self.counters["read_bytes"] += len(out)
        return out  # bytearray：调用方可直接作为 NFS 回复负载发送，少一次 bytes 拷贝

    def write(self, n, off, data):
        if not data:
            return 0
        pos = off
        mv = memoryview(data)
        i = 0
        while i < len(data):
            idx, coff = divmod(pos, self.cb)
            take = min(len(data) - i, self.cb - coff)
            fresh = idx >= len(n.chunks) or n.chunks[idx] is None
            # 新块被本次写入从块首完整覆盖：跳过分配清零，少一次整块 1MiB DMA
            skip_zero = fresh and coff == 0 and take >= self.cb
            blk = self._ensure_chunk(n, idx, zero=not skip_zero)
            self.store.write(blk, coff, mv[i:i + take])  # memoryview 零拷贝传递
            pos += take
            i += take
        n.size = max(n.size, off + len(data))
        n.touch()
        self.counters["writes"] += 1
        self.counters["write_bytes"] += len(data)
        return len(data)

    # --- 锁外数据路径：锁内仅做元数据与 chunk pin 快照，锁外做 OpenCL DMA ---
    def begin_io_read(self, n, off, count):
        """须在 vfs.lock 内调用；返回 (plan, pins, total)，并更新 atime 与统计。"""
        if off >= n.size:
            return None, [], 0
        count = min(count, n.size - off)
        plan = []
        pins = []
        cur = off
        left = count
        while left > 0:
            idx, coff = divmod(cur, self.cb)
            take = min(left, self.cb - coff)
            blk = n.chunks[idx] if idx < len(n.chunks or []) else None
            if blk is not None and self.store.pin(blk):
                pins.append(blk)
            plan.append((blk, coff, take))
            cur += take
            left -= take
        n.atime = time.time()
        self.counters["reads"] += 1
        self.counters["read_bytes"] += count
        return plan, pins, count

    def finish_io_read(self, plan, pins, total):
        """在 vfs.lock 外执行 store.read；无论成败都 unpin，避免泄漏显存块。"""
        try:
            if not plan or total <= 0:
                return bytearray()
            if len(plan) == 1 and plan[0][0] is not None:
                blk, coff, take = plan[0]
                return self.store.read(blk, coff, take)
            out = bytearray(total)
            pos = 0
            for blk, coff, take in plan:
                if blk is None:
                    out[pos:pos + take] = b"\0" * take
                else:
                    out[pos:pos + take] = self.store.read(blk, coff, take)
                pos += take
            return out
        finally:
            for blk in pins:
                self.store.unpin(blk)

    def begin_io_write(self, n, off, data):
        """须在 vfs.lock 内调用；分配 chunk 并 pin，返回 (plan, pins)。"""
        if not data:
            return [], []
        pos = off
        mv = memoryview(data)
        i = 0
        plan = []
        pins = []
        while i < len(data):
            idx, coff = divmod(pos, self.cb)
            take = min(len(data) - i, self.cb - coff)
            fresh = idx >= len(n.chunks) or n.chunks[idx] is None
            skip_zero = fresh and coff == 0 and take >= self.cb
            blk = self._ensure_chunk(n, idx, zero=not skip_zero)
            if self.store.pin(blk):
                pins.append(blk)
            plan.append((blk, coff, mv[i:i + take]))
            pos += take
            i += take
        n.size = max(n.size, off + len(data))
        n.touch()
        self.counters["writes"] += 1
        self.counters["write_bytes"] += len(data)
        return plan, pins

    def finish_io_write(self, plan, pins):
        """在 vfs.lock 外执行 store.write；无论成败都 unpin。"""
        try:
            total = 0
            for blk, coff, chunk in plan:
                self.store.write(blk, coff, chunk)
                total += len(chunk)
            return total
        finally:
            for blk in pins:
                self.store.unpin(blk)

    def truncate(self, n, new_size):
        new_size = max(0, int(new_size))
        nchunks = (new_size + self.cb - 1) // self.cb
        for i in range(nchunks, len(n.chunks or [])):
            if n.chunks[i] is not None:
                self.store.free(n.chunks[i])
        if n.chunks is not None:
            del n.chunks[nchunks:]
        if new_size > n.size:
            pass  # 尾部空洞按 0 读
        elif new_size < n.size and n.chunks:
            rem = new_size % self.cb
            last = nchunks - 1
            if rem and 0 <= last < len(n.chunks) and n.chunks[last] is not None:
                if getattr(self, "_zero_cache", None) is None:
                    self._zero_cache = bytes(self.cb)
                self.store.write(n.chunks[last], rem, self._zero_cache[:self.cb - rem])
        n.size = new_size
        n.touch()


# ---------------------------------------------------------------------------
# NFSv3 / MOUNTv3 协议层
# ---------------------------------------------------------------------------
NFS_OK = 0
NFSERR_PERM = 1
NFSERR_NOENT = 2
NFSERR_IO = 5
NFSERR_ACCES = 13
NFSERR_EXIST = 17
NFSERR_NOTDIR = 20
NFSERR_ISDIR = 21
NFSERR_INVAL = 22
NFSERR_NOSPC = 28
NFSERR_NAMETOOLONG = 63
NFSERR_NOTSUPP = 45
NFSERR_NOTEMPTY = 66

PROG_NFS = 100003
PROG_MOUNT = 100005


def sattr3_parse(buf, off):
    """返回 (attrs dict, new_off)。attrs 只含客户端显式设置的字段。"""
    attrs = {}
    set_, off = u32(buf, off)
    if set_:
        attrs["mode"], off = u32(buf, off)
    set_, off = u32(buf, off)
    if set_:
        attrs["uid"], off = u32(buf, off)
    set_, off = u32(buf, off)
    if set_:
        attrs["gid"], off = u32(buf, off)
    set_, off = u32(buf, off)
    if set_:
        attrs["size"], off = u64(buf, off)
    for key in ("atime", "mtime"):
        how, off = u32(buf, off)
        if how == 2:
            sec, off = u32(buf, off)
            nsec, off = u32(buf, off)
            attrs[key] = sec + nsec / 1e9
    return attrs, off


def apply_sattr(vfs, n, attrs):
    if n.kind == "dir" and "size" in attrs:
        return NFSERR_ISDIR
    if "mode" in attrs:
        n.mode = attrs["mode"] & 0o7777
    if "uid" in attrs:
        n.uid = attrs["uid"]
    if "gid" in attrs:
        n.gid = attrs["gid"]
    if "size" in attrs and n.kind == "file":
        vfs.truncate(n, attrs["size"])
    if "atime" in attrs:
        n.atime = attrs["atime"]
    if "mtime" in attrs:
        n.mtime = attrs["mtime"]
    n.ctime = time.time()
    return NFS_OK


class NfsHandler(object):
    def __init__(self, vfs):
        self.vfs = vfs
        # 复用 Vfs 的同一把可重入锁：NFS 过程与统计快照必须互斥，
        # 否则 stats_snapshot 遍历 vfs.nodes 时并发建/删节点会抛
        # RuntimeError: dictionary changed size during iteration，直接崩掉整个显存服务（卷断联）
        self.lock = vfs.lock
        # 每个 TCP 连接一个线程，但共享同一 handler：用 thread-local 传递本次 RPC
        # 的 AUTH_UNIX 身份，供 CREATE/MKDIR/SYMLINK 归属新建节点，避免跨连接串号。
        self._tls = threading.local()

    def handle(self, prog, vers, proc, args, cred=None):
        if cred is not None:
            self._tls.cred = cred
        if prog == PROG_MOUNT:
            if vers != 3:
                return None, "PROG_MISMATCH"
            return self.mount(proc, args), None
        if prog == PROG_NFS:
            if vers != 3:
                return None, "PROG_MISMATCH"
            # READ/WRITE 的 OpenCL DMA 移出全局锁：锁内只做元数据与 chunk pin，
            # 锁外传数据，避免大块读写阻塞 LOOKUP/CREATE/GETATTR 引发 RPC 排队转圈。
            if proc == 6:
                return self._read_data(args), None
            if proc == 7:
                return self._write_data(args), None
            with self.lock:
                return self.nfs(proc, args), None
        return None, "PROG_UNAVAIL"

    def _read_data(self, a):
        v = self.vfs
        try:
            fh, off = uopaque(a, 0)
            roff, off = u64(a, off)
            count, off = u32(a, off)
            with self.lock:
                n = v.get(fh)
                if not n:
                    return p32(NFSERR_NOENT) + v.post_attr(None)
                if n.kind != "file":
                    return p32(NFSERR_ISDIR) + v.post_attr(n)
                plan, pins, total = v.begin_io_read(n, roff, min(count, 1 << 22))
                attr = v.post_attr(n)
                size = n.size
            data = v.finish_io_read(plan, pins, total)
            eof = 1 if roff + len(data) >= size else 0
            hdr = p32(0) + attr + p32(len(data)) + p32(eof) + p32(len(data))
            pad = pad4(len(data))
            return [hdr, data, b"\0" * pad] if pad else [hdr, data]
        except Exception:
            return p32(NFSERR_IO) + v.post_attr(None)

    def _write_data(self, a):
        v = self.vfs
        try:
            fh, off = uopaque(a, 0)
            woff, off = u64(a, off)
            count, off = u32(a, off)
            _stable, off = u32(a, off)
            data, off = uopaque_view(a, off)
            data = data[:count]
            with self.lock:
                n = v.get(fh)
                if not n:
                    return p32(NFSERR_NOENT) + v.wcc(None)
                if n.kind != "file":
                    return p32(NFSERR_ISDIR) + v.wcc(n)
                plan, pins = v.begin_io_write(n, woff, data)
                wcc = v.wcc(n)
            written = v.finish_io_write(plan, pins)
            return p32(0) + wcc + p32(written) + p32(2) + b"\0" * 8
        except MemoryError:
            return p32(NFSERR_NOSPC) + v.wcc(None)
        except Exception:
            return p32(NFSERR_IO) + v.wcc(None)

    def _cred_ids(self):
        """当前 RPC 调用者的 AUTH_UNIX 身份；缺省 (0, 0)。"""
        c = getattr(self._tls, "cred", None)
        if not isinstance(c, dict):
            return 0, 0
        return int(c.get("uid") or 0), int(c.get("gid") or 0)

    # MOUNT v3
    def mount(self, proc, args):
        v = self.vfs
        if proc == 0:
            return b""
        if proc == 1:  # MNT
            _path, off = uopaque(args, 0)
            return p32(0) + pop_(v.fh(v.nodes[1])) + p32(2) + p32(0) + p32(1)
        if proc == 3:  # UMNT
            return p32(0)
        if proc == 4:  # UMNTALL
            return p32(0)
        if proc == 5:  # EXPORT
            return p32(0) + pstr(b"/") + p32(0) + p32(0)
        if proc == 2:  # DUMP
            return p32(1) + p32(0) + p32(0)  # bool false end
        return p32(0)

    # NFS v3
    def nfs(self, proc, a):
        v = self.vfs
        try:
            if proc == 0:
                return b""
            if proc == 1:  # GETATTR
                fh, off = uopaque(a, 0)
                n = v.get(fh)
                if not n:
                    return p32(NFSERR_NOENT)
                return p32(0) + v.fattr(n)
            if proc == 2:  # SETATTR
                fh, off = uopaque(a, 0)
                n = v.get(fh)
                if not n:
                    return p32(NFSERR_NOENT) + v.wcc(None)
                attrs, off = sattr3_parse(a, off)
                # guard
                guard, off = u32(a, off)
                if guard:
                    _sec, off = u32(a, off)
                    _nsec, off = u32(a, off)
                st = apply_sattr(v, n, attrs)
                return p32(st) + v.wcc(n)
            if proc == 3:  # LOOKUP
                fh, off = uopaque(a, 0)
                name, off = uopaque(a, off)
                d = v.get(fh)
                if not d or d.kind != "dir":
                    return p32(NFSERR_NOTDIR) + v.post_attr(d)
                if name == b".":
                    n = d
                elif name == b"..":
                    n = v.nodes.get(d.parent, d)
                else:
                    n = v.lookup_child(d, name)
                if not n:
                    return p32(NFSERR_NOENT) + v.post_attr(d)
                # LOOKUP3resok.object 是裸 nfs_fh3（不是 post_op_fh3，无 present 布尔）
                return p32(0) + pop_(v.fh(n)) + v.post_attr(n) + v.post_attr(d)
            if proc == 4:  # ACCESS
                fh, off = uopaque(a, 0)
                req, off = u32(a, off)
                n = v.get(fh)
                if not n:
                    return p32(NFSERR_NOENT) + v.post_attr(None)
                return p32(0) + v.post_attr(n) + p32(req & 0x3F)
            if proc == 5:  # READLINK
                fh, off = uopaque(a, 0)
                n = v.get(fh)
                if not n:
                    return p32(NFSERR_NOENT) + v.post_attr(None)
                if n.kind != "symlink":
                    return p32(NFSERR_INVAL) + v.post_attr(n)
                return p32(0) + v.post_attr(n) + pstr(n.target)
            if proc == 6:  # READ
                fh, off = uopaque(a, 0)
                roff, off = u64(a, off)
                count, off = u32(a, off)
                n = v.get(fh)
                if not n:
                    return p32(NFSERR_NOENT) + v.post_attr(None)
                if n.kind != "file":
                    return p32(NFSERR_ISDIR) + v.post_attr(n)
                data = v.read(n, roff, min(count, 1 << 22))
                eof = 1 if roff + len(data) >= n.size else 0
                hdr = p32(0) + v.post_attr(n) + p32(len(data)) + p32(eof) + p32(len(data))
                pad = pad4(len(data))
                # 分段回复：负载零拷贝直发，避免 pop_(data) 再拼一次 1MiB
                return [hdr, data, b"\0" * pad] if pad else [hdr, data]
            if proc == 7:  # WRITE
                fh, off = uopaque(a, 0)
                woff, off = u64(a, off)
                count, off = u32(a, off)
                _stable, off = u32(a, off)
                data, off = uopaque_view(a, off)  # 零拷贝视图，data[:count] 仍为视图
                n = v.get(fh)
                if not n:
                    return p32(NFSERR_NOENT) + v.wcc(None)
                if n.kind != "file":
                    return p32(NFSERR_ISDIR) + v.wcc(n)
                data = data[:count]
                try:
                    written = v.write(n, woff, data)
                except MemoryError:
                    return p32(NFSERR_NOSPC) + v.wcc(n)
                return (p32(0) + v.wcc(n) + p32(written) + p32(2)  # FILE_SYNC
                        + b"\0" * 8)
            if proc == 8:  # CREATE
                fh, off = uopaque(a, 0)
                name, off = uopaque(a, off)
                how, off = u32(a, off)
                attrs = {}
                if how in (0, 1):
                    attrs, off = sattr3_parse(a, off)
                else:
                    # EXCLUSIVE: nfs_verf3[8] 固定 8 字节，无 XDR 长度前缀
                    _verf, off = a[off:off + 8], off + 8
                d = v.get(fh)
                if not d or d.kind != "dir":
                    return p32(NFSERR_NOTDIR) + v.wcc(d)
                if how == 1 and name in (d.children or {}):
                    return p32(NFSERR_EXIST) + v.wcc(d)
                if name in (d.children or {}):
                    n = v.nodes[d.children[name]]
                    if n.kind == "dir":
                        return p32(NFSERR_ISDIR) + v.wcc(d)
                else:
                    try:
                        pre_dir_attr = v.post_attr(d)  # 修改前父目录属性快照（wcc.pre_op_attr）
                        cu, cg = self._cred_ids()
                        n = v.create(d, name, "file", attrs.get("mode", 0o644),
                                     uid=attrs.get("uid", cu), gid=attrs.get("gid", cg))
                    except FileExistsError:
                        return p32(NFSERR_EXIST) + v.wcc(d)
                    except ValueError:
                        return p32(NFSERR_INVAL) + v.wcc(d)
                apply_sattr(v, n, {k: x for k, x in attrs.items() if k != "size"})
                if "size" in attrs:
                    v.truncate(n, attrs["size"])
                return p32(0) + v.fh3(n) + v.post_attr(n) + v.wcc(d, pre=pre_dir_attr)
            if proc == 9:  # MKDIR
                fh, off = uopaque(a, 0)
                name, off = uopaque(a, off)
                attrs, off = sattr3_parse(a, off)
                d = v.get(fh)
                if not d or d.kind != "dir":
                    return p32(NFSERR_NOTDIR) + v.wcc(d)
                try:
                    pre_dir_attr = v.post_attr(d)
                    cu, cg = self._cred_ids()
                    n = v.create(d, name, "dir", attrs.get("mode", 0o755),
                                 uid=attrs.get("uid", cu), gid=attrs.get("gid", cg))
                except FileExistsError:
                    return p32(NFSERR_EXIST) + v.wcc(d)
                except ValueError:
                    return p32(NFSERR_INVAL) + v.wcc(d)
                return p32(0) + v.fh3(n) + v.post_attr(n) + v.wcc(d, pre=pre_dir_attr)
            if proc == 10:  # SYMLINK
                fh, off = uopaque(a, 0)
                name, off = uopaque(a, off)
                _attrs, off = sattr3_parse(a, off)
                target, off = uopaque(a, off)
                d = v.get(fh)
                if not d or d.kind != "dir":
                    return p32(NFSERR_NOTDIR) + v.wcc(d)
                try:
                    pre_dir_attr = v.post_attr(d)
                    cu, cg = self._cred_ids()
                    n = v.create(d, name, "symlink", 0o777, uid=cu, gid=cg)
                except FileExistsError:
                    return p32(NFSERR_EXIST) + v.wcc(d)
                n.target = target
                return p32(0) + v.fh3(n) + v.post_attr(n) + v.wcc(d, pre=pre_dir_attr)
            if proc in (11, 15):  # MKNOD / LINK unsupported
                fh, off = uopaque(a, 0)
                return p32(NFSERR_NOTSUPP) + v.wcc(v.get(fh))
            if proc in (12, 13):  # REMOVE / RMDIR
                fh, off = uopaque(a, 0)
                name, off = uopaque(a, off)
                d = v.get(fh)
                if not d or d.kind != "dir":
                    return p32(NFSERR_NOTDIR) + v.wcc(d)
                n = v.lookup_child(d, name)
                if not n:
                    return p32(NFSERR_NOENT) + v.wcc(d)
                if proc == 12 and n.kind == "dir":
                    return p32(NFSERR_ISDIR) + v.wcc(d)
                if proc == 13 and n.kind != "dir":
                    return p32(NFSERR_NOTDIR) + v.wcc(d)
                if n.kind == "dir" and n.children:
                    return p32(NFSERR_NOTEMPTY) + v.wcc(d)
                v.unlink(d, name)
                return p32(0) + v.wcc(d)
            if proc == 14:  # RENAME
                ffh, off = uopaque(a, 0)
                fname, off = uopaque(a, off)
                tfh, off = uopaque(a, off)
                tname, off = uopaque(a, off)
                fd = v.get(ffh)
                td = v.get(tfh)
                if not fd or not td or fd.kind != "dir" or td.kind != "dir":
                    return p32(NFSERR_NOTDIR) + v.wcc(fd) + v.wcc(td)
                n = v.lookup_child(fd, fname)
                if not n:
                    return p32(NFSERR_NOENT) + v.wcc(fd) + v.wcc(td)
                if tname in (td.children or {}):
                    old = v.lookup_child(td, tname)
                    if old and old.kind == "dir" and (old.children or {}):
                        return p32(NFSERR_NOTEMPTY) + v.wcc(fd) + v.wcc(td)
                    v.unlink(td, tname)
                fd.children.pop(fname, None)
                td.children[tname] = n.ino
                n.parent = td.ino
                fd.touch()
                td.touch()
                return p32(0) + v.wcc(fd) + v.wcc(td)
            if proc == 16:  # READDIR
                fh, off = uopaque(a, 0)
                cookie, off = u64(a, off)
                off += 8  # cookieverf 固定 8 字节
                count, off = u32(a, off)
                d = v.get(fh)
                if not d or d.kind != "dir":
                    return p32(NFSERR_NOTDIR) + v.post_attr(d)
                return self._readdir(d, cookie, count, plus=False)
            if proc == 17:  # READDIRPLUS
                fh, off = uopaque(a, 0)
                cookie, off = u64(a, off)
                off += 8  # cookieverf 固定 8 字节
                dmax, off = u32(a, off)
                count, off = u32(a, off)
                d = v.get(fh)
                if not d or d.kind != "dir":
                    return p32(NFSERR_NOTDIR) + v.post_attr(d)
                return self._readdir(d, cookie, count, plus=True)
            if proc == 18:  # FSSTAT
                fh, off = uopaque(a, 0)
                n = v.get(fh)
                if not n:
                    return p32(NFSERR_NOENT) + v.post_attr(None)
                used = v.store.used_bytes
                total = max(v.store.max_bytes, used)
                files = len(v.nodes)
                return (p32(0) + v.post_attr(n) + p64(total) + p64(total - used)
                        + p64(total - used) + p64(65536) + p64(65536 - files)
                        + p64(65536 - files) + p32(0))
            if proc == 19:  # FSINFO
                fh, off = uopaque(a, 0)
                n = v.get(fh)
                if not n:
                    return p32(NFSERR_NOENT) + v.post_attr(None)
                # NFS 最大传输尺寸：默认 256KiB（与 Rust 数据面一致，WB_VRAM_NFS_MAX_IO_KIB 可调）。
                # 实测 256KiB 顺序读写接近 DMA 上限、编译混合负载综合最优；旧 64KiB 上限 RPC 多 4 倍。
                try:
                    _kib = int(os.environ.get("WB_VRAM_NFS_MAX_IO_KIB", "256") or "256")
                except ValueError:
                    _kib = 256
                pref = max(4096, min(4 << 20, _kib * 1024))
                return (p32(0) + v.post_attr(n) + p32(pref) + p32(pref) + p32(4096)
                        + p32(pref) + p32(pref) + p32(4096) + p32(16384)
                        + p64(v.store.max_bytes) + p32(0) + p32(1000000) + p32(0x1A))
            if proc == 20:  # PATHCONF
                fh, off = uopaque(a, 0)
                n = v.get(fh)
                if not n:
                    return p32(NFSERR_NOENT) + v.post_attr(None)
                return (p32(0) + v.post_attr(n) + p32(1) + p32(255)
                        + p32(0) + p32(0) + p32(0) + p32(1))
            if proc == 21:  # COMMIT
                fh, off = uopaque(a, 0)
                _off, off = u64(a, off)
                _cnt, off = u32(a, off)
                n = v.get(fh)
                if not n:
                    return p32(NFSERR_NOENT) + v.wcc(None)
                return p32(0) + v.wcc(n) + b"\0" * 8
            return p32(NFSERR_NOTSUPP)
        except (ValueError, struct.error):
            return p32(NFSERR_INVAL)

    def _readdir(self, d, cookie, count, plus):
        v = self.vfs
        entries = sorted((d.children or {}).items())
        start = int(cookie)
        base = p32(0) + v.post_attr(d) + b"\0" * 8
        chosen = []
        budget = max(64, int(count) - len(base) - 64)
        used = 0
        for idx in range(start, len(entries)):
            name, ino = entries[idx]
            child = v.nodes.get(ino)
            if child is None:
                continue
            eb = p64(child.ino) + pstr(name)
            if plus:
                eb += v.post_attr(child) + v.post_fh(child)
            used += len(eb) + 4 + 16
            if chosen and used > budget:
                break
            chosen.append((idx, name, child))
        out = bytearray(base)
        if not chosen:
            out += p32(0)
            out += p32(1)  # eof
            return bytes(out)
        out += p32(1)  # dirlist.entries present
        for i, (idx, name, child) in enumerate(chosen):
            body = p64(child.ino) + pstr(name) + p64(idx + 1)
            if plus:
                body += v.post_attr(child) + v.post_fh(child)
            out += body
            out += p32(1 if i + 1 < len(chosen) else 0)  # nextentry 可选指针
        # 只有本页已覆盖最后一个条目才 EOF；还有剩余条目时必须 0 让客户端用 cookie 续读
        out += p32(1 if chosen[-1][0] + 1 >= len(entries) else 0)
        return bytes(out)


def parse_rpc_call(data):
    if len(data) < 24:
        raise ValueError("short rpc")
    xid, mtype, rpcvers, prog, vers, proc = struct.unpack_from(">6I", data, 0)
    if mtype != 0 or rpcvers != 2:
        raise ValueError("not rpc call v2")
    off = 24
    # credentials: flavor u32 + opaque body<> (padded) + verifier 同构
    cred = {"uid": 0, "gid": 0}
    flav, off = u32(data, off)
    ln, off = u32(data, off)
    if flav == 1 and ln >= 16:
        # AUTH_UNIX: stamp(u32) + machinename<>(u32+str+pad4) + uid(u32) + gid(u32) + gids<>
        try:
            mlen, p = u32(data, off + 4)
            p += mlen + pad4(mlen)
            cu, p = u32(data, p)
            cg, _ = u32(data, p)
            cred = {"uid": int(cu), "gid": int(cg)}
        except (ValueError, IndexError, struct.error):
            pass
    off += ln + pad4(ln)
    _flav2, off = u32(data, off)
    ln2, off = u32(data, off)
    off += ln2 + pad4(ln2)
    # bytearray/memoryview 请求直接给 memoryview 参数视图，避免整包切片拷贝（WRITE 1MiB）
    args = data[off:] if isinstance(data, bytes) else memoryview(data)[off:]
    return xid, prog, vers, proc, args, cred


def build_rpc_reply_parts(xid, body, accept_stat=0, mismatch=None):
    hdr = struct.pack(">6I", xid, 1, 0, 0, 0, accept_stat)
    if accept_stat == 2 and mismatch:
        hdr += struct.pack(">II", mismatch[0], mismatch[1])
    if body is None:
        return [hdr]
    if isinstance(body, (list, tuple)):
        return [hdr] + list(body)
    return [hdr, body]


def build_rpc_reply(xid, body, accept_stat=0, mismatch=None):
    return b"".join(bytes(p) for p in build_rpc_reply_parts(xid, body, accept_stat, mismatch))


def handle_rpc(handler, data):
    try:
        xid, prog, vers, proc, args, cred = parse_rpc_call(data)
    except ValueError:
        return None
    if hasattr(handler, "_tls"):
        handler._tls.cred = cred
    body, err = handler.handle(prog, vers, proc, args)
    if err == "PROG_UNAVAIL":
        return build_rpc_reply_parts(xid, b"", accept_stat=1)
    if err == "PROG_MISMATCH":
        return build_rpc_reply_parts(xid, b"", accept_stat=2, mismatch=(3, 3))
    if body is None:
        return build_rpc_reply_parts(xid, b"", accept_stat=3)
    return build_rpc_reply_parts(xid, body)


class TcpRpcServer(object):
    def __init__(self, handler, port=0, mount_port=0, host=HOST, verbose=False):
        self.handler = handler
        self.host = host
        self.verbose = verbose
        self.nfs_sock = self._listen(port)
        self.mount_sock = self._listen(mount_port)
        self.nfs_port = self.nfs_sock.getsockname()[1]
        self.mount_port = self.mount_sock.getsockname()[1]
        self.running = True
        self.threads = []
        for sock, tag in ((self.nfs_sock, "nfs"), (self.mount_sock, "mount")):
            t = threading.Thread(target=self._accept_loop, args=(sock, tag), daemon=True)
            t.start()
            self.threads.append(t)

    SOCK_BUF = 4 << 20  # 4 MiB 套接字缓冲：1MiB NFS 回复/请求不必拆成多次 128KiB 往返

    @classmethod
    def _listen(cls, port):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        for opt in (socket.SO_SNDBUF, socket.SO_RCVBUF):
            try:
                s.setsockopt(socket.SOL_SOCKET, opt, cls.SOCK_BUF)
            except OSError:
                pass
        s.bind((HOST, int(port)))
        s.listen(64)
        s.settimeout(0.5)
        return s

    def _accept_loop(self, sock, tag):
        while self.running:
            try:
                conn, addr = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            t = threading.Thread(target=self._conn_loop, args=(conn, tag, addr), daemon=True)
            t.start()

    @staticmethod
    def _recv_into(conn, view):
        # 统一转 memoryview：bytearray 切片是拷贝，会写丢数据导致读循环错位挂死
        mv = view if isinstance(view, memoryview) else memoryview(view)
        pos = 0
        total = len(mv)
        while pos < total:
            n = conn.recv_into(mv[pos:])
            if n == 0:
                return False
            pos += n
        return True

    @classmethod
    def _recv_msg(cls, conn):
        """读一个 record-marking 请求；单分片直接 recv_into 进 bytearray，避免拼接拷贝。"""
        hdr4 = bytearray(4)
        msg = None
        got = 0
        while True:
            if not cls._recv_into(conn, hdr4):
                return None
            h = struct.unpack_from(">I", hdr4, 0)[0]
            ln = h & 0x7FFFFFFF
            if msg is None:
                msg = bytearray(ln)
            elif ln:
                msg.extend(b"\0" * ln)
            if ln and not cls._recv_into(conn, memoryview(msg)[got:got + ln]):
                return None
            got += ln
            if h & 0x80000000:
                return msg

    @staticmethod
    def _send_reply(conn, reply):
        """分段发送：record 头 + 各回复分片一次 sendmsg 写出（iov 零拷贝），部分写自动续发。"""
        parts = list(reply) if isinstance(reply, (list, tuple)) else [reply]
        total = sum(len(p) for p in parts)
        iovs = [memoryview(struct.pack(">I", 0x80000000 | total))]
        for p in parts:
            mv = p if isinstance(p, memoryview) else memoryview(p)
            if len(mv):  # 跳过空分片：否则 sendmsg 返回 0 会把正常小回复当失败断开连接（NULL/MNT 回归）
                iovs.append(mv)
        while iovs:
            n = conn.sendmsg(iovs)
            if n <= 0:
                raise OSError("sendmsg returned %r" % (n,))
            while n > 0 and iovs:
                head = iovs[0]
                if len(head) <= n:
                    n -= len(head)
                    iovs.pop(0)
                else:
                    iovs[0] = head[n:]
                    n = 0

    @staticmethod
    def _tune_keepalive(conn):
        """环回 TCP 保活：静默断链 15s 内探出，避免客户端误报「服务连接已中断」。"""
        try:
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            for lvl, name, val in (
                (socket.IPPROTO_TCP, "TCP_KEEPIDLE", 15),
                (socket.IPPROTO_TCP, "TCP_KEEPINTVL", 5),
                (socket.IPPROTO_TCP, "TCP_KEEPCNT", 3),
            ):
                opt = getattr(socket, name, None)
                if opt is not None:
                    conn.setsockopt(lvl, opt, val)
        except OSError:
            pass

    def _conn_loop(self, conn, tag, addr):
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._tune_keepalive(conn)
        for opt in (socket.SO_SNDBUF, socket.SO_RCVBUF):
            try:
                conn.setsockopt(socket.SOL_SOCKET, opt, self.SOCK_BUF)
            except OSError:
                pass
        try:
            while self.running:
                msg = self._recv_msg(conn)
                if msg is None:
                    break
                t0 = time.time()
                try:
                    reply = handle_rpc(self.handler, msg)
                except Exception as e:  # 兜底：任何处理异常都回 IO 错误，不能让连接悬空挂死客户端
                    sys.stderr.write("[vramfs] handler error: %r\n" % (e,))
                    sys.stderr.flush()
                    xid = struct.unpack_from(">I", msg, 0)[0] if len(msg) >= 4 else 0
                    reply = build_rpc_reply(xid, p32(NFSERR_IO))
                dt = time.time() - t0
                if dt >= 2.0:
                    sys.stderr.write("[vramfs] slow rpc %s %.2fs len=%d\n" % (tag, dt, len(msg)))
                    sys.stderr.flush()
                if reply is None:
                    break
                if self.verbose:
                    try:
                        xid, prog, vers, proc, _ = parse_rpc_call(msg)
                        sys.stderr.write("[vramfs] %s xid=%d prog=%d v%d proc=%d args=%dB %s -> %dB\n"
                                         % (tag, xid, prog, vers, proc, len(msg),
                                            bytes(msg[-24:]).hex(), sum(len(p) for p in reply)))
                        sys.stderr.flush()
                    except Exception:
                        pass
                self._send_reply(conn, reply)
        except (OSError, ValueError) as e:
            # 记录断链原因（静默关闭会让 macOS NFS 客户端弹「服务连接已中断」却无服务端证据）
            sys.stderr.write("[vramfs] conn closed %s %s: %r\n" % (tag, addr, e))
            sys.stderr.flush()
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def close(self):
        self.running = False
        for s in (self.nfs_sock, self.mount_sock):
            try:
                s.close()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# 本地 RPC 自检客户端（不依赖 mount 权限）
# ---------------------------------------------------------------------------
def rpc_call(port, prog, vers, proc, args=b"", timeout=10):
    body = struct.pack(">6I", 0x1234, 0, 2, prog, vers, proc)
    body += p32(0) + p32(0) + p32(0) + p32(0) + args  # AUTH_NONE cred + verf
    s = socket.create_connection((HOST, port), timeout=timeout)
    try:
        s.sendall(struct.pack(">I", 0x80000000 | len(body)) + body)
        hdr = struct.pack(">I", 0)
        buf = b""
        while len(buf) < 4:
            c = s.recv(4 - len(buf))
            if not c:
                raise RuntimeError("rpc eof")
            buf += c
        h = struct.unpack(">I", buf)[0]
        ln = h & 0x7FFFFFFF
        data = b""
        while len(data) < ln:
            c = s.recv(ln - len(data))
            if not c:
                raise RuntimeError("rpc eof body")
            data += c
        return data[24:]
    finally:
        s.close()


def decode_readdir(body, plus=False):
    """解 READDIR/READDIRPLUS 回复（供自检/单测）；返回 (status, [(fid, name, cookie)], eof)。"""
    st, o = u32(body, 0)
    if st != 0:
        return st, [], False
    fa, o = u32(body, o)
    if fa:
        o += 84
    o += 8  # cookieverf
    entries = []
    head, o = u32(body, o)
    while head:
        fid, o = u64(body, o)
        name, o = uopaque(body, o)
        cookie, o = u64(body, o)
        if plus:
            fa, o = u32(body, o)
            if fa:
                o += 84
            fhp, o = u32(body, o)
            if fhp:
                fhl, o = u32(body, o)
                o += fhl + pad4(fhl)
        entries.append((fid, name, cookie))
        head, o = u32(body, o)
    eof, o = u32(body, o)
    if o != len(body):
        raise ValueError("readdir trailing %d bytes" % (len(body) - o))
    return 0, entries, bool(eof)


def selftest(store):
    vfs = Vfs(store)
    handler = NfsHandler(vfs)
    srv = TcpRpcServer(handler, 0, 0)
    try:
        # NFS NULL
        assert rpc_call(srv.nfs_port, PROG_NFS, 3, 0) == b"", "NFS NULL"
        # MOUNT MNT
        body = rpc_call(srv.mount_port, PROG_MOUNT, 3, 1, pstr(b"/"))
        st = struct.unpack_from(">I", body, 0)[0]
        assert st == 0, "MNT status %d" % st
        fh, off = uopaque(body, 4)
        assert len(fh) == 8
        # GETATTR root
        body = rpc_call(srv.nfs_port, PROG_NFS, 3, 1, pop_(fh))
        assert struct.unpack_from(">I", body, 0)[0] == 0
        # CREATE file
        name = b"hello.bin"
        sattr = p32(1) + p32(0o644) + p32(0) * 5
        args = pop_(fh) + pstr(name) + p32(0) + sattr
        body = rpc_call(srv.nfs_port, PROG_NFS, 3, 8, args)
        st = struct.unpack_from(">I", body, 0)[0]
        assert st == 0, "CREATE %d" % st
        # RFC 1813：CREATE3resok.obj 是裸 nfs_fh3，无 present 布尔
        nfh, off = uopaque(body, 4)
        # WRITE 3MiB pattern crossing chunk boundaries
        payload = (b"0123456789abcdef" * (3 * 1024 * 1024 // 16))
        args = pop_(nfh) + p64(0) + p32(len(payload)) + p32(0) + pop_(payload)
        body = rpc_call(srv.nfs_port, PROG_NFS, 3, 7, args)
        st = struct.unpack_from(">I", body, 0)[0]
        assert st == 0, "WRITE %d" % st
        # partial overwrite across boundary
        patch = b"Z" * 4096
        off_p = (1 << 20) - 2048
        body = rpc_call(srv.nfs_port, PROG_NFS, 3, 7,
                        pop_(nfh) + p64(off_p) + p32(len(patch)) + p32(0) + pop_(patch))
        assert struct.unpack_from(">I", body, 0)[0] == 0
        expect = bytearray(payload)
        expect[off_p:off_p + len(patch)] = patch
        # READ back in pieces
        got = bytearray()
        while len(got) < len(expect):
            body = rpc_call(srv.nfs_port, PROG_NFS, 3, 6,
                            pop_(nfh) + p64(len(got)) + p32(256 * 1024))
            st, o = u32(body, 0)
            assert st == 0, "READ %d" % st
            o += 0
            # post_op_attr: bool
            follow, o = u32(body, o)
            if follow:
                o += 84
            cnt, o = u32(body, o)
            eof, o = u32(body, o)
            data, o = uopaque(body, o)
            assert cnt == len(data)
            got += data
        assert bytes(got) == bytes(expect), "data mismatch %d/%d" % (len(got), len(expect))
        # LOOKUP + GETATTR size
        body = rpc_call(srv.nfs_port, PROG_NFS, 3, 3, pop_(fh) + pstr(name))
        st, o = u32(body, 0)
        assert st == 0, "LOOKUP status %d" % st
        nfh, o = uopaque(body, o)  # LOOKUP3resok.object 为裸 nfs_fh3
        assert len(nfh) == 8, "LOOKUP fh len %d" % len(nfh)
        body = rpc_call(srv.nfs_port, PROG_NFS, 3, 3, pop_(fh) + pstr(b"missing"))
        assert struct.unpack_from(">I", body, 0)[0] == NFSERR_NOENT, "LOOKUP missing"
        # MKDIR + READDIR/READDIRPLUS（多条目录项链表校验，覆盖空名错位回归）
        body = rpc_call(srv.nfs_port, PROG_NFS, 3, 9,
                        pop_(fh) + pstr(b"dir1") + sattr)
        st, o = u32(body, 0)
        assert st == 0, "MKDIR dir1 %d" % st
        # RFC 1813：MKDIR3resok.obj 是裸 nfs_fh3，无 present 布尔
        dir1_fh, o = uopaque(body, o)
        body = rpc_call(srv.nfs_port, PROG_NFS, 3, 16,
                        pop_(fh) + p64(0) + b"\0" * 8 + p32(4096))
        st, ents, eof = decode_readdir(body, False)
        assert st == 0 and eof, "READDIR"
        assert [e[1] for e in ents] == [b"dir1", b"hello.bin"], "READDIR names %r" % ([e[1] for e in ents],)
        body = rpc_call(srv.nfs_port, PROG_NFS, 3, 17,
                        pop_(fh) + p64(0) + b"\0" * 8 + p32(16384) + p32(1048576))
        st, ents, eof = decode_readdir(body, True)
        assert st == 0 and eof, "READDIRPLUS root"
        assert [e[1] for e in ents] == [b"dir1", b"hello.bin"], "READDIRPLUS root names %r" % (
            [e[1] for e in ents],)
        # 二级目录：dir1/sub + dir1/file2
        body = rpc_call(srv.nfs_port, PROG_NFS, 3, 9,
                        pop_(dir1_fh) + pstr(b"sub") + sattr)
        assert struct.unpack_from(">I", body, 0)[0] == 0, "MKDIR dir1/sub"
        body = rpc_call(srv.nfs_port, PROG_NFS, 3, 8,
                        pop_(dir1_fh) + pstr(b"file2") + p32(0) + sattr)
        assert struct.unpack_from(">I", body, 0)[0] == 0, "CREATE dir1/file2"
        body = rpc_call(srv.nfs_port, PROG_NFS, 3, 17,
                        pop_(dir1_fh) + p64(0) + b"\0" * 8 + p32(16384) + p32(1048576))
        st, ents, eof = decode_readdir(body, True)
        assert st == 0 and eof, "READDIRPLUS dir1"
        assert [e[1] for e in ents] == [b"file2", b"sub"], "READDIRPLUS dir1 names %r" % (
            [e[1] for e in ents],)
        # RENAME then REMOVE
        body = rpc_call(srv.nfs_port, PROG_NFS, 3, 14,
                        pop_(fh) + pstr(name) + pop_(fh) + pstr(b"renamed.bin"))
        assert struct.unpack_from(">I", body, 0)[0] == 0, "RENAME"
        body = rpc_call(srv.nfs_port, PROG_NFS, 3, 12, pop_(fh) + pstr(b"renamed.bin"))
        assert struct.unpack_from(">I", body, 0)[0] == 0, "REMOVE"
        body = rpc_call(srv.nfs_port, PROG_NFS, 3, 12,
                        pop_(dir1_fh) + pstr(b"file2"))
        assert struct.unpack_from(">I", body, 0)[0] == 0, "REMOVE dir1/file2"
        body = rpc_call(srv.nfs_port, PROG_NFS, 3, 13, pop_(dir1_fh) + pstr(b"sub"))
        assert struct.unpack_from(">I", body, 0)[0] == 0, "RMDIR dir1/sub"
        body = rpc_call(srv.nfs_port, PROG_NFS, 3, 13, pop_(fh) + pstr(b"dir1"))
        assert struct.unpack_from(">I", body, 0)[0] == 0, "RMDIR dir1"
        body = rpc_call(srv.nfs_port, PROG_NFS, 3, 18, pop_(fh))
        assert struct.unpack_from(">I", body, 0)[0] == 0, "FSSTAT"
        assert store.used_bytes == 0, "VRAM chunks leaked: %d" % store.used_bytes
        return {"ok": True, "store": store.info, "bytes_verified": len(expect)}
    finally:
        srv.close()


def probe():
    cl = OpenCL()
    # 仅上报独显（核显/统一内存 GPU 使用主机内存，不纳入显存卷）
    devs = discrete_devices(cl.gpu_devices())
    out = []
    for d in devs:
        out.append({"platform": d["platform"], "device": d["name"],
                    "global_mib": d["global"] >> 20, "max_alloc_mib": d["max_alloc"] >> 20,
                    "usable_mib": int(d["global"] * VRAM_USABLE_RATIO) >> 20,
                    "integrated": False})
    return out


def bench(store, mib=64):
    buf = bytes((i * 131 + 17) & 0xFF for i in range(1 << 20))
    nchunks = max(1, (mib << 20) // store.chunk_bytes)
    idx = []
    t0 = time.time()
    for _ in range(nchunks):
        i = store.alloc()
        store.write(i, 0, buf[:store.chunk_bytes])
        idx.append(i)
    t1 = time.time()
    ok = True
    for i in idx:
        if store.read(i, 0, store.chunk_bytes) != buf[:store.chunk_bytes]:
            ok = False
    t2 = time.time()
    total = nchunks * store.chunk_bytes
    for i in idx:
        store.free(i)
    return {"ok": ok, "chunk_kib": store.chunk_bytes >> 10, "size_mib": total / 1048576.0,
            "write_gbps": round(total / 1e9 / max(1e-9, t1 - t0), 2),
            "read_gbps": round(total / 1e9 / max(1e-9, t2 - t1), 2)}



def write_json_atomic(path, obj):
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


def _stats_day(now):
    return time.strftime("%Y-%m-%d", time.localtime(now))


def daily_update(daily, now, rb, wb):
    """维护显存卷当日读写累计（按本地自然日；跨日归零，同日重启由旧 stats 续接）。

    daily = {"day","read","write","last_r","last_w"}；返回新 dict，不修改实参。
    兼容旧 stats（无 today_* 字段）：首次调用以当前累计作为当日起点。
    """
    rb, wb = int(rb), int(wb)
    day = _stats_day(now)
    if not isinstance(daily, dict) or not daily.get("day"):
        return {"day": day, "read": rb, "write": wb, "last_r": rb, "last_w": wb}
    if daily.get("day") != day:
        return {"day": day, "read": 0, "write": 0, "last_r": rb, "last_w": wb}
    try:
        lr = int(daily.get("last_r") or 0)
        lw = int(daily.get("last_w") or 0)
        base_r = int(daily.get("read") or 0)
        base_w = int(daily.get("write") or 0)
    except (TypeError, ValueError):
        return {"day": day, "read": rb, "write": wb, "last_r": rb, "last_w": wb}
    dr = rb - lr if rb >= lr else rb
    dw = wb - lw if wb >= lw else wb
    return {"day": day, "read": base_r + max(0, dr), "write": base_w + max(0, dw),
            "last_r": rb, "last_w": wb}


def stats_snapshot(store, vfs, srv, started, prev, daily=None):
    """生成服务统计快照；prev = [last_ts, last_read_bytes, last_write_bytes]（用于实时速率）；
    daily 为 daily_update() 状态（可选，用于当日累计；未传时以当前累计初始化）。
    额外字段：day / today_read_bytes / today_write_bytes / data_mib（文件有效数据，区别于块分配）。"""
    now = time.time()
    c = vfs.counters
    rb, wb = c["read_bytes"], c["write_bytes"]
    dt = max(1e-6, now - prev[0])
    read_bps = max(0.0, (rb - prev[1]) / dt)
    write_bps = max(0.0, (wb - prev[2]) / dt)
    prev[0], prev[1], prev[2] = now, rb, wb
    nd = daily_update(daily, now, rb, wb)
    # 与 NFS 处理共用 vfs.lock：在锁内取节点快照，锁外再求和，
    # 避免遍历 vfs.nodes 时被并发 create/remove 改变大小而 RuntimeError 崩服务
    lk = getattr(vfs, "lock", None)
    try:
        if lk is not None:
            lk.acquire()
        try:
            nodes = list(vfs.nodes.values())
        finally:
            if lk is not None:
                lk.release()
    except (AttributeError, TypeError, ValueError):
        nodes = []
    files = len(nodes)
    try:
        data_bytes = sum(max(0, int(getattr(n, "size", 0) or 0))
                         for n in nodes if getattr(n, "kind", "") == "file")
    except (AttributeError, TypeError, ValueError):
        data_bytes = 0
    info = store.info
    return {
        "pid": os.getpid(), "kind": store.kind,
        "device": info.get("device", "host-memory"),
        "gpu_global_mib": info.get("gpu_global_mib", 0),
        "chunk_kib": store.chunk_bytes >> 10,
        "quota_mib": round(store.max_bytes / 1048576.0, 2),
        "hard_limit_mib": round(getattr(store, "hard_limit", store.max_bytes) / 1048576.0, 2),
        "used_mib": round(store.used_bytes / 1048576.0, 3),
        "allocated_mib": round(len(store._bufs) * store.chunk_bytes / 1048576.0, 3),
        "allocated_chunks": len(store._bufs),
        "reads": c["reads"], "writes": c["writes"],
        "read_bytes": rb, "write_bytes": wb,
        "read_bps": read_bps, "write_bps": write_bps,
        "day": nd["day"],
        "today_read_bytes": nd["read"], "today_write_bytes": nd["write"],
        "data_bytes": data_bytes, "data_mib": round(data_bytes / 1048576.0, 3),
        "files": files,
        "uptime_s": round(now - started, 1),
        "updated": now,
        "ports": {"nfs": srv.nfs_port, "mount": srv.mount_port},
    }


def read_quota_mib(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return int(float(f.read().strip()))
    except (OSError, ValueError):
        return None


def _seed_daily(stats_file, started):
    """同日重启恢复当日累计：旧 stats 的 today_* 作为基数，新进程累计从 0 继续增量。"""
    if not stats_file:
        return None
    try:
        with open(stats_file, "r", encoding="utf-8") as f:
            old = json.load(f)
    except (OSError, ValueError):
        return None
    day = _stats_day(started)
    if not isinstance(old, dict) or old.get("day") != day:
        return None
    try:
        return {"day": day, "read": int(old.get("today_read_bytes") or 0),
                "write": int(old.get("today_write_bytes") or 0), "last_r": 0, "last_w": 0}
    except (TypeError, ValueError):
        return None


def run_serve(store, vfs, handler, srv, quota_file=None, stats_file=None):
    """服务主循环：每 0.5s 应用动态配额、每 1s 写统计文件；退出时关闭服务并释放全部显存块。"""
    started = time.time()
    prev = [started, 0, 0]
    daily = _seed_daily(stats_file, started)
    last_stats = 0.0
    last_quota = store.max_bytes
    stop = [False]

    def _stop(*_):
        stop[0] = True

    old_term = signal.signal(signal.SIGTERM, _stop)
    old_int = signal.signal(signal.SIGINT, _stop)
    try:
        while not stop[0]:
            now = time.time()
            if quota_file:
                mib = read_quota_mib(quota_file)
                if mib is not None and mib > 0:
                    actual = store.set_quota(mib << 20)
                    if actual != last_quota:
                        last_quota = actual
                        sys.stderr.write("[vramfs] quota -> %.1f MiB\n" % (actual / 1048576.0))
                        sys.stderr.flush()
            if stats_file and now - last_stats >= 2.0:
                last_stats = now
                try:
                    snap = stats_snapshot(store, vfs, srv, started, prev, daily=daily)
                    write_json_atomic(stats_file, snap)
                    daily = {"day": snap["day"], "read": snap["today_read_bytes"],
                             "write": snap["today_write_bytes"],
                             "last_r": snap["read_bytes"], "last_w": snap["write_bytes"]}
                except OSError:
                    pass
            time.sleep(0.25)
    finally:
        signal.signal(signal.SIGTERM, old_term)
        signal.signal(signal.SIGINT, old_int)
        try:
            srv.close()
        finally:
            store.close()


def make_store(kind, size_mib):
    if kind == "host":
        return HostStore(max_bytes=size_mib << 20)
    return VramStore(max_bytes=size_mib << 20)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--bench", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--serve", action="store_true")
    ap.add_argument("--store", choices=("vram", "host"), default="vram")
    ap.add_argument("--size-mib", type=int, default=DEFAULT_MAX_MIB)
    ap.add_argument("--bench-mib", type=int, default=64)
    ap.add_argument("--port", type=int, default=30490)
    ap.add_argument("--mount-port", type=int, default=30491)
    ap.add_argument("--quota-file", default="")
    ap.add_argument("--stats-file", default="")
    ap.add_argument("--verbose", action="store_true")
    a = ap.parse_args()
    if a.probe:
        import json
        print(json.dumps(probe(), ensure_ascii=False, indent=2))
        return 0
    if a.selftest:
        import json
        store = make_store(a.store, a.size_mib)
        try:
            res = selftest(store)
            if store.kind == "vram":
                res["bench"] = bench(store, min(a.bench_mib, max(1, a.size_mib // 2)))
        finally:
            store.close()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if a.bench:
        import json
        store = make_store(a.store, max(a.size_mib, a.bench_mib + 8))
        try:
            res = bench(store, a.bench_mib)
            res["info"] = store.info
        finally:
            store.close()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if a.serve:
        store = make_store(a.store, a.size_mib)
        vfs = Vfs(store)
        handler = NfsHandler(vfs)
        srv = TcpRpcServer(handler, a.port, a.mount_port, verbose=a.verbose)
        if a.quota_file:
            mib = read_quota_mib(a.quota_file)
            if mib and mib > 0:
                store.set_quota(mib << 20)
        sys.stderr.write("[vramfs] serving %s nfs=%d mount=%d info=%s hard_limit_mib=%.1f\n"
                         % (store.kind, srv.nfs_port, srv.mount_port, store.info,
                            getattr(store, "hard_limit", store.max_bytes) / 1048576.0))
        sys.stderr.flush()
        try:
            run_serve(store, vfs, handler, srv, quota_file=a.quota_file, stats_file=a.stats_file)
        except OSError as e:
            sys.stderr.write("[vramfs] serve error: %r\n" % (e,))
            return 1
        return 0
    ap.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
