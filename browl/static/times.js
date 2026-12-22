// Shows the page's times (`time[data-time]`, from `templates/times.html`) in the browser's time zone, named after
// each; pointing at one shows the UTC it was served with. Without JS, they stay in UTC.
(() => {
  "use strict";
  const pad = (number) => String(number).padStart(2, "0");

  function localize(time) {
    const at = new Date(time.dateTime);
    // The zone's name on that date, e.g. PST or PDT, or GMT+1 where the browser's language has no name for it.
    const zone = new Intl.DateTimeFormat(undefined, { timeZoneName: "short" })
      .formatToParts(at)
      .find((part) => part.type === "timeZoneName").value;
    const clock = [at.getHours(), at.getMinutes()];
    if (time.dataset.time === "seconds") {
      clock.push(at.getSeconds());
    }
    const date = [at.getFullYear(), at.getMonth() + 1, at.getDate()];
    time.title = time.textContent;
    time.textContent = `${date.map(pad).join("-")} ${clock.map(pad).join(":")} ${zone}`;
    delete time.dataset.time; // done, so it isn't read as UTC again if it's moved in the page
  }

  const localizeAll = (root) => root.querySelectorAll("time[data-time]").forEach(localize);

  localizeAll(document);
  // What htmx swaps in, such as the job status's polls: seen before it's drawn, so UTC doesn't flash.
  new MutationObserver((changes) => {
    for (const { addedNodes } of changes) {
      for (const node of addedNodes) {
        if (node instanceof Element) {
          if (node.matches("time[data-time]")) {
            localize(node);
          }
          localizeAll(node);
        }
      }
    }
  }).observe(document.body, { childList: true, subtree: true });
})();
