"""Phase 2: the assistant (tool-use loop) with a scripted fake Anthropic SDK, the fake
mailbox and the fake WhatsApp client. No network.

Fixture inbox: tests/fixtures/emails.json (E01 = BigBank loan letter, VIP; E09 = injection email
whose subject contains '</emails>'; E04 = 'Call next week?' from partnerco).
"""

import json
import re
from datetime import timedelta
from types import SimpleNamespace

import anthropic
import httpx
import pytest

from concierge.brain import assistant
from concierge.brain.claude import ClaudeClient
from concierge.skills.email.tools import ToolSession, run_tool
from concierge.platform.db import AGENT_RUNS, CONTACTS, EMAIL_INDEX, WA_MESSAGES
from concierge.orchestrator.router import is_digest_request
from concierge.skills.email.refs import email_ref
from concierge.channels.whatsapp.parser import InboundMessage, parse_webhook
from tests.conftest import MD_WA_ID, OUR_PHONE_ID, text_message_body

E01, E04, E09 = "AAMk-E01", "AAMk-E04", "AAMk-E09"
USAGE = {"input_tokens": 1500, "output_tokens": 200, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 1000}


# ---------- fakes ----------

class FakeMessages:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.queue: list = []  # responses or exceptions, consumed in order

    async def create(self, **kwargs):
        self.requests.append(kwargs)
        item = self.queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeSDK:
    def __init__(self) -> None:
        self.messages = FakeMessages()


def text_response(text: str, stop_reason: str = "end_turn"):
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason=stop_reason,
                           stop_details=None, usage=SimpleNamespace(**USAGE))


def tool_response(*calls: tuple[str, dict], text: str = ""):
    blocks = []
    if text:
        blocks.append(SimpleNamespace(type="text", text=text))
    for i, (name, args) in enumerate(calls, 1):
        blocks.append(SimpleNamespace(type="tool_use", id=f"toolu_{i}", name=name, input=args))
    return SimpleNamespace(content=blocks, stop_reason="tool_use", stop_details=None, usage=SimpleNamespace(**USAGE))


def refusal_response():
    return SimpleNamespace(content=[], stop_reason="refusal", stop_details=SimpleNamespace(category="cyber"),
                           usage=SimpleNamespace(**USAGE))


@pytest.fixture
def sdk():
    return FakeSDK()


@pytest.fixture
def chat_deps(deps, sdk):
    """deps with a real ClaudeClient over the fake SDK, as production wires it."""
    deps.claude = ClaudeClient(deps.settings, deps.db, deps.clock, sdk_client=sdk)
    return deps


async def open_window(fake_db, md_contact, clock):
    md_contact["last_inbound_at"] = clock() - timedelta(minutes=1)
    await fake_db[CONTACTS].update_one({"_id": md_contact["_id"]}, {"$set": {"last_inbound_at": md_contact["last_inbound_at"]}})


def inbound(text: str, wamid: str = "wamid.Q1", context_wamid: str | None = None) -> InboundMessage:
    return InboundMessage(phone_number_id=OUR_PHONE_ID, wamid=wamid, wa_from=MD_WA_ID, timestamp=None,
                          kind="text", text=text, raw_type="text", context_wamid=context_wamid)


def sent_texts(wa_client) -> list[str]:
    return [p["text"]["body"] for p in wa_client.sent if p["type"] == "text"]


def payload(content: str) -> dict:
    """The JSON inside the <email_data> block of a tool result."""
    return json.loads(re.search(r"<email_data>\n(.*)\n</email_data>", content, re.S).group(1))


def inner(content: str) -> str:
    return re.search(r"<email_data>\n(.*)\n</email_data>", content, re.S).group(1)


def tool_results(request: dict) -> list[dict]:
    return [b for b in request["messages"][-1]["content"] if isinstance(b, dict) and b.get("type") == "tool_result"]


# ---------- routing ----------

@pytest.mark.parametrize("text,expected", [
    ("what should I read today?", True),
    ("emails from last 3 days", True),
    ("yesterday", True),
    ("since monday", True),
    ("Anything important?", True),
    ("check my inbox", True),
    ("Can you explain me in layman terms what are these alerts?", False),
    ("summarise the email from BigBank", False),
    ("who is waiting for my reply?", False),
    ("explain the emails from yesterday", False),
    ("what did Kumar say about the loan?", False),
    ("", False),
])
def test_digest_vs_assistant_routing(text, expected):
    assert is_digest_request(text) is expected


# ---------- parser + webhook: the quoted message ----------

