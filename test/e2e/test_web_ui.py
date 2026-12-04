"""Browser smoke tests for login, lifecycle controls, and player management."""

import time

import pytest
from playwright.sync_api import Page, expect

from .helpers import PROJECT_ROOT, kill_existing_palworld

pytestmark = pytest.mark.e2e


def _server_is_on(page: Page) -> bool:
    return page.locator(".status-on").is_visible()


def _server_is_off(page: Page) -> bool:
    return page.locator(".status-off").is_visible()


def _refresh_status(page: Page):
    """Request a fresh server snapshot through the dashboard."""
    page.click("#getStatusBtn")
    page.wait_for_timeout(1500)


def _wait_for_status(page: Page, on: bool, timeout: float = 180.0):
    """Poll the dashboard until the server status matches `on`."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        _refresh_status(page)
        if on and _server_is_on(page):
            return
        if not on and _server_is_off(page):
            return
        time.sleep(2.0)
    raise TimeoutError(
        f"Server did not reach status {'ON' if on else 'OFF'} in {timeout}s"
    )


def _confirm_dialog(page: Page):
    """Confirm the in-page confirmation dialog."""
    confirm_button = page.locator("#confirmOkBtn")
    expect(confirm_button).to_be_visible(timeout=5000)
    confirm_button.click(timeout=5000)


def _stop_server(page: Page, timeout: float = 60.0):
    """Stop a running server through the dashboard, if necessary."""
    _refresh_status(page)
    if _server_is_off(page):
        return

    page.locator("#offBtn").click(timeout=10000)
    _confirm_dialog(page)
    expect(page.locator(".status-off")).to_be_visible(timeout=timeout * 1000)


def _start_server(page: Page):
    """Start the dummy server and wait for its three-player roster."""
    kill_existing_palworld()
    _stop_server(page, timeout=30.0)
    page.locator("#onBtn").click(timeout=10000)
    _wait_for_status(page, on=True, timeout=90.0)

    _refresh_status(page)
    expect(page.locator("#playersInfo")).to_be_visible()
    expect(page.locator(".status-online")).to_have_count(3, timeout=30000)


def test_login_and_dashboard_loads(logged_in_page):
    """Sign in and verify the dashboard renders its player panel."""
    logged_in_page.wait_for_timeout(3500)
    players_info = logged_in_page.locator("#playersInfo")
    expect(players_info).to_be_visible()

    text = players_info.inner_text()
    assert "Player" in text or "No players found" in text


def test_server_lifecycle(logged_in_page):
    """Start the dummy server, read its roster, then stop it through the UI."""
    _start_server(logged_in_page)
    _stop_server(logged_in_page)
    time.sleep(6)  # Let the restart cooldown expire for the next test.


def test_player_management(logged_in_page):
    """Verify the dummy roster, then kick, ban, and unban a player."""
    _start_server(logged_in_page)

    logged_in_page.get_by_role("button", name="Kick TestPlayer1").click(timeout=5000)
    _confirm_dialog(logged_in_page)
    expect(logged_in_page.locator(".status-online")).to_have_count(2, timeout=30000)

    player_row = logged_in_page.get_by_role("row").filter(has_text="TestPlayer2")
    player_row.locator(".ban-btn").click(timeout=5000)
    _confirm_dialog(logged_in_page)
    expect(logged_in_page.locator(".status-online")).to_have_count(1, timeout=30000)
    expect(player_row.locator(".status-banned")).to_have_count(1, timeout=30000)
    banlist = PROJECT_ROOT / "banlist.txt"
    assert "steam_002" in banlist.read_text(encoding="utf-8")

    player_row.locator(".unban-btn").click(timeout=5000)
    _confirm_dialog(logged_in_page)
    expect(player_row.locator(".status-banned")).to_have_count(0, timeout=30000)
    assert "steam_002" not in banlist.read_text(encoding="utf-8")

    _stop_server(logged_in_page)
