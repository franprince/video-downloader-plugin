import { test } from "node:test";
import assert from "node:assert/strict";
import { createActiveTabTracker } from "../lib/active-tabs.js";
import { createCookieStoreCache } from "../lib/cookie-store.js";
import { MatchScheduler, createSiteMatcher } from "../lib/matches.js";
import { classifyNavigation, createNavigationController, isActiveTabEvent } from "../lib/navigation.js";
import { createTabThumbnailCache } from "../lib/pagemeta.js";
import { createBadgeUpdater } from "../lib/popup-state.js";
import { createProbeController } from "../lib/probe.js";
import { TabStore } from "../lib/tabs.js";
import { deferred, tick } from "./helpers/async.js";

const VIDEO_A = "https://www.youtube.com/watch?v=aaa";
const VIDEO_B = "https://www.youtube.com/watch?v=bbb";
const FEED = "https://www.youtube.com/feed/subscriptions";
const ARTICLE = "https://blog.example.com/posts/demo";
const EMBED_1 = "https://player.vimeo.com/video/111";
const EMBED_2 = "https://player.vimeo.com/video/222";
const STREAM_OLD = "https://cdn.example.com/old/master.m3u8";
const STREAM_NEW = "https://cdn.example.com/new/master.m3u8";

function okInfo(extra = {}) {
  return {
    isPlaylist: false,
    title: "Video",
    thumbnail: null,
    duration: 60,
    extractor: "Generic",
    live: false,
    drm: false,
    heights: [720],
    childUrls: [],
    useCookies: false,
    ...extra,
  };
}

function makeNavigationHarness({
  matchImpl = async () => null,
  probeImpl,
  initialTabUrl = VIDEO_A,
  tabTitle = "Watch",
} = {}) {
  const tabs = new TabStore();
  const clearedThumbnails = [];
  const thumbnailCalls = [];
  const cancelledProbeIds = [];
  const matchCalls = [];
  const probeCalls = [];
  let nextProbeId = 1;
  let currentTabUrl = initialTabUrl;

  const thumbnailCache = {
    clear(tabId) {
      clearedThumbnails.push(tabId);
    },
  };

  const helper = {
    request(method, payload, { onId } = {}) {
      if (method === "cancel_probe") {
        cancelledProbeIds.push(...payload.requestIds);
        return Promise.resolve({});
      }
      assert.equal(method, "probe");
      const id = nextProbeId++;
      if (onId) onId(id);
      probeCalls.push({ id, ...payload });
      if (probeImpl) return probeImpl(payload, id);
      return Promise.resolve({ info: okInfo({ title: payload.title || "Video" }) });
    },
  };

  const matchScheduler = new MatchScheduler({
    runMatch: async (url) => {
      matchCalls.push(url);
      return matchImpl(url);
    },
  });

  let probeController;
  const siteMatcher = createSiteMatcher({
    scheduler: matchScheduler,
    tabs,
    getTab: async (tabId) => ({ id: tabId, url: currentTabUrl, title: tabTitle }),
    queryTabs: async () => [],
    probe: (tabId, item, options) => probeController.probe(tabId, item, options),
  });

  probeController = createProbeController({
    tabs,
    getTab: async (tabId) => ({ id: tabId, url: currentTabUrl, title: tabTitle }),
    addThumbnail: async (tabId, key) => {
      thumbnailCalls.push([tabId, key]);
    },
    collectCookies: async () => [],
    helper,
    checkSite: (tabId, frameId, url) => siteMatcher.checkSite(tabId, frameId, url),
  });

  const navigationController = createNavigationController({
    tabs,
    thumbnailCache,
    matchScheduler,
    probeController,
    checkSite: (tabId, frameId, url) => siteMatcher.checkSite(tabId, frameId, url),
  });

  return {
    tabs,
    thumbnailCache,
    matchScheduler,
    probeController,
    navigationController,
    clearedThumbnails,
    thumbnailCalls,
    cancelledProbeIds,
    matchCalls,
    probeCalls,
    setTabUrl(url) {
      currentTabUrl = url;
    },
  };
}

// ---------------------------------------------------------------- classifyNavigation

test("classifyNavigation identifies exact duplicate URLs as same", () => {
  assert.equal(classifyNavigation(VIDEO_A, VIDEO_A), "same");
  assert.equal(classifyNavigation("https://spa.example/#/video/1", "https://spa.example/#/video/1"), "same");
});

test("classifyNavigation treats cosmetic query changes, query reordering, and plain anchors as cosmetic", () => {
  assert.equal(classifyNavigation(VIDEO_A, `${VIDEO_A}&t=45`), "cosmetic");
  assert.equal(classifyNavigation(`${VIDEO_A}&t=45`, `${VIDEO_A}&time_continue=120`), "cosmetic");
  assert.equal(classifyNavigation(VIDEO_A, `${VIDEO_A}&start=10&utm_source=share&utm_medium=social`), "cosmetic");
  assert.equal(classifyNavigation(VIDEO_A, `${VIDEO_A}&si=abc123&fbclid=xyz`), "cosmetic");
  assert.equal(classifyNavigation("https://example.com/watch?v=aaa&list=1", "https://example.com/watch?list=1&v=aaa"), "cosmetic");
  assert.equal(classifyNavigation(ARTICLE, `${ARTICLE}#comments`), "cosmetic");
  assert.equal(classifyNavigation(`${ARTICLE}#section-1`, `${ARTICLE}#section-2`), "cosmetic");
  assert.equal(classifyNavigation(`${ARTICLE}#top`, ARTICLE), "cosmetic");
});

test("classifyNavigation treats origin, pathname, route query, hash-route, and missing/invalid prevUrl as route", () => {
  assert.equal(classifyNavigation(null, VIDEO_A), "route");
  assert.equal(classifyNavigation(undefined, VIDEO_A), "route");
  assert.equal(classifyNavigation("not-a-url", VIDEO_A), "route");
  assert.equal(classifyNavigation("https://a.example/v", "https://b.example/v"), "route");
  assert.equal(classifyNavigation(VIDEO_A, FEED), "route");
  assert.equal(classifyNavigation(VIDEO_A, VIDEO_B), "route");
  assert.equal(classifyNavigation("https://example.com/watch?id=1", "https://example.com/watch?id=2"), "route");
  assert.equal(classifyNavigation("https://example.com/watch?v=1", "https://example.com/watch?v=1&list=PL1"), "route");
  assert.equal(classifyNavigation("https://spa.example/#/video/1", "https://spa.example/#/video/2"), "route");
  assert.equal(classifyNavigation("https://spa.example/#!/watch/1", "https://spa.example/#!/watch/2"), "route");
  assert.equal(classifyNavigation("https://spa.example/", "https://spa.example/#/video/1"), "route");
  assert.equal(classifyNavigation("https://spa.example/#/video/1", "https://spa.example/"), "route");
});

// ---------------------------------------------------------------- createNavigationController

