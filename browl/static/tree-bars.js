// A tree page's bars (DESIGN.md §2.9 "Bars"): the switch that shows them, off by default, their scale, linear by
// default, and where they start. All are remembered, and set on <html>, which the stylesheet reads. Loaded in <head>,
// not deferred, so they're applied before the page is first drawn.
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
  const areaOf = (element) => element.closest(".tree-area");
  const nameOf = (row) => row.querySelector(':scope > [role="treeitem"]');
  const barLeft = (row) => row.querySelector(".tree-descendants > span").getBoundingClientRect().left;

  let handle = null; // once it's parsed, as the tree is by then
  let updateHandle = null;
  let defaultStart = null; // px, once measured
  let dragged = null; // px, where the bars are while they're dragged

  // Where the tree's rows start, in the window.
  function treeLeft(tree) {
    return tree.getBoundingClientRect().left + parseFloat(getComputedStyle(tree).paddingLeft);
  }

  // One of the stylesheet's lengths, registered as such, in px.
  const length = (name) => parseFloat(getComputedStyle(areaOf(handle)).getPropertyValue(name));

  // Just far enough past the longest name, with its number of children, in the first two levels, for neither to fade,
  // up to a limit. The rows are only read, so the page is laid out once.
  function measureDefault() {
    const tree = areaOf(handle).querySelector(".tree");
    const ends = [...tree.querySelectorAll(TOP_ROWS)].map((row) => right(childrenOf(row) ?? nameOf(row)));
    const longest = ends.reduce((most, end) => Math.max(most, end), 0) - treeLeft(tree);
    return Math.min(Math.ceil(longest) + length("--tree-bars-fade"), DEFAULT_MOST * rem());
  }

  const pinned = (rows) => areaOf(handle).querySelectorAll(`${rows} .tree-descendants > span, .tree-bars-handle`);

  // Show the bars at a place, in px, as they're dragged there, on the rows in view or near it alone: set on <html>, it
  // would restyle the whole tree. The page's width follows once they're let go.
  function drag(start) {
    dragged = start;
    for (const element of pinned(".tree-row:not([data-far])")) {
      element.style.setProperty("--tree-bars-at", `calc(var(--tree-edge) + ${start}px)`);
    }
  }

  // Mark the rows over half a window out of view, whose bars the stylesheet leaves out: each drawn slows
  // scrolling, WebKit's most. A row is unmarked at first, and one in a closed node stays as it is.
  const nearness = new IntersectionObserver(
    (entries) => {
      for (const { target, isIntersecting, boundingClientRect } of entries) {
        if (boundingClientRect.height) {
          target.toggleAttribute("data-far", !isIntersecting);
        }
      }
      if (dragged !== null) {
        drag(dragged);
      }
    },
    { rootMargin: "50% 100000px" }, // sideways, any row is near, however deep its indent
  );

  function watchRows(within) {
    for (const row of within.querySelectorAll(".tree-area .tree-row")) {
      nearness.observe(row);
    }
  }

  // Start the bars at a place, in px, or if null, at the default, measured only once it's needed, and once a page, so
  // opening nodes doesn't move it.
  function setStart(start) {
    if (start === null && handle && shown()) {
      defaultStart ??= measureDefault();
    }
    if (dragged !== null) {
      dragged = null;
      for (const element of pinned("")) {
        element.style.removeProperty("--tree-bars-at");
      }
    }
    const to = start ?? defaultStart;
    root.style.setProperty("--tree-bars-start", to === null ? "" : `${to}px`); // "" removes it
  }

  function setBars(on) {
    root.toggleAttribute("data-tree-bars", on);
    const control = document.getElementById("tree-bars");
    if (control) {
      control.checked = on;
    }
    setStart(rememberedWidth(START_KEY));
    updateHandle?.();
    if (on && handle) {
      watchRows(document);
    } else {
      nearness.disconnect();
      for (const row of document.querySelectorAll("[data-far]")) {
        row.removeAttribute("data-far");
      }
    }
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

  // The toggle drawn just under the handle, if it's the handle that's pointed at.
  function toggleUnder({ target, clientX, clientY }) {
    const under = target === handle ? document.elementsFromPoint(clientX, clientY)[1] : null;
    return under?.closest(".tree-toggle") ?? null;
  }

  // The handle is over the whole tree, so it gives way to a toggle it crosses: while the pointer is over one, it isn't
  // hit (`data-yielding`). A touch comes with no such notice, so a tap is passed on, and drags nothing.
  function yieldToToggles() {
    document.addEventListener("pointermove", (event) => {
      if (!handle.hasPointerCapture(event.pointerId)) {
        const toggle = toggleUnder(event) ?? event.target.closest?.(".tree-toggle");
        handle.toggleAttribute("data-yielding", Boolean(toggle));
      }
    });
    let pressed = null;
    handle.addEventListener("pointerdown", (event) => {
      pressed = toggleUnder(event);
      if (pressed) {
        event.preventDefault(); // nor does the handle take the focus
        event.stopImmediatePropagation();
      }
    });
    handle.addEventListener("click", (event) => {
      if (pressed && toggleUnder(event) === pressed) {
        pressed.click();
      }
    });
    handle.addEventListener("dblclick", (event) => {
      if (pressed) {
        event.stopImmediatePropagation();
      }
    });
  }

  function setUpHandle() {
    yieldToToggles(); // first, so that its listeners are called before the divider's
    const tree = areaOf(handle).querySelector(".tree");
    updateHandle = divider(handle, {
      key: START_KEY,
      // From where the rows start with the page not scrolled sideways, as the handle doesn't move; under 0 while it
      // isn't shown
      width: () => right(handle) - treeLeft(tree) - window.scrollX,
      bounds: () => {
        const room = root.clientWidth - 2 * (treeLeft(tree) + window.scrollX); // the window's, not the tree's
        const low = length("--tree-bars-least");
        return [low, Math.max(low, room - length("--tree-bar-most"))];
      },
      apply: (start, dragging) => (dragging ? drag(start) : setStart(start)),
      resizing: [root, handle],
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

  // Rows added
  document.addEventListener("htmx:load", (event) => {
    if (shown()) {
      watchRows(event.detail.elt);
    }
  });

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
    if (row) {
      row.removeAttribute("data-far"); // focused before it's scrolled to, its bar is still to be measured
      const pointed = event.target.closest(".tree-children");
      const last = (pointed ? row.querySelector(".tree-full > .tree-children") : childrenOf(row)) ?? nameOf(row);
      row.toggleAttribute("data-covered", right(last) > barLeft(row));
    }
  }
  document.addEventListener("pointerover", markCovered);
  document.addEventListener("focusin", markCovered);

  // A mouse shows what's hidden under the bars before it can click it, but a tap comes unseen: the first one there only
  // shows the row's name, and the next acts. Taps are told by their presses, as a tap on no control may send no click.
  let touched = false;
  let tapped = null; // the row whose name or toggle was last pressed by touch
  let tappedBefore = null; // and by the touch before
  const rowTapped = (event) =>
    event.target.closest?.('.tree-toggle, [role="treeitem"]')?.closest(".tree-area .tree-row") ?? null;
  document.addEventListener(
    "pointerdown",
    (event) => {
      touched = event.pointerType === "touch";
      tappedBefore = tapped;
      tapped = touched ? rowTapped(event) : null;
    },
    true,
  );
  document.addEventListener("pointercancel", () => (tapped = null), true); // it scrolled instead
  document.addEventListener("keydown", () => (touched = false), true); // WebKit places Enter's click on its link
  document.addEventListener(
    "click",
    (event) => {
      const row = shown() && touched && rowTapped(event);
      if (row && row !== tappedBefore && event.clientX > barLeft(row)) {
        event.preventDefault();
        event.stopPropagation();
      }
    },
    true,
  );
})();
