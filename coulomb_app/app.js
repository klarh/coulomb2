// The web front end without page loads (served at /app/app.js; everything
// works without it):
//
// - Links and forms under /app/ fetch the next page and swap in its <main>
//   and header; a form keeps your place on the page, a link goes to the top.
// - A chat page is laid out like an app (the thread scrolls, the box stays at
//   the bottom), opens at the newest message, and swaps only what changed:
//   what you're typing stays. Enter sends (Shift+Enter: a new line; on a
//   touch screen Enter is a new line). What you send shows at once.
// - Reply and Edit fill the box without leaving the page; a message's "…"
//   (a link to its actions' page) opens just the menu under it, and closes
//   when you click elsewhere (or press Escape).
// - Nothing is swapped wholesale on the same page: what's new is merged into
//   what's there (morph), element by element, matched by id where there is
//   one. What you're busy with is left alone: a field you've typed in (its
//   whole form), the one you're in, an open menu or reply box.
// - GET /app/events (a long poll) says when chats or posts changed: an open
//   chat or the list of chats updates itself, the menu's counts everywhere, a
//   thread or the notifications take in what's new, and a feed fetches its new
//   posts and holds them behind "New posts" (so nothing moves while you read).
//   A device code waiting for its device is checked the same way.
//   It also names the server's build: a page drawn by an older one reloads itself
//   when nobody's typing in it (once per build).
// - The menu's tab for the page you're on, tapped again, refreshes it (POST refresh: what's new is
//   fetched, then the page drawn again), and says so while it does; held down (or right-clicked),
//   it says when the account last did (the header's data-synced).
// - A reaction asks for its post only (X-Part: "#p-<id>").
// - On a chat page (and the list), these ask for pieces of the page only
//   (X-Part: "<kind>/<id>|chat,aside,compose", "list|rows"); the server
//   answers with just those (X-Fragment: 1), in the same wrappers, or with
//   the whole page when the request landed elsewhere.
// - Where this browser runs the account's device (page.js), the message pages
//   come from it instead of the server: fetchPage asks it first.
// - Times are the reader's: the browser's zone goes to the server in a cookie
//   (for "Today" and where days begin), and each <time> is written in the
//   browser's own format.
// - What you type in a form is kept (in this tab) until it's sent: a page
//   that changes under it, or a reload, puts it back.
"use strict";
(() => {
  const H = {"X-Requested-With": "fetch"};
  // (the app's folder: /app/ on a server; the static app's own, wherever its files are: static.js)
  const A = window.coulombBase || "/app/";
  const esc = s => s.replace(/[.*+?^${}()|[\]\\/]/g, "\\$&");
  const at = re => new RegExp("^" + esc(A) + re);
  const FULL = at("(login|signup|logout|join/|events)");  // (pages that load the usual way)
  const FEEDS = new Set([A, A + "everyone"]);
  const touch = matchMedia("(pointer: coarse)").matches;
  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => [...r.querySelectorAll(s)];
  const busy = new WeakSet();
  let inflight = 0, stale = false;

  const ours = u => u.origin === location.origin && u.pathname.startsWith(A) && !FULL.test(u.pathname);

  // --- times ----------------------------------------------------------------------------------

  const TZ = "coulomb_tz";
  const tz = (() => { try { return Intl.DateTimeFormat().resolvedOptions().timeZone || ""; } catch { return ""; } })();
  const hadTz = !tz || document.cookie.split("; ").includes(`${TZ}=${encodeURIComponent(tz)}`);
  if (!hadTz) document.cookie = `${TZ}=${encodeURIComponent(tz)}; path=/; max-age=31536000; SameSite=Lax`;
  const FMT = {full: {dateStyle: "medium", timeStyle: "short"}, hm: {timeStyle: "short"}, date: {dateStyle: "medium"}};

  // A post's time, short: "now", "5m", "3h", "2d", then the day ("Dec 28"; another year's with it).
  function shortAgo(d) {
    const s = (Date.now() - d) / 1000;
    if (s < 60) return "now";
    if (s < 3600) return `${Math.floor(s / 60)}m`;
    if (s < 86400) return `${Math.floor(s / 3600)}h`;
    if (s < 7 * 86400) return `${Math.floor(s / 86400)}d`;
    const year = d.getFullYear() === new Date().getFullYear() ? {} : {year: "numeric"};
    return d.toLocaleDateString(undefined, {month: "short", day: "numeric", ...year});
  }
  function localize(root) {
    const all = root.matches && root.matches("time[data-f]") ? [root] : [];
    for (const t of [...all, ...root.querySelectorAll("time[data-f]")]) {
      if (t.dataset.done && t.dataset.f !== "ago") continue;
      const d = new Date(t.getAttribute("datetime"));
      if (isNaN(d)) continue;
      try {
        t.textContent = t.dataset.f === "ago" ? shortAgo(d) : d.toLocaleString(undefined, FMT[t.dataset.f] || FMT.full);
        t.title = d.toLocaleString(undefined, FMT.full);
      } catch { /* (an old browser: the server's text stays) */ }
      t.dataset.done = "1";
    }
  }

  // --- what's typed ----------------------------------------------------------------------------
  //
  // Kept per field (its form's action and hidden context: which post it replies to,
  // which message it edits), in this tab only, until the form is sent.

  const DRAFTS = "coulomb-drafts";
  function drafts() { try { return JSON.parse(sessionStorage.getItem(DRAFTS) || "{}"); } catch { return {}; } }
  function saveDrafts(d) { try { sessionStorage.setItem(DRAFTS, JSON.stringify(d)); } catch { /* (full, or off) */ } }

  function draftKey(el) {
    const f = el.form, action = f && f.getAttribute("action") || "";
    if (!f || (f.getAttribute("method") || "").toLowerCase() !== "post" || !el.name) return null;
    if (!el.matches("textarea, input[type=text], input[type=url], input[type=radio][name=link_as], input:not([type])")
        || el.matches("[data-emoji-search]")) return null;
    if (at("(login|signup|password|devices|passphrase|setup/)").test(action)) return null;
    const ctx = [...f.querySelectorAll("input[type=hidden]")]
      .filter(h => h.name !== "csrf" && h.name !== "back").map(h => `${h.name}=${h.value}`).join("&");
    return `${action}?${ctx}#${el.name}`;
  }

  document.addEventListener("input", ev => {
    const k = draftKey(ev.target);
    if (!k) return;
    const d = drafts(), el = ev.target, v = el.value;
    if (el.type === "radio" ? el.checked && !el.defaultChecked : v.trim() && v !== el.defaultValue) d[k] = v;
    else delete d[k];
    saveDrafts(d);
  });

  // Put what was typed back into the fields under `root` that are as the page made them.
  function restore(root) {
    const d = drafts();
    if (!Object.keys(d).length) return;
    const all = root.matches && root.matches("textarea, input") ? [root] : [];
    for (const el of [...all, ...root.querySelectorAll("textarea, input")]) {
      const k = draftKey(el);
      if (!k || !(k in d)) continue;
      if (el.type === "radio") {  // (the choice made, say a link post's Reply)
        if (el.checked === el.defaultChecked) el.checked = el.value === d[k];
        continue;
      }
      if (el.value !== el.defaultValue) continue;
      el.value = d[k];
      const tick = el.name === "link" && el.form && el.form.querySelector("input[name=link_on]");
      if (tick) tick.checked = true;  // (a link post's address: it's a link post again)
      const box = el.closest("details");
      if (box) box.open = true;  // (a reply box: it's open again, with your words)
    }
  }

  function forget(form) {
    const d = drafts(), out = {};
    for (const el of form.elements) {
      const k = draftKey(el);
      if (k && k in d) { out[k] = d[k]; delete d[k]; }
    }
    saveDrafts(d);
    return out;
  }

  function keep(saved) {
    if (Object.keys(saved).length) saveDrafts({...drafts(), ...saved});
  }

  // --- swapping pages -----------------------------------------------------------------------

  function toast(text, err) {
    let t = $(".toast");
    if (!t) {
      t = document.createElement("div");
      t.className = "toast";
      t.setAttribute("role", "status");
      document.body.append(t);
    }
    t.textContent = text;
    t.classList.toggle("err", !!err);
    t.classList.add("on");
    clearTimeout(t.timer);
    t.timer = setTimeout(() => t.classList.remove("on"), err ? 6000 : 2500);
  }

  // A link or code to pass on: its button copies it (webpage.copyable), and shows it did.
  document.addEventListener("click", async ev => {
    const b = ev.target.closest && ev.target.closest("button[data-copy]");
    const el = b && b.parentElement.firstElementChild;
    if (!el || el === b) return;
    const text = el.tagName === "TEXTAREA" ? el.value : el.tagName === "A" ? el.href : el.textContent;
    try {
      await navigator.clipboard.writeText(text);
    } catch {  // (no clipboard here, as over plain http: copied by selecting it)
      const r = document.createRange();
      if (el.tagName === "TEXTAREA") el.select(); else { r.selectNodeContents(el); getSelection().removeAllRanges(); getSelection().addRange(r); }
      if (!document.execCommand("copy")) { toast("Couldn't copy: it's selected", true); return; }
    }
    const was = b.innerHTML;
    b.innerHTML = DONE_ICON;
    b.classList.add("done");
    toast("Copied");
    setTimeout(() => { b.innerHTML = was; b.classList.remove("done"); }, 1500);
  });
  const DONE_ICON = '<svg class=icon viewBox="0 0 24 24" fill=none stroke=currentColor stroke-width=2 ' +
    'stroke-linecap=round stroke-linejoin=round aria-hidden=true><path d="M5 12.5l4.5 4.5L19 7"/></svg>';

  // The page's .flash, as a toast (so it's seen wherever you are on the page). Returns it.
  function takeFlash(main) {
    const f = $(".flash", main);
    if (!f) return null;
    f.remove();
    const err = f.classList.contains("err");
    toast(f.textContent, err);
    return {text: f.textContent, err};
  }

  function atEnd(el) {
    return el.scrollHeight - el.scrollTop - el.clientHeight < 60;
  }

  function toEnd() {
    const t = $(".chat-main .thread");
    if (t) t.scrollTop = t.scrollHeight;
  }

  // On a phone the keyboard covers the bottom of the page (iOS doesn't make the page
  // smaller for it): a chat fits what's visible, and the site's header steps aside
  // while the keyboard is up. (Not while zoomed in.)
  const vv = window.visualViewport;
  function fit() {
    const b = document.body, on = !!vv && b.classList.contains("chat-app") && Math.abs(vv.scale - 1) < 0.01;
    const t = $(".chat-main .thread"), end = t && atEnd(t);
    b.classList.toggle("fit", on);
    b.classList.toggle("squeezed", on && touch && vv.height < 480);
    if (on) {
      b.style.setProperty("--app-h", vv.height + "px");
      b.style.setProperty("--app-top", vv.offsetTop + "px");
    }
    if (end) toEnd();
  }
  if (vv) {
    vv.addEventListener("resize", fit);
    vv.addEventListener("scroll", fit);
  }

  // After a page is in: the chat layout (when there's a chat), and where to look.
  function settle(hash, stay = false) {
    document.body.classList.toggle("chat-app", !!$(".chat-split"));
    fit();
    const target = hash && hash.length > 1 && document.getElementById(hash.slice(1));
    if (target && target.closest(".thread")) {
      target.scrollIntoView({block: "center"});
      target.classList.add("flash-in");
    } else if (!stay) {
      toEnd();
    }
    if (hash === "#compose") {  // (a chat's, or a post's reply box: Reply)
      const ta = $(".chat-compose textarea") || $("#compose textarea");
      if (ta) ta.focus();
    }
  }

  // --- merging in place ------------------------------------------------------------------------

  // A field that's not as the page made it (typed in, ticked, images chosen).
  function dirty(el) {
    if (el.matches("input[type=file]")) return el.files && el.files.length > 0;
    if (el.matches("input[type=checkbox], input[type=radio]")) return el.checked !== el.defaultChecked;
    if (el.matches("textarea, input:not([type=hidden]):not([type=submit]):not([type=button])"))
      return el.value !== el.defaultValue;
    if (el.matches("select")) {  // (none marked selected: a single choice's default is its first)
      const opts = [...el.options], marked = opts.some(o => o.defaultSelected);
      return opts.some((o, i) => o.selected !== (marked ? o.defaultSelected : !el.multiple && i === 0));
    }
    return false;
  }

  const FIELD = "input, textarea, select";
  // Someone's busy with it: leave it as it is (a form with anything typed, the field in focus, a menu).
  function held(el) {
    if (el.nodeType !== 1) return false;
    if (el.matches(".msg-menu, .zoom")) return true;
    if (el === document.activeElement && el.matches(FIELD)) return true;
    if (el.matches("form")) return [...el.elements].some(dirty);
    return el.matches(FIELD) && dirty(el);
  }

  // Something under it that's held (so it isn't removed with what's no longer there).
  function holds(el) {
    if (el.nodeType !== 1) return false;
    if (held(el)) return true;
    const f = document.activeElement;
    if (f && f !== document.body && el.contains(f) && f.matches(FIELD)) return true;
    return !!el.querySelector(".msg-menu") || [...el.querySelectorAll("form")].some(held);
  }

  function alike(a, b) {
    return a.nodeType === b.nodeType && a.nodeName === b.nodeName && (a.id || "") === (b.id || "");
  }

  // Make `a` (on the page) like `b` (fetched), changing only what differs.
  function morph(a, b) {
    if (a.nodeType !== 1) {
      if (a.nodeValue !== b.nodeValue) a.nodeValue = b.nodeValue;
      return;
    }
    if (held(a)) return;
    const keepOpen = a.matches("details") && a.open;  // (opened by you: stays open)
    for (const {name} of [...a.attributes])
      if (!b.hasAttribute(name) && !(keepOpen && name === "open") && name !== "style") a.removeAttribute(name);
    for (const {name, value} of b.attributes) if (a.getAttribute(name) !== value) a.setAttribute(name, value);
    if (a.matches("textarea")) { a.defaultValue = b.defaultValue; a.value = b.defaultValue; return; }
    if (a.matches("input")) { a.value = b.value; a.checked = b.checked; }
    const ids = new Map();
    for (const n of a.children) if (n.id) ids.set(n.id, n);
    let cur = a.firstChild;
    for (const nb of [...b.childNodes]) {
      let m = null;
      if (nb.nodeType === 1 && nb.id) {
        m = ids.get(nb.id) || null;
        if (m && m.nodeName !== nb.nodeName) m = null;
      } else if (cur && alike(cur, nb)) {
        m = cur;
      }
      if (m) {
        if (m === cur) cur = cur.nextSibling;
        else a.insertBefore(m, cur);
        ids.delete(m.id);
        morph(m, nb);
      } else {
        a.insertBefore(nb, cur);
      }
    }
    while (cur) {  // (what's no longer there, unless you're busy with it)
      const next = cur.nextSibling;
      if (!holds(cur)) cur.remove();
      cur = next;
    }
    for (const [, n] of ids) if (n.parentNode === a && !holds(n)) n.remove();
  }

  // morph, then what the page's script does to what's new: local times, typing kept.
  function merge(a, b) {
    morph(a, b);
    localize(a);
    restore(a);
  }

  function replace(sel, from, to) {
    const a = $(sel, from), b = $(sel, to);
    if (a && b) a.replaceWith(b);
    return !!(a && b);
  }

  function mergeIn(sel, from, to) {
    const a = $(sel, from), b = $(sel, to);
    if (a && b) merge(a, b);
    return !!(a && b);
  }

  // Swap the parts of the same open chat: the thread, its heading, the list
  // beside it, and the box (only when `compose`; what's typed carries over
  // unless the new box has its own text, as when editing).
  function swapChat(oldMain, newMain, compose, carry) {
    const ot = $(".chat-main .thread", oldMain);
    const end = !ot || atEnd(ot), top = ot ? ot.scrollTop : 0;
    const sending = compose ? [] : [...oldMain.querySelectorAll(".thread .msg.pending")];  // (not answered yet)
    mergeIn(".chat-main .thread", oldMain, newMain);
    if (sending.length) {  // (unless the message is in already)
      const t = $(".chat-main .thread");
      const mine = [...t.querySelectorAll(".msg.mine")].slice(-5).map(m => m.textContent);
      t.append(...sending.filter(p => !mine.some(m => m.includes(p.firstChild.textContent))));
    }
    mergeIn(".chat-head", oldMain, newMain);
    mergeIn(".chat-aside .chat-rows", oldMain, newMain);
    if (compose) {
      const typed = $(".chat-compose textarea", oldMain);
      const kept = carry && typed ? typed.value : "";
      if (replace(".compose-wrap", oldMain, newMain)) {
        const ta = $(".chat-compose textarea");
        if (ta && kept && !ta.value) ta.value = kept;
      }
    }
    const nt = $(".chat-main .thread");
    if (nt) {
      if (end) nt.scrollTop = nt.scrollHeight;
      else nt.scrollTop = top;
    }
  }

  function sameChat(doc) {
    const a = $(".chat-main"), b = $(".chat-main", doc);
    return a && b && a.dataset.chat === b.dataset.chat;
  }

  // What to ask for: pieces of this page (or nothing: the whole page).
  function part(pieces) {
    const chat = $(".chat-main");
    if (chat && chat.dataset.chat) return `${chat.dataset.chat}|${pieces}`;
    if (location.pathname === A + "messages" && $(".chat-rows")) return "list|rows";
    return null;
  }

  // Put a fetched page in. how: "nav" (another page: to the top), "form"
  // (after a form: stay where you were), "live" (a change elsewhere: the open
  // chat or the list of chats, and the header), "compose" (reply/edit: the box).
  function swapIn(doc, how, opts = {}) {
    const newMain = $("main", doc), oldMain = $("main");
    if (!newMain || !oldMain || $("head > meta[http-equiv=refresh]", doc)) return false;
    if (opts.fragment) {  // (pieces of this very page)
      const flash = takeFlash(newMain);
      if (opts.card) {  // (one post)
        const b = newMain.querySelector("#" + CSS.escape(opts.card.id));
        if (b) merge(opts.card, b);
        return !!b;
      }
      if (!$(".chat-main")) return mergeIn(".chat-rows", oldMain, newMain);
      const composer = how === "compose" || !!opts.composer;
      const pics = picked.get($("form.chat-compose"));
      swapChat(oldMain, newMain, composer, how === "compose" ? !opts.edit : false);
      const ta = $(".chat-compose textarea");
      if (ta && composer) {
        if (flash && flash.err && opts.sent) ta.value = opts.sent;
        if (flash && flash.err && pics && pics.length && !picked.get(ta.form)) {  // (not sent: still chosen)
          picked.set(ta.form, pics);
          drawPics(ta.form);
        }
        ta.focus();
        ta.setSelectionRange(ta.value.length, ta.value.length);
      }
      return true;
    }
    const newHeader = $("header.site", doc), oldHeader = $("header.site");
    if (newHeader) arrange($("nav.site", newHeader));  // (before it's in: nothing moves)
    if (newHeader && oldHeader) merge(oldHeader, newHeader);
    const newRail = $("nav.rail", doc), oldRail = $("nav.rail");  // (the spaces: which one is on)
    if (newRail && oldRail) merge(oldRail, newRail);
    else if (newRail) document.body.prepend(newRail);
    else if (oldRail) oldRail.remove();
    document.body.classList.toggle("spaces", doc.body.classList.contains("spaces"));
    document.title = doc.title;
    installsAs(doc);
    const flash = takeFlash(newMain);
    if (how === "live") {
      if (sameChat(doc)) swapChat(oldMain, newMain, false);
      else if ($(".chat-main")) { /* (another chat: not this one's) */ }
      else if (mergeIn(".chat-rows", oldMain, newMain)) { /* the list of chats */ }
      else if (isFeed(location.pathname)) feedIn(doc);
      else {
        merge(oldMain, newMain);
        showApp();
      }
      return true;
    }
    if (how === "compose" && sameChat(doc)) {
      swapChat(oldMain, newMain, true, !opts.edit);
      const ta = $(".chat-compose textarea");
      if (ta) { ta.focus(); ta.setSelectionRange(ta.value.length, ta.value.length); }
      return true;
    }
    if (how === "form" && sameChat(doc)) {
      swapChat(oldMain, newMain, opts.composer, !opts.composer);
      if (opts.composer) {
        if (flash && flash.err && opts.sent) $(".chat-compose textarea").value = opts.sent;
        const ta = $(".chat-compose textarea");
        if (ta) ta.focus();
      }
      return true;
    }
    const y = scrollY;
    if (how === "form") {  // (the same page: what's changed, in place)
      merge(oldMain, newMain);
      showApp();  // (merged back to how the server writes them: set up again)
      settle(opts.hash || "", true);
      scrollTo(0, y);
      return true;
    }
    oldMain.replaceWith(newMain);
    fresh = [];
    const np = $(".new-posts");
    if (np) np.remove();
    settle(opts.hash || "");
    if (!opts.hash) scrollTo(0, 0);
    const af = $("main [autofocus]");  // (another page: the browser's own autofocus is only at a load)
    if (af) af.focus({preventScroll: true});
    return true;
  }

  // A reply box opened: what's typed goes in it
  document.addEventListener("toggle", ev => {
    const box = ev.target;
    if (!box.matches || !box.matches("details.reply-box") || !box.open) return;
    const ta = box.querySelector("textarea");
    if (ta) ta.focus({preventScroll: true});
  }, true);

  // Where the thread's oldest shown message is: a chat's parts are asked for
  // from there (X-From), so what was scrolled back to stays.
  function shownFrom() {
    const m = $(".chat-main .thread .page-from");
    return m ? m.dataset.from : "";
  }

  async function fetchPage(url, init, pieces) {
    inflight++;
    try {
      const headers = pieces ? {...H, "X-Part": pieces} : {...H};
      const from = pieces && /\|(.*,)?chat(,|$)/.test(pieces) ? shownFrom() : "";
      if (from) headers["X-From"] = from;
      // (the message pages, where this browser's device draws them: page.js)
      const mine = window.coulombPage && await window.coulombPage.route(url, init, headers);
      if (mine) {
        const doc = new DOMParser().parseFromString(mine.fragment ? `<main>${mine.html}</main>` : mine.html,
                                                    "text/html");
        if (mine.fragment && mine.unread != null) badge(Number(mine.unread));
        return {res: {ok: true, status: 200, url: mine.url}, doc, fragment: mine.fragment};
      }
      const res = await fetch(url, {...init, headers, credentials: "same-origin"});
      const type = res.headers.get("content-type") || "";
      if (!type.startsWith("text/html")) return {res, doc: null, text: await res.text()};
      const fragment = res.headers.get("X-Fragment") === "1";
      const text = await res.text();
      const doc = new DOMParser().parseFromString(fragment ? `<main>${text}</main>` : text, "text/html");
      if (fragment && res.headers.has("X-Unread")) badge(Number(res.headers.get("X-Unread")));
      return {res, doc, fragment};
    } finally {
      inflight--;
    }
  }

  async function go(url, push, how = "nav", opts = {}) {
    let got;
    try {
      got = await fetchPage(url.href, {}, how === "compose" ? part("compose") : null);
    } catch {
      location.href = url.href;
      return;
    }
    const {res, doc, fragment} = got;
    if (!res.ok || !doc || !ours(new URL(res.url)) || !swapIn(doc, how, {hash: url.hash, fragment, ...opts})) {
      location.href = url.href;
      return;
    }
    const at = new URL(res.url);
    at.hash = url.hash;
    if (push) history.pushState(null, "", at.href);
    else history.replaceState(null, "", at.href);
    if (how === "nav") listen.restart();
  }

  // --- links --------------------------------------------------------------------------------

  // A link out of the app (its folder, A: someone's site, mine too when the static app shares its
  // origin, a link post's page, a link in a post) opens in a new tab, so the app stays where it was: those pages have no way back to it. Installed, the
  // platform already opens them in its own browser over the app (a Custom Tab, Safari's view),
  // which a new tab would only swap for the whole browser: left as they are there.
  let newTab = null;
  function outward(root) {
    if (standalone()) return;
    const links = [...(root.matches && root.matches("a[href]") ? [root] : []), ...root.querySelectorAll("a[href]")];
    for (const a of links) {
      if (a.target || a.hasAttribute("download")) continue;
      let u;
      try { u = new URL(a.href, location.href); } catch { continue; }
      if (!/^https?:$/.test(u.protocol) || (u.origin === location.origin && u.pathname.startsWith(A))) continue;
      if (!newTab) {  // (one description for them all, for screen readers)
        newTab = document.createElement("span");
        newTab.id = "new-tab";
        newTab.hidden = true;
        newTab.textContent = "opens in a new tab";
        document.body.append(newTab);
      }
      a.target = "_blank";
      a.relList.add("noopener", "noreferrer");
      a.setAttribute("aria-describedby", ((a.getAttribute("aria-describedby") || "") + " new-tab").trim());
    }
  }

  document.addEventListener("click", ev => {
    if (ev.defaultPrevented || ev.button !== 0 || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return;
    const a = ev.target.closest && ev.target.closest("a[href]");
    if (!a || a.target || a.hasAttribute("download")) return;
    if (a.matches(".thread a.more")) {
      ev.preventDefault();
      openMenu(a);
      return;
    }
    if (a.matches(".chat-main .thread a.earlier")) {
      ev.preventDefault();
      earlier();
      return;
    }
    const u = new URL(a.href, location.href);
    if (!ours(u)) return;
    const here = u.pathname === location.pathname;
    if (a.matches(TAB) && (tabHeld || (here && !u.hash))) {  // (the tab you're on, again: what's new)
      ev.preventDefault();
      if (tabHeld) tabHeld = false; else pull();
      return;
    }
    if (here && u.search === location.search && u.hash) return;  // (a place on this page)
    ev.preventDefault();
    closeMenus(false);  // (what's fetched replaces it)
    if (here && $(".chat-main") && (u.searchParams.has("reply") || u.searchParams.has("edit") ||
                                     u.hash === "#compose")) {
      go(u, false, "compose", {edit: u.searchParams.has("edit")});
    } else {
      go(u, true);
    }
  });

  addEventListener("popstate", () => go(new URL(location.href), false));

  // --- the tab you're on ----------------------------------------------------------------------

  const TAB = "header.app nav.site a[aria-current], nav.rail a.space.on";
  let pulling = false, holding = null, tabHeld = false;

  function ago(ms) {
    const s = Math.round((Date.now() - ms) / 1000);
    return s < 10 ? "just now" : s < 120 ? `${s}s ago` : s < 7200 ? `${Math.round(s / 60)} min ago`
      : `${Math.round(s / 3600)} h ago`;
  }

  function lastSync() {
    tabHeld = true;
    const h = $("header.app"), err = h && h.dataset.syncError, ms = Number(h && h.dataset.synced);
    if (err) toast("Last refresh: " + err, true);
    else toast(ms ? "Updated " + ago(ms) : "Fetching…");
  }

  async function pull() {
    const token = $("input[name=csrf]");
    if (pulling || !token) return;
    pulling = true;
    const note = document.createElement("div");
    note.className = "pulling";
    note.setAttribute("role", "status");
    note.append(document.createElement("span"), "Refreshing…");
    document.body.append(note);
    try {
      const body = new URLSearchParams({csrf: token.value, back: location.pathname + location.search});
      const {res, doc} = await fetchPage(A + "refresh", {method: "POST", body});
      if (!res.ok || !doc || !swapIn(doc, "nav")) { location.reload(); return; }
      fresh = [];  // (what was held back is on the page now)
      const b = $(".new-posts");
      if (b) b.remove();
      scrollTo(0, 0);
    } catch {
      toast("Couldn't reach the server.", true);
    } finally {
      pulling = false;
      note.remove();
    }
  }

  document.addEventListener("pointerdown", ev => {
    clearTimeout(holding);
    tabHeld = false;
    if (ev.button === 0 && ev.target.closest && ev.target.closest(TAB)) holding = setTimeout(lastSync, 500);
  });
  for (const e of ["pointerup", "pointercancel"]) document.addEventListener(e, () => clearTimeout(holding));
  document.addEventListener("contextmenu", ev => {  // (a long press on a phone, a right click)
    if (!ev.target.closest || !ev.target.closest(TAB)) return;
    ev.preventDefault();
    clearTimeout(holding);
    if (!tabHeld) lastSync();
  });

  setInterval(() => { if (!document.hidden) localize(document.body); }, 60000);  // ("5m" stays true)

  // A list narrowed as its field is typed in (New message's To): the rows whose text has it.
  document.addEventListener("input", ev => {
    const f = ev.target;
    if (!f.matches || !f.matches("input[data-filter]")) return;
    const list = $(f.dataset.filter);
    if (!list) return;
    const want = f.value.trim().toLowerCase();
    let shown = 0;
    for (const li of list.children) {
      li.hidden = !!want && !li.textContent.toLowerCase().includes(want);
      if (!li.hidden) shown++;
    }
    const none = list.parentNode.querySelector(".to-none");
    if (none) none.hidden = !(want && !shown);
  });
  document.addEventListener("keydown", ev => {  // (Enter: the one row left, or the first)
    const f = ev.target;
    if (ev.key !== "Enter" || !f.matches || !f.matches("input[data-filter]")) return;
    const first = [...($(f.dataset.filter) || {children: []}).children].find(li => !li.hidden);
    const a = first && first.querySelector("a");
    if (a) { ev.preventDefault(); a.click(); }
  });

  // Home's order menu, a post's ⋯, a post's webmention mark: closed by a click elsewhere, or Escape.
  const MENUS = "details.order[open], details.more[open], details.add-react[open], details.wm-st[open]";
  document.addEventListener("click", ev => {
    for (const d of $$(MENUS)) if (!d.contains(ev.target)) d.open = false;
  });
  document.addEventListener("keydown", ev => {  // (focus back on what opened it, not the page's top)
    if (ev.key !== "Escape") return;
    for (const d of $$(MENUS)) {
      const inside = d.contains(document.activeElement);
      d.open = false;
      if (inside) d.querySelector("summary").focus();
    }
  });
  // a ⋯ near the left edge opens rightwards (else leftwards, off the page)
  document.addEventListener("toggle", ev => {
    const d = ev.target;
    if (!d.matches || !d.matches("details.more") || !d.open) return;
    d.classList.remove("left");
    const m = d.querySelector(".more-menu");
    if (m && m.getBoundingClientRect().left < 0) d.classList.add("left");
  }, true);
  // (page.js: this page again, from the browser's device; what's new, after it syncs)
  window.coulombApp = {redraw: () => go(new URL(location.href), false), refresh: () => refresh(), badge: n => badge(n)};

  // --- older messages -------------------------------------------------------------------------

  // A chat shows a page of its newest messages; scrolled back to the top, the
  // page before it comes in above (where the "Earlier messages" link was),
  // keeping what's in view where it is.
  let loadingOlder = false;
  async function earlier() {
    const t = $(".chat-main .thread"), a = t && $("a.earlier", t);
    if (!a || loadingOlder) return;
    loadingOlder = true;
    try {
      const {res, doc} = await fetchPage(a.href, {}, part("older"));
      const nt = doc && $(".thread", doc);
      if (!res.ok || !nt) { location.href = a.href; return; }
      $$("a.latest", nt).forEach(x => x.remove());
      const old = $(".page-from", t);
      const h = t.scrollHeight, top = t.scrollTop;
      a.replaceWith(...nt.childNodes);
      if (old) old.remove();  // (the oldest shown is the new page's now)
      let prev = null;
      for (const d of $$(".day", t)) {  // (a day the two pages share is labeled once)
        if (prev && prev.textContent === d.textContent) d.remove();
        else prev = d;
      }
      t.scrollTop = top + (t.scrollHeight - h);
    } catch {
      location.href = a.href;
    } finally {
      loadingOlder = false;
    }
  }
  document.addEventListener("scroll", ev => {
    const t = ev.target;
    if (t instanceof Element && t.matches(".chat-main .thread") && t.scrollTop < 300) earlier();
  }, true);

  // --- forms --------------------------------------------------------------------------------

  function pending(form, text) {
    const t = $(".chat-main .thread");
    if (!t) return;
    const empty = $(":scope > p.muted", t);
    if (empty) empty.remove();
    const m = document.createElement("div");
    m.className = "msg mine pending";
    m.textContent = text;
    const meta = document.createElement("div");
    meta.className = "meta";
    meta.textContent = "sending…";
    m.append(meta);
    t.append(m);
    t.scrollTop = t.scrollHeight;
  }

  // What can't be undone (a form's data-confirm) is asked first, in the page (not window.confirm,
  // which stops everything else): the button says what it does again, Cancel has the focus.
  let asking = null;
  function ask(form, submitter) {
    if (!asking) {
      asking = document.createElement("dialog");
      asking.className = "confirm";
      asking.innerHTML = "<form method=dialog><p></p><div class=acts><button value=no class=quiet autofocus>Cancel</button>"
        + "<button value=yes class=danger></button></div></form>";
      document.body.append(asking);
    }
    asking.querySelector("p").textContent = form.dataset.confirm;
    asking.querySelector("button[value=yes]").textContent =
      ((submitter || form.querySelector("button")) || {}).textContent || "OK";
    asking.returnValue = "";
    asking.onclose = () => {
      if (asking.returnValue !== "yes" || !form.isConnected) return;
      form.dataset.asked = "1";
      form.requestSubmit(submitter && submitter.form === form ? submitter : undefined);
    };
    asking.showModal();
  }
  document.addEventListener("submit", ev => {
    const form = ev.target;
    if (!form.dataset || !form.dataset.confirm) return;
    if (form.dataset.asked) { delete form.dataset.asked; return; }
    ev.preventDefault();
    ev.stopImmediatePropagation();
    ask(form, ev.submitter);
  }, true);

  // --- the outbox: posts and messages that haven't reached the server --------------------------
  // A form marked data-outbox (and every reaction) is kept in this browser (IndexedDB, with its images) before it's
  // sent, with an id of its own (client_id: the server does it once, however often it's sent),
  // and taken out once the server has answered. Not sent (offline, the server away or failing):
  // sent again when the connection's back, now and then, and when the app is opened again.
  const me = () => document.body.dataset.me || "";
  const REACTS = at("((messages|rooms|gallery)/)?react$");
  let outboxDb = null;
  function openOutbox() {
    if (!outboxDb) outboxDb = new Promise((ok, no) => {
      const r = indexedDB.open("coulomb-outbox", 1);
      r.onupgradeneeded = () => r.result.createObjectStore("out", {keyPath: "id"});
      r.onsuccess = () => ok(r.result);
      r.onerror = () => no(r.error);
    });
    return outboxDb;
  }
  async function outbox(mode, fn) {
    const db = await openOutbox();
    return new Promise((ok, no) => {
      const tx = db.transaction("out", mode);
      const r = fn(tx.objectStore("out"));
      tx.oncomplete = () => ok(r && r.result);
      tx.onerror = () => no(tx.error);
    });
  }
  const outboxAll = () => outbox("readonly", s => s.getAll()).then(all => all.filter(e => e.me === me()));
  const outboxDrop = id => outbox("readwrite", s => s.delete(id)).catch(() => {});

  async function outboxSave(url, data) {
    if (!me() || !window.indexedDB) return null;
    const id = crypto.randomUUID();
    data.set("client_id", id);
    try {
      await outbox("readwrite", s => s.put({id, me: me(), url, at: Date.now(), fields: [...data.entries()]}));
      return id;
    } catch {
      return null;  // (no room, or private browsing: sent as it is)
    }
  }

  async function outboxShow() {
    let n = 0;
    try { n = me() && window.indexedDB ? (await outboxAll()).length : 0; } catch { /* (none) */ }
    let el = $(".outbox");
    if (!n) { if (el) el.remove(); return; }
    if (!el) {
      el = document.createElement("div");
      el.className = "outbox";
      el.setAttribute("role", "status");
      document.body.append(el);
    }
    el.textContent = `${n} waiting to send`;
  }

  let flushing = false;
  async function outboxFlush() {
    if (flushing || !me() || !window.indexedDB) return;
    flushing = true;
    let sent = 0;
    try {
      const token = $("input[name=csrf]");
      for (const e of (await outboxAll()).sort((a, b) => a.at - b.at)) {
        const body = new FormData();
        for (const [k, v] of e.fields) body.append(k, k === "csrf" && token ? token.value : v);
        let res;
        try {
          res = await fetch(e.url, {method: "POST", body, headers: H, credentials: "same-origin"});
        } catch {
          break;  // (still away)
        }
        if (res.status === 403 || res.status >= 500) break;  // (signed out, or failing: later)
        await outboxDrop(e.id);  // (done, or refused for good: its page said why)
        sent++;
      }
    } catch { /* (no outbox here) */ } finally {
      flushing = false;
    }
    outboxShow();
    if (sent && !inflight) go(new URL(location.href), false, "form");
  }
  addEventListener("online", outboxFlush);
  setInterval(outboxFlush, 30000);
  setTimeout(outboxFlush, 1000);

  document.addEventListener("submit", async ev => {
    const form = ev.target;
    // (the attributes: a field named "action" or "method" would shadow form.action and form.method)
    if (ev.defaultPrevented || (form.getAttribute("method") || "").toLowerCase() !== "post") return;
    const url = new URL(form.getAttribute("action") || location.href, location.href);
    if (url.pathname === A + "logout") try { sessionStorage.removeItem(DRAFTS); } catch { /* (off) */ }
    if (!ours(url)) return;
    ev.preventDefault();
    if (busy.has(form)) return;
    busy.add(form);
    const data = new FormData(form, ev.submitter || undefined);
    // (reactions too: each sets a state, so one sent again changes nothing)
    const kept = form.hasAttribute("data-outbox") || REACTS.test(url.pathname) ? await outboxSave(url.href, data) : null;
    const typed = forget(form);  // (back if it doesn't go through)
    const body = form.enctype === "multipart/form-data" ? data : new URLSearchParams(data);
    const composer = form.classList.contains("chat-compose");
    const sent = composer ? (form.text && form.text.value) || "" : "";
    // a reaction changes its post only: ask for that, and put it in
    const card = !composer && at("react$").test(url.pathname) && form.closest("article.card[id]");
    if (composer && !form.hasAttribute("data-edit") && sent.trim()) {
      pending(form, sent.trim());
      form.text.value = "";
    }
    closeMenus(false);  // (what's fetched replaces it)
    form.classList.add("busy");
    try {
      const {res, doc, text, fragment} = await fetchPage(url.href, {method: "POST", body},
                                                         card ? "#" + card.id :
                                                         part(composer ? "chat,aside,compose" : "chat,aside"));
      if (kept && res.status !== 403 && res.status < 500) await outboxDrop(kept);  // (answered)
      if (kept && (res.status === 403 || res.status >= 500)) {  // (kept: sent again later)
        form.reset();
        if (form.text) form.text.value = "";
        outboxShow();
        if (res.status === 403) location.reload();
        return;
      }
      if (!doc || $(".flash.err", doc)) keep(typed);
      if (!doc) {
        if (res.status === 403) location.reload();  // (a stale form: the page is old)
        else toast(text || "Something went wrong.", true);
        if (sent) form.text.value = sent;
        return;
      }
      const at = new URL(res.url);
      const moved = at.pathname !== location.pathname;
      if (!$(".flash.err", doc) && !composer) {
        form.reset();  // (it's gone through: what was typed isn't yours to keep any more)
        const f = document.activeElement;  // (a passphrase given: its form isn't kept for being in use)
        if (f && form.contains(f) && f.matches("input[type=password]")) f.blur();
        const box = form.closest("details");  // (a reply box, the reactions: done with)
        if (box) box.open = false;
      }
      if (card && !moved && fragment) {
        if (!swapIn(doc, "form", {fragment, card})) go(new URL(location.href), false, "form");
        return;
      }
      if (!swapIn(doc, moved && !fragment ? "nav" : "form", {composer, sent, hash: at.hash, fragment})) {
        location.href = res.url;
        return;
      }
      if (moved) history.pushState(null, "", at.href);
      else if (at.search !== location.search) history.replaceState(null, "", at.href);
      if (moved) listen.restart();
    } catch {
      if (kept) {  // (in the outbox: it goes when the server's reachable)
        form.reset();
        if (form.text) form.text.value = "";
        const box = form.closest("details");
        if (box) box.open = false;
        const p = $(".msg.pending .meta");
        if (p) p.textContent = "waiting";
        if (ev.submitter && ev.submitter.isConnected) ev.submitter.classList.add("waiting");
        outboxShow();
        return;
      }
      keep(typed);
      toast("Couldn't reach the server.", true);
      if (sent) form.text.value = sent;
      const p = $(".msg.pending");
      if (p) p.remove();
    } finally {
      busy.delete(form);
      form.classList.remove("busy");
    }
  });

  // ← → step through a picture post's neighbors (its nav.step), as its links do.
  document.addEventListener("keydown", ev => {
    const rel = {ArrowLeft: "prev", ArrowRight: "next"}[ev.key];
    const t = ev.target;
    if (!rel || ev.altKey || ev.ctrlKey || ev.metaKey || ev.shiftKey || ev.defaultPrevented ||
        (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName)))) return;
    const a = document.querySelector(`nav.step a[rel=${rel}]`);
    if (a) { ev.preventDefault(); a.click(); }
  });

  // Enter sends; Shift+Enter (and Enter on a touch screen) is a new line.
  document.addEventListener("keydown", ev => {
    if (ev.key === "Escape") closeMenus();
    const ta = ev.target;
    if (ev.key !== "Enter" || ev.shiftKey || ev.isComposing || touch) return;
    if (!ta.matches || !ta.matches(".chat-compose textarea")) return;
    ev.preventDefault();
    const pics = ta.form.querySelector("input[type=file]");
    if (ta.value.trim() || (pics && pics.files.length)) ta.form.requestSubmit();
  });

  // --- this browser: installing the app, and notifications (Settings -> App) ----------------------
  // Where the browser offers to install it (Chrome, Edge, Android), a button does; elsewhere, where
  // to look. Notifications: subscribed with the server's key (data-push); the server pushes when
  // there's something new (web_notify), and sw.js shows it.
  let installer = null;
  addEventListener("beforeinstallprompt", e => { installer = e; showApp(); });
  addEventListener("appinstalled", () => { installer = null; showApp(); });
  const standalone = () => matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
  const apple = /iP(hone|ad|od)/.test(navigator.userAgent) || (/Mac/.test(navigator.platform) && navigator.maxTouchPoints > 1);
  const pushable = () => "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;

  function showApp() {
    const box = $("[data-install]");
    if (box) {
      const state = $("[data-install-state]", box);
      $("[data-install-go]", box).hidden = !installer || standalone();
      state.textContent = !isSecureContext ? "Installing needs this server at an https:// address." :
        standalone() ? "Installed." : installer ? "" :
        apple ? "Share, then Add to Home Screen." : "From the browser's menu: Install app, or Add to Home screen.";
      state.hidden = !state.textContent;
    }
    // Sharing from anywhere: the share target's address (next to this page's folder: a server's
    // /app/share, a static app's own), as a bookmarklet and as a feed reader's "send to" address.
    for (const box of $$("[data-share-to]")) {
      const at = new URL("../share", location.href).href;
      $("[data-bookmarklet]", box).href = "javascript:void(open('" + encodeURI(at) + "?url='+encodeURIComponent(" +
        "location.href)+'&text='+encodeURIComponent(String(getSelection()))))";
      $("[data-share-url]", box).textContent = at + "?url=";
      box.hidden = false;
    }
    pushState().catch(() => {});
  }

  // What the box showed last ({say, show}): a page merged in place (every few seconds) gets it
  // back as it was, without asking the browser again; a button here asks anew.
  let pushShown = null;
  function showPush(box, got) {
    const state = $("[data-push-state]", box);
    state.textContent = got.say;
    state.hidden = !got.say;
    for (const k of ["on", "off", "test"]) $(`[data-push-${k}]`, box).hidden = !got.show.includes(k);
  }
  async function pushState() {
    const box = $("[data-push]");
    if (!box) return;
    if (pushShown) return showPush(box, pushShown);
    const got = await (async () => {
      if (!isSecureContext) return {say: "Notifications need this server at an https:// address.", show: []};
      if (!pushable()) return {say: apple && !standalone() ? "On iPhone and iPad: install the app first, then turn them on in it."
                                                           : "This browser can't show notifications.", show: []};
      if (Notification.permission === "denied") return {say: "Blocked in this browser's settings for this site.", show: []};
      const reg = await navigator.serviceWorker.ready;
      const live = await reg.pushManager.getSubscription() && Notification.permission === "granted";
      return live ? {say: "On in this browser.", show: ["off", "test"]} : {say: "", show: ["on"]};
    })();
    pushShown = got;
    showPush(box, got);
  }

  const unb64url = s => Uint8Array.from(atob(s.replace(/-/g, "+").replace(/_/g, "/")), c => c.charCodeAt(0));
  document.addEventListener("click", async ev => {
    const t = ev.target.closest && ev.target;
    if (t && t.closest("[data-bookmarklet]")) { ev.preventDefault(); return; }  // (for the bookmarks bar, not here)
    if (t && t.closest("[data-install-go]") && installer) {
      const asked = installer;
      installer = null;
      await asked.prompt();
      showApp();
      return;
    }
    const b = t && t.closest("[data-push-on] button, [data-push-off] button, [data-push-test] button");
    if (!b) return;
    const form = b.form, key = unb64url(form.closest("[data-push]").dataset.push);
    pushShown = null;  // (what it shows may change: asked again after)
    try {
      const reg = await navigator.serviceWorker.ready;
      let sub = await reg.pushManager.getSubscription();
      if (form.matches("[data-push-test]")) {
        if (!sub) return void pushState();
      } else if (form.matches("[data-push-on]")) {
        if (await Notification.requestPermission() !== "granted") return void pushState();
        const opts = {userVisibleOnly: true, applicationServerKey: key};
        try { sub = sub || await reg.pushManager.subscribe(opts); } catch {
          if (sub) await sub.unsubscribe();  // (made with another key)
          sub = await reg.pushManager.subscribe(opts);
        }
      } else if (sub) {
        await sub.unsubscribe();
      } else {
        return void pushState();  // (an empty endpoint would mean every browser)
      }
      form.elements.endpoint.value = sub ? sub.endpoint : "";
      form.requestSubmit();
    } catch (e) {
      toast("Notifications: " + (e.message || e), true);
    }
  });

  // --- images for a post or a message ---------------------------------------------------------
  // Each chosen one shows as a thumbnail with its alt text, its size as it will go, and a button
  // that takes it out; more can be added (chosen again, pasted, dropped on the form) up to the
  // limit. The form's file field holds them all, so the form sends as it would without this.
  // Each is drawn no wider than the size picked above them (remembered in this browser; changing
  // it redraws those chosen); at "Original" only one too big to send is. A GIF is sent as it is
  // (it may move).
  const PICS = 4, PIC_BYTES = 8 * 1024 * 1024, PIC_SIDE = 2560;
  const PIC_TYPES = ["image/png", "image/jpeg", "image/gif", "image/webp"];
  const PIC_SIZES = [["original", "Original", 0], ["large", "Large", 2560], ["medium", "Medium", 1600], ["small", "Small", 1024]];
  const SIZE_KEY = "coulomb-pic-size";
  const picked = new WeakMap();  // (form: [{orig, file, url, alt, w, h}])
  const picsOf = form => form && form.querySelector && form.querySelector("label.add-pics input[type=file]");
  let picSize = (() => { try { return localStorage.getItem(SIZE_KEY); } catch { return null; } })();
  if (!PIC_SIZES.some(s => s[0] === picSize)) picSize = "large";
  const most = input => +(input && input.dataset.max) || PICS;  // (an article's or the gallery's: more)
  const sideOf = key => PIC_SIZES.find(s => s[0] === key)[2];

  const encoded = (c, type, q) => new Promise(r => c.toBlob(r, type, q));
  async function fitted(file, side) {  // -> {file, w, h}
    let img;
    try { img = await createImageBitmap(file); } catch { return {file}; }  // (the server says)
    const w = img.width, h = img.height;
    let k = Math.min(1, (side || PIC_SIDE) / Math.max(w, h));
    if (file.type === "image/gif" || ((k === 1 || !side) && file.size <= PIC_BYTES)) { img.close(); return {file, w, h}; }
    const clear = file.type !== "image/jpeg";  // (may see through: kept so where it can be)
    try {
      while (k > 0.05) {
        const c = document.createElement("canvas"), g = c.getContext("2d");
        c.width = Math.max(1, Math.round(w * k));
        c.height = Math.max(1, Math.round(h * k));
        g.imageSmoothingQuality = "high";
        g.drawImage(img, 0, 0, c.width, c.height);
        let blob = clear ? await encoded(c, "image/webp", 0.85) : null;
        if (!blob || blob.type !== "image/webp") {
          g.globalCompositeOperation = "destination-over";
          g.fillStyle = "#fff";
          g.fillRect(0, 0, c.width, c.height);
          blob = await encoded(c, "image/jpeg", 0.85);
        }
        if (blob && blob.size <= PIC_BYTES) {
          const ext = blob.type === "image/webp" ? ".webp" : ".jpg";
          return {file: new File([blob], file.name.replace(/\.\w+$/, "") + ext, {type: blob.type}), w: c.width, h: c.height};
        }
        k *= 0.75;
      }
    } catch { /* (sent as it is, and the server says) */ } finally { img.close(); }
    return {file, w, h};
  }

  const bytes = n => n < 1024 * 1024 ? Math.max(1, Math.round(n / 1024)) + " KB" : (n / 1024 / 1024).toFixed(1) + " MB";
  async function sized(p) {  // (p.file for the size picked; a newer pick wins)
    const want = picSize, got = await fitted(p.orig, sideOf(want));
    if (want !== picSize) return false;
    if (p.url) URL.revokeObjectURL(p.url);
    Object.assign(p, got, {url: URL.createObjectURL(got.file)});
    return true;
  }

  function sizeBar(form, list) {
    const bar = document.createElement("div");
    bar.className = "pic-size";
    bar.setAttribute("role", "group");
    bar.setAttribute("aria-label", "Image size");
    for (const [key, label] of PIC_SIZES) {
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = label;
      b.setAttribute("aria-pressed", String(key === picSize));
      b.addEventListener("click", async () => {
        if (key === picSize) return;
        picSize = key;
        try { localStorage.setItem(SIZE_KEY, key); } catch { /* (for this page only) */ }
        for (const x of bar.children) x.setAttribute("aria-pressed", String(x === b));
        form.classList.add("sizing");
        const done = await Promise.all(list.map(sized));
        if (done.every(Boolean)) {
          form.classList.remove("sizing");
          if (picked.get(form) === list) drawPics(form);
        }
      });
      bar.append(b);
    }
    return bar;
  }

  function drawPics(form) {
    const list = picked.get(form) || [], input = picsOf(form), box = $(".pic-list", form);
    if (!input || !box) return;
    const dt = new DataTransfer();
    for (const p of list) dt.items.add(p.file);
    input.files = dt.files;
    box.replaceChildren(...list.map((p, i) => {
      const row = document.createElement("figure"), img = document.createElement("img");
      const alt = document.createElement("input"), x = document.createElement("button");
      row.className = "pic";
      img.src = p.url;
      img.alt = "";
      alt.name = "alt" + i;
      alt.maxLength = 1000;
      alt.placeholder = "Alt text";
      alt.setAttribute("aria-label", "Describe image " + (i + 1));
      alt.value = p.alt;
      alt.addEventListener("input", () => { p.alt = alt.value; });
      x.type = "button";
      x.className = "pic-x";
      x.textContent = "×";
      x.title = "Remove";
      x.setAttribute("aria-label", "Remove image " + (i + 1));
      x.addEventListener("click", () => {
        URL.revokeObjectURL(p.url);
        const at = list.indexOf(p);
        list.splice(at, 1);
        renumber(form, at);
        drawPics(form);
        input.focus();
      });
      const info = document.createElement("small");
      info.className = "pic-info";
      info.textContent = (p.w ? p.w + "×" + p.h + " · " : "") + bytes(p.file.size);
      const text = document.createElement("div");
      text.append(alt, info);
      const tpl = $("template.pic-look", form);
      if (tpl) {  // (its look: the form's choices, numbered as its alt text is)
        const look = document.createElement("div");
        look.className = "look-fields";
        look.append(tpl.content.cloneNode(true));
        p.look = p.look || {};
        const place = look.querySelector("[data-place]");
        if (place) { place.dataset.place = String(i); row.dataset.embed = String(i); }
        for (const sel of look.querySelectorAll("select")) {
          const key = sel.name;
          sel.name = key + i;
          sel.value = p.look[key] || "";
          sel.addEventListener("change", () => { p.look[key] = sel.value; });
        }
        text.append(look);
      }
      row.append(img, text, x);
      return row;
    }));
    if (list.some(p => p.orig.type !== "image/gif")) box.prepend(sizeBar(form, list));
    input.closest("label").classList.toggle("full", list.length >= most(input));
  }

  // An article's picture in its text: `![alt](embed:N)`, N its place among the post's images.
  const EMBED_LINE = /^!\[[^\]\n]*\]\(embed:(\d+)\)$/;
  function embedText(form, n, alt) {
    const a = alt ?? ((form.elements["alt" + n] || {}).value || "");
    return "![" + a.replace(/[\[\]\n]/g, " ").trim() + "](embed:" + n + ")";
  }
  function placeLine(ta, start, end, line) {  // (on a line of its own: a blank line either side)
    const before = ta.value.slice(0, start), after = ta.value.slice(end);
    const md = (before && !before.endsWith("\n\n") ? (before.endsWith("\n") ? "\n" : "\n\n") : "") +
      line + (after.startsWith("\n") ? "\n" : "\n\n");
    ta.value = before + md + after;
    ta.selectionStart = ta.selectionEnd = before.length + md.length;
    ta.focus();
  }
  function renumber(form, gone) {  // (a chosen image removed: the text's places for the ones after it move up)
    const ta = form.querySelector("textarea[name=text]");
    const tpl = $("template.pic-look", form);
    if (!ta || !tpl || !tpl.content.querySelector("[data-place]")) return;
    ta.value = ta.value.replace(/^(\s*!\[[^\]\n]*\]\(embed:)(\d+)(\)[ \t]*(?:\n|$))/gm, (m, head, n, tail) =>
      +n === gone ? "" : +n > gone ? head + (n - 1) + tail : m);
  }
  document.addEventListener("click", ev => {  // (put in the text where the cursor is)
    const b = ev.target.closest && ev.target.closest("button[data-place]");
    const ta = b && b.form && b.form.querySelector("textarea[name=text]");
    if (!ta || b.dataset.place === "") return;
    placeLine(ta, ta.selectionStart ?? ta.value.length, ta.selectionEnd ?? ta.value.length, embedText(b.form, b.dataset.place));
  });
  document.addEventListener("dragstart", ev => {  // (or dragged there: the text area takes it as text)
    const row = ev.target.closest && ev.target.closest("img") && ev.target.closest("[data-embed]");
    const form = row && row.closest("form");
    if (!form || !form.querySelector("textarea[name=text]")) return;
    ev.dataTransfer.clearData();
    ev.dataTransfer.setData("text/plain", embedText(form, row.dataset.embed, row.dataset.alt));
    ev.dataTransfer.effectAllowed = "copy";
  });
  document.addEventListener("input", ev => {  // (where it was dropped: on a line of its own)
    const ta = ev.target;
    if (ev.inputType !== "insertFromDrop" || !ta.matches("textarea[name=text]")) return;
    const s = ta.selectionStart, e = ta.selectionEnd, got = ta.value.slice(s, e);
    if (s !== e && EMBED_LINE.test(got)) placeLine(ta, s, e, got);
  });

  async function addPics(form, files) {
    const list = picked.get(form) || [];
    picked.set(form, list);
    for (const f of files) {
      if (list.length >= most(picsOf(form))) break;
      if (!PIC_TYPES.includes(f.type)) continue;
      const p = {orig: f, alt: ""};
      while (!await sized(p));  // (the size changed meanwhile: again at the new one)
      list.push(p);
    }
    drawPics(form);
  }

  document.addEventListener("change", ev => {
    const f = ev.target;
    if (f !== picsOf(f.form)) return;
    addPics(f.form, [...f.files]);  // (the field holds only what was just chosen: drawPics puts back the rest)
  });
  document.addEventListener("reset", ev => {
    for (const d of ev.target.querySelectorAll("details.look")) d.open = false;  // (a new draft: as usual)
    const list = picked.get(ev.target);
    if (!list) return;
    for (const p of list) URL.revokeObjectURL(p.url);
    picked.delete(ev.target);
    const box = $(".pic-list", ev.target), input = picsOf(ev.target);
    if (box) box.replaceChildren();
    if (input) input.closest("label").classList.remove("full");
  });
  document.addEventListener("paste", ev => {
    const form = ev.target.closest && ev.target.closest("form");
    const files = [...((ev.clipboardData && ev.clipboardData.files) || [])].filter(f => PIC_TYPES.includes(f.type));
    if (!picsOf(form) || !files.length) return;
    ev.preventDefault();
    addPics(form, files);
  });
  const dropOn = ev => {
    const form = ev.target.closest && ev.target.closest("form");
    return picsOf(form) && ev.dataTransfer && [...ev.dataTransfer.types].includes("Files") ? form : null;
  };
  document.addEventListener("dragover", ev => {
    const form = dropOn(ev);
    if (!form) return;
    ev.preventDefault();
    form.classList.add("dropping");
  });
  document.addEventListener("dragleave", ev => {
    const form = ev.target.closest && ev.target.closest("form.dropping");
    if (form && !form.contains(ev.relatedTarget)) form.classList.remove("dropping");
  });
  document.addEventListener("drop", ev => {
    const form = dropOn(ev);
    if (!form) return;
    ev.preventDefault();
    form.classList.remove("dropping");
    addPics(form, [...ev.dataTransfer.files]);
  });

  // A profile picture: scaled down here (it's shown small, and every follower fetches it),
  // and shown in place of the current one. (A GIF is sent as it is: it may move.)
  const PICTURE_SIDE = 512;
  document.addEventListener("change", async ev => {
    const f = ev.target;
    if (!f.matches || !f.matches("input[type=file][data-picture]") || !f.files.length) return;
    let file = f.files[0];
    if (file.type !== "image/gif") {
      try {
        const img = await createImageBitmap(file);
        const k = Math.min(1, PICTURE_SIDE / Math.max(img.width, img.height));
        const c = document.createElement("canvas");
        c.width = Math.round(img.width * k);
        c.height = Math.round(img.height * k);
        c.getContext("2d").drawImage(img, 0, 0, c.width, c.height);
        let blob = await new Promise(r => c.toBlob(r, "image/webp", 0.9));
        if (!blob || blob.type !== "image/webp") blob = await new Promise(r => c.toBlob(r, "image/jpeg", 0.9));
        if (blob && blob.size < file.size) {
          file = new File([blob], "picture." + blob.type.split("/")[1], {type: blob.type});
          const dt = new DataTransfer();
          dt.items.add(file);
          f.files = dt.files;
        }
      } catch { /* (one the browser can't read: sent as it is, and the server says) */ }
    }
    const shown = f.form.querySelector(".who .avatar");
    if (shown) {
      const img = document.createElement("img");
      img.className = "avatar";
      img.width = img.height = shown.getAttribute("width") || 96;
      img.alt = "";
      img.src = URL.createObjectURL(file);
      shown.replaceWith(img);
    }
  });

  // A picture of an add-device code: read here where the browser can (BarcodeDetector),
  // else sent as a PNG at most 1000 pixels across, which the device reads (scan.py).
  document.addEventListener("change", async ev => {
    const f = ev.target;
    if (!f.matches || !f.matches("input[type=file][data-qr]") || !f.files.length) return;
    const file = f.files[0], code = f.form.querySelector("textarea[name=code]");
    try {
      const img = await createImageBitmap(file);
      if (window.BarcodeDetector && code) {
        const got = await new BarcodeDetector({formats: ["qr_code"]}).detect(img).catch(() => []);
        if (got.length) { code.value = got[0].rawValue; f.value = ""; return; }
      }
      const k = Math.min(1, 1000 / Math.max(img.width, img.height));
      const c = document.createElement("canvas");
      c.width = Math.round(img.width * k);
      c.height = Math.round(img.height * k);
      c.getContext("2d").drawImage(img, 0, 0, c.width, c.height);
      const blob = await new Promise(r => c.toBlob(r, "image/png"));
      const dt = new DataTransfer();
      dt.items.add(new File([blob], "code.png", {type: "image/png"}));
      f.files = dt.files;
    } catch { /* (sent as it is: the device says if it can't read it) */ }
  });

  // The box grows with what's typed (up to a point).
  document.addEventListener("input", ev => {
    const ta = ev.target;
    if (!ta.matches || !ta.matches(".chat-compose textarea")) return;
    ta.style.height = "auto";
    ta.style.height = Math.min(ta.scrollHeight + 2, 220) + "px";
  });

  // --- a message's "…" ------------------------------------------------------------------------

  function closeMenus(then = true) {
    const open = document.querySelectorAll(".thread .msg-menu");
    for (const m of open) m.remove();
    if (then && open.length && stale) refresh();  // (an update that waited for it)
  }

  // A message's "…": its actions, fetched (just the menu) and opened under it.
  async function openMenu(a) {
    const msg = a.closest(".msg");
    const was = $(".msg-menu", msg);
    closeMenus();
    if (was) return;
    let got;
    try {
      got = await fetchPage(a.href, {}, part("menu"));
    } catch {
      location.href = a.href;
      return;
    }
    const menu = got.doc && got.res.ok && $(".msg-menu", got.doc);
    if (!menu) { location.href = a.href; return; }
    closeMenus();
    msg.append(menu);
    const t = msg.closest(".thread");
    if (t) requestAnimationFrame(() => menu.scrollIntoView({block: "nearest"}));
  }

  document.addEventListener("pointerdown", ev => {
    const t = ev.target;
    if (t.closest && !t.closest(".msg-menu") && !t.closest("a.more")) closeMenus();
  });

  // --- live -----------------------------------------------------------------------------------

  // Someone's busy with the page: a menu open, the emoji search, a request out.
  function engaged() {
    return inflight > 0 || $(".thread .msg-menu") ||
      (document.activeElement && document.activeElement.matches("input[data-emoji-search]"));
  }

  async function refresh() {
    if (document.hidden || engaged()) {
      stale = true;
      return;
    }
    stale = false;
    try {
      const {res, doc, fragment} = await fetchPage(location.href, {}, part("chat,aside"));
      if (res.ok && doc && !engaged()) swapIn(doc, "live", {fragment});
      else stale = true;
    } catch {
      stale = true;
    }
  }

  function badge(n) {
    dot(A + "messages", n);
  }

  // Pages that take in what's new by themselves (a feed holds its new posts back).
  const isFeed = p => FEEDS.has(p) || at("circle/[0-9a-f]{32}$").test(p);
  const LIVE = at("(post/|notifications|circle/|people/|gallery(?!/media/))");
  let fresh = [];  // a feed's new posts, fetched and not shown yet

  // The posts of a page (not the ones quoted inside them; a feed's with their replies).
  const cardsOf = root => [...$("main", root).querySelectorAll(".post-thread, article.card[id]")]
    .filter(c => !c.parentElement.closest("article.card, .post-thread"));

  // A feed, fetched again: its posts here take in their changes (counts, edits),
  // and the ones above them wait behind "New posts".
  function feedIn(doc) {
    const mine = cardsOf(document), theirs = cardsOf(doc);
    if (!mine.length) { merge($("main"), $("main", doc)); return; }
    const here = new Map(mine.map(c => [c.id, c]));
    const first = theirs.findIndex(c => here.has(c.id));
    const above = (first < 0 ? [] : theirs.slice(0, first)).filter(c => !here.has(c.id));
    for (const c of theirs) if (here.has(c.id)) merge(here.get(c.id), c);
    const known = new Set(fresh.map(c => c.id));
    fresh = [...above.filter(c => !known.has(c.id)), ...fresh].filter(c => !here.has(c.id));
    if (fresh.length) newPosts();
  }

  function newPosts() {
    let b = $(".new-posts");
    if (!b) {
      b = document.createElement("button");
      b.className = "new-posts";
      b.addEventListener("click", () => {
        b.remove();
        const at = cardsOf(document)[0];
        if (!at || !fresh.length) { go(new URL(location.href), false); return; }
        at.before(...fresh);
        fresh.forEach(c => { localize(c); restore(c); });
        fresh = [];
        scrollTo({top: 0, behavior: "smooth"});
      });
      document.body.append(b);
    }
    b.textContent = fresh.length === 1 ? "1 new post" : `${fresh.length} new posts`;
  }

  // A count beside a menu link (the chats', the notifications').
  // --- the menu, as this browser arranges it (Settings › App › Menu) ----------------------------
  //
  // Each menu (data-menu: the account's, "main"; every circle's, "circle") is arranged on its own.
  // Each link carries a key (data-key); this browser keeps their order and which are hidden. A
  // link it hasn't seen goes at the end, shown; Settings is never hidden, and a hidden link with
  // something new shows while it has. The menu comes hidden (class arranging) and fades in once
  // arranged; a page swapped in place is arranged before it's merged, so it never moves.
  const MENU = "coulomb-menu";
  const allMenus = () => { try { return JSON.parse(localStorage.getItem(MENU) || "{}") || {}; } catch { return {}; } };
  const menuPrefs = menu => {
    const m = allMenus()[menu] || {};
    return {order: Array.isArray(m.order) ? m.order : [], hidden: Array.isArray(m.hidden) ? m.hidden : []};
  };
  const PINNED = "gear";
  const menuLinks = nav => [...nav.children].filter(a => a.matches("a[data-key]"));

  function arrange(nav) {
    if (!nav) return;
    const {order, hidden} = menuPrefs(nav.dataset.menu || "main"), links = menuLinks(nav);
    const rank = (a, i) => { const k = order.indexOf(a.dataset.key); return k < 0 ? order.length + i : k; };
    const ranked = links.map((a, i) => [rank(a, i), a]).sort((x, y) => x[0] - y[0]).map(x => x[1]);
    if (ranked.some((a, i) => a !== links[i])) nav.append(...ranked);
    for (const a of ranked)
      a.hidden = hidden.includes(a.dataset.key) && a.dataset.key !== PINNED && !$("b.dot", a);
    nav.classList.remove("arranging");
  }

  function saveMenu(menu, rows) {
    const order = rows.map(r => r.dataset.key), hidden = rows.filter(r => !$("input", r).checked).map(r => r.dataset.key);
    const old = menuPrefs(menu);  // (keys not in the menu now, as an admin's: kept where they were)
    const all = allMenus();
    all[menu] = {order: [...order, ...old.order.filter(k => !order.includes(k))],
                 hidden: [...hidden, ...old.hidden.filter(k => !order.includes(k))]};
    try { localStorage.setItem(MENU, JSON.stringify(all)); } catch { /* (for this page only) */ }
    arrange($("header.site nav.site"));
  }

  // this device's display (display.js): the form shows what's kept, and a choice applies at once
  function displays(root) {
    const d = window.coulombDisplay;
    if (!d) return;
    for (const f of (root.matches && root.matches("[data-display]") ? [root] : $$("[data-display]", root))) {
      const v = d.get();
      for (const [k, opts] of Object.entries(d.CHOICES)) if (f.elements[k]) f.elements[k].value = v[k] || opts[0];
    }
  }
  document.addEventListener("change", (e) => {
    const f = e.target.closest && e.target.closest("[data-display]");
    if (f && window.coulombDisplay) window.coulombDisplay.set(e.target.name, e.target.value);
  });
  document.addEventListener("submit", (e) => { if (e.target.matches("[data-display]")) e.preventDefault(); }, true);

  function menuEditors() {
    for (const box of $$("[data-menu-edit]")) menuEditor(box);
  }

  function menuEditor(box) {
    const menu = box.dataset.menuEdit, tpl = $("template", box);
    const nav = tpl ? $("nav", tpl.content) : $(`header.site nav.site[data-menu=${menu}]`);
    if (!nav) return;
    if (tpl) {  // (a menu not on this page: the template's, arranged as it would be)
      nav.dataset.menu = menu;
      arrange(nav);
    }
    const {hidden} = menuPrefs(menu), ol = document.createElement("ol");
    const button = (label, what) => {
      const b = document.createElement("button");
      b.type = "button"; b.className = "quiet"; b.textContent = label; b.dataset.move = what;
      b.setAttribute("aria-label", what === "up" ? "Move up" : "Move down");
      return b;
    };
    for (const a of menuLinks(nav)) {
      const li = document.createElement("li"), label = document.createElement("label");
      const box_ = document.createElement("input");
      box_.type = "checkbox"; box_.checked = !hidden.includes(a.dataset.key);
      box_.disabled = a.dataset.key === PINNED;
      label.append(box_, " ", a.title);
      li.dataset.key = a.dataset.key;
      li.append(label, button("↑", "up"), button("↓", "down"));
      ol.append(li);
    }
    const ends = () => [...ol.children].forEach((li, i, all) => {
      $("[data-move=up]", li).disabled = i === 0;
      $("[data-move=down]", li).disabled = i === all.length - 1;
    });
    ol.addEventListener("change", () => saveMenu(menu, [...ol.children]));
    ol.addEventListener("click", ev => {
      const b = ev.target.closest("button[data-move]");
      if (!b) return;
      const li = b.closest("li"), other = b.dataset.move === "up" ? li.previousElementSibling : li.nextElementSibling;
      if (!other) return;
      if (b.dataset.move === "up") other.before(li); else other.after(li);
      ends();
      b.disabled ? $(`[data-move=${b.dataset.move === "up" ? "down" : "up"}]`, li).focus() : b.focus();
      saveMenu(menu, [...ol.children]);
    });
    ends();
    box.replaceChildren(...(tpl ? [tpl] : []), ol);
  }

  function dot(href, n) {
    for (const a of document.querySelectorAll(`header.site a[href='${href}']`)) {
      let b = $("b.dot", a);
      if (!n) { if (b) b.remove(); continue; }
      if (!b) { b = document.createElement("b"); b.className = "dot"; a.append(" ", b); }
      b.textContent = n;
    }
    arrange($("header.site nav.site"));  // (a hidden link with something new shows)
  }

  const sleep = ms => new Promise(r => setTimeout(r, ms));

  // --- a new version on the server: an open page reloads itself, once nothing's being typed ------
  //
  // The page says which build drew it (<meta name=coulomb-build>), /app/events which one the
  // server runs now. When they differ, the page reloads at the first moment nobody's busy with
  // it: no field typed in or in use, nothing on its way, nothing selected (what's typed is kept
  // in this tab anyway: `restore`). Once per build, so a page served old again doesn't loop.
  const BUILD = ($("meta[name=coulomb-build]") || {}).content || "";
  const RELOADED = "coulomb-reloaded-for";
  let newer = "";
  function typing() {
    const on = document.activeElement;
    if (on && on.matches && on.matches("input:not([type=hidden]), textarea, select, [contenteditable]")) return true;
    for (const f of $$("input:not([type=hidden]), textarea")) {
      if (f.type === "checkbox" || f.type === "radio" ? f.checked !== f.defaultChecked
        : f.type === "file" ? f.files && f.files.length : f.value !== f.defaultValue) return true;
    }
    return $$("select").some(dirty);
  }
  function upToDate() {
    if (!newer || newer === BUILD) return;
    try { if (sessionStorage.getItem(RELOADED) === newer) return; } catch { return; }  // (no storage: no reloads)
    if (engaged() || typing() || $(".zoom") || $("[data-wait=device]") || String(getSelection() || "").trim()) return;
    try { sessionStorage.setItem(RELOADED, newer); } catch { return; }
    location.reload();
  }
  function serverBuild(b) {
    if (b && BUILD && b !== BUILD) { newer = b; upToDate(); }
  }
  // The app with no server: a newer copy on its site (the device says, /events "update"). Taken
  // when no one's busy and the page is out of sight (it takes a while: the device starts again),
  // once a version; meanwhile a bar offers it.
  let siteNewer = null;
  function siteUpdate(v) {
    if (!v || !window.coulombStatic) return;
    siteNewer = v;
    try { if (sessionStorage.getItem(RELOADED) === v) return; } catch { return; }
    if (!$(".update-bar")) {
      const bar = document.createElement("div");
      bar.className = "update-bar";
      bar.setAttribute("role", "status");
      bar.innerHTML = "<span>New version</span><button type=button data-reload-app>Reload</button>";
      document.body.append(bar);
    }
    if (document.hidden) siteUpToDate();
  }
  function siteUpToDate() {
    if (!siteNewer || !window.coulombStatic) return;
    try { if (sessionStorage.getItem(RELOADED) === siteNewer) return; } catch { return; }
    if (engaged() || typing() || $(".zoom") || $("[data-wait=device]") || String(getSelection() || "").trim()) return;
    try { sessionStorage.setItem(RELOADED, siteNewer); } catch { return; }
    coulombStatic.reloadApp();
  }
  document.addEventListener("visibilitychange", () => { if (document.hidden) siteUpToDate(); });
  document.addEventListener("focusout", () => setTimeout(upToDate, 0));  // (left a field: maybe nothing's busy now)
  document.addEventListener("visibilitychange", () => { if (document.hidden) upToDate(); });

  const listen = (() => {
    let seen = null, run = 0, watched = "";
    // What the page wants news of: its chat, or a device code's device.
    function watch() {
      const chat = $(".chat-main");
      return chat ? chat.dataset.chat : $("[data-wait=device]") ? "devices" : "";
    }
    async function loop(me) {
      let fails = 0;
      while (me === run) {
        const q = new URLSearchParams();
        watched = watch();
        if (watched) q.set("c", watched);
        if (document.hidden) q.set("hidden", "1");  // (out of sight: the device syncs less often)
        if (seen) { q.set("chat", seen.chat); q.set("posts", seen.posts); }
        let got;
        try {
          const res = await fetch(A + "events?" + q, {headers: H, credentials: "same-origin"});
          if (!res.ok || res.redirected || !(res.headers.get("content-type") || "").startsWith("application/json")) throw 0;
          got = await res.json();
          fails = 0;
        } catch {
          await sleep(Math.min(60000, 3000 * 2 ** fails++));
          continue;
        }
        if (me !== run) return;
        if (!(window.coulombPage && coulombPage.active())) badge(got.unread);  // (else the page's device counts)
        if ("unseen" in got) dot(A + "notifications", got.unseen);
        for (const [href, n] of Object.entries(got.dots || {})) dot(href, n);  // (other parts': the gallery's)
        if (seen && got.chat !== seen.chat && ($(".chat-main") || $(".chat-rows"))) refresh();
        else if (seen && got.posts !== seen.posts && (isFeed(location.pathname) || LIVE.test(location.pathname)))
          refresh();
        else if (got.devices && $("[data-wait=device]")) refresh();
        seen = {chat: got.chat, posts: got.posts};
        serverBuild(got.build);
        siteUpdate(got.update);
      }
    }
    return {
      start() { loop(++run); },
      restart() { run++; seen = null; loop(run); },
      check() { if (run && watch() !== watched) { run++; seen = null; loop(run); } },  // (the page changed what it shows)
    };
  })();

  // an image in a post or a message, tapped: shown large over the page (a tap or Escape closes it)
  document.addEventListener("click", e => {
    const img = e.target.closest && e.target.closest("img.embed, .msg-images img");
    if (!img) return;
    e.preventDefault();
    e.stopPropagation();
    const o = document.createElement("div");
    o.className = "zoom";
    Object.assign(o.style, {position: "fixed", inset: "0", zIndex: "1000", background: "rgba(0,0,0,.88)",
                            display: "flex", alignItems: "center", justifyContent: "center", cursor: "zoom-out"});
    const big = document.createElement("img");
    big.src = img.currentSrc || img.src;
    big.alt = img.alt;
    Object.assign(big.style, {maxWidth: "96vw", maxHeight: "94vh", objectFit: "contain", borderRadius: "6px"});
    o.appendChild(big);
    const key = k => { if (k.key === "Escape") close(); };
    const close = () => { o.remove(); document.removeEventListener("keydown", key); };
    o.addEventListener("click", close);
    document.addEventListener("keydown", key);
    document.body.appendChild(o);
  }, true);

  // --- a draft, previewed: drawn as it will be (by /app/preview: the posts' own renderer) -------
  function previews(root) {
    const all = root.matches && root.matches("[data-preview]") ? [root] : [];
    for (const b of [...all, ...root.querySelectorAll("[data-preview][hidden]")]) b.hidden = false;
  }
  function unpreview(form) {
    const box = form.querySelector(".draft-preview"), b = form.querySelector("[data-preview]");
    if (!box) return;
    box.remove();
    form.querySelector("textarea[name=text]").hidden = false;
    b.textContent = "Preview";
    b.setAttribute("aria-pressed", "false");
  }
  document.addEventListener("click", async ev => {
    const b = ev.target.closest && ev.target.closest("[data-preview]");
    const form = b && b.form, ta = form && form.querySelector("textarea[name=text]");
    if (!ta) return;
    if (form.querySelector(".draft-preview")) { unpreview(form); ta.focus(); return; }
    const body = new URLSearchParams({csrf: (form.elements.csrf || {}).value || "", text: ta.value});
    if (b.dataset.preview) body.set("as", b.dataset.preview);
    const wm = form.querySelector("[data-wm]:not([hidden]) input[name=wm]:checked");
    if (wm) body.set("wm", "1");  // (which linked pages take webmentions, said under it)
    const linked = form.querySelector("input[name=link_on]:checked") && form.elements.link;
    if (linked && linked.value.trim()) {  // (a link post: the server reads the page's card)
      body.set("link", linked.value.trim());
      body.set("link_as", (form.querySelector("input[name=link_as]:checked") || {}).value || "quote");
    }
    const box = document.createElement("div");
    box.className = "draft-preview text";
    ta.after(box);
    ta.hidden = true;
    b.textContent = "Edit";
    b.setAttribute("aria-pressed", "true");
    try {
      const res = await fetch(A + "preview", {method: "POST", body, headers: H, credentials: "same-origin"});
      if (!res.ok || res.redirected || !(res.headers.get("content-type") || "").startsWith("text/html")) throw new Error();
      box.innerHTML = await res.text();  // (built from escaped text only: microblog.text)
      for (const f of box.querySelectorAll("figure[data-embed]")) {  // (an article's pictures: those chosen)
        const p = (picked.get(form) || [])[+f.dataset.embed];
        if (!p) continue;
        const img = document.createElement("img");
        img.src = p.url;
        img.alt = p.alt;
        img.className = "embed";
        f.replaceChildren(img);
      }
    } catch {
      box.innerHTML = "<p class=muted>Can't preview now.</p>";
    }
  });
  document.addEventListener("submit", ev => unpreview(ev.target), true);

  // Held, a button whose form has a Preview ([data-hold=preview]: a chat's Send) previews instead
  // of sending -- on a phone the Preview button makes room for the box. Tapping the preview goes
  // back to the text. Until it's been used, a draft that preview would show differently (marks,
  // a link, lines) says so beside it, a few times.
  const HOLD_MS = 450, HINTS = "coulomb-hold-hint";
  let hold = null, holdTimer = null;
  function hintsLeft() { try { return 3 - Number(localStorage.getItem(HINTS) || 0); } catch { return 0; } }
  function hinted(n) { try { localStorage.setItem(HINTS, String(n)); } catch { /* (no storage: no hints) */ } }
  document.addEventListener("pointerdown", ev => {
    const b = ev.target.closest && ev.target.closest("button[data-hold=preview]");
    if (!b || ev.button) return;
    const p = b.form && b.form.querySelector("[data-preview]");
    if (!p) return;
    hold = {b, x: ev.clientX, y: ev.clientY, fired: false};
    clearTimeout(holdTimer);
    holdTimer = setTimeout(() => {
      if (!hold || hold.b !== b) return;
      hold.fired = true;
      if (navigator.vibrate) navigator.vibrate(10);
      hinted(3);  // (found: no more hints)
      const h = b.form.querySelector(".hold-hint");
      if (h) h.remove();
      p.click();
    }, HOLD_MS);
  });
  for (const t of ["pointerup", "pointercancel", "pointerleave"]) {
    document.addEventListener(t, () => clearTimeout(holdTimer), true);
  }
  document.addEventListener("pointermove", ev => {
    if (hold && !hold.fired && Math.hypot(ev.clientX - hold.x, ev.clientY - hold.y) > 12) clearTimeout(holdTimer);
  });
  document.addEventListener("click", ev => {  // (the click that ends a hold doesn't send)
    const b = ev.target.closest && ev.target.closest("button[data-hold=preview]");
    if (b && hold && hold.b === b && hold.fired) { ev.preventDefault(); ev.stopImmediatePropagation(); }
    if (b) hold = null;
  }, true);
  document.addEventListener("contextmenu", ev => {
    if (ev.target.closest && ev.target.closest("button[data-hold=preview]")) ev.preventDefault();
  });
  document.addEventListener("click", ev => {  // (the preview, tapped: back to the text)
    const box = ev.target.closest && ev.target.closest("form.chat-compose .draft-preview");
    if (!box || ev.target.closest("a")) return;
    const form = box.closest("form");
    unpreview(form);
    const t = form.querySelector("textarea[name=text]");
    if (t) t.focus();
  });
  const SHOWS = /[*_`~#>$|]|https?:\/\/|\n/;
  document.addEventListener("input", ev => {
    const ta = ev.target, form = ta.form;
    if (!form || !ta.matches("textarea[name=text]") || form.querySelector(".hold-hint")) return;
    const b = form.querySelector("button[data-hold=preview]"), p = form.querySelector("[data-preview]");
    if (!b || !p || getComputedStyle(p).display !== "none" || !SHOWS.test(ta.value)) return;
    const left = hintsLeft();
    if (left <= 0) return;
    hinted(4 - left);
    const h = document.createElement("span");
    h.className = "hold-hint";
    h.textContent = `Hold ${b.textContent.trim()} to preview`;
    form.append(h);
    setTimeout(() => h.remove(), 4000);
  });

  // --- a compose form's Webmention ([data-wm]): shown once a page the draft links to takes them --
  // (asked of the server a moment after the links change: POST /app/webmention-pages, its lookups
  // kept a day; "Webmention to a.example". Not known, as when lookups are held back or can't be
  // made: shown as before, plain. Posting sends to whatever takes them then, shown or not. While a
  // field is being typed in, only its finished links count (a space or line after; the link
  // field's, none): a half-typed address isn't looked up. Lookups still under way: asked again.)
  const LINKS = /https?:\/\/[^\s<>"']+/g, DONE_LINKS = /https?:\/\/[^\s<>"']+(?=\s)/g;
  const WM_WAIT_MS = 900, WM_AGAIN_MS = 2500, WM_TRIES = 4, wm = new WeakMap();
  function wmApply(box, got) {
    const to = box.querySelector(".wm-to");
    if (!got) { box.hidden = true; return; }
    box.hidden = !got.hosts.length && got.sure;
    const more = got.hosts.length > 1 ? ` +${got.hosts.length - 1}` : "";
    if (to) to.textContent = got.hosts.length ? `Webmention to ${got.hosts[0]}${more}` : "Webmention";
    box.title = got.hosts.length ? `Tell ${got.hosts.join(", ")}` : "Tell the pages it links to";
  }
  function wmShown(root) {
    const forms = root.matches && root.matches("form") ? [root] : [...root.querySelectorAll("form")];
    for (const form of forms) {
      const box = form.querySelector("[data-wm]");
      if (!box) continue;
      const ta = form.querySelector("textarea[name=text]"), on = form.querySelector("input[name=link_on]");
      const lf = form.elements.link, typing = document.activeElement;
      const page = on && on.checked && lf && typing !== lf ? lf.value.trim() : "";
      const urls = [...new Set((ta ? ta.value : "").match(typing === ta ? DONE_LINKS : LINKS) || [])];
      const key = [page, ...urls].join(" ").trim();
      const st = wm.get(form) || {key: null, got: null};
      wm.set(form, st);
      if (key === st.key) { wmApply(box, st.got); continue; }
      st.key = key;
      st.got = null;
      clearTimeout(st.timer);
      if (st.ctl) st.ctl.abort();
      wmApply(box, null);
      if (!key) continue;
      let tries = 0;
      const ask = async () => {
        const body = new URLSearchParams({csrf: (form.elements.csrf || {}).value || "", text: urls.join(" ")});
        if (page) body.set("link", page);
        const ctl = st.ctl = new AbortController();
        let got = {hosts: [], sure: false};
        try {
          const res = await fetch(A + "webmention-pages", {method: "POST", body, headers: H, credentials: "same-origin",
                                                            signal: ctl.signal});
          if (res.ok && (res.headers.get("content-type") || "").startsWith("application/json")) got = await res.json();
        } catch (e) {
          if (ctl.signal.aborted) return;
        }
        if (st.key !== key) return;
        st.got = got;
        wmApply(box, got);
        if (got.pending && ++tries < WM_TRIES) st.timer = setTimeout(ask, WM_AGAIN_MS);
      };
      st.timer = setTimeout(ask, WM_WAIT_MS);
    }
  }
  for (const kind of ["input", "change"]) document.addEventListener(kind, ev => ev.target.form && wmShown(ev.target.form));
  document.addEventListener("focusout", ev => {  // (a field left: its unfinished link counts now)
    const form = ev.target.form;
    if (form && form.querySelector("[data-wm]")) setTimeout(() => wmShown(form), 0);
  });

  // --- @mentions suggested as they're typed (a compose box's [data-mention]; POST /app/mentions:
  // who an @handle may mean, the people it would link; for a +name, the squares). Arrows choose, Enter or Tab takes, Escape
  // closes; a tap takes one without the box losing focus (the phone's keyboard stays up).
  (() => {
    const AT = /(?:^|[^\w@/+])([@+])([\w.-]{0,64})$/;
    let ta = null, box = null, got = [], on = -1, timer = 0, asked = 0, last = null, inflight = null;
    const token = t => {
      if (t.selectionStart !== t.selectionEnd) return null;
      const m = AT.exec(t.value.slice(0, t.selectionStart));
      return m ? {q: m[1] + m[2], from: t.selectionStart - m[2].length - 1} : null;
    };
    function hide() {
      clearTimeout(timer);
      asked++;
      last = null;
      if (inflight) inflight.abort();
      if (box) box.remove();
      box = null; got = []; on = -1;
      if (ta) { ta.setAttribute("aria-expanded", "false"); ta.removeAttribute("aria-activedescendant"); }
    }
    function place() {
      if (!box || !ta || !ta.isConnected) return hide();
      const r = ta.getBoundingClientRect(), vv = window.visualViewport;
      const bottom = vv ? vv.offsetTop + vv.height : innerHeight, top = vv ? vv.offsetTop : 0;
      box.style.left = scrollX + Math.max(4, r.left) + "px";
      box.style.width = Math.max(200, Math.min(r.width, 380)) + "px";
      const h = box.offsetHeight, up = r.bottom + h + 4 > bottom && r.top - h - 4 >= top;
      box.style.top = scrollY + (up ? r.top - h - 2 : r.bottom + 2) + "px";
    }
    function mark(i) {
      on = i;
      [...box.children].forEach((li, j) => li.setAttribute("aria-selected", j === i ? "true" : "false"));
      ta.setAttribute("aria-activedescendant", "mention-" + i);
      // (within the list only: scrollIntoView would scroll the page too, and a phone then drops
      // its keyboard with the box gone from view)
      const li = box.children[i];
      if (li.offsetTop < box.scrollTop) box.scrollTop = li.offsetTop;
      else if (li.offsetTop + li.offsetHeight > box.scrollTop + box.clientHeight)
        box.scrollTop = li.offsetTop + li.offsetHeight - box.clientHeight;
    }
    function show(list) {
      if (!list.length) return hide();
      got = list;
      if (!box) {
        box = document.createElement("ul");
        box.className = "mention-list";
        box.id = "mention-list";
        box.setAttribute("role", "listbox");
        box.style.top = box.style.left = "0";  // (placed before it's shown: never at the page's end)
        box.addEventListener("pointerdown", ev => ev.preventDefault());  // (the box keeps focus)
        box.addEventListener("mousedown", ev => ev.preventDefault());
        box.addEventListener("click", ev => {
          const li = ev.target.closest("li");
          if (li) take(+li.dataset.i);
        });
        document.body.append(box);
      }
      box.replaceChildren(...list.map((p, i) => {
        const li = document.createElement("li"), b = document.createElement("b"), s = document.createElement("span");
        li.id = "mention-" + i;
        li.dataset.i = i;
        li.setAttribute("role", "option");
        b.textContent = p.name;
        s.textContent = p.insert && p.insert.startsWith("[") ? "" : p.shown || "@" + p.handle;
        li.append(b, " ", s);
        return li;
      }));
      ta.setAttribute("aria-controls", "mention-list");
      ta.setAttribute("aria-expanded", "true");
      place();
      mark(0);
    }
    function take(i) {
      const p = got[i], t = ta && token(ta);
      if (!p || !t) return hide();
      const end = ta.selectionStart;
      hide();
      ta.setRangeText(p.insert || "@" + p.handle + " ", t.from, end, "end");
      ta.dispatchEvent(new Event("input", {bubbles: true}));  // (kept as typed: restore; and this closes)
      ta.focus();
    }
    function ask(t) {
      const key = (ta.dataset.mention || "") + "\n" + t.q;
      if (box && key === last) return place();  // (the same question: the same answer)
      const n = ++asked, form = ta.form;
      const body = new URLSearchParams({csrf: (form && form.elements.csrf || {}).value || "", q: t.q,
                                        in: ta.dataset.mention || ""});  // (a chat: its members first)
      clearTimeout(timer);
      timer = setTimeout(async () => {  // (asked once typing pauses, not at every letter)
        if (inflight) inflight.abort();
        const ctl = inflight = new AbortController();
        try {
          const res = await fetch(A + "mentions", {method: "POST", body, headers: H, credentials: "same-origin",
                                                   signal: ctl.signal});
          const list = res.ok && (res.headers.get("content-type") || "").startsWith("application/json") ? await res.json() : [];
          if (n === asked && document.activeElement === ta) {
            show(Array.isArray(list) ? list : []);
            last = key;
          }
        } catch { if (n === asked) hide(); }
        if (inflight === ctl) inflight = null;
      }, 250);
    }
    document.addEventListener("input", ev => {
      const t = ev.target;
      if (!t.matches || !t.matches("textarea[data-mention]")) return;
      if (ta !== t) { hide(); ta = t; ta.setAttribute("aria-autocomplete", "list"); }
      const tok = token(t);
      if (tok) ask(tok); else hide();
    });
    document.addEventListener("keydown", ev => {
      if (!box || ev.target !== ta || ev.isComposing) return;
      const k = ev.key;
      if (k === "ArrowDown" || k === "ArrowUp") mark((on + (k === "ArrowDown" ? 1 : got.length - 1)) % got.length);
      else if ((k === "Enter" || k === "Tab") && !ev.shiftKey && !ev.ctrlKey && !ev.metaKey && on >= 0) take(on);
      else if (k === "Escape") hide();
      else return;
      ev.preventDefault();
      ev.stopImmediatePropagation();
    }, true);
    document.addEventListener("selectionchange", () => { if (box && document.activeElement === ta && !token(ta)) hide(); });
    document.addEventListener("focusout", ev => { if (ev.target === ta) setTimeout(() => { if (document.activeElement !== ta) hide(); }, 150); });
    addEventListener("resize", place);
    addEventListener("scroll", () => { if (box) place(); }, {passive: true});
    if (window.visualViewport) visualViewport.addEventListener("resize", () => { if (box) place(); });
  })();

  document.addEventListener("visibilitychange", () => { if (!document.hidden && stale) refresh(); });
  setInterval(() => { if (stale) refresh(); }, 3000);

  arrange($("header.site nav.site"));
  localize(document);
  outward(document);
  showApp();
  menuEditors();
  new MutationObserver(ms => {
    for (const m of ms) for (const n of m.addedNodes) if (n.nodeType === 1) {
      localize(n);
      outward(n);
      restore(n);
      previews(n);
      wmShown(n);
      const app = "[data-install], [data-push], [data-share-to]";  // (itself, or inside it)
      if (n.matches && (n.matches(app) || n.querySelector(app))) showApp();
      if (n.matches && (n.matches("[data-menu-edit]") || n.querySelector("[data-menu-edit]"))) menuEditors();
      displays(n);
    }
  }).observe(document.body, {childList: true, subtree: true});
  displays(document);
  restore(document);
  previews(document);
  wmShown(document);
  settle(location.hash);
  // Which app installing from here gives (each projection is one: pwa.APPS): the page's manifest,
  // icons and name, kept in step as pages change in place.
  function installsAs(doc) {
    for (const sel of ["link[rel=manifest]", "link[rel=icon]", "link[rel=apple-touch-icon]",
                       "meta[name=apple-mobile-web-app-title]"]) {
      const want = doc.head && doc.head.querySelector(sel);
      if (!want) continue;
      const have = document.head.querySelector(sel);
      if (!have) document.head.append(want.cloneNode());
      else if (have.outerHTML !== want.outerHTML) have.replaceWith(want.cloneNode());
    }
  }

  // (installable, and the offline page: sw.js; the static app has its own worker)
  if (!window.coulombBase && "serviceWorker" in navigator) navigator.serviceWorker.register("/app/sw.js", {scope: "/app/"});
  if ($("header.site nav")) listen.start();  // (signed in)
  new MutationObserver(() => listen.check()).observe(document.body, {childList: true, subtree: true});
  if (!hadTz && $("main .day, main time") && ours(new URL(location.href))) go(new URL(location.href), false);
})();
