import { test } from "node:test";
import assert from "node:assert/strict";
import { MAX_CONCURRENT_PROBES_GLOBAL, ProbeScheduler } from "../lib/probes.js";
import { deferred, tick } from "./helpers/async.js";

function item(url) {
  return { key: url, url, source: "stream", kind: "hls", pageUrl: "https://example.com" };
}

function makeProbeScheduler({
  maxConcurrentPerTab,
  maxConcurrentGlobal,
  startRequestId = 1,
  runProbe,
} = {}) {
  const started = [];
  const pending = new Map();
  const cancelled = [];
  const results = [];
  let nextId = startRequestId;

  const defaultRunProbe = (tabId, it, { priority, onRequestId }) => {
    const id = nextId++;
    onRequestId(id);
    started.push({ id, tabId, url: it.url, source: it.source, priority });
    const d = deferred();
    pending.set(it.url, d);
    return d.promise;
  };

  const opts = {
    runProbe: runProbe ?? defaultRunProbe,
    cancelRequests: (ids) => cancelled.push(...ids),
    onResult: (tabId, key, result) => results.push({ tabId, key, result }),
  };
  if (maxConcurrentPerTab !== undefined) opts.maxConcurrentPerTab = maxConcurrentPerTab;
  if (maxConcurrentGlobal !== undefined) opts.maxConcurrentGlobal = maxConcurrentGlobal;

  const scheduler = new ProbeScheduler(opts);
  return { scheduler, started, pending, cancelled, results };
}

test("caps concurrent probes per tab and drains queued items", async () => {
  const { scheduler, started, pending, results } = makeProbeScheduler({ maxConcurrentPerTab: 2 });

  scheduler.enqueue(1, item("https://a/1.m3u8"));
  scheduler.enqueue(1, item("https://a/2.m3u8"));
  scheduler.enqueue(1, item("https://a/3.m3u8"));
  scheduler.enqueue(1, item("https://a/4.m3u8"));

  assert.deepEqual(started.map((s) => s.url), ["https://a/1.m3u8", "https://a/2.m3u8"]);
  assert.equal(scheduler.activeCount(1), 2);
  assert.equal(scheduler.queuedCount(1), 2);

  pending.get("https://a/1.m3u8").resolve({ info: { title: "1" } });
  await tick();

  assert.deepEqual(started.map((s) => s.url), ["https://a/1.m3u8", "https://a/2.m3u8", "https://a/3.m3u8"]);
  assert.equal(scheduler.activeCount(1), 2);
  assert.equal(scheduler.queuedCount(1), 1);

  pending.get("https://a/2.m3u8").resolve({ info: { title: "2" } });
  pending.get("https://a/3.m3u8").resolve({ info: { title: "3" } });
  await tick();
  pending.get("https://a/4.m3u8").resolve({ info: { title: "4" } });
  await tick();

  assert.equal(scheduler.activeCount(1), 0);
  assert.equal(scheduler.queuedCount(1), 0);
  assert.equal(results.length, 4);
  assert.ok(results.every((r) => r.result.ok));
});

test("per-tab concurrency cap isolates tabs from each other", () => {
  const { scheduler, started } = makeProbeScheduler({ maxConcurrentPerTab: 1 });

  scheduler.enqueue(1, item("https://a/1.m3u8"));
  scheduler.enqueue(1, item("https://a/2.m3u8"));
  scheduler.enqueue(2, item("https://b/1.m3u8"));

  assert.deepEqual(started.map((s) => [s.tabId, s.url]), [[1, "https://a/1.m3u8"], [2, "https://b/1.m3u8"]]);
});

test("cancelTab drops queued probes, cancels active request IDs, and ignores late replies", async () => {
  const { scheduler, pending, cancelled, results } = makeProbeScheduler({
    maxConcurrentPerTab: 2,
    startRequestId: 10,
  });

  scheduler.enqueue(5, item("https://a/1.m3u8"));
  scheduler.enqueue(5, item("https://a/2.m3u8"));
  scheduler.enqueue(5, item("https://a/3.m3u8"));
  assert.equal(scheduler.activeCount(5), 2);
  assert.equal(scheduler.queuedCount(5), 1);

  scheduler.cancelTab(5);

  assert.deepEqual(cancelled, [10, 11]);
  assert.equal(scheduler.activeCount(5), 0);
  assert.equal(scheduler.queuedCount(5), 0);

  // Late replies from cancelled probes must not update results or start queued item 3.
  pending.get("https://a/1.m3u8").resolve({ info: { title: "late" } });
  pending.get("https://a/2.m3u8").reject(new Error("Probe cancelled"));
  await tick();

  assert.equal(results.length, 0);
  assert.equal(pending.has("https://a/3.m3u8"), false);
});

