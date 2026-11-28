"""Render the website's logo into PNGs for emails, so the brand looks identical everywhere.

    make email-logo

Mail apps (Gmail especially) don't load web fonts, so a text logo falls back to a system
font. This renders the site's own logo markup and stylesheet in headless Chromium, at 3x
for sharp screens, in light and dark mode, with a transparent background:
web/site/email-logo.png and web/site/email-logo-dark.png.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SITE = ROOT / "web" / "site"

PAGE = """<!doctype html><html><head><meta charset="utf-8">
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Bricolage+Grotesque:opsz,wght@12..96,700&family=Source+Sans+3:wght@400;600;700&display=swap">
<link rel="stylesheet" href="{css}">
<style>html, body {{ background: transparent !important; margin: 0; }}
#logo {{ display: inline-flex; padding: 2px; }}</style></head>
<body><div id="logo" class="brand">
<span class="brand-mark" aria-hidden="true">&#10003;</span>Duely</div></body></html>"""

SNAPSHOT = """
import sys
from playwright.sync_api import sync_playwright
page_url, out_light, out_dark = sys.argv[1:4]
with sync_playwright() as p:
    browser = p.chromium.launch()
    for scheme, out in (("light", out_light), ("dark", out_dark)):
        page = browser.new_page(device_scale_factor=3, color_scheme=scheme)
        page.goto(page_url)
        page.evaluate("document.fonts.ready")
        page.wait_for_timeout(500)
        page.locator("#logo").screenshot(path=out, omit_background=True)
    browser.close()
"""


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        page = Path(tmp) / "logo.html"
        page.write_text(PAGE.format(css=(SITE / "style.css").as_uri()))
        script = Path(tmp) / "snapshot.py"
        script.write_text(SNAPSHOT)
        subprocess.run(
            [
                "uv",
                "run",
                "-q",
                "--with",
                "playwright==1.48.0",
                "python",
                str(script),
                page.as_uri(),
                str(SITE / "email-logo.png"),
                str(SITE / "email-logo-dark.png"),
            ],
            check=True,
        )
    for name in ("email-logo.png", "email-logo-dark.png"):
        print(f"Wrote web/site/{name} ({(SITE / name).stat().st_size} bytes)")


if __name__ == "__main__":
    sys.exit(main())
