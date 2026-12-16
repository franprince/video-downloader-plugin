import { test } from "node:test";
import assert from "node:assert/strict";
import { buildSections } from "../lib/rows.js";

const a = { key: "a" };
const b = { key: "b" };

test("active downloads first, then un-hidden tab items, then finished downloads", () => {
  const dA = { downloadId: "1", itemKey: "a", state: "downloading" };
  const dZ = { downloadId: "2", itemKey: "z", state: "done" };
  assert.deepEqual(buildSections([a, b], [dA, dZ]), [
    { id: "active", title: "Active downloads", rows: [{ rowKind: "download", download: dA }] },
    { id: "tab", title: "On this tab", rows: [{ rowKind: "item", item: b }] },
    { id: "recent", title: "Recent downloads", rows: [{ rowKind: "download", download: dZ }] },
  ]);
});

test("an error download doesn't hide its item and appears in recent downloads after tab items", () => {
  const dA = { downloadId: "1", itemKey: "a", state: "error" };
  const dZ = { downloadId: "2", itemKey: "z", state: "done" };
  assert.deepEqual(buildSections([a, b], [dA, dZ]), [
    {
      id: "tab",
      title: "On this tab",
      rows: [
        { rowKind: "item", item: a },
        { rowKind: "item", item: b },
      ],
    },
    {
      id: "recent",
      title: "Recent downloads",
      rows: [
        { rowKind: "download", download: dA },
        { rowKind: "download", download: dZ },
      ],
    },
  ]);
});

test("merging and done hide the item and split across active and recent sections", () => {
  const dA = { downloadId: "1", itemKey: "a", state: "merging" };
  const dB = { downloadId: "2", itemKey: "b", state: "done" };
  const sections = buildSections([a, b], [dA, dB]);
  assert.deepEqual(sections, [
    { id: "active", title: "Active downloads", rows: [{ rowKind: "download", download: dA }] },
    { id: "recent", title: "Recent downloads", rows: [{ rowKind: "download", download: dB }] },
  ]);
});

test("buildSections orders Active downloads, On this tab, Recent downloads and omits empty sections", () => {
  const dActive = { downloadId: "1", itemKey: "x", state: "downloading" };
  const dMerge = { downloadId: "2", itemKey: "y", state: "merging" };
  const dDone = { downloadId: "3", itemKey: "z", state: "done" };
  const dErr = { downloadId: "4", itemKey: "w", state: "error" };

  assert.deepEqual(buildSections([a], [dActive, dDone, dMerge, dErr]), [
    {
      id: "active",
      title: "Active downloads",
      rows: [
        { rowKind: "download", download: dActive },
        { rowKind: "download", download: dMerge },
      ],
    },
    {
      id: "tab",
      title: "On this tab",
      rows: [{ rowKind: "item", item: a }],
    },
    {
      id: "recent",
      title: "Recent downloads",
      rows: [
        { rowKind: "download", download: dDone },
        { rowKind: "download", download: dErr },
      ],
    },
  ]);

  assert.deepEqual(buildSections([], []), []);
  assert.deepEqual(buildSections([a], []), [
    { id: "tab", title: "On this tab", rows: [{ rowKind: "item", item: a }] },
  ]);
  assert.deepEqual(buildSections([a], [dDone]), [
    { id: "tab", title: "On this tab", rows: [{ rowKind: "item", item: a }] },
    { id: "recent", title: "Recent downloads", rows: [{ rowKind: "download", download: dDone }] },
  ]);
});

test("cancelling download stays in active downloads and hides its tab item", () => {
  const dCancelling = { downloadId: "1", itemKey: "a", state: "cancelling" };
  assert.deepEqual(buildSections([a, b], [dCancelling]), [
    {
      id: "active",
      title: "Active downloads",
      rows: [{ rowKind: "download", download: dCancelling }],
    },
    {
      id: "tab",
      title: "On this tab",
      rows: [{ rowKind: "item", item: b }],
    },
  ]);
});
