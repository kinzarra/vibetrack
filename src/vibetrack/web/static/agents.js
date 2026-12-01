// Agent form: role stickers, rule snippets and the model chips.
// Every field still works without this script; it only saves typing.
(function () {
  "use strict";
  const form = document.querySelector(".agent-editor form.task-editor-form");
  if (!form) return;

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
