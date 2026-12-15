import json
import time

import httpx
import pytest
from pydantic import BaseModel

from oncall_evals.judge import OpenRouterJudge, extract_json


class Verdict(BaseModel):
    verdict: str
    reason: str | None = None


def judge(replies: list[tuple[int, str]], **kwargs) -> tuple[OpenRouterJudge, list[dict]]:
    """A judge whose HTTP calls return the scripted (status, content) pairs in order."""
    sent: list[dict] = []
    script = iter(replies)

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        status, content = next(script)
        body = {"choices": [{"message": {"content": content}}]} if status == 200 else {}
        return httpx.Response(status, json=body)

    client = httpx.Client(
        base_url="https://openrouter.test/api/v1", transport=httpx.MockTransport(handler)
    )
    return OpenRouterJudge(model="test/model", client=client, sleep=lambda _: None, **kwargs), sent


def test_json_is_found_in_plain_fenced_and_chatty_replies() -> None:
    assert extract_json('{"a": 1}') == {"a": 1}
    assert extract_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert extract_json('Sure! Here is the verdict:\n{"a": {"b": 2}}\nHope that helps.') == {
        "a": {"b": 2}
    }
    with pytest.raises(ValueError, match="no JSON"):
        extract_json("I cannot answer that.")


def test_a_plain_prompt_returns_the_text_and_names_the_configured_model() -> None:
    j, sent = judge([(200, "hello")])
    assert j.generate("say hi") == "hello"
    assert j.get_model_name() == "test/model"
    assert sent[0]["model"] == "test/model" and sent[0]["messages"][0]["content"] == "say hi"


def test_a_schema_is_sent_with_the_prompt_and_the_reply_is_parsed_into_it() -> None:
    j, sent = judge([(200, '```json\n{"verdict": "yes", "reason": "quoted"}\n```')])
    result = j.generate("is it so?", Verdict)
    assert result == Verdict(verdict="yes", reason="quoted")
    assert '"verdict"' in sent[0]["messages"][0]["content"]  # the JSON schema was included


def test_an_unparseable_reply_is_asked_again_and_gives_up_after_three_tries() -> None:
    j, sent = judge([(200, "no idea"), (200, '{"wrong": 1}'), (200, '{"verdict": "ok"}')])
    assert j.generate("q", Verdict).verdict == "ok"
    assert len(sent) == 3
    j, sent = judge([(200, "nope")] * 3)
    with pytest.raises(ValueError, match="valid JSON after 3 tries"):
        j.generate("q", Verdict)


def test_transient_server_errors_and_rate_limits_are_retried() -> None:
    j, sent = judge([(429, ""), (503, ""), (200, "finally")])
    assert j.generate("q") == "finally" and len(sent) == 3


def test_a_persistent_failure_is_raised_not_swallowed() -> None:
    j, _ = judge([(500, "")] * 4, max_attempts=4)
    with pytest.raises(httpx.HTTPStatusError):
        j.generate("q")


def test_a_full_minute_window_makes_the_next_request_wait_for_a_slot() -> None:
    waits: list[float] = []
    j, _ = judge([], per_minute=2)
    j._sent = [time.monotonic()] * 2  # two requests just went out: the window is full

    def sleep(seconds: float) -> None:
        waits.append(seconds)
        j._sent.clear()  # time passes; the window empties

    j._sleep = sleep
    j._wait_for_slot()
    assert len(waits) == 1 and 59 < waits[0] <= 60.1
    assert len(j._sent) == 1  # the waiting request took the slot
