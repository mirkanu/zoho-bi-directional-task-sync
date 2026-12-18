# app/zoho/client.py
import httpx
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.core.logging import get_logger

log = get_logger(__name__)

ZOHO_EU_BASE_URL = "https://www.zohoapis.eu/crm/v8"

# The api_name of the Zoho custom field that holds the external task id.
# Every linked Zoho record in production carries this field, so it is a
# property of the Zoho org rather than something that has to be discovered
# at runtime. It is the last-resort fallback when the field-metadata
# endpoint cannot be read (see ZohoScopeError).
DEFAULT_TODOIST_TASK_ID_API_NAME = "Todoist_Task_ID"


class ZohoAuthError(Exception):
    """Raised on 401 — refresh token invalid or scope mismatch. Do NOT retry — stop and alert."""


class ZohoScopeError(ZohoAuthError):
    """Raised on 401 with code OAUTH_SCOPE_MISMATCH — the access token is
    valid, but the OAuth client's granted scope does not cover the endpoint.

    Subclasses ZohoAuthError so every existing `except ZohoAuthError`
    handler keeps catching it. What it adds is the ability to tell the two
    401s apart: a scope mismatch is a permissions problem that the service
    can work around, while a plain 401 means the token itself is bad and
    the fail-fast posture (INFRA-6) must still apply.
    """


class ZohoNotFoundError(Exception):
    """Raised on 404 — task or resource does not exist."""


class ZohoRateLimitError(Exception):
    """Raised on 429 — Zoho concurrency limit exceeded. Retry with backoff."""


class ZohoAPIError(Exception):
    """Raised on other non-2xx responses (5xx, unexpected 4xx)."""


def _is_scope_mismatch(resp: httpx.Response) -> bool:
    """True when a 401 response body says the scope, not the token, is wrong.

    Zoho answers a 401 for a scope problem with:
        {"code": "OAUTH_SCOPE_MISMATCH", "message": "invalid oauth scope ..."}
    A token problem answers with a different code (INVALID_TOKEN and
    friends). The body may be absent or unparseable, in which case this
    returns False and the caller raises the plain auth error — the safe
    direction, because an unrecognised 401 must not be downgraded to a
    tolerable condition.
    """
    try:
        body = resp.json()
    except Exception:
        return False
    return isinstance(body, dict) and body.get("code") == "OAUTH_SCOPE_MISMATCH"


