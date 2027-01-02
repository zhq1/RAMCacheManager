//! 内存目录树（inode/目录/文件块映射），数据块全部落在 Store（显存或主机内存）。

use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex, RwLock, RwLockReadGuard, RwLockWriteGuard};
use std::time::{SystemTime, UNIX_EPOCH};

use crate::store::{ReadPiece, Slab, Store, WritePiece};

/// 写锁外执行的 GPU 补零任务（对应槽已由 plan 中的 SlotHandle 固定，避免写锁内提交 OpenCL）。
pub struct ZeroTask {
    pub slab: Arc<Slab>,
    pub byte_off: usize,
    pub len: usize,
}
use crate::xdr::{put_opaque, put_u32, put_u64};

pub type FTime = (u32, u32);

pub fn now_time() -> FTime {
    let d = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default();
    (d.as_secs() as u32, d.subsec_nanos())
}

fn pack_time(t: FTime) -> u64 {
    ((t.0 as u64) << 32) | (t.1 as u64)
}

fn unpack_time(v: u64) -> FTime {
    ((v >> 32) as u32, (v & 0xffff_ffff) as u32)
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Kind {
    File,
    Dir,
    Symlink,
}

impl Kind {
    pub fn ftype(self) -> u32 {
        match self {
            Kind::File => 1,
            Kind::Dir => 2,
            Kind::Symlink => 5,
        }
    }
}

pub struct Node {
    pub ino: u64,
    pub kind: Kind,
    pub mode: u32,
    pub uid: u32,
    pub gid: u32,
    /// 最近访问时间（打包 sec<<32|nsec）：读路径在共享读锁下用原子更新，避免为 atime 升级写锁
    pub atime: AtomicU64,
    pub mtime: FTime,
    pub ctime: FTime,
    pub parent: u64,
    pub children: HashMap<Vec<u8>, u64>,
    /// READDIR 排序名缓存（目录项变更时 invalidate_sorted 失效）；
    /// 读锁下用内部可变锁按需构建，多个 READDIR/READDIRPLUS 可并发共享
    pub sorted_names: Mutex<Option<Vec<Vec<u8>>>>,
    pub chunks: Vec<Option<u64>>,
    pub size: u64,
    pub target: Vec<u8>,
    /// 非目录节点的硬链接计数；目录仍由 children 动态计算
    pub nlink: u32,
}

impl Node {
    pub fn touch(&mut self) {
        let t = now_time();
        self.mtime = t;
        self.ctime = t;
    }

    pub fn invalidate_sorted(&self) {
        *self.sorted_names.lock().unwrap_or_else(|e| e.into_inner()) = None;
    }
}

#[derive(Default)]
pub struct Counters {
    pub reads: AtomicU64,
    pub read_bytes: AtomicU64,
    pub writes: AtomicU64,
    pub write_bytes: AtomicU64,
}

pub struct VfsInner {
    pub nodes: HashMap<u64, Node>,
    pub next_ino: u64,
    pub counters: Counters,
}

pub struct Vfs {
    pub store: Arc<Store>,
    pub inner: RwLock<VfsInner>,
}

pub struct Sattr {
    pub mode: Option<u32>,
    pub uid: Option<u32>,
    pub gid: Option<u32>,
    pub size: Option<u64>,
    pub atime: Option<FTime>,
    pub mtime: Option<FTime>,
}

pub enum CreateErr {
    Exists,
    BadName,
}

pub enum WriteErr {
    NoSpace,
    Io,
}

impl Vfs {
    pub fn new(store: Arc<Store>) -> Arc<Vfs> {
        let t = now_time();
        let root = Node {
            ino: 1,
            kind: Kind::Dir,
            mode: 0o777,
            uid: 0,
            gid: 0,
            atime: AtomicU64::new(pack_time(t)),
            mtime: t,
            ctime: t,
            parent: 1,
            children: HashMap::new(),
            sorted_names: Mutex::new(None),
            chunks: Vec::new(),
            size: 0,
            target: Vec::new(),
            nlink: 2,
        };
        let mut nodes = HashMap::new();
        nodes.insert(1, root);
        Arc::new(Vfs {
            store,
            inner: RwLock::new(VfsInner { nodes, next_ino: 2, counters: Counters::default() }),
        })
    }

    /// 只读元数据 RPC 共享读锁：GETATTR/LOOKUP/ACCESS/READLINK/READDIR/READDIRPLUS/FSSTAT/FSINFO/PATHCONF
    /// 以及 READ/COMMIT 的属性规划阶段，多个连接可并发进入。
    pub fn read(&self) -> RwLockReadGuard<'_, VfsInner> {
        self.inner.read().unwrap_or_else(|e| e.into_inner())
    }

    /// 修改类 RPC 独占写锁：CREATE/MKDIR/SYMLINK/LINK/REMOVE/RMDIR/RENAME/SETATTR/WRITE 规划。
    pub fn write(&self) -> RwLockWriteGuard<'_, VfsInner> {
        self.inner.write().unwrap_or_else(|e| e.into_inner())
    }
}

