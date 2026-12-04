// The node of a file (templates/deform/blank_node.pt, forms.FileBlankNodeWidget): its x does not take
// the node away, it marks the file deleted: the hidden field `deletedAt` of the node is set to
// "now" (the server makes it the time when the record is saved; a file that has one is deleted), the node is greyed out and its fields are inert (so no control of it can be used), and
// the overlay has the Undelete button, which empties the field, and where the file
// refers to (`fileRedirectLocation`, a field that refers to a file). A deleted file is served as gone,
// or moved to where it refers to (gracia.files.FileView.download).
// A node that has no file (nothing was uploaded to it, so no hash) is just taken away by its x, and
// Purge File, under the redirect of a deleted file, takes any node away.
(function () {
  function mark(item, deleted) {
    const state = item.querySelector('input[name="deletedAt"]');
    if (!state) return;
    state.value = deleted ? "now" : ""; // the server says when, when the record is saved
    item.classList.toggle("file-deleted", deleted);
    item.querySelector(".file-node-fields").inert = deleted;
    item.querySelector(".file-node-overlay").hidden = !deleted;
    if (deleted) item.querySelector("details").open = true; // the Undelete button is in the node
    state.dispatchEvent(new Event("change", { bubbles: true }));
  }

  // Purge File takes the node away for good (what the x of a node that has no file does: the server is
  // asked for the sequence without it), so the file is not in the metadata of the record when it is saved
  document.addEventListener("click", (event) => {
    const purge = event.target.closest && event.target.closest(".file-purge");
    const item = purge && purge.closest(".blank-node");
    const remove = item && item.querySelector(".file-remove");
    if (!remove) return;
    event.preventDefault();
    remove.click();
  });

  // the x of the bar (also the Delete key of it: form.js clicks the x), and Undelete
  document.addEventListener("click", (event) => {
    const target = event.target.closest && event.target.closest(".file-delete, .file-undelete");
    const item = target && target.closest(".blank-node");
    if (!item) return;
    event.preventDefault();
    const hash = item.querySelector('input[name="fileHash"]');
    const remove = item.querySelector(".file-remove");
    if (target.classList.contains("file-delete") && remove && !(hash && hash.value)) {
      remove.click(); // no file was uploaded: there is nothing to mark, the node just goes
      return;
    }
    mark(item, target.classList.contains("file-delete"));
  });
})();
