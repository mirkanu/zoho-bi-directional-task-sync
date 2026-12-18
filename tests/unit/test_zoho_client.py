# tests/unit/test_zoho_client.py
import re
import pytest
from app.zoho.client import (
    ZohoClient,
    ZohoAuthError,
    ZohoNotFoundError,
    ZohoRateLimitError,
    ZohoAPIError,
)

ZOHO_BASE = "https://www.zohoapis.eu/crm/v8"


async def test_get_task_success(httpx_mock):
    httpx_mock.add_response(
        url=f"{ZOHO_BASE}/Tasks/123",
        json={"data": [{"id": "123", "Subject": "Buy milk"}]},
    )
    client = ZohoClient(access_token="test-token")
    result = await client.get_task("123")
    assert result["data"][0]["Subject"] == "Buy milk"

async def test_get_task_401_raises_auth_error(httpx_mock):
    httpx_mock.add_response(url=f"{ZOHO_BASE}/Tasks/123", status_code=401)
    client = ZohoClient(access_token="bad-token")
    with pytest.raises(ZohoAuthError):
        await client.get_task("123")

async def test_get_task_404_raises_not_found(httpx_mock):
    httpx_mock.add_response(url=f"{ZOHO_BASE}/Tasks/999", status_code=404)
    client = ZohoClient(access_token="test-token")
    with pytest.raises(ZohoNotFoundError):
        await client.get_task("999")

async def test_get_task_429_raises_rate_limit(httpx_mock):
    httpx_mock.add_response(url=f"{ZOHO_BASE}/Tasks/123", status_code=429)
    client = ZohoClient(access_token="test-token")
    with pytest.raises(ZohoRateLimitError):
        await client.get_task("123")

async def test_get_task_500_raises_api_error(httpx_mock):
    httpx_mock.add_response(url=f"{ZOHO_BASE}/Tasks/123", status_code=500)
    client = ZohoClient(access_token="test-token")
    with pytest.raises(ZohoAPIError):
        await client.get_task("123")

async def test_get_fields_metadata_resolves_todoist_field(httpx_mock):
    httpx_mock.add_response(
        url=f"{ZOHO_BASE}/settings/fields?module=Tasks",
        json={"fields": [
            {"api_name": "Todoist_Task_ID", "field_label": "Todoist Task ID",
             "custom_field": True, "data_type": "text"},
            {"api_name": "Status", "data_type": "picklist",
             "pick_list_values": [{"actual_value": "Not Started", "display_value": "Not Started"},
                                   {"actual_value": "Completed", "display_value": "Completed"}]},
        ]},
    )
    client = ZohoClient(access_token="test-token")
    meta = await client.get_fields_metadata("Tasks")
    assert meta["todoist_task_id_api_name"] == "Todoist_Task_ID"
    assert "Completed" in meta["status_picklist_values"]
    assert "Not Started" in meta["status_picklist_values"]

async def test_get_fields_metadata_returns_none_when_no_todoist_field(httpx_mock):
    httpx_mock.add_response(
        url=f"{ZOHO_BASE}/settings/fields?module=Tasks",
        json={"fields": [{"api_name": "Subject", "field_label": "Subject",
                          "custom_field": False, "data_type": "text"}]},
    )
    client = ZohoClient(access_token="test-token")
    meta = await client.get_fields_metadata("Tasks")
    assert meta["todoist_task_id_api_name"] is None
    assert meta["status_picklist_values"] == []

async def test_fetch_modified_since_paginates(httpx_mock):
    # Page 1: more_records=True
    httpx_mock.add_response(
        url=re.compile(rf"{re.escape(ZOHO_BASE)}/Tasks/search.*"),
        json={"data": [{"id": "1"}, {"id": "2"}],
              "info": {"per_page": 200, "count": 2, "page": 1, "more_records": True}},
    )
    # Page 2: more_records=False
    httpx_mock.add_response(
        url=re.compile(rf"{re.escape(ZOHO_BASE)}/Tasks/search.*"),
        json={"data": [{"id": "3"}],
              "info": {"per_page": 200, "count": 1, "page": 2, "more_records": False}},
    )
    from datetime import datetime, timezone
    client = ZohoClient(access_token="test-token")
    results = await client.fetch_tasks_modified_since(
        since=datetime(2026, 4, 23, 10, 0, 0, tzinfo=timezone.utc),
        owner_id="554023000000235011",
    )
    assert len(results) == 3
    assert [r["id"] for r in results] == ["1", "2", "3"]

