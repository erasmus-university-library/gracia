// The buttons to the right of Save on the page of a record (the form of a record):
//  - References (n) opens a dialog with the page of the references of the record (an iframe, with
//    `embed=1`: the page without the page around it, as the form of a record is in the dialog of a
//    reference). The page does the paging itself; its links open in the whole window;
//  - Delete asks, then deletes the record (DELETE on its address) and goes to the list of its type.
//    The server refuses while records point at it: the button is disabled then, and the answer
//    (409) is shown if the page was out of date.
(() => {
  let dialog = null;

  function build() {
    const element = document.createElement("div");
    element.className = "modal fade";
    element.id = "references-dialog";
    element.tabIndex = -1;
    element.setAttribute("aria-labelledby", "references-title");
    element.setAttribute("aria-hidden", "true");
    element.innerHTML =
      '<div class="modal-dialog modal-lg"><div class="modal-content">' +
      '<div class="modal-header"><h2 class="modal-title h5" id="references-title">References</h2>' +
      '<button type="button" class="btn-close" data-bs-dismiss="modal" aria-label="Close"></button></div>' +
      '<div class="modal-body p-0"><iframe class="reference-frame" title="References"></iframe></div>' +
      "</div></div>";
    document.body.appendChild(element);
    element.addEventListener("hidden.bs.modal", () => {
      element.querySelector("iframe").src = "about:blank"; // nothing of the list stays
    });
    return element;
  }

  document.addEventListener("click", async (event) => {
    const references = event.target.closest("[data-references-url]");
    if (references) {
      event.preventDefault();
      dialog = dialog || document.getElementById("references-dialog") || build();
      dialog.querySelector("#references-title").textContent =
        `References (${references.dataset.referencesTotal})`;
      dialog.querySelector("iframe").src = `${references.dataset.referencesUrl}?embed=1`;
      bootstrap.Modal.getOrCreateInstance(dialog).show();
      return;
    }
    const remove = event.target.closest("[data-delete-url]");
    if (!remove || remove.disabled) return;
    event.preventDefault();
    if (!confirm(`Delete ${remove.dataset.deleteName || "this record"}? This cannot be undone.`)) return;
    remove.disabled = true;
    try {
      const response = await fetch(remove.dataset.deleteUrl, {
        method: "DELETE",
        credentials: "same-origin",
        headers: { Accept: "application/problem+json" },
      });
      if (response.status === 204) {
        window.location.href = remove.dataset.deleteAfter;
        return;
      }
      let message = `the record could not be deleted (${response.status})`;
      if (response.status === 409) {
        const problem = await response.json();
        message = `${problem.detail} Delete the records that point at it first.`;
      }
      alert(message);
      if (response.status === 409) window.location.reload(); // the count is old
    } catch (error) {
      alert(error.message);
    }
    remove.disabled = false;
  });
})();
