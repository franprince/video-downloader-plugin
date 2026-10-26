// What the helper needs to replay a request: a few headers and the browser's cookies.

const REPLAY_HEADERS = { referer: "Referer", origin: "Origin", "user-agent": "User-Agent" };

// Second-level labels under two-letter country TLDs, e.g. example.co.jp.
const SECOND_LEVEL = new Set(["co", "com", "ne", "or", "ac", "go", "net", "org", "gov", "edu"]);

export function pickReplayHeaders(requestHeaders) {
  const picked = {};
  for (const { name, value } of requestHeaders || []) {
    const canonical = REPLAY_HEADERS[name.toLowerCase()];
    if (canonical && value !== undefined) picked[canonical] = value;
  }
  return picked;
}

function baseDomain(hostname) {
  if (/^[\d.]+$/.test(hostname) || hostname.includes(":")) return hostname; // IPv4 / IPv6
  const labels = hostname.split(".");
  if (labels.length <= 2) return hostname;
  const tld = labels.at(-1);
  const keep = tld.length === 2 && SECOND_LEVEL.has(labels.at(-2)) ? 3 : 2;
  return labels.slice(-keep).join(".");
}

// Domains to ask chrome.cookies.getAll for. Over-collecting is harmless: yt-dlp
// only sends a cookie to the domains it matches.
export function cookieDomains(urls) {
  const domains = new Set();
  for (const url of urls) {
    let parsed;
    try {
      parsed = new URL(url);
    } catch {
      continue;
    }
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") continue;
    domains.add(baseDomain(parsed.hostname.replace(/^\[|\]$/g, "")));
  }
  return [...domains].sort();
}

export function wireCookies(chromeCookies) {
  const seen = new Set();
  const out = [];
  for (const c of chromeCookies) {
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