impl VfsInner {
    pub fn fattr_into(&self, store: &Store, ino: u64, out: &mut Vec<u8>) {
        let n = match self.nodes.get(&ino) {
            Some(n) => n,
            None => return,
        };
        // 目录 nlink 在 create/unlink/rename 时增量维护（2 + 子目录数），
        // 不再每次属性回复都遍历全部 children（大目录上每个 LOOKUP 都是 O(n)）。
        let nlink: u32 = if n.kind == Kind::Dir {
            n.nlink.max(2)
        } else {
            n.nlink.max(1)
        };
        let (size, used): (u64, u64) = match n.kind {
            Kind::Symlink => (n.target.len() as u64, n.target.len() as u64),
            Kind::Dir => (512, 512),
            Kind::File => {
                let used = n.chunks.iter().filter(|c| c.is_some()).count() as u64 * store.chunk_bytes() as u64;
                (n.size, used)
            }
        };
        put_u32(out, n.kind.ftype());
        put_u32(out, n.mode);
        put_u32(out, nlink);
        put_u32(out, n.uid);
        put_u32(out, n.gid);
        put_u64(out, size);
        put_u64(out, used);
        put_u32(out, 0); // rdev major
        put_u32(out, 0); // rdev minor
        put_u64(out, 1); // fsid
        put_u64(out, n.ino);
        let at = unpack_time(n.atime.load(Ordering::Relaxed));
        put_u32(out, at.0);
        put_u32(out, at.1);
        put_u32(out, n.mtime.0);
        put_u32(out, n.mtime.1);
        put_u32(out, n.ctime.0);
        put_u32(out, n.ctime.1);
    }

    pub fn post_attr(&self, store: &Store, ino: Option<u64>, out: &mut Vec<u8>) {
        match ino {
            None => put_u32(out, 0),
            Some(i) => {
                if !self.nodes.contains_key(&i) {
                    put_u32(out, 0);
                } else {
                    put_u32(out, 1);
                    self.fattr_into(store, i, out);
                }
            }
        }
    }

    pub fn post_attr_bytes(&self, store: &Store, ino: Option<u64>) -> Vec<u8> {
        let mut v = Vec::with_capacity(88);
        self.post_attr(store, ino, &mut v);
        v
    }

    pub fn wcc(&self, store: &Store, ino: Option<u64>, pre: Option<&[u8]>, out: &mut Vec<u8>) {
        match pre {
            Some(p) => out.extend_from_slice(p),
            None => put_u32(out, 0),
        }
        self.post_attr(store, ino, out);
    }

    pub fn fh3_into(&self, ino: u64, out: &mut Vec<u8>) {
        put_opaque(out, &ino.to_be_bytes());
    }

    pub fn post_fh(&self, ino: Option<u64>, out: &mut Vec<u8>) {
        match ino {
            None => put_u32(out, 0),
            Some(i) => {
                put_u32(out, 1);
                put_opaque(out, &i.to_be_bytes());
            }
        }
    }

    pub fn lookup_child(&self, dir: u64, name: &[u8]) -> Option<u64> {
        let d = self.nodes.get(&dir)?;
        if d.kind != Kind::Dir {
            return None;
        }
        d.children.get(name).copied().filter(|ino| self.nodes.contains_key(ino))
    }

