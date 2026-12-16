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
