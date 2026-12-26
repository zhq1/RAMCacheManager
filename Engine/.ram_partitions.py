#!/usr/bin/env python3
"""A 方案：每程序独立 ram:// 小卷 + 索引调度 + 临时借用/归还。

第 1 步范围：卷创建/卸载、软链迁移、跨卷借用与归还、分配计划。
现有共享卷路径不受影响；本模块通过 CLI 或后续守护接入使用。

索引文件：$RAM_HOME/partition_index.json（仅状态变化时写，几 KB，零高频写盘）。
卷挂载点：$RAM_HOME/Partitions/<safe_key>，避免 /Volumes 目录 root 权限问题。
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
RAM_HOME = os.environ.get("WB_RAM_HOME", os.path.join(os.path.expanduser("~"), "Library/Application Support/RAMCacheManager"))
PART_ROOT = os.path.join(RAM_HOME, "Partitions")
INDEX_PATH = os.path.join(RAM_HOME, "partition_index.json")
BACK_ROOT = os.path.join(RAM_HOME, "内存盘应用数据")
TIER_STEP_MIB = 64
MIN_VOL_MIB = 64
MAX_VOL_MIB = 16384
DEV_RE = re.compile(r"/dev/disk\d+")

# 测试可注入命令执行器：(argv, timeout) -> (rc, stdout, stderr)
RUN = None


def _run(argv, timeout=30):
    if RUN is not None:
        return RUN(argv, timeout)
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout or "", p.stderr or ""
    except Exception as e:
        return 1, "", str(e)


def safe_key(key):
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(key)).strip("._") or "app"


def index_path():
    return os.environ.get("WB_RAM_PARTITION_INDEX", INDEX_PATH)


def part_root():
    return os.environ.get("WB_RAM_PARTITION_ROOT", PART_ROOT)


def load_index(path=None):
    p = path or index_path()
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("volumes"), dict) and isinstance(d.get("targets"), dict):
            return d
    except (OSError, ValueError):
        pass
    return {"version": 1, "volumes": {}, "targets": {}}


def save_index(idx, path=None):
    p = path or index_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(idx, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, p)
    return True


def mount_path(key):
    return os.path.join(part_root(), safe_key(key))


def mounted_mib(mnt):
    if not mnt or not os.path.isdir(mnt):
        return 0.0
    try:
        st = os.statvfs(mnt)
        return st.f_frsize * st.f_blocks / 1048576.0
    except OSError:
        return 0.0


def free_mib(mnt):
    if not mnt or not os.path.isdir(mnt):
        return 0.0
    try:
        st = os.statvfs(mnt)
        return st.f_frsize * st.f_bavail / 1048576.0
    except OSError:
        return 0.0


def is_mounted(mnt):
    if not mnt or not os.path.isdir(mnt):
        return False
    rc, out, _ = _run(["/sbin/mount"], timeout=5)
    return rc == 0 and (" on " + mnt + " ") in out


def _parse_dev(out):
    m = DEV_RE.search(out or "")
    return m.group(0) if m else ""


def _mounted_of_dev(dev):
    rc, out, _ = _run(["/sbin/mount"], timeout=5)
    if rc != 0:
        return ""
    for line in out.splitlines():
        if line.startswith(dev + " on "):
            parts = line.split(" on ", 1)[1].split(" (", 1)
            return parts[0]
    return ""


def create_volume(key, size_mib, idx=None, label_prefix="WBPart"):
    """创建并挂载每程序独立 ram:// 小卷，登记索引。"""
    idx = idx if idx is not None else load_index()
    size = int(size_mib)
    if size <= 0 or size > MAX_VOL_MIB:
        return {"ok": False, "error": "invalid size_mib=%s" % size_mib}
    key = str(key)
    mnt = mount_path(key)
    if is_mounted(mnt):
        return {"ok": False, "error": "volume already mounted", "key": key, "mount": mnt}
    os.makedirs(part_root(), exist_ok=True)
    os.makedirs(mnt, exist_ok=True)
    sectors = size * 2048
    label = (label_prefix + "_" + safe_key(key))[:27]
    dev = ""
    for _ in range(2):
        rc, out, err = _run(["/usr/bin/hdiutil", "attach", "-nomount", "ram://%d" % sectors], timeout=30)
        dev = _parse_dev(out)
        if dev:
            break
    if not dev:
        return {"ok": False, "error": "hdiutil attach failed: %s" % (err or out or "").strip()[:160]}
    rc, _, err = _run(["/usr/sbin/diskutil", "eraseVolume", "HFS+", label, dev], timeout=60)
    if rc != 0:
        _run(["/usr/bin/hdiutil", "detach", dev], timeout=20)
        return {"ok": False, "error": "eraseVolume failed: %s" % (err or "").strip()[:160]}
    auto_mnt = _mounted_of_dev(dev)
    if auto_mnt and auto_mnt != mnt:
        _run(["/sbin/umount", auto_mnt], timeout=10)
    rc, _, err = _run(["/sbin/mount", "-t", "hfs", "-o", "nobrowse,noowners", dev, mnt], timeout=15)
    if rc != 0:
        # 部分环境 eraseVolume 后已挂好且 umount 失败：尝试在线 remount
        rc2, _, _ = _run(["/sbin/mount", "-u", "-o", "nobrowse,noowners", mnt], timeout=10)
        if rc2 != 0 and not is_mounted(mnt):
            _run(["/usr/bin/hdiutil", "detach", dev], timeout=20)
            return {"ok": False, "error": "mount failed: %s" % (err or "").strip()[:160]}
    rec = {"key": key, "dev": dev, "mount": mnt, "size_mib": size,
           "created_at": int(time.time()), "status": "active"}
    idx["volumes"][key] = rec
    save_index(idx)
    return {"ok": True, "volume": rec}


