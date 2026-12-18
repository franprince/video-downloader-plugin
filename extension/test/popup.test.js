import { readFileSync } from "node:fs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { PORT_DISCONNECTED_MESSAGE, PORT_RECONNECTED_MESSAGE } from "../lib/announcements.js";
import { mountPopup } from "./helpers/popup-dom.js";

function makeDownload(id, extra = {}) {
  return {
    downloadId: id,
    itemKey: `item-${id}`,
    title: `Video ${id}`,
    thumbnail: `https://cdn.example.com/${id}.jpg`,
    duration: 120,
    state: "downloading",
    percent: 10,
    speed: 2_500_000,
    path: null,
    error: null,
    request: {
      kind: "site",
      streamKind: null,
      extractor: "Youtube",
      url: `https://www.youtube.com/watch?v=${id}`,
    },
    ...extra,
  };
}

function makeItem(key, extra = {}) {
  return {
    key,
    source: "site",
    kind: null,
    url: `https://www.youtube.com/watch?v=${key}`,
    extractor: "Youtube",
    title: `Tab Video ${key}`,
    thumbnail: `https://cdn.example.com/item-${key}.jpg`,
    status: "ready",
    error: null,
    drm: false,
    info: {
      duration: 95,
      live: false,
      drm: false,
      heights: [1080, 720, 480],
    },
    ...extra,
  };
}

function getSections(list) {
  return list.children.filter((el) => el.tagName === "SECTION" && el.hasClass("card-section"));
}

function getCards(list) {
  return Array.from(list.querySelectorAll("li.card"));
}

async function withClipboardAndTimerMocks(options, fn) {
  const { writeText } = options;
  const overrideGetSelection = Object.hasOwn(options, "getSelection");
  const originalNavigator = Object.getOwnPropertyDescriptor(globalThis, "navigator");
  const originalSetTimeout = globalThis.setTimeout;
  const originalClearTimeout = globalThis.clearTimeout;
  const originalGetSelection = overrideGetSelection
    ? Object.getOwnPropertyDescriptor(globalThis, "getSelection")
    : undefined;
  const timers = [];

  try {
    Object.defineProperty(globalThis, "navigator", {
      configurable: true,
      value: {
        clipboard: {
          writeText,
        },
      },
    });
    globalThis.setTimeout = (cb, ms) => {
      const handle = { fn: cb, ms, cleared: false };
      timers.push(handle);
      return handle;
    };
    globalThis.clearTimeout = (handle) => {
      if (handle) handle.cleared = true;
    };
    if (overrideGetSelection) {
      if (options.getSelection === undefined) {
        delete globalThis.getSelection;
      } else {
        globalThis.getSelection = options.getSelection;
      }
    }

    return await fn({ timers });
  } finally {
    if (originalNavigator) {
      Object.defineProperty(globalThis, "navigator", originalNavigator);
    } else {
      delete globalThis.navigator;
    }
    globalThis.setTimeout = originalSetTimeout;
    globalThis.clearTimeout = originalClearTimeout;
    if (overrideGetSelection) {
      if (originalGetSelection) {
        Object.defineProperty(globalThis, "getSelection", originalGetSelection);
      } else {
        delete globalThis.getSelection;
      }
    }
  }
}

test("progress ticks patch in place and keep card, img, and cancel button references", async () => {
  const { list, counts, resetCounts, emitState } = await mountPopup();

  emitState({ downloads: [makeDownload("d1", { percent: 12.4, speed: 1_500_000 })] });
  assert.equal(getSections(list).length, 1);
  assert.equal(getSections(list)[0].querySelector(".section-title").textContent, "Active downloads");

  const cardBefore = getCards(list)[0];
  const imgBefore = cardBefore.querySelector("img");
  const cancelBefore = cardBefore.querySelector("button.danger");
  const bar = cardBefore.querySelector(".bar");
  const fill = cardBefore.querySelector(".fill");
  const pct = cardBefore.querySelector(".pct");
  const speed = cardBefore.querySelector(".speed");

  assert.equal(bar.getAttribute("aria-valuenow"), "12");
  assert.equal(fill.getAttribute("style"), "transform: scaleX(0.124)");
  assert.equal(pct.textContent, "12%");
  assert.equal(speed.textContent, "1.5 MB/s");

  resetCounts();

  emitState({ downloads: [makeDownload("d1", { percent: 47.9, speed: 3_200_000 })] });

  assert.equal(getCards(list)[0], cardBefore);
  assert.equal(cardBefore.querySelector("img"), imgBefore);
  assert.equal(cardBefore.querySelector("button.danger"), cancelBefore);
  assert.equal(bar.getAttribute("aria-valuenow"), "47");
  assert.equal(fill.getAttribute("style"), "transform: scaleX(0.479)");
  assert.equal(pct.textContent, "47%");
  assert.equal(speed.textContent, "3.2 MB/s");

  assert.equal(counts.createElement, 0);
  assert.equal(counts.replaceWith, 0);
  assert.equal(counts.listAppend, 0);
  assert.equal(counts.listInsertBefore, 0);
});

test("steady-state progress ticks across 3 downloads and 10 items trigger zero DOM rebuilds or appends", async () => {
  const { list, counts, resetCounts, emitState } = await mountPopup();

  const downloads = [
    makeDownload("d1", { percent: 1, speed: 1_000_000 }),
    makeDownload("d2", { percent: 2, speed: 2_000_000 }),
    makeDownload("d3", { percent: 3, speed: 3_000_000 }),
  ];
  const items = Array.from({ length: 10 }, (_, i) => makeItem(`v${i}`));

  emitState({ downloads, items });
  assert.equal(getSections(list).length, 2);
  assert.equal(getCards(list).length, 13);

  resetCounts();

  for (let tick = 1; tick <= 20; tick++) {
    const idx = (tick - 1) % 3;
    downloads[idx] = {
      ...downloads[idx],
      percent: downloads[idx].percent + 4.5,
      speed: 1_000_000 + tick * 50_000,
    };
    emitState({ downloads: [...downloads], items });
  }

  assert.equal(counts.createElement, 0);
  assert.equal(counts.replaceWith, 0);
  assert.equal(counts.listAppend, 0);
  assert.equal(counts.listInsertBefore, 0);
});

test("multi-download ticks skip redundant DOM writes on unchanged downloads and handle null or 0 speed", async () => {
  const { list, emitState } = await mountPopup();

  const d1 = makeDownload("d1", { percent: 20, speed: 2_000_000 });
  const d2 = makeDownload("d2", { percent: 50, speed: 4_000_000 });
  emitState({ downloads: [d1, d2] });

  const [card1, card2] = getCards(list);
  const bar2 = card2.querySelector(".bar");
  const fill2 = card2.querySelector(".fill");
  const pct2 = card2.querySelector(".pct");
  const speed2 = card2.querySelector(".speed");
  const speed1 = card1.querySelector(".speed");

  const bar2WritesBefore = bar2.writeCounts.setAttribute;
  const fill2WritesBefore = fill2.writeCounts.setAttribute;
  const pct2WritesBefore = pct2.writeCounts.textContent;
  const speed2WritesBefore = speed2.writeCounts.textContent;

  // Tick only d1; d2 is unchanged.
  emitState({
    downloads: [
      { ...d1, percent: 25, speed: null },
      d2,
    ],
  });

  assert.equal(speed1.textContent, "");
  assert.equal(bar2.writeCounts.setAttribute, bar2WritesBefore);
  assert.equal(fill2.writeCounts.setAttribute, fill2WritesBefore);
  assert.equal(pct2.writeCounts.textContent, pct2WritesBefore);
  assert.equal(speed2.writeCounts.textContent, speed2WritesBefore);

  // Speed 0 also renders empty string.
  emitState({
    downloads: [
      { ...d1, percent: 30, speed: 0 },
      d2,
    ],
  });
  assert.equal(speed1.textContent, "");
});

test("state transitions from downloading to merging, done, error, and cancelled rebuild appropriately", async () => {
  const { list, sent, emitState } = await mountPopup();
  const tabItem = makeItem("item-d1");

  // 1. downloading (hides matching tab item)
  emitState({ downloads: [makeDownload("d1")], items: [tabItem] });
  assert.equal(getSections(list).length, 1);
  assert.equal(getCards(list).length, 1);
  const downloadingCard = getCards(list)[0];

  // 2. downloading -> merging
  emitState({ downloads: [makeDownload("d1", { state: "merging" })], items: [tabItem] });
  assert.equal(getSections(list).length, 1);
  assert.equal(getCards(list).length, 1);
  const mergingCard = getCards(list)[0];
  assert.notEqual(mergingCard, downloadingCard);
  assert.equal(mergingCard.querySelector(".pct").textContent, "Merging…");
  assert.ok(mergingCard.querySelector("button.danger"));

  // 3. merging -> done (adds Show in folder and Dismiss in Recent downloads)
  emitState({
    downloads: [makeDownload("d1", { state: "done", path: "/tmp/video.mp4" })],
    items: [tabItem],
  });
  assert.equal(getSections(list).length, 1);
  assert.equal(getSections(list)[0].querySelector(".section-title").textContent, "Recent downloads");
  const doneCard = getCards(list)[0];
  assert.notEqual(doneCard, mergingCard);
  const showBtn = doneCard.querySelector("button.primary");
  const dismissBtn = doneCard.querySelector("button.dismiss");
  assert.equal(showBtn.textContent, "Show in folder");
  assert.ok(dismissBtn);
  showBtn.click();
  dismissBtn.click();
  assert.deepEqual(sent.slice(-2), [
    { type: "reveal", downloadId: "d1" },
    { type: "dismiss", downloadId: "d1" },
  ]);

  // 4. error state restores the tab item above Recent downloads and shows Retry + Dismiss
  emitState({
    downloads: [makeDownload("d1", { state: "error", error: "Network failed" })],
    items: [tabItem],
  });
  assert.equal(getSections(list).length, 2);
  assert.equal(getSections(list)[0].querySelector(".section-title").textContent, "On this tab");
  assert.equal(getSections(list)[1].querySelector(".section-title").textContent, "Recent downloads");
  const [tabCard, errorCard] = getCards(list);
  assert.equal(tabCard.querySelector("button.primary").textContent, "Download");
  assert.equal(errorCard.querySelector(".error").textContent, "Network failed");
  assert.equal(errorCard.querySelector("button.secondary").textContent, "Retry");
  assert.ok(errorCard.querySelector("button.dismiss"));

  // 5. cancelled (removed from downloads) leaves only the tab item
  emitState({ downloads: [], items: [tabItem] });
  assert.equal(getSections(list).length, 1);
  assert.equal(getCards(list).length, 1);
  assert.equal(getCards(list)[0].querySelector("button.primary").textContent, "Download");
});

test("new download insertion at index 0 and row reordering only move mismatched elements", async () => {
  const { list, counts, resetCounts, emitState } = await mountPopup();

  const d1 = makeDownload("d1", { percent: 10 });
  const itemA = makeItem("a");
  const itemB = makeItem("b");

  emitState({ downloads: [d1], items: [itemA, itemB] });
  assert.equal(getSections(list).length, 2);
  assert.equal(getCards(list).length, 3);
  const [cardD1, cardA, cardB] = getCards(list);

  // Insert a new download d2 at index 0 of Active downloads; d1, itemA, itemB remain in order after it.
  resetCounts();
  const d2 = makeDownload("d2", { percent: 0 });
  emitState({ downloads: [d2, d1], items: [itemA, itemB] });

  assert.equal(getCards(list).length, 4);
  assert.equal(getCards(list)[1], cardD1);
  assert.equal(getCards(list)[2], cardA);
  assert.equal(getCards(list)[3], cardB);
  assert.equal(counts.listInsertBefore, 1);
  assert.equal(counts.listAppend, 0);

  // Reorder downloads [d1, d2]; only d1 needs to move before d2.
  resetCounts();
  emitState({ downloads: [d1, d2], items: [itemA, itemB] });

  assert.equal(getCards(list)[0], cardD1);
  assert.equal(getCards(list)[2], cardA);
  assert.equal(getCards(list)[3], cardB);
  assert.equal(counts.listInsertBefore, 1);
  assert.equal(counts.listAppend, 0);
});

test("tab item quality menu toggles open and closed and survives download progress ticks", async () => {
  const { list, sent, counts, resetCounts, emitState } = await mountPopup();

  const d1 = makeDownload("d1", { percent: 5, speed: 1_000_000 });
  const item = makeItem("multi");
  emitState({ downloads: [d1], items: [item] });

  const itemCard = getCards(list)[1];
  const caret = itemCard.querySelector("button.caret");
  const caretIcon = caret.querySelector("span.caret-icon");
  const menu = itemCard.querySelector(".menu");
  assert.ok(caretIcon);
  assert.equal(caretIcon.getAttribute("aria-hidden"), "true");
  assert.equal(caretIcon.textContent, "▾");
  assert.equal(caret.getAttribute("aria-label"), "Other qualities for Tab Video multi");
  assert.equal(menu.hidden, true);
  assert.equal(caret.getAttribute("aria-expanded"), "false");

  // Open menu
  caret.click();
  assert.equal(menu.hidden, false);
  assert.equal(caret.getAttribute("aria-expanded"), "true");

  // Download progress tick does not rebuild item card or close the open menu
  resetCounts();
  emitState({ downloads: [{ ...d1, percent: 35, speed: 2_000_000 }], items: [item] });
  assert.equal(getCards(list)[1], itemCard);
  assert.equal(menu.hidden, false);
  assert.equal(caret.getAttribute("aria-expanded"), "true");
  assert.equal(counts.createElement, 0);
  assert.equal(counts.replaceWith, 0);
  assert.equal(counts.listAppend, 0);
  assert.equal(counts.listInsertBefore, 0);

  // Clicking a quality choice sends download message and closes menu
  const choice720 = menu.querySelectorAll('[role="menuitem"]')[1];
  assert.equal(choice720.textContent, "720p");
  choice720.click();
  assert.equal(menu.hidden, true);
  assert.equal(caret.getAttribute("aria-expanded"), "false");
  assert.deepEqual(sent.at(-1), { type: "download", tabId: 7, key: "multi", height: 720 });
});

test("downloading and merging progress bars expose ARIA role, scoped label, bounds, and decorative fill", async () => {
  const { list, emitState } = await mountPopup();

  emitState({
    downloads: [
      makeDownload("d1", { title: "Ocean Documentary", state: "downloading", percent: 42.8 }),
      makeDownload("d2", { title: "Mountain Timelapse", state: "merging" }),
    ],
  });

  const cards = getCards(list);
  assert.equal(cards.length, 2);

  const downloadingBar = cards[0].querySelector(".bar");
  const downloadingFill = cards[0].querySelector(".fill");
  const downloadingPct = cards[0].querySelector(".pct");
  assert.equal(downloadingBar.getAttribute("role"), "progressbar");
  assert.equal(downloadingBar.getAttribute("aria-label"), "Download progress for Ocean Documentary");
  assert.equal(downloadingBar.getAttribute("aria-valuemin"), "0");
  assert.equal(downloadingBar.getAttribute("aria-valuemax"), "100");
  assert.equal(downloadingBar.getAttribute("aria-valuenow"), "42");
  assert.equal(downloadingBar.getAttribute("aria-valuetext"), null);
  assert.equal(downloadingFill.getAttribute("aria-hidden"), "true");
  assert.equal(downloadingFill.getAttribute("style"), "transform: scaleX(0.428)");
  assert.equal(downloadingPct.textContent, "42%");

  const mergingBar = cards[1].querySelector(".bar");
  const mergingFill = cards[1].querySelector(".fill");
  const mergingPct = cards[1].querySelector(".pct");
  assert.equal(mergingBar.getAttribute("role"), "progressbar");
  assert.equal(mergingBar.getAttribute("aria-label"), "Merging Mountain Timelapse");
  assert.equal(mergingBar.getAttribute("aria-valuetext"), "Merging");
  assert.equal(mergingBar.getAttribute("aria-valuemin"), null);
  assert.equal(mergingBar.getAttribute("aria-valuemax"), null);
  assert.equal(mergingBar.getAttribute("aria-valuenow"), null);
  assert.equal(mergingFill.getAttribute("aria-hidden"), "true");
  assert.equal(mergingPct.textContent, "Merging…");
});

test("downloading progress bar clamps out-of-bounds and non-finite percentages on initial render and patch", async () => {
  const { list, emitState } = await mountPopup();

  emitState({
    downloads: [
      makeDownload("neg", { percent: -15 }),
      makeDownload("over", { percent: 142.7 }),
      makeDownload("nan", { percent: Number.NaN }),
      makeDownload("inf", { percent: Number.POSITIVE_INFINITY }),
    ],
  });

  const checkBar = (index, expectedVal, expectedStyle) => {
    const card = getCards(list)[index];
    const bar = card.querySelector(".bar");
    const fill = card.querySelector(".fill");
    const pct = card.querySelector(".pct");
    assert.equal(bar.getAttribute("aria-valuenow"), String(expectedVal));
    assert.equal(fill.getAttribute("style"), expectedStyle);
    assert.equal(pct.textContent, `${expectedVal}%`);
  };

  checkBar(0, 0, "transform: scaleX(0)");
  checkBar(1, 100, "transform: scaleX(1)");
  checkBar(2, 0, "transform: scaleX(0)");
  checkBar(3, 0, "transform: scaleX(0)");

  // Patch existing rows with out-of-bounds and non-finite values.
  emitState({
    downloads: [
      makeDownload("neg", { percent: 120 }),
      makeDownload("over", { percent: -3 }),
      makeDownload("nan", { percent: 55.4 }),
      makeDownload("inf", { percent: undefined }),
    ],
  });

  checkBar(0, 100, "transform: scaleX(1)");
  checkBar(1, 0, "transform: scaleX(0)");
  checkBar(2, 55, `transform: scaleX(${55.4 / 100})`);
  checkBar(3, 0, "transform: scaleX(0)");
});

test("progress bar aria-label falls back to request URL or generic label when title is missing", async () => {
  const { list, emitState } = await mountPopup();

  emitState({
    downloads: [
      makeDownload("url-dl", {
        title: "",
        state: "downloading",
        request: { kind: "stream", streamKind: "hls", extractor: null, url: "https://cdn.example.com/clip.m3u8" },
      }),
      makeDownload("url-merge", {
        title: "   ",
        state: "merging",
        request: { kind: "stream", streamKind: "hls", extractor: null, url: "https://cdn.example.com/movie.m3u8" },
      }),
      makeDownload("generic-dl", {
        title: null,
        state: "downloading",
        request: null,
      }),
      makeDownload("generic-merge", {
        title: undefined,
        state: "merging",
        request: { kind: "site", url: "   " },
      }),
    ],
  });

  const cards = getCards(list);
  assert.equal(cards[0].querySelector(".bar").getAttribute("aria-label"), "Download progress for https://cdn.example.com/clip.m3u8");
  assert.equal(cards[1].querySelector(".bar").getAttribute("aria-label"), "Merging https://cdn.example.com/movie.m3u8");
  assert.equal(cards[2].querySelector(".bar").getAttribute("aria-label"), "Download progress");
  assert.equal(cards[3].querySelector(".bar").getAttribute("aria-label"), "Merging download");
});

