// Popup: renders the service worker's state and sends user actions back to it.

import {
  DRM_MESSAGE,
  LIVE_MESSAGE,
  createLiveAnnouncer,
  diffAnnouncements,
  formatBannerMessage,
} from "../lib/announcements.js";
import { formatDuration, formatSpeed, qualityLabel, typeTag } from "../lib/format.js";
import { buildSections } from "../lib/rows.js";
import { createMenuController } from "./menu-controller.js";

const list = document.getElementById("list");
const empty = document.getElementById("empty");
const banner = document.getElementById("banner");
const liveAnnouncer = createLiveAnnouncer({
  politeEl: document.getElementById("live-polite"),
  assertiveEl: document.getElementById("live-assertive"),
});
list.setAttribute("tabindex", "-1");

let port;
let tabId;
let prevState = null;
const menuController = createMenuController({ doc: document });
const rendered = new Map(); // row key -> {signature, element, refs, lastPercent, lastSpeed}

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

export function safeThumbnailUrl(value) {
  if (typeof value !== "string" || !value.trim()) return null;
  try {
    const parsed = new URL(value);
    return parsed.protocol === "http:" || parsed.protocol === "https:" ? parsed.href : null;
  } catch {
    return null;
  }
}

function card({ titleId, thumbnail, duration, tag, live, title, actions, onDismiss }) {
  const safeThumb = safeThumbnailUrl(thumbnail);
  const dismissLabel = title ? `Dismiss ${title}` : "Dismiss";
  return el("li", { className: "card" },
    el("div", { className: "thumb" },
      safeThumb ? el("img", { src: safeThumb, alt: "", referrerpolicy: "no-referrer" }) : null,
      duration ? el("span", { className: "duration" }, formatDuration(duration)) : null),
    el("div", { className: "body" },
      el("h3", { className: "title", title },
        live ? el("span", { className: "tag live" }, "LIVE") : null,
        el("span", { className: "tag" }, tag),
        el("span", { id: titleId }, title)),
      el("div", { className: "actions" }, actions)),
    onDismiss ? button("×", "dismiss", onDismiss, { title: "Dismiss", "aria-label": dismissLabel }) : null);
}

const errorText = (message) => el("span", { className: "error", title: message }, message);

function clampPercent(value) {
  return Number.isFinite(value) ? Math.min(100, Math.max(0, value)) : 0;
}

function progressLabelTarget(download) {
  const title = typeof download.title === "string" ? download.title.trim() : "";
  if (title) return title;
  return typeof download.request?.url === "string" ? download.request.url.trim() : "";
}

function progressBar({ label, percent, indeterminate = false }) {
  if (indeterminate) {
    const fill = el("div", { className: "fill", "aria-hidden": "true" });
    const pct = el("span", { className: "pct" }, "Merging…");
    const bar = el("div", {
      className: "bar indeterminate",
      role: "progressbar",
      "aria-label": label,
      "aria-valuetext": "Merging",
    }, fill, pct);
    return { bar, fill, pct };
  }
  const fillPercent = clampPercent(percent);
  const pctValue = Math.floor(fillPercent);
  const fill = el("div", { className: "fill", "aria-hidden": "true", style: `width: ${fillPercent}%` });
  const pct = el("span", { className: "pct" }, `${pctValue}%`);
  const bar = el("div", {
    className: "bar",
    role: "progressbar",
    "aria-label": label,
    "aria-valuemin": "0",
    "aria-valuemax": "100",
    "aria-valuenow": String(pctValue),
  }, fill, pct);
  return { bar, fill, pct };
}

// --------------------------------------------------------------- rows

const drmErrorResult = () => ({ actions: [errorText(DRM_MESSAGE)], refs: {} });