def detach_volume(key, idx=None, force=False):
    """卸载独立小卷；存在指向该卷的活跃软链时拒绝，防止悬空。"""
    idx = idx if idx is not None else load_index()
    rec = idx["volumes"].get(key)
    if not rec:
        return {"ok": False, "error": "unknown volume", "key": key}
    mnt = rec["mount"]
    if not force:
        active = [tk for tk, t in idx["targets"].items()
                  if t.get("vol_key") == key and t.get("src") and os.path.islink(t["src"])]
        if active:
            return {"ok": False, "error": "active symlinks", "targets": active}
    if is_mounted(mnt):
        rc, _, err = _run(["/usr/bin/hdiutil", "detach", rec["dev"]], timeout=30)
        if rc != 0:
            rc, _, err = _run(["/sbin/umount", mnt], timeout=15)
        if rc != 0:
            return {"ok": False, "error": "detach failed: %s" % (err or "").strip()[:160]}
    rec["status"] = "released"
    idx["volumes"][key] = rec
    save_index(idx)
    return {"ok": True, "key": key}


def _merge_move(src_path, dst_path):
    """移动目录/文件，同名目录递归合并，避免 shutil.move 嵌套。"""
    if (os.path.isdir(src_path) and not os.path.islink(src_path)
            and os.path.isdir(dst_path) and not os.path.islink(dst_path)):
        for name in os.listdir(src_path):
            _merge_move(os.path.join(src_path, name), os.path.join(dst_path, name))
        os.rmdir(src_path)
        return
    if os.path.lexists(dst_path):
        if os.path.isdir(dst_path) and not os.path.islink(dst_path):
            shutil.rmtree(dst_path)
        else:
            os.unlink(dst_path)
    shutil.move(src_path, dst_path)


def _tree_mib(path):
    if not os.path.isdir(path):
        return 0.0
    total = 0
    for dp, _, fn in os.walk(path, followlinks=False):
        for name in fn:
            p = os.path.join(dp, name)
            try:
                total += os.lstat(p).st_size
            except OSError:
                pass
    return total / 1048576.0


def _relink(src, dest):
    if os.path.islink(src):
        os.unlink(src)
    elif os.path.exists(src):
        raise OSError("source directory still exists: %s" % src)
    os.symlink(dest, src)


