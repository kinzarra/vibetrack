// Agent form: role stickers, rule snippets and the model chips.
// Every field still works without this script; it only saves typing.
(function () {
  "use strict";
  const form = document.querySelector(".agent-editor form.task-editor-form");
  if (!form) return;

  // Keep the number field as the submitted value and the no-script fallback.
  const parallel = form.querySelector("#a-parallel");
  const presets = form.querySelector(".agent-parallel-presets");
  if (parallel && presets) {
    presets.hidden = false;
    const syncParallel = () => presets.querySelectorAll("button").forEach(button => {
      button.setAttribute("aria-pressed", String(button.dataset.parallel === parallel.value));
    });
    presets.addEventListener("click", event => {
      const button = event.target.closest("[data-parallel]");
      if (!button) return;
      parallel.value = button.dataset.parallel;
      parallel.dispatchEvent(new Event("input", { bubbles: true }));
      parallel.dispatchEvent(new Event("change", { bubbles: true }));
    });
    parallel.addEventListener("input", syncParallel);
    parallel.addEventListener("change", syncParallel);
    syncParallel();
  }

  // Enhance the native select; it still owns form submission and works without JS.
  const recipient = form.querySelector("#a-escalate");
  if (recipient) {
    const wrapper = document.createElement("div");
    wrapper.className = "agent-recipient";
    recipient.before(wrapper);
    wrapper.append(recipient);
    const trigger = document.createElement("button");
    trigger.type = "button";
    trigger.id = "a-escalate-trigger";
    trigger.className = "agent-recipient-trigger";
    trigger.setAttribute("role", "combobox");
    trigger.setAttribute("aria-haspopup", "listbox");
    trigger.setAttribute("aria-expanded", "false");
    trigger.setAttribute("aria-controls", "a-escalate-options");
    trigger.setAttribute("aria-describedby", recipient.getAttribute("aria-describedby"));
    if (recipient.hasAttribute("aria-invalid")) trigger.setAttribute("aria-invalid", "true");
    const label = form.querySelector('label[for="a-escalate"]');
    if (label) {
      label.id = "a-escalate-label";
      label.htmlFor = trigger.id;
      trigger.setAttribute("aria-labelledby", label.id + " a-escalate-value");
    }
    const value = document.createElement("span");
    value.id = "a-escalate-value";
    trigger.append(value);
    const list = document.createElement("div");
    list.id = "a-escalate-options";
    list.className = "agent-recipient-options";
    list.setAttribute("role", "listbox");
    list.setAttribute("aria-label", "When blocked, tell");
    list.hidden = true;
    const options = Array.from(recipient.options);
    let active = recipient.selectedIndex;
    const items = options.map((option, index) => {
      const item = document.createElement("div");
      item.id = "a-escalate-option-" + index;
      item.className = "agent-recipient-option";
      item.setAttribute("role", "option");
      item.textContent = option.textContent;
      item.addEventListener("click", () => {
        recipient.selectedIndex = index;
        recipient.dispatchEvent(new Event("change", { bubbles: true }));
        close();
        trigger.focus();
      });
      list.append(item);
      return item;
    });
    function syncRecipient() {
      value.textContent = options[recipient.selectedIndex].textContent;
      items.forEach((item, index) => item.setAttribute("aria-selected", String(index === recipient.selectedIndex)));
    }
    function highlight(index) {
      active = Math.max(0, Math.min(items.length - 1, index));
      items.forEach((item, i) => item.classList.toggle("is-active", i === active));
      trigger.setAttribute("aria-activedescendant", items[active].id);
      items[active].scrollIntoView({ block: "nearest" });
    }
    function open() {
      list.hidden = false;
      wrapper.classList.toggle("opens-up", innerHeight - trigger.getBoundingClientRect().bottom < 280 && trigger.getBoundingClientRect().top > 280);
      trigger.setAttribute("aria-expanded", "true");
      highlight(recipient.selectedIndex);
    }
    function close() {
      list.hidden = true;
      trigger.setAttribute("aria-expanded", "false");
      trigger.removeAttribute("aria-activedescendant");
    }
    trigger.addEventListener("click", () => list.hidden ? open() : close());
    let search = "";
    let searchTime = 0;
    trigger.addEventListener("keydown", event => {
      if (event.key === "Tab") { close(); return; }
      if (event.key === "Escape") { event.preventDefault(); close(); return; }
      if (["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) {
        event.preventDefault();
        if (list.hidden) open();
        else highlight(event.key === "Home" ? 0 : event.key === "End" ? items.length - 1 : active + (event.key === "ArrowDown" ? 1 : -1));
      } else if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        if (list.hidden) open();
        else items[active].click();
      } else if (event.key.length === 1 && !event.ctrlKey && !event.metaKey && !event.altKey) {
        event.preventDefault();
        const now = Date.now();
        search = (now - searchTime < 700 ? search : "") + event.key.toLowerCase();
        searchTime = now;
        if (list.hidden) open();
        const match = options.findIndex(option => option.textContent.trim().toLowerCase().startsWith(search));
        if (match >= 0) highlight(match);
      }
    });
    document.addEventListener("pointerdown", event => { if (!wrapper.contains(event.target)) close(); });
    wrapper.addEventListener("focusout", event => { if (!wrapper.contains(event.relatedTarget)) close(); });
    recipient.addEventListener("change", syncRecipient);
    wrapper.append(trigger, list);
    recipient.hidden = true;
    syncRecipient();
  }

  // ---- role: the stickers fill the single role field
  const role = form.querySelector("#a-role");
  const roleChips = form.querySelector(".agent-role-chips");
  function syncRoles() {
    if (!role || !roleChips) return;
    const value = role.value.trim();
    let custom = roleChips.querySelector(".sticker.is-custom");
    const known = Array.from(roleChips.querySelectorAll(".sticker:not(.is-custom)"));
    const matches = known.some(b => b.dataset.role === value);
    if (value && !matches) {
      if (!custom) {
        custom = document.createElement("button");
        custom.type = "button";
        custom.className = "sticker is-custom";
        roleChips.appendChild(custom);
      }
      custom.dataset.role = value;
      custom.textContent = value;
    } else if (custom) {
      custom.remove();
    }
    roleChips.querySelectorAll(".sticker").forEach(b => {
      b.setAttribute("aria-pressed", String(b.dataset.role === value && value !== ""));
    });
  }
  if (role && roleChips) {
    roleChips.addEventListener("click", event => {
      const chip = event.target.closest(".sticker");
      if (!chip) return;
      role.value = chip.getAttribute("aria-pressed") === "true" ? "" : chip.dataset.role;
      syncRoles();
    });
    role.addEventListener("input", () => {
      // keep the custom sticker while typing, without rebuilding on each key
      const value = role.value.trim();
      roleChips.querySelectorAll(".sticker").forEach(b => {
        b.setAttribute("aria-pressed", String(b.dataset.role === value && value !== ""));
      });
    });
    role.addEventListener("change", syncRoles);
  }

  // ---- rule snippets: append a line to the rules, never twice
  const rules = form.querySelector("#a-instructions");
  const snippets = form.querySelectorAll("[data-rule]");
  function lines() {
    return rules.value.split(/\r?\n/).map(l => l.trim());
  }
  function syncRules() {
    const present = new Set(lines());
    snippets.forEach(b => b.setAttribute("aria-pressed", String(present.has(b.dataset.rule))));
  }
  if (rules && snippets.length) {
    snippets.forEach(b => b.addEventListener("click", () => {
      const text = b.dataset.rule;
      if (!lines().includes(text)) {
        const current = rules.value.replace(/\s+$/, "");
        rules.value = current ? current + "\n" + text : text;
        rules.dispatchEvent(new Event("input", { bubbles: true }));
      }
      syncRules();
    }));
    rules.addEventListener("input", syncRules);
    syncRules();
  }

  // ---- model: a chip sets the model; "Other…" shows the field for an ID
  const model = form.querySelector("#a-model");
  form.querySelectorAll('input[name="model_pick"]').forEach(radio => {
    radio.addEventListener("change", () => {
      if (!model || !radio.checked) return;
      if (radio.value === "other") {
        model.focus();
      } else {
        model.value = radio.value;
      }
    });
  });

  // ---- look: the preview follows the name, the color and the icon
  const preview = form.querySelector("[data-look-preview]");
  const picks = form.querySelector("[data-icon-picks]");
  const letterTile = form.querySelector("[data-look-initial]");
  const nameInput = form.querySelector("#a-name");
  function setTag(el, color) {
    el.className = el.className.replace(/\btag-\d+\b/g, "").trim() + " tag-" + color;
  }
  function syncLook() {
    if (!preview) return;
    const initial = ((nameInput && nameInput.value.trim()) || "?").charAt(0).toUpperCase();
    if (letterTile) letterTile.textContent = initial;
    const color = form.querySelector('input[name="color"]:checked');
    if (color) {
      setTag(preview, color.value);
      if (picks) setTag(picks, color.value);
    }
    const icon = form.querySelector('input[name="icon"]:checked');
    const svg = icon && icon.value ? icon.nextElementSibling.querySelector("svg") : null;
    preview.classList.toggle("has-icon", Boolean(svg));
    preview.replaceChildren(svg ? svg.cloneNode(true) : document.createTextNode(initial));
  }
  if (preview) {
    form.querySelectorAll('input[name="color"], input[name="icon"]').forEach(radio => {
      radio.addEventListener("change", syncLook);
    });
    if (nameInput) nameInput.addEventListener("input", syncLook);
  }
})();
