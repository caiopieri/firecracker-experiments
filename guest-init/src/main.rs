use std::ffi::CString;
use std::fs;
use std::io::{self, BufRead, BufReader, Read, Write};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::os::unix::io::{AsRawFd, FromRawFd, RawFd};
use std::os::unix::process::CommandExt;
use std::path::Path;
use std::process::{Command, Stdio};
use std::sync::{Mutex, OnceLock};
use std::thread;
use std::time::{Duration, Instant};

const VSOCK_PORT_CTRL: u32 = 5200;
const VSOCK_PORT_HOTMOUNT: u32 = 5201;
const VSOCK_PORT_PROXY: u32 = 5202;
const HOST_CID: u32 = 2;

static BALLOON_HOG: OnceLock<Mutex<Vec<Vec<u8>>>> = OnceLock::new();

fn hog() -> &'static Mutex<Vec<Vec<u8>>> {
    BALLOON_HOG.get_or_init(|| Mutex::new(Vec::new()))
}

fn cstr(s: &str) -> CString {
    CString::new(s).unwrap_or_else(|_| CString::new("").unwrap())
}

fn do_mount(src: &str, target: &str, fstype: &str, flags: libc::c_ulong, data: Option<&str>) -> io::Result<()> {
    let _ = fs::create_dir_all(target);
    let c_src = cstr(src);
    let c_tgt = cstr(target);
    let c_fs = cstr(fstype);
    let c_data = data.map(cstr);
    let ptr = c_data.as_ref().map_or(std::ptr::null(), |d| d.as_ptr() as *const libc::c_void);
    let rc = unsafe { libc::mount(c_src.as_ptr(), c_tgt.as_ptr(), c_fs.as_ptr(), flags, ptr) };
    if rc == 0 {
        Ok(())
    } else {
        Err(io::Error::last_os_error())
    }
}

fn ensure_mount_ignore_busy(src: &str, target: &str, fstype: &str, flags: libc::c_ulong, data: Option<&str>) {
    if let Err(e) = do_mount(src, target, fstype, flags, data) {
        if e.raw_os_error() != Some(libc::EBUSY) {
            eprintln!("mount {target} ({fstype}) failed: {e}");
        }
    }
}

fn is_mounted(mountpoint: &str) -> bool {
    if let Ok(mounts) = fs::read_to_string("/proc/mounts") {
        let needle = format!(" {mountpoint} ");
        return mounts.lines().any(|l| l.contains(&needle));
    }
    false
}

fn mount_size_mb(mountpoint: &str) -> u64 {
    if !is_mounted(mountpoint) {
        return 0;
    }
    let c_path = cstr(mountpoint);
    let mut st: libc::statvfs = unsafe { std::mem::zeroed() };
    let rc = unsafe { libc::statvfs(c_path.as_ptr(), &mut st) };
    if rc == 0 {
        ((st.f_blocks as u128 * st.f_frsize as u128) / (1024 * 1024)) as u64
    } else {
        0
    }
}

fn bring_up_lo() {
    let fd = unsafe { libc::socket(libc::AF_INET, libc::SOCK_DGRAM, 0) };
    if fd < 0 {
        return;
    }
    let mut ifr: libc::ifreq = unsafe { std::mem::zeroed() };
    ifr.ifr_name[0] = b'l' as libc::c_char;
    ifr.ifr_name[1] = b'o' as libc::c_char;
    unsafe {
        if libc::ioctl(fd, libc::SIOCGIFFLAGS as _, &mut ifr) == 0 {
            ifr.ifr_ifru.ifru_flags |= (libc::IFF_UP | libc::IFF_RUNNING) as i16;
            libc::ioctl(fd, libc::SIOCSIFFLAGS as _, &mut ifr);
        }
        libc::close(fd);
    }
}

fn vsock_listen(port: u32) -> io::Result<RawFd> {
    let fd = unsafe { libc::socket(libc::AF_VSOCK, libc::SOCK_STREAM, 0) };
    if fd < 0 {
        return Err(io::Error::last_os_error());
    }
    let mut addr: libc::sockaddr_vm = unsafe { std::mem::zeroed() };
    addr.svm_family = libc::AF_VSOCK as libc::sa_family_t;
    addr.svm_port = port;
    addr.svm_cid = libc::VMADDR_CID_ANY;
    let rc = unsafe {
        libc::bind(
            fd,
            &addr as *const libc::sockaddr_vm as *const libc::sockaddr,
            std::mem::size_of::<libc::sockaddr_vm>() as libc::socklen_t,
        )
    };
    if rc != 0 {
        let err = io::Error::last_os_error();
        unsafe { libc::close(fd) };
        return Err(err);
    }
    if unsafe { libc::listen(fd, 128) } != 0 {
        let err = io::Error::last_os_error();
        unsafe { libc::close(fd) };
        return Err(err);
    }
    Ok(fd)
}

