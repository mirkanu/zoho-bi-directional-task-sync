"""Live Zoho probe for the status page.

Answers one question: can the service still talk to Zoho with the token it
holds? The probe is a single read-only GET for at most one task record. It
never writes, and it never refreshes the token — a missing token is reported
as "unknown", not as a failure, so a token-refresh blip is not dressed up as
an outage.

The result is cached briefly. The page polls its JSON endpoint every 30
seconds, and an open tab would otherwise make two Zoho calls a minute.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

from app.zoho.client import ZohoClient
from app.zoho.state import token_state

PROBE_OK = "ok"
PROBE_FAILED = "failed"
PROBE_UNKNOWN = "unknown"

# How long a probe result is reused. The page refreshes every 30 seconds, so
# this caps an open tab at about one Zoho read per minute.
PROBE_CACHE_SECONDS = 60


@dataclass(frozen=True)
class ProbeResult:
    """The outcome of one probe."""

    state: str
    detail: str

    @property
    def ok(self) -> bool:
        return self.state in (PROBE_OK, PROBE_UNKNOWN)


_cache: tuple[float, ProbeResult] | None = None


async def probe_zoho(session_factory=None, force: bool = False) -> ProbeResult:
    """Issue one read-only Zoho request and classify the answer."""
    global _cache

    now = time.monotonic()
    if not force and _cache is not None and now - _cache[0] < PROBE_CACHE_SECONDS:
        return _cache[1]

    result = await _run_probe(session_factory)
    _cache = (now, result)
    return result


async def _run_probe(session_factory=None) -> ProbeResult:
    token = None

    if session_factory is not None:
        # The shared token — the one the sync actually uses.
        try:
            from app.zoho.token_manager import load_shared_token

            token = await load_shared_token(session_factory)
        except Exception:
            token = None

    if not token:
        token = token_state.get("access_token")

    if not token:
        return ProbeResult(PROBE_UNKNOWN, "no access token held")

    client = ZohoClient(access_token=token)
    try:
        await client.fetch_task_sample(limit=1)
    except Exception as exc:  # any failure is a failed check, never a crash
        # Only the exception class reaches the page: the message of a Zoho
        # error can echo task content, and the full text goes to the log.
        return ProbeResult(PROBE_FAILED, type(exc).__name__)
    return ProbeResult(PROBE_OK, "reachable")
