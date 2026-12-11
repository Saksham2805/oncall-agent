"""OpenRouter (OpenAI-compatible chat completions) behind the agent's LLM interface.

The graph keeps its conversation in one shape (assistant content blocks with tool_use,
user turns with tool_result blocks); this adapter translates to and from OpenAI's shape
(assistant tool_calls, role "tool" messages).

Free models are rate limited (requests per minute, and per day). A client-side limiter
keeps parallel investigators under the per-minute limit; a 429 that names the daily quota
stops the investigation cleanly instead of retrying until it times out.
"""

import asyncio
import json
import time
from dataclasses import dataclass
from typing import Any

import httpx
import structlog

from oncall_agent.budget import Budget, BudgetExceededError
from oncall_agent.llm import RefusalError, Reply

log = structlog.get_logger(__name__)
FINISH_TO_STOP = {"tool_calls": "tool_use", "stop": "end_turn", "length": "max_tokens"}


class QuotaExhaustedError(BudgetExceededError):
    """The provider's daily quota is used up; treated like an exhausted budget."""


class RateLimiter:
    """At most `per_minute` requests in any 60-second window, shared by all branches."""

    def __init__(self, per_minute: int) -> None:
        self._per_minute = per_minute
        self._sent: list[float] = []
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            while True:
                now = time.monotonic()
                self._sent = [t for t in self._sent if now - t < 60]
                if len(self._sent) < self._per_minute:
                    self._sent.append(now)
                    return
                await asyncio.sleep(60 - (now - self._sent[0]) + 0.05)


@dataclass
class Usage:
    input_tokens: int
    output_tokens: int
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0


def to_openai_messages(system: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for message in messages:
        content = message["content"]
        if message["role"] == "user":
            if isinstance(content, str):
                out.append({"role": "user", "content": content})
                continue
            for block in content:
                if block.get("type") == "tool_result":
                    text = block.get("content", "")
                    if block.get("is_error"):
                        text = f"ERROR: {text}"
                    out.append(
                        {"role": "tool", "tool_call_id": block["tool_use_id"], "content": text}
                    )
                elif block.get("type") == "text":
                    out.append({"role": "user", "content": block["text"]})
        else:
            text = "".join(b.get("text", "") for b in content if b.get("type") == "text")
            calls = [
                {
                    "id": b["id"],
                    "type": "function",
                    "function": {"name": b["name"], "arguments": json.dumps(b.get("input", {}))},
                }
                for b in content
                if b.get("type") == "tool_use"
            ]
            entry: dict[str, Any] = {"role": "assistant", "content": text or None}
            if calls:
                entry["tool_calls"] = calls
            out.append(entry)
    return out


def to_openai_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t["description"],
                "parameters": t["input_schema"],
            },
        }
        for t in tools
    ]


def parse_choice(body: dict[str, Any]) -> Reply:
    if body.get("error"):
        raise httpx.HTTPError(f"provider error: {body['error']}")
    choice = body["choices"][0]
    if choice.get("finish_reason") == "content_filter":
        raise RefusalError("model declined (content filter)")
    message = choice["message"]
    content: list[dict[str, Any]] = []
    if message.get("content"):
        content.append({"type": "text", "text": message["content"]})
    for call in message.get("tool_calls") or []:
        raw = call["function"].get("arguments") or "{}"
        try:
            arguments = json.loads(raw)
        except ValueError:
            arguments = {"_unparseable_arguments": raw[:500]}  # fails validation, model retries
        content.append(
            {
                "type": "tool_use",
                "id": call["id"],
                "name": call["function"]["name"],
                "input": arguments,
            }
        )
    stop = FINISH_TO_STOP.get(choice.get("finish_reason") or "stop", "end_turn")
    if any(b["type"] == "tool_use" for b in content):
        stop = "tool_use"
    return Reply(stop_reason=stop, content=content)


class OpenRouterLLM:
    def __init__(
        self,
        api_key: str,
        models: dict[str, str],
        efforts: dict[str, str],
        prices: dict[str, dict[str, float]],
        per_minute: int = 18,
        base_url: str = "https://openrouter.ai/api/v1",
        transport: httpx.AsyncBaseTransport | None = None,
        max_attempts: int = 4,
    ) -> None:
        self._models, self._efforts, self._prices = models, efforts, prices
        self._limiter = RateLimiter(per_minute)
        self._max_attempts = max_attempts
        self._http = httpx.AsyncClient(
            base_url=base_url,
            headers={"authorization": f"Bearer {api_key}"},
            timeout=httpx.Timeout(180.0, connect=10.0),
            transport=transport,
        )

    def model_for(self, node: str) -> str:
        return self._models[node]

    async def create(
        self,
        node: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        budget: Budget,
    ) -> Reply:
        budget.check("llm")
        model = self._models[node]
        payload = {
            "model": model,
            "messages": to_openai_messages(system, messages),
            "tools": to_openai_tools(tools),
            "tool_choice": "auto",
            "reasoning": {"effort": self._efforts.get(node, "medium")},
            "max_tokens": 8000,
        }
        body = await self._post(payload)
        usage = body.get("usage") or {}
        budget.add_usage(
            Usage(usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)),
            self._prices.get(model, {}),
        )
        return parse_choice(body)

    async def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        delay = 2.0
        for attempt in range(1, self._max_attempts + 1):
            await self._limiter.acquire()
            try:
                response = await self._http.post("/chat/completions", json=payload)
            except httpx.TransportError as exc:
                if attempt == self._max_attempts:
                    raise
                log.warning("openrouter_transport_error", attempt=attempt, error=str(exc))
                await asyncio.sleep(delay)
                delay *= 2
                continue
            if response.status_code == 429:
                text = response.text.lower()
                if "per-day" in text or "per day" in text or "daily" in text:
                    raise QuotaExhaustedError("OpenRouter free daily quota reached")
                wait = float(response.headers.get("retry-after", delay))
                log.warning("openrouter_rate_limited", attempt=attempt, wait_s=wait)
                if attempt == self._max_attempts:
                    raise QuotaExhaustedError("OpenRouter rate limit persisted after retries")
                await asyncio.sleep(min(wait, 60))
                delay *= 2
                continue
            if response.status_code >= 500 and attempt < self._max_attempts:
                await asyncio.sleep(delay)
                delay *= 2
                continue
            response.raise_for_status()
            return response.json()
        raise RuntimeError("unreachable")

    async def aclose(self) -> None:
        await self._http.aclose()