fn vsock_connect(cid: u32, port: u32) -> io::Result<fs::File> {
    let fd = unsafe { libc::socket(libc::AF_VSOCK, libc::SOCK_STREAM, 0) };
    if fd < 0 {
        return Err(io::Error::last_os_error());
    }
    let mut addr: libc::sockaddr_vm = unsafe { std::mem::zeroed() };
    addr.svm_family = libc::AF_VSOCK as libc::sa_family_t;
    addr.svm_port = port;
    addr.svm_cid = cid;
    let rc = unsafe {
        libc::connect(
            fd,
            &addr as *const libc::sockaddr_vm as *const libc::sockaddr,
            std::mem::size_of::<libc::sockaddr_vm>() as libc::socklen_t,
        )
    };
    if rc != 0 {
        let err = io::Error::last_os_error();
        unsafe { libc::close(fd) };
        return Err(err);
    }
    Ok(unsafe { fs::File::from_raw_fd(fd) })
}

fn read_manifest_apps() -> Vec<String> {
    let mut apps = Vec::new();
    if let Ok(raw) = fs::read_to_string("/mnt/user/.sandbox_manifest.json") {
        for app in ["blender", "chromium", "obscura", "sculta", "postgres"] {
            if raw.contains(&format!("\"{app}\"")) {
                apps.push(app.to_string());
            }
        }
    }
    apps
}

fn update_manifest_app(app: &str) {
    let mut apps = read_manifest_apps();
    if !apps.iter().any(|a| a == app) {
        apps.push(app.to_string());
    }
    apps.sort();
    let quoted: Vec<String> = apps.iter().map(|a| format!("\"{a}\"")).collect();
    let content = format!("{{\"mounted_apps\":[{}]}}\n", quoted.join(","));
    let _ = fs::write("/mnt/user/.sandbox_manifest.json", content);
}

fn mount_blender() -> io::Result<()> {
    if !Path::new("/opt/apps/blender/blender.bin").exists() {
        do_mount("/dev/vdc", "/opt/apps/blender", "squashfs", libc::MS_RDONLY, None)?;
    }
    Ok(())
}

fn mount_chromium() -> io::Result<()> {
    if !is_mounted("/dev/shm") {
        do_mount("tmpfs", "/dev/shm", "tmpfs", 0, Some("size=512m,mode=1777"))?;
    }
    if !Path::new("/opt/apps/chromium_ro/usr").exists() {
        let dev = if Path::new("/dev/vdd").exists() { "/dev/vdd" } else { "/dev/vdc" };
        do_mount(dev, "/opt/apps/chromium_ro", "squashfs", libc::MS_RDONLY, None)?;
    }
    if !is_mounted("/opt/apps/chromium_env") {
        let _ = fs::create_dir_all("/tmp/chr_u");
        let _ = fs::create_dir_all("/tmp/chr_w");
        do_mount(
            "overlay",
            "/opt/apps/chromium_env",
            "overlay",
            0,
            Some("lowerdir=/opt/apps/chromium_ro,upperdir=/tmp/chr_u,workdir=/tmp/chr_w"),
        )?;
        let _ = fs::create_dir_all("/opt/apps/chromium_env/tmp");
        let _ = unsafe { libc::chmod(cstr("/opt/apps/chromium_env/tmp").as_ptr(), 0o1777) };
        let _ = fs::create_dir_all("/opt/apps/chromium_env/dev/shm");
        let _ = fs::create_dir_all("/opt/apps/chromium_env/proc");
        let _ = fs::create_dir_all("/opt/apps/chromium_env/sys");
        let _ = fs::create_dir_all("/opt/apps/chromium_env/mnt/user");
        do_mount("/proc", "/opt/apps/chromium_env/proc", "none", libc::MS_BIND, None)?;
        do_mount("/sys", "/opt/apps/chromium_env/sys", "none", libc::MS_BIND, None)?;
        do_mount("/dev", "/opt/apps/chromium_env/dev", "none", libc::MS_BIND, None)?;
        do_mount("/dev/shm", "/opt/apps/chromium_env/dev/shm", "none", libc::MS_BIND, None)?;
        let _ = unsafe { libc::chmod(cstr("/opt/apps/chromium_env/dev/shm").as_ptr(), 0o1777) };
        do_mount("/mnt/user", "/opt/apps/chromium_env/mnt/user", "none", libc::MS_BIND, None)?;
        let _ = fs::write("/opt/apps/chromium_env/etc/hosts", "127.0.0.1 localhost\n");
        let _ = fs::write("/opt/apps/chromium_env/etc/resolv.conf", "nameserver 127.0.0.1\n");
    }
    Ok(())
}

fn mount_obscura() -> io::Result<()> {
    if !Path::new("/opt/apps/obscura/obscura.bin").exists() {
        let dev = if Path::new("/dev/vde").exists() {
            "/dev/vde"
        } else if Path::new("/dev/vdd").exists() {
            "/dev/vdd"
        } else {
            "/dev/vdc"
        };
        do_mount(dev, "/opt/apps/obscura", "squashfs", libc::MS_RDONLY, None)?;
    }
    Ok(())
}

