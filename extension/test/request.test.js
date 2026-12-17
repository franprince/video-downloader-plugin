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
  sanitizeReferer,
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
    "http://[::7f00:1]/canary.png",
    "http://[::127.0.0.1]/canary.png",
    "http://[::5db8:d822]/canary.png",
    "http://[64:ff9b::127.0.0.1]/canary.png",
    "http://[100::1]/canary.png",
    "http://[fe80::1]/a.m3u8",
    "http://[fec0::1]/a.m3u8",
    "http://[fc00::1]/a.m3u8",
    "http://[fd12:3456::1]/a.m3u8",
    "http://[ff02::1]/a.m3u8",
    "http://[2001:db8::1]/a.m3u8",
    "http://[2001::1]/a.m3u8",
    "http://[2001:2::1]/a.m3u8",
    "http://[2001:10::1]/a.m3u8",
    "http://[2002:7f00:1::1]/a.m3u8",
    "http://[3fff::1]/a.m3u8",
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

test("isSameSite enforces Public Suffix List rules (ICANN, private, wildcards, exceptions, bare suffixes, IDN)", () => {
  // Private hosting suffixes: independent sites are cross-site; subdomains of one site are same-site.
  assert.equal(isSameSite("https://attacker.github.io/page", "https://victim.github.io/video.m3u8"), false);
  assert.equal(isSameSite("https://a.victim.github.io/page", "https://b.victim.github.io/video.m3u8"), true);
  assert.equal(isSameSite("https://attacker.pages.dev/page", "https://victim.pages.dev/video.m3u8"), false);
  assert.equal(isSameSite("https://cdn.victim.pages.dev/a", "https://www.victim.pages.dev/b"), true);
  assert.equal(isSameSite("https://attacker.netlify.app/a", "https://victim.netlify.app/b"), false);
  assert.equal(isSameSite("https://attacker.herokuapp.com/a", "https://victim.herokuapp.com/b"), false);

  // Unlisted ICANN ccSLDs: independent sites are cross-site; subdomains of one site are same-site.
  assert.equal(isSameSite("https://evil.com.pl/master.m3u8", "https://bank.com.pl/720.m3u8"), false);
  assert.equal(isSameSite("https://www.example.com.pl/watch", "https://cdn.example.com.pl/720.m3u8"), true);
  assert.equal(isSameSite("https://evil.co.th/a", "https://bank.co.th/b"), false);
  assert.equal(isSameSite("https://www.example.co.th/a", "https://cdn.example.co.th/b"), true);

  // Wildcard rules (*.ck, *.kawasaki.jp) and exception rules (!www.ck, !city.kawasaki.jp).
  assert.equal(isSameSite("https://a.foo.ck/x", "https://b.foo.ck/y"), false);
  assert.equal(isSameSite("https://sub1.a.foo.ck/x", "https://sub2.a.foo.ck/y"), true);
  assert.equal(isSameSite("https://www.ck/x", "https://sub.www.ck/y"), true);
  assert.equal(isSameSite("https://a.www.ck/x", "https://b.www.ck/y"), true);
  assert.equal(isSameSite("https://www.ck/x", "https://other.ck/y"), false);
  assert.equal(isSameSite("https://a.other.kawasaki.jp/x", "https://b.other.kawasaki.jp/y"), false);
  assert.equal(isSameSite("https://city.kawasaki.jp/x", "https://cdn.city.kawasaki.jp/y"), true);

  // Bare public suffixes never match any other host (including subdomains or other bare public suffixes).
  assert.equal(isSameSite("https://github.io/a", "https://attacker.github.io/b"), false);
  assert.equal(isSameSite("https://co.uk/a", "https://foo.co.uk/b"), false);
  assert.equal(isSameSite("https://github.io/a", "https://co.uk/b"), false);
  assert.equal(isSameSite("https://foo.ck/a", "https://a.foo.ck/b"), false);
  assert.equal(isSameSite("https://foo.ck/a", "https://bar.ck/b"), false);
  assert.equal(isSameSite("https://github.io/a", "https://github.io/b"), true);

  // Punycode / IDN normalization and case/trailing-dot folding.
  assert.equal(isSameSite("https://a.食狮.公司.cn/x", "https://b.食狮.公司.cn/y"), true);
  assert.equal(isSameSite("https://a.食狮.公司.cn/x", "https://b.xn--85x722f.xn--55qx5d.cn./y"), true);
  assert.equal(isSameSite("https://evil.公司.cn/x", "https://bank.公司.cn/y"), false);
  assert.equal(isSameSite("https://ATTACKER.GITHUB.IO./page", "https://victim.github.io/video.m3u8"), false);
});

