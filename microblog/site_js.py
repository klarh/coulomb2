"""site.js: progressive enhancement for a published site. Every page works
without it (crawlers, readers without JS, hosts that sandbox scripts, as
coulomb-serve's content host does: its sites share an origin); with it:

  * search over the site's search shards (`search.json` names the newest; one
    per feed page, each naming the next older, so a new post rewrites one shard),
    results shown as they arrive; `#tag` terms match tags;
  * older pages load as the reader reaches the end of a list;
  * links within the site are fetched on hover and swapped in place (header and
    main), with history kept, so browsing doesn't reload the page;
  * a Top page can be ordered by the reader's own weights (kept in this browser),
    scored from the months' raw values against the site's table (design C.RK.7):
    the posts the writer's list doesn't show come from their own pages (as a list shows
    them: an article's summary, which its page keeps in a template), their reply
    trees cut to a list's (the newest FEED_WIDTH a level, FEED_DEPTH levels).

Kept as a string so every build (wheel, pyz, Nuitka, Pyodide) carries it."""

import json

from .rank import AXES, SITE_AXES
from .render import FEED_DEPTH, FEED_WIDTH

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

// --- Top: the reader's own order (design C.RK) ------------------------------------------
const AXES = __SITE_AXES__;
const MINE = "coulomb.top-weights";
const FEED_DEPTH = __FEED_DEPTH__, FEED_WIDTH = __FEED_WIDTH__;  // (a list's reply trees, as render.py has them)

function pct(ref, x) {  // (mid-rank: rank.percentile)
  if (!ref || !ref.length) return 0.5;
  let lo = 0, hi = ref.length;
  while (lo < hi) { const m = (lo + hi) >> 1; if (ref[m] < x) lo = m + 1; else hi = m; }
  let up = lo, top = ref.length;
  while (up < top) { const m = (up + top) >> 1; if (ref[m] <= x) up = m + 1; else top = m; }
  return (lo + up) / (2 * ref.length);
}

function topScore(raw, created, table, milli) {  // (rank.site_score, in millionths)
  const age = table.at - created, ages = table.ages;
  let i = ages.findIndex((a) => Math.max(age, 0) <= a);
  if (i < 0) i = ages.length - 1;
  let s = 0;
  for (const [a, m] of Object.entries(milli)) {
    let p = 0.5;
    if (table.post[a]) p = pct(table.post[a], raw[a]);
    else if (table.engagement[a] && age >= 0) p = pct(table.engagement[a][i], raw[a][i]);
    s += (m / 1000) * p;
  }
  return Math.round(s * 1e6);
}

function mine() {
  try {
    const w = JSON.parse(localStorage.getItem(MINE) || "null");
    return w && typeof w === "object" && Object.keys(w).length ? w : null;
  } catch (e) { return null; }
}

function moreLink(card, text) {  // (render.branch's and rest_html's: to the post's own page)
  const href = card && card.querySelector("a.u-url"), d = el("div", "more");
  if (href) { const a = el("a", "", text); a.href = href.href; d.append(a); }
  return d;
}

function cut(tree, level) {  // (a post page's reply tree, as a list shows it: render.py's feed-tree)
  const all = [...tree.children].filter((b) => b.matches("details.branch"));
  const gone = all.slice(0, Math.max(0, all.length - FEED_WIDTH));
  for (const b of gone) b.remove();
  for (const b of all.slice(gone.length)) {
    const card = b.querySelector(":scope > article.card"), kids = b.querySelector(":scope > .replies");
    for (const m of b.querySelectorAll(":scope > .more")) m.remove();
    if (!kids) continue;
    if (level + 1 < FEED_DEPTH) {
      const rest = cut(kids, level + 1);
      if (rest) b.append(moreLink(card, `${rest} more repl${rest === 1 ? "y" : "ies"} →`));
    } else {
      kids.remove();
      b.append(moreLink(card, "Continue this thread →"));
    }
  }
  return gone.length;
}

