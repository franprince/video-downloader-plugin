import { test } from "node:test";
import assert from "node:assert/strict";
import { createActiveTabTracker } from "../lib/active-tabs.js";
import {
  MATCH_PRIORITY,
  MatchScheduler,
  createSiteMatcher,
  isUnloadedTab,
  matchPriority,
} from "../lib/matches.js";
import { TabStore } from "../lib/tabs.js";
import { deferred, tick } from "./helpers/async.js";

function makeMatchScheduler({
  maxConcurrent = 1,
  maxCacheSize,
  cache = new Map(),
  runMatch,
} = {}) {
  const started = [];
  const pending = new Map();
  const pendingList = [];

  const defaultRunMatch = (url) => {
    started.push(url);
    const d = deferred();
    pending.set(url, d);
    pendingList.push({ url, ...d });
    return d.promise;
  };

  const opts = {
    maxConcurrent,
    cache,
    runMatch: runMatch ?? defaultRunMatch,
  };
  if (maxCacheSize !== undefined) opts.maxCacheSize = maxCacheSize;

  const scheduler = new MatchScheduler(opts);
  return { scheduler, started, pending, pendingList, cache };
}

function makeSiteMatcherHarness({
  maxConcurrent = 1,
  maxCacheSize,
  cache,
  runMatch,
  getTab = async (id) => ({ id, url: `https://tab${id}.example/p`, title: `Tab ${id}` }),
  queryTabs = async () => [],
  activeTabs,
} = {}) {
  const tabs = new TabStore();
  const probed = [];
  const { scheduler, started, pending, pendingList } = makeMatchScheduler({
    maxConcurrent,
    maxCacheSize,
    cache,
    runMatch,
  });

  const matcherOpts = {
    scheduler,
    tabs,
    getTab,
    queryTabs,
    probe: (tabId, item) => probed.push({ tabId, item }),
  };
  if (activeTabs !== undefined) matcherOpts.activeTabs = activeTabs;

  const matcher = createSiteMatcher(matcherOpts);
  return { tabs, scheduler, matcher, started, pending, pendingList, probed, activeTabs };
}

test("matchPriority maps active/background and main/subframe to 4 lanes", () => {
  assert.equal(matchPriority({ active: true, frameId: 0 }), MATCH_PRIORITY.ACTIVE_MAIN);
  assert.equal(matchPriority({ active: true, frameId: 7 }), MATCH_PRIORITY.ACTIVE_SUBFRAME);
  assert.equal(matchPriority({ active: false, frameId: 0 }), MATCH_PRIORITY.BACKGROUND_MAIN);
  assert.equal(matchPriority({ active: false, frameId: 7 }), MATCH_PRIORITY.BACKGROUND_SUBFRAME);
  assert.ok(MATCH_PRIORITY.ACTIVE_MAIN < MATCH_PRIORITY.ACTIVE_SUBFRAME);
  assert.ok(MATCH_PRIORITY.ACTIVE_SUBFRAME < MATCH_PRIORITY.BACKGROUND_MAIN);
  assert.ok(MATCH_PRIORITY.BACKGROUND_MAIN < MATCH_PRIORITY.BACKGROUND_SUBFRAME);
});

test("enforces bounded concurrency cap and drains queued matches", async () => {
  let peakInFlight = 0;

  const { scheduler, started, pending } = makeMatchScheduler({
    maxConcurrent: 2,
    runMatch: (url) => {
      started.push(url);
      const d = deferred();
      pending.set(url, d);
      peakInFlight = Math.max(peakInFlight, pending.size);
      return d.promise.finally(() => pending.delete(url));
    },
  });

  const p1 = scheduler.match("https://a.example/1");
  const p2 = scheduler.match("https://a.example/2");
  const p3 = scheduler.match("https://a.example/3");
  const p4 = scheduler.match("https://a.example/4");

  assert.deepEqual(started, ["https://a.example/1", "https://a.example/2"]);
  assert.equal(scheduler.activeCount(), 2);
  assert.equal(scheduler.queuedCount(), 2);

  pending.get("https://a.example/1").resolve("Youtube");
  assert.equal(await p1, "Youtube");
  assert.deepEqual(started, ["https://a.example/1", "https://a.example/2", "https://a.example/3"]);
  assert.equal(scheduler.activeCount(), 2);
  assert.equal(scheduler.queuedCount(), 1);

  pending.get("https://a.example/2").resolve(null);
  pending.get("https://a.example/3").resolve("Vimeo");
  assert.equal(await p2, null);
  assert.equal(await p3, "Vimeo");
  pending.get("https://a.example/4").resolve("Twitch");
  assert.equal(await p4, "Twitch");

  assert.equal(peakInFlight, 2);
  assert.equal(scheduler.activeCount(), 0);
  assert.equal(scheduler.queuedCount(), 0);
});

