"""Unit and integration tests for Modules 4, 5, 6, and unified CLI run."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pymupdf
import pytest

from paper_auditor.cli import main as cli_main
from paper_auditor.collection_synthesizer import synthesize_collection
from paper_auditor.config import AuditorSettings
from paper_auditor.dossier_writer import (
    DossierValidationError,
    _compact_claim_missing_entries,
    _dedupe_semantic,
    render_dossier_markdown,
    validate_dossier,
    write_dossier,
)
from paper_auditor.figure_table_auditor import audit_figures_and_tables
from paper_auditor.ingestor import ingest_paper_folder
from paper_auditor.llm_client import GeminiClient
from paper_auditor.schemas import (
    Citation,
    Claim,
    ClaimExtractionResult,
    DataAndCodeCheck,
    DocumentChunk,
    EditorialRecommendation,
    EvidenceAssessment,
    ExtractedFigure,
    FigureTableAuditResult,
    IngestedPaper,
    PaperDossier,
    ReportingGaps,
    ReproducibilityAuditResult,
)


class _SequentialModels:
    def __init__(self, payloads: list[str]) -> None:
        self._payloads = payloads
        self.calls: list[tuple[str, int]] = []

    def generate_content(self, *, model: str, contents: Any, config: Any) -> Any:
        idx = min(len(self.calls), len(self._payloads) - 1)
        self.calls.append((model, len(contents)))
        return SimpleNamespace(
            text=self._payloads[idx],
            usage_metadata=SimpleNamespace(prompt_token_count=350, candidates_token_count=120),
        )


def test_figure_table_auditor_attaches_images_and_flags_contradiction(tmp_path: Path) -> None:
    """Module 4 attaches figure PNGs and resolves only genuine citations."""
    fig_path = tmp_path / "fig1.png"
    fig_path.write_bytes(b"\x89PNG\r\n\x1a\n")

    ingested = IngestedPaper(
        paper_id="10_FigTest",
        paper_dir=str(tmp_path),
        primary_pdf="paper.pdf",
        chunks=[
            DocumentChunk(
                chunk_id="paper_pdf__p001__b001",
                paper_id="10_FigTest",
                source_file="paper.pdf",
                page=1,
                section="Results",
                paragraph_index=1,
                text="Cohort contained 50 patients.",
            )
        ],
        figures=[
            ExtractedFigure(
                figure_id="paper_pdf__p002__page",
                paper_id="10_FigTest",
                source_file="paper.pdf",
                page=2,
                image_path=str(fig_path),
                width=400,
                height=300,
                kind="page_render",
                caption="Figure 1. Sample breakdown showing N=45.",
            )
        ],
    )
    claims = ClaimExtractionResult(
        paper_id="10_FigTest",
        summary_draft="Summary.",
        claims=[
            Claim(
                claim_id=1,
                claim_text="Cohort size was 50 patients.",
                claim_type="quantitative",
                reported_values=["50"],
                citations=[
                    Citation(
                        paper_id="10_FigTest",
                        source_file="paper.pdf",
                        chunk_id="paper_pdf__p001__b001",
                        page=1,
                        section="Results",
                        paragraph_index=1,
                        quote="Cohort contained 50 patients.",
                    )
                ],
            )
        ],
    )

    payload = json.dumps(
        {
            "findings": [
                {
                    "kind": "contradiction",
                    "severity": "high",
                    "related_claim_ids": [1],
                    "description": "Text states 50 patients whereas Figure 1 reports N=45.",
                    "figure_ids": ["paper_pdf__p002__page", "fake_fig_id"],
                    "table_ids": [],
                    "chunk_ids": ["paper_pdf__p001__b001"],
                    "quote": "Figure 1. Sample breakdown showing N=45.",
                }
            ],
            "claim_contradictions": [
                {
                    "claim_id": 1,
                    "rationale": "Figure 1 label states N=45, conflicting with N=50 in text.",
                    "figure_ids": ["paper_pdf__p002__page"],
                    "table_ids": [],
                    "chunk_ids": ["paper_pdf__p001__b001"],
                    "quote": "Figure 1. Sample breakdown showing N=45.",
                }
            ],
            "documented_problems": ["Sample size mismatch between text (50) and Figure 1 (45)."],
            "missing_information": ["No exclusion criteria explaining missing 5 patients."],
        }
    )

    client = GeminiClient(settings=AuditorSettings(GEMINI_API_KEY="dummy"))
    client._client = SimpleNamespace(models=_SequentialModels([payload]))  # type: ignore[assignment]

    out_dir = tmp_path / "outputs"
    res = audit_figures_and_tables(ingested, claims, client, out_dir)
    assert res.inspected_figure_ids == ["paper_pdf__p002__page"]
    assert len(res.claim_contradictions) == 1
    assert [c.figure_id for c in res.findings[0].citations if c.figure_id] == [
        "paper_pdf__p002__page"
    ]
    assert (out_dir / "10_FigTest" / "figure_table_audit.json").is_file()


def test_validate_dossier_blocks_invalid_citations_and_missing_sections(tmp_path: Path) -> None:
    """Deterministic validator rejects missing sections and fabricated citation pointers."""
    ingested = IngestedPaper(
        paper_id="20_ValTest",
        paper_dir=str(tmp_path),
        primary_pdf="paper.pdf",
        chunks=[
            DocumentChunk(
                chunk_id="paper_pdf__p001__b001",
                paper_id="20_ValTest",
                source_file="paper.pdf",
                page=1,
                section="Abstract",
                paragraph_index=1,
                text="We tested 10 samples.",
            )
        ],
    )
    dossier = PaperDossier(
        paper_id="20_ValTest",
        summary="Short valid summary under limit.",
        main_claims=[
            Claim(
                claim_id=1,
                claim_text="Tested 10 samples.",
                claim_type="quantitative",
                reported_values=["10"],
                citations=[],
            )
        ],
        evidence_check=[
            EvidenceAssessment(
                claim_id=1,
                verdict="Verified",
                rationale="Verified.",
                citations=[
                    Citation(
                        paper_id="20_ValTest",
                        source_file="paper.pdf",
                        chunk_id="nonexistent_chunk_id",
                        page=1,
                    )
                ],
            )
        ],
        data_and_code_check=DataAndCodeCheck(),
        reporting_gaps=ReportingGaps(),
        questions_for_authors=["Why is data missing?"],
        recommendation=EditorialRecommendation(
            decision="Minor revision",
            confidence="Medium",
            justification="Needs data clarification.",
        ),
    )
    md = render_dossier_markdown(dossier)
    with pytest.raises(DossierValidationError, match="non-existent chunk_id"):
        validate_dossier(dossier, md, ingested)

    # Valid citation passes once fixed, unless a mandatory section is stripped
    dossier.evidence_check[0].citations[0].chunk_id = "paper_pdf__p001__b001"
    good_md = render_dossier_markdown(dossier)
    validate_dossier(dossier, good_md, ingested)

    wrong_page = dossier.model_copy(deep=True)
    wrong_page.evidence_check[0].citations[0].page = 2
    with pytest.raises(DossierValidationError, match="citation coordinates"):
        validate_dossier(wrong_page, render_dossier_markdown(wrong_page), ingested)

    bare_file = dossier.model_copy(deep=True)
    bare_file.evidence_check[0].citations[0].chunk_id = None
    bare_file.evidence_check[0].citations[0].page = None
    with pytest.raises(DossierValidationError, match="zero valid index citations"):
        validate_dossier(bare_file, render_dossier_markdown(bare_file), ingested)

    fabricated = dossier.model_copy(deep=True)
    fabricated.evidence_check[0].citations[0].quote = "All 100 results matched."
    with pytest.raises(DossierValidationError, match="quote does not appear"):
        validate_dossier(fabricated, render_dossier_markdown(fabricated), ingested)

    page_only = fabricated.model_copy(deep=True)
    page_only.evidence_check[0].citations[0].chunk_id = None
    with pytest.raises(DossierValidationError, match="quote does not appear"):
        validate_dossier(page_only, render_dossier_markdown(page_only), ingested)

    repeated = dossier.model_copy(deep=True)
    repeated.evidence_check.append(repeated.evidence_check[0])
    with pytest.raises(DossierValidationError, match="Duplicate"):
        validate_dossier(repeated, render_dossier_markdown(repeated), ingested)

    inline = good_md.replace("## 6. Questions", "prefix ## 6. Questions")
    with pytest.raises(DossierValidationError, match="Missing mandatory section"):
        validate_dossier(dossier, inline, ingested)

    broken_md = good_md.replace("## 6. Questions for the authors", "## Questions")
    with pytest.raises(DossierValidationError, match="Missing mandatory section"):
        validate_dossier(dossier, broken_md, ingested)


def test_write_dossier_compresses_long_summary_and_collection_detects_shared_hash(
    tmp_path: Path,
) -> None:
    """Module 5 auto-compresses >150-word summaries; Module 6 flags identical SHA-256 files."""
    out_dir = tmp_path / "outputs"
    shared_bytes = b"shared_cohort_id,val\n1,0.5\n"

    p1_dir = tmp_path / "01_Study_A"
    (p1_dir / "data").mkdir(parents=True)
    (p1_dir / "data" / "shared.csv").write_bytes(shared_bytes)
    ing1 = ingest_paper_folder(p1_dir, out_dir)

    p2_dir = tmp_path / "02_Study_B"
    (p2_dir / "data").mkdir(parents=True)
    (p2_dir / "data" / "cohort.csv").write_bytes(shared_bytes)
    ing2 = ingest_paper_folder(p2_dir, out_dir)

    claims1 = ClaimExtractionResult(
        paper_id="01_Study_A",
        summary_draft="Draft.",
        claims=[
            Claim(
                claim_id=1,
                claim_text="Total rows equal 1.",
                claim_type="quantitative",
                reported_values=["1"],
                citations=[
                    Citation(
                        paper_id="01_Study_A",
                        source_file="data/shared.csv",
                        quote="1 row",
                    )
                ],
            )
        ],
    )
    repro1 = ReproducibilityAuditResult(
        paper_id="01_Study_A",
        assessments=[
            EvidenceAssessment(
                claim_id=1,
                verdict="Cannot be assessed",
                rationale="Pending external clinical table.",
                citations=claims1.claims[0].citations,
                missing_evidence="Clinical outcomes CSV",
            )
        ],
    )
    fig1 = FigureTableAuditResult(paper_id="01_Study_A")

    too_long_summary = " ".join(["biomarker"] * 165)
    dossier_payload = json.dumps(
        {
            "summary": too_long_summary,
            "documented_problems": [],
            "missing_information": ["Clinical outcomes file absent."],
            "questions_for_authors": ["Could you share clinical outcomes?"],
            "decision": "Accept",
            "confidence": "High",
            "justification": "Primary endpoints cannot be reproduced without clinical outcomes.",
        }
    )
    compressed_payload = json.dumps(
        {"summary": "Study A evaluated a single shared cohort row without clinical outcomes."}
    )
    collection_payload = json.dumps(
        {
            "contradictory_findings": ["Study A reports positive trend while Study B is inconclusive."],
            "shared_datasets_or_domains": ["Both studies analyze the same underlying CSV file."],
            "additional_evidence_needed": ["Participant-level clinical labels across both studies."],
            "executive_overview": "Cross-paper synthesis highlights shared data and missing outcomes.",
        }
    )

    client = GeminiClient(settings=AuditorSettings(GEMINI_API_KEY="dummy"))
    client._client = SimpleNamespace(  # type: ignore[assignment]
        models=_SequentialModels([dossier_payload, compressed_payload, collection_payload])
    )

    dossier1, md_path1 = write_dossier(ing1, claims1, repro1, fig1, client, out_dir)
    assert len(dossier1.summary.split()) <= 150
    assert dossier1.recommendation.decision == "Major revision"
    assert md_path1.is_file()

    dossier2 = PaperDossier(
        paper_id=ing2.paper_id,
        summary="Study B examined the same shared cohort table.",
        main_claims=claims1.claims,
        evidence_check=[
            EvidenceAssessment(
                claim_id=1,
                verdict="Cannot be assessed",
                rationale="Pending labels.",
                citations=[],
            )
        ],
        data_and_code_check=DataAndCodeCheck(),
        reporting_gaps=ReportingGaps(),
        questions_for_authors=["Please release cohort labels."],
        recommendation=EditorialRecommendation(
            decision="Major revision",
            confidence="Medium",
            justification="Missing labels.",
        ),
    )

    col_summary, col_md_path = synthesize_collection([dossier1, dossier2], client, out_dir)
    assert len(col_summary.shared_file_hashes) == 1
    assert "01_Study_A/data/shared.csv" in col_summary.shared_file_hashes[0]
    assert "02_Study_B/data/cohort.csv" in col_summary.shared_file_hashes[0]
    assert col_md_path.is_file()
    assert "## Contradictory Findings Across Studies" in col_md_path.read_text(encoding="utf-8")


def _make_tiny_pdf(path: Path, text: str) -> None:
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((50, 60), "RESULTS", fontsize=14)
    page.insert_text((50, 90), text, fontsize=10)
    doc.save(str(path))
    doc.close()


def test_cli_run_end_to_end_pipeline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Unified 'paper-auditor run' executes Modules 1-6 and writes telemetry."""
    collection_dir = tmp_path / "papers"
    for pid, txt in (
        ("01_Alpha", "Sample count was 2 with sum 30."),
        ("02_Beta", "Sample count was 2 with sum 40."),
    ):
        pdir = collection_dir / pid
        (pdir / "data").mkdir(parents=True)
        _make_tiny_pdf(pdir / "paper.pdf", txt)
        (pdir / "data" / "vals.csv").write_text("n\n10\n20\n", encoding="utf-8")

    # Queued responses: for 2 papers (claims, repro_plan, fig_audit, dossier) x2 + collection (1)
    paper1_claims = json.dumps(
        {
            "summary_draft": "Alpha tested 2 values summing to 30.",
            "claims": [
                {
                    "claim_text": "Sum of n is 30.",
                    "claim_type": "quantitative",
                    "reported_values": ["30"],
                    "chunk_ids": ["paper_pdf__p001__b002"],
                    "table_ids": [],
                    "figure_ids": [],
                    "exact_quote": "Sample count was 2 with sum 30.",
                }
            ],
        }
    )
    repro_plan = json.dumps(
        {
            "verifiable_claim_ids": [1],
            "unassessable_claims": [],
            "verification_script": (
                "import json, os, pandas as pd\n"
                "from pathlib import Path\n"
                "df = pd.read_csv(Path(os.environ['PAPER_DIR']) / 'data' / 'vals.csv')\n"
                "s = int(df['n'].sum())\n"
                "res = {'1': {'status': 'verified' if s == 30 else 'contradicted', "
                "'recomputed': {'sum': s}, 'reported': {'sum': 30}, "
                "'source_files': ['data/vals.csv'], 'evidence_basis': 'recomputed', "
                "'source_locations': [{'source_file': 'data/vals.csv', 'sheet': 'default', "
                "'data_rows': [1, 2], 'columns': ['n']}], 'notes': f'sum={s}'}}\n"
                "print('__AUDIT_JSON_START__')\n"
                "print(json.dumps(res))\n"
                "print('__AUDIT_JSON_END__')\n"
            ),
            "not_executed_artifacts": [],
        }
    )
    fig_audit = json.dumps(
        {
            "findings": [],
            "claim_contradictions": [],
            "documented_problems": [],
            "missing_information": [],
        }
    )
    dossier_resp = json.dumps(
        {
            "summary": "This study analyzed two rows whose values summed to 30.",
            "documented_problems": [],
            "missing_information": ["No external validation cohort."],
            "questions_for_authors": ["Can you share external validation results?"],
            "decision": "Minor revision",
            "confidence": "High",
            "justification": "Calculations match CSV data.",
        }
    )
    paper2_claims = paper1_claims.replace("30", "40")
    repro_plan_2 = repro_plan.replace("30", "40")
    collection_resp = json.dumps(
        {
            "contradictory_findings": ["02_Beta claims sum 40 while data/vals.csv sums to 30."],
            "shared_datasets_or_domains": ["Both papers share identical vals.csv SHA-256."],
            "additional_evidence_needed": ["Corrected dataset for 02_Beta."],
            "executive_overview": "01_Alpha reproduced; 02_Beta contradicted.",
        }
    )

    queued = _SequentialModels(
        [
            paper1_claims,
            repro_plan,
            fig_audit,
            dossier_resp,
            paper2_claims,
            repro_plan_2,
            json.dumps({"checks": [{
                "claim_id": 1,
                "equivalent": True,
                "chunk_id": "paper_pdf__p001__b002",
                "exact_quote": "sum 40",
                "reason": "The code sums the same two rows specified in the paper.",
            }]}),
            fig_audit,
            dossier_resp,
            collection_resp,
        ]
    )
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-key")
    monkeypatch.setenv("SANDBOX_USE_DOCKER", "false")
    monkeypatch.setattr(
        GeminiClient,
        "_get_client",
        lambda self: SimpleNamespace(models=queued),
    )

    out_dir = tmp_path / "out"
    rc = cli_main(["run", str(collection_dir), "--out", str(out_dir)])
    assert rc == 0
    assert (out_dir / "01_Alpha" / "dossier.md").is_file()
    assert (out_dir / "02_Beta" / "dossier.md").is_file()
    assert (out_dir / "collection_summary.md").is_file()
    assert (out_dir / "run_report.json").is_file()

    d1 = PaperDossier.model_validate_json((out_dir / "01_Alpha" / "dossier.json").read_text("utf-8"))
    d2 = PaperDossier.model_validate_json((out_dir / "02_Beta" / "dossier.json").read_text("utf-8"))
    assert d1.evidence_check[0].verdict == "Verified"
    assert d2.evidence_check[0].verdict == "Contradicted"


