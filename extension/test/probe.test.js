import { test } from "node:test";
import assert from "node:assert/strict";
import { createActiveTabTracker } from "../lib/active-tabs.js";
import { MatchScheduler, createSiteMatcher } from "../lib/matches.js";
import { classifyRequest } from "../lib/media.js";
import { createNavigationController } from "../lib/navigation.js";
import { createProbeController } from "../lib/probe.js";
import { isLocalOrPrivateUrl, parseHttpUrl, pickReplayHeaders } from "../lib/request.js";
import { MAX_STREAMS_PER_TAB, TabStore } from "../lib/tabs.js";
import { deferred, tick } from "./helpers/async.js";

const SITE_A = "https://www.youtube.com/watch?v=aaa";
const SITE_B = "https://www.youtube.com/watch?v=bbb";
const PLAYLIST = "https://www.youtube.com/@channel/videos";
const OTHER_PAGE = "https://www.youtube.com/feed/subscriptions";
const STREAM_1 = "https://cdn.example.com/1/master.m3u8";
const STREAM_2 = "https://cdn.example.com/2/master.m3u8";

function okInfo(extra = {}) {
  return {
    isPlaylist: false, title: "Video", thumbnail: null, duration: 60, extractor: "Generic",
    live: false, drm: false, heights: [720], childUrls: [], useCookies: false, ...extra,
  };
}

function makeHarness({
  checkSiteImpl,
  probeImpl,
  tabUrl = SITE_A,
  tabTitle = "Page",
  getTab,
  addThumbnail,
  collectCookies,
  checkSite,
  helper: customHelper,
  activeTabs,
  maxConcurrentPerTab,
  maxConcurrentGlobal,
  maxStreams,
  deferredProbes = false,
  onProbe,
} = {}) {
  const tabs = new TabStore(maxStreams !== undefined ? { maxStreams } : undefined);
  const thumbnails = [];
  const cookieCalls = [];
  const probeCalls = [];
  const pendingProbes = new Map();
  const pendingMatches = new Map();
  const startedProbes = [];
  const cancelledIds = [];
  let nextId = 1;

  const helper = customHelper ?? {
    request(method, payload, { onId } = {}) {
      if (deferredProbes) {
        if (method === "cancel_probe") {
          cancelledIds.push(...payload.requestIds);
          return Promise.resolve({});
        }
        if (method === "match") {
          const d = deferred();
          pendingMatches.set(payload.url, d);
          return d.promise;
        }
        assert.equal(method, "probe");
        const id = nextId++;
        if (onId) onId(id);
        probeCalls.push(payload);
        startedProbes.push({ id, url: payload.url, kind: payload.kind, priority: payload.priority });
        if (onProbe) onProbe(payload);
        const d = deferred();
        pendingProbes.set(payload.url, d);
        return d.promise;
      }
      assert.equal(method, "probe");
      probeCalls.push(payload);
      if (onProbe) onProbe(payload);
      if (probeImpl) return Promise.resolve(probeImpl(payload));
      return Promise.resolve({ info: okInfo({ title: payload.title || "Video" }) });
    },
  };

  let controller;
  const controllerOpts = {
    tabs,
    getTab: getTab ?? (async () => ({ url: tabUrl, title: tabTitle })),
    addThumbnail: addThumbnail ?? (async (tabId, key) => {
      thumbnails.push([tabId, key]);
      tabs.setItemMeta(tabId, key, { thumbnail: "https://cdn.example.com/thumb.jpg" });
    }),
    collectCookies: collectCookies ?? (async (req) => {
      cookieCalls.push(req);
      return [];
    }),
    helper,
    checkSite: checkSite ?? (async (tabId, frameId, url) => {
      if (checkSiteImpl) return checkSiteImpl({ tabs, controller, tabId, frameId, url });
    }),
  };
  if (activeTabs !== undefined) controllerOpts.activeTabs = activeTabs;
  if (maxConcurrentPerTab !== undefined) controllerOpts.maxConcurrentPerTab = maxConcurrentPerTab;
  if (maxConcurrentGlobal !== undefined) controllerOpts.maxConcurrentGlobal = maxConcurrentGlobal;

  controller = createProbeController(controllerOpts);

  return {
    tabs,
    controller,
    helper,
    thumbnails,
    cookieCalls,
    probeCalls,
    pendingProbes,
    pendingMatches,
    startedProbes,
    cancelledIds,
  };
}

test("hidden streams on a site-matched tab trigger 0 thumbnail, cookie, and probe calls", async () => {
  const { tabs, controller, thumbnails, cookieCalls, probeCalls } = makeHarness();
  tabs.addSite(1, { url: SITE_A, pageUrl: SITE_A, referer: null, extractor: "Youtube" });

  for (let i = 0; i < 10; i++) {
    await controller.onStreamFound(1, { kind: "hls", url: `https://cdn.example.com/s${i}.m3u8`, size: null }, {});
  }

  assert.equal(thumbnails.length, 0);
  assert.equal(cookieCalls.length, 0);
  assert.equal(probeCalls.length, 0);
  // Streams are still stored and marked deferred so SPA/playlist fallbacks preserve them.
  assert.equal(tabs.items(1).length, 1);
  assert.ok(tabs.get(1, SITE_A));
  for (let i = 0; i < 10; i++) {
    const item = tabs.get(1, `https://cdn.example.com/s${i}.m3u8`);
    assert.ok(item);
    assert.equal(item.status, "probing");
    assert.equal(item.deferred, true);
  }
});

test("visible streams on a non-site tab run addThumbnail and probe immediately", async () => {
  const { tabs, controller, thumbnails, cookieCalls, probeCalls } = makeHarness({ tabUrl: OTHER_PAGE, tabTitle: "Live" });

  await controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});

  assert.deepEqual(thumbnails, [[1, STREAM_1]]);
  assert.deepEqual(cookieCalls, [{ targetUrl: STREAM_1, pageUrl: OTHER_PAGE, tabId: 1 }]);
  assert.deepEqual(probeCalls.map((p) => p.url), [STREAM_1]);
  assert.equal(probeCalls[0].pageUrl, OTHER_PAGE);
  assert.equal(tabs.get(1, STREAM_1).status, "ready");
  assert.equal(tabs.get(1, STREAM_1).deferred, false);
});

test("onStreamFound ignores local or private stream URLs", async () => {
  const { tabs, controller, thumbnails, cookieCalls, probeCalls } = makeHarness({ tabUrl: OTHER_PAGE });

  await controller.onStreamFound(1, { kind: "hls", url: "http://127.0.0.1:8080/live.m3u8", size: null }, {});

  assert.equal(tabs.items(1).length, 0);
  assert.equal(tabs.get(1, "http://127.0.0.1:8080/live.m3u8"), undefined);
  assert.equal(thumbnails.length, 0);
  assert.equal(cookieCalls.length, 0);
  assert.equal(probeCalls.length, 0);
});

test("onStreamFound skips duplicate URL check only when urlValidated is true", async () => {
  const { tabs, controller, probeCalls } = makeHarness({ tabUrl: OTHER_PAGE, tabTitle: "Live" });

  const OriginalURL = globalThis.URL;
  let parses = 0;
  globalThis.URL = new Proxy(OriginalURL, {
    construct(target, args, newTarget) {
      parses++;
      return Reflect.construct(target, args, newTarget);
    },
  });
  try {
    await controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {}, { urlValidated: true });
    assert.equal(parses, 0);
    assert.deepEqual(probeCalls.map((p) => p.url), [STREAM_1]);

    await controller.onStreamFound(
      1,
      { kind: "hls", url: "http://127.0.0.1:8080/live.m3u8", size: null },
      {},
      { urlValidated: false },
    );
    assert.equal(parses, 1);
    assert.equal(tabs.items(1).length, 1);
    assert.equal(tabs.get(1, "http://127.0.0.1:8080/live.m3u8"), undefined);

    await controller.onStreamFound(1, { kind: "hls", url: "http://localhost/live.m3u8", size: null }, {});
    assert.equal(parses, 2);
    assert.equal(tabs.items(1).length, 1);
    assert.equal(tabs.get(1, "http://localhost/live.m3u8"), undefined);
  } finally {
    globalThis.URL = OriginalURL;
  }
});

test("reprobeAll skips hidden streams on site-matched tabs and reprobes only visible non-ready items", async () => {
  const { tabs, controller, probeCalls } = makeHarness();
  tabs.addSite(1, { url: SITE_A, pageUrl: SITE_A, referer: null, extractor: "Youtube" });
  tabs.setProbe(1, SITE_A, { ok: false, error: "DRM protected", drm: true });
  await controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});
  await controller.onStreamFound(1, { kind: "hls", url: STREAM_2, size: null }, {});

  // Tab 2 has a visible non-ready stream and a ready stream.
  tabs.addStream(2, { kind: "hls", url: STREAM_1, size: null, headers: {}, pageUrl: OTHER_PAGE, title: "T1" });
  tabs.setProbe(2, STREAM_1, { ok: false, error: "timeout", drm: false });
  tabs.addStream(2, { kind: "hls", url: STREAM_2, size: null, headers: {}, pageUrl: OTHER_PAGE, title: "T2" });
  tabs.setProbe(2, STREAM_2, { ok: true, info: okInfo() });

  await controller.reprobeAll();

  assert.deepEqual(probeCalls.map((p) => p.url), [SITE_A, STREAM_1]);
  assert.equal(tabs.get(1, STREAM_1).deferred, true);
  assert.equal(tabs.get(1, STREAM_2).deferred, true);
});

test("resetSite followed by non-matching checkSite flushes and probes retained streams once", async () => {
  const { tabs, controller, thumbnails, probeCalls } = makeHarness({
    checkSiteImpl: async () => {
      // No extractor match on the new SPA route.
    },
    probeImpl: async (payload) => {
      if (payload.url === STREAM_2) throw new Error("403 Forbidden");
      return { info: okInfo({ title: payload.title }) };
    },
  });

  tabs.addSite(1, { url: SITE_A, pageUrl: SITE_A, referer: null, extractor: "Youtube" });
  await controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});
  await controller.onStreamFound(1, { kind: "hls", url: STREAM_2, size: null }, {});
  assert.equal(probeCalls.length, 0);

  await controller.onRouteTransition({ tabId: 1, frameId: 0, url: OTHER_PAGE });

  assert.deepEqual(thumbnails, [[1, STREAM_1], [1, STREAM_2]]);
  assert.deepEqual(probeCalls.map((p) => p.url), [STREAM_1, STREAM_2]);
  assert.equal(tabs.get(1, STREAM_1).status, "ready");
  assert.equal(tabs.get(1, STREAM_2).status, "failed");

  // Calling flush again does not duplicate probes.
  await controller.flushDeferredStreams(1);
  assert.equal(probeCalls.length, 2);
});

test("resetSite followed by matching checkSite (site-to-site SPA nav) triggers 0 stream probes", async () => {
  const { tabs, controller, thumbnails, probeCalls } = makeHarness({
    checkSiteImpl: async ({ tabs: store, controller: ctrl, tabId, url }) => {
      // Simulate async matchUrl latency before adding the new site item.
      await Promise.resolve();
      const item = store.addSite(tabId, { url, pageUrl: url, referer: null, extractor: "Youtube" });
      if (item) await ctrl.probe(tabId, item);
    },
  });

  tabs.addSite(1, { url: SITE_A, pageUrl: SITE_A, referer: null, extractor: "Youtube" });
  await controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});
  await controller.onStreamFound(1, { kind: "hls", url: STREAM_2, size: null }, {});

  await controller.onRouteTransition({ tabId: 1, frameId: 0, url: SITE_B });

  assert.equal(thumbnails.length, 0);
  assert.deepEqual(probeCalls.map((p) => p.url), [SITE_B]);
  assert.equal(tabs.get(1, STREAM_1).deferred, true);
  assert.equal(tabs.get(1, STREAM_2).deferred, true);
});

test("setProbe with isPlaylist: true removes site item and flushes newly visible deferred streams", async () => {
  const { tabs, controller, thumbnails, probeCalls } = makeHarness({
    probeImpl: async (payload) => {
      if (payload.url === PLAYLIST) return { info: okInfo({ isPlaylist: true }) };
      return { info: okInfo({ title: payload.title }) };
    },
  });

  const siteItem = tabs.addSite(1, { url: PLAYLIST, pageUrl: PLAYLIST, referer: null, extractor: "YoutubeTab" });
  await controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});
  assert.equal(probeCalls.length, 0);

  await controller.probe(1, siteItem);

  assert.equal(tabs.hasSite(1), false);
  assert.deepEqual(thumbnails, [[1, STREAM_1]]);
  assert.deepEqual(probeCalls.map((p) => p.url), [PLAYLIST, STREAM_1]);
  assert.equal(tabs.get(1, STREAM_1).status, "ready");
});

