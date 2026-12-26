#!/usr/bin/env python3
"""A 方案独立小分区：卷创建/软链迁移/借用归还覆盖矩阵 P01-P09。"""
import importlib.util
import json
import os
import shutil
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))


def load_mod():
    s = importlib.util.spec_from_file_location("wb_ram_partitions", os.path.join(HERE, ".ram_partitions.py"))
    m = importlib.util.module_from_spec(s)
    s.loader.exec_module(m)
    return m


class PartitionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wb-part-")
        self.m = load_mod()
        self.mounts = {}
        self.dev_seq = [0]
        self.fail_first = [0]
        self.orig_run = self.m.RUN
        self.m.RUN = self._run
        self.m.PART_ROOT = os.path.join(self.tmp, "Partitions")
        self.m.RAM_HOME = self.tmp
        self.m.BACK_ROOT = os.path.join(self.tmp, "backing")
        self.m.INDEX_PATH = os.path.join(self.tmp, "partition_index.json")
        self.m.part_root = lambda: self.m.PART_ROOT
        self.m.index_path = lambda: self.m.INDEX_PATH
        self.env_bak = {k: os.environ.get(k) for k in ("WB_RAM_PARTITION_INDEX", "WB_RAM_PARTITION_ROOT", "WB_RAM_PARTITIONS_FAKE")}
        os.environ["WB_RAM_PARTITION_INDEX"] = self.m.INDEX_PATH
        os.environ["WB_RAM_PARTITION_ROOT"] = self.m.PART_ROOT
        os.environ["WB_RAM_PARTITIONS_FAKE"] = "1"
        os.makedirs(self.m.PART_ROOT, exist_ok=True)

    def tearDown(self):
        self.m.RUN = self.orig_run
        for k, v in self.env_bak.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, argv, timeout=30):
        if argv[:3] == ["/usr/bin/hdiutil", "attach", "-nomount"]:
            if self.fail_first[0] > 0:
                self.fail_first[0] -= 1
                return 1, "", "hdiutil busy"
            self.dev_seq[0] += 1
            dev = "/dev/disk%d" % (100 + self.dev_seq[0])
            self.mounts[dev] = ""
            return 0, dev + "\n", ""
        if argv[:3] == ["/usr/sbin/diskutil", "eraseVolume"]:
            self.mounts[argv[4]] = "/Volumes/" + argv[3]
            return 0, "", ""
        if argv == ["/sbin/mount"]:
            return 0, "\n".join("%s on %s (hfs, local)" % (d, mnt)
                                for d, mnt in self.mounts.items() if mnt) + "\n", ""
        if argv[:1] == ["/sbin/mount"] and "-u" not in argv and len(argv) >= 4:
            self.mounts[argv[-2]] = argv[-1]
            return 0, "", ""
        if argv[:1] == ["/sbin/mount"] and "-u" in argv:
            return 0, "", ""
        if argv[:2] == ["/usr/bin/hdiutil", "detach"]:
            self.mounts.pop(argv[2], None)
            return 0, "", ""
        if argv[:1] == ["/sbin/umount"]:
            for d, mnt in list(self.mounts.items()):
                if mnt == argv[1]:
                    self.mounts[d] = ""
            return 0, "", ""
        return 0, "", ""

    def _make_vol(self, key, size=128):
        r = self.m.create_volume(key, size)
        self.assertTrue(r["ok"], r)
        return r["volume"]

    def _tree(self, path):
        out = {}
        for dp, _, fn in os.walk(path, followlinks=False):
            for name in fn:
                p = os.path.join(dp, name)
                with open(p, encoding="utf-8") as f:
                    out[os.path.relpath(p, path)] = f.read()
        return out

    def test_p01_p02_create_volume_and_retry(self):
        """P01/P02：正常创建与 attach 偶发失败重试。"""
        v = self._make_vol("qq", 256)
        self.assertEqual(v["size_mib"], 256)
        self.assertTrue(self.m.is_mounted(v["mount"]))
        idx = self.m.load_index()
        self.assertEqual(idx["volumes"]["qq"]["status"], "active")
        self.fail_first[0] = 1
        r = self.m.create_volume("wechat", 192)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["volume"]["size_mib"], 192)
        self.fail_first[0] = 5
        r2 = self.m.create_volume("safari", 64)
        self.assertFalse(r2["ok"])
        self.assertNotIn("safari", self.m.load_index()["volumes"])

    def test_p03_p05_migrate_target_cases(self):
        """P03/P04/P05：物理目录、backing 托管软链、外部软链与目标非空。"""
        self._make_vol("qq")
        src = os.path.join(self.tmp, "src", "Caches")
        backing = os.path.join(self.tmp, "backing", "qq_caches")
        os.makedirs(os.path.join(src, "d", "d"))
        open(os.path.join(src, "d", "d", "a.txt"), "w").write("hi")
        t = {"key": "qq_caches", "src": src, "backing": backing, "app": "qq"}
        r = self.m.migrate_target(t, "qq")
        self.assertTrue(r["ok"], r)
        dest = os.path.join(self.m.mount_path("qq"), "qq_caches")
        self.assertTrue(os.path.islink(src) and os.readlink(src) == dest)
        self.assertEqual(self._tree(dest), {"d/d/a.txt": "hi"})
        self.assertFalse(os.path.exists(src + ".old"))

        # 已回退 backing 的托管软链可独立重新纳入（模拟回写清空内存盘卷）
        shutil.rmtree(dest)
        self.m.save_index({"version": 1, "volumes": self.m.load_index()["volumes"], "targets": {}})
        os.unlink(src)
        os.makedirs(backing, exist_ok=True)
        open(os.path.join(backing, "b.txt"), "w").write("back")
        os.symlink(backing, src)
        r2 = self.m.migrate_target(t, "qq")
        self.assertTrue(r2["ok"], r2)
        self.assertEqual(self._tree(dest).get("b.txt"), "back")

        # 外部软链拒绝覆盖
        ext = os.path.join(self.tmp, "external")
        os.makedirs(ext)
        os.unlink(src)
        os.symlink(ext, src)
        r3 = self.m.migrate_target(t, "qq")
        self.assertFalse(r3["ok"])
        self.assertEqual(r3["error"], "external symlink refused")

        # 目标非空拒绝覆盖
        os.unlink(src)
        os.makedirs(src)
        open(os.path.join(src, "new.txt"), "w").write("new")
        r4 = self.m.migrate_target(t, "qq")
        self.assertFalse(r4["ok"])
        self.assertEqual(r4["error"], "destination not empty")

    def test_p06_p07_p09_borrow_return_and_detach_guard(self):
        """P06/P07/P09：借用、归还与活跃软链卸载保护。"""
        self._make_vol("qq", 128)
        self._make_vol("wechat", 128)
        src = os.path.join(self.tmp, "avatar")
        os.makedirs(src)
        with open(os.path.join(src, "face.png"), "w") as f:
            f.write("IMG")
        t = {"key": "qq_avatar", "src": src, "backing": os.path.join(self.tmp, "backing", "qq_avatar"),
             "app": "qq"}
        r = self.m.borrow_target(t, "wechat")
        self.assertTrue(r["ok"], r)
        idx = self.m.load_index()
        self.assertEqual(idx["targets"]["qq_avatar"]["borrowed_from"], "wechat")
        self.assertEqual(idx["targets"]["qq_avatar"]["owner_key"], "qq")
        self.assertTrue(os.path.islink(src) and "_borrow/qq/qq_avatar" in os.readlink(src))
        self.assertEqual(self._tree(os.readlink(src)), {"face.png": "IMG"})

        # 借用期间禁止卸载 donor 卷，防悬空
        self.assertFalse(self.m.detach_volume("wechat")["ok"])
        # 归还到专有卷
        rr = self.m.return_borrowed("qq_avatar")
        self.assertTrue(rr["ok"], rr)
        idx2 = self.m.load_index()
        self.assertIsNone(idx2["targets"]["qq_avatar"]["borrowed_from"])
        self.assertEqual(os.readlink(src), os.path.join(self.m.mount_path("qq"), "qq_avatar"))
        self.assertEqual(self._tree(os.readlink(src)), {"face.png": "IMG"})
        self.assertFalse(os.path.exists(os.path.join(self.m.mount_path("wechat"), "_borrow", "qq", "qq_avatar")))

        # 清理软链后可安全卸载
        os.unlink(src)
        os.makedirs(src)
        self.assertTrue(self.m.detach_volume("wechat")["ok"])
        self.assertEqual(self.m.load_index()["volumes"]["wechat"]["status"], "released")

    def test_p08_allocate_plan(self):
        """P08：索引式调度，优先本卷，不足借用空闲最大卷，装不下则延迟。"""
        items = [
            {"key": "a", "app_key": "qq", "size_mib": 40},
            {"key": "b", "app_key": "wechat", "size_mib": 90},
            {"key": "c", "app_key": "safari", "size_mib": 50},
            {"key": "d", "app_key": "qq", "size_mib": 500},
        ]
        vols = {"qq": 200, "wechat": 100, "safari": 60, "shared": 300}
        plan = self.m.allocate_plan(items, vols, reserve_mib=16)
        self.assertEqual(plan["a"]["vol_key"], "qq")
        self.assertIsNone(plan["a"]["borrowed_from"])
        self.assertEqual(plan["b"]["borrowed_from"], "shared")
        self.assertEqual(plan["c"]["borrowed_from"], "shared")
        self.assertTrue(plan["d"]["deferred"])

    def test_p10_p11_reconcile_and_resize_volume(self):
        """P10/P11：专有卷就绪后自动归还借出内容；独立卷扩容保留软链与数据。"""
        self._make_vol("qq", 64)
        self._make_vol("shared", 256)
        src = os.path.join(self.tmp, "avatar")
        os.makedirs(src)
        with open(os.path.join(src, "face.png"), "w") as f:
            f.write("IMG")
        t = {"key": "qq_avatar", "src": src, "backing": os.path.join(self.tmp, "backing", "qq_avatar"),
             "app": "qq"}
        self.assertTrue(self.m.borrow_target(t, "shared")["ok"])
        # 专有卷扩容到 256MiB 后，reconcile 自动把借出内容搬回
        g = self.m.resize_volume("qq", 256)
        self.assertTrue(g["ok"], g)
        self.assertEqual(self.m.load_index()["volumes"]["qq"]["size_mib"], 256)
        self.assertEqual(self.m.status()["volumes"]["qq"]["mounted"], True)
        self.assertEqual(self.m.status()["borrowed"], ["qq_avatar"])
        rec = self.m.reconcile()
        self.assertTrue(rec["ok"], rec)
        self.assertEqual(rec["returned"], ["qq_avatar"])
        self.assertEqual(self.m.status()["borrowed"], [])
        self.assertEqual(os.readlink(src), os.path.join(self.m.mount_path("qq"), "qq_avatar"))
        self.assertEqual(self._tree(os.readlink(src)), {"face.png": "IMG"})

    def test_p12_p15_partition_link_adopt_and_daemon_tick(self):
        """P12–P15：独立卷链接识别、共享卷平滑转入、apps/writeback 识别、退出即释放。"""
        self._make_vol("system_wetype", 64)
        src = os.path.join(self.tmp, "WeType")
        shared = os.path.join(self.tmp, "shared_ram", "system_wetype")
        back = os.path.join(self.tmp, "backing", "system_wetype")
        os.makedirs(shared)
        with open(os.path.join(shared, "dict.dat"), "w") as f:
            f.write("WETYPE")
        os.makedirs(os.path.dirname(src), exist_ok=True)
        os.symlink(shared, src)
        t = {"key": "system_wetype", "src": src, "backing": back, "app": "System"}
        r = self.m.adopt_from_shared(t, "system_wetype", shared)
        self.assertTrue(r["ok"], r)
        dest = os.path.join(self.m.mount_path("system_wetype"), "system_wetype")
        self.assertTrue(os.path.islink(src) and os.readlink(src) == dest)
        self.assertEqual(self._tree(dest), {"dict.dat": "WETYPE"})
        idx = self.m.load_index()
        self.assertEqual(idx["volumes"]["system_wetype"]["app"], "System")
        self.assertTrue(self.m.linked_partition(src))
        self.assertEqual(self.m.linked_partition(os.path.join(self.tmp, "other")), "")

        # apps.linked / writeback.linked 均识别独立卷软链
        def load(name):
            s = importlib.util.spec_from_file_location(name, os.path.join(HERE, name + ".py"))
            mo = importlib.util.module_from_spec(s)
            s.loader.exec_module(mo)
            return mo
        apps = load(".ram_apps")
        wb = load(".ram_writeback")
        apps._PART_MOD = self.m
        apps._PART_MOD_MTIME = os.path.getmtime(os.path.join(HERE, ".ram_partitions.py"))
        self.assertTrue(apps.linked(src, shared))
        wb._PART_MOD = self.m
        wb._PART_MOD_MTIME = os.path.getmtime(os.path.join(HERE, ".ram_partitions.py"))
        self.assertTrue(wb.linked(src, shared))

        # 守护 tick：活跃软链存在时不释放；断开软链且应用退出后立即释放
        apps.app_running = lambda a: False
        apps.log = lambda *a, **k: None
        self.assertEqual(apps.partition_tick()["released"], [])
        os.unlink(src)
        os.makedirs(src)
        rel = apps.partition_tick()
        self.assertEqual(rel["released"], ["system_wetype"])
        self.assertEqual(self.m.load_index()["volumes"]["system_wetype"]["status"], "released")
        self.assertEqual(self.m.linked_partition(src), "")

    def test_status_contract(self):
        """状态接口暴露卷与借用明细。"""
        self._make_vol("qq", 128)
        s = self.m.status()
        self.assertTrue(s["volumes"]["qq"]["mounted"])
        self.assertEqual(s["targets"], 0)
        self.assertEqual(s["borrowed"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
