import { test } from "node:test";
import assert from "node:assert/strict";
import { formatDuration, formatSpeed, qualityLabel, typeTag } from "../lib/format.js";

test("formatDuration", () => {
  assert.equal(formatDuration(4352), "1:12:32");
  assert.equal(formatDuration(245), "4:05");
  assert.equal(formatDuration(59.6), "1:00");
  assert.equal(formatDuration(null), "");
  assert.equal(formatDuration(0), "");
});

test("formatSpeed", () => {
  assert.equal(formatSpeed(1536000), "1.5 MB/s");
  assert.equal(formatSpeed(850000), "850 kB/s");
  assert.equal(formatSpeed(12345678), "12.3 MB/s");
  assert.equal(formatSpeed(null), "");
});

test("qualityLabel", () => {
  assert.equal(qualityLabel(1080), "1080p");
  assert.equal(qualityLabel(null), "Best");
  assert.equal(qualityLabel(undefined), "Best");
});

test("typeTag", () => {
  assert.equal(typeTag({ source: "site", extractor: "Youtube" }), "YouTube");
  assert.equal(typeTag({ source: "site", extractor: "YoutubeTab" }), "YouTube");
  assert.equal(typeTag({ source: "site", extractor: "Vimeo" }), "Vimeo");
  assert.equal(typeTag({ source: "site", extractor: "BiliBili" }), "Bilibili");
  assert.equal(typeTag({ source: "site", extractor: "BiliBiliBangumi" }), "Bilibili");
  assert.equal(typeTag({ source: "site", extractor: "BilibiliSpaceVideo" }), "Bilibili");
  assert.equal(typeTag({ source: "site", extractor: "bilibili" }), "Bilibili");
  assert.equal(typeTag({ source: "site", extractor: "Dailymotion" }), "Dailymotion");
  assert.equal(typeTag({ source: "site", extractor: "" }), "Video");
  assert.equal(typeTag({ source: "site" }), "Video");
  assert.equal(typeTag({ source: "stream", kind: "hls", url: "https://x/a.m3u8" }), "HLS");
  assert.equal(typeTag({ source: "stream", kind: "dash", url: "https://x/a.mpd" }), "DASH");
  assert.equal(typeTag({ source: "stream", kind: "file", url: "https://x/a.webm?x=1" }), "WEBM");
  assert.equal(typeTag({ source: "stream", kind: "file", url: "https://x/video" }), "MP4");
});
