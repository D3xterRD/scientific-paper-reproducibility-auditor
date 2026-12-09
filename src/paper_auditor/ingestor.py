"""Module 1: Deterministic paper, data, and supplement ingestor with exact coordinates."""

from __future__ import annotations

import csv
import hashlib
import json
import logging
import math
import re
import statistics
import time
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import numpy as np
import openpyxl
import pandas as pd
import pdfplumber
import pymupdf
import rdata
import xlrd
from openpyxl.utils.exceptions import InvalidFileException

from paper_auditor.schemas import (
    DataFileEntry,
    DocumentChunk,
    ExtractedFigure,
    ExtractedTable,
    FileCategory,
    IngestedPaper,
    PdfInspectionReport,
    RObjectSummary,
    SheetSummary,
)
from paper_auditor.telemetry import TelemetryTracker

_LOGGER = logging.getLogger(__name__)

_CAPTION_RE = re.compile(
    r"^(?:Figure|Fig\.?|Table|Extended\s+Data\s+(?:Fig\.?|Table)|"
    r"Supplementary\s+(?:Fig\.?|Figure|Table))\s+\d+",
    re.IGNORECASE,
)
_FIGURE_CAPTION_RE = re.compile(
    r"^(?:Figure|Fig\.?|Extended\s+Data\s+Fig\.?|Supplementary\s+Fig(?:ure)?\.?)\s+\d+",
    re.IGNORECASE,
)
_TABLE_CAPTION_RE = re.compile(
    r"^(?:Table|Extended\s+Data\s+Table|Supplementary\s+Table)\s+\d+",
    re.IGNORECASE,
)
_COMMON_HEADINGS = {
    "abstract",
    "summary",
    "introduction",
    "background",
    "methods",
    "materials and methods",
    "patients and methods",
    "study design",
    "statistical analysis",
    "results",
    "discussion",
    "conclusion",
    "conclusions",
    "references",
    "acknowledgments",
    "acknowledgements",
    "author contributions",
    "correction",
    "author correction",
    "reporting summary",
    "supplementary information",
    "supplementary methods",
}

_EXTENSION_MAP: dict[str, FileCategory] = {
    ".csv": "csv",
    ".tsv": "tsv",
    ".xlsx": "xlsx",
    ".xlsm": "xlsx",
    ".xls": "xls",
    ".rda": "rda",
    ".rdata": "rda",
    ".rd": "rd_doc",
    ".py": "python_script",
    ".r": "r_script",
    ".pdf": "pdf",
    ".md": "markdown",
    ".txt": "text",
    ".json": "json",
}

_EXTENSIONLESS_TEXT_NAMES = {
    "description",
    "license",
    "notice",
    "readme",
    "makefile",
    "dockerfile",
    "citation",
}

_MIN_RASTER_DIM = 120
_MIN_RASTER_AREA = 20_000
_LOW_TEXT_THRESHOLD = 50
_VECTOR_DRAWING_THRESHOLD = 35
_MAX_DRAWINGS_FOR_FIND_TABLES = 400


def _sha256_file(path: Path) -> str:
    """Compute SHA-256 hex digest in bounded memory."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(65_536):
            digest.update(chunk)
    return digest.hexdigest()


def _normalize_whitespace(text: str) -> str:
    """Collapse internal whitespace cleanly without mutating tokens."""
    return re.sub(r"\s+", " ", text).strip()


def _json_safe(value: Any) -> Any:
    """Convert numpy/pandas/datetime values into JSON-serializable Python types."""
    if value is None:
        return None
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, (float, np.floating)):
        fval = float(value)
        return None if (math.isnan(fval) or math.isinf(fval)) else fval
    if isinstance(value, (str, bytes)):
        return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value
    if pd.isna(value):
        return None
    if hasattr(value, "isoformat"):
        return str(value.isoformat())
    return str(value)


def _directory_role(rel_path: Path) -> Literal["root", "data", "supplements", "other"]:
    """Classify a file's role by its top-level folder inside the paper directory."""
    parts = rel_path.parts
    if len(parts) == 1:
        return "root"
    top = parts[0].lower()
    if top == "data":
        return "data"
    if top == "supplements":
        return "supplements"
    return "other"


def _classify_file(path: Path) -> FileCategory:
    """Determine canonical file category from extension or known filename."""
    ext_cat = _EXTENSION_MAP.get(path.suffix.lower())
    if ext_cat is not None:
        return ext_cat
    if path.name.lower() in _EXTENSIONLESS_TEXT_NAMES:
        return "text"
    return "other"


def _is_post_publication_notice(path: Path) -> bool:
    words = re.sub(r"[^a-z0-9]+", " ", path.stem.lower()).split()
    return bool({"correction", "corrigendum", "erratum", "retraction"}.intersection(words))


def _find_primary_pdf(paper_dir: Path) -> Path | None:
    """Locate paper.pdf or fallback to the first PDF in the paper root."""
    exact = paper_dir / "paper.pdf"
    if exact.is_file() and exact.resolve().is_relative_to(paper_dir):
        return exact
    root_pdfs = sorted(
        p for p in paper_dir.iterdir()
        if p.is_file() and p.resolve().is_relative_to(paper_dir)
        and p.suffix.lower() == ".pdf" and not _is_post_publication_notice(p)
    )
    return root_pdfs[0] if root_pdfs else None


# ---------------------------------------------------------------------------
# PDF Parsing Helpers
# ---------------------------------------------------------------------------


