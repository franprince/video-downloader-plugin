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
