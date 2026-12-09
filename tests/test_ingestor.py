"""Unit tests for schemas, configuration, telemetry, and Module 1 ingestor."""

from __future__ import annotations

import json
from pathlib import Path

import openpyxl
import pymupdf
import pytest

from paper_auditor.config import estimate_cost_usd, load_settings
from paper_auditor.ingestor import (
    _canonicalize_heading,
    _is_heading_candidate,
    ingest_paper_folder,
)
from paper_auditor.schemas import (
    DataAndCodeCheck,
    EditorialRecommendation,
    PaperDossier,
    ReportingGaps,
)
from paper_auditor.telemetry import TelemetryTracker


def _create_synthetic_pdf(path: Path) -> None:
    """Generate a multi-page synthetic PDF with headings, vector chart, and blank OCR page."""
    doc = pymupdf.open()

    # Page 1: Headings, paragraph, and vector drawing + Figure 1 caption
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text((50, 60), "ABSTRACT", fontsize=14)
    p1.insert_text((50, 90), "We evaluated 100 patients with a novel biomarker score.", fontsize=10)
    p1.insert_text((50, 130), "RESULTS", fontsize=14)
    p1.insert_text((50, 160), "Mean AUC was 0.88 across all tested cohorts.", fontsize=10)
    # Draw > 35 vector lines to simulate a chart without embedded raster images
    for i in range(40):
        p1.draw_line((60 + i * 5, 250), (60 + i * 5, 320 - (i % 10) * 5))
    p1.insert_text((50, 350), "Figure 1. Biomarker ROC curve across cohorts.", fontsize=9)

    # Page 2: Nearly blank page simulating a scanned / image-only page
    p2 = doc.new_page(width=595, height=842)
    p2.insert_text((50, 60), "Scan", fontsize=10)

    doc.save(str(path))
    doc.close()


def _create_banner_xlsx(path: Path) -> None:
    """Create an Excel workbook with a title banner row before the real column headers."""
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "S1"
    ws.append(["Supplementary Table S1: Cohort characteristics"])
    ws.append(["sample_id", "group", "auc_score"])
    ws.append(["S01", "case", 0.91])
    ws.append(["S02", "control", 0.42])
    wb.save(str(path))
    wb.close()


def test_ingest_synthetic_paper_folder(tmp_path: Path) -> None:
    """Ingestor captures PDF coordinates, vector figures, OCR flags, and heterogeneous data."""
    paper_dir = tmp_path / "99_Synthetic_Study"
    (paper_dir / "data").mkdir(parents=True)
    (paper_dir / "supplements").mkdir(parents=True)

    _create_synthetic_pdf(paper_dir / "paper.pdf")
    (paper_dir / "README.md").write_text("# Study\n\nSynthetic test corpus.\n", encoding="utf-8")
    (paper_dir / "data" / "metrics.csv").write_text("id,val\n1,0.88\n2,0.92\n", encoding="utf-8")
    _create_banner_xlsx(paper_dir / "data" / "table_s1.xlsx")
    (paper_dir / "supplements" / "run_analysis.py").write_text(
        "import pandas as pd\nprint('ok')\n", encoding="utf-8"
    )
    (paper_dir / "data" / "broken.xlsx").write_bytes(b"not-a-valid-zip-excel")

    out_dir = tmp_path / "outputs"
    tracker = TelemetryTracker(run_id="test-run")
    ingested = ingest_paper_folder(paper_dir, out_dir, tracker=tracker)

    assert ingested.paper_id == "99_Synthetic_Study"
    assert ingested.primary_pdf == "paper.pdf"
    assert any(c.section == "RESULTS" and "0.88" in c.text for c in ingested.chunks)
    assert any(c.source_file == "README.md" for c in ingested.chunks)

    # Low-text page 2 flagged for OCR and both pages rendered as figures
    assert ingested.pdf_reports[0].needs_ocr_pages == [2]
    assert len(ingested.figures) >= 2
    assert all(Path(fig.image_path).is_file() for fig in ingested.figures)

    by_rel = {entry.rel_path: entry for entry in ingested.data_manifest}
    assert by_rel["data/metrics.csv"].sheets[0].n_rows == 2
    assert by_rel["data/table_s1.xlsx"].sheets[0].columns == ["sample_id", "group", "auc_score"]
    assert by_rel["data/table_s1.xlsx"].sheets[0].n_rows == 2
    assert by_rel["supplements/run_analysis.py"].line_range == "1..2"
    assert by_rel["data/broken.xlsx"].parse_error is not None

    assert (out_dir / "99_Synthetic_Study" / "ingested_paper.json").is_file()
    report_path = tracker.write_json(out_dir / "run_report.json")
    report_data = json.loads(report_path.read_text(encoding="utf-8"))
    assert report_data["run_id"] == "test-run"
    assert report_data["records"][0]["stage"] == "ingest"


def test_dossier_summary_word_limit_enforced() -> None:
    """PaperDossier rejects summaries exceeding 150 words."""
    too_long = " ".join(["word"] * 151)
    with pytest.raises(ValueError, match="150 words"):
        PaperDossier(
            paper_id="test_paper",
            summary=too_long,
            main_claims=[],
            evidence_check=[],
            data_and_code_check=DataAndCodeCheck(),
            reporting_gaps=ReportingGaps(),
            questions_for_authors=[],
            recommendation=EditorialRecommendation(
                decision="Major revision",
                confidence="Medium",
                justification="Test",
            ),
        )


