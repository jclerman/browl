// The columns of trees' counts (DESIGN.md §2.9 "Counts"): how the bars are drawn, for tree pages and the hierarchy
// column alike; whether the hierarchy column shows the counts; and the names' width on tree pages. Each is remembered,
// and set on <html>, which the stylesheet reads. Loaded in <head>, not deferred, so they're applied before the page is
// first drawn; the page's controls show what's set there.
(() => {
  "use strict";
  const SCALE_KEY = "browl.treeScale";
  const SCALES = ["log", "linear", "none"]; // the first is the default, for anything else stored too
  const COUNTS_KEY = "browl.hierarchyCounts"; // only "false" hides them
  const WIDTH_KEY = "browl.treeNameWidth";
  const root = document.documentElement;
  const { remember, remembered, rememberedWidth, onStale } = window.browl; // `divider` is loaded later

  const setScale = (scale) => {
    root.dataset.treeScale = SCALES.includes(scale) ? scale : SCALES[0];
  };
  const setCounts = (shown) => {
    root.dataset.hierarchyCounts = shown ? "shown" : "hidden";
  };

  // Show what's set in the page's controls, if it has them. Only a change is written, as a list may be open.
  function showChoices() {
    const scale = document.getElementById("tree-scale");
    if (scale && scale.value !== root.dataset.treeScale) {
      scale.value = root.dataset.treeScale;
    }
    const counts = document.getElementById("tree-counts-shown");
    if (counts) {
      counts.checked = root.dataset.hierarchyCounts === "shown";
    }
  }

  // Set the names' width, in px, or if null, fit the names.
  function setNameWidth(width) {
    if (width === null) {
      delete root.dataset.treeNames;
      root.style.removeProperty("--tree-name-width");
    } else {
      root.dataset.treeNames = "sized";
      root.style.setProperty("--tree-name-width", `${width}px`);
    }
  }

  function restore() {
    setScale(remembered(SCALE_KEY));
    setCounts(remembered(COUNTS_KEY) !== "false");
    showChoices();
    setNameWidth(rememberedWidth(WIDTH_KEY));
  }

  function setUpDivider(handle) {
    const table = handle.parentElement;
    const card = table.parentElement;
    const names = table.querySelector(".tree-headings");
    const counts = names.querySelector(".tree-counts");
    const countsWidth = () => counts.getBoundingClientRect().width;
    window.browl.divider(handle, {
      key: WIDTH_KEY,
      width: () => table.getBoundingClientRect().width - countsWidth(),
      bounds: () => {
        const low = parseFloat(getComputedStyle(names).getPropertyValue("--tree-name-min")) * window.browl.rem();
        const style = getComputedStyle(card);
        const room = card.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
        return [low, Math.max(low, room - countsWidth())];
      },
      apply: setNameWidth,
      resizing: [table, card],
    });
  }

  restore();
  onStale([SCALE_KEY, COUNTS_KEY, WIDTH_KEY], restore);

  // The controls come later: parsed, or with an entity's page that the hash-IRI script moves in.
  new MutationObserver(showChoices).observe(root, { childList: true, subtree: true });

  document.addEventListener("DOMContentLoaded", () => {
    const handle = document.querySelector(".tree-divider");
    if (handle) {
      setUpDivider(handle);
    }
  });

  document.addEventListener("change", (event) => {
    if (event.target.id === "tree-scale") {
      setScale(event.target.value);
      remember(SCALE_KEY, event.target.value);
    } else if (event.target.id === "tree-counts-shown") {
      setCounts(event.target.checked);
      remember(COUNTS_KEY, String(event.target.checked));
    }
  });
})();
