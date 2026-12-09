#!/usr/bin/env python3
import http.client
import http.server
import json
import math
import os
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib.parse

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
ART_DIR = os.path.join(ROOT_DIR, "artifacts")
SIM_DIR = "/tmp/mt_sim"
BASE_RO = os.path.join(SIM_DIR, "base_ro")
BLENDER_RO = os.path.join(SIM_DIR, "blender_ro")
TENANTS_DIR = os.path.join(SIM_DIR, "tenants")
CG_ROOT = "/sys/fs/cgroup/mt_sim"
FAKE_R2_DIR = "/tmp/fake_r2"
HOST_APP_PORT = 18080

TENANT_SPECS = [
    ("A1", "A", 101, 13201),
    ("A2", "A", 102, 13202),
    ("A3", "A", 103, 13203),
    ("A4", "A", 104, 13204),
    ("A5", "A", 105, 13205),
    ("B1", "B", 106, 13206),
    ("B2", "B", 107, 13207),
    ("B3", "B", 108, 13208),
    ("C1", "C", 109, 13209),
    ("C2", "C", 110, 13210),
    ("D1", "D", 111, 13211),
    ("E1", "E_init", 112, 13212),
]


def run_cmd(cmd, check=True):
    return subprocess.run(cmd, check=check, capture_output=True, text=True)


def percentile(sorted_vals, p):
    if not sorted_vals:
        return None
    k = (len(sorted_vals) - 1) * (p / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return round(sorted_vals[int(k)], 3)
    return round(sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f), 3)


def parse_smaps_rollup(pid):
    vals = {"Rss": 0, "Pss": 0, "Shared_Clean": 0, "Private_Dirty": 0}
    try:
        with open(f"/proc/{pid}/smaps_rollup", "r") as f:
            for line in f:
                for key in ("Shared_Clean:", "Private_Dirty:", "Rss:", "Pss:"):
                    if line.startswith(key):
                        vals[key[:-1]] = int(line.split()[1])
    except Exception:
        return None
    return vals


def enable_cgroup_controllers(cg_dir):
    for ctrl in ("+cpu +memory", "+cpu", "+memory"):
        try:
            with open(os.path.join(cg_dir, "cgroup.subtree_control"), "w") as f:
                f.write(ctrl)
            if ctrl == "+cpu +memory":
                break
        except Exception:
            pass


def read_cpu_stat(cg_dir):
    out = {"usage_usec": 0, "nr_throttled": 0, "throttled_usec": 0}
    try:
        with open(os.path.join(cg_dir, "cpu.stat"), "r") as f:
            for line in f:
                parts = line.split()
                if len(parts) == 2 and parts[0] in out:
                    out[parts[0]] = int(parts[1])
    except Exception:
        pass
    return out


def read_memory_current_mb(cg_dir):
    try:
        val = int(open(os.path.join(cg_dir, "memory.current")).read().strip())
        return val / 1024.0 / 1024.0
    except Exception:
        return 0.0


def read_memory_peak_mb(cg_dir):
    for fn in ("memory.peak", "memory.current"):
        p = os.path.join(cg_dir, fn)
        if os.path.exists(p):
            try:
                return round(int(open(p).read().strip()) / 1024.0 / 1024.0, 2)
            except Exception:
                pass
    return 0.0


def read_oom_kills(cg_dir):
    try:
        with open(os.path.join(cg_dir, "memory.events"), "r") as f:
            for line in f:
                parts = line.split()
                if len(parts) == 2 and parts[0] == "oom_kill":
                    return int(parts[1])
    except Exception:
        pass
    return 0


def set_cgroup_file(cg_dir, name, value):
    try:
        with open(os.path.join(cg_dir, name), "w") as f:
            f.write(str(value))
        return True
    except Exception:
        return False


def freeze_cgroup(cg_dir):
    set_cgroup_file(cg_dir, "cgroup.freeze", "1")
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        try:
            events = open(os.path.join(cg_dir, "cgroup.events")).read()
            if "frozen 1" in events:
                return True
        except Exception:
            pass
        time.sleep(0.02)
    return False


def kill_cgroup(cg_dir):
    if not os.path.exists(cg_dir):
        return
    set_cgroup_file(cg_dir, "cgroup.freeze", "0")
    if not set_cgroup_file(cg_dir, "cgroup.kill", "1"):
        try:
            pids = open(os.path.join(cg_dir, "cgroup.procs")).read().split()
            for p in pids:
                try:
                    os.kill(int(p), 9)
                except Exception:
                    pass
        except Exception:
            pass
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        try:
            if not open(os.path.join(cg_dir, "cgroup.procs")).read().strip():
                break
        except Exception:
            break
        time.sleep(0.05)


def get_cgroup_pids(cg_dir):
    try:
        return [int(x) for x in open(os.path.join(cg_dir, "cgroup.procs")).read().split() if x.isdigit()]
    except Exception:
        return []


def read_proc_comm(pid):
    try:
        return open(f"/proc/{pid}/comm").read().strip()
    except Exception:
        return ""


class SimState:
    def __init__(self):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(os.path.join(SIM_DIR, "backend.db"), check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT, seq INTEGER, ts REAL)")
        self.db.commit()
        self.ready_events = {}
        self.ready_meta = {}
        self.counters = {}
        self.c_done_events = {}
        self.c_hotmount_host_ms = {}
        self.tenant_dirs = {}
        self.tenant_cgroups = {}
        self.proxy_stats = {}

    def init_tenant(self, tid):
        self.ready_events[tid] = threading.Event()
        self.c_done_events[tid] = threading.Event()
        self.counters[tid] = 0
        self.proxy_stats[tid] = {"bytes_in": 0, "bytes_out": 0, "requests_ok": 0, "ssrf_blocked": 0}


