#!/usr/bin/env python3
import http.client
import http.server
import json
import math
import os
import shutil
import socket
import subprocess
import threading
import time
import urllib.parse

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
ART_DIR = os.path.join(ROOT_DIR, "artifacts")
RUN_DIR = "/tmp/fc_e11"
REAL_SECRET_KEY = "sk_live_REAL_9f8a7b6c5d4e"
DUMMY_TOKEN = "DUMMY_API_TOKEN"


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


def percentile(vals, p):
    if not vals:
        return 0.0
    s = sorted(vals)
    k = (len(s) - 1) * (p / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return round(s[int(k)], 3)
    return round(s[f] + (s[c] - s[f]) * (k - f), 3)


def read_proc_rss_mb(pid):
    try:
        with open(f"/proc/{pid}/status", "r") as f:
            for ln in f:
                if ln.startswith("VmRSS:"):
                    return round(int(ln.split()[1]) / 1024.0, 2)
    except Exception:
        pass
    return 0.0


def read_proc_ticks(pid):
    with open(f"/proc/{pid}/stat", "r") as f:
        s = f.read()
    rp = s.rfind(")")
    parts = s[rp + 2:].split()
    return int(parts[11]) + int(parts[12])


def vsock_cmd(vsock_uds, cmd_line, timeout=15.0):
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
    last_err = None
    while time.monotonic() < deadline:
        try:
            r = vsock_cmd(vsock_uds, "PING", timeout=1.5)
            if r.get("ok"):
                return r
        except Exception as e:
            last_err = e
            time.sleep(0.002)
    raise RuntimeError(f"Timed out waiting for vsock PING on {vsock_uds}: {last_err}")


def spawn_py_proxy_process(listen_port, upstream_port):
    code = f"""
import http.client, http.server, json, urllib.parse
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        p = urllib.parse.urlparse(self.path)
        h = (p.hostname or "").lower()
        if h != "api.authorized.local":
            self.send_response(403); self.end_headers(); return
        auth = self.headers.get("Authorization", "").replace("{DUMMY_TOKEN}", "{REAL_SECRET_KEY}")
        c = http.client.HTTPConnection("127.0.0.1", {upstream_port}, timeout=5)
        c.request("GET", p.path or "/", headers={{"Authorization": auth}})
        r = c.getresponse(); body = r.read(); c.close()
        self.send_response(r.status); self.send_header("Content-Length", str(len(body))); self.end_headers()
        self.wfile.write(body)
http.server.ThreadingHTTPServer(("127.0.0.1", {listen_port}), H).serve_forever()
"""
    return subprocess.Popen(["python3", "-c", code])


def start_template_vm(api_sock, vsock_uds, mem_mib=256, with_balloon=False, log_path=None):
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
    fc_api(api_sock, "PUT", "/vsock", {"guest_cid": 3, "uds_path": vsock_uds})
    if with_balloon:
        fc_api(api_sock, "PUT", "/balloon", {
            "amount_mib": 0,
            "deflate_on_oom": True,
            "stats_polling_interval_s": 1,
        })
    fc_api(api_sock, "PUT", "/actions", {"action_type": "InstanceStart"})
    return proc, log_f


def main():
    shutil.rmtree(RUN_DIR, ignore_errors=True)
    os.makedirs(RUN_DIR, exist_ok=True)
    run_cmd(["chmod", "666", "/dev/userfaultfd"], check=False)

    host_orch = os.path.join(ART_DIR, "host-orch")
    up_proc = subprocess.Popen([host_orch, "upstream", "--listen", "127.0.0.1:18081"])
    time.sleep(0.2)

    results = {}
    pool_procs = []
    pool_logs = []

    try:
        # ---------------- 11A: PYTHON vs RUST TOKIO EGRESS PROXY ----------------
        print("==> [Etapa 11A] Benchmarking Python ThreadingHTTPServer proxy vs Rust tokio proxy (100 conc, 2000 reqs)...")
        py_px = spawn_py_proxy_process(13129, 18081)
        rs_px = subprocess.Popen([host_orch, "proxy", "--listen", "127.0.0.1:13130", "--upstream", "127.0.0.1:18081"])
        time.sleep(0.4)

        py_t0 = read_proc_ticks(py_px.pid)
        py_bench = json.loads(run_cmd([host_orch, "bench-proxy", "--target", "127.0.0.1:13129", "--concurrency", "100", "--requests", "2000"]).stdout)
        py_cpu_ticks = read_proc_ticks(py_px.pid) - py_t0
        py_rss_mb = read_proc_rss_mb(py_px.pid)

        rs_t0 = read_proc_ticks(rs_px.pid)
        rs_bench = json.loads(run_cmd([host_orch, "bench-proxy", "--target", "127.0.0.1:13130", "--concurrency", "100", "--requests", "2000"]).stdout)
        rs_cpu_ticks = read_proc_ticks(rs_px.pid) - rs_t0
        rs_rss_mb = read_proc_rss_mb(rs_px.pid)

        py_px.terminate(); py_px.wait(timeout=5)
        rs_px.terminate(); rs_px.wait(timeout=5)

        results["step11a_proxy_bench"] = {
            "python": {**py_bench, "cpu_ticks": py_cpu_ticks, "rss_mb": py_rss_mb},
            "rust_tokio": {**rs_bench, "cpu_ticks": rs_cpu_ticks, "rss_mb": rs_rss_mb},
            "rps_speedup_x": round(rs_bench["rps"] / max(0.01, py_bench["rps"]), 2),
            "p99_improvement_x": round(py_bench["p99_ms"] / max(0.001, rs_bench["p99_ms"]), 2),
        }
        print("    11A:", results["step11a_proxy_bench"])

        # ---------------- 11B.1: FASTCDC + BLAKE3 DELTA SYNC vs TAR --ZSTD ----------------
        print("==> [Etapa 11B.1] Benchmarking fastcdc+blake3 delta sync vs full tar --zstd (32 MB workspace, 5% diff)...")
        ws_dir = os.path.join(RUN_DIR, "ws_files")
        os.makedirs(ws_dir, exist_ok=True)
        # Write 32 MB deterministic mix of data (some compressible, some high-entropy)
        with open(os.path.join(ws_dir, "profile_cache.bin"), "wb") as f:
            f.write(os.urandom(20 * 1024 * 1024))
        with open(os.path.join(ws_dir, "scene_data.bin"), "wb") as f:
            f.write((b"BLENDER_MESH_BLOCK_0123456789ABCDEF" * 1024) * 320)  # ~11 MB
        with open(os.path.join(ws_dir, "cookies.sqlite"), "wb") as f:
            f.write(b"SQLite_session_cookie_ok_123_" * 32000)

        ws_img = os.path.join(RUN_DIR, "user_ws.ext4")
        with open(ws_img, "wb") as f:
            f.truncate(40 * 1024 * 1024)
        run_cmd(["mkfs.ext4", "-d", ws_dir, "-F", ws_img])

        store_dir = os.path.join(RUN_DIR, "chunk_store")
        m1_path = os.path.join(RUN_DIR, "m1.json")
        m2_path = os.path.join(RUN_DIR, "m2.json")

        sync_v1 = json.loads(run_cmd([host_orch, "delta-sync", "--src", ws_img, "--store", store_dir, "--manifest", m1_path]).stdout)

        # Modify ~5% (~1.6 MB) in v2
        with open(os.path.join(ws_dir, "cookies.sqlite"), "wb") as f:
            f.write(b"UPDATED_COOKIE_v2_" * 90000)
        run_cmd(["mkfs.ext4", "-d", ws_dir, "-F", ws_img])

        t_z0 = time.monotonic()
        zst_v2 = os.path.join(RUN_DIR, "full_v2.tar.zst")
        run_cmd(["tar", "--zstd", "-cf", zst_v2, "-C", ws_dir, "."])
        zstd_ms = round((time.monotonic() - t_z0) * 1000.0, 2)
        zstd_bytes = os.path.getsize(zst_v2)

        sync_v2 = json.loads(run_cmd([host_orch, "delta-sync", "--src", ws_img, "--store", store_dir, "--manifest", m2_path]).stdout)
        restored_img = os.path.join(RUN_DIR, "restored.ext4")
        restore_v2 = json.loads(run_cmd([host_orch, "delta-restore", "--manifest", m2_path, "--store", store_dir, "--dst", restored_img]).stdout)
        assert restore_v2["blake3_match"], "Delta restore blake3 mismatch!"

        results["step11b1_delta_sync"] = {
            "v1_initial": sync_v1,
            "v2_tar_zstd_full": {"bytes": zstd_bytes, "ms": zstd_ms},
            "v2_fastcdc_delta": sync_v2,
            "v2_delta_restore": restore_v2,
            "network_bytes_saved_vs_zstd_pct": round((1.0 - (sync_v2["transferred_bytes"] / max(1, zstd_bytes))) * 100.0, 2),
        }
        print("    11B.1:", results["step11b1_delta_sync"])

        # ---------------- 11B.2: SNAPSHOT + RUST UFFD LAZY RESUME ----------------
        print("==> [Etapa 11B.2] Creating 256 MiB snapshot & comparing File vs Rust UFFD vs UFFD+Prefetch resume...")
        src_api = os.path.join(RUN_DIR, "snap_src.sock")
        src_vs = os.path.join(RUN_DIR, "snap_src_v.sock")
        p_src, l_src = start_template_vm(src_api, src_vs, mem_mib=256, log_path=os.path.join(ART_DIR, "vm11_snap_src.log"))
        wait_for_vsock_ping(src_vs)
        fc_api(src_api, "PATCH", "/vm", {"state": "Paused"})
        snap_file = os.path.join(RUN_DIR, "vm.snap")
        mem_file = os.path.join(RUN_DIR, "vm.mem")
        fc_api(src_api, "PUT", "/snapshot/create", {
            "snapshot_type": "Full",
            "snapshot_path": snap_file,
            "mem_file_path": mem_file,
        })
        p_src.terminate(); p_src.wait(timeout=5); l_src.close()

        # Helper to resume snapshot
        def bench_resume(tag, mem_backend_obj, uffd_cmd=None, stats_file=None):
            api_s = os.path.join(RUN_DIR, f"rest_{tag}.sock")
            vs_s = os.path.join(RUN_DIR, f"rest_{tag}_v.sock")
            for p in (api_s, vs_s):
                if os.path.exists(p):
                    os.unlink(p)
            uh_proc = None
            if uffd_cmd is not None:
                uh_proc = subprocess.Popen(uffd_cmd)
                time.sleep(0.1)

            log_f = open(os.path.join(ART_DIR, f"vm11_rest_{tag}.log"), "w")
            fc_p = subprocess.Popen([os.path.join(ART_DIR, "firecracker"), "--api-sock", api_s], stdout=log_f, stderr=subprocess.STDOUT)
            for _ in range(100):
                if os.path.exists(api_s):
                    break
                time.sleep(0.01)

            tr0 = time.monotonic()
            fc_api(api_s, "PUT", "/snapshot/load", {
                "snapshot_path": snap_file,
                "mem_backend": mem_backend_obj,
                "vsock_override": {"uds_path": vs_s},
                "resume_vm": True,
            })
            ping = wait_for_vsock_ping(vs_s, timeout=15.0)
            resume_ms = round((time.monotonic() - tr0) * 1000.0, 2)
            rss_mb = read_proc_rss_mb(fc_p.pid)

            fc_p.terminate(); fc_p.wait(timeout=5); log_f.close()
            st = {}
            if uh_proc is not None:
                uh_proc.terminate(); uh_proc.wait(timeout=5)
                if stats_file and os.path.exists(stats_file):
                    st = json.load(open(stats_file))
            return {"resume_ms": resume_ms, "rss_mb": rss_mb, "ping_ok": ping.get("ok"), **st}

        file_res = bench_resume("file", {"backend_type": "File", "backend_path": mem_file})
        uffd_lazy_stats = os.path.join(RUN_DIR, "uffd_lazy.json")
        uffd_sock1 = os.path.join(RUN_DIR, "uffd1.sock")
        uffd_lazy = bench_resume(
            "uffd_lazy",
            {"backend_type": "Uffd", "backend_path": uffd_sock1},
            uffd_cmd=[host_orch, "uffd-handler", "--sock", uffd_sock1, "--memfile", mem_file, "--stats", uffd_lazy_stats],
            stats_file=uffd_lazy_stats,
        )
        uffd_pf_stats = os.path.join(RUN_DIR, "uffd_pf.json")
        uffd_sock2 = os.path.join(RUN_DIR, "uffd2.sock")
        uffd_pf = bench_resume(
            "uffd_pf",
            {"backend_type": "Uffd", "backend_path": uffd_sock2},
            uffd_cmd=[host_orch, "uffd-handler", "--sock", uffd_sock2, "--memfile", mem_file, "--stats", uffd_pf_stats, "--prefetch"],
            stats_file=uffd_pf_stats,
        )

        results["step11b2_uffd"] = {
            "snapshot_mem_mb": round(os.path.getsize(mem_file) / 1024.0 / 1024.0, 2),
            "file_backend": file_res,
            "uffd_lazy": uffd_lazy,
            "uffd_prefetch": uffd_pf,
        }
        print("    11B.2:", results["step11b2_uffd"])

        # ---------------- 11C: NETWORK SCALE (IPTABLES vs NFTABLES BATCH vs TAP POOL + eBPF) ----------------
        print("==> [Etapa 11C] Benchmarking 50x TAP+iptables vs nftables atomic batch + TAP pool + eBPF tc...")
        n_taps = 50
        t_leg0 = time.monotonic()
        for i in range(n_taps):
            dev = f"tleg{i}"
            run_cmd(["ip", "tuntap", "add", "dev", dev, "mode", "tap"])
            run_cmd(["ip", "link", "set", dev, "up"])
            run_cmd(["iptables", "-A", "FORWARD", "-i", dev, "-j", "DROP"])
        legacy_create_ms = round((time.monotonic() - t_leg0) * 1000.0, 2)

        for i in range(n_taps):
            dev = f"tleg{i}"
            run_cmd(["iptables", "-D", "FORWARD", "-i", dev, "-j", "DROP"], check=False)
            run_cmd(["ip", "link", "del", dev], check=False)

        # Pre-allocated TAP pool + single atomic nftables batch
        pool_taps = []
        for i in range(n_taps):
            dev = f"tpool{i}"
            run_cmd(["ip", "tuntap", "add", "dev", dev, "mode", "tap"])
            run_cmd(["ip", "link", "set", dev, "up"])
            pool_taps.append(dev)

        t_pop0 = time.monotonic()
        popped = [pool_taps.pop() for _ in range(n_taps)]
        pop_50_ms = round((time.monotonic() - t_pop0) * 1000.0, 3)

        nft_rules = ["add table inet fc_test", "add chain inet fc_test forward { type filter hook forward priority 0; policy accept; }"]
        for dev in popped:
            nft_rules.append(f'add rule inet fc_test forward iifname "{dev}" drop')
        t_nft0 = time.monotonic()
        subprocess.run(["nft", "-f", "-"], input="\n".join(nft_rules) + "\n", text=True, check=True)
        nft_batch_ms = round((time.monotonic() - t_nft0) * 1000.0, 2)

        run_cmd(["nft", "delete", "table", "inet", "fc_test"], check=False)
        for dev in popped:
            run_cmd(["ip", "link", "del", dev], check=False)

        # eBPF tc filter smoke test
        ebpf_res = {"ok": False, "detail": ""}
        try:
            c_src = os.path.join(RUN_DIR, "ebpf_tc.c")
            o_obj = os.path.join(RUN_DIR, "ebpf_tc.o")
            with open(c_src, "w") as f:
                f.write("""
#define SEC(NAME) __attribute__((section(NAME), used))
struct __sk_buff { unsigned int len; };
SEC("classifier")
int tc_drop_check(struct __sk_buff *skb) {
    return 0; // TC_ACT_OK
}
char _license[] SEC("license") = "GPL";
""")
            te0 = time.monotonic()
            run_cmd(["clang", "-O2", "-target", "bpf", "-c", c_src, "-o", o_obj])
            run_cmd(["ip", "link", "add", "ve_ebpf0", "type", "veth", "peer", "name", "ve_ebpf1"])
            run_cmd(["ip", "link", "set", "ve_ebpf0", "up"])
            run_cmd(["tc", "qdisc", "add", "dev", "ve_ebpf0", "clsact"])
            run_cmd(["tc", "filter", "add", "dev", "ve_ebpf0", "ingress", "bpf", "da", "obj", o_obj, "sec", "classifier"])
            ebpf_ms = round((time.monotonic() - te0) * 1000.0, 2)
            ebpf_res = {"ok": True, "compile_and_attach_ms": ebpf_ms}
        except Exception as exc:
            ebpf_res = {"ok": False, "detail": str(exc)}
        finally:
            run_cmd(["ip", "link", "del", "ve_ebpf0"], check=False)

        results["step11c_network_scale"] = {
            "count": n_taps,
            "legacy_tap_plus_iptables_ms": legacy_create_ms,
            "pool_pop_50_ms": pop_50_ms,
            "nftables_atomic_batch_50_ms": nft_batch_ms,
            "speedup_x": round(legacy_create_ms / max(0.01, nft_batch_ms + pop_50_ms), 2),
            "ebpf_tc_classifier": ebpf_res,
        }
        print("    11C:", results["step11c_network_scale"])

        # ---------------- 11D.1: VIRTIO-BALLOON RAM RECLAIM ----------------
        print("==> [Etapa 11D.1] Testing virtio-balloon RAM reclaim on 512 MiB VM...")
        b_api = os.path.join(RUN_DIR, "bal.sock")
        b_vs = os.path.join(RUN_DIR, "bal_v.sock")
        p_bal, l_bal = start_template_vm(b_api, b_vs, mem_mib=512, with_balloon=True, log_path=os.path.join(ART_DIR, "vm11_balloon.log"))
        wait_for_vsock_ping(b_vs)
        rss_idle_mb = read_proc_rss_mb(p_bal.pid)

        vsock_cmd(b_vs, "MEM_ALLOC 240")
        rss_peak_mb = read_proc_rss_mb(p_bal.pid)

        vsock_cmd(b_vs, "MEM_FREE")
        rss_after_free_mb = read_proc_rss_mb(p_bal.pid)

        tb0 = time.monotonic()
        fc_api(b_api, "PATCH", "/balloon", {"amount_mib": 256})
        b_stats = {}
        for _ in range(40):
            b_stats = fc_api(b_api, "GET", "/balloon/statistics")
            if b_stats.get("actual_mib", 0) >= 200:
                break
            time.sleep(0.2)
        inflate_ms = round((time.monotonic() - tb0) * 1000.0, 2)
        rss_after_balloon_mb = read_proc_rss_mb(p_bal.pid)
        reclaimed_mb = round(rss_peak_mb - rss_after_balloon_mb, 2)

        p_bal.terminate(); p_bal.wait(timeout=5); l_bal.close()

        results["step11d1_balloon"] = {
            "rss_idle_mb": rss_idle_mb,
            "rss_after_240mb_alloc_mb": rss_peak_mb,
            "rss_after_free_no_balloon_mb": rss_after_free_mb,
            "rss_after_balloon_256mb_mb": rss_after_balloon_mb,
            "reclaimed_host_ram_mb": reclaimed_mb,
            "balloon_actual_mib": b_stats.get("actual_mib", 0),
            "inflate_ms": inflate_ms,
        }
        print("    11D.1:", results["step11d1_balloon"])

        # ---------------- 11D.2: 5-VM PAUSED POOL WARM RESUME ----------------
        print("==> [Etapa 11D.2] Testing 5-VM Paused Pool (0 CPU ticks) -> instant resume...")
        pool_apis = []
        pool_vss = []
        for i in range(5):
            api_i = os.path.join(RUN_DIR, f"pool_{i}.sock")
            vs_i = os.path.join(RUN_DIR, f"pool_v_{i}.sock")
            for p in (api_i, vs_i):
                if os.path.exists(p):
                    os.unlink(p)
            lf = open(os.path.join(ART_DIR, f"vm11_pool_{i}.log"), "w")
            fp = subprocess.Popen([os.path.join(ART_DIR, "firecracker"), "--api-sock", api_i], stdout=lf, stderr=subprocess.STDOUT)
            for _ in range(100):
                if os.path.exists(api_i):
                    break
                time.sleep(0.01)
            fc_api(api_i, "PUT", "/snapshot/load", {
                "snapshot_path": snap_file,
                "mem_backend": {"backend_type": "File", "backend_path": mem_file},
                "vsock_override": {"uds_path": vs_i},
                "resume_vm": False,
            })
            pool_procs.append(fp)
            pool_logs.append(lf)
            pool_apis.append(api_i)
            pool_vss.append(vs_i)

        ticks_0 = [read_proc_ticks(p.pid) for p in pool_procs]
        time.sleep(2.0)
        ticks_1 = [read_proc_ticks(p.pid) for p in pool_procs]
        paused_pool_ticks = sum(t1 - t0 for t0, t1 in zip(ticks_0, ticks_1))
        assert paused_pool_ticks == 0, f"Paused pool consumed {paused_pool_ticks} ticks!"

        pool_resume_ms = []
        for i in range(5):
            tr0 = time.monotonic()
            fc_api(pool_apis[i], "PATCH", "/vm", {"state": "Resumed"})
            ping = wait_for_vsock_ping(pool_vss[i], timeout=5.0)
            assert ping.get("ok")
            pool_resume_ms.append(round((time.monotonic() - tr0) * 1000.0, 2))

        results["step11d2_paused_pool"] = {
            "pool_size": 5,
            "paused_2s_total_cpu_ticks": paused_pool_ticks,
            "resume_latencies_ms": pool_resume_ms,
            "min_ms": min(pool_resume_ms),
            "avg_ms": round(sum(pool_resume_ms) / len(pool_resume_ms), 2),
            "p99_ms": percentile(pool_resume_ms, 99),
        }
        print("    11D.2:", results["step11d2_paused_pool"])

        with open(os.path.join(ART_DIR, "etapa11_results.json"), "w") as f:
            json.dump(results, f, indent=2)

        r11 = results
        ebpf_txt = f"OK ({ebpf_res['compile_and_attach_ms']} ms)" if ebpf_res["ok"] else f"Limitado ({ebpf_res['detail']})"
        report_11 = f"""
### Etapa 11 — Otimizações de Produção em Rust no Host

| Otimização | Métrica | Valor Medido |
| :--- | :--- | :--- |
| **11A Proxy Python vs Rust (`tokio`)** | `100` concorrência, `2000` reqs | Python: `{py_bench['rps']} req/s`, `P99={py_bench['p99_ms']} ms`, `{py_rss_mb} MB` • Rust: **`{rs_bench['rps']} req/s`**, **`P99={rs_bench['p99_ms']} ms`**, **`{rs_rss_mb} MB`** (**{r11['step11a_proxy_bench']['rps_speedup_x']}x** throughput) |
| **11B.1 Sync `fastcdc + blake3` vs `tar --zstd`** | Disco 32 MB c/ 5% diff | `tar --zstd` full: `{round(zstd_bytes/1024/1024, 2)} MB` (`{zstd_ms} ms`) • `fastcdc` delta: **`{round(sync_v2['transferred_bytes']/1024/1024, 2)} MB`** (`{sync_v2['reused_chunks']}` reusados / `{sync_v2['new_chunks']}` novos, **`{r11['step11b1_delta_sync']['network_bytes_saved_vs_zstd_pct']}%`** menos rede vs `zstd`, `blake3_match={restore_v2['blake3_match']}`) |
| **11B.2 Snapshot Resume (`File` vs Rust `UFFD`)** | Snapshot 256 MiB (`File` vs `Uffd` lazy vs `Uffd --prefetch`) | `File`: `{file_res['resume_ms']} ms` (`{file_res['rss_mb']} MB`) • `Uffd` lazy: **`{uffd_lazy['resume_ms']} ms`**, **`{uffd_lazy.get('pages_faulted')} / {uffd_lazy.get('total_pages')}`** páginas (**`{uffd_lazy.get('pct_ram_loaded')}%`** = `{uffd_lazy.get('mb_loaded')} MB` carregados sob demanda) • `Uffd --prefetch`: `{uffd_pf['resume_ms']} ms` (`{uffd_pf.get('pct_ram_loaded')}%`) |
| **11C Rede em Escala (`50×` TAP + firewall)** | Sequencial `iptables` vs `nftables` batch + Pool TAP + eBPF `tc` | `iptables`: `{legacy_create_ms} ms` • Pool pop (`{pop_50_ms} ms`) + `nftables` batch (`{nft_batch_ms} ms`) (**{r11['step11c_network_scale']['speedup_x']}x** mais rápido) • eBPF `tc`: `{ebpf_txt}` |
| **11D.1 `virtio-balloon` RAM Reclaim** | VM 512 MiB (aloca 240 MB → libera → infla 256 MB) | Pico `{rss_peak_mb} MB` → pós-free `{rss_after_free_mb} MB` → pós-balloon `{rss_after_balloon_mb} MB` (**`{reclaimed_mb} MB`** devolvidos ao host em `{inflate_ms} ms`, `actual={b_stats.get('actual_mib')} MiB`) |
| **11D.2 Pool de 5 VMs em `Paused`** | `0` ticks em 2s → `PATCH /vm Resumed` até `PING` | `0` CPU ticks • Latência resume: min **`{r11['step11d2_paused_pool']['min_ms']} ms`**, avg **`{r11['step11d2_paused_pool']['avg_ms']} ms`**, P99 **`{r11['step11d2_paused_pool']['p99_ms']} ms`** |
"""
        with open(os.path.join(ART_DIR, "report_10_11.md"), "a") as f:
            f.write(report_11)
        print("\n==> ETAPA 11 PASSED!")
    finally:
        for p in pool_procs:
            try:
                p.terminate()
                p.wait(timeout=3)
            except Exception:
                pass
        for lf in pool_logs:
            try:
                lf.close()
            except Exception:
                pass
        up_proc.terminate()
        up_proc.wait(timeout=3)


if __name__ == "__main__":
    main()
