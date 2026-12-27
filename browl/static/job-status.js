// The polls of the job status (P-5) and of the "loading" page's progress (U-16). Once a poll's response says the job
// has ended, the page goes to its fresh GET, but for the upload page, which updates itself in place (`upload.js`): htmx
// follows `HX-Redirect`, and this handles `HX-Refresh` itself, as htmx's `location.reload()` would re-send a POST that
// the gate answered with the "loading" page. Then no more polls are sent: htmx goes on polling after it follows the
// header, and if the fresh page took longer than a poll to come, the next poll's redirect would abort its navigation
// (#203).
(() => {
  "use strict";
  const POLLED = "#job-status, #load-progress";
  let leaving = false; // a poll's response has sent the page to its fresh GET

  // Load the page afresh by a GET. Going to a URL with a fragment would only scroll, so that page reloads: a GET too,
  // as browl's forms post to no fragment.
  function reload() {
    if (location.href.includes("#")) {
      location.reload();
    } else {
      location.replace(location.href);
    }
  }

  document.addEventListener("htmx:beforeOnLoad", (event) => {
    if (!event.target.closest?.(POLLED)) {
      return;
    }
    const xhr = event.detail.xhr;
    if (xhr.getResponseHeader("HX-Refresh") === "true") {
      leaving = true;
      event.preventDefault(); // htmx would reload
      reload();
    } else if (xhr.getResponseHeader("HX-Redirect")) {
      // The upload page brings itself up to date instead, by cancelling this event (`static/upload.js`).
      const ended = new CustomEvent("browl:load-ended", { bubbles: true, cancelable: true });
      if (event.target.dispatchEvent(ended)) {
        leaving = true;
      } else {
        event.preventDefault(); // htmx would follow the header
      }
    }
  });

  document.addEventListener("htmx:beforeRequest", (event) => {
    if (leaving && event.target.closest?.(POLLED)) {
      event.preventDefault();
    }
  });
})();
