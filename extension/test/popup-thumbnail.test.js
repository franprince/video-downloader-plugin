import { test } from "node:test";
import assert from "node:assert/strict";
import { mountPopup } from "./helpers/popup-dom.js";

const env = await mountPopup();
const { safeThumbnailDataUrl, safeThumbnailUrl } = env.module;

const SAMPLE_PNG_1 = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=";
const SAMPLE_PNG_2 = "data:image/jpeg;base64,/9j/4AAQSkZJRgABAQEASABIAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/wAALCAABAAEBAREA/8QAFAABAAAAAAAAAAAAAAAAAAAACf/EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8AVN//2Q==";
const SAMPLE_PNG_3 = "data:image/webp;base64,UklGRh4AAABXRUJQVlA4TBEAAAAvAAAAAAfQ//73v/+BiOh/AAA=";

test("safeThumbnailUrl allows only public http and https URLs", () => {
  assert.equal(safeThumbnailUrl("https://i.ytimg.com/vi/x/maxres.jpg"), "https://i.ytimg.com/vi/x/maxres.jpg");
  assert.equal(safeThumbnailUrl("http://cdn.example.com/thumb.png"), "http://cdn.example.com/thumb.png");

  for (const bad of [
    "file:///tmp/canary-thumb.png",
    "javascript:void(0)",
    "data:image/png;base64,iVBORw0KGgo=",
    "chrome-extension://abcdefghijklmnop/icon.png",
    "/relative/thumb.png",
    "not a url",
    "",
    "   ",
    null,
    undefined,
    123,
  ]) {
    assert.equal(safeThumbnailUrl(bad), null, `should reject ${String(bad)}`);
  }
});

test("safeThumbnailDataUrl allows only raster base64 image data URIs", () => {
  assert.equal(safeThumbnailDataUrl(SAMPLE_PNG_1), SAMPLE_PNG_1);
  assert.equal(safeThumbnailDataUrl(SAMPLE_PNG_2), SAMPLE_PNG_2);
  assert.equal(safeThumbnailDataUrl(SAMPLE_PNG_3), SAMPLE_PNG_3);
  for (const bad of [
    "https://cdn.example.com/safe.jpg",
    "http://cdn.example.com/dl.jpg",
    "data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=",
    "javascript:void(0)",
    null,
  ]) {
    assert.equal(safeThumbnailDataUrl(bad), null, `should reject ${String(bad)}`);
  }
});

test("popup never assigns http/https URLs to <img> and fetches safe thumbnails through native helper", () => {
  const sentBefore = env.sent.length;
  env.emitState({
    items: [
      {
        key: "unsafe-item",
        url: "https://example.com/v1",
        source: "site",
        kind: null,
        extractor: "Youtube",
        status: "ready",
        title: "Unsafe Item",
        thumbnail: "javascript:void(0)",
        error: null,
        drm: false,
        info: { duration: 60, live: false, drm: false, heights: [1080] },
      },
      {
        key: "safe-item",
        url: "https://example.com/v2",
        source: "site",
        kind: null,
        extractor: "Youtube",
        status: "ready",
        title: "Safe Item",
        thumbnail: "https://cdn.example.com/safe.jpg",
        error: null,
        drm: false,
        info: { duration: 120, live: false, drm: false, heights: [720] },
      },
    ],
    downloads: [
      {
        downloadId: "dl-unsafe",
        itemKey: "old-item",
        tabId: 1,
        title: "Persisted Unsafe Download",
        thumbnail: "file:///tmp/canary-thumb.png",
        duration: 45,
        state: "done",
        percent: 100,
        speed: null,
        path: "/tmp/video.mp4",
        error: null,
        request: { kind: "site", extractor: "Youtube", url: "https://example.com/v3" },
      },
      {
        downloadId: "dl-safe",
        itemKey: "old-safe",
        tabId: 1,
        title: "Persisted Safe Download",
        thumbnail: "http://cdn.example.com/dl.jpg",
        duration: 90,
        state: "done",
        percent: 100,
        speed: null,
        path: "/tmp/video2.mp4",
        error: null,
        request: { kind: "site", extractor: "Youtube", url: "https://example.com/v4" },
      },
    ],
  });

  // No direct <img src="http(s):..."> is ever created.
  assert.equal(env.list.querySelectorAll("img").length, 0);

  // Only safe remote URLs are requested from the helper via background.
  const thumbReqs = env.sent.slice(sentBefore).filter((m) => m.type === "fetch_thumbnail");
  assert.deepEqual(
    thumbReqs.map((m) => m.url).sort(),
    ["http://cdn.example.com/dl.jpg", "https://cdn.example.com/safe.jpg"],
  );

  // When helper replies with validated data URIs, <img> elements are patched in-place.
  env.emitMessage({ type: "thumbnail", url: "https://cdn.example.com/safe.jpg", dataUrl: SAMPLE_PNG_1 });
  env.emitMessage({ type: "thumbnail", url: "http://cdn.example.com/dl.jpg", dataUrl: SAMPLE_PNG_2 });

  const imgs = env.list.querySelectorAll("img");
  const srcs = Array.from(imgs, (img) => img.getAttribute("src"));
  assert.deepEqual(srcs.sort(), [SAMPLE_PNG_2, SAMPLE_PNG_1].sort());
  for (const img of imgs) {
    assert.equal(img.getAttribute("referrerpolicy"), "no-referrer");
    assert.ok(img.getAttribute("src").startsWith("data:image/"));
  }
});

