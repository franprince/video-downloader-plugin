// The popup's rows: every download (newest first, as given), then the tab's videos that
// don't already have a running or finished download.

const HIDES_ITEM = new Set(["downloading", "merging", "done"]);

export function buildRows(items, downloads) {
  const busy = new Set(downloads.filter((d) => HIDES_ITEM.has(d.state)).map((d) => d.itemKey));
  return [
    ...downloads.map((download) => ({ rowKind: "download", download })),
    ...items.filter((item) => !busy.has(item.key)).map((item) => ({ rowKind: "item", item })),
  ];
}