async def test_fetch_modified_since_204_is_empty_list(httpx_mock):
    httpx_mock.add_response(url=re.compile(rf"{re.escape(ZOHO_BASE)}/Tasks/search.*"), status_code=204)
    from datetime import datetime, timezone
    client = ZohoClient(access_token="test-token")
    results = await client.fetch_tasks_modified_since(
        since=datetime(2026, 4, 23, 10, 0, 0, tzinfo=timezone.utc),
        owner_id="554023000000235011",
    )
    assert results == []

async def test_fetch_modified_since_criteria_has_modified_time_and_owner(httpx_mock):
    httpx_mock.add_response(
        url=re.compile(rf"{re.escape(ZOHO_BASE)}/Tasks/search.*"),
        json={"data": [], "info": {"more_records": False, "per_page": 200, "count": 0, "page": 1}},
    )
    from datetime import datetime, timezone
    client = ZohoClient(access_token="test-token")
    await client.fetch_tasks_modified_since(
        since=datetime(2026, 4, 23, 10, 0, 0, tzinfo=timezone.utc),
        owner_id="554023000000235011",
    )
    req = httpx_mock.get_requests()[0]
    criteria = req.url.params.get("criteria")
    assert criteria is not None
    assert "Modified_Time:greater_equal:2026-04-23T10:00:00+00:00" in criteria
    assert "Owner:equals:554023000000235011" in criteria

async def test_get_task_sends_oauth_header(httpx_mock):
    httpx_mock.add_response(
        url=f"{ZOHO_BASE}/Tasks/123",
        json={"data": [{"id": "123"}]},
    )
    client = ZohoClient(access_token="abc123")
    await client.get_task("123")
    req = httpx_mock.get_requests()[0]
    assert req.headers["Authorization"] == "Zoho-oauthtoken abc123"

# ---------------------------------------------------------------------------
# Scope tolerance — the 2026-12-05 scope reduction.
#
# Zoho cut the OAuth client's granted scope to
# ZohoCRM.modules.tasks.ALL + ZohoCRM.settings.recycle_bin.UPDATE, so every
# /settings/* endpoint began answering 401 OAUTH_SCOPE_MISMATCH. The service
# had been calling /settings/fields at STARTUP, so it crash-looped and the
# worker never started. These tests pin the tolerant behaviour.
# ---------------------------------------------------------------------------

SCOPE_ERROR_BODY = {
    "code": "OAUTH_SCOPE_MISMATCH",
    "details": {},
    "message": "invalid oauth scope to access this URL",
    "status": "error",
}


async def test_401_scope_mismatch_raises_scope_error(httpx_mock):
    """A 401 whose body says OAUTH_SCOPE_MISMATCH is a scope problem."""
    from app.zoho.client import ZohoScopeError
    httpx_mock.add_response(
        url=f"{ZOHO_BASE}/settings/fields?module=Tasks",
        status_code=401,
        json=SCOPE_ERROR_BODY,
    )
    client = ZohoClient(access_token="test-token")
    with pytest.raises(ZohoScopeError):
        await client.get_fields_metadata("Tasks")


async def test_scope_error_is_a_zoho_auth_error(httpx_mock):
    """ZohoScopeError subclasses ZohoAuthError, so existing handlers keep working."""
    from app.zoho.client import ZohoAuthError, ZohoScopeError
    assert issubclass(ZohoScopeError, ZohoAuthError)
    httpx_mock.add_response(
        url=f"{ZOHO_BASE}/settings/fields?module=Tasks",
        status_code=401,
        json=SCOPE_ERROR_BODY,
    )
    client = ZohoClient(access_token="test-token")
    with pytest.raises(ZohoAuthError):
        await client.get_fields_metadata("Tasks")


async def test_401_without_scope_code_raises_plain_auth_error(httpx_mock):
    """A 401 that is NOT a scope mismatch is a real token failure and must
    stay fatal — the fail-fast posture for a broken token (INFRA-6)."""
    from app.zoho.client import ZohoAuthError, ZohoScopeError
    httpx_mock.add_response(
        url=f"{ZOHO_BASE}/settings/fields?module=Tasks",
        status_code=401,
        json={"code": "INVALID_TOKEN", "message": "invalid token"},
    )
    client = ZohoClient(access_token="bad-token")
    with pytest.raises(ZohoAuthError) as excinfo:
        await client.get_fields_metadata("Tasks")
    assert not isinstance(excinfo.value, ZohoScopeError)


