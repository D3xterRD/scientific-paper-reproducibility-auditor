"""Structured data contracts for the multi-stage paper reproducibility pipeline."""

from __future__ import annotations

import unicodedata
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

# ---------------------------------------------------------------------------
# Module 1: Ingestion & Indexing Contracts
# ---------------------------------------------------------------------------


class DocumentChunk(BaseModel):
    """A single indexed text block with exact structural coordinates."""

    chunk_id: str
    paper_id: str
    source_file: str
    page: int | None = None
    section: str = "Unknown"
    paragraph_index: int
    text: str
    bbox: tuple[float, float, float, float] | None = None
    block_kind: Literal["paragraph", "heading", "caption", "table_text", "readme"] = "paragraph"


class ExtractedTable(BaseModel):
    """A structured table extracted from a PDF page."""

    table_id: str
    paper_id: str
    source_file: str
    page: int
    caption: str | None = None
    headers: list[str] = Field(default_factory=list)
    rows: list[list[str]] = Field(default_factory=list)
    markdown: str = ""
    bbox: tuple[float, float, float, float] | None = None


class ExtractedFigure(BaseModel):
    """An extracted embedded figure or rendered figure page for multimodal review."""

    figure_id: str
    paper_id: str
    source_file: str
    page: int
    image_path: str
    width: int
    height: int
    kind: Literal["embedded_image", "page_render"] = "embedded_image"
    caption: str | None = None


class PdfInspectionReport(BaseModel):
    """Per-PDF extraction quality diagnostics (e.g. detecting scanned pages)."""

    source_file: str
    page_count: int
    total_chars: int
    chars_per_page: list[int] = Field(default_factory=list)
    needs_ocr_pages: list[int] = Field(default_factory=list)
    parse_error: str | None = None


class SheetSummary(BaseModel):
    """Metadata and bounded preview of a tabular dataset or Excel worksheet."""

    sheet_name: str
    n_rows: int
    data_row_count: int = 0
    trailing_note_rows: int = 0
    trailing_notes_preview: list[str] = Field(default_factory=list)
    n_cols: int
    header_row_1based: int = 1
    columns: list[str] = Field(default_factory=list)
    dtypes: dict[str, str] = Field(default_factory=dict)
    categorical_values: dict[str, list[str]] = Field(default_factory=dict)
    row_range: str = "0..0"
    sample_rows: list[dict[str, Any]] = Field(default_factory=list)


class RObjectSummary(BaseModel):
    """Metadata and bounded summary of an object stored inside an .rda/.RData file."""

    name: str
    r_type: str
    shape_or_length: str
    columns: list[str] = Field(default_factory=list)
    categorical_values: dict[str, list[str]] = Field(default_factory=dict)
    sample_preview: str = ""


FileCategory = Literal[
    "csv",
    "tsv",
    "xlsx",
    "xls",
    "rda",
    "rd_doc",
    "python_script",
    "r_script",
    "pdf",
    "markdown",
    "text",
    "json",
    "other",
]


class DataFileEntry(BaseModel):
    """Manifest entry describing any file in data/, supplements/, or paper root."""

    file_id: str
    rel_path: str
    directory_role: Literal["root", "data", "supplements", "other"]
    file_type: FileCategory
    size_bytes: int
    sha256: str
    sheets: list[SheetSummary] = Field(default_factory=list)
    r_objects: list[RObjectSummary] = Field(default_factory=list)
    line_count: int | None = None
    line_range: str | None = None
    preview_lines: list[str] = Field(default_factory=list)
    pdf_report: PdfInspectionReport | None = None
    parse_error: str | None = None


class IngestedPaper(BaseModel):
    """Complete deterministic index for a single paper folder (Module 1 output)."""

    paper_id: str
    paper_dir: str
    primary_pdf: str | None = None
    readme_text: str | None = None
    pdf_reports: list[PdfInspectionReport] = Field(default_factory=list)
    chunks: list[DocumentChunk] = Field(default_factory=list)
    tables: list[ExtractedTable] = Field(default_factory=list)
    figures: list[ExtractedFigure] = Field(default_factory=list)
    data_manifest: list[DataFileEntry] = Field(default_factory=list)
    ingest_warnings: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Downstream Pipeline Contracts (Modules 2 - 6)
