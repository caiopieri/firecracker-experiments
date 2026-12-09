use serde::{Deserialize, Serialize};
use std::collections::HashSet;
use std::env;
use std::ffi::c_void;
use std::fs::{self, File};
use std::io::{self, Write};
use std::os::unix::io::AsRawFd;
use std::os::unix::net::{UnixListener as StdUnixListener, UnixStream as StdUnixStream};
use std::path::Path;
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream, UnixListener};

const REAL_SECRET_KEY: &str = "sk_live_REAL_9f8a7b6c5d4e";
const DUMMY_TOKEN: &str = "DUMMY_API_TOKEN";

// ---------------- UFFD Linux x86_64 constants ----------------
const UFFD_EVENT_PAGEFAULT: u8 = 0x12;
const UFFD_EVENT_REMOVE: u8 = 0x15;
const UFFDIO_COPY: libc::c_ulong = 0xc028aa03;
const UFFDIO_ZEROPAGE: libc::c_ulong = 0xc020aa04;

const _: () = assert!(std::mem::size_of::<UffdMsg>() == 32);
const _: () = assert!(std::mem::size_of::<UffdioCopy>() == 40);

#[repr(C)]
#[derive(Clone, Copy)]
struct UffdMsg {
    event: u8,
    reserved1: u8,
    reserved2: u16,
    reserved3: u32,
    arg: [u64; 3],
}

#[repr(C)]
struct UffdioCopy {
    dst: u64,
    src: u64,
    len: u64,
    mode: u64,
    copy: i64,
}

#[repr(C)]
struct UffdioRange {
    start: u64,
    len: u64,
}

