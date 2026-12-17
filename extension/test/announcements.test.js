import { test } from "node:test";
import assert from "node:assert/strict";
import {
  CONNECTING_MESSAGE,
  DRM_MESSAGE,
  EMPTY_MESSAGE,
  HELPER_CONNECTED_MESSAGE,
  LIVE_MESSAGE,
  createLiveAnnouncer,
  diffAnnouncements,
  formatBannerMessage,
  isHelperErrorStatus,
} from "../lib/announcements.js";

const OK_HELPER = { status: "ok", message: null, fix: null };

function makeState({ helper = OK_HELPER, items = [], downloads = [] } = {}) {
  return { type: "state", helper, items, downloads };
}

function makeItem(overrides = {}) {
  return {
    key: "https://example.com/video",
    source: "site",
    kind: "site",
    url: "https://example.com/video",
    extractor: "Youtube",
    title: "Demo Video",
    thumbnail: null,
    status: "probing",
    error: null,
    drm: false,
    info: null,
    ...overrides,
  };
}

function makeDownload(overrides = {}) {
  return {
    downloadId: "dl-1",
    itemKey: "https://example.com/video",
    title: "Demo Video",
    thumbnail: null,
    duration: 120,
    state: "downloading",
    percent: 0,
    speed: 1024 * 1024,
    path: null,
    error: null,
    request: { kind: "site", url: "https://example.com/video" },
    ...overrides,
  };
}

// --------------------------------------------------------------- helper errors

test("announces helper missing error assertively on initial open", () => {
  const state = makeState({
    helper: {
      status: "missing",
      message: "The helper isn't installed or didn't start (Native host not found).",
      fix: "./install.sh",
    },
  });

  const events = diffAnnouncements(null, state);
  assert.deepEqual(events, [
    {
      politeness: "assertive",
      text: "The helper isn't installed or didn't start (Native host not found). Run ./install.sh in the brave-video-downloader folder.",
    },
  ]);
});

test("announces helper deps error assertively on initial open", () => {
  const state = makeState({
    helper: {
      status: "deps",
      message: "Missing: yt-dlp, ffmpeg",
      fix: "sudo dnf install yt-dlp ffmpeg",
    },
  });

  const events = diffAnnouncements(null, state);
  assert.deepEqual(events, [
    {
      politeness: "assertive",
      text: "Missing: yt-dlp, ffmpeg. Install with: sudo dnf install yt-dlp ffmpeg",
    },
  ]);
});

test("deduplicates unchanged helper errors and announces connecting politely on reconnect attempts", () => {
  const missing = makeState({
    helper: {
      status: "missing",
      message: "The helper isn't installed or didn't start (exited).",
      fix: "./install.sh",
    },
  });
  const connecting = makeState({
    helper: { status: "connecting", message: null, fix: null },
  });
  const ok = makeState({ helper: OK_HELPER });

  // Same missing state on next render: silent
  assert.deepEqual(diffAnnouncements(missing, missing), []);

  // Reconnecting: polite status update, deduplicated on repeat
  assert.deepEqual(diffAnnouncements(missing, connecting), [
    { politeness: "polite", text: CONNECTING_MESSAGE },
  ]);
  assert.deepEqual(diffAnnouncements(connecting, connecting), []);

  // Disconnects again after reconnect attempt: announces error assertively again
  const retryEvents = diffAnnouncements(connecting, missing);
  assert.equal(retryEvents.length, 1);
  assert.equal(retryEvents[0].politeness, "assertive");
  assert.match(retryEvents[0].text, /The helper isn't installed or didn't start/);

  // Recovery from connecting or missing back to ok announces recovery and revealed empty state politely
  assert.deepEqual(diffAnnouncements(connecting, ok), [
    { politeness: "polite", text: HELPER_CONNECTED_MESSAGE },
    { politeness: "polite", text: EMPTY_MESSAGE },
  ]);
  assert.deepEqual(diffAnnouncements(missing, ok), [
    { politeness: "polite", text: HELPER_CONNECTED_MESSAGE },
    { politeness: "polite", text: EMPTY_MESSAGE },
  ]);

  // Dropping from ok to connecting emits a polite update
  assert.deepEqual(diffAnnouncements(ok, connecting), [
    { politeness: "polite", text: CONNECTING_MESSAGE },
  ]);
});