def _do_migrate(t, vol_key, dest, idx, src_override=None):
    """迁移到显式目标路径，并把原路径替换为软链。"""
    tkey = str(t["key"])
    src = src_override or t["src"]
    backing = t.get("backing") or os.path.join(BACK_ROOT, tkey)
    if os.path.islink(src):
        rp = os.path.realpath(src)
        if rp == os.path.realpath(dest):
            return {"ok": True, "already_linked": True, "src": src, "dest": dest, "vol_key": vol_key}
        if rp != os.path.realpath(backing) or not os.path.isdir(backing):
            return {"ok": False, "error": "external symlink refused", "src": src, "target": rp}
        actual = backing  # 已回退到物理 backing 的托管软链
    else:
        actual = src
    if not os.path.isdir(actual):
        return {"ok": False, "error": "source missing", "src": actual}
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    if os.path.isdir(dest) and os.listdir(dest):
        return {"ok": False, "error": "destination not empty", "dest": dest}
    os.makedirs(dest, exist_ok=True)
    for entry in os.listdir(actual):
        _merge_move(os.path.join(actual, entry), os.path.join(dest, entry))
    if os.path.isdir(actual) and not os.listdir(actual):
        try:
            os.rmdir(actual)
        except OSError:
            pass
    _relink(src, dest)
    entry = {"src": src, "dest": dest, "vol_key": vol_key, "app_key": t.get("app") or vol_key,
             "name": t.get("name") or tkey, "size_mib": round(_tree_mib(dest), 2),
             "borrowed_from": None, "ts": int(time.time())}
    idx["targets"][tkey] = entry
    save_index(idx)
    return {"ok": True, "src": src, "dest": dest, "vol_key": vol_key, "size_mib": entry["size_mib"]}


def migrate_target(t, vol_key, idx=None, src_override=None):
    """把单个目标目录迁移到程序专有卷，并把原路径替换成指向该卷的软链。"""
    idx = idx if idx is not None else load_index()
    rec = idx["volumes"].get(vol_key)
    if not rec or rec.get("status") != "active" or not is_mounted(rec["mount"]):
        return {"ok": False, "error": "volume not active", "vol_key": vol_key}
    dest = os.path.join(rec["mount"], str(t["key"]))
    return _do_migrate(t, vol_key, dest, idx, src_override=src_override)


def borrow_target(t, donor_key, idx=None, src_override=None):
    """专有卷空间不足时临时借用其它卷的空闲空间，并在索引中标记来源。"""
    idx = idx if idx is not None else load_index()
    rec = idx["volumes"].get(donor_key)
    if not rec or rec.get("status") != "active" or not is_mounted(rec["mount"]):
        return {"ok": False, "error": "donor volume not active", "donor": donor_key}
    tkey = str(t["key"])
    existing = idx["targets"].get(tkey) or {}
    if existing.get("borrowed_from"):
        return {"ok": False, "error": "already borrowed", "donor": existing["borrowed_from"]}
    app_key = safe_key(t.get("app") or existing.get("app_key") or "app")
    dest = os.path.join(rec["mount"], "_borrow", app_key, tkey)
    r = _do_migrate(t, donor_key, dest, idx, src_override=src_override)
    if not r.get("ok"):
        return r
    e = idx["targets"][tkey]
    e["borrowed_from"] = donor_key
    e["owner_key"] = existing.get("owner_key") or safe_key(t.get("app") or donor_key)
    save_index(idx)
    return {"ok": True, "src": e["src"], "dest": dest, "borrowed_from": donor_key,
            "size_mib": e["size_mib"]}


def return_borrowed(tkey, idx=None):
    """目标专有卷就绪后，把借用的目录搬回对应项目专有卷，清除借用标记。"""
    idx = idx if idx is not None else load_index()
    e = idx["targets"].get(tkey)
    if not e:
        return {"ok": False, "error": "unknown target", "key": tkey}
    if not e.get("borrowed_from"):
        return {"ok": True, "already_owned": True}
    owner = e.get("owner_key") or e.get("app_key")
    rec = idx["volumes"].get(owner)
    if not rec or rec.get("status") != "active" or not is_mounted(rec["mount"]):
        return {"ok": False, "error": "owner volume not ready", "owner": owner}
    need = e.get("size_mib", 0)
    if free_mib(rec["mount"]) < need + 4:
        return {"ok": False, "error": "owner volume lacks space", "need_mib": need,
                "free_mib": round(free_mib(rec["mount"]), 2)}
    dest = os.path.join(rec["mount"], tkey)
    os.makedirs(dest, exist_ok=True)
    for entry in os.listdir(e["dest"]):
        _merge_move(os.path.join(e["dest"], entry), os.path.join(dest, entry))
    try:
        shutil.rmtree(os.path.dirname(e["dest"]))  # 清理 _borrow/<app> 空壳
    except OSError:
        pass
    _relink(e["src"], dest)
    e.update({"dest": dest, "vol_key": owner, "borrowed_from": None,
              "size_mib": round(_tree_mib(dest), 2), "ts": int(time.time())})
    save_index(idx)
    return {"ok": True, "src": e["src"], "dest": dest, "vol_key": owner}


