import { test } from "node:test";
import assert from "node:assert/strict";
import { createCookieCollector, createCookieStoreCache } from "../lib/cookie-store.js";

test("createCookieStoreCache populates all tabs on first miss and serves subsequent hits from cache", async () => {
  let calls = 0;
  const cache = createCookieStoreCache({
    getAllCookieStores: async () => {
      calls++;
      return [
        { id: "0", tabIds: [1, 2, 3] },
        { id: "1", tabIds: [10, 11] },
      ];
    },
  });

  assert.equal(await cache.get(1), "0");
  assert.equal(calls, 1);

  // Subsequent lookups for the same tab and other tabs returned in the first snapshot hit cache.
  assert.equal(await cache.get(1), "0");
  assert.equal(await cache.get(2), "0");
  assert.equal(await cache.get(3), "0");
  assert.equal(await cache.get(10), "1");
  assert.equal(await cache.get(11), "1");
  assert.equal(calls, 1);
});

test("createCookieStoreCache refreshes on cache miss for newly created tabs", async () => {
  let calls = 0;
  const stores = [{ id: "0", tabIds: [1, 2] }];
  const cache = createCookieStoreCache({
    getAllCookieStores: async () => {
      calls++;
      return stores.map((s) => ({ id: s.id, tabIds: [...s.tabIds] }));
    },
  });

  assert.equal(await cache.get(1), "0");
  assert.equal(calls, 1);

  // Simulate a new tab opening in the normal store and another in an incognito store.
  stores[0].tabIds.push(3);
  stores.push({ id: "incognito-1", tabIds: [4] });

  assert.equal(await cache.get(3), "0");
  assert.equal(calls, 2);
  // Tab 4 was populated by the same refresh, so no extra IPC is needed.
  assert.equal(await cache.get(4), "incognito-1");
  assert.equal(calls, 2);
});

test("createCookieStoreCache deduplicates 4 concurrent cache misses into a single IPC", async () => {
  let calls = 0;
  let resolveStores;
  const cache = createCookieStoreCache({
    getAllCookieStores: () => {
      calls++;
      return new Promise((resolve) => {
        resolveStores = resolve;
      });
    },
  });

  const p1 = cache.get(1);
  const p2 = cache.get(2);
  const p3 = cache.get(3);
  const p4 = cache.get(4);
  assert.equal(calls, 1);

  resolveStores([
    { id: "0", tabIds: [1, 2] },
    { id: "1", tabIds: [3, 4] },
  ]);

  const results = await Promise.all([p1, p2, p3, p4]);
  assert.deepEqual(results, ["0", "0", "1", "1"]);
  assert.equal(calls, 1);
});

test("createCookieStoreCache preserves strict normal and incognito store separation", async () => {
  const cache = createCookieStoreCache({
    getAllCookieStores: async () => [
      { id: "0", tabIds: [100, 102] },
      { id: "1", tabIds: [101, 103] },
      { id: "profile-2", tabIds: [104] },
    ],
  });

  assert.equal(await cache.get(100), "0");
  assert.equal(await cache.get(101), "1");
  assert.equal(await cache.get(102), "0");
  assert.equal(await cache.get(103), "1");
  assert.equal(await cache.get(104), "profile-2");
});

test("createCookieStoreCache returns null immediately for invalid or negative tabIds without IPC", async () => {
  let calls = 0;
  const cache = createCookieStoreCache({
    getAllCookieStores: async () => {
      calls++;
      return [{ id: "0", tabIds: [0, 1] }];
    },
  });

  for (const invalid of [-1, -100, null, undefined, "1", NaN, Infinity, 1.5, {}]) {
    assert.equal(await cache.get(invalid), null, `expected null for ${String(invalid)}`);
  }
  assert.equal(calls, 0);

  // Tab ID 0 is a valid non-negative integer.
  assert.equal(await cache.get(0), "0");
  assert.equal(calls, 1);
});

test("createCookieStoreCache falls back to null on rejected or thrown getAllCookieStores without caching failure", async () => {
  let attempt = 0;
  const cache = createCookieStoreCache({
    getAllCookieStores: () => {
      attempt++;
      if (attempt === 1) return Promise.reject(new Error("cookies API unavailable"));
      if (attempt === 2) throw new Error("sync failure");
      return Promise.resolve([{ id: "0", tabIds: [7] }]);
    },
  });

  assert.equal(await cache.get(7), null);
  assert.equal(await cache.get(7), null);
  assert.equal(await cache.get(7), "0");
  assert.equal(await cache.get(7), "0");
  assert.equal(attempt, 3);
});