fn mount_sculta() -> io::Result<()> {
    if !Path::new("/opt/apps/sculta/forma").exists() {
        let dev = if Path::new("/dev/vdc").exists() {
            "/dev/vdc"
        } else if Path::new("/dev/vdd").exists() {
            "/dev/vdd"
        } else {
            "/dev/vde"
        };
        do_mount(dev, "/opt/apps/sculta", "squashfs", libc::MS_RDONLY, None)?;
    }
    Ok(())
}

fn mount_postgres() -> io::Result<()> {
    if !is_mounted("/dev/shm") {
        do_mount("tmpfs", "/dev/shm", "tmpfs", 0, Some("size=128m,mode=1777"))?;
    }
    if !Path::new("/opt/apps/postgres/bin/postgres").exists() {
        let dev = if Path::new("/dev/vdc").exists() {
            "/dev/vdc"
        } else if Path::new("/dev/vdd").exists() {
            "/dev/vdd"
        } else {
            "/dev/vde"
        };
        do_mount(dev, "/opt/apps/postgres", "squashfs", libc::MS_RDONLY, None)?;
    }
    if Path::new("/opt/apps/postgres/bin/sh").exists() && Path::new("/bin/sh").exists() {
        let _ = do_mount("/opt/apps/postgres/bin/sh", "/bin/sh", "none", libc::MS_BIND, None);
    }
    if Path::new("/opt/apps/postgres/share").exists() {
        let _ = do_mount("/opt/apps/postgres/share", "/usr/share/postgresql/15", "none", libc::MS_BIND, None);
    }
    if Path::new("/opt/apps/postgres/zoneinfo").exists() {
        let _ = do_mount("/opt/apps/postgres/zoneinfo", "/usr/share/zoneinfo", "none", libc::MS_BIND, None);
    }
    if Path::new("/opt/apps/postgres/pglib").exists() {
        let _ = do_mount("/opt/apps/postgres/pglib", "/usr/lib/postgresql/15/lib", "none", libc::MS_BIND, None);
    }
    Ok(())
}

fn start_vsock_to_tcp_forwarder(vsock_port: u32, tcp_addr: &'static str) {
    thread::spawn(move || {
        let lfd = match vsock_listen(vsock_port) {
            Ok(fd) => fd,
            Err(_) => return,
        };
        loop {
            let cfd = unsafe { libc::accept(lfd, std::ptr::null_mut(), std::ptr::null_mut()) };
            if cfd < 0 {
                thread::sleep(Duration::from_millis(2));
                continue;
            }
            thread::spawn(move || {
                let vs_r = unsafe { fs::File::from_raw_fd(cfd) };
                let vs_dup = unsafe { libc::dup(cfd) };
                if vs_dup < 0 {
                    return;
                }
                let mut vs_w = unsafe { fs::File::from_raw_fd(vs_dup) };
                let mut tcp_r = match TcpStream::connect(tcp_addr) {
                    Ok(t) => t,
                    Err(_) => return,
                };
                let mut tcp_w = match tcp_r.try_clone() {
                    Ok(t) => t,
                    Err(_) => return,
                };
                let mut vs_r_mut = vs_r;
                let t1 = thread::spawn(move || {
                    let _ = io::copy(&mut vs_r_mut, &mut tcp_w);
                    let _ = tcp_w.shutdown(std::net::Shutdown::Write);
                });
                let _ = io::copy(&mut tcp_r, &mut vs_w);
                let _ = unsafe { libc::shutdown(vs_w.as_raw_fd(), libc::SHUT_WR) };
                let _ = t1.join();
            });
        }
    });
}

fn sum_proc_rss_mb(needle: &str) -> f64 {
    let mut total_kb = 0u64;
    if let Ok(entries) = fs::read_dir("/proc") {
        for e in entries.flatten() {
            let name = e.file_name();
            let s = name.to_string_lossy();
            if !s.bytes().all(|b| b.is_ascii_digit()) {
                continue;
            }
            if let Ok(cmd) = fs::read(format!("/proc/{s}/cmdline")) {
                let text = String::from_utf8_lossy(&cmd);
                if text.contains(needle) {
                    if let Ok(st) = fs::read_to_string(format!("/proc/{s}/status")) {
                        for ln in st.lines() {
                            if ln.starts_with("VmRSS:") {
                                if let Some(kb) = ln.split_whitespace().nth(1).and_then(|v| v.parse::<u64>().ok()) {
                                    total_kb += kb;
                                }
                                break;
                            }
                        }
                    }
                }
            }
        }
    }
    ((total_kb as f64 / 1024.0) * 100.0).round() / 100.0
}

