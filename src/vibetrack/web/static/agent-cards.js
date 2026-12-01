"use strict";

const closeDelay = 180;
const panelGap = 4;
const viewportInset = 12;

for (const details of document.querySelectorAll(".acard-details")) {
  const trigger = details.querySelector(".acard-details-trigger");
  const panel = details.querySelector(".acard-detail-body");
  if (typeof panel.showPopover !== "function") continue;

  let hoverOpened = false;
  let closeTimer;
  const isOpen = () => panel.matches(":popover-open");
  const cancelClose = () => clearTimeout(closeTimer);

  function positionPanel() {
    const rect = trigger.getBoundingClientRect();
    const viewportHeight = document.documentElement.clientHeight;
    const top = Math.max(viewportInset, rect.bottom + panelGap);
    const bottom = Math.min(viewportHeight - viewportInset, rect.top - panelGap);
    const below = Math.max(0, viewportHeight - viewportInset - top);
    const above = Math.max(0, bottom - viewportInset);
    const contentHeight = panel.scrollHeight + panel.offsetHeight - panel.clientHeight;
    const showAbove = contentHeight > below && above > below;

    const rightEdge = document.documentElement.clientWidth - panel.offsetWidth - viewportInset;
    // The trigger sits at the right end of the card footer: the panel hangs from its right edge.
    panel.style.left = `${Math.max(viewportInset, Math.min(rect.right - panel.offsetWidth, rightEdge))}px`;
    panel.style.top = showAbove ? "auto" : `${top}px`;
    panel.style.bottom = showAbove ? `${viewportHeight - bottom}px` : "auto";
    panel.style.setProperty("--details-space", `${showAbove ? above : below}px`);
  }

  function scheduleClose() {
    if (!hoverOpened) return;
    cancelClose();
    closeTimer = setTimeout(() => {
      if (isOpen() && !panel.contains(document.activeElement)) panel.hidePopover();
    }, closeDelay);
  }

  trigger.addEventListener("pointerenter", event => {
    if (event.pointerType !== "mouse") return;
    cancelClose();
    if (isOpen()) return;
    hoverOpened = true;
    panel.showPopover({ source: trigger });
    positionPanel();
  });
  for (const element of [trigger, panel]) {
    element.addEventListener("pointerleave", event => {
      if (event.pointerType === "mouse") scheduleClose();
    });
  }
  panel.addEventListener("pointerenter", cancelClose);
  panel.addEventListener("focusout", () => {
    if (!trigger.matches(":hover") && !panel.matches(":hover")) scheduleClose();
  });

  trigger.addEventListener("click", event => {
    if (hoverOpened && isOpen() && event.pointerType === "mouse") event.preventDefault();
  });
  panel.addEventListener("toggle", () => {
    if (isOpen()) {
      positionPanel();
    } else {
      hoverOpened = false;
      cancelClose();
    }
  });

  window.addEventListener("resize", () => { if (isOpen()) positionPanel(); });
  window.addEventListener("scroll", () => { if (isOpen()) positionPanel(); }, { passive: true });
}