test("createCookieStoreCache does not cache negative lookups for unknown tabs", async () => {
  let calls = 0;
  let includeTab = false;
  const cache = createCookieStoreCache({
    getAllCookieStores: async () => {
      calls++;
      return [{ id: "0", tabIds: includeTab ? [1, 99] : [1] }];
    },
  });

  assert.equal(await cache.get(99), null);
  assert.equal(calls, 1);

  includeTab = true;
  assert.equal(await cache.get(99), "0");
  assert.equal(calls, 2);
});

test("createCookieStoreCache clear(tabId) evicts only the removed tab", async () => {
  let calls = 0;
  let storeForTab1 = "0";
  const cache = createCookieStoreCache({
    getAllCookieStores: async () => {
      calls++;
      return [
        { id: storeForTab1, tabIds: [1] },
        { id: "1", tabIds: [2] },
      ];
    },
  });

  assert.equal(await cache.get(1), "0");
  assert.equal(await cache.get(2), "1");
  assert.equal(calls, 1);

  cache.clear(1);
  storeForTab1 = "2";

  // Tab 2 remains cached.
  assert.equal(await cache.get(2), "1");
  assert.equal(calls, 1);

  // Tab 1 was evicted, so looking it up triggers a refresh.
  assert.equal(await cache.get(1), "2");
  assert.equal(calls, 2);
});

test("createCookieStoreCache prevents an in-flight refresh from re-inserting a tab closed while pending", async () => {
  let calls = 0;
  let resolveFirst;
  const cache = createCookieStoreCache({
    getAllCookieStores: () => {
      calls++;
      if (calls === 1) {
        return new Promise((resolve) => {
          resolveFirst = resolve;
        });
      }
      return Promise.resolve([{ id: "0", tabIds: [2] }]);
    },
  });

  const pClosed = cache.get(1);
  const pAlive = cache.get(2);
  assert.equal(calls, 1);

  // Tab 1 closes while getAllCookieStores() is still pending.
  cache.clear(1);

  resolveFirst([{ id: "0", tabIds: [1, 2] }]);
  const [resClosed, resAlive] = await Promise.all([pClosed, pAlive]);

  assert.equal(resClosed, null);
  assert.equal(resAlive, "0");

  // Tab 2 was populated and hits cache with no extra IPC.
  assert.equal(await cache.get(2), "0");
  assert.equal(calls, 1);

  // Tab 1 was NOT re-inserted, so looking it up again triggers a fresh IPC and returns null.
  assert.equal(await cache.get(1), null);
  assert.equal(calls, 2);
});

test("regression: getAllCookieStores runs only once for repeated and concurrent lookups on known tabs", async () => {
  let calls = 0;
  const normalTabs = Array.from({ length: 40 }, (_, i) => i + 1);
  const incognitoTabs = Array.from({ length: 10 }, (_, i) => i + 41);
  const cache = createCookieStoreCache({
    getAllCookieStores: async () => {
      calls++;
      return [
        { id: "0", tabIds: normalTabs },
        { id: "1", tabIds: incognitoTabs },
      ];
    },
  });

  // Initial concurrent burst across normal and incognito tabs.
  const burst = await Promise.all([cache.get(1), cache.get(20), cache.get(41), cache.get(50)]);
  assert.deepEqual(burst, ["0", "0", "1", "1"]);
  assert.equal(calls, 1);

  // Repeated sequential lookups across 20 requests on known tabs must never re-invoke IPC.
  for (let i = 0; i < 20; i++) {
    const tabId = (i % 50) + 1;
    const expected = tabId <= 40 ? "0" : "1";
    assert.equal(await cache.get(tabId), expected);
  }
  assert.equal(calls, 1, "getAllCookieStores must not run more than once for known tabs");
});