test("dispatches queued matches in strict priority lane order with FIFO tie-breaking", async () => {
  const { scheduler, started, pending } = makeMatchScheduler({ maxConcurrent: 1 });

  // Occupy the single in-flight slot first.
  const first = scheduler.match("https://busy.example/0", {
    tabId: 10, frameId: 0, priority: MATCH_PRIORITY.BACKGROUND_MAIN,
  });

  const bgSub = scheduler.match("https://bg-sub.example/1", {
    tabId: 11, frameId: 2, priority: MATCH_PRIORITY.BACKGROUND_SUBFRAME,
  });
  const bgMain1 = scheduler.match("https://bg-main.example/1", {
    tabId: 12, frameId: 0, priority: MATCH_PRIORITY.BACKGROUND_MAIN,
  });
  const bgMain2 = scheduler.match("https://bg-main.example/2", {
    tabId: 13, frameId: 0, priority: MATCH_PRIORITY.BACKGROUND_MAIN,
  });
  const activeSub = scheduler.match("https://active-sub.example/1", {
    tabId: 1, frameId: 3, priority: MATCH_PRIORITY.ACTIVE_SUBFRAME,
  });
  const activeMain1 = scheduler.match("https://active-main.example/1", {
    tabId: 1, frameId: 0, priority: MATCH_PRIORITY.ACTIVE_MAIN,
  });
  const activeMain2 = scheduler.match("https://active-main.example/2", {
    tabId: 2, frameId: 0, priority: MATCH_PRIORITY.ACTIVE_MAIN,
  });

  assert.deepEqual(started, ["https://busy.example/0"]);

  const expectedOrder = [
    "https://busy.example/0",
    "https://active-main.example/1",
    "https://active-main.example/2",
    "https://active-sub.example/1",
    "https://bg-main.example/1",
    "https://bg-main.example/2",
    "https://bg-sub.example/1",
  ];

  for (const url of expectedOrder) {
    assert.ok(pending.has(url), `expected ${url} to be dispatched next`);
    pending.get(url).resolve(null);
    await tick();
  }

  await Promise.all([first, bgSub, bgMain1, bgMain2, activeSub, activeMain1, activeMain2]);
  assert.deepEqual(started, expectedOrder);
});

test("deduplicates concurrent in-flight and queued calls by exact URL", async () => {
  const { scheduler, started, pending } = makeMatchScheduler({ maxConcurrent: 1 });

  // Two callers for the same in-flight URL share 1 IPC.
  const a1 = scheduler.match("https://same.example/in-flight", { tabId: 1, priority: MATCH_PRIORITY.ACTIVE_MAIN });
  const a2 = scheduler.match("https://same.example/in-flight", { tabId: 2, priority: MATCH_PRIORITY.BACKGROUND_MAIN });

  // Three callers for the same queued URL share 1 queued entry and 1 IPC.
  const b1 = scheduler.match("https://same.example/queued", { tabId: 3, priority: MATCH_PRIORITY.BACKGROUND_MAIN });
  const b2 = scheduler.match("https://same.example/queued", { tabId: 4, priority: MATCH_PRIORITY.BACKGROUND_SUBFRAME });
  const b3 = scheduler.match("https://same.example/queued", { tabId: 5, priority: MATCH_PRIORITY.BACKGROUND_MAIN });

  assert.deepEqual(started, ["https://same.example/in-flight"]);
  assert.equal(scheduler.queuedCount(), 1);

  pending.get("https://same.example/in-flight").resolve("Youtube");
  assert.deepEqual(await Promise.all([a1, a2]), ["Youtube", "Youtube"]);

  assert.deepEqual(started, ["https://same.example/in-flight", "https://same.example/queued"]);
  pending.get("https://same.example/queued").resolve("Vimeo");
  assert.deepEqual(await Promise.all([b1, b2, b3]), ["Vimeo", "Vimeo", "Vimeo"]);
  assert.equal(started.length, 2);
});

