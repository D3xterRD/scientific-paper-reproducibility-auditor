"""Exercise parser and ingestion limits with deterministic synthetic inputs."""

import json
import logging
import random
import tempfile
import time
from pathlib import Path

import openpyxl
import pymupdf

from paper_auditor.ingestor import ingest_paper_folder
from paper_auditor.reproducibility_agent import _reported_numeric_comparisons
from paper_auditor.sandbox import extract_audit_json


def stress_numeric_comparisons(rng: random.Random) -> None:
    for index in range(10_000):
        total = rng.randint(2, 2_000_000)
        percent = rng.randint(1, 99)
        mode = index % 5
        metrics = {
            "reported": {"total": str(total), "percentage": f"{percent}%"},
            "total": total + int(mode == 1),
            "percentage": percent + (0.1 if mode == 0 else 2.0),
        }
        if mode == 2:
            del metrics["percentage"]
        if mode == 3:
            metrics["recomputed_percentage"] = percent
        expected = {0: [True, True], 4: [True, False]}.get(mode, [])
        assert _reported_numeric_comparisons(metrics) == expected, metrics


def _frame(raw: str) -> str:
    return f"__AUDIT_JSON_START__\n{raw}\n__AUDIT_JSON_END__"


def stress_json_protocol(rng: random.Random) -> None:
    for index in range(4_000):
        payload = {"1": {"recomputed": {"total": rng.randint(0, 1_000_000)}}}
        raw = _frame(json.dumps(payload))
        mode = index % 4
        variants = (
            raw,
            f"{raw}\n{raw}",
            raw[: -rng.randint(1, 12)],
            _frame('{"1":' + "[" * 40 + "0" + "]" * 40 + "}"),
        )
        assert extract_audit_json(variants[mode]) == (payload if mode == 0 else {})
    assert extract_audit_json(_frame('{"1":"' + "x" * 1_000_001 + '"}')) == {}


def stress_ingestion() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        paper = root / "synthetic-paper"
        data = paper / "data"
        data.mkdir(parents=True)
        with pymupdf.open() as pdf:
            for index in range(24):
                page = pdf.new_page()
                page.insert_text(
                    (60, 70), f"Page {index + 1}: 123 samples with analyzable results."
                )
            pdf.save(paper / "paper.pdf")
        with (data / "large.csv").open("w", encoding="utf-8", newline="\n") as handle:
            handle.write("sample_id,group,value\n")
            for index in range(200_000):
                handle.write(f"sample-{index},case,{index % 100}\n")
        workbook = openpyxl.Workbook(write_only=True)
        for index in range(4):
            sheet = workbook.create_sheet(f"Table {index + 1}")
            sheet.append(["sample_id", "group", "value", "day"])
            for row in range(5_000):
                sheet.append([row, "case", row % 100, index])
            sheet.append(["Note: Summary data.", None, None, None])
        workbook.save(data / "wide.xlsx")
        (data / "corrupt.xlsx").write_bytes(b"Not a zip archive.")

        result = ingest_paper_folder(paper, root / "out")
        entries = {item.rel_path: item for item in result.data_manifest}
        assert result.pdf_reports[0].page_count == 24
        assert entries["data/large.csv"].sheets[0].n_rows == 200_000
        assert len(entries["data/wide.xlsx"].sheets) == 4
        assert entries["data/corrupt.xlsx"].parse_error


def main() -> None:
    logging.getLogger("paper_auditor.sandbox").setLevel(logging.ERROR)
    rng = random.Random(20261209)
    started = time.perf_counter()
    stress_numeric_comparisons(rng)
    print("10,000 numeric comparisons passed.")
    stress_json_protocol(rng)
    print("4,001 sandbox protocol cases passed.")
    stress_ingestion()
    print(
        f"220,000 ingested rows, 24 PDF pages and a corrupt workbook passed in {time.perf_counter() - started:.2f}s."
    )


if __name__ == "__main__":
    main()
