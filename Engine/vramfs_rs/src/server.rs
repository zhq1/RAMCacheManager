//! NFSv3 TCP 服务端：线程级并发连接 + 每连接顺序处理（保留单连接请求顺序语义）。

use std::collections::VecDeque;
use std::ffi::c_void;
use std::io::{Read, Write};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::os::unix::io::AsRawFd;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant};

use crate::nfs::{frame_reply, is_nfs_v3_read, parse_rpc_call, read_request_count, Accept, ConnCtx, Handler};
use crate::store::Store;

const SOL_SOCKET: i32 = 0xffff;
const SO_SNDBUF: i32 = 0x1001;
const SO_RCVBUF: i32 = 0x1002;
const SO_KEEPALIVE: i32 = 0x0008;
const IPPROTO_TCP: i32 = 6;
const TCP_KEEPIDLE: i32 = 0x10;
const TCP_KEEPINTVL: i32 = 0x101;
const TCP_KEEPCNT: i32 = 0x102;
const SOCK_BUF: i32 = 4 << 20;
/// 自适应批量阈值：单次 READ >=128KiB 才做预取合并（大块顺序吞吐优先）；
/// 更小的随机/元数据读立即单发，避免额外等待，保低延迟。
const ADAPTIVE_BATCH_MIN_READ: u32 = 128 * 1024;

#[repr(C)]
struct PollFd {
    fd: i32,
    events: i16,
    revents: i16,
}
const POLLIN: i16 = 0x0001;

extern "C" {
    fn setsockopt(fd: i32, level: i32, name: i32, value: *const c_void, len: u32) -> i32;
    fn poll(fds: *mut PollFd, nfds: u32, timeout: i32) -> i32;
    #[link_name = "read"]
    fn posix_read(fd: i32, buf: *mut c_void, count: usize) -> isize;
}

/// 非阻塞探测 socket 是否已有可读数据；仅用于读流水线的有界预取，空闲时不产生轮询线程。
fn readable_now(fd: i32) -> bool {
    let mut p = PollFd { fd, events: POLLIN, revents: 0 };
    unsafe { poll(&mut p, 1, 0) > 0 && (p.revents & POLLIN) != 0 }
}

/// 读流水线深度：默认 4，上限 8；`WB_VRAM_READ_PIPELINE=1` 关闭批量预取。
/// 1MiB RPC 下深度 4~8 可把原始吞吐推到 ~0.9-1.0 GiB/s；额外 stage 由全局池约束。
fn read_pipeline() -> usize {
    use std::sync::OnceLock;
    static V: OnceLock<usize> = OnceLock::new();
    *V.get_or_init(|| {
        std::env::var("WB_VRAM_READ_PIPELINE")
            .ok()
            .and_then(|s| s.trim().parse::<usize>().ok())
            .unwrap_or(4)
            .clamp(1, 8)
    })
}

/// 直接 recv 进 Vec 的 spare capacity，避免每次 RPC 先 memset 整块（256KiB）再覆盖写。
/// 只有 read 完整成功后才 set_len，失败/EOF 时长度保持不变，不暴露未初始化内存。
fn read_exact_raw(stream: &TcpStream, dst: *mut u8, len: usize) -> std::io::Result<()> {
    let fd = stream.as_raw_fd();
    let mut got = 0usize;
    while got < len {
        let n = unsafe { posix_read(fd, dst.add(got) as *mut c_void, len - got) };
        if n > 0 {
            got += n as usize;
            continue;
        }
        if n == 0 {
            return Err(std::io::Error::new(
                std::io::ErrorKind::UnexpectedEof,
                "unexpected eof",
            ));
        }
        let e = std::io::Error::last_os_error();
        if e.kind() == std::io::ErrorKind::Interrupted {
            continue;
        }
        return Err(e);
    }
    Ok(())
}

fn tune_socket(stream: &TcpStream) {
    let fd = stream.as_raw_fd();
    unsafe {
        let b = SOCK_BUF;
        setsockopt(fd, SOL_SOCKET, SO_SNDBUF, &b as *const i32 as *const c_void, 4);
        setsockopt(fd, SOL_SOCKET, SO_RCVBUF, &b as *const i32 as *const c_void, 4);
        let one: i32 = 1;
        setsockopt(fd, SOL_SOCKET, SO_KEEPALIVE, &one as *const i32 as *const c_void, 4);
        let kidle: i32 = 15;
        let kintvl: i32 = 5;
        let kcnt: i32 = 3;
        setsockopt(fd, IPPROTO_TCP, TCP_KEEPIDLE, &kidle as *const i32 as *const c_void, 4);
        setsockopt(fd, IPPROTO_TCP, TCP_KEEPINTVL, &kintvl as *const i32 as *const c_void, 4);
        setsockopt(fd, IPPROTO_TCP, TCP_KEEPCNT, &kcnt as *const i32 as *const c_void, 4);
    }
}

