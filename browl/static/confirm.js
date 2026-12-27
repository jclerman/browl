// Forms that ask before they're sent (`form[data-confirm]`), such as the users page's Remove: declining the question
// cancels the submission. Without JS, the form is sent at once.
(() => {
  "use strict";
  // Ask a form's question, if it has one; if it's declined, cancel the event that would send the form.
  function ask(event, form) {
    const question = form?.dataset.confirm;
    if (question && !window.confirm(question)) {
      event.preventDefault();
    }
  }

  // htmx sends its forms (`hx-post`) from a listener of its own, before a submission gets here, but asks this first.
  document.addEventListener("htmx:confirm", (event) => ask(event, event.target.closest?.("form[data-confirm]")));
  document.addEventListener("submit", (event) =>
    ask(event, event.target.closest?.("form[data-confirm]:not([hx-post])")),
  );
})();
