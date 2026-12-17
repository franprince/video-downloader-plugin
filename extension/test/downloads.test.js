import { test } from "node:test";
import assert from "node:assert/strict";
import { createCookieCollector, createCookieStoreCache } from "../lib/cookie-store.js";
import { DownloadStore, createDownloadController, resolveDownloadHeight } from "../lib/downloads.js";
import { TabStore } from "../lib/tabs.js";
import { tick } from "./helpers/async.js";

class FakeStorage {
  constructor(data = {}) { this.data = structuredClone(data); }
  async get(key) { return key in this.data ? { [key]: structuredClone(this.data[key]) } : {}; }
  async set(obj) { Object.assign(this.data, structuredClone(obj)); }
}

const ITEM = {
  key: "https://vimeo.com/1", source: "site", kind: "site", url: "https://vimeo.com/1", title: "https://vimeo.com/1",
  thumbnail: null, info: { title: "My clip", thumbnail: "https://i/t.jpg", duration: 245, heights: [1080, 720] },
};

function setup(data) {
  let clock = 1000;
  const storage = new FakeStorage(data);
  const store = new DownloadStore({ storage, now: () => ++clock });
  let n = 0;
  const create = (extra = {}) => {
    n += 1;
    return store.create({ item: ITEM, tabId: 3, height: null,
      request: { downloadId: `d${n}`, url: ITEM.url, kind: "site", ...extra } });
  };
  return { store, storage, create };
}

test("create then progress, merging, done", async () => {
  const { store, storage, create } = setup();
  const d = create();
  assert.equal(d.downloadId, "d1");
  assert.equal(d.state, "downloading");
  assert.equal(d.title, "My clip");
  assert.equal(d.thumbnail, "https://i/t.jpg");
  assert.equal(d.duration, 245);
  assert.equal(d.itemKey, ITEM.key);
  assert.equal(d.tabId, 3);
  assert.equal("tag" in d, false);
  assert.equal("eta" in d, false);
  store.apply({ event: "progress", downloadId: "d1", percent: 42.5, speed: 1500000, eta: 30 });
  assert.equal(store.get("d1").percent, 42.5);
  assert.equal(store.get("d1").speed, 1500000);
  assert.equal("tag" in store.get("d1"), false);
  assert.equal("eta" in store.get("d1"), false);
  store.apply({ event: "merging", downloadId: "d1" });
  assert.equal(store.get("d1").state, "merging");
  store.apply({ event: "done", downloadId: "d1", path: "/home/fran/Descargas/My clip.mp4" });
  assert.equal(store.get("d1").state, "done");
  assert.equal(store.get("d1").percent, 100);
  await tick();
  assert.deepEqual(storage.data.downloads.map((x) => [x.downloadId, x.path]), [["d1", "/home/fran/Descargas/My clip.mp4"]]);
  assert.equal("tag" in storage.data.downloads[0], false);
  assert.equal("eta" in storage.data.downloads[0], false);
});

test("error persisted with message", async () => {
  const { store, storage, create } = setup();
  create();
  store.apply({ event: "error", downloadId: "d1", message: "HTTP Error 403" });
  assert.equal(store.get("d1").state, "error");
  assert.equal(store.get("d1").error, "HTTP Error 403");
  await tick();
  assert.equal(storage.data.downloads[0].error, "HTTP Error 403");
});

test("cancelled removes", () => {
  const { store, create } = setup();
  create();
  store.apply({ event: "cancelled", downloadId: "d1" });
  assert.equal(store.get("d1"), undefined);
  assert.deepEqual(store.list(), []);
});

test("dismiss removes and persists", async () => {
  const { store, storage, create } = setup();
  create();
  store.apply({ event: "done", downloadId: "d1", path: "/x.mp4" });
  store.dismiss("d1");
  await tick();
  assert.deepEqual(store.list(), []);
  assert.deepEqual(storage.data.downloads, []);
});

