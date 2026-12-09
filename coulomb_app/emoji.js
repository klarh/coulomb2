// The web front end's one script (served at /app/emoji.js; everything works
// without it): a reaction's text bar shows matching emoji as you type. Click
// one to react with it; Enter (or React) reacts with the text itself.
//
//   <form ...><input name=custom data-emoji-search ...><button>React</button>
//   <div class=candidates data-limit=24></div></form>
//
// data-tone on the form: a skin tone 1-5 for the emoji that take one.
// data-grid on the form: the id of a grid to hide while searching (the
// picker page, whose results then cover every group). The search is
// microblog.emoji.search's: every word in the name, names starting with
// the first word first.
"use strict";
(() => {
  const TONES = ["", "\u{1F3FB}", "\u{1F3FC}", "\u{1F3FD}", "\u{1F3FE}", "\u{1F3FF}"];
  let data = null;  // [[emoji, name, takes a tone], ...] from /app/emoji.json
  let loading = null;

  function load() {
    if (data) return Promise.resolve(data);
    loading = loading || fetch((window.coulombBase || "/app/") + "emoji.json").then(r => r.json()).then(d => (data = d));
    return loading;
  }

  function withTone(e, tone, takes) {
    if (!tone || !takes) return e;
    const cps = Array.from(e);
    const rest = cps.slice(1);
    if (rest[0] === "️") rest.shift();
    return cps[0] + TONES[tone] + rest.join("");
  }

  function search(q, limit) {
    const words = q.toLowerCase().split(/\s+/).filter(Boolean);
    if (!words.length) return [];
    const hits = data.filter(([, name]) => words.every(w => name.toLowerCase().includes(w)));
    const rank = ([, name]) => {
      const n = name.toLowerCase();
      return (n.startsWith(words[0]) ? 0 : 2) + ((" " + n).includes(" " + words[0]) ? 0 : 1);
    };
    return hits.map((h, i) => [rank(h), i, h]).sort((a, b) => a[0] - b[0] || a[1] - b[1])
      .slice(0, limit).map(x => x[2]);
  }

  async function update(input) {
    const form = input.form;
    const box = form.querySelector(".candidates");
    if (!box) return;
    const q = input.value;
    const grid = form.dataset.grid ? document.getElementById(form.dataset.grid) : null;
    if (!q.trim()) {
      box.replaceChildren();
      if (grid) grid.hidden = false;
      return;
    }
    await load();
    if (input.value !== q) return;  // (typed on meanwhile)
    const tone = Number(form.dataset.tone || 0);
    const hits = search(q, Number(box.dataset.limit || 24));
    box.replaceChildren(...hits.map(([e, name, takes]) => {
      const b = document.createElement("button");
      b.className = "quiet";
      b.name = "key";
      b.value = b.textContent = withTone(e, tone, takes);
      b.title = name;
      return b;
    }));
    if (grid) grid.hidden = true;
  }

  document.addEventListener("input", ev => {
    if (ev.target.matches && ev.target.matches("input[data-emoji-search]")) update(ev.target);
  });
  document.addEventListener("focusin", ev => {  // (fetch the list while they start typing)
    if (ev.target.matches && ev.target.matches("input[data-emoji-search]")) load();
  });
  document.documentElement.classList.add("js");
})();
