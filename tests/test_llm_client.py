"""Unit tests for GeminiClient fallback logic, structured parsing, and telemetry."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel

from paper_auditor.config import AuditorSettings
from paper_auditor.llm_client import GeminiClient, LLMQuotaOrTransportError
from paper_auditor.telemetry import TelemetryTracker


class _SamplePayload(BaseModel):
    claim_count: int
    label: str


class _FakeModels:
    def __init__(self, responses: dict[str, Any]) -> None:
        self._responses = responses
        self.calls: list[tuple[str, Any]] = []

    def generate_content(self, *, model: str, contents: Any, config: Any) -> Any:
        self.calls.append((model, contents))
        outcome = self._responses[model]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def test_llm_client_fallback_and_telemetry(tmp_path: Path) -> None:
    """Client falls back cleanly on runtime failure and logs tokens to TelemetryTracker."""
    img = tmp_path / "fig.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")

    settings = AuditorSettings(
        GEMINI_API_KEY="test-key",
        GEMINI_FAST_MODEL="primary-model",
        GEMINI_FALLBACK_MODELS="backup-model",
    )
    tracker = TelemetryTracker(run_id="llm-test")
    client = GeminiClient(settings=settings, tracker=tracker)

    fake_models = _FakeModels(
        {
            "primary-model": RuntimeError("429 quota hit"),
            "backup-model": SimpleNamespace(
                text='{"claim_count": 3, "label": "Verified"}',
                usage_metadata=SimpleNamespace(prompt_token_count=120, candidates_token_count=30),
            ),
        }
    )
    client._client = SimpleNamespace(models=fake_models)  # type: ignore[assignment]

    parsed = client.generate_structured(
        stage="claim_extract",
        prompt="Extract claims",
        response_model=_SamplePayload,
        images=[img],
        paper_id="paper_01",
    )

    assert parsed.claim_count == 3
    assert parsed.label == "Verified"
    assert [m for m, _ in fake_models.calls] == ["primary-model", "backup-model"]
    assert len(fake_models.calls[1][1]) == 2  # prompt + image Part
    assert len(tracker.report.records) == 1
    assert tracker.report.records[0].model == "backup-model"
    assert tracker.report.records[0].total_tokens == 150


def test_llm_client_raises_when_all_models_fail() -> None:
    """Client raises LLMQuotaOrTransportError when every candidate fails."""
    settings = AuditorSettings(
        GEMINI_API_KEY="test-key",
        GEMINI_FAST_MODEL="m1",
        GEMINI_FALLBACK_MODELS="m2",
    )
    client = GeminiClient(settings=settings)
    fake_models = _FakeModels(
        {
            "m1": TimeoutError("timeout 1"),
            "m2": RuntimeError("failure 2"),
        }
    )
    client._client = SimpleNamespace(models=fake_models)  # type: ignore[assignment]

    with pytest.raises(LLMQuotaOrTransportError, match="m1.*m2"):
        client.generate_text(stage="test", prompt="hello")

def test_llm_client_retries_schema_invalid_output_and_accounts_for_cost() -> None:
    settings = AuditorSettings(
        GEMINI_API_KEY="test-key", GEMINI_FAST_MODEL="m1", GEMINI_FALLBACK_MODELS="m2"
    )
    tracker = TelemetryTracker()
    client = GeminiClient(settings=settings, tracker=tracker)
    usage = SimpleNamespace(prompt_token_count=20, candidates_token_count=10)
    fake_models = _FakeModels({
        "m1": SimpleNamespace(text='{"claim_count": "invalid"}', usage_metadata=usage),
        "m2": SimpleNamespace(text='{"claim_count": 2, "label": "OK"}', usage_metadata=usage),
    })
    client._client = SimpleNamespace(models=fake_models)  # type: ignore[assignment]

    parsed = client.generate_structured(stage="test", prompt="Sample", response_model=_SamplePayload)

    assert parsed.claim_count == 2
    assert [record.model for record in tracker.report.records] == ["m1", "m2"]


@pytest.mark.parametrize("recovery_succeeds", [True, False])
def test_llm_client_retries_one_transient_failure_after_fallbacks(
    monkeypatch: pytest.MonkeyPatch, recovery_succeeds: bool
) -> None:
    from google.genai.errors import ServerError

    settings = AuditorSettings(
        GEMINI_API_KEY="test-key", GEMINI_FAST_MODEL="m1", GEMINI_FALLBACK_MODELS="m2"
    )
    client = GeminiClient(settings=settings)
    calls: list[str] = []
    delays: list[float] = []
    monkeypatch.setattr("paper_auditor.llm_client.time.sleep", delays.append)

    def generate_content(*, model: str, **kwargs: Any) -> Any:
        calls.append(model)
        if len(calls) == 3 and recovery_succeeds:
            return SimpleNamespace(text="recovered", usage_metadata=None)
        raise ServerError(503 if model == "m1" else 504, {"error": {"message": "busy"}})

    monkeypatch.setattr(
        client, "_get_client", lambda: SimpleNamespace(
            models=SimpleNamespace(generate_content=generate_content)
        )
    )

    if recovery_succeeds:
        assert client.generate_text(stage="test", prompt="hello") == "recovered"
    else:
        with pytest.raises(LLMQuotaOrTransportError):
            client.generate_text(stage="test", prompt="hello")
    assert calls == ["m1", "m2", "m1"]
    assert delays == [2.0]
