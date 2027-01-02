//! 显存/主机块存储：1MiB slab 物理分配 + chunk 逻辑槽 + 跨槽合并 DMA。
//!
//! 与旧 Python 版的核心差异：
//!   1. 物理分配单元是 slab（默认 1MiB），一个 cl_mem 承载多个 64KiB chunk 槽，
//!      避免上千个微小 cl_mem 的驱动分配/释放与提交开销；
//!   2. pin/unpin 只保护槽不被并发释放，DMA 完全在锁外进行；
//!   3. 同一请求内相邻槽合并为一次大 DMA（256KiB/1MiB 请求通常 1 次 DMA 完成）；
//!   4. 新槽不再分配即整块清零：从未写过的槽读直接返回 0，部分覆盖写才按槽补零。

use std::collections::HashMap;
use std::ptr;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::mpsc::{self, Receiver, Sender};
use std::sync::{Arc, Condvar, Mutex, Weak};
use std::thread;
use std::time::Duration;

use crate::cl::{pick_discrete_device, ClCtx, ClEvent, ClMem, Stage, CL_MEM_READ_WRITE};

pub struct Slab {
    cl: Option<Arc<ClCtx>>,
    mem: usize, // cl_mem；Host 后端为 0
    host: Option<Mutex<Vec<u8>>>,
    pub slab_bytes: usize,
}

unsafe impl Send for Slab {}
unsafe impl Sync for Slab {}

impl Drop for Slab {
    fn drop(&mut self) {
        if let Some(cl) = &self.cl {
            if self.mem != 0 {
                cl.release_mem(self.mem as ClMem);
            }
        }
    }
}

struct SlotInfo {
    slab_idx: usize,
    slot_idx: usize,
    refs: u32,
    pending_free: bool,
    valid: bool,
}

struct Meta {
    slabs: Vec<Option<Arc<Slab>>>,
    slab_free: Vec<Vec<bool>>,
    open_slabs: Vec<usize>,
    slots: HashMap<u64, SlotInfo>,
    next_id: u64,
    used: usize,
    max_bytes: usize,
    max_slots: usize,
}

pub struct Store {
    pub chunk: usize,
    pub slab_bytes: usize,
    pub slots_per_slab: usize,
    pub kind: &'static str,
    cl: Option<Arc<ClCtx>>,
    device: String,
    platform: String,
    gpu_global: u64,
    hard_limit: usize,
    meta: Mutex<Meta>,
    // 写回异步化（write-behind）：写请求入队后即回复，DMA 完成由 reaper 回收 stage 与槽引用。
    // 所有 GPU 操作共用同一 in-order 队列，后续 READ 入队天然排在此前 WRITE 之后，读一致性由队列顺序保证。
    wb_tx: Option<Sender<Completion>>,
    wb_idle: Mutex<Vec<Stage>>,
    wb_cv: Condvar,
    wb_total: AtomicUsize,
    wb_max: usize,
    wb_outstanding: AtomicUsize,
    wb_commit_mu: Mutex<()>,
    wb_commit_cv: Condvar,
    // 读流水线有界共享 stage 池：跨连接复用，限制额外 pinned 主机内存总量（默认 ≤8MiB）
    read_stage_idle: Mutex<Vec<Stage>>,
    read_stage_total: AtomicUsize,
    read_stage_max: usize,
}

/// 读流水线临时 stage 租约：离开作用域自动归还池中，不随连接数线性增长。
pub struct ReadStageLease {
    store: Option<Arc<Store>>,
    stages: Vec<Stage>,
}

impl ReadStageLease {
    pub fn len(&self) -> usize {
        self.stages.len()
    }
    pub fn stages_mut(&mut self) -> &mut [Stage] {
        &mut self.stages
    }
}

impl Drop for ReadStageLease {
    fn drop(&mut self) {
        if let Some(s) = self.store.take() {
            let mut idle = s.read_stage_idle.lock().unwrap_or_else(|e| e.into_inner());
            idle.extend(self.stages.drain(..));
        }
    }
}

struct Completion {
    cl: Arc<ClCtx>,
    event: *mut std::ffi::c_void,
    stage: Stage,
    handles: Vec<SlotHandle>,
}

unsafe impl Send for Completion {}

pub struct SlotHandle {
    store: Arc<Store>,
    slab: Arc<Slab>,
    pub slot_idx: usize,
    slot_id: u64,
}

impl SlotHandle {
    pub fn slab(&self) -> &Arc<Slab> {
        &self.slab
    }
    pub fn slab_mem(&self) -> usize {
        self.slab.mem
    }
}

impl Drop for SlotHandle {
    fn drop(&mut self) {
        self.store.unpin(self.slot_id);
    }
}

pub struct ReadPiece {
    /// None 表示空洞/未写槽：输出缓冲已预清零，无需 DMA。
    pub handle: Option<SlotHandle>,
    pub slot_off: usize,
    pub dst_off: usize,
    pub len: usize,
}

