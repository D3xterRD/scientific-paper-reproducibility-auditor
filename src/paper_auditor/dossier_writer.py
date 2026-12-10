"""Module 5: Structured 7-section dossier assembly and deterministic guardrail validator."""

from __future__ import annotations

import json
import re
from pathlib import Path

from pydantic import BaseModel, Field

from paper_auditor.llm_client import GeminiClient
from paper_auditor.schemas import (
    CheckEntry,
    Citation,
    Claim,
    ClaimExtractionResult,
    ConfidenceLevel,
    DataAndCodeCheck,
    EditorialDecision,
    EditorialRecommendation,
    EvidenceAssessment,
    FigureTableAuditResult,
    IngestedPaper,
    PaperDossier,
    ReportingGaps,
    ReproducibilityAuditResult,
    location_is_indexed,
    quote_is_grounded,
)

MANDATORY_SECTION_HEADERS: tuple[str, ...] = (
    "## 1. Summary",
    "## 2. Main claims",
    "## 3. Evidence check",
    "## 4. Data and code check",
    "## 5. Reporting gaps",
    "## 6. Questions for the authors",
    "## 7. Recommendation",
)


class DossierValidationError(ValueError):
    """Raised when a generated dossier violates hard schema, word-limit, or citation rules."""


class _DossierNarrative(BaseModel):
    """Structured LLM synthesis derived strictly from verified audit artifacts."""

    summary: str
    documented_problems: list[str] = Field(default_factory=list)
    missing_information: list[str] = Field(default_factory=list)
    questions_for_authors: list[str] = Field(default_factory=list)
    decision: EditorialDecision
    confidence: ConfidenceLevel
    justification: str


class _ShortSummary(BaseModel):
    summary: str


def _merge_assessments_and_checks(
    claims: list[Claim],
    repro: ReproducibilityAuditResult,
    fig_audit: FigureTableAuditResult,
) -> tuple[list[EvidenceAssessment], DataAndCodeCheck]:
    """Combine Module 3 data/code audits with Module 4 visual/table contradictions."""
    by_id: dict[int, EvidenceAssessment] = {a.claim_id: a.model_copy(deep=True) for a in repro.assessments}
    data_check = repro.data_and_code_check.model_copy(deep=True)

    for contra in fig_audit.claim_contradictions:
        existing = by_id.get(contra.claim_id)
        if existing is not None and existing.verdict == "Verified":
            existing.verdict = "Cannot be assessed"
            existing.missing_evidence = "Resolve the conflict between recomputation and visual evidence."
            existing.rationale = (
                f"Recomputation: {existing.rationale} | Visual finding: {contra.rationale}"
            )
            for cite in contra.citations:
                if cite not in existing.citations:
                    existing.citations.append(cite)
        data_check.not_executed.append(
            CheckEntry(
                target=f"Claim {contra.claim_id} (visual follow-up)",
                status="not_executed",
                details=f"Uncorroborated visual discrepancy: {contra.rationale}",
                citations=list(contra.citations),
            )
        )

    ordered: list[EvidenceAssessment] = []
    for claim in claims:
        if claim.claim_id in by_id:
            ordered.append(by_id[claim.claim_id])
        else:
            ordered.append(
                EvidenceAssessment(
                    claim_id=claim.claim_id,
                    verdict="Cannot be assessed",
                    rationale="No verification evidence produced for this claim.",
                    citations=list(claim.citations),
                    missing_evidence="Missing evaluation record.",
                )
            )

    for finding in fig_audit.findings:
        if finding.kind == "consistency_verified" and finding.citations:
            data_check.verified.append(
                CheckEntry(
                    target=f"Internal consistency ({finding.finding_id})",
                    status="verified",
                    details=finding.description,
                    citations=finding.citations,
                )
            )
        elif finding.kind == "contradiction" and not finding.related_claim_ids:
            data_check.failed.append(
                CheckEntry(
                    target=f"Internal contradiction ({finding.finding_id})",
                    status="failed",
                    details=finding.description,
                    citations=finding.citations,
                )
            )

    return ordered, data_check


_GAP_STOPWORDS = {
    "the",
    "and",
    "for",
    "was",
    "were",
    "with",
    "from",
    "that",
    "this",
    "into",
    "relative",
    "requires",
    "require",
    "missing",
    "not",
    "are",
    "in",
    "of",
    "to",
    "is",
    "or",
    "an",
    "as",
    "by",
    "on",
}


