"""Browser smoke test: /map must back off, and say so, when its data source is down.

Regression guard for the unbounded tile-retry storm found in the 2026-09-28 and
2026-10-02 audits. With no STATS_POSTGRES_DSN the app really has no map source,
so every tile request is a genuine 503. Skipped when Playwright or a browser
is unavailable.
"""

import socket
import threading
import time
from types import SimpleNamespace

import pytest

playwright_sync = pytest.importorskip("playwright.sync_api")
uvicorn = pytest.importorskip("uvicorn")


@pytest.fixture(scope="module")
def server():
    from land_registry.main import app
    from land_registry.routers.auth import get_current_user, get_current_user_optional

    overridden = (get_current_user, get_current_user_optional)
    previous = {key: app.dependency_overrides.get(key) for key in overridden}
    test_user = SimpleNamespace(
        id="browser-test-user", email="browser-test@example.test", first_name="Browser",
        last_name="Test", full_name="Browser Test", image_url=None,
    )
    for key in overridden:
        app.dependency_overrides[key] = lambda: test_user

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    instance = uvicorn.Server(config)
    thread = threading.Thread(target=instance.run, daemon=True)
    thread.start()
    deadline = time.time() + 20
    while not instance.started and time.time() < deadline:
        time.sleep(0.1)
    assert instance.started, "test server did not start"
    yield f"http://127.0.0.1:{port}"
    instance.should_exit = True
    thread.join(timeout=10)
    for key, value in previous.items():
        if value is None:
            app.dependency_overrides.pop(key, None)
        else:
            app.dependency_overrides[key] = value


@pytest.fixture(scope="module")
def browser():
    with playwright_sync.sync_playwright() as p:
        try:
            instance = p.chromium.launch()
        except Exception as exc:  # browser binaries not installed
            pytest.skip(f"Chromium unavailable: {exc}")
        yield instance
        instance.close()


def test_map_backs_off_and_reports_outage(server, browser):
    page = browser.new_page(viewport={"width": 1280, "height": 800}, locale="en-US")
    tile_requests = []
    page.on("request", lambda r: tile_requests.append(r.url) if "/api/v1/tiles/" in r.url else None)
    # Libraries come from CDNs, so scripts and styles must load. Block only the
    # data traffic (basemap tiles, geocoder) to keep the run quiet and fast.
    page.route(
        "**/*",
        lambda route: route.abort()
        if not route.request.url.startswith(server) and route.request.resource_type in {"fetch", "xhr", "image"}
        else route.continue_(),
    )
    page.goto(f"{server}/map?lat=45.4384&lng=10.9916&zoom=15", wait_until="domcontentloaded")
    # Retries back off (8 s, then 16 s) and give up; allow them to finish,
    # then require the page to go quiet. An uncapped loop never does.
    page.wait_for_timeout(32000)
    seen_after_settle = len(tile_requests)
    page.wait_for_timeout(5000)
    seen_later = len(tile_requests)
    assert seen_later == seen_after_settle, f"still retrying: {seen_after_settle} -> {seen_later} tile requests"

    if "could not be initialised" in page.inner_text("body").lower():
        pytest.skip("map libraries could not be loaded from their CDNs (offline?)")
    banner = page.locator("#mapSourceBanner")
    assert banner.is_visible(), "the outage must be visible to the user"
    assert "unavailable" in banner.inner_text().lower()
    page.close()


def test_shortlist_toggle_opens_and_closes_the_panel(server, browser):
    """The toggle once threw a ReferenceError, leaving the panel unreachable."""
    page = browser.new_page(viewport={"width": 1280, "height": 800}, locale="en-US")
    page_errors = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))
    page.goto(f"{server}/map", wait_until="load")
    page.wait_for_timeout(1500)
    if "could not be initialised" in page.inner_text("body").lower():
        pytest.skip("map libraries could not be loaded from their CDNs (offline?)")
    if page.locator("#mapWelcomeSkip").is_visible():
        page.click("#mapWelcomeSkip")
    page.click("#basemapToggle")
    assert page.locator("#mapBasemapPopover").is_visible()
    page.click("#shortlistToggleTheme")
    assert page.locator("#parcelShortlistCard").is_visible()
    assert not page.locator("#mapBasemapPopover").is_visible()
    page.click("#shortlistToggleTheme")
    assert not page.locator("#parcelShortlistCard").is_visible()
    assert page_errors == []
    page.close()


