// Usage help stays over the page; Escape dismisses it without moving focus.
document.addEventListener("keydown", event => {
  if (event.key === "Escape") {
    document.querySelectorAll(".usage-waste-help").forEach(help => help.classList.add("is-dismissed"));
  }
});
for (const help of document.querySelectorAll(".usage-waste-help")) {
  for (const event of ["mouseenter", "focusin"]) {
    help.addEventListener(event, () => help.classList.remove("is-dismissed"));
  }
}

// Copy buttons.
(function () {
  "use strict";

  function fallbackCopy(text) {
    var area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.className = "offscreen";
    document.body.appendChild(area);
    area.select();
    var ok = false;
    try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
    document.body.removeChild(area);
    return ok ? Promise.resolve() : Promise.reject(new Error("copy failed"));
  }

  function copy(text) {
    if (navigator.clipboard && window.isSecureContext) {
      return navigator.clipboard.writeText(text).catch(function () { return fallbackCopy(text); });
    }
    return fallbackCopy(text);
  }

  document.addEventListener("click", function (event) {
    var button = event.target.closest("button[data-copy]");
    if (!button) return;
    var label = button.dataset.label || button.textContent;
    button.dataset.label = label;
    copy(button.dataset.copy).then(function () {
      button.textContent = "Copied";
      button.classList.add("copied");
    }, function () {
      button.textContent = "Copy failed";
    }).then(function () {
      clearTimeout(button._vtTimer);
      button._vtTimer = setTimeout(function () {
        button.textContent = button.dataset.label;
        button.classList.remove("copied");
      }, 2000);
    });
  });
})();

// Polls (`hx-trigger="every Ns"`) redraw the task feed and a live run log
// while a run works. A redraw must not undo what the reader is doing:
// a "Show all" or a log output they opened (or closed) arrives the same way
// (the new markup is adjusted before it is swapped in, so the page never
// shrinks and jumps under the scroll), and while they select text inside a
// polled block it is not redrawn at all, so the selection survives until it
// is copied. The next poll catches up.
(function () {
  "use strict";
  var folds = new Map();
  document.addEventListener("toggle", function (event) {
    var fold = event.target;
    if (fold.matches && fold.matches("details[data-fold]")) folds.set(fold.dataset.fold, fold.open);
  }, true);
  function isPoll(elt) {
    var trigger = elt && elt.getAttribute && elt.getAttribute("hx-trigger");
    return !!trigger && /\bevery\b/.test(trigger);
  }
  document.addEventListener("htmx:beforeSwap", function (event) {
    var detail = event.detail;
    var target = detail.target;
    if (isPoll(detail.elt)) {
      var selection = window.getSelection && window.getSelection();
      if (selection && !selection.isCollapsed && target &&
          (target.contains(selection.anchorNode) || target.contains(selection.focusNode))) {
        detail.shouldSwap = false;
        return;
      }
    }
    var html = detail.serverResponse;
    if (!folds.size || typeof html !== "string" || html.indexOf("data-fold") < 0) return;
    var page = document.createElement("template");
    page.innerHTML = html;
    var changed = false;
    page.content.querySelectorAll("details[data-fold]").forEach(function (fold) {
      var open = folds.get(fold.dataset.fold);
      if (open === undefined || fold.open === open) return;
      fold.open = open;
      changed = true;
    });
    if (changed) detail.serverResponse = page.innerHTML;
  });
})();

// A dropped repository follows the same selection flow as its Add button.
(function () {
  const drop = document.querySelector(".folder-drop");
  if (!drop) return;
  let dragged = null;
  document.addEventListener("dragstart", function (event) {
    dragged = event.target.closest("#picker-new .pick-row[draggable=true]");
    if (dragged) {
      event.dataTransfer.effectAllowed = "copy";
      event.dataTransfer.setData("text/plain", dragged.dataset.repoPath);
    }
  });
  document.addEventListener("dragend", function () {
    dragged = null;
    drop.classList.remove("is-over");
  });
  drop.addEventListener("dragover", function (event) {
    if (!dragged) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "copy";
    drop.classList.add("is-over");
  });
  drop.addEventListener("dragleave", function (event) {
    if (!drop.contains(event.relatedTarget)) drop.classList.remove("is-over");
  });
  drop.addEventListener("drop", function (event) {
    if (!dragged) return;
    event.preventDefault();
    drop.classList.remove("is-over");
    htmx.ajax("GET", "/partials/repo-pick", {
      source: drop,
      target: "#repo-inputs",
      swap: "beforeend",
      values: { target: "new", path: dragged.dataset.repoPath }
    });
    dragged = null;
  });
  // A click opens the Mac's own folder dialog (the server shows it and answers with the path).
  // Where there is none, the click goes to the folder browser below, as before.
  function toBrowser() {
    const target = document.querySelector("#pick-q-new") || document.querySelector("#picker-new .picker-heading");
    if (target) target.focus();
  }
  let choosing = false;
  drop.addEventListener("click", async function (event) {
    event.preventDefault();
    if (choosing) return;
    choosing = true;
    drop.classList.add("is-choosing");
    try {
      const token = document.querySelector('meta[name="vt-token"]')?.content || "";
      const response = await fetch("/folders/choose", { method: "POST", headers: { "X-VT-Token": token } });
      const answer = response.ok ? await response.json() : { unavailable: true };
      if (answer.unavailable) toBrowser();
      else if (answer.path) {
        htmx.ajax("GET", "/partials/repo-pick", {
          source: drop,
          target: "#repo-inputs",
          swap: "beforeend",
          values: { target: "new", path: answer.path }
        });
      }
    } catch (error) {
      toBrowser();
    } finally {
      choosing = false;
      drop.classList.remove("is-choosing");
    }
  });
})();

