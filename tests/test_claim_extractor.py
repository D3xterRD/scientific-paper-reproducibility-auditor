"""Unit tests for Module 2 claim extraction and coordinate citation binding."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from paper_auditor.claim_extractor import extract_claims
from paper_auditor.config import AuditorSettings
from paper_auditor.llm_client import GeminiClient
from paper_auditor.schemas import (
    DocumentChunk,
    ExtractedTable,
    IngestedPaper,
)


class _StubModels:
    def __init__(self, json_payload: str) -> None:
        self._payload = json_payload

    def generate_content(self, *, model: str, contents: Any, config: Any) -> Any:
        return SimpleNamespace(
            text=self._payload,
            usage_metadata=SimpleNamespace(prompt_token_count=300, candidates_token_count=120),
        )


def test_extract_claims_resolves_coordinates_and_recovers_typo(tmp_path: Path) -> None:
    """Claim extractor binds exact coordinates and repairs misspelled chunk IDs via quote match."""
    ingested = IngestedPaper(
        paper_id="99_Demo",
        paper_dir=str(tmp_path),
        primary_pdf="paper.pdf",
        chunks=[
            DocumentChunk(
                chunk_id="paper_pdf__p001__b001",
                paper_id="99_Demo",
                source_file="paper.pdf",
                page=1,
                section="Abstract",
                paragraph_index=1,
                text="We analyzed 240 patients and observed AUC = 0.91 (p = 0.002).",
            ),
            DocumentChunk(
                chunk_id="paper_pdf__p003__b004",
                paper_id="99_Demo",
                source_file="paper.pdf",
                page=3,
                section="Results",
                paragraph_index=4,
                text="Sensitivity reached 84.5% across stage II cases with specificity 95.0%.",
            ),
        ],
        tables=[
            ExtractedTable(
                table_id="paper_pdf__p003__t01",
                paper_id="99_Demo",
                source_file="paper.pdf",
                page=3,
                caption="Table 1. Performance metrics",
                headers=["Metric", "Value"],
                rows=[["AUC", "0.91"]],
                markdown="| Metric | Value |\n| --- | --- |\n| AUC | 0.91 |",
            )
        ],
    )

    llm_payload = json.dumps(
        {
            "summary_draft": "This study analyzed 240 patients and reported an AUC of 0.91.",
            "claims": [
                {
                    "claim_text": "AUC reached 0.91 (p = 0.002) across 240 patients.",
                    "claim_type": "statistical",
                    "reported_values": ["240", "0.91", "0.002"],
                    "chunk_ids": ["paper_pdf__p001__b001"],
                    "table_ids": ["paper_pdf__p003__t01"],
                    "figure_ids": [],
                    "exact_quote": "We analyzed 240 patients and observed AUC = 0.91 (p = 0.002).",
                },
                {
                    "claim_text": "Stage II sensitivity was 84.5% at 95.0% specificity.",
                    "claim_type": "quantitative",
                    "reported_values": ["84.5%", "95.0%"],
                    "chunk_ids": ["nonexistent_typo_id"],
                    "table_ids": [],
                    "figure_ids": [],
                    "exact_quote": "Sensitivity reached 84.5% across stage II cases with specificity 95.0%.",
                },
                {
                    "claim_text": "Hallucinated claim with no real source match.",
                    "claim_type": "qualitative",
                    "reported_values": [],
                    "chunk_ids": ["fake_id_999"],
                    "table_ids": [],
                    "figure_ids": [],
                    "exact_quote": "Completely ungrounded statement absent from corpus xyz123.",
                },
            ],
        }
    )

    settings = AuditorSettings(GEMINI_API_KEY="dummy-key")
    client = GeminiClient(settings=settings)
    client._client = SimpleNamespace(models=_StubModels(llm_payload))  # type: ignore[assignment]

    out_dir = tmp_path / "outputs"
    res = extract_claims(ingested, client, out_dir)

    assert len(res.claims) == 3
    c1, c2, c3 = res.claims
    assert c1.claim_id == 1
    assert len(c1.citations) == 2
    assert c1.citations[0].page == 1
    assert c1.citations[0].section == "Abstract"
    assert c1.citations[1].table_id == "paper_pdf__p003__t01"

    # Second claim had a typo chunk_id, recovered via exact_quote match
    assert len(c2.citations) == 1
    assert c2.citations[0].chunk_id == "paper_pdf__p003__b004"
    assert c2.citations[0].page == 3

    # Third claim could not be anchored anywhere in the paper -> zero fake citations
    assert c3.citations == []
    assert (out_dir / "99_Demo" / "claims.json").is_file()
