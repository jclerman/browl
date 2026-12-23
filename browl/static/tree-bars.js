// A tree page's bars (DESIGN.md §2.9 "Bars"): the switch that shows them, off by default, their scale, linear by
// default, and where they start. All are remembered, and set on <html>, which the stylesheet reads. Loaded in <head>, not deferred, so they're applied
// before the page is first drawn.
(() => {
  "use strict";
  const BARS_KEY = "browl.treeBars"; // only "true" shows them
  const SCALE_KEY = "browl.treeBarsScale"; // only "log" isn't linear
  const START_KEY = "browl.treeBarsStart";
  const DEFAULT_MOST = 25; // rem, the furthest they start by default
  const TOP_ROWS = ["", '> [role="group"]:not([hidden]) > li '] // the first two levels'
    .map((level) => `:scope > li ${level}> .tree-row`)
    .join();
  const root = document.documentElement;
  const { remember, remembered, rememberedWidth, onStale, divider, rem } = window.browl;

  const shown = () => root.hasAttribute("data-tree-bars");
  const right = (element) => element.getBoundingClientRect().right;
  const childrenOf = (row) => row.querySelector(":scope > .tree-counts .tree-children");
  const nameOf = (row) => row.querySelector(':scope > [role="treeitem"]');

  let handle = null; // once it's parsed, as the tree is by then
  let updateHandle = null;
  let defaultStart = null; // px, once measured

  // Where the tree's rows start, in the window.
  function treeLeft(tree) {
    return tree.getBoundingClientRect().left + parseFloat(getComputedStyle(tree).paddingLeft);
  }

  // One of the stylesheet's lengths in rem, in px.
  const length = (name) => parseFloat(getComputedStyle(handle.parentElement).getPropertyValue(name)) * rem();

  // Just far enough past the longest name, with its number of children, in the first two levels, for neither to fade,
  // up to a limit. The rows are only read, so the page is laid out once.
  function measureDefault() {
    const tree = handle.parentElement.querySelector(".tree");
    const ends = [...tree.querySelectorAll(TOP_ROWS)].map((row) => right(childrenOf(row) ?? nameOf(row)));
    const longest = ends.reduce((most, end) => Math.max(most, end), 0) - treeLeft(tree);
    return Math.min(Math.ceil(longest) + length("--tree-bars-fade"), DEFAULT_MOST * rem());
  }

  // Start the bars at a place, in px, or if null, at the default, measured only once it's needed, and once a page, so
  // opening nodes doesn't move it.
  function setStart(start) {
    if (start === null && handle && shown()) {
      defaultStart ??= measureDefault();
    }
    const to = start ?? defaultStart;
    if (to === null) {
      root.style.removeProperty("--tree-bars-start");
    } else {
      root.style.setProperty("--tree-bars-start", `${to}px`);
    }
  }

  function setBars(on) {
    root.toggleAttribute("data-tree-bars", on);
    const control = document.getElementById("tree-bars");
    if (control) {
      control.checked = on;
    }
    setStart(rememberedWidth(START_KEY));
    updateHandle?.();
  }

  function setScale(scale) {
    root.dataset.treeBarsScale = scale;
    const control = document.querySelector(`[name="tree-bars-scale"][value="${scale}"]`);
    if (control) {
      control.checked = true;
    }
  }

  function restore() {
    setScale(remembered(SCALE_KEY) === "log" ? "log" : "linear");
    setBars(remembered(BARS_KEY) === "true");
  }

  function setUpHandle() {
    const area = handle.parentElement;
    const tree = area.querySelector(".tree");
    updateHandle = divider(handle, {
      key: START_KEY,
      width: () => right(handle) - treeLeft(tree), // under 0 while it isn't shown
      bounds: () => {
        const style = getComputedStyle(tree);
        const room = tree.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
        const low = length("--tree-bars-least");
        return [low, Math.max(low, room - length("--tree-bar-most"))];
      },
      apply: setStart,
      resizing: [area, handle],
    });
  }

  restore();
  onStale([BARS_KEY, SCALE_KEY, START_KEY], restore);

  // The switch and the tree come later. They're set up as they're parsed, before they're drawn.
  const parsed = new MutationObserver(() => {
    handle = document.querySelector(".tree-bars-handle");
    if (handle) {
      parsed.disconnect();
      setUpHandle();
    }
    restore();
  });
  parsed.observe(root, { childList: true, subtree: true });
  document.addEventListener("DOMContentLoaded", () => parsed.disconnect()); // a tree with no counts has no handle

  document.addEventListener("change", (event) => {
    if (event.target.id === "tree-bars") {
      remember(BARS_KEY, String(event.target.checked));
      setBars(event.target.checked);
    } else if (event.target.name === "tree-bars-scale") {
      remember(SCALE_KEY, event.target.value);
      setScale(event.target.value);
    }
  });

  // Mark a row pointed at, or focused, whose name or number of children reaches under its bar, which then gives way.
  // The number is spelled out while it's pointed at, so it's measured so.
  function markCovered(event) {
    const row = shown() && event.target.closest?.(".tree-area .tree-row");
    const children = row && childrenOf(row);
    if (children) {
      const bar = row.querySelector(".tree-descendants").getBoundingClientRect().left;
      const pointed = event.target.closest(".tree-children");
      const shownChildren = pointed ? row.querySelector(".tree-full > .tree-children") : children;
      row.toggleAttribute("data-covered", Math.max(right(nameOf(row)), right(shownChildren)) > bar);
    }
  }
  document.addEventListener("pointerover", markCovered);
  document.addEventListener("focusin", markCovered);
})();