test("multi-quality re-render preserves open menu state and id, while non-menu transitions unregister it", async () => {
  const { list, emitState } = await mountPopup();

  // Start with a multi-quality item and open its menu.
  const baseItem = makeItem("multi-1");
  emitState({ items: [baseItem] });
  const initialCard = getCards(list)[0];
  const initialCaret = initialCard.querySelector("button.caret");
  const initialMenu = initialCard.querySelector(".menu");
  const initialMenuId = initialMenu.id;
  initialCaret.click();
  assert.equal(initialMenu.hidden, false);
  assert.equal(initialCaret.getAttribute("aria-expanded"), "true");

  // Re-render the same multi-quality item with updated title -> rebuilds card but keeps menu open and same id.
  emitState({ items: [makeItem("multi-1", { title: "Updated Title" })] });
  const rebuiltCard = getCards(list)[0];
  assert.notEqual(rebuiltCard, initialCard);
  const rebuiltCaret = rebuiltCard.querySelector("button.caret");
  const rebuiltMenu = rebuiltCard.querySelector(".menu");
  assert.equal(rebuiltMenu.id, initialMenuId);
  assert.equal(rebuiltMenu.hidden, false);
  assert.equal(rebuiltCaret.getAttribute("aria-expanded"), "true");

  // Close the menu before testing non-menu state transitions.
  rebuiltCaret.click();
  assert.equal(rebuiltMenu.hidden, true);

  // Transition to non-menu states (single-quality, probing, failed+drm, live, info.drm) unregisters open menu.
  const nonMenuStates = [
    { item: makeItem("multi-1", { info: { duration: 95, live: false, drm: false, heights: [1080] } }) },
    { item: makeItem("multi-1", { status: "probing", info: null }) },
    { item: makeItem("multi-1", { status: "failed", drm: true, info: null }), expectedError: true },
    { item: makeItem("multi-1", { info: { duration: 95, live: true, drm: true, heights: [1080, 720] } }), expectedLive: true },
    { item: makeItem("multi-1", { info: { duration: 95, live: false, drm: true, heights: [1080, 720] } }), expectedError: true },
  ];

  for (const { item: nextState, expectedError, expectedLive } of nonMenuStates) {
    // Re-open on multi-quality first.
    emitState({ items: [makeItem("multi-1")] });
    getCards(list)[0].querySelector("button.caret").click();
    assert.equal(getCards(list)[0].querySelector(".menu").hidden, false);

    // Transition to non-menu state.
    emitState({ items: [nextState] });
    assert.equal(getCards(list)[0].querySelector("button.caret"), null);
    if (expectedError) assert.ok(getCards(list)[0].querySelector(".error"));
    if (expectedLive) {
      assert.equal(getCards(list)[0].querySelector(".error"), null);
      assert.ok(getCards(list)[0].querySelector(".muted"));
    }

    // Return to multi-quality: menu must start closed because openKey was cleared on unregister.
    emitState({ items: [makeItem("multi-1")] });
    const menuAfter = getCards(list)[0].querySelector(".menu");
    const caretAfter = getCards(list)[0].querySelector("button.caret");
    assert.equal(menuAfter.hidden, true);
    assert.equal(caretAfter.getAttribute("aria-expanded"), "false");
  }
});

test("restoreFocusAfterRender restores focus on rebuild, item-to-download transition, nearby card, and empty list", async () => {
  const { doc, list, empty, emitState } = await mountPopup();

  // 1. Same-key rebuild focuses primary control of replacement card.
  emitState({ items: [makeItem("a"), makeItem("b")] });
  const downloadBtnA = getCards(list)[0].querySelector("button.primary");
  downloadBtnA.focus();
  assert.equal(doc.activeElement, downloadBtnA);

  emitState({ items: [makeItem("a", { title: "Updated A" }), makeItem("b")] });
  const rebuiltBtnA = getCards(list)[0].querySelector("button.primary");
  assert.notEqual(rebuiltBtnA, downloadBtnA);
  assert.equal(doc.activeElement, rebuiltBtnA);

  // 2. Item -> matching download transition focuses the new download card's primary/cancel control.
  emitState({
    downloads: [makeDownload("d-a", { itemKey: "a" })],
    items: [makeItem("a", { title: "Updated A" }), makeItem("b")],
  });
  const cancelBtnA = getCards(list)[0].querySelector("button.danger");
  assert.equal(doc.activeElement, cancelBtnA);

  // 3. Removing focused card falls back to nearby card's primary control.
  emitState({ downloads: [], items: [makeItem("b")] });
  const downloadBtnB = getCards(list)[0].querySelector("button.primary");
  assert.equal(doc.activeElement, downloadBtnB);

  // 4. Removing all cards falls back to focusing the visible empty container.
  emitState({ downloads: [], items: [] });
  assert.equal(doc.activeElement, empty);
});

test("restoreFocusAfterRender clamps start index when tail cards are removed", async () => {
  const { doc, list, sent, emitState } = await mountPopup();

  // 1. Dismissing the second card (index 1) with one card left focuses the remaining card.
  const tabItem = makeItem("a");
  const doneDl = makeDownload("dl-done", { itemKey: "done-item", state: "done", path: "/tmp/done.mp4", percent: 100 });
  emitState({ downloads: [doneDl], items: [tabItem] });
  const dismissBtn = getCards(list)[1].querySelector("button.dismiss");
  assert.ok(dismissBtn);
  dismissBtn.focus();
  dismissBtn.click();
  assert.deepEqual(sent.at(-1), { type: "dismiss", downloadId: "dl-done" });

  emitState({ downloads: [], items: [tabItem] });
  assert.equal(doc.activeElement, getCards(list)[0].querySelector("button.primary"));
  assert.notEqual(doc.activeElement, list);

  // 2. Removing two tail cards from four while focused on the fourth card focuses the new last card.
  emitState({ downloads: [], items: [makeItem("a"), makeItem("b"), makeItem("c"), makeItem("d")] });
  const fourthBtn = getCards(list)[3].querySelector("button.primary");
  fourthBtn.focus();
  assert.equal(doc.activeElement, fourthBtn);

  emitState({ downloads: [], items: [makeItem("a"), makeItem("b")] });
  assert.equal(doc.activeElement, getCards(list)[1].querySelector("button.primary"));
  assert.notEqual(doc.activeElement, list);

  // 3. When the clamped last card has no focusable button, outward scan falls back to an earlier focusable card.
  const liveItem = makeItem("b", { info: { duration: null, live: true, drm: false, heights: [] } });
  emitState({
    downloads: [],
    items: [makeItem("a"), liveItem, makeItem("c")],
  });
  const thirdBtn = getCards(list)[2].querySelector("button.primary");
  thirdBtn.focus();
  assert.equal(doc.activeElement, thirdBtn);

  emitState({
    downloads: [],
    items: [makeItem("a"), liveItem],
  });
  assert.equal(doc.activeElement, getCards(list)[0].querySelector("button.primary"));
  assert.notEqual(doc.activeElement, list);
});

test("restoreFocusAfterRender follows retried download by itemKey instead of jumping to an unrelated card", async () => {
  const { doc, list, emitState } = await mountPopup();

  // Render an unrelated finished download alongside a failed download.
  emitState({
    downloads: [
      makeDownload("dl-done", { itemKey: "item-other", state: "done", path: "/tmp/other.mp4", percent: 100 }),
      makeDownload("dl-err", { itemKey: "item-target", state: "error", error: "Network error" }),
    ],
    items: [makeItem("item-target")],
  });

  const cardsBefore = getCards(list);
  const failedCard = cardsBefore.find((c) => c.querySelector(".error"));
  const retryBtn = Array.from(failedCard.querySelectorAll("button")).find((b) => b.textContent === "Retry");
  retryBtn.focus();
  assert.equal(doc.activeElement, retryBtn);

  // Atomic retry replaces dl-err with a new active download sharing itemKey "item-target".
  emitState({
    downloads: [
      makeDownload("dl-retry", { itemKey: "item-target", state: "downloading", percent: 0 }),
      makeDownload("dl-done", { itemKey: "item-other", state: "done", path: "/tmp/other.mp4", percent: 100 }),
    ],
    items: [makeItem("item-target")],
  });

  const cardsAfter = getCards(list);
  // Active downloads section is first, so cardsAfter[0] is the retried active download.
  const cancelBtn = cardsAfter[0].querySelector("button.danger");
  assert.ok(cancelBtn);
  assert.equal(doc.activeElement, cancelBtn);
});

test("restoreFocusAfterRender falls back to nearest card on retry when failed download has null itemKey", async () => {
  const { doc, list, emitState } = await mountPopup();

  emitState({
    downloads: [
      makeDownload("dl-done", { itemKey: "item-other", state: "done", path: "/tmp/other.mp4", percent: 100 }),
      makeDownload("dl-err-null", { itemKey: null, state: "error", error: "Network error" }),
    ],
    items: [],
  });

  const cardsBefore = getCards(list);
  const retryBtn = Array.from(cardsBefore[1].querySelectorAll("button")).find((b) => b.textContent === "Retry");
  retryBtn.focus();
  assert.equal(doc.activeElement, retryBtn);

  emitState({
    downloads: [
      makeDownload("dl-retry-null", { itemKey: null, state: "downloading", percent: 0 }),
      makeDownload("dl-done", { itemKey: "item-other", state: "done", path: "/tmp/other.mp4", percent: 100 }),
    ],
    items: [],
  });

  // Falls back to card at index 1 (dl-done's primary/reveal button) since itemKey is null.
  const cardsAfter = getCards(list);
  const revealBtn = cardsAfter[1].querySelector("button.primary");
  assert.ok(revealBtn);
  assert.equal(doc.activeElement, revealBtn);
});

test("atomic retry of sole failed download keeps focus on retried card without empty-state announcement", async () => {
  const { doc, list, empty, livePolite, emitState } = await mountPopup();

  emitState({
    downloads: [
      makeDownload("dl-only-err", { itemKey: "item-only", state: "error", error: "HTTP 500" }),
    ],
    items: [],
  });

  const retryBtn = Array.from(getCards(list)[0].querySelectorAll("button")).find((b) => b.textContent === "Retry");
  retryBtn.focus();
  assert.equal(doc.activeElement, retryBtn);

  emitState({
    downloads: [
      makeDownload("dl-only-retry", { itemKey: "item-only", state: "downloading", percent: 0 }),
    ],
    items: [],
  });
  await Promise.resolve();

  assert.equal(empty.hidden, true);
  assert.equal(list.hidden, false);
  const cancelBtn = getCards(list)[0].querySelector("button.danger");
  assert.equal(doc.activeElement, cancelBtn);
  assert.equal(livePolite.textContent.includes("Waiting for media"), false);
});

test("progress delta messages patch bar, fill, pct, and speed in place with zero DOM rebuilds", async () => {
  const { list, counts, resetCounts, emitState, emitProgress } = await mountPopup();

  emitState({
    downloads: [
      makeDownload("d1", { percent: 12.4, speed: 1_500_000 }),
      makeDownload("d2", { percent: 50, speed: 4_000_000 }),
    ],
    items: [makeItem("v1")],
  });

  const [card1, card2] = getCards(list);
  const img1 = card1.querySelector("img");
  const cancel1 = card1.querySelector("button.danger");
  const bar1 = card1.querySelector(".bar");
  const fill1 = card1.querySelector(".fill");
  const pct1 = card1.querySelector(".pct");
  const speed1 = card1.querySelector(".speed");

  const bar2 = card2.querySelector(".bar");
  const bar2WritesBefore = bar2.writeCounts.setAttribute;

  resetCounts();

  emitProgress({ downloadId: "d1", percent: 67.8, speed: 3_400_000 });

  assert.equal(getCards(list)[0], card1);
  assert.equal(card1.querySelector("img"), img1);
  assert.equal(card1.querySelector("button.danger"), cancel1);
  assert.equal(bar1.getAttribute("aria-valuenow"), "67");
  assert.equal(fill1.getAttribute("style"), `transform: scaleX(${67.8 / 100})`);
  assert.equal(pct1.textContent, "67%");
  assert.equal(speed1.textContent, "3.4 MB/s");
  assert.equal(bar2.writeCounts.setAttribute, bar2WritesBefore);

  // Unchanged progress delta skips redundant DOM writes.
  const bar1Writes = bar1.writeCounts.setAttribute;
  const fill1Writes = fill1.writeCounts.setAttribute;
  const pct1Writes = pct1.writeCounts.textContent;
  const speed1Writes = speed1.writeCounts.textContent;
  emitProgress({ downloadId: "d1", percent: 67.8, speed: 3_400_000 });
  assert.equal(bar1.writeCounts.setAttribute, bar1Writes);
  assert.equal(fill1.writeCounts.setAttribute, fill1Writes);
  assert.equal(pct1.writeCounts.textContent, pct1Writes);
  assert.equal(speed1.writeCounts.textContent, speed1Writes);

  // Clamping and null speed work identically to state patches.
  emitProgress({ downloadId: "d1", percent: 150, speed: null });
  assert.equal(bar1.getAttribute("aria-valuenow"), "100");
  assert.equal(fill1.getAttribute("style"), "transform: scaleX(1)");
  assert.equal(pct1.textContent, "100%");
  assert.equal(speed1.textContent, "");

  assert.equal(counts.createElement, 0);
  assert.equal(counts.replaceWith, 0);
  assert.equal(counts.listAppend, 0);
  assert.equal(counts.listInsertBefore, 0);
});

test("progress delta messages ignore pre-state ticks, unknown IDs, and non-downloading cards", async () => {
  const { list, counts, resetCounts, emitState, emitProgress } = await mountPopup();

  // Before initial state arrives.
  resetCounts();
  assert.doesNotThrow(() => emitProgress({ downloadId: "d1", percent: 10, speed: 1_000_000 }));
  assert.equal(list.children.length, 0);
  assert.equal(counts.createElement, 0);

  emitState({
    downloads: [
      makeDownload("m1", { state: "merging" }),
      makeDownload("done1", { state: "done", path: "/tmp/out.mp4" }),
      makeDownload("err1", { state: "error", error: "Network failed" }),
    ],
  });

  const mergingCard = getCards(list)[0];
  const mergingPct = mergingCard.querySelector(".pct");
  const mergingBar = mergingCard.querySelector(".bar");
  const mergingPctWrites = mergingPct.writeCounts.textContent;
  const mergingBarWrites = mergingBar.writeCounts.setAttribute;

  resetCounts();
  assert.doesNotThrow(() => emitProgress({ downloadId: "unknown", percent: 20, speed: 500_000 }));
  assert.doesNotThrow(() => emitProgress({ downloadId: "m1", percent: 55, speed: 500_000 }));
  assert.doesNotThrow(() => emitProgress({ downloadId: "done1", percent: 80, speed: 500_000 }));
  assert.doesNotThrow(() => emitProgress({ downloadId: "err1", percent: 90, speed: 500_000 }));

  assert.equal(mergingPct.textContent, "Merging…");
  assert.equal(mergingPct.writeCounts.textContent, mergingPctWrites);
  assert.equal(mergingBar.writeCounts.setAttribute, mergingBarWrites);
  assert.equal(counts.createElement, 0);
  assert.equal(counts.replaceWith, 0);
});

test("progress updates persist in cached state across reveal_error, cancel_error, and retry clicks without mutating fixtures", async () => {
  const { list, emitState, emitProgress, emitMessage } = await mountPopup();

  const activeDl = makeDownload("d-active", {
    state: "downloading",
    title: "Live Session",
    percent: 0,
    speed: 0,
  });
  const doneDl = makeDownload("d-done", {
    state: "done",
    title: "Saved Clip",
    path: "/tmp/saved.mp4",
  });
  const downloadsFixture = [activeDl, doneDl];

  emitState({ downloads: downloadsFixture });

  const assertActiveProgress = (expectedPercent, expectedAria, expectedPct, expectedSpeed) => {
    const activeCard = getCards(list)[0];
    const bar = activeCard.querySelector(".bar");
    const fill = activeCard.querySelector(".fill");
    const pct = activeCard.querySelector(".pct");
    const speed = activeCard.querySelector(".speed");
    assert.equal(bar.getAttribute("aria-valuenow"), expectedAria);
    assert.equal(fill.getAttribute("style"), `transform: scaleX(${expectedPercent / 100})`);
    assert.equal(pct.textContent, expectedPct);
    assert.equal(speed.textContent, expectedSpeed);
  };

  // 1. Progress update followed by reveal_error on another card (patches unchanged active card).
  emitProgress({ downloadId: "d-active", percent: 62.4, speed: 3_200_000 });
  assertActiveProgress(62.4, "62", "62%", "3.2 MB/s");

  const activeCardBeforeRevealErr = getCards(list)[0];
  const barWritesBefore = activeCardBeforeRevealErr.querySelector(".bar").writeCounts.setAttribute;
  const fillWritesBefore = activeCardBeforeRevealErr.querySelector(".fill").writeCounts.setAttribute;
  const pctWritesBefore = activeCardBeforeRevealErr.querySelector(".pct").writeCounts.textContent;
  const speedWritesBefore = activeCardBeforeRevealErr.querySelector(".speed").writeCounts.textContent;

  emitMessage({ type: "reveal_error", downloadId: "d-done", message: "Folder not found" });
  assert.equal(getCards(list)[1].querySelector(".reveal-error").textContent, "Folder not found");
  assertActiveProgress(62.4, "62", "62%", "3.2 MB/s");
  assert.equal(getCards(list)[0], activeCardBeforeRevealErr);
  assert.equal(activeCardBeforeRevealErr.querySelector(".bar").writeCounts.setAttribute, barWritesBefore);
  assert.equal(activeCardBeforeRevealErr.querySelector(".fill").writeCounts.setAttribute, fillWritesBefore);
  assert.equal(activeCardBeforeRevealErr.querySelector(".pct").writeCounts.textContent, pctWritesBefore);
  assert.equal(activeCardBeforeRevealErr.querySelector(".speed").writeCounts.textContent, speedWritesBefore);

  // 2. Further progress followed by Show in folder retry click (clears reveal_error and rerenders).
  emitProgress({ downloadId: "d-active", percent: 75.6, speed: 4_100_000 });
  assertActiveProgress(75.6, "75", "75%", "4.1 MB/s");

  getCards(list)[1].querySelector("button.reveal").click();
  assert.equal(getCards(list)[1].querySelector(".reveal-error"), null);
  assertActiveProgress(75.6, "75", "75%", "4.1 MB/s");

  // 3. Further progress followed by cancel_error on the active card itself (rebuilds active card).
  emitProgress({ downloadId: "d-active", percent: 84.9, speed: 2_500_000 });
  assertActiveProgress(84.9, "84", "84%", "2.5 MB/s");

  emitMessage({ type: "cancel_error", downloadId: "d-active", message: "Helper disconnected" });
  assert.equal(getCards(list)[0].querySelector(".cancel-error").textContent, "Helper disconnected");
  assertActiveProgress(84.9, "84", "84%", "2.5 MB/s");

  // 4. Further progress followed by Cancel retry click (clears cancel_error and rebuilds active card).
  emitProgress({ downloadId: "d-active", percent: 91.2, speed: 5_000_000 });
  assertActiveProgress(91.2, "91", "91%", "5.0 MB/s");

  getCards(list)[0].querySelector("button.danger").click();
  assert.equal(getCards(list)[0].querySelector(".cancel-error"), null);
  assertActiveProgress(91.2, "91", "91%", "5.0 MB/s");

  // 5. Out-of-bounds / non-finite percent and null/0 speed stay clamped/empty across rerenders.
  emitProgress({ downloadId: "d-active", percent: 150, speed: null });
  emitMessage({ type: "reveal_error", downloadId: "d-done", message: "Permission denied" });
  assertActiveProgress(100, "100", "100%", "");

  emitProgress({ downloadId: "d-active", percent: Number.NaN, speed: 0 });
  emitMessage({ type: "cancel_error", downloadId: "d-active", message: "Busy" });
  assertActiveProgress(0, "0", "0%", "");

  // Caller-owned fixture objects and array are never mutated.
  assert.equal(activeDl.percent, 0);
  assert.equal(activeDl.speed, 0);
  assert.equal(downloadsFixture[0], activeDl);
  assert.equal(downloadsFixture[1], doneDl);
});

test("renders labeled section regions with dedicated card lists, Clear finished action, and restores focus after clearing", async () => {
  const { doc, list, empty, sent, emitState } = await mountPopup();

  const activeDl = makeDownload("d-active", { state: "downloading", percent: 50 });
  const tabItem = makeItem("tab-1");
  const doneDl = makeDownload("d-done", { state: "done", path: "/tmp/done.mp4" });
  const errDl = makeDownload("d-err", { state: "error", error: "Failed" });

  emitState({ downloads: [activeDl, doneDl, errDl], items: [tabItem] });

  assert.equal(list.tagName, "DIV");
  assert.equal(list.getAttribute("role"), null);

  const sections = getSections(list);
  assert.equal(sections.length, 3);
  assert.equal(list.children.length, 3);

  const expectedSections = [
    { id: "active", title: "Active downloads", cardCount: 1 },
    { id: "tab", title: "On this tab", cardCount: 1 },
    { id: "recent", title: "Recent downloads", cardCount: 2 },
  ];

  sections.forEach((sectionEl, idx) => {
    const expected = expectedSections[idx];
    const expectedTitleId = `section-${expected.id}-title`;
    assert.equal(sectionEl.tagName, "SECTION");
    assert.equal(sectionEl.getAttribute("aria-labelledby"), expectedTitleId);

    const header = sectionEl.children[0];
    assert.equal(header.tagName, "DIV");
    assert.equal(header.hasClass("section-header"), true);
    assert.equal(header.getAttribute("role"), null);

    const heading = header.querySelector("h2.section-title");
    assert.ok(heading);
    assert.equal(heading.id, expectedTitleId);
    assert.equal(heading.textContent, expected.title);

    const cardList = sectionEl.children[1];
    assert.equal(cardList.tagName, "UL");
    assert.equal(cardList.hasClass("card-list"), true);
    assert.equal(cardList.getAttribute("role"), "list");
    assert.equal(cardList.children.length, expected.cardCount);
    for (const child of cardList.children) {
      assert.equal(child.tagName, "LI");
      assert.equal(child.hasClass("card"), true);
      assert.equal(child.getAttribute("role"), null);
    }
  });

  assert.equal(sections[0].querySelector(".section-action"), null);
  assert.equal(sections[1].querySelector(".section-action"), null);

  const clearBtn = sections[2].querySelector(".section-action");
  assert.ok(clearBtn);
  assert.equal(clearBtn.textContent, "Clear finished");

  // Focusing and clicking Clear finished sends clearFinished and moves focus to nearest remaining card.
  clearBtn.focus();
  clearBtn.click();
  assert.deepEqual(sent.at(-1), { type: "clearFinished" });

  emitState({ downloads: [activeDl], items: [tabItem] });
  const remainingSections = getSections(list);
  assert.deepEqual(
    remainingSections.map((s) => s.querySelector(".section-title").textContent),
    ["Active downloads", "On this tab"],
  );
  const tabDownloadBtn = getCards(list)[1].querySelector("button.primary");
  assert.equal(doc.activeElement, tabDownloadBtn);

  // Clearing Recent downloads when it is the only section hides #list, so focus moves to #empty.
  emitState({ downloads: [doneDl], items: [] });
  const onlyClearBtn = getSections(list)[0].querySelector(".section-action");
  onlyClearBtn.focus();
  onlyClearBtn.click();
  emitState({ downloads: [], items: [] });
  assert.equal(list.hidden, true);
  assert.equal(doc.activeElement, empty);
});

