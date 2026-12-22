"""Playwright Chromium verification for the public splash page under docs/."""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
import threading

from playwright.sync_api import Page, sync_playwright

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCS_DIR = REPO_ROOT / "docs"
DESKTOP_VIEWPORT = {"width": 1280, "height": 800}
MOBILE_VIEWPORT = {"width": 375, "height": 812}
LANDSCAPE_MOBILE_VIEWPORT = {"width": 667, "height": 375}
PALETTES = ("cattiva", "sekhmet", "solenne")


class _QuietStaticHandler(SimpleHTTPRequestHandler):
    extensions_map = {
        **SimpleHTTPRequestHandler.extensions_map,
        ".css": "text/css; charset=utf-8",
        ".html": "text/html; charset=utf-8",
        ".js": "application/javascript; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".png": "image/png",
        ".svg": "image/svg+xml",
        ".webp": "image/webp",
    }

    def log_message(self, format: str, *args: object) -> None:
        return


@dataclass
class _PageTelemetry:
    console_errors: list[str]
    page_errors: list[str]
    failed_responses: list[str]


def _attach_telemetry(page: Page) -> _PageTelemetry:
    telemetry = _PageTelemetry(
        console_errors=[],
        page_errors=[],
        failed_responses=[],
    )

    def on_console(msg) -> None:
        if msg.type == "error":
            telemetry.console_errors.append(msg.text)

    def on_page_error(exc) -> None:
        telemetry.page_errors.append(str(exc))

    def on_response(response) -> None:
        if response.status >= 400:
            telemetry.failed_responses.append(f"{response.status} {response.url}")

    page.on("console", on_console)
    page.on("pageerror", on_page_error)
    page.on("response", on_response)
    return telemetry


def _assert_no_horizontal_overflow(page: Page, context_label: str) -> None:
    metrics = page.evaluate(
        "() => ({ scrollWidth: document.documentElement.scrollWidth, "
        "innerWidth: window.innerWidth })"
    )
    scroll_width = metrics["scrollWidth"]
    inner_width = metrics["innerWidth"]
    if scroll_width > inner_width:
        raise AssertionError(
            f"Horizontal overflow at {context_label}: "
            f"scrollWidth={scroll_width} > innerWidth={inner_width}"
        )


def _assert_all_images_loaded(page: Page, context_label: str) -> int:
    images = page.locator("img")
    count = images.count()
    if count == 0:
        raise AssertionError(f"No <img> elements found at {context_label}")

    for idx in range(count):
        img = images.nth(idx)
        page.wait_for_function(
            "(el) => el.complete",
            arg=img.element_handle(),
            timeout=5000,
        )
        state = img.evaluate(
            "(el) => ({ src: el.currentSrc || el.getAttribute('src'), "
            "complete: el.complete, naturalWidth: el.naturalWidth })"
        )
        if not state["complete"] or state["naturalWidth"] <= 0:
            raise AssertionError(
                f"Broken image at {context_label}: {state['src']} "
                f"(complete={state['complete']}, naturalWidth={state['naturalWidth']})"
            )
    return count


def _assert_splash_elements_fit(page: Page, viewport_width: int, label: str) -> None:
    selectors = (
        ("headline", ".splash-copy h1"),
        ("download CTA", ".splash-actions .btn-primary"),
        ("github CTA", ".splash-actions .btn-secondary"),
        ("screenshot", "#dashboardScreenshot"),
    )
    for name, selector in selectors:
        locator = page.locator(selector)
        if not locator.is_visible():
            raise AssertionError(f"{name} is not visible at {label}")
        box = locator.bounding_box()
        if box is None or box["width"] <= 0 or box["height"] <= 0:
            raise AssertionError(f"{name} has invalid bounding box at {label}: {box}")
        if box["x"] < -1 or box["x"] + box["width"] > viewport_width + 1:
            raise AssertionError(
                f"{name} is clipped horizontally at {label}: "
                f"box={box}, viewport_width={viewport_width}"
            )
        if box["y"] < 0:
            raise AssertionError(f"{name} is clipped above viewport at {label}: {box}")


