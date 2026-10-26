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

// URLs to ask chrome.cookies.getAll({url}) about: the page and the media. That yields
// exactly the cookies Brave itself would send there, including parent-domain login
// cookies such as .bitfan.net, and nothing for unrelated sites.
export function cookieUrls(urls) {
  const out = new Set();
  for (const url of urls) {
    let parsed;
    try {
      parsed = new URL(url);
    } catch {
      continue;
    }
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") continue;
    parsed.hash = "";
    out.add(parsed.href);
  }
  return [...out];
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
