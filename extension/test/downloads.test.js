import { test } from "node:test";
import assert from "node:assert/strict";
import { createMemoryStorage, DownloadStore, resolveDownloadHeight, selectDownloadStorage } from "../lib/downloads.js";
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

test("clearFinished removes done and error downloads while preserving active downloads in memory and storage", async () => {
  const { store, storage, create } = setup();
  create(); // d1: downloading
  create(); // d2: merging
  create(); // d3: done
  create(); // d4: error
  store.apply({ event: "merging", downloadId: "d2" });
  store.apply({ event: "done", downloadId: "d3", path: "/x3.mp4" });
  store.apply({ event: "error", downloadId: "d4", message: "boom" });
  await tick();
  assert.deepEqual(
    storage.data.downloads.map((d) => [d.downloadId, d.state]),
    [["d2", "merging"], ["d1", "downloading"], ["d4", "error"], ["d3", "done"]],
  );

  let changes = 0;
  store.onChange(() => changes++);
  store.clearFinished();
  await tick();

  assert.equal(changes, 1);
  assert.deepEqual(store.list().map((d) => [d.downloadId, d.state]), [
    ["d2", "merging"],
    ["d1", "downloading"],
  ]);
  assert.deepEqual(
    storage.data.downloads.map((d) => [d.downloadId, d.state]),
    [["d2", "merging"], ["d1", "downloading"]],
  );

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
  assert.deepEqual(storage.data.downloads.map((d) => [d.downloadId, d.state]), [["d2", "downloading"]]);
  assert.equal(JSON.stringify(storage.data).includes("secret"), false);
});

