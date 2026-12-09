"""Command-line interface for the scientific paper reproducibility auditor."""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from paper_auditor.claim_extractor import extract_claims
from paper_auditor.collection_synthesizer import synthesize_collection
from paper_auditor.config import AuditorSettings, load_settings
from paper_auditor.dossier_writer import write_dossier
from paper_auditor.figure_table_auditor import audit_figures_and_tables
from paper_auditor.ingestor import ingest_paper_folder
from paper_auditor.llm_client import GeminiClient
from paper_auditor.reproducibility_agent import audit_reproducibility
from paper_auditor.schemas import (
    ClaimExtractionResult,
    FigureTableAuditResult,
    IngestedPaper,
    PaperDossier,
    ReproducibilityAuditResult,
)
from paper_auditor.telemetry import TelemetryTracker


def _resolve_paper_dirs(target: Path) -> list[Path]:
    """Resolve either a single paper folder or sorted child paper folders."""
    if not target.is_dir():
        return []
    if (target / "paper.pdf").is_file() or any(
        p.is_file() and p.suffix.lower() == ".pdf" for p in target.iterdir()
    ):
        return [target]
    return [p for p in sorted(target.iterdir()) if p.is_dir() and not p.name.startswith(".")]


def _load_or_ingest(
    paper_dir: Path,
    output_dir: Path,
    tracker: TelemetryTracker,
    *,
    force: bool = False,
) -> IngestedPaper:
    cached = output_dir.resolve() / paper_dir.resolve().name / "ingested_paper.json"
    if not force and cached.is_file():
        return IngestedPaper.model_validate_json(cached.read_text(encoding="utf-8"))
    return ingest_paper_folder(paper_dir, output_dir, tracker=tracker)


def _load_or_extract_claims(
    ingested: IngestedPaper,
    llm_client: GeminiClient,
    output_dir: Path,
    *,
    force: bool = False,
) -> ClaimExtractionResult:
    cached = output_dir.resolve() / ingested.paper_id / "claims.json"
    if not force and cached.is_file():
        return ClaimExtractionResult.model_validate_json(cached.read_text(encoding="utf-8"))
    return extract_claims(ingested, llm_client, output_dir)


def _load_or_audit_repro(
    ingested: IngestedPaper,
    claims: ClaimExtractionResult,
    llm_client: GeminiClient,
    output_dir: Path,
    *,
    force: bool = False,
) -> ReproducibilityAuditResult:
    cached = output_dir.resolve() / ingested.paper_id / "reproducibility_audit.json"
    if not force and cached.is_file():
        return ReproducibilityAuditResult.model_validate_json(cached.read_text(encoding="utf-8"))
    return audit_reproducibility(ingested, claims, llm_client, output_dir)


def _load_or_audit_figures(
    ingested: IngestedPaper,
    claims: ClaimExtractionResult,
    llm_client: GeminiClient,
    output_dir: Path,
    *,
    force: bool = False,
) -> FigureTableAuditResult:
    cached = output_dir.resolve() / ingested.paper_id / "figure_table_audit.json"
    if not force and cached.is_file():
        return FigureTableAuditResult.model_validate_json(cached.read_text(encoding="utf-8"))
    return audit_figures_and_tables(ingested, claims, llm_client, output_dir)


def _cmd_ingest(target: Path, output_dir: Path) -> int:
    tracker = TelemetryTracker()
    paper_dirs = _resolve_paper_dirs(target)
    if not paper_dirs:
        print(f"No paper directories found under: {target}", file=sys.stderr)
        return 1

    for pdir in paper_dirs:
        res = ingest_paper_folder(pdir, output_dir, tracker=tracker)
        print(
            f"[ingest] {res.paper_id}: chunks={len(res.chunks)} "
            f"tables={len(res.tables)} figures={len(res.figures)} "
            f"data_files={len(res.data_manifest)} warnings={len(res.ingest_warnings)}"
        )
        for w in res.ingest_warnings:
            print(f"  warning: {w}")

    report_path = tracker.write_json(output_dir / "ingest_run_report.json")
    print(f"Telemetry written to {report_path.as_posix()}")
    return 0


def _cmd_extract_claims(
    target: Path, output_dir: Path, settings: AuditorSettings, *, force: bool
) -> int:
    tracker = TelemetryTracker()
    llm_client = GeminiClient(settings=settings, tracker=tracker)
    paper_dirs = _resolve_paper_dirs(target)
    if not paper_dirs:
        print(f"No paper directories found under: {target}", file=sys.stderr)
        return 1

    for pdir in paper_dirs:
        ingested = _load_or_ingest(pdir, output_dir, tracker, force=force)
        claims = extract_claims(ingested, llm_client, output_dir)
        anchored = sum(1 for c in claims.claims if c.citations)
        print(
            f"[claims] {ingested.paper_id}: extracted={len(claims.claims)} "
            f"anchored={anchored}/{len(claims.claims)}"
        )

    report_path = tracker.write_json(output_dir / "claims_run_report.json")
    print(f"Telemetry written to {report_path.as_posix()}")
    return 0


