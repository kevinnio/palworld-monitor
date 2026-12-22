"""The dashboard notice for a newer monitor release.

The release check itself is covered in `test/test_update_check.py`; these tests
drive the web server's side: the notice merged into the snapshot, the broadcast
when it arrives, and the compact card plus the release-notes dialog the
dashboard renders from it.
"""

import json
import queue as queue_module

from src.update_check import NOTE_TEXT, UpdateNotice, parse_release_notes

RELEASE_URL = "https://github.com/kevinnio/palworld-monitor/releases/tag/v0.7.0"
DOWNLOAD_URL = (
    "https://github.com/kevinnio/palworld-monitor/releases/download/"
    "v0.7.0/palworld-monitor-windows.exe"
)


def notice(**overrides):
    values = {
        "current": "v0.5.0",
        "latest": "v0.7.0",
        "url": RELEASE_URL,
        "notes": parse_release_notes("Fixes\nPolish"),
    }
    values.update(overrides)
    return UpdateNotice(**values)


def card_region(html):
    """The page before the dialog: the card's slot and everything above it."""
    return html.split('id="releaseNotesDialog"', 1)[0]


def dialog_region(html):
    return html.split('id="releaseNotesDialog"', 1)[1]


class TestSnapshotCarriesTheNotice:
    def test_the_snapshot_has_no_notice_until_one_arrives(self, auth_client):
        body = auth_client.post(
            "/action",
            data={"action": "getStatus"},
            content_type="application/x-www-form-urlencoded",
        ).get_json()

        assert body["data"]["monitorUpdate"] is None

    def test_the_snapshot_carries_current_latest_url_notes_and_download(
        self, auth_client, web_app_factory
    ):
        web_app_factory.set_monitor_update(notice())

        body = auth_client.post(
            "/action",
            data={"action": "getStatus"},
            content_type="application/x-www-form-urlencoded",
        ).get_json()

        assert body["data"]["monitorUpdate"] == {
            "current": "v0.5.0",
            "latest": "v0.7.0",
            "url": RELEASE_URL,
            "notes": [
                {"kind": NOTE_TEXT, "text": "Fixes"},
                {"kind": NOTE_TEXT, "text": "Polish"},
            ],
            "download": None,
        }

    def test_the_snapshot_carries_the_chosen_download(
        self, auth_client, web_app_factory
    ):
        web_app_factory.set_monitor_update(
            notice(
                download_url=DOWNLOAD_URL,
                download_label="Download palworld-monitor-windows.exe",
            )
        )

        body = auth_client.post(
            "/action",
            data={"action": "getStatus"},
            content_type="application/x-www-form-urlencoded",
        ).get_json()

        assert body["data"]["monitorUpdate"]["download"] == {
            "url": DOWNLOAD_URL,
            "label": "Download palworld-monitor-windows.exe",
        }

    def test_a_non_github_download_is_not_carried(self, auth_client, web_app_factory):
        web_app_factory.set_monitor_update(
            notice(
                download_url="https://example.com/palworld-monitor.exe",
                download_label="Download palworld-monitor.exe",
            )
        )

        body = auth_client.post(
            "/action",
            data={"action": "getStatus"},
            content_type="application/x-www-form-urlencoded",
        ).get_json()

        assert body["data"]["monitorUpdate"]["download"] is None

    def test_a_notice_change_broadcasts_an_equal_revision(self, web_app_factory):
        events = queue_module.Queue()
        web_app_factory._sse_clients.append(events)

        web_app_factory.set_monitor_update(notice())

        event = json.loads(events.get_nowait().removeprefix("data: "))
        assert event["data"]["revision"] == 0
        assert event["data"]["monitorUpdate"]["latest"] == "v0.7.0"

    def test_a_lagging_controller_read_does_not_lose_the_notice(
        self, auth_client, web_app_factory, settings
    ):
        settings.updateCheck.enabled = True
        controller = web_app_factory.palworld_controller
        older = dict(controller.get_snapshot.return_value)
        controller.get_snapshot.return_value = {
            **older,
            "revision": 3,
            "state": "RUNNING",
        }
        web_app_factory._on_committed({"revision": 3})
        controller.get_snapshot.return_value = older  # the read now trails

        web_app_factory.set_monitor_update(notice())

        assert web_app_factory.snapshot["monitorUpdate"]["latest"] == "v0.7.0"
        html = auth_client.get("/").get_data(as_text=True)
        assert 'id="monitorUpdateCard"' in html


