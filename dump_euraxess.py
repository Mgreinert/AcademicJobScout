"""
Save page 0 of the Euraxess search results to a file, for fixing the
institution/location extraction in scouts/aggregators/euraxess.py.

Usage (from the repo folder):
    python dump_euraxess.py

Prints where the file was written, plus the text of the first two
result cards. Attach the file to a Claude session.
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

from scouts.aggregators.euraxess import CARD_SELECTOR, SEARCH_URL, USER_AGENT


def main() -> int:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_context(user_agent=USER_AGENT).new_page()
            page.goto(SEARCH_URL, timeout=60_000, wait_until="domcontentloaded")
            page.wait_for_selector(CARD_SELECTOR, timeout=60_000)
            page.wait_for_timeout(2_000)
            html = page.content()
        finally:
            browser.close()

    out = Path(tempfile.gettempdir()) / "euraxess_page0.html"
    out.write_text(html, encoding="utf-8")
    print(f"Wrote {out} ({len(html):,} bytes)")

    cards = BeautifulSoup(html, "lxml").select(CARD_SELECTOR)
    print(f"{len(cards)} result cards on the page.")
    for i, card in enumerate(cards[:2], 1):
        print(f"\n--- card {i} text ---")
        print(card.get_text(" | ", strip=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