test("cancelTab during async cookie collection prevents helper dispatch", async () => {
  const cookieStep = deferred();
  let dispatched = 0;

  const { scheduler } = makeProbeScheduler({
    maxConcurrentPerTab: 2,
    runProbe: async (_tabId, _it, { isCancelled, onRequestId }) => {
      await cookieStep.promise;
      if (isCancelled()) return null;
      onRequestId(1);
      dispatched++;
      return { info: { title: "ok" } };
    },
  });

  scheduler.enqueue(3, item("https://a/1.m3u8"));
  scheduler.cancelTab(3);
  cookieStep.resolve();
  await tick();

  assert.equal(dispatched, 0);
});

test("manual priority reprobe bypasses per-tab concurrency cap", () => {
  const { scheduler, started } = makeProbeScheduler({ maxConcurrentPerTab: 2 });

  scheduler.enqueue(1, item("https://a/1.m3u8"));
  scheduler.enqueue(1, item("https://a/2.m3u8"));
  scheduler.enqueue(1, item("https://a/3.m3u8")); // queued
  assert.equal(started.length, 2);

  // Manual reprobe of queued item starts immediately with priority: true.
  scheduler.enqueue(1, item("https://a/3.m3u8"), { priority: true });
  assert.deepEqual(started.map(({ url, priority }) => ({ url, priority })), [
    { url: "https://a/1.m3u8", priority: false },
    { url: "https://a/2.m3u8", priority: false },
    { url: "https://a/3.m3u8", priority: true },
  ]);
  assert.equal(scheduler.queuedCount(1), 0);
});

function siteItem(url) {
  return { key: url, url, source: "site", kind: "site", pageUrl: url };
}

test("cancelTab with source filter cancels only matching active and queued probes and drains remaining queue", async () => {
  const { scheduler, started, pending, cancelled, results } = makeProbeScheduler({
    maxConcurrentPerTab: 2,
    startRequestId: 100,
  });

  const site1Promise = scheduler.enqueue(7, siteItem("https://yt/1"));
  const stream1Promise = scheduler.enqueue(7, item("https://cdn/1.m3u8"));
  const site2Promise = scheduler.enqueue(7, siteItem("https://yt/2")); // queued site
  const stream2Promise = scheduler.enqueue(7, item("https://cdn/2.m3u8")); // queued stream

  assert.equal(scheduler.activeCount(7), 2);
  assert.equal(scheduler.queuedCount(7), 2);

  scheduler.cancelTab(7, { source: "site" });

  // Only site1's active request ID is cancelled; stream1 stays active; site2 is dropped; stream2 drains into freed slot.
  assert.deepEqual(cancelled, [100]);
  assert.equal(scheduler.activeCount(7), 2);
  assert.equal(scheduler.activeCount(), 2);
  assert.equal(scheduler.queuedCount(7), 0);
  assert.equal(scheduler.queuedCount(), 0);
  assert.deepEqual(started.map((s) => s.url), [
    "https://yt/1",
    "https://cdn/1.m3u8",
    "https://cdn/2.m3u8",
  ]);
  assert.equal(pending.has("https://yt/2"), false);

  // Queued site2 promise resolves immediately without hanging.
  await site2Promise;

  // Late reply from cancelled site1 is ignored.
  pending.get("https://yt/1").resolve({ info: { title: "stale site" } });
  await site1Promise;
  assert.equal(results.length, 0);

  // Active stream1 and drained stream2 complete normally.
  pending.get("https://cdn/1.m3u8").resolve({ info: { title: "stream 1" } });
  pending.get("https://cdn/2.m3u8").resolve({ info: { title: "stream 2" } });
  await Promise.all([stream1Promise, stream2Promise]);

  assert.deepEqual(results.map((r) => r.key), ["https://cdn/1.m3u8", "https://cdn/2.m3u8"]);
  assert.equal(scheduler.activeCount(7), 0);
  assert.equal(scheduler.activeCount(), 0);
  assert.equal(scheduler.queuedCount(7), 0);
});

