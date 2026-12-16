// What the helper needs to replay a request: a few headers and the browser's cookies.

import { PSL_RULES } from "./psl-data.js";

const REPLAY_HEADERS = { referer: "Referer", origin: "Origin", "user-agent": "User-Agent" };

export function pickReplayHeaders(requestHeaders) {
  const picked = {};
  for (const { name, value } of requestHeaders || []) {
    const canonical = REPLAY_HEADERS[name.toLowerCase()];
    if (canonical && value !== undefined) picked[canonical] = value;
  }
  return picked;
}

// Lazily indexed Public Suffix List rules (ICANN + PRIVATE), grouped by TLD.
let pslRawByTld = null;
const pslRulesByTld = new Map();

function getTldRules(tld) {
  if (!pslRawByTld) {
    pslRawByTld = new Map();
    for (const line of PSL_RULES.split("\n")) {
      const sep = line.indexOf(":");
      if (sep > 0) pslRawByTld.set(line.slice(0, sep), line.slice(sep + 1));
    }
  }
  let rules = pslRulesByTld.get(tld);
  if (rules !== undefined) return rules;
  const raw = pslRawByTld.get(tld);
  rules = raw ? new Set(raw.split(",")) : null;
  pslRulesByTld.set(tld, rules);
  return rules;
}

export function parseHttpUrl(url, { requireString = true } = {}) {
  if (requireString && typeof url !== "string") return null;
  let parsed;
  if (!requireString && url instanceof URL) {
    parsed = url;
  } else {
    try {
      parsed = new URL(url);
    } catch {
      return null;
    }
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
  return parsed;
}

function normalizeHost(host) {
  return host.toLowerCase().replace(/\.+$/, "");
}

function isIpHost(host) {
  return host.includes(":") || /^\d+(?:\.\d+){3}$/.test(host);
}

function siteKey(host) {
  const labels = host.split(".");
  const n = labels.length;
  if (n < 2 || labels.some((l) => !l)) return null;
  const tldRules = getTldRules(labels[n - 1]);
  let suffixLen = 1;
  if (tldRules) {
    for (let m = n; m >= 2; m--) {
      const prefix = labels.slice(n - m, n - 1).join(".");
      if (tldRules.has("!" + prefix)) {
        return labels.slice(n - m).join(".");
      }
      if (suffixLen === 1) {
        if (tldRules.has(prefix)) {
          suffixLen = m;
        } else {
          const wild = m === 2 ? "*" : "*." + labels.slice(n - m + 1, n - 1).join(".");
          if (tldRules.has(wild)) {
            suffixLen = m;
          }
        }
      }
    }
  }
  if (n <= suffixLen) return null;
  return labels.slice(n - suffixLen - 1).join(".");
}

// Schemefully same-site check: matching http/https scheme and either exact IP/localhost host
// or matching registrable site (eTLD+1).
export function isSameSite(urlA, urlB) {
  const a = parseHttpUrl(urlA);
  const b = parseHttpUrl(urlB);
  if (!a || !b || a.protocol !== b.protocol) return false;
  const hostA = normalizeHost(a.hostname);
  const hostB = normalizeHost(b.hostname);
  if (!hostA || !hostB) return false;
  if (hostA === hostB) return true;
  if (hostA === "localhost" || hostB === "localhost" || isIpHost(hostA) || isIpHost(hostB)) return false;
  if (!hostA.includes(".") || !hostB.includes(".")) return false;
  const siteA = siteKey(hostA);
  const siteB = siteKey(hostB);
  return siteA !== null && siteA === siteB;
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

function parseIpv6Groups(v6) {
  let addr = v6;
  const v4Tail = /:(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(addr);
  if (v4Tail) {
    const octets = v4Tail.slice(1).map(Number);
    if (octets.some((n) => n > 255)) return null;
    const hi = ((octets[0] << 8) | octets[1]).toString(16);
    const lo = ((octets[2] << 8) | octets[3]).toString(16);
    addr = `${addr.slice(0, v4Tail.index)}:${hi}:${lo}`;
  }
  const halves = addr.split("::");
  if (halves.length > 2) return null;
  const parsePart = (part) => {
    if (!part) return [];
    const tokens = part.split(":");
    const out = [];
    for (const tok of tokens) {
      if (!/^[0-9a-f]{1,4}$/.test(tok)) return null;
      out.push(parseInt(tok, 16));
    }
    return out;
  };
  const left = parsePart(halves[0]);
  if (!left) return null;
  if (halves.length === 1) return left.length === 8 ? left : null;
  const right = parsePart(halves[1]);
  if (!right) return null;
  const missing = 8 - left.length - right.length;
  if (missing < 1) return null;
  return [...left, ...new Array(missing).fill(0), ...right];
}

function isNonPublicIpv6(v6) {
  const g = parseIpv6Groups(v6);
  if (!g) return true;
  if (g[0] === 0 && g[1] === 0 && g[2] === 0 && g[3] === 0 && g[4] === 0 && g[5] === 0xffff) {
    return isNonPublicIpv4(g[6] >> 8, g[6] & 0xff);
  }
  if ((g[0] & 0xe000) !== 0x2000) return true;
  if (g[0] === 0x2002) return true;
  if (g[0] === 0x3fff && (g[1] & 0xf000) === 0x0000) return true;
  if (g[0] === 0x2001) {
    if (g[1] === 0x0000 || g[1] === 0x0db8) return true;
    if (g[1] === 0x0002 && g[2] === 0x0000) return true;
    if ((g[1] & 0xfff0) === 0x0010) return true;
  }
  return false;
}

// Fast defense-in-depth check for obvious local or private URL literals so the extension
// avoids auto-probing localhost or LAN targets; the native host enforces full DNS/IP checks.
export function isLocalOrPrivateUrl(url) {
  const parsed = parseHttpUrl(url, { requireString: false });
  if (!parsed) return true;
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
    return isNonPublicIpv6(v6);
  }
  return false;
}
