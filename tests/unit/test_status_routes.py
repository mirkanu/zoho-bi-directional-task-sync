"""Unit tests for the status page routes — GET /status and GET /status.json.

Covers: the HTML page and the JSON payload agree, the page renders every
section, a failing dependency is named rather than crashing the page, the
empty-feed case, and the fact that mounting the status router leaves the
pre-existing health and webhook routes alone.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.status import data as status_data
from app.status.probe import PROBE_FAILED, PROBE_OK, ProbeResult
from app.status.router import router


def _make_app(session_factory=None, redis=None):
    app = FastAPI()
    app.include_router(router)
    app.state.redis = redis or MagicMock(zcard=AsyncMock(return_value=0))
    app.state.session_factory = session_factory or MagicMock()
    return app


def _session_factory_with(rows=None, scalars=None):
    sess = AsyncMock()
    queue = list(scalars or [])
    if rows is not None:
        queue.insert(0, rows)

    def _make_result(value):
        r = MagicMock()
        if isinstance(value, list):
            r.scalars = MagicMock(return_value=MagicMock(all=MagicMock(return_value=value)))
            r.all = MagicMock(return_value=value)
            r.scalar_one = MagicMock(return_value=0)
            r.scalar_one_or_none = MagicMock(return_value=None)
        else:
            r.scalars = MagicMock(return_value=MagicMock(all=MagicMock(return_value=[])))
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

    async def _read_counters(factory):
        return state["counters"]

    async def _read_activity(factory):
        return status_data.Activity(
            reconciler_last_run=datetime.now(timezone.utc),
            nirvana_poll_last_run=datetime.now(timezone.utc),
            orphan_sweep_last_run=datetime.now(timezone.utc),
        )

    async def _read_failures(factory):
        return 0

    async def _read_queue_depth(redis):
        return 0

    async def _probe():
        return ProbeResult(state["probe"], "reachable" if state["probe"] == PROBE_OK else "boom")

    monkeypatch.setattr(status_data, "read_feed", _read_feed)
    monkeypatch.setattr(status_data, "read_counters", _read_counters)
    monkeypatch.setattr(status_data, "read_activity", _read_activity)
    monkeypatch.setattr(status_data, "read_failures_last_hour", _read_failures)
    monkeypatch.setattr(status_data, "read_queue_depth", _read_queue_depth)
    monkeypatch.setattr("app.status.router.probe_zoho", _probe)
    return state


class TestStatusRoutes:
    def test_status_page_renders(self, patched):
        client = TestClient(_make_app())
        resp = client.get("/status")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]
        assert "Zoho" in resp.text

    def test_status_json_matches_the_page_verdict(self, patched):
        client = TestClient(_make_app())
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
        client = TestClient(_make_app())
        html = client.get("/status").text
        assert "741520000020166004" in html
        assert "vanished" in html
        assert "orphan" in html

    def test_page_shows_the_empty_feed_message(self, patched):
        patched["feed"] = []
        client = TestClient(_make_app())
        html = client.get("/status").text
        assert "No changes recorded yet" in html

    def test_page_shows_kill_switch_labels(self, patched):
        client = TestClient(_make_app())
        html = client.get("/status").text
        assert "Zoho deletion paths" in html
        assert "Email notifications" in html

    def test_zoho_probe_failure_is_degraded_and_named(self, patched):
        patched["probe"] = PROBE_FAILED
        client = TestClient(_make_app())
        html = client.get("/status").text
        assert "DEGRADED" in html
        assert "zoho api" in html

    def test_database_failure_is_down_and_named(self, patched, monkeypatch):
        async def _boom(factory, limit=status_data.FEED_LIMIT):
            raise RuntimeError("db is gone")

        monkeypatch.setattr(status_data, "read_feed", _boom)
        client = TestClient(_make_app())
        resp = client.get("/status")
        # The page still renders — an unreachable database is not a 500.
        assert resp.status_code == 200
        assert "DOWN" in resp.text
        assert "database" in resp.text

    def test_redis_failure_is_down_and_named(self, patched, monkeypatch):
        async def _boom(redis):
            raise RuntimeError("redis is gone")

        monkeypatch.setattr(status_data, "read_queue_depth", _boom)
        client = TestClient(_make_app())
        resp = client.get("/status")
        assert resp.status_code == 200
        assert "DOWN" in resp.text
        assert "queue backend" in resp.text

    def test_auto_refresh_points_at_the_json_endpoint(self, patched):
        client = TestClient(_make_app())
        html = client.get("/status").text
        assert "/status.json" in html
        assert "30000" in html

    def test_page_has_no_write_controls(self, patched):
        client = TestClient(_make_app())
        html = client.get("/status").text
        assert "<form" not in html.lower()
        assert "<button" not in html.lower()
        assert "<input" not in html.lower()

    def test_only_read_routes_are_exposed(self, patched):
        client = TestClient(_make_app())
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
        client = TestClient(app)
        resp = client.get("/health")
        assert resp.status_code in (200, 503)
        body = resp.json()
        for key in ("status", "last_sync", "queue", "errors_24h", "active_tasks"):
            assert key in body
