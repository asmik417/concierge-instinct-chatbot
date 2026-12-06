"""Manage the VIP list (senders that are always Important). Uses MONGODB_URI from .env.

    .venv/bin/python scripts/vip_import.py import vips.csv --dry-run   # check the file, change nothing
    .venv/bin/python scripts/vip_import.py import vips.csv             # add / update (re-activates)
    .venv/bin/python scripts/vip_import.py list
    .venv/bin/python scripts/vip_import.py disable bigbank.example           # stop treating it as VIP

CSV format (first line is the header):

    match,value,label
    email,chairman@example.com,Board: Chairman
    domain,bigbank.example,Bank: BigBank

match = "email" (that exact address) or "domain" (anyone @domain or @sub.domain).
Matching uses the address only, never the display name.
"""

import asyncio
import csv
import io
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from concierge.platform.db import VIP_SENDERS  # noqa: E402
from concierge.platform.timeutil import utc_now  # noqa: E402
from scripts._client import open_client, pop_client  # noqa: E402

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
DOMAIN_RE = re.compile(r"^(?!-)[a-z0-9-]+(\.[a-z0-9-]+)+$")


def parse_vip_csv(text: str) -> tuple[list[dict], list[str]]:
    """Returns (valid entries, error messages). Nothing is written here."""
    entries, errors, seen = [], [], set()
    reader = csv.DictReader(io.StringIO(text.lstrip("﻿")))  # tolerate Excel's BOM
    if reader.fieldnames is None or not {"match", "value"} <= {f.strip().lower() for f in reader.fieldnames}:
        return [], ["header must be: match,value,label"]
    for raw in reader:
        line_no = reader.line_num  # the real line in the file (blank lines are skipped by DictReader)
        row = {(k or "").strip().lower(): (v or "").strip() for k, v in raw.items()}
        match, value, label = row.get("match", "").lower(), row.get("value", "").lower(), row.get("label", "")
        if not match and not value:
            continue  # blank line
        if match == "email":
            if not EMAIL_RE.match(value):
                errors.append(f"line {line_no}: '{value}' is not an email address")
                continue
        elif match == "domain":
            value = value.lstrip("@")
            if not DOMAIN_RE.match(value):
                errors.append(f"line {line_no}: '{value}' is not a domain like example.com")
                continue
        else:
            errors.append(f"line {line_no}: match must be 'email' or 'domain', got '{match}'")
            continue
        if (match, value) in seen:
            errors.append(f"line {line_no}: duplicate {match} {value}")
            continue
        seen.add((match, value))
        entries.append({"match": match, "value": value, "label": label})
    return entries, errors


async def import_vips(db, entries: list[dict], added_by: str = "vip_import.py") -> int:
    now = utc_now()
    for e in entries:
        await db[VIP_SENDERS].update_one(
            {"match": e["match"], "value": e["value"]},
            {"$set": {"label": e["label"], "active": True, "updated_at": now},
             "$setOnInsert": {"added_by": added_by, "created_at": now}},
            upsert=True,
        )
    return len(entries)


async def disable_vip(db, value: str) -> int:
    result = await db[VIP_SENDERS].update_many({"value": value.strip().lower().lstrip("@")},
                                               {"$set": {"active": False, "updated_at": utc_now()}})
    return result.modified_count


async def main(argv: list[str]) -> int:
    if not argv or argv[0] not in {"import", "list", "disable"}:
        print(__doc__)
        return 1

    if argv[0] == "import":
        if len(argv) < 2:
            print(__doc__)
            return 1
        entries, errors = parse_vip_csv(Path(argv[1]).read_text(encoding="utf-8"))
        for err in errors:
            print("ERROR", err)
        for e in entries:
            print(f"  {e['match']:6} {e['value']:40} {e['label']}")
        if errors:
            print(f"{len(errors)} error(s): nothing imported. Fix the file and run again.")
            return 1
        if "--dry-run" in argv:
            print(f"dry run: {len(entries)} valid entries, nothing written")
            return 0

    argv, slug = pop_client(argv)
    db, settings, tenant = await open_client(slug, indexes=True)
    print(f"client: {tenant['slug']}")

    if argv[0] == "import":
        print(f"imported/updated {await import_vips(db, entries)} VIP entries")
    elif argv[0] == "list":
        async for v in db[VIP_SENDERS].find({}).sort([("match", 1), ("value", 1)]):
            print(f"{'ACTIVE  ' if v.get('active') else 'disabled'}  {v['match']:6} {v['value']:40} {v.get('label', '')}")
    elif argv[0] == "disable" and len(argv) == 2:
        print(f"disabled {await disable_vip(db, argv[1])} entr(ies)")
    else:
        print(__doc__)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1:])))
