import { test } from "node:test";
import assert from "node:assert/strict";
import { performance } from "node:perf_hooks";
import { MAX_STREAMS_PER_TAB, TabStore, visibleItems } from "../lib/tabs.js";

const PAGE = "https://bitfan.net/live/1";
const MASTER = "https://cdn.bitfan.net/live/master.m3u8";
const MEDIA = "https://cdn.bitfan.net/live/720.m3u8";

function info(extra = {}) {
  return { isPlaylist: false, title: "T", thumbnail: null, duration: null, extractor: "Generic", live: false,
    drm: false, heights: [720], childUrls: [], useCookies: false, ...extra };
}

function stream(store, url, tabId = 1) {
  return store.addStream(tabId, { kind: "hls", url, size: null, headers: { Referer: PAGE }, pageUrl: PAGE });
}

test("new stream item shape", () => {
  const item = stream(new TabStore(), MASTER);
  assert.equal(item.key, MASTER);
  assert.equal(item.source, "stream");
  assert.equal(item.kind, "hls");
  assert.equal(item.status, "probing");
  assert.deepEqual(item.headers, { Referer: PAGE });
});

test("duplicate stream ignored", () => {
  const store = new TabStore();
  stream(store, MASTER);
  assert.equal(stream(store, MASTER), null);
  assert.equal(store.items(1).length, 1);
});

test("site hides streams", () => {
  const store = new TabStore();
  stream(store, MASTER);
  store.addSite(1, { url: "https://vimeo.com/1", pageUrl: "https://vimeo.com/1", referer: null, extractor: "Vimeo" });
  assert.deepEqual(store.items(1).map((i) => i.source), ["site"]);
});

test("master hides its media playlists", () => {
  const store = new TabStore();
  stream(store, MASTER);
  stream(store, MEDIA);
  store.setProbe(1, MASTER, { ok: true, info: info({ childUrls: [MEDIA] }) });
  assert.deepEqual(store.items(1).map((i) => i.url), [MASTER]);
});

test("media playlist alone stays visible even though it lists itself", () => {
  const store = new TabStore();
  stream(store, MEDIA);
  store.setProbe(1, MEDIA, { ok: true, info: info({ childUrls: [MEDIA] }) });
  assert.deepEqual(store.items(1).map((i) => i.url), [MEDIA]);
});

test("site title uses provided tab title during probing and updates from probe", () => {
  const store = new TabStore();
  const url = "https://vimeo.com/1";
  assert.equal(
    store.addSite(1, { url, pageUrl: url, referer: null, extractor: "Vimeo", title: "  Vimeo Clip — Vimeo  " }).title,
    "Vimeo Clip — Vimeo",
  );
  store.setProbe(1, url, { ok: true, info: info({ title: "My clip", thumbnail: "https://i/t.jpg" }) });
  assert.equal(store.get(1, url).title, "My clip");
  assert.equal(store.get(1, url).thumbnail, "https://i/t.jpg");
  assert.equal(store.get(1, url).status, "ready");
});

test("site title falls back to hostname when tab title is missing or whitespace, and raw url if unparseable", () => {
  const store = new TabStore();
  const vimeoUrl = "https://vimeo.com/1";
  const youtubeUrl = "https://www.youtube.com/watch?v=abc";
  const invalidUrl = "not-a-valid-url";

  assert.equal(
    store.addSite(1, { url: vimeoUrl, pageUrl: vimeoUrl, referer: null, extractor: "Vimeo" }).title,
    "vimeo.com",
  );
  assert.equal(
    store.addSite(1, { url: youtubeUrl, pageUrl: youtubeUrl, referer: null, extractor: "Youtube", title: "   " }).title,
    "www.youtube.com",
  );
  assert.equal(
    store.addSite(1, { url: invalidUrl, pageUrl: invalidUrl, referer: null, extractor: "Generic", title: "" }).title,
    invalidUrl,
  );
});

test("setProbe preserves initial site title when probe returns an empty title", () => {
  const store = new TabStore();
  const withTitleUrl = "https://vimeo.com/1";
  const hostnameOnlyUrl = "https://vimeo.com/2";

  store.addSite(1, { url: withTitleUrl, pageUrl: withTitleUrl, referer: null, extractor: "Vimeo", title: "Tab Title" });
  store.setProbe(1, withTitleUrl, { ok: true, info: info({ title: "" }) });
  assert.equal(store.get(1, withTitleUrl).title, "Tab Title");

  store.addSite(1, { url: hostnameOnlyUrl, pageUrl: hostnameOnlyUrl, referer: null, extractor: "Vimeo" });
  store.setProbe(1, hostnameOnlyUrl, { ok: true, info: info({ title: "   " }) });
  assert.equal(store.get(1, hostnameOnlyUrl).title, "vimeo.com");
});

test("playlist probe removes item", () => {
  const store = new TabStore();
  const url = "https://www.youtube.com/@x/videos";
  store.addSite(1, { url, pageUrl: url, referer: null, extractor: "YoutubeTab" });
  store.setProbe(1, url, { ok: true, info: info({ isPlaylist: true }) });
  assert.equal(store.items(1).length, 0);
});

test("failed probe keeps error and drm", () => {
  const store = new TabStore();
  stream(store, MASTER);
  store.setProbe(1, MASTER, { ok: false, error: "DRM protected", drm: true });
  const item = store.get(1, MASTER);
  assert.equal(item.status, "failed");
  assert.equal(item.error, "DRM protected");
  assert.equal(item.drm, true);
  store.setProbing(1, MASTER);
  assert.equal(store.get(1, MASTER).status, "probing");
});

test("resetSite keeps streams", () => {
  const store = new TabStore();
  stream(store, MASTER);
  store.addSite(1, { url: "https://www.youtube.com/watch?v=a", pageUrl: "x", referer: null, extractor: "Youtube" });
  store.resetSite(1);
  assert.deepEqual(store.items(1).map((i) => i.url), [MASTER]);
  store.reset(1);
  assert.equal(store.items(1).length, 0);
});

