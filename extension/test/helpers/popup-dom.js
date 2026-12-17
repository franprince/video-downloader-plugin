let instanceCounter = 0;

function matchesSimpleSelector(node, selector) {
  if (!node || typeof node === "string") return false;
  if (selector === '[role="menuitem"]') {
    return node.getAttribute("role") === "menuitem";
  }
  const notDisabled = selector.includes(":not(:disabled)");
  const notDismiss = selector.includes(":not(.dismiss)");
  const base = selector.replace(/:not\([^)]*\)/g, "");

  if (notDisabled && node.getAttribute("disabled") !== null) return false;
  if (notDismiss && node.hasClass("dismiss")) return false;

  const parts = base.split(".");
  const tag = parts[0];
  const classes = parts.slice(1).filter(Boolean);

  if (tag && node.tagName.toLowerCase() !== tag.toLowerCase()) return false;
  for (const cls of classes) {
    if (!node.hasClass(cls)) return false;
  }
  return true;
}

function createNodeList(items) {
  const nodeList = {
    length: items.length,
    item(index) {
      return index >= 0 && index < items.length ? items[index] : null;
    },
    forEach(callback, thisArg) {
      for (let i = 0; i < items.length; i++) {
        callback.call(thisArg, items[i], i, nodeList);
      }
    },
    entries() {
      return items.entries();
    },
    keys() {
      return items.keys();
    },
    values() {
      return items.values();
    },
    [Symbol.iterator]() {
      return items[Symbol.iterator]();
    },
  };
  for (let i = 0; i < items.length; i++) {
    nodeList[i] = items[i];
  }
  return nodeList;
}

