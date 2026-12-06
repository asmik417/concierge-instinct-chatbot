"""FastAPI entry point.

Run locally:   .venv/bin/uvicorn concierge.main:app --reload
On the server: systemd runs uvicorn (see deploy/concierge.service)

One service runs every client's bot. At startup it connects to the database, makes sure
the client registry exists (tenants/registry.py) and starts the background inbox check.
Each incoming WhatsApp message is handed to the bot that owns the number it was sent to.

create_app(deps) lets tests pass in one ready-made bot built from fakes. USE_FAKES=true
swaps WhatsApp, the mailbox and the classifier for fakes (local demo only; refused in production).
"""

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI

from concierge.connectors.mail.outlook_login import MicrosoftLogin
from concierge.orchestrator import connect as connect_pages
from concierge.orchestrator import health, internal, webhook
from concierge.orchestrator.watcher import watch_forever
from concierge.platform.config import Settings, get_settings
from concierge.platform.crypto import TokenVault
from concierge.platform.db import connect, ensure_indexes
from concierge.platform.deps import Deps
from concierge.platform.logging_setup import log_event, setup_logging
from concierge.platform.timeutil import utc_now
from concierge.skills.email.refs import backfill_refs
from concierge.tenants.registry import Bots, Platform, StaticBots, migrate_single_tenant


async def build_platform(settings: Settings) -> Platform:
    """Connect to the real database and prepare it (indexes, the client registry)."""
    if settings.app_env == "production" and settings.use_fakes:
        raise RuntimeError("USE_FAKES=true is not allowed in production")
    missing = settings.missing_required()
    if missing:
        if settings.app_env == "production":
            raise RuntimeError(f"Missing required settings: {', '.join(missing)}")
        log_event("settings_missing", level="warning", missing=missing)

    db = connect(settings)
    await ensure_indexes(db, settings.retention_days, settings.chat_retention_days)
    await migrate_single_tenant(db, settings, utc_now)
    backfilled = await backfill_refs(db)
    if backfilled:
        log_event("email_refs_backfilled", count=backfilled)
    login, vault = MicrosoftLogin(settings), TokenVault(settings.token_encryption_key.get_secret_value())
    if settings.ms_login_client_id and not (login.configured and vault.ready):
        # fail closed: without a usable key or an https address nobody is offered a sign-in link
        log_event("mailbox_signin_unavailable", level="warning", login_configured=login.configured,
                  encryption_key=vault.ready)
    return Platform(settings=settings, db=db, clock=utc_now, login=login, vault=vault)


async def build_deps(settings: Settings, slug: str | None = None) -> Deps:
    """One client's bot, for scripts and tests. slug=None means the only client (or the first one)."""
    platform = await build_platform(settings)
    bots = await Bots(platform).active()
    if slug:
        bots = [b for b in bots if b.tenant["slug"] == slug]
    if not bots:
        raise RuntimeError(f"No active client{f' named {slug}' if slug else ''} (scripts/tenants.py list)")
    return bots[0]


def create_app(deps: Deps | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        watcher = None
        if deps is None:
            settings = get_settings()
            setup_logging(settings.log_level, settings.secret_values())
            app.state.platform = await build_platform(settings)
            app.state.bots = Bots(app.state.platform)
            # The background inbox check runs only in the real service, for every bot that has it switched on.
            watcher = asyncio.create_task(watch_forever(app.state.bots, settings.inbox_watch_interval_seconds))
        log_event("app_started", env=app.state.platform.settings.app_env, fakes=app.state.platform.settings.use_fakes,
                  bots=len(await app.state.bots.active()))
        yield
        if watcher is not None:
            watcher.cancel()
        log_event("app_stopped")

    app = FastAPI(title="Concierge Instinct", lifespan=lifespan, docs_url=None, redoc_url=None)
    if deps is not None:  # one ready-made bot: it is also its own "platform" (settings, db, clock)
        app.state.platform = deps
        app.state.bots = StaticBots(deps)
    app.include_router(health.router)
    app.include_router(webhook.router)
    app.include_router(connect_pages.router)
    app.include_router(internal.router)
    return app


app = create_app()
