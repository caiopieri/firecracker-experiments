#!/usr/bin/env python3
import http.client
import http.server
import json
import os
import shutil
import socket
import subprocess
import threading
import time

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
ART_DIR = os.path.join(ROOT_DIR, "artifacts")
RUN_DIR = "/tmp/fc_exp_run"
R2_DIR = os.path.join(RUN_DIR, "r2_bucket")

VALID_TOKEN = "fc_secret_session_2026"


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
    payload = None
    if body is not None:
        payload = json.dumps(body)
        headers["Content-Type"] = "application/json"
    conn.request(method, path, body=payload, headers=headers)
    resp = conn.getresponse()
    raw = resp.read().decode("utf-8")
    conn.close()
    if resp.status not in (200, 204):
        raise RuntimeError(f"Firecracker API {method} {path} failed ({resp.status}): {raw}")
    return raw


class ExperimentState:
    def __init__(self):
        self.click_count = 0
        self.blender_start_evt = threading.Event()
        self.active_done_evt = threading.Event()
        self.wakeup_done_evt = threading.Event()
        self.active_meta = {}
        self.wakeup_meta = {}


def make_handler(state: ExperimentState):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            if self.path == "/health":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"OK")
                return
            if self.path == "/":
                html = (
                    "<!doctype html><html><body>"
                    "<button id='btn-click' onclick=\""
                    "fetch('/click',{method:'POST',credentials:'include'})"
                    ".then(r=>r.text()).then(t=>document.getElementById('status').innerText=t)"
                    "\">Click</button>"
                    "<div id='status'>READY</div>"
                    "</body></html>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(html)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            if self.path == "/login":
                self.send_response(200)
                self.send_header("Set-Cookie", f"session_id={VALID_TOKEN}; Path=/; HttpOnly")
                self.end_headers()
                self.wfile.write(b"LOGIN_OK")
                return

            if self.path == "/click":
                cookies = self.headers.get("Cookie", "")
                if f"session_id={VALID_TOKEN}" not in cookies:
                    self.send_response(401)
                    self.end_headers()
                    self.wfile.write(b"UNAUTHORIZED")
                    return
                state.click_count += 1
                self.send_response(200)
                self.end_headers()
                self.wfile.write(f"CLICK_OK total={state.click_count}".encode("utf-8"))
                return

            if self.path == "/phase":
                length = int(self.headers.get("Content-Length", "0"))
                data = json.loads(self.rfile.read(length).decode("utf-8"))
                ev = data.get("event")
                if ev == "blender_start":
                    state.blender_start_evt.set()
                elif ev == "active_done":
                    state.active_meta = data
                    state.active_done_evt.set()
                elif ev == "wakeup_done":
                    state.wakeup_meta = data
                    state.wakeup_done_evt.set()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ACK")
                return

            self.send_response(404)
            self.end_headers()

    return Handler


def run_cmd(cmd, check=True):
    return subprocess.run(cmd, check=check, capture_output=True, text=True)


def setup_tap():
    run_cmd(["ip", "link", "del", "tap0"], check=False)
    run_cmd(["ip", "tuntap", "add", "dev", "tap0", "mode", "tap"])
    run_cmd(["ip", "addr", "add", "172.16.0.1/24", "dev", "tap0"])
    run_cmd(["ip", "link", "set", "tap0", "up"])


def cleanup_tap():
    run_cmd(["ip", "link", "del", "tap0"], check=False)


def create_ext4(path, size_mb=128):
    with open(path, "wb") as f:
        f.truncate(size_mb * 1024 * 1024)
    run_cmd(["mkfs.ext4", "-F", path])


def read_proc_ticks(pid):
    with open(f"/proc/{pid}/stat", "r") as f:
        parts = f.read().split()
    return int(parts[13]) + int(parts[14])


def read_proc_rss_mb(pid):
    with open(f"/proc/{pid}/status", "r") as f:
        for line in f:
            if line.startswith("VmRSS:"):
                kb = int(line.split()[1])
                return round(kb / 1024.0, 2)
    return 0.0


def setup_cgroup(pid, quota_us):
    cg_dir = "/sys/fs/cgroup/fc_exp"
    try:
        os.makedirs(cg_dir, exist_ok=True)
        with open("/sys/fs/cgroup/cgroup.subtree_control", "w") as f:
            f.write("+cpu")
    except Exception:
        pass
    try:
        with open(os.path.join(cg_dir, "cpu.max"), "w") as f:
            f.write(f"{quota_us} 100000")
        with open(os.path.join(cg_dir, "cgroup.procs"), "w") as f:
            f.write(str(pid))
        return True
    except Exception as e:
        print(f"WARN: cgroup cpu.max unavailable ({e})")
        return False


def update_cgroup_quota(quota_us):
    cg_file = "/sys/fs/cgroup/fc_exp/cpu.max"
    try:
        with open(cg_file, "w") as f:
            f.write(f"{quota_us} 100000")
        return True
    except Exception:
        return False


def start_microvm(sock_path, user_disk_path, phase, log_path):
    if os.path.exists(sock_path):
        os.unlink(sock_path)
    fc_bin = os.path.join(ART_DIR, "firecracker")
    log_f = open(log_path, "w")
    proc = subprocess.Popen(
        [fc_bin, "--api-sock", sock_path],
        stdout=log_f,
        stderr=subprocess.STDOUT,
    )
    for _ in range(50):
        if os.path.exists(sock_path):
            break
        time.sleep(0.05)

    fc_api(sock_path, "PUT", "/machine-config", {
        "vcpu_count": 4,
        "mem_size_mib": 1024,
        "smt": False,
    })
    fc_api(sock_path, "PUT", "/boot-source", {
        "kernel_image_path": os.path.join(ART_DIR, "vmlinux"),
        "boot_args": f"console=ttyS0 reboot=k panic=1 pci=off init=/sbin/init experiment_phase={phase}",
    })
    fc_api(sock_path, "PUT", "/drives/rootfs", {
        "drive_id": "rootfs",
        "path_on_host": os.path.join(ART_DIR, "base-rootfs.ext4"),
        "is_root_device": True,
        "is_read_only": True,
    })
    fc_api(sock_path, "PUT", "/drives/user", {
        "drive_id": "user",
        "path_on_host": user_disk_path,
        "is_root_device": False,
        "is_read_only": False,
    })
    fc_api(sock_path, "PUT", "/network-interfaces/eth0", {
        "iface_id": "eth0",
        "guest_mac": "AA:FC:00:00:00:01",
        "host_dev_name": "tap0",
    })
    fc_api(sock_path, "PUT", "/actions", {"action_type": "InstanceStart"})
    return proc, log_f


def main():
    shutil.rmtree(RUN_DIR, ignore_errors=True)
    os.makedirs(R2_DIR, exist_ok=True)

    state = ExperimentState()
    server = http.server.ThreadingHTTPServer(("172.16.0.1", 8080), make_handler(state))
    setup_tap()
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    results = {}
    try:
        # ---------------- PHASE 1: ACTIVE (MicroVM 1) ----------------
        print("==> [Phase 1] Starting MicroVM 1 (Active)...")
        disk1 = os.path.join(RUN_DIR, "user-disk-1.ext4")
        create_ext4(disk1, 128)
        sock1 = os.path.join(RUN_DIR, "fc1.sock")
        t_boot1 = time.monotonic()
        fc1, log1 = start_microvm(sock1, disk1, "active", os.path.join(ART_DIR, "vm1.log"))
        cgroup_ok = setup_cgroup(fc1.pid, 100000)  # 1 vCPU during Chrome browsing

        if not state.blender_start_evt.wait(timeout=90):
            raise RuntimeError("Timeout waiting for blender_start from MicroVM 1")
        if cgroup_ok:
            update_cgroup_quota(400000)  # Burst to 4 vCPUs for Blender CPU render

        if not state.active_done_evt.wait(timeout=120):
            raise RuntimeError("Timeout waiting for active_done from MicroVM 1")

        active_rss_mb = read_proc_rss_mb(fc1.pid)
        t_active_0 = read_proc_ticks(fc1.pid)
        time.sleep(0.3)
        active_ticks = read_proc_ticks(fc1.pid) - t_active_0

        results["phase1_active"] = {
            "boot_to_done_ms": round((time.monotonic() - t_boot1) * 1000.0, 2),
            "cgroup_burst_enabled": cgroup_ok,
            "active_ticks_300ms": active_ticks,
            "host_rss_mb": active_rss_mb,
            **state.active_meta,
        }
        print(f"    Active OK: {results['phase1_active']}")

        # ---------------- PHASE 2: WARM PAUSE (MicroVM 1) ----------------
        print("==> [Phase 2] Testing Firecracker Warm Pause & Resume...")
        tp0 = time.monotonic()
        fc_api(sock1, "PATCH", "/vm", {"state": "Paused"})
        pause_us = round((time.monotonic() - tp0) * 1_000_000.0, 2)

        t_pause_0 = read_proc_ticks(fc1.pid)
        time.sleep(0.4)
        paused_ticks = read_proc_ticks(fc1.pid) - t_pause_0

        tr0 = time.monotonic()
        fc_api(sock1, "PATCH", "/vm", {"state": "Resumed"})
        resume_us = round((time.monotonic() - tr0) * 1_000_000.0, 2)

        results["phase2_warm_pause"] = {
            "pause_latency_us": pause_us,
            "paused_ticks_400ms": paused_ticks,
            "resume_latency_us": resume_us,
        }
        print(f"    Warm Pause OK: {results['phase2_warm_pause']}")

        # ---------------- PHASE 3: COLD HIBERNATE ----------------
        print("==> [Phase 3] Cold Hibernate (destroying MicroVM 1, archiving /mnt/user to R2)...")
        fc1.terminate()
        fc1.wait(timeout=10)
        log1.close()
        if os.path.exists(sock1):
            os.unlink(sock1)

        mnt1 = os.path.join(RUN_DIR, "mnt1")
        os.makedirs(mnt1, exist_ok=True)
        run_cmd(["mount", "-o", "loop", disk1, mnt1])
        archive_path = os.path.join(R2_DIR, "agent-1-state.tar.zst")
        tc0 = time.monotonic()
        run_cmd(["tar", "--zstd", "-cf", archive_path, "-C", mnt1, "."])
        compress_ms = round((time.monotonic() - tc0) * 1000.0, 2)

        raw_bytes = int(run_cmd(["du", "-sb", mnt1]).stdout.split()[0])
        run_cmd(["umount", mnt1])
        os.unlink(disk1)

        results["phase3_cold_hibernate"] = {
            "raw_user_bytes": raw_bytes,
            "compressed_r2_bytes": os.path.getsize(archive_path),
            "compress_ms": compress_ms,
            "vm1_alive": False,
        }
        print(f"    Cold Hibernate OK: {results['phase3_cold_hibernate']}")

        # ---------------- PHASE 4: WAKE-UP (MicroVM 2) ----------------
        print("==> [Phase 4] Wake-up in MicroVM 2 (simulating another bare-metal node)...")
        disk2 = os.path.join(RUN_DIR, "user-disk-2.ext4")
        create_ext4(disk2, 128)
        mnt2 = os.path.join(RUN_DIR, "mnt2")
        os.makedirs(mnt2, exist_ok=True)
        run_cmd(["mount", "-o", "loop", disk2, mnt2])
        tw0 = time.monotonic()
        run_cmd(["tar", "--zstd", "-xf", archive_path, "-C", mnt2])
        extract_ms = round((time.monotonic() - tw0) * 1000.0, 2)
        run_cmd(["umount", mnt2])

        sock2 = os.path.join(RUN_DIR, "fc2.sock")
        t_boot2 = time.monotonic()
        fc2, log2 = start_microvm(sock2, disk2, "wakeup", os.path.join(ART_DIR, "vm2.log"))
        if not state.wakeup_done_evt.wait(timeout=90):
            raise RuntimeError("Timeout waiting for wakeup_done from MicroVM 2")
        wakeup_total_ms = round((time.monotonic() - t_boot2) * 1000.0, 2)
        fc2.wait(timeout=15)
        log2.close()

        sha_match = (
            state.active_meta.get("blend_sha256") == state.wakeup_meta.get("blend_sha256")
            and state.active_meta.get("assets_sha256") == state.wakeup_meta.get("assets_sha256")
        )

        results["phase4_wakeup"] = {
            "extract_r2_ms": extract_ms,
            "vm2_boot_and_verify_ms": wakeup_total_ms,
            "sha256_integrity_match": sha_match,
            **state.wakeup_meta,
        }
        print(f"    Wake-up OK: {results['phase4_wakeup']}")

        assert state.active_meta.get("login") == "LOGIN_OK"
        assert state.active_meta.get("click") == "CLICK_OK total=1"
        assert state.wakeup_meta.get("click") == "CLICK_OK total=2"
        assert paused_ticks == 0, f"Expected 0 CPU ticks while paused, got {paused_ticks}"
        assert sha_match, "SHA-256 mismatch after Cold Hibernate -> Wake-up!"

        out_json = os.path.join(ART_DIR, "results.json")
        with open(out_json, "w") as f:
            json.dump(results, f, indent=2)
        print(f"\n==> ALL ASSERTIONS PASSED! Results written to {out_json}")

    finally:
        server.shutdown()
        cleanup_tap()


if __name__ == "__main__":
    main()