test("cancelTab with source filter cleans up tab state when no non-matching probes remain", async () => {
  const { scheduler, pending, cancelled } = makeProbeScheduler({ maxConcurrentPerTab: 2 });

  const p1 = scheduler.enqueue(9, siteItem("https://yt/a"));
  const p2 = scheduler.enqueue(9, siteItem("https://yt/b"));
  const p3 = scheduler.enqueue(9, siteItem("https://yt/c"));

  scheduler.cancelTab(9, { source: "site" });

  assert.deepEqual(cancelled, [1, 2]);
  assert.equal(scheduler.activeCount(9), 0);
  assert.equal(scheduler.activeCount(), 0);
  assert.equal(scheduler.queuedCount(9), 0);
  assert.equal(scheduler.queuedCount(), 0);

  pending.get("https://yt/a").reject(new Error("Probe cancelled"));
  pending.get("https://yt/b").reject(new Error("Probe cancelled"));
  await Promise.all([p1, p2, p3]);
  assert.equal(pending.has("https://yt/c"), false);
});

test("enforces global concurrency cap of 4 across tabs and drains all queued probes", async () => {
  assert.equal(MAX_CONCURRENT_PROBES_GLOBAL, 4);
  let inFlight = 0;
  let peakInFlight = 0;

  const { scheduler, pending, results } = makeProbeScheduler({
    runProbe: (_tabId, it, { onRequestId }) => {
      onRequestId(pending.size + 1);
      inFlight++;
      peakInFlight = Math.max(peakInFlight, inFlight);
      const d = deferred();
      pending.set(it.url, d);
      return d.promise.finally(() => { inFlight--; });
    },
  });

  const promises = [];
  for (let tabId = 1; tabId <= 10; tabId++) {
    promises.push(scheduler.enqueue(tabId, item(`https://t${tabId}/1.m3u8`)));
    promises.push(scheduler.enqueue(tabId, item(`https://t${tabId}/2.m3u8`)));
  }

  assert.equal(scheduler.activeCount(), 4);
  assert.equal(scheduler.queuedCount(), 16);
  assert.equal(peakInFlight, 4);

  while (pending.size > 0) {
    const batch = [...pending.entries()];
    pending.clear();
    for (const [, d] of batch) d.resolve({ info: { title: "ok" } });
    await tick();
  }
  await Promise.all(promises);

  assert.equal(peakInFlight, 4);
  assert.equal(scheduler.activeCount(), 0);
  assert.equal(scheduler.queuedCount(), 0);
  assert.equal(results.length, 20);
});

test("dequeues active-tab probes before background-tab probes with FIFO order within each tier", async () => {
  const { scheduler, started, pending } = makeProbeScheduler({
    maxConcurrentPerTab: 2,
    maxConcurrentGlobal: 2,
  });

  scheduler.promoteTab(5);

  // Fill the 2 global slots with tab 1.
  scheduler.enqueue(1, item("https://t1/1.m3u8"));
  scheduler.enqueue(1, item("https://t1/2.m3u8"));

  // Queue background tabs 2 & 3 before active tab 5.
  scheduler.enqueue(2, item("https://t2/1.m3u8"));
  scheduler.enqueue(3, item("https://t3/1.m3u8"));
  scheduler.enqueue(5, item("https://t5/1.m3u8"));
  scheduler.enqueue(5, item("https://t5/2.m3u8"));
  scheduler.enqueue(4, item("https://t4/1.m3u8"));

  assert.deepEqual(started.map((s) => [s.tabId, s.url]), [
    [1, "https://t1/1.m3u8"],
    [1, "https://t1/2.m3u8"],
  ]);

  // Complete both tab 1 probes: active tab 5's two probes must drain first in FIFO order.
  pending.get("https://t1/1.m3u8").resolve({ info: { title: "1" } });
  pending.get("https://t1/2.m3u8").resolve({ info: { title: "2" } });
  await tick();

  assert.deepEqual(started.map((s) => [s.tabId, s.url]), [
    [1, "https://t1/1.m3u8"],
    [1, "https://t1/2.m3u8"],
    [5, "https://t5/1.m3u8"],
    [5, "https://t5/2.m3u8"],
  ]);

  // Complete tab 5 probes: background tabs drain in FIFO order (2, 3, then 4).
  pending.get("https://t5/1.m3u8").resolve({ info: { title: "5-1" } });
  pending.get("https://t5/2.m3u8").resolve({ info: { title: "5-2" } });
  await tick();

  assert.deepEqual(started.map((s) => [s.tabId, s.url]), [
    [1, "https://t1/1.m3u8"],
    [1, "https://t1/2.m3u8"],
    [5, "https://t5/1.m3u8"],
    [5, "https://t5/2.m3u8"],
    [2, "https://t2/1.m3u8"],
    [3, "https://t3/1.m3u8"],
  ]);

  pending.get("https://t2/1.m3u8").resolve({ info: { title: "2-1" } });
  await tick();
  assert.deepEqual([started[6].tabId, started[6].url], [4, "https://t4/1.m3u8"]);
});