test("flushed deferred streams respect per-tab concurrency cap, support cancelTab, and honor priority reprobe", async () => {
  const {
    tabs,
    controller,
    pendingProbes: pending,
    startedProbes: started,
    cancelledIds,
  } = makeHarness({
    deferredProbes: true,
    addThumbnail: async () => {},
    maxConcurrentPerTab: 2,
  });

  tabs.addSite(1, { url: SITE_A, pageUrl: SITE_A, referer: null, extractor: "Youtube" });
  const urls = [
    "https://cdn.example.com/1.m3u8",
    "https://cdn.example.com/2.m3u8",
    "https://cdn.example.com/3.m3u8",
    "https://cdn.example.com/4.m3u8",
  ];
  for (const url of urls) {
    await controller.onStreamFound(1, { kind: "hls", url, size: null }, {});
  }
  assert.equal(started.length, 0);

  // Flush deferred streams after site removal: only 2 start concurrently.
  tabs.resetSite(1);
  const flushPromise = controller.flushDeferredStreams(1);
  await tick();
  assert.deepEqual(started.map((s) => s.url), [urls[0], urls[1]]);
  assert.equal(started[0].priority, false);

  // Manual priority reprobe of a queued item bypasses the cap with priority: true.
  const prioPromise = controller.probe(1, tabs.get(1, urls[2]), { priority: true });
  await tick();
  assert.deepEqual(started.map((s) => s.url), [urls[0], urls[1], urls[2]]);
  assert.equal(started[2].priority, true);

  // cancelTab cancels all 3 active request IDs and drops queued urls[3] without hanging.
  controller.cancelTab(1);
  assert.deepEqual(cancelledIds, [1, 2, 3]);
  pending.get(urls[0]).reject(new Error("Probe cancelled"));
  pending.get(urls[1]).reject(new Error("Probe cancelled"));
  pending.get(urls[2]).reject(new Error("Probe cancelled"));
  await Promise.all([flushPromise, prioPromise]);
  assert.equal(pending.has(urls[3]), false);
});

test("probeStream dispatches probe without waiting for delayed addThumbnail", async () => {
  const events = [];
  let releaseThumbnail;
  let probeDispatched;
  const probeDispatchedPromise = new Promise((resolve) => { probeDispatched = resolve; });

  const { tabs, controller } = makeHarness({
    tabUrl: OTHER_PAGE,
    tabTitle: "Live",
    addThumbnail: async (tabId, key) => {
      events.push("thumb:start");
      await new Promise((resolve) => { releaseThumbnail = resolve; });
      tabs.setItemMeta(tabId, key, { thumbnail: "https://cdn.example.com/thumb.jpg" });
      events.push("thumb:end");
    },
    probeImpl: async (payload) => {
      events.push("probe:dispatch");
      probeDispatched();
      return { info: okInfo({ title: payload.title }) };
    },
  });

  const foundPromise = controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});
  await probeDispatchedPromise;

  // Probe dispatched before addThumbnail finished.
  assert.deepEqual(events, ["thumb:start", "probe:dispatch"]);
  assert.equal(tabs.get(1, STREAM_1).thumbnail, null);

  releaseThumbnail();
  await foundPromise;

  assert.deepEqual(events, ["thumb:start", "probe:dispatch", "thumb:end"]);
  assert.equal(tabs.get(1, STREAM_1).status, "ready");
  assert.equal(tabs.get(1, STREAM_1).thumbnail, "https://cdn.example.com/thumb.jpg");
});

test("addThumbnail rejections and sync throws never block or abort probe", async () => {
  let callCount = 0;

  const { tabs, controller, probeCalls } = makeHarness({
    tabUrl: OTHER_PAGE,
    tabTitle: "Live",
    addThumbnail: () => {
      callCount++;
      if (callCount === 1) return Promise.reject(new Error("Cannot access contents of url"));
      throw new Error("Unexpected sync error");
    },
  });

  await controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});
  await controller.onStreamFound(1, { kind: "hls", url: STREAM_2, size: null }, {});

  assert.deepEqual(probeCalls.map((p) => p.url), [STREAM_1, STREAM_2]);
  assert.equal(tabs.get(1, STREAM_1).status, "ready");
  assert.equal(tabs.get(1, STREAM_1).thumbnail, null);
  assert.equal(tabs.get(1, STREAM_2).status, "ready");
  assert.equal(tabs.get(1, STREAM_2).thumbnail, null);
});

test("reprobeAll batches setProbing notifications once per affected tab before probes start", async () => {
  const events = [];
  const { tabs, controller, probeCalls } = makeHarness({
    probeImpl: async (payload) => {
      events.push(`probe:${payload.url}`);
      return { info: okInfo({ title: payload.title }) };
    },
  });

  // Tab 1: 5 failed streams -> should fire a single onChange before probes start.
  for (let i = 0; i < 5; i++) {
    const url = `https://cdn.example.com/t1-${i}.m3u8`;
    tabs.addStream(1, { kind: "hls", url, size: null, headers: {}, pageUrl: OTHER_PAGE, title: `T1-${i}` });
    tabs.setProbe(1, url, { ok: false, error: "Helper disconnected", drm: false });
  }
  // Tab 2: 2 failed streams + 1 already ready stream -> 1 onChange before probes start.
  for (let i = 0; i < 2; i++) {
    const url = `https://cdn.example.com/t2-${i}.m3u8`;
    tabs.addStream(2, { kind: "hls", url, size: null, headers: {}, pageUrl: OTHER_PAGE, title: `T2-${i}` });
    tabs.setProbe(2, url, { ok: false, error: "Helper disconnected", drm: false });
  }
  tabs.addStream(2, { kind: "hls", url: "https://cdn.example.com/t2-ready.m3u8", size: null, headers: {}, pageUrl: OTHER_PAGE, title: "Ready" });
  tabs.setProbe(2, "https://cdn.example.com/t2-ready.m3u8", { ok: true, info: okInfo() });

  // Tab 3: 1 stream already in clean probing state -> 0 pre-probe onChange events, still reprobed.
  tabs.addStream(3, { kind: "hls", url: "https://cdn.example.com/t3-probing.m3u8", size: null, headers: {}, pageUrl: OTHER_PAGE, title: "P" });

  tabs.onChange((tabId) => events.push(`change:${tabId}`));

  await controller.reprobeAll();

  const firstProbeIdx = events.findIndex((e) => e.startsWith("probe:"));
  assert.ok(firstProbeIdx > 0, "expected batched onChange events before first probe");
  assert.deepEqual(events.slice(0, firstProbeIdx), ["change:1", "change:2"]);
  assert.equal(probeCalls.length, 8);
});

test("hidden streams added via onStreamFound emit 0 onChange events on site-matched tab", async () => {
  const { tabs, controller } = makeHarness();
  tabs.addSite(1, { url: SITE_A, pageUrl: SITE_A, referer: null, extractor: "Youtube" });

  const changed = [];
  tabs.onChange((tabId) => changed.push(tabId));

  for (let i = 0; i < 10; i++) {
    await controller.onStreamFound(1, { kind: "hls", url: `https://cdn.example.com/hidden-${i}.m3u8`, size: null }, {});
  }

  assert.deepEqual(changed, []);
  // The hidden streams are still stored, just not announced.
  assert.equal(tabs.items(1).length, 1);
  for (let i = 0; i < 10; i++) assert.ok(tabs.get(1, `https://cdn.example.com/hidden-${i}.m3u8`));
});

test("rapid onRouteTransition calls do not prematurely flush deferred streams while newer navigation is matching", async () => {
  const pendingChecks = new Map();
  const { tabs, controller, thumbnails, probeCalls } = makeHarness({
    checkSiteImpl: async ({ tabs: store, controller: ctrl, tabId, url }) => {
      const d = deferred();
      pendingChecks.set(url, d);
      const matched = await d.promise;
      if (matched) {
        const item = store.addSite(tabId, { url, pageUrl: url, referer: null, extractor: "Youtube" });
        if (item) await ctrl.probe(tabId, item);
      }
    },
  });

  tabs.addSite(1, { url: SITE_A, pageUrl: SITE_A, referer: null, extractor: "Youtube" });
  await controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});
  assert.equal(probeCalls.length, 0);

  // First SPA navigation starts matching SITE_B, then is superseded by SITE_C before SITE_B finishes.
  const nav1 = controller.onRouteTransition({ tabId: 1, frameId: 0, url: SITE_B });
  const nav2 = controller.onRouteTransition({ tabId: 1, frameId: 0, url: "https://www.youtube.com/watch?v=ccc" });

  // Superseded nav1 resolves with no match (simulating matchScheduler.cancelTab) while nav2 is still in-flight.
  pendingChecks.get(SITE_B).resolve(false);
  await nav1;

  // Deferred stream must NOT be flushed prematurely while nav2 is still matching.
  assert.equal(thumbnails.length, 0);
  assert.equal(probeCalls.length, 0);
  assert.equal(tabs.get(1, STREAM_1).deferred, true);

  // Latest nav2 matches a site video -> stream remains deferred and only the latest site is probed.
  pendingChecks.get("https://www.youtube.com/watch?v=ccc").resolve(true);
  await nav2;

  assert.equal(thumbnails.length, 0);
  assert.deepEqual(probeCalls.map((p) => p.url), ["https://www.youtube.com/watch?v=ccc"]);
  assert.equal(tabs.get(1, STREAM_1).deferred, true);

  // Now navigate to a non-site page -> latest navigation finishes with no site match and flushes deferred stream once.
  const nav3 = controller.onRouteTransition({ tabId: 1, frameId: 0, url: OTHER_PAGE });
  pendingChecks.get(OTHER_PAGE).resolve(false);
  await nav3;

  assert.deepEqual(thumbnails, [[1, STREAM_1]]);
  assert.deepEqual(probeCalls.map((p) => p.url), ["https://www.youtube.com/watch?v=ccc", STREAM_1]);
  assert.equal(tabs.get(1, STREAM_1).status, "ready");
});

test("full-tab cancelTab prevents in-flight onRouteTransition from flushing deferred streams", async () => {
  const checkGate = deferred();
  const { tabs, controller, probeCalls } = makeHarness({
    checkSiteImpl: async () => {
      await checkGate.promise;
    },
  });

  tabs.addSite(1, { url: SITE_A, pageUrl: SITE_A, referer: null, extractor: "Youtube" });
  await controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});

  const nav = controller.onRouteTransition({ tabId: 1, frameId: 0, url: OTHER_PAGE });
  controller.cancelTab(1);
  checkGate.resolve();
  await nav;

  assert.equal(probeCalls.length, 0);
});

