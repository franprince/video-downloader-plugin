// Service worker: finds videos (path A: yt-dlp extractor match, path B: stream sniffing),
// keeps the badge up to date, and relays between the popup and the native helper.

import { createActiveTabTracker } from "./lib/active-tabs.js";
import { createCookieStoreCache } from "./lib/cookie-store.js";
import { createDownloadController } from "./lib/download-controller.js";
import { DownloadStore, selectDownloadStorage } from "./lib/downloads.js";
import { HOST_NAME, HelperClient } from "./lib/helper.js";
import { MAX_MATCH_CACHE, MatchScheduler, createSiteMatcher } from "./lib/matches.js";
import { classifyRequest } from "./lib/media.js";
import { createNavigationController } from "./lib/navigation.js";
import { createTabThumbnailCache, pickThumbnail, readPageMeta } from "./lib/pagemeta.js";
import {
  broadcastProgress,
  broadcastState,
  buildPopupState,
  createBadgeUpdater,
  createPopupMessageHandler,
} from "./lib/popup-state.js";
import { createProbeController } from "./lib/probe.js";
import { cookieUrlsForRequest, isLocalOrPrivateUrl, parseHttpUrl, pickReplayHeaders, wireCookies } from "./lib/request.js";
import { TabStore } from "./lib/tabs.js";

const HELPER_STOPPED = "The helper stopped, so this download stopped.";
const HELPER_STOPPED_CHECK = "The helper stopped before this video could be checked.";
const BADGE_COLOR = "#c93722";
const MAX_TRACKED_REQUESTS = 2000;
const STREAM_REQUEST_FILTER = {
  urls: ["http://*/*", "https://*/*"],
  types: ["media", "xmlhttprequest", "other", "object"],
};
const TRACKED_REQUEST_HEADERS = new Set(["referer", "origin", "user-agent", "range"]);

const inIncognitoContext = Boolean(chrome.extension?.inIncognitoContext);
const tabs = new TabStore();
const downloads = new DownloadStore({
  storage: selectDownloadStorage({ inIncognitoContext, storage: chrome.storage }),
});
const helper = new HelperClient({
  connect: () => chrome.runtime.connectNative(HOST_NAME),
  lastError: () => chrome.runtime.lastError?.message,
});
globalThis.bvd = { tabs, downloads, helper }; // for debugging from the service worker console

// ---------------------------------------------------------------- helper

function startHelper() {
  helper.start().catch((e) => console.warn("helper did not start:", e.message));
}

helper.onEvent((event) => downloads.apply(event));
helper.onStatus((status) => {
  if (status.status === "ok") {
    reprobeAll();
    checkOpenTabs();
  } else {
    siteMatcher.onHelperDisconnected(status.message || HELPER_STOPPED_CHECK);
    probeController.onHelperDisconnected(HELPER_STOPPED_CHECK);
    downloadController.clear();
    downloads.failActive(HELPER_STOPPED);
  }
  broadcast();
});

// ---------------------------------------------------------------- path B: stream sniffing

const requestHeaders = new Map(); // requestId -> request headers, until the response arrives

chrome.webRequest.onBeforeSendHeaders.addListener(
  (d) => {
    if (d.tabId < 0 || d.method !== "GET") return;
    const kept = (d.requestHeaders || []).filter((h) => TRACKED_REQUEST_HEADERS.has(h.name.toLowerCase()));
    if (!kept.length) {
      requestHeaders.delete(d.requestId);
      return;
    }
    requestHeaders.set(d.requestId, kept);
    if (requestHeaders.size > MAX_TRACKED_REQUESTS) requestHeaders.delete(requestHeaders.keys().next().value);
  },
  STREAM_REQUEST_FILTER,
  ["requestHeaders", "extraHeaders"],
);

const forgetRequest = (d) => requestHeaders.delete(d.requestId);
chrome.webRequest.onCompleted.addListener(forgetRequest, STREAM_REQUEST_FILTER);
chrome.webRequest.onErrorOccurred.addListener(forgetRequest, STREAM_REQUEST_FILTER);

chrome.webRequest.onHeadersReceived.addListener(
  (d) => {
    if (d.tabId < 0 || d.method !== "GET" || (d.statusCode !== 200 && d.statusCode !== 206)) return;
    const parsedUrl = parseHttpUrl(d.url);
    if (!parsedUrl || isLocalOrPrivateUrl(parsedUrl)) return;
    const sent = requestHeaders.get(d.requestId);
    const media = classifyRequest({
      url: d.url, parsedUrl, method: d.method, statusCode: d.statusCode, requestHeaders: sent, responseHeaders: d.responseHeaders,
      type: d.type,
    });
    if (!media || !tabs.canAddStream(d.tabId, media.url, media.kind, media.mediaElement)) return;
    probeController.onStreamFound(d.tabId, media, pickReplayHeaders(sent), { urlValidated: true });
  },
  STREAM_REQUEST_FILTER,
  ["responseHeaders", "extraHeaders"],
);

const thumbnailCache = createTabThumbnailCache({
  fetchThumbnail: async (tabId) => {
    const [frame] = await chrome.scripting.executeScript({ target: { tabId, frameIds: [0] }, func: readPageMeta });
    return pickThumbnail(frame?.result);
  },
});

async function addThumbnail(tabId, key) {
  try {
    const thumbnail = await thumbnailCache.get(tabId);
    tabs.setItemMeta(tabId, key, { thumbnail });
  } catch {
    // Some pages can't be scripted; the popup shows a placeholder instead.
  }
}

