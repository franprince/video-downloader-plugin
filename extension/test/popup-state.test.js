import { test } from "node:test";
import assert from "node:assert/strict";
import {
  broadcastProgress,
  broadcastState,
  buildPopupState,
  createBadgeUpdater,
  createPopupMessageHandler,
  createPopupPortConnector,
  handleCancelRequest,
  handleFetchThumbnailRequest,
  handleRevealRequest,
  postToPopup,
  projectDownload,
  projectItem,
  safeThumbnailDataUrl,
  validateTabId,
} from "../lib/popup-state.js";
import { DownloadStore } from "../lib/downloads.js";
import { qualityLabel, typeTag } from "../lib/format.js";
import { buildSections } from "../lib/rows.js";
import { TabStore } from "../lib/tabs.js";

function fullItem(extra = {}) {
  return {
    key: "https://cdn.example.com/live/master.m3u8",
    source: "stream",
    kind: "hls",
    url: "https://cdn.example.com/live/master.m3u8",
    size: 10485760,
    pageUrl: "https://example.com/watch/123",
    referer: "https://example.com/",
    headers: {
      Referer: "https://example.com/watch/123",
      Origin: "https://example.com",
      "User-Agent": "Mozilla/5.0",
    },
    extractor: null,
    title: "Concert Archive",
    thumbnail: "https://cdn.example.com/thumb.jpg",
    status: "ready",
    error: null,
    drm: false,
    info: {
      isPlaylist: false,
      title: "Concert Archive",
      thumbnail: "https://cdn.example.com/thumb.jpg",
      duration: 3661,
      extractor: "Generic",
      live: false,
      drm: false,
      heights: [1080, 720, 480],
      childUrls: [
        "https://cdn.example.com/live/1080.m3u8",
        "https://cdn.example.com/live/720.m3u8",
        "https://cdn.example.com/live/480.m3u8",
      ],
      useCookies: true,
      url: "https://cdn.example.com/live/master.m3u8",
      referer: "https://example.com/",
    },
    ...extra,
  };
}

function fullDownload(extra = {}) {
  return {
    downloadId: "dl-1",
    itemKey: "https://cdn.example.com/live/master.m3u8",
    tabId: 1,
    title: "Concert Archive",
    tag: "",
    thumbnail: "https://cdn.example.com/thumb.jpg",
    duration: 3661,
    height: 1080,
    state: "downloading",
    percent: 42.5,
    speed: 2500000,
    eta: 15,
    path: null,
    error: null,
    request: {
      downloadId: "dl-1",
      url: "https://cdn.example.com/live/master.m3u8",
      kind: "stream",
      streamKind: "hls",
      extractor: null,
      referer: "https://example.com/watch/123",
      headers: { Referer: "https://example.com/watch/123", "User-Agent": "Mozilla/5.0" },
      title: "Concert Archive",
      height: 1080,
      useCookies: true,
      pageUrl: "https://example.com/watch/123",
    },
    createdAt: 1700000000000,
    finishedAt: null,
    ...extra,
  };
}

test("projectItem strips unused fields and keeps popup-read fields", () => {
  const projected = projectItem(fullItem());
  assert.deepEqual(projected, {
    key: "https://cdn.example.com/live/master.m3u8",
    source: "stream",
    kind: "hls",
    url: "https://cdn.example.com/live/master.m3u8",
    extractor: null,
    title: "Concert Archive",
    thumbnail: "https://cdn.example.com/thumb.jpg",
    status: "ready",
    error: null,
    drm: false,
    info: {
      duration: 3661,
      live: false,
      drm: false,
      heights: [1080, 720, 480],
    },
  });
  assert.equal("headers" in projected, false);
  assert.equal("pageUrl" in projected, false);
  assert.equal("referer" in projected, false);
  assert.equal("size" in projected, false);
  assert.equal("childUrls" in projected.info, false);
  assert.equal("useCookies" in projected.info, false);
});

test("projectItem sets info to null for probing and failed items", () => {
  const probing = projectItem(fullItem({ status: "probing", info: null }));
  assert.equal(probing.status, "probing");
  assert.equal(probing.info, null);

  const failed = projectItem(fullItem({ status: "failed", error: "DRM protected", drm: true, info: null }));
  assert.equal(failed.status, "failed");
  assert.equal(failed.error, "DRM protected");
  assert.equal(failed.drm, true);
  assert.equal(failed.info, null);
});

test("projectDownload strips unused fields and keeps popup-read fields", () => {
  const projected = projectDownload(fullDownload());
  assert.deepEqual(projected, {
    downloadId: "dl-1",
    itemKey: "https://cdn.example.com/live/master.m3u8",
    title: "Concert Archive",
    thumbnail: "https://cdn.example.com/thumb.jpg",
    duration: 3661,
    height: 1080,
    state: "downloading",
    percent: 42.5,
    speed: 2500000,
    path: null,
    error: null,
    request: {
      kind: "stream",
      streamKind: "hls",
      extractor: null,
      url: "https://cdn.example.com/live/master.m3u8",
    },
  });
  for (const omitted of ["tabId", "tag", "eta", "createdAt", "finishedAt"]) {
    assert.equal(omitted in projected, false);
  }
  for (const omitted of ["headers", "referer", "pageUrl", "title", "height", "useCookies", "downloadId"]) {
    assert.equal(omitted in projected.request, false);
  }
});

test("projectDownload falls back to null when height is null or missing", () => {
  assert.equal(projectDownload(fullDownload({ height: null })).height, null);
  const legacy = fullDownload();
  delete legacy.height;
  assert.equal(projectDownload(legacy).height, null);
});

test("projectDownload includes cancellingFrom only when state is cancelling", () => {
  assert.equal("cancellingFrom" in projectDownload(fullDownload({ state: "downloading" })), false);
  assert.equal("cancellingFrom" in projectDownload(fullDownload({ state: "merging" })), false);
  assert.equal("cancellingFrom" in projectDownload(fullDownload({ state: "done", path: "/x.mp4" })), false);
  assert.equal("cancellingFrom" in projectDownload(fullDownload({ state: "error", error: "boom" })), false);

  assert.equal(
    projectDownload(fullDownload({ state: "cancelling", cancellingFrom: "downloading" })).cancellingFrom,
    "downloading",
  );
  assert.equal(
    projectDownload(fullDownload({ state: "cancelling", cancellingFrom: "merging" })).cancellingFrom,
    "merging",
  );
  assert.equal(
    projectDownload(fullDownload({ state: "cancelling" })).cancellingFrom,
    null,
  );
});

