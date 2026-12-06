"""The urgency rules that are code, not AI.

keyword_urgency: VIP emails never go to the classifier, so their urgency comes
from this plain keyword check on the subject and the preview.

should_alert: the final say on whether an email becomes an alert. The AI's
"urgent" flag alone is not enough: the email must also be in a category that
means a real party wants something from the MD, and must not be flagged
suspicious. Marketing that shouts "urgent" stays silent.
"""

import re

ALERT_CATEGORIES = ("important", "needs_reply")

# (pattern, deadline text). First match wins. Kept narrow on purpose: a missed alert is cheaper than a noisy phone.
_KEYWORDS = [
    (re.compile(r"\bwithin\s+(?:1|one|an)\s+hour\b|\bwithin\s+the\s+hour\b"), "within 1 hour"),
    (re.compile(r"\bwithin\s+(\d{1,2})\s+hours?\b"), "within {0} hours"),
    (re.compile(r"\b(?:by|before)\s+(?:end\s+of\s+(?:the\s+)?day|eod|cob)\b"), "end of day"),
    (re.compile(r"\b(?:by|before)\s+today\b|\btoday\s+(?:itself|only)\b|\bby\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)\b"), "today"),
    (re.compile(r"\b(?:by|before)\s+tomorrow\b"), "tomorrow"),
    (re.compile(r"\burgent(?:ly)?\b|\basap\b|\bimmediate(?:ly)?\b|\bmost\s+urgent\b"), ""),
]


def keyword_urgency(subject: str, preview: str) -> tuple[bool, str]:
    """(urgent, deadline) from plain words. Used only for VIP senders."""
    text = f"{subject} {preview}".lower()
    for pattern, deadline in _KEYWORDS:
        match = pattern.search(text)
        if match:
            return True, deadline.format(*match.groups()) if match.groups() else deadline
    return False, ""


def should_alert(category: str, urgent: bool, reason: str) -> bool:
    return bool(urgent) and category in ALERT_CATEGORIES and not (reason or "").lower().startswith("suspicious")
