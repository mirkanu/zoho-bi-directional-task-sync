"""Mirroring the provider-side state of a linked task into Zoho.

One decision table, used by BOTH sweeps (the 15-minute Nirvana poll and the
hourly orphan sweep), so the two can never disagree about what a provider
state means:

    provider state            Zoho action
    ---------------            ------------------------------------------
    active                    field sync (the sweeps' normal work)
    completed                 Status = configured terminal status
    trashed                   DELETE -> Zoho Recycle Bin  (reason: trashed)
    absent                    DELETE -> Zoho Recycle Bin  (reason: vanished)

Two rules protect finished work, both carried over from earlier decisions:

* a Zoho task that already carries the terminal status is never deleted — it
  is the last remaining record of finished work (2026-11-07);
* a pair whose recorded state was 'completed' is unlinked and kept when the
  provider task later disappears — the completion was mirrored, and the
  provider throwing the task away afterwards is not a deletion of ours.

Deleting a Zoho task is a SOFT delete: Zoho moves the record into its
Recycle Bin, so the record is recoverable from the Zoho UI.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select

from app.core.config import get_settings
from app.core.logging import get_logger
from app.db.models import SyncEvent, SyncState
from app.providers.base import ProviderState
from app.zoho.client import ZohoAPIError, ZohoAuthError, ZohoNotFoundError, ZohoRateLimitError
from app.zoho.state import token_state
from app.zoho.writer import complete_zoho_task, delete_zoho_task

log = get_logger(__name__)

REASON_TRASHED = "moved to trash"
REASON_VANISHED = "vanished"


@dataclass(frozen=True)
class MirrorOutcome:
    """What a mirror operation did.

    `event` is the line for the cycle's report (a deletion line, a
    completion line, or None). `acted` says whether the pair was actually
    changed — a kill-switched trash delete changes nothing and must not
    count as a decision.
    """

    event: str | None = None
    acted: bool = False


def format_deletion_event(
    *,
    zoho_task_id: str,
    subject: str | None,
    external_task_id: str,
    reason: str,
    due_date: str | None = None,
    priority: str | None = None,
    status: str | None = None,
) -> str:
    """The one-line record of a deletion, carrying the full Zoho detail.

    The line starts with "deleted " because that prefix is the severity
    filter's deletion tier (app/core/notifications.py) — a deletion must
    never be filtered out of the operator's inbox.
    """
    return (
        f"deleted Zoho {zoho_task_id} ({subject or 'untitled'}) "
        f"<- Nirvana {external_task_id} {reason} "
        f"[due={due_date or 'none'} | priority={priority or 'none'} "
        f"| status={status or 'none'}]"
    )


async def record_state(session_factory: Any, zoho_task_id: str, state: ProviderState) -> None:
    """Persist the observed provider state for a linked pair.

    An ABSENT observation is NOT written: the previous value is kept, so a
    pair that was 'completed' and then vanished still reads as 'completed'.
    """
    if state is ProviderState.ABSENT:
        return
    try:
        async with session_factory() as session:
            async with session.begin():
                row = await session.get(SyncState, zoho_task_id)
                if row is not None:
                    row.external_state = state.value
    except Exception as exc:  # noqa: BLE001 - bookkeeping must not break a sweep
        log.warning(
            "external_state_write_failed",
            zoho_task_id=zoho_task_id,
            state=state.value,
            error=str(exc),
        )


def _access_token(ctx: dict) -> str:
    """The Zoho access token to write with.

    Prefers the token the sweep already put on the Zoho client (both sweeps
    refresh it at the start of a cycle) and falls back to the shared token
    state. Never raises: a missing token is an empty string, and the Zoho
    call itself reports the failure.
    """
    client = ctx.get("zoho_client")
    token = getattr(client, "access_token", None)
    if isinstance(token, str) and token:
        return token
    token = token_state.get("access_token") or ""
    if token and client is not None:
        try:
            client.access_token = token
        except Exception:  # noqa: BLE001 - a frozen client is not fatal
            pass
    return token


async def _fetch_zoho_record(ctx: dict, zoho_task_id: str) -> dict | None:
    """The live Zoho record, or None when it is gone.

    A 404 means "there is nothing to mirror into" — not an error. Any other
    failure returns None as well, because the caller treats an unreadable
    Zoho record as "do not act" rather than guessing.
    """
    try:
        token = _access_token(ctx)
        if token:
            ctx["zoho_client"].access_token = token
        response = await ctx["zoho_client"].get_task(zoho_task_id)
        return (response.get("data") or [{}])[0] or None
    except ZohoNotFoundError:
        return None
    except (ZohoAuthError, ZohoRateLimitError, ZohoAPIError) as exc:
        log.warning(
            "mirror_zoho_read_failed",
            zoho_task_id=zoho_task_id,
            error=str(exc),
        )
        return None
    except Exception as exc:  # noqa: BLE001 - unexpected shape
        log.warning(
            "mirror_zoho_read_failed",
            zoho_task_id=zoho_task_id,
            error=str(exc),
        )
        return None


async def _drop_pair(
    session_factory: Any,
    zoho_task_id: str,
    *,
    action: str,
    source: str,
    detail: dict,
) -> None:
    """Remove the link and record what happened, in one transaction."""
    async with session_factory() as session:
        async with session.begin():
            row = await session.get(SyncState, zoho_task_id)
            if row is not None:
                await session.delete(row)
            session.add(
                SyncEvent(
                    zoho_task_id=zoho_task_id,
                    action=action,
                    source=source,
                    detail=detail,
                )
            )


async def _mirror_completion(
    ctx: dict,
    row: Any,
    zoho_record: dict,
    *,
    source: str,
) -> MirrorOutcome:
    """A completed provider task -> Zoho Status = terminal status.

    Idempotent: a Zoho task that already carries the terminal status is left
    alone, and no event is recorded for it.
    """
    settings = get_settings()
    zoho_task_id = row.zoho_task_id

    if zoho_record.get("Status") in settings.zoho_terminal_statuses_list:
        log.info(
            "mirror_completion_noop",
            zoho_task_id=zoho_task_id,
            external_task_id=row.external_task_id,
        )
        await record_state(ctx["session_factory"], zoho_task_id, ProviderState.COMPLETED)
        return MirrorOutcome(acted=False)

    try:
        await complete_zoho_task(zoho_task_id, _access_token(ctx))
    except (ZohoNotFoundError, ZohoAuthError, ZohoRateLimitError, ZohoAPIError) as exc:
        log.warning(
            "mirror_completion_write_failed",
            zoho_task_id=zoho_task_id,
            error=str(exc),
        )
        return MirrorOutcome(acted=False)

    await record_state(ctx["session_factory"], zoho_task_id, ProviderState.COMPLETED)
    log.info(
        "mirror_completed_to_zoho",
        zoho_task_id=zoho_task_id,
        external_task_id=row.external_task_id,
        source=source,
    )
    return MirrorOutcome(
        event=f"completed Zoho {zoho_task_id} <- Nirvana {row.external_task_id}",
        acted=True,
    )


async def _mirror_deletion(
    ctx: dict,
    row: Any,
    zoho_record: dict,
    *,
    source: str,
    reason: str,
    action: str,
) -> MirrorOutcome:
    """A trashed or vanished provider task -> DELETE the Zoho task.

    The Zoho record lands in the Recycle Bin, so it is recoverable. The
    per-row email is suppressed (notify=False): the cycle summary carries
    one block per deleted task, which is what the operator reads.
    """
    zoho_task_id = row.zoho_task_id
    subject = zoho_record.get("Subject")
    event = format_deletion_event(
        zoho_task_id=zoho_task_id,
        subject=subject,
        external_task_id=row.external_task_id,
        reason=reason,
        due_date=zoho_record.get("Due_Date"),
        priority=zoho_record.get("Priority"),
        status=zoho_record.get("Status"),
    )

    try:
        await delete_zoho_task(
            zoho_task_id,
            _access_token(ctx),
            task_name=subject,
            notify=False,
        )
    except Exception as exc:  # noqa: BLE001 - a failed delete must be reported
        detail = str(exc).strip() or type(exc).__name__
        log.error(
            "mirror_zoho_delete_failed",
            zoho_task_id=zoho_task_id,
            error=detail,
        )
        await _drop_pair(
            ctx["session_factory"],
            zoho_task_id,
            action=action,
            source=source,
            detail={
                "external_task_id": row.external_task_id,
                "reason": reason,
                "deleted": False,
                "error": detail,
            },
        )
        return MirrorOutcome(
            event=(
                f"FAILED to delete Zoho {zoho_task_id} "
                f"({subject or 'untitled'}) [{type(exc).__name__}]: {detail}"
            ),
            acted=True,
        )

    await _drop_pair(
        ctx["session_factory"],
        zoho_task_id,
        action=action,
        source=source,
        detail={
            "external_task_id": row.external_task_id,
            "reason": reason,
            "deleted": True,
            "zoho_recycle_bin": True,
        },
    )
    log.info(
        "mirror_deleted_zoho",
        zoho_task_id=zoho_task_id,
        external_task_id=row.external_task_id,
        reason=reason,
        source=source,
    )
    return MirrorOutcome(event=event, acted=True)


async def apply_provider_state(
    ctx: dict,
    row: Any,
    state: ProviderState,
    *,
    source: str,
    settings: Any = None,
) -> MirrorOutcome:
    """Mirror one observed provider state into Zoho.

    Returns the event line for the cycle's report (a deletion line, a
    completion line, or None). The caller decides what to do with it.

    `settings` is the caller's own settings object, so both sweeps act on
    exactly the same configuration (kill-switches included) that they read
    for everything else.
    """
    settings = settings or get_settings()
    zoho_task_id = row.zoho_task_id

    zoho_record = await _fetch_zoho_record(ctx, zoho_task_id)
    if zoho_record is None:
        # The Zoho task is gone (or unreadable). There is nothing to mirror
        # into, and the Zoho-gone direction belongs to the orphan sweep's
        # own handling — so record the state and stand down.
        log.info(
            "mirror_zoho_missing_stand_down",
            zoho_task_id=zoho_task_id,
            external_task_id=row.external_task_id,
            state=state.value,
        )
        await record_state(ctx["session_factory"], zoho_task_id, state)
        return MirrorOutcome(acted=False)

    if state is ProviderState.COMPLETED:
        return await _mirror_completion(ctx, row, zoho_record, source=source)

    if state is ProviderState.TRASHED:
        if settings.zts_disable_trash_delete:
            # Kill-switch for the trash delete path ITSELF. ZTS_DISABLE_ORPHAN_SWEEP
            # guards only the orphan sweep — it does NOT reach this branch — so
            # without this switch the trash path would be a live, armed DELETE
            # against real Zoho CRM records with no env switch able to stop it.
            log.warning(
                "nirvana_trash_delete_disabled",
                zoho_task_id=zoho_task_id,
                external_task_id=row.external_task_id,
                hint="ZTS_DISABLE_TRASH_DELETE is set; the linked Zoho task was NOT deleted.",
            )
            return MirrorOutcome(acted=False)
        return await _mirror_deletion(
            ctx,
            row,
            zoho_record,
            source=source,
            reason=REASON_TRASHED,
            action="trash",
        )

    if state is ProviderState.ABSENT:
        # Finished work is never deleted: a Zoho task that already carries the
        # terminal status is the last remaining record of it, and a pair whose
        # recorded state was 'completed' was already mirrored as completed.
        if zoho_record.get("Status") in settings.zoho_terminal_statuses_list:
            log.warning(
                "orphan_unlinked_completed",
                zoho_task_id=zoho_task_id,
                external_task_id=row.external_task_id,
                hint="Zoho task is already in a terminal status; kept as the record of completed work.",
            )
            await _drop_pair(
                ctx["session_factory"],
                zoho_task_id,
                action="orphan_unlinked",
                source=source,
                detail={
                    "external_task_id": row.external_task_id,
                    "reason": REASON_VANISHED,
                    "kept": True,
                },
            )
            return MirrorOutcome(acted=True)

        if row.external_state == ProviderState.COMPLETED.value:
            # The provider task was completed, mirrored as Completed, and has
            # since been thrown away provider-side. The Zoho record of the
            # finished work stays; the link goes.
            log.warning(
                "orphan_unlinked_completed",
                zoho_task_id=zoho_task_id,
                external_task_id=row.external_task_id,
                hint="Provider task was completed and later removed; Zoho task kept.",
            )
            await _drop_pair(
                ctx["session_factory"],
                zoho_task_id,
                action="orphan_unlinked",
                source=source,
                detail={
                    "external_task_id": row.external_task_id,
                    "reason": REASON_VANISHED,
                    "kept": True,
                    "was_completed": True,
                },
            )
            return MirrorOutcome(acted=True)

        return await _mirror_deletion(
            ctx,
            row,
            zoho_record,
            source=source,
            reason=REASON_VANISHED,
            action="orphan",
        )

    # ACTIVE: nothing to mirror here — the sweeps' normal diff handles it.
    await record_state(ctx["session_factory"], zoho_task_id, ProviderState.ACTIVE)
    return MirrorOutcome(acted=False)


async def pair_row(session_factory: Any, zoho_task_id: str) -> Any | None:
    """The linked pair row for a Zoho task, or None."""
    async with session_factory() as session:
        result = await session.execute(
            select(SyncState).where(SyncState.zoho_task_id == zoho_task_id)
        )
        return result.scalar_one_or_none()
