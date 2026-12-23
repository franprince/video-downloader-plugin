// Frame-scoped navigation state and same-document route classifier.

const COSMETIC_QUERY_KEYS = new Set([
  "t",
  "time_continue",
  "start",
  "end",
  "si",
  "feature",
  "pp",
  "fbclid",
  "gclid",
  "dclid",
  "msclkid",
  "yclid",
  "igshid",
  "mc_cid",
  "mc_eid",
]);

function isCosmeticQueryKey(key) {
  const lower = key.toLowerCase();
  return COSMETIC_QUERY_KEYS.has(lower) || lower.startsWith("utm_");
}

function isHashRoute(hash) {
  return hash.startsWith("#/") || hash.startsWith("#!");
}

function routeQueryEntries(searchParams) {
  const entries = [];
  for (const [key, value] of searchParams.entries()) {
    if (!isCosmeticQueryKey(key)) entries.push([key, value]);
  }
  entries.sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : a[1] < b[1] ? -1 : a[1] > b[1] ? 1 : 0));
  return entries;
}

function sameRouteQuery(prevParams, nextParams) {
  const a = routeQueryEntries(prevParams);
  const b = routeQueryEntries(nextParams);
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i++) {
    if (a[i][0] !== b[i][0] || a[i][1] !== b[i][1]) return false;
  }
  return true;
}

/**
 * Classifies a same-document URL transition relative to the frame's previous URL.
 * Returns:
 * - "same": exact duplicate URL
 * - "cosmetic": plain non-route anchor or cosmetic query parameter update
 * - "route": real route transition (missing/unparseable prevUrl, origin/pathname change,
 *            route-identifying query change, or hash-route change)
 */
export function classifyNavigation(prevUrl, nextUrl) {
  if (prevUrl === nextUrl) return "same";
  if (!prevUrl || !nextUrl) return "route";

  let prev;
  let next;
  try {
    prev = new URL(prevUrl);
    next = new URL(nextUrl);
  } catch {
    return "route";
  }

  if (prev.origin !== next.origin) return "route";
  if (prev.pathname !== next.pathname) return "route";

  if (prev.hash !== next.hash && (isHashRoute(prev.hash) || isHashRoute(next.hash))) {
    return "route";
  }

  if (!sameRouteQuery(prev.searchParams, next.searchParams)) {
    return "route";
  }

  return "cosmetic";
}

/**
 * Returns true when a webNavigation/webRequest event belongs to an active tab document.
 * Omitted documentLifecycle is treated as active for compatibility with synthetic callers.
 */
export function isActiveTabEvent(d) {
  if (!d || typeof d !== "object") return false;
  if (typeof d.tabId !== "number" || !Number.isFinite(d.tabId) || d.tabId < 0) return false;
  if (d.documentLifecycle !== undefined && d.documentLifecycle !== "active") return false;
  return true;
}

export function createNavigationController({
  tabs,
  thumbnailCache,
  matchScheduler,
  probeController,
  checkSite,
} = {}) {
  const lastUrls = new Map(); // tabId -> Map<frameId, string>

  function getLastUrl(tabId, frameId = 0) {
    return lastUrls.get(tabId)?.get(frameId) ?? null;
  }

  function setLastUrl(tabId, frameId, url) {
    if (!url) return;
    let frames = lastUrls.get(tabId);
    if (!frames) {
      frames = new Map();
      lastUrls.set(tabId, frames);
    }
    frames.set(frameId, url);
  }

  function resetTabUrls(tabId, url) {
    if (url) {
      lastUrls.set(tabId, new Map([[0, url]]));
    } else {
      lastUrls.delete(tabId);
    }
  }

  function clearTabState(tabId, { cancelProbes = false } = {}) {
    thumbnailCache?.clear(tabId);
    matchScheduler?.cancelTab(tabId);
    if (cancelProbes) {
      probeController?.cancelTab(tabId);
    }
  }

  function teardownSubframeRoute(d) {
    const { tabId, frameId = 0, url } = d;
    setLastUrl(tabId, frameId, url);
    matchScheduler?.cancelFrame?.(tabId, frameId);
    // Through the probe controller, so streams waiting on this frame's old site are released.
    return probeController.onRouteTransition(d);
  }

  function onCommitted(d) {
    if (!isActiveTabEvent(d)) return Promise.resolve();
    const { tabId, frameId = 0, url } = d;
    if (frameId === 0) {
      resetTabUrls(tabId, url);
      clearTabState(tabId, { cancelProbes: true });
      tabs?.reset(tabId);
      if (probeController?.onRouteTransition) {
        return probeController.onRouteTransition(d);
      }
      return checkSite?.(tabId, frameId, url);
    }
    return teardownSubframeRoute(d);
  }

  function handleSameDocument(d) {
    if (!isActiveTabEvent(d)) return Promise.resolve();
    const { tabId, frameId = 0, url } = d;
    if (!url) return Promise.resolve();

    const prevUrl = getLastUrl(tabId, frameId) ?? tabs?.getFrameUrl?.(tabId, frameId) ?? null;
    const kind = classifyNavigation(prevUrl, url);

    if (kind === "same") {
      setLastUrl(tabId, frameId, url);
      return Promise.resolve();
    }

    if (kind === "cosmetic") {
      setLastUrl(tabId, frameId, url);
      if (frameId === 0) {
        tabs?.updatePageUrl?.(tabId, url);
      }
      return Promise.resolve();
    }

    // kind === "route"
    if (frameId === 0) {
      resetTabUrls(tabId, url);
      clearTabState(tabId);
      return probeController.onRouteTransition(d);
    }

    return teardownSubframeRoute(d);
  }

  function onTabRemoved(tabId) {
    lastUrls.delete(tabId);
    clearTabState(tabId, { cancelProbes: true });
    probeController?.forgetTab?.(tabId);
    tabs?.removeTab(tabId);
  }

  return {
    getLastUrl,
    onCommitted,
    onHistoryStateUpdated: handleSameDocument,
    onReferenceFragmentUpdated: handleSameDocument,
    onTabRemoved,
  };
}
