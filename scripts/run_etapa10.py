#!/usr/bin/env python3
import http.client
import json
import os
import shutil
import socket
import subprocess
import threading
import time

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
ART_DIR = os.path.join(ROOT_DIR, "artifacts")
RUN_DIR = "/tmp/fc_e10"


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path):
        super().__init__("localhost")
        self.socket_path = socket_path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(self.socket_path)
        self.sock = sock


def fc_api(sock_path, method, path, body=None):
    conn = UnixHTTPConnection(sock_path)
    headers = {"Accept": "application/json"}
    payload = json.dumps(body) if body is not None else None
    if payload is not None:
        headers["Content-Type"] = "application/json"
    conn.request(method, path, body=payload, headers=headers)
    resp = conn.getresponse()
    raw = resp.read().decode("utf-8")
    conn.close()
    if resp.status not in (200, 204):
        raise RuntimeError(f"Firecracker API {method} {path} failed ({resp.status}): {raw}")
    return raw


def run_cmd(cmd, check=True):
    return subprocess.run(cmd, check=check, capture_output=True, text=True)


def create_ext4(path, size_mb=128):
    with open(path, "wb") as f:
        f.truncate(size_mb * 1024 * 1024)
    run_cmd(["mkfs.ext4", "-F", path])


def read_proc_rss_mb(pid):
    try:
        with open(f"/proc/{pid}/status", "r") as f:
            for ln in f:
                if ln.startswith("VmRSS:"):
                    return round(int(ln.split()[1]) / 1024.0, 2)
    except Exception:
        pass
    return 0.0


def vsock_cmd(vsock_uds, cmd_line, timeout=30.0):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    sock.connect(vsock_uds)
    sock.sendall(b"CONNECT 5200\n")
    ack = b""
    while not ack.endswith(b"\n"):
        ch = sock.recv(64)
        if not ch:
            sock.close()
            raise RuntimeError("vsock EOF waiting for CONNECT ack")
        ack += ch
    if not ack.startswith(b"OK "):
        sock.close()
        raise RuntimeError(f"vsock CONNECT rejected: {ack!r}")

    sock.sendall((cmd_line + "\n").encode("utf-8"))
    resp = b""
    while not resp.endswith(b"\n"):
        ch = sock.recv(4096)
        if not ch:
            break
        resp += ch
    sock.close()
    return json.loads(resp.decode("utf-8").strip())


def wait_for_vsock_ping(vsock_uds, timeout=20.0):
    deadline = time.monotonic() + timeout
    last_err = None
    while time.monotonic() < deadline:
        try:
            res = vsock_cmd(vsock_uds, "PING", timeout=2.0)
            if res.get("ok"):
                return res
        except Exception as e:
            last_err = e
            time.sleep(0.005)
    raise RuntimeError(f"Timed out waiting for vsock PING: {last_err}")


def stop_vm(proc, vsock_uds, log_f):
    try:
        vsock_cmd(vsock_uds, "SHUTDOWN", timeout=2.0)
    except Exception:
        pass
    try:
        proc.wait(timeout=2.5)
    except subprocess.TimeoutExpired:
        proc.terminate()
        proc.wait(timeout=3.0)
    log_f.close()


class HotmountServer:
    def __init__(self, uds_5201):
        self.uds_5201 = uds_5201
        self.active_api_sock = None
        self.stop_evt = threading.Event()
        self.patch_times_ms = {}

    def start(self):
        if os.path.exists(self.uds_5201):
            os.unlink(self.uds_5201)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(self.uds_5201)
        srv.listen(16)
        srv.settimeout(0.2)

        def loop():
            while not self.stop_evt.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except Exception:
                    break
                try:
                    app = conn.recv(128).decode("utf-8").strip()
                    img_map = {
                        "blender": os.path.join(ART_DIR, "blender-ultra.sqsh"),
                        "sculta": os.path.join(ART_DIR, "sculta.sqsh"),
                        "chromium": os.path.join(ART_DIR, "chromium.sqsh"),
                    }
                    t0 = time.monotonic()
                    fc_api(self.active_api_sock, "PATCH", f"/drives/app_{app}", {
                        "drive_id": f"app_{app}",
                        "path_on_host": img_map[app],
                    })
                    self.patch_times_ms[app] = round((time.monotonic() - t0) * 1000.0, 2)
                    conn.sendall(b"OK\n")
                except Exception as e:
                    conn.sendall(f"ERR {e}\n".encode("utf-8"))
                finally:
                    conn.close()
            srv.close()

        th = threading.Thread(target=loop, daemon=True)
        th.start()
        return th