test("promotes a queued URL to high priority when an active-tab caller requests it before dispatch", async () => {
  const { scheduler, started, pending } = makeMatchScheduler({ maxConcurrent: 1 });

  const p0 = scheduler.match("https://busy.example/0", { tabId: 10, priority: MATCH_PRIORITY.BACKGROUND_MAIN });
  const pBg1 = scheduler.match("https://bg.example/1", { tabId: 11, priority: MATCH_PRIORITY.BACKGROUND_MAIN });
  const pSharedBg = scheduler.match("https://shared.example/video", { tabId: 12, priority: MATCH_PRIORITY.BACKGROUND_SUBFRAME });

  // Active tab requests the already-queued URL before it dispatches.
  const pSharedActive = scheduler.match("https://shared.example/video", { tabId: 1, frameId: 0, priority: MATCH_PRIORITY.ACTIVE_MAIN });

  assert.equal(scheduler.queuedCount(), 2);

  pending.get("https://busy.example/0").resolve(null);
  await tick();

  // The promoted shared URL jumps ahead of https://bg.example/1 and dispatches only once.
  assert.deepEqual(started, ["https://busy.example/0", "https://shared.example/video"]);
  pending.get("https://shared.example/video").resolve("Youtube");
  assert.deepEqual(await Promise.all([pSharedBg, pSharedActive]), ["Youtube", "Youtube"]);

  await tick();
  assert.deepEqual(started, ["https://busy.example/0", "https://shared.example/video", "https://bg.example/1"]);
  pending.get("https://bg.example/1").resolve(null);
  await Promise.all([p0, pBg1]);
});

test("caches only settled successful results and never caches helper errors", async () => {
  let calls = 0;
  let shouldFail = true;

  const { scheduler, cache } = makeMatchScheduler({
    maxConcurrent: 1,
    maxCacheSize: 2,
    runMatch: async (url) => {
      calls++;
      if (url === "https://flaky.example/v" && shouldFail) {
        throw new Error("Helper error");
      }
      if (url === "https://none.example/page") return null;
      return "Youtube";
    },
  });

  await assert.rejects(scheduler.match("https://flaky.example/v"), /Helper error/);
  assert.equal(cache.has("https://flaky.example/v"), false);

  shouldFail = false;
  assert.equal(await scheduler.match("https://flaky.example/v"), "Youtube");
  assert.equal(cache.get("https://flaky.example/v"), "Youtube");
  assert.equal(calls, 2);

  // Cache hit avoids IPC.
  assert.equal(await scheduler.match("https://flaky.example/v"), "Youtube");
  assert.equal(calls, 2);

  // Null settled result is also cached.
  assert.equal(await scheduler.match("https://none.example/page"), null);
  assert.equal(cache.get("https://none.example/page"), null);
  assert.equal(await scheduler.match("https://none.example/page"), null);
  assert.equal(calls, 3);

  // Respects maxCacheSize FIFO eviction.
  assert.equal(await scheduler.match("https://third.example/v"), "Youtube");
  assert.equal(cache.size, 2);
  assert.equal(cache.has("https://flaky.example/v"), false);
});

test("clear() rejects pending in-flight and queued matches cleanly without caching and allows reconnect", async () => {
  const { scheduler, cache, pendingList: pending } = makeMatchScheduler({ maxConcurrent: 1 });

  const pInFlight = scheduler.match("https://a.example/1", { tabId: 1 });
  const pQueued = scheduler.match("https://a.example/2", { tabId: 2 });

  assert.equal(scheduler.activeCount(), 1);
  assert.equal(scheduler.queuedCount(), 1);

  scheduler.clear("Helper stopped: disconnected");

  await assert.rejects(pInFlight, /Helper stopped: disconnected/);
  await assert.rejects(pQueued, /Helper stopped: disconnected/);
  assert.equal(scheduler.activeCount(), 0);
  assert.equal(scheduler.queuedCount(), 0);
  assert.equal(cache.size, 0);

  // Late settlement from the old in-flight request is ignored and not cached.
  pending[0].resolve("Youtube");
  await tick();
  assert.equal(cache.has("https://a.example/1"), false);
  assert.equal(scheduler.activeCount(), 0);

  // Fresh match after reconnect dispatches immediately.
  const pReconnect = scheduler.match("https://a.example/1", { tabId: 1 });
  assert.equal(pending.length, 2);
  assert.equal(scheduler.activeCount(), 1);
  pending[1].resolve("Youtube");
  assert.equal(await pReconnect, "Youtube");
  assert.equal(cache.get("https://a.example/1"), "Youtube");
});

