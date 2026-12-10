"""Give an account its own word list for the language lessons (instead of the built-in 500). Run on the server.

    .venv/bin/python scripts/load_words.py words.csv --dry-run --client <slug>   # check the file, change nothing
    .venv/bin/python scripts/load_words.py words.csv --client <slug>             # install it
    .venv/bin/python scripts/load_words.py --builtin --client <slug>             # go back to the built-in list
    .venv/bin/python scripts/load_words.py --show --client <slug>                # which list is in use, and progress

The file: one word or phrase per line, in the order to teach them. A CSV may have a second column with the
translation to teach (the bot then uses exactly that) and a third with a theme; a first line "english,..." is
skipped. Lines starting with # are ignored.

Installing a list restarts everyone's lesson progress on that account, because the word numbers change.
"""

import asyncio
import csv
import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from concierge.platform.db import CONTACTS, LESSON_PROGRESS, LESSON_WORDS  # noqa: E402
from concierge.platform.deps import Deps  # noqa: E402
from concierge.platform.timeutil import utc_now  # noqa: E402
from concierge.skills.language import lessons  # noqa: E402
from scripts._client import open_client, pop_client  # noqa: E402

MAX_WORDS = 2000
MAX_CHARS = 120


def parse_words(text: str) -> tuple[list[dict], list[str]]:
    """-> (rows, errors). Nothing is written here."""
    rows, errors, seen = [], [], set()
    for line_no, cells in enumerate(csv.reader(io.StringIO(text.lstrip("﻿"))), 1):
        cells = [c.strip() for c in cells]
        if not cells or not cells[0] or cells[0].startswith("#"):
            continue
        if line_no == 1 and cells[0].lower() in {"english", "word", "words"}:
            continue
        english = cells[0]
        if len(english) > MAX_CHARS or any(len(c) > MAX_CHARS for c in cells[1:3]):
            errors.append(f"line {line_no}: longer than {MAX_CHARS} characters")
            continue
        if english.lower() in seen:
            errors.append(f"line {line_no}: '{english}' is in the list twice")
            continue
        seen.add(english.lower())
        rows.append({"english": english, "translation": cells[1] if len(cells) > 1 else "",
                     "theme": cells[2] if len(cells) > 2 else ""})
    if len(rows) > MAX_WORDS:
        errors.append(f"{len(rows)} words: at most {MAX_WORDS}")
    return rows, errors


async def main(argv: list[str]) -> int:
    argv, slug = pop_client(argv)
    flags = {a for a in argv if a.startswith("--")}
    files = [a for a in argv if not a.startswith("--")]
    db, settings, tenant = await open_client(slug)
    deps = Deps(settings=settings, db=db, sender=None, clock=utc_now)

    if "--show" in flags:
        own = await db[LESSON_WORDS].count_documents({})
        print(f"{tenant['slug']}: {'own list, ' + str(own) + ' words' if own else 'built-in list, ' + str(len(lessons.builtin_words())) + ' words'}")
        async for contact in db[CONTACTS].find({"roles": "md"}):
            learned = await db[LESSON_PROGRESS].count_documents({"contact_id": contact["_id"]})
            print(f"  {contact.get('name')}: {learned} words taught")
        return 0
    if "--builtin" in flags:
        await lessons.replace_word_list(deps, [])
        print(f"OK    {tenant['slug']} uses the built-in list again; lesson progress restarted")
        return 0
    if len(files) != 1:
        print(__doc__)
        return 2
    rows, errors = parse_words(Path(files[0]).read_text(encoding="utf-8"))
    for e in errors:
        print(f"FAIL  {e}")
    if errors or not rows:
        print("Nothing changed." if errors else "FAIL  the file has no words")
        return 1
    with_translation = sum(1 for r in rows if r["translation"])
    print(f"OK    {len(rows)} words ({with_translation} with their own translation). First: {rows[0]['english']}; last: {rows[-1]['english']}")
    if "--dry-run" in flags:
        print("Dry run: nothing changed.")
        return 0
    await lessons.replace_word_list(deps, rows)
    print(f"DONE  {tenant['slug']} now learns from this list; lesson progress restarted")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
