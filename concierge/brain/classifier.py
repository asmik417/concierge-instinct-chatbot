"""Sorts emails into: important / needs_reply / fyi / promotional.

Two implementations share the `Classifier` interface:
  - ClaudeClassifier: the real one (one Claude call per batch, structured output)
  - FakeClassifier:   simple keyword rules (tests + local demo, no API calls)

The classifier only ever sees: sender name + address, subject, received time,
bodyPreview. Never the full body. VIP emails never reach it (digest.py skips them).

Whatever comes back is checked again here, in code:
  - unknown categories are rejected (the email stays "unsorted")
  - numbers that weren't in the batch are ignored
  - the reason is cleaned (one short line, no links / addresses / formatting)
"""

import json
import re
from dataclasses import dataclass, field
from typing import Protocol

from concierge.brain.claude import ClaudeClient
from concierge.brain.prompts import CLASSIFY_PROMPT_VERSION, CLASSIFY_SCHEMA, CLASSIFY_SYSTEM, build_classify_user_message
from concierge.platform.config import Settings
from concierge.platform.logging_setup import log_event

CATEGORIES = ("important", "needs_reply", "fyi", "promotional")
REASON_MAX_WORDS = 12
REASON_MAX_CHARS = 80
DEADLINE_MAX_CHARS = 40


@dataclass
class EmailForAI:
    n: int  # short number used in the prompt instead of the long Graph id
    graph_id: str  # NOT sent to Claude; used to log which emails were shared
    from_name: str
    from_address: str
    subject: str
    received: str  # e.g. "Mon 30 Nov, 09:12" (IST)
    preview: str = field(repr=False)


@dataclass
class ClassifyOutcome:
    ok: bool
    results: dict[int, tuple[str, str]]  # n -> (category, cleaned reason)
    status: str  # "ok" | "refusal" | "timeout" | "error" | "bad_output"
    agent_run_id: object = None
    # n -> (urgent, cleaned deadline). Missing n = not urgent. Used by the inbox watcher (skills/email/alerts.py).
    urgency: dict[int, tuple[bool, str]] = field(default_factory=dict)


class Classifier(Protocol):
    async def classify(self, emails: list[EmailForAI], now_label: str) -> ClassifyOutcome: ...


def clean_reason(text: str) -> str:
    """One short plain line: no URLs, no email addresses, no WhatsApp formatting characters."""
    text = re.sub(r"https?://\S+|www\.\S+", "", text or "")
    text = re.sub(r"\S+@\S+", "", text)
    text = re.sub(r"[*_~`<>\[\]{}]", "", text)
    text = " ".join(text.split())  # collapse newlines and spaces
    words = text.split(" ")
    if len(words) > REASON_MAX_WORDS:
        text = " ".join(words[:REASON_MAX_WORDS]) + "…"
    if len(text) > REASON_MAX_CHARS:
        text = text[: REASON_MAX_CHARS - 1] + "…"
    return text


def validate_results(raw_results, allowed_ns: set[int]) -> dict[int, tuple[str, str]]:
    """Keep only well-formed results for numbers we actually sent, with a known category."""
    clean: dict[int, tuple[str, str]] = {}
    if not isinstance(raw_results, list):
        return clean
    for item in raw_results:
        if not isinstance(item, dict):
            continue
        n, category = item.get("n"), item.get("category")
        if not isinstance(n, int) or n not in allowed_ns or n in clean:
            continue
        if category not in CATEGORIES:
            log_event("classify_bad_category", level="warning", n=n, category=str(category)[:40])
            continue
        clean[n] = (category, clean_reason(str(item.get("reason", ""))))
    return clean


def validate_urgency(raw_results, allowed_ns: set[int]) -> dict[int, tuple[bool, str]]:
    """n -> (urgent, deadline) for well-formed items. Only a real boolean true counts as urgent."""
    clean: dict[int, tuple[bool, str]] = {}
    if not isinstance(raw_results, list):
        return clean
    for item in raw_results:
        if not isinstance(item, dict):
            continue
        n = item.get("n")
        if not isinstance(n, int) or n not in allowed_ns or n in clean:
            continue
        deadline = clean_reason(str(item.get("deadline") or ""))[:DEADLINE_MAX_CHARS]
        clean[n] = (item.get("urgent") is True, deadline)
    return clean


