// Lightweight HTTP(S) URL parsing and local/private host validation helpers.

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
