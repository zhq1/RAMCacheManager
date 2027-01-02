//! NFSv3 / MOUNTv3 协议层（Rust 版，与 Python 版线协议逐字节兼容）。
//!
//! 每个 NFS 过程的错误/属性/WCC 字节布局严格对齐 RFC 1813 与现有客户端契约：
//!   - CREATE/MKDIR/SYMLINK 的 obj 为裸 nfs_fh3（无 present 布尔）
//!   - READDIRPLUS 的 name_handle 使用 post_op_fh3（含 present 布尔）
//!   - CREATE/MKDIR/SYMLINK 的 wcc.pre_op_attr 必须携带父目录修改前属性

use std::sync::Arc;

use crate::cl::Stage;
use crate::store::{ReadBatchItem, ReadPiece, Slab, Store};
use crate::vfs::{Kind, Sattr, Vfs, VfsInner, WriteErr};
use crate::xdr::{pad4, put_opaque, put_u32, put_u64, Reader};

pub const NFS_OK: u32 = 0;
pub const NFSERR_PERM: u32 = 1;
pub const NFSERR_NOENT: u32 = 2;
pub const NFSERR_IO: u32 = 5;
pub const NFSERR_ACCES: u32 = 13;
pub const NFSERR_EXIST: u32 = 17;
pub const NFSERR_NOTDIR: u32 = 20;
pub const NFSERR_ISDIR: u32 = 21;
pub const NFSERR_INVAL: u32 = 22;
pub const NFSERR_NOSPC: u32 = 28;
pub const NFSERR_NOTSUPP: u32 = 45;
pub const NFSERR_NOTEMPTY: u32 = 66;

pub const PROG_NFS: u32 = 100003;
pub const PROG_MOUNT: u32 = 100005;

#[derive(Clone, Copy, Default)]
pub struct Cred {
    pub uid: u32,
    pub gid: u32,
}

pub enum Accept {
    Success,
    ProgUnavail,
    ProgMismatch,
    ProcUnavail,
}

pub struct ConnCtx {
    stage: Option<Stage>,
}

impl ConnCtx {
    pub fn new() -> ConnCtx {
        ConnCtx { stage: None }
    }

    pub fn get_stage(&mut self, store: &Store) -> Result<&mut Stage, String> {
        if self.stage.is_none() {
            self.stage = Some(store.new_stage()?);
        }
        Ok(self.stage.as_mut().unwrap())
    }
}

pub struct Handler {
    pub vfs: Arc<Vfs>,
}

pub struct RpcCall<'a> {
    pub xid: u32,
    pub prog: u32,
    pub vers: u32,
    pub proc: u32,
    pub args: &'a [u8],
    pub cred: Cred,
}

struct ReadOutcome {
    status: u32,
    attr: Vec<u8>,
    plan: Vec<ReadPiece>,
    total: u32,
    eof: u32,
}

/// 仅 NFSv3 READ（proc=6）可进入有序读流水线；其余过程作为屏障保持顺序语义。
pub fn is_nfs_v3_read(data: &[u8]) -> bool {
    matches!(parse_rpc_call(data), Some(c) if c.prog == PROG_NFS && c.vers == 3 && c.proc == 6)
}

/// 解析 NFSv3 READ 请求的 count（args = fh + offset u64 + count u32），供服务端按
/// 单次请求大小自适应决定批量深度：大块顺序读批量摊薄握手/等待开销，小块随机读单发保低延迟。
pub fn read_request_count(data: &[u8]) -> Option<u32> {
    let call = parse_rpc_call(data)?;
    if call.prog != PROG_NFS || call.vers != 3 || call.proc != 6 {
        return None;
    }
    let args = call.args;
    let ln = be_u32(args, 0)? as usize;
    let off = 4 + ln + pad4(ln) + 8;
    be_u32(args, off)
}

/// 给已生成的 NFS 过程响应填充 28B RPC 记录/回复头（与 build_reply 一致）。
pub(crate) fn frame_reply(xid: u32, accept_stat: u32, out: &mut Vec<u8>) {
    out[4..8].copy_from_slice(&xid.to_be_bytes());
    out[8..12].copy_from_slice(&1u32.to_be_bytes());
    out[12..16].copy_from_slice(&0u32.to_be_bytes());
    out[16..20].copy_from_slice(&0u32.to_be_bytes());
    out[20..24].copy_from_slice(&0u32.to_be_bytes());
    out[24..28].copy_from_slice(&accept_stat.to_be_bytes());
    let total = (out.len() - 4) as u32;
    out[0..4].copy_from_slice(&(0x8000_0000u32 | total).to_be_bytes());
}

fn be_u32(buf: &[u8], off: usize) -> Option<u32> {
    if off + 4 > buf.len() {
        return None;
    }
    Some(u32::from_be_bytes([buf[off], buf[off + 1], buf[off + 2], buf[off + 3]]))
}

pub fn parse_rpc_call(data: &[u8]) -> Option<RpcCall<'_>> {
    if data.len() < 24 {
        return None;
    }
    let xid = be_u32(data, 0)?;
    let mtype = be_u32(data, 4)?;
    let rpcvers = be_u32(data, 8)?;
    let prog = be_u32(data, 12)?;
    let vers = be_u32(data, 16)?;
    let proc = be_u32(data, 20)?;
    if mtype != 0 || rpcvers != 2 {
        return None;
    }
    let mut off = 24usize;
    let mut cred = Cred::default();
    let flav = be_u32(data, off)?;
    let ln = be_u32(data, off + 4)? as usize;
    off += 8;
    if off + ln > data.len() {
        return None;
    }
    if flav == 1 && ln >= 16 {
        let body = &data[off..off + ln];
        if let Some(mlen) = be_u32(body, 4) {
            let mut p = 8usize + mlen as usize + pad4(mlen as usize);
            if p + 8 <= body.len() {
                let cu = be_u32(body, p).unwrap_or(0);
                let cg = be_u32(body, p + 4).unwrap_or(0);
                cred = Cred { uid: cu, gid: cg };
            }
            let _ = &mut p;
        }
    }
    off += ln + pad4(ln);
    let _flav2 = be_u32(data, off)?;
    let ln2 = be_u32(data, off + 4)? as usize;
    off += 8;
    off += ln2 + pad4(ln2);
    if off > data.len() {
        return None;
    }
    let args = &data[off..];
    Some(RpcCall { xid, prog, vers, proc, args, cred })
}

