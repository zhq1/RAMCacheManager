//! 最小 OpenCL FFI 封装：仅使用 macOS 自带 OpenCL.framework（无第三方 crate）。
//!
//! 关键性能设计：
//!   - VRAM 物理分配单元为 1MiB slab（cl_mem），内部再按 chunk 切槽，
//!     避免旧实现数千个 64KiB cl_mem 带来的驱动开销；
//!   - 队列锁只包住 clEnqueue* 提交，绝不在等待 DMA 时持锁；
//!   - 每个连接线程持有自己的 host-visible pinned stage buffer（映射一次长期复用），
//!     写入先 memcpy 到 stage 再异步 DMA，读取异步 DMA 到 stage 再拷贝，全程无 map/unmap 抖动。

use std::ffi::{c_uint, c_void};
use std::ptr;
use std::sync::{Arc, Mutex};

pub type ClInt = i32;
pub type ClMem = *mut c_void;
pub type ClEvent = *mut c_void;
pub type ClContext = *mut c_void;
pub type ClQueue = *mut c_void;
pub type ClDevice = *mut c_void;
pub type ClPlatform = *mut c_void;

pub const CL_SUCCESS: i32 = 0;
pub const CL_DEVICE_TYPE_GPU: u64 = 1 << 2;
pub const CL_DEVICE_NAME: u32 = 0x102B;
pub const CL_DEVICE_GLOBAL_MEM_SIZE: u32 = 0x101F;
pub const CL_DEVICE_MAX_MEM_ALLOC_SIZE: u32 = 0x1010;
pub const CL_PLATFORM_NAME: u32 = 0x0902;
pub const CL_MEM_READ_WRITE: u64 = 1 << 0;
pub const CL_MEM_ALLOC_HOST_PTR: u64 = 1 << 4;
pub const CL_MAP_READ: u64 = 1 << 0;
pub const CL_MAP_WRITE: u64 = 1 << 1;

#[link(name = "OpenCL", kind = "framework")]
extern "C" {
    fn clGetPlatformIDs(num_entries: c_uint, platforms: *mut ClPlatform, num_platforms: *mut c_uint) -> ClInt;
    fn clGetPlatformInfo(platform: ClPlatform, param: c_uint, size: usize, value: *mut c_void, size_ret: *mut usize) -> ClInt;
    fn clGetDeviceIDs(platform: ClPlatform, dev_type: u64, num_entries: c_uint, devices: *mut ClDevice, num_devices: *mut c_uint) -> ClInt;
    fn clGetDeviceInfo(device: ClDevice, param: c_uint, size: usize, value: *mut c_void, size_ret: *mut usize) -> ClInt;
    fn clCreateContext(props: *const isize, num_devices: c_uint, devices: *const ClDevice,
                       notify: *const c_void, user_data: *mut c_void, errcode: *mut ClInt) -> ClContext;
    fn clCreateCommandQueue(context: ClContext, device: ClDevice, props: u64, errcode: *mut ClInt) -> ClQueue;
    fn clCreateBuffer(context: ClContext, flags: u64, size: usize, host_ptr: *mut c_void, errcode: *mut ClInt) -> ClMem;
    fn clEnqueueWriteBuffer(queue: ClQueue, mem: ClMem, blocking: u32, offset: usize, size: usize,
                            ptr: *const c_void, num_events: c_uint, wait_list: *const ClEvent,
                            event: *mut ClEvent) -> ClInt;
    fn clEnqueueReadBuffer(queue: ClQueue, mem: ClMem, blocking: u32, offset: usize, size: usize,
                           ptr: *mut c_void, num_events: c_uint, wait_list: *const ClEvent,
                           event: *mut ClEvent) -> ClInt;
    fn clEnqueueMapBuffer(queue: ClQueue, mem: ClMem, blocking: u32, flags: u64, offset: usize, size: usize,
                          num_events: c_uint, wait_list: *const ClEvent, event: *mut ClEvent,
                          errcode: *mut ClInt) -> *mut c_void;
    fn clEnqueueUnmapMemObject(queue: ClQueue, mem: ClMem, mapped: *mut c_void,
                               num_events: c_uint, wait_list: *const ClEvent, event: *mut ClEvent) -> ClInt;
    fn clFlush(queue: ClQueue) -> ClInt;
    fn clFinish(queue: ClQueue) -> ClInt;
    fn clWaitForEvents(num: c_uint, events: *const ClEvent) -> ClInt;
    fn clReleaseEvent(event: ClEvent) -> ClInt;
    fn clReleaseMemObject(mem: ClMem) -> ClInt;
    fn clReleaseCommandQueue(queue: ClQueue) -> ClInt;
    fn clReleaseContext(context: ClContext) -> ClInt;
}

