import { test } from "node:test";
import assert from "node:assert/strict";
import { mountPopup } from "./helpers/popup-dom.js";

const env = await mountPopup();
const { safeThumbnailUrl } = env.module;

test("safeThumbnailUrl allows only http and https URLs", () => {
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

test("popup render omits <img> for unsafe thumbnails and renders <img> for http/https thumbnails", () => {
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

  const imgs = env.list.querySelectorAll("img");
  const srcs = Array.from(imgs, (img) => img.getAttribute("src"));
  assert.deepEqual(srcs.sort(), [
    "http://cdn.example.com/dl.jpg",
    "https://cdn.example.com/safe.jpg",
  ]);
  for (const img of imgs) {
    assert.equal(img.getAttribute("referrerpolicy"), "no-referrer");
  }
});

test("safeThumbnailUrl rejects localhost, loopback, link-local, and private network URLs", () => {
  for (const blocked of [
    "http://127.0.0.1:8080/thumb-canary.png",
    "http://localhost:8080/thumb-canary.png",
    "http://sub.localhost/thumb-canary.png",
    "http://169.254.169.254/thumb-canary.png",
    "http://192.168.1.1/thumb-canary.png",
    "http://10.0.0.1/thumb-canary.png",
    "http://172.16.0.1/thumb-canary.png",
    "http://[::1]:8080/thumb-canary.png",
    "http://[fe80::1]/thumb-canary.png",
    "http://[::ffff:127.0.0.1]/thumb-canary.png",
  ]) {
    assert.equal(safeThumbnailUrl(blocked), null, `should reject ${blocked}`);
  }
});

test("popup render omits <img> for local and private-network thumbnails on items and downloads", () => {
  const privateUrls = [
    "http://127.0.0.1:8080/thumb-canary.png",
    "http://localhost:8080/thumb-canary.png",
    "http://169.254.169.254/thumb-canary.png",
    "http://192.168.1.1/thumb-canary.png",
    "http://10.0.0.1/thumb-canary.png",
    "http://[::1]:8080/thumb-canary.png",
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
});
