import { test } from "node:test";
import assert from "node:assert/strict";
import { buildRows } from "../lib/rows.js";

const a = { key: "a" };
const b = { key: "b" };

test("downloads first, then items without an active or finished download", () => {
  const dA = { downloadId: "1", itemKey: "a", state: "downloading" };
  const dZ = { downloadId: "2", itemKey: "z", state: "done" };
  assert.deepEqual(buildRows([a, b], [dA, dZ]), [
    { rowKind: "download", download: dA },
    { rowKind: "download", download: dZ },
    { rowKind: "item", item: b },
  ]);
});

test("an error download doesn't hide its item", () => {
  const dA = { downloadId: "1", itemKey: "a", state: "error" };
  const dZ = { downloadId: "2", itemKey: "z", state: "done" };
  assert.deepEqual(buildRows([a, b], [dA, dZ]), [
    { rowKind: "download", download: dA },
    { rowKind: "download", download: dZ },
    { rowKind: "item", item: a },
    { rowKind: "item", item: b },
  ]);
});

test("merging and done hide the item", () => {
  const rows = buildRows([a, b], [{ downloadId: "1", itemKey: "a", state: "merging" }, { downloadId: "2", itemKey: "b", state: "done" }]);
  assert.deepEqual(rows.map((r) => r.rowKind), ["download", "download"]);
});
