#!/usr/bin/env python3
"""全区分段借调协同逐实例回归（共享/程序/微块/社交卷）。"""
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class CoordTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wb-coord-")
        self.m = load("wb_coord_test", ".ram_coordinator.py")
        self.m.STATE = os.path.join(self.tmp, "coord.json")
        self.m.SHARED_KEEP_MIB = 24
        self.m.DONOR_MIN_MIB = 4
        self.m.DONOR_RATIO = 0.35
        self.m.IDLE_SEC = 0
        self.m.MIN_MOVE_MIB = 0.01
        self.m.COOLDOWN_SEC = 300
        self.m.PURGE_TRASH = False
        os.makedirs(os.path.join(self.tmp, "shared"), exist_ok=True)
        os.makedirs(os.path.join(self.tmp, "qq"), exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _vol(self, key, mount, size, free, kind="app"):
        return {"key": key, "short": key.split(":", 1)[-1], "mount": mount, "kind": kind,
                "size_mib": size, "free_mib": free, "used_mib": size - free,
                "ratio": (size - free) / size, "eligible": True}

    def _mk_tree(self, root, name, kib=64):
        d = os.path.join(root, name)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "image.dat"), "wb") as f:
            f.write(b"X" * (kib * 1024))
        return d

    def test_c01_all_volumes_enumerates_all_kinds_and_skips_unmounted(self):
        """C01：共享/程序/微块/社交卷逐一枚举，非挂载卷排除。"""
        m = self.m
        pm = load("wb_coord_p_c01", ".ram_partitions.py")
        sm = load("wb_coord_s_c01", ".ram_social.py")
        os.makedirs(os.path.join(self.tmp, "dev"), exist_ok=True)
        os.makedirs(os.path.join(self.tmp, "mb01"), exist_ok=True)
        idx = {"volumes": {
            "shared": {"mount": os.path.join(self.tmp, "shared"), "status": "active", "kind": "shared"},
            "dev": {"mount": os.path.join(self.tmp, "dev"), "status": "active", "kind": "app"},
            "mb01": {"mount": os.path.join(self.tmp, "mb01"), "status": "active", "kind": "micro"},
            "mb02": {"mount": os.path.join(self.tmp, "mb02"), "status": "inactive", "kind": "micro"},
        }}
        r = {"key": "qq", "mount": os.path.join(self.tmp, "qq"), "mib": 64}
        with mock.patch.object(m, "_parts", lambda: pm), \
             mock.patch.object(m, "_social", lambda: sm), \
             mock.patch.object(pm, "load_index", lambda: idx), \
             mock.patch.object(pm, "is_mounted", lambda mp: os.path.isdir(mp)), \
             mock.patch.object(sm, "roots", lambda: [r]), \
             mock.patch.object(sm, "mounted", lambda mp: os.path.isdir(mp)):
            vols = m.all_volumes()
        keys = {v["key"] for v in vols}
        self.assertEqual(keys, {"part:shared", "part:dev", "part:mb01", "social:qq"}, vols)

    def test_c02_donor_capacity_keeps_shared_headroom(self):
        """C02：共享卷扣自身增长护栏；低余量卷不得作 donor；易失日志卷排除。"""
        m = self.m
        shared = self._vol("part:shared", os.path.join(self.tmp, "shared"), 188, 130, "shared")
        self.assertAlmostEqual(m.donor_capacity(shared), 130 - 24, places=1)
        tight = self._vol("part:dev", os.path.join(self.tmp, "dev"), 8, 1.0)
        self.assertEqual(m.donor_capacity(tight), 0)
        vol = self._vol("part:logs", os.path.join(self.tmp, "logs"), 96, 80, "volatile")
        vol["eligible"] = False
        self.assertEqual(m.donor_capacity(vol), 0)

    def test_c03_candidates_filters_idle_size_and_forbidden_dirs(self):
        """C03：社交 media/cache/log 逐类，排除 db_storage/config 与活跃/过小目录。"""
        m = self.m
        sm = load("wb_coord_s_c03", ".ram_social.py")
        root = "/Users/apple/Library/Containers/com.tencent.xinWeChat.tang/Data/Documents/xwechat_files"
        r = {"key": "wechat-tang", "mount": os.path.join(self.tmp, "wxmnt"), "mib": 64,
             "data_root": os.path.join(self.tmp, "data")}
        os.makedirs(r["mount"], exist_ok=True)
        links = {}
        for rel, kind, kib, age in (
            ("wxid_a/msg/attach", "media", 64, 9999),
            ("wxid_a/cache/2026-12/Sns", "cache", 32, 9999),
            ("wxid_a/msg/attach_recent", "media", 64, 0),
            ("wxid_a/db_storage", "media", 64, 9999),
        ):
            real = self._mk_tree(r["mount"], "real_" + rel.replace("/", "_"), kib)
            src = os.path.join(r["data_root"], rel)
            os.makedirs(os.path.dirname(src), exist_ok=True)
            os.symlink(real, src)
            if age == 0:
                os.utime(os.path.join(real, "image.dat"), None)
            else:
                old = time.time() - age
                os.utime(os.path.join(real, "image.dat"), (old, old))
                os.utime(real, (old, old))
            links[rel] = (src, real)
        v = {"key": "social:wechat-tang", "short": "wechat-tang", "mount": r["mount"],
             "kind": "social", "root": r}
        with mock.patch.object(m, "_social", lambda: sm), \
             mock.patch.object(sm, "plan_targets", lambda rr: [
                 ("wxid_a/msg/attach", "media"), ("wxid_a/cache/2026-12/Sns", "cache"),
                 ("wxid_a/msg/attach_recent", "media"), ("wxid_a/db_storage", "db")]), \
             mock.patch.object(sm, "resolve_target", lambda rr, rel: links[rel][0]), \
             mock.patch.object(sm, "ram_of", lambda rr, rel: os.path.join(r["mount"], rel)), \
             mock.patch.object(m, "IDLE_SEC", 120):
            cands = m.candidates(v)
        self.assertEqual({c["rel"] for c in cands},
                         {"wxid_a/msg/attach", "wxid_a/cache/2026-12/Sns"}, cands)

    def test_c04_borrow_social_to_shared_keeps_data_and_zero_dangling(self):
        """C04：QQ/微信红条卷从共享卷借冷目录，应用可见软链透明、数据完整、0 悬空。"""
        m = self.m
        sm = load("wb_coord_s_c04", ".ram_social.py")
        shared = self._vol("part:shared", os.path.join(self.tmp, "shared"), 188, 130, "shared")
        qq = self._vol("social:qq", os.path.join(self.tmp, "qq"), 26, 1.0, "social")
        real = self._mk_tree(qq["mount"], "nt_data_Pic", 64)
        src = os.path.join(self.tmp, "qq_src", "nt_data", "Pic")
        os.makedirs(os.path.dirname(src), exist_ok=True)
        os.symlink(real, src)
        cand = {"owner": "social:qq", "rel": "nt_data/Pic", "src": src, "dest": real,
                "size_mib": round(m._tree_mib(real), 2), "age": 9999, "kind": "media",
                "ram_link": os.path.relpath(os.path.join(qq["mount"], "nt_data/Pic"),
                                            os.path.dirname(src))}
        st = m._read_state()
        ok, why = m.do_borrow(cand, shared, st)
        self.assertTrue(ok, why)
        borrow_dir = m._read_state()["borrows"][src]["borrow_dir"]
        self.assertEqual(os.path.realpath(src), os.path.realpath(borrow_dir))
        self.assertFalse(os.path.isdir(real), "借调成功后必须删除压力卷源目录以释放空间")
        self.assertTrue(os.path.isdir(src) and os.path.isfile(os.path.join(src, "image.dat")))
        with open(os.path.join(src, "image.dat"), "rb") as f:
            self.assertEqual(len(f.read()), 64 * 1024)
        self.assertEqual(len(m._read_state()["borrows"]), 1)
        with mock.patch.object(m, "_social", lambda: sm), \
             mock.patch.object(sm, "_cross_borrow_linked", lambda p: p in m._read_state()["borrows"]):
            self.assertTrue(sm.is_linked(src, "nt_data/Pic"))

    def test_c05_return_restores_canonical_ram_link(self):
        """C05：归还回到规范内存盘目录与相对软链，清除 donor 副本与状态。"""
        m = self.m
        sm = load("wb_coord_s_c05", ".ram_social.py")
        shared = self._vol("part:shared", os.path.join(self.tmp, "shared"), 188, 130, "shared")
        qq = self._vol("social:qq", os.path.join(self.tmp, "qq"), 26, 1.0, "social")
        real = self._mk_tree(qq["mount"], "pic", 64)
        src = os.path.join(self.tmp, "qq_src", "Pic")
        os.makedirs(os.path.dirname(src), exist_ok=True)
        ram_link = os.path.relpath(os.path.join(qq["mount"], "Pic"), os.path.dirname(src))
        os.symlink(ram_link, src)
        cand = {"owner": "social:qq", "rel": "Pic", "src": src, "dest": real,
                "size_mib": round(m._tree_mib(real), 2), "age": 9999, "kind": "media",
                "ram_link": ram_link}
        st = m._read_state()
        ok, why = m.do_borrow(cand, shared, st)
        self.assertTrue(ok, why)
        r = {"key": "qq", "mount": qq["mount"], "mib": 64}
        with mock.patch.object(m, "_social", lambda: sm), \
             mock.patch.object(sm, "roots", lambda: [r]), \
             mock.patch.object(sm, "ram_of", lambda rr, rel: os.path.join(qq["mount"], rel)), \
             mock.patch.object(sm, "rel_symlink", lambda rel: ram_link):
            ok2, why2 = m.do_return(src, m._read_state(), [shared, qq])
        self.assertTrue(ok2, why2)
        self.assertEqual(os.readlink(src), ram_link)
        self.assertTrue(os.path.isfile(os.path.join(qq["mount"], "Pic", "image.dat")))
        self.assertEqual(m._read_state()["borrows"], {})

    def test_c06_borrow_failure_rolls_back_link(self):
        """C06：复制失败完整回滚旧软链与 donor 目录，0 残留。"""
        m = self.m
        shared = self._vol("part:shared", os.path.join(self.tmp, "shared"), 188, 130, "shared")
        qq = self._vol("social:qq", os.path.join(self.tmp, "qq"), 26, 1.0, "social")
        real = self._mk_tree(qq["mount"], "pic", 64)
        src = os.path.join(self.tmp, "qq_src", "Pic")
        os.makedirs(os.path.dirname(src), exist_ok=True)
        ram_link = os.path.relpath(real, os.path.dirname(src))
        os.symlink(ram_link, src)
        cand = {"owner": "social:qq", "rel": "Pic", "src": src, "dest": real,
                "size_mib": 0.06, "age": 9999, "kind": "media", "ram_link": ram_link}
        with mock.patch.object(shutil, "copytree", side_effect=OSError("disk full")):
            ok, why = m.do_borrow(cand, shared, m._read_state())
        self.assertFalse(ok)
        self.assertEqual(os.readlink(src), ram_link)
        self.assertEqual(m._read_state()["borrows"], {})

    def test_c07_run_once_borrow_cooldown_and_return(self):
        """C07：run_once 借调→冷却→原卷恢复自动归还闭环。"""
        m = self.m
        shared = self._vol("part:shared", os.path.join(self.tmp, "shared"), 188, 130, "shared")
        qq = self._vol("social:qq", os.path.join(self.tmp, "qq"), 26, 1.0, "social")
        real = self._mk_tree(qq["mount"], "pic", 64)
        src = os.path.join(self.tmp, "qq_src", "Pic")
        os.makedirs(os.path.dirname(src), exist_ok=True)
        ram_link = os.path.relpath(real, os.path.dirname(src))
        os.symlink(ram_link, src)
        cand = {"owner": "social:qq", "rel": "Pic", "src": src, "dest": real,
                "size_mib": 0.06, "age": 9999, "kind": "media", "ram_link": ram_link}
        with mock.patch.object(m, "all_volumes", lambda: [shared, qq]), \
             mock.patch.object(m, "candidates", lambda v: [cand] if v["key"] == "social:qq" else []):
            r1 = m.run_once(now=1000)
            self.assertTrue(any(e["action"] == "borrow" and e["ok"] for e in r1["events"]), r1)
            self.assertEqual(len(m._read_state()["borrows"]), 1)
            # 冷却内不重复借
            r2 = m.run_once(now=1100)
            self.assertEqual(r2["events"], [])
            # 原卷恢复后归还
            qq2 = self._vol("social:qq", os.path.join(self.tmp, "qq"), 26, 20.0, "social")
            sm = load("wb_coord_s_c07", ".ram_social.py")
            r = {"key": "qq", "mount": qq2["mount"], "mib": 64}
            with mock.patch.object(m, "all_volumes", lambda: [shared, qq2]), \
                 mock.patch.object(m, "_social", lambda: sm), \
                 mock.patch.object(sm, "roots", lambda: [r]), \
                 mock.patch.object(sm, "ram_of", lambda rr, rel: real), \
                 mock.patch.object(sm, "rel_symlink", lambda rel: ram_link):
                r3 = m.run_once(now=2000)
            self.assertTrue(any(e["action"] == "return" and e["ok"] for e in r3["events"]), r3)
            self.assertEqual(m._read_state()["borrows"], {})

    def test_c08_partition_volume_borrows_from_shared_and_returns(self):
        """C09：分区红条卷同样从共享卷借静默目标并归还，实现全区分段协同。"""
        m = self.m
        pm = load("wb_coord_p_c09", ".ram_partitions.py")
        shared = self._vol("part:shared", os.path.join(self.tmp, "shared"), 188, 130, "shared")
        mb = self._vol("part:mb01", os.path.join(self.tmp, "mb01"), 8, 0.4, "micro")
        real = self._mk_tree(mb["mount"], "pool_item", 64)
        src = os.path.join(self.tmp, "view", "pool_item")
        os.makedirs(os.path.dirname(src), exist_ok=True)
        old_link = os.path.relpath(real, os.path.dirname(src))
        os.symlink(old_link, src)
        cand = {"owner": "part:mb01", "rel": "system_geo", "src": src, "dest": real,
                "size_mib": 0.06, "age": 9999, "kind": "part", "ram_link": old_link}
        st = m._read_state()
        ok, why = m.do_borrow(cand, shared, st)
        self.assertTrue(ok, why)
        with mock.patch.object(m, "_parts", lambda: pm):
            ok2, why2 = m.do_return(src, m._read_state(), [shared, mb])
        self.assertTrue(ok2, why2)
        self.assertEqual(os.readlink(src), old_link)
        self.assertEqual(m._read_state()["borrows"], {})

    def test_c10_record_samples_learns_p90_own_usage_excluding_borrow(self):
        """C10：学习按自身占用（剔除 _cross_borrow）取 p90×1.15，样本累积并受间隔节流。"""
        m = self.m
        v = self._vol("social:qq", os.path.join(self.tmp, "qq"), 64, 44)  # used 20
        borrow = os.path.join(v["mount"], m.BORROW_DIR, "x")
        os.makedirs(borrow, exist_ok=True)
        with open(os.path.join(borrow, "f"), "wb") as f:
            f.write(b"x" * (8 * 1024 * 1024))  # 借入 8MiB -> 自身 12MiB
        st = {"borrows": {}}
        self.assertTrue(m.record_samples([v], st, 1000.0))
        rec = st["learned"]["social:qq"]
        self.assertAlmostEqual(rec["p90"], 12.0, places=1)
        self.assertGreaterEqual(rec["mib"], 13.8)
        self.assertFalse(m.record_samples([v], st, 1100.0))
        self.assertTrue(m.record_samples([v], st, 1400.0))
        self.assertEqual(st["learned"]["social:qq"]["samples"], 2)

    def test_c11_borrow_refreshes_donor_capacity_between_moves(self):
        """C11：借调后刷新 donor 余量，防止同一 donor 被多笔借调挤到红线。"""
        m = self.m
        shared = self._vol("part:shared", os.path.join(self.tmp, "shared"), 60, 44, "shared")
        cand = {"owner": "social:qq", "rel": "a", "src": os.path.join(self.tmp, "s1"),
                "dest": os.path.join(self.tmp, "qq", "a"), "size_mib": 15.0, "age": 999,
                "kind": "media", "ram_link": "a"}
        os.makedirs(cand["dest"], exist_ok=True)
        with open(os.path.join(cand["dest"], "x"), "wb") as f:
            f.truncate(15 * 1024 * 1024)  # 稀疏文件：仅用于容量/复制体积校验
        os.makedirs(os.path.dirname(cand["src"]), exist_ok=True)
        os.symlink(os.path.relpath(cand["dest"], os.path.dirname(cand["src"])), cand["src"])
        self.assertGreaterEqual(m.donor_capacity(shared), 15.0)
        st = m._read_state()
        ok, _ = m.do_borrow(cand, shared, st)
        self.assertTrue(ok)
        shared["used_mib"] += 15; shared["free_mib"] = max(0, shared["free_mib"] - 15)
        shared["ratio"] = shared["used_mib"] / 60.0
        self.assertLess(m.donor_capacity(shared), 15.0)

    def test_c12_regime_drop_resets_stale_learning_window(self):
        """C12：整目录缓存改为文件级差异化后，水位持续骤降→快速收敛历史窗口，避免空占内存。"""
        m = self.m
        v = self._vol("part:hot_io", os.path.join(self.tmp, "hot_io"), 256, 254)  # used 2
        st = {"borrows": {}, "history": {}, "learned": {}}
        st["history"]["part:hot_io"] = [1087.0] * 40
        st["learned"]["part:hot_io"] = {"p90": 1087.0, "peak": 1089.0, "samples": 40}
        m.record_samples([v], st, 1000.0)
        self.assertEqual(st["regime_drop"]["part:hot_io"], 1)
        m.record_samples([v], st, 1400.0)
        self.assertEqual(st["regime_drop"]["part:hot_io"], 0)
        rec = st["learned"]["part:hot_io"]
        self.assertLessEqual(rec["p90"], 2.0)
        self.assertEqual(rec["samples"], 1)


    def test_c13_return_when_borrow_dir_gone_restores_visible_link(self):
        """C13：借调目录丢失（卷重建/清理）时归还必须修复应用可见软链，不得留悬空链。"""
        m = self.m
        shared = self._vol("part:shared", os.path.join(self.tmp, "shared"), 188, 130, "shared")
        mb = self._vol("part:mb01", os.path.join(self.tmp, "mb01"), 8, 0.4, "micro")
        real = self._mk_tree(mb["mount"], "pool_item", 64)
        src = os.path.join(self.tmp, "view", "pool_item")
        os.makedirs(os.path.dirname(src), exist_ok=True)
        old_link = os.path.relpath(real, os.path.dirname(src))
        os.symlink(old_link, src)
        cand = {"owner": "part:mb01", "rel": "system_geo", "src": src, "dest": real,
                "size_mib": 0.06, "age": 9999, "kind": "part", "ram_link": old_link}
        ok, why = m.do_borrow(cand, shared, m._read_state())
        self.assertTrue(ok, why)
        rec = m._read_state()["borrows"][src]
        shutil.rmtree(rec["borrow_dir"])
        ok2, why2 = m.do_return(src, m._read_state(), [shared, mb])
        self.assertTrue(ok2, why2)
        self.assertEqual(m._read_state()["borrows"], {})
        self.assertTrue(os.path.islink(src))
        self.assertTrue(os.path.exists(src), "归还后应用可见路径不得悬空")
        self.assertEqual(os.path.realpath(src), os.path.realpath(real))

    def test_c14_load_guard_skips_under_high_load(self):
        """高负载保护：load1 >= 阈值跳过常规调度；阈值 <=0 关闭。"""
        m = self.m
        self.assertTrue(m.load_guard_skip(20, 16))
        self.assertTrue(m.load_guard_skip(16, 16), "等于阈值应跳过")
        self.assertFalse(m.load_guard_skip(5, 16))
        self.assertFalse(m.load_guard_skip(100, 0), "阈值<=0 关闭")
        self.assertFalse(m.load_guard_skip(None, 16), "非法输入不抛")

    def test_c15_hot_tick_interval_adaptive(self):
        """空闲降到低频省 CPU；活跃编译维持高频；异常输入不抛。"""
        m = self.m
        self.assertEqual(m.hot_tick_interval(["/tmp/proj/build"]), 8.0)
        self.assertEqual(m.hot_tick_interval([]), 30.0)
        self.assertEqual(m.hot_tick_interval([]), 30.0)
        self.assertEqual(m.hot_tick_interval(["r"], 8.0, 30.0), 8.0)
        self.assertEqual(m.hot_tick_interval([], 8.0, 4.0), 8.0, "低频不得小于高频")
        self.assertEqual(m.hot_tick_interval([], "bad", 30.0), 30.0, "非法输入回退默认值")
        self.assertEqual(m.hot_tick_interval(["r"], "bad", "bad"), 8.0)
        src = open(m.__file__, encoding="utf-8").read()
        self.assertIn("active_build_roots(", src, "daemon 需实时判定活跃编译")
        self.assertIn("hot_tick_interval(", src, "daemon 需按活跃度切换间隔")


if __name__ == "__main__":
    unittest.main(verbosity=2)
