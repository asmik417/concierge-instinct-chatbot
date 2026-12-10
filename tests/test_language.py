"""The language service (skills/language): which words a lesson gives, per-contact progress, and that an
account with only this service never touches a mailbox or an email tool. Fake Claude, fake WhatsApp."""

import json

import pytest
from bson import ObjectId
from pydantic import ValidationError

from concierge.brain import assistant
from concierge.brain.prompts import ASSISTANT_SYSTEM, LANGUAGE_SYSTEM
from concierge.orchestrator.router import HELP_LANGUAGE, handle_inbound, is_digest_request
from concierge.orchestrator.watcher import watch_all_once
from concierge.platform.config import Settings
from concierge.platform.db import CONTACTS, DRAFTS, EMAIL_INDEX, LESSON_PROGRESS, LESSON_WORDS
from concierge.skills.email.tools import TOOLS as EMAIL_TOOLS
from concierge.skills.language import lessons
from concierge.skills.language import tools as language_tools
from scripts.load_words import parse_words
from tests.test_assistant import chat_deps, inbound, open_window, sdk, sent_texts, text_response, tool_response, tool_results  # noqa: F401

EMAIL_TOOL_NAMES = {t["name"] for t in EMAIL_TOOLS}


@pytest.fixture
def lang_deps(chat_deps):  # noqa: F811
    """An account with ONLY the language service, as the account on the MD's number is set up."""
    chat_deps.settings = chat_deps.settings.model_copy(update={"services": "language"})
    chat_deps.sender.settings = chat_deps.settings
    return chat_deps


class NoMailbox:
    """Any use of the mailbox fails the test."""

    def __getattr__(self, name):
        raise AssertionError(f"the mailbox was touched ({name}) on an account without the email service")


# ---------- the word list ----------

def test_builtin_list_is_500_distinct_words_in_order():
    words = lessons.builtin_words()
    assert len(words) == 500 and [w["n"] for w in words] == list(range(1, 501))
    assert len({w["english"].lower() for w in words}) == 500
    assert words[0]["english"] == "hello" and words[0]["theme"] == "Greetings and politeness"
    assert all(w["theme"] for w in words)


def test_services_setting_is_validated():
    assert Settings(_env_file=None).services == "email"            # existing accounts are unchanged
    assert Settings(_env_file=None, services=" Language , email ").services == "language,email"
    for bad in ("", "mail", "language,voice"):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, services=bad)


# ---------- lessons ----------

async def test_lesson_gives_new_words_once_a_day_and_more_on_request(deps, md_contact, clock):
    first = await lessons.lesson(deps, md_contact)
    assert [w["english"] for w in first["words"]] == ["hello", "good morning", "good afternoon", "good evening", "good night"]
    assert first["repeat"] is False and first["learned"] == 5 and first["total"] == 500

    again = await lessons.lesson(deps, md_contact)                  # same day: the same words, nothing used up
    assert [w["n"] for w in again["words"]] == [1, 2, 3, 4, 5] and again["repeat"] is True and again["learned"] == 5

    more = await lessons.lesson(deps, md_contact, count=3, more=True)
    assert [w["n"] for w in more["words"]] == [6, 7, 8] and more["learned"] == 8

    clock.advance(days=1)
    tomorrow = await lessons.lesson(deps, md_contact)
    assert [w["n"] for w in tomorrow["words"]] == [9, 10, 11, 12, 13] and tomorrow["repeat"] is False

    assert (await lessons.lesson(deps, md_contact, count=500, more=True))["words"].__len__() == lessons.MAX_WORDS_PER_CALL
    info = await lessons.progress(deps, md_contact)
    assert info["learned"] == 33 and info["total"] == 500 and info["lesson_days"] == 2 and info["last_lesson_on"] == "2026-12-01"


async def test_the_day_changes_at_local_midnight(deps, md_contact, clock):
    await lessons.lesson(deps, md_contact)                          # 30 Nov 10:00 IST
    clock.advance(hours=13, minutes=59)                             # 30 Nov 23:59 IST
    assert (await lessons.lesson(deps, md_contact))["repeat"] is True
    clock.advance(minutes=2)                                        # 1 Dec 00:01 IST
    assert (await lessons.lesson(deps, md_contact))["repeat"] is False


async def test_progress_is_per_contact(deps, fake_db, md_contact):
    other = {"_id": ObjectId(), "name": "Second person", "roles": ["md"], "wa_id": "919800000002", "active": True}
    await fake_db[CONTACTS].insert_one(other)
    await lessons.lesson(deps, md_contact, count=7)
    theirs = await lessons.lesson(deps, other)
    assert [w["n"] for w in theirs["words"]] == [1, 2, 3, 4, 5] and theirs["learned"] == 5
    assert (await lessons.progress(deps, md_contact))["learned"] == 7


