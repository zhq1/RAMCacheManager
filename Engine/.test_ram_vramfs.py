#!/usr/bin/env python3
"""VRAM/NFSv3 用户态服务协议层逐项回归（HostStore，无 GPU 也可在 CI 运行）。"""
import importlib.util
import os
import struct
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class VramfsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.v = load("wb_vramfs_test", ".ram_vramfs.py")

    def setUp(self):
        self.store = self.v.HostStore(max_bytes=16 << 20)
        self.vfs = self.v.Vfs(self.store)
        self.h = self.v.NfsHandler(self.vfs)
        self.srv = self.v.TcpRpcServer(self.h, 0, 0)
        self.np = self.srv.nfs_port
        self.mp = self.srv.mount_port

    def tearDown(self):
        self.srv.close()
        self.store.close()

    # --- helpers ---
    def nfs(self, proc, args=b""):
        return self.v.rpc_call(self.np, self.v.PROG_NFS, 3, proc, args)

    def mount_mnt(self):
        body = self.v.rpc_call(self.mp, self.v.PROG_MOUNT, 3, 1, self.v.pstr(b"/"))
        st, o = self.v.u32(body, 0)
        self.assertEqual(st, 0)
        fh, o = self.v.uopaque(body, o)
        return fh, body, o

    def mkdir(self, pfh, name, mode=0o755):
        sattr = self.v.p32(1) + self.v.p32(mode) + self.v.p32(0) * 5
        body = self.nfs(9, self.v.pop_(pfh) + self.v.pstr(name) + sattr)
        st, o = self.v.u32(body, 0)
        self.assertEqual(st, 0, "MKDIR %r -> %d" % (name, st))
        # RFC 1813：MKDIR3resok.obj 是裸 nfs_fh3（无 present 布尔）
        cfh, o = self.v.uopaque(body, o)
        return cfh

    def create(self, pfh, name, mode=0o644):
        sattr = self.v.p32(1) + self.v.p32(mode) + self.v.p32(0) * 5
        body = self.nfs(8, self.v.pop_(pfh) + self.v.pstr(name) + self.v.p32(0) + sattr)
        st, o = self.v.u32(body, 0)
        self.assertEqual(st, 0, "CREATE %r -> %d" % (name, st))
        # RFC 1813：CREATE3resok.obj 是裸 nfs_fh3（无 present 布尔）
        return self.v.uopaque(body, o)[0]

    def lookup(self, pfh, name):
        return self.nfs(3, self.v.pop_(pfh) + self.v.pstr(name))

    def write(self, fh, off, data):
        return self.nfs(7, self.v.pop_(fh) + self.v.p64(off) + self.v.p32(len(data))
                        + self.v.p32(0) + self.v.pop_(data))

    def read(self, fh, off, count):
        return self.nfs(6, self.v.pop_(fh) + self.v.p64(off) + self.v.p32(count))

    def readdir(self, fh, cookie=0, count=4096, plus=False):
        if plus:
            args = self.v.pop_(fh) + self.v.p64(cookie) + b"\0" * 8 + self.v.p32(16384) + self.v.p32(count)
            body = self.nfs(17, args)
        else:
            args = self.v.pop_(fh) + self.v.p64(cookie) + b"\0" * 8 + self.v.p32(count)
            body = self.nfs(16, args)
        return body

    # --- V01 自检 ---
    def test_v01_selftest_host_store_passes(self):
        st = self.v.HostStore(max_bytes=64 << 20)
        try:
            res = self.v.selftest(st)
            self.assertTrue(res["ok"])
            self.assertEqual(st.used_bytes, 0)
        finally:
            st.close()

    # --- V02 多目录项 READDIR/READDIRPLUS 链表编码 ---
    def test_v02_readdir_multi_entry_chain_no_shift(self):
        fh, _, _ = self.mount_mnt()
        for n in (b"alpha", b"mid", b"zeta"):
            self.create(fh, n)
        for plus in (False, True):
            body = self.readdir(fh, plus=plus)
            st, ents, eof = self.v.decode_readdir(body, plus)
            self.assertEqual(st, 0)
            self.assertTrue(eof)
            self.assertEqual([e[1] for e in ents], [b"alpha", b"mid", b"zeta"])
            self.assertEqual([e[2] for e in ents], [1, 2, 3])
            self.assertEqual(len({e[0] for e in ents}), 3)
        # 原始编码检查：entries present(1) + entry1 + next(1) + entry2 ... + next(0) + eof(1)
        body = self.readdir(fh, plus=False)
        o = 4 + 4 + 84 + 8
        head, o = self.v.u32(body, o)
        self.assertEqual(head, 1)
        fid1, o = self.v.u64(body, o)
        name1, o = self.v.uopaque(body, o)
        cookie1, o = self.v.u64(body, o)
        self.assertEqual((fid1, name1, cookie1), (2, b"alpha", 1))
        nxt, o = self.v.u32(body, o)
        self.assertEqual(nxt, 1)
        fid2, o = self.v.u64(body, o)
        self.assertEqual(fid2, 3)

    # --- V03 LOOKUP 成功回复 object 必须是裸 fh（无 present 布尔） ---
    def test_v03_lookup_reply_object_is_bare_fh(self):
        root, _, _ = self.mount_mnt()
        cfh = self.mkdir(root, b"dir")
        body = self.lookup(root, b"dir")
        st = struct.unpack_from(">I", body, 0)[0]
        self.assertEqual(st, 0)
        # 紧跟状态字的就是 opaque 长度 8（若误加 post_op_fh3 前缀这里会是 1）
        self.assertEqual(struct.unpack_from(">I", body, 4)[0], 8)
        ofh, o = self.v.uopaque(body, 4)
        self.assertEqual(ofh, cfh)
        fa, o = self.v.u32(body, o)
        self.assertEqual(fa, 1)
        o += 84
        da, o = self.v.u32(body, o)
        self.assertEqual(da, 1)
        self.assertEqual(o + 84, len(body))
        # 不存在：NOENT + 仅父目录属性
        miss = self.lookup(root, b"nope")
        self.assertEqual(struct.unpack_from(">I", miss, 0)[0], self.v.NFSERR_NOENT)
        self.assertEqual(len(miss), 4 + 4 + 84)

    # --- V04 SETATTR（utime/chmod）返回状态 0，不能崩连接 ---
    def test_v04_setattr_utime_chmod_returns_status0(self):
        root, _, _ = self.mount_mnt()
        fh = self.create(root, b"t.txt")
        # 只改 mode（0600）
        body = self.nfs(2, self.v.pop_(fh) + self.v.p32(1) + self.v.p32(0o600)
                        + self.v.p32(0) * 3 + self.v.p32(0) + self.v.p32(0)
                        + self.v.p32(0) + self.v.p32(0))
        st = struct.unpack_from(">I", body, 0)[0]
        self.assertEqual(st, 0)
        # 改 mtime/atime 为固定值（SET_TO_CLIENT_TIME=2）
        mt, at = 1700000100, 1700000000
        args = (self.v.pop_(fh) + self.v.p32(0) + self.v.p32(0) + self.v.p32(0) + self.v.p32(0)
                + self.v.p32(2) + self.v.p32(at) + self.v.p32(0)
                + self.v.p32(2) + self.v.p32(mt) + self.v.p32(0) + self.v.p32(0))
        body = self.nfs(2, args)
        self.assertEqual(struct.unpack_from(">I", body, 0)[0], 0)
        ga = self.nfs(1, self.v.pop_(fh))
        self.assertEqual(struct.unpack_from(">I", ga, 0)[0], 0)
        # GETATTR3resok: status(4) + fattr3(84)，无 post_op_attr 布尔
        mode = struct.unpack_from(">I", ga, 4 + 4)[0]
        self.assertEqual(mode, 0o600)
        mt_sec = struct.unpack_from(">I", ga, 4 + 68)[0]
        at_sec = struct.unpack_from(">I", ga, 4 + 60)[0]
        self.assertEqual((at_sec, mt_sec), (at, mt))
        # 再写文件确认连接存活
        w = self.write(fh, 0, b"ok")
        self.assertEqual(struct.unpack_from(">I", w, 0)[0], 0)

    # --- V05 多级目录 + 非空目录错误码 ---
    def test_v05_nested_directory_and_mkdir_reply(self):
        root, _, _ = self.mount_mnt()
        afh = self.mkdir(root, b"a")
        bfh = self.mkdir(afh, b"b")
        cfh = self.mkdir(bfh, b"c")
        self.assertNotEqual(len({root, afh, bfh, cfh}), 1)
        names = [e[1] for e in self.v.decode_readdir(self.readdir(cfh), False)[1]]
        self.assertEqual(names, [])
        # RMDIR 非空目录 -> NOTEMPTY
        body = self.nfs(13, self.v.pop_(afh) + self.v.pstr(b"b"))
        self.assertEqual(struct.unpack_from(">I", body, 0)[0], self.v.NFSERR_NOTEMPTY)
        # 删除空目录成功
        body = self.nfs(13, self.v.pop_(bfh) + self.v.pstr(b"c"))
        self.assertEqual(struct.unpack_from(">I", body, 0)[0], 0)
        body = self.nfs(13, self.v.pop_(afh) + self.v.pstr(b"b"))
        self.assertEqual(struct.unpack_from(">I", body, 0)[0], 0)

    # --- V06 READDIR 小缓冲分页（cookie 续读） ---
    def test_v06_readdir_pagination_by_cookie(self):
        root, _, _ = self.mount_mnt()
        want = [b"f%02d" % i for i in range(12)]
        for n in want:
            self.create(root, n)
        seen = []
        cookie = 0
        pages = 0
        while True:
            pages += 1
            self.assertLess(pages, 30, "分页未收敛")
            body = self.readdir(root, cookie=cookie, count=180)
            st, ents, eof = self.v.decode_readdir(body, False)
            self.assertEqual(st, 0)
            for fid, name, ck in ents:
                self.assertEqual(ck, cookie + 1)
                cookie = ck
                seen.append(name)
            if eof:
                break
        self.assertEqual(seen, want)
        self.assertGreaterEqual(pages, 2)

    # --- V07 RENAME 覆盖 + REMOVE/RMDIR 错误码 ---
    def test_v07_rename_overwrite_and_remove_errors(self):
        root, _, _ = self.mount_mnt()
        a = self.create(root, b"a.txt")
        self.write(a, 0, b"old-data")
        b = self.create(root, b"b.txt")
        self.write(b, 0, b"new-data-longer")
        body = self.nfs(14, self.v.pop_(root) + self.v.pstr(b"a.txt")
                        + self.v.pop_(root) + self.v.pstr(b"b.txt"))
        self.assertEqual(struct.unpack_from(">I", body, 0)[0], 0)
        names = [e[1] for e in self.v.decode_readdir(self.readdir(root), False)[1]]
        self.assertEqual(names, [b"b.txt"])
        # REMOVE 目录 -> ISDIR；RMDIR 文件 -> NOTDIR；REMOVE 缺失 -> NOENT
        dfh = self.mkdir(root, b"d")
        body = self.nfs(12, self.v.pop_(root) + self.v.pstr(b"d"))
        self.assertEqual(struct.unpack_from(">I", body, 0)[0], self.v.NFSERR_ISDIR)
        body = self.nfs(13, self.v.pop_(root) + self.v.pstr(b"b.txt"))
        self.assertEqual(struct.unpack_from(">I", body, 0)[0], self.v.NFSERR_NOTDIR)
        body = self.nfs(12, self.v.pop_(root) + self.v.pstr(b"ghost"))
        self.assertEqual(struct.unpack_from(">I", body, 0)[0], self.v.NFSERR_NOENT)
        body = self.nfs(13, self.v.pop_(dfh) + self.v.pstr(b"d"))  # 用父 fh 才能删
        self.assertEqual(struct.unpack_from(">I", body, 0)[0], self.v.NFSERR_NOENT)

    # --- V08 符号链接 ---
    def test_v08_symlink_and_readlink(self):
        root, _, _ = self.mount_mnt()
        target = b"../some/where"
        sattr = self.v.p32(0) * 6
        body = self.nfs(10, self.v.pop_(root) + self.v.pstr(b"ln")
                        + sattr + self.v.pstr(target))
        st, o = self.v.u32(body, 0)
        self.assertEqual(st, 0)
        # SYMLINK3resok.obj 是裸 nfs_fh3（无 present 布尔；READDIRPLUS 才用 post_op_fh3）
        cfh, o = self.v.uopaque(body, o)
        body = self.lookup(root, b"ln")
        self.assertEqual(struct.unpack_from(">I", body, 0)[0], 0)
        lfh, o = self.v.uopaque(body, 4)
        rl = self.nfs(5, self.v.pop_(lfh))
        self.assertEqual(struct.unpack_from(">I", rl, 0)[0], 0)
        fa, o = self.v.u32(rl, 4)
        self.assertEqual(fa, 1)
        o += 84
        tgt, o = self.v.uopaque(rl, o)
        self.assertEqual(tgt, target)
        g = self.nfs(1, self.v.pop_(lfh))
        ftype = struct.unpack_from(">I", g, 4)[0]
        self.assertEqual(ftype, 5)
        # READLINK 普通文件 -> INVAL
        f = self.create(root, b"plain")
        rl = self.nfs(5, self.v.pop_(f))
        self.assertEqual(struct.unpack_from(">I", rl, 0)[0], self.v.NFSERR_INVAL)

    # --- V09 非法名 / 配额耗尽映射 NOSPC ---
    def test_v09_bad_name_and_quota_nospc(self):
        root, _, _ = self.mount_mnt()
        sattr = self.v.p32(1) + self.v.p32(0o644) + self.v.p32(0) * 5
        for bad in (b"a/b", b".", b"..", b"x\x00y"):
            body = self.nfs(8, self.v.pop_(root) + self.v.pstr(bad) + self.v.p32(0) + sattr)
            self.assertEqual(struct.unpack_from(">I", body, 0)[0], self.v.NFSERR_INVAL, bad)
        # 配额 2 块：写 3MiB 必须 NOSPC，不崩溃
        st2 = self.v.HostStore(max_bytes=2 << 20)
        try:
            vfs = self.v.Vfs(st2)
            srv = self.v.TcpRpcServer(self.v.NfsHandler(vfs), 0, 0)
            try:
                body = self.v.rpc_call(srv.mount_port, self.v.PROG_MOUNT, 3, 1, self.v.pstr(b"/"))
                fh, o = self.v.uopaque(body, 4)
                sattr = self.v.p32(1) + self.v.p32(0o644) + self.v.p32(0) * 5
                body = self.v.rpc_call(srv.nfs_port, self.v.PROG_NFS, 3, 8,
                                       self.v.pop_(fh) + self.v.pstr(b"big") + self.v.p32(0) + sattr)
                self.assertEqual(struct.unpack_from(">I", body, 0)[0], 0)
                # CREATE3resok.obj 为裸 nfs_fh3，紧跟状态字（offset 4）
                ffh, o = self.v.uopaque(body, 4)
                payload = b"q" * (3 << 20)
                body = self.v.rpc_call(srv.nfs_port, self.v.PROG_NFS, 3, 7,
                                       self.v.pop_(ffh) + self.v.p64(0) + self.v.p32(len(payload))
                                       + self.v.p32(0) + self.v.pop_(payload))
                self.assertEqual(struct.unpack_from(">I", body, 0)[0], self.v.NFSERR_NOSPC)
            finally:
                srv.close()
        finally:
            st2.close()

    # --- V10 处理异常兜底回 IO 错误而非断连挂死 ---
    def test_v10_handler_exception_returns_io_not_hang(self):
        class Boom(object):
            def handle(self, prog, vers, proc, args):
                raise RuntimeError("boom")

        srv = self.v.TcpRpcServer(Boom(), 0, 0)
        try:
            body = self.v.rpc_call(srv.nfs_port, self.v.PROG_NFS, 3, 1, b"", timeout=5)
            self.assertEqual(struct.unpack_from(">I", body, 0)[0], self.v.NFSERR_IO)
        finally:
            srv.close()

    # --- V11 MOUNT 回复与 FSSTAT/FSINFO/PATHCONF 长度 ---
    def test_v11_mount_and_fsinfo_layout(self):
        fh, body, o = self.mount_mnt()
        self.assertEqual(len(fh), 8)
        n, o = self.v.u32(body, o)
        self.assertEqual(n, 2)
        flavors = struct.unpack_from(">II", body, o)
        self.assertEqual(flavors, (0, 1))
        st = self.nfs(18, self.v.pop_(fh))
        self.assertEqual(struct.unpack_from(">I", st, 0)[0], 0)
        # status4 + post_attr(4+84) + 6*u64 + u32
        self.assertEqual(len(st), 4 + 88 + 48 + 4)
        fi = self.nfs(19, self.v.pop_(fh))
        self.assertEqual(len(fi), 4 + 88 + 7 * 4 + 8 + 8 + 4)
        # FSINFO 最大传输默认 256KiB（不再受 64KiB chunk 限制）
        vals = struct.unpack_from(">7I", fi, 4 + 88)
        self.assertEqual(vals[:6], (262144, 262144, 4096, 262144, 262144, 4096))
        self.assertEqual(vals[6], 16384)
        pc = self.nfs(20, self.v.pop_(fh))
        self.assertEqual(len(pc), 4 + 88 + 24)
        # NFS NULL
        self.assertEqual(self.nfs(0), b"")
        # COMMIT
        cfh = self.create(fh, b"c.txt")
        cm = self.nfs(21, self.v.pop_(cfh) + self.v.p64(0) + self.v.p32(0))
        self.assertEqual(struct.unpack_from(">I", cm, 0)[0], 0)
        self.assertEqual(len(cm), 4 + 92 + 8)  # status + wcc(pre bool+post attr) + verf

    # --- V12 池复用与空间回收 ---
    def test_v12_store_pool_accounting_and_reuse(self):
        root, _, _ = self.mount_mnt()
        fh = self.create(root, b"x.bin")
        data = b"Z" * (1 << 20)
        self.assertEqual(struct.unpack_from(">I", self.write(fh, 0, data), 0)[0], 0)
        self.assertEqual(self.store.used_bytes, 1 << 20)
        body = self.read(fh, 0, 4096)
        st, o = self.v.u32(body, 0)
        self.assertEqual(st, 0)
        o += 4 + 84
        cnt, o = self.v.u32(body, o)
        o += 4
        got, o = self.v.uopaque(body, o)
        self.assertEqual(cnt, 4096)
        self.assertEqual(got, b"Z" * 4096)
        body = self.nfs(12, self.v.pop_(root) + self.v.pstr(b"x.bin"))
        self.assertEqual(struct.unpack_from(">I", body, 0)[0], 0)
        self.assertEqual(self.store.used_bytes, 0)
        # 释放语义：删除即释放底层块（显存 clReleaseMemObject / 主机块删除），不做常驻池化占用
        self.assertEqual(len(self.store._bufs), 0)
        f2 = self.create(root, b"y.bin")
        self.write(f2, 0, data)
        self.assertEqual(len(self.store._bufs), 1)
        self.assertEqual(self.store.used_bytes, 1 << 20)
        body = self.read(f2, 0, 4)
        st, o = self.v.u32(body, 0)
        o += 4 + 84
        cnt, o = self.v.u32(body, o)
        o += 4
        got, o = self.v.uopaque(body, o)
        self.assertEqual((st, cnt, got), (0, 4, b"Z" * 4))

    # --- V13 删除/截断释放块 ---
    def test_v13_truncate_and_unlink_free_chunks(self):
        root, _, _ = self.mount_mnt()
        fh = self.create(root, b"z.bin")
        self.write(fh, 0, b"a" * (2 << 20))
        self.assertEqual(self.store.used_bytes, 2 << 20)
        # SETATTR size=0
        args = (self.v.pop_(fh) + self.v.p32(0) + self.v.p32(0) + self.v.p32(0)
                + self.v.p32(1) + self.v.p64(0) + self.v.p32(0) + self.v.p32(0)
                + self.v.p32(0) + self.v.p32(0))
        body = self.nfs(2, args)
        self.assertEqual(struct.unpack_from(">I", body, 0)[0], 0)
        self.assertEqual(self.store.used_bytes, 0)

    # --- V14 错误参数不崩溃 ---
    def test_v14_malformed_args_return_inval(self):
        r = self.nfs(3, b"\x00\x00\x00\x08\x00\x00\x00")  # 截断的 LOOKUP
        self.assertEqual(struct.unpack_from(">I", r, 0)[0], self.v.NFSERR_INVAL)
        r = self.nfs(99, b"")
        self.assertEqual(struct.unpack_from(">I", r, 0)[0], self.v.NFSERR_NOTSUPP)
        # 程序号/版本错误
        body = self.v.rpc_call(self.np, 123456, 3, 0)
        self.assertEqual(body, b"")  # PROG_UNAVAIL accept_stat=1 无 body

    # --- V15 回归：空分片回复不得误关连接 ---
    def test_v15_zero_length_reply_part_keeps_connection_alive(self):
        """NFS NULL 回复 body 为空（分段发送含 0 长分片），同连接后续 RPC 必须仍可用。"""
        import socket as _socket
        import time as _time
        s = _socket.create_connection(("127.0.0.1", self.np), timeout=3)
        try:
            def one(xid, proc, args=b""):
                msg = (struct.pack(">6I", xid, 0, 2, self.v.PROG_NFS, 3, proc)
                       + b"\0" * 16 + args)
                s.sendall(struct.pack(">I", 0x80000000 | len(msg)) + msg)
                hdr = b""
                while len(hdr) < 4:
                    c = s.recv(4 - len(hdr))
                    self.assertTrue(c, "server closed connection after xid=%d" % xid)
                    hdr += c
                n = struct.unpack(">I", hdr)[0] & 0x7FFFFFFF
                data = b""
                while len(data) < n:
                    c = s.recv(n - len(data))
                    self.assertTrue(c, "server closed connection mid-reply xid=%d" % xid)
                    data += c
                return data
            r1 = one(101, 0)
            self.assertEqual(len(r1), 24)  # RPC 头，NULL body 为空
            _time.sleep(0.05)  # 给服务端机会暴露 sendmsg(空 iov) 误关连接
            r2 = one(102, 1, self.v.pop_(struct.pack(">Q", 1)))  # GETATTR root
            self.assertEqual(struct.unpack_from(">I", r2, 24)[0], 0)
            r3 = one(103, 16, self.v.pop_(struct.pack(">Q", 1)) + self.v.p64(0)
                     + b"\0" * 8 + self.v.p32(4096))  # READDIR 多分片回复后连接仍活
            self.assertEqual(struct.unpack_from(">I", r3, 24)[0], 0)
        finally:
            s.close()

    # --- V16 动态配额：扩容/缩容不卸载，缩容不低于已用块 ---
    def test_v16_set_quota_grow_shrink_clamped_to_used_and_hard_limit(self):
        st = self.v.HostStore(max_bytes=8 << 20)
        try:
            idxs = [st.alloc() for _ in range(6)]  # 6 MiB 已用
            self.assertEqual(st.set_quota(4 << 20), 6 << 20)   # 不能低于已占用
            self.assertEqual(st.max_bytes, 6 << 20)
            self.assertEqual(st.set_quota(2 << 20), 6 << 20)
            self.assertEqual(st.set_quota(7 << 20), 7 << 20)   # 扩容
            self.assertEqual(st.set_quota(32 << 20), 8 << 20)  # 不超过设备硬上限
            for i in idxs:
                st.free(i)
            self.assertEqual(st.used_bytes, 0)
            self.assertEqual(len(st._bufs), 0)
            self.assertEqual(st.set_quota(4 << 20), 4 << 20)   # 释放后可缩容
            self.assertEqual(st.max_chunks, 4)
        finally:
            st.close()

    # --- V17 实时统计：读写计数/字节/速率字段完整，配额字段随 set_quota 变化 ---
    def test_v17_stats_snapshot_reports_usage_counters_and_rates(self):
        import time as _time
        root, _, _ = self.mount_mnt()
        fh = self.create(root, b"stat.bin")
        payload = b"S" * (256 << 10)
        self.assertEqual(struct.unpack_from(">I", self.write(fh, 0, payload), 0)[0], 0)
        r = self.read(fh, 0, 4096)
        st, o = self.v.u32(r, 0)
        self.assertEqual(st, 0)
        self.store.set_quota(12 << 20)
        snap = self.v.stats_snapshot(self.store, self.vfs, self.srv, _time.time() - 2.0,
                                     [_time.time() - 1.0, 0, 0])
        self.assertEqual(snap["kind"], "host")
        self.assertEqual(snap["quota_mib"], 12.0)
        self.assertEqual(snap["hard_limit_mib"], 16.0)
        self.assertEqual(snap["used_mib"], 1.0)  # 按 1MiB 块分配
        self.assertEqual(snap["allocated_chunks"], 1)
        self.assertEqual(snap["writes"], 1)
        self.assertEqual(snap["write_bytes"], 256 << 10)
        self.assertEqual(snap["reads"], 1)
        self.assertEqual(snap["read_bytes"], 4096)
        self.assertGreater(snap["write_bps"], 0)
        self.assertGreater(snap["read_bps"], 0)
        self.assertEqual(snap["ports"]["nfs"], self.np)
        self.assertGreaterEqual(snap["files"], 2)

    # --- V18 自动容量学习：扩容、封顶、持续低占用缩容、样本上限 ---
    def test_v18_auto_quota_plan_grow_cap_shrink_and_sample_window(self):
        dm = load("wb_vramfs_daemon_test", ".ram_vramfs_daemon.py")
        # 64MiB 配额、占用 60MiB（>=85%）→ 立即扩容（used*1.5+32=122 → 128MiB）
        q, st = dm.plan_auto({}, 60.0, 64, 460, 1000.0)
        self.assertEqual(q, 128)
        self.assertEqual(st["p90_mib"], 60.0)
        # 继续高占用 → 不允许超过设备硬上限
        q2, st2 = dm.plan_auto(st, 400.0, q, 460, 1002.0)
        self.assertEqual(q2, 460)
        # 低占用首次只记 low_since，不立即缩
        low = {"samples": [10.0], "peak_mib": 10.0, "quota_mib": 256, "low_since": 0.0}
        q3, st3 = dm.plan_auto(low, 10.0, 256, 460, 2000.0)
        self.assertEqual(q3, 256)
        self.assertEqual(st3["low_since"], 2000.0)
        # 持续低占用 >=30s → 缩到学习目标（p90≈10 → base=64）
        q4, st4 = dm.plan_auto(st3, 10.0, 256, 460, 2031.0)
        self.assertEqual(q4, 64)
        self.assertGreaterEqual(st4["low_since"], 2031.0)
        # 中等占用不扩容不缩容，且清零 low_since
        mid = {"samples": [10.0], "peak_mib": 10.0, "quota_mib": 128, "low_since": 123.0}
        q5, st5 = dm.plan_auto(mid, 50.0, 128, 460, 3000.0)
        self.assertEqual(q5, 128)
        self.assertEqual(st5["low_since"], 0.0)
        # 样本窗口 ≤288
        big = {"samples": [1.0] * 400}
        q6, st6 = dm.plan_auto(big, 2.0, 128, 460, 4000.0)
        self.assertEqual(len(st6["samples"]), dm.AUTO_MAX_SAMPLES)
        self.assertEqual(q6, 128)

        # 历史高占用样本（p90 高）也不得阻止空闲 30s 后的缩容
        hist = {"samples": [120.0] * 200, "peak_mib": 120.0, "quota_mib": 224, "low_since": 0.0}
        q_hi, st_hi = dm.plan_auto(hist, 0.0, 224, 460, 6000.0, sample=False)
        self.assertEqual(q_hi, 224)  # 第一次仅开始计时
        self.assertEqual(st_hi["low_since"], 6000.0)
        q_lo, st_lo = dm.plan_auto(st_hi, 0.0, 224, 460, 6031.0, sample=False)
        self.assertEqual(q_lo, dm.AUTO_MIN_MIB)
        self.assertEqual(st_lo["p90_mib"], 120.0)  # 学习 p90 仍保留用于参考

        # 手动/上限边界：hard < 64 时也不得返回低于 64 的非法值
        q7, _ = dm.plan_auto({}, 10.0, 32, 32, 5000.0)
        self.assertGreaterEqual(q7, dm.AUTO_MIN_MIB)

    def test_v19_chunk_zero_skip_only_on_full_overwrite(self):
        """新块整块覆盖可跳过清零（写提速），但部分写/稀疏读仍必须读到 0。
        FakeStore 模拟未清零显存块（zero=False 用 0xFF 污染），逐实例验证 4 种写入路径。"""
        v = self.v

        class FakeStore(object):
            def __init__(self, cb):
                self.cb = cb
                self.chunk_bytes = cb
                self.blocks = {}
                self.zero_calls = []   # [(idx, zero_bool)]
                self.n = 0

            def alloc(self, zero=True):
                i = self.n
                self.n += 1
                self.zero_calls.append((i, zero))
                self.blocks[i] = bytearray(self.cb) if zero else bytearray(b"\xff" * self.cb)
                return i

            def free(self, i):
                self.blocks.pop(i, None)

            def write(self, idx, off, data):
                b = self.blocks[idx]
                b[off:off + len(data)] = bytes(data)

            def read(self, idx, off, length):
                return bytearray(self.blocks[idx][off:off + length])

            @property
            def used_bytes(self):
                return len(self.blocks) * self.cb

        fs = FakeStore(1024)
        vfs = v.Vfs(fs)
        root = vfs.nodes[1]
        full = bytes(range(256)) * 4  # 1024B
        # 路径 1：从块首整块覆盖 → 跳过清零，两次 1KiB 写均 zero=False
        n1 = vfs.create(root, b"full.bin", "file", 0o644)
        vfs.write(n1, 0, full + full)
        self.assertEqual([z for _, z in fs.zero_calls], [False, False])
        self.assertEqual(vfs.read(n1, 0, 2048), bytearray(full + full))
        # 路径 2：从块首部分写（512B）→ 必须清零，剩余 512B 仍为 0 而非 0xFF
        fs.zero_calls.clear()
        n2 = vfs.create(root, b"part.bin", "file", 0o644)
        vfs.write(n2, 0, full[:512])
        self.assertEqual(fs.zero_calls, [(2, True)])
        vfs.truncate(n2, 1024)  # 扩到整块但未写 512..1023：尾部空洞必须为 0
        rd = vfs.read(n2, 0, 1024)
        self.assertEqual(rd[:512], bytearray(full[:512]))
        self.assertEqual(rd[512:], bytearray(512))
        # 路径 3：非块首对齐跨块写（第 2 块从 0 开始但只写 256B）→ 两块都清零
        fs.zero_calls.clear()
        n3 = vfs.create(root, b"cross.bin", "file", 0o644)
        vfs.write(n3, 512, full[:768])
        # 首块 coff=512 不对齐块首 → 清零；第二块只写 256B（< 整块）→ 也清零
        self.assertEqual(fs.zero_calls, [(3, True), (4, True)])
        self.assertEqual(bytes(vfs.read(n3, 0, 512)), b"\0" * 512)
        vfs.truncate(n3, 2048)
        tail = bytes(vfs.read(n3, 1024, 1024))
        self.assertEqual(tail[:256], full[512:768])
        self.assertEqual(tail[256:], b"\0" * 768)
        # 路径 4：覆盖已有块 → 不重新 alloc，zero_calls 不变
        fs.zero_calls.clear()
        vfs.write(n1, 0, full)
        self.assertEqual(fs.zero_calls, [])

    def test_v20_socket_buffers_and_read_fast_path_contract(self):
        """1MiB NFS 回复依赖 4MiB 套接字缓冲；读路径单块直返且不破坏尾部 0。"""
        src = open(os.path.join(HERE, ".ram_vramfs.py"), encoding="utf-8").read()
        self.assertIn("SOCK_BUF = 4 << 20", src)
        self.assertIn("socket.SO_SNDBUF, socket.SO_RCVBUF", src)
        # 单块直返分支必须保留多块预分配分支，避免只优化首个/单块而丢稀疏 0
        rd = src.split("def read(self, n, off, count):", 1)[1].split("def write(self, n, off, data):", 1)[0]
        for marker in ("单块读", "out = bytearray(total)", "out[pos_out:pos_out + take] = b\"\\0\" * take"):
            self.assertIn(marker, rd, marker)

    def test_v19_discrete_gpu_only_and_hard_limit_by_device_vram(self):
        """核显/统一内存 GPU 一律排除；硬上限按独显显存×可用比例（不再被单次 max_alloc×0.9 卡在 460 MiB）。"""
        v = self.v
        self.assertTrue(v.is_integrated_device("Intel Iris Pro"))
        self.assertTrue(v.is_integrated_device("Iris Pro"))
        self.assertTrue(v.is_integrated_device("Apple M1"))
        self.assertTrue(v.is_integrated_device("Intel HD Graphics 5000"))
        self.assertFalse(v.is_integrated_device("AMD Radeon R9 M370X Compute Engine"))
        devs = [
            {"name": "Intel Iris Pro", "global": 1536 << 20, "max_alloc": 384 << 20},
            {"name": "AMD Radeon R9 M370X Compute Engine", "global": 2048 << 20, "max_alloc": 512 << 20},
        ]
        pick = v.discrete_devices(devs)
        self.assertEqual([d["name"] for d in pick], ["AMD Radeon R9 M370X Compute Engine"])
        self.assertEqual(v.discrete_devices([devs[0]]), [])
        src = open(os.path.join(HERE, ".ram_vramfs.py"), encoding="utf-8").read()
        self.assertIn("devs = discrete_devices(self.cl.gpu_devices())", src)
        self.assertNotIn("d[\"max_alloc\"] * 0.9", src)
        self.assertIn("VRAM_USABLE_RATIO", src)
        real = v.discrete_devices(v.OpenCL().gpu_devices())
        if real:
            st = v.VramStore(max_bytes=4096 << 20)
            try:
                self.assertFalse(v.is_integrated_device(st.device["name"]))
                self.assertEqual(st.device["global"], max(d["global"] for d in real))
                expect = min(4096 << 20, int(st.device["global"] * v.VRAM_USABLE_RATIO))
                self.assertEqual(st.hard_limit, expect)
                self.assertEqual(st.max_bytes, expect)
                if st.device["global"] >= (2048 << 20):
                    self.assertGreaterEqual(st.hard_limit, 1024 << 20)  # 修复前仅 460 MiB
            finally:
                st.close()


    def test_v22_daily_counters_rollover_recovery_and_data_mib(self):
        """V22：显存卷当日累计（跨日归零、同日重启续接、增量累加）与 data_mib（有效数据，区别于 1MiB 块占用）。"""
        import time as _time
        import tempfile
        v = self.v
        now = _time.time()
        day = v._stats_day(now)
        d0 = v.daily_update(None, now, 1000, 200)
        self.assertEqual((d0["day"], d0["read"], d0["write"]), (day, 1000, 200))
        d1 = v.daily_update(d0, now + 1, 4000, 900)
        self.assertEqual((d1["read"], d1["write"]), (4000, 900))
        # 计数器回退（服务重启从 0 起）：增量按新值累加，不出现负数
        d2 = v.daily_update(d1, now + 2, 500, 100)
        self.assertEqual((d2["read"], d2["write"]), (4500, 1000))
        # 跨日：从 0 重新累计，只计跨日后的新增
        d3 = v.daily_update(d2, now + 86400, 500, 100)
        self.assertNotEqual(d3["day"], day)
        self.assertEqual((d3["read"], d3["write"]), (0, 0))
        d4 = v.daily_update(d3, now + 86400 + 1, 700, 300)
        self.assertEqual((d4["read"], d4["write"]), (200, 200))

        # stats_snapshot 输出今日字段 + data_mib（256KiB 文件数据，块占用仍 1MiB）
        root, _, _ = self.mount_mnt()
        fh = self.create(root, b"daily.bin")
        payload = b"D" * (256 << 10)
        self.assertEqual(struct.unpack_from(">I", self.write(fh, 0, payload), 0)[0], 0)
        st = self.store
        prev = [_time.time() - 1.0, 0, 0]
        snap = v.stats_snapshot(st, self.vfs, self.srv, _time.time() - 2.0, prev)
        self.assertEqual(snap["day"], day)
        self.assertEqual(snap["today_read_bytes"], snap["read_bytes"])
        self.assertEqual(snap["today_write_bytes"], (256 << 10))
        self.assertAlmostEqual(snap["data_mib"], 0.25, places=3)
        self.assertEqual(snap["used_mib"], 1.0)
        # 传入 daily 状态时连续快照累加增量
        daily = {"day": snap["day"], "read": snap["today_read_bytes"],
                 "write": snap["today_write_bytes"], "last_r": snap["read_bytes"],
                 "last_w": snap["write_bytes"]}
        self.assertEqual(struct.unpack_from(">I", self.write(fh, 256 << 10, payload), 0)[0], 0)
        snap2 = v.stats_snapshot(st, self.vfs, self.srv, _time.time() - 2.0, prev, daily=daily)
        self.assertEqual(snap2["today_write_bytes"], (512 << 10))
        self.assertAlmostEqual(snap2["data_mib"], 0.5, places=3)

        # 同日重启续接：旧 stats 的 today_* 作为基数，新进程从 0 起叠加
        with tempfile.TemporaryDirectory() as td:
            sf = os.path.join(td, "vramfs_stats.json")
            with open(sf, "w", encoding="utf-8") as f:
                import json as _json
                _json.dump({"day": day, "today_read_bytes": 8192, "today_write_bytes": 4096}, f)
            seeded = v._seed_daily(sf, now + 5)
            self.assertEqual((seeded["read"], seeded["write"], seeded["last_r"], seeded["last_w"]),
                             (8192, 4096, 0, 0))
            d5 = v.daily_update(seeded, now + 5, 300, 100)
            self.assertEqual((d5["read"], d5["write"]), (8492, 4196))
            # 跨日旧 stats 不续接
            self.assertIsNone(v._seed_daily(sf, now + 90000))


    # --- V23 社交缓存需求驱动配额 + 64KiB 块提升小图片显存利用率 ---
    def test_v23_demand_driven_quota_and_64kib_chunk_for_social_images(self):
        v = self.v
        dm = load("wb_vramfs_daemon_v23", ".ram_vramfs_daemon.py")
        self.assertEqual(v.CHUNK_BYTES, 1 << 16)
        self.assertEqual(v.HOST_CHUNK_BYTES, 1 << 20)
        # used=0 且 p90=0 时，待迁入社交缓存需求 120MiB 应驱动配额扩到 >=152MiB
        q, st = dm.plan_auto({"samples": [0.0] * 50}, 0.0, 64, 1024, 1000.0,
                             sample=False, demand_mib=120.0)
        self.assertGreaterEqual(q, 152)
        self.assertEqual(st["quota_mib"], q)
        # 需求存在时低占用不缩容
        q2, _ = dm.plan_auto({"samples": [0.0], "quota_mib": 256, "low_since": 900.0},
                             0.0, 256, 1024, 1050.0, sample=False, demand_mib=120.0)
        self.assertGreaterEqual(q2, 152)
        # 需求归零后持续低占用仍缩回 64MiB
        q3, _ = dm.plan_auto({"samples": [0.0], "quota_mib": 256, "low_since": 900.0},
                             0.0, 256, 1024, 1050.0, sample=False, demand_mib=0.0)
        self.assertEqual(q3, dm.AUTO_MIN_MIB)
        # 需求超过设备硬上限时被封顶
        q4, _ = dm.plan_auto({}, 0.0, 64, 128, 1000.0, sample=False, demand_mib=900.0)
        self.assertEqual(q4, 128)
        # 20KiB 社交图片在 64KiB 块下占 64KiB（旧 1MiB 块浪费 98%）；存储块保持 64KiB
        store = self.v.HostStore(max_bytes=8 << 20, chunk_bytes=v.CHUNK_BYTES)
        vfs = self.v.Vfs(store)
        node = vfs.create(vfs.nodes[1], b"avatar.jpg", "file")
        vfs.write(node, 0, b"A" * 20480)
        self.assertEqual(store.used_bytes, 65536)
        fattr = vfs.fattr(node)
        self.assertEqual(struct.unpack_from(">Q", fattr, 20)[0], 20480)   # size
        self.assertEqual(struct.unpack_from(">Q", fattr, 28)[0], 65536)   # used（64KiB 块）
        hd = v.NfsHandler(vfs)
        fi, err = hd.handle(v.PROG_NFS, 3, 19, v.pop_(vfs.fh(node)))
        self.assertIsNone(err)
        # FSINFO 最大传输与 chunk 解耦：大块编译缓存按 256KiB RPC 合并 DMA，小文件仍占 64KiB 块
        vals = struct.unpack_from(">7I", fi, 4 + 88)
        self.assertEqual(vals[0], 262144)
        self.assertEqual(vals[3], 262144)
        # 挂载选项契约：与块对齐 + noatime 减元数据写
        dm = load("wb_vramfs_daemon_v23", ".ram_vramfs_daemon.py")
        src = open(os.path.join(HERE, ".ram_vramfs_daemon.py"), encoding="utf-8").read()
        self.assertIn("noatime,nodiratime,actimeo=2", src)
        self.assertIn("rsize=262144,wsize=262144", src)
        self.assertEqual(hasattr(dm.VramfsDaemon, "read_demand"), True)

    # --- V24 配额变更迟滞：杜绝 96/128/160 秒级来回抖动 ---
    def test_v24_quota_change_hysteresis_gates_jitter(self):
        """V24：gate_quota 两道闸门 —— 方向确认 + 变更间隔。

        真实故障：vramfs_server.log 21:15–21:22 配额在 96/128/160 间每 1–3 秒来回，
        共 60 次调配额；修复后抖动必须被完全拦下，真实缩容仍需生效。
        """
        dm = load("wb_vramfs_daemon_v24", ".ram_vramfs_daemon.py")
        with open(os.path.join(HERE, ".ram_vramfs_daemon.py"), encoding="utf-8") as f:
            src = f.read()
        # 常量与可覆盖开关
        self.assertEqual(dm.AUTO_CHANGE_MIN_INTERVAL_S, 120.0)
        self.assertEqual(dm.AUTO_SHRINK_CONFIRM, 3)
        self.assertIn("WB_RAM_VRAM_CHANGE_MIN_INTERVAL_S", src)
        self.assertIn("WB_RAM_VRAM_SHRINK_CONFIRM", src)
        # 守护必须实际调用闸门（而非只在文档里提及）
        self.assertIn("gate_quota(", src)
        self.assertIn("urgent", src)
        # 迟滞状态必须持久化到 auto_path，重启后不丢计数
        self.assertIn("shrink_streak", src)
        self.assertIn("last_quota_change", src)

        # 场景A：96/128/160 每 2s 抖动 → 零变更
        st = {"last_quota_change": 0.0, "shrink_streak": 0}
        q = 128
        t = 1000.0
        changes = 0
        for i in range(10):
            t += 2.0
            new = 96 if i % 2 == 0 else 160
            gq, st = dm.gate_quota(new, q, st, t)
            if gq != q:
                changes += 1
            q = gq
        self.assertEqual(changes, 0)

        # 场景B：真实持续缩容（每轮间隔 >120s）→ 每 3 轮同向才生效一次
        st = {"last_quota_change": 0.0, "shrink_streak": 0}
        q = 256
        t = 1000.0
        applied = []
        for _ in range(6):
            t += 130.0
            new = max(dm.AUTO_MIN_MIB, q - 64)
            gq, st = dm.gate_quota(new, q, st, t)
            if gq != q:
                applied.append(gq)
            q = gq
        self.assertEqual(applied, [192, 128])

        # 场景C：urgent（占用逼近配额，防 ENOSPC）跳过两道闸门立即生效
        st = {"last_quota_change": 0.0, "shrink_streak": 0}
        gq, st = dm.gate_quota(288, 192, st, 1000.0, urgent=True)
        self.assertEqual(gq, 288)
        gq2, _ = dm.gate_quota(320, 288, st, 1002.0, urgent=True)
        self.assertEqual(gq2, 320)

        # 场景D：缩容中途方向翻转（抬升）清零计数，重新累计
        st = {"last_quota_change": 0.0, "shrink_streak": 0}
        seen = []
        for new in (96, 64, 160, 96, 64):
            _, st = dm.gate_quota(new, 128, st, 2000.0)
            seen.append(st["shrink_streak"])
        self.assertEqual(seen, [1, 2, 0, 1, 2])

        # 场景E：间隔未达标时即使凑满 3 轮同向也不生效，且计数保留等待窗口
        st = {"last_quota_change": 1000.0, "shrink_streak": 0}
        q = 128
        for _ in range(3):
            gq, st = dm.gate_quota(64, q, st, 1010.0)  # 距上次变更仅 10s
            self.assertEqual(gq, q)
        self.assertGreaterEqual(st["shrink_streak"], 1)
        # 等到间隔达标后才放行
        gq, st = dm.gate_quota(64, q, st, 1200.0)
        self.assertEqual(gq, 64)

        # 场景F：持平不变更且清零计数
        st = {"last_quota_change": 500.0, "shrink_streak": 2}
        gq, st = dm.gate_quota(128, 128, st, 1300.0)
        self.assertEqual(gq, 128)
        self.assertEqual(st["shrink_streak"], 0)

    # --- V31 需求驱动扩容 gate_quota(growth_confirm=1) 逐实例回归 ---
    def test_v31_01_growth_confirm_1_first_growth_applies(self):
        """V31-1：growth_confirm=1 且 last_quota_change=0 → 立即扩容并同步迟滞状态。"""
        dm = load("wb_vramfs_daemon_v31_01", ".ram_vramfs_daemon.py")
        st = {"last_quota_change": 0.0, "shrink_streak": 0, "growth_streak": 0}
        gq, st = dm.gate_quota(1152, 992, st, 1000.0, growth_confirm=1)
        self.assertEqual(gq, 1152)
        self.assertEqual(st["growth_streak"], 0)
        self.assertEqual(st["shrink_streak"], 0)
        self.assertEqual(st["last_quota_change"], 1000.0)

    def test_v31_02_growth_within_interval_gate_is_blocked(self):
        """V31-2：同一变更 120s 内再次调用 → 被间隔闸门拦下返回传入 old。"""
        dm = load("wb_vramfs_daemon_v31_02", ".ram_vramfs_daemon.py")
        st = {"last_quota_change": 1000.0, "shrink_streak": 0, "growth_streak": 0}
        gq, st = dm.gate_quota(1152, 992, st, 1100.0, growth_confirm=1)
        self.assertEqual(gq, 992)
        self.assertEqual(st["growth_streak"], 1)
        self.assertEqual(st["last_quota_change"], 1000.0)
        st2 = {"last_quota_change": 1000.0, "shrink_streak": 0, "growth_streak": 0}
        gq2, _ = dm.gate_quota(1280, 1152, st2, 1119.0, growth_confirm=1)
        self.assertEqual(gq2, 1152)

    def test_v31_03_growth_after_interval_gate_passes(self):
        """V31-3：间隔 >=120s 后再次增长 → 放行。"""
        dm = load("wb_vramfs_daemon_v31_03", ".ram_vramfs_daemon.py")
        st = {"last_quota_change": 1000.0, "shrink_streak": 0, "growth_streak": 0}
        gq, st = dm.gate_quota(1152, 992, st, 1120.0, growth_confirm=1)
        self.assertEqual(gq, 1152)
        self.assertEqual(st["last_quota_change"], 1120.0)
        self.assertEqual(st["growth_streak"], 0)

    def test_v31_04_default_growth_confirm_still_blocks_jitter(self):
        """V31-4：不传 growth_confirm 时 96/160 交替仍 0 变更（V24 契约不得放宽）。"""
        dm = load("wb_vramfs_daemon_v31_04", ".ram_vramfs_daemon.py")
        st = {"last_quota_change": 0.0, "shrink_streak": 0, "growth_streak": 0}
        q, t, changes = 128, 1000.0, 0
        for i in range(10):
            t += 2.0
            new = 96 if i % 2 == 0 else 160
            gq, st = dm.gate_quota(new, q, st, t)
            if gq != q:
                changes += 1
            q = gq
        self.assertEqual(changes, 0)
        self.assertLess(st["growth_streak"], dm.AUTO_SHRINK_CONFIRM)
        self.assertLess(st["shrink_streak"], dm.AUTO_SHRINK_CONFIRM)

    def test_v31_05_default_three_round_growth_passes_on_third(self):
        """V31-5：默认 growth_confirm=3，连续 3 轮同向增长且间隔 >120s → 第 3 轮放行。"""
        dm = load("wb_vramfs_daemon_v31_05", ".ram_vramfs_daemon.py")
        st = {"last_quota_change": 0.0, "shrink_streak": 0, "growth_streak": 0}
        seen = []
        for now in (1000.0, 1130.0, 1260.0):
            gq, st = dm.gate_quota(1152, 992, st, now)
            seen.append((gq, st["growth_streak"]))
        self.assertEqual(seen, [(992, 1), (992, 2), (1152, 0)])

    def test_v31_06_direction_flip_clears_opposite_streak(self):
        """V31-6：方向翻转时 shrink_streak 与 growth_streak 互相清零。"""
        dm = load("wb_vramfs_daemon_v31_06", ".ram_vramfs_daemon.py")
        st = {"last_quota_change": 0.0, "shrink_streak": 2, "growth_streak": 0}
        gq, st = dm.gate_quota(160, 128, st, 2000.0)
        self.assertEqual(gq, 128)
        self.assertEqual(st["shrink_streak"], 0)
        self.assertEqual(st["growth_streak"], 1)
        st = {"last_quota_change": 0.0, "shrink_streak": 0, "growth_streak": 2}
        gq, st = dm.gate_quota(96, 128, st, 2000.0)
        self.assertEqual(gq, 128)
        self.assertEqual(st["growth_streak"], 0)
        self.assertEqual(st["shrink_streak"], 1)

    def test_v31_07_urgent_bypasses_gates_and_daemon_syncs_quota(self):
        """V31-7：urgent=True 绕过两道闸门；守护生效值与 auto_state 同步不残留提议值。"""
        dm = load("wb_vramfs_daemon_v31_07", ".ram_vramfs_daemon.py")
        st = {"last_quota_change": 1000.0, "shrink_streak": 2, "growth_streak": 2}
        gq, st = dm.gate_quota(1152, 992, st, 1001.0, urgent=True)
        self.assertEqual(gq, 1152)
        self.assertEqual(st["shrink_streak"], 0)
        self.assertEqual(st["growth_streak"], 0)
        self.assertEqual(st["last_quota_change"], 1001.0)
        with open(os.path.join(HERE, ".ram_vramfs_daemon.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertIn('self.auto_state["quota_mib"] = gated_q', src)

    # --- V38 第 2 轮 WB_RAM_VRAM_GROWTH_CONFIRM 与立即持久化逐实例回归 ---
    def _load_with_growth_confirm(self, value, tag):
        bak = os.environ.get("WB_RAM_VRAM_GROWTH_CONFIRM")
        os.environ["WB_RAM_VRAM_GROWTH_CONFIRM"] = str(value)
        try:
            return load("wb_vramfs_daemon_v38_" + tag, ".ram_vramfs_daemon.py")
        finally:
            if bak is None:
                os.environ.pop("WB_RAM_VRAM_GROWTH_CONFIRM", None)
            else:
                os.environ["WB_RAM_VRAM_GROWTH_CONFIRM"] = bak

    def test_v38_01_growth_confirm_env_1_applies_first_round(self):
        """V38-1：WB_RAM_VRAM_GROWTH_CONFIRM=1 → AUTO_GROWTH_CONFIRM=1，首轮扩容即放行。"""
        dm = self._load_with_growth_confirm(1, "env1")
        self.assertEqual(dm.AUTO_GROWTH_CONFIRM, 1)
        st = {"last_quota_change": 0.0, "shrink_streak": 0, "growth_streak": 0}
        gq, st = dm.gate_quota(1152, 992, st, 1000.0, growth_confirm=dm.AUTO_GROWTH_CONFIRM)
        self.assertEqual(gq, 1152)
        self.assertEqual(st["last_quota_change"], 1000.0)

    def test_v38_02_growth_confirm_env_3_needs_three_rounds(self):
        """V38-2：WB_RAM_VRAM_GROWTH_CONFIRM=3 → AUTO_GROWTH_CONFIRM=3，第 3 轮同向才放行。"""
        dm = self._load_with_growth_confirm(3, "env3")
        self.assertEqual(dm.AUTO_GROWTH_CONFIRM, 3)
        st = {"last_quota_change": 0.0, "shrink_streak": 0, "growth_streak": 0}
        seen = []
        for now in (1000.0, 1130.0, 1260.0):
            gq, st = dm.gate_quota(1152, 992, st, now, growth_confirm=dm.AUTO_GROWTH_CONFIRM)
            seen.append((gq, st["growth_streak"]))
        self.assertEqual(seen, [(992, 1), (992, 2), (1152, 0)])

    def test_v38_03_quota_change_branch_persists_immediately(self):
        """V38-3：配额变更分支立即 write_json_atomic(self.auto_path, self.auto_state)（S3-1）。"""
        with open(os.path.join(HERE, ".ram_vramfs_daemon.py"), encoding="utf-8") as f:
            src = f.read()
        branch = src.split("if gated_q != old:", 1)[1].split("if now - self.last_auto_persist", 1)[0]
        self.assertIn("write_json_atomic(self.auto_path, self.auto_state)", branch)


class VramfsRFC1813ShapeTests(unittest.TestCase):
    """RFC 1813 CREATE/MKDIR/SYMLINK 回复结构：obj 为裸 nfs_fh3，resfail 仅 wcc_data。"""

    @classmethod
    def setUpClass(cls):
        cls.v = load("wb_vramfs_shape_test", ".ram_vramfs.py")

    def setUp(self):
        self.store = self.v.HostStore(max_bytes=1 << 20)
        self.vfs = self.v.Vfs(self.store)
        self.h = self.v.NfsHandler(self.vfs)
        self.root = self.v.p64(1)

    def test_v25_exclusive_create_and_resok_shape(self):
        v = self.v
        sattr = v.p32(0) * 6
        args = v.pop_(self.root) + v.pstr(b"excl") + v.p32(2) + b"12345678"
        body = self.h.nfs(8, args)
        st, o = v.u32(body, 0)
        self.assertEqual(st, 0)
        # CREATE3resok.obj 是裸 nfs_fh3（4 字节长度 + 8 字节 handle），无 present 布尔
        fh, o = v.uopaque(body, o)
        self.assertEqual(len(fh), 8)
        present, o = v.u32(body, o)
        self.assertEqual(present, 1, "obj_attributes post_op_attr missing")
        # obj_attributes(84) + dir_wcc(pre_op_attr(88) + post_op_attr(88))
        # pre_op_attr 必须真实存在（含 present 布尔），否则 macOS NFS 客户端
        # 在父目录有缓存时解析 errno 72，mkdir -p / 批量复制全失败。
        self.assertEqual(len(body) - o, 84 + 88 + 88)
        self.assertEqual(len(body), 4 + 12 + 88 + 176)
        pre_present, o2 = v.u32(body, o + 84)
        self.assertEqual(pre_present, 1, "wcc.pre_op_attr must be present")
        pre_type, _ = v.u32(body, o2)
        self.assertEqual(pre_type, 2, "wcc.pre_op_attr should be dir attributes")

    def test_v26_create_mkdir_symlink_resfail_shape(self):
        v = self.v
        sattr = v.p32(1) + v.p32(0o644) + v.p32(0) * 5
        # 先建目录 d，再对已存在名字重复 CREATE/MKDIR/SYMLINK，触发 resfail
        ok = self.h.nfs(9, v.pop_(self.root) + v.pstr(b"d") + sattr)
        self.assertEqual(v.u32(ok, 0)[0], 0)
        dfh = v.uopaque(ok, 4)[0]
        # 先建一个普通文件 exists，供三个 proc 触发 EXIST resfail
        self.assertEqual(v.u32(self.h.nfs(8, v.pop_(dfh) + v.pstr(b"exists")
                                          + v.p32(0) + sattr), 0)[0], 0)
        for proc, args in (
            (8, v.pop_(dfh) + v.pstr(b"exists") + v.p32(1) + sattr),
            (9, v.pop_(dfh) + v.pstr(b"exists") + sattr),
            (10, v.pop_(dfh) + v.pstr(b"exists") + sattr + v.pstr(b"tgt")),
        ):
            # CREATE with GUARDED 命中已存在；MKDIR/SYMLINK 命中 FileExistsError
            body = self.h.nfs(proc, args)
            st, o = v.u32(body, 0)
            self.assertEqual(st, v.NFSERR_EXIST)
            pre, o = v.u32(body, o)
            self.assertEqual(pre, 0)
            post, o = v.u32(body, o)
            self.assertEqual(post, 1)
            # resfail 只有 wcc_data，不得出现 obj/post_fh/post_attr 多余 8 字节
            self.assertEqual(len(body) - o, 84)
            self.assertEqual(len(body), 96)

    def test_v27_post_fh_still_post_op_fh3_for_readdirplus(self):
        v = self.v
        n = self.vfs.create(self.vfs.nodes[1], b"f", "file")
        self.assertEqual(v.u32(self.vfs.post_fh(n), 0)[0], 1)
        self.assertEqual(len(self.vfs.post_fh(n)), 4 + 4 + 8)


    def test_v28_stats_snapshot_safe_under_concurrent_mutations(self):
        """V28 回归（显存盘断联根因）：stats_snapshot 遍历 vfs.nodes 时若与 NFS 建/删节点并发，
        会抛 RuntimeError: dictionary changed size during iteration，服务进程崩溃 → 卷断联/缓存丢失。
        修复后统计与 NFS 过程共用同一把 vfs.lock，压测下必须零异常。"""
        import threading
        import time as _time
        v = self.v
        store = v.HostStore(max_bytes=16 << 20)
        vfs = v.Vfs(store)
        h = v.NfsHandler(vfs)

        class _Srv(object):
            nfs_port = 0
            mount_port = 0

        try:
            # ① 统计与 NFS 过程必须共用同一把锁
            self.assertIs(h.lock, vfs.lock)
            # ② 预置节点放大遍历窗口
            for i in range(400):
                vfs.nodes[100000 + i] = v.Node(100000 + i, "file", size=1)
            stop = [False]
            errs = []

            def mutator():
                k = 0
                try:
                    while not stop[0]:
                        with h.lock:
                            ino = 900000 + k
                            vfs.nodes[ino] = v.Node(ino, "file", size=1)
                        with h.lock:
                            vfs.nodes.pop(ino, None)
                        k += 1
                except Exception as e:  # pragma: no cover
                    errs.append(repr(e))

            t = threading.Thread(target=mutator, daemon=True)
            t.start()
            prev = [_time.time(), 0, 0]
            try:
                for _ in range(200):
                    snap = v.stats_snapshot(store, vfs, _Srv(), _time.time() - 1.0, prev)
                    self.assertGreaterEqual(snap["files"], 400)
                    self.assertIsInstance(snap["data_mib"], float)
            finally:
                stop[0] = True
                t.join(timeout=5)
            self.assertEqual(errs, [])
        finally:
            store.close()


    def test_v29_nfs_keepalive_and_slow_rpc_diagnostics(self):
        """V29：NFS 环回保活 + 慢 RPC/断链日志 + 客户端静默重试挂载参数，
        防止瞬时排队触发 macOS「服务连接已中断」且服务端无证据。"""
        import socket
        v = self.v
        a, b = socket.socketpair()
        try:
            v.TcpRpcServer._tune_keepalive(a)
            self.assertNotEqual(a.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE), 0)
        finally:
            a.close()
            b.close()
        src = open(os.path.join(HERE, ".ram_vramfs.py"), encoding="utf-8").read()
        self.assertIn("slow rpc", src)
        self.assertIn("conn closed", src)
        dsrc = open(os.path.join(HERE, ".ram_vramfs_daemon.py"), encoding="utf-8").read()
        self.assertIn("hard,timeo=100,retrans=5", dsrc)
        self.assertIn("rsize=262144,wsize=262144", dsrc)


    def test_v30_auth_unix_ownership_allows_client_delete(self):
        """V30：NFS 新建节点继承 AUTH_UNIX 调用者 uid/gid，普通用户可删除自己写入的缓存。

        此前节点恒为 root:wheel 0644，客户端能写不能删（Operation not permitted），
        导致显存盘 TTL 清理与缓存重建长期失效、显存只增不减。
        """
        v = self.v
        cred = {"uid": 501, "gid": 20}
        root_fh = self.vfs.fh(self.vfs.nodes[1])

        def sattr_none():
            return b"\0" * (7 * 4)

        def rpc(proc, args):
            mach = b"localhost"
            body = struct.pack(">II", 1, len(mach)) + mach + b"\0" * ((-len(mach)) % 4)
            body += struct.pack(">III", cred["uid"], cred["gid"], 0)
            auth = struct.pack(">II", 1, len(body)) + body + b"\0" * ((-len(body)) % 4)
            ver = struct.pack(">II", 0, 0)
            pkt = struct.pack(">6I", 77, 0, 2, v.PROG_NFS, 3, proc) + auth + ver + args
            return v.handle_rpc(self.h, pkt)

        # CREATE file with how=0 + sattr3(all absent)
        args = v.pstr(root_fh) + v.pstr(b"cache.png") + v.p32(0) + sattr_none()
        parts = rpc(8, args)
        self.assertIsNotNone(parts)
        reply = b"".join(bytes(p) for p in parts)
        st, o = v.u32(reply, 20)  # RPC reply header 20 bytes
        self.assertEqual(st, 0)
        n = self.vfs.lookup_child(self.vfs.nodes[1], b"cache.png")
        self.assertIsNotNone(n)
        self.assertEqual((n.uid, n.gid), (501, 20))
        self.assertEqual(n.mode, 0o644)
        # 客户端 REMOVE 应成功（owner 与调用者一致）
        rm = v.pstr(root_fh) + v.pstr(b"cache.png")
        parts = rpc(12, rm)
        reply = b"".join(bytes(p) for p in parts)
        st, _ = v.u32(reply, 20)
        self.assertEqual(st, 0)
        self.assertIsNone(self.vfs.lookup_child(self.vfs.nodes[1], b"cache.png"))
        # MKDIR 同样继承身份
        margs = v.pstr(root_fh) + v.pstr(b"dir") + sattr_none()
        reply = b"".join(bytes(p) for p in rpc(9, margs))
        st, _ = v.u32(reply, 20)
        self.assertEqual(st, 0)
        d = self.vfs.lookup_child(self.vfs.nodes[1], b"dir")
        self.assertEqual((d.uid, d.gid), (501, 20))
        # 默认独显比例应留出足够渲染余量（2048 MiB -> 1474 MiB）
        self.assertAlmostEqual(v.VRAM_USABLE_RATIO, 0.72, places=3)

    def test_v32_create_mkdir_symlink_wcc_pre_op_attr_present(self):
        """V32：CREATE/MKDIR/SYMLINK 成功回复的 dir_wcc.pre_op_attr 必须存在且为目录属性。

        macOS NFS 客户端在父目录有属性缓存时，若 pre_op_attr 为 absent，
        解析报 errno 72 RPC struct is bad：mkdir -p / 批量 copytree 全部失败，
        冷构建单元与社交缓存 40/44 条迁移失败均源于此。
        """
        v = self.v
        sattr = v.p32(1) + v.p32(0o755) + v.p32(0) * 5
        cases = (
            ("create", 8, lambda fh, nm: fh + v.pstr(nm) + v.p32(0) + sattr),
            ("mkdir", 9, lambda fh, nm: fh + v.pstr(nm) + sattr),
            ("symlink", 10, lambda fh, nm: fh + v.pstr(nm) + sattr + v.pstr(b"tgt")),
        )
        root_fh = v.pstr(self.vfs.fh(self.vfs.nodes[1]))
        for i, (name, proc, build) in enumerate(cases):
            with self.subTest(proc=name):
                body = self.h.nfs(proc, build(root_fh, ("v32_%d" % i).encode()))
                st, off = v.u32(body, 0)
                self.assertEqual(st, 0)
                # 跳过 obj fh12 + post_attr88，到 dir_wcc 起点
                fh_len, off = v.u32(body, off)
                off += fh_len + ((-fh_len) % 4)
                obj_present, off = v.u32(body, off)
                self.assertEqual(obj_present, 1)
                off += 84  # post_op_attr fattr3
                pre_present, off = v.u32(body, off)
                self.assertEqual(pre_present, 1, "%s wcc.pre_op_attr absent" % name)
                pre_type, _ = v.u32(body, off)
                self.assertEqual(pre_type, 2, "%s wcc.pre_op_attr not dir" % name)


    def test_v33_high_water_evicts_oldest_gocache_only(self):
        """显存卷高水位驱逐：仅删 gocache* 可重建缓存，最旧优先，降到目标水位；白名单外不动；低水位/节流不触发。"""
        import tempfile
        dm = load("wb_vramfs_daemon_v33", ".ram_vramfs_daemon.py")
        with tempfile.TemporaryDirectory() as td:
            root = os.path.join(td, "gocache-local", "aa")
            os.makedirs(root)
            files = []
            for i in range(5):
                p = os.path.join(root, "f%d" % i)
                with open(p, "wb") as f:
                    f.truncate(4 * 1024 * 1024)
                os.utime(p, (1000 + i * 10, 1000 + i * 10))
                files.append(p)
            keep = os.path.join(td, "_social", "keep.bin")
            os.makedirs(os.path.dirname(keep))
            with open(keep, "wb") as f:
                f.truncate(1024)
            gomod = os.path.join(td, "gomod", "mod.zip")
            os.makedirs(os.path.dirname(gomod))
            with open(gomod, "wb") as f:
                f.truncate(1024)
            obj = dm.VramfsDaemon.__new__(dm.VramfsDaemon)
            obj.mount_point = td
            obj.last_evict = 0.0
            logs = []
            obj.log = lambda m: logs.append(m)

            # ① 92/100：avail=8<64 且 used≥88% → need=17MiB → 删最旧 5 个(20MiB) 才够
            obj.evict_rebuildable({"quota_mib": 100.0, "used_mib": 92.0}, now=2000.0)
            self.assertEqual([os.path.exists(p) for p in files],
                             [False, False, False, False, False])
            self.assertTrue(os.path.exists(keep), "非白名单目录不得删除")
            self.assertTrue(os.path.exists(gomod), "非白名单目录不得删除")
            self.assertTrue(any("驱逐" in s for s in logs))

            # ② 低水位（50/100 且 avail≥64）不触发
            p2 = os.path.join(root, "late1")
            with open(p2, "wb") as f:
                f.truncate(4 * 1024 * 1024)
            os.utime(p2, (9000, 9000))
            obj.last_evict = 0.0
            obj.evict_rebuildable({"quota_mib": 100.0, "used_mib": 50.0}, now=3000.0)
            self.assertTrue(os.path.exists(p2), "低水位不得驱逐")

            # ③ 间隔节流：3s 内不重复驱逐
            obj.last_evict = 3000.0
            obj.evict_rebuildable({"quota_mib": 100.0, "used_mib": 95.0}, now=3001.0)
            self.assertTrue(os.path.exists(p2), "间隔内不得驱逐")

            # ④ avail<64MiB（80/100 → avail=20）触发：need=5MiB → 删最旧 2 个(8MiB)
            p3 = os.path.join(root, "late2")
            with open(p3, "wb") as f:
                f.truncate(4 * 1024 * 1024)
            os.utime(p3, (9100, 9100))
            obj.last_evict = 0.0
            obj.evict_rebuildable({"quota_mib": 100.0, "used_mib": 80.0}, now=5000.0)
            self.assertFalse(os.path.exists(p2), "最旧文件应先被驱逐")
            self.assertFalse(os.path.exists(p3), "次旧文件应继续被驱逐到目标水位")
            self.assertTrue(os.path.exists(keep) and os.path.exists(gomod),
                            "白名单外始终不动")

            # ⑤ 无候选不报错、不抛
            obj.last_evict = 0.0
            obj.evict_rebuildable({"quota_mib": 100.0, "used_mib": 95.0}, now=6000.0)


    def test_v33b_evict_includes_gomod_build_hot_and_empty_backoff(self):
        """V33b：白名单覆盖 gocache/gomod/gomod2/_build_hot；非白名单不删；无候选退避避免空扫。"""
        import tempfile
        dm = load("wb_vramfs_daemon_v33b", ".ram_vramfs_daemon.py")
        with tempfile.TemporaryDirectory() as td:
            # gomod 最旧 → 应优先被驱逐
            gomod = os.path.join(td, "gomod", "old.zip")
            os.makedirs(os.path.dirname(gomod))
            with open(gomod, "wb") as f:
                f.truncate(8 * 1024 * 1024)
            os.utime(gomod, (100, 100))
            bh = os.path.join(td, "_build_hot", "hot.bin")
            os.makedirs(os.path.dirname(bh))
            with open(bh, "wb") as f:
                f.truncate(4 * 1024 * 1024)
            os.utime(bh, (200, 200))
            keep = os.path.join(td, "_social", "keep.bin")
            os.makedirs(os.path.dirname(keep))
            with open(keep, "wb") as f:
                f.truncate(16 * 1024 * 1024)
            os.utime(keep, (50, 50))
            obj = dm.VramfsDaemon.__new__(dm.VramfsDaemon)
            obj.mount_point = td
            obj.last_evict = 0.0
            logs = []
            obj.log = lambda m: logs.append(m)
            obj.evict_rebuildable({"quota_mib": 100.0, "used_mib": 92.0}, now=2000.0)
            self.assertFalse(os.path.exists(gomod), "gomod 属于可重建编译缓存应可驱逐")
            self.assertFalse(os.path.exists(bh), "_build_hot 属于可重建编译缓存应可驱逐")
            self.assertTrue(os.path.exists(keep), "_social 永不驱逐")
            # 无候选：置退避，间隔内不重复全树扫描
            obj.mount_point = os.path.join(td, "empty")
            os.makedirs(obj.mount_point)
            obj.last_evict = 0.0
            obj.next_evict_at = 0.0
            obj.evict_rebuildable({"quota_mib": 100.0, "used_mib": 95.0}, now=3000.0)
            self.assertGreater(obj.next_evict_at, 3000.0)
            self.assertGreaterEqual(dm.EVICT_INTERVAL_S, 10.0)

    def test_v33c_stale_detection_binary_fingerprint_change(self):
        """V33c：二进制指纹变化/挂载参数不符时能识别需安全重挂，未变化时不打扰。"""
        import tempfile
        dm = load("wb_vramfs_daemon_v33c", ".ram_vramfs_daemon.py")
        with tempfile.TemporaryDirectory() as td:
            binp = os.path.join(td, "ram-vramfs")
            with open(binp, "wb") as f:
                f.write(b"old-binary")
            os.chmod(binp, 0o755)
            obj = dm.VramfsDaemon.__new__(dm.VramfsDaemon)
            obj.vramfs = os.path.join(td, ".ram_vramfs.py")
            obj.vramfs_rs = binp
            obj.mount_point = os.path.join(td, "mnt")
            obj.running_fp = obj.binary_fingerprint()
            self.assertTrue(obj.running_fp.startswith("rust:"))
            obj.mount_opts_signature = lambda: ""
            self.assertEqual(obj.stale_reason(), "")
            with open(binp, "wb") as f:
                f.write(b"new-binary-longer")
            os.utime(binp, (os.path.getatime(binp), os.path.getmtime(binp) + 10))
            self.assertEqual(obj.stale_reason(), "binary_changed")
            obj.running_fp = obj.binary_fingerprint()
            obj.mount_opts_signature = lambda: "rsize=65536,wsize=65536"
            self.assertIn("mount_opts", obj.stale_reason())
            obj.mount_opts_signature = lambda: "rsize=262144,wsize=262144"
            self.assertEqual(obj.stale_reason(), "")


    def test_v34_daemon_boosts_server_nice_for_high_load(self):
        """高负载下 NFS 服务线程防 CPU 饥饿：start_server 用 preexec_fn 对子进程 os.nice(-10)。"""
        import re
        with open(os.path.join(HERE, ".ram_vramfs_daemon.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertIn("WB_RAM_VRAMFS_NICE", src)
        m = re.search(r"def _boost_child\(.*?os\.nice\(", src, re.S)
        self.assertIsNotNone(m, "应存在 _boost_child 子进程提优先级函数调用 os.nice")
        self.assertIn("os.nice(", m.group(0))
        self.assertIn("preexec_fn=_boost_child if nice_val else None", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
