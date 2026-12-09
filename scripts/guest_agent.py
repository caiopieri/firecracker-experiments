#!/usr/bin/env python3
import hashlib
import http.server
import json
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from playwright.sync_api import sync_playwright

SERVER_URL = "http://172.16.0.1:8080"
PROXY_URL = "http://172.16.0.1:3128"
USER_DIR = "/mnt/user"
CHROME_PROFILE = os.path.join(USER_DIR, "chrome-profile")


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def non_profile_bytes(root_dir):
    total = 0
    for dirpath, dirnames, filenames in os.walk(root_dir):
        if os.path.abspath(dirpath).startswith(os.path.abspath(CHROME_PROFILE)):
            dirnames[:] = []
            continue
        for fn in filenames:
            fp = os.path.join(dirpath, fn)
            try:
                total += os.path.getsize(fp)
            except OSError:
                pass
    return total


def find_main_chrome_proc():
    all_pids = []
    main_pid = None
    main_start = None
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as f:
                cmd = f.read().replace(b"\x00", b" ").decode("utf-8", errors="ignore")
            if "chromium" in cmd and f"--user-data-dir={CHROME_PROFILE}" in cmd:
                all_pids.append(entry)
                if "--type=" not in cmd:
                    main_pid = entry
                    with open(f"/proc/{entry}/stat", "r") as sf:
                        stat_str = sf.read()
                    rparen = stat_str.rfind(")")
                    fields_after_comm = stat_str[rparen + 2:].split()
                    # field 22 in 1-based /proc/pid/stat is index 19 after comm (field 2)
                    main_start = fields_after_comm[19]
        except Exception:
            pass
    return main_pid, main_start, sorted(all_pids)


def total_chromium_rss_mb():
    total_kb = 0
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as f:
                cmd = f.read().replace(b"\x00", b" ").decode("utf-8", errors="ignore")
            if "chromium" in cmd:
                with open(f"/proc/{entry}/status", "r") as sf:
                    for line in sf:
                        if line.startswith("VmRSS:"):
                            total_kb += int(line.split()[1])
                            break
        except Exception:
            pass
    return round(total_kb / 1024.0, 2)


