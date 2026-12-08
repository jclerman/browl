// Page tabs (DESIGN.md §2.9): the keyboard support, and the tabs' state and URL once htmx swaps a panel in; and the
// paged tabs' and the individuals list's paging (§2.8, §2.9), whose pages htmx swaps in too, each a history entry. It
// listens on the document, so it also serves tabs the hash-IRI script adds.
(() => {
  "use strict";
  const TAB = '[role="tablist"] > [role="tab"]';
  const PAGER = ".pager";
  // The history state's key for the paged panel an entry shows, which Back and Forward fetch; htmx's own is `htmx`.
  const PANEL = "browlPanel";

  const tabsOf = (tab) => Array.from(tab.parentElement.querySelectorAll(':scope > [role="tab"]'));
  const isSelected = (tab) => tab.getAttribute("aria-selected") === "true";

  // The element that made a request; `detail.elt` is the swap's target in some events, such as htmx:afterSwap.
  const sourceOf = (event) => event.detail.requestConfig?.elt ?? event.detail.elt;

  // The tab that made a request. Not an element within a tab, such as a label fetched once the page renders, which
  // makes requests of its own.
  const tabOfRequest = (event) => {
    const elt = sourceOf(event);
    return elt?.matches?.(TAB) ? elt : null;
  };

  // The paging's control that made a request, a link or the form; or the pager itself, the source of Back and Forward.
  const controlOfRequest = (event) => {
    const elt = sourceOf(event);
    return elt?.closest?.(PAGER) ? elt : null;
  };
  const isRestore = (control) => control.matches(PAGER);

  const shownPager = () => document.querySelector(`#tab-panel ${PAGER}`);

  // A history state that records the panel shown, if it has paging; else none.
  function withPanel(state) {
    const { [PANEL]: _, ...next } = state ?? {};
    const pager = shownPager();
    return pager ? { ...next, [PANEL]: pager.dataset.panel } : next;
  }

  // The URL a control loads without JS; the first page's without `page`, as the server redirects it.
  function pageUrl(control) {
    if (control.matches("a")) {
      return control.href;
    }
    const url = new URL(control.action);
    const query = new URLSearchParams(new FormData(control));
    if (query.get("page") === "1") {
      query.delete("page");
    }
    url.search = query;
    return url.href;
  }

  // The URL shown; a popstate that keeps it, such as a click on a link to it, leaves the page as it is.
  let shown = location.href;
  function setHistory(method, state, url) {
    history[method](state, "", url);
    shown = location.href;
  }

  // Only the selected tab is in the Tab sequence; set once focus first enters a tab list.
  function rove(tabs) {
    for (const tab of tabs) {
      tab.tabIndex = isSelected(tab) ? 0 : -1;
    }
  }

  document.addEventListener("focusin", (event) => {
    const tab = event.target.closest?.(TAB);
    if (!tab || tab.parentElement.dataset.roving) {
      return;
    }
    const tabs = tabsOf(tab);
    tab.parentElement.dataset.roving = "true";
    rove(tabs);
    const from = event.relatedTarget;
    if (!isSelected(tab) && !(from && tab.parentElement.contains(from))) {
      tabs.find(isSelected)?.focus(); // focus entering the list lands on the selected tab
    }
  });

  document.addEventListener("keydown", (event) => {
    const tab = event.target.closest?.(TAB);
    if (!tab || event.altKey || event.ctrlKey || event.metaKey) {
      return;
    }
    const tabs = tabsOf(tab);
    const index = tabs.indexOf(tab);
    const to = {
      ArrowRight: tabs[(index + 1) % tabs.length],
      ArrowLeft: tabs[(index - 1 + tabs.length) % tabs.length],
      Home: tabs[0],
      End: tabs[tabs.length - 1],
    }[event.key];
    if (to) {
      event.preventDefault();
      to.focus();
    } else if (event.key === " ") {
      event.preventDefault(); // Enter follows the link already; Space would scroll
      tab.click();
    }
  });

  let pageLoading = null; // the request for a page's panel, while it's pending
  document.addEventListener("htmx:beforeRequest", (event) => {
    if (controlOfRequest(event)) {
      pageLoading = event.detail.xhr;
    }
  });
  document.addEventListener("htmx:afterRequest", (event) => {
    if (event.detail.xhr === pageLoading) {
      pageLoading = null;
    }
  });

  // Before htmx's `hx-sync` handling, which aborts the pending request. A click on the selected tab cancels another
  // tab's (in htmx:beforeRequest, below), but leaves a page's to load, as that's the selected tab's too.
  document.addEventListener("htmx:confirm", (event) => {
    const tab = tabOfRequest(event);
    if (tab && isSelected(tab) && pageLoading) {
      event.preventDefault();
      return;
    }
    const number = controlOfRequest(event)?.elements?.page;
    if (number?.value) {
      number.value = String(number.valueAsNumber); // e.g. `02` or `2e0`, so the page has one URL
    }
  });

  // The selected tab's panel is already shown, so it isn't fetched again.
  document.addEventListener("htmx:beforeRequest", (event) => {
    const tab = tabOfRequest(event);
    if (tab && isSelected(tab)) {
      event.preventDefault();
    }
  });

  document.addEventListener("htmx:afterSwap", (event) => {
    const tab = tabOfRequest(event);
    if (!tab) {
      return;
    }
    const tabs = tabsOf(tab);
    for (const other of tabs) {
      other.setAttribute("aria-selected", other === tab ? "true" : "false");
    }
    rove(tabs);
    if (tab.parentElement.contains(document.activeElement)) {
      tab.focus(); // e.g. a first click, whose focus went to the tab selected before
    }
    event.detail.target.setAttribute("aria-labelledby", tab.id);
    // Replaced, not pushed: switching tabs isn't a navigation, and htmx's own history would fight the hash-IRI script.
    setHistory("replaceState", withPanel(history.state), tab.href);
  });

  // A panel that couldn't be fetched (e.g. the site is loading, or the network failed) is left to the tab's page, or
  // the paged page's.
  for (const name of ["htmx:responseError", "htmx:sendError"]) {
    document.addEventListener(name, (event) => {
      const tab = tabOfRequest(event);
      const control = controlOfRequest(event);
      if (tab) {
        location.assign(tab.href);
      } else if (control && isRestore(control)) {
        location.reload(); // its URL is already the page's
      } else if (control) {
        location.assign(pageUrl(control));
      }
    });
  }

  // Paging: Previous, Next and the form (`pager.html`) fetch a page's panel with htmx, and push its
  // page's URL; Back and Forward fetch the panel each entry records. Not htmx's own history, which would fight the
  // hash-IRI script.

  // The entry left records the panel it shows, e.g. that of the page as served, so Back to it swaps that panel in. Not
  // over a record: the panel shown may be another entry's, whose Back or Forward is still loading.
  document.addEventListener("htmx:beforeRequest", (event) => {
    const control = controlOfRequest(event);
    if (control && !isRestore(control) && !history.state?.[PANEL]) {
      setHistory("replaceState", withPanel(history.state));
    }
  });

  let hadFocus = false; // whether the panel had the focus before a page was swapped in
  document.addEventListener("htmx:beforeSwap", (event) => {
    if (controlOfRequest(event)) {
      hadFocus = event.detail.target.contains(document.activeElement);
    }
  });

  document.addEventListener("htmx:afterSwap", (event) => {
    const control = controlOfRequest(event);
    if (!control) {
      return;
    }
    if (!isRestore(control)) {
      const url = pageUrl(control);
      setHistory(url === location.href ? "replaceState" : "pushState", withPanel(history.state), url);
    }
    const panel = event.detail.target;
    panel.scrollTop = 0;
    // Where the page scrolls rather than the panel (a short window, or the one-page view), up to the panel's top,
    // below the sticky navigation bar.
    const below = document.querySelector(".site-bar")?.getBoundingClientRect().bottom ?? 0;
    const above = below - panel.getBoundingClientRect().top;
    if (above > 0) {
      window.scrollBy(0, -above);
    }
    // htmx refocuses the control with the same `id`; the panel, if the new page lacks it (e.g. Next on the last).
    if (hadFocus && !panel.contains(document.activeElement)) {
      panel.focus({ preventScroll: true });
    }
  });

  // htmx refocuses the page box after a swap, but can't restore its caret (a number box has no selection to read),
  // so the caret lands before the number. Setting the value again puts it after, so Backspace edits the number.
  document.addEventListener("htmx:afterSettle", (event) => {
    const box = document.activeElement;
    if (controlOfRequest(event) && box?.matches?.(`${PAGER} input[type="number"]`)) {
      const value = box.value;
      box.value = "";
      box.value = value;
    }
  });

  window.addEventListener("hashchange", () => {
    shown = location.href;
  });

  window.addEventListener("popstate", (event) => {
    const from = new URL(shown);
    shown = location.href;
    if (location.href === from.href) {
      setHistory("replaceState", withPanel(event.state)); // e.g. a link's, whose entry has lost its state
      return;
    }
    if (location.hash !== from.hash) {
      return; // the hash-IRI script's
    }
    // Every other entry of this page's is one the paging pushed, or one that showed a tab since; one that records no
    // panel, or one whose panel is another tab's than the one shown, names another tab's URL, so it's loaded. Pushed
    // entries outlive a reload.
    const url = event.state?.[PANEL] && new URL(event.state[PANEL], location.href);
    const pager = shownPager();
    const tabOf = (panel) => panel.searchParams.get("tab");
    if (
      url?.origin === location.origin &&
      pager &&
      tabOf(url) === tabOf(new URL(pager.dataset.panel, location.href))
    ) {
      htmx.ajax("GET", url.href, { source: pager, target: "#tab-panel" });
    } else {
      location.reload();
    }
  });
})();