document.querySelector(".key-generate")?.addEventListener("click", async function () {
  const name = document.querySelector("#f-name");
  const key = document.querySelector("#f-key");
  const projectName = name.value.trim();
  if (!projectName) {
    name.focus();
    name.reportValidity();
    return;
  }
  const previousKey = key.value;
  try {
    const response = await fetch("/partials/key-hint?" + new URLSearchParams({ name: projectName }));
    if (!response.ok) throw new Error("Key suggestion unavailable");
    const hint = new DOMParser().parseFromString(await response.text(), "text/html");
    const suggestion = hint.querySelector(".key-preview").textContent;
    if (name.value.trim() === projectName && key.value === previousKey && key.isConnected) {
      key.value = suggestion;
      key.dispatchEvent(new Event("input", { bubbles: true }));
      key.focus();
    }
  } catch {
    document.querySelector("#flash").textContent = "Could not generate the key. Please try again.";
  }
});

(function () {
  const editor = document.querySelector("#repo-editor");
  if (!editor) return;
  const list = document.querySelector("#repo-inputs");
  const manual = document.querySelector("#repo-manual");
  const form = editor.querySelector("form");
  const path = form.elements.path;
  const role = form.elements.role;
  const about = form.elements.about;
  const remove = editor.querySelector("[data-remove]");
  let editing;

  function openEditor(row) {
    editing = row;
    path.value = row?.querySelector("[name=repo]").value || "";
    role.value = row?.querySelector("[name=label]").value || "";
    about.value = row?.querySelector("[name=note]").value || "";
    path.setCustomValidity("");
    editor.querySelector("h2").textContent = row ? "Edit repository" : "Add repository";
    remove.hidden = !row;
    editor.showModal();
    (row ? role : path).focus();
  }

  manual.addEventListener("click", () => openEditor(null));
  list.addEventListener("click", event => {
    const promote = event.target.closest(".make-primary");
    if (promote) {
      const row = promote.closest(".repo-row");
      list.prepend(row);
      row.querySelector(".repo-chip").focus();
      return;
    }
    const chip = event.target.closest(".repo-chip");
    if (chip) openEditor(chip.closest(".repo-row"));
  });
  editor.querySelector("[data-cancel]").addEventListener("click", () => editor.close());
  remove.addEventListener("click", () => {
    const next = editing.nextElementSibling || editing.previousElementSibling;
    editor.close();
    editing.remove();
    (next?.querySelector("button") || manual).focus();
  });

  function matchingRow(value) {
    const normalized = value.trim().replace(/\/+$/, "");
    return [...list.children].find(row => row !== editing &&
      row.querySelector("[name=repo]").value.trim().replace(/\/+$/, "") === normalized);
  }
  path.addEventListener("input", () => path.setCustomValidity(""));
  form.addEventListener("submit", event => {
    event.preventDefault();
    const value = path.value.trim();
    if (!value || matchingRow(value)) {
      path.setCustomValidity(value ? "This folder is already in the project." : "Enter a folder path.");
      path.reportValidity();
      return;
    }
    const row = editing || document.querySelector("#repo-chip-template").content.firstElementChild.cloneNode(true);
    row.querySelector("[name=repo]").value = value;
    row.querySelector("[name=label]").value = role.value.trim();
    const chip = row.querySelector("button");
    chip.title = value;
    chip.querySelector("strong").textContent = value.split("/").filter(Boolean).pop() || value;
    chip.querySelector(".chip-role").textContent = role.value.trim();
    const note = about.value.replace(/\s+/g, " ").trim();
    row.querySelector("[name=note]").value = note;
    chip.querySelector(".chip-note").textContent = note;
    if (!editing) list.append(row);
    editor.close();
    chip.focus();
  });
  editor.addEventListener("close", () => { editing = null; });
  // Repeated clicks (or drops) on a selected folder open its settings.
  document.addEventListener("htmx:beforeRequest", event => {
    const button = event.detail.elt;
    if (button.getAttribute("hx-target") !== "#repo-inputs") return;
    const url = new URL(button.getAttribute("hx-get"), location.href);
    const value = url.searchParams.get("path");
    const existing = value && matchingRow(value);
    if (existing) {
      event.preventDefault();
      openEditor(existing);
    }
  });
})();

(function () {
  const input = document.querySelector("#repo-role");
  if (!input) return;
  const field = input.closest(".role-field");
  const list = field.querySelector("[role=listbox]");
  const options = [...list.children];
  let active = null;

  function highlight(option) {
    if (active) active.setAttribute("aria-selected", "false");
    active = option;
    if (option) {
      option.setAttribute("aria-selected", "true");
      input.setAttribute("aria-activedescendant", option.id);
      option.scrollIntoView({ block: "nearest" });
    } else {
      input.removeAttribute("aria-activedescendant");
    }
  }

  function close() {
    highlight(null);
    list.hidden = true;
    input.setAttribute("aria-expanded", "false");
  }

  function open(filter = "") {
    for (const option of options) option.hidden = !option.textContent.includes(filter.trim().toLowerCase());
    if (options.every(option => option.hidden)) return close();
    list.hidden = false;
    input.setAttribute("aria-expanded", "true");
    highlight(options.find(option => !option.hidden && option.textContent === input.value) || null);
  }

  function choose(option) {
    input.value = option.textContent;
    close();
    input.focus();
  }

  input.addEventListener("click", () => open());
  input.addEventListener("input", () => open(input.value));
  field.querySelector("button").addEventListener("click", () => {
    input.focus();
    if (list.hidden) open(); else close();
  });
  list.addEventListener("mousedown", event => event.preventDefault());
  list.addEventListener("click", event => {
    const option = event.target.closest("[role=option]");
    if (option) choose(option);
  });
  field.addEventListener("focusout", event => {
    if (!field.contains(event.relatedTarget)) close();
  });
  input.closest("dialog").addEventListener("close", close);
  input.addEventListener("keydown", event => {
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (list.hidden) open();
      const visible = options.filter(option => !option.hidden);
      const step = event.key === "ArrowDown" ? 1 : -1;
      const start = active ? visible.indexOf(active) : step > 0 ? -1 : visible.length;
      highlight(visible[Math.max(0, Math.min(visible.length - 1, start + step))]);
    } else if (!list.hidden && event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      close();
    } else if (!list.hidden && event.key === "Enter" && active) {
      event.preventDefault();
      choose(active);
    }
  });
})();

