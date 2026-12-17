"""Tests for the htmx UI app (pure helpers + routing + render smoke).

The chat render path is exercised end-to-end by the views; these tests pin the
pieces that are easy to break silently: markdown sanitisation, the SSE trigger
string, the URL contract, the sidebar wiring, and the log tail helper.
"""

from __future__ import annotations

from datetime import datetime, timezone as dt_timezone

import pytest
from django.http import HttpResponse
from django.test import RequestFactory, override_settings
from django.urls import reverse
from django.utils import timezone as dj_timezone

from webui.core.markdown import render_markdown
from webui.middleware import TIMEZONE_COOKIE, UserTimezoneMiddleware
from webui.templatetags.webui import clock, get_item, static_v
from webui.core.layout import NAV_SECTIONS, SIDEBAR_TEMPLATES
from webui.features.logs.views import _resolve, log_files, tail


@pytest.fixture(autouse=True)
def _disable_webui_login(settings):
    """Most tests exercise fragments directly; auth has dedicated tests."""
    settings.WEBUI_LOGIN_REQUIRED = False


def _assert_panel_is_rightbar(content: bytes, route: str) -> None:
    """The embedded assistant must be a sibling of the content column.

    Regression guard: the panel was once nested inside ``.webui-entity-content``,
    which pushed it below the page content instead of docking it on the right.
    """
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(content, "html.parser")
    panel = soup.find(id="entity-assistant-panel")
    assert panel is not None, route
    layout = panel.parent
    assert layout is not None and "webui-entity-layout" in (layout.get("class") or []), (
        f"{route}: assistant panel parent is {layout.get('class') if layout else None}"
    )
    content_column = layout.find(class_="webui-entity-content")
    assert content_column is not None, route
    assert panel not in content_column.descendants, route


def test_markdown_renders_fenced_code_with_language():
    html = render_markdown("```python\nprint('hi')\n```")
    assert 'class="language-python"' in html


def test_markdown_opens_external_links_in_new_tab():
    html = render_markdown("[site](https://example.com)")
    assert 'target="_blank"' in html
    assert 'href="https://example.com"' in html


def test_markdown_keeps_boost_only_for_in_app_links():
    """hx-boost partial navigation must not swallow downloads or assets."""
    in_app = render_markdown("[chat](/app/chat/7)")
    assert 'hx-boost="false"' not in in_app

    asset = render_markdown("[file](/media/report.pdf)")
    assert 'href="/media/report.pdf"' in asset
    assert 'hx-boost="false"' in asset

    external = render_markdown("[site](https://example.com)")
    assert 'target="_blank"' in external
    assert 'hx-boost="false"' not in external


def test_markdown_strips_scripts_and_event_handlers():
    html = render_markdown('<script>alert(1)</script><img src=x onerror=alert(1)>')
    assert "<script" not in html
    assert "onerror" not in html


def test_markdown_is_cached_and_stable():
    text = "**bold** and `code`"
    assert render_markdown(text) == render_markdown(text)


def test_url_names_reverse():
    assert reverse("webui:dashboard") == "/app/"
    assert reverse("webui:chats") == "/app/chats"
    assert reverse("webui:chats_sidebar") == "/app/chats/sidebar"
    assert reverse("webui:sse") == "/app/sse/"
    assert reverse("webui:new_chat") == "/app/chat/new"
    assert reverse("webui:chat", args=[12]) == "/app/chat/12"
    assert reverse("webui:thread", args=[12]) == "/app/chat/12/thread"
    assert reverse("webui:send", args=[12]) == "/app/chat/12/send"
    assert reverse("webui:chat_header", args=[12]) == "/app/chat/12/header"
    assert reverse("webui:chat_toc", args=[12]) == "/app/chat/12/toc"
    assert reverse("webui:chat_action", args=[12]) == "/app/chat/12/action"
    assert reverse("webui:chat_todo_action", args=[12]) == "/app/chat/12/todos"
    assert reverse("webui:call_cancel", args=[12, 34]) == "/app/chat/12/calls/34/cancel"
    assert (
        reverse("webui:edit_message", args=[12, 34])
        == "/app/chat/12/message/34/edit"
    )
    assert reverse("webui:clear_conversation", args=[12]) == "/app/chat/12/clear"
    assert reverse("webui:import_conversation", args=[12]) == "/app/chat/12/import"
    assert reverse("webui:chat_panel", args=[12]) == "/app/chat/12/panel"
    assert reverse("webui:chat_panel_tab", args=[12, "tasks"]) == "/app/chat/12/panel/tasks"
    assert (
        reverse("webui:chat_panel_body", args=[12, "tasks"])
        == "/app/chat/12/panel/tasks/body"
    )
    assert reverse("webui:chat_setting", args=[12]) == "/app/chat/12/setting"
    assert reverse("webui:subagent_open", args=[12]) == "/app/chat/12/subagent"
    assert reverse("webui:query_detail", args=[34]) == "/app/query/34/detail"
    assert reverse("webui:entity_assistant_open", args=["agent", 5]) == "/app/assistant/agent/5"
    assert reverse("webui:assistant_panel", args=["agent", 5]) == "/app/assistant/agent/5/panel"
    assert reverse("webui:assistant_overview_panel", args=["agents"]) == "/app/assistant/overview/agents/panel"
    assert reverse("webui:assistant_overview_open", args=["agents"]) == "/app/assistant/overview/agents/open"
    assert reverse("webui:agents") == "/app/agents"
    assert reverse("webui:agent_create") == "/app/agents/new"
    assert reverse("webui:agent_edit", args=[5]) == "/app/agents/5/edit"
    assert reverse("webui:agent_delete", args=[5]) == "/app/agents/5/delete"
    assert reverse("webui:agent", args=[5]) == "/app/agents/5"
    assert reverse("webui:projects") == "/app/projects"
    assert reverse("webui:project_create") == "/app/projects/new"
    assert reverse("webui:project_edit", args=[5]) == "/app/projects/5/edit"
    assert reverse("webui:project", args=[5]) == "/app/projects/5"
    assert reverse("webui:workspaces") == "/app/workspaces"
    assert reverse("webui:workspace_create") == "/app/workspaces/new"
    assert reverse("webui:workspace_edit", args=[5]) == "/app/workspaces/5/edit"
    assert reverse("webui:workspace_delete", args=[5]) == "/app/workspaces/5/delete"
    assert reverse("webui:workspace_manager_open", args=[5]) == "/app/workspaces/5/manager"
    assert reverse("webui:workspace", args=[5]) == "/app/workspaces/5"
    assert reverse("webui:skills") == "/app/skills"
    assert reverse("webui:skill_edit", args=[5]) == "/app/skills/5/edit"
    assert reverse("webui:skill_delete", args=[5]) == "/app/skills/5/delete"
    assert reverse("webui:skill", args=[5]) == "/app/skills/5"
    assert reverse("webui:cron") == "/app/cron"
    assert reverse("webui:cron_create") == "/app/cron/new"
    assert reverse("webui:cronjob", args=[5]) == "/app/cron/5"
    assert reverse("webui:cron_edit", args=[5]) == "/app/cron/5/edit"
    assert reverse("webui:cron_delete", args=[5]) == "/app/cron/5/delete"
    assert reverse("webui:cron_duplicate", args=[5]) == "/app/cron/5/duplicate"
    assert reverse("webui:cron_run_now", args=[5]) == "/app/cron/5/run"
    assert reverse("webui:cron_toggle", args=[5]) == "/app/cron/5/toggle"
    assert reverse("webui:cron_call_cancel", args=[5, 6]) == "/app/cron/5/calls/6/cancel"
    assert reverse("webui:collections") == "/app/collections"
    assert reverse("webui:collection_create") == "/app/collections/new"
    assert reverse("webui:collection", args=[5]) == "/app/collections/5"
    assert reverse("webui:collection_edit", args=[5]) == "/app/collections/5/edit"
    assert reverse("webui:collection_delete", args=[5]) == "/app/collections/5/delete"
    assert reverse("webui:collection_reprocess", args=[5]) == "/app/collections/5/reprocess"
    assert reverse("webui:collection_toggle", args=[5]) == "/app/collections/5/toggle"
    assert reverse("webui:flows") == "/app/flows"
    assert reverse("webui:flow_runs") == "/app/flows/runs/live"
    assert reverse("webui:flow_definitions") == "/app/flows/definitions"
    assert reverse("webui:flow_definition_new") == "/app/flows/definitions/new"
    assert reverse("webui:flow_definition", args=["demo/x"]) == "/app/flows/definitions/demo/x"
    assert reverse("webui:flow_definition_run", args=["demo/x"]) == "/app/flows/definitions/demo/x/run"
    assert reverse("webui:flow_definition_save", args=["demo/x"]) == "/app/flows/definitions/demo/x/save"
    assert reverse("webui:flow_run", args=[5]) == "/app/flows/runs/5"
    assert reverse("webui:flow_run_body", args=[5]) == "/app/flows/runs/5/live"
    assert reverse("webui:flow_run_action", args=[5, "stop"]) == "/app/flows/runs/5/stop"
    assert reverse("webui:flow_gate_answer", args=[5, 6]) == "/app/flows/runs/5/gates/6/answer"
    assert reverse("webui:workitems") == "/app/workitems"
    assert reverse("webui:workitems_board") == "/app/workitems/board"
    assert reverse("webui:workitem_create") == "/app/workitems/new"
    assert reverse("webui:workitem", args=[5]) == "/app/workitems/5"
    assert reverse("webui:workitem_action", args=[5]) == "/app/workitems/5/action"
    assert reverse("webui:workitem_update", args=[5]) == "/app/workitems/5/update"
    assert reverse("webui:workitem_delete", args=[5]) == "/app/workitems/5/delete"
    assert reverse("webui:insights") == "/app/insights"
    assert reverse("webui:insights_tab", args=["analytics"]) == "/app/insights/analytics"
    assert reverse("webui:model_probe", args=[9]) == "/app/insights/models/9/probe"
    assert reverse("webui:model_probe_status", args=[9]) == "/app/insights/models/9/probe/status"
    assert reverse("webui:model_detail", args=[9]) == "/app/insights/models/9/detail"
    assert reverse("webui:provider_detail", args=[9]) == "/app/insights/providers/9/detail"
    assert reverse("webui:logs") == "/app/logs"
    assert reverse("webui:logs_tail") == "/app/logs/tail"
    assert reverse("webui:settings") == "/app/settings"
    assert reverse("webui:account_username_change") == "/app/settings/account/username"
    assert reverse("webui:account_password_change") == "/app/settings/account/password"
    assert reverse("webui:settings_update_status") == "/app/settings/update/status"
    assert reverse("webui:settings_update_check") == "/app/settings/update/check"
    assert reverse("webui:settings_update_run") == "/app/settings/update/run"
    assert reverse("webui:settings_tab", args=["account"]) == "/app/settings/account"
    assert reverse("webui:settings_tab", args=["system"]) == "/app/settings/system"
    assert reverse("webui:settings_save", args=["system"]) == "/app/settings/system/save"
    assert reverse("webui:settings_provider_key", args=[7]) == "/app/settings/providers/7/key"
    assert reverse("webui:settings_provider_test", args=[7]) == "/app/settings/providers/7/test"
    assert reverse("webui:settings_provider_probe", args=[7]) == "/app/settings/providers/7/probe"


def test_static_v_appends_mtime_cache_buster():
    assert "?v=" in static_v("webui/app.js")


def test_static_v_caches_finder_and_stat_per_path():
    """Repeated calls for one asset must not re-run finder lookup + stat."""
    from unittest.mock import patch

    from webui.templatetags.webui import _static_mtime

    _static_mtime.cache_clear()
    try:
        with (
            patch(
                "webui.templatetags.webui.finders.find",
                return_value="/some/app.js",
            ) as find,
            patch(
                "webui.templatetags.webui.os.path.getmtime", return_value=123
            ) as stat,
        ):
            first = static_v("webui/app.js")
            second = static_v("webui/app.js")
        assert first == second
        assert first.endswith("?v=123")
        assert find.call_count == 1
        assert stat.call_count == 1

        # A missing asset caches its "no version" result too.
        with patch("webui.templatetags.webui.finders.find", return_value=None) as find:
            assert "v=" not in static_v("webui/nope.js")
            assert "v=" not in static_v("webui/nope.js")
        assert find.call_count == 1
    finally:
        _static_mtime.cache_clear()


@pytest.mark.django_db
def test_dashboard_stats_are_cached_for_30s():
    """The five headline counts run once, then serve from the 30s cache."""
    from django.core.cache import cache as django_cache
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from server.models.project import Project
    from webui.features.dashboard.views import (
        _DASHBOARD_STATS_CACHE_KEY,
        _dashboard_stats,
    )

    django_cache.delete(_DASHBOARD_STATS_CACHE_KEY)
    try:
        Project.objects.create(name="dash-stats-project")
        with CaptureQueriesContext(connection) as cold:
            stats = _dashboard_stats()
        assert stats["projects"] == 1
        assert len(cold.captured_queries) == 5

        Project.objects.create(name="dash-stats-project-2")
        with CaptureQueriesContext(connection) as warm:
            cached = _dashboard_stats()
        assert cached["projects"] == 1  # stale within the TTL, by design
        assert len(warm.captured_queries) == 0

        django_cache.delete(_DASHBOARD_STATS_CACHE_KEY)
        assert _dashboard_stats()["projects"] == 2
    finally:
        django_cache.delete(_DASHBOARD_STATS_CACHE_KEY)


def test_assets_referenced_by_the_base_layout_exist():
    """The webui shell depends on the legacy design-token stylesheet.

    It used to live in the deleted ``ui`` app and survived only in a stale
    ``_staticfiles`` build, so a clean ``collectstatic`` silently dropped it.
    """
    from django.contrib.staticfiles import finders

    for path in ("css/main.css", "webui/app.css", "webui/app.js"):
        assert finders.find(path), path


def test_get_item_filter_looks_up_dict_keys():
    assert get_item({"ready": 3}, "ready") == 3
    assert get_item({"ready": 3}, "missing") is None
    assert get_item(None, "ready") is None


def test_collapsed_tool_card_reports_active_subcalls():
    """The collapsed summary chip must reflect a live sub-call tree.

    ``_tool_entry`` used to hardcode zero counts "for lazy loading", but the
    detail pane is only fetched on expand, so the chips never rendered.  Ended
    calls stay cheap (no tree walk); running ones carry the counts.
    """
    from webui.features.chats.parts.thread import _tool_entry

    class _Call:
        pk = 7
        status = "ACTIVE"
        status_detail = "ACTIVE_RUNNING"
        task_definition = None
        task_definition_version = None
        created_at = None
        ended_at = None
        updated_at = None

        def count_subcalls(self, **_kwargs):
            return {"active": 2, "finished": 1, "executing": [(8, 1)], "truncated": False}

    class _Part:
        tool_call = _Call()
        content_id = None

    entry = _tool_entry(_Part())
    assert entry["subcalls"] == {
        "active": 2,
        "finished": 1,
        "done": 1,
        "failed": 0,
        "retrying": 0,
        "retrying_label": "",
        "retrying_pk": None,
        "executing": 1,
        "waiting": 1,
        "truncated": False,
    }


def test_collapsed_tool_card_reports_failed_and_retrying_subcalls():
    """A retry loop must not read as plain "queued" in the collapsed card.

    The chip data breaks failed/retrying descendants out of the generic
    finished/waiting counts and names the retrying leaf with its attempt.
    """
    from webui.features.chats.parts.thread import _tool_entry

    class _Call:
        pk = 7
        status = "WAITING"
        status_detail = "WAITING_SUBTASKS_OR_HOOKS"
        task_definition = None
        task_definition_version = None
        created_at = None
        ended_at = None
        updated_at = None

        def count_subcalls(self, **_kwargs):
            return {
                "active": 3,
                "finished": 4,
                "failed": 2,
                "retrying": 1,
                "retrying_calls": [(99, 2, 1, 3)],
                "executing": [],
                "truncated": False,
            }

    class _Part:
        tool_call = _Call()
        content_id = None

    entry = _tool_entry(_Part())
    subcalls = entry["subcalls"]
    assert subcalls["failed"] == 2
    assert subcalls["retrying"] == 1
    assert subcalls["done"] == 2
    assert subcalls["retrying_pk"] == 99
    assert subcalls["retrying_label"].endswith("1/3")


def test_attention_framework_calls_stay_visible_in_subcall_flow():
    """call_llm_direct is hidden plumbing — unless it is failing/retrying."""
    from types import SimpleNamespace

    from webui.features.chats.parts.calls import is_attention_call

    retrying = SimpleNamespace(status_detail="WAITING_RETRY")
    failed = SimpleNamespace(status_detail="ENDED_FAILURE_EXCEPTION")
    halted = SimpleNamespace(status_detail="HALTED_APPROVAL")
    waiting = SimpleNamespace(status_detail="WAITING_SUBTASKS_OR_HOOKS")
    assert is_attention_call(retrying)
    assert is_attention_call(failed)
    assert is_attention_call(halted)
    assert not is_attention_call(waiting)
    assert not is_attention_call(None)


def test_status_text_shows_retry_attempt():
    from types import SimpleNamespace

    from webui.features.chats.parts.calls import status_text

    call = SimpleNamespace(
        status="WAITING", status_detail="WAITING_RETRY", retry_count=2, max_retries=3
    )
    assert status_text(call) == "retry 2/3"
    call.retry_count = 0
    assert status_text(call) == "retrying"


def test_every_nav_section_has_a_sidebar_component():
    from webui.core.components import get_spec

    for key, _label in NAV_SECTIONS:
        assert key in SIDEBAR_TEMPLATES, key
        spec = get_spec(f"{key}-sidebar")
        assert spec.template == "layout/_sidebar_frame.html"
        assert reverse(f"webui:{key}_sidebar").startswith("/app/")


def test_component_registry_covers_chat_and_sidebars():
    from webui.core.components import _REGISTRY

    for name in (
        "chat-header",
        "chat-thread",
        "chat-message",
        "chat-query",
        "chat-response",
        "chat-toc",
        "chat-composer",
        "chat-panel",
    ):
        assert name in _REGISTRY, name


def test_log_tail_reads_the_last_lines(tmp_path):
    path = tmp_path / "test.log"
    path.write_text("\n".join(f"line {i}" for i in range(1, 21)))
    with override_settings(LOG_DIR=str(tmp_path)):
        assert log_files() == ["test.log"]
        content = tail(path, lines=3)
        assert content.splitlines() == ["line 18", "line 19", "line 20"]
        assert _resolve("test.log") == path.resolve()


def test_log_resolve_rejects_path_traversal(tmp_path):
    (tmp_path / "inside.log").write_text("ok")
    (tmp_path.parent / "outside.log").write_text("no")
    with override_settings(LOG_DIR=str(tmp_path)):
        with pytest.raises(Exception):
            _resolve("../outside.log")


@pytest.mark.django_db
def test_layout_pages_render(client):
    """Every full page renders against an empty database."""
    for route in _layout_routes() + [reverse("webui:workitems_board")]:
        response = client.get(route)
        assert response.status_code == 200, route


def _layout_routes() -> list[str]:
    return [
        reverse("webui:dashboard"),
        reverse("webui:chats"),
        reverse("webui:agents"),
        reverse("webui:projects"),
        reverse("webui:workspaces"),
        reverse("webui:skills"),
        reverse("webui:cron"),
        reverse("webui:collections"),
        reverse("webui:flows"),
        reverse("webui:flow_definitions"),
        reverse("webui:flow_definition_new"),
        reverse("webui:workitems"),
        reverse("webui:memory"),
        reverse("webui:memory_playbook"),
        reverse("webui:memory_improvements"),
        reverse("webui:insights"),
        reverse("webui:insights_tab", args=["analytics"]),
        reverse("webui:insights_tab", args=["providers"]),
        reverse("webui:insights_tab", args=["models"]),
        reverse("webui:logs"),
        reverse("webui:settings"),
        reverse("webui:settings_tab", args=["preferences"]),
        reverse("webui:settings_tab", args=["account"]),
        reverse("webui:settings_tab", args=["system"]),
    ]


@pytest.mark.django_db
def test_boosted_layout_routes_render_fragments(client):
    """Boosted page requests return a swappable shell (not a full document load)."""
    for route in _layout_routes():
        response = client.get(route, HTTP_HX_REQUEST="true")
        assert response.status_code == 200, route
        content = response.content
        assert b"<!DOCTYPE" not in content, route
        assert b"<html" in content, route
        assert b"<head>" in content, route
        assert b"<title>" in content, route
        assert b"<body>" in content, route
        assert b'id="sidebar"' in content, route
        # Full base shell assets/SSE wiring must not be re-sent on boosted nav.
        assert b'hx-ext="sse"' not in content, route


@pytest.mark.django_db
def test_full_page_load_keeps_document_shell(client):
    response = client.get(reverse("webui:dashboard"))
    assert b"<!DOCTYPE html>" in response.content
    assert b'<body hx-boost="true"' in response.content
    assert b'hx-ext="sse"' in response.content
    assert "HX-Request" in response["Vary"]


@pytest.mark.django_db
def test_pages_are_gzipped_when_the_client_accepts_it(client):
    """Chat pages are hundreds of kilobytes; gzip is the cheapest speed-up."""
    import gzip

    plain = client.get(reverse("webui:dashboard"))
    assert "Content-Encoding" not in plain.headers

    packed = client.get(reverse("webui:dashboard"), HTTP_ACCEPT_ENCODING="gzip, deflate")
    assert packed["Content-Encoding"] == "gzip"
    assert "Accept-Encoding" in packed["Vary"]
    assert int(packed["Content-Length"]) == len(packed.content)
    html = gzip.decompress(packed.content)
    # The CSRF token rotates per request, so compare shape, not the bytes.
    assert len(html) == len(plain.content)
    assert b"<!DOCTYPE html>" in html
    assert b'id="sidebar"' in html


@pytest.mark.django_db
def test_boosted_navigation_returns_body_fragment(client):
    """hx-boost swaps ``<body>`` innerHTML; boosted responses provide a shell.

    Normal clicks must not re-download or re-execute the whole document, but
    the payload still has to carry the shell (rail + sidebar) and a ``<title>``
    (and ``<head>`` for page-specific assets) for htmx to apply.
    """
    response = client.get(
        reverse("webui:dashboard"),
        HTTP_HX_REQUEST="true",
        HTTP_HX_BOOSTED="true",
    )
    assert response.status_code == 200
    assert "HX-Request" in response["Vary"]
    content = response.content
    assert b"<!DOCTYPE" not in content
    assert b"<html" in content
    assert b"<head><title>" in content
    assert b"<body>" in content
    assert b"Dashboard" in content
    assert b'id="sidebar"' in content
    # Persistent body/SSE wiring lives on the existing document body element.
    assert b'hx-boost="true"' not in content
    assert b'hx-ext="sse"' not in content
    assert b"htmx.min.js" not in content
    assert b"app.css" not in content
    # htmx pushes from this header instead of the clicked element's internal
    # state, which an SSE/component swap can clear mid-flight.
    assert response["HX-Push-Url"] == "/app/"


@pytest.mark.django_db
def test_boosted_navigation_pushes_full_request_path(client):
    response = client.get(
        reverse("webui:dashboard") + "?panel=subagents",
        HTTP_HX_REQUEST="true",
        HTTP_HX_BOOSTED="true",
    )
    assert response.status_code == 200
    assert response["HX-Push-Url"] == "/app/?panel=subagents"


@pytest.mark.django_db
def test_fragment_endpoints_are_unaffected_by_boost(client):
    """Explicit fragment URLs keep returning fragments for boosted requests."""
    response = client.get(reverse("webui:chats_sidebar"), HTTP_HX_REQUEST="true")
    assert response.status_code == 200
    assert b"<!DOCTYPE" not in response.content
    assert b'id="sidebar"' in response.content

    board = client.get(reverse("webui:workitems_board"), HTTP_HX_REQUEST="true")
    assert board.status_code == 200
    assert b"<!DOCTYPE" not in board.content
    assert b'id="workitems-board"' in board.content


@pytest.mark.django_db
@override_settings(WEBUI_LOGIN_REQUIRED=True)
def test_htmx_navigation_to_login_uses_hx_redirect(client):
    """A 302 would be followed by XHR and swapped into <body>; use HX-Redirect."""
    response = client.get(reverse("webui:dashboard"), HTTP_HX_REQUEST="true")
    assert response.status_code == 204
    assert response["HX-Redirect"].startswith("/accounts/login/")


