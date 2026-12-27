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

  // htmx sends its forms (`hx-post`) from a listener of its own, before a submission gets here, but asks this first. It
  // prevents the submission itself, so one that isn't is sent by the browser, even of such a form, and is asked about.
  // In Safari, htmx may ask twice about one submission, if it has to wait for a poll that it replaces to be aborted.
  const accepted = new WeakSet(); // the submissions whose question was accepted
  document.addEventListener("htmx:confirm", (event) => {
    const submission = event.detail.triggeringEvent; // none, if a script sends the request
    if (accepted.has(submission)) {
      return;
    }
    ask(event, event.target.closest?.("form[data-confirm]"));
    if (submission && !event.defaultPrevented) {
      accepted.add(submission);
    }
  });
  document.addEventListener("submit", (event) => {
    if (!event.defaultPrevented) {
      ask(event, event.target.closest?.("form[data-confirm]"));
    }
  });
})();