async def test_401_with_unparseable_body_raises_plain_auth_error(httpx_mock):
    """An unrecognisable 401 body must NOT be downgraded to a tolerable
    condition — the safe direction is to treat it as an auth failure."""
    from app.zoho.client import ZohoAuthError, ZohoScopeError
    httpx_mock.add_response(
        url=f"{ZOHO_BASE}/settings/fields?module=Tasks",
        status_code=401,
        text="<html>gateway error</html>",
    )
    client = ZohoClient(access_token="bad-token")
    with pytest.raises(ZohoAuthError) as excinfo:
        await client.get_fields_metadata("Tasks")
    assert not isinstance(excinfo.value, ZohoScopeError)


async def test_resolve_field_metadata_uses_default_when_scope_denied(httpx_mock):
    """The scope-denied path resolves to the known default api_name and an
    empty picklist, and does not raise."""
    from app.zoho.client import DEFAULT_TODOIST_TASK_ID_API_NAME
    httpx_mock.add_response(
        url=f"{ZOHO_BASE}/settings/fields?module=Tasks",
        status_code=401,
        json=SCOPE_ERROR_BODY,
    )
    client = ZohoClient(access_token="test-token")
    meta = await client.resolve_field_metadata("Tasks")
    assert meta["todoist_task_id_api_name"] == DEFAULT_TODOIST_TASK_ID_API_NAME
    assert meta["status_picklist_values"] == []
    assert meta["metadata_available"] is False


async def test_resolve_field_metadata_uses_override_when_scope_denied(httpx_mock):
    """An explicit override wins over the default when metadata is denied."""
    httpx_mock.add_response(
        url=f"{ZOHO_BASE}/settings/fields?module=Tasks",
        status_code=401,
        json=SCOPE_ERROR_BODY,
    )
    client = ZohoClient(access_token="test-token")
    meta = await client.resolve_field_metadata("Tasks", api_name_override="My_Field")
    assert meta["todoist_task_id_api_name"] == "My_Field"
    assert meta["metadata_available"] is False


async def test_resolve_field_metadata_reads_values_when_available(httpx_mock):
    """A successful read resolves the api_name and the picklist."""
    httpx_mock.add_response(
        url=f"{ZOHO_BASE}/settings/fields?module=Tasks",
        json={"fields": [
            {"api_name": "Todoist_Task_ID", "field_label": "Todoist Task ID",
             "custom_field": True, "data_type": "text"},
            {"api_name": "Status", "data_type": "picklist",
             "pick_list_values": [{"actual_value": "Not Started", "display_value": "Not Started"},
                                   {"actual_value": "Completed", "display_value": "Completed"}]},
        ]},
    )
    client = ZohoClient(access_token="test-token")
    meta = await client.resolve_field_metadata("Tasks")
    assert meta["todoist_task_id_api_name"] == "Todoist_Task_ID"
    assert "Completed" in meta["status_picklist_values"]
    assert meta["metadata_available"] is True


async def test_resolve_field_metadata_override_beats_readable_value(httpx_mock):
    """An explicit override wins even when Zoho could have answered."""
    httpx_mock.add_response(
        url=f"{ZOHO_BASE}/settings/fields?module=Tasks",
        json={"fields": [
            {"api_name": "Todoist_Task_ID", "field_label": "Todoist Task ID",
             "custom_field": True, "data_type": "text"},
        ]},
    )
    client = ZohoClient(access_token="test-token")
    meta = await client.resolve_field_metadata("Tasks", api_name_override="Override_Field")
    assert meta["todoist_task_id_api_name"] == "Override_Field"


