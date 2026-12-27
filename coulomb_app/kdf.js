// Passwords stay in the browser (served at /app/kdf.js; see secrets.web_keys):
// a form with data-kdf sends keys derived from the password, never the
// password itself. scrypt (RFC 7914) is written out here, its PBKDF2 steps
// done by WebCrypto. Without WebCrypto (or this script) the form sends the
// password and the server derives the same key.
//
//   data-kdf=login    fetch the name's params (POST /app/kdf), send "key"
//   data-kdf=signup   new params (data-kdf-params, a fresh salt): "kdf", "key"
//   data-kdf=change   "old_key" with the current params (data-kdf-current),
//                     "new_key" and "kdf" with new ones
//   data-kdf=open     "old_key" from field "old" with an old account's params
//                     (data-kdf-current: an archive's, coulomb_app.archive)
// The browser key goes to page.js (the browser device, C.L.7) where it's loaded.
"use strict";
(() => {
  if (!window.crypto || !crypto.subtle) return;
  const enc = new TextEncoder();

  async function pbkdf2(pw, salt, len) {
    const k = await crypto.subtle.importKey("raw", pw, "PBKDF2", false, ["deriveBits"]);
    return new Uint8Array(await crypto.subtle.deriveBits({name: "PBKDF2", hash: "SHA-256", salt, iterations: 1},
                                                         k, len * 8));
  }

  const R = (a, b) => (a << b) | (a >>> (32 - b));
  function salsa8(x, t) {
    t.set(x);
    for (let i = 0; i < 8; i += 2) {
      t[4] ^= R(t[0] + t[12], 7); t[8] ^= R(t[4] + t[0], 9); t[12] ^= R(t[8] + t[4], 13); t[0] ^= R(t[12] + t[8], 18);
      t[9] ^= R(t[5] + t[1], 7); t[13] ^= R(t[9] + t[5], 9); t[1] ^= R(t[13] + t[9], 13); t[5] ^= R(t[1] + t[13], 18);
      t[14] ^= R(t[10] + t[6], 7); t[2] ^= R(t[14] + t[10], 9); t[6] ^= R(t[2] + t[14], 13); t[10] ^= R(t[6] + t[2], 18);
      t[3] ^= R(t[15] + t[11], 7); t[7] ^= R(t[3] + t[15], 9); t[11] ^= R(t[7] + t[3], 13); t[15] ^= R(t[11] + t[7], 18);
      t[1] ^= R(t[0] + t[3], 7); t[2] ^= R(t[1] + t[0], 9); t[3] ^= R(t[2] + t[1], 13); t[0] ^= R(t[3] + t[2], 18);
      t[6] ^= R(t[5] + t[4], 7); t[7] ^= R(t[6] + t[5], 9); t[4] ^= R(t[7] + t[6], 13); t[5] ^= R(t[4] + t[7], 18);
      t[11] ^= R(t[10] + t[9], 7); t[8] ^= R(t[11] + t[10], 9); t[9] ^= R(t[8] + t[11], 13); t[10] ^= R(t[9] + t[8], 18);
      t[12] ^= R(t[15] + t[14], 7); t[13] ^= R(t[12] + t[15], 9); t[14] ^= R(t[13] + t[12], 13); t[15] ^= R(t[14] + t[13], 18);
    }
    for (let i = 0; i < 16; i++) x[i] = (x[i] + t[i]) | 0;
  }

  function blockMix(b, y, r, x, t) {
    x.set(b.subarray((2 * r - 1) * 16, 2 * r * 16));
    for (let i = 0; i < 2 * r; i++) {
      for (let k = 0; k < 16; k++) x[k] ^= b[i * 16 + k];
      salsa8(x, t);
      y.set(x, i * 16);
    }
    for (let i = 0; i < r; i++) {
      b.set(y.subarray(2 * i * 16, 2 * i * 16 + 16), i * 16);
      b.set(y.subarray((2 * i + 1) * 16, (2 * i + 1) * 16 + 16), (r + i) * 16);
    }
  }

  async function scrypt(pw, salt, n, r, p, len) {
    const b = await pbkdf2(pw, salt, p * 128 * r);
    const w = 32 * r;
    const X = new Uint32Array(w), Y = new Uint32Array(w), V = new Uint32Array(w * n);
    const x = new Uint32Array(16), t = new Uint32Array(16);
    for (let i = 0; i < p; i++) {
      const o = i * 128 * r;
      for (let k = 0; k < w; k++)
        X[k] = b[o + 4 * k] | (b[o + 4 * k + 1] << 8) | (b[o + 4 * k + 2] << 16) | (b[o + 4 * k + 3] << 24);
      for (let j = 0; j < n; j++) { V.set(X, j * w); blockMix(X, Y, r, x, t); }
      for (let j = 0; j < n; j++) {
        const v = (X[(2 * r - 1) * 16] & (n - 1)) * w;
        for (let k = 0; k < w; k++) X[k] ^= V[v + k];
        blockMix(X, Y, r, x, t);
      }
      for (let k = 0; k < w; k++) {
        b[o + 4 * k] = X[k]; b[o + 4 * k + 1] = X[k] >>> 8; b[o + 4 * k + 2] = X[k] >>> 16; b[o + 4 * k + 3] = X[k] >>> 24;
      }
    }
    return pbkdf2(pw, b, len);
  }

  const hex = (u) => [...u].map((v) => v.toString(16).padStart(2, "0")).join("");
  const unhex = (s) => new Uint8Array(s.match(/../g).map((v) => parseInt(v, 16)));

  async function label(s, what) {
    const k = await crypto.subtle.importKey("raw", s, {name: "HMAC", hash: "SHA-256"}, false, ["sign"]);
    return new Uint8Array(await crypto.subtle.sign("HMAC", k, enc.encode("coulomb-web/v1 " + what)));
  }

  // {server, browser} keys from a password and params (as secrets.web_keys)
  async function webKeys(password, kdf) {
    if (kdf.kdf !== "scrypt") throw new Error("unsupported");
    const s = await scrypt(enc.encode(password), unhex(kdf.salt), kdf.n, kdf.r, kdf.p, 32);
    return {server: await label(s, "server"), browser: await label(s, "browser")};
  }

  const fresh = (params) => ({...params, salt: hex(crypto.getRandomValues(new Uint8Array(16)))});

  // Fill the form with what it sends instead of passwords: {added inputs, fields renamed away}
  async function derive(form, added, hidden) {
    const mode = form.dataset.kdf;
    const put = (name, value) => {
      const i = document.createElement("input");
      i.type = "hidden"; i.name = name; i.value = value;
      form.append(i); added.push(i);
    };
    const swap = async (field, out, kdf) => {
      const el = form.elements[field];
      const k = await webKeys(el.value, kdf);
      put(out, hex(k.server));
      hidden.push([el, el.name]);
      return k;
    };
    const page = window.coulombPage;  // (page.js: the browser device, where the server runs them)
    if (mode === "login") {
      const r = await fetch("/app/kdf", {method: "POST", body: new URLSearchParams({name: form.elements.name.value})});
      const kdf = await r.json();
      if (kdf.kdf !== "password") {  // ("password": from before: sent once)
        const k = await swap("password", "key", kdf);
        const stay = !!(form.elements.remember && form.elements.remember.checked);
        if (page) await page.keep(k.browser, stay).catch(() => {});
      }
    } else if (mode === "signup") {
      const kdf = fresh(JSON.parse(form.dataset.kdfParams));
      const k = await swap("password", "key", kdf);
      if (page) await page.keep(k.browser).catch(() => {});
      put("kdf", JSON.stringify(kdf));
    } else if (mode === "open") {
      const cur = JSON.parse(form.dataset.kdfCurrent);
      if (cur.kdf !== "password") await swap("old", "old_key", cur);
    } else if (mode === "change") {
      const cur = JSON.parse(form.dataset.kdfCurrent);
      if (cur.kdf !== "password") await swap("old", "old_key", cur);
      const kdf = fresh(JSON.parse(form.dataset.kdfParams));
      const k = await swap("new", "new_key", kdf);
      // the browser device's state key, wrapped for the new password too (taken up at its first sign-in)
      if (page) await page.call("stage_rewrap", hex(k.browser)).catch(() => {});
      put("kdf", JSON.stringify(kdf));
    }
    for (const [el] of hidden) el.removeAttribute("name");
  }

  const busy = new WeakSet();
  document.addEventListener("submit", (ev) => {
    const form = ev.target;
    if (!form.hasAttribute || !form.hasAttribute("data-kdf") || form.dataset.derived) return;
    ev.preventDefault();
    ev.stopImmediatePropagation();
    if (busy.has(form)) return;
    busy.add(form);
    form.classList.add("busy");
    const submitter = ev.submitter || undefined, added = [], hidden = [];
    const restore = () => {
      for (const i of added.splice(0)) i.remove();
      for (const [el, name] of hidden.splice(0)) el.setAttribute("name", name);
    };
    derive(form, added, hidden).catch(restore).then(() => {  // (failed: the password goes, as without JS)
      form.dataset.derived = "1";
      try {
        form.requestSubmit(submitter);  // (what's sent is read now: put the form back right after)
      } finally {
        delete form.dataset.derived;
        restore();
        busy.delete(form);
        form.classList.remove("busy");
      }
    });
  }, true);

  window.coulombWebKeys = webKeys;  // (for tests)
})();
