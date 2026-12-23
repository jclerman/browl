// A divider that sets a width: the handle beside the hierarchy column (`entity-page.js`), and the one a tree page's
// bars start after (`tree-bars.js`). Dragged, or moved by the left and right arrow keys; a double click goes back to
// the default. The width is remembered across pages. Not deferred, as those scripts aren't.
(() => {
  "use strict";
  const STEP = 16; // px, for an arrow key

  // Give a divider, already marked up as a separator, its behavior, once. Returns a function that updates its value to
  // the width shown, for a change made without it.
  //   key: Where the width is remembered.
  //   width: Returns the width shown, in px; 0 if it isn't shown.
  //   bounds: Returns the least and the most width allowed, in px.
  //   apply: Sets a width, in px, or the default, if null; and whether it's being dragged, so that another follows.
  //   resizing: The elements whose sizes change the width, or its bounds, without the divider.
  function divider(handle, { key, width, bounds, apply, resizing }) {
    if (handle.dataset.ready) {
      return undefined;
    }
    handle.dataset.ready = "true";
    handle.tabIndex = 0;

    // Give the divider a width as its value, within bounds, which it returns. A focusable separator is a control, so
    // it always needs a value (P-55).
    function describe(value) {
      const [low, high] = bounds();
      const bounded = Math.round(Math.min(Math.max(value, low), high));
      handle.setAttribute("aria-valuenow", String(bounded));
      handle.setAttribute("aria-valuemin", String(Math.round(low)));
      handle.setAttribute("aria-valuemax", String(Math.round(high)));
      return bounded;
    }

    // Set the width, kept within bounds.
    function set(value, { save = false, dragging = false } = {}) {
      const bounded = describe(value);
      apply(bounded, dragging);
      if (save) {
        window.browl.remember(key, String(bounded));
      }
    }

    // A remembered width is applied as it is, as the stylesheet bounds it to the window, so a narrow window doesn't
    // cut it for a wider one later.
    const stored = window.browl.rememberedWidth(key);
    if (stored !== null) {
      apply(stored);
    }
    describe(stored ?? width());
    const update = () => {
      const shown = width();
      if (shown > 0) {
        describe(shown);
      }
    };
    const resized = new ResizeObserver(update);
    for (const element of resizing) {
      resized.observe(element);
    }

    handle.addEventListener("pointerdown", (event) => {
      if (event.button !== 0) {
        return;
      }
      event.preventDefault();
      handle.setPointerCapture(event.pointerId);
      const start = event.clientX - width();
      let moved = false;
      const move = (to) => {
        moved ||= to.clientX !== event.clientX; // a click alone sets nothing
        if (moved) {
          set(to.clientX - start, { dragging: true });
        }
      };
      handle.addEventListener("pointermove", move);
      // The drag ends when the capture does: on pointerup, or a pointercancel, e.g. a touch the browser takes over.
      handle.addEventListener(
        "lostpointercapture",
        () => {
          handle.removeEventListener("pointermove", move);
          if (moved) {
            set(width(), { save: true });
          }
        },
        { once: true },
      );
    });
    handle.addEventListener("keydown", (event) => {
      const step = { ArrowLeft: -STEP, ArrowRight: STEP }[event.key];
      if (step) {
        event.preventDefault();
        set(width() + step, { save: true });
      }
    });
    handle.addEventListener("dblclick", () => {
      apply(null);
      describe(width());
      window.browl.remember(key, null);
    });
    return update;
  }

  Object.assign(window.browl, { divider });
})();
