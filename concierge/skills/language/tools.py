"""The tools the assistant gets for the language service (translation needs no tool; lessons do).

The model never chooses which words come next or keeps count: these tools read and move the person's
place in the word list (skills/language/lessons.py) and hand back plain English words to teach.
The words are our own list, not outside content, so the results are plain JSON.
"""

import json

from concierge.platform.deps import Deps
from concierge.skills.email.tools import ToolOutcome
from concierge.skills.language import lessons

_COUNT = {"type": "integer", "description": f"How many words, 1 to {lessons.MAX_WORDS_PER_CALL}. 0 = his usual number."}

TOOLS: list[dict] = [
    {
        "name": "get_lesson",
        "description": ("The words of today's lesson, in English, in the order they must be taught. The first call of "
                        "a day moves him on to new words; calling again the same day returns the same words. Use when "
                        "he asks for his lesson, today's words, or to be taught."),
        "input_schema": {
            "type": "object",
            "properties": {
                "count": _COUNT,
                "more": {"type": "boolean",
                         "description": "true only when he asks for MORE or NEW words after today's lesson was already given."},
            },
            "required": ["count", "more"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "name": "get_revision_words",
        "description": ("Words he has ALREADY been taught, the ones revised longest ago first, to quiz him. Use when he "
                        "asks for a quiz, a test, or to revise."),
        "input_schema": {"type": "object", "properties": {"count": _COUNT}, "required": ["count"],
                         "additionalProperties": False},
        "strict": True,
    },
    {
        "name": "lesson_progress",
        "description": "How many of the words he has learned so far, out of how many, and when his last lesson was.",
        "input_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        "strict": True,
    },
]
NAMES = {t["name"] for t in TOOLS}


def _int(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


async def run_tool(deps: Deps, contact: dict, name: str, args: dict) -> ToolOutcome:
    """Validate and run one language tool. Never raises."""
    try:
        if not isinstance(args, dict):
            return ToolOutcome(False, "Tool input must be an object.", summary="bad input")
        if name == "get_lesson":
            result = await lessons.lesson(deps, contact, _int(args.get("count")), args.get("more") is True)
            if result["finished"]:
                note = "He has been taught every word of the list. Congratulate him and offer a quiz (get_revision_words)."
            elif result["repeat"]:
                note = "These are today's words again (already taught today). Teach them again; mention he can ask for more."
            else:
                note = "New words for today. Teach each one as the LESSONS rules say."
            return ToolOutcome(True, json.dumps({**result, "note": note}, ensure_ascii=False),
                               summary=f"lesson: {len(result['words'])} words, {result['learned']}/{result['total']} learned")
        if name == "get_revision_words":
            result = await lessons.revision(deps, contact, _int(args.get("count")))
            note = ("Quiz him on these as the LESSONS rules say." if result["words"] else
                    "He has not been taught any words yet. Offer today's lesson instead (get_lesson).")
            return ToolOutcome(True, json.dumps({**result, "note": note}, ensure_ascii=False),
                               summary=f"revision: {len(result['words'])} words")
        if name == "lesson_progress":
            result = await lessons.progress(deps, contact)
            return ToolOutcome(True, json.dumps(result, ensure_ascii=False),
                               summary=f"progress: {result['learned']}/{result['total']}")
        return ToolOutcome(False, f"Unknown tool '{name}'.", summary="unknown tool")
    except Exception as exc:  # a bug in a tool must not kill the conversation
        return ToolOutcome(False, "That tool failed. Tell him to try again in a minute.",
                           summary=f"tool crashed: {type(exc).__name__}")
