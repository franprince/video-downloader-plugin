// Bounded priority scheduler and exact-URL in-flight deduplication for helper "match" IPCs.

import { isLocalOrPrivateUrl } from "./request.js";

export const MAX_CONCURRENT_MATCHES = 1;
export const MAX_MATCH_CACHE = 500;

export const MATCH_PRIORITY = Object.freeze({
  ACTIVE_MAIN: 0,
  ACTIVE_SUBFRAME: 1,
  BACKGROUND_MAIN: 2,
  BACKGROUND_SUBFRAME: 3,
});

export function matchPriority({ active = false, frameId = 0 } = {}) {
  if (active) {
    return frameId === 0 ? MATCH_PRIORITY.ACTIVE_MAIN : MATCH_PRIORITY.ACTIVE_SUBFRAME;
  }
  return frameId === 0 ? MATCH_PRIORITY.BACKGROUND_MAIN : MATCH_PRIORITY.BACKGROUND_SUBFRAME;
}

function recomputePriority(entry) {
  let best = MATCH_PRIORITY.BACKGROUND_SUBFRAME;
  for (const waiter of entry.waiters) {
    if (waiter.priority < best) best = waiter.priority;
  }
  entry.priority = best;
}

export class MatchScheduler {
  constructor({
    maxConcurrent = MAX_CONCURRENT_MATCHES,
    maxCacheSize = MAX_MATCH_CACHE,
    cache = new Map(),
    runMatch,
  }) {
    this._maxConcurrent = Math.max(1, maxConcurrent);
    this._maxCacheSize = maxCacheSize;
    this._cache = cache;
    this._runMatch = runMatch;
    this._inFlightByUrl = new Map(); // url -> Entry
    this._queuedByUrl = new Map(); // url -> Entry
    this._queue = []; // Entry[]
    this._activeCount = 0;
    this._nextSeq = 1;
    this._tabGenerations = new Map(); // tabId -> number
  }

  match(url, { tabId = null, frameId = 0, priority = MATCH_PRIORITY.BACKGROUND_MAIN } = {}) {
    if (this._cache.has(url)) {
      return Promise.resolve(this._cache.get(url));
    }

    let resolve, reject;
    const promise = new Promise((res, rej) => {
      resolve = res;
      reject = rej;
    });
    const waiter = { tabId, frameId, priority, resolve, reject };

    const existingInFlight = this._inFlightByUrl.get(url);
    if (existingInFlight) {
      existingInFlight.waiters.push(waiter);
      return promise;
    }

    const existingQueued = this._queuedByUrl.get(url);
    if (existingQueued) {
      existingQueued.waiters.push(waiter);
      if (priority < existingQueued.priority) {
        existingQueued.priority = priority;
      }
      return promise;
    }

    const entry = {
      url,
      priority,
      seq: this._nextSeq++,
      waiters: [waiter],
      cleared: false,
    };

    if (this._activeCount < this._maxConcurrent) {
      this._start(entry);
    } else {
      this._queue.push(entry);
      this._queuedByUrl.set(url, entry);
    }

    return promise;
  }

  promoteTab(tabId) {
    this._updateTabPriority(tabId, true);
  }

  demoteTab(tabId) {
    this._updateTabPriority(tabId, false);
  }

  _updateTabPriority(tabId, active) {
    for (const entry of this._queue) {
      let changed = false;
      for (const waiter of entry.waiters) {
        if (waiter.tabId === tabId) {
          const next = matchPriority({ active, frameId: waiter.frameId });
          if (waiter.priority !== next) {
            waiter.priority = next;
            changed = true;
          }
        }
      }
      if (changed) recomputePriority(entry);
    }
  }

  cancelTab(tabId) {
    this._tabGenerations.set(tabId, (this._tabGenerations.get(tabId) ?? 0) + 1);

    for (let i = this._queue.length - 1; i >= 0; i--) {
      const entry = this._queue[i];
      const kept = [];
      for (const waiter of entry.waiters) {
        if (waiter.tabId === tabId) {
          waiter.resolve(null);
        } else {
          kept.push(waiter);
        }
      }
      if (kept.length === 0) {
        this._queue.splice(i, 1);
        this._queuedByUrl.delete(entry.url);
      } else if (kept.length !== entry.waiters.length) {
        entry.waiters = kept;
        recomputePriority(entry);
      }
    }

    for (const entry of this._inFlightByUrl.values()) {
      const kept = [];
      for (const waiter of entry.waiters) {
        if (waiter.tabId === tabId) {
          waiter.resolve(null);
        } else {
          kept.push(waiter);
        }
      }
      if (kept.length !== entry.waiters.length) {
        entry.waiters = kept;
      }
    }
  }

  clear(reason = "Helper disconnected") {
    const err = new Error(reason);
    const queued = this._queue.splice(0, this._queue.length);
    this._queuedByUrl.clear();
    const inFlight = [...this._inFlightByUrl.values()];
    this._inFlightByUrl.clear();
    this._activeCount = 0;

    for (const entry of inFlight) {
      entry.cleared = true;
      const waiters = entry.waiters.splice(0, entry.waiters.length);
      for (const waiter of waiters) waiter.reject(err);
    }
    for (const entry of queued) {
      entry.cleared = true;
      const waiters = entry.waiters.splice(0, entry.waiters.length);
      for (const waiter of waiters) waiter.reject(err);
    }
  }

  generation(tabId) {
    return this._tabGenerations.get(tabId) ?? 0;
  }