test("announces helper recovery politely for connecting, missing, and deps -> ok with empty and non-empty lists", () => {
  const connectingEmpty = makeState({ helper: { status: "connecting", message: null, fix: null } });
  const missingEmpty = makeState({
    helper: { status: "missing", message: "The helper isn't installed.", fix: "./install.sh" },
  });
  const depsEmpty = makeState({
    helper: { status: "deps", message: "Missing: yt-dlp", fix: "sudo dnf install yt-dlp" },
  });
  const okEmpty = makeState({ helper: OK_HELPER });

  for (const prev of [connectingEmpty, missingEmpty, depsEmpty]) {
    assert.deepEqual(diffAnnouncements(prev, okEmpty), [
      { politeness: "polite", text: HELPER_CONNECTED_MESSAGE },
      { politeness: "polite", text: EMPTY_MESSAGE },
    ]);
  }

  const item = makeItem({ status: "ready", info: { duration: 60, live: false, drm: false, heights: [1080] } });
  const connectingWithItem = makeState({
    helper: { status: "connecting", message: null, fix: null },
    items: [item],
  });
  const missingWithItem = makeState({
    helper: { status: "missing", message: "The helper isn't installed.", fix: "./install.sh" },
    items: [item],
  });
  const depsWithItem = makeState({
    helper: { status: "deps", message: "Missing: yt-dlp", fix: "sudo dnf install yt-dlp" },
    items: [item],
  });
  const okWithItem = makeState({ helper: OK_HELPER, items: [item] });

  for (const prev of [connectingWithItem, missingWithItem, depsWithItem]) {
    assert.deepEqual(diffAnnouncements(prev, okWithItem), [
      { politeness: "polite", text: HELPER_CONNECTED_MESSAGE },
    ]);
  }

  // Repeated ok -> ok renders and missing prevHelper stay silent
  assert.deepEqual(diffAnnouncements(okEmpty, okEmpty), []);
  assert.deepEqual(diffAnnouncements(okWithItem, okWithItem), []);
  assert.deepEqual(diffAnnouncements(makeState({ helper: null }), okEmpty), []);
});

test("initial open with ok emits nothing and with connecting emits a polite status update only", () => {
  assert.deepEqual(diffAnnouncements(null, makeState()), []);
  assert.deepEqual(
    diffAnnouncements(null, makeState({ helper: { status: "connecting", message: null, fix: null } })),
    [{ politeness: "polite", text: CONNECTING_MESSAGE }],
  );
});

test("isHelperErrorStatus classifies helper error and non-error statuses", () => {
  for (const status of ["missing", "deps", "reconnecting", "stopped"]) {
    assert.equal(isHelperErrorStatus(status), true, `expected ${status} to be an error status`);
  }
  for (const status of ["ok", "connecting", null, undefined, "", "unknown", "ready", 42, {}]) {
    assert.equal(isHelperErrorStatus(status), false, `expected ${String(status)} not to be an error status`);
  }
});

test("formatBannerMessage matches missing, stopped, and deps copy", () => {
  assert.equal(formatBannerMessage(null), "");
  assert.equal(formatBannerMessage(undefined), "");
  assert.equal(
    formatBannerMessage({ status: "missing", message: "Helper missing." }),
    "Helper missing. Run this in the brave-video-downloader folder:",
  );
  assert.equal(
    formatBannerMessage({ status: "stopped", message: "The helper stopped unexpectedly (Native host has exited)." }),
    "The helper stopped unexpectedly (Native host has exited).",
  );
  assert.equal(
    formatBannerMessage({ status: "stopped", message: "" }),
    "The helper stopped unexpectedly.",
  );
  assert.equal(
    formatBannerMessage({ status: "stopped", message: "   " }),
    "The helper stopped unexpectedly.",
  );
  assert.equal(
    formatBannerMessage({ status: "reconnecting", message: "The helper stopped unexpectedly (Native host has exited)." }),
    "The helper stopped unexpectedly (Native host has exited). Reconnecting…",
  );
  assert.equal(
    formatBannerMessage({ status: "reconnecting", message: "" }),
    "The helper stopped unexpectedly. Reconnecting…",
  );
  assert.equal(
    formatBannerMessage({ status: "reconnecting", message: "   " }),
    "The helper stopped unexpectedly. Reconnecting…",
  );
  assert.equal(
    formatBannerMessage({ status: "deps", message: "Missing: ffmpeg" }),
    "Missing: ffmpeg. Install with:",
  );
});