test("default download projects top probed height while keeping request.height null", () => {
  const storage = { get: async () => ({}), set: async () => {} };
  const downloads = new DownloadStore({ storage, now: () => 1000 });
  const probedItem = fullItem({
    info: { ...fullItem().info, heights: [2160, 1080, 720] },
  });
  const emptyHeightsItem = fullItem({
    key: "https://cdn.example.com/direct/video.mp4",
    url: "https://cdn.example.com/direct/video.mp4",
    info: { ...fullItem().info, heights: [] },
  });

  const defaultDl = downloads.create({
    item: probedItem,
    tabId: 1,
    height: null,
    request: {
      downloadId: "dl-probed-default",
      kind: "site",
      streamKind: null,
      extractor: "Youtube",
      url: "https://www.youtube.com/watch?v=4k",
      height: null,
    },
  });
  const fallbackDl = downloads.create({
    item: emptyHeightsItem,
    tabId: 1,
    height: null,
    request: {
      downloadId: "dl-empty-heights",
      kind: "stream",
      streamKind: "file",
      extractor: null,
      url: emptyHeightsItem.url,
      height: null,
    },
  });

  assert.equal(defaultDl.height, 2160);
  assert.equal(defaultDl.request.height, null);
  assert.equal(fallbackDl.height, null);
  assert.equal(fallbackDl.request.height, null);

  const state = buildPopupState({
    helper: { status: "ok", message: null, fix: null },
    items: [probedItem, emptyHeightsItem],
    downloads: downloads.list(),
  });
  const projectedDefault = state.downloads.find((d) => d.downloadId === "dl-probed-default");
  const projectedFallback = state.downloads.find((d) => d.downloadId === "dl-empty-heights");

  assert.equal(projectedDefault.height, 2160);
  assert.equal(qualityLabel(projectedDefault.height), "2160p");
  assert.equal(projectedFallback.height, null);
  assert.equal(qualityLabel(projectedFallback.height), "Best");
});

test("projectDownload handles missing request safely", () => {
  const projected = projectDownload(fullDownload({ request: null }));
  assert.deepEqual(projected.request, {
    kind: undefined,
    streamKind: undefined,
    extractor: undefined,
    url: undefined,
  });
});

test("buildPopupState preserves state message contract and projects entries", () => {
  const helper = { status: "ok", message: null, fix: null };
  const state = buildPopupState({
    helper,
    items: [fullItem()],
    downloads: [fullDownload()],
  });
  assert.equal(state.type, "state");
  assert.deepEqual(state.helper, helper);
  assert.equal(state.items.length, 1);
  assert.equal(state.downloads.length, 1);
  assert.equal("headers" in state.items[0], false);
  assert.equal("headers" in state.downloads[0].request, false);
});

test("buildSections and typeTag match between full store objects and projected objects", () => {
  const tabs = new TabStore();
  tabs.addSite(1, {
    url: "https://www.youtube.com/watch?v=abc",
    pageUrl: "https://www.youtube.com/watch?v=abc",
    referer: null,
    extractor: "Youtube",
  });
  tabs.setProbe(1, "https://www.youtube.com/watch?v=abc", {
    ok: true,
    info: { isPlaylist: false, title: "YT Video", thumbnail: "https://i/yt.jpg", duration: 120, live: false, drm: false, heights: [1080, 720], childUrls: [] },
  });

  tabs.addStream(2, { kind: "hls", url: "https://cdn/master.m3u8", size: null, headers: { Referer: "https://p" }, pageUrl: "https://p", title: "HLS" });
  tabs.addStream(2, { kind: "dash", url: "https://cdn/manifest.mpd", size: null, headers: { Referer: "https://p" }, pageUrl: "https://p", title: "DASH" });
  tabs.addStream(2, { kind: "file", url: "https://cdn/video.mp4", size: 9e6, headers: { Referer: "https://p" }, pageUrl: "https://p", title: "MP4" });
  tabs.addStream(2, { kind: "file", url: "https://cdn/clip.webm", size: 9e6, headers: { Referer: "https://p" }, pageUrl: "https://p", title: "WEBM" });

  const storage = { get: async () => ({}), set: async () => {} };
  const downloads = new DownloadStore({ storage, now: () => 1000 });
  downloads.create({
    item: tabs.get(2, "https://cdn/master.m3u8"),
    tabId: 2,
    height: 720,
    request: {
      downloadId: "d-hls",
      kind: "stream",
      streamKind: "hls",
      extractor: null,
      url: "https://cdn/master.m3u8",
      headers: { Referer: "https://p" },
      referer: "https://p",
      pageUrl: "https://p",
      title: "HLS",
      height: 720,
      useCookies: true,
    },
  });
  downloads.create({
    item: tabs.get(1, "https://www.youtube.com/watch?v=abc"),
    tabId: 1,
    height: 1080,
    request: {
      downloadId: "d-yt",
      kind: "site",
      streamKind: null,
      extractor: "Youtube",
      url: "https://www.youtube.com/watch?v=abc",
      headers: {},
      referer: null,
      pageUrl: "https://www.youtube.com/watch?v=abc",
      title: "YT Video",
      height: 1080,
      useCookies: false,
    },
  });
  downloads.apply({ event: "error", downloadId: "d-yt", message: "network error" });

  const downloadTag = (d) => {
    const r = d.request || {};
    return typeTag({ source: r.kind, kind: r.streamKind, extractor: r.extractor, url: r.url });
  };

  for (const tabId of [1, 2]) {
    const rawItems = tabs.items(tabId);
    const rawDownloads = downloads.list();
    const projected = buildPopupState({ helper: { status: "ok" }, items: rawItems, downloads: rawDownloads });

    const summarize = (sections) => sections.map((section) => ({
      id: section.id,
      title: section.title,
      rows: section.rows.map((row) => (
        row.rowKind === "download"
          ? {
              rowKind: "download",
              key: `download:${row.download.downloadId}`,
              tag: downloadTag(row.download),
              title: row.download.title,
              height: row.download.height ?? null,
              state: row.download.state,
              duration: row.download.duration,
              error: row.download.error,
            }
          : {
              rowKind: "item",
              key: `item:${row.item.key}`,
              tag: typeTag(row.item),
              title: row.item.title || row.item.url,
              status: row.item.status,
              duration: row.item.info?.duration ?? null,
              live: row.item.info?.live ?? false,
              heights: row.item.info?.heights ?? null,
            }
      )),
    }));

    assert.deepEqual(
      summarize(buildSections(projected.items, projected.downloads)),
      summarize(buildSections(rawItems, rawDownloads)),
    );
  }

  // Verify internal stores still hold full metadata after projection.
  assert.deepEqual(tabs.get(2, "https://cdn/master.m3u8").headers, { Referer: "https://p" });
  assert.equal(downloads.get("d-hls").request.useCookies, true);
  assert.deepEqual(downloads.get("d-hls").request.headers, { Referer: "https://p" });
});

test("broadcastState delivers only to ports matching targetTabId when set", () => {
  const received1 = [];
  const received2 = [];
  const receivedUnsub = [];
  const port1 = { postMessage: (msg) => received1.push(msg) };
  const port2 = { postMessage: (msg) => received2.push(msg) };
  const portUnsub = { postMessage: (msg) => receivedUnsub.push(msg) };

  const popups = new Map([
    [port1, 1],
    [port2, 2],
    [portUnsub, null],
  ]);
  const computedTabs = [];
  const stateFor = (tabId) => {
    computedTabs.push(tabId);
    return { type: "state", tabId };
  };

  broadcastState(popups, stateFor, 2);
  assert.deepEqual(received1, []);
  assert.deepEqual(received2, [{ type: "state", tabId: 2 }]);
  assert.deepEqual(receivedUnsub, []);
  assert.deepEqual(computedTabs, [2]);

  broadcastState(popups, stateFor, 1);
  assert.deepEqual(received1, [{ type: "state", tabId: 1 }]);
  assert.deepEqual(received2, [{ type: "state", tabId: 2 }]);
  assert.deepEqual(computedTabs, [2, 1]);
});