test("cosmetic replaceState and plain anchor updates preserve main-frame and embedded iframe site items with 0 new match/probe calls", async () => {
  const {
    tabs,
    navigationController,
    clearedThumbnails,
    matchCalls,
    probeCalls,
    setTabUrl,
  } = makeNavigationHarness({
    initialTabUrl: ARTICLE,
    matchImpl: async (url) => {
      if (url === ARTICLE) return "GenericSite";
      if (url === EMBED_1) return "Vimeo";
      return null;
    },
  });

  await navigationController.onCommitted({ tabId: 1, frameId: 0, url: ARTICLE });
  await navigationController.onCommitted({ tabId: 1, frameId: 5, url: EMBED_1 });

  assert.equal(tabs.get(1, ARTICLE).frameId, 0);
  assert.equal(tabs.get(1, EMBED_1).frameId, 5);
  assert.equal(matchCalls.length, 2);
  assert.equal(probeCalls.length, 2);
  clearedThumbnails.length = 0;

  // Cosmetic query change (?t=45&utm_source=share) on main frame.
  const cosmeticUrl1 = `${ARTICLE}?t=45&utm_source=share`;
  setTabUrl(cosmeticUrl1);
  await navigationController.onHistoryStateUpdated({ tabId: 1, frameId: 0, url: cosmeticUrl1 });

  // Plain anchor change (#comments) via onReferenceFragmentUpdated.
  const cosmeticUrl2 = `${cosmeticUrl1}#comments`;
  setTabUrl(cosmeticUrl2);
  await navigationController.onReferenceFragmentUpdated({ tabId: 1, frameId: 0, url: cosmeticUrl2 });

  // Exact duplicate URL is ignored.
  await navigationController.onHistoryStateUpdated({ tabId: 1, frameId: 0, url: cosmeticUrl2 });

  // Both main-frame and iframe site items remain intact, pageUrl updated, 0 new matches/probes/resets.
  assert.ok(tabs.get(1, ARTICLE));
  assert.ok(tabs.get(1, EMBED_1));
  assert.equal(tabs.get(1, ARTICLE).pageUrl, cosmeticUrl2);
  assert.equal(tabs.get(1, EMBED_1).pageUrl, cosmeticUrl2);
  assert.equal(navigationController.getLastUrl(1, 0), cosmeticUrl2);
  assert.equal(navigationController.getLastUrl(1, 5), EMBED_1);
  assert.equal(matchCalls.length, 2);
  assert.equal(probeCalls.length, 2);
  assert.deepEqual(clearedThumbnails, []);
});

test("onReferenceFragmentUpdated with hash-route change clears prior-route items, cancels stale probes, and checks new hash URL", async () => {
  const pendingProbes = new Map();
  const hash1 = "https://spa.example/#/video/1";
  const hash2 = "https://spa.example/#/video/2";

  const {
    tabs,
    navigationController,
    clearedThumbnails,
    cancelledProbeIds,
    matchCalls,
    probeCalls,
    setTabUrl,
  } = makeNavigationHarness({
    initialTabUrl: hash1,
    matchImpl: async (url) => (url.startsWith("https://spa.example/#/video/") ? "SpaExtractor" : null),
    probeImpl: (payload) => {
      const d = deferred();
      pendingProbes.set(payload.url, d);
      return d.promise;
    },
  });

  await navigationController.onCommitted({ tabId: 1, frameId: 0, url: hash1 });
  assert.ok(tabs.get(1, hash1));
  assert.equal(probeCalls.length, 1);
  clearedThumbnails.length = 0;

  // Navigate to #/video/2 via onReferenceFragmentUpdated while #/video/1 probe is still active.
  setTabUrl(hash2);
  await navigationController.onReferenceFragmentUpdated({ tabId: 1, frameId: 0, url: hash2 });

  assert.deepEqual(clearedThumbnails, [1]);
  assert.deepEqual(cancelledProbeIds, [1]);
  assert.equal(tabs.get(1, hash1), undefined);
  assert.ok(tabs.get(1, hash2));
  assert.deepEqual(matchCalls, [hash1, hash2]);
  assert.equal(navigationController.getLastUrl(1, 0), hash2);

  // Settle probes cleanly.
  pendingProbes.get(hash1).reject(new Error("Probe cancelled"));
  pendingProbes.get(hash2).resolve({ info: okInfo({ title: "Video 2" }) });
  await tick();
  assert.equal(tabs.get(1, hash2).status, "ready");
});

test("main-frame SPA route transition keeps streams fetched before it (as develop did) and adds new ones", async () => {
  const pendingMatches = new Map();
  const pendingProbes = new Map();

  const {
    tabs,
    probeController,
    navigationController,
    cancelledProbeIds,
    setTabUrl,
  } = makeNavigationHarness({
    initialTabUrl: VIDEO_A,
    matchImpl: (url) => {
      const d = deferred();
      pendingMatches.set(url, d);
      return d.promise;
    },
    probeImpl: (payload) => {
      const d = deferred();
      pendingProbes.set(payload.url, d);
      return d.promise;
    },
  });

  // Load route 1 (non-site page with active stream probe).
  const commit1 = navigationController.onCommitted({ tabId: 1, frameId: 0, url: VIDEO_A });
  pendingMatches.get(VIDEO_A).resolve(null);
  await commit1;

  const oldStreamPromise = probeController.onStreamFound(1, { kind: "hls", url: STREAM_OLD, size: null }, {});
  await tick();
  assert.ok(tabs.get(1, STREAM_OLD));

  // Real main-frame SPA transition to /feed/subscriptions.
  setTabUrl(FEED);
  const navPromise = navigationController.onHistoryStateUpdated({ tabId: 1, frameId: 0, url: FEED });

  // A stream fetched just before pushState is never requested again, so it stays and its probe
  // goes on; only site probes are cancelled on a route change.
  assert.ok(tabs.get(1, STREAM_OLD));
  assert.deepEqual(cancelledProbeIds, []);
  pendingProbes.get(STREAM_OLD).resolve({ info: okInfo({ title: "Old Stream" }) });
  await oldStreamPromise;

  // A new stream sniffed AFTER the transition started (while checkSite is still in-flight) is deferred until checkSite finishes.
  const newStreamPromise = probeController.onStreamFound(1, { kind: "hls", url: STREAM_NEW, size: null }, {});
  await tick();
  assert.ok(tabs.get(1, STREAM_NEW));
  assert.equal(tabs.get(1, STREAM_NEW).deferred, true);
  assert.equal(pendingProbes.has(STREAM_NEW), false);

  pendingMatches.get(FEED).resolve(null);
  await tick();
  assert.equal(pendingProbes.has(STREAM_NEW), true);

  pendingProbes.get(STREAM_NEW).resolve({ info: okInfo({ title: "New Stream" }) });
  await Promise.all([navPromise, newStreamPromise]);

  assert.deepEqual(tabs.items(1).map((i) => i.url), [STREAM_OLD, STREAM_NEW]);
  assert.equal(tabs.get(1, STREAM_NEW).status, "ready");
});

test("subframe history and hash updates touch only that frame's lastUrl and site items while preserving main frame and sibling iframes", async () => {
  const embedSibling = "https://player.vimeo.com/video/999";
  const embedHash1 = "https://player.example.com/#/clip/1";
  const embedHash2 = "https://player.example.com/#/clip/2";

  const {
    tabs,
    navigationController,
    clearedThumbnails,
    matchCalls,
  } = makeNavigationHarness({
    initialTabUrl: ARTICLE,
    matchImpl: async (url) => {
      if (url === ARTICLE) return "ArticleSite";
      if (url.startsWith("https://player.")) return "EmbedSite";
      return null;
    },
  });

  await navigationController.onCommitted({ tabId: 1, frameId: 0, url: ARTICLE });
  await navigationController.onCommitted({ tabId: 1, frameId: 5, url: EMBED_1 });
  await navigationController.onCommitted({ tabId: 1, frameId: 8, url: embedSibling });
  clearedThumbnails.length = 0;

  // Cosmetic update in subframe 5 does not clear or re-match anything.
  await navigationController.onHistoryStateUpdated({ tabId: 1, frameId: 5, url: `${EMBED_1}?t=15` });
  assert.equal(navigationController.getLastUrl(1, 5), `${EMBED_1}?t=15`);
  assert.ok(tabs.get(1, EMBED_1));
  assert.equal(matchCalls.length, 3);

  // Real route transition in subframe 5 replaces only subframe 5's site item.
  await navigationController.onHistoryStateUpdated({ tabId: 1, frameId: 5, url: EMBED_2 });
  assert.equal(navigationController.getLastUrl(1, 5), EMBED_2);
  assert.equal(navigationController.getLastUrl(1, 0), ARTICLE);
  assert.equal(navigationController.getLastUrl(1, 8), embedSibling);
  assert.equal(tabs.get(1, EMBED_1), undefined);
  assert.ok(tabs.get(1, EMBED_2));
  assert.equal(tabs.get(1, EMBED_2).frameId, 5);
  assert.ok(tabs.get(1, ARTICLE));
  assert.ok(tabs.get(1, embedSibling));
  assert.deepEqual(clearedThumbnails, []);

  // Hash-route transition in subframe 8 replaces only subframe 8's site item.
  await navigationController.onHistoryStateUpdated({ tabId: 1, frameId: 8, url: embedHash1 });
  assert.equal(tabs.get(1, embedSibling), undefined);
  assert.ok(tabs.get(1, embedHash1));

  await navigationController.onReferenceFragmentUpdated({ tabId: 1, frameId: 8, url: embedHash2 });
  assert.equal(tabs.get(1, embedHash1), undefined);
  assert.ok(tabs.get(1, embedHash2));
  assert.equal(tabs.get(1, embedHash2).frameId, 8);
  assert.ok(tabs.get(1, ARTICLE));
  assert.ok(tabs.get(1, EMBED_2));
});

