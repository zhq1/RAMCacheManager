#!/usr/bin/env python3
"""直读裸显存缓冲模块回归（主机降级后端全量校验；有 GPU 时附加显存往返）。"""
import importlib.util
import os
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class VramDirectTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = load("wb_vram_direct_test", ".vram_direct.py")

    def test_d01_host_backend_offsets_fill_and_bounds(self):
        m = self.m
        with m.open_buffer(1 << 20, force_host=True) as b:
            self.assertEqual(b.kind, "host")  # 降级不得冒充显存
            data = os.urandom(300 * 1024)
            self.assertEqual(b.write(12345, data), len(data))
            self.assertEqual(b.read(12345, len(data)), data)
            # 尾部不串扰：填充 0xAA 后指针前/后保持原值
            b.fill(0, 64, 0xAA)
            self.assertEqual(b.read(0, 64), b"\xaa" * 64)
            self.assertEqual(b.read(12345, 16), data[:16])
            # 越界与负偏移逐类拒绝（读/写分别覆盖）
            for off, ln in ((-1, 1), (b.size, 1), (b.size - 2, 4), (0, -5)):
                with self.assertRaises(ValueError):
                    b.read(off, ln)
            for off in (-1, b.size, b.size - 2):
                with self.assertRaises(ValueError):
                    b.write(off, b"xxxx")
            # 空写不改变数据且在合法偏移不报错
            self.assertEqual(b.write(0, b""), 0)

    def test_d02_host_backend_multi_stage_and_info(self):
        m = self.m
        # stage_bytes 小值强制跨 staging 分片
        b = m.HostDirect(4096, stage_bytes=1024)
        data = bytes((i * 7) & 0xFF for i in range(4096))
        b.write(0, data)
        self.assertEqual(b.read(0, 4096), data)
        self.assertEqual(b.read(1000, 2000), data[1000:3000])
        self.assertEqual(b.bytes_written, 4096)
        self.assertEqual(b.bytes_read, 4096 + 2000)
        info = b.info()
        self.assertEqual(info["kind"], "host")
        self.assertEqual(info["size"], 4096)
        b.close()

    def test_d03_selftest_host_and_optional_vram_roundtrip(self):
        res = self.m.selftest()
        self.assertTrue(res["host"]["ok"])
        # 有 GPU 时显存路径必须往返一致；无 GPU 允许 skipped
        self.assertTrue(res["vram"].get("ok") or res["vram"].get("skipped"), res["vram"])

    def test_d04_open_buffer_falls_back_without_gpu(self):
        # 强制 host：open_buffer 返回 HostDirect；不抛异常（程序不被阻塞）
        b = self.m.open_buffer(64 << 10, force_host=True)
        self.assertIsInstance(b, self.m.HostDirect)
        b.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
