"""Microsoft Graph app-only token (client-credentials flow) via MSAL.

MSAL caches the token and returns the cached one until it is close to expiry,
so calling get_token() before every request is cheap.

If Graph still answers 401 (e.g. the token was revoked), mail.py calls
get_token(force_refresh=True). That builds a fresh MSAL app with an empty
cache, which guarantees a brand-new token.

The MSAL app is created on the FIRST token request, not at startup. MSAL
validates the tenant URL when the app object is created (and raises if
MS_TENANT_ID is empty), and the service must be able to start before the
Microsoft settings exist (the deployment guide step 4).

MSAL is a synchronous library, so we run it in a worker thread.
"""

import asyncio

import msal

from concierge.platform.config import Settings
from concierge.platform.logging_setup import log_event

GRAPH_SCOPE = ["https://graph.microsoft.com/.default"]


class GraphAuthError(Exception):
    pass


class GraphTokenProvider:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._app: msal.ConfidentialClientApplication | None = None

    def _new_app(self) -> msal.ConfidentialClientApplication:
        s = self.settings
        if not s.ms_tenant_id or not s.mail_client_id or not s.mail_client_secret.get_secret_value():
            raise GraphAuthError("Microsoft Graph is not configured (MS_TENANT_ID / MAIL_CLIENT_ID / MAIL_CLIENT_SECRET)")
        try:
            return msal.ConfidentialClientApplication(
                client_id=s.mail_client_id,
                authority=f"https://login.microsoftonline.com/{s.ms_tenant_id}",
                client_credential=s.mail_client_secret.get_secret_value(),
            )
        except ValueError as exc:  # e.g. a malformed tenant id
            raise GraphAuthError(f"invalid Microsoft settings: {exc}") from exc

    async def get_token(self, force_refresh: bool = False) -> str:
        if self._app is None or force_refresh:
            # building the app may contact login.microsoftonline.com, so do it in a thread
            self._app = await asyncio.to_thread(self._new_app)
        result = await asyncio.to_thread(self._app.acquire_token_for_client, scopes=GRAPH_SCOPE)
        if "access_token" not in result:
            # e.g. invalid_client = wrong or expired client secret
            log_event("graph_token_failed", level="error",
                      error=result.get("error"), description=(result.get("error_description") or "")[:200])
            raise GraphAuthError(result.get("error") or "token request failed")
        return result["access_token"]
