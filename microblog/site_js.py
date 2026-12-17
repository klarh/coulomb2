"""site.js: progressive enhancement for a published site. Every page works
without it (crawlers, readers without JS, hosts that sandbox scripts, as
coulomb-serve's content host does: its sites share an origin); with it:

  * search over the site's search shards (`search.json` names the newest; one
    per feed page, each naming the next older, so a new post rewrites one shard),
    results shown as they arrive; `#tag` terms match tags;
  * older pages load as the reader reaches the end of a list;
  * links within the site are fetched on hover and swapped in place (header and
    main), with history kept, so browsing doesn't reload the page.

Kept as a string so every build (wheel, pyz, Nuitka, Pyodide) carries it."""

SITE_JS = r"""(() => {
"use strict";
if (!window.fetch || !window.DOMParser || !history.pushState) return;
const root = new URL(".", document.currentScript.src).href;
const docs = new Map();
const parse = (t) => new DOMParser().parseFromString(t, "text/html");

function get(url, json) {
  const key = (json ? "j:" : "d:") + url.split("#")[0];
  if (!docs.has(key)) {
    const p = fetch(url.split("#")[0]).then((r) => {
      if (!r.ok) throw new Error(String(r.status));
      return json ? r.json() : r.text().then(parse);
    });
    p.catch(() => docs.delete(key));
    docs.set(key, p);
    if (docs.size > 80) docs.delete(docs.keys().next().value);
  }
  return docs.get(key);
}

const ours = (a) => a && a.href && !a.target && !a.hasAttribute("download") &&
  a.href.startsWith(root) && a.pathname.endsWith(".html");

function absolute(node, base) {  // (nodes moved from a page at another depth keep their links)
  for (const el of node.querySelectorAll("[href],[src]")) {
    for (const at of ["href", "src"]) {
      const v = el.getAttribute(at);
      if (v !== null && !/^[a-z]+:|^#/i.test(v)) el.setAttribute(at, new URL(v, base).href);
    }
  }
  return node;
}

// --- in-place navigation --------------------------------------------------------------
let here = location.pathname;

async function go(url, push) {
  let doc;
  try { doc = await get(url); } catch (e) { location.href = url; return; }
  const main = doc.querySelector("main"), head = doc.querySelector("header.site");
  const sheets = (d, base) => [...d.querySelectorAll("link[rel=stylesheet]")].map((l) => new URL(l.getAttribute("href"), base).href).join(" ");
  if (!main || !head || sheets(doc, url) !== sheets(document, location.href)) { location.href = url; return; }  // (another part's pages)
  if (push) history.pushState({}, "", url);
  here = location.pathname;
  document.title = doc.title;
  document.querySelector("header.site").replaceWith(document.importNode(head, true));
  document.querySelector("main").replaceWith(document.importNode(main, true));
  saved = null;
  const id = decodeURIComponent(new URL(url).hash.slice(1));
  const target = id && document.getElementById(id);
  if (target) target.scrollIntoView(); else if (push) scrollTo(0, 0);
  setup();
}

document.addEventListener("click", (e) => {
  if (e.defaultPrevented || e.button || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
  const a = e.target.closest && e.target.closest("a");
  if (!ours(a) || (a.pathname === location.pathname && a.hash)) return;
  e.preventDefault();
  go(a.href, true);
});
addEventListener("popstate", () => { if (location.pathname !== here) go(location.href, false); });

let hover = null;
document.addEventListener("pointerover", (e) => {
  const a = e.target.closest && e.target.closest("a");
  clearTimeout(hover);
  if (ours(a)) hover = setTimeout(() => get(a.href).catch(() => {}), 80);
});

// --- endless lists ---------------------------------------------------------------------
let seen = null;

function endless() {
  if (seen) seen.disconnect();
  const pager = document.querySelector("main nav.pager");
  const older = pager && pager.querySelector("a[rel=next]");
  if (!older || !window.IntersectionObserver) return;
  seen = new IntersectionObserver(async (es) => {
    if (!es.some((x) => x.isIntersecting)) return;
    seen.disconnect();
    let doc;
    try { doc = await get(older.href); } catch (e) { return; }
    const next = doc.querySelector("main nav.pager");
    if (!next || !pager.isConnected) return;
    const more = document.createDocumentFragment();
    for (const n of next.parentNode.children) {
      if (n !== next && !/^H\d$/.test(n.tagName)) more.append(absolute(document.importNode(n, true), older.href));
    }
    pager.before(more);
    pager.replaceWith(absolute(document.importNode(next, true), older.href));
    endless();
  }, {rootMargin: "800px"});
  seen.observe(pager);
}

// --- search ----------------------------------------------------------------------------
let saved = null, run = 0, timer = null;
const MAX = 100;

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}

function excerpt(text, words) {  // (built from text nodes: nothing a post says becomes markup)
  const low = text.toLowerCase();
  const at = Math.max(0, Math.min(...words.map((w) => low.indexOf(w)).filter((i) => i >= 0), text.length) - 60);
  const part = (at ? "…" : "") + text.slice(at, at + 240) + (at + 240 < text.length ? "…" : "");
  const out = el("div", "text");
  const re = words.length ? new RegExp(words.map((w) => w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|"), "gi") : null;
  let last = 0;
  if (re) for (const m of part.matchAll(re)) {
    out.append(part.slice(last, m.index), el("mark", "", m[0]));
    last = m.index + m[0].length;
  }
  out.append(part.slice(last));
  return out;
}

async function search(q) {
  const me = ++run;
  const terms = q.toLowerCase().split(/\s+/).filter(Boolean);
  const tags = terms.filter((t) => t.startsWith("#") && t.length > 1).map((t) => t.slice(1));
  const words = terms.filter((t) => !t.startsWith("#"));
  const main = document.querySelector("main");
  if (!saved) saved = main.cloneNode(true);
  const list = el("div", "page"), status = el("p", "gone", "Searching…");
  list.append(el("h2", "", "Search"), status);
  main.replaceChildren(list);
  let n = 0;
  try {
    // (the Posts' shards, and the Articles' when they're kept apart: each chain newest first,
    // read in turn; what's found goes in by time)
    const idx = await get(new URL("search.json", root).href, true);
    for (let shard of [idx.newest, idx.articles]) {
      let found = 0;
      while (shard && found < MAX) {
        const got = await get(new URL(shard, root).href, true);
        if (me !== run) return;
        shard = got.older;
        if (shard) get(new URL(shard, root).href, true).catch(() => {});  // (the next one, while this is read)
        for (const [path, ms, text, ptags] of got.posts) {
          const low = text.toLowerCase(), pt = (ptags || []).map((t) => t.toLowerCase());
          if (!words.every((w) => low.includes(w)) || !tags.every((t) => pt.includes(t))) continue;
          const card = el("article", "card"), body = el("div", "body"), meta = el("div", "meta");
          const a = el("a", "", new Date(ms).toISOString().slice(0, 16).replace("T", " "));
          a.href = new URL(path, root).href;
          card.dataset.ms = ms;
          meta.append(a);
          body.append(meta, excerpt(text, words));
          card.append(body);
          const later = [...list.querySelectorAll("article.card")].find((c) => Number(c.dataset.ms) < ms);
          (later || status).before(card);
          if (++found >= MAX) break;
        }
      }
      n += found;
    }
    for (const extra of [...list.querySelectorAll("article.card")].slice(MAX)) extra.remove();
  } catch (e) {
    if (me === run) status.textContent = "Search isn't available here.";
    return;
  }
  if (me === run) status.textContent = n ? (n >= MAX ? `The newest ${MAX}.` : "") : "Nothing found.";
}

function searchBox() {
  const nav = document.querySelector("nav.site");
  if (!nav || nav.querySelector("input[type=search]")) return;
  const box = el("input");
  box.type = "search";
  box.placeholder = "Search";
  box.setAttribute("aria-label", "Search");
  box.addEventListener("input", () => {
    clearTimeout(timer);
    const q = box.value.trim();
    if (q.length < 2) {
      run++;
      if (saved) { document.querySelector("main").replaceWith(saved); saved = null; endless(); }
      return;
    }
    timer = setTimeout(() => search(q), 200);
  });
  nav.append(box);
}

function setup() {
  searchBox();
  endless();
}

history.replaceState(history.state || {}, "");
setup();
})();
"""