test("onTabRemoved clears lastUrl entries, cancels active probes/navGenerations, and removes TabStore entries", async () => {
  const pendingMatches = new Map();
  const {
    tabs,
    navigationController,
    clearedThumbnails,
    matchScheduler,
  } = makeNavigationHarness({
    initialTabUrl: VIDEO_A,
    matchImpl: (url) => {
      const d = deferred();
      pendingMatches.set(url, d);
      return d.promise;
    },
  });

  const commit1 = navigationController.onCommitted({ tabId: 42, frameId: 0, url: VIDEO_A });
  pendingMatches.get(VIDEO_A).resolve("Youtube");
  await commit1;

  const commitSub = navigationController.onCommitted({ tabId: 42, frameId: 7, url: EMBED_1 });
  pendingMatches.get(EMBED_1).resolve("Vimeo");
  await commitSub;

  assert.equal(navigationController.getLastUrl(42, 0), VIDEO_A);
  assert.equal(navigationController.getLastUrl(42, 7), EMBED_1);
  assert.equal(tabs.items(42).length, 2);

  // Start an in-flight route transition, then close the tab before it resolves.
  const navInFlight = navigationController.onHistoryStateUpdated({ tabId: 42, frameId: 0, url: FEED });
  const genBeforeClose = matchScheduler.generation(42);
  clearedThumbnails.length = 0;

  navigationController.onTabRemoved(42);

  assert.equal(navigationController.getLastUrl(42, 0), null);
  assert.equal(navigationController.getLastUrl(42, 7), null);
  assert.equal(tabs.items(42).length, 0);
  assert.equal(tabs._tabs.has(42), false);
  assert.deepEqual(clearedThumbnails, [42]);
  assert.ok(matchScheduler.generation(42) > genBeforeClose);

  // Resolving the abandoned match after tab close leaves zero items behind.
  pendingMatches.get(FEED).resolve("Youtube");
  await navInFlight;
  assert.equal(tabs.items(42).length, 0);
  assert.equal(tabs._tabs.has(42), false);
});

test("when the iframe whose site hid the page's stream navigates away, the stream is released and probed", async () => {
  const { tabs, probeController, navigationController, probeCalls } = makeNavigationHarness({
    initialTabUrl: ARTICLE,
    matchImpl: async (url) => (url === EMBED_1 ? "Vimeo" : null),
    probeImpl: async (payload) => {
      if (payload.url === EMBED_1) return new Promise(() => {}); // the embed's probe is still running
      return { info: okInfo({ title: payload.title || "Video" }) };
    },
  });
  await navigationController.onCommitted({ tabId: 1, frameId: 0, url: ARTICLE });
  navigationController.onCommitted({ tabId: 1, frameId: 5, url: EMBED_1 });
  await tick();
  await tick();
  assert.ok(tabs.get(1, EMBED_1));

  // The page's own stream waits behind the embed's site row.
  await probeController.onStreamFound(1, { kind: "hls", url: STREAM_OLD, size: null }, {});
  assert.equal(tabs.get(1, STREAM_OLD).deferred, true);

  // The iframe loads a page without a video: its site row goes, and the stream must not stay stuck.
  await navigationController.onCommitted({ tabId: 1, frameId: 5, url: "https://ads.example/promo" });
  await tick();
  assert.equal(tabs.get(1, EMBED_1), undefined);
  assert.deepEqual(tabs.items(1).map((i) => i.url), [STREAM_OLD]);
  assert.equal(tabs.get(1, STREAM_OLD).deferred, false);
  assert.ok(probeCalls.some((p) => p.url === STREAM_OLD));
  assert.equal(tabs.get(1, STREAM_OLD).status, "ready");
});

test("subframe navigation cancels in-flight match so superseded iframe site never re-enters TabStore or starts a probe", async () => {
  const pendingMatches = new Map();
  const { tabs, navigationController, probeCalls } = makeNavigationHarness({
    initialTabUrl: ARTICLE,
    matchImpl: (url) => {
      const d = deferred();
      pendingMatches.set(url, d);
      return d.promise;
    },
  });

  const mainCommit = navigationController.onCommitted({ tabId: 1, frameId: 0, url: ARTICLE });
  pendingMatches.get(ARTICLE).resolve(null);
  await mainCommit;

  // Subframe 5 starts matching EMBED_1, then navigates to a non-video page before match resolves.
  const sub1 = navigationController.onCommitted({ tabId: 1, frameId: 5, url: EMBED_1 });
  const sub2 = navigationController.onCommitted({ tabId: 1, frameId: 5, url: "https://ads.example/blank" });

  pendingMatches.get(EMBED_1).resolve("Vimeo");
  await sub1;
  await tick();
  pendingMatches.get("https://ads.example/blank").resolve(null);
  await sub2;

  assert.equal(tabs.get(1, EMBED_1), undefined);
  assert.equal(tabs.items(1).length, 0);
  assert.equal(probeCalls.length, 0);

  // Same-document route change in subframe 5 also cancels an in-flight match.
  const sub3 = navigationController.onHistoryStateUpdated({ tabId: 1, frameId: 5, url: EMBED_2 });
  const sub4 = navigationController.onHistoryStateUpdated({ tabId: 1, frameId: 5, url: "https://ads.example/other" });

  pendingMatches.get(EMBED_2).resolve("Vimeo");
  await sub3;
  await tick();
  pendingMatches.get("https://ads.example/other").resolve(null);
  await sub4;

  assert.equal(tabs.get(1, EMBED_2), undefined);
  assert.equal(tabs.items(1).length, 0);
  assert.equal(probeCalls.length, 0);
});

test("subframe navigation cancels its active site probe with cancel_probe without affecting main-frame or sibling probes", async () => {
  const pendingProbes = new Map();
  const embedSibling = "https://player.vimeo.com/video/999";

  const { tabs, navigationController, cancelledProbeIds, probeCalls } = makeNavigationHarness({
    initialTabUrl: ARTICLE,
    matchImpl: async (url) => {
      if (url === ARTICLE) return "ArticleSite";
      if (url.startsWith("https://player.vimeo.com/")) return "Vimeo";
      return null;
    },
    probeImpl: (payload) => {
      const d = deferred();
      pendingProbes.set(payload.url, d);
      return d.promise;
    },
  });

  await navigationController.onCommitted({ tabId: 1, frameId: 0, url: ARTICLE });
  await navigationController.onCommitted({ tabId: 1, frameId: 5, url: EMBED_1 });
  await navigationController.onCommitted({ tabId: 1, frameId: 8, url: embedSibling });
  await tick();

  // ARTICLE (id 1) and EMBED_1 (id 2) are active; embedSibling is queued (per-tab cap is 2).
  assert.deepEqual(probeCalls.map((p) => [p.id, p.url]), [
    [1, ARTICLE],
    [2, EMBED_1],
  ]);

  // Navigating subframe 5 away cancels only EMBED_1 (id 2), letting sibling drain into slot 2.
  await navigationController.onCommitted({ tabId: 1, frameId: 5, url: "https://ads.example/empty" });
  await tick();

  assert.deepEqual(cancelledProbeIds, [2]);
  assert.equal(tabs.get(1, EMBED_1), undefined);
  assert.ok(tabs.get(1, ARTICLE));
  assert.ok(tabs.get(1, embedSibling));
  assert.deepEqual(probeCalls.map((p) => [p.id, p.url]), [
    [1, ARTICLE],
    [2, EMBED_1],
    [3, embedSibling],
  ]);

  pendingProbes.get(EMBED_1).reject(new Error("Probe cancelled"));
  pendingProbes.get(ARTICLE).resolve({ info: okInfo({ title: "Article" }) });
  pendingProbes.get(embedSibling).resolve({ info: okInfo({ title: "Sibling" }) });
  await tick();
  assert.equal(tabs.get(1, ARTICLE).status, "ready");
  assert.equal(tabs.get(1, embedSibling).status, "ready");
});