class TestTheCard:
    def test_the_card_is_compact_and_opens_the_dialog(
        self, auth_client, web_app_factory, settings
    ):
        settings.updateCheck.enabled = True
        web_app_factory.set_monitor_update(notice())

        html = auth_client.get("/").get_data(as_text=True)
        before_dialog = card_region(html)

        assert 'id="monitorUpdateCard"' in html
        assert (
            'Version <strong class="update-card-version">v0.7.0</strong> '
            "is available." in before_dialog
        )
        assert "Monitor</div>" in before_dialog
        assert "View release" in before_dialog
        assert 'data-release-dialog="releaseNotesDialog"' in before_dialog
        assert 'aria-haspopup="dialog"' in before_dialog
        # The notes belong to the dialog, not to the card.
        assert "What's new" not in html
        assert "<details" not in html
        assert "Fixes" not in before_dialog
        # The running version is in the row above; the card never repeats it.
        assert "v0.5.0" not in before_dialog.split('id="monitorUpdateCard"', 1)[1]

    def test_the_dialog_names_the_release_and_holds_its_parts(
        self, auth_client, web_app_factory, settings
    ):
        settings.updateCheck.enabled = True
        web_app_factory.set_monitor_update(
            notice(
                download_url=DOWNLOAD_URL,
                download_label="Download palworld-monitor-windows.exe",
            )
        )

        html = auth_client.get("/").get_data(as_text=True)
        dialog = dialog_region(html)

        assert "<dialog" in dialog
        assert 'aria-modal="true"' in dialog
        assert 'aria-labelledby="releaseNotesTitle"' in dialog
        assert (
            '<h2 id="releaseNotesTitle" class="release-title">Monitor v0.7.0</h2>'
            in dialog
        )
        assert (
            'class="release-notes-scroll scroll-fade" tabindex="0" role="region" '
            'aria-label="Release notes"' in dialog
        )
        assert 'class="btn btn-primary release-download"' in dialog
        assert f'href="{DOWNLOAD_URL}"' in dialog
        assert 'target="_blank"' in dialog
        assert 'rel="noopener"' in dialog
        assert "Download palworld-monitor-windows.exe" in dialog
        assert "data-release-close" in dialog
        assert 'aria-label="Close release notes"' in dialog

    def test_the_notes_are_rendered_from_blocks(
        self, auth_client, web_app_factory, settings
    ):
        settings.updateCheck.enabled = True
        web_app_factory.set_monitor_update(
            notice(
                notes=parse_release_notes(
                    "## Highlights\n- **Faster** start\n- *Quieter* logs\nplain line"
                )
            )
        )

        html = auth_client.get("/").get_data(as_text=True)
        dialog = dialog_region(html)

        assert '<p class="monitor-update-notes-heading">Highlights</p>' in dialog
        assert '<ul class="monitor-update-notes-list">' in dialog
        assert "<li>Faster start</li>" in dialog
        assert "<li>Quieter logs</li>" in dialog
        assert dialog.count("<ul") == 1
        assert '<p class="monitor-update-notes-line">plain line</p>' in dialog
        # No markdown markers survive into the page.
        assert "##" not in dialog
        assert "*" not in dialog

    def test_a_fenced_block_keeps_its_lines(
        self, auth_client, web_app_factory, settings
    ):
        settings.updateCheck.enabled = True
        web_app_factory.set_monitor_update(
            notice(notes=parse_release_notes("```\nrun --now\nrun --later\n```"))
        )

        html = auth_client.get("/").get_data(as_text=True)
        dialog = dialog_region(html)

        assert "run --now\nrun --later" in dialog
        assert "```" not in dialog

    def test_long_notes_do_not_grow_the_card(
        self, auth_client, web_app_factory, settings
    ):
        settings.updateCheck.enabled = True
        notes = "\n".join(f"note line {number}" for number in range(60))
        web_app_factory.set_monitor_update(notice(notes=parse_release_notes(notes)))

        html = auth_client.get("/").get_data(as_text=True)
        before_dialog = card_region(html)

        assert "note line 0" not in before_dialog
        assert "note line 59" not in before_dialog
        assert "note line 0" in dialog_region(html)
        # Only the dialog's scroll region bounds the notes.
        assert 'class="release-notes-scroll scroll-fade"' in dialog_region(html)

    def test_empty_notes_still_open_a_dialog_without_a_scroll_region(
        self, auth_client, web_app_factory, settings
    ):
        settings.updateCheck.enabled = True
        web_app_factory.set_monitor_update(notice(notes=parse_release_notes("\n\n")))

        html = auth_client.get("/").get_data(as_text=True)

        assert 'id="monitorUpdateCard"' in html
        assert 'id="releaseNotesDialog"' in html
        assert "release-notes-scroll" not in html
        assert "monitor-update-notes" not in html
        assert "What's new" not in html

    def test_there_is_no_card_or_dialog_without_a_notice(
        self, auth_client, web_app_factory, settings
    ):
        settings.updateCheck.enabled = True

        html = auth_client.get("/").get_data(as_text=True)

        assert 'id="monitorUpdateSlot"' in html
        assert 'id="monitorUpdateCard"' not in html
        assert 'id="releaseNotesDialog"' not in html
        assert "up to date" not in html

    def test_the_card_and_dialog_are_gated_on_the_update_check_setting(
        self, auth_client, web_app_factory, settings
    ):
        settings.updateCheck.enabled = False
        web_app_factory.set_monitor_update(notice())

        html = auth_client.get("/").get_data(as_text=True)

        assert 'id="monitorUpdateCard"' not in html
        assert 'id="releaseNotesDialog"' not in html

    def test_hostile_notes_stay_text(self, auth_client, web_app_factory, settings):
        settings.updateCheck.enabled = True
        web_app_factory.set_monitor_update(
            notice(
                notes=parse_release_notes(
                    "<script>alert(1)</script>\n"
                    '<img src=x onerror="alert(2)">\n'
                    "- <b onmouseover=alert(3)>bold?</b>"
                )
            )
        )

        html = auth_client.get("/").get_data(as_text=True)
        card = card_region(html)
        dialog = dialog_region(html)

        assert "<script>alert(1)</script>" not in html
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in dialog
        assert "<img src=x" not in html
        assert "&lt;img src=x onerror=&#34;alert(2)&#34;&gt;" in dialog
        assert "<b onmouseover" not in html
        assert "&lt;b onmouseover=alert(3)&gt;bold?&lt;/b&gt;" in dialog
        assert "alert(1)" not in card

    def test_the_monitor_card_comes_before_the_palserver_build_card(
        self, auth_client, web_app_factory, settings
    ):
        settings.updateCheck.enabled = True
        settings.serverUpdate.enabled = True
        web_app_factory.set_monitor_update(notice())

        html = auth_client.get("/").get_data(as_text=True)

        assert 'id="monitorUpdateCard"' in html
        assert 'id="serverUpdateCard"' in html
        assert html.index('id="monitorUpdateSlot"') < html.index(
            'id="serverUpdateCard"'
        )
        assert html.index('id="monitorUpdateCard"') < html.index(
            'id="serverUpdateCard"'
        )

    def test_a_non_github_url_renders_no_download_link(
        self, auth_client, web_app_factory, settings
    ):
        settings.updateCheck.enabled = True
        web_app_factory.set_monitor_update(notice(url="https://example.com/release"))

        html = auth_client.get("/").get_data(as_text=True)
        before_dialog = card_region(html)
        dialog = dialog_region(html)

        assert "release-download" not in dialog
        assert "monitor-update-link" not in html
        assert "example.com" not in html
        assert "Version <strong" in before_dialog

    def test_the_notice_reaches_a_page_loaded_after_it_arrives(
        self, auth_client, web_app_factory, settings
    ):
        settings.updateCheck.enabled = True
        web_app_factory.set_monitor_update(notice())

        html = auth_client.get("/").get_data(as_text=True)

        # Rendered server-side, not left for the dashboard modules to fill in.
        assert 'id="monitorUpdateCard"' in html
        assert 'id="releaseNotesDialog"' in html
        assert "Monitor v0.7.0" in html
        assert "v0.7.0" in card_region(html)