def test_parser_keeps_quoted_message_id():
    items = parse_webhook(text_message_body("explain this", context_wamid="wamid.CARD1"))
    assert items[0].context_wamid == "wamid.CARD1"
    assert parse_webhook(text_message_body("hi"))[0].context_wamid is None


async def test_webhook_stores_context_and_routes_to_assistant(signed_post, chat_deps, sdk, wa_client, fake_db, md_contact):
    sdk.messages.queue = [text_response("It is an alert.")]
    r = await signed_post(text_message_body("explain this", context_wamid="wamid.NOPE"))
    assert r.status_code == 200
    row = await fake_db[WA_MESSAGES].find_one({"direction": "in"})
    assert row["context_wamid"] == "wamid.NOPE"
    assert sent_texts(wa_client) == ["It is an alert."]


# ---------- the loop ----------

async def test_quoted_card_then_read_email_then_answer(chat_deps, sdk, wa_client, fake_db, md_contact, clock):
    await open_window(fake_db, md_contact, clock)
    # one of our earlier cards about E01, as sender.py stores it
    await fake_db[WA_MESSAGES].insert_one({
        "wamid": "wamid.CARD1", "direction": "out", "contact_id": md_contact["_id"], "kind": "interactive_cta",
        "text": "*Loan sanction letter - Term Loan III*\nFrom: A. Kumar (BigBank)", "status": "delivered",
        "cta": {"display_text": "Open in Outlook", "email_graph_id": E01}, "created_at": clock() - timedelta(minutes=5),
    })
    ref = email_ref(E01)
    sdk.messages.queue = [
        tool_response(("read_email", {"ref": ref})),
        text_response("**From A. Kumar at BigBank:** the bank has sanctioned Term Loan III.\n- Sign by Friday"),
    ]

    await assistant.answer(chat_deps, md_contact, inbound("explain this in simple words", context_wamid="wamid.CARD1"))

    # request 1: the quoted card and its ref reached Claude; tools + cached system prompt are set
    first = sdk.messages.requests[0]
    assert first["model"] == "claude-sonnet-5-5" and first["output_config"] == {"effort": "medium"}
    assert first["system"][0]["cache_control"] == {"type": "ephemeral"}
    # WATCHES_ENABLED is off by default: the watch tools are withheld (billing pending)
    assert [t["name"] for t in first["tools"]] == ["get_digest", "list_emails", "find_emails", "read_email", "send_email_cards", "draft_reply"]
    assert all(t["strict"] for t in first["tools"])
    user = first["messages"][0]["content"]  # (the same list object grows as the loop runs)
    assert f'ref="{ref}"' in user and "MD says: explain this in simple words" in user

    # request 2: the tool result carries the body of E01 only, escaped inside <email_data>
    results = tool_results(sdk.messages.requests[1])
    assert len(results) == 1 and results[0]["tool_use_id"] == "toolu_1" and results[0]["is_error"] is False
    assert "PREVIEW-E01" in results[0]["content"] and "<email_data>" in results[0]["content"]
    assert chat_deps.mailbox.calls[-1] == ("get_message_body", E01)

    # the answer went out, converted to WhatsApp formatting
    assert sent_texts(wa_client) == ["*From A. Kumar at BigBank:* the bank has sanctioned Term Loan III.\n• Sign by Friday"]

    # agent_runs: two rows, the first carries the tool call, the second says a full body was sent
    runs = await fake_db[AGENT_RUNS].find({"purpose": "assistant"}).sort("created_at", 1).to_list(None)
    assert len(runs) == 2
    assert runs[0]["tool_calls"] == [{"name": "read_email", "input": {"ref": ref}, "ok": True,
                                     "result_summary": runs[0]["tool_calls"][0]["result_summary"]}]
    assert runs[0]["sent_full_body"] is False and runs[0]["email_graph_ids"] == []
    assert runs[1]["sent_full_body"] is True and runs[1]["email_graph_ids"] == [E01]
    assert runs[1]["cost_usd"] > 0 and runs[1]["model"] == "claude-sonnet-5-5"