def _content_tokens(text: str) -> set[str]:
    raw_tokens = re.findall(r"[a-z0-9]{3,}", text.lower())
    out: set[str] = set()
    for tok in raw_tokens:
        if tok in _GAP_STOPWORDS:
            continue
        stem = tok[:-1] if len(tok) > 4 and tok.endswith("s") else tok
        out.add(stem)
    return out


def _dedupe_semantic(items: list[str]) -> list[str]:
    """Deduplicate exact strings and near-paraphrases while keeping first wording."""
    seen_exact: set[str] = set()
    seen_token_sets: list[set[str]] = []
    out: list[str] = []
    for item in items:
        clean = re.sub(r"\s+", " ", item).strip()
        if not clean:
            continue
        norm = clean.lower().rstrip(".")
        if norm in seen_exact:
            continue
        tokens = _content_tokens(clean)
        is_near_dup = False
        if len(tokens) >= 4:
            for prev_tokens in seen_token_sets:
                if len(prev_tokens) < 4:
                    continue
                inter = len(tokens & prev_tokens)
                union = len(tokens | prev_tokens)
                containment = inter / min(len(tokens), len(prev_tokens))
                jaccard = inter / max(1, union)
                if containment >= 0.68 and jaccard >= 0.38:
                    is_near_dup = True
                    break
        if is_near_dup:
            continue
        seen_exact.add(norm)
        seen_token_sets.append(tokens)
        out.append(clean)
    return out


def _format_claim_id_group(claim_ids: list[int]) -> str:
    ordered = sorted(set(claim_ids))
    if len(ordered) == 1:
        return f"Claim {ordered[0]}"
    ranges: list[str] = []
    start = prev = ordered[0]
    for cid in ordered[1:]:
        if cid == prev + 1:
            prev = cid
        else:
            ranges.append(f"{start}-{prev}" if start != prev else str(start))
            start = prev = cid
    ranges.append(f"{start}-{prev}" if start != prev else str(start))
    return "Claims " + ", ".join(ranges)


def _compact_claim_missing_entries(assessments: list[EvidenceAssessment]) -> list[str]:
    """Group identical missing-evidence reasons shared across multiple unassessable claims."""
    grouped: dict[str, tuple[str, list[int]]] = {}
    for assess in assessments:
        if assess.verdict != "Cannot be assessed" or not assess.missing_evidence:
            continue
        clean = re.sub(r"\s+", " ", assess.missing_evidence).strip()
        if not clean:
            continue
        key = clean.lower().rstrip(".")
        if key not in grouped:
            grouped[key] = (clean, [assess.claim_id])
        else:
            grouped[key][1].append(assess.claim_id)
    return [f"{_format_claim_id_group(cids)}: {msg}" for msg, cids in grouped.values()]


def _format_citation(cite: Citation) -> str:
    loc_parts = [f"paper_id={cite.paper_id}", f"file={cite.source_file}"]
    if cite.page is not None:
        loc_parts.append(f"p.{cite.page}")
    if cite.section:
        loc_parts.append(f"sec={cite.section}")
    if cite.paragraph_index is not None:
        loc_parts.append(f"para={cite.paragraph_index}")
    if cite.chunk_id:
        loc_parts.append(f"chunk={cite.chunk_id}")
    if cite.table_id:
        loc_parts.append(f"table={cite.table_id}")
    if cite.figure_id:
        loc_parts.append(f"figure={cite.figure_id}")
    if cite.line_range:
        loc_parts.append(f"lines={cite.line_range}")
    if cite.sheet:
        loc_parts.append(f"sheet={cite.sheet}")
    if cite.data_rows:
        loc_parts.append(f"data rows={cite.data_rows[0]}..{cite.data_rows[1]}")
    if cite.object_name:
        loc_parts.append(f"object={cite.object_name}")
    if cite.columns:
        loc_parts.append(f"columns={', '.join(cite.columns)}")
    prefix = "[" + " | ".join(loc_parts) + "]"
    quote = cite.quote.strip()
    return f'{prefix} — "{quote}"' if quote else prefix


