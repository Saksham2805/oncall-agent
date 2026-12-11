"""Per-investigation spend tracking. Shared by parallel branches (one asyncio loop), and
reloaded from the investigation row when a run resumes after a crash."""

from dataclasses import dataclass, field
from typing import Any


class BudgetExceededError(RuntimeError):
    pass


@dataclass
class Budget:
    max_llm_calls: int
    max_tool_calls: int
    max_cost_usd: float
    llm_calls: int = 0
    tool_calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    exhausted: str | None = field(default=None)

    def check(self, kind: str) -> None:
        if self.exhausted:
            raise BudgetExceededError(self.exhausted)
        reason = None
        if kind == "llm" and self.llm_calls >= self.max_llm_calls:
            reason = f"LLM call budget ({self.max_llm_calls}) exhausted"
        elif kind == "tool" and self.tool_calls >= self.max_tool_calls:
            reason = f"tool call budget ({self.max_tool_calls}) exhausted"
        elif self.cost_usd >= self.max_cost_usd:
            reason = f"cost budget (${self.max_cost_usd:.2f}) exhausted"
        if reason:
            self.exhausted = reason
            raise BudgetExceededError(reason)

    def add_usage(self, usage: Any, prices: dict[str, float]) -> None:
        self.llm_calls += 1
        fresh = getattr(usage, "input_tokens", 0) or 0
        cache_read = getattr(usage, "cache_read_input_tokens", 0) or 0
        cache_write = getattr(usage, "cache_creation_input_tokens", 0) or 0
        out = getattr(usage, "output_tokens", 0) or 0
        self.tokens_in += fresh + cache_read + cache_write
        self.tokens_out += out
        self.cost_usd += (
            fresh * prices.get("input", 0)
            + cache_read * prices.get("cache_read", 0)
            + cache_write * prices.get("cache_write", 0)
            + out * prices.get("output", 0)
        ) / 1e6

    def snapshot(self) -> dict[str, Any]:
        return {
            "llm_calls": self.llm_calls,
            "tool_calls": self.tool_calls,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "cost_usd": round(self.cost_usd, 6),
            "exhausted": self.exhausted,
        }