# ---------------------------------------------------------------------------


def _normalized_source(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).split())


def quote_is_grounded(quote: str, source: str) -> bool:
    normalized = _normalized_source(quote)
    return bool(normalized) and normalized in _normalized_source(source)


def grounded_quote(quote: str, source: str) -> str:
    """Use a source-backed excerpt even when the model suggested unrelated text."""
    return _normalized_source(quote if quote_is_grounded(quote, source) else source[:250])


class Citation(BaseModel):
    """Exact traceable pointer into indexed paper text, tables, figures, or files."""

    paper_id: str
    source_file: str
    chunk_id: str | None = None
    page: int | None = None
    section: str | None = None
    paragraph_index: int | None = None
    table_id: str | None = None
    figure_id: str | None = None
    line_range: str | None = None
    sheet: str | None = None
    data_rows: tuple[int, int] | None = None
    columns: list[str] = Field(default_factory=list)
    object_name: str | None = None
    quote: str = ""


def location_is_indexed(cite: Citation, entry: DataFileEntry) -> bool:
    if cite.source_file != entry.rel_path or not cite.columns:
        return False
    if cite.sheet and cite.data_rows and not cite.object_name:
        first, last = cite.data_rows
        return any(
            sheet.sheet_name == cite.sheet
            and 1 <= first <= last <= sheet.data_row_count
            and set(cite.columns) <= set(sheet.columns)
            for sheet in entry.sheets
        )
    if cite.object_name and cite.sheet is None and cite.data_rows is None:
        return any(
            obj.name == cite.object_name and set(cite.columns) <= set(obj.columns)
            for obj in entry.r_objects
        )
    return False


class Claim(BaseModel):
    """Numbered verifiable claim extracted from the paper."""

    claim_id: int = Field(ge=1)
    claim_text: str
    claim_type: Literal["quantitative", "statistical", "methodological", "qualitative"]
    reported_values: list[str] = Field(default_factory=list)
    citations: list[Citation] = Field(default_factory=list)


Verdict = Literal["Verified", "Contradicted", "Cannot be assessed"]


class EvidenceAssessment(BaseModel):
    """Audit verdict for a single numbered claim."""

    claim_id: int = Field(ge=1)
    verdict: Verdict
    rationale: str
    citations: list[Citation] = Field(default_factory=list)
    recomputed_values: dict[str, Any] = Field(default_factory=dict)
    missing_evidence: str | None = None


class CheckEntry(BaseModel):
    """Single item under Data and code check."""

    target: str
    status: Literal["verified", "failed", "not_executed"]
    details: str
    script_path: str | None = None
    stdout_excerpt: str | None = None
    stderr_excerpt: str | None = None
    citations: list[Citation] = Field(default_factory=list)


class DataAndCodeCheck(BaseModel):
    """Three-state verification summary for tables, supplements, and code."""

    verified: list[CheckEntry] = Field(default_factory=list)
    failed: list[CheckEntry] = Field(default_factory=list)
    not_executed: list[CheckEntry] = Field(default_factory=list)


class ReportingGaps(BaseModel):
    """Strictly separates documented errors/issues from missing information."""

    documented_problems: list[str] = Field(default_factory=list)
    missing_information: list[str] = Field(default_factory=list)


EditorialDecision = Literal["Accept", "Minor revision", "Major revision", "Reject"]
ConfidenceLevel = Literal["High", "Medium", "Low"]


class EditorialRecommendation(BaseModel):
    """Final recommendation with explicit confidence level."""

    decision: EditorialDecision
    confidence: ConfidenceLevel
    justification: str