def _verify_metadata_and_links(page: Page) -> None:
    title = page.title().strip()
    if not title:
        raise AssertionError("Document <title> is empty")

    meta_desc = page.locator('meta[name="description"]').get_attribute("content") or ""
    if not meta_desc.strip():
        raise AssertionError('<meta name="description"> is missing or empty')

    download_href = (
        page.locator(".splash-actions .btn-primary").get_attribute("href") or ""
    )
    github_href = (
        page.locator(".splash-actions .btn-secondary").get_attribute("href") or ""
    )
    if "releases" not in download_href:
        raise AssertionError(f"Unexpected download CTA href: {download_href}")
    if not github_href.startswith("https://github.com/"):
        raise AssertionError(f"Unexpected GitHub CTA href: {github_href}")


def _assert_responsive_screenshot(
    page: Page, expected_filename: str, label: str
) -> None:
    page.wait_for_function(
        "(expected) => { const img = document.getElementById('dashboardScreenshot'); "
        "return Boolean(img && img.complete && img.naturalWidth > 0 && "
        "(img.currentSrc || img.src).includes(expected)); }",
        arg=expected_filename,
        timeout=5000,
    )
    current_src = page.evaluate(
        "() => document.getElementById('dashboardScreenshot')?.currentSrc || ''"
    )
    if expected_filename not in current_src:
        raise AssertionError(
            f"Expected screenshot '{expected_filename}' at {label}, got '{current_src}'"
        )


def _verify_theme_switcher(page: Page, shot_suffix: str, label: str) -> None:
    for palette in PALETTES:
        btn = page.locator(f'button[data-palette-btn="{palette}"]')
        btn.click()
        current = page.locator("html").get_attribute("data-palette")
        if current != palette:
            raise AssertionError(
                f"Expected html[data-palette]='{palette}', got '{current}' at {label}"
            )
        _assert_responsive_screenshot(
            page,
            f"dashboard-{palette}-{shot_suffix}.webp",
            f"{label} palette={palette}",
        )
        _assert_all_images_loaded(page, f"{label} palette={palette}")
    page.locator('button[data-palette-btn="cattiva"]').click()
    _assert_responsive_screenshot(
        page,
        f"dashboard-cattiva-{shot_suffix}.webp",
        f"{label} palette=cattiva reset",
    )


def _run_checks(page: Page, url: str) -> list[str]:
    notes: list[str] = []

    # Desktop 1280x800
    page.set_viewport_size(DESKTOP_VIEWPORT)
    page.goto(url, wait_until="networkidle")
    _verify_metadata_and_links(page)
    _assert_no_horizontal_overflow(page, "desktop 1280x800")
    _assert_splash_elements_fit(page, DESKTOP_VIEWPORT["width"], "desktop 1280x800")
    initial_palette = page.locator("html").get_attribute("data-palette") or ""
    if initial_palette not in PALETTES:
        raise AssertionError(f"Unexpected initial random palette: '{initial_palette}'")
    _assert_responsive_screenshot(
        page, f"dashboard-{initial_palette}-desktop.webp", "desktop 1280x800 initial"
    )
    desktop_imgs = _assert_all_images_loaded(page, "desktop 1280x800")
    _verify_theme_switcher(page, "desktop", "desktop 1280x800")
    desktop_height = page.evaluate("() => document.documentElement.scrollHeight")
    notes.append(
        f"Desktop 1280x800 passed ({desktop_imgs} images, initial={initial_palette}, all 3 theme screenshots swap, height={desktop_height}px)"
    )

    # Mobile 375x812
    page.set_viewport_size(MOBILE_VIEWPORT)
    page.wait_for_timeout(150)
    _assert_no_horizontal_overflow(page, "mobile 375x812")
    _assert_splash_elements_fit(page, MOBILE_VIEWPORT["width"], "mobile 375x812")
    mobile_imgs = _assert_all_images_loaded(page, "mobile 375x812")
    _assert_responsive_screenshot(
        page, "dashboard-cattiva-mobile.webp", "mobile 375x812"
    )
    _verify_theme_switcher(page, "mobile", "mobile 375x812")
    mobile_height = page.evaluate("() => document.documentElement.scrollHeight")
    notes.append(
        f"Mobile 375x812 passed ({mobile_imgs} images, all 3 theme screenshots swap, height={mobile_height}px)"
    )

    # Landscape mobile 667x375
    page.set_viewport_size(LANDSCAPE_MOBILE_VIEWPORT)
    page.wait_for_timeout(150)
    _assert_no_horizontal_overflow(page, "landscape 667x375")
    _assert_responsive_screenshot(
        page, "dashboard-cattiva-mobile.webp", "landscape 667x375"
    )
    notes.append("Landscape 667x375 passed (mobile screenshot active, no overflow)")

    return notes