def allocate_plan(items, volumes, reserve_mib=16):
    """索引式调度：优先放入专有卷，不足时选剩余空间最大的卷临时借用。

    items: [{key, app_key, size_mib}]
    volumes: {key: free_mib}
    返回 {key: {vol_key, borrowed_from, size_mib}}
    """
    free = {k: max(0.0, float(v)) for k, v in volumes.items()}
    out = {}
    for it in sorted(items, key=lambda x: -float(x.get("size_mib", 0))):
        key = str(it["key"])
        app = str(it.get("app_key") or key)
        need = float(it.get("size_mib") or 0)
        own = app if app in free else key
        if own in free and free[own] >= need + reserve_mib:
            free[own] -= need
            out[key] = {"vol_key": own, "borrowed_from": None, "size_mib": need}
            continue
        donors = [(v, k) for k, v in free.items() if k != own and v >= need + reserve_mib]
        if donors:
            _, donor = max(donors)
            free[donor] -= need
            out[key] = {"vol_key": donor, "borrowed_from": donor, "size_mib": need}
            continue
        out[key] = {"vol_key": None, "borrowed_from": None, "size_mib": need, "deferred": True}
    return out


def resize_volume(key, new_size_mib, idx=None):
    """独立卷在线扩容：新建大卷 → 全量迁移 → 切软链 → 卸载旧卷 → 归还原 key。"""
    idx = idx if idx is not None else load_index()
    old = idx["volumes"].get(key)
    if not old or old.get("status") != "active" or not is_mounted(old["mount"]):
        return {"ok": False, "error": "volume not active", "key": key}
    tmp_key = safe_key(key) + "__resize"
    r = create_volume(tmp_key, new_size_mib, idx)
    if not r.get("ok"):
        return r
    new = idx["volumes"].pop(tmp_key)
    old_mnt, new_mnt = old["mount"], new["mount"]
    for entry in os.listdir(old_mnt):
        if entry in (".DS_Store", ".Trashes", ".fseventsd"):
            continue
        _merge_move(os.path.join(old_mnt, entry), os.path.join(new_mnt, entry))
    # 卸载旧卷并让新卷接管原挂载点：已有软链无需改写，原路径即指向新容量
    detach_volume(key, idx, force=True)
    _run(["/sbin/umount", new_mnt], timeout=15)
    try:
        os.rmdir(old_mnt)
        os.rename(new_mnt, old_mnt)
    except OSError as e:
        return {"ok": False, "error": "mount point swap failed: %s" % e}
    rc, _, err = _run(["/sbin/mount", "-t", "hfs", "-o", "nobrowse,noowners", new["dev"], old_mnt], timeout=15)
    if rc != 0 and not is_mounted(old_mnt):
        return {"ok": False, "error": "remount failed: %s" % err}
    idx["volumes"].pop(key, None)
    new["key"] = key
    new["mount"] = old_mnt
    idx["volumes"][key] = new
    save_index(idx)
    return {"ok": True, "volume": new, "old_size_mib": old["size_mib"]}


def linked_partition(src, idx=None):
    """判断 src 是否为索引托管的独立卷软链，返回目标路径；否则返回空串。"""
    if not os.path.islink(src):
        return ""
    idx = idx if idx is not None else load_index()
    dest = os.readlink(src)
    for e in idx["targets"].values():
        if e.get("src") == src and e.get("dest") == dest:
            rec = idx["volumes"].get(e.get("vol_key") or "")
            if rec and rec.get("status") == "active" and is_mounted(rec["mount"]):
                return dest
    return ""


def adopt_from_shared(t, vol_key, shared_ram, idx=None):
    """把已在共享卷的目标平滑转入独立小卷：先 rsync 到 backing，再切链到独立卷。"""
    idx = idx if idx is not None else load_index()
    src = t["src"]
    if not (os.path.islink(src) and os.path.realpath(src) == os.path.realpath(shared_ram)):
        return {"ok": False, "error": "not linked to shared volume", "src": src}
    rec = idx["volumes"].get(vol_key)
    if not rec or rec.get("status") != "active" or not is_mounted(rec["mount"]):
        return {"ok": False, "error": "partition volume not active", "vol_key": vol_key}
    back = t.get("backing") or os.path.join(BACK_ROOT, str(t["key"]))
    os.makedirs(back, exist_ok=True)
    if os.path.isdir(shared_ram):
        try:
            shutil.copytree(shared_ram, back, dirs_exist_ok=True, symlinks=True)
        except OSError as e:
            return {"ok": False, "error": "backing flush failed: %s" % e}
    os.unlink(src)
    os.symlink(back, src)
    r = migrate_target(t, vol_key, idx=idx)
    if r.get("ok"):
        idx["volumes"][vol_key]["app"] = t.get("app") or vol_key
        save_index(idx)
    return r


