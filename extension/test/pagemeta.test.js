import { test } from "node:test";
import assert from "node:assert/strict";
import { createTabThumbnailCache, pickThumbnail, readPageMeta } from "../lib/pagemeta.js";

function withFakeDocument({ baseURI = "https://example.com/videos/1", title = "Sample", posters = [], metaImage = null }, fn) {
  const prev = globalThis.document;
  globalThis.document = {
    baseURI,
    title,
    querySelectorAll(selector) {
      if (selector === "video[poster]") {
        return posters.map((poster) => ({ getAttribute: (name) => (name === "poster" ? poster : null) }));
      }
      return [];
    },
    querySelector(selector) {
      if (selector.includes("og:image") && metaImage !== null) {
        return { content: metaImage };
      }
      return null;
    },
  };
  try {
    return fn();
  } finally {
    if (prev === undefined) delete globalThis.document;
    else globalThis.document = prev;
  }
}

test("readPageMeta extracts http and https poster and og:image candidates in priority order", () => {
  const httpsRes = withFakeDocument({ posters: ["https://cdn.example.com/poster.jpg"] }, () => readPageMeta());
  assert.deepEqual(httpsRes, { title: "Sample", thumbnails: ["https://cdn.example.com/poster.jpg"] });
  assert.equal(pickThumbnail(httpsRes), "https://cdn.example.com/poster.jpg");

  const httpRes = withFakeDocument({ metaImage: "http://cdn.example.com/og.jpg" }, () => readPageMeta());
  assert.deepEqual(httpRes, { title: "Sample", thumbnails: ["http://cdn.example.com/og.jpg"] });
  assert.equal(pickThumbnail(httpRes), "http://cdn.example.com/og.jpg");

  const bothRes = withFakeDocument(
    { posters: ["https://cdn.example.com/poster.jpg"], metaImage: "https://cdn.example.com/og.jpg" },
    () => readPageMeta(),
  );
  assert.deepEqual(bothRes, {
    title: "Sample",
    thumbnails: ["https://cdn.example.com/poster.jpg", "https://cdn.example.com/og.jpg"],
  });
  assert.equal(pickThumbnail(bothRes), "https://cdn.example.com/poster.jpg");
});

test("readPageMeta resolves relative URLs against http/https baseURI and rejects non-http baseURI", () => {
  const relativeOnHttps = withFakeDocument(
    { baseURI: "https://example.com/watch/1", posters: ["../thumbs/1.jpg"] },
    () => readPageMeta(),
  );
  assert.deepEqual(relativeOnHttps.thumbnails, ["https://example.com/thumbs/1.jpg"]);
  assert.equal(pickThumbnail(relativeOnHttps), "https://example.com/thumbs/1.jpg");

  const relativeOnHttp = withFakeDocument(
    { baseURI: "http://example.com/watch/1", metaImage: "/og.png" },
    () => readPageMeta(),
  );
  assert.deepEqual(relativeOnHttp.thumbnails, ["http://example.com/og.png"]);
  assert.equal(pickThumbnail(relativeOnHttp), "http://example.com/og.png");

  const relativeOnFile = withFakeDocument(
    { baseURI: "file:///tmp/page.html", posters: ["canary-thumb.png"] },
    () => readPageMeta(),
  );
  assert.deepEqual(relativeOnFile.thumbnails, []);
  assert.equal(pickThumbnail(relativeOnFile), null);
});

test("readPageMeta rejects unsafe schemes in poster and og:image", () => {
  const unsafeUrls = [
    "file:///tmp/canary-thumb.png",
    "javascript:void(0)",
    "data:image/png;base64,iVBORw0KGgo=",
    "chrome-extension://abcdefghijklmnop/icon.png",
    "blob:https://example.com/1234",
    "   ",
  ];

  for (const url of unsafeUrls) {
    const fromPoster = withFakeDocument({ posters: [url] }, () => readPageMeta());
    assert.deepEqual(fromPoster.thumbnails, [], `poster should reject ${url}`);

    const fromMeta = withFakeDocument({ metaImage: url }, () => readPageMeta());
    assert.deepEqual(fromMeta.thumbnails, [], `meta should reject ${url}`);
  }
});