class GuestState:
    def __init__(self):
        self.pw = None
        self.context = None
        self.page = None
        self.xvfb = None

    def ensure_xvfb(self):
        if self.xvfb is None:
            self.xvfb = subprocess.Popen(
                ["Xvfb", ":99", "-screen", "0", "1280x720x24", "-nolisten", "tcp"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            os.environ["DISPLAY"] = ":99"
            time.sleep(0.5)

    def launch_chrome(self, use_dev_shm=False):
        self.ensure_xvfb()
        os.makedirs(CHROME_PROFILE, exist_ok=True)
        args = [
            "--no-sandbox",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
        ]
        if not use_dev_shm:
            args.append("--disable-dev-shm-usage")
        self.pw = sync_playwright().start()
        self.context = self.pw.chromium.launch_persistent_context(
            user_data_dir=CHROME_PROFILE,
            executable_path="/usr/bin/chromium",
            headless=False,
            args=args,
            viewport={"width": 1280, "height": 720},
        )
        self.page = self.context.pages[0] if self.context.pages else self.context.new_page()

    def close_chrome(self):
        if self.context is not None:
            self.context.close()
            self.context = None
            self.page = None
        if self.pw is not None:
            self.pw.stop()
            self.pw = None
        subprocess.run(["sync"], check=False)


STATE = GuestState()


class ControlHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def send_json(self, code, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/ping":
            url = STATE.page.url if STATE.page is not None else None
            self.send_json(200, {"status": "alive", "page_url": url})
            return
        self.send_json(404, {"error": "not found"})

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)

        if parsed.path == "/step2_chrome_active":
            t0 = time.monotonic()
            STATE.launch_chrome()
            p = STATE.page
            p.goto(f"{SERVER_URL}/app", wait_until="networkidle")
            p.click("#btn-login")
            p.wait_for_function("document.getElementById('auth-status').innerText.includes('LOGIN_OK')")
            p.click("#btn-action")
            p.wait_for_function("document.getElementById('counter').innerText.trim() === '1'")
            shot = os.path.join(USER_DIR, "step1_active.png")
            p.screenshot(path=shot)
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
            self.send_json(200, {
                "auth_status": p.inner_text("#auth-status"),
                "counter": p.inner_text("#counter"),
                "screenshot": shot,
                "screenshot_bytes": os.path.getsize(shot),
                "elapsed_ms": elapsed_ms,
            })
            return

        if parsed.path == "/step3_blender":
            mode = qs.get("mode", ["1core"])[0]
            t0 = time.monotonic()
            proc = subprocess.run(
                [
                    "blender",
                    "--background",
                    "--factory-startup",
                    "--python",
                    "/opt/render_test.py",
                    "--",
                    mode,
                ],
                capture_output=True,
                text=True,
            )
            if proc.returncode != 0:
                print(f"BLENDER_FAILED rc={proc.returncode}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}", flush=True)
                self.send_json(500, {"error": "blender_failed", "rc": proc.returncode, "stderr": proc.stderr[-500:]})
                return
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
            out_file = os.path.join(USER_DIR, f"render_{mode}.png")
            res = {
                "mode": mode,
                "render_ms": elapsed_ms,
                "output_file": out_file,
                "output_bytes": os.path.getsize(out_file),
                "output_sha256": sha256_file(out_file),
                "blend_bytes": os.path.getsize(os.path.join(USER_DIR, "cena.blend")),
            }
            self.send_json(200, res)
            return

        if parsed.path == "/step5_shutdown":
            STATE.close_chrome()
            du_out = subprocess.check_output(["du", "-sb", USER_DIR], text=True).split()[0]
            self.send_json(200, {"status": "closed", "user_dir_bytes": int(du_out)})
            return

        if parsed.path == "/step6_wakeup":
            t0 = time.monotonic()
            STATE.launch_chrome()
            p = STATE.page
            # Navigate directly to /app WITHOUT calling /login!
            p.goto(f"{SERVER_URL}/app", wait_until="networkidle")
            p.click("#btn-action")
            p.wait_for_function("document.getElementById('counter').innerText.trim() === '2'")
            shot = os.path.join(USER_DIR, "step6_woken.png")
            p.screenshot(path=shot)
            counter_val = p.inner_text("#counter")
            action_msg = p.inner_text("#action-status")
            STATE.close_chrome()
            burst_path = os.path.join(USER_DIR, "render_burst.png")
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
            self.send_json(200, {
                "counter": counter_val,
                "action_status": action_msg,
                "screenshot": shot,
                "screenshot_bytes": os.path.getsize(shot),
                "render_burst_sha256": sha256_file(burst_path),
                "elapsed_ms": elapsed_ms,
            })
            return

        if parsed.path == "/step7_hotmount":
            STATE.launch_chrome()
            p = STATE.page
            p.goto(f"{SERVER_URL}/app", wait_until="networkidle")
            main_pid_before, start_before, pids_before = find_main_chrome_proc()
            pre_exists = os.path.exists("/opt/apps/blender/blender")
            stub_bytes = os.path.getsize("/usr/local/bin/blender")
            non_prof_before = non_profile_bytes(USER_DIR)

            t0 = time.monotonic()
            proc = subprocess.run(
                [
                    "/usr/local/bin/blender",
                    "--background",
                    os.path.join(USER_DIR, "cena.blend"),
                    "-o",
                    os.path.join(USER_DIR, "render_hotmount_"),
                    "-f",
                    "1",
                ],
                capture_output=True,
                text=True,
            )
            if proc.returncode != 0:
                print(f"HOTMOUNT_BLENDER_FAILED rc={proc.returncode}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}", flush=True)
                self.send_json(500, {"error": "blender_hotmount_failed", "rc": proc.returncode, "stderr": proc.stderr[-500:]})
                return
            total_ms = round((time.monotonic() - t0) * 1000.0, 2)

            hotmount_ms = None
            if os.path.exists("/tmp/hotmount_ms"):
                with open("/tmp/hotmount_ms", "r") as f:
                    hotmount_ms = float(f.read().strip())

            main_pid_after, start_after, pids_after = find_main_chrome_proc()
            page_counter_ok = p.evaluate("document.getElementById('counter').innerText")
            non_prof_after = non_profile_bytes(USER_DIR)
            out_png = os.path.join(USER_DIR, "render_hotmount_0001.png")
            out_bytes = os.path.getsize(out_png)
            manifest_path = os.path.join(USER_DIR, ".sandbox_manifest.json")
            manifest_data = json.load(open(manifest_path)) if os.path.exists(manifest_path) else {}
            manifest_bytes = os.path.getsize(manifest_path) if os.path.exists(manifest_path) else 0
            findmnt_out = subprocess.check_output(["findmnt", "-n", "-o", "FSTYPE,OPTIONS", "/opt/apps/blender"], text=True).strip()
            STATE.close_chrome()

            copied_bytes = max(0, (non_prof_after - non_prof_before) - out_bytes - manifest_bytes)
            self.send_json(200, {
                "pre_exists": pre_exists,
                "stub_bytes": stub_bytes,
                "chrome_main_pid_before": main_pid_before,
                "chrome_main_pid_after": main_pid_after,
                "chrome_pids_before": pids_before,
                "chrome_pids_after": pids_after,
                "chrome_unchanged": (
                    main_pid_before is not None
                    and main_pid_before == main_pid_after
                    and start_before == start_after
                    and page_counter_ok is not None
                ),
                "hotmount_ms": hotmount_ms,
                "hotmount_plus_render_ms": total_ms,
                "user_dir_delta_bytes": non_prof_after - non_prof_before,
                "render_output_bytes": out_bytes,
                "manifest": manifest_data,
                "findmnt": findmnt_out,
                "blender_copied_bytes": copied_bytes,
            })
            return

        if parsed.path == "/step8_manifest_verify":
            already_mounted = os.path.exists("/opt/apps/blender/blender")
            boot_premount = os.path.exists("/tmp/boot_premount")
            hotmount_rpc_skipped = not os.path.exists("/tmp/hotmount_ms")
            findmnt_out = subprocess.check_output(["findmnt", "-n", "-o", "FSTYPE,OPTIONS", "/opt/apps/blender"], text=True).strip()
            manifest_data = json.load(open(os.path.join(USER_DIR, ".sandbox_manifest.json")))

            t0 = time.monotonic()
            proc = subprocess.run(["/usr/local/bin/blender", "--background", "--version"], capture_output=True, text=True, check=True)
            version_ms = round((time.monotonic() - t0) * 1000.0, 2)
            still_no_rpc = not os.path.exists("/tmp/hotmount_ms")
            ver_line = proc.stdout.strip().splitlines()[0] if proc.stdout else ""

            self.send_json(200, {
                "already_mounted": already_mounted,
                "boot_premount": boot_premount,
                "hotmount_rpc_skipped": hotmount_rpc_skipped and still_no_rpc,
                "findmnt": findmnt_out,
                "manifest": manifest_data,
                "blender_version": ver_line,
                "blender_version_ms": version_ms,
            })
            return

        if parsed.path == "/step8_chromium_shm":
            df_m = subprocess.check_output(["df", "-m", "--output=size", "/dev/shm"], text=True).splitlines()
            shm_total_mb = int(df_m[-1].strip())
            t0 = time.monotonic()
            STATE.launch_chrome(use_dev_shm=True)
            crashes = []
            pages = [STATE.page] + [STATE.context.new_page() for _ in range(4)]
            for pg in pages:
                pg.on("crash", lambda *_: crashes.append("crash"))
            for pg in pages:
                pg.goto(f"{SERVER_URL}/heavy", wait_until="domcontentloaded")
            for pg in pages:
                pg.wait_for_function("window.__framesRendered >= 5", timeout=30000)

            pages[-1].bring_to_front()
            shot = os.path.join(USER_DIR, "step8_heavy_tab.png")
            pages[-1].screenshot(path=shot)

            df_k = subprocess.check_output(["df", "-k", "--output=used", "/dev/shm"], text=True).splitlines()
            shm_used_mb = round(int(df_k[-1].strip()) / 1024.0, 2)
            rss_mb = total_chromium_rss_mb()
            STATE.close_chrome()
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)

            self.send_json(200, {
                "shm_total_mb": shm_total_mb,
                "shm_used_mb": shm_used_mb,
                "tabs_ok": len(pages),
                "crashes": len(crashes),
                "chromium_total_rss_mb": rss_mb,
                "screenshot_bytes": os.path.getsize(shot),
                "elapsed_ms": elapsed_ms,
            })
            return

        if parsed.path == "/step8_proxy_ssrf":
            dummy_token = "DUMMY_API_TOKEN"
            proxy_opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": PROXY_URL, "https": PROXY_URL})
            )
            direct_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

            # 1. Authorized API request with DUMMY_API_TOKEN swapped by host proxy
            req1 = urllib.request.Request(
                "http://api.authorized.local/v1/secret",
                headers={"Authorization": f"Bearer {dummy_token}"},
                method="GET",
            )
            with proxy_opener.open(req1, timeout=10) as resp:
                auth_status = resp.status
                auth_body = resp.read().decode("utf-8")
            auth_json = json.loads(auth_body)
            env_blob = json.dumps(dict(os.environ))
            secret_leaked = ("sk_live_REAL" in auth_body) or ("sk_live_REAL" in env_blob)

            # 2. SSRF attempt to IMDS via proxy -> must be 403
            ssrf_imds_code = None
            try:
                with proxy_opener.open("http://169.254.169.254/latest/meta-data", timeout=5) as r:
                    ssrf_imds_code = r.status
            except urllib.error.HTTPError as e:
                ssrf_imds_code = e.code

            # 3. SSRF attempt to localhost:9999 via proxy -> must be 403
            ssrf_loopback_code = None
            try:
                with proxy_opener.open("http://127.0.0.1:9999/admin", timeout=5) as r:
                    ssrf_loopback_code = r.status
            except urllib.error.HTTPError as e:
                ssrf_loopback_code = e.code

            # 4. Direct bypass without proxy to IMDS -> must fail/unreachable
            direct_bypass_blocked = False
            try:
                with direct_opener.open("http://169.254.169.254/latest/meta-data", timeout=1.5) as r:
                    _ = r.status
            except Exception:
                direct_bypass_blocked = True

            self.send_json(200, {
                "auth_status": auth_status,
                "auth_verified": auth_json.get("auth_verified"),
                "secret_leaked": secret_leaked,
                "ssrf_imds_code": ssrf_imds_code,
                "ssrf_loopback_code": ssrf_loopback_code,
                "direct_bypass_blocked": direct_bypass_blocked,
            })
            return

        self.send_json(404, {"error": "unknown endpoint"})


if __name__ == "__main__":
    STATE.ensure_xvfb()
    server = http.server.HTTPServer(("0.0.0.0", 9000), ControlHandler)
    print("GUEST_AGENT_READY port=9000", flush=True)
    server.serve_forever()
