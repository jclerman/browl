// Hierarchy trees: opening and closing nodes in place, and the WAI-ARIA tree pattern's keys (DESIGN.md §2.9 "Tree
// pages"). It listens on the document, so it also serves trees added later.
(() => {
  "use strict";
  const TREE = '[role="tree"]';
  const ITEM = '[role="treeitem"]';
  const TOGGLE = ".tree-toggle";
  // The item of the entity the page is about, or shows; not by its class, which htmx sets late on what it swaps in.
  const CURRENT = `${ITEM}[aria-current]`;

  // A node's li holds its row (its toggle, item and counts) and its group; a paging link's, its item alone.
  const liOf = (item) => item.closest("li");
  const groupOf = (item) => liOf(item).querySelector(':scope > [role="group"]');
  const toggleOf = (item) => item.parentElement.querySelector(`:scope > ${TOGGLE}`);
  const itemOfToggle = (toggle) => toggle.parentElement.querySelector(`:scope > ${ITEM}`);
  const itemOf = (li) => li.querySelector(`:scope > ${ITEM}, :scope > .tree-row > ${ITEM}`);
  const isOpen = (item) => item.getAttribute("aria-expanded") === "true";

  // The items shown, walked through the tree's structure, so a key reads only the items near it.
  const firstItem = (tree) => tree.querySelector(ITEM);
  const parentLi = (li) => (li.parentElement.matches(TREE) ? null : li.parentElement.parentElement);

  function lastShownIn(li) {
    let item = itemOf(li);
    while (isOpen(item) && groupOf(item).lastElementChild) {
      item = itemOf(groupOf(item).lastElementChild);
    }
    return item;
  }

  function nextShown(item) {
    if (isOpen(item) && groupOf(item).firstElementChild) {
      return itemOf(groupOf(item).firstElementChild);
    }
    for (let li = liOf(item); li; li = parentLi(li)) {
      if (li.nextElementSibling) {
        return itemOf(li.nextElementSibling);
      }
    }
    return null;
  }

  function previousShown(item) {
    const li = liOf(item);
    if (li.previousElementSibling) {
      return lastShownIn(li.previousElementSibling);
    }
    const parent = parentLi(li);
    return parent && itemOf(parent);
  }

  // The item a request's toggle opens, or whose "Show more" made it.
  const sourceOf = (event) => event.detail.requestConfig?.elt ?? event.detail.elt;
  const requestFrom = (selector) => (event) => {
    const elt = sourceOf(event);
    return elt?.matches?.(selector) ? elt : null;
  };
  const toggleOfRequest = requestFrom(TOGGLE);
  const moreOfRequest = requestFrom(`.tree-paging > ${ITEM}`); // "Show more", or in the column, "previous"
  const siblingsOfRequest = requestFrom(`.tree-siblings > ${ITEM}`);

  // Only one item is in the Tab sequence, the roving one; the toggles are the mouse's, as the keys open and close
  // nodes. Applied to a tree once, and to what's added to it after, leaving the roving item as it is.
  function tame(container) {
    for (const item of container.querySelectorAll(`${ITEM}:not([tabindex])`)) {
      item.tabIndex = -1;
    }
    for (const toggle of container.querySelectorAll(TOGGLE)) {
      toggle.tabIndex = -1;
      toggle.setAttribute("aria-hidden", "true");
    }
  }

  function setUp(tree) {
    if (tree.dataset.roving) {
      return;
    }
    tree.dataset.roving = "true";
    tame(tree);
    const first = startItem(tree);
    if (first) {
      first.tabIndex = 0;
    }
  }

  // Where the keys start: in the hierarchy column, at the page's own entity, and on a tree page, at the one it shows.
  const startItem = (tree) => tree.querySelector(CURRENT) ?? firstItem(tree);

  // Where an entity shown is put in its scroller: a third of the way down, or below the rows stuck above it (its scroll
  // margin) if lower.
  const showAt = (item, height) => Math.max(height / 3, parseFloat(getComputedStyle(item).scrollMarginTop));

  // Each of the hierarchy column's trees scrolls within its own box, not the page, to show the page's entity, if it's
  // out of view (`showAt`), its toggle at the left.
  function showCurrent() {
    for (const scroller of document.querySelectorAll(".hierarchy-scroller")) {
      const current = scroller.querySelector(CURRENT);
      if (!current) {
        continue;
      }
      const shown = scroller.getBoundingClientRect();
      const at = current.parentElement.getBoundingClientRect(); // its line, from its toggle
      if (at.bottom > shown.top + scroller.clientHeight) {
        scroller.scrollTop += at.top - shown.top - showAt(current, scroller.clientHeight);
      }
      // Sideways, only as far as its name needs, so the levels above keep as much of theirs as they can.
      const name = current.getBoundingClientRect();
      const over = name.right - (shown.left + scroller.clientWidth);
      if (over > 0) {
        scroller.scrollLeft += Math.min(over, at.left - shown.left);
      }
    }
  }

  function rove(item) {
    for (const other of item.closest(TREE).querySelectorAll(`${ITEM}[tabindex="0"]`)) {
      other.tabIndex = -1;
    }
    item.tabIndex = 0;
  }

  function focusItem(item, options) {
    rove(item);
    item.focus(options);
  }

  // Scroll a tree page sideways to show an item's name with its toggle, clear of the bars (its scroll margins), only as
  // far as it needs, or if it doesn't fit, from its toggle. Browsers don't all do so when part of it is in view.
  function showName(item) {
    const { left, right } = item.getBoundingClientRect();
    const { scrollMarginLeft, scrollMarginRight } = getComputedStyle(item);
    const before = left - parseFloat(scrollMarginLeft);
    const over = right - (document.documentElement.clientWidth - parseFloat(scrollMarginRight));
    window.scrollBy(Math.min(before, Math.max(0, over)), 0);
  }

  // A node's toggle's hidden name says what it does: "Close <name>" while it's open, "Open <name>" while it's closed.
  function setOpen(item, open) {
    groupOf(item).hidden = !open;
    item.setAttribute("aria-expanded", open ? "true" : "false");
    const toggle = toggleOf(item);
    toggle.querySelector(".tree-toggle-verb").textContent = open ? "Close" : "Open";
    relink(toggle);
    keepPlace();
  }

  // Open a node: in place if its children are loaded, else through its toggle, which htmx fetches them for.
  function open(item) {
    const group = groupOf(item);
    if (group.hasAttribute("data-loaded")) {
      setOpen(item, true);
    } else {
      toggleOf(item).click();
    }
  }

  // Close a node; the focus, or the roving item, if hidden in it, moves to it.
  function close(item) {
    const group = groupOf(item);
    const hadFocus = group.contains(document.activeElement);
    const roving = group.querySelector(`${ITEM}[tabindex="0"]`);
    setOpen(item, false);
    if (hadFocus) {
      focusItem(item);
    } else if (roving) {
      rove(item);
    }
  }

  // Squashed levels (DESIGN.md §2.9 "Squashed levels"): how far the stuck rows roll up (`--tree-rolled`, which
  // `browl.css` places them by), and the marker for the levels gone under the marker's place. Worked out from the open
  // nodes' lis' boxes, which sticking doesn't move, so rolling can't feed back.
  const OPEN_GROUP = '[role="group"]:not([hidden])';
  const OPEN = `:scope > ${OPEN_GROUP}`;
  const MARKER = "tree-squash"; // its class
  const ROW = ":scope > .tree-row";
  const scrollerOf = (tree) => tree.closest(".hierarchy-scroller"); // else the page scrolls it
  const slot = (style, name) => parseInt(style.getPropertyValue(name), 10);

  // The index of a list's first li that ends below a height in the window, found by their boxes, which are in order down
  // the list.
  function firstBelow(list, height) {
    const lis = list.children;
    let low = 0;
    let high = lis.length;
    while (low < high) {
      const middle = (low + high) >> 1;
      if (lis[middle].getBoundingClientRect().bottom > height) {
        high = middle;
      } else {
        low = middle + 1;
      }
    }
    return low;
  }

  // The open nodes' lis across a band, with their depths and boxes.
  function openIn(list, from, to, depth, found) {
    const lis = list.children;
    for (let index = firstBelow(list, from); index < lis.length; index++) {
      const box = lis[index].getBoundingClientRect();
      if (box.top >= to) {
        break;
      }
      const group = lis[index].querySelector(OPEN);
      if (group) {
        found.push({ li: lis[index], depth, box });
        openIn(group, from, to, depth + 1, found);
      }
    }
    return found;
  }

  // A tree's rolling, read from its layout: how far its stuck rows roll, in whole pixels; the open nodes' lis across
  // the places, whose rows may stick; the lis hidden under the marker, the marker's own first; the marker's place; and
  // where a place's top is. A row coming into the last place takes it at once, from below, and the others make room.
  function measure(tree) {
    const measured = { rolled: 0, stuck: [], hidden: [], marked: 0, placeTop: null };
    const anyRoot = tree.querySelector(`:scope > li:has(> ${OPEN_GROUP}) > .tree-row`);
    if (!anyRoot || !tree.offsetParent) {
      return measured;
    }
    // The first place is where a root's row sticks, whichever root is stuck: the scroller's top, past its `top`.
    const scroller = scrollerOf(tree);
    const edge = scroller ? scroller.getBoundingClientRect().top + scroller.clientTop : 0;
    const stick = edge + parseFloat(getComputedStyle(anyRoot).top);
    const height = anyRoot.getBoundingClientRect().height;
    const placeTop = (place) => stick + place * height;
    const style = getComputedStyle(tree);
    const marked = slot(style, "--tree-marker-slot");
    const last = slot(style, "--tree-last-slot");
    const stuck = openIn(tree, placeTop(0), placeTop(last + 1), 0, []);
    let deepest = null;
    for (const { li, depth, box } of stuck) {
      if (box.bottom <= placeTop(last)) {
        continue; // it ends above the last place
      }
      const by = Math.round(depth * height - Math.max(box.top - placeTop(0), last * height));
      if (by > measured.rolled) {
        measured.rolled = by;
        deepest = li;
      }
    }
    const gone = Math.floor(measured.rolled / height); // the levels wholly under the marker's place's row
    if (gone) {
      const path = [];
      for (let li = deepest; li; li = parentLi(li)) {
        path.unshift(li);
      }
      measured.hidden = path.slice(marked, marked + gone + 1);
    }
    return { ...measured, stuck: stuck.map(({ li }) => li), marked, placeTop };
  }

  // The rows `--tree-rolled` is set on, by tree: only those that may stick, so the others aren't restyled as it
  // changes.
  const rolledRows = new WeakMap();

  function apply(tree, { rolled, stuck, hidden }) {
    if (!tree.dataset.rolling) {
      tree.dataset.rolling = "true"; // so `browl.css` layers its rows for rolling
    }
    const rows = new Set(stuck.map((li) => li.querySelector(ROW)));
    for (const row of rolledRows.get(tree) ?? []) {
      if (!rows.has(row)) {
        row.style.removeProperty("--tree-rolled");
      }
    }
    rolledRows.set(tree, rows);
    const value = `${rolled}px`;
    for (const row of rows) {
      if (row.style.getPropertyValue("--tree-rolled") !== value) {
        row.style.setProperty("--tree-rolled", value);
      }
    }
    let marker = tree.querySelector(`.${MARKER}`);
    if (!hidden.length) {
      marker?.remove();
      return;
    }
    if (!marker) {
      marker = document.createElement("span");
      marker.className = MARKER;
      marker.setAttribute("aria-hidden", "true");
    }
    // The column's "… N levels hidden" row stands for its levels.
    const levels = hidden.reduce((sum, li) => sum + Number(li.dataset.levels ?? 1), 0);
    const text = `… ${levels.toLocaleString("en")} levels`;
    if (marker.textContent !== text) {
      marker.textContent = text;
    }
    const row = hidden[0].querySelector(ROW);
    if (marker.parentElement !== row) {
      row.append(marker);
    }
  }

  // Every tree's layout read before any is written to, so it's laid out once.
  function squash(trees) {
    const measured = [...trees].map((tree) => [tree, measure(tree)]);
    for (const [tree, each] of measured) {
      apply(tree, each);
    }
  }

  // Once a frame at most, for the trees a scroll moved within their scrollers: the page's, or a column's tree's box's.
  const pending = new Set();
  function schedule(trees) {
    const idle = !pending.size;
    for (const tree of trees) {
      pending.add(tree);
    }
    if (idle && pending.size) {
      requestAnimationFrame(() => {
        const trees = [...pending];
        pending.clear();
        squash(trees);
      });
    }
  }

  document.addEventListener(
    "scroll",
    (event) => {
      const scroller = event.target instanceof Element ? event.target : null;
      const trees = (scroller ?? document).querySelectorAll(TREE);
      schedule([...trees].filter((tree) => scrollerOf(tree) === scroller));
    },
    { capture: true, passive: true },
  );
  // A tree's height changes as a node opens or closes, more nodes are shown, or it's shown, folded no more; measured
  // before it's drawn.
  const resized = new ResizeObserver((entries) => squash(entries.map((entry) => entry.target)));

  // A click on the marker moves to the first level it hides, which is then shown, even if it had the focus.
  document.addEventListener("click", (event) => {
    const marker = event.target.closest?.(`.${MARKER}`);
    if (marker) {
      const item = itemOf(marker.closest("li"));
      focusItem(item);
      reveal(item);
    }
  });

  // An item moved to, hidden under the marker, is scrolled to the place below it, so that the rows roll back and it's
  // shown; the scroll re-squashes the tree before it's drawn.
  function reveal(item) {
    const tree = item.closest(TREE);
    const li = liOf(item);
    const { hidden, marked, placeTop } = measure(tree);
    if (!hidden.includes(li)) {
      return;
    }
    const by = li.getBoundingClientRect().top - placeTop(marked + 1);
    const scroller = scrollerOf(tree);
    if (scroller) {
      scroller.scrollTop += by;
    } else {
      window.scrollBy(0, by);
    }
  }

  // Trees, as loaded, or as the hash-IRI script moves a page in.
  function watch() {
    for (const tree of document.querySelectorAll(TREE)) {
      resized.observe(tree);
    }
  }

  for (const tree of document.querySelectorAll(TREE)) {
    setUp(tree);
  }
  watch();
  showCurrent();

  // A tree page's open rows, and the individuals list's heading row in a short window, stick below the navigation
  // bar, and the rows below the title's line too if it has the bars' controls. Their heights vary as they wrap, and the
  // title's line isn't pinned in a short window; so the rows squash afresh.
  const bar = document.querySelector(".site-bar");
  if (bar && document.querySelector(".tree-page, .individuals-page")) {
    const head = document.querySelector(".tree-head:has(.tree-bars-switch)");
    const place = () => {
      const { style } = document.documentElement;
      style.setProperty("--site-bar-height", `${bar.offsetHeight}px`);
      if (head) {
        style.setProperty("--tree-head-height", `${head.offsetHeight}px`);
      }
      squash(document.querySelectorAll(TREE));
    };
    const resizes = new ResizeObserver(place);
    for (const pinned of [bar, head].filter(Boolean)) {
      resizes.observe(pinned);
    }
    window.addEventListener("resize", () => schedule(document.querySelectorAll(TREE)));
    place(); // before anything is scrolled to
  }

  // A tree page's address and place (DESIGN.md §2.9 "Keeping one's place"). The address names the nodes shown open, and
  // `history.state` keeps where an item is in the window, so that a reload, or going back to a page the browser hasn't
  // kept, shows the same nodes at the same place, even if rows above it are missing.
  const pageTree = document.querySelector(`.tree-page ${TREE}`);
  const PLACE = "treePlace"; // its key in `history.state`, and in `sessionStorage` as the page is left
  const SETTLED_MS = 200; // after the last scroll, as browsers limit how often an entry may change
  const RETRY_MS = 1000;
  const TREE_LINKS = `.tree-page :is(${TOGGLE}, .tree-paging > ${ITEM})`; // the links to the tree itself
  const setting = (name) => Number(pageTree.dataset[name]); // the server's limits (`browl.trees`)
  const encoded = (params) => new URLSearchParams(params).toString();
  const isShown = (item) => item && !item.closest("[hidden]");

  let placed = pageTree?.dataset.place ?? null; // the address's `place=`, or what the server shows for the address
  let written = null; // the query for the page as it was when its address was last set; null if unknown
  let settling = 0; // the timer until the place is kept
  let followed = null; // the item whose link was last followed, until the reader does something else

  // A node as the server names it in links.
  const nodeOf = (toggle) => new URL(toggle.getAttribute("hx-get"), location.href).searchParams.get("node");

  // The nodes shown open, in tree order, each once, but for those open by default, and those of these closed; as they'd
  // be once a toggle, if given, is used, which closes its node wherever it's shown.
  function openNodes(flip) {
    const opening = flip && !isOpen(itemOfToggle(flip));
    const closing = flip && !opening ? nodeOf(flip) : null;
    const open = new Set();
    const closed = new Set();
    const walk = (list) => {
      for (const li of list.children) {
        const toggle = li.querySelector(`${ROW} > ${TOGGLE}`);
        if (!toggle) {
          continue;
        }
        const byDefault = toggle.hasAttribute("data-default-open");
        const wasOpen = isOpen(itemOfToggle(toggle));
        const isNow = toggle === flip ? opening : wasOpen && (closing === null || nodeOf(toggle) !== closing);
        if (isNow !== byDefault) {
          (isNow ? open : closed).add(nodeOf(toggle));
        }
        if (isNow) {
          walk(groupOf(itemOfToggle(toggle)));
        }
      }
    };
    walk(pageTree);
    return { open, closed };
  }

  // An element id's index in each list down to it, and the page of nodes an index is in.
  const indicesOf = (id) => id.split("-").slice(1).map(Number);
  const pageOf = (index) => Math.floor(index / setting("childPage"));

  // Whether the page for a place, or for none, shows an item, given its id, if the nodes above it are open.
  function shows(place, id) {
    const at = place ? indicesOf(place) : [];
    let along = true; // whether the list is one down to the place
    return indicesOf(id).every((index, level) => {
      const page = along && level < at.length ? pageOf(at[level]) : 0;
      along &&= at[level] === index;
      return pageOf(index) === page;
    });
  }

  // The `place=` that shows an item: the one there is if it does, so the address changes only as it needs to; else the
  // item's id, if it's past a first page. On a page near the limits, it's always the item's, whose lists then have room
  // before others (`browl.trees.MAX_SHOWN`).
  function placeOf(id, chars) {
    const rows = pageTree.querySelectorAll(ITEM).length;
    const crowded = rows >= setting("maxShown") || rows * chars >= setting("maxLinkChars");
    if (!crowded && shows(placed, id)) {
      return placed;
    }
    return crowded || indicesOf(id).some(pageOf) ? id : null;
  }

  // The query and `place=` for the page as it is, or once a toggle is used (`flip`), that keep an item, or a paging
  // link's page, given its `place`. The nodes that don't fit, by number or length, are left out: those above the item
  // are kept first, then those in the window, and then the rest in tree order.
  function address(item, { flip, place } = {}) {
    const { open, closed } = openNodes(flip);
    const first = [];
    for (let li = liOf(item); li; li = parentLi(li)) {
      first.unshift(li);
    }
    first.push(...openIn(pageTree, 0, window.innerHeight, 0, []).map(({ li }) => li));
    const toggles = first.map((li) => li.querySelector(`${ROW} > ${TOGGLE}`)).filter(Boolean);
    const rest = [...closed].map((node) => ["closed", node]);
    if (pageTree.dataset.show) {
      rest.push(["show", pageTree.dataset.show]);
    }
    const spare = encoded([...rest, ["place", place ?? item.id]]).length + 2;
    let room = setting("maxAddress") - (location.origin + location.pathname + location.hash).length - spare;
    const kept = new Set();
    for (const node of new Set([...toggles.map(nodeOf).filter((node) => open.has(node)), ...open])) {
      room -= encoded([["open", node]]).length + 1;
      if (room < 0 || kept.size === setting("maxOpen")) {
        break;
      }
      kept.add(node);
    }
    const params = [...[...open].filter((node) => kept.has(node)).map((node) => ["open", node]), ...rest];
    const to = place === undefined ? placeOf(item.id, encoded(params).length) : place;
    if (pageTree.dataset.show && !kept.size && !closed.size && !to) {
      params.unshift(["open", ""]); // none open: alone, `show=` would open the nodes above its own
    }
    if (to) {
      params.push(["place", to]);
    }
    return { query: encoded(params), place: to };
  }

  // A link to the tree itself (for a modifier-click, or a failed fetch) opens the page as it is now, but for what the
  // link does: a toggle's opens or closes its node, and a paging link's shows its page.
  function relink(link) {
    if (!link.matches(TREE_LINKS)) {
      return; // the hierarchy column's are to the nodes' pages
    }
    const url = new URL(link.href);
    const change = link.matches(TOGGLE) ? { flip: link } : { place: url.searchParams.get("place") };
    url.search = address(link.matches(TOGGLE) ? itemOfToggle(link) : link, change).query;
    link.setAttribute("href", url.pathname + url.search + url.hash);
  }

  for (const name of ["pointerover", "focusin"]) {
    document.addEventListener(name, (event) => {
      const link = event.target.closest?.(TREE_LINKS);
      if (link) {
        relink(link);
      }
    });
  }

  // The first node's item, down from a height in the window that depends on its level, as rows are stuck above it.
  function itemFrom(list, edge, depth = 0) {
    const from = edge(depth);
    for (let li = list.children[firstBelow(list, from)]; li; li = li.nextElementSibling) {
      if (li.getBoundingClientRect().top >= from - 1 && itemOf(li).id) {
        return itemOf(li); // a link to a page of nodes has no id
      }
      const group = li.querySelector(OPEN);
      const found = group && itemFrom(group, edge, depth + 1);
      if (found) {
        return found;
      }
    }
    return null;
  }

  function lastItem() {
    let item = lastShownIn(pageTree.lastElementChild);
    while (!item.id) {
      item = previousShown(item);
    }
    return item;
  }

  // Keep the page's address, and the place of an item in the window: the one followed, else the first in view that
  // the address's page shows, which is the page of the item in the window's middle.
  function keepPlace() {
    if (!pageTree) {
      return;
    }
    clearTimeout(settling);
    settling = 0;
    const middle = window.innerHeight / 2;
    const main = followed ?? itemFrom(pageTree, () => middle) ?? lastItem();
    const { query, place } = address(main);
    let item = main;
    if (!followed) {
      const { placeTop } = measure(pageTree);
      const places = slot(getComputedStyle(pageTree), "--tree-last-slot") + 1;
      const under = (document.querySelector(".tree-head") ?? bar).getBoundingClientRect().bottom;
      item = itemFrom(pageTree, (depth) => (placeTop ? placeTop(Math.min(depth, places)) : under));
      while (item && item !== main && !(item.id && shows(place, item.id))) {
        item = nextShown(item);
      }
      item ??= main;
    }
    const { left, top } = liOf(item).getBoundingClientRect(); // its row may be stuck
    const entry = history.state?.[PLACE]?.entry ?? Date.now(); // tells the tab's entries apart
    const state = { ...history.state, [PLACE]: { entry, id: item.id, left, top } };
    try {
      if (query === written) {
        history.replaceState(state, "");
      } else {
        history.replaceState(state, "", location.pathname + (query && `?${query}`) + location.hash);
        written = query;
        placed = place;
      }
    } catch {
      settling = setTimeout(keepPlace, RETRY_MS); // the browser's limit on changes was reached
    }
  }

  // As a page is left, its entry's state may no longer change (Chromium, Firefox), so what a scroll just before changed
  // is kept in the tab's storage, for the entry.
  function storePlace() {
    if (settling) {
      keepPlace();
    }
    try {
      sessionStorage.setItem(PLACE, JSON.stringify(history.state?.[PLACE] ?? null));
    } catch {
      // Without storage, the place is the one last kept.
    }
  }

  function takePlace() {
    const kept = history.state?.[PLACE]; // only a page loaded again has one, as a new entry has no state
    let stored = null;
    try {
      stored = JSON.parse(sessionStorage.getItem(PLACE));
      sessionStorage.removeItem(PLACE);
    } catch {
      // As above
    }
    return kept && stored?.entry === kept.entry ? stored : kept;
  }

  // Put the item kept back where it was in the window, or if it's gone, the nearest node above it.
  function restorePlace({ id, left, top }) {
    let at = id;
    while (at && !isShown(document.getElementById(at))) {
      at = at.slice(0, Math.max(0, at.lastIndexOf("-")));
    }
    if (at) {
      const box = liOf(document.getElementById(at)).getBoundingClientRect();
      window.scrollBy({ left: box.left - left, top: box.top - top, behavior: "instant" });
    }
  }

  if (pageTree) {
    history.scrollRestoration = "manual";
    const kept = takePlace();
    const linked = document.getElementById(location.hash.slice(1))?.closest(CURRENT); // the entity a link shows
    const settle = () => {
      if (kept?.id) {
        restorePlace(kept);
      } else if (linked) {
        const by = liOf(linked).getBoundingClientRect().top - showAt(linked, window.innerHeight);
        window.scrollBy({ top: by, behavior: "instant" }); // sideways, the browser does, by its scroll margins
      }
    };
    let acted = false;
    for (const name of ["pointerdown", "wheel", "touchstart", "keydown"]) {
      const act = () => {
        acted = true;
        followed = null;
      };
      document.addEventListener(name, act, { capture: true, passive: true });
    }
    settle();
    written = address(document.getElementById(placed ?? "") ?? firstItem(pageTree)).query;
    if (!kept) {
      history.replaceState({ ...history.state, [PLACE]: { entry: Date.now() } }, ""); // its place comes with a scroll
    }
    // Again once it's loaded, and then drawn, as the browser may scroll to the address's fragment until then (WebKit).
    const again = () => !acted && settle();
    window.addEventListener("load", () => {
      again();
      requestAnimationFrame(() => requestAnimationFrame(again));
    });

    document.addEventListener(
      "scroll",
      (event) => {
        if (event.target === document) {
          clearTimeout(settling);
          settling = setTimeout(keepPlace, SETTLED_MS);
        }
      },
      { passive: true },
    );
    document.addEventListener(
      "click",
      (event) => {
        const item = event.target.closest?.(ITEM);
        if (item?.id && pageTree.contains(item)) {
          followed = item;
          keepPlace();
        }
      },
      true,
    );
    window.addEventListener("pagehide", storePlace);
    window.addEventListener("pageshow", (event) => {
      if (event.persisted) {
        followed = null;
      }
    });
    // Back from a fragment's entry on this page: the page is as it was, but the entry's address may not be.
    window.addEventListener("popstate", () => {
      written = null;
      if (history.state?.[PLACE]?.id) {
        restorePlace(history.state[PLACE]);
      }
    });
  }

  const main = document.querySelector("main");
  if (main) {
    // A page the hash-IRI script moves in.
    new MutationObserver(() => {
      watch();
      showCurrent();
    }).observe(main, { childList: true });
  }
  // A column that was folded had nothing to show.
  document.addEventListener("change", (event) => {
    if (event.target.id === "hierarchy-shown" && event.target.checked) {
      showCurrent();
    }
  });

  // The item focused, e.g. by a click, is the roving one. A toggle a click focuses passes the focus to its item, so
  // the keys work. A tree the page gained later, e.g. through the hash-IRI script, is set up once focus first enters
  // it, which may be on a toggle, before the first item.
  document.addEventListener("focusin", (event) => {
    const target = event.target;
    const tree = target.closest?.(TREE);
    if (!tree) {
      return;
    }
    const item = target.matches(TOGGLE) ? itemOfToggle(target) : target.closest(ITEM);
    if (!tree.dataset.roving) {
      setUp(tree);
      const to = item ?? startItem(tree);
      if (to) {
        focusItem(to);
      }
    } else if (item === target) {
      rove(item);
      reveal(item);
      if (!scrollerOf(tree) && item.matches(":focus-visible")) {
        showName(item);
      }
    } else if (item) {
      focusItem(item, { preventScroll: !scrollerOf(tree) }); // its toggle was clicked, so it's in view
    }
  });

  document.addEventListener("keydown", (event) => {
    const item = event.target.closest?.(ITEM);
    const tree = item?.closest(TREE);
    if (!tree || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) {
      return;
    }
    const group = item.hasAttribute("aria-expanded") ? groupOf(item) : null;
    let to = null;
    switch (event.key) {
      case "ArrowDown":
        to = nextShown(item);
        break;
      case "ArrowUp":
        to = previousShown(item);
        break;
      case "Home":
        to = firstItem(tree);
        break;
      case "End":
        to = lastShownIn(tree.lastElementChild);
        break;
      case "ArrowRight":
        if (group && !isOpen(item)) {
          open(item);
        } else if (group) {
          to = group.querySelector(ITEM);
        }
        break;
      case "ArrowLeft":
        if (group && isOpen(item)) {
          close(item);
        } else {
          const parent = parentLi(liOf(item));
          to = parent && itemOf(parent);
        }
        break;
      default:
        return; // Enter follows the link: the entity's page, or the next page of nodes
    }
    event.preventDefault();
    if (to) {
      focusItem(to);
    }
  });

  // The full counts a tree page shows when a node's are pointed at end within its row, and the window: past it, they're
  // moved left, over the name, by `--tree-nudge`, which the stylesheet applies on screen alone. A count on its bar
  // keeps within its row by itself, as it's sticky.
  document.addEventListener("pointerover", (event) => {
    const full = event.target.closest?.(".tree-area .tree-counts")?.querySelector(".tree-full");
    if (full) {
      const row = full.closest(".tree-row").getBoundingClientRect();
      const end = Math.min(row.right, document.documentElement.clientWidth);
      full.style.removeProperty("--tree-nudge");
      full.style.setProperty("--tree-nudge", `${Math.min(0, end - full.getBoundingClientRect().right)}px`);
    }
  });

  // A toggle whose children are loaded opens or closes them in place, with no request.
  document.addEventListener("htmx:confirm", (event) => {
    const toggle = toggleOfRequest(event);
    if (!toggle) {
      return;
    }
    const item = itemOfToggle(toggle);
    if (groupOf(item).hasAttribute("data-loaded")) {
      event.preventDefault();
      if (isOpen(item)) {
        close(item);
      } else {
        open(item);
      }
    }
  });

  for (const name of ["htmx:beforeRequest", "htmx:afterRequest"]) {
    document.addEventListener(name, (event) => {
      const toggle = toggleOfRequest(event);
      if (toggle) {
        groupOf(itemOfToggle(toggle)).setAttribute("aria-busy", String(name === "htmx:beforeRequest"));
      }
    });
  }

  // "Show more" replaces itself with the next page; where it had the focus, the page's first item takes it. In the
  // hierarchy column, the link to the previous page, always its list's first, replaces itself with that page, and its
  // last item, just above where the link was, takes the focus.
  let shownMore = null; // where the page goes, while it's swapped in
  let siblingsFocused = false; // whether "Show its siblings", which they replace, had the focus
  document.addEventListener("htmx:beforeSwap", (event) => {
    const siblings = siblingsOfRequest(event);
    if (siblings) {
      siblingsFocused = document.activeElement === siblings;
    }
    const more = moreOfRequest(event);
    if (more) {
      const li = more.parentElement;
      shownMore = {
        list: li.parentElement,
        before: li.previousElementSibling,
        after: li.nextElementSibling,
        focused: document.activeElement === more,
      };
    }
  });

  document.addEventListener("htmx:afterSwap", (event) => {
    if (siblingsOfRequest(event)) {
      shownSiblings(event.detail.target);
      return;
    }
    const toggle = toggleOfRequest(event);
    if (toggle) {
      const item = itemOfToggle(toggle);
      const group = groupOf(item);
      group.setAttribute("data-loaded", "");
      if (item.closest(TREE)?.dataset.roving) {
        tame(group);
      }
      setOpen(item, true);
      return;
    }
    if (!moreOfRequest(event) || !shownMore) {
      return;
    }
    const { list, before, after, focused } = shownMore;
    shownMore = null;
    if (list.closest(TREE)?.dataset.roving) {
      tame(list);
    }
    if (list.closest(TREE) === pageTree) {
      keepPlace();
    }
    let edge; // the page's first node, or for a previous page, its last
    if (before) {
      edge = before.nextElementSibling;
    } else {
      edge = after ? after.previousElementSibling : list.lastElementChild;
    }
    const item = edge && itemOf(edge);
    const tree = list.closest(TREE);
    if (focused && item) {
      focusItem(item);
    } else if (tree?.dataset.roving && !tree.querySelector(`${ITEM}[tabindex="0"]`)) {
      const to = item ?? firstItem(tree); // "Show more" was the roving item
      if (to) {
        rove(to);
      }
    }
  });

  // The page's entity's siblings, in place of its first parent's children shown: the entity, among them, takes the
  // focus if "Show its siblings" had it, or the roving tabindex if that was it, and stays in view.
  function shownSiblings(list) {
    const tree = list.closest(TREE);
    const current = list.querySelector(CURRENT);
    if (tree?.dataset.roving) {
      tame(list);
      if (current && (siblingsFocused || !tree.querySelector(`${ITEM}[tabindex="0"]`))) {
        rove(current);
      }
    }
    if (current && siblingsFocused) {
      current.focus({ preventScroll: true });
    }
    siblingsFocused = false;
    showCurrent();
  }

  // Children that couldn't be fetched (e.g. the site is loading, or the network failed) are left to the page that
  // shows them.
  for (const name of ["htmx:responseError", "htmx:sendError"]) {
    document.addEventListener(name, (event) => {
      const link = toggleOfRequest(event) ?? moreOfRequest(event) ?? siblingsOfRequest(event);
      if (link) {
        relink(link);
        location.assign(link.href);
      }
    });
  }
})();
