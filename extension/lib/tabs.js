// Per-tab list of detected videos (Item shape: see the plan's Shared contracts).

const MULTIPLE = Symbol("multiple");

function buildChildOwners(items) {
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
  return childOwner;
}

function isActiveSite(item) {
  return item.source === "site" && (item.status !== "failed" || !!item.drm || !!item.info?.drm);
}

// Which items the popup and badge show: active site matches (path A) win over
// sniffed streams (path B), failed non-DRM sites fall back to streams when any
// exist, and a master playlist hides the media playlists it lists.
export function visibleItems(items) {
  const sites = items.filter((i) => i.source === "site");
  if (sites.length > 0 && (sites.some(isActiveSite) || !items.some((i) => i.source === "stream"))) {
    return sites;
  }

  const childOwner = buildChildOwners(items);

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
    this._batchDepth = 0;
    this._batchedTabs = new Set();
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
    if (this._batchDepth > 0) {
      this._batchedTabs.add(tabId);
      return;
    }
    this._listeners.forEach((fn) => fn(tabId));
  }

  batch(fn) {
    this._batchDepth++;
    try {
      return fn();
    } finally {
      this._batchDepth--;
      if (this._batchDepth === 0 && this._batchedTabs.size > 0) {
        const tabs = [...this._batchedTabs];
        this._batchedTabs.clear();
        for (const tabId of tabs) this._changed(tabId);
      }
    }
  }

  _streamCount(tab) {
    let count = 0;
    for (const entry of tab.items.values()) {
      if (entry.source === "stream") count++;
    }
    return count;
  }

  _reclaimableStreamKey(tab) {
    const childOwner = buildChildOwners(tab.items.values());
    let oldestFailedKey = null;
    for (const [key, entry] of tab.items) {
      if (entry.source !== "stream") continue;
      const owner = childOwner.get(entry.url);
      if (owner !== undefined && owner !== entry) return key;
      if (oldestFailedKey === null && entry.status === "failed") oldestFailedKey = key;
    }
    return oldestFailedKey;
  }

  _canAdd(tabId, key, source) {
    const existing = this._tabs.get(tabId);
    if (existing?.items.has(key)) return false;
    if (source === "stream") {
      if (this._maxStreams <= 0) return false;
      if (existing && this._streamCount(existing) >= this._maxStreams) {
        return this._reclaimableStreamKey(existing) !== null;
      }
    }
    return true;
  }

  canAddStream(tabId, url) {
    return this._canAdd(tabId, url, "stream");
  }

  _add(tabId, item) {
    const existing = this._tabs.get(tabId);
    if (existing?.items.has(item.key)) return null;
    if (item.source === "stream") {
      if (this._maxStreams <= 0) return null;
      if (existing && this._streamCount(existing) >= this._maxStreams) {
        const evictKey = this._reclaimableStreamKey(existing);
        if (evictKey === null) return null;
        existing.items.delete(evictKey);
      }
    }
    const tab = this._tab(tabId);
    tab.items.set(item.key, item);
    if (item.source !== "stream" || !this.hasSite(tabId)) {
      this._changed(tabId);
    }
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
    if (item.status === "probing" && item.error === null && item.drm === false && item.deferred === false) {
      return;
    }
    Object.assign(item, { status: "probing", error: null, drm: false, deferred: false });
    if (item.source !== "stream" || !this.hasSite(tabId)) {
      this._changed(tabId);
    }
  }

  setProbe(tabId, key, { ok, info, error, drm }) {
    const tab = this._tabs.get(tabId);
    const item = tab?.items.get(key);
    if (!item) return;
    if (ok && info.isPlaylist) {
      tab.items.delete(key);
      if (tab.items.size === 0) this._tabs.delete(tabId);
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
    if (item.source !== "stream" || !this.hasSite(tabId)) {
      this._changed(tabId);
    }
  }

  failProbing(error) {
    this.batch(() => {
      for (const [tabId, tab] of this._tabs) {
        for (const [key, item] of tab.items) {
          if (item.status === "probing" && !item.deferred) {
            this.setProbe(tabId, key, { ok: false, error, drm: false });
          }
        }
      }
    });
  }

  setItemMeta(tabId, key, { thumbnail }) {
    const item = this.get(tabId, key);
    if (!item) return;
    const nextThumbnail = thumbnail || null;
    if (item.thumbnail === nextThumbnail) return;
    item.thumbnail = nextThumbnail;
    if (item.source !== "stream" || !this.hasSite(tabId)) {
      this._changed(tabId);
    }
  }

  reset(tabId) {
    const tab = this._tabs.get(tabId);
    if (!tab) return;
    this._tabs.delete(tabId);
    if (tab.items.size > 0) this._changed(tabId);
  }

  // A same-document (SPA) navigation: the page changed, but streams it already loaded stay.
  resetSite(tabId) {
    const tab = this._tabs.get(tabId);
    if (!tab) return;
    let removed = false;
    for (const [key, item] of tab.items) {
      if (item.source === "site") {
        tab.items.delete(key);
        removed = true;
      }
    }
    if (tab.items.size === 0) this._tabs.delete(tabId);
    if (removed) this._changed(tabId);
  }

  removeTab(tabId) {
    this._tabs.delete(tabId);
  }

  hasSite(tabId) {
    const tab = this._tabs.get(tabId);
    if (!tab) return false;
    for (const item of tab.items.values()) if (isActiveSite(item)) return true;
    return false;
  }

  items(tabId) {
    return visibleItems([...(this._tabs.get(tabId)?.items.values() ?? [])]);
  }

  visibleAllItems() {
    return [...this._tabs.keys()].flatMap((tabId) => this.items(tabId).map((item) => [tabId, item]));
  }

  // What to probe again after the helper reconnects: the visible items, plus failed (non-DRM) site
  // items that a stream now hides, since their failure may only have been the helper being down.
  reprobeCandidates() {
    return [...this._tabs.entries()].flatMap(([tabId, tab]) => {
      const visible = this.items(tabId);
      const hiddenFailedSites = [...tab.items.values()].filter(
        (item) => item.source === "site" && !isActiveSite(item) && !visible.includes(item),
      );
      // Sites first: once a site is probing again it hides the streams, which then wait for it.
      return [...hiddenFailedSites, ...visible].map((item) => [tabId, item]);
    });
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