def start_ultra_vm(
    api_sock,
    vsock_uds,
    kernel_path,
    boot_args,
    user_disk,
    log_path,
    app_blender_path=None,
    app_chromium_path=None,
    mem_mib=1024,
):
    for p in (api_sock, vsock_uds):
        if os.path.exists(p):
            os.unlink(p)
    fc_bin = os.path.join(ART_DIR, "firecracker")
    log_f = open(log_path, "w")
    proc = subprocess.Popen([fc_bin, "--api-sock", api_sock], stdout=log_f, stderr=subprocess.STDOUT)
    for _ in range(100):
        if os.path.exists(api_sock):
            break
        time.sleep(0.01)

    fc_api(api_sock, "PUT", "/machine-config", {
        "vcpu_count": 2,
        "mem_size_mib": mem_mib,
        "smt": False,
    })
    fc_api(api_sock, "PUT", "/boot-source", {
        "kernel_image_path": kernel_path,
        "boot_args": boot_args,
    })
    fc_api(api_sock, "PUT", "/drives/rootfs", {
        "drive_id": "rootfs",
        "path_on_host": os.path.join(ART_DIR, "ultra-base.sqsh"),
        "is_root_device": True,
        "is_read_only": True,
    })
    fc_api(api_sock, "PUT", "/drives/user", {
        "drive_id": "user",
        "path_on_host": user_disk,
        "is_root_device": False,
        "is_read_only": False,
    })
    if app_blender_path:
        fc_api(api_sock, "PUT", "/drives/app_blender", {
            "drive_id": "app_blender",
            "path_on_host": app_blender_path,
            "is_root_device": False,
            "is_read_only": True,
        })
    if app_chromium_path:
        fc_api(api_sock, "PUT", "/drives/app_chromium", {
            "drive_id": "app_chromium",
            "path_on_host": app_chromium_path,
            "is_root_device": False,
            "is_read_only": True,
        })
    fc_api(api_sock, "PUT", "/vsock", {
        "guest_cid": 3,
        "uds_path": vsock_uds,
    })
    t_start = time.monotonic()
    fc_api(api_sock, "PUT", "/actions", {"action_type": "InstanceStart"})
    return proc, log_f, t_start