test("rapid main-frame SPA navigations leave 0 stale site items, cancel abandoned site probes, preserve stream probes, and ignore subframe updates", async () => {
  let currentTabUrl = SITE_A;
  let siteMatcher;

  const {
    tabs,
    controller: probeController,
    helper,
    pendingMatches,
    pendingProbes,
    startedProbes,
    cancelledIds,
  } = makeHarness({
    deferredProbes: true,
    getTab: async () => ({ url: currentTabUrl, title: "Watch" }),
    addThumbnail: async () => {},
    checkSite: (tabId, frameId, url) => siteMatcher.checkSite(tabId, frameId, url),
  });

  const matchScheduler = new MatchScheduler({
    runMatch: async (url) => (await helper.request("match", { url })).extractor,
  });

  siteMatcher = createSiteMatcher({
    scheduler: matchScheduler,
    tabs,
    getTab: async () => ({ url: currentTabUrl, title: "Watch" }),
    queryTabs: async () => [],
    probe: (tabId, item, options) => probeController.probe(tabId, item, options),
  });

  function dispatchRouteTransition(d) {
    if (d.frameId === 0) {
      currentTabUrl = d.url;
      matchScheduler.cancelTab(d.tabId);
    }
    return probeController.onRouteTransition(d);
  }

  // Start an active stream probe on tab 1 before site navigation.
  const streamFound = probeController.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});
  await tick();
  assert.deepEqual(
    startedProbes.map(({ id, url, kind }) => ({ id, url, kind })),
    [{ id: 1, url: STREAM_1, kind: "stream" }],
  );

  // Navigate to SITE_A -> matches and starts active site probe (id 2).
  const navA = dispatchRouteTransition({ tabId: 1, frameId: 0, url: SITE_A });
  pendingMatches.get(SITE_A).resolve({ extractor: "Youtube" });
  await navA;
  assert.deepEqual(
    startedProbes.map(({ id, url, kind }) => ({ id, url, kind })),
    [
      { id: 1, url: STREAM_1, kind: "stream" },
      { id: 2, url: SITE_A, kind: "site" },
    ],
  );

  // Subframe route transition must NOT cancel main-frame SITE_A probe or reset site items.
  const subNav = dispatchRouteTransition({ tabId: 1, frameId: 5, url: "https://player.example.com/embed/1" });
  assert.deepEqual(cancelledIds, []);
  assert.ok(tabs.get(1, SITE_A));
  pendingMatches.get("https://player.example.com/embed/1").resolve({ extractor: null });
  await subNav;

  // Rapidly navigate across 5 more main-frame URLs while SITE_A probe (id 2) is in-flight.
  const urls = [1, 2, 3, 4, 5].map((n) => `https://www.youtube.com/watch?v=v${n}`);
  const navPromises = urls.map((url) => dispatchRouteTransition({ tabId: 1, frameId: 0, url }));

  // Abandoned SITE_A probe (id 2) was cancelled, while active stream probe (id 1) was NOT cancelled.
  assert.deepEqual(cancelledIds, [2]);
  pendingProbes.get(SITE_A).reject(new Error("Probe cancelled"));

  // First rapid match (v1) finishes after being superseded -> only final match (v5) should run next.
  pendingMatches.get(urls[0]).resolve({ extractor: "Youtube" });
  await tick();
  assert.equal(pendingMatches.has(urls[1]), false);
  assert.equal(pendingMatches.has(urls[2]), false);
  assert.equal(pendingMatches.has(urls[3]), false);
  assert.equal(pendingMatches.has(urls[4]), true);

  pendingMatches.get(urls[4]).resolve({ extractor: "Youtube" });
  await Promise.all(navPromises);

  // Only the final site URL is in TabStore and probed (0 stale site items).
  const siteUrls = tabs.items(1).filter((i) => i.source === "site").map((i) => i.url);
  assert.deepEqual(siteUrls, [urls[4]]);
  assert.deepEqual(
    startedProbes.filter((p) => p.kind === "site").map((p) => p.url),
    [SITE_A, urls[4]],
  );

  // Active stream probe (id 1) and final site probe (id 3) both complete cleanly.
  pendingProbes.get(STREAM_1).resolve({ info: okInfo({ title: "Stream 1" }) });
  pendingProbes.get(urls[4]).resolve({ info: okInfo({ title: "Final Video" }) });
  await streamFound;
  await tick();

  assert.equal(tabs.get(1, STREAM_1).status, "ready");
  assert.equal(tabs.get(1, urls[4]).status, "ready");
  assert.equal(tabs.get(1, SITE_A), undefined);
});

test("reprobeAll dispatches active-tab items before background-tab items while preserving batched onChange", async () => {
  const events = [];
  const activeTabs = createActiveTabTracker();
  const {
    tabs,
    controller,
    startedProbes: started,
    pendingProbes: pending,
  } = makeHarness({
    deferredProbes: true,
    tabUrl: OTHER_PAGE,
    activeTabs,
    addThumbnail: async () => {},
    maxConcurrentPerTab: 2,
    maxConcurrentGlobal: 4,
    onProbe: (payload) => events.push(`probe:${payload.url}`),
  });

  // Tabs 1, 2, 3 are background; Tab 4 is active (added last in TabStore).
  for (const tabId of [1, 2, 3, 4]) {
    for (let i = 1; i <= 2; i++) {
      const url = `https://cdn.example.com/t${tabId}-${i}.m3u8`;
      tabs.addStream(tabId, { kind: "hls", url, size: null, headers: {}, pageUrl: OTHER_PAGE, title: `T${tabId}-${i}` });
      tabs.setProbe(tabId, url, { ok: false, error: "Helper disconnected", drm: false });
    }
  }

  activeTabs.onTabActivated({ tabId: 4, windowId: 1 });
  tabs.onChange((tabId) => events.push(`change:${tabId}`));

  const reprobePromise = controller.reprobeAll();
  await tick();

  // Batched onChange fired once per tab before any probe started.
  const firstProbeIdx = events.findIndex((e) => e.startsWith("probe:"));
  assert.ok(firstProbeIdx > 0);
  assert.deepEqual(events.slice(0, firstProbeIdx), ["change:1", "change:2", "change:3", "change:4"]);

  // Active tab 4's items claimed the first 2 global slots; background tab 1 filled slots 3-4.
  assert.deepEqual(started.map((s) => s.url), [
    "https://cdn.example.com/t4-1.m3u8",
    "https://cdn.example.com/t4-2.m3u8",
    "https://cdn.example.com/t1-1.m3u8",
    "https://cdn.example.com/t1-2.m3u8",
  ]);

  // Drain all remaining probes.
  while (started.length < 8 || pending.size > 0) {
    const batch = [...pending.entries()];
    pending.clear();
    for (const [, d] of batch) d.resolve({ info: okInfo() });
    await tick();
  }
  await reprobePromise;
  assert.equal(started.length, 8);
});

test("createProbeController coordinates with activeTabs on sync, activation, removal, clear, and manual priority bypass", async () => {
  const activeTabs = createActiveTabTracker({
    queryTabs: async () => [{ id: 1, windowId: 10, active: true }],
  });
  const {
    tabs,
    controller,
    startedProbes: started,
    cancelledIds,
  } = makeHarness({
    deferredProbes: true,
    tabUrl: OTHER_PAGE,
    activeTabs,
    addThumbnail: async () => {},
    maxConcurrentPerTab: 2,
    maxConcurrentGlobal: 4,
  });

  await activeTabs.syncActiveTabs();
  assert.equal(activeTabs.isActiveTab(1), true);
  assert.equal(activeTabs.isActiveTab(3), false);

  // Fill all 4 global slots with tabs 1 and 2, queue tabs 3 and 4.
  for (const tabId of [1, 2, 3, 4]) {
    for (let i = 1; i <= 2; i++) {
      const url = `https://cdn.example.com/s-${tabId}-${i}.m3u8`;
      const item = tabs.addStream(tabId, { kind: "hls", url, size: null, headers: {}, pageUrl: OTHER_PAGE, title: "V" });
      controller.probe(tabId, item);
    }
  }
  await tick();
  assert.equal(started.length, 4);

  // Manual priority reprobe on queued tab 4 bypasses the global cap and sends priority: true.
  const prioItem = tabs.get(4, "https://cdn.example.com/s-4-1.m3u8");
  controller.probe(4, prioItem, { priority: true });
  await tick();
  assert.equal(started.length, 5);
  assert.equal(started[4].url, "https://cdn.example.com/s-4-1.m3u8");
  assert.equal(started[4].priority, true);

  // Focus switches to tab 3 in window 10: tab 3 is promoted, tab 1 is demoted.
  activeTabs.onTabActivated({ tabId: 3, windowId: 10 });
  assert.equal(activeTabs.isActiveTab(3), true);
  assert.equal(activeTabs.isActiveTab(1), false);

  // Removing tab 1 cancels its 2 active probes and drains tab 3 ahead of tab 4's remaining item.
  activeTabs.onTabRemoved(1);
  controller.cancelTab(1);
  await tick();
  assert.deepEqual(cancelledIds, [1, 2]);
  assert.equal(started[5].url, "https://cdn.example.com/s-3-1.m3u8");
  assert.equal(started[5].priority, false);

  // clear() drops remaining queued probes on disconnect and preserves active tab 3.
  controller.clear();
  assert.equal(activeTabs.isActiveTab(3), true);
});

test("onStreamFound invokes getTab once for duplicate live refreshes and zero additional times past MAX_STREAMS_PER_TAB", async () => {
  let getTabCalls = 0;

  const { tabs, controller, probeCalls } = makeHarness({
    getTab: async () => {
      getTabCalls++;
      return { url: OTHER_PAGE, title: "Live" };
    },
    addThumbnail: async () => {},
  });

  // Repeated refreshes of the same live stream URL call getTab only once.
  for (let i = 0; i < 10; i++) {
    await controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});
  }
  assert.equal(getTabCalls, 1);
  assert.equal(probeCalls.length, 1);
  assert.equal(tabs.items(1).length, 1);

  // Fill remaining capacity up to MAX_STREAMS_PER_TAB, then send extra distinct streams.
  for (let i = 1; i < MAX_STREAMS_PER_TAB + 15; i++) {
    await controller.onStreamFound(1, { kind: "hls", url: `https://cdn.example.com/s-${i}.m3u8`, size: null }, {});
  }
  assert.equal(getTabCalls, MAX_STREAMS_PER_TAB);
  assert.equal(probeCalls.length, MAX_STREAMS_PER_TAB);
  assert.equal(tabs.items(1).length, MAX_STREAMS_PER_TAB);

  // Private/local URLs still exit before getTab when urlValidated is false (default).
  await controller.onStreamFound(2, { kind: "hls", url: "http://127.0.0.1:8080/live.m3u8", size: null }, {});
  assert.equal(getTabCalls, MAX_STREAMS_PER_TAB);
  assert.equal(tabs.items(2).length, 0);
});

test("concurrent first-seen onStreamFound calls for the same URL store and probe only once", async () => {
  const pendingGetTabs = [];

  const { tabs, controller, probeCalls } = makeHarness({
    getTab: () => {
      const d = deferred();
      pendingGetTabs.push(d);
      return d.promise;
    },
    addThumbnail: async () => {},
  });

  const p1 = controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {}, { urlValidated: true });
  const p2 = controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {}, { urlValidated: true });

  assert.equal(pendingGetTabs.length, 2);
  pendingGetTabs[0].resolve({ url: OTHER_PAGE, title: "Live" });
  pendingGetTabs[1].resolve({ url: OTHER_PAGE, title: "Live" });
  await Promise.all([p1, p2]);

  assert.equal(tabs.items(1).length, 1);
  assert.deepEqual(probeCalls.map((p) => p.url), [STREAM_1]);
});

test("background onHeadersReceived gating skips pickReplayHeaders and getTab on duplicate and post-cap streams", async () => {
  let getTabCalls = 0;
  let pickHeadersCalls = 0;

  const { tabs, controller: probeController, probeCalls } = makeHarness({
    getTab: async () => {
      getTabCalls++;
      return { url: OTHER_PAGE, title: "Live" };
    },
    addThumbnail: async () => {},
  });

  const requestHeaders = new Map();
  const sentHeaders = [
    { name: "Referer", value: OTHER_PAGE },
    { name: "User-Agent", value: "TestAgent/1.0" },
  ];
  const responseHeaders = [{ name: "Content-Type", value: "application/vnd.apple.mpegurl" }];

  // Mirrors extension/background.js:L81-L91.
  function onHeadersReceived(d) {
    if (d.tabId < 0 || d.method !== "GET" || (d.statusCode !== 200 && d.statusCode !== 206)) return Promise.resolve();
    const parsedUrl = parseHttpUrl(d.url);
    if (!parsedUrl || isLocalOrPrivateUrl(parsedUrl)) return Promise.resolve();
    const sent = requestHeaders.get(d.requestId);
    const media = classifyRequest({
      url: d.url, parsedUrl, method: d.method, statusCode: d.statusCode, requestHeaders: sent, responseHeaders: d.responseHeaders,
    });
    if (!media || !tabs.canAddStream(d.tabId, media.url)) return Promise.resolve();
    pickHeadersCalls++;
    return probeController.onStreamFound(d.tabId, media, pickReplayHeaders(sent), { urlValidated: true });
  }

  // 50 live playlist refreshes for the same URL on tab 1 -> 1 pickReplayHeaders, 1 getTab, 1 probe.
  for (let i = 0; i < 50; i++) {
    const requestId = `dup-${i}`;
    requestHeaders.set(requestId, sentHeaders);
    await onHeadersReceived({
      tabId: 1, requestId, method: "GET", statusCode: 200, url: STREAM_1, responseHeaders,
    });
    requestHeaders.delete(requestId);
  }
  assert.equal(pickHeadersCalls, 1);
  assert.equal(getTabCalls, 1);
  assert.equal(probeCalls.length, 1);

  // 40 distinct streams on tab 2 -> capped at MAX_STREAMS_PER_TAB (20).
  pickHeadersCalls = 0;
  getTabCalls = 0;
  probeCalls.length = 0;
  for (let i = 0; i < 40; i++) {
    const requestId = `distinct-${i}`;
    requestHeaders.set(requestId, sentHeaders);
    await onHeadersReceived({
      tabId: 2, requestId, method: "GET", statusCode: 200, url: `https://cdn.example.com/live-${i}.m3u8`, responseHeaders,
    });
    requestHeaders.delete(requestId);
  }
  assert.equal(pickHeadersCalls, MAX_STREAMS_PER_TAB);
  assert.equal(getTabCalls, MAX_STREAMS_PER_TAB);
  assert.equal(probeCalls.length, MAX_STREAMS_PER_TAB);
  assert.equal(tabs.items(2).length, MAX_STREAMS_PER_TAB);
});

