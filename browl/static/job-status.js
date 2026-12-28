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

  // A press on a control in the status, such as Cancel, clicks it only if it's still there on release. So a poll's
  // response that comes meanwhile isn't swapped in; the next poll's is. `:active` alone doesn't tell of every press: not
  // of Space's, nor, in WebKit, of one that arrives just as a response is swapped in, as the new button can stop matching
  // it while still held (#397). It's checked too, as a tap's click may come some time after its `pointerup`.
  const CONTROL = "button, summary";
  let pressed = null; // the control the pointer is being pressed on
  let spaced = null; // the element Space is being pressed on
  document.addEventListener("pointerdown", (event) => {
    pressed = event.button === 0 ? event.target.closest?.(CONTROL) : null;
  });
  // The release may go unseen, as with a context menu; then the pointer's next move, with no button down, tells of it.
  for (const end of ["pointerup", "pointercancel", "contextmenu"]) {
    document.addEventListener(end, () => {
      pressed = null;
    });
  }
  document.addEventListener("pointermove", (event) => {
    if (event.buttons === 0) {
      pressed = null;
    }
  });
  document.addEventListener("keydown", (event) => {
    spaced = event.key === " " ? event.target : null;
  });
  for (const end of ["keyup", "focusout"]) {
    document.addEventListener(end, () => {
      spaced = null;
    });
  }
  // Whether a control in an element is being pressed.
  function held(element) {
    return element.contains(pressed) || element.contains(spaced) || element.querySelector(`:is(${CONTROL}):active`);
  }

  // What's open or closed in the status, such as a help box or the imports, stays so as a poll or a Cancel replaces it.
  let shown = new Map(); // whether each was open, by its id
  document.addEventListener("htmx:beforeSwap", (event) => {
    const { target, requestConfig, shouldSwap } = event.detail;
    if (!shouldSwap || !target.matches(POLLED)) {
      return;
    }
    const polled = requestConfig.elt === target;
    if (polled && held(target)) {
      event.detail.shouldSwap = false;
      return;
    }
    shown = new Map(Array.from(target.querySelectorAll("details[id]"), (each) => [each.id, each.open]));
  });
  document.addEventListener("htmx:afterSwap", () => {
    for (const [id, open] of shown) {
      document.getElementById(id)?.toggleAttribute("open", open);
    }
    shown = new Map();
  });

  document.addEventListener("htmx:beforeRequest", (event) => {
    if (leaving && event.target.closest?.(POLLED)) {
      event.preventDefault();
    }
  });
})();