def main():
    shutil.rmtree(RUN_DIR, ignore_errors=True)
    os.makedirs(RUN_DIR, exist_ok=True)
    meta = json.load(open(os.path.join(ART_DIR, "ultra_meta.json")))

    host_orch = os.path.join(ART_DIR, "host-orch")
    vsock_uds = os.path.join(RUN_DIR, "v.sock")
    proxy_stats_path = os.path.join(RUN_DIR, "proxy_stats.json")

    up_proc = subprocess.Popen([host_orch, "upstream", "--listen", "127.0.0.1:18081"])
    px_proc = subprocess.Popen([
        host_orch, "proxy",
        "--listen", "127.0.0.1:13128",
        "--upstream", "127.0.0.1:18081",
        "--vsock-uds", f"{vsock_uds}_5202",
        "--stats", proxy_stats_path,
    ])
    hm = HotmountServer(f"{vsock_uds}_5201")
    hm.start()
    time.sleep(0.3)

    try:
        # ---------------- 10A: BASELINE CI VMLINUX + ULTRA-BASE.SQSH ----------------
        print("==> [Etapa 10A] Booting CI vmlinux + ultra-base.sqsh (no eth0, virtio-vsock only)...")
        disk_a = os.path.join(RUN_DIR, "disk_10a.ext4")
        create_ext4(disk_a, 64)
        sock_a = os.path.join(RUN_DIR, "fc10a.sock")
        p_a, l_a, t0_a = start_ultra_vm(
            sock_a, vsock_uds,
            os.path.join(ART_DIR, "vmlinux"),
            "console=ttyS0 reboot=k panic=1 pci=off init=/sbin/init rootfstype=squashfs ro vm_profile=offline",
            disk_a,
            os.path.join(ART_DIR, "vm10a_ci.log"),
            mem_mib=512,
        )
        ping_a = wait_for_vsock_ping(vsock_uds)
        boot_ci_ms = round((time.monotonic() - t0_a) * 1000.0, 2)
        rss_a_mb = read_proc_rss_mb(p_a.pid)
        assert ping_a["net_ifaces"] == ["lo"], f"Expected only ['lo'], got {ping_a['net_ifaces']}"
        assert ping_a["shm_mb"] == 0, f"Expected offline shm_mb=0, got {ping_a['shm_mb']}"
        stop_vm(p_a, vsock_uds, l_a)
        print("    10A:", {"boot_ms": boot_ci_ms, "rss_mb": rss_a_mb, **ping_a})

        # ---------------- 10B: SLIM VMLINUX + QUIET + ULTRA-BASE + HOT-MOUNT ----------------
        print("==> [Etapa 10B] Booting custom vmlinux-slim + quiet loglevel=0 + on-demand Sculta (Rust 3D) & Chromium...")
        disk_b = os.path.join(RUN_DIR, "disk_10b.ext4")
        create_ext4(disk_b, 128)
        empty_b = os.path.join(RUN_DIR, "empty_b.img")
        empty_c = os.path.join(RUN_DIR, "empty_c.img")
        for ep in (empty_b, empty_c):
            with open(ep, "wb") as f:
                f.truncate(1024 * 1024 * 1024)

        sock_b = os.path.join(RUN_DIR, "fc10b.sock")
        hm.active_api_sock = sock_b
        p_b, l_b, t0_b = start_ultra_vm(
            sock_b, vsock_uds,
            os.path.join(ART_DIR, "vmlinux-slim"),
            "quiet loglevel=0 reboot=k panic=1 pci=off init=/sbin/init rootfstype=squashfs ro vm_profile=offline",
            disk_b,
            os.path.join(ART_DIR, "vm10b_slim.log"),
            app_blender_path=empty_b,
            app_chromium_path=empty_c,
            mem_mib=1024,
        )
        # Note: /drives/app_blender -> /dev/vdc slot reused for /drives/app_sculta when patching via HotmountServer
        ping_b = wait_for_vsock_ping(vsock_uds)
        boot_slim_ms = round((time.monotonic() - t0_b) * 1000.0, 2)
        rss_b_mb = read_proc_rss_mb(p_b.pid)
        assert ping_b["net_ifaces"] == ["lo"]
        assert ping_b["shm_mb"] == 0

        # Hot-mount Sculta (Rust static musl 3D engine) over vsock
        hm_sculta = vsock_cmd(vsock_uds, "HOTMOUNT sculta")
        assert hm_sculta["ok"], hm_sculta
        s_ver = vsock_cmd(vsock_uds, "SCULTA_VER")
        assert s_ver["rc"] == 0 and "forma" in s_ver.get("version", "").lower(), s_ver
        s_test = vsock_cmd(vsock_uds, "SCULTA_TEST")
        assert s_test["rc"] == 0 and s_test["glb_bytes"] > 0 and s_test["png_bytes"] > 0, s_test

        # Hot-mount Chromium over vsock (dynamically allocates 512MB /dev/shm!)
        hm_chr = vsock_cmd(vsock_uds, "HOTMOUNT chromium")
        assert hm_chr["ok"] and hm_chr["shm_mb"] >= 512, hm_chr
        chr_test = vsock_cmd(vsock_uds, "CHROMIUM_TEST http://api.authorized.local/app", timeout=45.0)
        assert chr_test["rc"] == 0 and "ULTRA_VSOCK_OK" in chr_test.get("dom_snippet", ""), chr_test

        # Vsock proxy secret swap + L2/L3 SSRF impossibility
        vs_ok = vsock_cmd(vsock_uds, "VSOCK_HTTP http://api.authorized.local/v1/secret DUMMY_API_TOKEN")
        vs_ssrf = vsock_cmd(vsock_uds, "VSOCK_HTTP http://169.254.169.254/latest/meta-data DUMMY_API_TOKEN")
        assert vs_ok["status"] == 200 and "REAL_KEY_ACCEPTED" in vs_ok["body"]
        assert "sk_live_REAL" not in vs_ok["body"]
        assert vs_ssrf["status"] == 403
        assert "UNEXPECTED" not in vs_ok["direct_ssrf_err"]

        stop_vm(p_b, vsock_uds, l_b)
        print("    10B:", {
            "boot_slim_ms": boot_slim_ms,
            "hm_sculta": hm_sculta,
            "s_ver": s_ver,
            "s_test": {"ms": s_test["ms"], "glb_bytes": s_test["glb_bytes"], "png_bytes": s_test["png_bytes"]},
            "hm_chr": hm_chr,
            "chr_test_ms": chr_test["ms"],
            "vs_ok": vs_ok,
            "vs_ssrf": vs_ssrf,
        })

        # ---------------- 10C: MANIFEST AUTO-PREMOUNT ON WAKE-UP ----------------
        print("==> [Etapa 10C] Manifest wake-up with vmlinux-slim (auto-premount sculta & chromium)...")
        sock_c = os.path.join(RUN_DIR, "fc10c.sock")
        p_c, l_c, t0_c = start_ultra_vm(
            sock_c, vsock_uds,
            os.path.join(ART_DIR, "vmlinux-slim"),
            "quiet loglevel=0 reboot=k panic=1 pci=off init=/sbin/init rootfstype=squashfs ro vm_profile=browser",
            disk_b,
            os.path.join(ART_DIR, "vm10c_wake.log"),
            app_blender_path=os.path.join(ART_DIR, "sculta.sqsh"),
            app_chromium_path=os.path.join(ART_DIR, "chromium.sqsh"),
            mem_mib=1024,
        )
        ping_c = wait_for_vsock_ping(vsock_uds)
        wake_ms = round((time.monotonic() - t0_c) * 1000.0, 2)
        assert sorted(ping_c["mounted_apps"]) == ["chromium", "sculta"], ping_c
        assert ping_c["shm_mb"] >= 512, ping_c
        s_ver_c = vsock_cmd(vsock_uds, "SCULTA_VER")
        assert s_ver_c["rc"] == 0, s_ver_c
        stop_vm(p_c, vsock_uds, l_c)

        proxy_stats = json.load(open(proxy_stats_path)) if os.path.exists(proxy_stats_path) else {}

        res10 = {
            "sizes": {
                "guest_init_kb": round(meta["guest_init_bytes"] / 1024.0, 2),
                "ultra_base_sqsh_kb": round(meta["ultra_base_sqsh_bytes"] / 1024.0, 2),
                "ultra_base_sqsh_mb": round(meta["ultra_base_sqsh_bytes"] / 1024.0 / 1024.0, 2),
                "sculta_raw_mb": round(meta["sculta_raw_bytes"] / 1024.0 / 1024.0, 2),
                "sculta_sqsh_mb": round(meta["sculta_sqsh_bytes"] / 1024.0 / 1024.0, 2),
                "blender_sqsh_mb": round(meta["blender_sqsh_bytes"] / 1024.0 / 1024.0, 2),
                "chromium_sqsh_mb": round(meta["chromium_sqsh_bytes"] / 1024.0 / 1024.0, 2),
                "vmlinux_ci_mb": round(meta["vmlinux_ci_bytes"] / 1024.0 / 1024.0, 2),
                "vmlinux_slim_mb": round(meta["vmlinux_slim_bytes"] / 1024.0 / 1024.0, 2),
            },
            "boot_ci_verbose": {"boot_ms": boot_ci_ms, "rss_mb": rss_a_mb, **ping_a},
            "boot_slim_quiet": {"boot_ms": boot_slim_ms, "rss_mb": rss_b_mb, **ping_b},
            "hotmount_vsock": {
                "sculta": {**hm_sculta, "host_patch_ms": hm.patch_times_ms.get("sculta"), "version_test": s_ver, "render_test": s_test},
                "chromium": {**hm_chr, "host_patch_ms": hm.patch_times_ms.get("chromium"), "headless_test": chr_test},
            },
            "vsock_proxy_ssrf": {
                "authorized": vs_ok,
                "ssrf_imds": vs_ssrf,
                "host_proxy_stats": proxy_stats,
            },
            "wake_manifest": {"wake_ms": wake_ms, "ping": ping_c, "sculta_ver": s_ver_c},
        }
        with open(os.path.join(ART_DIR, "etapa10_results.json"), "w") as f:
            json.dump(res10, f, indent=2)

        s = res10["sizes"]
        report_10 = f"""## Etapas 10, 11 e 12 — Arquitetura Ultra-Minimalista (Rust + SquashFS + virtio-vsock + Kernel Slim + Obscura + Sculta)

### Etapa 10 — Guest Ultra-Minimalista (PID 1 Rust, SquashFS LZ4, virtio-vsock, Kernel Slim, Sculta & Chromium On-Demand)

| Componente / Métrica | Antes (Debian ext4 + Python + CI Kernel + eth0 + Blender) | Agora (Rust musl + SquashFS + Slim Kernel + vsock + Sculta) |
| :--- | :--- | :--- |
| **PID 1 + Agente (`/sbin/init`)** | `/bin/sh` + `python3` + `iproute2` + `curl` | Binário Rust estático (`musl`): **`{s['guest_init_kb']} KB`** (`init_us={ping_b['init_us']} µs`) |
| **Rootfs Base Read-Only** | `1718–2500 MB` (`ext4`) | `ultra-base.sqsh` (`LZ4`): **`{s['ultra_base_sqsh_kb']} KB` (`{s['ultra_base_sqsh_mb']} MB`)** |
| **Engine 3D Sob Demanda (Sculta vs Blender)** | `blender-ultra.sqsh` (`{s['blender_sqsh_mb']} MB`, glibc embutido) | `sculta.sqsh` (`forma 0.4.6` static musl): **`{s['sculta_sqsh_mb']} MB`** (montado em `{round(hm_sculta['hotmount_us']/1000.0, 2)} ms`, modelagem+`.glb`+PNG 512px em **`{s_test['ms']} ms`**) |
| **Browser (Opção B Sob Demanda)** | Embutido no rootfs base | `chromium.sqsh` stripped (`zstd`): **`{s['chromium_sqsh_mb']} MB`** (montado em `{round(hm_chr['hotmount_us']/1000.0, 2)} ms`, `/dev/shm`: `0 MB` → `{hm_chr['shm_mb']} MB`) |
| **Kernel `vmlinux`** | CI padrão: **`{s['vmlinux_ci_mb']} MB`** | `vmlinux-slim` (sem ACPI/PCI/IPv6/Netfilter/USB/Som/Ftrace): **`{s['vmlinux_slim_mb']} MB`** |
| **Boot até 1º `PING` (`virtio-vsock`)** | CI verbose: `{boot_ci_ms} ms` (RSS `{rss_a_mb} MB`) | `vmlinux-slim` + `quiet loglevel=0`: **`{boot_slim_ms} ms`** (RSS `{rss_b_mb} MB`) |
| **Rede & `/dev/shm` por Perfil** | `eth0` TAP + `512m /dev/shm` fixo | `net_ifaces={ping_b['net_ifaces']}` (ZERO `eth0`), `offline`: `shm={ping_b['shm_mb']} MB`, `tmp={ping_b['tmp_mb']} MB` |
| **Chromium via TCP→vsock (sem `eth0`)** | Via `tap0` IP | `CHROMIUM_TEST` (`--headless=new --dump-dom`) via ponte `127.0.0.1:3128 → AF_VSOCK:5202`: **`ULTRA_VSOCK_OK`** em `{chr_test['ms']} ms` |
| **Proxy vsock + SSRF na Raiz** | Regras iptables/proxy TCP | Secret swap HTTP `{vs_ok['status']}` (`REAL_KEY_ACCEPTED`) • SSRF proxy `{vs_ssrf['status']}` • SSRF TCP direto: `{vs_ok['direct_ssrf_err']}` |
| **Wake-up com Manifesto + Slim Kernel** | `2240.87 ms` | **`{wake_ms} ms`** (`mounted_apps={ping_c['mounted_apps']}`, `shm={ping_c['shm_mb']} MB`, Sculta `--version` em `{s_ver_c['ms']} ms`) |
"""
        with open(os.path.join(ART_DIR, "report_10_11.md"), "w") as f:
            f.write(report_10)
        print("\n==> ETAPA 10 PASSED!")
    finally:
        hm.stop_evt.set()
        up_proc.terminate()
        px_proc.terminate()
        up_proc.wait(timeout=5)
        px_proc.wait(timeout=5)


if __name__ == "__main__":
    main()