fn fh_ino(fh: &[u8]) -> Option<u64> {
    if fh.len() != 8 {
        return None;
    }
    let mut b = [0u8; 8];
    b.copy_from_slice(fh);
    Some(u64::from_be_bytes(b))
}

pub fn sattr3_parse(r: &mut Reader) -> Result<Sattr, ()> {
    let mut a = Sattr { mode: None, uid: None, gid: None, size: None, atime: None, mtime: None };
    if r.u32()? != 0 {
        a.mode = Some(r.u32()?);
    }
    if r.u32()? != 0 {
        a.uid = Some(r.u32()?);
    }
    if r.u32()? != 0 {
        a.gid = Some(r.u32()?);
    }
    if r.u32()? != 0 {
        a.size = Some(r.u64()?);
    }
    for i in 0..2 {
        let how = r.u32()?;
        if how == 2 {
            let sec = r.u32()?;
            let nsec = r.u32()?;
            if i == 0 {
                a.atime = Some((sec, nsec));
            } else {
                a.mtime = Some((sec, nsec));
            }
        }
    }
    Ok(a)
}

impl Handler {
    pub fn new(vfs: Arc<Vfs>) -> Handler {
        Handler { vfs }
    }

    pub fn handle(
        &self,
        prog: u32,
        vers: u32,
        proc: u32,
        args: &[u8],
        cred: Cred,
        out: &mut Vec<u8>,
        ctx: &mut ConnCtx,
    ) -> Accept {
        match prog {
            PROG_MOUNT => {
                if vers != 3 {
                    put_u32(out, 3);
                    put_u32(out, 3);
                    return Accept::ProgMismatch;
                }
                self.mount(proc, args, out);
                Accept::Success
            }
            PROG_NFS => {
                if vers != 3 {
                    put_u32(out, 3);
                    put_u32(out, 3);
                    return Accept::ProgMismatch;
                }
                match proc {
                    6 => self.read_data(args, ctx, out),
                    7 => self.write_data(args, ctx, out),
                    21 => self.commit_data(args, out),
                    _ => self.nfs(proc, args, cred, out),
                }
                Accept::Success
            }
            _ => Accept::ProgUnavail,
        }
    }

    fn mount(&self, proc: u32, args: &[u8], out: &mut Vec<u8>) {
        let store = &self.vfs.store;
        match proc {
            0 => {}
            1 => {
                let _ = args; // MNT 路径不参与权限判断，直接导出根
                put_u32(out, 0);
                put_opaque(out, &1u64.to_be_bytes());
                put_u32(out, 2);
                put_u32(out, 0);
                put_u32(out, 1);
            }
            2 => {
                put_u32(out, 1);
                put_u32(out, 0);
                put_u32(out, 0);
            }
            3 | 4 => put_u32(out, 0),
            5 => {
                put_u32(out, 0);
                put_opaque(out, b"/");
                put_u32(out, 0);
                put_u32(out, 0);
            }
            _ => put_u32(out, 0),
        }
        let _ = store;
    }

    fn nfs(&self, proc: u32, args: &[u8], cred: Cred, out: &mut Vec<u8>) {
        let mark = out.len();
        if self.nfs_inner(proc, args, cred, out).is_err() {
            out.truncate(mark);
            put_u32(out, NFSERR_INVAL);
        }
    }

    fn nfs_inner(&self, proc: u32, args: &[u8], cred: Cred, out: &mut Vec<u8>) -> Result<(), ()> {
        if proc == 0 {
            return Ok(());
        }
        let store = &self.vfs.store;
        let mut r = Reader::new(args);
        match proc {
            1 | 3 | 4 | 5 | 16 | 17 | 18 | 19 | 20 => {
                // 只读元数据：共享读锁，多连接可并发（读锁内不修改节点/目录结构）
                let v = self.vfs.read();
                self.nfs_read_only(proc, store, &mut r, &v, out)
            }
            _ => {
                // 修改类 RPC 与 COMMIT：独占写锁，保证元数据一致性
                let mut v = self.vfs.write();
                self.nfs_write(proc, store, &mut r, cred, &mut v, out)
            }
        }
    }

