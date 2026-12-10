"""Module 2: Verifiable claim extractor grounded in exact ingested paper coordinates."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from paper_auditor.llm_client import GeminiClient
from paper_auditor.schemas import (
    Citation,
    Claim,
    ClaimExtractionResult,
    DocumentChunk,
    ExtractedFigure,
    ExtractedTable,
    IngestedPaper,
    grounded_quote,
)

_MAX_CONTEXT_CHARS = 85_000
_MAX_OCR_ATTACHMENTS = 8
_MAX_CHUNK_EXCERPT = 1800


class _RawClaim(BaseModel):
    """LLM intermediate claim schema prior to deterministic coordinate resolution."""

    claim_text: str
    claim_type: Literal["quantitative", "statistical", "methodological", "qualitative"]
    reported_values: list[str] = Field(default_factory=list)
    chunk_ids: list[str] = Field(default_factory=list)
    table_ids: list[str] = Field(default_factory=list)
    figure_ids: list[str] = Field(default_factory=list)
    exact_quote: str = ""


class _RawClaimExtraction(BaseModel):
    """LLM intermediate extraction response for one paper."""

    summary_draft: str
    claims: list[_RawClaim] = Field(default_factory=list)


def _norm_tokens(text: str) -> set[str]:
    return {tok for tok in re.findall(r"[a-z0-9]+", text.lower()) if len(tok) >= 3}


def _is_bibliography_section(section: str) -> bool:
    low = section.strip().lower()
    return low.startswith(("reference", "bibliography"))


def _build_indexed_prompt(ingested: IngestedPaper) -> tuple[str, list[Path]]:
    """Build a coordinate-tagged prompt within budget plus any scanned OCR page images."""
    lines: list[str] = [
        f"PAPER_ID: {ingested.paper_id}",
        f"PRIMARY_PDF: {ingested.primary_pdf or 'none'}",
        "",
        "=== INDEXED TEXT CHUNKS ===",
    ]
    used_chars = sum(len(x) + 1 for x in lines)

    def _priority_key(chunk: DocumentChunk) -> tuple[int, int, int]:
        if chunk.source_file == "README.md":
            return (0, 0, chunk.paragraph_index)
        if chunk.source_file == ingested.primary_pdf:
            return (1, chunk.page or 0, chunk.paragraph_index)
        low = chunk.source_file.lower()
        if "reporting" in low:
            return (2, chunk.page or 0, chunk.paragraph_index)
        return (3, chunk.page or 0, chunk.paragraph_index)

    included_chunks = 0
    for chunk in sorted(ingested.chunks, key=_priority_key):
        if (
            chunk.source_file == ingested.primary_pdf
            and (chunk.page or 0) > 2
            and _is_bibliography_section(chunk.section)
        ):
            continue
        page_label = f"p.{chunk.page}" if chunk.page is not None else "n/a"
        entry = (
            f"[{chunk.chunk_id} | {chunk.source_file} | {page_label} | "
            f"sec={chunk.section} | para={chunk.paragraph_index}] {chunk.text[:_MAX_CHUNK_EXCERPT]}"
        )
        if used_chars + len(entry) + 1 > _MAX_CONTEXT_CHARS - 15_000:
            continue
        lines.append(entry)
        used_chars += len(entry) + 1
        included_chunks += 1
    lines.append(f"Indexed text blocks included: {included_chunks} of {len(ingested.chunks)}.")

    if ingested.tables:
        lines.append("\n=== EXTRACTED PDF TABLES ===")
        for tbl in ingested.tables:
            cap = f" Caption: {tbl.caption}" if tbl.caption else ""
            entry = f"[{tbl.table_id} | {tbl.source_file} | p.{tbl.page}]{cap}\n{tbl.markdown}"
            if used_chars + len(entry) + 1 > _MAX_CONTEXT_CHARS - 3_000:
                break
            lines.append(entry)
            used_chars += len(entry) + 1

    if ingested.figures:
        lines.append("\n=== EXTRACTED FIGURES ===")
        for fig in ingested.figures:
            cap = fig.caption or "(no caption matched)"
            entry = f"[{fig.figure_id} | {fig.source_file} | p.{fig.page} | {fig.kind}] {cap}"
            if used_chars + len(entry) + 1 > _MAX_CONTEXT_CHARS:
                break
            lines.append(entry)
            used_chars += len(entry) + 1

    # Attach rendered images for pages lacking embedded text so OCR-only claims are not missed.
    ocr_pages: set[int] = set()
    for rep in ingested.pdf_reports:
        if rep.source_file == ingested.primary_pdf:
            ocr_pages.update(rep.needs_ocr_pages)

    ocr_images: list[Path] = []
    selected_pages: set[int] = set()
    for fig in sorted(ingested.figures, key=lambda f: (f.kind != "page_render", f.page)):
        if (
            fig.source_file != ingested.primary_pdf
            or fig.page not in ocr_pages
            or fig.page in selected_pages
        ):
            continue
        img_path = Path(fig.image_path)
        if img_path.is_file():
            ocr_images.append(img_path)
            selected_pages.add(fig.page)
            if len(ocr_images) >= _MAX_OCR_ATTACHMENTS:
                break
    if ocr_pages:
        lines.append(
            f"Scanned pages attached: {sorted(selected_pages)}. "
            f"Scanned pages unavailable for this request: {sorted(ocr_pages - selected_pages)}."
        )

    instruction = (
        "Extract the 8 to 14 most important verifiable claims from the paper above.\n"
        "Rules:\n"
        "1. Prioritize quantitative and statistical claims (sample sizes, metrics, AUC/C-statistics, "
        "odds/hazard ratios, percentages, allele frequencies, p-values, confidence intervals, medians).\n"
        "2. Also include key methodological or cohort-design claims needed for reproducibility. "
        "Separate quantities with different data requirements into individually testable claims "
        "when the cited source supports each one directly. For example, separate the number "
        "of aggregated periods from the number of original records. Keep denominator and cohort "
        "qualifiers attached to the relevant claim.\n"
        "3. Every claim MUST cite exact chunk_ids, table_ids, or figure_ids from the headers above, "
        "plus an exact_quote verbatim from the source.\n"
        "4. Also write summary_draft (<= 120 words) stating what the study claims, strictly grounded "
        "in the indexed text without adding external claims.\n"
    )
    return instruction + "\n" + "\n".join(lines), ocr_images


def _fallback_find_chunk(quote: str, claim_text: str, chunks: list[DocumentChunk]) -> DocumentChunk | None:
    """Recover an authentic DocumentChunk when an LLM slightly misspells an ID."""
    probe = re.sub(r"\s+", " ", quote.strip()).lower()
    if len(probe) >= 20:
        snippet = probe[:80]
        for ch in chunks:
            if snippet in ch.text.lower():
                return ch

    target_tokens = _norm_tokens(quote or claim_text)
    if len(target_tokens) < 3:
        return None
    best_chunk: DocumentChunk | None = None
    best_score = 0.0
    for ch in chunks:
        ch_tokens = _norm_tokens(ch.text)
        if not ch_tokens:
            continue
        overlap = len(target_tokens & ch_tokens) / len(target_tokens)
        if overlap > best_score:
            best_score = overlap
            best_chunk = ch
    return best_chunk if best_score >= 0.55 else None


def _resolve_citations(
    raw: _RawClaim,
    ingested: IngestedPaper,
    chunk_map: dict[str, DocumentChunk],
    table_map: dict[str, ExtractedTable],
    figure_map: dict[str, ExtractedFigure],
) -> list[Citation]:
    """Bind raw LLM references strictly to verified ingested coordinates."""
    citations: list[Citation] = []
    seen_keys: set[tuple[str | None, str | None, str | None]] = set()
    quote = raw.exact_quote.strip()[:350]

    for cid in raw.chunk_ids:
        ch = chunk_map.get(cid)
        if ch is None:
            continue
        key: tuple[str | None, str | None, str | None] = (ch.chunk_id, None, None)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        citations.append(
            Citation(
                paper_id=ingested.paper_id,
                source_file=ch.source_file,
                chunk_id=ch.chunk_id,
                page=ch.page,
                section=ch.section,
                paragraph_index=ch.paragraph_index,
                quote=grounded_quote(quote, ch.text),
            )
        )

    for tid in raw.table_ids:
        tbl = table_map.get(tid)
        if tbl is None:
            continue
        key = (None, tbl.table_id, None)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        citations.append(
            Citation(
                paper_id=ingested.paper_id,
                source_file=tbl.source_file,
                page=tbl.page,
                table_id=tbl.table_id,
                quote=grounded_quote(quote, "\n".join([tbl.caption or "", tbl.markdown])),
            )
        )

    for fid in raw.figure_ids:
        fig = figure_map.get(fid)
        if fig is None:
            continue
        key = (None, None, fig.figure_id)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        citations.append(
            Citation(
                paper_id=ingested.paper_id,
                source_file=fig.source_file,
                page=fig.page,
                figure_id=fig.figure_id,
                quote=grounded_quote(quote, fig.caption or ""),
            )
        )

    if not citations:
        matched = _fallback_find_chunk(raw.exact_quote, raw.claim_text, ingested.chunks)
        if matched is not None:
            citations.append(
                Citation(
                    paper_id=ingested.paper_id,
                    source_file=matched.source_file,
                    chunk_id=matched.chunk_id,
                    page=matched.page,
                    section=matched.section,
                    paragraph_index=matched.paragraph_index,
                    quote=grounded_quote(quote, matched.text),
                )
            )

    return citations


def extract_claims(
    ingested: IngestedPaper,
    llm_client: GeminiClient,
    output_root: Path,
) -> ClaimExtractionResult:
    """Extract numbered verifiable claims with verified coordinate citations."""
    prompt, ocr_images = _build_indexed_prompt(ingested)
    raw_result = llm_client.generate_structured(
        stage="claim_extract",
        prompt=prompt,
        response_model=_RawClaimExtraction,
        system_instruction=(
            "You are a precision scientific claims extractor. Never invent numbers, metrics, "
            "or chunk_ids that are not present in the provided indexed paper."
        ),
        images=ocr_images or None,
        model=llm_client.settings.gemini_fast_model,
        paper_id=ingested.paper_id,
    )

    chunk_map = {ch.chunk_id: ch for ch in ingested.chunks}
    table_map = {tbl.table_id: tbl for tbl in ingested.tables}
    figure_map = {fig.figure_id: fig for fig in ingested.figures}

    claims: list[Claim] = []
    for idx, raw_claim in enumerate(raw_result.claims, start=1):
        citations = _resolve_citations(raw_claim, ingested, chunk_map, table_map, figure_map)
        claims.append(
            Claim(
                claim_id=idx,
                claim_text=raw_claim.claim_text.strip(),
                claim_type=raw_claim.claim_type,
                reported_values=[v.strip() for v in raw_claim.reported_values if v.strip()],
                citations=citations,
            )
        )

    result = ClaimExtractionResult(
        paper_id=ingested.paper_id,
        summary_draft=raw_result.summary_draft.strip(),
        claims=claims,
    )

    out_path = output_root.resolve() / ingested.paper_id / "claims.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(result.model_dump(mode="json"), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return result
