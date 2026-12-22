// Sorts a table by the column whose header is clicked (`th[data-sort]`), such as the API tokens': `text`, first from A
// to Z, or `time`, first from the latest; again reverses it. The server marks the column it sorted by (`aria-sort`).
// Without JS, the headers are plain text.
(() => {
  "use strict";
  const text = new Intl.Collator(undefined, { numeric: true });
  const compare = { text: text.compare, time: (a, b) => (a < b ? -1 : a > b ? 1 : 0) };
  const first = { text: "ascending", time: "descending" };
  const reverse = { ascending: "descending", descending: "ascending" };

  // What a cell sorts by: a time's own, not as shown; none, such as "Never", comes before every time.
  function key(cell, kind) {
    return kind === "text" ? cell.textContent.trim() : Date.parse(cell.querySelector("time")?.dateTime) || -Infinity;
  }

  function sortBy(header) {
    const kind = header.dataset.sort;
    const order = reverse[header.getAttribute("aria-sort")] ?? first[kind];
    const sign = order === "ascending" ? 1 : -1;
    const body = header.closest("table").tBodies[0];
    const rows = [...body.rows].map((row) => ({ row, key: key(row.cells[header.cellIndex], kind) }));
    rows.sort((a, b) => sign * compare[kind](a.key, b.key));
    body.append(...rows.map(({ row }) => row));
    for (const other of header.parentElement.cells) {
      other.removeAttribute("aria-sort");
    }
    header.setAttribute("aria-sort", order);
  }

  for (const header of document.querySelectorAll("th[data-sort]")) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "sort";
    button.append(...header.childNodes);
    button.addEventListener("click", () => sortBy(header));
    header.append(button);
  }
})();
