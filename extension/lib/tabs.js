// Per-tab list of detected videos (Item shape: see the plan's Shared contracts).

const MULTIPLE = Symbol("multiple");
const MANIFEST_KINDS = new Set(["hls", "dash"]);
const MAX_EVICTIONS_PER_TAB = 5;
const SERIES_MIN = 3;
const MAX_SERIES_PATTERNS = 64;

// The URL with the last number of its file name replaced, query dropped: chunks of one rendition
// ("seg/720p/00012.m4v?sig=a", "seg/720p/00013.m4v?sig=b") share it.
function seriesPattern(url) {
  let parsed;
  try {
    parsed = new URL(url);
  } catch {
    return null;
  }
  const slash = parsed.pathname.lastIndexOf("/");
  const name = parsed.pathname.slice(slash + 1);
  const dot = name.lastIndexOf(".");
  const [stem, ext] = dot > 0 ? [name.slice(0, dot), name.slice(dot)] : [name, ""];
  const match = /^(.*?)(\d+)(\D*)$/.exec(stem); // the last number of the name, not of ".m4v"
  if (!match) return null;
  return `${parsed.origin}${parsed.pathname.slice(0, slash + 1)}${match[1]}#${match[3]}${ext}`;
}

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

  // A tab with no items is dropped, unless it remembers chunk series or evictions for this page.
  _dropIfEmpty(tabId, tab) {
    if (tab.items.size === 0 && !tab.series?.size && !tab.evictions) this._tabs.delete(tabId);
  }

  _streamCount(tab) {
    let count = 0;
    for (const entry of tab.items.values()) {
      if (entry.source === "stream") count++;
    }
    return count;
  }

  // At the cap, room is made only for an HLS/DASH manifest (the real video behind a flood of
  // progressive chunks), and only a few times per tab: evicting for every new URL would re-probe
  // without end (e.g. a live stream whose playlist URLs change on each reload).
  _evictionKey(tab, kind) {
    if (!MANIFEST_KINDS.has(kind) || (tab.evictions ?? 0) >= MAX_EVICTIONS_PER_TAB) return null;
    const childOwner = buildChildOwners(tab.items.values());
    let failedKey = null;
    let fileKey = null;
    for (const [key, entry] of tab.items) {
      if (entry.source !== "stream") continue;
      const owner = childOwner.get(entry.url);
      if (owner !== undefined && owner !== entry) return key; // covered by its master playlist
      if (failedKey === null && entry.status === "failed") failedKey = key;
      if (fileKey === null && entry.kind === "file") fileKey = key;
    }
    return failedKey ?? fileKey;
  }

  // Numbered chunks (".../720p/12.m4v", "00013.mp4") look like whole files one at a time; three
  // URLs on a tab that differ only by their last number are taken as a series of chunks. Files a
  // <video> element loads itself (lesson-1.mp4, lesson-2.mp4, …) are never chunks: players fetch
  // chunks by script.
  _seriesState(tab, item) {
    if (item.source !== "stream" || item.kind !== "file" || item.mediaElement) return null;
    const pattern = seriesPattern(item.url);
    if (!pattern) return null;
    return { pattern, entry: tab?.series?.get(pattern) ?? null };
  }

  _canAdd(tabId, key, source, kind, mediaElement = false) {
    const existing = this._tabs.get(tabId);
    if (existing?.items.has(key)) return false;
    if (source === "stream") {
      if (this._maxStreams <= 0) return false;
      if (this._seriesState(existing, { source, kind, url: key, mediaElement })?.entry?.confirmed) return false;
      if (existing && this._streamCount(existing) >= this._maxStreams) {
        return this._evictionKey(existing, kind) !== null;
      }
    }
    return true;
  }

  canAddStream(tabId, url, kind, mediaElement = false) {
    return this._canAdd(tabId, url, "stream", kind, mediaElement);
  }

  _add(tabId, item) {
    const existing = this._tabs.get(tabId);
    if (existing?.items.has(item.key)) return null;
    if (item.source === "stream") {
      if (this._maxStreams <= 0) return null;
      const series = this._seriesState(existing, item);
      if (series?.entry?.confirmed) return null;
      if (series) {
        const tab = this._tab(tabId);
        tab.series ??= new Map();
        const entry = series.entry ?? { keys: [], confirmed: false };
        tab.series.delete(series.pattern); // re-insert: the map keeps the most recent patterns
        tab.series.set(series.pattern, entry);
        if (tab.series.size > MAX_SERIES_PATTERNS) tab.series.delete(tab.series.keys().next().value);
        entry.keys.push(item.key);
        if (entry.keys.length >= SERIES_MIN) {
          entry.confirmed = true;
          let removed = false;
          for (const key of entry.keys) removed = tab.items.delete(key) || removed;
          entry.keys = [];
          if (removed) this._changed(tabId);
          return null;
        }
      }
      const tab = this._tabs.get(tabId);
      if (tab && this._streamCount(tab) >= this._maxStreams) {
        const evictKey = this._evictionKey(tab, item.kind);
        if (evictKey === null) return null;
        tab.items.delete(evictKey);
        tab.evictions = (tab.evictions ?? 0) + 1;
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
  addStream(tabId, { kind, url, size, headers, pageUrl, title, mediaElement = false }) {
    return this._add(tabId, baseItem({
      key: url, source: "stream", kind, url, size, pageUrl, headers: headers || {}, title: title || "",
      ...(mediaElement ? { mediaElement: true } : {}),
    }));
  }

  addSite(tabId, { url, pageUrl, referer, extractor, title, frameId = 0 } = {}) {
    return this._add(tabId, baseItem({
      key: url, source: "site", kind: "site", url, pageUrl, referer, extractor, frameId,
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
      this._dropIfEmpty(tabId, tab);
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
    this._dropIfEmpty(tabId, tab);
    if (removed) this._changed(tabId);
  }

  // Clears site items belonging to a specific frame (e.g. a subframe navigating independently).
  resetFrame(tabId, frameId) {
    const tab = this._tabs.get(tabId);
    if (!tab) return;
    let removed = false;
    for (const [key, item] of tab.items) {
      if (item.source === "site" && item.frameId === frameId) {
        tab.items.delete(key);
        removed = true;
      }
    }
    this._dropIfEmpty(tabId, tab);
    if (removed) this._changed(tabId);
  }

  // A main-frame SPA route transition: clears the site items; streams stay (a stream fetched just
  // before pushState is never requested again).
  resetRoute(tabId) {
    this.resetSite(tabId);
  }

  // Updates stored pageUrl metadata after a cosmetic main-frame URL rewrite.
  updatePageUrl(tabId, pageUrl) {
    if (!pageUrl) return;
    const tab = this._tabs.get(tabId);
    if (!tab) return;
    for (const item of tab.items.values()) {
      item.pageUrl = pageUrl;
    }
  }

  getFrameUrl(tabId, frameId = 0) {
    const tab = this._tabs.get(tabId);
    if (!tab) return null;
    for (const item of tab.items.values()) {
      if (item.source === "site" && item.frameId === frameId) return item.url;
    }
    if (frameId === 0) {
      for (const item of tab.items.values()) {
        if (item.pageUrl) return item.pageUrl;
      }
    }
    return null;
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