test("Clear finished focuses the remaining card when only one card is left", async () => {
  const { doc, list, sent, emitState } = await mountPopup();
  const tabItem = makeItem("tab-only");
  const doneDl = makeDownload("dl-done-only", { itemKey: "done-item", state: "done", path: "/tmp/done.mp4", percent: 100 });

  emitState({ downloads: [doneDl], items: [tabItem] });
  const clearBtn = getSections(list)[1].querySelector(".section-action");
  assert.ok(clearBtn);
  assert.equal(clearBtn.textContent, "Clear finished");

  clearBtn.focus();
  clearBtn.click();
  assert.deepEqual(sent.at(-1), { type: "clearFinished" });

  emitState({ downloads: [], items: [tabItem] });
  const remainingBtn = getCards(list)[0].querySelector("button.primary");
  assert.ok(remainingBtn);
  assert.equal(doc.activeElement, remainingBtn);
  assert.notEqual(doc.activeElement, list);
});

test("banner handles missing, deps, and connecting statuses exclusively without showing empty state", async () => {
  const { banner, bannerFix, bannerActions, empty, livePolite, liveAssertive, emitState } = await mountPopup();

  // initial connecting announces politely and stays silent in #live-assertive
  emitState({ helper: { status: "connecting", message: null, fix: null } });
  assert.equal(banner.hidden, false);
  assert.equal(banner.className, "banner connecting");
  assert.equal(banner.querySelector(".banner-message").textContent, "Connecting to helper…");
  assert.equal(bannerFix.hidden, true);
  assert.equal(bannerActions.hidden, true);
  assert.equal(empty.hidden, true);
  assert.equal(liveAssertive.textContent, "");
  assert.equal(livePolite.textContent, "Connecting to helper…");

  // missing
  emitState({
    helper: {
      status: "missing",
      message: "The helper isn't installed or didn't start (not found).",
      fix: "./install.sh",
    },
  });
  assert.equal(banner.hidden, false);
  assert.equal(banner.className, "banner");
  assert.equal(bannerFix.hidden, false);
  assert.equal(bannerActions.hidden, false);
  assert.equal(banner.querySelector("code").textContent, "./install.sh");
  assert.equal(empty.hidden, true);
  assert.equal(
    liveAssertive.textContent,
    "The helper isn't installed or didn't start (not found). Run ./install.sh in the brave-video-downloader folder.",
  );

  // deps
  emitState({
    helper: {
      status: "deps",
      message: "Missing: yt-dlp, ffmpeg",
      fix: "sudo dnf install yt-dlp ffmpeg",
    },
  });
  assert.equal(banner.hidden, false);
  assert.equal(banner.className, "banner");
  assert.equal(bannerFix.hidden, false);
  assert.equal(bannerActions.hidden, false);
  assert.equal(banner.querySelector("code").textContent, "sudo dnf install yt-dlp ffmpeg");
  assert.equal(empty.hidden, true);
  assert.equal(
    liveAssertive.textContent,
    "Missing: yt-dlp, ffmpeg. Install with: sudo dnf install yt-dlp ffmpeg",
  );

  // connecting after error announces politely and does not write to #live-assertive
  liveAssertive.textContent = "";
  livePolite.textContent = "";
  emitState({ helper: { status: "connecting", message: null, fix: null } });
  assert.equal(banner.hidden, false);
  assert.equal(banner.className, "banner connecting");
  assert.equal(banner.querySelector(".banner-message").textContent, "Connecting to helper…");
  assert.equal(bannerFix.hidden, true);
  assert.equal(bannerActions.hidden, true);
  assert.equal(empty.hidden, true);
  assert.equal(liveAssertive.textContent, "");
  assert.equal(livePolite.textContent, "Connecting to helper…");

  // ok with no rows -> shows empty state, hides banner, and announces recovery + revealed empty state politely
  emitState({ helper: { status: "ok", message: null, fix: null } });
  assert.equal(banner.hidden, true);
  assert.equal(empty.hidden, false);
  assert.equal(livePolite.textContent, "Helper connected. Waiting for media…");
  assert.equal(liveAssertive.textContent, "");
});

test("Copy command writes helper.fix to clipboard, shows Copied for 2s, and announces politely", async () => {
  const { copyCommand, livePolite, emitState } = await mountPopup();
  const copied = [];

  await withClipboardAndTimerMocks(
    {
      async writeText(text) {
        copied.push(text);
      },
    },
    async ({ timers }) => {
      emitState({
        helper: {
          status: "deps",
          message: "Missing: yt-dlp",
          fix: "sudo dnf install yt-dlp",
        },
      });
      assert.equal(copyCommand.textContent, "Copy command");

      copyCommand.click();
      await Promise.resolve();
      await Promise.resolve();

      assert.deepEqual(copied, ["sudo dnf install yt-dlp"]);
      assert.equal(copyCommand.textContent, "Copied");
      assert.equal(livePolite.textContent, "Command copied to clipboard");
      assert.equal(timers.length, 1);
      assert.equal(timers[0].ms, 2000);

      timers[0].fn();
      assert.equal(copyCommand.textContent, "Copy command");
    },
  );
});

test("Copy command failure shows Copy failed for 2s, alerts assertively, selects command text, and keeps focus", async () => {
  const { doc, bannerFix, copyCommand, livePolite, liveAssertive, emitState } = await mountPopup();
  const selectedNodes = [];
  let removedAllRanges = 0;
  const addedRanges = [];

  doc.createRange = () => ({
    selectNodeContents(node) {
      selectedNodes.push(node);
    },
  });

  await withClipboardAndTimerMocks(
    {
      async writeText() {
        throw new DOMException("Clipboard permission denied", "NotAllowedError");
      },
      getSelection: () => ({
        removeAllRanges() {
          removedAllRanges++;
        },
        addRange(range) {
          addedRanges.push(range);
        },
      }),
    },
    async ({ timers }) => {
      emitState({
        helper: {
          status: "deps",
          message: "Missing: yt-dlp",
          fix: "sudo dnf install yt-dlp",
        },
      });
      const codeEl = bannerFix.querySelector("code");
      livePolite.textContent = "";
      liveAssertive.textContent = "";
      copyCommand.focus();
      assert.equal(doc.activeElement, copyCommand);

      copyCommand.click();
      await Promise.resolve();
      await Promise.resolve();

      assert.equal(copyCommand.textContent, "Copy failed");
      assert.equal(copyCommand.getAttribute("data-copy-state"), "error");
      assert.equal(liveAssertive.textContent, "Could not copy command");
      assert.equal(livePolite.textContent, "");
      assert.deepEqual(selectedNodes, [codeEl]);
      assert.equal(removedAllRanges, 1);
      assert.equal(addedRanges.length, 1);
      assert.equal(doc.activeElement, copyCommand);
      assert.equal(timers.length, 1);
      assert.equal(timers[0].ms, 2000);

      timers[0].fn();
      assert.equal(copyCommand.textContent, "Copy command");
      assert.equal(copyCommand.getAttribute("data-copy-state"), null);
    },
  );
});

test("Copy command failure cancels active Copied timer, works without Selection APIs, and resets on banner updates", async () => {
  const { copyCommand, liveAssertive, emitState } = await mountPopup();
  let shouldReject = false;

  await withClipboardAndTimerMocks(
    {
      async writeText() {
        if (shouldReject) {
          throw new Error("NotAllowedError");
        }
      },
      getSelection: undefined,
    },
    async ({ timers }) => {
      emitState({
        helper: {
          status: "deps",
          message: "Missing: yt-dlp",
          fix: "sudo dnf install yt-dlp",
        },
      });

      // First click succeeds and starts the 2000ms Copied reset timer
      copyCommand.click();
      await Promise.resolve();
      await Promise.resolve();
      assert.equal(copyCommand.textContent, "Copied");
      assert.equal(copyCommand.getAttribute("data-copy-state"), null);
      assert.equal(timers.length, 1);
      assert.equal(timers[0].cleared, false);

      // Second click within 2000ms fails: cancels prior timer and shows Copy failed even without Selection APIs
      shouldReject = true;
      copyCommand.click();
      await Promise.resolve();
      await Promise.resolve();
      assert.equal(timers[0].cleared, true);
      assert.equal(copyCommand.textContent, "Copy failed");
      assert.equal(copyCommand.getAttribute("data-copy-state"), "error");
      assert.equal(liveAssertive.textContent, "Could not copy command");
      assert.equal(timers.length, 2);
      assert.equal(timers[1].ms, 2000);
      assert.equal(timers[1].cleared, false);

      // Changing helper.fix resets Copy failed state and cancels its timer
      emitState({
        helper: {
          status: "deps",
          message: "Missing: ffmpeg",
          fix: "sudo dnf install ffmpeg",
        },
      });
      assert.equal(timers[1].cleared, true);
      assert.equal(copyCommand.textContent, "Copy command");
      assert.equal(copyCommand.getAttribute("data-copy-state"), null);

      // Trigger failure again, then hide banner on helper ok -> resets Copy failed state and timer
      copyCommand.click();
      await Promise.resolve();
      await Promise.resolve();
      assert.equal(copyCommand.textContent, "Copy failed");
      assert.equal(copyCommand.getAttribute("data-copy-state"), "error");
      assert.equal(timers.length, 3);

      emitState({ helper: { status: "ok", message: null, fix: null } });
      assert.equal(timers[2].cleared, true);
      assert.equal(copyCommand.textContent, "Copy command");
      assert.equal(copyCommand.getAttribute("data-copy-state"), null);
    },
  );
});

test("re-rendering the same helper.fix keeps Copied feedback active, while connecting and disconnected states reset it", async () => {
  const { banner, copyCommand, ports, emitState, disconnectPort, setConnectBehavior, window: win } = await mountPopup();

  try {
    await withClipboardAndTimerMocks(
      {
        async writeText() {},
      },
      async ({ timers }) => {
        const depsHelper = {
          status: "deps",
          message: "Missing: yt-dlp",
          fix: "sudo dnf install yt-dlp",
        };
        emitState({ helper: depsHelper });

        copyCommand.click();
        await Promise.resolve();
        await Promise.resolve();
        assert.equal(copyCommand.textContent, "Copied");
        assert.equal(timers.length, 1);
        const firstCopyTimer = timers[0];
        assert.equal(firstCopyTimer.cleared, false);

        // Re-rendering with the same helper.fix preserves active Copied feedback and timer.
        emitState({ helper: { ...depsHelper, fix: "  sudo dnf install yt-dlp  " } });
        assert.equal(copyCommand.textContent, "Copied");
        assert.equal(firstCopyTimer.cleared, false);

        // Switching to connecting resets the copy button and clears its timer.
        emitState({ helper: { status: "connecting", message: null, fix: null } });
        assert.equal(banner.className, "banner connecting");
        assert.equal(firstCopyTimer.cleared, true);
        assert.equal(copyCommand.textContent, "Copy command");

        // Trigger Copied again on deps, then exhaust port reconnects to enter disconnected state.
        emitState({ helper: depsHelper });
        copyCommand.click();
        await Promise.resolve();
        await Promise.resolve();
        assert.equal(copyCommand.textContent, "Copied");
        const secondCopyTimer = timers[timers.length - 1];
        assert.equal(secondCopyTimer.cleared, false);

        setConnectBehavior(() => {
          throw new Error("Service worker unavailable");
        });
        disconnectPort(ports[0]);
        for (let i = 0; i < 10; i++) {
          const reconnectTimer = timers[timers.length - 1];
          reconnectTimer.fn();
        }

        assert.equal(banner.hidden, false);
        assert.equal(banner.className, "banner");
        assert.equal(banner.querySelector(".banner-message").textContent, PORT_DISCONNECTED_MESSAGE);
        assert.equal(secondCopyTimer.cleared, true);
        assert.equal(copyCommand.textContent, "Copy command");
      },
    );
  } finally {
    win.dispatch("pagehide");
  }
});

test("long card error renders Show details toggle, expands inline, persists across progress ticks, and preserves focus", async () => {
  const { doc, list, emitState } = await mountPopup();
  const longError = "ffmpeg exited with status 1: No space left on device while writing to /home/fran/Descargas/Large Direct MP4 Recording (1080p60 Master Archive Copy).mp4 after downloading 412 fragments from remote origin server without retry budget remaining.";
  assert.ok(longError.length >= 220);

  const active = makeDownload("d-active", { percent: 15, speed: 2_000_000 });
  const failed = makeDownload("d-fail", { state: "error", error: longError });
  const shortFailed = makeDownload("d-short", { state: "error", error: "Network failed" });

  emitState({ downloads: [active, failed, shortFailed] });

  const [, failedCard, shortCard] = getCards(list);
  const toggleBtn = failedCard.querySelector("button.error-toggle");
  const errorEl = failedCard.querySelector(".error");
  const shortToggle = shortCard.querySelector("button.error-toggle");

  assert.equal(toggleBtn.hidden, false);
  assert.equal(toggleBtn.textContent, "Show details");
  assert.equal(toggleBtn.getAttribute("aria-expanded"), "false");
  assert.equal(toggleBtn.getAttribute("aria-controls"), errorEl.id);
  assert.equal(errorEl.hasClass("expanded"), false);
  assert.equal(shortToggle.hidden, true);

  // Expand inline while focused
  toggleBtn.focus();
  toggleBtn.click();
  assert.equal(toggleBtn.textContent, "Hide details");
  assert.equal(toggleBtn.getAttribute("aria-expanded"), "true");
  assert.equal(errorEl.hasClass("expanded"), true);
  assert.equal(doc.activeElement, toggleBtn);

  // Progress tick on another download preserves expanded state and focus
  emitState({
    downloads: [
      { ...active, percent: 62, speed: 3_100_000 },
      failed,
      shortFailed,
    ],
  });
  assert.equal(getCards(list)[1], failedCard);
  assert.equal(errorEl.hasClass("expanded"), true);
  assert.equal(toggleBtn.textContent, "Hide details");
  assert.equal(doc.activeElement, toggleBtn);

  // Re-render that rebuilds the failed card still preserves expanded state and focus on toggle
  emitState({
    downloads: [
      { ...active, percent: 62, speed: 3_100_000 },
      { ...failed, title: "Updated Failed Title" },
      shortFailed,
    ],
  });
  const rebuiltFailedCard = getCards(list)[1];
  const rebuiltToggle = rebuiltFailedCard.querySelector("button.error-toggle");
  const rebuiltError = rebuiltFailedCard.querySelector(".error");
  assert.equal(rebuiltError.hasClass("expanded"), true);
  assert.equal(rebuiltToggle.textContent, "Hide details");
  assert.equal(rebuiltToggle.getAttribute("aria-expanded"), "true");
  assert.equal(doc.activeElement, rebuiltToggle);

  // Collapse back
  rebuiltToggle.click();
  assert.equal(rebuiltError.hasClass("expanded"), false);
  assert.equal(rebuiltToggle.textContent, "Show details");
  assert.equal(rebuiltToggle.getAttribute("aria-expanded"), "false");
});

test("reveal_error renders inline on matching done card, preserves focus, and clears on next Show in folder click", async () => {
  const { doc, list, sent, liveAssertive, emitState, emitMessage } = await mountPopup();
  const done1 = makeDownload("d1", { state: "done", title: "Guitar Cover 2019", path: "/tmp/guitar.mp4" });
  const done2 = makeDownload("d2", { state: "done", title: "Other Video", path: "/tmp/other.mp4" });

  emitState({ downloads: [done1, done2] });
  const showBtn1 = getCards(list)[0].querySelector("button.reveal");
  assert.ok(showBtn1);
  assert.equal(getCards(list)[0].querySelector(".reveal-error"), null);

  showBtn1.focus();
  showBtn1.click();
  assert.deepEqual(sent.at(-1), { type: "reveal", downloadId: "d1" });

  // Background sends reveal_error for d1
  emitMessage({ type: "reveal_error", downloadId: "d1", message: "Could not open folder: File not found" });

  const err1 = getCards(list)[0].querySelector(".reveal-error");
  assert.ok(err1);
  assert.equal(err1.textContent, "Could not open folder: File not found");
  assert.equal(getCards(list)[1].querySelector(".reveal-error"), null);
  assert.equal(liveAssertive.textContent, "Guitar Cover 2019: Could not open folder: File not found");

  // Focus remains on Show in folder button after card updates
  const updatedShowBtn1 = getCards(list)[0].querySelector("button.reveal");
  assert.equal(doc.activeElement, updatedShowBtn1);

  // Clicking Show in folder again clears the previous error immediately and retries reveal
  updatedShowBtn1.click();
  assert.equal(getCards(list)[0].querySelector(".reveal-error"), null);
  assert.deepEqual(sent.at(-1), { type: "reveal", downloadId: "d1" });
});

test("popup.html defines header h1, single main landmark containing banner/list/empty, non-live region banner, and live regions", () => {
  const html = readFileSync(new URL("../popup/popup.html", import.meta.url), "utf8");

  const h1Matches = html.match(/<h1\b[^>]*>[\s\S]*?<\/h1>/gi) || [];
  assert.equal(h1Matches.length, 1);

  const headerMatch = html.match(/<header\b[^>]*>([\s\S]*?)<\/header>/i);
  assert.ok(headerMatch);
  assert.match(headerMatch[1], /<h1\b[^>]*>Koma<\/h1>/i);

  const mainMatches = html.match(/<main\b[^>]*>[\s\S]*?<\/main>/gi) || [];
  assert.equal(mainMatches.length, 1);
  const mainBody = mainMatches[0];
  assert.match(mainBody, /id="banner"/);
  assert.match(mainBody, /<div\b[^>]*id="list"[^>]*class="sections"[^>]*>/i);
  assert.doesNotMatch(mainBody, /<ul\b[^>]*id="list"/i);
  assert.match(mainBody, /id="empty"/);

  const emptySection = mainBody.match(/<section\b[^>]*id="empty"[^>]*>([\s\S]*?)<\/section>/i);
  assert.ok(emptySection);
  assert.match(
    emptySection[1],
    /<p\b[^>]*class="empty-hint"[^>]*>Play a video on this page or open a supported video site\.<\/p>/i,
  );

  const bannerTag = mainBody.match(/<section\b[^>]*id="banner"[^>]*>/i);
  assert.ok(bannerTag);
  assert.match(bannerTag[0], /\brole="region"/);
  assert.match(bannerTag[0], /\baria-label="Helper status"/);
  assert.doesNotMatch(bannerTag[0], /\brole="alert"/);
  assert.doesNotMatch(bannerTag[0], /\baria-live=/i);

  const livePoliteTag = mainBody.match(/<div\b[^>]*id="live-polite"[^>]*>/i);
  assert.ok(livePoliteTag);
  assert.match(livePoliteTag[0], /\brole="status"/);
  assert.match(livePoliteTag[0], /\baria-live="polite"/);

  const liveAssertiveTag = mainBody.match(/<div\b[^>]*id="live-assertive"[^>]*>/i);
  assert.ok(liveAssertiveTag);
  assert.match(liveAssertiveTag[0], /\brole="alert"/);
  assert.match(liveAssertiveTag[0], /\baria-live="assertive"/);
});