test("clearFinished removes done and error downloads, persists empty list, and preserves active downloads", async () => {
  const { store, storage, create } = setup();
  create(); // d1: downloading
  create(); // d2: merging
  create(); // d3: done
  create(); // d4: error
  store.apply({ event: "merging", downloadId: "d2" });
  store.apply({ event: "done", downloadId: "d3", path: "/x3.mp4" });
  store.apply({ event: "error", downloadId: "d4", message: "boom" });
  await tick();
  assert.equal(storage.data.downloads.length, 2);

  let changes = 0;
  store.onChange(() => changes++);
  store.clearFinished();
  await tick();

  assert.equal(changes, 1);
  assert.deepEqual(store.list().map((d) => [d.downloadId, d.state]), [
    ["d2", "merging"],
    ["d1", "downloading"],
  ]);
  assert.deepEqual(storage.data.downloads, []);

  // Calling clearFinished again when no finished downloads exist is a no-op.
  store.clearFinished();
  assert.equal(changes, 1);
});

test("keeps last 20 finished", async () => {
  const { store, storage, create } = setup();
  for (let i = 1; i <= 25; i++) {
    create();
    store.apply({ event: "done", downloadId: `d${i}`, path: `/x${i}.mp4` });
  }
  await tick();
  assert.equal(storage.data.downloads.length, 20);
  assert.equal(store.list().length, 20);
  assert.equal(store.list()[0].downloadId, "d25");
  assert.equal(store.list().at(-1).downloadId, "d6");
});

test("list is newest first, active included", () => {
  const { store, create } = setup();
  create();
  create();
  assert.deepEqual(store.list().map((d) => d.downloadId), ["d2", "d1"]);
});

test("load restores finished", async () => {
  const first = setup();
  first.create();
  first.store.apply({ event: "done", downloadId: "d1", path: "/x.mp4" });
  await tick();
  const second = new DownloadStore({ storage: first.storage });
  await second.load();
  assert.equal(second.get("d1").path, "/x.mp4");
});

test("load restores legacy records containing tag and eta", async () => {
  const legacy = {
    downloadId: "legacy-1",
    itemKey: ITEM.key,
    tabId: 3,
    title: "Legacy clip",
    tag: "",
    thumbnail: "https://i/t.jpg",
    duration: 245,
    height: null,
    state: "done",
    percent: 100,
    speed: null,
    eta: 12,
    path: "/legacy.mp4",
    error: null,
    request: { downloadId: "legacy-1", url: ITEM.url, kind: "site" },
    createdAt: 1001,
    finishedAt: 1002,
  };
  const { store } = setup({ downloads: [legacy] });
  await store.load();
  const restored = store.get("legacy-1");
  assert.equal(restored.path, "/legacy.mp4");
  assert.equal(restored.state, "done");
  assert.equal(restored.tag, "");
  assert.equal(restored.eta, 12);
});

test("test_fail_active", () => {
  const { store, create } = setup();
  create();
  create();
  create();
  store.apply({ event: "merging", downloadId: "d2" });
  store.apply({ event: "done", downloadId: "d3", path: "/x.mp4" });
  store.failActive("The helper stopped, so this download stopped.");
  assert.equal(store.get("d1").state, "error");
  assert.equal(store.get("d1").error, "The helper stopped, so this download stopped.");
  assert.equal(store.get("d2").state, "error");
  assert.equal(store.get("d3").state, "done");
});

test("unknown id ignored", () => {
  const { store } = setup();
  store.apply({ event: "done", downloadId: "nope", path: "/x.mp4" });
  assert.deepEqual(store.list(), []);
});

test("onChange fires", () => {
  const { store, create } = setup();
  let calls = 0;
  store.onChange(() => calls++);
  create();
  store.apply({ event: "progress", downloadId: "d1", percent: 1, speed: null, eta: null });
  assert.equal(calls, 2);
});

