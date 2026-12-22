// The API tokens page's choice of a user (A-16; DESIGN.md §2.11): its drop-down becomes a WAI-ARIA combobox
// (`combobox.js`), which typing filters. The drop-down stays, hidden, as what the form sends, so only a user it lists
// can ever be chosen. Without JS, the drop-down itself shows (U-17).
(() => {
  "use strict";
  const select = document.getElementById("token-owner");
  if (!select) {
    return; // the page of someone who isn't an admin, or there are no users to choose
  }
  const form = select.form;
  const users = [...select.options].map((option) => option.value).filter(Boolean);
  // What a part of an address starts after.
  const SEPARATORS = [".", "-", "_", "+", "@"];

  function element(name, properties, attributes) {
    const made = Object.assign(document.createElement(name), properties);
    for (const [attribute, value] of Object.entries(attributes)) {
      made.setAttribute(attribute, value);
    }
    return made;
  }

  const list = element(
    "ul",
    { id: "token-owner-list", className: "option-list", hidden: true },
    { role: "listbox", "aria-label": "Users" },
  );
  const box = element(
    "input",
    { type: "text", autocomplete: "off", spellcheck: false, placeholder: "Type to find a user" },
    { role: "combobox", "aria-autocomplete": "list", "aria-expanded": "false", "aria-controls": list.id },
  );
  const status = element("span", { className: "visually-hidden" }, { role: "status" });
  // The box takes the drop-down's id, and so its label, and its link to an error message.
  for (const name of ["id", "aria-describedby"]) {
    if (select.hasAttribute(name)) {
      box.setAttribute(name, select.getAttribute(name));
      select.removeAttribute(name);
    }
  }
  select.hidden = true;
  select.after(box, list, status);

  const picker = window.browl.combobox({
    box,
    list,
    status,
    noun: "user",
    choose: (option) => choose(option.textContent),
  });
  const typed = () => box.value.trim().toLowerCase();

  // How well an address matches a text, the best first: whole, at the start of it or of a part of it, or anywhere.
  function rank(user, text) {
    const address = user.toLowerCase();
    const starts = address.startsWith(text) || SEPARATORS.some((separator) => address.includes(separator + text));
    return [address === text, starts, address.includes(text)].indexOf(true);
  }

  // List the users whose address matches a text, the best matches first, and those alike by address, as in `users`.
  function fill(text) {
    const matches = users.filter((user) => rank(user, text) >= 0).sort((a, b) => rank(a, text) - rank(b, text));
    const options = matches.map((user, index) =>
      element(
        "li",
        { id: `token-owner-${index}`, textContent: user },
        { role: "option", "aria-selected": "false" },
      ),
    );
    const none = { className: "option-none", textContent: "No matching users" };
    list.replaceChildren(
      ...(options.length ? options : [element("li", none, { role: "option", "aria-disabled": "true" })]),
    );
  }

  // Choose a user, or none (""); the list is then of them all, for the next time it's opened.
  function choose(user) {
    select.value = user;
    box.value = user;
    box.setCustomValidity("");
    picker.close();
    fill("");
  }

  // The user whose address is typed in full, if any: chosen without the list, on leaving the box or sending the form.
  const whole = () => users.find((user) => user.toLowerCase() === typed());

  box.addEventListener("input", () => {
    select.value = ""; // until one is chosen again, so a user no longer shown is never sent
    box.setCustomValidity("");
    fill(typed());
    picker.refreshed();
    if (typed()) {
      picker.activateFirst(); // so Enter chooses the best match
    }
  });
  box.addEventListener("click", picker.open);
  box.addEventListener("blur", () => {
    if (!select.value) {
      choose(whole() ?? ""); // any other text is no user's
    }
  });
  box.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !list.hidden && !event.isComposing) {
      event.preventDefault(); // with the list open, Enter is for choosing, not for sending the form
    }
  });

  form.addEventListener("submit", (event) => {
    if (!select.value && whole()) {
      choose(whole());
    }
    if (form.elements.choice.value === "user" && !select.value) {
      event.preventDefault();
      box.setCustomValidity("Choose a user from the list.");
      box.reportValidity();
    }
  });

  // What the server chose again after an error, or the browser restored on going back.
  window.addEventListener("pageshow", () => choose(select.value));
  choose(select.value);
})();