def _estimate_body_font_size(doc: pymupdf.Document) -> float:
    """Estimate typical body text font size across the first pages of a PDF."""
    sizes: list[float] = []
    sample_limit = min(len(doc), 6)
    for idx in range(sample_limit):
        page_dict = doc[idx].get_text("dict")
        for block in page_dict.get("blocks", []):
            if block.get("type") != 0:
                continue
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    text = span.get("text", "").strip()
                    size = float(span.get("size", 0.0))
                    if len(text) >= 4 and size >= 6.0:
                        sizes.append(round(size, 1))
    return statistics.median(sizes) if sizes else 10.0


def _extract_block_text_and_style(block: dict[str, Any]) -> tuple[str, float, bool]:
    """Reconstruct normalized text, dominant font size, and bold ratio for a text block."""
    parts: list[str] = []
    weighted_sizes: list[tuple[float, int]] = []
    bold_chars = 0
    total_chars = 0

    for line in block.get("lines", []):
        line_spans: list[str] = []
        for span in line.get("spans", []):
            raw = span.get("text", "")
            if not raw:
                continue
            line_spans.append(raw)
            n = len(raw.strip())
            if n > 0:
                size = float(span.get("size", 10.0))
                flags = int(span.get("flags", 0))
                font_name = str(span.get("font", "")).lower()
                is_bold = bool(flags & 16) or ("bold" in font_name)
                weighted_sizes.append((size, n))
                total_chars += n
                if is_bold:
                    bold_chars += n
        if line_spans:
            parts.append("".join(line_spans).strip())

    text = _normalize_whitespace(" ".join(parts))
    if not weighted_sizes:
        return text, 10.0, False
    dom_size = max(weighted_sizes, key=lambda pair: pair[1])[0]
    mostly_bold = total_chars > 0 and (bold_chars / total_chars) >= 0.75
    return text, dom_size, mostly_bold


_SINGLE_WORD_HEADINGS = {
    "abstract": "Abstract",
    "summary": "Summary",
    "introduction": "Introduction",
    "background": "Background",
    "methods": "Methods",
    "results": "Results",
    "discussion": "Discussion",
    "conclusion": "Conclusion",
    "conclusions": "Conclusions",
    "references": "References",
    "acknowledgments": "Acknowledgments",
    "acknowledgements": "Acknowledgements",
}


def _canonicalize_heading(text: str) -> str:
    """Repair PDF ligature/spacing splits inside canonical single-word section titles."""
    stripped = text.strip()
    if " " not in stripped:
        return text
    collapsed = re.sub(r"[^a-z]", "", stripped.lower())
    if collapsed in _SINGLE_WORD_HEADINGS and len(stripped) <= len(collapsed) + 3:
        return _SINGLE_WORD_HEADINGS[collapsed]
    return text


def _bbox_inside_any(
    bbox: tuple[float, float, float, float],
    containers: list[tuple[float, float, float, float]],
) -> bool:
    """Return True if the block's center lies inside any extracted table bbox."""
    if not containers:
        return False
    cx = (bbox[0] + bbox[2]) / 2.0
    cy = (bbox[1] + bbox[3]) / 2.0
    for tx0, ty0, tx1, ty1 in containers:
        if (tx0 - 2.0) <= cx <= (tx1 + 2.0) and (ty0 - 2.0) <= cy <= (ty1 + 2.0):
            return True
    return False


def _is_heading_candidate(text: str, font_size: float, mostly_bold: bool, body_size: float) -> bool:
    """Heuristically identify section headings while avoiding captions and OCR noise."""
    if not text or len(text) > 120 or _CAPTION_RE.match(text):
        return False
    canonical = _canonicalize_heading(text)
    words = canonical.split()
    if len(words) > 14:
        return False
    lowered = re.sub(r"^\d+(?:\.\d+)*\.?\s*", "", canonical).strip().rstrip(":").lower()
    if lowered in _COMMON_HEADINGS:
        return True
    non_space = re.sub(r"\s+", "", text)
    if not non_space:
        return False
    alpha_ratio = sum(ch.isalpha() for ch in non_space) / len(non_space)
    if alpha_ratio < 0.70 or not re.search(r"[A-Za-z]{3,}", text) or re.search(r"[~*|=^]", text):
        return False
    if text.endswith(".") and len(words) > 3:
        return False
    if font_size >= body_size * 1.15:
        return True
    return bool(mostly_bold and len(words) <= 6 and not text.endswith("."))


def _match_nearest_caption(
    captions: list[tuple[tuple[float, float, float, float], str]],
    target_bbox: tuple[float, float, float, float],
    used: set[int],
) -> str | None:
    """Match the closest unused caption on the same page by vertical proximity."""
    if not captions:
        return None
    tx0, ty0, tx1, ty1 = target_bbox
    t_cx = (tx0 + tx1) / 2.0
    t_cy = (ty0 + ty1) / 2.0
    best_idx: int | None = None
    best_dist = float("inf")
    for idx, (cbbox, _) in enumerate(captions):
        if idx in used:
            continue
        cx0, cy0, cx1, cy1 = cbbox
        c_cx = (cx0 + cx1) / 2.0
        c_cy = (cy0 + cy1) / 2.0
        dist = abs(c_cy - t_cy) + 0.25 * abs(c_cx - t_cx)
        if dist < best_dist:
            best_dist = dist
            best_idx = idx
    if best_idx is None:
        return None
    used.add(best_idx)
    return captions[best_idx][1]


def _rows_to_markdown(headers: list[str], rows: list[list[str]]) -> str:
    """Render headers and rows into compact GitHub-flavored Markdown."""
    if not headers:
        return ""
    width = len(headers)
    clean_headers = [h.replace("|", "\\|").replace("\n", " ").strip() for h in headers]
    lines = [
        "| " + " | ".join(clean_headers) + " |",
        "| " + " | ".join(["---"] * width) + " |",
    ]
    for row in rows:
        padded = (row + [""] * width)[:width]
        clean_cells = [c.replace("|", "\\|").replace("\n", " ").strip() for c in padded]
        lines.append("| " + " | ".join(clean_cells) + " |")
    return "\n".join(lines)