export function createFakeDom() {
  const counts = {
    createElement: 0,
    replaceWith: 0,
    listAppend: 0,
    listInsertBefore: 0,
    menuitemQueries: 0,
  };

  class FakeElement {
    constructor(tagName, doc) {
      this.tagName = tagName.toUpperCase();
      this.doc = doc;
      this.id = "";
      this.className = "";
      this.hidden = false;
      this.parentNode = null;
      this.childNodes = [];
      this.attrs = new Map();
      this.listeners = new Map();
      this.srcSetAfterErrorListener = false;
      this.writeCounts = { setAttribute: 0, textContent: 0 };
      this.focusCalls = [];
    }

    get children() {
      return this.childNodes.filter((n) => n instanceof FakeElement);
    }

    get textContent() {
      return this.childNodes
        .map((n) => (typeof n === "string" ? n : n.textContent))
        .join("");
    }

    set textContent(value) {
      this.writeCounts.textContent++;
      for (const child of this.childNodes) {
        if (child instanceof FakeElement) child.parentNode = null;
      }
      this.childNodes = value === "" || value === null || value === undefined ? [] : [String(value)];
    }

    hasClass(name) {
      return this.className.split(/\s+/).includes(name);
    }

    setAttribute(name, value) {
      this.writeCounts.setAttribute++;
      if (name === "id") this.id = String(value);
      if (name === "class") this.className = String(value);
      if (name === "src") {
        this.srcSetAfterErrorListener = (this.listeners.get("error")?.length ?? 0) > 0;
      }
      this.attrs.set(name, String(value));
    }

    getAttribute(name) {
      if (name === "id" && this.id) return this.id;
      if (name === "class" && this.className) return this.className;
      return this.attrs.has(name) ? this.attrs.get(name) : null;
    }

    removeAttribute(name) {
      if (name === "id") this.id = "";
      if (name === "class") this.className = "";
      this.attrs.delete(name);
    }

    _detachChild(node) {
      if (node instanceof FakeElement && node.parentNode) {
        const idx = node.parentNode.childNodes.indexOf(node);
        if (idx >= 0) node.parentNode.childNodes.splice(idx, 1);
        node.parentNode = null;
      }
    }

    append(...nodes) {
      if (this === list || this.hasClass("card-list")) counts.listAppend++;
      for (const raw of nodes) {
        const node = raw instanceof FakeElement ? raw : String(raw);
        this._detachChild(node);
        if (node instanceof FakeElement) node.parentNode = this;
        this.childNodes.push(node);
      }
    }

    insertBefore(node, refNode) {
      if (this === list || this.hasClass("card-list")) counts.listInsertBefore++;
      this._detachChild(node);
      if (node instanceof FakeElement) node.parentNode = this;
      if (refNode === null || refNode === undefined) {
        this.childNodes.push(node);
        return node;
      }
      const idx = this.childNodes.indexOf(refNode);
      if (idx < 0) {
        this.childNodes.push(node);
      } else {
        this.childNodes.splice(idx, 0, node);
      }
      return node;
    }

    replaceWith(newNode) {
      counts.replaceWith++;
      if (!this.parentNode) return;
      const parent = this.parentNode;
      const idx = parent.childNodes.indexOf(this);
      if (idx < 0) return;
      this._detachChild(newNode);
      if (newNode instanceof FakeElement) newNode.parentNode = parent;
      parent.childNodes.splice(idx, 1, newNode);
      this.parentNode = null;
    }

    remove() {
      if (!this.parentNode) return;
      const idx = this.parentNode.childNodes.indexOf(this);
      if (idx >= 0) this.parentNode.childNodes.splice(idx, 1);
      this.parentNode = null;
    }

    addEventListener(type, fn, options = undefined) {
      if (typeof fn !== "function") return;
      if (!this.listeners.has(type)) this.listeners.set(type, []);
      this.listeners.get(type).push({ fn, once: Boolean(options?.once) });
    }

    dispatch(type, props = {}) {
      const event = {
        target: this,
        defaultPrevented: false,
        propagationStopped: false,
        preventDefault() { this.defaultPrevented = true; },
        stopPropagation() { this.propagationStopped = true; },
        ...props,
      };
      const entries = this.listeners.get(type);
      if (entries && entries.length > 0) {
        const remaining = [];
        for (const entry of entries.slice()) {
          entry.fn(event);
          if (!entry.once) remaining.push(entry);
        }
        this.listeners.set(type, remaining);
      }
      return event;
    }

    click() {
      return this.dispatch("click");
    }

    focus(...args) {
      for (let cur = this; cur; cur = cur.parentNode) {
        if (cur.hidden) return;
      }
      this.doc.activeElement = this;
      this.focusCalls.push(args.length > 0 ? args[0] : undefined);
    }

    contains(target) {
      if (target === this) return true;
      for (const child of this.children) {
        if (child.contains(target)) return true;
      }
      return false;
    }

    querySelectorAll(selector) {
      if (selector === '[role="menuitem"]') counts.menuitemQueries++;
      const results = [];
      const walk = (node) => {
        for (const child of node.children) {
          if (matchesSimpleSelector(child, selector)) results.push(child);
          walk(child);
        }
      };
      walk(this);
      return createNodeList(results);
    }

    querySelector(selector) {
      return this.querySelectorAll(selector)[0] ?? null;
    }
  }

  const docListeners = new Map();
  const doc = {
    activeElement: null,
    createElement(tag) {
      counts.createElement++;
      return new FakeElement(tag, doc);
    },
    getElementById(id) {
      return byId.get(id) ?? null;
    },
    querySelector(selector) {
      if (selector === "main") return main;
      return main.querySelector(selector);
    },
    addEventListener(type, fn) {
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push(fn);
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
      for (const fn of docListeners.get(type) || []) fn(event);
      return event;
    },
  };

  const main = new FakeElement("main", doc);
  const list = new FakeElement("div", doc);
  list.id = "list";
  list.className = "sections";
  const empty = new FakeElement("section", doc);
  empty.id = "empty";
  empty.hidden = true;
  const banner = new FakeElement("section", doc);
  banner.id = "banner";
  banner.hidden = true;
  const bannerMessage = new FakeElement("p", doc);
  bannerMessage.className = "banner-message";
  const bannerFix = new FakeElement("p", doc);
  bannerFix.className = "banner-fix";
  const bannerCode = new FakeElement("code", doc);
  bannerFix.append(bannerCode);
  const bannerActions = new FakeElement("div", doc);
  bannerActions.className = "banner-actions";
  const copyCommand = new FakeElement("button", doc);
  copyCommand.id = "copy-command";
  copyCommand.textContent = "Copy command";
  const reconnect = new FakeElement("button", doc);
  reconnect.id = "reconnect";
  reconnect.textContent = "Try again";
  bannerActions.append(copyCommand, reconnect);
  banner.append(bannerMessage, bannerFix, bannerActions);

  const livePolite = new FakeElement("div", doc);
  livePolite.id = "live-polite";
  const liveAssertive = new FakeElement("div", doc);
  liveAssertive.id = "live-assertive";
  main.append(banner, list, empty, livePolite, liveAssertive);

  const byId = new Map([
    ["list", list],
    ["empty", empty],
    ["banner", banner],
    ["copy-command", copyCommand],
    ["reconnect", reconnect],
    ["live-polite", livePolite],
    ["live-assertive", liveAssertive],
  ]);

  function resetCounts() {
    counts.createElement = 0;
    counts.replaceWith = 0;
    counts.listAppend = 0;
    counts.listInsertBefore = 0;
    counts.menuitemQueries = 0;
  }

  return { doc, main, list, empty, banner, bannerFix, bannerActions, copyCommand, reconnect, livePolite, liveAssertive, counts, resetCounts };
}

