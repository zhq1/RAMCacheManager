#!/usr/bin/env python3
"""动态扩缩容稳定性与微块引用保护回归（隔离临时目录，不触碰真实状态）。"""
import importlib.util
import json
import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENGINE = os.path.join(ROOT, "Engine")


def load_mod(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ENGINE, filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class StabilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wb-stability-")
        self.old_env = {k: os.environ.get(k) for k in (
            "WB_RAM_PARTITION_INDEX", "WB_RAM_PARTITION_ROOT", "WB_RAM_FINDER_ROOT",
            "WB_RAM_HOME", "WB_SOCIAL_HOME", "WB_SOCIAL_STATE", "WB_SOCIAL_LOG")}
        os.environ["WB_RAM_PARTITION_INDEX"] = os.path.join(self.tmp, "partition_index.json")
        os.environ["WB_RAM_PARTITION_ROOT"] = os.path.join(self.tmp, "Partitions")
        os.environ["WB_RAM_FINDER_ROOT"] = os.path.join(self.tmp, "finder")
        os.environ["WB_RAM_HOME"] = os.path.join(self.tmp, "home")
        os.makedirs(os.environ["WB_RAM_PARTITION_ROOT"], exist_ok=True)
        self.pm = load_mod("wb_stab_pm", ".ram_partitions.py")
        self.pm.sync_finder_root = lambda *a, **k: {"ok": True}

    def tearDown(self):
        for k, v in self.old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---------------- 微块引用保护 ----------------

    def test_m1_block_referenced_detects_non_pool_target(self):
        m = self.pm
        root = os.path.join(self.tmp, "Partitions", "mb02")
        os.makedirs(root, exist_ok=True)
        idx = {"volumes": {"mb02": {"mount": root, "status": "active", "kind": "micro"}},
               "targets": {
                   "legacy_file.png": {
                       "vol_key": "mb02",
                       "src": os.path.join(root, "_pool", "x", "_view", "f.png"),
                       "dest": os.path.join(root, "_pool", "x", "_store", "f.png"),
                   }
               }}
        self.assertTrue(m._block_referenced(idx, "mb02"))
        self.assertFalse(m._block_referenced(idx, "mb03"))

    def test_m2_micro_balance_never_releases_referenced_block(self):
        m = self.pm
        mb = os.path.join(self.tmp, "Partitions", "mb03")
        other = os.path.join(self.tmp, "Partitions", "mb04")
        os.makedirs(mb, exist_ok=True)
        os.makedirs(other, exist_ok=True)
        idx = {"volumes": {
            "mb03": {"mount": mb, "status": "active", "kind": "micro", "size_mib": 8},
            "mb04": {"mount": other, "status": "active", "kind": "micro", "size_mib": 8}},
            "targets": {"legacy": {"vol_key": "mb03", "dest": os.path.join(mb, "_pool", "legacy")}}}
        detached = []
        m._micro_blocks = lambda i: {k: v for k, v in i["volumes"].items()
                                     if v.get("status") == "active"}
        m.is_mounted = lambda p: True
        m.free_mib = lambda p: 8.0  # 低水位
        m._pool_items_on_block = lambda i, k: []
        m._swap_pressure = lambda: (0.0, False)
        m._gc_orphan_pool_shards = lambda i: []
        def fake_detach(key, i, force=False):
            detached.append(key)
            rec = i["volumes"].get(key)
            if rec:
                rec["status"] = "released"
            return {"ok": True}
        m.detach_volume = fake_detach
        res = m.micro_balance(idx, idle_sec=0)
        released_keys = [r["key"] for r in res["released"]]
        self.assertNotIn("mb03", released_keys, "仍被目标引用的微块禁止释放")
        self.assertNotIn("mb03", detached)
        # 无引用的 mb04 允许释放（不因保护逻辑全面停摆）
        self.assertIn("mb04", detached)

    def test_m3_low_water_all_or_nothing_skips_partial_move(self):
        m = self.pm
        mb = os.path.join(self.tmp, "Partitions", "mb05")
        other = os.path.join(self.tmp, "Partitions", "mb06")
        os.makedirs(mb, exist_ok=True)
        os.makedirs(other, exist_ok=True)
        idx = {"volumes": {
            "mb05": {"mount": mb, "status": "active", "kind": "micro", "size_mib": 8},
            "mb06": {"mount": other, "status": "active", "kind": "micro", "size_mib": 8}},
            "targets": {}}
        items = [
            {"type": "shard", "tkey": "t", "rel": "small", "link": "", "real": "", "vol_key": "mb05",
             "shard_idx": 0, "size": 0.2, "age": 3600, "moved_at": 0.0},
            {"type": "shard", "tkey": "t", "rel": "big", "link": "", "real": "", "vol_key": "mb05",
             "shard_idx": 1, "size": 1.5, "age": 3600, "moved_at": 0.0},
        ]
        m._micro_blocks = lambda i: dict(i["volumes"])
        m.is_mounted = lambda p: True
        m.free_mib = lambda p: 6.0  # used=2 -> 低水位
        m._pool_items_on_block = lambda i, k: list(items) if k == "mb05" else []
        m._swap_pressure = lambda: (0.0, False)
        m._gc_orphan_pool_shards = lambda i: []
        moved = []
        m._move_pool_item = lambda i, it, dk, cfg: moved.append(it["rel"]) or True
        m.detach_volume = lambda *a, **k: {"ok": False}
        m.micro_balance(idx, idle_sec=0)
        self.assertEqual(moved, [], "存在不可迁小单元时禁止部分搬迁制造抖动")

    # ---------------- 悬空目标修复 ----------------

    def test_r1_repair_pool_view_and_dangling_plain_target(self):
        m = self.pm
        sys_mnt = os.path.join(self.tmp, "Partitions", "system")
        os.makedirs(sys_mnt, exist_ok=True)
        idx = {"volumes": {
            "system": {"mount": sys_mnt, "status": "active", "size_mib": 32},
            "mb02": {"mount": os.path.join(self.tmp, "Partitions", "mb02"),
                     "status": "released", "kind": "micro", "size_mib": 8}},
            "targets": {
                "pooled": {
                    "src": os.path.join(self.tmp, "app", "pooled"),
                    "dest": os.path.join(self.tmp, "Partitions", "mb02", "_pool", "pooled", "_view"),
                    "vol_key": "mb02", "pool": True,
                    "pool_shards": [
                        {"rel": "Resources", "dest": os.path.join(self.tmp, "Partitions", "mb02",
                                                                  "_store", "Resources"),
                         "vol_key": "mb02", "is_dir": True},
                        {"rel": "a.bin", "dest": os.path.join(self.tmp, "Partitions", "mb02",
                                                              "_store", "a.bin"),
                         "vol_key": "mb02", "is_dir": False}]},
                "plain": {
                    "src": os.path.join(self.tmp, "app", "plain"),
                    "dest": os.path.join(self.tmp, "Partitions", "mb02", "plain"),
                    "vol_key": "mb02"},
                "stale": {
                    "src": os.path.join(self.tmp, "Partitions", "mb02", "_pool", "x", "_view", "f"),
                    "dest": os.path.join(self.tmp, "Partitions", "mb02", "_store", "f"),
                    "vol_key": "mb02"},
            }}
        os.makedirs(os.path.join(self.tmp, "app"), exist_ok=True)
        os.symlink(idx["targets"]["plain"]["dest"], idx["targets"]["plain"]["src"])
        os.symlink(idx["targets"]["pooled"]["dest"], idx["targets"]["pooled"]["src"])
        m.is_mounted = lambda p: os.path.realpath(p) == os.path.realpath(sys_mnt)
        res = m.repair_dangling_targets(idx)
        self.assertIn("pooled", res["repaired"])
        # 池化可见目录重建在活跃卷，丢失分片补空条目且池引用被清除
        pv = idx["targets"]["pooled"]
        self.assertTrue(os.path.isdir(pv["dest"]))
        self.assertTrue(os.path.realpath(pv["dest"]).startswith(os.path.realpath(sys_mnt)))
        self.assertTrue(os.path.isdir(os.path.join(pv["dest"], "Resources")))
        self.assertTrue(os.path.isfile(os.path.join(pv["dest"], "a.bin")))
        self.assertEqual(pv["pool_shards"], [])
        self.assertEqual(os.path.realpath(idx["targets"]["pooled"]["src"]),
                         os.path.realpath(pv["dest"]))
        # 普通悬空目标恢复为真实空目录
        pl = idx["targets"]["plain"]
        self.assertTrue(os.path.isdir(pl["src"]))
        self.assertFalse(os.path.islink(pl["src"]))
        self.assertEqual(pl["vol_key"], "")
        # 内部陈旧索引被清理
        self.assertNotIn("stale", idx["targets"])
        self.assertEqual(res["removed"], ["stale"])

    # ---------------- 社交卷防抖门控 ----------------

    def _social(self):
        env = {"WB_SOCIAL_SHRINK_MIN_IDLE_SEC": "1800",
               "WB_SOCIAL_RESIZE_MIN_DELTA_MIB": "8",
               "WB_SOCIAL_RESIZE_MIN_RATIO": "1.25",
               "WB_SOCIAL_RESIZE_MAX_LOAD": "4",
               "WB_SOCIAL_RESIZE_GLOBAL_COOLDOWN": "300",
               "WB_SOCIAL_RESIZE_SETTLE": "0"}
        old = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        try:
            mod = load_mod("wb_stab_social_%d" % int(time.time() * 1e6), ".ram_social.py")
            mod.SOCIAL_RESIZE_MAX_LOAD = 999999
            return mod
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_s1_running_high_util_never_shrinks(self):
        """S1：运行中高利用卷不得缩容换卷（低利用才允许在线缩容释放内存）。"""
        m = self._social()
        root = {"key": "wechat-test", "mount": os.path.join(self.tmp, "smnt"),
                "data_root": self.tmp, "mib": 192, "kind": "wechat"}
        os.makedirs(root["mount"], exist_ok=True)
        m.roots = lambda *a, **k: [root]
        m.mounted = lambda p: True
        m.mounted_stats = lambda p: (192, 100)
        m.learned_quota = lambda r: (0, "keep")
        m.identity_running = lambda r: True
        m.live_open_refs = lambda p: (0, set())
        called = []
        m.live_resize_root = lambda r, w: called.append(w) or (True, "resized")
        m.unmount_root = lambda r: called.append("umount") or True
        with mock.patch.object(m, "active_floor_mib", lambda r: 48):
            res = m.rebalance(apply=True, allow_running=True)
        item = res[0]
        self.assertFalse(item["applied"])
        self.assertIn("running shrink", item.get("error", ""))
        self.assertEqual(called, [], "运行中高利用卷不得缩容换卷")

    def test_s1b_running_low_util_idle_shrinks_online(self):
        """S1b：运行中低利用且静默的卷允许在线缩容（RAM→RAM），释放真实内存。"""
        m = self._social()
        root = {"key": "wechat-test", "mount": os.path.join(self.tmp, "smnt1b"),
                "data_root": self.tmp, "mib": 192, "kind": "wechat"}
        os.makedirs(root["mount"], exist_ok=True)
        m.roots = lambda *a, **k: [root]
        m.mounted = lambda p: True
        m.mounted_stats = lambda p: (192, 10)
        m.learned_quota = lambda r: (0, "keep")
        m.identity_running = lambda r: True
        m.live_open_refs = lambda p: (0, set())
        called = []
        m.live_resize_root = lambda r, w: called.append(w) or (True, "resized")
        m.unmount_root = lambda r: called.append("umount") or True
        with mock.patch.object(m, "active_floor_mib", lambda r: 48):
            res = m.rebalance(apply=True, allow_running=True)
        item = res[0]
        self.assertTrue(item["applied"], item)
        self.assertEqual(item["target_mib"], 22)
        self.assertEqual(called, [22], "走在线换卷，不得卸载")
        self.assertEqual(item.get("mode"), "live")

    def test_s1c_running_low_util_recent_write_blocked(self):
        """S1c：运行中低利用卷刚有写入（未静默 60s）时不得缩容。"""
        m = self._social()
        root = {"key": "wechat-test", "mount": os.path.join(self.tmp, "smnt1c"),
                "data_root": self.tmp, "mib": 192, "kind": "wechat"}
        os.makedirs(root["mount"], exist_ok=True)
        with open(os.path.join(root["mount"], "hot.bin"), "wb") as f:
            f.write(b"x")
        m.roots = lambda *a, **k: [root]
        m.mounted = lambda p: True
        m.mounted_stats = lambda p: (192, 10)
        m.learned_quota = lambda r: (0, "keep")
        m.identity_running = lambda r: True
        m.live_open_refs = lambda p: (0, set())
        called = []
        m.live_resize_root = lambda r, w: called.append(w) or (True, "resized")
        with mock.patch.object(m, "active_floor_mib", lambda r: 48):
            res = m.rebalance(apply=True, allow_running=True)
        item = res[0]
        self.assertFalse(item["applied"])
        self.assertIn("not idle", item.get("error", ""))
        self.assertEqual(called, [])

    def test_s2_offline_shrink_requires_idle_and_hysteresis(self):
        m = self._social()
        root = {"key": "wechat-test", "mount": os.path.join(self.tmp, "smnt2"),
                "data_root": self.tmp, "mib": 120, "kind": "wechat"}
        os.makedirs(root["mount"], exist_ok=True)
        f = os.path.join(root["mount"], "hot.bin")
        with open(f, "wb") as fp:
            fp.write(b"x")
        m.roots = lambda *a, **k: [root]
        m.mounted = lambda p: True
        m.mounted_stats = lambda p: (120, 10)
        m.learned_quota = lambda r: (0, "keep")
        m.identity_running = lambda r: False
        m.live_open_refs = lambda p: (0, set())
        called = []
        m.unmount_root = lambda r: called.append("umount") or False
        m.flush_root = lambda *a, **k: called.append("flush") or 0
        m.live_resize_root = lambda r, w: called.append(("replace", w)) or (True, "resized")
        m._ACTIVE_SEEN_AT.clear()
        with mock.patch.object(m, "active_floor_mib", lambda r: 0), \
             mock.patch.object(m, "mounted_pressure_floor_mib", lambda r: 0):
            item = m.rebalance(apply=True)[0]
            self.assertFalse(item["applied"])
            self.assertIn("not idle", item.get("error", ""))
            self.assertEqual(called, [], "刚写入的卷禁止换卷/回写")
            # 长时间静默后走 RAM→RAM 换卷：不 flush 到真实盘、不卸载回退软链
            old = time.time() - 4000
            os.utime(f, (old, old))
            os.utime(root["mount"], (old, old))
            res2 = m.rebalance(apply=True)
            self.assertTrue(res2[0]["applied"])
            self.assertEqual(res2[0].get("mode"), "live")
        self.assertEqual(len(called), 1)
        self.assertEqual(called[0][0], "replace", "必须走 RAM→RAM 在线换卷")
        self.assertNotIn("flush", called, "缩容不得回写真实磁盘")
        self.assertNotIn("umount", called, "缩容不得卸载回退软链")

    def test_s3_resize_hysteresis_min_delta(self):
        m = self._social()
        root = {"key": "wechat-test", "mount": os.path.join(self.tmp, "smnt3"),
                "data_root": self.tmp, "mib": 20, "kind": "wechat"}
        os.makedirs(root["mount"], exist_ok=True)
        m.roots = lambda *a, **k: [root]
        m.mounted = lambda p: True
        m.mounted_stats = lambda p: (9, 1)
        m.learned_quota = lambda r: (0, "keep")
        m.identity_running = lambda r: False
        m.live_open_refs = lambda p: (0, set())
        m.unmount_root = lambda r: (_ for _ in ()).throw(AssertionError("hysteresis must skip"))
        m._ACTIVE_SEEN_AT.clear()
        with mock.patch.object(m, "active_floor_mib", lambda r: 0), \
             mock.patch.object(m, "mounted_pressure_floor_mib", lambda r: 0):
            item = m.rebalance(apply=True)[0]
        self.assertFalse(item["applied"])
        self.assertIn("hysteresis", item.get("error", ""))

    def test_s4_live_resize_does_not_flush_to_real_disk(self):
        m = self._social()
        root = {"key": "wechat-test", "mount": os.path.join(self.tmp, "smnt4"),
                "data_root": self.tmp, "mib": 192, "kind": "wechat"}
        mp = root["mount"]
        tmp_mp = mp + "__live_resize"
        os.makedirs(mp, exist_ok=True)
        with open(os.path.join(mp, "d.bin"), "wb") as f:
            f.write(b"DATA")
        state = {"mounted": {mp: True}}

        def fake_run(argv, timeout=20):
            if argv[:2] == ["/usr/bin/hdiutil", "attach"]:
                return 0, "/dev/disk99\n", ""
            if argv[:2] == ["/sbin/mount", "-t"]:
                state["mounted"][argv[-1]] = True
            if argv[:1] == ["/sbin/umount"]:
                state["mounted"][argv[-1]] = False
            return 0, "", ""

        m._LIVE_RESIZE_AT.clear()
        m._LAST_ANY_RESIZE[0] = 0.0
        m.SOCIAL_RESIZE_GLOBAL_COOLDOWN_SEC = 0
        with mock.patch.object(m, "mounted", lambda p: state["mounted"].get(p, False)), \
             mock.patch.object(m, "mounted_stats", lambda p: (192, 10)), \
             mock.patch.object(m, "live_open_refs", lambda p: (0, set())), \
             mock.patch.object(m, "dangling_links", lambda r: []), \
             mock.patch.object(m, "_ram_device_for", lambda p: "/dev/disk98"), \
             mock.patch.object(m, "_media_backing_complete",
                               lambda r: (_ for _ in ()).throw(AssertionError("不得回写真实盘"))), \
             mock.patch.object(m, "_run", fake_run):
            ok, why = m.live_resize_root(root, 64)
        self.assertTrue(ok, why)
        self.assertFalse(os.path.exists(tmp_mp))

    # ---------------- 小卷拆分 ----------------

    def test_p1_split_refuses_only_small_targets(self):
        sp = load_mod("wb_stab_slice", ".ram_slice_pool.py")
        base = os.path.join(self.tmp, "Partitions", "system")
        os.makedirs(base, exist_ok=True)
        idx = {"volumes": {"system": {"mount": base, "status": "active", "size_mib": 96}},
               "targets": {"t1": {"vol_key": "system", "src": os.path.join(self.tmp, "src1"),
                                  "dest": os.path.join(base, "t1"), "size_mib": 0.5},
                           "t2": {"vol_key": "system", "src": os.path.join(self.tmp, "src2"),
                                  "dest": os.path.join(base, "t2"), "size_mib": 1.0}}}
        os.makedirs(idx["targets"]["t1"]["dest"], exist_ok=True)
        os.makedirs(idx["targets"]["t2"]["dest"], exist_ok=True)
        os.symlink(idx["targets"]["t1"]["dest"], idx["targets"]["t1"]["src"])
        os.symlink(idx["targets"]["t2"]["dest"], idx["targets"]["t2"]["src"])
        sp._busy = lambda mount: (_ for _ in ()).throw(AssertionError("不应探测忙卷"))
        r = sp.split_base_step(idx, "system", apply=True)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "no large target")

    def test_c1_reclaim_default_idle_gate(self):
        src = open(os.path.join(ENGINE, ".ram_apps.py"), encoding="utf-8").read()
        self.assertIn('WB_RAM_RECLAIM_MIN_IDLE_SEC", "1800"', src)
        self.assertIn("idle_sec < RECLAIM_MIN_IDLE_SEC", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