test("cancelTab drops tab-only queued entries, keeps shared entries for other tabs, and resolves cancelled waiters to null", async () => {
  const { scheduler, started, pending } = makeMatchScheduler({ maxConcurrent: 1 });

  const pBusy = scheduler.match("https://busy.example/0", { tabId: 10, priority: MATCH_PRIORITY.BACKGROUND_MAIN });
  const pTab1Only = scheduler.match("https://tab1.example/only", { tabId: 1, priority: MATCH_PRIORITY.ACTIVE_MAIN });
  const pSharedTab1 = scheduler.match("https://shared.example/both", { tabId: 1, priority: MATCH_PRIORITY.ACTIVE_MAIN });
  const pSharedTab2 = scheduler.match("https://shared.example/both", { tabId: 2, priority: MATCH_PRIORITY.BACKGROUND_MAIN });
  const pTab3 = scheduler.match("https://tab3.example/high", { tabId: 3, priority: MATCH_PRIORITY.ACTIVE_SUBFRAME });

  scheduler.cancelTab(1);

  assert.equal(await pTab1Only, null);
  assert.equal(await pSharedTab1, null);
  // Tab 1's exclusive entry was dropped; shared entry remains for tab 2 (demoted to BACKGROUND_MAIN).
  assert.equal(scheduler.queuedCount(), 2);

  pending.get("https://busy.example/0").resolve(null);
  await tick();
  // Tab 3 (ACTIVE_SUBFRAME) now beats the demoted shared entry (BACKGROUND_MAIN).
  assert.deepEqual(started, ["https://busy.example/0", "https://tab3.example/high"]);

  pending.get("https://tab3.example/high").resolve("Twitch");
  assert.equal(await pTab3, "Twitch");
  await tick();

  assert.deepEqual(started, ["https://busy.example/0", "https://tab3.example/high", "https://shared.example/both"]);
  pending.get("https://shared.example/both").resolve("Vimeo");
  assert.equal(await pSharedTab2, "Vimeo");
  await pBusy;
});

test("createSiteMatcher checkOpenTabs enqueues active tabs before background tabs", async () => {
  const tabMap = new Map([
    [1, { id: 1, windowId: 1, active: false, url: "https://bg1.example/v", title: "BG 1" }],
    [2, { id: 2, windowId: 1, active: false, url: "https://bg2.example/v", title: "BG 2" }],
    [3, { id: 3, windowId: 1, active: true, url: "https://active.example/v", title: "Active" }],
  ]);

  const { scheduler, matcher, started, pending, probed } = makeSiteMatcherHarness({
    getTab: async (id) => tabMap.get(id) ?? null,
    queryTabs: async () => [...tabMap.values()],
  });

  const scanPromise = matcher.checkOpenTabs();
  await tick();

  // Active tab starts at queue position 0 even though it appeared last in tabs.query().
  assert.deepEqual(started, ["https://active.example/v"]);
  assert.equal(scheduler.queuedCount(), 2);

  pending.get("https://active.example/v").resolve("Youtube");
  await tick();
  assert.deepEqual(started, ["https://active.example/v", "https://bg1.example/v"]);
  pending.get("https://bg1.example/v").resolve(null);
  await tick();
  pending.get("https://bg2.example/v").resolve(null);
  await scanPromise;

  assert.deepEqual(
    probed.map((p) => ({ tabId: p.tabId, url: p.item.url })),
    [{ tabId: 3, url: "https://active.example/v" }],
  );
});