test("cookieUrlsForRequest and wireCookies isolate cookies across PSL cross-site pairs", () => {
  const cookies = [
    { name: "session_strict", value: "marker-strict", domain: "victim.github.io", path: "/", secure: true, sameSite: "strict" },
    { name: "session_lax", value: "marker-lax", domain: "victim.github.io", path: "/", secure: true, sameSite: "lax" },
    { name: "session_unspec", value: "marker-unspec", domain: "victim.github.io", path: "/", secure: true, sameSite: "unspecified" },
    { name: "session_none_http", value: "marker-http", domain: "victim.github.io", path: "/", secure: false, sameSite: "no_restriction" },
    { name: "session_none", value: "marker-none", domain: "victim.github.io", path: "/", secure: true, sameSite: "no_restriction" },
  ];

  const crossSitePairs = [
    { pageUrl: "https://attacker.github.io/page", targetUrl: "https://victim.github.io/video.m3u8" },
    { pageUrl: "https://evil.com.pl/page", targetUrl: "https://bank.com.pl/video.m3u8" },
    { pageUrl: "https://attacker.pages.dev/page", targetUrl: "https://victim.pages.dev/video.m3u8" },
  ];

  for (const pair of crossSitePairs) {
    assert.deepEqual(cookieUrlsForRequest(pair), [pair.targetUrl]);
    assert.deepEqual(
      wireCookies(cookies, pair).map((c) => c.name),
      ["session_none"],
    );
    assert.deepEqual(
      wireCookies([cookies[0], cookies[1]], pair),
      [],
    );
  }

  // Same-site subdomain under an unlisted ccSLD keeps pageUrl and all cookies.
  const sameSitePair = {
    pageUrl: "https://www.example.com.pl/watch",
    targetUrl: "https://cdn.example.com.pl/video.m3u8",
  };
  assert.deepEqual(cookieUrlsForRequest(sameSitePair), [sameSitePair.targetUrl, sameSitePair.pageUrl]);
  assert.deepEqual(
    wireCookies(cookies, sameSitePair).map((c) => c.name),
    ["session_strict", "session_lax", "session_unspec", "session_none_http", "session_none"],
  );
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

test("sanitizeReferer enforces strict-origin-when-cross-origin and strips credentials/fragments", () => {
  // Same-origin: strips username, password, hash, normalizes default ports, keeps path and query.
  assert.equal(
    sanitizeReferer("https://user:pass@example.com:443/watch?v=1#secret", "https://example.com/stream.m3u8"),
    "https://example.com/watch?v=1",
  );
  assert.equal(
    sanitizeReferer("http://example.com:80/watch?a=1#frag", "http://example.com/video.mp4"),
    "http://example.com/watch?a=1",
  );

  // Cross-origin: reduces to origin + trailing slash (preserving non-default port).
  assert.equal(
    sanitizeReferer("https://user:pass@blog.example.com/post?token=xyz#top", "https://player.vimeo.com/video/123"),
    "https://blog.example.com/",
  );
  assert.equal(
    sanitizeReferer("https://blog.example.com:8443/post?a=1", "https://blog.example.com/video.mp4"),
    "https://blog.example.com:8443/",
  );
  // HTTP -> HTTPS upgrade is cross-origin, not a downgrade.
  assert.equal(
    sanitizeReferer("http://example.com/page?a=1#hash", "https://example.com/video.mp4"),
    "http://example.com/",
  );

  // HTTPS -> HTTP downgrade: rejected.
  assert.equal(sanitizeReferer("https://example.com/page", "http://example.com/video.mp4"), null);
  assert.equal(sanitizeReferer("https://example.com/page", "http://cdn.example.net/video.mp4"), null);

  // Non-HTTP, local, and private origins: rejected.
  for (const bad of [
    "chrome://settings",
    "file:///etc/passwd",
    "about:blank",
    "http://localhost/page",
    "https://app.localhost:3000/page",
    "http://127.0.0.1:8080/page",
    "http://192.168.1.10/page",
    "http://[::1]/page",
    "not-a-url",
    "",
    null,
  ]) {
    assert.equal(sanitizeReferer(bad, "https://example.com/video.mp4"), null, `expected ${bad} to be rejected`);
  }

  // Omitted targetUrl still strips credentials/hash and blocks local/non-HTTP.
  assert.equal(
    sanitizeReferer("https://user:pass@example.com/live/1?k=v#frag"),
    "https://example.com/live/1?k=v",
  );
  assert.equal(sanitizeReferer("http://127.0.0.1/live/1"), null);
});

test("pickReplayHeaders sanitizes Referer against targetUrl and drops unsafe Referer values", () => {
  assert.deepEqual(
    pickReplayHeaders(
      [
        { name: "referer", value: "https://user:pass@blog.example.com/private/path?token=1#frag" },
        { name: "Origin", value: "https://blog.example.com" },
        { name: "User-Agent", value: "UA" },
      ],
      "https://cdn.example.net/master.m3u8",
    ),
    { Referer: "https://blog.example.com/", Origin: "https://blog.example.com", "User-Agent": "UA" },
  );

  assert.deepEqual(
    pickReplayHeaders(
      [
        { name: "Referer", value: "https://blog.example.com/private" },
        { name: "User-Agent", value: "UA" },
      ],
      "http://cdn.example.net/master.m3u8",
    ),
    { "User-Agent": "UA" },
  );

  assert.deepEqual(
    pickReplayHeaders(
      [{ name: "Referer", value: "http://127.0.0.1:8080/admin" }],
      "https://cdn.example.net/master.m3u8",
    ),
    {},
  );
});
