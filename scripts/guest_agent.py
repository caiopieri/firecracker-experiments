#!/usr/bin/env python3
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.request
import websocket

SERVER_URL = "http://172.16.0.1:8080"
USER_DIR = "/mnt/user"
CHROME_PROFILE = os.path.join(USER_DIR, "chrome")


def notify_host(endpoint, payload):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"{SERVER_URL}{endpoint}",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.read().decode("utf-8")


def wait_for_server():
    for _ in range(50):
        try:
            with urllib.request.urlopen(f"{SERVER_URL}/health", timeout=1) as resp:
                if resp.status == 200:
                    return
        except Exception:
            time.sleep(0.1)
    raise RuntimeError("Host web server did not become ready")


def start_xvfb_and_chromium():
    os.makedirs(CHROME_PROFILE, exist_ok=True)
    xvfb = subprocess.Popen(
        ["Xvfb", ":99", "-screen", "0", "1280x720x24", "-nolisten", "tcp"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    time.sleep(0.5)
    env = os.environ.copy()
    env["DISPLAY"] = ":99"
    chrome = subprocess.Popen(
        [
            "chromium",
            "--no-sandbox",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "--no-first-run",
            "--no-default-browser-check",
            f"--user-data-dir={CHROME_PROFILE}",
            "--remote-debugging-port=9222",
            f"{SERVER_URL}/",
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    ws_url = None
    for _ in range(100):
        try:
            with urllib.request.urlopen("http://127.0.0.1:9222/json", timeout=1) as r:
                tabs = json.loads(r.read().decode("utf-8"))
                for t in tabs:
                    if t.get("type") == "page" and "webSocketDebuggerUrl" in t:
                        ws_url = t["webSocketDebuggerUrl"]
                        break
            if ws_url:
                break
        except Exception:
            time.sleep(0.1)
    if not ws_url:
        raise RuntimeError("Chromium CDP endpoint did not start")
    return xvfb, chrome, ws_url


def cdp_eval(ws, expr, msg_id=1):
    ws.send(json.dumps({
        "id": msg_id,
        "method": "Runtime.evaluate",
        "params": {
            "expression": expr,
            "awaitPromise": True,
            "returnByValue": True,
        },
    }))
    while True:
        raw = ws.recv()
        msg = json.loads(raw)
        if msg.get("id") == msg_id:
            return msg.get("result", {}).get("result", {}).get("value")


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def run_active_phase():
    wait_for_server()
    xvfb, chrome, ws_url = start_xvfb_and_chromium()
    ws = websocket.create_connection(ws_url, timeout=15)
    try:
        # Wait for page DOM ready
        time.sleep(0.5)
        login_res = cdp_eval(
            ws,
            "fetch('/login', {method: 'POST', credentials: 'include'}).then(r => r.text())",
            1,
        )
        click_res = cdp_eval(
            ws,
            "document.getElementById('btn-click').click(); "
            "new Promise(res => setTimeout(async () => { "
            "  res(document.getElementById('status').innerText); "
            "}, 300));",
            2,
        )
        print(f"GUEST_ACTIVE login={login_res} click={click_res}")
    finally:
        ws.close()
        chrome.terminate()
        chrome.wait(timeout=5)
        xvfb.terminate()

    # Notify host to burst vCPUs before Blender render
    notify_host("/phase", {"event": "blender_start"})
    t0 = time.monotonic()
    subprocess.run(
        ["blender", "-b", "--factory-startup", "-P", "/opt/render_test.py"],
        check=True,
    )
    render_ms = (time.monotonic() - t0) * 1000.0

    blend_path = os.path.join(USER_DIR, "project.blend")
    render_path = os.path.join(USER_DIR, "render.png")
    # Also create a deterministic ~1MB artifact if blend is smaller
    payload_path = os.path.join(USER_DIR, "project_assets.bin")
    with open(payload_path, "wb") as f:
        f.write(os.urandom(1024 * 1024))

    meta = {
        "event": "active_done",
        "login": login_res,
        "click": click_res,
        "render_ms": round(render_ms, 2),
        "blend_bytes": os.path.getsize(blend_path),
        "blend_sha256": sha256_file(blend_path),
        "render_bytes": os.path.getsize(render_path),
        "assets_sha256": sha256_file(payload_path),
    }
    notify_host("/phase", meta)

    # Stay alive in a controlled CPU-active loop until host pauses/terminates us
    while True:
        _ = sum(i * i for i in range(10000))
        if os.path.exists("/tmp/stop_guest"):
            break
        time.sleep(0.01)


def run_wakeup_phase():
    wait_for_server()
    xvfb, chrome, ws_url = start_xvfb_and_chromium()
    ws = websocket.create_connection(ws_url, timeout=15)
    try:
        time.sleep(0.5)
        # Click WITHOUT calling /login — must reuse persisted Chromium cookies!
        click_res = cdp_eval(
            ws,
            "document.getElementById('btn-click').click(); "
            "new Promise(res => setTimeout(() => { "
            "  res(document.getElementById('status').innerText); "
            "}, 300));",
            1,
        )
        print(f"GUEST_WAKEUP click={click_res}")
    finally:
        ws.close()
        chrome.terminate()
        chrome.wait(timeout=5)
        xvfb.terminate()

    blend_path = os.path.join(USER_DIR, "project.blend")
    render_path = os.path.join(USER_DIR, "render.png")
    payload_path = os.path.join(USER_DIR, "project_assets.bin")

    meta = {
        "event": "wakeup_done",
        "click": click_res,
        "blend_bytes": os.path.getsize(blend_path),
        "blend_sha256": sha256_file(blend_path),
        "render_bytes": os.path.getsize(render_path),
        "assets_sha256": sha256_file(payload_path),
    }
    notify_host("/phase", meta)


if __name__ == "__main__":
    phase = sys.argv[1] if len(sys.argv) > 1 else "active"
    if phase == "active":
        run_active_phase()
    elif phase == "wakeup":
        run_wakeup_phase()
    else:
        raise ValueError(f"Unknown phase: {phase}")
