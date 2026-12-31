#!/usr/bin/env python3
"""A 方案独立小分区：卷创建/软链迁移/借用归还覆盖矩阵 P01-P09。"""
import hashlib
import importlib.util
import json
import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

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
        self.fail_mount_once = [False]
        self.orig_run = self.m.RUN
        self.m.RUN = self._run
        self.m._RESIZE_FAIL_AT = {}
        # 生产默认 0.05/0.5MiB；既有搬移逻辑用例显式归零保持原覆盖语义，阈值由 P110/P111 独立验证
        self.m.POOL_MIN_OFFLOAD_MIB = 0.0
        self.m.MICRO_MIN_OFFLOAD_MIB = 0.0
        self.m.PART_ROOT = os.path.join(self.tmp, "Partitions")
        self.m.RAM_HOME = self.tmp
        self.m.BACK_ROOT = os.path.join(self.tmp, "backing")
        self.m.INDEX_PATH = os.path.join(self.tmp, "partition_index.json")
        self.m.SHARED_MNT = os.path.join(self.tmp, "shared_ram")
        self.m.part_root = lambda: self.m.PART_ROOT
        self.m.index_path = lambda: self.m.INDEX_PATH
        self.env_bak = {k: os.environ.get(k) for k in (
            "WB_RAM_PARTITION_INDEX", "WB_RAM_PARTITION_ROOT", "WB_RAM_PARTITIONS_FAKE", "WB_RAM_MNT",
            "WB_RAM_MEM_PHYS_MIB", "WB_RAM_MEM_AVAIL_MIB", "WB_RAM_MEM_SWAP_USED_MIB",
            "WB_RAM_MEM_SWAPOUT_PPS", "WB_RAM_MEM_SWAPIN_PPS")}
        os.environ["WB_RAM_PARTITION_INDEX"] = self.m.INDEX_PATH
        os.environ["WB_RAM_PARTITION_ROOT"] = self.m.PART_ROOT
        os.environ["WB_RAM_PARTITIONS_FAKE"] = "1"
        os.environ["WB_RAM_MNT"] = self.m.SHARED_MNT
        # 固定内存压力口径：测试不随宿主/CI 机器可用内存波动
        os.environ["WB_RAM_MEM_PHYS_MIB"] = "16384"
        os.environ["WB_RAM_MEM_AVAIL_MIB"] = "8192"
        os.environ["WB_RAM_MEM_SWAP_USED_MIB"] = "0"
        os.environ["WB_RAM_MEM_SWAPOUT_PPS"] = "0"
        os.environ["WB_RAM_MEM_SWAPIN_PPS"] = "0"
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
            if self.fail_mount_once[0] and argv[-1].endswith(os.sep + "qq"):
                self.fail_mount_once[0] = False
                return 1, "", "injected remount failure"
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
        self.assertIn("QQ", s["policies"])
        self.assertIn("WorkBuddy", s["policies"])

    def _backing_target(self, key, content="DATA"):
        src = os.path.join(self.tmp, "src", key)
        back = os.path.join(self.tmp, "backing", key)
        os.makedirs(back, exist_ok=True)
        with open(os.path.join(back, "a.txt"), "w") as f:
            f.write(content)
        os.makedirs(os.path.dirname(src), exist_ok=True)
        os.symlink(back, src)
        return {"key": key, "src": src, "backing": back,
                "ram": os.path.join(self.m.SHARED_MNT, "Apps", key),
                "app": "QQ", "name": "qq/" + key, "policy": "writeback"}

    def _shared_target(self, key, content="SHARED", app="WorkBuddy"):
        src = os.path.join(self.tmp, "src", key)
        shared = os.path.join(self.m.SHARED_MNT, "Apps", key)
        os.makedirs(shared, exist_ok=True)
        with open(os.path.join(shared, "a.txt"), "w") as f:
            f.write(content)
        os.makedirs(os.path.dirname(src), exist_ok=True)
        os.symlink(shared, src)
        return {"key": key, "src": src, "backing": os.path.join(self.tmp, "backing", key),
                "app": app, "name": "workbuddy/" + key}

    def test_p16_p19_switch_qq_backing_targets_and_idempotent(self):
        """P16/P19：QQ 4 目标 backing 软链逐一迁入独立卷，重复调用幂等。"""
        keys = ("qq_caches", "qq_logs", "qq_qq_cache", "qq_qq_log")
        tgts = [self._backing_target(k, "V-" + k) for k in keys]
        r = self.m.switch_app_volume("QQ", tgts)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["vol_key"], "qq")
        self.assertEqual(sorted(r["switched"]), sorted(keys))
        self.assertEqual(r["failed"], [])
        self.assertEqual(self.m.load_index()["volumes"]["qq"]["size_mib"], 2)
        for t in tgts:
            dest = os.path.join(self.m.mount_path("qq"), t["key"])
            self.assertEqual(os.readlink(t["src"]), dest)
            self.assertEqual(self._tree(dest), {"a.txt": "V-" + t["key"]})
            self.assertEqual(os.listdir(t["backing"]), [])
        r2 = self.m.switch_app_volume("QQ", tgts)
        self.assertTrue(r2["ok"], r2)
        self.assertEqual(sorted(r2["already"]), sorted(keys))
        self.assertEqual(r2["switched"], [])

    def test_p17_switch_workbuddy_from_shared_zero_disk_write(self):
        """P17：WorkBuddy 共享卷目标 RAM→RAM 迁移，不写真实 backing。"""
        keys = ("workbuddy_caches", "workbuddy_app_support", "workbuddy_http")
        tgts = [self._shared_target(k, "S-" + k) for k in keys]
        r = self.m.switch_app_volume("WorkBuddy", tgts)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["vol_key"], "workbuddy")
        self.assertEqual(sorted(r["switched"]), sorted(keys))
        for t in tgts:
            dest = os.path.join(self.m.mount_path("workbuddy"), t["key"])
            self.assertEqual(os.readlink(t["src"]), dest)
            self.assertEqual(self._tree(dest), {"a.txt": "S-" + t["key"]})
            self.assertFalse(os.path.exists(t["backing"]))
        st = self.m.app_status(targets=tgts, running={"WorkBuddy": False})
        self.assertTrue(st["WorkBuddy"]["mounted"])
        self.assertEqual(st["WorkBuddy"]["linked_count"], 3)
        self.assertEqual(st["WorkBuddy"]["pending_count"], 0)

    def test_p20_switch_partial_failure_does_not_stop_others(self):
        """P20：外部软链、真实目录、不存在目录混合，逐一处理不中断。"""
        real = os.path.join(self.tmp, "real_dir")
        os.makedirs(real)
        with open(os.path.join(real, "x.txt"), "w") as f:
            f.write("REAL")
        ext = os.path.join(self.tmp, "external")
        os.makedirs(ext)
        ext_src = os.path.join(self.tmp, "src", "ext")
        os.makedirs(os.path.dirname(ext_src), exist_ok=True)
        os.symlink(ext, ext_src)
        tgts = [
            {"key": "ext", "src": ext_src, "backing": os.path.join(self.tmp, "backing", "ext"),
             "app": "QQ", "name": "qq/ext"},
            {"key": "real", "src": real, "backing": os.path.join(self.tmp, "backing", "real"),
             "app": "QQ", "name": "qq/real"},
            {"key": "missing", "src": os.path.join(self.tmp, "nope"),
             "backing": os.path.join(self.tmp, "backing", "missing"), "app": "QQ", "name": "qq/missing"},
        ]
        r = self.m.switch_app_volume("QQ", tgts)
        self.assertFalse(r["ok"])
        self.assertEqual(r["failed"], ["ext"])
        self.assertEqual(r["switched"], ["real"])
        self.assertEqual(r["skipped"], ["missing"])
        self.assertEqual(os.readlink(ext_src), ext)
        self.assertEqual(self._tree(os.path.join(self.m.mount_path("qq"), "real")), {"x.txt": "REAL"})

    def test_p21_auto_grow_on_low_free(self):
        """P21：专有卷剩余不足 1MiB 护栏时按自适应档位扩容。"""
        self._make_vol("qq", 64)
        orig_free = self.m.free_mib
        self.m.free_mib = lambda mnt: 1.0
        try:
            t = self._backing_target("qq_caches", "GROW")
            r = self.m.switch_app_volume("QQ", [t])
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["size_mib"], 68)
            self.assertEqual(self.m.load_index()["volumes"]["qq"]["size_mib"], 68)
            self.assertEqual(self._tree(os.path.join(self.m.mount_path("qq"), "qq_caches")), {"a.txt": "GROW"})
        finally:
            self.m.free_mib = orig_free

    def _load_apps(self):
        s = importlib.util.spec_from_file_location("wb_apps_for_switch_test", os.path.join(HERE, ".ram_apps.py"))
        m = importlib.util.module_from_spec(s)
        s.loader.exec_module(m)
        m._PART_MOD = self.m
        m._PART_MOD_MTIME = os.path.getmtime(os.path.join(HERE, ".ram_partitions.py"))
        m.log = lambda *a, **k: None
        m._PARTITION_SWITCH_PREV = {}
        m._PARTITION_SWITCH_LAST = {}
        m._RECLAIM_IDLE_ROUNDS = {}
        m._RECLAIM_WAIT_RUNNING = set()
        return m

    def test_p22_p23_partition_switch_tick_exit_edge(self):
        """P22/P23：运行中跳过、冷启动补齐、退出边沿自动切换。"""
        apps = self._load_apps()
        t_qq = self._backing_target("qq_caches", "Q")
        t_wb = self._shared_target("workbuddy_caches", "W")
        apps.TARGETS = [t_qq, t_wb]
        apps.app_running = lambda a: True
        r = apps.partition_switch_tick(now=1000)
        self.assertIn({"app": "QQ", "reason": "running"}, r["skipped"])
        self.assertIn({"app": "WorkBuddy", "reason": "running"}, r["skipped"])
        self.assertEqual(self.m.load_index()["volumes"], {})
        apps.app_running = lambda a: False
        r2 = apps.partition_switch_tick(now=1005)
        self.assertGreaterEqual(len(r2["switched"]), 2)
        self.assertIn("QQ", [x["app"] for x in r2["switched"]])
        self.assertIn("WorkBuddy", [x["app"] for x in r2["switched"]])
        self.assertEqual(os.readlink(t_qq["src"]), os.path.join(self.m.mount_path("qq"), "qq_caches"))
        # 小块目标可合并进已挂载卷富余空间（_borrow 透明软链）；不得悬空，内容必须可读
        wb_link = os.readlink(t_wb["src"])
        self.assertTrue(
            wb_link == os.path.join(self.m.mount_path("workbuddy"), "workbuddy_caches")
            or "_borrow/WorkBuddy/workbuddy_caches" in wb_link, wb_link)
        self.assertEqual(self._tree(wb_link), {"a.txt": "W"})
        # 退出边沿：先运行中，再退出且新增目标，自动补齐
        apps.app_running = lambda a: True
        apps.partition_switch_tick(now=1010)
        t_qq2 = self._backing_target("qq_logs", "Q2")
        apps.TARGETS = [t_qq, t_qq2, t_wb]
        apps.app_running = lambda a: False
        r3 = apps.partition_switch_tick(now=1045)
        self.assertIn({"app": "QQ", "vol_key": "qq", "targets": ["qq_logs"]}, r3["switched"])
        self.assertEqual(self._tree(os.path.join(self.m.mount_path("qq"), "qq_logs")), {"a.txt": "Q2"})

    def test_p25_linked_ram_flush_uses_partition_dest(self):
        """P25：独立卷目标 flush 同步真实卷目录，不误用空共享卷路径。"""
        apps = self._load_apps()
        t = self._backing_target("qq_caches", "FLUSH")
        self.assertTrue(self.m.switch_app_volume("QQ", [t])["ok"])
        cmd_seen = []
        def fake_run(cmd, timeout=15):
            cmd_seen.append(cmd)
            return 0, "", ""
        apps._run = fake_run
        apps.ram_mounted = lambda: True
        apps.read_state = lambda: {}
        apps._record_backing = lambda **k: None
        apps._FLUSH_TS = {}
        apps.snapshot = lambda p: {"a.txt": (os.path.getsize(os.path.join(p, "a.txt")), 0.0)} if os.path.isfile(os.path.join(p, "a.txt")) else {}
        apps.changed_bytes = lambda b, r: 5
        apps.flush_target(t, force=True)
        self.assertTrue(cmd_seen, "rsync should be invoked")
        src = cmd_seen[0][-2].rstrip("/")
        self.assertEqual(src, os.path.join(self.m.mount_path("qq"), "qq_caches"))
        self.assertNotEqual(src, t["ram"])

    def test_p30_p31_sync_finder_root_logical(self):
        """P30/P31：Finder 统一逻辑视图按程序聚合，物理分块透明；失效软链清理且不覆盖用户文件。"""
        t_qq = self._backing_target("qq_caches", "Q")
        t_wb = self._shared_target("workbuddy_caches", "W")
        self.m.FINDER_ROOT = os.path.join(self.tmp, "finder_root")
        self.m.LOGICAL_ROOT = os.path.join(self.tmp, "logical_root")
        os.environ.pop("WB_RAM_PARTITIONS_FAKE", None)
        try:
            r = self.m.sync_finder_root(targets=[t_qq, t_wb], include_identities=False)
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["entries"], ["QQ", "WorkBuddy"])
            qq_dir = os.path.join(self.m.LOGICAL_ROOT, "QQ")
            self.assertEqual(os.readlink(os.path.join(self.m.FINDER_ROOT, "QQ")), qq_dir)
            self.assertEqual(os.readlink(os.path.join(qq_dir, "qq_caches")),
                             os.path.realpath(t_qq["src"]))
            self.assertEqual(os.readlink(os.path.join(self.m.LOGICAL_ROOT, "WorkBuddy", "workbuddy_caches")),
                             os.path.realpath(t_wb["src"]))
            # 旧式物理卷入口被清理；用户真实文件保留
            os.symlink(self.m.mount_path("qq"), os.path.join(self.m.FINDER_ROOT, "旧卷入口"))
            keep = os.path.join(self.m.FINDER_ROOT, "我的文件")
            with open(keep, "w") as f:
                f.write("KEEP")
            r2 = self.m.sync_finder_root(targets=[t_qq, t_wb], include_identities=False)
            self.assertIn("旧卷入口", r2["removed"])
            self.assertFalse(os.path.islink(os.path.join(self.m.FINDER_ROOT, "旧卷入口")))
            self.assertTrue(os.path.isfile(keep))
            with open(keep, encoding="utf-8") as f:
                self.assertEqual(f.read(), "KEEP")
            # 切换后逻辑软链自动跟随新物理落点，程序路径不变
            self.assertTrue(self.m.switch_app_volume("QQ", [t_qq])["ok"])
            self.m.sync_finder_root(targets=[t_qq, t_wb], include_identities=False)
            self.assertEqual(os.readlink(os.path.join(qq_dir, "qq_caches")),
                             os.path.realpath(os.path.join(self.m.mount_path("qq"), "qq_caches")))
        finally:
            os.environ["WB_RAM_PARTITIONS_FAKE"] = "1"

    def test_p32_p33_auto_scale_grow_and_shrink(self):
        """P32/P33：主动水位（25% / ≤8MiB）提前 1.5x 扩容，扩容冷却后低负载按真实占用紧贴缩容。"""
        self._make_vol("qq", 128)
        orig_free = self.m.free_mib
        self.m.free_mib = lambda mnt: 0.5
        try:
            r = self.m.auto_scale_volumes()
            self.assertEqual(r["events"], [{"key": "qq", "action": "grow", "from": 128, "to": 192}])
            self.assertEqual(self.m.load_index()["volumes"]["qq"]["size_mib"], 192)
            # 扩容冷却期内低占用不缩容，防止刚扩即缩振荡
            self.m.free_mib = lambda mnt: 182.0
            self.assertEqual(self.m.auto_scale_volumes()["events"], [])
        finally:
            self.m.free_mib = orig_free
        self.m._GROWN_AT.clear()  # 模拟 30min 冷却结束
        self.m.free_mib = lambda mnt: 182.0  # used=10/192=5.2% < 40%
        try:
            r2 = self.m.auto_scale_volumes()
            self.assertEqual(r2["events"], [{"key": "qq", "action": "shrink", "from": 192, "to": 11}])
            self.assertEqual(self.m.load_index()["volumes"]["qq"]["size_mib"], 11)
            self.assertTrue(self.m.is_mounted(self.m.mount_path("qq")))
        finally:
            self.m.free_mib = orig_free

    def test_p34_p35_auto_balance_borrow_and_return(self):
        """P34/P35：专有卷不足按索引借用最大空闲卷，空间恢复后归还。"""
        self._make_vol("qq", 128)
        self._make_vol("workbuddy", 256)
        t = self._backing_target("qq_caches", "BAL")
        self.assertTrue(self.m.switch_app_volume("QQ", [t])["ok"])
        idx = self.m.load_index()
        idx["targets"]["qq_caches"]["size_mib"] = 100.0
        self.m.save_index(idx)
        orig_free = self.m.free_mib
        self.m.free_mib = lambda mnt: 10.0 if self.m.mount_path("qq") == mnt else 240.0
        try:
            b = self.m.auto_balance(idle_sec=0)
            self.assertEqual(b["borrowed"], [{"key": "qq_caches", "from": "qq", "to": "workbuddy"}])
            e = self.m.load_index()["targets"]["qq_caches"]
            self.assertEqual(e["borrowed_from"], "workbuddy")
            self.assertIn("_borrow/QQ/qq_caches", os.readlink(t["src"]))
            self.assertEqual(self._tree(os.readlink(t["src"])), {"a.txt": "BAL"})
        finally:
            self.m.free_mib = orig_free
        self.m.free_mib = lambda mnt: 240.0
        try:
            b2 = self.m.auto_balance(idle_sec=0)
            self.assertEqual(b2["returned"], ["qq_caches"])
            e2 = self.m.load_index()["targets"]["qq_caches"]
            self.assertIsNone(e2["borrowed_from"])
            self.assertEqual(os.readlink(t["src"]), os.path.join(self.m.mount_path("qq"), "qq_caches"))
            self.assertEqual(self._tree(os.readlink(t["src"])), {"a.txt": "BAL"})
        finally:
            self.m.free_mib = orig_free

    def test_p36_switch_independent_of_chrome(self):
        """P36：QQ/WorkBuddy 切换仅检查自身退出，不依赖 Chrome 或其它程序。"""
        apps = self._load_apps()
        seen = []
        def fake_running(a):
            seen.append(a)
            return a == "Chrome"
        apps.app_running = fake_running
        apps.TARGETS = [self._backing_target("qq_caches", "Q"),
                        self._shared_target("workbuddy_caches", "W")]
        r = apps.partition_switch_tick(now=1000)
        self.assertEqual(len(r["switched"]), 2)
        self.assertNotIn("Chrome", seen)
        self.assertIn("QQ", seen)
        self.assertIn("WorkBuddy", seen)
        self.assertNotIn("Chrome", seen)

    def test_p39_volatile_volume_excluded_from_app_switch(self):
        """P39：独立可变日志卷目标不参与程序卷切换，避免误报失败。"""
        t_qq = self._backing_target("qq_caches", "Q")
        t_log = self._shared_target("user_auto_f1ce1e55025", "LOG")
        t_log["volatile_volume"] = True
        r = self.m.switch_app_volume("QQ", [t_qq, t_log])
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["skipped"], ["user_auto_f1ce1e55025"])
        self.assertEqual(r["switched"], ["qq_caches"])

        apps = self._load_apps()
        apps.app_running = lambda a: False
        apps.TARGETS = [t_qq, t_log]
        r2 = apps.partition_switch_tick(now=1000)
        self.assertEqual(r2["failed"], [])
        self.assertEqual(os.readlink(t_qq["src"]),
                         os.path.join(self.m.mount_path("qq"), "qq_caches"))

    def test_p41_status_unmounted_has_no_negative_used(self):
        """P41：未挂载卷 free/used 均为 0，不得把宿主盘可用当作卷空闲。"""
        v = self._make_vol("qq", 128)
        idx = self.m.load_index()
        idx["volumes"]["qq"]["status"] = "released"
        self.m.save_index(idx)
        self.mounts.pop(v["dev"], None)
        s = self.m.status()
        self.assertFalse(s["volumes"]["qq"]["mounted"])
        self.assertEqual(s["volumes"]["qq"]["free_mib"], 0.0)
        self.assertEqual(s["volumes"]["qq"]["used_mib"], 0.0)

    def test_p42_heal_missing_volumes(self):
        """P42：重启后索引 active 但未挂载的卷全部重建，原软链恢复有效。"""
        self._make_vol("safari", 64)
        self._make_vol("system", 128)
        self._make_vol("system_wetype", 64)
        t = self._shared_target("safari_safari", "S", app="Safari")
        self.assertTrue(self.m.switch_app_volume("Safari", [t])["ok"])
        orig = self.m.load_index()
        for rec in orig["volumes"].values():
            self.mounts.pop(rec["dev"], None)
        h = self.m.heal_missing_volumes()
        self.assertTrue(h["ok"], h)
        self.assertEqual(sorted(h["healed"]), ["safari", "system", "system_wetype"])
        self.assertTrue(os.path.isdir(os.path.realpath(t["src"])))
        self.assertEqual(self.m.status()["volumes"]["safari"]["mounted"], True)

    def test_p43_p44_all_app_policies_and_switch(self):
        """P43/P44：所有托管应用均有独立卷策略，退出边沿逐一迁入。"""
        pol = self.m.policies()
        for app in ("QQ", "WorkBuddy", "Safari", "System", "Dev"):
            self.assertIn(app, pol)
            self.assertTrue(pol[app]["vol_key"])
        apps = self._load_apps()
        apps.app_running = lambda a: False
        apps.TARGETS = [
            self._shared_target("safari_safari", "S1", app="Safari"),
            self._shared_target("safari_webkit", "S2", app="Safari"),
            self._backing_target("qq_caches", "Q1"),
        ]
        apps.TARGETS[2]["app"] = "QQ"
        r = apps.partition_switch_tick(now=1000)
        safari = next(x for x in r["switched"] if x["app"] == "Safari")
        self.assertEqual(sorted(safari["targets"]), ["safari_safari", "safari_webkit"])
        for t in apps.TARGETS[:2]:
            link = os.readlink(t["src"])
            # 多区合并允许借调落到其它卷 _borrow（最终对程序仍是同一软链路径）
            self.assertTrue(
                link == os.path.join(self.m.mount_path("safari"), t["key"])
                or ("_borrow/Safari/" + t["key"]) in link, link)
            self.assertTrue(os.path.isdir(link), link)

    def test_p45_p46_reclaim_idle_and_no_oscillation(self):
        """P45/P46：空闲卷落 backing + 卸载释放真实内存；未运行不重建，运行→退出才切回。"""
        t = self._backing_target("qq_caches", "IDLE")
        self.assertTrue(self.m.switch_app_volume("QQ", [t])["ok"])
        orig_free = self.m.free_mib
        size = int(self.m.load_index()["volumes"]["qq"]["size_mib"])
        self.m.free_mib = lambda mnt: float(size) - 0.05  # used=0.05MiB < 5%
        try:
            r = self.m.reclaim_idle_volume("qq", flush=lambda k: True)
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["reclaimed_mib"], size)
            self.assertEqual(r["targets"], ["qq_caches"])
            self.assertEqual(os.readlink(t["src"]), t["backing"])
            self.assertEqual(self._tree(t["backing"]), {"a.txt": "IDLE"})
            self.assertFalse(self.m.is_mounted(self.m.mount_path("qq")))
        finally:
            self.m.free_mib = orig_free
        apps = self._load_apps()
        apps.app_running = lambda a: False
        apps.TARGETS = [t]
        apps._RECLAIM_WAIT_RUNNING.add("QQ")
        r2 = apps.partition_switch_tick(now=1000)
        self.assertEqual(r2["switched"], [])
        self.assertIn({"app": "QQ", "reason": "reclaimed_idle"}, r2["skipped"])
        # 应用运行过一次后退出，自动扩回
        apps.app_running = lambda a: True
        apps.partition_switch_tick(now=1005)
        apps.app_running = lambda a: False
        r3 = apps.partition_switch_tick(now=1040)
        self.assertIn("QQ", [x["app"] for x in r3["switched"]])
        self.assertEqual(os.readlink(t["src"]), os.path.join(self.m.mount_path("qq"), "qq_caches"))

    def test_p47_ensure_target_dirs_after_empty_reboot(self):
        """P47：重启空卷导致卷内目录丢失时补建，托管软链不悬空。"""
        t = self._shared_target("safari_safari", "S", app="Safari")
        self.assertTrue(self.m.switch_app_volume("Safari", [t])["ok"])
        dest = os.readlink(t["src"])
        shutil.rmtree(dest)
        self.assertFalse(os.path.exists(t["src"]))
        r = self.m.ensure_target_dirs()
        self.assertEqual(r["fixed"], ["safari_safari"])
        self.assertTrue(os.path.isdir(t["src"]))

    def test_p48_switch_keeps_existing_other_volume(self):
        """P48：目标已在其它有效独立卷时保持现状，不强制归并。"""
        self._make_vol("system_wetype", 64)
        t = self._backing_target("system_wetype", "W")
        self.assertTrue(self.m.migrate_target(t, "system_wetype")["ok"])
        r = self.m.switch_app_volume("System", [t])
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["already"], ["system_wetype"])
        self.assertEqual(os.readlink(t["src"]), os.path.join(self.m.mount_path("system_wetype"), "system_wetype"))

    def test_p49_p52_discover_identities_cross_machine(self):
        """P49–P52：跨机身份识别——0 微信、5 微信、多 QQ、多 Chrome profile。"""
        home = os.path.join(self.tmp, "other_home")
        os.makedirs(home)
        self.assertEqual(self.m.discover_identities(home=home), [])
        for i in range(5):
            p = os.path.join(home, "Library/Containers",
                             "com.tencent.xinWeChat.w%d/Data/Documents/xwechat_files/wxid_%d" % (i, i))
            os.makedirs(p)
        qq = os.path.join(home, "Library/Containers/com.tencent.qq/Data/Library/Application Support/QQ")
        for i in range(2):
            os.makedirs(os.path.join(qq, "nt_qq_%d" % i))
        chrome = os.path.join(home, "Library/Application Support/Google/Chrome")
        os.makedirs(chrome)
        for prof in ("Default", "Profile 1"):
            os.makedirs(os.path.join(chrome, prof))
        with open(os.path.join(chrome, "Local State"), "w", encoding="utf-8") as f:
            json.dump({"profile": {"info_cache": {"Default": {"name": "个人"},
                                                  "Profile 1": {"name": "工作"}}}}, f)
        ids = self.m.discover_identities(home=home)
        self.assertEqual(len([x for x in ids if x["id"].startswith("wxid_")]), 5)
        self.assertEqual(len([x for x in ids if x["id"].startswith("nt_qq_")]), 2)
        self.assertEqual(len([x for x in ids if x["id"] in ("Default", "Profile 1")]), 2)
        self.assertTrue(all(x["vol_key"] for x in ids))
        # 新增一个标准容器身份后立即发现
        os.makedirs(os.path.join(home, "Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files/wxid_new"))
        self.assertEqual(len([x for x in self.m.discover_identities(home=home)
                              if x["id"].startswith("wxid_")]), 6)

    def test_p49_p53_renamed_clone_containers_discovered(self):
        """P49-P53：重命名多开容器凭真实数据布局识别，不依赖 com.tencent.* 名称。"""
        import glob
        home = os.path.join(self.tmp, "renamed_home")
        os.makedirs(home)
        for i in range(3):
            os.makedirs(os.path.join(home, "Library/Containers",
                                     "CustomWeChatClone%d/Data/Documents/xwechat_files/wxid_renamed_%d" % (i, i)))
        os.makedirs(os.path.join(home, "Library/Containers/CustomQQAlt/Data/Library/Application Support/QQ/nt_qq_alt"))
        ids = self.m.discover_identities(home=home)
        self.assertEqual(len([x for x in ids if str(x["id"]).startswith("wxid_renamed_")]), 3)
        self.assertTrue(any(x["id"] == "nt_qq_alt" for x in ids))
        # 兜底规则同样不绑死 bundle 名
        fb = []
        for app, kind, display, patterns, mode in self.m.APP_DISCOVERY_RULES:
            if mode == "chrome_profiles":
                continue
            for pat in patterns:
                for p in sorted(glob.glob(os.path.join(home, pat))):
                    if os.path.isdir(p):
                        fb.append((kind, os.path.basename(p)))
        self.assertEqual(len([x for x in fb if x[0] == "wechat" and x[1].startswith("wxid_renamed_")]), 3)
        self.assertIn(("qq", "nt_qq_alt"), fb)

    def test_p26_ui_partitions_data(self):
        """P26：UI 独立卷数据契约（卷/目标/应用策略/借用）。"""
        t = self._backing_target("qq_caches", "UI")
        self.assertTrue(self.m.switch_app_volume("QQ", [t])["ok"])
        s = importlib.util.spec_from_file_location("wb_ui_data_part_test", os.path.join(HERE, ".ram_ui_data.py"))
        ui = importlib.util.module_from_spec(s)
        s.loader.exec_module(ui)
        apps = self._load_apps()
        apps.TARGETS = [t]
        apps.app_running = lambda a: False
        ui._partitions = lambda: self.m
        ui._apps = lambda: apps
        d = ui.partitions_data()
        self.assertTrue(d["ok"], d)
        self.assertEqual(d["count"], 1)
        self.assertEqual(d["volumes"][0]["key"], "qq")
        self.assertIn("QQ", d["apps"])
        self.assertIn("WorkBuddy", d["apps"])
        self.assertTrue(d["apps"]["QQ"]["mounted"])
        self.assertEqual(d["apps"]["QQ"]["linked_count"], 1)
        self.assertEqual(d["target_count"], 1)
        self.assertTrue(d["targets"][0]["linked"])
        self.assertEqual(d["borrowed_count"], 0)
        self.assertEqual(d["finder_root"], self.m.FINDER_ROOT)
        self.assertEqual(d["logical_root"], self.m.LOGICAL_ROOT)
        self.assertEqual(len(d["logical"]), 1)
        self.assertEqual(d["logical"][0]["app"], "QQ")
        self.assertEqual(d["logical"][0]["on_ram"], 1)
        self.assertTrue(d["auto"]["cross_volume_balance"])
        self.assertTrue(d["auto"]["app_independent"])
        self.assertIsInstance(d["identities"], list)

    def test_p53_app_status_ignores_missing_targets(self):
        """P53：本机不存在目标不计入 target_total / pending_count。"""
        t = self._backing_target("qq_caches", "EXIST")
        ghost = {"key": "qq_not_installed", "src": os.path.join(self.tmp, "no_such_dir"),
                 "backing": os.path.join(self.tmp, "no_such_back"), "app": "QQ", "name": "QQ/ghost"}
        volatile_dir = os.path.join(self.tmp, "volatile_logs")
        os.makedirs(volatile_dir)
        vol = {"key": "qq_volatile", "src": volatile_dir, "backing": "",
               "app": "QQ", "name": "QQ/volatile", "volatile_volume": True}
        st = self.m.app_status(targets=[t, ghost, vol], running={"QQ": False})
        self.assertEqual(st["QQ"]["target_total"], 1)
        self.assertEqual(st["QQ"]["pending_count"], 1)
        self.assertTrue(self.m.switch_app_volume("QQ", [t])["ok"])
        st2 = self.m.app_status(targets=[t, ghost, vol], running={"QQ": False})
        self.assertEqual(st2["QQ"]["target_total"], 1)
        self.assertEqual(st2["QQ"]["linked_count"], 1)
        self.assertEqual(st2["QQ"]["pending_count"], 0)

    def test_p54_policy_initial_size_matches_steady_state(self):
        """P54：策略标称上限 64 MiB，实际按待迁移体积紧贴定容，避免空占。"""
        pol = self.m.policies()
        self.assertEqual(pol["QQ"]["size_mib"], 64)
        self.assertEqual(pol["WorkBuddy"]["size_mib"], 64)
        t = self._backing_target("qq_caches", "INIT")
        self.assertTrue(self.m.switch_app_volume("QQ", [t])["ok"])
        self.assertEqual(self.m.load_index()["volumes"]["qq"]["size_mib"], 2)

    def test_p55_reconcile_links_fixes_index_drift(self):
        """P55：实链在共享卷而索引记 backing 时以真实软链回写；外部软链不接管。"""
        t = self._backing_target("qq_caches", "DRIFT")
        self.assertTrue(self.m.switch_app_volume("QQ", [t])["ok"])
        # 模拟外部重建把软链指回共享卷，索引仍记专有卷
        shared_dir = os.path.join(self.m.SHARED_MNT, "Apps", "qq_caches")
        os.makedirs(shared_dir, exist_ok=True)
        os.unlink(t["src"])
        os.symlink(shared_dir, t["src"])
        ext_dir = os.path.join(self.tmp, "external_logs")
        os.makedirs(ext_dir)
        ext_src = os.path.join(self.tmp, "src", "external_logs")
        os.symlink(ext_dir, ext_src)
        ext_t = {"key": "external_logs", "src": ext_src, "backing": "", "app": "QQ", "name": "QQ/ext"}
        r = self.m.reconcile_links(targets=[t, ext_t])
        self.assertEqual(r["fixed"], ["qq_caches"])
        self.assertEqual(r["added"], [])
        e = self.m.load_index()["targets"]["qq_caches"]
        self.assertEqual(os.path.realpath(e["dest"]), os.path.realpath(shared_dir))
        self.assertEqual(e["vol_key"], "")
        self.assertNotIn("external_logs", self.m.load_index()["targets"])

    def test_p56_p57_volume_activity_mtime(self):
        """P56/P57：文件 mtime 活跃度与签名随写入变化。"""
        self._make_vol("system", 64)
        t = self._backing_target("system_helpd", "HOT")
        self.assertTrue(self.m.switch_app_volume("System", [t])["ok"])
        idx = self.m.load_index()
        act = self.m.volume_activity(idx, "system")
        self.assertLess(act["max_age_sec"], 120)
        self.assertEqual(act["files"], 1)
        hot_sig = act["signature"]
        f = os.path.join(idx["targets"]["system_helpd"]["dest"], "a.txt")
        old = time.time() - 300
        os.utime(f, (old, old))
        cold = self.m.volume_activity(idx, "system")
        self.assertGreaterEqual(cold["max_age_sec"], 120)
        self.assertNotEqual(cold["signature"], hot_sig)

    def test_p58_system_dev_reclaim_by_mtime_not_app_running(self):
        """P58：System/Dev 用 mtime 静默+连续低载回收，不看 app_running。"""
        self._make_vol("system", 64)
        t = self._backing_target("system_helpd", "COLD")
        t["policy"] = "cache"  # System/Dev 真实策略均为 cache
        self.assertTrue(self.m.switch_app_volume("System", [t])["ok"])
        f = os.path.join(self.m.load_index()["targets"]["system_helpd"]["dest"], "a.txt")
        old = time.time() - 300
        os.utime(f, (old, old))
        apps = self._load_apps()
        apps._partition_mod = lambda: self.m
        apps.TARGETS = [t]
        apps.app_running = lambda a: False
        apps._RECLAIM_IDLE_ROUNDS.clear()
        apps._MTIME_SIGNATURE.clear()
        apps._RECLAIM_WAIT_RUNNING.clear()
        orig_free = self.m.free_mib
        state_path = os.path.join(self.tmp, "reclaim_state.json")
        prev_state = os.environ.get("WB_RAM_RECLAIM_STATE")
        os.environ["WB_RAM_RECLAIM_STATE"] = state_path
        self.m.free_mib = lambda mnt: 63.0 if self.m.mount_path("system") == mnt else orig_free(mnt)
        try:
            r1 = apps.partition_tick()  # 建立签名基线
            self.assertNotIn("system", r1["reclaimed"])
            apps.partition_tick()
            apps.partition_tick()
            r4 = apps.partition_tick()  # 连续 3 轮签名稳定且低载
            self.assertIn("system", r4["reclaimed"])
            self.assertEqual(os.readlink(t["src"]), t["backing"])
            self.assertFalse(self.m.is_mounted(self.m.mount_path("system")))
            # P65：P58 静默与 3 轮回收流程证据落盘
            st = json.load(open(state_path, encoding="utf-8"))
            self.assertEqual(st["config"]["mtime_idle_sec"], 120)
            self.assertEqual(st["config"]["idle_rounds"], 3)
            self.assertEqual(st["config"]["interval_sec"], 30)
            rec = st["volumes"]["system"]
            self.assertTrue(rec["reclaimed"])
            self.assertGreaterEqual(rec["idle_sec"], 120)
            self.assertEqual(rec["rounds"], 3)
            self.assertEqual(rec["released_mib"], 64)
        finally:
            self.m.free_mib = orig_free
            if prev_state is None:
                os.environ.pop("WB_RAM_RECLAIM_STATE", None)
            else:
                os.environ["WB_RAM_RECLAIM_STATE"] = prev_state

    def test_p66_reclaim_params_env_override(self):
        """P66：P58 静默秒数与轮次支持环境变量覆盖，默认 120s / 3 轮。"""
        env_bak = {k: os.environ.get(k) for k in
                   ("WB_RAM_RECLAIM_MTIME_IDLE_SEC", "WB_RAM_RECLAIM_IDLE_ROUNDS")}
        try:
            os.environ["WB_RAM_RECLAIM_MTIME_IDLE_SEC"] = "30"
            os.environ["WB_RAM_RECLAIM_IDLE_ROUNDS"] = "2"
            apps = self._load_apps()
            self.assertEqual(apps.RECLAIM_MTIME_IDLE_SEC, 30.0)
            self.assertEqual(apps.RECLAIM_IDLE_ROUNDS, 2)
            self.assertEqual(apps._MTIME_IDLE_SEC, 30.0)
        finally:
            for k, v in env_bak.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_p59_shared_volume_registration(self):
        """P59：共享卷登记进统一索引，卸载后自动移除。"""
        os.makedirs(self.m.SHARED_MNT, exist_ok=True)
        self.mounts["/dev/disk200"] = self.m.SHARED_MNT
        r = self.m.ensure_shared_volume()
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["registered"])
        idx = self.m.load_index()
        self.assertEqual(idx["volumes"]["shared"]["kind"], "shared")
        self.assertEqual(idx["volumes"]["shared"]["dev"], "/dev/disk200")
        self.mounts.pop("/dev/disk200", None)
        r2 = self.m.ensure_shared_volume()
        self.assertFalse(r2["registered"])
        self.assertNotIn("shared", self.m.load_index()["volumes"])

    def test_p60_p61_shared_targets_and_unified_scale(self):
        """P60/P61：共享卷目标 RAM→RAM 迁入专有卷；统一调度不误操作 shared 卷。"""
        t = self._shared_target("qq_caches", "FROM-SHARED", app="QQ")
        self.assertTrue(self.m.switch_app_volume("QQ", [t])["ok"])
        self.assertEqual(os.readlink(t["src"]),
                         os.path.join(self.m.mount_path("qq"), "qq_caches"))
        self.assertEqual(self._tree(os.path.join(self.m.mount_path("qq"), "qq_caches")),
                         {"a.txt": "FROM-SHARED"})
        self.assertFalse(os.path.exists(t["backing"]))
        os.makedirs(self.m.SHARED_MNT, exist_ok=True)
        self.mounts["/dev/disk201"] = self.m.SHARED_MNT
        self.assertTrue(self.m.ensure_shared_volume()["registered"])
        self.assertEqual(self.m.auto_scale_volumes()["events"], [])
        self.assertFalse(self.m.reclaim_idle_volume("shared")["ok"])
        self.assertEqual(self.m.auto_balance()["borrowed"], [])
        self.assertIn("shared", self.m.load_index()["volumes"])

    def test_p62_no_borrow_return_oscillation(self):
        """P62：专有卷余量不足以容纳归还后余量时，不触发借出→同轮归还振荡。"""
        self._make_vol("qq", 64)
        self._make_vol("workbuddy", 64)
        t = self._backing_target("workbuddy_caches", "OSC")
        t["app"] = "WorkBuddy"
        self.assertTrue(self.m.switch_app_volume("WorkBuddy", [t])["ok"])
        idx = self.m.load_index()
        idx["targets"]["workbuddy_caches"]["size_mib"] = 40.0
        self.m.save_index(idx)
        free = {"workbuddy": 21.0, "qq": 200.0}
        orig_free = self.m.free_mib
        self.m.free_mib = lambda mnt: free.get(os.path.basename(mnt), orig_free(mnt))
        try:
            r1 = self.m.auto_balance(idle_sec=0)
            self.assertEqual(r1["returned"], [])  # 借出后余量不足以立刻归还
            self.assertEqual(len(r1["borrowed"]), 1)
            e = self.m.load_index()["targets"]["workbuddy_caches"]
            self.assertEqual(e["borrowed_from"], "qq")
            r2 = self.m.auto_balance(idle_sec=0)
            self.assertEqual(r2["borrowed"], [])
            self.assertEqual(r2["returned"], [])  # 不重复借用、不振荡
            self.assertEqual(self.m.load_index()["targets"]["workbuddy_caches"]["borrowed_from"], "qq")
            # 专有卷真正腾出空间（size 40 + 32 余量）后自动归还
            free["workbuddy"] = 75.0
            r3 = self.m.auto_balance(idle_sec=0)
            self.assertEqual(r3["returned"], ["workbuddy_caches"])
            self.assertIsNone(self.m.load_index()["targets"]["workbuddy_caches"].get("borrowed_from"))
        finally:
            self.m.free_mib = orig_free

    def test_p63_no_cross_volume_borrow_of_active_dir(self):
        """P63：mtime 活跃的目录禁止跨卷借用，静默后方可借用。"""
        self._make_vol("qq", 64)
        self._make_vol("workbuddy", 64)
        t = self._backing_target("workbuddy_caches", "ACTIVE")
        t["app"] = "WorkBuddy"
        self.assertTrue(self.m.switch_app_volume("WorkBuddy", [t])["ok"])
        idx = self.m.load_index()
        idx["targets"]["workbuddy_caches"]["size_mib"] = 40.0
        self.m.save_index(idx)
        dest = idx["targets"]["workbuddy_caches"]["dest"]
        orig_free = self.m.free_mib
        self.m.free_mib = lambda mnt: 10.0 if self.m.mount_path("workbuddy") == mnt else 200.0
        try:
            r1 = self.m.auto_balance()
            self.assertEqual(r1["borrowed"], [])  # 活跃写入，禁止搬运
            self.assertIsNone(self.m.load_index()["targets"]["workbuddy_caches"].get("borrowed_from"))
            old = time.time() - 300
            os.utime(os.path.join(dest, "a.txt"), (old, old))
            r2 = self.m.auto_balance()
            self.assertEqual(len(r2["borrowed"]), 1)
            self.assertEqual(self.m.load_index()["targets"]["workbuddy_caches"]["borrowed_from"], "qq")
        finally:
            self.m.free_mib = orig_free

    def test_p64_resize_detach_busy_keeps_old_volume_data(self):
        """P64：resize 卸载旧卷失败时旧卷数据与软链保持完整（先复制后切换）。"""
        t = self._backing_target("qq_caches", "SAFE")
        self.assertTrue(self.m.switch_app_volume("QQ", [t])["ok"])
        qq_mnt = self.m.mount_path("qq")
        orig_run = self.m.RUN
        def busy_umount(argv, timeout=30):
            if argv[:2] == ["/sbin/umount", qq_mnt]:
                return 1, "", "Resource busy"
            return orig_run(argv, timeout)
        self.m.RUN = busy_umount
        try:
            r = self.m.resize_volume("qq", 128)
            self.assertFalse(r["ok"])
            self.assertIn("busy", r["error"])
            self.assertEqual(self._tree(os.path.join(qq_mnt, "qq_caches")),
                             {"a.txt": "SAFE"})
            self.assertEqual(os.readlink(t["src"]), os.path.join(qq_mnt, "qq_caches"))
            self.assertEqual(self.m.load_index()["volumes"]["qq"]["size_mib"], 2)
        finally:
            self.m.RUN = orig_run

    def test_p67_resize_cleans_stale_tmp_dir(self):
        """P67：残留 __resize 临时副本目录不阻塞后续扩容。"""
        t = self._backing_target("qq_caches", "SAFE")
        self.assertTrue(self.m.switch_app_volume("QQ", [t])["ok"])
        tmp_dir = self.m.mount_path("qq__resize")
        os.makedirs(os.path.join(tmp_dir, "qq_caches"), exist_ok=True)
        with open(os.path.join(tmp_dir, "qq_caches", "a.txt"), "w") as f:
            f.write("STALE")
        orig_create = self.m.create_volume
        orig_detach = self.m.detach_volume
        seen = []
        self.m.create_volume = lambda key, size, idx=None: (
            seen.append(key) or orig_create(key, size, idx))

        def fake_detach(key, idx=None, force=False):
            # 真实卸载后原挂载点为空目录；桩环境需模拟该行为
            if key == "qq":
                mnt = self.m.mount_path("qq")
                shutil.rmtree(mnt, ignore_errors=True)
                os.makedirs(mnt, exist_ok=True)
                return {"ok": True}
            return orig_detach(key, idx, force)

        self.m.detach_volume = fake_detach
        try:
            r = self.m.resize_volume("qq", 128)
            self.assertTrue(r["ok"], r)
            self.assertEqual(seen, ["qq__resize"])
            self.assertFalse(os.path.exists(tmp_dir))
            self.assertEqual(self.m.load_index()["volumes"]["qq"]["size_mib"], 128)
            self.assertEqual(self._tree(os.path.join(self.m.mount_path("qq"), "qq_caches")),
                             {"a.txt": "SAFE"})
        finally:
            self.m.create_volume = orig_create
            self.m.detach_volume = orig_detach

    def test_p68_resize_failure_removes_tmp_dir(self):
        """P68：resize 卸载旧卷失败时同步清理临时副本目录，避免永久阻塞扩容。"""
        t = self._backing_target("qq_caches", "SAFE")
        self.assertTrue(self.m.switch_app_volume("QQ", [t])["ok"])
        qq_mnt = self.m.mount_path("qq")
        orig_run = self.m.RUN
        def busy_umount(argv, timeout=30):
            if argv[:2] == ["/sbin/umount", qq_mnt]:
                return 1, "", "Resource busy"
            return orig_run(argv, timeout)
        self.m.RUN = busy_umount
        try:
            r = self.m.resize_volume("qq", 128)
            self.assertFalse(r["ok"])
            self.assertFalse(os.path.exists(self.m.mount_path("qq__resize")))
            self.assertEqual(self._tree(os.path.join(qq_mnt, "qq_caches")),
                             {"a.txt": "SAFE"})
        finally:
            self.m.RUN = orig_run

    def test_p69_resize_cleans_leaked_mounted_tmp_volume(self):
        """P69：扩容失败遗留的已挂载 __resize 临时卷可被安全回收并继续扩容。"""
        t = self._backing_target("qq_caches", "SAFE")
        self.assertTrue(self.m.switch_app_volume("QQ", [t])["ok"])
        leaked = self._make_vol("qq__resize", 128)
        leaked_mnt = leaked["mount"]
        with open(os.path.join(leaked_mnt, "leaked.txt"), "w") as f:
            f.write("STALE")
        idx = self.m.load_index()
        idx["volumes"].pop("qq__resize", None)
        self.m.save_index(idx)

        orig_detach = self.m.detach_volume

        def fake_detach(key, idx=None, force=False):
            if key == "qq":
                mnt = self.m.mount_path("qq")
                shutil.rmtree(mnt, ignore_errors=True)
                os.makedirs(mnt, exist_ok=True)
                return {"ok": True}
            return orig_detach(key, idx, force)

        self.m.detach_volume = fake_detach
        try:
            r = self.m.resize_volume("qq", 128)
            self.assertTrue(r["ok"], r)
            self.assertFalse(os.path.exists(leaked_mnt))
            self.assertEqual(self.m.load_index()["volumes"]["qq"]["size_mib"], 128)
            self.assertEqual(self._tree(os.path.join(self.m.mount_path("qq"), "qq_caches")),
                             {"a.txt": "SAFE"})
        finally:
            self.m.detach_volume = orig_detach

    def test_p82_resize_copy_failure_never_detaches_old(self):
        """P82：复制失败必须中止换卷，旧卷、软链与索引保持原状。"""
        t = self._backing_target("qq_caches", "SAFE")
        self.assertTrue(self.m.switch_app_volume("QQ", [t])["ok"])
        old_dev = self.m.load_index()["volumes"]["qq"]["dev"]
        orig_copy = self.m.shutil.copy2
        def fail_copy(*args, **kwargs):
            raise OSError("injected copy failure")
        try:
            self.m.shutil.copy2 = fail_copy
            r = self.m.resize_volume("qq", 128)
            self.assertFalse(r["ok"])
            self.assertIn("copy failed", r["error"])
            self.assertTrue(self.m.is_mounted(self.m.mount_path("qq")))
            self.assertIn(old_dev, self.mounts)
            self.assertEqual(self._tree(os.path.join(self.m.mount_path("qq"), "qq_caches")), {"a.txt": "SAFE"})
            self.assertEqual(self.m.load_index()["volumes"]["qq"]["size_mib"], 2)
            self.assertNotIn("qq__resize", self.m.load_index()["volumes"])
        finally:
            self.m.shutil.copy2 = orig_copy

    def test_p83_resize_remount_failure_restores_old_volume(self):
        """P83：新卷重挂失败必须回挂旧卷，不能留下 active 索引却无可用挂载点。"""
        t = self._backing_target("qq_caches", "SAFE")
        self.assertTrue(self.m.switch_app_volume("QQ", [t])["ok"])
        old_dev = self.m.load_index()["volumes"]["qq"]["dev"]
        orig_detach = self.m.detach_volume
        def detach_and_clear(key, idx=None, force=False):
            result = orig_detach(key, idx, force)
            if result.get("ok") and key == "qq":
                shutil.rmtree(self.m.mount_path("qq"), ignore_errors=True)
                os.makedirs(self.m.mount_path("qq"), exist_ok=True)
            return result
        self.m.detach_volume = detach_and_clear
        self.fail_mount_once[0] = True
        try:
            r = self.m.resize_volume("qq", 128)
        finally:
            self.m.detach_volume = orig_detach
        self.assertFalse(r["ok"])
        self.assertIn("remount failed", r["error"])
        self.assertTrue(self.m.is_mounted(self.m.mount_path("qq")))
        idx = self.m.load_index()
        self.assertEqual(idx["volumes"]["qq"]["dev"], old_dev)
        self.assertEqual(idx["volumes"]["qq"]["status"], "active")
        self.assertEqual(self._tree(os.path.join(self.m.mount_path("qq"), "qq_caches")), {"a.txt": "SAFE"})

    def test_p84_resize_reserved_hot_io_allowed_and_releases_old_device(self):
        """P84：保留卷 hot_io 允许 RAM→RAM 换卷缩容；旧设备释放、索引/挂载点保持。"""
        v = self._make_vol("hot_io", 256)
        old_dev = v["dev"]
        mnt = v["mount"]
        os.makedirs(os.path.join(mnt, "_borrow", "qq"), exist_ok=True)
        with open(os.path.join(mnt, "_borrow", "qq", "a.bin"), "wb") as f:
            f.write(b"DATA")
        r = self.m.resize_volume("hot_io", 48)
        self.assertTrue(r["ok"], r)
        idx = self.m.load_index()
        self.assertEqual(idx["volumes"]["hot_io"]["size_mib"], 48)
        self.assertEqual(idx["volumes"]["hot_io"]["status"], "active")
        self.assertEqual(idx["volumes"]["hot_io"]["mount"], mnt)
        self.assertTrue(self.m.is_mounted(mnt))
        self.assertNotIn(old_dev, self.mounts, "旧 ram 设备必须 detach 释放真实内存")
        self.assertEqual(os.path.basename(os.path.dirname(idx["volumes"]["hot_io"]["dev"])),
                         os.path.basename(os.path.dirname(old_dev)))

    def test_p85_resize_reserved_hot_io_rolls_back_on_mount_failure(self):
        """P85：hot_io 换卷重挂失败时旧设备/旧索引保持可用（先 umount 保留设备可回滚）。"""
        v = self._make_vol("hot_io", 256)
        old_dev = v["dev"]
        orig_run = self.m.RUN
        fail = [True]
        def fail_mount(argv, timeout=30):
            if (fail[0] and argv[:1] == ["/sbin/mount"] and "-u" not in argv
                    and argv[-1].endswith(os.sep + "hot_io")):
                fail[0] = False
                return 1, "", "injected remount failure"
            return orig_run(argv, timeout)
        self.m.RUN = fail_mount
        try:
            r = self.m.resize_volume("hot_io", 48)
        finally:
            self.m.RUN = orig_run
        self.assertFalse(r["ok"])
        self.assertIn("remount failed", r["error"])
        idx = self.m.load_index()
        self.assertEqual(idx["volumes"]["hot_io"]["dev"], old_dev)
        self.assertEqual(idx["volumes"]["hot_io"]["size_mib"], 256)
        self.assertTrue(self.m.is_mounted(v["mount"]))

    def test_p70_scale_cooldown_after_busy_detach(self):
        """P70：卷忙扩容失败后冷却，避免每周期反复建删临时卷浪费真实内存。"""
        self._make_vol("qq", 64)
        orig_free = self.m.free_mib
        orig_resize = self.m.resize_volume
        calls = []
        self.m.free_mib = lambda mnt: 0.5 if mnt == self.m.mount_path("qq") else orig_free(mnt)
        self.m.resize_volume = lambda key, size, idx=None: (
            calls.append((key, size)) or {"ok": False, "error": "Resource busy"})
        try:
            self.assertEqual(self.m.auto_scale_volumes()["events"], [])
            self.assertEqual(self.m.auto_scale_volumes()["events"], [])
            self.assertEqual(calls, [("qq", 96)])
            self.m._RESIZE_FAIL_AT.clear()
            self.m.resize_volume = lambda key, size, idx=None: (
                calls.append((key, size)) or orig_resize(key, size, idx))
            r = self.m.auto_scale_volumes()
            self.assertEqual(r["events"], [{"key": "qq", "action": "grow", "from": 64, "to": 96}])
            self.assertEqual(calls[-1], ("qq", 96))
            self.assertEqual(self.m.load_index()["volumes"]["qq"]["size_mib"], 96)
        finally:
            self.m.free_mib = orig_free
            self.m.resize_volume = orig_resize


    def _set_idle(self, path, age=300):
        old = time.time() - age
        for dp, _, names in os.walk(path):
            for n in names:
                os.utime(os.path.join(dp, n), (old, old))

    def test_p84_pool_moves_each_target_at_most_once(self):
        """P84：分流后刷新卷内索引，第二阶段的合并不得再次搬运同一目标或串数据。"""
        self._make_vol("dev", 64)
        self._make_vol("system", 256)
        t1 = self._backing_target("dev_c1", "A" * 20)
        t2 = self._backing_target("dev_c2", "B" * 20)
        self.assertTrue(self.m.switch_app_volume("Dev", [t1, t2])["ok"])
        self._set_idle(os.path.join(self.m.mount_path("dev"), "dev_c1"))
        self._set_idle(os.path.join(self.m.mount_path("dev"), "dev_c2"))
        orig_free, orig_tree = self.m.free_mib, self.m._tree_mib
        self.m.free_mib = lambda mnt: (4.0 if self.m.mount_path("dev") == mnt else orig_free(mnt))
        self.m._tree_mib = lambda p, cap_mib=None: (20.0 if str(p).endswith(("dev_c1", "dev_c2"))
                                                     else orig_tree(p, cap_mib))
        try:
            r = self.m.pool_rebalance(swap_mib=0, idle_sec=120)
            keys = [x["key"] for x in r["moved"]]
            self.assertEqual(keys, ["dev_c1"])
            idx = self.m.load_index()
            for t, expected in ((t1, "A" * 20), (t2, "B" * 20)):
                self.assertEqual(self._tree(os.path.realpath(t["src"])), {"a.txt": expected})
            self.assertEqual(idx["targets"]["dev_c1"]["vol_key"], "system")
            self.assertNotEqual(os.path.realpath(t1["src"]), os.path.realpath(t2["src"]))
        finally:
            self.m.free_mib, self.m._tree_mib = orig_free, orig_tree

    def test_p85_stale_swap_used_does_not_block_grow(self):
        """P85：Swap 存量高但当前无活跃换页时，不得永久禁止扩容。"""
        self._make_vol("qq", 64)
        orig_free, orig_resize, orig_pressure = self.m.free_mib, self.m.resize_volume, self.m._swap_pressure
        calls = []
        self.m.free_mib = lambda mnt: 0.5 if mnt == self.m.mount_path("qq") else orig_free(mnt)
        self.m.resize_volume = lambda key, size, idx=None: calls.append((key, size)) or {"ok": True}
        self.m._swap_pressure = lambda: (2400.0, False)
        try:
            r = self.m.auto_scale_volumes()
            self.assertEqual(r["events"], [{"key": "qq", "action": "grow", "from": 64, "to": 96}])
            self.assertEqual(calls, [("qq", 96)])
            self.m._swap_pressure = lambda: (100.0, True)
            self.assertEqual(self.m.auto_scale_volumes()["events"], [])
        finally:
            self.m.free_mib, self.m.resize_volume, self.m._swap_pressure = orig_free, orig_resize, orig_pressure

    def test_p86_truncated_scan_is_conservative_active(self):
        """P86：达到扫描上限时未覆盖文件可能更新，必须判活跃而非静默。"""
        d = os.path.join(self.tmp, "many_files")
        os.makedirs(d)
        old = os.path.join(d, "a_old.txt")
        new = os.path.join(d, "b_new.txt")
        with open(old, "w") as f:
            f.write("old")
        with open(new, "w") as f:
            f.write("new")
        t0 = time.time() - 3600
        os.utime(old, (t0, t0))
        self.assertEqual(self.m.path_max_age(d, max_files=1), 0.0)
        self.assertEqual(self.m.volume_activity({"targets": {"x": {"vol_key": "v", "dest": d}}},
                                                "v", max_files=1)["max_age_sec"], 0.0)

    def test_p71_path_max_age_uses_newest_mtime(self):
        """P71：混合旧文件+新写入目录必须判为活跃，禁止被旧 mtime 掩盖。"""
        d = os.path.join(self.tmp, "mixed")
        os.makedirs(d)
        old = os.path.join(d, "old.txt")
        new = os.path.join(d, "new.txt")
        with open(old, "w") as f:
            f.write("OLD")
        with open(new, "w") as f:
            f.write("NEW")
        t0 = time.time() - 7200
        os.utime(old, (t0, t0))
        self.assertLess(self.m.path_max_age(d), 10)

    def test_p72_pool_splits_pressure_across_multiple_donors(self):
        """P72：爆满卷静默目标可分流到多个富余卷，不局限单区。"""
        self._make_vol("dev", 64)
        self._make_vol("system", 128)
        self._make_vol("workbuddy", 128)
        t1 = self._backing_target("dev_c1", "A" * 20)
        t2 = self._backing_target("dev_c2", "B" * 20)
        self.assertTrue(self.m.switch_app_volume("Dev", [t1, t2])["ok"])
        self._set_idle(os.path.join(self.m.mount_path("dev"), "dev_c1"))
        self._set_idle(os.path.join(self.m.mount_path("dev"), "dev_c2"))
        orig_free = self.m.free_mib
        self.m.free_mib = lambda mnt: (4.0 if self.m.mount_path("dev") == mnt else orig_free(mnt))
        try:
            r = self.m.pool_rebalance(swap_mib=0, idle_sec=120)
            targets = {e["to"] for e in r["moved"]}
            self.assertEqual(len(r["moved"]), 2)
            self.assertEqual(targets, {"system", "workbuddy"})
            dests = {e["key"]: e["to"] for e in r["moved"]}
            self.assertEqual(self._tree(os.path.join(self.m.mount_path(dests["dev_c1"]), "dev_c1")),
                             {"a.txt": "A" * 20})
            self.assertEqual(self._tree(os.path.join(self.m.mount_path(dests["dev_c2"]), "dev_c2")),
                             {"a.txt": "B" * 20})
            self.assertFalse([k for k, e in self.m.load_index()["targets"].items()
                              if e.get("src") and not os.path.isdir(os.path.realpath(e["src"]))])
        finally:
            self.m.free_mib = orig_free

    def test_p73_pool_consolidates_idle_volume_and_reclaims_mib(self):
        """P73：低利用卷静默目标合并到其它卷后整卷卸载，归还真实内存。"""
        self._make_vol("workbuddy", 64)
        self._make_vol("system", 128)
        t = self._backing_target("workbuddy_caches", "SMALL")
        t["app"] = "WorkBuddy"
        self.assertTrue(self.m.switch_app_volume("WorkBuddy", [t])["ok"])
        self._set_idle(os.path.join(self.m.mount_path("workbuddy"), "workbuddy_caches"))
        back_root = self.m.BACK_ROOT
        before_back = sorted(os.listdir(back_root)) if os.path.isdir(back_root) else []
        r = self.m.pool_rebalance(swap_mib=0, idle_sec=120)
        self.assertEqual(r["released"], [{"key": "workbuddy", "mib": 64}])
        self.assertEqual(r["freed_mib"], 64)
        self.assertEqual(self.m.load_index()["volumes"]["workbuddy"]["status"], "released")
        self.assertEqual(self._tree(os.path.join(self.m.mount_path("system"), "workbuddy_caches")),
                         {"a.txt": "SMALL"})
        self.assertEqual(sorted(os.listdir(back_root)), before_back)  # 零真实磁盘写入
        self.assertTrue(os.path.isdir(os.path.realpath(t["src"])))

    def test_p74_pool_protects_active_directory(self):
        """P74：mtime 活跃目录禁止跨卷搬运。"""
        self._make_vol("workbuddy", 64)
        self._make_vol("system", 128)
        t = self._backing_target("workbuddy_caches", "HOT")
        t["app"] = "WorkBuddy"
        self.assertTrue(self.m.switch_app_volume("WorkBuddy", [t])["ok"])
        self._set_idle(os.path.join(self.m.mount_path("workbuddy"), "workbuddy_caches"), age=1)
        r = self.m.pool_rebalance(swap_mib=0, idle_sec=120)
        self.assertEqual(r["moved"], [])
        self.assertEqual(self.m.load_index()["volumes"]["workbuddy"]["status"], "active")
        self.assertEqual(self._tree(os.path.join(self.m.mount_path("workbuddy"), "workbuddy_caches")),
                         {"a.txt": "HOT"})

    def test_p75_anti_swap_blocks_grow(self):
        """P75：Swap 高压时暂停自扩容，避免进一步挤占真实内存。"""
        self._make_vol("qq", 64)
        orig_free = self.m.free_mib
        orig_resize = self.m.resize_volume
        calls = []
        self.m.free_mib = lambda mnt: 0.5 if mnt == self.m.mount_path("qq") else orig_free(mnt)
        self.m.resize_volume = lambda key, size, idx=None: calls.append(key) or {"ok": True}
        try:
            r = self.m.auto_scale_volumes(swap_mib=900)
            self.assertEqual(r["events"], [])
            self.assertEqual(calls, [])
            self.m.auto_scale_volumes(swap_mib=0)
            self.assertEqual(calls, ["qq"])
        finally:
            self.m.free_mib = orig_free
            self.m.resize_volume = orig_resize

    def test_p76_orphan_ram_image_cleanup(self):
        """P76：仅回收无挂载且未登记索引的 ram:// 孤儿映像。"""
        idx = self.m.load_index()
        info = ("=" * 20).join([
            "image-path : ram://131072\nblockcount : 131072\n/dev/disk88\t/Volumes/InUse\n",
            "image-path : ram://131072\nblockcount : 131072\n/dev/disk89\n",
            "image-path : ram://262144\nblockcount : 262144\n/dev/disk90\n",
        ])
        calls = []
        orig_run = self.m.RUN

        def fake_run(argv, timeout=30):
            if argv == ["/usr/bin/hdiutil", "info"]:
                return 0, info, ""
            if argv[:2] == ["/usr/bin/hdiutil", "detach"]:
                calls.append(argv[2])
                return 0, "", ""
            return orig_run(argv, timeout)

        self.m.RUN = fake_run
        try:
            r = self.m.reclaim_orphan_ram_images(idx)
            self.assertTrue(r["ok"])
            self.assertEqual(calls, ["/dev/disk89", "/dev/disk90"])
            self.assertEqual(r["freed_mib"], 192)
        finally:
            self.m.RUN = orig_run

    def test_p77_pool_idempotent_no_dangling(self):
        """P77：池化调度重复执行幂等，且全程 0 悬空。"""
        self._make_vol("workbuddy", 64)
        self._make_vol("system", 128)
        t = self._backing_target("workbuddy_caches", "IDLE")
        t["app"] = "WorkBuddy"
        self.assertTrue(self.m.switch_app_volume("WorkBuddy", [t])["ok"])
        self._set_idle(os.path.join(self.m.mount_path("workbuddy"), "workbuddy_caches"))
        r1 = self.m.pool_rebalance(swap_mib=0, idle_sec=120)
        r2 = self.m.pool_rebalance(swap_mib=0, idle_sec=120)
        self.assertTrue(len(r1["moved"]) >= 1)
        self.assertEqual(r2["moved"], [])
        self.assertEqual(r2["released"], [])
        idx = self.m.load_index()
        self.assertEqual([k for k, e in idx["targets"].items()
                          if e.get("src") and not os.path.isdir(os.path.realpath(e["src"]))], [])


    def test_p78_auto_rebuild_grace_prevents_create_release_oscillation(self):
        """P78：自动重建卷 300s 内不得被池化释放，避免「重建→判空→释放」反复预占真实内存。"""
        import time
        self._make_vol("dev", 64)
        self._make_vol("system", 128)
        idx = self.m.load_index()
        idx["volumes"]["dev"]["auto_rebuild_at"] = time.time()
        self.m.save_index(idx)
        r1 = self.m.pool_rebalance(swap_mib=0, idle_sec=120)
        self.assertNotIn("dev", [x["key"] for x in r1["released"]])
        self.assertTrue(self.m.is_mounted(self.m.mount_path("dev")))
        idx = self.m.load_index()
        idx["volumes"]["dev"]["auto_rebuild_at"] = time.time() - 301
        self.m.save_index(idx)
        r2 = self.m.pool_rebalance(swap_mib=0, idle_sec=120)
        self.assertIn("dev", [x["key"] for x in r2["released"]])
        self.assertFalse(self.m.is_mounted(self.m.mount_path("dev")))


    def test_p79_resize_tmp_never_joins_pool_or_balance(self):
        """P79：__resize 临时卷不得参与池化搬运/自扩缩/借还，防止 resize 中途目标迁入临时卷。"""
        self._make_vol("dev", 64)
        self._make_vol("system", 128)
        self._make_vol("system__resize", 128)
        r = self.m.pool_rebalance(swap_mib=0, idle_sec=120)
        self.assertEqual(r["moved"], [])
        self.assertNotIn("system__resize", [x["key"] for x in r["released"]])
        self.assertTrue(self.m.is_mounted(self.m.mount_path("system__resize")))


    def test_p81_orphan_mounted_resize_tmp_reclaimed_when_empty(self):
        """P81：已挂载但不在索引的空 __resize 临时卷自动回收；有业务数据或索引内则不碰。"""
        idx = self.m.load_index()
        empty_dir = os.path.join(self.tmp, "WBPart_system__resize")
        busy_dir = os.path.join(self.tmp, "WBPart_dev__resize")
        in_use_dir = os.path.join(self.tmp, "WBPart_qq__resize")
        for p in (empty_dir, busy_dir, in_use_dir):
            os.makedirs(p, exist_ok=True)
        with open(os.path.join(busy_dir, "important.dat"), "wb") as f:
            f.write(b"DATA")
        info = ("=" * 20).join([
            "image-path : ram://131072\nblockcount : 131072\n/dev/disk91\t%s\n" % empty_dir,
            "image-path : ram://131072\nblockcount : 131072\n/dev/disk92\t%s\n" % busy_dir,
            "image-path : ram://131072\nblockcount : 131072\n/dev/disk93\t%s\n" % in_use_dir,
        ])
        idx["volumes"]["qq__resize"] = {
            "dev": "/dev/disk93", "mount": in_use_dir, "size_mib": 64,
            "status": "active", "kind": "partition", "app": "QQ",
        }
        self.m.save_index(idx)
        calls = []
        orig_run = self.m.RUN

        def fake_run(argv, timeout=30):
            if argv == ["/usr/bin/hdiutil", "info"]:
                return 0, info, ""
            if argv[:2] == ["/usr/bin/hdiutil", "detach"]:
                calls.append(argv[2])
                return 0, "", ""
            return orig_run(argv, timeout)

        self.m.RUN = fake_run
        try:
            r = self.m.reclaim_orphan_ram_images(self.m.load_index())
            self.assertTrue(r["ok"])
            self.assertEqual(calls, ["/dev/disk91"])
            self.assertEqual(r["freed_mib"], 64)
        finally:
            self.m.RUN = orig_run


    def _bulk_target(self, key, app="QQ", size_kib=8, content="BULK"):
        """构造带真实文件体积的目标（物理目录或 backing 软链由调用方选择）。"""
        src = os.path.join(self.tmp, "src", key)
        back = os.path.join(self.tmp, "backing", key)
        os.makedirs(back, exist_ok=True)
        with open(os.path.join(back, "a.bin"), "wb") as f:
            b = content.encode("utf-8")
            reps = (size_kib * 1024) // max(1, len(b)) + 1
            f.write((b * reps)[:size_kib * 1024])
        os.makedirs(os.path.dirname(src), exist_ok=True)
        os.symlink(back, src)
        return {"key": key, "src": src, "backing": back,
                "ram": os.path.join(self.m.SHARED_MNT, "Apps", key),
                "app": app, "name": app.lower() + "/" + key, "policy": "writeback"}

    def test_p87_creation_stage_borrows_from_idle_donor_idempotent(self):
        """P87：新建应用卷前优先借调静默卷空闲区；全借时不创建自有卷，重复调用幂等。"""
        self._make_vol("wechat", 128)
        t = self._bulk_target("qq_caches", "QQ", 8, "BORROW")
        r = self.m.switch_app_volume("QQ", [t])
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["borrowed"], [{"key": "qq_caches", "donor": "wechat"}])
        self.assertEqual(r["switched"], ["qq_caches"])
        idx = self.m.load_index()
        self.assertNotIn("qq", idx["volumes"])
        e = idx["targets"]["qq_caches"]
        self.assertEqual(e["borrowed_from"], "wechat")
        self.assertEqual(e["owner_key"], "qq")
        self.assertIn("_borrow/QQ/qq_caches", os.readlink(t["src"]))
        self.assertEqual(self._tree(os.readlink(t["src"]))["a.bin"][:6], "BORROW")
        self.assertEqual(os.path.getsize(os.path.join(os.readlink(t["src"]), "a.bin")), 8 * 1024)
        # 重复切换：目标已在独立卷（借用卷）上，不得再空建 qq 自有卷
        r2 = self.m.switch_app_volume("QQ", [t])
        self.assertTrue(r2["ok"], r2)
        self.assertNotIn("qq", self.m.load_index()["volumes"])
        self.assertEqual(os.readlink(t["src"]), os.path.join(
            self.m.mount_path("wechat"), "_borrow", "QQ", "qq_caches"))

    def test_p88_donor_pressure_creates_compact_owner_and_returns(self):
        """P88：donor 余量紧张时为借用方按需建紧凑自有卷并归还借用数据，0 丢数据。"""
        self._make_vol("wechat", 128)
        t = self._bulk_target("qq_caches", "QQ", 16, "RET")
        self.assertTrue(self.m.switch_app_volume("QQ", [t])["ok"])
        orig_free = self.m.free_mib
        self.m.free_mib = lambda mnt: (
            5.0 if os.path.realpath(mnt) == os.path.realpath(self.m.mount_path("wechat"))
            else orig_free(mnt))
        try:
            rec = self.m.reconcile()
        finally:
            self.m.free_mib = orig_free
        self.assertTrue(rec["ok"], rec)
        self.assertEqual(rec["returned"], ["qq_caches"])
        idx = self.m.load_index()
        self.assertIn("qq", idx["volumes"])
        self.assertGreaterEqual(idx["volumes"]["qq"]["size_mib"], 64)
        self.assertIsNone(idx["targets"]["qq_caches"]["borrowed_from"])
        self.assertEqual(os.readlink(t["src"]),
                         os.path.join(self.m.mount_path("qq"), "qq_caches"))
        self.assertEqual(self._tree(os.readlink(t["src"]))["a.bin"][:3], "RET")
        self.assertEqual(os.path.getsize(os.path.join(os.readlink(t["src"]), "a.bin")), 16 * 1024)
        self.assertFalse(os.path.exists(os.path.join(self.m.mount_path("wechat"), "_borrow")))

    def test_p89_return_one_borrowed_keeps_sibling_targets(self):
        """P89：同应用同一 donor 多个借用目标，归还其一不得删除其它借用目标数据。"""
        self._make_vol("wechat", 128)
        t1 = self._bulk_target("qq_caches", "QQ", 4, "ONE")
        t2 = self._bulk_target("qq_logs", "QQ", 4, "TWO")
        r = self.m.switch_app_volume("QQ", [t1, t2])
        self.assertTrue(r["ok"], r)
        self.assertEqual(sorted(x["key"] for x in r["borrowed"]), ["qq_caches", "qq_logs"])
        self._make_vol("qq", 128)
        ok = self.m.return_borrowed("qq_caches")
        self.assertTrue(ok["ok"], ok)
        idx = self.m.load_index()
        self.assertIsNone(idx["targets"]["qq_caches"]["borrowed_from"])
        self.assertEqual(idx["targets"]["qq_logs"]["borrowed_from"], "wechat")
        self.assertTrue(os.path.exists(os.path.join(self.m.mount_path("wechat"), "_borrow", "QQ", "qq_logs", "a.bin")))
        self.assertTrue(os.path.exists(t2["src"]))
        self.assertEqual(self._tree(os.readlink(t2["src"]))["a.bin"][:3], "TWO")
        self.assertEqual(os.path.getsize(os.path.join(os.readlink(t2["src"]), "a.bin")), 4 * 1024)
        ok2 = self.m.return_borrowed("qq_logs")
        self.assertTrue(ok2["ok"], ok2)
        self.assertEqual(self._tree(os.readlink(t2["src"]))["a.bin"][:3], "TWO")
        self.assertEqual(os.path.getsize(os.path.join(os.readlink(t2["src"]), "a.bin")), 4 * 1024)
        self.assertFalse(os.path.exists(os.path.join(self.m.mount_path("wechat"), "_borrow")))

    def test_p90_active_donor_not_borrowed_new_volume_created(self):
        """P90：自身目标近期活跃的卷不得作为创建阶段 donor；仍走自有卷创建。"""
        self._make_vol("wechat", 128)
        active = self._bulk_target("wechat_media", "WeChat", 4, "HOT")
        idx = self.m.load_index()
        # 直接在 donor 上登记活跃目标，模拟近期写入（mtime=now）
        dest = os.path.join(self.m.mount_path("wechat"), "wechat_media")
        os.makedirs(dest, exist_ok=True)
        with open(os.path.join(dest, "x.bin"), "wb") as f:
            f.write(b"ACTIVE")
        idx["targets"]["wechat_media"] = {
            "src": active["src"], "dest": dest, "vol_key": "wechat", "app_key": "WeChat",
            "name": "wechat/media", "size_mib": 0.01, "borrowed_from": None, "ts": int(time.time()),
        }
        idx["volumes"]["wechat"]["size_mib"] = 128
        self.m.save_index(idx)
        # donor 余量不足保留 20% 安全余量时，即使小目标也不借用，仍走自有卷创建
        orig_free = self.m.free_mib
        self.m.free_mib = lambda mnt: (
            24.0 if os.path.realpath(mnt) == os.path.realpath(self.m.mount_path("wechat"))
            else orig_free(mnt))
        try:
            t = self._bulk_target("qq_caches", "QQ", 4, "OWN")
            r = self.m.switch_app_volume("QQ", [t])
        finally:
            self.m.free_mib = orig_free
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["borrowed"], [])
        self.assertIn("qq", self.m.load_index()["volumes"])
        self.assertEqual(self._tree(os.readlink(t["src"]))["a.bin"][:3], "OWN")
        self.assertEqual(os.path.getsize(os.path.join(os.readlink(t["src"]), "a.bin")), 4 * 1024)


    def test_p91_shared_target_borrow_owner_policy_no_oscillation(self):
        """P91：原本在共享卷上的目标借调到静默卷时，owner 必须取策略自有卷，不得被 reconcile 退回共享卷。"""
        # 本用例专测借调 owner 与防振荡；固定微块池阈值避免默认 8MiB 分表抢先接管
        old_thr = os.environ.get("WB_RAM_MICRO_POOL_THRESHOLD_MIB")
        os.environ["WB_RAM_MICRO_POOL_THRESHOLD_MIB"] = "32"
        self.addCleanup(lambda: (os.environ.pop("WB_RAM_MICRO_POOL_THRESHOLD_MIB", None)
                                 if old_thr is None else os.environ.__setitem__("WB_RAM_MICRO_POOL_THRESHOLD_MIB", old_thr)))
        self._make_vol("dev", 128)
        self._make_vol("system", 64)
        sh = self._make_vol("shared", 256)
        idx = self.m.load_index()
        idx["volumes"]["shared"]["kind"] = "shared"
        shared_dir = os.path.join(self.m.SHARED_MNT, "system_helpd")
        os.makedirs(shared_dir, exist_ok=True)
        with open(os.path.join(shared_dir, "data.bin"), "wb") as f:
            f.truncate(21 * 1024 * 1024)
        src = os.path.join(self.tmp, "src", "com.apple.helpd")
        os.makedirs(os.path.dirname(src), exist_ok=True)
        os.symlink(shared_dir, src)
        idx["targets"]["system_helpd"] = {
            "src": src, "dest": shared_dir, "vol_key": "shared", "owner_key": "shared",
            "app_key": "System", "name": "system/helpd", "size_mib": 21.0,
            "borrowed_from": None, "ts": int(time.time()),
        }
        self.m.save_index(idx)
        orig_free = self.m.free_mib
        def fake_free(mnt):
            rp = os.path.realpath(mnt)
            if rp == os.path.realpath(self.m.mount_path("system")):
                return 18.0
            if rp == os.path.realpath(self.m.mount_path("dev")):
                return 84.0
            if rp == os.path.realpath(self.m.SHARED_MNT):
                return 240.0
            return orig_free(mnt)
        self.m.free_mib = fake_free
        try:
            t = {"key": "system_helpd", "src": src, "backing": os.path.join(self.tmp, "backing", "system_helpd"),
                 "app": "System", "name": "system/helpd"}
            r = self.m.switch_app_volume("System", [t])
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["borrowed"], [{"key": "system_helpd", "donor": "dev"}])
            e = self.m.load_index()["targets"]["system_helpd"]
            self.assertEqual(e["owner_key"], "system")
            self.assertEqual(e["borrowed_from"], "dev")
            borrow_link = os.readlink(src)
            self.assertIn("_borrow", borrow_link)
            # donor 余量健康且自有卷放不下（需 >53MiB）：不得退回共享卷，也不得每轮振荡
            rec = self.m.reconcile()
            self.assertEqual(rec["returned"], [])
            e2 = self.m.load_index()["targets"]["system_helpd"]
            self.assertEqual(e2["borrowed_from"], "dev")
            self.assertEqual(e2["vol_key"], "dev")
            self.assertEqual(os.readlink(src), borrow_link)
            self.assertEqual(self.m.reconcile()["returned"], [])
        finally:
            self.m.free_mib = orig_free


    def test_p92_memory_pressure_blocks_new_volume_and_grow(self):
        """P92：活跃 swap 或可用内存偏低时，创建应用卷/扩容必须被内存门控拒绝，不得挤占 RAM 推高 swap。"""
        # 1) 可用内存充足：正常创建
        idx = self.m.load_index()
        rec, err = self.m._ensure_app_volume("Demo", {"vol_key": "demo", "size_mib": 64}, idx, need_mib=0)
        self.assertIsNone(err)
        self.assertIsNotNone(rec)
        self.assertEqual(rec["size_mib"], 3)
        # 2) 活跃 swap（每秒换出页面远超阈值）：拒绝新建
        os.environ["WB_RAM_MEM_AVAIL_MIB"] = "8192"
        os.environ["WB_RAM_MEM_SWAPOUT_PPS"] = "500"
        idx = self.m.load_index()
        rec2, err2 = self.m._ensure_app_volume("Fresh", {"vol_key": "fresh", "size_mib": 64}, idx, need_mib=0)
        self.assertIsNone(rec2)
        self.assertIn("memory pressure", err2 or "")
        self.assertNotIn("fresh", self.m.load_index()["volumes"])
        # 3) 可用内存偏低（PRESSURE/CRITICAL）：拒绝新建
        os.environ["WB_RAM_MEM_SWAPOUT_PPS"] = "0"
        os.environ["WB_RAM_MEM_AVAIL_MIB"] = "200"
        rec3, err3 = self.m._ensure_app_volume("Low", {"vol_key": "low", "size_mib": 64}, idx, need_mib=0)
        self.assertIsNone(rec3)
        self.assertIn("memory pressure", err3 or "")
        # 4) 已有卷需要扩容时同样拒绝，原卷容量保持不变
        os.environ["WB_RAM_MEM_AVAIL_MIB"] = "192"
        os.environ["WB_RAM_MEM_SWAPOUT_PPS"] = "0"
        orig_free = self.m.free_mib
        self.m.free_mib = lambda mnt: 4.0
        try:
            idx = self.m.load_index()
            rec4, err4 = self.m._ensure_app_volume("Demo", {"vol_key": "demo", "size_mib": 64}, idx, need_mib=20)
            self.assertIsNone(rec4)
            self.assertIn("memory pressure blocked grow", err4 or "")
            self.assertEqual(self.m.load_index()["volumes"]["demo"]["size_mib"], 3)
        finally:
            self.m.free_mib = orig_free


    def test_p93_small_target_packs_into_busy_donor_headroom(self):
        """P93：小目录块可合并进活跃卷的富余空间；大目录块仍不得占用活跃卷。"""
        self._make_vol("wechat", 128)
        active = self._bulk_target("wechat_media", "WeChat", 4, "HOT")
        idx = self.m.load_index()
        dest = os.path.join(self.m.mount_path("wechat"), "wechat_media")
        os.makedirs(dest, exist_ok=True)
        with open(os.path.join(dest, "x.bin"), "wb") as f:
            f.write(b"ACTIVE")
        idx["targets"]["wechat_media"] = {
            "src": active["src"], "dest": dest, "vol_key": "wechat", "app_key": "WeChat",
            "name": "wechat/media", "size_mib": 0.01, "borrowed_from": None, "ts": int(time.time()),
        }
        idx["volumes"]["wechat"]["size_mib"] = 128
        self.m.save_index(idx)
        orig_free = self.m.free_mib
        self.m.free_mib = lambda mnt: (
            90.0 if os.path.realpath(mnt) == os.path.realpath(self.m.mount_path("wechat"))
            else orig_free(mnt))
        try:
            # 1) plan 层：8MiB 小块（<=32MiB）可借用活跃卷富余空间；60MiB 大块必须自有卷
            plans = self.m.plan_creation_placement(
                self.m.load_index(), "qq", {"qq_small": 8.0, "qq_large": 60.0})
            self.assertEqual(plans["qq_small"], "wechat")
            self.assertEqual(plans["qq_large"], "qq")
            # 2) 端到端：小目标借用活跃卷（保留链与数据完整）
            t = self._bulk_target("qq_caches", "QQ", 4, "PACK")
            r = self.m.switch_app_volume("QQ", [t])
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["borrowed"], [{"key": "qq_caches", "donor": "wechat"}])
            self.assertNotIn("qq", self.m.load_index()["volumes"])
            self.assertIn("_borrow/QQ/qq_caches", os.readlink(t["src"]))
            self.assertEqual(self._tree(os.readlink(t["src"]))["a.bin"][:4], "PACK")
            self.assertEqual(os.path.getsize(os.path.join(os.readlink(t["src"]), "a.bin")), 4 * 1024)
        finally:
            self.m.free_mib = orig_free


    # ---------------- 微块池化分片（DB sharding 思路）P94-P104 ----------------
    _MICRO_ENV_KEYS = ("WB_RAM_MICRO_BLOCK_MIB", "WB_RAM_MICRO_HIGH_WATER",
                       "WB_RAM_MICRO_LOW_WATER", "WB_RAM_MICRO_POOL_THRESHOLD_MIB",
                       "WB_RAM_MICRO_POOL", "WB_RAM_MICRO_MAX_BLOCKS")

    def _micro_env(self, block=1, threshold=100.0, **extra):
        bak = {k: os.environ.get(k) for k in self._MICRO_ENV_KEYS}
        os.environ["WB_RAM_MICRO_BLOCK_MIB"] = str(block)
        os.environ["WB_RAM_MICRO_HIGH_WATER"] = "0.85"
        os.environ["WB_RAM_MICRO_LOW_WATER"] = "0.25"
        os.environ["WB_RAM_MICRO_POOL_THRESHOLD_MIB"] = str(threshold)
        os.environ["WB_RAM_MICRO_POOL"] = "1"
        for k, v in extra.items():
            os.environ[k] = str(v)
        return bak

    def _restore_env(self, bak):
        for k, v in bak.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _fake_capacity_free(self):
        """按卷标称容量与真实树占用计算剩余：让 1MiB 测试微块具有真实容量约束。"""
        orig = self.m.free_mib

        def fake(mnt):
            rp = os.path.realpath(mnt or "")
            for _k, rec in self.m.load_index()["volumes"].items():
                m = rec.get("mount") or ""
                if m and os.path.realpath(m) == rp:
                    size = float(rec.get("size_mib") or 0)
                    return max(0.0, size - self.m._tree_mib(m))
            return orig(mnt)
        return fake

    def _mkfile(self, root, rel, kib, payload=b"Z"):
        p = os.path.join(root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        chunk = payload * 1024
        with open(p, "wb") as f:
            for _ in range(int(kib)):
                f.write(chunk)
        return p

    def _read_all(self, root):
        out = {}
        for dp, _dirs, files in os.walk(root, followlinks=True):
            for fn in files:
                p = os.path.join(dp, fn)
                rel = os.path.relpath(p, root)
                with open(p, "rb") as f:
                    out[rel] = hashlib.sha256(f.read()).hexdigest()
        return out

    def test_p94_large_tree_sharded_across_micro_blocks_with_layered_symlinks(self):
        """P94：大目录按 B.F.D. 拆散到多个微块，可见目录层层软链透明可读，0 丢失。"""
        bak = self._micro_env(block=1)
        orig_free = self.m.free_mib
        self.m.free_mib = self._fake_capacity_free()
        try:
            src = os.path.join(self.tmp, "src", "big_target")
            for i in range(5):
                self._mkfile(src, "big/f%d.bin" % i, 300, bytes([65 + i]))
            self._mkfile(src, "a.bin", 400, b"A")
            before = self._read_all(src)
            r = self.m.pool_target({"key": "big_target", "src": src, "app": "QQ"}, self.m.load_index())
            self.assertTrue(r["ok"], r)
            self.assertEqual(len(r["blocks"]), 3, r)
            self.assertEqual(r["shards"], 6)
            self.assertTrue(os.path.islink(src))
            vis = r["dest"]
            self.assertEqual(os.path.realpath(src), os.path.realpath(vis))
            self.assertIn(os.path.join(self.m.mount_path("mb01"), "_pool", "big_target"), vis)
            # 层层软链：src -> 可见目录（锚点微块）；big 为可见层真实目录；条目软链到不同微块存储
            self.assertTrue(os.path.isdir(os.path.join(src, "big")))
            self.assertFalse(os.path.islink(os.path.join(src, "big")))
            self.assertTrue(os.path.islink(os.path.join(src, "big", "f0.bin")))
            self.assertTrue(os.path.islink(os.path.join(src, "a.bin")))
            self.assertEqual(self._read_all(src), before)
            idx = self.m.load_index()
            e = idx["targets"]["big_target"]
            self.assertTrue(e["pool"])
            self.assertEqual(len(e["pool_shards"]), 6)
            self.assertGreaterEqual(len({sh["vol_key"] for sh in e["pool_shards"]}), 3)
            self.assertEqual(len(self.m._micro_blocks(idx)), 3)
            for sh in e["pool_shards"]:
                self.assertTrue(os.path.isdir(sh["dest"]) or os.path.isfile(sh["dest"]))
                self.assertTrue(os.path.exists(sh["link"]))
                self.assertNotIn("dangling", sh["link"])
            st = self.m.micro_status(idx)
            self.assertEqual(len(st["blocks"]), 3)
            self.assertEqual(st["pools"]["big_target"]["shards"], 6)
            # 无旧临时副本残留、原物理目录已替换为透明软链
            parent_files = [n for n in os.listdir(os.path.dirname(src)) if ".wbpool_tmp" in n]
            self.assertEqual(parent_files, [])
        finally:
            self.m.free_mib = orig_free
            self._restore_env(bak)

    def test_p95_memory_pressure_blocks_micro_block_create(self):
        """P95：可用内存偏低/活跃 swap 时禁止新建微块池，原目录保持不变。"""
        bak = self._micro_env(block=1)
        orig_free = self.m.free_mib
        self.m.free_mib = self._fake_capacity_free()
        try:
            src = os.path.join(self.tmp, "src", "gate_target")
            self._mkfile(src, "x.bin", 64, b"G")
            before = self._read_all(src)
            os.environ["WB_RAM_MEM_AVAIL_MIB"] = "200"
            r = self.m.pool_target({"key": "gate_target", "src": src, "app": "QQ"}, self.m.load_index())
            self.assertFalse(r["ok"])
            self.assertIn("memory pressure", r["error"])
            self.assertTrue(os.path.isdir(src) and not os.path.islink(src))
            self.assertEqual(self._read_all(src), before)
            self.assertEqual(self.m._micro_blocks(self.m.load_index()), {})
            self.assertNotIn("gate_target", self.m.load_index()["targets"])
            # 活跃 swap 写入同样拒绝
            os.environ["WB_RAM_MEM_AVAIL_MIB"] = "8192"
            os.environ["WB_RAM_MEM_SWAPOUT_PPS"] = "500"
            r2 = self.m.pool_target({"key": "gate_target", "src": src, "app": "QQ"}, self.m.load_index())
            self.assertFalse(r2["ok"])
            self.assertIn("memory pressure", r2["error"])
            self.assertEqual(self.m._micro_blocks(self.m.load_index()), {})
        finally:
            os.environ["WB_RAM_MEM_SWAPOUT_PPS"] = "0"
            os.environ["WB_RAM_MEM_AVAIL_MIB"] = "8192"
            self.m.free_mib = orig_free
            self._restore_env(bak)

    def test_p96_pool_copy_failure_rolls_back_cleanly(self):
        """P96：分片复制中途失败必须完整回滚：原目录/数据不变、无残留微块与存储。"""
        bak = self._micro_env(block=1)
        orig_free = self.m.free_mib
        self.m.free_mib = self._fake_capacity_free()
        orig_copy = self.m._merge_copy
        calls = [0]

        def flaky(src, dst):
            calls[0] += 1
            if calls[0] >= 2:
                raise OSError("injected shard copy failure")
            return orig_copy(src, dst)
        self.m._merge_copy = flaky
        try:
            src = os.path.join(self.tmp, "src", "rb_target")
            self._mkfile(src, "x/a.bin", 300, b"X")
            self._mkfile(src, "y/b.bin", 300, b"Y")
            before = self._read_all(src)
            r = self.m.pool_target({"key": "rb_target", "src": src, "app": "QQ"}, self.m.load_index())
            self.assertFalse(r["ok"])
            self.assertTrue(r.get("rolled_back"))
            self.assertIn("injected shard copy failure", r["error"])
            self.assertTrue(os.path.isdir(src) and not os.path.islink(src))
            self.assertEqual(self._read_all(src), before)
            idx = self.m.load_index()
            self.assertNotIn("rb_target", idx["targets"])
            self.assertEqual(self.m._micro_blocks(idx), {})
            for rec in idx["volumes"].values():
                m = rec.get("mount") or ""
                if m:
                    self.assertFalse(os.path.exists(os.path.join(m, "_pool", "rb_target")))
        finally:
            self.m._merge_copy = orig_copy
            self.m.free_mib = orig_free
            self._restore_env(bak)

    def test_p97_high_water_offloads_to_new_micro_block(self):
        """P97：直写把锚点微块推过高水位时，自动迁出到新微块并保持透明可读。"""
        bak = self._micro_env(block=1)
        orig_free = self.m.free_mib
        self.m.free_mib = self._fake_capacity_free()
        try:
            src = os.path.join(self.tmp, "src", "hot_target")
            self._mkfile(src, "a.bin", 464, b"A")
            self._mkfile(src, "b.bin", 464, b"B")
            r = self.m.pool_target({"key": "hot_target", "src": src, "app": "QQ"}, self.m.load_index())
            self.assertTrue(r["ok"], r)
            before = self._read_all(src)
            # 模拟应用向可见目录直写新文件（落在锚点微块真实目录）
            self._mkfile(os.path.realpath(src), "new.bin", 464, b"N")
            before["new.bin"] = hashlib.sha256(b"N" * 464 * 1024).hexdigest()
            bal = self.m.micro_balance(idle_sec=0)
            self.assertTrue(bal["ok"], bal)
            self.assertGreaterEqual(len(bal["moved"]), 1, bal)
            self.assertGreaterEqual(len(bal["created"]), 1, bal)
            self.assertEqual(bal["blocked"], [])
            self.assertEqual(self._read_all(src), before)
            idx = self.m.load_index()
            # 锚点块压力已恢复到高水位以下
            rec = idx["volumes"]["mb01"]
            size = float(rec["size_mib"])
            used = size - self.m.free_mib(rec["mount"])
            self.assertLessEqual(used / size, 0.85 + 1e-6)
            e = idx["targets"]["hot_target"]
            self.assertTrue(e["pool"])
            for sh in e["pool_shards"]:
                self.assertTrue(os.path.exists(sh["link"]))
                self.assertTrue(os.path.lexists(sh["dest"]))
        finally:
            self.m.free_mib = orig_free
            self._restore_env(bak)

    def test_p98_busy_shards_not_moved_by_balance(self):
        """P98：仍有近期写入的分片/直写文件不得在再平衡中搬动（idle 门控）。"""
        bak = self._micro_env(block=1)
        orig_free = self.m.free_mib
        self.m.free_mib = self._fake_capacity_free()
        try:
            src = os.path.join(self.tmp, "src", "busy_target")
            self._mkfile(src, "a.bin", 464, b"A")
            self.assertTrue(self.m.pool_target({"key": "busy_target", "src": src, "app": "QQ"},
                                               self.m.load_index())["ok"])
            self._mkfile(os.path.realpath(src), "new.bin", 464, b"N")
            n_before = len(self.m._micro_blocks(self.m.load_index()))
            bal = self.m.micro_balance(idle_sec=3600)
            self.assertEqual(bal["moved"], [])
            self.assertEqual(bal["created"], [])
            self.assertEqual(len(self.m._micro_blocks(self.m.load_index())), n_before)
            self.assertEqual(open(os.path.join(src, "new.bin"), "rb").read(), b"N" * 464 * 1024)
            self.assertEqual(open(os.path.join(src, "a.bin"), "rb").read(), b"A" * 464 * 1024)
        finally:
            self.m.free_mib = orig_free
            self._restore_env(bak)

    def test_p99_orphan_shard_gc_and_low_water_block_release(self):
        """P99：应用经可见路径删除文件→孤立存储被回收；低水位/空微块清空后整卷卸载。"""
        bak = self._micro_env(block=1)
        orig_free = self.m.free_mib
        self.m.free_mib = self._fake_capacity_free()
        try:
            src = os.path.join(self.tmp, "src", "gc_target")
            self._mkfile(src, "big1.bin", 848, b"1")   # 0.828125 MiB -> mb01
            self._mkfile(src, "big2.bin", 848, b"2")   # -> mb02
            self._mkfile(src, "tiny.bin", 32, b"3")    # 0.03125 MiB -> mb03 低水位块
            r = self.m.pool_target({"key": "gc_target", "src": src, "app": "QQ"}, self.m.load_index())
            self.assertTrue(r["ok"], r)
            self.assertEqual(len(self.m._micro_blocks(self.m.load_index())), 3, r)
            # 应用经可见路径删除 big2（删除软链）；对应微块存储成为孤立分片
            os.unlink(os.path.join(src, "big2.bin"))
            bal = self.m.micro_balance(idle_sec=0)
            self.assertTrue(bal["ok"], bal)
            self.assertEqual([g["rel"] for g in bal["gc"]], ["big2.bin"])
            self.assertTrue(bal["released"], bal)
            self.assertIn("mb03", [x["key"] for x in bal["released"]])
            idx = self.m.load_index()
            self.assertNotIn("mb03", self.m._micro_blocks(idx))
            e = idx["targets"]["gc_target"]
            self.assertEqual(sorted(sh["rel"] for sh in e["pool_shards"]),
                             ["big1.bin", "tiny.bin"])
            self.assertFalse(os.path.exists(os.path.join(src, "big2.bin")))
            self.assertEqual(open(os.path.join(src, "big1.bin"), "rb").read(), b"1" * 848 * 1024)
            self.assertEqual(open(os.path.join(src, "tiny.bin"), "rb").read(), b"3" * 32 * 1024)
        finally:
            self.m.free_mib = orig_free
            self._restore_env(bak)

    def test_p100_heal_rebuilds_pool_view_from_index_shards(self):
        """P100：锚点卷重建后按索引分片记录重建可见目录与软链，路径恢复可读。"""
        bak = self._micro_env(block=1)
        orig_free = self.m.free_mib
        self.m.free_mib = self._fake_capacity_free()
        try:
            src = os.path.join(self.tmp, "src", "heal_target")
            self._mkfile(src, "d/a.bin", 300, b"H")
            self._mkfile(src, "b.bin", 300, b"I")
            r = self.m.pool_target({"key": "heal_target", "src": src, "app": "QQ"}, self.m.load_index())
            self.assertTrue(r["ok"], r)
            before = self._read_all(src)
            vis = r["dest"]
            idx = self.m.load_index()
            # 模拟锚点卷丢盘（索引仍 active、挂载消失）并丢失可见目录；分片存储仍在原路径下
            dev = idx["volumes"]["mb01"]["dev"]
            self.mounts.pop(dev, None)
            self.assertFalse(self.m.is_mounted(idx["volumes"]["mb01"]["mount"]))
            shutil.rmtree(vis, ignore_errors=True)
            self.assertFalse(os.path.exists(src))
            res = self.m.heal_missing_volumes(self.m.load_index())
            self.assertTrue(res["ok"], res)
            self.assertIn("mb01", res["healed"])
            self.assertTrue(os.path.islink(src) and os.path.isdir(os.path.realpath(src)))
            self.assertEqual(self._read_all(src), before)
            idx2 = self.m.load_index()
            self.assertEqual(idx2["volumes"]["mb01"].get("kind"), "micro")
            self.assertIn("mb01", self.m._micro_blocks(idx2))
            e = idx2["targets"]["heal_target"]
            for sh in e["pool_shards"]:
                self.assertTrue(os.path.islink(sh["link"]))
                self.assertEqual(os.path.realpath(sh["link"]), os.path.realpath(sh["dest"]))
            # 卷挂载点/状态根本身拒绝池化
            guard = self.m.pool_target({"key": "root_guard", "src": self.m.part_root(), "app": "QQ"}, idx2)
            self.assertFalse(guard["ok"])
            self.assertIn("refuse to pool volume root", guard["error"])
        finally:
            self.m.free_mib = orig_free
            self._restore_env(bak)

    def test_p101_switch_routes_large_target_to_micro_pool_and_is_idempotent(self):
        """P101：switch_app_volume 对超阈值目标走微块分片，不建专用卷；重复调用幂等。"""
        bak = self._micro_env(block=1, threshold=0.25)
        orig_free = self.m.free_mib
        self.m.free_mib = self._fake_capacity_free()
        try:
            t = self._bulk_target("qq_big", "QQ", 400, "POOL")  # 400KiB ≈ 0.39MiB >= 0.25 阈值
            before = self._read_all(os.path.realpath(t["src"]))
            r = self.m.switch_app_volume("QQ", [t])
            self.assertTrue(r["ok"], r)
            self.assertEqual([x["key"] for x in r["pooled"]], ["qq_big"])
            self.assertEqual(r["switched"], ["qq_big"])
            idx = self.m.load_index()
            self.assertNotIn("qq", idx["volumes"])
            self.assertTrue(idx["targets"]["qq_big"]["pool"])
            self.assertEqual(self._read_all(t["src"]), before)
            self.assertIn("a.bin", before)
            r2 = self.m.switch_app_volume("QQ", [t])
            self.assertTrue(r2["ok"], r2)
            self.assertEqual(r2["pooled"], [])
            self.assertNotIn("qq", self.m.load_index()["volumes"])
            self.assertEqual(self._read_all(t["src"]), before)
            # 小目标仍走原有借调/专用卷逻辑，不被池化
            small = self._bulk_target("qq_small", "QQ", 64, "SMALL")
            self._make_vol("wechat", 128)
            r3 = self.m.switch_app_volume("QQ", [small])
            self.assertTrue(r3["ok"], r3)
            self.assertEqual(r3["pooled"], [])
            self.assertFalse((self.m.load_index()["targets"].get("qq_small") or {}).get("pool"))
        finally:
            self.m.free_mib = orig_free
            self._restore_env(bak)

    def test_p102_oversized_file_and_empty_dir_pool_behaviour(self):
        """P102：单文件超微块容量时拒绝并保持原样；空目录可池化且透明为空。"""
        bak = self._micro_env(block=1)
        orig_free = self.m.free_mib
        self.m.free_mib = self._fake_capacity_free()
        try:
            src = os.path.join(self.tmp, "src", "huge_target")
            self._mkfile(src, "huge.bin", 900, b"Q")  # 0.879MiB > 单微块可用 0.85MiB
            before = self._read_all(src)
            r = self.m.pool_target({"key": "huge_target", "src": src, "app": "QQ"}, self.m.load_index())
            self.assertFalse(r["ok"])
            self.assertIn("entry too large", r["error"])
            self.assertTrue(os.path.isdir(src) and not os.path.islink(src))
            self.assertEqual(self._read_all(src), before)
            self.assertEqual(self.m._micro_blocks(self.m.load_index()), {})
            # 空目录
            empty = os.path.join(self.tmp, "src", "empty_target")
            os.makedirs(empty)
            r2 = self.m.pool_target({"key": "empty_target", "src": empty, "app": "QQ"},
                                    self.m.load_index())
            self.assertTrue(r2["ok"], r2)
            self.assertEqual(r2["shards"], 0)
            self.assertTrue(os.path.islink(empty) and os.path.isdir(os.path.realpath(empty)))
            self.assertEqual(os.listdir(empty), [])
        finally:
            self.m.free_mib = orig_free
            self._restore_env(bak)

    def test_p103_micro_blocks_excluded_from_generic_pool_scale_balance(self):
        """P103：微块不参与通用整目录 pool_rebalance/auto_scale/auto_balance，避免破坏分片软链。"""
        bak = self._micro_env(block=1)
        orig_free = self.m.free_mib
        self.m.free_mib = self._fake_capacity_free()
        try:
            src = os.path.join(self.tmp, "src", "iso_target")
            self._mkfile(src, "x.bin", 400, b"X")
            r = self.m.pool_target({"key": "iso_target", "src": src, "app": "QQ"}, self.m.load_index())
            self.assertTrue(r["ok"], r)
            before = self._read_all(src)
            _ = self.m.pool_rebalance(swap_mib=0, idle_sec=0)
            self.assertEqual(self.m.auto_scale_volumes(swap_mib=0), {"ok": True, "events": []})
            self.assertEqual(self.m.auto_balance(idle_sec=0)["borrowed"], [])
            idx = self.m.load_index()
            self.assertIn("mb01", self.m._micro_blocks(idx))
            self.assertEqual(self._read_all(src), before)
            self.assertEqual(self.m.reclaim_idle_volume("mb01", idx).get("ok"), False)
            # 守护通用释放循环必须跳过微块卷（只允许 micro_balance 自身回收），否则会强制卸载分片块丢数据
            apps_src = open(os.path.join(HERE, ".ram_apps.py"), encoding="utf-8").read()
            self.assertIn('rec.get("status") != "active" or rec.get("kind") in ("shared", "micro")', apps_src)
            mon_src = open(os.path.join(HERE, ".ram_monitor.py"), encoding="utf-8").read()
            self.assertIn('v["kind"] not in ("shared", "micro")', mon_src)
            self.assertIn('"microBlocks"', mon_src)
        finally:
            self.m.free_mib = orig_free
            self._restore_env(bak)

    def test_p104_shared_surplus_as_micro_borrow_donor(self):
        """P104：微块高水位且余量不足时借共享卷富余空间，不新建物理卷；共享卷保留自身增长护栏。"""
        bak = self._micro_env(block=8)
        orig_free = self.m.free_mib
        orig_ism = self.m.is_mounted
        self.m.is_mounted = lambda mp: bool(mp and os.path.isdir(mp))
        try:
            idx = self.m.load_index()
            mb = idx["volumes"].get("mb01") or idx["volumes"].setdefault("mb01", {})
            mb.update({"status": "active", "kind": "micro", "size_mib": 8,
                       "mount": os.path.join(self.tmp, "mb01"), "app": "MicroPool"})
            os.makedirs(mb["mount"], exist_ok=True)
            sh = idx["volumes"].setdefault("shared", {})
            sh.update({"status": "active", "kind": "shared", "size_mib": 188,
                       "mount": os.path.join(self.tmp, "shared2")})
            os.makedirs(sh["mount"], exist_ok=True)
            mb_m, sh_m = os.path.realpath(mb["mount"]), os.path.realpath(sh["mount"])
            self.m.free_mib = lambda mnt: (1.0 if os.path.realpath(mnt or "") == mb_m else
                                           130.0 if os.path.realpath(mnt or "") == sh_m else
                                           orig_free(mnt))
            self.assertAlmostEqual(self.m._shared_borrowable_mib(idx), 130 - 24, places=1)
            item = {"tkey": "t1", "rel": "a.dat", "size": 4.0, "age": 3600,
                    "type": "dir", "real": os.path.join(mb["mount"], "a.dat"),
                    "link": os.path.join(self.tmp, "view", "a.dat"), "is_dir": False}
            moves = []
            self.m._pool_items_on_block = lambda i, k: [item] if k == "mb01" else []
            self.m._move_pool_item = lambda i, it, dest, cfg: moves.append(dest)
            res = self.m.micro_balance(idx, idle_sec=120)
            self.assertEqual(moves, ["shared"], res)
            self.assertEqual(res["created"], [])
            self.assertEqual(res["moved"][0]["to"], "shared")
        finally:
            self.m.free_mib = orig_free
            self.m.is_mounted = orig_ism
            self._restore_env(bak)

    def test_p105_auto_balance_can_borrow_from_shared_surplus(self):
        """P105：专有卷不足时自动借共享卷富余空间，且共享卷只借出扣除护栏后的部分。"""
        orig_free = self.m.free_mib
        orig_borrow = self.m.borrow_target
        orig_reconcile = self.m.reconcile
        orig_ism = self.m.is_mounted
        self.m.is_mounted = lambda mp: bool(mp and os.path.isdir(mp))
        try:
            idx = self.m.load_index()
            dv = idx["volumes"].setdefault("dev", {})
            dv.update({"status": "active", "kind": "app", "size_mib": 3,
                       "mount": os.path.join(self.tmp, "dev_vol")})
            os.makedirs(dv["mount"], exist_ok=True)
            sh = idx["volumes"].setdefault("shared", {})
            sh.update({"status": "active", "kind": "shared", "size_mib": 188,
                       "mount": os.path.join(self.tmp, "shared2")})
            os.makedirs(sh["mount"], exist_ok=True)
            dv_m, sh_m = os.path.realpath(dv["mount"]), os.path.realpath(sh["mount"])
            self.m.free_mib = lambda mnt: (1.0 if os.path.realpath(mnt or "") == dv_m else
                                           130.0 if os.path.realpath(mnt or "") == sh_m else
                                           orig_free(mnt))
            real = os.path.join(self.tmp, "src_dev_real")
            os.makedirs(real, exist_ok=True)
            src = os.path.join(self.tmp, "src_dev")
            os.symlink(real, src)
            idx["targets"]["dev_cache"] = {"key": "dev_cache", "src": src, "dest": src,
                                           "vol_key": "dev", "size_mib": 8, "app": "Dev"}
            donors = []
            def fake_borrow(t, donor, i=None, **kw):
                donors.append(donor)
                return {"ok": True, "donor": donor}
            self.m.borrow_target = fake_borrow
            self.m.reconcile = lambda i, **kw: {"ok": True, "returned": []}
            res = self.m.auto_balance(idx, idle_sec=0)
            self.assertEqual(donors, ["shared"], res)
            self.assertEqual(res["borrowed"][0]["to"], "shared")
        finally:
            self.m.free_mib = orig_free
            self.m.borrow_target = orig_borrow
            self.m.reconcile = orig_reconcile
            self.m.is_mounted = orig_ism

    def test_p106_micro_move_cooldown_prevents_ping_pong(self):
        """P106：同一分片迁移后冷却期内不得被高/低水位反复搬迁（杜绝 ping-pong IO）。"""
        bak = self._micro_env(block=1)
        orig_cool = self.m.MICRO_MOVE_COOLDOWN_SEC
        orig_free = self.m.free_mib
        orig_ism = self.m.is_mounted
        orig_items = self.m._pool_items_on_block
        orig_move = self.m._move_pool_item
        self.m.MICRO_MOVE_COOLDOWN_SEC = 600.0
        self.m.is_mounted = lambda mp: bool(mp and os.path.isdir(mp))
        try:
            idx = self.m.load_index()
            mb = idx["volumes"].setdefault("mb01", {})
            mb.update({"status": "active", "kind": "micro", "size_mib": 1,
                       "mount": os.path.join(self.tmp, "cool_mb01")})
            os.makedirs(mb["mount"], exist_ok=True)
            mb_real = os.path.realpath(mb["mount"])
            self.m.free_mib = lambda mnt: (0.05 if os.path.realpath(mnt or "") == mb_real
                                           else orig_free(mnt))
            now = time.time()
            item = {"type": "shard", "tkey": "hot", "rel": "a.json", "size": 0.38,
                    "age": 3600, "moved_at": now, "vol_key": "mb01", "shard_idx": 0,
                    "real": os.path.join(mb["mount"], "a.json"),
                    "link": os.path.join(self.tmp, "view", "a.json"), "is_dir": False}
            moved = []
            self.m._pool_items_on_block = lambda i, k: [item] if k == "mb01" else []
            self.m._move_pool_item = lambda i, it, d, c: moved.append(d)
            bal = self.m.micro_balance(idx, idle_sec=120)
            self.assertEqual(bal["moved"], [], bal)
            self.assertEqual(moved, [], "冷却期内不得再次迁出")
            # 冷却过期后（跨重启由 shard.moved_at 判断）允许迁出
            item["moved_at"] = now - 1200
            self.m._LAST_MOVE_TS.clear()
            bal2 = self.m.micro_balance(idx, idle_sec=120)
            self.assertTrue(bal2["moved"], bal2)
            self.assertTrue(moved, "冷却过期后应恢复迁出")
        finally:
            self.m.MICRO_MOVE_COOLDOWN_SEC = orig_cool
            self.m.free_mib = orig_free
            self.m.is_mounted = orig_ism
            self.m._pool_items_on_block = orig_items
            self.m._move_pool_item = orig_move
            self._restore_env(bak)

    def test_p107_pool_move_cooldown_prevents_ping_pong(self):
        """P107：池化搬迁后冷却期内不得反复搬动同一目标（杜绝每日上万次无效小搬运）。"""
        self._make_vol("dev", 64)
        self._make_vol("system", 128)
        t1 = self._backing_target("dev_c1", "A" * 20)
        self.assertTrue(self.m.switch_app_volume("Dev", [t1])["ok"])
        self._set_idle(os.path.join(self.m.mount_path("dev"), "dev_c1"))
        orig_free = self.m.free_mib
        self.m.free_mib = lambda mnt: (4.0 if self.m.mount_path("dev") == mnt else orig_free(mnt))
        try:
            r1 = self.m.pool_rebalance(swap_mib=0, idle_sec=120)
            self.assertEqual(len(r1["moved"]), 1, r1)
            r2 = self.m.pool_rebalance(swap_mib=0, idle_sec=120)
            self.assertEqual(r2["moved"], [], "冷却期内不得再次迁出")
            idx = self.m.load_index()
            idx["targets"]["dev_c1"]["last_move_ts"] = time.time() - (self.m.POOL_MOVE_COOLDOWN_SEC + 60)
            self.m._POOL_LAST_MOVE_TS.clear()
            self.m.save_index(idx)
            r3 = self.m.pool_rebalance(swap_mib=0, idle_sec=120)
            self.assertEqual(len(r3["moved"]), 1, r3)
        finally:
            self.m.free_mib = orig_free


    def test_p110_pool_offload_min_benefit_dual_entry_and_matrix(self):
        """P110：最小搬移收益判据逐组合 + 两个搬移入口都应用，禁止只改首个。"""
        with open(os.path.join(HERE, ".ram_partitions.py"), encoding="utf-8") as fh:
            core = fh.read()
        self.assertIn("WB_RAM_POOL_MIN_OFFLOAD_MIB", core)
        self.assertNotIn('os.environ.get("WB_RAM_POOL_MIN_OFFLOAD_MIB", "0")', core)
        for needle in ("def _pool_offload_worthy(item, anti_swap):",
                       "if anti_swap:",
                       'return float(item.get("size_mib") or 0.0) + 1e-9 >= POOL_MIN_OFFLOAD_MIB',
                       "if not _pool_offload_worthy(item, anti_swap):"):
            self.assertIn(needle, core, needle)
        # 两个入口（爆满分流 / 低利用合并）各一次调用，逐实例核对不抽样
        self.assertEqual(core.count("if not _pool_offload_worthy(item, anti_swap):"), 2, core)
        m = load_mod()
        m.POOL_MIN_OFFLOAD_MIB = 0.05
        cases = [({"size_mib": 0.01}, False, False),
                 ({"size_mib": 0.049}, False, False),
                 ({"size_mib": 0.05}, False, True),
                 ({"size_mib": 1.0}, False, True),
                 ({"size_mib": 0.01}, True, True),
                 ({}, False, False)]
        for item, anti, want in cases:
            self.assertEqual(m._pool_offload_worthy(item, anti), want, (item, anti, want))


    def test_p111_micro_high_water_min_benefit_matrix(self):
        """P111：微块高水位最小搬移收益逐实例 + Swap 高压放行 + 低水位清空卸载保留。"""
        with open(os.path.join(HERE, ".ram_partitions.py"), encoding="utf-8") as fh:
            core = fh.read()
        self.assertIn("WB_RAM_MICRO_MIN_OFFLOAD_MIB", core)
        self.assertIn('os.environ.get("WB_RAM_MICRO_MIN_OFFLOAD_MIB", "0.5")', core)
        for needle in ("def _micro_offload_worthy(item, anti_swap):",
                       "and _micro_offload_worthy(it, anti_swap)"):
            self.assertIn(needle, core, needle)
        self.assertEqual(core.count("and _micro_offload_worthy(it, anti_swap)"), 1)
        m = load_mod()
        self.assertEqual(m.MICRO_MIN_OFFLOAD_MIB, 0.5)
        m.MICRO_MIN_OFFLOAD_MIB = 0.5
        cases = [({"size": 0.0}, False, False),
                 ({"size": 0.03}, False, False),
                 ({"size": 0.38}, False, False),
                 ({"size": 0.49}, False, False),
                 ({"size": 0.5}, False, True),
                 ({"size": 3.63}, False, True),
                 ({"size": 6.57}, False, True),
                 ({"size": 0.0}, True, True),
                 ({"size": 0.38}, True, True),
                 ({}, False, False)]
        for item, anti, want in cases:
            self.assertEqual(m._micro_offload_worthy(item, anti), want, (item, anti, want))
        m.MICRO_MIN_OFFLOAD_MIB = 0.0
        self.assertTrue(m._micro_offload_worthy({"size": 0.0}, False))


    def test_p87_proactive_grow_before_full_and_shrink_cooldown(self):
        """P87：剩余 9%（6/64MiB）即提前扩容，而非等到 <1MiB 应用已持 fd 时；扩后冷却不缩容。"""
        self._make_vol("qq", 64)
        orig_free = self.m.free_mib
        self.m._GROWN_AT.clear()
        self.m.free_mib = lambda mnt: 6.0 if mnt == self.m.mount_path("qq") else orig_free(mnt)
        try:
            r = self.m.auto_scale_volumes()
            self.assertEqual(r["events"], [{"key": "qq", "action": "grow", "from": 64, "to": 96}])
            self.m.free_mib = lambda mnt: 86.0  # used=10/96 低载，但处于扩容冷却期
            self.assertEqual(self.m.auto_scale_volumes()["events"], [])
        finally:
            self.m.free_mib = orig_free


    def test_p88_reclaim_legacy_empty_mounted_partition_volume(self):
        """P88：Partitions/ 下历史遗留空 ram 卷（非 __resize 命名）也必须回收，有数据则不动。"""
        idx = self.m.load_index()
        empty_dir = os.path.join(self.m.PART_ROOT, "legacy_shared")
        busy_dir = os.path.join(self.m.PART_ROOT, "legacy_busy")
        for p in (empty_dir, busy_dir):
            os.makedirs(p, exist_ok=True)
        with open(os.path.join(busy_dir, "keep.dat"), "wb") as f:
            f.write(b"KEEP")
        info = ("=" * 20).join([
            "image-path : ram://131072\nblockcount : 131072\n/dev/disk94\t%s\n" % empty_dir,
            "image-path : ram://131072\nblockcount : 131072\n/dev/disk95\t%s\n" % busy_dir,
        ])
        calls = []
        orig_run = self.m.RUN

        def fake_run(argv, timeout=30):
            if argv == ["/usr/bin/hdiutil", "info"]:
                return 0, info, ""
            if argv[:2] == ["/usr/bin/hdiutil", "detach"]:
                calls.append(argv[2])
                return 0, "", ""
            return orig_run(argv, timeout)

        self.m.RUN = fake_run
        try:
            r = self.m.reclaim_orphan_ram_images(idx)
            self.assertEqual(calls, ["/dev/disk94"])
            self.assertEqual(r["freed_mib"], 64)
        finally:
            self.m.RUN = orig_run


    # --- V33-3/4/5 托管 dest 续传合并逐实例回归 ---
    def _w(self, path, text, mtime):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        os.utime(path, (mtime, mtime))
        return path

    def test_v33_03_do_migrate_resume_managed_dest_preserves_newer(self):
        """V33-3：托管 dest 非空且条目与 src 匹配 → 续传成功；dest 较新保留、src 较新覆盖。"""
        v = self._make_vol("qq")
        key = "qq_caches"
        dest = os.path.join(v["mount"], key)
        src = os.path.join(self.tmp, "src", key)
        base = time.time() - 2000.0
        self._w(os.path.join(src, "dest_newer.txt"), "src_old", base + 50)
        self._w(os.path.join(src, "src_newer.txt"), "src_new", base + 200)
        self._w(os.path.join(src, "only_src.txt"), "from_src", base)
        self._w(os.path.join(dest, "dest_newer.txt"), "dest_new", base + 200)
        self._w(os.path.join(dest, "src_newer.txt"), "dest_old", base + 50)
        idx = self.m.load_index()
        idx["targets"][key] = {"src": src, "dest": dest, "vol_key": "qq"}
        t = {"key": key, "src": src, "backing": os.path.join(self.tmp, "backing", key), "app": "qq"}
        r = self.m._do_migrate(t, "qq", dest, idx)
        self.assertTrue(r["ok"], r)
        self.assertEqual(self._tree(dest), {
            "dest_newer.txt": "dest_new",
            "src_newer.txt": "src_new",
            "only_src.txt": "from_src",
        })
        self.assertTrue(os.path.islink(src))
        self.assertEqual(os.readlink(src), dest)

    def test_v33_04_do_migrate_rejects_unknown_foreign_file(self):
        """V33-4：托管 dest 含未知外来文件 → 仍返回 destination not empty。"""
        v = self._make_vol("qq")
        key = "qq_caches"
        dest = os.path.join(v["mount"], key)
        src = os.path.join(self.tmp, "src", key)
        base = time.time() - 2000.0
        self._w(os.path.join(src, "a.txt"), "from_src", base)
        self._w(os.path.join(dest, "a.txt"), "from_dest", base)
        self._w(os.path.join(dest, "foreign.txt"), "user_data", base)
        idx = self.m.load_index()
        idx["targets"][key] = {"src": src, "dest": dest, "vol_key": "qq"}
        t = {"key": key, "src": src, "backing": os.path.join(self.tmp, "backing", key), "app": "qq"}
        r = self.m._do_migrate(t, "qq", dest, idx)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "destination not empty")
        self.assertTrue(os.path.isfile(os.path.join(dest, "foreign.txt")))
        self.assertTrue(os.path.isdir(src))
        self.assertFalse(os.path.islink(src))

    def test_v33_05_move_linked_dir_resume_keeps_newer_and_relinks(self):
        """V33-5：_move_linked_dir 托管 dest 续传 → 成功、较新 dest 保留且软链改指向 dest。"""
        v = self._make_vol("qq")
        key = "qq_caches"
        dest = os.path.join(v["mount"], key)
        rp = os.path.join(self.m.SHARED_MNT, key)
        link = os.path.join(self.tmp, "src", "qq_caches_link")
        base = time.time() - 2000.0
        self._w(os.path.join(rp, "dest_newer.txt"), "src_old", base + 50)
        self._w(os.path.join(rp, "rp_newer.txt"), "rp_new", base + 200)
        self._w(os.path.join(dest, "dest_newer.txt"), "dest_new", base + 200)
        self._w(os.path.join(dest, "rp_newer.txt"), "dest_old", base + 50)
        os.makedirs(os.path.dirname(link), exist_ok=True)
        os.symlink(rp, link)
        idx = self.m.load_index()
        idx["targets"][key] = {"src": link, "dest": dest, "vol_key": "qq"}
        t = {"key": key, "src": link, "backing": os.path.join(self.tmp, "backing", key), "app": "qq"}
        r = self.m._move_linked_dir(t, "qq", dest, rp, idx)
        self.assertTrue(r["ok"], r)
        self.assertTrue(os.path.islink(link))
        self.assertEqual(os.readlink(link), dest)
        self.assertEqual(self._tree(dest), {
            "dest_newer.txt": "dest_new",
            "rp_newer.txt": "rp_new",
        })
        self.assertEqual(os.listdir(rp), [])

    # --- V36 第 2 轮安全续传逐实例回归 ---
    def test_v36_01_type_mismatch_file_vs_dir_refuses_and_keeps_both(self):
        """V36-1：file vs dir 类型不匹配 → _resumable_dest 拒绝续传，任一侧均不被删除。"""
        v = self._make_vol("qq")
        key = "qq_caches"
        dest = os.path.join(v["mount"], key)
        src = os.path.join(self.tmp, "src", key)
        base = time.time() - 2000.0
        self._w(os.path.join(src, "entry"), "src-file", base)
        self._w(os.path.join(dest, "entry", "inner.txt"), "dest-dir-file", base)
        idx = self.m.load_index()
        idx["targets"][key] = {"src": src, "dest": dest, "vol_key": "qq"}
        self.assertFalse(self.m._resumable_dest(dest, key, src, idx))
        self.m._merge_move_preserve_newer(os.path.join(src, "entry"), os.path.join(dest, "entry"))
        self.assertTrue(os.path.isfile(os.path.join(src, "entry")))
        self.assertTrue(os.path.isdir(os.path.join(dest, "entry")))
        t = {"key": key, "src": src, "backing": os.path.join(self.tmp, "backing", key), "app": "qq"}
        r = self.m._do_migrate(t, "qq", dest, idx)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "destination not empty")
        self.assertEqual(self._tree(src), {"entry": "src-file"})
        self.assertEqual(self._tree(dest), {"entry/inner.txt": "dest-dir-file"})

    def test_v36_02_type_mismatch_dir_vs_symlink_refuses_and_keeps_both(self):
        """V36-2：dir vs symlink 类型不匹配 → _resumable_dest 拒绝续传，任一侧均不被删除。"""
        v = self._make_vol("qq")
        key = "qq_caches"
        dest = os.path.join(v["mount"], key)
        src = os.path.join(self.tmp, "src", key)
        outside = os.path.join(self.tmp, "outside_link_target")
        base = time.time() - 2000.0
        self._w(os.path.join(src, "entry", "inner.txt"), "src-dir-file", base)
        self._w(os.path.join(outside, "inside.txt"), "outside-file", base)
        os.makedirs(dest, exist_ok=True)
        os.symlink(outside, os.path.join(dest, "entry"))
        idx = self.m.load_index()
        idx["targets"][key] = {"src": src, "dest": dest, "vol_key": "qq"}
        self.assertFalse(self.m._resumable_dest(dest, key, src, idx))
        self.m._merge_move_preserve_newer(os.path.join(src, "entry"), os.path.join(dest, "entry"))
        self.assertTrue(os.path.isdir(os.path.join(src, "entry")))
        self.assertTrue(os.path.islink(os.path.join(dest, "entry")))
        t = {"key": key, "src": src, "backing": os.path.join(self.tmp, "backing", key), "app": "qq"}
        r = self.m._do_migrate(t, "qq", dest, idx)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "destination not empty")
        self.assertEqual(self._tree(src), {"entry/inner.txt": "src-dir-file"})
        self.assertTrue(os.path.isfile(os.path.join(outside, "inside.txt")))

    def test_v36_03_unregistered_interrupted_first_migration_resumes(self):
        """V36-3：未登记但位于 part_root() 下的中断首次迁移 dest（src 子集、无外来内容）→ 可续传。"""
        v = self._make_vol("qq")
        key = "qq_caches"
        dest = os.path.join(v["mount"], key)
        src = os.path.join(self.tmp, "src", key)
        base = time.time() - 2000.0
        self._w(os.path.join(src, "a.txt"), "src-a", base + 200)
        self._w(os.path.join(src, "b.txt"), "src-b", base)
        self._w(os.path.join(src, "sub", "c.txt"), "src-c", base)
        self._w(os.path.join(dest, "a.txt"), "dest-a", base + 50)
        idx = self.m.load_index()
        self.assertNotIn(key, idx["targets"])
        self.assertTrue(self.m._resumable_dest(dest, key, src, idx))
        t = {"key": key, "src": src, "backing": os.path.join(self.tmp, "backing", key), "app": "qq"}
        r = self.m._do_migrate(t, "qq", dest, idx)
        self.assertTrue(r["ok"], r)
        self.assertEqual(self._tree(dest), {
            "a.txt": "src-a", "b.txt": "src-b", "sub/c.txt": "src-c",
        })
        self.assertTrue(os.path.islink(src))
        self.assertEqual(os.readlink(src), dest)

    def test_v36_04_same_second_same_size_conflict_keeps_src_copy(self):
        """V36-4：同秒同大小冲突 → src 保留为 *.conflict，不静默丢弃。"""
        base = time.time() - 2000.0
        src = os.path.join(self.tmp, "conflict_src")
        dest = os.path.join(self.tmp, "conflict_dest")
        sf = self._w(os.path.join(src, "c.txt"), "AAAA", base)
        df = self._w(os.path.join(dest, "c.txt"), "BBBB", base)
        self.m._merge_move_preserve_newer(sf, df)
        self.assertTrue(os.path.isfile(df))
        with open(df, encoding="utf-8") as f:
            self.assertEqual(f.read(), "BBBB")
        conflict = sf + ".conflict"
        self.assertTrue(os.path.isfile(conflict))
        with open(conflict, encoding="utf-8") as f:
            self.assertEqual(f.read(), "AAAA")
        self.assertFalse(os.path.lexists(sf))

    def test_v39_01_conflict_copy_moved_to_dest_and_migrate_succeeds(self):
        """V39-1：同秒同大小冲突 → 冲突副本移入 dest/.conflicts，src 可清空并成功改链（N1 闭环）。"""
        v = self._make_vol("qq")
        key = "qq_conflict_migrate"
        dest = os.path.join(v["mount"], key)
        src = os.path.join(self.tmp, "src", key)
        base = time.time() - 2000.0
        # dest 预置同名同秒同大小但内容不同的文件，src 预置另一内容
        self._w(os.path.join(dest, "c.txt"), "BBBB", base)
        self._w(os.path.join(src, "c.txt"), "AAAA", base)
        idx = self.m.load_index()
        t = {"key": key, "src": src, "backing": os.path.join(self.tmp, "backing", key), "app": "qq"}
        r = self.m._do_migrate(t, "qq", dest, idx)
        self.assertTrue(r["ok"], r)
        self.assertTrue(os.path.islink(src))
        self.assertEqual(os.readlink(src), dest)
        # 冲突副本保留，不丢数据
        conflicts = os.path.join(dest, ".conflicts")
        self.assertTrue(os.path.isdir(conflicts))
        found = []
        for dp, dn, fn in os.walk(conflicts):
            for f in fn:
                with open(os.path.join(dp, f), encoding="utf-8") as fh:
                    found.append(fh.read())
        self.assertIn("AAAA", found)
        with open(os.path.join(dest, "c.txt"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "BBBB")

    def test_v39_02_unknown_leftover_still_refuses_relink(self):
        """V39-2：_relink 遇非空普通源目录仍抛 OSError，不静默改链（保护边界不退化）。"""
        src = os.path.join(self.tmp, "relink_src")
        dest = os.path.join(self.tmp, "relink_dest")
        os.makedirs(src, exist_ok=True)
        os.makedirs(dest, exist_ok=True)
        self._w(os.path.join(src, "unknown.bin"), "KEEP", time.time())
        with self.assertRaises(OSError):
            self.m._relink(src, dest)
        self.assertTrue(os.path.isdir(src))
        self.assertFalse(os.path.islink(src))
        self.assertIn("KEEP", open(os.path.join(src, "unknown.bin"), encoding="utf-8").read())

    def test_v36_05_symlink_target_mismatch_refuses_overwrite(self):
        """V36-5：symlink 目标不同 → _resumable_dest 拒绝续传，双方软链不被覆盖。"""
        v = self._make_vol("qq")
        key = "qq_caches"
        dest = os.path.join(v["mount"], key)
        src = os.path.join(self.tmp, "src", key)
        target_a = os.path.join(self.tmp, "target_a")
        target_b = os.path.join(self.tmp, "target_b")
        os.makedirs(target_a)
        os.makedirs(target_b)
        os.makedirs(src, exist_ok=True)
        os.makedirs(dest, exist_ok=True)
        os.symlink(target_a, os.path.join(src, "inner"))
        os.symlink(target_b, os.path.join(dest, "inner"))
        idx = self.m.load_index()
        idx["targets"][key] = {"src": src, "dest": dest, "vol_key": "qq"}
        self.assertFalse(self.m._resumable_dest(dest, key, src, idx))
        t = {"key": key, "src": src, "backing": os.path.join(self.tmp, "backing", key), "app": "qq"}
        r = self.m._do_migrate(t, "qq", dest, idx)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "destination not empty")
        self.assertEqual(os.readlink(os.path.join(src, "inner")), target_a)
        self.assertEqual(os.readlink(os.path.join(dest, "inner")), target_b)


    def test_s5_01_hot_io_volume_not_released_by_pool_rebalance(self):
        """S5-01：hot_io 专用高频写卷不参与池化合并/释放。"""
        hotio = os.path.join(self.tmp, "hot_io")
        other = os.path.join(self.tmp, "other")
        os.makedirs(hotio); os.makedirs(other)
        idx = self.m.load_index()
        idx["volumes"] = {
            "hot_io": {"mount": hotio, "size_mib": 256, "status": "active",
                       "auto_rebuild_at": 0.0},
            "other": {"mount": other, "size_mib": 64, "status": "active",
                      "auto_rebuild_at": 0.0},
        }
        idx["targets"] = {}
        with mock.patch.object(self.m, "is_mounted", return_value=True), \
             mock.patch.object(self.m, "free_mib", return_value=200.0), \
             mock.patch.object(self.m, "detach_volume", return_value={"ok": True}):
            self.m.pool_rebalance(idx=idx, swap_mib=0.0)
        self.assertIn("hot_io", idx["volumes"])
        self.assertEqual(idx["volumes"]["hot_io"]["status"], "active")

    def test_s5_02_hot_io_volume_cannot_be_detached(self):
        """S5-02：hot_io 专用卷拒绝任何自动卸载（含 force）。"""
        hotio = os.path.join(self.tmp, "hot_io")
        os.makedirs(hotio, exist_ok=True)
        idx = self.m.load_index()
        idx["volumes"]["hot_io"] = {"mount": hotio, "size_mib": 256, "status": "active",
                                    "dev": "/dev/disk9"}
        for force in (False, True):
            r = self.m.detach_volume("hot_io", idx, force=force)
            self.assertFalse(r["ok"])
            self.assertEqual(idx["volumes"]["hot_io"]["status"], "active")

    def test_s6_01_oversize_read_heavy_cache_stays_on_disk_backing(self):
        """S6-01：超过缓存容量上限的大体积只读缓存（如依赖包 registry）不迁入内存盘，避免 ENOSPC 振荡。"""
        t = self._backing_target("dev_cargo_registry", "X")
        big = os.path.join(t["backing"], "big.bin")
        with open(big, "wb") as f:
            f.truncate(300 * 1048576)  # 稀疏文件：实际体积超过 max_mib=1 的容量上限 257MiB
        t["max_mib"] = 1
        r = self.m.switch_app_volume("QQ", [t])
        self.assertTrue(r["ok"], r)
        self.assertIn("dev_cargo_registry", r["skipped"])
        self.assertNotIn("dev_cargo_registry", r["switched"])
        self.assertEqual(os.readlink(t["src"]), t["backing"])
        self.assertTrue(os.path.isfile(big))

    def _learn_state(self, learned):
        path = os.path.join(self.tmp, "ram_coordinator.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"learned": learned}, f)
        return mock.patch.object(self.m, "_coord_state_path", return_value=path)

    def test_n01_learned_initial_mib_threshold_formula_ceiling(self):
        """N01：学习初始容量——无文件/坏 JSON/样本不足不采信；公式、峰值截断、ceiling 逐例校验。"""
        m = self.m
        with mock.patch.object(m, "_coord_state_path", return_value=os.path.join(self.tmp, "none.json")):
            self.assertEqual(m.learned_initial_mib("demo"), 0)
        bad = os.path.join(self.tmp, "bad.json")
        with open(bad, "w", encoding="utf-8") as f:
            f.write("{bad")
        with mock.patch.object(m, "_coord_state_path", return_value=bad):
            self.assertEqual(m.learned_initial_mib("demo"), 0)
        with self._learn_state({
            "part:demo": {"samples": 5, "p90": 10, "peak": 12},
            "part:formula": {"samples": 6, "p90": 10, "peak": 12},
            "part:burst": {"samples": 10, "p90": 5, "peak": 1000},
            "part:big": {"samples": 24, "p90": 100, "peak": 105},
            "part:zero": {"samples": 10, "p90": 0, "peak": 0},
            "part:bad": {"samples": "x", "p90": "y", "peak": None},
            "part:small": {"samples": 3, "p90": 10, "peak": 12},
            "part:hot_io": {"samples": 10, "p90": 1.55, "peak": 1.55},
        }) as _:
            self.assertEqual(m.learned_initial_mib("demo"), 0, "样本 <6 不采信")
            # p90×1.35=13.5 vs peak×1.15=13.8 → ceil 14 → 档位 1 → 14
            self.assertEqual(m.learned_initial_mib("formula"), 14)
            self.assertEqual(m.learned_initial_mib("part:formula"), 14)
            # 峰值被截断到 p90×1.5+8=15.5 → 17.825 → ceil 18 → 档位 2 → 18（远小于 1150）
            self.assertEqual(m.learned_initial_mib("burst"), 18)
            # p90=100 → 135 → 档位 4 → 136；ceiling=64 封顶 64
            self.assertEqual(m.learned_initial_mib("big"), 136)
            self.assertEqual(m.learned_initial_mib("big", ceiling_mib=64), 64)
            self.assertEqual(m.learned_initial_mib("hot_io"), 8, "hot_io 保底 8MiB 工作集")
            self.assertEqual(m.learned_initial_mib("zero"), 0)
            self.assertEqual(m.learned_initial_mib("bad"), 0)
            # 显式 min_samples 可放宽阈值
            self.assertEqual(m.learned_initial_mib("small", min_samples=2), 14)
            self.assertEqual(m.learned_initial_mib(""), 0)

    def test_n02_ensure_app_volume_uses_learned_when_no_need(self):
        """N02：无待迁移需求创建应用卷时，初始容量取紧凑默认与多次学习值较大者（60MiB）。"""
        idx = self.m.load_index()
        with self._learn_state({"part:demo": {"samples": 10, "p90": 44, "peak": 46}}):
            rec, err = self.m._ensure_app_volume("Demo", {"vol_key": "demo", "size_mib": 64}, idx, need_mib=0)
        self.assertIsNone(err)
        self.assertIsNotNone(rec)
        self.assertEqual(rec["size_mib"], 60)
        self.assertEqual(self.m.load_index()["volumes"]["demo"]["size_mib"], 60)

    def test_n03_ensure_app_volume_need_vs_learned_and_gate(self):
        """N03：有待迁移需求时取 max(需求定容, 学习值)；学习值更小不缩小需求；内存门控仍拦截。"""
        idx = self.m.load_index()
        with self._learn_state({"part:needme": {"samples": 10, "p90": 30, "peak": 33}}):
            rec, err = self.m._ensure_app_volume("Need", {"vol_key": "needme", "size_mib": 64},
                                                 idx, need_mib=10)
        self.assertIsNone(err)
        self.assertEqual(rec["size_mib"], 42, "学习值 30*1.35=40.5→ceil41→档位2→42 > 需求定容12")
        idx = self.m.load_index()
        with self._learn_state({"part:needbig": {"samples": 10, "p90": 5, "peak": 6}}):
            rec2, err2 = self.m._ensure_app_volume("NeedBig", {"vol_key": "needbig", "size_mib": 64},
                                                   idx, need_mib=40)
        self.assertIsNone(err2)
        self.assertEqual(rec2["size_mib"], 42, "需求 40+2=42 > 学习值(5*1.35=6.75→8)")
        # 门控拦截：即使有学习值也不得创建
        os.environ["WB_RAM_MEM_SWAPOUT_PPS"] = "500"
        try:
            idx = self.m.load_index()
            with self._learn_state({"part:gated": {"samples": 10, "p90": 50, "peak": 60}}):
                rec3, err3 = self.m._ensure_app_volume("Gated", {"vol_key": "gated", "size_mib": 64},
                                                       idx, need_mib=0)
            self.assertIsNone(rec3)
            self.assertIn("memory pressure", err3 or "")
            self.assertNotIn("gated", self.m.load_index()["volumes"])
        finally:
            os.environ["WB_RAM_MEM_SWAPOUT_PPS"] = "0"

    def test_n04_heal_missing_volumes_uses_learned_for_normal_keeps_micro(self):
        """N04：重启重建 active 未挂载卷——普通卷按学习值定容，micro 微块保持原块大小。"""
        v_saf = self._make_vol("safari", 64)
        v_mb = self._make_vol("mb01", 8)
        idx = self.m.load_index()
        idx["volumes"]["mb01"]["kind"] = "micro"
        self.m.save_index(idx)
        self.mounts.pop(v_saf["dev"], None)
        self.mounts.pop(v_mb["dev"], None)
        with self._learn_state({
            "part:safari": {"samples": 10, "p90": 20, "peak": 22},
            "part:mb01": {"samples": 10, "p90": 500, "peak": 600},
        }):
            h = self.m.heal_missing_volumes()
        self.assertTrue(h["ok"], h)
        self.assertEqual(sorted(h["healed"]), ["mb01", "safari"])
        idx2 = self.m.load_index()
        self.assertEqual(idx2["volumes"]["safari"]["size_mib"], 28, "20*1.35=27→档位2→28")
        self.assertEqual(idx2["volumes"]["mb01"]["size_mib"], 8, "微块保持固定块大小")

    def test_n05_reconcile_fallback_create_uses_learned(self):
        """N05：donor 吃紧回退自建 OWNER 卷时，容量取紧凑需求与学习值较大者。"""
        self._make_vol("dev", 64)
        donor_mnt = self.m.mount_path("dev")
        idx = self.m.load_index()
        src = os.path.join(self.tmp, "link_q")
        dest = os.path.join(donor_mnt, "t1")
        os.makedirs(dest, exist_ok=True)
        os.symlink(dest, src)
        idx["targets"]["t1"] = {"src": src, "dest": dest, "vol_key": "dev",
                                "owner_key": "qq", "app_key": "QQ",
                                "borrowed_from": "dev", "size_mib": 10}
        self.m.save_index(idx)
        with self._learn_state({"part:qq": {"samples": 10, "p90": 100, "peak": 110}}), \
             mock.patch.object(self.m, "free_mib", return_value=2.0):
            self.m.reconcile()
        rec = self.m.load_index()["volumes"].get("qq")
        self.assertIsNotNone(rec, "应回退创建 owner 自有卷")
        self.assertEqual(rec["size_mib"], 136, "紧凑需求 58→64，学习值 135→136 取大")


class TestNoIndexMarker(unittest.TestCase):
    def test_p01_mark_no_index_file_created_and_best_effort(self):
        tmp = tempfile.mkdtemp(prefix="wb_noidx_")
        try:
            m = load_mod()
            m._mark_no_index(tmp)
            self.assertTrue(os.path.isfile(os.path.join(tmp, ".metadata_never_index")))
            self.assertEqual(os.path.getsize(os.path.join(tmp, ".metadata_never_index")), 0)
            # 重复调用幂等；目录不存在不抛异常
            m._mark_no_index(tmp)
            m._mark_no_index(os.path.join(tmp, "no_such_dir"))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

class OnlineGrowAndPoolCleanupTests(unittest.TestCase):
    """在线 slice 扩容 / 陈旧池清理 / 陈旧索引句柄回收（逐实例）。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wb-pool-")
        self.m = load_mod()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_pool_cleanup_prunes_stale_skeleton_keeps_real_files(self):
        vol = os.path.join(self.tmp, "mb01")
        os.makedirs(os.path.join(vol, "_pool", "unit", "_store", "Cache.db"))
        real = os.path.join(vol, "_pool", "unit", "_store", "real")
        os.makedirs(real)
        with open(os.path.join(real, "f.bin"), "wb") as f:
            f.write(b"data")
        idx = {"volumes": {"mb01": {"status": "active", "mount": vol, "size_mib": 34}},
               "targets": {
                   "stale": {"vol_key": "mb01", "src": os.path.join(self.tmp, "no_src"),
                             "dest": os.path.join(vol, "_pool", "unit", "_store", "Cache.db")},
                   "keep": {"vol_key": "mb01", "src": os.path.join(self.tmp, "src2"),
                            "dest": os.path.join(real, "f.bin")},
                   "pooled": {"vol_key": "mb01", "pool": True, "src": "x",
                              "dest": os.path.join(vol, "_pool", "unit")}}}
        removed = self.m.prune_stale_pool_targets(idx)
        self.assertEqual(removed, 1)
        self.assertNotIn("stale", idx["targets"])
        self.assertIn("keep", idx["targets"])
        self.assertIn("pooled", idx["targets"])
        self.assertFalse(os.path.exists(os.path.join(vol, "_pool", "unit", "_store", "Cache.db")))
        self.assertTrue(os.path.isfile(os.path.join(real, "f.bin")),
                        "有真实文件的 _pool 目录不得删除")

    def test_is_own_slice_cases(self):
        self.assertTrue(self.m._is_own_slice("system", "s_system_0"))
        self.assertFalse(self.m._is_own_slice("system", "s_other_0"))
        self.assertFalse(self.m._is_own_slice("system", "system"))
        self.assertFalse(self.m._is_own_slice("system", "s_system_x"))

    def test_switch_app_volume_overflow_goes_to_new_slice_without_resize(self):
        base = os.path.join(self.tmp, "system")
        slice_m = os.path.join(self.tmp, "s_system_0")
        os.makedirs(base)
        os.makedirs(slice_m)
        src = os.path.join(self.tmp, "src_t1")
        os.makedirs(src)
        with open(os.path.join(src, "a.bin"), "wb") as f:
            f.write(b"x" * 4096)
        idx = {"volumes": {"system": {"status": "active", "mount": base, "size_mib": 96},
                           "s_system_0": {"status": "active", "mount": slice_m, "size_mib": 64}},
               "targets": {}}
        m = self.m
        calls = []
        def fake_migrate(t, vol_key, idx=None, src_override=None):
            calls.append((t["key"], vol_key))
            idx["targets"][t["key"]] = {"key": t["key"], "vol_key": vol_key,
                                        "src": t["src"], "dest": os.path.join(slice_m, t["key"]),
                                        "size_mib": 4.0}
            return {"ok": True, "size_mib": 4.0}
        with mock.patch.object(m, "is_mounted", return_value=True), \
             mock.patch.object(m, "free_mib", side_effect=lambda p: 0.5 if os.path.realpath(p) == os.path.realpath(base) else 60.0), \
             mock.patch.object(m, "_tree_mib", return_value=4.0), \
             mock.patch.object(m, "policies", return_value={"System": {"vol_key": "system", "size_mib": 16}}), \
             mock.patch.object(m, "_online_slice_grow", return_value=["s_system_0"]) as og, \
             mock.patch.object(m, "plan_creation_placement", side_effect=lambda idx, own, sizes, **kw: {k: own for k in sizes}), \
             mock.patch.object(m, "migrate_target", side_effect=fake_migrate), \
             mock.patch.object(m, "_ensure_app_volume", side_effect=AssertionError("不得走 resize_volume 整卷扩容")), \
             mock.patch.object(m, "save_index"), mock.patch.object(m, "sync_finder_root"):
            r = m.switch_app_volume("System", [{"key": "t1", "src": src, "app": "System"}], idx=idx)
        self.assertTrue(r.get("ok"), r)
        self.assertEqual(r.get("switched"), ["t1"])
        self.assertEqual(calls, [("t1", "s_system_0")])
        self.assertEqual(idx["targets"]["t1"]["vol_key"], "s_system_0")
        self.assertTrue(og.called)
        self.assertEqual(r["results"][0]["vol_key"], "s_system_0")

    def test_reap_stale_indexer_handles_kills_only_whitelisted(self):
        m = self.m
        fake_lf = mock.Mock()
        fake_lf.stale_indexer_pids.return_value = [(101, "CoreSpotlight"), (202, "Safari"), (303, "mds")]
        killed = []
        idx = {"volumes": {"system": {"status": "active", "mount": self.tmp}}, "targets": {}}
        with mock.patch.object(m, "_lsof_mod", return_value=fake_lf), \
             mock.patch.object(m, "is_mounted", return_value=True), \
             mock.patch.object(m.os, "kill", side_effect=lambda pid, sig: killed.append((pid, sig))):
            out = m.reap_stale_indexer_handles(idx)
        self.assertEqual(sorted(p for p, _ in killed), [101, 303])
        self.assertEqual(len(out), 2)
        self.assertNotIn(202, [p for p, _ in killed])


    def test_create_volume_adopts_orphan_mounted_volume(self):
        """孤儿挂载（卷已挂但索引缺失/被并发覆盖）→ create_volume 识别设备并接管登记，不重复创建不报错。"""
        m = self.m
        m.PART_ROOT = os.path.join(self.tmp, "Partitions")
        m.RAM_HOME = self.tmp
        idx = {"volumes": {}, "targets": {}}
        mnt = m.mount_path("s_system_9")
        os.makedirs(mnt, exist_ok=True)
        class St:
            f_blocks = 16384
            f_frsize = 512
        with mock.patch.object(m, "is_mounted", return_value=True), \
             mock.patch.object(m, "_dev_of_mount", return_value="/dev/disk99"), \
             mock.patch.object(m.os, "statvfs", return_value=St()), \
             mock.patch.object(m, "save_index") as sv, \
             mock.patch.object(m, "sync_finder_root"):
            r = m.create_volume("s_system_9", 8, idx)
        self.assertTrue(r.get("ok"), r)
        self.assertTrue(r.get("adopted"))
        rec = idx["volumes"]["s_system_9"]
        self.assertEqual(rec["dev"], "/dev/disk99")
        self.assertEqual(rec["size_mib"], 8)
        self.assertEqual(rec["status"], "active")
        self.assertTrue(sv.called)
        # 已有 active 记录且同挂载点：幂等返回已有卷
        idx2 = {"volumes": {"x": {"status": "active", "mount": m.mount_path("x"),
                                  "dev": "/dev/d1", "size_mib": 8}}, "targets": {}}
        with mock.patch.object(m, "is_mounted", return_value=True), \
             mock.patch.object(m, "_dev_of_mount", side_effect=AssertionError("不应再识别设备")):
            r2 = m.create_volume("x", 8, idx2)
        self.assertTrue(r2.get("ok"))
        self.assertTrue(r2.get("already"))

    def test_move_linked_dir_accepts_target_without_key_field(self):
        """历史/借用 target 没有 key 字段时 _move_linked_dir 不得 KeyError（用 name/dest 回退）。"""
        m = self.m
        m.RAM_HOME = self.tmp
        src_real = os.path.join(self.tmp, "src_real")
        os.makedirs(src_real, exist_ok=True)
        with open(os.path.join(src_real, "f.bin"), "wb") as f:
            f.write(b"x" * 256)
        link = os.path.join(self.tmp, "link_qq")
        os.symlink(src_real, link)
        dest = os.path.join(self.tmp, "s_slice", "qq_caches")
        t = {"name": "qq_caches", "src": link, "dest": src_real, "vol_key": "mb01",
             "app_key": "mb01", "borrowed_from": None}
        idx = {"volumes": {}, "targets": {"qq_caches": dict(t)}}
        with mock.patch.dict(os.environ, {"WB_RAM_PARTITIONS_FAKE": "1"}), \
             mock.patch.object(m, "save_index"), mock.patch.object(m, "sync_finder_root"):
            r = m._move_linked_dir(dict(t), "s_mb01_0", dest, src_real, idx)
        self.assertTrue(r.get("ok"), r)
        self.assertTrue(os.path.islink(link))
        self.assertTrue(os.path.isfile(os.path.join(dest, "f.bin")))
        self.assertEqual(idx["targets"]["qq_caches"]["vol_key"], "s_mb01_0")
        self.assertEqual(idx["targets"]["qq_caches"]["dest"], dest)


if __name__ == "__main__":
    unittest.main(verbosity=2)
