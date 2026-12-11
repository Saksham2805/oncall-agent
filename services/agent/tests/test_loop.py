import asyncio

import pytest

from oncall_agent.budget import Budget
from oncall_agent.llm import Reply
from oncall_agent.loop import StepFailedError, run_step
from oncall_agent.schemas import TriagePlan

VALID = {
    "summary": "s",
    "focus_services": ["payment"],
    "investigators": ["logs"],
    "initial_hypotheses": [],
}


class Replies:
    def __init__(self, *replies: Reply) -> None:
        self.replies = list(replies)
        self.seen: list[list] = []

    async def create(self, node, system, messages, tools, budget):
        self.seen.append(list(messages))
        return self.replies.pop(0)


def submit(payload: dict, id_: str = "s1") -> Reply:
    return Reply(
        "tool_use", [{"type": "tool_use", "id": id_, "name": "submit_plan", "input": payload}]
    )


def step(llm: Replies):
    return asyncio.run(run_step(
        llm=llm, node="triage", system="sys", task="task", output=TriagePlan, submit_name="submit_plan",  # pyright: ignore[reportArgumentType]
        toolbox=None, tool_names=[], max_tool_calls=0, budget=Budget(10, 10, 1.0),
    ))  # fmt: skip


def test_invalid_submission_is_returned_as_an_error_then_accepted() -> None:
    llm = Replies(submit({"summary": "s", "investigators": ["astrology"]}), submit(VALID, "s2"))
    result = step(llm)
    assert result.output.investigators == ["logs"]
    feedback = llm.seen[1][-1]["content"][0]
    assert feedback["is_error"] is True and "Invalid submission" in feedback["content"]


def test_thinking_blocks_are_passed_back_unchanged() -> None:
    thinking = {"type": "thinking", "thinking": "", "signature": "sig-123"}
    first = Reply("end_turn", [thinking, {"type": "text", "text": "let me think"}])
    llm = Replies(first, submit(VALID))
    step(llm)
    assert llm.seen[1][1] == {
        "role": "assistant",
        "content": [thinking, {"type": "text", "text": "let me think"}],
    }


def test_a_model_that_never_submits_fails_the_step() -> None:
    chat = Reply("end_turn", [{"type": "text", "text": "done"}])
    with pytest.raises(StepFailedError, match="without calling submit_plan"):
        step(Replies(chat, chat, chat))
