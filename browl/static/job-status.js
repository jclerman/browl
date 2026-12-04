// The job status's polls (P-5): once a poll's response sends the page to its fresh GET (`HX-Redirect`, as the job has
// ended), no more polls are sent. htmx goes on polling after it follows the header, and if the fresh page took longer
// than a poll to come, the next poll's redirect would abort its navigation (#203).
(() => {
  "use strict";
  let leaving = false; // a poll's response has sent the page to its fresh GET

  document.addEventListener("htmx:beforeOnLoad", (event) => {
    if (event.target.closest?.("#job-status") && event.detail.xhr.getResponseHeader("HX-Redirect")) {
      leaving = true;
    }
  });

  document.addEventListener("htmx:beforeRequest", (event) => {
    if (leaving && event.target.closest?.("#job-status")) {
      event.preventDefault();
    }
  });
})();
