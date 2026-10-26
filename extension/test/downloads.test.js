import { test } from "node:test";
import assert from "node:assert/strict";
import { DownloadStore } from "../lib/downloads.js";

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

const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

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
  store.apply({ event: "progress", downloadId: "d1", percent: 42.5, speed: 1500000, eta: 30 });
  assert.equal(store.get("d1").percent, 42.5);
  assert.equal(store.get("d1").speed, 1500000);
  store.apply({ event: "merging", downloadId: "d1" });
  assert.equal(store.get("d1").state, "merging");
  store.apply({ event: "done", downloadId: "d1", path: "/home/fran/Descargas/My clip.mp4" });
  assert.equal(store.get("d1").state, "done");
  assert.equal(store.get("d1").percent, 100);
  await flush();
  assert.deepEqual(storage.data.downloads.map((x) => [x.downloadId, x.path]), [["d1", "/home/fran/Descargas/My clip.mp4"]]);
});

test("error persisted with message", async () => {
  const { store, storage, create } = setup();
  create();
  store.apply({ event: "error", downloadId: "d1", message: "HTTP Error 403" });
  assert.equal(store.get("d1").state, "error");
  assert.equal(store.get("d1").error, "HTTP Error 403");
  await flush();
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
  await flush();
  assert.deepEqual(store.list(), []);
  assert.deepEqual(storage.data.downloads, []);
});

test("keeps last 20 finished", async () => {
  const { store, storage, create } = setup();
  for (let i = 1; i <= 25; i++) {
    create();
    store.apply({ event: "done", downloadId: `d${i}`, path: `/x${i}.mp4` });
  }
  await flush();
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
  await flush();
  const second = new DownloadStore({ storage: first.storage });
  await second.load();
  assert.equal(second.get("d1").path, "/x.mp4");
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

test("cookies are never kept in the stored request", async () => {
  const { storage, create } = setup();
  const d = create({ cookies: [{ name: "sid", value: "secret" }] });
  assert.equal("cookies" in d.request, false);
  assert.equal(d.request.url, ITEM.url);
  await flush();
  assert.equal(JSON.stringify(storage.data).includes("secret"), false);
});