// ---------------------------------------------------------------- path A: sites yt-dlp knows

const activeTabs = createActiveTabTracker({
  queryTabs: (query) => chrome.tabs.query(query),
});
const matchCache = new Map(); // url -> extractor name or null
const matchScheduler = new MatchScheduler({
  cache: matchCache,
  maxCacheSize: MAX_MATCH_CACHE,
  runMatch: async (url) => (await helper.request("match", { url })).extractor,
});
const siteMatcher = createSiteMatcher({
  scheduler: matchScheduler,
  tabs,
  getTab: (tabId) => chrome.tabs.get(tabId),
  queryTabs: (query) => chrome.tabs.query(query),
  probe,
  activeTabs,
});
globalThis.bvd.matchScheduler = matchScheduler;

function checkSite(tabId, frameId, url) {
  return siteMatcher.checkSite(tabId, frameId, url);
}

function checkOpenTabs() {
  return siteMatcher.checkOpenTabs();
}

chrome.tabs.onActivated.addListener((activeInfo) => {
  activeTabs.onTabActivated(activeInfo);
});

chrome.webNavigation.onCommitted.addListener((d) => {
  navigationController.onCommitted(d);
});

// Same-document navigations (SPA history updates and hash-route transitions).
chrome.webNavigation.onHistoryStateUpdated.addListener((d) => {
  navigationController.onHistoryStateUpdated(d);
});

chrome.webNavigation.onReferenceFragmentUpdated.addListener((d) => {
  navigationController.onReferenceFragmentUpdated(d);
});

chrome.tabs.onRemoved.addListener((tabId) => {
  badge.clear(tabId);
  cookieStoreCache.clear(tabId);
  activeTabs.onTabRemoved(tabId);
  navigationController.onTabRemoved(tabId);
});

// ---------------------------------------------------------------- probing

const cookieStoreCache = createCookieStoreCache({
  getAllCookieStores: () => chrome.cookies.getAllCookieStores(),
});

async function cookieStoreId(tabId) {
  return cookieStoreCache.get(tabId);
}

async function collectCookies({ targetUrl, pageUrl, tabId }) {
  const urls = cookieUrlsForRequest({ targetUrl, pageUrl });
  if (!urls.length) return [];
  const storeId = await cookieStoreId(tabId);
  const lists = await Promise.all(
    urls.map((url) => chrome.cookies.getAll(storeId != null ? { url, storeId } : { url }).catch(() => [])),
  );
  return wireCookies(lists.flat(), { targetUrl, pageUrl });
}

const probeController = createProbeController({
  tabs,
  getTab: (tabId) => chrome.tabs.get(tabId),
  activeTabs,
  addThumbnail,
  collectCookies,
  helper,
  checkSite,
});

const navigationController = createNavigationController({
  tabs,
  thumbnailCache,
  matchScheduler,
  probeController,
  checkSite,
});
globalThis.bvd.navigationController = navigationController;

function probe(tabId, item, options) {
  return probeController.probe(tabId, item, options);
}

function reprobeAll() {
  return probeController.reprobeAll();
}

// ---------------------------------------------------------------- badge

chrome.action.setBadgeBackgroundColor({ color: BADGE_COLOR });
const badge = createBadgeUpdater({
  setBadgeText: (details) => chrome.action.setBadgeText(details),
});

tabs.onChange((tabId) => {
  const items = tabs.items(tabId);
  badge.update(tabId, items.length);
  broadcast(tabId, items);
});

// ---------------------------------------------------------------- downloads

const downloadController = createDownloadController({
  tabs,
  downloads,
  helper,
  collectCookies,
  // Private-window downloads are kept out of storage (see DownloadStore).
  isIncognitoTab: async (tabId) => {
    if (tabId == null) return false;
    try {
      return Boolean((await chrome.tabs.get(tabId))?.incognito);
    } catch {
      return false;
    }
  },
});

downloads.onChange((change) => {
  if (change?.type === "progress") broadcastProgress(popups, change);
  else broadcast();
});

// ---------------------------------------------------------------- popup

const popups = new Map(); // port -> subscribed tabId
const fetchedThumbnails = new Map(); // normalized http(s) url -> Promise<dataUrl | null>

function stateFor(tabId, items = tabs.items(tabId)) {
  return buildPopupState({ helper: helper.status, items, downloads: downloads.list() });
}

function broadcast(targetTabId = null, items = undefined) {
  const getState = targetTabId !== null && items !== undefined
    ? (tabId) => stateFor(tabId, items)
    : stateFor;
  broadcastState(popups, getState, targetTabId);
}

const handlePopup = createPopupMessageHandler({
  popups,
  tabs,
  downloads,
  downloadController,
  helper,
  fetchedThumbnails,
  stateFor,
  probe,
  startHelper,
  getTab: (tabId) => chrome.tabs.get(tabId),
  inIncognitoContext,
});

chrome.runtime.onConnect.addListener((port) => {
  if (port.name !== "popup") return;
  popups.set(port, null);
  port.onDisconnect.addListener(() => popups.delete(port));
  port.onMessage.addListener((msg) => {
    Promise.resolve(handlePopup(port, msg)).catch((e) => console.error("popup message failed", e));
  });
});

// ---------------------------------------------------------------- start

async function start() {
  try {
    await downloads.load();
  } catch (e) {
    console.error("loading downloads failed", e);
  }
  activeTabs.syncActiveTabs().catch(() => {});
  startHelper();
}

start();
