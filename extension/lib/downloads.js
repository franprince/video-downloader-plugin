// Download rows (Download shape: see the plan's Shared contracts). The helper owns the
// running downloads; this mirrors their state for the popup and remembers finished ones.

import { requestFields } from "./probe.js";

const STORAGE_KEY = "downloads";
const KEEP_FINISHED = 20;
const FINISHED = new Set(["done", "error"]);

export function resolveDownloadHeight(item, height) {
  return height ?? item?.info?.heights?.[0] ?? null;
}

export class DownloadStore {
  constructor({ storage, now = Date.now }) {
    this._storage = storage;
    this._now = now;
    this._downloads = new Map();
    this._listeners = [];
  }

  onChange(fn) {
    this._listeners.push(fn);
  }

  async load() {
    const saved = (await this._storage.get(STORAGE_KEY))[STORAGE_KEY] || [];
    for (const d of saved) if (!this._downloads.has(d.downloadId)) this._downloads.set(d.downloadId, d);
    this._changed();
  }

  _build({ item, tabId, height, request: { cookies, ...request } }) {
    // Cookies are collected fresh for each launch and never stored.
    const info = item.info || {};
    return {
      downloadId: request.downloadId,
      itemKey: item.key,
      tabId,
      title: info.title || item.title,
      thumbnail: info.thumbnail || item.thumbnail || null,
      duration: info.duration ?? null,
      height: resolveDownloadHeight(item, height),
      state: "downloading",
      percent: 0,
      speed: null,
      path: null,
      error: null,
      request,
      createdAt: this._now(),
      finishedAt: null,
    };
  }

  create(params) {
    const download = this._build(params);
    this._downloads.set(download.downloadId, download);
    this._changed();
    return download;
  }

  replace(oldDownloadId, params) {
    const removed = this._downloads.delete(oldDownloadId);
    const download = this._build(params);
    this._downloads.set(download.downloadId, download);
    if (removed) this._persist();
    this._changed();
    return download;
  }

  get(downloadId) {
    return this._downloads.get(downloadId);
  }

  list() {
    return [...this._downloads.values()].sort((a, b) => b.createdAt - a.createdAt);
  }

  apply(event) {
    const d = this._downloads.get(event.downloadId);
    if (!d) return;
    let change;
    switch (event.event) {
      case "progress": {
        if (d.state === "cancelling") return;
        const steadyProgress = d.state === "downloading";
        Object.assign(d, { state: "downloading", percent: event.percent, speed: event.speed });
        if (steadyProgress) {
          change = { type: "progress", downloadId: d.downloadId, percent: d.percent, speed: d.speed };
        }
        break;
      }
      case "merging":
        if (d.state === "cancelling") return;
        d.state = "merging";
        break;
      case "done":
        delete d.cancellingFrom;
        Object.assign(d, { state: "done", path: event.path, percent: 100, finishedAt: this._now() });
        break;
      case "error":
        delete d.cancellingFrom;
        Object.assign(d, { state: "error", error: event.message, finishedAt: this._now() });
        break;
      case "cancelled":
        this._downloads.delete(d.downloadId);
        break;
      default:
        return;
    }
    if (event.event !== "progress" && event.event !== "merging") this._persist();
    this._changed(change);
  }

  markCancelling(downloadId) {
    const d = this._downloads.get(downloadId);
    if (!d || (d.state !== "downloading" && d.state !== "merging")) return false;
    d.cancellingFrom = d.state;
    d.state = "cancelling";
    this._changed();
    return true;
  }

  revertCancelling(downloadId) {
    const d = this._downloads.get(downloadId);
    if (!d || d.state !== "cancelling") return false;
    const prevState = d.cancellingFrom;
    delete d.cancellingFrom;
    d.state = prevState || "downloading";
    this._changed();
    return true;
  }

  dismiss(downloadId) {
    if (!this._downloads.delete(downloadId)) return;
    this._persist();
    this._changed();
  }

  clearFinished() {
    let changed = false;
    for (const [id, d] of this._downloads) {
      if (FINISHED.has(d.state)) {
        this._downloads.delete(id);
        changed = true;
      }
    }
    if (!changed) return;
    this._persist();
    this._changed();
  }

  failActive(message) {
    let changed = false;
    for (const d of this._downloads.values()) {
      if (d.state === "downloading" || d.state === "merging" || d.state === "cancelling") {
        delete d.cancellingFrom;
        Object.assign(d, { state: "error", error: message, finishedAt: this._now() });
        changed = true;
      }
    }
    if (!changed) return;
    this._persist();
    this._changed();
  }

  _persist() {
    const finished = [...this._downloads.values()]
      .filter((d) => FINISHED.has(d.state))
      .sort((a, b) => b.finishedAt - a.finishedAt);
    for (const old of finished.slice(KEEP_FINISHED)) this._downloads.delete(old.downloadId);
    this._storage.set({ [STORAGE_KEY]: finished.slice(0, KEEP_FINISHED) }).catch((e) => console.error("saving downloads failed", e));
  }

  _changed(change) {
    this._listeners.forEach((fn) => fn(change));
  }
}

export function createDownloadController({
  tabs,
  downloads,
  helper,
  collectCookies,
  resolveTabContext,
  randomUUID = () => crypto.randomUUID(),
}) {
  async function startDownload(tabId, key, height) {
    const item = tabs.get(tabId, key);
    if (!item?.info) return;
    const context = resolveTabContext
      ? await Promise.resolve().then(() => resolveTabContext(tabId)).catch(() => null)
      : null;
    const request = {
      downloadId: randomUUID(),
      ...requestFields(item),
      // The probe may have switched URL (e.g. vimeo.com page -> embed player); download what worked.
      url: item.info.url || item.url,
      referer: item.info.referer ?? item.referer,
      title: item.info.title || item.title,
      height: height ?? null,
      useCookies: !!item.info.useCookies,
      cookieStoreId: context?.cookieStoreId ?? null,
    };
    if (typeof context?.incognito === "boolean") {
      request.incognito = context.incognito;
    }
    const displayHeight = resolveDownloadHeight(item, height);
    downloads.create({ item, tabId, height: displayHeight, request });
    await launch(request, tabId);
  }

  async function launch(request, tabId, { verifyStore = false } = {}) {
    try {
      const cookies = request.useCookies
        ? await collectCookies({
          targetUrl: request.url,
          pageUrl: request.pageUrl,
          tabId,
          cookieStoreId: request.cookieStoreId,
          verifyStore,
        })
        : [];
      await helper.request("download", { ...request, cookies });
    } catch (err) {
      downloads.apply({ event: "error", downloadId: request.downloadId, message: err.message });
    }
  }

  function retry(downloadId) {
    const old = downloads.get(downloadId);
    if (!old) return;
    const request = { ...old.request, downloadId: randomUUID() };
    const item = {
      key: old.itemKey,
      title: old.title,
      thumbnail: old.thumbnail,
      info: { title: old.title, thumbnail: old.thumbnail, duration: old.duration },
    };
    downloads.replace(downloadId, { item, tabId: old.tabId, height: old.height, request });
    return launch(request, old.tabId, { verifyStore: true });
  }

  return { startDownload, launch, retry };
}