fn run_and_measure(mut cmd: Command, proc_needle: &str) -> io::Result<(i32, f64, f64, String, String)> {
    cmd.stdout(Stdio::piped()).stderr(Stdio::piped());
    let t0 = Instant::now();
    let mut child = cmd.spawn()?;
    let mut out_pipe = child.stdout.take().unwrap();
    let mut err_pipe = child.stderr.take().unwrap();

    let t_out = thread::spawn(move || {
        let mut s = Vec::new();
        let _ = out_pipe.read_to_end(&mut s);
        String::from_utf8_lossy(&s).into_owned()
    });
    let t_err = thread::spawn(move || {
        let mut s = Vec::new();
        let _ = err_pipe.read_to_end(&mut s);
        String::from_utf8_lossy(&s).into_owned()
    });

    let mut peak_rss = 0.0f64;
    let status = loop {
        peak_rss = peak_rss.max(sum_proc_rss_mb(proc_needle));
        match child.try_wait()? {
            Some(st) => break st,
            None => thread::sleep(Duration::from_millis(15)),
        }
    };
    let ms = (t0.elapsed().as_secs_f64() * 1000.0 * 100.0).round() / 100.0;
    let stdout = t_out.join().unwrap_or_default();
    let stderr = t_err.join().unwrap_or_default();
    Ok((status.code().unwrap_or(-1), ms, peak_rss, stdout, stderr))
}

fn json_escape(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 8);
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

fn start_tcp_to_vsock_bridge() {
    thread::spawn(|| {
        let listener = match TcpListener::bind("127.0.0.1:3128") {
            Ok(l) => l,
            Err(_) => return,
        };
        for conn in listener.incoming().flatten() {
            thread::spawn(move || {
                let vs = match vsock_connect(HOST_CID, VSOCK_PORT_PROXY) {
                    Ok(f) => f,
                    Err(_) => return,
                };
                let mut tcp_r = match conn.try_clone() {
                    Ok(c) => c,
                    Err(_) => return,
                };
                let mut tcp_w = conn;
                let vs_dup = unsafe { libc::dup(vs.as_raw_fd()) };
                if vs_dup < 0 {
                    return;
                }
                let mut vs_r = vs;
                let mut vs_w = unsafe { fs::File::from_raw_fd(vs_dup) };

                let t1 = thread::spawn(move || {
                    let _ = io::copy(&mut tcp_r, &mut vs_w);
                    let _ = unsafe { libc::shutdown(vs_w.as_raw_fd(), libc::SHUT_WR) };
                });
                let _ = io::copy(&mut vs_r, &mut tcp_w);
                let _ = tcp_w.shutdown(std::net::Shutdown::Write);
                let _ = t1.join();
            });
        }
    });
}

