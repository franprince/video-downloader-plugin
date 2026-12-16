// Projects internal TabStore and DownloadStore records to the fields read by the
// popup and filters state broadcasts to subscribed popup ports.

import { isLocalOrPrivateUrl, parseHttpUrl } from "./request.js";

const SAFE_THUMBNAIL_DATA_URL = /^data:image\/(jpeg|png|webp|gif);base64,[A-Za-z0-9+/]+={0,2}$/;

export function safeThumbnailDataUrl(value) {
  if (typeof value !== "string" || !SAFE_THUMBNAIL_DATA_URL.test(value)) return null;
  return value;
}

export function projectItem(item) {
  return {
    key: item.key,
    source: item.source,
    kind: item.kind,
    url: item.url,
    extractor: item.extractor,
    title: item.title,
    thumbnail: item.thumbnail,
    status: item.status,
    error: item.error,
    drm: item.drm,
    info: item.info
      ? {
          duration: item.info.duration,
          live: item.info.live,
          drm: item.info.drm,
          heights: item.info.heights,
        }
      : null,
  };
}

export function projectDownload(download) {
  const r = download.request || {};
  const projected = {
    downloadId: download.downloadId,
    itemKey: download.itemKey,
    title: download.title,
    thumbnail: download.thumbnail,
    duration: download.duration,
    height: download.height ?? null,
    state: download.state,
    percent: download.percent,
    speed: download.speed,
    path: download.path,
    error: download.error,
    request: {
      kind: r.kind,
      streamKind: r.streamKind,
      extractor: r.extractor,
      url: r.url,
    },
  };
  if (download.state === "cancelling") {
    projected.cancellingFrom = download.cancellingFrom ?? null;
  }
  return projected;
}

export function buildPopupState({ helper, items, downloads }) {
  return {
    type: "state",
    helper,
    items: items.map(projectItem),
    downloads: downloads.map(projectDownload),
  };
}

export function broadcastState(popups, stateFor, targetTabId = null) {
  const snapshots = new Map();
  for (const [port, tabId] of popups) {
    if (tabId === null) continue;
    if (targetTabId !== null && tabId !== targetTabId) continue;
    let state = snapshots.get(tabId);
    if (!snapshots.has(tabId)) {
      state = stateFor(tabId);
      snapshots.set(tabId, state);
    }
    try {
      port.postMessage(state);
    } catch {
      popups.delete(port);
    }
  }
}

export function broadcastProgress(popups, { downloadId, percent, speed }) {
  const msg = { type: "progress", downloadId, percent, speed };
  for (const [port, tabId] of popups) {
    if (tabId === null) continue;
    try {
      port.postMessage(msg);
    } catch {
      popups.delete(port);
    }
  }
}

export function createBadgeUpdater({ setBadgeText }) {
  const lastText = new Map(); // tabId -> last badge text sent

  function update(tabId, count) {
    const text = count ? String(count) : "";
    if (lastText.get(tabId) === text) return Promise.resolve(false);
    lastText.set(tabId, text);
    let result;
    try {
      result = setBadgeText({ tabId, text });
    } catch {
      if (lastText.get(tabId) === text) lastText.delete(tabId);
      return Promise.resolve(false);
    }
    return Promise.resolve(result).then(
      () => true,
      () => {
        if (lastText.get(tabId) === text) lastText.delete(tabId);
        return false;
      },
    );
  }

  function clear(tabId) {
    lastText.delete(tabId);
  }

  return { update, clear };
}

export function handleRevealRequest({ helper, downloads, popups, port, msg, warn = console.warn }) {
  const sendError = (message) => {
    warn("reveal failed:", message);
    if (!popups.has(port)) return;
    try {
      port.postMessage({ type: "reveal_error", downloadId: msg?.downloadId, message });
    } catch {
      popups.delete(port);
    }
  };

  const downloadId = msg?.downloadId;
  const download = typeof downloadId === "string" && downloadId ? downloads?.get(downloadId) : null;
  const path = typeof download?.path === "string" ? download.path.trim() : "";
  if (!download || download.state !== "done" || !path) {
    sendError("Download not found");
    return Promise.resolve();
  }

  return helper.request("reveal", { path: download.path }).catch((e) => {
    sendError(e?.message || "Could not open folder");
  });
}

export function handleCancelRequest({ downloads, helper, popups, port, msg, warn = console.warn }) {
  downloads.markCancelling(msg.downloadId);
  return helper.request("cancel", { downloadId: msg.downloadId }).catch((e) => {
    downloads.revertCancelling(msg.downloadId);
    const message = e?.message || "Could not cancel download";
    warn("cancel failed:", message);
    if (!popups.has(port)) return;
    try {
      port.postMessage({ type: "cancel_error", downloadId: msg.downloadId, message });
    } catch {
      popups.delete(port);
    }
  });
}

export function handleFetchThumbnailRequest({
  helper,
  popups,
  port,
  msg,
  cache = null,
  maxCacheSize = 64,
}) {
  const rawUrl = typeof msg?.url === "string" ? msg.url : null;
  const sendReply = (url, dataUrl) => {
    if (!popups.has(port)) return;
    try {
      port.postMessage({ type: "thumbnail", url, dataUrl });
    } catch {
      popups.delete(port);
    }
  };

  const parsed = rawUrl ? parseHttpUrl(rawUrl) : null;
  if (!parsed || isLocalOrPrivateUrl(parsed)) {
    sendReply(rawUrl, null);
    return Promise.resolve(null);
  }
  const url = parsed.href;

  if (helper.status?.status !== "ok") {
    sendReply(url, null);
    return Promise.resolve(null);
  }

  let promise = cache?.get(url);
  if (promise) {
    cache.delete(url);
    cache.set(url, promise);
  } else {
    promise = Promise.resolve()
      .then(() => helper.request("fetch_thumbnail", { url }))
      .then((res) => safeThumbnailDataUrl(res?.dataUrl))
      .catch(() => {
        if (cache?.get(url) === promise) cache.delete(url);
        return null;
      });
    if (cache) {
      cache.set(url, promise);
      while (cache.size > maxCacheSize) {
        const oldest = cache.keys().next().value;
        cache.delete(oldest);
      }
    }
  }

  return promise.then((dataUrl) => {
    sendReply(url, dataUrl);
    return dataUrl;
  });
}
