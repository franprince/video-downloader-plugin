import { test } from "node:test";
import assert from "node:assert/strict";
import { createCookieCollector, createCookieStoreCache } from "../lib/cookie-store.js";
import { createDownloadController } from "../lib/download-controller.js";
import { DownloadStore } from "../lib/downloads.js";
import { TabStore } from "../lib/tabs.js";
import { deferred, tick } from "./helpers/async.js";

function makeHarness({ collectCookiesImpl, helperRequestImpl, resolveTabContext } = {}) {
  const tabs = new TabStore();
  let clock = 1000;
  const storage = { get: async () => ({}), set: async () => {} };
  const downloads = new DownloadStore({ storage, now: () => ++clock });
  const cookieCalls = [];
  const helperCalls = [];
  let uuidSeq = 0;

  const helper = {
    request(type, payload) {
      helperCalls.push({ type, payload });
      if (helperRequestImpl) return helperRequestImpl(type, payload);
      return Promise.resolve({});
    },
  };

  const collectCookies = async (req) => {
    cookieCalls.push(req);
    if (collectCookiesImpl) return collectCookiesImpl(req);
    return [{ name: "sid", value: "abc" }];
  };

  const controller = createDownloadController({
    tabs,
    downloads,
    helper,
    collectCookies,
    resolveTabContext,
    randomUUID: () => `dl-${++uuidSeq}`,
  });

  const addReadyItem = (tabId, url, infoOverrides = {}) => {
    tabs.addSite(tabId, { url, pageUrl: url, referer: null, extractor: "Vimeo" });
    tabs.setProbe(tabId, url, {
      ok: true,
      info: {
        isPlaylist: false,
        title: "Sample Clip",
        thumbnail: "https://cdn.example.com/t.jpg",
        duration: 120,
        extractor: "Vimeo",
        live: false,
        drm: false,
        heights: [1080, 720],
        childUrls: [],
        useCookies: false,
        ...infoOverrides,
      },
    });
  };

  return { tabs, downloads, helper, controller, cookieCalls, helperCalls, addReadyItem };
}

test("startDownload deduplicates rapid calls for the same active itemKey", async () => {
  const { downloads, controller, helperCalls, addReadyItem } = makeHarness();
  const url = "https://vimeo.com/100";
  addReadyItem(1, url);

  // Two clicks in the same moment: both wait for the tab lookup, only one creates a row.
  const [first, second] = await Promise.all([
    controller.startDownload(1, url, null),
    controller.startDownload(1, url, 720),
  ]);
  await tick();

  assert.ok(first);
  assert.equal(second, null);
  assert.equal(downloads.list().length, 1);
  assert.equal(helperCalls.length, 1);
  assert.equal(helperCalls[0].type, "download");
  assert.equal(helperCalls[0].payload.downloadId, "dl-1");

  // Also blocked while merging and cancelling.
  downloads.apply({ event: "merging", downloadId: "dl-1" });
  assert.equal(await controller.startDownload(1, url, null), null);
  downloads.markCancelling("dl-1");
  assert.equal(await controller.startDownload(1, url, null), null);

  // Allowed again once cancelled.
  downloads.apply({ event: "cancelled", downloadId: "dl-1" });
  const third = await controller.startDownload(1, url, 720);
  await tick();
  assert.ok(third);
  assert.equal(third.downloadId, "dl-2");
  assert.equal(helperCalls.length, 2);
});

test("cancel during collectCookies aborts launch locally without helper RPC and suppresses cookie errors", async () => {
  const cookieGate = deferred();
  const { downloads, controller, cookieCalls, helperCalls, addReadyItem } = makeHarness({
    collectCookiesImpl: () => cookieGate.promise,
  });
  const url = "https://vimeo.com/private";
  addReadyItem(2, url, { useCookies: true });

  const started = await controller.startDownload(2, url, null);
  assert.equal(started.downloadId, "dl-1");
  assert.equal(cookieCalls.length, 1);
  assert.equal(helperCalls.length, 0);

  // Cancel while still preparing cookies.
  const cancelled = await controller.cancel("dl-1");
  assert.equal(cancelled, true);
  assert.equal(downloads.get("dl-1"), undefined);
  assert.deepEqual(downloads.list(), []);
  assert.equal(helperCalls.length, 0);

  // Even when collectCookies later resolves, helper "download" must not be sent.
  cookieGate.resolve([{ name: "sid", value: "late" }]);
  await tick();
  assert.equal(helperCalls.length, 0);
  assert.deepEqual(downloads.list(), []);

  // Also verify post-cancel collectCookies rejection is suppressed.
  const failingGate = deferred();
  const h2 = makeHarness({ collectCookiesImpl: () => failingGate.promise });
  h2.addReadyItem(2, url, { useCookies: true });
  await h2.controller.startDownload(2, url, null);
  assert.equal(await h2.controller.cancel("dl-1"), true);
  assert.equal(h2.downloads.get("dl-1"), undefined);

  failingGate.reject(new Error("cookie store unavailable"));
  await tick();
  assert.equal(h2.helperCalls.length, 0);
  assert.deepEqual(h2.downloads.list(), []);
});