test("card buttons and quality menus expose contextual accessible names unique per video title", async () => {
  const { list, emitState } = await mountPopup();

  function resolveAccessibleName(cardEl, btn) {
    const ariaLabel = btn.getAttribute("aria-label");
    if (ariaLabel) return ariaLabel.trim();
    const labelledBy = btn.getAttribute("aria-labelledby");
    if (labelledBy) {
      const byId = new Map();
      const collect = (node) => {
        if (node.id) byId.set(node.id, node);
        for (const child of node.children) collect(child);
      };
      collect(cardEl);
      return labelledBy
        .split(/\s+/)
        .map((id) => byId.get(id)?.textContent ?? "")
        .join(" ")
        .trim();
    }
    return btn.textContent.trim();
  }

  emitState({
    downloads: [
      makeDownload("dl-active", { title: "Ocean Documentary", state: "downloading", percent: 35 }),
      makeDownload("dl-done", { title: "Alpine Skiing", state: "done", path: "/tmp/alpine.mp4" }),
      makeDownload("dl-err", { title: "City Walk", state: "error", error: "Network failed" }),
    ],
    items: [
      makeItem("item-ready-1", { title: "Jazz Quartet Live" }),
      makeItem("item-ready-2", { title: "Desert Timelapse" }),
      makeItem("item-fail", { title: "Broken Clip", status: "failed", error: "HTTP 403", info: null }),
    ],
  });

  const buttonNames = [];
  for (const cardEl of getCards(list)) {
    const buttons = Array.from(cardEl.querySelectorAll("button")).filter((b) => b.getAttribute("role") !== "menuitem");
    for (const btn of buttons) {
      const name = resolveAccessibleName(cardEl, btn);
      assert.ok(name.length > 0, "Expected non-empty accessible name");
      buttonNames.push(name);
    }
  }

  assert.equal(new Set(buttonNames).size, buttonNames.length, `Expected unique button names, got: ${JSON.stringify(buttonNames)}`);
  assert.ok(buttonNames.includes("Cancel Ocean Documentary"));
  assert.ok(buttonNames.includes("Show in folder Alpine Skiing"));
  assert.ok(buttonNames.includes("Dismiss Alpine Skiing"));
  assert.ok(buttonNames.includes("Retry City Walk"));
  assert.ok(buttonNames.includes("Dismiss City Walk"));
  assert.ok(buttonNames.includes("Download Jazz Quartet Live"));
  assert.ok(buttonNames.includes("Other qualities for Jazz Quartet Live"));
  assert.ok(buttonNames.includes("Download Desert Timelapse"));
  assert.ok(buttonNames.includes("Other qualities for Desert Timelapse"));
  assert.ok(buttonNames.includes("Retry Broken Clip"));

  // Quality menus carry contextual aria-label including the video title.
  const cards = getCards(list);
  const menu1 = cards[1].querySelector(".menu");
  const menu2 = cards[2].querySelector(".menu");
  assert.equal(menu1.getAttribute("aria-label"), "Other qualities for Jazz Quartet Live");
  assert.equal(menu2.getAttribute("aria-label"), "Other qualities for Desert Timelapse");

  // Updating title updates menu aria-label on rebuild, and empty title falls back cleanly.
  emitState({
    items: [
      makeItem("item-ready-1", { title: "Jazz Quartet Encore" }),
      makeItem("item-untitled", { title: "", url: "" }),
    ],
  });
  const updatedCards = getCards(list);
  assert.equal(updatedCards[0].querySelector(".menu").getAttribute("aria-label"), "Other qualities for Jazz Quartet Encore");
  assert.equal(updatedCards[1].querySelector(".menu").getAttribute("aria-label"), "Other qualities");
});

test("progress ticks cause zero menu DOM writes, zero menuitem queries, and zero JSON.stringify calls", async () => {
  const { list, counts, resetCounts, emitState } = await mountPopup();

  const d1 = makeDownload("d1", { percent: 10, speed: 1_500_000 });
  const items = [makeItem("v1"), makeItem("v2"), makeItem("v3")];
  emitState({ downloads: [d1], items });

  const itemCards = getCards(list).slice(1);
  assert.equal(itemCards.length, 3);

  // Open menu on the second item so both open and closed menus are covered.
  const openCaret = itemCards[1].querySelector("button.caret");
  openCaret.click();
  assert.equal(itemCards[1].querySelector(".menu").hidden, false);

  const menuSnapshots = itemCards.map((cardEl) => {
    const caret = cardEl.querySelector("button.caret");
    const menu = cardEl.querySelector(".menu");
    const menuitems = Array.from(menu.querySelectorAll('[role="menuitem"]'));
    return {
      caret,
      caretWrites: caret.writeCounts.setAttribute,
      menuitems,
      itemWrites: menuitems.map((m) => m.writeCounts.setAttribute),
    };
  });

  resetCounts();
  let stringifyCalls = 0;
  const origStringify = JSON.stringify;
  JSON.stringify = (...args) => {
    stringifyCalls++;
    return origStringify(...args);
  };

  try {
    for (let tick = 1; tick <= 10; tick++) {
      // structuredClone mirrors Chrome port.onMessage creating fresh object references each tick.
      const cloned = structuredClone({
        downloads: [{ ...d1, percent: 10 + tick * 5, speed: 1_500_000 + tick * 100_000 }],
        items,
      });
      emitState(cloned);
    }
  } finally {
    JSON.stringify = origStringify;
  }

  assert.equal(counts.createElement, 0);
  assert.equal(counts.replaceWith, 0);
  assert.equal(counts.menuitemQueries, 0);
  assert.equal(stringifyCalls, 0);
  for (const snap of menuSnapshots) {
    assert.equal(snap.caret.writeCounts.setAttribute, snap.caretWrites);
    assert.deepEqual(snap.menuitems.map((m) => m.writeCounts.setAttribute), snap.itemWrites);
  }
  assert.equal(itemCards[1].querySelector(".menu").hidden, false);
});

test("item card rebuilds when item.info.heights changes and skips rebuild for equal cloned info", async () => {
  const { list, counts, resetCounts, emitState } = await mountPopup();

  const baseItem = makeItem("v1", {
    info: { duration: 95, live: false, drm: false, heights: [1080, 720, 480] },
  });
  emitState({ items: [baseItem] });
  const initialCard = getCards(list)[0];
  assert.deepEqual(
    Array.from(initialCard.querySelectorAll('[role="menuitem"]')).map((m) => m.textContent),
    ["1080p", "720p", "480p"],
  );

  // Equal structured-cloned info does not rebuild.
  resetCounts();
  emitState({ items: [structuredClone(baseItem)] });
  assert.equal(getCards(list)[0], initialCard);
  assert.equal(counts.createElement, 0);
  assert.equal(counts.replaceWith, 0);

  // Changing an element in item.info.heights rebuilds the card and updates menu items.
  emitState({
    items: [makeItem("v1", {
      info: { duration: 95, live: false, drm: false, heights: [1080, 720, 360] },
    })],
  });
  const rebuiltCard1 = getCards(list)[0];
  assert.notEqual(rebuiltCard1, initialCard);
  assert.deepEqual(
    Array.from(rebuiltCard1.querySelectorAll('[role="menuitem"]')).map((m) => m.textContent),
    ["1080p", "720p", "360p"],
  );

  // Shrinking heights to a single quality rebuilds and removes the quality menu caret.
  emitState({
    items: [makeItem("v1", {
      info: { duration: 95, live: false, drm: false, heights: [1080] },
    })],
  });
  const rebuiltCard2 = getCards(list)[0];
  assert.notEqual(rebuiltCard2, rebuiltCard1);
  assert.equal(rebuiltCard2.querySelector("button.caret"), null);
  assert.equal(rebuiltCard2.querySelector(".menu"), null);
});

test("mutating item.info.heights in place still triggers a card rebuild", async () => {
  const { list, emitState } = await mountPopup();

  const item = makeItem("v1", {
    info: { duration: 95, live: false, drm: false, heights: [1080, 720, 480] },
  });
  emitState({ items: [item] });
  const initialCard = getCards(list)[0];
  assert.deepEqual(
    Array.from(initialCard.querySelectorAll('[role="menuitem"]')).map((m) => m.textContent),
    ["1080p", "720p", "480p"],
  );

  // Mutate heights in place without replacing item or item.info references.
  item.info.heights[2] = 360;
  emitState({ items: [item] });
  const rebuiltCard1 = getCards(list)[0];
  assert.notEqual(rebuiltCard1, initialCard);
  assert.deepEqual(
    Array.from(rebuiltCard1.querySelectorAll('[role="menuitem"]')).map((m) => m.textContent),
    ["1080p", "720p", "360p"],
  );

  // Mutate heights length in place (push a new quality).
  item.info.heights.push(240);
  emitState({ items: [item] });
  const rebuiltCard2 = getCards(list)[0];
  assert.notEqual(rebuiltCard2, rebuiltCard1);
  assert.deepEqual(
    Array.from(rebuiltCard2.querySelectorAll('[role="menuitem"]')).map((m) => m.textContent),
    ["1080p", "720p", "360p", "240p"],
  );
});

test("helper connecting, missing, deps, and recovery disable/re-enable helper-dependent actions while keeping local controls active", async () => {
  const { list, sent, copyCommand, reconnect, livePolite, liveAssertive, emitState } = await mountPopup();
  const longError = "ffmpeg exited with status 1: No space left on device while writing to /home/fran/Descargas/Large Direct MP4 Recording (1080p60 Master Archive Copy).mp4 after downloading 412 fragments from remote origin server without retry budget remaining.";

  const activeDl = makeDownload("d-active", { state: "downloading", percent: 40 });
  const mergingDl = makeDownload("d-merge", { state: "merging" });
  const tabItem = makeItem("item-ready");
  const failedItem = makeItem("item-fail", { status: "failed", error: "HTTP 403", info: null });
  const doneDl = makeDownload("d-done", { state: "done", path: "/tmp/done.mp4" });
  const errDl = makeDownload("d-err", { state: "error", error: longError });

  const fixture = {
    downloads: [activeDl, mergingDl, doneDl, errDl],
    items: [tabItem, failedItem],
  };

  function getControls() {
    const cards = getCards(list);
    const [activeCard, mergingCard, readyCard, failedItemCard, doneCard, errDlCard] = cards;
    const recentHeader = getSections(list)[2].querySelector(".section-header");
    return {
      cancelActive: activeCard.querySelector("button.danger"),
      cancelMerging: mergingCard.querySelector("button.danger"),
      downloadBtn: readyCard.querySelector("button.primary"),
      caretBtn: readyCard.querySelector("button.caret"),
      retryItemBtn: failedItemCard.querySelector("button.secondary"),
      showBtn: doneCard.querySelector("button.reveal"),
      dismissDoneBtn: doneCard.querySelector("button.dismiss"),
      retryDlBtn: errDlCard.querySelector("button.secondary"),
      showDetailsBtn: errDlCard.querySelector("button.error-toggle"),
      dismissErrBtn: errDlCard.querySelector("button.dismiss"),
      clearFinishedBtn: recentHeader.querySelector(".section-action"),
    };
  }

  // 1. connecting -> polite live region only, assertive stays empty, helper-dependent buttons disabled with connecting tooltip
  emitState({
    helper: { status: "connecting", message: null, fix: null },
    ...fixture,
  });
  assert.equal(livePolite.textContent, "Connecting to helper…");
  assert.equal(liveAssertive.textContent, "");

  let c = getControls();
  for (const btn of [c.cancelActive, c.cancelMerging, c.downloadBtn, c.caretBtn, c.retryItemBtn, c.showBtn, c.retryDlBtn]) {
    assert.equal(btn.getAttribute("disabled"), "");
    assert.equal(btn.getAttribute("title"), "Connecting to helper…");
  }
  const sentBefore = sent.length;
  for (const btn of [c.cancelActive, c.cancelMerging, c.downloadBtn, c.caretBtn, c.retryItemBtn, c.showBtn, c.retryDlBtn]) {
    btn.click();
  }
  assert.equal(sent.length, sentBefore);

  // Local controls remain enabled
  assert.equal(c.dismissDoneBtn.getAttribute("disabled"), null);
  assert.equal(c.dismissErrBtn.getAttribute("disabled"), null);
  assert.equal(c.showDetailsBtn.getAttribute("disabled"), null);
  assert.equal(c.clearFinishedBtn.getAttribute("disabled"), null);

  // 2. missing -> assertive live region receives helper error, tooltips update to "Helper unavailable"
  emitState({
    helper: {
      status: "missing",
      message: "The helper isn't installed or didn't start (not found).",
      fix: "./install.sh",
    },
    ...fixture,
  });
  assert.match(liveAssertive.textContent, /The helper isn't installed or didn't start/);

  c = getControls();
  for (const btn of [c.cancelActive, c.cancelMerging, c.downloadBtn, c.caretBtn, c.retryItemBtn, c.showBtn, c.retryDlBtn]) {
    assert.equal(btn.getAttribute("disabled"), "");
    assert.equal(btn.getAttribute("title"), "Helper unavailable");
  }

  // Local controls work during outage: Show details, Dismiss, Clear finished, Try again, Copy command
  c.showDetailsBtn.click();
  assert.equal(c.showDetailsBtn.textContent, "Hide details");
  c.showDetailsBtn.click();
  assert.equal(c.showDetailsBtn.textContent, "Show details");

  c.dismissDoneBtn.click();
  assert.deepEqual(sent.at(-1), { type: "dismiss", downloadId: "d-done" });
  c.clearFinishedBtn.click();
  assert.deepEqual(sent.at(-1), { type: "clearFinished" });
  assert.equal(copyCommand.getAttribute("disabled"), null);
  assert.equal(reconnect.getAttribute("disabled"), null);
  reconnect.click();
  assert.deepEqual(sent.at(-1), { type: "reconnect" });

  // 3. deps -> assertive live region receives deps error, helper-dependent buttons stay disabled
  emitState({
    helper: {
      status: "deps",
      message: "Missing: yt-dlp",
      fix: "sudo dnf install yt-dlp",
    },
    ...fixture,
  });
  assert.equal(liveAssertive.textContent, "Missing: yt-dlp. Install with: sudo dnf install yt-dlp");
  c = getControls();
  assert.equal(c.downloadBtn.getAttribute("disabled"), "");
  assert.equal(c.showBtn.getAttribute("disabled"), "");

  // 4. recovery to ok -> all helper-dependent buttons re-enable, polite recovery is announced, and assertive stays unchanged
  emitState({
    helper: { status: "ok", message: null, fix: null },
    ...fixture,
  });
  assert.equal(livePolite.textContent, "Helper connected.");
  assert.equal(liveAssertive.textContent, "Missing: yt-dlp. Install with: sudo dnf install yt-dlp");
  c = getControls();
  for (const btn of [c.cancelActive, c.cancelMerging, c.downloadBtn, c.caretBtn, c.retryItemBtn, c.showBtn, c.retryDlBtn]) {
    assert.equal(btn.getAttribute("disabled"), null);
  }
  assert.equal(c.caretBtn.getAttribute("title"), "Other qualities");
  assert.equal(c.showBtn.getAttribute("title"), "/tmp/done.mp4");

  c.showBtn.click();
  assert.deepEqual(sent.at(-1), { type: "reveal", downloadId: "d-done" });
  c.downloadBtn.click();
  assert.deepEqual(sent.at(-1), { type: "download", tabId: 7, key: "item-ready", height: null });
});

test("helper disconnect closes open quality menu, disables Download and caret, and restores focus cleanly", async () => {
  const { doc, list, copyCommand, emitState } = await mountPopup();
  const item = makeItem("multi-1");

  // 1. Only a tab item is present: open quality menu and focus a menuitem.
  emitState({ helper: { status: "ok" }, items: [item] });
  const caret = getCards(list)[0].querySelector("button.caret");
  const menu = getCards(list)[0].querySelector(".menu");
  caret.click();
  assert.equal(menu.hidden, false);
  const firstMenuItem = menu.querySelectorAll('[role="menuitem"]')[0];
  firstMenuItem.focus();
  assert.equal(doc.activeElement, firstMenuItem);

  // Helper disconnects -> menu closes, Download and caret disable, focus falls back to the first visible banner control.
  emitState({
    helper: { status: "missing", message: "Helper disconnected.", fix: "./install.sh" },
    items: [item],
  });
  const disabledCard = getCards(list)[0];
  const disabledDownload = disabledCard.querySelector("button.primary");
  const disabledCaret = disabledCard.querySelector("button.caret");
  const closedMenu = disabledCard.querySelector(".menu");
  assert.equal(disabledDownload.getAttribute("disabled"), "");
  assert.equal(disabledCaret.getAttribute("disabled"), "");
  assert.equal(closedMenu.hidden, true);
  assert.equal(disabledCaret.getAttribute("aria-expanded"), "false");
  assert.equal(doc.activeElement, copyCommand);

  // Clicking disabled caret does not re-open menu.
  disabledCaret.click();
  assert.equal(closedMenu.hidden, true);

  // 2. When another card has an enabled local button (e.g. Dismiss), focus moves to that valid control.
  const doneDl = makeDownload("d-done", { state: "done", path: "/tmp/done.mp4" });
  emitState({ helper: { status: "ok" }, items: [item], downloads: [doneDl] });
  const caret2 = getCards(list)[0].querySelector("button.caret");
  caret2.click();
  const menuItem2 = getCards(list)[0].querySelectorAll('[role="menuitem"]')[0];
  menuItem2.focus();

  emitState({
    helper: { status: "connecting", message: null, fix: null },
    items: [item],
    downloads: [doneDl],
  });
  assert.equal(getCards(list)[0].querySelector(".menu").hidden, true);
  const dismissBtn = getCards(list)[1].querySelector("button.dismiss");
  assert.equal(doc.activeElement, dismissBtn);
});

test("downloading to merging keeps focus on Cancel button and updates #live-polite", async () => {
  const { doc, list, livePolite, emitState } = await mountPopup();

  emitState({
    downloads: [makeDownload("dl-merge", { title: "Ocean Documentary", state: "downloading", percent: 85 })],
  });
  const downloadingCard = getCards(list)[0];
  const cancelBefore = downloadingCard.querySelector("button.danger");
  assert.ok(cancelBefore?.id);
  cancelBefore.focus();
  assert.equal(doc.activeElement, cancelBefore);

  emitState({
    downloads: [makeDownload("dl-merge", { title: "Ocean Documentary", state: "merging", percent: 100 })],
  });
  const mergingCard = getCards(list)[0];
  assert.notEqual(mergingCard, downloadingCard);
  const cancelAfter = mergingCard.querySelector("button.danger");
  assert.ok(cancelAfter);
  assert.notEqual(cancelAfter, cancelBefore);
  assert.equal(cancelAfter.id, cancelBefore.id);
  assert.equal(doc.activeElement, cancelAfter);
  assert.equal(livePolite.textContent, "Ocean Documentary: Merging…");
});

test("downloading to merging transition retains focus on Cancel button and fires live announcements", async () => {
  const { doc, list, livePolite, emitState } = await mountPopup();

  emitState({
    downloads: [makeDownload("d1", { title: "Ocean Documentary", state: "downloading", percent: 80 })],
  });
  const cancelBefore = getCards(list)[0].querySelector("button.danger");
  cancelBefore.focus();
  assert.equal(doc.activeElement, cancelBefore);

  // NodeList mock ensures restoreFocusAfterRender does not call Array.prototype.find on querySelectorAll().
  emitState({
    downloads: [makeDownload("d1", { title: "Ocean Documentary", state: "merging" })],
  });
  const cancelAfter = getCards(list)[0].querySelector("button.danger");
  assert.notEqual(cancelAfter, cancelBefore);
  assert.equal(doc.activeElement, cancelAfter);

  // Subsequent completion still diffs against updated prevState and announces politely.
  emitState({
    downloads: [makeDownload("d1", { title: "Ocean Documentary", state: "done", path: "/tmp/ocean.mp4" })],
  });
  const showBtn = getCards(list)[0].querySelector("button.reveal");
  assert.equal(doc.activeElement, showBtn);
  assert.match(livePolite.textContent, /Ocean Documentary/);
});

test("clearFinished moving list to empty state focuses #empty instead of hidden #list", async () => {
  const { doc, list, empty, sent, emitState } = await mountPopup();

  emitState({
    downloads: [makeDownload("d-done", { state: "done", path: "/tmp/done.mp4" })],
  });
  assert.equal(empty.getAttribute("tabindex"), "-1");
  const clearBtn = list.children[0].querySelector(".section-action");
  assert.ok(clearBtn);
  clearBtn.focus();
  clearBtn.click();
  assert.deepEqual(sent.at(-1), { type: "clearFinished" });

  emitState({ downloads: [], items: [] });
  assert.equal(list.hidden, true);
  assert.equal(empty.hidden, false);
  assert.equal(doc.activeElement, empty);
});

