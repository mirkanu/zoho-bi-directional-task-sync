# app/main.py
import asyncio
import logging as _stdlib_logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import resend
from arq.connections import RedisSettings, create_pool
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.core.logging import configure_logging, get_logger
from app.providers.base import get_provider
from app.todoist.sync_manager import startup_sync
from app.zoho.client import ZohoClient
from app.zoho.state import token_state, zoho_field_cache
from app.health.router import router as health_router
from app.status.router import router as status_router
from app.webhooks.router import router as webhooks_router
from app.zoho.token_manager import (
    KV_ACCESS_TOKEN_KEY,
    KV_EXPIRES_AT_KEY,
    load_token_from_kv,
    proactive_refresh_loop,
    refresh_access_token,
    upsert_kv,
)

log = get_logger(__name__)
_log = _stdlib_logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    configure_logging(settings.log_level)
    resend.api_key = settings.resend_api_key
    log.info(
        "startup",
        zoho_region=settings.zoho_region,
        todoist_task_id_field=settings.zoho_todoist_task_id_field or "NOT_SET",
        log_level=settings.log_level,
    )

    # Build async DB session factory for token persistence.
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    # 1. Load token from kv_store. Refresh if missing or expired.
    async with session_factory() as session:
        stored_token, stored_expires_at = await load_token_from_kv(session)

    now_utc = datetime.now(timezone.utc)
    # Refresh if token is missing, unknown expiry, already expired, OR within 5
    # minutes of expiry.  Without this buffer, a restart at the exact moment the
    # token is about to expire would pass the check, then fail every API call
    # until the proactive_refresh_loop fires 50 minutes later.
    needs_refresh = (
        not stored_token
        or stored_expires_at is None
        or stored_expires_at <= now_utc + timedelta(minutes=5)
    )
    if needs_refresh:
        access_token, expires_at = await refresh_access_token(settings)
        async with session_factory() as session:
            await upsert_kv(session, KV_ACCESS_TOKEN_KEY, access_token)
            await upsert_kv(session, KV_EXPIRES_AT_KEY, expires_at.isoformat())
            await session.commit()
    else:
        access_token = stored_token
        expires_at = stored_expires_at

    token_state["access_token"] = access_token
    token_state["expires_at"] = expires_at

    # 2. Resolve Todoist_Task_ID api_name + Status picklist via field metadata.
    #    resolve_field_metadata() tolerates a reduced Zoho OAuth scope: the
    #    /settings/fields endpoint requires ZohoCRM.settings.fields.READ, and
    #    that scope can be withdrawn from the API console at any time. When it
    #    is, the api_name falls back to the configured override or the known
    #    default and the picklist comes back empty.
    client = ZohoClient(access_token=access_token)
    meta = await client.resolve_field_metadata(
        "Tasks",
        api_name_override=settings.zoho_todoist_task_id_field,
    )
    zoho_field_cache["todoist_task_id_api_name"] = meta["todoist_task_id_api_name"]
    zoho_field_cache["status_picklist_values"] = meta["status_picklist_values"]

    # The field was not found by label AND no override was configured — the
    # api_name fell back to the known default, so say so. Distinct from
    # "metadata unavailable" (a reduced scope), which the client already
    # logged: there the field may well exist, we simply could not read it.
    if meta.get("metadata_available") and not meta.get("field_found"):
        _log.warning("zoho_todoist_task_id_field_not_found")
        log.warning(
            "zoho_todoist_task_id_field_not_found",
            hint="No custom field with 'Todoist' in field_label — check Zoho Tasks module settings.",
        )

    # Pitfall 5: verify configured terminal statuses exist in the live picklist.
    # Only meaningful when the picklist was actually read — an empty picklist
    # means "unavailable" (reduced scope), not "no such status".
    if meta.get("metadata_available"):
        picklist = set(meta["status_picklist_values"])
        for status in settings.zoho_terminal_statuses_list:
            if picklist and status not in picklist:
                _log.warning("zoho_terminal_status_not_in_picklist")
                log.warning(
                    "zoho_terminal_status_not_in_picklist",
                    configured_status=status,
                    available_status_values=sorted(picklist),
                )

    # 3. Start the proactive refresh loop as a background asyncio task.
    refresh_task = asyncio.create_task(
        proactive_refresh_loop(token_state, session_factory),
        name="zoho_proactive_refresh_loop",
    )
    app.state.zoho_refresh_task = refresh_task

    # 4. Initialise the active TaskProvider and run startup sync (loads/persists
    #    sync_token, filters footerless items) — Todoist only. A failure
    #    (TodoistAuthError) propagates and halts boot — matches Zoho's fail-fast
    #    posture (SYNC-5).
    task_provider = get_provider(settings)
    try:
        # startup_sync is Todoist's Sync-API-token warm-up; Nirvana has no equivalent
        # concept (D-09: it relies on the 15-min poll cron picking up drift instead
        # of a startup delta fetch).
        if settings.task_provider == "todoist":
            await startup_sync(task_provider, session_factory, settings)
    except Exception:
        await task_provider.close()  # prevent client leak on boot failure
        refresh_task.cancel()
        try:
            await refresh_task
        except (asyncio.CancelledError, Exception):
            pass
        raise
    app.state.task_provider = task_provider

    # 5. Create ArqRedis pool for webhook job enqueue (Phase 6).
    redis = await create_pool(RedisSettings.from_dsn(settings.redis_url))
    app.state.redis = redis
    # Store session_factory so webhook handlers can reuse it (Phase 6 Todoist lookup).
    app.state.session_factory = session_factory

    yield

    # Shutdown: cancel the refresh task.
    refresh_task.cancel()
    try:
        await refresh_task
    except (asyncio.CancelledError, Exception):
        pass
    # Close the task provider's HTTP client (frees httpx.AsyncClient).
    await app.state.task_provider.close()
    # Close the ArqRedis pool (Phase 6).
    await app.state.redis.aclose()
    await engine.dispose()
    log.info("shutdown")


app = FastAPI(lifespan=lifespan)
app.include_router(health_router, tags=["health"])
app.include_router(status_router, tags=["status"])
app.include_router(webhooks_router, prefix="/webhooks", tags=["webhooks"])