async def test_revision_gives_the_longest_unrevised_words_first(deps, md_contact, clock):
    assert (await lessons.revision(deps, md_contact))["words"] == []
    await lessons.lesson(deps, md_contact, count=8)
    clock.advance(minutes=1)
    first = await lessons.revision(deps, md_contact, count=3)
    assert [w["n"] for w in first["words"]] == [1, 2, 3]
    clock.advance(minutes=1)
    second = await lessons.revision(deps, md_contact, count=6)
    assert [w["n"] for w in second["words"]] == [4, 5, 6, 7, 8, 1]  # never revised first, then the oldest revision


async def test_own_list_replaces_the_builtin_one_and_restarts_progress(deps, fake_db, md_contact):
    await lessons.lesson(deps, md_contact)
    rows, errors = parse_words("english,bahasa\n# business\ncontract,kontrak\nhow much,berapa\n\nmeeting\ncontract,again\n")
    assert errors == ["line 7: 'contract' is in the list twice"]
    assert [r["english"] for r in rows] == ["contract", "how much", "meeting"] and rows[2]["translation"] == ""
    assert await lessons.replace_word_list(deps, rows) == 3
    assert await fake_db[LESSON_PROGRESS].count_documents({}) == 0
    lesson = await lessons.lesson(deps, md_contact)
    assert lesson["total"] == 3 and lesson["words"][0] == {"n": 1, "english": "contract", "theme": "", "translation": "kontrak"}
    assert "translation" not in lesson["words"][2]
    assert (await lessons.lesson(deps, md_contact, more=True))["finished"] is True
    await lessons.replace_word_list(deps, [])                       # back to the built-in list
    assert (await lessons.progress(deps, md_contact))["total"] == 500 and await fake_db[LESSON_WORDS].count_documents({}) == 0


async def test_lesson_data_is_separate_per_account(deps, fake_db, md_contact):
    await lessons.lesson(deps, md_contact)
    rows = await fake_db.raw[LESSON_PROGRESS].find({}).to_list(None)
    assert len(rows) == 5 and {r["tenant_id"] for r in rows} == {fake_db.tenant_id}


# ---------- the tools ----------

async def test_tools_validate_input_and_never_raise(deps, md_contact):
    out = await language_tools.run_tool(deps, md_contact, "get_lesson", {"count": "lots", "more": "yes"})
    data = json.loads(out.content)
    assert out.ok and len(data["words"]) == 5 and "New words" in data["note"]
    assert (await language_tools.run_tool(deps, md_contact, "get_lesson", "junk")).ok is False
    assert (await language_tools.run_tool(deps, md_contact, "read_email", {"ref": "abcd1234"})).ok is False
    quiz = json.loads((await language_tools.run_tool(deps, md_contact, "get_revision_words", {"count": 0})).content)
    assert len(quiz["words"]) == 5
    assert json.loads((await language_tools.run_tool(deps, md_contact, "lesson_progress", {})).content)["learned"] == 5


# ---------- which prompt and tools an account gets ----------

def test_plan_follows_the_services(settings):
    system, version, tools = assistant.plan(settings)                # email only: exactly as before
    assert system is ASSISTANT_SYSTEM and version == "assistant-v10"
    assert {t["name"] for t in tools} <= EMAIL_TOOL_NAMES and "get_lesson" not in {t["name"] for t in tools}

    system, version, tools = assistant.plan(settings.model_copy(update={"services": "language"}))
    assert system is LANGUAGE_SYSTEM and version == "language-v2"
    assert {t["name"] for t in tools} == language_tools.NAMES        # not one email tool

    system, version, tools = assistant.plan(settings.model_copy(update={"services": "email,language", "watches_enabled": True, "new_email_enabled": True,
                                                         "email_templates_enabled": True, "email_attachments_enabled": True}))
    assert system.startswith(ASSISTANT_SYSTEM) and "LESSONS" in system and version == "assistant-v10+language-v2"
    assert {t["name"] for t in tools} == EMAIL_TOOL_NAMES | language_tools.NAMES


def test_language_prompt_has_no_dates_and_says_email_is_off():
    assert "Email is not switched on for this number" in LANGUAGE_SYSTEM and "Bahasa Indonesia" in LANGUAGE_SYSTEM
    assert "2026" not in LANGUAGE_SYSTEM and "read_email" not in LANGUAGE_SYSTEM


@pytest.mark.parametrize("text", ["today's words", "lesson", "quiz", "teach me bahasa today", "how do I say good morning", "words for today"])
def test_language_requests_are_never_taken_for_a_digest(text):
    assert is_digest_request(text) is False


# ---------- an account with only the language service ----------