def _source_slug(source_file: str) -> str:
    """Give each PDF a stable prefix, including files whose display names normalize alike."""
    if source_file == "paper.pdf":
        return "paper_pdf"
    stem = re.sub(r"[^a-zA-Z0-9]+", "_", source_file).strip("_")[:48] or "doc"
    digest = hashlib.sha256(source_file.encode("utf-8")).hexdigest()[:24]
    return f"{stem}_{digest}"


def _extract_tables_from_page(
    *,
    pymupdf_page: pymupdf.Page,
    pdf_path: Path,
    paper_id: str,
    source_file: str,
    page_num: int,
    table_captions: list[tuple[tuple[float, float, float, float], str]],
    drawing_count: int,
) -> list[ExtractedTable]:
    """Extract tables via PyMuPDF with pdfplumber text-strategy fallback for captioned pages."""
    extracted: list[ExtractedTable] = []
    used_captions: set[int] = set()
    stem = _source_slug(source_file)

    # Dense vector plots (scatter/heatmaps) have hundreds/thousands of paths that stall find_tables().
    if drawing_count <= _MAX_DRAWINGS_FOR_FIND_TABLES or bool(table_captions):
        finder = pymupdf_page.find_tables()
        for t_idx, table in enumerate(finder.tables, start=1):
            raw_rows = table.extract() or []
            clean_rows = [
                [_normalize_whitespace(str(cell or "")) for cell in row]
                for row in raw_rows
                if any(str(cell or "").strip() for cell in row)
            ]
            if len(clean_rows) < 2 or max(len(r) for r in clean_rows) < 2:
                continue
            headers = clean_rows[0]
            body = clean_rows[1:]
            bbox = (
                float(table.bbox[0]),
                float(table.bbox[1]),
                float(table.bbox[2]),
                float(table.bbox[3]),
            )
            caption = _match_nearest_caption(table_captions, bbox, used_captions)
            extracted.append(
                ExtractedTable(
                    table_id=f"{stem}__p{page_num:03d}__t{t_idx:02d}",
                    paper_id=paper_id,
                    source_file=source_file,
                    page=page_num,
                    caption=caption,
                    headers=headers,
                    rows=body,
                    markdown=_rows_to_markdown(headers, body),
                    bbox=bbox,
                )
            )

    # Borderless tables in journals like NEJM/PNAS often miss line-based detection.
    if not extracted and table_captions:
        try:
            with pdfplumber.open(pdf_path) as plumber_doc:
                p_page = plumber_doc.pages[page_num - 1]
                raw_tables = p_page.extract_tables(
                    table_settings={
                        "vertical_strategy": "text",
                        "horizontal_strategy": "text",
                    }
                )
                for t_idx, raw_rows in enumerate(raw_tables, start=1):
                    clean_rows = [
                        [_normalize_whitespace(str(cell or "")) for cell in row]
                        for row in (raw_rows or [])
                        if any(str(cell or "").strip() for cell in row)
                    ]
                    if len(clean_rows) < 3 or max(len(r) for r in clean_rows) < 2:
                        continue
                    headers = clean_rows[0]
                    body = clean_rows[1:]
                    caption = table_captions[0][1] if t_idx == 1 else None
                    extracted.append(
                        ExtractedTable(
                            table_id=f"{stem}__p{page_num:03d}__tp{t_idx:02d}",
                            paper_id=paper_id,
                            source_file=source_file,
                            page=page_num,
                            caption=caption,
                            headers=headers,
                            rows=body,
                            markdown=_rows_to_markdown(headers, body),
                        )
                    )
        except (OSError, ValueError, RuntimeError) as exc:
            _LOGGER.warning("pdfplumber fallback failed on %s page %d: %s", source_file, page_num, exc)

    return extracted


