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
// - GET /app/events (a long poll) says when chats or posts changed: an open
//   chat or the list of chats updates itself, the menu's count everywhere,
//   and the feed offers the new posts.
// - On a chat page (and the list), these ask for pieces of the page only
//   (X-Part: "<kind>/<id>|chat,aside,compose", "list|rows"); the server
//   answers with just those (X-Fragment: 1), in the same wrappers, or with
//   the whole page when the request landed elsewhere.
"use strict";
(() => {
  const H = {"X-Requested-With": "fetch"};
  const FULL = /^\/app\/(login|signup|logout|join\/|events)/;  // (pages that load the usual way)
  const FEEDS = new Set(["/app/", "/app/everyone"]);
  const touch = matchMedia("(pointer: coarse)").matches;
  const $ = (s, r = document) => r.querySelector(s);
  const busy = new WeakSet();
  let inflight = 0, stale = false;

  const ours = u => u.origin === location.origin && u.pathname.startsWith("/app/") && !FULL.test(u.pathname);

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
  function settle(hash) {
    document.body.classList.toggle("chat-app", !!$(".chat-split"));
    fit();
    const target = hash && hash.length > 1 && document.getElementById(hash.slice(1));
    if (target && target.closest(".thread")) {
      target.scrollIntoView({block: "center"});
      target.classList.add("flash-in");
    } else {
      toEnd();
    }
    if (hash === "#compose") {
      const ta = $(".chat-compose textarea");
      if (ta) ta.focus();
    }
  }

  function replace(sel, from, to) {
    const a = $(sel, from), b = $(sel, to);
    if (a && b) a.replaceWith(b);
    return !!(a && b);
  }

  // Swap the parts of the same open chat: the thread, its heading, the list
  // beside it, and the box (only when `compose`; what's typed carries over
  // unless the new box has its own text, as when editing).
  function swapChat(oldMain, newMain, compose, carry) {
    const ot = $(".chat-main .thread", oldMain);
    const end = !ot || atEnd(ot), top = ot ? ot.scrollTop : 0;
    const sending = compose ? [] : [...oldMain.querySelectorAll(".thread .msg.pending")];  // (not answered yet)
    replace(".chat-main .thread", oldMain, newMain);
    if (sending.length) {  // (unless the message is in already)
      const t = $(".chat-main .thread");
      const mine = [...t.querySelectorAll(".msg.mine")].slice(-5).map(m => m.textContent);
      t.append(...sending.filter(p => !mine.some(m => m.includes(p.firstChild.textContent))));
    }
    replace(".chat-head", oldMain, newMain);
    replace(".chat-aside .chat-rows", oldMain, newMain);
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
    if (location.pathname === "/app/messages" && $(".chat-rows")) return "list|rows";
    return null;
  }

  // Put a fetched page in. how: "nav" (another page: to the top), "form"
  // (after a form: stay where you were), "live" (a change elsewhere: the open
  // chat or the list of chats, and the header), "compose" (reply/edit: the box).
  function swapIn(doc, how, opts = {}) {
    const newMain = $("main", doc), oldMain = $("main");
    if (!newMain || !oldMain || $("meta[http-equiv=refresh]", doc)) return false;
    if (opts.fragment) {  // (pieces of this very page)
      const flash = takeFlash(newMain);
      if (!$(".chat-main")) return replace(".chat-rows", oldMain, newMain);
      const composer = how === "compose" || !!opts.composer;
      swapChat(oldMain, newMain, composer, how === "compose" ? !opts.edit : false);
      const ta = $(".chat-compose textarea");
      if (ta && composer) {
        if (flash && flash.err && opts.sent) ta.value = opts.sent;
        ta.focus();
        ta.setSelectionRange(ta.value.length, ta.value.length);
      }
      return true;
    }
    const newHeader = $("header.site", doc), oldHeader = $("header.site");
    if (newHeader && oldHeader) oldHeader.replaceWith(newHeader);
    document.title = doc.title;
    const flash = takeFlash(newMain);
    if (how === "live") {
      if (sameChat(doc)) swapChat(oldMain, newMain, false);
      else if (!$(".chat-main") && replace(".chat-rows", oldMain, newMain)) { /* the list of chats */ }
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
    oldMain.replaceWith(newMain);
    settle(opts.hash || "");
    if (how === "form") scrollTo(0, y);
    else if (!opts.hash) scrollTo(0, 0);
    return true;
  }

  async function fetchPage(url, init, pieces) {
    inflight++;
    try {
      const headers = pieces ? {...H, "X-Part": pieces} : H;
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

  document.addEventListener("click", ev => {
    if (ev.defaultPrevented || ev.button !== 0 || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return;
    const a = ev.target.closest && ev.target.closest("a[href]");
    if (!a || a.target || a.hasAttribute("download")) return;
    if (a.matches(".thread a.more")) {
      ev.preventDefault();
      openMenu(a);
      return;
    }
    const u = new URL(a.href, location.href);
    if (!ours(u)) return;
    const here = u.pathname === location.pathname;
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

  document.addEventListener("submit", async ev => {
    const form = ev.target;
    if (ev.defaultPrevented || (form.method || "").toLowerCase() !== "post") return;
    const url = new URL(form.action, location.href);
    if (!ours(url)) return;
    ev.preventDefault();
    if (busy.has(form)) return;
    busy.add(form);
    const data = new FormData(form, ev.submitter || undefined);
    const body = form.enctype === "multipart/form-data" ? data : new URLSearchParams(data);
    const composer = form.classList.contains("chat-compose");
    const sent = composer ? (form.text && form.text.value) || "" : "";
    if (composer && !form.hasAttribute("data-edit") && sent.trim()) {
      pending(form, sent.trim());
      form.text.value = "";
    }
    closeMenus(false);  // (what's fetched replaces it)
    form.classList.add("busy");
    try {
      const {res, doc, text, fragment} = await fetchPage(url.href, {method: "POST", body},
                                                         part(composer ? "chat,aside,compose" : "chat,aside"));
      if (!doc) {
        if (res.status === 403) location.reload();  // (a stale form: the page is old)
        else toast(text || "Something went wrong.", true);
        if (sent) form.text.value = sent;
        return;
      }
      const at = new URL(res.url);
      const moved = at.pathname !== location.pathname;
      if (!swapIn(doc, moved && !fragment ? "nav" : "form", {composer, sent, hash: at.hash, fragment})) {
        location.href = res.url;
        return;
      }
      if (moved) history.pushState(null, "", at.href);
      else if (at.search !== location.search) history.replaceState(null, "", at.href);
      if (moved) listen.restart();
    } catch {
      toast("Couldn't reach the server.", true);
      if (sent) form.text.value = sent;
      const p = $(".msg.pending");
      if (p) p.remove();
    } finally {
      busy.delete(form);
      form.classList.remove("busy");
    }
  });

  // Enter sends; Shift+Enter (and Enter on a touch screen) is a new line.
  document.addEventListener("keydown", ev => {
    if (ev.key === "Escape") closeMenus();
    const ta = ev.target;
    if (ev.key !== "Enter" || ev.shiftKey || ev.isComposing || touch) return;
    if (!ta.matches || !ta.matches(".chat-compose textarea")) return;
    ev.preventDefault();
    if (ta.value.trim()) ta.form.requestSubmit();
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
    const a = $("header.site a[href='/app/messages']");
    if (!a) return;
    let b = $("b.dot", a);
    if (!n) { if (b) b.remove(); return; }
    if (!b) { b = document.createElement("b"); b.className = "dot"; a.append(" ", b); }
    b.textContent = n;
  }

  function newPosts() {
    if ($(".new-posts")) return;
    const b = document.createElement("button");
    b.className = "new-posts";
    b.textContent = "New posts";
    b.addEventListener("click", () => { b.remove(); go(new URL(location.href), false); });
    document.body.append(b);
  }

  const sleep = ms => new Promise(r => setTimeout(r, ms));

  const listen = (() => {
    let seen = null, run = 0;
    async function loop(me) {
      let fails = 0;
      while (me === run) {
        const q = new URLSearchParams();
        const chat = $(".chat-main");
        if (chat) q.set("c", chat.dataset.chat);
        if (seen) { q.set("chat", seen.chat); q.set("posts", seen.posts); }
        let got;
        try {
          const res = await fetch("/app/events?" + q, {headers: H, credentials: "same-origin"});
          if (!res.ok || !(res.headers.get("content-type") || "").startsWith("application/json")) throw 0;
          got = await res.json();
          fails = 0;
        } catch {
          await sleep(Math.min(60000, 3000 * 2 ** fails++));
          continue;
        }
        if (me !== run) return;
        badge(got.unread);
        if (seen && got.chat !== seen.chat && ($(".chat-main") || $(".chat-rows"))) refresh();
        if (seen && got.posts !== seen.posts && FEEDS.has(location.pathname)) newPosts();
        seen = {chat: got.chat, posts: got.posts};
      }
    }
    return {
      start() { loop(++run); },
      restart() { run++; seen = null; loop(run); },
    };
  })();

  document.addEventListener("visibilitychange", () => { if (!document.hidden && stale) refresh(); });
  setInterval(() => { if (stale) refresh(); }, 3000);

  settle(location.hash);
  if ($("header.site nav")) listen.start();  // (signed in)
})();