test("createProbeController passes resolved cookieStoreId and incognito on every probe request", async () => {
  const tabs = new TabStore();
  const probePayloads = [];
  const contexts = new Map([
    [1, { cookieStoreId: "0", incognito: false }],
    [2, { cookieStoreId: "1", incognito: true }],
  ]);

  const controller = createProbeController({
    tabs,
    getTab: async (tabId) => ({ url: OTHER_PAGE, title: `Tab ${tabId}`, incognito: tabId === 2 }),
    getTabContext: async (tabId) => contexts.get(tabId),
    addThumbnail: async () => {},
    collectCookies: async () => [],
    helper: {
      async request(method, payload) {
        assert.equal(method, "probe");
        probePayloads.push(payload);
        return { info: okInfo({ title: payload.title || "Video" }) };
      },
    },
    checkSite: async () => {},
  });

  const normalItem = tabs.addSite(1, { url: SITE_A, pageUrl: SITE_A, referer: null, extractor: "Youtube" });
  const privateItem = tabs.addSite(2, { url: SITE_A, pageUrl: SITE_A, referer: null, extractor: "Youtube" });

  await Promise.all([
    controller.probe(1, normalItem),
    controller.probe(2, privateItem),
  ]);

  assert.equal(probePayloads.length, 2);
  const normalPayload = probePayloads.find((p) => p.cookieStoreId === "0");
  const privatePayload = probePayloads.find((p) => p.cookieStoreId === "1");
  assert.ok(normalPayload);
  assert.equal(normalPayload.incognito, false);
  assert.ok(privatePayload);
  assert.equal(privatePayload.incognito, true);
});

test("onRouteTransition keeps prior streams and their probes, and guards rapid transitions with navGenerations", async () => {
  const tabs = new TabStore();
  const pendingChecks = new Map();
  const pendingProbes = new Map();
  const cancelledIds = [];
  const startedProbes = [];
  let nextId = 1;

  const helper = {
    request(method, payload, { onId } = {}) {
      if (method === "cancel_probe") {
        cancelledIds.push(...payload.requestIds);
        return Promise.resolve({});
      }
      assert.equal(method, "probe");
      const id = nextId++;
      if (onId) onId(id);
      startedProbes.push({ id, url: payload.url, kind: payload.kind });
      const d = deferred();
      pendingProbes.set(payload.url, d);
      return d.promise;
    },
  };

  let controller;
  controller = createProbeController({
    tabs,
    getTab: async () => ({ url: OTHER_PAGE, title: "Page" }),
    addThumbnail: async () => {},
    collectCookies: async () => [],
    helper,
    checkSite: async (tabId, frameId, url) => {
      const d = deferred();
      pendingChecks.set(url, d);
      const matched = await d.promise;
      if (matched) {
        const item = tabs.addSite(tabId, { url, pageUrl: url, referer: null, extractor: "Youtube", frameId });
        if (item) await controller.probe(tabId, item);
      }
    },
  });

  // Start an active stream probe on the prior route.
  const priorStream = controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});
  await tick();
  assert.deepEqual(startedProbes, [{ id: 1, url: STREAM_1, kind: "stream" }]);

  // Rapid route transition 1 -> 2.
  const nav1 = controller.onRouteTransition({ tabId: 1, frameId: 0, url: SITE_B });
  // Only site probes are cancelled; the stream fetched before the route change stays.
  assert.deepEqual(cancelledIds, []);
  assert.ok(tabs.get(1, STREAM_1));
  pendingProbes.get(STREAM_1).resolve({ info: okInfo({ title: "Prior" }) });
  await priorStream;

  const nav2 = controller.onRouteTransition({ tabId: 1, frameId: 0, url: OTHER_PAGE });

  // A new-route stream arrives and is deferred behind a temporary site item while nav1/nav2 are in-flight.
  const newStream = tabs.addStream(1, { kind: "hls", url: STREAM_2, size: null, headers: {}, pageUrl: OTHER_PAGE, title: "New" });
  tabs.setDeferred(1, newStream.key, true);

  // Superseded nav1 resolves with no match: monotonic navGenerations must prevent premature flush.
  pendingChecks.get(SITE_B).resolve(false);
  await nav1;
  assert.equal(tabs.get(1, STREAM_2).deferred, true);
  assert.equal(startedProbes.length, 1);

  // Latest nav2 resolves with no match: flushes deferred new-route stream once.
  pendingChecks.get(OTHER_PAGE).resolve(false);
  await tick();
  assert.equal(startedProbes.length, 2);
  assert.equal(startedProbes[1].url, STREAM_2);
  pendingProbes.get(STREAM_2).resolve({ info: okInfo({ title: "New" }) });
  await nav2;
  assert.equal(tabs.get(1, STREAM_2).status, "ready");
});

test("onRouteTransition on a subframe clears only that subframe's site items and preserves main-frame and sibling items", async () => {
  const checked = [];
  const { tabs, controller } = makeHarness({
    checkSiteImpl: async ({ tabs: store, tabId, frameId, url }) => {
      checked.push({ tabId, frameId, url });
      store.addSite(tabId, { url, pageUrl: SITE_A, referer: SITE_A, extractor: "Vimeo", frameId });
    },
  });

  const embedA = "https://player.vimeo.com/video/1";
  const embedB = "https://player.vimeo.com/video/2";
  const embedSibling = "https://player.vimeo.com/video/3";

  tabs.addSite(1, { url: SITE_A, pageUrl: SITE_A, referer: null, extractor: "Youtube", frameId: 0 });
  tabs.addSite(1, { url: embedA, pageUrl: SITE_A, referer: SITE_A, extractor: "Vimeo", frameId: 5 });
  tabs.addSite(1, { url: embedSibling, pageUrl: SITE_A, referer: SITE_A, extractor: "Vimeo", frameId: 9 });

  await controller.onRouteTransition({ tabId: 1, frameId: 5, url: embedB });

  assert.deepEqual(checked, [{ tabId: 1, frameId: 5, url: embedB }]);
  assert.equal(tabs.get(1, embedA), undefined);
  assert.ok(tabs.get(1, embedB));
  assert.equal(tabs.get(1, embedB).frameId, 5);
  assert.ok(tabs.get(1, SITE_A));
  assert.ok(tabs.get(1, embedSibling));
});

test("non-DRM site probe failure flushes and probes deferred streams once", async () => {
  const { tabs, controller, thumbnails, probeCalls } = makeHarness({
    probeImpl: async (payload) => {
      if (payload.url === SITE_A) throw new Error("Extractor failed");
      return { info: okInfo({ title: payload.title }) };
    },
  });

  const siteItem = tabs.addSite(1, { url: SITE_A, pageUrl: SITE_A, referer: null, extractor: "Youtube" });
  await controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});
  await controller.onStreamFound(1, { kind: "hls", url: STREAM_2, size: null }, {});
  assert.equal(probeCalls.length, 0);
  assert.equal(tabs.get(1, STREAM_1).deferred, true);
  assert.equal(tabs.get(1, STREAM_2).deferred, true);

  await controller.probe(1, siteItem);

  assert.equal(tabs.hasSite(1), false);
  assert.deepEqual(tabs.items(1).map((i) => i.url), [STREAM_1, STREAM_2]);
  assert.deepEqual(thumbnails, [[1, STREAM_1], [1, STREAM_2]]);
  assert.deepEqual(probeCalls.map((p) => p.url), [SITE_A, STREAM_1, STREAM_2]);
  assert.equal(tabs.get(1, STREAM_1).status, "ready");
  assert.equal(tabs.get(1, STREAM_1).deferred, false);
  assert.equal(tabs.get(1, STREAM_2).status, "ready");
  assert.equal(tabs.get(1, STREAM_2).deferred, false);

  // Calling flushDeferredStreams again does not trigger duplicate probes.
  await controller.flushDeferredStreams(1);
  assert.equal(probeCalls.length, 3);
});

test("late-arriving stream after non-DRM site failure emits onChange and probes immediately without deferring", async () => {
  const { tabs, controller, thumbnails, probeCalls } = makeHarness({
    probeImpl: async (payload) => {
      if (payload.url === SITE_A) throw new Error("Extractor failed");
      return { info: okInfo({ title: payload.title }) };
    },
  });

  const siteItem = tabs.addSite(1, { url: SITE_A, pageUrl: SITE_A, referer: null, extractor: "Youtube" });
  await controller.probe(1, siteItem);

  // Zero streams: failed site item stays visible for Retry.
  assert.deepEqual(tabs.items(1).map((i) => [i.url, i.status]), [[SITE_A, "failed"]]);
  assert.equal(probeCalls.length, 1);

  const changed = [];
  tabs.onChange((tabId) => changed.push(tabId));

  await controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});

  assert.ok(changed.includes(1));
  assert.deepEqual(thumbnails, [[1, STREAM_1]]);
  assert.deepEqual(probeCalls.map((p) => p.url), [SITE_A, STREAM_1]);
  assert.deepEqual(tabs.items(1).map((i) => [i.url, i.status, i.deferred]), [
    [STREAM_1, "ready", false],
  ]);
});

test("DRM site probe failure keeps streams hidden and deferred with zero stream probes", async () => {
  const { tabs, controller, thumbnails, probeCalls } = makeHarness({
    probeImpl: async (payload) => {
      if (payload.url === SITE_A) {
        const err = new Error("DRM protected");
        err.reply = { drm: true };
        throw err;
      }
      return { info: okInfo({ title: payload.title }) };
    },
  });

  const siteItem = tabs.addSite(1, { url: SITE_A, pageUrl: SITE_A, referer: null, extractor: "Youtube" });
  await controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});
  await controller.probe(1, siteItem);

  assert.equal(tabs.hasSite(1), true);
  assert.deepEqual(tabs.items(1).map((i) => [i.url, i.status, i.drm]), [[SITE_A, "failed", true]]);
  assert.equal(thumbnails.length, 0);
  assert.deepEqual(probeCalls.map((p) => p.url), [SITE_A]);
  assert.equal(tabs.get(1, STREAM_1).deferred, true);

  // Late-arriving stream is also deferred without probing or emitting onChange.
  const changed = [];
  tabs.onChange((tabId) => changed.push(tabId));
  await controller.onStreamFound(1, { kind: "hls", url: STREAM_2, size: null }, {});

  assert.deepEqual(changed, []);
  assert.equal(thumbnails.length, 0);
  assert.deepEqual(probeCalls.map((p) => p.url), [SITE_A]);
  assert.equal(tabs.get(1, STREAM_2).deferred, true);
});

test("multi-site tab keeps streams hidden while any site is probing or ready and falls back only after all sites fail non-DRM", async () => {
  const pending = new Map();
  const { tabs, controller, thumbnails, probeCalls } = makeHarness({
    probeImpl: (payload) => {
      if (payload.kind === "site") {
        const d = deferred();
        pending.set(`${payload.url}:${probeCalls.length}`, d);
        return d.promise;
      }
      return Promise.resolve({ info: okInfo({ title: payload.title }) });
    },
  });

  // Tab 1: both site items eventually fail non-DRM -> falls back only after the second fails.
  const t1SiteA = tabs.addSite(1, { url: SITE_A, pageUrl: SITE_A, referer: null, extractor: "Youtube" });
  const t1SiteB = tabs.addSite(1, { url: SITE_B, pageUrl: SITE_B, referer: null, extractor: "Youtube" });
  await controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});

  const p1A = controller.probe(1, t1SiteA);
  const p1B = controller.probe(1, t1SiteB);
  await tick();

  // First site fails non-DRM while second site is still probing.
  pending.get(`${SITE_A}:1`).reject(new Error("Extractor failed"));
  await p1A;
  assert.equal(tabs.hasSite(1), true);
  assert.deepEqual(tabs.items(1).map((i) => i.url), [SITE_A, SITE_B]);
  assert.equal(tabs.get(1, STREAM_1).deferred, true);
  assert.equal(thumbnails.length, 0);

  // Second site fails non-DRM -> deferred stream flushes and probes once.
  pending.get(`${SITE_B}:2`).reject(new Error("Extractor failed"));
  await p1B;
  assert.equal(tabs.hasSite(1), false);
  assert.deepEqual(tabs.items(1).map((i) => i.url), [STREAM_1]);
  assert.equal(tabs.get(1, STREAM_1).status, "ready");
  assert.equal(tabs.get(1, STREAM_1).deferred, false);
  assert.deepEqual(thumbnails, [[1, STREAM_1]]);

  // Tab 2: first site fails non-DRM while second site succeeds -> stream stays hidden and deferred.
  const t2SiteA = tabs.addSite(2, { url: SITE_A, pageUrl: SITE_A, referer: null, extractor: "Youtube" });
  const t2SiteB = tabs.addSite(2, { url: SITE_B, pageUrl: SITE_B, referer: null, extractor: "Youtube" });
  await controller.onStreamFound(2, { kind: "hls", url: STREAM_2, size: null }, {});

  const p2A = controller.probe(2, t2SiteA);
  const p2B = controller.probe(2, t2SiteB);
  await tick();

  pending.get(`${SITE_B}:5`).resolve({ info: okInfo({ title: "Ready Site" }) });
  await p2B;
  pending.get(`${SITE_A}:4`).reject(new Error("Extractor failed"));
  await p2A;

  assert.equal(tabs.hasSite(2), true);
  assert.deepEqual(tabs.items(2).map((i) => i.url), [SITE_A, SITE_B]);
  assert.equal(tabs.get(2, STREAM_2).deferred, true);
  assert.deepEqual(
    probeCalls.filter((p) => p.kind === "stream").map((p) => p.url),
    [STREAM_1],
  );
});