test("banner focus stays on visible button, moves to #banner during connecting, and relocates when banner hides", async () => {
  const { doc, list, empty, banner, reconnect, copyCommand, emitState } = await mountPopup();
  assert.equal(banner.getAttribute("tabindex"), "-1");

  // 1. Focus on #reconnect stays on #reconnect when banner remains visible with actions.
  emitState({
    helper: { status: "missing", message: "Helper missing", fix: "./install.sh" },
  });
  reconnect.focus();
  assert.equal(doc.activeElement, reconnect);

  emitState({
    helper: { status: "deps", message: "Missing: yt-dlp", fix: "sudo dnf install yt-dlp" },
  });
  assert.equal(doc.activeElement, reconnect);

  // 2. Transition to connecting hides .banner-actions -> focus moves to #banner.
  emitState({
    helper: { status: "connecting", message: null, fix: null },
  });
  assert.equal(banner.hidden, false);
  assert.equal(doc.activeElement, banner);

  // 3. Banner hides with cards present -> focus moves to first focusable card button.
  emitState({
    helper: { status: "ok", message: null, fix: null },
    items: [makeItem("v1")],
  });
  assert.equal(banner.hidden, true);
  assert.equal(doc.activeElement, getCards(list)[0].querySelector("button.primary"));

  // 4. Banner hides with no cards -> focus moves from banner button to #empty.
  emitState({
    helper: { status: "missing", message: "Helper missing", fix: "./install.sh" },
    items: [],
  });
  copyCommand.focus();
  assert.equal(doc.activeElement, copyCommand);

  emitState({
    helper: { status: "ok", message: null, fix: null },
    items: [],
  });
  assert.equal(banner.hidden, true);
  assert.equal(list.hidden, true);
  assert.equal(empty.hidden, false);
  assert.equal(doc.activeElement, empty);
});

test("non-empty list with only non-focusable cards falls back to visible #list and background updates do not steal external focus", async () => {
  const { doc, list, empty, emitState } = await mountPopup();

  // Focus a card button, then replace list with a single DRM card (list stays visible, no buttons).
  emitState({ items: [makeItem("ready-1")] });
  const downloadBtn = getCards(list)[0].querySelector("button.primary");
  downloadBtn.focus();
  assert.equal(doc.activeElement, downloadBtn);

  emitState({
    items: [makeItem("drm-1", { info: { duration: 95, live: false, drm: true, heights: [1080] } })],
  });
  assert.equal(list.hidden, false);
  assert.equal(empty.hidden, true);
  assert.equal(doc.activeElement, list);

  // External focus outside #list and #banner is preserved across background state updates.
  const externalNode = doc.createElement("button");
  externalNode.focus();
  assert.equal(doc.activeElement, externalNode);

  emitState({ items: [makeItem("ready-2")] });
  assert.equal(doc.activeElement, externalNode);
});

test("download cards render inline resolution tags beside source tags across all states and rebuild when height changes", async () => {
  const { list, emitState } = await mountPopup();

  const dlActive = makeDownload("d-active", { state: "downloading", height: 1080, percent: 45 });
  const dlMerging = makeDownload("d-merge", { state: "merging", height: 720 });
  const dlDone = makeDownload("d-done", { state: "done", height: null, path: "/tmp/best.mp4" });
  const dlLegacyError = makeDownload("d-err", { state: "error", error: "Connection reset" });
  delete dlLegacyError.height;
  const tabItem = makeItem("tab-item");

  emitState({
    downloads: [dlActive, dlMerging, dlDone, dlLegacyError],
    items: [tabItem],
  });

  const cards = getCards(list);
  assert.equal(cards.length, 5);

  const checkDownloadTags = (cardEl, expectedSource, expectedQuality) => {
    const titleChildren = cardEl.querySelector("h3.title").children;
    assert.equal(titleChildren[0].hasClass("tag"), true);
    assert.equal(titleChildren[0].textContent, expectedSource);
    assert.equal(titleChildren[1].hasClass("tag"), true);
    assert.equal(titleChildren[1].hasClass("quality-tag"), true);
    assert.equal(titleChildren[1].textContent, expectedQuality);
  };

  checkDownloadTags(cards[0], "YouTube", "1080p");
  checkDownloadTags(cards[1], "YouTube", "720p");
  // Tab item card does not render a resolution tag in the title line.
  assert.equal(cards[2].querySelector(".quality-tag"), null);
  checkDownloadTags(cards[3], "YouTube", "Best");
  checkDownloadTags(cards[4], "YouTube", "Best");

  // Changing height on a download triggers a rebuild and updates the resolution tag.
  const activeCardBefore = cards[0];
  emitState({
    downloads: [{ ...dlActive, height: 480 }, dlMerging, dlDone, dlLegacyError],
    items: [tabItem],
  });
  const activeCardAfter = getCards(list)[0];
  assert.notEqual(activeCardAfter, activeCardBefore);
  checkDownloadTags(activeCardAfter, "YouTube", "480p");
});

test("completed cards render Saved beside Show in folder, swap to reveal_error, and restore Saved on retry", async () => {
  const { list, emitState, emitMessage } = await mountPopup();
  const doneDl = makeDownload("d-done", { state: "done", height: 720, path: "/tmp/keynote.mp4" });
  const errDl = makeDownload("d-err", { state: "error", height: 1080, error: "Connection reset" });

  emitState({ downloads: [doneDl, errDl] });

  const [doneCard, errCard] = getCards(list);

  const savedEl = doneCard.querySelector(".status-saved");
  assert.ok(savedEl);
  assert.equal(savedEl.textContent, "Saved");
  assert.equal(doneCard.querySelector(".reveal-error"), null);

  // Saved appears before Show in folder in .actions
  const actionChildren = doneCard.querySelector(".actions").children;
  assert.equal(actionChildren[0], savedEl);
  assert.equal(actionChildren[1].textContent, "Show in folder");

  // Failed cards do not show Saved
  assert.equal(errCard.querySelector(".status-saved"), null);

  // reveal_error replaces Saved until Show in folder is clicked again
  emitMessage({ type: "reveal_error", downloadId: "d-done", message: "File not found" });
  const updatedDoneCard = getCards(list)[0];
  assert.equal(updatedDoneCard.querySelector(".status-saved"), null);
  assert.equal(updatedDoneCard.querySelector(".reveal-error").textContent, "File not found");

  updatedDoneCard.querySelector("button.reveal").click();
  const restoredDoneCard = getCards(list)[0];
  assert.equal(restoredDoneCard.querySelector(".reveal-error"), null);
  assert.equal(restoredDoneCard.querySelector(".status-saved").textContent, "Saved");
});

test("cancelling download renders inert Cancelling… danger button, keeps focus on it, and announces cancellation", async () => {
  const { doc, list, sent, livePolite, emitState, emitMessage } = await mountPopup();
  const activeDl = makeDownload("d1", {
    state: "downloading",
    title: "Keynote Stream",
    percent: 52,
    speed: 3_200_000,
  });
  const item = makeItem("https://example.com/other", { title: "Second Video" });

  emitState({ downloads: [activeDl], items: [item] });

  const activeCard = getCards(list)[0];
  const cancelBtn = activeCard.querySelector("button.danger");
  assert.ok(cancelBtn);
  assert.equal(cancelBtn.textContent, "Cancel");
  assert.equal(cancelBtn.getAttribute("disabled"), null);
  cancelBtn.focus();
  assert.equal(doc.activeElement, cancelBtn);

  // Transition to cancelling state
  emitState({
    downloads: [{ ...activeDl, state: "cancelling", cancellingFrom: "downloading" }],
    items: [item],
  });

  const cancellingCard = getCards(list)[0];
  const cancellingBtn = cancellingCard.querySelector("button.danger");
  assert.ok(cancellingBtn);
  assert.equal(cancellingBtn.textContent, "Cancelling…");
  assert.equal(cancellingBtn.getAttribute("disabled"), null);
  assert.equal(cancellingBtn.getAttribute("aria-disabled"), "true");
  assert.equal(cancellingCard.querySelector(".pct").textContent, "52%");
  assert.equal(cancellingCard.querySelector(".bar").className, "bar");
  assert.equal(cancellingCard.querySelector(".speed"), null);
  assert.equal(livePolite.textContent, "Keynote Stream: Cancelling…");

  // Focus stays on the inert Cancelling… button instead of jumping to another card's control,
  // and activating it again sends nothing.
  assert.equal(doc.activeElement, cancellingBtn);
  const sentBefore = sent.length;
  cancellingBtn.click();
  assert.equal(sent.length, sentBefore);

  // Late progress delta message does not mutate a cancelling card
  emitMessage({ type: "progress", downloadId: "d1", percent: 90, speed: 9_000_000 });
  assert.equal(cancellingCard.querySelector(".pct").textContent, "52%");

  // Removing the cancelling download announces Download cancelled politely
  emitState({ downloads: [], items: [item] });
  assert.equal(livePolite.textContent, "Keynote Stream: Download cancelled");
});

test("cancelling a merging download shows an indeterminate Cancelling… bar, omits speed, and keeps focus", async () => {
  const { doc, list, sent, livePolite, emitState } = await mountPopup();
  const mergingDl = makeDownload("d-merge", {
    state: "merging",
    title: "Ocean Documentary",
    percent: 100,
    speed: 4_500_000,
  });
  const item = makeItem("https://example.com/other", { title: "Second Video" });

  emitState({ downloads: [mergingDl], items: [item] });

  const mergingCard = getCards(list)[0];
  const cancelBtn = mergingCard.querySelector("button.danger");
  assert.ok(cancelBtn);
  assert.equal(cancelBtn.textContent, "Cancel");
  assert.equal(mergingCard.querySelector(".bar").className, "bar indeterminate");
  assert.equal(mergingCard.querySelector(".bar").getAttribute("aria-valuetext"), "Merging");
  assert.equal(mergingCard.querySelector(".pct").textContent, "Merging…");
  cancelBtn.focus();
  assert.equal(doc.activeElement, cancelBtn);

  // Transition from merging to cancelling
  emitState({
    downloads: [{ ...mergingDl, state: "cancelling", cancellingFrom: "merging" }],
    items: [item],
  });

  const cancellingCard = getCards(list)[0];
  const cancellingBtn = cancellingCard.querySelector("button.danger");
  const bar = cancellingCard.querySelector(".bar");
  assert.ok(cancellingBtn);
  assert.equal(cancellingBtn.textContent, "Cancelling…");
  assert.equal(cancellingBtn.getAttribute("disabled"), null);
  assert.equal(cancellingBtn.getAttribute("aria-disabled"), "true");
  assert.equal(bar.className, "bar indeterminate");
  assert.equal(bar.getAttribute("aria-label"), "Cancelling Ocean Documentary");
  assert.equal(bar.getAttribute("aria-valuetext"), "Cancelling");
  assert.equal(cancellingCard.querySelector(".pct").textContent, "Cancelling…");
  assert.equal(cancellingCard.querySelector(".speed"), null);
  assert.equal(livePolite.textContent, "Ocean Documentary: Cancelling…");

  // Focus stays on the inert Cancelling… button and clicking it does not re-send cancel
  assert.equal(doc.activeElement, cancellingBtn);
  const sentBefore = sent.length;
  cancellingBtn.click();
  assert.equal(sent.length, sentBefore);

  // If cancellation fails and reverts to merging, the indeterminate bar and Cancel button return
  emitState({ downloads: [mergingDl], items: [item] });
  const revertedCard = getCards(list)[0];
  assert.equal(revertedCard.querySelector(".bar").className, "bar indeterminate");
  assert.equal(revertedCard.querySelector(".bar").getAttribute("aria-valuetext"), "Merging");
  assert.equal(revertedCard.querySelector(".pct").textContent, "Merging…");
  assert.equal(revertedCard.querySelector("button.danger").textContent, "Cancel");
});

test("cancel_error renders inline on active card, announces assertively, and clears on retry or terminal state", async () => {
  const { doc, list, sent, liveAssertive, emitState, emitMessage } = await mountPopup();
  const dl1 = makeDownload("d1", { state: "downloading", title: "Live Concert", percent: 40, speed: 2_000_000 });
  const dl2 = makeDownload("d2", { state: "merging", title: "Other Clip", percent: 100 });

  emitState({ downloads: [dl1, dl2] });

  const cancelBtn1 = getCards(list)[0].querySelector("button.danger");
  cancelBtn1.focus();
  cancelBtn1.click();
  assert.deepEqual(sent.at(-1), { type: "cancel", downloadId: "d1" });

  // Background sends cancel_error after reverting d1
  emitMessage({ type: "cancel_error", downloadId: "d1", message: "Helper disconnected" });

  const err1 = getCards(list)[0].querySelector(".cancel-error");
  assert.ok(err1);
  assert.equal(err1.textContent, "Helper disconnected");
  assert.equal(getCards(list)[1].querySelector(".cancel-error"), null);
  assert.equal(liveAssertive.textContent, "Live Concert: Helper disconnected");

  // Focus stays on the Cancel button after card re-renders with inline error
  const updatedCancelBtn1 = getCards(list)[0].querySelector("button.danger");
  assert.equal(doc.activeElement, updatedCancelBtn1);

  // Clicking Cancel again clears the inline error immediately and retries cancel
  updatedCancelBtn1.click();
  assert.equal(getCards(list)[0].querySelector(".cancel-error"), null);
  assert.deepEqual(sent.at(-1), { type: "cancel", downloadId: "d1" });

  // Also verify cancel_error clears when a download reaches a terminal state
  emitMessage({ type: "cancel_error", downloadId: "d2", message: "Process busy" });
  assert.equal(getCards(list)[1].querySelector(".cancel-error").textContent, "Process busy");
  emitState({ downloads: [dl1, { ...dl2, state: "done", path: "/tmp/other.mp4" }] });
  const doneCard = getCards(list)[1];
  assert.equal(doneCard.querySelector(".cancel-error"), null);
});

test("moving a download from Active downloads to Recent downloads updates both section lists without leaking cards", async () => {
  const { list, emitState } = await mountPopup();
  const d1 = makeDownload("d1", { state: "downloading", percent: 90 });
  const d2 = makeDownload("d2", { state: "downloading", percent: 40 });

  emitState({ downloads: [d1, d2] });
  assert.equal(getSections(list).length, 1);
  assert.equal(getSections(list)[0].querySelector("ul.card-list").children.length, 2);

  // d1 finishes and moves to Recent downloads while d2 stays in Active downloads.
  emitState({
    downloads: [
      makeDownload("d1", { state: "done", path: "/tmp/d1.mp4" }),
      d2,
    ],
  });
  const sections = getSections(list);
  assert.equal(sections.length, 2);
  assert.equal(sections[0].querySelector(".section-title").textContent, "Active downloads");
  assert.equal(sections[0].querySelector("ul.card-list").children.length, 1);
  assert.equal(sections[1].querySelector(".section-title").textContent, "Recent downloads");
  assert.equal(sections[1].querySelector("ul.card-list").children.length, 1);
  assert.equal(getCards(list).length, 2);
});

function instrumentErrorOverflowDom(doc, geometryByText) {
  const events = [];
  const origCreateElement = doc.createElement.bind(doc);

  doc.createElement = (tag) => {
    const node = origCreateElement(tag);
    let hiddenVal = node.hidden;
    let classNameVal = node.className;

    Object.defineProperty(node, "hidden", {
      configurable: true,
      get() {
        return hiddenVal;
      },
      set(value) {
        events.push({ type: "write", prop: "hidden", node });
        hiddenVal = value;
      },
    });

    Object.defineProperty(node, "className", {
      configurable: true,
      get() {
        return classNameVal;
      },
      set(value) {
        events.push({ type: "write", prop: "className", node });
        classNameVal = value;
      },
    });

    const origSetAttribute = node.setAttribute.bind(node);
    node.setAttribute = (name, value) => {
      events.push({ type: "write", prop: `attr:${name}`, node });
      return origSetAttribute(name, value);
    };

    const protoTextDesc = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(node), "textContent");
    Object.defineProperty(node, "textContent", {
      configurable: true,
      get() {
        return protoTextDesc.get.call(this);
      },
      set(value) {
        events.push({ type: "write", prop: "textContent", node });
        protoTextDesc.set.call(this, value);
      },
    });

    if (tag === "span") {
      Object.defineProperty(node, "clientHeight", {
        configurable: true,
        get() {
          const geom = geometryByText.get(node.textContent);
          if (!geom) return undefined;
          events.push({ type: "read", prop: "clientHeight", node, text: node.textContent });
          return geom.clientHeight;
        },
      });
      Object.defineProperty(node, "scrollHeight", {
        configurable: true,
        get() {
          const geom = geometryByText.get(node.textContent);
          if (!geom) return undefined;
          events.push({ type: "read", prop: "scrollHeight", node, text: node.textContent });
          return geom.scrollHeight;
        },
      });
    }

    return node;
  };

  return {
    events,
    clearEvents() {
      events.length = 0;
    },
  };
}

test("syncAllErrorOverflows completes all layout reads before any DOM writes and skips redundant writes", async () => {
  const { doc, list, emitState } = await mountPopup();
  const geometryByText = new Map([
    ["Overflow error A", { clientHeight: 32, scrollHeight: 84 }],
    ["Short error B", { clientHeight: 16, scrollHeight: 16 }],
    ["Overflow error C", { clientHeight: 32, scrollHeight: 72 }],
    ["Expanded error D", { clientHeight: 32, scrollHeight: 96 }],
  ]);
  const tracker = instrumentErrorOverflowDom(doc, geometryByText);

  // First render card D and expand it so it is already expanded before the mixed render.
  const dlD = makeDownload("d-exp", { state: "error", error: "Expanded error D" });
  emitState({ downloads: [dlD] });
  const initialToggleD = getCards(list)[0].querySelector("button.error-toggle");
  assert.equal(initialToggleD.hidden, false);
  initialToggleD.click();
  assert.equal(initialToggleD.getAttribute("aria-expanded"), "true");

  tracker.clearEvents();

  // Render mixed overflowing, non-overflowing, and already-expanded error cards together.
  const dlA = makeDownload("d-ovf-a", { state: "error", error: "Overflow error A" });
  const dlB = makeDownload("d-short-b", { state: "error", error: "Short error B" });
  const dlC = makeDownload("d-ovf-c", { state: "error", error: "Overflow error C" });
  emitState({ downloads: [dlA, dlB, dlC, dlD] });

  const firstReadIdx = tracker.events.findIndex((e) => e.type === "read");
  assert.ok(firstReadIdx >= 0, "Expected layout reads during syncAllErrorOverflows");
  const syncEvents = tracker.events.slice(firstReadIdx);

  const firstWriteAfterRead = syncEvents.findIndex((e) => e.type === "write");
  assert.ok(firstWriteAfterRead > 0, "Expected batched writes after reads");
  const readsAfterFirstWrite = syncEvents.slice(firstWriteAfterRead).filter((e) => e.type === "read");
  assert.deepEqual(readsAfterFirstWrite, [], "No layout reads should occur after DOM writes begin");

  // Expanded card D should not be measured again during phase 1.
  const measuredTexts = new Set(syncEvents.filter((e) => e.type === "read").map((e) => e.text));
  assert.deepEqual(measuredTexts, new Set(["Overflow error A", "Short error B", "Overflow error C"]));

  // Verify final DOM state across all 4 cards.
  const [cardA, cardB, cardC, cardD] = getCards(list);
  assert.equal(cardA.querySelector("button.error-toggle").hidden, false);
  assert.equal(cardA.querySelector(".actions").hasClass("has-error-details"), false);
  assert.equal(cardB.querySelector("button.error-toggle").hidden, true);
  assert.equal(cardB.querySelector(".actions").hasClass("has-error-details"), false);
  assert.equal(cardC.querySelector("button.error-toggle").hidden, false);
  assert.equal(cardC.querySelector(".actions").hasClass("has-error-details"), false);
  assert.equal(cardD.querySelector("button.error-toggle").hidden, false);
  assert.equal(cardD.querySelector("button.error-toggle").getAttribute("aria-expanded"), "true");
  assert.equal(cardD.querySelector(".error").hasClass("expanded"), true);
  assert.equal(cardD.querySelector(".actions").hasClass("has-error-details"), false);

  // Verify guarded writes: non-overflowing card B and unchanged expanded card D had zero sync writes,
  // while overflowing cards A and C only wrote hidden (no actions className write).
  const writesForCard = (cardEl) => {
    const nodes = new Set([
      cardEl.querySelector(".error"),
      cardEl.querySelector("button.error-toggle"),
      cardEl.querySelector(".actions"),
    ]);
    return syncEvents.filter((e) => e.type === "write" && nodes.has(e.node)).map((e) => e.prop);
  };
  assert.deepEqual(writesForCard(cardA), ["hidden"]);
  assert.deepEqual(writesForCard(cardB), []);
  assert.deepEqual(writesForCard(cardC), ["hidden"]);
  assert.deepEqual(writesForCard(cardD), []);
});

