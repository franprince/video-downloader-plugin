import { test } from "node:test";
import assert from "node:assert/strict";
import { cookieUrls, pickReplayHeaders, wireCookies } from "../lib/request.js";

test("pickReplayHeaders keeps Referer, Origin and User-Agent", () => {
  assert.deepEqual(
    pickReplayHeaders([
      { name: "referer", value: "https://bitfan.net/live/1" },
      { name: "User-Agent", value: "UA" },
      { name: "Accept", value: "*/*" },
      { name: "origin", value: "https://bitfan.net" },
    ]),
    { Referer: "https://bitfan.net/live/1", "User-Agent": "UA", Origin: "https://bitfan.net" },
  );
});

test("cookieUrls keeps unique http(s) URLs only", () => {
  assert.deepEqual(
    cookieUrls([
      "https://www.bitfan.net/live/1#top",
      "https://cdn2.bitfan-cdn.jp/x.m3u8",
      "https://www.bitfan.net/live/1",
      "http://192.168.1.10/x",
      "about:blank",
      "blob:https://x/1",
      "not a url",
      null,
    ]),
    ["https://www.bitfan.net/live/1", "https://cdn2.bitfan-cdn.jp/x.m3u8", "http://192.168.1.10/x"],
  );
});

test("wireCookies maps and de-duplicates", () => {
  const base = { domain: ".bitfan.net", path: "/", secure: true, httpOnly: true, hostOnly: false,
    storeId: "0", sameSite: "lax", session: false };
  const out = wireCookies([
    { ...base, name: "sid", value: "first", expirationDate: 1798761600.5 },
    { ...base, name: "sid", value: "second", expirationDate: 1798761600.5 },
    { ...base, name: "tok", value: "x", session: true },
  ]);
  assert.deepEqual(out, [
    { name: "sid", value: "first", domain: ".bitfan.net", path: "/", secure: true, httpOnly: true, hostOnly: false,
      expirationDate: 1798761600.5 },
    { name: "tok", value: "x", domain: ".bitfan.net", path: "/", secure: true, httpOnly: true, hostOnly: false },
  ]);
});
