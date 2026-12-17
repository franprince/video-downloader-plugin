import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import * as popupState from "../lib/popup-state.js";
import * as request from "../lib/request.js";
import * as tabId from "../lib/tab-id.js";
import * as thumbnail from "../lib/thumbnail.js";
import * as url from "../lib/url.js";

const EXTENSION_DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const POPUP_ENTRY = path.join(EXTENSION_DIR, "popup/popup.js");

function stripComments(source) {
  return source
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .replace(/(^|[^:\\])\/\/[^\n]*/g, "$1");
}

function staticSpecifiers(source) {
  const cleaned = stripComments(source);
  const specifiers = [];
  const pattern =
    /\b(?:import|export)\s+(?:[^"'`]*?\bfrom\s+)?(["'])([^"']+)\1/g;
  for (const match of cleaned.matchAll(pattern)) {
    specifiers.push(match[2]);
  }
  return specifiers;
}

function walkStaticModuleGraph(entryPath) {
  const visited = new Set();
  const queue = [path.resolve(entryPath)];

  while (queue.length > 0) {
    const filePath = queue.shift();
    if (visited.has(filePath)) continue;
    visited.add(filePath);

    const source = readFileSync(filePath, "utf8");
    for (const specifier of staticSpecifiers(source)) {
      if (!specifier.startsWith(".")) continue;
      const resolved = path.resolve(path.dirname(filePath), specifier);
      if (!visited.has(resolved)) queue.push(resolved);
    }
  }

  return new Set(
    [...visited].map((filePath) => path.relative(EXTENSION_DIR, filePath).split(path.sep).join("/")),
  );
}

test("popup static ES module graph excludes psl-data.js, request.js, and popup-state.js", () => {
  const graph = walkStaticModuleGraph(POPUP_ENTRY);

  assert.ok(graph.has("popup/popup.js"), "graph should include popup/popup.js");
  assert.ok(graph.has("lib/url.js"), "graph should include lib/url.js");
  assert.ok(graph.has("lib/thumbnail.js"), "graph should include lib/thumbnail.js");
  assert.ok(graph.has("lib/tab-id.js"), "graph should include lib/tab-id.js");

  for (const forbidden of ["lib/psl-data.js", "lib/request.js", "lib/popup-state.js"]) {
    assert.equal(
      graph.has(forbidden),
      false,
      `popup static import graph must not reach ${forbidden} (got: ${[...graph].sort().join(", ")})`,
    );
  }
});

test("url.js, thumbnail.js, and tab-id.js are leaf modules with no static imports", () => {
  assert.deepEqual([...walkStaticModuleGraph(path.join(EXTENSION_DIR, "lib/url.js"))], ["lib/url.js"]);
  assert.deepEqual(
    [...walkStaticModuleGraph(path.join(EXTENSION_DIR, "lib/thumbnail.js"))],
    ["lib/thumbnail.js"],
  );
  assert.deepEqual(
    [...walkStaticModuleGraph(path.join(EXTENSION_DIR, "lib/tab-id.js"))],
    ["lib/tab-id.js"],
  );
});

test("request.js and popup-state.js re-export the extracted helpers identically", () => {
  assert.strictEqual(request.parseHttpUrl, url.parseHttpUrl);
  assert.strictEqual(request.isLocalOrPrivateUrl, url.isLocalOrPrivateUrl);
  assert.strictEqual(popupState.safeThumbnailDataUrl, thumbnail.safeThumbnailDataUrl);
  assert.strictEqual(popupState.validateTabId, tabId.validateTabId);
});