test("announces helper reconnecting assertively once, suppresses duplicate card crash alerts, and recovers politely", () => {
  const activeState = makeState({
    helper: OK_HELPER,
    items: [makeItem({ key: "v1", title: "Clip One", status: "probing" })],
    downloads: [makeDownload({ downloadId: "dl-1", title: "Clip Two", state: "downloading", percent: 42 })],
  });
  const reconnectingCrash = makeState({
    helper: {
      status: "reconnecting",
      message: "The helper stopped unexpectedly (Native host has exited).",
      fix: null,
    },
    items: [
      makeItem({
        key: "v1",
        title: "Clip One",
        status: "failed",
        error: "The helper stopped before this video could be checked.",
      }),
    ],
    downloads: [
      makeDownload({
        downloadId: "dl-1",
        title: "Clip Two",
        state: "error",
        error: "The helper stopped, so this download stopped.",
      }),
    ],
  });

  // Combined disconnect snapshot: emits one assertive helper alert, zero polite notices, zero per-card crash alerts.
  assert.deepEqual(diffAnnouncements(activeState, reconnectingCrash), [
    {
      politeness: "assertive",
      text: "The helper stopped unexpectedly (Native host has exited). Reconnecting…",
    },
  ]);

  // Sequential broadcasts from background.js (probe fails first, download fails next) still emit one alert total.
  const probeFailedFirst = makeState({
    helper: reconnectingCrash.helper,
    items: reconnectingCrash.items,
    downloads: activeState.downloads,
  });
  assert.deepEqual(diffAnnouncements(activeState, probeFailedFirst), [
    {
      politeness: "assertive",
      text: "The helper stopped unexpectedly (Native host has exited). Reconnecting…",
    },
  ]);
  assert.deepEqual(diffAnnouncements(probeFailedFirst, reconnectingCrash), []);

  // Repeated reconnecting render stays silent.
  assert.deepEqual(diffAnnouncements(reconnectingCrash, reconnectingCrash), []);

  // Manual Try again transitions reconnecting -> connecting politely.
  const manualConnecting = makeState({
    helper: { status: "connecting", message: null, fix: null },
    items: reconnectingCrash.items,
    downloads: reconnectingCrash.downloads,
  });
  assert.deepEqual(diffAnnouncements(reconnectingCrash, manualConnecting), [
    { politeness: "polite", text: CONNECTING_MESSAGE },
  ]);

  // A later retry that fails for another reason is the same outage: no second alert.
  const reconnectingOtherReason = makeState({
    helper: { ...reconnectingCrash.helper, message: "The helper stopped unexpectedly (Error when communicating with the native messaging host)." },
    items: reconnectingCrash.items,
    downloads: reconnectingCrash.downloads,
  });
  assert.deepEqual(diffAnnouncements(reconnectingCrash, reconnectingOtherReason), []);

  // Exhausted retries transition reconnecting -> stopped assertively, with no install hint.
  const stoppedWithFix = makeState({
    helper: {
      status: "stopped",
      message: "The helper stopped unexpectedly (Native host has exited).",
      fix: null,
    },
    items: reconnectingCrash.items,
    downloads: reconnectingCrash.downloads,
  });
  assert.deepEqual(diffAnnouncements(reconnectingCrash, stoppedWithFix), [
    {
      politeness: "assertive",
      text: "The helper stopped unexpectedly (Native host has exited).",
    },
  ]);

  // Recovery from reconnecting -> ok announces Helper connected. politely (and Waiting for media… when empty).
  const okWithRows = makeState({
    helper: OK_HELPER,
    items: reconnectingCrash.items,
    downloads: reconnectingCrash.downloads,
  });
  assert.deepEqual(diffAnnouncements(reconnectingCrash, okWithRows), [
    { politeness: "polite", text: HELPER_CONNECTED_MESSAGE },
  ]);
  const reconnectingEmpty = makeState({ helper: reconnectingCrash.helper });
  const okEmpty = makeState({ helper: OK_HELPER });
  assert.deepEqual(diffAnnouncements(reconnectingEmpty, okEmpty), [
    { politeness: "polite", text: HELPER_CONNECTED_MESSAGE },
    { politeness: "polite", text: EMPTY_MESSAGE },
  ]);
});

