"""Phase 1 小卷池化逐实例回归（S01..S12）。

运行: python3 -B Engine/.test_ram_slice_pool.py
"""

import importlib.util
import os
import shutil
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))


def load():
    spec = importlib.util.spec_from_file_location("wb_slice_pool_test", os.path.join(HERE, ".ram_slice_pool.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


SP = load()


def _load_pm():
    spec = importlib.util.spec_from_file_location("wb_part_test_pm",
                                                  os.path.join(HERE, ".ram_partitions.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


PM = _load_pm()


class FakePM:
    def __init__(self, idx):
        self.idx = idx
        self.created = []
        self.detached = []
        self.moved = []
        self.index_path_value = "/tmp/fake_index.json"

    def load_index(self):
        return self.idx

    def index_path(self):
        return self.index_path_value

    def create_volume(self, key, size, idx=None, label_prefix="WBPart"):
        self.created.append((key, size))
        idx["volumes"][key] = {"key": key, "size_mib": size, "status": "active",
                               "mount": "/tmp/%s" % key, "dev": "/dev/disk99"}
        return {"ok": True, "volume": idx["volumes"][key]}

    def detach_volume(self, key, idx=None, force=False):
        self.detached.append(key)
        idx["volumes"][key]["status"] = "released"
        return {"ok": True, "key": key}

    def _move_linked_dir(self, t, vol_key, dest, rp, idx):
        self.moved.append((t["key"], vol_key, dest))
        entry = dict(t)
        entry["vol_key"] = vol_key
        entry["dest"] = dest
        idx["targets"][t["key"]] = entry
        return {"ok": True}


class SlicePoolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wb_sp_")
        self.idx = {
            "volumes": {
                "system": {"size_mib": 96, "status": "active", "mount": "/tmp/system", "dev": "/dev/d1"},
                "mb03": {"size_mib": 8, "status": "active", "kind": "micro", "mount": "/tmp/mb03", "dev": "/dev/d3"},
                "s_system_0": {"size_mib": 16, "status": "active", "mount": "/tmp/s_system_0", "dev": "/dev/d4"},
                "s_system_1": {"size_mib": 16, "status": "active", "mount": "/tmp/s_system_1", "dev": "/dev/d5"},
                "s_system_2": {"size_mib": 16, "status": "released", "mount": "/tmp/s_system_2", "dev": "/dev/d6"},
            },
            "targets": {},
        }

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # --- S01 尺寸分档逐实例 ---
    def test_s01_slice_size_tiers(self):
        self.assertEqual(SP.slice_size_for(8), 8)
        self.assertEqual(SP.slice_size_for(32), 8)
        self.assertEqual(SP.slice_size_for(128), 16)
        self.assertEqual(SP.slice_size_for(512), 32)
        self.assertEqual(SP.slice_size_for(2048), 64)

    # --- S02 键解析逐实例 ---
    def test_s02_slice_key_parse(self):
        self.assertEqual(SP.slice_key("system", 3), "s_system_3")
        self.assertTrue(SP.is_slice_key("s_system_3"))
        self.assertFalse(SP.is_slice_key("system"))
        self.assertFalse(SP.is_slice_key("mb03"))
        self.assertFalse(SP.is_slice_key("system__resize"))
        self.assertEqual(SP.logical_of("s_system_3"), "system")
        self.assertEqual(SP.logical_of("system"), "system")

    # --- S03 members 过滤逐实例 ---
    def test_s03_members_base_and_active_slices(self):
        with mock.patch.object(SP, "_used_mib", return_value=(4.0, 96.0)):
            ms = SP.members(self.idx, "system")
        keys = [m["key"] for m in ms]
        self.assertEqual(keys, ["system", "s_system_0", "s_system_1"])
        self.assertTrue(ms[0]["is_base"])
        self.assertNotIn("s_system_2", keys)  # released
        self.assertNotIn("mb03", keys)        # micro

    # --- S04 聚合视图 ---
    def test_s04_logical_view_aggregates(self):
        with mock.patch.object(SP, "_used_mib", side_effect=[(4.0, 96.0), (1.0, 16.0), (2.0, 16.0)] * 2):
            v = SP.logical_view(self.idx)
        self.assertIn("system", v)
        self.assertEqual(v["system"]["total_size_mib"], 128.0)
        self.assertEqual(v["system"]["total_used_mib"], 7.0)
        self.assertEqual(v["system"]["slice_count"], 3)

    # --- S05 plan 逐实例 ---
    def test_s05_plan_grow_shrink_none_and_cap(self):
        with mock.patch.object(SP, "_used_mib", return_value=(4.0, 96.0)):
            p_grow = SP.plan(self.idx, "system", 160)     # 128 → 160 需 +1 slice(32)
            self.assertEqual(p_grow["grow_slices"], 1)
            p_shrink = SP.plan(self.idx, "system", 8)     # 128 → 8 砍 2 个非 base
            self.assertEqual(p_shrink["shrink_slices"], 2)
            p_none = SP.plan(self.idx, "system", 125)     # 差值 < 阈值
            self.assertEqual(p_none["grow_slices"] + p_none["shrink_slices"], 0)
        # 达到 max slices 不再扩容
        many = {"volumes": {"v": {"size_mib": 8, "status": "active", "mount": "/tmp/v"}},
                "targets": {}}
        for i in range(SP.MAX_SLICES_PER_LV - 1):
            many["volumes"]["s_v_%d" % i] = {"size_mib": 8, "status": "active", "mount": "/tmp/s_v_%d" % i}
        with mock.patch.object(SP, "_used_mib", return_value=(1.0, 8.0)):
            p_cap = SP.plan(many, "v", 200)
        self.assertEqual(p_cap["grow_slices"], 0)

    # --- S06 自学习目标 ---
    def test_s06_target_mib(self):
        self.assertEqual(SP._target_mib({"p90": 8, "peak": 24, "samples": 10}), 0.0)
        self.assertEqual(SP._target_mib({"p90": 8, "peak": 24, "samples": 288}), 32.0)
        self.assertEqual(SP._target_mib({"p90": 20, "peak": 20, "samples": 288}), 32.0)

    # --- S07 grow 无卸载 ---
    def test_s07_grow_dry_run_and_apply(self):
        with mock.patch.object(SP, "_used_mib", return_value=(4.0, 96.0)):
            pm = FakePM(self.idx)
            dry = SP.grow(self.idx, "system", 160, apply=False, pm=pm)
            self.assertEqual(pm.created, [])
            self.assertTrue(dry["created"][0].startswith("plan:"))
            rep = SP.grow(self.idx, "system", 160, apply=True, pm=pm)
            self.assertEqual(rep["created"], ["s_system_3"])
            self.assertEqual(pm.created, [("s_system_3", 32)])  # 160→slice 32
            self.assertEqual(pm.detached, [])  # 不触碰现有挂载点

    # --- S08 shrink 忙卷与目标迁移 ---
    def test_s08_shrink_busy_and_migrate(self):
        self.idx["targets"]["t1"] = {"key": "t1", "vol_key": "s_system_0", "src": "/tmp/t1",
                                     "dest": "/tmp/s_system_0/t1", "app_key": "a"}
        pm = FakePM(self.idx)
        with mock.patch.object(SP, "_used_mib", return_value=(1.0, 16.0)), \
             mock.patch.object(SP, "_busy", return_value=True):
            rep = SP.shrink(self.idx, "system", 8, apply=True, pm=pm)
        self.assertEqual(pm.detached, [])
        self.assertTrue(any(u.get("skipped") == "busy" for u in rep["dropped"]))

        pm2 = FakePM(self.idx)
        with mock.patch.object(SP, "_used_mib", return_value=(1.0, 16.0)), \
             mock.patch.object(SP, "_busy", return_value=False):
            rep2 = SP.shrink(self.idx, "system", 8, apply=True, pm=pm2)
        self.assertTrue(pm2.moved)
        self.assertTrue(pm2.detached)
        self.assertNotIn(self.idx["targets"]["t1"]["vol_key"], pm2.detached)

    # --- S09 需求驱动扩容 ---
    def test_s09_ensure_capacity(self):
        with mock.patch.object(SP, "_used_mib", return_value=(94.0, 96.0)):
            pm = FakePM(self.idx)
            free_ok = SP.ensure_capacity(self.idx, "system", 1, apply=False, pm=pm)
            self.assertEqual(free_ok["created"], [])
            dry = SP.ensure_capacity(self.idx, "system", 60, apply=False, pm=pm)
            self.assertTrue(dry["created"])
            ap = SP.ensure_capacity(self.idx, "system", 60, apply=True, pm=pm)
            self.assertTrue(ap["created"])

    # --- S10 reconcile 门控 ---
    def test_s10_reconcile_gates(self):
        st = {}
        with mock.patch.object(SP, "_used_mib", return_value=(4.0, 96.0)):
            pm = FakePM(self.idx)
            high = SP.reconcile(self.idx, {"part:system": {"p90": 8, "peak": 24, "samples": 288}},
                                apply=True, now=1000.0, state=st, pm=pm, load_avg=20.0)
            self.assertEqual(high["actions"], [])
            self.assertEqual(high["skipped"], "load")
            rep = SP.reconcile(self.idx, {"part:system": {"p90": 8, "peak": 24, "samples": 288}},
                               apply=True, now=1000.0, state=st, pm=pm, load_avg=1.0)
            self.assertTrue(rep["actions"])
            self.assertIn("system", rep["last_action"])
            # 冷却期内不再动作
            again = SP.reconcile(self.idx, {"part:system": {"p90": 8, "peak": 24, "samples": 288}},
                                 apply=True, now=1100.0, state=st, pm=pm, load_avg=1.0)
            self.assertEqual(again["actions"], [])

    # --- S11 dry-run 不写索引 ---
    def test_s11_dry_run_does_not_mutate_index(self):
        before = sorted(self.idx["volumes"].keys())
        pm = FakePM(self.idx)
        with mock.patch.object(SP, "_used_mib", return_value=(4.0, 96.0)):
            SP.reconcile(self.idx, {"part:system": {"p90": 8, "peak": 24, "samples": 288}},
                         apply=False, now=1000.0, state={}, pm=pm, load_avg=1.0)
        self.assertEqual(SP.plan(self.idx, "system", 160)["grow_slices"], 1)
        self.assertEqual(pm.created, [])
        self.assertEqual(sorted(self.idx["volumes"].keys()), before)


    # --- S12 拆分 base 卷逐实例 ---
    def _mk_target(self, key, vol, dest_name):
        mnt = self.idx["volumes"][vol]["mount"]
        os.makedirs(os.path.join(mnt, dest_name), exist_ok=True)
        real = os.path.join(mnt, dest_name)
        src = os.path.join(self.tmp, "link_" + key)
        if not os.path.lexists(src):
            os.symlink(real, src)
        self.idx["targets"][key] = {"key": key, "vol_key": vol, "src": src,
                                    "dest": real, "size_mib": 4.0}

    def test_s12_split_base_step(self):
        # 有目标 → dry-run 出计划，apply 建 slice 并迁移
        self.idx["volumes"]["system"]["mount"] = os.path.join(self.tmp, "system")
        self.idx["volumes"]["s_system_0"]["mount"] = os.path.join(self.tmp, "s_system_0")
        self.idx["volumes"]["s_system_1"]["mount"] = os.path.join(self.tmp, "s_system_1")
        os.makedirs(self.idx["volumes"]["system"]["mount"], exist_ok=True)
        self._mk_target("t1", "system", "t1")
        self.idx["volumes"]["s_system_0"]["status"] = "released"
        self.idx["volumes"]["s_system_1"]["status"] = "released"
        pm = FakePM(self.idx)
        with mock.patch.object(SP, "_used_mib", return_value=(4.0, 96.0)), \
             mock.patch.object(SP, "_busy", return_value=False):
            plan = SP.split_base_step(self.idx, "system", apply=False, pm=pm)
            self.assertIn("plan", plan)
            rep = SP.split_base_step(self.idx, "system", apply=True, pm=pm)
        self.assertTrue(rep["ok"], rep)
        self.assertTrue(rep.get("created_slice"))
        self.assertEqual(self.idx["targets"]["t1"]["vol_key"], rep["to_slice"])

    def test_s13_split_base_busy_and_idle_detach(self):
        self.idx["volumes"]["system"]["mount"] = os.path.join(self.tmp, "system")
        os.makedirs(self.idx["volumes"]["system"]["mount"], exist_ok=True)
        self._mk_target("t1", "system", "t1")
        with mock.patch.object(SP, "_busy", return_value=True):
            rep = SP.split_base_step(self.idx, "system", apply=True, pm=FakePM(self.idx))
        self.assertFalse(rep["ok"])
        self.assertEqual(rep["error"], "base busy")
        # 无目标且低利用 → 卸载 base
        self.idx["targets"].clear()
        pm = FakePM(self.idx)
        with mock.patch.object(SP, "_used_mib", return_value=(1.0, 96.0)), \
             mock.patch.object(SP, "_busy", return_value=False):
            rep2 = SP.split_base_step(self.idx, "system", apply=True, pm=pm)
        self.assertTrue(rep2["ok"])
        self.assertEqual(rep2["detached_base"], "system")
        self.assertEqual(pm.detached, ["system"])



    # --- S14 单 slice 回差：不足一个 slice 的缺口不扩/不缩 ---
    def test_s14_slice_grow_shrink_hysteresis_single_slice(self):
        idx = {"volumes": {"shared": {"size_mib": 56, "status": "active", "mount": "/tmp/sh"}},
               "targets": {}}
        with mock.patch.object(SP, "_used_mib", return_value=(10.0, 56.0)):
            p = SP.plan(idx, "shared", 64)  # 缺口 8 < 单 slice 16：不扩
            self.assertEqual(p["grow_slices"], 0)
        idx["volumes"]["s_shared_0"] = {"size_mib": 16, "status": "active", "mount": "/tmp/s0"}
        with mock.patch.object(SP, "_used_mib", return_value=(1.0, 16.0)):
            p2 = SP.plan(idx, "shared", 64)  # 72 vs 64 差 8 < 16：不缩
            self.assertEqual(p2["shrink_slices"], 0)
            p3 = SP.plan(idx, "shared", 48)  # 差 24 >= 16：缩 1
            self.assertEqual(p3["shrink_slices"], 1)

    def test_s15_stale_learned_waterline_capped_by_actual_usage(self):
        """S15：历史 p90 滞后（旧整目录缓存 1087MiB）时，slice 目标按实际占用封顶，不造空 slice。"""
        self.assertEqual(SP.effective_target_mib({"p90": 1087, "peak": 1089, "samples": 83},
                                                 [{"is_base": True, "used_mib": 1.7}]), 32.0)
        # 样本不足但存在已创建的空 slice 时，也按现实占用回收
        self.assertEqual(SP.effective_target_mib({"p90": 1087, "peak": 1089, "samples": 2},
                                                 [{"is_base": True, "used_mib": 1.7},
                                                  {"is_base": False, "used_mib": 1.7}]), 32.0)
        # 现实占用真的很高时，尊重历史目标
        self.assertEqual(SP.effective_target_mib({"p90": 1087, "peak": 1089, "samples": 83},
                                                 [{"is_base": True, "used_mib": 900.0}]), 1376.0)

    def test_s16_reconcile_reclaims_empty_ghost_slices(self):
        """S16：策略切换后空置 slice 被回收，不再空占真实内存。"""
        st = {}
        idx = self.idx
        for i in range(3):
            k = "s_system_%d" % i
            dest = os.path.join(self.tmp, k)
            os.makedirs(dest, exist_ok=True)
            idx["volumes"][k] = {"key": k, "status": "active", "size_mib": 32, "mount": dest}
        with mock.patch.object(SP, "_used_mib", return_value=(1.0, 32.0)), \
                mock.patch.object(SP, "_busy", return_value=False):
            pm = FakePM(idx)
            rep = SP.reconcile(idx, {"part:system": {"p90": 900, "peak": 950, "samples": 83}},
                               apply=True, now=1000.0, state=st, pm=pm, load_avg=1.0)
        self.assertTrue(rep["actions"])
        self.assertEqual(pm.detached, ["s_system_0", "s_system_1", "s_system_2"])

    def test_s17_grow_blocked_by_memory_gate(self):
        """S17：内存压力/活跃 swap 门控拒绝时不得新建 slice（不清空既有 slice、不记冷却动作）。"""
        pm = FakePM(self.idx)
        pm._growth_gate = lambda delta: (False, {"reason": "active swap 600MiB/s"})
        # system 当前 96 MiB 且有 2 个 slice；目标学习值 80？用直接 grow 验证
        want = 96 + 16 + 16 + 32
        r = SP.grow(self.idx, "system", want, apply=True, pm=pm)
        self.assertFalse(r.get("ok"))
        self.assertEqual(r.get("skipped"), "growth_gate")
        self.assertIn("memory pressure blocked grow", r.get("error", ""))
        self.assertIn("active swap", r.get("error", ""))
        self.assertEqual(pm.created, [], "门控拒绝时绝不能创建 slice")
        # 门控放行后可正常创建
        pm._growth_gate = lambda delta: (True, {"reason": "ok"})
        r2 = SP.grow(self.idx, "system", want, apply=True, pm=pm)
        self.assertTrue(r2.get("ok"), r2)
        self.assertEqual(len(pm.created), 1)
        self.assertTrue(pm.created[0][0].startswith("s_system_"))

    def test_s18_split_blocked_by_memory_gate(self):
        """S18：拆分 base 卷需要新建 slice 时同样受内存门控约束，拒绝则不创建、不迁移目标。"""
        self.idx["volumes"]["system"]["mount"] = os.path.join(self.tmp, "system")
        os.makedirs(self.idx["volumes"]["system"]["mount"], exist_ok=True)
        self._mk_target("t1", "system", "t1")
        self.idx["volumes"]["s_system_0"]["status"] = "released"
        self.idx["volumes"]["s_system_1"]["status"] = "released"
        pm = FakePM(self.idx)
        pm._growth_gate = lambda delta: (False, {"reason": "mem avail low"})
        with mock.patch.object(SP, "_used_mib", return_value=(4.0, 96.0)), \
             mock.patch.object(SP, "_busy", return_value=False):
            r = SP.split_base_step(self.idx, "system", apply=True, pm=pm)
        self.assertFalse(r.get("ok"))
        self.assertIn("memory pressure blocked grow", r.get("error", ""))
        self.assertEqual(pm.created, [])
        self.assertEqual(pm.moved, [])
        # 门控放行后可拆分并创建
        pm._growth_gate = lambda delta: (True, {"reason": "ok"})
        with mock.patch.object(SP, "_used_mib", return_value=(4.0, 96.0)), \
             mock.patch.object(SP, "_busy", return_value=False):
            r2 = SP.split_base_step(self.idx, "system", apply=True, pm=pm)
        self.assertTrue(r2.get("ok"), r2)
        self.assertEqual(len(pm.created), 1)
        self.assertEqual(len(pm.moved), 1)

    # --- S19-S22 低利用大 base 卷：分批迁移可迁移目标后卸载 base（绝不整卷复制） ---
    def _setup_base_targets(self):
        bm = os.path.join(self.tmp, "system")
        self.idx["volumes"]["system"]["mount"] = bm
        os.makedirs(bm, exist_ok=True)
        for key in ("t1", "t2"):
            d = os.path.join(bm, key)
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "f.bin"), "wb") as f:
                f.write(b"x" * 4096)
            src = os.path.join(self.tmp, "link_" + key)
            if not os.path.lexists(src):
                os.symlink(d, src)
            self.idx["targets"][key] = {"key": key, "vol_key": "system", "src": src,
                                        "dest": d, "size_mib": 1.0}
        return bm

    def test_s19_base_shrink_migrates_targets_and_detaches(self):
        bm = self._setup_base_targets()
        pm = FakePM(self.idx)
        with mock.patch.object(SP, "_used_mib", return_value=(4.0, 96.0)), \
             mock.patch.object(SP, "_busy", return_value=False):
            rep = SP.shrink_base_step(self.idx, "system", 16, apply=True, pm=pm)
        self.assertTrue(rep.get("ok"), rep)
        self.assertEqual(rep.get("detached_base"), "system")
        self.assertEqual(pm.detached, ["system"])
        self.assertEqual(len(pm.moved), 2)
        for k in ("t1", "t2"):
            self.assertNotEqual(self.idx["targets"][k]["vol_key"], "system")
            self.assertTrue(str(self.idx["targets"][k]["dest"]).startswith("/tmp/"))
        self.assertTrue(os.path.isdir(bm))

    def test_s20_base_shrink_creates_slice_when_none_available(self):
        self.idx["volumes"]["s_system_0"]["status"] = "released"
        self.idx["volumes"]["s_system_1"]["status"] = "released"
        self._setup_base_targets()
        pm = FakePM(self.idx)
        pm._growth_gate = lambda delta: (True, {"reason": "ok"})
        with mock.patch.object(SP, "_used_mib", return_value=(4.0, 96.0)), \
             mock.patch.object(SP, "_busy", return_value=False):
            rep = SP.shrink_base_step(self.idx, "system", 32, apply=True, pm=pm)
        self.assertTrue(rep.get("ok"), rep)
        self.assertEqual(rep.get("detached_base"), "system")
        self.assertIn(rep.get("created_slice"), [c[0] for c in pm.created])
        self.assertEqual(pm.created[0][1], 32)
        self.assertEqual(pm.moved and len(pm.moved), 2)

    def test_s21_base_shrink_skips_non_movable_and_busy(self):
        bm = self._setup_base_targets()
        os.makedirs(os.path.join(bm, "_pool", "x"), exist_ok=True)
        with open(os.path.join(bm, "_pool", "x", "data.bin"), "wb") as f:
            f.write(b"pool")
        pm = FakePM(self.idx)
        with mock.patch.object(SP, "_used_mib", return_value=(4.0, 96.0)), \
             mock.patch.object(SP, "_busy", return_value=False):
            rep = SP.shrink_base_step(self.idx, "system", 16, apply=True, pm=pm)
        self.assertTrue(rep.get("skipped") == "non_movable_content", rep)
        self.assertIn("_pool", rep.get("blockers") or [])
        self.assertEqual(pm.moved, [])
        self.assertEqual(pm.detached, [])
        # 忙卷同样跳过
        os.unlink(os.path.join(bm, "_pool", "x", "data.bin"))
        shutil.rmtree(os.path.join(bm, "_pool"))
        with mock.patch.object(SP, "_used_mib", return_value=(4.0, 96.0)), \
             mock.patch.object(SP, "_busy", return_value=True):
            rep2 = SP.shrink_base_step(self.idx, "system", 16, apply=True, pm=pm)
        self.assertTrue(rep2.get("skipped") == "target_busy", rep2)
        self.assertIn("t1", rep2.get("busy_targets") or [])
        self.assertEqual(pm.moved, [])
        self.assertEqual(pm.detached, [])

    def test_s22_reconcile_split_triggers_base_shrink(self):
        self.idx["volumes"]["s_system_0"]["status"] = "released"
        self.idx["volumes"]["s_system_1"]["status"] = "released"
        self._setup_base_targets()
        st = {}
        pm = FakePM(self.idx)
        pm._growth_gate = lambda delta: (True, {"reason": "ok"})
        with mock.patch.object(SP, "_used_mib", return_value=(4.0, 96.0)), \
             mock.patch.object(SP, "_busy", return_value=False):
            rep = SP.reconcile(self.idx, {"part:system": {"p90": 8, "peak": 24, "samples": 288}},
                               apply=True, now=1000.0, state=st, pm=pm, load_avg=1.0, split=True)
        self.assertTrue(rep["actions"])
        act = rep["actions"][0]
        self.assertEqual(act["action"], "shrink_base")
        self.assertEqual(act["result"].get("detached_base"), "system")
        self.assertIn("system", rep["last_action"])
        # 默认 split=False 不触发 base 拆分收缩
        self.idx["volumes"]["system"]["status"] = "active"
        pm2 = FakePM(self.idx)
        with mock.patch.object(SP, "_used_mib", return_value=(4.0, 96.0)), \
             mock.patch.object(SP, "_busy", return_value=False):
            rep2 = SP.reconcile(self.idx, {"part:system": {"p90": 8, "peak": 24, "samples": 288}},
                                apply=True, now=2000.0, state={}, pm=pm2, load_avg=1.0)
        self.assertFalse([a for a in rep2["actions"] if a.get("action") == "shrink_base"])


    def test_s23_base_detach_failure_rolls_back_moves(self):
        """S23：卸载 base 失败必须把已迁目标原路搬回，不留下 base 未释放 + 额外 slice。"""
        self._setup_base_targets()
        pm = FakePM(self.idx)
        orig_detach = pm.detach_volume
        def fail_detach(key, idx=None, force=False):
            return {"ok": False, "error": "detach failed: Resource busy"}
        pm.detach_volume = fail_detach
        with mock.patch.object(SP, "_used_mib", return_value=(4.0, 96.0)), \
             mock.patch.object(SP, "_busy", return_value=False):
            rep = SP.shrink_base_step(self.idx, "system", 16, apply=True, pm=pm)
        self.assertFalse(rep.get("ok"))
        self.assertEqual(rep.get("skipped"), "detach_failed")
        self.assertEqual(rep.get("rolled_back"), 2)
        for k in ("t1", "t2"):
            self.assertEqual(self.idx["targets"][k]["vol_key"], "system")
            self.assertIn("system", str(self.idx["targets"][k]["dest"]))


    # --- S24-S26：在线扩容门控 / 空池不阻断 / 陈旧池骨架清理 ---
    def test_s24_ensure_capacity_growth_gate_and_create(self):
        """S24：ensure_capacity 创建 slice 前必须过 _growth_gate；拒绝时 0 创建。"""
        ms = [{"key": "system", "is_base": True, "size_mib": 96.0, "used_mib": 90.0,
               "mount": "/tmp/system"}]
        pm = FakePM(self.idx)
        pm._growth_gate = lambda d: (False, {"reason": "swap active"})
        with mock.patch.object(SP, "members", return_value=ms):
            r = SP.ensure_capacity(self.idx, "system", 40, apply=True, pm=pm)
        self.assertFalse(r.get("ok"))
        self.assertEqual(r.get("skipped"), "growth_gate")
        self.assertEqual(pm.created, [])
        pm2 = FakePM(self.idx)
        pm2._growth_gate = lambda d: (True, {"reason": "ok"})
        with mock.patch.object(SP, "members", return_value=ms):
            r2 = SP.ensure_capacity(self.idx, "system", 40, apply=True, pm=pm2)
        self.assertTrue(r2.get("ok"), r2)
        self.assertTrue(r2.get("created"))
        self.assertTrue(all(k.startswith("s_system_") for k in r2["created"]))

    def test_s25_empty_pool_skeleton_not_blocker(self):
        """S25：base 下 _pool/_borrow 为空目录骨架时不阻断收缩；有真实文件仍阻断。"""
        bm = os.path.join(self.tmp, "system")
        self.idx["volumes"]["system"]["mount"] = bm
        os.makedirs(os.path.join(bm, "_pool", "x", "_store"), exist_ok=True)
        os.makedirs(os.path.join(bm, "_borrow"), exist_ok=True)
        self.assertEqual(SP._base_non_movable(self.idx, "system", {"mount": bm}), [])
        with open(os.path.join(bm, "_pool", "x", "_store", "f.bin"), "wb") as f:
            f.write(b"data")
        blockers = SP._base_non_movable(self.idx, "system", {"mount": bm})
        self.assertIn("_pool", blockers)

    def test_s26_stale_pool_skeleton_pruned_then_shrinks(self):
        """S26：旧版微块池空壳索引目标（dest 在 _pool 下且为目录/缺失、无 pool 标记）被清理后 base 可正常收缩。"""
        bm = os.path.join(self.tmp, "system")
        self.idx["volumes"]["system"]["mount"] = bm
        os.makedirs(os.path.join(bm, "_pool", "unit", "_store", "Cache.db"), exist_ok=True)
        os.makedirs(os.path.join(bm, "t1"), exist_ok=True)
        with open(os.path.join(bm, "t1", "f.bin"), "wb") as f:
            f.write(b"x" * 4096)
        src = os.path.join(self.tmp, "link_t1")
        if not os.path.lexists(src):
            os.symlink(os.path.join(bm, "t1"), src)
        self.idx["targets"] = {"t1": {"key": "t1", "vol_key": "system", "src": src,
                                      "dest": os.path.join(bm, "t1"), "size_mib": 1.0},
                               "Cache.db": {"key": "Cache.db", "vol_key": "system",
                                            "src": os.path.join(self.tmp, "no_such_src"),
                                            "dest": os.path.join(bm, "_pool", "unit", "_store", "Cache.db")}}
        pm = FakePM(self.idx)
        pm.prune_stale_pool_targets = PM.prune_stale_pool_targets
        with mock.patch.object(SP, "_used_mib", return_value=(1.0, 96.0)), \
             mock.patch.object(SP, "_busy", return_value=False):
            rep = SP.shrink_base_step(self.idx, "system", 16, apply=True, pm=pm)
        self.assertTrue(rep.get("ok"), rep)
        self.assertEqual(rep.get("detached_base"), "system")
        self.assertNotIn("Cache.db", self.idx["targets"])
        self.assertFalse(os.path.exists(os.path.join(bm, "_pool")))


    def test_s27_borrow_managed_targets_migrate_and_unblock_base_shrink(self):
        """S27：_borrow 下 borrowed_from 为空的普通托管目标可随 base 迁移并解除阻断；真借约仍排除。"""
        bm = os.path.join(self.tmp, "system")
        self.idx["volumes"]["system"]["mount"] = bm
        qq_dest = os.path.join(bm, "_borrow", "QQ", "qq_caches")
        os.makedirs(qq_dest, exist_ok=True)
        with open(os.path.join(qq_dest, "f.bin"), "wb") as f:
            f.write(b"x" * 4096)
        t1_dest = os.path.join(bm, "t1")
        os.makedirs(t1_dest, exist_ok=True)
        with open(os.path.join(t1_dest, "f.bin"), "wb") as f:
            f.write(b"y" * 4096)
        src1 = os.path.join(self.tmp, "link_t1")
        src2 = os.path.join(self.tmp, "link_qq")
        os.symlink(t1_dest, src1)
        os.symlink(qq_dest, src2)
        self.idx["targets"] = {
            "t1": {"key": "t1", "vol_key": "system", "src": src1, "dest": t1_dest,
                   "size_mib": 1.0},
            "qq_caches": {"key": "qq_caches", "vol_key": "system", "src": src2,
                          "dest": qq_dest, "size_mib": 1.0, "borrowed_from": None},
        }
        self.assertEqual(SP._base_non_movable(self.idx, "system", {"mount": bm}), [])
        self.assertEqual(sorted(tk for tk, _ in SP._base_targets(self.idx, "system", {"mount": bm})),
                         ["qq_caches", "t1"])
        pm = FakePM(self.idx)
        with mock.patch.object(SP, "_used_mib", return_value=(4.0, 96.0)), \
             mock.patch.object(SP, "_busy", return_value=False):
            rep = SP.shrink_base_step(self.idx, "system", 16, apply=True, pm=pm)
        self.assertTrue(rep.get("ok"), rep)
        self.assertEqual(rep.get("detached_base"), "system")
        self.assertEqual(len(pm.moved), 2)
        self.assertEqual(sorted(tk for tk, _, _ in pm.moved), ["qq_caches", "t1"])
        # 真借约（borrowed_from 非空）仍视为不可迁移，且 _borrow 内有其文件时阻断
        self.idx["targets"]["qq_caches"]["borrowed_from"] = "donor_x"
        self.assertNotIn("qq_caches",
                         [tk for tk, _ in SP._base_targets(self.idx, "system", {"mount": bm})])
        self.assertIn("_borrow", SP._base_non_movable(self.idx, "system", {"mount": bm}))


if __name__ == "__main__":
    unittest.main(verbosity=2)