(function () {
  const workspace = document.querySelector(".task-workspace");
  if (!workspace) return;

  let draggedCard;
  let highlightedLane;

  function highlight(lane) {
    if (lane === highlightedLane) return;
    highlightedLane?.classList.remove("is-drop-target");
    highlightedLane = lane;
    highlightedLane?.classList.add("is-drop-target");
  }

  function endDrag() {
    highlight(null);
    draggedCard?.classList.remove("is-dragging");
    draggedCard = null;
  }

  workspace.addEventListener("dragstart", event => {
    const card = event.target.closest('.task-card[draggable="true"]');
    if (!card || event.target.closest("a, button, select")) return;
    draggedCard = card;
    card.classList.add("is-dragging");
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData("text/vnd.vibetrack.task", card.id);
  });

  workspace.addEventListener("dragover", event => {
    if (!draggedCard) return;
    const lane = event.target.closest("[data-lane]");
    if (!lane || lane.contains(draggedCard)) {
      highlight(null);
      return;
    }
    event.preventDefault();
    event.dataTransfer.dropEffect = "move";
    highlight(lane);
  });

  workspace.addEventListener("dragleave", event => {
    if (highlightedLane && !highlightedLane.contains(event.relatedTarget)) highlight(null);
  });

  workspace.addEventListener("drop", event => {
    if (!draggedCard) return;
    const lane = event.target.closest("[data-lane]");
    if (!lane) return;
    event.preventDefault();
    const form = draggedCard.querySelector(".task-move");
    const destination = lane.dataset.lane;
    endDrag();
    if (!form || form.dataset.busy) return;
    form.elements.status.value = destination;
    form.dataset.busy = "1";
    htmx.trigger(form, "submit");
  });

  document.addEventListener("dragend", endDrag);

  // Keep the drop targets in place until the pointer releases the card.
  workspace.addEventListener("htmx:beforeRequest", event => {
    if (draggedCard && event.detail.elt.id === "task-board") event.preventDefault();
  });
  workspace.addEventListener("htmx:beforeSwap", event => {
    if (draggedCard && event.detail.elt.id === "task-board") event.preventDefault();
  });
  workspace.addEventListener("htmx:afterRequest", event => {
    const form = event.detail.elt;
    if (form.matches(".task-move")) {
      form.reset();
      delete form.dataset.busy;
    }
  });
})();

(function () {
  const draftKey = "vibetrack.task-editor-draft";
  const editor = document.querySelector('.task-editor-form[action="/tasks"]');
  if (editor) {
    document.addEventListener("DOMContentLoaded", () => {
      let draft;
      try {
        draft = JSON.parse(sessionStorage.getItem(draftKey));
        sessionStorage.removeItem(draftKey);
      } catch {
        return;
      }
      if (!draft || draft.url !== location.href || editor.elements.title.value) return;
      editor.elements.title.value = draft.title;
      editor.elements.prompt.value = draft.prompt;
      const project = editor.elements.project_id;
      if (draft.project && project.value !== draft.project && [...project.options].some(option => option.value === draft.project)) {
        project.value = draft.project;
        project.dispatchEvent(new Event("change", { bubbles: true }));
      }
      const agent = editor.elements.assignee_id;
      if (agent && draft.agent && [...agent.options].some(option => option.value === draft.agent)) {
        agent.value = draft.agent;
        agent.dataset.touched = "1";
      }
    });
  }

  const dialog = document.querySelector("#task-create-dialog");
  if (!dialog || typeof dialog.showModal !== "function") return;
  // [data-touched] is cleared by a reset, so the agent follows the project again.

  const workspace = dialog.closest(".task-workspace");
  const form = dialog.querySelector("form");
  const error = form.querySelector("#task-dialog-error");
  const fullEditor = dialog.querySelector("[data-task-full-editor]");
  let opener;

  fullEditor.addEventListener("click", event => {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    try {
      sessionStorage.setItem(draftKey, JSON.stringify({
        url: fullEditor.href,
        project: form.elements.project_id.value,
        agent: form.elements.assignee_id.dataset.touched ? form.elements.assignee_id.value : "",
        title: form.elements.title.value,
        prompt: form.elements.prompt.value,
      }));
    } catch {
      // The full editor is still available when browser storage is disabled.
    }
  });

  workspace.addEventListener("click", event => {
    const trigger = event.target.closest("[data-task-create]");
    if (!trigger || event.defaultPrevented || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    opener = trigger;
    const column = trigger.dataset.taskCreate;
    const active = column === "in_progress";
    form.reset();
    delete form.elements.assignee_id.dataset.touched;
    followProjectAgent(form);
    error.replaceChildren();
    form.elements.start_active.value = active ? "1" : "0";
    form.elements.column.value = column === "backlog" ? "backlog" : "todo";
    dialog.querySelector("#task-dialog-title").textContent = active ? "New active task" : "New task";
    dialog.querySelector("#task-dialog-lane").textContent =
      active ? "In progress" : column === "backlog" ? "Backlog" : "To do · agents take it in order";
    fullEditor.href = trigger.href;
    dialog.showModal();
  });

  dialog.querySelector("[data-task-dialog-close]").addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => {
    if (opener.isConnected) {
      opener.focus();
    } else {
      workspace.querySelector(`.task-lane-add[data-task-create="${opener.dataset.taskCreate}"]`)?.focus();
    }
  });
  form.addEventListener("htmx:afterRequest", event => {
    if (event.detail.xhr.status === 200) dialog.close();
  });
})();

// The assignee picker follows the chosen project's agent until the person
// picks someone themselves (the task editor and the New task dialog). Its
// values are actor ids; a project option names its agent's actor.
function followProjectAgent(form) {
  const project = form.elements.project_id;
  const agent = form.elements.assignee_id || form.elements.agent_id;
  if (!project || !agent || agent.dataset.touched || !project.selectedOptions[0]) return;
  const wanted = project.selectedOptions[0].dataset.agentId;
  if (wanted && [...agent.options].some(option => option.value === wanted)) agent.value = wanted;
}
document.addEventListener("change", event => {
  const select = event.target;
  if (select.matches?.("select[data-agent-picker]")) select.dataset.touched = "1";
  else if (select.matches?.("select[name=project_id]") && select.form) followProjectAgent(select.form);
});