def test_settings_and_cost_estimation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Settings load safely from environment variables without hardcoded keys."""
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-env-key")
    settings = load_settings(env_path=tmp_path / "missing.env")
    assert settings.gemini_api_key == "dummy-env-key"
    assert estimate_cost_usd("gemini-3.5-flash-lite", 1_000_000, 500_000) == pytest.approx(0.30)


def test_heading_candidate_rejects_ocr_noise() -> None:
    """Heading detector rejects scanned OCR symbol artifacts while keeping real headings."""
    assert _is_heading_candidate("METHODS", 10.0, False, 10.0)
    assert _is_heading_candidate("1. Statistical Analysis", 12.5, True, 10.0)
    assert not _is_heading_candidate("S~~~~~A tv 4~~~~~~~~~~~~~~~~~~~l", 18.0, True, 10.0)
    assert not _is_heading_candidate("A B .I*#", 18.0, True, 10.0)
    assert not _is_heading_candidate("Figure 1. Survival curve.", 12.0, True, 10.0)


def test_grouped_excel_header_and_categorical_values(tmp_path: Path) -> None:
    """Ingestor skips sparse multi-row group headers and captures distinct categorical values."""
    paper_dir = tmp_path / "66_MultiHeader"
    (paper_dir / "data").mkdir(parents=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Cohorts"
    ws.append(["Model A Metrics", None, None, "Model B Metrics", None, None])
    ws.append(["patient_id", "group", "score", "pval", "adj_pval", "status"])
    ws.append(["P1", "Case", 0.91, 0.001, 0.01, "Positive"])
    ws.append(["P2", "Normal", 0.12, 0.45, 0.80, "Negative"])
    wb.save(str(paper_dir / "data" / "multi.xlsx"))
    wb.close()

    ingested = ingest_paper_folder(paper_dir, tmp_path / "out")
    sh = ingested.data_manifest[0].sheets[0]
    assert sh.header_row_1based == 2
    assert sh.columns == ["patient_id", "group", "score", "pval", "adj_pval", "status"]
    assert sh.categorical_values["group"] == ["Case", "Normal"]
    assert sh.categorical_values["status"] == ["Negative", "Positive"]


def test_trailing_footer_detection_and_heading_cleanup(tmp_path: Path) -> None:
    """Ingestor counts clean data rows separately from Excel footnotes and cleans split titles."""
    assert _canonicalize_heading("Abstr act") == "Abstract"

    paper_dir = tmp_path / "77_FooterSheet"
    (paper_dir / "data").mkdir(parents=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Table S4"
    ws.append(["Supplementary Table S4"])
    ws.append(["patient_id", "tumor_type", "stage", "result"])
    ws.append(["P1", "Normal", "I", "Negative"])
    ws.append(["P2", "Ovary", "II", "Positive"])
    ws.append(["P3", "Liver", "III", "Positive"])
    ws.append([None, None, None, None])
    ws.append(["NA: Not applicable", None, None, None])
    ws.append(["*Previously analyzed subset", None, None, None])
    wb.save(str(paper_dir / "data" / "footer.xlsx"))
    wb.close()

    ingested = ingest_paper_folder(paper_dir, tmp_path / "out")
    sh = ingested.data_manifest[0].sheets[0]
    assert sh.header_row_1based == 2
    assert sh.n_rows == 6
    assert sh.data_row_count == 3
    assert sh.trailing_note_rows == 3
    assert "NA: Not applicable" in sh.trailing_notes_preview[0]
    assert "NA: Not applicable" not in sh.categorical_values.get("patient_id", [])
    assert sh.categorical_values["tumor_type"] == ["Liver", "Normal", "Ovary"]


def test_excludes_post_publication_notices_from_evidence(tmp_path: Path) -> None:
    paper_dir = tmp_path / "paper"
    paper_dir.mkdir()
    _create_synthetic_pdf(paper_dir / "author_correction.pdf")
    _create_synthetic_pdf(paper_dir / "original_article.pdf")

    result = ingest_paper_folder(paper_dir, tmp_path / "out")

    assert result.primary_pdf == "original_article.pdf"
    assert all(chunk.source_file != "author_correction.pdf" for chunk in result.chunks)
    assert not result.data_manifest

def test_ingest_keeps_ids_unique_for_similar_supplement_names(tmp_path: Path) -> None:
    paper_dir = tmp_path / "study"
    supplements = paper_dir / "supplements"
    supplements.mkdir(parents=True)
    _create_synthetic_pdf(paper_dir / "paper.pdf")
    _create_synthetic_pdf(supplements / "dataset-a.pdf")
    _create_synthetic_pdf(supplements / "dataset_a.pdf")
    ingested = ingest_paper_folder(paper_dir, tmp_path / "output")

    assert len({item.chunk_id for item in ingested.chunks}) == len(ingested.chunks)
    assert len({item.image_path for item in ingested.figures}) == len(ingested.figures)
    assert any(item.chunk_id.startswith("paper_pdf__") for item in ingested.chunks)

def test_manifest_counts_logical_csv_records(tmp_path: Path) -> None:
    from paper_auditor.ingestor import _inspect_delimited

    data = tmp_path / "records.csv"
    data.write_text('id,note\nA,"two\nlines"\nB,plain\n', encoding="utf-8")
    assert _inspect_delimited(data, ",")[0].n_rows == 2
