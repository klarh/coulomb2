// This device's display (Settings → App → Display): the column's width, the text's size and the
// theme, kept in this browser (localStorage) and never sent. Loaded without defer, so the classes
// are on <html> before the page draws; app.js fills the form and saves what's chosen.
"use strict";
(() => {
  const KEY = "coulomb-display";
  // (each choice's first value is the usual one: no class)
  const CHOICES = {width: ["normal", "narrow", "wide", "full"], text: ["normal", "small", "large", "larger"],
                   theme: ["system", "light", "dark"]};
  const PREFIX = {width: "dw-", text: "ds-", theme: "dt-"};

  function get() {
    try {
      const v = JSON.parse(localStorage.getItem(KEY) || "{}");
      return v && typeof v === "object" ? v : {};
    } catch { return {}; }
  }

  function apply(v) {
    const c = document.documentElement.classList;
    for (const [k, opts] of Object.entries(CHOICES)) {
      for (const o of opts) c.remove(PREFIX[k] + o);
      if (opts.includes(v[k]) && v[k] !== opts[0]) c.add(PREFIX[k] + v[k]);
    }
  }

  function set(k, value) {
    if (!CHOICES[k] || !CHOICES[k].includes(value)) return;
    const v = {...get(), [k]: value};
    if (value === CHOICES[k][0]) delete v[k];
    try { localStorage.setItem(KEY, JSON.stringify(v)); } catch { /* (for this page only) */ }
    apply(v);
  }

  apply(get());
  window.coulombDisplay = {get, set, CHOICES};
})();
