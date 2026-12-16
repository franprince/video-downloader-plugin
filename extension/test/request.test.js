import { test } from "node:test";
import assert from "node:assert/strict";
import {
  cookieUrls,
  cookieUrlsForRequest,
  filterCookiesForRequest,
  isLocalOrPrivateUrl,
  isSameSite,
  parseHttpUrl,
  pickReplayHeaders,
  wireCookies,
} from "../lib/request.js";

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

test("isLocalOrPrivateUrl detects local, loopback, and private literals", () => {
  const blocked = [
    "http://localhost/video.m3u8",
    "http://sub.localhost:8080/a.m3u8",
    "http://localhost./a.m3u8",
    "http://127.0.0.1/a.m3u8",
    "http://127.0.1.5/a.m3u8",
    "http://0.0.0.0/a.m3u8",
    "http://10.0.0.1/a.m3u8",
    "http://172.16.0.1/a.m3u8",
    "http://172.31.255.255/a.m3u8",
    "http://192.168.1.10/a.m3u8",
    "http://169.254.169.254/latest/meta-data/",
    "http://100.64.0.1/a.m3u8",
    "http://[::1]/a.m3u8",
    "http://[::]/a.m3u8",
    "http://[fe80::1]/a.m3u8",
    "http://[fc00::1]/a.m3u8",
    "http://[fd12:3456::1]/a.m3u8",
    "http://[::ffff:127.0.0.1]/a.m3u8",
    "http://[::ffff:10.0.0.1]/a.m3u8",
    "http://2130706433/a.m3u8",
    "file:///etc/passwd",
    "not a url",
    null,
    undefined,
    new URL("http://127.0.0.1/a.m3u8"),
    new URL("http://localhost./a.m3u8"),
    new URL("file:///etc/passwd"),
  ];
  for (const url of blocked) {
    assert.equal(isLocalOrPrivateUrl(url), true, `expected ${url} to be blocked`);
  }

  const allowed = [
    "https://www.youtube.com/watch?v=abc",
    "https://vimeo.com/76979871",
    "http://93.184.216.34/stream.m3u8",
    "http://172.32.0.1/stream.m3u8",
    "https://[2606:2800:220:1:248:1893:25c8:1946]/stream.m3u8",
    "http://[::ffff:93.184.216.34]/stream.m3u8",
    "http://localhost../a.m3u8",
    new URL("https://www.youtube.com/watch?v=abc"),
  ];
  for (const url of allowed) {
    assert.equal(isLocalOrPrivateUrl(url), false, `expected ${url} to be allowed`);
  }
});

test("isSameSite enforces scheme, registrable site, and exact IP/localhost hosts", () => {
  assert.equal(isSameSite("https://www.bitfan.net/live/1", "https://cdn.bitfan.net/a.m3u8"), true);
  assert.equal(isSameSite("https://bitfan.net/live/1", "https://www.bitfan.net/a.m3u8"), true);
  assert.equal(isSameSite("https://www.bitfan.net./live/1", "https://cdn.bitfan.net/a.m3u8"), true);
  assert.equal(isSameSite("https://www.bitfan.net../live/1", "https://cdn.bitfan.net./a.m3u8"), true);
  assert.equal(isSameSite("https://www.foo.co.uk/watch", "https://media.foo.co.uk/v.m3u8"), true);
  assert.equal(isSameSite("http://127.0.0.1:8080/a", "http://127.0.0.1:9090/b"), true);
  assert.equal(isSameSite("http://localhost:3000/a", "http://localhost:4000/b"), true);
  assert.equal(isSameSite("http://localhost./a", "http://localhost../b"), true);
  assert.equal(isSameSite("http://[::1]:8080/a", "http://[::1]:9090/b"), true);

  // Cross-site cases
  assert.equal(isSameSite("http://www.bitfan.net/live/1", "https://cdn.bitfan.net/a.m3u8"), false);
  assert.equal(isSameSite("https://www.bitfan.net/live/1", "https://cdn2.bitfan-cdn.jp/a.m3u8"), false);
  assert.equal(isSameSite("https://foo.co.uk/watch", "https://bar.co.uk/v.m3u8"), false);
  assert.equal(isSameSite("https://attacker.example/", "http://127.0.0.1:8080/protected.m3u8"), false);
  assert.equal(isSameSite("http://127.0.0.1/a", "http://127.0.0.2/b"), false);
  assert.equal(isSameSite("http://localhost/a", "http://sub.localhost/b"), false);
  assert.equal(isSameSite("about:blank", "https://bitfan.net/a"), false);
  assert.equal(isSameSite(null, "https://bitfan.net/a"), false);
  assert.equal(isSameSite("https://bitfan.net/a", null), false);
  assert.equal(isSameSite(new URL("https://www.bitfan.net/live/1"), "https://cdn.bitfan.net/a.m3u8"), false);
  assert.equal(isSameSite("https://www.bitfan.net/live/1", new URL("https://cdn.bitfan.net/a.m3u8")), false);
});

