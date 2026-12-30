"""显存 NFS 服务端去全局锁逐实例回归（L01..L14）。

运行: python3 -B Engine/.test_ram_vramfs_lock.py
"""

import importlib.util
import os
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))


def load():
    spec = importlib.util.spec_from_file_location("wb_vramfs_lock_test", os.path.join(HERE, ".ram_vramfs.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


V = load()


class VramfsLockTests(unittest.TestCase):
    def setUp(self):
        self.store = V.HostStore(max_bytes=8 << 20, chunk_bytes=4096)
        self.vfs = V.Vfs(self.store)
        self.h = V.NfsHandler(self.vfs)
        self.root = V.p64(1)

    def tearDown(self):
        self.store.close()

    def _create(self, name=b"f.bin"):
        sattr = V.p32(1) + V.p32(0o644) + V.p32(0) * 5
        args = V.pop_(self.root) + V.pstr(name) + V.p32(0) + sattr
        body = self.h.handle(V.PROG_NFS, 3, 8, args)[0]
        st, o = V.u32(body, 0)
        self.assertEqual(st, 0)
        return V.uopaque(body, o)[0]

    def _read_args(self, fh, off=0, count=4096):
        return V.pop_(fh) + V.p64(off) + V.p32(count)

    def _write_args(self, fh, off, data):
        return (V.pop_(fh) + V.p64(off) + V.p32(len(data))
                + V.p32(0) + V.pop_(data))

    # --- L01..L03 Store pin/unpin 与延迟释放逐实例 ---
    def test_l01_pin_free_delays_release_until_unpin(self):
        idx = self.store.alloc(zero=False)
        self.assertTrue(self.store.pin(idx))
        used = self.store.used_bytes
        self.store.free(idx)
        self.assertEqual(self.store.used_bytes, used)  # 仍被 DMA 持有
        self.assertIn(idx, self.store._bufs)
        self.store.unpin(idx)
        self.assertEqual(self.store.used_bytes, 0)
        self.assertNotIn(idx, self.store._bufs)

    def test_l02_multiple_pins_require_all_unpins(self):
        idx = self.store.alloc(zero=False)
        self.assertTrue(self.store.pin(idx))
        self.assertTrue(self.store.pin(idx))
        used = self.store.used_bytes
        self.store.free(idx)
        self.store.unpin(idx)
        self.assertEqual(self.store.used_bytes, used)
        self.store.unpin(idx)
        self.assertEqual(self.store.used_bytes, 0)

    def test_l03_pin_pending_block_refused(self):
        idx = self.store.alloc(zero=False)
        self.store.pin(idx)
        self.store.free(idx)
        self.assertFalse(self.store.pin(idx))
        self.store.unpin(idx)

    # --- L04..L08 Vfs 锁外数据路径逐实例 ---
    def test_l04_single_chunk_read_matches_vfs_read(self):
        fh = self._create()
        self.h.handle(V.PROG_NFS, 3, 7, self._write_args(fh, 0, b"hello" * 100))
        n = self.vfs.get(fh)
        with self.vfs.lock:
            plan, pins, total = self.vfs.begin_io_read(n, 10, 200)
            attr = self.vfs.post_attr(n)
        out = self.vfs.finish_io_read(plan, pins, total)
        self.assertEqual(bytes(out), (b"hello" * 100)[10:210])
        self.assertEqual(self.store._refs, {})
        self.assertEqual(len(attr), len(self.vfs.post_attr(n)))

    def test_l05_cross_chunk_and_sparse_read(self):
        fh = self._create()
        data = b"A" * 4096 + b"B" * 1000
        self.h.handle(V.PROG_NFS, 3, 7, self._write_args(fh, 4096, data[4096:]))
        with self.vfs.lock:
            plan, pins, total = self.vfs.begin_io_read(self.vfs.get(fh), 0, 6000)
        out = self.vfs.finish_io_read(plan, pins, total)
        self.assertEqual(bytes(out), b"\0" * 4096 + b"B" * 1000)
        self.assertEqual(self.store._refs, {})

    def test_l06_empty_read_and_no_chunks(self):
        fh = self._create()
        with self.vfs.lock:
            plan, pins, total = self.vfs.begin_io_read(self.vfs.get(fh), 0, 100)
        self.assertEqual(bytes(self.vfs.finish_io_read(plan, pins, total)), b"")

    def test_l07_write_single_and_cross_chunk(self):
        fh = self._create()
        data = b"X" * 5000
        with self.vfs.lock:
            plan, pins = self.vfs.begin_io_write(self.vfs.get(fh), 100, data)
        written = self.vfs.finish_io_write(plan, pins)
        self.assertEqual(written, 5000)
        self.assertEqual(self.store._refs, {})
        rep = self._flat(self.h.handle(V.PROG_NFS, 3, 6, self._read_args(fh, 100, 5000))[0])
        st, o = V.u32(rep, 0)
        self.assertEqual(st, 0)
        present, o = V.u32(rep, o)
        if present:
            o += 84
        n, o = V.u32(rep, o)
        _eof, o = V.u32(rep, o)
        payload, _ = V.uopaque(rep, o)
        self.assertEqual(payload[:n], data)

    def test_l08_finish_io_write_exception_unpins(self):
        fh = self._create()
        bad = V.HostStore(max_bytes=8 << 20, chunk_bytes=4096)
        v2 = V.Vfs(bad)
        n = v2.create(v2.nodes[1], b"x", "file")
        with v2.lock:
            plan, pins = v2.begin_io_write(n, 0, b"abc")
        def fail(_idx, _off, _data):
            raise RuntimeError("dma failed")
        bad.write = fail
        with self.assertRaises(RuntimeError):
            v2.finish_io_write(plan, pins)
        self.assertEqual(bad._refs, {})
        bad.close()

    # --- L09..L14 handler 契约与并发不阻塞 ---
    @staticmethod
    def _flat(rep):
        return b"".join(rep) if isinstance(rep, list) else bytes(rep)

    def _read_payload(self, rep):
        """READ3resok = status + post_op_attr(4+84) + count + eof + nfs_data3。"""
        st, o = V.u32(rep, 0)
        present, o = V.u32(rep, o)
        if present:
            o += 84
        n, o = V.u32(rep, o)
        _eof, o = V.u32(rep, o)
        payload, _ = V.uopaque(rep, o)
        return st, payload[:n]

    def test_l09_handle_read_matches_nfs_read(self):
        fh = self._create()
        self.h.handle(V.PROG_NFS, 3, 7, self._write_args(fh, 0, b"contract"))
        a = self._read_args(fh, 0, 8)
        r1 = self._flat(self.h.handle(V.PROG_NFS, 3, 6, a)[0])
        r2 = self._flat(self.h.nfs(6, a))
        self.assertEqual(self._read_payload(r1), self._read_payload(r2))

    def test_l10_handle_write_matches_nfs_write(self):
        fh = self._create()
        a = self._write_args(fh, 0, b"w-contract")
        r1 = self.h.handle(V.PROG_NFS, 3, 7, a)[0]
        r2 = self.h.nfs(7, a)
        # wcc 内 mtime/ctime 时间戳不同，逐字段比对 status 与 written
        st1, o1 = V.u32(r1, 0)
        st2, o2 = V.u32(r2, 0)
        self.assertEqual(st1, st2)
        _pre, o1 = V.uopaque(r1, o1)
        _pre, o2 = V.uopaque(r2, o2)
        _post, o1 = V.uopaque(r1, o1)
        _post, o2 = V.uopaque(r2, o2)
        self.assertEqual(V.u32(r1, o1)[0], V.u32(r2, o2)[0])

    def test_l11_metadata_rpc_runs_during_blocked_read_dma(self):
        fh = self._create()
        self.h.handle(V.PROG_NFS, 3, 7, self._write_args(fh, 0, b"z" * 4096))
        entered = threading.Event()
        release = threading.Event()
        orig = self.store.read
        def slow(*args, **kw):
            entered.set()
            release.wait(3)
            return orig(*args, **kw)
        self.store.read = slow
        res = {}
        def reader():
            res["read"] = self.h.handle(V.PROG_NFS, 3, 6, self._read_args(fh, 0, 4096))[0]
        t = threading.Thread(target=reader)
        t.start()
        self.assertTrue(entered.wait(2))
        # READ 的 OpenCL DMA 阻塞期间，元数据 RPC 必须能立刻完成（不再被全局锁挡住）
        t0 = time.time()
        getattr_rep = self.h.handle(V.PROG_NFS, 3, 1, V.pop_(self.root))[0]
        create = self.h.handle(V.PROG_NFS, 3, 8,
                               V.pop_(self.root) + V.pstr(b"parallel")
                               + V.p32(0) + V.p32(1) + V.p32(0o755) + V.p32(0) * 5)
        elapsed = time.time() - t0
        release.set()
        t.join(3)
        self.assertLess(elapsed, 0.3)
        self.assertEqual(V.u32(create[0], 0)[0], 0)
        self.assertEqual(V.u32(getattr_rep, 0)[0], 0)
        self.assertEqual(V.u32(self._flat(res["read"]), 0)[0], 0)

    def test_l12_metadata_rpc_runs_during_blocked_write_dma(self):
        fh = self._create()
        entered = threading.Event()
        release = threading.Event()
        orig = self.store.write
        def slow(*args, **kw):
            entered.set()
            release.wait(3)
            return orig(*args, **kw)
        self.store.write = slow
        t = threading.Thread(target=lambda: self.h.handle(
            V.PROG_NFS, 3, 7, self._write_args(fh, 0, b"q" * 4096)))
        t.start()
        self.assertTrue(entered.wait(2))
        t0 = time.time()
        getattr_rep = self.h.handle(V.PROG_NFS, 3, 1, V.pop_(self.root))[0]
        elapsed = time.time() - t0
        release.set()
        t.join(3)
        self.assertLess(elapsed, 0.3)
        self.assertEqual(V.u32(getattr_rep, 0)[0], 0)

    def test_l13_unlink_during_dma_preserves_data(self):
        fh = self._create()
        self.h.handle(V.PROG_NFS, 3, 7, self._write_args(fh, 0, b"keep" * 1024))
        entered = threading.Event()
        release = threading.Event()
        orig = self.store.read
        def slow(*args, **kw):
            entered.set()
            release.wait(3)
            return orig(*args, **kw)
        self.store.read = slow
        res = {}
        t = threading.Thread(target=lambda: res.update(
            rep=self.h.handle(V.PROG_NFS, 3, 6, self._read_args(fh, 0, 4096))[0]))
        t.start()
        self.assertTrue(entered.wait(2))
        # DMA 期间删除文件：chunk 延迟释放，正在读的 RPC 不得 KeyError
        self.h.handle(V.PROG_NFS, 3, 12, V.pop_(self.root) + V.pstr(b"f.bin"))
        release.set()
        t.join(3)
        self.assertEqual(V.u32(self._flat(res["rep"]), 0)[0], 0)
        self.assertEqual(self.store.used_bytes, 0)

    def test_l14_concurrent_host_store_io(self):
        fh = self._create()
        errs = []
        def worker(i):
            try:
                payload = bytes([65 + i]) * 512
                self.h.handle(V.PROG_NFS, 3, 7, self._write_args(fh, i * 512, payload))
            except Exception as e:
                errs.append(repr(e))
        ts = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in ts: t.start()
        for t in ts: t.join(5)
        self.assertEqual(errs, [])
        rep = self._flat(self.h.handle(V.PROG_NFS, 3, 6, self._read_args(fh, 0, 4096))[0])
        st, o = V.u32(rep, 0)
        self.assertEqual(st, 0)
        present, o = V.u32(rep, o)
        if present:
            o += 84
        n, o = V.u32(rep, o)
        _eof, o = V.u32(rep, o)
        payload, _ = V.uopaque(rep, o)
        self.assertEqual(payload[:n], b"".join(bytes([65 + i]) * 512 for i in range(8)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
