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
    indicator: "site-search-filtered", // "Filtered", in the bar
    unfilter: "site-search-unfilter", // its "×"
    links: ".search-page-link, .filtered-show", // to the search page, with them checked
    save: "save-filters",
    clear: "clear-filters",
    show: "show-saved-filters",
    note: "saved-filters-note",
    again: "suggest-again", // one of the box's `hx-trigger`s
  };
  // The search page's note on the saved filters, and its save button's labels.
  const SAID = {
    same: "✓ Applied to all searches",
    differ: "Saved filters differ.",
    refused: "Not saved: this browser doesn't let the site keep them.",
    unknownLoad: "Not saved: reload the page and try again.",
  };
  const SAVE_AS = { first: "Apply selected filters to all searches", update: "Update saved filters" };
  // What just happened, which the note says until the filters or the page's choices change.
  let said;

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

  // The served ontology's load, as the page shows it; NaN if the page doesn't say.
  const pageLoad = () => Number(document.getElementById(FORM)?.dataset.load ?? NaN);

  // The saved filters, if valid and saved under the page's load. Filters saved under another load may name properties
  // this ontology lacks, which would make every search "not found", so they're ignored. They aren't removed: a page
  // still open on an older load mustn't delete filters just saved under a newer one, and a load's time isn't
  // guaranteed to grow (the clock may be set back). Saving again replaces them.
  function savedFilters() {
    const saved = setting(FILTERS.key, null);
    const valid =
      saved !== null &&
      typeof saved === "object" &&
      Number.isSafeInteger(saved.load) &&
      Array.isArray(saved.filters) &&
      saved.filters.every(isPair);
    return valid && saved.load === pageLoad() ? saved.filters : [];
  }

  // The search page's filters, as checked: those the form would submit, but `values=all`, the default. Not the saved
  // filters' hidden fields, which carry `form=` too.
  const pageFilters = () =>
    [...document.querySelectorAll(`input[form="${FORM}"][name]:checked:not(.saved-filter)`)]
      .map((input) => [input.name, input.value])
      .filter((pair) => isPair(pair) && !(pair[0] === "values" && pair[1] === "all"));

  // Filters as a key, so two sets compare equal whatever their order.
  const asKey = (filters) => JSON.stringify(filters.map((pair) => pair.join("\n")).sort());

  // Show the saved filters. Except on the search page, which uses its own, they become the bar's form's hidden fields,
  // which the suggestions include (`hx-include`) and the form submits, and "Filtered" shows. On every page, the links
  // to the search page carry them. On the search page, the settings group says what saving would do.
  function applyFilters() {
    const form = document.getElementById(FORM);
    if (!form) {
      return;
    }
    for (const field of form.querySelectorAll(".saved-filter")) {
      field.remove();
    }
    const saved = savedFilters();
    const own = document.querySelector(`input[form="${FORM}"][name]:not(.saved-filter)`) !== null;
    const applied = own ? [] : saved;
    for (const [name, value] of applied) {
      const field = document.createElement("input");
      Object.assign(field, { type: "hidden", name, value, className: "saved-filter" });
      field.setAttribute("form", FORM); // for `hx-include`
      form.append(field);
    }
    document.getElementById(FILTERS.indicator).hidden = !applied.length;
    const path = form.getAttribute("action");
    for (const link of document.querySelectorAll(FILTERS.links)) {
      link.href = saved.length ? `${path}?${new URLSearchParams(saved)}` : path;
    }
    showSaving(saved, path);
  }

  // On the search page: whether the filters checked are those saved, and the buttons that would change that. "Show
  // saved" reloads the page, with its query, and the saved filters checked.
  function showSaving(saved, path) {
    const save = document.getElementById(FILTERS.save);
    if (!save) {
      return;
    }
    const checked = pageFilters();
    const same = saved.length > 0 && asKey(saved) === asKey(checked);
    save.hidden = same;
    save.disabled = !checked.length;
    save.textContent = saved.length ? SAVE_AS.update : SAVE_AS.first;
    document.getElementById(FILTERS.clear).hidden = !saved.length;
    const show = document.getElementById(FILTERS.show);
    show.hidden = !saved.length || same;
    const query = new URLSearchParams(window.location.search).get("q");
    show.href = `${path}?${new URLSearchParams([...(query ? [["q", query]] : []), ...saved])}`;
    document.getElementById(FILTERS.note).textContent = said ?? (same ? SAID.same : saved.length ? SAID.differ : "");
  }

  // Saving none isn't offered: the button is disabled. Without the page's load, filters couldn't be tied to it, so they
  // aren't saved.
  function saveFilters() {
    const load = pageLoad();
    if (Number.isNaN(load)) {
      said = SAID.unknownLoad;
    } else if (!setSetting(FILTERS.key, { load, filters: pageFilters() })) {
      said = SAID.refused;
    }
    applyFilters();
    focusSettings();
  }

  // On the search page, the button pressed may be hidden by what it did, so the focus moves to the group's first
  // button shown and enabled, else the shortcut's checkbox.
  function focusSettings() {
    const group = document.querySelector(SETTINGS);
    if (group && !group.contains(document.activeElement)) {
      const next = [...group.querySelectorAll("button")].find((button) => !button.hidden && !button.disabled);
      (next ?? document.getElementById(SHORTCUT.control)).focus();
    }
  }

  // Clear the saved filters. From the bar, its "×" is hidden, so the focus moves to the box; the box's suggestions
  // were the filters', so they're asked for again without them, which replaces (`hx-sync`) any request still under
  // way; or, for a blank box, it's aborted.
  function clearFilters(fromBar = false) {
    removeSetting(FILTERS.key);
    applyFilters();
    if (!fromBar) {
      focusSettings();
      return;
    }
    const { box, list, status } = parts();
    list.replaceChildren();
    status.textContent = "";
    box.focus();
    if (box.value) {
      box.dispatchEvent(new Event(FILTERS.again));
    } else {
      htmx.trigger(box, "htmx:abort");
    }
  }

  document.addEventListener("click", (event) => {
    const id = event.target.closest?.("button")?.id;
    said = undefined;
    if (id === FILTERS.save) {
      saveFilters();
    } else if (id === FILTERS.clear || id === FILTERS.unfilter) {
      clearFilters(id === FILTERS.unfilter);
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
