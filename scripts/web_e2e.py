"""Drive the Briefcase web build in a real (headless) browser:
create an identity, post, check the post landed on the (fake) GitHub, reload,
and check the device state survived in IndexedDB.

    briefcase build web
    uv run --no-project --with playwright python scripts/web_e2e.py [CHROMIUM]

Serves build/coulomb_app/web/static/www on :8790 and tests/fake_github_server
on :8791 (API at /api, the published branch at /site/).
"""

import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
WWW = ROOT / "build/coulomb_app/web/static/www"
FAKE = "http://127.0.0.1:8791"


def wait_http(url):
    for _ in range(200):
        try:
            urllib.request.urlopen(url, timeout=1)
            return
        except Exception:  # noqa: BLE001 -- polling until it answers
            time.sleep(0.05)
    raise RuntimeError(f"{url} didn't come up")


def site(path):
    try:
        return urllib.request.urlopen(f"{FAKE}/site/{path}").read().decode()
    except Exception:  # noqa: BLE001 -- missing page
        return ""


def main():
    chromium = sys.argv[1] if len(sys.argv) > 1 else "/usr/bin/chromium"
    procs = [subprocess.Popen([sys.executable, "-m", "http.server", "8790", "-b", "127.0.0.1"], cwd=WWW,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL),
             subprocess.Popen([sys.executable, "-m", "tests.fake_github_server", "8791"], cwd=ROOT)]
    try:
        wait_http("http://127.0.0.1:8790/")
        wait_http(f"{FAKE}/files")
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=chromium)
            page = browser.new_page()
            errors = []
            logs = []
            page.on("console", lambda m: (logs.append(m.text), errors.append(m.text) if "Error" in m.text else None))
            page.goto("http://127.0.0.1:8790/")
            page.get_by_text("Welcome to Coulomb").wait_for(timeout=120_000)
            inputs = page.locator("wa-input")
            for i, v in enumerate(["Alice", f"{FAKE}/site/", "alice/site", "gh-pages", "t0ken", f"{FAKE}/api"]):
                inputs.nth(i).locator("input").fill(v)
            t0 = time.time()
            page.get_by_text("Continue").click()
            try:
                page.get_by_text("Your recovery key").wait_for(timeout=60_000)
            except Exception:
                print("PAGE:", page.locator("body").inner_text()[-800:])
                print("CONSOLE:", "\n".join(logs[-15:])[-3000:])
                raise
            print(f"created + first publish: {time.time() - t0:.1f}s; files on GitHub:",
                  len(json.load(urllib.request.urlopen(f"{FAKE}/files"))))
            page.get_by_text("I saved it").click()
            page.locator("wa-input input").first.fill("hello from the browser #wasm")
            t0 = time.time()
            page.get_by_text("Post", exact=True).click()
            for _ in range(600):
                if "hello from the browser" in site("index.html"):
                    break
                time.sleep(0.1)
            else:
                print("PAGE:", page.locator("body").inner_text()[:600])
                print("CONSOLE:", "\n".join(logs[-15:])[-3000:])
                raise AssertionError("post never reached the site")
            print(f"post published: {time.time() - t0:.1f}s; tag page:",
                  "hello from the browser" in site("tag/wasm.html"))
            page.reload()
            page.get_by_text("hello from the browser #wasm").wait_for(timeout=120_000)
            print("after reload: timeline restored from IndexedDB")
            assert not [e for e in errors if "PythonError" in e], errors
            browser.close()
        print("OK")
    finally:
        for pr in procs:
            pr.terminate()


if __name__ == "__main__":
    main()
