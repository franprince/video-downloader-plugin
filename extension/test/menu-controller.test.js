import { test } from "node:test";
import assert from "node:assert/strict";
import { createMenuController } from "../popup/menu-controller.js";

function createFakeDoc() {
  const doc = {
    activeElement: null,
    listeners: new Map(),
    addEventListener(type, fn) {
      if (!this.listeners.has(type)) this.listeners.set(type, []);
      this.listeners.get(type).push(fn);
    },
    dispatch(type, props = {}) {
      const event = {
        target: null,
        defaultPrevented: false,
        propagationStopped: false,
        preventDefault() { this.defaultPrevented = true; },
        stopPropagation() { this.propagationStopped = true; },
        ...props,
      };
      for (const fn of this.listeners.get(type) || []) fn(event);
      return event;
    },
  };
  return doc;
}

function createFakeEl(doc, { tag = "button", role = null, children = [] } = {}) {
  const attrs = new Map();
  if (role) attrs.set("role", role);
  const listeners = new Map();
  const writeCounts = { setAttribute: 0 };
  const queryCounts = { menuitem: 0 };
  const focusCalls = [];
  const el = {
    tag,
    id: "",
    hidden: false,
    children,
    writeCounts,
    queryCounts,
    focusCalls,
    setAttribute(name, value) {
      writeCounts.setAttribute++;
      attrs.set(name, String(value));
    },
    getAttribute(name) {
      return attrs.has(name) ? attrs.get(name) : null;
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    dispatch(type, props = {}) {
      const event = {
        target: el,
        defaultPrevented: false,
        propagationStopped: false,
        preventDefault() { this.defaultPrevented = true; },
        stopPropagation() { this.propagationStopped = true; },
        ...props,
      };
      for (const fn of listeners.get(type) || []) fn(event);
      return event;
    },
    focus(...args) {
      doc.activeElement = el;
      focusCalls.push(args.length > 0 ? args[0] : undefined);
    },
    contains(target) {
      return target === el || children.some((c) => c === target || c.contains?.(target));
    },
    querySelectorAll(selector) {
      if (selector === '[role="menuitem"]') {
        queryCounts.menuitem++;
        return children.filter((c) => c.getAttribute("role") === "menuitem");
      }
      return [];
    },
  };
  return el;
}

function setupMenu(controller, doc, key, labels = ["1080p", "720p", "480p"]) {
  const caret = createFakeEl(doc, { tag: "button" });
  const items = labels.map(() => createFakeEl(doc, { tag: "button", role: "menuitem" }));
  const menu = createFakeEl(doc, { tag: "div", role: "menu", children: items });
  controller.attach(key, { caret, menu });
  return { caret, menu, items };
}

test("attach sets ARIA semantics, unique menu id, and hidden closed state", () => {
  const doc = createFakeDoc();
  const controller = createMenuController({ doc });
  const { caret, menu, items } = setupMenu(controller, doc, "video-1");

  assert.ok(menu.id.startsWith("quality-menu-"));
  assert.equal(menu.getAttribute("role"), "menu");
  assert.equal(menu.getAttribute("aria-label"), "Other qualities");
  assert.equal(menu.hidden, true);

  assert.equal(caret.getAttribute("aria-haspopup"), "menu");
  assert.equal(caret.getAttribute("aria-controls"), menu.id);
  assert.equal(caret.getAttribute("aria-expanded"), "false");

  for (const item of items) {
    assert.equal(item.getAttribute("tabindex"), "-1");
  }
});

test("attach applies contextual menu aria-label and falls back to Other qualities when blank", () => {
  const doc = createFakeDoc();
  const controller = createMenuController({ doc });

  const caret1 = createFakeEl(doc, { tag: "button" });
  const menu1 = createFakeEl(doc, { tag: "div", role: "menu", children: [createFakeEl(doc, { tag: "button", role: "menuitem" })] });
  controller.attach("video-1", { caret: caret1, menu: menu1, label: "  Other qualities for Ocean Documentary  " });
  assert.equal(menu1.getAttribute("aria-label"), "Other qualities for Ocean Documentary");

  const caret2 = createFakeEl(doc, { tag: "button" });
  const menu2 = createFakeEl(doc, { tag: "div", role: "menu", children: [createFakeEl(doc, { tag: "button", role: "menuitem" })] });
  controller.attach("video-2", { caret: caret2, menu: menu2, label: "   " });
  assert.equal(menu2.getAttribute("aria-label"), "Other qualities");
});

test("caret Enter, Space, ArrowDown, and ArrowUp open menu with focus and roving tabindex", () => {
  const doc = createFakeDoc();
  const controller = createMenuController({ doc });
  const { caret, menu, items } = setupMenu(controller, doc, "video-1");

  // Enter opens and focuses first item
  let e = caret.dispatch("keydown", { key: "Enter" });
  assert.equal(e.defaultPrevented, true);
  assert.equal(menu.hidden, false);
  assert.equal(caret.getAttribute("aria-expanded"), "true");
  assert.equal(doc.activeElement, items[0]);
  assert.deepEqual(items.map((i) => i.getAttribute("tabindex")), ["0", "-1", "-1"]);

  // Enter again toggles closed and restores focus to caret
  e = caret.dispatch("keydown", { key: "Enter" });
  assert.equal(e.defaultPrevented, true);
  assert.equal(menu.hidden, true);
  assert.equal(caret.getAttribute("aria-expanded"), "false");
  assert.equal(doc.activeElement, caret);

  // Space opens and focuses first item
  e = caret.dispatch("keydown", { key: " " });
  assert.equal(e.defaultPrevented, true);
  assert.equal(menu.hidden, false);
  assert.equal(doc.activeElement, items[0]);

  controller.close();

  // ArrowUp opens and focuses last item
  e = caret.dispatch("keydown", { key: "ArrowUp" });
  assert.equal(e.defaultPrevented, true);
  assert.equal(menu.hidden, false);
  assert.equal(doc.activeElement, items[2]);
  assert.deepEqual(items.map((i) => i.getAttribute("tabindex")), ["-1", "-1", "0"]);

  controller.close();

  // ArrowDown opens and focuses first item
  e = caret.dispatch("keydown", { key: "ArrowDown" });
  assert.equal(e.defaultPrevented, true);
  assert.equal(doc.activeElement, items[0]);
});

test("caret Escape closes an open menu with focus restoration and is ignored when closed", () => {
  const doc = createFakeDoc();
  const controller = createMenuController({ doc });
  const { caret, menu, items } = setupMenu(controller, doc, "video-1");

  // When closed, caret Escape does not prevent default or stop propagation.
  const closedEsc = caret.dispatch("keydown", { key: "Escape" });
  assert.equal(closedEsc.defaultPrevented, false);
  assert.equal(closedEsc.propagationStopped, false);
  assert.equal(menu.hidden, true);
  assert.equal(caret.getAttribute("aria-expanded"), "false");
  assert.equal(controller.isOpen("video-1"), false);

  // When open, caret Escape prevents default, stops propagation, closes menu, and restores focus.
  caret.dispatch("keydown", { key: "ArrowDown" });
  assert.equal(menu.hidden, false);
  assert.equal(doc.activeElement, items[0]);

  const openEsc = caret.dispatch("keydown", { key: "Escape" });
  assert.equal(openEsc.defaultPrevented, true);
  assert.equal(openEsc.propagationStopped, true);
  assert.equal(menu.hidden, true);
  assert.equal(caret.getAttribute("aria-expanded"), "false");
  assert.equal(controller.isOpen("video-1"), false);
  assert.equal(doc.activeElement, caret);
});

test("menu supports ArrowDown, ArrowRight, ArrowUp, ArrowLeft, Home, End, Escape, and Tab", () => {
  const doc = createFakeDoc();
  const controller = createMenuController({ doc });
  const { caret, menu, items } = setupMenu(controller, doc, "video-1");

  caret.dispatch("keydown", { key: "ArrowDown" });
  assert.equal(doc.activeElement, items[0]);

  // ArrowDown moves 0 -> 1
  menu.dispatch("keydown", { key: "ArrowDown", target: items[0] });
  assert.equal(doc.activeElement, items[1]);
  assert.deepEqual(items.map((i) => i.getAttribute("tabindex")), ["-1", "0", "-1"]);

  // ArrowRight moves 1 -> 2
  menu.dispatch("keydown", { key: "ArrowRight", target: items[1] });
  assert.equal(doc.activeElement, items[2]);

  // ArrowDown wraps 2 -> 0
  menu.dispatch("keydown", { key: "ArrowDown", target: items[2] });
  assert.equal(doc.activeElement, items[0]);

  // ArrowUp wraps 0 -> 2
  menu.dispatch("keydown", { key: "ArrowUp", target: items[0] });
  assert.equal(doc.activeElement, items[2]);

  // ArrowLeft moves 2 -> 1
  menu.dispatch("keydown", { key: "ArrowLeft", target: items[2] });
  assert.equal(doc.activeElement, items[1]);

  // Home moves to 0
  menu.dispatch("keydown", { key: "Home", target: items[1] });
  assert.equal(doc.activeElement, items[0]);

  // End moves to 2
  menu.dispatch("keydown", { key: "End", target: items[0] });
  assert.equal(doc.activeElement, items[2]);

  // Escape closes and returns focus to caret
  const esc = menu.dispatch("keydown", { key: "Escape", target: items[2] });
  assert.equal(esc.defaultPrevented, true);
  assert.equal(menu.hidden, true);
  assert.equal(caret.getAttribute("aria-expanded"), "false");
  assert.equal(doc.activeElement, caret);

  // Tab closes without preventDefault and focuses caret so natural Tab continues
  caret.dispatch("keydown", { key: "ArrowDown" });
  const tab = menu.dispatch("keydown", { key: "Tab", target: items[0] });
  assert.equal(tab.defaultPrevented, false);
  assert.equal(menu.hidden, true);
  assert.equal(caret.getAttribute("aria-expanded"), "false");
  assert.equal(doc.activeElement, caret);
});

test("opening another card menu closes the previous one, and outside click closes", () => {
  const doc = createFakeDoc();
  const controller = createMenuController({ doc });
  const first = setupMenu(controller, doc, "video-1");
  const second = setupMenu(controller, doc, "video-2");

  assert.notEqual(first.menu.id, second.menu.id);

  first.caret.dispatch("click");
  assert.equal(first.menu.hidden, false);
  assert.equal(second.menu.hidden, true);

  second.caret.dispatch("click");
  assert.equal(first.menu.hidden, true);
  assert.equal(first.caret.getAttribute("aria-expanded"), "false");
  assert.equal(second.menu.hidden, false);
  assert.equal(second.caret.getAttribute("aria-expanded"), "true");

  // Click outside closes second menu
  const outside = createFakeEl(doc, { tag: "div" });
  doc.dispatch("click", { target: outside });
  assert.equal(second.menu.hidden, true);
  assert.equal(second.caret.getAttribute("aria-expanded"), "false");
  assert.equal(controller.isOpen("video-1"), false);
  assert.equal(controller.isOpen("video-2"), false);
});

test("unregister clears open menu state", () => {
  const doc = createFakeDoc();
  const controller = createMenuController({ doc });
  setupMenu(controller, doc, "video-1");

  controller.open("video-1");
  assert.equal(controller.isOpen("video-1"), true);

  controller.unregister("video-1");
  assert.equal(controller.isOpen("video-1"), false);
});

test("open scrolls the revealed menu into view with block nearest and respects reduced motion", () => {
  const scrollCalls = [];
  let reducedMotion = false;
  const doc = createFakeDoc();
  doc.defaultView = {
    matchMedia(query) {
      assert.equal(query, "(prefers-reduced-motion: reduce)");
      return { matches: reducedMotion };
    },
  };

  const controller = createMenuController({ doc });
  const { menu } = setupMenu(controller, doc, "video-1");
  menu.scrollIntoView = (opts) => {
    scrollCalls.push({ hiddenAtCall: menu.hidden, opts });
  };

  // Opening reveals the menu before scrolling smoothly with block: "nearest".
  controller.open("video-1");
  assert.equal(scrollCalls.length, 1);
  assert.equal(scrollCalls[0].hiddenAtCall, false);
  assert.deepEqual(scrollCalls[0].opts, {
    block: "nearest",
    inline: "nearest",
    behavior: "smooth",
  });

  // close must not trigger scrollIntoView.
  controller.close();
  assert.equal(scrollCalls.length, 1);

  // Reduced motion switches scroll behavior to "auto".
  reducedMotion = true;
  controller.open("video-1");
  assert.equal(scrollCalls.length, 2);
  assert.equal(scrollCalls[1].hiddenAtCall, false);
  assert.deepEqual(scrollCalls[1].opts, {
    block: "nearest",
    inline: "nearest",
    behavior: "auto",
  });
});

test("open falls back safely when scrollIntoView or matchMedia is unavailable", () => {
  const docWithoutView = createFakeDoc();
  const controller1 = createMenuController({ doc: docWithoutView });
  const scrollCalls = [];
  const first = setupMenu(controller1, docWithoutView, "video-1");
  first.menu.scrollIntoView = (opts) => scrollCalls.push(opts);

  controller1.open("video-1");
  assert.deepEqual(scrollCalls, [{ block: "nearest", inline: "nearest", behavior: "smooth" }]);

  // Menu without scrollIntoView and controller without doc must not throw.
  const controller2 = createMenuController({ doc: null });
  const second = setupMenu(controller2, docWithoutView, "video-2");
  assert.doesNotThrow(() => controller2.open("video-2"));
  assert.equal(second.menu.hidden, false);
});

test("keyboard open passes preventScroll when scrollIntoView runs, while in-menu navigation and focusActiveItem use default focus", () => {
  const scrollCalls = [];
  let reducedMotion = false;
  const doc = createFakeDoc();
  doc.defaultView = {
    matchMedia(query) {
      assert.equal(query, "(prefers-reduced-motion: reduce)");
      return { matches: reducedMotion };
    },
  };
  const controller = createMenuController({ doc });
  const { caret, menu, items } = setupMenu(controller, doc, "video-1");
  menu.scrollIntoView = (opts) => scrollCalls.push(opts);

  // Enter opens and focuses first item with preventScroll: true
  caret.dispatch("keydown", { key: "Enter" });
  assert.equal(doc.activeElement, items[0]);
  assert.deepEqual(items[0].focusCalls.at(-1), { preventScroll: true });
  assert.equal(scrollCalls.length, 1);

  controller.close();

  // Space opens and focuses first item with preventScroll: true
  caret.dispatch("keydown", { key: " " });
  assert.equal(doc.activeElement, items[0]);
  assert.deepEqual(items[0].focusCalls.at(-1), { preventScroll: true });
  assert.equal(scrollCalls.length, 2);

  controller.close();

  // ArrowDown opens and focuses first item with preventScroll: true
  caret.dispatch("keydown", { key: "ArrowDown" });
  assert.equal(doc.activeElement, items[0]);
  assert.deepEqual(items[0].focusCalls.at(-1), { preventScroll: true });
  assert.equal(scrollCalls.length, 3);

  controller.close();

  // ArrowUp opens and focuses last item with preventScroll: true
  caret.dispatch("keydown", { key: "ArrowUp" });
  assert.equal(doc.activeElement, items[2]);
  assert.deepEqual(items[2].focusCalls.at(-1), { preventScroll: true });
  assert.equal(scrollCalls.length, 4);

  // Reduced motion still runs scrollIntoView and passes preventScroll: true
  controller.close();
  reducedMotion = true;
  caret.dispatch("keydown", { key: "Enter" });
  assert.equal(doc.activeElement, items[0]);
  assert.deepEqual(items[0].focusCalls.at(-1), { preventScroll: true });
  assert.equal(scrollCalls.at(-1).behavior, "auto");

  // In-menu arrow navigation, Home, and End keep default focus() without preventScroll
  menu.dispatch("keydown", { key: "ArrowDown", target: items[0] });
  assert.equal(doc.activeElement, items[1]);
  assert.equal(items[1].focusCalls.at(-1), undefined);

  menu.dispatch("keydown", { key: "ArrowRight", target: items[1] });
  assert.equal(doc.activeElement, items[2]);
  assert.equal(items[2].focusCalls.at(-1), undefined);

  menu.dispatch("keydown", { key: "ArrowUp", target: items[2] });
  assert.equal(doc.activeElement, items[1]);
  assert.equal(items[1].focusCalls.at(-1), undefined);

  menu.dispatch("keydown", { key: "ArrowLeft", target: items[1] });
  assert.equal(doc.activeElement, items[0]);
  assert.equal(items[0].focusCalls.at(-1), undefined);

  menu.dispatch("keydown", { key: "End", target: items[0] });
  assert.equal(doc.activeElement, items[2]);
  assert.equal(items[2].focusCalls.at(-1), undefined);

  menu.dispatch("keydown", { key: "Home", target: items[2] });
  assert.equal(doc.activeElement, items[0]);
  assert.equal(items[0].focusCalls.at(-1), undefined);

  // focusActiveItem keeps default focus() without preventScroll
  assert.equal(controller.focusActiveItem("video-1"), true);
  assert.equal(doc.activeElement, items[0]);
  assert.equal(items[0].focusCalls.at(-1), undefined);
});

test("keyboard open falls back to default focus when scrollIntoView is unavailable", () => {
  const doc = createFakeDoc();
  const controller = createMenuController({ doc });
  const { caret, items } = setupMenu(controller, doc, "video-1");

  caret.dispatch("keydown", { key: "Enter" });
  assert.equal(doc.activeElement, items[0]);
  assert.equal(items[0].focusCalls.at(-1), undefined);

  controller.close();
  caret.dispatch("keydown", { key: " " });
  assert.equal(doc.activeElement, items[0]);
  assert.equal(items[0].focusCalls.at(-1), undefined);

  controller.close();
  caret.dispatch("keydown", { key: "ArrowDown" });
  assert.equal(doc.activeElement, items[0]);
  assert.equal(items[0].focusCalls.at(-1), undefined);

  controller.close();
  caret.dispatch("keydown", { key: "ArrowUp" });
  assert.equal(doc.activeElement, items[2]);
  assert.equal(items[2].focusCalls.at(-1), undefined);
});

test("attach preserves and clamps saved active index while open, and close or unregister resets it", () => {
  const doc = createFakeDoc();
  const controller = createMenuController({ doc });
  const first = setupMenu(controller, doc, "video-1", ["1080p", "720p", "480p"]);

  // Open via keyboard and navigate to index 2 (480p).
  first.caret.dispatch("keydown", { key: "ArrowDown" });
  first.menu.dispatch("keydown", { key: "End", target: first.items[0] });
  assert.equal(doc.activeElement, first.items[2]);
  assert.deepEqual(first.items.map((i) => i.getAttribute("tabindex")), ["-1", "-1", "0"]);

  // Reattach same key with same item count -> active index 2 is preserved.
  const second = setupMenu(controller, doc, "video-1", ["1080p", "720p", "480p"]);
  assert.equal(second.menu.hidden, false);
  assert.equal(second.caret.getAttribute("aria-expanded"), "true");
  assert.deepEqual(second.items.map((i) => i.getAttribute("tabindex")), ["-1", "-1", "0"]);

  // Reattach same key with fewer items -> active index 2 clamps to 1.
  const third = setupMenu(controller, doc, "video-1", ["1080p", "720p"]);
  assert.equal(third.menu.hidden, false);
  assert.deepEqual(third.items.map((i) => i.getAttribute("tabindex")), ["-1", "0"]);

  // focusActiveItem focuses the clamped item and arrow/Escape navigation continues working.
  assert.equal(controller.focusActiveItem("video-1"), true);
  assert.equal(doc.activeElement, third.items[1]);
  third.menu.dispatch("keydown", { key: "ArrowUp", target: third.items[1] });
  assert.equal(doc.activeElement, third.items[0]);
  assert.deepEqual(third.items.map((i) => i.getAttribute("tabindex")), ["0", "-1"]);

  // Close resets active index so reopening starts at 0.
  controller.close();
  controller.open("video-1");
  assert.deepEqual(third.items.map((i) => i.getAttribute("tabindex")), ["0", "-1"]);

  // Move to index 1, then unregister -> active index resets.
  third.menu.dispatch("keydown", { key: "ArrowDown", target: third.items[0] });
  assert.deepEqual(third.items.map((i) => i.getAttribute("tabindex")), ["-1", "0"]);
  controller.unregister("video-1");
  const fourth = setupMenu(controller, doc, "video-1", ["1080p", "720p"]);
  controller.open("video-1");
  assert.deepEqual(fourth.items.map((i) => i.getAttribute("tabindex")), ["0", "-1"]);
});

test("syncActiveItem, focusActiveItem, and focusin keep roving tabindex aligned and handle closed or disabled menus", () => {
  const doc = createFakeDoc();
  const controller = createMenuController({ doc });
  const { caret, menu, items } = setupMenu(controller, doc, "video-1", ["1080p", "720p", "480p"]);

  // Closed menu: helpers return false and do not move focus.
  assert.equal(controller.syncActiveItem("video-1", items[1]), false);
  assert.equal(controller.focusActiveItem("video-1"), false);
  assert.equal(doc.activeElement, null);

  // Open menu and sync active item to index 1.
  controller.open("video-1");
  assert.equal(controller.syncActiveItem("video-1", items[1]), true);
  assert.deepEqual(items.map((i) => i.getAttribute("tabindex")), ["-1", "0", "-1"]);

  // Non-member element returns false and leaves active index untouched.
  const otherBtn = createFakeEl(doc, { tag: "button", role: "menuitem" });
  assert.equal(controller.syncActiveItem("video-1", otherBtn), false);
  assert.deepEqual(items.map((i) => i.getAttribute("tabindex")), ["-1", "0", "-1"]);

  // focusin on index 2 updates roving tabindex and saved active index.
  menu.dispatch("focusin", { target: items[2] });
  assert.deepEqual(items.map((i) => i.getAttribute("tabindex")), ["-1", "-1", "0"]);

  // Disabled target item causes focusActiveItem to return false without focusing.
  items[2].setAttribute("disabled", "");
  assert.equal(controller.focusActiveItem("video-1"), false);
  assert.notEqual(doc.activeElement, items[2]);

  // Reattaching with enabled items preserves index 2 and allows focusActiveItem.
  const rebuilt = setupMenu(controller, doc, "video-1", ["1080p", "720p", "480p"]);
  assert.equal(controller.focusActiveItem("video-1"), true);
  assert.equal(doc.activeElement, rebuilt.items[2]);
  assert.deepEqual(rebuilt.items.map((i) => i.getAttribute("tabindex")), ["-1", "-1", "0"]);

  // Escape on rebuilt menu returns focus to rebuilt caret.
  const esc = rebuilt.menu.dispatch("keydown", { key: "Escape", target: rebuilt.items[2] });
  assert.equal(esc.defaultPrevented, true);
  assert.equal(doc.activeElement, rebuilt.caret);
  assert.equal(caret.getAttribute("aria-expanded"), "true"); // old detached caret untouched
  assert.equal(rebuilt.caret.getAttribute("aria-expanded"), "false");
});

test("outside focusin closes open menu without stealing focus, while focusin inside caret or menu keeps it open", () => {
  const doc = createFakeDoc();
  const controller = createMenuController({ doc });
  const first = setupMenu(controller, doc, "video-1");
  const second = setupMenu(controller, doc, "video-2");
  const downloadBtn = createFakeEl(doc, { tag: "button" });

  // Open via click (focus stays on caret).
  first.caret.focus();
  first.caret.dispatch("click");
  assert.equal(controller.isOpen("video-1"), true);
  assert.equal(first.menu.hidden, false);

  // focusin on caret keeps the menu open.
  doc.dispatch("focusin", { target: first.caret });
  assert.equal(controller.isOpen("video-1"), true);
  assert.equal(first.menu.hidden, false);

  // focusin on a menuitem keeps the menu open.
  first.items[0].focus();
  doc.dispatch("focusin", { target: first.items[0] });
  assert.equal(controller.isOpen("video-1"), true);
  assert.equal(first.menu.hidden, false);

  // focusin on outside control (e.g. Shift+Tab to Download) closes menu without stealing focus.
  downloadBtn.focus();
  doc.dispatch("focusin", { target: downloadBtn });
  assert.equal(controller.isOpen("video-1"), false);
  assert.equal(controller.isOpen("video-2"), false);
  assert.equal(first.menu.hidden, true);
  assert.equal(first.caret.getAttribute("aria-expanded"), "false");
  assert.equal(doc.activeElement, downloadBtn);

  // focusin on a second card's caret closes the first menu before click opens the second.
  first.caret.focus();
  first.caret.dispatch("click");
  assert.equal(controller.isOpen("video-1"), true);
  second.caret.focus();
  doc.dispatch("focusin", { target: second.caret });
  assert.equal(controller.isOpen("video-1"), false);
  assert.equal(first.menu.hidden, true);
  assert.equal(doc.activeElement, second.caret);
  second.caret.dispatch("click");
  assert.equal(controller.isOpen("video-2"), true);
  assert.equal(second.menu.hidden, false);

  // Nullish target on focusin/click closes safely without throwing.
  assert.doesNotThrow(() => doc.dispatch("focusin", { target: null }));
  assert.equal(controller.isOpen("video-1"), false);
  assert.equal(controller.isOpen("video-2"), false);
});

test("document Escape closes an open menu with preventDefault and stopPropagation and is a no-op when closed", () => {
  const doc = createFakeDoc();
  const controller = createMenuController({ doc });
  const { caret, menu, items } = setupMenu(controller, doc, "video-1");
  const outside = createFakeEl(doc, { tag: "button" });

  // No menu open: document Escape is a no-op.
  const closedEsc = doc.dispatch("keydown", { key: "Escape", target: outside });
  assert.equal(closedEsc.defaultPrevented, false);
  assert.equal(closedEsc.propagationStopped, false);
  assert.equal(controller.isOpen("video-1"), false);

  // Menu open with focus outside: Escape closes menu, prevents default, stops propagation, and does not steal focus.
  controller.open("video-1");
  outside.focus();
  const outsideEsc = doc.dispatch("keydown", { key: "Escape", target: outside });
  assert.equal(outsideEsc.defaultPrevented, true);
  assert.equal(outsideEsc.propagationStopped, true);
  assert.equal(controller.isOpen("video-1"), false);
  assert.equal(menu.hidden, true);
  assert.equal(caret.getAttribute("aria-expanded"), "false");
  assert.equal(doc.activeElement, outside);

  // Non-Escape key on document does not close an open menu.
  controller.open("video-1");
  const otherKey = doc.dispatch("keydown", { key: "Enter", target: outside });
  assert.equal(otherKey.defaultPrevented, false);
  assert.equal(otherKey.propagationStopped, false);
  assert.equal(controller.isOpen("video-1"), true);

  // Menu open with focus inside menuitem: document Escape restores focus to caret.
  items[1].focus();
  const insideEsc = doc.dispatch("keydown", { key: "Escape", target: items[1] });
  assert.equal(insideEsc.defaultPrevented, true);
  assert.equal(insideEsc.propagationStopped, true);
  assert.equal(controller.isOpen("video-1"), false);
  assert.equal(doc.activeElement, caret);

  // Nullish target on document Escape closes safely without stealing focus.
  controller.open("video-1");
  outside.focus();
  const nullTargetEsc = doc.dispatch("keydown", { key: "Escape", target: null });
  assert.equal(nullTargetEsc.defaultPrevented, true);
  assert.equal(nullTargetEsc.propagationStopped, true);
  assert.equal(controller.isOpen("video-1"), false);
  assert.equal(doc.activeElement, outside);
});

test("reattaching via attach during a live render keeps menu open when focusin targets rebuilt caret or menuitem", () => {
  const doc = createFakeDoc();
  const controller = createMenuController({ doc });
  const initial = setupMenu(controller, doc, "video-1", ["1080p", "720p", "480p"]);

  initial.caret.focus();
  initial.caret.dispatch("click");
  assert.equal(controller.isOpen("video-1"), true);

  // Simulate live render rebuilding the card and reattaching new caret/menu nodes.
  const rebuilt = setupMenu(controller, doc, "video-1", ["1080p", "720p", "480p"]);
  assert.equal(rebuilt.menu.hidden, false);
  assert.equal(rebuilt.caret.getAttribute("aria-expanded"), "true");

  // Restoring focus to rebuilt caret fires focusin and keeps menu open.
  rebuilt.caret.focus();
  doc.dispatch("focusin", { target: rebuilt.caret });
  assert.equal(controller.isOpen("video-1"), true);
  assert.equal(rebuilt.menu.hidden, false);

  // Restoring focus to rebuilt menuitem fires focusin and keeps menu open.
  rebuilt.items[0].focus();
  doc.dispatch("focusin", { target: rebuilt.items[0] });
  assert.equal(controller.isOpen("video-1"), true);
  assert.equal(rebuilt.menu.hidden, false);

  // Moving focus outside rebuilt caret/menu closes it cleanly.
  const outside = createFakeEl(doc, { tag: "button" });
  outside.focus();
  doc.dispatch("focusin", { target: outside });
  assert.equal(controller.isOpen("video-1"), false);
  assert.equal(rebuilt.menu.hidden, true);
  assert.equal(doc.activeElement, outside);
});

function flushMacrotask() {
  return new Promise((resolve) => setTimeout(resolve, 0));
}

test("outside pointerdown defers focusin close until click on a Download button", async () => {
  const doc = createFakeDoc();
  const controller = createMenuController({ doc });
  const first = setupMenu(controller, doc, "video-1");
  const downloadBtn = createFakeEl(doc, { tag: "button" });
  let downloadClicked = 0;
  downloadBtn.addEventListener("click", () => {
    downloadClicked++;
    controller.close({ restoreFocus: false });
  });

  // Open Card 1 menu.
  first.caret.focus();
  first.caret.dispatch("click");
  assert.equal(controller.isOpen("video-1"), true);
  assert.equal(first.menu.hidden, false);

  // Pointer press on outside Download button fires pointerdown -> focusin -> pointerup -> click.
  doc.dispatch("pointerdown", { target: downloadBtn });
  downloadBtn.focus();
  doc.dispatch("focusin", { target: downloadBtn });
  assert.equal(controller.isOpen("video-1"), true);
  assert.equal(first.menu.hidden, false);

  doc.dispatch("pointerup", { target: downloadBtn });
  assert.equal(controller.isOpen("video-1"), true);
  assert.equal(first.menu.hidden, false);

  // Click lands on Download button and closes the menu without stealing focus.
  downloadBtn.dispatch("click");
  assert.equal(downloadClicked, 1);
  assert.equal(controller.isOpen("video-1"), false);
  assert.equal(first.menu.hidden, true);
  assert.equal(doc.activeElement, downloadBtn);

  // Trailing macrotask stays a clean no-op and subsequent keyboard focusin still closes immediately.
  await flushMacrotask();
  controller.open("video-1");
  doc.dispatch("focusin", { target: downloadBtn });
  assert.equal(controller.isOpen("video-1"), false);
  assert.equal(first.menu.hidden, true);
});

test("outside pointerdown on another card caret keeps Card 1 open until click and leaves Card 2 open after macrotask", async () => {
  const doc = createFakeDoc();
  const controller = createMenuController({ doc });
  const first = setupMenu(controller, doc, "video-1");
  const second = setupMenu(controller, doc, "video-2");

  first.caret.focus();
  first.caret.dispatch("click");
  assert.equal(controller.isOpen("video-1"), true);

  // Pointer press on Card 2's caret defers closing Card 1 during focusin so Card 2 doesn't shift.
  doc.dispatch("pointerdown", { target: second.caret });
  second.caret.focus();
  doc.dispatch("focusin", { target: second.caret });
  assert.equal(controller.isOpen("video-1"), true);
  assert.equal(first.menu.hidden, false);

  doc.dispatch("pointerup", { target: second.caret });
  assert.equal(controller.isOpen("video-1"), true);

  // Click on Card 2's caret toggles Card 2 open and closes Card 1.
  second.caret.dispatch("click");
  assert.equal(controller.isOpen("video-1"), false);
  assert.equal(first.menu.hidden, true);
  assert.equal(controller.isOpen("video-2"), true);
  assert.equal(second.menu.hidden, false);

  // Trailing pointerup macrotask must not close Card 2.
  await flushMacrotask();
  assert.equal(controller.isOpen("video-2"), true);
  assert.equal(second.menu.hidden, false);
});

test("outside pointerdown on a non-focusable element stays open until click closes it", async () => {
  const doc = createFakeDoc();
  const controller = createMenuController({ doc });
  const first = setupMenu(controller, doc, "video-1");
  const outsideDiv = createFakeEl(doc, { tag: "div" });

  first.caret.dispatch("click");
  assert.equal(controller.isOpen("video-1"), true);

  // Non-focusable element fires pointerdown -> pointerup -> click (no focusin).
  doc.dispatch("pointerdown", { target: outsideDiv });
  assert.equal(controller.isOpen("video-1"), true);
  doc.dispatch("pointerup", { target: outsideDiv });
  assert.equal(controller.isOpen("video-1"), true);

  doc.dispatch("click", { target: outsideDiv });
  assert.equal(controller.isOpen("video-1"), false);
  assert.equal(first.menu.hidden, true);

  await flushMacrotask();
  assert.equal(controller.isOpen("video-1"), false);
});

test("aborted outside drag with pointerup or pointercancel and no click closes menu in trailing macrotask", async () => {
  const doc = createFakeDoc();
  const controller = createMenuController({ doc });
  const first = setupMenu(controller, doc, "video-1");
  const downloadBtn = createFakeEl(doc, { tag: "button" });

  // Aborted drag ending in pointerup without click.
  first.caret.dispatch("click");
  doc.dispatch("pointerdown", { target: downloadBtn });
  downloadBtn.focus();
  doc.dispatch("focusin", { target: downloadBtn });
  doc.dispatch("pointerup", { target: createFakeEl(doc, { tag: "div" }) });

  assert.equal(controller.isOpen("video-1"), true);
  assert.equal(first.menu.hidden, false);

  await flushMacrotask();
  assert.equal(controller.isOpen("video-1"), false);
  assert.equal(first.menu.hidden, true);
  assert.equal(first.caret.getAttribute("aria-expanded"), "false");

  // Aborted drag ending in pointercancel without click.
  first.caret.dispatch("click");
  doc.dispatch("pointerdown", { target: downloadBtn });
  downloadBtn.focus();
  doc.dispatch("focusin", { target: downloadBtn });
  doc.dispatch("pointercancel", { target: downloadBtn });

  assert.equal(controller.isOpen("video-1"), true);

  await flushMacrotask();
  assert.equal(controller.isOpen("video-1"), false);
  assert.equal(first.menu.hidden, true);
});

test("window blur and capture-phase keydown clear active pointer press state when pointerup never fires", () => {
  const viewListeners = new Map();
  const doc = createFakeDoc();
  doc.defaultView = {
    addEventListener(type, fn) {
      if (!viewListeners.has(type)) viewListeners.set(type, []);
      viewListeners.get(type).push(fn);
    },
    dispatch(type, event = {}) {
      for (const fn of viewListeners.get(type) || []) fn(event);
    },
  };

  const controller = createMenuController({ doc });
  const first = setupMenu(controller, doc, "video-1");
  const outside = createFakeEl(doc, { tag: "button" });

  // Release outside popup window: blur clears active pointer flag so next focusin closes immediately.
  first.caret.dispatch("click");
  doc.dispatch("pointerdown", { target: outside });
  doc.dispatch("focusin", { target: outside });
  assert.equal(controller.isOpen("video-1"), true);

  doc.defaultView.dispatch("blur");
  doc.dispatch("focusin", { target: outside });
  assert.equal(controller.isOpen("video-1"), false);
  assert.equal(first.menu.hidden, true);

  // Capture-phase keydown (e.g., Tab) clears active pointer flag so subsequent focusin closes immediately.
  first.caret.dispatch("click");
  doc.dispatch("pointerdown", { target: outside });
  doc.dispatch("focusin", { target: outside });
  assert.equal(controller.isOpen("video-1"), true);

  doc.dispatch("keydown", { key: "Tab", target: outside });
  doc.dispatch("focusin", { target: outside });
  assert.equal(controller.isOpen("video-1"), false);
  assert.equal(first.menu.hidden, true);
});