test("broadcastState delivers to all subscribed ports when targetTabId is null and skips unsubscribed", () => {
  const received0 = [];
  const received1 = [];
  const receivedUnsub = [];
  const port0 = { postMessage: (msg) => received0.push(msg) };
  const port1 = { postMessage: (msg) => received1.push(msg) };
  const portUnsub = { postMessage: (msg) => receivedUnsub.push(msg) };

  const popups = new Map([
    [port0, 0],
    [port1, 1],
    [portUnsub, null],
  ]);
  const stateFor = (tabId) => ({ type: "state", tabId });

  broadcastState(popups, stateFor);
  assert.deepEqual(received0, [{ type: "state", tabId: 0 }]);
  assert.deepEqual(received1, [{ type: "state", tabId: 1 }]);
  assert.deepEqual(receivedUnsub, []);

  // Also verify targetTabId === 0 works (not treated as falsy).
  broadcastState(popups, stateFor, 0);
  assert.equal(received0.length, 2);
  assert.equal(received1.length, 1);
});

test("broadcastState deletes ports that throw on postMessage", () => {
  const okReceived = [];
  const brokenPort = {
    postMessage: () => {
      throw new Error("Attempting to use a disconnected port object");
    },
  };
  const okPort = { postMessage: (msg) => okReceived.push(msg) };

  const popups = new Map([
    [brokenPort, 1],
    [okPort, 1],
  ]);

  broadcastState(popups, (tabId) => ({ type: "state", tabId }), 1);
  assert.equal(popups.has(brokenPort), false);
  assert.equal(popups.has(okPort), true);
  assert.deepEqual(okReceived, [{ type: "state", tabId: 1 }]);
});

test("broadcastState calls stateFor once per unique tab when multiple ports share a tab", () => {
  const received1a = [];
  const received1b = [];
  const received2 = [];
  const port1a = { postMessage: (msg) => received1a.push(msg) };
  const port1b = { postMessage: (msg) => received1b.push(msg) };
  const port2 = { postMessage: (msg) => received2.push(msg) };
  const portUnsub = { postMessage: () => { throw new Error("should not be called"); } };

  const popups = new Map([
    [port1a, 1],
    [port1b, 1],
    [port2, 2],
    [portUnsub, null],
  ]);
  const computedTabs = [];
  const stateFor = (tabId) => {
    computedTabs.push(tabId);
    return { type: "state", tabId };
  };

  broadcastState(popups, stateFor);
  assert.deepEqual(computedTabs, [1, 2]);
  assert.deepEqual(received1a, [{ type: "state", tabId: 1 }]);
  assert.deepEqual(received1b, [{ type: "state", tabId: 1 }]);
  assert.equal(received1a[0], received1b[0]);
  assert.deepEqual(received2, [{ type: "state", tabId: 2 }]);

  // Also verify shared-tab deduplication with an explicit targetTabId.
  computedTabs.length = 0;
  broadcastState(popups, stateFor, 1);
  assert.deepEqual(computedTabs, [1]);
  assert.equal(received1a.length, 2);
  assert.equal(received1b.length, 2);
  assert.equal(received2.length, 1);
});

test("broadcastProgress sends progress delta to subscribed ports, skips unsubscribed, and prunes throwing ports", () => {
  const received1 = [];
  const received2 = [];
  const receivedUnsub = [];
  const brokenPort = {
    postMessage: () => {
      throw new Error("Attempting to use a disconnected port object");
    },
  };
  const port1 = { postMessage: (msg) => received1.push(msg) };
  const port2 = { postMessage: (msg) => received2.push(msg) };
  const portUnsub = { postMessage: (msg) => receivedUnsub.push(msg) };

  const popups = new Map([
    [brokenPort, 1],
    [port1, 1],
    [port2, 2],
    [portUnsub, null],
  ]);

  broadcastProgress(popups, { downloadId: "dl-1", percent: 42.5, speed: 2_500_000 });

  const expected = { type: "progress", downloadId: "dl-1", percent: 42.5, speed: 2_500_000 };
  assert.equal(popups.has(brokenPort), false);
  assert.equal(popups.has(port1), true);
  assert.equal(popups.has(port2), true);
  assert.equal(popups.has(portUnsub), true);
  assert.deepEqual(received1, [expected]);
  assert.deepEqual(received2, [expected]);
  assert.deepEqual(receivedUnsub, []);
});

test("handleRevealRequest sends reveal_error to requesting port when helper.request rejects", async () => {
  const received = [];
  const warnings = [];
  const port = { postMessage: (msg) => received.push(msg) };
  const otherReceived = [];
  const otherPort = { postMessage: (msg) => otherReceived.push(msg) };
  const popups = new Map([
    [port, 1],
    [otherPort, 1],
  ]);
  const calls = [];
  const helper = {
    request(type, fields) {
      calls.push({ type, fields });
      return Promise.reject(new Error("File not found"));
    },
  };
  const downloads = new Map([
    ["dl-42", { downloadId: "dl-42", state: "done", path: "/tmp/missing.mp4" }],
  ]);

  await handleRevealRequest({
    helper,
    downloads,
    popups,
    port,
    msg: { type: "reveal", downloadId: "dl-42", path: "/tmp/missing.mp4" },
    warn: (...args) => warnings.push(args),
  });

  assert.deepEqual(calls, [{ type: "reveal", fields: { path: "/tmp/missing.mp4" } }]);
  assert.deepEqual(received, [{ type: "reveal_error", downloadId: "dl-42", message: "File not found" }]);
  assert.deepEqual(otherReceived, []);
  assert.equal(warnings.length, 1);
});

test("handleRevealRequest ignores disconnected port when reveal fails", async () => {
  const brokenPort = {
    postMessage() {
      throw new Error("Disconnected");
    },
  };
  const popups = new Map([[brokenPort, 1]]);
  const helper = {
    request: () => Promise.reject(new Error("File not found")),
  };
  const downloads = new Map([
    ["dl-99", { downloadId: "dl-99", state: "done", path: "/tmp/missing.mp4" }],
  ]);

  await handleRevealRequest({
    helper,
    downloads,
    popups,
    port: brokenPort,
    msg: { type: "reveal", downloadId: "dl-99", path: "/tmp/missing.mp4" },
    warn: () => {},
  });

  assert.equal(popups.has(brokenPort), false);
});