test("announces helper stopped assertively without install copy and recovers politely to ok", () => {
  const connecting = makeState({ helper: { status: "connecting", message: null, fix: null } });
  const stopped = makeState({
    helper: {
      status: "stopped",
      message: "The helper stopped unexpectedly (Native host has exited).",
      fix: null,
    },
  });
  const okEmpty = makeState({ helper: OK_HELPER });

  assert.deepEqual(diffAnnouncements(null, stopped), [
    {
      politeness: "assertive",
      text: "The helper stopped unexpectedly (Native host has exited).",
    },
  ]);
  assert.deepEqual(diffAnnouncements(connecting, stopped), [
    {
      politeness: "assertive",
      text: "The helper stopped unexpectedly (Native host has exited).",
    },
  ]);
  assert.deepEqual(diffAnnouncements(stopped, stopped), []);
  assert.deepEqual(diffAnnouncements(stopped, connecting), [
    { politeness: "polite", text: CONNECTING_MESSAGE },
  ]);
  assert.deepEqual(diffAnnouncements(stopped, okEmpty), [
    { politeness: "polite", text: HELPER_CONNECTED_MESSAGE },
    { politeness: "polite", text: EMPTY_MESSAGE },
  ]);
});

// --------------------------------------------------------------- probe transitions

test("announces probing -> ready politely with title and top quality", () => {
  const prev = makeState({ items: [makeItem({ status: "probing" })] });
  const next = makeState({
    items: [makeItem({ status: "ready", info: { duration: 60, live: false, drm: false, heights: [1080, 720] } })],
  });

  assert.deepEqual(diffAnnouncements(prev, next), [
    { politeness: "polite", text: "Demo Video: Ready to download (1080p)" },
  ]);

  // Repeated render with same ready item is deduplicated
  assert.deepEqual(diffAnnouncements(next, next), []);
});

test("announces probing -> ready without heights cleanly", () => {
  const prev = makeState({ items: [makeItem({ status: "probing" })] });
  const next = makeState({
    items: [makeItem({ status: "ready", info: { duration: 60, live: false, drm: false, heights: [] } })],
  });

  assert.deepEqual(diffAnnouncements(prev, next), [
    { politeness: "polite", text: "Demo Video: Ready to download" },
  ]);
});

test("announces probing -> DRM politely for both info.drm and failed drm", () => {
  const prev = makeState({ items: [makeItem({ status: "probing" })] });

  const readyDrm = makeState({
    items: [makeItem({ status: "ready", info: { duration: 60, live: false, drm: true, heights: [] } })],
  });
  assert.deepEqual(diffAnnouncements(prev, readyDrm), [
    { politeness: "polite", text: `Demo Video: ${DRM_MESSAGE}` },
  ]);

  const failedDrm = makeState({
    items: [makeItem({ status: "failed", drm: true, error: "DRM error" })],
  });
  assert.deepEqual(diffAnnouncements(prev, failedDrm), [
    { politeness: "polite", text: `Demo Video: ${DRM_MESSAGE}` },
  ]);
});

test("announces probing -> live politely with item title", () => {
  const prev = makeState({ items: [makeItem({ status: "probing" })] });
  const next = makeState({
    items: [makeItem({ status: "ready", info: { duration: null, live: true, drm: false, heights: [] } })],
  });

  assert.deepEqual(diffAnnouncements(prev, next), [
    { politeness: "polite", text: `Demo Video: ${LIVE_MESSAGE}` },
  ]);
});

test("announces probing -> failed assertively with item title and error", () => {
  const prev = makeState({ items: [makeItem({ status: "probing" })] });
  const next = makeState({
    items: [makeItem({ status: "failed", drm: false, error: "HTTP 403 Forbidden" })],
  });

  assert.deepEqual(diffAnnouncements(prev, next), [
    { politeness: "assertive", text: "Demo Video: HTTP 403 Forbidden" },
  ]);

  // Staying failed does not re-announce
  assert.deepEqual(diffAnnouncements(next, next), []);
});

test("pre-existing items on initial open do not trigger probe announcements", () => {
  const initial = makeState({
    items: [
      makeItem({ key: "a", status: "ready", info: { heights: [720] } }),
      makeItem({ key: "b", status: "failed", error: "Network error" }),
    ],
  });
  assert.deepEqual(diffAnnouncements(null, initial), []);
});

// --------------------------------------------------------------- download transitions

