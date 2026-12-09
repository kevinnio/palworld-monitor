"""Shared app and browser fixtures for e2e smoke tests."""

import os

import pytest
from playwright.sync_api import expect, sync_playwright

from src.settings import settings

from .helpers import BASE_URL, run_monitor_app


@pytest.fixture(scope="module")
def app_process():
    """Start one monitor app for each test module and tear it down afterward."""
    with run_monitor_app() as process:
        yield process


@pytest.fixture
def page():
    """Launch an isolated browser page for one e2e test."""
    with sync_playwright() as playwright:
        headless = os.environ.get("SMOKE_HEADLESS", "1") != "0"
        browser = playwright.chromium.launch(
            headless=headless, slow_mo=150 if not headless else 0
        )
        context = browser.new_context()
        page = context.new_page()
        yield page

        # Cancel pending requests, such as a stuck stop action, before closing.
        try:
            page.goto("about:blank", timeout=3000)
        except Exception:
            pass
        try:
            context.close()
        except Exception:
            pass
        try:
            browser.close()
        except Exception:
            pass


@pytest.fixture
def logged_in_page(page, app_process):
    """Open the dashboard through the real login flow."""
    page.goto(f"{BASE_URL}/login")
    expect(page.locator("text=Admin Login")).to_be_visible()

    page.fill("input[name='username']", settings.web.username)
    page.fill("input[name='password']", settings.web.password)
    page.locator("button[type='submit']").click(timeout=10000)
    page.wait_for_url(f"{BASE_URL}/", timeout=15000)

    expect(page.get_by_role("heading", name="Dashboard", exact=True)).to_be_visible()
    expect(page.get_by_role("heading", name="Player roster")).to_be_visible()
    return page