def render_dossier_markdown(dossier: PaperDossier) -> str:
    """Render the mandatory 7-section dossier Markdown deterministically."""
    lines: list[str] = [f"# Reproducibility Audit Dossier: {dossier.paper_id}", ""]

    lines.append("## 1. Summary")
    lines.append(dossier.summary.strip())
    lines.append("")

    lines.append("## 2. Main claims")
    for claim in dossier.main_claims:
        vals = f" *(reported: {', '.join(claim.reported_values)})*" if claim.reported_values else ""
        lines.append(f"{claim.claim_id}. **[{claim.claim_type}]** {claim.claim_text}{vals}")
    lines.append("")

    lines.append("## 3. Evidence check")
    for assess in dossier.evidence_check:
        lines.append(f"### Claim {assess.claim_id} — **{assess.verdict}**")
        lines.append(f"- **Rationale:** {assess.rationale}")
        if assess.recomputed_values:
            lines.append(
                f"- **Recomputed / Checked values:** `{json.dumps(assess.recomputed_values, ensure_ascii=False)}`"
            )
        if assess.missing_evidence:
            lines.append(f"- **Missing evidence:** {assess.missing_evidence}")
        if assess.citations:
            lines.append("- **Citations:**")
            for cite in assess.citations:
                lines.append(f"  - {_format_citation(cite)}")
        else:
            lines.append("- **Citations:** None available in provided artifacts.")
        lines.append("")

    lines.append("## 4. Data and code check")
    for subheading, entries in (
        ("### Verified", dossier.data_and_code_check.verified),
        ("### Failed", dossier.data_and_code_check.failed),
        ("### Not executed", dossier.data_and_code_check.not_executed),
    ):
        lines.append(subheading)
        if not entries:
            lines.append("- None.")
        else:
            for item in entries:
                lines.append(f"- **{item.target}**: {item.details}")
                if item.stdout_excerpt:
                    lines.append(f"  - `stdout`: `{item.stdout_excerpt.strip()[:250]}`")
                if item.stderr_excerpt:
                    lines.append(f"  - `stderr`: `{item.stderr_excerpt.strip()[:250]}`")
                for cite in item.citations[:3]:
                    lines.append(f"  - {_format_citation(cite)}")
        lines.append("")

    lines.append("## 5. Reporting gaps")
    lines.append("### Documented problems")
    if dossier.reporting_gaps.documented_problems:
        for prob in dossier.reporting_gaps.documented_problems:
            lines.append(f"- {prob}")
    else:
        lines.append("- No explicit documented errors or contradictions identified.")
    lines.append("")
    lines.append("### Missing information")
    if dossier.reporting_gaps.missing_information:
        for miss in dossier.reporting_gaps.missing_information:
            lines.append(f"- {miss}")
    else:
        lines.append("- No missing information reported.")
    lines.append("")

    lines.append("## 6. Questions for the authors")
    if dossier.questions_for_authors:
        for idx, q in enumerate(dossier.questions_for_authors, start=1):
            lines.append(f"{idx}. {q}")
    else:
        lines.append("1. No open technical questions identified.")
    lines.append("")

    lines.append("## 7. Recommendation")
    lines.append(f"- **Decision:** {dossier.recommendation.decision}")
    lines.append(f"- **Confidence:** {dossier.recommendation.confidence}")
    lines.append(f"- **Justification:** {dossier.recommendation.justification}")
    lines.append("")

    return "\n".join(lines)


