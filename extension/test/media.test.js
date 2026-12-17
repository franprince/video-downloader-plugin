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
  assert.equal(classifyRequest(req("https://x/seg", { ct: "audio/iso.segment", len: "2000000" })), null);
  assert.equal(classifyRequest(req("https://x/video.cmfv", { ct: "video/mp4", len: "2000000" })), null);
  assert.equal(classifyRequest(req("https://x/audio.cmfa", { ct: "video/mp4", len: "2000000" })), null);
  assert.equal(classifyRequest(req("https://x/part.m4f", { ct: "video/mp4", len: "2000000" })), null);
  assert.equal(classifyRequest(req("https://x/part.mp4s", { ct: "video/mp4", len: "2000000" })), null);
});

test("mid-file HTTP 206 without requestHeaders and malformed Content-Range are rejected", () => {
  const base = { url: "https://x/v.mp4", method: "GET", statusCode: 206, requestHeaders: undefined };

  // Byte 0 succeeds even without requestHeaders.
  assert.deepEqual(
    classifyRequest({
      ...base,
      responseHeaders: [
        { name: "Content-Type", value: "video/mp4" },
        { name: "Content-Range", value: "bytes 0-1048575/73400320" },
      ],
    }),
    { kind: "file", url: "https://x/v.mp4", size: 73400320 },
  );

  // Mid-file Content-Range rejected without requestHeaders.
  assert.equal(
    classifyRequest({
      ...base,
      responseHeaders: [
        { name: "Content-Type", value: "video/mp4" },
        { name: "Content-Range", value: "bytes 1048576-2097151/73400320" },
      ],
    }),
    null,
  );

  // Malformed or incomplete Content-Range headers rejected.
  for (const contentRange of ["bytes */73400320", "bytes 0-1048575/*", "items 0-1048575/73400320", ""]) {
    assert.equal(
      classifyRequest({
        ...base,
        responseHeaders: [
          { name: "Content-Type", value: "video/mp4" },
          ...(contentRange ? [{ name: "Content-Range", value: contentRange }] : []),
        ],
      }),
      null,
      `expected null for Content-Range: ${JSON.stringify(contentRange)}`,
    );
  }
});

test("range-in-query URLs are rejected on the file branch for non-zero offsets", () => {
  assert.equal(classifyRequest(req("https://x/video.mp4?range=1048576-2097151", { ct: "video/mp4", len: "2000000" })), null);
  assert.equal(classifyRequest(req("https://x/video.mp4?Range=bytes=512-1048575", { ct: "video/mp4", len: "2000000" })), null);
  assert.equal(classifyRequest(req("https://x/video.mp4?bytestart=1048576&byteend=2097151", { ct: "video/mp4", len: "2000000" })), null);
  assert.equal(classifyRequest(req("https://x/video.mp4?ByteStart=1", { ct: "video/mp4", len: "2000000" })), null);

  // A range with an end is one chunk, even the first (its length isn't the file's size).
  assert.equal(classifyRequest(req("https://x/video.mp4?range=0-2097151", { ct: "video/mp4", len: "2097152" })), null);
  assert.equal(classifyRequest(req("https://x/video.mp4?bytestart=0&byteend=2097151", { ct: "video/mp4", len: "2097152" })), null);

  // An open range from 0 and non-range parameters remain allowed.
  assert.equal(classifyRequest(req("https://x/video.mp4?range=0-", { ct: "video/mp4", len: "2097152" })).kind, "file");
  assert.equal(classifyRequest(req("https://x/video.mp4?range=hd", { ct: "video/mp4", len: "2097152" })).kind, "file");
  assert.equal(classifyRequest(req("https://x/range-rover.mp4?token=abc", { ct: "video/mp4", len: "2097152" })).kind, "file");

  // Manifests are unaffected by range query params.
  assert.equal(classifyRequest(req("https://x/master.m3u8?range=100-200")).kind, "hls");
});

test("chunk path patterns are rejected on the file branch without affecting normal videos or manifests", () => {
  for (const url of [
    "https://x/seg1.mp4",
    "https://x/seg-001.mp4",
    "https://x/segment_12.mp4",
    "https://x/chunk-stream0-00001.mp4",
    "https://x/frag-1-v1-a1.mp4",
    "https://x/chunk/42.mp4",
    "https://x/seg/12",
  ]) {
    assert.equal(classifyRequest(req(url, { ct: "video/mp4", len: "2000000" })), null, `expected null for ${url}`);
  }

  // Normal full videos and manifests remain allowed.
  assert.equal(classifyRequest(req("https://x/segments/full-movie.mp4", { ct: "video/mp4", len: "2000000" })).kind, "file");
  assert.equal(classifyRequest(req("https://x/chunks-of-ice.webm", { ct: "video/webm", len: "2000000" })).kind, "file");
  for (const url of ["https://x/Segment_1_Intro.mp4", "https://x/lecture-chunk-2.mp4", "https://x/fragment-of-memory.mp4"]) {
    assert.equal(classifyRequest(req(url, { ct: "video/mp4", len: "2000000" })).kind, "file", `expected a file for ${url}`);
  }
  assert.equal(classifyRequest(req("https://x/chunk-0.m3u8")).kind, "hls");
  assert.equal(classifyRequest(req("https://x/seg-1.mpd")).kind, "dash");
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

test("LL-HLS blocking playlist reloads are not listed; the playlist itself is", () => {
  assert.equal(classifyRequest(req("https://x/live/720p.m3u8?_HLS_msn=12&_HLS_part=0")), null);
  assert.equal(classifyRequest(req("https://x/live/720p.m3u8?_HLS_skip=YES")), null);
  assert.equal(classifyRequest(req("https://x/live/master.m3u8?token=abc")).kind, "hls");
});

test("a file loaded by a <video> element is marked as such; one fetched by script is not", () => {
  const base = { method: "GET", statusCode: 200, requestHeaders: [], responseHeaders: [
    { name: "Content-Type", value: "video/mp4" }, { name: "Content-Length", value: "5000000" }] };
  assert.equal(classifyRequest({ ...base, url: "https://x/lesson-1.mp4", type: "media" }).mediaElement, true);
  assert.equal(classifyRequest({ ...base, url: "https://x/12.mp4", type: "xmlhttprequest" }).mediaElement, undefined);
});