test("tabs isolated", () => {
  const store = new TabStore();
  stream(store, MASTER, 1);
  assert.equal(store.items(2).length, 0);
  assert.equal(stream(store, MASTER, 2).key, MASTER);
  store.removeTab(1);
  assert.equal(store.items(1).length, 0);
  assert.equal(store.items(2).length, 1);
});

test("a stream keeps the title it was found with, even after an SPA navigation", () => {
  const store = new TabStore();
  store.addStream(1, { kind: "hls", url: MASTER, size: null, headers: {}, pageUrl: PAGE, title: "Archive A" });
  store.resetSite(1);
  store.addStream(1, { kind: "hls", url: "https://cdn/b.m3u8", size: null, headers: {}, pageUrl: PAGE, title: "Archive B" });
  assert.deepEqual(store.items(1).map((i) => i.title), ["Archive A", "Archive B"]);
});

test("setItemMeta changes only that item", () => {
  const store = new TabStore();
  stream(store, MASTER);
  stream(store, MEDIA);
  store.setItemMeta(1, MEDIA, { thumbnail: "https://bitfan.net/og.jpg" });
  assert.equal(store.get(1, MASTER).thumbnail, null);
  assert.equal(store.get(1, MEDIA).thumbnail, "https://bitfan.net/og.jpg");
});

test("onChange fires with tabId", () => {
  const store = new TabStore();
  const changed = [];
  store.onChange((tabId) => changed.push(tabId));
  stream(store, MASTER, 7);
  store.setProbe(7, MASTER, { ok: true, info: info() });
  store.reset(7);
  assert.deepEqual(changed, [7, 7, 7]);
});

test("stream cap limits tracked streams per tab without blocking sites or other tabs", () => {
  const store = new TabStore({ maxStreams: 3 });
  assert.ok(stream(store, "https://cdn/1.m3u8", 1));
  assert.ok(stream(store, "https://cdn/2.m3u8", 1));
  assert.ok(stream(store, "https://cdn/3.m3u8", 1));
  assert.equal(stream(store, "https://cdn/4.m3u8", 1), null);
  assert.equal(store.items(1).length, 3);

  // Other tabs still have their own budget.
  assert.ok(stream(store, "https://cdn/4.m3u8", 2));
  assert.equal(store.items(2).length, 1);

  // Site items are not blocked by stream spam.
  const site = store.addSite(1, { url: "https://vimeo.com/1", pageUrl: "https://vimeo.com/1", referer: null, extractor: "Vimeo" });
  assert.ok(site);

  // Reset restores stream capacity for the tab.
  store.reset(1);
  assert.ok(stream(store, "https://cdn/5.m3u8", 1));
});

test("default stream cap accommodates master playlist with child streams", () => {
  const store = new TabStore();
  assert.ok(MAX_STREAMS_PER_TAB >= 10);
  for (let i = 0; i < MAX_STREAMS_PER_TAB; i++) {
    assert.ok(stream(store, `https://cdn/stream-${i}.m3u8`, 1));
  }
  assert.equal(stream(store, "https://cdn/overflow.m3u8", 1), null);
});

test("hasSite reports whether a tab has a site item", () => {
  const store = new TabStore();
  assert.equal(store.hasSite(1), false);
  stream(store, MASTER, 1);
  assert.equal(store.hasSite(1), false);
  store.addSite(1, { url: "https://vimeo.com/1", pageUrl: "https://vimeo.com/1", referer: null, extractor: "Vimeo" });
  assert.equal(store.hasSite(1), true);
  assert.equal(store.hasSite(2), false);
  store.resetSite(1);
  assert.equal(store.hasSite(1), false);
});

test("takeDeferredVisibleStreams claims visible deferred streams once and respects site visibility", () => {
  const store = new TabStore();
  const siteUrl = "https://www.youtube.com/@x/videos";
  store.addSite(1, { url: siteUrl, pageUrl: siteUrl, referer: null, extractor: "YoutubeTab" });
  const s1 = stream(store, MASTER, 1);
  const s2 = stream(store, MEDIA, 1);
  store.setDeferred(1, s1.key, true);
  store.setDeferred(1, s2.key, true);

  // Hidden behind site item: nothing claimed, deferred flags preserved.
  assert.deepEqual(store.takeDeferredVisibleStreams(1), []);
  assert.equal(store.get(1, MASTER).deferred, true);
  assert.equal(store.get(1, MEDIA).deferred, true);

  // Playlist probe removes site item -> streams become visible and claimable once.
  store.setProbe(1, siteUrl, { ok: true, info: info({ isPlaylist: true }) });
  const claimed = store.takeDeferredVisibleStreams(1);
  assert.deepEqual(claimed.map((i) => i.url), [MASTER, MEDIA]);
  assert.equal(store.get(1, MASTER).deferred, false);
  assert.equal(store.get(1, MEDIA).deferred, false);

  // Second call returns empty (no duplicate probes).
  assert.deepEqual(store.takeDeferredVisibleStreams(1), []);
});

test("visibleItems keeps media playlist with duplicate self-references in childUrls", () => {
  const media = { source: "stream", url: MEDIA, info: info({ childUrls: [MEDIA, MEDIA] }) };
  assert.deepEqual(visibleItems([media]).map((i) => i.url), [MEDIA]);
});

test("visibleItems hides self-referencing media playlist when also listed by a master regardless of order", () => {
  const master = { source: "stream", url: MASTER, info: info({ childUrls: [MEDIA] }) };
  const media = { source: "stream", url: MEDIA, info: info({ childUrls: [MEDIA] }) };
  assert.deepEqual(visibleItems([media, master]).map((i) => i.url), [MASTER]);
  assert.deepEqual(visibleItems([master, media]).map((i) => i.url), [MASTER]);
});

