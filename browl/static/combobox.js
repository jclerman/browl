// What browl's WAI-ARIA comboboxes share (DESIGN.md §2.9, Search): the search box (`search.js`), and the choice of
// a token's user (`user-picker.js`). Each fills its own list of options; this opens and closes it, and moves its active
// option. Not deferred, as `search.js` isn't.
(() => {
  "use strict";
  // The options that can be active: not "No matches".
  const ENABLED = '[role="option"]:not([aria-disabled="true"])';

  // Give a text box and its list, already marked up as a combobox, its behavior.
  //   status: The status region that announces how many options there are.
  //   noun: What they are, in the singular.
  //   counted: Whether an option is one of those announced.
  //   none: What to announce if there are none.
  //   pointed: Whether moving the pointer over an option makes it active.
  //   choose: Called with the active option, on Enter, and with one clicked, unless it's a link, and the click.
  function combobox({ box, list, status, noun, counted = () => true, none = () => "No matches", pointed = () => true, choose }) {
    // Whether Escape closed the list since the box's text last changed: options that come later mustn't reopen it.
    let dismissed = false;

    const options = () => [...list.querySelectorAll(ENABLED)];
    const active = () => options().find((option) => option.id === box.getAttribute("aria-activedescendant"));

    function setActive(option) {
      for (const each of options()) {
        each.setAttribute("aria-selected", each === option ? "true" : "false");
      }
      if (option) {
        box.setAttribute("aria-activedescendant", option.id);
        option.scrollIntoView({ block: "nearest" });
      } else {
        box.removeAttribute("aria-activedescendant");
      }
    }

    function summary() {
      if (!list.children.length) {
        return "";
      }
      const count = options().filter(counted).length;
      return count ? `${count} ${noun}${count === 1 ? "" : "s"}` : none();
    }

    // Open the list, if it has options.
    function open() {
      if (!list.children.length) {
        return;
      }
      list.hidden = false;
      box.setAttribute("aria-expanded", "true");
      if (status.textContent !== summary()) {
        status.textContent = summary(); // the options changed while the list was closed
      }
    }

    function close() {
      setActive(null);
      list.hidden = true;
      box.setAttribute("aria-expanded", "false");
    }

    // The list's options were replaced, as the text changed: show them, with none active, and announce how many.
    function refreshed() {
      close();
      if (document.activeElement === box && !dismissed) {
        open();
      }
      status.textContent = summary();
    }

    function move(step) {
      open();
      const all = options();
      const index = all.indexOf(active());
      // From none, down goes to the first and up to the last; past either end, back to none, in the box.
      setActive(all[index === -1 ? (step > 0 ? 0 : all.length - 1) : index + step]);
    }

    box.addEventListener("keydown", (event) => {
      if (event.isComposing) {
        return;
      }
      switch (event.key) {
        case "ArrowDown":
          event.preventDefault();
          if (event.altKey) {
            open();
          } else {
            move(1);
          }
          break;
        case "ArrowUp":
          event.preventDefault();
          move(-1);
          break;
        case "Enter":
          if (!list.hidden && active()) {
            event.preventDefault();
            choose(active());
          }
          break; // else as in any text box
        case "Escape":
          if (!list.hidden) {
            event.preventDefault();
            close();
            dismissed = true;
          }
          break;
        default:
      }
    });
    box.addEventListener("input", () => {
      dismissed = false;
    });
    box.addEventListener("blur", close);

    // A press on the list mustn't take the focus from the box, which would close the list under it.
    list.addEventListener("mousedown", (event) => event.preventDefault());

    list.addEventListener("click", (event) => {
      const option = event.target.closest(ENABLED);
      if (option && !option.href) {
        choose(option, event);
      }
    });

    // Moving the pointer over an option marks it, as the keys would. Not on `mouseover`, which browsers also send for an
    // option that appears under a pointer at rest: Enter would then choose it, whatever was typed.
    list.addEventListener("mousemove", (event) => {
      const option = event.target.closest(ENABLED);
      if (option && option !== active() && pointed(option)) {
        setActive(option);
      }
    });

    // Make the option with an id active; none, if there's no such option.
    const activate = (id) => setActive(options().find((option) => option.id === id));

    return { open, refreshed, close, activate, activateFirst: () => setActive(options()[0]) };
  }

  Object.assign(window.browl, { combobox });
})();
