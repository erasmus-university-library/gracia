// The field that refers to a file (templates/deform/file_reference.pt, forms.FileReferenceWidget):
// the `schema:contentUrl` of a media object. It is the uri of a file of the record, `file:files/<name>`,
// or an address somewhere else (https://...), which is as good.
//   - the files of the form are offered as it types (a menu under it, as the one of a reference): those of the form as it is, also the
//     ones that are not saved yet;
//   - when the uri is the one of a file of the form, "Edit file" opens that file in a dialog, and View
//     opens it in a tab (as does an address that starts with http:// or https://);
//   - when there is no uri, "New file" makes a file, opens it in a dialog, and when the file has a name
//     (it is uploaded) the field refers to it. A file that has none when the dialog is closed is not kept.
// The dialog does not hold a copy of the file: the node of the file of the form is moved into it while it
// is edited, and moved back when the dialog is closed, so its fields stay in the form and are saved with
// it.
//   - The x of a node that has such a field does not only take the node away: when the field refers to a
//     file of the record it says "Removing this item does not remove the linked file." and asks
//     "Remove linked file also?" (Yes marks the file deleted, as its own x does, No leaves it; Cancel keeps the node).
(function () {
  const WIDGET = ".file-reference";
  const FILES = "nodes-hasFile"; // the id of the sequence of the files (every record has them)
  let pending = null; // the field that waits for the name of the file that was made for it

  // the name of a file in its uri: percent-encoded, as the server does (everything but A-Za-z0-9-_.~)
  function encodeName(name) {
    return encodeURIComponent(name).replace(/[!'()*]/g, (c) => "%" + c.charCodeAt(0).toString(16).toUpperCase());
  }

  // the files of the form: the node, the name, and the uri of each (what is not named is not yet a file)
  // (`deleted` are the files that are marked deleted too, with a `deleted` of true)
  function files(widget, deleted = false) {
    const form = widget.closest("form");
    const prefix = widget.dataset.prefix;
    const found = [];
    for (const zone of form.querySelectorAll(".file-upload")) {
      const name = zone.querySelector(".file-upload-value").value;
      const item = zone.closest(".blank-node");
      const gone = item.classList.contains("file-deleted");
      if (name && (deleted || !gone)) found.push({ name, uri: prefix + encodeName(name), item, deleted: gone });
    }
    return found;
  }

  function input(widget) {
    return widget.querySelector("input[type=text]");
  }

  // The menu under the field (a Bootstrap dropdown, as the one of a reference): the files whose name or
  // uri has what is typed in it (all of them when it is empty, or is the uri of a file already). It is
  // opened by the focus and by typing, and shut by Escape, a choice and leaving the field; the arrow keys
  // and Enter choose. The row is chosen on mousedown, the field has not lost the focus yet.
  function fill(widget, known, value) {
    const list = widget.querySelector(".file-reference-list");
    const typed = value.toLowerCase();
    const exact = known.some((file) => file.uri === value);
    const shown = known.filter(
      (file) => !typed || exact || file.name.toLowerCase().includes(typed) || file.uri.toLowerCase().includes(typed),
    );
    list.replaceChildren();
    shown.forEach((file, i) => {
      const option = document.createElement("li");
      option.id = list.id + "-" + i;
      option.setAttribute("role", "option");
      option.className = "dropdown-item d-flex align-items-baseline gap-2";
      option.dataset.uri = file.uri;
      option.append(file.name);
      if (file.uri === value) {
        option.setAttribute("aria-selected", "true");
        const chosen = document.createElement("span");
        chosen.className = "badge rounded-pill text-bg-secondary fw-normal";
        chosen.textContent = "selected";
        option.append(chosen);
      }
      option.addEventListener("mousedown", (event) => {
        event.preventDefault();
        choose(widget, file.uri);
      });
      list.append(option);
    });
    if (!shown.length) {
      const none = document.createElement("li");
      none.className = "dropdown-item disabled";
      none.textContent = known.length ? "No file of that name" : "No files yet";
      list.append(none);
    }
  }

  function toggleMenu(widget, opened) {
    widget.querySelector(".file-reference-list").classList.toggle("show", opened);
    input(widget).setAttribute("aria-expanded", opened ? "true" : "false");
  }

  function choose(widget, uri) {
    const field = input(widget);
    field.value = uri;
    toggleMenu(widget, false);
    refresh(widget);
    field.dispatchEvent(new Event("input", { bubbles: true }));
    field.dispatchEvent(new Event("change", { bubbles: true }));
  }

  function move(widget, step) {
    const options = Array.from(widget.querySelectorAll(".file-reference-list [role=option]"));
    if (!options.length) return;
    const at = options.findIndex((option) => option.classList.contains("active"));
    options.forEach((option) => option.classList.remove("active"));
    const next = options[(at + step + options.length) % options.length];
    next.classList.add("active");
    next.scrollIntoView({ block: "nearest" });
  }

  // what the field offers and shows: the files, Edit for the file that it refers to, New for none
  function refresh(widget) {
    const value = input(widget).value.trim();
    const known = files(widget);
    fill(widget, known, value);
    // a field may still refer to a file that is deleted, or that is not there at all (its uri is one of a
    // file of the record, and no file of the form has it): it says so, under the field
    const all = files(widget, true);
    const gone = all.some((file) => file.deleted && file.uri === value);
    const missing = value.startsWith(widget.dataset.prefix) && !all.some((file) => file.uri === value);
    widget.querySelector(".file-reference-deleted").hidden = !(gone || missing);
    widget.querySelector(".file-reference-deleted-text").textContent = missing
      ? "There is no such file in the record."
      : "This file is marked deleted.";
    tag(widget, gone || missing); // (a file that is not there is as deleted as one that is marked)
    widget.querySelector(".file-reference-edit").hidden = !known.some((file) => file.uri === value);
    // View opens what the field refers to in a tab of its own: the file of the record (where its node
    // says it is, as the View of the file does) or an address (http or https)
    const view = widget.querySelector(".file-reference-view");
    const file = known.find((each) => each.uri === value);
    const zoneView = file && file.item.querySelector(".file-upload-view");
    let href = zoneView ? zoneView.getAttribute("href") : null;
    if (!file && /^https?:\/\/\S+$/i.test(value)) href = value;
    if (href) view.setAttribute("href", href);
    else view.removeAttribute("href");
    view.hidden = !href;
    widget.querySelector(".file-reference-new").hidden = value !== "";
  }

  // The bar of the node that has the field says "deleted" when the field refers to a file that is, as the
  // bar of a file that is marked deleted does (blank_node.pt). The field of a node of a file itself (where
  // the file is redirected to) does not: the bar of that node says it of the file.
  function tag(widget, gone) {
    const item = widget.closest(".blank-node");
    if (!item || item.querySelector(":scope > .file-delete")) return;
    const bar = item.querySelector(":scope > details > summary");
    let badge = bar.querySelector(".file-link-deleted-badge");
    if (gone && !badge) {
      badge = document.createElement("span");
      badge.className = "badge text-bg-warning me-3 file-link-deleted-badge";
      badge.textContent = "deleted";
      bar.insertBefore(badge, bar.querySelector(".badge.text-bg-danger"));
    }
    if (!gone && badge) badge.remove();
  }

  function refreshAll() {
    document.querySelectorAll(WIDGET).forEach(refresh);
  }

  // ---- the dialog: where a file of the form is edited
  // -------------------------------------------------------------------------------

  function dialog(form) {
    let element = form.querySelector(".file-editor");
    if (!element) {
      element = document.createElement("div");
      element.className = "modal fade file-editor";
      element.tabIndex = -1;
      element.setAttribute("aria-labelledby", "file-editor-title");
      element.innerHTML =
        '<div class="modal-dialog modal-lg modal-dialog-scrollable"><div class="modal-content">' +
        '<div class="modal-header"><h2 class="modal-title fs-5" id="file-editor-title">File</h2>' +
        '<button type="button" class="btn-close" data-bs-dismiss="modal" aria-label="Close"></button></div>' +
        '<div class="modal-body"></div>' +
        '<div class="modal-footer">' +
        '<button type="button" class="btn btn-outline-danger me-auto file-editor-delete">' +
        '<i class="bi bi-trash me-1" aria-hidden="true"></i>Delete file</button>' +
        '<button type="button" class="btn btn-primary" data-bs-dismiss="modal">Done</button></div>' +
        "</div></div>";
      form.append(element); // in the form: what is edited in it is still what the form sends
      element.addEventListener("hidden.bs.modal", () => giveBack(element));
    }
    return element;
  }

  function open(form, item) {
    const element = dialog(form);
    element.origin = { item, parent: item.parentNode, next: item.nextSibling };
    const holder = document.createElement("div");
    holder.className = "accordion";
    element.querySelector(".modal-body").replaceChildren(holder);
    holder.append(item);
    item.querySelector("details").open = true;
    bootstrap.Modal.getOrCreateInstance(element).show();
  }

  // the node of the file goes back where it was (or into the sequence, if that was made again)
  function giveBack(element) {
    const origin = element.origin;
    if (!origin) return;
    element.origin = null;
    const accordion = document.querySelector("#" + FILES + " > .accordion");
    const parent = origin.parent.isConnected ? origin.parent : accordion;
    const next = origin.next && origin.next.parentNode === parent ? origin.next : null;
    if (parent) parent.insertBefore(origin.item, next);
    const item = origin.item;
    item.querySelector("details").open = false;
    const hash = item.querySelector('[name="fileHash"]');
    if (pending && pending.item === item) {
      // a file that was made for a field and has no file: it is not kept
      const unused = !(hash && hash.value);
      pending = null;
      if (unused) {
        const remove = (item.querySelector(".file-remove") || item.querySelector(".bar-remove"));
        if (remove) remove.click();
      }
    }
    refreshAll();
  }

  // the file is taken away from the record: it goes back to its place in the files, where its x is
  // (the form that the server is asked about has it there, and not in the dialog), and is taken
  // away
  function discard(element) {
    const origin = element.origin;
    if (!origin) return;
    const item = origin.item;
    giveBack(element);
    bootstrap.Modal.getOrCreateInstance(element).hide();
    if (pending && pending.item === item) pending = null;
    const away = (item.querySelector(".file-remove") || item.querySelector(".bar-remove"));
    if (away) away.click();
  }

  // ---- the buttons
  // -------------------------------------------------------------------------------

  function edit(widget) {
    const value = input(widget).value.trim();
    const file = files(widget).find((each) => each.uri === value);
    if (file) open(widget.closest("form"), file.item);
  }

  // a file is made (the Add button of the files, which asks the server for one more node), shown in the
  // dialog, and the field refers to it when it has a name
  function make(widget) {
    const root = document.getElementById(FILES);
    const add = root && root.querySelector(`:scope > button[hx-vals*='"action": "add"']`);
    if (!add || add.disabled) return;
    const form = widget.closest("form");
    const nodes = "#" + FILES + " > .accordion > .blank-node";
    const before = document.querySelectorAll(nodes).length;
    const settled = () => {
      const all = document.querySelectorAll(nodes);
      if (all.length <= before) return; // another answer, not the one that has the new node
      document.removeEventListener("htmx:afterSettle", settled);
      pending = { input: input(widget), item: all[all.length - 1] };
      open(form, pending.item);
    };
    document.addEventListener("htmx:afterSettle", settled);
    add.click();
  }

  document.addEventListener("click", (event) => {
    const gone = event.target.closest && event.target.closest(".file-editor-delete");
    if (gone) {
      discard(gone.closest(".file-editor"));
      return;
    }
    const button = event.target.closest && event.target.closest(".file-reference-edit, .file-reference-new");
    if (!button) return;
    const widget = button.closest(WIDGET);
    if (button.classList.contains("file-reference-edit")) edit(widget);
    else make(widget);
  });

  // The x of a node that has a field that refers to a file of the record (a media object) takes the node
  // away and not the file, which is a node of the files of its own: the field says so, and asks whether
  // the file goes too. Yes marks the file deleted (what its own x does, file_node.js), No leaves it, Cancel
  // keeps the node. (The Delete key of the bar clicks the x, so it is the same.) A node whose field has
  // no file of the record (empty, or an address elsewhere) goes as any other. The click is stopped on its
  // way down, before the button that asks the server gets it, and is made again when it is answered.
  const confirmed = new WeakSet();
  document.addEventListener(
    "click",
    (event) => {
      const remove = event.target.closest && event.target.closest(".bar-remove");
      if (!remove) return;
      if (confirmed.has(remove)) {
        confirmed.delete(remove);
        return;
      }
      const item = remove.closest(".blank-node");
      if (item.querySelector(":scope > .file-delete")) return; // a file marks itself deleted (file_node.js)
      const widget = item.querySelector(WIDGET);
      if (!widget || widget.closest(".blank-node") !== item) return; // (not the field of a node below it)
      const value = input(widget).value.trim();
      const file = files(widget).find((each) => each.uri === value);
      if (!file) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      ask(widget, remove, file);
      item.querySelector("details").open = true; // the field is in the node, which may be shut
    },
    true,
  );

  // The question is a Bootstrap dialog (one for the form, made when it is first needed, in the form as the
  // dialog of a file is). The button that was pressed is the answer; the dialog closed in any other way
  // (Cancel, the x, Escape) keeps the node.
  function ask(widget, remove, file) {
    const form = widget.closest("form");
    let element = form.querySelector(".file-remove-confirm");
    if (!element) {
      element = document.createElement("div");
      element.className = "modal fade file-remove-confirm";
      element.tabIndex = -1;
      element.setAttribute("aria-labelledby", "file-remove-confirm-title");
      element.innerHTML =
        '<div class="modal-dialog modal-dialog-centered"><div class="modal-content">' +
        '<div class="modal-header"><h2 class="modal-title fs-5" id="file-remove-confirm-title">' +
        '<i class="bi bi-exclamation-triangle text-warning me-2" aria-hidden="true"></i>Remove item</h2>' +
        '<button type="button" class="btn-close" data-bs-dismiss="modal" aria-label="Cancel"></button></div>' +
        '<div class="modal-body"><p class="mb-2">Removing this item does not remove the linked file.</p>' +
        '<p class="mb-0 fw-semibold">Remove linked file also? <span class="file-remove-confirm-name fw-normal text-body-secondary"></span></p></div>' +
        '<div class="modal-footer">' +
        '<button type="button" class="btn btn-outline-secondary me-auto" data-bs-dismiss="modal">Cancel</button>' +
        '<button type="button" class="btn btn-secondary" data-answer="no">No</button>' +
        '<button type="button" class="btn btn-danger" data-answer="yes">Yes</button></div>' +
        "</div></div>";
      form.append(element);
      element.addEventListener("click", (event) => {
        const button = event.target.closest && event.target.closest("[data-answer]");
        if (!button || !element.pending) return;
        const { remove, file } = element.pending;
        element.pending = null;
        if (button.dataset.answer === "yes") {
          const mark = file.item.querySelector(":scope > .file-delete");
          if (mark) mark.click();
        }
        bootstrap.Modal.getOrCreateInstance(element).hide();
        confirmed.add(remove);
        remove.click();
      });
      element.addEventListener("hidden.bs.modal", () => {
        element.pending = null;
      });
    }
    element.pending = { remove, file };
    element.querySelector(".file-remove-confirm-name").textContent = "(" + file.name + ")";
    bootstrap.Modal.getOrCreateInstance(element).show();
  }

  // the field follows what is typed in it, and the files that there are (a name that is given to a file)
  document.addEventListener("input", (event) => {
    const target = event.target;
    if (!target.matches) return;
    if (target.matches(WIDGET + " input")) {
      const widget = target.closest(WIDGET);
      refresh(widget);
      if (event.isTrusted) toggleMenu(widget, true); // typed, not a choice
    }
    if (target.matches(".file-upload-value")) refreshAll();
  });
  document.addEventListener("focusin", (event) => {
    const widget = event.target.closest && event.target.closest(WIDGET);
    if (widget) {
      refresh(widget);
      if (event.target === input(widget)) toggleMenu(widget, true);
    }
  });
  document.addEventListener("focusout", (event) => {
    const widget = event.target.closest && event.target.closest(WIDGET);
    if (widget && event.target === input(widget)) toggleMenu(widget, false);
  });
  document.addEventListener("keydown", (event) => {
    const widget = event.target.closest && event.target.closest(WIDGET);
    if (!widget || event.target !== input(widget)) return;
    const menu = widget.querySelector(".file-reference-list");
    if (event.key === "Escape" && menu.classList.contains("show")) {
      event.preventDefault();
      event.stopPropagation(); // (not the dialog)
      toggleMenu(widget, false);
    } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      toggleMenu(widget, true);
      move(widget, event.key === "ArrowDown" ? 1 : -1);
    } else if (event.key === "Enter") {
      const active = menu.classList.contains("show") && menu.querySelector("[role=option].active");
      if (!active) return;
      event.preventDefault();
      choose(widget, active.dataset.uri);
    }
  });
  // a file was marked deleted, or taken back (file_node.js): the fields that refer to it follow
  document.addEventListener("change", (event) => {
    if (event.target.matches && event.target.matches('input[name="deletedAt"]')) refreshAll();
  });
  // a uri that was typed
  document.addEventListener("change", (event) => {
    if (event.target.matches && event.target.matches(WIDGET + " input")) {
      refresh(event.target.closest(WIDGET));
    }
  });

  // the file that was made for a field has a name: the field refers to it. The field is the one that
  // the button was in, unless the page was made again since (an answer of the server puts new nodes
  // in the place of the old ones): then it is an empty one that is there, if there is.
  document.addEventListener("gracia:file-named", (event) => {
    if (!pending || !pending.item.contains(event.target)) return;
    let field = pending.input;
    if (!field.isConnected) {
      const empty = Array.from(document.querySelectorAll(WIDGET + " input[type=text]"));
      field = empty.find((each) => each.value.trim() === "");
    }
    if (!field) return;
    const widget = field.closest(WIDGET);
    field.value = widget.dataset.prefix + encodeName(event.detail.name);
    field.dispatchEvent(new Event("input", { bubbles: true }));
    pending.input = field;
    refresh(widget);
  });

  document.addEventListener("htmx:afterSettle", refreshAll);
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", refreshAll);
  } else {
    refreshAll();
  }
})();