test("suppresses progress and speed ticks during downloading", () => {
  const tick1 = makeState({ downloads: [makeDownload({ state: "downloading", percent: 12.4, speed: 500_000 })] });
  const tick2 = makeState({ downloads: [makeDownload({ state: "downloading", percent: 48.9, speed: 2_400_000 })] });
  const tick3 = makeState({ downloads: [makeDownload({ state: "downloading", percent: 99.1, speed: 1_100_000 })] });

  assert.deepEqual(diffAnnouncements(null, tick1), []);
  assert.deepEqual(diffAnnouncements(tick1, tick2), []);
  assert.deepEqual(diffAnnouncements(tick2, tick3), []);
});

test("announces downloading -> merging -> done politely and deduplicates repeats", () => {
  const downloading = makeState({ downloads: [makeDownload({ state: "downloading", percent: 90 })] });
  const merging = makeState({ downloads: [makeDownload({ state: "merging", percent: 100 })] });
  const done = makeState({ downloads: [makeDownload({ state: "done", percent: 100, path: "/tmp/demo.mp4" })] });

  assert.deepEqual(diffAnnouncements(downloading, merging), [
    { politeness: "polite", text: "Demo Video: Merging…" },
  ]);
  assert.deepEqual(diffAnnouncements(merging, merging), []);

  assert.deepEqual(diffAnnouncements(merging, done), [
    { politeness: "polite", text: "Demo Video: Download complete" },
  ]);
  assert.deepEqual(diffAnnouncements(done, done), []);
});

test("announces download error assertively with title and error text", () => {
  const downloading = makeState({ downloads: [makeDownload({ state: "downloading", percent: 45 })] });
  const errored = makeState({ downloads: [makeDownload({ state: "error", error: "Disk full" })] });

  assert.deepEqual(diffAnnouncements(downloading, errored), [
    { politeness: "assertive", text: "Demo Video: Download failed — Disk full" },
  ]);

  // Staying in same error state is deduplicated
  assert.deepEqual(diffAnnouncements(errored, errored), []);
});

test("pre-existing finished or failed downloads on initial open do not announce", () => {
  const initial = makeState({
    downloads: [
      makeDownload({ downloadId: "d1", state: "done", path: "/tmp/a.mp4" }),
      makeDownload({ downloadId: "d2", state: "error", error: "Timeout" }),
    ],
  });
  assert.deepEqual(diffAnnouncements(null, initial), []);
});

test("announces cancelling politely and Download cancelled when a cancelling download is removed", () => {
  const downloading = makeState({
    items: [makeItem({ key: "other", status: "ready" })],
    downloads: [makeDownload({ downloadId: "dl-1", state: "downloading", percent: 52 })],
  });
  const cancelling = makeState({
    items: [makeItem({ key: "other", status: "ready" })],
    downloads: [makeDownload({ downloadId: "dl-1", state: "cancelling", percent: 52 })],
  });
  const removed = makeState({
    items: [makeItem({ key: "other", status: "ready" })],
    downloads: [],
  });

  assert.deepEqual(diffAnnouncements(downloading, cancelling), [
    { politeness: "polite", text: "Demo Video: Cancelling…" },
  ]);
  // Staying in cancelling state is deduplicated.
  assert.deepEqual(diffAnnouncements(cancelling, cancelling), []);
  // Removal after cancelling announces Download cancelled politely.
  assert.deepEqual(diffAnnouncements(cancelling, removed), [
    { politeness: "polite", text: "Demo Video: Download cancelled" },
  ]);
});

test("does not emit Download cancelled when cancelling transitions to done/error or when done/error is dismissed", () => {
  const cancelling = makeState({
    items: [makeItem({ key: "other", status: "ready" })],
    downloads: [makeDownload({ downloadId: "dl-1", state: "cancelling" })],
  });
  const done = makeState({
    items: [makeItem({ key: "other", status: "ready" })],
    downloads: [makeDownload({ downloadId: "dl-1", state: "done", path: "/tmp/demo.mp4" })],
  });
  const dismissed = makeState({
    items: [makeItem({ key: "other", status: "ready" })],
    downloads: [],
  });

  assert.deepEqual(diffAnnouncements(cancelling, done), [
    { politeness: "polite", text: "Demo Video: Download complete" },
  ]);
  assert.deepEqual(diffAnnouncements(done, dismissed), []);
});

// --------------------------------------------------------------- empty-state transition

test("announces Waiting for media… politely when transitioning from non-empty to empty", () => {
  const nonEmpty = makeState({
    downloads: [makeDownload({ state: "done", path: "/tmp/demo.mp4" })],
  });
  const empty = makeState({ items: [], downloads: [] });

  assert.deepEqual(diffAnnouncements(nonEmpty, empty), [
    { politeness: "polite", text: EMPTY_MESSAGE },
  ]);

  // Staying empty does not re-announce
  assert.deepEqual(diffAnnouncements(empty, empty), []);
});

