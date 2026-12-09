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
RUN_DIR = "/tmp/fc_e12"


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
    return json.loads(raw) if raw.strip() else {}


def run_cmd(cmd, check=True):
    return subprocess.run(cmd, check=check, capture_output=True, text=True)


def create_ext4(path, size_mb=64):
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
            raise RuntimeError("vsock EOF")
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


def wait_for_vsock_ping(vsock_uds, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            r = vsock_cmd(vsock_uds, "PING", timeout=1.5)
            if r.get("ok"):
                return r
        except Exception:
            time.sleep(0.002)
    raise RuntimeError(f"Timed out waiting for PING on {vsock_uds}")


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
                        "obscura": os.path.join(ART_DIR, "obscura.sqsh"),
                        "chromium": os.path.join(ART_DIR, "chromium.sqsh"),
                        "sculta": os.path.join(ART_DIR, "sculta.sqsh"),
                        "blender": os.path.join(ART_DIR, "blender-ultra.sqsh"),
                    }
                    fc_api(self.active_api_sock, "PATCH", f"/drives/app_{app}", {
                        "drive_id": f"app_{app}",
                        "path_on_host": img_map[app],
                    })
                    conn.sendall(b"OK\n")
                except Exception as e:
                    conn.sendall(f"ERR {e}\n".encode("utf-8"))
                finally:
                    conn.close()
            srv.close()

        threading.Thread(target=loop, daemon=True).start()


def start_vm12(api_sock, vsock_uds, user_disk, app_name, empty_app_path, log_path, mem_mib=1024):
    for p in (api_sock, vsock_uds):
        if os.path.exists(p):
            os.unlink(p)
    log_f = open(log_path, "w")
    proc = subprocess.Popen([os.path.join(ART_DIR, "firecracker"), "--api-sock", api_sock], stdout=log_f, stderr=subprocess.STDOUT)
    for _ in range(100):
        if os.path.exists(api_sock):
            break
        time.sleep(0.01)

    fc_api(api_sock, "PUT", "/machine-config", {"vcpu_count": 2, "mem_size_mib": mem_mib, "smt": False})
    fc_api(api_sock, "PUT", "/boot-source", {
        "kernel_image_path": os.path.join(ART_DIR, "vmlinux-slim"),
        "boot_args": "quiet loglevel=0 reboot=k panic=1 pci=off init=/sbin/init rootfstype=squashfs ro vm_profile=offline",
    })
    fc_api(api_sock, "PUT", "/drives/rootfs", {
        "drive_id": "rootfs",
        "path_on_host": os.path.join(ART_DIR, "ultra-base.sqsh"),
        "is_root_device": True,
        "is_read_only": True,
    })
    if user_disk:
        fc_api(api_sock, "PUT", "/drives/user", {
            "drive_id": "user",
            "path_on_host": user_disk,
            "is_root_device": False,
            "is_read_only": False,
        })
    if app_name and empty_app_path:
        fc_api(api_sock, "PUT", f"/drives/app_{app_name}", {
            "drive_id": f"app_{app_name}",
            "path_on_host": empty_app_path,
            "is_root_device": False,
            "is_read_only": True,
        })
    fc_api(api_sock, "PUT", "/vsock", {"guest_cid": 3, "uds_path": vsock_uds})
    fc_api(api_sock, "PUT", "/actions", {"action_type": "InstanceStart"})
    return proc, log_f