def make_host_app_handler(state: SimState):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            tid = qs.get("tenant", ["default"])[0]

            if parsed.path == "/app":
                html = f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>Tenant {tid}</title></head>
<body>
  <h1>Tenant {tid}</h1>
  <button id="btn-login" onclick="fetch('/login?tenant={tid}',{{method:'POST',credentials:'include'}}).then(r=>r.text()).then(t=>document.getElementById('auth-status').innerText=t)">Login</button>
  <button id="btn-action" onclick="fetch('/action?tenant={tid}',{{method:'POST',credentials:'include'}}).then(r=>r.text()).then(t=>{{document.getElementById('action-status').innerText=t; const m=t.match(/total=(\\d+)/); if(m) document.getElementById('counter').innerText=m[1];}})">Executar Ação</button>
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

            if parsed.path == "/mt_sqlite":
                seq = int(qs.get("seq", ["0"])[0])
                with state.lock:
                    state.db.execute("INSERT INTO events(tenant, seq, ts) VALUES (?, ?, ?)", (tid, seq, time.time()))
                    state.db.commit()
                    cnt = state.db.execute("SELECT COUNT(*) FROM events WHERE tenant=?", (tid,)).fetchone()[0]
                body = json.dumps({"ok": True, "tenant": tid, "count": cnt}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            tid = qs.get("tenant", ["default"])[0]
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length) if length > 0 else b""

            if parsed.path == "/login":
                self.send_response(200)
                self.send_header("Set-Cookie", f"session_id=ok_{tid}; Path=/; Max-Age=86400; HttpOnly")
                self.end_headers()
                self.wfile.write(b"LOGIN_OK")
                return

            if parsed.path == "/action":
                cookies = self.headers.get("Cookie", "")
                if f"session_id=ok_{tid}" not in cookies:
                    self.send_response(401)
                    self.end_headers()
                    self.wfile.write(b"UNAUTHORIZED")
                    return
                with state.lock:
                    state.counters[tid] = state.counters.get(tid, 0) + 1
                    val = state.counters[tid]
                self.send_response(200)
                self.end_headers()
                self.wfile.write(f"ACTION_OK total={val}".encode("utf-8"))
                return

            if parsed.path == "/mt_ready":
                meta = json.loads(raw_body.decode("utf-8")) if raw_body else {}
                state.ready_meta[tid] = meta
                if tid in state.ready_events:
                    state.ready_events[tid].set()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"OK")
                return

            if parsed.path == "/mt_hotmount":
                t0 = time.monotonic()
                apps_mnt = state.tenant_dirs[tid]["apps_mount"]
                target_b = os.path.join(apps_mnt, "blender")
                os.makedirs(target_b, exist_ok=True)
                run_cmd(["mount", "--bind", BLENDER_RO, target_b])
                run_cmd(["mount", "-o", "remount,ro,bind", target_b])
                state.c_hotmount_host_ms[tid] = round((time.monotonic() - t0) * 1000.0, 2)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"HOTMOUNT_OK")
                return

            if parsed.path == "/mt_c_done":
                cg = state.tenant_cgroups.get(tid)
                if cg:
                    set_cgroup_file(cg, "cpu.max", "25000 100000")
                    freeze_cgroup(cg)
                if tid in state.c_done_events:
                    state.c_done_events[tid].set()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"OK")
                return

            self.send_response(404)
            self.end_headers()

    return Handler