def _verify_os_download_detection(browser, url: str) -> str:
    cases = (
        (
            "windows",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
            "Win32",
            "Download for Windows",
            "/releases/latest/download/palworld-monitor-windows.exe",
        ),
        (
            "linux",
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
            "Linux x86_64",
            "Download for Linux",
            "/releases/latest/download/palworld-monitor-linux",
        ),
        (
            "android",
            "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 Chrome/120.0.0.0 Mobile Safari/537.36",
            "Linux armv8l",
            "Download v",
            "/releases",
        ),
    )
    for name, ua, platform, expected_text, expected_href_suffix in cases:
        ctx = browser.new_context(viewport=DESKTOP_VIEWPORT, user_agent=ua)
        try:
            ctx.add_init_script(
                f"Object.defineProperty(navigator, 'platform', {{ get: () => '{platform}' }});"
                "Object.defineProperty(navigator, 'userAgentData', { get: () => undefined });"
            )
            p = ctx.new_page()
            p.goto(url, wait_until="networkidle")
            cta = p.locator("#downloadCta")
            text = (cta.inner_text() or "").strip()
            href = (cta.get_attribute("href") or "").strip()
            if expected_text not in text:
                raise AssertionError(
                    f"OS detection ({name}): expected '{expected_text}' in '{text}'"
                )
            if not href.endswith(expected_href_suffix):
                raise AssertionError(
                    f"OS detection ({name}): expected href ending with '{expected_href_suffix}', got '{href}'"
                )
        finally:
            ctx.close()
    return "OS auto-detection passed (Windows, Linux, and mobile fallback)"


def verify_landing_page() -> list[str]:
    if not (DOCS_DIR / "index.html").is_file():
        raise FileNotFoundError(f"Missing landing page entrypoint: {DOCS_DIR}")

    handler = partial(_QuietStaticHandler, directory=str(DOCS_DIR))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    url = f"http://127.0.0.1:{port}/index.html"
    notes: list[str] = [f"Served docs/ at {url}"]

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                context = browser.new_context(viewport=DESKTOP_VIEWPORT)
                page = context.new_page()
                telemetry = _attach_telemetry(page)

                notes.extend(_run_checks(page, url))
                notes.append(_verify_os_download_detection(browser, url))

                if telemetry.console_errors:
                    raise AssertionError(
                        f"Console errors recorded: {telemetry.console_errors}"
                    )
                if telemetry.page_errors:
                    raise AssertionError(
                        f"Uncaught page errors recorded: {telemetry.page_errors}"
                    )
                if telemetry.failed_responses:
                    raise AssertionError(
                        f"HTTP >= 400 responses recorded: {telemetry.failed_responses}"
                    )
                notes.append("Zero console errors, page errors, and HTTP >= 400 errors")
            finally:
                browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)

    return notes


def main() -> int:
    try:
        notes = verify_landing_page()
    except Exception as exc:
        print(f"LANDING PAGE VERIFICATION FAILED: {exc}", file=sys.stderr)
        return 1

    print("LANDING PAGE VERIFICATION PASSED")
    for note in notes:
        print(f"- {note}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