class PaperDossier(BaseModel):
    """Mandatory 7-section structured dossier for a single paper."""

    paper_id: str
    summary: str
    main_claims: list[Claim]
    evidence_check: list[EvidenceAssessment]
    data_and_code_check: DataAndCodeCheck
    reporting_gaps: ReportingGaps
    questions_for_authors: list[str]
    recommendation: EditorialRecommendation

    @field_validator("summary")
    @classmethod
    def summary_word_limit(cls, value: str) -> str:
        """Enforce the strict 150-word ceiling on the dossier summary."""
        words = value.split()
        if len(words) > 150:
            raise ValueError(f"Summary exceeds 150 words ({len(words)} words).")
        return value


class CollectionSummary(BaseModel):
    """Cross-paper synthesis across all audited dossiers."""

    paper_ids: list[str]
    contradictory_findings: list[str] = Field(default_factory=list)
    shared_datasets_or_domains: list[str] = Field(default_factory=list)
    shared_file_hashes: list[str] = Field(default_factory=list)
    additional_evidence_needed: list[str] = Field(default_factory=list)
    synthesis_markdown: str = ""


class ClaimExtractionResult(BaseModel):
    """Output artifact from Module 2 (claim_extractor)."""

    paper_id: str
    summary_draft: str
    claims: list[Claim] = Field(default_factory=list)


class SandboxExecutionResult(BaseModel):
    """Captured execution details from an isolated Python sandbox run."""

    mode: Literal["docker", "subprocess"]
    exit_code: int
    timed_out: bool = False
    duration_seconds: float = 0.0
    stdout: str = ""
    stderr: str = ""
    parsed_results: dict[str, Any] = Field(default_factory=dict)


class ReproducibilityAuditResult(BaseModel):
    """Output artifact from Module 3 (reproducibility_agent)."""

    paper_id: str
    assessments: list[EvidenceAssessment] = Field(default_factory=list)
    data_and_code_check: DataAndCodeCheck = Field(default_factory=DataAndCodeCheck)
    verification_script: str = ""
    sandbox_runs: list[SandboxExecutionResult] = Field(default_factory=list)
    empty_input_control: SandboxExecutionResult | None = None


class ConsistencyFinding(BaseModel):
    """Internal text vs table/figure/correction finding from Module 4."""

    finding_id: str
    kind: Literal["contradiction", "consistency_verified", "reporting_issue", "ocr_clarification"]
    severity: Literal["high", "medium", "low"] = "medium"
    related_claim_ids: list[int] = Field(default_factory=list)
    description: str
    citations: list[Citation] = Field(default_factory=list)


class ClaimVisualUpdate(BaseModel):
    """Module 4 contradiction update against an extracted claim."""

    claim_id: int = Field(ge=1)
    new_verdict: Literal["Contradicted"] = "Contradicted"
    rationale: str
    citations: list[Citation] = Field(default_factory=list)


class FigureTableAuditResult(BaseModel):
    """Output artifact from Module 4 (figure_table_auditor)."""

    paper_id: str
    inspected_figure_ids: list[str] = Field(default_factory=list)
    findings: list[ConsistencyFinding] = Field(default_factory=list)
    claim_contradictions: list[ClaimVisualUpdate] = Field(default_factory=list)
    documented_problems: list[str] = Field(default_factory=list)
    missing_information: list[str] = Field(default_factory=list)


class ModelRunRecord(BaseModel):
    """Tracks model, version, token usage, latency, and estimated cost."""

    stage: str
    paper_id: str | None = None
    provider: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    duration_seconds: float = 0.0
    estimated_cost_usd: float = 0.0


class RunReport(BaseModel):
    """Aggregated telemetry for README / Writeup Run details."""

    run_id: str
    started_at_iso: str
    finished_at_iso: str | None = None
    total_duration_seconds: float = 0.0
    total_estimated_cost_usd: float = 0.0
    paper_duration_seconds: dict[str, float] = Field(default_factory=dict)
    paper_errors: dict[str, str] = Field(default_factory=dict)
    collection_error: str | None = None
    records: list[ModelRunRecord] = Field(default_factory=list)