test("popup omits remote thumbnails without direct fetches when helper is unavailable", async () => {
  const offlineEnv = await mountPopup();
  const sentBefore = offlineEnv.sent.length;
  offlineEnv.emitState({
    helper: { status: "missing", message: "Helper not installed", fix: "./install.sh" },
    items: [
      {
        key: "offline-item",
        url: "https://example.com/offline",
        source: "site",
        kind: null,
        extractor: "Youtube",
        status: "ready",
        title: "Offline Item",
        thumbnail: "https://cdn.example.com/offline-thumb.jpg",
        error: null,
        drm: false,
        info: { duration: 60, live: false, drm: false, heights: [1080] },
      },
    ],
    downloads: [],
  });

  assert.equal(offlineEnv.list.querySelectorAll("img").length, 0);
  const thumbReqs = offlineEnv.sent.slice(sentBefore).filter((m) => m.type === "fetch_thumbnail");
  assert.deepEqual(thumbReqs, []);
});

test("safeThumbnailUrl rejects localhost, loopback, link-local, IPv4-compatible IPv6, and private network URLs", () => {
  for (const blocked of [
    "http://127.0.0.1:8080/thumb-canary.png",
    "http://localhost:8080/thumb-canary.png",
    "http://sub.localhost/thumb-canary.png",
    "http://169.254.169.254/thumb-canary.png",
    "http://192.168.1.1/thumb-canary.png",
    "http://10.0.0.1/thumb-canary.png",
    "http://172.16.0.1/thumb-canary.png",
    "http://[::1]:8080/thumb-canary.png",
    "http://[::7f00:1]/canary.png",
    "http://[fe80::1]/thumb-canary.png",
    "http://[::ffff:127.0.0.1]/thumb-canary.png",
  ]) {
    assert.equal(safeThumbnailUrl(blocked), null, `should reject ${blocked}`);
  }
});

test("popup render omits <img> and sends zero fetch_thumbnail requests for local and private-network thumbnails", () => {
  const sentBefore = env.sent.length;
  const privateUrls = [
    "http://127.0.0.1:8080/thumb-canary.png",
    "http://localhost:8080/thumb-canary.png",
    "http://169.254.169.254/thumb-canary.png",
    "http://192.168.1.1/thumb-canary.png",
    "http://10.0.0.1/thumb-canary.png",
    "http://[::1]:8080/thumb-canary.png",
    "http://[::7f00:1]/canary.png",
  ];
  env.emitState({
    items: privateUrls.map((thumbnail, i) => ({
      key: `private-item-${i}`,
      url: `https://example.com/private-${i}`,
      source: "site",
      kind: null,
      extractor: "Youtube",
      status: "ready",
      title: `Private Item ${i}`,
      thumbnail,
      error: null,
      drm: false,
      info: { duration: 60, live: false, drm: false, heights: [1080] },
    })),
    downloads: privateUrls.map((thumbnail, i) => ({
      downloadId: `dl-private-${i}`,
      itemKey: `old-private-${i}`,
      tabId: 1,
      title: `Persisted Private Download ${i}`,
      thumbnail,
      duration: 45,
      state: "done",
      percent: 100,
      speed: null,
      path: `/tmp/private-${i}.mp4`,
      error: null,
      request: { kind: "site", extractor: "Youtube", url: `https://example.com/dl-private-${i}` },
    })),
  });

  assert.equal(env.list.querySelectorAll("img").length, 0);
  const thumbReqs = env.sent.slice(sentBefore).filter((m) => m.type === "fetch_thumbnail");
  assert.deepEqual(thumbReqs, []);
});

