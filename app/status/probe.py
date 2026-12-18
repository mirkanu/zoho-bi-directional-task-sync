"""Live Zoho probe for the status page.

Answers one question: can the service still talk to Zoho with the token it
holds? The probe is a single read-only GET for at most one task record. It
never writes, and it never refreshes the token — a missing token is reported
as "unknown", not as a failure, so a token-refresh blip is not dressed up as
an outage.
"""
from __future__ import annotations

from dataclasses import dataclass

from app.zoho.client import ZohoClient
from app.zoho.state import token_state

PROBE_OK = "ok"
PROBE_FAILED = "failed"
PROBE_UNKNOWN = "unknown"


@dataclass(frozen=True)
class ProbeResult:
    """The outcome of one probe."""

    state: str
    detail: str

    @property
    def ok(self) -> bool:
        return self.state in (PROBE_OK, PROBE_UNKNOWN)


async def probe_zoho() -> ProbeResult:
    """Issue one read-only Zoho request and classify the answer."""
    token = token_state.get("access_token")
    if not token:
        return ProbeResult(PROBE_UNKNOWN, "no access token held")

    client = ZohoClient(access_token=token)
    try:
        await client.fetch_task_sample(limit=1)
    except Exception as exc:  # any failure is a failed check, never a crash
        return ProbeResult(PROBE_FAILED, f"{type(exc).__name__}: {exc}"[:200])
    return ProbeResult(PROBE_OK, "reachable")
