"""
Description: This file contains the code for Passivebot's Facebook Marketplace Scraper API.
Date Created: 2024-01-24
Date Modified: 2024-09-09
Author: Harminder Nijjar (v1.0.0)
Modified by: SPolton
Version: 1.5.1
Usage: python app.py
"""

import atexit, json, logging, os, random, re, signal, sys, time, urllib.parse, uvicorn
from concurrent.futures import ThreadPoolExecutor
import requests
os.environ.setdefault("DISPLAY", ":99")

from os import getenv
from dotenv import load_dotenv
from bs4 import BeautifulSoup, element

from fastapi import FastAPI, Response, HTTPException
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from playwright.sync_api import sync_playwright
from playwright._impl._errors import TimeoutError

from database import get_or_insert_search_criteria, remove_stale_results, insert_new_results, get_new_results, get_results, set_all_not_new, init_db, Listing
import pyOfferUp
from ebay_motors import EbayMotorsScraper
from models import FBClassBullshit, MARKETPLACE_URL, VEHICLE_SOURCE_CATEGORIES, CRAIGSLIST_CATEGORY_MAP
from human_behavior import human_delay, human_scroll, human_mouse_jitter, stealth_init

# ---------------------------------------------------------------------------
# NHTSA VIN enrichment (optional, best-effort).
#
# nhtsa.py lives in the glue/ package, which is a separate venv/tree from the
# scraper. Add it to sys.path and import defensively: if it can't be loaded the
# scraper must still run normally (enrichment just becomes a no-op).
# ---------------------------------------------------------------------------
sys.path.insert(0, "/opt/dealfinder/glue")
try:
    import nhtsa as _nhtsa  # noqa: E402
except Exception as _e:  # noqa: BLE001
    _nhtsa = None
    logging.getLogger(__name__).warning("NHTSA enrichment unavailable: %s", _e)


def enrich_with_vin(result: dict) -> dict:
    """Best-effort: detect a VIN in the listing's title and attach NHTSA data.

    Adds result['vin'] and result['vin_data'] (a JSON string of decoded fields)
    when a VIN is found and decodes. Always returns the (possibly mutated) dict
    and NEVER raises -- if nhtsa is missing, the VIN is absent, or NHTSA is down,
    the listing passes through untouched.
    """
    if _nhtsa is None:
        return result
    try:
        text = " ".join(str(result.get(k) or "") for k in ("title", "description"))
        vin = _nhtsa.find_vin(text)
        if not vin:
            return result
        decoded = _nhtsa.decode_vin(vin)
        if decoded:
            result["vin"] = vin
            result["vin_data"] = json.dumps(decoded)
    except Exception as exc:  # noqa: BLE001 - enrichment must never break a scrape
        logging.getLogger(__name__).warning("VIN enrichment failed: %s", exc)
    return result

# Retrieve sensitive data from environment variables
load_dotenv()
FB_USER = getenv('FB_USER')
FB_PASSWORD = getenv('FB_PASSWORD')
HOST = getenv('HOST', "127.0.0.1")
PORT = int(getenv("PORT", 8000))

# Configure logging
logging.basicConfig(
    level=logging.DEBUG,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# W11: Persistent Playwright browser
# ---------------------------------------------------------------------------
# Reuse a single Firefox instance + context across all /crawl_marketplace
# calls in a run. Launching Firefox per request was costing 90-150s each and
# causing solar-inverter searches to hit the 300s client timeout.
#
# - One playwright + browser + context for the lifetime of the API process.
# - Each request gets a fresh page (cheap), closed after use.
# - Health check on every access: if browser crashed / disconnected, relaunch.
# - Cookies loaded once into the context; saved back when a login succeeds.
# - Cleanly torn down on process exit (atexit + SIGTERM).
# ---------------------------------------------------------------------------
_pw = None
_browser = None
_context = None

# headless=False is preserved from the original implementation because FB's
# anti-bot heuristics flag headless Firefox aggressively for marketplace
# scraping. We rely on Xvfb (DISPLAY=:99, set at module load) to provide a
# virtual display for the long-lived browser process.
_HEADLESS = False

# user-agent and viewport mirror what crawl_marketplace_logic previously set
# per-request, so cookies/session fingerprint stay consistent across calls.
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:125.0) "
    "Gecko/20100101 Firefox/125.0"
)
_VIEWPORT = {"width": 1280, "height": 800}


def _load_cookies_into(context, file="static/cookies.json"):
    """Load saved cookies into a Playwright context if file exists."""
    if os.path.exists(file):
        try:
            with open(file, "r") as f:
                cookies = json.load(f)
            context.add_cookies(cookies)
            logger.info("Loaded saved cookies into persistent browser context.")
        except Exception as e:
            logger.warning(f"Failed loading cookies into persistent context: {e}")
    else:
        logger.info("Cookies file not found; persistent context starts fresh.")


