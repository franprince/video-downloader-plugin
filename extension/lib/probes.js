// Per-tab and global probe concurrency caps, active-tab priority, request ID tracking, and cancellation.

export const MAX_CONCURRENT_PROBES_PER_TAB = 2;
export const MAX_CONCURRENT_PROBES_GLOBAL = 4;

export class ProbeScheduler {
  constructor({
    maxConcurrentPerTab = MAX_CONCURRENT_PROBES_PER_TAB,
    maxConcurrentGlobal = MAX_CONCURRENT_PROBES_GLOBAL,
    runProbe,
    cancelRequests,
    onResult,
  }) {
    this._maxConcurrentPerTab = Math.max(1, maxConcurrentPerTab);
    this._maxConcurrentGlobal = Math.max(1, maxConcurrentGlobal);
    this._runProbe = runProbe;
    this._cancelRequests = cancelRequests;
    this._onResult = onResult;
    this._tabs = new Map(); // tabId -> { active: Map<key, Entry>, queued: Map<key, QueueEntry> }
    this._queue = []; // Array<{ tabId, item, priority, seq, promise, resolve }>
    this._activeTabs = new Set(); // Set<tabId>
    this._activeTotal = 0;
    this._nextSeq = 1;
  }

  _tab(tabId) {
    let tab = this._tabs.get(tabId);
    if (!tab) {
      tab = { active: new Map(), queued: new Map() };
      this._tabs.set(tabId, tab);
    }
    return tab;
  }

  _cleanupTab(tabId) {
    const tab = this._tabs.get(tabId);
    if (tab && tab.active.size === 0 && tab.queued.size === 0) {
      this._tabs.delete(tabId);
    }
  }

  promoteTab(tabId) {
    this._activeTabs.add(tabId);
  }

  demoteTab(tabId) {
    this._activeTabs.delete(tabId);
  }

  isActiveTab(tabId) {
    return this._activeTabs.has(tabId);
  }

  enqueue(tabId, item, { priority = false } = {}) {
    const tab = this._tab(tabId);
    const existingActive = tab.active.get(item.key);
    if (existingActive) {
      if (!priority) return existingActive.promise;
      existingActive.cancelled = true;
      tab.active.delete(item.key);
      this._activeTotal--;
      if (existingActive.requestId !== null) {
        this._cancelRequests([existingActive.requestId]);
      }
    }

    const existingQueued = tab.queued.get(item.key);
    if (existingQueued) {
      if (!priority) return existingQueued.promise;
      tab.queued.delete(item.key);
      const idx = this._queue.indexOf(existingQueued);
      if (idx !== -1) this._queue.splice(idx, 1);
      existingQueued.resolve();
    }

    if (
      priority ||
      (tab.active.size < this._maxConcurrentPerTab && this._activeTotal < this._maxConcurrentGlobal)
    ) {
      return this._start(tabId, tab, item, priority);
    }
    let resolve;
    const promise = new Promise((res) => { resolve = res; });
    const queuedEntry = { tabId, item, priority, seq: this._nextSeq++, promise, resolve };
    this._queue.push(queuedEntry);
    tab.queued.set(item.key, queuedEntry);
    return promise;
  }

  cancelTab(tabId, options) {
    const tab = this._tabs.get(tabId);
    if (!tab) return;
    const source = options?.source ?? null;
    const frameId = options?.frameId ?? null;
    const filtered = source != null || frameId != null;

    if (tab.queued.size > 0) {
      const kept = [];
      const dropped = [];
      for (const entry of this._queue) {
        if (
          entry.tabId === tabId &&
          (source == null || entry.item.source === source) &&
          (frameId == null || (entry.item.frameId ?? null) === frameId)
        ) {
          dropped.push(entry);
        } else {
          kept.push(entry);
        }
      }
      this._queue = kept;
      if (!filtered) {
        tab.queued.clear();
      } else {
        for (const queued of dropped) tab.queued.delete(queued.item.key);
      }
      for (const queued of dropped) queued.resolve();
    }

    const requestIds = [];
    for (const [key, entry] of tab.active) {
      if (source != null && entry.source !== source) continue;
      if (frameId != null && entry.frameId !== frameId) continue;
      entry.cancelled = true;
      if (entry.requestId !== null) requestIds.push(entry.requestId);
      tab.active.delete(key);
      this._activeTotal--;
    }
    this._cleanupTab(tabId);

    if (requestIds.length > 0) {
      this._cancelRequests(requestIds);
    }
    this._drain();
  }