test("reprobeAll retries a failed site that a stream hides, so it comes back after the helper does", async () => {
  let helperUp = false;
  const { tabs, controller, probeCalls } = makeHarness({
    probeImpl: async (payload) => {
      if (payload.url === SITE_A && !helperUp) throw new Error("Helper stopped: not connected");
      return { info: okInfo({ title: payload.title }) };
    },
  });

  const siteItem = tabs.addSite(1, { url: SITE_A, pageUrl: SITE_A, referer: null, extractor: "Vimeo" });
  await controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});
  await controller.probe(1, siteItem);
  // The failed site falls back to the stream, which is probed and shown.
  assert.equal(tabs.get(1, SITE_A).status, "failed");
  assert.deepEqual(tabs.items(1).map((i) => i.url), [STREAM_1]);

  helperUp = true;
  const before = probeCalls.length;
  await controller.reprobeAll();
  assert.deepEqual(probeCalls.slice(before).map((p) => p.url), [SITE_A]);
  assert.equal(tabs.get(1, SITE_A).status, "ready");
  assert.deepEqual(tabs.items(1).map((i) => i.url), [SITE_A]);
});

test("onHelperDisconnected clears active and queued probes, fails probing items in one batch per tab, and reprobes on reconnect", async () => {
  const tabs = new TabStore();
  const pending = new Map();
  const started = [];
  let nextId = 1;

  const helper = {
    request(method, payload, { onId } = {}) {
      assert.equal(method, "probe");
      if (onId) onId(nextId++);
      started.push(payload.url);
      const d = deferred();
      pending.set(payload.url, d);
      return d.promise;
    },
  };

  const controller = createProbeController({
    tabs,
    getTab: async () => ({ url: OTHER_PAGE, title: "Page" }),
    addThumbnail: async () => {},
    collectCookies: async () => [],
    helper,
    checkSite: async () => {},
    maxConcurrentPerTab: 1,
    maxConcurrentGlobal: 2,
  });

  // Tab 1: 1 active stream probe + 1 queued stream probe + 1 ready stream.
  const t1a = tabs.addStream(1, { kind: "hls", url: "https://cdn.example.com/t1-a.m3u8", size: null, headers: {}, pageUrl: OTHER_PAGE, title: "A" });
  const t1b = tabs.addStream(1, { kind: "hls", url: "https://cdn.example.com/t1-b.m3u8", size: null, headers: {}, pageUrl: OTHER_PAGE, title: "B" });
  tabs.addStream(1, { kind: "hls", url: "https://cdn.example.com/t1-ready.m3u8", size: null, headers: {}, pageUrl: OTHER_PAGE, title: "R" });
  tabs.setProbe(1, "https://cdn.example.com/t1-ready.m3u8", { ok: true, info: okInfo() });

  // Tab 2: 1 active site probe + 1 hidden deferred stream.
  const t2Site = tabs.addSite(2, { url: SITE_A, pageUrl: SITE_A, referer: null, extractor: "Youtube" });
  await controller.onStreamFound(2, { kind: "hls", url: STREAM_1, size: null }, {});

  const p1 = controller.probe(1, t1a);
  const p2 = controller.probe(1, t1b);
  const p3 = controller.probe(2, t2Site);
  await tick();
  assert.deepEqual(started, ["https://cdn.example.com/t1-a.m3u8", SITE_A]);

  const changes = [];
  tabs.onChange((tabId) => changes.push(tabId));

  // Helper disconnects: clears scheduler and transitions probing items in one batch per affected tab.
  const HELPER_STOPPED = "The helper stopped, so this download stopped.";
  controller.onHelperDisconnected(HELPER_STOPPED);

  // Reject in-flight helper requests as HelperClient._onDisconnect does.
  pending.get("https://cdn.example.com/t1-a.m3u8").reject(new Error("Helper stopped: Native host has exited."));
  pending.get(SITE_A).reject(new Error("Helper stopped: Native host has exited."));
  await Promise.all([p1, p2, p3]);
  await tick();

  // Exactly one batched onChange per affected tab, and no item remains in "probing".
  assert.deepEqual(changes, [1, 2]);
  assert.equal(tabs.get(1, "https://cdn.example.com/t1-a.m3u8").status, "failed");
  assert.equal(tabs.get(1, "https://cdn.example.com/t1-a.m3u8").error, HELPER_STOPPED);
  assert.equal(tabs.get(1, "https://cdn.example.com/t1-b.m3u8").status, "failed");
  assert.equal(tabs.get(1, "https://cdn.example.com/t1-b.m3u8").error, HELPER_STOPPED);
  assert.equal(tabs.get(1, "https://cdn.example.com/t1-ready.m3u8").status, "ready");
  assert.equal(tabs.get(2, SITE_A).status, "failed");
  assert.equal(tabs.get(2, SITE_A).error, HELPER_STOPPED);
  // Newly exposed fallback stream fails with the rest instead of staying stuck in probing.
  assert.equal(tabs.get(2, STREAM_1).status, "failed");
  assert.equal(tabs.get(2, STREAM_1).error, HELPER_STOPPED);
  assert.equal(tabs.get(2, STREAM_1).deferred, false);

  // When helper returns to ok, reprobeAll() re-probes all failed visible items.
  pending.clear();
  started.length = 0;
  const reprobe = controller.reprobeAll();
  await tick();
  assert.deepEqual(started, ["https://cdn.example.com/t1-a.m3u8", SITE_A]);

  pending.get("https://cdn.example.com/t1-a.m3u8").resolve({ info: okInfo({ title: "A" }) });
  pending.get(SITE_A).resolve({ info: okInfo({ title: "Site A" }) });
  await tick();
  assert.deepEqual(started, ["https://cdn.example.com/t1-a.m3u8", SITE_A, "https://cdn.example.com/t1-b.m3u8"]);
  pending.get("https://cdn.example.com/t1-b.m3u8").resolve({ info: okInfo({ title: "B" }) });
  await reprobe;

  assert.equal(tabs.get(1, "https://cdn.example.com/t1-a.m3u8").status, "ready");
  assert.equal(tabs.get(1, "https://cdn.example.com/t1-b.m3u8").status, "ready");
  assert.equal(tabs.get(2, SITE_A).status, "ready");
});

test("reprobeAll queries each unique tab once and skips missing, discarded, and unloaded tabs before setProbing", async () => {
  const tabs = new TabStore();
  const getTabCalls = [];
  const probeCalls = [];
  const changedTabs = [];

  const tabStates = new Map([
    [1, { id: 1, url: OTHER_PAGE, title: "Loaded", discarded: false, status: "complete" }],
    [2, { id: 2, url: OTHER_PAGE, title: "Discarded", discarded: true, status: "complete" }],
    [3, { id: 3, url: OTHER_PAGE, title: "Unloaded", discarded: false, status: "unloaded" }],
    // Tab 4 missing -> getTab returns null
    // Tab 5 throws -> getTab rejects
  ]);

  const controller = createProbeController({
    tabs,
    getTab: async (tabId) => {
      getTabCalls.push(tabId);
      if (tabId === 5) throw new Error("No tab with id: 5");
      return tabStates.get(tabId) ?? null;
    },
    addThumbnail: async () => {},
    collectCookies: async () => [],
    helper: {
      async request(method, payload) {
        assert.equal(method, "probe");
        probeCalls.push(payload.url);
        return { info: okInfo({ title: payload.title }) };
      },
    },
    checkSite: async () => {},
  });

  // Tab 1 (loaded) has 2 failed streams -> getTab(1) called only once.
  for (const url of [STREAM_1, STREAM_2]) {
    tabs.addStream(1, { kind: "hls", url, size: null, headers: {}, pageUrl: OTHER_PAGE, title: "Loaded" });
    tabs.setProbe(1, url, { ok: false, error: "Helper disconnected", drm: false });
  }
  // Tabs 2, 3, 4, 5 each have a failed stream -> must be skipped without setProbing or probe.
  for (const tabId of [2, 3, 4, 5]) {
    const url = `https://cdn.example.com/tab-${tabId}.m3u8`;
    tabs.addStream(tabId, { kind: "hls", url, size: null, headers: {}, pageUrl: OTHER_PAGE, title: `T${tabId}` });
    tabs.setProbe(tabId, url, { ok: false, error: "Helper disconnected", drm: false });
  }

  tabs.onChange((tabId) => changedTabs.push(tabId));

  await controller.reprobeAll();

  assert.deepEqual(getTabCalls.sort((a, b) => a - b), [1, 2, 3, 4, 5]);
  assert.deepEqual(probeCalls, [STREAM_1, STREAM_2]);
  // Skipped tabs never transitioned to probing or emitted onChange.
  assert.equal(changedTabs.includes(2), false);
  assert.equal(changedTabs.includes(3), false);
  assert.equal(changedTabs.includes(4), false);
  assert.equal(changedTabs.includes(5), false);
  for (const tabId of [2, 3, 4, 5]) {
    assert.equal(tabs.get(tabId, `https://cdn.example.com/tab-${tabId}.m3u8`).status, "failed");
  }
  assert.equal(tabs.get(1, STREAM_1).status, "ready");
  assert.equal(tabs.get(1, STREAM_2).status, "ready");
});

test("a flood of LL-HLS reloads and numbered fMP4 chunks doesn't fill the tab, and the master playlist is listed", async () => {
  const { tabs, controller, probeCalls } = makeHarness({
    probeImpl: async (payload) => ({ info: okInfo({ title: payload.title }) }),
  });
  const seen = (url, ct, len) =>
    classifyRequest({
      url,
      method: "GET",
      statusCode: 200,
      requestHeaders: [],
      responseHeaders: [{ name: "Content-Type", value: ct }, ...(len ? [{ name: "Content-Length", value: String(len) }] : [])],
    });
  for (let n = 0; n < 12; n++) {
    for (const media of [
      seen(`https://live.example/720p.m3u8?_HLS_msn=${n}&_HLS_part=0`, "application/vnd.apple.mpegurl"),
      seen(`https://live.example/720p/${n}.m4v`, "video/mp4", 2_000_000),
    ]) {
      if (media && tabs.canAddStream(1, media.url, media.kind)) await controller.onStreamFound(1, media, {});
    }
  }
  const master = seen("https://live.example/master.m3u8", "application/vnd.apple.mpegurl");
  assert.equal(tabs.canAddStream(1, master.url, master.kind), true);
  await controller.onStreamFound(1, master, {});

  assert.deepEqual(tabs.items(1).map((i) => i.url), ["https://live.example/master.m3u8"]);
  // Only the first two chunks were probed before the series was recognised.
  assert.equal(probeCalls.length, 3);
});

