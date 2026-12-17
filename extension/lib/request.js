// What the helper needs to replay a request: a few headers and the browser's cookies.

import { PSL_RULES } from "./psl-data.js";
import { isLocalOrPrivateUrl, parseHttpUrl } from "./url.js";

export { isLocalOrPrivateUrl, parseHttpUrl };

const REPLAY_HEADERS = { referer: "Referer", origin: "Origin", "user-agent": "User-Agent" };

export function sanitizeReferer(refererUrl, targetUrl) {
  const ref = parseHttpUrl(refererUrl);
  if (!ref || isLocalOrPrivateUrl(ref)) return null;
  ref.username = "";
  ref.password = "";
  ref.hash = "";
  if (targetUrl == null) return ref.href;
  const target = parseHttpUrl(targetUrl);
  if (!target) return null;
  if (ref.protocol === "https:" && target.protocol === "http:") return null;
  if (ref.origin === target.origin) return ref.href;
  return `${ref.origin}/`;
}

export function pickReplayHeaders(requestHeaders, targetUrl) {
  const picked = {};
  for (const { name, value } of requestHeaders || []) {
    const canonical = REPLAY_HEADERS[name.toLowerCase()];
    if (!canonical || value === undefined) continue;
    if (canonical === "Referer") {
      const safe = sanitizeReferer(value, targetUrl);
      if (safe) picked.Referer = safe;
      else delete picked.Referer;
    } else {
      picked[canonical] = value;
    }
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
