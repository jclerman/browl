// The upload form (DESIGN.md §2.13). The in-page upload (P-31): sends the form from the page, showing how much of the
// file has been sent, and a notice to stay on the page. A successful upload's response is the redirect to the upload
// page, which then loads, as after the plain form. A refused upload's page takes the place of this one's content,
// polling while a job runs, as the plain form's would. Without JS, the form posts as usual (U-17).
//
// Meanwhile, the status shows the upload's job, with its Cancel button (P-36). It polls with `?uploading`, by which the
// job's end doesn't update the page, losing why the upload was refused. Once the job is canceled, here or elsewhere,
// the rest of the file isn't sent.
//
// While an upload can't start, as a load runs or this one is being sent, only the Upload button is blocked: dimmed,
// but not `disabled`, so that a click can say why, in the browser's own bubble, as for a field that's missing (P-86).
// The next upload can be prepared meanwhile, so when what uploads wait for changes, and once they can start, the page is
// updated in place, not loaded anew, which would lose the file chosen.
(() => {
  "use strict";
  const FORM = "form.upload";
  const UNITS = ["bytes", "kB", "MB", "GB", "TB"];
  const START_MS = 500; // time for the server to start the upload's job, before the status is first asked for it
  let sending = null; // the upload whose form is being sent (`send`)
  let updating = false; // the page is being updated
  let refusedInLoad = false; // a load was running when the server last answered a Cancel

  const uploadButton = () => document.getElementById("upload-button");
  const loadRuns = () => document.getElementById("job-status").dataset.waitsFor === "load";
  const blocked = () => uploadButton().getAttribute("aria-disabled") === "true";

  // Block the Upload button while the page has a notice of why uploads wait, with the notice's reason, or unblock it.
  // The server disables the whole form, for browsers without JS, where a click couldn't say why.
  function settle() {
    const form = document.querySelector(FORM);
    if (!form) {
      return;
    }
    const controls = form.querySelector(".upload-controls");
    controls.disabled = false;
    controls.removeAttribute("aria-describedby");
    const button = uploadButton();
    button.disabled = false;
    const reason = document.getElementById("upload-wait")?.textContent.trim() ?? "";
    button.setCustomValidity(reason);
    if (reason) {
      button.setAttribute("aria-disabled", "true");
      button.setAttribute("aria-describedby", "upload-wait"); // for screen readers, without a click
    } else {
      if (blocked() && document.activeElement === button) {
        // Close the bubble with the old reason, if it's open. Firefox leaves it in place as the page moves, as when a
        // new name wraps the navigation bar, and a click on it is lost.
        button.blur();
        button.focus({ preventScroll: true });
      }
      button.removeAttribute("aria-disabled");
      button.removeAttribute("aria-describedby");
    }
    offerCancel();
  }

  // Show the Cancel button beside Upload only while the status has a form to cancel the job, which it sends, and with
  // that form's label. Run whenever the status has been replaced.
  function offerCancel() {
    const button = document.getElementById("cancel-button");
    const offer = document.querySelector("#cancel-job button");
    if (offer) {
      if (button.textContent !== offer.textContent) {
        button.textContent = offer.textContent; // Safari loses a click if the text is replaced as it's pressed
      }
    } else if (document.activeElement === button) {
      uploadButton().focus({ preventScroll: true }); // rather than lose the keyboard's place
    }
    button.hidden = !offer;
  }

  // Bring the page up to date, from a fresh copy: all that depends on the load, but not the form. If the copy can't be
  // fetched, the next poll tries again.
  async function update() {
    updating = true;
    try {
      const url = document.querySelector(FORM).action;
      const response = await fetch(url, { cache: "no-store" });
      const fresh = new DOMParser().parseFromString(await response.text(), "text/html");
      if (sending) {
        return; // its response brings a page of its own
      }
      if (response.status >= 500) {
        return; // the next poll tries again
      }
      if (!fresh.querySelector(FORM)) {
        location.replace(url); // e.g. signed out meanwhile
        return;
      }
      // From one notice to another, only the texts change, so that its help box stays open.
      const noticed = [document, fresh].every((page) => page.querySelector(".load-notice"));
      const heading = noticed ? [".notice", "#upload-wait"] : [".heading-line"];
      for (const part of [...heading, "#job-status"]) {
        const element = fresh.querySelector(part);
        document.querySelector(part).replaceWith(element);
        window.htmx?.process(element);
      }
      if (!fresh.querySelector(".load-notice")) {
        document.querySelector("#upload-error:not([data-ended])")?.remove(); // it can be tried again now
      }
      // Why nothing was canceled stays until the load that was running has ended, or if none was, until one starts.
      if (loadRuns() !== refusedInLoad) {
        document.getElementById("cancel-refused").hidden = true;
      }
      document.title = fresh.title;
      document.querySelector(".site-name")?.remove();
      const name = fresh.querySelector(".site-name");
      if (name) {
        document.querySelector(".site-main").prepend(name);
      }
      const load = fresh.getElementById("site-search").dataset.load;
      if (load !== undefined) {
        document.getElementById("site-search").dataset.load = load;
      }
      settle();
    } catch {
      // the connection was lost
    } finally {
      updating = false;
    }
  }

  document.addEventListener("browl:load-ended", (event) => {
    if (!document.querySelector(FORM)) {
      return;
    }
    event.preventDefault();
    if (!sending) {
      update(); // no other runs, as polls wait for it
    }
  });

  // Have the status show the job of the upload being sent: an idle one doesn't poll. The server's then go on doing so.
  function follow(status) {
    const { status: url, pollS } = document.querySelector(FORM).dataset;
    status.setAttribute("hx-get", url);
    status.setAttribute("hx-trigger", `load delay:${START_MS}ms, every ${pollS}s`);
    status.setAttribute("hx-swap", "outerHTML settle:0ms"); // as `admin/_job_status.html` has it
    window.htmx?.process(status);
  }

  // A poll replaces only the status, so update the page if the status says that uploads wait for something else than the
  // notice does, e.g. for the previous ontology's removal, once the load is ready; or if the status is still that of an
  // upload being sent, and none is.
  document.addEventListener("htmx:afterSwap", () => {
    const status = document.querySelector("#job-status");
    if (!status || !document.querySelector(FORM)) {
      return;
    }
    offerCancel();
    if (updating) {
      return;
    }
    const { uploading, waitsFor } = status.dataset;
    if (sending) {
      if (uploading === undefined) {
        follow(status); // it answers a request from before the upload
      } else {
        sending.check(status);
      }
    } else if (uploading !== undefined || waitsFor !== (document.querySelector(".notice")?.dataset.waitsFor ?? "")) {
      update();
    }
  });

  // Whether an htmx event is of the status's form to cancel a load, rather than a rebuild or the usage table's build.
  function cancelsLoad(event) {
    const form = event.detail.requestConfig.elt;
    return form.id === "cancel-job" && form.elements.kind.value === "load";
  }

  // While a Cancel is on its way, the upload's end waits for its answer: if it's accepted, that's what the page shows.
  document.addEventListener("htmx:beforeSend", (event) => {
    if (sending && cancelsLoad(event)) {
      sending.cancelling = true;
    }
  });
  document.addEventListener("htmx:afterRequest", (event) => {
    if (event.detail.successful && event.detail.requestConfig.elt.matches("form.cancel")) {
      refusedInLoad = loadRuns();
    }
    if (sending?.cancelling && cancelsLoad(event)) {
      sending.cancelled(event.detail.successful && document.getElementById("cancel-refused").hidden);
    }
  });

  // A size in decimal units, as the status shows them (Jinja's `filesizeformat`), e.g. "1.6 GB".
  function formatSize(bytes) {
    let unit = 0;
    while (bytes >= 1000 && unit < UNITS.length - 1) {
      bytes /= 1000;
      unit += 1;
    }
    return unit === 0 ? `${bytes} bytes` : `${bytes.toFixed(1)} ${UNITS[unit]}`;
  }

  function send(form) {
    const panel = form.querySelector(".upload-progress");
    const bar = panel.querySelector("progress");
    const text = panel.querySelector("p");
    const file = form.querySelector('input[type="file"]').files[0];
    const size = file?.size;

    function show(sent) {
      const percent = size ? Math.min(100, Math.round((100 * sent) / size)) : null;
      if (percent === null) {
        bar.removeAttribute("value");
      } else {
        bar.value = percent;
      }
      const of = size ? ` of ${formatSize(size)} (${percent}%)` : "";
      text.textContent = `Sending the file: ${formatSize(sent)}${of}`;
      panel.hidden = false;
    }

    // The notice beside the heading to stay on the page, from its <template>, until the response's page has its own.
    const heading = document.querySelector(".heading-line");
    function notice(shown) {
      heading.querySelector(".load-notice")?.remove();
      if (shown) {
        heading.append(heading.querySelector("template").content.cloneNode(true));
      }
      settle();
    }

    // Show why the upload failed where the server's refusal would be, and let it be tried again.
    function fail(message) {
      sending = null;
      panel.hidden = true;
      notice(false);
      let error = document.getElementById("upload-error");
      if (!error) {
        error = document.createElement("p");
        error.id = "upload-error";
        error.className = "failure";
        error.setAttribute("role", "alert");
        form.before(error);
      }
      error.dataset.ended = ""; // it stays once uploads can start, unlike a refusal as another load runs
      error.textContent = message;
      update();
    }

    const data = new FormData(form); // in the form's order: the file last, as the server needs
    const request = new XMLHttpRequest();
    request.open("POST", form.action);
    // The body's size is a little more than the file's, so this counts the file's share of what's been sent.
    request.upload.addEventListener("progress", (progress) => {
      show(progress.lengthComputable && size ? Math.max(0, size - (progress.total - progress.loaded)) : 0);
    });
    request.upload.addEventListener("load", () => {
      bar.value = 100;
      text.textContent = `Sent ${formatSize(size ?? 0)}; waiting for the server…`;
    });
    function answered() {
      if (request.status < 400) {
        // The redirect was followed; load its page, as the plain form would.
        window.location.assign(request.responseURL || form.action);
        return;
      }
      sending = null;
      const main = new DOMParser().parseFromString(request.responseText, "text/html").querySelector("main");
      if (main?.querySelector("#upload-error")) {
        document.querySelector("main").replaceWith(main);
        window.htmx?.process(main);
        settle();
      } else {
        fail(`The upload failed: HTTP ${request.status}.`);
      }
    }
    const lost = () => fail("The upload failed: the connection to the server was lost.");

    const upload = {
      cancelling: false, // a Cancel is on its way
      ended: null, // what to do about the upload's end, once the Cancel is answered
      generation: null, // that of the load the status last showed running

      end(how) {
        if (upload.cancelling) {
          upload.ended = how;
        } else {
          how();
        }
      },

      // The Cancel was answered. If it's accepted, the job already has its reason, so the server can't take the abort for
      // a lost connection.
      cancelled(accepted) {
        upload.cancelling = false;
        if (!accepted) {
          upload.ended?.();
          return;
        }
        request.abort();
        sending = null;
        panel.hidden = true;
        document.getElementById("upload-error")?.remove(); // an earlier upload's
        update();
      },

      // If the upload's job has ended, e.g. canceled from another tab, say why now: the browser may read the response
      // only once it has sent the whole file. A load that wasn't seen running may be an earlier one.
      check(status) {
        const { generation, refused, waitsFor } = status.dataset;
        if (upload.cancelling) {
          return; // the status is the Cancel's answer
        }
        if (waitsFor === "load") {
          upload.generation = generation;
        } else if (refused !== undefined && generation === upload.generation) {
          request.abort();
          fail(`The upload was refused: ${refused}`);
        }
      },
    };
    request.addEventListener("load", () => upload.end(answered));
    request.addEventListener("error", () => upload.end(lost));
    sending = upload;
    document.getElementById("cancel-refused").hidden = true; // of an earlier load
    notice(true);
    show(0);
    request.send(data);
    follow(document.getElementById("job-status"));
  }

  // The status's polls wait until the page is updated: htmx tries again at the next poll. A poll sent meanwhile would
  // find the load ended too, and once its element is replaced, htmx would follow its redirect, which loads the page
  // anew.
  document.addEventListener("htmx:beforeRequest", (event) => {
    if (updating && event.target.id === "job-status") {
      event.preventDefault();
    }
  });

  // A file dropped on the form goes in its file box, rather than the browser opening it, which would leave the page:
  // the box takes clicks, and so drops, on its button only (`browl.css`). Not while the form is being sent.
  document.addEventListener("dragover", (event) => {
    if (event.target.closest?.(FORM)) {
      event.preventDefault();
    }
  });
  document.addEventListener("drop", (event) => {
    const form = event.target.closest?.(FORM);
    if (!form) {
      return;
    }
    event.preventDefault();
    const input = form.querySelector('input[type="file"]');
    const file = event.dataTransfer?.files[0];
    if (file && !sending) {
      const files = new DataTransfer(); // the first file only, as the box takes one
      files.items.add(file);
      input.files = files.files;
      input.dispatchEvent(new Event("change", { bubbles: true }));
    }
  });

  // On the document, so it serves a form that a refused upload's page put in place.
  document.addEventListener("submit", (event) => {
    const form = event.target.closest?.(FORM);
    if (!form) {
      return;
    }
    event.preventDefault();
    if (!blocked()) {
      send(form);
    }
  });

  // A click on the blocked button, or Enter in the form, which clicks it, says why instead: the button's reason alone,
  // rather than that of a field before it that's missing.
  document.addEventListener("click", (event) => {
    const button = event.target.closest?.("#upload-button");
    if (button && blocked()) {
      event.preventDefault();
      button.reportValidity();
    }
  });

  settle();
})();