document.querySelector(".task-editor")?.addEventListener("change", event => {
  const select = event.target;
  if (select.id === "f-repo") {
    const option = select.selectedOptions[0];
    const note = document.querySelector("#f-repo-note");
    document.querySelector("#f-repo-path").textContent = option.dataset.path;
    note.textContent = option.dataset.note;
    note.hidden = !option.dataset.note;
  }
});

// Project tabs on Tasks and Recurring: switch in place, keep the URL, the
// dialog's default project and keyboard focus in step. `[` and `]` step through projects.
(function () {
  const slot = document.querySelector("#ptabs");
  if (!slot) return;
  const dialogForm = document.querySelector("#task-create-dialog form");
  let refocus = false;

  const current = () => slot.querySelector(".ptab[aria-current]");

  function sync() {
    const nav = slot.querySelector(".ptabs");
    if (!nav) return;
    const key = nav.dataset.projectKey;
    const id = nav.dataset.projectId;
    // `data-keep`: the board's other filters ("top=1"), kept across projects
    const params = [key ? "project=" + encodeURIComponent(key) : "", nav.dataset.keep || ""].filter(Boolean);
    history.replaceState(null, "", nav.dataset.page + (params.length ? "?" + params.join("&") : ""));
    current()?.scrollIntoView({ block: "nearest", inline: "nearest" });
    if (dialogForm) {
      dialogForm.elements.project.value = key;
      const options = Array.from(dialogForm.elements.project_id.options);
      const real = options.filter(option => option.value);
      for (const option of options) {
        option.defaultSelected = id ? option.value === id : real.length === 1 ? option === real[0] : !option.value;
      }
    }
    if (refocus) current()?.focus();
    refocus = false;
  }

  function step(delta) {
    const tabs = Array.from(slot.querySelectorAll(".ptab"));
    if (tabs.length < 2) return;
    const index = Math.max(tabs.indexOf(current()), 0);
    tabs[(index + delta + tabs.length) % tabs.length].click();
  }

  slot.addEventListener("htmx:beforeSwap", event => {
    if (event.detail.target === slot && slot.contains(document.activeElement)) refocus = true;
  });
  slot.addEventListener("htmx:afterSwap", event => {
    if (event.detail.target === slot) sync();
  });
  slot.addEventListener("keydown", event => {
    if (!event.target.closest(".ptab")) return;
    if (event.key !== "ArrowRight" && event.key !== "ArrowLeft") return;
    event.preventDefault();
    refocus = true;
    step(event.key === "ArrowRight" ? 1 : -1);
  });
  document.addEventListener("keydown", event => {
    if (event.code !== "BracketLeft" && event.code !== "BracketRight") return;
    if (event.metaKey || event.ctrlKey || event.altKey) return;
    if (event.target.closest?.("input, textarea, select, [contenteditable]")) return;
    if (document.querySelector("dialog[open]")) return;
    event.preventDefault();
    step(event.code === "BracketRight" ? 1 : -1);
  });
  current()?.scrollIntoView({ block: "nearest", inline: "nearest" });
})();


// Comment composer: Cmd/Ctrl+Enter presses the composer's default button
// (Back to In Progress in Review, else Just comment). A click, not
// requestSubmit(), so htmx sends which button it was. Delegated, because the
// form is replaced after every comment.
document.addEventListener("keydown", event => {
  if (event.key !== "Enter" || !(event.metaKey || event.ctrlKey)) return;
  const form = event.target.closest?.("form.composer");
  if (!form) return;
  event.preventDefault();
  const button = form.querySelector("[data-default-send]");
  if (button) {
    if (!button.disabled) button.click();
  } else {
    form.requestSubmit();
  }
});

// "Send to agent" and "Back to In Progress" need text, and stay off while
// the agent is working. The buttons are re-rendered by polling, so the state
// is synced after every swap too.
function syncComposer(form) {
  const text = form.querySelector("textarea[name=body]");
  if (!text) return;
  const empty = !text.value.trim();
  form.querySelectorAll("[data-needs-text]").forEach(button => {
    button.disabled = empty || button.hasAttribute("data-busy");
  });
}
document.addEventListener("input", event => {
  const form = event.target.closest?.("form.composer");
  if (form) syncComposer(form);
});
document.addEventListener("htmx:load", event => {
  const root = event.detail.elt;
  const form = root.matches?.("form.composer") ? root : root.closest?.("form.composer");
  if (form) syncComposer(form);
  else root.querySelectorAll?.("form.composer").forEach(syncComposer);
  // The task changed status under the open page (a run ended in Review, or
  // started): reload it to show the right panel, unless a draft is typed.
  const bar = root.id === "composer-bar" ? root : null;
  if (bar && form && bar.dataset.status !== form.dataset.status && !form.querySelector("textarea").value.trim()) {
    location.reload();
  }
});
document.querySelectorAll("form.composer").forEach(syncComposer);

