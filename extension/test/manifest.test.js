import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { test } from "node:test";
import assert from "node:assert/strict";

const ROOT_DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
const manifest = JSON.parse(readFileSync(path.join(ROOT_DIR, "extension/manifest.json"), "utf8"));
const pkg = JSON.parse(readFileSync(path.join(ROOT_DIR, "package.json"), "utf8"));

test("manifest declares split incognito mode", () => {
  assert.equal(manifest.incognito, "split");
});

test("manifest and package.json declare matching extension versions", () => {
  assert.match(manifest.version, /^\d+\.\d+\.\d+$/);
  assert.equal(manifest.version, pkg.version);
});