# Share of an element's area where a click would really reach it. Playwright's
# is_visible() ignores clipping and overlap, so it passed while the basemap
# picker was cut off by its scrolling toolbar.
REACHABLE = """(el) => {
  const box = el.getBoundingClientRect();
  let hits = 0, total = 0;
  for (let x = 3; x < box.width; x += 5) for (let y = 3; y < box.height; y += 5) {
    total += 1;
    const top = document.elementFromPoint(box.x + x, box.y + y);
    if (top && el.contains(top)) hits += 1;
  }
  return total ? hits / total : 0;
}"""


@pytest.mark.parametrize("width,height", [(1920, 903), (1366, 623), (500, 673), (390, 844)])
def test_basemap_picker_and_zoom_controls_are_reachable(server, browser, width, height):
    page = browser.new_page(viewport={"width": width, "height": height}, locale="en-US")
    page.goto(f"{server}/map", wait_until="load")
    page.wait_for_timeout(1500)
    if "could not be initialised" in page.inner_text("body").lower():
        pytest.skip("map libraries could not be loaded from their CDNs (offline?)")
    if page.locator("#mapWelcomeSkip").is_visible():
        page.click("#mapWelcomeSkip")
    for name in ("fullscreen", "zoom-in", "zoom-out", "compass"):
        share = page.locator(f".maplibregl-ctrl-{name}").evaluate(REACHABLE)
        assert share > 0.9, f"{name} is {share:.0%} reachable at {width}x{height}"
    page.click("#basemapToggle")
    share = page.locator("#mapBasemapPopover").evaluate(REACHABLE)
    assert share > 0.9, f"basemap picker is {share:.0%} reachable at {width}x{height}"
    page.keyboard.press("Escape")
    if height != 673:  # that short, narrow window still needs a small scroll
        for button in ("tableToggle", "sisterBatchToggle", "mapMoreToggle"):
            share = page.locator(f"#{button}").evaluate(REACHABLE)
            assert share > 0.9, f"{button} is {share:.0%} reachable at {width}x{height}"
    page.click("#mapMoreToggle")
    share = page.locator("#mapMorePopover").evaluate(REACHABLE)
    assert share > 0.9, f"More menu is {share:.0%} reachable at {width}x{height}"
    page.close()


def test_more_menu_runs_its_tools_and_manages_focus(server, browser):
    page = browser.new_page(viewport={"width": 1366, "height": 623}, locale="it-IT")
    page_errors = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))
    page.goto(f"{server}/map", wait_until="load")
    page.wait_for_timeout(1500)
    if page.locator("#mapWelcomeSkip").is_visible():
        page.click("#mapWelcomeSkip")
    menu, focused = page.locator("#mapMorePopover"), "document.activeElement.id"

    page.click("#mapMoreToggle")
    assert "Mostra le coordinate del cursore" in menu.inner_text()
    page.click("#mapCoordinatesToggle")
    assert page.locator("#mapCoordinatesToggle").get_attribute("aria-pressed") == "true"
    assert not menu.is_visible()
    assert page.evaluate(focused) == "mapMoreToggle"

    page.click("#mapMoreToggle")
    page.keyboard.press("Escape")
    assert not menu.is_visible()
    page.click("#mapMoreToggle")
    page.click("#basemapToggle")
    assert not menu.is_visible() and page.locator("#mapBasemapPopover").is_visible()

    page.click("#mapMoreToggle")
    page.click("#mapGuideButton")
    assert page.locator("#mapWelcomeDialog").is_visible()
    page.click("#mapWelcomeSkip")
    assert page.evaluate(focused) == "mapMoreToggle"
    assert page_errors == []
    page.close()