test("subframe onRouteTransition cancels only that subframe's site probes and guards rapid transitions with per-frame generations", async () => {
  const pendingChecks = new Map();
  const embedA = "https://player.vimeo.com/video/111";
  const embedB = "https://player.vimeo.com/video/222";
  const embedC = "https://player.vimeo.com/video/333";
  const embedSibling = "https://player.vimeo.com/video/999";

  const { tabs, controller, thumbnails, pendingProbes, startedProbes, cancelledIds } = makeHarness({
    deferredProbes: true,
    maxConcurrentPerTab: 2,
    checkSiteImpl: async ({ tabs: store, controller: ctrl, tabId, frameId, url }) => {
      const d = deferred();
      pendingChecks.set(url, d);
      const matched = await d.promise;
      if (matched) {
        const item = store.addSite(tabId, { url, pageUrl: OTHER_PAGE, referer: OTHER_PAGE, extractor: "Vimeo", frameId });
        if (item) ctrl.probe(tabId, item);
      }
    },
  });

  const siblingItem = tabs.addSite(1, { url: embedSibling, pageUrl: OTHER_PAGE, referer: OTHER_PAGE, extractor: "Vimeo", frameId: 8 });
  const frame5Item = tabs.addSite(1, { url: embedA, pageUrl: OTHER_PAGE, referer: OTHER_PAGE, extractor: "Vimeo", frameId: 5 });
  const pSibling = controller.probe(1, siblingItem);
  const pFrame5 = controller.probe(1, frame5Item);
  await tick();
  assert.deepEqual(startedProbes.map((p) => [p.id, p.url]), [
    [1, embedSibling],
    [2, embedA],
  ]);

  // Add a deferred stream hidden behind the active site items.
  await controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});
  assert.equal(tabs.get(1, STREAM_1).deferred, true);

  // Rapid transitions on subframe 5 cancel only subframe 5's probe (id 2), leaving sibling probe (id 1) running.
  const nav1 = controller.onRouteTransition({ tabId: 1, frameId: 5, url: embedB });
  const nav2 = controller.onRouteTransition({ tabId: 1, frameId: 5, url: embedC });
  assert.deepEqual(cancelledIds, [2]);
  pendingProbes.get(embedA).reject(new Error("Probe cancelled"));
  await pFrame5;

  // Remove sibling so no site remains, then resolve superseded nav1 with no match:
  // per-frame generation must block nav1 from flushing deferred streams while nav2 is still in flight.
  tabs.resetFrame(1, 8);
  pendingChecks.get(embedB).resolve(false);
  await nav1;
  assert.equal(tabs.get(1, STREAM_1).deferred, true);
  assert.equal(thumbnails.length, 0);
  assert.equal(startedProbes.length, 2);

  // Latest nav2 resolves with no match -> deferred stream now flushes and probes.
  pendingChecks.get(embedC).resolve(false);
  await tick();
  assert.equal(tabs.get(1, STREAM_1).deferred, false);
  assert.equal(thumbnails.length, 1);
  assert.equal(startedProbes.at(-1).url, STREAM_1);

  pendingProbes.get(embedSibling).resolve({ info: okInfo({ title: "Sibling" }) });
  pendingProbes.get(STREAM_1).resolve({ info: okInfo({ title: "Stream 1" }) });
  await Promise.all([pSibling, nav2]);
});

test("subframe transitions do not flush deferred streams while a main-frame onRouteTransition is in flight", async () => {
  const pendingChecks = new Map();
  const { tabs, controller, thumbnails, probeCalls } = makeHarness({
    checkSiteImpl: async ({ url }) => {
      if (url === "about:blank") return;
      const d = deferred();
      pendingChecks.set(url, d);
      await d.promise;
    },
  });

  tabs.addSite(1, { url: SITE_A, pageUrl: SITE_A, referer: null, extractor: "Youtube", frameId: 0 });
  await controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});
  assert.equal(tabs.get(1, STREAM_1).deferred, true);
  assert.equal(thumbnails.length, 0);
  assert.equal(probeCalls.length, 0);

  // Start a main-frame SPA route transition (drops SITE_A, awaits checkSite).
  const mainNav = controller.onRouteTransition({ tabId: 1, frameId: 0, url: OTHER_PAGE });
  assert.equal(tabs.hasSite(1), false);

  // While main-frame checkSite is pending, a subframe commits about:blank and another completes a fast check.
  await controller.onRouteTransition({ tabId: 1, frameId: 5, url: "about:blank" });
  const fastSub = controller.onRouteTransition({ tabId: 1, frameId: 6, url: "https://ads.example/frame" });
  pendingChecks.get("https://ads.example/frame").resolve();
  await fastSub;

  // Deferred stream must remain deferred with 0 premature thumbnail/probe calls.
  assert.equal(tabs.get(1, STREAM_1).deferred, true);
  assert.equal(thumbnails.length, 0);
  assert.equal(probeCalls.length, 0);

  // Once the main-frame route check finishes with no match, deferred stream flushes and probes normally.
  pendingChecks.get(OTHER_PAGE).resolve();
  await mainNav;
  assert.equal(tabs.get(1, STREAM_1).deferred, false);
  assert.deepEqual(thumbnails, [[1, STREAM_1]]);
  assert.deepEqual(probeCalls.map((p) => p.url), [STREAM_1]);
  assert.equal(tabs.get(1, STREAM_1).status, "ready");
});

test("full-tab cancelTab and clear reset pending main-frame route state", async () => {
  const mainGate1 = deferred();
  const mainGate2 = deferred();
  let call = 0;
  const { tabs, controller, probeCalls } = makeHarness({
    checkSiteImpl: async () => {
      call++;
      if (call === 1) await mainGate1.promise;
      if (call === 2) await mainGate2.promise;
    },
  });

  // Case 1: cancelTab(tabId) without source filter unblocks subsequent flushDeferredStreams.
  tabs.addSite(1, { url: SITE_A, pageUrl: SITE_A, referer: null, extractor: "Youtube", frameId: 0 });
  await controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});
  const nav1 = controller.onRouteTransition({ tabId: 1, frameId: 0, url: OTHER_PAGE });
  await controller.flushDeferredStreams(1);
  assert.equal(probeCalls.length, 0);

  controller.cancelTab(1);
  await controller.flushDeferredStreams(1);
  assert.deepEqual(probeCalls.map((p) => p.url), [STREAM_1]);
  mainGate1.resolve();
  await nav1;

  // Case 2: clear() unblocks subsequent flushDeferredStreams.
  tabs.addSite(2, { url: SITE_A, pageUrl: SITE_A, referer: null, extractor: "Youtube", frameId: 0 });
  await controller.onStreamFound(2, { kind: "hls", url: STREAM_2, size: null }, {});
  const nav2 = controller.onRouteTransition({ tabId: 2, frameId: 0, url: OTHER_PAGE });
  await controller.flushDeferredStreams(2);
  assert.equal(probeCalls.length, 1);

  controller.clear();
  await controller.flushDeferredStreams(2);
  assert.deepEqual(probeCalls.map((p) => p.url), [STREAM_1, STREAM_2]);
  mainGate2.resolve();
  await nav2;
});

test("chunk-series confirmation cancels active chunk probes and immediately probes an incoming HLS manifest", async () => {
  const {
    tabs,
    controller,
    pendingProbes,
    startedProbes,
    cancelledIds,
  } = makeHarness({
    deferredProbes: true,
    tabUrl: OTHER_PAGE,
    addThumbnail: async () => {},
    maxConcurrentPerTab: 2,
    maxConcurrentGlobal: 4,
  });

  const chunk1 = "https://cdn.example.com/seg/720p/0001.m4v";
  const chunk2 = "https://cdn.example.com/seg/720p/0002.m4v";
  const chunk3 = "https://cdn.example.com/seg/720p/0003.m4v";

  // First two chunks fill both per-tab probe slots.
  const p1 = controller.onStreamFound(1, { kind: "file", url: chunk1, size: 2_000_000 }, {});
  const p2 = controller.onStreamFound(1, { kind: "file", url: chunk2, size: 2_000_000 }, {});
  await tick();
  assert.deepEqual(startedProbes.map((s) => ({ id: s.id, url: s.url })), [
    { id: 1, url: chunk1 },
    { id: 2, url: chunk2 },
  ]);

  // Third chunk confirms the series: both orphaned chunk probes are cancelled immediately.
  await controller.onStreamFound(1, { kind: "file", url: chunk3, size: 2_000_000 }, {});
  assert.deepEqual(cancelledIds, [1, 2]);
  assert.deepEqual(tabs.items(1), []);

  // Incoming HLS manifest probes immediately without waiting for the cancelled chunks to settle.
  const pMaster = controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});
  await tick();
  assert.deepEqual(startedProbes.map((s) => s.url), [chunk1, chunk2, STREAM_1]);

  // Late replies from cancelled chunks are ignored; HLS manifest completes cleanly.
  pendingProbes.get(chunk1).resolve({ info: okInfo({ title: "stale chunk 1" }) });
  pendingProbes.get(chunk2).reject(new Error("Probe cancelled"));
  pendingProbes.get(STREAM_1).resolve({ info: okInfo({ title: "Master" }) });
  await Promise.all([p1, p2, pMaster]);

  assert.deepEqual(tabs.items(1).map((i) => [i.url, i.status]), [[STREAM_1, "ready"]]);
});

test("per-tab cap eviction cancels the evicted stream probe and frees a slot before probing the admitted HLS manifest", async () => {
  const {
    tabs,
    controller,
    pendingProbes,
    startedProbes,
    cancelledIds,
  } = makeHarness({
    deferredProbes: true,
    tabUrl: OTHER_PAGE,
    addThumbnail: async () => {},
    maxConcurrentPerTab: 2,
    maxConcurrentGlobal: 4,
    maxStreams: 2,
  });

  const f1 = "https://cdn.example.com/alpha.mp4";
  const f2 = "https://cdn.example.com/bravo.mp4";

  // Fill both per-tab stream cap and per-tab probe concurrency slots.
  const p1 = controller.onStreamFound(1, { kind: "file", url: f1, size: 2_000_000 }, {});
  const p2 = controller.onStreamFound(1, { kind: "file", url: f2, size: 2_000_000 }, {});
  await tick();
  assert.deepEqual(startedProbes.map((s) => ({ id: s.id, url: s.url })), [
    { id: 1, url: f1 },
    { id: 2, url: f2 },
  ]);

  // Admitting an HLS manifest evicts f1, cancels probe id 1, and immediately starts probing STREAM_1.
  const pMaster = controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});
  await tick();
  assert.deepEqual(cancelledIds, [1]);
  assert.equal(tabs.get(1, f1), undefined);
  assert.deepEqual(startedProbes.map((s) => s.url), [f1, f2, STREAM_1]);

  pendingProbes.get(f1).reject(new Error("Probe cancelled"));
  pendingProbes.get(f2).resolve({ info: okInfo({ title: "Bravo" }) });
  pendingProbes.get(STREAM_1).resolve({ info: okInfo({ title: "Master" }) });
  await Promise.all([p1, p2, pMaster]);

  assert.deepEqual(tabs.items(1).map((i) => [i.url, i.status]), [
    [f2, "ready"],
    [STREAM_1, "ready"],
  ]);
});

test("removing deferred streams on a site-matched tab via chunk-series confirmation or cap eviction is a safe no-op", async () => {
  const {
    tabs,
    controller,
    startedProbes,
    cancelledIds,
  } = makeHarness({
    deferredProbes: true,
    tabUrl: SITE_A,
    addThumbnail: async () => {},
    maxConcurrentPerTab: 2,
    maxStreams: 2,
  });

  tabs.addSite(1, { url: SITE_A, pageUrl: SITE_A, referer: null, extractor: "Youtube" });

  // Deferred chunk series confirmation on a site-matched tab.
  await controller.onStreamFound(1, { kind: "file", url: "https://cdn.example.com/seg/1.m4v", size: 2_000_000 }, {});
  await controller.onStreamFound(1, { kind: "file", url: "https://cdn.example.com/seg/2.m4v", size: 2_000_000 }, {});
  await controller.onStreamFound(1, { kind: "file", url: "https://cdn.example.com/seg/3.m4v", size: 2_000_000 }, {});

  // Deferred cap eviction on a site-matched tab.
  await controller.onStreamFound(1, { kind: "file", url: "https://cdn.example.com/alpha.mp4", size: 2_000_000 }, {});
  await controller.onStreamFound(1, { kind: "file", url: "https://cdn.example.com/bravo.mp4", size: 2_000_000 }, {});
  await controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});

  assert.deepEqual(startedProbes, []);
  assert.deepEqual(cancelledIds, []);
  assert.equal(tabs.get(1, "https://cdn.example.com/alpha.mp4"), undefined);
  assert.equal(tabs.get(1, STREAM_1).deferred, true);
});