test("failed thumbnail removes img, preserves duration, skips re-creating on re-render, and keeps valid thumbnails", async () => {
  const localEnv = await mountPopup();
  const brokenItemThumb = "https://cdn.example.com/expired-item.jpg";
  const brokenDownloadThumb = "https://cdn.example.com/expired-dl.jpg";
  const validThumb = "https://cdn.example.com/valid-thumb.jpg";
  const replacementThumb = "https://cdn.example.com/fresh-thumb.jpg";

  const makeState = ({ itemTitle = "Item With Broken Thumb", itemThumb = brokenItemThumb, dlTitle = "Finished Download" } = {}) => ({
    items: [
      {
        key: "broken-item",
        url: "https://example.com/broken",
        source: "site",
        kind: null,
        extractor: "Youtube",
        status: "ready",
        title: itemTitle,
        thumbnail: itemThumb,
        error: null,
        drm: false,
        info: { duration: 125, live: false, drm: false, heights: [1080] },
      },
      {
        key: "valid-item",
        url: "https://example.com/valid",
        source: "site",
        kind: null,
        extractor: "Youtube",
        status: "ready",
        title: "Item With Valid Thumb",
        thumbnail: validThumb,
        error: null,
        drm: false,
        info: { duration: 90, live: false, drm: false, heights: [720] },
      },
    ],
    downloads: [
      {
        downloadId: "dl-broken",
        itemKey: "old-broken",
        tabId: 1,
        title: dlTitle,
        thumbnail: brokenDownloadThumb,
        duration: 305,
        state: "done",
        percent: 100,
        speed: null,
        path: "/tmp/expired.mp4",
        error: null,
        request: { kind: "site", extractor: "Youtube", url: "https://example.com/dl-broken" },
      },
    ],
  });

  localEnv.emitState(makeState());
  localEnv.emitMessage({ type: "thumbnail", url: brokenItemThumb, dataUrl: SAMPLE_PNG_1 });
  localEnv.emitMessage({ type: "thumbnail", url: brokenDownloadThumb, dataUrl: SAMPLE_PNG_2 });
  localEnv.emitMessage({ type: "thumbnail", url: validThumb, dataUrl: SAMPLE_PNG_3 });

  const initialImgs = Array.from(localEnv.list.querySelectorAll("img"));
  assert.equal(initialImgs.length, 3);
  for (const img of initialImgs) {
    assert.equal(img.srcSetAfterErrorListener, true, "error listener must be registered before setting src");
    assert.equal(img.getAttribute("alt"), "");
    assert.equal(img.getAttribute("referrerpolicy"), "no-referrer");
    assert.equal(img.listeners.get("error")?.[0]?.once, true, "error listener should use { once: true }");
  }

  const brokenItemImg = initialImgs.find((img) => img.getAttribute("src") === SAMPLE_PNG_1);
  const brokenDlImg = initialImgs.find((img) => img.getAttribute("src") === SAMPLE_PNG_2);
  const brokenItemThumbBox = brokenItemImg.parentNode;
  const brokenDlThumbBox = brokenDlImg.parentNode;

  const brokenItemCard = brokenItemThumbBox.parentNode;
  const brokenDlCard = brokenDlThumbBox.parentNode;

  brokenItemImg.dispatch("error");
  brokenDlImg.dispatch("error");

  assert.equal(brokenItemThumbBox.querySelector("img"), null);
  assert.equal(brokenItemThumbBox.querySelector(".duration"), null);
  assert.equal(brokenItemCard.querySelector(".body").querySelector(".duration")?.textContent, "2:05");
  assert.equal(brokenDlThumbBox.querySelector("img"), null);
  assert.equal(brokenDlThumbBox.querySelector(".duration"), null);
  assert.equal(brokenDlCard.querySelector(".body").querySelector(".duration")?.textContent, "5:05");
  assert.deepEqual(
    Array.from(localEnv.list.querySelectorAll("img"), (img) => img.getAttribute("src")),
    [SAMPLE_PNG_3],
  );

  // Subsequent state re-render that rebuilds both cards must not re-create failed <img> elements.
  localEnv.emitState(makeState({ itemTitle: "Item With Broken Thumb (Updated)", dlTitle: "Finished Download (Updated)" }));
  assert.deepEqual(
    Array.from(localEnv.list.querySelectorAll("img"), (img) => img.getAttribute("src")),
    [SAMPLE_PNG_3],
  );
  const thumbs = Array.from(localEnv.list.querySelectorAll(".thumb"));
  assert.equal(thumbs.length, 3);
  assert.deepEqual(
    thumbs.map((t) => t.querySelector(".duration")),
    [null, null, null],
  );
  const cards = Array.from(localEnv.list.querySelectorAll("li.card"));
  assert.deepEqual(
    cards.map((c) => c.querySelector(".body").querySelector(".duration")?.textContent),
    ["2:05", "1:30", "5:05"],
  );

  // If a card later receives a different valid thumbnail URL, it fetches and renders a new <img>.
  localEnv.emitState(makeState({ itemTitle: "Item With Fresh Thumb", itemThumb: replacementThumb }));
  localEnv.emitMessage({ type: "thumbnail", url: replacementThumb, dataUrl: SAMPLE_PNG_1 });
  assert.deepEqual(
    Array.from(localEnv.list.querySelectorAll("img"), (img) => img.getAttribute("src")).sort(),
    [SAMPLE_PNG_1, SAMPLE_PNG_3].sort(),
  );
});