test("visibleItems hides child URL referenced by multiple masters while keeping both masters", () => {
  const masterA = { source: "stream", url: "https://cdn.bitfan.net/live/master-a.m3u8", info: info({ childUrls: [MEDIA] }) };
  const masterB = { source: "stream", url: "https://cdn.bitfan.net/live/master-b.m3u8", info: info({ childUrls: [MEDIA] }) };
  const media = { source: "stream", url: MEDIA, info: info({ childUrls: [] }) };
  assert.deepEqual(
    visibleItems([masterA, media, masterB]).map((i) => i.url),
    [masterA.url, masterB.url],
  );
});

test("visibleItems handles missing/null info, empty childUrls, unknown sources, and preserves insertion order", () => {
  const items = [
    { source: "stream", url: "https://cdn/1.m3u8", info: null },
    { source: "unknown", url: "https://cdn/ignored.m3u8", info: { childUrls: ["https://cdn/2.m3u8"] } },
    { source: "stream", url: "https://cdn/2.m3u8" },
    { source: "stream", url: "https://cdn/3.m3u8", info: {} },
    { source: "stream", url: "https://cdn/4.m3u8", info: { childUrls: [] } },
  ];
  assert.deepEqual(
    visibleItems(items).map((i) => i.url),
    ["https://cdn/1.m3u8", "https://cdn/3.m3u8", "https://cdn/4.m3u8"],
  );
});

test("visibleItems scales near-linearly on large stream lists", () => {
  function makeDataset(n) {
    const masterCount = Math.floor(n / 4);
    const childCount = masterCount * 2;
    const standaloneCount = n - masterCount - childCount;
    const items = [];
    for (let i = 0; i < masterCount; i++) {
      const childUrls = [];
      for (let j = 0; j < 10; j++) {
        childUrls.push(`https://cdn.example.com/media-${(i * 2 + j) % childCount}.m3u8`);
      }
      items.push({ source: "stream", url: `https://cdn.example.com/master-${i}.m3u8`, info: { childUrls } });
    }
    for (let i = 0; i < childCount; i++) {
      const url = `https://cdn.example.com/media-${i}.m3u8`;
      items.push({ source: "stream", url, info: { childUrls: [url] } });
    }
    for (let i = 0; i < standaloneCount; i++) {
      items.push({ source: "stream", url: `https://cdn.example.com/standalone-${i}.m3u8`, info: { childUrls: [] } });
    }
    return items;
  }

  function medianMs(items, runs = 15) {
    let result;
    for (let i = 0; i < 5; i++) result = visibleItems(items);
    const times = [];
    for (let i = 0; i < runs; i++) {
      const start = performance.now();
      result = visibleItems(items);
      times.push(performance.now() - start);
    }
    times.sort((a, b) => a - b);
    return { visibleCount: result.length, median: times[Math.floor(times.length / 2)] };
  }

  const small = medianMs(makeDataset(50));
  const large = medianMs(makeDataset(1000));

  assert.equal(small.visibleCount, 26);
  assert.equal(large.visibleCount, 500);
  // Linear O(N + C) takes well under 5 ms for 1000 streams (~0.3 ms typical) vs ~14-18 ms quadratic.
  assert.ok(large.median < 5, `expected N=1000 median < 5ms, got ${large.median.toFixed(3)}ms`);
  // Ratio of N=1000 to N=50 should be near-linear (~20x), well below quadratic (>100x).
  const ratio = large.median / Math.max(small.median, 0.001);
  assert.ok(ratio < 60, `expected near-linear scaling ratio < 60x, got ${ratio.toFixed(1)}x`);
});

test("reset skips onChange on unknown or already-cleared tabs and fires once when clearing items", () => {
  const store = new TabStore();
  const changed = [];
  store.onChange((tabId) => changed.push(tabId));

  store.reset(1);
  store.reset(99);
  assert.deepEqual(changed, []);

  stream(store, MASTER, 1);
  changed.length = 0;

  store.reset(1);
  store.reset(1);
  assert.deepEqual(changed, [1]);
  assert.equal(store.items(1).length, 0);
});

test("resetSite skips onChange when no site item is removed and cleans up empty tab entries", () => {
  const store = new TabStore();
  const changed = [];
  store.onChange((tabId) => changed.push(tabId));

  // Unknown tab: no-op.
  store.resetSite(1);
  assert.deepEqual(changed, []);

  // Stream-only tab: no site items removed -> no-op.
  stream(store, MASTER, 1);
  changed.length = 0;
  store.resetSite(1);
  assert.deepEqual(changed, []);
  assert.equal(store.items(1).length, 1);

  // Site-only tab: removes site, deletes empty entry, fires once; subsequent reset is a no-op.
  store.addSite(2, { url: "https://vimeo.com/1", pageUrl: "https://vimeo.com/1", referer: null, extractor: "Vimeo" });
  changed.length = 0;
  store.resetSite(2);
  assert.deepEqual(changed, [2]);
  assert.equal(store._tabs.has(2), false);
  store.reset(2);
  assert.deepEqual(changed, [2]);
});

test("streams hidden behind a site match skip onChange on add, setProbe, setItemMeta, and setProbing", () => {
  const store = new TabStore();
  const changed = [];
  store.onChange((tabId) => changed.push(tabId));

  store.addSite(1, { url: "https://vimeo.com/1", pageUrl: "https://vimeo.com/1", referer: null, extractor: "Vimeo" });
  assert.deepEqual(changed, [1]);
  changed.length = 0;

  stream(store, MASTER, 1);
  store.setItemMeta(1, MASTER, { thumbnail: "https://cdn/thumb.jpg" });
  store.setProbe(1, MASTER, { ok: false, error: "timeout", drm: false });
  store.setProbing(1, MASTER);
  store.setProbe(1, MASTER, { ok: true, info: info() });

  assert.deepEqual(changed, []);
  assert.equal(store.get(1, MASTER).thumbnail, "https://cdn/thumb.jpg");
  assert.equal(store.get(1, MASTER).status, "ready");
});