test("cancel after dispatch sends helper cancel RPC and reverts cancelling on rejection", async () => {
  let rejectCancel = false;
  const { downloads, controller, helperCalls, addReadyItem } = makeHarness({
    helperRequestImpl: (type) => {
      if (type === "cancel" && rejectCancel) {
        return Promise.reject(new Error("Helper busy"));
      }
      return Promise.resolve({});
    },
  });
  const url = "https://vimeo.com/200";
  addReadyItem(1, url, { useCookies: false });

  await controller.startDownload(1, url, null);
  await tick();
  assert.equal(helperCalls.length, 1);
  assert.equal(helperCalls[0].type, "download");

  // Rejecting cancel reverts cancelling state.
  rejectCancel = true;
  await assert.rejects(() => controller.cancel("dl-1"), /Helper busy/);
  assert.equal(downloads.get("dl-1").state, "downloading");
  assert.equal(helperCalls.filter((c) => c.type === "cancel").length, 1);

  // Subsequent cancel succeeds and leaves download in cancelling state until helper emits cancelled.
  rejectCancel = false;
  assert.equal(await controller.cancel("dl-1"), true);
  assert.equal(downloads.get("dl-1").state, "cancelling");
  assert.equal(helperCalls.filter((c) => c.type === "cancel").length, 2);

  // Calling cancel again while already cancelling returns false without another helper RPC.
  assert.equal(await controller.cancel("dl-1"), false);
  assert.equal(helperCalls.filter((c) => c.type === "cancel").length, 2);
});

test("cancel skips helper RPC for unknown or finished downloads", async () => {
  const { downloads, controller, helperCalls, addReadyItem } = makeHarness();
  const url = "https://vimeo.com/300";
  addReadyItem(1, url);

  await controller.startDownload(1, url, null);
  await tick();
  downloads.apply({ event: "done", downloadId: "dl-1", path: "/tmp/clip.mp4" });

  assert.equal(await controller.cancel("dl-1"), false);
  assert.equal(await controller.cancel("missing"), false);
  assert.equal(helperCalls.filter((c) => c.type === "cancel").length, 0);
});

test("retry deduplicates rapid double-clicks and blocks retry when itemKey is already active", async () => {
  const { downloads, controller, helperCalls, addReadyItem } = makeHarness();
  const url = "https://vimeo.com/400";
  addReadyItem(1, url);

  await controller.startDownload(1, url, 720);
  await tick();
  downloads.apply({ event: "error", downloadId: "dl-1", message: "HTTP 500" });

  const retried1 = controller.retry("dl-1");
  const retried2 = controller.retry("dl-1");
  await tick();

  assert.ok(retried1);
  assert.equal(retried1.downloadId, "dl-2");
  assert.equal(retried2, null);
  assert.equal(downloads.get("dl-1"), undefined);
  assert.equal(downloads.get("dl-2").state, "downloading");
  assert.equal(helperCalls.length, 2);

  // A second failed record with the same itemKey cannot retry while dl-2 is active.
  downloads.create({
    item: { key: url, title: "Sample Clip", info: { title: "Sample Clip" } },
    tabId: 1,
    height: 720,
    request: { downloadId: "dl-old-err", url, kind: "site", height: 720 },
  });
  downloads.apply({ event: "error", downloadId: "dl-old-err", message: "old error" });
  assert.equal(controller.retry("dl-old-err"), null);
  assert.equal(helperCalls.length, 2);
});

test("clear aborts in-flight cookie preparation so helper download is not sent after disconnect", async () => {
  const cookieGate = deferred();
  const { downloads, controller, helperCalls, addReadyItem } = makeHarness({
    collectCookiesImpl: () => cookieGate.promise,
  });
  const url = "https://vimeo.com/500";
  addReadyItem(1, url, { useCookies: true });

  await controller.startDownload(1, url, null);
  controller.clear();
  downloads.failActive("The helper stopped, so this download stopped.");

  cookieGate.resolve([{ name: "sid", value: "abc" }]);
  await tick();

  assert.equal(helperCalls.length, 0);
  assert.equal(downloads.get("dl-1").state, "error");
});

