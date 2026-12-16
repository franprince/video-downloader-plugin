// Per-tab cache of authoritative cookie store IDs with single-flight refresh.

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
    await refresh();
    return cache.get(tabId) ?? null;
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

  return { get, clear };
}