test("cookieUrlsForRequest does not bundle pageUrl when targetUrl is cross-site", () => {
  assert.deepEqual(
    cookieUrlsForRequest({
      pageUrl: "https://attacker.example/embed",
      targetUrl: "https://victim.example/video.m3u8#frag",
    }),
    ["https://victim.example/video.m3u8"],
  );
  assert.deepEqual(
    cookieUrlsForRequest({
      pageUrl: "https://www.bitfan.net/live/1#top",
      targetUrl: "https://media.bitfan.net/stream.m3u8",
    }),
    ["https://media.bitfan.net/stream.m3u8", "https://www.bitfan.net/live/1"],
  );
});

test("filterCookiesForRequest excludes strict, lax, unspecified, and insecure cookies cross-site", () => {
  const cookies = [
    { name: "strict_c", value: "1", domain: "victim.example", path: "/", secure: true, sameSite: "strict" },
    { name: "lax_c", value: "2", domain: "victim.example", path: "/", secure: true, sameSite: "lax" },
    { name: "unspec_c", value: "3", domain: "victim.example", path: "/", secure: true, sameSite: "unspecified" },
    { name: "none_http", value: "4", domain: "victim.example", path: "/", secure: false, sameSite: "no_restriction" },
    { name: "none_https", value: "5", domain: "victim.example", path: "/", secure: true, sameSite: "no_restriction" },
  ];

  // Cross-site HTTPS target: only SameSite=None + Secure survives.
  assert.deepEqual(
    filterCookiesForRequest(cookies, {
      pageUrl: "https://attacker.example/",
      targetUrl: "https://victim.example/video.m3u8",
    }).map((c) => c.name),
    ["none_https"],
  );

  // Cross-site HTTP target: no cookies survive (Secure cookies cannot be sent over HTTP).
  assert.deepEqual(
    filterCookiesForRequest(cookies, {
      pageUrl: "https://attacker.example/",
      targetUrl: "http://127.0.0.1:8080/protected.m3u8",
    }),
    [],
  );

  // Same-site subdomain target: all cookies (including strict, lax, unspecified) are retained.
  assert.deepEqual(
    filterCookiesForRequest(cookies, {
      pageUrl: "https://www.victim.example/watch",
      targetUrl: "https://cdn.victim.example/video.m3u8",
    }).map((c) => c.name),
    ["strict_c", "lax_c", "unspec_c", "none_http", "none_https"],
  );
});

test("wireCookies applies SameSite filtering when request context is provided", () => {
  const victimCookie = {
    name: "session", value: "canary", domain: "127.0.0.1", path: "/",
    secure: false, httpOnly: true, hostOnly: true, sameSite: "strict", storeId: "0",
  };
  assert.deepEqual(
    wireCookies([victimCookie], {
      pageUrl: "https://attacker.example/",
      targetUrl: "http://127.0.0.1:8080/protected.m3u8",
    }),
    [],
  );
  assert.deepEqual(
    wireCookies([victimCookie], {
      pageUrl: "http://127.0.0.1:8080/watch",
      targetUrl: "http://127.0.0.1:8080/protected.m3u8",
    }),
    [{ name: "session", value: "canary", domain: "127.0.0.1", path: "/", secure: false, httpOnly: true, hostOnly: true }],
  );
});

test("parseHttpUrl and isLocalOrPrivateUrl reuse URL instances without extra parses", () => {
  const publicUrl = new URL("https://cdn.example.com/live/master.m3u8");
  const localUrl = new URL("http://127.0.0.1/a.m3u8");
  const fileUrl = new URL("file:///etc/passwd");

  const OriginalURL = globalThis.URL;
  let parses = 0;
  globalThis.URL = new Proxy(OriginalURL, {
    construct(target, args, newTarget) {
      parses++;
      return Reflect.construct(target, args, newTarget);
    },
  });
  try {
    assert.equal(parseHttpUrl(publicUrl, { requireString: false }), publicUrl);
    assert.equal(parseHttpUrl(fileUrl, { requireString: false }), null);
    assert.equal(parseHttpUrl(publicUrl), null);
    assert.equal(isLocalOrPrivateUrl(publicUrl), false);
    assert.equal(isLocalOrPrivateUrl(localUrl), true);
    assert.equal(isLocalOrPrivateUrl(fileUrl), true);
    assert.equal(parses, 0);

    const parsed = parseHttpUrl("https://cdn.example.com/live/master.m3u8");
    assert.ok(parsed instanceof OriginalURL);
    assert.equal(parses, 1);
  } finally {
    globalThis.URL = OriginalURL;
  }
});
