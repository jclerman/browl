// The navigation bar's search box: a WAI-ARIA combobox over htmx's suggestions (U-10, U-17; DESIGN.md §2.9, Search),
// its `/` shortcut, and the filters saved for it (P-43) and the search page's other settings, kept in this browser.
// Not deferred, so a setting is applied before the page is first drawn.
(() => {
  "use strict";
  const BOX = "site-search-box";
  const LIST = "site-search-list";
  const STATUS = "site-search-status";
  const SETTINGS = ".search-settings"; // the search page's settings, hidden in the markup as they need this script
  const FORM = "site-search";
  const SHORTCUT = { key: "browl.slashShortcut", control: "slash-shortcut" };
  // Filters saved on the search page, which searches from other pages use (DESIGN.md §2.9, Search), stored as
  // `{ load, filters }`: the served ontology's load they were saved under (the form's `data-load`), and [name, value]
  // pairs as the form submits them, defaults left out.
  const FILTERS = {
    key: "browl.searchFilters",
    names: ["type", "property", "values"],
    indicator: "site-search-filtered",
    link: ".search-page-link",
    save: "save-filters",
    clear: "clear-filters",
    note: "saved-filters-note",
  };

  // Settings, each stored as JSON under its `browl.…` key. A setting's value is its fallback if none is stored, if
  // what is isn't JSON, or if storage fails, e.g. blocked; storing it then fails silently.
  function setting(key, fallback) {
    try {
      const value = localStorage.getItem(key);
      return value === null ? fallback : JSON.parse(value);
    } catch {
      return fallback;
    }
  }

  // Whether it was stored.
  function setSetting(key, value) {
    try {
      localStorage.setItem(key, JSON.stringify(value));
      return true;
    } catch {
      return false; // not remembered
    }
  }

  function removeSetting(key) {
    try {
      localStorage.removeItem(key);
    } catch {
      // nothing could have been stored
    }
  }
  // Whether Escape closed the list since the box's text last changed: an answer to a request already pending, or
  // still waiting out its pause, mustn't reopen it.
  let dismissed = false;

  const parts = () => ({
    box: document.getElementById(BOX),
    list: document.getElementById(LIST),
    status: document.getElementById(STATUS),
  });
  // The options the keys and the pointer reach: not "No matches".
  const options = (list) => [...list.querySelectorAll('[role="option"]:not([aria-disabled="true"])')];
  const active = (box) => {
    const id = box.getAttribute("aria-activedescendant");
    return id ? document.getElementById(id) : null;
  };

  function setActive(box, list, option) {
    for (const each of options(list)) {
      each.setAttribute("aria-selected", each === option ? "true" : "false");
    }
    if (option) {
      box.setAttribute("aria-activedescendant", option.id);
      option.scrollIntoView({ block: "nearest" });
    } else {
      box.removeAttribute("aria-activedescendant");
    }
  }

  function open(box, list) {
    if (list.children.length) {
      list.hidden = false;
      box.setAttribute("aria-expanded", "true");
    }
  }

  function close(box, list) {
    setActive(box, list, null);
    list.hidden = true;
    box.setAttribute("aria-expanded", "false");
  }

  function move(box, list, step) {
    const all = options(list);
    if (!all.length) {
      return;
    }
    open(box, list);
    const index = all.indexOf(active(box));
    // From none, down goes to the first and up to the last; past either end, back to none, in the box.
    const next = index === -1 ? (step > 0 ? 0 : all.length - 1) : index + step;
    setActive(box, list, all[next] ?? null);
  }

  function follow(option) {
    const link = option.querySelector("a[href]");
    if (link) {
      window.location.assign(link.href);
    }
  }

  document.addEventListener("keydown", (event) => {
    const { box, list } = parts();
    if (!box || event.target !== box || event.isComposing) {
      return;
    }
    switch (event.key) {
      case "ArrowDown":
        event.preventDefault();
        if (event.altKey) {
          open(box, list);
        } else {
          move(box, list, 1);
        }
        break;
      case "ArrowUp":
        event.preventDefault();
        move(box, list, -1);
        break;
      case "Enter": {
        const option = list.hidden ? null : active(box);
        if (option) {
          event.preventDefault();
          follow(option);
        }
        break; // else the form opens the full results page
      }
      case "Escape":
        if (!list.hidden) {
          event.preventDefault();
          close(box, list);
          dismissed = true;
        } else if (box.value) {
          event.preventDefault();
          box.value = "";
          list.replaceChildren(); // its options were the old text's
          // As typing would: htmx then asks for the blank text, which replaces any pending request, empties the
          // status, and makes typing the old text again ask for it.
          box.dispatchEvent(new Event("input", { bubbles: true }));
        }
        break;
      default:
    }
  });

  // The `/` shortcut, unless turned off on the search page (WCAG 2.1.4). Off, <html>'s `data-slash-shortcut` hides
  // the box's hint (the stylesheet), and the box no longer announces it.
  function applyShortcut(on) {
    if (on) {
      delete document.documentElement.dataset.slashShortcut;
    } else {
      document.documentElement.dataset.slashShortcut = "off";
    }
    const { box } = parts();
    if (box) {
      if (on) {
        box.setAttribute("aria-keyshortcuts", "/");
      } else {
        box.removeAttribute("aria-keyshortcuts");
      }
    }
    const control = document.getElementById(SHORTCUT.control);
    if (control) {
      control.checked = on;
    }
  }

  const isPair = (pair) =>
    Array.isArray(pair) && pair.length === 2 && FILTERS.names.includes(pair[0]) && typeof pair[1] === "string";

  // The served ontology's load, as the page shows it; NaN if none is served.
  const pageLoad = () => Number(document.getElementById(FORM)?.dataset.load ?? NaN);

  // The saved filters, if saved under the page's load; none if what's stored isn't valid. Saved under an earlier load,
  // they're for another ontology, or another version, whose properties may differ, so they're removed; under a later
  // one, this page is older than the filters, which are kept for the pages that aren't.
  function savedFilters() {
    const saved = setting(FILTERS.key, null);
    const valid =
      saved !== null &&
      typeof saved === "object" &&
      Number.isSafeInteger(saved.load) &&
      Array.isArray(saved.filters) &&
      saved.filters.every(isPair);
    const load = pageLoad();
    if (!valid || Number.isNaN(load) || saved.load > load) {
      return [];
    }
    if (saved.load < load) {
      removeSetting(FILTERS.key);
      return [];
    }
    return saved.filters;
  }

  // The search page's filters, as checked: those the form would submit, but `values=all`, the default.
  const pageFilters = () =>
    [...document.querySelectorAll(`input[form="${FORM}"][name]:checked`)]
      .map((input) => [input.name, input.value])
      .filter((pair) => isPair(pair) && !(pair[0] === "values" && pair[1] === "all"));

  // The saved filters, as the form's hidden fields, which the box's suggestions include (`hx-include`) and the form
  // submits, and "Filtered" shows; but not on the search page, whose own filters the box uses there. There, the
  // settings group says whether filters are saved, unless `said` says what just happened. The bar's link to the
  // search page checks them there, on every page.
  function applyFilters(said) {
    const form = document.getElementById(FORM);
    if (!form) {
      return;
    }
    for (const field of form.querySelectorAll(".saved-filter")) {
      field.remove();
    }
    const saved = savedFilters();
    const own = document.querySelector(`input[form="${FORM}"][name]`) !== null;
    const applied = own ? [] : saved;
    for (const [name, value] of applied) {
      const field = document.createElement("input");
      Object.assign(field, { type: "hidden", name, value, className: "saved-filter" });
      field.setAttribute("form", FORM); // for `hx-include`
      form.append(field);
    }
    document.getElementById(FILTERS.indicator).hidden = !applied.length;
    const link = form.querySelector(FILTERS.link);
    if (link) {
      link.dataset.path ??= link.getAttribute("href");
      link.href = saved.length ? `${link.dataset.path}?${new URLSearchParams(saved)}` : link.dataset.path;
    }
    const clear = document.getElementById(FILTERS.clear);
    if (clear) {
      clear.hidden = !saved.length;
    }
    const note = document.getElementById(FILTERS.note);
    if (note) {
      note.textContent = said ?? (saved.length ? "Searches from other pages use your saved filters." : "");
    }
  }

  function saveFilters() {
    const filters = pageFilters();
    let said;
    if (!filters.length) {
      removeSetting(FILTERS.key);
      said = "Searches from other pages are no longer filtered.";
    } else if (setSetting(FILTERS.key, { load: pageLoad(), filters })) {
      said = "Searches from any page now use these filters.";
    } else {
      said = "Not saved: this browser doesn't let the site keep them.";
    }
    applyFilters(said);
  }

  // Cleared from the bar, the focus goes to the box, as the control is gone; the box's suggestions were the filters'.
  function clearFilters(fromBar) {
    removeSetting(FILTERS.key);
    applyFilters(fromBar ? undefined : "Searches from other pages are no longer filtered.");
    if (fromBar) {
      const { box, list, status } = parts();
      list.replaceChildren();
      status.textContent = "";
      box.focus();
    }
  }

  document.addEventListener("click", (event) => {
    const id = event.target.closest?.("button")?.id;
    if (id === FILTERS.save) {
      saveFilters();
    } else if (id === FILTERS.clear || id === FILTERS.indicator) {
      clearFilters(id === FILTERS.indicator);
    }
  });

  // The stored settings; only `false` turns the shortcut off.
  function applySettings() {
    applyShortcut(setting(SHORTCUT.key, true) !== false);
    applyFilters();
    for (const group of document.querySelectorAll(`${SETTINGS}[hidden]`)) {
      group.hidden = false;
    }
  }

  document.addEventListener("change", (event) => {
    if (event.target.id === SHORTCUT.control) {
      setSetting(SHORTCUT.key, event.target.checked);
      applyShortcut(event.target.checked); // on this page, even if storage fails
    }
  });

  // A page from the back-forward cache, or another tab's change, may show a stale setting.
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) {
      applySettings();
    }
  });
  window.addEventListener("storage", (event) => {
    if ([SHORTCUT.key, FILTERS.key, null].includes(event.key)) {
      applySettings();
    }
  });

  // "/" focuses the box from anywhere on the page (DESIGN.md §2.9, Search), but not in a field, where it's typed, nor
  // with Ctrl, Meta or Alt, the browser's and the system's. Shift and AltGr (which Windows reports as Ctrl+Alt) aren't
  // modifiers here, as some layouts need them for "/".
  const editable = (target) =>
    target instanceof Element && (target.matches("input, textarea, select") || target.isContentEditable);
  const altGraph = (event) => event.getModifierState("AltGraph") || (event.ctrlKey && event.altKey);
  const modified = (event) => event.metaKey || (!altGraph(event) && (event.ctrlKey || event.altKey));

  document.addEventListener("keydown", (event) => {
    const off = document.documentElement.dataset.slashShortcut === "off";
    if (event.key !== "/" || off || modified(event) || event.isComposing) {
      return;
    }
    const { box } = parts();
    if (!box || event.defaultPrevented || editable(event.target)) {
      return;
    }
    event.preventDefault(); // so the "/" isn't typed into the box, nor starts the browser's quick find
    box.focus();
    box.select(); // so typing replaces a query already there, as on the search page
  });

  // A new list replaces the old: shown if it has options, with nothing active, and its size announced.
  document.addEventListener("htmx:afterSwap", (event) => {
    const { box, list, status } = parts();
    if (!box || event.detail.target !== list) {
      return;
    }
    close(box, list);
    if (document.activeElement === box && !dismissed) {
      open(box, list); // if it has options
    }
    const hits = options(list).filter((option) => !option.classList.contains("search-all")).length;
    if (!list.children.length) {
      status.textContent = "";
    } else {
      status.textContent = hits ? `${hits} ${hits === 1 ? "suggestion" : "suggestions"}` : "No matches";
    }
  });

  // A click on an option shouldn't take the focus from the box first, which would close the list under it.
  document.addEventListener("mousedown", (event) => {
    const { list } = parts();
    if (list && list.contains(event.target)) {
      event.preventDefault();
    }
  });

  document.addEventListener("input", (event) => {
    const { box } = parts();
    if (box && event.target === box) {
      dismissed = false;
    }
  });

  document.addEventListener("focusout", (event) => {
    const { box, list } = parts();
    if (box && event.target === box) {
      close(box, list);
    }
  });

  document.addEventListener("focusin", (event) => {
    const { box, list } = parts();
    if (box && event.target === box) {
      open(box, list);
    }
  });

  // Hovering marks the option the pointer is over, as the keys would.
  document.addEventListener("mouseover", (event) => {
    const { box, list } = parts();
    const option = list && event.target.closest?.('[role="option"]');
    if (option && options(list).includes(option)) {
      setActive(box, list, option);
    }
  });

  applySettings();
})();
