"""Short, stable handles for emails ("e3f9a2b1") used in the Phase 2 assistant.

Graph ids are ~150 characters; the assistant would waste tokens and mis-copy them.
A ref is the first 8 hex characters of sha1(graph_id): deterministic, so the same
email always gets the same ref, in every process and every conversation.

Resolution order (tools.py): the in-process map deps.email_refs (filled whenever an
email passes through a digest or a tool), then email_index (which stores the ref).
"""

import hashlib


def email_ref(graph_id: str) -> str:
    return hashlib.sha1(graph_id.encode()).hexdigest()[:8]


def remember(deps, emails) -> None:
    """Record ref -> graph_id for every EmailMeta given."""
    for e in emails:
        deps.email_refs[email_ref(e.graph_id)] = e.graph_id


async def backfill_refs(db) -> int:
    """Give email_index rows written before Phase 2 their ref (one-time, runs at startup, cheap)."""
    from concierge.platform.db import EMAIL_INDEX  # local import: db.py must not depend on services

    count = 0
    async for doc in db[EMAIL_INDEX].find({"ref": {"$exists": False}}, {"graph_id": 1}):
        await db[EMAIL_INDEX].update_one({"_id": doc["_id"]}, {"$set": {"ref": email_ref(doc["graph_id"])}})
        count += 1
    return count
