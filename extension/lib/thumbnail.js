// Safe raster base64 thumbnail data URL validation shared by popup and service worker.

const SAFE_THUMBNAIL_DATA_URL = /^data:image\/(jpeg|png|webp|gif);base64,[A-Za-z0-9+/]+={0,2}$/;

export function safeThumbnailDataUrl(value) {
  if (typeof value !== "string" || !SAFE_THUMBNAIL_DATA_URL.test(value)) return null;
  return value;
}
