#!/usr/bin/env python3
"""README screenshots of the demo UI (docs/demo/server.py --rollout must be running).

  python3 docs/demo/shoot.py [--url http://127.0.0.1:8099] [--out docs/screenshots]

Needs Playwright with Chromium (pip install playwright && playwright install chromium).
"""
import argparse
from pathlib import Path

from playwright.sync_api import sync_playwright

# name -> (tab, CSS selector of the element to capture; None = the whole page)
SHOTS = {
    "update-in-progress": ("repeaters", "#rolloutCard"),
    "nodes": ("repeaters", '.card:has(> .row > h2:text-is("Nodes"))'),
    "releases": ("ota", ".card:has(#relList)"),
    "auto-updates": ("ota", "#autoCard"),
}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8099")
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent.parent / "screenshots"))
    ap.add_argument("--width", type=int, default=1280)
    ap.add_argument("--scheme", default="light", choices=["light", "dark"])
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        # Tall enough that no card needs scrolling: scrolled shots catch the fixed sidebar's edge.
        page = browser.new_page(viewport={"width": a.width, "height": 2400}, device_scale_factor=2,
                                color_scheme=a.scheme)
        page.goto(a.url)
        page.wait_for_timeout(1500)
        for name, (tab, selector) in SHOTS.items():
            page.click(f'[data-tab="{tab}"]')
            page.wait_for_timeout(800)
            target = page.locator(selector).first if selector else page
            path = out / f"{name}.png"
            if selector:
                target.screenshot(path=str(path))
            else:
                page.screenshot(path=str(path), full_page=True)
            print("wrote", path)
        browser.close()


if __name__ == "__main__":
    main()