test("setItemMeta skips onChange when thumbnail is unchanged", () => {
  const store = new TabStore();
  const changed = [];
  store.onChange((tabId) => changed.push(tabId));

  stream(store, MASTER, 1);
  changed.length = 0;

  // Initial thumbnail is null: null/empty/undefined are no-ops.
  store.setItemMeta(1, MASTER, { thumbnail: null });
  store.setItemMeta(1, MASTER, { thumbnail: "" });
  store.setItemMeta(1, MASTER, { thumbnail: undefined });
  assert.deepEqual(changed, []);

  // Changing to a real URL fires once; repeating the same URL is a no-op.
  store.setItemMeta(1, MASTER, { thumbnail: "https://cdn/thumb.jpg" });
  store.setItemMeta(1, MASTER, { thumbnail: "https://cdn/thumb.jpg" });
  assert.deepEqual(changed, [1]);

  // Clearing back to null fires once.
  store.setItemMeta(1, MASTER, { thumbnail: null });
  assert.deepEqual(changed, [1, 1]);
});

test("setProbing skips onChange when status, error, drm, and deferred already match", () => {
  const store = new TabStore();
  const changed = [];
  store.onChange((tabId) => changed.push(tabId));

  stream(store, MASTER, 1);
  changed.length = 0;

  // Fresh stream is already probing/null/false/false.
  store.setProbing(1, MASTER);
  assert.deepEqual(changed, []);

  // Deferred stream transitions deferred -> false and fires once.
  store.setDeferred(1, MASTER, true);
  store.setProbing(1, MASTER);
  assert.deepEqual(changed, [1]);
  assert.equal(store.get(1, MASTER).deferred, false);

  // Failed stream transitions to probing once, then second call is a no-op.
  store.setProbe(1, MASTER, { ok: false, error: "boom", drm: true });
  changed.length = 0;
  store.setProbing(1, MASTER);
  store.setProbing(1, MASTER);
  assert.deepEqual(changed, [1]);
});

test("playlist setProbe deletes empty tab entry and still emits onChange", () => {
  const store = new TabStore();
  const changed = [];
  store.onChange((tabId) => changed.push(tabId));

  const url = "https://www.youtube.com/@x/videos";
  store.addSite(1, { url, pageUrl: url, referer: null, extractor: "YoutubeTab" });
  changed.length = 0;

  store.setProbe(1, url, { ok: true, info: info({ isPlaylist: true }) });
  assert.deepEqual(changed, [1]);
  assert.equal(store._tabs.has(1), false);
  assert.equal(store.items(1).length, 0);

  // Subsequent reset is a no-op because empty entry was removed.
  store.reset(1);
  assert.deepEqual(changed, [1]);
});

test("batch coalesces notifications per tab, supports nesting, and recovers on exception", () => {
  const store = new TabStore();
  const changed = [];
  store.onChange((tabId) => changed.push(tabId));

  const ret = store.batch(() => {
    stream(store, "https://cdn/1.m3u8", 1);
    stream(store, "https://cdn/2.m3u8", 1);
    store.batch(() => {
      stream(store, "https://cdn/3.m3u8", 2);
      stream(store, "https://cdn/4.m3u8", 1);
      assert.deepEqual(changed, []);
    });
    assert.deepEqual(changed, []);
    return "done";
  });
  assert.equal(ret, "done");
  assert.deepEqual(changed, [1, 2]);

  // Exception inside batch still flushes prior mutations and does not wedge future notifications.
  changed.length = 0;
  assert.throws(() => {
    store.batch(() => {
      stream(store, "https://cdn/5.m3u8", 3);
      throw new Error("boom");
    });
  }, /boom/);
  assert.deepEqual(changed, [3]);

  stream(store, "https://cdn/6.m3u8", 3);
  assert.deepEqual(changed, [3, 3]);
});

test("canAddStream checks unknown tabs, duplicate keys, site collisions, cap with site items, isolation, and lifecycle methods", () => {
  const store = new TabStore();
  const siteUrl = "https://vimeo.com/1";

  // Unknown tab allows streams.
  assert.equal(store.canAddStream(1, MASTER), true);

  // Duplicate stream URL is rejected; distinct stream URL is allowed.
  assert.ok(stream(store, MASTER, 1));
  assert.equal(store.canAddStream(1, MASTER), false);
  assert.equal(store.canAddStream(1, MEDIA), true);

  // URL matching an existing site key is rejected, and site items do not consume stream capacity.
  assert.ok(store.addSite(1, { url: siteUrl, pageUrl: siteUrl, referer: null, extractor: "Vimeo" }));
  assert.equal(store.canAddStream(1, siteUrl), false);
  assert.equal(store.canAddStream(1, MEDIA), true);

  // Fill up to MAX_STREAMS_PER_TAB (1 stream already added, add MAX_STREAMS_PER_TAB - 1 more).
  for (let i = 1; i < MAX_STREAMS_PER_TAB; i++) {
    const url = `https://cdn.bitfan.net/live/stream-${i}.m3u8`;
    assert.equal(store.canAddStream(1, url), true);
    assert.ok(stream(store, url, 1));
  }

  // At MAX_STREAMS_PER_TAB with a site item present, new streams are rejected on tab 1.
  assert.equal(store.canAddStream(1, "https://cdn.bitfan.net/live/overflow.m3u8"), false);
  assert.equal(stream(store, "https://cdn.bitfan.net/live/overflow.m3u8", 1), null);

  // Per-tab isolation: tab 2 still accepts the same URLs and has its own budget.
  assert.equal(store.canAddStream(2, MASTER), true);
  assert.equal(store.canAddStream(2, "https://cdn.bitfan.net/live/overflow.m3u8"), true);
  assert.ok(stream(store, MASTER, 2));
  assert.equal(store.canAddStream(2, MASTER), false);

  // resetSite removes the site key without freeing stream capacity on tab 1.
  store.resetSite(1);
  assert.equal(store.canAddStream(1, "https://cdn.bitfan.net/live/overflow.m3u8"), false);
  // On a tab below cap, resetSite allows a URL that previously collided with a site key.
  assert.ok(store.addSite(2, { url: siteUrl, pageUrl: siteUrl, referer: null, extractor: "Vimeo" }));
  assert.equal(store.canAddStream(2, siteUrl), false);
  store.resetSite(2);
  assert.equal(store.canAddStream(2, siteUrl), true);
  assert.equal(store.canAddStream(2, MASTER), false);

  // reset restores stream capacity and clears duplicate keys on tab 1.
  store.reset(1);
  assert.equal(store.canAddStream(1, MASTER), true);
  assert.equal(store.canAddStream(1, "https://cdn.bitfan.net/live/overflow.m3u8"), true);

  // removeTab restores capacity and clears duplicate keys on tab 2.
  store.removeTab(2);
  assert.equal(store.canAddStream(2, MASTER), true);
});

