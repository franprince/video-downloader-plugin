// Popup: renders the service worker's state and sends user actions back to it.

import { formatDuration, formatSpeed, qualityLabel, typeTag } from "../lib/format.js";
import { buildRows } from "../lib/rows.js";

const DRM_MESSAGE = "DRM-protected — can't be downloaded";
const LIVE_MESSAGE = "Live now — download once the archive is up";

const list = document.getElementById("list");
const empty = document.getElementById("empty");
const banner = document.getElementById("banner");

let port;
let tabId;
let openMenu = null; // key of the item whose quality menu is open
let lastState = null;
const rendered = new Map(); // row key -> {signature, element}

function send(msg) {
  port.postMessage(msg);
}

// --------------------------------------------------------------- DOM helpers

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attrs)) {
    if (name === "onclick") node.addEventListener("click", value);
    else if (name === "className") node.className = value;
    else if (value !== null && value !== undefined && value !== false) node.setAttribute(name, value === true ? "" : value);
  }
  for (const child of children.flat()) if (child !== null && child !== undefined && child !== false) node.append(child);
  return node;
}

function rowIdPrefix(key) {
  let hash = 2166136261;
  for (let i = 0; i < key.length; i++) {
    hash ^= key.charCodeAt(i);
    hash = Math.imul(hash, 16777619);
  }
  const slug = key.replace(/[^a-zA-Z0-9_-]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 24);
  return `row-${slug ? `${slug}-` : ""}${(hash >>> 0).toString(36)}`;
}

function button(label, className, onclick, attrs = {}) {
  return el("button", { type: "button", className, onclick, ...attrs }, label);
}

function scopedButton(label, className, onclick, id, titleId, attrs = {}) {
  return button(label, className, onclick, { id, "aria-labelledby": `${id} ${titleId}`, ...attrs });
}

function card({ titleId, thumbnail, duration, tag, live, title, actions, onDismiss }) {
  const dismissLabel = title ? `Dismiss ${title}` : "Dismiss";
  return el("li", { className: "card" },
    el("div", { className: "thumb" },
      thumbnail ? el("img", { src: thumbnail, alt: "", referrerpolicy: "no-referrer" }) : null,
      duration ? el("span", { className: "duration" }, formatDuration(duration)) : null),
    el("div", { className: "body" },
      el("h2", { className: "title", title },
        live ? el("span", { className: "tag live" }, "LIVE") : null,
        el("span", { className: "tag" }, tag),
        el("span", { id: titleId }, title)),
      el("div", { className: "actions" }, actions)),
    onDismiss ? button("×", "dismiss", onDismiss, { title: "Dismiss", "aria-label": dismissLabel }) : null);
}

const errorText = (message) => el("span", { className: "error", title: message }, message);

// --------------------------------------------------------------- rows

function itemActions(item, { title, idPrefix, titleId }) {
  const info = item.info;
  if (item.status === "probing") {
    return [
      el("span", { className: "muted" }, "Checking…"),
      el("span", { className: "split" }, scopedButton("Download", "primary", null, `${idPrefix}-download`, titleId, { disabled: true })),
    ];
  }
  if (item.status === "failed") {
    if (item.drm) return [errorText(DRM_MESSAGE)];
    return [
      errorText(item.error),
      scopedButton("Retry", "secondary", () => send({ type: "reprobe", tabId, key: item.key }), `${idPrefix}-retry`, titleId),
    ];
  }
  if (info.live) return [el("span", { className: "muted" }, LIVE_MESSAGE)];
  if (info.drm) return [errorText(DRM_MESSAGE)];

  const heights = info.heights || [];
  const download = (height) => {
    openMenu = null;
    send({ type: "download", tabId, key: item.key, height });
  };
  const menuOpen = openMenu === item.key;
  const qualitiesLabel = title ? `Other qualities for ${title}` : "Other qualities";
  return [
    el("span", { className: "quality" }, qualityLabel(heights[0] ?? null)),
    el("span", { className: "split" },
      scopedButton("Download", "primary", () => download(null), `${idPrefix}-download`, titleId),
      heights.length > 1
        ? button("▾", "primary caret", (e) => {
          e.stopPropagation();
          openMenu = menuOpen ? null : item.key;
          rerender();
        }, { title: "Other qualities", "aria-label": qualitiesLabel, "aria-expanded": String(menuOpen) })
        : null),
    menuOpen
      ? el("div", { className: "menu", role: "menu" },
        heights.map((h) => button(qualityLabel(h), "", () => download(h), { role: "menuitem" })))
      : null,
  ];
}