test("onChange passes progress metadata only on steady-state downloading ticks", () => {
  const { store, create } = setup();
  const changes = [];
  store.onChange((change) => changes.push(change));

  create();
  store.apply({ event: "progress", downloadId: "d1", percent: 25.5, speed: 1_500_000, eta: 10 });
  store.apply({ event: "progress", downloadId: "d1", percent: 50, speed: null });
  store.apply({ event: "merging", downloadId: "d1" });
  // Out-of-order progress after merging transitions state back to downloading -> full change.
  store.apply({ event: "progress", downloadId: "d1", percent: 60, speed: 900_000 });
  // Subsequent steady-state progress tick emits progress metadata again.
  store.apply({ event: "progress", downloadId: "d1", percent: 75, speed: 1_200_000 });
  store.apply({ event: "done", downloadId: "d1", path: "/x.mp4" });
  store.dismiss("d1");

  create();
  store.apply({ event: "error", downloadId: "d2", message: "boom" });
  create();
  store.apply({ event: "cancelled", downloadId: "d3" });
  create();
  store.failActive("helper stopped");

  assert.deepEqual(changes, [
    undefined, // create d1
    { type: "progress", downloadId: "d1", percent: 25.5, speed: 1_500_000 },
    { type: "progress", downloadId: "d1", percent: 50, speed: null },
    undefined, // merging
    undefined, // out-of-order progress from merging -> downloading
    { type: "progress", downloadId: "d1", percent: 75, speed: 1_200_000 },
    undefined, // done
    undefined, // dismiss
    undefined, // create d2
    undefined, // error
    undefined, // create d3
    undefined, // cancelled
    undefined, // create d4
    undefined, // failActive
  ]);
});

test("cookies are never kept in the stored request", async () => {
  const { storage, create } = setup();
  const d = create({ cookies: [{ name: "sid", value: "secret" }] });
  assert.equal("cookies" in d.request, false);
  assert.equal(d.request.url, ITEM.url);
  await tick();
  assert.equal(JSON.stringify(storage.data).includes("secret"), false);
});

test("resolveDownloadHeight prefers explicit height, falls back to top probed height, then null", () => {
  const probed = { ...ITEM, info: { ...ITEM.info, heights: [2160, 1080, 720] } };
  const unprobed = { ...ITEM, info: { ...ITEM.info, heights: [] } };
  const missingInfo = { ...ITEM, info: null };

  assert.equal(resolveDownloadHeight(probed, 1080), 1080);
  assert.equal(resolveDownloadHeight(probed, null), 2160);
  assert.equal(resolveDownloadHeight(probed, undefined), 2160);
  assert.equal(resolveDownloadHeight(unprobed, null), null);
  assert.equal(resolveDownloadHeight(missingInfo, null), null);
});

test("default download stores top probed height while keeping request.height null across lifecycle and retry", async () => {
  const { store, storage } = setup();
  const probedItem = {
    ...ITEM,
    key: "https://www.youtube.com/watch?v=4k",
    url: "https://www.youtube.com/watch?v=4k",
    info: { ...ITEM.info, title: "4K Demo", heights: [2160, 1080, 720] },
  };
  const request = { downloadId: "d-default", url: probedItem.url, kind: "site", height: null };
  const d = store.create({
    item: probedItem,
    tabId: 3,
    height: resolveDownloadHeight(probedItem, null),
    request,
  });

  assert.equal(d.height, 2160);
  assert.equal(d.request.height, null);

  store.apply({ event: "merging", downloadId: "d-default" });
  assert.equal(store.get("d-default").height, 2160);
  assert.equal(store.get("d-default").request.height, null);

  store.apply({ event: "error", downloadId: "d-default", message: "network timeout" });
  await tick();
  assert.equal(store.get("d-default").height, 2160);
  assert.equal(store.get("d-default").request.height, null);
  assert.equal(storage.data.downloads[0].height, 2160);
  assert.equal(storage.data.downloads[0].request.height, null);

  // Retry preserves concrete display height and unconstrained request.height: null.
  const old = store.get("d-default");
  const retryRequest = { ...old.request, downloadId: "d-retry" };
  store.dismiss("d-default");
  const retryItem = {
    key: old.itemKey,
    title: old.title,
    thumbnail: old.thumbnail,
    info: { title: old.title, thumbnail: old.thumbnail, duration: old.duration },
  };
  const retried = store.create({ item: retryItem, tabId: old.tabId, height: old.height, request: retryRequest });
  assert.equal(retried.height, 2160);
  assert.equal(retried.request.height, null);

  store.apply({ event: "done", downloadId: "d-retry", path: "/downloads/4K Demo.mp4" });
  await tick();
  assert.equal(storage.data.downloads[0].height, 2160);
  assert.equal(storage.data.downloads[0].request.height, null);
});

