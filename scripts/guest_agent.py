#!/usr/bin/env python3
import hashlib
import http.server
import json
import os
import subprocess
import time
import urllib.parse
from playwright.sync_api import sync_playwright

SERVER_URL = "http://172.16.0.1:8080"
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

    def launch_chrome(self):
        self.ensure_xvfb()
        os.makedirs(CHROME_PROFILE, exist_ok=True)
        self.pw = sync_playwright().start()
        self.context = self.pw.chromium.launch_persistent_context(
            user_data_dir=CHROME_PROFILE,
            executable_path="/usr/bin/chromium",
            headless=False,
            args=[
                "--no-sandbox",
                "--disable-gpu",
                "--disable-dev-shm-usage",
                "--no-first-run",
                "--no-default-browser-check",
            ],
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
            pids_before = subprocess.check_output(["pgrep", "-f", "/usr/lib/chromium/chromium"], text=True).split()
            pre_exists = os.path.exists("/opt/apps/blender/blender")
            stub_bytes = os.path.getsize("/usr/local/bin/blender")
            du_before = int(subprocess.check_output(["du", "-sb", USER_DIR], text=True).split()[0])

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

            pids_after = subprocess.check_output(["pgrep", "-f", "/usr/lib/chromium/chromium"], text=True).split()
            du_after = int(subprocess.check_output(["du", "-sb", USER_DIR], text=True).split()[0])
            out_png = os.path.join(USER_DIR, "render_hotmount_0001.png")
            out_bytes = os.path.getsize(out_png)
            STATE.close_chrome()

            self.send_json(200, {
                "pre_exists": pre_exists,
                "stub_bytes": stub_bytes,
                "chrome_pids_before": pids_before,
                "chrome_pids_after": pids_after,
                "chrome_unchanged": (pids_before == pids_after and len(pids_before) > 0),
                "hotmount_ms": hotmount_ms,
                "hotmount_plus_render_ms": total_ms,
                "user_dir_delta_bytes": du_after - du_before,
                "render_output_bytes": out_bytes,
                "blender_copied_bytes": max(0, (du_after - du_before) - out_bytes),
            })
            return

        self.send_json(404, {"error": "unknown endpoint"})


if __name__ == "__main__":
    STATE.ensure_xvfb()
    server = http.server.HTTPServer(("0.0.0.0", 9000), ControlHandler)
    print("GUEST_AGENT_READY port=9000", flush=True)
    server.serve_forever()
