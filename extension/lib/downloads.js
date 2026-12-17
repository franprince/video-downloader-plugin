// Download rows (Download shape: see the plan's Shared contracts). The helper owns the
// running downloads; this mirrors their state for the popup and remembers finished ones.

const STORAGE_KEY = "downloads";
const KEEP_FINISHED = 20;
const ACTIVE = new Set(["downloading", "merging", "cancelling"]);
const FINISHED = new Set(["done", "error"]);
// Shown after a browser restart, but also after the extension is reloaded or updated.
const INTERRUPTED_ERROR = "This download was interrupted before it finished.";

function serializeForStorage(download) {
  if (!("cancellingFrom" in download)) return download;
  const { cancellingFrom, ...rest } = download;
  return rest;
}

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
    this._loading = null;
    this._persistPending = false;
  }

  onChange(fn) {
    this._listeners.push(fn);
  }

  load() {
    if (this._loading) return this._loading;
    this._loading = (async () => {
      let reconciled = false;
      try {
        const saved = (await this._storage.get(STORAGE_KEY))[STORAGE_KEY] || [];
        for (const saved_d of saved) {
          if (this._downloads.has(saved_d.downloadId)) continue;
          // Tab ids from an earlier session can belong to another tab now (even a private one),
          // and retry would read cookies through it, so restored rows forget theirs.
          const d = { ...saved_d, tabId: null };
          if (d.state === "cancelling") {
            // The user was already cancelling it: don't bring it back as a retryable error.
            reconciled = true;
          } else if (ACTIVE.has(d.state)) {
            const { cancellingFrom, ...rest } = d;
            this._downloads.set(d.downloadId, {
              ...rest,
              state: "error",
              error: INTERRUPTED_ERROR,
              speed: null,
              finishedAt: this._now(),
            });
            reconciled = true;
          } else {
            this._downloads.set(d.downloadId, d);
          }
        }
      } finally {
        this._loading = null;
      }
      if (reconciled || this._persistPending) {
        this._persistPending = false;
        this._persist();
      }
      this._changed();
    })();
    return this._loading;
  }

  _build({ item, tabId, height, incognito = false, request: { cookies, ...request } }) {
    // Cookies are collected fresh for each launch and never stored.
    const info = item.info || {};
    return {
      downloadId: request.downloadId,
      itemKey: item.key,
      tabId,
      incognito: Boolean(incognito),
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
    this._persist();
    this._changed();
    return download;
  }

  replace(oldDownloadId, params) {
    this._downloads.delete(oldDownloadId);
    const download = this._build(params);
    this._downloads.set(download.downloadId, download);
    this._persist();
    this._changed();
    return download;
  }

  get(downloadId) {
    return this._downloads.get(downloadId);
  }

  hasActiveItem(itemKey) {
    if (!itemKey) return false;
    for (const d of this._downloads.values()) {
      if (d.itemKey === itemKey && ACTIVE.has(d.state)) return true;
    }
    return false;
  }

  list() {
    return [...this._downloads.values()].sort((a, b) => b.createdAt - a.createdAt);
  }

  apply(event) {
    const d = this._downloads.get(event.downloadId);
    if (!d || FINISHED.has(d.state)) return;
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
        if (FINISHED.has(d.state)) return;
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
    this._persist();
    this._changed();
    return true;
  }

  revertCancelling(downloadId) {
    const d = this._downloads.get(downloadId);
    if (!d || d.state !== "cancelling") return false;
    const prevState = d.cancellingFrom;
    delete d.cancellingFrom;
    d.state = prevState || "downloading";
    this._persist();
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
    for (const [id, d] of this._downloads) {
      if (d.state === "cancelling") {
        this._downloads.delete(id);
        changed = true;
      } else if (ACTIVE.has(d.state)) {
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
    if (this._loading) {
      this._persistPending = true;
      return;
    }
    const finished = [...this._downloads.values()]
      .filter((d) => FINISHED.has(d.state))
      .sort((a, b) => b.finishedAt - a.finishedAt);
    for (const old of finished.slice(KEEP_FINISHED)) this._downloads.delete(old.downloadId);
    const active = [...this._downloads.values()]
      .filter((d) => ACTIVE.has(d.state) && !d.incognito)
      .sort((a, b) => b.createdAt - a.createdAt);
    const persisted = [
      ...active,
      ...finished.slice(0, KEEP_FINISHED).filter((d) => !d.incognito),
    ].map(serializeForStorage);
    this._storage.set({ [STORAGE_KEY]: persisted }).catch((e) => console.error("saving downloads failed", e));
  }

  _changed(change) {
    this._listeners.forEach((fn) => fn(change));
  }
}