// Attachments: paste a screenshot, drop files or browse. Files are kept in
// the form's own file input, so they travel with a normal submit. A zone
// marked `data-attach-auto` uploads at once (the task page).
(function () {
  const kept = new WeakMap();

  function zoneFor(target) {
    const own = target.closest?.("form")?.querySelector("[data-attach]");
    if (own) return own;
    const open = document.querySelector("dialog[open] [data-attach]");
    if (open) return open;
    return Array.from(document.querySelectorAll("[data-attach]")).find(zone => !zone.closest("dialog"));
  }

  function sizeLabel(bytes) {
    if (bytes < 1024) return bytes + " B";
    if (bytes < 1048576) return Math.round(bytes / 1024) + " KB";
    return (bytes / 1048576).toFixed(1) + " MB";
  }

  function named(file) {
    // The clipboard calls every screenshot "image.png".
    if (!/^image\.(png|jpe?g|gif|webp)$/i.test(file.name)) return file;
    const stamp = new Date().toTimeString().slice(0, 8).replaceAll(":", "");
    return new File([file], "screenshot-" + stamp + file.name.slice(file.name.lastIndexOf(".")), { type: file.type });
  }

  function render(zone, files) {
    const list = zone.querySelector("[data-attach-list]");
    list.querySelectorAll("img").forEach(img => URL.revokeObjectURL(img.src));
    list.replaceChildren(...files.map((file, index) => {
      const item = document.createElement("li");
      item.className = "attach-item";
      const thumb = document.createElement("span");
      thumb.className = "attach-thumb";
      if (file.type.startsWith("image/")) {
        const img = document.createElement("img");
        img.alt = "";
        img.src = URL.createObjectURL(file);
        thumb.append(img);
      } else {
        thumb.textContent = (file.name.includes(".") ? file.name.split(".").pop() : "file").slice(0, 4);
      }
      const name = document.createElement("span");
      name.className = "attach-item-name";
      name.textContent = file.name;
      name.title = file.name;
      const size = document.createElement("span");
      size.className = "attach-item-size";
      size.textContent = sizeLabel(file.size);
      const remove = document.createElement("button");
      remove.type = "button";
      remove.textContent = "×";
      remove.dataset.attachRemove = index;
      remove.setAttribute("aria-label", "Remove " + file.name);
      item.append(thumb, name, size, remove);
      return item;
    }));
    list.hidden = files.length === 0;
  }

  function set(zone, files) {
    const input = zone.querySelector("input[type=file]");
    const transfer = new DataTransfer();
    files.forEach(file => transfer.items.add(file));
    input.files = transfer.files;
    kept.set(input, files);
    render(zone, files);
  }

  function add(zone, incoming) {
    const input = zone.querySelector("input[type=file]");
    const files = incoming.map(named);
    if (zone.hasAttribute("data-attach-auto")) {
      set(zone, files);
      zone.classList.add("is-busy");
      input.form.requestSubmit();
      return;
    }
    set(zone, (kept.get(input) || []).concat(files));
  }

  document.addEventListener("change", event => {
    const zone = event.target.matches?.("[data-attach] input[type=file]") && event.target.closest("[data-attach]");
    if (!zone) return;
    const picked = Array.from(event.target.files);
    if (zone.hasAttribute("data-attach-auto")) {
      if (picked.length) add(zone, picked);
    } else {
      set(zone, (kept.get(event.target) || []).concat(picked.map(named)));
    }
  });
  document.addEventListener("paste", event => {
    const files = Array.from(event.clipboardData?.files || []);
    if (!files.length) return;
    const zone = zoneFor(event.target);
    if (!zone) return;
    event.preventDefault();
    add(zone, files);
  });
  document.addEventListener("dragover", event => {
    if (!Array.from(event.dataTransfer?.types || []).includes("Files")) return;
    const zone = zoneFor(event.target);
    if (!zone) return;
    event.preventDefault();
    zone.classList.add("is-over");
  });
  document.addEventListener("dragleave", event => {
    if (!event.relatedTarget) document.querySelectorAll(".attach.is-over").forEach(z => z.classList.remove("is-over"));
  });
  document.addEventListener("drop", event => {
    const files = Array.from(event.dataTransfer?.files || []);
    document.querySelectorAll(".attach.is-over").forEach(z => z.classList.remove("is-over"));
    if (!files.length) return;
    const zone = zoneFor(event.target);
    if (!zone) return;
    event.preventDefault();
    add(zone, files);
  });
  document.addEventListener("click", event => {
    const button = event.target.closest?.("[data-attach-remove]");
    if (!button) return;
    const zone = button.closest("[data-attach]");
    const input = zone.querySelector("input[type=file]");
    set(zone, (kept.get(input) || []).filter((_, index) => index !== Number(button.dataset.attachRemove)));
  });
  document.addEventListener("reset", event => {
    event.target.querySelectorAll?.("[data-attach]").forEach(zone => set(zone, []));
  });
  document.addEventListener("htmx:afterRequest", event => {
    document.querySelectorAll(".attach.is-busy").forEach(zone => zone.classList.remove("is-busy"));
  });
})();

document.addEventListener("input", event => {
  const search = event.target.closest("[data-mcp-search]");
  if (!search) return;
  const picker = search.closest("[data-mcp-picker]");
  const query = search.value.trim().toLowerCase();
  let matches = 0;
  for (const option of picker.querySelectorAll("[data-mcp-option]")) {
    option.hidden = !option.textContent.toLowerCase().includes(query);
    if (!option.hidden) matches++;
  }
  picker.querySelector("[data-mcp-empty]").hidden = matches > 0;
});

document.addEventListener("change", event => {
  const picker = event.target.closest("[data-mcp-picker]");
  if (!picker || !event.target.matches('input[type="checkbox"]')) return;
  const options = [...picker.querySelectorAll('input[type="checkbox"]')];
  picker.querySelector("[data-mcp-count]").textContent =
    `${options.filter(option => option.checked).length} / ${options.length} allowed`;
});

document.addEventListener("keydown", event => {
  if (event.key === "Enter" && event.target.matches("[data-mcp-search]")) event.preventDefault();
});

const aboutAvatar = document.querySelector(".about-avatar img");
if (aboutAvatar) {
  aboutAvatar.addEventListener("load", () => aboutAvatar.classList.add("is-loaded"));
  if (aboutAvatar.complete && aboutAvatar.naturalWidth) aboutAvatar.classList.add("is-loaded");
}

// A merge the queue could not do shows the merge problem panel in
// #merge-problem (uncommitted changes the hook would not save, a conflict
// the agent could not settle, a failing check). When it arrives by polling
// (partials/merge_state.html), bring it into view and to the keyboard once,
// so the failure is not missed when the panel lands off screen.
for (const shown of document.querySelectorAll("#merge-problem .merge-problem")) shown.dataset.shown = "1";
document.body.addEventListener("htmx:afterSwap", () => {
  const panel = document.querySelector("#merge-problem .merge-problem:not([data-shown])");
  if (!panel) return;
  panel.dataset.shown = "1";
  panel.setAttribute("tabindex", "-1");
  panel.scrollIntoView({ behavior: "smooth", block: "center" });
  panel.focus({ preventScroll: true });
});

