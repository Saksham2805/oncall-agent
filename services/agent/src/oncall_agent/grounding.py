"""Deterministic grounding: evidence must quote a real tool result from its step. This runs
before any model reviews the evidence, so unsupported claims never reach the synthesis.

The guarantee is about the quote, not the citation: a model can name the wrong source (some
models never see provider tool-call ids), so a citation that does not resolve falls back to
finding the quoted text in the step's results. A claim whose quote appears in no result is
rejected however it was cited.
"""

import re
from typing import Any

from oncall_agent.loop import ToolCallRecord
from oncall_agent.schemas import Findings

MIN_EXCERPT_CHARS = 8


def _normalize(text: str) -> str:
    text = text.replace('\\"', '"').replace("\\n", " ").replace("\\/", "/")
    return re.sub(r"\s+", " ", text).strip().lower()


def _resolve(source: str, excerpt: str, calls: list[ToolCallRecord]) -> ToolCallRecord | None:
    """The call a quote belongs to: the cited one if it contains the quote, else the first
    successful call that does."""
    wanted = _normalize(excerpt)
    cited = source.strip().lower()
    ordered = sorted(calls, key=lambda c: cited not in (c.label.lower(), c.id.lower()))
    for call in ordered:
        if not call.is_error and wanted in _normalize(call.result):
            return call
    return None


def verify_findings(
    findings: Findings, calls: list[ToolCallRecord]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split evidence into (verified, rejected); rejected items carry the reason."""
    verified, rejected = [], []
    for item in findings.evidence:
        record = item.model_dump()
        if len(item.excerpt.strip()) < MIN_EXCERPT_CHARS:
            rejected.append({**record, "reason": "excerpt too short to verify"})
            continue
        call = _resolve(item.source, item.excerpt, calls)
        if call is None:
            reason = "excerpt not found in any tool result of this step"
            rejected.append({**record, "reason": reason})
        else:
            verified.append(
                {
                    **record,
                    "source": call.label,
                    "tool": call.tool,
                    "tool_arguments": call.arguments,
                }
            )
    return verified, rejected