test("readPageMeta falls back to safe og:image when video poster has unsafe scheme", () => {
  const res = withFakeDocument(
    { posters: ["file:///tmp/canary-thumb.png"], metaImage: "https://cdn.example.com/safe.jpg" },
    () => readPageMeta(),
  );
  assert.deepEqual(res.thumbnails, ["https://cdn.example.com/safe.jpg"]);
  assert.equal(pickThumbnail(res), "https://cdn.example.com/safe.jpg");
});

test("pickThumbnail rejects localhost, loopback, link-local, and private network URLs and falls back to public og:image", () => {
  const privateUrls = [
    "http://127.0.0.1:8080/thumb-canary.png",
    "http://localhost:8080/thumb-canary.png",
    "http://sub.localhost/thumb-canary.png",
    "http://169.254.169.254/thumb-canary.png",
    "http://192.168.1.1/thumb-canary.png",
    "http://10.0.0.1/thumb-canary.png",
    "http://172.16.0.1/thumb-canary.png",
    "http://[::1]:8080/thumb-canary.png",
    "http://[::7f00:1]/canary.png",
    "http://[::127.0.0.1]/canary.png",
    "http://[64:ff9b::127.0.0.1]/canary.png",
    "http://[100::1]/canary.png",
    "http://[fe80::1]/thumb-canary.png",
    "http://[fec0::1]/thumb-canary.png",
    "http://[2001:db8::1]/thumb-canary.png",
    "http://[2002:7f00:1::1]/thumb-canary.png",
    "http://[::ffff:127.0.0.1]/thumb-canary.png",
  ];

  for (const url of privateUrls) {
    const fromPoster = withFakeDocument({ posters: [url] }, () => readPageMeta());
    assert.equal(pickThumbnail(fromPoster), null, `poster should reject ${url}`);

    const fromMeta = withFakeDocument({ metaImage: url }, () => readPageMeta());
    assert.equal(pickThumbnail(fromMeta), null, `meta should reject ${url}`);
  }

  const relativeOnLoopback = withFakeDocument(
    { baseURI: "http://127.0.0.1:8080/page.html", posters: ["thumb-canary.png"] },
    () => readPageMeta(),
  );
  assert.deepEqual(relativeOnLoopback.thumbnails, ["http://127.0.0.1:8080/thumb-canary.png"]);
  assert.equal(pickThumbnail(relativeOnLoopback), null);

  const fallback = withFakeDocument(
    { posters: ["http://127.0.0.1:8080/thumb-canary.png"], metaImage: "https://cdn.example.com/public.jpg" },
    () => readPageMeta(),
  );
  assert.deepEqual(fallback.thumbnails, [
    "http://127.0.0.1:8080/thumb-canary.png",
    "https://cdn.example.com/public.jpg",
  ]);
  assert.equal(pickThumbnail(fallback), "https://cdn.example.com/public.jpg");

  assert.equal(pickThumbnail(null), null);
  assert.equal(pickThumbnail(undefined), null);
  assert.equal(pickThumbnail({}), null);
  assert.equal(pickThumbnail({ thumbnails: ["file:///tmp/canary.png", 123, null] }), null);
});

test("readPageMeta remains self-contained when serialized for executeScript", () => {
  const standalone = new Function(`return (${readPageMeta.toString()});`)();
  const privateOnly = withFakeDocument({ posters: ["http://127.0.0.1:8080/thumb-canary.png"] }, () => standalone());
  assert.deepEqual(privateOnly, { title: "Sample", thumbnails: ["http://127.0.0.1:8080/thumb-canary.png"] });
  assert.equal(pickThumbnail(privateOnly), null);

  const fallback = withFakeDocument(
    { posters: ["http://127.0.0.1:8080/thumb-canary.png"], metaImage: "https://cdn.example.com/public.jpg" },
    () => standalone(),
  );
  assert.deepEqual(fallback, {
    title: "Sample",
    thumbnails: ["http://127.0.0.1:8080/thumb-canary.png", "https://cdn.example.com/public.jpg"],
  });
  assert.equal(pickThumbnail(fallback), "https://cdn.example.com/public.jpg");

  const accepted = withFakeDocument({ posters: ["https://cdn.example.com/poster.jpg"] }, () => standalone());
  assert.deepEqual(accepted, { title: "Sample", thumbnails: ["https://cdn.example.com/poster.jpg"] });
  assert.equal(pickThumbnail(accepted), "https://cdn.example.com/poster.jpg");
});