test("promoteTab and demoteTab dynamically reprioritize queued probes on tab focus change", async () => {
  const { scheduler, started, pending } = makeProbeScheduler({
    maxConcurrentPerTab: 1,
    maxConcurrentGlobal: 1,
  });

  scheduler.promoteTab(2);
  scheduler.enqueue(1, item("https://t1/busy.m3u8"));
  scheduler.enqueue(2, item("https://t2/1.m3u8"));
  scheduler.enqueue(3, item("https://t3/1.m3u8"));
  scheduler.enqueue(4, item("https://t4/1.m3u8"));

  // Switch focus from tab 2 to tab 4 before slot frees up.
  scheduler.demoteTab(2);
  scheduler.promoteTab(4);

  pending.get("https://t1/busy.m3u8").resolve({ info: { title: "ok" } });
  await tick();

  // Tab 4 was promoted ahead of demoted tab 2 and tab 3.
  assert.deepEqual(started.map((s) => [s.tabId, s.url]), [
    [1, "https://t1/busy.m3u8"],
    [4, "https://t4/1.m3u8"],
  ]);

  // Next, demoted tab 2 runs ahead of tab 3 by FIFO sequence order.
  pending.get("https://t4/1.m3u8").resolve({ info: { title: "ok" } });
  await tick();
  assert.deepEqual([started[2].tabId, started[2].url], [2, "https://t2/1.m3u8"]);
});

test("cancelTab frees global slots and drains highest-priority eligible probes from other tabs", async () => {
  const { scheduler, started, cancelled } = makeProbeScheduler({
    maxConcurrentPerTab: 2,
    maxConcurrentGlobal: 2,
  });

  scheduler.enqueue(1, item("https://t1/1.m3u8"));
  scheduler.enqueue(1, item("https://t1/2.m3u8"));
  scheduler.enqueue(2, item("https://t2/1.m3u8"));
  scheduler.enqueue(3, item("https://t3/1.m3u8"));
  scheduler.promoteTab(3);

  assert.equal(scheduler.activeCount(), 2);
  assert.equal(scheduler.queuedCount(), 2);

  // Cancelling tab 1 cancels its 2 requests and immediately drains tab 3 (active) and tab 2 (bg).
  scheduler.cancelTab(1);
  assert.deepEqual(cancelled, [1, 2]);
  assert.deepEqual(started.map((s) => [s.tabId, s.url]), [
    [1, "https://t1/1.m3u8"],
    [1, "https://t1/2.m3u8"],
    [3, "https://t3/1.m3u8"],
    [2, "https://t2/1.m3u8"],
  ]);
  assert.equal(scheduler.activeCount(), 2);
  assert.equal(scheduler.queuedCount(), 0);
});

