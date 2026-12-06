"""The single place that calls the Anthropic API.

Every call, success or failure, writes one row to agent_runs with the model,
token usage, estimated cost, status and WHICH emails' data was sent (Graph ids
only, never text). So "what did we send to Claude, and what did it cost?" is
always answerable from the database.

Two entry points:
  complete_json(...)  one request whose answer must match a JSON schema (the classifier)
  converse(...)       one turn of a tool-use conversation (the Phase 2 assistant);
                      the caller runs the loop and passes the tools' results back in

Error policy (what callers get back, nothing raises):
  status "ok"        -> result.text / result.content hold Claude's answer
  status "refusal"   -> Claude declined (stop_reason "refusal"); no fallback model (by decision)
  status "timeout"   -> no answer within CLAUDE_TIMEOUT_SECONDS (after the SDK's 2 retries)
  status "error"     -> any other API / network problem, or the answer was cut off
"""

from dataclasses import dataclass, field
from time import monotonic

import anthropic

from concierge.brain.pricing import cost_usd
from concierge.platform.config import Settings
from concierge.platform.db import AGENT_RUNS
from concierge.platform.logging_setup import current_request_id, log_event
from concierge.platform.timeutil import Clock


@dataclass
class ClaudeResult:
    status: str  # "ok" | "refusal" | "timeout" | "error"
    text: str = ""
    content: list = field(default_factory=list)  # the raw content blocks (converse: tool_use blocks live here)
    stop_reason: str | None = None
    usage: dict = field(default_factory=dict)
    agent_run_id: object = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == "ok"


def _usage_dict(usage) -> dict:
    if usage is None:
        return {}
    return {
        "input_tokens": getattr(usage, "input_tokens", 0) or 0,
        "output_tokens": getattr(usage, "output_tokens", 0) or 0,
        "cache_creation_input_tokens": getattr(usage, "cache_creation_input_tokens", 0) or 0,
        "cache_read_input_tokens": getattr(usage, "cache_read_input_tokens", 0) or 0,
    }


class ClaudeClient:
    def __init__(self, settings: Settings, db, clock: Clock, sdk_client=None) -> None:
        self.settings = settings
        self.db = db
        self.clock = clock
        # sdk_client lets tests pass a fake; production builds the real async client.
        self.sdk = sdk_client or anthropic.AsyncAnthropic(
            api_key=settings.anthropic_api_key.get_secret_value(),
            timeout=settings.claude_timeout_seconds,
            max_retries=2,
        )

    async def complete_json(
        self,
        *,
        purpose: str,
        model: str,
        system: str,
        user_content: str,
        schema: dict,
        effort: str,
        max_tokens: int,
        prompt_version: str,
        email_graph_ids: list[str],
        sent_full_body: bool = False,
    ) -> ClaudeResult:
        """One request whose answer must match `schema` (structured outputs)."""
        return await self._request(
            purpose=purpose, model=model, effort=effort, prompt_version=prompt_version,
            email_graph_ids=email_graph_ids, sent_full_body=sent_full_body,
            request=dict(
                model=model,
                max_tokens=max_tokens,
                # The system prompt never changes, so mark it for prompt caching.
                system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                messages=[{"role": "user", "content": user_content}],
                output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
            ),
        )

    async def converse(
        self,
        *,
        purpose: str,
        model: str,
        system: str,
        messages: list,
        tools: list[dict],
        effort: str,
        max_tokens: int,
        prompt_version: str,
        email_graph_ids: list[str],
        sent_full_body: bool,
    ) -> ClaudeResult:
        """One turn of a tool-use conversation. The caller appends result.content as the
        assistant turn and the tool results as the next user turn, then calls again."""
        return await self._request(
            purpose=purpose, model=model, effort=effort, prompt_version=prompt_version,
            email_graph_ids=email_graph_ids, sent_full_body=sent_full_body,
            request=dict(
                model=model,
                max_tokens=max_tokens,
                system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                tools=tools,
                messages=messages,
                output_config={"effort": effort},
            ),
        )

    async def record_tool_calls(self, agent_run_id, tool_calls: list[dict]) -> None:
        """Attach what the assistant did with a turn's tool_use blocks to that turn's row."""
        if agent_run_id is None:
            return
        await self.db[AGENT_RUNS].update_one({"_id": agent_run_id}, {"$set": {"tool_calls": tool_calls}})

    async def _request(self, *, purpose: str, model: str, effort: str, prompt_version: str,
                       email_graph_ids: list[str], sent_full_body: bool, request: dict) -> ClaudeResult:
        started_at = self.clock()
        t0 = monotonic()
        stop_reason = None
        try:
            response = await self.sdk.messages.create(**request)
            stop_reason = response.stop_reason
            usage = _usage_dict(response.usage)
            content = list(response.content or [])
            text = next((b.text for b in content if getattr(b, "type", "") == "text"), "")
            if stop_reason == "refusal":
                category = getattr(getattr(response, "stop_details", None), "category", None)
                result = ClaudeResult("refusal", usage=usage, error=f"refusal (category={category})")
            elif stop_reason == "max_tokens":
                result = ClaudeResult("error", usage=usage, error="answer cut off at max_tokens")
            else:
                result = ClaudeResult("ok", text=text, content=content, usage=usage)
            result.stop_reason = stop_reason
        except anthropic.APITimeoutError:
            result = ClaudeResult("timeout", error="timeout")
        except anthropic.RateLimitError as exc:
            result = ClaudeResult("error", error=f"rate limited: {exc.message}")
        except anthropic.APIStatusError as exc:
            result = ClaudeResult("error", error=f"HTTP {exc.status_code}: {exc.message}")
        except anthropic.APIConnectionError:
            result = ClaudeResult("error", error="network error")

        duration_ms = int((monotonic() - t0) * 1000)
        run = {
            "request_id": current_request_id(),
            "purpose": purpose,
            "model": model,
            "effort": effort,
            "prompt_version": prompt_version,
            "email_graph_ids": email_graph_ids,
            "sent_full_body": sent_full_body,
            "tool_calls": [],
            "stop_reason": stop_reason,
            "usage": result.usage,
            "cost_usd": cost_usd(model, result.usage) if result.usage else None,
            "status": result.status,
            "error": result.error,
            "started_at": started_at,
            "duration_ms": duration_ms,
            "created_at": self.clock(),
        }
        inserted = await self.db[AGENT_RUNS].insert_one(run)
        result.agent_run_id = inserted.inserted_id
        log_event("claude_call", level="info" if result.ok else "warning", purpose=purpose, model=model,
                  status=result.status, ms=duration_ms, emails=len(email_graph_ids), **result.usage,
                  cost_usd=run["cost_usd"], error=result.error)
        return result
