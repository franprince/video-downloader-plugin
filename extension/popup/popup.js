// Popup: renders the service worker's state and sends user actions back to it.

import {
  CONNECTING_MESSAGE,
  DRM_MESSAGE,
  LIVE_MESSAGE,
  PORT_DISCONNECTED_MESSAGE,
  PORT_RECONNECTED_MESSAGE,
  RECONNECTING_MESSAGE,
  createLiveAnnouncer,
  diffAnnouncements,
  formatBannerMessage,
} from "../lib/announcements.js";
import { formatDuration, formatSpeed, qualityLabel, typeTag } from "../lib/format.js";
import { safeThumbnailDataUrl } from "../lib/thumbnail.js";
import { isLocalOrPrivateUrl, parseHttpUrl } from "../lib/url.js";
import { buildSections } from "../lib/rows.js";
import { createMenuController } from "./menu-controller.js";

export { safeThumbnailDataUrl };

const list = document.getElementById("list");
const empty = document.getElementById("empty");
const banner = document.getElementById("banner");
const copyCommandBtn = document.getElementById("copy-command");
const liveAnnouncer = createLiveAnnouncer({
  politeEl: document.getElementById("live-polite"),
  assertiveEl: document.getElementById("live-assertive"),
});
list.setAttribute("tabindex", "-1");
empty.setAttribute("tabindex", "-1");
banner.setAttribute("tabindex", "-1");

const PORT_RECONNECT_BASE_MS = 100;
const PORT_RECONNECT_MAX_MS = 2000;
const PORT_RECONNECT_MAX_ATTEMPTS = 10;

let port = null;
let portStatus = "reconnecting"; // "connected" | "reconnecting" | "disconnected"
let tabId;
let portReconnectTimer = null;
let portReconnectAttempts = 0;
let popupClosing = false;
let prevState = null;
let currentFix = "";
let copyResetTimer = null;
const menuController = createMenuController({ doc: document });
const rendered = new Map(); // row key -> {snapshot, element, refs, lastPercent, lastSpeed, overflowChecked}
const renderedSections = new Map(); // section id -> {snapshot, element, refs: {header, cardList}}
const expandedErrors = new Set(); // row keys with inline expanded error details
const revealErrors = new Map(); // downloadId -> transient reveal failure message
const cancelErrors = new Map(); // downloadId -> transient cancel failure message
const pendingDownloads = new Set(); // item keys with a pending download click until next state update
const pendingRetries = new Set(); // downloadIds with a pending retry click until next state update
// The new row's Cancel takes the Download button's place (and focus), so the second click of a
// double-click, or a repeated Enter, would cancel the download just started. Ignore it briefly.
const CANCEL_GUARD_MS = 700;
const recentDownloadClicks = new Map(); // item key -> Date.now() of its Download click
const failedThumbnails = new Set(); // thumbnail URLs that failed to load during this popup session
const resolvedThumbnails = new Map(); // normalized http(s) thumbnail URL -> validated data:image/... URI
const pendingThumbnails = new Set(); // normalized http(s) thumbnail URLs currently requested from helper
const observedThumbnails = new Map(); // card element -> rendered entry awaiting viewport intersection
const THUMBNAIL_ROOT_MARGIN = "160px 0px";
let thumbnailObserver = null;
let currentHelperReady = false;

function clearPortReconnectTimer() {
  if (portReconnectTimer !== null) {
    clearTimeout(portReconnectTimer);
    portReconnectTimer = null;
  }
}

function disconnectCurrentPort() {
  const stale = port;
  port = null;
  pendingThumbnails.clear();
  if (stale && typeof stale.disconnect === "function") {
    try {
      stale.disconnect();
    } catch {
      // Port may already be closed.
    }
  }
}

// Called once the automatic reconnects have run out.
function enterPortDisconnected() {
  if (portStatus === "disconnected") return;
  portStatus = "disconnected";
  const disconnectAnnouncement = [{ politeness: "assertive", text: PORT_DISCONNECTED_MESSAGE }];
  if (prevState) {
    render(prevState, { extraAnnouncements: disconnectAnnouncement });
    return;
  }
  const focusCtx = captureFocusContext();
  menuController.close();
  pendingThumbnails.clear();
  clearThumbnailObservations();
  renderBanner(null);
  list.hidden = true;
  empty.hidden = true;
  restoreFocusAfterRender(focusCtx, []);
  liveAnnouncer.announce(disconnectAnnouncement);
}

function schedulePortReconnect() {
  if (popupClosing || tabId === undefined) return;
  if (portReconnectTimer !== null) return;
  if (portReconnectAttempts >= PORT_RECONNECT_MAX_ATTEMPTS) {
    enterPortDisconnected();
    return;
  }
  const delay = Math.min(PORT_RECONNECT_BASE_MS * (2 ** portReconnectAttempts), PORT_RECONNECT_MAX_MS);
  portReconnectAttempts += 1;
  portReconnectTimer = setTimeout(() => {
    portReconnectTimer = null;
    if (popupClosing || port) return;
    connectPort();
  }, delay);
}

function postToCurrentPort(msg) {
  if (!port) return false;
  try {
    port.postMessage(msg);
    return true;
  } catch {
    return false;
  }
}

function send(msg) {
  if (postToCurrentPort(msg)) return true;
  // The port is gone (service worker restarted). A click gets a fresh reconnect budget, and the
  // message goes out on the new port right after its subscribe, instead of being dropped.
  disconnectCurrentPort();
  portReconnectAttempts = 0;
  if (connectPort() && postToCurrentPort(msg)) return true;
  if (port) {
    disconnectCurrentPort();
    schedulePortReconnect();
  }
  // No banner yet: retries are still pending. schedulePortReconnect shows it once they run out.
  return false;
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
  const parsed = parseHttpUrl(value);
  return parsed && !isLocalOrPrivateUrl(parsed) ? parsed.href : null;
}

