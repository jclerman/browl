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

  // A choice that's on or off, off by default, remembered under a key, where only "true" is on. Its checkbox, if the page
  // has it, by its id, shows it and changes it. Returns:
  //   key: The key.
  //   isOn: Returns whether it's on.
  //   restore: Goes back to what's remembered; to be called when that may have changed (`onStale`), and once the
  //     checkbox is parsed, to check it before it's drawn.
  //   onChange: Has a function called each time the checkbox changes it. Restoring calls none, so that a script can
  //     restore several choices, then act once.
  function choice(key, id) {
    const followers = [];
    let on = false;

    function restore() {
      on = remembered(key) === "true";
      const checkbox = document.getElementById(id);
      if (checkbox) {
        checkbox.checked = on;
      }
    }

    restore();
    document.addEventListener("change", (event) => {
      if (event.target.id === id) {
        on = event.target.checked;
        remember(key, String(on));
        for (const follower of followers) {
          follower();
        }
      }
    });

    return { key, isOn: () => on, restore, onChange: (follower) => followers.push(follower) };
  }

  // The root's font size, in px, as the stylesheet gives widths in rem.
  const rem = () => parseFloat(getComputedStyle(document.documentElement).fontSize);

  return { remember, remembered, rememberedWidth, onStale, choice, rem };
})();