fn handle_client(stream_fd: RawFd, init_us: u128, profile: &str) {
    let f = unsafe { fs::File::from_raw_fd(stream_fd) };
    let mut writer = match f.try_clone() {
        Ok(w) => w,
        Err(_) => return,
    };
    let mut reader = BufReader::new(f);
    let mut line = String::new();
    while match reader.read_line(&mut line) {
        Ok(n) => n > 0,
        Err(_) => false,
    } {
        let cmd = line.trim().to_string();
        line.clear();
        if cmd.is_empty() {
            continue;
        }
        let parts: Vec<&str> = cmd.split_whitespace().collect();
        let resp = match parts[0] {
            "PING" => {
                let uptime_ms: f64 = fs::read_to_string("/proc/uptime")
                    .ok()
                    .and_then(|s| s.split_whitespace().next()?.parse::<f64>().ok())
                    .map(|u| (u * 1000.0 * 100.0).round() / 100.0)
                    .unwrap_or(0.0);
                let mut ifaces = Vec::new();
                if let Ok(entries) = fs::read_dir("/sys/class/net") {
                    for e in entries.flatten() {
                        if let Some(n) = e.file_name().to_str() {
                            ifaces.push(format!("\"{}\"", json_escape(n)));
                        }
                    }
                }
                ifaces.sort();
                let apps: Vec<String> = read_manifest_apps().into_iter().map(|a| format!("\"{a}\"")).collect();
                let shm_mb = mount_size_mb("/dev/shm");
                let tmp_mb = mount_size_mb("/tmp");
                format!(
                    "{{\"ok\":true,\"init_us\":{},\"kernel_uptime_ms\":{},\"profile\":\"{}\",\"net_ifaces\":[{}],\"shm_mb\":{},\"tmp_mb\":{},\"mounted_apps\":[{}]}}\n",
                    init_us, uptime_ms, json_escape(profile), ifaces.join(","), shm_mb, tmp_mb, apps.join(",")
                )
            }
            "HOTMOUNT" => {
                let app = parts.get(1).copied().unwrap_or("");
                let t0 = Instant::now();
                let mut err_msg = String::new();
                match vsock_connect(HOST_CID, VSOCK_PORT_HOTMOUNT) {
                    Ok(mut hf) => {
                        let _ = hf.write_all(format!("{app}\n").as_bytes());
                        let mut hbr = BufReader::new(hf);
                        let mut ack = String::new();
                        let _ = hbr.read_line(&mut ack);
                        if ack.trim() != "OK" {
                            err_msg = format!("host hotmount ack: {}", ack.trim());
                        }
                    }
                    Err(e) => err_msg = format!("vsock hotmount connect failed: {e}"),
                }
                if err_msg.is_empty() {
                    let res = match app {
                        "blender" => mount_blender(),
                        "chromium" => mount_chromium(),
                        "obscura" => mount_obscura(),
                        "sculta" => mount_sculta(),
                        "postgres" => mount_postgres(),
                        _ => Err(io::Error::new(io::ErrorKind::InvalidInput, "unknown app")),
                    };
                    if let Err(e) = res {
                        err_msg = format!("guest mount {app} failed: {e}");
                    } else {
                        update_manifest_app(app);
                    }
                }
                let us = t0.elapsed().as_micros();
                let shm_mb = mount_size_mb("/dev/shm");
                if err_msg.is_empty() {
                    format!("{{\"ok\":true,\"app\":\"{}\",\"hotmount_us\":{},\"shm_mb\":{}}}\n", json_escape(app), us, shm_mb)
                } else {
                    format!("{{\"ok\":false,\"error\":\"{}\"}}\n", json_escape(&err_msg))
                }
            }
            "BLENDER_VER" => {
                let t0 = Instant::now();
                let out = Command::new("/opt/apps/blender/glibc/ld-linux-x86-64.so.2")
                    .args([
                        "--library-path",
                        "/opt/apps/blender/lib:/opt/apps/blender/glibc",
                        "/opt/apps/blender/blender.bin",
                        "--background",
                        "--version",
                    ])
                    .env("BLENDER_SYSTEM_DATAFILES", "/opt/apps/blender/3.6/datafiles")
                    .env("BLENDER_SYSTEM_SCRIPTS", "/opt/apps/blender/3.6/scripts")
                    .output();
                let ms = (t0.elapsed().as_secs_f64() * 1000.0 * 100.0).round() / 100.0;
                match out {
                    Ok(o) => {
                        let txt = String::from_utf8_lossy(&o.stdout);
                        let first = txt
                            .lines()
                            .map(|l| l.trim())
                            .find(|l| l.starts_with("Blender "))
                            .or_else(|| txt.lines().map(|l| l.trim()).find(|l| !l.is_empty()))
                            .unwrap_or("");
                        format!("{{\"rc\":{},\"ms\":{},\"version\":\"{}\"}}\n", o.status.code().unwrap_or(-1), ms, json_escape(first))
                    }
                    Err(e) => format!("{{\"rc\":-1,\"ms\":{},\"error\":\"{}\"}}\n", ms, json_escape(&e.to_string())),
                }
            }
            "SCULTA_VER" => {
                let t0 = Instant::now();
                let out = Command::new("/opt/apps/sculta/forma")
                    .arg("--version")
                    .output();
                let ms = (t0.elapsed().as_secs_f64() * 1000.0 * 100.0).round() / 100.0;
                match out {
                    Ok(o) => {
                        let txt = String::from_utf8_lossy(&o.stdout);
                        let first = txt.lines().next().unwrap_or("").trim();
                        format!("{{\"rc\":{},\"ms\":{},\"version\":\"{}\"}}\n", o.status.code().unwrap_or(-1), ms, json_escape(first))
                    }
                    Err(e) => format!("{{\"rc\":-1,\"ms\":{},\"error\":\"{}\"}}\n", ms, json_escape(&e.to_string())),
                }
            }
            "SCULTA_TEST" => {
                let scene = "/mnt/user/sculta_scene.sc";
                let glb = "/mnt/user/sculta_out.glb";
                let png = "/mnt/user/sculta_render.png";
                let _ = fs::write(
                    scene,
                    "base = box(2, 2, 1) | bevel(\"all\", 0.08)\ntop = sphere(0.8) | move(0, 0, 1.1)\n",
                );
                let mut cmd = Command::new("/opt/apps/sculta/forma");
                cmd.args([
                    "eval", "--scene", "--out", glb, "--render", png, "--size", "512", "--view", "quad", "--json", scene,
                ]);
                match run_and_measure(cmd, "forma") {
                    Ok((rc, ms, peak_rss, out_s, err_s)) => {
                        let glb_b = fs::metadata(glb).map(|m| m.len()).unwrap_or(0);
                        let png_b = fs::metadata(png).map(|m| m.len()).unwrap_or(0);
                        let snip: String = out_s.chars().take(400).collect();
                        let esnip: String = err_s.chars().take(200).collect();
                        format!(
                            "{{\"rc\":{},\"ms\":{},\"peak_rss_mb\":{},\"glb_bytes\":{},\"png_bytes\":{},\"out\":\"{}\",\"stderr\":\"{}\"}}\n",
                            rc, ms, peak_rss, glb_b, png_b, json_escape(&snip), json_escape(&esnip)
                        )
                    }
                    Err(e) => format!("{{\"rc\":-1,\"error\":\"{}\"}}\n", json_escape(&e.to_string())),
                }
            }
            "BACKEND_START" => {
                thread::spawn(|| {
                    if let Ok(listener) = TcpListener::bind("127.0.0.1:8080") {
                        let mut seq = 0u64;
                        for mut s in listener.incoming().flatten() {
                            seq += 1;
                            let mut buf = [0u8; 1024];
                            let _ = s.read(&mut buf);
                            let body = format!("{{\"ok\":true,\"service\":\"user-backend\",\"req_seq\":{seq},\"isolated\":true}}");
                            let resp = format!(
                                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                                body.len()
                            );
                            let _ = s.write_all(resp.as_bytes());
                            let _ = s.shutdown(std::net::Shutdown::Write);
                        }
                    }
                });
                start_vsock_to_tcp_forwarder(8080, "127.0.0.1:8080");
                "{\"ok\":true,\"vsock_port\":8080}\n".to_string()
            }
            "PG_START" => {
                let t0 = Instant::now();
                let _ = mount_postgres();
                let pgdata = "/mnt/user/pgdata";
                let _ = fs::create_dir_all(pgdata);
                let _ = fs::create_dir_all("/var/run/postgresql");
                unsafe {
                    libc::chmod(cstr("/mnt/user").as_ptr(), 0o755);
                    libc::chown(cstr(pgdata).as_ptr(), 101, 101);
                    libc::chown(cstr("/var/run/postgresql").as_ptr(), 101, 101);
                }
                let mut err_s = String::new();
                if !Path::new("/mnt/user/pgdata/PG_VERSION").exists() {
                    let init_out = Command::new("/opt/apps/postgres/bin/initdb")
                        .args(["-D", pgdata, "-U", "postgres", "--auth=trust", "--encoding=UTF8", "--no-locale", "-L", "/opt/apps/postgres/share"])
                        .env("PGSHAREDIR", "/opt/apps/postgres/share")
                        .env("PGLIB", "/opt/apps/postgres/pglib")
                        .uid(101)
                        .gid(101)
                        .output();
                    if let Ok(o) = init_out {
                        if !o.status.success() {
                            err_s = format!("initdb: {} | {}", String::from_utf8_lossy(&o.stderr), String::from_utf8_lossy(&o.stdout));
                        }
                    } else if let Err(e) = init_out {
                        err_s = format!("initdb spawn: {e}");
                    }
                }
                if err_s.is_empty() {
                    let _ = fs::OpenOptions::new()
                        .create(true)
                        .append(true)
                        .open("/mnt/user/pgdata/pg_hba.conf")
                        .and_then(|mut f| f.write_all(b"\nhost all all 127.0.0.1/32 trust\n"));
                    let ctl_out = Command::new("/opt/apps/postgres/bin/pg_ctl")
                        .args([
                            "-D", pgdata, "-l", "/tmp/pg.log",
                            "-o", "-h 127.0.0.1 -p 5432 -k /var/run/postgresql -c shared_buffers=16MB -c max_connections=20",
                            "-w", "start",
                        ])
                        .env("PGSHAREDIR", "/opt/apps/postgres/share")
                        .env("PGLIB", "/opt/apps/postgres/pglib")
                        .uid(101)
                        .gid(101)
                        .output();
                    if let Ok(o) = ctl_out {
                        if !o.status.success() {
                            let log = fs::read_to_string("/tmp/pg.log").unwrap_or_default();
                            err_s = format!("pg_ctl: {} | log: {}", String::from_utf8_lossy(&o.stderr), log);
                        }
                    } else if let Err(e) = ctl_out {
                        err_s = format!("pg_ctl spawn: {e}");
                    }
                }
                if err_s.is_empty() {
                    start_vsock_to_tcp_forwarder(5432, "127.0.0.1:5432");
                    let ms = (t0.elapsed().as_secs_f64() * 1000.0 * 100.0).round() / 100.0;
                    format!("{{\"ok\":true,\"ms\":{},\"vsock_port\":5432}}\n", ms)
                } else {
                    format!("{{\"ok\":false,\"error\":\"{}\"}}\n", json_escape(&err_s))
                }
            }
            "SQLITE_BENCH" => {
                let n: usize = parts.get(1).and_then(|s| s.parse().ok()).unwrap_or(100);
                if let Err(e) = mount_postgres() {
                    format!("{{\"ok\":false,\"error\":\"mount_postgres: {}\"}}\n", json_escape(&e.to_string()))
                } else {
                    let db_path = "/mnt/user/local_agent.db";
                    let mut sql = String::from("PRAGMA journal_mode=WAL;\nPRAGMA synchronous=NORMAL;\nCREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v INT);\n");
                    for i in 0..n {
                        sql.push_str(&format!("INSERT OR REPLACE INTO kv VALUES('k{i}', {i});\n"));
                    }
                    sql.push_str("SELECT count(*), sum(v) FROM kv;\n");
                    let t0 = Instant::now();
                    match Command::new("/opt/apps/postgres/bin/sqlite3")
                        .arg(db_path)
                        .stdin(Stdio::piped())
                        .stdout(Stdio::piped())
                        .stderr(Stdio::piped())
                        .spawn()
                    {
                        Ok(mut child) => {
                            if let Some(mut sin) = child.stdin.take() {
                                let _ = sin.write_all(sql.as_bytes());
                            }
                            match child.wait_with_output() {
                                Ok(out) => {
                                    let ms = (t0.elapsed().as_secs_f64() * 1000.0 * 100.0).round() / 100.0;
                                    let us_per_op = ((t0.elapsed().as_micros() as f64 / n.max(1) as f64) * 100.0).round() / 100.0;
                                    let stdout = String::from_utf8_lossy(&out.stdout).trim().to_string();
                                    let stderr = String::from_utf8_lossy(&out.stderr).trim().to_string();
                                    format!(
                                        "{{\"ok\":{},\"ops\":{},\"ms\":{},\"us_per_op\":{},\"out\":\"{}\",\"err\":\"{}\"}}\n",
                                        out.status.success(), n, ms, us_per_op, json_escape(&stdout), json_escape(&stderr)
                                    )
                                }
                                Err(e) => format!("{{\"ok\":false,\"error\":\"wait: {}\"}}\n", json_escape(&e.to_string())),
                            }
                        }
                        Err(e) => format!("{{\"ok\":false,\"error\":\"spawn: {}\"}}\n", json_escape(&e.to_string())),
                    }
                }
            }
            "CHROMIUM_TEST" => {
                let url = parts.get(1).copied().unwrap_or("http://api.authorized.local/app");
                let mut cmd = Command::new("/usr/bin/chromium");
                cmd.args([
                    "--headless=new",
                    "--ozone-platform=headless",
                    "--no-sandbox",
                    "--disable-gpu",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-background-networking",
                    "--disable-sync",
                    "--disable-breakpad",
                    "--proxy-server=http://127.0.0.1:3128",
                    "--user-data-dir=/mnt/user/ultra-chrome",
                    "--dump-dom",
                    url,
                ]);
                cmd.env("HOME", "/tmp");
                cmd.env("TMPDIR", "/tmp");
                cmd.env("XDG_CONFIG_HOME", "/tmp");
                cmd.env("XDG_CACHE_HOME", "/tmp");
                unsafe {
                    cmd.pre_exec(|| {
                        let root = cstr("/opt/apps/chromium_env");
                        if libc::chroot(root.as_ptr()) != 0 {
                            return Err(io::Error::last_os_error());
                        }
                        if libc::chdir(cstr("/").as_ptr()) != 0 {
                            return Err(io::Error::last_os_error());
                        }
                        Ok(())
                    });
                }
                match run_and_measure(cmd, "chromium") {
                    Ok((rc, ms, peak_rss, dom, err_s)) => {
                        let snippet: String = dom.chars().take(600).collect();
                        let esnip: String = err_s.chars().take(250).collect();
                        format!(
                            "{{\"rc\":{},\"ms\":{},\"peak_rss_mb\":{},\"shm_mb\":{},\"dom_snippet\":\"{}\",\"stderr\":\"{}\"}}\n",
                            rc, ms, peak_rss, mount_size_mb("/dev/shm"), json_escape(&snippet), json_escape(&esnip)
                        )
                    }
                    Err(e) => format!("{{\"rc\":-1,\"error\":\"{}\"}}\n", json_escape(&e.to_string())),
                }
            }
            "OBSCURA_TEST" => {
                let url = parts.get(1).copied().unwrap_or("http://api.authorized.local/js_app");
                let mut cmd = Command::new("/opt/apps/obscura/lib/ld-linux-x86-64.so.2");
                cmd.args([
                    "--library-path",
                    "/opt/apps/obscura/lib",
                    "/opt/apps/obscura/obscura.bin",
                    "--proxy",
                    "http://127.0.0.1:3128",
                    "--allow-private-network",
                    "--storage-dir",
                    "/mnt/user/obscura-store",
                    "fetch",
                    "--dump",
                    "html",
                    url,
                ]);
                cmd.env("HOME", "/tmp");
                cmd.env("TMPDIR", "/tmp");
                match run_and_measure(cmd, "obscura.bin") {
                    Ok((rc, ms, peak_rss, html, err_s)) => {
                        let snippet: String = html.chars().take(600).collect();
                        let esnip: String = err_s.chars().take(250).collect();
                        format!(
                            "{{\"rc\":{},\"ms\":{},\"peak_rss_mb\":{},\"shm_mb\":{},\"dom_snippet\":\"{}\",\"stderr\":\"{}\"}}\n",
                            rc, ms, peak_rss, mount_size_mb("/dev/shm"), json_escape(&snippet), json_escape(&esnip)
                        )
                    }
                    Err(e) => format!("{{\"rc\":-1,\"error\":\"{}\"}}\n", json_escape(&e.to_string())),
                }
            }
            "VSOCK_HTTP" => {
                let url = parts.get(1).copied().unwrap_or("http://api.authorized.local/v1/secret");
                let tok = parts.get(2).copied().unwrap_or("DUMMY_API_TOKEN");
                let host = url
                    .strip_prefix("http://")
                    .unwrap_or(url)
                    .split('/')
                    .next()
                    .unwrap_or("api.authorized.local");

                let mut status_code = 0i32;
                let mut body = String::new();
                if let Ok(mut vf) = vsock_connect(HOST_CID, VSOCK_PORT_PROXY) {
                    let req = format!(
                        "GET {url} HTTP/1.1\r\nHost: {host}\r\nAuthorization: Bearer {tok}\r\nConnection: close\r\n\r\n"
                    );
                    let _ = vf.write_all(req.as_bytes());
                    let mut raw = String::new();
                    let _ = vf.read_to_string(&mut raw);
                    if let Some((hdr, b)) = raw.split_once("\r\n\r\n") {
                        status_code = hdr
                            .lines()
                            .next()
                            .and_then(|l| l.split_whitespace().nth(1))
                            .and_then(|c| c.parse::<i32>().ok())
                            .unwrap_or(0);
                        body = b.trim().to_string();
                    }
                }
                let direct_err = match TcpStream::connect_timeout(
                    &"169.254.169.254:80".parse::<SocketAddr>().unwrap(),
                    Duration::from_millis(200),
                ) {
                    Ok(_) => "UNEXPECTED_CONNECT".to_string(),
                    Err(e) => e.to_string(),
                };
                format!(
                    "{{\"status\":{},\"body\":\"{}\",\"direct_ssrf_err\":\"{}\"}}\n",
                    status_code, json_escape(&body), json_escape(&direct_err)
                )
            }
            "MEM_ALLOC" => {
                let mb: usize = parts.get(1).and_then(|s| s.parse().ok()).unwrap_or(64);
                let mut buf = vec![0u8; mb * 1024 * 1024];
                for i in (0..buf.len()).step_by(4096) {
                    buf[i] = 0x55;
                }
                hog().lock().unwrap().push(buf);
                let rss_pages = fs::read_to_string("/proc/self/statm")
                    .ok()
                    .and_then(|s| s.split_whitespace().nth(1)?.parse::<u64>().ok())
                    .unwrap_or(0);
                format!("{{\"ok\":true,\"alloc_mb\":{},\"guest_rss_mb\":{}}}\n", mb, (rss_pages * 4096) / (1024 * 1024))
            }
            "MEM_FREE" => {
                hog().lock().unwrap().clear();
                let rss_pages = fs::read_to_string("/proc/self/statm")
                    .ok()
                    .and_then(|s| s.split_whitespace().nth(1)?.parse::<u64>().ok())
                    .unwrap_or(0);
                format!("{{\"ok\":true,\"guest_rss_mb\":{}}}\n", (rss_pages * 4096) / (1024 * 1024))
            }
            "SHUTDOWN" => {
                let _ = writer.write_all(b"{\"ok\":true}\n");
                let _ = writer.flush();
                unsafe {
                    libc::sync();
                    libc::umount(cstr("/mnt/user").as_ptr());
                    libc::sync();
                    libc::reboot(libc::RB_AUTOBOOT);
                }
                break;
            }
            _ => "{\"ok\":false,\"error\":\"unknown command\"}\n".to_string(),
        };
        if writer.write_all(resp.as_bytes()).is_err() || writer.flush().is_err() {
            break;
        }
    }
}