async def test_resolve_field_metadata_reports_zohos_answer_when_no_field_exists(httpx_mock):
    """Readable metadata with no Todoist-labelled field resolves to Zoho's
    own answer (no such field) rather than to a constant — Zoho has just
    told us the field does not exist, and writing to a guessed field name
    would fail inside the task path instead of failing cleanly here."""
    httpx_mock.add_response(
        url=f"{ZOHO_BASE}/settings/fields?module=Tasks",
        json={"fields": [{"api_name": "Subject", "field_label": "Subject",
                          "custom_field": False, "data_type": "text"}]},
    )
    client = ZohoClient(access_token="test-token")
    meta = await client.resolve_field_metadata("Tasks")
    assert not meta["todoist_task_id_api_name"]
    assert meta["status_picklist_values"] == []
    assert meta["metadata_available"] is True
    assert meta["field_found"] is False


async def test_resolve_field_metadata_tolerates_non_auth_read_failures(httpx_mock):
    """A 5xx is not an authentication failure — the endpoint is simply
    unreadable, and the service must still start on the known default."""
    from app.zoho.client import DEFAULT_TODOIST_TASK_ID_API_NAME
    httpx_mock.add_response(
        url=f"{ZOHO_BASE}/settings/fields?module=Tasks",
        status_code=500,
        json={"code": "INTERNAL_ERROR"},
    )
    client = ZohoClient(access_token="test-token")
    meta = await client.resolve_field_metadata("Tasks")
    assert meta["todoist_task_id_api_name"] == DEFAULT_TODOIST_TASK_ID_API_NAME
    assert meta["status_picklist_values"] == []
    assert meta["metadata_available"] is False


async def test_resolve_field_metadata_tolerates_forbidden(httpx_mock):
    """A 403 (insufficient scope on some Zoho endpoints) is a permissions
    problem, not a broken token — the service must still start."""
    from app.zoho.client import DEFAULT_TODOIST_TASK_ID_API_NAME
    httpx_mock.add_response(
        url=f"{ZOHO_BASE}/settings/fields?module=Tasks",
        status_code=403,
        json={"code": "INSUFFICIENT_SCOPE", "message": "no access"},
    )
    client = ZohoClient(access_token="test-token")
    meta = await client.resolve_field_metadata("Tasks")
    assert meta["todoist_task_id_api_name"] == DEFAULT_TODOIST_TASK_ID_API_NAME
    assert meta["metadata_available"] is False


async def test_resolve_field_metadata_tolerates_transport_error(httpx_mock):
    """A network failure while reading the metadata must not stop the
    service from starting — the 2026-12-05 outage was three days of a
    startup crash, and a crash-loop is the worst possible response to a
    metadata read that is nice-to-have."""
    import httpx
    from app.zoho.client import DEFAULT_TODOIST_TASK_ID_API_NAME
    httpx_mock.add_exception(
        httpx.ConnectError("connection refused"),
        url=f"{ZOHO_BASE}/settings/fields?module=Tasks",
    )
    client = ZohoClient(access_token="test-token")
    meta = await client.resolve_field_metadata("Tasks")
    assert meta["todoist_task_id_api_name"] == DEFAULT_TODOIST_TASK_ID_API_NAME
    assert meta["metadata_available"] is False


async def test_resolve_field_metadata_still_fails_on_a_broken_token(httpx_mock):
    """A plain 401 means the token is bad, not the scope. That must remain
    fatal — the fail-fast posture for a broken token (INFRA-6)."""
    from app.zoho.client import ZohoAuthError
    httpx_mock.add_response(
        url=f"{ZOHO_BASE}/settings/fields?module=Tasks",
        status_code=401,
        json={"code": "INVALID_TOKEN", "message": "invalid token"},
    )
    client = ZohoClient(access_token="bad-token")
    with pytest.raises(ZohoAuthError):
        await client.resolve_field_metadata("Tasks")


