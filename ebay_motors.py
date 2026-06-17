# ACTIVATE: register in scraper/app.py once EBAY_APP_ID + EBAY_CERT_ID are set in .env
"""
eBay Motors scraper for DealFinder (STUB -- not wired into the pipeline).

Uses the eBay Buy Browse API:
  POST https://api.ebay.com/identity/v1/oauth2/token   (client-credentials OAuth)
  GET  https://api.ebay.com/buy/browse/v1/item_summary/search

Scope: eBay Motors US marketplace (X-EBAY-C-MARKETPLACE-ID: EBAY_MOTORS_US),
category 6001 (Cars & Trucks), keyword search.

Output is mapped to DealFinder's listing schema so this can be dropped into the
same DB path the FB/Craigslist/OfferUp scrapers use:
    {title, price, location, url, image, mileage, year, make, model, is_new}

This module is intentionally NOT imported by app.py. To activate:
  1. Add EBAY_APP_ID and EBAY_CERT_ID (Client ID / Client Secret from the eBay
     developer portal) to /opt/dealfinder/.env
  2. In app.py, add an endpoint that calls EbayMotorsScraper().search(...) and
     stores results via the existing database helpers, mirroring
     crawl_craigslist_new_results.

No third-party deps beyond `requests`. All network calls fail silently and
return [] / None so a misconfigured or down eBay API never crashes a run.
"""

from __future__ import annotations

import base64
import logging
import os
import time
from typing import Any

import requests

logger = logging.getLogger(__name__)

# Production eBay endpoints. Swap api.ebay.com -> api.sandbox.ebay.com for sandbox.
_OAUTH_URL = "https://api.ebay.com/identity/v1/oauth2/token"
_BROWSE_URL = "https://api.ebay.com/buy/browse/v1/item_summary/search"
_SCOPE = "https://api.ebay.com/oauth/api_scope"

# eBay Motors > Cars & Trucks category id.
_CARS_TRUCKS_CATEGORY = "6001"
_MARKETPLACE = "EBAY_MOTORS_US"

_TIMEOUT = 10  # seconds


class EbayMotorsScraper:
    """Keyword search against eBay Motors via the Browse API.

    OAuth client-credentials token is cached in-memory and refreshed ~1 min
    before expiry. Credentials are read from EBAY_APP_ID (Client ID) and
    EBAY_CERT_ID (Client Secret) environment variables.
    """

    def __init__(self, app_id: str | None = None, cert_id: str | None = None):
        self.app_id = app_id or os.getenv("EBAY_APP_ID")
        self.cert_id = cert_id or os.getenv("EBAY_CERT_ID")
        self._token: str | None = None
        self._token_expiry: float = 0.0

    # -- auth ----------------------------------------------------------------
    def _get_token(self) -> str | None:
        """Return a valid OAuth bearer token, fetching/refreshing as needed.

        Returns None (and logs) if credentials are missing or the token call
        fails -- callers treat that as "no results".
        """
        if not self.app_id or not self.cert_id:
            logger.warning("eBay: EBAY_APP_ID / EBAY_CERT_ID not set; cannot authenticate")
            return None

        # Reuse cached token until ~60s before it expires.
        if self._token and time.time() < self._token_expiry - 60:
            return self._token

        basic = base64.b64encode(f"{self.app_id}:{self.cert_id}".encode()).decode()
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Authorization": f"Basic {basic}",
        }
        data = {"grant_type": "client_credentials", "scope": _SCOPE}
        try:
            resp = requests.post(_OAUTH_URL, headers=headers, data=data, timeout=_TIMEOUT)
            resp.raise_for_status()
            payload = resp.json()
        except Exception as exc:  # noqa: BLE001 - fail silently
            logger.warning("eBay OAuth token request failed: %s", exc)
            return None

        self._token = payload.get("access_token")
        self._token_expiry = time.time() + float(payload.get("expires_in", 7200))
        return self._token

    # -- search --------------------------------------------------------------
    def search(self, query: str, limit: int = 50,
               min_price: float | None = None,
               max_price: float | None = None) -> list[dict[str, Any]]:
        """Search eBay Motors Cars & Trucks for `query`.

        Returns a list of DealFinder-schema listing dicts; [] on any failure.
        """
        token = self._get_token()
        if not token:
            return []

        headers = {
            "Authorization": f"Bearer {token}",
            "X-EBAY-C-MARKETPLACE-ID": _MARKETPLACE,
            "Content-Type": "application/json",
        }
        params: dict[str, Any] = {
            "q": query,
            "category_ids": _CARS_TRUCKS_CATEGORY,
            "limit": min(limit, 200),
        }
        # Browse API price filter syntax: filter=price:[min..max],priceCurrency:USD
        if min_price is not None or max_price is not None:
            lo = "" if min_price is None else str(min_price)
            hi = "" if max_price is None else str(max_price)
            params["filter"] = f"price:[{lo}..{hi}],priceCurrency:USD"

        try:
            resp = requests.get(_BROWSE_URL, headers=headers, params=params, timeout=_TIMEOUT)
            resp.raise_for_status()
            payload = resp.json()
        except Exception as exc:  # noqa: BLE001 - fail silently
            logger.warning("eBay Browse search %r failed: %s", query, exc)
            return []

        items = payload.get("itemSummaries") or []
        results = [self._map_item(it) for it in items]
        results = [r for r in results if r is not None]
        logger.info("eBay Motors %r => %d results", query, len(results))
        return results

    # -- mapping -------------------------------------------------------------
    @staticmethod
    def _spec(item: dict, name: str) -> str | None:
        """Pull a named value out of localizedAspects / itemSpecifics."""
        for aspect in item.get("localizedAspects") or []:
            if (aspect.get("name") or "").lower() == name.lower():
                return aspect.get("value")
        return None

    def _map_item(self, item: dict) -> dict[str, Any] | None:
        if not item:
            return None
        price_obj = item.get("price") or {}
        price_val = price_obj.get("value")
        price = f"${price_val}" if price_val else None

        loc = item.get("itemLocation") or {}
        location = ", ".join(
            p for p in [loc.get("city"), loc.get("stateOrProvince")] if p
        ) or loc.get("postalCode")

        image = (item.get("image") or {}).get("imageUrl")

        return {
            "title": item.get("title"),
            "price": price,
            "url": item.get("itemWebUrl"),
            "image": image,
            "location": location,
            "mileage": self._spec(item, "Mileage"),
            "year": self._spec(item, "Year") or self._spec(item, "Model Year"),
            "make": self._spec(item, "Make"),
            "model": self._spec(item, "Model"),
            "source": "ebay_motors",
            "is_new": False,
        }


if __name__ == "__main__":  # manual smoke test (requires creds in env)
    import json
    logging.basicConfig(level=logging.INFO)
    scraper = EbayMotorsScraper()
    print(json.dumps(scraper.search("2023 chevy bolt ev", limit=5), indent=2))
