"""The model interface the graph talks to, and the provider behind it.

Conversations use content blocks as dicts ({"type": "text"} and {"type": "tool_use"}); the
provider adapter translates them to and from its own wire format. Output shape always comes
from tools (a local "submit" tool per step), never from sampling parameters or prefill.
"""

from dataclasses import dataclass
from typing import Any, Protocol

from oncall_agent.budget import Budget
from oncall_agent.settings import AgentSettings


class RefusalError(RuntimeError):
    pass


@dataclass
class Reply:
    stop_reason: str
    content: list[dict[str, Any]]

    def text(self) -> str:
        return "".join(b.get("text", "") for b in self.content if b.get("type") == "text")

    def tool_uses(self) -> list[dict[str, Any]]:
        return [b for b in self.content if b.get("type") == "tool_use"]


class LLM(Protocol):
    async def create(
        self,
        node: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        budget: Budget,
    ) -> Reply: ...


def build_llm(settings: AgentSettings) -> LLM:
    from oncall_agent.openrouter import OpenRouterLLM

    return OpenRouterLLM(
        api_key=settings.openrouter_key(),
        models=settings.models(),
        efforts=settings.efforts(),
        prices=settings.prices(),
        per_minute=settings.openrouter_requests_per_minute,
    )