// A plain form that cannot be undone asks first (`data-confirm`; htmx has hx-confirm). The page's
// Content-Security-Policy runs no inline handlers, so an `onsubmit` in the template would never ask.
document.addEventListener("submit", event => {
  const question = event.target.dataset?.confirm;
  if (question && !window.confirm(question)) event.preventDefault();
});

// Delegation keeps the attention dialog working after its polling refresh.
document.addEventListener("click", event => {
  const open = event.target.closest("[data-attention-open]");
  if (open) open.closest("#attention").querySelector("dialog").showModal();
  const close = event.target.closest("[data-attention-close]");
  if (close) close.closest("dialog").close();
});
document.addEventListener("htmx:beforeSwap", event => {
  if (event.detail.target?.id === "attention" && event.detail.target.querySelector("dialog[open]")) {
    event.detail.shouldSwap = false;
  }
});


// A poll (hx-trigger "every Ns") waits while the tab is hidden: a dashboard
// left open in a background tab must not keep the Mac busy. htmx keeps its
// timers, so the next tick after the tab is shown again brings everything up
// to date. Clicks and form posts are never touched.
document.body.addEventListener("htmx:beforeRequest", event => {
  const trigger = event.detail.elt && event.detail.elt.getAttribute("hx-trigger");
  if (document.hidden && trigger && /\bevery\b/.test(trigger)) event.preventDefault();
});

// A request that fails says so, instead of a button that seems to do nothing:
// a server error, the network, or no answer within 30 seconds.
function failNotice(text) {
  const slot = document.getElementById("flash");
  if (!slot) return;
  slot.replaceChildren();
  const note = document.createElement("p");
  note.className = "flash bad";
  note.setAttribute("role", "alert");
  note.textContent = text;
  slot.append(note);
}
document.body.addEventListener("htmx:responseError", event => {
  const status = event.detail.xhr ? event.detail.xhr.status : 0;
  const trigger = event.detail.elt && event.detail.elt.getAttribute("hx-trigger");
  if (trigger && /\bevery\b/.test(trigger)) return;  // a poll tries again by itself
  failNotice(status === 503
    ? "VibeTrack is restarting. Try again in a few seconds."
    : `That did not work (error ${status}). Try again; if it keeps failing, run "vibetrack status" in a terminal.`);
});
document.body.addEventListener("htmx:sendError", () => {
  failNotice("VibeTrack does not answer. Is the scheduler running? Run \"vibetrack status\" in a terminal.");
  document.querySelector("#flash .flash")?.setAttribute("data-offline", "");
});
// It answers again (a restart ended): the notice above is no longer true.
document.body.addEventListener("htmx:afterRequest", event => {
  if (event.detail.successful) document.querySelector("#flash [data-offline]")?.remove();
});
document.body.addEventListener("htmx:timeout", () => {
  failNotice("No answer after 30 seconds. Reload the page to see the current state.");
});

// Parent task and Depends on: suggest tasks of the chosen project while typing
// (a number, a ref like LAND-12, or part of a title). A field with
// data-multiple holds several refs; the suggestion replaces the one being typed.
(function () {
  for (const input of document.querySelectorAll("input[data-task-lookup]")) {
    const list = document.getElementById(input.getAttribute("aria-controls"));
    const form = input.form;
    const multiple = "multiple" in input.dataset;
    let active = null;
    let timer;
    let serial = 0;

    const caret = () => input.selectionStart ?? input.value.length;
    const tokenStart = () => {
      if (!multiple) return 0;
      const before = input.value.slice(0, caret());
      return Math.max(before.lastIndexOf(","), before.lastIndexOf(";"), before.lastIndexOf(" ")) + 1;
    };
    const options = () => [...list.querySelectorAll("[role=option]")];

    function highlight(option) {
      active?.setAttribute("aria-selected", "false");
      active = option;
      if (option) {
        option.setAttribute("aria-selected", "true");
        input.setAttribute("aria-activedescendant", option.id);
        option.scrollIntoView({ block: "nearest" });
      } else {
        input.removeAttribute("aria-activedescendant");
      }
    }
    function close() {
      clearTimeout(timer);
      serial += 1;
      highlight(null);
      list.hidden = true;
      input.setAttribute("aria-expanded", "false");
    }
    async function search() {
      const project = form?.elements.project_id?.value;
      if (!project) return close();
      const params = new URLSearchParams({ project_id: project, q: input.value.slice(tokenStart(), caret()).trim() });
      if (input.dataset.exclude) params.set("exclude", input.dataset.exclude);
      if ("openOnly" in input.dataset) params.set("open_only", "1");
      const mine = ++serial;
      try {
        const response = await fetch("/partials/task-lookup?" + params);
        if (!response.ok || mine !== serial) return;
        const html = await response.text();
        if (mine !== serial) return;
        list.innerHTML = html;
        options().forEach((option, index) => { option.id = list.id + "-" + index; });
        highlight(null);
        list.hidden = false;
        input.setAttribute("aria-expanded", "true");
      } catch (error) {
        close();
      }
    }
    function choose(option) {
      const start = tokenStart();
      const rest = input.value.slice(caret()).replace(/^[\s,;]+/, "");
      const ref = option.dataset.ref + (multiple ? ", " : "");
      input.value = input.value.slice(0, start) + ref + rest;
      close();
      input.focus();
      input.setSelectionRange(start + ref.length, start + ref.length);
    }

    input.addEventListener("focus", () => { if (list.hidden) search(); });
    input.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(search, 120); });
    list.addEventListener("mousedown", event => event.preventDefault());
    list.addEventListener("click", event => {
      const option = event.target.closest("[role=option]");
      if (option) choose(option);
    });
    input.addEventListener("blur", close);
    form?.elements.project_id?.addEventListener("change", close);
    input.addEventListener("keydown", event => {
      const shown = options();
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        if (list.hidden) return search();
        if (!shown.length) return;
        const step = event.key === "ArrowDown" ? 1 : -1;
        const start = active ? shown.indexOf(active) : step > 0 ? -1 : shown.length;
        highlight(shown[Math.max(0, Math.min(shown.length - 1, start + step))]);
      } else if (!list.hidden && event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        close();
      } else if (!list.hidden && event.key === "Enter" && active) {
        event.preventDefault();
        choose(active);
      }
    });
  }
})();