function thumbnailImg(dataUrl, sourceUrl) {
  const safeData = safeThumbnailDataUrl(dataUrl);
  if (!safeData) return null;
  const img = el("img", { alt: "", referrerpolicy: "no-referrer" });
  img.addEventListener("error", () => {
    if (sourceUrl) {
      failedThumbnails.add(sourceUrl);
      resolvedThumbnails.delete(sourceUrl);
    }
    img.remove();
  }, { once: true });
  img.setAttribute("src", safeData);
  return img;
}

function cachedThumbnailImg(safeThumb) {
  if (!safeThumb || failedThumbnails.has(safeThumb)) return null;
  const cached = resolvedThumbnails.get(safeThumb);
  return cached ? thumbnailImg(cached, safeThumb) : null;
}

function requestThumbnail(safeThumb, helperReady) {
  if (!safeThumb || !helperReady) return null;
  if (failedThumbnails.has(safeThumb)) return null;
  const cached = cachedThumbnailImg(safeThumb);
  if (cached) return cached;
  if (!pendingThumbnails.has(safeThumb) && port) {
    // Mark it pending only once sent: a reconnect inside send() clears the pending set.
    if (send({ type: "fetch_thumbnail", url: safeThumb })) pendingThumbnails.add(safeThumb);
  }
  return null;
}

function unobserveThumbnail(element) {
  if (!element) return;
  if (!observedThumbnails.delete(element)) return;
  thumbnailObserver?.unobserve(element);
}

function clearThumbnailObservations() {
  if (thumbnailObserver) {
    for (const element of observedThumbnails.keys()) {
      thumbnailObserver.unobserve(element);
    }
  }
  observedThumbnails.clear();
}

function ensureThumbnailMounted(entry, createImg, element = entry.element) {
  const thumbBox = entry.refs?.thumbBox || element?.querySelector(".thumb");
  if (!thumbBox || thumbBox.querySelector("img")) return true;
  const img = createImg();
  if (!img) return false;
  thumbBox.insertBefore(img, thumbBox.childNodes[0] ?? null);
  return true;
}

function getThumbnailObserver() {
  if (thumbnailObserver) return thumbnailObserver;
  if (typeof IntersectionObserver !== "function") return null;
  const root = document.querySelector?.("main") ?? null;
  thumbnailObserver = new IntersectionObserver(
    (entries) => {
      for (const ioEntry of entries) {
        if (!ioEntry.isIntersecting) continue;
        const rowEntry = observedThumbnails.get(ioEntry.target);
        if (!rowEntry || !currentHelperReady) continue;
        unobserveThumbnail(ioEntry.target);
        ensureThumbnailMounted(rowEntry, () => requestThumbnail(rowEntry.thumbUrl, currentHelperReady), ioEntry.target);
      }
    },
    { root, rootMargin: THUMBNAIL_ROOT_MARGIN, threshold: 0 },
  );
  return thumbnailObserver;
}

function scheduleThumbnail(entry, helperReady) {
  if (!entry?.element) return;
  const safeThumb = entry.thumbUrl;
  if (!safeThumb || failedThumbnails.has(safeThumb)) {
    unobserveThumbnail(entry.element);
    return;
  }
  if (ensureThumbnailMounted(entry, () => cachedThumbnailImg(safeThumb))) {
    unobserveThumbnail(entry.element);
    return;
  }
  if (!helperReady || pendingThumbnails.has(safeThumb)) {
    unobserveThumbnail(entry.element);
    return;
  }
  const observer = getThumbnailObserver();
  if (!observer) {
    requestThumbnail(safeThumb, true);
    return;
  }
  if (observedThumbnails.get(entry.element) !== entry) {
    observedThumbnails.set(entry.element, entry);
    observer.observe(entry.element);
  }
}

function handleThumbnailResponse({ url, dataUrl }) {
  if (typeof url !== "string" || !url) return;
  pendingThumbnails.delete(url);
  const safeData = safeThumbnailDataUrl(dataUrl);
  if (!safeData) {
    failedThumbnails.add(url);
    resolvedThumbnails.delete(url);
    for (const entry of rendered.values()) {
      if (entry.thumbUrl === url) unobserveThumbnail(entry.element);
    }
    return;
  }
  if (failedThumbnails.has(url)) return;
  resolvedThumbnails.set(url, safeData);
  for (const entry of rendered.values()) {
    if (entry.thumbUrl !== url) continue;
    unobserveThumbnail(entry.element);
    ensureThumbnailMounted(entry, () => thumbnailImg(safeData, url));
  }
}

function card({ titleId, dismissId = null, thumbnail, duration, tag, qualityTag = null, live, title, actions, onDismiss }) {
  const safeThumb = safeThumbnailUrl(thumbnail);
  const dismissLabel = title ? `Dismiss ${title}` : "Dismiss";
  const thumbBox = el("div", { className: "thumb" },
    cachedThumbnailImg(safeThumb));
  const element = el("li", { className: "card" },
    thumbBox,
    el("div", { className: "body" },
      el("h3", { className: "title", title },
        live ? el("span", { className: "tag live" }, "LIVE") : null,
        el("span", { className: "tag" }, tag),
        qualityTag ? el("span", { className: "tag quality-tag" }, qualityTag) : null,
        el("span", { id: titleId }, title)),
      duration ? el("span", { className: "duration" }, formatDuration(duration)) : null,
      el("div", { className: "actions" }, actions)),
    onDismiss ? button("×", "dismiss", onDismiss, { id: dismissId, title: "Dismiss", "aria-label": dismissLabel }) : null);
  return { element, thumbBox, thumbUrl: safeThumb };
}

const errorText = (message, attrs = {}) => el("span", { className: "error", title: message, ...attrs }, message);

function applyErrorExpandedState(refs, expanded) {
  const { errorEl, toggleBtn } = refs;
  if (!errorEl || !toggleBtn) return;
  const nextErrorClass = expanded ? "error expanded" : "error";
  if (errorEl.className !== nextErrorClass) errorEl.className = nextErrorClass;
  const nextLabel = expanded ? "Hide details" : "Show details";
  if (toggleBtn.textContent !== nextLabel) toggleBtn.textContent = nextLabel;
  const nextAriaExpanded = String(expanded);
  if (toggleBtn.getAttribute("aria-expanded") !== nextAriaExpanded) {
    toggleBtn.setAttribute("aria-expanded", nextAriaExpanded);
  }
}

