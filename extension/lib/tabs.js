// Per-tab list of detected videos (Item shape: see the plan's Shared contracts).

// Which items the popup and badge show: site matches (path A) win over sniffed
// streams (path B), and a master playlist hides the media playlists it lists.
export function visibleItems(items) {
  const hasSite = items.some((i) => i.source === "site");
  const isChildOfAnother = (item) =>
    items.some((other) => other !== item && other.info?.childUrls?.includes(item.url));
  return [
    ...items.filter((i) => i.source === "site"),
    ...items.filter((i) => i.source === "stream" && !hasSite && !isChildOfAnother(i)),
  ];
}

function baseItem(fields) {
  return {
    referer: null, headers: {}, extractor: null, title: "", thumbnail: null,
    status: "probing", info: null, error: null, drm: false, ...fields,
  };
}

export class TabStore {
  constructor() {
    this._tabs = new Map(); // tabId -> {items: Map<key, Item>, meta: {title, thumbnail}}
    this._listeners = [];
  }

  onChange(fn) {
    this._listeners.push(fn);
  }

  _tab(tabId) {
    let tab = this._tabs.get(tabId);
    if (!tab) {
      tab = { items: new Map(), meta: { title: "", thumbnail: null } };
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
    tab.items.set(item.key, item);
    this._changed(tabId);
    return item;
  }

  addStream(tabId, { kind, url, size, headers, pageUrl }) {
    const { meta } = this._tab(tabId);
    return this._add(tabId, baseItem({
      key: url, source: "stream", kind, url, size, pageUrl, headers: headers || {},
      title: meta.title, thumbnail: meta.thumbnail,
    }));
  }

  addSite(tabId, { url, pageUrl, referer, extractor }) {
    return this._add(tabId, baseItem({ key: url, source: "site", kind: "site", url, pageUrl, referer, extractor, title: url }));
  }

  get(tabId, key) {
    return this._tabs.get(tabId)?.items.get(key);
  }

  setProbing(tabId, key) {
    const item = this.get(tabId, key);
    if (!item) return;
    Object.assign(item, { status: "probing", error: null, drm: false });
    this._changed(tabId);
  }

  setProbe(tabId, key, { ok, info, error, drm }) {
    const item = this.get(tabId, key);
    if (!item) return;
    if (ok && info.isPlaylist) {
      this._tabs.get(tabId).items.delete(key);
    } else if (ok) {
      Object.assign(item, { status: "ready", info, error: null, drm: false });
      if (item.source === "site") {
        item.title = info.title || item.url;
        item.thumbnail = info.thumbnail || null;
      }
    } else {
      Object.assign(item, { status: "failed", error: error || "Couldn't check this video", drm: !!drm });
    }
    this._changed(tabId);
  }

  setPageMeta(tabId, { title, thumbnail }) {
    const tab = this._tab(tabId);
    tab.meta = { title: title || "", thumbnail: thumbnail || null };
    for (const item of tab.items.values()) {
      if (item.source === "stream") Object.assign(item, { title: tab.meta.title, thumbnail: tab.meta.thumbnail });
    }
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

  items(tabId) {
    return visibleItems([...(this._tabs.get(tabId)?.items.values() ?? [])]);
  }

  count(tabId) {
    return this.items(tabId).length;
  }

  allItems() {
    return [...this._tabs].flatMap(([tabId, tab]) => [...tab.items.values()].map((item) => [tabId, item]));
  }
}
