"""Scan an add-device code with the camera in the web build: Chromium's fake
camera plays a video of a QR code (turned a little, as held up to a
camera); setup's "Scan the code" must fill in the code. Headless Chromium
on Linux has no BarcodeDetector, so this runs the app's own decoder
(coulomb_app.qrscan) inside the browser.

    briefcase build web
    uv run --no-project --with playwright python scripts/web_scan_e2e.py [CHROMIUM]
"""

import math
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from coulomb_app import qr
from scripts.web_e2e import WWW, wait_http

CODE = "COULOMB-DEVICE:" + "AB23Q7XZ" * 40


def y4m(path: Path, text: str, w=640, h=480, frames=30):
    """A YUV4MPEG2 video of the code, turned 0.15 rad, on a gray background."""
    m = qr.encode(text)
    n, scale = len(m), 4
    side = (n + 8) * scale
    ca, sa = math.cos(0.15), math.sin(0.15)
    y = bytearray(w * h)
    for py in range(h):
        for px in range(w):
            dx, dy = px - w / 2, py - h / 2
            u, v = ca * dx + sa * dy + side / 2, -sa * dx + ca * dy + side / 2
            mx, my = int(u // scale) - 4, int(v // scale) - 4
            inside = 0 <= u < side and 0 <= v < side
            y[py * w + px] = 25 if inside and 0 <= mx < n and 0 <= my < n and m[my][mx] else (235 if inside else 120)
    chroma = bytes([128]) * (w * h // 2)
    with open(path, "wb") as f:
        f.write(f"YUV4MPEG2 W{w} H{h} F10:1 Ip A1:1 C420jpeg\n".encode())
        f.writelines(b"FRAME\n" + bytes(y) + chroma for _ in range(frames))


def main():
    chromium = sys.argv[1] if len(sys.argv) > 1 else "/usr/bin/chromium"
    tmp = Path(tempfile.mkdtemp())
    video = tmp / "code.y4m"
    y4m(video, CODE)
    server = subprocess.Popen([sys.executable, "-m", "http.server", "8792", "-b", "127.0.0.1"], cwd=WWW,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        wait_http("http://127.0.0.1:8792/")
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=chromium, args=[
                "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
                f"--use-file-for-fake-video-capture={video}"])
            page = browser.new_page()
            page.goto("http://127.0.0.1:8792/")
            page.get_by_text("Welcome to Coulomb").wait_for(timeout=120_000)
            page.locator("wa-option", has_text="Join my identity").first.wait_for(state="attached", timeout=10_000)
            page.evaluate("""() => { const s = document.querySelector("wa-select");
                s.value = "1"; s.dispatchEvent(new Event("change")); }""")
            page.get_by_text("Scan the code", exact=True).click()
            t0 = time.time()
            page.get_by_text("Code read", exact=False).wait_for(timeout=120_000)
            value = page.evaluate("""() => [...document.querySelectorAll("wa-textarea")]
                .map(t => t.value).find(v => v && v.startsWith("COULOMB-DEVICE:"))""")
            assert value == CODE, value
            print(f"scanned in the browser in {time.time() - t0:.1f}s")
            browser.close()
    finally:
        server.terminate()
    print("OK")


if __name__ == "__main__":
    main()