test("startDownload records private-window downloads as incognito and retry keeps the flag", async () => {
  const { downloads, controller, addReadyItem } = makeHarness({
    resolveTabContext: async (tabId) => ({ cookieStoreId: null, incognito: tabId === 9 }),
  });
  const url = "https://vimeo.com/600";
  addReadyItem(9, url);
  addReadyItem(1, url);

  const priv = await controller.startDownload(9, url, null);
  assert.equal(priv.incognito, true);
  downloads.apply({ event: "error", downloadId: priv.downloadId, message: "HTTP 500" });
  const retried = controller.retry(priv.downloadId);
  assert.equal(retried.incognito, true);
  downloads.apply({ event: "cancelled", downloadId: retried.downloadId });

  const normal = await controller.startDownload(1, url, null);
  assert.equal(normal.incognito, false);
});

test("startDownload defaults incognito to false when resolveTabContext fails or returns non-boolean", async () => {
  const url = "https://vimeo.com/601";

  const rejected = makeHarness({
    resolveTabContext: async () => {
      throw new Error("tab lookup failed");
    },
  });
  rejected.addReadyItem(1, url);
  const d1 = await rejected.controller.startDownload(1, url, null);
  assert.equal(d1.incognito, false);

  const threwSync = makeHarness({
    resolveTabContext: () => {
      throw new Error("sync failure");
    },
  });
  threwSync.addReadyItem(1, url);
  const d2 = await threwSync.controller.startDownload(1, url, null);
  assert.equal(d2.incognito, false);

  const nonBoolean = makeHarness({
    resolveTabContext: async () => ({ cookieStoreId: "1", incognito: null }),
  });
  nonBoolean.addReadyItem(1, url);
  const d3 = await nonBoolean.controller.startDownload(1, url, null);
  assert.equal(d3.incognito, false);
});

test("createDownloadController records cookieStoreId/incognito; a retry after the store closed falls back to the worker's own profile", async () => {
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

  const storageData = {};
  const storage = {
    async get(key) { return key in storageData ? { [key]: structuredClone(storageData[key]) } : {}; },
    async set(obj) { Object.assign(storageData, structuredClone(obj)); },
  };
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
  await tick();
  const initial = downloads.get("dl-1");
  assert.equal(initial.incognito, true);
  assert.equal(initial.request.cookieStoreId, "1");
  assert.equal(initial.request.incognito, true);
  assert.equal("cookies" in initial.request, false);
  assert.equal(helperRequests.length, 1);
  assert.deepEqual(helperRequests[0].payload.cookies.map((c) => c.value), ["private-profile-cookie"]);
  assert.ok(getAllCalls.every((c) => c.storeId === "1"));

  // Download fails, and then the Private tab AND Private window close.
  downloads.apply({ event: "error", downloadId: "dl-1", message: "network error" });
  await tick();
  assert.equal(JSON.stringify(storageData).includes("private-profile-cookie"), false);
  assert.deepEqual(storageData.downloads, []);

  cookieStoreCache.clear(10);
  tabs.removeTab(10);
  activeStores = [{ id: "0", tabIds: [1] }];
  getAllCalls.length = 0;

  // Retrying after the Private store is gone never names normal store "0": it asks without a
  // storeId, which in split incognito mode the browser answers from this (Private) worker's profile.
  const retried = controller.retry("dl-1");
  assert.ok(retried);
  assert.equal(retried.incognito, true);
  await tick();
  assert.ok(getAllCalls.length > 0);
  assert.ok(getAllCalls.every((c) => !("storeId" in c)));
  assert.equal(helperRequests.length, 2);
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

  const downloads = new DownloadStore({ storage: { get: async () => ({}), set: async () => {} } });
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
  await tick();
  downloads.apply({ event: "error", downloadId: "dl-1", message: "timeout" });

  // Original Private tab 10 closes, but Private tab 11 keeps store "1" alive.
  cookieStoreCache.clear(10);
  tabs.removeTab(10);
  activeStores = [
    { id: "0", tabIds: [1] },
    { id: "1", tabIds: [11] },
  ];
  getAllCalls.length = 0;

  controller.retry("dl-1");
  await tick();
  assert.ok(getAllCalls.length > 0);
  assert.ok(getAllCalls.every((c) => c.storeId === "1"));
  assert.deepEqual(helperRequests[1].payload.cookies.map((c) => c.value), ["still-active-private"]);
});