function buildItemActions(item, { title, idPrefix, titleId }) {
  if (item.status === "probing") {
    return {
      actions: [
        el("span", { className: "muted" }, "Checking…"),
        el("span", { className: "split" }, scopedButton("Download", "primary", null, `${idPrefix}-download`, titleId, { disabled: true })),
      ],
      refs: {},
    };
  }
  if (item.status === "failed") {
    if (item.drm) return drmErrorResult();
    return {
      actions: [
        errorText(item.error),
        scopedButton("Retry", "secondary", () => send({ type: "reprobe", tabId, key: item.key }), `${idPrefix}-retry`, titleId),
      ],
      refs: {},
    };
  }
  const info = item.info;
  if (info.live) {
    return { actions: [el("span", { className: "muted" }, LIVE_MESSAGE)], refs: {} };
  }
  if (info.drm) {
    return drmErrorResult();
  }

  const heights = info.heights || [];
  const download = (height) => {
    const restoreFocus = menuController.isOpen(item.key);
    menuController.close({ restoreFocus });
    send({ type: "download", tabId, key: item.key, height });
  };
  const qualitiesLabel = title ? `Other qualities for ${title}` : "Other qualities";
  let caret = null;
  let menu = null;
  if (heights.length > 1) {
    caret = button("▾", "primary caret", null, { title: "Other qualities", "aria-label": qualitiesLabel });
    menu = el("div", { className: "menu", role: "menu", hidden: true },
      heights.map((h) => button(qualityLabel(h), "", () => download(h), { role: "menuitem", tabindex: "-1" })));
  }

  return {
    actions: [
      el("span", { className: "quality" }, qualityLabel(heights[0] ?? null)),
      el("span", { className: "split" },
        scopedButton("Download", "primary", () => download(null), `${idPrefix}-download`, titleId),
        caret),
      menu,
    ],
    refs: caret && menu ? { caret, menu } : {},
  };
}

function itemActions(item, ctx) {
  const result = buildItemActions(item, ctx);
  if (result.refs.caret && result.refs.menu) menuController.attach(item.key, result.refs);
  else menuController.unregister(item.key);
  return result;
}

function downloadActions(d, { idPrefix, titleId }) {
  const cancel = scopedButton("Cancel", "danger", () => send({ type: "cancel", downloadId: d.downloadId }), `${idPrefix}-cancel`, titleId);
  const labelTarget = progressLabelTarget(d);
  switch (d.state) {
    case "downloading": {
      const label = labelTarget ? `Download progress for ${labelTarget}` : "Download progress";
      const { bar, fill, pct } = progressBar({ label, percent: d.percent });
      const speed = el("span", { className: "speed" }, formatSpeed(d.speed));
      return {
        actions: [bar, speed, cancel],
        refs: { bar, fill, pct, speed },
      };
    }
    case "merging": {
      const label = labelTarget ? `Merging ${labelTarget}` : "Merging download";
      const { bar } = progressBar({ label, indeterminate: true });
      return {
        actions: [bar, cancel],
        refs: {},
      };
    }
    case "done":
      return {
        actions: [scopedButton("Show in folder", "primary", () => send({ type: "reveal", path: d.path }), `${idPrefix}-reveal`, titleId, { title: d.path })],
        refs: {},
      };
    default:
      return {
        actions: [errorText(d.error), scopedButton("Retry", "secondary", () => send({ type: "retry", downloadId: d.downloadId }), `${idPrefix}-retry`, titleId)],
        refs: {},
      };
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
      itemKey: d.itemKey ?? null,
      signature: JSON.stringify([d.state, d.error, d.path, d.title, d.thumbnail, d.request?.url]),
      build: () => {
        const { actions, refs } = downloadActions(d, { idPrefix, titleId });
        const element = card({
          titleId, thumbnail: d.thumbnail, duration: d.duration, tag: downloadTag(d), title,
          actions,
          onDismiss: finished ? () => send({ type: "dismiss", downloadId: d.downloadId }) : null,
        });
        return {
          element,
          refs,
          lastPercent: d.state === "downloading" ? clampPercent(d.percent) : undefined,
          lastSpeed: d.state === "downloading" ? d.speed : undefined,
        };
      },
      patch: (entry) => {
        const { refs } = entry;
        if (d.state !== "downloading" || !refs.bar) return;
        const fillPercent = clampPercent(d.percent);
        if (entry.lastPercent === fillPercent && entry.lastSpeed === d.speed) return;
        if (entry.lastPercent !== fillPercent) {
          const pctValue = Math.floor(fillPercent);
          refs.bar.setAttribute("aria-valuenow", String(pctValue));
          refs.fill.setAttribute("style", `width: ${fillPercent}%`);
          refs.pct.textContent = `${pctValue}%`;
          entry.lastPercent = fillPercent;
        }
        if (entry.lastSpeed !== d.speed) {
          refs.speed.textContent = formatSpeed(d.speed);
          entry.lastSpeed = d.speed;
        }
      },
    };
  }
  const item = row.item;
  const key = `item:${item.key}`;
  const idPrefix = rowIdPrefix(key);
  const titleId = `${idPrefix}-title`;
  const title = item.title || item.url;
  return {
    key,
    itemKey: item.key,
    signature: JSON.stringify([item.status, item.title, item.thumbnail, item.error, item.drm, item.info]),
    build: () => {
      const { actions, refs } = itemActions(item, { title, idPrefix, titleId });
      const element = card({
        titleId, thumbnail: item.thumbnail, duration: item.info?.duration, tag: typeTag(item), live: item.info?.live,
        title, actions,
      });
      return { element, refs };
    },
    patch: () => {
      menuController.sync(item.key);
    },
  };
}