def _shutdown_browser():
    """Tear down the persistent browser stack. Safe to call multiple times."""
    global _pw, _browser, _context
    try:
        if _context is not None:
            try:
                _context.close()
            except Exception:
                pass
        if _browser is not None:
            try:
                _browser.close()
            except Exception:
                pass
        if _pw is not None:
            try:
                _pw.stop()
            except Exception:
                pass
    finally:
        _pw = None
        _browser = None
        _context = None
        logger.info("Persistent Playwright browser shut down.")


def get_or_create_browser():
    """
    Return a healthy Playwright BrowserContext, launching/relaunching as needed.

    Health check: if the browser handle is gone or disconnected (e.g. Firefox
    crashed, OOM-killed, or the session was invalidated mid-run), we tear down
    the stale state and start fresh.
    """
    global _pw, _browser, _context

    # Fast path: existing browser is alive.
    if _browser is not None and _context is not None:
        try:
            if _browser.is_connected():
                return _context
        except Exception:
            # Any exception talking to the browser handle means it's dead.
            pass
        # Browser handle exists but is unhealthy; reap it.
        logger.warning("Persistent browser unhealthy; relaunching.")
        _shutdown_browser()

    # Cold start (or post-crash relaunch).
    logger.info("Launching persistent Firefox browser (headless=%s).", _HEADLESS)
    _pw = sync_playwright().start()
    # --disable-dev-shm-usage avoids /dev/shm exhaustion in containers when
    # the browser lives a long time and accumulates page allocations.
    _browser = _pw.firefox.launch(
        headless=_HEADLESS,
        args=["--no-sandbox", "--disable-dev-shm-usage"],
    )
    _context = _browser.new_context(
        user_agent=_UA,
        viewport=_VIEWPORT,
    )
    _load_cookies_into(_context)
    return _context


# ---------------------------------------------------------------------------
# Thread affinity for the Playwright sync API.
#
# FastAPI dispatches sync `def` route handlers across an anyio thread pool
# (any free worker). Playwright's sync API binds its dispatcher greenlet to
# the thread that first creates the playwright/browser objects. A later
# request landing on a *different* worker thread raises
#   greenlet.error: cannot switch to a different thread
# and the FB crawl returns 0 results (intermittent, scheduling-dependent).
#
# Fix: run every Playwright-touching call on ONE dedicated worker thread via a
# single-thread executor. The greenlet binding is then always valid.
# ---------------------------------------------------------------------------
_pw_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="playwright")


def run_on_pw(fn, *args, **kwargs):
    """Run a Playwright-touching callable on the dedicated browser thread.

    Why: Playwright sync API is thread-affine; FastAPI sync handlers run on a
    thread pool, so browser calls must be pinned to one thread to avoid
    greenlet.error: cannot switch to a different thread.
    What: Submits fn(*args, **kwargs) to the single-thread executor and blocks
    for its result, re-raising any exception in the caller's thread.
    Test: Hit /crawl_marketplace/new_results repeatedly; all calls must return
    200 with no 'cannot switch to a different thread' in scraper.log.
    """
    return _pw_executor.submit(fn, *args, **kwargs).result()


# Register cleanup hooks so we don't leak Firefox processes on shutdown.
atexit.register(_shutdown_browser)


def _signal_cleanup(signum, _frame):
    logger.info(f"Received signal {signum}; shutting down browser and exiting.")
    _shutdown_browser()
    # Exit through sys.exit so atexit re-entry is a no-op (idempotent).
    sys.exit(0)


for _sig in (signal.SIGTERM, signal.SIGINT):
    try:
        signal.signal(_sig, _signal_cleanup)
    except (ValueError, OSError):
        # signal.signal only works in the main thread; uvicorn workers spawned
        # outside main thread won't allow this. Best-effort registration.
        pass


# Create an instance of the FastAPI class.
app = FastAPI()
# Configure CORS
origins = [
    "http://localhost",
    "http://localhost:8000",
    "http://localhost:3000",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)

# Route to the root endpoint.
@app.get("/")
def root() -> Response:
    """Homepage"""
    return Response(
        "Welcome to Passivebot's Facebook Marketplace API. "
        "Documentation is currently being worked on along with the API. "
        "Some planned features currently in the pipeline are a "
        "ReactJS frontend, MongoDB database, and Google Authentication."
    )


@app.get("/crawl_marketplace")
def crawl_marketplace(city: str, category: str, query: str) -> JSONResponse:
    """
    Attempts to scrape Facebook Marketplace for listing information.
    Returns: A JSON Response containing a list of dictionaries.
    Throws: HTTPException 500 on RuntimeError.
    """
    try:
        results = run_on_pw(crawl_marketplace_logic, city, category, query)
        return JSONResponse(results)
    except AssertionError as e:
        raise HTTPException(401, str(e))
    except RuntimeError as e:
        raise HTTPException(500, str(e))
    except Exception as e:
        logger.critical("", exc_info=True)
        raise HTTPException(500, str(e))