function toggleErrorDetails(key) {
  const entry = rendered.get(key);
  if (!entry?.refs?.errorEl || !entry.refs.toggleBtn) return;
  const nextExpanded = !expandedErrors.has(key);
  if (nextExpanded) expandedErrors.add(key);
  else expandedErrors.delete(key);
  applyErrorExpandedState(entry.refs, nextExpanded);
}

function measureErrorOverflow(errorEl, message) {
  if (typeof errorEl.scrollHeight === "number" && typeof errorEl.clientHeight === "number") {
    if (errorEl.clientHeight === 0) return null;
    return errorEl.scrollHeight > errorEl.clientHeight + 1;
  }
  const text = typeof message === "string" ? message : "";
  return text.length > 90 || text.includes("\n");
}

function syncErrorOverflowsBatch() {
  const updates = [];
  let pendingLayout = false;

  for (const [key, entry] of rendered) {
    const { refs } = entry;
    if (!refs?.errorEl || !refs.toggleBtn) continue;
    if (expandedErrors.has(key)) {
      updates.push({ entry, expanded: true, hidden: false });
      continue;
    }
    if (entry.overflowChecked) continue;
    const overflows = measureErrorOverflow(refs.errorEl, refs.errorMessage);
    if (overflows === null) {
      pendingLayout = true;
      continue;
    }
    updates.push({ entry, expanded: false, hidden: !overflows });
  }

  for (const { entry, expanded, hidden } of updates) {
    const { refs } = entry;
    entry.overflowChecked = true;
    if (refs.toggleBtn.hidden !== hidden) refs.toggleBtn.hidden = hidden;
    applyErrorExpandedState(refs, expanded);
  }

  return pendingLayout;
}

function buildErrorActions({
  key,
  idPrefix,
  titleId,
  message,
  onRetry,
  helperReady = true,
  helperDisabledTitle = null,
  retryDisabled = false,
  retryDisabledTitle = null,
}) {
  const expanded = expandedErrors.has(key);
  const errorId = `${idPrefix}-error`;
  const errorEl = errorText(message, {
    id: errorId,
    className: expanded ? "error expanded" : "error",
  });
  const toggleBtn = scopedButton(
    expanded ? "Hide details" : "Show details",
    "error-toggle",
    () => toggleErrorDetails(key),
    `${idPrefix}-details`,
    titleId,
    {
      "aria-expanded": String(expanded),
      "aria-controls": errorId,
    },
  );
  toggleBtn.hidden = !expanded;
  const isRetryDisabled = !helperReady || retryDisabled;
  const disabledTitle = !helperReady ? helperDisabledTitle : retryDisabledTitle;
  const retryBtn = scopedButton(
    "Retry",
    "secondary",
    isRetryDisabled ? null : onRetry,
    `${idPrefix}-retry`,
    titleId,
    isRetryDisabled ? { disabled: true, title: disabledTitle } : {},
  );
  return {
    actions: [errorEl, el("div", { className: "error-actions" }, toggleBtn, retryBtn)],
    refs: { errorEl, toggleBtn, errorMessage: message },
  };
}

function clampPercent(value) {
  return Number.isFinite(value) ? Math.min(100, Math.max(0, value)) : 0;
}

function progressLabelTarget(download) {
  const title = typeof download.title === "string" ? download.title.trim() : "";
  if (title) return title;
  return typeof download.request?.url === "string" ? download.request.url.trim() : "";
}

