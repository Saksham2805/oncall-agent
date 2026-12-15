"""A DeepEval judge model backed by OpenRouter: the same API key and default model as the agent,
so evaluation needs no second provider account."""

import json
import os
import re
import time
from pathlib import Path
from typing import Any

import httpx

# DeepEval reports anonymous usage by default; evaluations here must not.
os.environ.setdefault("DEEPEVAL_TELEMETRY_OPT_OUT", "YES")

from deepeval.models import DeepEvalBaseLLM
from pydantic import BaseModel, ValidationError

DEFAULT_MODEL = "meta/muse-ember-1.1:free"
DEFAULT_KEY_FILE = Path.home() / ".config" / "oncall" / "openrouter.key"
BASE_URL = "https://openrouter.ai/api/v1"


def load_api_key() -> str:
    if key := os.environ.get("ONCALL_OPENROUTER_API_KEY"):
        return key
    if DEFAULT_KEY_FILE.is_file():
        return DEFAULT_KEY_FILE.read_text().strip()
    raise RuntimeError(
        "no OpenRouter key: set ONCALL_OPENROUTER_API_KEY or write the key file the agent uses"
    )


def extract_json(text: str) -> Any:
    """The JSON object in a model reply, which may be fenced or surrounded by prose."""
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    candidate = fenced.group(1) if fenced else text
    start, end = candidate.find("{"), candidate.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object in the reply")
    return json.loads(candidate[start : end + 1])


class OpenRouterJudge(DeepEvalBaseLLM):
    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        per_minute: int = 18,
        max_attempts: int = 4,
        client: httpx.Client | None = None,
        sleep: Any = time.sleep,
    ) -> None:
        self._name = model or os.environ.get("ONCALL_JUDGE_MODEL", DEFAULT_MODEL)
        self._http = client or httpx.Client(
            base_url=BASE_URL,
            headers={"authorization": f"Bearer {api_key or load_api_key()}"},
            timeout=httpx.Timeout(180.0, connect=10.0),
        )
        self._per_minute, self._max_attempts, self._sleep = per_minute, max_attempts, sleep
        self._sent: list[float] = []
        super().__init__(self._name)

    def load_model(self) -> DeepEvalBaseLLM:
        return self

    def get_model_name(self) -> str:
        return self._name

    def _wait_for_slot(self) -> None:
        while True:
            now = time.monotonic()
            self._sent = [t for t in self._sent if now - t < 60]
            if len(self._sent) < self._per_minute:
                self._sent.append(now)
                return
            self._sleep(60 - (now - self._sent[0]) + 0.05)

    def _complete(self, prompt: str) -> str:
        delay = 2.0
        for attempt in range(1, self._max_attempts + 1):
            self._wait_for_slot()
            response = self._http.post(
                "/chat/completions",
                json={
                    "model": self._name,
                    "messages": [{"role": "user", "content": prompt}],
                    "max_tokens": 16000,  # reasoning models spend much of it before answering
                },
            )
            if response.status_code in (429, 500, 502, 503) and attempt < self._max_attempts:
                self._sleep(delay)
                delay *= 2
                continue
            response.raise_for_status()
            choice = response.json()["choices"][0]
            content = choice["message"].get("content") or ""
            if not content.strip():
                raise ValueError(f"empty reply (finish_reason={choice.get('finish_reason')})")
            return content
        raise RuntimeError("unreachable")

    def generate(self, prompt: str, schema: type[BaseModel] | None = None) -> Any:
        if schema is None:
            return self._complete(prompt)
        ask = (
            f"{prompt}\n\nReply with only a JSON object that matches this JSON schema, "
            f"with no other text:\n{json.dumps(schema.model_json_schema())}"
        )
        last: Exception | None = None
        for _ in range(3):
            try:
                return schema.model_validate(extract_json(self._complete(ask)))
            except (ValueError, ValidationError) as exc:
                last = exc
        raise ValueError(f"the judge did not return valid JSON after 3 tries: {last}")

    async def a_generate(self, prompt: str, schema: type[BaseModel] | None = None) -> Any:
        return self.generate(prompt, schema)
