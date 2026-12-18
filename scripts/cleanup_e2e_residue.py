"""One-off cleanup of the residue left by the live E2E test.

The E2E creates Nirvana tasks named E2E-NV-* and Zoho counterparts. It
cleans them up itself, but a run that is killed mid-flight leaves them
behind: a Nirvana task (moved to trash, the only delete primitive the API
exposes), a soft-deleted Zoho record in the Recycle Bin, and a sync_state
row pointing at a task the test was going to remove.

This script finds every E2E-NV-* artefact and removes it:
  * Nirvana tasks that are still active  -> moved to trash
  * Zoho tasks with an E2E-NV-* Subject  -> soft deleted (Recycle Bin)
  * sync_state rows that link to them    -> deleted

Nirvana tasks already in the trash cannot be removed from here: the API
exposes no delete for a trashed task. They are reported so the residue is
visible.

Usage:
    python cleanup_e2e_residue.py           # dry run - prints the plan
    python cleanup_e2e_residue.py apply     # do it
"""
from __future__ import annotations

import asyncio
import sys

import httpx
from sqlalchemy import delete as sql_delete, or_, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.db.models import SyncState
from app.nirvana.client import NirvanaClient
from app.zoho.client import ZOHO_EU_BASE_URL, ZohoClient
from app.zoho.token_manager import load_token_from_kv
from app.zoho.writer import delete_zoho_task

PREFIX = "E2E-NV-"


async def main(apply: bool) -> int:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async with session_factory() as session:
        token, _ = await load_token_from_kv(session)

    nirvana = NirvanaClient(pat=settings.nirvana_pat)

    # 1. Nirvana tasks named E2E-NV-*, in every state.
    nirvana_hits: list[tuple[str, str, str]] = []
    try:
        tasks = await nirvana.list_tasks_with_state()
    except Exception as exc:
        print(f"could not read Nirvana: {type(exc).__name__}: {exc}")
        tasks = []
    for task in tasks:
        raw = task.raw or {}
        title = ""
        if task.normalised is not None:
            title = task.normalised.title or ""
        if not title:
            title = str(raw.get("name") or raw.get("title") or "")
        if not title.startswith(PREFIX):
            continue
        external_id = str(raw.get("id") or "")
        nirvana_hits.append((external_id, title, task.state.value))

    # 2. Zoho tasks whose Subject starts with E2E-NV-.
    zoho_hits: list[tuple[str, str]] = []
    try:
        async with httpx.AsyncClient() as http:
            resp = await http.get(
                f"{ZOHO_EU_BASE_URL}/Tasks",
                params={"fields": "Subject,id", "per_page": 200},
                headers={"Authorization": f"Zoho-oauthtoken {token}"},
            )
        if resp.status_code == 200:
            for record in (resp.json().get("data") or []):
                subject = str(record.get("Subject") or "")
                if subject.startswith(PREFIX):
                    zoho_hits.append((str(record.get("id")), subject))
        else:
            print(f"zoho task list answered {resp.status_code}")
    except Exception as exc:
        print(f"could not read Zoho: {type(exc).__name__}: {exc}")

    # 3. sync_state rows that link to any of it.
    external_ids = [nid for nid, _, _ in nirvana_hits]
    zoho_ids = [zid for zid, _ in zoho_hits]
    linked_rows = []
    async with session_factory() as session:
        rows = (
            await session.execute(
                select(SyncState.zoho_task_id, SyncState.external_task_id)
                .where(
                    or_(
                        SyncState.external_task_id.in_(external_ids),
                        SyncState.zoho_task_id.in_(zoho_ids),
                    )
                )
                if (external_ids or zoho_ids)
                else select(SyncState.zoho_task_id, SyncState.external_task_id).where(
                    SyncState.zoho_task_id == "-none-"
                )
            )
        ).all()
        linked_rows = [(r[0], r[1]) for r in rows]

    print(f"Nirvana tasks named {PREFIX}*: {len(nirvana_hits)}")
    for nid, title, state in nirvana_hits:
        print(f"  [{state}] {nid}  {title}")
    print(f"Zoho tasks with an {PREFIX}* Subject: {len(zoho_hits)}")
    for zid, subject in zoho_hits:
        print(f"  {zid}  {subject}")
    print(f"sync_state rows to remove: {len(linked_rows)}")
    for zid, nid in linked_rows:
        print(f"  {zid}  {nid}")

    if not apply:
        print("\nDRY RUN — nothing was changed. Re-run with 'apply' to remove them.")
        return 0

    # Remove the Nirvana tasks that are still active.
    for nid, title, state in nirvana_hits:
        if state == "trashed":
            print(f"  already in trash, cannot be removed from here: {nid} {title}")
            continue
        try:
            await nirvana.delete(nid, task_name=title, notify=False)
            print(f"  trashed Nirvana {nid}")
        except Exception as exc:
            print(f"  could not trash Nirvana {nid}: {type(exc).__name__}: {exc}")

    # Remove the Zoho counterparts (soft delete -> Recycle Bin).
    for zid, subject in zoho_hits:
        try:
            await delete_zoho_task(zid, token, task_name=subject, notify=False)
            print(f"  deleted Zoho {zid}")
        except Exception as exc:
            print(f"  could not delete Zoho {zid}: {type(exc).__name__}: {exc}")

    # Remove the link rows.
    async with session_factory() as session:
        await session.execute(
            sql_delete(SyncState).where(
                or_(
                    SyncState.external_task_id.in_(external_ids),
                    SyncState.zoho_task_id.in_(zoho_ids),
                )
            )
            if (external_ids or zoho_ids)
            else sql_delete(SyncState).where(SyncState.zoho_task_id == "-none-")
        )
        await session.commit()
    print(f"  removed {len(linked_rows)} sync_state row(s)")

    await nirvana.close()
    await engine.dispose()
    print("\nDone.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(apply="apply" in sys.argv)))
