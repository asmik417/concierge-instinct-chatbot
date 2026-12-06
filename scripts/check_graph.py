"""Check Microsoft Graph access: the MD's mailbox must work, any other mailbox must be refused.

    .venv/bin/python scripts/check_graph.py --other someone.else@example.com

Uses MS_TENANT_ID, MAIL_CLIENT_ID, MAIL_CLIENT_SECRET, MD_MAILBOX from .env.
Read-only: lists a few Inbox subjects. Never prints email bodies or previews.
Exit code 0 = all checks passed, 1 = something is wrong (the output says what).

Run it after the Exchange role assignment (the Microsoft setup guide step 2).
It can take 1-2 hours after that for the scope to apply.
"""

import argparse
import asyncio
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from concierge.platform.config import get_settings  # noqa: E402
from concierge.connectors.mail.outlook_auth import GraphAuthError, GraphTokenProvider  # noqa: E402
from concierge.connectors.mail.outlook import GraphMailbox, MailboxError  # noqa: E402
from concierge.platform.timeutil import format_local, utc_now  # noqa: E402


def judge_md_mailbox(error: MailboxError | None, count: int) -> tuple[bool, str]:
    if error is None:
        return True, f"PASS  MD mailbox readable ({count} recent Inbox emails listed)"
    if error.http_status == 403:
        return False, ("FAIL  MD mailbox refused (403). The Exchange role assignment is missing, "
                       "not applied yet (wait 1-2 h), or MD_MAILBOX doesn't match the scope filter.")
    return False, f"FAIL  MD mailbox: {error}"


def judge_other_mailbox(error: MailboxError | None) -> tuple[bool, str]:
    if error is not None and error.http_status == 403:
        return True, "PASS  other mailbox refused (403), so access is limited to the MD's mailbox"
    if error is None:
        return False, ("FAIL  other mailbox was READABLE. The app has tenant-wide access: remove any Mail.Read "
                       "application permission granted in Entra (see the Microsoft setup guide).")
    return False, f"FAIL  other mailbox: unexpected error ({error}); expected a 403"


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--other", help="a different real mailbox in the tenant; must be refused")
    args = parser.parse_args()

    settings = get_settings()
    tokens = GraphTokenProvider(settings)
    ok = True

    try:
        await tokens.get_token()
        print("PASS  got an app-only token from Entra")
    except GraphAuthError as exc:
        print(f"FAIL  token: {exc} (check MS_TENANT_ID / MAIL_CLIENT_ID / MAIL_CLIENT_SECRET)")
        return 1

    now = utc_now()
    md_box = GraphMailbox(tokens, settings.md_mailbox)
    error, emails = None, []
    try:
        emails = await md_box.list_messages(now - timedelta(days=7), now, limit=5)
    except MailboxError as exc:
        error = exc
    passed, message = judge_md_mailbox(error, len(emails))
    ok &= passed
    print(message)
    for e in emails:
        print(f"      {format_local(e.received_at, settings.timezone)}  {e.from_address:35.35}  {e.subject[:60]}")

    if args.other:
        other_error = None
        try:
            await GraphMailbox(tokens, args.other).list_messages(now - timedelta(days=1), now, limit=1)
        except MailboxError as exc:
            other_error = exc
        passed, message = judge_other_mailbox(other_error)
        ok &= passed
        print(message)
    else:
        print("SKIP  other-mailbox check (pass --other someone.else@example.com). Do run it once.")

    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