function createFakeIntersectionObserver() {
  const instances = [];
  class FakeIntersectionObserver {
    constructor(callback, options = {}) {
      this.callback = callback;
      this.options = options;
      this.observed = new Set();
      this.observeCalls = [];
      this.unobserveCalls = [];
      instances.push(this);
    }

    observe(target) {
      this.observed.add(target);
      this.observeCalls.push(target);
    }

    unobserve(target) {
      this.observed.delete(target);
      this.unobserveCalls.push(target);
    }

    disconnect() {
      this.observed.clear();
    }

    trigger(entries) {
      this.callback(entries, this);
    }
  }
  return { FakeIntersectionObserver, instances };
}

function makeReadyItem(index, extra = {}) {
  return {
    key: `item-${index}`,
    url: `https://example.com/v/${index}`,
    source: "site",
    kind: null,
    extractor: "Youtube",
    status: "ready",
    title: `Video ${index}`,
    thumbnail: `https://cdn.example.com/thumb-${index}.jpg`,
    error: null,
    drm: false,
    info: { duration: 60 + index, live: false, drm: false, heights: [1080] },
    ...extra,
  };
}

test("IntersectionObserver defers off-screen thumbnail fetches and loads cards as they enter viewport margin", async () => {
  const { FakeIntersectionObserver, instances } = createFakeIntersectionObserver();
  const lazyEnv = await mountPopup({ IntersectionObserver: FakeIntersectionObserver });
  const sentBefore = lazyEnv.sent.length;

  const items = Array.from({ length: 40 }, (_, i) => makeReadyItem(i));
  lazyEnv.emitState({ items, downloads: [] });

  // Observer is rooted at <main> with a vertical prefetch margin.
  assert.equal(instances.length, 1);
  const io = instances[0];
  assert.equal(io.options.root, lazyEnv.main);
  assert.equal(io.options.rootMargin, "160px 0px");

  // No eager fetch_thumbnail IPCs are sent before intersection.
  assert.deepEqual(lazyEnv.sent.slice(sentBefore).filter((m) => m.type === "fetch_thumbnail"), []);

  const cards = Array.from(lazyEnv.list.querySelectorAll("li.card"));
  assert.equal(cards.length, 40);
  assert.equal(io.observed.size, 40);

  // Simulate 8 cards intersecting the 580px viewport + 160px margin; 32 off-screen cards stay non-intersecting.
  io.trigger(cards.map((target, idx) => ({ target, isIntersecting: idx < 8 })));

  const initialThumbReqs = lazyEnv.sent.slice(sentBefore).filter((m) => m.type === "fetch_thumbnail");
  assert.equal(initialThumbReqs.length, 8);
  assert.deepEqual(
    initialThumbReqs.map((m) => m.url),
    Array.from({ length: 8 }, (_, i) => `https://cdn.example.com/thumb-${i}.jpg`),
  );

  // Intersecting cards are unobserved; off-screen cards remain observed.
  assert.equal(io.observed.size, 32);

  // Scrolling card #20 into the observed margin triggers a single fetch_thumbnail and paints <img> on reply.
  const sentBeforeScroll = lazyEnv.sent.length;
  io.trigger([{ target: cards[20], isIntersecting: true }]);
  const scrollThumbReqs = lazyEnv.sent.slice(sentBeforeScroll).filter((m) => m.type === "fetch_thumbnail");
  assert.deepEqual(scrollThumbReqs, [{ type: "fetch_thumbnail", url: "https://cdn.example.com/thumb-20.jpg" }]);
  assert.equal(io.observed.has(cards[20]), false);

  lazyEnv.emitMessage({ type: "thumbnail", url: "https://cdn.example.com/thumb-20.jpg", dataUrl: SAMPLE_PNG_1 });
  const img20 = cards[20].querySelector(".thumb")?.querySelector("img");
  assert.ok(img20);
  assert.equal(img20.getAttribute("src"), SAMPLE_PNG_1);
  assert.equal(img20.getAttribute("referrerpolicy"), "no-referrer");

  // Re-rendering card #20 with a changed title renders its cached session thumbnail synchronously without re-observing.
  const observeCallsBefore = io.observeCalls.length;
  const sentBeforeRerender = lazyEnv.sent.length;
  const updatedItems = items.slice();
  updatedItems[20] = makeReadyItem(20, { title: "Video 20 (Updated)" });
  lazyEnv.emitState({ items: updatedItems, downloads: [] });
  assert.equal(io.observeCalls.length, observeCallsBefore, "already-resolved card should not re-register with observer");
  assert.deepEqual(lazyEnv.sent.slice(sentBeforeRerender).filter((m) => m.type === "fetch_thumbnail"), []);
  const rebuiltCard20 = Array.from(lazyEnv.list.querySelectorAll("li.card"))[20];
  assert.equal(rebuiltCard20.querySelector(".thumb")?.querySelector("img")?.getAttribute("src"), SAMPLE_PNG_1);
});