test("createSiteMatcher promotes queued matches on tab activation and demotes previously active tab", async () => {
  const activeTabs = createActiveTabTracker();
  const { matcher, started, pending } = makeSiteMatcherHarness({ activeTabs });

  activeTabs.onTabActivated({ tabId: 1, windowId: 100 });

  const pBusy = matcher.checkSite(1, 0, "https://tab1.example/main");
  const pTab1Sub = matcher.checkSite(1, 2, "https://tab1.example/sub");
  const pTab2Main = matcher.checkSite(2, 0, "https://tab2.example/main");
  const pTab3Main = matcher.checkSite(3, 0, "https://tab3.example/main");

  // User switches to tab 3 in window 100: tab 3 promotes to ACTIVE_MAIN and tab 1 demotes to BACKGROUND_SUBFRAME.
  activeTabs.onTabActivated({ tabId: 3, windowId: 100 });
  assert.equal(activeTabs.isActiveTab(3), true);
  assert.equal(activeTabs.isActiveTab(1), false);

  pending.get("https://tab1.example/main").resolve(null);
  await tick();
  assert.deepEqual(started, ["https://tab1.example/main", "https://tab3.example/main"]);

  pending.get("https://tab3.example/main").resolve(null);
  await tick();
  // Tab 2 main (BACKGROUND_MAIN) runs before demoted Tab 1 subframe (BACKGROUND_SUBFRAME).
  assert.deepEqual(started, ["https://tab1.example/main", "https://tab3.example/main", "https://tab2.example/main"]);

  pending.get("https://tab2.example/main").resolve(null);
  await tick();
  pending.get("https://tab1.example/sub").resolve(null);
  await Promise.all([pBusy, pTab1Sub, pTab2Main, pTab3Main]);
});

test("embedded player.vimeo.com/video/76979871 subframe calls tabs.addSite with sanitized origin referer", async () => {
  const parentUrl = "https://blog.example.com/articles/vimeo-demo?token=secret#section";
  const vimeoUrl = "https://player.vimeo.com/video/76979871";

  const { tabs, matcher, probed } = makeSiteMatcherHarness({
    runMatch: async (url) => (url === vimeoUrl ? "Vimeo" : null),
    getTab: async (tabId) => ({ id: tabId, url: parentUrl, title: "Vimeo Demo Post" }),
  });

  await matcher.checkSite(7, 42, vimeoUrl);

  const item = tabs.get(7, vimeoUrl);
  assert.ok(item, "expected embedded Vimeo site item to be added");
  assert.equal(item.source, "site");
  assert.equal(item.url, vimeoUrl);
  assert.equal(item.pageUrl, parentUrl);
  assert.equal(item.referer, "https://blog.example.com/");
  assert.equal(item.extractor, "Vimeo");
  assert.equal(item.title, "Vimeo Demo Post");
  assert.equal(item.frameId, 42);
  assert.equal(probed.length, 1);
  assert.equal(probed[0].tabId, 7);
  assert.equal(probed[0].item.url, vimeoUrl);
});

test("createSiteMatcher filters local/private/non-HTTP URLs and ignores stale replies after cancellation", async () => {
  const activeTabs = createActiveTabTracker();
  const { tabs, scheduler, matcher, started, pending, probed } = makeSiteMatcherHarness({
    getTab: async (tabId) => ({ id: tabId, url: "https://new.example/page", title: "New" }),
    activeTabs,
  });

  // Private / non-http URLs are ignored with 0 match IPCs.
  await matcher.checkSite(1, 0, "chrome://settings");
  await matcher.checkSite(1, 0, "http://127.0.0.1:8080/video");
  await matcher.checkSite(1, 0, "http://localhost/video");
  assert.equal(started.length, 0);

  // Start an in-flight match on tab 5, then cancel tab 5 before the helper replies.
  const staleCheck = matcher.checkSite(5, 0, "https://old.example/video");
  assert.deepEqual(started, ["https://old.example/video"]);

  activeTabs.onTabRemoved(5);
  scheduler.cancelTab(5);
  pending.get("https://old.example/video").resolve("Youtube");
  await staleCheck;

  assert.equal(tabs.items(5).length, 0);
  assert.equal(probed.length, 0);
});

test("clear() rejects in-flight waiters before queued waiters", async () => {
  const rejectionOrder = [];
  const { scheduler } = makeMatchScheduler({ maxConcurrent: 1 });

  const pInFlight = scheduler.match("https://a.example/in-flight", { tabId: 1 }).catch((err) => {
    rejectionOrder.push(["inFlight", err.message]);
  });
  const pQueued = scheduler.match("https://a.example/queued", { tabId: 2 }).catch((err) => {
    rejectionOrder.push(["queued", err.message]);
  });

  scheduler.clear("Helper disconnected");
  await Promise.all([pInFlight, pQueued]);

  assert.deepEqual(rejectionOrder, [
    ["inFlight", "Helper disconnected"],
    ["queued", "Helper disconnected"],
  ]);
});