test("handleRevealRequest resolves downloadId from DownloadStore and ignores tampered msg.path", async () => {
  const received = [];
  const port = { postMessage: (msg) => received.push(msg) };
  const popups = new Map([[port, 1]]);
  const calls = [];
  const helper = {
    request(type, fields) {
      calls.push({ type, fields });
      return Promise.resolve({ ok: true });
    },
  };
  const storage = { get: async () => ({}), set: async () => {} };
  const downloads = new DownloadStore({ storage, now: () => 1000 });
  downloads.create({
    item: fullItem(),
    tabId: 1,
    height: 1080,
    request: { downloadId: "dl-real", url: "https://cdn.example.com/live/master.m3u8" },
  });
  downloads.apply({ event: "done", downloadId: "dl-real", path: "/home/user/Downloads/concert.mp4" });

  await handleRevealRequest({
    helper,
    downloads,
    popups,
    port,
    msg: { type: "reveal", downloadId: "dl-real", path: "/etc/passwd" },
    warn: () => {},
  });

  assert.deepEqual(calls, [{ type: "reveal", fields: { path: "/home/user/Downloads/concert.mp4" } }]);
  assert.deepEqual(received, []);
});

test("handleRevealRequest rejects unknown, unfinished, or pathless downloads without calling helper", async () => {
  const storage = { get: async () => ({}), set: async () => {} };
  const downloads = new DownloadStore({ storage, now: () => 1000 });
  downloads.create({
    item: fullItem(),
    tabId: 1,
    height: 1080,
    request: { downloadId: "dl-active", url: "https://cdn.example.com/live/master.m3u8" },
  });
  downloads.create({
    item: fullItem(),
    tabId: 1,
    height: 1080,
    request: { downloadId: "dl-empty-path", url: "https://cdn.example.com/live/master.m3u8" },
  });
  downloads.apply({ event: "done", downloadId: "dl-empty-path", path: "   " });

  const cases = [
    { downloadId: "dl-unknown", path: "/etc/passwd" },
    { downloadId: "", path: "/etc/passwd" },
    { downloadId: "dl-active", path: "/etc/passwd" },
    { downloadId: "dl-empty-path", path: "/etc/passwd" },
  ];

  for (const msg of cases) {
    const received = [];
    const warnings = [];
    const port = { postMessage: (m) => received.push(m) };
    const popups = new Map([[port, 1]]);
    const calls = [];
    const helper = {
      request(type, fields) {
        calls.push({ type, fields });
        return Promise.resolve({ ok: true });
      },
    };

    await handleRevealRequest({
      helper,
      downloads,
      popups,
      port,
      msg: { type: "reveal", ...msg },
      warn: (...args) => warnings.push(args),
    });

    assert.deepEqual(calls, [], `helper should not be called for ${JSON.stringify(msg)}`);
    assert.equal(received.length, 1);
    assert.equal(received[0].type, "reveal_error");
    assert.equal(received[0].downloadId, msg.downloadId);
    assert.ok(received[0].message);
    assert.equal(warnings.length, 1);
  }
});

test("handleCancelRequest marks cancelling immediately and keeps cancelling when helper.request resolves", async () => {
  const storage = { get: async () => ({}), set: async () => {} };
  const downloads = new DownloadStore({ storage, now: () => 1000 });
  downloads.create({
    item: fullItem(),
    tabId: 1,
    height: 1080,
    request: { downloadId: "dl-1", url: "https://cdn.example.com/live/master.m3u8", kind: "stream" },
  });

  const received = [];
  const port = { postMessage: (msg) => received.push(msg) };
  const popups = new Map([[port, 1]]);
  const calls = [];
  let stateDuringRequest = null;
  const helper = {
    request(type, fields) {
      stateDuringRequest = downloads.get(fields.downloadId).state;
      calls.push({ type, fields });
      return Promise.resolve({ ok: true });
    },
  };

  await handleCancelRequest({
    downloads,
    helper,
    popups,
    port,
    msg: { type: "cancel", downloadId: "dl-1" },
    warn: () => {},
  });

  assert.equal(stateDuringRequest, "cancelling");
  assert.equal(downloads.get("dl-1").state, "cancelling");
  assert.deepEqual(calls, [{ type: "cancel", fields: { downloadId: "dl-1" } }]);
  assert.deepEqual(received, []);
});

test("handleCancelRequest reverts cancelling state and posts cancel_error to requesting port on rejection", async () => {
  const storage = { get: async () => ({}), set: async () => {} };
  const downloads = new DownloadStore({ storage, now: () => 1000 });
  downloads.create({
    item: fullItem(),
    tabId: 1,
    height: 1080,
    request: { downloadId: "dl-42", url: "https://cdn.example.com/live/master.m3u8", kind: "stream" },
  });
  downloads.apply({ event: "merging", downloadId: "dl-42" });

  const received = [];
  const otherReceived = [];
  const warnings = [];
  const port = { postMessage: (msg) => received.push(msg) };
  const otherPort = { postMessage: (msg) => otherReceived.push(msg) };
  const popups = new Map([
    [port, 1],
    [otherPort, 1],
  ]);
  const helper = {
    request: () => Promise.reject(new Error("Helper disconnected")),
  };

  await handleCancelRequest({
    downloads,
    helper,
    popups,
    port,
    msg: { type: "cancel", downloadId: "dl-42" },
    warn: (...args) => warnings.push(args),
  });

  assert.equal(downloads.get("dl-42").state, "merging");
  assert.deepEqual(received, [{ type: "cancel_error", downloadId: "dl-42", message: "Helper disconnected" }]);
  assert.deepEqual(otherReceived, []);
  assert.equal(warnings.length, 1);
});

test("handleCancelRequest reverts state and prunes disconnected port when cancel fails", async () => {
  const storage = { get: async () => ({}), set: async () => {} };
  const downloads = new DownloadStore({ storage, now: () => 1000 });
  downloads.create({
    item: fullItem(),
    tabId: 1,
    height: 1080,
    request: { downloadId: "dl-99", url: "https://cdn.example.com/live/master.m3u8", kind: "stream" },
  });
  const brokenPort = {
    postMessage() {
      throw new Error("Disconnected");
    },
  };
  const popups = new Map([[brokenPort, 1]]);
  const helper = {
    request: () => Promise.reject(new Error("Cancel timed out")),
  };

  await handleCancelRequest({
    downloads,
    helper,
    popups,
    port: brokenPort,
    msg: { type: "cancel", downloadId: "dl-99" },
    warn: () => {},
  });

  assert.equal(downloads.get("dl-99").state, "downloading");
  assert.equal(popups.has(brokenPort), false);
});

test("createBadgeUpdater deduplicates identical badge text per tab and resets on clear()", async () => {
  const calls = [];
  const badge = createBadgeUpdater({
    setBadgeText: (details) => {
      calls.push(details);
      return Promise.resolve();
    },
  });

  assert.equal(await badge.update(1, 0), true);
  assert.equal(await badge.update(1, 0), false);
  assert.equal(await badge.update(1, 2), true);
  assert.equal(await badge.update(1, 2), false);
  assert.equal(await badge.update(2, 2), true);
  assert.equal(await badge.update(1, 0), true);
  assert.equal(await badge.update(1, 0), false);

  badge.clear(1);
  assert.equal(await badge.update(1, 0), true);

  assert.deepEqual(calls, [
    { tabId: 1, text: "" },
    { tabId: 1, text: "2" },
    { tabId: 2, text: "2" },
    { tabId: 1, text: "" },
    { tabId: 1, text: "" },
  ]);
});

