import assert from "node:assert/strict";
import test from "node:test";
import { createActiveTabTracker } from "../lib/active-tabs.js";
import { MatchScheduler, createSiteMatcher } from "../lib/matches.js";
import { createProbeController } from "../lib/probe.js";
import { TabStore } from "../lib/tabs.js";

function deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

test("createActiveTabTracker tracks multi-window activation and demotes only when inactive in all windows", () => {
  const events = [];
  const tracker = createActiveTabTracker();
  tracker.subscribe({
    onPromote: (tabId) => events.push(["promote", tabId]),
    onDemote: (tabId) => events.push(["demote", tabId]),
  });

  tracker.onTabActivated({ tabId: 1, windowId: 10 });
  tracker.onTabActivated({ tabId: 2, windowId: 20 });
  assert.equal(tracker.isActiveTab(1), true);
  assert.equal(tracker.isActiveTab(2), true);
  assert.equal(tracker.isActiveTab(3), false);
  assert.deepEqual(events, [
    ["promote", 1],
    ["promote", 2],
  ]);

  // Switching window 10 to tab 3 demotes tab 1 and promotes tab 3 while tab 2 stays active.
  events.length = 0;
  tracker.onTabActivated({ tabId: 3, windowId: 10 });
  assert.equal(tracker.isActiveTab(1), false);
  assert.equal(tracker.isActiveTab(2), true);
  assert.equal(tracker.isActiveTab(3), true);
  assert.deepEqual(events, [
    ["demote", 1],
    ["promote", 3],
  ]);

  // If a tab is active in two windows and replaced in only one, it is not demoted.
  events.length = 0;
  tracker.onTabActivated({ tabId: 3, windowId: 20 });
  assert.deepEqual(events, [
    ["demote", 2],
    ["promote", 3],
  ]);

  events.length = 0;
  tracker.onTabActivated({ tabId: 4, windowId: 10 });
  assert.equal(tracker.isActiveTab(3), true);
  assert.equal(tracker.isActiveTab(4), true);
  assert.deepEqual(events, [["promote", 4]]);

  // Replacing it in the remaining window finally demotes it.
  events.length = 0;
  tracker.onTabActivated({ tabId: 5, windowId: 20 });
  assert.equal(tracker.isActiveTab(3), false);
  assert.equal(tracker.isActiveTab(5), true);
  assert.deepEqual(events, [
    ["demote", 3],
    ["promote", 5],
  ]);
});

test("createActiveTabTracker onTabRemoved clears active tabs and ignores inactive tabs", () => {
  const events = [];
  const tracker = createActiveTabTracker();
  tracker.subscribe({
    onPromote: (tabId) => events.push(["promote", tabId]),
    onDemote: (tabId) => events.push(["demote", tabId]),
  });

  tracker.onTabActivated({ tabId: 1, windowId: 10 });
  tracker.onTabActivated({ tabId: 2, windowId: 20 });
  events.length = 0;

  // Removing an inactive tab is a no-op.
  tracker.onTabRemoved(99);
  assert.deepEqual(events, []);

  // Removing an active tab clears it and emits one demote.
  tracker.onTabRemoved(1);
  assert.equal(tracker.isActiveTab(1), false);
  assert.equal(tracker.isActiveTab(2), true);
  assert.deepEqual(events, [["demote", 1]]);

  // Removing it again does not double-demote.
  events.length = 0;
  tracker.onTabRemoved(1);
  assert.deepEqual(events, []);
});

test("createActiveTabTracker syncActiveTabs and replaceActiveTabs diff active sets and skip negative IDs", async () => {
  const queries = [];
  let queryResult = [
    { id: 1, windowId: 10, active: true },
    { id: 2, windowId: 20, active: true },
    { id: -1, windowId: 30, active: true },
  ];
  const events = [];
  const tracker = createActiveTabTracker({
    queryTabs: async (query) => {
      queries.push(query);
      return queryResult;
    },
  });
  tracker.subscribe({
    onPromote: (tabId) => events.push(["promote", tabId]),
    onDemote: (tabId) => events.push(["demote", tabId]),
  });

  await tracker.syncActiveTabs();
  assert.deepEqual(queries, [{ active: true }]);
  assert.equal(tracker.isActiveTab(1), true);
  assert.equal(tracker.isActiveTab(2), true);
  assert.equal(tracker.isActiveTab(-1), false);
  assert.deepEqual(events, [
    ["promote", 1],
    ["promote", 2],
  ]);

  // Subsequent sync demotes tab 1, keeps tab 2, promotes tab 3.
  events.length = 0;
  queryResult = [
    { id: 3, windowId: 10, active: true },
    { id: 2, windowId: 20, active: true },
  ];
  await tracker.syncActiveTabs();
  assert.equal(tracker.isActiveTab(1), false);
  assert.equal(tracker.isActiveTab(2), true);
  assert.equal(tracker.isActiveTab(3), true);
  assert.deepEqual(events, [
    ["demote", 1],
    ["promote", 3],
    ["promote", 2],
  ]);

  // replaceActiveTabs replaces state synchronously.
  events.length = 0;
  tracker.replaceActiveTabs([{ id: 4, windowId: 10 }]);
  assert.equal(tracker.isActiveTab(2), false);
  assert.equal(tracker.isActiveTab(3), false);
  assert.equal(tracker.isActiveTab(4), true);
  assert.deepEqual(events, [
    ["demote", 3],
    ["demote", 2],
    ["promote", 4],
  ]);

  // syncActiveTabs without queryTabs resolves cleanly as a no-op.
  const noQueryTracker = createActiveTabTracker();
  await noQueryTracker.syncActiveTabs();
  assert.equal(noQueryTracker.isActiveTab(1), false);
});

