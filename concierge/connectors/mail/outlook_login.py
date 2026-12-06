"""Microsoft sign-in for one person's own mailbox (delegated access).

The person signs in on Microsoft's own page (password and two-step verification stay
with Microsoft; we never see them) and accepts "read and send your mail". Microsoft
then gives us tokens that work for THAT mailbox only, and that the person or their IT
admin can revoke at any time.

Two parts:
  MicrosoftLogin          the sign-in itself (OAuth authorization-code flow with PKCE, via MSAL)
  DelegatedTokenProvider  afterwards: hands GraphMailbox a fresh access token, refreshing it
                          silently, and saves the updated tokens (encrypted) when they change

Tokens live in an MSAL token cache that is serialised, encrypted with TokenVault and
stored on the account's record. Nothing here logs a token, a code or a cache.

MSAL is synchronous and makes network calls, so everything runs in a worker thread.
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import msal

from concierge.connectors.mail.outlook_auth import GraphAuthError
from concierge.platform.config import Settings
from concierge.platform.logging_setup import log_event

# What we ask the person to allow. MSAL adds openid, profile and offline_access itself.
LOGIN_SCOPES = ["Mail.Read", "Mail.Send"]


@dataclass
class LoginResult:
    ok: bool
    email: str = ""  # lowercase sign-in address
    name: str = ""
    ms_tenant_id: str = ""  # the Microsoft tenant the account belongs to
    cache: str = ""  # serialised MSAL token cache (holds the refresh token) - encrypt before storing
    error: str = ""


class MicrosoftLogin:
    def __init__(self, settings: Settings) -> None:
        self.client_id = settings.ms_login_client_id
        self.secret = settings.ms_login_client_secret.get_secret_value()
        self.default_tenant = settings.ms_tenant_id
        self.redirect_uri = settings.app_base_url.rstrip("/") + "/auth/microsoft/callback"

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.secret and self.default_tenant and self.redirect_uri.startswith("https://"))

    def _app(self, ms_tenant_id: str, cache: msal.SerializableTokenCache | None = None):
        # A tenant-specific authority: only accounts of that one Microsoft tenant can sign in.
        return msal.ConfidentialClientApplication(
            client_id=self.client_id, client_credential=self.secret,
            authority=f"https://login.microsoftonline.com/{ms_tenant_id or self.default_tenant}", token_cache=cache)

    async def start(self, ms_tenant_id: str, login_hint: str) -> dict:
        """Begin a sign-in. Returns MSAL's flow record (state, PKCE verifier, nonce, auth_uri):
        keep it server-side until the callback. flow["auth_uri"] is where to send the browser."""
        def run() -> dict:
            # The code comes back in the URL (not form_post): a cross-site POST would not carry our
            # SameSite=Lax cookie. A leaked code is useless without the PKCE verifier and client secret.
            return self._app(ms_tenant_id).initiate_auth_code_flow(
                LOGIN_SCOPES, redirect_uri=self.redirect_uri, login_hint=login_hint or None, prompt="select_account")
        return await asyncio.to_thread(run)

    async def finish(self, ms_tenant_id: str, flow: dict, query: dict) -> LoginResult:
        """Complete the sign-in with what Microsoft sent to the callback. MSAL checks state, PKCE and nonce."""
        def run() -> LoginResult:
            cache = msal.SerializableTokenCache()
            try:
                result = self._app(ms_tenant_id, cache).acquire_token_by_auth_code_flow(flow, query)
            except ValueError:  # state mismatch or a malformed response (the text may quote the state: not kept)
                return LoginResult(False, error="invalid_response")
            if "access_token" not in result:
                return LoginResult(False, error=result.get("error") or "sign-in failed")
            claims = result.get("id_token_claims") or {}
            email = (claims.get("preferred_username") or claims.get("email") or "").strip().lower()
            return LoginResult(True, email=email, name=claims.get("name") or "", ms_tenant_id=claims.get("tid") or "",
                               cache=cache.serialize())
        return await asyncio.to_thread(run)

    async def silent(self, ms_tenant_id: str, cache_text: str, force_refresh: bool = False) -> tuple[str | None, str | None]:
        """-> (access token or None, new serialised cache if it changed)."""
        def run():
            cache = msal.SerializableTokenCache()
            cache.deserialize(cache_text)
            app = self._app(ms_tenant_id, cache)
            accounts = app.get_accounts()
            if not accounts:
                return None, None
            result = app.acquire_token_silent(LOGIN_SCOPES, account=accounts[0], force_refresh=force_refresh)
            token = (result or {}).get("access_token")
            return token, (cache.serialize() if cache.has_state_changed else None)
        return await asyncio.to_thread(run)


class DelegatedTokenProvider:
    """Same interface as GraphTokenProvider (get_token), for one person's signed-in mailbox."""

    def __init__(self, login, ms_tenant_id: str, cache_text: str,
                 save: Callable[[str], Awaitable[None]], on_revoked: Callable[[], Awaitable[None]]) -> None:
        self.login = login
        self.ms_tenant_id = ms_tenant_id
        self._cache = cache_text
        self._save = save  # called with the new cache text whenever Microsoft rotated the tokens
        self._on_revoked = on_revoked  # called once when the sign-in no longer works
        self._lock = asyncio.Lock()

    async def get_token(self, force_refresh: bool = False) -> str:
        async with self._lock:  # one refresh at a time, so a rotated refresh token is never lost
            token, new_cache = await self.login.silent(self.ms_tenant_id, self._cache, force_refresh)
            if new_cache:
                self._cache = new_cache
                await self._save(new_cache)
            if not token:
                # the person or an admin revoked access, the password changed, or 90 days passed unused
                log_event("mailbox_signin_expired", level="warning")
                await self._on_revoked()
                raise GraphAuthError("the Microsoft sign-in has expired or was revoked")
            return token
