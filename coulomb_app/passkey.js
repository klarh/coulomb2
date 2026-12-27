// Passkeys (served at /app/passkey.js; see passkeys.py). Buttons with data-passkey:
//   data-passkey=add     Settings → Sign-in: make one for this account (its label from the
//                        form's "label"), with the PRF secret that opens its key copy
//   data-passkey=login   sign in with one (any of this site's: the browser asks which)
//   data-passkey=controller  (design C.L.6) the secret of one of the form's passkeys
//                        (data-passkey-ids) under a salt of its own, added to the form, which
//                        is then sent: it opens the identity's controller for this one action
// Each asks the server for a one-time challenge, then posts the answer as JSON; the answer
// says where to go. Without WebAuthn the buttons stay hidden (style.css).
"use strict";
(() => {
  if (!window.PublicKeyCredential || !navigator.credentials) return;
  const enc = new TextEncoder();
  const b64u = (buf) => btoa(String.fromCharCode(...new Uint8Array(buf)))
    .replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  const unb64u = (s) => Uint8Array.from(atob(s.replace(/-/g, "+").replace(/_/g, "/")), (c) => c.charCodeAt(0));
  const SALT = enc.encode("coulomb-web/passkey-prf");  // (one for every passkey: the secret is each passkey's own)
  const CONTROLLER = enc.encode("coulomb-web/controller-prf");  // (another secret: sent only with an admin action)

  async function post(path, body) {
    const r = await fetch(path, {method: "POST", headers: {"Content-Type": "application/json"},
                                 body: JSON.stringify(body), credentials: "same-origin"});
    const got = await r.json().catch(() => ({error: "Something went wrong."}));
    if (!r.ok || got.error) throw new Error(got.error || "Something went wrong.");
    return got;
  }

  function prfOf(cred) {
    const ext = cred.getClientExtensionResults ? cred.getClientExtensionResults() : {};
    const first = ext.prf && ext.prf.results && ext.prf.results.first;
    return first ? b64u(first) : "";
  }

  async function add(btn) {
    const form = btn.form, csrf = form.elements.csrf.value;
    const o = await post("/app/passkey/options", {csrf, purpose: "add"});
    const cred = await navigator.credentials.create({publicKey: {
      challenge: unb64u(o.challenge), rp: {id: o.rp_id, name: o.rp_name},
      user: {id: unb64u(o.user_id), name: o.user_name, displayName: o.user_display},
      pubKeyCredParams: [{type: "public-key", alg: -7}, {type: "public-key", alg: -8}, {type: "public-key", alg: -257}],
      authenticatorSelection: {residentKey: "required", userVerification: "preferred"},
      excludeCredentials: o.exclude.map((id) => ({type: "public-key", id: unb64u(id)})),
      attestation: "none", extensions: {prf: {eval: {first: SALT}}}}});
    const r = cred.response;
    let prf = prfOf(cred);
    if (!prf) {  // (some make the secret only when the passkey is used: once more, now)
      try {
        const o2 = await post("/app/passkey/options", {csrf, purpose: "prf"});
        const again = await navigator.credentials.get({publicKey: {
          challenge: unb64u(o2.challenge), rpId: o.rp_id, userVerification: "preferred",
          allowCredentials: [{type: "public-key", id: cred.rawId}], extensions: {prf: {eval: {first: SALT}}}}});
        prf = prfOf(again);
      } catch (e) { /* no PRF: the passkey signs in only where the server stands in */ }
    }
    return post("/app/passkey/add", {csrf, challenge: o.challenge, id: b64u(cred.rawId),
      alg: r.getPublicKeyAlgorithm(), spki: b64u(r.getPublicKey()), client: b64u(r.clientDataJSON),
      auth: b64u(r.getAuthenticatorData()), prf, label: (form.elements.label || {}).value || ""});
  }

  async function login() {
    const o = await post("/app/passkey/options", {purpose: "login"});
    const cred = await navigator.credentials.get({publicKey: {
      challenge: unb64u(o.challenge), rpId: o.rp_id, userVerification: "preferred",
      extensions: {prf: {eval: {first: SALT}}}}});
    const r = cred.response;
    return post("/app/passkey/login", {challenge: o.challenge, id: b64u(cred.rawId),
      user: r.userHandle ? b64u(r.userHandle) : "", client: b64u(r.clientDataJSON),
      auth: b64u(r.authenticatorData), sig: b64u(r.signature), prf: prfOf(cred)});
  }

  async function controller(btn) {
    const form = btn.form, ids = JSON.parse(form.dataset.passkeyIds || "[]");
    const cred = await navigator.credentials.get({publicKey: {
      challenge: crypto.getRandomValues(new Uint8Array(32)), rpId: location.hostname, userVerification: "required",
      allowCredentials: ids.map((id) => ({type: "public-key", id: unb64u(id)})),
      extensions: {prf: {eval: {first: CONTROLLER}}}}});
    const secret = prfOf(cred);
    if (!secret) throw new Error("This passkey can't do that here.");
    for (const [name, value] of [["controller_secret", secret], ["controller_cred", b64u(cred.rawId)]]) {
      const i = form.elements[name] || form.appendChild(Object.assign(document.createElement("input"), {type: "hidden", name}));
      i.value = value;
    }
    form.requestSubmit();
    return null;
  }

  function say(btn, msg) {
    let p = btn.parentNode.querySelector(".passkey-err");
    if (!p) {
      p = document.createElement("p");
      p.className = "passkey-err err";
      btn.parentNode.appendChild(p);
    }
    p.textContent = msg;
  }

  document.documentElement.classList.add("passkeys");  // (the buttons show: style.css)
  document.addEventListener("click", (ev) => {
    const btn = ev.target.closest && ev.target.closest("[data-passkey]");
    if (!btn) return;
    ev.preventDefault();
    if (btn.disabled) return;
    btn.disabled = true;
    const kind = btn.dataset.passkey;
    (kind === "add" ? add(btn) : kind === "controller" ? controller(btn) : login())
      .then((got) => { if (got) location.href = got.go || location.href; })
      .catch((e) => { if (e.name !== "NotAllowedError" && e.name !== "AbortError") say(btn, e.message); })
      .finally(() => { btn.disabled = false; });
  });
})();