test("initial open in empty state does not announce Waiting for media…", () => {
  assert.deepEqual(diffAnnouncements(null, makeState()), []);
});

test("suppresses Waiting for media… announcement when helper banner is active", () => {
  const nonEmpty = makeState({
    downloads: [makeDownload({ state: "done", path: "/tmp/demo.mp4" })],
  });
  const emptyConnecting = makeState({
    helper: { status: "connecting", message: null, fix: null },
    items: [],
    downloads: [],
  });
  assert.deepEqual(diffAnnouncements(nonEmpty, emptyConnecting), [
    { politeness: "polite", text: CONNECTING_MESSAGE },
  ]);
});

test("empty-state transition handles items-only, items+downloads, and hidden-item states consistently", () => {
  const itemsOnly = makeState({ items: [makeItem({ status: "ready" })], downloads: [] });
  const both = makeState({
    items: [makeItem({ key: "k1", status: "ready" })],
    downloads: [makeDownload({ itemKey: "k1", state: "downloading" })],
  });
  const empty = makeState({ items: [], downloads: [] });

  assert.deepEqual(diffAnnouncements(itemsOnly, empty), [
    { politeness: "polite", text: EMPTY_MESSAGE },
  ]);
  assert.deepEqual(diffAnnouncements(both, empty), [
    { politeness: "polite", text: EMPTY_MESSAGE },
  ]);
  // Transitioning from item-only to item+active download (item hidden by download) stays non-empty.
  assert.deepEqual(diffAnnouncements(itemsOnly, both), []);
});

// --------------------------------------------------------------- createLiveAnnouncer

test("createLiveAnnouncer routes polite and assertive events and joins same-channel batches", () => {
  const politeEl = { textContent: "" };
  const assertiveEl = { textContent: "" };
  const announcer = createLiveAnnouncer({ politeEl, assertiveEl, schedule: (fn) => fn() });

  announcer.announce([
    { politeness: "polite", text: "Video A: Ready to download (1080p)" },
    { politeness: "polite", text: "Video B: Download complete" },
    { politeness: "assertive", text: "Video C: Network error" },
  ]);

  assert.equal(politeEl.textContent, "Video A: Ready to download (1080p) Video B: Download complete");
  assert.equal(assertiveEl.textContent, "Video C: Network error");
});

test("createLiveAnnouncer clears and re-assigns identical consecutive messages across scheduler", () => {
  const politeEl = { textContent: "" };
  const assertiveEl = { textContent: "" };
  const queue = [];
  const announcer = createLiveAnnouncer({
    politeEl,
    assertiveEl,
    schedule: (fn) => queue.push(fn),
  });

  // First error sets text immediately
  announcer.announce([{ politeness: "assertive", text: "Demo Video: Download failed — Disk full" }]);
  assert.equal(assertiveEl.textContent, "Demo Video: Download failed — Disk full");
  assert.equal(queue.length, 0);

  // Identical repeated error clears immediately and schedules re-assignment
  announcer.announce([{ politeness: "assertive", text: "Demo Video: Download failed — Disk full" }]);
  assert.equal(assertiveEl.textContent, "");
  assert.equal(queue.length, 1);

  // Running scheduled callback restores the text so AT re-announces
  queue.shift()();
  assert.equal(assertiveEl.textContent, "Demo Video: Download failed — Disk full");
});

test("createLiveAnnouncer cancels stale scheduled re-assignment when newer message arrives", () => {
  const politeEl = { textContent: "" };
  const assertiveEl = { textContent: "" };
  const queue = [];
  const announcer = createLiveAnnouncer({
    politeEl,
    assertiveEl,
    schedule: (fn) => queue.push(fn),
  });

  announcer.announce([{ politeness: "assertive", text: "Error A" }]);
  announcer.announce([{ politeness: "assertive", text: "Error A" }]);
  assert.equal(assertiveEl.textContent, "");
  assert.equal(queue.length, 1);

  // Newer message arrives before scheduled callback fires
  announcer.announce([{ politeness: "assertive", text: "Error B" }]);
  assert.equal(assertiveEl.textContent, "Error B");

  // Stale callback must not overwrite Error B
  queue.shift()();
  assert.equal(assertiveEl.textContent, "Error B");
});