def validate_dossier(
    dossier: PaperDossier,
    markdown: str,
    ingested: IngestedPaper,
) -> None:
    """Deterministically enforce word limits, section completeness, and citation integrity."""
    errors: list[str] = []

    # 1. Summary word limit check (both model and rendered Markdown section)
    summary_words = len(dossier.summary.split())
    if summary_words > 150 or summary_words == 0:
        errors.append(f"Summary word count must be 1..150, got {summary_words}.")

    sec1_match = re.search(
        r"## 1\. Summary\s+(.*?)\s+## 2\. Main claims",
        markdown,
        re.DOTALL,
    )
    if sec1_match:
        rendered_words = len(sec1_match.group(1).split())
        if rendered_words > 150:
            errors.append(f"Rendered Summary exceeds 150 words ({rendered_words} words).")

    # Match Markdown section headings as complete lines.
    headings = re.findall(r"^## [^\n]+", markdown, flags=re.MULTILINE)
    for header in MANDATORY_SECTION_HEADERS:
        if header not in headings:
            errors.append(f"Missing mandatory section header: {header}")
    if headings != list(MANDATORY_SECTION_HEADERS):
        errors.append("Dossier sections must occur exactly once and in the required order.")

    # 3. Strictly separated Reporting gaps subsections
    if "### Documented problems" not in markdown or "### Missing information" not in markdown:
        errors.append("Reporting gaps must explicitly separate Documented problems and Missing information.")

    # 4. Every Main claim has an Evidence check entry
    claim_ids = {c.claim_id for c in dossier.main_claims}
    assessed_ids = {a.claim_id for a in dossier.evidence_check}
    if len(claim_ids) != len(dossier.main_claims) or len(assessed_ids) != len(dossier.evidence_check):
        errors.append("Duplicate claim or evidence IDs.")
    if dossier.paper_id != ingested.paper_id:
        errors.append("Dossier paper ID does not match the ingested paper.")
    if claim_ids != assessed_ids:
        errors.append(f"Evidence check mismatch vs Main claims: claims={claim_ids}, assessed={assessed_ids}")

    # 5. Valid index sets for Verified / Contradicted citation verification
    valid_chunks = {c.chunk_id: c for c in ingested.chunks}
    valid_tables = {t.table_id: t for t in ingested.tables}
    valid_figures = {f.figure_id: f for f in ingested.figures}
    if any(
        len(index) != len(items)
        for index, items in (
            (valid_chunks, ingested.chunks),
            (valid_tables, ingested.tables),
            (valid_figures, ingested.figures),
        )
    ):
        errors.append("Duplicate citation IDs in the evidence index.")
    manifest = {entry.rel_path: entry for entry in ingested.data_manifest}
    page_counts = {report.source_file: report.page_count for report in ingested.pdf_reports}
    valid_files = set(manifest)
    if ingested.primary_pdf:
        valid_files.add(ingested.primary_pdf)
    if ingested.readme_text is not None:
        valid_files.add("README.md")

    for assess in dossier.evidence_check:
        if assess.verdict in {"Verified", "Contradicted"}:
            if not assess.citations:
                errors.append(
                    f"Claim {assess.claim_id} has verdict {assess.verdict} without any citation."
                )
                continue
            has_verified_anchor = False
            for cite in assess.citations:
                if cite.paper_id != ingested.paper_id:
                    errors.append(
                        f"Claim {assess.claim_id} citation paper_id {cite.paper_id!r} != {ingested.paper_id!r}."
                    )
                if cite.source_file not in valid_files:
                    errors.append(
                        f"Claim {assess.claim_id} cites non-existent file {cite.source_file!r}."
                    )
                    continue
                anchors = (
                    ("chunk_id", cite.chunk_id, valid_chunks),
                    ("table_id", cite.table_id, valid_tables),
                    ("figure_id", cite.figure_id, valid_figures),
                )
                valid = True
                for kind, identifier, index in anchors:
                    if identifier is None:
                        continue
                    anchor = index.get(identifier)
                    if anchor is None:
                        errors.append(f"Claim {assess.claim_id} cites non-existent {kind} {identifier!r}.")
                        valid = False
                    elif anchor.source_file != cite.source_file or (
                        cite.page is not None and cite.page != anchor.page
                    ):
                        errors.append(f"Claim {assess.claim_id} has inconsistent citation coordinates.")
                        valid = False
                chunk = valid_chunks.get(cite.chunk_id) if cite.chunk_id is not None else None
                if chunk and (
                    (cite.paragraph_index is not None and cite.paragraph_index != chunk.paragraph_index)
                    or (cite.section is not None and cite.section != chunk.section)
                ):
                    errors.append(f"Claim {assess.claim_id} has inconsistent citation coordinates.")
                    valid = False
                if not valid:
                    continue
                if cite.quote:
                    quoted_sources = []
                    if chunk:
                        quoted_sources.append(chunk.text)
                    if cite.table_id and (table := valid_tables.get(cite.table_id)):
                        quoted_sources.append("\n".join([table.caption or "", table.markdown]))
                    if cite.figure_id and (figure := valid_figures.get(cite.figure_id)):
                        quoted_sources.append(figure.caption or "")
                    if not quoted_sources and cite.page is not None:
                        quoted_sources.extend(
                            item.text for item in ingested.chunks
                            if item.source_file == cite.source_file and item.page == cite.page
                        )
                    if not any(
                        quote_is_grounded(cite.quote, source) for source in quoted_sources
                    ):
                        errors.append(f"Claim {assess.claim_id} quote does not appear at its cited source.")
                        continue
                if cite.sheet or cite.object_name or cite.data_rows or cite.columns:
                    entry = manifest.get(cite.source_file)
                    if entry is None or not location_is_indexed(cite, entry):
                        errors.append(f"Claim {assess.claim_id} data citation points outside the indexed source.")
                        continue
                    has_verified_anchor = True
                indexed_id = any(identifier is not None for _, identifier, _ in anchors)
                indexed_page = cite.page is not None and 1 <= cite.page <= page_counts.get(cite.source_file, 0)
                if indexed_id or indexed_page:
                    has_verified_anchor = True
                elif cite.line_range and (entry := manifest.get(cite.source_file)) is not None:
                    line_numbers = re.fullmatch(r"([0-9]{1,12})(?:\.\.([0-9]{1,12}))?", cite.line_range)
                    if line_numbers and entry.line_count is not None:
                        first = int(line_numbers[1])
                        last = int(line_numbers[2] or line_numbers[1])
                        if 1 <= first <= last <= entry.line_count:
                            has_verified_anchor = True

            if not has_verified_anchor:
                errors.append(
                    f"Claim {assess.claim_id} ({assess.verdict}) has zero valid index citations."
                )

    if errors:
        raise DossierValidationError("Dossier validation failed:\n- " + "\n- ".join(errors))


