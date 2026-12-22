// Preferences remembered in the browser, in localStorage, each under its `browl.…` key, for the scripts that apply
// them (search.js keeps its settings, stored as JSON, itself). Loaded first, in <head>, not deferred, so they can be
// applied before the page is first drawn. The scripts' only global is `browl`, which holds what they share.
window.browl = (() => {
  "use strict";

  // Remember a key's value, or forget it if null. If storage fails, e.g. blocked, it isn't remembered.
  function remember(key, value) {
    try {
      if (value === null) {
        localStorage.removeItem(key);
      } else {
        localStorage.setItem(key, value);
      }
    } catch {
      // not remembered
    }
  }

  // A key's value: null if none is stored, undefined if storage fails.
  function remembered(key) {
    try {
      return localStorage.getItem(key);
    } catch {
      return undefined;
    }
  }

  // A width remembered under a key, in px; null if none is, or what's stored isn't a positive number.
  function rememberedWidth(key) {
    const stored = Number(remembered(key) ?? NaN);
    return Number.isFinite(stored) && stored > 0 ? stored : null;
  }

  // Call `restore` when the page may show another state than the one remembered: on another tab's change of one of
  // these keys, and on a page from the back-forward cache, since when another page may have changed one.
  function onStale(keys, restore) {
    window.addEventListener("storage", (event) => {
      if (keys.includes(event.key)) {
        restore();
      }
    });
    window.addEventListener("pageshow", (event) => {
      if (event.persisted) {
        restore();
      }
    });
  }

  // The root's font size, in px, as the stylesheet gives widths in rem.
  const rem = () => parseFloat(getComputedStyle(document.documentElement).fontSize);

  return { remember, remembered, rememberedWidth, onStale, rem };
})();