test("skips queued probes from a tab at its per-tab cap to fill an idle global slot", async () => {
  const { scheduler, started, pending } = makeProbeScheduler({
    maxConcurrentPerTab: 1,
    maxConcurrentGlobal: 2,
  });

  scheduler.promoteTab(1);
  scheduler.enqueue(1, item("https://t1/1.m3u8")); // active slot 1 (tab 1 at cap 1)
  scheduler.enqueue(1, item("https://t1/2.m3u8")); // queued (tab 1 at cap 1)
  scheduler.enqueue(2, item("https://t2/1.m3u8")); // active slot 2
  scheduler.enqueue(3, item("https://t3/1.m3u8")); // queued (global cap 2)

  assert.deepEqual(started.map((s) => [s.tabId, s.url]), [
    [1, "https://t1/1.m3u8"],
    [2, "https://t2/1.m3u8"],
  ]);

  // Tab 2 finishes: tab 1 is still at its per-tab cap (1), so tab 3 fills the freed global slot.
  pending.get("https://t2/1.m3u8").resolve({ info: { title: "2" } });
  await tick();
  assert.deepEqual(started.map((s) => [s.tabId, s.url]), [
    [1, "https://t1/1.m3u8"],
    [2, "https://t2/1.m3u8"],
    [3, "https://t3/1.m3u8"],
  ]);

  // Tab 1 finishes: tab 1's second item now becomes eligible and drains immediately.
  pending.get("https://t1/1.m3u8").resolve({ info: { title: "1" } });
  await tick();
  assert.deepEqual([started[3].tabId, started[3].url], [1, "https://t1/2.m3u8"]);
});

test("clear() drops queued probes, cancels active probes, ignores late replies, and preserves active tabs", async () => {
  const { scheduler, started, pending, results } = makeProbeScheduler({
    maxConcurrentPerTab: 2,
    maxConcurrentGlobal: 2,
  });

  scheduler.promoteTab(2);
  const p1 = scheduler.enqueue(1, item("https://t1/1.m3u8"));
  const p2 = scheduler.enqueue(1, item("https://t1/2.m3u8"));
  const p3 = scheduler.enqueue(2, item("https://t2/1.m3u8"));

  assert.equal(scheduler.activeCount(), 2);
  assert.equal(scheduler.queuedCount(), 1);

  scheduler.clear();

  assert.equal(scheduler.activeCount(), 0);
  assert.equal(scheduler.queuedCount(), 0);
  assert.equal(scheduler.isActiveTab(2), true);
  await p3; // Dropped queued promise resolves cleanly.

  // Late replies from pre-clear probes do not deliver results or affect new probes.
  pending.get("https://t1/1.m3u8").resolve({ info: { title: "late" } });
  pending.get("https://t1/2.m3u8").reject(new Error("Helper stopped"));
  await Promise.all([p1, p2]);
  assert.equal(results.length, 0);
  assert.equal(started.length, 2);

  // Fresh probe after reconnect works normally.
  const pFresh = scheduler.enqueue(2, item("https://t2/fresh.m3u8"));
  assert.equal(scheduler.activeCount(), 1);
  pending.get("https://t2/fresh.m3u8").resolve({ info: { title: "fresh" } });
  await pFresh;
  assert.equal(results.length, 1);
  assert.equal(results[0].key, "https://t2/fresh.m3u8");
});

test("manual priority reprobe bypasses global concurrency cap and forwards priority: true", () => {
  const { scheduler, started } = makeProbeScheduler({
    maxConcurrentPerTab: 2,
    maxConcurrentGlobal: 4,
  });

  // Fill all 4 global slots across tabs 1 and 2.
  scheduler.enqueue(1, item("https://t1/1.m3u8"));
  scheduler.enqueue(1, item("https://t1/2.m3u8"));
  scheduler.enqueue(2, item("https://t2/1.m3u8"));
  scheduler.enqueue(2, item("https://t2/2.m3u8"));
  scheduler.enqueue(3, item("https://t3/1.m3u8")); // queued due to global cap
  assert.equal(scheduler.activeCount(), 4);
  assert.equal(scheduler.queuedCount(), 1);

  // Manual priority reprobe on tab 3 bypasses the global cap immediately.
  scheduler.enqueue(3, item("https://t3/1.m3u8"), { priority: true });
  assert.equal(scheduler.activeCount(), 5);
  assert.equal(scheduler.queuedCount(), 0);
  assert.deepEqual(
    { tabId: started[4].tabId, url: started[4].url, priority: started[4].priority },
    { tabId: 3, url: "https://t3/1.m3u8", priority: true },
  );
});