def reconcile(idx=None, reserve_mib=16):
    """智能归还：专有卷就绪（创建/扩容/腾出）后，把借用的内容自动搬回对应项目专有卷。"""
    idx = idx if idx is not None else load_index()
    returned = []
    for tkey, e in list(idx["targets"].items()):
        if not e.get("borrowed_from"):
            continue
        owner = e.get("owner_key") or e.get("app_key")
        rec = idx["volumes"].get(owner)
        if not rec or rec.get("status") != "active" or not is_mounted(rec["mount"]):
            continue
        if free_mib(rec["mount"]) < e.get("size_mib", 0) + reserve_mib:
            continue
        if return_borrowed(tkey, idx).get("ok"):
            returned.append(tkey)
    return {"ok": True, "returned": returned,
            "borrowed": [k for k, t in idx["targets"].items() if t.get("borrowed_from")]}


def status(idx=None):
    idx = idx if idx is not None else load_index()
    vols = {}
    for k, v in idx["volumes"].items():
        mnt = v["mount"]
        vols[k] = {"size_mib": v["size_mib"], "mounted": is_mounted(mnt),
                   "free_mib": round(free_mib(mnt), 2), "used_mib": round(v["size_mib"] - free_mib(mnt), 2)}
    borrowed = [k for k, t in idx["targets"].items() if t.get("borrowed_from")]
    return {"volumes": vols, "targets": len(idx["targets"]), "borrowed": borrowed}


def main():
    p = argparse.ArgumentParser(description="每程序独立内存盘分区与借用调度")
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create"); c.add_argument("--key", required=True); c.add_argument("--size", type=int, required=True)
    d = sub.add_parser("detach"); d.add_argument("--key", required=True); d.add_argument("--force", action="store_true")
    m = sub.add_parser("migrate"); m.add_argument("--key", required=True); m.add_argument("--vol", required=True)
    m.add_argument("--src", required=True); m.add_argument("--backing", default=""); m.add_argument("--app", default="")
    b = sub.add_parser("borrow"); b.add_argument("--key", required=True); b.add_argument("--donor", required=True)
    b.add_argument("--src", required=True); b.add_argument("--app", default=""); b.add_argument("--backing", default="")
    ad = sub.add_parser("adopt"); ad.add_argument("--key", required=True); ad.add_argument("--vol", required=True)
    ad.add_argument("--src", required=True); ad.add_argument("--shared", required=True)
    ad.add_argument("--backing", default=""); ad.add_argument("--app", default="")
    r = sub.add_parser("return"); r.add_argument("--key", required=True)
    g = sub.add_parser("resize"); g.add_argument("--key", required=True); g.add_argument("--size", type=int, required=True)
    sub.add_parser("reconcile")
    sub.add_parser("status")
    a = p.parse_args()
    idx = load_index()
    if a.cmd == "create":
        res = create_volume(a.key, a.size, idx)
    elif a.cmd == "detach":
        res = detach_volume(a.key, idx, force=a.force)
    elif a.cmd == "migrate":
        res = migrate_target({"key": a.key, "src": a.src, "backing": a.backing, "app": a.app}, a.vol, idx)
    elif a.cmd == "borrow":
        res = borrow_target({"key": a.key, "src": a.src, "backing": a.backing, "app": a.app}, a.donor, idx)
    elif a.cmd == "adopt":
        res = adopt_from_shared({"key": a.key, "src": a.src, "backing": a.backing, "app": a.app},
                                a.vol, a.shared, idx)
    elif a.cmd == "return":
        res = return_borrowed(a.key, idx)
    elif a.cmd == "resize":
        res = resize_volume(a.key, a.size, idx)
    elif a.cmd == "reconcile":
        res = reconcile(idx)
    else:
        res = status(idx)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
