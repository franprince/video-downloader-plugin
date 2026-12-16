// Shared keyboard-accessible quality menu controller for popup video cards.

export function createMenuController({ doc = typeof document !== "undefined" ? document : null } = {}) {
  let openKey = null;
  let openActiveIndex = -1;
  let nextId = 0;
  let outsidePointerDown = false;
  let deferredFocusClose = false;
  let pointerCleanupTimer = null;
  const menus = new Map(); // item key -> { caret, menu, menuId, lastOpen }

  function clearPointerCleanupTimer() {
    if (pointerCleanupTimer !== null) {
      clearTimeout(pointerCleanupTimer);
      pointerCleanupTimer = null;
    }
  }

  function clearDeferredClose() {
    deferredFocusClose = false;
    clearPointerCleanupTimer();
  }

  function resetPointerState() {
    outsidePointerDown = false;
    clearDeferredClose();
  }

  function schedulePointerCleanup() {
    if (!outsidePointerDown) return;
    clearPointerCleanupTimer();
    pointerCleanupTimer = setTimeout(() => {
      pointerCleanupTimer = null;
      const shouldClose = deferredFocusClose;
      outsidePointerDown = false;
      deferredFocusClose = false;
      if (shouldClose && openKey !== null) {
        close();
      }
    }, 0);
  }

  function getItems(menu) {
    return Array.from(menu.querySelectorAll('[role="menuitem"]'));
  }

  function clampActiveIndex(index, length) {
    if (length <= 0) return -1;
    if (!Number.isInteger(index) || index < 0) return 0;
    return Math.min(index, length - 1);
  }

  function setActiveIndex(items, activeIndex) {
    for (let i = 0; i < items.length; i++) {
      items[i].setAttribute("tabindex", i === activeIndex ? "0" : "-1");
    }
  }

  function focusItem(items, index, { preventScroll = false } = {}) {
    openActiveIndex = index;
    setActiveIndex(items, index);
    if (preventScroll) items[index].focus({ preventScroll: true });
    else items[index].focus();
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
    resetPointerState();
    if (openKey === null) return;
    const key = openKey;
    const entry = menus.get(key);
    openKey = null;
    openActiveIndex = -1;
    if (entry) {
      applyState(key);
      if (restoreFocus) entry.caret.focus();
    }
  }

  function dismissOnEscape(e) {
    e.preventDefault();
    e.stopPropagation();
    close({ restoreFocus: true });
  }

  function scrollMenuIntoView(menu) {
    if (typeof menu.scrollIntoView !== "function") return false;
    const prefersReducedMotion = Boolean(
      doc?.defaultView?.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches,
    );
    menu.scrollIntoView({
      block: "nearest",
      inline: "nearest",
      behavior: prefersReducedMotion ? "auto" : "smooth",
    });
    return true;
  }

  function open(key, { focusIndex = null } = {}) {
    const entry = menus.get(key);
    if (!entry || entry.caret.getAttribute("disabled") !== null) return;
    if (openKey !== null && openKey !== key) close();
    resetPointerState();
    openKey = key;
    applyState(key);
    const scrolled = scrollMenuIntoView(entry.menu);
    const items = getItems(entry.menu);
    if (items.length === 0) {
      openActiveIndex = -1;
      return;
    }
    if (focusIndex !== null) {
      const targetIndex = ((focusIndex % items.length) + items.length) % items.length;
      focusItem(items, targetIndex, { preventScroll: scrolled });
    } else {
      openActiveIndex = 0;
      setActiveIndex(items, 0);
    }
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
      if (items.length > 0) {
        openActiveIndex = clampActiveIndex(openActiveIndex, items.length);
        setActiveIndex(items, openActiveIndex);
      } else {
        openActiveIndex = -1;
      }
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
          if (openKey === key) dismissOnEscape(e);
          break;
      }
    });

    menu.addEventListener("click", (e) => {
      e.stopPropagation();
    });

    menu.addEventListener("focusin", (e) => {
      if (openKey !== key) return;
      const items = getItems(menu);
      const index = items.indexOf(e.target);
      if (index >= 0 && (index !== openActiveIndex || items[index].getAttribute("tabindex") !== "0")) {
        openActiveIndex = index;
        setActiveIndex(items, index);
      }
    });

    menu.addEventListener("keydown", (e) => {
      const items = getItems(menu);
      if (items.length === 0) return;
      const currentIndex = items.indexOf(e.target);

      let targetIndex = null;
      switch (e.key) {
        case "ArrowDown":
        case "ArrowRight":
          targetIndex = currentIndex >= 0 ? (currentIndex + 1) % items.length : 0;
          break;
        case "ArrowUp":
        case "ArrowLeft":
          targetIndex = currentIndex >= 0 ? (currentIndex - 1 + items.length) % items.length : items.length - 1;
          break;
        case "Home":
          targetIndex = 0;
          break;
        case "End":
          targetIndex = items.length - 1;
          break;
        case "Escape":
          dismissOnEscape(e);
          return;
        case "Tab":
          // Move focus back to the visible trigger before hiding the menu so native
          // Tab / Shift+Tab navigation continues in natural DOM order instead of BODY.
          close({ restoreFocus: true });
          return;
      }

      if (targetIndex !== null) {
        e.preventDefault();
        focusItem(items, targetIndex);
      }
    });

    return { caret, menu, menuId };
  }

  function syncActiveItem(key, itemEl) {
    if (openKey !== key || !itemEl) return false;
    const entry = menus.get(key);
    if (!entry) return false;
    const items = getItems(entry.menu);
    const index = items.indexOf(itemEl);
    if (index < 0) return false;
    openActiveIndex = index;
    setActiveIndex(items, index);
    return true;
  }

  function focusActiveItem(key) {
    if (openKey !== key) return false;
    const entry = menus.get(key);
    if (!entry) return false;
    const items = getItems(entry.menu);
    if (items.length === 0) return false;
    const index = clampActiveIndex(openActiveIndex, items.length);
    const target = items[index];
    if (!target || target.getAttribute("disabled") !== null) return false;
    focusItem(items, index);
    return true;
  }

  function unregister(key) {
    if (openKey === key) {
      openKey = null;
      openActiveIndex = -1;
      resetPointerState();
    }
    menus.delete(key);
  }

  function isOpen(key) {
    return openKey === key;
  }

  function isTargetInsideEntry(entry, target) {
    return Boolean(entry && target && (entry.caret.contains?.(target) || entry.menu.contains?.(target)));
  }

  if (doc) {
    doc.addEventListener("pointerdown", (e) => {
      if (openKey !== null && !isTargetInsideEntry(menus.get(openKey), e?.target)) {
        outsidePointerDown = true;
        clearDeferredClose();
      } else {
        resetPointerState();
      }
    }, true);

    doc.addEventListener("pointerup", schedulePointerCleanup, true);
    doc.addEventListener("pointercancel", schedulePointerCleanup, true);

    doc.addEventListener("click", (e) => {
      if (openKey === null) return;
      if (isTargetInsideEntry(menus.get(openKey), e?.target)) return;
      close();
    });

    doc.addEventListener("focusin", (e) => {
      if (openKey === null) return;
      if (isTargetInsideEntry(menus.get(openKey), e?.target)) return;
      if (outsidePointerDown) {
        deferredFocusClose = true;
        return;
      }
      close();
    });

    doc.addEventListener("keydown", () => {
      outsidePointerDown = false;
    }, true);

    doc.addEventListener("keydown", (e) => {
      if (e?.key !== "Escape" || openKey === null) return;
      const focusInside = isTargetInsideEntry(menus.get(openKey), e.target);
      e.preventDefault?.();
      e.stopPropagation?.();
      close({ restoreFocus: focusInside });
    });

    doc.defaultView?.addEventListener?.("blur", () => {
      outsidePointerDown = false;
    });
  }

  return { attach, syncActiveItem, focusActiveItem, open, close, toggle, unregister, isOpen };
}
