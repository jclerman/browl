// The theme switch in the navigation bar: automatic (the browser's setting), light or dark, remembered in
// localStorage. Loaded in <head>, not deferred, so a remembered theme is applied before the page is first drawn; the
// stylesheet reads `data-theme` on <html>. The switch is hidden in the markup, as it needs this script.
(() => {
  "use strict";
  const KEY = "browl.theme";
  const THEMES = new Set(["light", "dark"]);
  const root = document.documentElement;

  function stored() {
    try {
      return localStorage.getItem(KEY);
    } catch {
      return null;
    }
  }

  // Apply a theme: "light", "dark", or anything else for automatic.
  function apply(theme) {
    if (THEMES.has(theme)) {
      root.dataset.theme = theme;
    } else {
      delete root.dataset.theme;
    }
  }

  function check(theme) {
    const value = THEMES.has(theme) ? theme : "auto";
    for (const radio of document.querySelectorAll('input[name="theme"]')) {
      radio.checked = radio.value === value;
    }
  }

  apply(stored());

  document.addEventListener("DOMContentLoaded", () => {
    const control = document.getElementById("theme-switch");
    if (!control) {
      return;
    }
    check(stored());
    control.hidden = false;
    control.addEventListener("change", (event) => {
      const theme = event.target.value;
      apply(theme);
      try {
        if (THEMES.has(theme)) {
          localStorage.setItem(KEY, theme);
        } else {
          localStorage.removeItem(KEY);
        }
      } catch {
        // not remembered
      }
    });
  });

  // Another tab's choice, or one made on another page before going back to this one.
  window.addEventListener("storage", (event) => {
    if (event.key === KEY) {
      apply(event.newValue);
      check(event.newValue);
    }
  });
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) {
      apply(stored());
      check(stored());
    }
  });
})();