// Connections: choosing the service fills in its public address, unless a company's own host is typed.
document.addEventListener("change", event => {
  if (event.target.id !== "conn-kind") return;
  const host = document.querySelector("#conn-host");
  const known = { github: "github.com", gitlab: "gitlab.com" };
  if (host && (!host.value.trim() || Object.values(known).includes(host.value.trim().toLowerCase()))) {
    host.value = known[event.target.value] || host.value;
  }
});

// Claude Code was installed or signed in from the banner (claude_banner.html):
// the banner is gone, and the page is loaded again to show what it now can.
document.addEventListener("htmx:load", event => {
  const root = event.detail.elt;
  if (root.matches?.("[data-reload-page]") || root.querySelector?.("[data-reload-page]")) location.reload();
});

// Connections: projects picked as stickers through a lookup. The checkboxes stay the form's fields (and the whole
// control without scripts); this only shows the checked ones as stickers and finds the others by name.
function initProjectPicker(root) {
  if (root.classList.contains("is-live")) return;
  const boxes = [...root.querySelectorAll('.picker-source input[type="checkbox"]')];
  const box = root.querySelector(".picker-box");
  if (!boxes.length || !box) return;
  const chips = root.querySelector(".picker-chips");
  const input = root.querySelector(".picker-input");
  const list = root.querySelector(".picker-list");
  const nameOf = check => check.closest("label").textContent.trim();
  let active = -1;

  function renderChips() {
    chips.replaceChildren(...boxes.filter(check => check.checked).map(check => {
      const chip = document.createElement("li");
      chip.className = "picker-chip";
      chip.textContent = nameOf(check);
      const remove = document.createElement("button");
      remove.type = "button";
      remove.textContent = "×";
      remove.setAttribute("aria-label", "Remove " + nameOf(check));
      remove.addEventListener("click", () => {
        check.checked = false;
        check.dispatchEvent(new Event("change", { bubbles: true }));
        renderChips();
        input.focus({ preventScroll: true });
      });
      chip.append(remove);
      return chip;
    }));
  }
  const matches = () => {
    const q = input.value.trim().toLowerCase();
    return boxes.filter(check => !check.checked
      && (nameOf(check).toLowerCase().includes(q) || (check.dataset.key || "").toLowerCase().includes(q)));
  };
  function close() {
    list.hidden = true;
    active = -1;
    input.setAttribute("aria-expanded", "false");
    input.removeAttribute("aria-activedescendant");
  }
  function open() {
    const found = matches();
    list.replaceChildren(...found.map((check, index) => {
      const option = document.createElement("div");
      option.className = "lookup-option";
      option.setAttribute("role", "option");
      option.id = list.id + "-" + index;
      option.setAttribute("aria-selected", String(index === active));
      option.textContent = nameOf(check);
      option.addEventListener("mousedown", event => event.preventDefault());
      option.addEventListener("click", () => choose(check));
      return option;
    }));
    if (!found.length) {
      const empty = document.createElement("p");
      empty.className = "lookup-empty";
      empty.textContent = boxes.every(check => check.checked) ? "Every project is chosen." : "No project matches.";
      list.append(empty);
    }
    list.hidden = false;
    const roomBelow = window.innerHeight - box.getBoundingClientRect().bottom;
    list.classList.toggle("is-above", roomBelow < Math.min(list.scrollHeight, 240)
      && box.getBoundingClientRect().top > roomBelow);
    input.setAttribute("aria-expanded", "true");
    if (active >= 0 && found[active]) input.setAttribute("aria-activedescendant", list.id + "-" + active);
    return found;
  }
  function choose(check) {
    check.checked = true;
    check.dispatchEvent(new Event("change", { bubbles: true }));
    input.value = "";
    active = -1;
    renderChips();
    open();
    input.focus({ preventScroll: true });
  }
  input.addEventListener("focus", open);
  input.addEventListener("input", () => { active = 0; open(); });
  input.addEventListener("blur", close);
  input.addEventListener("keydown", event => {
    const found = matches();
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      active = Math.max(0, Math.min(found.length - 1, active + (event.key === "ArrowDown" ? 1 : -1)));
      open();
    } else if (event.key === "Enter") {
      event.preventDefault();  // never submits the form from here
      if (found[Math.max(active, 0)] && !list.hidden) choose(found[Math.max(active, 0)]);
    } else if (event.key === "Escape" && !list.hidden) {
      event.preventDefault();
      event.stopPropagation();
      close();
    } else if (event.key === "Backspace" && !input.value) {
      const last = boxes.filter(check => check.checked).pop();
      if (last) {
        last.checked = false;
        last.dispatchEvent(new Event("change", { bubbles: true }));
        renderChips();
        open();
      }
    }
  });
  box.addEventListener("click", event => { if (event.target === box) input.focus(); });
  box.hidden = false;
  root.classList.add("is-live");
  renderChips();
}
document.querySelectorAll("[data-project-picker]").forEach(initProjectPicker);