    /// 只读 NFSv3 过程（共享读锁）：GETATTR/LOOKUP/ACCESS/READLINK/READDIR/READDIRPLUS/FSSTAT/FSINFO/PATHCONF。
    fn nfs_read_only(
        &self,
        proc: u32,
        store: &Arc<Store>,
        mut r: &mut Reader,
        v: &VfsInner,
        out: &mut Vec<u8>,
    ) -> Result<(), ()> {
        match proc {
            1 => {
                // GETATTR
                let fh = r.opaque()?;
                let ino = fh_ino(fh);
                if ino.map(|i| v.nodes.contains_key(&i)).unwrap_or(false) {
                    put_u32(out, NFS_OK);
                    v.fattr_into(store, ino.unwrap(), out);
                } else {
                    put_u32(out, NFSERR_NOENT);
                }
            }
            3 => {
                // LOOKUP
                let fh = r.opaque()?;
                let name = r.opaque()?;
                let raw = fh_ino(fh);
                let d_ino = raw.filter(|i| v.nodes.get(i).map(|n| n.kind == Kind::Dir).unwrap_or(false));
                let d_ino = match d_ino {
                    Some(i) => i,
                    None => {
                        put_u32(out, NFSERR_NOTDIR);
                        v.post_attr(store, raw.filter(|i| v.nodes.contains_key(i)), out);
                        return Ok(());
                    }
                };
                let target = if name == b"." {
                    Some(d_ino)
                } else if name == b".." {
                    let parent = v.nodes.get(&d_ino).map(|d| d.parent).unwrap_or(d_ino);
                    Some(if v.nodes.contains_key(&parent) { parent } else { d_ino })
                } else {
                    v.lookup_child(d_ino, name)
                };
                match target {
                    None => {
                        put_u32(out, NFSERR_NOENT);
                        v.post_attr(store, Some(d_ino), out);
                    }
                    Some(n) => {
                        put_u32(out, NFS_OK);
                        v.fh3_into(n, out);
                        v.post_attr(store, Some(n), out);
                        v.post_attr(store, Some(d_ino), out);
                    }
                }
            }
            4 => {
                // ACCESS
                let fh = r.opaque()?;
                let req = r.u32()?;
                let ino = fh_ino(fh).filter(|i| v.nodes.contains_key(i));
                match ino {
                    None => {
                        put_u32(out, NFSERR_NOENT);
                        v.post_attr(store, None, out);
                    }
                    Some(i) => {
                        put_u32(out, NFS_OK);
                        v.post_attr(store, Some(i), out);
                        put_u32(out, req & 0x3F);
                    }
                }
            }
            5 => {
                // READLINK
                let fh = r.opaque()?;
                let ino = fh_ino(fh).filter(|i| v.nodes.contains_key(i));
                match ino {
                    None => {
                        put_u32(out, NFSERR_NOENT);
                        v.post_attr(store, None, out);
                    }
                    Some(i) => {
                        let kind = v.nodes[&i].kind;
                        if kind != Kind::Symlink {
                            put_u32(out, NFSERR_INVAL);
                            v.post_attr(store, Some(i), out);
                        } else {
                            let target = v.nodes[&i].target.clone();
                            put_u32(out, NFS_OK);
                            v.post_attr(store, Some(i), out);
                            put_opaque(out, &target);
                        }
                    }
                }
            }
            16 | 17 => {
                // READDIR / READDIRPLUS
                let fh = r.opaque()?;
                let cookie = r.u64()?;
                r.skip(8)?; // cookieverf
                let plus = proc == 17;
                let dmax = if plus { Some(r.u32()?) } else { None };
                let _ = dmax;
                let count = r.u32()?;
                let ino = fh_ino(fh);
                let d_ino = ino.filter(|i| v.nodes.get(i).map(|n| n.kind == Kind::Dir).unwrap_or(false));
                match d_ino {
                    None => {
                        put_u32(out, NFSERR_NOTDIR);
                        v.post_attr(store, ino.filter(|i| v.nodes.contains_key(i)), out);
                    }
                    Some(d) => {
                        readdir(v, store, d, cookie, count, plus, out);
                    }
                }
            }
            18 => {
                // FSSTAT
                let fh = r.opaque()?;
                let ino = fh_ino(fh).filter(|i| v.nodes.contains_key(i));
                match ino {
                    None => {
                        put_u32(out, NFSERR_NOENT);
                        v.post_attr(store, None, out);
                    }
                    Some(i) => {
                        let used = store.used_bytes() as u64;
                        let total = (store.max_bytes() as u64).max(used);
                        let files = v.nodes.len() as u64;
                        put_u32(out, NFS_OK);
                        v.post_attr(store, Some(i), out);
                        put_u64(out, total);
                        put_u64(out, total - used);
                        put_u64(out, total - used);
                        put_u64(out, 65536);
                        put_u64(out, 65536u64.saturating_sub(files));
                        put_u64(out, 65536u64.saturating_sub(files));
                        put_u32(out, 0);
                    }
                }
            }
            19 => {
                // FSINFO
                let fh = r.opaque()?;
                let ino = fh_ino(fh).filter(|i| v.nodes.contains_key(i));
                match ino {
                    None => {
                        put_u32(out, NFSERR_NOENT);
                        v.post_attr(store, None, out);
                    }
                    Some(i) => {
                        // 声明 256KiB（可配）最大传输：顺序吞吐接近 DMA 上限，且避免
                        // 大 rsize 页预取放大 4K 随机读/小文件开销（旧 64KiB 上限 RPC 多 4 倍）。
                        let max_io = store.max_io_bytes() as u32;
                        put_u32(out, NFS_OK);
                        v.post_attr(store, Some(i), out);
                        put_u32(out, max_io); // rtmax
                        put_u32(out, max_io); // rtpref
                        put_u32(out, 4096);   // rtmult
                        put_u32(out, max_io); // wtmax
                        put_u32(out, max_io); // wtpref
                        put_u32(out, 4096);   // wtmult
                        put_u32(out, 16384);  // dtpref
                        put_u64(out, store.max_bytes() as u64);
                        put_u32(out, 0);
                        put_u32(out, 1000000);
                        put_u32(out, 0x1A);
                    }
                }
            }
            20 => {
                // PATHCONF
                let fh = r.opaque()?;
                let ino = fh_ino(fh).filter(|i| v.nodes.contains_key(i));
                match ino {
                    None => {
                        put_u32(out, NFSERR_NOENT);
                        v.post_attr(store, None, out);
                    }
                    Some(i) => {
                        put_u32(out, NFS_OK);
                        v.post_attr(store, Some(i), out);
                        put_u32(out, 1);
                        put_u32(out, 255);
                        put_u32(out, 0);
                        put_u32(out, 0);
                        put_u32(out, 0);
                        put_u32(out, 1);
                    }
                }
            }
            _ => {
                put_u32(out, NFSERR_NOTSUPP);
            }
        }
        Ok(())
    }

