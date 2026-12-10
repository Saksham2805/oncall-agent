"""Redaction of personal data and secrets in tool arguments and results, before anything
reaches the model or the audit log.

Deterministic patterns only: tool output here is machine-generated telemetry, where regexes
are predictable and cheap. Card numbers must pass a Luhn check so ids and timestamps are
not masked by accident.
"""

import re
from collections import Counter
from typing import Any

PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "PRIVATE_KEY",
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
    ),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")),
    ("BEARER_TOKEN", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{16,}")),
    ("AWS_ACCESS_KEY", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    (
        "SECRET_ASSIGNMENT",
        re.compile(
            r"(?i)\b(password|passwd|secret|api[_-]?key|access[_-]?token|client[_-]?secret)\b(\s*[=:]\s*)([^\s,;\"']{4,})"
        ),
    ),
    ("EMAIL", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("IBAN", re.compile(r"\b[A-Z]{2}\d{2}(?:[ ]?[A-Z0-9]{4}){3,7}(?:[ ]?[A-Z0-9]{1,3})?\b")),
    ("CARD_NUMBER", re.compile(r"\b(?:\d[ -]?){12,18}\d\b")),
]


def _luhn_ok(digits: str) -> bool:
    total, parity = 0, len(digits) % 2
    for i, ch in enumerate(digits):
        d = int(ch)
        if i % 2 == parity:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


class Redactor:
    def redact_text(self, text: str, counts: Counter[str]) -> str:
        for kind, pattern in PATTERNS:
            if kind == "SECRET_ASSIGNMENT":

                def keep_key(m: re.Match[str]) -> str:
                    counts["SECRET"] += 1
                    return f"{m.group(1)}{m.group(2)}<SECRET>"

                text = pattern.sub(keep_key, text)
            elif kind == "CARD_NUMBER":

                def mask_card(m: re.Match[str]) -> str:
                    digits = re.sub(r"\D", "", m.group(0))
                    if 13 <= len(digits) <= 19 and _luhn_ok(digits):
                        counts["CARD_NUMBER"] += 1
                        return "<CARD_NUMBER>"
                    return m.group(0)

                text = pattern.sub(mask_card, text)
            else:
                text, n = pattern.subn(f"<{kind}>", text)
                if n:
                    counts[kind] += n
        return text

    def redact(self, value: Any, counts: Counter[str] | None = None) -> tuple[Any, Counter[str]]:
        """Redact every string inside a JSON-like value. Returns a new value and counts."""
        counts = counts if counts is not None else Counter()
        if isinstance(value, str):
            return self.redact_text(value, counts), counts
        if isinstance(value, dict):
            return {k: self.redact(v, counts)[0] for k, v in value.items()}, counts
        if isinstance(value, list):
            return [self.redact(v, counts)[0] for v in value], counts
        return value, counts