test("the probe slot freed by evicting a stream goes to the manifest that evicted it, not to a queued file", async () => {
  const { controller, startedProbes, cancelledIds } = makeHarness({
    deferredProbes: true,
    tabUrl: OTHER_PAGE,
    addThumbnail: async () => {},
    maxConcurrentPerTab: 2,
    maxConcurrentGlobal: 4,
    maxStreams: 4,
  });

  // Four plain files fill the tab: two probing, two queued.
  for (const name of ["alpha", "bravo", "charlie", "delta"]) {
    controller.onStreamFound(1, { kind: "file", url: `https://cdn.example.com/${name}.mp4`, size: 2_000_000 }, {});
  }
  await tick();
  assert.deepEqual(startedProbes.map((s) => s.url), [
    "https://cdn.example.com/alpha.mp4",
    "https://cdn.example.com/bravo.mp4",
  ]);

  // The manifest evicts a probing file; its slot must not be taken by the queued charlie first.
  controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});
  await tick();
  assert.equal(cancelledIds.length, 1);
  assert.equal(startedProbes.at(-1).url, STREAM_1);
  assert.equal(startedProbes.length, 3);
});

test("onStreamFound discards stale streams after onCommitted or cancelTab (not clear) during pending getTab and ignores unloaded tabs", async () => {
  const pendingGetTabs = [];
  const { tabs, controller, thumbnails, probeCalls } = makeHarness({
    getTab: () => {
      const d = deferred();
      pendingGetTabs.push(d);
      return d.promise;
    },
  });
  const nav = createNavigationController({
    tabs,
    probeController: controller,
  });

  const changed = [];
  tabs.onChange((tabId) => changed.push(tabId));

  // Case 1: main-frame onCommitted resets the tab while getTab is in flight.
  const staleNav = controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});
  assert.equal(pendingGetTabs.length, 1);
  nav.onCommitted({ tabId: 1, frameId: 0, url: OTHER_PAGE });
  pendingGetTabs[0].resolve({ url: OTHER_PAGE, title: "New Page" });
  await staleNav;

  assert.equal(tabs.get(1, STREAM_1), undefined);
  assert.deepEqual(changed, []);
  assert.equal(thumbnails.length, 0);
  assert.equal(probeCalls.length, 0);

  // Case 2: a second full-tab cancelTab during pending getTab still discards (monotonic counter).
  const staleCancel = controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});
  assert.equal(pendingGetTabs.length, 2);
  controller.cancelTab(1);
  pendingGetTabs[1].resolve({ url: OTHER_PAGE, title: "New Page 2" });
  await staleCancel;

  assert.equal(tabs.get(1, STREAM_1), undefined);
  assert.deepEqual(changed, []);
  assert.equal(probeCalls.length, 0);

  // Case 3: clear() (a helper restart) during pending getTab keeps the stream: the tab didn't
  // change, and the browser won't request the stream again.
  const keptClear = controller.onStreamFound(3, { kind: "hls", url: STREAM_1, size: null }, {});
  assert.equal(pendingGetTabs.length, 3);
  controller.clear();
  pendingGetTabs[2].resolve({ url: OTHER_PAGE, title: "After Clear" });
  await keptClear;

  assert.equal(tabs.get(3, STREAM_1).status, "ready");
  assert.equal(probeCalls.length, 1);
  probeCalls.length = 0;
  changed.length = 0;

  // Case 4: unloaded or discarded tabs are ignored.
  const discardedStream = controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});
  const unloadedStream = controller.onStreamFound(2, { kind: "hls", url: STREAM_2, size: null }, {});
  pendingGetTabs[3].resolve({ url: OTHER_PAGE, title: "Discarded", discarded: true });
  pendingGetTabs[4].resolve({ url: OTHER_PAGE, title: "Unloaded", status: "unloaded" });
  await Promise.all([discardedStream, unloadedStream]);

  assert.equal(tabs.get(1, STREAM_1), undefined);
  assert.equal(tabs.get(2, STREAM_2), undefined);
  assert.deepEqual(changed, []);
  assert.equal(probeCalls.length, 0);

  // Case 5: scoped cancelTab (site-only or subframe) does not discard a valid stream.
  const validStream = controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});
  controller.cancelTab(1, { source: "site" });
  controller.cancelTab(1, { frameId: 5 });
  pendingGetTabs[5].resolve({ url: OTHER_PAGE, title: "Valid Page" });
  await validStream;

  assert.equal(tabs.get(1, STREAM_1).status, "ready");
  assert.equal(tabs.get(1, STREAM_1).pageUrl, OTHER_PAGE);
  assert.equal(tabs.get(1, STREAM_1).title, "Valid Page");
  assert.deepEqual(probeCalls.map((p) => p.url), [STREAM_1]);
});

test("streams arriving during pending main-frame onRouteTransition to a matching site emit 0 UI flashes and 0 stream probes", async () => {
  const checkGate = deferred();
  const {
    tabs,
    controller,
    thumbnails,
    startedProbes,
    pendingProbes,
  } = makeHarness({
    deferredProbes: true,
    maxConcurrentPerTab: 2,
    checkSiteImpl: async ({ tabs: store, controller: ctrl, tabId, url }) => {
      await checkGate.promise;
      const item = store.addSite(tabId, { url, pageUrl: url, referer: null, extractor: "Youtube" });
      if (item) await ctrl.probe(tabId, item);
    },
  });

  tabs.addSite(1, { url: SITE_A, pageUrl: SITE_A, referer: null, extractor: "Youtube" });

  // Start main-frame SPA route transition to SITE_B (clears SITE_A synchronously, awaits checkSite).
  const navPromise = controller.onRouteTransition({ tabId: 1, frameId: 0, url: SITE_B });
  assert.equal(tabs.hasSite(1), false);

  const changed = [];
  tabs.onChange((tabId) => changed.push(tabId));

  // Two streams arrive while checkSite is still pending: neither should flash in UI or launch probes.
  await controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});
  await controller.onStreamFound(1, { kind: "hls", url: STREAM_2, size: null }, {});
  await tick();

  assert.deepEqual(changed, []);
  assert.equal(thumbnails.length, 0);
  assert.equal(startedProbes.length, 0);
  assert.equal(tabs.get(1, STREAM_1).deferred, true);
  assert.equal(tabs.get(1, STREAM_2).deferred, true);

  // Destination matches SITE_B: site probe starts immediately with full concurrency slots and streams stay deferred.
  checkGate.resolve();
  await tick();
  assert.deepEqual(startedProbes.map((p) => ({ url: p.url, kind: p.kind })), [
    { url: SITE_B, kind: "site" },
  ]);
  assert.deepEqual(changed, [1]);

  pendingProbes.get(SITE_B).resolve({ info: okInfo({ title: "Site B" }) });
  await navPromise;

  assert.equal(thumbnails.length, 0);
  assert.equal(startedProbes.length, 1);
  assert.equal(tabs.get(1, STREAM_1).deferred, true);
  assert.equal(tabs.get(1, STREAM_2).deferred, true);
  assert.deepEqual(tabs.items(1).map((i) => i.url), [SITE_B]);
});

test("streams arriving during pending main-frame onRouteTransition to a non-matching route suppress UI flashes until flushed", async () => {
  const checkGate = deferred();
  const { tabs, controller, thumbnails, probeCalls } = makeHarness({
    tabUrl: OTHER_PAGE,
    tabTitle: "Live",
    checkSiteImpl: async () => {
      await checkGate.promise;
    },
  });

  tabs.addSite(1, { url: SITE_A, pageUrl: SITE_A, referer: null, extractor: "Youtube" });

  const navPromise = controller.onRouteTransition({ tabId: 1, frameId: 0, url: OTHER_PAGE });
  assert.equal(tabs.hasSite(1), false);

  const events = [];
  tabs.onChange((tabId) => events.push(`change:${tabId}`));

  await controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});
  await controller.onStreamFound(1, { kind: "hls", url: STREAM_2, size: null }, {});

  // Zero onChange flashes, thumbnails, or probes while main-frame checkSite is pending.
  assert.deepEqual(events, []);
  assert.equal(thumbnails.length, 0);
  assert.equal(probeCalls.length, 0);
  assert.equal(tabs.get(1, STREAM_1).deferred, true);
  assert.equal(tabs.get(1, STREAM_2).deferred, true);

  // Non-matching route finishes: takeDeferredVisibleStreams emits onChange and flushes both streams once.
  checkGate.resolve();
  await navPromise;

  assert.ok(events.includes("change:1"), "expected onChange when deferred streams flush");
  assert.deepEqual(thumbnails, [[1, STREAM_1], [1, STREAM_2]]);
  assert.deepEqual(probeCalls.map((p) => p.url), [STREAM_1, STREAM_2]);
  assert.equal(tabs.get(1, STREAM_1).deferred, false);
  assert.equal(tabs.get(1, STREAM_2).deferred, false);
  assert.equal(tabs.get(1, STREAM_1).status, "ready");
  assert.equal(tabs.get(1, STREAM_2).status, "ready");
});

test("reprobeAll defers streams while a main-frame onRouteTransition is pending", async () => {
  const checkGate = deferred();
  const { tabs, controller, probeCalls } = makeHarness({
    tabUrl: OTHER_PAGE,
    checkSiteImpl: async () => {
      await checkGate.promise;
    },
  });

  tabs.addStream(1, { kind: "hls", url: STREAM_1, size: null, headers: {}, pageUrl: OTHER_PAGE, title: "S1" });
  tabs.setProbe(1, STREAM_1, { ok: false, error: "Helper disconnected", drm: false });

  const navPromise = controller.onRouteTransition({ tabId: 1, frameId: 0, url: OTHER_PAGE });

  await controller.reprobeAll();
  assert.equal(probeCalls.length, 0);
  assert.equal(tabs.get(1, STREAM_1).deferred, true);

  checkGate.resolve();
  await navPromise;

  assert.deepEqual(probeCalls.map((p) => p.url), [STREAM_1]);
  assert.equal(tabs.get(1, STREAM_1).deferred, false);
  assert.equal(tabs.get(1, STREAM_1).status, "ready");
});

test("a stream found while the helper restarts is still added and probed (the browser won't request it again)", async () => {
  let releaseTab;
  const tabLookup = new Promise((resolve) => { releaseTab = resolve; });
  const { tabs, controller } = makeHarness({ tabUrl: OTHER_PAGE, getTab: () => tabLookup });
  const url = "https://cdn.example.com/restart.m3u8";

  const found = controller.onStreamFound(1, { kind: "hls", url, size: null }, {});
  controller.onHelperDisconnected("The helper stopped.");
  releaseTab({ url: OTHER_PAGE, title: "Page" });
  await found;

  assert.ok(tabs.get(1, url), "stream kept");
  assert.equal(tabs.get(1, url).status, "ready");
});

test("a stream held for a pending route fails with the rest when the helper stops, instead of staying probing", async () => {
  let releaseCheck;
  const { tabs, controller } = makeHarness({
    tabUrl: OTHER_PAGE,
    checkSite: () => new Promise((resolve) => { releaseCheck = resolve; }),
  });
  const url = "https://cdn.example.com/route.m3u8";

  const route = controller.onRouteTransition({ tabId: 1, frameId: 0, url: OTHER_PAGE });
  await controller.onStreamFound(1, { kind: "hls", url, size: null }, {});
  assert.equal(tabs.get(1, url).deferred, true);

  controller.onHelperDisconnected("The helper stopped.");
  assert.equal(tabs.get(1, url).status, "failed");
  assert.equal(tabs.get(1, url).deferred, false);

  releaseCheck();
  await route;
});