test("createBadgeUpdater clears cache on rejection without clobbering newer updates and handles sync throws", async () => {
  let rejectFirst;
  let callIndex = 0;
  const calls = [];
  const badge = createBadgeUpdater({
    setBadgeText: (details) => {
      calls.push(details);
      callIndex++;
      if (callIndex === 1) return Promise.reject(new Error("No tab with id: 1"));
      if (callIndex === 2) {
        return new Promise((_, reject) => {
          rejectFirst = reject;
        });
      }
      if (callIndex === 4) throw new Error("sync failure");
      return Promise.resolve();
    },
  });

  // Async rejection clears cache so retrying the same value sends again.
  assert.equal(await badge.update(1, 1), false);
  const stalePending = badge.update(1, 1);
  // Newer update arrives before stalePending rejects.
  assert.equal(await badge.update(1, 2), true);
  rejectFirst(new Error("stale failure"));
  assert.equal(await stalePending, false);
  // Cached "2" was NOT clobbered by stale rejection of "1".
  assert.equal(await badge.update(1, 2), false);

  // Sync throw clears cache so retry sends.
  assert.equal(await badge.update(2, 3), false);
  assert.equal(await badge.update(2, 3), true);

  assert.deepEqual(calls, [
    { tabId: 1, text: "1" },
    { tabId: 1, text: "1" },
    { tabId: 1, text: "2" },
    { tabId: 2, text: "3" },
    { tabId: 2, text: "3" },
  ]);
});

test("safeThumbnailDataUrl allows only raster base64 data URIs and rejects SVG and remote URLs", () => {
  for (const ok of [
    "data:image/jpeg;base64,/9j/4AAQ",
    "data:image/png;base64,iVBORw0KGgo=",
    "data:image/webp;base64,UklGRh4AAABXRUJQ",
    "data:image/gif;base64,R0lGODlhAQABAAAAACw=",
  ]) {
    assert.equal(safeThumbnailDataUrl(ok), ok);
  }
  for (const bad of [
    "data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=",
    "data:image/svg+xml,<svg/>",
    "data:text/html;base64,PGh0bWw+",
    "data:image/png,raw",
    "https://cdn.example.com/thumb.png",
    "http://127.0.0.1/thumb.png",
    "javascript:alert(1)",
    "",
    null,
    undefined,
  ]) {
    assert.equal(safeThumbnailDataUrl(bad), null, `should reject ${String(bad)}`);
  }
});

test("handleFetchThumbnailRequest validates URL, checks helper status, caches, and filters SVG replies", async () => {
  const sampleData = "data:image/png;base64,iVBORw0KGgo=";
  const cache = new Map();
  const helperCalls = [];
  const helper = {
    status: { status: "ok" },
    request(type, fields) {
      helperCalls.push({ type, fields });
      if (fields.url.includes("svg")) {
        return Promise.resolve({ ok: true, dataUrl: "data:image/svg+xml;base64,PHN2Zz4=" });
      }
      if (fields.url.includes("fail")) {
        return Promise.reject(new Error("blocked"));
      }
      return Promise.resolve({ ok: true, dataUrl: sampleData });
    },
  };

  const received = [];
  const port = { postMessage: (m) => received.push(m) };
  const popups = new Map([[port, 1]]);

  // Non-public / invalid URLs are rejected without calling helper.
  await handleFetchThumbnailRequest({
    helper, popups, port, cache,
    msg: { type: "fetch_thumbnail", url: "http://[::7f00:1]/canary.png" },
  });
  await handleFetchThumbnailRequest({
    helper, popups, port, cache,
    msg: { type: "fetch_thumbnail", url: "http://127.0.0.1:8080/internal" },
  });
  assert.equal(helperCalls.length, 0);
  assert.deepEqual(received, [
    { type: "thumbnail", url: "http://[::7f00:1]/canary.png", dataUrl: null },
    { type: "thumbnail", url: "http://127.0.0.1:8080/internal", dataUrl: null },
  ]);

  // Valid public URL calls helper once and caches the result.
  received.length = 0;
  await handleFetchThumbnailRequest({
    helper, popups, port, cache,
    msg: { type: "fetch_thumbnail", url: "https://cdn.example.com/a.png" },
  });
  await handleFetchThumbnailRequest({
    helper, popups, port, cache,
    msg: { type: "fetch_thumbnail", url: "https://cdn.example.com/a.png" },
  });
  assert.deepEqual(helperCalls, [{ type: "fetch_thumbnail", fields: { url: "https://cdn.example.com/a.png" } }]);
  assert.deepEqual(received, [
    { type: "thumbnail", url: "https://cdn.example.com/a.png", dataUrl: sampleData },
    { type: "thumbnail", url: "https://cdn.example.com/a.png", dataUrl: sampleData },
  ]);

  // SVG data URI returned by helper is rejected.
  received.length = 0;
  await handleFetchThumbnailRequest({
    helper, popups, port, cache,
    msg: { type: "fetch_thumbnail", url: "https://cdn.example.com/svg.png" },
  });
  assert.deepEqual(received, [{ type: "thumbnail", url: "https://cdn.example.com/svg.png", dataUrl: null }]);

  // Helper rejection replies with null and does not stick in cache.
  received.length = 0;
  await handleFetchThumbnailRequest({
    helper, popups, port, cache,
    msg: { type: "fetch_thumbnail", url: "https://cdn.example.com/fail.png" },
  });
  assert.deepEqual(received, [{ type: "thumbnail", url: "https://cdn.example.com/fail.png", dataUrl: null }]);
  assert.equal(cache.has("https://cdn.example.com/fail.png"), false);

  // When helper is unavailable, omit remote fetch without caching.
  received.length = 0;
  helperCalls.length = 0;
  helper.status = { status: "missing" };
  await handleFetchThumbnailRequest({
    helper, popups, port, cache,
    msg: { type: "fetch_thumbnail", url: "https://cdn.example.com/offline.png" },
  });
  assert.equal(helperCalls.length, 0);
  assert.deepEqual(received, [{ type: "thumbnail", url: "https://cdn.example.com/offline.png", dataUrl: null }]);
  assert.equal(cache.has("https://cdn.example.com/offline.png"), false);
});

