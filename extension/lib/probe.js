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
  const navGenerations = new Map(); // tabId -> number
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

  function clear() {
    navGenerations.clear();
    scheduler.clear();
  }

  function onHelperDisconnected(reason) {
    clear();
    tabs.failProbing(reason);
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
    if (!tabs.canAddStream(tabId, media.url, media.kind, media.mediaElement)) return;
    const tab = await getTab(tabId).catch(() => null);
    if (!tab) return;
    const item = tabs.addStream(tabId, {
      kind: media.kind, url: media.url, size: media.size, headers, pageUrl: tab.url,
      title: tab.title, mediaElement: media.mediaElement,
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
      navGen = nextNavGen++;
      navGenerations.set(d.tabId, navGen);
      cancelTab(d.tabId, { source: "site" });
      tabs.resetSite(d.tabId);
    }
    await checkSite(d.tabId, d.frameId, d.url);
    if (d.frameId === 0 && navGenerations.get(d.tabId) === navGen && !tabs.hasSite(d.tabId)) {
      await flushDeferredStreams(d.tabId);
    }
  }

  // A real same-document route change in a frame. In the main frame this is what develop did for
  // any history update: drop the site rows and site probes, keep the streams (one fetched just
  // before pushState is never requested again), recheck, and release streams if no site is left.
  // In a subframe only that frame's site rows go; its streams are released the same way.
  async function onRouteTransition(d) {
    let navGen = null;
    if (d.frameId === 0) {
      navGen = nextNavGen++;
      navGenerations.set(d.tabId, navGen);
      cancelTab(d.tabId, { source: "site" });
      tabs.resetSite(d.tabId);
    } else {
      tabs.resetFrame(d.tabId, d.frameId);
    }
    await checkSite(d.tabId, d.frameId, d.url);
    const current = d.frameId !== 0 || navGenerations.get(d.tabId) === navGen;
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
        if (current.source === "stream" && tabs.hasSite(tabId)) {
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
    onHistoryStateUpdated,
    onRouteTransition,
    flushDeferredStreams,
    probe,
    reprobeAll,
    cancelTab,
    clear,
    onHelperDisconnected,
  };
}