test("stream cap evicts oldest hidden child streams before failed streams and stops when only active streams remain", () => {
  const store = new TabStore({ maxStreams: 4 });
  const failed1 = "https://cdn/failed-1.m3u8";
  const child1 = "https://cdn/child-1.m3u8";
  const master = "https://cdn/master.m3u8";
  const child2 = "https://cdn/child-2.m3u8";

  assert.ok(stream(store, failed1, 1));
  assert.ok(stream(store, child1, 1));
  assert.ok(stream(store, master, 1));
  assert.ok(stream(store, child2, 1));

  store.setProbe(1, failed1, { ok: false, error: "403", drm: false });
  store.setProbe(1, master, { ok: true, info: info({ childUrls: [child1, child2] }) });
  store.setProbe(1, child1, { ok: true, info: info() });
  store.setProbe(1, child2, { ok: true, info: info() });

  // Duplicates are still rejected without evicting anything.
  assert.equal(store.canAddStream(1, failed1, "hls"), false);
  assert.equal(stream(store, failed1, 1), null);
  assert.ok(store.get(1, child1));

  // First new stream evicts the oldest hidden child (child1), not the older failed stream (failed1).
  const next1 = "https://cdn/new-1.m3u8";
  assert.equal(store.canAddStream(1, next1, "hls"), true);
  assert.ok(stream(store, next1, 1));
  assert.equal(store.get(1, child1), undefined);
  assert.ok(store.get(1, failed1));
  assert.ok(store.get(1, child2));

  // Second new stream evicts the remaining hidden child (child2).
  const next2 = "https://cdn/new-2.m3u8";
  assert.equal(store.canAddStream(1, next2, "hls"), true);
  assert.ok(stream(store, next2, 1));
  assert.equal(store.get(1, child2), undefined);
  assert.ok(store.get(1, failed1));

  // Third new stream evicts the oldest failed stream (failed1).
  const next3 = "https://cdn/new-3.m3u8";
  assert.equal(store.canAddStream(1, next3, "hls"), true);
  assert.ok(stream(store, next3, 1));
  assert.equal(store.get(1, failed1), undefined);

  // All 4 slots are now active (ready master + 3 probing streams): cap blocks further additions.
  const overflow = "https://cdn/overflow.m3u8";
  assert.equal(store.canAddStream(1, overflow, "hls"), false);
  assert.equal(stream(store, overflow, 1), null);
  assert.deepEqual(
    store.items(1).map((i) => i.url),
    [master, next1, next2, next3],
  );
});

test("stream cap evicts oldest failed stream at default MAX_STREAMS_PER_TAB and never evicts self-referencing streams or failed sites", () => {
  const store = new TabStore();
  const siteUrl = "https://vimeo.com/1";
  store.addSite(1, { url: siteUrl, pageUrl: siteUrl, referer: null, extractor: "Vimeo" });
  store.setProbe(1, siteUrl, { ok: false, error: "unavailable", drm: false });

  for (let i = 0; i < MAX_STREAMS_PER_TAB; i++) {
    const url = `https://cdn/stream-${i}.m3u8`;
    assert.ok(stream(store, url, 1));
    // Self-referencing standalone media playlist is not hidden by another master.
    store.setProbe(1, url, { ok: true, info: info({ childUrls: [url] }) });
  }

  // No hidden child or failed stream exists (failed site item is never evicted).
  assert.equal(store.canAddStream(1, "https://cdn/new-a.m3u8", "hls"), false);
  assert.equal(stream(store, "https://cdn/new-a.m3u8", 1), null);
  assert.ok(store.get(1, siteUrl));

  // Mark two streams as failed; eviction should remove the older one first.
  store.setProbe(1, "https://cdn/stream-5.m3u8", { ok: false, error: "404", drm: false });
  store.setProbe(1, "https://cdn/stream-2.m3u8", { ok: false, error: "404", drm: false });

  assert.equal(store.canAddStream(1, "https://cdn/new-a.m3u8", "hls"), true);
  assert.ok(stream(store, "https://cdn/new-a.m3u8", 1));
  assert.equal(store.get(1, "https://cdn/stream-2.m3u8"), undefined);
  assert.ok(store.get(1, "https://cdn/stream-5.m3u8"));

  assert.equal(store.canAddStream(1, "https://cdn/new-b.m3u8", "hls"), true);
  assert.ok(stream(store, "https://cdn/new-b.m3u8", 1));
  assert.equal(store.get(1, "https://cdn/stream-5.m3u8"), undefined);

  // Now all MAX_STREAMS_PER_TAB streams are active again.
  assert.equal(store.canAddStream(1, "https://cdn/new-c.m3u8", "hls"), false);
  assert.equal(stream(store, "https://cdn/new-c.m3u8", 1), null);
  assert.ok(store.get(1, siteUrl));
});

test("non-DRM failed site falls back to deduplicated streams while preserving master-playlist hiding", () => {
  const store = new TabStore();
  const siteUrl = "https://vimeo.com/1";
  store.addSite(1, { url: siteUrl, pageUrl: siteUrl, referer: null, extractor: "Vimeo" });
  stream(store, MASTER, 1);
  stream(store, MEDIA, 1);
  store.setProbe(1, MASTER, { ok: true, info: info({ childUrls: [MEDIA] }) });

  assert.equal(store.hasSite(1), true);
  assert.deepEqual(store.items(1).map((i) => i.url), [siteUrl]);

  store.setProbe(1, siteUrl, { ok: false, error: "Extractor failed", drm: false });
  assert.equal(store.hasSite(1), false);
  assert.deepEqual(store.items(1).map((i) => i.url), [MASTER]);
});