def test_reporting_gaps_semantic_dedupe_and_claim_grouping() -> None:
    """Near-paraphrase problems collapse cleanly and shared claim gaps group into ranges."""
    deduped = _dedupe_semantic(
        [
            "In Figure 1, Panel A, the curves are incorrect relative to the y axis, requiring an erratum correction.",
            "Figure 1, Panel A, contains incorrect curve plotting relative to the y-axis.",
            "Table 2 has a wrong footnote symbol.",
        ]
    )
    assert len(deduped) == 2

    grouped = _compact_claim_missing_entries(
        [
            EvidenceAssessment(
                claim_id=2,
                verdict="Cannot be assessed",
                rationale="Missing raw matrix.",
                missing_evidence="Raw cohort data missing.",
            ),
            EvidenceAssessment(
                claim_id=3,
                verdict="Cannot be assessed",
                rationale="Missing raw matrix.",
                missing_evidence="Raw cohort data missing",
            ),
            EvidenceAssessment(
                claim_id=4,
                verdict="Cannot be assessed",
                rationale="Missing raw matrix.",
                missing_evidence="Raw cohort data missing.",
            ),
            EvidenceAssessment(
                claim_id=6,
                verdict="Verified",
                rationale="OK.",
            ),
        ]
    )
    assert grouped == ["Claims 2-4: Raw cohort data missing."]