test("handleFetchThumbnailRequest uses LRU eviction and retains repeatedly accessed URLs across 64 newer URLs", async () => {
  const sampleData = "data:image/png;base64,iVBORw0KGgo=";
  const cache = new Map();
  const helperCalls = [];
  const helper = {
    status: { status: "ok" },
    request(type, fields) {
      helperCalls.push(fields.url);
      return Promise.resolve({ ok: true, dataUrl: sampleData });
    },
  };
  const port = { postMessage: () => {} };
  const popups = new Map([[port, 1]]);
  const hotUrl = "https://cdn.example.com/hot.png";

  await handleFetchThumbnailRequest({ helper, popups, port, cache, msg: { type: "fetch_thumbnail", url: hotUrl } });

  // Add 64 newer URLs while repeatedly accessing hotUrl; LRU retains hotUrl and evicts untouched older entries.
  for (let i = 1; i <= 64; i++) {
    await handleFetchThumbnailRequest({
      helper, popups, port, cache,
      msg: { type: "fetch_thumbnail", url: `https://cdn.example.com/new-${i}.png` },
    });
    if (i % 16 === 0) {
      await handleFetchThumbnailRequest({ helper, popups, port, cache, msg: { type: "fetch_thumbnail", url: hotUrl } });
    }
  }

  assert.equal(cache.size, 64);
  assert.equal(cache.has(hotUrl), true, "frequently accessed URL must remain in LRU cache");
  assert.equal(cache.has("https://cdn.example.com/new-1.png"), false, "oldest untouched URL must be evicted");

  const callsBeforeHit = helperCalls.length;
  await handleFetchThumbnailRequest({ helper, popups, port, cache, msg: { type: "fetch_thumbnail", url: hotUrl } });
  assert.equal(helperCalls.length, callsBeforeHit, "hotUrl hit must not re-fetch from helper");
});

test("handleFetchThumbnailRequest prunes a port that throws on postMessage", async () => {
  const sampleData = "data:image/png;base64,iVBORw0KGgo=";
  const helper = {
    status: { status: "ok" },
    request: () => Promise.resolve({ ok: true, dataUrl: sampleData }),
  };
  const brokenPort = {
    postMessage() {
      throw new Error("Disconnected");
    },
  };
  const popups = new Map([[brokenPort, 1]]);

  const result = await handleFetchThumbnailRequest({
    helper,
    popups,
    port: brokenPort,
    msg: { type: "fetch_thumbnail", url: "https://cdn.example.com/thumb.png" },
  });

  assert.equal(result, sampleData);
  assert.equal(popups.has(brokenPort), false);
});

test("handleFetchThumbnailRequest skips postMessage when port is absent from popups", async () => {
  const sampleData = "data:image/png;base64,iVBORw0KGgo=";
  let resolveRequest;
  let markStarted;
  const started = new Promise((resolve) => {
    markStarted = resolve;
  });
  const helper = {
    status: { status: "ok" },
    request: () => {
      markStarted();
      return new Promise((resolve) => {
        resolveRequest = resolve;
      });
    },
  };

  let called = 0;
  const port = {
    postMessage() {
      called++;
    },
  };

  // Absent before request (early-return path).
  const emptyPopups = new Map();
  const rejectedResult = await handleFetchThumbnailRequest({
    helper,
    popups: emptyPopups,
    port,
    msg: { type: "fetch_thumbnail", url: "http://127.0.0.1/internal.png" },
  });
  assert.equal(rejectedResult, null);
  assert.equal(called, 0);

  // Disconnected while fetch is in flight.
  const popups = new Map([[port, 1]]);
  const pending = handleFetchThumbnailRequest({
    helper,
    popups,
    port,
    msg: { type: "fetch_thumbnail", url: "https://cdn.example.com/inflight.png" },
  });
  await started;
  popups.delete(port);
  resolveRequest({ ok: true, dataUrl: sampleData });

  const inflightResult = await pending;
  assert.equal(inflightResult, sampleData);
  assert.equal(called, 0);
});

test("validateTabId validates tab existence and incognito context", async () => {
  const getCalls = [];
  const tabsById = new Map([
    [5, { id: 5, incognito: false }],
    [9, { id: 9, incognito: true }],
  ]);
  const getTab = async (id) => {
    getCalls.push(id);
    if (!tabsById.has(id)) throw new Error(`No tab with id: ${id}`);
    return tabsById.get(id);
  };

  assert.equal(await validateTabId(5, { getTab, inIncognitoContext: false }), true);
  assert.equal(await validateTabId(9, { getTab, inIncognitoContext: true }), true);
  assert.equal(await validateTabId(9, { getTab, inIncognitoContext: false }), false);
  assert.equal(await validateTabId(5, { getTab, inIncognitoContext: true }), false);
  assert.equal(await validateTabId(99, { getTab, inIncognitoContext: false }), false);

  const callsBeforeInvalid = getCalls.length;
  for (const invalid of [-1, NaN, 1.5, null, undefined, "5"]) {
    assert.equal(await validateTabId(invalid, { getTab, inIncognitoContext: false }), false);
  }
  assert.equal(getCalls.length, callsBeforeInvalid);
});

test("createPopupMessageHandler validates tabId on subscribe, download, and reprobe", async () => {
  const tabs = new TabStore();
  tabs.addSite(5, {
    url: "https://example.com/normal",
    pageUrl: "https://example.com/normal",
    referer: null,
    extractor: "Generic",
  });
  tabs.addSite(9, {
    url: "https://example.com/private",
    pageUrl: "https://example.com/private",
    referer: null,
    extractor: "Generic",
  });

  const startedDownloads = [];
  const probed = [];
  const storage = { get: async () => ({}), set: async () => {} };
  const downloads = new DownloadStore({ storage, now: () => 1000 });
  const helper = { status: { status: "ok", message: null, fix: null }, request: async () => ({ ok: true }) };
  const popups = new Map();
  const stateFor = (tabId, items = tabs.items(tabId)) =>
    buildPopupState({ helper: helper.status, items, downloads: downloads.list() });

  const knownTabs = new Map([
    [5, { id: 5, incognito: false }],
    [9, { id: 9, incognito: true }],
  ]);

  const handlePopup = createPopupMessageHandler({
    popups,
    tabs,
    downloads,
    helper,
    fetchedThumbnails: new Map(),
    stateFor,
    startDownload: (tabId, key, height) => startedDownloads.push({ tabId, key, height }),
    retry: () => {},
    probe: (tabId, item, opts) => probed.push({ tabId, key: item.key, opts }),
    startHelper: () => {},
    getTab: async (id) => {
      if (!knownTabs.has(id)) throw new Error(`No tab with id: ${id}`);
      return knownTabs.get(id);
    },
    inIncognitoContext: false,
  });

  const received = [];
  const port = { postMessage: (msg) => received.push(msg) };
  popups.set(port, null);

  // 1. Subscribing to a valid normal tab succeeds and returns its items.
  await handlePopup(port, { type: "subscribe", tabId: 5 });
  assert.equal(popups.get(port), 5);
  assert.equal(received.at(-1).items.length, 1);
  assert.equal(received.at(-1).items[0].key, "https://example.com/normal");

  // 2. Subscribing to a cross-context Private tab returns empty items and binds to -1.
  await handlePopup(port, { type: "subscribe", tabId: 9 });
  assert.equal(popups.get(port), -1);
  assert.deepEqual(received.at(-1).items, []);

  // 3. Subscribing to a non-existent tab returns empty items without throwing.
  await handlePopup(port, { type: "subscribe", tabId: 404 });
  assert.equal(popups.get(port), -1);
  assert.deepEqual(received.at(-1).items, []);

  // 4. Download and reprobe refuse cross-context and non-existent tabIds.
  await handlePopup(port, { type: "download", tabId: 9, key: "https://example.com/private", height: 1080 });
  await handlePopup(port, { type: "download", tabId: 404, key: "https://example.com/missing", height: 1080 });
  await handlePopup(port, { type: "reprobe", tabId: 9, key: "https://example.com/private" });
  await handlePopup(port, { type: "reprobe", tabId: 404, key: "https://example.com/missing" });
  assert.deepEqual(startedDownloads, []);
  assert.deepEqual(probed, []);

  // 5. Download and reprobe succeed for a valid same-context tabId.
  await handlePopup(port, { type: "download", tabId: 5, key: "https://example.com/normal", height: 720 });
  await handlePopup(port, { type: "reprobe", tabId: 5, key: "https://example.com/normal" });
  assert.deepEqual(startedDownloads, [{ tabId: 5, key: "https://example.com/normal", height: 720 }]);
  assert.deepEqual(probed, [{ tabId: 5, key: "https://example.com/normal", opts: { priority: true } }]);

  // 6. Port disconnecting before subscribe resolves is not re-added or sent state.
  let resolveSlowTab;
  const slowPortMessages = [];
  const slowPort = { postMessage: (msg) => slowPortMessages.push(msg) };
  popups.set(slowPort, null);
  const slowHandler = createPopupMessageHandler({
    popups,
    tabs,
    downloads,
    helper,
    fetchedThumbnails: new Map(),
    stateFor,
    startDownload: () => {},
    retry: () => {},
    probe: () => {},
    startHelper: () => {},
    getTab: () => new Promise((resolve) => { resolveSlowTab = resolve; }),
    inIncognitoContext: false,
  });
  const pendingSub = slowHandler(slowPort, { type: "subscribe", tabId: 5 });
  popups.delete(slowPort);
  resolveSlowTab({ id: 5, incognito: false });
  await pendingSub;
  assert.equal(popups.has(slowPort), false);
  assert.deepEqual(slowPortMessages, []);
});

