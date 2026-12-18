import { test } from "node:test";
import assert from "node:assert/strict";
import { extractBlock, readPopupCss, stripCssComments } from "./helpers/css.js";

const css = readPopupCss();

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

test("#list:focus-visible defines a high-contrast outline and offset", () => {
  const block = extractBlock(css, /(?:^|\n)\s*#list:focus-visible\s*\{/);
  assert.match(block, /\boutline\s*:\s*2px\s+solid\s+#(?:ffffff|fff)\b/i);
  assert.match(block, /\boutline-offset\s*:\s*2px\b/i);
});

test("prefers-reduced-motion disables .fill transitions and indeterminate slide animation", () => {
  const mediaBlock = extractBlock(css, /@media\s*\(\s*prefers-reduced-motion\s*:\s*reduce\s*\)\s*\{/);

  const fillBlock = extractBlock(mediaBlock, /(?:^|\n)\s*\.fill\s*\{/);
  assert.match(fillBlock, /\btransition\s*:\s*none\b/i);

  const indeterminateBlock = extractBlock(mediaBlock, /\.bar\.indeterminate\s+\.fill\s*\{/);
  assert.match(indeterminateBlock, /\banimation\s*:\s*none\b/i);
  assert.match(indeterminateBlock, /\bleft\s*:\s*0\b/i);
  assert.match(indeterminateBlock, /\bwidth\s*:\s*100%\s*(?:;|$)/i);
  assert.match(indeterminateBlock, /\btransform\s*:\s*none\b/i);
  assert.match(indeterminateBlock, /\bbackground-image\s*:\s*repeating-linear-gradient\(/i);
  assert.doesNotMatch(indeterminateBlock, /\bopacity\s*:\s*0?\.\d+\b/i);
});

test("progress bars composite with CSS transforms and layout/paint containment", () => {
  const barBlock = extractBlock(css, /(?:^|\n)\s*\.bar\s*\{/);
  assert.match(barBlock, /\bcontain\s*:\s*layout\s+paint\b/i);

  const fillBlock = extractBlock(css, /(?:^|\n)\s*\.fill\s*\{/);
  assert.match(fillBlock, /\bwidth\s*:\s*100%\s*(?:;|$)/i);
  assert.match(fillBlock, /\btransform-origin\s*:\s*left\s+center\b/i);
  assert.match(fillBlock, /\btransition\s*:\s*transform\s+0\.3s\b/i);
  assert.match(fillBlock, /\bwill-change\s*:\s*transform\b/i);
  assert.doesNotMatch(fillBlock, /\btransition\s*:[^;]*\bwidth\b/i);

  const indeterminateBlock = extractBlock(css, /(?:^|\n)\s*\.bar\.indeterminate\s+\.fill\s*\{/);
  assert.match(indeterminateBlock, /\bleft\s*:\s*0\b/i);
  assert.match(indeterminateBlock, /\bwidth\s*:\s*35%\s*(?:;|$)/i);
  assert.match(indeterminateBlock, /\banimation\s*:\s*slide\s+1\.2s\s+ease-in-out\s+infinite\b/i);
  assert.match(indeterminateBlock, /\bwill-change\s*:\s*transform\b/i);

  const slideBlock = extractBlock(css, /@keyframes\s+slide\s*\{/);
  assert.match(slideBlock, /\btransform\s*:\s*translateX\(-100%\)/i);
  assert.match(slideBlock, /\btransform\s*:\s*translateX\(285\.714%\)/i);
  assert.doesNotMatch(slideBlock, /\bleft\s*:/i);
});

test(".banner.connecting uses calm card styling without an error border", () => {
  const block = extractBlock(css, /\.banner\.connecting\s*\{/);
  assert.match(block, /\bbackground\s*:\s*var\(--card\)/i);
  assert.match(block, /\bborder-color\s*:\s*transparent\b/i);
});

test(".banner code wraps at word boundaries without word-break: break-all", () => {
  const block = extractBlock(css, /\.banner\s+code\s*\{/);
  assert.match(block, /\boverflow-wrap\s*:\s*anywhere\b/i);
  assert.doesNotMatch(block, /\bword-break\s*:\s*break-all\b/i);
});

test(".actions .reveal right-aligns Show in folder", () => {
  const block = extractBlock(css, /\.actions\s+\.reveal\s*\{/);
  assert.match(block, /\bmargin-left\s*:\s*auto\b/i);
});

test(".error spans full row width by default without a .actions.has-error-details override", () => {
  const block = extractBlock(css, /(?:^|\n)\s*\.error\s*\{/);
  assert.match(block, /\bflex\s*:\s*1\s+1\s+100%\s*(?:;|$)/i);
  assert.doesNotMatch(css, /\.actions\.has-error-details\b/);
});

test(".error.expanded removes the two-line clamp inline", () => {
  const block = extractBlock(css, /\.error\.expanded\s*\{/);
  assert.match(block, /\bdisplay\s*:\s*block\b/i);
  assert.match(block, /-webkit-line-clamp\s*:\s*unset\b/i);
  assert.match(block, /\boverflow\s*:\s*visible\b/i);
});

function parsePx(block, property) {
  const match = new RegExp(`\\b${property}\\s*:\\s*(\\d+(?:\\.\\d+)?)px\\b`, "i").exec(block);
  assert.ok(match, `Expected ${property} in px inside CSS block:\n${block}`);
  return Number(match[1]);
}

test("base button rule enforces at least 24x24px target size with standard rounded corners", () => {
  const block = extractBlock(css, /(?:^|\n)\s*button\s*\{/);
  assert.ok(parsePx(block, "min-width") >= 24);
  assert.ok(parsePx(block, "min-height") >= 24);
  assert.equal(parsePx(block, "border-radius"), 6);
});

test(".split separates Download and .caret with a gap and keeps uniform rounded corners", () => {
  const splitBlock = extractBlock(css, /(?:^|\n)\s*\.split\s*\{/);
  assert.match(splitBlock, /\bdisplay\s*:\s*flex\b/i);
  assert.ok(parsePx(splitBlock, "gap") >= 4);

  assert.doesNotMatch(css, /\.split\s+\.primary:first-child\s*\{/);

  const caretBlock = extractBlock(css, /\.split\s+\.caret\s*\{/);
  assert.match(caretBlock, /\bdisplay\s*:\s*(?:inline-)?flex\b/i);
  assert.match(caretBlock, /\balign-items\s*:\s*center\b/i);
  assert.match(caretBlock, /\bjustify-content\s*:\s*center\b/i);
  assert.ok(parsePx(caretBlock, "min-width") >= 24);
  assert.ok(parsePx(caretBlock, "min-height") >= 24);
  assert.doesNotMatch(caretBlock, /\bborder-left\s*:/i);
  assert.doesNotMatch(caretBlock, /\bborder-radius\s*:/i);
});

test(".menu button meets 24px minimum target height", () => {
  const block = extractBlock(css, /\.menu\s+button\s*\{/);
  assert.ok(parsePx(block, "min-height") >= 24);
  assert.match(block, /\bpadding\s*:\s*5px\s+10px\b/i);
});

test(".dismiss meets 24x24px target size, centers content, has hover background, and clears card title", () => {
  const dismissBlock = extractBlock(css, /(?:^|\n)\s*\.dismiss\s*\{/);
  assert.match(dismissBlock, /\bdisplay\s*:\s*(?:inline-)?flex\b/i);
  assert.match(dismissBlock, /\balign-items\s*:\s*center\b/i);
  assert.match(dismissBlock, /\bjustify-content\s*:\s*center\b/i);
  assert.ok(parsePx(dismissBlock, "min-width") >= 24);
  assert.ok(parsePx(dismissBlock, "min-height") >= 24);
  assert.match(dismissBlock, /\bpadding\s*:\s*0\b/i);
  assert.match(dismissBlock, /\bline-height\s*:\s*1\b/i);

  const hoverBlock = extractBlock(css, /(?:^|\n)\s*\.dismiss:hover\s*\{/);
  assert.match(hoverBlock, /\bbackground\s*:/i);
  assert.doesNotMatch(hoverBlock, /\bbackground\s*:\s*none\b/i);

  const titleClearanceBlock = extractBlock(css, /\.card:has\(\.dismiss\)\s+\.title\s*\{/);
  assert.ok(parsePx(titleClearanceBlock, "padding-right") >= 28);
});
test("header is sticky at y=0 with opaque background above scrolling content", () => {
  const mainBlock = extractBlock(css, /(?:^|\n)\s*main\s*\{/);
  assert.match(mainBlock, /\boverflow-y\s*:\s*auto\b/i);

  const headerBlock = extractBlock(css, /(?:^|\n)\s*header\s*\{/);
  assert.match(headerBlock, /\bposition\s*:\s*sticky\b/i);
  assert.match(headerBlock, /\btop\s*:\s*0\b/i);
  assert.match(headerBlock, /\bbackground\s*:\s*var\(--bg\)/i);
  assert.match(headerBlock, /\bz-index\s*:\s*\d+/i);
});

test(".section-action meets 24px minimum target height", () => {
  const block = extractBlock(css, /(?:^|\n)\s*\.section-action\s*\{/);
  assert.ok(parsePx(block, "min-height") >= 24);
});

test(".split .caret-icon transitions and rotates while .split .caret keeps stationary active background", () => {
  const caretBlock = extractBlock(css, /\.split\s+\.caret\s*\{/);
  assert.doesNotMatch(caretBlock, /\btransform\b/i);

  const caretIconBlock = extractBlock(css, /\.split\s+\.caret-icon\s*\{/);
  assert.match(caretIconBlock, /\bdisplay\s*:\s*inline-block\b/i);
  assert.match(caretIconBlock, /\btransition\s*:[^;]*\btransform\b/i);

  const expandedBlock = extractBlock(css, /\.split\s+\.caret\[aria-expanded="true"\]\s*\{/);
  assert.match(expandedBlock, /\bbackground\s*:\s*var\(--accent-hover\)/i);
  assert.doesNotMatch(expandedBlock, /\btransform\b/i);

  const expandedIconBlock = extractBlock(css, /\.split\s+\.caret\[aria-expanded="true"\]\s+\.caret-icon\s*\{/);
  assert.match(expandedIconBlock, /\btransform\s*:\s*rotate\(180deg\)/i);

  const mediaBlock = extractBlock(css, /@media\s*\(\s*prefers-reduced-motion\s*:\s*reduce\s*\)\s*\{/);
  const reducedCaretIconBlock = extractBlock(mediaBlock, /\.split\s+\.caret-icon\s*\{/);
  assert.match(reducedCaretIconBlock, /\btransition\s*:\s*none\b/i);
});

test(".danger and .secondary hover styles are scoped with :not(:disabled)", () => {
  assert.doesNotMatch(css, /(?:^|\n)\s*\.danger:hover\s*\{/);
  assert.doesNotMatch(css, /(?:^|\n)\s*\.secondary:hover\b/);

  const dangerHover = extractBlock(css, /(?:^|\n)\s*\.danger:not\(:disabled\):hover\s*\{/);
  assert.match(dangerHover, /\bbackground\s*:\s*var\(--danger-hover\)/i);

  const secondaryHover = extractBlock(css, /(?:^|\n)\s*\.secondary:not\(:disabled\):hover,\s*\n\s*\.error-toggle:not\(:disabled\):hover\s*\{/);
  assert.match(secondaryHover, /\bbackground\s*:/i);
});

test(".title omits base right padding while dismissible cards keep clearance", () => {
  const titleBlock = extractBlock(css, /(?:^|\n)\s*\.title\s*\{/);
  assert.doesNotMatch(titleBlock, /\bpadding-right\s*:/i);

  const titleClearanceBlock = extractBlock(css, /\.card:has\(\.dismiss\)\s+\.title\s*\{/);
  assert.ok(parsePx(titleClearanceBlock, "padding-right") >= 28);
});

test(".reveal-error spans full row width above Show in folder", () => {
  const block = extractBlock(css, /(?:^|\n)\s*\.reveal-error\s*\{/);
  assert.match(block, /\bflex\s*:\s*1\s+1\s+100%\s*(?:;|$)/i);
});

test("shared primitives declare transparent 1px borders for forced-colors mode", () => {
  for (const selector of [
    /(?:^|\n)\s*button\s*\{/,
    /(?:^|\n)\s*\.tag\s*\{/,
    /(?:^|\n)\s*\.card\s*\{/,
    /(?:^|\n)\s*\.duration\s*\{/,
  ]) {
    const block = extractBlock(css, selector);
    assert.match(block, /\bborder\s*:\s*1px\s+solid\s+transparent\b/i);
  }
});

test("forced-colors media query restores progress fill, pct backplate, and button state contrast", () => {
  const mediaBlock = extractBlock(css, /@media\s*\(\s*forced-colors\s*:\s*active\s*\)\s*\{/);

  const fillBlock = extractBlock(mediaBlock, /(?:^|\n)\s*\.fill\s*\{/);
  assert.match(fillBlock, /\bforced-color-adjust\s*:\s*none\b/i);
  assert.match(fillBlock, /\bbackground-color\s*:\s*Highlight\b/i);

  const pctBlock = extractBlock(mediaBlock, /(?:^|\n)\s*\.pct\s*\{/);
  assert.match(pctBlock, /\bwidth\s*:\s*fit-content\b/i);
  assert.match(pctBlock, /\bmargin\s*:\s*0\s+auto\b/i);
  assert.match(pctBlock, /\bpadding\s*:\s*0\s+4px\b/i);
  assert.match(pctBlock, /\bbackground-color\s*:\s*Canvas\b/i);
  assert.match(pctBlock, /\bcolor\s*:\s*CanvasText\b/i);

  const disabledBlock = extractBlock(
    mediaBlock,
    /(?:^|\n)\s*button:disabled,\s*\n\s*button\[aria-disabled="true"\]\s*\{/,
  );
  assert.match(disabledBlock, /\bopacity\s*:\s*1\b/i);
  assert.match(disabledBlock, /\bcolor\s*:\s*GrayText\b/i);
  assert.match(disabledBlock, /\bborder-color\s*:\s*GrayText\b/i);

  const focusVisibleBlock = extractBlock(
    mediaBlock,
    /(?:^|\n)\s*button:focus-visible\s*\{/,
  );
  assert.match(focusVisibleBlock, /\boutline-color\s*:\s*Highlight\b/i);

  const activeHoverBlock = extractBlock(
    mediaBlock,
    /(?:^|\n)\s*button:not\(:disabled\):not\(\[aria-disabled="true"\]\):hover,\s*\n\s*\.split\s+\.caret\[aria-expanded="true"\]\s*\{/,
  );
  assert.match(activeHoverBlock, /\bforced-color-adjust\s*:\s*none\b/i);
  assert.match(activeHoverBlock, /\bbackground-color\s*:\s*Highlight\b/i);
  assert.match(activeHoverBlock, /\bcolor\s*:\s*HighlightText\b/i);
  assert.match(activeHoverBlock, /\bborder-color\s*:\s*Highlight\b/i);

  const copyErrorHoverBlock = extractBlock(
    mediaBlock,
    /(?:^|\n)\s*#copy-command\[data-copy-state="error"\]:not\(:disabled\):hover\s*\{/,
  );
  assert.match(copyErrorHoverBlock, /\bforced-color-adjust\s*:\s*none\b/i);
  assert.match(copyErrorHoverBlock, /\bbackground-color\s*:\s*Highlight\b/i);
  assert.match(copyErrorHoverBlock, /\bcolor\s*:\s*HighlightText\b/i);
  assert.match(copyErrorHoverBlock, /\bborder-color\s*:\s*Highlight\b/i);

  for (const forbidden of [
    /(?:^|\n)\s*body\s*\{/,
    /(?:^|\n)\s*\.card\s*\{/,
    /(?:^|\n)\s*button\s*\{/,
  ]) {
    const block = extractBlock(css, forbidden);
    assert.doesNotMatch(block, /\bforced-color-adjust\s*:\s*none\b/i);
  }
});

test("forced-colors combined with prefers-reduced-motion styles indeterminate progress with system stripes", () => {
  const mediaBlock = extractBlock(
    css,
    /@media\s*\(\s*forced-colors\s*:\s*active\s*\)\s+and\s+\(\s*prefers-reduced-motion\s*:\s*reduce\s*\)\s*\{/,
  );
  const indeterminateBlock = extractBlock(mediaBlock, /\.bar\.indeterminate\s+\.fill\s*\{/);
  assert.match(indeterminateBlock, /\bforced-color-adjust\s*:\s*none\b/i);
  assert.match(indeterminateBlock, /\bbackground-image\s*:\s*repeating-linear-gradient\(/i);
  assert.match(indeterminateBlock, /\bHighlight\b/);
  assert.match(indeterminateBlock, /\bCanvas\b/);
});

test("typography rules use rem units instead of hardcoded px font sizes", () => {
  const uncommented = stripCssComments(css);

  const fontSizeDecls = uncommented.match(/\bfont-size\s*:\s*[^;{}]+/gi) ?? [];
  assert.ok(fontSizeDecls.length > 0, "Expected font-size declarations in popup.css");
  for (const decl of fontSizeDecls) {
    assert.doesNotMatch(decl, /\b\d+(?:\.\d+)?px\b/i, `Unexpected px unit in ${decl}`);
  }

  const fontShorthandDecls = uncommented.match(/(?:^|[;{\s])font\s*:\s*[^;{}]+/gi) ?? [];
  assert.ok(fontShorthandDecls.length > 0, "Expected font shorthand declarations in popup.css");
  for (const decl of fontShorthandDecls) {
    assert.doesNotMatch(decl, /\b\d+(?:\.\d+)?px\b/i, `Unexpected px unit in ${decl}`);
  }

  const bodyBlock = extractBlock(css, /(?:^|\n)\s*body\s*\{/);
  assert.match(bodyBlock, /\bfont\s*:\s*0\.8125rem\//i);

  const dismissBlock = extractBlock(css, /(?:^|\n)\s*\.dismiss\s*\{/);
  assert.match(dismissBlock, /\bfont-size\s*:\s*1rem\b/i);
});

test(".bar uses flexible min-height and .pct uses unitless line-height", () => {
  const barBlock = extractBlock(css, /(?:^|\n)\s*\.bar\s*\{/);
  assert.doesNotMatch(barBlock, /(?:^|[;\s])height\s*:/i);
  assert.match(barBlock, /\bmin-height\s*:\s*\d+(?:\.\d+)?rem\b/i);

  const pctBlock = extractBlock(css, /(?:^|\n)\s*\.pct\s*\{/);
  assert.doesNotMatch(pctBlock, /\bline-height\s*:\s*\d+(?:\.\d+)?px\b/i);
  assert.match(pctBlock, /\bline-height\s*:\s*\d+(?:\.\d+)?\s*(?:;|$)/i);
});

test("button allows text wrapping at enlarged font sizes", () => {
  const block = extractBlock(css, /(?:^|\n)\s*button\s*\{/);
  assert.doesNotMatch(block, /\bwhite-space\s*:\s*nowrap\b/i);
});

test(".duration renders as an in-flow pill without absolute thumbnail positioning", () => {
  const block = extractBlock(css, /(?:^|\n)\s*\.duration\s*\{/);
  assert.doesNotMatch(block, /\bposition\s*:\s*absolute\b/i);
  assert.doesNotMatch(block, /\bright\s*:/i);
  assert.doesNotMatch(block, /\bbottom\s*:/i);
  assert.match(block, /\balign-self\s*:\s*flex-start\b/i);
  assert.match(block, /\bwidth\s*:\s*fit-content\b/i);
  assert.match(block, /\bmax-width\s*:\s*100%\s*(?:;|$)/i);
  assert.match(block, /\bbackground\s*:\s*var\(--track\)/i);
  assert.match(block, /\bcolor\s*:\s*var\(--text\)/i);
  assert.match(block, /\bfont-size\s*:\s*0\.6875rem\b/i);
  assert.match(block, /\bfont-variant-numeric\s*:\s*tabular-nums\b/i);
  assert.match(block, /\bborder\s*:\s*1px\s+solid\s+transparent\b/i);
});

test("body keeps a fixed 420px width and 580px height cap so the popup sizes to it", () => {
  const block = extractBlock(css, /(?:^|\n)\s*body\s*\{/);
  assert.equal(parsePx(block, "width"), 420);
  assert.equal(parsePx(block, "max-height"), 580);
  assert.match(block, /\boverflow\s*:\s*hidden\b/i);
});

test("popup CSS avoids viewport units, which collapse an auto-sized extension popup", () => {
  const withoutComments = stripCssComments(css);
  assert.doesNotMatch(withoutComments, /\d(?:vw|vh|vmin|vmax|dvh|svh|lvh|dvw|svw|lvw)\b/i);
});

test(".split wraps within container width to avoid horizontal overflow", () => {
  const block = extractBlock(css, /(?:^|\n)\s*\.split\s*\{/);
  assert.match(block, /\bflex-wrap\s*:\s*wrap\b/i);
  assert.match(block, /\bmax-width\s*:\s*100%\s*(?:;|$)/i);
});

test("ready-item .actions unifies right alignment for .quality and wrapped .split controls", () => {
  const actionsQualityBlock = extractBlock(css, /\.actions:has\(\s*>\s*\.quality\s*\)\s*\{/);
  assert.match(actionsQualityBlock, /\bjustify-content\s*:\s*flex-end\b/i);

  const qualityBlock = extractBlock(css, /(?:^|\n)\s*\.quality\s*\{/);
  assert.doesNotMatch(qualityBlock, /\bmargin-left\s*:\s*auto\b/i);

  const qualitySplitBlock = extractBlock(css, /\.quality\s*\+\s*\.split\s*\{/);
  assert.match(qualitySplitBlock, /\bmargin-left\s*:\s*0(?:px)?\s*(?:;|$)/i);
});

test("font-relative 22.5em media query stacks cards, compacts thumbnails, and removes title dismiss clearance", () => {
  assert.doesNotMatch(css, /@media\s*\(\s*max-width\s*:\s*360px\s*\)/i);
  const mediaBlock = extractBlock(css, /@media\s*\(\s*max-width\s*:\s*22\.5em\s*\)\s*\{/);

  const cardBlock = extractBlock(mediaBlock, /(?:^|\n)\s*\.card\s*\{/);
  assert.match(cardBlock, /\bflex-direction\s*:\s*column\b/i);

  const thumbBlock = extractBlock(mediaBlock, /(?:^|\n)\s*\.thumb\s*\{/);
  assert.match(thumbBlock, /\bflex\s*:\s*0\s+0\s+auto\b/i);
  assert.equal(parsePx(thumbBlock, "width"), 96);
  assert.equal(parsePx(thumbBlock, "height"), 54);

  const titleClearanceBlock = extractBlock(mediaBlock, /\.card:has\(\.dismiss\)\s+\.title\s*\{/);
  assert.match(titleClearanceBlock, /\bpadding-right\s*:\s*0(?:px)?\s*(?:;|$)/i);
});

test(".primary hover style keeps base accent background for aria-disabled=\"true\" buttons", () => {
  assert.doesNotMatch(css, /(?:^|\n)\s*\.primary:hover\s*\{/);

  const primaryHover = extractBlock(css, /(?:^|\n)\s*\.primary:not\(:disabled\):hover\s*\{/);
  assert.match(primaryHover, /\bbackground\s*:\s*var\(--accent-hover\)/i);

  const primaryAriaDisabledHover = extractBlock(
    css,
    /(?:^|\n)\s*\.primary\[aria-disabled="true"\]:hover\s*\{/,
  );
  assert.match(primaryAriaDisabledHover, /\bbackground\s*:\s*var\(--accent\)/i);
});

test("main and quality menus declare scroll offsets so card edges and focus rings stay unclipped", () => {
  const mainBlock = extractBlock(css, /(?:^|\n)\s*main\s*\{/);
  assert.ok(parsePx(mainBlock, "scroll-padding-top") >= 8);
  assert.ok(parsePx(mainBlock, "scroll-padding-bottom") >= 8);

  const menuBlock = extractBlock(css, /(?:^|\n)\s*\.menu\s*\{/);
  assert.ok(parsePx(menuBlock, "scroll-margin-bottom") >= 9);

  const menuButtonBlock = extractBlock(css, /(?:^|\n)\s*\.menu\s+button\s*\{/);
  assert.ok(parsePx(menuButtonBlock, "scroll-margin-bottom") >= 9);
});

test(".sr-only hides content with clip-path: inset(50%) without deprecated clip", () => {
  const block = extractBlock(css, /(?:^|\n)\s*\.sr-only\s*\{/);
  assert.match(block, /\bclip-path\s*:\s*inset\(50%\)/i);
  assert.doesNotMatch(block, /(?:^|[;\s])clip\s*:/i);
});

test(".title and .error wrap long tokens with overflow-wrap: break-word without deprecated word-break: break-word", () => {
  for (const selector of [
    /(?:^|\n)\s*\.title\s*\{/,
    /(?:^|\n)\s*\.error\s*\{/,
  ]) {
    const block = extractBlock(css, selector);
    assert.match(block, /\boverflow-wrap\s*:\s*break-word\b/i);
    assert.doesNotMatch(block, /\bword-break\s*:\s*break-word\b/i);
  }
});