pub fn is_integrated_device(name: &str) -> bool {
    let n = name.to_ascii_lowercase();
    ["intel", "iris", "uhd", "hd graphics", "apple", "mali", "adreno", "videocore"]
        .iter()
        .any(|h| n.contains(h))
}

#[derive(Clone)]
pub struct DeviceInfo {
    pub platform: ClPlatform,
    pub platform_name: String,
    pub dev: ClDevice,
    pub name: String,
    pub global: u64,
    pub max_alloc: u64,
}

pub fn gpu_devices() -> Vec<DeviceInfo> {
    let mut out = Vec::new();
    let mut n: c_uint = 0;
    let rc = unsafe { clGetPlatformIDs(0, ptr::null_mut(), &mut n) };
    if rc != CL_SUCCESS || n == 0 {
        return out;
    }
    let mut plats: Vec<ClPlatform> = vec![ptr::null_mut(); n as usize];
    let rc = unsafe { clGetPlatformIDs(n, plats.as_mut_ptr(), &mut n) };
    if rc != CL_SUCCESS {
        return out;
    }
    plats.truncate(n as usize);
    for plat in plats {
        let pname = platform_name(plat);
        let mut nd: c_uint = 0;
        let rc = unsafe { clGetDeviceIDs(plat, CL_DEVICE_TYPE_GPU, 0, ptr::null_mut(), &mut nd) };
        if rc != CL_SUCCESS || nd == 0 {
            continue;
        }
        let mut devs: Vec<ClDevice> = vec![ptr::null_mut(); nd as usize];
        let rc = unsafe { clGetDeviceIDs(plat, CL_DEVICE_TYPE_GPU, nd, devs.as_mut_ptr(), &mut nd) };
        if rc != CL_SUCCESS {
            continue;
        }
        devs.truncate(nd as usize);
        for dev in devs {
            let name = device_string(dev, CL_DEVICE_NAME);
            let global = device_u64(dev, CL_DEVICE_GLOBAL_MEM_SIZE);
            let max_alloc = device_u64(dev, CL_DEVICE_MAX_MEM_ALLOC_SIZE);
            out.push(DeviceInfo { platform: plat, platform_name: pname.clone(), dev, name, global, max_alloc });
        }
    }
    out
}

fn platform_name(plat: ClPlatform) -> String {
    let mut buf = [0u8; 256];
    let mut sz: usize = 0;
    let rc = unsafe { clGetPlatformInfo(plat, CL_PLATFORM_NAME, buf.len(), buf.as_mut_ptr() as *mut c_void, &mut sz) };
    if rc != CL_SUCCESS {
        return String::new();
    }
    let end = buf.iter().position(|&b| b == 0).unwrap_or(buf.len());
    String::from_utf8_lossy(&buf[..end]).into_owned()
}

fn device_string(dev: ClDevice, param: u32) -> String {
    let mut buf = [0u8; 256];
    let mut sz: usize = 0;
    let rc = unsafe { clGetDeviceInfo(dev, param, buf.len(), buf.as_mut_ptr() as *mut c_void, &mut sz) };
    if rc != CL_SUCCESS {
        return String::new();
    }
    let end = buf.iter().position(|&b| b == 0).unwrap_or(buf.len());
    String::from_utf8_lossy(&buf[..end]).into_owned()
}

