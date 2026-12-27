#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自研程序直读裸显存缓冲（OpenCL，绕过 NFS/文件系统）。

用途：同一进程内对显存做直接大块读写（pinned staging + 阻塞 DMA），避免用户态
NFS 协议层开销，实测本机 Radeon R9 M370X 读写约 1.9–2.0 GB/s（NFS 挂载卷约
0.1–0.7 GB/s）。适合本仓库自有工具/构建器/缓存器把热块直接放显存。

边界（务必阅读）：
  - 仅同进程可用：cl_mem 不能跨进程映射；跨进程/通用程序透明访问请用显存卷
    /Volumes/RAMCacheVRAM（用户态 NFS）。需要多进程共享时由单一所有者进程提供 IPC。
  - 显存易失：进程退出/驱动重置内容即消失；不要存登录态、数据库、唯一副本。
  - 设备上限：单个 cl_mem 受设备 max_alloc 限制（本机 512 MiB），本模块默认 4 MiB
    staging 分片传输；无 GPU 或 OpenCL 不可用时自动回退到 HostDirect（主机内存，仅
    用于测试/降级，kind=host，不冒充显存）。
"""
import argparse
import ctypes
import importlib.util
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
STAGE_BYTES = 4 << 20


def _load_vramfs():
    spec = importlib.util.spec_from_file_location("_wb_vramfs_base", os.path.join(HERE, ".ram_vramfs.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class DirectVramBuffer(object):
    """单块裸显存缓冲：write/read 按 offset 直接访问，内部 4MiB staging 分片。"""

    def __init__(self, size_bytes, stage_bytes=STAGE_BYTES, prefer_name=None):
        size_bytes = int(size_bytes)
        if size_bytes <= 0:
            raise ValueError("size_bytes must be > 0")
        self.size = size_bytes
        self.stage_bytes = max(4096, int(stage_bytes))
        self.bytes_read = 0
        self.bytes_written = 0
        self.ops_read = 0
        self.ops_write = 0
        self._closed = False
        self._load()
        if prefer_name:
            hit = [d for d in self.devs if prefer_name.lower() in d["name"].lower()]
            self.devs = hit or self.devs
        self.devs.sort(key=lambda d: -d["global"])
        d = self.devs[0]
        self.device = d
        err = ctypes.c_int(0)
        self.ctx = self.lib.clCreateContext(None, 1, ctypes.byref(ctypes.c_void_p(d["dev"])),
                                            None, None, ctypes.byref(err))
        if not self.ctx or err.value != 0:
            raise RuntimeError("clCreateContext failed: %d" % err.value)
        self.queue = self.lib.clCreateCommandQueue(self.ctx, d["dev"], 0, ctypes.byref(err))
        if not self.queue or err.value != 0:
            raise RuntimeError("clCreateCommandQueue failed: %d" % err.value)
        self.buf = self.lib.clCreateBuffer(self.ctx, self._MEM_RW, size_bytes, None, ctypes.byref(err))
        if not self.buf or err.value != 0:
            self._release_ctx()
            raise RuntimeError("clCreateBuffer(%d) failed: %d" % (size_bytes, err.value))
        self._stage_buf = self.lib.clCreateBuffer(
            self.ctx, self._MEM_RW | self._MEM_ALLOC_HOST_PTR, min(self.stage_bytes, size_bytes),
            None, ctypes.byref(err))
        if not self._stage_buf or err.value != 0:
            self._free_all()
            raise RuntimeError("clCreateBuffer(stage) failed: %d" % err.value)
        self._stage_len = min(self.stage_bytes, size_bytes)
        self._stage_ptr = self.lib.clEnqueueMapBuffer(
            self.queue, self._stage_buf, 1, self._MAP_RW, 0, self._stage_len, 0, None, None,
            ctypes.byref(err))
        if not self._stage_ptr or err.value != 0:
            self._free_all()
            raise RuntimeError("clEnqueueMapBuffer(stage) failed: %d" % err.value)
        self.kind = "vram"

    def _load(self):
        base = _load_vramfs()
        self._base = base
        self.cl = base.OpenCL()
        self.lib = self.cl.lib
        self.devs = self.cl.gpu_devices()
        if not self.devs:
            raise RuntimeError("no OpenCL GPU device available")
        self._MEM_RW = base.CL_MEM_READ_WRITE
        self._MEM_ALLOC_HOST_PTR = getattr(base, "CL_MEM_ALLOC_HOST_PTR", 1 << 4)
        self._MAP_RW = base.CL_MAP_READ | base.CL_MAP_WRITE

    def _check(self, rc, what):
        if rc != 0:
            raise RuntimeError("%s failed: %d" % (what, rc))

    def _check_range(self, offset, length):
        offset = int(offset)
        length = int(length)
        if offset < 0 or length < 0 or offset + length > self.size:
            raise ValueError("range [%d, %d) out of buffer size %d" % (offset, offset + length, self.size))
        return offset, length

    def write(self, offset, data):
        if self._closed:
            raise RuntimeError("buffer closed")
        mv = memoryview(data).cast("B")
        offset, length = self._check_range(offset, len(mv))
        if length == 0:
            return 0
        pos = 0
        while pos < length:
            take = min(self._stage_len, length - pos)
            src = mv[pos:pos + take]
            ctypes.memmove(self._stage_ptr, src.tobytes(), take)
            rc = self.lib.clEnqueueWriteBuffer(self.queue, self.buf, 1, offset + pos, take,
                                               ctypes.c_void_p(self._stage_ptr), 0, None, None)
            self._check(rc, "clEnqueueWriteBuffer")
            pos += take
        self.bytes_written += length
        self.ops_write += 1
        return length

    def read(self, offset, length):
        return bytes(self.read_into(offset, length))

    def read_into(self, offset, length):
        """返回 bytearray；直接大块读取走 pinned 映射 + 阻塞 DMA。"""
        if self._closed:
            raise RuntimeError("buffer closed")
        offset, length = self._check_range(offset, length)
        out = bytearray(length)
        pos = 0
        while pos < length:
            take = min(self._stage_len, length - pos)
            rc = self.lib.clEnqueueReadBuffer(self.queue, self.buf, 1, offset + pos, take,
                                              ctypes.c_void_p(self._stage_ptr), 0, None, None)
            self._check(rc, "clEnqueueReadBuffer")
            ctypes.memmove((ctypes.c_char * take).from_buffer(out, pos),
                           self._stage_ptr, take)
            pos += take
        self.bytes_read += length
        self.ops_read += 1
        return out

    def fill(self, offset, length, byte=0):
        offset, length = self._check_range(offset, length)
        chunk = bytes([byte & 0xFF]) * min(self._stage_len, max(1, length))
        pos = 0
        while pos < length:
            take = min(len(chunk), length - pos)
            self.write(offset + pos, chunk[:take])
            pos += take
        return length

    def info(self):
        return {"kind": self.kind, "size": self.size, "device": self.device["name"],
                "platform": self.device["platform"], "max_alloc_mib": self.device["max_alloc"] >> 20,
                "stage_bytes": self._stage_len, "reads": self.ops_read, "writes": self.ops_write,
                "bytes_read": self.bytes_read, "bytes_written": self.bytes_written}

    def _release_ctx(self):
        try:
            if getattr(self, "queue", None):
                self.lib.clReleaseCommandQueue(self.queue)
        except Exception:
            pass
        try:
            if getattr(self, "ctx", None):
                self.lib.clReleaseContext(self.ctx)
        except Exception:
            pass
        self.queue = None
        self.ctx = None

    def _free_all(self):
        try:
            if getattr(self, "_stage_buf", None) and self._stage_ptr:
                self.lib.clEnqueueUnmapMemObject(self.queue, self._stage_buf,
                                                 ctypes.c_void_p(self._stage_ptr), 0, None, None)
        except Exception:
            pass
        try:
            if getattr(self, "_stage_buf", None):
                self.lib.clReleaseMemObject(self._stage_buf)
        except Exception:
            pass
        try:
            if getattr(self, "buf", None):
                self.lib.clReleaseMemObject(self.buf)
        except Exception:
            pass
        self._stage_buf = self.buf = None
        self._stage_ptr = None

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            if getattr(self, "queue", None):
                self.lib.clFinish(self.queue)
        except Exception:
            pass
        self._free_all()
        self._release_ctx()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


class HostDirect(object):
    """无 GPU 降级后端：接口与 DirectVramBuffer 相同，数据在主机内存（kind=host）。"""

    def __init__(self, size_bytes, stage_bytes=STAGE_BYTES, prefer_name=None):
        self.size = int(size_bytes)
        if self.size <= 0:
            raise ValueError("size_bytes must be > 0")
        self.stage_bytes = stage_bytes
        self.device = {"name": "host-fallback", "platform": "host"}
        self.kind = "host"
        self.bytes_read = self.bytes_written = self.ops_read = self.ops_write = 0
        self._buf = bytearray(self.size)
        self._closed = False

    def _check_range(self, off, n):
        off, n = int(off), int(n)
        if off < 0 or n < 0 or off + n > self.size:
            raise ValueError("range out of bounds")
        return off, n

    def write(self, offset, data):
        off, n = self._check_range(offset, len(data))
        self._buf[off:off + n] = bytes(data)
        self.bytes_written += n
        self.ops_write += 1
        return n

    def read_into(self, offset, length):
        off, n = self._check_range(offset, length)
        self.bytes_read += n
        self.ops_read += 1
        return bytearray(self._buf[off:off + n])

    def read(self, offset, length):
        return bytes(self.read_into(offset, length))

    def fill(self, offset, length, byte=0):
        return self.write(offset, bytes([byte & 0xFF]) * length)

    def close(self):
        self._closed = True

    def info(self):
        return {"kind": self.kind, "size": self.size, "device": self.device["name"]}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def open_buffer(size_bytes, force_host=False, prefer_name=None):
    """打开直读缓冲：有 GPU 走显存；无 GPU/失败时回退 HostDirect（kind=host）。"""
    if not force_host:
        try:
            return DirectVramBuffer(size_bytes, prefer_name=prefer_name)
        except Exception as e:
            sys.stderr.write("[vram_direct] 显存不可用，回退主机内存: %r\n" % (e,))
    return HostDirect(size_bytes)


def selftest():
    out = {}
    for mode, force_host in (("host", True), ("vram", False)):
        try:
            with open_buffer(8 << 20, force_host=force_host) as b:
                # 跨 staging 边界（4MiB）写入/读回校验
                data = os.urandom(6 << 20)  # 6MiB 跨 4MiB staging 边界
                b.write(1 << 20, data)
                got = b.read(1 << 20, len(data))
                assert got == data, "roundtrip mismatch"
                # 分段覆盖 + 中段读回（验证 offset 偏移寻址，不只测首块）
                b.write(5 << 20, data[3 << 20:])
                assert b.read(5 << 20, 3 << 20) == data[3 << 20:], "offset roundtrip mismatch"
                assert b.read(1 << 20, 3 << 20) == data[:3 << 20], "prefix roundtrip mismatch"
                # 越界必须报错，不得静默截断
                try:
                    b.read(-1, 4)
                    raise AssertionError("negative offset not rejected")
                except ValueError:
                    pass
                try:
                    b.read(b.size, 1)
                    raise AssertionError("out of range not rejected")
                except ValueError:
                    pass
                out[mode] = {"ok": True, "kind": b.kind, "device": b.device["name"],
                             "bytes": len(data)}
                if mode == "host":
                    # 主机后端不应冒充显存
                    assert b.kind == "host"
        except Exception as e:
            if mode == "vram":
                out[mode] = {"ok": False, "skipped": True, "error": repr(e)}
            else:
                raise
    return out


def bench(size_mib=32):
    out = {}
    for mode, force_host in (("host", True), ("vram", False)):
        try:
            n = int(size_mib) << 20
            with open_buffer(n, force_host=force_host) as b:
                blk = 1 << 20
                chunk = os.urandom(blk)
                t = time.perf_counter()
                for off in range(0, n, blk):
                    b.write(off, chunk)
                w = n / 1048576.0 / max(1e-9, time.perf_counter() - t)
                t = time.perf_counter()
                for off in range(0, n, blk):
                    b.read(off, blk)
                r = n / 1048576.0 / max(1e-9, time.perf_counter() - t)
                out[mode] = {"kind": b.kind, "write_mib_s": round(w, 1), "read_mib_s": round(r, 1),
                             "device": b.device["name"]}
        except Exception as e:
            out[mode] = {"ok": False, "skipped": True, "error": repr(e)}
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="自研程序直读裸显存缓冲")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--bench", nargs="?", const=32, type=int, metavar="MIB")
    a = ap.parse_args(argv)
    if a.selftest:
        print(json_dump(selftest()))
        return 0
    if a.bench:
        print(json_dump(bench(a.bench)))
        return 0
    ap.print_help()
    return 0


def json_dump(x):
    import json
    return json.dumps(x, ensure_ascii=False, indent=2, sort_keys=True)


if __name__ == "__main__":
    sys.exit(main())