test("subframe about:blank commit during main-frame SPA navigation does not flush deferred streams early", async () => {
  const pendingMatches = new Map();
  const { tabs, probeController, navigationController, probeCalls, setTabUrl } = makeNavigationHarness({
    initialTabUrl: VIDEO_A,
    matchImpl: (url) => {
      if (url === VIDEO_A) return Promise.resolve("Youtube");
      const d = deferred();
      pendingMatches.set(url, d);
      return d.promise;
    },
  });

  await navigationController.onCommitted({ tabId: 1, frameId: 0, url: VIDEO_A });
  await probeController.onStreamFound(1, { kind: "hls", url: STREAM_OLD, size: null }, {});
  assert.equal(tabs.get(1, STREAM_OLD).deferred, true);
  assert.equal(probeCalls.length, 1); // only VIDEO_A site probe

  // Main-frame SPA transition starts awaiting match for FEED.
  setTabUrl(FEED);
  const mainNav = navigationController.onHistoryStateUpdated({ tabId: 1, frameId: 0, url: FEED });
  assert.equal(tabs.hasSite(1), false);

  // Subframe commits about:blank while main-frame match is still pending.
  await navigationController.onCommitted({ tabId: 1, frameId: 5, url: "about:blank" });
  assert.equal(tabs.get(1, STREAM_OLD).deferred, true);
  assert.equal(probeCalls.length, 1);

  // Once main-frame match resolves with no extractor, deferred stream flushes and probes normally.
  pendingMatches.get(FEED).resolve(null);
  await mainNav;
  assert.equal(tabs.get(1, STREAM_OLD).deferred, false);
  assert.equal(tabs.get(1, STREAM_OLD).status, "ready");
  assert.deepEqual(probeCalls.map((p) => p.url), [VIDEO_A, STREAM_OLD]);
});

test("lifecycle handlers execute teardown side effects in exact order and respect optional dependencies", () => {
  const events = [];
  const controller = createNavigationController({
    tabs: {
      reset(tabId) {
        events.push(["tabs.reset", tabId]);
      },
      removeTab(tabId) {
        events.push(["tabs.removeTab", tabId]);
      },
    },
    thumbnailCache: {
      clear(tabId) {
        events.push(["thumbnailCache.clear", tabId]);
      },
    },
    matchScheduler: {
      cancelTab(tabId) {
        events.push(["matchScheduler.cancelTab", tabId]);
      },
      cancelFrame(tabId, frameId) {
        events.push(["matchScheduler.cancelFrame", tabId, frameId]);
      },
    },
    probeController: {
      cancelTab(tabId) {
        events.push(["probeController.cancelTab", tabId]);
      },
      onRouteTransition(d) {
        events.push(["probeController.onRouteTransition", d.tabId, d.frameId ?? 0, d.url]);
        return `route:${d.url}`;
      },
    },
    checkSite(tabId, frameId, url) {
      events.push(["checkSite", tabId, frameId, url]);
      return `check:${url}`;
    },
  });

  // Main-frame commit
  assert.equal(
    controller.onCommitted({ tabId: 1, frameId: 0, url: VIDEO_A }),
    `route:${VIDEO_A}`,
  );
  assert.deepEqual(events, [
    ["thumbnailCache.clear", 1],
    ["matchScheduler.cancelTab", 1],
    ["probeController.cancelTab", 1],
    ["tabs.reset", 1],
    ["probeController.onRouteTransition", 1, 0, VIDEO_A],
  ]);
  assert.equal(controller.getLastUrl(1, 0), VIDEO_A);

  // Subframe commit
  events.length = 0;
  assert.equal(
    controller.onCommitted({ tabId: 1, frameId: 5, url: EMBED_1 }),
    `route:${EMBED_1}`,
  );
  assert.deepEqual(events, [
    ["matchScheduler.cancelFrame", 1, 5],
    ["probeController.onRouteTransition", 1, 5, EMBED_1],
  ]);
  assert.equal(controller.getLastUrl(1, 5), EMBED_1);

  // Main-frame history route transition (must not call probeController.cancelTab or tabs.reset)
  events.length = 0;
  assert.equal(
    controller.onHistoryStateUpdated({ tabId: 1, frameId: 0, url: VIDEO_B }),
    `route:${VIDEO_B}`,
  );
  assert.deepEqual(events, [
    ["thumbnailCache.clear", 1],
    ["matchScheduler.cancelTab", 1],
    ["probeController.onRouteTransition", 1, 0, VIDEO_B],
  ]);
  assert.equal(controller.getLastUrl(1, 0), VIDEO_B);
  assert.equal(controller.getLastUrl(1, 5), null);

  // Subframe history route transition
  events.length = 0;
  assert.equal(
    controller.onHistoryStateUpdated({ tabId: 1, frameId: 5, url: EMBED_2 }),
    `route:${EMBED_2}`,
  );
  assert.deepEqual(events, [
    ["matchScheduler.cancelFrame", 1, 5],
    ["probeController.onRouteTransition", 1, 5, EMBED_2],
  ]);
  assert.equal(controller.getLastUrl(1, 5), EMBED_2);

  // Main-frame hash-route transition via onReferenceFragmentUpdated
  events.length = 0;
  const hashRoute1 = "https://spa.example/#/video/1";
  assert.equal(
    controller.onReferenceFragmentUpdated({ tabId: 1, frameId: 0, url: hashRoute1 }),
    `route:${hashRoute1}`,
  );
  assert.deepEqual(events, [
    ["thumbnailCache.clear", 1],
    ["matchScheduler.cancelTab", 1],
    ["probeController.onRouteTransition", 1, 0, hashRoute1],
  ]);

  // Subframe hash-route transition via onReferenceFragmentUpdated
  events.length = 0;
  const embedHash = "https://player.example.com/#/clip/1";
  assert.equal(
    controller.onReferenceFragmentUpdated({ tabId: 1, frameId: 5, url: embedHash }),
    `route:${embedHash}`,
  );
  assert.deepEqual(events, [
    ["matchScheduler.cancelFrame", 1, 5],
    ["probeController.onRouteTransition", 1, 5, embedHash],
  ]);

  // Tab removal
  events.length = 0;
  controller.onTabRemoved(1);
  assert.deepEqual(events, [
    ["thumbnailCache.clear", 1],
    ["matchScheduler.cancelTab", 1],
    ["probeController.cancelTab", 1],
    ["tabs.removeTab", 1],
  ]);
  assert.equal(controller.getLastUrl(1, 0), null);
  assert.equal(controller.getLastUrl(1, 5), null);

  // Optional dependencies omitted remain safe
  const empty = createNavigationController();
  assert.equal(empty.onCommitted({ tabId: 2, frameId: 0, url: ARTICLE }), undefined);
  assert.doesNotThrow(() => empty.onTabRemoved(2));

  const withoutCancelFrame = createNavigationController({
    matchScheduler: {
      cancelTab() {},
    },
    probeController: {
      cancelTab() {},
      onRouteTransition(d) {
        return d.url;
      },
    },
  });
  assert.equal(withoutCancelFrame.onCommitted({ tabId: 3, frameId: 0, url: ARTICLE }), ARTICLE);
  assert.equal(withoutCancelFrame.onCommitted({ tabId: 3, frameId: 4, url: EMBED_1 }), EMBED_1);
  assert.equal(withoutCancelFrame.onHistoryStateUpdated({ tabId: 3, frameId: 0, url: FEED }), FEED);
  assert.doesNotThrow(() => withoutCancelFrame.onTabRemoved(3));

  const withoutOnRouteTransition = createNavigationController({
    probeController: {
      cancelTab() {},
    },
    checkSite(tabId, frameId, url) {
      return `check:${tabId}:${frameId}:${url}`;
    },
  });
  assert.equal(
    withoutOnRouteTransition.onCommitted({ tabId: 4, frameId: 0, url: ARTICLE }),
    `check:4:0:${ARTICLE}`,
  );
});

