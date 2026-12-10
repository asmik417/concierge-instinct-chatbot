"""Email templates: text a person reuses, with blanks to fill in ("Dear {client name}, your policy {policy number} ...").

Collection `email_templates`, one row per template of one account:
    key      the name in lower case, one space between words: how a template is found
    name     the name as the person wrote it
    subject  may contain blanks
    body     may contain blanks
    shared   true = set for the whole company by an admin (scripts/tenants.py org-template-add). A person can
             use it but cannot change or delete it from the chat.

Saving, replacing and deleting are the person's acts, not the model's: the name must be in the person's own
recent words, and code (not the model) shows him the full saved text, or what was deleted. So text inside
an email cannot plant or swap a template unseen.

A template is only TEXT. It never holds recipients, and using one goes through the same draft, address
check and SEND as any other email (skills/email/drafts.py). A blank is {a few words} in braces; the
assistant fills the blanks from what the person says, and drafts.py refuses a draft that still has one.
"""

import re

from concierge.platform.db import EMAIL_TEMPLATES
from concierge.platform.deps import Deps
from concierge.platform.logging_setup import log_event
from concierge.skills.email.drafts import BLANK_RE, BODY_MAX_CHARS, SUBJECT_MAX_CHARS, named_by_him, own_words

NAME_MAX_CHARS = 40
MAX_TEMPLATES = 30  # a person's own templates per account (company templates do not count)


def template_key(name: str) -> str:
    """'  Renewal-Reminder template ' -> 'renewal reminder'."""
    words = re.findall(r"[a-z0-9]+", (name or "").lower())
    while len(words) > 1 and words[-1] in {"template", "templates"}:
        words.pop()
    return " ".join(words)


def blanks(template: dict) -> list[str]:
    found = BLANK_RE.findall(f"{template.get('subject', '')}\n{template.get('body', '')}")
    return list(dict.fromkeys(" ".join(b.split()) for b in found))


def check_text(name: str, subject: str, body: str) -> tuple[str, str, str, str | None]:
    """(name, subject, body, None) cleaned, or (.., .., .., why it was refused)."""
    name, subject, body = " ".join((name or "").split()), " ".join((subject or "").split()), (body or "").strip()
    if not template_key(name):
        return name, subject, body, "Give the template a short name, e.g. 'renewal reminder'."
    if len(name) > NAME_MAX_CHARS:
        return name, subject, body, f"The name is too long (max {NAME_MAX_CHARS} characters)."
    if not subject or len(subject) > SUBJECT_MAX_CHARS:
        return name, subject, body, f"A template needs a subject of at most {SUBJECT_MAX_CHARS} characters."
    if not body or len(body) > BODY_MAX_CHARS:
        return name, subject, body, f"A template needs a text of at most {BODY_MAX_CHARS} characters."
    return name, subject, body, None


async def save(deps: Deps, contact: dict, name: str, subject: str, body: str) -> tuple[bool, str]:
    name, subject, body, problem = check_text(name, subject, body)
    if problem:
        return False, problem
    key = template_key(name)
    if not named_by_him(await own_words(deps, contact), key):
        return False, ("No template was saved: the MD did not say this name himself. Ask him what to call it, "
                       "and save only when he asks.")
    existing = await deps.db[EMAIL_TEMPLATES].find_one({"key": key})
    if existing and existing.get("shared"):
        return False, (f"'{existing['name']}' is a company template and cannot be changed from the chat. "
                       "Save it under another name.")
    if not existing and await deps.db[EMAIL_TEMPLATES].count_documents({"shared": {"$ne": True}}) >= MAX_TEMPLATES:
        return False, f"He already has {MAX_TEMPLATES} templates. Ask him which one to delete first."
    now = deps.clock()
    await deps.db[EMAIL_TEMPLATES].update_one(
        {"key": key},
        {"$set": {"name": name, "subject": subject, "body": body, "shared": False, "updated_at": now},
         "$setOnInsert": {"created_by": contact["_id"], "created_at": now}},
        upsert=True)
    log_event("template_saved", replaced=bool(existing), blanks=len(blanks({"subject": subject, "body": body})))
    found = blanks({"subject": subject, "body": body})
    head = f"♻️ *Template REPLACED: {name}*" if existing else f"💾 *Template saved: {name}*"
    card = (f"{head}\n*Subject:* {subject}\n\n{body}\n\n" +
            ("Blanks: " + ", ".join("{" + b + "}" for b in found) if found else "No blanks.") +
            f"\nTo remove it, say: delete the {name} template")
    shown = await deps.sender.send_text(contact, card)  # he sees exactly what was stored, from code
    if not shown.ok:
        if existing:
            await deps.db[EMAIL_TEMPLATES].update_one({"key": key}, {"$set": {k: existing[k] for k in ("name", "subject", "body")}})
        else:
            await deps.db[EMAIL_TEMPLATES].delete_many({"key": key, "shared": {"$ne": True}})
        return False, "The template could not be shown to the MD, so it was not saved."
    return True, (("Replaced" if existing else "Saved") + f" the template '{name}'. He has been shown its full text; "
                  "do not repeat it.")


async def list_all(deps: Deps) -> list[dict]:
    return await deps.db[EMAIL_TEMPLATES].find({}).sort("key", 1).to_list(None)


async def find(deps: Deps, name: str) -> tuple[dict | None, list[dict]]:
    """(the template, []) when the name fits exactly one; (None, the candidates) when it fits none or several."""
    key = template_key(name)
    if not key:
        return None, []
    exact = await deps.db[EMAIL_TEMPLATES].find_one({"key": key})
    if exact:
        return exact, []
    words = set(key.split()) - {"the", "my", "our", "a", "an", "email", "mail"} or set(key.split())
    close = [t for t in await list_all(deps) if words <= set(t["key"].split())]
    return (close[0], []) if len(close) == 1 else (None, close)


async def delete(deps: Deps, contact: dict, name: str) -> tuple[bool, str]:
    if not named_by_him(await own_words(deps, contact), template_key(name)):
        return False, "Nothing was deleted: the MD did not name this template himself. Ask him which one."
    template, close = await find(deps, name)
    if template is None:
        if close:
            return False, "Several templates fit: " + ", ".join(t["name"] for t in close) + ". Ask him which one."
        return False, f"There is no template called '{name[:NAME_MAX_CHARS]}'."
    if template.get("shared"):
        return False, f"'{template['name']}' is a company template and cannot be deleted from the chat."
    await deps.db[EMAIL_TEMPLATES].delete_many({"key": template["key"], "shared": {"$ne": True}})
    log_event("template_deleted")
    await deps.sender.send_text(contact, f"🗑️ *Template deleted: {template['name']}*\n*Subject:* {template['subject']}")
    return True, f"Deleted the template '{template['name']}'. He has been told; say nothing more."
