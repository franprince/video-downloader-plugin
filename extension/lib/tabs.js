// Per-tab list of detected videos (Item shape: see the plan's Shared contracts).

const MULTIPLE = Symbol("multiple");

// Which items the popup and badge show: site matches (path A) win over sniffed
// streams (path B), and a master playlist hides the media playlists it lists.
export function visibleItems(items) {
  const sites = items.filter((i) => i.source === "site");
  if (sites.length > 0) return sites;

  const childOwner = new Map();
  for (const other of items) {
    const urls = other.info?.childUrls;
    if (!urls) continue;
    for (const url of urls) {
      const owner = childOwner.get(url);
      if (owner === undefined) childOwner.set(url, other);
      else if (owner !== other) childOwner.set(url, MULTIPLE);
    }
  }

  return items.filter((item) => {
    if (item.source !== "stream") return false;
    const owner = childOwner.get(item.url);
    return owner === undefined || owner === item;
  });
}

function initialSiteTitle(title, url) {
  const trimmed = typeof title === "string" ? title.trim() : "";
  if (trimmed) return trimmed;
  try {
    return new URL(url).hostname || url;
  } catch {
    return url;
  }
}

function baseItem(fields) {
  return {
    referer: null, headers: {}, extractor: null, title: "", thumbnail: null,
    status: "probing", info: null, error: null, drm: false, deferred: false, ...fields,
  };
}

export const MAX_STREAMS_PER_TAB = 20;

export class TabStore {
  constructor({ maxStreams = MAX_STREAMS_PER_TAB } = {}) {
    this._tabs = new Map(); // tabId -> {items: Map<key, Item>}
    this._listeners = [];
    this._maxStreams = maxStreams;
  }

  onChange(fn) {
    this._listeners.push(fn);
  }

  _tab(tabId) {
    let tab = this._tabs.get(tabId);
    if (!tab) {
      tab = { items: new Map() };
      this._tabs.set(tabId, tab);
    }
    return tab;
  }

  _changed(tabId) {
    this._listeners.forEach((fn) => fn(tabId));
  }

  _add(tabId, item) {
    const tab = this._tab(tabId);
    if (tab.items.has(item.key)) return null;
    if (item.source === "stream") {
      let streamCount = 0;
      for (const existing of tab.items.values()) {
        if (existing.source === "stream") streamCount++;
      }
      if (streamCount >= this._maxStreams) return null;
    }
    tab.items.set(item.key, item);
    this._changed(tabId);
    return item;
  }

  // `title` is the tab title when the stream was found: an SPA can change it later.
  addStream(tabId, { kind, url, size, headers, pageUrl, title }) {
    return this._add(tabId, baseItem({ key: url, source: "stream", kind, url, size, pageUrl, headers: headers || {}, title: title || "" }));
  }

  addSite(tabId, { url, pageUrl, referer, extractor, title } = {}) {
    return this._add(tabId, baseItem({
      key: url, source: "site", kind: "site", url, pageUrl, referer, extractor,
      title: initialSiteTitle(title, url),
    }));
  }

  get(tabId, key) {
    return this._tabs.get(tabId)?.items.get(key);
  }

  setDeferred(tabId, key, deferred = true) {
    const item = this.get(tabId, key);
    if (!item) return;
    item.deferred = !!deferred;
  }

  setProbing(tabId, key) {
    const item = this.get(tabId, key);
    if (!item) return;
    Object.assign(item, { status: "probing", error: null, drm: false, deferred: false });
    this._changed(tabId);
  }

  setProbe(tabId, key, { ok, info, error, drm }) {
    const item = this.get(tabId, key);
    if (!item) return;
    if (ok && info.isPlaylist) {
      this._tabs.get(tabId).items.delete(key);
    } else if (ok) {
      Object.assign(item, { status: "ready", info, error: null, drm: false, deferred: false });
      if (item.source === "site") {
        const probeTitle = typeof info.title === "string" ? info.title.trim() : "";
        item.title = probeTitle || item.title || item.url;
        item.thumbnail = info.thumbnail || null;
      }
    } else {
      Object.assign(item, { status: "failed", error: error || "Couldn't check this video", drm: !!drm, deferred: false });
    }
    this._changed(tabId);
  }

  setItemMeta(tabId, key, { thumbnail }) {
    const item = this.get(tabId, key);
    if (!item) return;
    item.thumbnail = thumbnail || null;
    this._changed(tabId);
  }

  reset(tabId) {
    this._tabs.delete(tabId);
    this._changed(tabId);
  }

  // A same-document (SPA) navigation: the page changed, but streams it already loaded stay.
  resetSite(tabId) {
    const tab = this._tabs.get(tabId);
    if (!tab) return;
    for (const [key, item] of tab.items) if (item.source === "site") tab.items.delete(key);
    this._changed(tabId);
  }

  removeTab(tabId) {
    this._tabs.delete(tabId);
  }

  hasSite(tabId) {
    const tab = this._tabs.get(tabId);
    if (!tab) return false;
    for (const item of tab.items.values()) if (item.source === "site") return true;
    return false;
  }

  items(tabId) {
    return visibleItems([...(this._tabs.get(tabId)?.items.values() ?? [])]);
  }

  count(tabId) {
    return this.items(tabId).length;
  }

  allItems() {
    return [...this._tabs].flatMap(([tabId, tab]) => [...tab.items.values()].map((item) => [tabId, item]));
  }

  visibleAllItems() {
    return [...this._tabs.keys()].flatMap((tabId) => this.items(tabId).map((item) => [tabId, item]));
  }

  takeDeferredVisibleStreams(tabId) {
    const ready = [];
    for (const item of this.items(tabId)) {
      if (item.source === "stream" && item.deferred) {
        item.deferred = false;
        ready.push(item);
      }
    }
    return ready;
  }
}