@app.get("/crawl_marketplace/new_results")
def crawl_marketplace_new_results(city: str, category: str, query: str) -> JSONResponse:
    """
    Attempts to scrape Facebook Marketplace for new listings.
    Results are compared to the previous results.
    Returns: A JSON Response containing a list of new listings.
    Throws: HTTPException 500 on RuntimeError
    """
    try:
        logger.debug("Entering crawl_marketplace_new_listings")
        results = run_on_pw(crawl_marketplace_logic, city, category, query)

        if len(results) > 0 and category != "test":
            search_id = get_or_insert_search_criteria(city, category, query)
            logger.info(f"Accessing database with search_id {search_id}")

            remove_stale_results(search_id, results)
            insert_new_results(search_id, results)
            new_results = get_new_results(search_id)
            db_results = get_results(search_id)
            set_all_not_new(search_id)

            logger.info(f"Found {len(new_results)} new listings.")
            return JSONResponse(db_results)
        return JSONResponse(results)

    except AssertionError as e:
        raise HTTPException(401, str(e))
    except RuntimeError as e:
        raise HTTPException(500, str(e))
    except Exception as e:
        logger.critical("", exc_info=True)
        raise HTTPException(500, str(e))


def crawl_marketplace_logic(city, category, query):
    """
    Returns a list of listings
    """
    # logger.debug(f"Params: {city}, {category}, {query}")

    # source_category (e.g. "vehicles") may be embedded in the compound query
    # string. When present it overrides ONLY the marketplace URL category
    # section (so a car search hits /marketplace/{city}/vehicles) while the DB
    # `category` passed to get_or_insert_search_criteria stays unchanged for
    # scoring. We also strip source_category out of the FB query string so FB
    # never sees an unknown param.
    url_category = category
    if "source_category=" in (query or ""):
        kept = []
        for part in query.split("&"):
            if part.startswith("source_category="):
                sc = urllib.parse.unquote_plus(part.split("=", 1)[1])
                url_category = VEHICLE_SOURCE_CATEGORIES.get(sc, sc)
            else:
                kept.append(part)
        query = "&".join(kept)

    # Define the URL to scrape.
    inputs = (city, url_category, query)
    marketplace_url = MARKETPLACE_URL.format(*inputs)
    logger.info(f"Marketplace URL: {marketplace_url}")

    # Testing gui, remove later
    if category=="test":
        time.sleep(1)
        return [{
            "image": "https://scontent.fyyc8-1.fna.fbcdn.net/v/t45.5328-4/459002811_1615008492394078_3238608714812733174_n.jpg?stp=c0.43.261.261a_dst-jpg_p261x260&_nc_cat=111&ccb=1-7&_nc_sid=247b10&_nc_ohc=xmu2EIsIktQQ7kNvgF31Fam&_nc_ht=scontent.fyyc8-1.fna&_nc_gid=AzQb3MuKJAjgBnhI531M_H-&oh=00_AYA6PGkYXBpPw7PuF3-d_n4gp0LV7fw7qrylUGSOW47keQ&oe=66E564BA",
            "title": "Apple iPad 7th Gen",
            "price": "CA$120",
            "url": "https://www.facebook.com/marketplace/item/1029513038667252/",
            "location": city,
            "is_new": True
        }]

    # Get listings using the persistent Playwright browser. Cookies were loaded
    # into the context when it was first created; we just open a fresh page.
    page = None
    try:
        context = get_or_create_browser()
        logger.debug("Opening new page on persistent browser context")
        page = context.new_page()

        # Inject stealth scripts before any navigation
        stealth_init(page)

        logger.debug(f"Opening {marketplace_url}")
        page.goto(marketplace_url)
        human_delay(1200, 2800)

        # Listen for dialog events and handle them
        def handle_dialog(dialog):
            logger.debug(f"Dialog detected with type: {dialog.type}")
            dialog.dismiss()  # or dialog.accept() based on the scenario

        page.on("dialog", handle_dialog)

        # Attempt login if prompted
        logged_in = True
        login_attempts = 0
        while login_attempts < 3 and page.locator("div#loginform").is_visible():
            login_attempts += 1
            logged_in = False
            logged_in = attempt_login(page)
            logger.debug(f"login status: {logged_in}")
            page.wait_for_load_state("networkidle")
            human_delay(800, 2000)

        if not logged_in and login_attempts >= 3:
            logger.error("Could not login after 3 attempts.")
            raise AssertionError("Failed to login to Facebook")

        logger.info("Finished login step.")

        if not logged_in:
            try:
                # close potential login popup
                page.wait_for_load_state("networkidle")
                close_button = page.query_selector('div[aria-label="Close"][role="button"]')
                if close_button.is_visible():
                    human_mouse_jitter(page)
                    close_button.click()
                    human_delay(500, 1200)
                    logger.debug("Closed Login Popup.")
            except AttributeError:
                pass
        else:
            # Persist any refreshed session cookies back to disk so the next
            # cold start of the API picks them up.
            save_cookies(context)

        # TODO: Other popups are preventing scrolling.
        # i.e. "Allow facebook.com to send notifications" popup

        # Scroll down page to load more listings using human_scroll for realism.
        # Scroll until no new listing cards appear for N consecutive scrolls, with a
        # hard cap so a broken page can never wedge the scraper. The listing selector
        # below mirrors the one used by the parser further down so the count we track
        # is the same set of items we will ultimately extract.
        MAX_SCROLLS = 40
        NO_NEW_RESULTS_LIMIT = 3
        prev_count = 0
        no_new_streak = 0
        for scroll_i in range(MAX_SCROLLS):
            human_scroll(page, "down")
            page.wait_for_load_state()
            page.wait_for_timeout(1500)
            try:
                current_count = page.locator("a[href*='/marketplace/item/']").count()
            except Exception as exc:
                logger.debug(f"Scroll {scroll_i}: count failed ({exc}); breaking")
                break
            logger.debug(f"Scroll {scroll_i}: {current_count} listing anchors visible")
            if current_count <= prev_count:
                no_new_streak += 1
                if no_new_streak >= NO_NEW_RESULTS_LIMIT:
                    logger.debug("No new listings for %d consecutive scrolls; stopping" % no_new_streak)
                    break
            else:
                no_new_streak = 0
            prev_count = current_count

        page.wait_for_load_state()
        html = page.content()
        # DEBUG: save raw HTML so we can inspect current FB selectors
        with open("/tmp/fb_marketplace_raw.html", "w") as _dbg:
            _dbg.write(html)
        soup = BeautifulSoup(html, "html.parser")

        # Find listing containers via stable marketplace item hrefs
        # More robust than class-based selectors which Facebook changes frequently
        raw_links = soup.find_all(
            "a", href=re.compile(r"/marketplace/item/")
        )
        # Deduplicate by URL, walk up to listing container div
        seen = set()
        listings = []
        for link in raw_links:
            href = link.get("href", "")
            item_id = href.split("/marketplace/item/")[1].split("/")[0].split("?")[0]
            if item_id in seen:
                continue
            seen.add(item_id)
            container = link
            for _ in range(12):
                container = container.parent
                if container is None:
                    break
                cls = container.get("class", [])
                if container.name == "div" and 8 <= len(cls) <= 20:
                    break
            if container:
                listings.append(container)
        parsed = parse_listings(listings)

        # Vehicle searches (/marketplace/{city}/vehicles): best-effort NHTSA VIN
        # enrichment when a VIN appears in the listing title. No-op otherwise.
        if url_category == "vehicles":
            for rec in parsed:
                enrich_with_vin(rec)

        logger.debug("Returning JSON; page closed, browser kept alive\n")
        return parsed

    except Exception as e:
        logger.critical("Fatal crash when parsing browser page\n", exc_info=True)
        raise RuntimeError(f"Unexpected crash during parsing. {e}")
    finally:
        # Always close the per-request page so we don't leak tabs in the
        # long-lived browser context. The browser/context themselves stay up.
        if page is not None:
            try:
                page.close()
            except Exception:
                pass