test("_start finishes and drains next queued entry before settling waiters on resolve and reject", async () => {
  const events = [];

  const { scheduler, pending } = makeMatchScheduler({
    maxConcurrent: 1,
    runMatch: (url) => {
      events.push(`start:${url}`);
      const d = deferred();
      pending.set(url, d);
      return d.promise;
    },
  });

  const p1 = scheduler.match("https://a.example/1", { tabId: 1 }).then((val) => {
    events.push(`resolve:1:${val}`);
  });
  const p2 = scheduler.match("https://a.example/2", { tabId: 2 }).catch((err) => {
    events.push(`reject:2:${err.message}`);
  });
  const p3 = scheduler.match("https://a.example/3", { tabId: 3 }).then((val) => {
    events.push(`resolve:3:${val}`);
  });

  pending.get("https://a.example/1").resolve("Youtube");
  await p1;

  pending.get("https://a.example/2").reject(new Error("boom"));
  await p2;

  pending.get("https://a.example/3").resolve(null);
  await p3;

  assert.deepEqual(events, [
    "start:https://a.example/1",
    "start:https://a.example/2",
    "resolve:1:Youtube",
    "start:https://a.example/3",
    "reject:2:boom",
    "resolve:3:null",
  ]);
});

test("cancelTab leaves in-flight entry active until completion even when zero waiters remain", async () => {
  const { scheduler, started, pending } = makeMatchScheduler({ maxConcurrent: 1 });

  const pTab1 = scheduler.match("https://shared.example/in-flight", { tabId: 1 });
  assert.equal(scheduler.activeCount(), 1);

  scheduler.cancelTab(1);
  assert.equal(await pTab1, null);
  assert.equal(scheduler.activeCount(), 1);

  // A new caller for the same URL attaches to the still-in-flight entry instead of starting a second IPC.
  const pTab2 = scheduler.match("https://shared.example/in-flight", { tabId: 2 });
  assert.equal(started.length, 1);

  pending.get("https://shared.example/in-flight").resolve("Vimeo");
  assert.equal(await pTab2, "Vimeo");
  assert.equal(scheduler.activeCount(), 0);
});

test("isUnloadedTab identifies missing, discarded, and unloaded tabs", () => {
  assert.equal(isUnloadedTab(null), true);
  assert.equal(isUnloadedTab(undefined), true);
  assert.equal(isUnloadedTab({ id: 1, discarded: true, status: "complete" }), true);
  assert.equal(isUnloadedTab({ id: 2, discarded: false, status: "unloaded" }), true);
  assert.equal(isUnloadedTab({ id: 3, status: "complete" }), false);
  assert.equal(isUnloadedTab({ id: 4, discarded: false, status: "loading" }), false);
  assert.equal(isUnloadedTab({ id: 5 }), false);
});

test("checkOpenTabs skips discarded and unloaded tabs while keeping activeTabs tracking intact", async () => {
  const started = [];
  const tabs = new TabStore();
  const probed = [];
  const activeTabs = createActiveTabTracker();

  const scheduler = new MatchScheduler({
    maxConcurrent: 1,
    runMatch: async (url) => {
      started.push(url);
      return "Youtube";
    },
  });

  const allTabs = [
    { id: 1, windowId: 1, active: true, discarded: true, status: "complete", url: "https://discarded-active.example/v", title: "DA" },
    { id: 2, windowId: 2, active: true, discarded: false, status: "complete", url: "https://loaded-active.example/v", title: "LA" },
    { id: 3, windowId: 1, active: false, discarded: true, status: "complete", url: "https://discarded-bg.example/v", title: "DB" },
    { id: 4, windowId: 1, active: false, discarded: false, status: "unloaded", url: "https://unloaded-bg.example/v", title: "UB" },
    { id: 5, windowId: 1, active: false, discarded: false, status: "complete", url: "https://loaded-bg.example/v", title: "LB" },
  ];
  const tabMap = new Map(allTabs.map((t) => [t.id, t]));

  const matcher = createSiteMatcher({
    scheduler,
    tabs,
    getTab: async (id) => tabMap.get(id) ?? null,
    queryTabs: async () => allTabs,
    probe: (tabId, item) => probed.push({ tabId, url: item.url }),
    activeTabs,
  });

  await matcher.checkOpenTabs();

  // Active tab tracking still includes tab 1 even though it was discarded and skipped for matching.
  assert.equal(activeTabs.isActiveTab(1), true);
  assert.equal(activeTabs.isActiveTab(2), true);
  assert.equal(activeTabs.isActiveTab(5), false);

  assert.deepEqual(started, [
    "https://loaded-active.example/v",
    "https://loaded-bg.example/v",
  ]);
  assert.deepEqual(probed, [
    { tabId: 2, url: "https://loaded-active.example/v" },
    { tabId: 5, url: "https://loaded-bg.example/v" },
  ]);
});

