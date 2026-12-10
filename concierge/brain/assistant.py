"""Phase 2: follow-up questions on WhatsApp, answered by Claude with tools.

One run = one inbound MD message:
  1. history: the last HISTORY_LIMIT WhatsApp messages (both directions) of the
     open 24h window, as user/assistant turns, so "and the medium ones?" makes sense
  2. quoted message: if he replied to one of our cards, that card's email ref is
     handed to Claude as "the email he means"
  3. the loop: Claude answers or calls tools (concierge/skills/email/tools.py); each round is one
     agent_runs row, with the tool calls it triggered attached to that row
  4. the final text is sent on WhatsApp (split if longer than one message)

Limits: MAX_ROUNDS tool rounds per message; after that the MD gets what Claude
has so far, or an apology. Nothing here raises: every failure becomes a short
message to the MD and a log line.
"""

import re
from datetime import timedelta

from concierge.brain.prompts import (ASSISTANT_PROMPT_VERSION, ASSISTANT_SYSTEM, ASSISTANT_WITH_LANGUAGE_SYSTEM,
                                 LANGUAGE_PROMPT_VERSION, LANGUAGE_SYSTEM, build_assistant_user_message)
from concierge.skills.email.tools import ToolOutcome, ToolSession, run_tool, tools_for
from concierge.skills.language import tools as language_tools
from concierge.platform.db import WA_MESSAGES
from concierge.platform.deps import Deps
from concierge.platform.logging_setup import log_event
from concierge.skills.email.refs import email_ref
from concierge.platform.timeutil import format_local
from concierge.channels.whatsapp.parser import InboundMessage

HISTORY_LIMIT = 10
MAX_ROUNDS = 6
MAX_TOKENS = 2000
EFFORT = "medium"
WA_CHUNK = 3500  # split long answers below WhatsApp's 4096-character limit

SORRY = "Sorry, something went wrong on my side. Please try again in a minute."
SLOW = "That took too long. Please ask again in a minute."
DECLINED = "I can't help with that one."
UNAVAILABLE = "Questions aren't available in this setup. Ask me 'what should I read today?' for your digest."
UNAVAILABLE_LANGUAGE = "The translator isn't available in this setup yet. Please try again later."


def plan(settings) -> tuple[str, str, list[dict]]:
    """(system prompt, its version, tools) for the services this account has. Decided here, in code:
    an account without the email service gets no email tool at all, so no wording can make the model read mail."""
    email, language = settings.has_service("email"), settings.has_service("language")
    tools: list[dict] = []
    if email:
        tools += tools_for(settings)  # each optional email feature is its own switch (skills/email/tools.py)
    if language:
        tools += language_tools.TOOLS
    if email and language:
        return ASSISTANT_WITH_LANGUAGE_SYSTEM, f"{ASSISTANT_PROMPT_VERSION}+{LANGUAGE_PROMPT_VERSION}", tools
    if language:
        return LANGUAGE_SYSTEM, LANGUAGE_PROMPT_VERSION, tools
    return ASSISTANT_SYSTEM, ASSISTANT_PROMPT_VERSION, tools


async def answer(deps: Deps, contact: dict, message: InboundMessage) -> None:
    if deps.claude is None:
        await deps.sender.send_text(contact, UNAVAILABLE if deps.settings.has_service("email") else UNAVAILABLE_LANGUAGE)
        return

    history = await load_history(deps, contact, exclude_wamid=message.wamid)
    quoted = await load_quoted(deps, message.context_wamid)
    now_label = format_local(deps.clock(), deps.settings.timezone)
    messages = history + [{"role": "user", "content": build_assistant_user_message(message.text, now_label, quoted)}]

    system, prompt_version, tools = plan(deps.settings)
    allowed = {t["name"] for t in tools}
    session = ToolSession()
    graph_ids: list[str] = []
    sent_full_body = False
    rounds = 0
    final_text = ""

    while True:
        result = await deps.claude.converse(
            purpose="assistant",
            model=deps.settings.claude_model_chat,
            system=system,
            messages=messages,
            tools=tools,
            effort=EFFORT,
            max_tokens=MAX_TOKENS,
            prompt_version=prompt_version,
            email_graph_ids=list(dict.fromkeys(graph_ids)),
            sent_full_body=sent_full_body,
        )
        if result.status == "refusal":
            await deps.sender.send_text(contact, DECLINED)
            return
        if result.status == "timeout":
            await deps.sender.send_text(contact, SLOW)
            return
        if not result.ok:
            await deps.sender.send_text(contact, SORRY)
            return

        tool_uses = [b for b in result.content if getattr(b, "type", "") == "tool_use"]
        final_text = result.text or final_text
        if not tool_uses or result.stop_reason != "tool_use":
            break
        rounds += 1
        if rounds > MAX_ROUNDS:
            log_event("assistant_too_many_rounds", level="warning", rounds=rounds)
            break

        messages.append({"role": "assistant", "content": result.content})
        tool_results, calls_log = [], []
        for block in tool_uses:
            if block.name not in allowed:  # a tool this account was not given: never run it
                outcome = ToolOutcome(False, f"Unknown tool '{block.name}'.", summary="tool not offered")
            elif block.name in language_tools.NAMES:
                outcome = await language_tools.run_tool(deps, contact, block.name, block.input)
            else:
                outcome = await run_tool(deps, contact, session, block.name, block.input)
            graph_ids.extend(outcome.graph_ids)
            sent_full_body = sent_full_body or outcome.sent_full_body
            tool_results.append({"type": "tool_result", "tool_use_id": block.id, "content": outcome.content,
                                 "is_error": not outcome.ok})
            calls_log.append({"name": block.name, "input": _loggable_input(block.input), "ok": outcome.ok,
                              "result_summary": outcome.summary})
            log_event("assistant_tool", name=block.name, ok=outcome.ok, summary=outcome.summary)
        await deps.claude.record_tool_calls(result.agent_run_id, calls_log)
        messages.append({"role": "user", "content": tool_results})

    text = to_whatsapp(final_text).strip()
    if not text:
        if rounds:
            return  # tools already sent what the MD needed (e.g. the digest or cards)
        await deps.sender.send_text(contact, SORRY)
        return
    for chunk in split_message(text):
        await deps.sender.send_text(contact, chunk)
    log_event("assistant_done", rounds=rounds, chars=len(text), emails=len(set(graph_ids)),
              full_body=sent_full_body)