function downloadActions(d, { idPrefix, titleId }) {
  const cancel = scopedButton("Cancel", "danger", () => send({ type: "cancel", downloadId: d.downloadId }), `${idPrefix}-cancel`, titleId);
  switch (d.state) {
    case "downloading": {
      const pct = `${Math.floor(d.percent)}%`;
      return [
        el("div", { className: "bar", role: "progressbar", "aria-valuenow": String(Math.floor(d.percent)) },
          el("div", { className: "fill", style: `width: ${d.percent}%` }),
          el("span", { className: "pct" }, pct)),
        el("span", { className: "speed" }, formatSpeed(d.speed)),
        cancel,
      ];
    }
    case "merging":
      return [el("div", { className: "bar indeterminate" }, el("div", { className: "fill" }), el("span", { className: "pct" }, "Merging…")), cancel];
    case "done":
      return [scopedButton("Show in folder", "primary", () => send({ type: "reveal", path: d.path }), `${idPrefix}-reveal`, titleId, { title: d.path })];
    default:
      return [errorText(d.error), scopedButton("Retry", "secondary", () => send({ type: "retry", downloadId: d.downloadId }), `${idPrefix}-retry`, titleId)];
  }
}

function downloadTag(d) {
  const r = d.request || {};
  return typeTag({ source: r.kind, kind: r.streamKind, extractor: r.extractor, url: r.url });
}

function rowView(row) {
  if (row.rowKind === "download") {
    const d = row.download;
    const key = `download:${d.downloadId}`;
    const idPrefix = rowIdPrefix(key);
    const titleId = `${idPrefix}-title`;
    const title = d.title || "";
    const finished = d.state === "done" || d.state === "error";
    return {
      key,
      signature: JSON.stringify([d.state, d.percent, d.speed, d.error, d.path, d.title, d.thumbnail]),
      build: () => card({
        titleId, thumbnail: d.thumbnail, duration: d.duration, tag: downloadTag(d), title,
        actions: downloadActions(d, { idPrefix, titleId }),
        onDismiss: finished ? () => send({ type: "dismiss", downloadId: d.downloadId }) : null,
      }),
    };
  }
  const item = row.item;
  const key = `item:${item.key}`;
  const idPrefix = rowIdPrefix(key);
  const titleId = `${idPrefix}-title`;
  const title = item.title || item.url;
  return {
    key,
    signature: JSON.stringify([item.status, item.title, item.thumbnail, item.error, item.drm, item.info, openMenu === item.key]),
    build: () => card({
      titleId, thumbnail: item.thumbnail, duration: item.info?.duration, tag: typeTag(item), live: item.info?.live,
      title, actions: itemActions(item, { title, idPrefix, titleId }),
    }),
  };
}

// --------------------------------------------------------------- render

function renderBanner(helper) {
  const show = helper.status === "missing" || helper.status === "deps";
  banner.hidden = !show;
  if (!show) return;
  banner.querySelector(".banner-message").textContent =
    helper.status === "missing" ? `${helper.message} Run this in the brave-video-downloader folder:` : `${helper.message}. Install with:`;
  banner.querySelector("code").textContent = helper.fix;
}

function render(state) {
  lastState = state;
  renderBanner(state.helper);
  const views = buildRows(state.items, state.downloads).map(rowView);
  const keep = new Set(views.map((v) => v.key));
  for (const [key, { element }] of rendered) {
    if (!keep.has(key)) {
      element.remove();
      rendered.delete(key);
    }
  }
  for (const view of views) {
    let entry = rendered.get(view.key);
    if (!entry || entry.signature !== view.signature) {
      const element = view.build();
      entry?.element.replaceWith(element);
      entry = { signature: view.signature, element };
      rendered.set(view.key, entry);
    }
    list.append(entry.element); // keeps DOM order in sync with the rows
  }
  list.hidden = views.length === 0;
  empty.hidden = views.length > 0;
}

function rerender() {
  if (lastState) render(lastState);
}

document.addEventListener("click", () => {
  if (openMenu !== null) {
    openMenu = null;
    rerender();
  }
});
document.getElementById("reconnect").addEventListener("click", () => send({ type: "reconnect" }));

async function init() {
  // ?tab=<id> lets the popup be opened as a normal page for debugging.
  const override = Number(new URLSearchParams(location.search).get("tab"));
  if (override) {
    tabId = override;
  } else {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    tabId = tab?.id ?? -1;
  }
  port = chrome.runtime.connect({ name: "popup" });
  port.onMessage.addListener((msg) => {
    if (msg.type === "state") render(msg);
  });
  send({ type: "subscribe", tabId });
}

init();
