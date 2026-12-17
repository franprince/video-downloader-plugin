// Download rows (Download shape: see the plan's Shared contracts). The helper owns the
// running downloads; this mirrors their state for the popup and remembers finished ones.

const STORAGE_KEY = "downloads";
const KEEP_FINISHED = 20;
const FINISHED = new Set(["done", "error"]);

function isStorageArea(candidate) {
  return Boolean(candidate && typeof candidate.get === "function" && typeof candidate.set === "function");
}

export function createMemoryStorage() {
  const data = new Map();
  return {
    async get(key) {
      return data.has(key) ? { [key]: structuredClone(data.get(key)) } : {};
    },
    async set(items) {
      for (const [key, value] of Object.entries(items)) {
        data.set(key, structuredClone(value));
      }
    },
  };
}

export function selectDownloadStorage({
  inIncognitoContext = Boolean(globalThis.chrome?.extension?.inIncognitoContext),
  storage = globalThis.chrome?.storage,
} = {}) {
  if (inIncognitoContext) {
    return isStorageArea(storage?.session) ? storage.session : createMemoryStorage();
  }
  return isStorageArea(storage?.local) ? storage.local : createMemoryStorage();
}

export function resolveDownloadHeight(item, height) {
  return height ?? item?.info?.heights?.[0] ?? null;
}

export class DownloadStore {
  constructor({ storage, now = Date.now, inIncognitoContext } = {}) {
    this._storage = storage ?? selectDownloadStorage(
      inIncognitoContext === undefined ? {} : { inIncognitoContext },
    );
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
