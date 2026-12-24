// A tree page's bars (DESIGN.md §2.9 "Bars"): a column of them for each statistic whose chip is on, off by default,
// their scale, linear by default, and where they start. All are remembered, and set on <html>, which the stylesheet
// reads. Loaded in <head>, not deferred, so they're applied before the page is first drawn.
(() => {
  "use strict";
  const SCALE_KEY = "browl.treeBarsScale"; // only "log" isn't linear
  const START_KEY = "browl.treeBarsStart";
  const DEFAULT_MOST = 25; // rem, the furthest they start by default
  const TOP_ROWS = ["", '> [role="group"]:not([hidden]) > li '] // the first two levels'
    .map((level) => `:scope > li ${level}> .tree-row`)
    .join();
  const root = document.documentElement;
  const { remember, remembered, rememberedWidth, onStale, choice, usages, divider, rem } = window.browl;
  const descendants = choice("browl.treeBars", "tree-bars-descendants");

  // The statistics, in their columns' order: whether each is on, and its counts' rails. The page has a column only for
  // those its script element names, as its nodes have no counts for the others.
  const own = document.currentScript.dataset.columns.split(" ");
  const COLUMNS = [
    { name: "descendants", chosen: descendants, rail: ".tree-descendants" },
    { name: "usages", chosen: usages, rail: ".tree-usages-rail" },
  ].filter(({ name }) => own.includes(name));

  const columns = () => COLUMNS.filter(({ chosen }) => chosen.isOn());
  const shown = () => columns().length > 0;
  const right = (element) => element.getBoundingClientRect().right;
  const areaOf = (element) => element.closest(".tree-area");
  const nameOf = (row) => row.querySelector(':scope > [role="treeitem"]');

  // The counts beside a row's name, abbreviated or in full: its number of children, and unless they're on their bar, of
  // descendants. Null for a leaf.
  function besideSelector(form) {
    const counts = `.tree-counts:not(.tree-usages) > .tree-${form}`;
    return columns()[0]?.chosen === descendants ? `${counts} > .tree-children` : counts;
  }
  const besideOf = (row, form = "short") => row.querySelector(`:scope > ${besideSelector(form)}`);

  // Where a row's first bar starts. Rows added while their usages couldn't be read have none.
  const barLeft = (row) =>
    row.querySelector(`${columns()[0].rail} > span`)?.getBoundingClientRect().left ?? Infinity;

  let handle = null; // once it's parsed, as the tree is by then
  let updateHandle = null;
  const defaultStarts = new Map(); // px, once measured, by what's beside the names
  let dragged = null; // px, where the bars are while they're dragged

  // Where the tree's rows start, in the window.
  function treeLeft(tree) {
    return tree.getBoundingClientRect().left + parseFloat(getComputedStyle(tree).paddingLeft);
  }

  // One of the stylesheet's lengths, registered as such, in px.
  const length = (name) => parseFloat(getComputedStyle(areaOf(handle)).getPropertyValue(name));

  // Just far enough past the longest name, with the counts beside it, in the first two levels, for neither to fade,
  // up to a limit. The rows are only read, so the page is laid out once.
  function measureDefault() {
    const tree = areaOf(handle).querySelector(".tree");
    const ends = [...tree.querySelectorAll(TOP_ROWS)].map((row) => right(besideOf(row) ?? nameOf(row)));
    const longest = ends.reduce((most, end) => Math.max(most, end), 0) - treeLeft(tree);
    return Math.min(Math.ceil(longest) + length("--tree-bars-fade"), DEFAULT_MOST * rem());
  }

  const pinned = (rows) => areaOf(handle).querySelectorAll(`${rows} .tree-rail > span, .tree-bars-handle`);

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

  // Start the bars at a place, in px, or if null, at the default, measured only once it's needed, and once a page for
  // each set of counts beside the names, so opening nodes doesn't move it.
  function setStart(start) {
    const beside = besideSelector("short");
    if (start === null && handle && shown() && !defaultStarts.has(beside)) {
      defaultStarts.set(beside, measureDefault());
    }
    if (dragged !== null) {
      dragged = null;
      for (const element of pinned("")) {
        element.style.removeProperty("--tree-bars-at");
      }
    }
    const to = start ?? defaultStarts.get(beside) ?? null;
    root.style.setProperty("--tree-bars-start", to === null ? "" : `${to}px`); // "" removes it
  }

  // Show the columns that are on, and no others.
  function update() {
    if (shown()) {
      root.dataset.treeColumns = columns()
        .map(({ name }) => name)
        .join(" ");
    } else {
      delete root.dataset.treeColumns;
    }
    setStart(rememberedWidth(START_KEY));
    updateHandle?.();
    if (shown() && handle) {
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

  // Go back to the choices remembered, and set the controls the page has to them. `update` then shows the columns.
  function restoreControls() {
    descendants.restore();
    usages.restore();
    setScale(remembered(SCALE_KEY) === "log" ? "log" : "linear");
  }

  function restore() {
    restoreControls();
    update();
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
        return [low, Math.max(low, room - length("--tree-bars-width"))];
      },
      apply: (start, dragging) => (dragging ? drag(start) : setStart(start)),
      resizing: [root, handle],
    });
  }

  restore();
  onStale([descendants.key, usages.key, SCALE_KEY, START_KEY], restore);
  for (const { chosen } of COLUMNS) {
    chosen.onChange(update);
  }

  // The controls and the tree come later. They're set up as they're parsed, before they're drawn. Once the handle, the
  // last of them, is, the bars can be placed.
  const parsed = new MutationObserver(() => {
    restoreControls();
    handle = document.querySelector(".tree-bars-handle");
    if (handle) {
      parsed.disconnect();
      setUpHandle();
      update();
    }
  });
  parsed.observe(root, { childList: true, subtree: true });
  document.addEventListener("DOMContentLoaded", () => parsed.disconnect()); // a tree with no columns has no handle

  // Rows added
  document.addEventListener("htmx:load", (event) => {
    if (shown()) {
      watchRows(event.detail.elt);
    }
  });

  document.addEventListener("change", (event) => {
    if (event.target.name === "tree-bars-scale") {
      remember(SCALE_KEY, event.target.value);
      setScale(event.target.value);
    }
  });

  // Mark a row pointed at, or focused, whose name or counts beside it reach under its first bar: its bars then give way.
  // The counts are spelled out while they're pointed at, so they're measured so.
  function markCovered(event) {
    const row = shown() && event.target.closest?.(".tree-area .tree-row");
    if (row) {
      row.removeAttribute("data-far"); // focused before it's scrolled to, its bar is still to be measured
      const pointed = ["short", "full"].some((form) => besideOf(row, form)?.contains(event.target));
      const last = besideOf(row, pointed ? "full" : "short") ?? nameOf(row);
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