test("createPopupMessageHandler delegates download, cancel, and retry to downloadController and replies on dropped requests", async () => {
  const tabs = new TabStore();
  const storage = { get: async () => ({}), set: async () => {} };
  const downloads = new DownloadStore({ storage, now: () => 1000 });
  const helper = { status: { status: "ok", message: null, fix: null }, request: async () => ({ ok: true }) };
  const popups = new Map();
  const stateFor = (tabId, items = tabs.items(tabId)) =>
    buildPopupState({ helper: helper.status, items, downloads: downloads.list() });

  const calls = [];
  let startResult = null;
  let retryResult = false;
  const downloadController = {
    async startDownload(tabId, key, height) {
      calls.push({ op: "download", tabId, key, height });
      return startResult;
    },
    cancel(downloadId) {
      calls.push({ op: "cancel", downloadId });
      return Promise.resolve();
    },
    retry(downloadId) {
      calls.push({ op: "retry", downloadId });
      return retryResult;
    },
  };

  const handlePopup = createPopupMessageHandler({
    popups,
    tabs,
    downloads,
    downloadController,
    helper,
    fetchedThumbnails: new Map(),
    stateFor,
    probe: () => {},
    startHelper: () => {},
    getTab: async (id) => ({ id, incognito: false }),
    inIncognitoContext: false,
  });

  const received = [];
  const port = { postMessage: (msg) => received.push(msg) };
  popups.set(port, 5);

  // Dropped download posts state back to release popup's double-click guard.
  await handlePopup(port, { type: "download", tabId: 5, key: "k1", height: 1080 });
  assert.equal(received.length, 1);
  assert.equal(received[0].type, "state");

  // Accepted download does not send an extra state reply.
  startResult = { downloadId: "dl-1" };
  await handlePopup(port, { type: "download", tabId: 5, key: "k1", height: 1080 });
  assert.equal(received.length, 1);

  // Cancel delegates to downloadController.cancel.
  await handlePopup(port, { type: "cancel", downloadId: "dl-1" });

  // Dropped retry posts state back; accepted retry does not.
  await handlePopup(port, { type: "retry", downloadId: "dl-1" });
  assert.equal(received.length, 2);
  retryResult = true;
  await handlePopup(port, { type: "retry", downloadId: "dl-1" });
  assert.equal(received.length, 2);

  assert.deepEqual(calls, [
    { op: "download", tabId: 5, key: "k1", height: 1080 },
    { op: "download", tabId: 5, key: "k1", height: 1080 },
    { op: "cancel", downloadId: "dl-1" },
    { op: "retry", downloadId: "dl-1" },
    { op: "retry", downloadId: "dl-1" },
  ]);
});

test("handleCancelRequest skips helper.request when markCancelling returns false", async () => {
  const storage = { get: async () => ({}), set: async () => {} };
  const downloads = new DownloadStore({ storage, now: () => 1000 });
  downloads.create({
    item: fullItem(),
    tabId: 1,
    height: 1080,
    request: { downloadId: "dl-done", url: "https://cdn.example.com/live/master.m3u8", kind: "stream" },
  });
  downloads.apply({ event: "done", downloadId: "dl-done", path: "/tmp/done.mp4" });

  downloads.create({
    item: fullItem(),
    tabId: 1,
    height: 1080,
    request: { downloadId: "dl-cancelling", url: "https://cdn.example.com/live/master.m3u8", kind: "stream" },
  });
  downloads.markCancelling("dl-cancelling");

  const received = [];
  const port = { postMessage: (msg) => received.push(msg) };
  const popups = new Map([[port, 1]]);
  const calls = [];
  const helper = {
    request(type, fields) {
      calls.push({ type, fields });
      return Promise.resolve({ ok: true });
    },
  };

  for (const downloadId of ["dl-unknown", "dl-done", "dl-cancelling"]) {
    await handleCancelRequest({
      downloads,
      helper,
      popups,
      port,
      msg: { type: "cancel", downloadId },
      warn: () => {},
    });
  }

  assert.deepEqual(calls, []);
  assert.deepEqual(received, []);
});

test("handleCancelRequest delegates to downloadController and posts cancel_error on rejection", async () => {
  const received = [];
  const warnings = [];
  const port = { postMessage: (msg) => received.push(msg) };
  const popups = new Map([[port, 1]]);
  const cancelledIds = [];
  const downloadController = {
    cancel(downloadId) {
      cancelledIds.push(downloadId);
      return Promise.reject(new Error("Cancel failed"));
    },
  };

  await handleCancelRequest({
    downloadController,
    popups,
    port,
    msg: { type: "cancel", downloadId: "dl-77" },
    warn: (...args) => warnings.push(args),
  });

  assert.deepEqual(cancelledIds, ["dl-77"]);
  assert.deepEqual(received, [{ type: "cancel_error", downloadId: "dl-77", message: "Cancel failed" }]);
  assert.equal(warnings.length, 1);
});

