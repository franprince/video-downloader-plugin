// Shared keyboard-accessible quality menu controller for popup video cards.

export function createMenuController({ doc = typeof document !== "undefined" ? document : null } = {}) {
  let openKey = null;
  let nextId = 0;
  const menus = new Map(); // item key -> { caret, menu, menuId, lastOpen }

  function getItems(menu) {
    return Array.from(menu.querySelectorAll('[role="menuitem"]'));
  }

  function setActiveIndex(items, activeIndex) {
    for (let i = 0; i < items.length; i++) {
      items[i].setAttribute("tabindex", i === activeIndex ? "0" : "-1");
    }
  }

  function applyState(key) {
    const entry = menus.get(key);
    if (!entry) return;
    const isOpen = openKey === key;
    const expectedHidden = !isOpen;
    const expectedExpanded = String(isOpen);
    if (
      entry.lastOpen === isOpen &&
      entry.menu.hidden === expectedHidden &&
      entry.caret.getAttribute("aria-expanded") === expectedExpanded
    ) {
      return;
    }
    entry.lastOpen = isOpen;
    entry.menu.hidden = expectedHidden;
    entry.caret.setAttribute("aria-expanded", expectedExpanded);
    if (!isOpen) {
      setActiveIndex(getItems(entry.menu), -1);
    }
  }

  function close({ restoreFocus = false } = {}) {
    if (openKey === null) return;
    const key = openKey;
    const entry = menus.get(key);
    openKey = null;
    if (entry) {
      applyState(key);
      if (restoreFocus) entry.caret.focus();
    }
  }

  function scrollMenuIntoView(menu) {
    if (typeof menu.scrollIntoView !== "function") return;
    const prefersReducedMotion = Boolean(
      doc?.defaultView?.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches,
    );
    menu.scrollIntoView({
      block: "nearest",
      inline: "nearest",
      behavior: prefersReducedMotion ? "auto" : "smooth",
    });
  }

  function open(key, { focusIndex = null } = {}) {
    const entry = menus.get(key);
    if (!entry || entry.caret.getAttribute("disabled") !== null) return;
    if (openKey !== null && openKey !== key) close();
    openKey = key;
    applyState(key);
    scrollMenuIntoView(entry.menu);
    const items = getItems(entry.menu);
    if (items.length === 0) return;
    const targetIndex = focusIndex !== null
      ? ((focusIndex % items.length) + items.length) % items.length
      : 0;
    setActiveIndex(items, targetIndex);
    if (focusIndex !== null) items[targetIndex].focus();
  }

  function toggle(key, { focusIndex = null } = {}) {
    if (openKey === key) close({ restoreFocus: focusIndex !== null });
    else open(key, { focusIndex });
  }

  function attach(key, { caret, menu, label }) {
    const existing = menus.get(key);
    const menuId = existing?.menuId || `quality-menu-${++nextId}`;
    const menuLabel = typeof label === "string" && label.trim() ? label.trim() : "Other qualities";

    menu.id = menuId;
    menu.setAttribute("role", "menu");
    menu.setAttribute("aria-label", menuLabel);

    caret.setAttribute("aria-haspopup", "menu");
    caret.setAttribute("aria-controls", menuId);

    menus.set(key, { caret, menu, menuId, lastOpen: null });
    applyState(key);
    if (openKey === key) {
      const items = getItems(menu);
      if (items.length > 0) setActiveIndex(items, 0);
    }

    caret.addEventListener("click", (e) => {
      e.stopPropagation();
      toggle(key);
    });

    caret.addEventListener("keydown", (e) => {
      switch (e.key) {
        case "Enter":
        case " ":
          e.preventDefault();
          toggle(key, { focusIndex: 0 });
          break;
        case "ArrowDown":
          e.preventDefault();
          open(key, { focusIndex: 0 });
          break;
        case "ArrowUp":
          e.preventDefault();
          open(key, { focusIndex: -1 });
          break;
        case "Escape":
          if (openKey === key) {
            e.preventDefault();
            e.stopPropagation();
            close({ restoreFocus: true });
          }
          break;
      }
    });

    menu.addEventListener("click", (e) => {
      e.stopPropagation();
    });

    menu.addEventListener("keydown", (e) => {
      const items = getItems(menu);
      if (items.length === 0) return;
      const currentIndex = items.indexOf(e.target);

      switch (e.key) {
        case "ArrowDown":
        case "ArrowRight": {
          e.preventDefault();
          const next = currentIndex >= 0 ? (currentIndex + 1) % items.length : 0;
          setActiveIndex(items, next);
          items[next].focus();
          break;
        }
        case "ArrowUp":
        case "ArrowLeft": {
          e.preventDefault();
          const prev = currentIndex >= 0 ? (currentIndex - 1 + items.length) % items.length : items.length - 1;
          setActiveIndex(items, prev);
          items[prev].focus();
          break;
        }
        case "Home":
          e.preventDefault();
          setActiveIndex(items, 0);
          items[0].focus();
          break;
        case "End": {
          e.preventDefault();
          const last = items.length - 1;
          setActiveIndex(items, last);
          items[last].focus();
          break;
        }
        case "Escape":
          e.preventDefault();
          e.stopPropagation();
          close({ restoreFocus: true });
          break;
        case "Tab":
          // Move focus back to the visible trigger before hiding the menu so native
          // Tab / Shift+Tab navigation continues in natural DOM order instead of BODY.
          close({ restoreFocus: true });
          break;
      }
    });

    return { caret, menu, menuId };
  }

  function sync(key) {
    applyState(key);
  }

  function unregister(key) {
    if (openKey === key) openKey = null;
    menus.delete(key);
  }

  function isOpen(key) {
    return openKey === key;
  }

  function getOpenKey() {
    return openKey;
  }

  if (doc) {
    doc.addEventListener("click", (e) => {
      if (openKey === null) return;
      const entry = menus.get(openKey);
      if (entry && (entry.caret.contains?.(e.target) || entry.menu.contains?.(e.target))) return;
      close();
    });
  }

  return { attach, sync, open, close, toggle, unregister, isOpen, getOpenKey };
}
