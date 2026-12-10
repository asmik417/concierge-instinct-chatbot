"""Loads all settings from environment variables / the .env file.

Every setting the app uses is listed here, in one place. Other modules never
read os.environ directly - they receive a Settings object.

Secrets use SecretStr, so printing or logging Settings shows '**********'
instead of the real value. Use .get_secret_value() only at the point of use.
"""

from datetime import date
from functools import lru_cache
from typing import Literal

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- App ---
    app_env: Literal["dev", "production"] = "dev"
    app_base_url: str = "http://localhost:8000"
    timezone: str = "Asia/Kolkata"
    log_level: str = "INFO"
    use_fakes: bool = False

    # --- MongoDB ---
    mongodb_uri: SecretStr = SecretStr("")
    mongodb_db: str = "concierge"

    # --- WhatsApp ---
    wa_graph_version: str = "v25.0"
    wa_app_id: str = ""  # the "concierge-app" Meta app (not secret; used by scripts/check_whatsapp.py)
    wa_phone_number_id: str = ""
    wa_waba_id: str = ""
    wa_access_token: SecretStr = SecretStr("")
    wa_app_secret: SecretStr = SecretStr("")
    wa_verify_token: SecretStr = SecretStr("")
    templates_enabled: bool = False
    wa_window_margin_minutes: int = 10

    # --- Microsoft ---
    ms_tenant_id: str = ""
    mail_client_id: str = ""
    mail_client_secret: SecretStr = SecretStr("")
    mail_client_secret_expires: date | None = None
    md_mailbox: str = ""
    admin_client_id: str = ""
    admin_client_secret: SecretStr = SecretStr("")
    session_secret: SecretStr = SecretStr("")

    # --- Microsoft sign-in for each person's own mailbox (tenants/onboarding.py) ---
    # An Entra app with DELEGATED Mail.Read + Mail.Send and the redirect URL
    # <APP_BASE_URL>/auth/microsoft/callback. Empty = the "connect your mailbox" feature is off.
    ms_login_client_id: str = ""
    ms_login_client_secret: SecretStr = SecretStr("")
    # Fernet key(s) that encrypt the stored sign-in tokens (platform/crypto.py). Never put it in the database.
    token_encryption_key: SecretStr = SecretStr("")
    connect_link_minutes: int = 15  # how long a "connect your mailbox" link works
    # Shared secret for POST /internal/invite, which the front-desk bot calls on 127.0.0.1 to hand over a
    # verified employee. Empty = that endpoint is off. At least 32 characters.
    internal_api_secret: SecretStr = SecretStr("")

    # --- Two numbers, two purposes (tenants/numbers.py) ---
    # WA_PHONE_NUMBER_ID above is the MD's number: his concierge only, exactly one account, never an employee.
    # Employees use the front-desk bot's number. That number belongs to the front-desk bot: it receives every message
    # and is the only program that sends on it. The two programs talk on this machine only:
    #   front-desk bot -> us:  POST /internal/wa/inbound   (an employee's concierge message)
    #   us -> front-desk bot:  POST BRIDGE_SEND_URL        (our reply, as a ready WhatsApp payload)
    # Both directions carry INTERNAL_API_SECRET in the X-Concierge-Secret header.
    employee_phone_number_id: str = ""  # Meta's phone number ID of the front-desk bot's number. Empty = no employee accounts.
    bridge_send_url: str = ""  # e.g. http://127.0.0.1:8000/internal/wa/send (must be on this machine)

    # --- Anthropic ---
    anthropic_api_key: SecretStr = SecretStr("")
    claude_model_classify: str = "claude-haiku-5-5"
    claude_model_chat: str = "claude-sonnet-5-5"
    claude_timeout_seconds: float = 60.0

    # --- Behaviour ---
    default_lookback: Literal["since_last_capped_3d", "last_24h", "last_3d"] = "since_last_capped_3d"
    max_emails_per_run: int = 300
    max_important_messages: int = 10
    classify_batch_size: int = 30
    draft_expiry_hours: int = 48
    # Reply drafts (Phase 3a). Recipients on other domains are flagged "outside the company" in the preview.
    # Comma-separated; empty = just the domain of MD_MAILBOX.
    internal_domains: str = ""
    # Appended to every reply by code (plain text, "\n" for new lines); empty = nothing appended.
    reply_signature: str = ""
    # New emails (not replies): the assistant may prepare one for the person to confirm with SEND.
    # Off unless switched on per account or org (scripts/tenants.py set <slug> new_email_enabled true);
    # while off the tool is withheld and replies still work.
    new_email_enabled: bool = False
    # Email templates (skills/email/templates.py): save, list, use and delete reusable texts in the chat.
    # Off unless switched on per account or org. ("templates_enabled" is a different thing: WhatsApp templates.)
    email_templates_enabled: bool = False
    # Attachments on NEW emails, taken from emails already in the mailbox. Off unless switched on per
    # account or org; needs new_email_enabled as well.
    email_attachments_enabled: bool = False
    retention_days: int = 365  # email_index + alerts (metadata only) are auto-deleted after this (TTL indexes)
    # Chat history and reply drafts hold what the bot SAID about emails (summaries, draft text), so they
    # are kept for a shorter time.
    chat_retention_days: int = 90

    # --- Inbox watcher + urgent alerts (skills/email/alerts.py) ---
    inbox_watch_enabled: bool = False  # true = read new emails every few minutes and record urgent ones
    inbox_watch_interval_seconds: int = 300
    inbox_watch_startup_lookback_minutes: int = 60  # how far back the first check after a restart looks
    alert_daily_cap: int = 5  # most alerts per IST day; the rest are recorded as "over_daily_cap"
    alert_quiet_start: str = "22:00"  # local time; alerts in quiet hours are recorded as "held_quiet_hours"
    alert_quiet_end: str = "07:00"  # (VIP senders are not held). Same value for both = no quiet hours.
    # true = also send each alert on WhatsApp to the MD contact, only while his 24h window is open (free text,
    # no template). false = alerts are only recorded (scripts/report_alerts.py and the log).
    # false = the assistant has no watch tools and tells the MD alerts are waiting for WhatsApp billing.
    watches_enabled: bool = False
    alerts_whatsapp: bool = False

    # --- Services (what an account's bot does) ---
    # Comma-separated: "email" (digest, questions, replies, alerts) and/or "language" (translation and
    # daily words, skills/language). An account without "email" never reads a mailbox and is never
    # offered a sign-in. Overridable per account: scripts/tenants.py set <slug> services language
    services: str = "email"
    lesson_words_per_day: int = 5  # how many new words one lesson teaches

    @field_validator("services")
    @classmethod
    def _known_services(cls, value: str) -> str:
        names = [s.strip().lower() for s in (value or "").split(",") if s.strip()]
        unknown = sorted(set(names) - {"email", "language"})
        if unknown or not names:
            raise ValueError(f"services must be 'email', 'language' or both, got '{value}'")
        return ",".join(dict.fromkeys(names))

    def has_service(self, name: str) -> bool:
        return name in self.services.split(",")

    def missing_required(self) -> list[str]:
        """Names of settings that must be set before the bot can run for real."""
        required = {
            "MONGODB_URI": self.mongodb_uri.get_secret_value(),
            "WA_PHONE_NUMBER_ID": self.wa_phone_number_id,
            "WA_ACCESS_TOKEN": self.wa_access_token.get_secret_value(),
            "WA_APP_SECRET": self.wa_app_secret.get_secret_value(),
            "WA_VERIFY_TOKEN": self.wa_verify_token.get_secret_value(),
        }
        if not self.use_fakes:
            required.update(
                {
                    "MS_TENANT_ID": self.ms_tenant_id,
                    "MAIL_CLIENT_ID": self.mail_client_id,
                    "MAIL_CLIENT_SECRET": self.mail_client_secret.get_secret_value(),
                    "MD_MAILBOX": self.md_mailbox,
                    "ANTHROPIC_API_KEY": self.anthropic_api_key.get_secret_value(),
                }
            )
        return [name for name, value in required.items() if not value or value.startswith("replace-me")]

    def secret_values(self) -> list[str]:
        """All secret values, so the logger can redact them if they ever appear in a message."""
        secrets = [
            self.mongodb_uri,
            self.wa_access_token,
            self.wa_app_secret,
            self.wa_verify_token,
            self.mail_client_secret,
            self.admin_client_secret,
            self.session_secret,
            self.ms_login_client_secret,
            self.token_encryption_key,
            self.internal_api_secret,
            self.anthropic_api_key,
        ]
        return [s.get_secret_value() for s in secrets if len(s.get_secret_value()) >= 8]


@lru_cache
def get_settings() -> Settings:
    """Settings read once from the environment / .env and reused."""
    return Settings()
