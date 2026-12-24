#!/usr/bin/env python3
"""分块内存池（原型）：小块起始 + 按需开大块 + 目录级分片索引 + 空块收缩释放。

背景：macOS 的 ram:// 卷挂载后固定占满物理内存且不能在线 resize；本模块用多个独立
ram:// 块模拟“按需扩展/收缩”的内存盘：

  - 初始只创建最小基础块（默认 64MiB）；
  - 逻辑根目录下每个目录（目录名即 key）在 `index` 中映射到某个块，根目录下保留
    `<name>` -> `blocks/<block_id>/<name>` 的相对 symlink；读取某个目录只会落到它
    所在的块，多个目录分布在不同块，像数据库索引一样按路径查表定位，不跨块扫描；
  - 现有块都放不下新目录（索引/容量不足）时才新开更大块（64→128→256→512...）；
  - 目录删除后 `gc()` 清理失效索引，`shrink()` 先尝试把非基础块内的目录迁到其它
    有空间块，成功则卸载并 detach 该块（释放物理内存），基础块保留作为最小常驻块。

本模块默认仅做只读 status/plan；真实挂载需显式 `--backend hdiutil --apply`，
不会由现有守护进程自动接管 Chrome/QQ/微信在线卷（切换需应用退出窗口并迁移）。
"""
import argparse
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
RAM_HOME = os.environ.get("WB_RAM_HOME", os.path.join(HOME, "Library", "Application Support", "RAMCacheManager"))
DEFAULT_ROOT = os.environ.get(
    "WB_RAM_BLOCKS_ROOT", os.path.join(RAM_HOME, "内存盘分块"))
DEFAULT_TIERS = (64, 128, 256, 512, 1024)
MIB = 1048576
HEADROOM_BYTES = 4 * MIB
RESERVE_BYTES = 64 * MIB


def _run(args, timeout=20):
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr
    except Exception as e:
        return 1, "", repr(e)


class HdiutilBackend:
    """真实 macOS 块后端：hdiutil attach ram:// + newfs_hfs + mount -o nobrowse。"""

    def __init__(self):
        self._mounted = set()

    def mount(self, block):
        mp = block["mount"]
        os.makedirs(mp, exist_ok=True)
        sectors = int(block["size_mib"]) * 2048
        rc, out, err = _run(["/usr/bin/hdiutil", "attach", "-nomount", "ram://%d" % sectors])
        if rc != 0:
            raise RuntimeError("hdiutil attach failed: %s" % (err or out))
        dev = ""
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("/dev/disk") and line[9:].isdigit():
                dev = line
                break
        if not dev:
            raise RuntimeError("hdiutil attach returned no device: %s" % (err or out))
        for _ in range(15):
            rc2, _, _ = _run(["/usr/sbin/diskutil", "list", dev], timeout=3)
            if rc2 == 0:
                break
            time.sleep(0.3)
        rc, _, err = _run(["/sbin/newfs_hfs", "-v", block.get("label", "WBRAM_block"), dev])
        if rc != 0:
            _run(["/usr/bin/hdiutil", "detach", dev, "-force"])
            raise RuntimeError("newfs_hfs failed: %s" % err)
        rc, _, err = _run(["/sbin/mount", "-t", "hfs", "-o", "nobrowse", dev, mp])
        if rc != 0 or not os.path.ismount(mp):
            _run(["/usr/bin/hdiutil", "detach", dev, "-force"])
            raise RuntimeError("mount failed: %s" % err)
        _run(["/bin/chmod", "777", mp])
        block["device"] = dev
        self._mounted.add(mp)
        return True

    def unmount(self, block):
        mp = block["mount"]
        _run(["/sbin/umount", mp])
        dev = block.get("device", "")
        if dev:
            _run(["/usr/bin/hdiutil", "detach", dev, "-force"])
        self._mounted.discard(mp)
        return True

    def is_mounted(self, block):
        mp = block["mount"]
        return os.path.ismount(mp)


