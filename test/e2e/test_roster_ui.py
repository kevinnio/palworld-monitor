"""Browser checks for the bounded player roster.

The roster is rendered entirely by `script.js`, so the Python unit and
integration suites cannot exercise it. This module drives the real dashboard
in Chromium with a 104-player snapshot: default collapse, expansion, sticky
header, the no-op snapshot signature, search reveal, keyboard shortcuts, the
Offline chip, and the phone layout.
"""

import socket
import threading
import time

import pytest
from playwright.sync_api import Error, expect, sync_playwright
from werkzeug.serving import make_server

from src.events import EventBus
from src.web_server import WebServer

pytestmark = pytest.mark.e2e

ONLINE = [
    ("Cattiva Fan", "76561198000000001", 34),
    ("Mossanda Rider", "76561198000000002", 28),
    ("Lifmunk Scout", "76561198000000003", 21),
    ("Foxparks Keeper", "76561198000000004", 16),
]
BANNED = [
    ("Griefing Grizzbolt", "76561198000000090", 47),
    ("Camp Thief", "76561198000000091", 39),
]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _players() -> list[dict]:
    now = time.time()
    players = [
        {
            "name": name,
            "steam_id": steam_id,
            "level": str(level),
            "currently_online": True,
            "last_online": now,
        }
        for name, steam_id, level in ONLINE
    ]
    players += [
        {
            "name": f"Wandering Pal Trainer {offset:03d}",
            "steam_id": f"7656119800001{offset:04d}",
            "level": str(1 + (offset * 7) % 50),
            "currently_online": False,
            "last_online": now - 3600 - offset * 1800,
        }
        for offset in range(1, 99)
    ]
    players += [
        {
            "name": name,
            "steam_id": steam_id,
            "level": str(level),
            "currently_online": False,
            "last_online": now - 7200,
        }
        for name, steam_id, level in BANNED
    ]
    return players


class _Controller:
    """A 104-player roster that never needs a real PalServer."""

    can_sync_bans = True

    def __init__(self):
        self.revision = 0

    def get_snapshot(self):
        self.revision += 1
        return {
            "revision": self.revision,
            "state": "RUNNING",
            "playerData": "ok",
            "playerCount": len(ONLINE),
            "players": _players(),
            "banned_players": [steam_id for _, steam_id, _ in BANNED],
            "uptimeSeconds": 7200,
            "palServerVersion": "v0.6.0",
        }


@pytest.fixture
def roster_app(settings):
    settings.web.username = "roster_admin"
    settings.web.password = "roster_password"
    settings.web.port = _free_port()
    settings.web.showServerIP = False
    settings.serverUpdate.enabled = False
    settings.autoStop.enabled = False
    settings.security.sessionSecretKey = "roster_scale_secret_key_0123456789"
    settings.security.rateLimitEnabled = False

    web = WebServer(_Controller(), settings=settings, bus=EventBus())
    httpd = make_server("127.0.0.1", settings.web.port, web.app, threaded=True)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{settings.web.port}", settings
    finally:
        httpd.shutdown()
        httpd.server_close()
        web.close()
        thread.join(timeout=5)


@pytest.fixture
def roster_page(roster_app):
    base, settings = roster_app
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch()
        except Error as exc:  # Chromium is optional for local runs.
            pytest.skip(f"Chromium is not installed: {exc}")
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page.goto(f"{base}/login")
        page.fill("input[name='username']", settings.web.username)
        page.fill("input[name='password']", settings.web.password)
        page.locator("button[type='submit']").click()
        page.wait_for_url(f"{base}/", timeout=15000)
        expect(page.locator(".players-table")).to_be_visible(timeout=15000)
        expect(page.locator(".status-online")).to_have_count(len(ONLINE))
        page.locator(".roster").scroll_into_view_if_needed()
        yield page
        context.close()
        browser.close()


def _panel_height(page) -> float:
    return page.locator(".roster").bounding_box()["height"]