test("syncAllErrorOverflows batches deferred requestAnimationFrame pass for pre-layout cards and skips removed entries", async () => {
  const originalRaf = globalThis.requestAnimationFrame;
  const rafQueue = [];
  globalThis.requestAnimationFrame = (cb) => {
    rafQueue.push(cb);
    return rafQueue.length;
  };

  try {
    const { doc, list, emitState } = await mountPopup();
    const geometryByText = new Map([
      ["Deferred overflow 1", { clientHeight: 0, scrollHeight: 0 }],
      ["Deferred short 2", { clientHeight: 0, scrollHeight: 0 }],
      ["Deferred removed 3", { clientHeight: 0, scrollHeight: 0 }],
      ["Still hidden 4", { clientHeight: 0, scrollHeight: 0 }],
    ]);
    const tracker = instrumentErrorOverflowDom(doc, geometryByText);

    const dl1 = makeDownload("d-pre-1", { state: "error", error: "Deferred overflow 1" });
    const dl2 = makeDownload("d-pre-2", { state: "error", error: "Deferred short 2" });
    const dl3 = makeDownload("d-pre-3", { state: "error", error: "Deferred removed 3" });
    const dl4 = makeDownload("d-pre-4", { state: "error", error: "Still hidden 4" });

    emitState({ downloads: [dl1, dl2, dl3, dl4] });

    // Pre-layout pass should schedule exactly one requestAnimationFrame and leave toggles hidden.
    assert.equal(rafQueue.length, 1);
    for (const cardEl of getCards(list)) {
      assert.equal(cardEl.querySelector("button.error-toggle").hidden, true);
    }

    // Remove dl3 before the deferred callback runs; the new render also queues a rAF, so grab the first callback.
    emitState({ downloads: [dl1, dl2, dl4] });
    const deferredPass = rafQueue.shift();

    // Simulate layout completing for dl1 and dl2 while dl4 stays at clientHeight === 0.
    geometryByText.set("Deferred overflow 1", { clientHeight: 32, scrollHeight: 80 });
    geometryByText.set("Deferred short 2", { clientHeight: 16, scrollHeight: 16 });
    const rafCountBefore = rafQueue.length;

    tracker.clearEvents();
    deferredPass();

    // All reads in the deferred pass must precede all writes.
    const firstWriteIdx = tracker.events.findIndex((e) => e.type === "write");
    assert.ok(firstWriteIdx > 0, "Expected reads followed by writes in deferred rAF pass");
    const readsAfterWrite = tracker.events.slice(firstWriteIdx).filter((e) => e.type === "read");
    assert.deepEqual(readsAfterWrite, [], "No layout reads should occur after DOM writes in deferred pass");

    // Removed card dl3 should not be measured.
    const measuredTexts = new Set(tracker.events.filter((e) => e.type === "read").map((e) => e.text));
    assert.equal(measuredTexts.has("Deferred removed 3"), false);
    assert.deepEqual(measuredTexts, new Set(["Deferred overflow 1", "Deferred short 2", "Still hidden 4"]));

    // Remaining cards reflect measured overflow state, and dl4 staying at 0 does not schedule another rAF loop.
    const [card1, card2, card4] = getCards(list);
    assert.equal(card1.querySelector("button.error-toggle").hidden, false);
    assert.equal(card1.querySelector(".actions").hasClass("has-error-details"), false);
    assert.equal(card2.querySelector("button.error-toggle").hidden, true);
    assert.equal(card2.querySelector(".actions").hasClass("has-error-details"), false);
    assert.equal(card4.querySelector("button.error-toggle").hidden, true);
    assert.equal(rafQueue.length, rafCountBefore);
  } finally {
    globalThis.requestAnimationFrame = originalRaf;
  }
});

test("card rebuild preserves focus and roving tabindex on a non-first quality menuitem and keeps keyboard navigation working", async () => {
  const { doc, list, sent, emitState } = await mountPopup();

  emitState({
    items: [makeItem("multi-1", { title: "Ocean Documentary", info: { duration: 95, live: false, drm: false, heights: [1080, 720, 480] } })],
  });

  const initialCard = getCards(list)[0];
  const initialCaret = initialCard.querySelector("button.caret");
  const initialMenu = initialCard.querySelector(".menu");
  const initialItems = Array.from(initialMenu.querySelectorAll('[role="menuitem"]'));
  assert.ok(initialCaret.id.endsWith("-caret"));
  assert.ok(initialItems[0].id.endsWith("-quality-1080"));
  assert.ok(initialItems[1].id.endsWith("-quality-720"));
  assert.ok(initialItems[2].id.endsWith("-quality-480"));

  // Open menu via keyboard and arrow down to 720p (index 1).
  initialCaret.dispatch("keydown", { key: "ArrowDown" });
  assert.equal(doc.activeElement, initialItems[0]);
  initialMenu.dispatch("keydown", { key: "ArrowDown", target: initialItems[0] });
  assert.equal(doc.activeElement, initialItems[1]);
  assert.deepEqual(initialItems.map((i) => i.getAttribute("tabindex")), ["-1", "0", "-1"]);

  // Live update changes title (rebuilds card) -> focus stays on 720p with roving tabindex synced.
  emitState({
    items: [makeItem("multi-1", { title: "Ocean Documentary (HD)", info: { duration: 95, live: false, drm: false, heights: [1080, 720, 480] } })],
  });
  const rebuiltCard1 = getCards(list)[0];
  assert.notEqual(rebuiltCard1, initialCard);
  const rebuiltMenu1 = rebuiltCard1.querySelector(".menu");
  const rebuiltItems1 = Array.from(rebuiltMenu1.querySelectorAll('[role="menuitem"]'));
  assert.equal(rebuiltMenu1.hidden, false);
  assert.equal(doc.activeElement, rebuiltItems1[1]);
  assert.equal(doc.activeElement.textContent, "720p");
  assert.deepEqual(rebuiltItems1.map((i) => i.getAttribute("tabindex")), ["-1", "0", "-1"]);

  // Live update removes 1080p so 720p shifts from index 1 to index 0 -> focus and tabindex follow 720p.
  emitState({
    items: [makeItem("multi-1", { title: "Ocean Documentary (HD)", info: { duration: 95, live: false, drm: false, heights: [720, 480] } })],
  });
  const rebuiltCard2 = getCards(list)[0];
  const rebuiltMenu2 = rebuiltCard2.querySelector(".menu");
  const rebuiltItems2 = Array.from(rebuiltMenu2.querySelectorAll('[role="menuitem"]'));
  assert.equal(rebuiltMenu2.hidden, false);
  assert.equal(doc.activeElement, rebuiltItems2[0]);
  assert.equal(doc.activeElement.textContent, "720p");
  assert.deepEqual(rebuiltItems2.map((i) => i.getAttribute("tabindex")), ["0", "-1"]);

  // ArrowDown moves to 480p and Escape closes menu and returns focus to caret.
  rebuiltMenu2.dispatch("keydown", { key: "ArrowDown", target: rebuiltItems2[0] });
  assert.equal(doc.activeElement, rebuiltItems2[1]);
  assert.deepEqual(rebuiltItems2.map((i) => i.getAttribute("tabindex")), ["-1", "0"]);

  const esc = rebuiltMenu2.dispatch("keydown", { key: "Escape", target: rebuiltItems2[1] });
  assert.equal(esc.defaultPrevented, true);
  assert.equal(rebuiltMenu2.hidden, true);
  assert.equal(doc.activeElement, rebuiltCard2.querySelector("button.caret"));
  assert.equal(sent.filter((m) => m.type === "download").length, 0);
});

test("card rebuild removing the focused quality option clamps focus inside the open menu instead of jumping to Download", async () => {
  const { doc, list, emitState } = await mountPopup();

  emitState({
    items: [makeItem("multi-2", { info: { duration: 95, live: false, drm: false, heights: [1080, 720, 480] } })],
  });

  const card1 = getCards(list)[0];
  const caret1 = card1.querySelector("button.caret");
  const menu1 = card1.querySelector(".menu");
  const items1 = Array.from(menu1.querySelectorAll('[role="menuitem"]'));

  // Open menu and focus last item (480p, index 2).
  caret1.dispatch("keydown", { key: "ArrowUp" });
  assert.equal(doc.activeElement, items1[2]);
  assert.deepEqual(items1.map((i) => i.getAttribute("tabindex")), ["-1", "-1", "0"]);

  // Live update removes 480p while keeping [1080, 720] -> menu stays open and focus clamps to 720p (index 1).
  emitState({
    items: [makeItem("multi-2", { info: { duration: 95, live: false, drm: false, heights: [1080, 720] } })],
  });
  const card2 = getCards(list)[0];
  const menu2 = card2.querySelector(".menu");
  const items2 = Array.from(menu2.querySelectorAll('[role="menuitem"]'));
  assert.equal(menu2.hidden, false);
  assert.equal(doc.activeElement, items2[1]);
  assert.equal(doc.activeElement.textContent, "720p");
  assert.deepEqual(items2.map((i) => i.getAttribute("tabindex")), ["-1", "0"]);

  // ArrowUp and Escape continue operating the menu normally.
  menu2.dispatch("keydown", { key: "ArrowUp", target: items2[1] });
  assert.equal(doc.activeElement, items2[0]);
  assert.deepEqual(items2.map((i) => i.getAttribute("tabindex")), ["0", "-1"]);

  // Shrinking to a single quality removes the menu and falls back cleanly to Download.
  emitState({
    items: [makeItem("multi-2", { info: { duration: 95, live: false, drm: false, heights: [1080] } })],
  });
  const card3 = getCards(list)[0];
  assert.equal(card3.querySelector(".menu"), null);
  assert.equal(doc.activeElement, card3.querySelector("button.primary"));
});

test("card rebuild preserves focus on .caret and .dismiss buttons", async () => {
  const { doc, list, emitState, emitMessage } = await mountPopup();

  const item = makeItem("multi-caret", { title: "Concert Film" });
  const doneDl = makeDownload("d-done", { state: "done", title: "Saved Clip", path: "/tmp/saved.mp4" });
  const errDl = makeDownload("d-err", { state: "error", title: "Failed Clip", error: "Network failed" });

  emitState({ items: [item], downloads: [doneDl, errDl] });

  // 1. Focus on .caret (menu closed) survives card rebuild.
  const itemCard1 = getCards(list)[0];
  const caret1 = itemCard1.querySelector("button.caret");
  caret1.focus();
  assert.equal(doc.activeElement, caret1);

  emitState({ items: [{ ...item, title: "Concert Film (4K)" }], downloads: [doneDl, errDl] });
  const itemCard2 = getCards(list)[0];
  assert.notEqual(itemCard2, itemCard1);
  const caret2 = itemCard2.querySelector("button.caret");
  assert.equal(caret2.id, caret1.id);
  assert.equal(doc.activeElement, caret2);

  // 2. Focus on .caret while menu is open survives card rebuild and keeps menu open.
  caret2.click();
  caret2.focus();
  assert.equal(itemCard2.querySelector(".menu").hidden, false);
  emitState({ items: [{ ...item, title: "Concert Film (4K Remaster)" }], downloads: [doneDl, errDl] });
  const itemCard3 = getCards(list)[0];
  const caret3 = itemCard3.querySelector("button.caret");
  assert.equal(doc.activeElement, caret3);
  assert.equal(itemCard3.querySelector(".menu").hidden, false);
  assert.equal(caret3.getAttribute("aria-expanded"), "true");

  // 3. Focus on .dismiss on a done download survives card rebuild (e.g. reveal_error).
  const doneCard1 = getCards(list)[1];
  const doneDismiss1 = doneCard1.querySelector("button.dismiss");
  assert.ok(doneDismiss1.id.endsWith("-dismiss"));
  doneDismiss1.focus();
  assert.equal(doc.activeElement, doneDismiss1);

  emitMessage({ type: "reveal_error", downloadId: "d-done", message: "File not found" });
  const doneCard2 = getCards(list)[1];
  assert.notEqual(doneCard2, doneCard1);
  const doneDismiss2 = doneCard2.querySelector("button.dismiss");
  assert.equal(doneDismiss2.id, doneDismiss1.id);
  assert.equal(doc.activeElement, doneDismiss2);

  // 4. Focus on .dismiss on an error download survives card rebuild (e.g. title update).
  const errCard1 = getCards(list)[2];
  const errDismiss1 = errCard1.querySelector("button.dismiss");
  assert.ok(errDismiss1.id.endsWith("-dismiss"));
  errDismiss1.focus();
  assert.equal(doc.activeElement, errDismiss1);

  emitState({
    items: [{ ...item, title: "Concert Film (4K Remaster)" }],
    downloads: [doneDl, { ...errDl, title: "Failed Clip (Retry)" }],
  });
  const errCard2 = getCards(list)[2];
  assert.notEqual(errCard2, errCard1);
  const errDismiss2 = errCard2.querySelector("button.dismiss");
  assert.equal(errDismiss2.id, errDismiss1.id);
  assert.equal(doc.activeElement, errDismiss2);
});

test("duration badge renders inside .body between h3.title and .actions and is omitted when falsy", async () => {
  const { list, emitState } = await mountPopup();

  const longItem = makeItem("long-item", {
    title: "12-hour stream archive",
    info: { duration: 45296, live: false, drm: false, heights: [1080, 720] },
  });
  const liveItem = makeItem("live-item", {
    title: "Live Broadcast",
    info: { duration: null, live: true, drm: false, heights: [] },
  });
  const probingItem = makeItem("probing-item", {
    status: "probing",
    title: "Loading Video",
    info: null,
  });
  const doneDownload = makeDownload("dl-duration", {
    state: "done",
    title: "Saved Talk",
    duration: 5420,
    path: "/tmp/talk.mp4",
  });
  const zeroDurationDownload = makeDownload("dl-zero", {
    state: "downloading",
    title: "Unknown Length",
    duration: 0,
    percent: 25,
  });

  emitState({
    downloads: [zeroDurationDownload, doneDownload],
    items: [longItem, liveItem, probingItem],
  });

  const cards = getCards(list);
  assert.equal(cards.length, 5);
  // Section order: Active downloads (zeroDurationDownload), On this tab (longItem, liveItem, probingItem), Recent downloads (doneDownload)
  const [activeZeroCard, longItemCard, liveCard, probingCard, doneCard] = cards;

  // Cards with duration render span.duration inside .body between h3.title and .actions, never inside .thumb.
  for (const [cardEl, expectedText] of [
    [longItemCard, "12:34:56"],
    [doneCard, "1:30:20"],
  ]) {
    assert.equal(cardEl.querySelector(".thumb").querySelector(".duration"), null);
    const bodyChildren = cardEl.querySelector(".body").children;
    assert.equal(bodyChildren.length, 3);
    assert.equal(bodyChildren[0].tagName, "H3");
    assert.equal(bodyChildren[0].hasClass("title"), true);
    assert.equal(bodyChildren[1].tagName, "SPAN");
    assert.equal(bodyChildren[1].hasClass("duration"), true);
    assert.equal(bodyChildren[1].textContent, expectedText);
    assert.equal(bodyChildren[2].tagName, "DIV");
    assert.equal(bodyChildren[2].hasClass("actions"), true);
  }

  // Cards with falsy/missing duration omit .duration completely.
  for (const cardEl of [activeZeroCard, liveCard, probingCard]) {
    assert.equal(cardEl.querySelector(".duration"), null);
    const bodyChildren = cardEl.querySelector(".body").children;
    assert.equal(bodyChildren.length, 2);
    assert.equal(bodyChildren[0].hasClass("title"), true);
    assert.equal(bodyChildren[1].hasClass("actions"), true);
  }
});

test("reprobing a failed item keeps focus on the active card across failed, probing, and ready states", async () => {
  const { doc, list, sent, emitState } = await mountPopup();
  const failedAlpha = makeItem("alpha", {
    title: "Failed Video Alpha",
    status: "failed",
    error: "Probe timed out",
    info: null,
  });
  const readyBeta = makeItem("beta", { title: "Ready Video Beta" });

  emitState({ items: [failedAlpha, readyBeta] });
  const [alphaCardBefore] = getCards(list);
  const retryBtn = Array.from(alphaCardBefore.querySelectorAll("button")).find((b) => b.textContent === "Retry");
  assert.ok(retryBtn);
  retryBtn.focus();
  assert.equal(doc.activeElement, retryBtn);
  retryBtn.click();
  assert.deepEqual(sent.at(-1), { type: "reprobe", tabId: 7, key: "alpha" });

  // Transition Alpha to probing while Beta remains a focusable neighbor.
  const probingAlpha = makeItem("alpha", {
    title: "Failed Video Alpha",
    status: "probing",
    error: null,
    info: null,
  });
  emitState({ items: [probingAlpha, readyBeta] });

  const [alphaProbingCard, betaProbingCard] = getCards(list);
  const probingDownloadBtn = alphaProbingCard.querySelector("button.primary");
  const betaDownloadBtn = betaProbingCard.querySelector("button.primary");
  assert.ok(probingDownloadBtn);
  assert.equal(probingDownloadBtn.textContent, "Download");
  assert.equal(probingDownloadBtn.getAttribute("disabled"), null);
  assert.equal(probingDownloadBtn.getAttribute("aria-disabled"), "true");
  assert.equal(doc.activeElement, probingDownloadBtn);
  assert.notEqual(doc.activeElement, betaDownloadBtn);

  // Clicking the probing Download button stays inert.
  const sentBefore = sent.length;
  probingDownloadBtn.click();
  assert.equal(sent.length, sentBefore);

  // Transition Alpha to ready: focus stays on Alpha's enabled Download button.
  emitState({
    items: [
      makeItem("alpha", { title: "Failed Video Alpha", status: "ready" }),
      readyBeta,
    ],
  });
  const [alphaReadyCard] = getCards(list);
  const readyDownloadBtn = alphaReadyCard.querySelector("button.primary");
  assert.ok(readyDownloadBtn);
  assert.equal(readyDownloadBtn.getAttribute("disabled"), null);
  assert.equal(readyDownloadBtn.getAttribute("aria-disabled"), null);
  assert.equal(doc.activeElement, readyDownloadBtn);

  // Edge case: probing resolves to live (no focusable buttons) falls back cleanly to neighbor.
  emitState({ items: [probingAlpha, readyBeta] });
  assert.equal(doc.activeElement, getCards(list)[0].querySelector("button.primary"));
  emitState({
    items: [
      makeItem("alpha", {
        title: "Failed Video Alpha",
        status: "ready",
        info: { duration: null, live: true, drm: false, heights: [] },
      }),
      readyBeta,
    ],
  });
  assert.equal(doc.activeElement, getCards(list)[1].querySelector("button.primary"));
});

test("completing cancel restores focus to the item row in On this tab instead of a neighboring active download", async () => {
  const { doc, list, emitState } = await mountPopup();
  const alphaItem = makeItem("alpha", { title: "Video Alpha" });
  const betaItem = makeItem("beta", { title: "Other Active Download" });
  const alphaDl = makeDownload("d-alpha", {
    itemKey: "alpha",
    title: "Video Alpha",
    state: "downloading",
    percent: 40,
  });
  const betaDl = makeDownload("d-beta", {
    itemKey: "beta",
    title: "Other Active Download",
    state: "downloading",
    percent: 65,
  });

  emitState({ downloads: [alphaDl, betaDl], items: [alphaItem, betaItem] });
  const cancelAlphaBtn = getCards(list)[0].querySelector("button.danger");
  cancelAlphaBtn.focus();
  assert.equal(doc.activeElement, cancelAlphaBtn);

  // Enter cancelling state: focus stays on Cancelling… button.
  emitState({
    downloads: [{ ...alphaDl, state: "cancelling", cancellingFrom: "downloading" }, betaDl],
    items: [alphaItem, betaItem],
  });
  const cancellingBtn = getCards(list)[0].querySelector("button.danger");
  assert.equal(cancellingBtn.textContent, "Cancelling…");
  assert.equal(doc.activeElement, cancellingBtn);

  // Cancel completes: d-alpha disappears and alphaItem returns in On this tab while d-beta stays active.
  emitState({ downloads: [betaDl], items: [alphaItem, betaItem] });
  const sections = getSections(list);
  assert.deepEqual(
    sections.map((s) => s.querySelector(".section-title").textContent),
    ["Active downloads", "On this tab"],
  );
  const [betaCardAfter, alphaTabCard] = getCards(list);
  const betaCancelBtn = betaCardAfter.querySelector("button.danger");
  const alphaDownloadBtn = alphaTabCard.querySelector("button.primary");
  assert.equal(alphaTabCard.querySelector(".title").textContent.includes("Video Alpha"), true);
  assert.equal(doc.activeElement, alphaDownloadBtn);
  assert.notEqual(doc.activeElement, betaCancelBtn);

  // Edge case: cancelled download whose video left the tab falls back to the remaining card.
  const orphanDl = makeDownload("d-orphan", {
    itemKey: "gone",
    title: "Gone Video",
    state: "cancelling",
    cancellingFrom: "downloading",
  });
  emitState({ downloads: [orphanDl, betaDl], items: [betaItem] });
  const orphanCancellingBtn = getCards(list)[0].querySelector("button.danger");
  orphanCancellingBtn.focus();
  assert.equal(doc.activeElement, orphanCancellingBtn);

  emitState({ downloads: [betaDl], items: [betaItem] });
  assert.equal(doc.activeElement, getCards(list)[0].querySelector("button.danger"));
});