test("postToPopup delivers messages, catches disconnected-port errors and prunes dead ports, and skips untracked ports", () => {
  const received = [];
  const okPort = { postMessage: (msg) => received.push(msg) };
  const brokenPort = {
    postMessage() {
      throw new Error("Attempting to use a disconnected port object");
    },
  };
  let untrackedCalled = 0;
  const untrackedPort = {
    postMessage() {
      untrackedCalled++;
    },
  };

  const popups = new Map([
    [okPort, 1],
    [brokenPort, 2],
  ]);

  postToPopup(popups, okPort, { type: "state", items: [] });
  assert.deepEqual(received, [{ type: "state", items: [] }]);
  assert.equal(popups.has(okPort), true);

  assert.doesNotThrow(() => {
    postToPopup(popups, brokenPort, { type: "state", items: [] });
  });
  assert.equal(popups.has(brokenPort), false);

  postToPopup(popups, untrackedPort, { type: "state", items: [] });
  assert.equal(untrackedCalled, 0);
});

function createFakePopupPort(name = "popup") {
  const messageListeners = [];
  const disconnectListeners = [];
  const sent = [];
  const port = {
    name,
    postMessage(msg) {
      sent.push(msg);
    },
    onMessage: {
      addListener(fn) {
        messageListeners.push(fn);
      },
    },
    onDisconnect: {
      addListener(fn) {
        disconnectListeners.push(fn);
      },
    },
  };
  return {
    port,
    sent,
    emitMessage(msg) {
      for (const fn of [...messageListeners]) fn(msg);
    },
    disconnect() {
      for (const fn of [...disconnectListeners]) fn();
    },
  };
}

test("createPopupPortConnector gates cold-wake messages behind downloads.load(), preserves order, and avoids false reveal errors", async () => {
  let resolveStorageGet;
  const storage = {
    get() {
      return new Promise((resolve) => {
        resolveStorageGet = resolve;
      });
    },
    async set() {},
  };
  const downloads = new DownloadStore({ storage, now: () => 2000 });
  const downloadsReady = downloads.load();

  const popups = new Map();
  const tabs = new TabStore();
  const actionOrder = [];
  const helper = {
    status: { status: "ok", message: null, fix: null },
    async request(method, params) {
      actionOrder.push({ type: method, ...params });
      return {};
    },
  };
  const downloadController = {
    retry(downloadId) {
      const existing = downloads.get(downloadId);
      actionOrder.push({ type: "retry", downloadId, found: Boolean(existing) });
      return Boolean(existing);
    },
  };
  const stateFor = (tabId, items = tabs.items(tabId)) =>
    buildPopupState({ helper: helper.status, items, downloads: downloads.list() });

  const handlePopup = createPopupMessageHandler({
    popups,
    tabs,
    downloads,
    downloadController,
    helper,
    fetchedThumbnails: new Map(),
    stateFor,
    probe: () => {},
    startHelper: () => {},
    getTab: async (id) => ({ id }),
  });

  const onConnect = createPopupPortConnector({
    popups,
    handlePopup,
    ready: downloadsReady,
  });

  const fake = createFakePopupPort("popup");
  onConnect(fake.port);

  // Send subscribe, reveal, retry, dismiss, and clearFinished before chrome.storage.local.get resolves.
  fake.emitMessage({ type: "subscribe", tabId: 7 });
  fake.emitMessage({ type: "reveal", downloadId: "dl-done" });
  fake.emitMessage({ type: "retry", downloadId: "dl-err" });
  fake.emitMessage({ type: "dismiss", downloadId: "dl-dismiss" });
  fake.emitMessage({ type: "clearFinished" });

  // Nothing runs yet while downloads.load() is pending.
  await Promise.resolve();
  assert.equal(fake.sent.length, 0);
  assert.equal(actionOrder.length, 0);

  // Storage resolves with restored download rows.
  resolveStorageGet({
    downloads: [
      fullDownload({ downloadId: "dl-done", state: "done", path: "/tmp/done.mp4", createdAt: 100 }),
      fullDownload({ downloadId: "dl-err", state: "error", error: "HTTP 500", createdAt: 90 }),
      fullDownload({ downloadId: "dl-dismiss", state: "done", path: "/tmp/dismiss.mp4", createdAt: 80 }),
    ],
  });

  await downloadsReady;
  await new Promise((resolve) => setTimeout(resolve, 0));

  // Initial state arrived with all 3 restored rows, and zero false reveal_error messages were emitted.
  const stateMsgs = fake.sent.filter((m) => m.type === "state");
  assert.equal(stateMsgs.length, 1);
  assert.deepEqual(
    stateMsgs[0].downloads.map((d) => d.downloadId),
    ["dl-done", "dl-err", "dl-dismiss"],
  );
  assert.equal(fake.sent.filter((m) => m.type === "reveal_error").length, 0);

  // Reveal and retry ran in order against restored rows, then dismiss and clearFinished removed finished rows.
  assert.deepEqual(actionOrder, [
    { type: "reveal", path: "/tmp/done.mp4" },
    { type: "retry", downloadId: "dl-err", found: true },
  ]);
  assert.equal(downloads.get("dl-dismiss"), undefined);
  assert.equal(downloads.list().length, 0);
});

test("createPopupPortConnector ignores queued messages for ports closed before ready settles", async () => {
  let resolveReady;
  const ready = new Promise((resolve) => {
    resolveReady = resolve;
  });
  const popups = new Map();
  const handled = [];
  const onConnect = createPopupPortConnector({
    popups,
    handlePopup: (port, msg) => handled.push(msg),
    ready,
  });

  const closedFake = createFakePopupPort("popup");
  const openFake = createFakePopupPort("popup");
  onConnect(closedFake.port);
  onConnect(openFake.port);

  closedFake.emitMessage({ type: "dismiss", downloadId: "dl-1" });
  openFake.emitMessage({ type: "dismiss", downloadId: "dl-2" });
  closedFake.disconnect();

  resolveReady();
  for (let i = 0; i < 5; i++) await Promise.resolve();

  assert.deepEqual(handled, [{ type: "dismiss", downloadId: "dl-2" }]);
  assert.equal(popups.has(closedFake.port), false);
  assert.equal(popups.has(openFake.port), true);
});

test("createPopupPortConnector settles even if ready barrier rejects so popup messages never hang", async () => {
  const popups = new Map();
  const handled = [];
  const onConnect = createPopupPortConnector({
    popups,
    handlePopup: (port, msg) => handled.push(msg),
    ready: Promise.reject(new Error("storage failed")),
  });

  const fake = createFakePopupPort("popup");
  onConnect(fake.port);
  fake.emitMessage({ type: "subscribe", tabId: 7 });
  fake.emitMessage({ type: "clearFinished" });

  for (let i = 0; i < 5; i++) await Promise.resolve();
  assert.deepEqual(handled, [
    { type: "subscribe", tabId: 7 },
    { type: "clearFinished" },
  ]);
});