def make_tenant_proxy_handler(state: SimState, tid: str):
    class ProxyHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _handle(self, method):
            parsed = urllib.parse.urlparse(self.path)
            host = (parsed.hostname or "").lower()
            req_bytes = len(self.path) + sum(len(k) + len(v) for k, v in self.headers.items())

            if host != "sqlite.internal.local":
                err = json.dumps({"error": "SSRF_BLOCKED", "tenant": tid, "target": self.path}).encode("utf-8")
                with state.lock:
                    st = state.proxy_stats[tid]
                    st["bytes_in"] += req_bytes
                    st["bytes_out"] += len(err)
                    st["ssrf_blocked"] += 1
                self.send_response(403)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return

            target_path = parsed.path or "/"
            if parsed.query:
                target_path += f"?{parsed.query}"
            conn = http.client.HTTPConnection("127.0.0.1", HOST_APP_PORT, timeout=5)
            conn.request(method, target_path)
            resp = conn.getresponse()
            body = resp.read()
            conn.close()

            with state.lock:
                st = state.proxy_stats[tid]
                st["bytes_in"] += req_bytes
                st["bytes_out"] += len(body)
                st["requests_ok"] += 1

            self.send_response(resp.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self._handle("GET")

        def do_POST(self):
            self._handle("POST")

    return ProxyHandler


def spawn_tenant_sandbox(
    state: SimState,
    tid: str,
    profile: str,
    display_num: int,
    proxy_port: int,
    cpu_weight: int,
    cpu_max: str,
    mem_max: str = None,
    pre_mount_blender: bool = False,
    reuse_user_dir: str = None,
):
    t_dir = os.path.join(TENANTS_DIR, tid)
    upper = os.path.join(t_dir, "upper")
    work = os.path.join(t_dir, "work")
    merged = os.path.join(t_dir, "merged")
    user_dir = reuse_user_dir or os.path.join(t_dir, "user")
    apps_mount = os.path.join(t_dir, "apps_mount")
    for d in (upper, work, merged, user_dir, os.path.join(apps_mount, "blender")):
        os.makedirs(d, exist_ok=True)

    run_cmd(["mount", "-t", "overlay", "overlay", "-o", f"lowerdir={BASE_RO},upperdir={upper},workdir={work}", merged])
    os.makedirs(os.path.join(merged, "opt/apps"), exist_ok=True)
    run_cmd(["mount", "--bind", apps_mount, apps_mount])
    run_cmd(["mount", "--make-shared", apps_mount])
    run_cmd(["mount", "--bind", apps_mount, os.path.join(merged, "opt/apps")])
    run_cmd(["mount", "--make-slave", os.path.join(merged, "opt/apps")])

    if pre_mount_blender:
        tb = os.path.join(apps_mount, "blender")
        run_cmd(["mount", "--bind", BLENDER_RO, tb])
        run_cmd(["mount", "-o", "remount,ro,bind", tb])

    cg_dir = os.path.join(CG_ROOT, tid)
    os.makedirs(cg_dir, exist_ok=True)
    set_cgroup_file(cg_dir, "cpu.weight", cpu_weight)
    set_cgroup_file(cg_dir, "cpu.max", cpu_max)
    if mem_max is not None:
        set_cgroup_file(cg_dir, "memory.max", mem_max)
        set_cgroup_file(cg_dir, "memory.swap.max", "0")

    state.tenant_dirs[tid] = {
        "t_dir": t_dir,
        "upper": upper,
        "merged": merged,
        "user": user_dir,
        "apps_mount": apps_mount,
    }
    state.tenant_cgroups[tid] = cg_dir

    safe_host = f"sb-{tid.replace('_', '-')}"
    ns_script = os.path.join(t_dir, "ns_setup.sh")
    with open(ns_script, "w") as f:
        f.write(f"""#!/bin/sh
set -e
hostname "{safe_host}"
mkdir -p "{merged}/proc" "{merged}/dev" "{merged}/tmp" "{merged}/run" "{merged}/mnt/user"
mount -t tmpfs -o size=64m,mode=0755 tmpfs "{merged}/dev"
mknod -m 0666 "{merged}/dev/null" c 1 3
mknod -m 0666 "{merged}/dev/zero" c 1 5
mknod -m 0666 "{merged}/dev/full" c 1 7
mknod -m 0666 "{merged}/dev/random" c 1 8
mknod -m 0666 "{merged}/dev/urandom" c 1 9
mknod -m 0666 "{merged}/dev/tty" c 5 0
mkdir -p "{merged}/dev/pts" "{merged}/dev/shm"
mount -t devpts -o newinstance,ptmxmode=0666 devpts "{merged}/dev/pts"
ln -s /dev/pts/ptmx "{merged}/dev/ptmx"
mount -t tmpfs -o size=512m,mode=1777 tmpfs "{merged}/dev/shm"
mount -t tmpfs -o size=512m tmpfs "{merged}/tmp"
mount -t tmpfs tmpfs "{merged}/run"
mount --bind "{user_dir}" "{merged}/mnt/user"
exec chroot "{merged}" /bin/sh -c 'mount -t proc proc /proc && mkdir -p /tmp/home /tmp/xdg-config /tmp/xdg-cache && exec python3 /opt/mt_tenant.py'
""")
    os.chmod(ns_script, 0o755)

    launch_script = os.path.join(t_dir, "launch.sh")
    with open(launch_script, "w") as f:
        f.write(f"""#!/bin/sh
echo $$ > "{cg_dir}/cgroup.procs"
exec unshare --mount --propagation unchanged --uts --pid --fork /bin/sh "{ns_script}"
""")
    os.chmod(launch_script, 0o755)

    env = os.environ.copy()
    env.update({
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": "/tmp/home",
        "TMPDIR": "/tmp",
        "XDG_CONFIG_HOME": "/tmp/xdg-config",
        "XDG_CACHE_HOME": "/tmp/xdg-cache",
        "TENANT_ID": tid,
        "TENANT_PROFILE": profile,
        "DISPLAY_NUM": str(display_num),
        "TENANT_PROXY": f"http://127.0.0.1:{proxy_port}",
        "MT_HOTMOUNT_URL": f"http://127.0.0.1:{HOST_APP_PORT}/mt_hotmount?tenant={tid}&app=blender",
        "HOST_APP_URL": f"http://127.0.0.1:{HOST_APP_PORT}",
    })

    log_f = open(os.path.join(t_dir, "sandbox.log"), "w")
    proc = subprocess.Popen(["/bin/sh", launch_script], env=env, stdout=log_f, stderr=subprocess.STDOUT)
    return proc, log_f


def unmount_tenant(t_info):
    apps_m = t_info["apps_mount"]
    merged = t_info["merged"]
    for path in (
        os.path.join(apps_m, "blender"),
        os.path.join(merged, "opt/apps/blender"),
        os.path.join(merged, "opt/apps"),
        apps_m,
        merged,
    ):
        run_cmd(["umount", "-l", path], check=False)


def main():
    shutil.rmtree(SIM_DIR, ignore_errors=True)
    os.makedirs(BASE_RO, exist_ok=True)
    os.makedirs(BLENDER_RO, exist_ok=True)
    os.makedirs(TENANTS_DIR, exist_ok=True)
    os.makedirs(FAKE_R2_DIR, exist_ok=True)

    run_cmd(["mount", "-o", "loop,ro", os.path.join(ART_DIR, "base-no-blender.ext4"), BASE_RO])
    run_cmd(["mount", "-t", "squashfs", "-o", "loop,ro", os.path.join(ART_DIR, "blender.sqsh"), BLENDER_RO])

    enable_cgroup_controllers("/sys/fs/cgroup")
    os.makedirs(CG_ROOT, exist_ok=True)
    enable_cgroup_controllers(CG_ROOT)

    state = SimState()
    for tid, *_ in TENANT_SPECS:
        state.init_tenant(tid)
    state.init_tenant("E1_woken")

    host_srv = http.server.ThreadingHTTPServer(("127.0.0.1", HOST_APP_PORT), make_host_app_handler(state))
    threading.Thread(target=host_srv.serve_forever, daemon=True).start()

    proxy_servers = []
    for tid, _, _, pport in TENANT_SPECS:
        ps = http.server.ThreadingHTTPServer(("127.0.0.1", pport), make_tenant_proxy_handler(state, tid))
        threading.Thread(target=ps.serve_forever, daemon=True).start()
        proxy_servers.append(ps)

    procs = {}
    logs = {}
    nproc = int(run_cmd(["nproc"]).stdout.strip())
    c_burst_quota = f"{max(1, nproc // 2) * 100000} 100000"

    try:
        print("==> [Etapa 9] Launching 12 multi-tenant sandboxes (OverlayFS + namespaces + cgroups v2)...")
        spec_map = {t[0]: t for t in TENANT_SPECS}
        batches = [
            ["A1", "A2", "A3", "A4"],
            ["A5", "B1", "B2", "B3"],
            ["C1", "C2", "D1", "E1"],
        ]
        for batch in batches:
            for tid in batch:
                _, prof, disp, pport = spec_map[tid]
                if prof == "A":
                    w, q, m = 100, "100000 100000", None
                elif prof == "B":
                    w, q, m = 1000, "100000 100000", None
                elif prof == "C":
                    w, q, m = 100, "50000 100000", None
                elif prof == "D":
                    w, q, m = 10, "50000 100000", str(320 * 1024 * 1024)
                else:
                    w, q, m = 200, "100000 100000", None

                p, lf = spawn_tenant_sandbox(state, tid, prof, disp, pport, w, q, mem_max=m)
                procs[tid] = p
                logs[tid] = lf

                if tid in ("C1", "C2"):
                    shutil.copy2(os.path.join(ART_DIR, "cena.blend"), os.path.join(state.tenant_dirs[tid]["user"], "cena.blend"))

            for tid in batch:
                if not state.ready_events[tid].wait(timeout=90):
                    raise RuntimeError(f"Tenant {tid} failed to report ready in time")
                if spec_map[tid][1] == "A":
                    assert freeze_cgroup(state.tenant_cgroups[tid]), f"Failed to freeze {tid}"

        print("==> All 12 sandboxes ready! A1..A5 frozen. Starting 30s multi-tenant simulation...")

        # Baseline snapshots at t = 0
        cpu_t0 = {tid: read_cpu_stat(state.tenant_cgroups[tid]) for tid, *_ in TENANT_SPECS}
        mb_sec = {tid: 0.0 for tid, *_ in TENANT_SPECS}
        mb_sec["E1_woken"] = 0.0
        wall_start = {tid: time.monotonic() for tid, *_ in TENANT_SPECS}
        wall_end = {}
        global_mem_peaks = []
        c_smaps_samples = {"C1": [], "C2": []}

        t_sim0 = time.monotonic()
        stop_samplers = threading.Event()

        def sampler_loop():
            last_t = time.monotonic()
            while not stop_samplers.is_set():
                time.sleep(0.25)
                now = time.monotonic()
                dt = now - last_t
                last_t = now
                total_mem = 0.0
                for tid, cg in list(state.tenant_cgroups.items()):
                    if os.path.exists(cg):
                        m = read_memory_current_mb(cg)
                        mb_sec[tid] = mb_sec.get(tid, 0.0) + m * dt
                        total_mem += m
                global_mem_peaks.append(total_mem)

                # Check concurrent Blender Page Cache sharing when C1 and C2 run together
                c1_b = [p for p in get_cgroup_pids(state.tenant_cgroups["C1"]) if read_proc_comm(p) == "blender.bin"]
                c2_b = [p for p in get_cgroup_pids(state.tenant_cgroups["C2"]) if read_proc_comm(p) == "blender.bin"]
                if c1_b and c2_b:
                    s1 = parse_smaps_rollup(c1_b[0])
                    s2 = parse_smaps_rollup(c2_b[0])
                    if s1 and s2:
                        c_smaps_samples["C1"].append(s1)
                        c_smaps_samples["C2"].append(s2)

        sampler_th = threading.Thread(target=sampler_loop, daemon=True)
        sampler_th.start()

        # Start B1..B3
        for tid in ("B1", "B2", "B3"):
            open(os.path.join(state.tenant_dirs[tid]["user"], ".sim_start"), "w").write("1")

        # Timeline events over 30 seconds
        c_bursted = False
        e1_hibernated = False
        d1_attacked = False
        e1_woken = False
        e1_hibernate_stats = {}
        e1_wakeup_ms = None

        while (time.monotonic() - t_sim0) < 30.0:
            elapsed = time.monotonic() - t_sim0

            if not c_bursted and elapsed >= 5.0:
                print("==> [t=5s] Triggering C1 & C2 live Blender hot-mount + CPU burst...")
                for tid in ("C1", "C2"):
                    set_cgroup_file(state.tenant_cgroups[tid], "cpu.max", c_burst_quota)
                    open(os.path.join(state.tenant_dirs[tid]["user"], ".trigger_burst"), "w").write("1")
                c_bursted = True

            if not e1_hibernated and elapsed >= 8.0:
                print("==> [t=8s] Triggering E1 Cold Hibernate...")
                th_e0 = time.monotonic()
                open(os.path.join(state.tenant_dirs["E1"]["user"], ".trigger_hibernate"), "w").write("1")
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline:
                    if os.path.exists(os.path.join(state.tenant_dirs["E1"]["user"], ".hibernate_ready")):
                        break
                    time.sleep(0.05)
                procs["E1"].wait(timeout=10)
                logs["E1"].close()
                e1_cpu_end = read_cpu_stat(state.tenant_cgroups["E1"])
                e1_mem_peak = read_memory_peak_mb(state.tenant_cgroups["E1"])
                wall_end["E1"] = time.monotonic()
                kill_cgroup(state.tenant_cgroups["E1"])

                e1_arc = os.path.join(FAKE_R2_DIR, "tenant_E1.tar.zst")
                e1_user = state.tenant_dirs["E1"]["user"]
                e1_raw_bytes = int(run_cmd(["du", "-sb", e1_user]).stdout.split()[0])
                run_cmd(["tar", "--zstd", "-cf", e1_arc, "-C", e1_user, "."])
                unmount_tenant(state.tenant_dirs["E1"])
                shutil.rmtree(state.tenant_dirs["E1"]["t_dir"], ignore_errors=True)
                e1_hibernate_stats = {
                    "cpu_stat": e1_cpu_end,
                    "memory_peak_mb": e1_mem_peak,
                    "raw_bytes": e1_raw_bytes,
                    "zstd_bytes": os.path.getsize(e1_arc),
                    "hibernate_ms": round((time.monotonic() - th_e0) * 1000.0, 2),
                }
                e1_hibernated = True

            if not d1_attacked and elapsed >= 10.0:
                print("==> [t=10s] Triggering D1 Noisy Neighbor attack (CPU spin + RAM bomb + SSRF)...")
                open(os.path.join(state.tenant_dirs["D1"]["user"], ".trigger_attack"), "w").write("1")
                d1_attacked = True

            if not e1_woken and elapsed >= 20.0:
                print("==> [t=20s] Waking up E1_woken from Cold Hibernate with manifest auto-premount...")
                tw_e0 = time.monotonic()
                e1_w_user = os.path.join(TENANTS_DIR, "E1_woken", "user")
                os.makedirs(e1_w_user, exist_ok=True)
                run_cmd(["tar", "--zstd", "-xf", os.path.join(FAKE_R2_DIR, "tenant_E1.tar.zst"), "-C", e1_w_user])
                manifest = json.load(open(os.path.join(e1_w_user, ".sandbox_manifest.json")))
                has_blender = "blender" in manifest.get("mounted_apps", [])
                wall_start["E1_woken"] = time.monotonic()
                p, lf = spawn_tenant_sandbox(
                    state, "E1_woken", "E_wakeup", 112, 13212, 200, "100000 100000",
                    pre_mount_blender=has_blender, reuse_user_dir=e1_w_user,
                )
                procs["E1_woken"] = p
                logs["E1_woken"] = lf
                assert state.ready_events["E1_woken"].wait(timeout=30), "E1_woken did not become ready"
                e1_wakeup_ms = round((time.monotonic() - tw_e0) * 1000.0, 2)
                e1_woken = True

            time.sleep(0.1)

        # At t=30s: snapshot A1..A5 and global PSS/RSS BEFORE stopping anything!
        print("==> [t=30s] Capturing final cgroup billing & PSS/RSS snapshots...")
        stop_samplers.set()
        sampler_th.join(timeout=3)

        t_sim_end = time.monotonic()
        total_sim_s = t_sim_end - t_sim0

        a_frozen_details = {}
        global_pss_kb = 0
        global_rss_kb = 0
        active_tids = [t for t, *_ in TENANT_SPECS if t != "E1"] + ["E1_woken"]
        for tid in active_tids:
            cg = state.tenant_cgroups[tid]
            pids = get_cgroup_pids(cg)
            t_pss = 0
            t_rss = 0
            t_sc = 0
            t_pd = 0
            for pid in pids:
                sm = parse_smaps_rollup(pid)
                if sm:
                    t_pss += sm["Pss"]
                    t_rss += sm["Rss"]
                    t_sc += sm["Shared_Clean"]
                    t_pd += sm["Private_Dirty"]
            global_pss_kb += t_pss
            global_rss_kb += t_rss
            if tid.startswith("A"):
                end_stat = read_cpu_stat(cg)
                delta_usec = end_stat["usage_usec"] - cpu_t0[tid]["usage_usec"]
                cpu_pct = round((delta_usec / (total_sim_s * 1_000_000.0 * nproc)) * 100.0, 4)
                a_frozen_details[tid] = {
                    "frozen_usage_delta_usec": delta_usec,
                    "frozen_cpu_percent": cpu_pct,
                    "pss_mb": round(t_pss / 1024.0, 2),
                    "rss_mb": round(t_rss / 1024.0, 2),
                    "shared_clean_mb": round(t_sc / 1024.0, 2),
                    "private_dirty_mb": round(t_pd / 1024.0, 2),
                }

        # Read end cgroup stats for all still-running tenants before stopping
        end_cpu = {}
        end_mem_peak = {}
        end_oom = {}
        for tid in active_tids:
            cg = state.tenant_cgroups[tid]
            end_cpu[tid] = read_cpu_stat(cg)
            end_mem_peak[tid] = read_memory_peak_mb(cg)
            end_oom[tid] = read_oom_kills(cg)
            wall_end[tid] = t_sim_end

        # Signal graceful stop for B/C/D/E1_woken
        for tid in active_tids:
            set_cgroup_file(state.tenant_cgroups[tid], "cgroup.freeze", "0")
            open(os.path.join(state.tenant_dirs[tid]["user"], ".sim_stop"), "w").write("1")

        time.sleep(1.5)
        for tid in active_tids:
            kill_cgroup(state.tenant_cgroups[tid])
            if tid in logs and not logs[tid].closed:
                logs[tid].close()

        # Wait for C1/C2 completion flags if still writing (they finish during 30s)
        c_results = {}
        for tid in ("C1", "C2"):
            c_path = os.path.join(state.tenant_dirs[tid]["user"], "c_result.json")
            c_results[tid] = json.load(open(c_path)) if os.path.exists(c_path) else {}
            c_results[tid]["host_hotmount_ms"] = state.c_hotmount_host_ms.get(tid)

        d1_path = os.path.join(state.tenant_dirs["D1"]["user"], "d1_result.json")
        d1_res = json.load(open(d1_path)) if os.path.exists(d1_path) else {}
        d1_res["cgroup_oom_kills"] = end_oom.get("D1", 0)
        d1_res["cgroup_nr_throttled"] = end_cpu["D1"]["nr_throttled"]

        e1_w_res = state.ready_meta.get("E1_woken", {})

        # Compute B1..B3 latencies before vs during D1 attack
        all_b_samples = []
        b_errors = 0
        for tid in ("B1", "B2", "B3"):
            bp = os.path.join(state.tenant_dirs[tid]["user"], "b_latencies.json")
            if os.path.exists(bp):
                bd = json.load(open(bp))
                all_b_samples.extend(bd.get("samples", []))
                b_errors += bd.get("errors", 0)

        def stats_for_window(lo, hi):
            vals = sorted(s["latency_ms"] for s in all_b_samples if lo <= s["t_rel_s"] < hi)
            return {
                "count": len(vals),
                "p50_ms": percentile(vals, 50),
                "p95_ms": percentile(vals, 95),
                "p99_ms": percentile(vals, 99),
            }

        b_win_0_5 = stats_for_window(0.0, 5.0)
        b_win_5_10 = stats_for_window(5.0, 10.0)
        b_win_before_d1 = stats_for_window(0.0, 10.0)
        b_win_during_d1 = stats_for_window(10.0, 20.0)
        b_win_after_d1 = stats_for_window(20.0, 31.0)
        b_win_all = stats_for_window(0.0, 31.0)

        p99_before = b_win_before_d1["p99_ms"] or 0.001
        p99_during = b_win_during_d1["p99_ms"] or 0.0
        p99_delta_pct = round(((p99_during - p99_before) / p99_before) * 100.0, 2)

        # Measure OverlayFS writable upper dir sizes (CoW disk proof)
        upper_total_mb = 0.0
        for tid in active_tids:
            u_kb = int(run_cmd(["du", "-sk", state.tenant_dirs[tid]["upper"]]).stdout.split()[0])
            upper_total_mb += u_kb / 1024.0
        base_img_mb = int(run_cmd(["du", "-sm", os.path.join(ART_DIR, "base-no-blender.ext4")]).stdout.split()[0])
        blender_raw_mb = json.load(open(os.path.join(ART_DIR, "blender_meta.json")))["raw_bytes"] / 1024.0 / 1024.0
        blender_sqsh_mb = json.load(open(os.path.join(ART_DIR, "blender_meta.json")))["sqsh_bytes"] / 1024.0 / 1024.0

        # Per-tenant metering / billing table
        billing_rows = []
        for tid, prof, _, _ in TENANT_SPECS:
            if tid == "E1":
                delta_us = max(0, e1_hibernate_stats["cpu_stat"]["usage_usec"] - cpu_t0["E1"]["usage_usec"])
                mpeak = e1_hibernate_stats["memory_peak_mb"]
                wall_s = round(wall_end["E1"] - wall_start["E1"], 2)
            else:
                delta_us = max(0, end_cpu[tid]["usage_usec"] - cpu_t0[tid]["usage_usec"])
                mpeak = end_mem_peak[tid]
                wall_s = round(wall_end[tid] - wall_start[tid], 2)
            pst = state.proxy_stats[tid]
            billing_rows.append({
                "tenant": tid,
                "profile": prof,
                "wall_s": wall_s,
                "vcpu_seconds": round(delta_us / 1_000_000.0, 4),
                "memory_peak_mb": mpeak,
                "mb_seconds": round(mb_sec.get(tid, 0.0), 1),
                "proxy_bytes_total": pst["bytes_in"] + pst["bytes_out"],
                "proxy_ok": pst["requests_ok"],
                "ssrf_blocked": pst["ssrf_blocked"],
            })

        # Add E1_woken billing row
        e1w_us = end_cpu["E1_woken"]["usage_usec"]
        billing_rows.append({
            "tenant": "E1_woken",
            "profile": "E_wakeup",
            "wall_s": round(wall_end["E1_woken"] - wall_start["E1_woken"], 2),
            "vcpu_seconds": round(e1w_us / 1_000_000.0, 4),
            "memory_peak_mb": end_mem_peak["E1_woken"],
            "mb_seconds": round(mb_sec.get("E1_woken", 0.0), 1),
            "proxy_bytes_total": 0,
            "proxy_ok": 0,
            "ssrf_blocked": 0,
        })

        # Assertions
        for tid, det in a_frozen_details.items():
            assert det["frozen_usage_delta_usec"] == 0, f"{tid} consumed CPU while frozen: {det}"
        assert b_errors == 0 and b_win_all["count"] > 50, f"B requests failed or too few: errors={b_errors}"
        assert c_results["C1"].get("chrome_unchanged") and c_results["C2"].get("chrome_unchanged")
        assert len(c_smaps_samples["C1"]) > 0 and c_smaps_samples["C1"][0]["Shared_Clean"] > 0
        assert d1_res.get("cgroup_oom_kills", 0) >= 1
        assert d1_res.get("ssrf_statuses", {}).get("imds") == 403
        assert e1_w_res.get("counter") == "2" and e1_w_res.get("pre_mounted")

        mt_results = {
            "isolation": "OverlayFS (CoW) + unshare(mount/uts/pid) + cgroups v2 (cpu + memory + freeze)",
            "duration_s": round(total_sim_s, 2),
            "global_host": {
                "peak_active_cgroup_sum_mb": round(max(global_mem_peaks) if global_mem_peaks else 0.0, 2),
                "t30_pss_total_mb": round(global_pss_kb / 1024.0, 2),
                "t30_rss_unshared_total_mb": round(global_rss_kb / 1024.0, 2),
                "ram_saved_by_page_cache_mb": round((global_rss_kb - global_pss_kb) / 1024.0, 2),
                "disk_with_cow_mb": round(base_img_mb + blender_sqsh_mb + upper_total_mb, 2),
                "disk_without_cow_mb": round(12 * base_img_mb + 3 * blender_raw_mb, 2),
            },
            "profile_a_frozen": a_frozen_details,
            "profile_b_latencies": {
                "total_requests": b_win_all["count"],
                "errors": b_errors,
                "baseline_0_5s": b_win_0_5,
                "c_burst_5_10s": b_win_5_10,
                "before_d1_0_10s": b_win_before_d1,
                "during_d1_10_20s": b_win_during_d1,
                "after_d1_20_30s": b_win_after_d1,
                "overall_0_30s": b_win_all,
                "p99_delta_during_d1_pct": p99_delta_pct,
                "within_15pct_sla": (p99_delta_pct <= 15.0),
            },
            "profile_c_burst": {
                **c_results,
                "concurrent_smaps_c1": c_smaps_samples["C1"][0],
                "concurrent_smaps_c2": c_smaps_samples["C2"][0],
            },
            "profile_d_noisy_neighbor": d1_res,
            "profile_e_hibernate_wakeup": {
                **e1_hibernate_stats,
                "wakeup_total_ms": e1_wakeup_ms,
                **e1_w_res,
            },
            "billing_per_tenant": billing_rows,
        }

        with open(os.path.join(ART_DIR, "multitenant_results.json"), "w") as f:
            json.dump(mt_results, f, indent=2)

        g = mt_results["global_host"]
        c1_sm = c_smaps_samples["C1"][0]
        c2_sm = c_smaps_samples["C2"][0]
        a1_d = a_frozen_details["A1"]

        billing_md = "\n".join(
            f"| **{r['tenant']}** | `{r['profile']}` | `{r['wall_s']} s` | `{r['vcpu_seconds']} s` | `{r['memory_peak_mb']} MB` | `{r['mb_seconds']} MB·s` | `{r['proxy_bytes_total']} B` (`ok={r['proxy_ok']}`, `ssrf403={r['ssrf_blocked']}`) |"
            for r in billing_rows
        )

        mt_md = f"""
### Etapa 9 — Simulação Multi-Tenant Realista (12 Sandboxes Simultâneos por 30s)

- **Camada de isolamento:** `{mt_results['isolation']}`
- **Duração medida:** `{mt_results['duration_s']} s`

#### 1. Uso Global do Host (12 Sandboxes Simultâneos)
| Recurso | Com CoW + Page Cache + Warm Pause | Sem CoW / Sem Compartilhamento | Economia Medida |
| :--- | :--- | :--- | :--- |
| **RAM no Host (`t=30s`)** | **`{g['t30_pss_total_mb']} MB`** (PSS real) • Pico cgroups: `{g['peak_active_cgroup_sum_mb']} MB` | `{g['t30_rss_unshared_total_mb']} MB` (RSS sem Page Cache) | **`{g['ram_saved_by_page_cache_mb']} MB`** economizados em RAM compartilhada |
| **Disco** | **`{g['disk_with_cow_mb']} MB`** (`1` base + `1` SquashFS + `{round(upper_total_mb, 2)} MB` deltas CoW) | `{g['disk_without_cow_mb']} MB` (`12×` base + `3×` Blender bruto) | **`{round(g['disk_without_cow_mb'] - g['disk_with_cow_mb'], 2)} MB`** economizados em disco |

#### 2. Resultados por Perfil (A1–E1)
- **A1–A5 (5 ociosos / Warm Pause):** `0,00%` CPU em todos os 5 (`usage_usec` delta = `0` em 30s); ex. A1: `PSS={a1_d['pss_mb']} MB`, `Shared_Clean={a1_d['shared_clean_mb']} MB`, `Private_Dirty={a1_d['private_dirty_mb']} MB`.
- **C1 & C2 (Burst Blender sob demanda em `t=5s`):**
  - C1: hot-mount `{c_results['C1'].get('hotmount_ms')} ms` (host `{c_results['C1'].get('host_hotmount_ms')} ms`), render `{c_results['C1'].get('render_total_ms')} ms`, Chromium PID intacto (`{c_results['C1'].get('chrome_unchanged')}`).
  - C2: hot-mount `{c_results['C2'].get('hotmount_ms')} ms` (host `{c_results['C2'].get('host_hotmount_ms')} ms`), render `{c_results['C2'].get('render_total_ms')} ms`, Chromium PID intacto (`{c_results['C2'].get('chrome_unchanged')}`).
  - **Compartilhamento de RAM do Blender simultâneo (`smaps_rollup`):** C1 `Shared_Clean={c1_sm['Shared_Clean']} kB` / `Private_Dirty={c1_sm['Private_Dirty']} kB` • C2 `Shared_Clean={c2_sm['Shared_Clean']} kB` / `Private_Dirty={c2_sm['Private_Dirty']} kB`.
- **D1 (Vizinho Barulhento em `t=10s`):** Contido por `cgroups v2`: `oom_kill={d1_res['cgroup_oom_kills']}` (`ram_bomb_rc={d1_res.get('ram_bomb_returncode')}`), `nr_throttled={d1_res['cgroup_nr_throttled']}`, SSRF bloqueado (`IMDS={d1_res.get('ssrf_statuses', {}).get('imds')}`, `Loopback={d1_res.get('ssrf_statuses', {}).get('loopback')}`).
- **E1 (Hibernate `t=8s` → Wake-up `t=20s`):** Hibernado em `{e1_hibernate_stats['hibernate_ms']} ms` (`{round(e1_hibernate_stats['raw_bytes']/1024/1024, 2)} MB` → `{round(e1_hibernate_stats['zstd_bytes']/1024/1024, 2)} MB` `zstd`); acordado em `{e1_wakeup_ms} ms` com `pre_mounted={e1_w_res.get('pre_mounted')}`, `hotmount_rpc_skipped={e1_w_res.get('hotmount_rpc_skipped')}`, `counter={e1_w_res.get('counter')}` (sem relogar) e `{e1_w_res.get('blender_version')}`.

#### 3. Impacto do Vizinho Barulhento (D1) na Latência dos Clientes B1–B3 (SQLite/HTTP a cada 200ms)
| Janela Temporal | Requisições | P50 | P95 | P99 |
| :--- | :--- | :--- | :--- | :--- |
| **Baseline (`0–5s`)** | `{b_win_0_5['count']}` | `{b_win_0_5['p50_ms']} ms` | `{b_win_0_5['p95_ms']} ms` | `{b_win_0_5['p99_ms']} ms` |
| **Burst C1+C2 (`5–10s`)** | `{b_win_5_10['count']}` | `{b_win_5_10['p50_ms']} ms` | `{b_win_5_10['p95_ms']} ms` | `{b_win_5_10['p99_ms']} ms` |
| **Antes do D1 (`0–10s`)** | `{b_win_before_d1['count']}` | `{b_win_before_d1['p50_ms']} ms` | `{b_win_before_d1['p95_ms']} ms` | `{b_win_before_d1['p99_ms']} ms` |
| **Durante ataque D1 (`10–20s`)** | `{b_win_during_d1['count']}` | `{b_win_during_d1['p50_ms']} ms` | `{b_win_during_d1['p95_ms']} ms` | `{b_win_during_d1['p99_ms']} ms` |
| **Pós-ataque + Wake E1 (`20–30s`)** | `{b_win_after_d1['count']}` | `{b_win_after_d1['p50_ms']} ms` | `{b_win_after_d1['p95_ms']} ms` | `{b_win_after_d1['p99_ms']} ms` |
| **Total (`0–30s`, erros={b_errors})** | `{b_win_all['count']}` | `{b_win_all['p50_ms']} ms` | `{b_win_all['p95_ms']} ms` | `{b_win_all['p99_ms']} ms` |

- **Variação P99 (antes vs. durante D1):** `{p99_delta_pct}%` (**SLA <= 15% atendido: `{mt_results['profile_b_latencies']['within_15pct_sla']}`**)

#### 4. Tabela de Metering / Billing Externo por Cliente (`cgroups v2` + Proxy)
| Cliente | Perfil | Tempo Real | vCPU-segundos | Pico RAM | MB-segundos | Tráfego Proxy |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
{billing_md}
"""
        report_path = os.path.join(ART_DIR, "report.md")
        with open(report_path, "a") as f:
            f.write(mt_md)
        print("\n==> ETAPA 9 MULTI-TENANT SIMULATION PASSED!")

    except Exception as exc:
        print(f"\n==> ETAPA 9 FAILED: {exc}", flush=True)
        for tid, info in list(state.tenant_dirs.items()):
            lp = os.path.join(info["t_dir"], "sandbox.log")
            if os.path.exists(lp):
                print(f"--- {tid} sandbox.log ---", flush=True)
                print(open(lp).read()[-1500:], flush=True)
        raise
    finally:
        for tid, cg in list(state.tenant_cgroups.items()):
            kill_cgroup(cg)
        for tid, info in list(state.tenant_dirs.items()):
            unmount_tenant(info)
        for cg in list(state.tenant_cgroups.values()):
            try:
                os.rmdir(cg)
            except Exception:
                pass
        try:
            os.rmdir(CG_ROOT)
        except Exception:
            pass
        run_cmd(["umount", "-l", BLENDER_RO], check=False)
        run_cmd(["umount", "-l", BASE_RO], check=False)
        host_srv.shutdown()
        for ps in proxy_servers:
            ps.shutdown()


if __name__ == "__main__":
    main()