class TestTheNotesEdges:
    """The scroll region's edge fades.

    The gradient strips are the region's own CSS pseudo-elements, so the
    dialog keeps its markup and the strips stay out of the accessibility
    tree; the dashboard modules only set `data-scroll` from the measured scroll
    position. These tests pin what the server renders and the stylesheet
    those states depend on. Which edge is faded at the start, middle and end
    of a real scroll is browser layout, checked in a browser rather than here.
    """

    def test_the_server_rendered_region_starts_with_no_fade_state(
        self, auth_client, web_app_factory, settings
    ):
        settings.updateCheck.enabled = True
        notes = "\n".join(f"note line {number}" for number in range(40))
        web_app_factory.set_monitor_update(notice(notes=parse_release_notes(notes)))

        html = auth_client.get("/").get_data(as_text=True)
        dialog = dialog_region(html)

        # The region is keyboard-scrollable and labelled, and it joins the same
        # scroll-fade helper the roster uses. With no state attribute the
        # stylesheet shows no fade, and the dashboard modules measure it when it opens.
        assert (
            'class="release-notes-scroll scroll-fade" tabindex="0" role="region" '
            'aria-label="Release notes"' in dialog
        )
        assert "data-scroll" not in dialog
        assert "--scroll-fade-size" not in dialog
        assert "note line 39" in dialog

    def test_the_stylesheet_fades_only_the_edge_that_hides_notes(self, auth_client):
        css = auth_client.get("/static/styles.css").get_data(as_text=True)

        # A 14px strip of the panel surface pinned to each edge, drawn once for
        # every scroll region instead of a second copy for the dialog.
        assert "--scroll-fade-size: 14px" in css
        assert "position: sticky" in css
        assert "linear-gradient(var(--surface), transparent)" in css
        assert "linear-gradient(transparent, var(--surface))" in css
        # Generated content cannot take a pointer or reach the accessibility tree.
        assert "pointer-events: none" in css

        # No top fade at the start, no bottom fade at the end, both in between.
        assert '.scroll-fade[data-scroll="middle"]::before' in css
        assert '.scroll-fade[data-scroll="end"]::before' in css
        assert '.scroll-fade[data-scroll="start"]::after' in css
        assert '.scroll-fade[data-scroll="middle"]::after' in css
        assert '.scroll-fade[data-scroll="start"]::before' not in css
        assert '.scroll-fade[data-scroll="end"]::after' not in css
        # The roster's sticky header marks its top edge, so that band is not
        # drawn there; no region keeps a private copy of the fade rules.
        assert ".scroll-fade-bottom::before { display: none; }" in css
        assert ".release-notes-scroll[data-scroll" not in css