def attempt_login(page):
    """
    Attempts to enter login info into the form. Assumes that the form exists,
    else, will timeout in 2 seconds.
    Returns: True if the login actions happened sucessfully, False otherwise.
    """
    logger.info("Attempting to login...")
    try:
        page.locator("div#loginform").wait_for(timeout=2000, state="visible")
        # Playwright auto-waits before doing actions.
        human_mouse_jitter(page)
        page.locator('input[name="email"]').fill(FB_USER)
        human_delay(400, 900)
        page.locator('input[name="pass"]').fill(FB_PASSWORD)
        human_delay(300, 700)
        page.locator('button[name="login"]').click()
        human_delay(1500, 3000)
        return True

    except TimeoutError as timeout:
        logger.warning(f"Timeout on login attempt. {timeout}")
    return False


# Anchored on the price token (not field position) so both aria-label formats
# parse with one regex: new-format listings carry an optional leading badge and
# drop the trailing ", listing <id>" suffix; legacy listings have the suffix and
# no badge. Both title and location use lazy .+? (not [^,]+) so they survive
# internal commas (e.g. a title with an embedded list, or "Chicago, IL").
ARIA_LABEL_RE = re.compile(
    r"^(?:(?:Just listed|Just reduced|New listing)\s*,\s*)?"
    r"(?P<title>.+?)\s*,\s*"
    r"(?P<price>\$[\d,]+(?:\.\d{1,2})?|Free|\$0)\s*,\s*"
    r"(?P<location>.+?)"
    r"(?:\s*,\s*listing\s+\d+)?\s*$"
)


def parse_aria_label(aria: str) -> dict[str, str | None]:
    """Extract title/price/location from a Marketplace listing aria-label.

    Why: Facebook changed the aria-label format (~2026-12-11): new-format
    listings prepend an optional badge ("Just listed", "Just reduced", "New
    listing") and drop the trailing ", listing <id>" suffix, while
    legacy-format listings (no badge, with the suffix) still show up mixed
    in the same scrape. A single price-anchored regex replaces the old
    position-based comma-split fallback, which mangled titles/locations
    containing commas and truncated decimal prices like "$1,525.00" to "$1".
    What: Returns {"title": str|None, "price": str|None, "location": str|None}.
    All three are None when `aria` doesn't match either known format.
    Test: parse_aria_label("Just listed, Renogy 200W Solar Panel, $125, Chicago, IL")
    returns title="Renogy 200W Solar Panel", price="$125", location="Chicago, IL";
    parse_aria_label("asdkfjasldkfj alsdkfj") returns all three as None.
    """
    match = ARIA_LABEL_RE.match(aria)
    if not match:
        return {"title": None, "price": None, "location": None}
    return {
        "title": match.group("title").strip(),
        "price": match.group("price").strip(),
        "location": match.group("location").strip(),
    }