pub struct Server {
    pub nfs_port: u16,
    pub mount_port: u16,
    running: Arc<AtomicBool>,
}

impl Server {
    pub fn start(
        handler: Arc<Handler>,
        store: Arc<Store>,
        port: u16,
        mount_port: u16,
        verbose: bool,
    ) -> Result<Server, String> {
        let nfs = TcpListener::bind(("127.0.0.1", port)).map_err(|e| format!("bind nfs {}: {}", port, e))?;
        let mount = TcpListener::bind(("127.0.0.1", mount_port)).map_err(|e| format!("bind mount {}: {}", mount_port, e))?;
        nfs.set_nonblocking(true).map_err(|e| e.to_string())?;
        mount.set_nonblocking(true).map_err(|e| e.to_string())?;
        let nfs_port = nfs.local_addr().map_err(|e| e.to_string())?.port();
        let mount_port = mount.local_addr().map_err(|e| e.to_string())?.port();
        let running = Arc::new(AtomicBool::new(true));
        for (listener, tag) in [(nfs, "nfs"), (mount, "mount")] {
            let running_c = Arc::clone(&running);
            let handler_c = Arc::clone(&handler);
            let store_c = Arc::clone(&store);
            thread::Builder::new()
                .name(format!("accept-{}", tag))
                .spawn(move || accept_loop(listener, tag, running_c, handler_c, store_c, verbose))
                .map_err(|e| e.to_string())?;
        }
        Ok(Server { nfs_port, mount_port, running })
    }

    pub fn stop(&self) {
        self.running.store(false, Ordering::SeqCst);
    }
}

fn accept_loop(
    listener: TcpListener,
    tag: &'static str,
    running: Arc<AtomicBool>,
    handler: Arc<Handler>,
    store: Arc<Store>,
    verbose: bool,
) {
    while running.load(Ordering::SeqCst) {
        match listener.accept() {
            Ok((stream, addr)) => {
                let _ = stream.set_nonblocking(false);
                let handler_c = Arc::clone(&handler);
                let store_c = Arc::clone(&store);
                let running_c = Arc::clone(&running);
                let res = thread::Builder::new()
                    .name(format!("conn-{}", tag))
                    .stack_size(1 << 20)
                    .spawn(move || conn_loop(stream, handler_c, store_c, verbose, tag, addr, running_c));
                if let Err(e) = res {
                    eprintln!("[vramfs] spawn conn failed: {}", e);
                }
            }
            Err(ref e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                thread::sleep(Duration::from_millis(50));
            }
            Err(e) => {
                eprintln!("[vramfs] accept {} error: {}", tag, e);
                thread::sleep(Duration::from_millis(50));
            }
        }
    }
}

fn read_record(stream: &mut TcpStream, buf: &mut Vec<u8>) -> std::io::Result<bool> {
    buf.clear();
    let mut hdr = [0u8; 4];
    loop {
        let mut got = 0usize;
        while got < 4 {
            let n = stream.read(&mut hdr[got..])?;
            if n == 0 {
                return Ok(false);
            }
            got += n;
        }
        let h = u32::from_be_bytes(hdr);
        let len = (h & 0x7fff_ffff) as usize;
        if len > (16 << 20) {
            return Err(std::io::Error::new(std::io::ErrorKind::InvalidData, "record too large"));
        }
        if len > 0 {
            let start = buf.len();
            buf.reserve(len);
            let ptr = unsafe { buf.as_mut_ptr().add(start) };
            read_exact_raw(stream, ptr, len)?;
            unsafe { buf.set_len(start + len) };
        }
        if h & 0x8000_0000 != 0 {
            return Ok(true);
        }
    }
}

fn build_reply(
    handler: &Handler,
    ctx: &mut ConnCtx,
    msg: &[u8],
    out: &mut Vec<u8>,
    verbose: bool,
) -> bool {
    let call = match parse_rpc_call(msg) {
        Some(c) => c,
        None => return false,
    };
    out.clear();
    out.extend_from_slice(&[0u8; 28]); // 4B record header + 24B RPC reply header
    let accept = handler.handle(call.prog, call.vers, call.proc, call.args, call.cred, out, ctx);
    let accept_stat: u32 = match accept {
        Accept::Success => 0,
        Accept::ProgUnavail => 1,
        Accept::ProgMismatch => 2,
        Accept::ProcUnavail => 3,
    };
    frame_reply(call.xid, accept_stat, out);
    if verbose {
        eprintln!(
            "[vramfs] xid={} prog={} v{} proc={} args={}B -> {}B",
            call.xid, call.prog, call.vers, call.proc, call.args.len(), out.len()
        );
    }
    true
}

