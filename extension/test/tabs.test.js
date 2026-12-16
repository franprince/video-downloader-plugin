import { test } from "node:test";
import assert from "node:assert/strict";
import { MAX_STREAMS_PER_TAB, TabStore } from "../lib/tabs.js";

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
  assert.equal(store.count(1), 1);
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

test("site title comes from probe", () => {
  const store = new TabStore();
  const url = "https://vimeo.com/1";
  assert.equal(store.addSite(1, { url, pageUrl: url, referer: null, extractor: "Vimeo" }).title, url);
  store.setProbe(1, url, { ok: true, info: info({ title: "My clip", thumbnail: "https://i/t.jpg" }) });
  assert.equal(store.get(1, url).title, "My clip");
  assert.equal(store.get(1, url).thumbnail, "https://i/t.jpg");
  assert.equal(store.get(1, url).status, "ready");
});

test("playlist probe removes item", () => {
  const store = new TabStore();
  const url = "https://www.youtube.com/@x/videos";
  store.addSite(1, { url, pageUrl: url, referer: null, extractor: "YoutubeTab" });
  store.setProbe(1, url, { ok: true, info: info({ isPlaylist: true }) });
  assert.equal(store.count(1), 0);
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
  assert.equal(store.count(1), 0);
});

test("tabs isolated", () => {
  const store = new TabStore();
  stream(store, MASTER, 1);
  assert.equal(store.count(2), 0);
  assert.equal(stream(store, MASTER, 2).key, MASTER);
  store.removeTab(1);
  assert.equal(store.count(1), 0);
  assert.equal(store.count(2), 1);
});

test("a stream keeps the title it was found with, even after an SPA navigation", () => {
  const store = new TabStore();
  store.addStream(1, { kind: "hls", url: MASTER, size: null, headers: {}, pageUrl: PAGE, title: "Archive A" });
  store.resetSite(1);
  store.addStream(1, { kind: "hls", url: "https://cdn/b.m3u8", size: null, headers: {}, pageUrl: PAGE, title: "Archive B" });
  assert.deepEqual(store.allItems().map(([, i]) => i.title), ["Archive A", "Archive B"]);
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

test("allItems lists every tab", () => {
  const store = new TabStore();
  stream(store, MASTER, 1);
  stream(store, MEDIA, 2);
  assert.deepEqual(store.allItems().map(([tabId, item]) => [tabId, item.url]), [[1, MASTER], [2, MEDIA]]);
});

test("stream cap limits tracked streams per tab without blocking sites or other tabs", () => {
  const store = new TabStore({ maxStreams: 3 });
  assert.ok(stream(store, "https://cdn/1.m3u8", 1));
  assert.ok(stream(store, "https://cdn/2.m3u8", 1));
  assert.ok(stream(store, "https://cdn/3.m3u8", 1));
  assert.equal(stream(store, "https://cdn/4.m3u8", 1), null);
  assert.equal(store.count(1), 3);

  // Other tabs still have their own budget.
  assert.ok(stream(store, "https://cdn/4.m3u8", 2));
  assert.equal(store.count(2), 1);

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

test("visibleAllItems excludes streams hidden behind a site match", () => {
  const store = new TabStore();
  const siteUrl = "https://vimeo.com/1";
  store.addSite(1, { url: siteUrl, pageUrl: siteUrl, referer: null, extractor: "Vimeo" });
  stream(store, MASTER, 1);
  stream(store, MEDIA, 2);
  assert.deepEqual(
    store.visibleAllItems().map(([tabId, item]) => [tabId, item.url]),
    [[1, siteUrl], [2, MEDIA]],
  );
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