def _build_synthesis_prompt(
    ingested: IngestedPaper,
    claims_result: ClaimExtractionResult,
    assessments: list[EvidenceAssessment],
    data_check: DataAndCodeCheck,
    fig_audit: FigureTableAuditResult,
) -> str:
    verdict_lines = [
        f"Claim {a.claim_id}: {a.verdict} — {a.rationale} (missing={a.missing_evidence})"
        for a in assessments
    ]
    finding_lines = [
        f"[{f.kind} | {f.severity}] {f.description}" for f in fig_audit.findings
    ]
    failed_lines = [f"{c.target}: {c.details}" for c in data_check.failed]
    not_exec_lines = [f"{c.target}: {c.details}" for c in data_check.not_executed]

    return (
        f"PAPER_ID: {ingested.paper_id}\n\n"
        f"DRAFT SUMMARY:\n{claims_result.summary_draft}\n\n"
        "VERDICT SUMMARY:\n" + "\n".join(verdict_lines) + "\n\n"
        "DATA/CODE FAILED CHECKS:\n" + ("\n".join(failed_lines) or "None") + "\n\n"
        "DATA/CODE NOT EXECUTED:\n" + ("\n".join(not_exec_lines) or "None") + "\n\n"
        "FIGURE/TABLE AUDIT FINDINGS:\n" + ("\n".join(finding_lines) or "None") + "\n\n"
        f"DOCUMENTED PROBLEMS SO FAR: {fig_audit.documented_problems}\n"
        f"MISSING INFORMATION SO FAR: {fig_audit.missing_information}\n"
        f"INGEST WARNINGS: {ingested.ingest_warnings}\n\n"
        "INSTRUCTIONS:\n"
        "1. Write 'summary' stating what the paper claims in STRICTLY <= 125 WORDS (never exceed 150 words).\n"
        "2. Populate 'documented_problems' strictly with NEW concrete errata, published "
        "or methodological defects NOT already covered in DOCUMENTED PROBLEMS SO FAR "
        "or DATA/CODE FAILED CHECKS (entries from DATA/CODE FAILED CHECKS are appended "
        "automatically, so DO NOT paraphrase or restate them; NEVER list missing data or normal "
        "study-design differences between screens/cohorts).\n"
        "3. Populate 'missing_information' strictly with absent raw data, missing code, "
        "or unreported parameters NOT already listed in MISSING INFORMATION SO FAR.\n"
        "4. Write 3 to 7 concrete technical 'questions_for_authors' grounded in the gaps/discrepancies.\n"
        "5. Choose editorial 'decision' ('Accept'|'Minor revision'|'Major revision'|'Reject') and "
        "'confidence' ('High'|'Medium'|'Low') with a concise 'justification'.\n"
    )


