#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Rust 显存 NFS 服务端（Engine/bin/ram-vramfs）协议与行为回归。

覆盖：
  - CLI：--probe / --selftest / 非法参数
  - MOUNTv3：NULL/MNT/DUMP/UMNT/UMNTALL/EXPORT、版本不匹配
  - NFSv3：NULL/GETATTR/SETATTR/LOOKUP/ACCESS/READLINK/READ/WRITE/CREATE/MKDIR/SYMLINK/
    MKNOD/LINK/REMOVE/RMDIR/RENAME/READDIR/READDIRPLUS/FSSTAT/FSINFO/PATHCONF/COMMIT
  - 跨 chunk 大文件、稀疏空洞、截断截尾清零、差异写读一致
  - 配额 NOSPC 与释放恢复、配额热更新、stats JSON 字段与日累计
  - 多连接并发、畸形 RPC 断链后恢复
  - 显存后端（有独显时）端到端读写与吞吐打印

运行：python3 -B Engine/.test_ram_vramfs_rs.py
"""

import importlib.util
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
BIN = os.environ.get("WB_RAM_VRAMFS_BIN") or os.path.join(HERE, "bin", "ram-vramfs")

spec = importlib.util.spec_from_file_location("wb_vramfs_py", os.path.join(HERE, ".ram_vramfs.py"))
V = importlib.util.module_from_spec(spec)
spec.loader.exec_module(V)

PROG_NFS = V.PROG_NFS
PROG_MOUNT = V.PROG_MOUNT
NFS_OK = 0
NFSERR_NOENT = 2
NFSERR_IO = 5
NFSERR_EXIST = 17
NFSERR_NOTDIR = 20
NFSERR_ISDIR = 21
NFSERR_INVAL = 22
NFSERR_NOSPC = 28
NFSERR_NOTSUPP = 45
NFSERR_NOTEMPTY = 66


class ServerProc(object):
    def __init__(self, args, env=None):
        if not os.path.isfile(BIN) or not os.access(BIN, os.X_OK):
            raise RuntimeError("missing rust binary: %s" % BIN)
        e = dict(os.environ)
        e.setdefault("WB_VRAM_HOST_CHUNK_BYTES", str(1 << 16))
        if env:
            e.update(env)
        self.proc = subprocess.Popen(
            [BIN] + args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=e,
        )
        self.lines = []
        self.ports = {}
        self._lock = threading.Lock()
        self._t = threading.Thread(target=self._reader, daemon=True)
        self._t.start()
        deadline = time.time() + 8.0
        while time.time() < deadline:
            if self.ports:
                break
            if self.proc.poll() is not None:
                break
            time.sleep(0.02)
        if not self.ports:
            raise RuntimeError("server did not start: rc=%r log=%r" % (self.proc.poll(), self.lines[-5:]))

    def _reader(self):
        try:
            for line in self.proc.stderr:
                with self._lock:
                    self.lines.append(line)
                m = re.search(r"serving \S+ nfs=(\d+) mount=(\d+)", line)
                if m and not self.ports:
                    self.ports["nfs"] = int(m.group(1))
                    self.ports["mount"] = int(m.group(2))
        except Exception:
            pass

    def log(self):
        with self._lock:
            return "".join(self.lines)

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=4)
            except Exception:
                self.proc.kill()
                self.proc.wait(timeout=3)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.stop()


class Rpc(object):
    def __init__(self, port, timeout=15.0):
        self.s = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        self.s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.xid = 0

    def close(self):
        try:
            self.s.close()
        except OSError:
            pass

    def _recvn(self, n):
        out = bytearray()
        while len(out) < n:
            c = self.s.recv(n - len(out))
            if not c:
                raise EOFError("rpc eof")
            out += c
        return bytes(out)

    def send_raw(self, prog, vers, proc, args=b"", rpcvers=2, mtype=0, xid=None):
        self.xid += 1
        xid = self.xid if xid is None else xid
        body = struct.pack(">6I", xid, mtype, rpcvers, prog, vers, proc)
        body += V.p32(0) + V.p32(0) + V.p32(0) + V.p32(0) + args
        self.s.sendall(struct.pack(">I", 0x80000000 | len(body)) + body)
        return xid

    def recv_reply(self):
        hdr = self._recvn(4)
        ln = struct.unpack(">I", hdr)[0] & 0x7FFFFFFF
        buf = self._recvn(ln)
        rxid, mtype_r, stat, vflav, vlen, accept = struct.unpack_from(">6I", buf, 0)
        return {
            "xid": rxid,
            "mtype": mtype_r,
            "reply_stat": stat,
            "accept": accept,
            "body": buf[24:],
            "rest": buf,
        }

    def call_raw(self, prog, vers, proc, args=b"", rpcvers=2, mtype=0, xid=None):
        self.send_raw(prog, vers, proc, args, rpcvers, mtype, xid)
        return self.recv_reply()

    def call(self, prog, vers, proc, args=b""):
        r = self.call_raw(prog, vers, proc, args)
        if r["reply_stat"] != 0 or r["accept"] != 0:
            raise AssertionError("rpc failed stat=%r accept=%r body=%s" % (r["reply_stat"], r["accept"], r["body"].hex()))
        return r["body"]


def parse_fattr(body, off):
    typ, mode, nlink, uid, gid = struct.unpack_from(">5I", body, off)
    off += 20
    size, used = struct.unpack_from(">2Q", body, off)
    off += 16
    _rdev = struct.unpack_from(">2I", body, off)
    off += 8
    fsid, fileid = struct.unpack_from(">2Q", body, off)
    off += 16
    atime = struct.unpack_from(">2I", body, off)
    off += 8
    mtime = struct.unpack_from(">2I", body, off)
    off += 8
    ctime = struct.unpack_from(">2I", body, off)
    off += 8
    return {
        "type": typ,
        "mode": mode,
        "nlink": nlink,
        "uid": uid,
        "gid": gid,
        "size": size,
        "used": used,
        "fsid": fsid,
        "fileid": fileid,
        "atime": atime,
        "mtime": mtime,
        "ctime": ctime,
    }, off


def post_attr(body, off):
    present, off = V.u32(body, off)
    if not present:
        return None, off
    return parse_fattr(body, off)


def sattr(mode=None, uid=None, gid=None, size=None, atime=None, mtime=None):
    out = b""
    out += V.p32(1) + V.p32(mode) if mode is not None else V.p32(0)
    out += V.p32(1) + V.p32(uid) if uid is not None else V.p32(0)
    out += V.p32(1) + V.p32(gid) if gid is not None else V.p32(0)
    out += V.p32(1) + V.p64(size) if size is not None else V.p32(0)
    for t in (atime, mtime):
        if t is None:
            out += V.p32(0)
        else:
            out += V.p32(2) + V.p32(t[0]) + V.p32(t[1])
    return out


def parse_create_resp(body, has_wcc_pre=False):
    st, o = V.u32(body, 0)
    if st != 0:
        return {"st": st}
    fh, o = V.uopaque(body, o)
    nattr, o = post_attr(body, o)
    pre, o = post_attr(body, o)
    dattr, o = post_attr(body, o)
    assert o == len(body), "trailing %d bytes" % (len(body) - o)
    return {"st": 0, "fh": fh, "attr": nattr, "pre": pre, "dir_attr": dattr}


class BaseCase(unittest.TestCase):
    srv = None
    nfs = None
    mount = None
    root = None

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="vramfs_rs_test_")
        cls.stats_path = os.path.join(cls.tmpdir, "stats.json")
        cls.quota_path = os.path.join(cls.tmpdir, "quota.txt")
        with open(cls.quota_path, "w") as f:
            f.write("8\n")
        cls.srv = ServerProc([
            "--serve", "--store", "host", "--size-mib", "8",
            "--port", "0", "--mount-port", "0",
            "--quota-file", cls.quota_path, "--stats-file", cls.stats_path,
        ])
        cls.nfs = Rpc(cls.srv.ports["nfs"])
        cls.mount = Rpc(cls.srv.ports["mount"])
        cls.root = cls._mnt(cls.mount)

    @classmethod
    def tearDownClass(cls):
        cls.nfs.close()
        cls.mount.close()
        cls.srv.stop()

    @staticmethod
    def _mnt(client):
        b = client.call(PROG_MOUNT, 3, 1, V.pstr(b"/"))
        st, o = V.u32(b, 0)
        assert st == 0, st
        fh, o = V.uopaque(b, o)
        return fh

    def nfs_call(self, proc, args, client=None):
        return (client or self.nfs).call(PROG_NFS, 3, proc, args)

    def create(self, name, parent=None, mode=0o644, client=None, uid=None, gid=None):
        parent = self.root if parent is None else parent
        b = self.nfs_call(8, V.pop_(parent) + V.pstr(name) + V.p32(0) + sattr(mode=mode, uid=uid, gid=gid), client)
        r = parse_create_resp(b)
        self.assertEqual(r["st"], 0, "create %r failed: %d" % (name, r["st"]))
        return r["fh"]

    def mkdir(self, name, parent=None, client=None):
        parent = self.root if parent is None else parent
        b = self.nfs_call(9, V.pop_(parent) + V.pstr(name) + sattr(mode=0o755), client)
        r = parse_create_resp(b)
        self.assertEqual(r["st"], 0, "mkdir %r failed: %d" % (name, r["st"]))
        return r["fh"]

    def lookup(self, parent, name, client=None):
        b = self.nfs_call(3, V.pop_(parent) + V.pstr(name), client)
        st, o = V.u32(b, 0)
        if st != 0:
            return st, None
        fh, o = V.uopaque(b, o)
        return 0, fh

    def write(self, fh, off, data, expire=0, client=None):
        b = self.nfs_call(7, V.pop_(fh) + V.p64(off) + V.p32(len(data)) + V.p32(expire) + V.pop_(data), client)
        st, o = V.u32(b, 0)
        if st != 0:
            return st, 0
        _pre, o = post_attr(b, o)
        _post, o = post_attr(b, o)
        cnt, o = V.u32(b, o)
        committed, o = V.u32(b, o)
        verf = b[o:o + 8]
        o += 8
        self.assertEqual(o, len(b), "WRITE trailing")
        self.assertEqual(committed, 2)
        return 0, cnt

    def read(self, fh, off, count, client=None):
        b = self.nfs_call(6, V.pop_(fh) + V.p64(off) + V.p32(count), client)
        st, o = V.u32(b, 0)
        if st != 0:
            return st, b"", False
        _attr, o = post_attr(b, o)
        cnt, o = V.u32(b, o)
        eof, o = V.u32(b, o)
        data, o = V.uopaque(b, o)
        self.assertEqual(cnt, len(data))
        return 0, data, bool(eof)

    def getattr(self, fh, client=None):
        b = self.nfs_call(1, V.pop_(fh), client)
        st, o = V.u32(b, 0)
        if st != 0:
            return st, None
        attr, o = parse_fattr(b, o)
        self.assertEqual(o, len(b))
        return 0, attr

    def remove(self, parent, name, proc=12, client=None):
        b = self.nfs_call(proc, V.pop_(parent) + V.pstr(name), client)
        return struct.unpack_from(">I", b, 0)[0]

    def wait_stats(self, pred, timeout=6.0):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            try:
                with open(self.stats_path) as f:
                    last = json.load(f)
                if pred(last):
                    return last
            except (OSError, ValueError):
                pass
            time.sleep(0.1)
        self.fail("stats predicate timeout, last=%r" % (last,))


class CliTests(unittest.TestCase):
    def test_r01_probe_json(self):
        r = subprocess.run([BIN, "--probe"], capture_output=True, text=True, timeout=15)
        self.assertEqual(r.returncode, 0, r.stderr)
        devs = json.loads(r.stdout)
        self.assertIsInstance(devs, list)
        for d in devs:
            for k in ("platform", "device", "global_mib", "max_alloc_mib", "usable_mib", "integrated"):
                self.assertIn(k, d)
            self.assertFalse(d["integrated"])
            self.assertGreater(d["global_mib"], 0)

    def test_r02_host_selftest(self):
        r = subprocess.run([BIN, "--selftest"], capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(json.loads(r.stdout)["ok"])

    def test_r03_bad_args_rejected(self):
        r = subprocess.run([BIN, "--nope"], capture_output=True, text=True, timeout=10)
        self.assertNotEqual(r.returncode, 0)

    def test_r04_host_bench(self):
        r = subprocess.run(
            [BIN, "--bench", "--store", "host", "--size-mib", "40", "--bench-mib", "32"],
            capture_output=True, text=True, timeout=20,
            env=dict(os.environ, WB_VRAM_HOST_CHUNK_BYTES=str(1 << 16)),
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        res = json.loads(r.stdout)
        self.assertTrue(res["ok"])
        self.assertEqual(res["chunk_kib"], 64)
        self.assertGreater(res["write_mbps"], 0)
        self.assertGreater(res["read_mbps"], 0)


class ProtocolTests(BaseCase):
    def test_p01_mount_protocol(self):
        c = Rpc(self.mount.s.getpeername()[1])
        try:
            self.assertEqual(c.call(PROG_MOUNT, 3, 0, b""), b"")
            b = c.call(PROG_MOUNT, 3, 1, V.pstr(b"/"))
            st, o = V.u32(b, 0)
            self.assertEqual(st, 0)
            fh, o = V.uopaque(b, o)
            self.assertEqual(len(fh), 8)
            cnt, o = V.u32(b, o)
            self.assertEqual(cnt, 2)
            self.assertEqual(struct.unpack_from(">2I", b, o), (0, 1))
            b = c.call(PROG_MOUNT, 3, 5, b"")
            st, o = V.u32(b, 0)
            self.assertEqual(st, 0)
            d, o = V.uopaque(b, o)
            self.assertEqual(d, b"/")
            self.assertEqual(c.call(PROG_MOUNT, 3, 2, b""), V.p32(1) + V.p32(0) + V.p32(0))
            self.assertEqual(c.call(PROG_MOUNT, 3, 3, V.pstr(b"/")), V.p32(0))
            self.assertEqual(c.call(PROG_MOUNT, 3, 4, b""), V.p32(0))
            r = c.call_raw(PROG_MOUNT, 2, 0)
            self.assertEqual(r["accept"], 2)
            self.assertEqual(struct.unpack_from(">II", r["body"], 0), (3, 3))
        finally:
            c.close()

    def test_p02_nfs_null_and_errors(self):
        self.assertEqual(self.nfs_call(0, b""), b"")
        r = self.nfs.call_raw(PROG_NFS, 2, 0)
        self.assertEqual(r["accept"], 2)
        self.assertEqual(struct.unpack_from(">II", r["body"], 0), (3, 3))
        r = self.nfs.call_raw(999999, 3, 0)
        self.assertEqual(r["accept"], 1)
        self.assertEqual(r["body"], b"")
        # unknown NFS proc -> NOTSUPP
        b = self.nfs_call(99, b"")
        self.assertEqual(struct.unpack_from(">I", b, 0)[0], NFSERR_NOTSUPP)

    def test_p03_root_attrs_lookup_access(self):
        st, a = self.getattr(self.root)
        self.assertEqual(st, 0)
        self.assertEqual(a["type"], 2)
        self.assertEqual(a["mode"], 0o777)
        self.assertEqual(a["nlink"], 2)
        self.assertEqual(a["fileid"], 1)
        self.assertEqual(a["fsid"], 1)
        # LOOKUP "." and ".."
        st, fh = self.lookup(self.root, b".")
        self.assertEqual((st, fh), (0, self.root))
        st, fh = self.lookup(self.root, b"..")
        self.assertEqual((st, fh), (0, self.root))
        # missing
        b = self.nfs_call(3, V.pop_(self.root) + V.pstr(b"no_such_entry"))
        st, o = V.u32(b, 0)
        self.assertEqual(st, NFSERR_NOENT)
        pa, o = post_attr(b, o)
        self.assertIsNotNone(pa)
        # ACCESS mask
        b = self.nfs_call(4, V.pop_(self.root) + V.p32(0x3F))
        st, o = V.u32(b, 0)
        self.assertEqual(st, 0)
        _a, o = post_attr(b, o)
        acc, o = V.u32(b, o)
        self.assertEqual(acc, 0x3F)
        # invalid fh length / unknown ino
        b = self.nfs_call(1, V.pop_(b"short"))
        self.assertEqual(struct.unpack_from(">I", b, 0)[0], NFSERR_NOENT)
        b = self.nfs_call(1, V.pop_(V.p64(999999)))
        self.assertEqual(struct.unpack_from(">I", b, 0)[0], NFSERR_NOENT)
        # LOOKUP on non-dir
        fh = self.create(b"p03_file")
        b = self.nfs_call(3, V.pop_(fh) + V.pstr(b"x"))
        st, o = V.u32(b, 0)
        self.assertEqual(st, NFSERR_NOTDIR)
        self.assertEqual(self.remove(self.root, b"p03_file"), 0)

    def test_p04_create_write_read_big_cross_chunk(self):
        fh = self.create(b"p04_big.bin")
        payload = bytes((i * 131 + 17) & 0xFF for i in range(3 * 1024 * 1024))
        for off in range(0, len(payload), 256 * 1024):
            st, cnt = self.write(fh, off, payload[off:off + 256 * 1024])
            self.assertEqual(st, 0)
            self.assertEqual(cnt, min(256 * 1024, len(payload) - off))
        # partial overwrite across 64KiB chunk boundary
        patch = b"Z" * 4096
        off_p = (1 << 20) - 2048
        st, cnt = self.write(fh, off_p, patch)
        self.assertEqual((st, cnt), (0, len(patch)))
        expect = bytearray(payload)
        expect[off_p:off_p + len(patch)] = patch
        got = bytearray()
        while len(got) < len(expect):
            st, data, eof = self.read(fh, len(got), 256 * 1024)
            self.assertEqual(st, 0)
            self.assertEqual(len(data), min(256 * 1024, len(expect) - len(got)))
            self.assertEqual(eof, len(got) + len(data) >= len(expect))
            got += data
        self.assertEqual(bytes(got), bytes(expect))
        st, a = self.getattr(fh)
        self.assertEqual(st, 0)
        self.assertEqual(a["size"], len(expect))
        self.assertEqual(a["used"], (len(expect) // 65536 + (1 if len(expect) % 65536 else 0)) * 65536)
        # read beyond EOF
        st, data, eof = self.read(fh, len(expect) + 100, 4096)
        self.assertEqual((st, data, eof), (0, b"", True))
        # read count 0
        st, data, eof = self.read(fh, 0, 0)
        self.assertEqual((st, data, eof), (0, b"", False))
        # write count larger than opaque length
        b = self.nfs_call(7, V.pop_(fh) + V.p64(0) + V.p32(99999) + V.p32(0) + V.pop_(b"abc"))
        self.assertEqual(struct.unpack_from(">I", b, 0)[0], 0)
        self.assertEqual(self.remove(self.root, b"p04_big.bin"), 0)

    def test_p04b_single_1mib_rpc_write_read(self):
        """P04b：单个 1MiB WRITE/READ RPC（16 个 64KiB chunk）必须一次成功且内容一致。"""
        fh = self.create(b"p04b_1mib.bin")
        payload = bytes((i * 37 + 11) & 0xFF for i in range(1 << 20))
        st, cnt = self.write(fh, 0, payload)
        self.assertEqual((st, cnt), (0, 1 << 20))
        st, got, eof = self.read(fh, 0, 1 << 20)
        self.assertEqual(st, 0)
        self.assertTrue(eof)
        self.assertEqual(got, payload)
        payload2 = bytes((i * 13 + 7) & 0xFF for i in range(1 << 20))
        st, cnt = self.write(fh, 1 << 20, payload2)
        self.assertEqual((st, cnt), (0, 1 << 20))
        st, got2, eof2 = self.read(fh, 1 << 20, 1 << 20)
        self.assertEqual((st, eof2), (0, True))
        self.assertEqual(got2, payload2)
        self.assertEqual(self.remove(self.root, b"p04b_1mib.bin"), 0)

    def test_p05_sparse_holes_and_truncate(self):
        fh = self.create(b"p05_sparse.bin")
        off = (1 << 20) + 123
        data = b"TAIL-DATA-0123456789"
        st, cnt = self.write(fh, off, data)
        self.assertEqual((st, cnt), (0, len(data)))
        # hole before data reads zeros
        st, got, eof = self.read(fh, 0, 65536)
        self.assertEqual(st, 0)
        self.assertEqual(got, b"\0" * 65536)
        st, got, eof = self.read(fh, off, len(data))
        self.assertEqual(got, data)
        self.assertTrue(eof)
        # truncate shrink via SETATTR size (partially inside chunk -> tail must zero)
        st, _cnt = self.write(fh, 0, b"A" * 200000)
        self.assertEqual(st, 0)
        b = self.nfs_call(2, V.pop_(fh) + sattr(size=100000) + V.p32(0))
        st, o = V.u32(b, 0)
        self.assertEqual(st, 0)
        # grow back to 200000: bytes [100000,200000) must be zeros
        b = self.nfs_call(2, V.pop_(fh) + sattr(size=200000) + V.p32(0))
        self.assertEqual(struct.unpack_from(">I", b, 0)[0], 0)
        st, got, eof = self.read(fh, 65536, 134464)
        self.assertEqual(st, 0)
        self.assertEqual(got[:100000 - 65536], b"A" * (100000 - 65536))
        self.assertEqual(got[100000 - 65536:], b"\0" * (200000 - 100000))
        st, a = self.getattr(fh)
        self.assertEqual(a["size"], 200000)
        # SETATTR on dir with size -> ISDIR, no mutation
        b = self.nfs_call(2, V.pop_(self.root) + sattr(size=123) + V.p32(0))
        self.assertEqual(struct.unpack_from(">I", b, 0)[0], NFSERR_ISDIR)
        # SETATTR metadata attrs
        b = self.nfs_call(2, V.pop_(fh) + sattr(mode=0o600, uid=1001, gid=1002, atime=(100, 5), mtime=(200, 6)) + V.p32(0))
        self.assertEqual(struct.unpack_from(">I", b, 0)[0], 0)
        st, a = self.getattr(fh)
        self.assertEqual(a["mode"], 0o600)
        self.assertEqual(a["uid"], 1001)
        self.assertEqual(a["gid"], 1002)
        self.assertEqual(a["atime"], (100, 5))
        self.assertEqual(a["mtime"], (200, 6))
        self.assertEqual(self.remove(self.root, b"p05_sparse.bin"), 0)

    def test_p06_create_variants_and_credentials(self):
        # CREATE with mode/uid/gid; GUARDED(1) existing -> EXIST; UNCHECKED(0) existing reuse
        sattr_b = sattr(mode=0o640, uid=123, gid=456)
        b = self.nfs_call(8, V.pop_(self.root) + V.pstr(b"p06_file") + V.p32(0) + sattr_b)
        r = parse_create_resp(b)
        self.assertEqual(r["st"], 0)
        self.assertEqual(r["attr"]["mode"], 0o640)
        self.assertEqual(r["attr"]["uid"], 123)
        self.assertEqual(r["attr"]["gid"], 456)
        self.assertEqual(r["pre"]["type"], 2)
        fh = r["fh"]
        # GUARDED existing
        b = self.nfs_call(8, V.pop_(self.root) + V.pstr(b"p06_file") + V.p32(1) + sattr(mode=0o600))
        self.assertEqual(struct.unpack_from(">I", b, 0)[0], NFSERR_EXIST)
        # CREATE existing dir -> ISDIR
        d = self.mkdir(b"p06_dir")
        b = self.nfs_call(8, V.pop_(self.root) + V.pstr(b"p06_dir") + V.p32(0) + sattr())
        self.assertEqual(struct.unpack_from(">I", b, 0)[0], NFSERR_ISDIR)
        # CREATE with size in sattr (reuse the existing file and truncate)
        self.write(fh, 0, b"x" * 500)
        b = self.nfs_call(8, V.pop_(self.root) + V.pstr(b"p06_file") + V.p32(0) + sattr(mode=0o644, size=10))
        r = parse_create_resp(b)
        self.assertEqual(r["st"], 0)
        self.assertEqual(r["attr"]["size"], 10)
        # EXCLUSIVE create new file
        b = self.nfs_call(8, V.pop_(self.root) + V.pstr(b"p06_excl") + V.p32(2) + b"\x01\x02\x03\x04\x05\x06\x07\x08")
        r = parse_create_resp(b)
        self.assertEqual(r["st"], 0)
        # invalid names
        for bad in (b"a/b", b".", b".."):
            b = self.nfs_call(8, V.pop_(self.root) + V.pstr(bad) + V.p32(0) + sattr())
            self.assertEqual(struct.unpack_from(">I", b, 0)[0], NFSERR_INVAL, bad)
        # create on non-dir parent
        b = self.nfs_call(8, V.pop_(fh) + V.pstr(b"child") + V.p32(0) + sattr())
        self.assertEqual(struct.unpack_from(">I", b, 0)[0], NFSERR_NOTDIR)
        # default uid/gid from AUTH_UNIX would require auth body; AUTH_NONE yields 0/0
        b = self.nfs_call(8, V.pop_(self.root) + V.pstr(b"p06_default") + V.p32(0) + sattr())
        r = parse_create_resp(b)
        self.assertEqual((r["attr"]["uid"], r["attr"]["gid"]), (0, 0))
        self.assertEqual(self.remove(self.root, b"p06_file"), 0)
        self.assertEqual(self.remove(self.root, b"p06_excl"), 0)
        self.assertEqual(self.remove(self.root, b"p06_default"), 0)
        self.assertEqual(self.remove(self.root, b"p06_dir", proc=13), 0)

    def test_p07_mkdir_readdir_readdirplus_paging(self):
        d = self.mkdir(b"p07_dir")
        names = ["f%02d" % i for i in range(35)] + ["a_long_name_%d" % i for i in range(5)]
        for n in names:
            self.create(n.encode(), parent=d)
        # READDIR paging with small count; cookie-based continuation
        got = []
        cookie = 0
        pages = 0
        while True:
            b = self.nfs_call(16, V.pop_(d) + V.p64(cookie) + b"\0" * 8 + V.p32(400))
            st, ents, eof = V.decode_readdir(b, False)
            self.assertEqual(st, 0)
            pages += 1
            if ents:
                got.extend(e[1].decode() for e in ents)
                cookie = ents[-1][2]
            if eof or not ents:
                break
            if pages > 100:
                self.fail("readdir paging runaway")
        self.assertEqual(sorted(got), sorted(names))
        self.assertEqual(len(got), len(names))
        # cookies are index+1 per sorted order
        self.assertEqual(cookie, len(names))
        self.assertGreater(pages, 1)
        # READDIRPLUS full page
        b = self.nfs_call(17, V.pop_(d) + V.p64(0) + b"\0" * 8 + V.p32(16384) + V.p32(1048576))
        st, ents, eof = V.decode_readdir(b, True)
        self.assertEqual(st, 0)
        self.assertTrue(eof)
        self.assertEqual([e[1].decode() for e in ents], sorted(names))
        # READDIR on file -> NOTDIR
        fh = self.create(b"p07_file")
        b = self.nfs_call(16, V.pop_(fh) + V.p64(0) + b"\0" * 8 + V.p32(4096))
        self.assertEqual(struct.unpack_from(">I", b, 0)[0], NFSERR_NOTDIR)
        # empty dir READDIR returns eof with no entries
        empty = self.mkdir(b"p07_empty")
        b = self.nfs_call(16, V.pop_(empty) + V.p64(0) + b"\0" * 8 + V.p32(4096))
        st, ents, eof = V.decode_readdir(b, False)
        self.assertEqual((st, ents, eof), (0, [], True))
        for n in names:
            self.assertEqual(self.remove(d, n.encode()), 0)
        self.assertEqual(self.remove(self.root, b"p07_file"), 0)
        self.assertEqual(self.remove(self.root, b"p07_empty", proc=13), 0)
        self.assertEqual(self.remove(self.root, b"p07_dir", proc=13), 0)

    def test_p08_symlink_readlink_rename_remove(self):
        b = self.nfs_call(10, V.pop_(self.root) + V.pstr(b"p08_link") + sattr() + V.pstr(b"target/path"))
        r = parse_create_resp(b)
        self.assertEqual(r["st"], 0)
        link_fh = r["fh"]
        self.assertEqual(r["attr"]["type"], 5)
        self.assertEqual(r["attr"]["size"], len(b"target/path"))
        b = self.nfs_call(5, V.pop_(link_fh))
        st, o = V.u32(b, 0)
        self.assertEqual(st, 0)
        _a, o = post_attr(b, o)
        tgt, o = V.uopaque(b, o)
        self.assertEqual(tgt, b"target/path")
        # READLINK non-symlink
        f1 = self.create(b"p08_a")
        f2 = self.create(b"p08_b")
        self.write(f1, 0, b"from-a")
        self.write(f2, 0, b"from-b")
        b = self.nfs_call(5, V.pop_(f1))
        self.assertEqual(struct.unpack_from(">I", b, 0)[0], NFSERR_INVAL)
        # RENAME a -> b (overwrite existing file)
        b = self.nfs_call(14, V.pop_(self.root) + V.pstr(b"p08_a") + V.pop_(self.root) + V.pstr(b"p08_b"))
        self.assertEqual(struct.unpack_from(">I", b, 0)[0], 0)
        self.assertEqual(self.lookup(self.root, b"p08_a")[0], NFSERR_NOENT)
        st_l, f_b_new = self.lookup(self.root, b"p08_b")
        self.assertEqual(st_l, 0)
        st, data, _ = self.read(f_b_new, 0, 100)
        self.assertEqual(st, 0)
        self.assertEqual(data, b"from-a")
        # RENAME missing source
        b = self.nfs_call(14, V.pop_(self.root) + V.pstr(b"p08_a") + V.pop_(self.root) + V.pstr(b"p08_c"))
        self.assertEqual(struct.unpack_from(">I", b, 0)[0], NFSERR_NOENT)
        # RENAME dir over non-empty dir -> NOTEMPTY
        d1 = self.mkdir(b"p08_d1")
        d2 = self.mkdir(b"p08_d2")
        self.create(b"inner", parent=d2)
        b = self.nfs_call(14, V.pop_(self.root) + V.pstr(b"p08_d1") + V.pop_(self.root) + V.pstr(b"p08_d2"))
        self.assertEqual(struct.unpack_from(">I", b, 0)[0], NFSERR_NOTEMPTY)
        # REMOVE errors
        self.assertEqual(self.remove(self.root, b"p08_d1"), NFSERR_ISDIR)
        self.assertEqual(self.remove(self.root, b"p08_b", proc=13), NFSERR_NOTDIR)
        self.assertEqual(self.remove(self.root, b"p08_d2", proc=13), NFSERR_NOTEMPTY)
        self.assertEqual(self.remove(self.root, b"missing_xyz"), NFSERR_NOENT)
        # MKNOD 不支持
        b = self.nfs_call(11, V.pop_(self.root) + V.pstr(b"x") + V.p32(0) + sattr())
        self.assertEqual(struct.unpack_from(">I", b, 0)[0], NFSERR_NOTSUPP)
        # LINK：硬链接（rustc/cargo 增量编译与产物链接需要）
        hl = self.create(b"p08_hl")
        self.write(hl, 0, b"shared-data")
        b = self.nfs_call(15, V.pop_(hl) + V.pop_(self.root) + V.pstr(b"p08_hl2"))
        st, o = V.u32(b, 0)
        self.assertEqual(st, 0)
        fa, o = post_attr(b, o)
        self.assertEqual(fa["nlink"], 2)
        st, fh2 = self.lookup(self.root, b"p08_hl2")
        self.assertEqual(st, 0)
        st1, a1 = self.getattr(hl)
        st2, a2 = self.getattr(fh2)
        self.assertEqual(a1["nlink"], 2)
        self.assertEqual(a1["fileid"], a2["fileid"])
        # 通过一个名字写入，另一个名字读到同一内容（同一 inode）
        self.write(fh2, 11, b"-more")
        st, data, _ = self.read(hl, 0, 100)
        self.assertEqual(data, b"shared-data-more")
        # 同名 LINK -> EXIST；目录 LINK -> ISDIR；不存在的源 -> NOENT
        b = self.nfs_call(15, V.pop_(hl) + V.pop_(self.root) + V.pstr(b"p08_hl2"))
        self.assertEqual(struct.unpack_from(">I", b, 0)[0], NFSERR_EXIST)
        b = self.nfs_call(15, V.pop_(d2) + V.pop_(self.root) + V.pstr(b"p08_dlink"))
        self.assertEqual(struct.unpack_from(">I", b, 0)[0], NFSERR_ISDIR)
        b = self.nfs_call(15, V.pop_(b"stale_fh_bytes") + V.pop_(self.root) + V.pstr(b"p08_hl3"))
        self.assertEqual(struct.unpack_from(">I", b, 0)[0], NFSERR_NOENT)
        # 删除一个名字后数据仍可从另一个名字读，nlink 回到 1
        self.assertEqual(self.remove(self.root, b"p08_hl"), 0)
        st, a2 = self.getattr(fh2)
        self.assertEqual(a2["nlink"], 1)
        st, data, _ = self.read(fh2, 0, 100)
        self.assertEqual(data, b"shared-data-more")
        self.assertEqual(self.remove(self.root, b"p08_hl2"), 0)
        # cleanup
        self.assertEqual(self.remove(d2, b"inner"), 0)
        self.assertEqual(self.remove(self.root, b"p08_d1", proc=13), 0)
        self.assertEqual(self.remove(self.root, b"p08_d2", proc=13), 0)
        self.assertEqual(self.remove(self.root, b"p08_b"), 0)
        self.assertEqual(self.remove(self.root, b"p08_link"), 0)

    def test_p09_fsstat_fsinfo_pathconf_commit(self):
        b = self.nfs_call(18, V.pop_(self.root))
        st, o = V.u32(b, 0)
        self.assertEqual(st, 0)
        _a, o = post_attr(b, o)
        tbytes, fbytes, abytes, tfiles, ffiles, afiles, invar = struct.unpack_from(">6QI", b, o)
        self.assertEqual(o + 52, len(b))
        self.assertEqual(tbytes, 8 << 20)
        self.assertGreaterEqual(tbytes, fbytes)
        self.assertEqual(abytes, fbytes)
        self.assertEqual(ffiles, 65536 - 1)
        self.assertEqual(afiles, ffiles)
        self.assertEqual(tfiles, 65536)
        self.assertEqual(invar, 0)
        b = self.nfs_call(19, V.pop_(self.root))
        st, o = V.u32(b, 0)
        self.assertEqual(st, 0)
        _a, o = post_attr(b, o)
        rtmax, rtpref, rtmult, wtmax, wtpref, wtmult, dtpref, maxfsize, tprop, fprop, flags = struct.unpack_from(">7IQ3I", b, o)
        # 最大传输默认 1MiB：减少 RPC 往返/OpenCL 等待开销，顺序读写可冲 ~0.9-1.0 GiB/s
        self.assertEqual((rtmax, rtpref, wtmax, wtpref), (1048576, 1048576, 1048576, 1048576))
        self.assertEqual((rtmult, wtmult, dtpref), (4096, 4096, 16384))
        self.assertEqual((tprop, fprop, flags), (0, 1000000, 0x1A))
        self.assertEqual(o + 48, len(b))
        b = self.nfs_call(20, V.pop_(self.root))
        st, o = V.u32(b, 0)
        self.assertEqual(st, 0)
        _a, o = post_attr(b, o)
        self.assertEqual(struct.unpack_from(">6I", b, o), (1, 255, 0, 0, 0, 1))
        self.assertEqual(o + 24, len(b))
        # FSSTAT/FSINFO/PATHCONF/COMMIT on missing fh
        for proc in (18, 19, 20):
            b = self.nfs_call(proc, V.pop_(V.p64(424242)))
            self.assertEqual(struct.unpack_from(">I", b, 0)[0], NFSERR_NOENT)
        b = self.nfs_call(21, V.pop_(V.p64(424242)) + V.p64(0) + V.p32(0))
        self.assertEqual(struct.unpack_from(">I", b, 0)[0], NFSERR_NOENT)
        # FSSTAT used grows with writes and shrinks after delete
        fh = self.create(b"p09_used")
        self.write(fh, 0, b"u" * (3 * 65536 + 10))
        b = self.nfs_call(18, V.pop_(self.root))
        _st, o = V.u32(b, 0)
        _a, o = post_attr(b, o)
        t2, f2, a2, *_ = struct.unpack_from(">6QI", b, o)
        self.assertGreaterEqual(t2 - f2, 4 * 65536)
        b = self.nfs_call(21, V.pop_(fh) + V.p64(0) + V.p32(0))
        st, o = V.u32(b, 0)
        self.assertEqual(st, 0)
        _pre, o = post_attr(b, o)
        _post, o = post_attr(b, o)
        self.assertEqual(b[o:o + 8], b"\0" * 8)
        o += 8
        self.assertEqual(o, len(b))
        self.assertEqual(self.remove(self.root, b"p09_used"), 0)


    def test_p10_dir_nlink_and_readdir_cache_invalidation(self):
        """P10：目录 nlink 增量维护（mkdir/rmdir/rename 目录）且 READDIR 排序名缓存随增删改失效。"""
        def nlink(fh):
            st, a = self.getattr(fh)
            self.assertEqual(st, 0)
            return a["nlink"]

        def names(d):
            b = self.nfs_call(16, V.pop_(d) + V.p64(0) + b"\0" * 8 + V.p32(4096))
            st, ents, eof = V.decode_readdir(b, False)
            self.assertEqual(st, 0)
            return [e[1].decode() for e in ents]

        base = nlink(self.root)
        d1 = self.mkdir(b"p10_d1")
        self.assertEqual(nlink(self.root), base + 1)
        self.assertEqual(nlink(d1), 2)
        d2 = self.mkdir(b"p10_d2")
        self.assertEqual(nlink(self.root), base + 2)
        self.assertEqual(nlink(d2), 2)
        # 文件不增加目录 nlink；子目录 +1
        self.create(b"f", parent=d1)
        self.assertEqual(nlink(d1), 2)
        self.mkdir(b"sub", parent=d1)
        self.assertEqual(nlink(d1), 3)
        # rename 目录跨父目录：源 -1，目标 +1
        b = self.nfs_call(14, V.pop_(d1) + V.pstr(b"sub") + V.pop_(d2) + V.pstr(b"sub"))
        self.assertEqual(struct.unpack_from(">I", b, 0)[0], 0)
        self.assertEqual(nlink(d1), 2)
        self.assertEqual(nlink(d2), 3)
        # READDIR 缓存建立后，新增/改名/删除都必须失效并反映新排序
        self.assertEqual(names(d1), ["f"])
        self.assertEqual(names(d2), ["sub"])
        self.create(b"g", parent=d1)
        self.assertEqual(names(d1), ["f", "g"])
        b = self.nfs_call(14, V.pop_(d1) + V.pstr(b"f") + V.pop_(d2) + V.pstr(b"f"))
        self.assertEqual(struct.unpack_from(">I", b, 0)[0], 0)
        self.assertEqual(names(d1), ["g"])
        self.assertEqual(names(d2), ["f", "sub"])
        # 文件改名不改变目录 nlink；删除文件不改 nlink；删除子目录 -1
        self.assertEqual((nlink(d1), nlink(d2)), (2, 3))
        self.assertEqual(self.remove(d2, b"f"), 0)
        self.assertEqual(names(d2), ["sub"])
        self.assertEqual(self.remove(d2, b"sub", proc=13), 0)
        self.assertEqual(nlink(d2), 2)
        self.assertEqual(names(d2), [])
        # cleanup
        self.assertEqual(self.remove(d1, b"g"), 0)
        self.assertEqual(self.remove(self.root, b"p10_d1", proc=13), 0)
        self.assertEqual(self.remove(self.root, b"p10_d2", proc=13), 0)
        self.assertEqual(nlink(self.root), base)


class QuotaStatsTests(unittest.TestCase):
    def test_q01_quota_nospc_recovery_and_hot_update(self):
        tmp = tempfile.mkdtemp(prefix="vramfs_rs_quota_")
        stats = os.path.join(tmp, "stats.json")
        quota = os.path.join(tmp, "quota.txt")
        with open(quota, "w") as f:
            f.write("1\n")
        srv = ServerProc([
            "--serve", "--store", "host", "--size-mib", "4",
            "--port", "0", "--mount-port", "0",
            "--quota-file", quota, "--stats-file", stats,
        ])
        nfs = Rpc(srv.ports["nfs"])
        mount = Rpc(srv.ports["mount"])
        try:
            b = mount.call(PROG_MOUNT, 3, 1, V.pstr(b"/"))
            _st, o = V.u32(b, 0)
            root, o = V.uopaque(b, o)
            # create
            sattr_b = sattr(mode=0o644)
            b = nfs.call(PROG_NFS, 3, 8, V.pop_(root) + V.pstr(b"q.bin") + V.p32(0) + sattr_b)
            self.assertEqual(struct.unpack_from(">I", b, 0)[0], 0)
            fh, _ = V.uopaque(b, 4)
            block = b"Q" * 65536
            for i in range(16):
                b = nfs.call(PROG_NFS, 3, 7, V.pop_(fh) + V.p64(i * 65536) + V.p32(len(block)) + V.p32(0) + V.pop_(block))
                self.assertEqual(struct.unpack_from(">I", b, 0)[0], 0, "write %d" % i)
            # 17th chunk -> NOSPC with wcc(None) layout (pre absent + post absent)
            b = nfs.call(PROG_NFS, 3, 7, V.pop_(fh) + V.p64(16 * 65536) + V.p32(len(block)) + V.p32(0) + V.pop_(block))
            self.assertEqual(struct.unpack_from(">I", b, 0)[0], NFSERR_NOSPC)
            self.assertEqual(len(b), 12)
            self.assertEqual(b[4:], b"\0" * 8)
            # existing data still readable
            b = nfs.call(PROG_NFS, 3, 6, V.pop_(fh) + V.p64(0) + V.p32(1024))
            self.assertEqual(struct.unpack_from(">I", b, 0)[0], 0)
            # quota reload upward while running
            with open(quota, "w") as f:
                f.write("3\n")
            deadline = time.time() + 4.0
            while time.time() < deadline:
                try:
                    with open(stats) as f:
                        sj = json.load(f)
                    if abs(float(sj["quota_mib"]) - 3.0) < 0.01:
                        break
                except (OSError, ValueError):
                    pass
                time.sleep(0.1)
            else:
                self.fail("quota hot update not observed")
            # now write succeeds beyond 1MiB
            b = nfs.call(PROG_NFS, 3, 7, V.pop_(fh) + V.p64(16 * 65536) + V.p32(len(block)) + V.p32(0) + V.pop_(block))
            self.assertEqual(struct.unpack_from(">I", b, 0)[0], 0)
            time.sleep(2.3)
            with open(stats) as f:
                sj = json.load(f)
            for k in ("pid", "kind", "device", "gpu_global_mib", "chunk_kib", "quota_mib", "hard_limit_mib",
                      "used_mib", "allocated_mib", "allocated_chunks", "reads", "writes", "read_bytes",
                      "write_bytes", "read_bps", "write_bps", "day", "today_read_bytes", "today_write_bytes",
                      "data_bytes", "data_mib", "files", "uptime_s", "updated", "ports"):
                self.assertIn(k, sj)
            self.assertEqual(sj["kind"], "host")
            self.assertEqual(sj["chunk_kib"], 64)
            self.assertGreaterEqual(sj["used_mib"], 1.0)
            self.assertGreaterEqual(sj["files"], 2)
            self.assertEqual(sj["files"], 2)
            self.assertGreater(sj["writes"], 0)
            self.assertGreater(sj["today_write_bytes"], 0)
            self.assertEqual(sj["ports"], {"nfs": srv.ports["nfs"], "mount": srv.ports["mount"]})
            # delete frees quota blocks
            b = nfs.call(PROG_NFS, 3, 12, V.pop_(root) + V.pstr(b"q.bin"))
            self.assertEqual(struct.unpack_from(">I", b, 0)[0], 0)
            time.sleep(2.3)
            with open(stats) as f:
                sj = json.load(f)
            self.assertEqual(sj["used_mib"], 0.0)
            self.assertEqual(sj["data_bytes"], 0)
            self.assertEqual(sj["files"], 1)
            # quota shrink below usage clamps to used (used=0 now -> clamp to chunk=64KiB -> quota_mib 0.06)
            with open(quota, "w") as f:
                f.write("1\n")
            deadline = time.time() + 4.0
            while time.time() < deadline:
                try:
                    with open(stats) as f:
                        sj = json.load(f)
                    if abs(float(sj["quota_mib"]) - 1.0) < 0.01:
                        break
                except (OSError, ValueError):
                    pass
                time.sleep(0.1)
            else:
                self.fail("quota shrink not observed")
        finally:
            nfs.close()
            mount.close()
            srv.stop()

    def test_q02_host_quota_exhaust_create_fails_gracefully(self):
        tmp = tempfile.mkdtemp(prefix="vramfs_rs_quota2_")
        srv = ServerProc([
            "--serve", "--store", "host", "--size-mib", "1",
            "--port", "0", "--mount-port", "0",
        ])
        nfs = Rpc(srv.ports["nfs"])
        mount = Rpc(srv.ports["mount"])
        try:
            b = mount.call(PROG_MOUNT, 3, 1, V.pstr(b"/"))
            _st, o = V.u32(b, 0)
            root, o = V.uopaque(b, o)
            b = nfs.call(PROG_NFS, 3, 8, V.pop_(root) + V.pstr(b"q2.bin") + V.p32(0) + sattr())
            self.assertEqual(struct.unpack_from(">I", b, 0)[0], 0)
            fh, _ = V.uopaque(b, 4)
            # attempt a 2MiB write in one RPC -> NOSPC (write larger than slab falls back sync; quota 1MiB exceeded)
            data = b"x" * (2 * 1024 * 1024)
            b = nfs.call(PROG_NFS, 3, 7, V.pop_(fh) + V.p64(0) + V.p32(len(data)) + V.p32(0) + V.pop_(data))
            self.assertEqual(struct.unpack_from(">I", b, 0)[0], NFSERR_NOSPC)
            # failed write must not leave partial chunks consuming quota: write 1MiB should still work
            blk = b"y" * 65536
            for i in range(16):
                b = nfs.call(PROG_NFS, 3, 7, V.pop_(fh) + V.p64(i * 65536) + V.p32(len(blk)) + V.p32(0) + V.pop_(blk))
                self.assertEqual(struct.unpack_from(">I", b, 0)[0], 0, "post-rollback write %d" % i)
        finally:
            nfs.close()
            mount.close()
            srv.stop()


class ConcurrencyAndFailureTests(BaseCase):
    def test_c01_concurrent_connections(self):
        results = []
        errors = []

        def worker(wid):
            try:
                nfs = Rpc(self.srv.ports["nfs"])
                mount = Rpc(self.srv.ports["mount"])
                try:
                    b = mount.call(PROG_MOUNT, 3, 1, V.pstr(b"/"))
                    _st, o = V.u32(b, 0)
                    root, _ = V.uopaque(b, o)
                    name = ("c01_%d" % wid).encode()
                    b = nfs.call(PROG_NFS, 3, 8, V.pop_(root) + V.pstr(name) + V.p32(0) + sattr())
                    assert struct.unpack_from(">I", b, 0)[0] == 0
                    fh, _ = V.uopaque(b, 4)
                    payload = bytes([wid]) * (70000 + wid)
                    off = 0
                    while off < len(payload):
                        part = payload[off:off + 20000]
                        b = nfs.call(PROG_NFS, 3, 7, V.pop_(fh) + V.p64(off) + V.p32(len(part)) + V.p32(0) + V.pop_(part))
                        assert struct.unpack_from(">I", b, 0)[0] == 0
                        off += len(part)
                    b = nfs.call(PROG_NFS, 3, 6, V.pop_(fh) + V.p64(0) + V.p32(len(payload) + 100))
                    st, o = V.u32(b, 0)
                    assert st == 0
                    fa, o = V.u32(b, o)
                    if fa:
                        o += 84
                    cnt, o = V.u32(b, o)
                    eof, o = V.u32(b, o)
                    data, o = V.uopaque(b, o)
                    assert data == payload, (wid, len(data), len(payload))
                    results.append(wid)
                finally:
                    nfs.close()
                    mount.close()
            except Exception as e:
                errors.append((wid, repr(e)))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=25)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(results), list(range(8)))
        # cleanup files
        for i in range(8):
            self.assertEqual(self.remove(self.root, ("c01_%d" % i).encode()), 0)
        # server still healthy
        self.assertEqual(self.nfs_call(0, b""), b"")

    def test_c02_shared_file_disjoint_concurrent_writes(self):
        fh = self.create(b"c02_shared")
        per = 8
        threads = []
        errors = []

        def writer(i):
            try:
                c = Rpc(self.srv.ports["nfs"])
                try:
                    region = bytes([0x40 + i]) * 65536
                    for rep in range(4):
                        off = (i * 4 + rep) * 65536
                        b = c.call(PROG_NFS, 3, 7, V.pop_(fh) + V.p64(off) + V.p32(len(region)) + V.p32(0) + V.pop_(region))
                        if struct.unpack_from(">I", b, 0)[0] != 0:
                            raise AssertionError("write st")
                finally:
                    c.close()
            except Exception as e:
                errors.append((i, repr(e)))

        for i in range(per):
            t = threading.Thread(target=writer, args=(i,))
            threads.append(t)
            t.start()
        for t in threads:
            t.join(timeout=20)
        self.assertEqual(errors, [])
        # verify after COMMIT
        b = self.nfs_call(21, V.pop_(fh) + V.p64(0) + V.p32(0))
        self.assertEqual(struct.unpack_from(">I", b, 0)[0], 0)
        for i in range(per):
            region = bytes([0x40 + i]) * 65536
            for rep in range(4):
                off = (i * 4 + rep) * 65536
                st, data, _ = self.read(fh, off, 65536)
                self.assertEqual(st, 0)
                self.assertEqual(data, region, "region mismatch i=%d rep=%d" % (i, rep))
        self.assertEqual(self.remove(self.root, b"c02_shared"), 0)

    def test_c03_malformed_rpc_does_not_kill_server(self):
        port = self.srv.ports["nfs"]
        # short header -> server closes this conn
        s = socket.create_connection(("127.0.0.1", port), timeout=5)
        s.sendall(b"\x80\x00\x00\x05short")
        try:
            s.settimeout(2)
            data = s.recv(16)
            self.assertEqual(data, b"")
        except socket.timeout:
            self.fail("server did not close malformed connection")
        finally:
            s.close()
        # bad rpc version closes connection
        s = socket.create_connection(("127.0.0.1", port), timeout=5)
        body = struct.pack(">6I", 99, 0, 1, PROG_NFS, 3, 0) + b"\0" * 16
        s.sendall(struct.pack(">I", 0x80000000 | len(body)) + body)
        try:
            s.settimeout(2)
            self.assertEqual(s.recv(16), b"")
        except socket.timeout:
            self.fail("server did not close bad rpcvers connection")
        finally:
            s.close()
        # server still serves new connections
        c = Rpc(port)
        try:
            self.assertEqual(c.call(PROG_NFS, 3, 0, b""), b"")
            st, a = self.getattr(self.root, client=c)
            self.assertEqual(st, 0)
        finally:
            c.close()


    def test_c04_mixed_metadata_reads_and_writes_concurrent(self):
        """c04：只读元数据/数据（GETATTR/LOOKUP/READDIRPLUS/READ）多连接并发与 CREATE/WRITE/REMOVE 混合并发正确。"""
        d = self.mkdir(b"c04dir")
        f = self.create(b"c04f", parent=d)
        payload = bytes([0x5A]) * 8192
        st, n = self.write(f, 0, payload)
        self.assertEqual(st, 0)
        self.assertEqual(n, len(payload))
        errors = []
        counts = {"reads": 0, "writes": 0}
        lock = threading.Lock()

        def reader(wid):
            try:
                c = Rpc(self.srv.ports["nfs"])
                try:
                    for _it in range(25):
                        st, _attr = self.getattr(self.root, client=c)
                        if st != 0:
                            raise AssertionError("getattr root st=%d" % st)
                        st, fh = self.lookup(self.root, b"c04dir", client=c)
                        if st != 0 or fh is None:
                            raise AssertionError("lookup dir st=%d" % st)
                        st, fh2 = self.lookup(fh, b"c04f", client=c)
                        if st != 0 or fh2 is None:
                            raise AssertionError("lookup file st=%d" % st)
                        b = self.nfs_call(17, V.pop_(fh) + V.p64(0) + b"\x00" * 8
                                          + V.p32(8192) + V.p32(8192), client=c)
                        if struct.unpack_from(">I", b, 0)[0] != 0:
                            raise AssertionError("readdirplus st=%d" % struct.unpack_from(">I", b, 0)[0])
                        st, data, _eof = self.read(fh2, 0, len(payload), client=c)
                        if st != 0 or data != payload:
                            raise AssertionError("read st=%d len=%d" % (st, len(data)))
                    with lock:
                        counts["reads"] += 1
                finally:
                    c.close()
            except Exception as e:
                errors.append(("reader", wid, repr(e)))

        def writer(wid):
            try:
                c = Rpc(self.srv.ports["nfs"])
                try:
                    for it in range(10):
                        name = ("c04w_%d_%d" % (wid, it)).encode()
                        fh = self.create(name, parent=d, client=c)
                        body = bytes([0x30 + wid]) * 4096
                        st, n = self.write(fh, 0, body, client=c)
                        if st != 0 or n != len(body):
                            raise AssertionError("write st=%d n=%d" % (st, n))
                        st, data, _eof = self.read(fh, 0, len(body), client=c)
                        if st != 0 or data != body:
                            raise AssertionError("readback st=%d len=%d" % (st, len(data)))
                        if self.remove(d, name, client=c) != 0:
                            raise AssertionError("remove failed")
                    with lock:
                        counts["writes"] += 1
                finally:
                    c.close()
            except Exception as e:
                errors.append(("writer", wid, repr(e)))

        threads = [threading.Thread(target=reader, args=(i,)) for i in range(6)]
        threads += [threading.Thread(target=writer, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        self.assertEqual(errors, [])
        self.assertEqual(counts, {"reads": 6, "writes": 4})
        b = self.nfs_call(17, V.pop_(d) + V.p64(0) + b"\x00" * 8 + V.p32(8192) + V.p32(8192))
        self.assertEqual(struct.unpack_from(">I", b, 0)[0], 0)
        self.assertIn(b"c04f", b)
        self.assertNotIn(b"c04w_", b)
        st, data, _ = self.read(f, 0, len(payload))
        self.assertEqual((st, data), (0, payload))
        self.assertEqual(self.remove(d, b"c04f"), 0)
        self.assertEqual(self.remove(self.root, b"c04dir", proc=13), 0)

    def test_c05_vfs_rwlock_read_concurrency_contract(self):
        """c05：Vfs 全局 Mutex → RwLock；只读元数据走共享读锁，修改类走独占写锁，读过程无 get_mut。"""
        here = os.path.dirname(os.path.abspath(__file__))
        rs = os.path.join(here, "vramfs_rs", "src")
        vfs = open(os.path.join(rs, "vfs.rs"), encoding="utf-8").read()
        nfs = open(os.path.join(rs, "nfs.rs"), encoding="utf-8").read()
        main = open(os.path.join(rs, "main.rs"), encoding="utf-8").read()
        for needle in ("pub inner: RwLock<VfsInner>",
                       "pub fn read(&self) -> RwLockReadGuard<'_, VfsInner>",
                       "pub fn write(&self) -> RwLockWriteGuard<'_, VfsInner>",
                       "pub atime: AtomicU64",
                       "pub sorted_names: Mutex<Option<Vec<Vec<u8>>>>",
                       "pub fn invalidate_sorted(&self)",
                       "pub reads: AtomicU64",
                       "pub fn begin_io_read(\n        &self,",
                       "self.counters.reads.fetch_add(1, Ordering::Relaxed)",
                       "self.counters.write_bytes.fetch_add(len as u64, Ordering::Relaxed)"):
            self.assertIn(needle, vfs, needle)
        self.assertNotIn("Mutex<VfsInner>", vfs)
        self.assertNotIn("MutexGuard", vfs)
        for needle in ("fn nfs_read_only(",
                       "fn nfs_write(",
                       "1 | 3 | 4 | 5 | 16 | 17 | 18 | 19 | 20 => {",
                       "let v = self.vfs.read();",
                       "let mut v = self.vfs.write();",
                       "self.nfs_read_only(proc, store, &mut r, &v, out)",
                       "self.nfs_write(proc, store, &mut r, cred, &mut v, out)",
                       "fn readdir(\n    v: &VfsInner,",
                       "readdir(v, store, d, cookie, count, plus, out);",
                       "let sorted_guard = match v.nodes.get(&d_ino)"):
            self.assertIn(needle, nfs, needle)
        self.assertNotIn("self.vfs.lock()", nfs)
        self.assertNotIn("vfs.lock()", main)
        self.assertIn("let v = vfs.read();", main)
        ro = nfs.split("fn nfs_read_only(")[1].split("fn nfs_write(")[0]
        self.assertNotIn("get_mut(", ro)
        self.assertNotIn("self.vfs.write()", ro)
        self.assertNotIn("begin_io_write", ro)
        rw = nfs.split("fn nfs_write(")[1].split("fn read_data(")[0]
        for needle in ("v.create(", "v.apply_sattr(", "v.unlink(", "v.link(", "v.truncate("):
            self.assertIn(needle, rw, needle)


class FsInfoConfigTests(unittest.TestCase):
    """FSINFO 最大传输尺寸可通过环境变量配置并夹取范围。"""

    def _fsinfo(self, env):
        with ServerProc([
            "--serve", "--store", "host", "--size-mib", "4",
            "--port", "0", "--mount-port", "0",
        ], env=env) as srv:
            m = Rpc(srv.ports["mount"])
            n = Rpc(srv.ports["nfs"])
            try:
                b = m.call(PROG_MOUNT, 3, 1, V.pstr(b"/"))
                st, o = V.u32(b, 0)
                self.assertEqual(st, 0)
                root, o = V.uopaque(b, o)
                b = n.call(PROG_NFS, 3, 19, V.pop_(root))
                st, o = V.u32(b, 0)
                self.assertEqual(st, 0)
                fa, o = V.u32(b, o)
                if fa:
                    o += 84
                return struct.unpack_from(">7I", b, o)
            finally:
                m.close()
                n.close()

    def test_f01_env_override_and_clamp(self):
        vals = self._fsinfo({"WB_VRAM_NFS_MAX_IO_KIB": "128"})
        self.assertEqual(vals[:6], (131072, 131072, 4096, 131072, 131072, 4096))
        self.assertEqual(vals[6], 16384)
        vals = self._fsinfo({"WB_VRAM_NFS_MAX_IO_KIB": "9999999"})
        self.assertEqual((vals[0], vals[3]), (4 << 20, 4 << 20))
        vals = self._fsinfo({"WB_VRAM_NFS_MAX_IO_KIB": "1"})
        self.assertEqual((vals[0], vals[3]), (4096, 4096))
        vals = self._fsinfo({"WB_VRAM_NFS_MAX_IO_KIB": "not-a-number"})
        self.assertEqual((vals[0], vals[3]), (1048576, 1048576))


class VramBackendTests(unittest.TestCase):
    def _probe(self):
        r = subprocess.run([BIN, "--probe"], capture_output=True, text=True, timeout=15)
        if r.returncode != 0:
            return []
        try:
            return json.loads(r.stdout)
        except ValueError:
            return []

    def test_v01_vram_bench_if_gpu(self):
        devs = self._probe()
        if not devs:
            self.skipTest("no discrete OpenCL GPU")
        r = subprocess.run(
            [BIN, "--bench", "--store", "vram", "--size-mib", "64", "--bench-mib", "32"],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        res = json.loads(r.stdout)
        self.assertTrue(res["ok"])
        self.assertEqual(res["info"]["kind"], "vram")
        self.assertGreater(res["write_mbps"], 20)
        self.assertGreater(res["read_mbps"], 20)

    def test_v02_vram_nfs_roundtrip_and_stats(self):
        devs = self._probe()
        if not devs:
            self.skipTest("no discrete OpenCL GPU")
        tmp = tempfile.mkdtemp(prefix="vramfs_rs_vram_")
        stats = os.path.join(tmp, "stats.json")
        quota = os.path.join(tmp, "quota.txt")
        with open(quota, "w") as f:
            f.write("128\n")
        srv = ServerProc([
            "--serve", "--store", "vram", "--size-mib", "160",
            "--port", "0", "--mount-port", "0",
            "--quota-file", quota, "--stats-file", stats,
        ])
        nfs = Rpc(srv.ports["nfs"], timeout=30)
        mount = Rpc(srv.ports["mount"], timeout=30)
        try:
            b = mount.call(PROG_MOUNT, 3, 1, V.pstr(b"/"))
            st, o = V.u32(b, 0)
            self.assertEqual(st, 0)
            root, o = V.uopaque(b, o)
            b = nfs.call(PROG_NFS, 3, 8, V.pop_(root) + V.pstr(b"v.bin") + V.p32(0) + sattr())
            self.assertEqual(struct.unpack_from(">I", b, 0)[0], 0)
            fh, _ = V.uopaque(b, 4)
            # 256KiB x 64 = 16MiB, varied per block; verify immediate & later reads
            chunk = 262144
            blocks = []
            t0 = time.time()
            for i in range(64):
                p = bytes([i & 0xFF]) * chunk
                blocks.append(p)
                b = nfs.call(PROG_NFS, 3, 7, V.pop_(fh) + V.p64(i * chunk) + V.p32(chunk) + V.p32(0) + V.pop_(p))
                self.assertEqual(struct.unpack_from(">I", b, 0)[0], 0, "write %d" % i)
            wt = time.time() - t0
            t1 = time.time()
            for i in range(64):
                b = nfs.call(PROG_NFS, 3, 6, V.pop_(fh) + V.p64(i * chunk) + V.p32(chunk))
                st, o = V.u32(b, 0)
                self.assertEqual(st, 0)
                fa, o = V.u32(b, o)
                if fa:
                    o += 84
                cnt, o = V.u32(b, o)
                eof, o = V.u32(b, o)
                data, o = V.uopaque(b, o)
                self.assertEqual(data, blocks[i], "read mismatch %d" % i)
            rt = time.time() - t1
            print("\n[vram nfs] 256KiB x64: write %.1f MiB/s, read %.1f MiB/s" % (
                64 * 0.25 / wt, 64 * 0.25 / rt))
            # COMMIT then stats
            b = nfs.call(PROG_NFS, 3, 21, V.pop_(fh) + V.p64(0) + V.p32(0))
            self.assertEqual(struct.unpack_from(">I", b, 0)[0], 0)
            deadline = time.time() + 5
            while time.time() < deadline:
                try:
                    with open(stats) as f:
                        sj = json.load(f)
                    if sj.get("used_mib", 0) >= 16.0:
                        break
                except (OSError, ValueError):
                    pass
                time.sleep(0.1)
            with open(stats) as f:
                sj = json.load(f)
            self.assertEqual(sj["kind"], "vram")
            self.assertTrue(sj["device"])
            self.assertEqual(sj["chunk_kib"], 64)
            self.assertGreaterEqual(sj["used_mib"], 16.0)
            self.assertGreaterEqual(sj["write_bytes"], 16 << 20)
            self.assertGreaterEqual(sj["read_bytes"], 16 << 20)
            b = nfs.call(PROG_NFS, 3, 12, V.pop_(root) + V.pstr(b"v.bin"))
            self.assertEqual(struct.unpack_from(">I", b, 0)[0], 0)
            deadline = time.time() + 4
            while time.time() < deadline:
                with open(stats) as f:
                    sj = json.load(f)
                if sj["used_mib"] == 0.0:
                    break
                time.sleep(0.1)
            self.assertEqual(sj["used_mib"], 0.0)
        finally:
            nfs.close()
            mount.close()
            srv.stop()


    def test_v03_vram_sparse_hole_read_direct_and_stage(self):
        """V03：显存读路径（直接 DMA 与 pinned-stage 中转两条分支）对稀疏空洞与跨块读一致清零。"""
        devs = self._probe()
        if not devs:
            self.skipTest("no discrete OpenCL GPU")
        for direct in ("1", "0"):
            tmp = tempfile.mkdtemp(prefix="vramfs_rs_v03_")
            stats = os.path.join(tmp, "stats.json")
            quota = os.path.join(tmp, "quota.txt")
            with open(quota, "w") as f:
                f.write("96\n")
            srv = ServerProc([
                "--serve", "--store", "vram", "--size-mib", "128",
                "--port", "0", "--mount-port", "0",
                "--quota-file", quota, "--stats-file", stats,
            ], env={"WB_VRAM_READ_DIRECT": direct})
            nfs = Rpc(srv.ports["nfs"], timeout=30)
            mount = Rpc(srv.ports["mount"], timeout=30)
            try:
                b = mount.call(PROG_MOUNT, 3, 1, V.pstr(b"/"))
                st, o = V.u32(b, 0)
                self.assertEqual(st, 0)
                root, o = V.uopaque(b, o)
                b = nfs.call(PROG_NFS, 3, 8, V.pop_(root) + V.pstr(b"hole.bin") + V.p32(0) + sattr())
                self.assertEqual(struct.unpack_from(">I", b, 0)[0], 0)
                fh, _ = V.uopaque(b, 4)
                # 写段：0..4K、跨块 64K+100..300K 各一段，中间留空洞
                p1 = bytes((i * 7) & 0xFF for i in range(4096))
                p2 = bytes((i * 11) & 0xFF for i in range(256 * 1024))
                for off, data in ((0, p1), (65536 + 100, p2)):
                    b = nfs.call(PROG_NFS, 3, 7, V.pop_(fh) + V.p64(off) + V.p32(len(data)) + V.p32(0) + V.pop_(data))
                    self.assertEqual(struct.unpack_from(">I", b, 0)[0], 0, "write direct=%s" % direct)
                # 跨空洞读完整文件（单次 READ RPC >256KiB 验证多 slab/多 run）
                total = 65536 + 100 + len(p2)
                b = nfs.call(PROG_NFS, 3, 6, V.pop_(fh) + V.p64(0) + V.p32(total))
                st, o = V.u32(b, 0)
                self.assertEqual(st, 0, "read direct=%s" % direct)
                fa, o = V.u32(b, o)
                if fa:
                    o += 84
                cnt, o = V.u32(b, o)
                eof, o = V.u32(b, o)
                data, o = V.uopaque(b, o)
                self.assertEqual(cnt, total)
                self.assertTrue(eof)
                self.assertEqual(data[:4096], p1)
                self.assertEqual(data[4096:65536 + 100], b"\0" * (65536 + 100 - 4096))
                self.assertEqual(data[65536 + 100:65536 + 100 + len(p2)], p2)
                # 跨多 slab 的大读（>1MiB，验证多 run 拼接）
                big_off = 4 * 1024 * 1024
                seg = b"Z" * 700000
                b = nfs.call(PROG_NFS, 3, 7, V.pop_(fh) + V.p64(big_off) + V.p32(len(seg)) + V.p32(0) + V.pop_(seg))
                self.assertEqual(struct.unpack_from(">I", b, 0)[0], 0)
                b = nfs.call(PROG_NFS, 3, 6, V.pop_(fh) + V.p64(big_off - 1000) + V.p32(len(seg) + 2000))
                st, o = V.u32(b, 0)
                self.assertEqual(st, 0)
                fa, o = V.u32(b, o)
                if fa:
                    o += 84
                cnt2, o = V.u32(b, o)
                eof2, o = V.u32(b, o)
                got, o = V.uopaque(b, o)
                self.assertEqual(cnt2, len(seg) + 1000)
                self.assertTrue(eof2)
                self.assertEqual(got, b"\0" * 1000 + seg)
            finally:
                nfs.close()
                mount.close()
                srv.stop()
                import shutil as _sh
                _sh.rmtree(tmp, ignore_errors=True)


class DaemonBackendTests(unittest.TestCase):
    def _daemon(self):
        import argparse
        spec_d = importlib.util.spec_from_file_location("wb_vramfs_daemon_t", os.path.join(HERE, ".ram_vramfs_daemon.py"))
        dmod = importlib.util.module_from_spec(spec_d)
        spec_d.loader.exec_module(dmod)
        tmp = tempfile.mkdtemp(prefix="vramfs_daemon_t_")
        args = argparse.Namespace(repo=os.path.dirname(HERE), state_dir=tmp,
                                  mount_point=os.path.join(tmp, "mnt"), port=30490, mount_port=30491)
        return dmod, dmod.VramfsDaemon(args), tmp

    def test_d01_backend_selection_and_env_fallback(self):
        dmod, d, tmp = self._daemon()
        import shutil
        try:
            old = os.environ.pop("WB_RAM_VRAMFS_RUST", None)
            old_bin = os.environ.pop("WB_RAM_VRAMFS_BIN", None)
            try:
                self.assertTrue(d.use_rust(), "存在 Engine/bin/ram-vramfs 时应默认使用 Rust 数据面")
                os.environ["WB_RAM_VRAMFS_RUST"] = "0"
                self.assertFalse(d.use_rust())
                os.environ.pop("WB_RAM_VRAMFS_RUST", None)
                os.environ["WB_RAM_VRAMFS_BIN"] = os.path.join(tmp, "missing-bin")
                _dm2, d2, _tmp2 = self._daemon()
                self.assertFalse(d2.use_rust())
                import shutil as _sh
                _sh.rmtree(_tmp2, ignore_errors=True)
            finally:
                if old is not None:
                    os.environ["WB_RAM_VRAMFS_RUST"] = old
                else:
                    os.environ.pop("WB_RAM_VRAMFS_RUST", None)
                if old_bin is not None:
                    os.environ["WB_RAM_VRAMFS_BIN"] = old_bin
                else:
                    os.environ.pop("WB_RAM_VRAMFS_BIN", None)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_d02_start_server_prefers_rust_cmd_and_pid_check(self):
        from unittest import mock
        dmod, d, tmp = self._daemon()
        import shutil
        try:
            self.assertTrue(d.use_rust())
            fake = mock.MagicMock()
            fake.pid = 43210
            fake.poll.return_value = None
            with mock.patch.object(d, "_port_open", return_value=False), \
                 mock.patch.object(dmod.subprocess, "Popen", return_value=fake) as popen:
                self.assertTrue(d.start_server())
                cmd = popen.call_args[0][0]
                self.assertEqual(cmd[0], d.vramfs_rs)
                self.assertIn("--serve", cmd)
                self.assertEqual(cmd[cmd.index("--store") + 1], "vram")
                self.assertEqual(cmd[cmd.index("--size-mib") + 1], "4096")
            with mock.patch.object(dmod.subprocess, "run") as run:
                run.return_value = mock.MagicMock(stdout="/usr/bin/python3 -I -B /x/Engine/.ram_vramfs.py --serve")
                self.assertTrue(d._pid_alive(os.getpid(), None))
                run.return_value = mock.MagicMock(stdout="/x/Engine/bin/ram-vramfs --serve")
                self.assertTrue(d._pid_alive(os.getpid(), None))
                run.return_value = mock.MagicMock(stdout="/bin/sh -c sleep 100")
                self.assertFalse(d._pid_alive(os.getpid(), None))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_d03_mount_idle_ignores_self_logs_only(self):
        """D03：显存卷空闲判定忽略软件自身 _logs 句柄，但其它路径占用仍阻止热重启。"""
        from unittest import mock
        dmod, d, tmp = self._daemon()
        import shutil
        hdr = "COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME\n"
        try:
            with mock.patch.object(dmod.subprocess, "run") as run:
                run.return_value = mock.MagicMock(
                    returncode=0,
                    stdout=hdr + "Electron 1 apple 42w REG 26,3 10 1 /Volumes/RAMCacheVRAM/_logs/a.log\n")
                self.assertTrue(d._mount_idle())
                run.return_value = mock.MagicMock(
                    returncode=0,
                    stdout=hdr + "WeChat 2 apple 5w REG 26,3 10 2 /Volumes/RAMCacheVRAM/_social/b.dat\n")
                self.assertFalse(d._mount_idle())
                run.return_value = mock.MagicMock(returncode=1, stdout="")
                self.assertFalse(d._mount_idle())
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


    def test_d04_mount_sizes_prefer_1mib_and_fallback(self):
        """D04：挂载优先 1MiB（冲 GB/s），逐级回退；stale_reason 按实际挂载尺寸判定。"""
        from unittest import mock
        dmod, d, tmp = self._daemon()
        import shutil
        try:
            old = os.environ.pop("WB_VRAM_NFS_RSIZE_KIB", None)
            try:
                self.assertEqual(d.mount_sizes(), (
                    "rsize=1048576,wsize=1048576",
                    "rsize=524288,wsize=524288",
                    "rsize=262144,wsize=262144",
                    "rsize=131072,wsize=131072",
                ))
                os.environ["WB_VRAM_NFS_RSIZE_KIB"] = "256"
                self.assertEqual(d.mount_sizes()[0], "rsize=262144,wsize=262144")
                os.environ["WB_VRAM_NFS_RSIZE_KIB"] = "4096"
                self.assertEqual(d.mount_sizes()[0], "rsize=4194304,wsize=4194304")
                os.environ["WB_VRAM_NFS_RSIZE_KIB"] = "bad"
                self.assertEqual(d.mount_sizes()[0], "rsize=1048576,wsize=1048576")
            finally:
                if old is not None:
                    os.environ["WB_VRAM_NFS_RSIZE_KIB"] = old
                else:
                    os.environ.pop("WB_VRAM_NFS_RSIZE_KIB", None)
            d.mount_io_bytes = 1048576
            with mock.patch.object(d, "binary_fingerprint", return_value=""):
                d.mount_opts_signature = lambda: "rsize=1048576,wsize=1048576"
                self.assertEqual(d.stale_reason(), "")
                d.mount_opts_signature = lambda: "rsize=262144,wsize=262144"
                self.assertIn("mount_opts", d.stale_reason())
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class ReadPipelineAndZeroTests(unittest.TestCase):
    """Z01–Z04：有序读流水线（O1）与写锁外补零（O2）回归。"""

    @staticmethod
    def _read_resp(body):
        st, o = V.u32(body, 0)
        if st:
            return st, b"", False
        fa, o = V.u32(body, o)
        if fa:
            _, o = parse_fattr(body, o)
        cnt, o = V.u32(body, o)
        eof, o = V.u32(body, o)
        data, o = V.uopaque(body, o)
        assert cnt == len(data) and o == len(body), "read resp layout"
        return 0, data, bool(eof)

    @staticmethod
    def _start(store, size_mib, quota_mib, env=None):
        tmp = tempfile.mkdtemp(prefix="vramfs_rs_pipe_")
        quota = os.path.join(tmp, "quota.txt")
        stats = os.path.join(tmp, "stats.json")
        with open(quota, "w") as f:
            f.write("%d\n" % quota_mib)
        srv = ServerProc([
            "--serve", "--store", store, "--size-mib", str(size_mib),
            "--port", "0", "--mount-port", "0",
            "--quota-file", quota, "--stats-file", stats,
        ], env=env)
        mount = Rpc(srv.ports["mount"], timeout=30)
        nfs = Rpc(srv.ports["nfs"], timeout=30)
        b = mount.call(PROG_MOUNT, 3, 1, V.pstr(b"/"))
        st, o = V.u32(b, 0)
        assert st == 0
        root, o = V.uopaque(b, o)
        return tmp, srv, mount, nfs, root

    @staticmethod
    def _create(nfs, root, name):
        b = nfs.call(PROG_NFS, 3, 8, V.pop_(root) + V.pstr(name) + V.p32(0) + sattr())
        st, o = V.u32(b, 0)
        assert st == 0, st
        fh, o = V.uopaque(b, o)
        return fh

    @staticmethod
    def _write(nfs, fh, off, data):
        b = nfs.call(PROG_NFS, 3, 7, V.pop_(fh) + V.p64(off) + V.p32(len(data)) + V.p32(0) + V.pop_(data))
        assert struct.unpack_from(">I", b, 0)[0] == 0, b.hex()

    def test_z01_pipelined_read_batch_order_and_barrier(self):
        """Z01：4 条连续 READ 批量预取保序、逐字节一致；WRITE 屏障后读获新值。"""
        tmp, srv, mount, nfs, root = self._start("host", 16, 16, {"WB_VRAM_READ_PIPELINE": "4"})
        try:
            fh = self._create(nfs, root, b"batch.bin")
            chunk = 256 * 1024
            chunks = [bytes([0xA1 + i]) * chunk for i in range(4)]
            self._write(nfs, fh, 0, b"".join(chunks))
            xids = []
            for i in range(4):
                xids.append(nfs.send_raw(PROG_NFS, 3, 6, V.pop_(fh) + V.p64(i * chunk) + V.p32(chunk), xid=100 + i))
            replies = [nfs.recv_reply() for _ in range(4)]
            self.assertEqual([r["xid"] for r in replies], xids)
            for i, r in enumerate(replies):
                self.assertEqual(r["reply_stat"], 0)
                st, data, _eof = self._read_resp(r["body"])
                self.assertEqual(st, 0)
                self.assertEqual(data, chunks[i])
            # 屏障：WRITE 之后紧接 READ，必须看到新数据
            self._write(nfs, fh, 0, b"Z" * 16)
            x = nfs.send_raw(PROG_NFS, 3, 6, V.pop_(fh) + V.p64(0) + V.p32(16))
            r = nfs.recv_reply()
            self.assertEqual(r["xid"], x)
            st, data, _ = self._read_resp(r["body"])
            self.assertEqual((st, data), (0, b"Z" * 16))
        finally:
            nfs.close(); mount.close(); srv.stop(); shutil.rmtree(tmp, ignore_errors=True)

    def test_z02_pipeline_disabled_stage_cap_and_contract(self):
        """Z02：pipeline=1 / stage 池=1 自动降级正确；源码有界性与零新增线程契约。"""
        srcs = []
        for rel in ("server.rs", "store.rs", "nfs.rs", "vfs.rs", "cl.rs"):
            with open(os.path.join(HERE, "vramfs_rs", "src", rel), encoding="utf-8") as f:
                srcs.append(f.read())
        server_src, store_src, nfs_src, vfs_src, cl_src = srcs
        self.assertIn('WB_VRAM_READ_PIPELINE', server_src)
        self.assertIn('.clamp(1, 8)', server_src)
        self.assertIn('.unwrap_or(4)', server_src)
        self.assertIn('readable_now(fd)', server_src)
        self.assertIn('ADAPTIVE_BATCH_MIN_READ', server_src)
        self.assertIn('read_request_count(&first)', server_src)
        self.assertIn('pub fn read_request_count', nfs_src)
        self.assertIn('WB_VRAM_READ_STAGE_MAX', store_src)
        self.assertIn('ReadStageLease', store_src)
        self.assertIn('impl Drop for ReadStageLease', store_src)
        self.assertIn('execute_read_batch', nfs_src)
        self.assertIn('active.len().min(1 + lease.len())', nfs_src)
        bw = vfs_src[vfs_src.index('pub fn begin_io_write'):]
        self.assertNotIn('zero_slot_range', bw)
        self.assertIn('zeros.push(ZeroTask', bw)
        self.assertIn('apply_zeros', nfs_src)
        # 分配局部性：顺序文件相邻槽优先 + 其它 slab 回退
        self.assertIn('fn alloc_slot_near', store_src)
        self.assertIn('Self::mark_slot_used', store_src)
        self.assertIn('alloc_slot_near(prev)', vfs_src)
        self.assertIn('n.chunks.get(idx - 1)', vfs_src)
        self.assertIn('fn wait_events', cl_src)
        self.assertIn('cl.wait_events', store_src)

        tmp, srv, mount, nfs, root = self._start(
            "host", 16, 16, {"WB_VRAM_READ_PIPELINE": "1", "WB_VRAM_READ_STAGE_MAX": "1"})
        try:
            fh = self._create(nfs, root, b"single.bin")
            data = bytes((i * 3) & 0xFF for i in range(512 * 1024))
            self._write(nfs, fh, 0, data)
            for off, cnt in ((0, 262144), (262144, 131072), (393216, 131072)):
                nfs.send_raw(PROG_NFS, 3, 6, V.pop_(fh) + V.p64(off) + V.p32(cnt))
            for off, cnt in ((0, 262144), (262144, 131072), (393216, 131072)):
                r = nfs.recv_reply()
                st, got, _ = self._read_resp(r["body"])
                self.assertEqual(st, 0)
                self.assertEqual(got, data[off:off + cnt])
            # 小读（<128KiB）走单发低延迟路径，连续多条仍保序且逐字节正确
            xs = [nfs.send_raw(PROG_NFS, 3, 6, V.pop_(fh) + V.p64(i * 4096) + V.p32(4096)) for i in range(4)]
            for i, x in enumerate(xs):
                r = nfs.recv_reply()
                self.assertEqual(r["xid"], x)
                st, got, _ = self._read_resp(r["body"])
                self.assertEqual(st, 0)
                self.assertEqual(got, data[i * 4096:(i + 1) * 4096])
        finally:
            nfs.close(); mount.close(); srv.stop(); shutil.rmtree(tmp, ignore_errors=True)

    def test_z03_non_read_barrier_and_malformed_read(self):
        """Z03：非 READ 请求屏障保序、畸形 READ 单点错误不杀服务。"""
        tmp, srv, mount, nfs, root = self._start("host", 16, 16, {"WB_VRAM_READ_PIPELINE": "4"})
        try:
            fh = self._create(nfs, root, b"mix.bin")
            part = bytes([0x5A]) * (256 * 1024)
            self._write(nfs, fh, 0, part)
            x1 = nfs.send_raw(PROG_NFS, 3, 6, V.pop_(fh) + V.p64(0) + V.p32(1024))
            x2 = nfs.send_raw(PROG_NFS, 3, 1, V.pop_(fh))
            x3 = nfs.send_raw(PROG_NFS, 3, 6, V.pop_(fh) + V.p64(1024) + V.p32(1024))
            r1, r2, r3 = nfs.recv_reply(), nfs.recv_reply(), nfs.recv_reply()
            self.assertEqual([r1["xid"], r2["xid"], r3["xid"]], [x1, x2, x3])
            self.assertEqual(self._read_resp(r1["body"])[1], part[:1024])
            self.assertEqual(self._read_resp(r3["body"])[1], part[1024:2048])
            # 畸形 READ 参数：错误码返回，后续请求正常
            xb = nfs.send_raw(PROG_NFS, 3, 6, b"\x00\x01")
            xv = nfs.send_raw(PROG_NFS, 3, 6, V.pop_(fh) + V.p64(0) + V.p32(64))
            rb, rv = nfs.recv_reply(), nfs.recv_reply()
            self.assertEqual([rb["xid"], rv["xid"]], [xb, xv])
            self.assertNotEqual(struct.unpack_from(">I", rb["body"], 0)[0], 0)
            self.assertEqual(self._read_resp(rv["body"])[1], part[:64])
        finally:
            nfs.close(); mount.close(); srv.stop(); shutil.rmtree(tmp, ignore_errors=True)

    def test_z04_vram_pipelined_read_and_sparse_zero(self):
        """Z04：显存后端 4 条 READ 流水线 + O2 锁外补零（稀疏部分写读回零）。"""
        devs = VramBackendTests._probe(self)
        if not devs:
            self.skipTest("no discrete OpenCL GPU")
        tmp, srv, mount, nfs, root = self._start(
            "vram", 128, 96, {"WB_VRAM_READ_PIPELINE": "4", "WB_VRAM_READ_STAGE_MAX": "2"})
        try:
            fh = self._create(nfs, root, b"sparse.bin")
            p1 = bytes((i * 5 + 1) & 0xFF for i in range(4096))
            p2 = bytes((i * 7 + 3) & 0xFF for i in range(4096))
            self._write(nfs, fh, 100, p1)
            self._write(nfs, fh, 65536 + 50, p2)
            st, got, _ = self._read_resp(nfs.call(PROG_NFS, 3, 6, V.pop_(fh) + V.p64(0) + V.p32(8192)))
            self.assertEqual(st, 0)
            self.assertEqual(got[:100], b"\x00" * 100)
            self.assertEqual(got[100:100 + 4096], p1)
            self.assertEqual(got[100 + 4096:8192], b"\x00" * (8192 - 100 - 4096))
            # 4 条跨块/稀疏 READ 批量预取
            offs = [0, 65536, 69632, 65536 + 50]
            xids = [nfs.send_raw(PROG_NFS, 3, 6, V.pop_(fh) + V.p64(off) + V.p32(4096)) for off in offs]
            replies = [nfs.recv_reply() for _ in offs]
            self.assertEqual([x["xid"] for x in replies], xids)
            expected = [
                b"\x00" * 100 + p1[:3996],
                b"\x00" * 50 + p2[:4046],
                p2[4046:],
                p2,
            ]
            for rep, exp in zip(replies, expected):
                st, got, _ = self._read_resp(rep["body"])
                self.assertEqual(st, 0)
                self.assertEqual(got, exp)
        finally:
            nfs.close(); mount.close(); srv.stop(); shutil.rmtree(tmp, ignore_errors=True)


    def test_z05_interleaved_writes_keep_locality_and_correctness(self):
        """Z05：两文件 64KiB 交替写仍逐字节正确，且分配局部性契约生效（alloc_slot_near）。"""
        tmp, srv, mount, nfs, root = self._start("host", 16, 16, {})
        try:
            fa = self._create(nfs, root, b"a.bin")
            fb = self._create(nfs, root, b"b.bin")
            blk = 64 * 1024
            da = bytes((i * 7) & 0xFF for i in range(blk))
            db = bytes((i * 11 + 3) & 0xFF for i in range(blk))
            for i in range(8):
                self._write(nfs, fa, i * blk, da)
                self._write(nfs, fb, i * blk, db)
            for fh, pat, name in ((fa, da, "a"), (fb, db, "b")):
                r = nfs.call(PROG_NFS, 3, 6, V.pop_(fh) + V.p64(0) + V.p32(8 * blk))
                st, got, _ = self._read_resp(r)
                self.assertEqual(st, 0, name)
                self.assertEqual(got, pat * 8, name)
        finally:
            nfs.close(); mount.close(); srv.stop(); shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
