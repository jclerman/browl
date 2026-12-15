// The theme switch in the navigation bar: automatic (the browser's setting), light or dark, remembered in
// localStorage. Loaded in <head>, not deferred, so a remembered theme is applied before the page is first drawn; the
// stylesheet reads `data-theme` on <html>. It shows the switch, which needs this script, only once `data-js` marks
// <html>.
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

  // Apply a theme, "light", "dark" or anything else for automatic, and check its radio once the switch is parsed.
  function show(theme) {
    const known = THEMES.has(theme);
    if (known) {
      root.dataset.theme = theme;
    } else {
      delete root.dataset.theme;
    }
    const radio = document.querySelector(`input[name="theme"][value="${known ? theme : "auto"}"]`);
    if (radio) {
      radio.checked = true;
    }
  }

  root.dataset.js = "";
  show(stored());

  document.addEventListener("DOMContentLoaded", () => {
    const control = document.getElementById("theme-switch");
    if (!control) {
      return;
    }
    show(stored());
    control.addEventListener("change", (event) => {
      const theme = event.target.value;
      show(theme);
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
      show(event.newValue);
    }
  });
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) {
      show(stored());
    }
  });
})();
