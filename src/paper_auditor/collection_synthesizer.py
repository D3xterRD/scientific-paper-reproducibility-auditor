"""Module 6: Cross-paper collection synthesizer consuming structured dossier JSONs."""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path

from pydantic import BaseModel, Field

from paper_auditor.llm_client import GeminiClient
from paper_auditor.schemas import CollectionSummary, DataFileEntry, PaperDossier


class _RawCollectionSynthesis(BaseModel):
    contradictory_findings: list[str] = Field(default_factory=list)
    shared_datasets_or_domains: list[str] = Field(default_factory=list)
    additional_evidence_needed: list[str] = Field(default_factory=list)
    executive_overview: str = ""


def _detect_shared_hashes(
    paper_ids: list[str],
    output_root: Path,
) -> list[str]:
    """Deterministically detect exact SHA-256 file overlaps across paper manifests."""
    by_hash: dict[str, list[str]] = defaultdict(list)
    for pid in paper_ids:
        manifest_path = output_root.resolve() / pid / "data_manifest.json"
        if not manifest_path.is_file():
            continue
        raw_list = json.loads(manifest_path.read_text(encoding="utf-8"))
        for item in raw_list:
            entry = DataFileEntry.model_validate(item)
            by_hash[entry.sha256].append(f"{pid}/{entry.rel_path}")

    shared: list[str] = []
    for sha, refs in sorted(by_hash.items()):
        distinct_papers = {r.split("/", 1)[0] for r in refs}
        if len(distinct_papers) >= 2:
            shared.append(f"SHA256 {sha[:12]} shared by: {', '.join(refs)}")
    return shared


def _build_collection_prompt(dossiers: list[PaperDossier], shared_hashes: list[str]) -> str:
    """Build a compact prompt solely from structured PaperDossier JSON objects."""
    blocks: list[str] = [
        "AUDITED COLLECTION DOSSIERS (JSON SUMMARY):",
        f"Exact shared file SHA-256 hits: {shared_hashes or ['None']}",
        "",
    ]

    for d in dossiers:
        verdict_map = {a.claim_id: a for a in d.evidence_check}
        claim_lines: list[str] = []
        for c in d.main_claims:
            a = verdict_map.get(c.claim_id)
            v = a.verdict if a else "Cannot be assessed"
            claim_lines.append(f"  - C{c.claim_id} [{v}]: {c.claim_text}")
        block = (
            f"=== {d.paper_id} ===\n"
            f"Summary: {d.summary}\n"
            f"Recommendation: {d.recommendation.decision} (Confidence: {d.recommendation.confidence}) — "
            f"{d.recommendation.justification}\n"
            "Claims & Verdicts:\n" + "\n".join(claim_lines) + "\n"
            f"Documented problems: {d.reporting_gaps.documented_problems}\n"
            f"Missing information: {d.reporting_gaps.missing_information}\n"
        )
        blocks.append(block)

    blocks.append(
        "INSTRUCTIONS:\n"
        "1. Identify contradictory_findings across studies or internal cross-paper tensions "
        "(cite exact paper_ids).\n"
        "2. Identify shared_datasets_or_domains (papers investigating the same disease/pathology, "
        "overlapping cohorts, shared genes/markers, or shared files).\n"
        "3. List additional_evidence_needed to resolve open reproducibility gaps across the collection.\n"
        "4. Write a concise executive_overview synthesizing reproducibility across all papers.\n"
    )
    return "\n".join(blocks)


