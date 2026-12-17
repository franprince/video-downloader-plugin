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
// A keyword followed only by numbered parts ("seg12.mp4", "chunk-stream0-00001.mp4",
// "frag-1-v1-a1.mp4"). "lecture-chunk-2.mp4" or "Segment_1_Intro.mp4" are real videos; numbered
// names without a leading keyword are caught as a series in TabStore instead.
const CHUNK_FILENAME_RE = /^(?:seg(?:ment)?|chunk|frag(?:ment)?)[-_]?[a-z]*\d+(?:[-_][a-z]*\d+)*\.[a-z0-9]+$/;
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

// A byte range in the query ("?range=0-524287", "&bytestart=0&byteend=…") asks for one chunk;
// only an open range from 0 ("range=0-") is the whole file.
function isRangedQuery(urlObj) {
  if (!urlObj.search) return false;
  for (const [name, value] of urlObj.searchParams) {
    const key = name.toLowerCase();
    const trimmed = value.trim();
    if (key === "range") {
      const match = /^(?:bytes=)?(\d+)-(\d*)$/i.exec(trimmed);
      if (match && (Number(match[1]) > 0 || match[2] !== "")) return true;
    } else if (key === "bytestart") {
      if (/^\d+$/.test(trimmed) && Number(trimmed) > 0) return true;
    } else if (key === "byteend") {
      if (/^\d+$/.test(trimmed)) return true;
    }
  }
  return false;
}

// LL-HLS blocking reloads of a media playlist ("720p.m3u8?_HLS_msn=12&_HLS_part=0"): a new URL on
// every reload, never the playlist to download (the master is fetched without these).
function isLowLatencyReload(urlObj) {
  for (const name of urlObj.searchParams.keys()) {
    if (name.startsWith("_HLS_")) return true;
  }
  return false;
}

function isChunkPath(path) {
  const filename = path.slice(path.lastIndexOf("/") + 1);
  return CHUNK_FILENAME_RE.test(filename) || CHUNK_DIR_RE.test(path);
}

// `type` is the webRequest resource type: "media" is a <video>/<audio> element loading the file
// itself; players fetching chunks do it by script ("xmlhttprequest").
export function classifyRequest({ url, parsedUrl, method, statusCode, requestHeaders, responseHeaders, type }) {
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
  if (path.endsWith(".m3u8") || HLS_TYPES.has(contentType)) {
    return isLowLatencyReload(urlObj) ? null : { kind: "hls", url, size: null };
  }
  if (path.endsWith(".mpd") || contentType === "application/dash+xml") return { kind: "dash", url, size: null };

  if (contentType.startsWith("video/") || path.endsWith(".mp4") || path.endsWith(".webm")) {
    if (isRangedQuery(urlObj) || isChunkPath(path)) return null;
    const range = header(requestHeaders, "Range");
    if (range && !range.replace(/\s/g, "").startsWith("bytes=0-")) return null; // mid-file range
    const size = fileSize(statusCode, responseHeaders);
    if (size === null || size < MIN_FILE_SIZE) return null;
    return type === "media" ? { kind: "file", url, size, mediaElement: true } : { kind: "file", url, size };
  }
  return null;
}
