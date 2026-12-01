"""Scanning an add-device code: from a picture (a photo, a screenshot) or,
in a browser, from the camera. The QR decoding itself is `qrscan`.

  * `from_picture(bytes)`: PNG is read here (screenshots: no dependency);
    other formats (a camera's JPEG/HEIC) need Pillow, which the phone builds
    include.
  * `from_toga_image(image)`: a photo from Toga's camera.
  * `browser_camera()`: (browser) the camera in an overlay; the browser's own
    BarcodeDetector where it has one, else `qrscan` on frames.
"""

from __future__ import annotations

import struct
import zlib

from . import qrscan

MAX_SIDE = 1000  # pictures are scaled down to this before scanning (pure Python is slow)


class PictureError(ValueError):
    pass


def png_gray(data: bytes) -> tuple[int, int, bytes]:
    """(width, height, gray pixels) of an 8-bit, non-interlaced PNG."""
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise PictureError("not a PNG")
    pos, idat, palette = 8, [], None
    w = h = depth = ctype = interlace = 0
    while pos + 8 <= len(data):
        n, kind = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + n]
        pos += 12 + n
        if kind == b"IHDR":
            w, h, depth, ctype, _, _, interlace = struct.unpack(">IIBBBBB", body)
        elif kind == b"PLTE":
            palette = body
        elif kind == b"IDAT":
            idat.append(body)
        elif kind == b"IEND":
            break
    if depth != 8 or interlace or ctype not in (0, 2, 3, 4, 6):
        raise PictureError("an unusual PNG (take a screenshot instead)")
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[ctype]
    raw = zlib.decompress(b"".join(idat))
    stride = w * channels
    prev = bytearray(stride)
    gray = bytearray(w * h)
    i = 0
    for y in range(h):
        f = raw[i]
        line = bytearray(raw[i + 1:i + 1 + stride])
        i += 1 + stride
        for x in range(stride):
            a = line[x - channels] if x >= channels else 0
            b = prev[x]
            if f == 1:
                line[x] = (line[x] + a) & 255
            elif f == 2:
                line[x] = (line[x] + b) & 255
            elif f == 3:
                line[x] = (line[x] + (a + b) // 2) & 255
            elif f == 4:
                c = prev[x - channels] if x >= channels else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[x] = (line[x] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        prev = line
        row = gray[y * w:(y + 1) * w]
        for x in range(w):
            if ctype in (0, 4):
                row[x] = line[x * channels]
            elif ctype == 3:
                k = line[x] * 3
                r, g, bl = palette[k:k + 3] if palette else (0, 0, 0)
                row[x] = (r * 77 + g * 150 + bl * 29) >> 8
            else:
                o = x * channels
                row[x] = (line[o] * 77 + line[o + 1] * 150 + line[o + 2] * 29) >> 8
        gray[y * w:(y + 1) * w] = row
    return w, h, bytes(gray)


def shrink(w: int, h: int, gray: bytes, side: int = MAX_SIDE) -> tuple[int, int, bytes]:
    """Scaled down (by whole steps, averaging) to at most `side` pixels."""
    step = -(-max(w, h) // side)
    if step <= 1:
        return w, h, gray
    nw, nh = w // step, h // step
    out = bytearray(nw * nh)
    area = step * step
    for y in range(nh):
        for x in range(nw):
            s = 0
            for dy in range(step):
                base = (y * step + dy) * w + x * step
                s += sum(gray[base:base + step])
            out[y * nw + x] = s // area
    return nw, nh, bytes(out)


def _pil_gray(img) -> tuple[int, int, bytes]:
    img = img.convert("L")
    img.thumbnail((MAX_SIDE, MAX_SIDE))
    return img.width, img.height, img.tobytes()


def from_picture(data: bytes) -> str | None:
    """The code in a picture file's bytes, or None if none is found."""
    if data.startswith(b"\x89PNG"):
        try:
            return qrscan.scan(*shrink(*png_gray(data)))
        except PictureError:
            pass
    try:
        import io

        from PIL import Image  # (the phone builds include Pillow)
    except ImportError:
        raise PictureError("this device can't read that kind of picture: use a screenshot (PNG), "
                           "or paste the text") from None
    try:
        return qrscan.scan(*_pil_gray(Image.open(io.BytesIO(data))))
    except OSError:
        raise PictureError("that isn't a picture this device can read") from None


def from_toga_image(image) -> str | None:
    """A photo from Toga's camera."""
    try:
        from PIL import Image
    except ImportError:
        return from_picture(image.data)
    return qrscan.scan(*_pil_gray(image.as_format(Image.Image)))


CAMERA_JS = r"""
(() => {
  // Resolves with the text of the first QR code seen, or null (cancelled).
  // decode(w, h, rgba) is Python's reader, used when there's no BarcodeDetector.
  return async function coulombScan(decode) {
    const box = document.createElement("div");
    box.style.cssText = "position:fixed;inset:0;background:rgba(0,0,0,.85);z-index:99999;display:flex;" +
      "flex-direction:column;align-items:center;justify-content:center;gap:12px;color:#fff;font:16px sans-serif";
    const video = document.createElement("video");
    video.setAttribute("playsinline", ""); video.muted = true;
    video.style.cssText = "max-width:92vw;max-height:70vh;border-radius:8px";
    const note = document.createElement("div");
    note.textContent = "Point the camera at the code on your other device.";
    const cancel = document.createElement("button");
    cancel.textContent = "Cancel"; cancel.style.cssText = "font-size:16px;padding:8px 20px";
    box.append(video, note, cancel); document.body.append(box);
    let stream = null, done = false;
    const finish = (v) => { done = true; if (stream) stream.getTracks().forEach(t => t.stop()); box.remove(); return v; };
    try {
      stream = await navigator.mediaDevices.getUserMedia({video: {facingMode: "environment"}, audio: false});
    } catch (e) {
      finish(null); throw new Error("the camera isn't available: " + e.message);
    }
    video.srcObject = stream; await video.play();
    let detector = null;
    if ("BarcodeDetector" in self) {
      try { if ((await BarcodeDetector.getSupportedFormats()).includes("qr_code"))
        detector = new BarcodeDetector({formats: ["qr_code"]}); } catch (e) {}
    }
    const canvas = document.createElement("canvas");
    const ctx = canvas.getContext("2d", {willReadFrequently: true});
    return await new Promise((resolve) => {
      cancel.onclick = () => resolve(finish(null));
      const tick = async () => {
        if (done) return;
        try {
          if (detector) {
            const found = await detector.detect(video);
            if (found.length) return resolve(finish(found[0].rawValue));
          } else if (video.videoWidth) {
            const k = Math.min(1, 640 / Math.max(video.videoWidth, video.videoHeight));
            canvas.width = Math.round(video.videoWidth * k); canvas.height = Math.round(video.videoHeight * k);
            ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
            const px = ctx.getImageData(0, 0, canvas.width, canvas.height);
            const text = decode(px.width, px.height, px.data);
            if (text) return resolve(finish(text));
          }
        } catch (e) {}
        setTimeout(tick, detector ? 250 : 600);
      };
      tick();
    });
  };
})()
"""


async def browser_camera() -> str | None:  # pragma: no cover -- a browser
    """(Browser.) Scan with the camera; None if cancelled."""
    from pyodide.code import run_js  # type: ignore[import-not-found]
    from pyodide.ffi import create_proxy  # type: ignore[import-not-found]

    def decode(w, h, rgba):
        return qrscan.scan_rgba(int(w), int(h), bytes(rgba.to_py()))

    proxy = create_proxy(decode)
    try:
        return await run_js(CAMERA_JS)(proxy)
    finally:
        proxy.destroy()