def _cmd_audit_repro(
    target: Path, output_dir: Path, settings: AuditorSettings, *, force: bool
) -> int:
    tracker = TelemetryTracker()
    llm_client = GeminiClient(settings=settings, tracker=tracker)
    paper_dirs = _resolve_paper_dirs(target)
    if not paper_dirs:
        print(f"No paper directories found under: {target}", file=sys.stderr)
        return 1

    for pdir in paper_dirs:
        ingested = _load_or_ingest(pdir, output_dir, tracker, force=force)
        claims = _load_or_extract_claims(ingested, llm_client, output_dir, force=force)
        audit = audit_reproducibility(ingested, claims, llm_client, output_dir)
        counts = {
            "Verified": sum(1 for a in audit.assessments if a.verdict == "Verified"),
            "Contradicted": sum(1 for a in audit.assessments if a.verdict == "Contradicted"),
            "Cannot be assessed": sum(
                1 for a in audit.assessments if a.verdict == "Cannot be assessed"
            ),
        }
        print(
            f"[repro] {ingested.paper_id}: {counts} | "
            f"checks(v={len(audit.data_and_code_check.verified)}, "
            f"f={len(audit.data_and_code_check.failed)}, "
            f"n={len(audit.data_and_code_check.not_executed)}) | "
            f"runs={len(audit.sandbox_runs)}"
        )

    report_path = tracker.write_json(output_dir / "repro_run_report.json")
    print(f"Telemetry written to {report_path.as_posix()}")
    return 0


def _cmd_audit_figures(
    target: Path, output_dir: Path, settings: AuditorSettings, *, force: bool
) -> int:
    tracker = TelemetryTracker()
    llm_client = GeminiClient(settings=settings, tracker=tracker)
    paper_dirs = _resolve_paper_dirs(target)
    if not paper_dirs:
        print(f"No paper directories found under: {target}", file=sys.stderr)
        return 1

    for pdir in paper_dirs:
        ingested = _load_or_ingest(pdir, output_dir, tracker, force=force)
        claims = _load_or_extract_claims(ingested, llm_client, output_dir, force=force)
        fig_res = audit_figures_and_tables(ingested, claims, llm_client, output_dir)
        print(
            f"[figures] {ingested.paper_id}: attached={len(fig_res.inspected_figure_ids)} "
            f"findings={len(fig_res.findings)} contradictions={len(fig_res.claim_contradictions)}"
        )

    report_path = tracker.write_json(output_dir / "figures_run_report.json")
    print(f"Telemetry written to {report_path.as_posix()}")
    return 0


def _cmd_run(
    target: Path, output_dir: Path, settings: AuditorSettings, *, force: bool
) -> int:
    tracker = TelemetryTracker()
    llm_client = GeminiClient(settings=settings, tracker=tracker)
    paper_dirs = _resolve_paper_dirs(target)
    if not paper_dirs:
        print(f"No paper directories found under: {target}", file=sys.stderr)
        return 1

    dossiers: list[PaperDossier] = []
    for pdir in paper_dirs:
        paper_started = time.perf_counter()
        ingested = _load_or_ingest(pdir, output_dir, tracker, force=force)
        claims = _load_or_extract_claims(ingested, llm_client, output_dir, force=force)
        repro = _load_or_audit_repro(ingested, claims, llm_client, output_dir, force=force)
        fig_audit = _load_or_audit_figures(ingested, claims, llm_client, output_dir, force=force)
        dossier, md_path = write_dossier(
            ingested, claims, repro, fig_audit, llm_client, output_dir
        )
        dossiers.append(dossier)
        tracker.report.paper_duration_seconds[dossier.paper_id] = round(
            time.perf_counter() - paper_started, 4
        )
        v = sum(1 for a in dossier.evidence_check if a.verdict == "Verified")
        c = sum(1 for a in dossier.evidence_check if a.verdict == "Contradicted")
        u = sum(1 for a in dossier.evidence_check if a.verdict == "Cannot be assessed")
        print(
            f"[dossier] {dossier.paper_id}: V={v} C={c} U={u} | "
            f"{dossier.recommendation.decision} ({dossier.recommendation.confidence}) -> {md_path.name}"
        )

    if len(dossiers) >= 2:
        col_summary, col_path = synthesize_collection(dossiers, llm_client, output_dir)
        print(
            f"[collection] papers={len(col_summary.paper_ids)} "
            f"conflicts={len(col_summary.contradictory_findings)} "
            f"shared={len(col_summary.shared_datasets_or_domains)} -> {col_path.name}"
        )

    report_path = tracker.write_json(output_dir / "run_report.json")
    report = tracker.report
    print(
        f"Run complete in {report.total_duration_seconds}s | "
        f"est_cost=${report.total_estimated_cost_usd:.6f} | report={report_path.as_posix()}"
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Create top-level CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="paper-auditor",
        description="Reproducibility auditor for scientific papers, datasets, and code.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    for cmd_name, help_text in (
        ("ingest", "Run Module 1 deterministic ingestion."),
        ("extract-claims", "Run Module 2 claim extraction (ingests if needed)."),
        ("audit-repro", "Run Modules 1-3 reproducibility audit inside isolated sandbox."),
        ("audit-figures", "Run Module 4 multimodal figure/table consistency audit."),
        ("run", "Run full Modules 1-6 end-to-end audit pipeline."),
    ):
        sub_p = sub.add_parser(cmd_name, help=help_text)
        sub_p.add_argument("target", type=Path, help="Paper directory or collection root directory.")
        sub_p.add_argument("--out", type=Path, default=None, help="Output directory (default: outputs).")
        if cmd_name != "ingest":
            sub_p.add_argument(
                "--force",
                action="store_true",
                help="Re-run cached upstream stages instead of reusing artifacts.",
            )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    settings = load_settings()
    args = build_parser().parse_args(argv)
    out_dir: Path = args.out if args.out is not None else settings.output_dir

    if args.command == "ingest":
        return _cmd_ingest(args.target, out_dir)
    if args.command == "extract-claims":
        return _cmd_extract_claims(args.target, out_dir, settings, force=bool(args.force))
    if args.command == "audit-repro":
        return _cmd_audit_repro(args.target, out_dir, settings, force=bool(args.force))
    if args.command == "audit-figures":
        return _cmd_audit_figures(args.target, out_dir, settings, force=bool(args.force))
    if args.command == "run":
        return _cmd_run(args.target, out_dir, settings, force=bool(args.force))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