async def load_history(deps: Deps, contact: dict, exclude_wamid: str) -> list[dict]:
    """The recent conversation as alternating user/assistant turns (first turn must be the MD's)."""
    since = deps.clock() - timedelta(hours=24)
    docs = await deps.db[WA_MESSAGES].find(
        {"contact_id": contact["_id"], "created_at": {"$gte": since}, "text": {"$type": "string"},
         "wamid": {"$ne": exclude_wamid}},
    ).sort("created_at", -1).limit(HISTORY_LIMIT).to_list(None)
    turns: list[dict] = []
    for d in reversed(docs):  # oldest first
        if d.get("direction") == "out" and d.get("status", "").startswith("blocked"):
            continue  # never sent, the MD never saw it
        role = "user" if d.get("direction") == "in" else "assistant"
        text = (d.get("text") or "").strip()
        if not text:
            continue
        if role == "assistant":
            ref = _card_ref(d)
            if ref:
                deps.email_refs[ref] = _email_of(d)  # so read_email can resolve it later
                text = f"[about email ref {ref}]\n{text}"
        if turns and turns[-1]["role"] == role:
            turns[-1]["content"] += "\n\n" + text
        else:
            turns.append({"role": role, "content": text})
    while turns and turns[0]["role"] != "user":
        turns.pop(0)
    return turns


async def load_quoted(deps: Deps, context_wamid: str | None) -> dict | None:
    """What the MD replied to, if it was one of our messages."""
    if not context_wamid:
        return None
    doc = await deps.db[WA_MESSAGES].find_one({"wamid": context_wamid, "direction": "out"})
    if doc is None:
        return None
    ref = _card_ref(doc)
    graph_id = _email_of(doc)
    if ref and graph_id:
        deps.email_refs[ref] = graph_id
    return {"text": (doc.get("text") or "")[:1500], "ref": ref}


def _email_of(doc: dict) -> str | None:
    """The email one of our messages was about: a card's button, or a tagged text (draft preview, sent note)."""
    return (doc.get("cta") or {}).get("email_graph_id") or doc.get("email_graph_id")


def _card_ref(doc: dict) -> str | None:
    graph_id = _email_of(doc)
    return email_ref(graph_id) if graph_id else None


def _loggable_input(value) -> dict:
    """Tool inputs are refs, ranges and search words: safe to store, but cap their size."""
    if not isinstance(value, dict):
        return {"value": str(value)[:200]}
    if "body" in value:  # a draft: the text lives in drafts, not in the call log
        value = {**value, "body": f"({len(str(value['body']))} characters)"}
    if "subject" in value:
        value = {**value, "subject": f"({len(str(value['subject']))} characters)"}
    for key in ("to", "cc"):  # addresses stay in drafts too; the log keeps how many
        if isinstance(value.get(key), list):
            value = {**value, key: f"({len(value[key])} addresses)"}
    if isinstance(value.get("attachments"), list):
        value = {**value, "attachments": f"({len(value['attachments'])} files)"}
    return {k: (v if isinstance(v, (int, float, bool)) else str(v)[:200]) for k, v in value.items()}


def to_whatsapp(text: str) -> str:
    """Turn common markdown into what WhatsApp renders: *bold*, • bullets, no headings or tables."""
    text = re.sub(r"\*\*(.+?)\*\*", r"*\1*", text)
    text = re.sub(r"(?m)^#{1,6}\s*", "", text)
    text = re.sub(r"(?m)^\s*[-*]\s+", "• ", text)
    text = re.sub(r"`", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text


def split_message(text: str, limit: int = WA_CHUNK) -> list[str]:
    """Cut on paragraph, then line, then hard, so every piece fits one WhatsApp message."""
    if len(text) <= limit:
        return [text]
    parts, current = [], ""
    for para in re.split(r"(\n\n|\n)", text):
        if len(current) + len(para) <= limit:
            current += para
            continue
        if current.strip():
            parts.append(current.strip())
        current = ""
        while len(para) > limit:
            parts.append(para[:limit])
            para = para[limit:]
        current = para
    if current.strip():
        parts.append(current.strip())
    return parts