test("non-DRM failed site stays visible when zero streams exist and switches when a stream arrives", () => {
  const store = new TabStore();
  const siteUrl = "https://vimeo.com/1";
  const changed = [];
  store.onChange((tabId) => changed.push(tabId));

  store.addSite(1, { url: siteUrl, pageUrl: siteUrl, referer: null, extractor: "Vimeo" });
  store.setProbe(1, siteUrl, { ok: false, error: "Unsupported", drm: false });
  assert.equal(store.hasSite(1), false);
  assert.deepEqual(store.items(1).map((i) => [i.url, i.status, i.error, i.drm]), [
    [siteUrl, "failed", "Unsupported", false],
  ]);

  changed.length = 0;
  stream(store, MASTER, 1);
  assert.deepEqual(changed, [1]);
  assert.deepEqual(store.items(1).map((i) => i.url), [MASTER]);

  // Subsequent stream updates continue emitting onChange once site has failed non-DRM.
  changed.length = 0;
  store.setItemMeta(1, MASTER, { thumbnail: "https://cdn/thumb.jpg" });
  store.setProbe(1, MASTER, { ok: false, error: "timeout", drm: false });
  store.setProbing(1, MASTER);
  store.setProbe(1, MASTER, { ok: true, info: info() });
  assert.deepEqual(changed, [1, 1, 1, 1]);
});

test("DRM site failure keeps site visible, suppresses streams, and skips stream onChange", () => {
  const store = new TabStore();
  const siteUrl = "https://vimeo.com/drm";
  const changed = [];
  store.onChange((tabId) => changed.push(tabId));

  store.addSite(1, { url: siteUrl, pageUrl: siteUrl, referer: null, extractor: "Vimeo" });
  stream(store, MASTER, 1);
  store.setDeferred(1, MASTER, true);
  store.setProbe(1, siteUrl, { ok: false, error: "DRM protected", drm: true });

  assert.equal(store.hasSite(1), true);
  assert.deepEqual(store.items(1).map((i) => [i.url, i.drm]), [[siteUrl, true]]);
  assert.deepEqual(store.takeDeferredVisibleStreams(1), []);

  changed.length = 0;
  stream(store, MEDIA, 1);
  store.setItemMeta(1, MEDIA, { thumbnail: "https://cdn/thumb.jpg" });
  assert.deepEqual(changed, []);

  // Ready site with info.drm: true also suppresses streams.
  const readyDrmUrl = "https://vimeo.com/ready-drm";
  store.addSite(2, { url: readyDrmUrl, pageUrl: readyDrmUrl, referer: null, extractor: "Vimeo" });
  stream(store, MASTER, 2);
  store.setProbe(2, readyDrmUrl, { ok: true, info: info({ drm: true }) });
  assert.equal(store.hasSite(2), true);
  assert.deepEqual(store.items(2).map((i) => i.url), [readyDrmUrl]);

  // Direct visibleItems check for info.drm: true even on a failed site item.
  const failedWithInfoDrm = { source: "site", url: siteUrl, status: "failed", drm: false, info: { drm: true } };
  const s = { source: "stream", url: MASTER, info: null };
  assert.deepEqual(visibleItems([failedWithInfoDrm, s]).map((i) => i.url), [siteUrl]);
});

test("multi-site tab falls back to streams only after every site item fails non-DRM", () => {
  const store = new TabStore();
  const siteA = "https://vimeo.com/a";
  const siteB = "https://vimeo.com/b";

  // Tab 1: one non-DRM failed site + one probing/ready site -> stays on sites.
  store.addSite(1, { url: siteA, pageUrl: siteA, referer: null, extractor: "Vimeo" });
  store.addSite(1, { url: siteB, pageUrl: siteB, referer: null, extractor: "Vimeo" });
  stream(store, MASTER, 1);
  store.setDeferred(1, MASTER, true);

  store.setProbe(1, siteA, { ok: false, error: "failed", drm: false });
  assert.equal(store.hasSite(1), true);
  assert.deepEqual(store.items(1).map((i) => i.url), [siteA, siteB]);
  assert.deepEqual(store.takeDeferredVisibleStreams(1), []);

  store.setProbe(1, siteB, { ok: true, info: info() });
  assert.equal(store.hasSite(1), true);
  assert.deepEqual(store.items(1).map((i) => i.url), [siteA, siteB]);

  // Tab 2: both sites fail non-DRM -> falls back to streams and claims deferred stream once.
  store.addSite(2, { url: siteA, pageUrl: siteA, referer: null, extractor: "Vimeo" });
  store.addSite(2, { url: siteB, pageUrl: siteB, referer: null, extractor: "Vimeo" });
  stream(store, MASTER, 2);
  store.setDeferred(2, MASTER, true);
  store.setProbe(2, siteA, { ok: false, error: "failed", drm: false });
  store.setProbe(2, siteB, { ok: false, error: "failed", drm: false });
  assert.equal(store.hasSite(2), false);
  assert.deepEqual(store.items(2).map((i) => i.url), [MASTER]);
  assert.deepEqual(store.takeDeferredVisibleStreams(2).map((i) => i.url), [MASTER]);
  assert.deepEqual(store.takeDeferredVisibleStreams(2), []);

  // Tab 3: one non-DRM failure + one DRM failure -> stays on sites.
  store.addSite(3, { url: siteA, pageUrl: siteA, referer: null, extractor: "Vimeo" });
  store.addSite(3, { url: siteB, pageUrl: siteB, referer: null, extractor: "Vimeo" });
  stream(store, MASTER, 3);
  store.setProbe(3, siteA, { ok: false, error: "failed", drm: false });
  store.setProbe(3, siteB, { ok: false, error: "DRM protected", drm: true });
  assert.equal(store.hasSite(3), true);
  assert.deepEqual(store.items(3).map((i) => i.url), [siteA, siteB]);
});

