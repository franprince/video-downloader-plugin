#!/usr/bin/env python3
"""Generate crisp Koma extension PNG icons (16, 32, 48, 128) from the brand SVG.

Uses headless Chromium via Playwright to render the vector artwork with accurate
SVG gradients/filters, and Pillow to verify dimensions and save optimized RGBA PNGs.

Small toolbar sizes (16px and 32px) use an optically tuned variant with slightly
bolder foreground proportions and no blur filters so the hanko frame, play
triangle, and download chevron stay razor-sharp at native pixel resolution.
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
# Shares the exact rounded-square hanko silhouette and Torii Vermilion (Shu-iro)
# palette of logo.svg, with crisper geometry and larger foreground marks.
SMALL_ICON_SVG = """\
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128" fill="none">
  <defs>
    <linearGradient id="seal-bg" x1="12" y1="8" x2="116" y2="120" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#E84D2C"/>
      <stop offset="52%" stop-color="#C93722"/>
      <stop offset="100%" stop-color="#9A1D26"/>
    </linearGradient>
  </defs>
  <rect
    x="6"
    y="6"
    width="116"
    height="116"
    rx="28"
    fill="url(#seal-bg)"
    stroke="#240A0E"
    stroke-opacity="0.42"
    stroke-width="3.5"
  />
  <!-- Crisp inner hanko rim for small-grid definition on light & dark toolbars -->
  <rect
    x="16"
    y="16"
    width="96"
    height="96"
    rx="20"
    stroke="#FFE8B8"
    stroke-opacity="0.58"
    stroke-width="3.5"
  />
  <!-- Bolder Play Triangle for 16px/32px clarity -->
  <path
    d="M46 28.5 C46 25.0 49.8 22.9 52.8 24.7 L88.5 46.2 C91.4 47.9 91.4 52.1 88.5 53.8 L52.8 75.3 C49.8 77.1 46 75.0 46 71.5 Z"
    fill="#FFFFFF"
  />
  <!-- Bolder Warm-Gold Download Chevron -->
  <path
    d="M34 79 L64 100 L94 79"
    stroke="#FFE5A8"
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
