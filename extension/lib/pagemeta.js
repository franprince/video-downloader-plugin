// Injected into the page with chrome.scripting.executeScript, so it must be self-contained.
export function readPageMeta() {
  const absolute = (url) => {
    const trimmed = typeof url === "string" ? url.trim() : "";
    if (!trimmed) return null;
    try {
      const parsed = new URL(trimmed, document.baseURI);
      return parsed.protocol === "http:" || parsed.protocol === "https:" ? parsed.href : null;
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
