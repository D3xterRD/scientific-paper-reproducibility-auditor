"""Resilient Gemini API client with structured JSON outputs, multimodal support, and telemetry."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel, ValidationError

from paper_auditor.config import AuditorSettings
from paper_auditor.telemetry import TelemetryTracker

_LOGGER = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)
Result = TypeVar("Result")


class LLMQuotaOrTransportError(RuntimeError):
    """Raised when all configured models fail to answer a request."""


class GeminiClient:
    """Thin wrapper over google-genai with fallbacks and RunReport accounting."""

    def __init__(
        self,
        settings: AuditorSettings,
        tracker: TelemetryTracker | None = None,
    ) -> None:
        self.settings = settings
        self.tracker = tracker
        self._client: genai.Client | None = None

    def _get_client(self) -> genai.Client:
        if self._client is None:
            if not self.settings.gemini_api_key:
                raise LLMQuotaOrTransportError(
                    "GEMINI_API_KEY is missing. Set it in your environment or local .env file."
                )
            self._client = genai.Client(
                api_key=self.settings.gemini_api_key,
                http_options=types.HttpOptions(
                    timeout=self.settings.gemini_timeout_ms,
                    retry_options=types.HttpRetryOptions(attempts=1),
                ),
            )
        return self._client

    def _candidate_models(self, preferred: str) -> list[str]:
        seen: set[str] = set()
        ordered: list[str] = []
        for candidate in [preferred, *self.settings.fallback_model_list()]:
            if candidate and candidate not in seen:
                seen.add(candidate)
                ordered.append(candidate)
        return ordered

    @staticmethod
    def _build_contents(prompt: str, images: list[Path] | None) -> list[Any]:
        contents: list[Any] = [prompt]
        if images:
            for img_path in images:
                suffix = img_path.suffix.lower()
                mime = "image/jpeg" if suffix in {".jpg", ".jpeg"} else "image/png"
                contents.append(
                    types.Part.from_bytes(
                        data=img_path.read_bytes(),
                        mime_type=mime,
                    )
                )
        return contents

    def _invoke_with_fallback(
        self,
        *,
        stage: str,
        preferred_model: str,
        contents: list[Any],
        config: types.GenerateContentConfig,
        paper_id: str | None,
        parse: Callable[[str], Result],
    ) -> Result:
        client = self._get_client()
        errors: list[str] = []

        candidates = self._candidate_models(preferred_model)
        fallback_count = len(candidates)
        for attempt, model_name in enumerate(candidates):
            if attempt == fallback_count:
                _LOGGER.info("Retrying transient Gemini failure after exhausting fallbacks.")
                time.sleep(2.0)
            start = time.perf_counter()
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=config,
                )
                elapsed = time.perf_counter() - start
                usage = response.usage_metadata
                in_tokens = int(getattr(usage, "prompt_token_count", 0) or 0)
                out_tokens = int(getattr(usage, "candidates_token_count", 0) or 0)
                if self.tracker is not None:
                    self.tracker.record_llm_call(
                        stage=stage,
                        provider="google-gemini",
                        model=model_name,
                        input_tokens=in_tokens,
                        output_tokens=out_tokens,
                        duration_seconds=elapsed,
                        paper_id=paper_id,
                    )
                text = response.text or ""
                if not text.strip():
                    raise RuntimeError(f"Empty response from model {model_name}")
                return parse(text)
            except ValidationError as exc:
                msg = f"{model_name}: response schema validation failed ({exc.error_count()} errors)"
                _LOGGER.warning("Gemini returned an invalid response (%s).", msg)
                errors.append(msg)
            except (genai_errors.APIError, RuntimeError, OSError) as exc:
                if (
                    len(candidates) == fallback_count
                    and isinstance(exc, genai_errors.APIError)
                    and exc.code in {502, 503, 504}
                ):
                    candidates.append(model_name)
                msg = f"{model_name}: {type(exc).__name__}: {str(exc)[:200]}"
                _LOGGER.warning("Gemini call failed (%s); trying next fallback if available.", msg)
                errors.append(msg)

        raise LLMQuotaOrTransportError("All candidate models failed: " + " | ".join(errors))

    def generate_text(
        self,
        *,
        stage: str,
        prompt: str,
        system_instruction: str | None = None,
        images: list[Path] | None = None,
        model: str | None = None,
        paper_id: str | None = None,
        temperature: float = 0.0,
    ) -> str:
        """Generate plain text (optionally multimodal) and record telemetry."""
        preferred = model or self.settings.gemini_fast_model
        config = types.GenerateContentConfig(
            system_instruction=system_instruction,
            temperature=temperature,
        )
        return self._invoke_with_fallback(
            stage=stage,
            preferred_model=preferred,
            contents=self._build_contents(prompt, images),
            config=config,
            paper_id=paper_id,
            parse=str,
        )

    def generate_structured(
        self,
        *,
        stage: str,
        prompt: str,
        response_model: type[T],
        system_instruction: str | None = None,
        images: list[Path] | None = None,
        model: str | None = None,
        paper_id: str | None = None,
        temperature: float = 0.0,
    ) -> T:
        """Generate schema-validated structured JSON parsed directly into a Pydantic model."""
        preferred = model or self.settings.gemini_fast_model
        config = types.GenerateContentConfig(
            system_instruction=system_instruction,
            temperature=temperature,
            response_mime_type="application/json",
            response_schema=response_model,
        )
        return self._invoke_with_fallback(
            stage=stage,
            preferred_model=preferred,
            contents=self._build_contents(prompt, images),
            config=config,
            paper_id=paper_id,
            parse=response_model.model_validate_json,
        )