test("popup init validates ?tab=<id> against chrome.tabs.get and rejects missing or cross-context tabs", async () => {
  const valid = await mountPopup({
    search: "?tab=12",
    extension: { inIncognitoContext: false },
    tabs: {
      get: async (id) => ({ id, incognito: false }),
    },
  });
  assert.deepEqual(valid.sent[0], { type: "subscribe", tabId: 12 });

  const missing = await mountPopup({
    search: "?tab=999",
    extension: { inIncognitoContext: false },
    tabs: {
      get: async () => {
        throw new Error("No tab with id: 999");
      },
    },
  });
  assert.deepEqual(missing.sent[0], { type: "subscribe", tabId: -1 });

  const crossContext = await mountPopup({
    search: "?tab=42",
    extension: { inIncognitoContext: false },
    tabs: {
      get: async (id) => ({ id, incognito: true }),
    },
  });
  assert.deepEqual(crossContext.sent[0], { type: "subscribe", tabId: -1 });

  let getCalls = 0;
  for (const badSearch of ["?tab=abc", "?tab=-5", "?tab=", "?tab=1.5"]) {
    const invalid = await mountPopup({
      search: badSearch,
      tabs: {
        get: async (id) => {
          getCalls += 1;
          return { id };
        },
      },
    });
    assert.deepEqual(invalid.sent[0], { type: "subscribe", tabId: -1 });
  }
  assert.equal(getCalls, 0);

  const activeFallback = await mountPopup({
    search: "",
    tabs: {
      query: async () => [{ id: 23 }],
      get: async () => {
        throw new Error("should not call chrome.tabs.get without ?tab");
      },
    },
  });
  assert.deepEqual(activeFallback.sent[0], { type: "subscribe", tabId: 23 });
});

test("rapid clicks on Download, quality menu, and Retry are deduplicated until the next state update", async () => {
  const { list, sent, emitState } = await mountPopup();
  const itemA = makeItem("dup-a", { title: "Video A" });
  const itemB = makeItem("dup-b", { title: "Video B" });
  const failedDl = makeDownload("dl-fail", { itemKey: "failed-item", state: "error", error: "HTTP 500" });

  emitState({ items: [itemA, itemB], downloads: [failedDl] });
  sent.length = 0;

  const cards = getCards(list);
  const cardA = cards[0];
  const cardB = cards[1];
  const cardFail = cards[2];

  // Double-clicking Download on itemA sends only one download message.
  const downloadBtnA = cardA.querySelector("button.primary");
  downloadBtnA.click();
  downloadBtnA.click();
  assert.deepEqual(sent, [{ type: "download", tabId: 7, key: "dup-a", height: null }]);

  // Clicking a quality menu item for itemA before state update is also ignored.
  cardA.querySelector("button.caret").click();
  cardA.querySelectorAll('[role="menuitem"]')[1].click();
  assert.equal(sent.length, 1);

  // Clicking Download on a different item (itemB) still works immediately.
  cardB.querySelector("button.primary").click();
  assert.deepEqual(sent.at(-1), { type: "download", tabId: 7, key: "dup-b", height: null });
  assert.equal(sent.length, 2);

  // Double-clicking Retry on a failed download sends only one retry message.
  const retryBtn = Array.from(cardFail.querySelectorAll("button")).find((b) => b.textContent === "Retry");
  retryBtn.click();
  retryBtn.click();
  assert.deepEqual(sent.at(-1), { type: "retry", downloadId: "dl-fail" });
  assert.equal(sent.length, 3);

  // Next state update clears pending click guards so clicking again is allowed.
  emitState({ items: [itemA, itemB], downloads: [failedDl] });
  getCards(list)[0].querySelector("button.primary").click();
  assert.deepEqual(sent.at(-1), { type: "download", tabId: 7, key: "dup-a", height: null });
  assert.equal(sent.length, 4);
});

test("port onDisconnect reconnects with bounded exponential backoff, re-subscribes, and resets backoff after state", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const { ports, disconnectPort, emitState, window: win } = await mountPopup();
  try {
    assert.equal(ports.length, 1);
    assert.deepEqual(ports[0].sent, [{ type: "subscribe", tabId: 7 }]);

    // First disconnect: 100 ms backoff.
    disconnectPort(ports[0]);
    t.mock.timers.tick(99);
    assert.equal(ports.length, 1);
    t.mock.timers.tick(1);
    assert.equal(ports.length, 2);
    assert.deepEqual(ports[1].sent, [{ type: "subscribe", tabId: 7 }]);

    // Consecutive disconnects before a state message back off exponentially up to 2000 ms.
    const expectedDelays = [200, 400, 800, 1600, 2000, 2000];
    for (const delay of expectedDelays) {
      const before = ports.length;
      disconnectPort(ports[before - 1]);
      t.mock.timers.tick(delay - 1);
      assert.equal(ports.length, before, `should not reconnect before ${delay}ms`);
      t.mock.timers.tick(1);
      assert.equal(ports.length, before + 1, `should reconnect at ${delay}ms`);
      assert.deepEqual(ports[before].sent, [{ type: "subscribe", tabId: 7 }]);
    }

    // Receiving a valid state message resets the backoff counter back to 100 ms.
    emitState({ items: [] });
    const countAfterState = ports.length;
    disconnectPort(ports[countAfterState - 1]);
    t.mock.timers.tick(99);
    assert.equal(ports.length, countAfterState);
    t.mock.timers.tick(1);
    assert.equal(ports.length, countAfterState + 1);
    assert.deepEqual(ports[countAfterState].sent, [{ type: "subscribe", tabId: 7 }]);
  } finally {
    win.dispatch("pagehide");
  }
});

test("chrome.runtime.connect errors retry with bounded backoff and stop at max attempts until manual reconnect", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const { ports, connectAttempts, disconnectPort, setConnectBehavior, reconnect, window: win } = await mountPopup();
  try {
    assert.equal(connectAttempts.length, 1);
    setConnectBehavior(() => {
      throw new Error("Service worker unavailable");
    });

    disconnectPort(ports[0]);
    for (let i = 0; i < 15; i++) {
      t.mock.timers.tick(2000);
    }

    // 1 initial connect + 10 bounded retries, then stops instead of looping forever.
    assert.equal(connectAttempts.length, 11);
    assert.equal(ports.length, 1);

    // Manual #reconnect resets attempts and connects immediately once worker is back. The popup
    // lost the background, not the helper, so it doesn't ask for a helper restart.
    setConnectBehavior(null);
    reconnect.click();
    assert.equal(ports.length, 2);
    assert.deepEqual(ports[1].sent, [{ type: "subscribe", tabId: 7 }]);
  } finally {
    win.dispatch("pagehide");
  }
});

test("send catches disconnected-port errors, reconnects immediately, and ignores stale port events", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const { list, banner, ports, emitState, emitMessageOnPort, disconnectPort, window: win } = await mountPopup();
  try {
    emitState({ items: [makeItem("v1")] });
    const downloadBtn = getCards(list)[0].querySelector("button.primary");

    // Simulate a dead port whose postMessage throws before onDisconnect has fired.
    ports[0].throwOnPostMessage = true;
    assert.doesNotThrow(() => downloadBtn.click());

    // Immediately reconnected and re-subscribed on a fresh port, and the click is not lost.
    assert.equal(ports.length, 2);
    assert.deepEqual(ports[1].sent, [
      { type: "subscribe", tabId: 7 },
      { type: "download", tabId: 7, key: "v1", height: null },
    ]);

    // Stale port's late onDisconnect must not tear down the active port.
    disconnectPort(ports[0]);
    t.mock.timers.tick(500);
    assert.equal(ports.length, 2);

    // Stale port's late onMessage must be ignored.
    emitMessageOnPort(ports[0], {
      type: "state",
      helper: { status: "missing", message: "stale banner", fix: "./install.sh" },
      items: [],
      downloads: [],
    });
    assert.equal(banner.hidden, true);

    // Active port still accepts messages cleanly (after the state update that follows a download).
    emitState({ items: [makeItem("v1")] });
    getCards(list)[0].querySelector("button.primary").click();
    assert.equal(ports[1].sent.filter((m) => m.type === "download").length, 2);
    assert.deepEqual(ports[1].sent.at(-1), {
      type: "download",
      tabId: 7,
      key: "v1",
      height: null,
    });
  } finally {
    win.dispatch("pagehide");
  }
});

test("clicking #reconnect while disconnected reconnects first and sends subscribe then reconnect", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const { ports, reconnect, disconnectPort, window: win } = await mountPopup();
  try {
    // Case 1: port already cleared via onDisconnect.
    disconnectPort(ports[0]);
    assert.equal(ports.length, 1);

    reconnect.click();
    assert.equal(ports.length, 2);
    assert.deepEqual(ports[1].sent, [
      { type: "subscribe", tabId: 7 },
      { type: "reconnect" },
    ]);

    // Case 2: port still assigned but throws on postMessage.
    ports[1].throwOnPostMessage = true;
    assert.doesNotThrow(() => reconnect.click());
    assert.equal(ports.length, 3);
    assert.deepEqual(ports[2].sent, [
      { type: "subscribe", tabId: 7 },
      { type: "reconnect" },
    ]);
  } finally {
    win.dispatch("pagehide");
  }
});

test("pendingThumbnails are cleared on disconnect and failed send so thumbnails re-fetch on fresh state", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const { ports, emitState, disconnectPort, window: win } = await mountPopup();
  try {
    const thumbA = "https://cdn.example.com/item-a.jpg";
    const thumbB = "https://cdn.example.com/item-b.jpg";

    emitState({ items: [makeItem("a", { thumbnail: thumbA })] });
    assert.deepEqual(
      ports[0].sent.filter((m) => m.type === "fetch_thumbnail"),
      [{ type: "fetch_thumbnail", url: thumbA }],
    );

    // Port disconnects while thumbA is still pending (no thumbnail reply arrived).
    disconnectPort(ports[0]);
    t.mock.timers.tick(100);
    assert.equal(ports.length, 2);

    // Fresh state snapshot renders: thumbA must be re-requested on the new port.
    emitState({ items: [makeItem("a", { thumbnail: thumbA })] });
    assert.deepEqual(
      ports[1].sent.filter((m) => m.type === "fetch_thumbnail"),
      [{ type: "fetch_thumbnail", url: thumbA }],
    );

    // If postMessage throws during requestThumbnail, thumbB is not left wedged in pendingThumbnails.
    ports[1].throwOnPostMessage = true;
    emitState({ items: [makeItem("b", { thumbnail: thumbB })] });
    assert.equal(ports.length, 3);

    // The failed request is sent again on the reconnected port, once, even after fresh state.
    emitState({ items: [makeItem("b", { thumbnail: thumbB })] });
    assert.deepEqual(
      ports[2].sent.filter((m) => m.type === "fetch_thumbnail"),
      [{ type: "fetch_thumbnail", url: thumbB }],
    );
  } finally {
    win.dispatch("pagehide");
  }
});

test("pending port reconnect timer is cleared on pagehide", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });

  const { ports, disconnectPort, window: win } = await mountPopup();
  assert.equal(ports.length, 1);

  disconnectPort(ports[0]);
  win.dispatch("pagehide");

  t.mock.timers.tick(10_000);
  assert.equal(ports.length, 1, "should not reconnect after pagehide");
});
test("a click while the port is down reconnects and sends the click on the new port", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const { list, ports, emitState, disconnectPort, setConnectBehavior, window: win } = await mountPopup();
  try {
    emitState({ items: [makeItem("v1")] });

    // 1. Clicked during the reconnect backoff, before the timer fires.
    disconnectPort(ports[0]);
    getCards(list)[0].querySelector("button.primary").click();
    assert.equal(ports.length, 2);
    assert.deepEqual(ports[1].sent, [
      { type: "subscribe", tabId: 7 },
      { type: "download", tabId: 7, key: "v1", height: null },
    ]);
    t.mock.timers.tick(5000);
    assert.equal(ports.length, 2); // the pending timer was cancelled, no extra port

    // 2. Clicked after every automatic retry has failed (the background answered the first click).
    emitState({ items: [makeItem("v1")] });
    setConnectBehavior(() => {
      throw new Error("Service worker unavailable");
    });
    disconnectPort(ports[1]);
    for (let i = 0; i < 15; i++) t.mock.timers.tick(2000);
    setConnectBehavior(null);
    getCards(list)[0].querySelector("button.primary").click();
    assert.equal(ports.length, 3);
    assert.deepEqual(ports[2].sent, [
      { type: "subscribe", tabId: 7 },
      { type: "download", tabId: 7, key: "v1", height: null },
    ]);
  } finally {
    win.dispatch("pagehide");
  }
});

test("Download, quality menu, and Retry clicks recover after port disconnect without a state reply and preserve post-reconnect deduplication", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const { list, ports, emitState, disconnectPort, setConnectBehavior, window: win } = await mountPopup();
  try {
    const itemA = makeItem("v1", { heights: [1080, 720] });
    const itemB = makeItem("v2", { heights: [1080, 720] });
    const failedDl = makeDownload("dl-fail", { itemKey: "failed-item", state: "error", error: "HTTP 500" });
    emitState({ items: [itemA, itemB], downloads: [failedDl] });

    const getRetryBtn = () =>
      Array.from(getCards(list)[2].querySelectorAll("button")).find((b) => b.textContent === "Retry");

    // 1. Download click followed immediately by port disconnect during backoff (no state reply).
    getCards(list)[0].querySelector("button.primary").click();
    assert.deepEqual(ports[0].sent.at(-1), { type: "download", tabId: 7, key: "v1", height: null });
    disconnectPort(ports[0]);

    // Clicking Download again during backoff reconnects and sends on the new port.
    getCards(list)[0].querySelector("button.primary").click();
    assert.equal(ports.length, 2);
    assert.deepEqual(ports[1].sent, [
      { type: "subscribe", tabId: 7 },
      { type: "download", tabId: 7, key: "v1", height: null },
    ]);

    // A second click right after the click-triggered reconnect is still blocked until state arrives.
    getCards(list)[0].querySelector("button.primary").click();
    assert.equal(ports[1].sent.length, 2);

    // Exhaust all 10 automatic reconnect attempts without any intervening state reply.
    setConnectBehavior(() => {
      throw new Error("Service worker unavailable");
    });
    disconnectPort(ports[1]);
    for (let i = 0; i < 15; i++) t.mock.timers.tick(2000);
    setConnectBehavior(null);

    // Download button still recovers after entering disconnected state and re-arms the guard.
    getCards(list)[0].querySelector("button.primary").click();
    assert.equal(ports.length, 3);
    assert.deepEqual(ports[2].sent, [
      { type: "subscribe", tabId: 7 },
      { type: "download", tabId: 7, key: "v1", height: null },
    ]);
    getCards(list)[0].querySelector("button.primary").click();
    assert.equal(ports[2].sent.length, 2);

    // 2. Quality menu click followed immediately by port disconnect, both during backoff and after all 10 reconnect attempts fail.
    getCards(list)[1].querySelector("button.caret").click();
    getCards(list)[1].querySelectorAll('[role="menuitem"]')[1].click();
    assert.deepEqual(ports[2].sent.at(-1), { type: "download", tabId: 7, key: "v2", height: 720 });
    disconnectPort(ports[2]);

    getCards(list)[1].querySelector("button.caret").click();
    getCards(list)[1].querySelectorAll('[role="menuitem"]')[1].click();
    assert.equal(ports.length, 4);
    assert.deepEqual(ports[3].sent, [
      { type: "subscribe", tabId: 7 },
      { type: "download", tabId: 7, key: "v2", height: 720 },
    ]);
    // Second click on the same item right after reconnect is blocked until state arrives.
    getCards(list)[1].querySelector("button.primary").click();
    assert.equal(ports[3].sent.length, 2);

    // Exhaust all 10 automatic reconnect attempts without any intervening state reply.
    setConnectBehavior(() => {
      throw new Error("Service worker unavailable");
    });
    disconnectPort(ports[3]);
    for (let i = 0; i < 15; i++) t.mock.timers.tick(2000);
    setConnectBehavior(null);

    // Quality menu click still recovers after entering disconnected state.
    getCards(list)[1].querySelector("button.caret").click();
    getCards(list)[1].querySelectorAll('[role="menuitem"]')[1].click();
    assert.equal(ports.length, 5);
    assert.deepEqual(ports[4].sent, [
      { type: "subscribe", tabId: 7 },
      { type: "download", tabId: 7, key: "v2", height: 720 },
    ]);
    // Immediate repeat click is blocked until state arrives.
    getCards(list)[1].querySelector("button.caret").click();
    getCards(list)[1].querySelectorAll('[role="menuitem"]')[1].click();
    assert.equal(ports[4].sent.length, 2);

    // 3. Retry click followed immediately by port disconnect during backoff and after all 10 reconnect attempts fail.
    getRetryBtn().click();
    assert.deepEqual(ports[4].sent.at(-1), { type: "retry", downloadId: "dl-fail" });
    disconnectPort(ports[4]);

    getRetryBtn().click();
    assert.equal(ports.length, 6);
    assert.deepEqual(ports[5].sent, [
      { type: "subscribe", tabId: 7 },
      { type: "retry", downloadId: "dl-fail" },
    ]);
    // Second Retry click right after reconnect is blocked until state arrives.
    getRetryBtn().click();
    assert.equal(ports[5].sent.length, 2);

    // Exhaust all 10 automatic reconnect attempts without any intervening state reply.
    setConnectBehavior(() => {
      throw new Error("Service worker unavailable");
    });
    disconnectPort(ports[5]);
    for (let i = 0; i < 15; i++) t.mock.timers.tick(2000);
    setConnectBehavior(null);

    getRetryBtn().click();
    assert.equal(ports.length, 7);
    assert.deepEqual(ports[6].sent, [
      { type: "subscribe", tabId: 7 },
      { type: "retry", downloadId: "dl-fail" },
    ]);
    // Immediate repeat Retry click is blocked until state arrives.
    getRetryBtn().click();
    assert.equal(ports[6].sent.length, 2);

    // 4. Synchronous reconnect inside send() (when postMessage throws) preserves click guards on the new port.
    emitState({ items: [itemA, itemB], downloads: [failedDl] });
    ports[6].throwOnPostMessage = true;
    getCards(list)[0].querySelector("button.primary").click();
    assert.equal(ports.length, 8);
    assert.deepEqual(ports[7].sent, [
      { type: "subscribe", tabId: 7 },
      { type: "download", tabId: 7, key: "v1", height: null },
    ]);
    getCards(list)[0].querySelector("button.primary").click();
    assert.equal(ports[7].sent.length, 2);

    ports[7].throwOnPostMessage = true;
    getRetryBtn().click();
    assert.equal(ports.length, 9);
    assert.deepEqual(ports[8].sent, [
      { type: "subscribe", tabId: 7 },
      { type: "retry", downloadId: "dl-fail" },
    ]);
    getRetryBtn().click();
    assert.equal(ports[8].sent.length, 2);

    // State update clears the guards again so subsequent clicks succeed.
    emitState({ items: [itemA, itemB], downloads: [failedDl] });
    getCards(list)[0].querySelector("button.primary").click();
    getRetryBtn().click();
    assert.deepEqual(ports[8].sent.slice(-2), [
      { type: "download", tabId: 7, key: "v1", height: null },
      { type: "retry", downloadId: "dl-fail" },
    ]);
  } finally {
    win.dispatch("pagehide");
  }
});