test("cancelTab with source and frameId filters cancels only matching frame probes and preserves main-frame, sibling, and stream probes", async () => {
  const { scheduler, started, pending, cancelled, results } = makeProbeScheduler({
    maxConcurrentPerTab: 2,
    maxConcurrentGlobal: 4,
    startRequestId: 50,
  });

  const mainSite = { ...siteItem("https://yt/main"), frameId: 0 };
  const frame5Active = { ...siteItem("https://vimeo/f5-a"), frameId: 5 };
  const frame5Queued = { ...siteItem("https://vimeo/f5-b"), frameId: 5 };
  const frame8Queued = { ...siteItem("https://vimeo/f8-a"), frameId: 8 };
  const streamQueued = item("https://cdn/1.m3u8");

  const pMain = scheduler.enqueue(1, mainSite);
  const pF5A = scheduler.enqueue(1, frame5Active);
  const pF5B = scheduler.enqueue(1, frame5Queued);
  const pF8 = scheduler.enqueue(1, frame8Queued);
  const pStream = scheduler.enqueue(1, streamQueued);

  assert.equal(scheduler.activeCount(1), 2);
  assert.equal(scheduler.queuedCount(1), 3);

  scheduler.cancelTab(1, { source: "site", frameId: 5 });

  // Only frame 5's active probe (id 51) is cancelled; frame 5's queued probe is dropped;
  // main-frame site (id 50) stays active, and frame 8 drains into the freed slot.
  assert.deepEqual(cancelled, [51]);
  assert.equal(scheduler.activeCount(1), 2);
  assert.equal(scheduler.queuedCount(1), 1);
  assert.deepEqual(started.map((s) => s.url), [
    "https://yt/main",
    "https://vimeo/f5-a",
    "https://vimeo/f8-a",
  ]);
  assert.equal(pending.has("https://vimeo/f5-b"), false);

  await pF5B;
  pending.get("https://vimeo/f5-a").resolve({ info: { title: "stale" } });
  await pF5A;
  assert.equal(results.length, 0);

  pending.get("https://yt/main").resolve({ info: { title: "main" } });
  pending.get("https://vimeo/f8-a").resolve({ info: { title: "f8" } });
  await tick();
  pending.get("https://cdn/1.m3u8").resolve({ info: { title: "stream" } });
  await Promise.all([pMain, pF8, pStream]);

  assert.deepEqual(results.map((r) => r.key), [
    "https://yt/main",
    "https://vimeo/f8-a",
    "https://cdn/1.m3u8",
  ]);
  assert.equal(scheduler.activeCount(1), 0);
  assert.equal(scheduler.queuedCount(1), 0);
});