test("main-frame onCommitted defers early streams during in-flight match on a supported site and dispatches site probe immediately", async () => {
  const pendingMatches = new Map();
  const pendingProbes = new Map();
  const {
    tabs,
    probeController,
    navigationController,
    thumbnailCalls,
    probeCalls,
  } = makeNavigationHarness({
    initialTabUrl: VIDEO_A,
    matchImpl: (url) => {
      const d = deferred();
      pendingMatches.set(url, d);
      return d.promise;
    },
    probeImpl: (payload) => {
      const d = deferred();
      pendingProbes.set(payload.url, d);
      return d.promise;
    },
  });

  const commitPromise = navigationController.onCommitted({ tabId: 1, frameId: 0, url: VIDEO_A });
  const changed = [];
  tabs.onChange((tabId) => changed.push(tabId));

  // Two HLS streams arrive while site match is in flight (would otherwise fill both per-tab probe slots).
  await probeController.onStreamFound(1, { kind: "hls", url: STREAM_OLD, size: null }, {});
  await probeController.onStreamFound(1, { kind: "hls", url: STREAM_NEW, size: null }, {});
  await tick();

  assert.deepEqual(changed, []);
  assert.equal(thumbnailCalls.length, 0);
  assert.equal(probeCalls.length, 0);
  assert.equal(tabs.get(1, STREAM_OLD).deferred, true);
  assert.equal(tabs.get(1, STREAM_NEW).deferred, true);

  // Site match resolves -> site probe dispatches immediately with 0 stream probes and 0 wasted thumbnails.
  pendingMatches.get(VIDEO_A).resolve("Youtube");
  await tick();

  assert.deepEqual(changed, [1]);
  assert.equal(thumbnailCalls.length, 0);
  assert.deepEqual(
    probeCalls.map((p) => ({ url: p.url, kind: p.kind })),
    [{ url: VIDEO_A, kind: "site" }],
  );

  pendingProbes.get(VIDEO_A).resolve({ info: okInfo({ title: "Video A" }) });
  await commitPromise;
  await tick();

  assert.equal(thumbnailCalls.length, 0);
  assert.equal(probeCalls.length, 1);
  assert.equal(tabs.get(1, VIDEO_A).status, "ready");
  assert.equal(tabs.get(1, STREAM_OLD).deferred, true);
  assert.equal(tabs.get(1, STREAM_NEW).deferred, true);
  assert.deepEqual(tabs.items(1).map((i) => i.url), [VIDEO_A]);
});

test("main-frame onCommitted flushes and probes deferred streams once when match returns no extractor", async () => {
  const pendingMatches = new Map();
  const {
    tabs,
    probeController,
    navigationController,
    thumbnailCalls,
    probeCalls,
  } = makeNavigationHarness({
    initialTabUrl: ARTICLE,
    matchImpl: (url) => {
      const d = deferred();
      pendingMatches.set(url, d);
      return d.promise;
    },
  });

  const commitPromise = navigationController.onCommitted({ tabId: 1, frameId: 0, url: ARTICLE });
  const changed = [];
  tabs.onChange((tabId) => changed.push(tabId));

  await probeController.onStreamFound(1, { kind: "hls", url: STREAM_OLD, size: null }, {});
  await probeController.onStreamFound(1, { kind: "hls", url: STREAM_NEW, size: null }, {});
  await tick();

  assert.deepEqual(changed, []);
  assert.equal(thumbnailCalls.length, 0);
  assert.equal(probeCalls.length, 0);
  assert.equal(tabs.get(1, STREAM_OLD).deferred, true);
  assert.equal(tabs.get(1, STREAM_NEW).deferred, true);

  // Match returns no extractor -> deferred streams flush once, fetch thumbnails, and probe.
  pendingMatches.get(ARTICLE).resolve(null);
  await commitPromise;

  assert.ok(changed.includes(1));
  assert.deepEqual(thumbnailCalls, [[1, STREAM_OLD], [1, STREAM_NEW]]);
  assert.deepEqual(probeCalls.map((p) => p.url), [STREAM_OLD, STREAM_NEW]);
  assert.equal(tabs.get(1, STREAM_OLD).deferred, false);
  assert.equal(tabs.get(1, STREAM_NEW).deferred, false);
  assert.equal(tabs.get(1, STREAM_OLD).status, "ready");
  assert.equal(tabs.get(1, STREAM_NEW).status, "ready");
});

test("superseded main-frame onCommitted does not flush deferred streams after second navigation or tab removal", async () => {
  const pendingMatches = new Map();
  const {
    tabs,
    probeController,
    navigationController,
    thumbnailCalls,
    probeCalls,
    setTabUrl,
  } = makeNavigationHarness({
    initialTabUrl: ARTICLE,
    matchImpl: (url) => {
      const d = deferred();
      pendingMatches.set(url, d);
      return d.promise;
    },
  });

  // Case 1: Second main-frame onCommitted interrupts first in-flight commit.
  const commit1 = navigationController.onCommitted({ tabId: 1, frameId: 0, url: ARTICLE });
  await probeController.onStreamFound(1, { kind: "hls", url: STREAM_OLD, size: null }, {});
  assert.equal(tabs.get(1, STREAM_OLD).deferred, true);

  setTabUrl(VIDEO_B);
  const commit2 = navigationController.onCommitted({ tabId: 1, frameId: 0, url: VIDEO_B });
  await probeController.onStreamFound(1, { kind: "hls", url: STREAM_NEW, size: null }, {});
  assert.equal(tabs.get(1, STREAM_OLD), undefined);
  assert.equal(tabs.get(1, STREAM_NEW).deferred, true);

  // First commit's match resolves to null while second commit is still in flight -> must NOT flush.
  pendingMatches.get(ARTICLE).resolve(null);
  await commit1;
  assert.equal(thumbnailCalls.length, 0);
  assert.equal(probeCalls.length, 0);
  assert.equal(tabs.get(1, STREAM_NEW).deferred, true);

  // Second commit matches VIDEO_B -> stream stays deferred, only VIDEO_B is probed.
  await tick();
  pendingMatches.get(VIDEO_B).resolve("Youtube");
  await commit2;
  assert.equal(thumbnailCalls.length, 0);
  assert.deepEqual(probeCalls.map((p) => p.url), [VIDEO_B]);
  assert.equal(tabs.get(1, STREAM_NEW).deferred, true);

  // Case 2: onTabRemoved interrupts an in-flight main-frame commit.
  probeCalls.length = 0;
  setTabUrl(FEED);
  const commit3 = navigationController.onCommitted({ tabId: 2, frameId: 0, url: FEED });
  await probeController.onStreamFound(2, { kind: "hls", url: STREAM_OLD, size: null }, {});
  assert.equal(tabs.get(2, STREAM_OLD).deferred, true);

  navigationController.onTabRemoved(2);
  pendingMatches.get(FEED).resolve(null);
  await commit3;

  assert.equal(tabs.get(2, STREAM_OLD), undefined);
  assert.equal(thumbnailCalls.length, 0);
  assert.equal(probeCalls.length, 0);
});

// ---------------------------------------------------------------- isActiveTabEvent

