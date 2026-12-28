from __future__ import annotations

from typing import Any, Protocol, TypeVar

from google import genai
from google.genai import types
from pydantic import BaseModel, ValidationError

from src.content import ContentDoc
from src.http import redact
from src.models import NewsItem, Selection, Summary
from src.prompts import build_select_prompt, build_summary_prompt
from src.rank import DAILY, Quota

T = TypeVar("T", bound=BaseModel)


class LlmError(Exception):
    """Raised when both primary and fallback LLM models fail."""


class Llm(Protocol):
    def select(
        self,
        candidates: list[NewsItem],
        recent_titles: list[str],
        quota: Quota = DAILY,
    ) -> Selection: ...

    def summarize(self, docs: list[ContentDoc]) -> list[Summary]: ...


class _SummaryBatch(BaseModel):
    summaries: list[Summary]


class GeminiLlm:
    def __init__(
        self,
        api_key: str,
        model: str,
        fallback_model: str,
        *,
        client: Any | None = None,
    ) -> None:
        self._api_key = api_key
        self._model = model
        self._fallback_model = fallback_model
        self._client = client if client is not None else genai.Client(api_key=api_key)

    def _error(self, message: str) -> LlmError:
        return LlmError(redact(message, [self._api_key]))

    def _call_model(self, model_name: str, prompt: str, schema: type[T]) -> T:
        config = types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=schema,
        )
        last_exc: Exception | None = None
        for attempt in range(2):
            try:
                response = self._client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=config,
                )
            except Exception as exc:
                raise RuntimeError(f"API error on {model_name}: {exc}") from None

            raw_text = getattr(response, "text", None)
            if not isinstance(raw_text, str) or not raw_text.strip():
                last_exc = ValueError(f"Empty response from {model_name}")
                continue

            try:
                return schema.model_validate_json(raw_text)
            except (ValidationError, ValueError) as exc:
                last_exc = exc
                if attempt == 0:
                    continue
                raise ValueError(f"Invalid JSON/schema from {model_name}: {exc}") from None

        raise ValueError(f"Invalid response from {model_name}: {last_exc}")

    def _invoke(self, prompt: str, schema: type[T]) -> T:
        errors: list[str] = []
        for model_name in (self._model, self._fallback_model):
            try:
                return self._call_model(model_name, prompt, schema)
            except Exception as exc:
                errors.append(str(exc))
        raise self._error("All Gemini models failed: " + " | ".join(errors)) from None

    def select(
        self,
        candidates: list[NewsItem],
        recent_titles: list[str],
        quota: Quota = DAILY,
    ) -> Selection:
        prompt = build_select_prompt(candidates, recent_titles, quota=quota)
        return self._invoke(prompt, Selection)

    def summarize(self, docs: list[ContentDoc]) -> list[Summary]:
        if not docs:
            return []
        prompt = build_summary_prompt(docs)
        batch = self._invoke(prompt, _SummaryBatch)
        return batch.summaries
