// Centralized popup state-diffing and live-region announcement helpers
// for WCAG 2.2 SC 4.1.3 (Status Messages) via ARIA19 and ARIA22.

import { qualityLabel } from "./format.js";

export const DRM_MESSAGE = "DRM-protected — can't be downloaded";
export const LIVE_MESSAGE = "Live now — download once the archive is up";
export const EMPTY_MESSAGE = "Waiting for media…";
export const CONNECTING_MESSAGE = "Connecting to helper…";
export const RECONNECTING_MESSAGE = "Reconnecting to helper…";
export const HELPER_CONNECTED_MESSAGE = "Helper connected.";
export const PORT_DISCONNECTED_MESSAGE = "Lost connection to the extension background.";
export const PORT_RECONNECTED_MESSAGE = "Reconnected to the extension background.";

const HELPER_ERROR_STATUSES = new Set(["missing", "deps", "reconnecting", "stopped"]);
const HELPER_CRASH_STATUSES = new Set(["reconnecting", "stopped", "missing"]);

function isHelperBlocking(helper) {
  return Boolean(helper && (HELPER_ERROR_STATUSES.has(helper.status) || helper.status === "connecting"));
}

export function formatBannerMessage(helper) {
  if (!helper) return "";
  if (helper.status === "missing") {
    return `${helper.message} Run this in the brave-video-downloader folder:`;
  }
  if (helper.status === "reconnecting") {
    const base = (helper.message || "").trim() || "The helper stopped unexpectedly.";
    return `${base} Reconnecting…`;
  }
  if (helper.status === "stopped") {
    return (helper.message || "").trim() || "The helper stopped unexpectedly.";
  }
  return `${helper.message}. Install with:`;
}

function formatHelperAnnouncement(helper) {
  const message = (helper.message || "").trim();
  const fix = (helper.fix || "").trim();
  if (helper.status === "missing") {
    if (message && fix) return `${message} Run ${fix} in the brave-video-downloader folder.`;
    return message || "The helper isn't installed or didn't start.";
  }
  if (helper.status === "reconnecting") {
    const base = message || "The helper stopped unexpectedly.";
    return `${base} Reconnecting…`;
  }
  if (helper.status === "stopped") {
    return message || "The helper stopped unexpectedly.";
  }
  if (message && fix) return `${message}. Install with: ${fix}`;
  return message || "Missing required dependencies.";
}

function itemTitle(item) {
  return item.title || item.url || "Video";
}

function downloadTitle(download) {
  return download.title || download.request?.url || "Download";
}

function formatProbeTransition(item) {
  const title = itemTitle(item);
  if (item.drm || item.info?.drm) {
    return { politeness: "polite", text: `${title}: ${DRM_MESSAGE}` };
  }
  if (item.status === "failed") {
    return { politeness: "assertive", text: `${title}: ${item.error || "Couldn't check this video"}` };
  }
  if (item.info?.live) {
    return { politeness: "polite", text: `${title}: ${LIVE_MESSAGE}` };
  }
  const topHeight = item.info?.heights?.[0] ?? null;
  const suffix = topHeight ? ` (${qualityLabel(topHeight)})` : "";
  return { politeness: "polite", text: `${title}: Ready to download${suffix}` };
}

function formatDownloadTransition(download) {
  const title = downloadTitle(download);
  switch (download.state) {
    case "cancelling":
      return { politeness: "polite", text: `${title}: Cancelling…` };
    case "merging":
      return { politeness: "polite", text: `${title}: Merging…` };
    case "done":
      return { politeness: "polite", text: `${title}: Download complete` };
    case "error": {
      const error = (download.error || "").trim();
      const text = error ? `${title}: Download failed — ${error}` : `${title}: Download failed`;
      return { politeness: "assertive", text };
    }
    default:
      return null;
  }
}

function sameHelperError(prevHelper, nextHelper) {
  if (!prevHelper || !nextHelper) return false;
  // One alert per crash: later retries may report a different reason, but they're the same outage.
  if (prevHelper.status === "reconnecting" && nextHelper.status === "reconnecting") return true;
  return (
    prevHelper.status === nextHelper.status &&
    prevHelper.message === nextHelper.message &&
    prevHelper.fix === nextHelper.fix
  );
}

/**
 * Pure state-diffing function comparing previous and next popup state snapshots.
 * Returns an ordered array of `{ politeness: "polite" | "assertive", text: string }` events.
 */