test("removing or replacing cards unobserves old elements and ignores stale intersection callbacks", async () => {
  const { FakeIntersectionObserver, instances } = createFakeIntersectionObserver();
  const lazyEnv = await mountPopup({ IntersectionObserver: FakeIntersectionObserver });

  const item0 = makeReadyItem(0);
  const item1 = makeReadyItem(1);
  lazyEnv.emitState({ items: [item0, item1], downloads: [] });

  const io = instances[0];
  const [oldCard0, oldCard1] = Array.from(lazyEnv.list.querySelectorAll("li.card"));
  assert.equal(io.observed.has(oldCard0), true);
  assert.equal(io.observed.has(oldCard1), true);

  // Replace item0 (title changed) and remove item1.
  lazyEnv.emitState({ items: [makeReadyItem(0, { title: "Video 0 Replaced" })], downloads: [] });

  assert.equal(io.observed.has(oldCard0), false, "replaced card should be unobserved");
  assert.equal(io.observed.has(oldCard1), false, "removed card should be unobserved");
  assert.equal(io.unobserveCalls.includes(oldCard0), true);
  assert.equal(io.unobserveCalls.includes(oldCard1), true);

  // Stale intersection callbacks for detached elements must emit zero fetch_thumbnail messages.
  const sentBefore = lazyEnv.sent.length;
  io.trigger([
    { target: oldCard0, isIntersecting: true },
    { target: oldCard1, isIntersecting: true },
  ]);
  assert.deepEqual(lazyEnv.sent.slice(sentBefore).filter((m) => m.type === "fetch_thumbnail"), []);
});