test("explicit height selection and empty heights behave as expected", () => {
  const { store } = setup();
  const probedItem = { ...ITEM, info: { ...ITEM.info, heights: [2160, 1080, 720] } };
  const explicit = store.create({
    item: probedItem,
    tabId: 3,
    height: resolveDownloadHeight(probedItem, 1080),
    request: { downloadId: "d-explicit", url: probedItem.url, kind: "site", height: 1080 },
  });
  assert.equal(explicit.height, 1080);
  assert.equal(explicit.request.height, 1080);

  const emptyHeightsItem = { ...ITEM, info: { ...ITEM.info, heights: [] } };
  const fallback = store.create({
    item: emptyHeightsItem,
    tabId: 3,
    height: null,
    request: { downloadId: "d-fallback", url: emptyHeightsItem.url, kind: "site", height: null },
  });
  assert.equal(fallback.height, null);
  assert.equal(fallback.request.height, null);
});

test("replace atomically removes old download, inserts replacement, strips cookies, persists, and emits one onChange", async () => {
  const { store, storage, create } = setup();
  create(); // d1
  store.apply({ event: "error", downloadId: "d1", message: "HTTP Error 403" });
  await tick();
  assert.deepEqual(storage.data.downloads.map((d) => d.downloadId), ["d1"]);

  const changes = [];
  store.onChange((change) => changes.push(change));

  const replaced = store.replace("d1", {
    item: ITEM,
    tabId: 3,
    height: 720,
    request: {
      downloadId: "d2",
      url: ITEM.url,
      kind: "site",
      cookies: [{ name: "sid", value: "secret" }],
    },
  });
  await tick();

  assert.equal(changes.length, 1);
  assert.equal(changes[0], undefined);
  assert.equal(store.get("d1"), undefined);
  assert.equal(store.get("d2"), replaced);
  assert.equal(replaced.downloadId, "d2");
  assert.equal(replaced.itemKey, ITEM.key);
  assert.equal(replaced.state, "downloading");
  assert.equal(replaced.height, 720);
  assert.equal("cookies" in replaced.request, false);
  assert.deepEqual(store.list().map((d) => d.downloadId), ["d2"]);
  assert.deepEqual(storage.data.downloads, []);
  assert.equal(JSON.stringify(storage.data).includes("secret"), false);
});

test("replace with unknown oldDownloadId inserts new download without persisting and emits one onChange", async () => {
  let setCalls = 0;
  const storage = {
    async get() { return {}; },
    async set() { setCalls += 1; },
  };
  let clock = 1000;
  const store = new DownloadStore({ storage, now: () => ++clock });

  const changes = [];
  store.onChange((change) => changes.push(change));

  const d = store.replace("missing", {
    item: ITEM,
    tabId: 3,
    height: null,
    request: { downloadId: "d1", url: ITEM.url, kind: "site" },
  });
  await tick();

  assert.equal(changes.length, 1);
  assert.equal(changes[0], undefined);
  assert.equal(setCalls, 0);
  assert.equal(store.get("d1"), d);
});

test("markCancelling and revertCancelling transition active downloads and restore prior state", () => {
  const { store, create } = setup();
  create(); // d1: downloading
  create(); // d2: merging
  create(); // d3: done
  store.apply({ event: "merging", downloadId: "d2" });
  store.apply({ event: "done", downloadId: "d3", path: "/x3.mp4" });

  const changes = [];
  store.onChange((change) => changes.push(change));

  assert.equal(store.markCancelling("d1"), true);
  assert.equal(store.get("d1").state, "cancelling");
  assert.equal(store.get("d1").cancellingFrom, "downloading");
  assert.equal(store.markCancelling("d2"), true);
  assert.equal(store.get("d2").state, "cancelling");
  assert.equal(store.get("d2").cancellingFrom, "merging");

  // Non-active or already-cancelling downloads return false without emitting changes.
  assert.equal(store.markCancelling("d1"), false);
  assert.equal(store.markCancelling("d3"), false);
  assert.equal(store.markCancelling("missing"), false);
  assert.equal(changes.length, 2);

  // Rollback restores each download to its prior active state and clears cancellingFrom.
  assert.equal(store.revertCancelling("d1"), true);
  assert.equal(store.get("d1").state, "downloading");
  assert.equal("cancellingFrom" in store.get("d1"), false);
  assert.equal(store.revertCancelling("d2"), true);
  assert.equal(store.get("d2").state, "merging");
  assert.equal("cancellingFrom" in store.get("d2"), false);
  assert.equal(store.revertCancelling("d1"), false);
  assert.equal(store.revertCancelling("missing"), false);
  assert.equal(changes.length, 4);
});