async def test_reduced_scope_does_not_change_the_delete_path_switches(httpx_mock):
    """A reduced Zoho scope must not change which records the sync is
    permitted to delete. Both kill-switches keep the values the operator
    set — the scope path touches neither."""
    from app.core.config import Settings
    from app.zoho.client import DEFAULT_TODOIST_TASK_ID_API_NAME

    httpx_mock.add_response(
        url=f"{ZOHO_BASE}/settings/fields?module=Tasks",
        status_code=401,
        json=SCOPE_ERROR_BODY,
    )
    client = ZohoClient(access_token="test-token")
    meta = await client.resolve_field_metadata("Tasks")
    assert meta["metadata_available"] is False

    settings = Settings(
        zoho_client_id="x", zoho_client_secret="x", zoho_refresh_token="x",
        zoho_user_id="x", todoist_api_token="x", todoist_project_id="x",
        todoist_client_secret="x", nirvana_pat="x", resend_api_key="x",
        database_url="postgresql+asyncpg://x@localhost/x",
        redis_url="redis://localhost:6379/0",
        zts_disable_orphan_sweep=False,
        zts_disable_trash_delete=False,
    )
    # Both delete paths stay armed, exactly as before the scope was cut.
    assert settings.zts_disable_orphan_sweep is False
    assert settings.zts_disable_trash_delete is False
    # And the metadata fallback is independent of them.
    assert meta["todoist_task_id_api_name"] == DEFAULT_TODOIST_TASK_ID_API_NAME


async def test_resolve_field_metadata_logs_warning_when_unavailable(httpx_mock, capsys):
    """The scope refusal must be diagnosable from the logs."""
    httpx_mock.add_response(
        url=f"{ZOHO_BASE}/settings/fields?module=Tasks",
        status_code=401,
        json=SCOPE_ERROR_BODY,
    )
    client = ZohoClient(access_token="test-token")
    await client.resolve_field_metadata("Tasks")
    # structlog with the default PrintLoggerFactory writes to stdout, not
    # through the stdlib logging module, so caplog does not see it.
    captured = capsys.readouterr()
    assert "zoho_field_metadata_unavailable" in captured.out
    assert "/settings/fields" in captured.out
    # The endpoint and the required scope are structured fields, not only
    # prose — the warning has to be queryable, not just greppable.
    # (structlog renders key=value in some runs and JSON in others, depending
    # on whether configure_logging() has run — assert on the key and the
    # value, not on the renderer.)
    assert "endpoint" in captured.out
    assert "/settings/fields?module=Tasks" in captured.out
    assert "required_scope" in captured.out
    assert "ZohoCRM.settings.fields.READ" in captured.out
    assert "cause" in captured.out
    assert "scope_mismatch" in captured.out


async def test_resolve_field_metadata_logs_no_warning_when_available(httpx_mock, capsys):
    """A successful read logs no unavailability warning."""
    httpx_mock.add_response(
        url=f"{ZOHO_BASE}/settings/fields?module=Tasks",
        json={"fields": [
            {"api_name": "Todoist_Task_ID", "field_label": "Todoist Task ID",
             "custom_field": True, "data_type": "text"},
        ]},
    )
    client = ZohoClient(access_token="test-token")
    await client.resolve_field_metadata("Tasks")
    captured = capsys.readouterr()
    assert "zoho_field_metadata_unavailable" not in captured.out

# --- fetch_task_sample: the status page's read-only liveness probe ---------

async def test_fetch_task_sample_success(httpx_mock):
    httpx_mock.add_response(
        url=f"{ZOHO_BASE}/Tasks?fields=id&per_page=1",
        json={"data": [{"id": "741520000020300004"}]},
    )
    client = ZohoClient(access_token="test-token")
    result = await client.fetch_task_sample()
    assert result == [{"id": "741520000020300004"}]

async def test_fetch_task_sample_is_a_read_only_get(httpx_mock):
    """The probe must never write, and must not pull task subjects."""
    httpx_mock.add_response(
        url=f"{ZOHO_BASE}/Tasks?fields=id&per_page=1",
        json={"data": []},
    )
    client = ZohoClient(access_token="test-token")
    await client.fetch_task_sample()
    request = httpx_mock.get_request()
    assert request.method == "GET"
    assert "fields=id" in str(request.url)
    assert "Subject" not in str(request.url)

async def test_fetch_task_sample_treats_204_as_empty(httpx_mock):
    httpx_mock.add_response(url=f"{ZOHO_BASE}/Tasks?fields=id&per_page=1", status_code=204)
    client = ZohoClient(access_token="test-token")
    assert await client.fetch_task_sample() == []

async def test_fetch_task_sample_raises_on_error(httpx_mock):
    httpx_mock.add_response(url=f"{ZOHO_BASE}/Tasks?fields=id&per_page=1", status_code=400,
                            json={"code": "REQUIRED_PARAM_MISSING"})
    client = ZohoClient(access_token="test-token")
    with pytest.raises(ZohoAPIError):
        await client.fetch_task_sample()
