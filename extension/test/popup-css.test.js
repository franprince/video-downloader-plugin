import { readFileSync } from "node:fs";
import { test } from "node:test";
import assert from "node:assert/strict";

const css = readFileSync(new URL("../popup/popup.css", import.meta.url), "utf8");

function extractBlock(source, headerRegex) {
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

test("button:focus-visible defines a high-contrast outline and offset", () => {
  const block = extractBlock(css, /(?:^|\n)\s*button:focus-visible\s*\{/);
  assert.match(block, /\boutline\s*:\s*2px\s+solid\s+#(?:ffffff|fff)\b/i);
  assert.match(block, /\boutline-offset\s*:\s*2px\b/i);
});

test(".split button:focus-visible lifts focused split buttons above siblings", () => {
  const block = extractBlock(css, /\.split\s+button:focus-visible\s*\{/);
  assert.match(block, /\bposition\s*:\s*relative\b/i);
  assert.match(block, /\bz-index\s*:\s*1\b/i);
});

test("prefers-reduced-motion disables .fill transitions and indeterminate slide animation", () => {
  const mediaBlock = extractBlock(css, /@media\s*\(\s*prefers-reduced-motion\s*:\s*reduce\s*\)\s*\{/);

  const fillBlock = extractBlock(mediaBlock, /(?:^|\n)\s*\.fill\s*\{/);
  assert.match(fillBlock, /\btransition\s*:\s*none\b/i);

  const indeterminateBlock = extractBlock(mediaBlock, /\.bar\.indeterminate\s+\.fill\s*\{/);
  assert.match(indeterminateBlock, /\banimation\s*:\s*none\b/i);
  assert.match(indeterminateBlock, /\bleft\s*:\s*0\b/i);
  assert.match(indeterminateBlock, /\bwidth\s*:\s*100%\s*(?:;|$)/i);
  assert.match(indeterminateBlock, /\bopacity\s*:\s*0?\.\d+\b/i);
});