def main():
    shutil.rmtree(RUN_DIR, ignore_errors=True)
    os.makedirs(RUN_DIR, exist_ok=True)
    meta = json.load(open(os.path.join(ART_DIR, "ultra_meta.json")))
    host_orch = os.path.join(ART_DIR, "host-orch")

    vsock_uds = os.path.join(RUN_DIR, "v.sock")
    up_proc = subprocess.Popen([host_orch, "upstream", "--listen", "127.0.0.1:18081"])
    px_proc = subprocess.Popen([
        host_orch, "proxy",
        "--listen", "127.0.0.1:13135",
        "--upstream", "127.0.0.1:18081",
        "--vsock-uds", f"{vsock_uds}_5202",
        "--pool",
    ])
    hm = HotmountServer(f"{vsock_uds}_5201")
    hm.start()
    time.sleep(0.3)

    netns_created = False
    try:
        # ---------------- 12A: OBSCURA (RUST + V8) vs CHROMIUM HEADLESS ----------------
        print("==> [Etapa 12A] Comparing Obscura (Rust + V8, 0MB /dev/shm) vs Chromium (512MB /dev/shm)...")
        empty_app = os.path.join(RUN_DIR, "empty_app.img")
        with open(empty_app, "wb") as f:
            f.truncate(1024 * 1024 * 1024)

        disk_ob = os.path.join(RUN_DIR, "disk_ob.ext4")
        create_ext4(disk_ob, 64)
        sock_ob = os.path.join(RUN_DIR, "fc12_ob.sock")
        hm.active_api_sock = sock_ob
        p_ob, l_ob = start_vm12(sock_ob, vsock_uds, disk_ob, "obscura", empty_app, os.path.join(ART_DIR, "vm12_obscura.log"))
        wait_for_vsock_ping(vsock_uds)

        hm_ob = vsock_cmd(vsock_uds, "HOTMOUNT obscura")
        assert hm_ob["ok"] and hm_ob["shm_mb"] == 0, hm_ob
        ob_test = vsock_cmd(vsock_uds, "OBSCURA_TEST http://api.authorized.local/js_app", timeout=30.0)
        ob_host_rss = read_proc_rss_mb(p_ob.pid)
        assert ob_test["rc"] == 0 and "V8_RENDERED_OK_42" in ob_test.get("dom_snippet", ""), ob_test
        stop_vm(p_ob, vsock_uds, l_ob)

        # Chromium on same /js_app
        disk_ch = os.path.join(RUN_DIR, "disk_ch.ext4")
        create_ext4(disk_ch, 64)
        sock_ch = os.path.join(RUN_DIR, "fc12_ch.sock")
        hm.active_api_sock = sock_ch
        p_ch, l_ch = start_vm12(sock_ch, vsock_uds, disk_ch, "chromium", empty_app, os.path.join(ART_DIR, "vm12_chromium.log"))
        wait_for_vsock_ping(vsock_uds)

        hm_ch = vsock_cmd(vsock_uds, "HOTMOUNT chromium")
        assert hm_ch["ok"] and hm_ch["shm_mb"] >= 512, hm_ch
        ch_test = vsock_cmd(vsock_uds, "CHROMIUM_TEST http://api.authorized.local/js_app", timeout=45.0)
        ch_host_rss = read_proc_rss_mb(p_ch.pid)
        assert ch_test["rc"] == 0 and "V8_RENDERED_OK_42" in ch_test.get("dom_snippet", ""), ch_test
        stop_vm(p_ch, vsock_uds, l_ch)

        # Sculta (Rust static musl 3D engine) vs Blender 3.6.5
        print("==> [Etapa 12A-3D] Comparing Sculta v0.4.6 (Rust musl) vs Blender 3.6.5...")
        disk_sc = os.path.join(RUN_DIR, "disk_sc.ext4")
        create_ext4(disk_sc, 64)
        sock_sc = os.path.join(RUN_DIR, "fc12_sc.sock")
        hm.active_api_sock = sock_sc
        p_sc, l_sc = start_vm12(sock_sc, vsock_uds, disk_sc, "sculta", empty_app, os.path.join(ART_DIR, "vm12_sculta.log"))
        wait_for_vsock_ping(vsock_uds)
        hm_sc = vsock_cmd(vsock_uds, "HOTMOUNT sculta")
        assert hm_sc["ok"], hm_sc
        sc_test = vsock_cmd(vsock_uds, "SCULTA_TEST", timeout=15.0)
        sc_host_rss = read_proc_rss_mb(p_sc.pid)
        assert sc_test["rc"] == 0 and sc_test["glb_bytes"] > 0 and sc_test["png_bytes"] > 0, sc_test
        stop_vm(p_sc, vsock_uds, l_sc)

        disk_bl = os.path.join(RUN_DIR, "disk_bl.ext4")
        create_ext4(disk_bl, 64)
        sock_bl = os.path.join(RUN_DIR, "fc12_bl.sock")
        hm.active_api_sock = sock_bl
        p_bl, l_bl = start_vm12(sock_bl, vsock_uds, disk_bl, "blender", empty_app, os.path.join(ART_DIR, "vm12_blender.log"))
        wait_for_vsock_ping(vsock_uds)
        hm_bl = vsock_cmd(vsock_uds, "HOTMOUNT blender")
        assert hm_bl["ok"], hm_bl
        bl_ver = vsock_cmd(vsock_uds, "BLENDER_VER", timeout=15.0)
        bl_host_rss = read_proc_rss_mb(p_bl.pid)
        assert bl_ver["rc"] == 0 and "3.6.5" in bl_ver.get("version", ""), bl_ver
        stop_vm(p_bl, vsock_uds, l_bl)

        step12a = {
            "obscura": {
                "sqsh_mb": round(meta["obscura_sqsh_bytes"] / 1024.0 / 1024.0, 2),
                "hotmount_ms": round(hm_ob["hotmount_us"] / 1000.0, 2),
                "shm_mb": ob_test["shm_mb"],
                "render_ms": ob_test["ms"],
                "guest_peak_rss_mb": ob_test["peak_rss_mb"],
                "host_vm_rss_mb": ob_host_rss,
                "js_verified": "V8_RENDERED_OK_42" in ob_test["dom_snippet"],
            },
            "chromium": {
                "sqsh_mb": round(meta["chromium_sqsh_bytes"] / 1024.0 / 1024.0, 2),
                "hotmount_ms": round(hm_ch["hotmount_us"] / 1000.0, 2),
                "shm_mb": ch_test["shm_mb"],
                "render_ms": ch_test["ms"],
                "guest_peak_rss_mb": ch_test["peak_rss_mb"],
                "host_vm_rss_mb": ch_host_rss,
                "js_verified": "V8_RENDERED_OK_42" in ch_test["dom_snippet"],
            },
            "sculta": {
                "raw_mb": round(meta["sculta_raw_bytes"] / 1024.0 / 1024.0, 2),
                "sqsh_mb": round(meta["sculta_sqsh_bytes"] / 1024.0 / 1024.0, 2),
                "hotmount_ms": round(hm_sc["hotmount_us"] / 1000.0, 2),
                "eval_glb_png_ms": sc_test["ms"],
                "glb_bytes": sc_test["glb_bytes"],
                "png_bytes": sc_test["png_bytes"],
                "guest_peak_rss_mb": sc_test["peak_rss_mb"],
                "host_vm_rss_mb": sc_host_rss,
            },
            "blender": {
                "sqsh_mb": round(meta["blender_sqsh_bytes"] / 1024.0 / 1024.0, 2),
                "hotmount_ms": round(hm_bl["hotmount_us"] / 1000.0, 2),
                "version_only_ms": bl_ver["ms"],
                "host_vm_rss_mb": bl_host_rss,
            },
        }
        print("    12A:", step12a)

        # ---------------- 12B: SPECULATIVE WAKE-UP DURING LLM STREAMING (150ms) ----------------
        print("==> [Etapa 12B] Benchmarking Reactive vs Speculative Wake-up during 150ms LLM tool-call stream...")
        snap_api = os.path.join(RUN_DIR, "snap12.sock")
        snap_vs = os.path.join(RUN_DIR, "snap12_v.sock")
        p_s, l_s = start_vm12(snap_api, snap_vs, None, None, None, os.path.join(ART_DIR, "vm12_snap.log"), mem_mib=256)
        wait_for_vsock_ping(snap_vs)
        fc_api(snap_api, "PATCH", "/vm", {"state": "Paused"})
        snap_path = os.path.join(RUN_DIR, "vm12.snap")
        mem_path = os.path.join(RUN_DIR, "vm12.mem")
        fc_api(snap_api, "PUT", "/snapshot/create", {
            "snapshot_type": "Full",
            "snapshot_path": snap_path,
            "mem_file_path": mem_path,
        })
        p_s.terminate(); p_s.wait(timeout=5); l_s.close()

        def restore_vm_to_ready(tag):
            a_s = os.path.join(RUN_DIR, f"spec_{tag}.sock")
            v_s = os.path.join(RUN_DIR, f"spec_{tag}_v.sock")
            for x in (a_s, v_s):
                if os.path.exists(x):
                    os.unlink(x)
            lf = open(os.path.join(ART_DIR, f"vm12_spec_{tag}.log"), "w")
            fp = subprocess.Popen([os.path.join(ART_DIR, "firecracker"), "--api-sock", a_s], stdout=lf, stderr=subprocess.STDOUT)
            for _ in range(100):
                if os.path.exists(a_s):
                    break
                time.sleep(0.005)
            fc_api(a_s, "PUT", "/snapshot/load", {
                "snapshot_path": snap_path,
                "mem_backend": {"backend_type": "File", "backend_path": mem_path},
                "vsock_override": {"uds_path": v_s},
                "resume_vm": True,
            })
            wait_for_vsock_ping(v_s)
            return fp, lf, v_s

        # 1. Reactive: 150ms LLM streaming -> THEN wake VM
        time.sleep(0.150)
        t_re0 = time.monotonic()
        fp_r, lf_r, _ = restore_vm_to_ready("reactive")
        reactive_post_llm_ms = round((time.monotonic() - t_re0) * 1000.0, 2)
        fp_r.terminate(); fp_r.wait(timeout=5); lf_r.close()

        # 2. Speculative: wake VM concurrently at token 0 while LLM streams 150ms
        holder = {}
        ready_evt = threading.Event()

        def spec_worker():
            holder["res"] = restore_vm_to_ready("speculative")
            ready_evt.set()

        th = threading.Thread(target=spec_worker, daemon=True)
        th.start()
        time.sleep(0.150)  # LLM finishes generating tool call arguments
        t_sp0 = time.monotonic()
        ready_evt.wait(timeout=10.0)
        fp_sp, lf_sp, vs_sp = holder["res"]
        ping_sp = vsock_cmd(vs_sp, "PING")
        assert ping_sp.get("ok")
        spec_post_llm_ms = round((time.monotonic() - t_sp0) * 1000.0, 2)
        fp_sp.terminate(); fp_sp.wait(timeout=5); lf_sp.close()

        step12b = {
            "llm_stream_ms": 150.0,
            "reactive_post_llm_ms": reactive_post_llm_ms,
            "speculative_post_llm_ms": spec_post_llm_ms,
            "latency_hidden_pct": round((1.0 - (spec_post_llm_ms / max(0.01, reactive_post_llm_ms))) * 100.0, 2),
        }
        print("    12B:", step12b)

        # ---------------- 12C: RUST PROXY POOLING + DNS CACHE OVER 10ms RTT ----------------
        print("==> [Etapa 12C] Benchmarking Rust Proxy No-Pool vs Pool+DNS Cache over 10ms RTT link...")
        run_cmd(["ip", "netns", "del", "ns_up12"], check=False)
        run_cmd(["ip", "link", "del", "vpx0"], check=False)
        run_cmd(["ip", "netns", "add", "ns_up12"])
        netns_created = True
        run_cmd(["ip", "link", "add", "vpx0", "type", "veth", "peer", "name", "vpx1"])
        run_cmd(["ip", "link", "set", "vpx1", "netns", "ns_up12"])
        run_cmd(["ip", "addr", "add", "10.99.0.1/24", "dev", "vpx0"])
        run_cmd(["ip", "link", "set", "vpx0", "up"])
        run_cmd(["ip", "netns", "exec", "ns_up12", "ip", "addr", "add", "10.99.0.2/24", "dev", "vpx1"])
        run_cmd(["ip", "netns", "exec", "ns_up12", "ip", "link", "set", "vpx1", "up"])
        run_cmd(["ip", "netns", "exec", "ns_up12", "ip", "link", "set", "lo", "up"])

        run_cmd(["modprobe", "sch_netem"], check=False)
        r_ne1 = run_cmd(["tc", "qdisc", "add", "dev", "vpx0", "root", "netem", "delay", "5ms"], check=False)
        r_ne2 = run_cmd(["ip", "netns", "exec", "ns_up12", "tc", "qdisc", "add", "dev", "vpx1", "root", "netem", "delay", "5ms"], check=False)
        netem_active = (r_ne1.returncode == 0 and r_ne2.returncode == 0)

        up_ns = subprocess.Popen(["ip", "netns", "exec", "ns_up12", host_orch, "upstream", "--listen", "10.99.0.2:18082"])
        time.sleep(0.2)

        nopool_stats_p = os.path.join(RUN_DIR, "nopool_stats.json")
        pool_stats_p = os.path.join(RUN_DIR, "pool_stats.json")

        px_np = subprocess.Popen([
            host_orch, "proxy", "--listen", "127.0.0.1:13136",
            "--upstream", "10.99.0.2:18082", "--stats", nopool_stats_p,
        ])
        px_pl = subprocess.Popen([
            host_orch, "proxy", "--listen", "127.0.0.1:13137",
            "--upstream", "10.99.0.2:18082", "--stats", pool_stats_p, "--pool",
        ])
        time.sleep(0.3)

        b_nopool = json.loads(run_cmd([host_orch, "bench-proxy", "--target", "127.0.0.1:13136", "--concurrency", "40", "--requests", "400"]).stdout)
        b_pool = json.loads(run_cmd([host_orch, "bench-proxy", "--target", "127.0.0.1:13137", "--concurrency", "40", "--requests", "400"]).stdout)
        time.sleep(0.3)
        st_np = json.load(open(nopool_stats_p))
        st_pl = json.load(open(pool_stats_p))

        px_np.terminate(); px_np.wait(timeout=3)
        px_pl.terminate(); px_pl.wait(timeout=3)
        up_ns.terminate(); up_ns.wait(timeout=3)

        step12c = {
            "netem_10ms_rtt_active": netem_active,
            "no_pool": {**b_nopool, "stats": st_np},
            "with_pool_dns_cache": {**b_pool, "stats": st_pl},
            "rps_speedup_x": round(b_pool["rps"] / max(0.01, b_nopool["rps"]), 2),
            "p50_reduction_x": round(b_nopool["p50_ms"] / max(0.001, b_pool["p50_ms"]), 2),
        }
        print("    12C:", step12c)

        # ---------------- 12D: RUST DOM/HTML COMPACTION FOR LLM ----------------
        print("==> [Etapa 12D] Benchmarking Rust DOM/HTML Compactor (200 KB SaaS page & Obscura DOM)...")
        saas_html = os.path.join(RUN_DIR, "enterprise_saas.html")
        saas_compact = os.path.join(RUN_DIR, "enterprise_saas_compact.html")
        filler_cards = "".join(
            f'<div class="flex items-center justify-between p-4 m-2 bg-slate-900 rounded-xl shadow-lg border border-slate-700" data-telemetry="card_{i}" data-ab-bucket="exp_v3" style="margin:8px;padding:16px;background:#0f172a">'
            f'<svg viewBox="0 0 24 24" class="w-6 h-6 text-emerald-400"><path d="M12 2L2 7l10 5 10-5-10-5zm0 7l10 5-10 5-10-5z"/></svg>'
            f'<span class="font-semibold text-sm text-white">Plan Item {i}</span>'
            f'<a href="/plan/{i}" class="btn-link text-xs underline" data-track="true">Select {i}</a>'
            f'</div>\n'
            for i in range(450)
        )
        blob_js = "window.__HYDRATION__ = '" + ("ABCDEF0123456789" * 2000) + "';"
        blob_css = ".x{display:flex}" * 1200
        with open(saas_html, "w") as f:
            f.write(
                f"<!doctype html><html><head><title>SaaS Dashboard</title><style>{blob_css}</style></head>"
                f"<body><!-- telemetry header -->"
                f"<div class='app-shell' data-v='1'><form id='checkout-form'>"
                f"<input type='email' name='email' placeholder='user@company.com'/>"
                f"<button id='btn-submit' type='submit' class='bg-blue-600 px-4 py-2'>Confirmar Compra</button>"
                f"</form>{filler_cards}</div>"
                f"<script>{blob_js}</script></body></html>"
            )
        cd_saas = json.loads(run_cmd([host_orch, "compact-dom", "--in", saas_html, "--out", saas_compact]).stdout)
        assert cd_saas["interactive_preserved"], cd_saas

        ob_html = os.path.join(RUN_DIR, "obscura_js_app.html")
        ob_compact = os.path.join(RUN_DIR, "obscura_js_app_compact.html")
        with open(ob_html, "w") as f:
            f.write(ob_test["dom_snippet"])
        cd_ob = json.loads(run_cmd([host_orch, "compact-dom", "--in", ob_html, "--out", ob_compact]).stdout)

        step12d = {"enterprise_saas_200kb": cd_saas, "obscura_js_app": cd_ob}
        print("    12D:", step12d)

        res12 = {
            "step12a_obscura_vs_chromium": step12a,
            "step12b_speculative_wakeup": step12b,
            "step12c_proxy_pool_dns": step12c,
            "step12d_dom_compaction": step12d,
        }
        with open(os.path.join(ART_DIR, "etapa12_results.json"), "w") as f:
            json.dump(res12, f, indent=2)

        report_12 = f"""
### Etapa 12 — Browsers & Engines Rust (Obscura + Sculta) & Otimizações para Agentes LLM

| Subetapa | Comparação | Resultado Real Medido |
| :--- | :--- | :--- |
| **12A Browser Rust (Obscura) vs Chromium** | SquashFS • `/dev/shm` • Hot-Mount • Render JS (`/js_app`) • RSS | **Obscura `v0.2.8`:** `{step12a['obscura']['sqsh_mb']} MB`, `shm={step12a['obscura']['shm_mb']} MB`, hot-mount `{step12a['obscura']['hotmount_ms']} ms`, render V8 `{step12a['obscura']['render_ms']} ms`, guest RSS `{step12a['obscura']['guest_peak_rss_mb']} MB` (`host={ob_host_rss} MB`) • **Chromium:** `{step12a['chromium']['sqsh_mb']} MB`, `shm={step12a['chromium']['shm_mb']} MB`, hot-mount `{step12a['chromium']['hotmount_ms']} ms`, render `{step12a['chromium']['render_ms']} ms`, guest RSS `{step12a['chromium']['guest_peak_rss_mb']} MB` (`host={ch_host_rss} MB`) |
| **12A-3D Engine 3D Rust (Sculta) vs Blender** | SquashFS • Hot-Mount • Modelagem+`.glb`+PNG 512px | **Sculta `forma 0.4.6` (static musl):** `{step12a['sculta']['sqsh_mb']} MB` (`{step12a['sculta']['raw_mb']} MB` raw), hot-mount `{step12a['sculta']['hotmount_ms']} ms`, cena+`.glb` (`{step12a['sculta']['glb_bytes']} B`)+PNG 512px (`{step12a['sculta']['png_bytes']} B`) em **`{step12a['sculta']['eval_glb_png_ms']} ms`** (`host={sc_host_rss} MB`) • **Blender `3.6.5`:** `{step12a['blender']['sqsh_mb']} MB`, hot-mount `{step12a['blender']['hotmount_ms']} ms`, só `--version` em `{step12a['blender']['version_only_ms']} ms` (`host={bl_host_rss} MB`) |
| **12B Speculative Wake-up** | Streaming LLM `150 ms` (Reativo vs Especulativo) | Reativo pós-LLM: `{reactive_post_llm_ms} ms` • **Especulativo pós-LLM:** **`{spec_post_llm_ms} ms`** (**`{step12b['latency_hidden_pct']}%`** da espera escondida) |
| **12C Proxy Rust Pooling + Cache DNS** | 400 reqs (`40` conc, `netem 10ms RTT={netem_active}`) | Sem pool: `{b_nopool['rps']} req/s`, `P50={b_nopool['p50_ms']} ms`, `P99={b_nopool['p99_ms']} ms` • **Com pool + DNS cache:** **`{b_pool['rps']} req/s`**, **`P50={b_pool['p50_ms']} ms`**, **`P99={b_pool['p99_ms']} ms`** (**{step12c['rps_speedup_x']}x** throughput, `pool_hits={st_pl['pool_hits']}`, `dns_hits={st_pl['dns_cache_hits']}`) |
| **12D Compactação de DOM/HTML (`compact-dom`)** | SaaS HTML (~`{round(cd_saas['raw_bytes']/1024, 1)} KB`) • Obscura `/js_app` | SaaS: `{cd_saas['raw_bytes']} B` (`~{cd_saas['raw_tokens_est']}` tok) → **`{cd_saas['compact_bytes']} B`** (`~{cd_saas['compact_tokens_est']}` tok, **`-{cd_saas['tokens_saved_pct']}%` tokens**) em `{cd_saas['elapsed_us']} µs` (`interactive={cd_saas['interactive_preserved']}`) • Obscura: `{cd_ob['raw_bytes']} B` → `{cd_ob['compact_bytes']} B` (`-{cd_ob['tokens_saved_pct']}%`) |
"""
        with open(os.path.join(ART_DIR, "report_10_11.md"), "a") as f:
            f.write(report_12)
        print("\n==> ETAPA 12 PASSED!")

    finally:
        hm.stop_evt.set()
        up_proc.terminate(); up_proc.wait(timeout=3)
        px_proc.terminate(); px_proc.wait(timeout=3)
        if netns_created:
            run_cmd(["ip", "netns", "del", "ns_up12"], check=False)
            run_cmd(["ip", "link", "del", "vpx0"], check=False)


if __name__ == "__main__":
    main()