function sectionHeaderView(section) {
  const key = `section:${section.id}`;
  return {
    key,
    itemKey: null,
    signature: section.id,
    build: () => ({
      element: el("li", { className: "section-header", role: "presentation" },
        el("h2", { className: "section-title" }, section.title),
        section.id === "recent"
          ? button("Clear finished", "section-action", () => send({ type: "clearFinished" }))
          : null),
      refs: {},
    }),
  };
}

// --------------------------------------------------------------- focus helpers

function isCardElement(node) {
  return typeof node?.className === "string" && node.className.split(/\s+/).includes("card");
}

function findPrimaryControl(cardEl) {
  return cardEl.querySelector("button.primary:not(:disabled)")
    || cardEl.querySelector("button:not(:disabled):not(.dismiss)")
    || cardEl.querySelector("button:not(:disabled)");
}

function captureFocusContext() {
  const active = document.activeElement;
  if (!active || active === list || !list.contains(active)) return null;
  let cardIndex = 0;
  for (const child of list.children) {
    if (child.contains(active)) {
      for (const [key, entry] of rendered) {
        if (entry.element === child) {
          return {
            active,
            key,
            index: cardIndex,
            itemKey: key.startsWith("item:") ? key.slice(5) : null,
          };
        }
      }
      return { active, key: null, index: cardIndex, itemKey: null };
    }
    if (isCardElement(child)) cardIndex++;
  }
  return null;
}

function focusCard(cardEl) {
  const target = cardEl && findPrimaryControl(cardEl);
  if (!target) return false;
  target.focus();
  return true;
}

function focusRenderedKey(key) {
  return Boolean(key && focusCard(rendered.get(key)?.element));
}

function restoreFocusAfterRender(focusCtx, views) {
  if (!focusCtx) return;
  if (list.contains(focusCtx.active) && document.activeElement === focusCtx.active) return;

  if (focusRenderedKey(focusCtx.key)) return;

  if (focusCtx.itemKey) {
    const matchingDownload = views.find((v) => v.key.startsWith("download:") && v.itemKey === focusCtx.itemKey);
    if (focusRenderedKey(matchingDownload?.key)) return;
  }

  const cards = Array.from(list.children).filter(isCardElement);
  for (let offset = 0; offset < cards.length; offset++) {
    const candidates = offset === 0
      ? [focusCtx.index]
      : [focusCtx.index + offset, focusCtx.index - offset];
    for (const idx of candidates) {
      if (idx < 0 || idx >= cards.length) continue;
      if (focusCard(cards[idx])) return;
    }
  }

  list.focus();
}

// --------------------------------------------------------------- render

function renderBanner(helper) {
  const show = helper.status === "missing" || helper.status === "deps";
  banner.hidden = !show;
  if (!show) return;
  banner.querySelector(".banner-message").textContent = formatBannerMessage(helper);
  banner.querySelector("code").textContent = helper.fix;
}

function render(state) {
  renderBanner(state.helper);
  const focusCtx = captureFocusContext();
  const views = buildSections(state.items, state.downloads).flatMap((section) => [
    sectionHeaderView(section),
    ...section.rows.map(rowView),
  ]);
  const keep = new Set(views.map((v) => v.key));
  for (const [key, { element }] of rendered) {
    if (!keep.has(key)) {
      if (key.startsWith("item:")) menuController.unregister(key.slice(5));
      element.remove();
      rendered.delete(key);
    }
  }
  for (let index = 0; index < views.length; index++) {
    const view = views[index];
    let entry = rendered.get(view.key);
    if (!entry || entry.signature !== view.signature) {
      const built = view.build();
      entry?.element.replaceWith(built.element);
      entry = { signature: view.signature, ...built };
      rendered.set(view.key, entry);
    } else {
      view.patch?.(entry);
    }
    const currentAtIndex = list.children[index];
    if (currentAtIndex !== entry.element) {
      if (currentAtIndex) list.insertBefore(entry.element, currentAtIndex);
      else list.append(entry.element);
    }
  }
  list.hidden = views.length === 0;
  empty.hidden = views.length > 0;
  restoreFocusAfterRender(focusCtx, views);
  const announcements = diffAnnouncements(prevState, state);
  prevState = state;
  liveAnnouncer.announce(announcements);
}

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