async def test_language_only_account_translates_and_teaches_without_a_mailbox(lang_deps, sdk, wa_client, fake_db, md_contact, clock):  # noqa: F811
    lang_deps.mailbox = NoMailbox()
    await open_window(fake_db, md_contact, clock)
    sdk.messages.queue = [tool_response(("get_lesson", {"count": 0, "more": False})), text_response("Today's words (1 to 5 of 500)")]
    await handle_inbound(lang_deps, md_contact, inbound("lesson"), "req-1")

    first = sdk.messages.requests[0]
    assert first["system"][0]["text"] == LANGUAGE_SYSTEM if isinstance(first["system"], list) else first["system"] == LANGUAGE_SYSTEM
    assert {t["name"] for t in first["tools"]} == language_tools.NAMES
    result = json.loads(tool_results(sdk.messages.requests[1])[0]["content"])
    assert [w["english"] for w in result["words"]][:2] == ["hello", "good morning"]
    assert sent_texts(wa_client) == ["Today's words (1 to 5 of 500)"]
    assert await fake_db[EMAIL_INDEX].count_documents({}) == 0


async def test_language_only_account_has_no_email_commands(lang_deps, sdk, wa_client, fake_db, md_contact, clock):  # noqa: F811
    lang_deps.mailbox = NoMailbox()
    await open_window(fake_db, md_contact, clock)
    await fake_db[DRAFTS].insert_one({"status": "pending", "requested_by": md_contact["_id"], "body": "x", "to": [],
                                      "created_at": clock(), "expires_at": clock()})
    # words that are commands on an email account are just messages for the translator here
    for n, text in enumerate(["SEND", "what should I read today?", "lock", "disconnect mailbox", "yesterday"]):
        sdk.messages.queue = [text_response(f"answer {n}")]
        await handle_inbound(lang_deps, md_contact, inbound(text, wamid=f"wamid.L{n}"), f"req-{n}")
    assert sent_texts(wa_client) == [f"answer {n}" for n in range(5)]
    assert (await fake_db[DRAFTS].find_one({}))["status"] == "pending"
    assert all({t["name"] for t in r["tools"]} == language_tools.NAMES for r in sdk.messages.requests)

    await handle_inbound(lang_deps, md_contact, inbound("hi", wamid="wamid.L9"), "req-9")
    assert sent_texts(wa_client)[-1] == HELP_LANGUAGE and "inbox" not in HELP_LANGUAGE.lower()


async def test_language_only_account_without_any_mailbox_gets_no_signin_link(lang_deps, sdk, wa_client, fake_db, md_contact, clock):  # noqa: F811
    lang_deps.mailbox = None
    await open_window(fake_db, md_contact, clock)
    sdk.messages.queue = [text_response("*Selamat pagi*\nSay: se-LA-mat PA-gi")]
    await handle_inbound(lang_deps, md_contact, inbound("how do I say good morning"), "req-1")
    assert sent_texts(wa_client) == ["*Selamat pagi*\nSay: se-LA-mat PA-gi"] and len(wa_client.sent) == 1


async def test_an_email_tool_call_is_refused_on_a_language_only_account(lang_deps, sdk, wa_client, fake_db, md_contact, clock):  # noqa: F811
    lang_deps.mailbox = NoMailbox()
    await open_window(fake_db, md_contact, clock)
    sdk.messages.queue = [tool_response(("read_email", {"ref": "abcd1234"}), ("get_digest", {"range": "today"})),
                          text_response("Email is not switched on for this number yet.")]
    await handle_inbound(lang_deps, md_contact, inbound("read my mail"), "req-1")
    refused = tool_results(sdk.messages.requests[1])
    assert [r["is_error"] for r in refused] == [True, True] and all("Unknown tool" in r["content"] for r in refused)


async def test_inbox_watcher_skips_accounts_without_the_email_service(lang_deps):
    lang_deps.mailbox = NoMailbox()
    lang_deps.settings = lang_deps.settings.model_copy(update={"inbox_watch_enabled": True})

    class Bots:
        async def active(self):
            return [lang_deps]

    assert await watch_all_once(Bots(), {}) == 0


async def test_email_account_is_unchanged_and_both_services_can_live_together(chat_deps, sdk, wa_client, fake_db, md_contact, clock):  # noqa: F811
    await open_window(fake_db, md_contact, clock)
    sdk.messages.queue = [text_response("ok")]
    await handle_inbound(chat_deps, md_contact, inbound("explain the BigBank letter"), "req-1")
    assert not {t["name"] for t in sdk.messages.requests[0]["tools"]} & language_tools.NAMES

    chat_deps.settings = chat_deps.settings.model_copy(update={"services": "email,language"})
    sdk.messages.queue = [tool_response(("get_lesson", {"count": 2, "more": False})), text_response("two words")]
    await handle_inbound(chat_deps, md_contact, inbound("lesson", wamid="wamid.Q2"), "req-2")
    names = {t["name"] for t in sdk.messages.requests[1]["tools"]}
    assert "read_email" in names and "get_lesson" in names
    assert len(json.loads(tool_results(sdk.messages.requests[2])[0]["content"])["words"]) == 2
