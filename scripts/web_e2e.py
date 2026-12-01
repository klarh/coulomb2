"""Drive the Briefcase web build in a real (headless) browser:
create an identity (passphrase-protected), post while measuring how long
the page's main thread stalls (the client runs in a Web Worker), check the
post landed on the (fake) GitHub; go offline, post (saved locally, shown
as waiting), come back online and see it published; reload, unlock, and
check the device state survived in IndexedDB with no plaintext token in it.

    briefcase build web
    uv run --no-project --with playwright python scripts/web_e2e.py [CHROMIUM]

Serves build/coulomb_app/web/static/www on :8790 and tests/fake_github_server
on :8791 (API at /api, the published branch at /site/).
"""

import json
import re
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


def until(cond, what, info=lambda: "", timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return
        time.sleep(0.1)
    print("INFO:", info())
    raise AssertionError(f"timed out: {what}")


def site(path):
    try:
        return urllib.request.urlopen(f"{FAKE}/site/{path}").read().decode()
    except Exception:  # noqa: BLE001 -- missing page
        return ""


def tiny_png():
    import struct
    import zlib

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 8, 8, 8, 2, 0, 0, 0))
            + chunk(b"tEXt", b"Location\0my house") + chunk(b"IDAT", zlib.compress(b"\x00" + b"\xff\x00\x00" * 8) * 1)
            + chunk(b"IEND", b""))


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
            folder = page.locator("wa-option", has_text="Folder on this device")
            folder.first.wait_for(state="attached", timeout=10_000)  # (options render just after the heading)
            assert folder.count() == 1  # offered at setup
            inputs = page.locator("wa-input")
            for i, v in enumerate(["Alice", f"{FAKE}/site/", "alice/site", "gh-pages", "ghp_T0KEN",
                                   f"{FAKE}/api", "correct horse"]):
                inputs.nth(i).locator("input").fill(v)
            t0 = time.time()
            page.get_by_text("Continue").click()
            try:
                page.get_by_text("Your recovery key").wait_for(timeout=60_000)
            except Exception:
                print("PAGE:", page.locator("body").inner_text()[-800:])
                print("CONSOLE:", "\n".join(logs[-15:])[-3000:])
                raise
            until(lambda: "index.html" in json.load(urllib.request.urlopen(f"{FAKE}/files")), "first publish")
            print(f"created + first publish (in the background): {time.time() - t0:.1f}s; files on GitHub:",
                  len(json.load(urllib.request.urlopen(f"{FAKE}/files"))))
            page.get_by_text("I've written it down").click()
            # text is shown literally: nothing a post (yours or anyone's) contains runs in this page
            page.locator("wa-textarea textarea").first.fill('<img src=x onerror="window.__pwned=1"> not <b>bold</b>')
            page.get_by_text("Post", exact=True).click()
            page.get_by_text('<img src=x onerror="window.__pwned=1"> not <b>bold</b>').wait_for(timeout=30_000)
            assert page.evaluate("() => window.__pwned") is None
            page.locator("wa-textarea textarea").first.fill("hello from the browser #wasm")
            page.evaluate("""() => { window.__gap = 0; let last = performance.now();
                window.__timer = setInterval(() => { const n = performance.now();
                    window.__gap = Math.max(window.__gap, n - last); last = n; }, 10); }""")
            t0 = time.time()
            page.get_by_text("Post", exact=True).click()
            until(lambda: "hello from the browser" in site("index.html"), "post on the site",
                  lambda: (page.locator("body").inner_text()[:600], "\n".join(logs[-15:])[-3000:]))
            page.get_by_text("hello from the browser #wasm").wait_for(timeout=60_000)  # timeline refreshed
            stall = page.evaluate("() => { clearInterval(window.__timer); return window.__gap; }")
            print(f"post published: {time.time() - t0:.1f}s; tag page:",
                  "hello from the browser" in site("tag/wasm.html"), f"; longest main-thread stall {stall:.0f} ms")
            assert stall < 250, stall
            page.get_by_text("Published", exact=True).wait_for(timeout=30_000)

            # messages: a sync publishes this device's message keys (X25519 and ML-KEM-768 keys made
            # by the pure-Python code under Pyodide); the Messages tab renders, with its Groups section
            def devkeys_published():
                for path in json.loads(urllib.request.urlopen(f"{FAKE}/files").read()):
                    if not path.endswith(".html") and b"coulomb.devkeys@1" in urllib.request.urlopen(
                            f"{FAKE}/site/{path}").read():
                        return True
                return False

            t0 = time.time()
            page.get_by_text("Refresh", exact=True).click()
            until(devkeys_published, "message keys published after a sync",
                  lambda: (page.locator("body").inner_text()[:600], "\n".join(logs[-15:])[-3000:]), timeout=180)
            print(f"message keys published {time.time() - t0:.1f}s after Refresh")
            page.get_by_text("Messages", exact=True).first.click()
            page.get_by_text("Follow someone first (under People).").wait_for(timeout=30_000)
            page.get_by_text("No groups yet.", exact=False).wait_for(timeout=30_000)  # the Groups section
            page.get_by_text("Home", exact=True).first.click()
            page.locator("wa-textarea textarea").first.wait_for(timeout=30_000)

            # offline: the post is saved and shown at once, and published when the network is back
            page.context.set_offline(True)
            page.locator("wa-textarea textarea").first.fill("written offline")
            page.get_by_text("Post", exact=True).click()
            page.get_by_text("written offline").wait_for(timeout=30_000)
            page.get_by_text("(offline)", exact=False).wait_for(timeout=30_000)
            assert "written offline" not in site("index.html")
            print("offline:", page.get_by_text("(offline)", exact=False).inner_text())
            t0 = time.time()
            page.context.set_offline(False)  # fires "online": the flusher goes at once, not at its next retry
            until(lambda: "written offline" in site("index.html"), "offline post published after reconnecting")
            page.get_by_text("Published", exact=True).wait_for(timeout=30_000)
            print(f"back online: published {time.time() - t0:.1f}s after reconnecting")
            secrets_on_disk = page.evaluate("""async () => {
                const dbs = await indexedDB.databases(); let found = false, n = 0;
                for (const {name} of dbs) {
                  const db = await new Promise(r => { const q = indexedDB.open(name); q.onsuccess = () => r(q.result); });
                  for (const store of db.objectStoreNames) {
                    const all = await new Promise(r => { const q = db.transaction(store).objectStore(store).getAll();
                                                         q.onsuccess = () => r(q.result); });
                    for (const v of all) { n++; const c = v && v.contents;
                      if (c && new TextDecoder("latin1").decode(c).includes("ghp_T0KEN")) found = true; }
                  }
                }
                return [found, n]; }""")
            print("IndexedDB entries:", secrets_on_disk[1], "; plaintext token found:", secrets_on_disk[0])
            assert secrets_on_disk[1] > 0 and not secrets_on_disk[0]
            page.reload()
            page.get_by_text("Welcome back").wait_for(timeout=120_000)
            page.locator("wa-input input").first.fill("wrong horse")
            page.get_by_text("Unlock", exact=True).click()
            page.get_by_text("Unlocking failed: wrong passphrase").wait_for(timeout=60_000)
            page.locator("wa-input input").first.fill("correct horse")
            page.get_by_text("Unlock", exact=True).click()
            page.get_by_text("hello from the browser #wasm").wait_for(timeout=120_000)
            print("after reload: locked, wrong passphrase refused, unlocked; timeline restored from IndexedDB")

            # a name that's markup is shown literally everywhere, buttons included ("replying to <name>")
            evil = '<img src=x onerror="window.__pwned=2">'
            page.get_by_text("You", exact=True).first.click()
            page.get_by_text("Save profile").wait_for(timeout=30_000)
            page.locator("wa-input input").first.fill(evil)
            page.get_by_text("Save profile").click()
            page.get_by_text("Saved. Your site updates", exact=False).wait_for(timeout=30_000)
            page.get_by_text("Home", exact=True).first.click()
            page.get_by_text("Timeline").wait_for(timeout=30_000)

            # a post with an image: picked in the browser, stripped, stored as our own blob, published
            with page.expect_file_chooser() as fc:
                page.get_by_text("Add images", exact=True).click()
            fc.value.set_files(files=[{"name": "dot.png", "mimeType": "image/png", "buffer": tiny_png()}])
            page.locator(".c-pic img").first.wait_for(timeout=30_000)  # the preview
            page.locator("wa-input input").last.fill("a red dot")  # the image's alt text
            page.locator("wa-textarea textarea").first.fill("with a picture")
            page.get_by_text("Post", exact=True).click()
            page.locator('img[alt="a red dot"]').first.wait_for(timeout=30_000)
            until(lambda: "with a picture" in site("index.html"), "image post published")
            post_page = next(p for p in json.load(urllib.request.urlopen(f"{FAKE}/files"))
                             if p.startswith("post/") and "with a picture" in site(p))
            blob = re.search(r'src="\.\./(coulomb/o/[^"]+)"', site(post_page)).group(1)
            raw = urllib.request.urlopen(f"{FAKE}/site/{blob}").read()
            assert raw.startswith(b"\x89PNG") and b"my house" not in raw
            print("image post: shown in the app, published as", blob[:20] + "…", "without its text chunk")

            # like, then reply on the post's page (the app's view of post/<id>.html)
            page.locator("wa-button", has_text="Like").first.click()
            page.locator("wa-button", has_text="Liked 1").first.wait_for(timeout=30_000)
            page.locator("wa-button", has_text="Reply").first.click()
            page.get_by_text("← Back").wait_for(timeout=30_000)
            page.locator("wa-textarea textarea").first.fill("replying in the browser")
            page.locator('wa-button[variant="brand"]', has_text="Reply").click()  # the reply box's button
            page.get_by_text("Replies (1)").wait_for(timeout=30_000)
            until(lambda: "replying in the browser" in site(post_page), "reply on the post's page")
            page.locator("wa-button", has_text=evil).first.wait_for(timeout=30_000)  # "replying to <name>"
            assert page.evaluate("() => window.__pwned") is None
            print("liked, and replied on the post's page; published; a markup name stays text")
            page.get_by_text("← Back").click()

            # a folder on this computer: the picker is stubbed with a folder in the origin-private file
            # system (a real directory handle: stored in IndexedDB, written from the worker)
            page.evaluate("""async () => {
                const root = await navigator.storage.getDirectory();
                const d = await root.getDirectoryHandle("mysite", {create: true});
                const w = await (await d.getFileHandle("index.html", {create: true})).createWritable();
                await w.write("hand-made"); await w.close();
                window.showDirectoryPicker = async () => d; }""")
            page.get_by_text("Publish", exact=True).first.click()
            page.get_by_text("Add a destination", exact=True).wait_for(timeout=30_000)
            page.evaluate("""() => { const s = [...document.querySelectorAll("wa-select")].pop();
                s.value = "2"; s.dispatchEvent(new Event("change")); }""")
            page.get_by_text("Choose folder…").click()
            page.get_by_text("already has files (index.html)", exact=False).wait_for(timeout=30_000)
            sw = page.locator("wa-switch", has_text="Use it even if it already has files")
            sw.locator("[part~=control]").click()
            page.get_by_text("Add", exact=True).click()

            def opfs(path):
                return page.evaluate("""async (path) => { let d = await (await navigator.storage.getDirectory())
                    .getDirectoryHandle("mysite"); const parts = path.split("/"); const name = parts.pop();
                    try { for (const p of parts) d = await d.getDirectoryHandle(p);
                          return await (await (await d.getFileHandle(name)).getFile()).text(); }
                    catch (e) { return null; } }""", path)

            until(lambda: "replying in the browser" in (opfs("index.html") or ""), "site copied into the folder",
                  lambda: (page.locator("body").inner_text()[-600:], "\n".join(logs[-10:])[-2000:]))
            mark = json.loads(opfs(".coulomb-site.json"))
            backed_up = page.evaluate("""async () => { const d = await (await (await navigator.storage
                .getDirectory()).getDirectoryHandle("mysite")).getDirectoryHandle(".coulomb-backup");
                for await (const [stamp, s] of d.entries()) return await (await (await s.getFileHandle("index.html"))
                    .getFile()).text(); }""")
            print("folder:", "claimed by", mark["identity"][:16] + "…", "; hand-made index.html backed up:",
                  backed_up == "hand-made")
            assert backed_up == "hand-made"
            assert not [e for e in errors if "PythonError" in e], errors
            browser.close()
        print("OK")
    finally:
        for pr in procs:
            pr.terminate()


if __name__ == "__main__":
    main()