    /// 修改类 NFSv3 过程（独占写锁）：SETATTR/CREATE/MKDIR/SYMLINK/MKNOD/LINK/REMOVE/RMDIR/RENAME/COMMIT。
    fn nfs_write(
        &self,
        proc: u32,
        store: &Arc<Store>,
        mut r: &mut Reader,
        cred: Cred,
        v: &mut VfsInner,
        out: &mut Vec<u8>,
    ) -> Result<(), ()> {
        match proc {
            2 => {
                // SETATTR
                let fh = r.opaque()?;
                let ino = match fh_ino(fh) {
                    Some(i) if v.nodes.contains_key(&i) => i,
                    _ => {
                        put_u32(out, NFSERR_NOENT);
                        v.wcc(store, None, None, out);
                        return Ok(());
                    }
                };
                let attrs = sattr3_parse(&mut r)?;
                let guard = r.u32()?;
                if guard != 0 {
                    let _ = r.u32()?;
                    let _ = r.u32()?;
                }
                let st = v.apply_sattr(store, ino, &attrs);
                put_u32(out, st);
                v.wcc(store, Some(ino), None, out);
            }
            8 => {
                // CREATE
                let fh = r.opaque()?;
                let name = r.opaque()?;
                let how = r.u32()?;
                let mut attrs = Sattr { mode: None, uid: None, gid: None, size: None, atime: None, mtime: None };
                if how == 0 || how == 1 {
                    attrs = sattr3_parse(&mut r)?;
                } else {
                    r.skip(8)?;
                }
                let raw = fh_ino(fh);
                let compat = raw.filter(|i| v.nodes.contains_key(i));
                let d_ino = raw.filter(|i| v.nodes.get(i).map(|n| n.kind == Kind::Dir).unwrap_or(false));
                let d_ino = match d_ino {
                    Some(i) => i,
                    None => {
                        put_u32(out, NFSERR_NOTDIR);
                        v.wcc(store, compat, None, out);
                        return Ok(());
                    }
                };
                let has = v.nodes.get(&d_ino).map(|d| d.children.contains_key(name)).unwrap_or(false);
                if how == 1 && has {
                    put_u32(out, NFSERR_EXIST);
                    v.wcc(store, Some(d_ino), None, out);
                    return Ok(());
                }
                let pre_dir_attr = v.post_attr_bytes(store, Some(d_ino));
                let n_ino = if has {
                    let existing = *v.nodes.get(&d_ino).unwrap().children.get(name).unwrap();
                    if v.nodes.get(&existing).map(|n| n.kind) == Some(Kind::Dir) {
                        put_u32(out, NFSERR_ISDIR);
                        v.wcc(store, Some(d_ino), None, out);
                        return Ok(());
                    }
                    existing
                } else {
                    match v.create(
                        d_ino,
                        name,
                        Kind::File,
                        attrs.mode.unwrap_or(0o644),
                        attrs.uid.unwrap_or(cred.uid),
                        attrs.gid.unwrap_or(cred.gid),
                    ) {
                        Ok(i) => i,
                        Err(crate::vfs::CreateErr::Exists) => {
                            put_u32(out, NFSERR_EXIST);
                            v.wcc(store, Some(d_ino), None, out);
                            return Ok(());
                        }
                        Err(crate::vfs::CreateErr::BadName) => {
                            put_u32(out, NFSERR_INVAL);
                            v.wcc(store, Some(d_ino), None, out);
                            return Ok(());
                        }
                    }
                };
                let a2 = Sattr {
                    mode: attrs.mode,
                    uid: attrs.uid,
                    gid: attrs.gid,
                    size: None,
                    atime: attrs.atime,
                    mtime: attrs.mtime,
                };
                v.apply_sattr(store, n_ino, &a2);
                if let Some(sz) = attrs.size {
                    if v.nodes.get(&n_ino).map(|n| n.kind) == Some(Kind::File) {
                        v.truncate(store, n_ino, sz);
                    }
                }
                put_u32(out, NFS_OK);
                v.fh3_into(n_ino, out);
                v.post_attr(store, Some(n_ino), out);
                v.wcc(store, Some(d_ino), Some(&pre_dir_attr), out);
            }
            9 => {
                // MKDIR
                let fh = r.opaque()?;
                let name = r.opaque()?;
                let attrs = sattr3_parse(&mut r)?;
                let raw = fh_ino(fh);
                let compat = raw.filter(|i| v.nodes.contains_key(i));
                let d_ino = raw.filter(|i| v.nodes.get(i).map(|n| n.kind == Kind::Dir).unwrap_or(false));
                let d_ino = match d_ino {
                    Some(i) => i,
                    None => {
                        put_u32(out, NFSERR_NOTDIR);
                        v.wcc(store, compat, None, out);
                        return Ok(());
                    }
                };
                let pre_dir_attr = v.post_attr_bytes(store, Some(d_ino));
                match v.create(
                    d_ino,
                    name,
                    Kind::Dir,
                    attrs.mode.unwrap_or(0o755),
                    attrs.uid.unwrap_or(cred.uid),
                    attrs.gid.unwrap_or(cred.gid),
                ) {
                    Ok(n) => {
                        put_u32(out, NFS_OK);
                        v.fh3_into(n, out);
                        v.post_attr(store, Some(n), out);
                        v.wcc(store, Some(d_ino), Some(&pre_dir_attr), out);
                    }
                    Err(crate::vfs::CreateErr::Exists) => {
                        put_u32(out, NFSERR_EXIST);
                        v.wcc(store, Some(d_ino), None, out);
                    }
                    Err(crate::vfs::CreateErr::BadName) => {
                        put_u32(out, NFSERR_INVAL);
                        v.wcc(store, Some(d_ino), None, out);
                    }
                }
            }
            10 => {
                // SYMLINK
                let fh = r.opaque()?;
                let name = r.opaque()?;
                let _attrs = sattr3_parse(&mut r)?;
                let target = r.opaque()?;
                let raw = fh_ino(fh);
                let compat = raw.filter(|i| v.nodes.contains_key(i));
                let d_ino = raw.filter(|i| v.nodes.get(i).map(|n| n.kind == Kind::Dir).unwrap_or(false));
                let d_ino = match d_ino {
                    Some(i) => i,
                    None => {
                        put_u32(out, NFSERR_NOTDIR);
                        v.wcc(store, compat, None, out);
                        return Ok(());
                    }
                };
                let pre_dir_attr = v.post_attr_bytes(store, Some(d_ino));
                match v.create(d_ino, name, Kind::Symlink, 0o777, cred.uid, cred.gid) {
                    Ok(n) => {
                        if let Some(node) = v.nodes.get_mut(&n) {
                            node.target = target.to_vec();
                        }
                        put_u32(out, NFS_OK);
                        v.fh3_into(n, out);
                        v.post_attr(store, Some(n), out);
                        v.wcc(store, Some(d_ino), Some(&pre_dir_attr), out);
                    }
                    Err(crate::vfs::CreateErr::Exists) => {
                        put_u32(out, NFSERR_EXIST);
                        v.wcc(store, Some(d_ino), None, out);
                    }
                    Err(crate::vfs::CreateErr::BadName) => {
                        put_u32(out, NFSERR_INVAL);
                        v.wcc(store, Some(d_ino), None, out);
                    }
                }
            }
            11 => {
                // MKNOD unsupported
                let fh = r.opaque()?;
                let ino = fh_ino(fh).filter(|i| v.nodes.contains_key(i));
                put_u32(out, NFSERR_NOTSUPP);
                v.wcc(store, ino, None, out);
            }
            12 | 13 => {
                // REMOVE / RMDIR
                let fh = r.opaque()?;
                let name = r.opaque()?;
                let raw = fh_ino(fh);
                let compat = raw.filter(|i| v.nodes.contains_key(i));
                let d_ino = raw.filter(|i| v.nodes.get(i).map(|n| n.kind == Kind::Dir).unwrap_or(false));
                let d_ino = match d_ino {
                    Some(i) => i,
                    None => {
                        put_u32(out, NFSERR_NOTDIR);
                        v.wcc(store, compat, None, out);
                        return Ok(());
                    }
                };
                let n_ino = match v.lookup_child(d_ino, name) {
                    Some(i) => i,
                    None => {
                        put_u32(out, NFSERR_NOENT);
                        v.wcc(store, Some(d_ino), None, out);
                        return Ok(());
                    }
                };
                let n_kind = v.nodes[&n_ino].kind;
                if proc == 12 && n_kind == Kind::Dir {
                    put_u32(out, NFSERR_ISDIR);
                    v.wcc(store, Some(d_ino), None, out);
                    return Ok(());
                }
                if proc == 13 && n_kind != Kind::Dir {
                    put_u32(out, NFSERR_NOTDIR);
                    v.wcc(store, Some(d_ino), None, out);
                    return Ok(());
                }
                if n_kind == Kind::Dir && !v.nodes[&n_ino].children.is_empty() {
                    put_u32(out, NFSERR_NOTEMPTY);
                    v.wcc(store, Some(d_ino), None, out);
                    return Ok(());
                }
                let _ = v.unlink(store, d_ino, name);
                put_u32(out, NFS_OK);
                v.wcc(store, Some(d_ino), None, out);
            }
            14 => {
                // RENAME
                let ffh = r.opaque()?;
                let fname = r.opaque()?;
                let tfh = r.opaque()?;
                let tname = r.opaque()?;
                let fraw = fh_ino(ffh);
                let traw = fh_ino(tfh);
                let fcompat = fraw.filter(|i| v.nodes.contains_key(i));
                let tcompat = traw.filter(|i| v.nodes.contains_key(i));
                let f_ino = fraw.filter(|i| v.nodes.get(i).map(|n| n.kind == Kind::Dir).unwrap_or(false));
                let t_ino = traw.filter(|i| v.nodes.get(i).map(|n| n.kind == Kind::Dir).unwrap_or(false));
                let (fd_ino, td_ino) = match (f_ino, t_ino) {
                    (Some(a), Some(b)) => (a, b),
                    _ => {
                        put_u32(out, NFSERR_NOTDIR);
                        v.wcc(store, fcompat, None, out);
                        v.wcc(store, tcompat, None, out);
                        return Ok(());
                    }
                };
                let n_ino = match v.lookup_child(fd_ino, fname) {
                    Some(i) => i,
                    None => {
                        put_u32(out, NFSERR_NOENT);
                        v.wcc(store, Some(fd_ino), None, out);
                        v.wcc(store, Some(td_ino), None, out);
                        return Ok(());
                    }
                };
                let target_exists = v.nodes.get(&td_ino).map(|d| d.children.contains_key(tname)).unwrap_or(false);
                if target_exists {
                    if let Some(old) = v.lookup_child(td_ino, tname) {
                        if v.nodes.get(&old).map(|n| n.kind) == Some(Kind::Dir)
                            && v.nodes.get(&old).map(|n| !n.children.is_empty()).unwrap_or(false)
                        {
                            put_u32(out, NFSERR_NOTEMPTY);
                            v.wcc(store, Some(fd_ino), None, out);
                            v.wcc(store, Some(td_ino), None, out);
                            return Ok(());
                        }
                        let _ = v.unlink(store, td_ino, tname);
                    }
                }
                let moved_is_dir = v.nodes.get(&n_ino).map(|n| n.kind == Kind::Dir).unwrap_or(false);
                if let Some(fd) = v.nodes.get_mut(&fd_ino) {
                    fd.children.remove(fname);
                    if moved_is_dir {
                        fd.nlink = fd.nlink.saturating_sub(1);
                    }
                    fd.invalidate_sorted();
                    fd.touch();
                }
                if let Some(td) = v.nodes.get_mut(&td_ino) {
                    td.children.insert(tname.to_vec(), n_ino);
                    if moved_is_dir {
                        td.nlink = td.nlink.saturating_add(1);
                    }
                    td.invalidate_sorted();
                    td.touch();
                }
                if let Some(n) = v.nodes.get_mut(&n_ino) {
                    n.parent = td_ino;
                }
                put_u32(out, NFS_OK);
                v.wcc(store, Some(fd_ino), None, out);
                v.wcc(store, Some(td_ino), None, out);
            }
            15 => {
                // LINK：file fh / dir fh / name → 同一 inode 新增目录项（硬链接）
                let ffh = r.opaque()?;
                let dfh = r.opaque()?;
                let name = r.opaque()?;
                let fraw = fh_ino(ffh);
                let draw = fh_ino(dfh);
                let f_ino = fraw.filter(|i| v.nodes.contains_key(i));
                let d_ino = draw.filter(|i| v.nodes.get(i).map(|n| n.kind == Kind::Dir).unwrap_or(false));
                let (f_ino, d_ino) = match (f_ino, d_ino) {
                    (Some(a), Some(b)) => (a, b),
                    (None, _) => {
                        put_u32(out, NFSERR_NOENT);
                        v.wcc(store, draw.filter(|i| v.nodes.contains_key(i)), None, out);
                        return Ok(());
                    }
                    (_, None) => {
                        put_u32(out, NFSERR_NOTDIR);
                        v.wcc(store, draw.filter(|i| v.nodes.contains_key(i)), None, out);
                        return Ok(());
                    }
                };
                match v.link(f_ino, d_ino, name) {
                    Ok(()) => {
                        put_u32(out, NFS_OK);
                        v.post_attr(store, Some(f_ino), out);
                        v.wcc(store, Some(d_ino), None, out);
                    }
                    Err("exist") => {
                        put_u32(out, NFSERR_EXIST);
                        v.wcc(store, Some(d_ino), None, out);
                    }
                    Err("isdir") => {
                        put_u32(out, NFSERR_ISDIR);
                        v.wcc(store, Some(d_ino), None, out);
                    }
                    Err("notdir") => {
                        put_u32(out, NFSERR_NOTDIR);
                        v.wcc(store, Some(d_ino), None, out);
                    }
                    Err(_) => {
                        put_u32(out, NFSERR_INVAL);
                        v.wcc(store, Some(d_ino), None, out);
                    }
                }
            }
            21 => {
                // COMMIT
                let fh = r.opaque()?;
                let _off = r.u64()?;
                let _cnt = r.u32()?;
                let ino = fh_ino(fh).filter(|i| v.nodes.contains_key(i));
                match ino {
                    None => {
                        put_u32(out, NFSERR_NOENT);
                        v.wcc(store, None, None, out);
                    }
                    Some(i) => {
                        put_u32(out, NFS_OK);
                        v.wcc(store, Some(i), None, out);
                        out.extend_from_slice(&[0u8; 8]);
                    }
                }
            }
            _ => {
                put_u32(out, NFSERR_NOTSUPP);
            }
        }
        Ok(())
    }