test("isActiveTabEvent accepts active and omitted documentLifecycle with non-negative tabId and rejects non-active or invalid events", () => {
  // Active and omitted documentLifecycle with valid non-negative tabIds
  assert.equal(isActiveTabEvent({ tabId: 0 }), true);
  assert.equal(isActiveTabEvent({ tabId: 7 }), true);
  assert.equal(isActiveTabEvent({ tabId: 7, documentLifecycle: undefined }), true);
  assert.equal(isActiveTabEvent({ tabId: 7, documentLifecycle: "active" }), true);
  assert.equal(isActiveTabEvent({ tabId: 0, documentLifecycle: "active" }), true);

  // Non-active documentLifecycles
  assert.equal(isActiveTabEvent({ tabId: 7, documentLifecycle: "prerender" }), false);
  assert.equal(isActiveTabEvent({ tabId: 7, documentLifecycle: "cached" }), false);
  assert.equal(isActiveTabEvent({ tabId: 7, documentLifecycle: "pending_deletion" }), false);
  assert.equal(isActiveTabEvent({ tabId: 7, documentLifecycle: null }), false);
  assert.equal(isActiveTabEvent({ tabId: 7, documentLifecycle: "" }), false);

  // Negative or invalid tabIds
  assert.equal(isActiveTabEvent({ tabId: -1 }), false);
  assert.equal(isActiveTabEvent({ tabId: -1, documentLifecycle: "active" }), false);
  assert.equal(isActiveTabEvent({ tabId: -42, documentLifecycle: "prerender" }), false);
  assert.equal(isActiveTabEvent({ tabId: undefined }), false);
  assert.equal(isActiveTabEvent({ tabId: null }), false);
  assert.equal(isActiveTabEvent({ tabId: "7" }), false);
  assert.equal(isActiveTabEvent({ tabId: Number.NaN }), false);
  assert.equal(isActiveTabEvent({ tabId: Number.POSITIVE_INFINITY }), false);
  assert.equal(isActiveTabEvent({ tabId: Number.NEGATIVE_INFINITY }), false);

  // Missing or non-object event details
  assert.equal(isActiveTabEvent(null), false);
  assert.equal(isActiveTabEvent(undefined), false);
  assert.equal(isActiveTabEvent("invalid"), false);
});

test("createNavigationController ignores non-active documentLifecycles and negative tabIds across onCommitted, onHistoryStateUpdated, and onReferenceFragmentUpdated", async () => {
  const {
    tabs,
    probeController,
    navigationController,
    matchScheduler,
    clearedThumbnails,
    matchCalls,
    probeCalls,
    setTabUrl,
  } = makeNavigationHarness({
    initialTabUrl: ARTICLE,
    matchImpl: async (url) => {
      if (url === EMBED_1 || url === VIDEO_A || url === VIDEO_B) return "Vimeo";
      return null;
    },
  });

  // Active main-frame page loads with a sniffed HLS stream.
  await navigationController.onCommitted({ tabId: 7, frameId: 0, url: ARTICLE, documentLifecycle: "active" });
  await probeController.onStreamFound(7, { kind: "hls", url: STREAM_OLD, size: null }, {});
  await tick();

  assert.deepEqual(tabs.items(7).map((i) => i.url), [STREAM_OLD]);
  assert.equal(navigationController.getLastUrl(7, 0), ARTICLE);
  const genBefore = matchScheduler.generation(7);
  const matchCountBefore = matchCalls.length;
  const probeCountBefore = probeCalls.length;
  clearedThumbnails.length = 0;

  const handlers = ["onCommitted", "onHistoryStateUpdated", "onReferenceFragmentUpdated"];
  const nonActiveLifecycles = ["prerender", "cached", "pending_deletion"];

  // Non-active lifecycles on active tab (both main-frame and non-zero frameId) must be ignored.
  for (const lifecycle of nonActiveLifecycles) {
    for (const handler of handlers) {
      for (const frameId of [0, 12]) {
        const result = navigationController[handler]({
          tabId: 7,
          frameId,
          url: EMBED_1,
          documentLifecycle: lifecycle,
        });
        assert.ok(result instanceof Promise);
        await result;
      }
    }
  }

  // Negative tabId events (active, omitted, and non-active lifecycles) must be ignored.
  for (const handler of handlers) {
    for (const event of [
      { tabId: -1, frameId: 0, url: EMBED_1 },
      { tabId: -1, frameId: 0, url: EMBED_1, documentLifecycle: "active" },
      { tabId: -1, frameId: 12, url: EMBED_1, documentLifecycle: "prerender" },
    ]) {
      const result = navigationController[handler](event);
      assert.ok(result instanceof Promise);
      await result;
    }
  }

  // Active tab state, lastUrls, matchScheduler, thumbnailCache, and probeController remain untouched.
  assert.deepEqual(tabs.items(7).map((i) => i.url), [STREAM_OLD]);
  assert.equal(tabs.get(7, EMBED_1), undefined);
  assert.equal(navigationController.getLastUrl(7, 0), ARTICLE);
  assert.equal(navigationController.getLastUrl(7, 12), null);
  assert.equal(navigationController.getLastUrl(-1, 0), null);
  assert.equal(navigationController.getLastUrl(-1, 12), null);
  assert.equal(matchScheduler.generation(7), genBefore);
  assert.equal(matchCalls.length, matchCountBefore);
  assert.equal(probeCalls.length, probeCountBefore);
  assert.deepEqual(clearedThumbnails, []);

  // When the prerendered page is activated, Chromium emits onCommitted with frameId 0 and documentLifecycle "active".
  setTabUrl(VIDEO_A);
  await navigationController.onCommitted({ tabId: 7, frameId: 0, url: VIDEO_A, documentLifecycle: "active" });
  assert.equal(navigationController.getLastUrl(7, 0), VIDEO_A);
  assert.ok(tabs.get(7, VIDEO_A));
  assert.equal(tabs.get(7, STREAM_OLD), undefined);

  // Subsequent active and omitted-lifecycle same-document transitions still work.
  setTabUrl(VIDEO_B);
  await navigationController.onHistoryStateUpdated({ tabId: 7, frameId: 0, url: VIDEO_B, documentLifecycle: "active" });
  assert.equal(navigationController.getLastUrl(7, 0), VIDEO_B);
  assert.ok(tabs.get(7, VIDEO_B));

  const hashRoute = "https://spa.example/#/video/9";
  setTabUrl(hashRoute);
  await navigationController.onReferenceFragmentUpdated({ tabId: 7, frameId: 0, url: hashRoute });
  assert.equal(navigationController.getLastUrl(7, 0), hashRoute);
});

// ---------------------------------------------------------------- tab replacement cleanup

