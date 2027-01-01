//! RAMCacheManager 显存 NFS 服务端（Rust 数据面）。
//!
//! CLI 与 Python 版 Engine/.ram_vramfs.py 对齐的关键入口：
//!   --probe     枚举独显并输出 JSON（守护进程探测设备用）
//!   --bench     显存块读写带宽自测
//!   --selftest  基础协议自检（需 Service 端口）
//!   --serve     启动用户态 NFSv3 + MOUNTv3 服务（--store vram|host，--size-mib，
//!               --port，--mount-port，--quota-file，--stats-file，--verbose）

mod cl;
mod nfs;
mod server;
mod store;
mod vfs;
mod xdr;

use std::ffi::{c_char, c_int, c_long};
use std::io::Write;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use cl::{is_integrated_device, gpu_devices};
use nfs::Handler;
use server::Server;
use store::{ReadPiece, Store, WritePiece};
use vfs::Vfs;

static STOP: AtomicBool = AtomicBool::new(false);

extern "C" {
    fn signal(signum: c_int, handler: usize) -> usize;
}

extern "C" fn on_signal(_sig: c_int) {
    STOP.store(true, Ordering::SeqCst);
}

#[repr(C)]
struct Tm {
    tm_sec: c_int,
    tm_min: c_int,
    tm_hour: c_int,
    tm_mday: c_int,
    tm_mon: c_int,
    tm_year: c_int,
    tm_wday: c_int,
    tm_yday: c_int,
    tm_isdst: c_int,
    tm_gmtoff: c_long,
    tm_zone: *const c_char,
}

extern "C" {
    fn localtime_r(timep: *const i64, result: *mut Tm) -> *mut Tm;
}

fn local_day(now_secs: i64) -> String {
    let mut tm = Tm {
        tm_sec: 0,
        tm_min: 0,
        tm_hour: 0,
        tm_mday: 0,
        tm_mon: 0,
        tm_year: 0,
        tm_wday: 0,
        tm_yday: 0,
        tm_isdst: 0,
        tm_gmtoff: 0,
        tm_zone: std::ptr::null(),
    };
    unsafe {
        localtime_r(&now_secs, &mut tm);
    }
    format!("{:04}-{:02}-{:02}", tm.tm_year + 1900, tm.tm_mon + 1, tm.tm_mday)
}

fn epoch_now() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_secs_f64()
}

fn env_usize(name: &str, default: usize) -> usize {
    std::env::var(name)
        .ok()
        .and_then(|v| v.trim().parse::<usize>().ok())
        .filter(|&v| v > 0)
        .unwrap_or(default)
}

fn json_escape(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out
}

fn probe_json() -> String {
    let ratio = std::env::var("WB_VRAM_USABLE_RATIO")
        .ok()
        .and_then(|v| v.trim().parse::<f64>().ok())
        .filter(|&v| v > 0.0 && v <= 1.0)
        .unwrap_or(0.72);
    let devs: Vec<_> = gpu_devices().into_iter().filter(|d| !is_integrated_device(&d.name)).collect();
    let mut out = String::from("[\n");
    for (i, d) in devs.iter().enumerate() {
        if i > 0 {
            out.push_str(",\n");
        }
        out.push_str(&format!(
            "  {{\"platform\": \"{}\", \"device\": \"{}\", \"global_mib\": {}, \"max_alloc_mib\": {}, \"usable_mib\": {}, \"integrated\": false}}",
            json_escape(&d.platform_name),
            json_escape(&d.name),
            d.global >> 20,
            d.max_alloc >> 20,
            ((d.global as f64 * ratio) as u64) >> 20
        ));
    }
    out.push_str("\n]\n");
    out
}

fn read_quota_file(path: &str) -> Option<usize> {
    let text = std::fs::read_to_string(path).ok()?;
    let t = text.trim();
    let v: f64 = t.parse().ok()?;
    if v > 0.0 { Some(v as usize) } else { None }
}

fn json_get_str(text: &str, key: &str) -> Option<String> {
    let pat = format!("\"{}\"", key);
    let idx = text.find(&pat)?;
    let rest = &text[idx + pat.len()..];
    let colon = rest.find(':')?;
    let mut chars = rest[colon + 1..].chars().peekable();
    while let Some(&c) = chars.peek() {
        if c.is_whitespace() {
            chars.next();
        } else {
            break;
        }
    }
    if chars.peek() != Some(&'"') {
        return None;
    }
    chars.next();
    let mut s = String::new();
    while let Some(c) = chars.next() {
        if c == '"' {
            break;
        }
        s.push(c);
    }
    Some(s)
}

