import asyncio
import json

import httpx
import pytest

from oncall_agent.budget import Budget
from oncall_agent.openrouter import (
    OpenRouterLLM,
    QuotaExhaustedError,
    parse_choice,
    to_openai_messages,
)

HISTORY = [
    {"role": "user", "content": "investigate"},
    {"role": "assistant", "content": [
        {"type": "text", "text": "checking"},
        {"type": "tool_use", "id": "call_1", "name": "get_red_metrics", "input": {"service": "payment"}},
    ]},
    {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "call_1", "content": '{"error_ratio": 0.5}'},
        {"type": "tool_result", "tool_use_id": "call_2", "content": "boom", "is_error": True},
    ]},
]  # fmt: skip


def completion(message: dict, finish: str = "stop") -> dict:
    return {
        "choices": [{"message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20},
    }


def test_history_translates_to_openai_shape() -> None:
    out = to_openai_messages("sys", HISTORY)
    assert out[0] == {"role": "system", "content": "sys"}
    assert out[2]["tool_calls"][0]["function"] == {
        "name": "get_red_metrics",
        "arguments": '{"service": "payment"}',
    }
    assert out[2]["content"] == "checking"
    assert out[3] == {"role": "tool", "tool_call_id": "call_1", "content": '{"error_ratio": 0.5}'}
    assert out[4]["content"] == "ERROR: boom"


def test_tool_calls_parse_into_tool_use_blocks() -> None:
    reply = parse_choice(completion({"content": None, "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "submit_plan", "arguments": '{"summary": "x"}'}},
        {"id": "c2", "type": "function", "function": {"name": "submit_plan", "arguments": "{not json"}},
    ]}, finish="tool_calls"))  # fmt: skip
    assert reply.stop_reason == "tool_use"
    assert reply.tool_uses()[0]["input"] == {"summary": "x"}
    assert (
        "_unparseable_arguments" in reply.tool_uses()[1]["input"]
    )  # rejected by validation, model retries


def make_llm(handler) -> OpenRouterLLM:
    return OpenRouterLLM(
        api_key="k", models={"triage": "meta/muse-ember-1.1:free"}, efforts={}, prices={},
        per_minute=100, transport=httpx.MockTransport(handler), max_attempts=3,
    )  # fmt: skip


def test_request_carries_tools_and_reasoning_and_counts_usage() -> None:
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=completion({"content": "hi"}))

    budget = Budget(10, 10, 1.0)
    tools = [{"name": "t", "description": "d", "input_schema": {"type": "object"}}]
    reply = asyncio.run(
        make_llm(handler).create("triage", "sys", [{"role": "user", "content": "x"}], tools, budget)
    )
    assert reply.text() == "hi"
    assert seen[0]["model"] == "meta/muse-ember-1.1:free"
    assert seen[0]["tools"][0]["function"]["name"] == "t"
    assert seen[0]["tool_choice"] == "auto"
    assert (budget.llm_calls, budget.tokens_in, budget.tokens_out) == (1, 100, 20)


def test_short_rate_limit_is_retried() -> None:
    responses = iter([httpx.Response(429, headers={"retry-after": "0"}, text="rate limited"),
                      httpx.Response(200, json=completion({"content": "ok"}))])  # fmt: skip
    reply = asyncio.run(
        make_llm(lambda _: next(responses)).create(
            "triage", "s", [{"role": "user", "content": "x"}], [], Budget(10, 10, 1.0)
        )
    )
    assert reply.text() == "ok"


def test_daily_quota_stops_cleanly() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429, text='{"error": {"message": "Rate limit exceeded: free-models-per-day"}}'
        )

    with pytest.raises(QuotaExhaustedError, match="daily quota"):
        asyncio.run(
            make_llm(handler).create(
                "triage", "s", [{"role": "user", "content": "x"}], [], Budget(10, 10, 1.0)
            )
        )
