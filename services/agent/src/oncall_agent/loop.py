"""One model step with tools: call tools until the model submits its result.

The result is returned through a local "submit" tool whose input schema is the result's
Pydantic schema, validated here; invalid submissions are sent back as tool errors. Every
gateway call is recorded (id, tool, arguments, result) so later steps can verify that
evidence quotes a real tool result.
"""

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ValidationError

from oncall_agent.budget import Budget
from oncall_agent.llm import LLM
from oncall_agent.toolbox import Toolbox

MAX_SUBMIT_ATTEMPTS = 3
MAX_NUDGES = 2


@dataclass
class ToolCallRecord:
    label: str  # R1, R2, ...: shown to the model in the tool result so it can cite it
    id: str
    tool: str
    arguments: dict[str, Any]
    result: str
    is_error: bool


@dataclass
class StepResult[T: BaseModel]:
    output: T
    calls: list[ToolCallRecord] = field(default_factory=list)


class StepFailedError(RuntimeError):
    pass


def submit_tool(name: str, schema: type[BaseModel], description: str) -> dict[str, Any]:
    return {"name": name, "description": description, "input_schema": schema.model_json_schema()}


async def run_step[T: BaseModel](
    *,
    llm: LLM,
    node: str,
    system: str,
    task: str,
    output: type[T],
    submit_name: str,
    toolbox: Toolbox | None,
    tool_names: list[str],
    max_tool_calls: int,
    budget: Budget,
) -> StepResult[T]:
    definitions = await toolbox.definitions() if toolbox and tool_names else {}
    tools = [definitions[n] for n in tool_names if n in definitions]
    tools.append(
        submit_tool(submit_name, output, "Submit your result. Call this exactly once, when done.")
    )
    messages: list[dict[str, Any]] = [{"role": "user", "content": task}]
    calls: list[ToolCallRecord] = []
    submit_attempts = nudges = 0

    while True:
        reply = await llm.create(node, system, messages, tools, budget)
        messages.append({"role": "assistant", "content": reply.content})
        uses = reply.tool_uses()
        if not uses:
            if nudges >= MAX_NUDGES:
                raise StepFailedError(f"{node}: finished without calling {submit_name}")
            nudges += 1
            messages.append(
                {"role": "user", "content": f"Call {submit_name} now with your result."}
            )
            continue

        results: list[dict[str, Any]] = []
        submitted: T | None = None
        gateway_uses = [u for u in uses if u["name"] != submit_name]
        allowed = max(0, max_tool_calls - len(calls))
        outcomes = await asyncio.gather(
            *(_call(toolbox, budget, u) for u in gateway_uses[:allowed])
        )
        for use, (text, is_error) in zip(gateway_uses[:allowed], outcomes, strict=True):
            label = f"R{len(calls) + 1}"
            calls.append(
                ToolCallRecord(label, use["id"], use["name"], use.get("input", {}), text, is_error)
            )
            results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": use["id"],
                    "content": f"[{label} {use['name']}]\n{text}",
                    "is_error": is_error,
                }
            )
        for use in gateway_uses[allowed:]:
            results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": use["id"],
                    "is_error": True,
                    "content": f"Tool budget for this step is used up ({max_tool_calls} calls). "
                    "Submit with what you have.",
                }
            )

        for use in (u for u in uses if u["name"] == submit_name):
            submit_attempts += 1
            try:
                submitted = output.model_validate(use.get("input", {}))
                results.append(
                    {"type": "tool_result", "tool_use_id": use["id"], "content": "accepted"}
                )
            except ValidationError as exc:
                if submit_attempts >= MAX_SUBMIT_ATTEMPTS:
                    raise StepFailedError(
                        f"{node}: invalid {submit_name} after {submit_attempts} attempts"
                    ) from exc
                errors = json.dumps(
                    exc.errors(include_url=False, include_input=False), default=str
                )[:2000]
                results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": use["id"],
                        "is_error": True,
                        "content": f"Invalid submission, fix and resubmit: {errors}",
                    }
                )

        if submitted is not None:
            return StepResult(output=submitted, calls=calls)
        messages.append({"role": "user", "content": results})


async def _call(toolbox: Toolbox | None, budget: Budget, use: dict[str, Any]) -> tuple[str, bool]:
    if toolbox is None:
        return "no tools available in this step", True
    try:
        budget.check("tool")
    except Exception as exc:
        return str(exc), True
    budget.tool_calls += 1
    outcome = await toolbox.call(use["name"], use.get("input", {}))
    return outcome.text, outcome.is_error
