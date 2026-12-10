"""MongoDB connection, collection names and indexes.

We use PyMongo's built-in async client (AsyncMongoClient). Motor is deprecated.
Tests pass in an in-memory fake database instead (mongomock-motor), so nothing
in the app creates its own connection except `connect()` below.

Collections (full field lists are in the design notes section 2):
  contacts      - allowlist + roles (MD on WhatsApp, admins by Microsoft email)
  wa_messages   - every inbound/outbound WhatsApp message with status
  email_index   - email METADATA + category (never bodies, never bodyPreview)
  drafts        - outgoing emails waiting for admin approval (Phase 3)
  agent_runs    - every Claude call: model, tokens, cost, status
  vip_senders   - senders that are always Important
  admin_audit   - who did what on the admin page (Phase 3)
  alerts        - urgent or watched-for emails found by the inbox watcher (metadata only), and what happened to each
  watches       - "tell me when X replies": what the MD asked the bot to watch for
  tenants       - the client registry: one row per bot (tenants/registry.py). Every other collection's
                  rows carry that client's tenant_id.
"""

from pymongo import ASCENDING, DESCENDING, AsyncMongoClient
from pymongo.asynchronous.database import AsyncDatabase

from concierge.platform.config import Settings

CONTACTS = "contacts"
WA_MESSAGES = "wa_messages"
EMAIL_INDEX = "email_index"
DRAFTS = "drafts"
AGENT_RUNS = "agent_runs"
VIP_SENDERS = "vip_senders"
ADMIN_AUDIT = "admin_audit"
ALERTS = "alerts"
WATCHES = "watches"
TENANTS = "tenants"
ORGS = "orgs"  # companies: which sign-in domains and Microsoft tenant belong to each
LESSON_WORDS = "lesson_words"  # an account's own word list for language lessons (empty = the built-in 500)
LESSON_PROGRESS = "lesson_progress"  # which words each contact has been taught, and when they were last revised
EMAIL_TEMPLATES = "email_templates"  # reusable email texts with blanks: a person's own, and company ones (shared)
CONNECT_LINKS = "connect_links"  # one-time "connect your mailbox" links (only a hash of the link is stored)

# Every collection whose rows belong to one client. Bots reach them only through
# tenants/scoped_db.ScopedDB, which stamps and filters on tenant_id.
TENANT_SCOPED = [CONTACTS, WA_MESSAGES, EMAIL_INDEX, DRAFTS, AGENT_RUNS, VIP_SENDERS, ADMIN_AUDIT, ALERTS, WATCHES,
                 LESSON_WORDS, LESSON_PROGRESS, EMAIL_TEMPLATES]


def connect(settings: Settings) -> AsyncDatabase:
    """Open the Atlas connection (lazy - the first query actually connects)."""
    client = AsyncMongoClient(
        settings.mongodb_uri.get_secret_value(),
        tz_aware=True,  # datetimes come back with tzinfo=UTC
        serverSelectionTimeoutMS=5000,
        appname="concierge",
    )
    return client[settings.mongodb_db]


DEFAULT_RETENTION_DAYS = 365


async def _ttl_index(db, collection: str, field: str, seconds: int) -> None:
    """Create the 'retention_ttl' index, or change how long it keeps rows if the setting changed."""
    existing = (await db[collection].index_information()).get("retention_ttl")
    if existing is None:
        await db[collection].create_index([(field, ASCENDING)], expireAfterSeconds=seconds, name="retention_ttl")
    elif existing.get("expireAfterSeconds") != seconds:
        try:
            await db.command("collMod", collection, index={"name": "retention_ttl", "expireAfterSeconds": seconds})
        except Exception:  # e.g. the in-memory test database has no collMod: replace the index
            await db[collection].drop_index("retention_ttl")
            await db[collection].create_index([(field, ASCENDING)], expireAfterSeconds=seconds, name="retention_ttl")