  activeCount() {
    return this._activeCount;
  }

  queuedCount() {
    return this._queue.length;
  }

  _setCache(url, extractor) {
    if (this._maxCacheSize <= 0) return;
    if (!this._cache.has(url) && this._cache.size >= this._maxCacheSize) {
      this._cache.delete(this._cache.keys().next().value);
    }
    this._cache.set(url, extractor);
  }

  _dequeueNext() {
    if (this._queue.length === 0) return null;
    let bestIdx = 0;
    let best = this._queue[0];
    for (let i = 1; i < this._queue.length; i++) {
      const candidate = this._queue[i];
      if (
        candidate.priority < best.priority ||
        (candidate.priority === best.priority && candidate.seq < best.seq)
      ) {
        best = candidate;
        bestIdx = i;
      }
    }
    this._queue.splice(bestIdx, 1);
    this._queuedByUrl.delete(best.url);
    return best;
  }

  _start(entry) {
    this._activeCount++;
    this._inFlightByUrl.set(entry.url, entry);

    (async () => {
      try {
        const result = await this._runMatch(entry.url);
        if (entry.cleared) return;
        const extractor = result ?? null;
        this._setCache(entry.url, extractor);
        const waiters = entry.waiters.splice(0, entry.waiters.length);
        this._finish(entry);
        for (const waiter of waiters) waiter.resolve(extractor);
      } catch (err) {
        if (entry.cleared) return;
        const waiters = entry.waiters.splice(0, entry.waiters.length);
        this._finish(entry);
        for (const waiter of waiters) waiter.reject(err);
      }
    })();
  }

  _finish(entry) {
    if (this._inFlightByUrl.get(entry.url) === entry) {
      this._inFlightByUrl.delete(entry.url);
    }
    this._activeCount = Math.max(0, this._activeCount - 1);
    this._drain();
  }

  _drain() {
    while (this._activeCount < this._maxConcurrent && this._queue.length > 0) {
      const next = this._dequeueNext();
      if (!next) break;
      this._start(next);
    }
  }
}

export function createSiteMatcher({ scheduler, tabs, getTab, queryTabs, probe }) {
  const activeByWindow = new Map(); // windowId -> tabId

  function isActiveTab(tabId) {
    for (const activeTabId of activeByWindow.values()) {
      if (activeTabId === tabId) return true;
    }
    return false;
  }

  function onTabActivated({ tabId, windowId = 0 }) {
    const prevTabId = activeByWindow.get(windowId);
    if (prevTabId !== undefined && prevTabId !== tabId) {
      activeByWindow.set(windowId, tabId);
      if (!isActiveTab(prevTabId)) {
        scheduler.demoteTab(prevTabId);
      }
    } else {
      activeByWindow.set(windowId, tabId);
    }
    scheduler.promoteTab(tabId);
  }

  function onTabRemoved(tabId) {
    for (const [windowId, activeTabId] of activeByWindow) {
      if (activeTabId === tabId) activeByWindow.delete(windowId);
    }
    scheduler.cancelTab(tabId);
  }

  function onHelperDisconnected(reason) {
    scheduler.clear(reason);
  }

  async function syncActiveTabs() {
    const activeTabs = await queryTabs({ active: true });
    activeByWindow.clear();
    for (const tab of activeTabs) {
      if (tab.id >= 0) activeByWindow.set(tab.windowId ?? 0, tab.id);
    }
  }

  async function checkSite(tabId, frameId, url, { active } = {}) {
    if (!/^https?:/.test(url) || isLocalOrPrivateUrl(url)) return;
    const gen = scheduler.generation(tabId);
    const priority = matchPriority({
      active: active !== undefined ? !!active : isActiveTab(tabId),
      frameId,
    });
    let extractor;
    try {
      extractor = await scheduler.match(url, { tabId, frameId, priority });
    } catch {
      return; // helper not available; checkOpenTabs() runs again once it is
    }
    if (!extractor || scheduler.generation(tabId) !== gen) return;
    const tab = await getTab(tabId).catch(() => null);
    if (!tab || scheduler.generation(tabId) !== gen) return;
    // An embedded player (e.g. player.vimeo.com in an iframe) needs the embedding page as Referer.
    const item = tabs.addSite(tabId, {
      url,
      pageUrl: frameId === 0 ? url : tab.url,
      referer: frameId === 0 ? null : tab.url,
      extractor,
      title: tab.title,
    });
    if (item) probe(tabId, item);
  }

  async function checkOpenTabs() {
    const allTabs = await queryTabs({});
    activeByWindow.clear();
    const activeTabs = [];
    const backgroundTabs = [];
    for (const tab of allTabs) {
      if (tab.id < 0) continue;
      if (tab.active) {
        activeByWindow.set(tab.windowId ?? 0, tab.id);
        if (tab.url) activeTabs.push(tab);
      } else if (tab.url) {
        backgroundTabs.push(tab);
      }
    }
    const pending = [];
    for (const tab of activeTabs) {
      pending.push(checkSite(tab.id, 0, tab.url, { active: true }));
    }
    for (const tab of backgroundTabs) {
      pending.push(checkSite(tab.id, 0, tab.url, { active: false }));
    }
    return Promise.all(pending);
  }

  return {
    isActiveTab,
    onTabActivated,
    onTabRemoved,
    onHelperDisconnected,
    syncActiveTabs,
    checkSite,
    checkOpenTabs,
  };
}
