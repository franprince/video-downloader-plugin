// Per-tab cache of authoritative cookie store IDs with single-flight refresh.

import { cookieUrlsForRequest, wireCookies } from "./request.js";

export function createCookieStoreCache({ getAllCookieStores }) {
  const cache = new Map(); // tabId -> storeId
  let activeRefresh = null; // { promise: Promise<void>, removed: Set<number>, clearedAll: boolean }

  function refresh() {
    if (activeRefresh) return activeRefresh.promise;
    const state = {
      promise: null,
      removed: new Set(),
      clearedAll: false,
    };
    let raw;
    try {
      raw = Promise.resolve(getAllCookieStores());
    } catch {
      raw = Promise.resolve(undefined);
    }
    state.promise = raw
      .catch(() => undefined)
      .then((stores) => {
        if (!Array.isArray(stores) || state.clearedAll) return;
        for (const store of stores) {
          if (store?.id == null || !Array.isArray(store.tabIds)) continue;
          for (const id of store.tabIds) {
            if (!state.removed.has(id)) {
              cache.set(id, store.id);
            }
          }
        }
      })
      .finally(() => {
        if (activeRefresh === state) activeRefresh = null;
      });
    activeRefresh = state;
    return state.promise;
  }

  async function get(tabId) {
    if (!Number.isInteger(tabId) || tabId < 0) return null;
    if (cache.has(tabId)) return cache.get(tabId);
    const inFlight = activeRefresh;
    await refresh();
    if (cache.has(tabId)) return cache.get(tabId);
    if (inFlight && !inFlight.clearedAll && !inFlight.removed.has(tabId)) {
      await refresh();
      if (cache.has(tabId)) return cache.get(tabId);
    }
    return null;
  }

  async function hasStore(storeId) {
    if (typeof storeId !== "string" || !storeId) return false;
    let stores;
    try {
      stores = await getAllCookieStores();
    } catch {
      return false;
    }
    if (!Array.isArray(stores)) return false;
    return stores.some((store) => store?.id === storeId);
  }

  function clear(tabId) {
    if (tabId === undefined) {
      cache.clear();
      if (activeRefresh) activeRefresh.clearedAll = true;
      return;
    }
    cache.delete(tabId);
    if (activeRefresh) activeRefresh.removed.add(tabId);
  }

  return { get, hasStore, clear };
}

export function createCookieCollector({ cookieStoreCache, getAllCookies }) {
  return async function collectCookies({
    targetUrl,
    pageUrl,
    tabId,
    cookieStoreId: explicitStoreId,
    verifyStore = false,
  } = {}) {
    const urls = cookieUrlsForRequest({ targetUrl, pageUrl });
    if (!urls.length) return [];

    let storeId;
    if (verifyStore) {
      if (typeof explicitStoreId === "string" && explicitStoreId) {
        const active = await cookieStoreCache.hasStore(explicitStoreId);
        if (!active) return [];
        storeId = explicitStoreId;
      } else if (explicitStoreId === undefined) {
        storeId = await cookieStoreCache.get(tabId);
        if (storeId == null) return [];
      } else {
        return [];
      }
    } else if (explicitStoreId !== undefined) {
      if (typeof explicitStoreId !== "string" || !explicitStoreId) return [];
      storeId = explicitStoreId;
    } else {
      storeId = await cookieStoreCache.get(tabId);
      if (storeId == null) return [];
    }

    const lists = await Promise.all(
      urls.map((url) => Promise.resolve().then(() => getAllCookies({ url, storeId })).catch(() => [])),
    );
    return wireCookies(lists.flat(), { targetUrl, pageUrl });
  };
}