fn device_u64(dev: ClDevice, param: u32) -> u64 {
    let mut val: u64 = 0;
    let mut sz: usize = 0;
    let rc = unsafe { clGetDeviceInfo(dev, param, 8, &mut val as *mut u64 as *mut c_void, &mut sz) };
    if rc != CL_SUCCESS { 0 } else { val }
}

/// 选出独显：排除核显/统一内存 GPU，按显存降序（与原 Python 版一致）。
pub fn pick_discrete_device(prefer_name: Option<&str>) -> Result<DeviceInfo, String> {
    let mut devs: Vec<DeviceInfo> = gpu_devices().into_iter().filter(|d| !is_integrated_device(&d.name)).collect();
    if devs.is_empty() {
        return Err("no discrete OpenCL GPU device available (integrated GPU excluded)".to_string());
    }
    if let Some(p) = prefer_name {
        let pl = p.to_ascii_lowercase();
        let hit: Vec<DeviceInfo> = devs.iter().filter(|d| d.name.to_ascii_lowercase().contains(&pl)).cloned().collect();
        if !hit.is_empty() {
            devs = hit;
        }
    }
    devs.sort_by(|a, b| b.global.cmp(&a.global).then(b.max_alloc.cmp(&a.max_alloc)));
    Ok(devs.remove(0))
}

/// OpenCL 上下文/命令队列/共享零缓冲。
/// 队列提交用 `queue_mu` 串行化（仅包住 enqueue），等待在锁外完成。
pub struct ClCtx {
    pub device_name: String,
    pub platform_name: String,
    pub gpu_global: u64,
    context: ClContext,
    queue: ClQueue,
    queue_mu: Mutex<()>,
    zero_mem: ClMem,
    zero_ptr: *mut u8,
    zero_len: usize,
}

unsafe impl Send for ClCtx {}
unsafe impl Sync for ClCtx {}

impl ClCtx {
    pub fn new(dev: &DeviceInfo, zero_len: usize) -> Result<ClCtx, String> {
        let mut err: ClInt = 0;
        let context = unsafe {
            clCreateContext(ptr::null(), 1, &dev.dev, ptr::null(), ptr::null_mut(), &mut err)
        };
        if context.is_null() || err != CL_SUCCESS {
            return Err(format!("clCreateContext failed: {}", err));
        }
        let queue = unsafe { clCreateCommandQueue(context, dev.dev, 0, &mut err) };
        if queue.is_null() || err != CL_SUCCESS {
            unsafe { clReleaseContext(context) };
            return Err(format!("clCreateCommandQueue failed: {}", err));
        }
        let zero_mem = unsafe {
            clCreateBuffer(context, CL_MEM_READ_WRITE | CL_MEM_ALLOC_HOST_PTR, zero_len, ptr::null_mut(), &mut err)
        };
        if zero_mem.is_null() || err != CL_SUCCESS {
            unsafe {
                clReleaseCommandQueue(queue);
                clReleaseContext(context);
            }
            return Err(format!("clCreateBuffer(zero) failed: {}", err));
        }
        let mut err2: ClInt = 0;
        let zero_ptr = unsafe {
            clEnqueueMapBuffer(queue, zero_mem, 1, CL_MAP_READ | CL_MAP_WRITE, 0, zero_len, 0, ptr::null(), ptr::null_mut(), &mut err2)
        } as *mut u8;
        if zero_ptr.is_null() || err2 != CL_SUCCESS {
            unsafe {
                clReleaseMemObject(zero_mem);
                clReleaseCommandQueue(queue);
                clReleaseContext(context);
            }
            return Err(format!("clEnqueueMapBuffer(zero) failed: {}", err2));
        }
        unsafe { ptr::write_bytes(zero_ptr, 0, zero_len) };
        Ok(ClCtx {
            device_name: dev.name.clone(),
            platform_name: dev.platform_name.clone(),
            gpu_global: dev.global,
            context,
            queue,
            queue_mu: Mutex::new(()),
            zero_mem,
            zero_ptr,
            zero_len,
        })
    }