function progressBar({
  label,
  percent,
  indeterminate = false,
  indeterminateText = "Merging…",
  indeterminateValueText = "Merging",
}) {
  if (indeterminate) {
    const fill = el("div", { className: "fill", "aria-hidden": "true" });
    const pct = el("span", { className: "pct" }, indeterminateText);
    const bar = el("div", {
      className: "bar indeterminate",
      role: "progressbar",
      "aria-label": label,
      "aria-valuetext": indeterminateValueText,
    }, fill, pct);
    return { bar, fill, pct };
  }
  const fillPercent = clampPercent(percent);
  const pctValue = Math.floor(fillPercent);
  const fill = el("div", { className: "fill", "aria-hidden": "true", style: `transform: scaleX(${fillPercent / 100})` });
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

function buildItemActions(item, { key, title, idPrefix, titleId, helperReady = true, helperDisabledTitle = null }) {
  if (item.status === "probing") {
    return {
      actions: [
        el("span", { className: "muted" }, "Checking…"),
        el("span", { className: "split" }, scopedButton("Download", "primary", null, `${idPrefix}-download`, titleId, {
          // aria-disabled, not disabled: a disabled button would drop keyboard focus onto a
          // neighbouring card during reprobe, where a second Enter would hit that card's Download.
          "aria-disabled": "true",
          title: helperReady ? null : helperDisabledTitle,
        })),
      ],
      refs: {},
    };
  }
  if (item.status === "failed") {
    if (item.drm) return drmErrorResult();
    return buildErrorActions({
      key,
      idPrefix,
      titleId,
      message: item.error,
      onRetry: () => send({ type: "reprobe", tabId, key: item.key }),
      helperReady,
      helperDisabledTitle,
    });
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
    if (pendingDownloads.has(item.key)) return;
    pendingDownloads.add(item.key);
    recentDownloadClicks.set(item.key, Date.now());
    const restoreFocus = menuController.isOpen(item.key);
    menuController.close({ restoreFocus });
    if (!send({ type: "download", tabId, key: item.key, height })) pendingDownloads.delete(item.key);
  };
  const labelTarget = typeof title === "string" ? title.trim() : "";
  const qualitiesLabel = labelTarget ? `Other qualities for ${labelTarget}` : "Other qualities";
  let caret = null;
  let menu = null;
  if (heights.length > 1) {
    caret = button(el("span", { className: "caret-icon", "aria-hidden": "true" }, "▾"), "primary caret", null, {
      id: `${idPrefix}-caret`,
      title: helperReady ? "Other qualities" : helperDisabledTitle,
      "aria-label": qualitiesLabel,
      disabled: !helperReady,
    });
    const seenHeights = new Map();
    menu = el("div", { className: "menu", role: "menu", hidden: true },
      heights.map((h, index) => {
        const keyPart = typeof h === "number" && Number.isFinite(h) ? String(h) : `idx-${index}`;
        const count = seenHeights.get(keyPart) || 0;
        seenHeights.set(keyPart, count + 1);
        const itemId = count === 0
          ? `${idPrefix}-quality-${keyPart}`
          : `${idPrefix}-quality-${keyPart}-${count}`;
        return button(qualityLabel(h), "", helperReady ? () => download(h) : null, {
          id: itemId,
          role: "menuitem",
          tabindex: "-1",
          disabled: !helperReady,
        });
      }));
  }

  return {
    actions: [
      el("span", { className: "quality" }, qualityLabel(heights[0] ?? null)),
      el("span", { className: "split" },
        scopedButton(
          "Download",
          "primary",
          helperReady ? () => download(null) : null,
          `${idPrefix}-download`,
          titleId,
          helperReady ? {} : { disabled: true, title: helperDisabledTitle },
        ),
        caret),
      menu,
    ],
    refs: caret && menu ? { caret, menu, label: qualitiesLabel } : {},
  };
}

function itemActions(item, ctx) {
  const result = buildItemActions(item, ctx);
  if (result.refs.caret && result.refs.menu) menuController.attach(item.key, result.refs);
  else menuController.unregister(item.key);
  return result;
}

function downloadActions(d, { key, idPrefix, titleId, helperReady = true, helperDisabledTitle = null, activeItemKeys = null }) {
  const cancelError = cancelErrors.get(d.downloadId) || null;
  const cancelErrorEl = cancelError
    ? el("span", { className: "error cancel-error", title: cancelError }, cancelError)
    : null;
  const cancel = scopedButton(
    "Cancel",
    "danger",
    helperReady
      ? () => {
          const clickedAt = recentDownloadClicks.get(d.itemKey);
          if (clickedAt !== undefined && Date.now() - clickedAt < CANCEL_GUARD_MS) return;
          recentDownloadClicks.delete(d.itemKey);
          if (cancelErrors.delete(d.downloadId) && prevState) render(prevState);
          send({ type: "cancel", downloadId: d.downloadId });
        }
      : null,
    `${idPrefix}-cancel`,
    titleId,
    helperReady ? {} : { disabled: true, title: helperDisabledTitle },
  );
  const labelTarget = progressLabelTarget(d);
  switch (d.state) {
    case "downloading": {
      const label = labelTarget ? `Download progress for ${labelTarget}` : "Download progress";
      const { bar, fill, pct } = progressBar({ label, percent: d.percent });
      const speed = el("span", { className: "speed" }, formatSpeed(d.speed));
      return {
        actions: [bar, speed, cancel, cancelErrorEl],
        refs: { bar, fill, pct, speed },
      };
    }
    case "merging": {
      const label = labelTarget ? `Merging ${labelTarget}` : "Merging download";
      const { bar } = progressBar({ label, indeterminate: true });
      return {
        actions: [bar, cancel, cancelErrorEl],
        refs: {},
      };
    }
    case "cancelling": {
      const label = labelTarget ? `Cancelling ${labelTarget}` : "Cancelling download";
      const { bar } = progressBar({
        label,
        percent: d.percent,
        indeterminate: d.cancellingFrom === "merging",
        indeterminateText: "Cancelling…",
        indeterminateValueText: "Cancelling",
      });
      const cancellingBtn = scopedButton(
        "Cancelling…",
        "danger",
        null,
        `${idPrefix}-cancel`,
        titleId,
        // aria-disabled, not disabled: a disabled button would drop keyboard focus onto a
        // neighbouring card, where a second Enter would hit that card's Download or Cancel.
        { "aria-disabled": "true" },
      );
      return {
        actions: [bar, cancellingBtn],
        refs: {},
      };
    }
    case "done": {
      const revealError = revealErrors.get(d.downloadId) || null;
      const showBtn = scopedButton(
        "Show in folder",
        "primary reveal",
        helperReady
          ? () => {
              if (revealErrors.delete(d.downloadId) && prevState) render(prevState);
              send({ type: "reveal", downloadId: d.downloadId });
            }
          : null,
        `${idPrefix}-reveal`,
        titleId,
        helperReady ? { title: d.path } : { disabled: true, title: helperDisabledTitle },
      );
      return {
        actions: [
          revealError
            ? el("span", { className: "error reveal-error", title: revealError }, revealError)
            : el("span", { className: "status-saved" }, "Saved"),
          showBtn,
        ],
        refs: {},
      };
    }
    default: {
      const retryDisabled = Boolean(d.itemKey && activeItemKeys?.has(d.itemKey));
      const retryDisabledTitle = retryDisabled ? "Already downloading" : null;
      return buildErrorActions({
        key,
        idPrefix,
        titleId,
        message: d.error,
        onRetry: () => {
          if (pendingRetries.has(d.downloadId)) return;
          pendingRetries.add(d.downloadId);
          if (d.itemKey) recentDownloadClicks.set(d.itemKey, Date.now());
          if (!send({ type: "retry", downloadId: d.downloadId })) pendingRetries.delete(d.downloadId);
        },
        helperReady,
        helperDisabledTitle,
        retryDisabled,
        retryDisabledTitle,
      });
    }
  }
}

function downloadTag(d) {
  const r = d.request || {};
  return typeTag({ source: r.kind, kind: r.streamKind, extractor: r.extractor, url: r.url });
}

function patchDownloadProgress(entry, percent, speed) {
  const { refs } = entry;
  if (!refs?.bar) return;
  const fillPercent = clampPercent(percent);
  if (entry.lastPercent === fillPercent && entry.lastSpeed === speed) return;
  if (entry.lastPercent !== fillPercent) {
    const pctValue = Math.floor(fillPercent);
    refs.bar.setAttribute("aria-valuenow", String(pctValue));
    refs.fill.setAttribute("style", `transform: scaleX(${fillPercent / 100})`);
    refs.pct.textContent = `${pctValue}%`;
    entry.lastPercent = fillPercent;
  }
  if (entry.lastSpeed !== speed) {
    refs.speed.textContent = formatSpeed(speed);
    entry.lastSpeed = speed;
  }
}

function sameSnapshotValue(a, b) {
  if (a === b) return true;
  if (!a || !b || typeof a !== "object" || typeof b !== "object") return false;
  const aIsArray = Array.isArray(a);
  if (aIsArray !== Array.isArray(b)) return false;
  if (aIsArray) {
    if (a.length !== b.length) return false;
    for (let i = 0; i < a.length; i++) {
      if (!sameSnapshotValue(a[i], b[i])) return false;
    }
    return true;
  }
  const keys = Object.keys(a);
  if (keys.length !== Object.keys(b).length) return false;
  for (let i = 0; i < keys.length; i++) {
    const key = keys[i];
    if (!Object.prototype.hasOwnProperty.call(b, key) || !sameSnapshotValue(a[key], b[key])) {
      return false;
    }
  }
  return true;
}

function snapshotDownload(
  d,
  revealError,
  cancelError,
  helperReady,
  helperDisabledTitle,
  retryDisabled,
  retryDisabledTitle,
) {
  return {
    kind: "download",
    state: d.state,
    cancellingFrom: d.cancellingFrom ?? null,
    error: d.error,
    path: d.path,
    title: d.title,
    thumbnail: d.thumbnail,
    height: d.height ?? null,
    requestUrl: d.request?.url,
    revealError,
    cancelError,
    helperReady,
    helperDisabledTitle,
    retryDisabled,
    retryDisabledTitle,
  };
}

function snapshotItem(item, helperReady, helperDisabledTitle) {
  const info = item.info;
  return {
    kind: "item",
    status: item.status,
    title: item.title,
    thumbnail: item.thumbnail,
    error: item.error,
    drm: item.drm,
    helperReady,
    helperDisabledTitle,
    info: info
      ? {
          duration: info.duration,
          live: info.live,
          drm: info.drm,
          heights: Array.isArray(info.heights) ? info.heights.slice() : info.heights,
        }
      : null,
  };
}

function buildRowEntry({ key, snapshot, buildActions, cardProps, extra }) {
  const idPrefix = rowIdPrefix(key);
  const titleId = `${idPrefix}-title`;
  const { actions, refs } = buildActions({ idPrefix, titleId });
  const { element, thumbBox, thumbUrl } = card({
    ...cardProps,
    titleId,
    dismissId: `${idPrefix}-dismiss`,
    actions,
  });
  refs.thumbBox = thumbBox;
  return {
    snapshot,
    element,
    refs,
    thumbUrl,
    overflowChecked: false,
    ...extra,
  };
}

function rowView(row, { helperReady = true, helperDisabledTitle = null, activeItemKeys = null } = {}) {
  if (row.rowKind === "download") {
    const d = row.download;
    const key = `download:${d.downloadId}`;
    if (d.state !== "done") revealErrors.delete(d.downloadId);
    if (d.state !== "downloading" && d.state !== "merging") cancelErrors.delete(d.downloadId);
    if (d.state !== "error") expandedErrors.delete(key);
    const revealError = revealErrors.get(d.downloadId) || null;
    const cancelError = cancelErrors.get(d.downloadId) || null;
    const retryDisabled = d.state === "error" && Boolean(d.itemKey && activeItemKeys?.has(d.itemKey));
    const retryDisabledTitle = retryDisabled ? "Already downloading" : null;
    const snapshot = snapshotDownload(
      d,
      revealError,
      cancelError,
      helperReady,
      helperDisabledTitle,
      retryDisabled,
      retryDisabledTitle,
    );
    return {
      key,
      itemKey: d.itemKey ?? null,
      matches: (prev) => sameSnapshotValue(prev, snapshot),
      build: () => {
        const title = d.title || "";
        const finished = d.state === "done" || d.state === "error";
        return buildRowEntry({
          key,
          snapshot,
          buildActions: ({ idPrefix, titleId }) =>
            downloadActions(d, { key, idPrefix, titleId, helperReady, helperDisabledTitle, activeItemKeys }),
          cardProps: {
            thumbnail: d.thumbnail,
            duration: d.duration,
            tag: downloadTag(d),
            qualityTag: qualityLabel(d.height),
            title,
            onDismiss: finished ? () => send({ type: "dismiss", downloadId: d.downloadId }) : null,
          },
          extra: {
            lastPercent: d.state === "downloading" ? clampPercent(d.percent) : undefined,
            lastSpeed: d.state === "downloading" ? d.speed : undefined,
          },
        });
      },
      patch: (entry) => {
        if (d.state !== "downloading") return;
        patchDownloadProgress(entry, d.percent, d.speed);
      },
    };
  }
  const item = row.item;
  const key = `item:${item.key}`;
  if (item.status !== "failed" || item.drm) expandedErrors.delete(key);
  const snapshot = snapshotItem(item, helperReady, helperDisabledTitle);
  return {
    key,
    itemKey: item.key,
    matches: (prev) => sameSnapshotValue(prev, snapshot),
    build: () => {
      const title = item.title || item.url;
      return buildRowEntry({
        key,
        snapshot,
        buildActions: ({ idPrefix, titleId }) =>
          itemActions(item, { key, title, idPrefix, titleId, helperReady, helperDisabledTitle }),
        cardProps: {
          thumbnail: item.thumbnail,
          duration: item.info?.duration,
          tag: typeTag(item),
          live: item.info?.live,
          title,
        },
      });
    },
  };
}

function sectionView(section) {
  const titleId = `section-${section.id}-title`;
  return {
    id: section.id,
    matches: (snapshot) => snapshot?.kind === "section" && snapshot.id === section.id && snapshot.title === section.title,
    build: () => {
      const header = el("div", { className: "section-header" },
        el("h2", { id: titleId, className: "section-title" }, section.title),
        section.id === "recent"
          ? button("Clear finished", "section-action", () => send({ type: "clearFinished" }))
          : null);
      const cardList = el("ul", { className: "card-list", role: "list" });
      const element = el("section", { className: "card-section", "aria-labelledby": titleId },
        header,
        cardList);
      return {
        snapshot: { kind: "section", id: section.id, title: section.title },
        element,
        refs: { header, cardList },
      };
    },
  };
}

// --------------------------------------------------------------- focus helpers

function allCardElements() {
  return Array.from(list.querySelectorAll("li.card"));
}

function isElementVisible(node) {
  for (let cur = node; cur && cur !== document; cur = cur.parentNode) {
    if (cur.hidden) return false;
  }
  return Boolean(node);
}

function isFocusableButton(btn) {
  return Boolean(btn && isElementVisible(btn) && btn.getAttribute("disabled") === null);
}

function focusIfVisible(node) {
  if (!isElementVisible(node)) return false;
  node.focus();
  return true;
}

function findPrimaryControl(cardEl) {
  const candidates = [
    ...cardEl.querySelectorAll("button.primary:not(:disabled)"),
    ...cardEl.querySelectorAll("button:not(:disabled):not(.dismiss)"),
    ...cardEl.querySelectorAll("button:not(:disabled)"),
  ];
  return candidates.find(isFocusableButton) || null;
}

function findFirstFocusableBannerControl() {
  if (!isElementVisible(banner)) return null;
  return Array.from(banner.querySelectorAll("button")).find(isFocusableButton) || null;
}

function captureFocusContext() {
  const active = document.activeElement;
  if (!active) return null;
  if (banner.contains(active)) {
    return { region: "banner", active, activeId: active.id || null };
  }
  if (active === list || !list.contains(active)) return null;
  let cardIndex = 0;
  for (const sectionEl of list.children) {
    const cardList = sectionEl.querySelector("ul.card-list");
    const cards = cardList ? cardList.children : [];
    if (!sectionEl.contains(active)) {
      cardIndex += cards.length;
      continue;
    }
    if (cardList && cardList.contains(active)) {
      for (const cardEl of cards) {
        if (cardEl.contains(active)) {
          for (const [key, entry] of rendered) {
            if (entry.element === cardEl) {
              return {
                region: "list",
                active,
                activeId: active.id || null,
                isMenuItem: active.getAttribute("role") === "menuitem",
                key,
                index: cardIndex,
                itemKey: entry.itemKey ?? null,
              };
            }
          }
          return { region: "list", active, activeId: active.id || null, key: null, index: cardIndex, itemKey: null };
        }
        cardIndex++;
      }
    }
    return { region: "list", active, activeId: active.id || null, key: null, index: cardIndex, itemKey: null };
  }
  return null;
}

function focusCard(cardEl) {
  const target = cardEl && findPrimaryControl(cardEl);
  if (!target) return false;
  target.focus();
  return true;
}

function focusFirstCard() {
  if (!isElementVisible(list)) return false;
  for (const cardEl of allCardElements()) {
    if (focusCard(cardEl)) return true;
  }
  return false;
}

function focusRenderedKey(key) {
  return Boolean(key && focusCard(rendered.get(key)?.element));
}

function restoreFocusAfterRender(focusCtx, views) {
  if (!focusCtx) return;

  if (focusCtx.region === "banner") {
    if (
      banner.contains(focusCtx.active) &&
      isElementVisible(focusCtx.active) &&
      (focusCtx.active === banner || isFocusableButton(focusCtx.active))
    ) {
      if (document.activeElement !== focusCtx.active) focusCtx.active.focus();
      return;
    }
    if (focusIfVisible(banner)) return;
    if (focusFirstCard()) return;
    if (focusIfVisible(empty)) return;
    focusIfVisible(list);
    return;
  }

  if (list.contains(focusCtx.active) && document.activeElement === focusCtx.active && isElementVisible(focusCtx.active)) {
    return;
  }

  if (focusCtx.activeId && focusCtx.key) {
    const cardEl = rendered.get(focusCtx.key)?.element;
    const sameControl = cardEl
      ? Array.from(cardEl.querySelectorAll("button")).find((btn) => btn.id === focusCtx.activeId)
      : null;
    if (isFocusableButton(sameControl)) {
      sameControl.focus();
      if (focusCtx.isMenuItem && focusCtx.itemKey) {
        menuController.syncActiveItem(focusCtx.itemKey, sameControl);
      }
      return;
    }
  }

  if (focusCtx.isMenuItem && focusCtx.itemKey && menuController.isOpen(focusCtx.itemKey)) {
    if (menuController.focusActiveItem(focusCtx.itemKey)) return;
  }

  if (focusRenderedKey(focusCtx.key)) return;

  if (focusCtx.itemKey) {
    const matchingDownload = views.find((v) => v.key.startsWith("download:") && v.itemKey === focusCtx.itemKey);
    if (focusRenderedKey(matchingDownload?.key)) return;
    if (focusRenderedKey(`item:${focusCtx.itemKey}`)) return;
  }

  const cards = allCardElements();
  if (cards.length > 0) {
    const startIndex = Math.min(Math.max(focusCtx.index, 0), cards.length - 1);
    for (let offset = 0; offset < cards.length; offset++) {
      const candidates = offset === 0
        ? [startIndex]
        : [startIndex + offset, startIndex - offset];
      for (const idx of candidates) {
        if (idx < 0 || idx >= cards.length) continue;
        if (focusCard(cards[idx])) return;
      }
    }
  }

  const bannerControl = findFirstFocusableBannerControl();
  if (bannerControl) {
    bannerControl.focus();
    return;
  }
  if (focusIfVisible(banner)) return;
  if (focusIfVisible(empty)) return;
  focusIfVisible(list);
}

// --------------------------------------------------------------- render

function resetCopyButton() {
  if (copyResetTimer) {
    clearTimeout(copyResetTimer);
    copyResetTimer = null;
  }
  if (copyCommandBtn) {
    copyCommandBtn.textContent = "Copy command";
    copyCommandBtn.removeAttribute("data-copy-state");
  }
}

function showCopyFeedback({ label, announcement, politeness = "polite", isError = false }) {
  resetCopyButton();
  copyCommandBtn.textContent = label;
  if (isError) {
    copyCommandBtn.setAttribute("data-copy-state", "error");
    selectBannerFixCommand();
  }
  liveAnnouncer.announce([{ politeness, text: announcement }]);
  copyResetTimer = setTimeout(() => {
    resetCopyButton();
  }, 2000);
}

function selectBannerFixCommand() {
  const codeEl = banner.querySelector(".banner-fix")?.querySelector("code");
  if (!codeEl || typeof document.createRange !== "function" || typeof globalThis.getSelection !== "function") {
    return;
  }
  const selection = globalThis.getSelection();
  if (!selection || typeof selection.removeAllRanges !== "function" || typeof selection.addRange !== "function") {
    return;
  }
  const range = document.createRange();
  range.selectNodeContents(codeEl);
  selection.removeAllRanges();
  selection.addRange(range);
}

function renderBanner(helper) {
  const fixEl = banner.querySelector(".banner-fix");
  const actionsEl = banner.querySelector(".banner-actions");
  const codeEl = banner.querySelector("code");
  if (portStatus === "disconnected") {
    banner.hidden = false;
    banner.className = "banner";
    banner.querySelector(".banner-message").textContent = PORT_DISCONNECTED_MESSAGE;
    if (codeEl) codeEl.textContent = "";
    if (fixEl) fixEl.hidden = true;
    if (copyCommandBtn) copyCommandBtn.hidden = true;
    if (actionsEl) actionsEl.hidden = false;
    currentFix = "";
    resetCopyButton();
    return true;
  }
  const status = helper?.status;
  const isError = status === "missing" || status === "deps" || status === "reconnecting" || status === "stopped";
  const isConnecting = status === "connecting";
  const show = isError || isConnecting;
  banner.hidden = !show;
  if (!show) {
    banner.className = "banner";
    currentFix = "";
    resetCopyButton();
    return false;
  }
  if (isConnecting) {
    banner.className = "banner connecting";
    banner.querySelector(".banner-message").textContent = CONNECTING_MESSAGE;
    if (fixEl) fixEl.hidden = true;
    if (copyCommandBtn) copyCommandBtn.hidden = true;
    if (actionsEl) actionsEl.hidden = true;
    if (codeEl) codeEl.textContent = "";
    currentFix = "";
    resetCopyButton();
    return true;
  }
  banner.className = "banner";
  banner.querySelector(".banner-message").textContent = formatBannerMessage(helper);
  const nextFix = (helper.fix || "").trim();
  if (codeEl) codeEl.textContent = nextFix;
  if (fixEl) fixEl.hidden = !nextFix;
  if (copyCommandBtn) copyCommandBtn.hidden = !nextFix;
  if (actionsEl) actionsEl.hidden = false;
  if (nextFix !== currentFix) {
    currentFix = nextFix;
    resetCopyButton();
  }
  return true;
}

function syncAllErrorOverflows() {
  const pendingLayout = syncErrorOverflowsBatch();
  if (pendingLayout && typeof requestAnimationFrame === "function") {
    requestAnimationFrame(() => {
      syncErrorOverflowsBatch();
    });
  }
}

function placeChildAt(parent, element, index) {
  const currentAtIndex = parent.children[index];
  if (currentAtIndex === element) return;
  if (currentAtIndex) parent.insertBefore(element, currentAtIndex);
  else parent.append(element);
}

function render(state, { extraAnnouncements = [] } = {}) {
  const focusCtx = captureFocusContext();
  const bannerVisible = renderBanner(state.helper);
  // A lost popup port doesn't disable anything: a click reconnects and is sent on the new port.
  const helperReady = state.helper?.status === "ok";
  currentHelperReady = helperReady;
  const helperDisabledTitle = helperReady
    ? null
    : state.helper?.status === "connecting"
      ? CONNECTING_MESSAGE
      : state.helper?.status === "reconnecting"
        ? RECONNECTING_MESSAGE
        : "Helper unavailable";
  if (!helperReady) {
    menuController.close();
    pendingThumbnails.clear();
    clearThumbnailObservations();
  }
  const sections = buildSections(state.items, state.downloads);
  const activeItemKeys = new Set();
  for (const section of sections) {
    if (section.id !== "active") continue;
    for (const row of section.rows) {
      if (row.download?.itemKey) activeItemKeys.add(row.download.itemKey);
    }
  }
  const sectionPlans = sections.map((section) => ({
    section,
    view: sectionView(section),
    rowViews: section.rows.map((row) => rowView(row, { helperReady, helperDisabledTitle, activeItemKeys })),
  }));
  const allRowViews = sectionPlans.flatMap((plan) => plan.rowViews);
  const keepRows = new Set(allRowViews.map((v) => v.key));
  for (const [key, { element }] of rendered) {
    if (!keepRows.has(key)) {
      if (key.startsWith("item:")) menuController.unregister(key.slice(5));
      if (key.startsWith("download:")) {
        const downloadId = key.slice(9);
        revealErrors.delete(downloadId);
        cancelErrors.delete(downloadId);
      }
      expandedErrors.delete(key);
      unobserveThumbnail(element);
      element.remove();
      rendered.delete(key);
    }
  }
  const keepSections = new Set(sectionPlans.map((plan) => plan.section.id));
  for (const [id, { element }] of renderedSections) {
    if (!keepSections.has(id)) {
      element.remove();
      renderedSections.delete(id);
    }
  }
  for (let sectionIndex = 0; sectionIndex < sectionPlans.length; sectionIndex++) {
    const { section, view: secView, rowViews } = sectionPlans[sectionIndex];
    let sectionEntry = renderedSections.get(section.id);
    if (!sectionEntry || !secView.matches(sectionEntry.snapshot)) {
      const built = secView.build();
      sectionEntry?.element.replaceWith(built.element);
      sectionEntry = built;
      renderedSections.set(section.id, sectionEntry);
    }
    placeChildAt(list, sectionEntry.element, sectionIndex);
    const cardList = sectionEntry.refs.cardList;
    for (let rowIndex = 0; rowIndex < rowViews.length; rowIndex++) {
      const view = rowViews[rowIndex];
      let entry = rendered.get(view.key);
      if (!entry || !view.matches(entry.snapshot)) {
        if (entry) unobserveThumbnail(entry.element);
        const built = view.build();
        if (entry?.element.parentNode === cardList) entry.element.replaceWith(built.element);
        else entry?.element.remove();
        entry = built;
        rendered.set(view.key, entry);
      } else {
        view.patch?.(entry);
      }
      entry.itemKey = view.itemKey ?? null;
      placeChildAt(cardList, entry.element, rowIndex);
      scheduleThumbnail(entry, helperReady);
    }
  }
  list.hidden = sectionPlans.length === 0;
  empty.hidden = sectionPlans.length > 0 || bannerVisible;
  syncAllErrorOverflows();
  restoreFocusAfterRender(focusCtx, allRowViews);
  const announcements = [...extraAnnouncements, ...diffAnnouncements(prevState, state)];
  prevState = state;
  liveAnnouncer.announce(announcements);
}

function applyProgress(msg) {
  if (!msg?.downloadId) return;
  const entry = rendered.get(`download:${msg.downloadId}`);
  if (entry?.refs?.bar) patchDownloadProgress(entry, msg.percent, msg.speed);
  if (!prevState || !Array.isArray(prevState.downloads)) return;
  const index = prevState.downloads.findIndex((d) => d.downloadId === msg.downloadId);
  if (index === -1) return;
  const current = prevState.downloads[index];
  if (current.state !== "downloading") return;
  const nextPercent = clampPercent(msg.percent);
  if (clampPercent(current.percent) === nextPercent && current.speed === msg.speed) return;
  const downloads = prevState.downloads.slice();
  downloads[index] = { ...current, percent: nextPercent, speed: msg.speed };
  prevState = { ...prevState, downloads };
}

function handleTransientDownloadError({ downloadId, message }, errorMap, fallbackMessage) {
  if (!downloadId) return;
  const text = (typeof message === "string" && message.trim()) || fallbackMessage;
  errorMap.set(downloadId, text);
  if (prevState) {
    render(prevState);
    const download = (prevState.downloads || []).find((d) => d.downloadId === downloadId);
    const title = download?.title || download?.request?.url || "Download";
    liveAnnouncer.announce([{ politeness: "assertive", text: `${title}: ${text}` }]);
  } else {
    liveAnnouncer.announce([{ politeness: "assertive", text }]);
  }
}

function handleReconnectClick() {
  portReconnectAttempts = 0;
  if (portStatus === "disconnected") {
    // The popup lost the background, not the helper: reconnect the popup only. Sending
    // "reconnect" would restart a working helper and fail the downloads in progress.
    disconnectCurrentPort();
    if (!connectPort()) liveAnnouncer.announce([{ politeness: "assertive", text: PORT_DISCONNECTED_MESSAGE }]);
    return;
  }
  send({ type: "reconnect" });
}

document.getElementById("reconnect").addEventListener("click", handleReconnectClick);
if (copyCommandBtn) {
  copyCommandBtn.addEventListener("click", async () => {
    if (!currentFix) return;
    try {
      await navigator.clipboard.writeText(currentFix);
      showCopyFeedback({
        label: "Copied",
        announcement: "Command copied to clipboard",
        politeness: "polite",
      });
    } catch {
      showCopyFeedback({
        label: "Copy failed",
        announcement: "Could not copy command",
        politeness: "assertive",
        isError: true,
      });
    }
  });
}

function handlePortMessage(msg) {
  if (msg.type === "state") {
    const wasDisconnected = portStatus === "disconnected";
    portStatus = "connected";
    portReconnectAttempts = 0;
    pendingDownloads.clear();
    pendingRetries.clear();
    render(msg, {
      extraAnnouncements: wasDisconnected
        ? [{ politeness: "polite", text: PORT_RECONNECTED_MESSAGE }]
        : [],
    });
  } else if (msg.type === "progress") {
    applyProgress(msg);
  } else if (msg.type === "reveal_error") {
    handleTransientDownloadError(msg, revealErrors, "Could not open folder");
  } else if (msg.type === "cancel_error") {
    handleTransientDownloadError(msg, cancelErrors, "Could not cancel download");
  } else if (msg.type === "thumbnail") {
    handleThumbnailResponse(msg);
  }
}

function connectPort() {
  if (popupClosing || tabId === undefined) return false;
  clearPortReconnectTimer();
  if (port) return true;
  pendingThumbnails.clear();
  let currentPort;
  try {
    currentPort = chrome.runtime.connect({ name: "popup" });
  } catch {
    port = null;
    schedulePortReconnect();
    return false;
  }
  port = currentPort;
  currentPort.onMessage.addListener((msg) => {
    if (currentPort !== port) return;
    handlePortMessage(msg);
  });
  currentPort.onDisconnect?.addListener(() => {
    if (currentPort !== port) return;
    port = null;
    if (portStatus === "connected") portStatus = "reconnecting";
    pendingThumbnails.clear();
    schedulePortReconnect();
  });
  if (!postToCurrentPort({ type: "subscribe", tabId })) {
    disconnectCurrentPort();
    schedulePortReconnect();
    return false;
  }
  return true;
}

function handlePopupClose() {
  popupClosing = true;
  clearPortReconnectTimer();
}

if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
  window.addEventListener("pagehide", handlePopupClose);
}

async function resolveInitialTabId() {
  // ?tab=<id> lets the popup be opened as a normal page for debugging.
  const rawTab = new URLSearchParams(location.search).get("tab");
  if (rawTab !== null) {
    if (!rawTab.trim()) return -1;
    const override = Number(rawTab);
    if (!Number.isInteger(override) || override < 0) return -1;
    try {
      const tab = await chrome.tabs.get(override);
      const inIncognitoContext = chrome.extension?.inIncognitoContext;
      if (
        !tab ||
        tab.id !== override ||
        (typeof inIncognitoContext === "boolean" &&
          typeof tab.incognito === "boolean" &&
          tab.incognito !== inIncognitoContext)
      ) {
        return -1;
      }
      return tab.id;
    } catch {
      return -1;
    }
  }
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  return tab?.id ?? -1;
}

async function init() {
  tabId = await resolveInitialTabId();
  connectPort();
}

init();