def test_offline_rows_collapse_without_moving_the_panel(roster_page):
    page = roster_page
    summary = page.locator(".roster-summary-toggle")
    expect(summary).to_have_count(1)
    expect(summary).to_have_text("98 offline, show")
    expect(summary).to_have_attribute("aria-expanded", "false")
    expect(page.locator(".player-row.offline")).to_have_count(0)
    expect(page.locator(".players-table tbody tr")).to_have_count(7)
    collapsed_height = _panel_height(page)

    summary.click()
    expect(page.locator(".roster-summary-toggle")).to_have_attribute(
        "aria-expanded", "true"
    )
    expect(page.locator(".player-row.offline")).to_have_count(98)
    expect(page.locator(".players-table tbody tr")).to_have_count(105)
    assert _panel_height(page) == collapsed_height
    # The toggle keeps focus while the table is rebuilt around it.
    assert page.evaluate(
        "() => document.activeElement.classList.contains('roster-summary-toggle')"
    )


def test_header_stays_put_while_the_list_scrolls(roster_page):
    page = roster_page
    page.locator(".roster-summary-toggle").click()
    header = page.locator(".players-table thead th").first
    before = header.bounding_box()["y"]
    page.evaluate("document.getElementById('playersInfo').scrollTop = 600")
    page.wait_for_timeout(150)
    assert page.locator(".players-table thead th").first.bounding_box()["y"] == before
    # The list is a real keyboard-reachable scroll region.
    assert page.locator("#playersInfo").get_attribute("tabindex") == "0"


def test_identical_snapshot_keeps_the_drawn_table(roster_page):
    page = roster_page
    page.locator(".roster-summary-toggle").click()
    page.evaluate(
        """() => {
            const row = document.querySelector('.player-row.offline');
            row.dataset.marker = 'kept';
            applySnapshot(Object.assign({}, latestSnapshot, {
                revision: latestSnapshot.revision + 1,
            }), {stopDelay: 0});
        }"""
    )
    expect(page.locator(".player-row.offline[data-marker='kept']")).to_have_count(1)
    expect(page.locator(".roster-summary-toggle")).to_have_attribute(
        "aria-expanded", "true"
    )


def test_search_count_reveals_offline_matches_and_clears(roster_page):
    page = roster_page
    page.fill("#playerSearch", "trainer 04")
    expect(page.locator(".search-count")).to_have_text("10 of 104")
    expect(page.locator(".player-row.offline")).to_have_count(10)
    expect(page.locator(".roster-summary-note")).to_have_text("10 offline matches")
    expect(page.locator("#searchClear")).to_be_visible()

    page.locator("body").click(position={"x": 5, "y": 5})
    page.keyboard.press("/")
    assert page.evaluate(
        "() => document.activeElement === document.getElementById('playerSearch')"
    )
    page.keyboard.press("Escape")
    assert page.evaluate("() => document.getElementById('playerSearch').value === ''")
    expect(page.locator(".search-count")).to_be_hidden()
    # Collapsing again is the default view; 98 offline rows stay hidden.
    expect(page.locator(".roster-summary-toggle")).to_have_attribute(
        "aria-expanded", "false"
    )
    expect(page.locator(".player-row.offline")).to_have_count(0)


def test_offline_chip_shows_every_offline_row(roster_page):
    page = roster_page
    page.get_by_role("button", name="Offline", exact=True).click()
    expect(page.locator(".roster-summary-row")).to_have_count(0)
    expect(page.locator(".player-row.offline")).to_have_count(98)


def test_phone_layout_does_not_overflow(roster_page):
    page = roster_page
    page.set_viewport_size({"width": 390, "height": 844})
    page.fill("#playerSearch", "trainer 04")
    page.locator(".roster").scroll_into_view_if_needed()
    assert (
        page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
        == 0
    )
    assert (
        page.evaluate(
            "() => { const el = document.getElementById('playersInfo');"
            " return el.scrollWidth - el.clientWidth; }"
        )
        == 0
    )
    expect(page.locator("#searchCount")).to_be_visible()
    expect(page.locator(".player-row.offline")).to_have_count(10)
