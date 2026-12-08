"""Command-line interface for the scientific paper reproducibility auditor."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from paper_auditor.config import load_settings
from paper_auditor.ingestor import ingest_paper_folder
from paper_auditor.telemetry import TelemetryTracker


def _discover_paper_dirs(collection_dir: Path) -> list[Path]:
    """Return sorted child directories that look like paper folders."""
    dirs = [
        p
        for p in sorted(collection_dir.iterdir())
        if p.is_dir() and not p.name.startswith(".")
    ]
    return dirs


def _cmd_ingest(target: Path, output_dir: Path) -> int:
    """Ingest either a single paper folder or a whole collection directory."""
    tracker = TelemetryTracker()
    if (target / "paper.pdf").is_file() or any(
        p.is_file() and p.suffix.lower() == ".pdf" for p in target.iterdir()
    ):
        paper_dirs = [target]
    else:
        paper_dirs = _discover_paper_dirs(target)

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


def build_parser() -> argparse.ArgumentParser:
    """Create top-level CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="paper-auditor",
        description="Reproducibility auditor for scientific papers, datasets, and code.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    ingest_p = sub.add_parser("ingest", help="Run Module 1 deterministic ingestion.")
    ingest_p.add_argument("target", type=Path, help="Paper directory or collection root directory.")
    ingest_p.add_argument("--out", type=Path, default=None, help="Output directory (default: outputs).")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    settings = load_settings()
    args = build_parser().parse_args(argv)
    out_dir: Path = args.out if args.out is not None else settings.output_dir

    if args.command == "ingest":
        return _cmd_ingest(args.target, out_dir)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