/// 批量读流水线中的单个请求：DMA 统一入队后再等待，隐藏单次 OpenCL 提交/等待延迟。
pub struct ReadBatchItem<'a> {
    pub plan: &'a [ReadPiece],
    pub dst: *mut u8,
    pub total_len: usize,
    pub stage: Option<&'a mut Stage>,
}

pub struct WritePiece {
    pub handle: SlotHandle,
    pub slot_off: usize,
    pub src_off: usize,
    pub len: usize,
}

pub struct StoreInfo {
    pub kind: &'static str,
    pub device: String,
    pub platform: String,
    pub gpu_global_mib: u64,
    pub chunk_bytes: usize,
    pub quota_bytes: usize,
    pub hard_limit: usize,
    pub used_bytes: usize,
    pub allocated_chunks: usize,
}

fn env_usize(name: &str, default: usize) -> usize {
    std::env::var(name).ok().and_then(|v| v.trim().parse::<usize>().ok()).filter(|&v| v > 0).unwrap_or(default)
}

fn env_f64(name: &str, default: f64) -> f64 {
    std::env::var(name).ok().and_then(|v| v.trim().parse::<f64>().ok()).filter(|&v| v > 0.0 && v <= 1.0).unwrap_or(default)
}

impl Store {
    pub fn new_vram(max_bytes: usize, chunk_bytes: usize, prefer: Option<&str>) -> Result<Arc<Store>, String> {
        if chunk_bytes == 0 || chunk_bytes % 4096 != 0 {
            return Err("chunk_bytes must be 4KiB aligned".to_string());
        }
        let dev = pick_discrete_device(prefer)?;
        if (chunk_bytes as u64) > dev.max_alloc {
            return Err("chunk_bytes larger than device max_alloc".to_string());
        }
        let ratio = env_f64("WB_VRAM_USABLE_RATIO", 0.72);
        let device_cap = (dev.global as f64 * ratio) as usize;
        let limit = max_bytes.min(device_cap);
        if limit < chunk_bytes {
            return Err("max_bytes smaller than chunk_bytes".to_string());
        }
        let slab_kib = env_usize("WB_VRAM_SLAB_KIB", 1024);
        let mut slab_bytes = slab_kib.saturating_mul(1024);
        if slab_bytes < chunk_bytes {
            slab_bytes = chunk_bytes;
        }
        // slab 大小向下取整到 chunk 整数倍（保证槽不跨 slab）
        let slots_per_slab = (slab_bytes / chunk_bytes).max(1);
        slab_bytes = slots_per_slab * chunk_bytes;

        let cl = Arc::new(ClCtx::new(&dev, slab_bytes)?);
        let max_slots = (limit / chunk_bytes).max(1);
        let wb_max = env_usize("WB_VRAM_WRITE_STAGES", 16).clamp(2, 32);
        let (tx, rx) = mpsc::channel::<Completion>();
        let store = Arc::new(Store {
            chunk: chunk_bytes,
            slab_bytes,
            slots_per_slab,
            kind: "vram",
            cl: Some(cl),
            device: dev.name.clone(),
            platform: dev.platform_name.clone(),
            gpu_global: dev.global,
            hard_limit: limit,
            meta: Mutex::new(Meta {
                slabs: Vec::new(),
                slab_free: Vec::new(),
                open_slabs: Vec::new(),
                slots: HashMap::new(),
                next_id: 1,
                used: 0,
                max_bytes: limit,
                max_slots,
            }),
            wb_tx: Some(tx),
            wb_idle: Mutex::new(Vec::new()),
            wb_cv: Condvar::new(),
            wb_total: AtomicUsize::new(0),
            wb_max,
            wb_outstanding: AtomicUsize::new(0),
            wb_commit_mu: Mutex::new(()),
            wb_commit_cv: Condvar::new(),
            read_stage_idle: Mutex::new(Vec::new()),
            read_stage_total: AtomicUsize::new(0),
            read_stage_max: env_usize("WB_VRAM_READ_STAGE_MAX", 8).min(16),
        });
        let weak = Arc::downgrade(&store);
        thread::Builder::new()
            .name("wb-reaper".to_string())
            .spawn(move || wb_reaper(rx, weak))
            .map_err(|e| format!("spawn write reaper failed: {}", e))?;
        Ok(store)
    }

    pub fn new_host(max_bytes: usize, chunk_bytes: usize) -> Arc<Store> {
        let chunk = if chunk_bytes == 0 { 1 << 20 } else { chunk_bytes };
        let slab_bytes = chunk;
        let max_slots = (max_bytes / chunk).max(1);
        Arc::new(Store {
            chunk,
            slab_bytes,
            slots_per_slab: 1,
            kind: "host",
            cl: None,
            device: "host-memory".to_string(),
            platform: String::new(),
            gpu_global: 0,
            hard_limit: max_bytes,
            meta: Mutex::new(Meta {
                slabs: Vec::new(),
                slab_free: Vec::new(),
                open_slabs: Vec::new(),
                slots: HashMap::new(),
                next_id: 1,
                used: 0,
                max_bytes,
                max_slots,
            }),
            wb_tx: None,
            wb_idle: Mutex::new(Vec::new()),
            wb_cv: Condvar::new(),
            wb_total: AtomicUsize::new(0),
            wb_max: 0,
            wb_outstanding: AtomicUsize::new(0),
            wb_commit_mu: Mutex::new(()),
            wb_commit_cv: Condvar::new(),
            read_stage_idle: Mutex::new(Vec::new()),
            read_stage_total: AtomicUsize::new(0),
            read_stage_max: env_usize("WB_VRAM_READ_STAGE_MAX", 8).min(16),
        })
    }