test("replaced tab cleanup transfers activeTabs status to addedTabId while clearing TabStore, cookieStoreCache, badge, thumbnailCache, and lastUrls for removedTabId", async () => {
  const tabs = new TabStore();
  const promoted = [];
  const demoted = [];
  const activeTabs = createActiveTabTracker();
  activeTabs.subscribe({
    onPromote: (tabId) => promoted.push(tabId),
    onDemote: (tabId) => demoted.push(tabId),
  });

  let cookieStoreFetches = 0;
  let cookieStores = [{ id: "store-0", tabIds: [42, 99] }];
  const cookieStoreCache = createCookieStoreCache({
    getAllCookieStores: async () => {
      cookieStoreFetches += 1;
      return cookieStores;
    },
  });

  const badgeCalls = [];
  const badge = createBadgeUpdater({
    setBadgeText: (details) => {
      badgeCalls.push(details);
    },
  });

  const thumbnailFetches = [];
  const thumbnailCache = createTabThumbnailCache({
    fetchThumbnail: async (tabId) => {
      thumbnailFetches.push(tabId);
      return `https://cdn.example.com/thumb-${tabId}.jpg`;
    },
  });

  const matchScheduler = new MatchScheduler({
    runMatch: async () => "Youtube",
  });

  const tabUrls = new Map([
    [42, VIDEO_A],
    [99, VIDEO_B],
  ]);

  let probeController;
  const siteMatcher = createSiteMatcher({
    scheduler: matchScheduler,
    tabs,
    getTab: async (tabId) => ({ id: tabId, url: tabUrls.get(tabId), title: `Tab ${tabId}` }),
    queryTabs: async () => [],
    probe: (tabId, item, options) => probeController.probe(tabId, item, options),
    activeTabs,
  });

  probeController = createProbeController({
    tabs,
    getTab: async (tabId) => ({ id: tabId, url: tabUrls.get(tabId), title: `Tab ${tabId}` }),
    activeTabs,
    addThumbnail: async (tabId, key) => {
      const thumbnail = await thumbnailCache.get(tabId);
      tabs.setItemMeta(tabId, key, { thumbnail });
    },
    collectCookies: async () => [],
    helper: {
      request: async () => ({ info: okInfo() }),
    },
    checkSite: (tabId, frameId, url) => siteMatcher.checkSite(tabId, frameId, url),
  });

  const navigationController = createNavigationController({
    tabs,
    thumbnailCache,
    matchScheduler,
    probeController,
    checkSite: (tabId, frameId, url) => siteMatcher.checkSite(tabId, frameId, url),
  });

  function cleanupTabResources(tabId) {
    badge.clear(tabId);
    cookieStoreCache.clear(tabId);
    navigationController.onTabRemoved(tabId);
  }

  // Populate state for active removedTabId (42) and prerendered addedTabId (99).
  activeTabs.onTabActivated({ tabId: 42, windowId: 1 });
  await navigationController.onCommitted({ tabId: 42, frameId: 0, url: VIDEO_A });
  await navigationController.onCommitted({ tabId: 42, frameId: 5, url: EMBED_1 });
  await navigationController.onCommitted({ tabId: 99, frameId: 0, url: VIDEO_B });
  assert.equal(await cookieStoreCache.get(42), "store-0");
  assert.equal(await cookieStoreCache.get(99), "store-0");
  assert.equal(await thumbnailCache.get(42), "https://cdn.example.com/thumb-42.jpg");
  assert.equal(await thumbnailCache.get(99), "https://cdn.example.com/thumb-99.jpg");
  await badge.update(42, 2);
  await badge.update(99, 1);

  assert.equal(activeTabs.isActiveTab(42), true);
  assert.equal(activeTabs.isActiveTab(99), false);
  assert.equal(tabs.items(42).length, 2);
  assert.equal(tabs.items(99).length, 1);
  promoted.length = 0;
  demoted.length = 0;
  badgeCalls.length = 0;
  thumbnailFetches.length = 0;
  cookieStoreFetches = 0;
  cookieStores = [{ id: "store-0", tabIds: [99] }];

  // Replace tab 42 with tab 99.
  activeTabs.onTabReplaced(99, 42);
  cleanupTabResources(42);

  // TabStore and lastUrls cleared for 42, intact for 99.
  assert.equal(tabs._tabs.has(42), false);
  assert.deepEqual(tabs.items(42), []);
  assert.equal(navigationController.getLastUrl(42, 0), null);
  assert.equal(navigationController.getLastUrl(42, 5), null);
  assert.equal(tabs.items(99).length, 1);
  assert.equal(navigationController.getLastUrl(99, 0), VIDEO_B);

  // activeTabs demoted 42 and transferred active status to 99.
  assert.equal(activeTabs.isActiveTab(42), false);
  assert.equal(activeTabs.isActiveTab(99), true);
  assert.deepEqual(demoted, [42]);
  assert.deepEqual(promoted, [99]);

  // cookieStoreCache cleared 42 (triggers refresh and returns null), kept 99 cached.
  assert.equal(await cookieStoreCache.get(99), "store-0");
  assert.equal(cookieStoreFetches, 0);
  assert.equal(await cookieStoreCache.get(42), null);
  assert.equal(cookieStoreFetches, 1);

  // badge cleared 42 (re-emits same count), kept 99 deduplicated.
  assert.equal(await badge.update(99, 1), false);
  assert.equal(await badge.update(42, 2), true);
  assert.deepEqual(badgeCalls, [{ tabId: 42, text: "2" }]);

  // thumbnailCache cleared 42 (re-fetches), kept 99 cached.
  await thumbnailCache.get(99);
  await thumbnailCache.get(42);
  assert.deepEqual(thumbnailFetches, [42]);
});

test("replaced tab cleanup cancels active helper probes and stops probeController.reprobeAll from querying removedTabId after helper reconnect", async () => {
  const pendingProbes = new Map();
  const cancelledProbeIds = [];
  const getTabCalls = [];
  let nextProbeId = 1;

  const tabs = new TabStore();
  const activeTabs = createActiveTabTracker();
  const matchScheduler = new MatchScheduler({
    runMatch: async () => "Youtube",
  });

  const liveTabs = new Map([
    [42, { id: 42, url: VIDEO_A, title: "Old Tab", status: "complete", discarded: false }],
    [99, { id: 99, url: VIDEO_B, title: "New Tab", status: "complete", discarded: false }],
  ]);

  const getTab = async (tabId) => {
    getTabCalls.push(tabId);
    const tab = liveTabs.get(tabId);
    if (!tab) throw new Error(`No tab with id: ${tabId}`);
    return tab;
  };

  let probeController;
  const siteMatcher = createSiteMatcher({
    scheduler: matchScheduler,
    tabs,
    getTab,
    queryTabs: async () => [],
    probe: (tabId, item, options) => probeController.probe(tabId, item, options),
    activeTabs,
  });

  probeController = createProbeController({
    tabs,
    getTab,
    activeTabs,
    addThumbnail: async () => {},
    collectCookies: async () => [],
    helper: {
      request(method, payload, { onId } = {}) {
        if (method === "cancel_probe") {
          cancelledProbeIds.push(...payload.requestIds);
          return Promise.resolve({});
        }
        assert.equal(method, "probe");
        const id = nextProbeId++;
        if (onId) onId(id);
        const d = deferred();
        pendingProbes.set(id, d);
        return d.promise;
      },
    },
    checkSite: (tabId, frameId, url) => siteMatcher.checkSite(tabId, frameId, url),
  });

  const navigationController = createNavigationController({
    tabs,
    matchScheduler,
    probeController,
    checkSite: (tabId, frameId, url) => siteMatcher.checkSite(tabId, frameId, url),
  });

  // Start active probes on both tab 42 and tab 99.
  const commit42 = navigationController.onCommitted({ tabId: 42, frameId: 0, url: VIDEO_A });
  const commit99 = navigationController.onCommitted({ tabId: 99, frameId: 0, url: VIDEO_B });
  await tick();
  await tick();

  assert.equal(pendingProbes.size, 2);
  assert.equal(tabs.get(42, VIDEO_A).status, "probing");
  assert.equal(tabs.get(99, VIDEO_B).status, "probing");

  // Tab 42 is replaced: remove from liveTabs and run cleanup.
  liveTabs.delete(42);
  activeTabs.onTabRemoved(42);
  navigationController.onTabRemoved(42);

  // Active probe for tab 42 is cancelled immediately; tab 99's probe stays active.
  assert.deepEqual(cancelledProbeIds, [1]);
  assert.equal(tabs._tabs.has(42), false);
  assert.equal(tabs.get(99, VIDEO_B).status, "probing");

  pendingProbes.get(1).reject(new Error("Probe cancelled"));
  await commit42;

  // Simulate helper disconnect and reconnect.
  probeController.onHelperDisconnected("Helper stopped");
  pendingProbes.get(2).reject(new Error("Helper stopped"));
  await commit99;
  await tick();

  getTabCalls.length = 0;
  const reprobePromise = probeController.reprobeAll();
  await tick();
  await tick();

  // reprobeAll queries only surviving tab 99 and never queries dead tab 42.
  assert.deepEqual(getTabCalls, [99]);
  assert.equal(tabs._tabs.has(42), false);

  pendingProbes.get(3).resolve({ info: okInfo({ title: "New Tab" }) });
  await reprobePromise;
  assert.equal(tabs.get(99, VIDEO_B).status, "ready");
});

