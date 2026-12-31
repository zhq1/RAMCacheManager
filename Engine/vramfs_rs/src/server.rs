//! NFSv3 TCP 服务端：线程级并发连接 + 每连接顺序处理（保留单连接请求顺序语义）。

use std::ffi::c_void;
use std::io::{Read, Write};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::os::unix::io::AsRawFd;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant};

use crate::nfs::{parse_rpc_call, Accept, ConnCtx, Handler};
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

extern "C" {
    fn setsockopt(fd: i32, level: i32, name: i32, value: *const c_void, len: u32) -> i32;
    #[link_name = "read"]
    fn posix_read(fd: i32, buf: *mut c_void, count: usize) -> isize;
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
    out[4..8].copy_from_slice(&call.xid.to_be_bytes());
    out[8..12].copy_from_slice(&1u32.to_be_bytes());
    out[12..16].copy_from_slice(&0u32.to_be_bytes());
    out[16..20].copy_from_slice(&0u32.to_be_bytes());
    out[20..24].copy_from_slice(&0u32.to_be_bytes());
    out[24..28].copy_from_slice(&accept_stat.to_be_bytes());
    let total = (out.len() - 4) as u32;
    out[0..4].copy_from_slice(&(0x8000_0000u32 | total).to_be_bytes());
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
    let mut msg: Vec<u8> = Vec::with_capacity(4096);
    let mut out: Vec<u8> = Vec::with_capacity(4096);
    while running.load(Ordering::SeqCst) {
        match read_record(&mut stream, &mut msg) {
            Ok(true) => {}
            Ok(false) => break,
            Err(e) => {
                eprintln!("[vramfs] conn closed {} {}: {}", tag, addr, e);
                break;
            }
        }
        let t0 = Instant::now();
        if !build_reply(&handler, &mut ctx, &msg, &mut out, verbose) {
            break;
        }
        let dt = t0.elapsed();
        if dt.as_secs_f64() >= 2.0 {
            eprintln!("[vramfs] slow rpc {} {:.2}s len={}", tag, dt.as_secs_f64(), msg.len());
        }
        if let Err(e) = stream.write_all(&out) {
            eprintln!("[vramfs] conn closed {} {}: {}", tag, addr, e);
            break;
        }
    }
    drop(ctx);
    let _ = &store;
}