#[repr(C)]
struct UffdioZeropage {
    range: UffdioRange,
    mode: u64,
    zeropage: i64,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct GuestRegionMapping {
    base_host_virt_addr: u64,
    size: usize,
    offset: u64,
    page_size: usize,
}

#[derive(Default)]
struct ProxyStats {
    requests_ok: AtomicU64,
    ssrf_blocked: AtomicU64,
    bytes_in: AtomicU64,
    bytes_out: AtomicU64,
}

#[derive(Serialize)]
struct ProxyStatsOut {
    requests_ok: u64,
    ssrf_blocked: u64,
    bytes_in: u64,
    bytes_out: u64,
}

#[derive(Serialize, Deserialize)]
struct ChunkEntry {
    hash: String,
    len: usize,
}

#[derive(Serialize, Deserialize)]
struct DeltaManifest {
    file_blake3: String,
    total_bytes: usize,
    chunks: Vec<ChunkEntry>,
}

fn find_header_end(buf: &[u8]) -> Option<usize> {
    buf.windows(4).position(|w| w == b"\r\n\r\n").map(|p| p + 4)
}

async fn read_http_head<S: AsyncRead + Unpin>(stream: &mut S) -> io::Result<(Vec<u8>, usize)> {
    let mut buf = Vec::with_capacity(2048);
    let mut tmp = [0u8; 2048];
    loop {
        let n = stream.read(&mut tmp).await?;
        if n == 0 {
            return Err(io::Error::new(io::ErrorKind::UnexpectedEof, "eof reading headers"));
        }
        buf.extend_from_slice(&tmp[..n]);
        if let Some(end) = find_header_end(&buf) {
            return Ok((buf, end));
        }
        if buf.len() > 65536 {
            return Err(io::Error::new(io::ErrorKind::InvalidData, "headers too large"));
        }
    }
}

// ---------------- 1. UPSTREAM ----------------
async fn run_upstream(listen_addr: &str) -> io::Result<()> {
    let listener = TcpListener::bind(listen_addr).await?;
    loop {
        let (mut sock, _) = listener.accept().await?;
        tokio::spawn(async move {
            let Ok((buf, hdr_end)) = read_http_head(&mut sock).await else {
                return;
            };
            let hdr_str = String::from_utf8_lossy(&buf[..hdr_end]);
            let mut lines = hdr_str.lines();
            let req_line = lines.next().unwrap_or("");
            let path = req_line.split_whitespace().nth(1).unwrap_or("/");
            let mut auth_hdr = "";
            for ln in lines {
                if let Some((k, v)) = ln.split_once(':') {
                    if k.eq_ignore_ascii_case("authorization") {
                        auth_hdr = v.trim();
                    }
                }
            }

            let (status, ctype, body): (&str, &str, &str) = if path.starts_with("/fast") {
                ("200 OK", "text/plain", "OK")
            } else if path.starts_with("/app") {
                (
                    "200 OK",
                    "text/html; charset=utf-8",
                    "<!doctype html><html><head><title>Ultra App</title></head><body><h1 id=\"ok\">ULTRA_VSOCK_OK</h1></body></html>",
                )
            } else if path.starts_with("/v1/secret") {
                if auth_hdr == format!("Bearer {REAL_SECRET_KEY}") {
                    ("200 OK", "application/json", "{\"ok\":true,\"auth_verified\":\"REAL_KEY_ACCEPTED\"}")
                } else {
                    ("401 Unauthorized", "application/json", "{\"ok\":false,\"error\":\"INVALID_SECRET\"}")
                }
            } else {
                ("404 Not Found", "text/plain", "NOT_FOUND")
            };

            let resp = format!(
                "HTTP/1.1 {status}\r\nContent-Type: {ctype}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                body.len()
            );
            let _ = sock.write_all(resp.as_bytes()).await;
            let _ = sock.shutdown().await;
        });
    }
}

// ---------------- 2. PROXY ----------------
async fn handle_proxy_conn<S: AsyncRead + AsyncWrite + Unpin>(
    mut client: S,
    upstream_addr: Arc<String>,
    stats: Arc<ProxyStats>,
) {
    let Ok((buf, hdr_end)) = read_http_head(&mut client).await else {
        return;
    };
    stats.bytes_in.fetch_add(buf.len() as u64, Ordering::Relaxed);

    let hdr_str = String::from_utf8_lossy(&buf[..hdr_end]);
    let mut lines = hdr_str.lines();
    let req_line = lines.next().unwrap_or("");
    let mut parts = req_line.split_whitespace();
    let method = parts.next().unwrap_or("GET");
    let target = parts.next().unwrap_or("/");

    let mut host_val = String::new();
    let mut auth_val = String::new();
    for ln in lines {
        if let Some((k, v)) = ln.split_once(':') {
            if k.eq_ignore_ascii_case("host") {
                host_val = v.trim().to_string();
            } else if k.eq_ignore_ascii_case("authorization") {
                auth_val = v.trim().to_string();
            }
        }
    }

    let (req_host, req_path) = if let Some(rest) = target.strip_prefix("http://") {
        let mut sp = rest.splitn(2, '/');
        let h = sp.next().unwrap_or("");
        let h_no_port = h.split(':').next().unwrap_or("").to_lowercase();
        let p = format!("/{}", sp.next().unwrap_or(""));
        (h_no_port, p)
    } else {
        let h_no_port = host_val.split(':').next().unwrap_or("").to_lowercase();
        (h_no_port, target.to_string())
    };

    if method.eq_ignore_ascii_case("CONNECT") || req_host != "api.authorized.local" {
        stats.ssrf_blocked.fetch_add(1, Ordering::Relaxed);
        let err_body = "{\"error\":\"SSRF_BLOCKED\"}";
        let resp = format!(
            "HTTP/1.1 403 Forbidden\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{err_body}",
            err_body.len()
        );
        stats.bytes_out.fetch_add(resp.len() as u64, Ordering::Relaxed);
        let _ = client.write_all(resp.as_bytes()).await;
        let _ = client.shutdown().await;
        return;
    }

    let swapped_auth = if auth_val.contains(DUMMY_TOKEN) {
        auth_val.replace(DUMMY_TOKEN, REAL_SECRET_KEY)
    } else {
        auth_val
    };

    let Ok(mut up) = TcpStream::connect(upstream_addr.as_str()).await else {
        let _ = client.write_all(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n").await;
        return;
    };

    let mut out_req = format!("{method} {req_path} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n");
    if !swapped_auth.is_empty() {
        out_req.push_str(&format!("Authorization: {swapped_auth}\r\n"));
    }
    out_req.push_str("\r\n");
    if up.write_all(out_req.as_bytes()).await.is_err() {
        return;
    }
    if buf.len() > hdr_end {
        let _ = up.write_all(&buf[hdr_end..]).await;
    }

    let mut resp_buf = Vec::with_capacity(1024);
    let _ = up.read_to_end(&mut resp_buf).await;
    stats.requests_ok.fetch_add(1, Ordering::Relaxed);
    stats.bytes_out.fetch_add(resp_buf.len() as u64, Ordering::Relaxed);
    let _ = client.write_all(&resp_buf).await;
    let _ = client.shutdown().await;
}

async fn run_proxy(listen_addr: &str, upstream: String, vsock_uds: Option<String>, stats_path: Option<String>) -> io::Result<()> {
    let stats = Arc::new(ProxyStats::default());
    let up_arc = Arc::new(upstream);

    if let Some(sp) = stats_path.clone() {
        let st_c = Arc::clone(&stats);
        tokio::spawn(async move {
            loop {
                tokio::time::sleep(Duration::from_millis(250)).await;
                let out = ProxyStatsOut {
                    requests_ok: st_c.requests_ok.load(Ordering::Relaxed),
                    ssrf_blocked: st_c.ssrf_blocked.load(Ordering::Relaxed),
                    bytes_in: st_c.bytes_in.load(Ordering::Relaxed),
                    bytes_out: st_c.bytes_out.load(Ordering::Relaxed),
                };
                if let Ok(js) = serde_json::to_string_pretty(&out) {
                    let _ = fs::write(&sp, js);
                }
            }
        });
    }

    if let Some(uds) = vsock_uds {
        let _ = fs::remove_file(&uds);
        let ul = UnixListener::bind(&uds)?;
        let st_u = Arc::clone(&stats);
        let up_u = Arc::clone(&up_arc);
        tokio::spawn(async move {
            while let Ok((stream, _)) = ul.accept().await {
                let st_c = Arc::clone(&st_u);
                let up_c = Arc::clone(&up_u);
                tokio::spawn(async move {
                    handle_proxy_conn(stream, up_c, st_c).await;
                });
            }
        });
    }

    let listener = TcpListener::bind(listen_addr).await?;
    loop {
        let (sock, _) = listener.accept().await?;
        let st_c = Arc::clone(&stats);
        let up_c = Arc::clone(&up_arc);
        tokio::spawn(async move {
            handle_proxy_conn(sock, up_c, st_c).await;
        });
    }
}

// ---------------- 3. BENCH-PROXY ----------------
async fn run_bench_proxy(target: String, concurrency: usize, total_reqs: usize) -> io::Result<()> {
    let idx = Arc::new(AtomicUsize::new(0));
    let errs = Arc::new(AtomicUsize::new(0));
    let lats = Arc::new(tokio::sync::Mutex::new(Vec::with_capacity(total_reqs)));
    let target_arc = Arc::new(target);

    let req_bytes: &'static [u8] = b"GET http://api.authorized.local/fast HTTP/1.1\r\nHost: api.authorized.local\r\nAuthorization: Bearer DUMMY_API_TOKEN\r\nConnection: close\r\n\r\n";

    let t0 = Instant::now();
    let mut handles = Vec::with_capacity(concurrency);
    for _ in 0..concurrency {
        let idx_c = Arc::clone(&idx);
        let errs_c = Arc::clone(&errs);
        let lats_c = Arc::clone(&lats);
        let tgt_c = Arc::clone(&target_arc);
        handles.push(tokio::spawn(async move {
            let mut local_lats = Vec::new();
            loop {
                let my_i = idx_c.fetch_add(1, Ordering::Relaxed);
                if my_i >= total_reqs {
                    break;
                }
                let rt0 = Instant::now();
                let ok = async {
                    let mut s = TcpStream::connect(tgt_c.as_str()).await?;
                    s.write_all(req_bytes).await?;
                    let mut buf = Vec::with_capacity(256);
                    s.read_to_end(&mut buf).await?;
                    Ok::<bool, io::Error>(buf.starts_with(b"HTTP/1.1 200") || buf.starts_with(b"HTTP/1.0 200"))
                }
                .await
                .unwrap_or(false);
                if ok {
                    local_lats.push(rt0.elapsed().as_secs_f64() * 1000.0);
                } else {
                    errs_c.fetch_add(1, Ordering::Relaxed);
                }
            }
            let mut g = lats_c.lock().await;
            g.extend(local_lats);
        }));
    }
    for h in handles {
        let _ = h.await;
    }
    let total_ms = t0.elapsed().as_secs_f64() * 1000.0;
    let mut all = lats.lock().await.clone();
    all.sort_by(|a, b| a.partial_cmp(b).unwrap());
    let pct = |p: f64| -> f64 {
        if all.is_empty() {
            return 0.0;
        }
        let i = (((all.len() - 1) as f64) * (p / 100.0)).round() as usize;
        (all[i] * 1000.0).round() / 1000.0
    };
    let rps = if total_ms > 0.0 {
        ((all.len() as f64) / (total_ms / 1000.0) * 100.0).round() / 100.0
    } else {
        0.0
    };

    println!(
        "{}",
        serde_json::json!({
            "requests": all.len(),
            "errors": errs.load(Ordering::Relaxed),
            "concurrency": concurrency,
            "total_ms": (total_ms * 100.0).round() / 100.0,
            "rps": rps,
            "p50_ms": pct(50.0),
            "p95_ms": pct(95.0),
            "p99_ms": pct(99.0),
        })
    );
    Ok(())
}

// ---------------- 4. DELTA SYNC (fastcdc + blake3) ----------------
fn run_delta_sync(src: &str, store: &str, manifest_out: &str) -> io::Result<()> {
    let t0 = Instant::now();
    fs::create_dir_all(store)?;
    let data = fs::read(src)?;
    let file_hash = blake3::hash(&data).to_hex().to_string();
    let cdc = fastcdc::v2020::FastCDC::new(&data, 8192, 16384, 65536);

    let mut chunks = Vec::new();
    let mut new_chunks = 0usize;
    let mut reused_chunks = 0usize;
    let mut transferred_bytes = 0usize;
    let mut seen_this_run = HashSet::new();

    for ch in cdc {
        let slice = &data[ch.offset..ch.offset + ch.length];
        let h = blake3::hash(slice).to_hex().to_string();
        let chunk_path = Path::new(store).join(&h);
        if chunk_path.exists() || seen_this_run.contains(&h) {
            reused_chunks += 1;
        } else {
            fs::write(&chunk_path, slice)?;
            seen_this_run.insert(h.clone());
            new_chunks += 1;
            transferred_bytes += slice.len();
        }
        chunks.push(ChunkEntry { hash: h, len: slice.len() });
    }

    let manifest = DeltaManifest {
        file_blake3: file_hash.clone(),
        total_bytes: data.len(),
        chunks,
    };
    fs::write(manifest_out, serde_json::to_string(&manifest)?)?;
    let ms = (t0.elapsed().as_secs_f64() * 1000.0 * 100.0).round() / 100.0;
    let saved_pct = if !data.is_empty() {
        ((1.0 - (transferred_bytes as f64 / data.len() as f64)) * 10000.0).round() / 100.0
    } else {
        0.0
    };
    println!(
        "{}",
        serde_json::json!({
            "total_bytes": data.len(),
            "new_chunks": new_chunks,
            "reused_chunks": reused_chunks,
            "transferred_bytes": transferred_bytes,
            "saved_pct": saved_pct,
            "elapsed_ms": ms,
            "blake3_hash": file_hash,
        })
    );
    Ok(())
}

fn run_delta_restore(manifest_path: &str, store: &str, dst: &str) -> io::Result<()> {
    let t0 = Instant::now();
    let manifest: DeltaManifest = serde_json::from_str(&fs::read_to_string(manifest_path)?)?;
    let mut out = File::create(dst)?;
    let mut hasher = blake3::Hasher::new();
    let mut total = 0usize;
    for ch in &manifest.chunks {
        let bytes = fs::read(Path::new(store).join(&ch.hash))?;
        hasher.update(&bytes);
        out.write_all(&bytes)?;
        total += bytes.len();
    }
    out.sync_all()?;
    let restored_hash = hasher.finalize().to_hex().to_string();
    let ms = (t0.elapsed().as_secs_f64() * 1000.0 * 100.0).round() / 100.0;
    println!(
        "{}",
        serde_json::json!({
            "total_bytes": total,
            "blake3_match": restored_hash == manifest.file_blake3,
            "elapsed_ms": ms,
        })
    );
    Ok(())
}

// ---------------- 5. UFFD HANDLER ----------------
static UFFD_STOP: AtomicBool = AtomicBool::new(false);

extern "C" fn on_term(_sig: libc::c_int) {
    UFFD_STOP.store(true, Ordering::SeqCst);
}

fn recv_mappings_and_uffd(stream: &StdUnixStream) -> io::Result<(Vec<GuestRegionMapping>, i32)> {
    let mut buf = vec![0u8; 4096];
    let mut cmsg_buf = vec![0u8; unsafe { libc::CMSG_SPACE((std::mem::size_of::<i32>() * 2) as u32) } as usize];
    let mut iov = libc::iovec {
        iov_base: buf.as_mut_ptr() as *mut c_void,
        iov_len: buf.len(),
    };
    let mut msg: libc::msghdr = unsafe { std::mem::zeroed() };
    msg.msg_iov = &mut iov;
    msg.msg_iovlen = 1;
    msg.msg_control = cmsg_buf.as_mut_ptr() as *mut c_void;
    msg.msg_controllen = cmsg_buf.len();

    let n = unsafe { libc::recvmsg(stream.as_raw_fd(), &mut msg, 0) };
    if n <= 0 {
        return Err(io::Error::last_os_error());
    }
    buf.truncate(n as usize);
    let json_str = String::from_utf8_lossy(&buf);
    let regions: Vec<GuestRegionMapping> = serde_json::from_str(&json_str)
        .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, format!("regions parse: {e}")))?;

