"""Ask the Phase 2 assistant a question from the shell, with the REAL mailbox and REAL Claude,
but WhatsApp sends are captured and printed instead of delivered. Costs real API money.

    .venv/bin/python scripts/try_assistant.py --yes "explain the high-severity alert in layman terms"
    .venv/bin/python scripts/try_assistant.py --yes --quote <wamid> "explain this"      # as a reply to our message

Prints every message the MD would have received, the tools used, and the cost.
The conversation history and the Claude calls are stored exactly as in production
(no wa_messages rows are written, because nothing was really sent).
"""

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from concierge.brain.assistant import answer  # noqa: E402
from concierge.platform.config import get_settings  # noqa: E402
from concierge.platform.db import AGENT_RUNS, CONTACTS, DRAFTS  # noqa: E402
from concierge.platform.logging_setup import new_request_id, set_request_id  # noqa: E402
from concierge.main import build_deps  # noqa: E402
from concierge.platform.timeutil import utc_now  # noqa: E402
from concierge.channels.whatsapp.parser import InboundMessage  # noqa: E402
from concierge.channels.whatsapp.sender import SendResult, WhatsAppSender  # noqa: E402


class CapturingSender(WhatsAppSender):
    """Keeps the payloads in memory. Writes no wa_messages rows and posts nothing to Meta,
    so the MD's real conversation history is untouched."""

    def __init__(self, db, settings, clock) -> None:
        super().__init__(db, None, settings, clock)
        self.sent: list[dict] = []

    async def _send(self, contact, kind, payload, record):
        self.sent.append(payload)
        return SendResult(ok=True, status="captured", wamid=f"wamid.CAPTURED{len(self.sent)}")


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("question")
    parser.add_argument("--yes", action="store_true", help="confirm you accept the API cost")
    parser.add_argument("--quote", help="wamid of one of our messages the question replies to")
    parser.add_argument("--client", help="which client's bot to ask (default: the only / first one)")
    args = parser.parse_args()
    if not args.yes:
        print("This calls the real Anthropic API and reads the real mailbox. Add --yes to run.")
        return 2

    settings = get_settings()
    if settings.use_fakes:
        print("USE_FAKES=true: nothing real to test here.")
        return 2
    deps = await build_deps(settings, args.client)
    settings = deps.settings  # this client's number, mailbox and overrides
    captured = CapturingSender(deps.db, settings, deps.clock)
    deps.sender = captured  # capture instead of deliver

    contact = await deps.db[CONTACTS].find_one({"roles": "md", "active": True})
    if contact is None:
        print("No active MD contact (scripts/seed_contacts.py add-md ...).")
        return 1
    contact["last_inbound_at"] = utc_now()  # pretend he just wrote, so the window gate passes

    request_id = new_request_id()
    set_request_id(request_id)
    message = InboundMessage(phone_number_id=settings.wa_phone_number_id, wamid=f"wamid.TRY-{request_id}",
                             wa_from=contact["wa_id"], timestamp=utc_now(), kind="text", text=args.question,
                             raw_type="text", context_wamid=args.quote)
    await answer(deps, contact, message)

    print("\n=== what the MD would receive ===")
    for p in captured.sent:
        if p["type"] == "text":
            print(p["text"]["body"])
        elif p["interactive"]["type"] == "button":
            titles = " | ".join(b["reply"]["title"] for b in p["interactive"]["action"]["buttons"])
            print(p["interactive"]["body"]["text"] + f"\n[{titles}]")
        else:
            print(p["interactive"]["body"]["text"] + "\n[" + p["interactive"]["action"]["parameters"]["display_text"] + "]")
        print("---")

    # A draft made by this dry run must never be released by a later real "SEND".
    discarded = await deps.db[DRAFTS].update_many({"request_id": request_id, "status": "pending"},
                                                  {"$set": {"status": "cancelled", "updated_at": utc_now()}})
    if discarded.modified_count:
        print(f"(discarded {discarded.modified_count} test draft; nothing can be sent from it)")

    runs = await deps.db[AGENT_RUNS].find({"request_id": request_id}).sort("created_at", 1).to_list(None)
    total = 0.0
    print("=== Claude calls ===")
    for r in runs:
        total += r.get("cost_usd") or 0
        tools = ", ".join(f"{c['name']}({c.get('result_summary', '')})" for c in r.get("tool_calls", []))
        print(f"{r['purpose']:10} {r['status']:8} {r['model']} in={r['usage'].get('input_tokens', 0)} "
              f"cached={r['usage'].get('cache_read_input_tokens', 0)} out={r['usage'].get('output_tokens', 0)} "
              f"full_body={r.get('sent_full_body')} ${r.get('cost_usd') or 0:.5f}  {tools}")
    print(f"total ${total:.5f} over {len(runs)} call(s)")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