test("helperReady transition from unavailable to ready re-evaluates visible cards without scrolling", async () => {
  const { FakeIntersectionObserver, instances } = createFakeIntersectionObserver();
  const lazyEnv = await mountPopup({ IntersectionObserver: FakeIntersectionObserver });
  const items = [makeReadyItem(0), makeReadyItem(1), makeReadyItem(2)];

  // Initial render while helper is unavailable emits zero requests and observes nothing.
  const sentBefore = lazyEnv.sent.length;
  lazyEnv.emitState({
    helper: { status: "missing", message: "Helper not installed", fix: "./install.sh" },
    items,
    downloads: [],
  });
  assert.deepEqual(lazyEnv.sent.slice(sentBefore).filter((m) => m.type === "fetch_thumbnail"), []);
  assert.equal(instances.length, 0);

  // Helper transitions to ok: observer registers cards and immediately triggers visible ones.
  lazyEnv.emitState({
    helper: { status: "ok" },
    items,
    downloads: [],
  });
  assert.equal(instances.length, 1);
  const io = instances[0];
  const cards = Array.from(lazyEnv.list.querySelectorAll("li.card"));
  assert.equal(io.observed.size, 3);

  // Browser delivers initial intersection for visible cards upon observe() without any scroll event.
  io.trigger([
    { target: cards[0], isIntersecting: true },
    { target: cards[1], isIntersecting: true },
    { target: cards[2], isIntersecting: false },
  ]);
  const thumbReqs = lazyEnv.sent.slice(sentBefore).filter((m) => m.type === "fetch_thumbnail");
  assert.deepEqual(
    thumbReqs.map((m) => m.url),
    ["https://cdn.example.com/thumb-0.jpg", "https://cdn.example.com/thumb-1.jpg"],
  );
});

test("failed thumbnails are unobserved and do not re-fetch on re-render or scroll", async () => {
  const { FakeIntersectionObserver, instances } = createFakeIntersectionObserver();
  const lazyEnv = await mountPopup({ IntersectionObserver: FakeIntersectionObserver });
  const item = makeReadyItem(0);

  lazyEnv.emitState({ items: [item], downloads: [] });
  const io = instances[0];
  const [card0] = Array.from(lazyEnv.list.querySelectorAll("li.card"));

  const sentBefore = lazyEnv.sent.length;
  io.trigger([{ target: card0, isIntersecting: true }]);
  assert.equal(lazyEnv.sent.slice(sentBefore).filter((m) => m.type === "fetch_thumbnail").length, 1);

  // Helper reports null (failed thumbnail).
  lazyEnv.emitMessage({ type: "thumbnail", url: item.thumbnail, dataUrl: null });

  // Re-rendering with updated title must neither re-observe nor re-fetch the failed URL.
  const sentAfterFail = lazyEnv.sent.length;
  const observeCountAfterFail = io.observeCalls.length;
  lazyEnv.emitState({ items: [makeReadyItem(0, { title: "Video 0 Updated" })], downloads: [] });
  assert.equal(io.observeCalls.length, observeCountAfterFail);
  assert.deepEqual(lazyEnv.sent.slice(sentAfterFail).filter((m) => m.type === "fetch_thumbnail"), []);
});

