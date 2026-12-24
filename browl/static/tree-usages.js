// The property trees' usage counts (DESIGN.md §2.9 "Usage counts"), on tree pages and in the hierarchy column: whether
// they show, off by default, is remembered, and set on <html>, which the stylesheet reads. Loaded in <head>, not
// deferred, so it's applied before the page is first drawn; and on every page, as the hash-IRI script moves entity pages
// into others.
(() => {
  "use strict";
  const USAGES_KEY = "browl.treeUsages"; // only "true" shows them
  const { remembered, onStale } = window.browl;

  function restore() {
    document.documentElement.toggleAttribute("data-tree-usages", remembered(USAGES_KEY) === "true");
  }

  restore();
  onStale([USAGES_KEY], restore);

  // The link to reload a page whose counts weren't ready: a reload, unlike a visit to the same address, keeps one's
  // place (`tree.js`) and the address's fragment.
  document.addEventListener("click", (event) => {
    const modified = event.ctrlKey || event.metaKey || event.shiftKey || event.altKey;
    if (!modified && event.target.closest?.("a[data-reload]")) {
      event.preventDefault();
      location.reload();
    }
  });
})();