@pytest.mark.django_db
@override_settings(WEBUI_LOGIN_REQUIRED=True)
def test_login_page_renders(client):
    """Anonymous redirects land here, so the registration template must exist."""
    response = client.get(reverse("login"))
    assert response.status_code == 200
    assert b"Sign in" in response.content


@pytest.mark.django_db
def test_manifest_entity_detail_pages_render(client, tmp_path):
    """Detail templates resolve their edit/delete forms and access controls."""
    from server.models.agents.agent import AgentModel
    from server.models.cron import Cronjob
    from server.models.project import Project
    from server.models.skills.skill import SkillModel
    from server.models.workspace import WorkspaceModel

    project = Project.objects.create(
        name="webui-project",
        agentone_dir=str(tmp_path / "project-agentone"),
    )
    workspace = WorkspaceModel.objects.create(
        name="webui-workspace",
        path=str(tmp_path),
        parent_project=project,
        agentone_dir=str(tmp_path / "workspace-agentone"),
    )
    agent = AgentModel.objects.create(name="webui-agent", parent_project=project)
    skill = SkillModel.objects.create(name="webui-skill", parent_project=project)
    cron = Cronjob.objects.create(
        name="webui-cron", schedule="0 0 * * *", parent_project=project
    )

    routes = [
        reverse("webui:agent", args=[agent.pk]),
        reverse("webui:project", args=[project.pk]),
        reverse("webui:workspace", args=[workspace.pk]),
        reverse("webui:skill", args=[skill.pk]),
        reverse("webui:cronjob", args=[cron.pk]),
    ]
    for route in routes:
        response = client.get(route)
        assert response.status_code == 200, route
        assert b'id="entity-assistant-panel"' in response.content
        _assert_panel_is_rightbar(response.content, route)


@pytest.mark.django_db
def test_sidebar_fragment_renders_for_every_section(client):
    for key, _label in NAV_SECTIONS:
        response = client.get(reverse(f"webui:{key}_sidebar"))
        assert response.status_code == 200, key
        assert b'class="sidebar"' in response.content


@pytest.mark.django_db
def test_sidebar_project_filter_scopes_and_persists(client):
    from server.models.agents.agent import AgentModel
    from server.models.cron import Cronjob
    from server.models.project import Project
    from server.models.skills.skill import SkillModel

    alpha = Project.objects.create(name="Alpha project")
    beta = Project.objects.create(name="Beta project")
    AgentModel.objects.create(name="alpha-agent", parent_project=alpha)
    AgentModel.objects.create(name="beta-agent", parent_project=beta)
    SkillModel.objects.create(name="alpha-skill", parent_project=alpha)
    SkillModel.objects.create(name="beta-skill", parent_project=beta)
    Cronjob.objects.create(name="alpha-cron", schedule="0 0 * * *", parent_project=alpha)
    Cronjob.objects.create(name="beta-cron", schedule="0 0 * * *", parent_project=beta)

    filtered = client.get(reverse("webui:agents"), {"project": alpha.pk})
    assert b'<option value="%d" selected>Alpha project</option>' % alpha.pk in filtered.content

    # The page's own agent table still lists everything; only the sidebar is
    # scoped. This also guards against page context overwriting sidebar keys.
    from bs4 import BeautifulSoup

    sidebar = BeautifulSoup(filtered.content, "html.parser").find(id="sidebar")
    assert "alpha-agent" in sidebar.get_text()
    assert "beta-agent" not in sidebar.get_text()
    assert "beta-agent" in filtered.content.decode()

    # Later sidebar requests without the query parameter keep the saved
    # selection (the legacy ProjectSelector behaved the same across tabs).
    agents_side = client.get(reverse("webui:agents_sidebar"))
    assert b"alpha-agent" in agents_side.content
    assert b"beta-agent" not in agents_side.content
    skills_side = client.get(reverse("webui:skills_sidebar"))
    assert b"alpha-skill" in skills_side.content
    assert b"beta-skill" not in skills_side.content
    cron_side = client.get(reverse("webui:cron_sidebar"))
    assert b"alpha-cron" in cron_side.content
    assert b"beta-cron" not in cron_side.content

    # Empty value clears it.
    client.get(reverse("webui:agents"), {"project": ""})
    cleared = client.get(reverse("webui:agents_sidebar"))
    assert b"alpha-agent" in cleared.content
    assert b"beta-agent" in cleared.content


@pytest.mark.django_db
def test_agents_sidebar_hides_internal_and_mixin_by_default(client):
    from bs4 import BeautifulSoup

    from server.models.agents.agent import AgentModel
    from server.models.agents.agent_version import AgentVersionModel

    def make_agent(name, visibility=None, extends=None):
        agent = AgentModel.objects.create(name=name)
        version = None
        if visibility is not None or extends:
            version = AgentVersionModel.objects.create(
                agent=agent, version_number=1, visibility=visibility
            )
            if extends:
                version.extends_agent_versions.add(extends)
            AgentModel.objects.filter(pk=agent.pk).update(latest_agent_version=version)
        return agent, version

    make_agent("visible-agent", "user")
    make_agent("subagent-agent", "subagent")
    make_agent("no-version-agent")
    make_agent("internal-agent", "internal")
    _mixin_agent, mixin_version = make_agent("mixin-agent", "mixin")
    # A mixin's visibility must not propagate to agents extending it.
    make_agent("extends-mixin-agent", None, extends=mixin_version)

    response = client.get(reverse("webui:agents_sidebar"))
    assert response.status_code == 200
    sidebar = BeautifulSoup(response.content, "html.parser").find(id="sidebar")

    checkbox = sidebar.find("input", attrs={"data-agents-show-hidden": True})
    assert checkbox is not None
    assert "Show hidden (2)" in sidebar.get_text()

    hidden_names = {
        row.get_text().strip().split()[0]
        for row in sidebar.find_all("a", attrs={"data-hidden-agent": True})
    }
    assert hidden_names == {"internal-agent", "mixin-agent"}
    for row in sidebar.find_all("a", attrs={"data-hidden-agent": True}):
        assert row.has_attr("hidden")
    # Hidden rows are still rendered (with a visibility badge) for the toggle.
    assert "internal" in sidebar.get_text() and "mixin" in sidebar.get_text()
    visible_rows = [
        row
        for row in sidebar.find_all("a", attrs={"data-sidebar-active-key": True})
        if not row.has_attr("hidden")
    ]
    visible_names = {row.get_text().strip().split()[0] for row in visible_rows}
    assert {"visible-agent", "subagent-agent", "no-version-agent", "extends-mixin-agent"} <= visible_names

    # The main agents overview page hides the same rows behind the same
    # checkbox/data attributes (one shared client-side toggle).
    overview = client.get(reverse("webui:agents"))
    assert overview.status_code == 200
    page = BeautifulSoup(overview.content, "html.parser")
    assert page.find("input", attrs={"data-agents-show-hidden": True})
    table_hidden = page.find_all("tr", attrs={"data-hidden-agent": True})
    assert {row.get_text().strip().split()[0] for row in table_hidden} == {
        "internal-agent",
        "mixin-agent",
    }
    assert all(row.has_attr("hidden") for row in table_hidden)
    # Status badges name the actual visibility instead of a blanket "internal".
    badge_texts = {row.get_text() for row in table_hidden}
    assert any("mixin" in text for text in badge_texts)


