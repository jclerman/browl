// An entity page's controls (DESIGN.md §2.9): the "Scroll as one page" (U-44) and "Hierarchy" (U-45) toggles, and the
// hierarchy column's width. The stylesheet reacts to the checkboxes themselves, so they work without JS; this only
// remembers their states in localStorage, across pages, including those the hash-IRI script moves into <main>. The
// handle beside the column drags its width, or the arrow keys change it; a double click goes back to the default. And
// the header's copy buttons; and the light dismiss of its panels, and of every page's help boxes.
(() => {
  "use strict";
  // Each toggle's checkbox id: its storage key, and its state when none is remembered. Only the other state's value
  // ("true" or "false") changes it, so a stored value that's neither, e.g. from an older version, leaves the default.
  const TOGGLES = {
    "one-page": { key: "browl.onePage", checked: false },
    "hierarchy-shown": { key: "browl.hierarchyShown", checked: true },
  };

  const WIDTH_KEY = "browl.hierarchyWidth";
  const { remember, remembered, onStale, divider, rem } = window.browl; // `preferences.js`, `divider.js`

  // The width the stylesheet allows: from 10rem to half the page.
  function bounds(page) {
    const low = 10 * rem();
    return [low, Math.max(low, page.clientWidth / 2)];
  }

  // The page's handle: the one served, or one the hash-IRI script moves in.
  function setUpHandle() {
    const handle = document.querySelector(".hierarchy-resize");
    if (!handle) {
      return;
    }
    const page = handle.closest(".entity-page");
    const column = document.getElementById("hierarchy-column");
    // The column's width, and its bounds, change without the handle too: as the window resizes, or the column unfolds,
    // having been folded at first, its width 0, which says nothing.
    divider(handle, {
      key: WIDTH_KEY,
      width: () => column.getBoundingClientRect().width,
      bounds: () => bounds(page),
      // "" removes it
      apply: (width) => page.style.setProperty("--hierarchy-width", width === null ? "" : `${width}px`),
      resizing: [column, page],
    });
  }

  function restore() {
    for (const [id, { key, checked }] of Object.entries(TOGGLES)) {
      const toggle = document.getElementById(id);
      const stored = remembered(key);
      if (toggle && stored !== undefined) {
        toggle.checked = stored === String(!checked) ? !checked : checked;
      }
    }
  }

  // The header's copy buttons (DESIGN.md §2.8), hidden in the markup as they need this script: each copies its CURIE
  // or IRI, and for a moment says whether it did, in its tooltip and name, and in the header's status region, which
  // screen readers announce.
  const SAID_FOR = 1500; // ms
  const restoring = new WeakMap(); // a button's timer that puts back its resting label, `data-label`

  function label(button, text) {
    button.title = text;
    button.querySelector(".visually-hidden").textContent = text;
  }

  // Once for each page's buttons: those served, or those the hash-IRI script moves in.
  function setUpCopyButtons() {
    for (const button of document.querySelectorAll(".copy-button[hidden]")) {
      label(button, button.dataset.label);
      button.hidden = false;
    }
  }

  document.addEventListener("click", async (event) => {
    const button = event.target.closest(".copy-button");
    if (!button) {
      return;
    }
    let said = "Copied";
    try {
      await navigator.clipboard.writeText(button.dataset.copy);
    } catch {
      said = "Couldn't copy";
    }
    button.classList.toggle("copied", said === "Copied");
    label(button, said);
    const status = button.closest(".entity-header")?.querySelector(".copy-status");
    if (status) {
      status.textContent = said;
    }
    clearTimeout(restoring.get(button)); // a second click starts the moment afresh
    restoring.set(
      button,
      setTimeout(() => {
        label(button, button.dataset.label);
        button.classList.remove("copied");
        if (status) {
          status.textContent = "";
        }
      }, SAID_FOR),
    );
  });

  // The header's panels, the IRI's and the RDF menu (DESIGN.md §2.8), and any page's help boxes (`help.html`), close as
  // a menu does: when a press starts outside the open one (a press, not a click, so a drag that selects its text and
  // ends outside keeps it), or on Escape while focus is in it or on nothing, which puts focus back on its summary.
  // Without this script, their summaries close them.
  const PANELS = ".entity-iri[open], .entity-rdf[open], .help[open]";

  document.addEventListener("pointerdown", (event) => {
    for (const panel of document.querySelectorAll(PANELS)) {
      if (!panel.contains(event.target)) {
        panel.open = false;
      }
    }
  });

  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || event.defaultPrevented) {
      return;
    }
    const focused = document.activeElement;
    for (const panel of document.querySelectorAll(PANELS)) {
      if (panel.contains(focused) || !focused || focused === document.body) {
        panel.open = false;
        panel.querySelector("summary").focus();
      }
    }
  });

  document.addEventListener("change", (event) => {
    const toggle = TOGGLES[event.target.id];
    if (toggle) {
      remember(toggle.key, String(event.target.checked));
    }
  });

  onStale(
    Object.values(TOGGLES).map(({ key }) => key),
    restore,
  );

  restore();
  setUpHandle();
  setUpCopyButtons();
  const main = document.querySelector("main");
  if (main) {
    new MutationObserver(() => {
      restore();
      setUpHandle();
      setUpCopyButtons();
    }).observe(main, { childList: true });
  }
})();