export async function mountPopup({
  IntersectionObserver: intersectionObserver = undefined,
  search = "?tab=7",
  tabs = undefined,
  extension = undefined,
} = {}) {
  const dom = createFakeDom();
  const sent = [];
  const ports = [];
  const connectAttempts = [];
  const winListeners = new Map();
  let connectBehavior = null;

  const win = {
    addEventListener(type, fn) {
      if (!winListeners.has(type)) winListeners.set(type, []);
      winListeners.get(type).push(fn);
    },
    dispatch(type, event = {}) {
      for (const fn of winListeners.get(type) || []) fn(event);
    },
  };

  globalThis.document = dom.doc;
  globalThis.window = win;
  globalThis.location = { search };
  if (intersectionObserver === undefined) {
    delete globalThis.IntersectionObserver;
  } else {
    globalThis.IntersectionObserver = intersectionObserver;
  }
  globalThis.chrome = {
    ...(extension !== undefined ? { extension } : {}),
    tabs: {
      query: async () => [{ id: 7 }],
      get: async (id) => ({ id }),
      ...tabs,
    },
    runtime: {
      connect(connectInfo) {
        connectAttempts.push(connectInfo);
        if (connectBehavior) connectBehavior(connectInfo);
        const record = {
          name: connectInfo?.name,
          sent: [],
          messageListeners: [],
          disconnectListeners: [],
          disconnected: false,
          throwOnPostMessage: false,
          port: null,
        };
        record.port = {
          name: connectInfo?.name,
          postMessage(msg) {
            if (record.disconnected || record.throwOnPostMessage) {
              throw new Error("Attempting to use a disconnected port object");
            }
            record.sent.push(msg);
            sent.push(msg);
          },
          disconnect() {
            record.disconnected = true;
          },
          onMessage: {
            addListener(fn) {
              record.messageListeners.push(fn);
            },
          },
          onDisconnect: {
            addListener(fn) {
              record.disconnectListeners.push(fn);
            },
          },
        };
        ports.push(record);
        return record.port;
      },
    },
  };

  const module = await import(`../../popup/popup.js?case=${++instanceCounter}`);
  // Flush microtasks for init() to validate tab, connect, and subscribe.
  for (let i = 0; i < 4; i++) await Promise.resolve();

  function latestPort() {
    return ports[ports.length - 1];
  }

  function emitMessageOnPort(target, msg) {
    if (!target) return;
    for (const fn of [...target.messageListeners]) fn(msg);
  }

  function emitState({ helper = { status: "ok" }, items = [], downloads = [] }) {
    const msg = { type: "state", helper, items, downloads };
    emitMessageOnPort(latestPort(), msg);
  }

  function emitProgress({ downloadId, percent, speed }) {
    const msg = { type: "progress", downloadId, percent, speed };
    emitMessageOnPort(latestPort(), msg);
  }

  function emitMessage(msg) {
    emitMessageOnPort(latestPort(), msg);
  }

  function disconnectPort(target = latestPort()) {
    if (!target) return;
    target.disconnected = true;
    for (const fn of [...target.disconnectListeners]) fn();
  }

  function setConnectBehavior(fn) {
    connectBehavior = fn;
  }

  return {
    ...dom,
    window: win,
    sent,
    ports,
    connectAttempts,
    emitState,
    emitProgress,
    emitMessage,
    emitMessageOnPort,
    disconnectPort,
    setConnectBehavior,
    module,
  };
}
