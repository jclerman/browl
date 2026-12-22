// The API tokens page's choice of a user (A-16; DESIGN.md §2.11): its drop-down becomes a WAI-ARIA combobox, which
// typing filters. The drop-down stays, hidden, as what the form sends, so only a user it lists can ever be chosen.
// Without JS, the drop-down itself shows (U-17).
(() => {
  "use strict";
  const select = document.getElementById("token-owner");
  if (!select) {
    return; // the page of someone who isn't an admin, or there are no users to choose
  }
  const form = select.form;
  const users = [...select.options].map((option) => option.value).filter(Boolean);

  const box = document.createElement("input");
  Object.assign(box, { type: "text", autocomplete: "off", spellcheck: false, placeholder: "Type to find a user" });
  const list = document.createElement("ul");
  Object.assign(list, { id: "token-owner-list", className: "search-list", hidden: true });
  const status = document.createElement("span");
  status.className = "visually-hidden";
  const attributes = [
    [box, { role: "combobox", "aria-autocomplete": "list", "aria-expanded": "false", "aria-controls": list.id }],
    [list, { role: "listbox", "aria-label": "Users" }],
    [status, { role: "status" }],
  ];
  for (const [element, values] of attributes) {
    for (const [name, value] of Object.entries(values)) {
      element.setAttribute(name, value);
    }
  }
  // The box takes the drop-down's id, and so its label.
  box.id = select.id;
  select.removeAttribute("id");
  select.hidden = true;
  select.after(box, list, status);

  let active = null;

  function setActive(option) {
    active?.setAttribute("aria-selected", "false");
    active = option ?? null;
    if (active) {
      active.setAttribute("aria-selected", "true");
      box.setAttribute("aria-activedescendant", active.id);
      active.scrollIntoView({ block: "nearest" });
    } else {
      box.removeAttribute("aria-activedescendant");
    }
  }

  function close() {
    setActive(null);
    list.hidden = true;
    box.setAttribute("aria-expanded", "false");
  }

  // Open the list, of the users whose address contains some text.
  function open(text) {
    setActive(null);
    const matches = users.filter((user) => user.toLowerCase().includes(text));
    list.replaceChildren(
      ...matches.map((user, index) => {
        const option = document.createElement("li");
        Object.assign(option, { id: `token-owner-${index}`, textContent: user });
        option.setAttribute("role", "option");
        option.setAttribute("aria-selected", "false");
        return option;
      }),
    );
    if (!matches.length) {
      const none = document.createElement("li");
      Object.assign(none, { className: "search-none", textContent: "No matching users" });
      none.setAttribute("role", "option");
      none.setAttribute("aria-disabled", "true");
      list.append(none);
    }
    status.textContent = matches.length ? `${matches.length} ${matches.length === 1 ? "user" : "users"}` : "No matches";
    list.hidden = false;
    box.setAttribute("aria-expanded", "true");
  }

  // Choose a user, or none ("").
  function choose(user) {
    select.value = user;
    box.value = user;
    box.setCustomValidity("");
    close();
  }

  const typed = () => box.value.trim().toLowerCase();
  const enabled = (option) => (option?.getAttribute("aria-disabled") === "true" ? null : option);

  box.addEventListener("input", () => {
    select.value = ""; // until one is chosen again, so a user no longer shown is never sent
    box.setCustomValidity("");
    open(typed());
    if (typed()) {
      setActive(enabled(list.firstElementChild)); // so Enter chooses the first match
    }
  });

  box.addEventListener("click", () => {
    if (list.hidden) {
      open(select.value ? "" : typed());
    }
  });

  // An address typed in full is chosen; any other text isn't a user, so it's cleared.
  box.addEventListener("blur", () => {
    if (!select.value) {
      choose(users.find((user) => user.toLowerCase() === typed()) ?? "");
    }
    close();
  });

  function move(step) {
    if (list.hidden) {
      open(select.value ? "" : typed());
    }
    const options = [...list.children].filter(enabled);
    const index = options.indexOf(active);
    setActive(options[index === -1 ? (step > 0 ? 0 : options.length - 1) : index + step]);
  }

  box.addEventListener("keydown", (event) => {
    if (event.isComposing) {
      return;
    }
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      move(event.key === "ArrowDown" ? 1 : -1);
    } else if (event.key === "Enter" && !list.hidden) {
      event.preventDefault(); // chooses, rather than sending the form
      if (active) {
        choose(active.textContent);
      }
    } else if (event.key === "Escape" && !list.hidden) {
      event.preventDefault();
      close();
    }
  });

  // A press on the list mustn't take the focus from the box, which would close the list under it.
  list.addEventListener("mousedown", (event) => event.preventDefault());
  list.addEventListener("click", (event) => {
    const option = enabled(event.target.closest('[role="option"]'));
    if (option) {
      choose(option.textContent);
    }
  });

  const needed = () => form.elements.choice.value === "user";
  form.addEventListener("change", () => box.setCustomValidity("")); // a hidden box mustn't stop the form being sent
  form.addEventListener("submit", (event) => {
    if (needed() && !select.value) {
      event.preventDefault();
      box.setCustomValidity("Choose a user from the list.");
      box.reportValidity();
    }
  });

  // What the server chose again after an error, or the browser restored on going back.
  window.addEventListener("pageshow", () => choose(select.value));
  choose(select.value);
})();