test("cancelKeys cancels matching active probes in one batch, drops matching queued probes, ignores late replies, and drains freed slots", async () => {
  const cancelBatches = [];
  const started = [];
  const pending = new Map();
  const results = [];
  let nextId = 10;

  const scheduler = new ProbeScheduler({
    maxConcurrentPerTab: 2,
    maxConcurrentGlobal: 3,
    runProbe: (tabId, it, { onRequestId }) => {
      const id = nextId++;
      onRequestId(id);
      started.push({ id, tabId, url: it.url });
      const d = deferred();
      pending.set(it.url, d);
      return d.promise;
    },
    cancelRequests: (ids) => cancelBatches.push([...ids]),
    onResult: (tabId, key, result) => results.push({ tabId, key, result }),
  });

  // Tab 1 fills its 2 per-tab slots and queues 2 more; Tab 2 takes the 3rd global slot and queues 1.
  const p1 = scheduler.enqueue(1, item("https://a/1.m4v")); // active id 10
  const p2 = scheduler.enqueue(1, item("https://a/2.m4v")); // active id 11
  const p3 = scheduler.enqueue(1, item("https://a/3.m4v")); // queued (dropped)
  const p4 = scheduler.enqueue(1, item("https://a/4.m3u8")); // queued (kept -> drains)
  const p5 = scheduler.enqueue(2, item("https://b/1.m3u8")); // active id 12
  const p6 = scheduler.enqueue(2, item("https://b/2.m3u8")); // queued (drains into freed global slot)

  assert.equal(scheduler.activeCount(1), 2);
  assert.equal(scheduler.queuedCount(1), 2);
  assert.equal(scheduler.activeCount(), 3);

  // Cancel both active probes and one queued probe on tab 1 via an iterable (Set).
  scheduler.cancelKeys(1, new Set(["https://a/1.m4v", "https://a/2.m4v", "https://a/3.m4v"]));

  // Single batched cancelRequests call for both active request IDs.
  assert.deepEqual(cancelBatches, [[10, 11]]);
  // Dropped queued probe resolves without hanging.
  await p3;
  assert.equal(pending.has("https://a/3.m4v"), false);

  // Freed slots immediately drain tab 1's remaining queued item and tab 2's queued item.
  assert.deepEqual(started.map((s) => [s.tabId, s.url]), [
    [1, "https://a/1.m4v"],
    [1, "https://a/2.m4v"],
    [2, "https://b/1.m3u8"],
    [1, "https://a/4.m3u8"],
    [2, "https://b/2.m3u8"],
  ]);
  assert.equal(scheduler.activeCount(1), 1);
  assert.equal(scheduler.queuedCount(1), 0);
  assert.equal(scheduler.activeCount(), 3);

  // Late replies (resolve and reject) from cancelled probes are suppressed.
  pending.get("https://a/1.m4v").resolve({ info: { title: "late" } });
  pending.get("https://a/2.m4v").reject(new Error("Probe cancelled"));
  await Promise.all([p1, p2]);
  assert.equal(results.length, 0);

  // Remaining active probes complete normally.
  pending.get("https://a/4.m3u8").resolve({ info: { title: "4" } });
  pending.get("https://b/1.m3u8").resolve({ info: { title: "b1" } });
  pending.get("https://b/2.m3u8").resolve({ info: { title: "b2" } });
  await Promise.all([p4, p5, p6]);

  assert.deepEqual(results.map((r) => r.key), ["https://a/4.m3u8", "https://b/1.m3u8", "https://b/2.m3u8"]);
  assert.equal(scheduler.activeCount(), 0);
  assert.equal(scheduler.queuedCount(), 0);
});

test("cancelKeys during async cookie collection prevents dispatch and cancels racing requestId without double-decrementing activeCount", async () => {
  const cookieStep1 = deferred();
  const cookieStep2 = deferred();
  const racingProbe = deferred();
  let dispatched = 0;
  const cancelled = [];

  const scheduler = new ProbeScheduler({
    maxConcurrentPerTab: 2,
    runProbe: async (_tabId, it, { isCancelled, onRequestId }) => {
      if (it.url === "https://a/cookie.m4v") {
        await cookieStep1.promise;
        if (isCancelled()) return null;
        dispatched++;
        onRequestId(1);
        return { info: { title: "should not run" } };
      }
      await cookieStep2.promise;
      // Simulate onRequestId firing after cancelKeys already marked entry cancelled.
      onRequestId(2);
      return racingProbe.promise;
    },
    cancelRequests: (ids) => cancelled.push(...ids),
    onResult: () => {
      assert.fail("onResult must not run for cancelled probes");
    },
  });

  const p1 = scheduler.enqueue(4, item("https://a/cookie.m4v"));
  const p2 = scheduler.enqueue(4, item("https://a/race.m4v"));
  assert.equal(scheduler.activeCount(4), 2);
  assert.equal(scheduler.activeCount(), 2);

  // Cancel both before either has received a requestId.
  scheduler.cancelKeys(4, ["https://a/cookie.m4v", "https://a/race.m4v"]);
  assert.deepEqual(cancelled, []);
  assert.equal(scheduler.activeCount(4), 0);
  assert.equal(scheduler.activeCount(), 0);

  cookieStep1.resolve();
  cookieStep2.resolve();
  await tick();

  // First probe saw isCancelled() and never dispatched; second's racing requestId was cancelled.
  assert.equal(dispatched, 0);
  assert.deepEqual(cancelled, [2]);

  racingProbe.reject(new Error("Probe cancelled"));
  await Promise.all([p1, p2]);

  // activeCount must remain 0 (never double-decremented to negative).
  assert.equal(scheduler.activeCount(4), 0);
  assert.equal(scheduler.activeCount(), 0);
});

