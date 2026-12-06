"""GET /health - for an uptime checker and for a quick look after deploys.

Returns 200 with status "ok" or "warn", or 503 with status "down" if the
database is unreachable. Never returns secrets.
"""

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter()


@router.get("/health")
async def health(request: Request):
    deps = request.app.state.platform  # settings, db, clock
    settings = deps.settings
    result: dict = {"status": "ok", "env": settings.app_env, "fakes": settings.use_fakes, "warnings": []}

    try:
        await deps.db.command("ping")
        result["db"] = "ok"
        result["bots"] = len(await request.app.state.bots.active())
    except Exception as exc:  # any DB problem
        result["db"] = f"down: {type(exc).__name__}"
        result["status"] = "down"

    # "connect your own mailbox": off (not set up), ready, or misconfigured (set up but unusable -> nobody is offered a link)
    login, vault = getattr(deps, "login", None), getattr(deps, "vault", None)
    if settings.ms_login_client_id:
        ready = bool(login and login.configured and vault and vault.ready)
        result["mailbox_signin"] = "ready" if ready else "misconfigured"
        if not ready:
            result["warnings"].append("mailbox sign-in is set up but unusable: check TOKEN_ENCRYPTION_KEY and an https APP_BASE_URL")
    else:
        result["mailbox_signin"] = "off"

    missing = settings.missing_required()
    if missing:
        result["warnings"].append(f"missing settings: {', '.join(missing)}")

    expires = settings.mail_client_secret_expires
    if expires is not None:
        days_left = (expires - deps.clock().date()).days
        result["graph_secret_days_left"] = days_left
        if days_left <= 30:
            result["warnings"].append(f"Graph client secret expires in {days_left} days")

    if result["status"] == "ok" and result["warnings"]:
        result["status"] = "warn"
    return JSONResponse(result, status_code=503 if result["status"] == "down" else 200)