test("late progress and merging events are ignored while cancelling, while terminal events apply", async () => {
  const { store, storage, create } = setup();
  create(); // d1 -> done
  create(); // d2 -> error
  create(); // d3 -> cancelled
  store.apply({ event: "progress", downloadId: "d1", percent: 52, speed: 3_200_000 });
  store.markCancelling("d1");
  store.markCancelling("d2");
  store.markCancelling("d3");

  const changes = [];
  store.onChange((change) => changes.push(change));

  // Late progress and merging events do not overwrite cancelling or emit change events.
  store.apply({ event: "progress", downloadId: "d1", percent: 80, speed: 5_000_000 });
  store.apply({ event: "merging", downloadId: "d1" });
  assert.equal(store.get("d1").state, "cancelling");
  assert.equal(store.get("d1").percent, 52);
  assert.equal(store.get("d1").speed, 3_200_000);
  assert.equal(changes.length, 0);

  // Terminal events override cancelling cleanly and clear cancellingFrom.
  store.apply({ event: "done", downloadId: "d1", path: "/finished.mp4" });
  assert.equal(store.get("d1").state, "done");
  assert.equal(store.get("d1").path, "/finished.mp4");
  assert.equal("cancellingFrom" in store.get("d1"), false);

  store.apply({ event: "error", downloadId: "d2", message: "Process crashed" });
  assert.equal(store.get("d2").state, "error");
  assert.equal(store.get("d2").error, "Process crashed");
  assert.equal("cancellingFrom" in store.get("d2"), false);

  store.apply({ event: "cancelled", downloadId: "d3" });
  assert.equal(store.get("d3"), undefined);

  assert.equal(changes.length, 3);
  await tick();
  assert.deepEqual(
    storage.data.downloads.map((x) => [x.downloadId, x.state]),
    [["d2", "error"], ["d1", "done"]],
  );
  for (const saved of storage.data.downloads) {
    assert.equal("cancellingFrom" in saved, false);
  }
});

test("failActive transitions cancelling downloads to error", () => {
  const { store, create } = setup();
  create(); // d1: cancelling
  create(); // d2: done
  store.markCancelling("d1");
  store.apply({ event: "done", downloadId: "d2", path: "/x2.mp4" });

  store.failActive("The helper stopped, so this download stopped.");
  assert.equal(store.get("d1").state, "error");
  assert.equal(store.get("d1").error, "The helper stopped, so this download stopped.");
  assert.equal("cancellingFrom" in store.get("d1"), false);
  assert.equal(store.get("d2").state, "done");
});