test("mid-flight helper crash with null reply before reconnecting state recovers thumbnails and preserves resolved ones", async () => {
  const { FakeIntersectionObserver, instances } = createFakeIntersectionObserver();
  const lazyEnv = await mountPopup({ IntersectionObserver: FakeIntersectionObserver });
  const loadedItem = makeReadyItem(0);
  const crashedItem = makeReadyItem(1);
  const items = [loadedItem, crashedItem];

  lazyEnv.emitState({ helper: { status: "ok" }, items, downloads: [] });
  const io = instances[0];
  const [card0, card1] = Array.from(lazyEnv.list.querySelectorAll("li.card"));

  // Both cards become visible and request thumbnails.
  const sentInitial = lazyEnv.sent.length;
  io.trigger([
    { target: card0, isIntersecting: true },
    { target: card1, isIntersecting: true },
  ]);
  assert.deepEqual(
    lazyEnv.sent.slice(sentInitial).filter((m) => m.type === "fetch_thumbnail").map((m) => m.url),
    [loadedItem.thumbnail, crashedItem.thumbnail],
  );

  // Card 0 finishes loading before the crash.
  lazyEnv.emitMessage({ type: "thumbnail", url: loadedItem.thumbnail, dataUrl: SAMPLE_PNG_1 });
  assert.equal(card0.querySelector(".thumb")?.querySelector("img")?.getAttribute("src"), SAMPLE_PNG_1);

  // Crash ordering A: null reply for card 1 arrives BEFORE helper status transitions to reconnecting.
  lazyEnv.emitMessage({ type: "thumbnail", url: crashedItem.thumbnail, dataUrl: null });
  lazyEnv.emitState({
    helper: { status: "reconnecting", message: "The helper stopped unexpectedly.", fix: null },
    items,
    downloads: [],
  });
  assert.equal(io.observed.size, 0);

  // Helper recovers to ok: card 1 is re-observed, while already-resolved card 0 is not re-fetched.
  const sentOnRecovery = lazyEnv.sent.length;
  lazyEnv.emitState({
    helper: { status: "ok" },
    items: [makeReadyItem(0, { title: "Video 0 Rebuilt" }), crashedItem],
    downloads: [],
  });
  const [rebuiltCard0, recoveredCard1] = Array.from(lazyEnv.list.querySelectorAll("li.card"));
  assert.equal(rebuiltCard0.querySelector(".thumb")?.querySelector("img")?.getAttribute("src"), SAMPLE_PNG_1);
  assert.equal(io.observed.has(rebuiltCard0), false, "resolved thumbnail should remain cached without re-observing");
  assert.equal(io.observed.has(recoveredCard1), true, "outage-failed thumbnail should be re-observed on recovery");

  io.trigger([{ target: recoveredCard1, isIntersecting: true }]);
  assert.deepEqual(
    lazyEnv.sent.slice(sentOnRecovery).filter((m) => m.type === "fetch_thumbnail"),
    [{ type: "fetch_thumbnail", url: crashedItem.thumbnail }],
  );

  // Valid thumbnail reply after recovery mounts the <img>.
  lazyEnv.emitMessage({ type: "thumbnail", url: crashedItem.thumbnail, dataUrl: SAMPLE_PNG_2 });
  assert.equal(recoveredCard1.querySelector(".thumb")?.querySelector("img")?.getAttribute("src"), SAMPLE_PNG_2);
});

test("mid-flight helper crash with reconnecting state before null reply ignores outage failure and recovers", async () => {
  const { FakeIntersectionObserver, instances } = createFakeIntersectionObserver();
  const lazyEnv = await mountPopup({ IntersectionObserver: FakeIntersectionObserver });
  const loadedItem = makeReadyItem(0);
  const crashedItem = makeReadyItem(1);
  const items = [loadedItem, crashedItem];

  lazyEnv.emitState({ helper: { status: "ok" }, items, downloads: [] });
  const io = instances[0];
  const [card0, card1] = Array.from(lazyEnv.list.querySelectorAll("li.card"));

  io.trigger([
    { target: card0, isIntersecting: true },
    { target: card1, isIntersecting: true },
  ]);
  lazyEnv.emitMessage({ type: "thumbnail", url: loadedItem.thumbnail, dataUrl: SAMPLE_PNG_1 });

  // Crash ordering B: reconnecting state arrives BEFORE the null reply for card 1 (and even a stale null for card 0).
  lazyEnv.emitState({
    helper: { status: "reconnecting", message: "The helper stopped unexpectedly.", fix: null },
    items,
    downloads: [],
  });
  lazyEnv.emitMessage({ type: "thumbnail", url: crashedItem.thumbnail, dataUrl: null });
  lazyEnv.emitMessage({ type: "thumbnail", url: loadedItem.thumbnail, dataUrl: null });

  // Helper recovers to ok: card 1 retries and renders, while card 0 keeps its resolved thumbnail.
  const sentOnRecovery = lazyEnv.sent.length;
  lazyEnv.emitState({
    helper: { status: "ok" },
    items: [makeReadyItem(0, { title: "Video 0 Rebuilt" }), crashedItem],
    downloads: [],
  });
  const [rebuiltCard0, recoveredCard1] = Array.from(lazyEnv.list.querySelectorAll("li.card"));
  assert.equal(rebuiltCard0.querySelector(".thumb")?.querySelector("img")?.getAttribute("src"), SAMPLE_PNG_1);
  assert.equal(io.observed.has(rebuiltCard0), false);
  assert.equal(io.observed.has(recoveredCard1), true);

  io.trigger([{ target: recoveredCard1, isIntersecting: true }]);
  assert.deepEqual(
    lazyEnv.sent.slice(sentOnRecovery).filter((m) => m.type === "fetch_thumbnail"),
    [{ type: "fetch_thumbnail", url: crashedItem.thumbnail }],
  );

  lazyEnv.emitMessage({ type: "thumbnail", url: crashedItem.thumbnail, dataUrl: SAMPLE_PNG_3 });
  assert.equal(recoveredCard1.querySelector(".thumb")?.querySelector("img")?.getAttribute("src"), SAMPLE_PNG_3);
});

