// Projects internal TabStore and DownloadStore records to the fields read by the
// popup and filters state broadcasts to subscribed popup ports.

import { safeThumbnailDataUrl } from "./thumbnail.js";
import { isLocalOrPrivateUrl, parseHttpUrl } from "./url.js";

export { safeThumbnailDataUrl };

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

export function postToPopup(popups, port, message) {
  if (!popups.has(port)) return;
  try {
    port.postMessage(message);
  } catch {
    popups.delete(port);
  }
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
    postToPopup(popups, port, state);
  }
}

export function broadcastProgress(popups, { downloadId, percent, speed }) {
  const msg = { type: "progress", downloadId, percent, speed };
  for (const [port, tabId] of popups) {
    if (tabId === null) continue;
    postToPopup(popups, port, msg);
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
    postToPopup(popups, port, { type: "reveal_error", downloadId: msg?.downloadId, message });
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

export function handleCancelRequest({ downloadController, downloads, helper, popups, port, msg, warn = console.warn }) {
  let request;
  if (downloadController) {
    request = downloadController.cancel(msg.downloadId);
  } else {
    if (!downloads.markCancelling(msg.downloadId)) return Promise.resolve();
    request = helper.request("cancel", { downloadId: msg.downloadId }).catch((e) => {
      downloads.revertCancelling(msg.downloadId);
      throw e;
    });
  }
  return request.catch((e) => {
    const message = e?.message || "Could not cancel download";
    warn("cancel failed:", message);
    postToPopup(popups, port, { type: "cancel_error", downloadId: msg.downloadId, message });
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
    postToPopup(popups, port, { type: "thumbnail", url, dataUrl });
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

export async function validateTabId(tabId, { getTab, inIncognitoContext } = {}) {
  if (!Number.isInteger(tabId) || tabId < 0 || typeof getTab !== "function") {
    return false;
  }
  try {
    const tab = await getTab(tabId);
    if (!tab || tab.id !== tabId) return false;
    if (
      typeof inIncognitoContext === "boolean" &&
      typeof tab.incognito === "boolean" &&
      tab.incognito !== inIncognitoContext
    ) {
      return false;
    }
    return true;
  } catch {
    return false;
  }
}

export function createPopupMessageHandler({
  popups,
  tabs,
  downloads,
  downloadController,
  helper,
  fetchedThumbnails,
  stateFor,
  startDownload,
  retry,
  probe,
  startHelper,
  getTab,
  inIncognitoContext,
}) {
  return async function handlePopup(port, msg) {
    if (!msg || typeof msg !== "object") return;
    switch (msg.type) {
      case "subscribe": {
        const valid = await validateTabId(msg.tabId, { getTab, inIncognitoContext });
        if (!popups.has(port)) return;
        if (valid) {
          popups.set(port, msg.tabId);
          postToPopup(popups, port, stateFor(msg.tabId));
        } else {
          popups.set(port, -1);
          postToPopup(popups, port, stateFor(-1, []));
        }
        break;
      }
      case "download": {
        const valid = await validateTabId(msg.tabId, { getTab, inIncognitoContext });
        if (!valid) return;
        // A dropped request (already downloading, no longer probed) still gets a state reply, so the
        // popup's double-click guard is released.
        if (downloadController) {
          const download = await downloadController.startDownload(msg.tabId, msg.key, msg.height);
          if (!download && popups.has(port)) postToPopup(popups, port, stateFor(popups.get(port)));
        } else if (startDownload) {
          startDownload(msg.tabId, msg.key, msg.height);
        }
        break;
      }
      case "cancel":
        handleCancelRequest({ downloadController, downloads, helper, popups, port, msg });
        break;
      case "retry":
        if (downloadController) {
          if (!downloadController.retry(msg.downloadId) && popups.has(port)) {
            postToPopup(popups, port, stateFor(popups.get(port)));
          }
        } else if (retry) {
          retry(msg.downloadId);
        }
        break;
      case "reprobe": {
        const valid = await validateTabId(msg.tabId, { getTab, inIncognitoContext });
        if (!valid) return;
        const item = tabs.get(msg.tabId, msg.key);
        if (!item) break;
        tabs.setProbing(msg.tabId, msg.key);
        probe(msg.tabId, item, { priority: true });
        break;
      }
      case "reveal":
        handleRevealRequest({ helper, downloads, popups, port, msg });
        break;
      case "fetch_thumbnail":
        handleFetchThumbnailRequest({ helper, popups, port, msg, cache: fetchedThumbnails });
        break;
      case "dismiss":
        downloads.dismiss(msg.downloadId);
        break;
      case "clearFinished":
        downloads.clearFinished();
        break;
      case "reconnect":
        startHelper();
        break;
    }
  };
}

export function createPopupPortConnector({
  popups,
  handlePopup,
  ready = Promise.resolve(),
  onError = (e) => console.error("popup message failed", e),
}) {
  const readyBarrier = Promise.resolve(ready).catch(() => {});

  return function onConnect(port) {
    if (port.name !== "popup") return;
    popups.set(port, null);
    let queue = readyBarrier;
    port.onDisconnect.addListener(() => {
      popups.delete(port);
    });
    port.onMessage.addListener((msg) => {
      queue = queue.then(() => {
        if (!popups.has(port)) return;
        return Promise.resolve(handlePopup(port, msg)).catch(onError);
      });
    });
  };
}
