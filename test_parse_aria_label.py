"""
Why: Facebook changed listing aria-label markup around 2026-12-11 — new-format
     strings get an optional leading badge ("Just listed", etc.) and drop the
     trailing ", listing <id>" suffix, while old-format strings (no badge,
     with suffix) still coexist. The previous anchored regex only matched the
     old format and silently fell back to a naive comma-split that mangles
     titles/locations containing commas and truncates decimal prices.
What: Exercises the real app.py parsing code (imported directly, not
     reimplemented) against both formats plus edge cases, and verifies the
     data-quality guard fires at the documented thresholds.
Test: `pytest test_parse_aria_label.py -v` from the repo root with the repo's
     venv active (see .venv — installs beautifulsoup4/sqlalchemy/playwright/
     pyOfferUp so `import app` succeeds against the real module).
"""
import logging

import pytest
from bs4 import BeautifulSoup

import app


# ---------------------------------------------------------------------------
# parse_aria_label(aria) -> dict  (pure function, does not exist yet - RED)
# ---------------------------------------------------------------------------

def test_badged_no_suffix():
    aria = "Just listed, Renogy 200W Solar Panel, $125, Chicago, IL"
    result = app.parse_aria_label(aria)
    assert result["title"] == "Renogy 200W Solar Panel"
    assert result["price"] == "$125"
    assert result["location"] == "Chicago, IL"


def test_unbadged_legacy_suffix():
    aria = "Renogy 400Watt Premium Solar Kit, $500, Naperville, IL, listing 123456"
    result = app.parse_aria_label(aria)
    assert result["title"] == "Renogy 400Watt Premium Solar Kit"
    assert result["price"] == "$500"
    assert result["location"] == "Naperville, IL"


def test_comma_in_title():
    aria = "Charge controllers, 3 brand new, sealed, $80, Roselle, IL"
    result = app.parse_aria_label(aria)
    assert result["title"] == "Charge controllers, 3 brand new, sealed"
    assert result["price"] == "$80"
    assert result["location"] == "Roselle, IL"


def test_decimal_price_not_truncated():
    aria = "Apple MacBook Pro, $1,525.00, Kirkland, WA"
    result = app.parse_aria_label(aria)
    assert result["title"] == "Apple MacBook Pro"
    assert result["price"] == "$1,525.00"
    assert result["location"] == "Kirkland, WA"


def test_free_price():
    aria = "Pallet of solar panels, Free, Melrose Park, IL"
    result = app.parse_aria_label(aria)
    assert result["title"] == "Pallet of solar panels"
    assert result["price"] == "Free"
    assert result["location"] == "Melrose Park, IL"


def test_unparseable_garbage_returns_none():
    aria = "asdkfjasldkfj alsdkfj"
    result = app.parse_aria_label(aria)
    assert result["title"] is None
    assert result["price"] is None


# ---------------------------------------------------------------------------
# parse_listings(listings) -> list[dict]  (integration through real BS4 tags)
# ---------------------------------------------------------------------------

def _make_listing(aria_label: str, href: str = "/marketplace/item/123456/"):
    """Build a minimal BS4 container matching what app.py expects:
    a container with an <a href="/marketplace/item/..."> carrying aria-label,
    plus a plausible <img src="...fbcdn..."> so result["image"] also gets set.
    """
    html = (
        f'<div class="listing">'
        f'<a href="{href}" aria-label="{aria_label}"></a>'
        f'<img src="https://scontent.fbcdn.net/fake.jpg">'
        f'</div>'
    )
    soup = BeautifulSoup(html, "html.parser")
    return soup.find("div", class_="listing")


def test_parse_listings_handles_new_and_old_format_mixed():
    listings = [
        _make_listing("Just listed, Renogy 200W Solar Panel, $125, Chicago, IL"),
        _make_listing(
            "Renogy 400Watt Premium Solar Kit, $500, Naperville, IL, listing 123456"
        ),
    ]
    parsed = app.parse_listings(listings)
    assert len(parsed) == 2
    assert parsed[0]["title"] == "Renogy 200W Solar Panel"
    assert parsed[0]["price"] == "$125"
    assert parsed[1]["title"] == "Renogy 400Watt Premium Solar Kit"
    assert parsed[1]["price"] == "$500"


def test_data_quality_guard_errors_above_60_percent_unparsed(caplog):
    # 10 listings, 7 unparseable aria-labels -> 70% unparsed -> error-level alert.
    listings = []
    for i in range(3):
        listings.append(
            _make_listing(f"Good Item {i}, $100, Chicago, IL", href=f"/marketplace/item/{i}/")
        )
    for i in range(7):
        listings.append(
            _make_listing(f"garbled nonsense {i}", href=f"/marketplace/item/bad{i}/")
        )

    with caplog.at_level(logging.DEBUG, logger="app"):
        app.parse_listings(listings)

    error_records = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert error_records, "expected an error-level data-quality alert for 70% unparsed rate"
    combined = "\n".join(r.message for r in error_records)
    assert "7" in combined  # unparsed count
    assert "10" in combined  # total count
    assert "70" in combined  # percentage
    assert "garbled nonsense" in combined  # raw offending aria-label sample
