// Decide whether a network request is a video worth listing (path B: stream sniffing).

const HLS_TYPES = new Set([
  "application/vnd.apple.mpegurl",
  "application/x-mpegurl",
  "audio/mpegurl",
  "audio/x-mpegurl",
]);
const SEGMENT_TYPES = new Set(["video/mp2t", "video/iso.segment"]);
const SEGMENT_EXTENSIONS = [".ts", ".m4s", ".aac"];
const MIN_FILE_SIZE = 1024 * 1024;

function header(headers, name) {
  const lower = name.toLowerCase();
  return (headers || []).find((h) => h.name.toLowerCase() === lower)?.value ?? null;
}

function fileSize(statusCode, responseHeaders) {
  if (statusCode === 206) {
    const total = /\/(\d+)\s*$/.exec(header(responseHeaders, "Content-Range") || "");
    return total ? Number(total[1]) : null;
  }
  const length = header(responseHeaders, "Content-Length");
  return length && /^\d+$/.test(length) ? Number(length) : null;
}

export function classifyRequest({ url, parsedUrl, method, statusCode, requestHeaders, responseHeaders }) {
  if (method !== "GET" || (statusCode !== 200 && statusCode !== 206)) return null;

  let path;
  try {
    path = (parsedUrl || new URL(url)).pathname.toLowerCase();
  } catch {
    return null;
  }
  const contentType = (header(responseHeaders, "Content-Type") || "").split(";")[0].trim().toLowerCase();

  if (SEGMENT_TYPES.has(contentType) || SEGMENT_EXTENSIONS.some((ext) => path.endsWith(ext))) return null;
  if (path.endsWith(".m3u8") || HLS_TYPES.has(contentType)) return { kind: "hls", url, size: null };
  if (path.endsWith(".mpd") || contentType === "application/dash+xml") return { kind: "dash", url, size: null };

  if (contentType.startsWith("video/") || path.endsWith(".mp4") || path.endsWith(".webm")) {
    const range = header(requestHeaders, "Range");
    if (range && !range.replace(/\s/g, "").startsWith("bytes=0-")) return null; // mid-file range
    const size = fileSize(statusCode, responseHeaders);
    if (size === null || size < MIN_FILE_SIZE) return null;
    return { kind: "file", url, size };
  }
  return null;
}