test("permanently broken thumbnail retries at most once after helper outage and stays suppressed while healthy", async () => {
  const { FakeIntersectionObserver, instances } = createFakeIntersectionObserver();
  const lazyEnv = await mountPopup({ IntersectionObserver: FakeIntersectionObserver });
  const brokenItem = makeReadyItem(0);

  lazyEnv.emitState({ helper: { status: "ok" }, items: [brokenItem], downloads: [] });
  const io = instances[0];
  const [card0] = Array.from(lazyEnv.list.querySelectorAll("li.card"));

  // Fails with 404 while helper is healthy.
  io.trigger([{ target: card0, isIntersecting: true }]);
  lazyEnv.emitMessage({ type: "thumbnail", url: brokenItem.thumbnail, dataUrl: null });

  // Suppressed while helper remains healthy.
  const sentWhileHealthy = lazyEnv.sent.length;
  lazyEnv.emitState({ helper: { status: "ok" }, items: [makeReadyItem(0, { title: "Healthy Re-render" })], downloads: [] });
  assert.deepEqual(lazyEnv.sent.slice(sentWhileHealthy).filter((m) => m.type === "fetch_thumbnail"), []);

  // Outage clears failedThumbnails; recovery retries once.
  lazyEnv.emitState({
    helper: { status: "reconnecting", message: "The helper stopped unexpectedly.", fix: null },
    items: [brokenItem],
    downloads: [],
  });
  const sentOnRecovery = lazyEnv.sent.length;
  lazyEnv.emitState({ helper: { status: "ok" }, items: [brokenItem], downloads: [] });
  const [recoveredCard0] = Array.from(lazyEnv.list.querySelectorAll("li.card"));
  assert.equal(io.observed.has(recoveredCard0), true);
  io.trigger([{ target: recoveredCard0, isIntersecting: true }]);
  assert.deepEqual(
    lazyEnv.sent.slice(sentOnRecovery).filter((m) => m.type === "fetch_thumbnail"),
    [{ type: "fetch_thumbnail", url: brokenItem.thumbnail }],
  );

  // Fails again while healthy: re-added to failedThumbnails and suppressed on subsequent renders.
  lazyEnv.emitMessage({ type: "thumbnail", url: brokenItem.thumbnail, dataUrl: null });
  const sentAfterSecondFail = lazyEnv.sent.length;
  const observeCountAfterSecondFail = io.observeCalls.length;
  lazyEnv.emitState({ helper: { status: "ok" }, items: [makeReadyItem(0, { title: "After Second Fail" })], downloads: [] });
  assert.equal(io.observeCalls.length, observeCountAfterSecondFail);
  assert.deepEqual(lazyEnv.sent.slice(sentAfterSecondFail).filter((m) => m.type === "fetch_thumbnail"), []);
});