    fn read_data(&self, args: &[u8], ctx: &mut ConnCtx, out: &mut Vec<u8>) {
        let mark = out.len();
        match self.read_data_inner(args, ctx, out) {
            Ok(()) => {}
            Err(()) => {
                out.truncate(mark);
                put_u32(out, NFSERR_IO);
                put_u32(out, 0);
            }
        }
    }

    fn read_data_inner(&self, args: &[u8], ctx: &mut ConnCtx, out: &mut Vec<u8>) -> Result<(), ()> {
        let store = &self.vfs.store;
        let o = self.plan_read(args)?;
        let data_start = Self::write_read_header(out, &o);
        let total_usize = o.total as usize;
        let pad = pad4(total_usize);
        out.reserve(total_usize + pad);
        if total_usize > 0 {
            let dst = unsafe { out.as_mut_ptr().add(data_start) };
            if store.read_direct() {
                store.execute_read_into(&o.plan, dst, total_usize, None, true).map_err(|_| ())?;
            } else {
                let stage = ctx.get_stage(store).map_err(|_| ())?;
                store.execute_read_into(&o.plan, dst, total_usize, Some(stage), false).map_err(|_| ())?;
            }
        }
        // execute_read_into 已覆盖 0..total_usize 全部字节（空洞写 0），此处才提升长度
        unsafe { out.set_len(data_start + total_usize) };
        if pad > 0 {
            out.extend_from_slice(&[0u8; 3][..pad]);
        }
        Ok(())
    }

