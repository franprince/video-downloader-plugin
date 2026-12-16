// The popup's sections: active downloads (downloading/merging/cancelling), the tab's videos that
// don't already have a running or finished download, then finished downloads (done/error).

const HIDES_ITEM = new Set(["downloading", "merging", "cancelling", "done"]);
const ACTIVE_DOWNLOAD = new Set(["downloading", "merging", "cancelling"]);

export function buildSections(items, downloads) {
  const busy = new Set(downloads.filter((d) => HIDES_ITEM.has(d.state)).map((d) => d.itemKey));
  const active = [];
  const recent = [];
  for (const download of downloads) {
    if (ACTIVE_DOWNLOAD.has(download.state)) active.push({ rowKind: "download", download });
    else recent.push({ rowKind: "download", download });
  }
  const tab = items
    .filter((item) => !busy.has(item.key))
    .map((item) => ({ rowKind: "item", item }));

  const sections = [];
  if (active.length) sections.push({ id: "active", title: "Active downloads", rows: active });
  if (tab.length) sections.push({ id: "tab", title: "On this tab", rows: tab });
  if (recent.length) sections.push({ id: "recent", title: "Recent downloads", rows: recent });
  return sections;
}

export function buildRows(items, downloads) {
  return buildSections(items, downloads).flatMap((section) => section.rows);
}