test("createDownloadController records cookieStoreId/incognito and fails closed on retry after Private tab and store close", async () => {
  let activeStores = [
    { id: "0", tabIds: [1] },
    { id: "1", tabIds: [10] },
  ];
  const cookieStoreCache = createCookieStoreCache({
    getAllCookieStores: async () => activeStores.map((s) => ({ id: s.id, tabIds: [...s.tabIds] })),
  });
  const getAllCalls = [];
  const collectCookies = createCookieCollector({
    cookieStoreCache,
    getAllCookies: async (details) => {
      getAllCalls.push(details);
      if (details.storeId === "0") {
        return [{ name: "sid", value: "normal-profile-cookie", domain: "vimeo.com", path: "/", secure: true }];
      }
      if (details.storeId === "1") {
        return [{ name: "sid", value: "private-profile-cookie", domain: "vimeo.com", path: "/", secure: true }];
      }
      return [];
    },
  });

  const tabs = new TabStore();
  tabs.addSite(10, { url: "https://vimeo.com/1", pageUrl: "https://vimeo.com/1", referer: null, extractor: "Vimeo" });
  tabs.setProbe(10, "https://vimeo.com/1", {
    ok: true,
    info: { title: "Private Clip", thumbnail: null, duration: 60, heights: [720], useCookies: true },
  });

  const storage = new FakeStorage();
  const downloads = new DownloadStore({ storage });
  const helperRequests = [];
  const helper = {
    async request(method, payload) {
      helperRequests.push({ method, payload });
      return {};
    },
  };

  let seq = 0;
  const controller = createDownloadController({
    tabs,
    downloads,
    helper,
    collectCookies,
    resolveTabContext: async (tabId) => ({
      cookieStoreId: await cookieStoreCache.get(tabId),
      incognito: tabId === 10,
    }),
    randomUUID: () => `dl-${++seq}`,
  });

  // Start download in Private tab 10.
  await controller.startDownload(10, "https://vimeo.com/1", 720);
  const initial = downloads.get("dl-1");
  assert.equal(initial.request.cookieStoreId, "1");
  assert.equal(initial.request.incognito, true);
  assert.equal("cookies" in initial.request, false);
  assert.equal(helperRequests.length, 1);
  assert.deepEqual(helperRequests[0].payload.cookies.map((c) => c.value), ["private-profile-cookie"]);
  assert.ok(getAllCalls.every((c) => c.storeId === "1"));

  // Download fails, and then the Private tab AND Private window close.
  downloads.apply({ event: "error", downloadId: "dl-1", message: "network error" });
  await tick();
  assert.equal(JSON.stringify(storage.data).includes("private-profile-cookie"), false);
  assert.equal(storage.data.downloads[0].request.cookieStoreId, "1");
  assert.equal(storage.data.downloads[0].request.incognito, true);

  cookieStoreCache.clear(10);
  tabs.removeTab(10);
  activeStores = [{ id: "0", tabIds: [1] }];
  getAllCalls.length = 0;

  // Retrying after the Private store is gone must fail closed with [] and never read normal store "0".
  await controller.retry("dl-1");
  assert.equal(getAllCalls.length, 0);
  assert.equal(helperRequests.length, 2);
  assert.deepEqual(helperRequests[1].payload.cookies, []);
  assert.equal(helperRequests[1].payload.cookieStoreId, "1");
  assert.equal(helperRequests[1].payload.incognito, true);
});

test("createDownloadController retry reads recorded Private store when original tab closed but store remains active", async () => {
  let activeStores = [
    { id: "0", tabIds: [1] },
    { id: "1", tabIds: [10, 11] },
  ];
  const cookieStoreCache = createCookieStoreCache({
    getAllCookieStores: async () => activeStores.map((s) => ({ id: s.id, tabIds: [...s.tabIds] })),
  });
  const getAllCalls = [];
  const collectCookies = createCookieCollector({
    cookieStoreCache,
    getAllCookies: async (details) => {
      getAllCalls.push(details);
      if (details.storeId === "1") {
        return [{ name: "sid", value: "still-active-private", domain: "vimeo.com", path: "/", secure: true }];
      }
      return [{ name: "sid", value: "normal-secret", domain: "vimeo.com", path: "/", secure: true }];
    },
  });

  const tabs = new TabStore();
  tabs.addSite(10, { url: "https://vimeo.com/2", pageUrl: "https://vimeo.com/2", referer: null, extractor: "Vimeo" });
  tabs.setProbe(10, "https://vimeo.com/2", {
    ok: true,
    info: { title: "Private Clip 2", thumbnail: null, duration: 30, heights: [1080], useCookies: true },
  });

  const downloads = new DownloadStore({ storage: new FakeStorage() });
  const helperRequests = [];
  let seq = 0;
  const controller = createDownloadController({
    tabs,
    downloads,
    helper: {
      async request(method, payload) {
        helperRequests.push({ method, payload });
        return {};
      },
    },
    collectCookies,
    resolveTabContext: async (tabId) => ({
      cookieStoreId: await cookieStoreCache.get(tabId),
      incognito: tabId === 10,
    }),
    randomUUID: () => `dl-${++seq}`,
  });

  await controller.startDownload(10, "https://vimeo.com/2", 1080);
  downloads.apply({ event: "error", downloadId: "dl-1", message: "timeout" });

  // Original Private tab 10 closes, but Private tab 11 keeps store "1" alive.
  cookieStoreCache.clear(10);
  tabs.removeTab(10);
  activeStores = [
    { id: "0", tabIds: [1] },
    { id: "1", tabIds: [11] },
  ];
  getAllCalls.length = 0;

  await controller.retry("dl-1");
  assert.ok(getAllCalls.length > 0);
  assert.ok(getAllCalls.every((c) => c.storeId === "1"));
  assert.deepEqual(helperRequests[1].payload.cookies.map((c) => c.value), ["still-active-private"]);
});