    /// 锁内规划单个 READ（只持读锁规划，不执行 DMA），供顺序与批量路径共用。
    fn plan_read(&self, args: &[u8]) -> Result<ReadOutcome, ()> {
        let store = &self.vfs.store;
        let mut r = Reader::new(args);
        let fh = r.opaque().map_err(|_| ())?;
        let roff = r.u64().map_err(|_| ())?;
        let count = r.u32().map_err(|_| ())? as u64;
        let ino_opt = fh_ino(fh);
        let v = self.vfs.read();
        let ino = match ino_opt.filter(|i| v.nodes.contains_key(i)) {
            Some(i) => i,
            None => return Ok(Self::read_err(&v, store, NFSERR_NOENT, None)),
        };
        let kind = match v.nodes.get(&ino) {
            Some(n) => n.kind,
            None => return Ok(Self::read_err(&v, store, NFSERR_NOENT, None)),
        };
        if kind != Kind::File {
            return Ok(Self::read_err(&v, store, NFSERR_ISDIR, Some(ino)));
        }
        let cnt = count.min(1 << 22);
        let (plan, total, attr, size) = v.begin_io_read(store, ino, roff, cnt);
        Ok(ReadOutcome {
            status: NFS_OK,
            attr,
            plan,
            total: total as u32,
            eof: if roff + total >= size { 1 } else { 0 },
        })
    }

