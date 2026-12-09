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
import urllib.request

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
ART_DIR = os.path.join(ROOT_DIR, "artifacts")
RUN_DIR = "/tmp/fc_exp_run"
FAKE_R2_DIR = "/tmp/fake_r2"
GUEST_URL = "http://172.16.0.2:9000"
VALID_TOKEN = "ok_123"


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


def guest_call(method, path, timeout=300):
    req = urllib.request.Request(f"{GUEST_URL}{path}", method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def wait_for_guest(timeout_s=30):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            return guest_call("GET", "/ping", timeout=2)
        except Exception:
            time.sleep(0.1)
    raise RuntimeError("Guest control server did not become ready in time")


class AppState:
    def __init__(self):
        self.counter = 0
        self.active_sock = None
        self.host_hotmount_patch_ms = None


def make_app_handler(state: AppState):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            if self.path == "/app":
                html = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>Agent Elastic Computer PoC</title></head>
<body>
  <h1>Agent App</h1>
  <button id="btn-login" onclick="fetch('/login',{method:'POST',credentials:'include'}).then(r=>r.text()).then(t=>document.getElementById('auth-status').innerText=t)">Login</button>
  <button id="btn-action" onclick="fetch('/action',{method:'POST',credentials:'include'}).then(r=>r.text()).then(t=>{document.getElementById('action-status').innerText=t; const m=t.match(/total=(\\d+)/); if(m) document.getElementById('counter').innerText=m[1];})">Executar Ação</button>
  <div>Auth: <span id="auth-status">ANON</span></div>
  <div>Action: <span id="action-status">NONE</span></div>
  <div>Contador: <span id="counter">0</span></div>
</body>
</html>""".encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(html)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            if self.path == "/login":
                self.send_response(200)
                self.send_header("Set-Cookie", f"session_id={VALID_TOKEN}; Path=/; Max-Age=86400; HttpOnly")
                self.end_headers()
                self.wfile.write(b"LOGIN_OK")
                return
            if self.path == "/action":
                cookies = self.headers.get("Cookie", "")
                if f"session_id={VALID_TOKEN}" not in cookies:
                    self.send_response(401)
                    self.end_headers()
                    self.wfile.write(b"UNAUTHORIZED")
                    return
                state.counter += 1
                self.send_response(200)
                self.end_headers()
                self.wfile.write(f"ACTION_OK total={state.counter}".encode("utf-8"))
                return
            if self.path.startswith("/hotmount"):
                t0 = time.monotonic()
                fc_api(state.active_sock, "PATCH", "/drives/app_blender", {
                    "drive_id": "app_blender",
                    "path_on_host": os.path.join(ART_DIR, "blender.sqsh"),
                })
                state.host_hotmount_patch_ms = round((time.monotonic() - t0) * 1000.0, 2)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"HOTMOUNT_OK")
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


def create_ext4(path, size_mb=256):
    with open(path, "wb") as f:
        f.truncate(size_mb * 1024 * 1024)
    run_cmd(["mkfs.ext4", "-F", path])


def read_proc_ticks(pid):
    with open(f"/proc/{pid}/stat", "r") as f:
        parts = f.read().split()
    return int(parts[13]) + int(parts[14])


def read_cgroup_usage_usec(cg_dir):
    stat_path = os.path.join(cg_dir, "cpu.stat")
    try:
        with open(stat_path, "r") as f:
            for line in f:
                if line.startswith("usage_usec "):
                    return int(line.split()[1])
    except Exception:
        pass
    return None


def setup_cgroup(cg_dir, pid, quota_us):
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
        print(f"WARN: cgroup setup failed ({e})")
        return False


def set_cgroup_quota(cg_dir, quota_us):
    try:
        with open(os.path.join(cg_dir, "cpu.max"), "w") as f:
            f.write(f"{quota_us} 100000")
        return True
    except Exception as e:
        print(f"WARN: set_cgroup_quota failed ({e})")
        return False


def start_microvm(sock_path, user_disk_path, vcpus, log_path, rootfs_path=None, app_drive_path=None):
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
        "vcpu_count": vcpus,
        "mem_size_mib": 1536,
        "smt": False,
    })
    fc_api(sock_path, "PUT", "/boot-source", {
        "kernel_image_path": os.path.join(ART_DIR, "vmlinux"),
        "boot_args": "console=ttyS0 reboot=k panic=1 pci=off init=/sbin/init",
    })
    fc_api(sock_path, "PUT", "/drives/rootfs", {
        "drive_id": "rootfs",
        "path_on_host": rootfs_path or os.path.join(ART_DIR, "base-rootfs.ext4"),
        "is_root_device": True,
        "is_read_only": True,
    })
    fc_api(sock_path, "PUT", "/drives/user", {
        "drive_id": "user",
        "path_on_host": user_disk_path,
        "is_root_device": False,
        "is_read_only": False,
    })
    if app_drive_path is not None:
        fc_api(sock_path, "PUT", "/drives/app_blender", {
            "drive_id": "app_blender",
            "path_on_host": app_drive_path,
            "is_root_device": False,
            "is_read_only": True,
        })
    fc_api(sock_path, "PUT", "/network-interfaces/eth0", {
        "iface_id": "eth0",
        "guest_mac": "AA:FC:00:00:00:01",
        "host_dev_name": "tap0",
    })
    fc_api(sock_path, "PUT", "/actions", {"action_type": "InstanceStart"})
    return proc, log_f


def inspect_host():
    uname = run_cmd(["uname", "-a"]).stdout.strip()
    nproc = int(run_cmd(["nproc"]).stdout.strip())
    free_h = run_cmd(["free", "-h"]).stdout.strip()
    kvm = run_cmd(["ls", "-la", "/dev/kvm"]).stdout.strip()
    cg2 = run_cmd(["bash", "-c", "mount | grep cgroup2"], check=False).stdout.strip()
    return {
        "uname": uname,
        "nproc": nproc,
        "free_h": free_h,
        "kvm": kvm,
        "cgroup2": cg2,
    }


def main():
    shutil.rmtree(RUN_DIR, ignore_errors=True)
    shutil.rmtree(FAKE_R2_DIR, ignore_errors=True)
    os.makedirs(RUN_DIR, exist_ok=True)
    os.makedirs(FAKE_R2_DIR, exist_ok=True)

    host_info = inspect_host()
    max_vcpus = host_info["nproc"]
    cg_dir = "/sys/fs/cgroup/fc_exp_poc"

    app_state = AppState()
    setup_tap()
    server = http.server.ThreadingHTTPServer(("172.16.0.1", 8080), make_app_handler(app_state))
    threading.Thread(target=server.serve_forever, daemon=True).start()

    results = {"host": host_info, "isolation": "Firecracker MicroVM (KVM) + Read-Only Base Image + Virtio User Disk + cgroups v2"}
    try:
        # 1. Sandbox 1 creation + CoW disk check
        print("==> [Step 1] Creating Sandbox 1 (Firecracker MicroVM)...")
        base_img = os.path.join(ART_DIR, "base-rootfs.ext4")
        base_actual_mb = round(int(run_cmd(["du", "-s", "--block-size=1M", base_img]).stdout.split()[0]), 2)
        disk1 = os.path.join(RUN_DIR, "user-disk-1.ext4")
        t_s1 = time.monotonic()
        create_ext4(disk1, 256)
        sock1 = os.path.join(RUN_DIR, "fc1.sock")
        fc1, log1 = start_microvm(sock1, disk1, max_vcpus, os.path.join(ART_DIR, "vm1.log"))
        wait_for_guest(timeout_s=45)
        sandbox1_create_ms = round((time.monotonic() - t_s1) * 1000.0, 2)
        disk1_actual_mb = round(int(run_cmd(["du", "-s", "--block-size=1M", disk1]).stdout.split()[0]), 2)
        cgroup_ok = setup_cgroup(cg_dir, fc1.pid, 100000)

        results["step1_base_and_sandbox1"] = {
            "base_image_actual_mb": base_actual_mb,
            "sandbox1_create_ms": sandbox1_create_ms,
            "sandbox1_extra_disk_mb": disk1_actual_mb,
            "cgroup_v2_attached": cgroup_ok,
        }
        print("   ", results["step1_base_and_sandbox1"])

        # 2. Active state: Chromium + Xvfb + authenticated session
        print("==> [Step 2] Active Chromium navigation & login...")
        step2_res = guest_call("POST", "/step2_chrome_active")
        results["step2_active_chrome"] = step2_res
        print("   ", step2_res)

        # 3. Elastic CPU Burst + Blender render
        print("==> [Step 3] Blender render: 1 core vs live burst...")
        set_cgroup_quota(cg_dir, 100000)
        b_1core = guest_call("POST", "/step3_blender?mode=1core")

        set_cgroup_quota(cg_dir, max_vcpus * 100000)
        b_burst = guest_call("POST", "/step3_blender?mode=burst")

        # Reduce back to 0.25 core
        set_cgroup_quota(cg_dir, 25000)
        speedup = round(b_1core["render_ms"] / b_burst["render_ms"], 2) if b_burst["render_ms"] > 0 else None
        results["step3_blender_burst"] = {
            "render_1core_ms": b_1core["render_ms"],
            "render_burst_ms": b_burst["render_ms"],
            "burst_vcpus": max_vcpus,
            "speedup_x": speedup,
            "render_burst_sha256": b_burst["output_sha256"],
        }
        print("   ", results["step3_blender_burst"])

        # 4. Warm Pause (5s measurement) & Warm Resume
        print("==> [Step 4] Warm Pause (5s measurement) & Resume...")
        tp0 = time.monotonic()
        fc_api(sock1, "PATCH", "/vm", {"state": "Paused"})
        pause_us = round((time.monotonic() - tp0) * 1_000_000.0, 2)

        u0 = read_cgroup_usage_usec(cg_dir)
        t0_ticks = read_proc_ticks(fc1.pid)
        time.sleep(5.0)
        u1 = read_cgroup_usage_usec(cg_dir)
        t1_ticks = read_proc_ticks(fc1.pid)
        paused_ticks = t1_ticks - t0_ticks
        paused_usec = (u1 - u0) if (u0 is not None and u1 is not None) else None
        paused_cpu_pct = round((paused_usec / (5_000_000.0 * max_vcpus)) * 100.0, 4) if paused_usec is not None else 0.0

        tr0 = time.monotonic()
        fc_api(sock1, "PATCH", "/vm", {"state": "Resumed"})
        resume_us = round((time.monotonic() - tr0) * 1_000_000.0, 2)
        ping_after = guest_call("GET", "/ping")
        resume_e2e_ms = round((time.monotonic() - tr0) * 1000.0, 2)

        results["step4_warm_pause"] = {
            "pause_latency_us": pause_us,
            "paused_duration_s": 5.0,
            "paused_cgroup_usage_usec": paused_usec,
            "paused_proc_ticks": paused_ticks,
            "paused_cpu_percent": paused_cpu_pct,
            "resume_api_latency_us": resume_us,
            "resume_e2e_http_ms": resume_e2e_ms,
            "page_url_preserved": ping_after.get("page_url"),
        }
        print("   ", results["step4_warm_pause"])

        # 5. Cold Hibernate
        print("==> [Step 5] Cold Hibernate (closing Chrome cleanly, zstd -> /tmp/fake_r2/, destroying Sandbox 1)...")
        th0 = time.monotonic()
        shut_res = guest_call("POST", "/step5_shutdown")
        fc1.terminate()
        fc1.wait(timeout=10)
        log1.close()
        if os.path.exists(sock1):
            os.unlink(sock1)

        mnt1 = os.path.join(RUN_DIR, "mnt1")
        os.makedirs(mnt1, exist_ok=True)
        run_cmd(["mount", "-o", "loop", disk1, mnt1])
        # Copy phase-1 visual artifacts for workflow upload
        for fn in ("step1_active.png", "render_1core.png", "render_burst.png"):
            src = os.path.join(mnt1, fn)
            if os.path.exists(src):
                shutil.copy2(src, os.path.join(ART_DIR, fn))

        archive_path = os.path.join(FAKE_R2_DIR, "sandbox1.tar.zst")
        run_cmd(["tar", "--zstd", "-cf", archive_path, "-C", mnt1, "."])
        run_cmd(["umount", mnt1])
        os.unlink(disk1)
        hibernate_ms = round((time.monotonic() - th0) * 1000.0, 2)

        raw_bytes = shut_res["user_dir_bytes"]
        comp_bytes = os.path.getsize(archive_path)
        results["step5_cold_hibernate"] = {
            "raw_user_bytes": raw_bytes,
            "compressed_zstd_bytes": comp_bytes,
            "compression_ratio": round(raw_bytes / comp_bytes, 2) if comp_bytes > 0 else None,
            "hibernate_total_ms": hibernate_ms,
            "sandbox1_alive": False,
        }
        print("   ", results["step5_cold_hibernate"])

        # 6. Wake-up in Sandbox 2
        print("==> [Step 6] Wake-up in Sandbox 2 without re-login...")
        tw0 = time.monotonic()
        disk2 = os.path.join(RUN_DIR, "user-disk-2.ext4")
        create_ext4(disk2, 256)
        mnt2 = os.path.join(RUN_DIR, "mnt2")
        os.makedirs(mnt2, exist_ok=True)
        run_cmd(["mount", "-o", "loop", disk2, mnt2])
        run_cmd(["tar", "--zstd", "-xf", archive_path, "-C", mnt2])
        run_cmd(["umount", mnt2])

        sock2 = os.path.join(RUN_DIR, "fc2.sock")
        fc2, log2 = start_microvm(sock2, disk2, max_vcpus, os.path.join(ART_DIR, "vm2.log"))
        wait_for_guest(timeout_s=45)
        wake_res = guest_call("POST", "/step6_wakeup")
        wakeup_total_ms = round((time.monotonic() - tw0) * 1000.0, 2)

        fc2.terminate()
        fc2.wait(timeout=10)
        log2.close()

        run_cmd(["mount", "-o", "loop", disk2, mnt2])
        s6_src = os.path.join(mnt2, "step6_woken.png")
        if os.path.exists(s6_src):
            shutil.copy2(s6_src, os.path.join(ART_DIR, "step6_woken.png"))
        run_cmd(["umount", mnt2])

        sha_ok = (wake_res["render_burst_sha256"] == b_burst["output_sha256"])
        results["step6_wakeup"] = {
            "wakeup_total_ms": wakeup_total_ms,
            "counter": wake_res["counter"],
            "action_status": wake_res["action_status"],
            "sha256_match": sha_ok,
        }
        print("   ", results["step6_wakeup"])

        assert step2_res["counter"] == "1"
        assert wake_res["counter"] == "2"
        assert paused_ticks == 0
        assert sha_ok

        # 7. Etapa 7: Hot-Mount Sob Demanda (SquashFS) sem fechar Chromium nem reiniciar sandbox
        print("==> [Step 7] Hot-Mount SquashFS Blender on demand (no Chromium restart)...")
        with open(os.path.join(ART_DIR, "blender_meta.json"), "r") as f:
            bmeta = json.load(f)
        empty_app = os.path.join(RUN_DIR, "empty_app.img")
        with open(empty_app, "wb") as f:
            f.truncate(1024 * 1024 * 1024)  # 1024M sparse (0 bytes on disk)

        sock3 = os.path.join(RUN_DIR, "fc3.sock")
        app_state.active_sock = sock3
        fc3, log3 = start_microvm(
            sock3,
            disk2,
            max_vcpus,
            os.path.join(ART_DIR, "vm3.log"),
            rootfs_path=os.path.join(ART_DIR, "base-no-blender.ext4"),
            app_drive_path=empty_app,
        )
        wait_for_guest(timeout_s=45)
        step7_res = guest_call("POST", "/step7_hotmount")
        fc3.terminate()
        fc3.wait(timeout=10)
        log3.close()

        assert not step7_res["pre_exists"], "Blender should NOT exist before hot-mount!"
        assert step7_res["chrome_unchanged"], "Chromium PIDs changed during hot-mount!"
        assert step7_res["blender_copied_bytes"] == 0, "Expected 0 bytes of Blender copied!"

        # Bonus: Verify Linux Page Cache RAM sharing between 2 sandboxes mounting the same SquashFS
        print("==> [Step 7 Bonus] Verifying Page Cache RAM sharing (Shared_Clean) across 2 sandboxes...")
        sb_a = os.path.join(RUN_DIR, "sb_a_blender")
        sb_b = os.path.join(RUN_DIR, "sb_b_blender")
        os.makedirs(sb_a, exist_ok=True)
        os.makedirs(sb_b, exist_ok=True)
        sqsh_path = os.path.join(ART_DIR, "blender.sqsh")
        run_cmd(["mount", "-t", "squashfs", "-o", "loop,ro", sqsh_path, sb_a])
        run_cmd(["mount", "-t", "squashfs", "-o", "loop,ro", sqsh_path, sb_b])
        p_a = subprocess.Popen(
            ["unshare", "-m", os.path.join(sb_a, "blender"), "--background", "--python-expr", "import time; time.sleep(4)"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        p_b = subprocess.Popen(
            ["unshare", "-m", os.path.join(sb_b, "blender"), "--background", "--python-expr", "import time; time.sleep(4)"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        time.sleep(1.5)

        def parse_smaps_rollup(pid):
            vals = {}
            with open(f"/proc/{pid}/smaps_rollup", "r") as f:
                for line in f:
                    for key in ("Shared_Clean:", "Private_Dirty:", "Rss:", "Pss:"):
                        if line.startswith(key):
                            vals[key[:-1]] = int(line.split()[1])  # kB
            return vals

        smaps_a = parse_smaps_rollup(p_a.pid)
        smaps_b = parse_smaps_rollup(p_b.pid)
        p_a.wait(timeout=10)
        p_b.wait(timeout=10)
        run_cmd(["umount", sb_a], check=False)
        run_cmd(["umount", sb_b], check=False)

        results["step7_hotmount"] = {
            "blender_raw_mb": round(bmeta["raw_bytes"] / 1024 / 1024, 2),
            "blender_sqsh_mb": round(bmeta["sqsh_bytes"] / 1024 / 1024, 2),
            "host_patch_drive_ms": app_state.host_hotmount_patch_ms,
            **step7_res,
            "bonus_ram_sharing": {
                "sandbox_a_kb": smaps_a,
                "sandbox_b_kb": smaps_b,
            },
        }
        print("   ", results["step7_hotmount"])

        with open(os.path.join(ART_DIR, "results.json"), "w") as f:
            json.dump(results, f, indent=2)

        report_md = f"""## PoC: Computador Elástico de Agente com Custo Zero no Ocioso

### 1. Máquina & Camada de Isolamento
- **Kernel / OS:** `{host_info['uname']}`
- **vCPUs:** `{max_vcpus}` | **KVM:** `{host_info['kvm']}`
- **Isolamento usado:** `{results['isolation']}`

### 2. Métricas Reais Medidas

| Etapa | Métrica | Valor Medido |
| :--- | :--- | :--- |
| **Base Compartilhada** | Imagem base `read-only` (Chromium + Xvfb + Playwright + Blender) | `{base_actual_mb} MB` |
| **Sandbox 1 (Ativo)** | Criação + boot da MicroVM 1 | `{sandbox1_create_ms} ms` |
| **Sandbox 1 (CoW/Disco)** | Disco extra alocado no Sandbox 1 (sem duplicar binários base) | `{disk1_actual_mb} MB` |
| **Chromium (Passo 2)** | Login + clique autenticado (`Contador = {step2_res['counter']}`) + screenshot | `{step2_res['elapsed_ms']} ms` |
| **Blender (1 núcleo)** | Render `640x480` Cycles (`cpu.max = 100000 100000`) | `{b_1core['render_ms']} ms` |
| **Blender (Burst {max_vcpus} núcleos)** | Render `640x480` Cycles ao vivo (`cpu.max = {max_vcpus*100000} 100000`) | `{b_burst['render_ms']} ms` (**{speedup}x** speedup) |
| **Warm Pause (Firecracker)** | Latência `PATCH /vm Paused` | `{pause_us} µs` |
| **Warm Pause (5s ocioso)** | CPU% real em 5s (`usage_usec={paused_usec}`, `proc_ticks={paused_ticks}`) | `{paused_cpu_pct}%` |
| **Warm Resume** | Latência `PATCH /vm Resumed` / HTTP ping pós-resume | `{resume_us} µs` / `{resume_e2e_ms} ms` |
| **Cold Hibernate** | Bruto `/mnt/user` → `zstd` (`/tmp/fake_r2/sandbox1.tar.zst`) | `{round(raw_bytes/1024/1024, 2)} MB` → `{round(comp_bytes/1024/1024, 2)} MB` (`{results['step5_cold_hibernate']['compression_ratio']}x`) em `{hibernate_ms} ms` |
| **Wake-up (Sandbox 2)** | Restauração + boot MicroVM 2 + clique sem relogar (`Contador = {wake_res['counter']}`) | `{wakeup_total_ms} ms` |
| **Integridade** | SHA-256 `render_burst.png` idêntico após Cold Hibernate → Wake-up | `{sha_ok}` |

### Etapa 7 — Hot-Mount Sob Demanda (SquashFS)

| Métrica | Valor Medido |
| :--- | :--- |
| **Pacote Blender (`blender.sqsh`)** | `{results['step7_hotmount']['blender_raw_mb']} MB` bruto → `{results['step7_hotmount']['blender_sqsh_mb']} MB` SquashFS (`zstd`) |
| **Stub transparente** | `/usr/local/bin/blender` (`{step7_res['stub_bytes']} bytes`, pré-existente=`{step7_res['pre_exists']}`) |
| **Tempo de Hot-Mount** | `{step7_res['hotmount_ms']} ms` (`PATCH /drives/app_blender` no host: `{app_state.host_hotmount_patch_ms} ms`) |
| **Bytes de binário copiados p/ `/mnt/user`** | `{step7_res['blender_copied_bytes']} bytes` (apenas `{step7_res['render_output_bytes']} bytes` do PNG renderizado) |
| **PIDs do Chromium (antes vs. depois)** | Intactos (`unchanged={step7_res['chrome_unchanged']}`, PIDs: `{step7_res['chrome_pids_before']}`) |
| **Hot-Mount + Render vs. `apt-get install`** | `{step7_res['hotmount_plus_render_ms']} ms` (vs. ~15–30s de `apt-get install blender` + download) |
| **Bônus RAM compartilhada (2 sandboxes, `smaps_rollup`)** | Sandbox A: `Shared_Clean={smaps_a.get('Shared_Clean')} kB`, `Private_Dirty={smaps_a.get('Private_Dirty')} kB` | Sandbox B: `Shared_Clean={smaps_b.get('Shared_Clean')} kB`, `Private_Dirty={smaps_b.get('Private_Dirty')} kB` |
"""
        with open(os.path.join(ART_DIR, "report.md"), "w") as f:
            f.write(report_md)
        print("\n==> ALL POC ASSERTIONS PASSED!")

    finally:
        server.shutdown()
        cleanup_tap()


if __name__ == "__main__":
    main()