async function topOrder(page, milli, theirs) {
  const n = Number(page.dataset.n) || 20;
  const [table, ...months] = await Promise.all(
    ["rank/table.json", ...page.dataset.rank.split(" ").filter(Boolean)].map((f) => get(new URL(f, root).href, true)));
  const rows = months.flatMap((m) => m.posts).map(([path, created, raw]) => [topScore(raw, created, table, milli), created, path]);
  rows.sort((x, y) => y[0] - x[0] || y[1] - x[1]);
  const cards = await Promise.all(rows.slice(0, n).map(async ([, , path]) => {
    const id = "t-" + path.replace(/^post\//, "").replace(/\.html$/, "");
    const had = theirs.get(id);
    if (had) return had.cloneNode(true);
    try {
      const url = new URL(path, root).href, doc = await get(url);
      const sum = doc.querySelector("template.summary"), card = sum ? sum.content.firstElementChild : doc.querySelector(".focus > *");
      if (!card) return null;
      const t = el("div", "post-thread"), replies = doc.querySelector(".replies-section > .tree");
      t.id = id;
      t.append(absolute(document.importNode(card, true), url));
      if (replies) {
        const tree = absolute(document.importNode(replies, true), url), rest = cut(tree, 0);
        if (rest) tree.append(moreLink(t.firstChild, `${rest} more repl${rest === 1 ? "y" : "ies"} →`));
        if (tree.children.length) t.append(tree);
      }
      return t;
    } catch (e) { return null; }
  }));
  if (!page.isConnected) return;
  for (const t of page.querySelectorAll(":scope > .post-thread, :scope > .gone")) t.remove();
  page.append(...cards.filter(Boolean));
}

function top() {
  const page = document.querySelector("main .page[data-rank]");
  if (!page || page.querySelector("form.top-order")) return;
  const theirs = new Map([...page.querySelectorAll(":scope > .post-thread")].map((t) => [t.id, t.cloneNode(true)]));
  let writer = {};
  try { writer = JSON.parse(page.dataset.weights || "{}"); } catch (e) {}
  const form = el("form", "top-order"), box = el("details"), fields = el("div", "look-fields");
  box.append(el("summary", "", "Your order"), form);
  const start = mine() || writer;
  for (const [name, label] of AXES) {
    const l = el("label", "", label + " "), i = el("input");
    Object.assign(i, {type: "number", name, min: -1, max: 1, step: 0.1, value: (start[name] || 0) / 1000});
    l.append(i);
    fields.append(l);
  }
  const apply = el("button", "", "Order"), back = el("button", "", "The writer's");
  back.type = "button";
  form.append(fields, apply, back);
  form.addEventListener("submit", (e) => {
    e.preventDefault();
    const w = {};
    for (const [name] of AXES) {
      const v = Math.max(-1, Math.min(1, Number(form.elements.namedItem(name).value) || 0));
      if (v) w[name] = Math.round(v * 1000);
    }
    if (Object.keys(w).length) localStorage.setItem(MINE, JSON.stringify(w)); else localStorage.removeItem(MINE);
    topOrder(page, Object.keys(w).length ? w : writer, theirs).catch(() => {});
  });
  back.addEventListener("click", () => {
    localStorage.removeItem(MINE);
    for (const [name] of AXES) form.elements.namedItem(name).value = (writer[name] || 0) / 1000;
    for (const t of page.querySelectorAll(":scope > .post-thread")) t.remove();
    page.append(...[...theirs.values()].map((t) => t.cloneNode(true)));
  });
  page.querySelector(":scope > p.muted").after(box);
  if (mine()) topOrder(page, mine(), theirs).catch(() => {});
}

function setup() {
  searchBox();
  endless();
  top();
}

// ← → step through a picture post's neighbors (its nav.step), as its links do
document.addEventListener("keydown", (ev) => {
  const rel = {ArrowLeft: "prev", ArrowRight: "next"}[ev.key];
  const t = ev.target;
  if (!rel || ev.altKey || ev.ctrlKey || ev.metaKey || ev.shiftKey || ev.defaultPrevented ||
      (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName)))) return;
  const a = document.querySelector(`nav.step a[rel=${rel}]`);
  if (a) { ev.preventDefault(); a.click(); }
});

history.replaceState(history.state || {}, "");
setup();
})();
""".replace("__SITE_AXES__", json.dumps([[a, AXES[a].label] for a in SITE_AXES])) \
    .replace("__FEED_DEPTH__", str(FEED_DEPTH)).replace("__FEED_WIDTH__", str(FEED_WIDTH))
