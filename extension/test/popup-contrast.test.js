import { readFileSync } from "node:fs";
import { test } from "node:test";
import assert from "node:assert/strict";

const rawCss = readFileSync(new URL("../popup/popup.css", import.meta.url), "utf8");
const css = rawCss.replace(/\/\*[\s\S]*?\*\//g, "");

const WCAG_AA_NORMAL_TEXT = 4.5;
const WCAG_AA_NON_TEXT = 3.0;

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

function parseRootTokens(source) {
  const rootBlock = extractBlock(source, /(?:^|\n)\s*:root\s*\{/);
  const tokens = new Map();
  for (const match of rootBlock.matchAll(/(--[a-z0-9-]+)\s*:\s*([^;]+);/gi)) {
    tokens.set(match[1].trim(), match[2].trim());
  }
  return tokens;
}

function getProperty(block, propertyRegex) {
  const match = propertyRegex.exec(block);
  assert.ok(match, `Expected property matching ${propertyRegex} in CSS block:\n${block}`);
  return match[1].trim();
}

function resolveColor(value, tokens) {
  const varMatch = /^var\(\s*(--[a-z0-9-]+)\s*(?:,[^)]+)?\)$/i.exec(value);
  const resolved = varMatch ? tokens.get(varMatch[1]) : value;
  assert.ok(resolved, `Could not resolve CSS color value "${value}"`);
  const hexMatch = /^#([0-9a-f]{3}|[0-9a-f]{6})$/i.exec(resolved);
  assert.ok(hexMatch, `Expected hex color for "${value}", got "${resolved}"`);
  return `#${hexMatch[1].toLowerCase()}`;
}

function parseHexColor(hex) {
  let raw = hex.slice(1);
  if (raw.length === 3) {
    raw = raw.split("").map((ch) => ch + ch).join("");
  }
  return [
    Number.parseInt(raw.slice(0, 2), 16),
    Number.parseInt(raw.slice(2, 4), 16),
    Number.parseInt(raw.slice(4, 6), 16),
  ];
}

function relativeLuminance(hex) {
  const [r, g, b] = parseHexColor(hex).map((channel) => {
    const srgb = channel / 255;
    return srgb <= 0.03928 ? srgb / 12.92 : ((srgb + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

function contrastRatio(fgHex, bgHex) {
  const l1 = relativeLuminance(fgHex);
  const l2 = relativeLuminance(bgHex);
  const lighter = Math.max(l1, l2);
  const darker = Math.min(l1, l2);
  return (lighter + 0.05) / (darker + 0.05);
}

const tokens = parseRootTokens(css);

test("popup.css defines dedicated --error-text token and explicit foreground colors for .tag.live and .pct", () => {
  assert.ok(tokens.has("--error-text"), "Expected :root to define --error-text");

  const errorBlock = extractBlock(css, /(?:^|\n)\s*\.error\s*\{/);
  const errorColor = getProperty(errorBlock, /(?:^|[;\s])color\s*:\s*([^;]+)/i);
  assert.equal(errorColor, "var(--error-text)");

  assert.ok(tokens.has("--success-text"), "Expected :root to define --success-text");
  const savedBlock = extractBlock(css, /(?:^|\n)\s*\.status-saved\s*\{/);
  const savedColor = getProperty(savedBlock, /(?:^|[;\s])color\s*:\s*([^;]+)/i);
  assert.equal(savedColor, "var(--success-text)");

  const liveTagBlock = extractBlock(css, /(?:^|\n)\s*\.tag\.live\s*\{/);
  const liveTagColor = getProperty(liveTagBlock, /(?:^|[;\s])color\s*:\s*([^;]+)/i);
  assert.match(liveTagColor, /^#(?:fff|ffffff)$/i);

  const pctBlock = extractBlock(css, /(?:^|\n)\s*\.pct\s*\{/);
  const pctColor = getProperty(pctBlock, /(?:^|[;\s])color\s*:\s*([^;]+)/i);
  assert.match(pctColor, /^#(?:fff|ffffff)$/i);
});

test("popup.css meets WCAG 2.1 AA (4.5:1) contrast for all button, hover, badge, progress, and error pairs", () => {
  const buttonBlock = extractBlock(css, /(?:^|\n)\s*button\s*\{/);
  const buttonFg = resolveColor(getProperty(buttonBlock, /(?:^|[;\s])color\s*:\s*([^;]+)/i), tokens);

  const ruleBg = (selectorRegex) => {
    const block = extractBlock(css, selectorRegex);
    return resolveColor(getProperty(block, /(?:^|[;\s])background(?:-color)?\s*:\s*([^;]+)/i), tokens);
  };
  const ruleFg = (selectorRegex) => {
    const block = extractBlock(css, selectorRegex);
    return resolveColor(getProperty(block, /(?:^|[;\s])color\s*:\s*([^;]+)/i), tokens);
  };

  const pairs = [
    { name: ".primary default", fg: buttonFg, bg: ruleBg(/(?:^|\n)\s*\.primary\s*\{/) },
    { name: ".primary:not(:disabled):hover", fg: buttonFg, bg: ruleBg(/(?:^|\n)\s*\.primary:not\(:disabled\):hover\s*\{/) },
    { name: ".danger default", fg: buttonFg, bg: ruleBg(/(?:^|\n)\s*\.danger\s*\{/) },
    { name: ".danger:not(:disabled):hover", fg: buttonFg, bg: ruleBg(/(?:^|\n)\s*\.danger:not\(:disabled\):hover\s*\{/) },
    { name: ".menu button:hover", fg: buttonFg, bg: ruleBg(/(?:^|\n)\s*\.menu\s+button:hover\s*\{/) },
    { name: ".tag.live badge", fg: ruleFg(/(?:^|\n)\s*\.tag\.live\s*\{/), bg: ruleBg(/(?:^|\n)\s*\.tag\.live\s*\{/) },
    { name: ".pct over .fill", fg: ruleFg(/(?:^|\n)\s*\.pct\s*\{/), bg: ruleBg(/(?:^|\n)\s*\.fill\s*\{/) },
    { name: ".pct over .bar (--track)", fg: ruleFg(/(?:^|\n)\s*\.pct\s*\{/), bg: ruleBg(/(?:^|\n)\s*\.bar\s*\{/) },
    { name: ".error on .card", fg: ruleFg(/(?:^|\n)\s*\.error\s*\{/), bg: ruleBg(/(?:^|\n)\s*\.card\s*\{/) },
    { name: ".error on .card:hover", fg: ruleFg(/(?:^|\n)\s*\.error\s*\{/), bg: ruleBg(/(?:^|\n)\s*\.card:hover\s*\{/) },
    { name: ".status-saved on .card", fg: ruleFg(/(?:^|\n)\s*\.status-saved\s*\{/), bg: ruleBg(/(?:^|\n)\s*\.card\s*\{/) },
    { name: ".status-saved on .card:hover", fg: ruleFg(/(?:^|\n)\s*\.status-saved\s*\{/), bg: ruleBg(/(?:^|\n)\s*\.card:hover\s*\{/) },
  ];

  for (const { name, fg, bg } of pairs) {
    const ratio = contrastRatio(fg, bg);
    assert.ok(
      ratio >= WCAG_AA_NORMAL_TEXT,
      `Expected ${name} (${fg} on ${bg}) contrast >= ${WCAG_AA_NORMAL_TEXT}:1, got ${ratio.toFixed(2)}:1`,
    );
  }
});

test("popup.css meets WCAG 2.2 SC 1.4.11 (3:1) non-text contrast for progress bar fill, track, border, and stripes", () => {
  const ruleBg = (selectorRegex) => {
    const block = extractBlock(css, selectorRegex);
    return resolveColor(getProperty(block, /(?:^|[;\s])background(?:-color)?\s*:\s*([^;]+)/i), tokens);
  };
  const ruleBorderColor = (selectorRegex) => {
    const block = extractBlock(css, selectorRegex);
    const borderValue = getProperty(block, /(?:^|[;\s])border\s*:\s*([^;]+)/i);
    const colorMatch = /(var\(--[a-z0-9-]+\)|#[0-9a-f]{3,6})\s*$/i.exec(borderValue);
    assert.ok(colorMatch, `Expected color in border declaration "${borderValue}"`);
    return resolveColor(colorMatch[1], tokens);
  };

  const trackBg = ruleBg(/(?:^|\n)\s*\.bar\s*\{/);
  const fillBg = ruleBg(/(?:^|\n)\s*\.fill\s*\{/);
  const barBorder = ruleBorderColor(/(?:^|\n)\s*\.bar\s*\{/);
  const cardBg = ruleBg(/(?:^|\n)\s*\.card\s*\{/);
  const cardHoverBg = ruleBg(/(?:^|\n)\s*\.card:hover\s*\{/);

  const nonTextPairs = [
    { name: ".fill on .bar (--track)", fg: fillBg, bg: trackBg },
    { name: ".bar border on .card", fg: barBorder, bg: cardBg },
    { name: ".bar border on .card:hover", fg: barBorder, bg: cardHoverBg },
    { name: ".bar border on .bar (--track)", fg: barBorder, bg: trackBg },
  ];

  for (const { name, fg, bg } of nonTextPairs) {
    const ratio = contrastRatio(fg, bg);
    assert.ok(
      ratio >= WCAG_AA_NON_TEXT,
      `Expected ${name} (${fg} on ${bg}) contrast >= ${WCAG_AA_NON_TEXT}:1, got ${ratio.toFixed(2)}:1`,
    );
  }

  const mediaBlock = extractBlock(css, /@media\s*\(\s*prefers-reduced-motion\s*:\s*reduce\s*\)\s*\{/);
  const indeterminateBlock = extractBlock(mediaBlock, /\.bar\.indeterminate\s+\.fill\s*\{/);
  const gradientValue = getProperty(indeterminateBlock, /(?:^|[;\s])background-image\s*:\s*([^;]+)/i);
  assert.match(gradientValue, /repeating-linear-gradient\s*\(/i);

  const stripeTokens = [...gradientValue.matchAll(/(var\(--[a-z0-9-]+\)|#[0-9a-f]{3,6})/gi)].map((m) =>
    resolveColor(m[1], tokens),
  );
  const uniqueStripeColors = [...new Set(stripeTokens)];
  assert.ok(uniqueStripeColors.length >= 2, `Expected at least 2 alternating stripe colors, got ${uniqueStripeColors}`);

  const pctBlock = extractBlock(css, /(?:^|\n)\s*\.pct\s*\{/);
  const pctFg = resolveColor(getProperty(pctBlock, /(?:^|[;\s])color\s*:\s*([^;]+)/i), tokens);

  // The stripes are the only cue that the bar is indeterminate, so they must be distinguishable
  // from each other; otherwise the static full-width bar reads as 100% complete.
  for (let i = 0; i < uniqueStripeColors.length; i++) {
    for (let j = i + 1; j < uniqueStripeColors.length; j++) {
      const stripeRatio = contrastRatio(uniqueStripeColors[i], uniqueStripeColors[j]);
      assert.ok(
        stripeRatio >= WCAG_AA_NON_TEXT,
        `Expected reduced-motion stripes (${uniqueStripeColors[i]} vs ${uniqueStripeColors[j]}) contrast >= ${WCAG_AA_NON_TEXT}:1, got ${stripeRatio.toFixed(2)}:1`,
      );
    }
  }

  for (const stripeColor of uniqueStripeColors) {
    const textRatio = contrastRatio(pctFg, stripeColor);
    assert.ok(
      textRatio >= WCAG_AA_NORMAL_TEXT,
      `Expected .pct (${pctFg}) over reduced-motion stripe (${stripeColor}) contrast >= ${WCAG_AA_NORMAL_TEXT}:1, got ${textRatio.toFixed(2)}:1`,
    );
  }
});

test("prefers-reduced-motion does not dim .bar.indeterminate .fill opacity below 1", () => {
  const mediaBlock = extractBlock(css, /@media\s*\(\s*prefers-reduced-motion\s*:\s*reduce\s*\)\s*\{/);
  const indeterminateBlock = extractBlock(mediaBlock, /\.bar\.indeterminate\s+\.fill\s*\{/);
  const opacityMatch = /(?:^|[;\s])opacity\s*:\s*([^;]+)/i.exec(indeterminateBlock);
  if (opacityMatch) {
    const parsedOpacity = Number.parseFloat(opacityMatch[1].trim());
    assert.ok(
      Number.isFinite(parsedOpacity) && parsedOpacity >= 1,
      `Expected .bar.indeterminate .fill opacity >= 1 under reduced motion, got ${opacityMatch[1].trim()}`,
    );
  }
});