def _save_pixmap_rgb_png(pix: pymupdf.Pixmap, dest: Path) -> tuple[int, int]:
    """Normalize any PyMuPDF Pixmap (including CMYK/alpha) to RGB and save as PNG."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if pix.colorspace not in (pymupdf.csRGB, pymupdf.csGRAY) or (pix.n - pix.alpha) >= 4:
        base_pix = pymupdf.Pixmap(pix, 0) if pix.alpha else pix
        rgb_pix = pymupdf.Pixmap(pymupdf.csRGB, base_pix)
        rgb_pix.save(str(dest))
        return rgb_pix.width, rgb_pix.height
    pix.save(str(dest))
    return pix.width, pix.height


def _extract_figures_from_page(
    *,
    doc: pymupdf.Document,
    page: pymupdf.Page,
    paper_id: str,
    source_file: str,
    page_num: int,
    figures_dir: Path,
    figure_captions: list[tuple[tuple[float, float, float, float], str]],
    needs_ocr: bool,
    seen_xrefs: set[int],
    allow_render: bool,
    drawing_count: int,
) -> list[ExtractedFigure]:
    """Capture figure pages intact (preserving axes/legends) or standalone embedded images."""
    figures: list[ExtractedFigure] = []
    stem = _source_slug(source_file)

    candidate_images: list[tuple[int, int, int, int]] = []
    for img_idx, img_info in enumerate(page.get_images(full=True), start=1):
        xref = int(img_info[0])
        width = int(img_info[2])
        height = int(img_info[3])
        if (
            xref not in seen_xrefs
            and width >= _MIN_RASTER_DIM
            and height >= _MIN_RASTER_DIM
            and (width * height) >= _MIN_RASTER_AREA
        ):
            candidate_images.append((img_idx, xref, width, height))

    has_multi_panel_or_overlay = (
        bool(figure_captions)
        or len(candidate_images) >= 2
        or drawing_count >= _VECTOR_DRAWING_THRESHOLD
    )
    should_render_page = allow_render and (needs_ocr or has_multi_panel_or_overlay)

    if should_render_page:
        for _, xref, _, _ in candidate_images:
            seen_xrefs.add(xref)
        pix = page.get_pixmap(dpi=150)
        fig_id = f"{stem}__p{page_num:03d}__page"
        out_path = figures_dir / f"{fig_id}.png"
        saved_w, saved_h = _save_pixmap_rgb_png(pix, out_path)
        caption = " | ".join(text for _, text in figure_captions) if figure_captions else None
        figures.append(
            ExtractedFigure(
                figure_id=fig_id,
                paper_id=paper_id,
                source_file=source_file,
                page=page_num,
                image_path=out_path.as_posix(),
                width=saved_w,
                height=saved_h,
                kind="page_render",
                caption=caption,
            )
        )
        return figures

    used_captions: set[int] = set()
    for img_idx, xref, _, _ in candidate_images:
        try:
            pix = pymupdf.Pixmap(doc, xref)
        except (RuntimeError, ValueError, OSError) as exc:
            _LOGGER.debug(
                "Skipping unreadable image xref=%d on %s p.%d: %s",
                xref,
                source_file,
                page_num,
                exc,
            )
            continue
        seen_xrefs.add(xref)
        fig_id = f"{stem}__p{page_num:03d}__img{img_idx:02d}"
        out_path = figures_dir / f"{fig_id}.png"
        saved_w, saved_h = _save_pixmap_rgb_png(pix, out_path)
        rects = page.get_image_rects(xref)
        if rects:
            r = rects[0]
            caption = _match_nearest_caption(
                figure_captions, (float(r.x0), float(r.y0), float(r.x1), float(r.y1)), used_captions
            )
        else:
            caption = figure_captions[0][1] if figure_captions and not used_captions else None
            if caption:
                used_captions.add(0)
        figures.append(
            ExtractedFigure(
                figure_id=fig_id,
                paper_id=paper_id,
                source_file=source_file,
                page=page_num,
                image_path=out_path.as_posix(),
                width=saved_w,
                height=saved_h,
                kind="embedded_image",
                caption=caption,
            )
        )

    return figures


def _extract_pdf_artifacts(
    *,
    pdf_path: Path,
    paper_id: str,
    source_file: str,
    figures_dir: Path,
    is_primary: bool,
) -> tuple[PdfInspectionReport, list[DocumentChunk], list[ExtractedTable], list[ExtractedFigure]]:
    """Extract coordinated text chunks, tables, and figures from a PDF."""
    chunks: list[DocumentChunk] = []
    tables: list[ExtractedTable] = []
    figures: list[ExtractedFigure] = []

    try:
        doc = pymupdf.open(pdf_path)
    except (OSError, RuntimeError, ValueError) as exc:
        report = PdfInspectionReport(
            source_file=source_file,
            page_count=0,
            total_chars=0,
            parse_error=f"{type(exc).__name__}: {exc}",
        )
        return report, chunks, tables, figures

    try:
        body_size = _estimate_body_font_size(doc)
        chars_per_page: list[int] = []
        needs_ocr_pages: list[int] = []
        current_section = "Front Matter"
        seen_xrefs: set[int] = set()
        stem = _source_slug(source_file)
        render_budget = 30 if is_primary else 8
        renders_used = 0

        for page_index in range(len(doc)):
            page = doc[page_index]
            page_num = page_index + 1
            raw_text = page.get_text("text").strip()
            char_count = len(raw_text)
            chars_per_page.append(char_count)
            needs_ocr = char_count < _LOW_TEXT_THRESHOLD
            if needs_ocr:
                needs_ocr_pages.append(page_num)

            page_dict = page.get_text("dict")
            parsed_blocks: list[tuple[str, float, bool, tuple[float, float, float, float]]] = []
            figure_captions: list[tuple[tuple[float, float, float, float], str]] = []
            table_captions: list[tuple[tuple[float, float, float, float], str]] = []

            for block in page_dict.get("blocks", []):
                if block.get("type") != 0:
                    continue
                text, font_size, mostly_bold = _extract_block_text_and_style(block)
                if not text:
                    continue
                raw_bbox = block.get("bbox", (0.0, 0.0, 0.0, 0.0))
                bbox = (
                    round(float(raw_bbox[0]), 2),
                    round(float(raw_bbox[1]), 2),
                    round(float(raw_bbox[2]), 2),
                    round(float(raw_bbox[3]), 2),
                )
                parsed_blocks.append((text, font_size, mostly_bold, bbox))
                if _CAPTION_RE.match(text):
                    if _FIGURE_CAPTION_RE.match(text):
                        figure_captions.append((bbox, text))
                    elif _TABLE_CAPTION_RE.match(text):
                        table_captions.append((bbox, text))

            drawing_count = len(page.get_drawings())
            page_tables = _extract_tables_from_page(
                pymupdf_page=page,
                pdf_path=pdf_path,
                paper_id=paper_id,
                source_file=source_file,
                page_num=page_num,
                table_captions=table_captions,
                drawing_count=drawing_count,
            )
            tables.extend(page_tables)
            table_bboxes = [t.bbox for t in page_tables if t.bbox is not None]

            for para_idx, (text, font_size, mostly_bold, bbox) in enumerate(parsed_blocks, start=1):
                block_kind: Literal["paragraph", "heading", "caption"] = "paragraph"
                inside_table = _bbox_inside_any(bbox, table_bboxes)
                if not inside_table and _is_heading_candidate(text, font_size, mostly_bold, body_size):
                    current_section = _canonicalize_heading(text)
                    block_kind = "heading"
                elif _CAPTION_RE.match(text):
                    block_kind = "caption"

                chunks.append(
                    DocumentChunk(
                        chunk_id=f"{stem}__p{page_num:03d}__b{para_idx:03d}",
                        paper_id=paper_id,
                        source_file=source_file,
                        page=page_num,
                        section=current_section,
                        paragraph_index=para_idx,
                        text=text,
                        bbox=bbox,
                        block_kind=block_kind,
                    )
                )

            allow_render = is_primary or needs_ocr or bool(figure_captions)
            if allow_render and renders_used >= render_budget:
                allow_render = False
            page_figs = _extract_figures_from_page(
                doc=doc,
                page=page,
                paper_id=paper_id,
                source_file=source_file,
                page_num=page_num,
                figures_dir=figures_dir,
                figure_captions=figure_captions,
                needs_ocr=needs_ocr,
                seen_xrefs=seen_xrefs,
                allow_render=allow_render,
                drawing_count=drawing_count,
            )
            if any(fig.kind == "page_render" for fig in page_figs):
                renders_used += 1
            figures.extend(page_figs)

        report = PdfInspectionReport(
            source_file=source_file,
            page_count=len(doc),
            total_chars=sum(chars_per_page),
            chars_per_page=chars_per_page,
            needs_ocr_pages=needs_ocr_pages,
        )
        return report, chunks, tables, figures
    finally:
        doc.close()


# ---------------------------------------------------------------------------
# Data & Supplement Inspection Helpers
# ---------------------------------------------------------------------------


def _make_unique_headers(raw_headers: list[Any]) -> list[str]:
    """Normalize header cells into unique non-empty column names."""
    seen: dict[str, int] = {}
    result: list[str] = []
    for idx, cell in enumerate(raw_headers):
        base = _normalize_whitespace(str(_json_safe(cell) or "")) or f"col_{idx}"
        count = seen.get(base, 0) + 1
        seen[base] = count
        result.append(base if count == 1 else f"{base}_{count}")
    return result


def _is_non_empty_cell(val: Any) -> bool:
    safe = _json_safe(val)
    return safe is not None and str(safe).strip() != ""


def _detect_header_row_index(preview_rows: list[list[Any]]) -> int:
    """Pick the most plausible header row, handling title banners and multi-row headers."""
    window = preview_rows[:12]
    max_cells = max((sum(1 for c in r if _is_non_empty_cell(c)) for r in window), default=0)
    best_idx = 0
    best_score = -1.0

    for idx, row in enumerate(window):
        vals = [_json_safe(c) for c in row]
        non_empty = [v for v in vals if v is not None and str(v).strip() != ""]
        if len(non_empty) < 2:
            continue
        density = len(non_empty) / max(1, max_cells)
        if density < 0.60 and len(non_empty) < 4:
            continue
        str_count = sum(1 for v in non_empty if isinstance(v, str))
        score = len(non_empty) + 0.5 * str_count - 0.01 * idx
        if score > best_score:
            best_score = score
            best_idx = idx
    return best_idx


def _extract_categorical_values(
    headers: list[str],
    scanned_rows: list[list[Any]],
) -> dict[str, list[str]]:
    """Summarize low-cardinality string values (2..50 distinct entries) across scanned rows."""
    cats: dict[str, list[str]] = {}
    if not scanned_rows:
        return cats
    width = len(headers)
    for col_idx, col_name in enumerate(headers):
        seen: set[str] = set()
        valid = True
        for row in scanned_rows:
            if col_idx >= len(row):
                continue
            val = _json_safe(row[col_idx])
            if val is None or isinstance(val, (int, float, bool)):
                continue
            s = str(val).strip()
            if not s or len(s) > 40:
                continue
            seen.add(s)
            if len(seen) > 50:
                valid = False
                break
        if valid and 2 <= len(seen) <= 50 and col_idx < width:
            cats[col_name] = sorted(seen)[:50]
    return cats


_FOOTNOTE_PREFIX_RE = re.compile(
    r"^(?:[\*\†\‡\§¶]|note[s]?\s*:|abbreviations?\s*:|na\s*:|nos\s*:)",
    re.IGNORECASE,
)


def _detect_trailing_footer(
    rows_after_header: list[list[Any]],
    width: int,
) -> tuple[list[list[Any]], int, list[str]]:
    """Strip trailing blank separator rows and footnote blocks at the end of a sheet."""
    if not rows_after_header:
        return [], 0, []

    row_stats: list[tuple[int, str]] = []
    for row in rows_after_header:
        non_empty = [
            _normalize_whitespace(str(_json_safe(cell)))
            for cell in row[: max(width, len(row))]
            if _is_non_empty_cell(cell)
        ]
        first_val = non_empty[0] if len(non_empty) == 1 else ""
        row_stats.append((len(non_empty), first_val))

    # Count trailing completely blank rows first.
    end = len(rows_after_header)
    while end > 0 and row_stats[end - 1][0] == 0:
        end -= 1

    # Detect trailing footnote rows when tables are multi-column (width >= 3).
    multi_cell_above = sum(1 for cnt, _ in row_stats[:end] if cnt >= 2)
    note_start = end
    has_blank_separator = False
    single_cell_notes: list[str] = []

    if width >= 3 and multi_cell_above >= 2:
        idx = end - 1
        while idx >= 0:
            cnt, single_text = row_stats[idx]
            if cnt == 0:
                has_blank_separator = True
                note_start = idx
                idx -= 1
            elif cnt == 1:
                single_cell_notes.append(single_text)
                note_start = idx
                idx -= 1
            else:
                break

        looks_like_footer = bool(single_cell_notes) and (
            has_blank_separator
            or len(single_cell_notes) >= 2
            or any(
                bool(_FOOTNOTE_PREFIX_RE.match(txt)) or len(txt) > 50
                for txt in single_cell_notes
            )
        )
        if not looks_like_footer:
            note_start = end
            single_cell_notes = []

    clean_rows = rows_after_header[:note_start]
    # Also exclude any empty trailing rows immediately before note_start.
    clean_end = len(clean_rows)
    while clean_end > 0 and row_stats[clean_end - 1][0] == 0:
        clean_end -= 1
    stripped_count = len(rows_after_header) - clean_end
    clean_rows = clean_rows[:clean_end]
    notes_preview = [txt[:140] for txt in reversed(single_cell_notes)][:5]
    return clean_rows, stripped_count, notes_preview


def _build_sheet_summary_from_rows(
    *,
    sheet_name: str,
    preview_rows: list[list[Any]],
    scanned_data_rows: list[list[Any]] | None = None,
    total_rows: int,
    total_cols: int,
    all_rows_scanned: bool = False,
) -> SheetSummary:
    """Construct a SheetSummary from bounded preview rows without loading whole workbooks."""
    if not preview_rows:
        return SheetSummary(
            sheet_name=sheet_name,
            n_rows=0,
            data_row_count=0,
            trailing_note_rows=0,
            n_cols=0,
            row_range="0..0",
        )

    header_idx = _detect_header_row_index(preview_rows)
    header_raw = preview_rows[header_idx]
    trimmed_width = len(header_raw)
    while trimmed_width > 0 and _json_safe(header_raw[trimmed_width - 1]) is None:
        trimmed_width -= 1
    width = max(trimmed_width, min(total_cols, len(header_raw)))
    headers = _make_unique_headers(header_raw[:width])

    raw_after_header = (
        scanned_data_rows[header_idx + 1 :]
        if scanned_data_rows is not None
        else preview_rows[header_idx + 1 :]
    )
    if all_rows_scanned or scanned_data_rows is None or total_rows <= len(scanned_data_rows):
        clean_after_header, trailing_notes, notes_preview = _detect_trailing_footer(
            raw_after_header, width
        )
        effective_data_rows = len(raw_after_header)
        data_row_count = len(clean_after_header)
    else:
        clean_after_header = raw_after_header
        trailing_notes = 0
        notes_preview = []
        effective_data_rows = max(0, total_rows - (header_idx + 1))
        data_row_count = effective_data_rows

    sample_dicts: list[dict[str, Any]] = []
    for row in clean_after_header[:8]:
        if not any(_is_non_empty_cell(c) for c in row[:width]):
            continue
        padded = (row + [None] * width)[:width]
        sample_dicts.append({headers[i]: _json_safe(padded[i]) for i in range(width)})
        if len(sample_dicts) >= 5:
            break

    categorical_values = _extract_categorical_values(headers, clean_after_header)
    row_range = f"{header_idx + 2}..{header_idx + 1 + effective_data_rows}" if effective_data_rows > 0 else "0..0"
    return SheetSummary(
        sheet_name=sheet_name,
        n_rows=effective_data_rows,
        data_row_count=data_row_count,
        trailing_note_rows=trailing_notes,
        trailing_notes_preview=notes_preview,
        n_cols=max(total_cols, len(headers)),
        header_row_1based=header_idx + 1,
        columns=headers,
        categorical_values=categorical_values,
        row_range=row_range,
        sample_rows=sample_dicts,
    )


def _inspect_delimited(path: Path, sep: str) -> list[SheetSummary]:
    """Inspect a CSV or TSV file using streaming row count + bounded pandas sample."""
    encodings = ("utf-8", "latin-1")
    last_exc: Exception | None = None
    for enc in encodings:
        try:
            with path.open("r", encoding=enc, newline="") as handle:
                records = csv.reader(handle, delimiter=sep)
                total_lines = sum(1 for row in records if row and (len(row) > 1 or row[0].strip()))
            df = pd.read_csv(path, sep=sep, nrows=2500, encoding=enc)
            cols = [str(c) for c in df.columns]
            dtypes = {str(col): str(dtype) for col, dtype in df.dtypes.items()}
            raw_rows = df.values.tolist()
            n_rows = max(0, total_lines - 1)
            if n_rows <= 2500:
                clean_rows, trailing_notes, notes_preview = _detect_trailing_footer(
                    raw_rows, len(cols)
                )
                data_row_count = len(clean_rows)
            else:
                clean_rows = raw_rows
                trailing_notes = 0
                notes_preview = []
                data_row_count = n_rows
            sample_rows = [
                {cols[i]: _json_safe(row[i]) for i in range(len(cols))}
                for row in clean_rows[:5]
            ]
            categorical_values = _extract_categorical_values(cols, clean_rows)
            row_range = f"1..{n_rows}" if n_rows > 0 else "0..0"
            return [
                SheetSummary(
                    sheet_name="default",
                    n_rows=n_rows,
                    data_row_count=data_row_count,
                    trailing_note_rows=trailing_notes,
                    trailing_notes_preview=notes_preview,
                    n_cols=len(cols),
                    header_row_1based=1,
                    columns=cols,
                    dtypes=dtypes,
                    categorical_values=categorical_values,
                    row_range=row_range,
                    sample_rows=sample_rows,
                )
            ]
        except (OSError, UnicodeDecodeError, ValueError, csv.Error, pd.errors.ParserError, pd.errors.EmptyDataError) as exc:
            last_exc = exc
    raise RuntimeError(f"Failed to parse delimited file: {last_exc}")


def _inspect_xlsx(path: Path) -> list[SheetSummary]:
    """Inspect .xlsx sheets in read-only mode so large multi-MB workbooks stay fast."""
    scan_limit = 5000 if path.stat().st_size <= 10_000_000 else 100
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        summaries: list[SheetSummary] = []
        for name in wb.sheetnames:
            ws = wb[name]
            scanned: list[list[Any]] = []
            max_seen_cols = 0
            truncated = False
            for idx, row in enumerate(ws.iter_rows(values_only=True)):
                row_list = list(row)
                max_seen_cols = max(max_seen_cols, len(row_list))
                if idx < scan_limit:
                    scanned.append(row_list)
                else:
                    truncated = True
                    break
            all_scanned = not truncated
            total_rows = (
                int(ws.max_row)
                if truncated and ws.max_row is not None
                else len(scanned)
            )
            total_cols = int(ws.max_column) if ws.max_column is not None else max_seen_cols
            summaries.append(
                _build_sheet_summary_from_rows(
                    sheet_name=name,
                    preview_rows=scanned[:25],
                    scanned_data_rows=scanned,
                    total_rows=total_rows,
                    total_cols=total_cols,
                    all_rows_scanned=all_scanned,
                )
            )
        return summaries
    finally:
        wb.close()


def _inspect_xls(path: Path) -> list[SheetSummary]:
    """Inspect legacy .xls workbooks cleanly via xlrd."""
    wb = xlrd.open_workbook(str(path), on_demand=True)
    try:
        summaries: list[SheetSummary] = []
        for sheet_name in wb.sheet_names():
            ws = wb.sheet_by_name(sheet_name)
            scan_cap = 5000
            scanned = [ws.row_values(r) for r in range(min(ws.nrows, scan_cap))]
            summaries.append(
                _build_sheet_summary_from_rows(
                    sheet_name=sheet_name,
                    preview_rows=scanned[:25],
                    scanned_data_rows=scanned,
                    total_rows=ws.nrows,
                    total_cols=ws.ncols,
                    all_rows_scanned=ws.nrows <= scan_cap,
                )
            )
        return summaries
    finally:
        wb.release_resources()


def _inspect_rda(path: Path) -> list[RObjectSummary]:
    """Inspect R data objects stored in .rda / .RData files."""
    parsed = rdata.read_rda(path)
    summaries: list[RObjectSummary] = []
    for obj_name, obj in parsed.items():
        if isinstance(obj, pd.DataFrame):
            cols = [str(c) for c in obj.columns]
            head_records = [
                {str(k): _json_safe(v) for k, v in rec.items()}
                for rec in obj.head(3).to_dict(orient="records")
            ]
            cats = _extract_categorical_values(cols, obj.head(2500).values.tolist())
            summaries.append(
                RObjectSummary(
                    name=str(obj_name),
                    r_type="DataFrame",
                    shape_or_length=f"{obj.shape[0]}x{obj.shape[1]}",
                    columns=cols,
                    categorical_values=cats,
                    sample_preview=json.dumps(head_records, ensure_ascii=False)[:600],
                )
            )
        elif isinstance(obj, np.ndarray):
            summaries.append(
                RObjectSummary(
                    name=str(obj_name),
                    r_type=f"ndarray[{obj.dtype}]",
                    shape_or_length=str(obj.shape),
                    sample_preview=str(obj[:3])[:400],
                )
            )
        else:
            length_str = str(len(obj)) if hasattr(obj, "__len__") else "scalar"
            summaries.append(
                RObjectSummary(
                    name=str(obj_name),
                    r_type=type(obj).__name__,
                    shape_or_length=length_str,
                    sample_preview=str(obj)[:400],
                )
            )
    return summaries


def _inspect_text_file(path: Path) -> tuple[int, str, list[str]]:
    """Count lines and collect a bounded preview for scripts, docs, or text files."""
    try:
        raw = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raw = path.read_text(encoding="latin-1", errors="replace")
    lines = raw.splitlines()
    n_lines = len(lines)
    line_range = f"1..{n_lines}" if n_lines > 0 else "0..0"
    preview = [line[:200] for line in lines[:30]]
    return n_lines, line_range, preview


_TEXT_CATEGORIES: set[FileCategory] = {"rd_doc", "python_script", "r_script", "markdown", "text", "json"}


def _inspect_data_file(
    *,
    path: Path,
    rel_path_str: str,
    file_id: str,
    role: Literal["root", "data", "supplements", "other"],
) -> DataFileEntry:
    """Dispatch inspection by file category and never crash on malformed artifacts."""
    category = _classify_file(path)
    entry = DataFileEntry(
        file_id=file_id,
        rel_path=rel_path_str,
        directory_role=role,
        file_type=category,
        size_bytes=path.stat().st_size,
        sha256=_sha256_file(path),
    )

    tabular_handlers: dict[FileCategory, Callable[[Path], list[SheetSummary]]] = {
        "csv": lambda p: _inspect_delimited(p, ","),
        "tsv": lambda p: _inspect_delimited(p, "\t"),
        "xlsx": _inspect_xlsx,
        "xls": _inspect_xls,
    }

    try:
        if category in tabular_handlers:
            entry.sheets = tabular_handlers[category](path)
        elif category == "rda":
            entry.r_objects = _inspect_rda(path)
        elif category in _TEXT_CATEGORIES:
            n_lines, line_range, preview = _inspect_text_file(path)
            entry.line_count = n_lines
            entry.line_range = line_range
            entry.preview_lines = preview
    except (
        OSError,
        ValueError,
        RuntimeError,
        KeyError,
        TypeError,
        zipfile.BadZipFile,
        InvalidFileException,
        xlrd.XLRDError,
    ) as exc:
        entry.parse_error = f"{type(exc).__name__}: {exc}"

    return entry


# ---------------------------------------------------------------------------
# Public Entry Point
# ---------------------------------------------------------------------------


def ingest_paper_folder(
    paper_dir: Path,
    output_root: Path,
    tracker: TelemetryTracker | None = None,
) -> IngestedPaper:
    """Ingest a paper folder into deterministic indexed JSON and figure artifacts."""
    start = time.perf_counter()
    resolved_dir = paper_dir.resolve()
    if not resolved_dir.is_dir():
        raise FileNotFoundError(f"Paper directory does not exist: {resolved_dir}")

    paper_id = resolved_dir.name
    paper_out_dir = (output_root.resolve() / paper_id).resolve()
    if paper_out_dir.is_relative_to(resolved_dir):
        raise ValueError(f"Output directory overlaps input paper: {paper_out_dir}")
    figures_dir = paper_out_dir / "figures"
    paper_out_dir.mkdir(parents=True, exist_ok=True)

    warnings: list[str] = []
    chunks: list[DocumentChunk] = []
    tables: list[ExtractedTable] = []
    figures: list[ExtractedFigure] = []
    pdf_reports: list[PdfInspectionReport] = []
    data_manifest: list[DataFileEntry] = []

    primary_pdf = _find_primary_pdf(resolved_dir)
    primary_rel: str | None = None
    if primary_pdf is None:
        warnings.append("No primary PDF found at the root of the paper folder.")
    else:
        primary_rel = primary_pdf.relative_to(resolved_dir).as_posix()
        rep, c_list, t_list, f_list = _extract_pdf_artifacts(
            pdf_path=primary_pdf,
            paper_id=paper_id,
            source_file=primary_rel,
            figures_dir=figures_dir,
            is_primary=True,
        )
        pdf_reports.append(rep)
        chunks.extend(c_list)
        tables.extend(t_list)
        figures.extend(f_list)
        if rep.parse_error:
            warnings.append(f"Failed to parse primary PDF {primary_rel}: {rep.parse_error}")
        if rep.needs_ocr_pages:
            warnings.append(
                f"{primary_rel} has low-text/scanned pages requiring visual inspection: {rep.needs_ocr_pages}"
            )

    readme_path = resolved_dir / "README.md"
    readme_text: str | None = None
    if readme_path.is_file() and readme_path.resolve().is_relative_to(resolved_dir):
        readme_text = readme_path.read_text(encoding="utf-8", errors="replace")
        for idx, para in enumerate(
            [p.strip() for p in readme_text.split("\n\n") if p.strip()], start=1
        ):
            chunks.append(
                DocumentChunk(
                    chunk_id=f"readme__b{idx:03d}",
                    paper_id=paper_id,
                    source_file="README.md",
                    page=None,
                    section="README",
                    paragraph_index=idx,
                    text=_normalize_whitespace(para),
                    block_kind="readme",
                )
            )

    all_files = sorted(p for p in resolved_dir.rglob("*") if p.is_file())
    file_counter = 0
    for path in all_files:
        rel = path.relative_to(resolved_dir)
        rel_str = rel.as_posix()
        if primary_rel and rel_str == primary_rel:
            continue
        # Published reviews and post-publication notices are outside the evidence policy.
        if path.is_symlink() or not path.resolve().is_relative_to(resolved_dir):
            continue
        if _is_post_publication_notice(rel):
            warnings.append(f"Excluded post-publication notice from evidence: {rel_str}")
            continue
        if rel_str == "README.md":
            continue

        file_counter += 1
        role = _directory_role(rel)
        entry = _inspect_data_file(
            path=path,
            rel_path_str=rel_str,
            file_id=f"file_{file_counter:03d}",
            role=role,
        )

        if entry.file_type == "pdf":
            s_rep, s_chunks, s_tables, s_figs = _extract_pdf_artifacts(
                pdf_path=path,
                paper_id=paper_id,
                source_file=rel_str,
                figures_dir=figures_dir,
                is_primary=False,
            )
            entry.pdf_report = s_rep
            pdf_reports.append(s_rep)
            chunks.extend(s_chunks)
            tables.extend(s_tables)
            figures.extend(s_figs)

        if entry.parse_error:
            warnings.append(f"Failed to parse {rel_str}: {entry.parse_error}")
        data_manifest.append(entry)

    result = IngestedPaper(
        paper_id=paper_id,
        paper_dir=resolved_dir.as_posix(),
        primary_pdf=primary_rel,
        readme_text=readme_text,
        pdf_reports=pdf_reports,
        chunks=chunks,
        tables=tables,
        figures=figures,
        data_manifest=data_manifest,
        ingest_warnings=warnings,
    )

    (paper_out_dir / "ingested_paper.json").write_text(
        json.dumps(result.model_dump(mode="json"), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    (paper_out_dir / "data_manifest.json").write_text(
        json.dumps([e.model_dump(mode="json") for e in data_manifest], indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    if tracker is not None:
        tracker.record_deterministic_stage(
            stage="ingest",
            paper_id=paper_id,
            duration_seconds=time.perf_counter() - start,
        )

    return result