test("extension/background.js registers chrome.tabs.onReplaced and cleans up removedTabId while ignoring self-referential or nullish events", async () => {
  const prevChrome = globalThis.chrome;
  const prevBvd = globalThis.bvd;

  const makeEvent = () => {
    const listeners = [];
    return {
      listeners,
      addListener(fn) {
        listeners.push(fn);
      },
    };
  };

  const events = {
    onActivated: makeEvent(),
    onRemoved: makeEvent(),
    onReplaced: makeEvent(),
    onCommitted: makeEvent(),
    onHistoryStateUpdated: makeEvent(),
    onReferenceFragmentUpdated: makeEvent(),
    onBeforeSendHeaders: makeEvent(),
    onCompleted: makeEvent(),
    onErrorOccurred: makeEvent(),
    onHeadersReceived: makeEvent(),
    onConnect: makeEvent(),
  };

  const badgeCalls = [];
  const getTabCalls = [];
  const postedToHelper = [];
  const liveTabs = new Map([
    [42, { id: 42, url: VIDEO_A, title: "Old Tab", status: "complete", discarded: false, incognito: false }],
    [99, { id: 99, url: VIDEO_B, title: "New Tab", status: "complete", discarded: false, incognito: false }],
  ]);

  let activePort = null;
  let disconnectPort = null;
  const connectNative = () => {
    const messageListeners = [];
    const disconnectListeners = [];
    const port = {
      onMessage: { addListener: (fn) => messageListeners.push(fn) },
      onDisconnect: { addListener: (fn) => disconnectListeners.push(fn) },
      postMessage(msg) {
        postedToHelper.push(msg);
        if (msg.type === "hello") {
          queueMicrotask(() => {
            for (const fn of messageListeners) {
              fn({ id: msg.id, ok: true, ytDlp: "2026.10.21", ffmpeg: true, node: true });
            }
          });
        } else if (msg.type === "match") {
          queueMicrotask(() => {
            for (const fn of messageListeners) {
              fn({ id: msg.id, ok: true, extractor: "Youtube" });
            }
          });
        } else if (msg.type === "cancel_probe") {
          queueMicrotask(() => {
            for (const fn of messageListeners) {
              fn({ id: msg.id, ok: true });
            }
          });
        }
      },
      disconnect() {},
    };
    activePort = port;
    disconnectPort = () => {
      for (const fn of disconnectListeners) fn();
    };
    return port;
  };

  globalThis.chrome = {
    extension: { inIncognitoContext: false },
    storage: {
      local: {
        get: async () => ({}),
        set: async () => {},
      },
    },
    runtime: {
      connectNative,
      lastError: null,
      onConnect: events.onConnect,
    },
    webRequest: {
      onBeforeSendHeaders: events.onBeforeSendHeaders,
      onCompleted: events.onCompleted,
      onErrorOccurred: events.onErrorOccurred,
      onHeadersReceived: events.onHeadersReceived,
    },
    scripting: {
      executeScript: async () => [{ result: { title: "Demo", thumbnails: [] } }],
    },
    tabs: {
      query: async () => [],
      get: async (tabId) => {
        getTabCalls.push(tabId);
        const tab = liveTabs.get(tabId);
        if (!tab) throw new Error(`No tab with id: ${tabId}`);
        return tab;
      },
      onActivated: events.onActivated,
      onRemoved: events.onRemoved,
      onReplaced: events.onReplaced,
    },
    webNavigation: {
      onCommitted: events.onCommitted,
      onHistoryStateUpdated: events.onHistoryStateUpdated,
      onReferenceFragmentUpdated: events.onReferenceFragmentUpdated,
    },
    cookies: {
      getAllCookieStores: async () => [{ id: "store-0", tabIds: [...liveTabs.keys()] }],
      getAll: async () => [],
    },
    action: {
      setBadgeBackgroundColor: () => {},
      setBadgeText: (details) => {
        badgeCalls.push(details);
      },
    },
  };

  try {
    await import(`../background.js?test=${Date.now()}-${Math.random()}`);
    await tick();
    await tick();

    assert.equal(events.onRemoved.listeners.length, 1);
    assert.equal(events.onReplaced.listeners.length, 1);

    const { tabs, navigationController, matchScheduler, helper } = globalThis.bvd;
    assert.equal(helper.status.status, "ok");

    // Populate tab 42 and tab 99 through the real background.js listeners.
    events.onActivated.listeners[0]({ tabId: 42, windowId: 1 });
    events.onActivated.listeners[0]({ tabId: 99, windowId: 2 });
    events.onCommitted.listeners[0]({ tabId: 42, frameId: 0, url: VIDEO_A });
    events.onCommitted.listeners[0]({ tabId: 99, frameId: 0, url: VIDEO_B });
    await tick();
    await tick();
    await tick();

    const probe42 = postedToHelper.find((m) => m.type === "probe" && m.url === VIDEO_A);
    const probe99 = postedToHelper.find((m) => m.type === "probe" && m.url === VIDEO_B);
    assert.ok(probe42, "expected active probe for tab 42");
    assert.ok(probe99, "expected active probe for tab 99");
    assert.equal(tabs.items(42).length, 1);
    assert.equal(tabs.items(99).length, 1);
    assert.equal(navigationController.getLastUrl(42, 0), VIDEO_A);
    assert.equal(navigationController.getLastUrl(99, 0), VIDEO_B);

    const onReplaced = events.onReplaced.listeners[0];
    const priorityTransitions = [];
    const origPromote = matchScheduler.promoteTab.bind(matchScheduler);
    const origDemote = matchScheduler.demoteTab.bind(matchScheduler);
    matchScheduler.promoteTab = (tabId) => {
      priorityTransitions.push(["promote", tabId]);
      return origPromote(tabId);
    };
    matchScheduler.demoteTab = (tabId) => {
      priorityTransitions.push(["demote", tabId]);
      return origDemote(tabId);
    };

    // Guarded edge cases: nullish removedTabId and self-referential replacement must be no-ops.
    onReplaced(42, 42);
    onReplaced(99, null);
    onReplaced(99, undefined);
    await tick();

    assert.deepEqual(priorityTransitions, []);
    assert.equal(tabs.items(42).length, 1);
    assert.equal(tabs.items(99).length, 1);
    assert.equal(navigationController.getLastUrl(42, 0), VIDEO_A);
    assert.equal(postedToHelper.some((m) => m.type === "cancel_probe"), false);

    // Real tab replacement: tab 42 replaced by tab 99.
    liveTabs.delete(42);
    onReplaced(99, 42);
    await tick();

    assert.deepEqual(priorityTransitions, [
      ["demote", 42],
      ["promote", 99],
    ]);

    const cancelMsg = postedToHelper.find((m) => m.type === "cancel_probe");
    assert.ok(cancelMsg, "expected cancel_probe for replaced tab 42");
    assert.deepEqual(cancelMsg.requestIds, [probe42.id]);
    assert.equal(tabs._tabs.has(42), false);
    assert.deepEqual(tabs.items(42), []);
    assert.equal(navigationController.getLastUrl(42, 0), null);

    // Added tab 99 remains untouched.
    assert.equal(tabs.items(99).length, 1);
    assert.equal(navigationController.getLastUrl(99, 0), VIDEO_B);

    // Helper reconnect reprobeAll does not query removed tab 42.
    getTabCalls.length = 0;
    disconnectPort();
    await tick();
    await helper.start();
    await tick();
    await tick();

    assert.equal(getTabCalls.includes(42), false);
    assert.ok(getTabCalls.includes(99));
    assert.ok(activePort);
  } finally {
    if (globalThis.bvd?.helper) {
      globalThis.bvd.helper._cancelReconnect?.();
    }
    if (prevChrome === undefined) delete globalThis.chrome;
    else globalThis.chrome = prevChrome;
    if (prevBvd === undefined) delete globalThis.bvd;
    else globalThis.bvd = prevBvd;
  }
});