test("createTabThumbnailCache coalesces concurrent lookups per tab", async () => {
  let calls = 0;
  let resolveFetch;
  const cache = createTabThumbnailCache({
    fetchThumbnail: (tabId) => {
      calls++;
      assert.equal(tabId, 7);
      return new Promise((resolve) => { resolveFetch = resolve; });
    },
  });

  const p1 = cache.get(7);
  const p2 = cache.get(7);
  const p3 = cache.get(7);
  assert.equal(calls, 1);

  resolveFetch("https://cdn.example.com/poster.jpg");
  const results = await Promise.all([p1, p2, p3]);
  assert.deepEqual(results, [
    "https://cdn.example.com/poster.jpg",
    "https://cdn.example.com/poster.jpg",
    "https://cdn.example.com/poster.jpg",
  ]);
  assert.equal(calls, 1);
});

test("createTabThumbnailCache reuses resolved values including null and isolates tabs", async () => {
  const calls = [];
  const cache = createTabThumbnailCache({
    fetchThumbnail: async (tabId) => {
      calls.push(tabId);
      return tabId === 1 ? "https://cdn.example.com/t1.jpg" : null;
    },
  });

  assert.equal(await cache.get(1), "https://cdn.example.com/t1.jpg");
  assert.equal(await cache.get(1), "https://cdn.example.com/t1.jpg");
  assert.equal(await cache.get(2), null);
  assert.equal(await cache.get(2), null);
  assert.deepEqual(calls, [1, 2]);
});

test("createTabThumbnailCache clear(tabId) invalidates only the cleared tab", async () => {
  const counts = new Map();
  const cache = createTabThumbnailCache({
    fetchThumbnail: async (tabId) => {
      const next = (counts.get(tabId) || 0) + 1;
      counts.set(tabId, next);
      return `https://cdn.example.com/tab-${tabId}-v${next}.jpg`;
    },
  });

  assert.equal(await cache.get(1), "https://cdn.example.com/tab-1-v1.jpg");
  assert.equal(await cache.get(2), "https://cdn.example.com/tab-2-v1.jpg");

  cache.clear(1);

  assert.equal(await cache.get(1), "https://cdn.example.com/tab-1-v2.jpg");
  assert.equal(await cache.get(2), "https://cdn.example.com/tab-2-v1.jpg");
  assert.equal(counts.get(1), 2);
  assert.equal(counts.get(2), 1);
});

test("createTabThumbnailCache drops rejected entries and does not evict newer entries after clear", async () => {
  let attempt = 0;
  let rejectStale;
  const cache = createTabThumbnailCache({
    fetchThumbnail: () => {
      attempt++;
      if (attempt === 1) return Promise.reject(new Error("script failed"));
      if (attempt === 2) throw new Error("sync failure");
      if (attempt === 3) return new Promise((_, reject) => { rejectStale = reject; });
      return Promise.resolve("https://cdn.example.com/fresh.jpg");
    },
  });

  await assert.rejects(() => cache.get(1), /script failed/);
  await assert.rejects(() => cache.get(1), /sync failure/);

  const stale = cache.get(1);
  cache.clear(1);
  const fresh = cache.get(1);
  assert.equal(await fresh, "https://cdn.example.com/fresh.jpg");

  rejectStale(new Error("stale rejection"));
  await assert.rejects(() => stale, /stale rejection/);

  // The stale rejection must not have evicted the fresh cached entry.
  assert.equal(await cache.get(1), "https://cdn.example.com/fresh.jpg");
  assert.equal(attempt, 4);
});
