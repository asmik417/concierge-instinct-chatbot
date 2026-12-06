"""Shared by the server scripts: open the database as ONE client sees it.

    --client <slug>     which client (bot) the script works on; see scripts/tenants.py list

Without --client the script uses the only client, and refuses to guess if there are several.
"""

from concierge.platform.config import Settings, get_settings
from concierge.platform.db import TENANTS, connect, ensure_indexes
from concierge.tenants.registry import find_tenant, tenant_settings
from concierge.tenants.scoped_db import ScopedDB


def pop_client(argv: list[str]) -> tuple[list[str], str | None]:
    """Remove '--client <slug>' from argv. Returns (remaining argv, slug or None)."""
    if "--client" not in argv:
        return argv, None
    i = argv.index("--client")
    if i + 1 >= len(argv):
        raise SystemExit("--client needs a name (scripts/tenants.py list)")
    return argv[:i] + argv[i + 2:], argv[i + 1]


async def open_client(slug: str | None, indexes: bool = False) -> tuple[ScopedDB, Settings, dict]:
    """-> (that client's database view, that client's settings, the tenant record)."""
    settings = get_settings()
    raw = connect(settings)
    if indexes:
        await ensure_indexes(raw, settings.retention_days, settings.chat_retention_days)
    tenant = await find_tenant(raw, slug)
    if tenant is None:
        names = [t["slug"] async for t in raw[TENANTS].find({}, {"slug": 1})]
        if slug:
            raise SystemExit(f"No client named '{slug}'. Clients: {', '.join(names) or '(none)'}")
        raise SystemExit("No clients yet: start the service once, or run scripts/tenants.py add." if not names
                         else f"Several clients exist; add --client <name>. Clients: {', '.join(names)}")
    return ScopedDB(raw, tenant["_id"]), tenant_settings(settings, tenant), tenant
