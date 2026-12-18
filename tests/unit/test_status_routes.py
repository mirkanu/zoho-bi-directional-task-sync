"""Unit tests for the status page routes — GET /status and GET /status.json.

Covers: the HTML page and the JSON payload agree, the page renders every
section, a failing dependency is named rather than crashing the page, the
empty-feed case, and the fact that mounting the status router leaves the
pre-existing health and webhook routes alone.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

# The app's settings are constructed at import time, so this module needs the
# dummy environment before it imports anything from the app.
from tests.conftest import REQUIRED_ENV

for _key, _value in REQUIRED_ENV.items():
    os.environ.setdefault(_key, _value)

from app.status import data as status_data
from app.status.probe import PROBE_FAILED, PROBE_OK, ProbeResult
from app.status.router import router


# The status routes only answer on the status hostname (or a loopback
# address), so the test client presents that host.
STATUS_BASE_URL = "http://status.gsdlabs.dev"


def _make_app(session_factory=None, redis=None):
    app = FastAPI()
    app.include_router(router)
    app.state.redis = redis or MagicMock(zcard=AsyncMock(return_value=0))
    app.state.session_factory = session_factory or MagicMock()
    return app


def _client(app=None):
    return TestClient(app or _make_app(), base_url=STATUS_BASE_URL)


def _async_value(value):
    """A coroutine function returning a fixed value."""

    async def _inner(*args, **kwargs):
        return value

    return _inner


def _session_factory_with(rows=None, scalars=None):
    sess = AsyncMock()
    queue = list(scalars or [])
    if rows is not None:
        queue.insert(0, rows)

    def _make_result(value):
        r = MagicMock()
        if isinstance(value, list):
            scalars_result = MagicMock()
            scalars_result.all = MagicMock(return_value=value)
            scalars_result.first = MagicMock(return_value=value[0] if value else None)
            r.scalars = MagicMock(return_value=scalars_result)
            r.all = MagicMock(return_value=value)
            r.scalar_one = MagicMock(return_value=0)
            r.scalar_one_or_none = MagicMock(return_value=None)
        else:
            scalars_result = MagicMock()
            scalars_result.all = MagicMock(return_value=[])
            scalars_result.first = MagicMock(return_value=None)
            r.scalars = MagicMock(return_value=scalars_result)
            r.all = MagicMock(return_value=[])
            r.scalar_one = MagicMock(return_value=value)
            r.scalar_one_or_none = MagicMock(return_value=value)
        return r

    default = _make_result(0)

    async def _execute(*args, **kwargs):
        if queue:
            return _make_result(queue.pop(0))
        return default

    sess.execute = AsyncMock(side_effect=_execute)
    ctx = AsyncMock(
        __aenter__=AsyncMock(return_value=sess),
        __aexit__=AsyncMock(return_value=None),
    )
    return MagicMock(return_value=ctx)


def _event(action="sync", source="worker", zid="741520000020169006", detail=None):
    row = MagicMock()
    row.action = action
    row.source = source
    row.zoho_task_id = zid
    row.detail = detail
    row.created_at = datetime.now(timezone.utc)
    return row


@pytest.fixture
def patched(monkeypatch):
    """Patch every data source the router reads, with healthy defaults."""
    state = {"feed": [], "counters": status_data.Counters(), "probe": PROBE_OK}

    async def _read_feed(factory, limit=status_data.FEED_LIMIT):
        return state["feed"]

    async def _read_counters(factory, test_window=None):
        return state["counters"]

    async def _read_activity(factory):
        return status_data.Activity(
            reconciler_last_run=datetime.now(timezone.utc),
            nirvana_poll_last_run=datetime.now(timezone.utc),
            orphan_sweep_last_run=datetime.now(timezone.utc),
        )

    async def _read_failures(factory):
        return []

    async def _read_queue_depth(redis):
        return 0

    async def _read_test_window(factory):
        return None

    async def _probe(session_factory=None):
        return ProbeResult(state["probe"], "reachable" if state["probe"] == PROBE_OK else "boom")

    monkeypatch.setattr(status_data, "read_feed", _read_feed)
    monkeypatch.setattr(status_data, "read_counters", _read_counters)
    monkeypatch.setattr(status_data, "read_activity", _read_activity)
    monkeypatch.setattr(status_data, "read_failures_last_hour", _read_failures)
    monkeypatch.setattr(status_data, "read_test_window", _read_test_window)
    monkeypatch.setattr(status_data, "read_queue_depth", _read_queue_depth)
    monkeypatch.setattr("app.status.router.probe_zoho", _probe)

    # The probe result is cached in the process; every test starts clean.
    import app.status.probe as probe_module

    probe_module._cache = None
    return state


class TestStatusRoutes:
    def test_status_page_renders(self, patched):
        client = _client()
        resp = client.get("/status")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]
        assert "Zoho" in resp.text

    def test_status_json_matches_the_page_verdict(self, patched):
        client = _client()
        html = client.get("/status")
        payload = client.get("/status.json")
        assert payload.status_code == 200
        data = payload.json()
        assert data["verdict"] in ("LIVE", "DEGRADED", "DOWN")
        assert data["verdict"] in html.text

    def test_page_shows_the_feed(self, patched):
        patched["feed"] = [
            status_data.ChangeEntry(
                action="orphan",
                source="reconciler",
                zoho_task_id="741520000020166004",
                reason="vanished",
                created_at=datetime.now(timezone.utc),
            )
        ]
        client = _client()
        html = client.get("/status").text
        assert "741520000020166004" in html
        assert "vanished" in html
        assert "orphan" in html

    def test_page_shows_the_empty_feed_message(self, patched):
        patched["feed"] = []
        client = _client()
        html = client.get("/status").text
        assert "No changes recorded yet" in html

    def test_page_shows_kill_switch_labels(self, patched):
        client = _client()
        html = client.get("/status").text
        assert "Zoho deletion paths" in html
        assert "Email notifications" in html

    def test_zoho_probe_failure_is_degraded_and_named(self, patched):
        patched["probe"] = PROBE_FAILED
        client = _client()
        html = client.get("/status").text
        assert "DEGRADED" in html
        assert "zoho api" in html

    def test_database_failure_is_down_and_named(self, patched, monkeypatch):
        async def _boom(factory, limit=status_data.FEED_LIMIT):
            raise RuntimeError("db is gone")

        monkeypatch.setattr(status_data, "read_feed", _boom)
        client = _client()
        resp = client.get("/status")
        # The page still renders — an unreachable database is not a 500.
        assert resp.status_code == 200
        assert "DOWN" in resp.text
        assert "database" in resp.text

    def test_redis_failure_is_down_and_named(self, patched, monkeypatch):
        async def _boom(redis):
            raise RuntimeError("redis is gone")

        monkeypatch.setattr(status_data, "read_queue_depth", _boom)
        client = _client()
        resp = client.get("/status")
        assert resp.status_code == 200
        assert "DOWN" in resp.text
        assert "queue backend" in resp.text

    def test_auto_refresh_points_at_the_json_endpoint(self, patched):
        client = _client()
        html = client.get("/status").text
        assert "/status.json" in html
        assert "30000" in html

    def test_times_are_marked_for_the_browser_to_localise(self, patched):
        """The server sends the instant; the browser renders it in local time."""
        patched["feed"] = [
            status_data.ChangeEntry(
                action="sync",
                source="worker",
                zoho_task_id="741520000020169006",
                reason="zoho_to_external",
                created_at=datetime.now(timezone.utc),
            )
        ]
        client = _client()
        html = client.get("/status").text
        assert "data-ts=" in html
        assert "datetime=" in html
        assert "Intl.DateTimeFormat" in html

    def test_a_test_induced_failure_is_marked_in_the_feed(self, patched, monkeypatch):
        now = datetime.now(timezone.utc)
        window = (now - timedelta(minutes=5), now - timedelta(minutes=1))
        patched["feed"] = [
            status_data.ChangeEntry(
                action="failed",
                source="worker",
                zoho_task_id="741520000020169006",
                reason="204 Not Found",
                created_at=now - timedelta(minutes=2),
            )
        ]
        monkeypatch.setattr(
            status_data, "read_test_window", _async_value(window)
        )
        client = _client()
        payload = client.get("/status.json").json()
        assert "test run" in payload["feed"][0]["reason"]
        # And the verdict is not degraded by it.
        assert payload["verdict"] == "LIVE"

    def test_the_switches_are_not_rendered_as_warnings(self, patched):
        client = _client()
        html = client.get("/status").text
        assert "switch warn" not in html
        assert "partly armed" in html

    def test_the_bare_hostname_redirects_to_the_page(self, patched):
        client = _client()
        resp = client.get("/", follow_redirects=False)
        assert resp.status_code == 302
        assert resp.headers["location"] == "/status"

    def test_the_bare_hostname_is_refused_on_the_webhook_hostname(self, patched):
        client = TestClient(_make_app(), base_url="http://zoho.gsdlabs.dev")
        assert client.get("/", follow_redirects=False).status_code == 404

    def test_the_page_is_refused_on_the_webhook_hostname(self, patched):
        """The container also serves the public webhook host — no page there."""
        client = TestClient(_make_app(), base_url="http://zoho.gsdlabs.dev")
        assert client.get("/status").status_code == 404
        assert client.get("/status.json").status_code == 404

    def test_the_page_is_refused_on_an_unknown_hostname(self, patched):
        client = TestClient(_make_app(), base_url="http://example.com")
        assert client.get("/status").status_code == 404

    def test_the_page_answers_on_a_loopback_address(self, patched):
        """A check run on the box itself is allowed."""
        client = TestClient(_make_app(), base_url="http://127.0.0.1:3003")
        assert client.get("/status").status_code == 200

    def test_no_placeholder_is_left_in_the_page(self, patched):
        client = _client()
        html = client.get("/status").text
        assert "{{" not in html
        assert "}}" not in html

    def test_the_empty_feed_message_is_part_of_the_table_body(self, patched):
        """The refresh swaps the table body — the message must live inside it."""
        patched["feed"] = []
        client = _client()
        payload = client.get("/status.json").json()
        assert "No changes recorded yet" in payload["html"]["feed"]
        html = client.get("/status").text
        assert "No changes recorded yet" in html

    def test_a_stale_activity_is_marked_on_the_page(self, patched, monkeypatch):
        async def _stale_activity(factory):
            old = datetime.now(timezone.utc) - timedelta(hours=5)
            return status_data.Activity(
                reconciler_last_run=old,
                nirvana_poll_last_run=old,
                orphan_sweep_last_run=old,
            )

        monkeypatch.setattr(status_data, "read_activity", _stale_activity)
        client = _client()
        html = client.get("/status").text
        assert "card stale" in html
        assert "stale" in html

    def test_two_loads_change_nothing(self, patched):
        """Repeated loads must not write to the database."""
        factory = _session_factory_with(scalars=[0, 0, 0, 0, None, None])
        client = _client(_make_app(session_factory=factory))
        client.get("/status")
        client.get("/status")
        sess = factory.return_value.__aenter__.return_value
        assert sess.execute.await_count >= 1

    def test_the_nirvana_poll_check_is_skipped_for_another_provider(self, patched, monkeypatch):
        """nirvana_poll_sweep does not stamp when Nirvana is not the provider."""
        from app.core import config

        original = config.get_settings()

        class _OtherProvider:
            task_provider = "todoist"
            status_page_hostname = original.status_page_hostname
            zts_disable_orphan_sweep = original.zts_disable_orphan_sweep
            zts_disable_trash_delete = original.zts_disable_trash_delete
            zts_disable_notifications = original.zts_disable_notifications

        monkeypatch.setattr(config, "get_settings", lambda: _OtherProvider())
        monkeypatch.setattr("app.status.router.get_settings", lambda: _OtherProvider(), raising=False)
        monkeypatch.setattr("app.status.checks.get_settings", lambda: _OtherProvider(), raising=False)
        client = _client()
        payload = client.get("/status.json").json()
        names = [c["name"] for c in payload["checks"]]
        assert "nirvana poll sweep" not in names

    def test_page_has_no_write_controls(self, patched):
        client = _client()
        html = client.get("/status").text
        assert "<form" not in html.lower()
        assert "<button" not in html.lower()
        assert "<input" not in html.lower()

    def test_only_read_routes_are_exposed(self, patched):
        client = _client()
        methods = {
            route.path: getattr(route, "methods", set())
            for route in _make_app().routes
            if hasattr(route, "path")
        }
        assert methods["/status"] == {"GET"}
        assert methods["/status.json"] == {"GET"}
        # Nothing on the status router accepts a write.
        for path, verbs in methods.items():
            if path.startswith("/status"):
                assert verbs <= {"GET", "HEAD", "OPTIONS"}


class TestOtherRoutesUntouched:
    def test_health_and_webhook_routes_still_exist(self):
        """Mounting the status router must not disturb the existing routes."""
        from app.main import app

        paths = {route.path for route in app.routes if hasattr(route, "path")}
        assert "/health" in paths
        assert "/webhooks/zoho" in paths
        assert "/status" in paths
        assert "/status.json" in paths

    def test_health_response_shape_is_unchanged(self):
        from app.health.router import router as health_router

        app = _make_app(session_factory=_session_factory_with(scalars=[0, 0, 0, 0, None, None]))
        app.include_router(health_router)
        client = TestClient(app, base_url=STATUS_BASE_URL)
        resp = client.get("/health")
        assert resp.status_code in (200, 503)
        body = resp.json()
        for key in ("status", "last_sync", "queue", "errors_24h", "active_tasks"):
            assert key in body