    let mut uffd_fd = -1;
    unsafe {
        let mut cmsg = libc::CMSG_FIRSTHDR(&msg);
        while !cmsg.is_null() {
            if (*cmsg).cmsg_level == libc::SOL_SOCKET && (*cmsg).cmsg_type == libc::SCM_RIGHTS {
                let data_ptr = libc::CMSG_DATA(cmsg) as *const i32;
                uffd_fd = *data_ptr;
                break;
            }
            cmsg = libc::CMSG_NXTHDR(&msg, cmsg);
        }
    }
    if uffd_fd < 0 {
        return Err(io::Error::new(io::ErrorKind::InvalidData, "no uffd fd received"));
    }
    Ok((regions, uffd_fd))
}

fn write_uffd_stats(
    stats_path: &str,
    pages_faulted: usize,
    pages_prefetched: usize,
    total_pages: usize,
    total_fault_ns: u128,
) {
    let loaded = pages_faulted + pages_prefetched;
    let pct = if total_pages > 0 {
        ((loaded as f64 / total_pages as f64) * 10000.0).round() / 100.0
    } else {
        0.0
    };
    let avg_us = if pages_faulted > 0 {
        (((total_fault_ns as f64) / (pages_faulted as f64) / 1000.0) * 100.0).round() / 100.0
    } else {
        0.0
    };
    let js = serde_json::json!({
        "pages_faulted": pages_faulted,
        "pages_prefetched": pages_prefetched,
        "pages_loaded": loaded,
        "total_pages": total_pages,
        "pct_ram_loaded": pct,
        "mb_loaded": ((loaded as f64 * 4096.0) / (1024.0 * 1024.0) * 100.0).round() / 100.0,
        "avg_fault_us": avg_us,
    });
    let _ = fs::write(stats_path, js.to_string());
}