test("checkSite returns early when getTab reports a discarded or unloaded tab", async () => {
  const tabs = new TabStore();
  const probed = [];
  const scheduler = new MatchScheduler({
    maxConcurrent: 1,
    runMatch: async () => "Youtube",
  });

  const tabMap = new Map([
    [1, { id: 1, discarded: true, status: "complete", url: "https://a.example/1", title: "D" }],
    [2, { id: 2, discarded: false, status: "unloaded", url: "https://a.example/2", title: "U" }],
  ]);

  const matcher = createSiteMatcher({
    scheduler,
    tabs,
    getTab: async (id) => tabMap.get(id) ?? null,
    queryTabs: async () => [],
    probe: (tabId, item) => probed.push({ tabId, url: item.url }),
  });

  await matcher.checkSite(1, 0, "https://a.example/1");
  await matcher.checkSite(2, 0, "https://a.example/2");

  assert.equal(tabs.items(1).length, 0);
  assert.equal(tabs.items(2).length, 0);
  assert.equal(probed.length, 0);
});

test("checkSite sanitizes subframe referer for same-origin, cross-origin, downgrade, and local parents", async () => {
  const tabs = new TabStore();
  const scheduler = new MatchScheduler({
    maxConcurrent: 1,
    runMatch: async () => "Vimeo",
  });

  const parentUrls = new Map([
    [1, "https://user:pass@media.example.com:443/watch?id=1#secret"],
    [2, "https://secure.example.com/embed/page"],
    [3, "http://127.0.0.1:8080/local-page"],
  ]);

  const matcher = createSiteMatcher({
    scheduler,
    tabs,
    getTab: async (id) => ({ id, url: parentUrls.get(id), title: `Tab ${id}` }),
    queryTabs: async () => [],
    probe: () => {},
  });

  // Same-origin (default port normalized): keeps path + query, strips credentials & fragment.
  await matcher.checkSite(1, 5, "https://media.example.com/embed/player");
  assert.equal(
    tabs.get(1, "https://media.example.com/embed/player").referer,
    "https://media.example.com/watch?id=1",
  );

  // HTTPS -> HTTP downgrade: Referer dropped.
  await matcher.checkSite(2, 5, "http://cdn.example.com/embed/player");
  assert.equal(tabs.get(2, "http://cdn.example.com/embed/player").referer, null);

  // Local parent origin: Referer dropped.
  await matcher.checkSite(3, 5, "https://player.vimeo.com/video/123");
  assert.equal(tabs.get(3, "https://player.vimeo.com/video/123").referer, null);
});

