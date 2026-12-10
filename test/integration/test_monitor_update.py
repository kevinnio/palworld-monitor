"""The dashboard notice for a newer monitor release.

The release check itself is covered in `test/test_update_check.py`; these tests
drive the web server's side: the notice merged into the snapshot, the broadcast
when it arrives, and the card the dashboard renders from it.
"""

import json
import queue as queue_module

from src.update_check import NOTE_TEXT, UpdateNotice, parse_release_notes

RELEASE_URL = "https://github.com/kevinnio/palworld-monitor/releases/tag/v0.7.0"


def notice(**overrides):
    values = {
        "current": "v0.5.0",
        "latest": "v0.7.0",
        "url": RELEASE_URL,
        "notes": parse_release_notes("Fixes\nPolish"),
    }
    values.update(overrides)
    return UpdateNotice(**values)


class TestSnapshotCarriesTheNotice:
    def test_the_snapshot_has_no_notice_until_one_arrives(self, auth_client):
        body = auth_client.post(
            "/action",
            data={"action": "getStatus"},
            content_type="application/x-www-form-urlencoded",
        ).get_json()

        assert body["data"]["monitorUpdate"] is None

    def test_the_snapshot_carries_current_latest_url_and_notes(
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
        }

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
    def test_the_initial_page_shows_the_card_with_settled_copy(
        self, auth_client, web_app_factory, settings
    ):
        settings.updateCheck.enabled = True
        web_app_factory.set_monitor_update(notice())

        html = auth_client.get("/").get_data(as_text=True)

        assert 'id="monitorUpdateCard"' in html
        assert (
            'Version <strong class="update-card-version">v0.7.0</strong> '
            "is available." in html
        )
        assert "Monitor</div>" in html
        assert "View release" in html
        assert f'href="{RELEASE_URL}"' in html
        assert 'target="_blank"' in html
        assert 'rel="noopener"' in html
        assert "What's new" in html
        assert "Fixes" in html
        assert "Polish" in html
        # The running version is in the row above; the card never repeats it.
        assert "v0.5.0" not in html.split('id="monitorUpdateCard"', 1)[1]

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
        card = html.split('id="monitorUpdateCard"', 1)[1]

        assert '<p class="monitor-update-notes-heading">Highlights</p>' in card
        assert '<ul class="monitor-update-notes-list">' in card
        assert "<li>Faster start</li>" in card
        assert "<li>Quieter logs</li>" in card
        assert card.count("<ul") == 1
        assert '<p class="monitor-update-notes-line">plain line</p>' in card
        # No markdown markers survive into the page.
        assert "##" not in card.split("monitor-update-notes-text", 1)[1]
        assert "*" not in card.split("monitor-update-notes-text", 1)[1]

    def test_a_fenced_block_keeps_its_lines(
        self, auth_client, web_app_factory, settings
    ):
        settings.updateCheck.enabled = True
        web_app_factory.set_monitor_update(
            notice(notes=parse_release_notes("```\nrun --now\nrun --later\n```"))
        )

        html = auth_client.get("/").get_data(as_text=True)
        card = html.split('id="monitorUpdateCard"', 1)[1]

        assert "run --now\nrun --later" in card
        assert "```" not in card

    def test_empty_notes_render_no_details(
        self, auth_client, web_app_factory, settings
    ):
        settings.updateCheck.enabled = True
        web_app_factory.set_monitor_update(notice(notes=parse_release_notes("\n\n")))

        html = auth_client.get("/").get_data(as_text=True)

        assert 'id="monitorUpdateCard"' in html
        assert "monitor-update-notes" not in html
        assert "What's new" not in html

    def test_there_is_no_card_without_a_notice(
        self, auth_client, web_app_factory, settings
    ):
        settings.updateCheck.enabled = True

        html = auth_client.get("/").get_data(as_text=True)

        assert 'id="monitorUpdateSlot"' in html
        assert 'id="monitorUpdateCard"' not in html
        assert "up to date" not in html

    def test_the_card_is_gated_on_the_update_check_setting(
        self, auth_client, web_app_factory, settings
    ):
        settings.updateCheck.enabled = False
        web_app_factory.set_monitor_update(notice())

        html = auth_client.get("/").get_data(as_text=True)

        assert 'id="monitorUpdateCard"' not in html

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
        card = html.split('id="monitorUpdateCard"', 1)[1]

        assert "<script>alert(1)</script>" not in card
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in card
        assert "<img" not in card
        assert "&lt;img src=x onerror=&#34;alert(2)&#34;&gt;" in card
        assert "<b onmouseover" not in card
        assert "&lt;b onmouseover=alert(3)&gt;bold?&lt;/b&gt;" in card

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

    def test_a_non_github_url_renders_no_link(
        self, auth_client, web_app_factory, settings
    ):
        settings.updateCheck.enabled = True
        web_app_factory.set_monitor_update(notice(url="https://example.com/release"))

        html = auth_client.get("/").get_data(as_text=True)
        card = html.split('id="monitorUpdateCard"', 1)[1]

        assert "monitor-update-link" not in card
        assert "View release" not in card
        assert "Version <strong" in card

    def test_the_notice_reaches_a_page_loaded_after_it_arrives(
        self, auth_client, web_app_factory, settings
    ):
        settings.updateCheck.enabled = True
        web_app_factory.set_monitor_update(notice())

        html = auth_client.get("/").get_data(as_text=True)

        # Rendered server-side, not left for script.js to fill in.
        assert 'id="monitorUpdateCard"' in html
        assert "v0.7.0" in html