function fileStream(store, url, tabId = 1) {
  return store.addStream(tabId, { kind: "file", url, size: 2_000_000, headers: {}, pageUrl: PAGE });
}

test("at the cap, only an HLS/DASH manifest makes room, a few times per tab at most", () => {
  const names = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel", "india", "juliet"];
  const store = new TabStore({ maxStreams: names.length });
  for (const name of names) assert.ok(fileStream(store, `https://cdn/${name}.mp4`));
  // More progressive files don't push anything out (no re-probe storm from junk).
  assert.equal(store.canAddStream(1, "https://cdn/other.mp4", "file"), false);
  assert.equal(fileStream(store, "https://cdn/other.mp4"), null);
  // The real playlist does.
  assert.equal(store.canAddStream(1, "https://cdn/master.m3u8", "hls"), true);
  assert.ok(stream(store, "https://cdn/master.m3u8"));
  assert.equal(store.items(1).length, names.length);

  // A live stream whose playlist URL changes on every reload stops evicting after 5 times.
  let admitted = 1;
  for (let i = 0; i < 20; i++) if (stream(store, `https://cdn/live.m3u8?token=${i}`)) admitted++;
  assert.equal(admitted, 5);
});

test("numbered chunks of one rendition are recognised as a series and removed", () => {
  const store = new TabStore();
  const changes = [];
  store.onChange((tabId) => changes.push(tabId));
  assert.ok(fileStream(store, "https://cdn/v/720p/12.m4v?sig=a"));
  assert.ok(fileStream(store, "https://cdn/v/720p/13.m4v?sig=b"));
  // The third member confirms the series: it isn't added and the first two go away.
  assert.equal(fileStream(store, "https://cdn/v/720p/14.m4v?sig=c"), null);
  assert.deepEqual(store.items(1), []);
  assert.equal(store.canAddStream(1, "https://cdn/v/720p/15.m4v", "file"), false);
  assert.equal(fileStream(store, "https://cdn/v/720p/15.m4v"), null);

  // Another rendition or a differently named file is unaffected; so are playlists.
  assert.ok(fileStream(store, "https://cdn/v/1080p/12.m4v"));
  assert.ok(fileStream(store, "https://cdn/v/720p/intro.mp4"));
  assert.ok(stream(store, "https://cdn/v/720p/16.m3u8"));
  assert.ok(stream(store, "https://cdn/v/720p/17.m3u8"));
  assert.ok(stream(store, "https://cdn/v/720p/18.m3u8"));
  assert.equal(store.items(1).length, 5);
  assert.ok(changes.length > 0);
});

test("addSite records frameId and resetFrame clears only matching subframe site items", () => {
  const store = new TabStore();
  const changed = [];
  store.onChange((tabId) => changed.push(tabId));

  const mainUrl = "https://blog.example.com/post";
  const embedA = "https://player.vimeo.com/video/1";
  const embedB = "https://player.vimeo.com/video/2";

  const mainItem = store.addSite(1, { url: mainUrl, pageUrl: mainUrl, referer: null, extractor: "Generic" });
  const subA = store.addSite(1, { url: embedA, pageUrl: mainUrl, referer: mainUrl, extractor: "Vimeo", frameId: 5 });
  const subB = store.addSite(1, { url: embedB, pageUrl: mainUrl, referer: mainUrl, extractor: "Vimeo", frameId: 9 });
  stream(store, MASTER, 1);

  assert.equal(mainItem.frameId, 0);
  assert.equal(subA.frameId, 5);
  assert.equal(subB.frameId, 9);
  changed.length = 0;

  // Clearing frame 5 removes only embedA while keeping mainUrl, embedB, and streams.
  store.resetFrame(1, 5);
  assert.deepEqual(changed, [1]);
  assert.equal(store.get(1, embedA), undefined);
  assert.ok(store.get(1, mainUrl));
  assert.ok(store.get(1, embedB));
  assert.ok(store.get(1, MASTER));

  // Clearing a frame with no items is a no-op.
  store.resetFrame(1, 5);
  store.resetFrame(99, 5);
  assert.deepEqual(changed, [1]);

  // Clearing the last item deletes the empty tab entry.
  store.addSite(2, { url: embedA, pageUrl: mainUrl, referer: mainUrl, extractor: "Vimeo", frameId: 3 });
  store.resetFrame(2, 3);
  assert.equal(store._tabs.has(2), false);
});

test("resetSite clears the site items but keeps streams, while updatePageUrl and getFrameUrl track page metadata", () => {
  const store = new TabStore();
  const changed = [];
  store.onChange((tabId) => changed.push(tabId));

  const mainUrl = "https://blog.example.com/post";
  const cosmeticUrl = "https://blog.example.com/post?utm_source=share#comments";
  const embedUrl = "https://player.vimeo.com/video/1";

  store.addSite(1, { url: mainUrl, pageUrl: mainUrl, referer: null, extractor: "Generic", frameId: 0 });
  store.addSite(1, { url: embedUrl, pageUrl: mainUrl, referer: mainUrl, extractor: "Vimeo", frameId: 4 });
  stream(store, MASTER, 1);
  changed.length = 0;

  assert.equal(store.getFrameUrl(1, 0), mainUrl);
  assert.equal(store.getFrameUrl(1, 4), embedUrl);
  assert.equal(store.getFrameUrl(1, 99), null);
  assert.equal(store.getFrameUrl(99, 0), null);

  // updatePageUrl updates stored pageUrl metadata without emitting onChange.
  store.updatePageUrl(1, cosmeticUrl);
  assert.deepEqual(changed, []);
  assert.equal(store.get(1, mainUrl).pageUrl, cosmeticUrl);
  assert.equal(store.get(1, embedUrl).pageUrl, cosmeticUrl);
  assert.equal(store.get(1, MASTER).pageUrl, cosmeticUrl);

  // resetSite clears the site items (main frame and iframes, as develop did) and emits onChange
  // once; the stream stays.
  store.resetSite(1);
  assert.deepEqual(changed, [1]);
  assert.deepEqual(store.items(1).map((i) => i.url), [MASTER]);
  assert.equal(store.canAddStream(1, MASTER), false);
});