    fn create_slab(&self) -> Result<Arc<Slab>, String> {
        match &self.cl {
            Some(cl) => {
                let mem = cl.create_buffer(CL_MEM_READ_WRITE, self.slab_bytes)?;
                Ok(Arc::new(Slab {
                    cl: Some(Arc::clone(cl)),
                    mem: mem as usize,
                    host: None,
                    slab_bytes: self.slab_bytes,
                }))
            }
            None => Ok(Arc::new(Slab {
                cl: None,
                mem: 0,
                host: Some(Mutex::new(vec![0u8; self.slab_bytes])),
                slab_bytes: self.slab_bytes,
            })),
        }
    }

    pub fn alloc_slot(self: &Arc<Self>) -> Result<u64, ()> {
        self.alloc_slot_near(None)
    }

    fn mark_slot_used(m: &mut Meta, si: usize, pos: usize) {
        if let Some(v) = m.slab_free.get_mut(si) {
            if pos < v.len() {
                v[pos] = false;
            }
            if !v.iter().any(|&f| f) {
                m.open_slabs.retain(|&x| x != si);
            } else if !m.open_slabs.contains(&si) {
                m.open_slabs.push(si);
            }
        }
    }

    /// 分配槽并优先保持同文件内块连续：
    /// 1) 紧邻前一块 `prev` 的下一个槽空闲则直接用（顺序文件在 slab 内连续 → 单次 DMA）；
    /// 2) `prev` 相邻槽被占/已满时改选其它空闲 slab，不在 `prev` 所在 slab 内插空；
    /// 3) 无 `prev`（新文件首块）或仍无可用则沿用全局 open slab 打包；最后新建 slab。
    pub fn alloc_slot_near(self: &Arc<Self>, prev: Option<u64>) -> Result<u64, ()> {
        let mut m = self.meta.lock().unwrap_or_else(|e| e.into_inner());
        if m.used >= m.max_slots {
            return Err(());
        }
        let mut chosen: Option<(usize, usize)> = None;
        let mut prev_slab: Option<usize> = None;
        if let Some(pid) = prev {
            if let Some(info) = m.slots.get(&pid) {
                let psi = info.slab_idx;
                prev_slab = Some(psi);
                let next = info.slot_idx + 1;
                if next < self.slots_per_slab
                    && m.slab_free.get(psi).map(|v| v[next]).unwrap_or(false)
                {
                    chosen = Some((psi, next));
                }
            }
        }
        if chosen.is_none() && prev_slab.is_some() {
            let psi = prev_slab.unwrap();
            for &si in m.open_slabs.iter().rev() {
                if si == psi {
                    continue;
                }
                if let Some(v) = m.slab_free.get(si) {
                    if let Some(pos) = v.iter().position(|&f| f) {
                        chosen = Some((si, pos));
                        break;
                    }
                }
            }
        }
        if chosen.is_none() && prev_slab.is_none() {
            while let Some(&si) = m.open_slabs.last() {
                if let Some(v) = m.slab_free.get(si) {
                    if let Some(pos) = v.iter().position(|&f| f) {
                        chosen = Some((si, pos));
                        break;
                    }
                }
                m.open_slabs.pop();
            }
        }
        let (slab_idx, slot_idx) = match chosen {
            Some(x) => x,
            None => {
                let slab = match self.create_slab() {
                    Ok(s) => s,
                    Err(_) => return Err(()),
                };
                m.slabs.push(Some(slab));
                m.slab_free.push(vec![true; self.slots_per_slab]);
                let idx = m.slabs.len() - 1;
                m.open_slabs.push(idx);
                (idx, 0)
            }
        };
        Self::mark_slot_used(&mut m, slab_idx, slot_idx);
        let id = m.next_id;
        m.next_id += 1;
        m.slots.insert(id, SlotInfo { slab_idx, slot_idx, refs: 0, pending_free: false, valid: false });
        m.used += 1;
        Ok(id)
    }

    fn remove_slot_locked(&self, m: &mut Meta, id: u64) -> Option<Arc<Slab>> {
        let info = m.slots.remove(&id)?;
        m.used = m.used.saturating_sub(1);
        if let Some(Some(_)) = m.slabs.get(info.slab_idx) {
            m.slab_free[info.slab_idx][info.slot_idx] = true;
            if !m.open_slabs.contains(&info.slab_idx) {
                m.open_slabs.push(info.slab_idx);
            }
            if m.slab_free[info.slab_idx].iter().all(|&f| f) {
                let slab = m.slabs[info.slab_idx].take();
                m.slab_free[info.slab_idx] = vec![false; self.slots_per_slab];
                m.open_slabs.retain(|&x| x != info.slab_idx);
                return slab;
            }
        }
        None
    }