    fn read_err(v: &VfsInner, store: &Store, status: u32, ino: Option<u64>) -> ReadOutcome {
        let mut attr = Vec::with_capacity(88);
        v.post_attr(store, ino, &mut attr);
        ReadOutcome { status, attr, plan: Vec::new(), total: 0, eof: 0 }
    }

    /// 在 28B RPC 头之后写入 NFSv3 READ 响应固定头，返回数据区起始偏移。
    fn write_read_header(out: &mut Vec<u8>, o: &ReadOutcome) -> usize {
        put_u32(out, o.status);
        out.extend_from_slice(&o.attr);
        put_u32(out, o.total);
        put_u32(out, o.eof);
        put_u32(out, o.total);
        out.len()
    }

    /// 保序处理同连接连续的 NFSv3 READ：批量规划 + 有界 OpenCL 读 DMA 流水线。
    /// 返回已处理条数；非 READ 或异常时返回前缀条数，剩余由调用方顺序处理。
    pub fn handle_read_batch(
        &self,
        records: &[Vec<u8>],
        ctx: &mut ConnCtx,
        outs: &mut [Vec<u8>],
    ) -> usize {
        let n = records.len().min(outs.len());
        if n == 0 {
            return 0;
        }
        let store = &self.vfs.store;
        let mut outcomes: Vec<ReadOutcome> = Vec::with_capacity(n);
        for i in 0..n {
            let call = match parse_rpc_call(&records[i]) {
                Some(c) if c.prog == PROG_NFS && c.vers == 3 && c.proc == 6 => c,
                _ => return i,
            };
            let o = match self.plan_read(call.args) {
                Ok(o) => o,
                Err(()) => return i,
            };
            outs[i].clear();
            outs[i].extend_from_slice(&[0u8; 28]);
            let _ = Self::write_read_header(&mut outs[i], &o);
            outcomes.push(o);
        }
        let active: Vec<usize> = (0..n)
            .filter(|&i| outcomes[i].status == NFS_OK && outcomes[i].total > 0)
            .collect();
        if active.len() > 1 {
            // 第 0 项复用连接常驻 stage，其余从全局有界池租借；池不足时自动降级
            let mut lease = store.acquire_read_stages(active.len() - 1);
            let active_n = active.len().min(1 + lease.len());
            let mut stages: Vec<&mut Stage> = Vec::with_capacity(active_n);
            match ctx.get_stage(store) {
                Ok(s) => stages.push(s),
                Err(_) => return 0,
            }
            for s in lease.stages_mut().iter_mut().take(active_n - 1) {
                stages.push(s);
            }
            let mut items: Vec<ReadBatchItem<'_>> = Vec::with_capacity(active_n);
            for (st, &idx) in stages.into_iter().zip(active[..active_n].iter()) {
                let o = &outcomes[idx];
                let total = o.total as usize;
                let data_start = 28 + 4 + o.attr.len() + 12;
                let pad = pad4(total);
                outs[idx].reserve(total + pad);
                let dst = unsafe { outs[idx].as_mut_ptr().add(data_start) };
                items.push(ReadBatchItem {
                    plan: &o.plan,
                    dst,
                    total_len: total,
                    stage: Some(st),
                });
            }
            if let Err(e) = store.execute_read_batch(&mut items) {
                eprintln!("[vramfs] batch read failed: {}", e);
                return 0;
            }
            for &idx in &active[..active_n] {
                let o = &outcomes[idx];
                let total = o.total as usize;
                let data_start = 28 + 4 + o.attr.len() + 12;
                unsafe { outs[idx].set_len(data_start + total) };
                let pad = pad4(total);
                if pad > 0 {
                    outs[idx].extend_from_slice(&[0u8; 3][..pad]);
                }
            }
            return if active_n < active.len() { active[active_n] } else { n };
        }
        // 单请求或空读：逐条走既有路径
        for i in 0..n {
            let o = &outcomes[i];
            let total = o.total as usize;
            let data_start = 28 + 4 + o.attr.len() + 12;
            let pad = pad4(total);
            outs[i].reserve(total + pad);
            if total > 0 {
                let dst = unsafe { outs[i].as_mut_ptr().add(data_start) };
                if store.read_direct() {
                    if store.execute_read_into(&o.plan, dst, total, None, true).is_err() {
                        return i;
                    }
                } else {
                    let stage = match ctx.get_stage(store) {
                        Ok(s) => s,
                        Err(_) => return i,
                    };
                    if store.execute_read_into(&o.plan, dst, total, Some(stage), false).is_err() {
                        return i;
                    }
                }
            }
            unsafe { outs[i].set_len(data_start + total) };
            if pad > 0 {
                outs[i].extend_from_slice(&[0u8; 3][..pad]);
            }
        }
        n
    }

    fn commit_data(&self, args: &[u8], out: &mut Vec<u8>) {
        let store = &self.vfs.store;
        let mark = out.len();
        let parsed = (|| -> Result<(u64, bool), ()> {
            let mut r = Reader::new(args);
            let fh = r.opaque()?;
            let _off = r.u64()?;
            let _cnt = r.u32()?;
            let ino = fh_ino(fh);
            let v = self.vfs.read();
            match ino.filter(|i| v.nodes.contains_key(i)) {
                Some(i) => Ok((i, true)),
                None => Ok((0, false)),
            }
        })();
        let (ino, exists) = match parsed {
            Ok((i, b)) => (i, b),
            Err(()) => {
                out.truncate(mark);
                put_u32(out, NFSERR_INVAL);
                return;
            }
        };
        if !exists {
            let v = self.vfs.read();
            put_u32(out, NFSERR_NOENT);
            v.wcc(store, None, None, out);
            return;
        }
        // 等待写回 DMA 完成后回复 COMMIT（原子性/顺序保证；不持有 vfs 锁，避免阻塞元数据操作）
        store.commit_flush();
        let v = self.vfs.read();
        put_u32(out, NFS_OK);
        v.wcc(store, Some(ino), None, out);
        out.extend_from_slice(&[0u8; 8]);
    }