    pub fn create(
        &mut self,
        parent: u64,
        name: &[u8],
        kind: Kind,
        mode: u32,
        uid: u32,
        gid: u32,
    ) -> Result<u64, CreateErr> {
        if name == b"." || name == b".." || name.contains(&b'/') || name.contains(&0) {
            return Err(CreateErr::BadName);
        }
        let exists = self.nodes.get(&parent).map(|d| d.children.contains_key(name)).unwrap_or(false);
        if exists {
            return Err(CreateErr::Exists);
        }
        let ino = self.next_ino;
        self.next_ino += 1;
        let t = now_time();
        let mut mode_final = mode;
        if kind == Kind::Dir {
            mode_final = 0o755;
        }
        let node = Node {
            ino,
            kind,
            mode: mode_final,
            uid,
            gid,
            atime: AtomicU64::new(pack_time(t)),
            mtime: t,
            ctime: t,
            parent,
            children: HashMap::new(),
            sorted_names: Mutex::new(None),
            chunks: Vec::new(),
            size: 0,
            target: Vec::new(),
            nlink: if kind == Kind::Dir { 2 } else { 1 },
        };
        self.nodes.insert(ino, node);
        if let Some(d) = self.nodes.get_mut(&parent) {
            d.children.insert(name.to_vec(), ino);
            if kind == Kind::Dir {
                d.nlink = d.nlink.saturating_add(1);
            }
            d.invalidate_sorted();
            d.touch();
        }
        Ok(ino)
    }