fn run_uffd_handler(sock_path: &str, memfile_path: &str, stats_path: &str, prefetch: bool) -> io::Result<()> {
    unsafe {
        libc::signal(libc::SIGTERM, on_term as *const () as usize);
        libc::signal(libc::SIGINT, on_term as *const () as usize);
    }

    let mem_file = File::open(memfile_path)?;
    let mem_len = mem_file.metadata()?.len() as usize;
    let mmap_ptr = unsafe {
        libc::mmap(
            std::ptr::null_mut(),
            mem_len,
            libc::PROT_READ,
            libc::MAP_PRIVATE,
            mem_file.as_raw_fd(),
            0,
        )
    };
    if mmap_ptr == libc::MAP_FAILED {
        return Err(io::Error::last_os_error());
    }

    let _ = fs::remove_file(sock_path);
    let listener = StdUnixListener::bind(sock_path)?;
    let (stream, _) = listener.accept()?;
    let (regions, uffd_fd) = recv_mappings_and_uffd(&stream)?;
    drop(stream);

    // Keep uffd non-blocking so we drain events cleanly
    unsafe {
        let flags = libc::fcntl(uffd_fd, libc::F_GETFL, 0);
        libc::fcntl(uffd_fd, libc::F_SETFL, flags | libc::O_NONBLOCK);
    }

    let total_pages: usize = regions.iter().map(|r| r.size / r.page_size).sum();
    let mut bitmaps: Vec<Vec<bool>> = regions.iter().map(|r| vec![false; r.size / r.page_size]).collect();
    let mut pages_faulted = 0usize;
    let mut pages_prefetched = 0usize;
    let mut total_fault_ns = 0u128;

    write_uffd_stats(stats_path, 0, 0, total_pages, 0);

    let mut deferred: Vec<UffdMsg> = Vec::new();
    let mut msg_buf: UffdMsg = unsafe { std::mem::zeroed() };
    let msg_size = std::mem::size_of::<UffdMsg>();

    while !UFFD_STOP.load(Ordering::Relaxed) {
        let mut pfd = libc::pollfd {
            fd: uffd_fd,
            events: libc::POLLIN,
            revents: 0,
        };
        let prc = unsafe { libc::poll(&mut pfd, 1, 50) };
        if prc < 0 {
            let e = io::Error::last_os_error();
            if e.kind() == io::ErrorKind::Interrupted {
                continue;
            }
            break;
        }
        if prc == 0 && deferred.is_empty() {
            continue;
        }

        let mut events = Vec::from_iter(deferred.drain(..));
        loop {
            let r = unsafe {
                libc::read(
                    uffd_fd,
                    &mut msg_buf as *mut UffdMsg as *mut c_void,
                    msg_size,
                )
            };
            if r == msg_size as isize {
                events.push(msg_buf);
            } else {
                break;
            }
        }

        for ev in events {
            match ev.event {
                UFFD_EVENT_PAGEFAULT => {
                    let ft0 = Instant::now();
                    let raw_addr = ev.arg[1]; // fault address is arg[1] in uffd_msg.arg.pagefault
                    let mut served = false;
                    for (ri, reg) in regions.iter().enumerate() {
                        if raw_addr >= reg.base_host_virt_addr
                            && raw_addr < reg.base_host_virt_addr + reg.size as u64
                        {
                            let page_sz = reg.page_size as u64;
                            let page_idx = ((raw_addr - reg.base_host_virt_addr) / page_sz) as usize;
                            let page_addr = reg.base_host_virt_addr + (page_idx as u64) * page_sz;
                            if bitmaps[ri][page_idx] {
                                served = true;
                                break;
                            }

                            let mut count = 1usize;
                            if prefetch {
                                while count < 8
                                    && page_idx + count < bitmaps[ri].len()
                                    && !bitmaps[ri][page_idx + count]
                                {
                                    count += 1;
                                }
                            }

                            let src_addr = (mmap_ptr as u64)
                                + reg.offset
                                + (page_idx as u64) * page_sz;
                            let mut cp = UffdioCopy {
                                dst: page_addr,
                                src: src_addr,
                                len: (count as u64) * page_sz,
                                mode: 0,
                                copy: 0,
                            };
                            let irc = unsafe { libc::ioctl(uffd_fd, UFFDIO_COPY as _, &mut cp) };
                            if irc == 0 {
                                for k in 0..count {
                                    bitmaps[ri][page_idx + k] = true;
                                }
                                pages_faulted += 1;
                                pages_prefetched += count - 1;
                                total_fault_ns += ft0.elapsed().as_nanos();
                                served = true;
                            } else {
                                let err = io::Error::last_os_error().raw_os_error();
                                if err == Some(libc::EEXIST) {
                                    bitmaps[ri][page_idx] = true;
                                    served = true;
                                } else if err == Some(libc::EAGAIN) {
                                    deferred.push(ev);
                                    served = true;
                                }
                            }
                            break;
                        }
                    }
                    if !served {
                        let _ = UFFDIO_ZEROPAGE;
                    }
                }
                UFFD_EVENT_REMOVE => {
                    let start = ev.arg[0];
                    let end = ev.arg[1];
                    for (ri, reg) in regions.iter().enumerate() {
                        let r_end = reg.base_host_virt_addr + reg.size as u64;
                        if end <= reg.base_host_virt_addr || start >= r_end {
                            continue;
                        }
                        let s = start.max(reg.base_host_virt_addr);
                        let e = end.min(r_end);
                        let p0 = ((s - reg.base_host_virt_addr) / reg.page_size as u64) as usize;
                        let p1 = (((e - reg.base_host_virt_addr) + reg.page_size as u64 - 1)
                            / reg.page_size as u64) as usize;
                        for p in p0..p1.min(bitmaps[ri].len()) {
                            bitmaps[ri][p] = false;
                        }
                    }
                    let mut zp = UffdioZeropage {
                        range: UffdioRange { start, len: end.saturating_sub(start) },
                        mode: 0,
                        zeropage: 0,
                    };
                    let _ = unsafe { libc::ioctl(uffd_fd, UFFDIO_ZEROPAGE as _, &mut zp) };
                }
                _ => {}
            }
        }

        if pages_faulted % 64 == 0 || !deferred.is_empty() {
            write_uffd_stats(stats_path, pages_faulted, pages_prefetched, total_pages, total_fault_ns);
        }
    }

    write_uffd_stats(stats_path, pages_faulted, pages_prefetched, total_pages, total_fault_ns);
    unsafe {
        libc::close(uffd_fd);
        libc::munmap(mmap_ptr, mem_len);
    }
    Ok(())
}