    fn write_data(&self, args: &[u8], ctx: &mut ConnCtx, out: &mut Vec<u8>) {
        let mark = out.len();
        match self.write_data_inner(args, ctx, out) {
            Ok(()) => {}
            Err(e) => {
                out.truncate(mark);
                let code = match e {
                    WriteErr::NoSpace => NFSERR_NOSPC,
                    WriteErr::Io => NFSERR_IO,
                };
                put_u32(out, code);
                let store = &self.vfs.store;
                let v = self.vfs.read();
                v.wcc(store, None, None, out);
            }
        }
    }

    fn write_data_inner(&self, args: &[u8], ctx: &mut ConnCtx, out: &mut Vec<u8>) -> Result<(), WriteErr> {
        let store = &self.vfs.store;
        let mut r = Reader::new(args);
        let fh = r.opaque().map_err(|_| WriteErr::Io)?;
        let woff = r.u64().map_err(|_| WriteErr::Io)?;
        let count = r.u32().map_err(|_| WriteErr::Io)? as usize;
        let _stable = r.u32().map_err(|_| WriteErr::Io)?;
        let opaque = r.opaque().map_err(|_| WriteErr::Io)?;
        let data = &opaque[..count.min(opaque.len())];
        let ino_raw = fh_ino(fh);
        let (plan, wcc, zeros) = {
            let mut v = self.vfs.write();
            let ino = match ino_raw.filter(|i| v.nodes.contains_key(i)) {
                Some(i) => i,
                None => {
                    put_u32(out, NFSERR_NOENT);
                    v.wcc(store, None, None, out);
                    return Ok(());
                }
            };
            if v.nodes[&ino].kind != Kind::File {
                put_u32(out, NFSERR_ISDIR);
                v.wcc(store, Some(ino), None, out);
                return Ok(());
            }
            v.begin_io_write(store, ino, woff, data.len())?
        };
        // 写锁外按序补零（早于后续写 DMA 入队，保证 in-order 队列一致性与旧路径等价）
        if !zeros.is_empty() {
            let tasks: Vec<(Arc<Slab>, usize, usize)> = zeros
                .iter()
                .map(|z| (Arc::clone(&z.slab), z.byte_off, z.len))
                .collect();
            store.apply_zeros(&tasks).map_err(|_| WriteErr::Io)?;
        }
        if !data.is_empty() {
            if store.can_write_async(data.len()) {
                store.submit_write_async(plan, data).map_err(|_| WriteErr::Io)?;
            } else {
                let stage = ctx.get_stage(store).map_err(|_| WriteErr::Io)?;
                store.execute_write(&plan, data, stage).map_err(|_| WriteErr::Io)?;
            }
        }
        put_u32(out, NFS_OK);
        out.extend_from_slice(&wcc);
        put_u32(out, data.len() as u32);
        put_u32(out, 2);
        out.extend_from_slice(&[0u8; 8]);
        Ok(())
    }
}

fn readdir(
    v: &VfsInner,
    store: &Store,
    d_ino: u64,
    cookie: u64,
    count: u32,
    plus: bool,
    out: &mut Vec<u8>,
) {
    // 按名排序目录项缓存：目录项多时（编译 target/依赖目录上千项）避免每次
    // READDIR 都克隆全部名字 + 排序，目录项变更时在各修改点 invalidate_sorted 失效。
    // 读锁下用 Node 内部 Mutex 按需构建，多个 READDIR/READDIRPLUS 可并发。
    let sorted_guard = match v.nodes.get(&d_ino) {
        Some(d) => {
            let mut g = d.sorted_names.lock().unwrap_or_else(|e| e.into_inner());
            if g.is_none() {
                let mut ns: Vec<Vec<u8>> = d.children.keys().cloned().collect();
                ns.sort();
                *g = Some(ns);
            }
            Some(g)
        }
        None => None,
    };
    let entries_len = sorted_guard
        .as_ref()
        .and_then(|g| g.as_ref())
        .map(|n| n.len())
        .unwrap_or(0);
    let start = cookie as usize;
    let base_mark = out.len();
    put_u32(out, NFS_OK);
    v.post_attr(store, Some(d_ino), out);
    out.extend_from_slice(&[0u8; 8]);
    let base_len = out.len() - base_mark;
    let budget: i64 = std::cmp::max(64, count as i64 - base_len as i64 - 64);
    let mut used: i64 = 0;
    let mut chosen: Vec<(usize, &Vec<u8>, u64)> = Vec::new();
    if let Some(dnode) = v.nodes.get(&d_ino) {
        if let Some(names) = sorted_guard.as_ref().and_then(|g| g.as_ref()) {
            for idx in start..names.len() {
                let name = &names[idx];
                let ino = match dnode.children.get(name.as_slice()).copied() {
                    Some(i) if v.nodes.contains_key(&i) => i,
                    _ => continue,
                };
                let mut eb_len = 8usize + 4 + name.len() + pad4(name.len());
                if plus {
                    eb_len += 88 + 16;
                }
                used += eb_len as i64 + 4 + 16;
                if !chosen.is_empty() && used > budget {
                    break;
                }
                chosen.push((idx, name, ino));
            }
        }
    }
    if chosen.is_empty() {
        put_u32(out, 0);
        put_u32(out, 1);
        return;
    }
    put_u32(out, 1);
    let total_chosen = chosen.len();
    for (i, (idx, name, ino)) in chosen.iter().enumerate() {
        put_u64(out, *ino);
        put_opaque(out, name);
        put_u64(out, (*idx as u64) + 1);
        if plus {
            v.post_attr(store, Some(*ino), out);
            v.post_fh(Some(*ino), out);
        }
        put_u32(out, if i + 1 < total_chosen { 1 } else { 0 });
    }
    let last_idx = chosen.last().unwrap().0;
    put_u32(out, if last_idx + 1 >= entries_len { 1 } else { 0 });
}
