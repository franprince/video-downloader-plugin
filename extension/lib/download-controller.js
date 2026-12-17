// Coordinates download start, cookie preparation, cancellation, and retry.

import { resolveDownloadHeight } from "./downloads.js";
import { requestFields } from "./probe.js";

export function createDownloadController({
  tabs,
  downloads,
  helper,
  collectCookies,
  resolveTabContext = null,
  isIncognitoTab = async () => false,
  randomUUID = () => crypto.randomUUID(),
}) {
  const launches = new Map(); // downloadId -> { phase: "preparing" | "dispatched", cancelled: boolean }

  async function launch(request, tabId, { verifyStore = false } = {}) {
    const entry = { phase: request.useCookies ? "preparing" : "dispatched", cancelled: false };
    launches.set(request.downloadId, entry);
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
      if (entry.cancelled) return;
      entry.phase = "dispatched";
      await helper.request("download", { ...request, cookies });
    } catch (err) {
      if (entry.cancelled) return;
      downloads.apply({
        event: "error",
        downloadId: request.downloadId,
        message: err?.message || String(err),
      });
    } finally {
      if (launches.get(request.downloadId) === entry) {
        launches.delete(request.downloadId);
      }
    }
  }

  async function startDownload(tabId, key, height) {
    if (!tabs.get(tabId, key)?.info) return null;
    const context = resolveTabContext
      ? await Promise.resolve().then(() => resolveTabContext(tabId)).catch(() => null)
      : null;
    const incognito = typeof context?.incognito === "boolean"
      ? context.incognito
      : Boolean(await isIncognitoTab(tabId));
    // From here to create() there is no await, so two quick clicks can't both pass the check.
    const item = tabs.get(tabId, key);
    if (!item?.info) return null;
    if (downloads.hasActiveItem(item.key)) return null;
    const request = {
      downloadId: randomUUID(),
      ...requestFields(item),
      // The probe may have switched URL (e.g. vimeo.com page -> embed player); download what worked.
      url: item.info.url || item.url,
      referer: item.info.referer ?? item.referer,
      title: item.info.title || item.title,
      height: height ?? null,
      useCookies: !!item.info.useCookies,
    };
    if (resolveTabContext) {
      request.cookieStoreId = context?.cookieStoreId ?? null;
      if (typeof context?.incognito === "boolean") {
        request.incognito = context.incognito;
      }
    }
    const displayHeight = resolveDownloadHeight(item, height);
    const download = downloads.create({ item, tabId, height: displayHeight, incognito, request });
    launch(request, tabId);
    return download;
  }

  function cancel(downloadId) {
    const entry = launches.get(downloadId);
    if (!downloads.markCancelling(downloadId)) return Promise.resolve(false);
    if (entry?.phase === "preparing") {
      entry.cancelled = true;
      launches.delete(downloadId);
      downloads.apply({ event: "cancelled", downloadId });
      return Promise.resolve(true);
    }
    return helper.request("cancel", { downloadId }).then(
      () => true,
      (err) => {
        downloads.revertCancelling(downloadId);
        throw err;
      },
    );
  }

  function retry(downloadId) {
    const old = downloads.get(downloadId);
    if (!old || old.state !== "error") return null;
    if (downloads.hasActiveItem(old.itemKey)) return null;
    const request = { ...old.request, downloadId: randomUUID() };
    const item = {
      key: old.itemKey,
      title: old.title,
      thumbnail: old.thumbnail,
      info: { title: old.title, thumbnail: old.thumbnail, duration: old.duration },
    };
    const download = downloads.replace(downloadId, {
      item,
      tabId: old.tabId,
      height: old.height,
      incognito: Boolean(old.incognito),
      request,
    });
    launch(request, old.tabId, { verifyStore: true });
    return download;
  }

  function clear() {
    for (const entry of launches.values()) {
      entry.cancelled = true;
    }
    launches.clear();
  }

  return {
    startDownload,
    cancel,
    retry,
    clear,
  };
}