    pub fn free_slot(&self, id: u64) {
        let drop_slab;
        {
            let mut m = self.meta.lock().unwrap_or_else(|e| e.into_inner());
            let refs = match m.slots.get(&id) {
                Some(info) => info.refs,
                None => return,
            };
            if refs > 0 {
                if let Some(info) = m.slots.get_mut(&id) {
                    info.pending_free = true;
                }
                return;
            }
            drop_slab = self.remove_slot_locked(&mut m, id);
        }
        drop(drop_slab);
    }

    fn unpin(&self, id: u64) {
        let drop_slab;
        {
            let mut m = self.meta.lock().unwrap_or_else(|e| e.into_inner());
            let (refs, pending) = match m.slots.get(&id) {
                Some(info) => (info.refs, info.pending_free),
                None => return,
            };
            let refs = refs.saturating_sub(1);
            if let Some(info) = m.slots.get_mut(&id) {
                info.refs = refs;
            }
            if refs == 0 && pending {
                drop_slab = self.remove_slot_locked(&mut m, id);
            } else {
                return;
            }
        }
        drop(drop_slab);
    }

    fn pin_inner(self: &Arc<Self>, id: u64, for_write: bool) -> Option<(SlotHandle, bool)> {
        let mut m = self.meta.lock().unwrap_or_else(|e| e.into_inner());
        let (slab_idx, slot_idx, was_valid) = {
            let info = m.slots.get_mut(&id)?;
            if info.pending_free {
                return None;
            }
            info.refs += 1;
            let wv = info.valid;
            if for_write {
                info.valid = true;
            }
            (info.slab_idx, info.slot_idx, wv)
        };
        let slab = match m.slabs.get(slab_idx).and_then(|s| s.as_ref()) {
            Some(s) => Arc::clone(s),
            None => {
                if let Some(info) = m.slots.get_mut(&id) {
                    info.refs -= 1;
                }
                return None;
            }
        };
        Some((
            SlotHandle { store: Arc::clone(self), slab, slot_idx, slot_id: id },
            was_valid,
        ))
    }

    /// 读路径 pin：返回 (handle, valid)。valid=false 表示从未写入过，读回全 0，无需 DMA。
    pub fn pin_read(self: &Arc<Self>, id: u64) -> Option<(SlotHandle, bool)> {
        self.pin_inner(id, false)
    }

    /// 写路径 pin：返回 (handle, was_valid)。首次写入的槽 valid 置 true。
    pub fn pin_write(self: &Arc<Self>, id: u64) -> Option<(SlotHandle, bool)> {
        self.pin_inner(id, true)
    }

    pub fn zero_slot_range(&self, handle: &SlotHandle, off: usize, len: usize) -> Result<(), String> {
        self.zero_slot_by_slab(&handle.slab, handle.slot_idx * self.chunk + off, len)
    }

    /// 按 slab 内字节偏移补零（不依赖 SlotHandle，供锁外补零任务使用；调用方需持有对应槽 pin）。
    pub fn zero_slot_by_slab(&self, slab: &Arc<Slab>, byte_off: usize, len: usize) -> Result<(), String> {
        if len == 0 {
            return Ok(());
        }
        match &self.cl {
            Some(cl) => cl.enqueue_zero(slab.mem as ClMem, byte_off, len),
            None => {
                if let Some(host) = &slab.host {
                    let mut v = host.lock().unwrap_or_else(|e| e.into_inner());
                    for b in &mut v[byte_off..byte_off + len] {
                        *b = 0;
                    }
                }
                Ok(())
            }
        }
    }

    /// 锁外批量补零：按序提交到同一 in-order 队列，必须早于后续写 DMA 调用。
    pub fn apply_zeros(&self, tasks: &[(Arc<Slab>, usize, usize)]) -> Result<(), String> {
        for (slab, byte_off, len) in tasks {
            self.zero_slot_by_slab(slab, *byte_off, *len)?;
        }
        Ok(())
    }

    pub fn new_stage(&self) -> Result<Stage, String> {
        match &self.cl {
            Some(cl) => Stage::vram(cl, self.slab_bytes),
            None => Ok(Stage::host(self.slab_bytes)),
        }
    }

    /// VRAM 直读开关：默认经 pinned stage 中转（实测比直接 DMA 入可分页 Vec 输出快约 20%，
    /// 因 pageable 缓冲在驱动内部仍需 bounce 拷贝）；`WB_VRAM_READ_DIRECT=1` 可切直读做 A/B 验证。
    pub fn read_direct(&self) -> bool {
        use std::sync::OnceLock;
        static V: OnceLock<bool> = OnceLock::new();
        self.cl.is_some()
            && *V.get_or_init(|| {
                std::env::var("WB_VRAM_READ_DIRECT")
                    .map(|v| v.trim() == "1" || v.eq_ignore_ascii_case("true"))
                    .unwrap_or(false)
            })
    }