async def test_history_is_passed_as_turns_and_starts_with_the_md(chat_deps, sdk, wa_client, fake_db, md_contact, clock):
    await open_window(fake_db, md_contact, clock)
    t0 = clock() - timedelta(minutes=10)
    rows = [
        ("out", "pong", t0),  # before the MD's first message in the window: dropped
        ("in", "what should I read today?", t0 + timedelta(minutes=1)),
        ("out", "*Last 24 hours*: 13 emails", t0 + timedelta(minutes=2)),
        ("out", "*Loan sanction letter*\nFrom: BigBank", t0 + timedelta(minutes=2, seconds=1)),
        ("in", "which ones are urgent?", t0 + timedelta(minutes=3)),
        ("out", "The loan letter.", t0 + timedelta(minutes=4)),
    ]
    for i, (direction, text, at) in enumerate(rows):
        await fake_db[WA_MESSAGES].insert_one({"wamid": f"wamid.H{i}", "direction": direction, "text": text,
                                               "contact_id": md_contact["_id"], "status": "delivered",
                                               "created_at": at})
    await fake_db[WA_MESSAGES].insert_one({"wamid": "wamid.OLD", "direction": "in", "text": "ancient question",
                                           "contact_id": md_contact["_id"], "status": "received",
                                           "created_at": clock() - timedelta(hours=30)})
    sdk.messages.queue = [text_response("Yes.")]

    await assistant.answer(chat_deps, md_contact, inbound("and the medium ones?"))

    msgs = sdk.messages.requests[0]["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant", "user", "assistant", "user"]
    assert msgs[0]["content"] == "what should I read today?"
    assert msgs[1]["content"] == "*Last 24 hours*: 13 emails\n\n*Loan sanction letter*\nFrom: BigBank"
    assert msgs[-1]["content"].endswith("MD says: and the medium ones?")
    assert "ancient" not in json.dumps(msgs) and "pong" not in json.dumps(msgs)


async def test_refusal_timeout_and_error_give_short_replies(chat_deps, sdk, wa_client, fake_db, md_contact, clock):
    await open_window(fake_db, md_contact, clock)
    sdk.messages.queue = [refusal_response()]
    await assistant.answer(chat_deps, md_contact, inbound("x", wamid="w1"))
    sdk.messages.queue = [anthropic.APITimeoutError(request=httpx.Request("POST", "https://api"))]
    await assistant.answer(chat_deps, md_contact, inbound("x", wamid="w2"))
    sdk.messages.queue = [anthropic.APIConnectionError(request=httpx.Request("POST", "https://api"))]
    await assistant.answer(chat_deps, md_contact, inbound("x", wamid="w3"))
    assert sent_texts(wa_client) == [assistant.DECLINED, assistant.SLOW, assistant.SORRY]
    statuses = [r["status"] async for r in fake_db[AGENT_RUNS].find({}).sort("created_at", 1)]
    assert statuses == ["refusal", "timeout", "error"]


async def test_tool_round_limit_stops_the_loop(chat_deps, sdk, wa_client, fake_db, md_contact, clock):
    await open_window(fake_db, md_contact, clock)
    sdk.messages.queue = [tool_response(("find_emails", {"query": "kumar", "days": 7}))
                          for _ in range(assistant.MAX_ROUNDS + 1)]
    await assistant.answer(chat_deps, md_contact, inbound("loop"))
    assert len(sdk.messages.requests) == assistant.MAX_ROUNDS + 1
    assert sent_texts(wa_client) == []  # nothing useful came back; tools made no sends either


async def test_assistant_off_without_claude_client(deps, wa_client, fake_db, md_contact, clock):
    await open_window(fake_db, md_contact, clock)
    assert deps.claude is None
    await assistant.answer(deps, md_contact, inbound("explain"))
    assert sent_texts(wa_client) == [assistant.UNAVAILABLE]


# ---------- the tools ----------

async def test_find_emails_filters_sender_and_subject(deps, md_contact, clock):
    out = await run_tool(deps, md_contact, ToolSession(), "find_emails", {"query": "bigbank loan", "days": 3})
    data = payload(out.content)
    assert out.ok and data["matching"] == 1 and data["emails"][0]["ref"] == email_ref(E01)
    assert data["emails"][0]["from_address"] == "a.kumar@bigbank.example" and "body" not in data["emails"][0]
    assert out.graph_ids == [E01] and out.sent_full_body is False
    assert deps.email_refs[email_ref(E01)] == E01


async def test_list_emails_needs_reply(deps, md_contact, clock, vips):
    out = await run_tool(deps, md_contact, ToolSession(), "list_emails", {"range": "last 24 hours", "category": "needs_reply"})
    data = payload(out.content)
    assert out.ok and data["matching"] == 2 and data["total_in_range"] == 13
    assert {e["category"] for e in data["emails"]} == {"needs_reply"}
    assert await deps.db[EMAIL_INDEX].count_documents({"ref": email_ref(E04)}) == 1  # indexed with its ref