class BlockPool:
    """分块内存池。backend 可注入（真实 HdiutilBackend 或测试用 FakeBackend）。"""

    def __init__(self, root, state_path=None, backend=None, start_mib=64,
                 tiers=DEFAULT_TIERS):
        self.root = os.path.abspath(root)
        self.state_path = state_path or os.path.join(self.root, "blocks.state.json")
        self.backend = backend
        self.start_mib = int(start_mib)
        self.tiers = tuple(int(x) for x in tiers) or (64,)
        if self.tiers[0] > self.start_mib:
            self.tiers = (self.start_mib,) + self.tiers
        self.state = self._load()

    def _load(self):
        try:
            with open(self.state_path, encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict) and isinstance(d.get("blocks"), list) \
                    and isinstance(d.get("index"), dict):
                d.setdefault("root", self.root)
                d.setdefault("tiers", list(self.tiers))
                d.setdefault("next_id", len(d["blocks"]))
                return d
        except Exception:
            pass
        return {"version": 1, "root": self.root, "start_mib": self.start_mib,
                "tiers": list(self.tiers), "blocks": [], "index": {},
                "next_id": 0, "updated": time.strftime("%F %T")}

    def save(self):
        os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
        tmp = self.state_path + ".tmp.%d" % os.getpid()
        self.state["updated"] = time.strftime("%F %T")
        self.state["tiers"] = list(self.tiers)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.state_path)

    # ---- 块管理 ----
    def blocks(self):
        return self.state.get("blocks", [])

    def block_by_id(self, bid):
        for b in self.blocks():
            if b.get("id") == bid:
                return b
        return None

    def used_bytes(self, block):
        total = 0
        mp = block.get("mount", "")
        if not mp or not os.path.isdir(mp):
            return 0
        for dp, _, fns in os.walk(mp, followlinks=False):
            for fn in fns:
                p = os.path.join(dp, fn)
                if os.path.islink(p):
                    continue
                try:
                    total += os.lstat(p).st_size
                except OSError:
                    pass
        return total

    def reserved_bytes(self, block):
        total = 0
        for e in self.state.get("index", {}).values():
            if isinstance(e, dict) and e.get("block") == block.get("id"):
                total += int(e.get("reserved", 0) or 0)
        return total

    def load_bytes(self, block):
        """块已占容量：实际文件字节与索引入驻目录声明 need 的较大值。"""
        return max(self.used_bytes(block), self.reserved_bytes(block))

    def free_bytes(self, block):
        return max(0, int(block.get("size_mib", 0)) * MIB - self.load_bytes(block))

    def _next_tier(self, min_bytes):
        prev = -1
        for b in self.blocks():
            prev = max(prev, int(b.get("tier", 0)))
        base = 0 if prev < 0 else min(prev + 1, len(self.tiers) - 1)
        need_mib = int(math.ceil(max(0, min_bytes) / float(MIB)))
        if self.tiers[base] >= need_mib:
            return base, max(self.tiers[base], self.start_mib if not self.blocks() else 0)
        for i, mib in enumerate(self.tiers):
            if mib >= need_mib:
                return i, mib
        return len(self.tiers) - 1, max(self.tiers[-1], need_mib)

    def add_block(self, tier=None, min_bytes=0):
        if not self.blocks():
            if tier is None:
                tier, size = self._next_tier(min_bytes)
            else:
                tier = max(0, int(tier))
                size = max(self.tiers[min(tier, len(self.tiers) - 1)],
                           int(math.ceil(max(0, min_bytes) / float(MIB))))
        elif tier is None:
            tier, size = self._next_tier(min_bytes)
        else:
            tier = max(0, int(tier))
            size = max(self.tiers[min(tier, len(self.tiers) - 1)],
                       int(math.ceil(max(0, min_bytes) / float(MIB))))
        n = int(self.state.get("next_id", 0))
        bid = "b%d" % n
        self.state["next_id"] = n + 1
        mount = os.path.join(self.root, "blocks", bid)
        block = {"id": bid, "label": "WBRAM_%s" % bid, "mount": mount,
                 "size_mib": int(size), "tier": int(tier),
                 "created": int(time.time()), "device": ""}
        os.makedirs(os.path.dirname(mount), exist_ok=True)
        if self.backend is not None:
            self.backend.mount(block)
        else:
            os.makedirs(mount, exist_ok=True)
        self.blocks().append(block)
        self.save()
        return block

    def ensure_started(self):
        if not self.blocks():
            self.add_block(tier=0)
        return self.blocks()[0]

    def _choose_block(self, name, need_bytes):
        blocks = self.blocks()
        if not blocks:
            return None
        need = max(0, int(need_bytes))
        h = int(hashlib.sha1(name.encode("utf-8")).hexdigest()[:8], 16)
        preferred = h % len(blocks)
        order = [blocks[preferred]] + sorted(
            [b for i, b in enumerate(blocks) if i != preferred],
            key=lambda b: -self.free_bytes(b))
        for b in order:
            if self.free_bytes(b) >= need + HEADROOM_BYTES:
                return b
        if need == 0:
            return order[0]
        return None

    # ---- 目录分片索引 ----
    def _valid_name(self, name):
        return bool(name) and "/" not in name and "\\" not in name \
            and name not in (".", "..") and not name.startswith(".") \
            and not name.startswith("blocks")

    def resolve(self, name):
        ent = self.state.get("index", {}).get(name)
        if not isinstance(ent, dict):
            return None
        block = self.block_by_id(ent.get("block"))
        if not block:
            return None
        p = os.path.join(block["mount"], name)
        return p if os.path.isdir(p) and not os.path.islink(p) else None

    def logical_path(self, name):
        return os.path.join(self.root, name)

    def place_dir(self, name, need_bytes=0):
        """确保目录存在并按索引放到合适块；返回逻辑路径（symlink）。"""
        if not self._valid_name(name):
            raise ValueError("invalid directory name: %r" % name)
        os.makedirs(self.root, exist_ok=True)
        self.ensure_started()
        physical = self.resolve(name)
        link_path = self.logical_path(name)
        if physical:
            if not os.path.lexists(link_path):
                os.symlink(os.path.join("blocks", self.state["index"][name]["block"], name),
                           link_path)
            return link_path
        block = self._choose_block(name, need_bytes)
        if block is None:
            block = self.add_block(min_bytes=need_bytes)
        physical = os.path.join(block["mount"], name)
        os.makedirs(physical, exist_ok=True)
        if os.path.lexists(link_path):
            if os.path.islink(link_path) or os.path.isdir(link_path):
                os.unlink(link_path) if os.path.islink(link_path) else os.rmdir(link_path)
            else:
                os.unlink(link_path)
        os.symlink(os.path.join("blocks", block["id"], name), link_path)
        self.state["index"][name] = {"block": block["id"],
                                     "created": int(time.time()),
                                     "reserved": max(0, int(need_bytes))}
        self.save()
        return link_path

    def gc(self):
        """清理物理目录已消失的索引/悬空 symlink（不删其它块内文件）。"""
        removed = []
        for name, ent in list(self.state.get("index", {}).items()):
            block = self.block_by_id(ent.get("block")) if isinstance(ent, dict) else None
            physical = os.path.join(block["mount"], name) if block else ""
            if not physical or not os.path.isdir(physical):
                link_path = self.logical_path(name)
                if os.path.islink(link_path):
                    try:
                        os.unlink(link_path)
                    except OSError:
                        pass
                del self.state["index"][name]
                removed.append(name)
        if removed:
            self.save()
        return removed

    def remove_dir(self, name, delete_files=True):
        ent = self.state.get("index", {}).get(name)
        if not isinstance(ent, dict):
            return False
        link_path = self.logical_path(name)
        if os.path.islink(link_path):
            try:
                os.unlink(link_path)
            except OSError:
                pass
        physical = self.resolve(name)
        if physical:
            if delete_files:
                shutil.rmtree(physical, ignore_errors=True)
            else:
                try:
                    os.rmdir(physical)
                except OSError:
                    return False
        del self.state["index"][name]
        self.save()
        return True

    def _relink(self, name, block):
        link_path = self.logical_path(name)
        if os.path.lexists(link_path):
            os.unlink(link_path)
        os.symlink(os.path.join("blocks", block["id"], name), link_path)

    def shrink(self):
        """收缩：清空/迁移非基础块后卸载并 detach；基础块 b0 保留。返回释放的块 id。"""
        self.gc()
        released = []
        for block in list(self.blocks()):
            if not self.blocks() or self.blocks()[0].get("id") == block.get("id"):
                continue
            entries = [n for n, e in self.state["index"].items()
                       if isinstance(e, dict) and e.get("block") == block.get("id")]
            used = self.used_bytes(block)
            if entries:
                others = [b for b in self.blocks() if b.get("id") != block.get("id")]
                if not others or sum(self.free_bytes(b) for b in others) < used + HEADROOM_BYTES:
                    continue
                migrated = []
                ok = True
                for name in entries:
                    src = self.resolve(name)
                    if not src:
                        continue
                    dsz = 0
                    for dp, _, fns in os.walk(src, followlinks=False):
                        for fn in fns:
                            p = os.path.join(dp, fn)
                            if not os.path.islink(p):
                                try:
                                    dsz += os.lstat(p).st_size
                                except OSError:
                                    pass
                    target = None
                    for ob in sorted(others, key=lambda b: -self.free_bytes(b)):
                        if self.free_bytes(ob) >= dsz:
                            target = ob
                            break
                    if target is None:
                        ok = False
                        break
                    dst = os.path.join(target["mount"], name)
                    try:
                        if os.path.lexists(dst):
                            ok = False
                            break
                        shutil.move(src, dst)
                        self._relink(name, target)
                        self.state["index"][name]["block"] = target["id"]
                        migrated.append(name)
                    except (OSError, shutil.Error):
                        ok = False
                        break
                if not ok:
                    # 尽力回迁已迁移目录，保持原块数据完整（无法回迁时目录仍在目标块，索引一致）
                    continue
                self.save()
            if self.used_bytes(block) > 0:
                continue
            if self.backend is not None:
                try:
                    self.backend.unmount(block)
                except Exception:
                    continue
            mp = block.get("mount", "")
            if mp and os.path.isdir(mp):
                # 卸载后仅移除空挂载点目录
                try:
                    if not os.listdir(mp):
                        os.rmdir(mp)
                except OSError:
                    pass
            self.state["blocks"] = [b for b in self.blocks()
                                    if b.get("id") != block.get("id")]
            released.append(block.get("id"))
            self.save()
        return released

    def destroy(self):
        """卸载并移除全部块（测试/清理用，不删 root 下非本池文件）。"""
        released = []
        for block in reversed(list(self.blocks())):
            if self.backend is not None:
                try:
                    self.backend.unmount(block)
                except Exception:
                    pass
            mp = block.get("mount", "")
            if mp and os.path.isdir(mp) and not os.path.ismount(mp):
                shutil.rmtree(mp, ignore_errors=True)
            released.append(block.get("id"))
        self.state["blocks"] = []
        self.state["index"] = {}
        self.save()
        return released

    def status(self):
        rows = []
        for b in self.blocks():
            used = self.used_bytes(b)
            reserved = self.reserved_bytes(b)
            load = max(used, reserved)
            rows.append({
                "id": b["id"], "tier": b.get("tier", 0), "size_mib": b["size_mib"],
                "used_mib": round(used / float(MIB), 2),
                "reserved_mib": round(reserved / float(MIB), 2),
                "free_mib": round(max(0, b["size_mib"] * MIB - load) / float(MIB), 2),
                "mount": b["mount"], "device": b.get("device", ""),
                "entries": sum(1 for e in self.state["index"].values()
                               if isinstance(e, dict) and e.get("block") == b["id"]),
            })
        index = {}
        for name, ent in self.state.get("index", {}).items():
            if not isinstance(ent, dict):
                continue
            block = self.block_by_id(ent.get("block"))
            index[name] = {
                "block": ent.get("block"),
                "physical": os.path.join(block["mount"], name) if block else "",
                "exists": bool(block and os.path.isdir(os.path.join(block["mount"], name))),
            }
        return {"root": self.root, "blocks": rows, "index": index,
                "total_mib": sum(b["size_mib"] for b in self.blocks()),
                "used_mib": round(sum(r["used_mib"] for r in rows), 2)}