test("createActiveTabTracker subscribe syncs existing active tabs and returns working unsubscribe", () => {
  const tracker = createActiveTabTracker();
  tracker.onTabActivated({ tabId: 7, windowId: 1 });

  const events = [];
  const unsubscribe = tracker.subscribe({
    onPromote: (tabId) => events.push(["promote", tabId]),
    onDemote: (tabId) => events.push(["demote", tabId]),
  });
  assert.deepEqual(events, [["promote", 7]]);

  unsubscribe();
  events.length = 0;
  tracker.onTabActivated({ tabId: 8, windowId: 1 });
  assert.deepEqual(events, []);
});

test("shared active tab tracker synchronizes siteMatcher and probeController with a single startup query and checkOpenTabs refresh", async () => {
  const tabs = new TabStore();
  const queryCalls = [];
  const activeQueryResult = [{ id: 1, windowId: 10, active: true }];
  const allTabsResult = [
    { id: 1, windowId: 10, active: false, url: "https://bg.example/v", title: "BG" },
    { id: 2, windowId: 10, active: true, url: "https://active.example/v", title: "Active" },
  ];

  const activeTabs = createActiveTabTracker({
    queryTabs: async (query) => {
      queryCalls.push(query);
      return query.active ? activeQueryResult : allTabsResult;
    },
  });

  const matchStarted = [];
  const matchPending = new Map();
  const matchScheduler = new MatchScheduler({
    maxConcurrent: 1,
    runMatch: (url) => {
      matchStarted.push(url);
      const d = deferred();
      matchPending.set(url, d);
      return d.promise;
    },
  });

  const probeStarted = [];
  const probePending = new Map();
  const cancelledIds = [];
  let nextProbeId = 1;
  const helper = {
    request(method, payload, { onId } = {}) {
      if (method === "cancel_probe") {
        cancelledIds.push(...payload.requestIds);
        return Promise.resolve({});
      }
      const id = nextProbeId++;
      if (onId) onId(id);
      probeStarted.push(payload.url);
      const d = deferred();
      probePending.set(payload.url, d);
      return d.promise;
    },
  };

  let probeController;
  const siteMatcher = createSiteMatcher({
    scheduler: matchScheduler,
    tabs,
    getTab: async (id) => ({ id, url: `https://tab${id}.example/p`, title: `Tab ${id}` }),
    queryTabs: async (query) => {
      queryCalls.push(query);
      return allTabsResult;
    },
    probe: (tabId, item) => probeController.probe(tabId, item),
    activeTabs,
  });

  probeController = createProbeController({
    tabs,
    getTab: async (id) => ({ id, url: `https://tab${id}.example/p`, title: `Tab ${id}` }),
    activeTabs,
    addThumbnail: async () => {},
    collectCookies: async () => [],
    helper,
    checkSite: async () => {},
    maxConcurrentPerTab: 1,
    maxConcurrentGlobal: 1,
  });

  // One startup syncActiveTabs call updates both controllers.
  await activeTabs.syncActiveTabs();
  assert.deepEqual(queryCalls, [{ active: true }]);
  assert.equal(siteMatcher.isActiveTab(1), true);
  assert.equal(probeController.isActiveTab(1), true);
  assert.equal(siteMatcher.isActiveTab(2), false);
  assert.equal(probeController.isActiveTab(2), false);

  // checkOpenTabs refreshes the shared tracker for both controllers.
  const openTabsPromise = siteMatcher.checkOpenTabs();
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(siteMatcher.isActiveTab(2), true);
  assert.equal(probeController.isActiveTab(2), true);
  assert.equal(siteMatcher.isActiveTab(1), false);
  assert.equal(probeController.isActiveTab(1), false);

  matchPending.get("https://active.example/v").resolve(null);
  await new Promise((r) => setTimeout(r, 0));
  matchPending.get("https://bg.example/v").resolve(null);
  await openTabsPromise;

  // Single onTabActivated promotes tab 3 in ProbeScheduler and demotes tab 2.
  const item1 = tabs.addStream(1, { kind: "hls", url: "https://cdn.example/1.m3u8", size: null, headers: {}, pageUrl: "https://tab1.example/p", title: "1" });
  const item2 = tabs.addStream(2, { kind: "hls", url: "https://cdn.example/2.m3u8", size: null, headers: {}, pageUrl: "https://tab2.example/p", title: "2" });
  const item3 = tabs.addStream(3, { kind: "hls", url: "https://cdn.example/3.m3u8", size: null, headers: {}, pageUrl: "https://tab3.example/p", title: "3" });
  probeController.probe(1, item1); // claims the single global slot
  probeController.probe(2, item2); // queued
  probeController.probe(3, item3); // queued
  await new Promise((r) => setTimeout(r, 0));
  assert.deepEqual(probeStarted, ["https://cdn.example/1.m3u8"]);

  activeTabs.onTabActivated({ tabId: 3, windowId: 10 });
  assert.equal(siteMatcher.isActiveTab(3), true);
  assert.equal(probeController.isActiveTab(3), true);
  assert.equal(siteMatcher.isActiveTab(2), false);
  assert.equal(probeController.isActiveTab(2), false);

  // Removing tab 1 cancels its active probe and drains promoted tab 3 ahead of demoted tab 2.
  activeTabs.onTabRemoved(1);
  matchScheduler.cancelTab(1);
  probeController.cancelTab(1);
  await new Promise((r) => setTimeout(r, 0));
  assert.deepEqual(cancelledIds, [1]);
  assert.deepEqual(probeStarted, ["https://cdn.example/1.m3u8", "https://cdn.example/3.m3u8"]);

  probeController.clear();
});