test("onHelperDisconnected fails probing site and newly exposed fallback streams in a single batched onChange", async () => {
  const { tabs, controller } = makeHarness({ tabUrl: SITE_A });
  const reason = "The helper stopped.";

  // Tab 1: probing site with two deferred fallback streams.
  tabs.addSite(1, { url: SITE_A, pageUrl: SITE_A, referer: null, extractor: "Youtube" });
  await controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});
  await controller.onStreamFound(1, { kind: "hls", url: STREAM_2, size: null }, {});
  assert.equal(tabs.get(1, STREAM_1).deferred, true);
  assert.equal(tabs.get(1, STREAM_2).deferred, true);

  // Tab 2: ready site with a deferred stream -> must remain untouched and hidden.
  tabs.addSite(2, { url: SITE_A, pageUrl: SITE_A, referer: null, extractor: "Youtube" });
  tabs.setProbe(2, SITE_A, { ok: true, info: okInfo({ title: "Ready Site" }) });
  await controller.onStreamFound(2, { kind: "hls", url: STREAM_1, size: null }, {});

  // Tab 3: DRM-failed site with a deferred stream -> must remain untouched and hidden.
  tabs.addSite(3, { url: SITE_B, pageUrl: SITE_B, referer: null, extractor: "Youtube" });
  tabs.setProbe(3, SITE_B, { ok: false, error: "DRM protected", drm: true });
  await controller.onStreamFound(3, { kind: "hls", url: STREAM_2, size: null }, {});

  const snapshots = [];
  tabs.onChange((tabId) => {
    snapshots.push({
      tabId,
      items: tabs.items(tabId).map((i) => ({
        url: i.url,
        status: i.status,
        error: i.error,
        deferred: i.deferred,
      })),
    });
  });

  controller.onHelperDisconnected(reason);

  // Only tab 1 emitted onChange, exactly once, with fallback streams already failed.
  assert.deepEqual(snapshots, [
    {
      tabId: 1,
      items: [
        { url: STREAM_1, status: "failed", error: reason, deferred: false },
        { url: STREAM_2, status: "failed", error: reason, deferred: false },
      ],
    },
  ]);
  assert.equal(tabs.get(1, SITE_A).status, "failed");
  assert.equal(tabs.get(1, SITE_A).error, reason);

  // Ready and DRM-failed sites keep their deferred streams hidden.
  assert.equal(tabs.hasSite(2), true);
  assert.equal(tabs.get(2, STREAM_1).deferred, true);
  assert.equal(tabs.get(2, STREAM_1).status, "probing");
  assert.deepEqual(tabs.items(2).map((i) => i.url), [SITE_A]);

  assert.equal(tabs.hasSite(3), true);
  assert.equal(tabs.get(3, STREAM_2).deferred, true);
  assert.equal(tabs.get(3, STREAM_2).status, "probing");
  assert.deepEqual(tabs.items(3).map((i) => i.url), [SITE_B]);
});

test("reprobeAll reconnect fallback from a non-DRM failed site sets previously failed stream to probing before probe completes", async () => {
  const {
    tabs,
    controller,
    pendingProbes,
    startedProbes,
  } = makeHarness({
    deferredProbes: true,
    tabUrl: SITE_A,
    addThumbnail: async () => {},
  });

  // Simulate state after a helper disconnect: failed non-DRM site + failed fallback stream.
  tabs.addSite(1, { url: SITE_A, pageUrl: SITE_A, referer: null, extractor: "Youtube" });
  tabs.setProbe(1, SITE_A, { ok: false, error: "The helper stopped.", drm: false });
  tabs.addStream(1, { kind: "hls", url: STREAM_1, size: null, headers: {}, pageUrl: SITE_A, title: "Stream 1" });
  tabs.setProbe(1, STREAM_1, { ok: false, error: "The helper stopped.", drm: false });

  const reprobePromise = controller.reprobeAll();
  await tick();

  // Site is being retried and stream is deferred behind it.
  assert.deepEqual(startedProbes.map((p) => p.url), [SITE_A]);
  assert.equal(tabs.get(1, SITE_A).status, "probing");
  assert.equal(tabs.get(1, STREAM_1).deferred, true);

  // Retried site fails again without DRM -> fallback stream must immediately show "probing" with error: null.
  pendingProbes.get(SITE_A).reject(new Error("Extractor failed"));
  await tick();

  assert.deepEqual(startedProbes.map((p) => p.url), [SITE_A, STREAM_1]);
  const visible = tabs.items(1);
  assert.equal(visible.length, 1);
  assert.equal(visible[0].url, STREAM_1);
  assert.equal(visible[0].status, "probing");
  assert.equal(visible[0].error, null);
  assert.equal(visible[0].deferred, false);

  pendingProbes.get(STREAM_1).resolve({ info: okInfo({ title: "Recovered Stream" }) });
  await reprobePromise;
  await tick();

  assert.equal(tabs.get(1, STREAM_1).status, "ready");
  assert.equal(tabs.get(1, STREAM_1).error, null);
});

test("flushDeferredStreams batches onChange once for multiple previously failed streams before probes start", async () => {
  const events = [];
  const {
    tabs,
    controller,
    pendingProbes,
    startedProbes,
  } = makeHarness({
    deferredProbes: true,
    tabUrl: OTHER_PAGE,
    addThumbnail: async () => {},
    onProbe: (payload) => events.push(`probe:${payload.url}`),
  });

  for (const url of [STREAM_1, STREAM_2]) {
    tabs.addStream(1, { kind: "hls", url, size: null, headers: {}, pageUrl: OTHER_PAGE, title: url });
    tabs.setProbe(1, url, { ok: false, error: "The helper stopped.", drm: false });
    tabs.setDeferred(1, url, true);
  }

  const changeSnapshots = [];
  tabs.onChange((tabId) => {
    events.push(`change:${tabId}`);
    changeSnapshots.push(
      tabs.items(tabId).map((i) => ({
        url: i.url,
        status: i.status,
        error: i.error,
        deferred: i.deferred,
      })),
    );
  });

  const flushPromise = controller.flushDeferredStreams(1);
  await tick();

  const firstProbeIdx = events.findIndex((e) => e.startsWith("probe:"));
  assert.ok(firstProbeIdx > 0, "expected batched onChange before first probe");
  assert.deepEqual(events.slice(0, firstProbeIdx), ["change:1"]);
  assert.deepEqual(changeSnapshots, [
    [
      { url: STREAM_1, status: "probing", error: null, deferred: false },
      { url: STREAM_2, status: "probing", error: null, deferred: false },
    ],
  ]);
  assert.deepEqual(startedProbes.map((p) => p.url), [STREAM_1, STREAM_2]);

  pendingProbes.get(STREAM_1).resolve({ info: okInfo({ title: "S1" }) });
  pendingProbes.get(STREAM_2).resolve({ info: okInfo({ title: "S2" }) });
  await flushPromise;

  assert.equal(tabs.get(1, STREAM_1).status, "ready");
  assert.equal(tabs.get(1, STREAM_2).status, "ready");
});

test("resolving getTab right before navigationController.onTabRemoved on a fresh tab leaves zero zombie entries", async () => {
  const tabLookup = deferred();
  const { tabs, controller, thumbnails, probeCalls } = makeHarness({
    tabUrl: OTHER_PAGE,
    getTab: () => tabLookup.promise,
  });
  const navigationController = createNavigationController({
    tabs,
    probeController: controller,
  });

  const changes = [];
  tabs.onChange((tabId) => changes.push(tabId));

  const foundPromise = controller.onStreamFound(7, { kind: "hls", url: STREAM_1, size: null }, {});
  // Resolve getTab immediately before onTabRemoved runs synchronously on the same turn.
  tabLookup.resolve({ url: OTHER_PAGE, title: "Fresh Tab" });
  navigationController.onTabRemoved(7);
  await foundPromise;

  assert.deepEqual(tabs.tabIds(), []);
  assert.deepEqual(tabs.items(7), []);
  assert.equal(tabs.get(7, STREAM_1), undefined);
  assert.deepEqual(changes, []);
  assert.deepEqual(thumbnails, []);
  assert.deepEqual(probeCalls, []);
});

test("direct forgetTab invalidates an in-flight onStreamFound lookup without cancelTab", async () => {
  const tabLookup = deferred();
  const { tabs, controller, thumbnails, probeCalls } = makeHarness({
    tabUrl: OTHER_PAGE,
    getTab: () => tabLookup.promise,
  });

  const foundPromise = controller.onStreamFound(3, { kind: "hls", url: STREAM_1, size: null }, {});
  controller.forgetTab(3);
  tabLookup.resolve({ url: OTHER_PAGE, title: "Closed Tab" });
  await foundPromise;

  assert.deepEqual(tabs.tabIds(), []);
  assert.equal(tabs.get(3, STREAM_1), undefined);
  assert.deepEqual(thumbnails, []);
  assert.deepEqual(probeCalls, []);
});

test("post-reset onStreamFound on the same tabId succeeds even when the stale lookup settles first", async () => {
  const lookupA = deferred();
  const lookupB = deferred();
  let callCount = 0;
  const { tabs, controller, thumbnails, probeCalls } = makeHarness({
    tabUrl: OTHER_PAGE,
    getTab: () => (++callCount === 1 ? lookupA.promise : lookupB.promise),
  });

  const foundA = controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});
  controller.cancelTab(1);
  const foundB = controller.onStreamFound(1, { kind: "hls", url: STREAM_2, size: null }, {});

  // Stale lookup A resolves first: it must bail out without deleting lookup B's active Set.
  lookupA.resolve({ url: OTHER_PAGE, title: "Old Page" });
  await foundA;

  assert.equal(tabs.get(1, STREAM_1), undefined);
  assert.deepEqual(thumbnails, []);
  assert.deepEqual(probeCalls, []);

  // Post-reset lookup B resolves next and is added and probed normally.
  lookupB.resolve({ url: OTHER_PAGE, title: "New Page" });
  await foundB;

  assert.equal(tabs.get(1, STREAM_1), undefined);
  assert.ok(tabs.get(1, STREAM_2));
  assert.equal(tabs.get(1, STREAM_2).status, "ready");
  assert.deepEqual(thumbnails, [[1, STREAM_2]]);
  assert.deepEqual(probeCalls.map((p) => p.url), [STREAM_2]);
});

test("helper restart preserves in-flight onStreamFound lookup while subsequent forgetTab still invalidates it", async () => {
  const lookupKept = deferred();
  const lookupDropped = deferred();
  const { tabs, controller, thumbnails, probeCalls } = makeHarness({
    tabUrl: OTHER_PAGE,
    getTab: (tabId) => (tabId === 1 ? lookupKept.promise : lookupDropped.promise),
  });

  const foundKept = controller.onStreamFound(1, { kind: "hls", url: STREAM_1, size: null }, {});
  const foundDropped = controller.onStreamFound(2, { kind: "hls", url: STREAM_2, size: null }, {});

  controller.clear();
  controller.forgetTab(2);

  lookupKept.resolve({ url: OTHER_PAGE, title: "Tab 1" });
  lookupDropped.resolve({ url: OTHER_PAGE, title: "Tab 2" });
  await Promise.all([foundKept, foundDropped]);

  assert.ok(tabs.get(1, STREAM_1));
  assert.equal(tabs.get(1, STREAM_1).status, "ready");
  assert.equal(tabs.get(2, STREAM_2), undefined);
  assert.deepEqual(thumbnails, [[1, STREAM_1]]);
  assert.deepEqual(probeCalls.map((p) => p.url), [STREAM_1]);
});

test("repeated tab removals, rejected getTab, and unloaded tabs leave no stale lookup state", async () => {
  const lookups = new Map();
  const { tabs, controller, thumbnails, probeCalls } = makeHarness({
    tabUrl: OTHER_PAGE,
    getTab: (tabId) => {
      const d = deferred();
      lookups.set(tabId, d);
      return d.promise;
    },
  });
  const navigationController = createNavigationController({
    tabs,
    probeController: controller,
  });

  // Repeated fresh-tab removals racing with resolved getTab lookups.
  for (let tabId = 10; tabId < 20; tabId++) {
    const p = controller.onStreamFound(tabId, { kind: "hls", url: `https://cdn.example.com/t${tabId}.m3u8`, size: null }, {});
    lookups.get(tabId).resolve({ url: OTHER_PAGE, title: `Tab ${tabId}` });
    navigationController.onTabRemoved(tabId);
    await p;
  }

  // Rejected getTab and unloaded (discarded) tab both clean up without adding streams.
  const rejectedPromise = controller.onStreamFound(30, { kind: "hls", url: STREAM_1, size: null }, {});
  lookups.get(30).reject(new Error("No tab with id: 30"));
  await rejectedPromise;

  const unloadedPromise = controller.onStreamFound(31, { kind: "hls", url: STREAM_2, size: null }, {});
  lookups.get(31).resolve({ url: OTHER_PAGE, title: "Discarded", discarded: true });
  await unloadedPromise;

  assert.deepEqual(tabs.tabIds(), []);
  assert.deepEqual(thumbnails, []);
  assert.deepEqual(probeCalls, []);

  // Reusing a previously removed/rejected tabId works cleanly afterwards.
  const reusedPromise = controller.onStreamFound(10, { kind: "hls", url: STREAM_1, size: null }, {});
  lookups.get(10).resolve({ url: OTHER_PAGE, title: "Reused Tab 10" });
  await reusedPromise;

  assert.deepEqual(tabs.tabIds(), [10]);
  assert.equal(tabs.get(10, STREAM_1).status, "ready");
  assert.deepEqual(thumbnails, [[10, STREAM_1]]);
  assert.deepEqual(probeCalls.map((p) => p.url), [STREAM_1]);
});
