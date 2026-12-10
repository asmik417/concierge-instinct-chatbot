"""Language lessons: a few new words a day from a list of 500, and revision of the ones already taught.

The list is English only (or English + the translation, if the person supplied their own). The assistant
translates and explains at lesson time; this file only decides WHICH words, so the order and the progress
are code, not the model's memory.

  word list   the account's own rows in `lesson_words` if any (scripts/load_words.py), otherwise the
              built-in words_en.txt: 500 everyday, travel and business words in teaching order
  progress    one row in `lesson_progress` per word a contact has been taught. Progress is per contact,
              so two people on one account each have their own place in the list.

A "lesson" is the next N untaught words. Asking again on the same day (in the account's timezone) gives
the same words back, unless more are asked for.
"""

from functools import lru_cache
from pathlib import Path

from concierge.platform.db import LESSON_PROGRESS, LESSON_WORDS
from concierge.platform.deps import Deps
from concierge.platform.timeutil import to_local

WORDS_FILE = Path(__file__).with_name("words_en.txt")
MAX_WORDS_PER_CALL = 20


@lru_cache
def builtin_words() -> tuple[dict, ...]:
    words, theme = [], ""
    for line in WORDS_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("#"):
            theme = line.lstrip("# ").strip()
        elif line:
            words.append({"n": len(words) + 1, "english": line, "theme": theme})
    return tuple(words)


async def word_list(deps: Deps) -> list[dict]:
    """The account's own list if it has one, else the built-in one. Sorted by n."""
    own = await deps.db[LESSON_WORDS].find({}).sort("n", 1).to_list(None)
    if own:
        return [{"n": w["n"], "english": w["english"], "theme": w.get("theme") or "",
                 **({"translation": w["translation"]} if w.get("translation") else {})} for w in own]
    return [dict(w) for w in builtin_words()]


def _count(deps: Deps, count: int) -> int:
    wanted = count if isinstance(count, int) and count > 0 else deps.settings.lesson_words_per_day
    return max(1, min(MAX_WORDS_PER_CALL, wanted))


def _today(deps: Deps) -> str:
    return to_local(deps.clock(), deps.settings.timezone).date().isoformat()


async def _taught(deps: Deps, contact: dict) -> list[dict]:
    return await deps.db[LESSON_PROGRESS].find({"contact_id": contact["_id"]}).sort("n", 1).to_list(None)


async def lesson(deps: Deps, contact: dict, count: int = 0, more: bool = False) -> dict:
    """Today's words. -> {"words": [...], "repeat": bool, "learned": int, "total": int, "finished": bool}"""
    words = await word_list(deps)
    by_n = {w["n"]: w for w in words}
    taught = [t for t in await _taught(deps, contact) if t["n"] in by_n]
    today = _today(deps)
    todays = [by_n[t["n"]] for t in taught if t.get("taught_on") == today]
    if todays and not more:
        return {"words": todays, "repeat": True, "learned": len(taught), "total": len(words), "finished": False}
    done = {t["n"] for t in taught}
    fresh = [w for w in words if w["n"] not in done][:_count(deps, count)]
    if fresh:
        now = deps.clock()
        await deps.db[LESSON_PROGRESS].insert_many([
            {"contact_id": contact["_id"], "n": w["n"], "english": w["english"], "taught_at": now, "taught_on": today,
             "revised_at": None} for w in fresh])
    return {"words": fresh, "repeat": False, "learned": len(taught) + len(fresh), "total": len(words),
            "finished": not fresh}


async def revision(deps: Deps, contact: dict, count: int = 0) -> dict:
    """Words already taught, the ones revised longest ago first. -> {"words": [...], "learned": int, "total": int}"""
    words = await word_list(deps)
    by_n = {w["n"]: w for w in words}
    taught = [t for t in await _taught(deps, contact) if t["n"] in by_n]
    oldest_first = sorted(taught, key=lambda t: (t.get("revised_at") is not None, t.get("revised_at") or t["taught_at"], t["n"]))
    picked = oldest_first[:_count(deps, count)]
    if picked:
        await deps.db[LESSON_PROGRESS].update_many(
            {"contact_id": contact["_id"], "n": {"$in": [t["n"] for t in picked]}}, {"$set": {"revised_at": deps.clock()}})
    return {"words": [by_n[t["n"]] for t in picked], "learned": len(taught), "total": len(words)}


async def progress(deps: Deps, contact: dict) -> dict:
    words = await word_list(deps)
    by_n = {w["n"] for w in words}
    taught = [t for t in await _taught(deps, contact) if t["n"] in by_n]
    days = sorted({t.get("taught_on") for t in taught if t.get("taught_on")})
    return {"learned": len(taught), "total": len(words), "lesson_days": len(days),
            "last_lesson_on": days[-1] if days else None, "words_per_lesson": deps.settings.lesson_words_per_day}


async def replace_word_list(deps: Deps, rows: list[dict]) -> int:
    """Install an account's own list (scripts/load_words.py). Everyone's progress on that account starts again."""
    await deps.db[LESSON_WORDS].delete_many({})
    await deps.db[LESSON_PROGRESS].delete_many({})
    now = deps.clock()
    docs = [{"n": i, "english": r["english"], "translation": r.get("translation") or "", "theme": r.get("theme") or "",
             "created_at": now} for i, r in enumerate(rows, 1)]
    if docs:
        await deps.db[LESSON_WORDS].insert_many(docs)
    return len(docs)
