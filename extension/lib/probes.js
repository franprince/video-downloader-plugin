// Per-tab probe concurrency cap, request ID tracking, and cancellation.

export const MAX_CONCURRENT_PROBES_PER_TAB = 2;

export class ProbeScheduler {
  constructor({ maxConcurrentPerTab = MAX_CONCURRENT_PROBES_PER_TAB, runProbe, cancelRequests, onResult }) {
    this._maxConcurrentPerTab = maxConcurrentPerTab;
    this._runProbe = runProbe;
    this._cancelRequests = cancelRequests;
    this._onResult = onResult;
    this._tabs = new Map(); // tabId -> { active: Map<key, Entry>, queue: Array<{item, priority}> }
  }

  _tab(tabId) {
    let tab = this._tabs.get(tabId);
    if (!tab) {
      tab = { active: new Map(), queue: [] };
      this._tabs.set(tabId, tab);
    }
    return tab;
  }

  _cleanupTab(tabId) {
    const tab = this._tabs.get(tabId);
    if (tab && tab.active.size === 0 && tab.queue.length === 0) {
      this._tabs.delete(tabId);
    }
  }

  enqueue(tabId, item, { priority = false } = {}) {
    const tab = this._tab(tabId);
    const existingActive = tab.active.get(item.key);
    if (existingActive) {
      if (!priority) return existingActive.promise;
      existingActive.cancelled = true;
      tab.active.delete(item.key);
      if (existingActive.requestId !== null) {
        this._cancelRequests([existingActive.requestId]);
      }
    }

    const queuedIdx = tab.queue.findIndex((entry) => entry.item.key === item.key);
    if (queuedIdx !== -1) {
      if (!priority) return tab.queue[queuedIdx].promise;
      const [removed] = tab.queue.splice(queuedIdx, 1);
      removed.resolve();
    }

    if (priority || tab.active.size < this._maxConcurrentPerTab) {
      return this._start(tabId, tab, item, priority);
    }
    let resolve;
    const promise = new Promise((res) => { resolve = res; });
    tab.queue.push({ item, priority, promise, resolve });
    return promise;
  }

  cancelTab(tabId, options) {
    const tab = this._tabs.get(tabId);
    if (!tab) return;
    const source = options?.source ?? null;
    if (source == null) {
      const dropped = tab.queue.splice(0, tab.queue.length);
      for (const queued of dropped) queued.resolve();
      const requestIds = [];
      for (const entry of tab.active.values()) {
        entry.cancelled = true;
        if (entry.requestId !== null) requestIds.push(entry.requestId);
      }
      tab.active.clear();
      this._tabs.delete(tabId);
      if (requestIds.length > 0) {
        this._cancelRequests(requestIds);
      }
      return;
    }

    const keptQueue = [];
    const dropped = [];
    for (const queued of tab.queue) {
      if (queued.item.source === source) dropped.push(queued);
      else keptQueue.push(queued);
    }
    tab.queue = keptQueue;
    for (const queued of dropped) queued.resolve();

    const requestIds = [];
    for (const [key, entry] of tab.active) {
      if (entry.source !== source) continue;
      entry.cancelled = true;
      if (entry.requestId !== null) requestIds.push(entry.requestId);
      tab.active.delete(key);
    }
    if (requestIds.length > 0) {
      this._cancelRequests(requestIds);
    }
    this._drain(tabId);
  }

  activeCount(tabId) {
    return this._tabs.get(tabId)?.active.size ?? 0;
  }

  queuedCount(tabId) {
    return this._tabs.get(tabId)?.queue.length ?? 0;
  }

  _start(tabId, tab, item, priority) {
    const entry = { source: item.source, requestId: null, cancelled: false, promise: null };
    tab.active.set(item.key, entry);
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
        }
        this._drain(tabId);
      }
      if (result) {
        await this._onResult(tabId, item.key, result);
      }
    })();
    entry.promise = promise;
    return promise;
  }

  _drain(tabId) {
    const tab = this._tabs.get(tabId);
    if (!tab) return;
    while (tab.active.size < this._maxConcurrentPerTab && tab.queue.length > 0) {
      const next = tab.queue.shift();
      this._start(tabId, tab, next.item, next.priority).finally(next.resolve);
    }
    this._cleanupTab(tabId);
  }
}
