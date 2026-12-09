use serde::{Deserialize, Serialize};
use std::collections::{HashMap, HashSet};
use std::env;
use std::ffi::c_void;
use std::fs::{self, File};
use std::io::{self, Write};
use std::net::SocketAddr;
use std::os::unix::io::AsRawFd;
use std::os::unix::net::{UnixListener as StdUnixListener, UnixStream as StdUnixStream};
use std::path::Path;
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};
use tokio::net::{lookup_host, TcpListener, TcpStream, UnixListener};
use tokio::sync::{Mutex, RwLock};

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
    pool_hits: AtomicU64,
    pool_misses: AtomicU64,
    dns_cache_hits: AtomicU64,
    dns_cache_misses: AtomicU64,
}

#[derive(Serialize)]
struct ProxyStatsOut {
    requests_ok: u64,
    ssrf_blocked: u64,
    bytes_in: u64,
    bytes_out: u64,
    pool_hits: u64,
    pool_misses: u64,
    dns_cache_hits: u64,
    dns_cache_misses: u64,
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

async fn read_http_head<S: AsyncRead + Unpin>(stream: &mut S, carry: &mut Vec<u8>) -> io::Result<(Vec<u8>, usize)> {
    let mut buf = std::mem::take(carry);
    if let Some(end) = find_header_end(&buf) {
        return Ok((buf, end));
    }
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

async fn read_http_message<S: AsyncRead + Unpin>(stream: &mut S) -> io::Result<(Vec<u8>, usize, bool)> {
    let mut carry = Vec::new();
    let (mut buf, hdr_end) = read_http_head(stream, &mut carry).await?;
    let hdr_str = String::from_utf8_lossy(&buf[..hdr_end]);
    let mut content_len: Option<usize> = None;
    let mut conn_close = false;
    for ln in hdr_str.lines().skip(1) {
        if let Some((k, v)) = ln.split_once(':') {
            if k.eq_ignore_ascii_case("content-length") {
                content_len = v.trim().parse().ok();
            } else if k.eq_ignore_ascii_case("connection") && v.to_ascii_lowercase().contains("close") {
                conn_close = true;
            }
        }
    }
    if let Some(cl) = content_len {
        let total = hdr_end + cl;
        if buf.len() < total {
            let need = total - buf.len();
            let old = buf.len();
            buf.resize(total, 0);
            stream.read_exact(&mut buf[old..total]).await?;
            let _ = need;
        }
    } else if conn_close {
        stream.read_to_end(&mut buf).await?;
    }
    Ok((buf, hdr_end, conn_close))
}

// ---------------- 1. UPSTREAM (KEEP-ALIVE + JS PAGE) ----------------
async fn run_upstream(listen_addr: &str) -> io::Result<()> {
    let listener = TcpListener::bind(listen_addr).await?;
    let js_page = concat!(
        "<!doctype html><html><head><title>JS App</title>",
        "<style>body{font-family:sans-serif}.unused{color:#333}</style></head>",
        "<body><header><nav><a href=\"/home\">Home</a></nav></header>",
        "<main><h1>Agent Target</h1><div id=\"js-out\">PENDING</div>",
        "<button id=\"btn-go\" type=\"button\">Continuar</button></main>",
        "<script>document.getElementById('js-out').textContent = 'V8_RENDERED_OK_' + (21 * 2);</script>",
        "</body></html>"
    );

    loop {
        let (mut sock, _) = listener.accept().await?;
        let js_html = js_page;
        tokio::spawn(async move {
            let mut carry = Vec::new();
            loop {
                let Ok((buf, hdr_end)) = read_http_head(&mut sock, &mut carry).await else {
                    break;
                };
                if buf.len() > hdr_end {
                    carry = buf[hdr_end..].to_vec();
                }
                let hdr_str = String::from_utf8_lossy(&buf[..hdr_end]);
                let mut lines = hdr_str.lines();
                let req_line = lines.next().unwrap_or("");
                let path = req_line.split_whitespace().nth(1).unwrap_or("/");
                let mut auth_hdr = "";
                let mut wants_close = req_line.contains("HTTP/1.0");
                for ln in lines {
                    if let Some((k, v)) = ln.split_once(':') {
                        if k.eq_ignore_ascii_case("authorization") {
                            auth_hdr = v.trim();
                        } else if k.eq_ignore_ascii_case("connection") {
                            let lv = v.trim().to_ascii_lowercase();
                            if lv == "close" {
                                wants_close = true;
                            } else if lv == "keep-alive" {
                                wants_close = false;
                            }
                        }
                    }
                }

                let (status, ctype, body): (&str, &str, &str) = if path.starts_with("/fast") {
                    ("200 OK", "text/plain", "OK")
                } else if path.starts_with("/js_app") {
                    ("200 OK", "text/html; charset=utf-8", js_html)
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

                let conn_hdr = if wants_close { "close" } else { "keep-alive" };
                let resp = format!(
                    "HTTP/1.1 {status}\r\nContent-Type: {ctype}\r\nContent-Length: {}\r\nConnection: {conn_hdr}\r\n\r\n{body}",
                    body.len()
                );
                if sock.write_all(resp.as_bytes()).await.is_err() {
                    break;
                }
                if wants_close {
                    let _ = sock.shutdown().await;
                    break;
                }
            }
        });
    }
}

// ---------------- 2. PROXY (DIRECT OR POOLED + DNS CACHE) ----------------
struct ProxyContext {
    upstream_target: String,
    use_pool: bool,
    stats: Arc<ProxyStats>,
    dns_cache: RwLock<HashMap<String, SocketAddr>>,
    pool: Mutex<Vec<TcpStream>>,
}

impl ProxyContext {
    async fn resolve_upstream(&self) -> io::Result<SocketAddr> {
        if self.use_pool {
            if let Some(addr) = self.dns_cache.read().await.get(&self.upstream_target).copied() {
                self.stats.dns_cache_hits.fetch_add(1, Ordering::Relaxed);
                return Ok(addr);
            }
            self.stats.dns_cache_misses.fetch_add(1, Ordering::Relaxed);
            let mut addrs = lookup_host(&self.upstream_target).await?;
            let addr = addrs
                .next()
                .ok_or_else(|| io::Error::new(io::ErrorKind::NotFound, "dns empty"))?;
            self.dns_cache.write().await.insert(self.upstream_target.clone(), addr);
            Ok(addr)
        } else {
            self.stats.dns_cache_misses.fetch_add(1, Ordering::Relaxed);
            let mut addrs = lookup_host(&self.upstream_target).await?;
            addrs
                .next()
                .ok_or_else(|| io::Error::new(io::ErrorKind::NotFound, "dns empty"))
        }
    }

    async fn forward_upstream(&self, method: &str, req_path: &str, swapped_auth: &str, extra_body: &[u8]) -> io::Result<Vec<u8>> {
        let conn_hdr = if self.use_pool { "keep-alive" } else { "close" };
        let mut out_req = format!("{method} {req_path} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: {conn_hdr}\r\n");
        if !swapped_auth.is_empty() {
            out_req.push_str(&format!("Authorization: {swapped_auth}\r\n"));
        }
        out_req.push_str("\r\n");

        if self.use_pool {
            let maybe_pooled = self.pool.lock().await.pop();
            if let Some(mut pooled) = maybe_pooled {
                let try_pooled: io::Result<Vec<u8>> = async {
                    pooled.write_all(out_req.as_bytes()).await?;
                    if !extra_body.is_empty() {
                        pooled.write_all(extra_body).await?;
                    }
                    let (resp_buf, hdr_end, up_close) = read_http_message(&mut pooled).await?;
                    if !up_close {
                        self.pool.lock().await.push(pooled);
                    }
                    let _ = hdr_end;
                    Ok(resp_buf)
                }
                .await;
                if let Ok(rb) = try_pooled {
                    self.stats.pool_hits.fetch_add(1, Ordering::Relaxed);
                    return Ok(rb);
                }
            }
            self.stats.pool_misses.fetch_add(1, Ordering::Relaxed);
            let addr = self.resolve_upstream().await?;
            let mut up = TcpStream::connect(addr).await?;
            up.write_all(out_req.as_bytes()).await?;
            if !extra_body.is_empty() {
                up.write_all(extra_body).await?;
            }
            let (resp_buf, _hdr_end, up_close) = read_http_message(&mut up).await?;
            if !up_close {
                self.pool.lock().await.push(up);
            }
            Ok(resp_buf)
        } else {
            self.stats.pool_misses.fetch_add(1, Ordering::Relaxed);
            let addr = self.resolve_upstream().await?;
            let mut up = TcpStream::connect(addr).await?;
            up.write_all(out_req.as_bytes()).await?;
            if !extra_body.is_empty() {
                up.write_all(extra_body).await?;
            }
            let mut resp_buf = Vec::with_capacity(1024);
            up.read_to_end(&mut resp_buf).await?;
            Ok(resp_buf)
        }
    }
}

fn rewrite_conn_close(raw: &[u8]) -> Vec<u8> {
    if let Some(hdr_end) = find_header_end(raw) {
        let hdr = String::from_utf8_lossy(&raw[..hdr_end]);
        let mut out = String::with_capacity(hdr.len() + 16);
        for ln in hdr.split("\r\n") {
            if ln.is_empty() {
                continue;
            }
            if ln.to_ascii_lowercase().starts_with("connection:") {
                out.push_str("Connection: close\r\n");
            } else {
                out.push_str(ln);
                out.push_str("\r\n");
            }
        }
        out.push_str("\r\n");
        let mut bytes = out.into_bytes();
        bytes.extend_from_slice(&raw[hdr_end..]);
        bytes
    } else {
        raw.to_vec()
    }
}

async fn handle_proxy_conn<S: AsyncRead + AsyncWrite + Unpin>(mut client: S, ctx: Arc<ProxyContext>) {
    let mut carry = Vec::new();
    let Ok((buf, hdr_end)) = read_http_head(&mut client, &mut carry).await else {
        return;
    };
    ctx.stats.bytes_in.fetch_add(buf.len() as u64, Ordering::Relaxed);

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
        ctx.stats.ssrf_blocked.fetch_add(1, Ordering::Relaxed);
        let err_body = "{\"error\":\"SSRF_BLOCKED\"}";
        let resp = format!(
            "HTTP/1.1 403 Forbidden\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{err_body}",
            err_body.len()
        );
        ctx.stats.bytes_out.fetch_add(resp.len() as u64, Ordering::Relaxed);
        let _ = client.write_all(resp.as_bytes()).await;
        let _ = client.shutdown().await;
        return;
    }

    let swapped_auth = if auth_val.contains(DUMMY_TOKEN) {
        auth_val.replace(DUMMY_TOKEN, REAL_SECRET_KEY)
    } else {
        auth_val
    };

    let extra = if buf.len() > hdr_end { &buf[hdr_end..] } else { &[] };
    match ctx.forward_upstream(method, &req_path, &swapped_auth, extra).await {
        Ok(raw_resp) => {
            let final_resp = rewrite_conn_close(&raw_resp);
            ctx.stats.requests_ok.fetch_add(1, Ordering::Relaxed);
            ctx.stats.bytes_out.fetch_add(final_resp.len() as u64, Ordering::Relaxed);
            let _ = client.write_all(&final_resp).await;
            let _ = client.shutdown().await;
        }
        Err(_) => {
            let _ = client.write_all(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n").await;
            let _ = client.shutdown().await;
        }
    }
}

async fn run_proxy(
    listen_addr: &str,
    upstream: String,
    vsock_uds: Option<String>,
    stats_path: Option<String>,
    use_pool: bool,
) -> io::Result<()> {
    let ctx = Arc::new(ProxyContext {
        upstream_target: upstream,
        use_pool,
        stats: Arc::new(ProxyStats::default()),
        dns_cache: RwLock::new(HashMap::new()),
        pool: Mutex::new(Vec::new()),
    });

    if let Some(sp) = stats_path {
        let ctx_s = Arc::clone(&ctx);
        tokio::spawn(async move {
            loop {
                tokio::time::sleep(Duration::from_millis(200)).await;
                let st = &ctx_s.stats;
                let out = ProxyStatsOut {
                    requests_ok: st.requests_ok.load(Ordering::Relaxed),
                    ssrf_blocked: st.ssrf_blocked.load(Ordering::Relaxed),
                    bytes_in: st.bytes_in.load(Ordering::Relaxed),
                    bytes_out: st.bytes_out.load(Ordering::Relaxed),
                    pool_hits: st.pool_hits.load(Ordering::Relaxed),
                    pool_misses: st.pool_misses.load(Ordering::Relaxed),
                    dns_cache_hits: st.dns_cache_hits.load(Ordering::Relaxed),
                    dns_cache_misses: st.dns_cache_misses.load(Ordering::Relaxed),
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
        let ctx_u = Arc::clone(&ctx);
        tokio::spawn(async move {
            while let Ok((stream, _)) = ul.accept().await {
                let c = Arc::clone(&ctx_u);
                tokio::spawn(async move {
                    handle_proxy_conn(stream, c).await;
                });
            }
        });
    }

    let listener = TcpListener::bind(listen_addr).await?;
    loop {
        let (sock, _) = listener.accept().await?;
        let c = Arc::clone(&ctx);
        tokio::spawn(async move {
            handle_proxy_conn(sock, c).await;
        });
    }
}

// ---------------- 3. BENCH-PROXY ----------------
async fn run_bench_proxy(target: String, concurrency: usize, total_reqs: usize) -> io::Result<()> {
    let idx = Arc::new(AtomicUsize::new(0));
    let errs = Arc::new(AtomicUsize::new(0));
    let lats = Arc::new(Mutex::new(Vec::with_capacity(total_reqs)));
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
    for attempt in 0..5 {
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
            if attempt < 4 {
                std::thread::sleep(Duration::from_millis(5));
                continue;
            }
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
        if uffd_fd >= 0 {
            return Ok((regions, uffd_fd));
        }
        if attempt < 4 {
            std::thread::sleep(Duration::from_millis(5));
        }
    }
    Err(io::Error::new(io::ErrorKind::InvalidData, "no uffd fd received after retries"))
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
            write_uffd_stats(stats_path, pages_faulted, pages_prefetched, total_pages, total_fault_ns);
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
                    let raw_addr = ev.arg[1];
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
                                if err == Some(libc::EEXIST) && count > 1 && cp.copy <= 0 {
                                    let mut cp1 = UffdioCopy {
                                        dst: page_addr,
                                        src: src_addr,
                                        len: page_sz,
                                        mode: 0,
                                        copy: 0,
                                    };
                                    let irc1 = unsafe { libc::ioctl(uffd_fd, UFFDIO_COPY as _, &mut cp1) };
                                    if irc1 == 0 {
                                        bitmaps[ri][page_idx] = true;
                                        pages_faulted += 1;
                                        total_fault_ns += ft0.elapsed().as_nanos();
                                        served = true;
                                    } else if io::Error::last_os_error().raw_os_error() == Some(libc::EEXIST) {
                                        bitmaps[ri][page_idx] = true;
                                        served = true;
                                    }
                                } else if err == Some(libc::EEXIST) {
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

// ---------------- 6. FAST DOM/HTML COMPACTOR FOR LLM ----------------
fn strip_ci_blocks(input: &str, tag: &str) -> String {
    let lower = input.to_ascii_lowercase();
    let open_pat = format!("<{tag}");
    let close_pat = format!("</{tag}>");
    let mut out = String::with_capacity(input.len());
    let mut idx = 0usize;
    while idx < input.len() {
        if let Some(rel) = lower[idx..].find(&open_pat) {
            let start = idx + rel;
            out.push_str(&input[idx..start]);
            if let Some(end_rel) = lower[start..].find(&close_pat) {
                idx = start + end_rel + close_pat.len();
            } else {
                break;
            }
        } else {
            out.push_str(&input[idx..]);
            break;
        }
    }
    out
}

fn strip_comments(input: &str) -> String {
    let mut out = String::with_capacity(input.len());
    let mut idx = 0usize;
    while idx < input.len() {
        if let Some(rel) = input[idx..].find("<!--") {
            let start = idx + rel;
            out.push_str(&input[idx..start]);
            if let Some(end_rel) = input[start..].find("-->") {
                idx = start + end_rel + 3;
            } else {
                break;
            }
        } else {
            out.push_str(&input[idx..]);
            break;
        }
    }
    out
}

fn filter_tag(raw_tag: &str) -> Option<String> {
    let inner = raw_tag.trim();
    if inner.is_empty() || inner.starts_with('!') || inner.starts_with('?') {
        return None;
    }
    let is_close = inner.starts_with('/');
    let body = inner.trim_start_matches('/').trim_end_matches('/').trim();
    let tag_name = body
        .split(|c: char| c.is_whitespace())
        .next()
        .unwrap_or("")
        .to_ascii_lowercase();

    const KEEP_TAGS: &[&str] = &[
        "a", "button", "input", "select", "option", "textarea", "form", "label",
        "h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "ul", "ol", "table", "tr", "th", "td",
    ];
    if !KEEP_TAGS.contains(&tag_name.as_str()) {
        return None;
    }
    if is_close {
        return Some(format!("</{tag_name}>"));
    }

    const KEEP_ATTRS: &[&str] = &["id", "href", "type", "name", "value", "placeholder", "role", "aria-label", "for"];
    let rest = body[tag_name.len()..].trim();
    let mut kept_attrs = Vec::new();
    let bytes = rest.as_bytes();
    let mut i = 0usize;
    while i < bytes.len() {
        while i < bytes.len() && bytes[i].is_ascii_whitespace() {
            i += 1;
        }
        let k_start = i;
        while i < bytes.len() && bytes[i] != b'=' && !bytes[i].is_ascii_whitespace() {
            i += 1;
        }
        let attr_name = rest[k_start..i].to_ascii_lowercase();
        while i < bytes.len() && bytes[i].is_ascii_whitespace() {
            i += 1;
        }
        let mut attr_val = String::new();
        if i < bytes.len() && bytes[i] == b'=' {
            i += 1;
            while i < bytes.len() && bytes[i].is_ascii_whitespace() {
                i += 1;
            }
            if i < bytes.len() && (bytes[i] == b'"' || bytes[i] == b'\'') {
                let q = bytes[i];
                i += 1;
                let v_start = i;
                while i < bytes.len() && bytes[i] != q {
                    i += 1;
                }
                attr_val = rest[v_start..i].to_string();
                if i < bytes.len() {
                    i += 1;
                }
            } else {
                let v_start = i;
                while i < bytes.len() && !bytes[i].is_ascii_whitespace() {
                    i += 1;
                }
                attr_val = rest[v_start..i].to_string();
            }
        }
        if KEEP_ATTRS.contains(&attr_name.as_str()) && !attr_val.is_empty() {
            kept_attrs.push(format!("{attr_name}=\"{attr_val}\""));
        }
    }

    if kept_attrs.is_empty() {
        Some(format!("<{tag_name}>"))
    } else {
        Some(format!("<{tag_name} {}>", kept_attrs.join(" ")))
    }
}

fn run_compact_dom(in_path: &str, out_path: &str) -> io::Result<()> {
    let raw = fs::read_to_string(in_path)?;
    let t0 = Instant::now();

    let mut s = strip_comments(&raw);
    for tag in ["head", "script", "style", "svg", "noscript"] {
        s = strip_ci_blocks(&s, tag);
    }

    let mut out = String::with_capacity(s.len() / 4);
    let mut i = 0usize;
    let bytes = s.as_bytes();
    while i < bytes.len() {
        if bytes[i] == b'<' {
            if let Some(rel_end) = s[i..].find('>') {
                let inner = &s[i + 1..i + rel_end];
                if let Some(kept) = filter_tag(inner) {
                    out.push_str(&kept);
                } else if !out.ends_with(' ') && !out.is_empty() {
                    out.push(' ');
                }
                i += rel_end + 1;
                continue;
            }
        }
        let next_lt = s[i..].find('<').map(|p| i + p).unwrap_or(s.len());
        for word in s[i..next_lt].split_whitespace() {
            if !out.is_empty() && !out.ends_with(' ') && !out.ends_with('>') {
                out.push(' ');
            }
            out.push_str(word);
        }
        i = next_lt;
    }

    let compact = out.trim().to_string();
    let elapsed_us = t0.elapsed().as_micros();
    fs::write(out_path, &compact)?;

    let raw_bytes = raw.len();
    let compact_bytes = compact.len();
    let raw_tokens = (raw_bytes + 3) / 4;
    let compact_tokens = (compact_bytes + 3) / 4;
    let saved_pct = if raw_bytes > 0 {
        ((1.0 - (compact_bytes as f64 / raw_bytes as f64)) * 10000.0).round() / 100.0
    } else {
        0.0
    };
    let interactive_preserved = compact.contains("<button") && compact.contains("<input") && compact.contains("<a ");

    println!(
        "{}",
        serde_json::json!({
            "raw_bytes": raw_bytes,
            "compact_bytes": compact_bytes,
            "raw_tokens_est": raw_tokens,
            "compact_tokens_est": compact_tokens,
            "bytes_saved_pct": saved_pct,
            "tokens_saved_pct": saved_pct,
            "elapsed_us": elapsed_us,
            "interactive_preserved": interactive_preserved,
        })
    );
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
            let use_pool = args.iter().any(|a| a == "--pool");
            run_proxy(&listen, upstream, vsock_uds, stats, use_pool).await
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
        "compact-dom" => {
            let inp = arg_val(&args, "--in").expect("--in required");
            let outp = arg_val(&args, "--out").expect("--out required");
            run_compact_dom(&inp, &outp)
        }
        _ => {
            eprintln!("Usage: host-orch <upstream|proxy|bench-proxy|delta-sync|delta-restore|uffd-handler|compact-dom>");
            std::process::exit(1);
        }
    }
}