    pub fn create_buffer(&self, flags: u64, size: usize) -> Result<ClMem, String> {
        let mut err: ClInt = 0;
        let mem = unsafe { clCreateBuffer(self.context, flags, size, ptr::null_mut(), &mut err) };
        if mem.is_null() || err != CL_SUCCESS {
            return Err(format!("clCreateBuffer failed: {}", err));
        }
        Ok(mem)
    }

    pub fn release_mem(&self, mem: ClMem) {
        if !mem.is_null() {
            unsafe { clReleaseMemObject(mem) };
        }
    }

    pub fn map_buffer(&self, mem: ClMem, len: usize, flags: u64) -> Result<*mut u8, String> {
        let mut err: ClInt = 0;
        let ptr = unsafe {
            clEnqueueMapBuffer(self.queue, mem, 1, flags, 0, len, 0, ptr::null(), ptr::null_mut(), &mut err)
        } as *mut u8;
        if ptr.is_null() || err != CL_SUCCESS {
            return Err(format!("clEnqueueMapBuffer failed: {}", err));
        }
        Ok(ptr)
    }

    /// 解除 stage 映射并等待完成（仅连接关闭/资源释放时调用）。
    pub fn unmap_blocking(&self, mem: ClMem, ptr: *mut u8) {
        let _g = self.queue_mu.lock().unwrap_or_else(|e| e.into_inner());
        unsafe {
            clEnqueueUnmapMemObject(self.queue, mem, ptr as *mut c_void, 0, ptr::null(), ptr::null_mut());
            let _ = clFinish(self.queue);
        }
    }

    /// 异步写显存（不等待）；调用方拿 event 去 wait_event。
    pub fn write_async(&self, mem: ClMem, offset: usize, len: usize, src: *const u8) -> Result<ClEvent, String> {
        let mut ev: ClEvent = ptr::null_mut();
        let rc;
        {
            let _g = self.queue_mu.lock().unwrap_or_else(|e| e.into_inner());
            rc = unsafe {
                clEnqueueWriteBuffer(self.queue, mem, 0, offset, len, src as *const c_void, 0, ptr::null(), &mut ev)
            };
            if rc == CL_SUCCESS {
                unsafe { clFlush(self.queue) };
            }
        }
        if rc != CL_SUCCESS {
            return Err(format!("clEnqueueWriteBuffer failed: {}", rc));
        }
        Ok(ev)
    }

    pub fn read_async(&self, mem: ClMem, offset: usize, len: usize, dst: *mut u8) -> Result<ClEvent, String> {
        let mut ev: ClEvent = ptr::null_mut();
        let rc;
        {
            let _g = self.queue_mu.lock().unwrap_or_else(|e| e.into_inner());
            rc = unsafe {
                clEnqueueReadBuffer(self.queue, mem, 0, offset, len, dst as *mut c_void, 0, ptr::null(), &mut ev)
            };
            if rc == CL_SUCCESS {
                unsafe { clFlush(self.queue) };
            }
        }
        if rc != CL_SUCCESS {
            return Err(format!("clEnqueueReadBuffer failed: {}", rc));
        }
        Ok(ev)
    }

    /// 入队零块 DMA（不等待，不返回 event）：新槽部分覆盖写前补零，随后写数据在同一 in-order 队列中天然排在其后。
    pub fn enqueue_zero(&self, mem: ClMem, offset: usize, len: usize) -> Result<(), String> {
        let n = len.min(self.zero_len);
        let rc;
        {
            let _g = self.queue_mu.lock().unwrap_or_else(|e| e.into_inner());
            rc = unsafe {
                clEnqueueWriteBuffer(self.queue, mem, 0, offset, n, self.zero_ptr as *const c_void, 0, ptr::null(), ptr::null_mut())
            };
            if rc == CL_SUCCESS {
                let _ = unsafe { clFlush(self.queue) };
            }
        }
        if rc != CL_SUCCESS {
            return Err(format!("clEnqueueWriteBuffer(zero) failed: {}", rc));
        }
        Ok(())
    }