async def ensure_indexes(db, retention_days: int = DEFAULT_RETENTION_DAYS,
                         chat_retention_days: int | None = None) -> None:
    """Create all indexes. Safe to run on every startup (existing ones are kept).

    Retention: TTL indexes make MongoDB delete documents automatically
    (a background job runs about once a minute):
      wa_messages, drafts  - deleted `chat_retention_days` after created_at
      email_index          - deleted `retention_days` after received_at
      alerts               - deleted `retention_days` after created_at
    A changed setting is applied to the existing index at the next start.
    """
    has_string = {"$type": "string"}
    ttl_seconds = int(retention_days) * 24 * 3600
    chat_ttl_seconds = int(chat_retention_days if chat_retention_days is not None else retention_days) * 24 * 3600

    # tenants (the client registry)
    await db[TENANTS].create_index([("slug", ASCENDING)], unique=True, name="slug_unique")
    # not unique: several clients may share one WhatsApp number
    await db[TENANTS].create_index([("wa_phone_number_id", ASCENDING), ("active", ASCENDING)], name="phone_active")

    # orgs (companies)
    await db[ORGS].create_index([("slug", ASCENDING)], unique=True, name="slug_unique")
    # connect links: looked up by hash; MongoDB deletes them one hour after they expire
    await db[CONNECT_LINKS].create_index([("token_hash", ASCENDING)], unique=True, name="token_hash_unique")
    await db[CONNECT_LINKS].create_index(
        [("state", ASCENDING)], unique=True, partialFilterExpression={"state": has_string}, name="state_unique")
    await db[CONNECT_LINKS].create_index([("expires_at", ASCENDING)], expireAfterSeconds=3600, name="expiry_ttl")

    # contacts
    await db[CONTACTS].create_index(
        [("tenant_id", ASCENDING), ("wa_id", ASCENDING)], unique=True, partialFilterExpression={"wa_id": has_string},
        name="tenant_wa_id_unique"
    )
    await db[CONTACTS].create_index(
        [("tenant_id", ASCENDING), ("email", ASCENDING)], unique=True, partialFilterExpression={"email": has_string},
        name="tenant_email_unique"
    )
    await db[CONTACTS].create_index([("roles", ASCENDING), ("active", ASCENDING)], name="roles_active")

    # wa_messages
    await db[WA_MESSAGES].create_index(
        [("wamid", ASCENDING)], unique=True, partialFilterExpression={"wamid": has_string}, name="wamid_unique"
    )
    await db[WA_MESSAGES].create_index([("contact_id", ASCENDING), ("created_at", DESCENDING)], name="contact_time")
    await db[WA_MESSAGES].create_index([("request_id", ASCENDING)], name="request_id")
    await db[WA_MESSAGES].create_index([("allowed", ASCENDING), ("created_at", DESCENDING)], name="allowed_time")
    await db[WA_MESSAGES].create_index([("status", ASCENDING), ("created_at", DESCENDING)], name="status_time")
    await _ttl_index(db, WA_MESSAGES, "created_at", chat_ttl_seconds)

    # email_index
    await db[EMAIL_INDEX].create_index([("tenant_id", ASCENDING), ("graph_id", ASCENDING)], unique=True,
                                       name="tenant_graph_id_unique")
    # Also serves "newest first" sorts (a single-field index works in both directions).
    await _ttl_index(db, EMAIL_INDEX, "received_at", ttl_seconds)
    await db[EMAIL_INDEX].create_index([("category", ASCENDING), ("received_at", DESCENDING)], name="category_received")
    await db[EMAIL_INDEX].create_index([("from_address", ASCENDING), ("received_at", DESCENDING)], name="from_received")
    await db[EMAIL_INDEX].create_index(
        [("subject", "text"), ("from_name", "text"), ("from_address", "text")], name="text_search"
    )

    # drafts (Phase 3)
    await db[DRAFTS].create_index([("status", ASCENDING), ("created_at", DESCENDING)], name="status_time")
    await db[DRAFTS].create_index([("requested_by", ASCENDING), ("created_at", DESCENDING)], name="requester_time")
    await db[DRAFTS].create_index([("in_reply_to_graph_id", ASCENDING)], name="in_reply_to")
    await db[DRAFTS].create_index(
        [("expires_at", ASCENDING)], partialFilterExpression={"status": "pending"}, name="pending_expiry"
    )

    await _ttl_index(db, DRAFTS, "created_at", chat_ttl_seconds)  # drafts hold the reply text

    # agent_runs
    await db[AGENT_RUNS].create_index([("request_id", ASCENDING)], name="request_id")
    await db[AGENT_RUNS].create_index([("created_at", DESCENDING)], name="created")
    await db[AGENT_RUNS].create_index([("purpose", ASCENDING), ("created_at", DESCENDING)], name="purpose_time")
    await db[AGENT_RUNS].create_index([("status", ASCENDING), ("created_at", DESCENDING)], name="status_time")

    # vip_senders
    await db[VIP_SENDERS].create_index([("tenant_id", ASCENDING), ("match", ASCENDING), ("value", ASCENDING)],
                                       unique=True, name="tenant_match_value")
    await db[VIP_SENDERS].create_index([("active", ASCENDING)], name="active")

    # alerts (inbox watcher): one per email; metadata only, deleted with the same retention as email_index
    await db[ALERTS].create_index([("tenant_id", ASCENDING), ("graph_id", ASCENDING)], unique=True,
                                  name="tenant_graph_id_unique")
    await _ttl_index(db, ALERTS, "created_at", ttl_seconds)

    # watches ("tell me when X replies")
    await db[WATCHES].create_index([("active", ASCENDING), ("expires_at", ASCENDING)], name="active_expiry")

    # language lessons: one row per word of an account's own list; one row per word a contact has been taught
    await db[LESSON_WORDS].create_index([("tenant_id", ASCENDING), ("n", ASCENDING)], unique=True, name="tenant_n_unique")
    await db[LESSON_PROGRESS].create_index([("tenant_id", ASCENDING), ("contact_id", ASCENDING), ("n", ASCENDING)],
                                           unique=True, name="tenant_contact_n_unique")

    # email templates: one per name per account
    await db[EMAIL_TEMPLATES].create_index([("tenant_id", ASCENDING), ("key", ASCENDING)], unique=True,
                                           name="tenant_key_unique")

    # admin_audit (Phase 3)
    await db[ADMIN_AUDIT].create_index([("created_at", DESCENDING)], name="created")
    await db[ADMIN_AUDIT].create_index([("actor_email", ASCENDING), ("created_at", DESCENDING)], name="actor_time")

    # Uniqueness is per client now. Drop the single-bot indexes they replace (no-op once gone).
    for collection, old_name in OLD_SINGLE_TENANT_INDEXES:
        if old_name in await db[collection].index_information():
            await db[collection].drop_index(old_name)


OLD_SINGLE_TENANT_INDEXES = [
    (CONTACTS, "wa_id_unique"), (CONTACTS, "email_unique"), (EMAIL_INDEX, "graph_id_unique"),
    (VIP_SENDERS, "match_value"), (ALERTS, "graph_id_unique"),
]