@pytest.mark.django_db
def test_chat_action_htmx_header_returns_header_fragment(client):
    from server.models.sessions.session import SessionModel

    session = SessionModel.objects.create(name="hx-header")
    response = client.post(
        reverse("webui:chat_action", args=[session.pk]),
        {"action": "pin", "surface": "header"},
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 200
    assert b'id="chat-header"' in response.content or b"webui-chat-header" in response.content


@pytest.mark.django_db
def test_chat_action_htmx_panel_returns_panel_body(client):
    from server.models.sessions.session import SessionModel
    from server.models.agents.agent import AgentModel
    from server.models.agents.agent_version import AgentVersionModel
    from server.models.sessions.session_version import SessionVersionModel

    session = SessionModel.objects.create(name="hx-panel")
    agent = AgentModel.objects.create(name="hx-agent")
    av = AgentVersionModel.objects.create(agent=agent, version_number=1)
    AgentModel.objects.filter(pk=agent.pk).update(latest_agent_version=av)
    sv = SessionVersionModel.objects.create(
        session=session, agent=agent, pinned_agent_version=av, version_number=1
    )
    SessionModel.objects.filter(pk=session.pk).update(latest_session_version=sv)
    session.refresh_from_db()

    response = client.post(
        reverse("webui:chat_action", args=[session.pk]),
        {"action": "upgrade_agent", "surface": "panel", "panel": "details"},
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 200
    assert b'id="chat-panel-body"' in response.content
    from server.models.sessions.session import SessionModel

    session = SessionModel.objects.create(name="next-test")
    response = client.post(
        reverse("webui:chat_action", args=[session.pk]),
        {"action": "pin", "next": "/app/chats"},
    )
    assert response.status_code == 302
    assert response["Location"] == "/app/chats"

    response = client.post(
        reverse("webui:chat_action", args=[session.pk]),
        {"action": "pin", "next": "https://example.com/"},
    )
    assert response["Location"] == reverse("webui:chat", args=[session.pk])


@pytest.mark.django_db
def test_workitem_create_detail_and_fsm_action(client):
    """Create → detail → mark_ready → board shows the queued item."""
    from server.models.workitems.enums import WorkItemStatus
    from server.models.workitems.work_item import WorkItem

    response = client.post(
        reverse("webui:workitem_create"),
        {"title": "Ship the htmx UI", "body": "port the screens", "priority": "10"},
    )
    assert response.status_code == 302
    item = WorkItem.objects.get(title="Ship the htmx UI")
    assert item.status == WorkItemStatus.BACKLOG

    detail = client.get(reverse("webui:workitem", args=[item.pk]))
    assert detail.status_code == 200
    assert b"Ship the htmx UI" in detail.content
    assert b'id="entity-assistant-panel"' in detail.content
    _assert_panel_is_rightbar(detail.content, reverse("webui:workitem", args=[item.pk]))

    action = client.post(
        reverse("webui:workitem_action", args=[item.pk]),
        {"action": "mark_ready"},
    )
    assert action.status_code == 302
    item.refresh_from_db()
    assert item.status == WorkItemStatus.READY

    board = client.get(reverse("webui:workitems_board"))
    assert board.status_code == 200
    assert b"Ship the htmx UI" in board.content


@pytest.mark.django_db
def test_workitem_board_hides_terminal_items_by_default(client):
    from server.models.workitems.enums import WorkItemStatus
    from server.models.workitems.work_item import WorkItem

    WorkItem.objects.create(title="Finished work", status=WorkItemStatus.DONE)
    WorkItem.objects.create(title="Open work", status=WorkItemStatus.BACKLOG)

    default = client.get(reverse("webui:workitems_board"), HTTP_HX_REQUEST="true")
    assert b"Open work" in default.content
    assert b"Finished work" not in default.content

    with_terminal = client.get(
        reverse("webui:workitems_board"),
        {"terminal": "1"},
        HTTP_HX_REQUEST="true",
    )
    assert b"Finished work" in with_terminal.content

    # htmx gets the bare fragment; a direct visit gets the full shell.
    fragment = client.get(
        reverse("webui:workitems_board"), HTTP_HX_REQUEST="true"
    )
    assert b"<html" not in fragment.content
    assert b'id="workitems-board"' in fragment.content


@pytest.mark.django_db
def test_archive_without_next_returns_to_chats(client):
    from server.models.sessions.session import SessionModel

    session = SessionModel.objects.create(name="archive-test")
    response = client.post(
        reverse("webui:chat_action", args=[session.pk]),
        {"action": "archive"},
    )
    assert response["Location"] == reverse("webui:chats")


# ---------------------------------------------------------------------------
# Chat status cards, paging, panel todos and provider settings
# ---------------------------------------------------------------------------

def _session_with_version(name="card-session"):
    from server.models.agents.agent import AgentModel
    from server.models.agents.agent_version import AgentVersionModel
    from server.models.sessions.session import SessionModel
    from server.models.sessions.session_version import SessionVersionModel

    agent = AgentModel.objects.create(name=f"{name}-agent")
    agent_version = AgentVersionModel.objects.create(agent=agent, version_number=1)
    AgentModel.objects.filter(pk=agent.pk).update(latest_agent_version=agent_version)
    session = SessionModel.objects.create(name=name)
    session_version = SessionVersionModel.objects.create(
        session=session,
        agent=agent,
        pinned_agent_version=agent_version,
        version_number=1,
    )
    SessionModel.objects.filter(pk=session.pk).update(
        latest_session_version=session_version
    )
    session.refresh_from_db()
    return session, session_version


def _task_call(
    session, session_version, *, detail, name="some_task", args=None, parent_taskrun=None
):
    from server.models.enums.task_enums import TaskCallStatus, TaskCallStatusDetail
    from server.models.tasks.agent_task_call import AgentTaskCall
    from server.models.tasks.task_definition import TaskDefinition

    definition = TaskDefinition.objects.create(name=name)
    return AgentTaskCall.objects.create(
        session=session,
        session_version=session_version,
        task_definition=definition,
        parent_taskrun=parent_taskrun,
        status=TaskCallStatus.WAITING,
        status_detail=detail,
        carguments_json=args or {},
        requires_approval=False,
        max_subtask_errors=0,
        max_subtask_error_rate=0,
        limit_subtask_parallel_runs=0,
        limit_per_instance_parallel_runs=0,
        max_retries=0,
        retry_delay=0,
        retry_requires_approval=False,
    )


def test_subcall_flow_is_depth_first_and_chronological():
    """The expanded tool card shows a sequence, not BFS-flattened siblings."""
    from datetime import datetime, timedelta, timezone as dt_timezone

    from webui.features.chats.parts.thread import _ordered_subcall_rows

    class _Run:
        def __init__(self, parent_pk):
            self.agent_task_call_id = parent_pk

    class _Call:
        def __init__(self, pk, parent_pk, created_at):
            self.pk = pk
            self.parent_taskrun = _Run(parent_pk) if parent_pk else None
            self.created_at = created_at
            self.status = "ACTIVE"
            self.status_detail = "ACTIVE_RUNNING"
            self.task_definition = None
            self.task_definition_version = None
            self.ended_at = None
            self.updated_at = None

    base = datetime(2026, 1, 1, tzinfo=dt_timezone.utc)
    first = _Call(11, 7, base)
    first_child = _Call(13, 11, base + timedelta(minutes=2))
    second = _Call(12, 7, base + timedelta(minutes=1))

    tree = [
        {"call": second, "depth": 1},
        {"call": first, "depth": 1},
        {"call": first_child, "depth": 2},
    ]
    rows = _ordered_subcall_rows(7, tree)
    assert [row["pk"] for row in rows] == [11, 13, 12]
    assert [row["prefix"] for row in rows] == ["├─ ", "│  └─ ", "└─ "]
    assert [row["status_text"] for row in rows] == ["running"] * 3


@pytest.mark.django_db
def test_subcall_flow_expands_sub_workflows_up_to_depth():
    """``max_depth`` caps how many nesting levels the flow expands.

    A workflow → step → workflow chain is several calls deep; depth=2 must
    stop at the grandchild, the default must reach the leaf.
    """
    from server.models.enums.task_enums import TaskCallStatusDetail
    from server.models.tasks.agent_task_run import AgentTaskRun
    from webui.features.chats.parts.calls import build_subcall_flow

    session, version = _session_with_version("flow-depth")

    def run_for(call):
        return AgentTaskRun.objects.create(
            agent_task_call=call,
            session=session,
            session_version=version,
            requires_approval=False,
            max_subtask_errors=0,
            max_subtask_error_rate=0,
            limit_subtask_parallel_runs=0,
            limit_per_instance_parallel_runs=1,
        )

    detail = TaskCallStatusDetail.WAITING_SUBTASKS_OR_HOOKS
    root = _task_call(session, version, detail=detail, name="root_wf")
    level1 = _task_call(
        session, version, detail=detail, name="wf_step", parent_taskrun=run_for(root)
    )
    level2 = _task_call(
        session, version, detail=detail, name="nested_wf", parent_taskrun=run_for(level1)
    )
    level3 = _task_call(
        session, version, detail=detail, name="leaf_task", parent_taskrun=run_for(level2)
    )

    shallow = build_subcall_flow(root, max_depth=2)
    assert [node["pk"] for node in shallow["nodes"]] == [level1.pk, level2.pk]

    deep = build_subcall_flow(root)
    assert [node["pk"] for node in deep["nodes"]] == [level1.pk, level2.pk, level3.pk]


def test_flow_row_labels_are_short_and_hints_drop_noise():
    """Rows show the last path segment; hints skip workspace/limit noise."""
    from types import SimpleNamespace

    from webui.features.chats.parts.calls import _short_segment, call_hint

    assert _short_segment("buchhaltung/00_eingang/x/eine_datei_verarbeiten") == (
        "eine_datei_verarbeiten"
    )
    assert _short_segment("timeline/2021/04/22/foo-Bar.md") == "foo-Bar.md"
    assert _short_segment("workflow_step") == "workflow_step"
    assert _short_segment("Agent · Chat") == "Agent · Chat"

    def fake_call(name, args):
        return SimpleNamespace(
            carguments_json=args,
            task_definition=SimpleNamespace(name=name),
            task_definition_version=None,
        )

    step_call = fake_call(
        "workflow_step",
        {
            "step": {"id": "markieren", "target": "buchhaltung/00_eingang/markieren"},
            "workspace_root": "/Users/Dirk/makerhafen/wiki",
            "inputs": {},
        },
    )
    assert call_hint(step_call) == "markieren"

    finder = fake_call(
        "finder",
        {"limit": 500, "workspace_root": "/Users/Dirk/makerhafen/wiki", "__run__": 7},
    )
    assert call_hint(finder) == ""


def test_run_error_text_extracts_one_line_errors():
    from webui.features.chats.parts.calls import _run_error_text

    assert _run_error_text({"exception": "boom\nTraceback ..."}) == "boom"
    assert _run_error_text('{"error": "parse failed"}') == "parse failed"
    assert _run_error_text({"__workflow_fail__": "step broke"}) == "step broke"
    assert _run_error_text({"result": {"error": "nested bad"}}) == "nested bad"
    assert _run_error_text({"_type": "AgentTaskCall", "pk": 1}) == ""
    assert _run_error_text(None) == ""


@pytest.mark.django_db
def test_subcall_flow_rows_link_to_details_and_show_inline_errors():
    """A failed row is clickable (call detail) and carries its error inline."""
    from django.template.loader import render_to_string

    from server.models.enums.task_enums import TaskCallStatusDetail
    from server.models.tasks.agent_task_run import AgentTaskRun
    from webui.features.chats.parts.thread import build_call_subcalls

    session, version = _session_with_version("flow-detail")

    def run_for(call, result_json=None):
        return AgentTaskRun.objects.create(
            agent_task_call=call,
            session=session,
            session_version=version,
            requires_approval=False,
            max_subtask_errors=0,
            max_subtask_error_rate=0,
            limit_subtask_parallel_runs=0,
            limit_per_instance_parallel_runs=1,
            result_json=result_json or {},
        )

    root = _task_call(
        session, version, detail=TaskCallStatusDetail.WAITING_SUBTASKS_OR_HOOKS,
        name="buchhaltung/00_eingang",
    )
    mid = _task_call(
        session, version, detail=TaskCallStatusDetail.ENDED_FAILURE_EXCEPTION,
        name="buchhaltung/00_eingang/neue_dateien_zuordnen",
        parent_taskrun=run_for(root),
    )
    leaf = _task_call(
        session, version, detail=TaskCallStatusDetail.ENDED_FAILURE_EXCEPTION,
        name="buchhaltung/00_eingang/neue_dateien_zuordnen/eine_datei_verarbeiten",
        args={"file": "timeline/2021/04/22/20210422-Amazon-Bestellung.md"},
        parent_taskrun=run_for(mid),
    )
    run_for(leaf, result_json={"exception": "call_llm_direct() exploded"})

    context = build_call_subcalls(root, full=True)
    (node,) = [n for n in context["nodes"] if n["pk"] == leaf.pk]
    # The failed parent workflow carries the leaf's error upwards.
    (mid_node,) = [n for n in context["nodes"] if n["pk"] == mid.pk]
    assert mid_node["error_text"] == "call_llm_direct() exploded"
    assert node["short_name"] == "eine_datei_verarbeiten"
    assert node["name"].startswith("buchhaltung/00_eingang/")
    assert node["hint"] == "20210422-Amazon-Bestellung.md"
    assert node["hint_full"] == "timeline/2021/04/22/20210422-Amazon-Bestellung.md"
    assert node["error_text"] == "call_llm_direct() exploded"

    html = render_to_string("chats/parts/tool_subcalls.html", context)
    assert f"/app/call/{leaf.pk}/detail?full=1" in html
    assert "chat-panel-body" in html
    assert "call_llm_direct() exploded" in html
    assert "eine_datei_verarbeiten" in html


@pytest.mark.django_db
def test_tool_live_regions_do_not_swap_the_whole_message():
    from server.models.enums.message_enums import MessagePartType, MessageRole
    from server.models.enums.task_enums import TaskCallStatusDetail
    from server.models.message import Message, MessagePart
    from webui.features.chats.components import (
        _build_chat_message,
        _build_chat_tool_subcalls,
        _build_chat_tool_summary,
    )

    session, version = _session_with_version("tool-live")
    call = _task_call(
        session, version, detail=TaskCallStatusDetail.ACTIVE_RUNNING, name="delegate_task"
    )
    message = Message.objects.create(
        role=MessageRole.ASSISTANT, session=session, session_version=version
    )
    MessagePart.objects.create(
        message=message, type=MessagePartType.TOOLCALL, tool_call=call
    )

    # A descendant write publishes AgentTaskCall:<call.pk>.  The message must
    # not subscribe to it, or every sub-task tick replaces the whole message.
    assert f"AgentTaskCall:{call.pk}" not in _build_chat_message(None, message.pk, {}).keys
    assert f"AgentTaskCall:{call.pk}" in _build_chat_tool_summary(None, call.pk, {}).keys
    assert f"AgentTaskCall:{call.pk}" in _build_chat_tool_subcalls(None, call.pk, {}).keys


@pytest.mark.django_db
def test_user_slash_command_renders_as_a_live_tool_card(client):
    """A user TOOLCALL part backed by a call gets the same card as agent tools."""
    from bs4 import BeautifulSoup
    from server.models.enums.message_enums import MessageContentType, MessagePartType, MessageRole
    from server.models.enums.task_enums import TaskCallStatusDetail
    from server.models.message import Message

    session, version = _session_with_version("slash-card")
    call = _task_call(
        session, version, detail=TaskCallStatusDetail.ENDED_SUCCESS, name="ping", args={}
    )
    message = Message.objects.create(role=MessageRole.USER, session=session, session_version=version)
    message.add_part(
        type=MessagePartType.TOOLCALL,
        content_type=MessageContentType.JSON,
        content="/ping {}",
        tool_call=call,
    )

    body = client.get(reverse("webui:component", args=["chat-message", message.pk])).content.decode()
    soup = BeautifulSoup(body, "html.parser")
    row = soup.select_one('.msg-row[data-role="user"]')
    assert row is not None
    card = row.select_one("details.webui-tool-card")
    assert card is not None
    assert card.get("hx-get") == reverse("webui:call_detail", args=[call.pk])
    assert f"sse:AgentTaskCall:{call.pk}" in card.get("hx-trigger", "")
    body_el = row.select_one(".msg-body")
    body_text = body_el.get_text(" ") if body_el else row.get_text(" ")
    assert "/ping {}" not in body_text, "raw command must not be shown twice"


@pytest.mark.django_db
def test_tool_detail_delegates_the_subcall_flow_to_a_live_component(client):
    from webui.core.components import component_url

    session, version = _session_with_version("tool-detail-flow")
    call = _task_call(session, version, detail="ACTIVE_RUNNING", name="delegate_task")

    detail = client.get(f"/app/call/{call.pk}/detail?render=htmx")
    assert detail.status_code == 200
    body = detail.content.decode()
    assert 'data-component="chat-tool-subcalls"' in body
    assert component_url("chat-tool-subcalls", call.pk) in body
    # The placeholder self-loads, but it must not carry the ETag of an earlier
    # loaded wrapper: app.js uses the path cache for a 204 on unchanged
    # fragments, which would leave a re-opened detail pane with no flow at all.
    assert 'hx-trigger="load, intersect once"' in body
    assert "data-component-etag" not in body
    # The heavy tree used to be inlined in the detail pane; now only the small
    # live component refetches when a sub-task changes.
    assert "Sub-calls" not in body
    assert "webui-flow" not in body


def test_placeholder_client_contract_avoids_duplicate_load_and_stale_etag():
    """Guard the JS side of the lazy component path with a source contract.

    There is no JS unit-test runner in this repo, so assert the two invariants
    that repeatedly regressed: only htmx-driven placeholders are processed,
    and path-keyed ETags are not reused for a not-yet-rendered placeholder.
    """
    from pathlib import Path

    from django.contrib.staticfiles import finders

    js = Path(finders.find("webui/app.js")).read_text(encoding="utf-8")
    assert "var initialized = !!(el['htmx-internal-data'] && el['htmx-internal-data'].firstInitCompleted)" in js
    assert "if (!initialized) {" in js
    assert "var isComponentPlaceholder" in js
    assert "var isUnrenderedDetailPlaceholder" in js
    assert "var isSelfRefresh" in js
    assert "if (!etag && isSelfRefresh && !isComponentPlaceholder && !isUnrenderedDetailPlaceholder) {" in js
    assert "evt.detail.headers['X-AgentOne-ETag'] = '1'" in js


def test_stale_swap_target_cannot_pantry_live_component():
    """A detached target must not run htmx's document-wide preserve pass.

    A new tool call fires both ``MessagePart.message`` (message refetch) and
    ``Message.session`` (thread refetch).  When the second swap lands, the
    first request's target is detached; its response still contains a
    preserved child id, so htmx pantries the live child (e.g. a tool card's
    summary) and leaves the shell empty.  Cancel requests up front, and cancel
    the swap as well when the target is detached mid-flight (before preserve).
    """
    from pathlib import Path

    from django.contrib.staticfiles import finders

    js = Path(finders.find("webui/app.js")).read_text(encoding="utf-8")
    guard = (
        "document.addEventListener('htmx:beforeRequest', function (evt) {\n"
        "        var target = evt.detail && evt.detail.target;\n"
        "        if (target && target.isConnected === false) {\n"
        "            evt.preventDefault();"
    )
    assert guard in js
    # A request already in flight when the overlapping swap lands must also be
    # stopped before htmx's document-wide preserve pass runs.
    swap_guard = (
        "document.addEventListener('htmx:beforeSwap', function (evt) {\n"
        "        var detail = evt.detail || {};\n"
        "        var target = detail.target;\n"
        "        // The beforeRequest guard above only catches targets that were already"
    )
    assert swap_guard in js
    assert "if (target && target.isConnected === false) {\n            detail.shouldSwap = false;" in js


def test_outerhtml_swap_workaround_covers_unpreserved_children_and_204():
    """The preserve workaround cannot depend on attributes or ``detail.fragment``.

    An inlined ``chat-tool-summary`` loses ``hx-preserve``, but its own SSE
    response is a preserved component root.  htmx 2.0.11 parses that response
    only after ``beforeSwap`` and does not expose the fragment there, so the
    target id must be hidden for every outerHTML swap.  A 204 skips
    ``afterSwap``, so the id must also be restored on ``afterRequest``.
    """
    from pathlib import Path

    from django.contrib.staticfiles import finders

    js = Path(finders.find("webui/app.js")).read_text(encoding="utf-8")
    assert "if (detail.shouldSwap === false) return;" in js
    assert "if (swap.indexOf('outer') === -1) return;" in js
    assert "target._hxOrigId = target.id;\n        target.removeAttribute('id');" in js
    assert "function restoreSwapTargetId(evt) {" in js
    assert "document.addEventListener('htmx:afterSwap', restoreSwapTargetId);" in js
    assert "document.addEventListener('htmx:afterRequest', restoreSwapTargetId);" in js
    assert "var fragment = detail.fragment;" not in js


@pytest.mark.django_db
def test_queue_card_renders_and_cancel_removes_call(client):
    from server.models.enums.task_enums import TaskCallStatusDetail
    from server.models.tasks.agent_task_call import AgentTaskCall

    session, version = _session_with_version("queue")
    call = _task_call(
        session,
        version,
        detail=TaskCallStatusDetail.WAITING_QUEUE,
        name="ingest_user_message",
        args={"message": [{"role": "user", "parts": [{"content": "queued hello"}]}]},
    )

    page = client.get(reverse("webui:chat", args=[session.pk]))
    assert page.status_code == 200
    assert b"1 queued" in page.content
    assert b"queued hello" in page.content

    from bs4 import BeautifulSoup

    card = BeautifulSoup(page.content, "html.parser").find(id="queue-card")
    assert card is not None
    cancel_form = card.select_one("form.webui-queue-row")
    # The view returns the whole card, so the cancel form replaces the card.
    assert cancel_form["hx-target"] == "#queue-card"
    assert cancel_form["hx-swap"] == "outerHTML"

    response = client.post(
        reverse("webui:queue_action", args=[session.pk]),
        {"action": "cancel", "call_id": call.pk},
    )
    assert response.status_code == 200
    assert not AgentTaskCall.objects.filter(pk=call.pk).exists()
    assert b"queued hello" not in response.content


@pytest.mark.django_db
def test_composer_footer_swap_targets_itself_not_thread(client):
    """The footer sits inside the composer form, which sets ``hx-target="#thread-inner"``.

    ``hx-target`` is inherited, so an SSE refresh without its own target would
    replace the whole thread with the footer markup and make the chat disappear.
    """
    from server.models.sessions.session import SessionModel

    session = SessionModel.objects.create(name="footer-target")

    footer = client.get(reverse("webui:chat_composer_footer", args=[session.pk]))
    assert footer.status_code == 200
    footer_content = footer.content.decode()
    assert 'id="composer-footer"' in footer_content
    assert 'hx-target="this"' in footer_content

    page = client.get(reverse("webui:chat", args=[session.pk]))
    assert page.status_code == 200
    page_content = page.content.decode()
    assert 'class="composer-box webui-composer"' in page_content
    assert 'hx-target="#thread-inner"' in page_content
    assert 'hx-target="this"' in page_content
    # The clear-on-success check must key off this send's own error marker, not
    # any historical error card in the conversation.
    assert "#thread [data-send-error]" in page_content
    assert "#thread .webui-error" not in page_content
    # The clear-on-send handler must only fire for the form's own request:
    # htmx:afterRequest bubbles from descendants inside the form (the SSE
    # composer-actions refresh on every task-call event, config picker
    # posts), and an unguarded ``this.reset()`` wiped the unsent draft on
    # every busy-state refresh while a chat was active.
    assert "event.detail.elt === this" in page_content


@pytest.mark.django_db
def test_guardrail_approval_and_deny_call_scheduler(client):
    from unittest.mock import patch

    from server.models.enums.task_enums import TaskCallStatusDetail

    session, version = _session_with_version("approval")
    call = _task_call(
        session,
        version,
        detail=TaskCallStatusDetail.HALTED_APPROVAL,
        name="run_shell",
        args={"command": "ls", "guardrail_reason": "write access"},
    )

    page = client.get(reverse("webui:chat", args=[session.pk]))
    assert b"Commands awaiting approval" in page.content
    assert b"run_shell" in page.content

    with patch("runtime.tasks.call_scheduler.CallScheduler.approve_taskcall") as approve:
        response = client.post(
            reverse("webui:call_action", args=[call.pk]),
            {"action": "approve"},
        )
    assert response.status_code == 200
    approve.assert_called_once_with(call.pk)

    with patch("runtime.tasks.call_scheduler.CallScheduler.deny_taskcall") as deny:
        client.post(
            reverse("webui:call_action", args=[call.pk]),
            {"action": "deny", "feedback": "not now"},
        )
    deny.assert_called_once_with(call.pk, feedback="not now")


@pytest.mark.django_db
def test_question_card_answers_single_select(client):
    from unittest.mock import patch

    from server.models.enums.task_enums import TaskCallStatusDetail

    session, version = _session_with_version("question")
    call = _task_call(
        session,
        version,
        detail=TaskCallStatusDetail.HALTED_APPROVAL,
        name="ask_user",
        args={
            "questions": [
                {
                    "question": "Pick one",
                    "header": "Choice",
                    "options": [
                        {"label": "Alpha", "description": "first"},
                        {"label": "Beta", "description": "second"},
                    ],
                    "multiSelect": False,
                }
            ]
        },
    )

    page = client.get(reverse("webui:chat", args=[session.pk]))
    assert b"Questions for you" in page.content
    assert b"Pick one" in page.content

    with patch("runtime.tasks.call_scheduler.CallScheduler.answer_question_call") as answer:
        response = client.post(
            reverse("webui:call_action", args=[call.pk]),
            {"action": "answer", "qidx": "0", "option": "1"},
        )
    assert response.status_code == 200
    answer.assert_called_once_with(call.pk, {"Pick one": "Beta"})


@pytest.mark.django_db
def test_turn_approval_resets_counters_and_dispatches(client):
    from unittest.mock import MagicMock, patch

    from server.models.message import Message
    from server.models.sessions.session import SessionModel

    session, version = _session_with_version("turn-limit")
    Message.objects.create(session=session, session_version=version, role="assistant")

    runtime = MagicMock()
    runtime.needs_approval.return_value = False
    runtime.current_unattended_turn_count = 0
    runtime.max_unattended_turns = 0
    runtime.aimodel = None
    task = MagicMock()
    runtime.get_task.return_value = task

    with patch.object(SessionModel, "get_runtime", return_value=runtime):
        response = client.post(
            reverse("webui:turn_approval", args=[session.pk]),
            {"action": "approve"},
        )
    assert response.status_code == 200
    runtime.reset_turn_count.assert_called_once()
    runtime.reset_unattended_turn_count.assert_called_once()
    task.delay.assert_called_once()


@pytest.mark.django_db
def test_chat_thread_scroll_container_stays_outside_the_swapped_component(client):
    """SSE thread refetches must not replace #thread itself.

    The scroll container is stable across swaps; the chat-thread component only
    replaces the rows inside it.  That keeps scrollTop, momentum and the user's
    wheel/touch gesture alive while one controller anchors the viewport.
    """
    from server.models.message import Message

    session, version = _session_with_version("stable-thread")
    Message.objects.create(session=session, session_version=version, role="user")

    page = client.get(reverse("webui:chat", args=[session.pk]))
    assert page.status_code == 200
    body = page.content.decode()
    thread_pos = body.find('<div id="thread" class="messages">')
    component_pos = body.find('data-component="chat-thread"')
    assert thread_pos != -1
    assert component_pos > thread_pos

    component = client.get(
        reverse("webui:component", args=["chat-thread", session.pk]),
        {"render": "htmx"},
    )
    component_body = component.content.decode()
    assert component.status_code == 200
    assert 'data-component="chat-thread"' in component_body
    assert 'id="thread-inner"' in component_body
    assert 'id="thread"' not in component_body


@pytest.mark.django_db
def test_thread_fragment_full_page_and_load_older(client):
    from server.models.message import Message

    session, version = _session_with_version("paging")
    for index in range(3):
        Message.objects.create(
            session=session, session_version=version, role="user"
        )

    fragment = client.get(
        reverse("webui:thread", args=[session.pk]),
        {"limit": "1"},
    )
    assert b'id="thread-inner"' in fragment.content
    assert b"Load older messages" in fragment.content

    full = client.get(
        reverse("webui:thread", args=[session.pk]),
        {"limit": "2", "full": "1"},
    )
    assert b'id="thread"' in full.content
    # "Load older" fetches one fixed-size page (DEFAULT_LIMIT) below the oldest
    # displayed message, so it passes that message pk as the cursor.
    assert b"?before=" in full.content
    assert b"&amp;limit=120" in full.content


@pytest.mark.django_db
def test_thread_older_returns_only_the_older_page(client):
    from server.models.message import Message

    session, version = _session_with_version("older-paging")
    messages = [
        Message.objects.create(session=session, session_version=version, role="user")
        for _ in range(3)
    ]
    newest, middle, oldest = messages[2], messages[1], messages[0]

    response = client.get(
        reverse("webui:thread_older", args=[session.pk]),
        {"before": newest.pk, "limit": "1"},
    )
    assert response.status_code == 200
    content = response.content
    assert b"Older messages loaded" in content
    # Only the page below the cursor is rendered, and the next cursor is the
    # oldest row of that page.
    assert f'data-pk="{middle.pk}"'.encode() in content
    assert f'data-pk="{oldest.pk}"'.encode() not in content
    assert f'?before={middle.pk}'.encode() in content

    last = client.get(
        reverse("webui:thread_older", args=[session.pk]),
        {"before": middle.pk, "limit": "1"},
    )
    assert last.status_code == 200
    assert f'data-pk="{oldest.pk}"'.encode() in last.content
    # Nothing older remains, so no fresh control is emitted.
    assert b"webui-load-older-btn" not in last.content


@pytest.mark.django_db
def test_panel_todos_tab_renders(client):
    session, _version = _session_with_version("todos")
    response = client.get(reverse("webui:chat_panel_tab", args=[session.pk, "todos"]))
    assert response.status_code == 200
    assert b"todo_append" in response.content


@pytest.mark.django_db
def test_chat_page_panel_tabs_swap_the_whole_body(client):
    """Tab clicks must replace #chat-panel-body, not just its children.

    htmx caches an element's request URL when it processes the node. Patching
    hx-get in place therefore left SSE refreshes pointed at the tab that was
    rendered with the page, so the panel snapped back to Details.
    """
    from bs4 import BeautifulSoup

    session, _version = _session_with_version("panel-tab-swap")
    page = client.get(reverse("webui:chat", args=[session.pk]))
    soup = BeautifulSoup(page.content, "html.parser")
    tabs = soup.select("button.webui-panel-tab")
    assert tabs
    for tab in tabs:
        assert tab.get("hx-target") == "#chat-panel-body"
        assert tab.get("hx-swap") == "outerHTML"
        assert "/panel/" in tab.get("hx-get") and tab["hx-get"].endswith("/body")


@pytest.mark.django_db
def test_panel_body_carries_the_visible_tab_refresh_url(client):
    from bs4 import BeautifulSoup

    session, _version = _session_with_version("panel-body-tab")
    expected = reverse("webui:chat_panel_tab", args=[session.pk, "settings"])
    response = client.get(
        reverse("webui:chat_panel_body", args=[session.pk, "settings"])
    )
    assert response.status_code == 200
    body = BeautifulSoup(response.content, "html.parser").find(id="chat-panel-body")
    assert body is not None
    assert body.get("hx-get") == expected
    assert "AgentTaskCall.session" in (body.get("hx-trigger") or "")
    disinherit = (body.get("hx-disinherit") or "").split()
    assert {"hx-target", "hx-swap", "hx-sync"} <= set(disinherit)
    assert "hx-boost" not in disinherit
    assert b'id="settings-name"' in response.content


@pytest.mark.django_db
def test_panel_body_revisit_is_never_answered_204(client):
    """Re-selecting a visited tab must always swap, even if unchanged.

    The panel-body endpoint is only fetched by explicit tab clicks. A
    conditional GET answered 204 (render_fragment's ETag optimisation)
    made htmx skip the swap, so once every tab had been opened once no
    tab could be selected again until its content changed.
    """
    session, _version = _session_with_version("panel-body-revisit")
    url = reverse("webui:chat_panel_body", args=[session.pk, "settings"])
    first = client.get(url)
    assert first.status_code == 200
    etag = first.headers.get("ETag") or '"stale"'
    second = client.get(
        url,
        HTTP_IF_NONE_MATCH=etag,
        HTTP_X_AGENTONE_ETAG="1",
    )
    assert second.status_code == 200
    assert b'id="chat-panel-body"' in second.content
    assert b'id="settings-name"' in second.content


@pytest.mark.django_db
def test_history_filters_are_one_form_and_can_clear_resolved_view(client):
    """All history controls belong to one form so a toggle keeps every filter.

    ``resolved_view`` defaults to true server-side, so the form sends an
    explicit false (hidden input) for the unchecked case; the checkbox follows
    it because QueryDict.get() returns the last value.
    """
    from bs4 import BeautifulSoup

    session, _version = _session_with_version("history-filters")
    response = client.get(reverse("webui:chat_panel_tab", args=[session.pk, "history"]))
    assert response.status_code == 200
    soup = BeautifulSoup(response.content, "html.parser")
    form = soup.find(id="history-filters")
    assert form is not None
    assert form.get("hx-get") == reverse(
        "webui:chat_panel_tab", args=[session.pk, "history"]
    )
    assert form.get("hx-target") == "#chat-panel-body"
    assert form.get("hx-swap") == "innerHTML"
    assert form.get("hx-trigger") == "submit, change"
    # No duplicate q field and no CSRF token on a GET form.
    assert len(form.select('input[name="q"]')) == 1
    assert not form.select('input[name="csrfmiddlewaretoken"]')
    hidden = form.select_one('input[type="hidden"][name="resolved_view"]')
    assert hidden is not None and hidden["value"] == "false"
    for name in ("resolved_view", "include_hidden", "include_subsessions"):
        boxes = form.select(f'input[type="checkbox"][name="{name}"]')
        assert len(boxes) == 1
        assert not boxes[0].get("hx-include")


@pytest.mark.django_db
def test_panel_body_unknown_tab_falls_back_to_details(client):
    from bs4 import BeautifulSoup

    session, _version = _session_with_version("panel-body-fallback")
    response = client.get(
        reverse("webui:chat_panel_body", args=[session.pk, "nope"])
    )
    assert response.status_code == 200
    body = BeautifulSoup(response.content, "html.parser").find(id="chat-panel-body")
    assert body.get("hx-get") == reverse(
        "webui:chat_panel_tab", args=[session.pk, "details"]
    )


@pytest.mark.django_db
def test_missing_legacy_session_panel_tabs_render(client, tmp_path):
    from server.models.sessions.session_version import SessionVersionModel
    from server.models.workspace import WorkspaceModel

    session, _version = _session_with_version("right-panel-parity")
    workspace = WorkspaceModel.objects.create(
        name="panel-workspace",
        path=str(tmp_path),
        agentone_dir=str(tmp_path / ".agentone"),
    )
    (tmp_path / "folder").mkdir()
    (tmp_path / "example.txt").write_text("contents")

    version = session.latest_session_version
    SessionVersionModel.objects.filter(pk=version.pk).update(workspace=workspace)

    for tab in ("workspace", "settings", "capabilities", "calls"):
        response = client.get(
            reverse("webui:chat_panel_tab", args=[session.pk, tab])
        )
        assert response.status_code == 200
    workspace_panel = client.get(
        reverse("webui:chat_panel_tab", args=[session.pk, "workspace"])
    )
    assert b"example.txt" in workspace_panel.content
    assert b"folder" in workspace_panel.content

    outside = tmp_path.parent / "outside-panel-file.txt"
    outside.write_text("must not be shown")
    escaped = client.get(
        reverse("webui:chat_panel_tab", args=[session.pk, "workspace"]),
        {"path": "../outside-panel-file.txt"},
    )
    assert b"must not be shown" not in escaped.content
    assert b"Directory is unavailable." in escaped.content


@pytest.mark.django_db
def test_workspace_detail_browses_files_and_blocks_escape(client, tmp_path):
    from server.models.workspace import WorkspaceModel

    workspace_path = tmp_path / "workspace"
    workspace_path.mkdir()
    nested = workspace_path / "folder"
    nested.mkdir()
    (nested / "example.txt").write_text("contents")
    workspace = WorkspaceModel.objects.create(
        name="workspace-files",
        path=str(workspace_path),
        agentone_dir=str(workspace_path / ".agentone"),
    )

    response = client.get(reverse("webui:workspace", args=[workspace.pk]))
    assert response.status_code == 200
    assert b'class="webui-entity-layout"' in response.content
    assert b'class="webui-entity-assistant rightbar" id="entity-assistant-panel"' in response.content
    assert b"example.txt" not in response.content
    assert b"folder/" in response.content

    nested_response = client.get(
        reverse("webui:workspace", args=[workspace.pk]),
        {"files": "folder"},
    )
    assert nested_response.status_code == 200
    assert b"example.txt" in nested_response.content

    outside = tmp_path / "outside.txt"
    outside.write_text("must not be shown")
    escaped = client.get(
        reverse("webui:workspace", args=[workspace.pk]),
        {"files": "../outside.txt"},
    )
    assert b"must not be shown" not in escaped.content
    assert b"Directory is unavailable." in escaped.content


@pytest.mark.django_db
def test_workspace_folder_tree_is_shared_by_chat_panel_and_detail(client, tmp_path):
    """Both surfaces render one tree partial; folders lazy-load their children."""
    from bs4 import BeautifulSoup
    from server.models.sessions.session_version import SessionVersionModel
    from server.models.workspace import WorkspaceModel

    session, _version = _session_with_version("shared-folder-tree")
    workspace_path = tmp_path / "tree-workspace"
    (workspace_path / "folder" / "nested").mkdir(parents=True)
    (workspace_path / "folder" / "example.txt").write_text("contents")
    workspace = WorkspaceModel.objects.create(
        name="tree-workspace",
        path=str(workspace_path),
        agentone_dir=str(workspace_path / ".agentone"),
    )
    SessionVersionModel.objects.filter(pk=session.latest_session_version.pk).update(
        workspace=workspace
    )

    panel = BeautifulSoup(
        client.get(reverse("webui:chat_panel_tab", args=[session.pk, "workspace"])).content,
        "html.parser",
    )
    detail = BeautifulSoup(
        client.get(reverse("webui:workspace", args=[workspace.pk])).content,
        "html.parser",
    )
    expected_target = {"panel": "#chat-panel-body", "page": "#workspace-directory"}
    for soup, surface in ((panel, "panel"), (detail, "page")):
        browser = soup.select_one(".dt-browser")
        assert browser is not None
        crumb = browser.select_one(".dt-crumbs .dt-crumb")
        assert crumb is not None
        # Controls name their own target; hosts no longer leak hx-target/hx-swap.
        assert crumb["hx-target"] == expected_target[surface]
        assert crumb["hx-swap"] == "innerHTML"
        refresh = browser.select_one(".dt-actions button")
        assert refresh["hx-target"] == expected_target[surface]
        folder = browser.select_one("details.dt-folder")
        assert folder is not None
        assert folder["hx-trigger"] == "toggle once"
        assert folder["hx-target"] == "find .dt-children"
        assert reverse("webui:workspace_directory_children", args=[workspace.pk]) in folder["hx-get"]
        assert f"surface={surface}" in folder["hx-get"]
        # Children are lazy: the file lives inside the collapsed folder.
        assert "example.txt" not in str(browser)

    assert "hx-target" not in panel.select_one(".dt-host-panel").attrs
    assert "hx-target" not in detail.select_one("#workspace-directory").attrs

    children = client.get(
        reverse("webui:workspace_directory_children", args=[workspace.pk]),
        {"path": "folder", "surface": "panel"},
    )
    assert children.status_code == 200
    assert b"example.txt" in children.content
    child_soup = BeautifulSoup(children.content, "html.parser")
    nested = child_soup.select_one("details.dt-folder")
    assert nested is not None
    assert "surface=panel" in nested["hx-get"]

    outside = tmp_path / "outside.txt"
    outside.write_text("must not be shown")
    escaped = client.get(
        reverse("webui:workspace_directory_children", args=[workspace.pk]),
        {"path": "../outside.txt", "surface": "page"},
    )
    assert b"must not be shown" not in escaped.content
    assert b"Directory is unavailable." in escaped.content


@pytest.mark.django_db
def test_workspace_manager_reports_missing_agent(client, tmp_path):
    from server.models.workspace import WorkspaceModel

    workspace = WorkspaceModel.objects.create(
        name="workspace-manager",
        path=str(tmp_path),
        agentone_dir=str(tmp_path / ".agentone"),
    )
    response = client.post(
        reverse("webui:workspace_manager_open", args=[workspace.pk])
    )
    assert response.status_code == 302
    assert response["Location"].endswith("?error=manager-agent")


def test_agent_capabilities_preserve_disallowed_names():
    from types import SimpleNamespace

    from webui.features.agents.views import _capability_sections

    values = {
        "toolNames": ["shell", "read"],
        "disallowedToolNames": ["shell"],
        "taskNames": ["build"],
        "disallowedTaskNames": [],
    }
    version = SimpleNamespace(resolve_setting=lambda name: values.get(name, []))
    sections = _capability_sections(version)
    tools = {row["name"]: row["allowed"] for row in sections[0]["rows"]}
    assert tools == {"read": True, "shell": False}
    assert sections[1]["rows"] == [{"name": "build", "allowed": True}]


@pytest.mark.django_db
def test_collection_detail_lists_derived_flows(client):
    from server.models.collections.data_collection import DataCollection

    source = DataCollection.objects.create(name="upstream-flow", collection_type="stream")
    derived = DataCollection.objects.create(
        name="downstream-flow",
        collection_type="set",
        sources=[{"type": "stream", "stream": source.name}],
    )
    response = client.get(reverse("webui:collection", args=[source.pk]))
    assert response.status_code == 200
    assert b"downstream-flow" in response.content
    assert reverse("webui:collection", args=[derived.pk]).encode() in response.content


@pytest.mark.django_db
def test_entity_assistant_launch_creates_scoped_chat(client, monkeypatch):
    from server.models.agents.agent import AgentModel
    from server.models.agents.agent_version import AgentVersionModel
    from server.models.sessions.session import SessionModel
    from webui.core import assistants

    subject = AgentModel.objects.create(name="assistant-target")
    assistant = AgentModel.objects.create(name="AgentOne")
    version = AgentVersionModel.objects.create(agent=assistant, version_number=1)
    AgentModel.objects.filter(pk=assistant.pk).update(latest_agent_version=version)
    monkeypatch.setattr(
        assistants,
        "_assistant_scope",
        lambda kind, item: ("AgentOne", None, None),
    )

    response = client.post(
        reverse("webui:entity_assistant_open", args=["agent", subject.pk])
    )
    assert response.status_code == 302
    assert response["Location"].startswith("/app/chat/")
    assert SessionModel.objects.filter(
        latest_session_version__agent=assistant,
        name__startswith="Agent Assistant - assistant-target",
    ).exists()

    embedded = client.post(
        reverse("webui:entity_assistant_open", args=["agent", subject.pk]),
        HTTP_HX_REQUEST="true",
    )
    assert embedded.status_code == 200
    assert b'id="entity-assistant-panel"' in embedded.content
    # The panel uses the same chat components as the main chat view.
    assert b'data-component="chat-thread"' in embedded.content
    assert b'data-component="chat-composer"' in embedded.content
    assert b'hx-target="#thread-inner"' in embedded.content
    assert b"sse:Message.session:" in embedded.content


@pytest.mark.django_db
def test_assistant_chat_gets_one_time_context_notice(client, monkeypatch):
    """New rightbar chats pin a notice naming the page and expected scope."""
    from server.models.agents.agent import AgentModel
    from server.models.agents.agent_version import AgentVersionModel
    from server.models.enums.message_enums import MessageType
    from server.models.message import Message
    from server.models.sessions.session import SessionModel
    from webui.core import assistants

    subject = AgentModel.objects.create(name="notice-target")
    assistant = AgentModel.objects.create(name="AgentOne")
    version = AgentVersionModel.objects.create(agent=assistant, version_number=1)
    AgentModel.objects.filter(pk=assistant.pk).update(latest_agent_version=version)
    monkeypatch.setattr(
        assistants,
        "_assistant_scope",
        lambda kind, item: ("AgentOne", None, None),
    )

    for _ in range(2):
        response = client.post(
            reverse("webui:entity_assistant_open", args=["agent", subject.pk])
        )
        assert response.status_code == 302

    session = SessionModel.objects.filter(
        name__startswith="Agent Assistant - notice-target"
    ).first()
    assert session is not None
    notices = Message.objects.filter(
        session=session, message_type=MessageType.SYSTEM_NOTICE
    )
    assert notices.count() == 1
    text = notices.first().parts.first().content.get()
    assert "Agent detail" in text
    assert f"/app/agents/{subject.pk}" in text
    assert f"Record in focus: notice-target (agent id={subject.pk})" in text
    assert 'admin_tool(scope="agents", action="help")' in text
    assert "not a permission boundary" in text
    assert "Prefer read-only inspection" in text
    assert "project_pk" in text


@pytest.mark.django_db
def test_overview_notice_gives_collection_level_instructions(client, monkeypatch):
    """Dashboard notices describe how to resolve targets, not raw metadata."""
    from server.models.agents.agent import AgentModel
    from server.models.agents.agent_version import AgentVersionModel
    from server.models.enums.message_enums import MessageType
    from server.models.message import Message
    from webui.core import assistants

    assistant = AgentModel.objects.create(name="AgentOne")
    version = AgentVersionModel.objects.create(agent=assistant, version_number=1)
    AgentModel.objects.filter(pk=assistant.pk).update(latest_agent_version=version)
    monkeypatch.setattr(
        assistants,
        "_overview_scope",
        lambda kind, project: ("AgentOne", None, None),
    )

    response = client.post(reverse("webui:assistant_overview_open", args=["cronjobs"]))
    assert response.status_code == 200

    notice = Message.objects.filter(
        message_type=MessageType.SYSTEM_NOTICE,
        parts__content__content__contains="Cron dashboard",
    ).first()
    assert notice is not None
    text = notice.parts.first().content.get()
    assert "No single record is selected" in text
    assert "collection-level view" in text
    assert 'admin_tool(scope="cronjobs", action="help")' in text
    assert "Subject: global" not in text
    assert "not a permission boundary" in text


@pytest.mark.django_db
def test_assistant_sessions_exclude_forks(monkeypatch):
    """Forks inherit the assistant scope but are not assistant conversations."""
    from server.models.agents.agent import AgentModel
    from server.models.agents.agent_version import AgentVersionModel
    from server.models.enums.session_enums import SessionType
    from server.models.sessions.session import SessionModel
    from server.models.sessions.session_version import SessionVersionModel
    from webui.core import assistants

    assistant = AgentModel.objects.create(name="fork-scope-agent")
    version = AgentVersionModel.objects.create(agent=assistant, version_number=1)
    AgentModel.objects.filter(pk=assistant.pk).update(latest_agent_version=version)

    root = SessionModel.objects.create(name="fork-scope-chat")
    fork = SessionModel.objects.create(
        name="fork-scope-chat:auto-title",
        parent_session=root,
        session_type=SessionType.SUBTASK_HOOK,
    )
    # A scoped assistant chat may itself be a subsession child — keep it.
    child_chat = SessionModel.objects.create(
        name="fork-scope-subsession-chat",
        parent_session=root,
        session_type=SessionType.SUBSESSION,
    )
    for session in (root, fork, child_chat):
        sv = SessionVersionModel.objects.create(
            session=session, agent=assistant, pinned_agent_version=version, version_number=1
        )
        SessionModel.objects.filter(pk=session.pk).update(latest_session_version=sv)

    sessions = assistants._sessions_for_scope("fork-scope-agent", None, None)
    assert {session.pk for session in sessions} == {root.pk, child_chat.pk}

    monkeypatch.setattr(
        assistants,
        "_assistant_scope",
        lambda kind, item: ("fork-scope-agent", None, None),
    )
    context = assistants.assistant_panel_context("agent", assistant)
    assert context["assistant_session"].pk == child_chat.pk
    assert {session.pk for session in context["assistant_sessions"]} == {
        root.pk,
        child_chat.pk,
    }


@pytest.mark.django_db
def test_overview_pages_render_embedded_assistant_panels(client, monkeypatch):
    from webui.core import assistants

    assistant_names = {kind: "AgentOne" for kind in (
        "dashboard", "agents", "projects", "workspaces", "cronjobs", "workitems",
    )}
    monkeypatch.setattr(
        assistants,
        "_overview_scope",
        lambda kind, project: (assistant_names[kind], project, None),
    )
    monkeypatch.setattr(assistants, "_sessions_for_scope", lambda *_args: [])

    for path in (
        reverse("webui:dashboard"),
        reverse("webui:agents"),
        reverse("webui:projects"),
        reverse("webui:workspaces"),
        reverse("webui:cron"),
        reverse("webui:workitems"),
    ):
        response = client.get(path)
        assert response.status_code == 200, path
        assert b'id="entity-assistant-panel"' in response.content, path
        _assert_panel_is_rightbar(response.content, path)


@pytest.mark.django_db
def test_workitems_overview_assistant_preserves_project_scope(client, monkeypatch):
    from server.models.project import Project
    from webui.core import assistants

    project = Project.objects.create(name="Assistant project scope")
    monkeypatch.setattr(
        assistants,
        "_overview_scope",
        lambda _kind, requested_project: (
            "AgentOne",
            requested_project,
            None,
        ),
    )
    monkeypatch.setattr(assistants, "_sessions_for_scope", lambda *_args: [])

    response = client.get(
        reverse("webui:workitems"),
        {"project": project.pk},
    )
    assert response.status_code == 200
    assert b'hx-post="/app/assistant/overview/workitems/open"' in response.content
    assert (
        f'<input type="hidden" name="project" value="{project.pk}">'.encode()
        in response.content
    )


@pytest.mark.django_db
def test_provider_and_model_insight_details_render(client):
    from server.models.providers.ai_model_offering import AiModelOffering as AiModel
    from server.models.providers.api_provider import ApiProvider

    provider = ApiProvider.objects.create(
        name="Insight Provider",
        url="https://provider.example",
        limit_request_per_minute=12,
    )
    model = AiModel.objects.create(
        api_provider=provider,
        name="Insight Model",
        provider_model_id="model-v1",
        context_length=12345,
        supports_tool_call=True,
    )
    # This fixture has neither keys nor free offerings; opt into the rows that
    # the new default filters hide.
    providers = client.get(
        reverse("webui:insights_tab", args=["providers"]), {"show_keyless": "1"}
    )
    models = client.get(
        reverse("webui:insights_tab", args=["models"]),
        {"show_no_key": "1", "hide_nonfree": "0"},
    )
    assert providers.status_code == models.status_code == 200
    assert b"Insight Provider" in providers.content
    assert b"12 RPM" in providers.content
    assert f"#model-{model.pk}".encode() in providers.content
    assert b"Insight Model" in models.content
    assert f"#provider-{provider.pk}".encode() in models.content
    model_detail = client.get(reverse("webui:model_detail", args=[model.pk]))
    provider_detail = client.get(reverse("webui:provider_detail", args=[provider.pk]))
    assert model_detail.status_code == provider_detail.status_code == 200
    assert reverse("webui:model_probe", args=[model.pk]).encode() in model_detail.content
    assert b"Insight Provider" in provider_detail.content


@pytest.mark.django_db
def test_probe_controls_link_to_last_test_session(client, monkeypatch):
    import importlib

    from server.models.providers.ai_model_offering import AiModelOffering as AiModel
    from server.models.providers.api_provider import ApiProvider

    probe_module = importlib.import_module("server.tasks.probe_model")
    provider = ApiProvider.objects.create(name="Linked Test Provider")
    model = AiModel.objects.create(
        api_provider=provider,
        name="Linked Test Model",
        provider_model_id="linked",
    )
    monkeypatch.setattr(
        "runtime.test_run.latest_test_session_pks", lambda _pks: {model.pk: 41}
    )
    monkeypatch.setattr(
        "runtime.test_run.latest_test_session_pk", lambda _pk: 41
    )
    monkeypatch.setattr(
        "runtime.test_run.latest_provider_test_session_pk", lambda _pk: 42
    )
    monkeypatch.setattr(probe_module, "get_cached_result", lambda _pk: None)
    monkeypatch.setattr(probe_module, "is_running", lambda _pk: False)
    monkeypatch.setattr(
        "webui.features.settings.views._provider_probe", lambda _provider: None
    )

    model_detail = client.get(reverse("webui:model_detail", args=[model.pk]))
    provider_detail = client.get(reverse("webui:provider_detail", args=[provider.pk]))
    model_status = client.get(reverse("webui:model_probe_status", args=[model.pk]))
    provider_probe = client.get(
        reverse("webui:settings_provider_probe", args=[provider.pk])
    )

    assert reverse("webui:chat", args=[41]).encode() in model_detail.content
    assert reverse("webui:chat", args=[42]).encode() in provider_detail.content
    assert reverse("webui:chat", args=[41]).encode() in model_status.content
    assert reverse("webui:chat", args=[42]).encode() in provider_probe.content


@pytest.mark.django_db
def test_model_probe_dispatches_specific_model(client, monkeypatch):
    import importlib

    from django.core.cache import cache

    from server.models.providers.ai_model_offering import AiModelOffering as AiModel
    from server.models.providers.api_provider import ApiProvider
    probe_module = importlib.import_module("server.tasks.probe_model")

    provider = ApiProvider.objects.create(name="Model Probe Provider")
    model = AiModel.objects.create(
        api_provider=provider,
        name="Model Probe Target",
        provider_model_id="target",
    )
    dispatched = []

    class FakeTask:
        @staticmethod
        def delay(model_pk):
            dispatched.append(model_pk)

    monkeypatch.setattr(probe_module, "probe_model", FakeTask())
    monkeypatch.setattr(probe_module, "get_cached_result", lambda _pk: None)
    monkeypatch.setattr(probe_module, "is_running", lambda _pk: False)
    response = client.post(
        reverse("webui:model_probe", args=[model.pk]),
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 200
    assert b"Testing Model Probe Target" in response.content
    assert dispatched == [model.pk]
    cache.delete(f"webui:probe:model-requested:{model.pk}")


@pytest.mark.django_db
def test_chat_todo_controls_save_auto_state_and_clear(client, monkeypatch):
    from server.models.sessions.session import SessionModel

    session, _version = _session_with_version("todo-controls")
    state = {}
    cleared = []

    class Anchor:
        @staticmethod
        def delay(**kwargs):
            cleared.append(kwargs)

    class FakeRuntime:
        @staticmethod
        def _set_session_setting(name, value):
            state[name] = value

        @staticmethod
        def get_task(name):
            return Anchor() if name == "todolist_action" else None

        @staticmethod
        def get_tool(_name):
            return None

    monkeypatch.setattr(SessionModel, "get_runtime", lambda self: FakeRuntime())
    endpoint = reverse("webui:chat_todo_action", args=[session.pk])
    assert client.post(endpoint, {"action": "auto"}).status_code == 302
    assert state["todo_auto_process"] is True
    assert client.post(endpoint, {"action": "pause"}).status_code == 302
    assert state["todo_auto_process"] is False
    assert client.post(endpoint, {"action": "clear"}).status_code == 302
    assert cleared == [{"action": "clear"}]
    assert client.post(endpoint, {"action": "unknown"}).status_code == 400


@pytest.mark.django_db
def test_chat_call_cancel_is_limited_to_session(client, monkeypatch):
    from server.models.enums.task_enums import TaskCallStatusDetail
    from server.tasks import recovery_scheduler

    session, version = _session_with_version("call-cancel")
    call = _task_call(session, version, detail=TaskCallStatusDetail.WAITING_QUEUE)
    cancelled = []
    monkeypatch.setattr(
        recovery_scheduler, "_force_end_call", lambda target: cancelled.append(target.pk)
    )
    response = client.post(
        reverse("webui:call_cancel", args=[session.pk, call.pk])
    )
    assert response.status_code == 302
    assert cancelled == [call.pk]


@pytest.mark.django_db
def test_chat_setting_override_and_reset(client):
    session, _version = _session_with_version("right-panel-settings")
    endpoint = reverse("webui:chat_setting", args=[session.pk])

    saved = client.post(endpoint, {"name": "max_turns", "value": "5"})
    assert saved.status_code == 200
    assert b'value="5"' in saved.content
    session.refresh_from_db()
    assert session.latest_session_version.session_settings.max_turns == 5

    reset = client.post(endpoint, {"name": "max_turns", "action": "reset"})
    assert reset.status_code == 200
    session.refresh_from_db()
    assert session.latest_session_version.session_settings.max_turns is None

    invalid = client.post(endpoint, {"name": "reasoning_effort", "value": "invalid"})
    assert invalid.status_code == 400


@pytest.mark.django_db
def test_chat_settings_panel_is_grouped_and_autosaves(client):
    session, _version = _session_with_version("settings-layout")
    response = client.get(
        reverse("webui:chat_panel_tab", args=[session.pk, "settings"])
    )
    assert response.status_code == 200
    for title in (b"Behavior", b"Limits", b"Compaction", b"Access", b"Prompts"):
        assert title in response.content
    # The redesign removed the scattered per-field Save buttons.
    assert b">Save<" not in response.content
    assert b"webui-form-row" in response.content

    renamed = client.post(
        reverse("webui:chat_config", args=[session.pk]),
        {"panel": "settings", "name": "renamed-session"},
        HTTP_HX_REQUEST="true",
    )
    assert renamed.status_code == 200
    session.refresh_from_db()
    assert session.name == "renamed-session"
    assert session.name_is_auto is False


@pytest.mark.django_db
def test_chat_capabilities_panel_uses_chips(client):
    session, _version = _session_with_version("capabilities-layout")
    response = client.get(
        reverse("webui:chat_panel_tab", args=[session.pk, "capabilities"])
    )
    assert response.status_code == 200
    assert b"webui-panel-card" in response.content
    assert b"webui-chip-wrap" in response.content
    assert b"Effective for this session" in response.content


@pytest.mark.django_db
def test_insights_script_is_loaded_by_the_shared_layout(client):
    """The providers rightbar controller must exist before boosted navigation.

    htmx swaps only <body> on a boosted link click, so a script declared in a
    page's head block never runs when the table is reached from another page.
    Loading it from layout/base.html keeps row clicks working on first visit.
    """
    for route in ("webui:chats", "webui:settings"):
        response = client.get(reverse(route))
        assert response.status_code == 200
        assert b"webui/insights.js" in response.content, route


@pytest.mark.django_db
def test_settings_providers_tab_masks_keys(client):
    """The providers table shows key badges (count/masked), not full keys.
    Full masked keys are shown in the provider detail rightbar."""
    from server.models.providers.api_key import ApiKey
    from server.models.providers.api_provider import ApiProvider

    provider = ApiProvider.objects.create(name="Test Provider")
    ApiKey.objects.create(
        api_provider=provider, key="sk-1234567890abcdef", comment="primary"
    )

    response = client.get(reverse("webui:settings_tab", args=["providers"]))
    assert response.status_code == 200
    assert b"Test Provider" in response.content
    # Full key never appears in table
    assert b"sk-1234567890abcdef" not in response.content
    # Table shows an explicit key count plus the key-state badge.
    assert b"key-badge key-ok" in response.content
    assert b'data-sort-key="key" data-sort-value="1"' in response.content
    # Masked key only appears in detail view
    detail = client.get(reverse("webui:provider_detail", args=[provider.pk]))
    assert detail.status_code == 200
    assert b"primary" in detail.content  # key comment shown
    assert b"enabled" in detail.content  # key status shown
    assert b"sk-1234567890abcdef" not in detail.content  # full key still masked


@pytest.mark.django_db
def test_settings_provider_probe_shows_in_status_column(client, monkeypatch):
    """Probe status is shown as a badge in the table's Status column (new UI).
    The polling probe row is only used in the provider detail rightbar."""
    from server.models.providers.api_provider import ApiProvider
    import webui.features.settings.views as settings_views

    provider = ApiProvider.objects.create(name="Probe Provider")
    monkeypatch.setattr(
        settings_views,
        "_provider_probe",
        lambda _provider: {"verdict": "running", "model_pk": 1},
    )

    page = client.get(reverse("webui:settings_tab", args=["providers"]))
    assert page.status_code == 200
    # In the new UI, probe status shows as a badge in the Status column
    # key-badge key-warn with "testing…"
    assert b"key-badge key-warn" in page.content
    assert b"testing" in page.content
    # No separate polling probe row in the table
    assert b'id="provider-probe-%d"' % provider.pk not in page.content
    # The dedicated probe endpoint still exists for the rightbar detail
    fragment = client.get(
        reverse("webui:settings_provider_probe", args=[provider.pk])
    )
    assert fragment.status_code == 200
    assert b'Running a smoke-test turn' in fragment.content


@pytest.mark.django_db
def test_settings_provider_key_add_toggle_delete(client):
    from server.models.providers.api_key import ApiKey
    from server.models.providers.api_provider import ApiProvider

    provider = ApiProvider.objects.create(name="Key Provider")
    add = client.post(
        reverse("webui:settings_provider_key", args=[provider.pk]),
        {"action": "add", "comment": "new", "key": "secret-key"},
    )
    assert add.status_code == 302
    key = ApiKey.objects.get(api_provider=provider, key="secret-key")

    client.post(
        reverse("webui:settings_provider_key", args=[provider.pk]),
        {"action": "toggle", "key_id": key.pk},
    )
    key.refresh_from_db()
    assert key.enabled is False

    client.post(
        reverse("webui:settings_provider_key", args=[provider.pk]),
        {"action": "delete", "key_id": key.pk},
    )
    assert not ApiKey.objects.filter(pk=key.pk).exists()


@pytest.mark.django_db
def test_providers_tables_show_api_key_counts(client):
    """Both providers tables show the configured key count for every row."""
    from server.models.providers.api_key import ApiKey
    from server.models.providers.api_provider import ApiProvider

    builtin = ApiProvider.objects.create(
        name="Builtin Count Provider", default_api_key="env-key"
    )
    ApiKey.objects.create(api_provider=builtin, key="sk-count-one", comment="one")
    ApiKey.objects.create(api_provider=builtin, key="sk-count-two", comment="two")
    ApiProvider.objects.create(name="Empty Count Provider")

    settings_url = reverse("webui:settings_tab", args=["providers"])
    insights_url = reverse("webui:insights_tab", args=["providers"])
    keyless = b"Empty Count Provider"

    # Insights hides keyless providers by default; settings shows them.
    response = client.get(insights_url)
    assert response.status_code == 200
    assert keyless not in response.content
    response = client.get(settings_url)
    assert response.status_code == 200
    assert keyless in response.content

    # Both pages can show every provider and render the keyless row's badge.
    for url, query in (
        (settings_url, {}),
        (insights_url, {"show_keyless": "1"}),
    ):
        response = client.get(url, query)
        content = response.content
        assert keyless in content
        assert b'<span class="key-count" title="Configured API keys">2</span>' in content
        assert b'data-sort-key="key" data-sort-value="2"' in content
        assert b'<span class="key-badge key-builtin">built-in</span>' in content
        assert b'<span class="key-count" title="Configured API keys">0</span>' in content
        assert b'<span class="key-badge key-missing">none</span>' in content

    # Settings can also hide them.
    assert keyless not in client.get(settings_url, {"hide_keyless": "1"}).content


@pytest.mark.django_db
def test_provider_detail_exposes_key_editor(client):
    """The read-only rewrite dropped the key editor; it must be reachable again."""
    from server.models.providers.api_key import ApiKey
    from server.models.providers.api_provider import ApiProvider

    provider = ApiProvider.objects.create(name="Editor Provider")
    detail_url = reverse("webui:provider_detail", args=[provider.pk])
    key_url = reverse("webui:settings_provider_key", args=[provider.pk])

    empty = client.get(detail_url)
    assert empty.status_code == 200
    assert b'name="action" value="add"' in empty.content
    assert b"Paste API key" in empty.content
    assert b"Add key" in empty.content

    key = ApiKey.objects.create(
        api_provider=provider, key="sk-editor-key", comment="editor"
    )
    detail = client.get(detail_url)
    assert b'name="action" value="toggle"' in detail.content
    assert b'name="action" value="delete"' in detail.content
    assert b'name="key_id" value="%d"' % key.pk in detail.content

    added = client.post(
        key_url,
        {"action": "add", "comment": "from-panel", "key": "sk-added-key"},
        HTTP_HX_REQUEST="true",
    )
    assert added.status_code == 200
    assert b"from-panel" in added.content
    assert b"Paste API key" in added.content
    assert ApiKey.objects.filter(api_provider=provider, key="sk-added-key").exists()


@pytest.mark.django_db
def test_provider_detail_models_are_a_sortable_table_with_rank(client):
    from server.models.providers.ai_model import AiModel as CatalogModel
    from server.models.providers.ai_model_offering import AiModelOffering
    from server.models.providers.api_provider import ApiProvider

    provider = ApiProvider.objects.create(name="Table Provider")
    ranked = CatalogModel.objects.create(name="Ranked Model", leaderboard_rank=3)
    unranked = CatalogModel.objects.create(name="Unranked Model")
    AiModelOffering.objects.create(
        api_provider=provider,
        model=ranked,
        name="Ranked Model",
        provider_model_id="Ranked Model",  # identical to the display name
        is_free=True,
    )
    AiModelOffering.objects.create(
        api_provider=provider,
        model=unranked,
        name="Unranked Model",
        provider_model_id="unranked-v1",
        is_free=True,
    )

    content = client.get(reverse("webui:provider_detail", args=[provider.pk])).content
    assert b"data-rp-sortable" in content
    assert b'data-rp-sort="rank" data-rp-sort-type="number" title="Leaderboard rank"' in content
    assert b'data-rp-sort-key="rank" data-rp-sort-value="3">#3<' in content
    assert b'data-rp-sort-key="rank" data-rp-sort-value="">' in content
    # A provider-side id equal to the name is no longer printed a second time.
    assert content.count(b"Ranked Model") == 1
    # A genuinely different provider-side id stays visible.
    assert b'<span class="muted rp-model-id">unranked-v1</span>' in content


@pytest.mark.django_db
def test_provider_detail_hides_disabled_models_until_asked(client):
    from server.models.enums.provider_enums import HealthStatus
    from server.models.providers.ai_model import AiModel as CatalogModel
    from server.models.providers.ai_model_offering import AiModelOffering
    from server.models.providers.api_provider import ApiProvider

    provider = ApiProvider.objects.create(name="Disabled filter")
    live_model = CatalogModel.objects.create(name="Live model")
    dead_model = CatalogModel.objects.create(name="Unavailable model")
    off_model = CatalogModel.objects.create(name="Manifest disabled")
    AiModelOffering.objects.create(
        api_provider=provider, model=live_model, name="Live model", is_free=True
    )
    AiModelOffering.objects.create(
        api_provider=provider,
        model=dead_model,
        name="Unavailable model",
        provider_model_id="gone-v1",
        is_free=True,
        status=HealthStatus.UNAVAILABLE,
        status_reason="404",
    )
    AiModelOffering.objects.create(
        api_provider=provider,
        model=off_model,
        name="Manifest disabled",
        is_free=True,
        enabled=False,
    )
    url = reverse("webui:provider_detail", args=[provider.pk])

    default = client.get(url).content
    assert b"Show disabled models" in default
    assert b'name="show_disabled" value="1" checked' not in default
    assert b"Live model" in default
    assert b"Unavailable model" not in default
    assert b"Manifest disabled" not in default

    shown = client.get(url, {"show_disabled": "1"}).content
    assert b'name="show_disabled" value="1" checked' in shown
    assert b"Live model" in shown
    assert b"Unavailable model" in shown
    assert b"Manifest disabled" in shown
    assert b'>unavailable<' in shown
    assert b'key-missing">disabled' in shown

    assert b"Unavailable model" not in client.get(url, {"show_disabled": "0"}).content


@pytest.mark.django_db
def test_provider_detail_post_forms_preserve_show_disabled(client):
    from server.models.providers.ai_model import AiModel as CatalogModel
    from server.models.providers.ai_model_offering import AiModelOffering
    from server.models.providers.api_provider import ApiProvider

    provider = ApiProvider.objects.create(name="Disabled filter persistence")
    model = CatalogModel.objects.create(name="Unavailable model")
    AiModelOffering.objects.create(
        api_provider=provider, model=model, name="Unavailable model", is_free=True, status="UNAVAILABLE"
    )
    url = reverse("webui:settings_provider_models", args=[provider.pk])

    shown = client.post(
        url,
        {"action": "add", "provider_model_id": "extra", "show_disabled": "1"},
        HTTP_HX_REQUEST="true",
    ).content
    assert b"Unavailable model" in shown

    hidden = client.post(
        url,
        {"action": "add", "provider_model_id": "extra-2", "show_disabled": "0"},
        HTTP_HX_REQUEST="true",
    ).content
    assert b"Unavailable model" not in hidden


# ---------------------------------------------------------------------------
# Composer config, message actions, transcript/export, probe
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_chat_page_renders_composer_config(client):
    from server.models.message import Message
    from server.models.workspace import WorkspaceModel

    WorkspaceModel.objects.create(name="Config Space", path="/tmp/config-space")
    session, version = _session_with_version("config")
    response = client.get(reverse("webui:chat", args=[session.pk]))
    assert response.status_code == 200
    content = response.content
    assert b'id="composer-footer"' in content
    assert b'id="composer-config"' in content
    assert b"data-composer-picker" in content
    assert b"composer-model-chip" in content
    # main.css force-hides `.composer-model-select` for the legacy hidden
    # select; the picker rows must not reuse that class or their names vanish.
    assert b"composer-model-option" in content
    assert b"composer-model-select" not in content
    assert b"data-model-search" in content
    assert b'data-model-filter="favorites"' in content
    assert b"composer-reasoning-chip" in content
    # Agent/workspace are session setup, not model settings: they live in their
    # own strip below the composer, never inside the model picker.
    assert b"Session setup" not in content
    assert b'id="composer-setup"' in content
    assert b"composer-setup-chip" in content

    # Once a message exists, both are pinned for the rest of the session.
    Message.objects.create(session=session, session_version=version, role="user")
    response = client.get(reverse("webui:chat", args=[session.pk]))
    content = response.content
    assert b"data-composer-picker" in content
    assert b"composer-reasoning-chip" in content
    assert b'id="composer-setup"' not in content

    # Live chat state must be refetched on back/forward, not restored stale.
    assert b'hx-history="false"' in response.content
    boosted = client.get(
        reverse("webui:chat", args=[session.pk]), HTTP_HX_REQUEST="true"
    )
    assert b'hx-history="false"' in boosted.content


@pytest.mark.django_db
def test_chat_config_persists_overrides(client, monkeypatch):
    from server.models.sessions.session import SessionModel

    session, _version = _session_with_version("config-post")

    calls = {}

    class FakeRuntime:
        def set_aimodel_by_name(self, name):
            calls["model"] = name

        def set_reasoning_effort(self, value):
            calls["reasoning"] = value

        def set_workspace(self, workspace):
            calls["workspace"] = workspace

    monkeypatch.setattr(SessionModel, "get_runtime", lambda self: FakeRuntime())
    response = client.post(
        reverse("webui:chat_config", args=[session.pk]),
        {"model": "gpt-test", "reasoning": "high", "workspace": ""},
    )
    assert response.status_code == 302
    assert calls == {"model": "gpt-test", "reasoning": "high", "workspace": None}


@pytest.mark.django_db
def test_composer_setup_strip_hides_after_first_message(client):
    from server.models.message import Message

    session, version = _session_with_version("setup-strip")
    response = client.get(reverse("webui:chat_composer_setup", args=[session.pk]))
    assert response.status_code == 200
    content = response.content
    assert b'id="composer-setup"' in content
    assert b"composer-setup-menu--wide" in content
    # A boosted link inside the strip must not inherit its swap target, or
    # "Manage workspaces" renders the workspaces page into the chat.
    assert b'hx-disinherit="hx-target hx-swap"' in content

    # The strip listens for message events and answers empty once the session
    # started; an outerHTML swap then removes it from the chat.
    Message.objects.create(session=session, session_version=version, role="user")
    response = client.get(reverse("webui:chat_composer_setup", args=[session.pk]))
    assert response.status_code == 200
    assert response.content == b""


@pytest.mark.django_db
def test_composer_setup_lists_only_user_visible_agents(client):
    from server.models.agents.agent import AgentModel
    from server.models.agents.agent_version import AgentVersionModel

    def add_agent(name, visibility):
        agent = AgentModel.objects.create(name=name)
        version = AgentVersionModel.objects.create(
            agent=agent, version_number=1, visibility=visibility
        )
        AgentModel.objects.filter(pk=agent.pk).update(latest_agent_version=version)

    add_agent("Chatty", "user")
    add_agent("Hidden", "internal")
    add_agent("Bundle", "mixin")

    session, _version = _session_with_version("setup-agents")
    content = client.get(
        reverse("webui:chat_composer_setup", args=[session.pk])
    ).content
    assert b"Chatty" in content
    assert b"Hidden" not in content
    assert b"Bundle" not in content


@pytest.mark.django_db
def test_chat_config_workspace_from_setup_strip(client, monkeypatch):
    from server.models.sessions.session import SessionModel
    from server.models.workspace import WorkspaceModel

    workspace = WorkspaceModel.objects.create(name="Setup Space", path="/tmp/setup-space")
    session, _version = _session_with_version("setup-post")
    calls = {}

    class FakeRuntime:
        def set_workspace(self, value):
            calls["workspace"] = value

    monkeypatch.setattr(SessionModel, "get_runtime", lambda self: FakeRuntime())
    response = client.post(
        reverse("webui:chat_config", args=[session.pk]),
        {"composer": "1", "setup": "1", "workspace": workspace.pk},
    )
    assert response.status_code == 200
    assert calls["workspace"].pk == workspace.pk
    assert b'id="composer-setup"' in response.content


@pytest.mark.django_db
def test_chat_config_persists_route_policy(client, monkeypatch):
    from server.models.sessions.session import SessionModel

    session, _version = _session_with_version("route-config")
    calls = {}

    class FakeRuntime:
        def set_route_policy(self, **kwargs):
            calls.update(kwargs)

    monkeypatch.setattr(SessionModel, "get_runtime", lambda self: FakeRuntime())
    response = client.post(
        reverse("webui:chat_config", args=[session.pk]),
        {"composer": "1", "failover": "models", "route_wait": "30"},
    )
    assert response.status_code == 200
    assert calls == {"failover": "models", "wait_seconds": 30}


@pytest.mark.django_db
def test_chat_config_favorite_list_only_returns_list(client):
    session, _version = _session_with_version("favorite-list")
    response = client.post(
        reverse("webui:chat_config", args=[session.pk]),
        {
            "composer": "1",
            "list_only": "1",
            "toggle_favorite": "1",
            "model": "some-model",
        },
    )
    assert response.status_code == 200
    content = response.content
    assert b"data-model-row" in content
    assert b'id="composer-config"' not in content
    assert b'id="composer-model-list"' not in content


@pytest.mark.django_db
def test_composer_model_list_has_sortable_table_headers(client):
    session, _version = _session_with_version("model-table")
    response = client.post(
        reverse("webui:chat_config", args=[session.pk]),
        {"composer": "1", "list_only": "1"},
    )
    assert response.status_code == 200
    content = response.content
    assert b'class="composer-model-head"' in content
    for key in ("name", "free", "rank", "favorite"):
        assert ('data-model-sort="%s"' % key).encode() in content
    assert b"data-model-row" in content
    assert b"data-rank=" in content
    assert b"data-free=" in content
    assert b"data-tier=" not in content
    assert b"composer-model-tier-cell" not in content


@pytest.mark.django_db
def test_composer_actions_fragment_targets_itself(client):
    from server.models.sessions.session import SessionModel

    session = SessionModel.objects.create(name="actions-target")
    response = client.get(reverse("webui:chat_composer_actions", args=[session.pk]))
    assert response.status_code == 200
    content = response.content.decode()
    assert 'id="composer-actions"' in content
    assert 'hx-target="this"' in content
    assert "hx-get=" in content


@pytest.mark.django_db
def test_fork_chat_redirects_to_child(client, monkeypatch):
    from server.models.sessions.session import SessionModel

    session, _version = _session_with_version("fork")
    message = _user_message(session, _version, "fork here")

    class FakeAgent:
        def get_version_model(self):
            return object()

    class FakeChild:
        class model:
            pk = 4242

    class FakeRuntime:
        agent = FakeAgent()

        def fork(self, **kwargs):
            assert kwargs["anchor"].pk == message.pk
            return FakeChild()

    monkeypatch.setattr(SessionModel, "get_runtime", lambda self: FakeRuntime())
    response = client.post(
        reverse("webui:fork_chat", args=[session.pk]), {"message_id": message.pk}
    )
    assert response.status_code == 302
    assert response["Location"] == reverse("webui:chat", args=[4242])


def _user_message(session, version, text):
    from server.models.content import GenericContent
    from server.models.enums.message_enums import (
        MessageContentType,
        MessagePartType,
        MessageRole,
    )
    from server.models.message import Message, MessagePart

    message = Message.objects.create(
        session=session, session_version=version, role=MessageRole.USER
    )
    MessagePart.objects.create(
        message=message,
        type=MessagePartType.MESSAGE,
        content=GenericContent.from_text(text),
        content_type=MessageContentType.TEXT,
    )
    return message


@pytest.mark.django_db
def test_chat_transcript_and_export_downloads(client):
    import json

    session, version = _session_with_version("downloads")
    _user_message(session, version, "hello transcript")

    transcript = client.get(reverse("webui:chat_transcript", args=[session.pk]))
    assert transcript.status_code == 200
    assert transcript["Content-Disposition"].startswith("attachment;")
    assert b"hello transcript" in transcript.content

    export = client.get(reverse("webui:chat_export", args=[session.pk]))
    assert export.status_code == 200
    assert export["Content-Disposition"].endswith('.json"')
    payload = json.loads(export.content)
    assert payload["session"]["pk"] == session.pk
    assert payload["messages"][0]["parts"][0]["content"] == "hello transcript"


@pytest.mark.django_db
def test_template_part_renders_in_chat_thread(client):
    """A TEMPLATE part shows its rendered text, never raw ``{{ ... }}``."""
    import json

    from server.models.enums.message_enums import MessageContentType, MessagePartType, MessageRole
    from server.models.message import Message

    session, version = _session_with_version("template-render")
    message = Message.objects.create(role=MessageRole.USER, session=session, session_version=version)
    message.add_part(
        type=MessagePartType.MESSAGE,
        content_type=MessageContentType.TEMPLATE,
        content="Hello {{ name }}, you have {{ count }} tasks",
        template_data={"name": "Ada", "count": 3},
    )

    body = client.get(reverse("webui:component", args=["chat-message", message.pk])).content.decode()
    assert "Hello Ada, you have 3 tasks" in body
    assert "{{" not in body
    assert "{{ name }}" not in body

    # The JSON export keeps the raw template plus its data for re-import.
    payload = json.loads(client.get(reverse("webui:chat_export", args=[session.pk])).content)
    part = payload["messages"][0]["parts"][0]
    assert part["content_type"] == "TEMPLATE"
    assert part["content"] == "Hello {{ name }}, you have {{ count }} tasks"
    assert part["template_data"] == {"name": "Ada", "count": 3}


@pytest.mark.django_db
def test_import_conversation_preserves_template_data(client):
    import json

    from django.core.files.uploadedfile import SimpleUploadedFile

    session, _version = _session_with_version("import-template")
    payload = {
        "messages": [{
            "role": "user",
            "parts": [{
                "type": "MESSAGE", "content_type": "TEMPLATE",
                "content": "Hi {{ name }}", "template_data": {"name": "Ada"},
            }],
        }],
    }
    upload = SimpleUploadedFile(
        "chat.json", json.dumps(payload).encode("utf-8"), content_type="application/json"
    )
    client.post(reverse("webui:import_conversation", args=[session.pk]), {"file": upload})
    part = session.related_messages.first().parts.first()
    assert part.content_type == "TEMPLATE"
    assert part.template_data.get() == {"name": "Ada"}
    assert part.rendered_text() == "Hi Ada"


@pytest.mark.django_db
def test_provider_test_dispatches_probe(client, monkeypatch):
    import importlib

    from server.models.providers.api_provider import ApiProvider

    probe_module = importlib.import_module("server.tasks.probe_model")
    provider = ApiProvider.objects.create(name="Probe Provider")

    class FakeModel:
        pk = 77

    dispatched = {}

    class FakeTask:
        @staticmethod
        def delay(pk):
            dispatched["pk"] = pk

    monkeypatch.setattr(
        "runtime.test_run.best_usable_model", lambda provider_pk: FakeModel()
    )
    monkeypatch.setattr(probe_module, "probe_model", FakeTask())

    response = client.post(
        reverse("webui:settings_provider_test", args=[provider.pk])
    )
    assert response.status_code == 302
    assert dispatched["pk"] == 77

    fragment = client.post(
        reverse("webui:settings_provider_test", args=[provider.pk]),
        HTTP_HX_REQUEST="true",
    )
    assert fragment.status_code == 200
    assert b'id="provider-probe-' in fragment.content
    assert b'Running a smoke-test turn' in fragment.content


@pytest.mark.django_db
def test_connection_banner_is_present(client):
    response = client.get(reverse("webui:dashboard"))
    assert b'id="connection-banner"' in response.content


def test_image_parts_accepts_only_image_data_uris():
    import json

    from webui.features.chats.views import _image_parts

    raw = json.dumps(
        [
            {"name": "a.png", "content": "data:image/png;base64,AAAA"},
            {"name": "evil", "content": "javascript:alert(1)"},
            "data:image/jpeg;base64,BBBB",
        ]
    )
    parts = _image_parts(raw)
    assert [part["content"] for part in parts] == [
        "data:image/png;base64,AAAA",
        "data:image/jpeg;base64,BBBB",
    ]
    assert all(part["content_type"] == "IMAGE" for part in parts)
    assert _image_parts("not json") == []


@pytest.mark.django_db
def test_send_error_is_marked_for_composer(client, monkeypatch):
    """Only a failed send may keep the composer text.

    The composer clears on ``htmx:after-request``, which fires after the thread
    swap.  A generic ``#thread .webui-error`` check therefore matched unrelated
    failures already in the conversation (e.g. rate-limit cards) and the
    textarea was never cleared again.  The send error alone carries
    ``data-send-error``.
    """
    from server.models.sessions.session import SessionModel

    session, _version = _session_with_version("send-error-marker")
    failures = {"raise": True}

    class FakeRuntime:
        def add_user_message(self, spec):
            if failures["raise"]:
                raise RuntimeError("boom")

    monkeypatch.setattr(SessionModel, "get_runtime", lambda self: FakeRuntime())

    failed = client.post(reverse("webui:send", args=[session.pk]), {"text": "hi"})
    assert failed.status_code == 200
    failed_content = failed.content.decode()
    assert "data-send-error" in failed_content
    assert "Could not send: boom" in failed_content

    failures["raise"] = False
    sent = client.post(reverse("webui:send", args=[session.pk]), {"text": "hi"})
    assert sent.status_code == 200
    assert "data-send-error" not in sent.content.decode()


@pytest.mark.django_db
def test_send_message_passes_image_parts(client, monkeypatch):
    import json

    from server.models.sessions.session import SessionModel

    session, _version = _session_with_version("attach")
    captured = {}

    class FakeRuntime:
        def add_user_message(self, spec):
            captured["spec"] = spec

    monkeypatch.setattr(SessionModel, "get_runtime", lambda self: FakeRuntime())
    response = client.post(
        reverse("webui:send", args=[session.pk]),
        {
            "text": "look at this",
            "images": json.dumps(
                [{"name": "a.png", "content": "data:image/png;base64,AAAA"}]
            ),
        },
    )
    assert response.status_code == 200
    spec = captured["spec"]
    assert [part["content_type"] for part in spec] == ["IMAGE", "TEXT"]
    assert b"data:image/png;base64,AAAA" in response.content


@pytest.mark.django_db
def test_sidebar_search_filters_chats(client):
    _session_with_version("alpha chat")
    _session_with_version("beta chat")
    response = client.get(reverse("webui:chats_sidebar"), {"q": "alpha"})
    assert response.status_code == 200
    assert b"alpha chat" in response.content
    assert b"beta chat" not in response.content


@pytest.mark.django_db
def test_chat_header_shows_context_usage(client, monkeypatch):
    from server.models.sessions.session import SessionModel

    session, _version = _session_with_version("usage")

    class FakeRuntime:
        def context_usage(self):
            return {
                "used_context_tokens": 1000,
                "max_context_tokens": 10000,
                "used_context_percent": 10.0,
            }

    monkeypatch.setattr(SessionModel, "get_runtime", lambda self: FakeRuntime())
    response = client.get(reverse("webui:chat_header", args=[session.pk]))
    assert response.status_code == 200
    assert b"10%" in response.content
    assert b"ctx-ring-value" in response.content
    assert b"1k of 10k" in response.content

    # SSE triggers live on the component wrapper, not inside the partial.
    component = client.get(
        reverse("webui:component", args=["chat-header", session.pk]),
        {"render": "htmx"},
    )
    assert component.status_code == 200
    assert b"10%" in component.content
    assert b"sse:Response.session:" in component.content
    assert b"sse:SessionModel:" in component.content
    # The header never renders a query; Query.session would refetch it for
    # unrelated query writes (the streaming/busy state comes from Response and
    # AgentTaskCall).
    assert b"sse:Query.session:" not in component.content


# ---------------------------------------------------------------------------
# Remaining-gap ports: command palette, ToC, message editing, conversation
# management, sidebar activity, agent picker
# ---------------------------------------------------------------------------

def test_fmt_tokens_and_ring_geometry():
    from webui.features.chats.session_ui import _RING_CIRCUMFERENCE, _fmt_tokens

    assert _fmt_tokens(999) == "999"
    assert _fmt_tokens(1000) == "1k"
    assert _fmt_tokens(1_500_000) == "1.5M"
    assert _fmt_tokens(10_000_000) == "10M"
    assert _fmt_tokens("nope") == "0"
    assert _RING_CIRCUMFERENCE > 61.0


@pytest.mark.django_db
def test_usage_summary_exposes_ring_fields(monkeypatch):
    from server.models.sessions.session import SessionModel
    from webui.features.chats.session_ui import usage_summary

    session, _version = _session_with_version("ring")

    class FakeRuntime:
        def context_usage(self):
            return {
                "used_context_tokens": 9500,
                "max_context_tokens": 10000,
                "used_context_percent": 95.0,
                "tokens_send": 1200,
                "tokens_received": 800,
                "tokens_cached": 400,
                "tokens_reasoning": 100,
            }

    monkeypatch.setattr(SessionModel, "get_runtime", lambda self: FakeRuntime())
    usage = usage_summary(session)
    assert usage["level"] == "high"
    assert usage["percent_label"] == "95%"
    assert usage["used_label"] == "10k"
    assert usage["window_label"] == "10k"
    assert float(usage["ring_offset"]) >= 0.0


@pytest.mark.django_db
def test_command_options_merge_commands_and_tools(monkeypatch):
    from types import SimpleNamespace

    from server.models.sessions.session import SessionModel
    from webui.features.chats.session_ui import command_options

    session, _version = _session_with_version("commands")
    schema = {
        "properties": {
            "target": {"type": "string", "description": "where to look"},
            "depth": {"type": "integer", "description": "levels"},
        },
        "required": ["target"],
    }

    class FakeRuntime:
        allowedCommandNames = ["tree"]
        allowedToolNames = ["grep"]
        allowedCommands = [
            SimpleNamespace(
                task_definition=SimpleNamespace(name="tree", description="list files"),
                function_schema=schema,
            )
        ]
        allowedTools = [
            SimpleNamespace(
                task_definition=SimpleNamespace(name="grep", description="search"),
                function_schema=None,
            ),
            SimpleNamespace(
                task_definition=SimpleNamespace(name="not-allowed", description=""),
                function_schema=None,
            ),
        ]

    monkeypatch.setattr(SessionModel, "get_runtime", lambda self: FakeRuntime())
    options = {item["name"]: item for item in command_options(session)}
    assert set(options) == {"tree", "grep"}
    assert options["tree"]["fields"][0]["name"] == "target"
    assert options["tree"]["fields"][0]["required"] is True
    assert options["tree"]["fields"][1]["input_type"] == "number"
    assert options["grep"]["fields"] == []


@pytest.mark.django_db
def test_compaction_segments_and_around_window():
    from server.models.enums.message_enums import MessageType
    from server.models.message import Message
    from webui.features.chats.parts.thread import build_thread
    from webui.features.chats.session_ui import compaction_segments

    session, version = _session_with_version("toc")
    first = _user_message(session, version, "first")
    boundary = Message.objects.create(
        session=session,
        session_version=version,
        role="user",
        message_type=MessageType.COMPACTION,
    )
    last = _user_message(session, version, "last")

    segments = compaction_segments(session)
    assert [seg["pk"] for seg in segments] == [boundary.pk]

    window = build_thread(session, limit=50, end_pk=boundary.pk)
    pks = [row.obj.pk for row in window if row.kind == "message"]
    assert boundary.pk in pks
    assert last.pk not in pks
    assert first.pk in pks


@pytest.mark.django_db
def test_around_anchor_keeps_latest_messages_reachable():
    from webui.features.chats.parts.thread import build_thread

    session, version = _session_with_version("around-anchor")
    messages = [_user_message(session, version, f"m{index}") for index in range(8)]
    anchor = messages[2]

    window = build_thread(session, limit=4, around_pk=anchor.pk)
    pks = [row.obj.pk for row in window if row.kind == "message"]
    assert anchor.pk in pks
    assert messages[1].pk in pks  # preceding context
    assert messages[-1].pk in pks  # newest message stays scrollable-to


@pytest.mark.django_db
def test_thread_walk_orders_long_session_without_full_topo(monkeypatch):
    """Long sessions order their tail by walking prev_message backwards.

    The full topological ordering must not run: the walk is one recursive
    CTE from the unique chain tail, and a late-created splice row must land
    in its chain position, not at the end by pk.
    """
    from server.models.message import Message
    from webui.features.chats.parts import thread as thread_module
    from webui.features.chats.parts.thread import build_thread

    session, version = _session_with_version("walk-order")
    messages = [_user_message(session, version, f"m{index}") for index in range(300)]
    for previous, current in zip(messages, messages[1:], strict=False):
        Message.objects.filter(pk=current.pk).update(prev_message=previous)
    # Splice near the tail: created last (largest pk) but chained before m295.
    splice = _user_message(session, version, "spliced")
    Message.objects.filter(pk=splice.pk).update(prev_message=messages[294])
    Message.objects.filter(pk=messages[295].pk).update(prev_message=splice)

    def _forbidden(*_args, **_kwargs):
        raise AssertionError("full topological ordering must not run")

    monkeypatch.setattr(thread_module, "_chain_ordered_pks", _forbidden)

    rows = build_thread(session, limit=10)
    pks = [row.obj.pk for row in rows if row.kind == "message"]
    assert pks == [
        messages[291].pk,
        messages[292].pk,
        messages[293].pk,
        messages[294].pk,
        splice.pk,
        messages[295].pk,
        messages[296].pk,
        messages[297].pk,
        messages[298].pk,
        messages[299].pk,
    ]

    # An anchor inside the tail keeps the tail window (and stays reachable).
    anchored = build_thread(session, limit=10, around_pk=messages[295].pk)
    anchored_pks = [row.obj.pk for row in anchored if row.kind == "message"]
    assert anchored_pks == pks


@pytest.mark.django_db
def test_thread_walk_pages_older_rows(monkeypatch):
    """``build_thread_older`` walks backwards from the cursor in long sessions."""
    from server.models.message import Message
    from webui.features.chats.parts import thread as thread_module
    from webui.features.chats.parts.thread import build_thread_older

    session, version = _session_with_version("walk-older")
    messages = [_user_message(session, version, f"m{index}") for index in range(300)]
    for previous, current in zip(messages, messages[1:], strict=False):
        Message.objects.filter(pk=current.pk).update(prev_message=previous)

    def _forbidden(*_args, **_kwargs):
        raise AssertionError("full topological ordering must not run")

    monkeypatch.setattr(thread_module, "_chain_ordered_pks", _forbidden)

    rows, has_older, first_pk = build_thread_older(session, messages[295].pk, limit=5)
    assert [row.obj.pk for row in rows if row.kind == "message"] == [
        messages[290].pk,
        messages[291].pk,
        messages[292].pk,
        messages[293].pk,
        messages[294].pk,
    ]
    assert has_older is True
    assert first_pk == messages[290].pk


@pytest.mark.django_db
def test_thread_uses_prev_message_chain_for_bootstrap_order():
    """Bootstraps are created late but spliced in front of the trigger."""
    from server.models.content import GenericContent
    from server.models.enums.message_enums import (
        MessageContentType,
        MessagePartType,
        MessageRole,
        MessageType,
    )
    from server.models.message import Message, MessagePart
    from server.models.queries.query import Query
    from webui.features.chats.parts.thread import build_thread

    session, version = _session_with_version("bootstrap order")
    user = _user_message(session, version, "hello")
    bootstraps = []
    for text in ("agent bootstrap", "guidance bootstrap"):
        message = Message.objects.create(
            session=session,
            session_version=version,
            role=MessageRole.USER,
            message_type=MessageType.BOOTSTRAP,
            pin_to_context=True,
        )
        MessagePart.objects.create(
            message=message,
            type=MessagePartType.MESSAGE,
            content=GenericContent.from_text(text),
            content_type=MessageContentType.TEXT,
        )
        bootstraps.append(message)

    # Same splice ensure_session_bootstrap() performs: both rows have higher
    # pks than the user message, but belong before it in the conversation.
    query = Query.objects.create(
        session=session, session_version=version, trigger_message=user
    )
    assistant = Message.objects.create(
        session=session,
        session_version=version,
        role=MessageRole.ASSISTANT,
        message_type=MessageType.ASSISTANT_MESSAGE,
    )
    user.prev_message = bootstraps[-1]
    user.save(update_fields=["prev_message"])
    assistant.prev_message = user
    assistant.save(update_fields=["prev_message"])
    bootstraps[1].prev_message = bootstraps[0]
    bootstraps[1].save(update_fields=["prev_message"])

    rows = build_thread(session)
    assert [(row.kind, row.obj.pk) for row in rows] == [
        ("message", bootstraps[0].pk),
        ("message", bootstraps[1].pk),
        ("message", user.pk),
        ("query", query.pk),
        ("message", assistant.pk),
    ]


@pytest.mark.django_db
def test_fork_anchor_shown_once_with_parent_message_link(client):
    """Reused child sessions must not stack fork notices; one links to the parent."""
    from bs4 import BeautifulSoup

    from server.models.content import GenericContent
    from server.models.enums.message_enums import (
        MessageContentType,
        MessagePartType,
        MessageRole,
        MessageType,
    )
    from server.models.message import Message, MessagePart
    from webui.features.chats.parts.thread import build_thread

    parent, parent_version = _session_with_version("fork-parent")
    parent_message = _user_message(parent, parent_version, "parent prompt")
    child, child_version = _session_with_version("fork-child")

    anchors = []
    for _ in range(3):
        anchor = Message.objects.create(
            session=child,
            session_version=child_version,
            role=MessageRole.INFO,
            message_type=MessageType.INFO,
            hide_from_context=True,
            prev_message=parent_message,
        )
        MessagePart.objects.create(
            message=anchor,
            type=MessagePartType.MESSAGE,
            content=GenericContent.from_text(
                f"Forked from session #{parent.pk}."
            ),
            content_type=MessageContentType.TEXT,
        )
        anchors.append(anchor)

    prompt = _user_message(child, child_version, "child task")
    prompt.prev_message = anchors[-1]
    prompt.save(update_fields=["prev_message"])

    rows = build_thread(child)
    anchor_rows = [row for row in rows if row.is_fork_anchor]
    assert [row.obj.pk for row in anchor_rows] == [anchors[0].pk]
    expected_url = f"{reverse('webui:chat', args=[parent.pk])}?around={parent_message.pk}"
    assert anchor_rows[0].fork_parent_url == expected_url
    assert anchor_rows[0].fork_parent_message_pk == parent_message.pk

    body = client.get(
        reverse("webui:component", args=["chat-message", anchors[0].pk])
    ).content.decode()
    soup = BeautifulSoup(body, "html.parser")
    link = soup.select_one("a.fork-anchor-link")
    assert link is not None
    assert link["href"] == expected_url
    assert f"message #{parent_message.pk}" in link.get_text()


@pytest.mark.django_db
def test_inactive_session_does_not_duplicate_anchored_responses():
    """An archived session renders anchored replies once, not as trailing cards."""
    from server.models.enums.message_enums import MessageRole, MessageType
    from server.models.message import Message
    from server.models.queries.query import Query
    from server.models.queries.response import Response
    from webui.features.chats.parts.thread import build_thread

    session, version = _session_with_version("archived-thread")
    user = _user_message(session, version, "prompt")
    query = Query.objects.create(
        session=session, session_version=version, trigger_message=user
    )
    response = Response.objects.create(
        session=session,
        session_version=version,
        query=query,
        content="the answer",
    )
    assistant = Message.objects.create(
        session=session,
        session_version=version,
        role=MessageRole.ASSISTANT,
        message_type=MessageType.ASSISTANT_MESSAGE,
        prev_message=user,
        response=response,
    )
    session.is_active = False
    session.save(update_fields=["is_active"])

    rows = build_thread(session)
    assert [row.kind for row in rows] == ["message", "query", "message"]
    assert [row.obj.pk for row in rows if row.kind == "message"] == [
        user.pk,
        assistant.pk,
    ]


@pytest.mark.django_db
def test_chat_query_card_shows_api_key_label_or_id(client):
    """The collapsed query card names the credential that served the call."""
    from bs4 import BeautifulSoup

    from server.models.providers.ai_model_offering import AiModelOffering
    from server.models.providers.api_key import ApiKey
    from server.models.providers.api_provider import ApiProvider
    from server.models.queries.query import Query
    from server.models.queries.response import Response

    session, version = _session_with_version("query-key-label")
    provider = ApiProvider.objects.create(name="Label Provider")
    named = ApiKey.objects.create(
        api_provider=provider, key="sk-named", comment="Primary key"
    )
    unnamed = ApiKey.objects.create(api_provider=provider, key="sk-unnamed")
    model = AiModelOffering.objects.create(
        api_provider=provider, name="Label Model", provider_model_id="label-model"
    )
    prompt = _user_message(session, version, "hello")

    for key, expected in ((named, "Primary key"), (unnamed, f"key {unnamed.pk}")):
        query = Query.objects.create(
            session=session,
            session_version=version,
            trigger_message=prompt,
            apikey=key,
        )
        response = Response.objects.create(
            session=session,
            session_version=version,
            query=query,
            provider_name=provider.name,
            model_name=model.name,
            content="hi",
        )
        page = client.get(reverse("webui:component", args=["chat-query", query.pk]))
        assert page.status_code == 200
        card = BeautifulSoup(page.content, "html.parser").select_one(".card-sub")
        assert card is not None
        text = card.get_text(" ")
        assert "Label Provider" in text
        assert "Label Model" in text
        assert expected in text

        page = client.get(reverse("webui:component", args=["chat-response", response.pk]))
        assert page.status_code == 200
        card = BeautifulSoup(page.content, "html.parser").select_one(".card-sub")
        assert card is not None
        text = card.get_text(" ")
        assert "Label Provider" in text
        assert "Label Model" in text
        assert expected in text


@pytest.mark.django_db
def test_query_row_follows_compaction_notices_inserted_after_trigger():
    """Auto-compaction appends INFO rows after the turn's trigger message."""
    from datetime import timedelta

    from django.utils import timezone

    from server.models.content import GenericContent
    from server.models.enums.message_enums import (
        MessageContentType,
        MessagePartType,
        MessageRole,
        MessageType,
    )
    from server.models.message import Message, MessagePart
    from server.models.queries.query import Query
    from webui.features.chats.parts.thread import build_thread

    session, version = _session_with_version("compaction query order")
    start = timezone.now() - timedelta(minutes=10)
    trigger = _user_message(session, version, "overflowed turn")
    Message.objects.filter(pk=trigger.pk).update(created_at=start)

    notices = []
    for text, offset in (("Compaction started", 1), ("Compaction successful", 2)):
        notice = Message.objects.create(
            session=session,
            session_version=version,
            role=MessageRole.INFO,
            message_type=MessageType.INFO,
            prev_message=notices[-1] if notices else trigger,
        )
        MessagePart.objects.create(
            message=notice,
            type=MessagePartType.MESSAGE,
            content=GenericContent.from_text(text),
            content_type=MessageContentType.TEXT,
        )
        Message.objects.filter(pk=notice.pk).update(created_at=start + timedelta(minutes=offset))
        notices.append(notice)

    query = Query.objects.create(
        session=session, session_version=version, trigger_message=trigger
    )
    Query.objects.filter(pk=query.pk).update(created_at=start + timedelta(minutes=3))

    rows = build_thread(session)
    assert [(row.kind, row.obj.pk) for row in rows] == [
        ("message", trigger.pk),
        ("message", notices[0].pk),
        ("message", notices[1].pk),
        ("query", query.pk),
    ]


def _system_message(session, version, role, message_type, texts, part_type):
    from server.models.content import GenericContent
    from server.models.enums.message_enums import MessageContentType
    from server.models.message import Message, MessagePart

    message = Message.objects.create(
        session=session, session_version=version, role=role, message_type=message_type
    )
    for text in texts:
        MessagePart.objects.create(
            message=message,
            type=part_type,
            content=GenericContent.from_text(text),
            content_type=MessageContentType.TEXT,
        )
    return message


@pytest.mark.django_db
def test_compaction_renders_as_collapsed_system_card(client):
    from bs4 import BeautifulSoup
    from runtime.session_bootstrap import COMPACTION_BOOTSTRAP_SENTINEL
    from server.models.enums.message_enums import (
        MessagePartType,
        MessageRole,
        MessageType,
    )

    session, version = _session_with_version("compaction-card")
    boundary = _system_message(
        session,
        version,
        MessageRole.USER,
        MessageType.COMPACTION,
        [
            "It is now 2026-11-19 10:00, your working dir is '/work/repo'.\n",
            "Old messages before this summary have been compacted to save context tokens. Summary:\n",
            "## Handoff\nKeep the tests green.",
            COMPACTION_BOOTSTRAP_SENTINEL + " frozen]",
            "agent instructions here",
        ],
        MessagePartType.COMPACTION,
    )
    body = client.get(reverse("webui:component", args=["chat-message", boundary.pk])).content.decode()
    soup = BeautifulSoup(body, "html.parser")

    row = soup.select_one(".msg-row.webui-compaction-row")
    assert row is not None
    card = row.select_one("details.system-card.compaction-card")
    assert card is not None
    assert not card.has_attr("open"), "compaction card must start collapsed"
    assert card.get("data-open-key") == f"compaction-{boundary.pk}"
    assert "Context compacted" in card.select_one(".system-card-title").get_text()
    sub = card.select_one(".system-card-sub").get_text(" ")
    assert "2026-11-19 10:00" in sub
    assert "/work/repo" in sub
    assert "Keep the tests green" in sub  # preview comes from the summary
    # Markdown summary is rendered, not shown as raw text.
    assert "Keep the tests green" in card.select_one(".system-card-body").get_text()
    assert card.select_one(".system-card-body h2") is not None
    assert "Re-pinned bootstrap" in card.select_one(".system-card-section summary").get_text()


@pytest.mark.django_db
def test_reflection_renders_as_collapsed_system_card(client):
    from bs4 import BeautifulSoup
    from server.models.enums.message_enums import (
        MessagePartType,
        MessageRole,
        MessageType,
    )

    session, version = _session_with_version("reflection-card")
    report = _system_message(
        session,
        version,
        MessageRole.INFO,
        MessageType.REFLECTION,
        ["Reflection report:\n\n## WHAT\nThe agent retried twice.\n\n## WHY\nUnclear instruction."],
        MessagePartType.MESSAGE,
    )
    body = client.get(reverse("webui:component", args=["chat-message", report.pk])).content.decode()
    soup = BeautifulSoup(body, "html.parser")

    row = soup.select_one(".msg-row.webui-reflection-row")
    assert row is not None
    assert "webui-notice" not in (row.get("class") or [])
    card = row.select_one("details.system-card.reflection-card")
    assert card is not None
    assert not card.has_attr("open"), "reflection card must start collapsed"
    assert card.get("data-open-key") == f"reflection-{report.pk}"
    assert "Reflection report" in card.select_one(".system-card-title").get_text()
    assert "The agent retried twice" in card.select_one(".system-card-sub").get_text()
    rendered = card.select_one(".system-card-body")
    assert "The agent retried twice" in rendered.get_text()
    assert rendered.select_one("h2") is not None
    assert "Reflection report:" not in rendered.get_text()


@pytest.mark.django_db
def test_compaction_card_links_to_producing_fork(client):
    from bs4 import BeautifulSoup
    from server.models.enums.message_enums import MessagePartType, MessageRole, MessageType
    from server.models.enums.session_enums import SessionType
    from server.models.sessions.session import SessionModel

    session, version = _session_with_version("compaction-fork-link")
    fork = SessionModel.objects.create(
        name="p1:compaction:2026.11.26-10:00:00",
        parent_session=session,
        session_type=SessionType.SUBTASK_COMPACT,
        group_key="internal:compaction",
    )
    source_message = _system_message(
        fork, version, MessageRole.ASSISTANT, MessageType.ASSISTANT_MESSAGE,
        ["compaction summary"], MessagePartType.MESSAGE,
    )
    boundary = _system_message(
        session,
        version,
        MessageRole.USER,
        MessageType.COMPACTION,
        ["Old messages before this summary have been compacted to save context tokens. Summary:\n", "## Handoff"],
        MessagePartType.COMPACTION,
    )
    body = client.get(reverse("webui:component", args=["chat-message", boundary.pk])).content.decode()
    card = BeautifulSoup(body, "html.parser").select_one(".system-card.compaction-card")
    source = card.select_one(".system-card-source")
    assert source is not None
    assert "Compaction session" in source.select_one(".system-card-source-label").get_text()
    link = source.select_one(".system-card-source-link")
    assert link["href"] == f"{reverse('webui:chat', args=[fork.pk])}?around={source_message.pk}"
    assert fork.name in link.get_text()


@pytest.mark.django_db
def test_reflection_card_links_to_matching_fork(client):
    from bs4 import BeautifulSoup
    from server.models.enums.message_enums import MessagePartType, MessageRole, MessageType
    from server.models.enums.session_enums import SessionType
    from server.models.sessions.session import SessionModel

    session, version = _session_with_version("reflection-fork-link")
    # A different kind of internal fork must not be offered as the source.
    SessionModel.objects.create(
        name="other-fork",
        parent_session=session,
        session_type=SessionType.SUBTASK_COMPACT,
        group_key="internal:compaction",
    )
    fork = SessionModel.objects.create(
        name="p1:reflection:2026.11.26-11:00:00",
        parent_session=session,
        session_type=SessionType.SUBTASK_HOOK,
        group_key="internal:reflection",
    )
    source_message = _system_message(
        fork, version, MessageRole.ASSISTANT, MessageType.ASSISTANT_MESSAGE,
        ["reflection final result"], MessagePartType.MESSAGE,
    )
    report = _system_message(
        session,
        version,
        MessageRole.INFO,
        MessageType.REFLECTION,
        ["Reflection report:\n\n## WHAT\nThe agent retried twice."],
        MessagePartType.MESSAGE,
    )
    body = client.get(reverse("webui:component", args=["chat-message", report.pk])).content.decode()
    card = BeautifulSoup(body, "html.parser").select_one(".system-card.reflection-card")
    source = card.select_one(".system-card-source")
    assert source is not None
    assert "Reflection session" in source.select_one(".system-card-source-label").get_text()
    link = source.select_one(".system-card-source-link")
    assert link["href"] == f"{reverse('webui:chat', args=[fork.pk])}?around={source_message.pk}"
    assert fork.name in link.get_text()


@pytest.mark.django_db
def test_edit_message_rewrites_and_truncates(client, monkeypatch):
    from server.models.enums.message_enums import MessagePartType
    from server.models.message import Message
    from server.models.sessions.session import SessionModel

    session, version = _session_with_version("edit")
    original = _user_message(session, version, "old prompt")
    later = _user_message(session, version, "later prompt")
    dispatched = {}

    class FakeTask:
        def delay(self, **kwargs):
            dispatched.update(kwargs)

    class FakeRuntime:
        def reset_turn_count(self):
            dispatched["turn_reset"] = True

        def reset_unattended_turn_count(self):
            dispatched["unattended_reset"] = True

        def get_task(self, name):
            dispatched["task"] = name
            return FakeTask()

    monkeypatch.setattr(SessionModel, "get_runtime", lambda self: FakeRuntime())
    response = client.post(
        reverse("webui:edit_message", args=[session.pk, original.pk]),
        {"text": "new prompt"},
    )
    assert response.status_code == 302
    original.refresh_from_db()
    part = original.parts.filter(type=MessagePartType.MESSAGE).first()
    assert part.content.get() == "new prompt"
    assert not Message.objects.filter(pk=later.pk).exists()
    assert dispatched["task"] == "process_turn"
    assert dispatched["message"].pk == original.pk
    assert dispatched["turn_reset"] and dispatched["unattended_reset"]


@pytest.mark.django_db
def test_clear_conversation_removes_messages(client, monkeypatch):
    from server.models.sessions.session import SessionModel

    session, version = _session_with_version("clear")
    _user_message(session, version, "one")
    _user_message(session, version, "two")
    calls = {}

    class FakeRuntime:
        def reset_turn_count(self):
            calls["turn"] = True

        def reset_unattended_turn_count(self):
            calls["unattended"] = True

    monkeypatch.setattr(SessionModel, "get_runtime", lambda self: FakeRuntime())
    response = client.post(reverse("webui:clear_conversation", args=[session.pk]))
    assert response.status_code == 302
    assert session.related_messages.count() == 0
    assert calls == {"turn": True, "unattended": True}


@pytest.mark.django_db
def test_import_conversation_creates_messages(client):
    import json

    from django.core.files.uploadedfile import SimpleUploadedFile

    from server.models.sessions.session import SessionModel

    session, _version = _session_with_version("import")
    payload = {
        "messages": [
            {
                "role": "user",
                "message_type": "user_chat",
                "parts": [{"type": "MESSAGE", "content_type": "TEXT", "content": "hi"}],
            },
            {
                "role": "assistant",
                "message_type": "assistant_message",
                "parts": [
                    {"type": "MESSAGE", "content_type": "TEXT", "content": "hello"},
                    {"type": "TOOLCALL", "content_type": "TEXT", "content": "skipped"},
                ],
            },
        ]
    }
    upload = SimpleUploadedFile(
        "chat.json", json.dumps(payload).encode("utf-8"), content_type="application/json"
    )
    response = client.post(
        reverse("webui:import_conversation", args=[session.pk]), {"file": upload}
    )
    assert response.status_code == 302
    messages = list(session.related_messages.order_by("pk"))
    assert [message.role for message in messages] == ["user", "assistant"]
    assert messages[0].prev_message_id is None
    assert messages[1].prev_message_id == messages[0].pk
    assert messages[1].parts.count() == 1
    assert messages[1].parts.first().content.get() == "hello"


@pytest.mark.django_db
def test_chat_action_move_sets_project(client):
    from server.models.project import Project
    from server.models.sessions.session import SessionModel

    session = SessionModel.objects.create(name="move-me")
    project = Project.objects.create(name="Moved Here")
    response = client.post(
        reverse("webui:chat_action", args=[session.pk]),
        {"action": "move", "project": project.pk},
    )
    assert response.status_code == 302
    session.refresh_from_db()
    assert session.parent_project_id == project.pk


@pytest.mark.django_db
def test_sidebar_marks_streaming_and_approval_sessions(client):
    from server.models.enums.task_enums import TaskCallStatusDetail
    from server.models.queries.query import Query, QueryStatus

    streaming, streaming_version = _session_with_version("streaming chat")
    waiting, waiting_version = _session_with_version("approval chat")
    idle, _idle_version = _session_with_version("idle chat")

    Query.objects.create(
        session=streaming,
        session_version=streaming_version,
        status=QueryStatus.ACTIVE,
    )
    call = _task_call(
        waiting,
        waiting_version,
        detail=TaskCallStatusDetail.HALTED_APPROVAL,
        name="guardrail",
    )
    from server.models.tasks.agent_task_call import AgentTaskCall

    AgentTaskCall.objects.filter(pk=call.pk).update(requires_approval=True)

    response = client.get(reverse("webui:chats_sidebar"))
    assert response.status_code == 200
    body = response.content.decode()
    assert "is-streaming" in body
    assert "needs-approval" in body
    assert idle.name in body


@pytest.mark.django_db
def test_chat_config_sets_agent(client, monkeypatch):
    from server.models.agents.agent import AgentModel
    from server.models.sessions.session import SessionModel

    session, _version = _session_with_version("agent-picker")
    agent = AgentModel.objects.create(name="chosen-agent")
    applied = {}

    class FakeRuntime:
        def set_agent(self, value):
            applied["agent"] = value

    monkeypatch.setattr(SessionModel, "get_runtime", lambda self: FakeRuntime())
    response = client.post(
        reverse("webui:chat_config", args=[session.pk]), {"agent": agent.pk}
    )
    assert response.status_code == 302
    assert applied["agent"].pk == agent.pk


@pytest.mark.django_db
def test_terminal_output_renders_polled_buffer(client, monkeypatch):
    from server.models.terminal import TerminalSession
    import runtime.terminal as terminal_module

    session, _version = _session_with_version("terminal")
    TerminalSession.objects.create(
        session=session,
        name="default",
        tmux_session_name=f"agentone-test-{session.pk}-default",
        status="running",
        cwd="/tmp",
    )

    def fake_capture(row, lines=200):
        assert row.session_id == session.pk
        assert row.name == "default"
        return {"status": "success", "terminal": row.name, "output": "$ echo hi\nhi"}

    monkeypatch.setattr(terminal_module, "capture_output", fake_capture)
    response = client.get(
        reverse("webui:terminal_output", args=[session.pk, "default"])
    )
    assert response.status_code == 200
    assert b"echo hi" in response.content
    assert b"webui-terminal-output" in response.content


@pytest.mark.django_db
def test_terminal_output_ignores_unknown_terminal(client):
    session, _version = _session_with_version("terminal-missing")
    response = client.get(
        reverse("webui:terminal_output", args=[session.pk, "nope"])
    )
    assert response.status_code == 200
    assert response.content == b""


@pytest.mark.django_db
def test_terminal_output_get_does_not_write(client, monkeypatch):
    from server.models.terminal import TerminalSession
    import runtime.terminal as terminal_module

    session, _version = _session_with_version("terminal-readonly")
    TerminalSession.objects.create(
        session=session,
        name="default",
        tmux_session_name=f"agentone-test-{session.pk}-default",
        status="running",
        cwd="/tmp",
    )

    def fail_write(*args, **kwargs):
        raise AssertionError("a polling GET must not update the terminal row")

    monkeypatch.setattr(TerminalSession, "atomic_update", fail_write)
    monkeypatch.setattr(
        terminal_module,
        "capture_output",
        lambda row, lines=200: {"status": "success", "output": "ok"},
    )
    response = client.get(
        reverse("webui:terminal_output", args=[session.pk, "default"])
    )
    assert response.status_code == 200
    assert b"ok" in response.content


@pytest.mark.django_db
def test_live_chat_component_keys_cover_rendered_state(monkeypatch):
    from types import SimpleNamespace

    from runtime.session.session import Session as SessionRuntime
    from webui.features.chats.components import _build_chat_cards, _build_chat_header

    monkeypatch.setattr(
        SessionRuntime,
        "aimodel",
        property(lambda self: SimpleNamespace(pk=4242, context_length=8192)),
    )
    session, _version = _session_with_version("component-keys")
    header = _build_chat_header(None, session.pk, {})
    cards = _build_chat_cards(None, session.pk, {})

    # The context ring reads the single resolved model's context window, not
    # every AiModel row.
    assert "AiModel:4242" in header.keys
    assert "AiModel" not in header.keys
    # The turn-limit card reads SessionModel.unattended_turn_count.
    assert f"SessionModel:{session.pk}" in cards.keys


@pytest.mark.django_db
def test_chat_toc_renders_a_root_even_when_empty(client):
    session, _version = _session_with_version("toc-root")
    response = client.get(reverse("webui:component", args=["chat-toc", session.pk]))
    assert response.status_code == 200
    assert b'id="chat-toc"' in response.content


@pytest.mark.django_db
def test_memory_node_does_not_fall_back_to_the_global_inventory(client, monkeypatch):
    import webui.features.memory.views as memory_views

    seen = []

    def fake_inventory(project_id):
        seen.append(project_id)
        return "scoped"

    monkeypatch.setattr(memory_views, "_inventory", fake_inventory)
    monkeypatch.setattr(
        memory_views, "find_node", lambda inventory, node_id: None
    )
    response = client.get(
        reverse("webui:memory_node", args=["some-node"]) + "?project=7"
    )
    assert response.status_code == 302
    assert seen == [7]  # no second, unscoped lookup


@pytest.mark.django_db
def test_memory_node_queue_preserves_project_scope(client, monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace
    import webui.features.memory.views as memory_views

    node = SimpleNamespace(
        proposals=[],
        improvements_path=Path("/tmp/improvements.md"),
        scope=SimpleNamespace(project_id=None),
    )
    seen = []

    def fake_inventory(project_id):
        seen.append(project_id)
        return "scoped"

    monkeypatch.setattr(memory_views, "_inventory", fake_inventory)
    monkeypatch.setattr(memory_views, "find_node", lambda inventory, node_id: node)
    monkeypatch.setattr(memory_views, "_queued", lambda: {})
    monkeypatch.setattr(
        memory_views,
        "queue_proposals",
        lambda proposals, project, fingerprints=None, existing=None: ([], []),
    )

    response = client.post(
        reverse("webui:memory_node_queue", args=["some-node"]) + "?project=7"
    )
    assert seen == [7]
    assert response.status_code == 302
    assert "project=7" in response["Location"]


@pytest.mark.django_db
def test_root_redirects_to_new_ui_for_authenticated_users(client):
    from django.contrib.auth import get_user_model

    user = get_user_model().objects.create_user("root-user", password="x")
    client.force_login(user)
    response = client.get("/")
    assert response.status_code == 302
    assert response["Location"] == "/app/"


@pytest.mark.django_db
def test_root_requires_login(client):
    response = client.get("/")
    assert response.status_code == 302
    assert "/accounts/login/" in response["Location"]


@override_settings(WEBUI_LOGIN_REQUIRED=True)
def test_app_requires_login_when_enabled(client):
    response = client.get(reverse("webui:dashboard"))
    assert response.status_code == 302
    assert "/accounts/login/" in response["Location"]
    assert "next=/app/" in response["Location"]


@pytest.mark.django_db
@override_settings(WEBUI_LOGIN_REQUIRED=True)
def test_app_allows_authenticated_user(client):
    from django.contrib.auth import get_user_model

    user = get_user_model().objects.create_user("ui-user", password="x")
    client.force_login(user)
    response = client.get(reverse("webui:dashboard"))
    assert response.status_code == 200


@pytest.mark.django_db
def test_cron_create_edit_duplicate_run_and_delete(client, tmp_path, monkeypatch):
    """Cron jobs round-trip through create, edit, duplicate and delete (DB-only)."""
    from unittest.mock import patch

    from server.models.agents.agent import AgentModel
    from server.models.cron import Cronjob
    from server.models.project import Project

    project = Project.objects.create(
        name="cron-project", agentone_dir=str(tmp_path / "project-agentone")
    )
    agent = AgentModel.objects.create(name="cron-agent", parent_project=project)

    response = client.post(
        reverse("webui:cron_create"),
        {
            "name": "hourly-report",
            "schedule": "0 * * * *",
            "agent": str(agent.pk),
            "parent_project": str(project.pk),
            "message": "Write the report",
        },
    )
    assert response.status_code == 302
    cron = Cronjob.objects.get(name="hourly-report")
    assert cron.agent_id == agent.pk
    assert cron.next_run_at is not None
    assert cron.message.get() == "Write the report"

    response = client.post(
        reverse("webui:cron_edit", args=[cron.pk]),
        {
            "name": "daily-report",
            "schedule": "@daily",
            "agent": str(agent.pk),
            "parent_project": str(project.pk),
            "message": "Write the daily report",
        },
    )
    assert response.status_code == 302
    cron.refresh_from_db()
    assert cron.name == "daily-report"
    assert cron.schedule == "@daily"

    response = client.post(reverse("webui:cron_duplicate", args=[cron.pk]))
    assert response.status_code == 302
    copy = Cronjob.objects.get(name="daily-report-copy")
    assert copy.function_type == ""

    with patch("webui.features.cron.views.execute_cron_job") as execute:
        response = client.post(reverse("webui:cron_run_now", args=[cron.pk]))
    assert response.status_code == 302
    execute.assert_called_once_with(cron.pk)

    response = client.post(reverse("webui:cron_delete", args=[cron.pk]))
    assert response.status_code == 302
    assert not Cronjob.objects.filter(pk=cron.pk).exists()


@pytest.mark.django_db
def test_collection_edit_reprocess_and_delete(client, monkeypatch):
    from unittest.mock import patch

    from server.models.collections.data_collection import DataCollection

    collection = DataCollection.objects.create(name="webui-flow", collection_type="stream")

    response = client.post(
        reverse("webui:collection_edit", args=[collection.pk]),
        {
            "name": "webui-flow-renamed",
            "collection_type": "set",
            "is_active": "on",
            "description": "edited",
            "sources": '[{"type": "stream", "stream": "input"}]',
            "processor": '{"agent": "processor", "function": "handle"}',
            "on_removed": '{"agent": "cleaner", "function": "remove"}',
            "member_field": "item.id",
            "score_field": "item.score",
            "retroactive_on_source_change": "5",
            "max_reprocess": "7",
        },
    )
    assert response.status_code == 302
    collection.refresh_from_db()
    assert collection.name == "webui-flow-renamed"
    assert collection.collection_type == "set"
    assert collection.sources == [{"type": "stream", "stream": "input"}]
    assert collection.processor == {"agent": "processor", "function": "handle"}
    assert collection.on_removed == {"agent": "cleaner", "function": "remove"}
    assert collection.member_field == "item.id"
    assert collection.retroactive_on_source_change == 5
    assert collection.max_reprocess == 7

    with patch("server.tasks.reprocess_collection.reprocess_collection.delay") as delay:
        response = client.post(reverse("webui:collection_reprocess", args=[collection.pk]))
    assert response.status_code == 302
    assert "reprocessed=1" in response["Location"]
    delay.assert_called_once_with("webui-flow-renamed")

    response = client.post(reverse("webui:collection_delete", args=[collection.pk]))
    assert response.status_code == 302
    assert not DataCollection.objects.filter(pk=collection.pk).exists()


@pytest.mark.django_db
def test_workitem_board_filters_and_delete(client):
    from server.models.agents.agent import AgentModel
    from server.models.workitems.enums import WorkItemStatus
    from server.models.workitems.work_item import WorkItem

    agent_a = AgentModel.objects.create(name="filter-agent-a")
    agent_b = AgentModel.objects.create(name="filter-agent-b")
    WorkItem.objects.create(
        title="Review this", assigned_agent=agent_a,
        status=WorkItemStatus.IN_REVIEW, requires_verification=True,
    )
    WorkItem.objects.create(
        title="Blocked task", assigned_agent=agent_b,
        status=WorkItemStatus.BLOCKED,
    )
    WorkItem.objects.create(
        title="Backlog task", assigned_agent=agent_a,
        status=WorkItemStatus.BACKLOG,
    )

    page = client.get(
        reverse("webui:workitems_board"),
        {"assignee": "filter-agent-a"},
        HTTP_HX_REQUEST="true",
    )
    assert b"Review this" in page.content
    assert b"Backlog task" in page.content
    assert b"Blocked task" not in page.content

    page = client.get(
        reverse("webui:workitems_board"),
        {"verify": "required"},
        HTTP_HX_REQUEST="true",
    )
    assert b"Review this" in page.content
    assert b"Backlog task" not in page.content

    page = client.get(
        reverse("webui:workitems_board"),
        {"actionable": "1"},
        HTTP_HX_REQUEST="true",
    )
    assert b"Review this" in page.content
    assert b"Blocked task" in page.content
    assert b"Backlog task" not in page.content

    item = WorkItem.objects.get(title="Review this")
    response = client.post(reverse("webui:workitem_delete", args=[item.pk]))
    assert response.status_code == 302
    assert not WorkItem.objects.filter(pk=item.pk).exists()


@pytest.mark.django_db
def test_sidebar_nests_child_sessions_and_counts_subagents(client):
    """The chat sidebar shows child sessions under their parent."""
    from server.models.sessions.session import SessionModel

    parent = SessionModel.objects.create(name="Parent chat")
    SessionModel.objects.create(name="Child subagent", parent_session=parent)

    response = client.get(reverse("webui:chats_sidebar"))
    assert response.status_code == 200
    content = response.content
    assert b"Parent chat" in content
    assert b"Child subagent" in content
    assert b"session-tree-child" in content
    assert b"1 subagents" in content


@pytest.mark.django_db
def test_insights_analytics_filters_and_dashboard_inspect(client):
    from server.models.agents.agent import AgentModel
    from server.models.agents.agent_version import AgentVersionModel
    from server.models.queries.response import Response, ResponseStatus
    from server.models.sessions.session import SessionModel
    from server.models.sessions.session_version import SessionVersionModel
    from server.models.settings import SettingsModel
    from server.models.tasks.agent_task_call import AgentTaskCall

    agent = AgentModel.objects.create(name="insights-agent")
    agent_version = AgentVersionModel.objects.create(
        agent=agent, agent_settings=SettingsModel.objects.create()
    )
    session = SessionModel.objects.create(name="insights-session")
    session_version = SessionVersionModel.objects.create(
        session=session, agent=agent, pinned_agent_version=agent_version
    )

    Response.objects.create(
        session=session,
        session_version=session_version,
        status=ResponseStatus.SUCCESS,
        provider_name="provA",
        model_name="modelA",
        prompt_tokens=10,
        completion_tokens=5,
    )
    Response.objects.create(
        session=session,
        session_version=session_version,
        status=ResponseStatus.SUCCESS,
        provider_name="provB",
        model_name="modelB",
        prompt_tokens=20,
        completion_tokens=7,
    )

    page = client.get(
        reverse("webui:insights_tab", args=["analytics"]),
        {"provider": "provA", "range": "7d"},
    )
    assert page.status_code == 200
    assert page.context["provider_filter"] == "provA"
    assert page.context["range_key"] == "7d"
    assert [row["provider_name"] for row in page.context["providers"]] == ["provA"]

    from bs4 import BeautifulSoup

    soup = BeautifulSoup(page.content, "html.parser")
    form = soup.select_one("form.insights-filters")
    # Filter responses are full shells; select just the main view and stop the
    # form's swap attrs leaking onto its Reset link.
    assert form.get("hx-select") == ".main-view"
    assert "hx-target" in (form.get("hx-disinherit") or "")
    assert {row["model_name"] for row in page.context["models"]} == {"modelA"}
    assert page.context["analytics_stats"][0]["label"] == "Requests"

    page = client.get(
        reverse("webui:insights_tab", args=["analytics"]),
        {"range": "all", "model": "modelB"},
    )
    assert page.context["range_key"] == "all"
    assert {row["model_name"] for row in page.context["models"]} == {"modelB"}

    AgentTaskCall.objects.create(
        session=session,
        session_version=session_version,
        status="NEW",
        requires_approval=False,
        max_subtask_errors=0,
        max_subtask_error_rate=0,
        limit_subtask_parallel_runs=0,
        limit_per_instance_parallel_runs=0,
        max_retries=0,
        retry_delay=0,
        retry_requires_approval=False,
    )
    page = client.get(
        reverse("webui:insights_tab", args=["dashboard"]),
        {"agent": "insights-agent", "status": "NEW"},
    )
    assert page.context["inspect"]["count"] == 1
    assert page.context["inspect"]["agent"] == "insights-agent"

    page = client.get(
        reverse("webui:insights_tab", args=["dashboard"]), {"agent": "nobody"}
    )
    assert page.context["inspect"]["count"] == 0

    from webui.features.insights.views import _analytics_buckets

    assert _analytics_buckets("24h")[1] == "hour"
    assert _analytics_buckets("7d")[1] == "day"
    assert _analytics_buckets("30d")[1] == "day"
    assert _analytics_buckets("90d")[1] == "week"


@pytest.mark.django_db
def test_workspace_create_edit_access_roundtrip_and_delete(client, tmp_path):
    from server.models.workspace import WorkspaceModel

    ws_path = tmp_path / "roundtrip-space"
    ws_path.mkdir()
    payload = {
        "name": "roundtrip-space",
        "path": str(ws_path),
        "color": "#123456",
        "description": "temporary",
        "workflow_dir": "public/workflows",
        "storage": "inline",
        "local_only": "on",
        "access_read_default": "ask",
        "access_read_allow": "src/**\nlib/**",
        "access_read_ask": "docs/**",
        "access_read_deny": "secrets/**",
        "access_write_default": "deny",
        "access_write_allow": "out/**",
    }
    response = client.post(reverse("webui:workspace_create"), payload)
    assert response.status_code == 302
    workspace = WorkspaceModel.objects.get(name="roundtrip-space")
    assert workspace.path == str(ws_path)
    assert workspace.color == "#123456"
    assert workspace.access["read"]["default"] == "ask"
    assert workspace.access["read"]["allow"] == ["src/**", "lib/**"]
    assert workspace.access["write"]["default"] == "deny"
    assert workspace.access["write"]["allow"] == ["out/**"]
    assert workspace.local_only is True
    assert workspace.workflow_dir == "public/workflows"
    assert (ws_path / ".agentone").is_dir()

    payload.update(
        {
            "name": "roundtrip-space-edited",
            "description": "edited",
            "workflow_dir": "flows/agentone",
            "access_read_default": "deny",
            "access_read_allow": "changed/**",
            "access_write_default": "allow",
        }
    )
    payload.pop("local_only")  # unchecked checkbox clears the policy
    response = client.post(reverse("webui:workspace_edit", args=[workspace.pk]), payload)
    assert response.status_code == 302
    workspace.refresh_from_db()
    assert workspace.name == "roundtrip-space-edited"
    assert workspace.description == "edited"
    assert workspace.access["read"]["default"] == "deny"
    assert workspace.access["read"]["allow"] == ["changed/**"]
    assert workspace.access["write"]["default"] == "allow"
    assert workspace.local_only is False
    assert workspace.workflow_dir == "flows/agentone"

    response = client.post(reverse("webui:workspace_delete", args=[workspace.pk]))
    assert response.status_code == 302
    assert not WorkspaceModel.objects.filter(pk=workspace.pk).exists()


@pytest.mark.django_db
def test_project_create_edit_local_only_roundtrip(client, tmp_path):
    from unittest.mock import patch

    from server.models.project import Project

    manifest = tmp_path / "project-manifest"
    with patch("runtime.paths.central_project_dir", return_value=manifest), patch(
        "runtime.paths.ensure_private_dir"
    ):
        response = client.post(
            reverse("webui:project_create"),
            {"name": "local-roundtrip", "description": "first", "workflow_dir": "public/workflows", "local_only": "on"},
        )
    assert response.status_code == 302
    project = Project.objects.get(name="local-roundtrip")
    assert project.local_only is True
    assert project.workflow_dir == "public/workflows"

    with patch("runtime.paths.central_project_dir", return_value=manifest), patch(
        "runtime.paths.ensure_private_dir"
    ), patch("registry.loader.load_project_folder.load_scope_dir"):
        response = client.post(
            reverse("webui:project_edit", args=[project.pk]),
            {"name": "local-roundtrip", "description": "second", "workflow_dir": "flows", "local_only": "on"},
        )
    assert response.status_code == 302
    project.refresh_from_db()
    assert project.description == "second"
    assert project.local_only is True
    assert project.workflow_dir == "flows"

    with patch("runtime.paths.central_project_dir", return_value=manifest), patch(
        "runtime.paths.ensure_private_dir"
    ), patch("registry.loader.load_project_folder.load_scope_dir"):
        response = client.post(
            reverse("webui:project_edit", args=[project.pk]),
            {"name": "local-roundtrip", "description": "second"},
        )
    assert response.status_code == 302
    project.refresh_from_db()
    assert project.local_only is False
    assert project.workflow_dir == ""


@pytest.mark.django_db
def test_settings_tab_shows_identity_fields(client):
    session, _version = _session_with_version("settings-identity")
    response = client.get(
        reverse("webui:chat_panel_tab", args=[session.pk, "settings"])
    )
    assert response.status_code == 200
    assert b"settings-identity" in response.content
    assert b"settings-identity-agent" in response.content
    assert b"settings-name" in response.content
    assert b"v1" in response.content


@pytest.mark.django_db
def test_session_local_only_setting_can_be_set_and_reset(client):
    session, _version = _session_with_version("settings-local-only")
    url = reverse("webui:chat_setting", args=[session.pk])

    response = client.post(url, {"name": "local_only", "value": "true"})
    assert response.status_code == 200
    session.refresh_from_db()
    settings = session.latest_session_version.session_settings
    assert settings.local_only is True
    assert session.get_runtime().local_only is True

    response = client.post(
        url, {"name": "local_only", "action": "reset", "value": ""}
    )
    assert response.status_code == 200
    session.refresh_from_db()
    assert session.latest_session_version.session_settings.local_only is None
    assert session.get_runtime().local_only is False


@pytest.mark.django_db
def test_subagent_tab_lists_active_children_and_close(client):
    from server.models.sessions.session import SessionModel
    from server.models.enums.session_enums import SessionType

    session, _version = _session_with_version("subagents-close")
    child = SessionModel.objects.create(
        name="child-session",
        parent_session=session,
        session_type=SessionType.SUBSESSION,
    )
    response = client.get(
        reverse("webui:chat_panel_tab", args=[session.pk, "subagents"])
    )
    assert response.status_code == 200
    assert b"child-session" in response.content
    assert b"0 msgs" in response.content

    closed = client.post(
        reverse("webui:subagent_close", args=[session.pk, child.pk])
    )
    assert closed.status_code == 200
    child.refresh_from_db()
    assert child.is_active is False


@pytest.mark.django_db
def test_terminal_tab_shows_liveness_and_kill(client, monkeypatch):
    from server.models.terminal import TerminalSession
    import runtime.terminal as terminal_module

    session, _version = _session_with_version("terminal-kill")
    TerminalSession.objects.create(
        session=session,
        name="build",
        tmux_session_name=f"agentone-test-{session.pk}-build",
        status="running",
        cwd="/tmp",
    )
    monkeypatch.setattr(
        terminal_module,
        "list_terminals",
        lambda session_model: [
            {
                "name": "build",
                "status": "running",
                "tmux": f"agentone-test-{session.pk}-build",
                "alive": True,
                "cwd": "/tmp",
                "last_active_at": None,
            }
        ],
    )
    killed = {}
    monkeypatch.setattr(
        terminal_module,
        "kill_terminal",
        lambda session_model, name="default": killed.update(name=name),
    )
    response = client.get(
        reverse("webui:chat_panel_tab", args=[session.pk, "terminals"])
    )
    assert response.status_code == 200
    assert b"build" in response.content
    assert b"tmux live" in response.content
    # app.js bypasses the ETag path cache while this marker is present, so a
    # re-rendered terminal poller cannot answer 204 and stay on "Loading…".
    assert b"webui-detail-loading" in response.content

    response = client.post(
        reverse("webui:terminal_kill", args=[session.pk, "build"])
    )
    assert response.status_code == 200
    assert killed == {"name": "build"}


@pytest.mark.django_db
def test_new_chat_honours_agent_workspace_name_and_description(client, tmp_path):
    from server.models.sessions.session import SessionModel
    from server.models.workspace import WorkspaceModel

    agent = _session_with_version("new-chat-agent")[0].latest_session_version.agent
    workspace = WorkspaceModel.objects.create(
        name="new-chat-workspace",
        path=str(tmp_path),
        agentone_dir=str(tmp_path / ".agentone"),
    )
    response = client.post(
        reverse("webui:new_chat"),
        {
            "agent": agent.pk,
            "workspace": workspace.pk,
            "name": "custom-chat-name",
            "description": "Talk about the audit",
        },
    )
    assert response.status_code == 302
    session = SessionModel.objects.get(name="custom-chat-name")
    assert response["Location"] == reverse("webui:chat", args=[session.pk])
    version = session.latest_session_version
    assert version.description == "Talk about the audit"
    assert version.workspace_id == workspace.pk
    assert version.agent_id == agent.pk
    assert session.name_is_auto is False


@pytest.mark.django_db
def test_chats_page_offers_new_chat_form(client):
    from server.models.workspace import WorkspaceModel

    _session_with_version("chats-form")
    WorkspaceModel.objects.create(name="form-workspace", path="/tmp/form-workspace")
    response = client.get(reverse("webui:chats"))
    assert response.status_code == 200
    assert b'id="new-chat"' in response.content
    assert b"form-workspace" in response.content


# ── Local-time display ──────────────────────────────────────────────────────


def _seen_timezone(cookie: str) -> str:
    """Run one request through the timezone middleware and report what it saw."""
    seen = {}

    def view(request):
        seen["zone"] = str(dj_timezone.get_current_timezone())
        return HttpResponse("ok")

    request = RequestFactory().get("/app/")
    if cookie is not None:
        request.COOKIES[TIMEZONE_COOKIE] = cookie
    UserTimezoneMiddleware(view)(request)
    # The override is scoped to the request, never leaked to later work.
    assert str(dj_timezone.get_current_timezone()) == "UTC"
    return seen["zone"]


def test_browser_timezone_cookie_is_activated_for_the_request():
    assert _seen_timezone("America/New_York") == "America/New_York"


def test_browser_timezone_cookie_accepts_common_zone_name_shapes():
    assert _seen_timezone("Etc/GMT+5") == "Etc/GMT+5"
    assert _seen_timezone("Europe/Berlin") == "Europe/Berlin"


@pytest.mark.parametrize("cookie", [None, "", "Mars/Olympus", "../etc/passwd", "x" * 200])
def test_invalid_or_missing_timezone_cookie_falls_back_to_utc(cookie):
    assert _seen_timezone(cookie) == "UTC"


def test_clock_filter_renders_in_the_active_timezone():
    value = datetime(2026, 1, 1, 12, 0, tzinfo=dt_timezone.utc)
    assert clock(value) == "12:00"
    with dj_timezone.override("America/New_York"):
        assert clock(value) == "07:00"


def test_base_template_uses_the_same_timezone_cookie_name():
    from pathlib import Path

    from django.conf import settings

    base = Path(settings.BASE_DIR) / "webui/core/templates/layout/base.html"
    assert f'cookieName = "{TIMEZONE_COOKIE}"' in base.read_text(encoding="utf-8")


@pytest.mark.django_db
def test_full_request_renders_with_the_browser_timezone(client):
    response = client.get(
        reverse("webui:settings_tab", args=["system"]),
        HTTP_COOKIE=f"{TIMEZONE_COOKIE}=America/New_York",
    )
    assert response.status_code == 200
    assert b"Display timezone" in response.content
    assert b"America/New_York" in response.content


# ---------------------------------------------------------------------------
# Call graph presentation: tools vs framework plumbing vs subsessions
# ---------------------------------------------------------------------------

def test_framework_pipeline_calls_are_classified_as_plumbing():
    from types import SimpleNamespace

    from server.models.enums.task_enums import TaskType
    from webui.features.chats.parts.calls import call_kind, is_framework_call

    def fake(name, group, task_type):
        definition = SimpleNamespace(name=name, group_name=group)
        version = SimpleNamespace(task_type=task_type)
        return SimpleNamespace(
            task_definition=definition,
            task_definition_version=version,
            carguments_json={},
            status="ENDED",
            status_detail="ENDED_SUCCESS",
        )

    # Multiple definitions share a name ("call_llm_direct" is core in one
    # scope and subagents in another) — the name still marks plumbing.
    assert is_framework_call(fake("call_llm_direct", "subagents", TaskType.TASK))
    assert is_framework_call(fake("process_turn", "", TaskType.TASK))
    assert is_framework_call(fake("other_task", "core", TaskType.TASK))
    assert not is_framework_call(fake("read", "filesystem-read", TaskType.TOOL))
    assert not is_framework_call(fake("map", "core", TaskType.TASK))
    assert call_kind(fake("grep", "filesystem-read", TaskType.TOOL)) == "tool"


@pytest.mark.django_db
def test_calls_panel_lists_message_tools_not_every_session_call(client):
    from server.models.enums.message_enums import MessagePartType, MessageRole
    from server.models.enums.task_enums import TaskCallStatusDetail
    from server.models.message import Message, MessagePart
    from server.models.tasks.agent_task_call import AgentTaskCall
    from webui.features.chats.parts.calls import build_calls_panel

    session, version = _session_with_version("calls-panel-sources")
    tool = _task_call(
        session,
        version,
        detail=TaskCallStatusDetail.ENDED_SUCCESS,
        name="grep",
        args={"path": "docs/guide.md"},
    )
    _task_call(
        session, version, detail=TaskCallStatusDetail.ENDED_SUCCESS, name="build_llm_context"
    )
    from server.models.enums.task_enums import TaskCallStatus

    AgentTaskCall.objects.filter(pk=tool.pk).update(status=TaskCallStatus.ENDED)
    tool.refresh_from_db()
    message = Message.objects.create(
        role=MessageRole.ASSISTANT, session=session, session_version=version
    )
    MessagePart.objects.create(
        message=message,
        type=MessagePartType.TOOLCALL,
        tool_call=tool,
    )

    panel = build_calls_panel(session)
    assert [row["name"] for row in panel["call_rows"]] == ["grep"]
    assert panel["call_rows"][0]["hint"] == "docs/guide.md"
    assert panel["call_counts"]["finished"] == 1


@pytest.mark.django_db
def test_returned_call_reference_is_a_linkable_chip():
    from webui.features.chats.parts.calls import build_payload, payload_refs

    session, version = _session_with_version("call-ref-chip")
    call = _task_call(session, version, detail="ENDED_SUCCESS", name="delegate_task")

    payload = build_payload(
        {"result": {"_type": "AgentTaskCall", "pk": call.pk}}, max_text=100
    )
    chip = payload["rows"][0]["value"]
    assert chip["kind"] == "ref"
    assert chip["name"] == "delegate_task"
    assert chip["href"].endswith(f"/call/{call.pk}/detail")
    assert payload_refs({"_type": "AgentTaskCall", "pk": call.pk})


def test_payload_marks_display_truncation():
    from webui.features.chats.parts.calls import build_payload

    node = build_payload({"content": "x" * 5000}, max_text=100)
    content = node["rows"][0]["value"]
    assert content["kind"] == "text"
    assert content["truncated"] is True
    assert content["shown_chars"] == 100
    assert content["total_chars"] == 5000


@pytest.mark.django_db
def test_calls_panel_tab_renders_grouped_calls(client):
    from server.models.enums.message_enums import MessagePartType, MessageRole
    from server.models.enums.task_enums import TaskCallStatusDetail
    from server.models.message import Message, MessagePart

    session, version = _session_with_version("calls-panel-tab")
    call = _task_call(
        session,
        version,
        detail=TaskCallStatusDetail.ENDED_SUCCESS,
        name="read",
        args={"path": "README.md"},
    )
    message = Message.objects.create(
        role=MessageRole.ASSISTANT, session=session, session_version=version
    )
    MessagePart.objects.create(
        message=message,
        type=MessagePartType.TOOLCALL,
        tool_call=call,
    )

    response = client.get(reverse("webui:chat_panel_tab", args=[session.pk, "calls"]))
    assert response.status_code == 200
    body = response.content.decode()
    assert "webui-calls-panel" in body
    assert "webui-call-row" in body
    assert "README.md" in body


# ---------------------------------------------------------------------------
# Settings → Preferences account controls
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_account_tab_renders_controls_and_sidebar_link(client):
    from django.contrib.auth.models import User

    user = User.objects.create_user("alice", password="pw")
    client.force_login(user)

    body = client.get(reverse("webui:settings_tab", args=["account"])).content.decode()
    assert 'value="alice"' in body
    assert reverse("webui:account_username_change") in body
    assert reverse("webui:account_password_change") in body
    assert reverse("logout") in body
    assert "Change username" in body
    assert "Change password" in body
    assert "Log out" in body
    assert 'href="/app/settings/account"' in body
    assert 'data-sidebar-active-key="account"' in body


@pytest.mark.django_db
def test_account_controls_stay_off_other_settings_tabs(client):
    from django.contrib.auth.models import User

    user = User.objects.create_user("alice", password="pw")
    client.force_login(user)

    body = client.get(reverse("webui:settings_tab", args=["preferences"])).content.decode()
    assert "Change password" not in body
    assert "Log out" not in body
    assert reverse("webui:settings_tab", args=["account"]) in body  # sidebar link


@pytest.mark.django_db
def test_account_tab_hides_controls_for_anonymous_users(client):
    body = client.get(reverse("webui:settings_tab", args=["account"])).content.decode()
    assert "Change password" not in body
    assert "Log out" not in body
    assert "Sign in to manage your account." in body


@pytest.mark.django_db
def test_preferences_sections_keep_all_controls(client):
    body = client.get(reverse("webui:settings_tab", args=["preferences"])).content.decode()
    assert body.count('class="detail-card webui-pref-card"') == 2
    assert "Chat defaults" in body
    assert "Power &amp; local AI" in body
    for name in (
        "send_key",
        "default_route",
        "default_model",
        "prevent_sleep_when_local_ai",
        "min_battery_pct_for_caffeinate",
        "pause_local_ai_below_battery_pct",
        "sleep_guard_release_delay_minutes",
    ):
        assert f'name="{name}"' in body, name


@pytest.mark.django_db
def test_account_username_change_renames_in_place_and_keeps_session(client):
    from django.contrib.auth.models import User

    user = User.objects.create_user("alice", password="pw")
    client.force_login(user)

    response = client.post(reverse("webui:account_username_change"), {"username": "alice-new"})

    assert response.status_code == 302
    assert "account_saved=username" in response["Location"]
    user.refresh_from_db()
    assert user.username == "alice-new"
    assert int(client.session["_auth_user_id"]) == user.pk


@pytest.mark.django_db
def test_account_username_change_rejects_taken_or_invalid_names(client):
    from django.contrib.auth.models import User

    User.objects.create_user("alice", password="pw")
    User.objects.create_user("bob", password="pw")
    client.force_login(User.objects.get(username="alice"))
    url = reverse("webui:account_username_change")

    body = client.post(url, {"username": "bob"}).content.decode()
    assert "already taken" in body
    body = client.post(url, {"username": "bad name!"}).content.decode()
    assert "Enter a valid username" in body
    assert User.objects.filter(username="alice").exists()

    assert client.get(url).status_code == 405  # state-changing action requires POST


@pytest.mark.django_db
def test_account_password_change_updates_password_and_keeps_session(client):
    from django.contrib.auth.models import User

    user = User.objects.create_user("alice", password="old-pass")
    client.force_login(user)

    response = client.post(
        reverse("webui:account_password_change"),
        {
            "old_password": "old-pass",
            "new_password1": "new-pass",
            "new_password2": "new-pass",
        },
    )

    assert response.status_code == 302
    assert "account_saved=password" in response["Location"]
    user.refresh_from_db()
    assert user.check_password("new-pass")
    assert int(client.session["_auth_user_id"]) == user.pk


@pytest.mark.django_db
def test_account_password_change_rejects_wrong_current_password(client):
    from django.contrib.auth.models import User

    user = User.objects.create_user("alice", password="old-pass")
    client.force_login(user)

    response = client.post(
        reverse("webui:account_password_change"),
        {
            "old_password": "wrong-pass",
            "new_password1": "new-pass",
            "new_password2": "new-pass",
        },
    )

    assert response.status_code == 200
    assert "old password was entered incorrectly" in response.content.decode()
    user.refresh_from_db()
    assert user.check_password("old-pass")


@pytest.mark.django_db
def test_preferences_logout_ends_the_current_session(client):
    from django.contrib.auth.models import User

    user = User.objects.create_user("alice", password="pw")
    client.force_login(user)

    response = client.post(reverse("logout"))

    assert response.status_code == 302
    assert response["Location"] == "/accounts/login/"
    assert "_auth_user_id" not in client.session
    assert client.get("/")["Location"] == "/accounts/login/?next=/"


# ---------------------------------------------------------------------------
# Settings → System self-update card
# ---------------------------------------------------------------------------


@pytest.fixture
def update_panel(monkeypatch):
    """Stable context so these tests never touch git, Redis or GitHub."""
    from webui.features.settings import views as settings_views

    context = {
        "version": "0.1.0+abc1234",
        "release": "0.1.0",
        "short_commit": "abc1234",
        "branch": "main",
        "dirty": False,
        "dirty_paths": [],
        "dirty_path_preview": [],
        "dirty_path_extra": 0,
        "dirty_kind": "clean",
        "dirty_manifest_paths": [],
        "dirty_other_paths": [],
        "home_dir": "/Users/test/.agentone",
        "is_git": True,
        "remote_short_commit": "def5678",
        "behind": 2,
        "changelog": [
            {"short": "def5678", "subject": "Add thing"},
            {"short": "abc0001", "subject": "Fix bug"},
        ],
        "changelog_truncated": False,
        "update_available": True,
        "run": None,
        "is_running": False,
        "is_staff": False,
        "can_update": False,
        "status_url": reverse("webui:settings_update_status"),
        "check_url": reverse("webui:settings_update_check"),
        "run_url": reverse("webui:settings_update_run"),
        "migrate_url": reverse("webui:settings_dirty_migrate"),
        "undo_url": reverse("webui:settings_dirty_undo"),
        "merge_url": reverse("webui:settings_dirty_merge"),
        "resolve_busy": False,
        "merge_preference": "",
    }
    monkeypatch.setattr(settings_views, "_update_context", lambda request: dict(context))
    return context


@pytest.mark.django_db
def test_system_tab_renders_update_card(client, update_panel):
    response = client.get(reverse("webui:settings_tab", args=["system"]))

    assert response.status_code == 200
    body = response.content.decode()
    assert 'id="agentone-update-panel"' in body
    assert "0.1.0+abc1234" in body
    assert "2 updates available" in body
    assert "What’s new" in body
    assert "Add thing" in body
    assert "Fix bug" in body


@pytest.mark.django_db
def test_update_check_shows_in_flight_status(client, update_panel):
    from django.contrib.auth.models import User

    user = User.objects.create_user(username="admin", password="pw", is_staff=True)
    client.force_login(user)
    update_panel["is_staff"] = True
    update_panel["can_update"] = True

    body = client.get(reverse("webui:settings_tab", args=["system"])).content.decode()

    assert 'hx-disabled-elt="this"' in body
    assert 'hx-indicator=".update-check-status"' in body
    assert 'role="status"' in body
    assert "Checking for updates…" in body


@pytest.mark.django_db
def test_update_status_fragment(client, update_panel):
    from django.contrib.auth.models import User

    user = User.objects.create_user(username="admin", password="pw", is_staff=True)
    client.force_login(user)
    response = client.get(reverse("webui:settings_update_status"))

    assert response.status_code == 200
    assert response["Cache-Control"] == "private, no-store"
    assert b"<!DOCTYPE" not in response.content
    assert b"agentone-update-panel" in response.content


@pytest.mark.django_db
def test_update_actions_are_staff_only(client, update_panel):
    from django.contrib.auth.models import User

    check_url = reverse("webui:settings_update_check")
    run_url = reverse("webui:settings_update_run")
    status_url = reverse("webui:settings_update_status")

    assert client.post(check_url).status_code == 403
    assert client.post(run_url).status_code == 403
    assert client.get(status_url).status_code == 403
    assert client.get(check_url).status_code == 405  # state-changing action requires POST

    user = User.objects.create_user(username="regular", password="pw")
    client.force_login(user)
    assert client.post(check_url).status_code == 403
    assert client.post(run_url).status_code == 403
    assert client.get(status_url).status_code == 403


@pytest.mark.django_db
def test_staff_can_check_and_queue_update(client, update_panel, monkeypatch):
    from django.contrib.auth.models import User

    from launcher import tasks, update_state

    user = User.objects.create_user(username="admin", password="pw", is_staff=True)
    client.force_login(user)

    queued = {}
    monkeypatch.setattr(update_state, "current_run", lambda: None)
    monkeypatch.setattr(update_state, "reserve_queue", lambda: True)
    monkeypatch.setattr(update_state, "release_queue", lambda: None)
    monkeypatch.setattr(update_state, "start_run", lambda version: {"id": "run123", "status": "running"})
    monkeypatch.setattr(update_state, "finish_run", lambda *args, **kwargs: None)
    monkeypatch.setattr(tasks.update_agentone, "delay", lambda run_id: queued.setdefault("id", run_id))
    monkeypatch.setattr(
        "runtime.version.get_version_info",
        lambda *args, **kwargs: {"version": "0.1.0+abc1234"},
    )
    monkeypatch.setattr("runtime.version.update_status", lambda *args, **kwargs: {})

    check = client.post(reverse("webui:settings_update_check"))
    run = client.post(reverse("webui:settings_update_run"))

    assert check.status_code == 200
    assert run.status_code == 200
    assert queued["id"] == "run123"


@pytest.mark.django_db
def test_running_update_shows_logs_and_polling(client, update_panel):
    from django.contrib.auth.models import User

    user = User.objects.create_user(username="admin", password="pw", is_staff=True)
    client.force_login(user)
    update_panel["is_staff"] = True
    update_panel["is_running"] = True
    update_panel["can_update"] = False
    update_panel["run"] = {
        "status": "running",
        "started_at": "2026-11-22T10:00:00+00:00",
        "finished_at": "",
        "error": "",
        "logs": [{"time": "2026-11-22T10:00:01+00:00", "level": "info", "message": "Fetching remote"}],
    }

    response = client.get(reverse("webui:settings_update_status"))
    body = response.content.decode()

    assert "Fetching remote" in body
    assert 'hx-trigger="every 2s"' in body


@pytest.mark.django_db
def test_non_staff_cannot_see_update_logs(client, update_panel):
    update_panel["run"] = {
        "status": "failed",
        "started_at": "2026-11-22T10:00:00+00:00",
        "finished_at": "",
        "error": "sudo -n supervisorctl restart agentone-server",
        "logs": [{"time": "2026-11-22T10:00:01+00:00", "level": "info", "message": "secret log line"}],
    }

    response = client.get(reverse("webui:settings_tab", args=["system"]))
    body = response.content.decode()

    assert response.status_code == 200
    assert "secret log line" not in body
    assert "sudo -n supervisorctl" not in body


@pytest.mark.django_db
def test_dirty_manifest_changes_suggest_migration_chat(client, update_panel):
    from django.contrib.auth.models import User

    user = User.objects.create_user(username="admin", password="pw", is_staff=True)
    client.force_login(user)
    update_panel.update({
        "is_staff": True,
        "dirty": True,
        "dirty_kind": "agentone",
        "dirty_paths": [".agentone/agents/foo/agent.md"],
        "dirty_path_preview": [".agentone/agents/foo/agent.md"],
        "dirty_manifest_paths": [".agentone/agents/foo/agent.md"],
        "can_update": False,
    })

    body = client.get(reverse("webui:settings_tab", args=["system"])).content.decode()

    assert "ships with AgentOne and is replaced on every update" in body
    assert "Start migration chat" in body
    assert reverse("webui:settings_dirty_migrate") in body
    assert "Merge with local changes" not in body


@pytest.mark.django_db
def test_dirty_code_changes_offer_merge_and_undo(client, update_panel):
    from django.contrib.auth.models import User

    user = User.objects.create_user(username="admin", password="pw", is_staff=True)
    client.force_login(user)
    update_panel.update({
        "is_staff": True,
        "dirty": True,
        "dirty_kind": "code",
        "dirty_paths": ["launcher/updates.py"],
        "dirty_path_preview": ["launcher/updates.py"],
        "dirty_other_paths": ["launcher/updates.py"],
        "can_update": False,
    })

    body = client.get(reverse("webui:settings_tab", args=["system"])).content.decode()

    assert "outside <code>.agentone/</code>" in body
    assert "Merge with local changes" in body
    assert "Undo local changes (keeps a stash)" in body
    assert 'name="preference" value="local"' in body
    assert 'name="preference" value="remote"' in body
    assert "Start migration chat" not in body


@pytest.mark.django_db
def test_dirty_mixed_changes_offer_both_paths(client, update_panel):
    from django.contrib.auth.models import User

    user = User.objects.create_user(username="admin", password="pw", is_staff=True)
    client.force_login(user)
    update_panel.update({
        "is_staff": True,
        "dirty": True,
        "dirty_kind": "mixed",
        "dirty_paths": [".agentone/scripts/foo.py", "launcher/updates.py"],
        "dirty_path_preview": [".agentone/scripts/foo.py", "launcher/updates.py"],
        "dirty_manifest_paths": [".agentone/scripts/foo.py"],
        "dirty_other_paths": ["launcher/updates.py"],
        "can_update": False,
    })

    body = client.get(reverse("webui:settings_tab", args=["system"])).content.decode()

    assert "Start migration chat" in body
    assert "Merge with local changes" in body


@pytest.mark.django_db
def test_migration_button_starts_a_chat(client, monkeypatch):
    from django.contrib.auth.models import User

    from webui.features.settings import sessions

    user = User.objects.create_user(username="admin", password="pw", is_staff=True)
    client.force_login(user)
    monkeypatch.setattr(
        "webui.features.settings.views._dirty_status",
        lambda: {
            "dirty": True,
            "version": "0.1.0+abc",
            "dirty_paths": [".agentone/agents/foo/agent.md"],
        },
    )
    started = {}

    def fake_migration(paths, **kwargs):
        started["paths"] = paths
        return 42

    monkeypatch.setattr(sessions, "start_migration_session", fake_migration)

    response = client.post(reverse("webui:settings_dirty_migrate"))

    assert response.status_code == 302
    assert response["Location"] == "/app/chat/42"
    assert started["paths"] == [".agentone/agents/foo/agent.md"]


@pytest.mark.django_db
def test_dirty_resolution_views_are_staff_only(client):
    for name in ("settings_dirty_migrate", "settings_dirty_undo", "settings_dirty_merge"):
        assert client.post(reverse(f"webui:{name}")).status_code == 403


@pytest.mark.django_db
def test_merge_action_queues_task_with_preference(client, monkeypatch):
    from django.contrib.auth.models import User

    from launcher import tasks, update_state

    user = User.objects.create_user(username="admin", password="pw", is_staff=True)
    client.force_login(user)
    monkeypatch.setattr(
        "webui.features.settings.views._dirty_status",
        lambda: {"dirty": True, "version": "0.1.0+abc", "dirty_paths": ["launcher/updates.py"]},
    )
    monkeypatch.setattr(update_state, "current_run", lambda: None)
    monkeypatch.setattr(update_state, "reserve_queue", lambda: True)
    monkeypatch.setattr(update_state, "release_queue", lambda: None)
    monkeypatch.setattr(update_state, "start_run", lambda version, action="update": {"id": "run42", "status": "running"})
    monkeypatch.setattr(update_state, "finish_run", lambda *args, **kwargs: None)
    queued = {}
    monkeypatch.setattr(
        tasks.resolve_local_changes, "delay",
        lambda run_id, action, preference: queued.update(id=run_id, action=action, preference=preference),
    )

    response = client.post(reverse("webui:settings_dirty_merge"), {"preference": "local"})

    assert response.status_code == 200
    assert queued == {"id": "run42", "action": "merge", "preference": "local"}


def _provider_status_fixture():
    """Provider with one failed query, used by the status-card UI tests."""
    from server.models.agents.agent import AgentModel
    from server.models.agents.agent_version import AgentVersionModel
    from server.models.providers.ai_model_offering import AiModelOffering
    from server.models.providers.api_key import ApiKey
    from server.models.providers.api_provider import ApiProvider
    from server.models.queries.query import Query, QueryStatus
    from server.models.queries.response import Response, ResponseStatus
    from server.models.sessions.session import SessionModel
    from server.models.sessions.session_version import SessionVersionModel
    from server.models.settings import SettingsModel

    provider = ApiProvider.objects.create(name="Status UI Provider")
    key = ApiKey.objects.create(api_provider=provider, key="secret-status-key", comment="primary")
    model = AiModelOffering.objects.create(
        api_provider=provider, name="Status UI Model", provider_model_id="status-ui"
    )
    agent = AgentModel.objects.create(name="status-ui-agent")
    version = AgentVersionModel.objects.create(
        agent=agent, agent_settings=SettingsModel.objects.create()
    )
    session = SessionModel.objects.create(name="status-ui-session")
    sv = SessionVersionModel.objects.create(
        session=session, agent=agent, pinned_agent_version=version
    )
    query = Query.objects.create(
        session=session, session_version=sv, apikey=key, status=QueryStatus.FAILURE
    )
    Response.objects.create(
        query=query,
        session=session,
        session_version=sv,
        status=ResponseStatus.FAILURE,
        aimodel=model,
        error_type="rate_limit",
        error_message="provider_rate_limit",
    )
    return provider, key


@pytest.mark.django_db
def test_provider_detail_shows_rate_limit_and_recent_error_rate(client):
    provider, key = _provider_status_fixture()
    key.record_provider_cooldown(120, reason="provider_rate_limit")

    response = client.get(reverse("webui:provider_detail", args=[provider.pk]))
    assert response.status_code == 200
    content = response.content
    assert b"Recent errors" in content
    assert b"100.0% of 1 completed queries" in content
    assert b"1 rate limit" in content
    assert b"rate limited" in content
    assert b"cooldown_until" in content
    assert b"secret-status-key" not in content


@pytest.mark.django_db
def test_settings_providers_table_shows_rate_limit_and_error_rate(client):
    provider, key = _provider_status_fixture()
    key.record_provider_cooldown(120, reason="provider_rate_limit")

    response = client.get(reverse("webui:settings_tab", args=["providers"]))
    assert response.status_code == 200
    assert b"Status UI Provider" in response.content
    assert b"rate limited" in response.content
    assert b"100.0% errors" in response.content
    assert b"secret-status-key" not in response.content


@pytest.mark.django_db
def test_insights_providers_table_shows_rate_limit_and_error_rate(client):
    provider, key = _provider_status_fixture()
    key.record_provider_cooldown(120, reason="provider_rate_limit")

    response = client.get(
        reverse("webui:insights_tab", args=["providers"]), {"show_keyless": "1"}
    )
    assert response.status_code == 200
    assert b"Status UI Provider" in response.content
    assert b"rate limited" in response.content
    assert b"100.0% errors" in response.content
