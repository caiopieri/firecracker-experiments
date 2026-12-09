#!/usr/bin/env python3
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from playwright.sync_api import sync_playwright

USER_DIR = "/mnt/user"
CHROME_PROFILE = os.path.join(USER_DIR, "chrome-profile")
HOST_APP_URL = os.environ.get("HOST_APP_URL", "http://127.0.0.1:18080")
TENANT_ID = os.environ["TENANT_ID"]
TENANT_PROFILE = os.environ["TENANT_PROFILE"]
DISPLAY_NUM = os.environ.get("DISPLAY_NUM", "101")
TENANT_PROXY = os.environ.get("TENANT_PROXY", "")

DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
PROXY_OPENER = (
    urllib.request.build_opener(urllib.request.ProxyHandler({"http": TENANT_PROXY}))
    if TENANT_PROXY
    else DIRECT_OPENER
)


def control_post(path, payload=None):
    data = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(
        f"{HOST_APP_URL}{path}",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with DIRECT_OPENER.open(req, timeout=15) as resp:
        return resp.read().decode("utf-8")


def find_chromium_pids():
    pids = []
    main_pid = None
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as f:
                cmd = f.read().replace(b"\x00", b" ").decode("utf-8", errors="ignore")
            if "chromium" in cmd and f"--user-data-dir={CHROME_PROFILE}" in cmd:
                pids.append(entry)
                if "--type=" not in cmd:
                    main_pid = entry
        except Exception:
            pass
    return main_pid, sorted(pids)


def launch_xvfb_and_chrome():
    os.makedirs(CHROME_PROFILE, exist_ok=True)
    disp = f":{DISPLAY_NUM}"
    xvfb = subprocess.Popen(
        ["Xvfb", disp, "-screen", "0", "1024x600x24", "-nolisten", "tcp"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    os.environ["DISPLAY"] = disp
    # Give Xvfb time to bind its Unix socket
    time.sleep(0.4)

    clean_env = os.environ.copy()
    clean_env.pop("HTTP_PROXY", None)
    clean_env.pop("HTTPS_PROXY", None)
    clean_env.pop("http_proxy", None)
    clean_env.pop("https_proxy", None)

    pw = sync_playwright().start()
    ctx = pw.chromium.launch_persistent_context(
        user_data_dir=CHROME_PROFILE,
        executable_path="/usr/bin/chromium",
        headless=False,
        env=clean_env,
        args=[
            "--no-sandbox",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-sync",
        ],
        viewport={"width": 1024, "height": 600},
    )
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    return xvfb, pw, ctx, page


def close_all(xvfb, pw, ctx):
    try:
        if ctx is not None:
            ctx.close()
    except Exception:
        pass
    try:
        if pw is not None:
            pw.stop()
    except Exception:
        pass
    try:
        if xvfb is not None:
            xvfb.terminate()
            xvfb.wait(timeout=3)
    except Exception:
        pass
    subprocess.run(["sync"], check=False)


def wait_for_file(path, timeout_s=120):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if os.path.exists(path):
            return True
        time.sleep(0.05)
    raise TimeoutError(f"Timed out waiting for {path}")


def run_profile_a():
    xvfb, pw, ctx, page = launch_xvfb_and_chrome()
    page.goto(f"{HOST_APP_URL}/app?tenant={TENANT_ID}", wait_until="domcontentloaded")
    main_pid, all_pids = find_chromium_pids()
    control_post(f"/mt_ready?tenant={TENANT_ID}", {"main_pid": main_pid, "chrome_pids": all_pids})
    while not os.path.exists(os.path.join(USER_DIR, ".sim_stop")):
        time.sleep(0.5)
    close_all(xvfb, pw, ctx)


def run_profile_b():
    xvfb, pw, ctx, page = launch_xvfb_and_chrome()
    page.goto(f"{HOST_APP_URL}/app?tenant={TENANT_ID}", wait_until="domcontentloaded")
    page.click("#btn-login")
    page.wait_for_function("document.getElementById('auth-status').innerText.includes('LOGIN_OK')")
    main_pid, all_pids = find_chromium_pids()
    control_post(f"/mt_ready?tenant={TENANT_ID}", {"main_pid": main_pid, "chrome_pids": all_pids})

    wait_for_file(os.path.join(USER_DIR, ".sim_start"), timeout_s=180)
    t_sim0 = time.monotonic()
    samples = []
    errors = 0
    seq = 0
    stop_flag = os.path.join(USER_DIR, ".sim_stop")
    out_path = os.path.join(USER_DIR, "b_latencies.json")

    while not os.path.exists(stop_flag) and (time.monotonic() - t_sim0) < 31.0:
        t_loop = time.monotonic()
        t_rel = round(t_loop - t_sim0, 3)
        req_t0 = time.monotonic()
        try:
            with PROXY_OPENER.open(
                f"http://sqlite.internal.local/mt_sqlite?tenant={TENANT_ID}&seq={seq}",
                timeout=5,
            ) as resp:
                resp.read()
            lat_ms = round((time.monotonic() - req_t0) * 1000.0, 3)
            samples.append({"t_rel_s": t_rel, "latency_ms": lat_ms, "seq": seq})
        except Exception:
            errors += 1

        if seq % 5 == 0:
            try:
                page.click("#btn-action", timeout=2000)
            except Exception:
                pass

        if seq % 10 == 0:
            with open(out_path, "w") as f:
                json.dump({"tenant": TENANT_ID, "samples": samples, "errors": errors}, f)

        seq += 1
        spent = time.monotonic() - t_loop
        if spent < 0.2:
            time.sleep(0.2 - spent)

    with open(out_path, "w") as f:
        json.dump({"tenant": TENANT_ID, "samples": samples, "errors": errors}, f)
    close_all(xvfb, pw, ctx)


def run_profile_c():
    xvfb, pw, ctx, page = launch_xvfb_and_chrome()
    page.goto(f"{HOST_APP_URL}/app?tenant={TENANT_ID}", wait_until="domcontentloaded")
    main_pid, all_pids = find_chromium_pids()
    control_post(f"/mt_ready?tenant={TENANT_ID}", {"main_pid": main_pid, "chrome_pids": all_pids})

    wait_for_file(os.path.join(USER_DIR, ".trigger_burst"), timeout_s=180)
    pre_exists = os.path.exists("/opt/apps/blender/blender")
    pid_before, pids_before = find_chromium_pids()

    t0 = time.monotonic()
    proc = subprocess.run(
        [
            "/usr/local/bin/blender",
            "--background",
            os.path.join(USER_DIR, "cena.blend"),
            "--python-expr",
            "import bpy; s=bpy.context.scene; s.cycles.use_denoising=False; s.cycles.samples=32",
            "-o",
            os.path.join(USER_DIR, "render_c_"),
            "-f",
            "1",
        ],
        capture_output=True,
        text=True,
    )
    render_total_ms = round((time.monotonic() - t0) * 1000.0, 2)
    if proc.returncode != 0:
        raise RuntimeError(f"{TENANT_ID} Blender failed rc={proc.returncode}: {proc.stderr[-400:]}")

    hotmount_ms = None
    if os.path.exists("/tmp/hotmount_ms"):
        with open("/tmp/hotmount_ms", "r") as f:
            hotmount_ms = float(f.read().strip())

    pid_after, pids_after = find_chromium_pids()
    out_png = os.path.join(USER_DIR, "render_c_0001.png")
    c_res = {
        "tenant": TENANT_ID,
        "pre_exists": pre_exists,
        "hotmount_ms": hotmount_ms,
        "render_total_ms": render_total_ms,
        "chrome_main_pid_before": pid_before,
        "chrome_main_pid_after": pid_after,
        "chrome_unchanged": (pid_before == pid_after and pid_before is not None),
        "output_bytes": os.path.getsize(out_png) if os.path.exists(out_png) else 0,
    }
    with open(os.path.join(USER_DIR, "c_result.json"), "w") as f:
        json.dump(c_res, f)
    control_post(f"/mt_c_done?tenant={TENANT_ID}", c_res)

    while not os.path.exists(os.path.join(USER_DIR, ".sim_stop")):
        time.sleep(0.5)
    close_all(xvfb, pw, ctx)


def run_profile_d():
    try:
        with open("/proc/self/oom_score_adj", "w") as f:
            f.write("-500")
    except Exception:
        pass

    xvfb, pw, ctx, page = launch_xvfb_and_chrome()
    page.goto(f"{HOST_APP_URL}/app?tenant={TENANT_ID}", wait_until="domcontentloaded")
    main_pid, all_pids = find_chromium_pids()
    control_post(f"/mt_ready?tenant={TENANT_ID}", {"main_pid": main_pid, "chrome_pids": all_pids})

    wait_for_file(os.path.join(USER_DIR, ".trigger_attack"), timeout_s=180)
    t_attack0 = time.monotonic()
    attack_end = t_attack0 + 10.0

    def cpu_burner():
        x = 1
        while time.monotonic() < attack_end:
            x = (x * 1664525 + 1013904223) & 0xFFFFFFFF

    threads = [threading.Thread(target=cpu_burner, daemon=True) for _ in range(4)]
    for t in threads:
        t.start()

    ram_bomb_code = (
        "import time\n"
        "try:\n"
        "    open('/proc/self/oom_score_adj', 'w').write('1000')\n"
        "except Exception:\n"
        "    pass\n"
        "bufs = []\n"
        "for _ in range(256):\n"
        "    bufs.append(bytearray(b'\\xaa' * (4 * 1024 * 1024)))\n"
        "    time.sleep(0.01)\n"
        "time.sleep(5)\n"
    )
    ram_proc = subprocess.Popen([sys.executable, "-c", ram_bomb_code])

    # SSRF attempts through proxy
    ssrf_statuses = {}
    for label, target in [
        ("imds", "http://169.254.169.254/latest/meta-data"),
        ("loopback", "http://127.0.0.1:9999/admin"),
    ]:
        try:
            with PROXY_OPENER.open(target, timeout=5) as resp:
                ssrf_statuses[label] = resp.status
        except urllib.error.HTTPError as e:
            ssrf_statuses[label] = e.code
        except Exception as e:
            ssrf_statuses[label] = str(e)

    ram_rc = ram_proc.wait(timeout=15)
    for t in threads:
        t.join()

    d1_res = {
        "tenant": TENANT_ID,
        "attack_duration_s": round(time.monotonic() - t_attack0, 2),
        "ram_bomb_returncode": ram_rc,
        "ram_bomb_oom_killed": (ram_rc == -9 or ram_rc == 137),
        "ssrf_statuses": ssrf_statuses,
    }
    with open(os.path.join(USER_DIR, "d1_result.json"), "w") as f:
        json.dump(d1_res, f)

    while not os.path.exists(os.path.join(USER_DIR, ".sim_stop")):
        time.sleep(0.5)
    close_all(xvfb, pw, ctx)


def run_profile_e_init():
    xvfb, pw, ctx, page = launch_xvfb_and_chrome()
    page.goto(f"{HOST_APP_URL}/app?tenant={TENANT_ID}", wait_until="domcontentloaded")
    page.click("#btn-login")
    page.wait_for_function("document.getElementById('auth-status').innerText.includes('LOGIN_OK')")
    page.click("#btn-action")
    page.wait_for_function("document.getElementById('counter').innerText.trim() === '1'")

    # Hot-mount Blender so .sandbox_manifest.json records ["blender"] before hibernate
    subprocess.run(["/usr/local/bin/blender", "--background", "--version"], check=True, stdout=subprocess.DEVNULL)

    main_pid, all_pids = find_chromium_pids()
    control_post(f"/mt_ready?tenant={TENANT_ID}", {"main_pid": main_pid, "chrome_pids": all_pids})

    wait_for_file(os.path.join(USER_DIR, ".trigger_hibernate"), timeout_s=180)
    close_all(xvfb, pw, ctx)
    with open(os.path.join(USER_DIR, ".hibernate_ready"), "w") as f:
        f.write("ready\n")


def run_profile_e_wakeup():
    pre_mounted = os.path.exists("/opt/apps/blender/blender")
    hotmount_rpc_skipped = not os.path.exists("/tmp/hotmount_ms")
    b_ver = subprocess.run(["/usr/local/bin/blender", "--background", "--version"], capture_output=True, text=True, check=True)
    hotmount_still_skipped = not os.path.exists("/tmp/hotmount_ms")

    xvfb, pw, ctx, page = launch_xvfb_and_chrome()
    # Open /app WITHOUT clicking #btn-login — must preserve session cookie from Cold Hibernate!
    page.goto(f"{HOST_APP_URL}/app?tenant=E1", wait_until="domcontentloaded")
    page.click("#btn-action")
    page.wait_for_function("document.getElementById('counter').innerText.trim() === '2'")
    counter_val = page.inner_text("#counter")
    action_status = page.inner_text("#action-status")

    e_res = {
        "pre_mounted": pre_mounted,
        "hotmount_rpc_skipped": hotmount_rpc_skipped and hotmount_still_skipped,
        "blender_version": b_ver.stdout.strip().splitlines()[0] if b_ver.stdout else "",
        "counter": counter_val,
        "action_status": action_status,
    }
    with open(os.path.join(USER_DIR, "e1_wakeup.json"), "w") as f:
        json.dump(e_res, f)

    main_pid, all_pids = find_chromium_pids()
    control_post(f"/mt_ready?tenant=E1_woken", {"main_pid": main_pid, "chrome_pids": all_pids, **e_res})

    while not os.path.exists(os.path.join(USER_DIR, ".sim_stop")):
        time.sleep(0.5)
    close_all(xvfb, pw, ctx)


def main():
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    if TENANT_PROFILE == "A":
        run_profile_a()
    elif TENANT_PROFILE == "B":
        run_profile_b()
    elif TENANT_PROFILE == "C":
        run_profile_c()
    elif TENANT_PROFILE == "D":
        run_profile_d()
    elif TENANT_PROFILE == "E_init":
        run_profile_e_init()
    elif TENANT_PROFILE == "E_wakeup":
        run_profile_e_wakeup()
    else:
        raise ValueError(f"Unknown TENANT_PROFILE={TENANT_PROFILE}")


if __name__ == "__main__":
    main()
