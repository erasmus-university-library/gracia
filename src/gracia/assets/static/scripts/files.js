// The field of a file that is its name (predicates/gracia_file_name.py, FileUploadWidget): the
// place to drop the file on, which is a button as a whole (and, once there is a file, its
// name and the View button). A file that is dropped
// on it, or chosen with it, is uploaded at once with the tus protocol (tus-js-client; the
// server is gracia.tus), in chunks of the most that the server takes (gracia.tus.max_chunk_size, 60 MB), each with its SHA-512, and resumed after a
// break. It waits on the server under its SHA-512: it does not belong to a record until the
// form is saved. When the upload is complete the server says what the file is, and the
// fields of the file in the form are filled in: its name (the one the server made of it,
// when it has none), its hash, its size (shown as 3.8 MB, sent as the number) and its format.
// Once a file is there the name is disabled, so it is not changed (it is the name of the file
// in the tar of the record: a rename would leave the file under the old name too). The file
// is not replaced until the record is saved with it: then the place says that a file dropped
// on it replaces the file. A form has a file for each node of its files, so more files are
// more nodes: the Add button of the sequence.
// The fields are found by delegation: the nodes are added to the page later (htmx).
(function () {
  const ZONE = ".file-upload";
  const ADD_TEXT = "Upload a new file";
  const REPLACE_TEXT = "Replace the existing file";

  // The checksum extension of tus: each chunk is sent with its SHA-512 (Upload-Checksum), and
  // the server does not take a chunk that is not what the header says (460), which is sent
  // again. The browser has the digest where the page is secure (https, or localhost): where
  // it has not (crypto.subtle is not there) the chunks are sent as they are, without it.
  const canChecksum = !!(window.crypto && window.crypto.subtle && window.crypto.subtle.digest);

  // an HTTP stack of tus-js-client that sets the header of a PATCH before it is sent (the
  // request that onBeforeRequest gets has no body: the body is what send() is given)
  function checksumStack() {
    const base = new tus.DefaultHttpStack({});
    return {
      getName: () => "Checksum" + base.getName(),
      createRequest(method, url) {
        const request = base.createRequest(method, url);
        if (method !== "PATCH") return request;
        const send = request.send.bind(request);
        request.send = async (body) => {
          if (body) {
            const bytes = body instanceof Blob ? await body.arrayBuffer() : body;
            const digest = new Uint8Array(await window.crypto.subtle.digest("SHA-512", bytes));
            request.setHeader("Upload-Checksum", "sha512 " + btoa(String.fromCharCode(...digest)));
          }
          return send(body);
        };
        return request;
      },
    };
  }

  // a chunk that arrived changed (460) is sent again, like the ones that tus-js-client sends
  // again by itself
  function shouldRetry(error, attempt, options) {
    const response = error.originalResponse;
    if (response && response.getStatus() === 460) return true;
    return tus.defaultOptions.onShouldRetry(error, attempt, options);
  }

  // 3.8 MB: powers of 1000, one decimal, none for bytes and for whole numbers (the same as
  // human_size in gracia/predicates/gracia_file_byte_size.py)
  function humanSize(bytes) {
    const units = ["B", "kB", "MB", "GB", "TB", "PB"];
    let value = Number(bytes);
    let unit = 0;
    while (Math.round(value * 10) / 10 >= 1000 && unit < units.length - 1) {
      value /= 1000;
      unit++;
    }
    if (unit === 0) return value + " B";
    return value.toFixed(1).replace(/\.0$/, "") + " " + units[unit];
  }

  function item(zone) {
    return zone.closest(".blank-node") || zone.closest("form");
  }

  function field(zone, name) {
    return item(zone).querySelector('[name="' + name + '"]');
  }

  // the name: the hidden field sends it (the one that is shown is disabled, and a browser
  // does not send those), the one that is shown has it for people
  function setName(zone, name) {
    zone.querySelector(".file-upload-name").value = name;
    set(zone.querySelector(".file-upload-value"), name);
  }

  // what the field shows, by the state of its file: with none, only the place to drop a file
  // on; with a file that is uploaded (and not saved with the record yet), its name and View
  // button, and not the place to drop on, as it is not replaced yet; with a file that is
  // saved (its hash is the one that the record has, data-saved-hash) the place says that a
  // file dropped on it replaces it
  function refresh(zone) {
    const hash = field(zone, "fileHash");
    const uploaded = !!(hash && hash.value);
    const saved = uploaded && hash.value === zone.dataset.savedHash;
    zone.dataset.state = !uploaded ? "empty" : saved ? "saved" : "pending";
    zone.querySelector(".file-upload-named").hidden = !uploaded;
    zone.querySelector(".file-upload-drop").hidden = uploaded && !saved;
    zone.querySelector(".file-upload-label").textContent = saved ? REPLACE_TEXT : ADD_TEXT;
    // the View button is there when there is a file, and a place to see it
    const view = zone.querySelector(".file-upload-view");
    view.hidden = !(uploaded && view.getAttribute("href"));
  }

  function set(input, value) {
    if (!input) return;
    input.value = value;
    input.dispatchEvent(new Event("input", { bubbles: true })); // the bar follows the name
    input.dispatchEvent(new Event("change", { bubbles: true }));
  }

  function fill(zone, info) {
    set(field(zone, "fileHash"), info.fileHash);
    // the name is what the server made of it; a file that replaces another keeps its name
    if (!zone.querySelector(".file-upload-value").value) {
      setName(zone, info.fileName);
      // (a field that refers to a file that was made for it waits for this: file_reference.js)
      zone.dispatchEvent(
        new CustomEvent("gracia:file-named", { bubbles: true, detail: { name: info.fileName } }),
      );
    }
    set(field(zone, "fileByteSize"), info.fileByteSize);
    const shown = item(zone).querySelector(".file-size");
    if (shown) shown.value = humanSize(info.fileByteSize);
    set(field(zone, "fileFormat"), info.fileFormat);
    refresh(zone);
  }

  // A name that another file of the form has (also a file that is marked deleted: it is still a file
  // of the record): a file of the same name is refused, here and not when the record is saved, where
  // two nodes of a name cannot be told apart and a node is not taken away, only marked deleted. It is
  // for a node that has no name yet: a file that replaces another keeps the name that it has.
  function taken(zone, name) {
    if (zone.querySelector(".file-upload-value").value) return false;
    const form = zone.closest("form");
    return Array.from(form.querySelectorAll(".file-upload-value")).some(
      (other) => other !== zone.querySelector(".file-upload-value") && other.value === name,
    );
  }

  function refuse(zone, name) {
    show(zone, name + ": the record has a file of this name already, and it is not uploaded", true);
  }

  function show(zone, text, failed) {
    const state = zone.querySelector(".file-upload-state");
    state.textContent = text;
    state.classList.toggle("text-danger", !!failed);
  }

  function upload(zone, file) {
    if (zone.sender) zone.sender.abort(true); // one file for a field: this one replaces it
    if (taken(zone, file.name)) return refuse(zone, file.name); // (the name as it is: not yet made a name of)
    const progress = zone.querySelector(".progress");
    const bar = progress.querySelector(".progress-bar");
    progress.classList.remove("d-none");
    bar.className = "progress-bar";
    bar.style.width = "0%";
    show(zone, file.name + ": waiting");
    const options = {
      endpoint: zone.dataset.uploadUrl,
      chunkSize: Number(zone.dataset.chunkSize),
      retryDelays: [0, 1000, 3000, 5000, 10000],
      onShouldRetry: shouldRetry,
      metadata: { filename: file.name, filetype: file.type },
      removeFingerprintOnSuccess: true,
      onProgress(sent, total) {
        const percent = total ? Math.round((sent / total) * 100) : 100;
        bar.style.width = percent + "%";
        show(zone, file.name + ": " + percent + "%");
      },
      onError(error) {
        bar.classList.add("bg-danger");
        show(zone, file.name + ": failed (" + error + ")", true);
      },
      async onSuccess() {
        try {
          const answer = await fetch(sender.url, {
            headers: { Accept: "application/json" },
            credentials: "same-origin",
          });
          if (!answer.ok) throw new Error(answer.status + " " + answer.statusText);
          const info = await answer.json();
          if (taken(zone, info.fileName)) { // the name that the server made of it
            bar.classList.add("bg-danger");
            return refuse(zone, info.fileName);
          }
          // where the file waits to be looked at, until the record that has it is saved
          zone.querySelector(".file-upload-view").href = sender.url + "/content?inline=1";
          fill(zone, info);
          bar.classList.add("bg-success");
          show(zone, file.name + ": uploaded, it is saved with the record");
        } catch (error) {
          bar.classList.add("bg-danger");
          show(zone, file.name + ": failed (" + error + ")", true);
        } finally {
          zone.sender = null;
        }
      },
    };
    if (canChecksum) options.httpStack = checksumStack();
    const sender = new tus.Upload(file, options);
    zone.sender = sender;
    // an upload that was broken off is taken up where it was
    sender.findPreviousUploads().then((before) => {
      if (before.length) sender.resumeFromPreviousUpload(before[0]);
      sender.start();
    });
  }

  // the whole place is a button (the keyboard too)
  function choose(drop) {
    drop.closest(ZONE).querySelector(".file-upload-input").click();
  }

  document.addEventListener("click", (event) => {
    const drop = event.target.closest && event.target.closest(".file-upload-drop");
    // the click that the input itself makes when it is asked to open comes back up here
    if (drop && !event.target.closest(".file-upload-input")) choose(drop);
  });
  document.addEventListener("keydown", (event) => {
    const drop = event.target.closest && event.target.closest(".file-upload-drop");
    if (!drop || event.target !== drop) return;
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      choose(drop);
    }
  });
  document.addEventListener("change", (event) => {
    const chooser = event.target;
    if (!chooser.matches || !chooser.matches(".file-upload-input")) return;
    if (chooser.files.length) upload(chooser.closest(ZONE), chooser.files[0]);
    chooser.value = "";
  });
  document.addEventListener("dragover", (event) => {
    const drop = event.target.closest && event.target.closest(".file-upload-drop");
    if (!drop) return;
    event.preventDefault();
    drop.classList.add("dragover");
  });
  document.addEventListener("dragleave", (event) => {
    const drop = event.target.closest && event.target.closest(".file-upload-drop");
    if (drop) drop.classList.remove("dragover");
  });
  document.addEventListener("drop", (event) => {
    const drop = event.target.closest && event.target.closest(".file-upload-drop");
    if (!drop) return;
    event.preventDefault();
    drop.classList.remove("dragover");
    if (event.dataTransfer.files.length) upload(drop.closest(ZONE), event.dataTransfer.files[0]);
  });

  // what each field shows follows its file, also for the nodes that are added later
  const refreshAll = () => document.querySelectorAll(ZONE).forEach(refresh);
  document.addEventListener("htmx:afterSettle", refreshAll);
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", refreshAll);
  } else {
    refreshAll();
  }
})();