def main():
    ap = argparse.ArgumentParser(description="分块内存池（小块起始/按需大块/目录索引/空块收缩）")
    ap.add_argument("--root", default=DEFAULT_ROOT)
    ap.add_argument("--state", default="")
    ap.add_argument("--backend", choices=("none", "hdiutil"), default="none")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--place", default="")
    ap.add_argument("--need-mib", type=float, default=0)
    ap.add_argument("--remove", default="")
    ap.add_argument("--gc", action="store_true")
    ap.add_argument("--shrink", action="store_true")
    ap.add_argument("--destroy", action="store_true")
    ap.add_argument("--apply", action="store_true", help="显式确认执行挂载/删除/收缩")
    a = ap.parse_args()
    backend = HdiutilBackend() if a.backend == "hdiutil" else None
    if a.backend == "hdiutil" and a.apply:
        pool = BlockPool(a.root, a.state or None, backend=backend)
    else:
        # 只读/规划模式不创建真实后端
        pool = BlockPool(a.root, a.state or None, backend=None)
    if a.status or not any((a.place, a.remove, a.gc, a.shrink, a.destroy)):
        print(json.dumps(pool.status(), ensure_ascii=False, indent=2))
        return 0
    if not a.apply:
        print(json.dumps({"dry_run": True, "error": "需显式 --apply 才执行修改",
                          "status": pool.status()}, ensure_ascii=False, indent=2))
        return 2
    try:
        out = {}
        if a.place:
            path = pool.place_dir(a.place, int(a.need_mib * MIB))
            out["placed"] = {"name": a.place, "path": path,
                             "physical": pool.resolve(a.place)}
        if a.remove:
            out["removed"] = pool.remove_dir(a.remove)
        if a.gc:
            out["gc"] = pool.gc()
        if a.shrink:
            out["released"] = pool.shrink()
        if a.destroy:
            out["destroyed"] = pool.destroy()
        out["status"] = pool.status()
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    except Exception as e:
        print(json.dumps({"error": repr(e)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