  cancelKeys(tabId, keys) {
    const tab = this._tabs.get(tabId);
    if (!tab) return;
    const keySet = keys instanceof Set ? keys : new Set(keys ?? []);
    if (keySet.size === 0) return;

    if (tab.queued.size > 0) {
      const kept = [];
      const dropped = [];
      for (const entry of this._queue) {
        if (entry.tabId === tabId && keySet.has(entry.item.key)) {
          dropped.push(entry);
        } else {
          kept.push(entry);
        }
      }
      if (dropped.length > 0) {
        this._queue = kept;
        for (const queued of dropped) tab.queued.delete(queued.item.key);
        for (const queued of dropped) queued.resolve();
      }
    }

    const requestIds = [];
    for (const key of keySet) {
      const entry = tab.active.get(key);
      if (!entry) continue;
      entry.cancelled = true;
      if (entry.requestId !== null) requestIds.push(entry.requestId);
      tab.active.delete(key);
      this._activeTotal--;
    }
    this._cleanupTab(tabId);

    if (requestIds.length > 0) {
      this._cancelRequests(requestIds);
    }
    // Streams are removed while TabStore admits the one that displaced them, whose probe is queued
    // right after, in the same task. Refill a beat later so it gets the freed slot, instead of the
    // next queued (often chunk or file) probe that it was meant to make room for.
    queueMicrotask(() => this._drain());
  }

  clear() {
    const dropped = this._queue.splice(0, this._queue.length);
    for (const tab of this._tabs.values()) {
      for (const entry of tab.active.values()) {
        entry.cancelled = true;
      }
      tab.active.clear();
      tab.queued.clear();
    }
    this._tabs.clear();
    this._activeTotal = 0;
    for (const queued of dropped) queued.resolve();
  }

  activeCount(tabId) {
    if (tabId === undefined) return this._activeTotal;
    return this._tabs.get(tabId)?.active.size ?? 0;
  }

  queuedCount(tabId) {
    if (tabId === undefined) return this._queue.length;
    return this._tabs.get(tabId)?.queued.size ?? 0;
  }

  _start(tabId, tab, item, priority) {
    const entry = {
      source: item.source,
      frameId: item.frameId ?? null,
      requestId: null,
      cancelled: false,
      promise: null,
    };
    tab.active.set(item.key, entry);
    this._activeTotal++;
    const promise = (async () => {
      let result = null;
      try {
        const reply = await this._runProbe(tabId, item, {
          priority,
          isCancelled: () => entry.cancelled,
          onRequestId: (id) => {
            entry.requestId = id;
            if (entry.cancelled) this._cancelRequests([id]);
          },
        });
        if (!entry.cancelled && reply) {
          result = { ok: true, info: reply.info };
        }
      } catch (err) {
        if (!entry.cancelled) {
          result = { ok: false, error: err.message, drm: !!err.reply?.drm };
        }
      } finally {
        if (tab.active.get(item.key) === entry) {
          tab.active.delete(item.key);
          this._activeTotal--;
          this._cleanupTab(tabId);
          this._drain();
        }
      }
      if (result) {
        await this._onResult(tabId, item.key, result);
      }
    })();
    entry.promise = promise;
    return promise;
  }

  _dequeueNext() {
    let bestIdx = -1;
    let bestTier = Infinity;
    let bestSeq = Infinity;
    for (let i = 0; i < this._queue.length; i++) {
      const candidate = this._queue[i];
      const tab = this._tabs.get(candidate.tabId);
      if (!tab || tab.active.size >= this._maxConcurrentPerTab) continue;
      const tier = this._activeTabs.has(candidate.tabId) ? 0 : 1;
      if (tier < bestTier || (tier === bestTier && candidate.seq < bestSeq)) {
        bestIdx = i;
        bestTier = tier;
        bestSeq = candidate.seq;
      }
    }
    if (bestIdx === -1) return null;
    const [entry] = this._queue.splice(bestIdx, 1);
    const tab = this._tabs.get(entry.tabId);
    if (tab) tab.queued.delete(entry.item.key);
    return entry;
  }

  _drain() {
    while (this._activeTotal < this._maxConcurrentGlobal && this._queue.length > 0) {
      const next = this._dequeueNext();
      if (!next) break;
      const tab = this._tab(next.tabId);
      this._start(next.tabId, tab, next.item, next.priority).finally(next.resolve);
    }
  }
}
