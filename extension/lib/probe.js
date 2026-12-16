// Coordinates stream probing and defers thumbnail/probe work for streams hidden
// behind a site match until they become visible.

import { MAX_CONCURRENT_PROBES_PER_TAB, ProbeScheduler } from "./probes.js";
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
  tabs, getTab, addThumbnail, collectCookies, helper, checkSite,
  maxConcurrentPerTab = MAX_CONCURRENT_PROBES_PER_TAB,
}) {
  const navGenerations = new Map(); // tabId -> number

  const scheduler = new ProbeScheduler({
    maxConcurrentPerTab,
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
    const toProbe = [];
    tabs.batch(() => {
      for (const [tabId, item] of tabs.visibleAllItems()) {
        if (item.status === "ready") continue;
        tabs.setProbing(tabId, item.key);
        toProbe.push([tabId, item]);
      }
    });
    return Promise.all(toProbe.map(([tabId, item]) => probe(tabId, item)));
  }

  return { onStreamFound, onHistoryStateUpdated, flushDeferredStreams, probe, reprobeAll, cancelTab };
}