def parse_listings(listings):
    """
    Parses listing containers. Extracts data from aria-label (stable) and image src.
    aria-label format: "[badge, ]TITLE, $PRICE, LOCATION[, listing ID]"
    """
    logger.info("Parsing listings...")
    unparsed_arias: list[str] = []
    parsed = []
    for i, listing in enumerate(listings):
        result: dict[str, str | list[str] | bool | None] = {
            "url": None,
            "title": None,
            "price": None,
            "location": None,
            "image": None,
            "is_new": False
        }

        # Find the marketplace item link within the container
        link = listing.find("a", href=re.compile(r"/marketplace/item/"))
        if not link:
            continue

        # Extract URL
        href = link.get("href", "")
        url_clean = href.split("/?")[0].split("?")[0]
        result["url"] = f"https://www.facebook.com{url_clean}/"

        # Parse aria-label: "[badge, ]Title, $Price, Location[, listing ID]"
        aria = link.get("aria-label", "")
        if aria:
            parsed_aria = parse_aria_label(aria)
            result["title"] = parsed_aria["title"]
            result["price"] = parsed_aria["price"]
            result["location"] = parsed_aria["location"]
            if parsed_aria["title"] is None or parsed_aria["price"] is None:
                unparsed_arias.append(aria)
        else:
            unparsed_arias.append(aria)

        # Image: first img with a real src in the container
        for img in listing.find_all("img"):
            src = img.get("src", "")
            if src and ("scontent" in src or "fbcdn" in src or src.startswith("http")):
                result["image"] = src
                break

        if result["url"]:
            parsed.append(result)
        else:
            logger.warning(f"Listing {i} has no URL, skipping")

            # Append the parsed data to the list.
            if any(result.values()):
                logger.debug(f"Found listing {i}: {result['title']}")
                parsed.append(result)
            else:
                logger.warning(f"Couldn't parse listing number {i}")
                if listing.string:
                    logger.debug(f"Listing {i} text: {listing.string}")
                    with open("static/failed_listing.html", "a", encoding="utf-8") as file:
                        file.write(listing.string)
                        file.write("\n------------------\n")
                else:
                    logger.debug(f"Listing {i} has no text")

    # Data-quality guard: if a sizeable scrape run (>=10 listings) has a high
    # share of unparseable aria-labels, the markup likely shifted again and a
    # silent partial-parse would otherwise go unnoticed. Warn above 30%
    # unparsed, escalate to error above 60%, each time including a raw sample
    # so the new format can be diagnosed without re-scraping.
    total = len(listings)
    unparsed_count = len(unparsed_arias)
    if total >= 10 and unparsed_count:
        pct = unparsed_count / total * 100
        sample = unparsed_arias[0]
        message = (
            f"Data-quality alert: {unparsed_count}/{total} listings "
            f"({pct:.0f}%) had unparseable aria-labels. "
            f"Sample: {sample!r}"
        )
        if pct > 60:
            logger.error(message)
        elif pct > 30:
            logger.warning(message)

    logger.info(f'Parsed {len(parsed)} listings.')
    return parsed


_YEAR_RE = re.compile(r"\b(19[89]\d|20[0-3]\d)\b")          # plausible model year
_MILEAGE_RE = re.compile(r"([\d,]{3,7})\s*(?:miles|mi\b|k\s*mi)", re.IGNORECASE)


def _apply_vehicle_fields(rec: dict, structured: dict) -> None:
    """Populate make/model/year/mileage/condition/vin on a listing dict.

    Prefers structured values (from JSON-LD) and falls back to parsing the
    listing title for a model year and mileage. Empty/None values are dropped
    so we never overwrite a real value with a blank one.
    """
    for k, v in (structured or {}).items():
        if v not in (None, "", []):
            rec[k] = v

    title = rec.get("title") or ""
    if not rec.get("year"):
        ym = _YEAR_RE.search(title)
        if ym:
            rec["year"] = ym.group(1)
    if not rec.get("mileage"):
        mm = _MILEAGE_RE.search(title)
        if mm:
            rec["mileage"] = mm.group(1).replace(",", "")