def write_dossier(
    ingested: IngestedPaper,
    claims_result: ClaimExtractionResult,
    repro_audit: ReproducibilityAuditResult,
    fig_audit: FigureTableAuditResult,
    llm_client: GeminiClient,
    output_root: Path,
) -> tuple[PaperDossier, Path]:
    """Assemble, validate, and persist a paper's 7-section dossier (JSON + Markdown)."""
    assessments, data_check = _merge_assessments_and_checks(
        claims_result.claims, repro_audit, fig_audit
    )

    narrative = llm_client.generate_structured(
        stage="dossier_synthesis",
        prompt=_build_synthesis_prompt(
            ingested, claims_result, assessments, data_check, fig_audit
        ),
        response_model=_DossierNarrative,
        system_instruction=(
            "You are an exacting scientific peer-review editor. Synthesize strictly from the "
            "verified audit artifacts. Keep summary under 125 words and never invent evidence."
        ),
        model=llm_client.settings.gemini_fast_model,
        paper_id=ingested.paper_id,
    )

    summary_text = re.sub(r"\s+", " ", narrative.summary).strip()
    if len(summary_text.split()) > 150:
        shortened = llm_client.generate_structured(
            stage="dossier_summary_compress",
            prompt=(
                f"Shorten the following summary to strictly <= 120 words while keeping all key "
                f"facts:\n\n{summary_text}"
            ),
            response_model=_ShortSummary,
            model=llm_client.settings.gemini_fast_model,
            paper_id=ingested.paper_id,
        )
        summary_text = re.sub(r"\s+", " ", shortened.summary).strip()

    doc_problems = _dedupe_semantic(
        [
            f"Potential visual issue: {f.description} "
            f"({' | '.join(_format_citation(cite) for cite in f.citations)})"
            for f in fig_audit.findings
            if f.citations and f.kind in {"contradiction", "reporting_issue"}
        ]
        + [f"{c.target}: {c.details}" for c in data_check.failed if c.citations]
    )
    missing_info = _dedupe_semantic(
        list(fig_audit.missing_information)
        + list(narrative.missing_information)
        + _compact_claim_missing_entries(assessments)
    )

    recommendation = EditorialRecommendation(
        decision=narrative.decision,
        confidence=narrative.confidence,
        justification=narrative.justification.strip(),
    )
    if recommendation.decision == "Accept" and (
        not assessments
        or any(item.verdict != "Verified" for item in assessments)
        or data_check.failed
        or data_check.not_executed
        or doc_problems
        or missing_info
    ):
        recommendation.decision = "Major revision"
        recommendation.justification = (
            "The audit found unresolved claims, checks, or reporting gaps. "
            "Address the issues documented in this dossier before acceptance."
        )

    dossier = PaperDossier(
        paper_id=ingested.paper_id,
        summary=summary_text,
        main_claims=claims_result.claims,
        evidence_check=assessments,
        data_and_code_check=data_check,
        reporting_gaps=ReportingGaps(
            documented_problems=doc_problems,
            missing_information=missing_info,
        ),
        questions_for_authors=_dedupe_semantic(narrative.questions_for_authors),
        recommendation=recommendation,
    )

    return _persist_dossier(dossier, ingested, output_root)


def write_partial_dossier(
    ingested: IngestedPaper,
    claims: ClaimExtractionResult | None,
    output_root: Path,
    stage: str,
) -> tuple[PaperDossier, Path]:
    """Preserve the seven-section review when a pipeline stage cannot finish."""
    known_claims = claims.claims if claims is not None else []
    gap = f"The {stage} stage could not complete. The full audit requires a successful retry."
    dossier = PaperDossier(
        paper_id=ingested.paper_id,
        summary=f"Partial review for {ingested.paper_id}. {gap}",
        main_claims=known_claims,
        evidence_check=[
            EvidenceAssessment(
                claim_id=claim.claim_id,
                verdict="Cannot be assessed",
                rationale=gap,
                citations=claim.citations,
                missing_evidence=gap,
            )
            for claim in known_claims
        ],
        data_and_code_check=DataAndCodeCheck(
            not_executed=[CheckEntry(target=stage, status="not_executed", details=gap)]
        ),
        reporting_gaps=ReportingGaps(missing_information=[gap, *ingested.ingest_warnings]),
        questions_for_authors=[],
        recommendation=EditorialRecommendation(
            decision="Major revision", confidence="Low",
            justification="The available audit stages do not support a complete editorial assessment.",
        ),
    )
    return _persist_dossier(dossier, ingested, output_root)


def _persist_dossier(
    dossier: PaperDossier, ingested: IngestedPaper, output_root: Path
) -> tuple[PaperDossier, Path]:
    markdown = render_dossier_markdown(dossier)
    validate_dossier(dossier, markdown, ingested)

    paper_out_dir = output_root.resolve() / ingested.paper_id
    paper_out_dir.mkdir(parents=True, exist_ok=True)
    (paper_out_dir / "dossier.json").write_text(
        json.dumps(dossier.model_dump(mode="json"), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    md_path = paper_out_dir / "dossier.md"
    md_path.write_text(markdown, encoding="utf-8")
    return dossier, md_path