test("the second click of a double-click on Download does not cancel the download it just started", async (t) => {
  t.mock.timers.enable({ apis: ["Date"], now: 1_000_000 });
  const { doc, list, sent, emitState } = await mountPopup();
  emitState({ items: [makeItem("a")] });
  const downloadBtn = getCards(list)[0].querySelector("button.primary");
  downloadBtn.focus();
  downloadBtn.click();

  // The background answers at once: the row turns into a download and focus lands on Cancel.
  emitState({ items: [makeItem("a")], downloads: [makeDownload("d-a", { itemKey: "a" })] });
  const cancelBtn = getCards(list)[0].querySelector("button.danger");
  assert.equal(doc.activeElement, cancelBtn);

  t.mock.timers.tick(200);
  cancelBtn.click(); // second click of the double-click, or a repeated Enter
  assert.equal(sent.filter((m) => m.type === "cancel").length, 0);

  t.mock.timers.tick(1000);
  getCards(list)[0].querySelector("button.danger").click(); // a deliberate cancel later
  assert.deepEqual(sent.filter((m) => m.type === "cancel"), [{ type: "cancel", downloadId: "d-a" }]);
});

test("stopped banner renders crash message without install copy, hides copy-command, and keeps Try again visible", async () => {
  const { doc, banner, bannerFix, bannerActions, copyCommand, reconnect, empty, livePolite, liveAssertive, sent, emitState } =
    await mountPopup();

  // Transition from connecting -> stopped (fix: null)
  emitState({ helper: { status: "connecting", message: null, fix: null } });
  assert.equal(banner.hidden, false);
  assert.equal(copyCommand.hidden, true);

  emitState({
    helper: {
      status: "stopped",
      message: "The helper stopped unexpectedly (Native host has exited).",
      fix: null,
    },
  });

  assert.equal(banner.hidden, false);
  assert.equal(banner.className, "banner");
  assert.equal(
    banner.querySelector(".banner-message").textContent,
    "The helper stopped unexpectedly (Native host has exited).",
  );
  assert.equal(bannerFix.hidden, true);
  assert.equal(banner.querySelector("code").textContent, "");
  assert.equal(bannerActions.hidden, false);
  assert.equal(copyCommand.hidden, true);
  assert.equal(reconnect.hidden, false);
  assert.equal(empty.hidden, true);
  assert.equal(liveAssertive.textContent, "The helper stopped unexpectedly (Native host has exited).");

  // Clicking Try again triggers reconnect
  reconnect.click();
  assert.deepEqual(sent.at(-1), { type: "reconnect" });

  // Focus restoration when banner controls change lands on #reconnect (since #copy-command is hidden)
  banner.focus();
  emitState({
    helper: {
      status: "stopped",
      message: "The helper stopped unexpectedly (Native host has exited).",
      fix: null,
    },
  });
  assert.equal(doc.activeElement, banner);

  // Switching to missing with fix restores .banner-fix and #copy-command
  emitState({
    helper: {
      status: "missing",
      message: "The helper isn't installed or didn't start (not found).",
      fix: "./install.sh",
    },
  });
  assert.equal(bannerFix.hidden, false);
  assert.equal(copyCommand.hidden, false);
  assert.equal(banner.querySelector("code").textContent, "./install.sh");

  // Recovery from stopped -> ok hides banner and announces recovery politely
  livePolite.textContent = "";
  emitState({
    helper: {
      status: "stopped",
      message: "The helper stopped unexpectedly (Native host has exited).",
      fix: null,
    },
  });
  emitState({ helper: { status: "ok", message: null, fix: null } });
  assert.equal(banner.hidden, true);
  assert.equal(empty.hidden, false);
  assert.equal(livePolite.textContent, "Helper connected. Waiting for media…");
});

test("initial disconnect exhaustion shows disconnect banner, announces assertively, and recovers via #reconnect", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const {
    banner,
    bannerFix,
    bannerActions,
    copyCommand,
    reconnect,
    empty,
    list,
    livePolite,
    liveAssertive,
    ports,
    connectAttempts,
    disconnectPort,
    setConnectBehavior,
    emitState,
    window: win,
  } = await mountPopup();
  try {
    // Realistic initial DOM visibility matches popup.html.
    assert.equal(banner.hidden, true);
    assert.equal(empty.hidden, true);
    assert.equal(connectAttempts.length, 1);

    setConnectBehavior(() => {
      throw new Error("Service worker unavailable");
    });
    disconnectPort(ports[0]);

    // Exhaust all 10 retries (100+200+400+800+1600+2000*5 = 13,100 ms).
    for (let i = 0; i < 10; i++) {
      t.mock.timers.tick(2000);
    }
    assert.equal(connectAttempts.length, 11);
    assert.equal(banner.hidden, false);
    assert.equal(banner.className, "banner");
    assert.equal(banner.querySelector(".banner-message").textContent, PORT_DISCONNECTED_MESSAGE);
    assert.equal(bannerFix.hidden, true);
    assert.equal(copyCommand.hidden, true);
    assert.equal(bannerActions.hidden, false);
    assert.equal(reconnect.hidden, false);
    assert.equal(empty.hidden, true);
    assert.equal(list.hidden, true);
    assert.equal(liveAssertive.textContent, PORT_DISCONNECTED_MESSAGE);

    // Clicking #reconnect while still unavailable re-announces assertively.
    liveAssertive.textContent = "";
    reconnect.click();
    assert.equal(liveAssertive.textContent, PORT_DISCONNECTED_MESSAGE);

    // Once the service worker recovers, #reconnect opens a new port (no helper restart) and fresh
    // state restores the UI.
    setConnectBehavior(null);
    reconnect.click();
    assert.equal(ports.length, 2);
    assert.deepEqual(ports[1].sent, [{ type: "subscribe", tabId: 7 }]);

    emitState({ helper: { status: "ok", message: null, fix: null }, items: [], downloads: [] });
    assert.equal(banner.hidden, true);
    assert.equal(empty.hidden, false);
    assert.equal(livePolite.textContent, PORT_RECONNECTED_MESSAGE);
  } finally {
    win.dispatch("pagehide");
  }
});

test("after port reconnects run out the banner shows, but controls stay enabled and a click is sent on a new port", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const { doc, list, banner, reconnect, livePolite, liveAssertive, ports, emitState, disconnectPort, setConnectBehavior, window: win } =
    await mountPopup();
  try {
    const state = {
      helper: { status: "ok", message: null, fix: null },
      items: [makeItem("v1", { info: { duration: 120, live: false, drm: false, heights: [1080, 720] } })],
      downloads: [
        makeDownload("dl-active", { state: "downloading", percent: 45 }),
        makeDownload("dl-done", { state: "done", percent: 100, path: "/tmp/video.mp4" }),
      ],
    };
    emitState(state);
    const downloadBtn = getCards(list).find((c) => c.querySelector("button.caret")).querySelector("button.primary");
    downloadBtn.focus();

    setConnectBehavior(() => {
      throw new Error("Service worker unavailable");
    });
    disconnectPort(ports[0]);
    for (let i = 0; i < 10; i++) {
      t.mock.timers.tick(2000);
    }

    assert.equal(banner.hidden, false);
    assert.equal(banner.querySelector(".banner-message").textContent, PORT_DISCONNECTED_MESSAGE);
    assert.equal(reconnect.hidden, false);
    assert.equal(liveAssertive.textContent, PORT_DISCONNECTED_MESSAGE);

    // Nothing is disabled and focus stays put: a click is what reconnects.
    const buttons = Array.from(list.querySelectorAll("button")).filter((b) => !b.hasClass("error-toggle"));
    for (const btn of buttons) assert.equal(btn.getAttribute("disabled"), null, `${btn.textContent || btn.className} disabled`);
    const liveDownloadBtn = getCards(list).find((c) => c.querySelector("button.caret")).querySelector("button.primary");
    assert.equal(doc.activeElement, liveDownloadBtn);

    setConnectBehavior(null);
    liveDownloadBtn.click();
    assert.equal(ports.length, 2);
    assert.deepEqual(ports[1].sent[0], { type: "subscribe", tabId: 7 });
    assert.equal(ports[1].sent[1].type, "download");

    emitState(state);
    assert.equal(banner.hidden, true);
    assert.equal(livePolite.textContent, PORT_RECONNECTED_MESSAGE);
  } finally {
    win.dispatch("pagehide");
  }
});


test("reconnecting banner shows error styling, keeps Try again visible, emits one alert, and stopped shows no install command", async () => {
  const { list, banner, bannerFix, bannerActions, copyCommand, reconnect, empty, livePolite, liveAssertive, sent, emitState } =
    await mountPopup();

  // Start with ok helper, one probing item, and one active download.
  emitState({
    helper: { status: "ok", message: null, fix: null },
    items: [
      {
        key: "https://example.com/probe-1",
        source: "site",
        kind: "site",
        url: "https://example.com/probe-1",
        title: "Probing Video",
        status: "probing",
        error: null,
        drm: false,
        info: null,
      },
    ],
    downloads: [
      {
        downloadId: "dl-active",
        itemKey: "https://example.com/dl-1",
        title: "Active Download",
        state: "downloading",
        percent: 35,
        speed: 1024 * 1024,
        error: null,
        request: { kind: "site", url: "https://example.com/dl-1" },
      },
    ],
  });
  livePolite.textContent = "";
  liveAssertive.textContent = "";

  // Mid-session crash -> reconnecting alongside failed probe and failed download.
  emitState({
    helper: {
      status: "reconnecting",
      message: "The helper stopped unexpectedly (Native host has exited).",
      fix: null,
    },
    items: [
      {
        key: "https://example.com/probe-1",
        source: "site",
        kind: "site",
        url: "https://example.com/probe-1",
        title: "Probing Video",
        status: "failed",
        error: "The helper stopped before this video could be checked.",
        drm: false,
        info: null,
      },
    ],
    downloads: [
      {
        downloadId: "dl-active",
        itemKey: "https://example.com/dl-1",
        title: "Active Download",
        state: "error",
        percent: 35,
        speed: null,
        error: "The helper stopped, so this download stopped.",
        request: { kind: "site", url: "https://example.com/dl-1" },
      },
    ],
  });

  assert.equal(banner.hidden, false);
  assert.equal(banner.className, "banner");
  assert.equal(
    banner.querySelector(".banner-message").textContent,
    "The helper stopped unexpectedly (Native host has exited). Reconnecting…",
  );
  assert.equal(bannerFix.hidden, true);
  assert.equal(copyCommand.hidden, true);
  assert.equal(bannerActions.hidden, false);
  assert.equal(reconnect.hidden, false);
  assert.equal(empty.hidden, true);

  // One assertive crash-recovery alert and zero polite connecting notices.
  assert.equal(
    liveAssertive.textContent,
    "The helper stopped unexpectedly (Native host has exited). Reconnecting…",
  );
  assert.equal(livePolite.textContent, "");

  // Disabled action buttons explain that the helper is reconnecting.
  const retryButtons = Array.from(list.querySelectorAll("button.secondary")).filter(
    (btn) => btn.textContent === "Retry",
  );
  assert.equal(retryButtons.length, 2);
  for (const btn of retryButtons) {
    assert.notEqual(btn.getAttribute("disabled"), null);
    assert.equal(btn.getAttribute("title"), "Reconnecting to helper…");
  }

  // Clicking Try again immediately sends reconnect.
  reconnect.click();
  assert.deepEqual(sent.at(-1), { type: "reconnect" });

  // Exhausted retries -> stopped: no install command (it ran, so reinstalling won't help), Try again stays.
  emitState({
    helper: {
      status: "stopped",
      message: "The helper stopped unexpectedly (Native host has exited).",
      fix: null,
    },
    items: [],
    downloads: [],
  });
  assert.equal(banner.hidden, false);
  assert.equal(banner.className, "banner");
  assert.equal(banner.querySelector(".banner-message").textContent, "The helper stopped unexpectedly (Native host has exited).");
  assert.equal(bannerFix.hidden, true);
  assert.equal(bannerActions.hidden, false);
  assert.equal(copyCommand.hidden, true);
  assert.equal(reconnect.hidden, false);
  assert.equal(liveAssertive.textContent, "The helper stopped unexpectedly (Native host has exited).");

  // Recovery from stopped -> ok hides banner and announces recovery politely.
  emitState({ helper: { status: "ok", message: null, fix: null }, items: [], downloads: [] });
  assert.equal(banner.hidden, true);
  assert.equal(empty.hidden, false);
  assert.equal(livePolite.textContent, "Helper connected. Waiting for media…");
});

test("error card disables Retry with Already downloading tooltip while an active download shares itemKey", async () => {
  const { list, sent, emitState } = await mountPopup();
  const errMatching = makeDownload("d-err", { itemKey: "video-1", state: "error", error: "Network failed" });
  const errOther = makeDownload("d-other", { itemKey: "video-2", state: "error", error: "Other error" });
  const errNullKey = makeDownload("d-null", { itemKey: null, state: "error", error: "No key error" });
  const errEmptyKey = makeDownload("d-empty", { itemKey: "", state: "error", error: "Empty key error" });

  const findRetry = (downloadId) => {
    const card = getCards(list).find((c) => c.querySelector(".title")?.getAttribute("title") === `Video ${downloadId}`);
    return card?.querySelector("button.secondary");
  };

  // Initially no active download: Retry is enabled on all error cards.
  emitState({ downloads: [errMatching, errOther, errNullKey, errEmptyKey] });
  assert.equal(findRetry("d-err").getAttribute("disabled"), null);
  assert.equal(findRetry("d-err").getAttribute("title"), null);

  // Starting an active download for video-1 (and an active download with null itemKey) disables only d-err.
  for (const activeState of ["downloading", "merging", "cancelling"]) {
    const activeMatching = makeDownload("d-act", { itemKey: "video-1", state: activeState });
    const activeNullKey = makeDownload("d-act-null", { itemKey: null, state: "downloading" });
    emitState({ downloads: [activeMatching, activeNullKey, errMatching, errOther, errNullKey, errEmptyKey] });

    const matchingRetry = findRetry("d-err");
    assert.equal(matchingRetry.getAttribute("disabled"), "", `Retry should be disabled during ${activeState}`);
    assert.equal(matchingRetry.getAttribute("title"), "Already downloading");
    matchingRetry.click();
    assert.equal(sent.filter((m) => m.type === "retry").length, 0);

    // Unrelated error cards and falsy itemKeys stay enabled.
    for (const id of ["d-other", "d-null", "d-empty"]) {
      const btn = findRetry(id);
      assert.equal(btn.getAttribute("disabled"), null, `Retry on ${id} should stay enabled during ${activeState}`);
      assert.equal(btn.getAttribute("title"), null);
    }
  }
});

test("helper-unavailable tooltip takes precedence over Already downloading on error cards", async () => {
  const { list, sent, emitState } = await mountPopup();
  const active = makeDownload("d-act", { itemKey: "video-1", state: "downloading" });
  const err = makeDownload("d-err", { itemKey: "video-1", state: "error", error: "Network failed" });

  const findRetry = () => {
    const card = getCards(list).find((c) => c.querySelector(".title")?.getAttribute("title") === "Video d-err");
    return card?.querySelector("button.secondary");
  };

  emitState({
    helper: { status: "missing", message: "Helper not installed", fix: "./install.sh" },
    downloads: [active, err],
  });
  assert.equal(findRetry().getAttribute("disabled"), "");
  assert.equal(findRetry().getAttribute("title"), "Helper unavailable");
  findRetry().click();
  assert.equal(sent.filter((m) => m.type === "retry").length, 0);

  emitState({
    helper: { status: "connecting", message: null, fix: null },
    downloads: [active, err],
  });
  assert.equal(findRetry().getAttribute("disabled"), "");
  assert.equal(findRetry().getAttribute("title"), "Connecting to helper…");

  // Once helper is ready while active download is still running, tooltip switches to Already downloading.
  emitState({
    helper: { status: "ok", message: null, fix: null },
    downloads: [active, err],
  });
  assert.equal(findRetry().getAttribute("disabled"), "");
  assert.equal(findRetry().getAttribute("title"), "Already downloading");
});

test("error card re-enables Retry when matching active download completes or is cancelled", async () => {
  const { list, sent, emitState } = await mountPopup();
  const active = makeDownload("d-act", { itemKey: "video-1", state: "downloading" });
  const err = makeDownload("d-err", { itemKey: "video-1", state: "error", error: "Network failed" });

  const findRetry = () => {
    const card = getCards(list).find((c) => c.querySelector(".title")?.getAttribute("title") === "Video d-err");
    return card?.querySelector("button.secondary");
  };

  // Active download running -> Retry disabled.
  emitState({ downloads: [active, err] });
  assert.equal(findRetry().getAttribute("disabled"), "");
  assert.equal(findRetry().getAttribute("title"), "Already downloading");

  // Active download finishes (done) -> Retry re-enabled.
  emitState({ downloads: [makeDownload("d-act", { itemKey: "video-1", state: "done", path: "/tmp/v.mp4" }), err] });
  assert.equal(findRetry().getAttribute("disabled"), null);
  assert.equal(findRetry().getAttribute("title"), null);

  // Another active download starts -> disabled again.
  emitState({ downloads: [makeDownload("d-act-2", { itemKey: "video-1", state: "downloading" }), err] });
  assert.equal(findRetry().getAttribute("disabled"), "");
  assert.equal(findRetry().getAttribute("title"), "Already downloading");

  // Active download is cancelled (removed from downloads) -> Retry re-enabled and functional.
  emitState({ downloads: [err] });
  const retryBtn = findRetry();
  assert.equal(retryBtn.getAttribute("disabled"), null);
  assert.equal(retryBtn.getAttribute("title"), null);
  retryBtn.click();
  assert.deepEqual(sent.filter((m) => m.type === "retry"), [{ type: "retry", downloadId: "d-err" }]);
});

test("the second click of a double-click on Retry does not cancel the retried download it just started", async (t) => {
  t.mock.timers.enable({ apis: ["Date"], now: 1_000_000 });
  const { doc, list, sent, emitState } = await mountPopup();
  emitState({ downloads: [makeDownload("d-err", { itemKey: "a", state: "error", error: "Network failed" })] });
  const retryBtn = getCards(list)[0].querySelector("button.secondary");
  retryBtn.focus();
  retryBtn.click();

  // The background replaces the error row with a new active download for itemKey "a".
  emitState({ downloads: [makeDownload("d-retried", { itemKey: "a", state: "downloading" })] });
  const cancelBtn = getCards(list)[0].querySelector("button.danger");
  assert.equal(doc.activeElement, cancelBtn);

  t.mock.timers.tick(200);
  cancelBtn.click();
  assert.equal(sent.filter((m) => m.type === "cancel").length, 0);

  t.mock.timers.tick(1000);
  getCards(list)[0].querySelector("button.danger").click();
  assert.deepEqual(sent.filter((m) => m.type === "cancel"), [{ type: "cancel", downloadId: "d-retried" }]);
});

test("done, error, and cancelling download renders do not create unused cancel elements", async () => {
  const { list, counts, resetCounts, emitState } = await mountPopup();
  const countElements = (node) =>
    1 + node.children.reduce((sum, child) => sum + countElements(child), 0);

  resetCounts();
  emitState({
    downloads: [
      makeDownload("d-done", { state: "done", path: "/tmp/video.mp4" }),
      makeDownload("d-err", { state: "error", error: "Network failed" }),
      makeDownload("d-cancelling", { state: "cancelling", percent: 40 }),
    ],
  });

  const mountedElements = getSections(list).reduce((sum, section) => sum + countElements(section), 0);
  assert.equal(counts.createElement, mountedElements);

  const cards = getCards(list);
  assert.equal(cards.length, 3);

  const cancellingCard = cards.find((c) => c.querySelector(".title")?.getAttribute("title") === "Video d-cancelling");
  assert.equal(cancellingCard.querySelector("button.danger")?.textContent, "Cancelling…");

  const doneCard = cards.find((c) => c.querySelector(".title")?.getAttribute("title") === "Video d-done");
  assert.equal(doneCard.querySelector(".status-saved")?.textContent, "Saved");
  assert.equal(doneCard.querySelector("button.reveal")?.textContent, "Show in folder");
  assert.equal(doneCard.querySelector("button.danger"), null);

  const errorCard = cards.find((c) => c.querySelector(".title")?.getAttribute("title") === "Video d-err");
  assert.equal(errorCard.querySelector(".error")?.textContent, "Network failed");
  assert.equal(errorCard.querySelector("button.secondary")?.textContent, "Retry");
  assert.equal(errorCard.querySelector("button.danger"), null);
});