test("cancelFrame increments frame generation, cancels only matching frame waiters, recomputes shared priority, and preserves deduplication", async () => {
  const { scheduler, started, pending } = makeMatchScheduler({ maxConcurrent: 1 });

  // Occupy the in-flight slot with a shared URL awaited by frame 5 and frame 8 on tab 1.
  const pInFlightFrame5 = scheduler.match("https://shared.example/in-flight", {
    tabId: 1, frameId: 5, priority: MATCH_PRIORITY.ACTIVE_SUBFRAME,
  });
  const pInFlightFrame8 = scheduler.match("https://shared.example/in-flight", {
    tabId: 1, frameId: 8, priority: MATCH_PRIORITY.ACTIVE_SUBFRAME,
  });

  // Queue a frame-5-only URL, a shared URL (frame 5 ACTIVE_SUBFRAME + tab 2 BACKGROUND_SUBFRAME),
  // and a tab 3 BACKGROUND_MAIN URL.
  const pFrame5Only = scheduler.match("https://frame5.example/only", {
    tabId: 1, frameId: 5, priority: MATCH_PRIORITY.ACTIVE_SUBFRAME,
  });
  const pSharedFrame5 = scheduler.match("https://shared.example/queued", {
    tabId: 1, frameId: 5, priority: MATCH_PRIORITY.ACTIVE_SUBFRAME,
  });
  const pSharedTab2 = scheduler.match("https://shared.example/queued", {
    tabId: 2, frameId: 9, priority: MATCH_PRIORITY.BACKGROUND_SUBFRAME,
  });
  const pBgMain = scheduler.match("https://bg.example/main", {
    tabId: 3, frameId: 0, priority: MATCH_PRIORITY.BACKGROUND_MAIN,
  });

  assert.equal(scheduler.frameGeneration(1, 5), 0);
  assert.equal(scheduler.frameGeneration(1, 8), 0);

  scheduler.cancelFrame(1, 5);

  assert.equal(scheduler.frameGeneration(1, 5), 1);
  assert.equal(scheduler.frameGeneration(1, 8), 0);
  assert.equal(scheduler.generation(1), 0);
  assert.equal(await pInFlightFrame5, null);
  assert.equal(await pFrame5Only, null);
  assert.equal(await pSharedFrame5, null);
  // Exclusive frame-5 entry dropped; shared entry remains for tab 2 (recomputed to BACKGROUND_SUBFRAME).
  assert.equal(scheduler.queuedCount(), 2);

  // In-flight match was not aborted and still resolves for frame 8.
  pending.get("https://shared.example/in-flight").resolve("Vimeo");
  assert.equal(await pInFlightFrame8, "Vimeo");
  await tick();

  // Tab 3 (BACKGROUND_MAIN) now beats the demoted shared entry (BACKGROUND_SUBFRAME).
  assert.deepEqual(started, [
    "https://shared.example/in-flight",
    "https://bg.example/main",
  ]);
  pending.get("https://bg.example/main").resolve(null);
  assert.equal(await pBgMain, null);
  await tick();

  assert.deepEqual(started, [
    "https://shared.example/in-flight",
    "https://bg.example/main",
    "https://shared.example/queued",
  ]);
  pending.get("https://shared.example/queued").resolve("Youtube");
  assert.equal(await pSharedTab2, "Youtube");

  // cancelTab clears per-frame generations for that tab.
  scheduler.cancelTab(1);
  assert.equal(scheduler.generation(1), 1);
  assert.equal(scheduler.frameGeneration(1, 5), 0);
});

test("checkSite ignores stale subframe results when cancelFrame runs during scheduler.match or getTab", async () => {
  const getTabGate = deferred();
  let getTabCalls = 0;
  const { tabs, scheduler, matcher, pending, probed } = makeSiteMatcherHarness({
    getTab: async (tabId) => {
      getTabCalls++;
      if (getTabCalls === 1) await getTabGate.promise;
      return { id: tabId, url: "https://host.example/page", title: "Host" };
    },
  });

  // Case 1: cancelFrame runs while checkSite is awaiting scheduler.match.
  const staleDuringMatch = matcher.checkSite(1, 5, "https://player.vimeo.com/video/old-1");
  scheduler.cancelFrame(1, 5);
  pending.get("https://player.vimeo.com/video/old-1").resolve("Vimeo");
  await staleDuringMatch;
  assert.equal(tabs.items(1).length, 0);
  assert.equal(probed.length, 0);
  assert.equal(getTabCalls, 0);

  // Case 2: cancelFrame runs while checkSite is awaiting getTab.
  const staleDuringGetTab = matcher.checkSite(1, 5, "https://player.vimeo.com/video/old-2");
  pending.get("https://player.vimeo.com/video/old-2").resolve("Vimeo");
  await tick();
  assert.equal(getTabCalls, 1);
  scheduler.cancelFrame(1, 5);
  getTabGate.resolve();
  await staleDuringGetTab;
  assert.equal(tabs.items(1).length, 0);
  assert.equal(probed.length, 0);
});