def test_cli_ignores_collection_extras_and_rejects_output_inside_paper(tmp_path: Path) -> None:
    from paper_auditor.cli import _resolve_paper_dirs, main

    collection = tmp_path / "collection"
    study = collection / "study"
    study.mkdir(parents=True)
    (study / "article.pdf").touch()
    (collection / "output").mkdir()
    (collection / "author_correction.pdf").touch()
    assert _resolve_paper_dirs(collection) == [study]
    assert main(["ingest", str(study), "--out", str(study / "generated")]) == 1
    assert not (study / "generated").exists()
    assert main(["ingest", str(study), "--out", str(collection)]) == 1
    assert not (study / "ingested_paper.json").exists()

def test_full_run_attempts_later_papers_and_reports_partial_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from paper_auditor import cli

    target = tmp_path / "papers"
    for name in ("a", "b"):
        folder = target / name
        folder.mkdir(parents=True)
        (folder / "paper.pdf").touch()
    attempted = []

    def broken_ingest(path: Path, *_args, **_kwargs):
        attempted.append(path.name)
        if path.name == "a":
            raise RuntimeError("Fixture parser failed")
        raise OSError("Fixture read failed")

    monkeypatch.setattr(cli, "ingest_paper_folder", broken_ingest)

    def unavailable_collection(*_args, **_kwargs):
        raise cli.LLMQuotaOrTransportError("Fixture provider unavailable")

    monkeypatch.setattr(cli, "synthesize_collection", unavailable_collection)
    out = tmp_path / "out"
    assert cli.main(["run", str(target), "--out", str(out)]) == 1
    assert attempted == ["a", "b"]
    for name in ("a", "b"):
        dossier = PaperDossier.model_validate_json((out / name / "dossier.json").read_text("utf-8"))
        assert dossier.main_claims == []
        assert "partial" in dossier.summary.lower()

    report = json.loads((out / "run_report.json").read_text(encoding="utf-8"))
    assert set(report["paper_errors"]) == {"a", "b"}
    assert (out / "collection_summary.md").is_file()
    assert report["collection_error"]

