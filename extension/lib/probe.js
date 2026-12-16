// Coordinates stream probing and defers thumbnail/probe work for streams hidden
// behind a site match until they become visible.

import {
  MAX_CONCURRENT_PROBES_GLOBAL,
  MAX_CONCURRENT_PROBES_PER_TAB,
  ProbeScheduler,
} from "./probes.js";
import { isLocalOrPrivateUrl } from "./request.js";

export function requestFields(item) {
  return {
    url: item.url,
    pageUrl: item.pageUrl,
    kind: item.source,
    streamKind: item.source === "stream" ? item.kind : null,
    extractor: item.extractor,
    referer: item.referer,
    headers: item.headers,
  };
}

export function createProbeController({
  tabs, getTab, queryTabs = null, addThumbnail, collectCookies, helper, checkSite,
  maxConcurrentPerTab = MAX_CONCURRENT_PROBES_PER_TAB,
  maxConcurrentGlobal = MAX_CONCURRENT_PROBES_GLOBAL,
}) {
  const navGenerations = new Map(); // tabId -> number
  const activeByWindow = new Map(); // windowId -> tabId
  const scheduler = new ProbeScheduler({
    maxConcurrentPerTab,
    maxConcurrentGlobal,
    runProbe: async (tabId, item, { priority, isCancelled, onRequestId }) => {
      const cookies = await collectCookies({ targetUrl: item.url, pageUrl: item.pageUrl, tabId });
      if (isCancelled()) return null;
      return helper.request(
        "probe",
        { ...requestFields(item), cookies, title: item.source === "stream" ? item.title : null, priority },
        { onId: onRequestId },
      );
    },
    cancelRequests: (requestIds) => {
      helper.request("cancel_probe", { requestIds }).catch(() => {});
    },
    onResult: async (tabId, key, result) => {
      tabs.setProbe(tabId, key, result);
      if (result.ok && result.info?.isPlaylist) {
        await flushDeferredStreams(tabId);
      }
    },
  });

  function isActiveInAnyWindow(tabId) {
    for (const activeTabId of activeByWindow.values()) {
      if (activeTabId === tabId) return true;
    }
    return false;
  }

  function isActiveTab(tabId) {
    return scheduler.isActiveTab(tabId);
  }

  function promoteTab(tabId) {
    scheduler.promoteTab(tabId);
  }

  function demoteTab(tabId) {
    scheduler.demoteTab(tabId);
  }

  function onTabActivated({ tabId, windowId = 0 }) {
    const prevTabId = activeByWindow.get(windowId);
    if (prevTabId !== undefined && prevTabId !== tabId) {
      activeByWindow.set(windowId, tabId);
      if (!isActiveInAnyWindow(prevTabId)) {
        scheduler.demoteTab(prevTabId);
      }
    } else {
      activeByWindow.set(windowId, tabId);
    }
    scheduler.promoteTab(tabId);
  }

  function onTabRemoved(tabId) {
    let wasActive = false;
    for (const [windowId, activeTabId] of activeByWindow) {
      if (activeTabId === tabId) {
        activeByWindow.delete(windowId);
        wasActive = true;
      }
    }
    if (wasActive || scheduler.isActiveTab(tabId)) {
      scheduler.demoteTab(tabId);
    }
    cancelTab(tabId);
  }

  async function syncActiveTabs() {
    if (!queryTabs) return;
    const activeTabs = await queryTabs({ active: true });
    const prevActive = new Set(activeByWindow.values());
    activeByWindow.clear();
    const nextActive = new Set();
    for (const tab of activeTabs) {
      if (tab.id >= 0) {
        activeByWindow.set(tab.windowId ?? 0, tab.id);
        nextActive.add(tab.id);
      }
    }
    for (const tabId of prevActive) {
      if (!nextActive.has(tabId)) scheduler.demoteTab(tabId);
    }
    for (const tabId of nextActive) {
      scheduler.promoteTab(tabId);
    }
  }

  function clear() {
    navGenerations.clear();
    scheduler.clear();
  }

  async function probeStream(tabId, item) {
    if (!tabs.get(tabId, item.key)) return;
    if (tabs.hasSite(tabId)) {
      tabs.setDeferred(tabId, item.key, true);
      return;
    }
    const thumbPromise = (async () => {
      try {
        await addThumbnail(tabId, item.key);
      } catch {
        // Thumbnail failures must never abort or block probing.
      }
    })();
    await Promise.all([thumbPromise, probe(tabId, item)]);
  }

  function flushDeferredStreams(tabId) {
    const items = tabs.takeDeferredVisibleStreams(tabId);
    return Promise.all(items.map((item) => probeStream(tabId, item)));
  }

  function probe(tabId, item, options) {
    return scheduler.enqueue(tabId, item, options);
  }

  function cancelTab(tabId, options) {
    if (!options?.source) navGenerations.delete(tabId);
    scheduler.cancelTab(tabId, options);
  }

  async function onStreamFound(tabId, media, headers, { urlValidated = false } = {}) {
    if (!urlValidated && isLocalOrPrivateUrl(media.url)) return;
    if (!tabs.canAddStream(tabId, media.url)) return;
    const tab = await getTab(tabId).catch(() => null);
    if (!tab) return;
    const item = tabs.addStream(tabId, {
      kind: media.kind, url: media.url, size: media.size, headers, pageUrl: tab.url,
      title: tab.title,
    });
    if (!item) return;
    if (tabs.hasSite(tabId)) {
      tabs.setDeferred(tabId, item.key, true);
      return;
    }
    await probeStream(tabId, item);
  }

  async function onHistoryStateUpdated(d) {
    if (tabs.get(d.tabId, d.url)) return; // same video, nothing changed
    let navGen = null;
    if (d.frameId === 0) {
      navGen = (navGenerations.get(d.tabId) ?? 0) + 1;
      navGenerations.set(d.tabId, navGen);
      cancelTab(d.tabId, { source: "site" });
      tabs.resetSite(d.tabId);
    }
    await checkSite(d.tabId, d.frameId, d.url);
    if (d.frameId === 0 && navGenerations.get(d.tabId) === navGen && !tabs.hasSite(d.tabId)) {
      await flushDeferredStreams(d.tabId);
    }
  }

  function reprobeAll() {
    const activeItems = [];
    const backgroundItems = [];
    tabs.batch(() => {
      for (const [tabId, item] of tabs.visibleAllItems()) {
        if (item.status === "ready") continue;
        tabs.setProbing(tabId, item.key);
        if (scheduler.isActiveTab(tabId)) activeItems.push([tabId, item]);
        else backgroundItems.push([tabId, item]);
      }
    });
    const ordered = activeItems.concat(backgroundItems);
    return Promise.all(ordered.map(([tabId, item]) => probe(tabId, item)));
  }

  return {
    onStreamFound,
    onHistoryStateUpdated,
    flushDeferredStreams,
    probe,
    reprobeAll,
    cancelTab,
    clear,
    isActiveTab,
    promoteTab,
    demoteTab,
    onTabActivated,
    onTabRemoved,
    syncActiveTabs,
  };
}
