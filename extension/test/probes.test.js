import { test } from "node:test";
import assert from "node:assert/strict";
import { ProbeScheduler } from "../lib/probes.js";

function deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function item(url) {
  return { key: url, url, source: "stream", kind: "hls", pageUrl: "https://example.com" };
}

test("caps concurrent probes per tab and drains queued items", async () => {
  const started = [];
  const pending = new Map();
  const results = [];
  let nextId = 1;

  const scheduler = new ProbeScheduler({
    maxConcurrentPerTab: 2,
    runProbe: (_tabId, it, { onRequestId }) => {
      const id = nextId++;
      onRequestId(id);
      started.push(it.url);
      const d = deferred();
      pending.set(it.url, d);
      return d.promise;
    },
    cancelRequests: () => {},
    onResult: (tabId, key, result) => results.push({ tabId, key, result }),
  });

  scheduler.enqueue(1, item("https://a/1.m3u8"));
  scheduler.enqueue(1, item("https://a/2.m3u8"));
  scheduler.enqueue(1, item("https://a/3.m3u8"));
  scheduler.enqueue(1, item("https://a/4.m3u8"));

  assert.deepEqual(started, ["https://a/1.m3u8", "https://a/2.m3u8"]);
  assert.equal(scheduler.activeCount(1), 2);
  assert.equal(scheduler.queuedCount(1), 2);

  pending.get("https://a/1.m3u8").resolve({ info: { title: "1" } });
  await new Promise((r) => setTimeout(r, 0));

  assert.deepEqual(started, ["https://a/1.m3u8", "https://a/2.m3u8", "https://a/3.m3u8"]);
  assert.equal(scheduler.activeCount(1), 2);
  assert.equal(scheduler.queuedCount(1), 1);

  pending.get("https://a/2.m3u8").resolve({ info: { title: "2" } });
  pending.get("https://a/3.m3u8").resolve({ info: { title: "3" } });
  await new Promise((r) => setTimeout(r, 0));
  pending.get("https://a/4.m3u8").resolve({ info: { title: "4" } });
  await new Promise((r) => setTimeout(r, 0));

  assert.equal(scheduler.activeCount(1), 0);
  assert.equal(scheduler.queuedCount(1), 0);
  assert.equal(results.length, 4);
  assert.ok(results.every((r) => r.result.ok));
});

test("per-tab concurrency cap isolates tabs from each other", () => {
  const started = [];
  const scheduler = new ProbeScheduler({
    maxConcurrentPerTab: 1,
    runProbe: (tabId, it, { onRequestId }) => {
      onRequestId(started.length + 1);
      started.push([tabId, it.url]);
      return new Promise(() => {});
    },
    cancelRequests: () => {},
    onResult: () => {},
  });

  scheduler.enqueue(1, item("https://a/1.m3u8"));
  scheduler.enqueue(1, item("https://a/2.m3u8"));
  scheduler.enqueue(2, item("https://b/1.m3u8"));

  assert.deepEqual(started, [[1, "https://a/1.m3u8"], [2, "https://b/1.m3u8"]]);
});

test("cancelTab drops queued probes, cancels active request IDs, and ignores late replies", async () => {
  const pending = new Map();
  const cancelled = [];
  const results = [];
  let nextId = 10;

  const scheduler = new ProbeScheduler({
    maxConcurrentPerTab: 2,
    runProbe: (_tabId, it, { onRequestId }) => {
      const id = nextId++;
      onRequestId(id);
      const d = deferred();
      pending.set(it.url, d);
      return d.promise;
    },
    cancelRequests: (ids) => cancelled.push(...ids),
    onResult: (tabId, key, result) => results.push({ tabId, key, result }),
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
  await new Promise((r) => setTimeout(r, 0));

  assert.equal(results.length, 0);
  assert.equal(pending.has("https://a/3.m3u8"), false);
});

test("cancelTab during async cookie collection prevents helper dispatch", async () => {
  const cookieStep = deferred();
  let dispatched = 0;

  const scheduler = new ProbeScheduler({
    maxConcurrentPerTab: 2,
    runProbe: async (_tabId, _it, { isCancelled, onRequestId }) => {
      await cookieStep.promise;
      if (isCancelled()) return null;
      onRequestId(1);
      dispatched++;
      return { info: { title: "ok" } };
    },
    cancelRequests: () => {},
    onResult: () => {},
  });

  scheduler.enqueue(3, item("https://a/1.m3u8"));
  scheduler.cancelTab(3);
  cookieStep.resolve();
  await new Promise((r) => setTimeout(r, 0));

  assert.equal(dispatched, 0);
});

test("manual priority reprobe bypasses per-tab concurrency cap", () => {
  const started = [];
  const scheduler = new ProbeScheduler({
    maxConcurrentPerTab: 2,
    runProbe: (_tabId, it, { priority, onRequestId }) => {
      onRequestId(started.length + 1);
      started.push({ url: it.url, priority });
      return new Promise(() => {});
    },
    cancelRequests: () => {},
    onResult: () => {},
  });

  scheduler.enqueue(1, item("https://a/1.m3u8"));
  scheduler.enqueue(1, item("https://a/2.m3u8"));
  scheduler.enqueue(1, item("https://a/3.m3u8")); // queued
  assert.equal(started.length, 2);

  // Manual reprobe of queued item starts immediately with priority: true.
  scheduler.enqueue(1, item("https://a/3.m3u8"), { priority: true });
  assert.deepEqual(started, [
    { url: "https://a/1.m3u8", priority: false },
    { url: "https://a/2.m3u8", priority: false },
    { url: "https://a/3.m3u8", priority: true },
  ]);
  assert.equal(scheduler.queuedCount(1), 0);
});