test("replace with unknown oldDownloadId inserts new download, persists it, and emits one onChange", async () => {
  let setCalls = 0;
  let lastSaved = null;
  const storage = {
    async get() { return {}; },
    async set(obj) {
      setCalls += 1;
      lastSaved = structuredClone(obj);
    },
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
  assert.equal(setCalls, 1);
  assert.equal(store.get("d1"), d);
  assert.deepEqual(lastSaved.downloads.map((x) => [x.downloadId, x.state]), [["d1", "downloading"]]);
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

test("failActive deletes cancelling downloads from memory and storage while failing other active downloads", async () => {
  const { store, storage, create } = setup();
  create(); // d1: cancelling
  create(); // d2: downloading
  create(); // d3: merging
  create(); // d4: done
  store.markCancelling("d1");
  store.apply({ event: "merging", downloadId: "d3" });
  store.apply({ event: "done", downloadId: "d4", path: "/x4.mp4" });
  await tick();

  store.failActive("The helper stopped, so this download stopped.");
  await tick();

  assert.equal(store.get("d1"), undefined);
  assert.equal(store.revertCancelling("d1"), false);
  assert.equal(store.get("d2").state, "error");
  assert.equal(store.get("d2").error, "The helper stopped, so this download stopped.");
  assert.equal(store.get("d3").state, "error");
  assert.equal(store.get("d3").error, "The helper stopped, so this download stopped.");
  assert.equal(store.get("d4").state, "done");
  assert.deepEqual(
    storage.data.downloads.map((d) => [d.downloadId, d.state]),
    [["d3", "error"], ["d2", "error"], ["d4", "done"]],
  );
});

test("markCancelling and revertCancelling persist state transitions to storage", async () => {
  const { store, storage, create } = setup();
  create(); // d1: downloading
  create(); // d2: merging
  store.apply({ event: "merging", downloadId: "d2" });
  await tick();

  assert.equal(store.markCancelling("d1"), true);
  assert.equal(store.markCancelling("d2"), true);
  await tick();

  const savedD1 = storage.data.downloads.find((d) => d.downloadId === "d1");
  const savedD2 = storage.data.downloads.find((d) => d.downloadId === "d2");
  assert.equal(savedD1.state, "cancelling");
  assert.equal("cancellingFrom" in savedD1, false);
  assert.equal(savedD2.state, "cancelling");
  assert.equal("cancellingFrom" in savedD2, false);

  assert.equal(store.revertCancelling("d1"), true);
  assert.equal(store.revertCancelling("d2"), true);
  await tick();

  const revertedD1 = storage.data.downloads.find((d) => d.downloadId === "d1");
  const revertedD2 = storage.data.downloads.find((d) => d.downloadId === "d2");
  assert.equal(revertedD1.state, "downloading");
  assert.equal("cancellingFrom" in revertedD1, false);
  assert.equal(revertedD2.state, "merging");
  assert.equal("cancellingFrom" in revertedD2, false);
});

test("load drops a download marked cancelling before restart and restores a reverted one as interrupted", async () => {
  const first = setup();
  first.create(); // d1: cancelled before restart
  first.create(); // d2: cancel reverted before restart
  first.store.markCancelling("d1");
  first.store.markCancelling("d2");
  first.store.revertCancelling("d2");
  await tick();

  const restarted = new DownloadStore({ storage: first.storage, now: () => 5000 });
  await restarted.load();
  await tick();

  assert.equal(restarted.get("d1"), undefined);
  assert.equal(first.storage.data.downloads.some((d) => d.downloadId === "d1"), false);
  assert.equal(restarted.get("d2").state, "error");
  assert.equal(restarted.get("d2").error, "This download was interrupted before it finished.");
  const persistedD2 = first.storage.data.downloads.find((d) => d.downloadId === "d2");
  assert.equal(persistedD2.state, "error");
});

test("markCancelling while load is in flight defers persist and flushes cancelling state after load", async () => {
  let resolveGet;
  let setCalls = 0;
  let persisted = [];
  const storage = {
    get() {
      return new Promise((resolve) => {
        resolveGet = () => resolve({ downloads: [] });
      });
    },
    async set(obj) {
      setCalls += 1;
      persisted = structuredClone(obj.downloads);
    },
  };
  let clock = 1000;
  const store = new DownloadStore({ storage, now: () => ++clock });

  const loadPromise = store.load();
  store.create({
    item: ITEM,
    tabId: 5,
    height: 1080,
    request: { downloadId: "d-inflight", url: ITEM.url, kind: "site" },
  });
  assert.equal(store.markCancelling("d-inflight"), true);
  await tick();
  assert.equal(setCalls, 0);

  resolveGet();
  await loadPromise;
  await tick();

  assert.equal(setCalls, 1);
  assert.deepEqual(persisted.map((d) => [d.downloadId, d.state]), [["d-inflight", "cancelling"]]);
  assert.equal("cancellingFrom" in persisted[0], false);
});

test("selectDownloadStorage uses storage.local in normal contexts and storage.session in Private contexts", async () => {
  const local = new FakeStorage();
  const session = new FakeStorage();

  const normalStorage = selectDownloadStorage({ inIncognitoContext: false, storage: { local, session } });
  assert.equal(normalStorage, local);

  const privateStorage = selectDownloadStorage({
    inIncognitoContext: true,
    storage: {
      get local() {
        throw new Error("Private context must never access chrome.storage.local");
      },
      session,
    },
  });
  assert.equal(privateStorage, session);
});

test("selectDownloadStorage falls back to in-memory storage in Private contexts when storage.session is unavailable", async () => {
  const privateStorage = selectDownloadStorage({
    inIncognitoContext: true,
    storage: {
      get local() {
        throw new Error("Private context must never access chrome.storage.local");
      },
      session: undefined,
    },
  });

  await privateStorage.set({ downloads: [{ downloadId: "p1" }] });
  assert.deepEqual(await privateStorage.get("downloads"), { downloads: [{ downloadId: "p1" }] });
  assert.deepEqual(await privateStorage.get("missing"), {});
});

test("Private DownloadStore persists only to ephemeral storage and never reads or writes chrome.storage.local", async () => {
  let localGets = 0;
  let localSets = 0;
  const local = {
    async get() {
      localGets += 1;
      return { downloads: [{ downloadId: "normal-dl", state: "done", path: "/normal.mp4" }] };
    },
    async set() {
      localSets += 1;
    },
  };
  const session = new FakeStorage();

  const privateStore = new DownloadStore({
    storage: selectDownloadStorage({ inIncognitoContext: true, storage: { local, session } }),
    now: () => 2000,
  });

  await privateStore.load();
  assert.deepEqual(privateStore.list(), []);

  privateStore.create({
    item: ITEM,
    tabId: 9,
    height: 1080,
    request: { downloadId: "priv-1", url: ITEM.url, kind: "site" },
  });
  privateStore.apply({ event: "done", downloadId: "priv-1", path: "/tmp/private.mp4" });
  await tick();

  assert.equal(localGets, 0);
  assert.equal(localSets, 0);
  assert.deepEqual(session.data.downloads.map((d) => d.downloadId), ["priv-1"]);

  // Reloading in the same Private session restores from session storage, still without touching local.
  const reloadedPrivate = new DownloadStore({
    storage: selectDownloadStorage({ inIncognitoContext: true, storage: { local, session } }),
    now: () => 2001,
  });
  await reloadedPrivate.load();
  assert.deepEqual(reloadedPrivate.list().map((d) => d.downloadId), ["priv-1"]);
  assert.equal(localGets, 0);
  assert.equal(localSets, 0);

  // In-memory fallback also isolates Private downloads from local storage.
  const memoryStore = new DownloadStore({
    storage: createMemoryStorage(),
    now: () => 3000,
  });
  memoryStore.create({
    item: ITEM,
    tabId: 10,
    height: 720,
    request: { downloadId: "mem-1", url: ITEM.url, kind: "site" },
  });
  memoryStore.apply({ event: "done", downloadId: "mem-1", path: "/tmp/mem.mp4" });
  await tick();
  assert.equal(localGets, 0);
  assert.equal(localSets, 0);
});

test("hasActiveItem tracks downloading, merging, and cancelling states only", () => {
  const { store, create } = setup();
  assert.equal(store.hasActiveItem(ITEM.key), false);
  assert.equal(store.hasActiveItem(null), false);

  create(); // d1: downloading
  assert.equal(store.hasActiveItem(ITEM.key), true);

  store.apply({ event: "merging", downloadId: "d1" });
  assert.equal(store.hasActiveItem(ITEM.key), true);

  store.markCancelling("d1");
  assert.equal(store.hasActiveItem(ITEM.key), true);

  store.apply({ event: "done", downloadId: "d1", path: "/x1.mp4" });
  assert.equal(store.hasActiveItem(ITEM.key), false);

  create(); // d2: downloading -> error
  assert.equal(store.hasActiveItem(ITEM.key), true);
  store.apply({ event: "error", downloadId: "d2", message: "boom" });
  assert.equal(store.hasActiveItem(ITEM.key), false);

  create(); // d3: downloading -> cancelled
  assert.equal(store.hasActiveItem(ITEM.key), true);
  store.apply({ event: "cancelled", downloadId: "d3" });
  assert.equal(store.hasActiveItem(ITEM.key), false);
});

test("apply ignores late progress, merging, and stray events after done or error", async () => {
  const { store, create } = setup();
  create(); // d1 -> done
  create(); // d2 -> error
  store.apply({ event: "done", downloadId: "d1", path: "/saved.mp4" });
  store.apply({ event: "error", downloadId: "d2", message: "HTTP 403" });

  const changes = [];
  store.onChange((change) => changes.push(change));

  for (const downloadId of ["d1", "d2"]) {
    store.apply({ event: "progress", downloadId, percent: 50, speed: 1_000_000 });
    store.apply({ event: "merging", downloadId });
    store.apply({ event: "done", downloadId, path: "/other.mp4" });
    store.apply({ event: "error", downloadId, message: "late error" });
    store.apply({ event: "cancelled", downloadId });
  }

  assert.equal(changes.length, 0);
  assert.equal(store.get("d1").state, "done");
  assert.equal(store.get("d1").path, "/saved.mp4");
  assert.equal(store.get("d1").percent, 100);
  assert.equal(store.get("d2").state, "error");
  assert.equal(store.get("d2").error, "HTTP 403");
});

test("create persists active downloads, progress and merging do not write storage, and cancelled removes from storage", async () => {
  let setCalls = 0;
  const storage = new FakeStorage();
  const origSet = storage.set.bind(storage);
  storage.set = async (obj) => {
    setCalls += 1;
    return origSet(obj);
  };
  let clock = 1000;
  const store = new DownloadStore({ storage, now: () => ++clock });

  const d = store.create({
    item: ITEM,
    tabId: 3,
    height: null,
    request: { downloadId: "d1", url: ITEM.url, kind: "site" },
  });
  assert.equal(d.incognito, false);
  await tick();
  assert.equal(setCalls, 1);
  assert.deepEqual(storage.data.downloads.map((x) => [x.downloadId, x.state]), [["d1", "downloading"]]);

  store.apply({ event: "progress", downloadId: "d1", percent: 50, speed: 1_000_000 });
  store.apply({ event: "merging", downloadId: "d1" });
  await tick();
  assert.equal(setCalls, 1);

  store.apply({ event: "cancelled", downloadId: "d1" });
  await tick();
  assert.equal(setCalls, 2);
  assert.deepEqual(storage.data.downloads, []);
});

test("incognito downloads stay in memory across lifecycle and retry but are never persisted", async () => {
  const { store, storage } = setup();
  const normal = store.create({
    item: ITEM,
    tabId: 1,
    height: null,
    incognito: false,
    request: { downloadId: "d-normal", url: ITEM.url, kind: "site" },
  });
  const secret = store.create({
    item: ITEM,
    tabId: 2,
    height: null,
    incognito: true,
    request: { downloadId: "d-incog", url: "https://private.example/video", kind: "site" },
  });
  assert.equal(normal.incognito, false);
  assert.equal(secret.incognito, true);
  await tick();

  assert.deepEqual(store.list().map((d) => d.downloadId), ["d-incog", "d-normal"]);
  assert.deepEqual(storage.data.downloads.map((d) => d.downloadId), ["d-normal"]);

  store.apply({ event: "error", downloadId: "d-incog", message: "HTTP Error 500" });
  await tick();
  assert.deepEqual(storage.data.downloads.map((d) => d.downloadId), ["d-normal"]);

  const retried = store.replace("d-incog", {
    item: ITEM,
    tabId: 2,
    height: null,
    incognito: true,
    request: { downloadId: "d-incog-2", url: "https://private.example/video", kind: "site" },
  });
  assert.equal(retried.incognito, true);
  await tick();
  assert.deepEqual(storage.data.downloads.map((d) => d.downloadId), ["d-normal"]);

  store.apply({ event: "done", downloadId: "d-incog-2", path: "/private.mp4" });
  await tick();
  assert.equal(store.get("d-incog-2").state, "done");
  assert.deepEqual(storage.data.downloads.map((d) => d.downloadId), ["d-normal"]);
});

test("persist strips transient cancellingFrom without mutating in-memory record", async () => {
  const { store, storage, create } = setup();
  create(); // d1
  store.markCancelling("d1");
  assert.equal(store.get("d1").cancellingFrom, "downloading");

  // Trigger a persist while d1 is cancelling.
  create(); // d2
  await tick();

  assert.equal(store.get("d1").cancellingFrom, "downloading");
  const savedD1 = storage.data.downloads.find((d) => d.downloadId === "d1");
  assert.ok(savedD1);
  assert.equal(savedD1.state, "cancelling");
  assert.equal("cancellingFrom" in savedD1, false);
});

test("load turns interrupted downloads into retryable errors, drops ones being cancelled, and forgets old tab ids", async () => {
  const saved = [
    {
      downloadId: "d-downloading",
      itemKey: ITEM.key,
      tabId: 3,
      incognito: false,
      title: "Clip 1",
      thumbnail: null,
      duration: 120,
      height: 1080,
      state: "downloading",
      percent: 40,
      speed: 2_000_000,
      path: null,
      error: null,
      request: { downloadId: "d-downloading", url: ITEM.url, kind: "site" },
      createdAt: 100,
      finishedAt: null,
    },
    {
      downloadId: "d-merging",
      itemKey: ITEM.key,
      tabId: 3,
      incognito: false,
      title: "Clip 2",
      thumbnail: null,
      duration: 120,
      height: 720,
      state: "merging",
      percent: 100,
      speed: 500_000,
      path: null,
      error: null,
      request: { downloadId: "d-merging", url: ITEM.url, kind: "site" },
      createdAt: 200,
      finishedAt: null,
    },
    {
      downloadId: "d-cancelling",
      itemKey: ITEM.key,
      tabId: 3,
      incognito: false,
      title: "Clip 3",
      thumbnail: null,
      duration: 120,
      height: 720,
      state: "cancelling",
      cancellingFrom: "downloading",
      percent: 15,
      speed: 100_000,
      path: null,
      error: null,
      request: { downloadId: "d-cancelling", url: ITEM.url, kind: "site" },
      createdAt: 300,
      finishedAt: null,
    },
    {
      downloadId: "d-done",
      itemKey: ITEM.key,
      tabId: 3,
      incognito: false,
      title: "Clip 4",
      thumbnail: null,
      duration: 120,
      height: 1080,
      state: "done",
      percent: 100,
      speed: null,
      path: "/done.mp4",
      error: null,
      request: { downloadId: "d-done", url: ITEM.url, kind: "site" },
      createdAt: 50,
      finishedAt: 60,
    },
  ];
  const { store, storage } = setup({ downloads: saved });

  await store.load();
  await tick();

  // The user was cancelling this one when the browser closed: it is not brought back.
  assert.equal(store.get("d-cancelling"), undefined);
  assert.equal(storage.data.downloads.some((d) => d.downloadId === "d-cancelling"), false);

  for (const id of ["d-downloading", "d-merging"]) {
    const rec = store.get(id);
    assert.equal(rec.state, "error");
    assert.equal(rec.error, "This download was interrupted before it finished.");
    assert.equal(rec.tabId, null);
    assert.equal(typeof rec.error, "string");
    assert.ok(rec.error.length > 0);
    assert.equal(rec.speed, null);
    assert.equal(typeof rec.finishedAt, "number");
    assert.equal("cancellingFrom" in rec, false);

    const persisted = storage.data.downloads.find((d) => d.downloadId === id);
    assert.ok(persisted);
    assert.equal(persisted.state, "error");
    assert.equal(persisted.error, rec.error);
    assert.equal(persisted.speed, null);
    assert.equal(persisted.finishedAt, rec.finishedAt);
    assert.equal("cancellingFrom" in persisted, false);
  }

  assert.equal(store.get("d-done").state, "done");
  assert.equal(store.get("d-done").path, "/done.mp4");
  assert.equal(store.get("d-done").tabId, null);
});

test("persist is deferred while load is in flight and in-memory active downloads are not reconciled", async () => {
  let resolveGet;
  let setCalls = 0;
  const savedHistory = [
    {
      downloadId: "d-old-done",
      itemKey: ITEM.key,
      tabId: 1,
      incognito: false,
      title: "Old done",
      thumbnail: null,
      duration: 10,
      height: 720,
      state: "done",
      percent: 100,
      speed: null,
      path: "/old.mp4",
      error: null,
      request: { downloadId: "d-old-done", url: ITEM.url, kind: "site" },
      createdAt: 10,
      finishedAt: 20,
    },
    {
      downloadId: "d-old-active",
      itemKey: ITEM.key,
      tabId: 1,
      incognito: false,
      title: "Old active",
      thumbnail: null,
      duration: 10,
      height: 720,
      state: "downloading",
      percent: 33,
      speed: 1_000,
      path: null,
      error: null,
      request: { downloadId: "d-old-active", url: ITEM.url, kind: "site" },
      createdAt: 30,
      finishedAt: null,
    },
  ];
  let persisted = structuredClone(savedHistory);
  const storage = {
    get() {
      return new Promise((resolve) => {
        resolveGet = () => resolve({ downloads: structuredClone(savedHistory) });
      });
    },
    async set(obj) {
      setCalls += 1;
      persisted = structuredClone(obj.downloads);
    },
  };
  let clock = 1000;
  const store = new DownloadStore({ storage, now: () => ++clock });

  const loadPromise = store.load();
  // Concurrent load() returns the same in-flight promise.
  assert.equal(store.load(), loadPromise);

  // Create a new active download while load() is still pending.
  store.create({
    item: ITEM,
    tabId: 5,
    height: 1080,
    request: { downloadId: "d-new-active", url: ITEM.url, kind: "site" },
  });
  await tick();

  // Storage must not be overwritten before load() finishes.
  assert.equal(setCalls, 0);

  resolveGet();
  await loadPromise;
  await tick();

  assert.equal(setCalls, 1);
  // New in-memory active download stays downloading; restored active download is reconciled.
  assert.equal(store.get("d-new-active").state, "downloading");
  assert.equal(store.get("d-old-active").state, "error");
  assert.equal(store.get("d-old-done").state, "done");

  assert.deepEqual(
    persisted.map((d) => [d.downloadId, d.state]),
    [["d-new-active", "downloading"], ["d-old-active", "error"], ["d-old-done", "done"]],
  );
});

test("late error events do not overwrite already-finished error or done downloads", async () => {
  const { store, storage, create } = setup();
  create(); // d1 -> failed by helper disconnect
  create(); // d2 -> completed done
  store.failActive("The helper stopped, so this download stopped.");
  store.apply({ event: "done", downloadId: "d2", path: "/x2.mp4" });
  // Note: d2 was failed by failActive above; test with a fresh d3 for done state.
  create(); // d3 -> done
  store.apply({ event: "done", downloadId: "d3", path: "/x3.mp4" });
  await tick();

  const changes = [];
  store.onChange((change) => changes.push(change));

  // Late transport rejection from launch() must not overwrite HELPER_STOPPED or done.
  store.apply({ event: "error", downloadId: "d1", message: "Helper stopped: Native host has exited." });
  store.apply({ event: "error", downloadId: "d3", message: "Helper stopped: Native host has exited." });
  await tick();

  assert.equal(changes.length, 0);
  assert.equal(store.get("d1").state, "error");
  assert.equal(store.get("d1").error, "The helper stopped, so this download stopped.");
  assert.equal(store.get("d3").state, "done");
  assert.equal(store.get("d3").error, null);
  assert.equal(store.get("d3").path, "/x3.mp4");
  const savedD1 = storage.data.downloads.find((d) => d.downloadId === "d1");
  assert.equal(savedD1.error, "The helper stopped, so this download stopped.");
});

test("in the private worker, rows go to neither storage.local nor storage.session", async () => {
  const writes = { local: [], session: [] };
  const area = (name) => ({
    get: async () => ({}),
    set: async (items) => {
      writes[name].push(items);
    },
  });
  const storage = selectDownloadStorage({ inIncognitoContext: true, storage: { local: area("local"), session: area("session") } });
  const store = new DownloadStore({ storage, now: () => 1000 });
  await store.load();
  store.create({
    item: ITEM,
    tabId: 9,
    height: 720,
    incognito: true,
    request: { downloadId: "p1", url: ITEM.url, kind: "site" },
  });
  store.apply({ event: "done", downloadId: "p1", path: "/private.mp4" });
  assert.equal(store.get("p1").state, "done"); // shown in this session's popup
  assert.deepEqual(writes.local, []);
  assert.ok(writes.session.every((items) => items.downloads.length === 0));
});
