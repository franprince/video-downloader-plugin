// What the helper needs to replay a request: a few headers and the browser's cookies.

const REPLAY_HEADERS = { referer: "Referer", origin: "Origin", "user-agent": "User-Agent" };

export function pickReplayHeaders(requestHeaders) {
  const picked = {};
  for (const { name, value } of requestHeaders || []) {
    const canonical = REPLAY_HEADERS[name.toLowerCase()];
    if (canonical && value !== undefined) picked[canonical] = value;
  }
  return picked;
}

// Common two-label public suffixes so e.g. foo.co.uk and bar.co.uk are not treated as same-site.
const MULTI_PART_SUFFIXES = new Set([
  "co.uk", "org.uk", "gov.uk", "ac.uk", "me.uk", "net.uk",
  "co.jp", "ne.jp", "or.jp", "go.jp", "ac.jp", "ed.jp", "gr.jp", "lg.jp",
  "com.au", "net.au", "org.au", "edu.au", "gov.au",
  "co.nz", "net.nz", "org.nz",
  "com.br", "net.br", "org.br",
  "com.cn", "net.cn", "org.cn",
  "com.tw", "com.hk", "com.sg", "com.mx",
  "co.kr", "co.in", "co.za", "co.id", "co.il",
  "com.ar", "com.tr", "com.ua",
]);

function parseHttpUrl(url) {
  if (typeof url !== "string") return null;
  let parsed;
  try {
    parsed = new URL(url);
  } catch {
    return null;
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
  return parsed;
}

function isIpHost(host) {
  return host.includes(":") || /^\d+(?:\.\d+){3}$/.test(host);
}

function siteKey(host) {
  const normalized = host.toLowerCase().replace(/\.+$/, "");
  if (!normalized) return null;
  if (normalized === "localhost" || isIpHost(normalized)) return normalized;
  const labels = normalized.split(".");
  if (labels.length <= 2) return normalized;
  const lastTwo = labels.slice(-2).join(".");
  if (MULTI_PART_SUFFIXES.has(lastTwo) && labels.length >= 3) {
    return labels.slice(-3).join(".");
  }
  return lastTwo;
}

// Schemefully same-site check: matching http/https scheme and either exact IP/localhost host
// or matching registrable site (eTLD+1).
export function isSameSite(urlA, urlB) {
  const a = parseHttpUrl(urlA);
  const b = parseHttpUrl(urlB);
  if (!a || !b || a.protocol !== b.protocol) return false;
  const hostA = a.hostname.toLowerCase().replace(/\.+$/, "");
  const hostB = b.hostname.toLowerCase().replace(/\.+$/, "");
  if (!hostA || !hostB) return false;
  if (hostA === hostB) return true;
  if (hostA === "localhost" || hostB === "localhost" || isIpHost(hostA) || isIpHost(hostB)) return false;
  if (!hostA.includes(".") || !hostB.includes(".")) return false;
  return siteKey(hostA) === siteKey(hostB);
}

// URLs to ask chrome.cookies.getAll({url}) about: unique http(s) URLs with fragments stripped.
export function cookieUrls(urls) {
  const out = new Set();
  for (const url of urls) {
    const parsed = parseHttpUrl(url);
    if (!parsed) continue;
    parsed.hash = "";
    out.add(parsed.href);
  }
  return [...out];
}

// Scope cookie lookup URLs to the target request. Only include pageUrl when it is same-site
// with targetUrl so cross-site targets never receive the embedding page's cookies.
export function cookieUrlsForRequest({ targetUrl, pageUrl } = {}) {
  return isSameSite(pageUrl, targetUrl) ? cookieUrls([targetUrl, pageUrl]) : cookieUrls([targetUrl]);
}

// Enforce browser SameSite rules: cross-site requests may only carry cookies with
// sameSite === "no_restriction" and secure === true over HTTPS. Unspecified SameSite
// is treated as Lax (excluded cross-site), matching Chromium/Brave.
export function filterCookiesForRequest(cookies, { pageUrl, targetUrl } = {}) {
  const list = cookies || [];
  if (isSameSite(pageUrl, targetUrl)) return [...list];
  const target = parseHttpUrl(targetUrl);
  if (!target || target.protocol !== "https:") return [];
  return list.filter((c) => c.sameSite === "no_restriction" && c.secure === true);
}

export function wireCookies(chromeCookies, context = null) {
  const eligible = context ? filterCookiesForRequest(chromeCookies, context) : chromeCookies;
  const seen = new Set();
  const out = [];
  for (const c of eligible) {
    const id = `${c.domain}|${c.path}|${c.name}`;
    if (seen.has(id)) continue;
    seen.add(id);
    const cookie = { name: c.name, value: c.value, domain: c.domain, path: c.path, secure: !!c.secure,
      httpOnly: !!c.httpOnly, hostOnly: !!c.hostOnly };
    if (c.expirationDate !== undefined) cookie.expirationDate = c.expirationDate;
    out.push(cookie);
  }
  return out;
}

function isNonPublicIpv4(a, b) {
  return (
    a === 0 ||
    a === 10 ||
    (a === 100 && b >= 64 && b <= 127) ||
    a === 127 ||
    (a === 169 && b === 254) ||
    (a === 172 && b >= 16 && b <= 31) ||
    (a === 192 && b === 168) ||
    a >= 224
  );
}

// Fast defense-in-depth check for obvious local or private URL literals so the extension
// avoids auto-probing localhost or LAN targets; the native host enforces full DNS/IP checks.
export function isLocalOrPrivateUrl(url) {
  let parsed;
  try {
    parsed = new URL(url);
  } catch {
    return true;
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return true;
  const host = parsed.hostname.toLowerCase().replace(/\.$/, "");
  if (!host || host === "localhost" || host.endsWith(".localhost")) return true;

  const v4 = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(host);
  if (v4) {
    const octets = v4.slice(1).map(Number);
    if (octets.some((n) => n > 255)) return true;
    return isNonPublicIpv4(octets[0], octets[1]);
  }

  if (host.startsWith("[") && host.endsWith("]")) {
    const v6 = host.slice(1, -1).split("%", 1)[0];
    if (v6 === "::1" || v6 === "::") return true;
    const mappedHex = /^::ffff:([0-9a-f]{1,4}):([0-9a-f]{1,4})$/.exec(v6);
    if (mappedHex) {
      const hi = parseInt(mappedHex[1], 16);
      return isNonPublicIpv4(hi >> 8, hi & 0xff);
    }
    const mappedV4 = /^::ffff:(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(v6);
    if (mappedV4) {
      return isNonPublicIpv4(Number(mappedV4[1]), Number(mappedV4[2]));
    }
    const firstMatch = /^([0-9a-f]{1,4}):/.exec(v6);
    if (firstMatch) {
      const first = parseInt(firstMatch[1], 16);
      if ((first & 0xffc0) === 0xfe80 || (first & 0xfe00) === 0xfc00 || (first & 0xff00) === 0xff00) {
        return true;
      }
    }
  }
  return false;
}