async def test_read_email_escapes_injection_and_caps_body(deps, md_contact, clock):
    bad = await run_tool(deps, md_contact, ToolSession(), "read_email", {"ref": "nope"})
    assert not bad.ok and "No email" in bad.content

    session = ToolSession()
    await run_tool(deps, md_contact, session, "find_emails", {"query": "admin mode", "days": 3})
    out = await run_tool(deps, md_contact, session, "read_email", {"ref": email_ref(E09)})
    assert out.ok and out.sent_full_body and out.graph_ids == [E09]
    body = inner(out.content)
    assert "</emails>" not in body and "\\u003c/emails\\u003e" in body  # the subject can't close a tag
    assert "PREVIEW-E09" in body

    deps.mailbox.items[0]["body_text"] = "x" * 20000
    long = await run_tool(deps, md_contact, session, "read_email", {"ref": email_ref(deps.mailbox.items[0]["id"])})
    data = payload(long.content)
    assert data["body_truncated"] is True and len(data["body"]) == 12000


async def test_send_email_cards_and_get_digest(deps, wa_client, fake_db, md_contact, clock, vips):
    await open_window(fake_db, md_contact, clock)
    session = ToolSession()
    await run_tool(deps, md_contact, session, "list_emails", {"range": "", "category": "needs_reply"})
    out = await run_tool(deps, md_contact, session, "send_email_cards", {"refs": [email_ref(E04), "bad"]})
    assert out.ok and "Sent 1 card" in out.content and "Unknown refs: bad" in out.content
    cards = [p for p in wa_client.sent if p["type"] == "interactive"]
    assert len(cards) == 1 and "Call next week?" in cards[0]["interactive"]["body"]["text"]

    out = await run_tool(deps, md_contact, session, "get_digest", {"range": "last 24 hours"})
    data = payload(out.content)
    assert out.ok and data["total"] == 13 and data["counts"]["important"] == 4 and len(data["important"]) == 4
    assert "ALREADY sent" in data["note"]
    assert wa_client.sent[1]["text"]["body"].startswith("*Last 24 hours*: 13 emails")


# ---------- formatting ----------

def test_split_message_respects_paragraphs():
    text = "\n\n".join(["para " + str(i) + " " + "x" * 100 for i in range(50)])
    parts = assistant.split_message(text, limit=500)
    assert all(len(p) <= 500 for p in parts) and "".join(parts).count("para") == 50
    assert assistant.split_message("short") == ["short"]


def test_to_whatsapp_formatting():
    assert assistant.to_whatsapp("## Title\n**bold** and `code`\n- a\n* b") == "Title\n*bold* and code\n• a\n• b"


async def test_history_cards_register_refs_and_startup_backfills_old_rows(chat_deps, sdk, fake_db, md_contact, clock):
    from concierge.skills.email.refs import backfill_refs
    await open_window(fake_db, md_contact, clock)
    await fake_db[WA_MESSAGES].insert_one({
        "wamid": "wamid.OLDCARD", "direction": "out", "contact_id": md_contact["_id"], "kind": "interactive_cta",
        "text": "*Call next week?*", "status": "delivered", "cta": {"email_graph_id": E04},
        "created_at": clock() - timedelta(minutes=5),
    })
    await fake_db[EMAIL_INDEX].insert_one({"graph_id": E09, "subject": "old row", "received_at": clock()})
    sdk.messages.queue = [text_response("ok")]
    await assistant.answer(chat_deps, md_contact, inbound("hi there"))
    assert chat_deps.email_refs[email_ref(E04)] == E04
    assert await backfill_refs(fake_db) == 1
    assert (await fake_db[EMAIL_INDEX].find_one({"graph_id": E09}))["ref"] == email_ref(E09)
    assert await backfill_refs(fake_db) == 0


async def test_watch_tools_only_when_enabled(chat_deps, sdk, wa_client, fake_db, md_contact, clock):
    from concierge.brain.prompts import ASSISTANT_SYSTEM
    await open_window(fake_db, md_contact, clock)
    chat_deps.settings.watches_enabled = True
    sdk.messages.queue = [text_response("ok")]
    await assistant.answer(chat_deps, md_contact, inbound("tell me when Kumar replies"))
    names = [t["name"] for t in sdk.messages.requests[0]["tools"]]
    assert {"watch_for_email", "list_watches", "cancel_watch"} <= set(names)
    assert "billing for this number is still pending" in ASSISTANT_SYSTEM
