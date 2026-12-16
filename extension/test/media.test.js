import { test } from "node:test";
import assert from "node:assert/strict";
import { classifyRequest } from "../lib/media.js";

function req(url, { ct, len, status = 200, method = "GET", range, contentRange } = {}) {
  const responseHeaders = [];
  if (ct) responseHeaders.push({ name: "Content-Type", value: ct });
  if (len) responseHeaders.push({ name: "Content-Length", value: len });
  if (contentRange) responseHeaders.push({ name: "Content-Range", value: contentRange });
  const requestHeaders = range ? [{ name: "Range", value: range }] : [];
  return { url, method, statusCode: status, requestHeaders, responseHeaders };
}

test("hls by extension", () => {
  const url = "https://cdn.bitfan.net/live/abc/master.m3u8?token=1";
  assert.deepEqual(classifyRequest(req(url, { ct: "application/octet-stream" })), { kind: "hls", url, size: null });
});

test("hls by content type", () => {
  assert.equal(classifyRequest(req("https://x/playlist?id=1", { ct: "application/x-mpegURL; charset=utf-8" })).kind, "hls");
  assert.equal(classifyRequest(req("https://x/p", { ct: "application/vnd.apple.mpegurl" })).kind, "hls");
});

test("dash", () => {
  assert.equal(classifyRequest(req("https://x/manifest.mpd")).kind, "dash");
  assert.equal(classifyRequest(req("https://x/manifest", { ct: "application/dash+xml" })).kind, "dash");
});

test("big mp4", () => {
  const url = "https://x/video.mp4";
  assert.deepEqual(classifyRequest(req(url, { ct: "video/mp4", len: "5242880" })), { kind: "file", url, size: 5242880 });
});

test("small mp4", () => {
  assert.equal(classifyRequest(req("https://x/video.mp4", { ct: "video/mp4", len: "500000" })), null);
});

test("unknown size file", () => {
  assert.equal(classifyRequest(req("https://x/video.webm", { ct: "video/webm" })), null);
});

test("range from 0", () => {
  const r = req("https://x/v", { ct: "video/mp4", status: 206, range: "bytes=0-", contentRange: "bytes 0-1048575/73400320" });
  assert.equal(classifyRequest(r).size, 73400320);
});

test("mid-file range", () => {
  const r = req("https://x/v.mp4", { ct: "video/mp4", status: 206, range: "bytes=1048576-", contentRange: "bytes 1048576-2097151/73400320" });
  assert.equal(classifyRequest(r), null);
});

test("segments", () => {
  assert.equal(classifyRequest(req("https://x/seg1.ts", { ct: "video/mp2t", len: "2000000" })), null);
  assert.equal(classifyRequest(req("https://x/chunk.m4s", { ct: "video/mp4", len: "2000000" })), null);
  assert.equal(classifyRequest(req("https://x/seg", { ct: "video/mp2t", len: "2000000" })), null);
  assert.equal(classifyRequest(req("https://x/seg", { ct: "video/iso.segment", len: "2000000" })), null);
});

test("POST or 404", () => {
  assert.equal(classifyRequest(req("https://x/a.m3u8", { method: "POST" })), null);
  assert.equal(classifyRequest(req("https://x/a.m3u8", { status: 404 })), null);
});

test("classifyRequest reuses parsedUrl without extra URL parses", () => {
  const hlsUrl = "https://cdn.bitfan.net/live/abc/master.m3u8?token=1";
  const parsedHls = new URL(hlsUrl);
  const mp4Url = "https://x/video.mp4";
  const parsedMp4 = new URL(mp4Url);

  const OriginalURL = globalThis.URL;
  let parses = 0;
  globalThis.URL = new Proxy(OriginalURL, {
    construct(target, args, newTarget) {
      parses++;
      return Reflect.construct(target, args, newTarget);
    },
  });
  try {
    assert.deepEqual(
      classifyRequest({ ...req(hlsUrl, { ct: "application/octet-stream" }), parsedUrl: parsedHls }),
      { kind: "hls", url: hlsUrl, size: null },
    );
    assert.deepEqual(
      classifyRequest({ ...req(mp4Url, { ct: "video/mp4", len: "5242880" }), parsedUrl: parsedMp4 }),
      { kind: "file", url: mp4Url, size: 5242880 },
    );
    assert.equal(parses, 0);

    // Fallback to parsing url when parsedUrl is omitted.
    assert.deepEqual(
      classifyRequest(req(hlsUrl, { ct: "application/octet-stream" })),
      { kind: "hls", url: hlsUrl, size: null },
    );
    assert.equal(parses, 1);
  } finally {
    globalThis.URL = OriginalURL;
  }
});
