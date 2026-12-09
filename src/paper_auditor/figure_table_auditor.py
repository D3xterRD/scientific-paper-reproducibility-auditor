"""Module 4: Multimodal figure, table, and internal consistency auditor."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from paper_auditor.llm_client import GeminiClient
from paper_auditor.schemas import (
    Citation,
    ClaimExtractionResult,
    ClaimVisualUpdate,
    ConsistencyFinding,
    DocumentChunk,
    ExtractedFigure,
    ExtractedTable,
    FigureTableAuditResult,
    IngestedPaper,
    grounded_quote,
)

_MAX_FIGURES_TO_ATTACH = 8
_MAX_PROMPT_CHARS = 55_000


class _RawFinding(BaseModel):
    kind: Literal["contradiction", "consistency_verified", "reporting_issue", "ocr_clarification"]
    severity: Literal["high", "medium", "low"] = "medium"
    related_claim_ids: list[int] = Field(default_factory=list)
    description: str
    figure_ids: list[str] = Field(default_factory=list)
    table_ids: list[str] = Field(default_factory=list)
    chunk_ids: list[str] = Field(default_factory=list)
    quote: str = ""


class _RawContradictionUpdate(BaseModel):
    claim_id: int = Field(ge=1)
    rationale: str
    figure_ids: list[str] = Field(default_factory=list)
    table_ids: list[str] = Field(default_factory=list)
    chunk_ids: list[str] = Field(default_factory=list)
    quote: str = ""


class _RawFigureTableAudit(BaseModel):
    findings: list[_RawFinding] = Field(default_factory=list)
    claim_contradictions: list[_RawContradictionUpdate] = Field(default_factory=list)
    documented_problems: list[str] = Field(default_factory=list)
    missing_information: list[str] = Field(default_factory=list)


def _select_priority_figures(ingested: IngestedPaper) -> list[tuple[ExtractedFigure, Path]]:
    """Choose the highest-signal figures (captioned primary pages, OCR pages, then others)."""
    ocr_pages: set[int] = set()
    for rep in ingested.pdf_reports:
        if rep.source_file == ingested.primary_pdf:
            ocr_pages.update(rep.needs_ocr_pages)

    def _sort_key(fig: ExtractedFigure) -> tuple[int, int, int, str]:
        is_primary = 0 if fig.source_file == ingested.primary_pdf else 1
        has_cap = 0 if fig.caption else 1
        is_ocr = 0 if fig.page in ocr_pages else 1
        return (is_primary, min(has_cap, is_ocr), fig.page, fig.figure_id)

    selected: list[tuple[ExtractedFigure, Path]] = []
    for fig in sorted(ingested.figures, key=_sort_key):
        path = Path(fig.image_path)
        if not path.is_file():
            continue
        selected.append((fig, path))
        if len(selected) >= _MAX_FIGURES_TO_ATTACH:
            break
    return selected


def _build_audit_prompt(
    ingested: IngestedPaper,
    claims_result: ClaimExtractionResult,
    selected_figs: list[tuple[ExtractedFigure, Path]],
) -> str:
    """Assemble claims, extracted tables, and figure labels."""
    parts: list[str] = [f"PAPER_ID: {ingested.paper_id}", "", "=== NUMBERED CLAIMS ==="]
    for c in claims_result.claims:
        parts.append(
            f"{c.claim_id}. [{c.claim_type}] {c.claim_text} | reported_values={c.reported_values}"
        )

    if ingested.tables:
        parts.append("\n=== EXTRACTED PDF TABLES ===")
        for tbl in ingested.tables:
            cap = f" Caption: {tbl.caption}" if tbl.caption else ""
            block = f"[{tbl.table_id} | {tbl.source_file} | p.{tbl.page}]{cap}\n{tbl.markdown}"
            if sum(len(p) for p in parts) + len(block) > _MAX_PROMPT_CHARS - 15_000:
                break
            parts.append(block)

    # Include reporting summaries, README, and caption chunks for cross-checks.
    parts.append("\n=== REPORTING SUMMARIES & CAPTIONS ===")
    for ch in ingested.chunks:
        low_src = ch.source_file.lower()
        is_special = (
            ch.source_file == "README.md"
            or "reporting" in low_src
            or ch.block_kind == "caption"
        )
        if not is_special:
            continue
        pg = f"p.{ch.page}" if ch.page is not None else "n/a"
        line = f"[{ch.chunk_id} | {ch.source_file} | {pg}] {ch.text}"
        if sum(len(p) for p in parts) + len(line) > _MAX_PROMPT_CHARS - 4_000:
            break
        parts.append(line)

    if selected_figs:
        parts.append("\n=== ATTACHED FIGURE IMAGES (IN ORDER) ===")
        for idx, (fig, _) in enumerate(selected_figs, start=1):
            cap = fig.caption or "(no caption matched)"
            parts.append(
                f"Image #{idx}: [{fig.figure_id} | {fig.source_file} | p.{fig.page} | "
                f"{fig.kind}] {cap}"
            )

    parts.append(
        "\nINSTRUCTIONS:\n"
        "1. Cross-check all numbers in the numbered claims against the extracted PDF tables, "
        "attached figure images and captions. Ignore references to published corrections.\n"
        "2. Detect INTERNAL CONTRADICTIONS (e.g., text vs table/figure mismatch, "
        "mismatched denominators or sample sizes, or OCR "
        "misreads clarified by the figure image).\n"
        "3. Populate claim_contradictions ONLY when a figure or table directly "
        "contradicts a specific numbered claim.\n"
        "4. Strictly separate documented_problems (ONLY inconsistencies or "
        "design defects — NEVER expected study-design differences between assays/screens) from "
        "missing_information (unreported methods, missing raw data, or absent code/details).\n"
        "5. Every finding and contradiction MUST cite real figure_ids, table_ids, or chunk_ids "
        "from above with an exact short quote.\n"
    )
    return "\n".join(parts)


def _resolve_refs(
    *,
    paper_id: str,
    figure_ids: list[str],
    table_ids: list[str],
    chunk_ids: list[str],
    quote: str,
    fig_map: dict[str, ExtractedFigure],
    table_map: dict[str, ExtractedTable],
    chunk_map: dict[str, DocumentChunk],
) -> list[Citation]:
    """Bind raw figure/table/chunk references strictly against the ingested index."""
    cites: list[Citation] = []
    seen: set[tuple[str | None, str | None, str | None]] = set()
    trimmed_quote = quote.strip()[:300]

    for fid in figure_ids:
        fig = fig_map.get(fid)
        if fig is None or (None, None, fid) in seen:
            continue
        seen.add((None, None, fid))
        cites.append(
            Citation(
                paper_id=paper_id,
                source_file=fig.source_file,
                page=fig.page,
                figure_id=fig.figure_id,
                quote=grounded_quote(trimmed_quote, fig.caption or ""),
            )
        )

    for tid in table_ids:
        tbl = table_map.get(tid)
        if tbl is None or (None, tid, None) in seen:
            continue
        seen.add((None, tid, None))
        cites.append(
            Citation(
                paper_id=paper_id,
                source_file=tbl.source_file,
                page=tbl.page,
                table_id=tbl.table_id,
                quote=grounded_quote(trimmed_quote, "\n".join([tbl.caption or "", tbl.markdown])),
            )
        )

    for cid in chunk_ids:
        ch = chunk_map.get(cid)
        if ch is None or (cid, None, None) in seen:
            continue
        seen.add((cid, None, None))
        cites.append(
            Citation(
                paper_id=paper_id,
                source_file=ch.source_file,
                chunk_id=ch.chunk_id,
                page=ch.page,
                section=ch.section,
                paragraph_index=ch.paragraph_index,
                quote=grounded_quote(trimmed_quote, ch.text),
            )
        )

    return cites


def audit_figures_and_tables(
    ingested: IngestedPaper,
    claims_result: ClaimExtractionResult,
    llm_client: GeminiClient,
    output_root: Path,
) -> FigureTableAuditResult:
    """Perform multimodal cross-checking of text claims against figures, tables, and errata."""
    selected = _select_priority_figures(ingested)
    prompt = _build_audit_prompt(ingested, claims_result, selected)
    images = [path for _, path in selected]

    raw = llm_client.generate_structured(
        stage="figure_table_audit",
        prompt=prompt,
        response_model=_RawFigureTableAudit,
        system_instruction=(
            "You are a multimodal scientific figure and table auditor. Report only "
            "discrepancies and consistencies directly observed in the provided "
            "tables, figures, and chunks."
        ),
        images=images or None,
        model=llm_client.settings.gemini_vision_model,
        paper_id=ingested.paper_id,
    )

    fig_map = {f.figure_id: f for f in ingested.figures}
    table_map = {t.table_id: t for t in ingested.tables}
    chunk_map = {c.chunk_id: c for c in ingested.chunks}
    valid_claim_ids = {c.claim_id for c in claims_result.claims}

    findings: list[ConsistencyFinding] = []
    for idx, rf in enumerate(raw.findings, start=1):
        cites = _resolve_refs(
            paper_id=ingested.paper_id,
            figure_ids=rf.figure_ids,
            table_ids=rf.table_ids,
            chunk_ids=rf.chunk_ids,
            quote=rf.quote,
            fig_map=fig_map,
            table_map=table_map,
            chunk_map=chunk_map,
        )
        findings.append(
            ConsistencyFinding(
                finding_id=f"fig_tbl_{idx:02d}",
                kind=rf.kind,
                severity=rf.severity,
                related_claim_ids=[cid for cid in rf.related_claim_ids if cid in valid_claim_ids],
                description=rf.description.strip(),
                citations=cites,
            )
        )

    contradictions: list[ClaimVisualUpdate] = []
    for rc in raw.claim_contradictions:
        if rc.claim_id not in valid_claim_ids:
            continue
        cites = _resolve_refs(
            paper_id=ingested.paper_id,
            figure_ids=rc.figure_ids,
            table_ids=rc.table_ids,
            chunk_ids=rc.chunk_ids,
            quote=rc.quote,
            fig_map=fig_map,
            table_map=table_map,
            chunk_map=chunk_map,
        )
        if not cites:
            continue
        contradictions.append(
            ClaimVisualUpdate(
                claim_id=rc.claim_id,
                rationale=rc.rationale.strip(),
                citations=cites,
            )
        )

    result = FigureTableAuditResult(
        paper_id=ingested.paper_id,
        inspected_figure_ids=[f.figure_id for f, _ in selected],
        findings=findings,
        claim_contradictions=contradictions,
        documented_problems=[p.strip() for p in raw.documented_problems if p.strip()],
        missing_information=[m.strip() for m in raw.missing_information if m.strip()],
    )

    out_path = output_root.resolve() / ingested.paper_id / "figure_table_audit.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(result.model_dump(mode="json"), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return result