fn json_get_u64(text: &str, key: &str) -> Option<u64> {
    let pat = format!("\"{}\"", key);
    let idx = text.find(&pat)?;
    let rest = &text[idx + pat.len()..];
    let colon = rest.find(':')?;
    let rest2 = rest[colon + 1..].trim_start();
    let digits: String = rest2.chars().take_while(|c| c.is_ascii_digit()).collect();
    digits.parse::<u64>().ok()
}

#[derive(Clone)]
struct Daily {
    day: String,
    read: u64,
    write: u64,
    last_r: u64,
    last_w: u64,
}

fn daily_update(daily: &Option<Daily>, now: f64, rb: u64, wb: u64) -> Daily {
    let day = local_day(now as i64);
    match daily {
        None => Daily { day, read: rb, write: wb, last_r: rb, last_w: wb },
        Some(d) => {
            if d.day != day {
                return Daily { day, read: 0, write: 0, last_r: rb, last_w: wb };
            }
            let dr = if rb >= d.last_r { rb - d.last_r } else { rb };
            let dw = if wb >= d.last_w { wb - d.last_w } else { wb };
            Daily { day, read: d.read + dr, write: d.write + dw, last_r: rb, last_w: wb }
        }
    }
}

fn seed_daily(stats_file: &str, started_ts: f64) -> Option<Daily> {
    if stats_file.is_empty() {
        return None;
    }
    let text = std::fs::read_to_string(stats_file).ok()?;
    let day = local_day(started_ts as i64);
    let old_day = json_get_str(&text, "day")?;
    if old_day != day {
        return None;
    }
    let read = json_get_u64(&text, "today_read_bytes")?;
    let write = json_get_u64(&text, "today_write_bytes")?;
    Some(Daily { day, read, write, last_r: 0, last_w: 0 })
}

struct StatsState {
    started_ts: f64,
    prev_ts: f64,
    prev_rb: u64,
    prev_wb: u64,
    daily: Option<Daily>,
}

fn build_stats(
    state: &mut StatsState,
    vfs: &Arc<Vfs>,
    store: &Arc<Store>,
    nfs_port: u16,
    mount_port: u16,
) -> (String, Daily) {
    let now = epoch_now();
    let (reads, writes, rb, wb, files, data_bytes) = {
        let v = vfs.read();
        let c = &v.counters;
        let files = v.nodes.len();
        let mut data_bytes: u64 = 0;
        for n in v.nodes.values() {
            if n.kind == vfs::Kind::File {
                data_bytes += n.size;
            }
        }
        (
            c.reads.load(Ordering::Relaxed),
            c.writes.load(Ordering::Relaxed),
            c.read_bytes.load(Ordering::Relaxed),
            c.write_bytes.load(Ordering::Relaxed),
            files,
            data_bytes,
        )
    };
    let dt = (now - state.prev_ts).max(1e-6);
    let read_bps = if rb >= state.prev_rb { (rb - state.prev_rb) as f64 / dt } else { 0.0 };
    let write_bps = if wb >= state.prev_wb { (wb - state.prev_wb) as f64 / dt } else { 0.0 };
    state.prev_ts = now;
    state.prev_rb = rb;
    state.prev_wb = wb;
    let nd = daily_update(&state.daily, now, rb, wb);
    let info = store.info();
    let json = format!(
        "{{\"pid\": {}, \"kind\": \"{}\", \"device\": \"{}\", \"gpu_global_mib\": {}, \"chunk_kib\": {}, \"quota_mib\": {:.2}, \"hard_limit_mib\": {:.2}, \"used_mib\": {:.3}, \"allocated_mib\": {:.3}, \"allocated_chunks\": {}, \"reads\": {}, \"writes\": {}, \"read_bytes\": {}, \"write_bytes\": {}, \"read_bps\": {:.1}, \"write_bps\": {:.1}, \"day\": \"{}\", \"today_read_bytes\": {}, \"today_write_bytes\": {}, \"data_bytes\": {}, \"data_mib\": {:.3}, \"files\": {}, \"uptime_s\": {:.1}, \"updated\": {:.6}, \"ports\": {{\"nfs\": {}, \"mount\": {}}}}}",
        std::process::id(),
        info.kind,
        json_escape(&info.device),
        info.gpu_global_mib,
        info.chunk_bytes >> 10,
        info.quota_bytes as f64 / 1048576.0,
        info.hard_limit as f64 / 1048576.0,
        info.used_bytes as f64 / 1048576.0,
        info.used_bytes as f64 / 1048576.0,
        info.allocated_chunks,
        reads,
        writes,
        rb,
        wb,
        read_bps,
        write_bps,
        nd.day,
        nd.read,
        nd.write,
        data_bytes,
        data_bytes as f64 / 1048576.0,
        files,
        now - state.started_ts,
        now,
        nfs_port,
        mount_port
    );
    (json, nd)
}