test("files a <video> element loads itself are never taken for a chunk series", () => {
  const store = new TabStore();
  for (const n of [1, 2, 3, 4]) {
    const url = `https://school.example/lessons/lesson-${n}.mp4`;
    assert.equal(store.canAddStream(1, url, "file", true), true);
    assert.ok(store.addStream(1, { kind: "file", url, size: 50_000_000, headers: {}, pageUrl: PAGE, mediaElement: true }));
  }
  assert.equal(store.items(1).length, 4);
});

test("resetFrame with frameId 0 clears only main-frame site items and drops empty tabs", () => {
  const store = new TabStore();
  const changed = [];
  store.onChange((tabId) => changed.push(tabId));

  const mainUrl = "https://blog.example.com/post";
  const embedUrl = "https://player.vimeo.com/video/1";

  store.addSite(1, { url: mainUrl, pageUrl: mainUrl, referer: null, extractor: "Generic", frameId: 0 });
  store.addSite(1, { url: embedUrl, pageUrl: mainUrl, referer: mainUrl, extractor: "Vimeo", frameId: 5 });
  stream(store, MASTER, 1);
  changed.length = 0;

  // Clearing frame 0 removes only mainUrl while keeping embedUrl and streams.
  store.resetFrame(1, 0);
  assert.deepEqual(changed, [1]);
  assert.equal(store.get(1, mainUrl), undefined);
  assert.ok(store.get(1, embedUrl));
  assert.ok(store.get(1, MASTER));

  // Second reset of frame 0 is a no-op.
  store.resetFrame(1, 0);
  assert.deepEqual(changed, [1]);

  // Clearing frame 0 when it is the only item drops the empty tab entry.
  store.addSite(2, { url: mainUrl, pageUrl: mainUrl, referer: null, extractor: "Generic" });
  changed.length = 0;
  store.resetFrame(2, 0);
  assert.deepEqual(changed, [2]);
  assert.equal(store._tabs.has(2), false);
});

test("hidden stream playlist removal skips onChange while visible stream playlist removal deletes empty tab and emits onChange", () => {
  const store = new TabStore();
  const changed = [];
  store.onChange((tabId) => changed.push(tabId));

  const siteUrl = "https://vimeo.com/1";
  store.addSite(1, { url: siteUrl, pageUrl: siteUrl, referer: null, extractor: "Vimeo" });
  stream(store, MASTER, 1);
  changed.length = 0;

  // Hidden stream removed as playlist does not emit onChange and leaves the active site intact.
  store.setProbe(1, MASTER, { ok: true, info: info({ isPlaylist: true }) });
  assert.deepEqual(changed, []);
  assert.equal(store.get(1, MASTER), undefined);
  assert.ok(store.get(1, siteUrl));
  assert.equal(store._tabs.has(1), true);

  // Visible stream removed as playlist deletes the empty tab entry and emits onChange once.
  stream(store, MEDIA, 2);
  changed.length = 0;
  store.setProbe(2, MEDIA, { ok: true, info: info({ isPlaylist: true }) });
  assert.deepEqual(changed, [2]);
  assert.equal(store.get(2, MEDIA), undefined);
  assert.equal(store._tabs.has(2), false);
});

test("onRemove emits deleted chunk keys on series confirmation and skips subsequent rejections", () => {
  const store = new TabStore();
  const removed = [];
  store.onRemove((tabId, keys) => removed.push({ tabId, keys: [...keys] }));

  const chunk1 = "https://cdn/v/720p/12.m4v?sig=a";
  const chunk2 = "https://cdn/v/720p/13.m4v?sig=b";
  const chunk3 = "https://cdn/v/720p/14.m4v?sig=c";
  const chunk4 = "https://cdn/v/720p/15.m4v?sig=d";

  assert.ok(fileStream(store, chunk1, 3));
  assert.ok(fileStream(store, chunk2, 3));
  assert.deepEqual(removed, []);

  // Third chunk confirms the series and emits only the two keys deleted from tab.items.
  assert.equal(fileStream(store, chunk3, 3), null);
  assert.deepEqual(removed, [{ tabId: 3, keys: [chunk1, chunk2] }]);

  // Subsequent chunks in the confirmed series do not emit onRemove again.
  assert.equal(fileStream(store, chunk4, 3), null);
  assert.deepEqual(removed, [{ tabId: 3, keys: [chunk1, chunk2] }]);
});

test("onRemove emits evicted key on per-tab cap eviction before returning the newly admitted manifest", () => {
  const store = new TabStore({ maxStreams: 2 });
  const events = [];
  store.onRemove((tabId, keys) => events.push({ type: "remove", tabId, keys: [...keys] }));
  store.onChange((tabId) => events.push({ type: "change", tabId }));

  const f1 = "https://cdn/alpha.mp4";
  const f2 = "https://cdn/bravo.mp4";
  assert.ok(fileStream(store, f1, 5));
  assert.ok(fileStream(store, f2, 5));
  events.length = 0;

  // Non-manifest at cap is rejected without eviction.
  assert.equal(fileStream(store, "https://cdn/charlie.mp4", 5), null);
  assert.deepEqual(events, []);

  // HLS manifest evicts the oldest file stream, emitting onRemove before onChange and returning the new item.
  const admitted = stream(store, MASTER, 5);
  assert.ok(admitted);
  assert.equal(admitted.key, MASTER);
  assert.equal(store.get(5, f1), undefined);
  assert.deepEqual(events, [
    { type: "remove", tabId: 5, keys: [f1] },
    { type: "change", tabId: 5 },
  ]);
});

