// Injected into the page with chrome.scripting.executeScript, so it must be self-contained.
export function readPageMeta() {
  const isNonPublicIpv4 = (a, b) =>
    a === 0 ||
    a === 10 ||
    (a === 100 && b >= 64 && b <= 127) ||
    a === 127 ||
    (a === 169 && b === 254) ||
    (a === 172 && b >= 16 && b <= 31) ||
    (a === 192 && b === 168) ||
    a >= 224;
  const isLocalOrPrivateHost = (hostname) => {
    const host = hostname.toLowerCase().replace(/\.$/, "");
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
  };
  const absolute = (url) => {
    const trimmed = typeof url === "string" ? url.trim() : "";
    if (!trimmed) return null;
    try {
      const parsed = new URL(trimmed, document.baseURI);
      if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
      return isLocalOrPrivateHost(parsed.hostname) ? null : parsed.href;
    } catch {
      return null;
    }
  };
  const poster = [...document.querySelectorAll("video[poster]")].map((v) => v.getAttribute("poster")).find(Boolean);
  const image = document.querySelector(
    'meta[property="og:image"], meta[name="og:image"], meta[name="twitter:image"]',
  )?.content;
  return { title: document.title, thumbnail: absolute(poster) || absolute(image) };
}

export function createTabThumbnailCache({ fetchThumbnail }) {
  const cache = new Map(); // tabId -> Promise<string | null>

  function get(tabId) {
    const existing = cache.get(tabId);
    if (existing) return existing;
    let promise;
    try {
      promise = Promise.resolve(fetchThumbnail(tabId));
    } catch (err) {
      return Promise.reject(err);
    }
    const entry = promise.catch((err) => {
      if (cache.get(tabId) === entry) cache.delete(tabId);
      throw err;
    });
    cache.set(tabId, entry);
    return entry;
  }

  function clear(tabId) {
    cache.delete(tabId);
  }

  return { get, clear };
}