    /// 读流水线租用额外 pinned stage（总量受 read_stage_max 限制，离开作用域自动归还）。
    pub fn acquire_read_stages(self: &Arc<Self>, want: usize) -> ReadStageLease {
        let mut stages = Vec::with_capacity(want.min(self.read_stage_max));
        if want > 0 {
            let mut idle = self.read_stage_idle.lock().unwrap_or_else(|e| e.into_inner());
            while stages.len() < want {
                if let Some(s) = idle.pop() {
                    stages.push(s);
                    continue;
                }
                if self.read_stage_total.load(Ordering::SeqCst) >= self.read_stage_max {
                    break;
                }
                self.read_stage_total.fetch_add(1, Ordering::SeqCst);
                drop(idle);
                match self.new_stage() {
                    Ok(s) => stages.push(s),
                    Err(_) => {
                        self.read_stage_total.fetch_sub(1, Ordering::SeqCst);
                        break;
                    }
                }
                idle = self.read_stage_idle.lock().unwrap_or_else(|e| e.into_inner());
            }
        }
        ReadStageLease { store: Some(Arc::clone(self)), stages }
    }

    /// 将 `pieces` 按 `dst_off` 连续覆盖 `0..total_len` 写入 `dst`。
    /// 空洞/未写槽写 0；`direct=true` 时 VRAM 直接 DMA 到 `dst`，否则先 DMA 到 pinned stage 再拷贝。
    /// 调用方保证 dst 指向至少 total_len 字节的可写内存（如 Vec::reserve 后的 spare）。
    pub fn execute_read_into(
        &self,
        pieces: &[ReadPiece],
        dst: *mut u8,
        total_len: usize,
        mut stage: Option<&mut Stage>,
        direct: bool,
    ) -> Result<(), String> {
        // pieces 必须连续覆盖 0..total_len，确保返回后 dst 每个字节均已初始化
        let mut cur = 0usize;
        for p in pieces {
            if p.dst_off != cur || p.dst_off.saturating_add(p.len) > total_len {
                return Err("invalid read plan".to_string());
            }
            cur += p.len;
        }
        if cur != total_len {
            return Err("read plan incomplete".to_string());
        }
        match &self.cl {
            None => {
                for p in pieces {
                    let d = unsafe { dst.add(p.dst_off) };
                    match &p.handle {
                        Some(h) => {
                            if let Some(host) = &h.slab.host {
                                let v = host.lock().unwrap_or_else(|e| e.into_inner());
                                let base = h.slot_idx * self.chunk + p.slot_off;
                                unsafe {
                                    ptr::copy_nonoverlapping(v[base..base + p.len].as_ptr(), d, p.len);
                                }
                            } else {
                                unsafe { ptr::write_bytes(d, 0, p.len) };
                            }
                        }
                        None => unsafe { ptr::write_bytes(d, 0, p.len) },
                    }
                }
                Ok(())
            }
            Some(cl) => {
                let mut i = 0usize;
                while i < pieces.len() {
                    let p = &pieces[i];
                    let h = match &p.handle {
                        Some(h) => h,
                        None => {
                            unsafe { ptr::write_bytes(dst.add(p.dst_off), 0, p.len) };
                            i += 1;
                            continue;
                        }
                    };
                    let run_start = h.slot_idx * self.chunk + p.slot_off;
                    let mut run_len = p.len;
                    let mut cur_end = run_start + p.len;
                    let run_dst_off = p.dst_off;
                    let mut j = i + 1;
                    while j < pieces.len() {
                        let q = &pieces[j];
                        let qh = match &q.handle {
                            Some(qh) => qh,
                            None => break,
                        };
                        if !Arc::ptr_eq(&h.slab, &qh.slab) {
                            break;
                        }
                        let qmem = qh.slot_idx * self.chunk + q.slot_off;
                        if qmem != cur_end || run_len + q.len > self.slab_bytes {
                            break;
                        }
                        if q.dst_off != run_dst_off + run_len {
                            break;
                        }
                        run_len += q.len;
                        cur_end += q.len;
                        j += 1;
                    }
                    if run_len > self.slab_bytes {
                        return Err("slab run too large".to_string());
                    }
                    if direct {
                        cl.read_sync(h.slab.mem as ClMem, run_start, run_len, unsafe {
                            dst.add(run_dst_off)
                        })?;
                    } else {
                        let st = stage
                            .as_deref_mut()
                            .ok_or_else(|| "read stage required".to_string())?;
                        if run_len > st.len {
                            return Err("stage too small".to_string());
                        }
                        cl.read_sync(h.slab.mem as ClMem, run_start, run_len, st.ptr)?;
                        unsafe {
                            ptr::copy_nonoverlapping(st.ptr, dst.add(run_dst_off), run_len);
                        }
                    }
                    i = j;
                }
                Ok(())
            }
        }
    }

