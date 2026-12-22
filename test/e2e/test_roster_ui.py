"""Browser checks for the bounded player roster.

The roster is rendered entirely by the dashboard modules, so the Python unit and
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


def test_offline_rows_collapse_with_a_summary_at_the_end(roster_page):
    page = roster_page
    summary = page.locator(".roster-summary-toggle")
    expect(summary).to_have_count(1)
    expect(summary).to_have_text("98 offline, show")
    expect(summary).to_have_attribute("aria-expanded", "false")
    expect(page.locator(".player-row.offline")).to_have_count(0)
    rows = page.locator(".players-table tbody tr")
    expect(rows).to_have_count(7)
    # Every shown row comes before the summary, so nothing visible is below it.
    assert page.evaluate(
        "() => [...document.querySelectorAll('.players-table tbody tr')]"
        ".map(row => row.className)"
    ) == [
        "player-row online",
        "player-row online",
        "player-row online",
        "player-row online",
        "player-row banned",
        "player-row banned",
        "roster-summary-row",
    ]
    # The banned rows sit whole inside the collapsed list.
    list_box = page.locator("#playersInfo").bounding_box()
    for banned in page.locator(".player-row.banned").all():
        box = banned.bounding_box()
        assert box["y"] + box["height"] <= list_box["y"] + list_box["height"]
    collapsed_height = _panel_height(page)

    summary.click()
    expect(page.locator(".roster-summary-toggle")).to_have_attribute(
        "aria-expanded", "true"
    )
    expect(page.locator(".player-row.offline")).to_have_count(98)
    expect(rows).to_have_count(105)
    assert page.evaluate(
        "() => document.querySelector('.players-table tbody tr:last-child')"
        ".classList.contains('roster-summary-row')"
    )
    # The expanded roster reaches the cap, which is taller than the compact
    # collapsed list.
    assert _panel_height(page) > collapsed_height
    # The toggle keeps focus while the table is rebuilt around it.
    assert page.evaluate(
        "() => document.activeElement.classList.contains('roster-summary-toggle')"
    )


def test_small_roster_keeps_an_intrinsic_height(roster_page):
    page = roster_page
    region = page.locator("#playersInfo")
    full_panel = _panel_height(page)
    page.locator(".roster-summary-toggle").click()
    page.evaluate("document.getElementById('playersInfo').scrollTop = 1000")
    expect(region).to_have_attribute("data-scroll", "middle")

    def show(players):
        page.evaluate(
            """players => applySnapshot({
                revision: latestSnapshot.revision + 1,
                state: 'RUNNING',
                playerData: 'ok',
                playerCount: players.filter(p => p.currently_online).length,
                players,
                banned_players: [],
                uptimeSeconds: 30,
            }, {stopDelay: 0})""",
            players,
        )

    show(
        [
            {
                "name": f"Quiet Pal {index}",
                "steam_id": f"7656119800002000{index}",
                "level": str(10 + index),
                "currently_online": True,
                "last_online": 1700000000,
            }
            for index in range(3)
        ]
    )
    expect(page.locator(".players-table tbody tr")).to_have_count(3)
    expect(page.locator(".roster-summary-row")).to_have_count(0)
    # A rebuild that shrinks the list clears the edge fade it no longer needs.
    expect(region).to_have_attribute("data-scroll", "none")
    three_height = page.locator("#playersInfo").bounding_box()["height"]
    assert three_height < 260
    assert _panel_height(page) < full_panel
    assert (
        page.evaluate(
            "() => { const el = document.getElementById('playersInfo');"
            " return el.scrollHeight - el.clientHeight; }"
        )
        == 0
    )

    show([])
    expect(page.locator(".players-table")).to_have_count(0)
    assert page.locator("#playersInfo").bounding_box()["height"] < three_height


def test_scroll_fade_follows_scroll_resize_and_rebuild(roster_page):
    page = roster_page
    region = page.locator("#playersInfo")

    # The collapsed list usually fits; whatever it measures, a short window
    # caps it and turns the bottom fade on, and the old state returns.
    state_800 = region.get_attribute("data-scroll")
    assert state_800 in ("none", "start")
    page.set_viewport_size({"width": 1280, "height": 600})
    expect(region).to_have_attribute("data-scroll", "start")
    page.wait_for_timeout(200)
    assert (
        page.evaluate(
            "getComputedStyle(document.getElementById('playersInfo'), '::after').opacity"
        )
        == "1"
    )
    page.set_viewport_size({"width": 1280, "height": 800})
    expect(region).to_have_attribute("data-scroll", state_800)

    page.locator(".roster-summary-toggle").click()
    expect(region).to_have_attribute("data-scroll", "start")
    page.evaluate(
        "() => { const el = document.getElementById('playersInfo');"
        " el.scrollTop = el.scrollHeight; }"
    )
    expect(region).to_have_attribute("data-scroll", "end")
    page.wait_for_timeout(200)
    assert (
        page.evaluate(
            "getComputedStyle(document.getElementById('playersInfo'), '::after').opacity"
        )
        == "0"
    )

    page.evaluate(
        "() => { const el = document.getElementById('playersInfo');"
        " el.scrollTop = el.scrollHeight / 2; }"
    )
    expect(region).to_have_attribute("data-scroll", "middle")

    # A rebuilt table keeps the measured state, and the fade follows the theme.
    light_surface = page.evaluate(
        "getComputedStyle(document.querySelector('.panel')).backgroundColor"
    )
    light_fade = page.evaluate(
        "getComputedStyle(document.getElementById('playersInfo'), '::after')"
        ".backgroundImage"
    )
    page.evaluate(
        """() => {
            const data = Object.assign({}, latestSnapshot, {
                revision: latestSnapshot.revision + 1,
            });
            data.players = data.players.map(player => ({
                ...player,
                level: String(Number(player.level) + 1),
            }));
            applySnapshot(data, {stopDelay: 0});
        }"""
    )
    expect(region).to_have_attribute("data-scroll", "middle")
    page.evaluate("document.documentElement.dataset.theme = 'dark'")
    dark_surface = page.evaluate(
        "getComputedStyle(document.querySelector('.panel')).backgroundColor"
    )
    dark_fade = page.evaluate(
        "getComputedStyle(document.getElementById('playersInfo'), '::after')"
        ".backgroundImage"
    )
    assert light_surface != dark_surface
    assert light_surface in light_fade
    assert dark_surface in dark_fade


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