fn main() {
    let t0 = Instant::now();

    ensure_mount_ignore_busy("proc", "/proc", "proc", 0, None);
    ensure_mount_ignore_busy("sysfs", "/sys", "sysfs", 0, None);
    ensure_mount_ignore_busy("devtmpfs", "/dev", "devtmpfs", 0, None);
    ensure_mount_ignore_busy("devpts", "/dev/pts", "devpts", 0, None);
    ensure_mount_ignore_busy("tmpfs", "/run", "tmpfs", 0, Some("size=32m"));

    let cmdline = fs::read_to_string("/proc/cmdline").unwrap_or_default();
    let mut profile = "offline".to_string();
    for tok in cmdline.split_whitespace() {
        if let Some(p) = tok.strip_prefix("vm_profile=") {
            profile = p.to_string();
        }
    }
    if profile == "browser" {
        ensure_mount_ignore_busy("tmpfs", "/tmp", "tmpfs", 0, Some("size=256m"));
        ensure_mount_ignore_busy("tmpfs", "/dev/shm", "tmpfs", 0, Some("size=512m,mode=1777"));
    } else {
        ensure_mount_ignore_busy("tmpfs", "/tmp", "tmpfs", 0, Some("size=64m"));
    }

    bring_up_lo();

    if Path::new("/dev/vdb").exists() {
        let _ = do_mount("/dev/vdb", "/mnt/user", "ext4", 0, None);
        for app in read_manifest_apps() {
            if app == "blender" && Path::new("/dev/vdc").exists() {
                let _ = mount_blender();
            } else if app == "chromium" {
                let _ = mount_chromium();
            } else if app == "obscura" {
                let _ = mount_obscura();
            } else if app == "sculta" {
                let _ = mount_sculta();
            }
        }
    }

    start_tcp_to_vsock_bridge();

    let listen_fd = vsock_listen(VSOCK_PORT_CTRL).expect("vsock listen failed");
    let init_us = t0.elapsed().as_micros();

    loop {
        let client_fd = unsafe { libc::accept(listen_fd, std::ptr::null_mut(), std::ptr::null_mut()) };
        if client_fd < 0 {
            let err = io::Error::last_os_error();
            if err.kind() == io::ErrorKind::Interrupted {
                continue;
            }
            thread::sleep(Duration::from_millis(5));
            continue;
        }
        let prof_clone = profile.clone();
        thread::spawn(move || handle_client(client_fd, init_us, &prof_clone));
    }
}
