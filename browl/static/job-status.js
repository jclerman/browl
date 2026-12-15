// The polls of the job status (P-5) and of the "loading" page's progress (U-16): once a poll's response sends the page
// to its fresh GET (`HX-Redirect`) or reloads it (`HX-Refresh`), as the job has ended, no more polls are sent. htmx
// goes on polling after it follows the header, and if the fresh page took longer than a poll to come, the next poll's
// redirect would abort its navigation (#203).
(() => {
  "use strict";
  const POLLED = "#job-status, #load-progress";
  let leaving = false; // a poll's response has sent the page to its fresh GET, or reloaded it

  document.addEventListener("htmx:beforeOnLoad", (event) => {
    const xhr = event.detail.xhr;
    if (
      event.target.closest?.(POLLED) &&
      (xhr.getResponseHeader("HX-Redirect") || xhr.getResponseHeader("HX-Refresh") === "true")
    ) {
      leaving = true;
    }
  });

  document.addEventListener("htmx:beforeRequest", (event) => {
    if (leaving && event.target.closest?.(POLLED)) {
      event.preventDefault();
    }
  });
})();