    /// 批量读：多个请求的 OpenCL 读 DMA 一次性入队，再统一等待与回拷，
    /// 用有界的 stage/事件数换取隐藏单次 enqueue+wait 延迟；返回前所有 dst 均初始化完成。
    pub fn execute_read_batch(&self, items: &mut [ReadBatchItem<'_>]) -> Result<(), String> {
        if items.is_empty() {
            return Ok(());
        }
        for it in items.iter() {
            let mut cur = 0usize;
            for p in it.plan {
                if p.dst_off != cur || p.dst_off.saturating_add(p.len) > it.total_len {
                    return Err("invalid read plan".to_string());
                }
                cur += p.len;
            }
            if cur != it.total_len {
                return Err("read plan incomplete".to_string());
            }
        }
        let cl = match &self.cl {
            None => {
                for it in items.iter() {
                    self.execute_read_into(it.plan, it.dst, it.total_len, None, false)?;
                }
                return Ok(());
            }
            Some(c) => c,
        };
        if self.read_direct() {
            for it in items.iter() {
                self.execute_read_into(it.plan, it.dst, it.total_len, None, true)?;
            }
            return Ok(());
        }
        let mut events: Vec<ClEvent> = Vec::new();
        let mut copies: Vec<(usize, *const u8, usize, usize)> = Vec::new();
        for (idx, it) in items.iter_mut().enumerate() {
            let plan = it.plan;
            let dst = it.dst;
            let total_len = it.total_len;
            let st = match it.stage.as_deref_mut() {
                Some(s) => s,
                None => return Err("read stage required".to_string()),
            };
            if total_len > 0 && st.len < self.slab_bytes {
                return Err("stage too small".to_string());
            }
            let mut i = 0usize;
            while i < plan.len() {
                let p = &plan[i];
                let h = match &p.handle {
                    Some(h) => h,
                    None => {
                        unsafe { ptr::write_bytes(dst.add(p.dst_off), 0, p.len) };
                        i += 1;
                        continue;
                    }
                };
                let run_start = h.slot_idx * self.chunk + p.slot_off;
                let mut run_len = p.len;
                let mut cur_end = run_start + p.len;
                let run_dst_off = p.dst_off;
                let mut j = i + 1;
                while j < plan.len() {
                    let q = &plan[j];
                    let qh = match &q.handle {
                        Some(qh) => qh,
                        None => break,
                    };
                    if !Arc::ptr_eq(&h.slab, &qh.slab) {
                        break;
                    }
                    let qmem = qh.slot_idx * self.chunk + q.slot_off;
                    if qmem != cur_end || run_len + q.len > self.slab_bytes || q.dst_off != run_dst_off + run_len {
                        break;
                    }
                    run_len += q.len;
                    cur_end += q.len;
                    j += 1;
                }
                if run_len > st.len {
                    return Err("stage too small".to_string());
                }
                let ev = cl.read_async(h.slab.mem as ClMem, run_start, run_len, st.ptr)?;
                events.push(ev);
                copies.push((idx, st.ptr as *const u8, run_dst_off, run_len));
                i = j;
            }
        }
        // 一次等待全部事件（in-order 队列），并统一 release 所有 event 句柄
        cl.wait_events(&events)?;
        for (idx, sptr, off, len) in copies {
            unsafe { ptr::copy_nonoverlapping(sptr, items[idx].dst.add(off), len) };
        }
        Ok(())
    }

    pub fn execute_read(
        &self,
        pieces: &[ReadPiece],
        out: &mut [u8],
        stage: &mut Stage,
    ) -> Result<(), String> {
        let total: usize = pieces.iter().map(|p| p.len).sum();
        if total > out.len() {
            return Err("out too small".to_string());
        }
        self.execute_read_into(pieces, out.as_mut_ptr(), total, Some(stage), false)
    }

    pub fn execute_write(&self, pieces: &[WritePiece], data: &[u8], stage: &mut Stage) -> Result<(), String> {
        match &self.cl {
            None => {
                for p in pieces {
                    if let Some(host) = &p.handle.slab.host {
                        let mut v = host.lock().unwrap_or_else(|e| e.into_inner());
                        let base = p.handle.slot_idx * self.chunk + p.slot_off;
                        v[base..base + p.len].copy_from_slice(&data[p.src_off..p.src_off + p.len]);
                    }
                }
                Ok(())
            }
            Some(cl) => {
                let mut i = 0usize;
                while i < pieces.len() {
                    let p = &pieces[i];
                    let h = &p.handle;
                    let run_start = h.slot_idx * self.chunk + p.slot_off;
                    let mut run_len = p.len;
                    let mut cur_end = run_start + p.len;
                    let mut j = i + 1;
                    while j < pieces.len() {
                        let q = &pieces[j];
                        let qh = &q.handle;
                        if !Arc::ptr_eq(&h.slab, &qh.slab) {
                            break;
                        }
                        let qmem = qh.slot_idx * self.chunk + q.slot_off;
                        if qmem != cur_end || run_len + q.len > self.slab_bytes {
                            break;
                        }
                        run_len += q.len;
                        cur_end += q.len;
                        j += 1;
                    }
                    if run_len > stage.len {
                        return Err("stage too small".to_string());
                    }
                    for k in i..j {
                        let q = &pieces[k];
                        let qmem = q.handle.slot_idx * self.chunk + q.slot_off;
                        let off = qmem - run_start;
                        let src = &data[q.src_off..q.src_off + q.len];
                        unsafe {
                            ptr::copy_nonoverlapping(src.as_ptr(), stage.ptr.add(off), q.len);
                        }
                    }
                    cl.write_sync(h.slab.mem as ClMem, run_start, run_len, stage.ptr)?;
                    i = j;
                }
                Ok(())
            }
        }
    }

    pub fn can_write_async(&self, len: usize) -> bool {
        self.cl.is_some() && len > 0 && len <= self.slab_bytes && self.wb_tx.is_some()
    }

    fn wb_acquire_stage(&self) -> Result<Stage, String> {
        let cl = self.cl.as_ref().ok_or_else(|| "not vram store".to_string())?;
        loop {
            let mut idle = self.wb_idle.lock().unwrap_or_else(|e| e.into_inner());
            if let Some(s) = idle.pop() {
                return Ok(s);
            }
            if self.wb_total.load(Ordering::SeqCst) < self.wb_max {
                self.wb_total.fetch_add(1, Ordering::SeqCst);
                drop(idle);
                match Stage::vram(cl, self.slab_bytes) {
                    Ok(s) => return Ok(s),
                    Err(e) => {
                        self.wb_total.fetch_sub(1, Ordering::SeqCst);
                        self.wb_cv.notify_one();
                        return Err(e);
                    }
                }
            }
            let g = self.wb_cv.wait(idle).unwrap_or_else(|e| e.into_inner());
            drop(g);
        }
    }

    fn wb_recycle(&self, stage: Stage) {
        let mut idle = self.wb_idle.lock().unwrap_or_else(|e| e.into_inner());
        idle.push(stage);
        self.wb_cv.notify_one();
    }

    fn wb_done(&self) {
        self.wb_outstanding.fetch_sub(1, Ordering::SeqCst);
        let _g = self.wb_commit_mu.lock().unwrap_or_else(|e| e.into_inner());
        self.wb_commit_cv.notify_all();
    }

    /// 异步提交写（数据拷贝进 stage 并入队后立即返回，不等待 DMA）。
    /// 仅适用于单次写长度 <= slab_bytes 的 VRAM 路径；否则调用方回退同步 execute_write。
    pub fn submit_write_async(self: &Arc<Self>, plan: Vec<WritePiece>, data: &[u8]) -> Result<(), String> {
        let cl = self.cl.as_ref().ok_or_else(|| "not vram store".to_string())?.clone();
        if plan.is_empty() || data.is_empty() {
            return Ok(());
        }
        if data.len() > self.slab_bytes {
            return Err("write larger than slab".to_string());
        }
        let mut stage = self.wb_acquire_stage()?;
        // 1) 按 slab 连续段合并 DMA 描述（只借用 plan，不取得 handle 所有权）
        let mut runs: Vec<(usize, usize, usize, usize)> = Vec::new(); // (slab_mem, mem_start, len, stage_src_off)
        let mut i = 0usize;
        while i < plan.len() {
            let p = &plan[i];
            let h = &p.handle;
            let run_start = h.slot_idx * self.chunk + p.slot_off;
            let mut run_len = p.len;
            let mut cur_end = run_start + p.len;
            let mut j = i + 1;
            while j < plan.len() {
                let q = &plan[j];
                let qh = &q.handle;
                if !Arc::ptr_eq(&h.slab, &qh.slab) {
                    break;
                }
                let qmem = qh.slot_idx * self.chunk + q.slot_off;
                if qmem != cur_end || run_len + q.len > self.slab_bytes {
                    break;
                }
                run_len += q.len;
                cur_end += q.len;
                j += 1;
            }
            runs.push((h.slab.mem, run_start, run_len, p.src_off));
            i = j;
        }
        // 2) 数据拷贝进 stage（相对偏移与 data 内偏移一致）
        for p in &plan {
            let src = &data[p.src_off..p.src_off + p.len];
            unsafe {
                ptr::copy_nonoverlapping(src.as_ptr(), stage.ptr.add(p.src_off), p.len);
            }
        }
        // 3) 入队所有 DMA（同队列按序执行；仅等待最后一个 event）
        let mut last_ev: *mut std::ffi::c_void = ptr::null_mut();
        for (slab_mem, mem_start, run_len, src_off) in &runs {
            let src_ptr = unsafe { stage.ptr.add(*src_off) };
            match cl.write_async(*slab_mem as ClMem, *mem_start, *run_len, src_ptr) {
                Ok(ev) => last_ev = ev,
                Err(e) => {
                    if !last_ev.is_null() {
                        let _ = cl.wait_event(last_ev);
                    }
                    self.wb_recycle(stage);
                    return Err(e); // plan 在此 drop，handle 正常 unpin
                }
            }
        }
        // 4) handle 所有权转移给 Completion，由 reaper 在 DMA 完成后 unpin
        let handles: Vec<SlotHandle> = plan.into_iter().map(|p| p.handle).collect();
        let comp = Completion { cl, event: last_ev, stage, handles };
        self.wb_outstanding.fetch_add(1, Ordering::SeqCst);
        if let Some(tx) = &self.wb_tx {
            if let Err(err) = tx.send(comp) {
                let c = err.0;
                let _ = c.cl.wait_event(c.event);
                drop(c.handles);
                self.wb_recycle(c.stage);
                self.wb_done();
            }
            Ok(())
        } else {
            Err("write-behind disabled".to_string())
        }
    }

    /// 等待所有异步写 DMA 完成（COMMIT / 优雅退出前调用）。
    pub fn commit_flush(&self) {
        let mut g = self.wb_commit_mu.lock().unwrap_or_else(|e| e.into_inner());
        while self.wb_outstanding.load(Ordering::SeqCst) > 0 {
            let (ng, _tz) = self.wb_commit_cv.wait_timeout(g, Duration::from_millis(50)).unwrap_or_else(|e| e.into_inner());
            g = ng;
        }
    }

    pub fn chunk_bytes(&self) -> usize {
        self.chunk
    }
    /// NFS FSINFO 向客户端声明的单次 RPC 最大读写尺寸。
    ///
    /// 历史实现用 chunk_bytes(64KiB) 或 256KiB 作为上限，导致 macOS NFS 客户端把大块读写
    /// 拆成过多小 RPC：单 RPC 的 TCP/OpenCL 往返与等待开销成为主瓶颈。
    /// 本机实测（R9 M370X，64MiB 原始 NFS，批深度 4~8）：
    ///   256KiB 读 ~0.31-0.49 GiB/s、写 ~0.27-0.40 GiB/s；
    ///   512KiB 读 ~0.55-0.69 GiB/s、写 ~0.63-0.64 GiB/s；
    ///   1MiB   读 ~0.81-0.92 GiB/s、写 ~0.90 GiB/s。
    /// 因此默认提升到 1MiB 以冲击 GB/s 级吞吐；小文件/随机负载可按需用
    /// `WB_VRAM_NFS_MAX_IO_KIB=256` 回退。范围仍夹在 [4KiB, 4MiB]。
    pub fn max_io_bytes(&self) -> usize {
        let kib = env_usize("WB_VRAM_NFS_MAX_IO_KIB", 1024);
        kib.saturating_mul(1024).clamp(4096, 4 << 20)
    }


    pub fn used_bytes(&self) -> usize {
        self.meta.lock().unwrap_or_else(|e| e.into_inner()).used * self.chunk
    }

    pub fn allocated_chunks(&self) -> usize {
        self.meta.lock().unwrap_or_else(|e| e.into_inner()).used
    }

    pub fn max_bytes(&self) -> usize {
        self.meta.lock().unwrap_or_else(|e| e.into_inner()).max_bytes
    }

    pub fn hard_limit(&self) -> usize {
        self.hard_limit
    }

    /// 动态配额：<= hard_limit 且不低于当前已占用槽容量（与原 Python 语义一致）。
    pub fn set_quota(&self, max_bytes: usize) -> usize {
        let mut m = self.meta.lock().unwrap_or_else(|e| e.into_inner());
        let mut limit = max_bytes.min(self.hard_limit).max(self.chunk);
        limit = limit.max(m.used * self.chunk);
        m.max_bytes = limit;
        m.max_slots = (limit / self.chunk).max(1);
        limit
    }

    pub fn info(&self) -> StoreInfo {
        let m = self.meta.lock().unwrap_or_else(|e| e.into_inner());
        StoreInfo {
            kind: self.kind,
            device: self.device.clone(),
            platform: self.platform.clone(),
            gpu_global_mib: self.gpu_global >> 20,
            chunk_bytes: self.chunk,
            quota_bytes: m.max_bytes,
            hard_limit: self.hard_limit,
            used_bytes: m.used * self.chunk,
            allocated_chunks: m.used,
        }
    }

    pub fn device_name(&self) -> &str {
        &self.device
    }

    pub fn platform_name(&self) -> &str {
        &self.platform
    }

    pub fn gpu_global_mib(&self) -> u64 {
        self.gpu_global >> 20
    }
}

fn wb_reaper(rx: Receiver<Completion>, weak: Weak<Store>) {
    while let Ok(c) = rx.recv() {
        let _ = c.cl.wait_event(c.event);
        drop(c.handles);
        if let Some(st) = weak.upgrade() {
            st.wb_recycle(c.stage);
            st.wb_done();
        }
    }
}