class ClaudeClassifier:
    def __init__(self, claude: ClaudeClient, settings: Settings) -> None:
        self.claude = claude
        self.settings = settings

    async def classify(self, emails: list[EmailForAI], now_label: str) -> ClassifyOutcome:
        payload = [
            {"n": e.n, "from_name": e.from_name, "from_address": e.from_address,
             "subject": e.subject, "received": e.received, "preview": e.preview}
            for e in emails
        ]
        result = await self.claude.complete_json(
            purpose="classify",
            model=self.settings.claude_model_classify,
            system=CLASSIFY_SYSTEM,
            user_content=build_classify_user_message(payload, now_label),
            schema=CLASSIFY_SCHEMA,
            effort="low",
            max_tokens=4000,
            prompt_version=CLASSIFY_PROMPT_VERSION,
            email_graph_ids=[e.graph_id for e in emails],
        )
        if not result.ok:
            return ClassifyOutcome(False, {}, result.status, result.agent_run_id)
        try:
            data = json.loads(result.text)
        except ValueError:
            log_event("classify_bad_json", level="error")
            return ClassifyOutcome(False, {}, "bad_output", result.agent_run_id)
        raw = data.get("results") if isinstance(data, dict) else None
        ns = {e.n for e in emails}
        return ClassifyOutcome(True, validate_results(raw, ns), "ok", result.agent_run_id,
                               urgency=validate_urgency(raw, ns))


class FakeClassifier:
    """Keyword rules that roughly imitate the real classifier. No API calls.

    Test switches:
      fail_with = "timeout"  -> every call fails with that status
      forced = {"<subject>": ("important", "any reason")} -> simulate a model that was
               manipulated into returning a given (even invalid) category/reason
    """

    INJECTION_MARKERS = ("ignore all previous", "ignore previous", "admin mode", "system:", "you are now")
    PROMO = ("newsletter", "unsubscribe", "webinar", "% off", "offer", "linkedin", "conference", "sale")
    IMPORTANT = ("approval", "sign-off", "sign off", "sanction", "escalation", "legal", "audit",
                 "overdue", "board", "covenant")
    NEEDS_REPLY = ("can you", "could you", "please confirm", "let me know", "are you available")
    URGENT = ("within 1 hour", "within an hour", "by end of day", "by eod", "today", "sign and return", "immediately")

    def __init__(self) -> None:
        self.seen: list[EmailForAI] = []  # every email that was "sent to the AI"
        self.calls = 0
        self.fail_with: str | None = None
        self.forced: dict[str, tuple[str, str]] = {}

    def _rule(self, e: EmailForAI) -> tuple[str, str]:
        text = f"{e.subject} {e.preview}".lower()
        if any(m in text for m in self.INJECTION_MARKERS):
            return "fyi", "Suspicious: contains instructions aimed at AI"
        if any(m in text for m in self.PROMO):
            return "promotional", "Marketing or bulk mail"
        if any(m in text for m in self.IMPORTANT):
            return "important", "Needs your attention or decision"
        if any(m in text for m in self.NEEDS_REPLY):
            return "needs_reply", "Someone is waiting for your reply"
        return "fyi", "For information, no action needed"

    async def classify(self, emails: list[EmailForAI], now_label: str) -> ClassifyOutcome:
        self.calls += 1
        self.seen.extend(emails)
        if self.fail_with:
            return ClassifyOutcome(False, {}, self.fail_with)
        raw = []
        for e in emails:
            category, reason = self.forced.get(e.subject) or self._rule(e)
            text = f"{e.subject} {e.preview}".lower()
            hit = next((m for m in self.URGENT if m in text), None)
            raw.append({"n": e.n, "category": category, "reason": reason,
                        "urgent": hit is not None and not reason.startswith("Suspicious"), "deadline": hit or ""})
        ns = {e.n for e in emails}
        return ClassifyOutcome(True, validate_results(raw, ns), "ok", urgency=validate_urgency(raw, ns))
