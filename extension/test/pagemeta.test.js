import { test } from "node:test";
import assert from "node:assert/strict";
import { readPageMeta } from "../lib/pagemeta.js";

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

test("readPageMeta allows http and https poster and og:image URLs", () => {
  const httpsRes = withFakeDocument({ posters: ["https://cdn.example.com/poster.jpg"] }, () => readPageMeta());
  assert.deepEqual(httpsRes, { title: "Sample", thumbnail: "https://cdn.example.com/poster.jpg" });

  const httpRes = withFakeDocument({ metaImage: "http://cdn.example.com/og.jpg" }, () => readPageMeta());
  assert.deepEqual(httpRes, { title: "Sample", thumbnail: "http://cdn.example.com/og.jpg" });
});

test("readPageMeta resolves relative URLs against http/https baseURI and rejects non-http baseURI", () => {
  const relativeOnHttps = withFakeDocument(
    { baseURI: "https://example.com/watch/1", posters: ["../thumbs/1.jpg"] },
    () => readPageMeta(),
  );
  assert.equal(relativeOnHttps.thumbnail, "https://example.com/thumbs/1.jpg");

  const relativeOnHttp = withFakeDocument(
    { baseURI: "http://example.com/watch/1", metaImage: "/og.png" },
    () => readPageMeta(),
  );
  assert.equal(relativeOnHttp.thumbnail, "http://example.com/og.png");

  const relativeOnFile = withFakeDocument(
    { baseURI: "file:///tmp/page.html", posters: ["canary-thumb.png"] },
    () => readPageMeta(),
  );
  assert.equal(relativeOnFile.thumbnail, null);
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
    assert.equal(fromPoster.thumbnail, null, `poster should reject ${url}`);

    const fromMeta = withFakeDocument({ metaImage: url }, () => readPageMeta());
    assert.equal(fromMeta.thumbnail, null, `meta should reject ${url}`);
  }
});

test("readPageMeta falls back to safe og:image when video poster has unsafe scheme", () => {
  const res = withFakeDocument(
    { posters: ["file:///tmp/canary-thumb.png"], metaImage: "https://cdn.example.com/safe.jpg" },
    () => readPageMeta(),
  );
  assert.equal(res.thumbnail, "https://cdn.example.com/safe.jpg");
});
