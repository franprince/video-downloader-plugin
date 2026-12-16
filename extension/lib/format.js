// Small display helpers for the popup.

export function formatDuration(seconds) {
  if (!seconds) return "";
  const total = Math.round(seconds);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = String(total % 60).padStart(2, "0");
  return h ? `${h}:${String(m).padStart(2, "0")}:${s}` : `${m}:${s}`;
}

export function formatSpeed(bytesPerSecond) {
  if (!bytesPerSecond) return "";
  if (bytesPerSecond >= 1e6) return `${(bytesPerSecond / 1e6).toFixed(1)} MB/s`;
  return `${Math.round(bytesPerSecond / 1e3)} kB/s`;
}

export function qualityLabel(height) {
  return height ? `${height}p` : "Best";
}

const SITE_TAGS = [
  [/^Youtube/, "YouTube"],
  [/^Vimeo/, "Vimeo"],
  [/^bilibili/i, "Bilibili"],
];

export function typeTag({ source, kind, extractor, url }) {
  if (source === "site") {
    for (const [pattern, tag] of SITE_TAGS) if (pattern.test(extractor || "")) return tag;
    return extractor || "Video";
  }
  if (kind === "hls" || kind === "dash") return kind.toUpperCase();
  let path = "";
  try {
    path = new URL(url).pathname.toLowerCase();
  } catch {
    // keep the default
  }
  return path.endsWith(".webm") ? "WEBM" : "MP4";
}