test("createCookieStoreCache runs one follow-up refresh when a tab opens during an in-flight refresh", async () => {
  let calls = 0;
  let resolveFirst;
  let resolveSecond;
  const cache = createCookieStoreCache({
    getAllCookieStores: () => {
      calls++;
      if (calls === 1) {
        return new Promise((resolve) => {
          resolveFirst = resolve;
        });
      }
      if (calls === 2) {
        return new Promise((resolve) => {
          resolveSecond = resolve;
        });
      }
      return Promise.resolve([
        { id: "0", tabIds: [1] },
        { id: "1", tabIds: [2, 3] },
      ]);
    },
  });

  // Tab 1 starts refresh #1.
  const pNormal = cache.get(1);
  assert.equal(calls, 1);

  // Private tabs 2 and 3 open while refresh #1 is still pending, plus an unknown tab 99.
  const pPrivateA = cache.get(2);
  const pPrivateB = cache.get(3);
  const pUnknown = cache.get(99);
  assert.equal(calls, 1);

  // Refresh #1 returns a stale snapshot that only includes tab 1.
  resolveFirst([{ id: "0", tabIds: [1] }]);
  assert.equal(await pNormal, "0");

  // All tabs missed in the stale snapshot share one follow-up refresh (#2).
  await Promise.resolve();
  assert.equal(calls, 2);
  resolveSecond([
    { id: "0", tabIds: [1] },
    { id: "1", tabIds: [2, 3] },
  ]);

  assert.equal(await pPrivateA, "1");
  assert.equal(await pPrivateB, "1");
  // Unknown tab 99 is still absent after the single follow-up pass and returns null without looping.
  assert.equal(await pUnknown, null);
  assert.equal(calls, 2);
});

test("createCookieStoreCache hasStore verifies active stores freshly and fails closed on errors", async () => {
  let stores = [
    { id: "0", tabIds: [1] },
    { id: "1", tabIds: [10] },
  ];
  let fail = false;
  let calls = 0;
  const cache = createCookieStoreCache({
    getAllCookieStores: async () => {
      calls++;
      if (fail) throw new Error("cookies API unavailable");
      return stores;
    },
  });

  assert.equal(await cache.hasStore("1"), true);
  assert.equal(await cache.hasStore("0"), true);
  assert.equal(await cache.hasStore("missing"), false);
  assert.equal(calls, 3);

  // Invalid store IDs fail closed without IPC.
  for (const invalid of [null, undefined, "", 123, {}]) {
    assert.equal(await cache.hasStore(invalid), false);
  }
  assert.equal(calls, 3);

  // When the Private window closes, store "1" disappears.
  stores = [{ id: "0", tabIds: [1] }];
  assert.equal(await cache.hasStore("1"), false);

  // API error fails closed.
  fail = true;
  assert.equal(await cache.hasStore("0"), false);
});

test("createCookieCollector falls back to the calling profile (no storeId) when no store resolves, and uses a known store otherwise", async () => {
  const getAllCalls = [];
  const cookieStoreCache = createCookieStoreCache({
    getAllCookieStores: async () => [{ id: "0", tabIds: [1] }],
  });
  const collectCookies = createCookieCollector({
    cookieStoreCache,
    getAllCookies: async (details) => {
      getAllCalls.push(details);
      return [{ name: "sid", value: "normal-secret", domain: "example.com", path: "/", secure: true }];
    },
  });

  // Unknown / closed tab, or a retry after a restart (no tab): getAll without storeId, which in
  // split incognito mode reads the calling worker's own profile (as before store ids existed).
  for (const tabId of [999, null]) {
    getAllCalls.length = 0;
    const cookies = await collectCookies({
      targetUrl: "https://example.com/video.mp4",
      pageUrl: "https://example.com/watch",
      tabId,
    });
    assert.equal(cookies.length, 1);
    assert.ok(getAllCalls.length > 0);
    for (const call of getAllCalls) assert.equal("storeId" in call, false);
  }

  // Explicit null storeId (the store lookup failed when the download started) with the tab still
  // open: the tab's store is looked up again.
  getAllCalls.length = 0;
  await collectCookies({
    targetUrl: "https://example.com/video.mp4",
    pageUrl: "https://example.com/watch",
    tabId: 1,
    cookieStoreId: null,
  });
  for (const call of getAllCalls) assert.equal(call.storeId, "0");
  getAllCalls.length = 0;

  // Known tab -> passes explicit storeId on every getAllCookies call.
  const normalCookies = await collectCookies({
    targetUrl: "https://example.com/video.mp4",
    pageUrl: "https://example.com/watch",
    tabId: 1,
  });
  assert.equal(normalCookies.length, 1);
  assert.equal(normalCookies[0].value, "normal-secret");
  assert.ok(getAllCalls.length > 0);
  for (const call of getAllCalls) {
    assert.equal(call.storeId, "0");
  }
});