export function diffAnnouncements(prevState, nextState) {
  if (!nextState) return [];
  const events = [];

  // 1. Helper status: announce connecting politely, missing / deps assertively on initial open and transitions,
  // and recovery politely when transitioning from a blocking state back to ok.
  const prevHelper = prevState?.helper ?? null;
  const nextHelper = nextState.helper ?? null;
  if (nextHelper?.status === "connecting") {
    if (!prevState || prevHelper?.status !== "connecting") {
      events.push({ politeness: "polite", text: CONNECTING_MESSAGE });
    }
  } else if (nextHelper && HELPER_ERROR_STATUSES.has(nextHelper.status)) {
    if (!prevState || !sameHelperError(prevHelper, nextHelper)) {
      events.push({ politeness: "assertive", text: formatHelperAnnouncement(nextHelper) });
    }
  } else if (prevState && isHelperBlocking(prevHelper) && nextHelper?.status === "ok") {
    events.push({ politeness: "polite", text: HELPER_CONNECTED_MESSAGE });
  }

  // Subsequent transitions only apply when comparing against a prior state snapshot.
  if (!prevState) return events;

  const prevItems = new Map((prevState.items || []).map((item) => [item.key, item]));
  const nextItems = nextState.items || [];
  const suppressCardCrashAlerts = Boolean(nextHelper && HELPER_CRASH_STATUSES.has(nextHelper.status));

  // 2. Media probe transitions: probing -> ready / DRM / live / failed.
  for (const item of nextItems) {
    const prevItem = prevItems.get(item.key);
    if (prevItem?.status === "probing" && item.status !== "probing") {
      const event = formatProbeTransition(item);
      if (!(suppressCardCrashAlerts && event.politeness === "assertive")) {
        events.push(event);
      }
    }
  }

  // 3. Download transitions: cancelling, merging, done, error, and cancelled removals (downloading progress ticks stay silent).
  const prevDownloads = new Map((prevState.downloads || []).map((d) => [d.downloadId, d]));
  const nextDownloads = nextState.downloads || [];
  const nextDownloadIds = new Set(nextDownloads.map((d) => d.downloadId));
  for (const download of nextDownloads) {
    const prevDownload = prevDownloads.get(download.downloadId);
    const stateChanged = prevDownload?.state !== download.state;
    const errorChanged = download.state === "error" && prevDownload?.error !== download.error;
    if (stateChanged || errorChanged) {
      const event = formatDownloadTransition(download);
      if (event && !(suppressCardCrashAlerts && event.politeness === "assertive")) {
        events.push(event);
      }
    }
  }
  for (const prevDownload of prevState.downloads || []) {
    if (prevDownload.state === "cancelling" && !nextDownloadIds.has(prevDownload.downloadId)) {
      events.push({ politeness: "polite", text: `${downloadTitle(prevDownload)}: Download cancelled` });
    }
  }

  // 4. Empty-state transition: announce whenever #empty transitions from hidden to visible.
  const prevHasRows = (prevState.items?.length || 0) > 0 || (prevState.downloads?.length || 0) > 0;
  const nextHasRows = nextItems.length > 0 || nextDownloads.length > 0;
  const prevEmptyVisible = !isHelperBlocking(prevHelper) && !prevHasRows;
  const nextEmptyVisible = !isHelperBlocking(nextHelper) && !nextHasRows;
  if (!prevEmptyVisible && nextEmptyVisible) {
    events.push({ politeness: "polite", text: EMPTY_MESSAGE });
  }

  return events;
}

function joinMessages(messages) {
  return messages
    .map((m) => m.trim())
    .filter(Boolean)
    .join(" ");
}

function defaultSchedule(fn) {
  if (typeof requestAnimationFrame === "function") {
    requestAnimationFrame(fn);
  } else {
    queueMicrotask(fn);
  }
}

/**
 * Routes `{ politeness, text }` events to persistent polite and assertive live regions.
 * Clears and re-assigns text across an animation frame (or microtask) when identical
 * consecutive messages occur so screen readers re-announce repeated errors.
 */
export function createLiveAnnouncer({ politeEl, assertiveEl, schedule = defaultSchedule }) {
  const channels = {
    polite: { el: politeEl, token: 0 },
    assertive: { el: assertiveEl, token: 0 },
  };

  function write(politeness, text) {
    const channel = channels[politeness];
    if (!channel?.el || !text) return;
    const token = ++channel.token;
    if (channel.el.textContent === text) {
      channel.el.textContent = "";
      schedule(() => {
        if (channel.token === token) {
          channel.el.textContent = text;
        }
      });
    } else {
      channel.el.textContent = text;
    }
  }

  return {
    announce(events) {
      if (!events || events.length === 0) return;
      const politeTexts = [];
      const assertiveTexts = [];
      for (const event of events) {
        if (!event?.text) continue;
        if (event.politeness === "assertive") assertiveTexts.push(event.text);
        else politeTexts.push(event.text);
      }
      if (politeTexts.length) write("polite", joinMessages(politeTexts));
      if (assertiveTexts.length) write("assertive", joinMessages(assertiveTexts));
    },
  };
}