def render_collection_markdown(summary: CollectionSummary, dossiers: list[PaperDossier]) -> str:
    """Render collection_summary.md cleanly from structured fields."""
    lines: list[str] = ["# Collection Reproducibility Summary", ""]
    lines.append(f"**Papers audited ({len(summary.paper_ids)}):** {', '.join(summary.paper_ids)}")
    lines.append("")

    if summary.synthesis_markdown:
        lines.append("## Executive Overview")
        lines.append(summary.synthesis_markdown.strip())
        lines.append("")

    lines.append("## Paper Outcomes Matrix")
    lines.append("| Paper ID | Verified | Contradicted | Cannot be assessed | Decision (Confidence) |")
    lines.append("| --- | --- | --- | --- | --- |")
    for d in dossiers:
        v = sum(1 for a in d.evidence_check if a.verdict == "Verified")
        c = sum(1 for a in d.evidence_check if a.verdict == "Contradicted")
        u = sum(1 for a in d.evidence_check if a.verdict == "Cannot be assessed")
        lines.append(
            f"| {d.paper_id} | {v} | {c} | {u} | "
            f"{d.recommendation.decision} ({d.recommendation.confidence}) |"
        )
    lines.append("")

    lines.append("## Contradictory Findings Across Studies")
    for item in summary.contradictory_findings or ["None identified across available evidence."]:
        lines.append(f"- {item}")
    lines.append("")

    lines.append("## Shared Datasets, Cohorts, or Domains")
    combined_shared = list(summary.shared_datasets_or_domains) + list(summary.shared_file_hashes)
    for item in combined_shared or ["No shared datasets or domains detected."]:
        lines.append(f"- {item}")
    lines.append("")

    lines.append("## Additional Evidence Needed")
    for item in summary.additional_evidence_needed or ["No additional evidence requests recorded."]:
        lines.append(f"- {item}")
    lines.append("")

    return "\n".join(lines)


def synthesize_collection(
    dossiers: list[PaperDossier],
    llm_client: GeminiClient,
    output_root: Path,
) -> tuple[CollectionSummary, Path]:
    """Produce cross-paper synthesis purely from structured dossier JSONs."""
    paper_ids = [d.paper_id for d in dossiers]
    shared_hashes = _detect_shared_hashes(paper_ids, output_root)
    prompt = _build_collection_prompt(dossiers, shared_hashes)

    raw = llm_client.generate_structured(
        stage="collection_synthesis",
        prompt=prompt,
        response_model=_RawCollectionSynthesis,
        system_instruction=(
            "You are a senior scientific meta-auditor. Synthesize strictly across the provided "
            "structured dossiers without inventing cross-paper links."
        ),
        model=llm_client.settings.gemini_reasoning_model,
        paper_id=None,
    )

    summary = CollectionSummary(
        paper_ids=paper_ids,
        contradictory_findings=[x.strip() for x in raw.contradictory_findings if x.strip()],
        shared_datasets_or_domains=[x.strip() for x in raw.shared_datasets_or_domains if x.strip()],
        shared_file_hashes=shared_hashes,
        additional_evidence_needed=[x.strip() for x in raw.additional_evidence_needed if x.strip()],
        synthesis_markdown=raw.executive_overview.strip(),
    )

    return _persist_collection(summary, dossiers, output_root)


def write_partial_collection(
    dossiers: list[PaperDossier], output_root: Path
) -> tuple[CollectionSummary, Path]:
    paper_ids = [dossier.paper_id for dossier in dossiers]
    summary = CollectionSummary(
        paper_ids=paper_ids,
        shared_file_hashes=_detect_shared_hashes(paper_ids, output_root),
        additional_evidence_needed=[
            "A complete collection synthesis was unavailable; inspect each paper dossier."
        ],
        synthesis_markdown="Partial collection report. The table records the available dossier outcomes.",
    )
    return _persist_collection(summary, dossiers, output_root)


def _persist_collection(
    summary: CollectionSummary, dossiers: list[PaperDossier], output_root: Path
) -> tuple[CollectionSummary, Path]:
    md_text = render_collection_markdown(summary, dossiers)
    out_dir = output_root.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "collection_summary.json").write_text(
        json.dumps(summary.model_dump(mode="json"), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    md_path = out_dir / "collection_summary.md"
    md_path.write_text(md_text, encoding="utf-8")
    return summary, md_path