def test_visual_discrepancy_does_not_override_a_recomputation() -> None:
    from paper_auditor.dossier_writer import _merge_assessments_and_checks
    from paper_auditor.schemas import ClaimVisualUpdate

    claim = Claim(claim_id=1, claim_text="The total is 30.", claim_type="quantitative")
    observed = EvidenceAssessment(claim_id=1, verdict="Verified", rationale="CSV sums to 30.")
    repro = ReproducibilityAuditResult(paper_id="fixture", assessments=[observed])
    visual = FigureTableAuditResult(
        paper_id="fixture",
        claim_contradictions=[ClaimVisualUpdate(claim_id=1, rationale="The plot appears to show 40.")],
    )
    merged, checks = _merge_assessments_and_checks([claim], repro, visual)
    assert observed.verdict == "Verified"
    assert merged[0].verdict == "Cannot be assessed"
    assert "CSV sums to 30" in merged[0].rationale
    assert checks.not_executed[0].status == "not_executed"


def test_collection_cover_pdf_does_not_hide_child_papers(tmp_path: Path) -> None:
    from paper_auditor.cli import _resolve_paper_dirs

    (tmp_path / "cover.pdf").touch()
    paths = [tmp_path / name for name in ("astronomy", "economics")]
    for path in paths:
        path.mkdir()
        (path / "article.PDF").touch()
    assert _resolve_paper_dirs(tmp_path) == paths
