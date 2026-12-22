// The columns of trees' counts (DESIGN.md §2.9 "Counts"): the bars' scale, log or linear, for tree pages and the
// hierarchy column alike, and the names' width on tree pages. Both are remembered, and set on <html>, which the
// stylesheet reads. Loaded in <head>, not deferred, so they're applied before the page is first drawn. Tree pages have
// the controls, a select and a divider, which work once the page is parsed.
(() => {
  "use strict";
  const SCALE_KEY = "browl.treeScale";
  const LINEAR = "linear"; // the only scale stored: anything else is the default, log
  const WIDTH_KEY = "browl.treeNameWidth";
  const root = document.documentElement;
  const { remember, remembered, rememberedWidth, onStale } = window.browl; // `divider` is loaded later

  // Apply the remembered scale, and show it in the select once that's parsed.
  function showScale() {
    root.dataset.treeScale = remembered(SCALE_KEY) === LINEAR ? LINEAR : "log";
    const select = document.getElementById("tree-scale");
    if (select) {
      select.value = root.dataset.treeScale;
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
    showScale();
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
  onStale([SCALE_KEY, WIDTH_KEY], restore);

  document.addEventListener("DOMContentLoaded", () => {
    showScale();
    const handle = document.querySelector(".tree-divider");
    if (handle) {
      setUpDivider(handle);
    }
  });

  document.addEventListener("change", (event) => {
    if (event.target.id === "tree-scale") {
      root.dataset.treeScale = event.target.value;
      remember(SCALE_KEY, event.target.value);
    }
  });
})();