def crawl_craigslist_logic(query: str, postal: str = "60098",
                            distance: int = 100, category: str = "sss",
                            source_category: str | None = None) -> list[dict]:
    """Scrape Craigslist search results for Woodstock IL area.

    `category` is the DealFinder scoring/DB category (e.g. "search") and stays
    overloaded across all sources. `source_category`, when provided, overrides
    ONLY the Craigslist URL section so a car query can hit /search/cta
    (cars+trucks) without changing the DB category used for scoring. The CTA
    section exposes vehicle-specific fields (make/model/year/mileage/condition)
    which we capture when present.
    """

    # source_category wins when set (e.g. "cta" or "vehicles" -> cta), else fall
    # back to mapping the scoring category, else pass a short raw code through.
    lookup = source_category or category
    cl_category = CRAIGSLIST_CATEGORY_MAP.get(
        lookup, lookup if lookup and len(lookup) <= 4 else "sss"
    )
    is_vehicle = cl_category == "cta"

    url = f"https://chicago.craigslist.org/search/{cl_category}"
    params = {
        "query":           query,
        "postal":          postal,
        "search_distance": distance,
        "hasPic":          1,
        "sort":            "date",
    }
    headers = {
        "User-Agent":      ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/120.0.0.0 Safari/537.36"),
        "Accept-Language": "en-US,en;q=0.9",
        "Accept":          "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }

    try:
        time.sleep(random.uniform(1.5, 3.0))
        resp = requests.get(url, params=params, headers=headers, timeout=20)
        resp.raise_for_status()
    except Exception as e:
        logger.error(f"Craigslist request failed: {e}")
        return []

    soup = BeautifulSoup(resp.text, "html.parser")

    # Try JSON-LD first (new Craigslist structure)
    script_tag = soup.select_one("script[id='ld_searchpage_results']")
    results: list[dict] = []

    # Craigslist's ld_searchpage_results JSON-LD items do NOT carry a posting
    # URL, but the posting anchors are present in the DOM in the SAME order as
    # the JSON-LD array. Collect ordered unique posting hrefs so we can backfill
    # each result's url by position (the url is the DB key, so without this CTA
    # results would be dropped at insert time).
    ordered_post_urls: list[str] = []
    _seen_post = set()
    for _a in soup.find_all("a", href=re.compile(r"/d/.*\.html")):
        _href = _a.get("href", "")
        if _href and not _href.startswith("http"):
            _href = "https://chicago.craigslist.org" + _href
        if _href and _href not in _seen_post:
            _seen_post.add(_href)
            ordered_post_urls.append(_href)

    if script_tag:
        try:
            json_data = json.loads(script_tag.text).get("itemListElement", [])
            for _idx, entry in enumerate(json_data):
                item   = entry.get("item", {})
                offers = item.get("offers", {})
                loc    = offers.get("availableAtOrFrom", {}).get("address", {})
                images = item.get("image", [])

                price = None
                try:
                    raw_price = offers.get("price")
                    if raw_price is not None:
                        price = float(raw_price)
                except (ValueError, TypeError):
                    pass

                locality = loc.get("addressLocality", "")
                region   = loc.get("addressRegion", "")
                location = ", ".join(p for p in [locality, region] if p)

                # Backfill the posting URL by position when the JSON-LD item has
                # none (the normal case on the modern CTA/SSS pages).
                item_url = item.get("url", "")
                if not item_url and _idx < len(ordered_post_urls):
                    item_url = ordered_post_urls[_idx]

                rec = {
                    "title":    item.get("name", ""),
                    "price":    f"${int(price)}" if price is not None else None,
                    "url":      item_url,
                    "location": location,
                    "image":    (images[0] if isinstance(images, list) and images
                                 else images if isinstance(images, str) else None),
                    "is_new":   False,
                }

                # CTA (cars+trucks) listings expose vehicle-specific fields in the
                # JSON-LD item. Capture whatever is present; fall back to parsing
                # the title for year when the structured field is absent.
                if is_vehicle:
                    brand = item.get("brand")
                    if isinstance(brand, dict):
                        brand = brand.get("name")
                    odometer = item.get("mileageFromOdometer")
                    if isinstance(odometer, dict):
                        odometer = odometer.get("value")
                    vehicle_fields = {
                        "make":      brand or item.get("manufacturer"),
                        "model":     item.get("model"),
                        "year":      item.get("modelDate") or item.get("vehicleModelDate"),
                        "mileage":   odometer,
                        "condition": item.get("itemCondition"),
                        "vin":       item.get("vehicleIdentificationNumber"),
                    }
                    _apply_vehicle_fields(rec, vehicle_fields)
                    enrich_with_vin(rec)

                results.append(rec)
        except (json.JSONDecodeError, KeyError, TypeError) as e:
            logger.warning(f"Craigslist JSON-LD parse failed: {e}, falling back to HTML")

    # Fallback: parse HTML directly if JSON-LD not available or empty
    if not results:
        for li in soup.select("li.cl-search-result, li.result-row"):
            try:
                title_el = li.select_one("a.cl-app-anchor span.label, .result-title")
                price_el = li.select_one(".priceinfo, .result-price")
                link_el  = li.select_one("a.cl-app-anchor, a.result-title")
                img_el   = li.select_one("img")
                loc_el   = li.select_one(".meta .separator ~ span, .result-hood")

                title      = title_el.get_text(strip=True) if title_el else ""
                price_text = price_el.get_text(strip=True) if price_el else ""
                price_str  = None
                m = re.search(r'[\d,]+', price_text)
                if m:
                    try:
                        price_str = f"${int(float(m.group().replace(',', '')))}"
                    except ValueError:
                        pass

                href = link_el.get("href", "") if link_el else ""
                if href and not href.startswith("http"):
                    href = "https://chicago.craigslist.org" + href

                image    = img_el.get("src") if img_el else None
                location = loc_el.get_text(strip=True).strip("()") if loc_el else ""

                if title:
                    rec = {
                        "title":    title,
                        "price":    price_str,
                        "url":      href,
                        "location": location,
                        "image":    image,
                        "is_new":   False,
                    }
                    if is_vehicle:
                        # No structured fields in the HTML list view; derive year
                        # from the title and attempt VIN enrichment from the title.
                        _apply_vehicle_fields(rec, {})
                        enrich_with_vin(rec)
                    results.append(rec)
            except Exception:
                continue

    logger.info(f"Craigslist '{query}' => {len(results)} results")
    return results


@app.get("/crawl_craigslist/new_results")
def crawl_craigslist_new_results(city: str, category: str, query: str) -> JSONResponse:
    """
    Scrape Craigslist and store results in the same DB as FB Marketplace.
    Query string format mirrors the FB endpoint:
      query=<term>&minPrice=50&maxPrice=800&radiusOverride=100
    Returns: A JSON Response containing a list of listings (same schema as FB endpoint).
    """
    try:
        logger.debug("Entering crawl_craigslist_new_results")

        # Parse the compound query string (same format as FB endpoint)
        params: dict[str, str] = {}
        for part in query.split("&"):
            if "=" in part:
                k, v = part.split("=", 1)
                params[urllib.parse.unquote_plus(k)] = urllib.parse.unquote_plus(v)

        search_term = params.get("query", "")
        distance    = int(params.get("radiusOverride", 100))
        # source_category (e.g. "cta") overrides the Craigslist URL section for
        # vehicle searches without changing the scoring/DB category.
        source_category = params.get("source_category")

        results = crawl_craigslist_logic(search_term, postal="60098",
                                          distance=distance, category=category,
                                          source_category=source_category)

        if results and category != "test":
            # Use city="craigslist" to keep CL results in a separate search_criteria row
            # from FB results so stale-removal doesn't cross-contaminate the two sources.
            search_id = get_or_insert_search_criteria("craigslist", category, query)
            logger.info(f"Craigslist DB search_id={search_id}")

            remove_stale_results(search_id, results)
            insert_new_results(search_id, results)
            new_results = get_new_results(search_id)
            db_results  = get_results(search_id)
            set_all_not_new(search_id)

            logger.info(f"Craigslist: {len(new_results)} new listings stored.")
            return JSONResponse(db_results)

        return JSONResponse(results)

    except Exception as e:
        logger.error(f"Craigslist crawl error: {e}", exc_info=True)
        return JSONResponse(content=[], status_code=200)




def crawl_offerup_logic(query: str, lat: float = 42.3147, lon: float = -88.4487,
                        pickup_distance: int = 50) -> list[dict]:
    """Search OfferUp using pyOfferUp library.

    Why: the radius was previously hardcoded (pyOfferUp default 50mi), so an
    IL-anchored search could not be widened/narrowed and OfferUp returned
    out-of-region listings. pickup_distance is forwarded to OfferUp's GraphQL
    'distance' param so the caller's radiusOverride is honored.
    What: queries OfferUp by lat/lon within pickup_distance miles, returns
    normalized listing dicts (title, price, url, location, image, source).
    Test: call with pickup_distance=100 and confirm scraper.log shows the query
    and that returned locations skew nearer; pass 5 and confirm fewer/closer hits.
    """
    try:
        time.sleep(random.uniform(1.0, 2.5))
        posts = pyOfferUp.get_listings_by_lat_lon(
            query=query,
            lat=lat,
            lon=lon,
            limit=100,
            pickup_distance=pickup_distance
        )
        results = []
        for p in posts:
            price = None
            try:
                price_str = str(p.get("price", "") or "")
                price_str = price_str.replace("$", "").replace(",", "").strip()
                if price_str and price_str != "0":
                    price = f"${price_str}"
            except Exception:
                pass

            results.append({
                "title": p.get("title", ""),
                "price": price,
                "url": p.get("listingUrl", ""),
                "location": p.get("locationName", ""),
                "image": (p.get("image") or {}).get("url") if isinstance(p.get("image"), dict) else p.get("image"),
                "source": "offerup",
            })

        logger.info(f"OfferUp {query!r} => {len(results)} results")
        return results
    except Exception as e:
        logger.error(f"OfferUp error for {query!r}: {e}")
        return []


@app.get("/crawl_offerup/new_results")
def crawl_offerup_new_results(city: str, category: str, query: str) -> JSONResponse:
    """Search OfferUp and store results. Same interface as FB/CL endpoints."""
    try:
        logger.debug("Entering crawl_offerup_new_results")

        params: dict[str, str] = {}
        for part in query.split("&"):
            if "=" in part:
                k, v = part.split("=", 1)
                params[urllib.parse.unquote_plus(k)] = urllib.parse.unquote_plus(v)

        search_term = params.get("query", "")
        # Honor radiusOverride from the query string (default 50mi to match
        # pyOfferUp). Previously this was parsed nowhere and OfferUp returned
        # nationwide listings for a locally-anchored search.
        try:
            radius = int(params.get("radiusOverride", 50))
        except (TypeError, ValueError):
            radius = 50
        results = crawl_offerup_logic(search_term, pickup_distance=radius)

        if results and category != "test":
            search_id = get_or_insert_search_criteria("offerup", category, query)
            logger.info(f"OfferUp DB search_id={search_id}")

            remove_stale_results(search_id, results)
            insert_new_results(search_id, results)
            new_results = get_new_results(search_id)
            db_results  = get_results(search_id)
            set_all_not_new(search_id)

            logger.info(f"OfferUp: {len(new_results)} new listings stored.")
            return JSONResponse(db_results)

        return JSONResponse(results)

    except Exception as e:
        logger.error(f"OfferUp crawl error: {e}", exc_info=True)
        return JSONResponse(content=[], status_code=200)


@app.get("/crawl_ebay/new_results")
def crawl_ebay_new_results(city: str, category: str, query: str) -> JSONResponse:
    """Search eBay Motors and store results. Same interface as FB/CL/OfferUp endpoints."""
    try:
        logger.debug("Entering crawl_ebay_new_results")

        params: dict[str, str] = {}
        for part in query.split("&"):
            if "=" in part:
                k, v = part.split("=", 1)
                params[urllib.parse.unquote_plus(k)] = urllib.parse.unquote_plus(v)

        search_term = params.get("query", "")
        min_price_str = params.get("minPrice")
        max_price_str = params.get("maxPrice")
        min_price = float(min_price_str) if min_price_str else None
        max_price = float(max_price_str) if max_price_str else None

        scraper = EbayMotorsScraper()
        results = scraper.search(
            search_term,
            max_results=50,
            min_price=min_price,
            max_price=max_price,
        )

        if results and category != "test":
            search_id = get_or_insert_search_criteria("ebay", category, query)
            logger.info(f"eBay DB search_id={search_id}")

            remove_stale_results(search_id, results)
            insert_new_results(search_id, results)
            new_results = get_new_results(search_id)
            db_results  = get_results(search_id)
            set_all_not_new(search_id)

            logger.info(f"eBay: {len(new_results)} new listings stored.")
            return JSONResponse(db_results)

        return JSONResponse(results)

    except Exception as e:
        logger.error(f"eBay crawl error: {e}", exc_info=True)
        return JSONResponse(content=[], status_code=200)

def save_cookies(context, file="static/cookies.json"):
    cookies = context.cookies()
    with open(file, "w") as f:
        json.dump(cookies, f)
        logger.info("Saved cookies to file.")

def load_cookies(context, file="static/cookies.json"):
    if os.path.exists(file):
        with open(file, "r") as f:
            cookies = json.load(f)
            context.add_cookies(cookies)
            logger.info("Loaded saved cookies from file to context.")
    else:
        logger.info("Cookies file not found. Proceeding without loading cookies.")


@app.get("/return_ip_information")
def return_ip_information() -> JSONResponse:
    """Does exactly what you'd think it'd do"""
    response = {
        "ip_address": "",
        "country": "",
        "location": "",
        "isp": "",
        "hostname": "",
        "type": "",
        "version": "",
    }
    # Initialize the session using Playwright.
    with sync_playwright() as p:
        # Open a new browser page.
        browser = p.firefox.launch()
        page = browser.new_page()
        # Navigate to the URL.
        page.goto("https://www.ipburger.com/")
        # Wait for the page to load.
        time.sleep(5)
        # Get the HTML content of the page.
        html = page.content()
        # Beautify the HTML content.
        soup = BeautifulSoup(html, "html.parser")
        # Find the IP address.
        if ip_address := soup.find("span", id="ipaddress1"):
            response["ip_address"] = ip_address.text
        # Find the country.
        if country := soup.find("strong", id="country_fullname"):
            response["ip_address"] = country.text
        # Find the location.
        if location := soup.find("strong", id="location"):
            response["ip_address"] = location.text
        # Find the ISP.
        if isp := soup.find("strong", id="isp"):
            response["ip_address"] = isp.text
        # Find the Hostname.
        if hostname := soup.find("strong", id="hostname"):
            response["ip_address"] = hostname.text
        # Find the Type.
        if ip_type := soup.find("strong", id="ip_type"):
            response["ip_address"] = ip_type.text
        # Find the version.
        if version := soup.find("strong", id="version"):
            response["ip_address"] = version.text
        # Close the browser.
        browser.close()
        # Return the IP information as JSON.
        return JSONResponse(response)


if __name__ == "__main__":
    # Init database
    try:
        init_db()
    except Exception as e:
        logger.warning(f"Database Error\n{e}")
    print()

    # Run the app.
    uvicorn.run(
        # Specify the app as the FastAPI app.
        "app:app",
        host = HOST,
        port = PORT,
        log_level = "debug"
    )