// Connections: a pasted `ssh` command or connection string fills the fields of its form. The server takes it
// apart (connstrings.py); a password in it is never sent back, only whether there was one.
(function () {
  const token = () => document.querySelector('meta[name="vt-token"]')?.content || "";
  const SSH = { address: "address", port: "port", key: "key", tunnels: "tunnels" };
  const DSN = { kind: "kind", host: "host", port: "port", database: "database", user: "user" };

  function set(form, name, value) {
    const field = form.elements[name];
    if (!field || value === null || value === undefined || value === "") return;
    field.value = Array.isArray(value) ? value.join(", ") : value;
    field.dispatchEvent(new Event("input", { bubbles: true }));
  }
  async function parse(input) {
    const text = input.value.trim();
    const status = input.closest(".merge-field").querySelector("[data-parse-status]");
    if (!text) return;
    if (!status.dataset.hint) status.dataset.hint = status.textContent;
    const what = input.dataset.parse;
    const body = new URLSearchParams({ what, text });
    let found;
    try {
      const response = await fetch("/connections/parse", {
        method: "POST", body, headers: { "x-vt-token": token() },
      });
      if (!response.ok) throw new Error("status " + response.status);
      found = await response.json();
    } catch (error) {
      status.classList.remove("is-ok");
      status.classList.add("is-bad");
      status.textContent = "Could not take this apart. Fill in the fields below, or try again.";
      return;
    }
    if (input.value.trim() !== text) return;  // typed on meanwhile: this answer is for the old text
    status.classList.toggle("is-ok", found.ok);
    status.classList.toggle("is-bad", !found.ok);
    if (!found.ok) {
      status.textContent = found.error;
      return;
    }
    const form = input.form;
    const notes = [];
    if (what === "ssh") {
      const here = form.querySelector('input[name="source"][value="here"]');
      if (here) {
        here.checked = true;
        here.dispatchEvent(new Event("change", { bubbles: true }));
      }
      for (const [key, name] of Object.entries(SSH)) set(form, name, found[key]);
      if (found.key && !found.key_known) notes.push(`the key ${found.key} is not in ~/.ssh`);
      if (found.ignored.length) notes.push("not kept: " + found.ignored.join(", "));
      if (!form.elements.name.value) form.elements.name.value = found.host;
      status.textContent = "Taken apart: " + [found.address, found.port && "port " + found.port, found.key && "key " + found.key,
        found.tunnels.length && "tunnel " + found.tunnels.join(", ")].filter(Boolean).join(" · ")
        + (notes.length ? ". " + notes.join("; ") : "") + ".";
    } else {
      for (const [key, name] of Object.entries(DSN)) set(form, name, found[key]);
      if (!form.elements.name.value) form.elements.name.value = found.database || found.host;
      status.textContent = "Taken apart: " + [found.kind, found.host && found.host + (found.port ? ":" + found.port : ""),
        found.database, found.user && "user " + found.user].filter(Boolean).join(" · ")
        + (found.has_password ? ". Check uses the password; Save keeps it in this Mac's Keychain." : ".");
    }
  }
  document.addEventListener("paste", event => {
    if (event.target.matches?.("input[data-parse]")) setTimeout(() => parse(event.target), 0);
  });
  document.addEventListener("change", event => {
    if (event.target.matches?.("input[data-parse]")) parse(event.target);
  });
})();

// Connections: the list's filter survives a reload and the list's own updates.
(function () {
  const KEY = "vt-conn-show";
  const pick = value => {
    const radio = document.querySelector(`input[name="conn-show"][value="${CSS.escape(value || "")}"]`);
    if (radio) radio.checked = true;
  };
  document.addEventListener("change", event => {
    if (event.target.name === "conn-show") sessionStorage.setItem(KEY, event.target.value);
  });
  const fromUrl = new URLSearchParams(location.search).get("show");
  if (fromUrl) sessionStorage.setItem(KEY, fromUrl);
  pick(sessionStorage.getItem(KEY));
  document.addEventListener("htmx:load", event => {
    if (event.detail.elt.id === "connections-list") pick(sessionStorage.getItem(KEY));
  });
})();

// A connection check belongs to a particular revision of its form. Editing while a request is in flight must
// not let its old result certify the new settings. Search text in the project picker is not a form setting.
(function () {
  const revisions = new WeakMap();
  const requests = new WeakMap();
  function status(form, state, title, detail) {
    const slot = form.querySelector('[data-connection-result]');
    const result = document.createElement('div');
    result.className = 'conn-probe';
    result.dataset.probeState = state;
    result.setAttribute('role', 'status');
    const icon = document.createElement('span');
    icon.className = 'conn-probe-icon';
    icon.setAttribute('aria-hidden', 'true');
    icon.textContent = state === 'loading' ? '↻' : state === 'bad' ? '!' : '·';
    const copy = document.createElement('div');
    copy.className = 'conn-probe-copy';
    const heading = document.createElement('strong');
    heading.textContent = title;
    const message = document.createElement('p');
    message.textContent = detail;
    copy.append(heading, message);
    result.append(icon, copy);
    slot.replaceChildren(result);
  }
  function label(form, text) { form.querySelector('[data-check-label]').textContent = text; }
  function changed(event) {
    const form = event.target.closest('[data-connection-form]');
    if (!form || !event.target.name) return;
    revisions.set(form, (revisions.get(form) || 0) + 1);
    const state = form.querySelector('[data-probe-state]')?.dataset.probeState;
    if (state && state !== 'idle') {
      status(form, 'idle', 'Settings changed', 'Check again to test the updated settings.');
      if (!form.querySelector('.conn-test').hasAttribute('aria-busy')) label(form, 'Check connection');
    }
  }
  document.addEventListener('input', changed);
  document.addEventListener('change', changed);
  document.addEventListener('htmx:beforeRequest', event => {
    const button = event.detail.elt;
    if (!button?.matches('[data-connection-check]')) return;
    const form = button.form;
    requests.set(event.detail.xhr, { form, revision: revisions.get(form) || 0 });
    form.querySelector('.conn-test').setAttribute('aria-busy', 'true');
    status(form, 'loading', 'Checking connection…', 'Testing these settings. Nothing is being saved.');
    label(form, 'Checking…');
  });
  document.addEventListener('htmx:beforeSwap', event => {
    const request = requests.get(event.detail.xhr);
    if (request && request.revision !== (revisions.get(request.form) || 0)) {
      event.detail.shouldSwap = false;
      status(request.form, 'idle', 'Settings changed', 'Check again to test the updated settings.');
    }
  });
  document.addEventListener('htmx:afterRequest', event => {
    const request = requests.get(event.detail.xhr);
    if (!request) return;
    const form = request.form;
    form.querySelector('.conn-test').removeAttribute('aria-busy');
    if (!event.detail.successful) {
      status(form, 'bad', 'Check could not finish', 'No result was received. Try checking again.');
    }
    const state = form.querySelector('[data-probe-state]')?.dataset.probeState;
    label(form, state === 'idle' ? 'Check connection' : 'Check again');
    requests.delete(event.detail.xhr);
  });
})();
