// Coordinates stream probing and defers thumbnail/probe work for streams hidden
// behind a site match until they become visible.

import { createActiveTabTracker } from "./active-tabs.js";
import { isUnloadedTab } from "./matches.js";
import {
  MAX_CONCURRENT_PROBES_GLOBAL,
  MAX_CONCURRENT_PROBES_PER_TAB,
  ProbeScheduler,
} from "./probes.js";
import { isLocalOrPrivateUrl } from "./url.js";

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
  tabs, getTab, addThumbnail, collectCookies, helper, checkSite,
  getTabContext = null,
  activeTabs = createActiveTabTracker(),
  maxConcurrentPerTab = MAX_CONCURRENT_PROBES_PER_TAB,
  maxConcurrentGlobal = MAX_CONCURRENT_PROBES_GLOBAL,
}) {
  const navGenerations = new Map(); // tabId -> Map<frameId, number>
  const pendingMainRoutes = new Map(); // tabId -> navGen
  const pendingStreamLookups = new Map(); // tabId -> Set<object>
  let nextNavGen = 1;
  const scheduler = new ProbeScheduler({
    maxConcurrentPerTab,
    maxConcurrentGlobal,
    runProbe: async (tabId, item, { priority, isCancelled, onRequestId }) => {
      const context = getTabContext ? await getTabContext(tabId).catch(() => null) : null;
      if (isCancelled()) return null;
      const cookies = await collectCookies({ targetUrl: item.url, pageUrl: item.pageUrl, tabId });
      if (isCancelled()) return null;
      const payload = {
        ...requestFields(item),
        cookies,
        title: item.source === "stream" ? item.title : null,
        priority,
      };
      if (context?.cookieStoreId !== undefined) payload.cookieStoreId = context.cookieStoreId;
      if (context?.incognito !== undefined) payload.incognito = context.incognito;
      return helper.request(
        "probe",
        payload,
        { onId: onRequestId },
      );
    },
    cancelRequests: (requestIds) => {
      helper.request("cancel_probe", { requestIds }).catch(() => {});
    },
    onResult: async (tabId, key, result) => {
      const isSite = tabs.get(tabId, key)?.source === "site";
      tabs.setProbe(tabId, key, result);
      if (
        isSite &&
        ((result.ok && result.info?.isPlaylist) || (!result.ok && !result.drm)) &&
        !tabs.hasSite(tabId)
      ) {
        await flushDeferredStreams(tabId);
      }
    },
  });

  activeTabs.subscribe({
    onPromote: (tabId) => scheduler.promoteTab(tabId),
    onDemote: (tabId) => scheduler.demoteTab(tabId),
  });

  tabs.onRemove?.((tabId, keys) => scheduler.cancelKeys(tabId, keys));

  function shouldDeferStreams(tabId) {
    return tabs.hasSite(tabId) || pendingMainRoutes.has(tabId);
  }

  function clear() {
    navGenerations.clear();
    pendingMainRoutes.clear();
    scheduler.clear();
  }

  function onHelperDisconnected(reason) {
    clear();
    tabs.batch(() => {
      tabs.failProbing(reason);
      // Streams held back for a site that just failed (or a route that clear() just forgot)
      // would stay "probing" until the helper is back: release them so they fail with the rest
      // (and are retried on reconnect).
      for (const tabId of tabs.tabIds()) {
        if (!tabs.hasSite(tabId)) tabs.takeDeferredVisibleStreams(tabId);
      }
      tabs.failProbing(reason);
    });
  }

  async function probeStream(tabId, item) {
    if (!tabs.get(tabId, item.key)) return;
    if (shouldDeferStreams(tabId)) {
      tabs.setDeferred(tabId, item.key, true);
      return;
    }
    tabs.setProbing(tabId, item.key);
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
    if (pendingMainRoutes.has(tabId)) return Promise.resolve([]);
    const items = tabs.batch(() => {
      const released = tabs.takeDeferredVisibleStreams(tabId);
      for (const item of released) {
        tabs.setProbing(tabId, item.key);
      }
      return released;
    });
    return Promise.all(items.map((item) => probeStream(tabId, item)));
  }

  function probe(tabId, item, options) {
    return scheduler.enqueue(tabId, item, options);
  }

  function cancelTab(tabId, options) {
    if (!options?.source && options?.frameId == null) {
      pendingStreamLookups.delete(tabId);
      navGenerations.delete(tabId);
      pendingMainRoutes.delete(tabId);
    }
    scheduler.cancelTab(tabId, options);
  }

  // The tab is gone: drop per-tab state and invalidate any in-flight stream lookups for it.
  function forgetTab(tabId) {
    pendingStreamLookups.delete(tabId);
    navGenerations.delete(tabId);
    pendingMainRoutes.delete(tabId);
  }

  async function onStreamFound(tabId, media, headers, { urlValidated = false } = {}) {
    if (!urlValidated && isLocalOrPrivateUrl(media.url)) return;
    if (!tabs.canAddStream(tabId, media.url, media.kind, media.mediaElement)) return;
    // A helper restart (clear()) doesn't make the tab's metadata stale, and the browser never
    // requests a stream again, so only a reset or removal of the tab itself drops it.
    let lookups = pendingStreamLookups.get(tabId);
    if (!lookups) {
      lookups = new Set();
      pendingStreamLookups.set(tabId, lookups);
    }
    const token = {};
    lookups.add(token);
    let tab;
    let active;
    try {
      tab = await getTab(tabId).catch(() => null);
      active = pendingStreamLookups.get(tabId)?.has(token) ?? false;
    } finally {
      lookups.delete(token);
      if (lookups.size === 0 && pendingStreamLookups.get(tabId) === lookups) {
        pendingStreamLookups.delete(tabId);
      }
    }
    if (!active || isUnloadedTab(tab)) {
      return;
    }
    const defer = shouldDeferStreams(tabId);
    const item = tabs.addStream(tabId, {
      kind: media.kind, url: media.url, size: media.size, headers, pageUrl: tab.url,
      title: tab.title, mediaElement: media.mediaElement, deferred: defer,
    });
    if (!item || defer) return;
    await probeStream(tabId, item);
  }

  // A real same-document route change in a frame. In the main frame this is what develop did for
  // any history update: drop the site rows and site probes, keep the streams (one fetched just
  // before pushState is never requested again), recheck, and release streams if no site is left.
  // In a subframe only that frame's site rows go; its streams are released the same way.
  async function onRouteTransition(d) {
    const frameId = d.frameId ?? 0;
    const navGen = nextNavGen++;
    if (frameId === 0) {
      navGenerations.set(d.tabId, new Map([[0, navGen]]));
      pendingMainRoutes.set(d.tabId, navGen);
      cancelTab(d.tabId, { source: "site" });
      tabs.resetSite(d.tabId);
    } else {
      let frames = navGenerations.get(d.tabId);
      if (!frames) {
        frames = new Map();
        navGenerations.set(d.tabId, frames);
      }
      frames.set(frameId, navGen);
      cancelTab(d.tabId, { source: "site", frameId });
      tabs.resetFrame(d.tabId, frameId);
    }
    try {
      await checkSite(d.tabId, frameId, d.url);
    } finally {
      if (frameId === 0 && pendingMainRoutes.get(d.tabId) === navGen) {
        pendingMainRoutes.delete(d.tabId);
      }
    }
    const current = navGenerations.get(d.tabId)?.get(frameId) === navGen;
    if (current && !tabs.hasSite(d.tabId)) {
      await flushDeferredStreams(d.tabId);
    }
  }

  async function reprobeAll() {
    const candidates = [];
    const tabIds = new Set();
    for (const [tabId, item] of tabs.reprobeCandidates()) {
      if (item.status === "ready") continue;
      candidates.push([tabId, item]);
      tabIds.add(tabId);
    }
    if (!candidates.length) return [];

    const loadedTabs = new Set();
    await Promise.all(
      [...tabIds].map(async (tabId) => {
        const tab = await getTab(tabId).catch(() => null);
        if (!isUnloadedTab(tab)) loadedTabs.add(tabId);
      }),
    );

    const activeItems = [];
    const backgroundItems = [];
    tabs.batch(() => {
      for (const [tabId, item] of candidates) {
        if (!loadedTabs.has(tabId)) continue;
        const current = tabs.get(tabId, item.key);
        if (!current || current.status === "ready") continue;
        // Candidates list a tab's sites first, so a site being retried already hides its streams:
        // those wait for the site, as in probeStream, instead of being probed alongside it.
        if (current.source === "stream" && shouldDeferStreams(tabId)) {
          tabs.setDeferred(tabId, current.key, true);
          continue;
        }
        tabs.setProbing(tabId, current.key);
        if (scheduler.isActiveTab(tabId)) activeItems.push([tabId, current]);
        else backgroundItems.push([tabId, current]);
      }
    });
    const ordered = activeItems.concat(backgroundItems);
    return Promise.all(ordered.map(([tabId, item]) => probe(tabId, item)));
  }

  return {
    onStreamFound,
    onRouteTransition,
    flushDeferredStreams,
    probe,
    reprobeAll,
    cancelTab,
    forgetTab,
    clear,
    onHelperDisconnected,
  };
}
