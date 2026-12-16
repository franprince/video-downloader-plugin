#!/usr/bin/env python3
"""Generate crisp extension PNG icons (16, 32, 48, 128) from the brand SVG.

Uses headless Chromium via Playwright to render the vector artwork with accurate
SVG gradients/filters, and Pillow to verify dimensions and save optimized RGBA PNGs.

Small toolbar sizes (16px and 32px) use an optically tuned variant with slightly
bolder foreground proportions and no blur filters so the shield, play triangle,
and download chevron stay razor-sharp at native pixel resolution.
"""

from __future__ import annotations

import base64
from pathlib import Path
from PIL import Image
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
ICONS_DIR = ROOT / "extension" / "icons"
MASTER_SVG = ICONS_DIR / "logo.svg"

SIZES = (16, 32, 48, 128)

# Optically simplified/bolder SVG for 16px and 32px toolbar legibility.
# Shares the exact shield silhouette and Brave Ember palette of logo.svg,
# with crisper geometry and larger foreground mark at small pixel grids.
SMALL_ICON_SVG = """\
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128" fill="none">
  <defs>
    <linearGradient id="shield-bg" x1="16" y1="8" x2="112" y2="120" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#FF7828"/>
      <stop offset="50%" stop-color="#E83A22"/>
      <stop offset="100%" stop-color="#AE1748"/>
    </linearGradient>
    <linearGradient id="facet-left" x1="16" y1="10" x2="64" y2="114" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#FFD07A" stop-opacity="0.32"/>
      <stop offset="100%" stop-color="#FF6B2B" stop-opacity="0"/>
    </linearGradient>
  </defs>
  <path
    d="M64 4 L112 17 C115.5 18 118 21.3 117.8 25 L114.5 70 C113.4 86.5 103.5 101 89 109.5 L67.5 122 C65.3 123.3 62.7 123.3 60.5 122 L39 109.5 C24.5 101 14.6 86.5 13.5 70 L10.2 25 C10 21.3 12.5 18 16 17 Z"
    fill="url(#shield-bg)"
    stroke="#2A0B18"
    stroke-opacity="0.40"
    stroke-width="3"
    stroke-linejoin="round"
  />
  <path
    d="M64 5.5 L17 18.2 C14.2 19 12.2 21.8 12.4 25 L15.5 69.5 C16.5 85 26 99 40 107.2 L64 121.2 Z"
    fill="url(#facet-left)"
  />
  <!-- Bolder Play Triangle for 16px/32px clarity -->
  <path
    d="M46 28 C46 24.5 49.8 22.4 52.8 24.2 L89.5 46.2 C92.4 47.9 92.4 52.1 89.5 53.8 L52.8 75.8 C49.8 77.6 46 75.5 46 72 Z"
    fill="#FFFFFF"
  />
  <!-- Bolder Download Chevron -->
  <path
    d="M32 78 L64 99 L96 78"
    stroke="#FFE9B3"
    stroke-width="14"
    stroke-linecap="round"
    stroke-linejoin="round"
  />
</svg>
"""


def render_svg_to_png(page, svg_text: str, size: int, output_path: Path) -> None:
    encoded = base64.b64encode(svg_text.encode("utf-8")).decode("ascii")
    html = (
        "<!doctype html><html><head><style>"
        "html,body{margin:0;padding:0;background:transparent;overflow:hidden;}"
        f"img{{display:block;width:{size}px;height:{size}px;}}"
        "</style></head>"
        f'<body><img src="data:image/svg+xml;base64,{encoded}"></body></html>'
    )
    page.set_viewport_size({"width": size, "height": size})
    page.set_content(html, wait_until="load")
    page.screenshot(path=str(output_path), omit_background=True)

    # Re-save with Pillow optimize=True and verify exact dimensions & RGBA mode.
    with Image.open(output_path) as img:
        rgba = img.convert("RGBA")
        assert rgba.size == (size, size), f"Expected {size}x{size}, got {rgba.size}"
        rgba.save(output_path, format="PNG", optimize=True)


def main() -> None:
    master_svg = MASTER_SVG.read_text(encoding="utf-8")
    with sync_playwright() as p:
        browser = p.chromium.launch(
            executable_path="/usr/bin/google-chrome",
            headless=True,
            args=["--no-sandbox", "--disable-gpu"],
        )
        context = browser.new_context(device_scale_factor=1)
        page = context.new_page()
        for size in SIZES:
            svg_source = SMALL_ICON_SVG if size <= 32 else master_svg
            out = ICONS_DIR / f"icon{size}.png"
            render_svg_to_png(page, svg_source, size, out)
            print(f"Generated {out.relative_to(ROOT)} ({size}x{size})")
        browser.close()


if __name__ == "__main__":
    main()
