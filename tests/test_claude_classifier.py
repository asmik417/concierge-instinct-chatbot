"""Phase 1: the REAL ClaudeClassifier + ClaudeClient, with a fake Anthropic SDK object.

No network: FakeSDK.messages.create returns canned responses (or raises),
so we can test the request we build, agent_runs logging, cost, refusal and timeouts.
"""

import json
from types import SimpleNamespace

import anthropic
import httpx
import pytest

from concierge.brain.claude import ClaudeClient
from concierge.brain.classifier import ClaudeClassifier, EmailForAI
from concierge.platform.db import AGENT_RUNS


class FakeMessages:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.next_response = None
        self.next_error: Exception | None = None

    async def create(self, **kwargs):
        self.requests.append(kwargs)
        if self.next_error:
            raise self.next_error
        return self.next_response


class FakeSDK:
    def __init__(self) -> None:
        self.messages = FakeMessages()


def response(text: str, stop_reason: str = "end_turn", **usage):
    u = {"input_tokens": 1200, "output_tokens": 300, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
    u.update(usage)
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason=stop_reason,
                           stop_details=None, usage=SimpleNamespace(**u))


EMAILS = [
    EmailForAI(1, "AAMk-1", "Bank", "a@bank.example", "Loan covenant breach", "Mon 30 Nov, 09:00", "SECRET-PREVIEW-1"),
    EmailForAI(2, "AAMk-2", "News", "n@news.example", "Weekly digest", "Mon 30 Nov, 08:00", "SECRET-PREVIEW-2"),
]


@pytest.fixture
def sdk():
    return FakeSDK()


@pytest.fixture
def real_classifier(settings, fake_db, clock, sdk):
    return ClaudeClassifier(ClaudeClient(settings, fake_db, clock, sdk_client=sdk), settings)


async def test_ok_path_builds_cached_structured_request_and_logs_run(real_classifier, sdk, fake_db):
    sdk.messages.next_response = response(json.dumps({"results": [
        {"n": 1, "category": "important", "reason": "Covenant breach needs your attention"},
        {"n": 2, "category": "promotional", "reason": "Newsletter"},
    ]}), cache_read_input_tokens=900)
    outcome = await real_classifier.classify(EMAILS, "Mon 30 Nov, 10:00")

    assert outcome.ok and outcome.results == {1: ("important", "Covenant breach needs your attention"),
                                              2: ("promotional", "Newsletter")}
    req = sdk.messages.requests[0]
    assert req["model"] == "claude-haiku-5-5"  # from CLAUDE_MODEL_CLASSIFY default
    assert req["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert req["output_config"]["effort"] == "low"
    assert req["output_config"]["format"]["type"] == "json_schema"
    assert "fallbacks" not in req and "betas" not in req  # no server-side fallback (decision)
    user = req["messages"][0]["content"]
    assert "SECRET-PREVIEW-1" in user and "AAMk-1" not in user  # preview yes, Graph ids no

    run = await fake_db[AGENT_RUNS].find_one({})
    assert run["purpose"] == "classify" and run["status"] == "ok"
    assert run["email_graph_ids"] == ["AAMk-1", "AAMk-2"]
    assert run["usage"]["cache_read_input_tokens"] == 900
    assert run["cost_usd"] == pytest.approx((1200 * 0.10 + 300 * 0.50 + 900 * 0.01) / 1_000_000)
    assert "SECRET-PREVIEW" not in json.dumps(run, default=str)  # no email text in the log row


async def test_refusal_is_logged_and_batch_unsorted(real_classifier, sdk, fake_db):
    sdk.messages.next_response = response("", stop_reason="refusal")
    outcome = await real_classifier.classify(EMAILS, "now")
    assert not outcome.ok and outcome.status == "refusal" and outcome.results == {}
    run = await fake_db[AGENT_RUNS].find_one({})
    assert run["status"] == "refusal" and run["stop_reason"] == "refusal"
    assert len(sdk.messages.requests) == 1  # no retry on another model


async def test_timeout(real_classifier, sdk, fake_db):
    sdk.messages.next_error = anthropic.APITimeoutError(request=httpx.Request("POST", "https://api.anthropic.com"))
    outcome = await real_classifier.classify(EMAILS, "now")
    assert outcome.status == "timeout"
    assert (await fake_db[AGENT_RUNS].find_one({}))["status"] == "timeout"


async def test_cut_off_answer_is_an_error(real_classifier, sdk):
    sdk.messages.next_response = response('{"results": [{"n": 1,', stop_reason="max_tokens")
    outcome = await real_classifier.classify(EMAILS, "now")
    assert outcome.status == "error"


async def test_bad_json_is_bad_output(real_classifier, sdk):
    sdk.messages.next_response = response("not json")
    outcome = await real_classifier.classify(EMAILS, "now")
    assert outcome.status == "bad_output"


async def test_partial_results_leave_rest_unsorted(real_classifier, sdk):
    sdk.messages.next_response = response(json.dumps({"results": [{"n": 2, "category": "fyi", "reason": "x"}]}))
    outcome = await real_classifier.classify(EMAILS, "now")
    assert outcome.ok and set(outcome.results) == {2}