fn write_stats_atomic(path: &str, text: &str) {
    let tmp = format!("{}.tmp.{}", path, std::process::id());
    if let Ok(mut f) = std::fs::File::create(&tmp) {
        let _ = f.write_all(text.as_bytes());
        let _ = f.flush();
        drop(f);
        let _ = std::fs::rename(&tmp, path);
    }
}

fn run_probe() -> i32 {
    print!("{}", probe_json());
    0
}

fn run_bench(store: &Arc<Store>, mib: usize) -> Result<String, String> {
    let chunk = store.chunk_bytes();
    let total = (mib.max(1) << 20).max(chunk);
    let nchunks = (total / chunk).max(1);
    let pattern: Vec<u8> = (0..chunk).map(|i| ((i.wrapping_mul(131) + 17) & 0xff) as u8).collect();
    let mut stage = store.new_stage()?;
    let mut slots: Vec<u64> = Vec::with_capacity(nchunks);
    let t0 = Instant::now();
    for _ in 0..nchunks {
        let id = store.alloc_slot().map_err(|_| "quota exceeded".to_string())?;
        let (handle, _was_valid) = store.pin_write(id).ok_or_else(|| "pin_write failed".to_string())?;
        let piece = WritePiece { handle, slot_off: 0, src_off: 0, len: chunk };
        store.execute_write(&[piece], &pattern, &mut stage)?;
        slots.push(id);
    }
    let t1 = Instant::now();
    let mut ok = true;
    for &id in &slots {
        let (handle, valid) = store.pin_read(id).ok_or_else(|| "pin_read failed".to_string())?;
        if !valid {
            ok = false;
            continue;
        }
        let mut out = vec![0u8; chunk];
        let piece = ReadPiece { handle: Some(handle), slot_off: 0, dst_off: 0, len: chunk };
        store.execute_read(&[piece], &mut out, &mut stage)?;
        if out != pattern {
            ok = false;
        }
    }
    let t2 = Instant::now();
    for id in slots {
        store.free_slot(id);
    }
    let total_bytes = (nchunks * chunk) as f64;
    let wg = total_bytes / 1e9 / (t1 - t0).as_secs_f64().max(1e-9);
    let rg = total_bytes / 1e9 / (t2 - t1).as_secs_f64().max(1e-9);
    let info = store.info();
    Ok(format!(
        "{{\"ok\": {}, \"chunk_kib\": {}, \"size_mib\": {:.3}, \"write_gbps\": {:.3}, \"read_gbps\": {:.3}, \"write_mbps\": {:.1}, \"read_mbps\": {:.1}, \"info\": {{\"kind\": \"{}\", \"device\": \"{}\", \"quota_mib\": {:.2}, \"used_mib\": {:.2}}}}}",
        ok,
        chunk >> 10,
        total_bytes / 1048576.0,
        wg,
        rg,
        wg * 1000.0,
        rg * 1000.0,
        info.kind,
        json_escape(&info.device),
        info.quota_bytes as f64 / 1048576.0,
        info.used_bytes as f64 / 1048576.0
    ))
}

fn make_store(kind: &str, size_mib: usize) -> Result<Arc<Store>, String> {
    if kind == "host" {
        let chunk = env_usize("WB_VRAM_HOST_CHUNK_BYTES", 1 << 20);
        Ok(Store::new_host(size_mib << 20, chunk))
    } else {
        let chunk = env_usize("WB_VRAM_CHUNK_BYTES", 1 << 16);
        Store::new_vram(size_mib << 20, chunk, None)
    }
}

struct Args {
    probe: bool,
    bench: bool,
    selftest: bool,
    serve: bool,
    store: String,
    size_mib: usize,
    bench_mib: usize,
    port: u16,
    mount_port: u16,
    quota_file: String,
    stats_file: String,
    verbose: bool,
}

