import { test } from "node:test";
import assert from "node:assert/strict";
import { createDownloadController } from "../lib/download-controller.js";
import { DownloadStore } from "../lib/downloads.js";
import { TabStore } from "../lib/tabs.js";
import { deferred, tick } from "./helpers/async.js";

function makeHarness({ collectCookiesImpl, helperRequestImpl, isIncognitoTab } = {}) {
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
    isIncognitoTab,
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
  const { downloads, controller, addReadyItem } = makeHarness({ isIncognitoTab: async (tabId) => tabId === 9 });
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
