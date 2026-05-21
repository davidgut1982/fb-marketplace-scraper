"""
Human-behavior wrapper for Playwright (sync) -- anti-detection layer.
Provides: human_delay, human_scroll, human_mouse_jitter, stealth_init
Uses sync Playwright API to match app.py.
"""
import random
import time
from playwright.sync_api import Page


def human_delay(min_ms: int = 800, max_ms: int = 3000) -> None:
    """Sleep a random duration. Call between every meaningful page action."""
    time.sleep(random.uniform(min_ms / 1000, max_ms / 1000))


def human_scroll(page: Page, direction: str = "down") -> None:
    """Scroll in irregular increments with occasional backscrolls (humans re-read)."""
    increments = random.randint(2, 5)
    for _ in range(increments):
        delta = random.randint(200, 600) * (1 if direction == "down" else -1)
        page.mouse.wheel(0, delta)
        human_delay(400, 1200)
    if random.random() < 0.15:
        page.mouse.wheel(0, -random.randint(100, 400))
        human_delay(500, 1500)


def human_mouse_jitter(page: Page) -> None:
    """Occasionally move the mouse to a random position (30% of calls)."""
    if random.random() < 0.3:
        x = random.randint(100, 1200)
        y = random.randint(100, 700)
        page.mouse.move(x, y, steps=random.randint(5, 15))
        human_delay(200, 800)


def stealth_init(page: Page) -> None:
    """Remove the most obvious Playwright automation fingerprints."""
    page.add_init_script("""
        Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
        window.chrome = {runtime: {}};
        Object.defineProperty(navigator, 'plugins', {
            get: () => [{name:'Chrome PDF Plugin', filename:'internal-pdf-viewer'},
                        {name:'Chrome PDF Viewer', filename:'mhjfbmdgcfjbbpaeojofohoefgiehjai'},
                        {name:'Native Client', filename:'internal-nacl-plugin'}]
        });
        Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
    """)