fn parse_args() -> Result<Args, String> {
    let mut a = Args {
        probe: false,
        bench: false,
        selftest: false,
        serve: false,
        store: "vram".to_string(),
        size_mib: env_usize("WB_VRAM_MAX_MIB", 256),
        bench_mib: 64,
        port: 30490,
        mount_port: 30491,
        quota_file: String::new(),
        stats_file: String::new(),
        verbose: false,
    };
    let argv: Vec<String> = std::env::args().collect();
    let mut i = 1;
    while i < argv.len() {
        match argv[i].as_str() {
            "--probe" => a.probe = true,
            "--bench" => a.bench = true,
            "--selftest" => a.selftest = true,
            "--serve" => a.serve = true,
            "--verbose" => a.verbose = true,
            "--store" => {
                i += 1;
                a.store = argv.get(i).ok_or("--store requires value")?.clone();
            }
            "--size-mib" => {
                i += 1;
                a.size_mib = argv.get(i).ok_or("--size-mib requires value")?.parse().map_err(|_| "bad --size-mib")?;
            }
            "--bench-mib" => {
                i += 1;
                a.bench_mib = argv.get(i).ok_or("--bench-mib requires value")?.parse().map_err(|_| "bad --bench-mib")?;
            }
            "--port" => {
                i += 1;
                a.port = argv.get(i).ok_or("--port requires value")?.parse().map_err(|_| "bad --port")?;
            }
            "--mount-port" => {
                i += 1;
                a.mount_port = argv.get(i).ok_or("--mount-port requires value")?.parse().map_err(|_| "bad --mount-port")?;
            }
            "--quota-file" => {
                i += 1;
                a.quota_file = argv.get(i).ok_or("--quota-file requires value")?.clone();
            }
            "--stats-file" => {
                i += 1;
                a.stats_file = argv.get(i).ok_or("--stats-file requires value")?.clone();
            }
            other => return Err(format!("unknown argument: {}", other)),
        }
        i += 1;
    }
    Ok(a)
}

fn serve(a: Args) -> Result<(), String> {
    let store = make_store(&a.store, a.size_mib)?;
    let vfs = Vfs::new(Arc::clone(&store));
    let handler = Arc::new(Handler::new(Arc::clone(&vfs)));
    let srv = Server::start(Arc::clone(&handler), Arc::clone(&store), a.port, a.mount_port, a.verbose)?;
    if !a.quota_file.is_empty() {
        if let Some(mib) = read_quota_file(&a.quota_file) {
            store.set_quota(mib << 20);
        }
    }
    let info = store.info();
    eprintln!(
        "[vramfs] serving {} nfs={} mount={} info={{'kind': '{}', 'device': '{}', 'gpu_global_mib': {}, 'chunk_kib': {}, 'quota_mib': {}, 'used_mib': {:.2}, 'allocated_chunks': {}}} hard_limit_mib={:.1}",
        info.kind,
        srv.nfs_port,
        srv.mount_port,
        info.kind,
        info.device,
        info.gpu_global_mib,
        info.chunk_bytes >> 10,
        info.quota_bytes >> 20,
        info.used_bytes as f64 / 1048576.0,
        info.allocated_chunks,
        info.hard_limit as f64 / 1048576.0
    );
    unsafe {
        signal(15, on_signal as *const () as usize);
        signal(2, on_signal as *const () as usize);
    }
    let started_ts = epoch_now();
    let mut state = StatsState {
        started_ts,
        prev_ts: started_ts,
        prev_rb: 0,
        prev_wb: 0,
        daily: seed_daily(&a.stats_file, started_ts),
    };
    let mut last_stats = 0.0f64;
    let mut last_quota = store.max_bytes();
    while !STOP.load(Ordering::SeqCst) {
        let now = epoch_now();
        if !a.quota_file.is_empty() {
            if let Some(mib) = read_quota_file(&a.quota_file) {
                let actual = store.set_quota(mib << 20);
                if actual != last_quota {
                    last_quota = actual;
                    eprintln!("[vramfs] quota -> {:.1} MiB", actual as f64 / 1048576.0);
                }
            }
        }
        if !a.stats_file.is_empty() && now - last_stats >= 2.0 {
            last_stats = now;
            let (json, nd) = build_stats(&mut state, &vfs, &store, srv.nfs_port, srv.mount_port);
            write_stats_atomic(&a.stats_file, &json);
            state.daily = Some(nd);
        }
        thread::sleep(Duration::from_millis(200));
    }
    srv.stop();
    let _ = std::io::stderr().flush();
    Ok(())
}

