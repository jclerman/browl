// The navigation bar's search box: a WAI-ARIA combobox (`combobox.js`) over htmx's suggestions (U-10, U-17; DESIGN.md
// §2.9, Search), its `/` shortcut, and the filters saved for it (P-43) and the search page's other settings, kept in
// this browser.
// Not deferred, so a setting is applied before the page is first drawn.
(() => {
  "use strict";
  const box = document.getElementById("site-search-box");
  const list = document.getElementById("site-search-list");
  // What the markup hides as it needs this script: the search page's settings and saved filters' row.
  const NEEDS_JS = ".search-settings, .saved-filters";
  const FORM = "site-search";
  const SHORTCUT = { key: "browl.slashShortcut", control: "slash-shortcut" };
  // Filters saved on the search page, which searches from other pages use (DESIGN.md §2.9, Search), stored as
  // `{ load, filters }`: the served ontology's load they were saved under (the form's `data-load`), and [name, value]
  // pairs as the form submits them, but for `deprecated=any`, which filters nothing.
  const FILTERS = {
    key: "browl.savedSearchFilters",
    names: ["type", "property", "sub_property_values", "deprecated"],
    indicator: "site-search-filtered", // "Filtered", in the bar
    links: ".search-page-link, .search-filtered", // to the search page, with them checked
    row: ".saved-filters",
    save: "save-filters",
    clear: "clear-filters",
    show: "show-saved-filters",
    note: "saved-filters-note",
  };
  // The search page's parameters that aren't filters: the text, and whether its words may be in any order.
  const QUERY = ["q", "match"];
  // The search page's note on the saved filters, and its save button's labels.
  const SAID = {
    none: "None",
    same: "These, applied to all searches",
    differ: "Differ from these",
    refused: "Not saved: this browser doesn't let the site keep them.",
    unknownLoad: "Not saved: reload the page and try again.",
  };
  // The filters used if none are saved, as [name, value] pairs: those of the server's link to the search page.
  const DEFAULTS = [...new URL(document.querySelector(".search-page-link").href).searchParams];
  // Its first label is the template's.
  const SAVE_AS = { first: document.getElementById(FILTERS.save)?.textContent, update: "Update" };
  // What the row's last save or clear did, if the note must say so: said until the row's buttons are used again, a
  // filter changes, or the settings are applied again (another tab's change, the back-forward cache).
  let said;
  // The word order's option, if a key just switched it: active again once the new suggestions come, so the keyboard
  // stays on it. Not after a click, so that Enter then searches.
  let orderSwitched;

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

  // Every option is a link, but the word order's. That and "All results…" aren't suggestions.
  const suggestions = window.browl.combobox({
    box,
    list,
    status: document.getElementById("site-search-status"),
    noun: "suggestion",
    counted: (option) => !option.closest(".search-all"),
    none: () => document.getElementById("search-option-none").textContent, // says why, in any order
    pointed: (option) => option.href !== undefined, // not the word order, or Enter would switch it, not search
    choose: (option, click) => (option.href ? window.location.assign(option.href) : switchOrder(option, click)),
  });
  box.addEventListener("focus", suggestions.open);
  document.addEventListener("htmx:afterSwap", (event) => {
    if (event.detail.target === list) {
      suggestions.refreshed();
      if (orderSwitched && !list.hidden) {
        suggestions.activate(orderSwitched);
      }
      orderSwitched = undefined;
    }
  });
  box.addEventListener("input", () => {
    orderSwitched = undefined;
  });

  // Switch the word order (U-65) and ask for the suggestions again: a hidden field of the form, as the results page's
  // is, so the suggestions, "All results…" and Enter all use it. It lasts as long as the page. A click sets the choice
  // clicked, and a key the other one, as does a click on the control itself, such as a screen reader's. The control shows it at once, not when the suggestions come, so that it always
  // shows what the next search uses.
  function switchOrder(option, click) {
    if (click) {
      suggestions.activate(null); // an option the pointer passed on its way, or Enter would open it, not search
    }
    const chosen = option.querySelector(".chosen");
    const choice = click?.target.closest(".segment") ?? option.querySelector(".segment:not(.chosen)");
    if (choice === chosen) {
      return;
    }
    chosen.classList.remove("chosen");
    choice.classList.add("chosen");
    choice.append(chosen.querySelector(".visually-hidden")); // "(chosen)"
    for (const field of document.querySelectorAll(`input[form="${FORM}"][name="match"]`)) {
      field.remove();
    }
    if (choice.dataset.match) {
      addField("match", choice.dataset.match);
    }
    orderSwitched = click ? undefined : option.id;
    box.dispatchEvent(new Event("word-order")); // the box's `hx-trigger`
  }

  function addField(name, value, className = "") {
    const field = document.createElement("input");
    Object.assign(field, { type: "hidden", name, value, className });
    field.setAttribute("form", FORM); // for `hx-include`
    document.getElementById(FORM).append(field);
  }

  // Escape, once the list is closed, clears the box.
  box.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !event.defaultPrevented && !event.isComposing && box.value) {
      event.preventDefault();
      box.value = "";
      list.replaceChildren(); // its options were the old text's
      // As typing would: htmx then asks for the blank text, which replaces any pending request, empties the status,
      // and makes typing the old text again ask for it.
      box.dispatchEvent(new Event("input", { bubbles: true }));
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
    if (on) {
      box.setAttribute("aria-keyshortcuts", "/");
    } else {
      box.removeAttribute("aria-keyshortcuts");
    }
    const control = document.getElementById(SHORTCUT.control);
    if (control) {
      control.checked = on;
    }
  }

  const isPair = (pair) =>
    Array.isArray(pair) && pair.length === 2 && FILTERS.names.includes(pair[0]) && typeof pair[1] === "string";

  // The served ontology's load, as the page shows it; NaN if the page doesn't say.
  const pageLoad = () => Number(document.getElementById(FORM)?.dataset.load ?? NaN);

  // The saved filters, if valid and saved under the page's load, else null. None at all is a choice too: the search
  // page's, with its switch for sub-properties' values off. Filters saved under another load may name properties this
  // ontology lacks, which would make every search "not found", so they're ignored. They aren't removed: a page still
  // open on an older load mustn't delete filters just saved under a newer one, and a load's time isn't guaranteed to
  // grow (the clock may be set back). Saving again replaces them.
  function savedFilters() {
    const saved = setting(FILTERS.key, null);
    const valid =
      saved !== null &&
      typeof saved === "object" &&
      Number.isSafeInteger(saved.load) &&
      Array.isArray(saved.filters) &&
      saved.filters.every(isPair);
    return valid && saved.load === pageLoad() ? saved.filters : null;
  }

  // The search page's filters, as the form would submit them, but for `deprecated=any`.
  const pageFilters = () =>
    [...document.querySelectorAll(`input[form="${FORM}"][name]:checked`)]
      .map((input) => [input.name, input.value])
      .filter((pair) => isPair(pair) && pair.join() !== "deprecated,any");

  // Filters as a key, so two sets compare equal whatever their order.
  const asKey = (filters) => JSON.stringify(filters.map((pair) => pair.join("\n")).sort());

  const searchUrl = (path, filters) => (filters.length ? `${path}?${new URLSearchParams(filters)}` : path);

  // Show the saved filters. Except on the search page, which uses its own, they replace the defaults as the bar's
  // form's hidden fields, which the suggestions include (`hx-include`) and the form submits, and "Filtered" shows. On
  // every page, the links to the search page carry them. On the search page, the settings group says what saving would
  // do.
  function applyFilters() {
    const form = document.getElementById(FORM);
    if (!form) {
      return;
    }
    for (const field of form.querySelectorAll(".bar-filter")) {
      field.remove();
    }
    const saved = savedFilters();
    const own = document.querySelector(`input[form="${FORM}"][name]:not(.bar-filter, [name="match"])`) !== null;
    const used = saved ?? DEFAULTS;
    for (const [name, value] of own ? [] : used) {
      addField(name, value, "bar-filter");
    }
    document.getElementById(FILTERS.indicator).hidden = own || saved === null;
    const path = form.getAttribute("action");
    for (const link of document.querySelectorAll(FILTERS.links)) {
      link.href = searchUrl(path, used);
    }
    showSaving(saved, path);
  }

  // On the search page: whether the filters checked are those saved, and the buttons that would change that. "Show"
  // reloads the page, with its query, and the saved filters checked.
  function showSaving(saved, path) {
    const save = document.getElementById(FILTERS.save);
    if (!save) {
      return;
    }
    const checked = pageFilters();
    const same = saved !== null && asKey(saved) === asKey(checked);
    const unfiltered = asKey(checked) === asKey(DEFAULTS);
    save.hidden = same;
    save.disabled = unfiltered;
    if (unfiltered) {
      save.title = "Choose a filter first";
    } else {
      save.removeAttribute("title");
    }
    save.textContent = saved === null ? SAVE_AS.first : SAVE_AS.update;
    document.getElementById(FILTERS.clear).hidden = saved === null;
    const show = document.getElementById(FILTERS.show);
    show.hidden = saved === null || same;
    const query = [...new URLSearchParams(window.location.search)].filter(([name, value]) => QUERY.includes(name) && value);
    show.href = searchUrl(path, [...query, ...(saved ?? [])]);
    // Written only if changed, as it's a live region.
    const note = document.getElementById(FILTERS.note);
    const text = said ?? (same ? SAID.same : saved === null ? SAID.none : SAID.differ);
    if (note.textContent !== text) {
      note.textContent = text;
    }
  }

  // Saving the defaults isn't offered: the button is disabled. Without the page's load, filters couldn't be tied to it,
  // so they aren't saved.
  function saveFilters() {
    said = undefined;
    const load = pageLoad();
    if (Number.isNaN(load)) {
      said = SAID.unknownLoad;
    } else if (!setSetting(FILTERS.key, { load, filters: pageFilters() })) {
      said = SAID.refused;
    }
    applyFilters();
    focusRow();
  }

  // The button pressed may be hidden or disabled by what it did, so the focus moves to the row's first button shown
  // and enabled, else the first filter. A browser may not have moved the focus off a hidden button yet.
  function focusRow() {
    const row = document.querySelector(FILTERS.row);
    const focused = document.activeElement;
    if (row && (!row.contains(focused) || focused.hidden || focused.disabled)) {
      const next = [...row.querySelectorAll("button")].find((button) => !button.hidden && !button.disabled);
      (next ?? document.querySelector(`input[form="${FORM}"][name]:not([type="hidden"])`))?.focus();
    }
  }

  function clearFilters() {
    said = undefined;
    removeSetting(FILTERS.key);
    applyFilters();
    focusRow();
  }

  document.addEventListener("click", (event) => {
    const id = event.target.closest?.("button")?.id;
    if (id === FILTERS.save) {
      saveFilters();
    } else if (id === FILTERS.clear) {
      clearFilters();
    }
  });

  // On the search page, checking a filter may change what saving would do.
  document.addEventListener("change", (event) => {
    if (event.target.matches?.(`input[form="${FORM}"]`)) {
      said = undefined;
      applyFilters();
    }
  });

  // The stored settings; only `false` turns the shortcut off.
  function applySettings() {
    said = undefined;
    applyShortcut(setting(SHORTCUT.key, true) !== false);
    applyFilters();
    for (const group of document.querySelectorAll(`${NEEDS_JS}[hidden]`)) {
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
    if (event.defaultPrevented || editable(event.target)) {
      return;
    }
    event.preventDefault(); // so the "/" isn't typed into the box, nor starts the browser's quick find
    box.focus();
    box.select(); // so typing replaces a query already there, as on the search page
  });

  applySettings();
})();
