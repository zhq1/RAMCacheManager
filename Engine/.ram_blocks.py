#!/usr/bin/env python3
"""分块内存池（原型）：小块起始 + 按需开大块 + 目录级分片索引 + 空块收缩释放。

背景：macOS 的 ram:// 卷挂载后固定占满物理内存且不能在线 resize；本模块用多个独立
ram:// 块模拟“按需扩展/收缩”的内存盘：

  - 初始只创建最小基础块（默认 64MiB）；
  - 逻辑根目录下每个目录（目录名即 key）在 `index` 中映射到某个块，根目录下保留
    `<name>` -> `blocks/<block_id>/<name>` 的相对 symlink；读取某个目录只会落到它
    所在的块，多个目录分布在不同块，像数据库索引一样按路径查表定位，不跨块扫描；
  - 现有块都放不下新目录（索引/容量不足）时，先“借用”：把某个块内的目录迁到其它
    已有块的空闲区（并行利用既有块剩余空间），腾出足够空间后再放入，仍不够才新开
    更大块（64→128→256→512...）；避免“稍微不够就新增块”造成物理内存白占；
  - 目录删除后 `gc()` 清理失效索引，`shrink()` 先尝试把非基础块内的目录迁到其它
    有空间块，成功则卸载并 detach 该块（释放物理内存），基础块保留作为最小常驻块。

本模块默认仅做只读 status/plan；真实挂载需显式 `--backend hdiutil --apply`，
不会由现有守护进程自动接管 Chrome/QQ/微信在线卷（切换需应用退出窗口并迁移）。
"""
import argparse
import hashlib
import importlib.util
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
                 tiers=DEFAULT_TIERS, guard=None, max_total_mib=None):
        self.root = os.path.abspath(root)
        self.state_path = state_path or os.path.join(self.root, "blocks.state.json")
        self.backend = backend
        self.start_mib = int(start_mib)
        self.tiers = tuple(int(x) for x in tiers) or (64,)
        if self.tiers[0] > self.start_mib:
            self.tiers = (self.start_mib,) + self.tiers
        # 真实块后端默认启用内存防线；测试 FakeBackend 默认关闭，可显式 guard=True 并注入环境变量
        self.guard = isinstance(backend, HdiutilBackend) if guard is None else bool(guard)
        self.max_total_mib = int(max_total_mib) if max_total_mib else None
        self.state = self._load()
        self.state.setdefault("spills", [])
        self.state.setdefault("memory_refused", 0)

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
                "spills": [], "memory_refused": 0,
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

    def actual_free_bytes(self, block):
        """按真实占用（不含 reserved 预估）计算的剩余空间，用于迁移/腾挪决策。"""
        return max(0, int(block.get("size_mib", 0)) * MIB - self.used_bytes(block))

    def _memory_check(self, add_mib):
        """新增块前检查：总上限 + 内存/swap 防线；拒绝返回 (False, reason)。"""
        total_now = sum(int(b.get("size_mib", 0)) for b in self.blocks())
        if self.max_total_mib and total_now + add_mib > self.max_total_mib:
            return False, ("超出分块池总上限 %d MiB（当前 %d + 新增 %d）"
                           % (self.max_total_mib, total_now, add_mib))
        if not self.guard:
            return True, ""
        try:
            spec = importlib.util.spec_from_file_location(
                "wb_ram_memguard", os.path.join(HERE, ".ram_memguard.py"))
            mg = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mg)
            ok, info = mg.allow_grow(add_mib)
            if not ok:
                return False, info.get("reason") or "内存压力过高，拒绝新增内存盘块"
        except Exception as e:
            # 守护模块不可读时保守放行极小扩容，但不允许大额新增
            if add_mib > 512:
                return False, "内存防线不可用（%s），拒绝大额新增 %d MiB" % (e, add_mib)
        return True, ""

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
        ok, why = self._memory_check(size)
        if not ok:
            self.state["memory_refused"] = int(self.state.get("memory_refused", 0)) + 1
            self.state["last_refused"] = {"at": int(time.time()), "mib": int(size),
                                          "reason": why}
            self.save()
            raise MemoryError(why)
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

    def _entries_of(self, block):
        return [n for n, e in self.state.get("index", {}).items()
                if isinstance(e, dict) and e.get("block") == block.get("id")]

    def _dir_bytes(self, path):
        total = 0
        for dp, _, fns in os.walk(path, followlinks=False):
            for fn in fns:
                p = os.path.join(dp, fn)
                if os.path.islink(p):
                    continue
                try:
                    total += os.lstat(p).st_size
                except OSError:
                    pass
        return total

    def free_total_bytes(self):
        return sum(self.free_bytes(b) for b in self.blocks())

    # ---- 跨块弹性借用（文件/子目录级溢出 + 绝对软链）----
    def _spill_candidates(self, entry_dir):
        """列出某顶层目录内可迁移的非软链子项，按体积降序（子目录优先整体搬）。"""
        out = []
        for dp, dns, fns in os.walk(entry_dir, followlinks=False):
            # 不进入软链目录
            dns[:] = [d for d in dns if not os.path.islink(os.path.join(dp, d))]
            for d in list(dns):
                p = os.path.join(dp, d)
                out.append((p, True, self._dir_bytes(p)))
            for fn in fns:
                p = os.path.join(dp, fn)
                if os.path.islink(p):
                    continue
                try:
                    out.append((p, False, os.lstat(p).st_size))
                except OSError:
                    pass
        out.sort(key=lambda x: -x[2])
        return out

    def _pick_spill_target(self, size, exclude_ids):
        for ob in sorted(self.blocks(), key=lambda b: -self.actual_free_bytes(b)):
            if ob.get("id") in exclude_ids:
                continue
            if self.actual_free_bytes(ob) >= size:
                return ob
        return None

    def _spill_one(self, name, src_path, size, dst_block, src_block):
        """把 entry 内的一项搬到 dst_block 的 __spill__ 区，并在原位置留绝对软链。"""
        digest = hashlib.sha1(name.encode("utf-8")).hexdigest()[:10]
        rel = os.path.relpath(src_path, os.path.join(src_block["mount"], name))
        dst_rel = os.path.join("__spill__", digest, rel)
        dst = os.path.join(dst_block["mount"], dst_rel)
        if os.path.lexists(dst):
            return False
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.move(src_path, dst)
        os.symlink(dst, src_path)
        rec = {"entry": name, "src_block": src_block["id"], "rel": rel,
               "dst_block": dst_block["id"], "dst_rel": dst_rel,
               "bytes": int(size), "at": int(time.time())}
        self.state.setdefault("spills", []).append(rec)
        ent = self.state.get("index", {}).get(name)
        if isinstance(ent, dict):
            ent["reserved"] = max(0, int(ent.get("reserved", 0) or 0) - int(size))
        return True

    def _spill_from_block(self, block, need_free_bytes, only_entry=None):
        """从 block 内顶层目录的子项搬出到其它块空闲区，直到该块真实空闲 >= need_free_bytes。"""
        need = int(need_free_bytes)
        if self.actual_free_bytes(block) >= need:
            return 0
        freed = 0
        names = [only_entry] if only_entry else self._entries_of(block)
        names = sorted(names, key=lambda n: -self._entry_bytes_on_block(n, block))
        for name in names:
            if self.actual_free_bytes(block) >= need:
                break
            src_root = self.resolve(name)
            if not src_root or not os.path.isdir(src_root):
                continue
            for p, is_dir, sz in self._spill_candidates(src_root):
                if self.actual_free_bytes(block) >= need:
                    break
                if sz <= 0 or not (os.path.lexists(p)) or os.path.islink(p):
                    continue
                target = self._pick_spill_target(sz, {block.get("id")})
                if target is None:
                    continue
                try:
                    if self._spill_one(name, p, sz, target, block):
                        freed += sz
                except (OSError, shutil.Error):
                    continue
        if freed:
            self.save()
        return freed

    def _entry_bytes_on_block(self, name, block):
        p = os.path.join(block.get("mount", ""), name)
        if not os.path.isdir(p):
            return 0
        return self._dir_bytes(p)

    def _relocate_spills_out(self, block):
        """把别的块寄存在 block.__spill__ 的数据迁去其它块，并改回原软链。"""
        moved = []
        for rec in list(self.state.get("spills", [])):
            if rec.get("dst_block") != block.get("id"):
                continue
            sz = int(rec.get("bytes", 0) or 0)
            target = self._pick_spill_target(sz, {block.get("id")})
            if target is None:
                return False
            src_block = self.block_by_id(rec.get("src_block"))
            entry = rec.get("entry", "")
            old = os.path.join(block["mount"], rec.get("dst_rel", ""))
            if not os.path.lexists(old):
                # 数据已不存在：清理记录和悬空软链
                if src_block:
                    link = os.path.join(src_block["mount"], entry, rec.get("rel", ""))
                    if os.path.islink(link):
                        try:
                            os.unlink(link)
                        except OSError:
                            pass
                self.state["spills"].remove(rec)
                continue
            digest = hashlib.sha1(entry.encode("utf-8")).hexdigest()[:10]
            new_rel = os.path.join("__spill__", digest, rec.get("rel", ""))
            new_dst = os.path.join(target["mount"], new_rel)
            if os.path.lexists(new_dst):
                return False
            os.makedirs(os.path.dirname(new_dst), exist_ok=True)
            shutil.move(old, new_dst)
            rec["dst_block"] = target["id"]
            rec["dst_rel"] = new_rel
            if src_block:
                link = os.path.join(src_block["mount"], entry, rec.get("rel", ""))
                if os.path.islink(link):
                    os.unlink(link)
                    os.symlink(new_dst, link)
            moved.append(rec)
        self.save()
        return True

    def grow(self, name, extra_bytes):
        """运行中为某逻辑目录追加容量：优先借用其它块空闲区，不新增块。"""
        ent = self.state.get("index", {}).get(name)
        if not isinstance(ent, dict):
            raise KeyError(name)
        block = self.block_by_id(ent.get("block"))
        if not block:
            return {"ok": False, "error": "block missing"}
        need = int(extra_bytes)
        if self.actual_free_bytes(block) >= need + HEADROOM_BYTES:
            return {"ok": True, "borrowed_mib": 0.0, "added_block": False,
                    "block": block["id"]}
        # 先尝试整目录腾挪其它块（不新开块）
        target = self.rebalance_for(need)
        if target is None:
            # 再尝试从 block 内子项溢出借用
            self._spill_from_block(block, need + HEADROOM_BYTES)
        free_now = self.actual_free_bytes(block)
        return {"ok": free_now >= need, "borrowed_mib": round(
            max(0, free_now) / float(MIB), 2), "added_block": False,
            "block": block["id"], "free_mib": round(free_now / float(MIB), 2)}

    def rebalance_for(self, need_bytes):
        """借用已有块剩余空间：把某块的目录迁往其它块空闲区以腾出单块容量。

        仅在“某块现有空闲 + 其它块现有空闲”足够容纳 need+HEADROOM 时迁移；
        不新开块。成功返回腾出后的目标块，失败返回 None（由调用方决定是否新开块）。
        """
        need = max(0, int(need_bytes)) + HEADROOM_BYTES
        blocks = self.blocks()
        if not blocks:
            return None
        for b in sorted(blocks, key=lambda x: -self.free_bytes(x)):
            if self.free_bytes(b) >= need:
                return b
        # 总空闲都不够 -> 无论怎么腾挪也放不下，直接放弃借用以免无效搬移
        if self.free_total_bytes() < need:
            return None
        for target in sorted(blocks, key=lambda x: -self.free_bytes(x)):
            others = [b for b in blocks if b.get("id") != target.get("id")]
            if not others:
                continue
            deficit = need - self.free_bytes(target)
            if sum(self.free_bytes(b) for b in others) < deficit:
                continue
            moved = []
            for name in self._entries_of(target):
                if deficit <= 0:
                    break
                src = self.resolve(name)
                if not src:
                    continue
                reserved = int(self.state["index"][name].get("reserved", 0) or 0)
                sz = max(self._dir_bytes(src), reserved)
                if sz <= 0:
                    continue
                dst_block = next(
                    (b for b in sorted(others, key=lambda x: -self.free_bytes(x))
                     if self.free_bytes(b) >= sz), None)
                if dst_block is None:
                    continue
                dst = os.path.join(dst_block["mount"], name)
                if os.path.lexists(dst):
                    continue
                try:
                    shutil.move(src, dst)
                    self._relink(name, dst_block)
                    self.state["index"][name]["block"] = dst_block["id"]
                    moved.append(name)
                    deficit -= sz
                except (OSError, shutil.Error):
                    break
            if moved:
                self.save()
            if self.free_bytes(target) < need:
                # 整目录搬不走时，按子目录/文件级溢出继续借用其它块剩余空间（软链回原路径）
                self._spill_from_block(target, need)
            if self.free_bytes(target) >= need:
                return target
        return None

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
            # 先借用已有块剩余空间（迁移腾挪），仍不够才新开块
            block = self.rebalance_for(need_bytes)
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

    def _drain_block(self, block):
        """把 block 上的目录/寄存数据迁走（必要时子项溢出软链），成功腾空返回 True。"""
        self.gc()
        others = [b for b in self.blocks() if b.get("id") != block.get("id")]
        if not others:
            return False
        # 先搬走寄存在本块的 __spill__ 数据（改写原块软链指向新块）
        if any(r.get("dst_block") == block.get("id") for r in self.state.get("spills", [])):
            if not self._relocate_spills_out(block):
                return False
        # 再处理属于本块的顶层目录
        for name in list(self._entries_of(block)):
            src = os.path.join(block["mount"], name)
            if not os.path.lexists(src):
                continue
            # 把目录内真实数据尽量溢出到其它块，直到剩下的壳能整体放进某个块
            want = max(0, self._dir_bytes(src))
            target = None
            for ob in sorted(others, key=lambda b: -self.actual_free_bytes(b)):
                if self.actual_free_bytes(ob) >= want + HEADROOM_BYTES and self.free_bytes(ob) >= min(want, 1):
                    target = ob
                    break
            if target is None:
                # 先在该块内直接溢出子项到其它块（不改顶层归属）
                self._spill_from_block(block, max(1, self.actual_free_bytes(block) + HEADROOM_BYTES + 1),
                                       only_entry=name)
                want = max(0, self._dir_bytes(src))
                for ob in sorted(others, key=lambda b: -self.actual_free_bytes(b)):
                    if self.actual_free_bytes(ob) >= want and want < block["size_mib"] * MIB:
                        target = ob
                        break
            if target is None:
                return False
            dst = os.path.join(target["mount"], name)
            if os.path.lexists(dst):
                return False
            try:
                shutil.move(src, dst)
            except (OSError, shutil.Error):
                return False
            self._relink(name, target)
            ent = self.state["index"][name]
            ent["block"] = target["id"]
            ent["reserved"] = max(0, min(int(ent.get("reserved", 0) or 0),
                                         target["size_mib"] * MIB))
            self.save()
        # 仍残留不可识别文件则拒绝卸载，避免丢数据
        try:
            leftover = os.listdir(block["mount"]) if os.path.isdir(block["mount"]) else []
        except OSError:
            leftover = ["?"]
        return not leftover

    def shrink(self):
        """收缩：迁移/溢出非基础块后卸载并 detach（释放物理内存）；基础块 b0 保留。"""
        self.gc()
        released = []
        for block in list(self.blocks()):
            if not self.blocks() or self.blocks()[0].get("id") == block.get("id"):
                continue
            if self.used_bytes(block) > 0 or self._entries_of(block) or any(
                    r.get("dst_block") == block.get("id") for r in self.state.get("spills", [])):
                if not self._drain_block(block):
                    continue
            if self.used_bytes(block) > 0:
                continue
            if self.backend is not None:
                try:
                    self.backend.unmount(block)
                except Exception:
                    continue
            mp = block.get("mount", "")
            if mp and os.path.isdir(mp):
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
                "used_mib": round(sum(r["used_mib"] for r in rows), 2),
                "free_total_mib": round(self.free_total_bytes() / float(MIB), 2)}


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
    argv = list(sys.argv[1:])
    if argv and argv[0] == "status":
        argv[0] = "--status"
    a = ap.parse_args(argv)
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