fn main() {
    let a = match parse_args() {
        Ok(a) => a,
        Err(e) => {
            eprintln!("argument error: {}", e);
            std::process::exit(2);
        }
    };
    if a.probe {
        std::process::exit(run_probe());
    }
    if a.bench {
        let size = a.size_mib.max(a.bench_mib + 8);
        let store = match make_store(&a.store, size) {
            Ok(s) => s,
            Err(e) => {
                eprintln!("bench store error: {}", e);
                std::process::exit(1);
            }
        };
        match run_bench(&store, a.bench_mib) {
            Ok(js) => {
                println!("{}", js);
                std::process::exit(0);
            }
            Err(e) => {
                eprintln!("bench error: {}", e);
                std::process::exit(1);
            }
        }
    }
    if a.selftest {
        // 最小协议自检：host 存储启动临时服务，执行 NULL / MNT / GETATTR，确认可服务。
        let store = match make_store("host", a.size_mib) {
            Ok(s) => s,
            Err(e) => {
                eprintln!("selftest store error: {}", e);
                std::process::exit(1);
            }
        };
        let vfs = Vfs::new(Arc::clone(&store));
        let handler = Arc::new(Handler::new(Arc::clone(&vfs)));
        let srv = match Server::start(handler, Arc::clone(&store), 0, 0, false) {
            Ok(s) => s,
            Err(e) => {
                eprintln!("selftest server error: {}", e);
                std::process::exit(1);
            }
        };
        let ok = selftest_client(srv.nfs_port, srv.mount_port);
        srv.stop();
        if ok {
            println!("{{\"ok\": true, \"store\": {{}}}}");
            std::process::exit(0);
        } else {
            eprintln!("selftest failed");
            std::process::exit(1);
        }
    }
    if a.serve {
        if let Err(e) = serve(a) {
            eprintln!("[vramfs] serve error: {}", e);
            std::process::exit(1);
        }
        std::process::exit(0);
    }
    eprintln!("usage: ram-vramfs [--probe|--bench|--selftest|--serve] [--store vram|host] [--size-mib N] [--port N] [--mount-port N] [--quota-file PATH] [--stats-file PATH] [--verbose]");
    std::process::exit(1);
}

fn selftest_client(nfs_port: u16, mount_port: u16) -> bool {
    use std::io::{Read, Write};
    use std::net::TcpStream;
    fn call(port: u16, prog: u32, vers: u32, proc: u32, args: &[u8]) -> Option<Vec<u8>> {
        let mut s = TcpStream::connect(("127.0.0.1", port)).ok()?;
        let mut body = Vec::new();
        body.extend_from_slice(&0x1234u32.to_be_bytes());
        body.extend_from_slice(&0u32.to_be_bytes());
        body.extend_from_slice(&2u32.to_be_bytes());
        body.extend_from_slice(&prog.to_be_bytes());
        body.extend_from_slice(&vers.to_be_bytes());
        body.extend_from_slice(&proc.to_be_bytes());
        body.extend_from_slice(&[0u8; 16]);
        body.extend_from_slice(args);
        s.write_all(&((0x8000_0000u32 | body.len() as u32).to_be_bytes())).ok()?;
        s.write_all(&body).ok()?;
        let mut hdr = [0u8; 4];
        s.read_exact(&mut hdr).ok()?;
        let len = u32::from_be_bytes(hdr) & 0x7fff_ffff;
        if len < 24 {
            return None;
        }
        let mut buf = vec![0u8; len as usize];
        s.read_exact(&mut buf).ok()?;
        Some(buf[24..].to_vec())
    }
    let null_ok = call(nfs_port, 100003, 3, 0, &[]).map(|b| b.is_empty()).unwrap_or(false);
    let mnt = call(mount_port, 100005, 3, 1, &{
        let mut a = Vec::new();
        a.extend_from_slice(&5u32.to_be_bytes());
        a.extend_from_slice(b"/\0\0\0");
        a
    });
    let root_fh = match &mnt {
        Some(b) if b.len() >= 16 && &b[0..4] == [0, 0, 0, 0] => b[8..16].to_vec(),
        _ => return false,
    };
    let mut args = Vec::new();
    args.extend_from_slice(&8u32.to_be_bytes());
    args.extend_from_slice(&root_fh);
    match call(nfs_port, 100003, 3, 1, &args) {
        Some(b) if b.len() >= 4 && &b[0..4] == [0, 0, 0, 0] => null_ok,
        _ => false,
    }
}