    pub fn unlink(&mut self, store: &Store, dir: u64, name: &[u8]) -> Result<(), &'static str> {
        let ino = match self.nodes.get(&dir).and_then(|d| d.children.get(name)).copied() {
            Some(i) => i,
            None => return Err("noent"),
        };
        let kind = match self.nodes.get(&ino) {
            Some(n) => n.kind,
            None => return Err("noent"),
        };
        if kind == Kind::Dir {
            let nonempty = self.nodes.get(&ino).map(|n| !n.children.is_empty()).unwrap_or(false);
            if nonempty {
                return Err("notempty");
            }
        }
        // 硬链接：还有其它目录项指向同一 inode 时只摘除目录项并递减 nlink，不释放数据块
        if kind != Kind::Dir {
            let remaining = match self.nodes.get_mut(&ino) {
                Some(n) => {
                    n.nlink = n.nlink.saturating_sub(1);
                    n.ctime = now_time();
                    n.nlink
                }
                None => 0,
            };
            if let Some(d) = self.nodes.get_mut(&dir) {
                d.children.remove(name);
                d.invalidate_sorted();
                d.touch();
            }
            if remaining > 0 {
                return Ok(());
            }
        }
        let chunks: Vec<u64> = match self.nodes.get_mut(&ino) {
            Some(n) => {
                if n.kind == Kind::File {
                    std::mem::take(&mut n.chunks).into_iter().flatten().collect()
                } else {
                    Vec::new()
                }
            }
            None => Vec::new(),
        };
        self.nodes.remove(&ino);
        if let Some(d) = self.nodes.get_mut(&dir) {
            d.children.remove(name);
            if kind == Kind::Dir {
                d.nlink = d.nlink.saturating_sub(1);
            }
            d.invalidate_sorted();
            d.touch();
        }
        for c in chunks {
            store.free_slot(c);
        }
        Ok(())
    }

    /// 同一文件系统内创建硬链接：目录 dir 下新增 name 指向现有非目录 inode src_ino。
    pub fn link(&mut self, src_ino: u64, dir: u64, name: &[u8]) -> Result<(), &'static str> {
        if name == b"." || name == b".." || name.contains(&b'/') || name.contains(&0) || name.is_empty() {
            return Err("badname");
        }
        let d_kind = match self.nodes.get(&dir) {
            Some(d) => d.kind,
            None => return Err("noent"),
        };
        if d_kind != Kind::Dir {
            return Err("notdir");
        }
        let s_kind = match self.nodes.get(&src_ino) {
            Some(n) => n.kind,
            None => return Err("noent"),
        };
        if s_kind == Kind::Dir {
            return Err("isdir");
        }
        if self.nodes.get(&dir).map(|d| d.children.contains_key(name)).unwrap_or(false) {
            return Err("exist");
        }
        if let Some(n) = self.nodes.get_mut(&src_ino) {
            n.nlink = n.nlink.saturating_add(1);
            n.ctime = now_time();
        }
        if let Some(d) = self.nodes.get_mut(&dir) {
            d.children.insert(name.to_vec(), src_ino);
            d.invalidate_sorted();
            d.touch();
        }
        Ok(())
    }

    pub fn apply_sattr(&mut self, store: &Arc<Store>, ino: u64, attrs: &Sattr) -> u32 {
        let kind = match self.nodes.get(&ino) {
            Some(n) => n.kind,
            None => return crate::nfs::NFSERR_NOENT,
        };
        if kind == Kind::Dir && attrs.size.is_some() {
            return crate::nfs::NFSERR_ISDIR;
        }
        {
            let n = self.nodes.get_mut(&ino).unwrap();
            if let Some(m) = attrs.mode {
                n.mode = m & 0o7777;
            }
            if let Some(u) = attrs.uid {
                n.uid = u;
            }
            if let Some(g) = attrs.gid {
                n.gid = g;
            }
            if let Some(a) = attrs.atime {
                n.atime.store(pack_time(a), Ordering::Relaxed);
            }
            if let Some(m) = attrs.mtime {
                n.mtime = m;
            }
        }
        if let Some(sz) = attrs.size {
            if kind == Kind::File {
                self.truncate(store, ino, sz);
            }
        }
        0
    }

    pub fn truncate(&mut self, store: &Arc<Store>, ino: u64, new_size: u64) {
        let cb = store.chunk_bytes() as u64;
        let nchunks = ((new_size + cb - 1) / cb) as usize;
        let old_size;
        let mut freed: Vec<u64> = Vec::new();
        let last_slot: Option<(usize, u64)>;
        {
            let n = match self.nodes.get_mut(&ino) {
                Some(n) => n,
                None => return,
            };
            old_size = n.size;
            let old_len = n.chunks.len();
            if old_len > nchunks {
                for i in nchunks..old_len {
                    if let Some(s) = n.chunks[i].take() {
                        freed.push(s);
                    }
                }
                n.chunks.truncate(nchunks);
            }
            let rem = (new_size % cb) as usize;
            last_slot = if new_size < old_size && rem > 0 && nchunks > 0 {
                let idx = nchunks - 1;
                n.chunks.get(idx).and_then(|c| *c).map(|s| (idx, s))
            } else {
                None
            };
        }
        for s in freed {
            store.free_slot(s);
        }
        if let Some((_, slot)) = last_slot {
            let rem = (new_size % cb) as usize;
            if let Some((handle, was_valid)) = store.pin_write(slot) {
                if was_valid {
                    let _ = store.zero_slot_range(&handle, rem, cb as usize - rem);
                }
                // handle drop -> unpin
            }
        }
        if let Some(n) = self.nodes.get_mut(&ino) {
            n.size = new_size;
            n.touch();
        }
    }

    /// 共享读锁下规划读：pin 槽并快照属性；返回 (plan, total, attr_bytes, size)
    pub fn begin_io_read(
        &self,
        store: &Arc<Store>,
        ino: u64,
        off: u64,
        count: u64,
    ) -> (Vec<ReadPiece>, u64, Vec<u8>, u64) {
        let cb = store.chunk_bytes() as u64;
        let mut plan: Vec<ReadPiece> = Vec::new();
        let mut total: u64 = 0;
        let size: u64;
        {
            let n = match self.nodes.get(&ino) {
                Some(n) => n,
                None => return (plan, 0, Vec::new(), 0),
            };
            size = n.size;
            if off < size {
                total = count.min(size - off);
                let mut cur = off;
                let mut left = total;
                let mut dst = 0usize;
                while left > 0 {
                    let idx = (cur / cb) as usize;
                    let coff = (cur % cb) as usize;
                    let take = (left.min(cb - coff as u64)) as usize;
                    let slot = n.chunks.get(idx).and_then(|c| *c);
                    let mut handle_opt = None;
                    if let Some(slot_id) = slot {
                        if let Some((h, valid)) = store.pin_read(slot_id) {
                            if valid {
                                handle_opt = Some(h);
                            }
                        }
                    }
                    plan.push(ReadPiece { handle: handle_opt, slot_off: coff, dst_off: dst, len: take });
                    cur += take as u64;
                    left -= take as u64;
                    dst += take;
                }
                n.atime.store(pack_time(now_time()), Ordering::Relaxed);
            }
        }
        let attr = {
            let mut v = Vec::with_capacity(88);
            self.post_attr(store, Some(ino), &mut v);
            v
        };
        if off < size {
            self.counters.reads.fetch_add(1, Ordering::Relaxed);
            self.counters.read_bytes.fetch_add(total, Ordering::Relaxed);
        }
        (plan, total, attr, size)
    }

    /// 锁内规划写：分配/固定槽并补零，返回计划；失败回滚本次新分配槽。
    pub fn begin_io_write(
        &mut self,
        store: &Arc<Store>,
        ino: u64,
        off: u64,
        len: usize,
    ) -> Result<(Vec<WritePiece>, Vec<u8>, Vec<ZeroTask>), WriteErr> {
        if len == 0 {
            let mut wcc = Vec::with_capacity(92);
            self.wcc(store, Some(ino), None, &mut wcc);
            return Ok((Vec::new(), wcc, Vec::new()));
        }
        let cb = store.chunk_bytes();
        let mut plan: Vec<WritePiece> = Vec::new();
        let mut zeros: Vec<ZeroTask> = Vec::new();
        let mut allocs: Vec<(usize, u64)> = Vec::new();
        let orig_len = self.nodes.get(&ino).map(|n| n.chunks.len()).unwrap_or(0);
        let result: Result<(), WriteErr> = (|| {
            let n = match self.nodes.get_mut(&ino) {
                Some(n) => n,
                None => return Err(WriteErr::Io),
            };
            let mut i = 0usize;
            while i < len {
                let pos = off + i as u64;
                let idx = (pos / cb as u64) as usize;
                let coff = (pos % cb as u64) as usize;
                let take = (len - i).min(cb - coff);
                if n.chunks.len() <= idx {
                    n.chunks.resize(idx + 1, None);
                }
                let slot_id = match n.chunks[idx] {
                    Some(s) => s,
                    None => {
                        // 同文件前一块作为分配提示：顺序增长时保持槽位连续（单次 DMA）
                        let prev = if idx > 0 {
                            n.chunks.get(idx - 1).and_then(|c| *c)
                        } else {
                            None
                        };
                        match store.alloc_slot_near(prev) {
                            Ok(s) => {
                                n.chunks[idx] = Some(s);
                                allocs.push((idx, s));
                                s
                            }
                            Err(_) => {
                                return Err(WriteErr::NoSpace);
                            }
                        }
                    }
                };
                let (handle, was_valid) = match store.pin_write(slot_id) {
                    Some(x) => x,
                    None => return Err(WriteErr::Io),
                };
                if !was_valid && !(coff == 0 && take == cb) {
                    // 只记录补零任务，锁外在写 DMA 之前按序提交，缩短独占写锁持有时间
                    zeros.push(ZeroTask {
                        slab: Arc::clone(handle.slab()),
                        byte_off: handle.slot_idx * cb,
                        len: cb,
                    });
                }
                plan.push(WritePiece { handle, slot_off: coff, src_off: i, len: take });
                i += take;
            }
            n.size = n.size.max(off + len as u64);
            n.touch();
            Ok(())
        })();
        if let Err(e) = result {
            drop(plan);
            for (idx, s) in allocs {
                if let Some(n) = self.nodes.get_mut(&ino) {
                    if idx < n.chunks.len() && n.chunks[idx] == Some(s) {
                        n.chunks[idx] = None;
                    }
                }
                store.free_slot(s);
            }
            if let Some(n) = self.nodes.get_mut(&ino) {
                if n.chunks.len() > orig_len {
                    n.chunks.truncate(orig_len);
                }
            }
            return Err(e);
        }
        self.counters.writes.fetch_add(1, Ordering::Relaxed);
        self.counters.write_bytes.fetch_add(len as u64, Ordering::Relaxed);
        let mut wcc = Vec::with_capacity(92);
        self.wcc(store, Some(ino), None, &mut wcc);
        Ok((plan, wcc, zeros))
    }
}