fn arg_val(args: &[String], flag: &str) -> Option<String> {
    args.windows(2).find(|w| w[0] == flag).map(|w| w[1].clone())
}

#[tokio::main]
async fn main() -> io::Result<()> {
    let args: Vec<String> = env::args().collect();
    let sub = args.get(1).map(|s| s.as_str()).unwrap_or("");
    match sub {
        "upstream" => {
            let listen = arg_val(&args, "--listen").unwrap_or_else(|| "127.0.0.1:18081".into());
            run_upstream(&listen).await
        }
        "proxy" => {
            let listen = arg_val(&args, "--listen").unwrap_or_else(|| "127.0.0.1:13128".into());
            let upstream = arg_val(&args, "--upstream").unwrap_or_else(|| "127.0.0.1:18081".into());
            let vsock_uds = arg_val(&args, "--vsock-uds");
            let stats = arg_val(&args, "--stats");
            run_proxy(&listen, upstream, vsock_uds, stats).await
        }
        "bench-proxy" => {
            let target = arg_val(&args, "--target").unwrap_or_else(|| "127.0.0.1:13128".into());
            let conc = arg_val(&args, "--concurrency").and_then(|s| s.parse().ok()).unwrap_or(100);
            let reqs = arg_val(&args, "--requests").and_then(|s| s.parse().ok()).unwrap_or(2000);
            run_bench_proxy(target, conc, reqs).await
        }
        "delta-sync" => {
            let src = arg_val(&args, "--src").expect("--src required");
            let store = arg_val(&args, "--store").expect("--store required");
            let manifest = arg_val(&args, "--manifest").expect("--manifest required");
            run_delta_sync(&src, &store, &manifest)
        }
        "delta-restore" => {
            let manifest = arg_val(&args, "--manifest").expect("--manifest required");
            let store = arg_val(&args, "--store").expect("--store required");
            let dst = arg_val(&args, "--dst").expect("--dst required");
            run_delta_restore(&manifest, &store, &dst)
        }
        "uffd-handler" => {
            let sock = arg_val(&args, "--sock").expect("--sock required");
            let memfile = arg_val(&args, "--memfile").expect("--memfile required");
            let stats = arg_val(&args, "--stats").expect("--stats required");
            let prefetch = args.iter().any(|a| a == "--prefetch");
            run_uffd_handler(&sock, &memfile, &stats, prefetch)
        }
        _ => {
            eprintln!("Usage: host-orch <upstream|proxy|bench-proxy|delta-sync|delta-restore|uffd-handler>");
            std::process::exit(1);
        }
    }
}
