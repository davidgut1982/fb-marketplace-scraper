"""
eBay Motors scraper for DealFinder — requests + BeautifulSoup implementation.

No API key or login required. Searches the Cars & Trucks category (6001) on
ebay.com using the standard search page, sorted by newly listed (_sop=10).

Output is mapped to the DealFinder listing schema so results drop directly into
the same DB path as FB/Craigslist/OfferUp:
    {title, price, location, url, image, mileage, year, make, model, source, is_new}

Fail-silent contract: any network or parse error returns [] and never raises.
The pipeline treats eBay as best-effort enrichment, so partial or empty results
are always acceptable.
"""

from __future__ import annotations

import logging
import random
import re
import time
from typing import Any

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

# eBay Cars & Trucks search URL.
# _sop=10 = newly listed first (best for deal-finding)
_SEARCH_URL = "https://www.ebay.com/sch/Cars-Trucks/6001/i.html"

_TIMEOUT = 10  # seconds per request

# Realistic browser User-Agents to rotate through.
_USER_AGENTS = [
    (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    (
        "Mozilla/5.0 (X11; Linux x86_64; rv:125.0) "
        "Gecko/20100101 Firefox/125.0"
    ),
    (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    (
        "Mozilla/5.0 (X11; Linux x86_64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/123.0.0.0 Safari/537.36"
    ),
]

# Regex to extract a 4-digit year from a title string.
_YEAR_RE = re.compile(r"\b(19[89]\d|20[012]\d)\b")
# Regex to extract mileage from subtitle/text (e.g. "55,000 mi." or "23K miles").
_MILEAGE_RE = re.compile(r"([\d,]+(?:\.\d+)?)\s*[Kk]?\s*mi(?:les?)?", re.IGNORECASE)


class EbayMotorsScraper:
    """Scrape eBay Motors Cars & Trucks search results using requests + BS4.

    Why: The eBay Browse API OAuth flow was rejected; a direct page scraper
    requires no credentials, has no rate quotas, and is simpler to maintain.
    What: Fetches paginated eBay search HTML, parses li.s-card elements, and
    maps fields to the DealFinder listing schema.
    Test: Instantiate and call search("2023 chevy bolt ev", max_results=5);
    assert all returned dicts have non-empty "title", "price", and "url" keys.
    """

    def search(
        self,
        query: str,
        max_results: int = 50,
        min_price: float | None = None,
        max_price: float | None = None,
    ) -> list[dict[str, Any]]:
        """Search eBay Motors Cars & Trucks for `query`.

        Why: Primary entry point — mirrors crawl_craigslist_logic's signature.
        What: Pages through results (up to max_results ceiling), returns list
        of DealFinder-schema listing dicts.
        Test: Call with query="2023 chevy bolt ev"; assert len(results) > 0
        and results[0]["source"] == "ebay".
        """
        results: list[dict[str, Any]] = []
        page = 1

        while len(results) < max_results:
            page_results = self._fetch_page(query, page, min_price, max_price)
            if not page_results:
                break  # No more results or an error — stop paging
            results.extend(page_results)
            if len(page_results) < 5:
                break  # Sparse page means we've exhausted results
            if len(results) >= max_results:
                break
            page += 1
            # Polite delay between page requests (1–2 seconds)
            time.sleep(random.uniform(1.0, 2.0))

        trimmed = results[:max_results]
        logger.info("eBay Motors %r => %d results (pages=%d)", query, len(trimmed), page)
        return trimmed

    def _fetch_page(
        self,
        query: str,
        page: int,
        min_price: float | None,
        max_price: float | None,
    ) -> list[dict[str, Any]]:
        """Fetch and parse one page of eBay search results.

        Why: Isolates HTTP + parse into a single retryable unit.
        What: Returns list of parsed listing dicts for this page; [] on any error.
        Test: Pass a known query and page=1; assert returned list is non-empty.
        """
        params: dict[str, Any] = {
            "_nkw": query,
            "_sop": 10,   # newly listed first
            "_pgn": page,
        }
        if min_price is not None:
            params["_udlo"] = int(min_price)
        if max_price is not None:
            params["_udhi"] = int(max_price)

        headers = {
            "User-Agent": random.choice(_USER_AGENTS),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip, deflate, br",
            "DNT": "1",
        }

        try:
            resp = requests.get(
                _SEARCH_URL, params=params, headers=headers, timeout=_TIMEOUT
            )
            resp.raise_for_status()
        except Exception as exc:
            logger.warning("eBay Motors HTTP error (page=%d, query=%r): %s", page, query, exc)
            return []

        return self._parse_page(resp.text)

    def _parse_page(self, html: str) -> list[dict[str, Any]]:
        """Parse listing items from an eBay search results HTML page.

        Why: Separates parsing from HTTP so unit tests can feed raw HTML directly.
        What: Finds li.s-card elements in ul.srp-results, calls _parse_listing
        per item, drops any that return None.
        Test: Feed saved HTML fixture; assert at least one listing is returned.
        """
        soup = BeautifulSoup(html, "html.parser")
        items = soup.select("ul.srp-results li.s-card")
        results = []
        for item in items:
            parsed = self._parse_listing(item)
            if parsed is not None:
                results.append(parsed)
        return results

    def _parse_listing(self, item: Any) -> dict[str, Any] | None:
        """Extract DealFinder listing fields from a single li.s-card element.

        Why: Maps eBay-specific HTML structure to the shared schema so results
        are compatible with DB insert and scorer without any transformation.
        What: Returns a dict with title/price/url/location/image/mileage/
        year/make/model/source/is_new; returns None if the item lacks a URL
        (URL is the DB primary key and required for deduplication).
        Test: Pass a parsed BeautifulSoup li element; assert returned dict has
        a non-None "url" and a "source" value of "ebay".
        """
        li_id = item.get("id", "")
        # Skip pagination widgets and non-listing list items (no item id)
        if not li_id.startswith("item"):
            return None

        # --- title ---
        title_el = item.find(class_="s-card__title")
        title: str | None = title_el.get_text(strip=True) if title_el else None
        if title:
            # Remove eBay accessibility suffix injected into all links
            title = re.sub(r"Opens in a new window or tab", "", title).strip()
            # Strip eBay's "New Listing" prefix
            title = re.sub(r"^New Listing\s*", "", title).strip()
        if not title:
            return None

        # --- price ---
        price_el = item.find(class_="s-card__price")
        price_text = price_el.get_text(strip=True) if price_el else None
        # Normalise: "$22,873.00" -> "$22873" (same format as CL/FB scrapers)
        price: str | None = None
        if price_text:
            m = re.search(r"[\$]?([\d,]+(?:\.\d+)?)", price_text)
            if m:
                try:
                    price = f"${int(float(m.group(1).replace(',', '')))}"
                except (ValueError, OverflowError):
                    price = price_text

        # --- url ---
        link_el = item.find("a", class_="s-card__link")
        if link_el:
            raw_href = link_el.get("href", "")
        else:
            # Fallback: first anchor with /itm/ in the href
            a = item.find("a", href=re.compile(r"/itm/"))
            raw_href = a.get("href", "") if a else ""
        # Strip tracking query params — keep the clean /itm/<id> URL
        url = raw_href.split("?")[0] if raw_href else None
        if not url:
            return None  # URL is the dedup key; without it skip this listing

        # --- location ---
        # eBay embeds "Located in <place>" as plain text within the card footer
        full_text = item.get_text(" ")
        loc_m = re.search(
            r"Located in\s+([^\n\|]+?)(?:\s+Delivery|\s+Jun-|\s+Jul-|\s+Aug-"
            r"|\s+Sep-|\s+Oct-|\s+Nov-|\s+Dec-|\s+Jan-|\s+Feb-|\s+Mar-"
            r"|\s+Apr-|\s+May-|\s+\d{4}|$)",
            full_text,
        )
        location = loc_m.group(1).strip() if loc_m else None

        # --- image ---
        img_el = item.find("img", class_="su-image")
        if not img_el:
            img_el = item.find("img")
        image: str | None = None
        if img_el:
            image = img_el.get("src") or img_el.get("data-src")
            # eBay uses a 1x1 gif placeholder for lazy-loaded images — skip it
            if image and ("gif" in image.lower() or "placeholder" in image.lower()):
                image = img_el.get("data-src") or None

        # --- subtitle (condition, seller info, sometimes mileage) ---
        sub_el = item.find(class_="s-card__subtitle")
        subtitle: str = sub_el.get_text(strip=True) if sub_el else ""

        # --- mileage: extract from subtitle or title if present ---
        mileage: str | None = None
        mi_m = _MILEAGE_RE.search(subtitle + " " + (title or ""))
        if mi_m:
            raw_mi = mi_m.group(1).replace(",", "")
            # eBay sometimes lists "55K mi" — expand K suffix
            if "k" in mi_m.group(0).lower() and "." not in raw_mi:
                mileage = str(int(float(raw_mi) * 1000))
            else:
                mileage = raw_mi

        # --- year: extracted from the title ---
        year: str | None = None
        yr_m = _YEAR_RE.search(title or "")
        if yr_m:
            year = yr_m.group(1)

        return {
            "title": title,
            "price": price,
            "url": url,
            "location": location,
            "image": image,
            "mileage": mileage,
            "year": year,
            "make": None,   # Not reliably available in list HTML; VIN enrichment fills it
            "model": None,
            "source": "ebay",
            "is_new": False,
        }


if __name__ == "__main__":
    import json
    logging.basicConfig(level=logging.INFO)
    scraper = EbayMotorsScraper()
    results = scraper.search("2023 chevy bolt ev", max_results=10)
    print(json.dumps(results, indent=2))
