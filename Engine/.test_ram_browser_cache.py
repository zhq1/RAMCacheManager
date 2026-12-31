#!/usr/bin/env python3
"""浏览器/Chromium 内核缓存 → 内存盘（.ram_browser_cache.py）单元测试。"""
import importlib.util
import json
import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("wb_browser_cache",
                                              os.path.join(HERE, ".ram_browser_cache.py"))
B = importlib.util.module_from_spec(spec)
spec.loader.exec_module(B)


class BrowserCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wb_bcache_", dir="/tmp")
        self.old_env = {k: os.environ.get(k) for k in (
            "HOME", "WB_RAM_HOME", "WB_RAM_MNT", "WB_BROWSER_VRAM_MNT",
            "WB_BROWSER_RAM_TEST", "WB_BROWSER_RAM_MIB", "WB_BROWSER_SKIP_LSOF",
            "WB_BROWSER_RECENT_WRITE_SEC", "WB_BROWSER_CACHE_STATE",
            "WB_BROWSER_CACHE_LOG")}
        self.home = os.path.join(self.tmp, "home")
        self.ram_home = os.path.join(self.tmp, "ramhome")
        self.vol = os.path.join(self.tmp, "vol")
        self.vram = os.path.join(self.tmp, "vram")
        for d in (self.home, self.ram_home, self.vol, self.vram,
                  os.path.join(self.ram_home, "logs")):
            os.makedirs(d, exist_ok=True)
        os.environ["HOME"] = self.home
        os.environ["WB_RAM_HOME"] = self.ram_home
        os.environ["WB_RAM_MNT"] = os.path.join(self.home, "shared")
        os.environ["WB_BROWSER_VRAM_MNT"] = self.vram
        os.environ["WB_BROWSER_RAM_TEST"] = "1"
        os.environ["WB_BROWSER_RAM_MIB"] = "256"
        os.environ["WB_BROWSER_SKIP_LSOF"] = "1"
        os.environ["WB_BROWSER_RECENT_WRITE_SEC"] = "0"
        os.environ["WB_BROWSER_CACHE_STATE"] = os.path.join(self.ram_home, "logs", "browser_cache.json")
        os.environ["WB_BROWSER_CACHE_LOG"] = os.path.join(self.ram_home, "logs", "browser_cache.log")
        os.makedirs(os.environ["WB_RAM_MNT"], exist_ok=True)
        self._write_index()
        B._DISCOVER_CACHE["ts"] = 0.0
        B._DISCOVER_CACHE["paths"] = []
        self._saved_consts = (B.RECENT_WRITE_SEC, B.DISCOVER_TTL)
        B.RECENT_WRITE_SEC = 0.0

    def tearDown(self):
        for k, v in self.old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        B.RECENT_WRITE_SEC, B.DISCOVER_TTL = self._saved_consts
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_index(self):
        idx = {"volumes": {"browser": {
            "key": "browser", "mount": self.vol, "status": "active",
            "kind": "webcache", "size_mib": 256}}, "targets": {}}
        with open(os.path.join(self.ram_home, "partition_index.json"), "w", encoding="utf-8") as f:
            json.dump(idx, f)

    def _mk(self, *parts, data=b"cache-data"):
        p = os.path.join(self.home, *parts)
        os.makedirs(p, exist_ok=True)
        with open(os.path.join(p, "data_0"), "wb") as f:
            f.write(data)
        return p

    def test_b01_discovery_generic_and_nested(self):
        cases = [
            ("Library/Caches/SomeVendor/SomeApp/Default/Cache", True),
            ("Library/Caches/SomeVendor/SomeApp/Default/Code Cache", True),
            ("Library/Application Support/SomeVendor/SomeApp/Default/GPUCache", True),
            ("Library/Application Support/SomeVendor/SomeApp/Default/Partitions/webview-1/DawnGraphiteCache", True),
            ("Library/Caches/profiles/webview_abc/Code Cache", True),
            (".hiddenapp/session/Cache", True),
            (".hiddenapp/session/Partitions/agent-webview/Code Cache", True),
            ("Library/Containers/com.example.app/Data/Library/Caches/App/Box/Cache", True),
            ("Library/Containers/com.example.app/Data/Documents/app_data/radium/web/profiles/p1/GPUCache", True),
            # 非缓存叶子不纳管
            ("Library/Caches/SomeVendor/SomeApp/Default/IndexedDB", False),
            ("Library/Caches/SomeVendor/SomeApp/Default/Cookies", False),
            ("Library/Application Support/SomeVendor/SomeApp/Default/Local Storage", False),
        ]
        for rel, want in cases:
            p = self._mk(*rel.split("/"))
            if want and rel.endswith("GPUCache"):
                pass
        # 非缓存文件/目录不产生候选
        paths = B.discover_candidates(refresh=True)
        rels = {os.path.relpath(p, self.home).replace(os.sep, "/") for p in paths}
        for rel, want in cases:
            if want:
                self.assertIn(rel, rels, rel)
            else:
                self.assertNotIn(rel, rels, rel)
        # 已链接到共享内存盘的 Chrome 缓存不重复纳入
        chrome = os.path.join(self.home, "Library/Caches/Google/Chrome/Default")
        os.makedirs(chrome, exist_ok=True)
        os.makedirs(os.path.join(os.environ["WB_RAM_MNT"], "Default/Default/Cache"), exist_ok=True)
        os.symlink(os.path.join(os.environ["WB_RAM_MNT"], "Default/Default/Cache"),
                   os.path.join(chrome, "Cache"))
        self.assertEqual(B._classify(os.path.join(chrome, "Cache"))[0], "already_ram")

    def test_b02_migrate_real_dir_and_idempotent(self):
        src = self._mk(".app/session/Cache")
        before = B._tree_size_bytes(src)
        rep = B.tick(refresh=True)
        self.assertTrue(rep["ok"])
        self.assertEqual(len(rep["migrated"]), 1, rep)
        self.assertTrue(os.path.islink(src))
        dest = os.readlink(src)
        self.assertTrue(dest.startswith(self.vol + os.sep))
        self.assertTrue(os.path.isfile(os.path.join(dest, "data_0")))
        self.assertFalse(os.path.exists(src + B.BACKUP_SUFFIX))
        self.assertEqual(B._tree_size_bytes(dest), before)
        st = B._load_state()
        self.assertIn(src, st["entries"])
        rep2 = B.tick(refresh=True)
        self.assertEqual(rep2["migrated"], [])
        self.assertGreaterEqual(rep2["already_ram"], 1)

    def test_b03_busy_skipped_and_gpu_in_use_skipped(self):
        cache = self._mk(".app/session/Cache")
        cache_file = os.path.join(cache, "data_0")
        with mock.patch.object(B, "_open_paths", return_value={cache_file}):
            rep = B.tick(refresh=True)
        self.assertFalse(os.path.islink(cache), "有打开句柄不得换链")
        self.assertTrue(any(s.get("reason") == "busy" for s in rep["skipped"]))
        # GPU 被占用时跳过，未占用的 Cache 仍迁移
        gpu = self._mk(".app/session/GPUCache")
        with mock.patch.object(B, "_open_paths", return_value={os.path.join(gpu, "data_0")}):
            rep = B.tick(refresh=True)
        self.assertTrue(os.path.islink(cache), rep)
        self.assertFalse(os.path.islink(gpu))
        self.assertTrue(any(s.get("reason") in ("gpu_in_use", "busy") and s.get("src") == gpu
                            for s in rep["skipped"]), rep)

    def test_b04_vram_link_migrated_to_ram_and_map_cleaned(self):
        real_vram = os.path.join(self.vram, "_social/_importance/abc123")
        os.makedirs(real_vram, exist_ok=True)
        with open(os.path.join(real_vram, "data_0"), "wb") as f:
            f.write(b"gpu-cache")
        src = os.path.join(self.home, "Library/Application Support/App/Default")
        os.makedirs(src, exist_ok=True)
        link = os.path.join(src, "GPUCache")
        os.symlink(real_vram, link)
        with open(os.path.join(self.ram_home, "social_vram_map.json"), "w", encoding="utf-8") as f:
            json.dump({link: {"target": real_vram, "direct": True}}, f)
        rep = B.tick(refresh=True)
        self.assertEqual(len(rep["migrated"]), 1, rep)
        self.assertTrue(os.path.islink(link))
        dest = os.readlink(link)
        self.assertTrue(dest.startswith(self.vol + os.sep))
        self.assertFalse(dest.startswith(self.vram))
        self.assertTrue(os.path.isfile(os.path.join(dest, "data_0")))
        self.assertFalse(os.path.exists(real_vram), "旧显存目录应清理")
        with open(os.path.join(self.ram_home, "social_vram_map.json"), encoding="utf-8") as f:
            smap = json.load(f)
        self.assertNotIn(link, smap)

    def test_b05_dangling_legacy_link_repaired_into_ram(self):
        src = os.path.join(self.home, ".app/session/Partitions/p1")
        os.makedirs(src, exist_ok=True)
        link = os.path.join(src, "Cache")
        os.symlink("/tmp/wb_br_missing/vram/_social/x/Cache", link)
        self.assertEqual(B._classify(link)[0], "dangling")
        rep = B.tick(refresh=True)
        self.assertEqual(len(rep["migrated"]), 1, rep)
        self.assertTrue(os.path.islink(link))
        dest = os.readlink(link)
        self.assertTrue(dest.startswith(self.vol + os.sep))
        self.assertTrue(os.path.isdir(dest))

    def test_b06_restore_all_returns_local_dir_with_content(self):
        src = self._mk(".app/session/Code Cache")
        B.tick(refresh=True)
        self.assertTrue(os.path.islink(src))
        rep = B.restore()
        self.assertEqual(rep["restored"], [src])
        self.assertFalse(os.path.islink(src))
        self.assertTrue(os.path.isdir(src))
        self.assertTrue(os.path.isfile(os.path.join(src, "data_0")))
        self.assertEqual(B._load_state()["entries"], {})

    def test_b07_auto_create_volume_when_missing(self):
        self._write_index()
        # 删除卷记录，验证按待迁移总量自动申请容量
        with open(os.path.join(self.ram_home, "partition_index.json"), "w", encoding="utf-8") as f:
            json.dump({"volumes": {}, "targets": {}}, f)
        self._mk(".app/session/Cache")
        created = {}

        def fake_create(key, size):
            created["key"] = key
            created["size"] = size
            os.makedirs(self.vol, exist_ok=True)
            self._write_index()
            return {"ok": True, "volume": {"key": key, "mount": self.vol, "size_mib": size}}

        with mock.patch.object(B, "_create_volume", side_effect=fake_create):
            rep = B.tick(refresh=True)
        self.assertEqual(created.get("key"), "browser")
        self.assertGreaterEqual(created.get("size", 0), 128)
        self.assertEqual(len(rep["migrated"]), 1, rep)
        with open(os.path.join(self.ram_home, "partition_index.json"), encoding="utf-8") as f:
            idx = json.load(f)
        self.assertEqual(idx["volumes"]["browser"].get("kind"), "webcache")

    def test_b08_trim_deletes_old_cache_files_only(self):
        old = os.path.join(self.vol, "a", "old.bin")
        new = os.path.join(self.vol, "a", "new.bin")
        os.makedirs(os.path.dirname(old), exist_ok=True)
        with open(old, "wb") as f:
            f.write(b"x" * 4096)
        with open(new, "wb") as f:
            f.write(b"y" * 4096)
        past = time.time() - 3600
        os.utime(old, (past, past))
        r = B.trim_volume(self.vol, min_free_mib=1e9, target_free_mib=1e9,
                          min_age_sec=120)
        self.assertGreaterEqual(r["deleted"], 1)
        self.assertFalse(os.path.exists(old), "旧缓存应删除")
        self.assertTrue(os.path.exists(new), "新缓存不得删")

    def test_b09_heal_nested_partitions_and_no_touch_non_cache(self):
        os.makedirs(os.path.join(self.home, ".app/session"), exist_ok=True)
        keep = os.path.join(self.home, ".app/session/Cookies")
        with open(keep, "w", encoding="utf-8") as f:
            f.write("secret")
        src = self._mk(".app/session/Partitions/webview-1/Cache")
        B.tick(refresh=True)
        self.assertTrue(os.path.islink(src))
        self.assertTrue(os.path.isfile(keep) and not os.path.islink(keep))
        with open(keep, encoding="utf-8") as f:
            self.assertEqual(f.read(), "secret")


    def test_b10_cleanup_stale_tier_baks_only_invalid_ones(self):
        """B10：仅清理失效的 .wb_direct_bak（源为真目录/指向内存盘/源缺失不做清理的保留）；
        仍指向显存的备份位保留；编号备份位同样清理；受单轮文件预算限制。"""
        base = os.path.join(self.tmp, "baks")
        os.makedirs(base)

        def mkdir_files(p, n, size=65536):
            os.makedirs(p, exist_ok=True)
            for i in range(n):
                with open(os.path.join(p, "f%d.bin" % i), "wb") as f:
                    f.write(b"X" * size)

        # 1) 源为真实目录（已回物理盘）：清理
        real = os.path.join(base, "leaf_real")
        mkdir_files(real, 2)
        real_bak = real + ".wb_direct_bak"
        mkdir_files(real_bak, 3)
        # 2) 源软链指向内存盘（非显存）：清理
        ram_tgt = os.path.join(base, "ram_target")
        mkdir_files(ram_tgt, 1)
        link_ram = os.path.join(base, "leaf_ram")
        os.symlink(ram_tgt, link_ram)
        ram_bak = link_ram + ".wb_direct_bak"
        mkdir_files(ram_bak, 4)
        # 3) 源软链仍指向显存卷：保留
        vram_tgt = os.path.join(self.vram, "t1")
        mkdir_files(vram_tgt, 1)
        link_vram = os.path.join(base, "leaf_vram")
        os.symlink(vram_tgt, link_vram)
        vram_bak = link_vram + ".wb_direct_bak"
        mkdir_files(vram_bak, 2)
        # 4) 编号备份位（源真目录）：清理
        num = os.path.join(base, "leaf_num")
        mkdir_files(num, 2)
        num_bak = num + ".wb_direct_bak.1"
        mkdir_files(num_bak, 1)
        # 5) 源缺失：保留备份（悬空恢复用）
        miss = os.path.join(base, "leaf_missing")
        miss_bak = miss + ".wb_direct_bak"
        mkdir_files(miss_bak, 2)
        cands = [real, link_ram, link_vram, num, miss]
        out = B._cleanup_stale_tier_baks(cands, max_files=1000)
        self.assertFalse(os.path.exists(real_bak))
        self.assertFalse(os.path.exists(ram_bak))
        self.assertFalse(os.path.exists(num_bak))
        self.assertTrue(os.path.isdir(vram_bak), "仍指向显存的回滚位必须保留")
        self.assertEqual(len(os.listdir(vram_bak)), 2)
        self.assertTrue(os.path.isdir(miss_bak), "源缺失时备份必须保留")
        self.assertEqual(out["files"], 3 + 4 + 1)
        self.assertGreater(out["mib"], 0.0)
        # 6) 预算限制：单轮最多删 max_files 个文件
        budget_dir = os.path.join(base, "leaf_budget")
        mkdir_files(budget_dir, 2)
        budget_bak = budget_dir + ".wb_direct_bak"
        mkdir_files(budget_bak, 10)
        out2 = B._cleanup_stale_tier_baks([budget_dir], max_files=3)
        self.assertEqual(out2["files"], 3)
        self.assertTrue(os.path.isdir(budget_bak))
        self.assertEqual(sum(len(fs) for _, _, fs in os.walk(budget_bak)), 7)
        out3 = B._cleanup_stale_tier_baks([budget_dir], max_files=100)
        self.assertEqual(out3["files"], 7)
        self.assertFalse(os.path.exists(budget_bak))

    def test_b11_ensure_volume_uses_learned_initial_with_budget_cap(self):
        """B11：浏览器缓存卷新建时结合多次学习值预创建，并受总预算封顶；样本不足维持最小卷。"""
        import json as _json
        logs = os.path.join(self.ram_home, "日志")
        os.makedirs(logs, exist_ok=True)
        coord = os.path.join(logs, "ram_coordinator.json")

        def put(learned):
            with open(coord, "w", encoding="utf-8") as f:
                _json.dump({"learned": learned}, f)

        calls = []
        def fake_create(key, size):
            calls.append((key, size))
            return {"ok": True, "volume": {"key": key, "size_mib": size, "mount": self.vol}}
        os.environ["WB_BROWSER_RAM_MIB"] = "512"
        put({"part:browser": {"samples": 10, "p90": 120, "peak": 130}})
        with mock.patch.object(B, "volume_mounts", return_value=[]), \
             mock.patch.object(B, "_create_volume", side_effect=fake_create):
            B.ensure_volume(0.0)
        # 120*1.35=162 > 130*1.15=149.5 → ceil162→档位4→164 → 浏览器按 8MiB 对齐 168
        self.assertEqual(calls[-1], ("browser", 168))
        # 样本不足 → 不采信学习值，维持最小卷 128MiB
        calls.clear()
        put({"part:browser": {"samples": 3, "p90": 120, "peak": 130}})
        with mock.patch.object(B, "volume_mounts", return_value=[]), \
             mock.patch.object(B, "_create_volume", side_effect=fake_create):
            B.ensure_volume(0.0)
        self.assertEqual(calls[-1], ("browser", 128))
        # 预算封顶：预算 128 时学习值不得越界
        calls.clear()
        os.environ["WB_BROWSER_RAM_MIB"] = "128"
        put({"part:browser": {"samples": 10, "p90": 300, "peak": 320}})
        with mock.patch.object(B, "volume_mounts", return_value=[]), \
             mock.patch.object(B, "_create_volume", side_effect=fake_create):
            B.ensure_volume(0.0)
        self.assertEqual(calls[-1], ("browser", 128))
    def test_b12_high_water_proactive_trim(self):
        """高水位（>=88%）主动按最旧 LRU 清理到低水位；低水位不动。"""
        d = os.path.join(self.vol, "a")
        os.makedirs(d, exist_ok=True)
        old = os.path.join(d, "old.bin")
        new = os.path.join(d, "new.bin")
        with open(old, "wb") as f:
            f.truncate(4 * 1024 * 1024)
        with open(new, "wb") as f:
            f.truncate(4 * 1024 * 1024)
        past = time.time() - 3600
        os.utime(old, (past, past))
        os.utime(new, (time.time(), time.time()))
        self.assertTrue(B.volume_mounts(), "测试卷应被 volume_mounts 枚举")
        B._HW_COOLDOWN.clear()
        with mock.patch.object(B, "_vol_usage_mib", return_value=(100.0, 92.0, 8.0)), \
             mock.patch.object(B, "_free_mib", return_value=8.0):
            out = B.trim_high_water(now=10000.0)
        self.assertTrue(out, "高水位应触发清理")
        self.assertEqual(out[0]["mount"], self.vol)
        self.assertFalse(os.path.exists(old), "最旧缓存应删除")
        self.assertTrue(os.path.exists(new), "过新文件不得删")
        self.assertIn(self.vol, B._HW_COOLDOWN, "free 未回升应触发冷却")
        with mock.patch.object(B, "_vol_usage_mib", return_value=(100.0, 92.0, 8.0)), \
             mock.patch.object(B, "_free_mib", return_value=8.0):
            out2 = B.trim_high_water(now=10010.0)
        self.assertEqual(out2, [], "冷却期内不得重复删除")
        B._HW_COOLDOWN.clear()
        with mock.patch.object(B, "_vol_usage_mib", return_value=(100.0, 50.0, 50.0)), \
             mock.patch.object(B, "_free_mib", return_value=50.0):
            out3 = B.trim_high_water(now=50000.0)
        self.assertEqual(out3, [], "低水位不得清理")


if __name__ == "__main__":
    unittest.main(verbosity=2)
