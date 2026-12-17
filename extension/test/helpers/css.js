import { readFileSync } from "node:fs";
import assert from "node:assert/strict";

export function stripCssComments(source) {
  return source.replace(/\/\*[\s\S]*?\*\//g, "");
}

export function readPopupCss({ stripComments = false } = {}) {
  const css = readFileSync(new URL("../../popup/popup.css", import.meta.url), "utf8");
  return stripComments ? stripCssComments(css) : css;
}

export function extractBlock(source, headerRegex) {
  const match = headerRegex.exec(source);
  assert.ok(match, `Expected CSS block matching ${headerRegex}`);
  const openBraceIndex = source.indexOf("{", match.index);
  assert.notEqual(openBraceIndex, -1, `Expected opening brace for ${headerRegex}`);

  let depth = 0;
  for (let i = openBraceIndex; i < source.length; i++) {
    if (source[i] === "{") depth++;
    else if (source[i] === "}") {
      depth--;
      if (depth === 0) return source.slice(openBraceIndex + 1, i);
    }
  }
  assert.fail(`Unclosed CSS block matching ${headerRegex}`);
}