fn conn_loop(
    mut stream: TcpStream,
    handler: Arc<Handler>,
    store: Arc<Store>,
    verbose: bool,
    tag: &'static str,
    addr: SocketAddr,
    running: Arc<AtomicBool>,
) {
    let _ = stream.set_nodelay(true);
    tune_socket(&stream);
    let mut ctx = ConnCtx::new();
    let pipeline = read_pipeline();
    let mut bufs: Vec<Vec<u8>> = (0..pipeline + 1).map(|_| Vec::with_capacity(4096)).collect();
    let mut outs: Vec<Vec<u8>> = (0..pipeline).map(|_| Vec::with_capacity(4096)).collect();
    let mut recs: Vec<Vec<u8>> = Vec::with_capacity(pipeline);
    let mut pending: VecDeque<Vec<u8>> = VecDeque::with_capacity(pipeline + 1);
    let fd = stream.as_raw_fd();
    while running.load(Ordering::SeqCst) {
        let mut first = match pending.pop_front() {
            Some(v) => v,
            None => {
                let mut b = bufs.pop().unwrap_or_else(|| Vec::with_capacity(4096));
                match read_record(&mut stream, &mut b) {
                    Ok(true) => b,
                    Ok(false) => {
                        bufs.push(b);
                        break;
                    }
                    Err(e) => {
                        eprintln!("[vramfs] conn closed {} {}: {}", tag, addr, e);
                        bufs.push(b);
                        break;
                    }
                }
            }
        };
        if !is_nfs_v3_read(&first) {
            let t0 = Instant::now();
            let ok = build_reply(&handler, &mut ctx, &first, &mut outs[0], verbose);
            let dt = t0.elapsed();
            if dt.as_secs_f64() >= 2.0 {
                eprintln!("[vramfs] slow rpc {} {:.2}s len={}", tag, dt.as_secs_f64(), first.len());
            }
            first.clear();
            bufs.push(first);
            if !ok {
                break;
            }
            if let Err(e) = stream.write_all(&outs[0]) {
                eprintln!("[vramfs] conn closed {} {}: {}", tag, addr, e);
                break;
            }
            continue;
        }
        recs.clear();
        let first_count = read_request_count(&first).unwrap_or(0);
        recs.push(first);
        let mut closed = false;
        while first_count >= ADAPTIVE_BATCH_MIN_READ
            && recs.len() < pipeline
            && readable_now(fd)
        {
            let mut b = bufs.pop().unwrap_or_else(|| Vec::with_capacity(4096));
            match read_record(&mut stream, &mut b) {
                Ok(true) => {
                    if is_nfs_v3_read(&b) {
                        recs.push(b);
                    } else {
                        // 非 READ 请求作为屏障，保留到下一轮顺序处理
                        pending.push_back(b);
                        break;
                    }
                }
                Ok(false) => {
                    bufs.push(b);
                    closed = true;
                    break;
                }
                Err(e) => {
                    eprintln!("[vramfs] conn closed {} {}: {}", tag, addr, e);
                    bufs.push(b);
                    closed = true;
                    break;
                }
            }
        }
        let t0 = Instant::now();
        let n = handler.handle_read_batch(&recs, &mut ctx, &mut outs);
        let dt = t0.elapsed();
        if n == 0 {
            // 畸形 READ 参数或 DMA 异常：降级逐条顺序处理，不关闭连接
            for r in recs.iter() {
                let t0 = Instant::now();
                let ok = build_reply(&handler, &mut ctx, r, &mut outs[0], verbose);
                let dt = t0.elapsed();
                if dt.as_secs_f64() >= 2.0 {
                    eprintln!("[vramfs] slow rpc {} {:.2}s len={}", tag, dt.as_secs_f64(), r.len());
                }
                if !ok {
                    closed = true;
                    break;
                }
                if let Err(e) = stream.write_all(&outs[0]) {
                    eprintln!("[vramfs] conn closed {} {}: {}", tag, addr, e);
                    closed = true;
                    break;
                }
            }
        } else {
            if dt.as_secs_f64() >= 2.0 {
                let sum: usize = recs[..n].iter().map(|r| r.len()).sum();
                eprintln!("[vramfs] slow read batch {} {} {:.2}s n={} len={}", tag, addr, dt.as_secs_f64(), n, sum);
            }
            for i in 0..n {
                if let Some(call) = parse_rpc_call(&recs[i]) {
                    frame_reply(call.xid, 0, &mut outs[i]);
                }
                if let Err(e) = stream.write_all(&outs[i]) {
                    eprintln!("[vramfs] conn closed {} {}: {}", tag, addr, e);
                    closed = true;
                    break;
                }
            }
        }
        // 未纳入本批的记录（stage 池降级）必须入队保留，不可丢弃；n==0 已全量顺序处理
        let processed = if n == 0 { recs.len() } else { n };
        if processed < recs.len() {
            for r in recs.drain(processed..) {
                pending.push_back(r);
            }
        }
        for mut r in recs.drain(..) {
            r.clear();
            bufs.push(r);
        }
        if closed {
            break;
        }
    }
    drop(ctx);
    let _ = &store;
}