@dataclass
class ZohoClient:
    """
    Async Zoho CRM v8 client against the EU region.
    access_token is mutable — refreshed in-place by token_manager.proactive_refresh_loop.
    """
    access_token: str
    base_url: str = ZOHO_EU_BASE_URL

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Zoho-oauthtoken {self.access_token}"}

    def _handle(self, resp: httpx.Response, context: str = "") -> Any:
        """Map Zoho non-2xx responses to typed exceptions. Returns parsed JSON on 2xx."""
        if resp.status_code == 401:
            # A 401 is two different problems. OAUTH_SCOPE_MISMATCH means the
            # token is fine but the client's granted scope does not cover
            # this endpoint (the scope on the Zoho API console was reduced);
            # anything else means the token itself is bad. Zoho puts the
            # distinction in the response body, so read it rather than
            # treating every 401 as an authentication failure.
            if _is_scope_mismatch(resp):
                raise ZohoScopeError(f"401 OAUTH_SCOPE_MISMATCH — {context}")
            raise ZohoAuthError(f"401 Unauthorized — {context}")
        if resp.status_code in (204, 404):
            raise ZohoNotFoundError(f"{resp.status_code} Not Found — {context}")
        if resp.status_code == 429:
            raise ZohoRateLimitError(f"429 Rate limit — {context}")
        if not (200 <= resp.status_code < 300):
            raise ZohoAPIError(f"{resp.status_code} — {context}: {resp.text[:200]}")
        return resp.json()

    async def get_task(self, zoho_task_id: str) -> dict[str, Any]:
        """
        Fetch a single Zoho Tasks record by ID.
        Returns the full response dict: {"data": [{...record...}]}.
        Raises ZohoAuthError/ZohoNotFoundError/ZohoRateLimitError/ZohoAPIError.
        """
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"{self.base_url}/Tasks/{zoho_task_id}",
                headers=self._headers(),
            )
        return self._handle(resp, f"GET /Tasks/{zoho_task_id}")

    async def fetch_task_sample(self, limit: int = 1) -> list[dict[str, Any]]:
        """
        Read-only liveness probe: fetch at most `limit` task records.

        Used by the status page to prove that the service can still talk to
        Zoho with the token it holds — the failure mode that no database read
        can detect. Read-only: a plain GET, no write parameters, no mutation.

        Two Zoho quirks are handled here:
        * GET /Tasks requires a `fields` parameter (400 REQUIRED_PARAM_MISSING
          without it).
        * GET /Tasks ignores `limit` and returns 200 records by default; the
          page size is `per_page`.

        Only the `id` field is requested, so the probe never pulls task
        subjects across the wire.

        A 204 means "no records" and is a successful answer, not a failure.
        Raises ZohoAuthError/ZohoScopeError/ZohoRateLimitError/ZohoAPIError
        on a non-2xx answer.
        """
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"{self.base_url}/Tasks",
                params={"fields": "id", "per_page": limit},
                headers=self._headers(),
            )
        if resp.status_code == 204:
            return []
        body = self._handle(resp, f"GET /Tasks?per_page={limit}")
        if isinstance(body, dict):
            return body.get("data", [])
        return []

    async def get_fields_metadata(self, module: str = "Tasks") -> dict:
        """
        Fetch field metadata for a Zoho module and resolve:
          - todoist_task_id_api_name: the api_name of the custom field whose field_label contains "Todoist"
            (or None if not found — caller should log WARN and continue)
          - status_picklist_values: the list of actual_value strings from the Status picklist
            (or [] if Status is not a picklist field)
        Required OAuth scope: ZohoCRM.settings.fields.READ (or .ALL)
        """
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"{self.base_url}/settings/fields",
                params={"module": module},
                headers=self._headers(),
            )
        body = self._handle(resp, f"GET /settings/fields?module={module}")
        fields = body.get("fields", [])

        todoist_field_api_name: str | None = None
        status_values: list[str] = []

        for field in fields:
            # Custom field discovery — use field_label (NOT display_value — see Pitfall 6).
            if field.get("custom_field") and "Todoist" in (field.get("field_label") or ""):
                todoist_field_api_name = field.get("api_name")

            if field.get("api_name") == "Status" and field.get("data_type") == "picklist":
                status_values = [
                    pv["actual_value"]
                    for pv in field.get("pick_list_values", [])
                    if "actual_value" in pv
                ]

        log.info(
            "zoho_field_resolved",
            module=module,
            todoist_task_id_api_name=todoist_field_api_name,
            status_picklist_values=status_values,
        )
        return {
            "todoist_task_id_api_name": todoist_field_api_name,
            "status_picklist_values": status_values,
        }

    async def resolve_field_metadata(
        self,
        module: str = "Tasks",
        api_name_override: str = "",
    ) -> dict:
        """
        Resolve the field metadata the sync needs, tolerating a reduced scope.

        Returns the same shape as get_fields_metadata:
          - todoist_task_id_api_name: the api_name of the custom field that
            holds the external task id. Resolution order is: the explicit
            override (ZOHO_TODOIST_TASK_ID_FIELD), then whatever Zoho
            reports, then DEFAULT_TODOIST_TASK_ID_API_NAME.
          - status_picklist_values: the Status picklist, or [] when it could
            not be read.

        The metadata endpoint requires ZohoCRM.settings.fields.READ (or
        .ALL). That
        scope lives on the OAuth client in the Zoho API console and can be
        reduced at any time by anyone with access to it — which happened on
        2026-12-05 and took the whole service down for three days.

        What is tolerated, and what is not:

        * A scope mismatch (401 with code OAUTH_SCOPE_MISMATCH) — tolerated.
          The scope was withdrawn; the token is fine.
        * Any other failure to READ the endpoint — a 403, a 404, a 429, a
          5xx, or a transport error — tolerated. The endpoint being
          unreadable is not a reason to refuse to start: the service can
          run on the known default field name, and the failure is logged.
        * A plain 401 (a genuinely bad or expired token) — NOT tolerated.
          That is an authentication failure, not a permissions problem, and
          the fail-fast posture for a broken token (INFRA-6) still applies.
          The same applies to any other ZohoAuthError.
        """
        try:
            meta = await self.get_fields_metadata(module)
        except ZohoScopeError as exc:
            return self._metadata_unavailable(
                module,
                api_name_override,
                error=str(exc),
                cause="scope_mismatch",
                hint=(
                    "Zoho refused /settings/fields: the OAuth client's granted "
                    "scope does not include ZohoCRM.settings.fields.READ. The "
                    "external-task-id field falls back to the configured "
                    "override or the known default; the Status picklist is "
                    "unavailable. Add the scope in the Zoho API console to "
                    "restore it."
                ),
            )
        except ZohoAuthError:
            # A 401 that is not a scope mismatch: the token itself is bad.
            # That must still stop the service — do not downgrade a broken
            # token to a degraded-but-running service.
            raise
        except Exception as exc:
            # Anything else that stopped the endpoint from being read
            # (403/404/429/5xx, or a transport error). The metadata is
            # nice-to-have; the service is not. Log it and carry on with
            # the known default.
            return self._metadata_unavailable(
                module,
                api_name_override,
                error=f"{type(exc).__name__}: {exc}",
                cause="unreadable",
                hint=(
                    "GET /settings/fields could not be read. The "
                    "external-task-id field falls back to the configured "
                    "override or the known default; the Status picklist is "
                    "unavailable. If this is a permissions problem, the "
                    "OAuth client's scope no longer includes "
                    "ZohoCRM.settings.fields.READ."
                ),
            )

        resolved = meta.get("todoist_task_id_api_name")
        # A successful read beats the default: it is the live truth. If Zoho
        # reports no such field, its answer is that there is none — do NOT
        # substitute the constant here. The constant is a guess about an
        # org we could not read; when Zoho told us the field does not
        # exist, a write to it would fail inside the task path instead of
        # failing cleanly here.
        api_name = api_name_override or resolved
        return {
            "todoist_task_id_api_name": api_name,
            "status_picklist_values": meta.get("status_picklist_values") or [],
            "metadata_available": True,
            "field_found": bool(resolved) or bool(api_name_override),
        }

    def _metadata_unavailable(
        self,
        module: str,
        api_name_override: str,
        error: str,
        cause: str,
        hint: str,
    ) -> dict:
        """The metadata could not be read. Fall back to a known-good field
        name and say so loudly — this is the signal that the Zoho scope was
        cut, and it must be greppable."""
        api_name = api_name_override or DEFAULT_TODOIST_TASK_ID_API_NAME
        log.warning(
            "zoho_field_metadata_unavailable",
            endpoint=f"/settings/fields?module={module}",
            required_scope="ZohoCRM.settings.fields.READ",
            module=module,
            error=error,
            cause=cause,
            todoist_task_id_api_name=api_name,
            hint=hint,
        )
        return {
            "todoist_task_id_api_name": api_name,
            "status_picklist_values": [],
            "metadata_available": False,
            "field_found": False,
        }

    async def fetch_tasks_modified_since(
        self,
        since: datetime,
        owner_id: str,
    ) -> list[dict[str, Any]]:
        """
        Search Zoho Tasks where Modified_Time >= since AND Owner == owner_id.
        Returns a flat list of raw record dicts, concatenated across all pages.
        - Timestamp is always formatted as ISO8601 with explicit +00:00 UTC offset.
        - Criteria ALWAYS includes both Modified_Time and Owner — never a full scan.
        - HTTP 204 is treated as valid empty result (returns []).
        - Pagination terminates when info.more_records is False.

        NOTE: this method is all-or-nothing. If any page request fails, the exception
        propagates immediately and any already-accumulated records are discarded.
        Callers should retry the full call on ZohoRateLimitError / ZohoAPIError.
        """
        since_str = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        criteria = (
            f"((Modified_Time:greater_equal:{since_str})"
            f"and(Owner:equals:{owner_id}))"
        )
        results: list[dict[str, Any]] = []
        page = 1
        while True:
            async with httpx.AsyncClient() as client:
                resp = await client.get(
                    f"{self.base_url}/Tasks/search",
                    params={"criteria": criteria, "page": page, "per_page": 200},
                    headers=self._headers(),
                )
            if resp.status_code == 204:
                # Valid empty result — DO NOT call _handle.
                break
            body = self._handle(resp, f"GET /Tasks/search page={page}")
            results.extend(body.get("data", []))
            info = body.get("info") or {}
            if not info.get("more_records"):
                break
            page += 1
        return results
