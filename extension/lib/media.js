// Decide whether a network request is a video worth listing (path B: stream sniffing).

const HLS_TYPES = new Set([
  "application/vnd.apple.mpegurl",
  "application/x-mpegurl",
  "audio/mpegurl",
  "audio/x-mpegurl",
]);
const SEGMENT_TYPES = new Set(["video/mp2t", "video/iso.segment", "audio/iso.segment"]);
const SEGMENT_EXTENSIONS = [".ts", ".m4s", ".aac", ".cmfv", ".cmfa", ".m4f", ".mp4s"];
const MIN_FILE_SIZE = 1024 * 1024;
const CONTENT_RANGE_RE = /^\s*bytes\s+(\d+)-(\d+)\/(\d+)\s*$/i;
const CHUNK_FILENAME_RE = /^(?:seg(?:ment)?|chunk|frag(?:ment)?)(?:[-_.]|\d)|[-_.](?:seg(?:ment)?|chunk|frag(?:ment)?)[-_.]?\d+(?:[-_.]|$)/;
const CHUNK_DIR_RE = /(?:^|\/)(?:seg(?:ment)?|chunk|frag(?:ment)?)\/\d+(?:\.[a-z0-9]+)?$/;

function header(headers, name) {
  const lower = name.toLowerCase();
  return (headers || []).find((h) => h.name.toLowerCase() === lower)?.value ?? null;
}

function fileSize(statusCode, responseHeaders) {
  if (statusCode === 206) {
    const match = CONTENT_RANGE_RE.exec(header(responseHeaders, "Content-Range") || "");
    if (!match || Number(match[1]) !== 0) return null;
    return Number(match[3]);
  }
  const length = header(responseHeaders, "Content-Length");
  return length && /^\d+$/.test(length) ? Number(length) : null;
}

function isRangedQuery(urlObj) {
  if (!urlObj.search) return false;
  for (const [name, value] of urlObj.searchParams) {
    const key = name.toLowerCase();
    const trimmed = value.trim();
    if (key === "range") {
      const match = /^(?:bytes=)?(\d+)-/i.exec(trimmed);
      if (match && Number(match[1]) > 0) return true;
    } else if (key === "bytestart") {
      if (/^\d+$/.test(trimmed) && Number(trimmed) > 0) return true;
    }
  }
  return false;
}

function isChunkPath(path) {
  const filename = path.slice(path.lastIndexOf("/") + 1);
  return CHUNK_FILENAME_RE.test(filename) || CHUNK_DIR_RE.test(path);
}

export function classifyRequest({ url, parsedUrl, method, statusCode, requestHeaders, responseHeaders }) {
  if (method !== "GET" || (statusCode !== 200 && statusCode !== 206)) return null;

  let urlObj;
  try {
    urlObj = parsedUrl || new URL(url);
  } catch {
    return null;
  }
  const path = urlObj.pathname.toLowerCase();
  const contentType = (header(responseHeaders, "Content-Type") || "").split(";")[0].trim().toLowerCase();

  if (SEGMENT_TYPES.has(contentType) || SEGMENT_EXTENSIONS.some((ext) => path.endsWith(ext))) return null;
  if (path.endsWith(".m3u8") || HLS_TYPES.has(contentType)) return { kind: "hls", url, size: null };
  if (path.endsWith(".mpd") || contentType === "application/dash+xml") return { kind: "dash", url, size: null };

  if (contentType.startsWith("video/") || path.endsWith(".mp4") || path.endsWith(".webm")) {
    if (isRangedQuery(urlObj) || isChunkPath(path)) return null;
    const range = header(requestHeaders, "Range");
    if (range && !range.replace(/\s/g, "").startsWith("bytes=0-")) return null; // mid-file range
    const size = fileSize(statusCode, responseHeaders);
    if (size === null || size < MIN_FILE_SIZE) return null;
    return { kind: "file", url, size };
  }
  return null;
}
