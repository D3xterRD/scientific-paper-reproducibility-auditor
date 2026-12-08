"""Execution telemetry and cost reporting for Run details."""

from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

from paper_auditor.config import estimate_cost_usd
from paper_auditor.schemas import ModelRunRecord, RunReport


class TelemetryTracker:
    """Collects per-stage timing, model usage, tokens, and estimated cost."""

    def __init__(self, run_id: str | None = None) -> None:
        self._start_perf = time.perf_counter()
        self.report = RunReport(
            run_id=run_id or uuid.uuid4().hex[:12],
            started_at_iso=datetime.now(UTC).isoformat(),
        )

    def record_llm_call(
        self,
        *,
        stage: str,
        provider: str,
        model: str,
        input_tokens: int,
        output_tokens: int,
        duration_seconds: float,
        paper_id: str | None = None,
    ) -> ModelRunRecord:
        """Record token counts and estimated USD cost for one model invocation."""
        cost = estimate_cost_usd(model, input_tokens, output_tokens)
        entry = ModelRunRecord(
            stage=stage,
            paper_id=paper_id,
            provider=provider,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
            duration_seconds=round(duration_seconds, 4),
            estimated_cost_usd=cost,
        )
        self.report.records.append(entry)
        self.report.total_estimated_cost_usd = round(
            self.report.total_estimated_cost_usd + cost, 6
        )
        return entry

    def record_deterministic_stage(
        self,
        *,
        stage: str,
        duration_seconds: float,
        paper_id: str | None = None,
    ) -> ModelRunRecord:
        """Record a zero-token deterministic pipeline step (e.g. ingestion, validation)."""
        entry = ModelRunRecord(
            stage=stage,
            paper_id=paper_id,
            provider="local-deterministic",
            model="none",
            duration_seconds=round(duration_seconds, 4),
        )
        self.report.records.append(entry)
        return entry

    def finalize(self) -> RunReport:
        """Stamp finish timestamp and total elapsed duration."""
        self.report.finished_at_iso = datetime.now(UTC).isoformat()
        self.report.total_duration_seconds = round(time.perf_counter() - self._start_perf, 4)
        return self.report

    def write_json(self, output_path: Path) -> Path:
        """Persist run_report.json to disk."""
        self.finalize()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(self.report.model_dump(mode="json"), indent=2),
            encoding="utf-8",
        )
        return output_path