    pub fn wait_event(&self, ev: ClEvent) -> Result<(), String> {
        if ev.is_null() {
            return Ok(());
        }
        let rc = unsafe { clWaitForEvents(1, &ev) };
        unsafe { clReleaseEvent(ev) };
        if rc != CL_SUCCESS {
            return Err(format!("clWaitForEvents failed: {}", rc));
        }
        Ok(())
    }

    /// 一次等待多个事件（同 in-order 队列，一次等待即全部完成），并释放全部 event 句柄。
    pub fn wait_events(&self, evs: &[ClEvent]) -> Result<(), String> {
        if evs.is_empty() {
            return Ok(());
        }
        let rc = unsafe { clWaitForEvents(evs.len() as u32, evs.as_ptr()) };
        for &ev in evs {
            if !ev.is_null() {
                unsafe { clReleaseEvent(ev) };
            }
        }
        if rc != CL_SUCCESS {
            return Err(format!("clWaitForEvents failed: {}", rc));
        }
        Ok(())
    }

    pub fn write_sync(&self, mem: ClMem, offset: usize, len: usize, src: *const u8) -> Result<(), String> {
        let ev = self.write_async(mem, offset, len, src)?;
        self.wait_event(ev)
    }

    pub fn read_sync(&self, mem: ClMem, offset: usize, len: usize, dst: *mut u8) -> Result<(), String> {
        let ev = self.read_async(mem, offset, len, dst)?;
        self.wait_event(ev)
    }
}

impl Drop for ClCtx {
    fn drop(&mut self) {
        let _g = self.queue_mu.lock().unwrap_or_else(|e| e.into_inner());
        unsafe {
            if !self.zero_ptr.is_null() && !self.zero_mem.is_null() {
                clEnqueueUnmapMemObject(self.queue, self.zero_mem, self.zero_ptr as *mut c_void, 0, ptr::null(), ptr::null_mut());
                let _ = clFinish(self.queue);
            }
            if !self.zero_mem.is_null() {
                clReleaseMemObject(self.zero_mem);
            }
            if !self.queue.is_null() {
                clReleaseCommandQueue(self.queue);
            }
            if !self.context.is_null() {
                clReleaseContext(self.context);
            }
        }
    }
}

/// 主机可见 pinned 暂存缓冲（每个连接线程持有并使用）。
/// 所有权在连接线程 / write-behind 队列 / reaper 线程之间转移，同一时刻仅一方访问，故可 Send。
pub struct Stage {
    cl: Option<Arc<ClCtx>>,
    mem: ClMem,
    pub ptr: *mut u8,
    pub len: usize,
    host: Vec<u8>,
}

unsafe impl Send for Stage {}

impl Stage {
    pub fn vram(cl: &Arc<ClCtx>, len: usize) -> Result<Stage, String> {
        let mem = cl.create_buffer(CL_MEM_READ_WRITE | CL_MEM_ALLOC_HOST_PTR, len)?;
        let ptr = match cl.map_buffer(mem, len, CL_MAP_READ | CL_MAP_WRITE) {
            Ok(p) => p,
            Err(e) => {
                cl.release_mem(mem);
                return Err(e);
            }
        };
        Ok(Stage { cl: Some(Arc::clone(cl)), mem, ptr, len, host: Vec::new() })
    }

    pub fn host(len: usize) -> Stage {
        let mut host = vec![0u8; len];
        let ptr = host.as_mut_ptr();
        Stage { cl: None, mem: ptr::null_mut(), ptr, len, host }
    }
}

impl Drop for Stage {
    fn drop(&mut self) {
        if let Some(cl) = &self.cl {
            if !self.mem.is_null() {
                cl.unmap_blocking(self.mem, self.ptr);
                cl.release_mem(self.mem);
            }
        }
        let _ = &self.host;
    }
}