test("cancelKeys is a safe no-op for unknown tabs, empty key sets, and non-matching or completed keys", async () => {
  const { scheduler, pending, cancelled, results } = makeProbeScheduler({ maxConcurrentPerTab: 2 });

  // Unknown tab and empty keys.
  scheduler.cancelKeys(99, ["https://a/missing.m3u8"]);
  scheduler.cancelKeys(1, []);
  scheduler.cancelKeys(1, null);
  assert.deepEqual(cancelled, []);

  // Complete a probe, then call cancelKeys for it and for a non-matching key.
  const p1 = scheduler.enqueue(1, item("https://a/done.m3u8"));
  const p2 = scheduler.enqueue(1, item("https://a/live.m3u8"));
  pending.get("https://a/done.m3u8").resolve({ info: { title: "done" } });
  await p1;

  scheduler.cancelKeys(1, ["https://a/done.m3u8", "https://a/unknown.m3u8"]);
  assert.deepEqual(cancelled, []);
  assert.equal(scheduler.activeCount(1), 1);

  pending.get("https://a/live.m3u8").resolve({ info: { title: "live" } });
  await p2;
  assert.deepEqual(results.map((r) => r.key), ["https://a/done.m3u8", "https://a/live.m3u8"]);
  assert.equal(scheduler.activeCount(), 0);
});

test("cancelKeys defers drain until microtask so a synchronous enqueue claims the freed slot", async () => {
  const { scheduler, started, pending, cancelled, results } = makeProbeScheduler({
    maxConcurrentPerTab: 1,
    maxConcurrentGlobal: 1,
    startRequestId: 20,
  });

  const pActive = scheduler.enqueue(1, item("https://a/active.m4v"));
  const pQueued = scheduler.enqueue(1, item("https://a/queued.m4v"));

  assert.deepEqual(started.map((s) => s.url), ["https://a/active.m4v"]);
  assert.equal(scheduler.activeCount(1), 1);
  assert.equal(scheduler.queuedCount(1), 1);

  scheduler.cancelKeys(1, ["https://a/active.m4v"]);

  // Drain is deferred to a microtask, so the queued item has not claimed the freed slot yet.
  assert.deepEqual(cancelled, [20]);
  assert.deepEqual(started.map((s) => s.url), ["https://a/active.m4v"]);
  assert.equal(scheduler.activeCount(1), 0);
  assert.equal(scheduler.queuedCount(1), 1);

  // A synchronous enqueue in the same task claims the freed slot ahead of the queued item.
  const pDisplacer = scheduler.enqueue(1, item("https://a/displacer.m3u8"));
  assert.deepEqual(started.map((s) => s.url), [
    "https://a/active.m4v",
    "https://a/displacer.m3u8",
  ]);
  assert.equal(scheduler.activeCount(1), 1);
  assert.equal(scheduler.queuedCount(1), 1);

  // Once the microtask runs, the slot is already occupied so the queued item remains queued.
  await tick();
  assert.deepEqual(started.map((s) => s.url), [
    "https://a/active.m4v",
    "https://a/displacer.m3u8",
  ]);
  assert.equal(scheduler.queuedCount(1), 1);

  // Completing the displacer drains the queued item next.
  pending.get("https://a/active.m4v").reject(new Error("Probe cancelled"));
  pending.get("https://a/displacer.m3u8").resolve({ info: { title: "displacer" } });
  await Promise.all([pActive, pDisplacer]);

  assert.deepEqual(started.map((s) => s.url), [
    "https://a/active.m4v",
    "https://a/displacer.m3u8",
    "https://a/queued.m4v",
  ]);

  pending.get("https://a/queued.m4v").resolve({ info: { title: "queued" } });
  await pQueued;

  assert.deepEqual(results.map((r) => r.key), [
    "https://a/displacer.m3u8",
    "https://a/queued.m4v",
  ]);
  assert.equal(scheduler.activeCount(), 0);
  assert.equal(scheduler.queuedCount(), 0);
});


