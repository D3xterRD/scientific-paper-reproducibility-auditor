"""Unit tests for Module 3 sandbox execution and reproducibility auditing."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from paper_auditor.config import AuditorSettings
from paper_auditor.ingestor import ingest_paper_folder
from paper_auditor.llm_client import GeminiClient
from paper_auditor.reproducibility_agent import (
    _detect_cheat_except_handlers,
    _ensure_coherent_rationale,
    _extract_claim_exceptions,
    _has_gross_reported_mismatch,
    _method_hazards,
    _reported_numeric_comparisons,
    _resolve_source_file_citations,
    _review_contradictions,
    _unchanged_without_inputs,
    _valid_data_source_files,
    _VerificationPlan,
    audit_reproducibility,
)
from paper_auditor.sandbox import SandboxRunner
from paper_auditor.schemas import (
    CheckEntry,
    Citation,
    Claim,
    ClaimExtractionResult,
    DataAndCodeCheck,
    DataFileEntry,
    DocumentChunk,
    EvidenceAssessment,
    IngestedPaper,
    SheetSummary,
)


class _QueuedModels:
    def __init__(self, payloads: list[str]) -> None:
        self._payloads = payloads
        self.calls: int = 0

    def generate_content(self, *, model: str, contents: Any, config: Any) -> Any:
        payload = self._payloads[min(self.calls, len(self._payloads) - 1)]
        self.calls += 1
        return SimpleNamespace(
            text=payload,
            usage_metadata=SimpleNamespace(prompt_token_count=400, candidates_token_count=150),
        )


def test_sandbox_strips_secrets_and_reads_paper_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Subprocess sandbox mounts PAPER_DIR and hides host API keys."""
    monkeypatch.setenv("GEMINI_API_KEY", "top-secret-key-must-not-leak")
    paper_dir = tmp_path / "paper"
    paper_dir.mkdir()
    (paper_dir / "counts.csv").write_text("n\n10\n20\n", encoding="utf-8")

    settings = AuditorSettings(SANDBOX_USE_DOCKER=False)
    runner = SandboxRunner(settings)
    code = (
        "import json, os, pandas as pd\n"
        "from pathlib import Path\n"
        "df = pd.read_csv(Path(os.environ['PAPER_DIR']) / 'counts.csv')\n"
        "leaked = 'GEMINI_API_KEY' in os.environ\n"
        "print('__AUDIT_JSON_START__')\n"
        "print(json.dumps({'1': {'status': 'verified', 'sum': int(df['n'].sum()), 'leaked': leaked}}))\n"
        "print('__AUDIT_JSON_END__')\n"
    )
    res = runner.run_python_code(code, paper_dir=paper_dir)
    assert res.exit_code == 0
    assert res.parsed_results["1"]["sum"] == 30
    assert res.parsed_results["1"]["leaked"] is False


def test_sandbox_docker_execution_isolated_network(tmp_path: Path) -> None:
    """If Docker sandbox image is available, script runs isolated with network disabled."""
    settings = AuditorSettings(SANDBOX_USE_DOCKER=True)
    runner = SandboxRunner(settings)
    paper_dir = tmp_path / "paper"
    paper_dir.mkdir()
    (paper_dir / "vals.csv").write_text("x\n2\n4\n", encoding="utf-8")

    code = (
        "import json, os, socket, pandas as pd\n"
        "from pathlib import Path\n"
        "df = pd.read_csv(Path(os.environ['PAPER_DIR']) / 'vals.csv')\n"
        "net_blocked = False\n"
        "try:\n"
        "    socket.create_connection(('1.1.1.1', 80), timeout=1)\n"
        "except OSError:\n"
        "    net_blocked = True\n"
        "print('__AUDIT_JSON_START__')\n"
        "print(json.dumps({'1': {'mean': float(df['x'].mean()), 'net_blocked': net_blocked}}))\n"
        "print('__AUDIT_JSON_END__')\n"
    )
    res = runner.run_python_code(code, paper_dir=paper_dir)
    assert res.mode == "docker"
    if res.exit_code == 125:
        assert not res.parsed_results
        assert "no code was executed" in res.stderr
    else:
        assert res.exit_code == 0
        assert res.parsed_results["1"]["mean"] == 3.0
        assert res.parsed_results["1"]["net_blocked"] is True


def test_reproducibility_agent_repair_and_three_states(tmp_path: Path) -> None:
    """Agent verifies claim via repaired script, runs .py, flags .R, and handles missing data."""
    paper_dir = tmp_path / "88_Test_Paper"
    (paper_dir / "data").mkdir(parents=True)
    (paper_dir / "supplements").mkdir(parents=True)
    (paper_dir / "data" / "rates.csv").write_text("cases,total\n41,605\n", encoding="utf-8")
    (paper_dir / "supplements" / "helper.py").write_text("print('author script ok')\n", encoding="utf-8")
    (paper_dir / "supplements" / "model.R").write_text("x <- 1 + 1\n", encoding="utf-8")

    out_dir = tmp_path / "outputs"
    ingested = ingest_paper_folder(paper_dir, out_dir)

    claims = ClaimExtractionResult(
        paper_id="88_Test_Paper",
        summary_draft="Test summary.",
        claims=[
            Claim(
                claim_id=1,
                claim_text="Incidence rate was 6.8% (41/605).",
                claim_type="quantitative",
                reported_values=["6.8%", "41", "605"],
                citations=[
                    Citation(
                        paper_id="88_Test_Paper",
                        source_file="paper.pdf",
                        page=2,
                        section="Results",
                        quote="Incidence was 6.8% (41/605).",
                    )
                ],
            ),
            Claim(
                claim_id=2,
                claim_text="Genotype hazard ratio in raw cohort was 1.45.",
                claim_type="statistical",
                reported_values=["1.45"],
                citations=[
                    Citation(
                        paper_id="88_Test_Paper",
                        source_file="paper.pdf",
                        page=3,
                        section="Results",
                        quote="Hazard ratio 1.45.",
                    )
                ],
            ),
        ],
    )

    broken_plan = json.dumps(
        {
            "verifiable_claim_ids": [1],
            "unassessable_claims": [
                {
                    "claim_id": 2,
                    "missing_files_or_variables": "Individual participant survival times",
                    "reason": "Only aggregate CSV counts are provided; raw cohort time-to-event data is absent.",
                }
            ],
            "verification_script": "raise RuntimeError('intentional bug on first attempt')",
            "not_executed_artifacts": [],
        }
    )
    fixed_script = json.dumps(
        {
            "fixed_script": (
                "import json, os, pandas as pd\n"
                "from pathlib import Path\n"
                "df = pd.read_csv(Path(os.environ['PAPER_DIR']) / 'data' / 'rates.csv')\n"
                "pct = round(float(df.loc[0, 'cases'] / df.loc[0, 'total'] * 100.0), 1)\n"
                "status = 'verified' if abs(pct - 6.8) <= 0.1 else 'contradicted'\n"
                "recomputed = {'pct': pct, 'cases': int(df.loc[0, 'cases']), 'total': int(df.loc[0, 'total'])}\n"
                "res = {'1': {'status': status, 'recomputed': recomputed, "
                "'reported': {'pct': 6.8, 'cases': 41, 'total': 605}, "
                "'source_files': ['data/rates.csv'], 'evidence_basis': 'recomputed', "
                "'source_locations': [{'source_file': 'data/rates.csv', 'sheet': 'default', "
                "'data_rows': [1, 1], 'columns': ['cases', 'total']}], 'notes': f'41/605 = {pct}%'}}\n"
                "print('__AUDIT_JSON_START__')\n"
                "print(json.dumps(res))\n"
                "print('__AUDIT_JSON_END__')\n"
            ),
            "notes": "Fixed initial crash.",
        }
    )

    settings = AuditorSettings(GEMINI_API_KEY="dummy", SANDBOX_USE_DOCKER=False)
    client = GeminiClient(settings=settings)
    client._client = SimpleNamespace(models=_QueuedModels([broken_plan, fixed_script]))  # type: ignore[assignment]

    audit = audit_reproducibility(ingested, claims, client, out_dir)

    assert len(audit.sandbox_runs) == 2
    assert audit.assessments[0].verdict == "Verified"
    assert audit.assessments[0].recomputed_values["pct"] == 6.8
    assert audit.assessments[1].verdict == "Cannot be assessed"
    assert "survival" in (audit.assessments[1].missing_evidence or "").lower()

    verified_targets = {c.target for c in audit.data_and_code_check.verified}
    not_exec_targets = {c.target for c in audit.data_and_code_check.not_executed}
    assert "Claim 1" in verified_targets
    assert "supplements/helper.py" in verified_targets
    assert "supplements/model.R" in not_exec_targets
    assert (out_dir / "88_Test_Paper" / "reproducibility_audit.json").is_file()
    assert (out_dir / "88_Test_Paper" / "verification_script.py").is_file()


def test_reproducibility_agent_rejects_rubber_stamp_checks(tmp_path: Path) -> None:
    """Guardrail downgrades fake 'verified' checks lacking real data files or numeric output."""
    paper_dir = tmp_path / "77_RubberStamp"
    (paper_dir / "data").mkdir(parents=True)
    (paper_dir / "data" / "tiny.csv").write_text("a\n1\n", encoding="utf-8")

    out_dir = tmp_path / "outputs"
    ingested = ingest_paper_folder(paper_dir, out_dir)
    claims = ClaimExtractionResult(
        paper_id="77_RubberStamp",
        summary_draft="Summary.",
        claims=[
            Claim(
                claim_id=1,
                claim_text="OR was 1.50.",
                claim_type="statistical",
                reported_values=["1.50"],
                citations=[
                    Citation(
                        paper_id="77_RubberStamp",
                        source_file="paper.pdf",
                        page=1,
                        section="Results",
                        quote="OR was 1.50.",
                    )
                ],
            ),
            Claim(
                claim_id=2,
                claim_text="Mean was 4.2.",
                claim_type="quantitative",
                reported_values=["4.2"],
                citations=[
                    Citation(
                        paper_id="77_RubberStamp",
                        source_file="paper.pdf",
                        page=2,
                        section="Results",
                        quote="Mean was 4.2.",
                    )
                ],
            ),
        ],
    )

    rubber_stamp_plan = json.dumps(
        {
            "verifiable_claim_ids": [1, 2],
            "unassessable_claims": [],
            "verification_script": (
                "import json\n"
                "res = {\n"
                "  '1': {'status': 'verified', 'recomputed': {'or': 1.5}, 'source_files': ['paper.pdf'], 'notes': 'fake'},\n"
                "  '2': {'status': 'verified', 'recomputed': {'note': 'text match'}, 'source_files': ['data/tiny.csv'], 'notes': 'no math'}\n"
                "}\n"
                "print('__AUDIT_JSON_START__')\n"
                "print(json.dumps(res))\n"
                "print('__AUDIT_JSON_END__')\n"
            ),
            "not_executed_artifacts": [],
        }
    )

    settings = AuditorSettings(GEMINI_API_KEY="dummy", SANDBOX_USE_DOCKER=False)
    client = GeminiClient(settings=settings)
    client._client = SimpleNamespace(models=_QueuedModels([rubber_stamp_plan]))  # type: ignore[assignment]

    audit = audit_reproducibility(ingested, claims, client, out_dir)
    assert all(a.verdict == "Cannot be assessed" for a in audit.assessments)
    assert len(audit.data_and_code_check.verified) == 0


def test_source_file_normalization_and_per_claim_exception_repair(tmp_path: Path) -> None:
    """Sheet bracket suffixes normalize cleanly and per-claim exceptions trigger repair."""
    paper_dir = tmp_path / "55_RepairExc"
    (paper_dir / "data").mkdir(parents=True)
    (paper_dir / "data" / "counts.csv").write_text("n\n10\n20\n", encoding="utf-8")
    out_dir = tmp_path / "outputs"
    ingested = ingest_paper_folder(paper_dir, out_dir)
    manifest_map = {e.rel_path: e for e in ingested.data_manifest}

    assert _valid_data_source_files(
        ["data/counts.csv [Sheet1]", "paper.pdf"], manifest_map
    ) == ["data/counts.csv"]

    claims = ClaimExtractionResult(
        paper_id="55_RepairExc",
        summary_draft="Summary.",
        claims=[
            Claim(
                claim_id=1,
                claim_text="Total n was 30.",
                claim_type="quantitative",
                reported_values=["30"],
                citations=[
                    Citation(
                        paper_id="55_RepairExc",
                        source_file="paper.pdf",
                        page=1,
                        section="Results",
                        quote="Total n was 30.",
                    )
                ],
            )
        ],
    )

    plan_with_claim_exc = json.dumps(
        {
            "verifiable_claim_ids": [1],
            "unassessable_claims": [],
            "verification_script": (
                "import json\n"
                "res = {'1': {'status': 'cannot_be_assessed', 'exception': \"KeyError: 'wrong_col'\", 'notes': 'wrong_col'}}\n"
                "print('__AUDIT_JSON_START__')\n"
                "print(json.dumps(res))\n"
                "print('__AUDIT_JSON_END__')\n"
            ),
            "not_executed_artifacts": [],
        }
    )
    repaired_script = json.dumps(
        {
            "fixed_script": (
                "import json, os, pandas as pd\n"
                "from pathlib import Path\n"
                "df = pd.read_csv(Path(os.environ['PAPER_DIR']) / 'data' / 'counts.csv')\n"
                "total = int(df['n'].sum())\n"
                "res = {'1': {'status': 'verified', 'recomputed': {'total': total}, 'reported': {'total': 30}, "
                "'source_files': ['data/counts.csv [default]'], 'evidence_basis': 'recomputed', "
                "'source_locations': [{'source_file': 'data/counts.csv', 'sheet': 'default', "
                "'data_rows': [1, 2], 'columns': ['n']}], 'notes': 'sum=30'}}\n"
                "print('__AUDIT_JSON_START__')\n"
                "print(json.dumps(res))\n"
                "print('__AUDIT_JSON_END__')\n"
            ),
            "notes": "Fixed column name.",
        }
    )

    settings = AuditorSettings(GEMINI_API_KEY="dummy", SANDBOX_USE_DOCKER=False)
    client = GeminiClient(settings=settings)
    client._client = SimpleNamespace(models=_QueuedModels([plan_with_claim_exc, repaired_script]))  # type: ignore[assignment]

    audit = audit_reproducibility(ingested, claims, client, out_dir)
    assert len(audit.sandbox_runs) == 2
    assert audit.assessments[0].verdict == "Verified"


def test_ast_rejects_verified_inside_except_block() -> None:
    """AST detector flags scripts that emit 'verified' inside an exception handler."""
    cheat_code = (
        "try:\n"
        "    assert False\n"
        "except Exception:\n"
        "    res = {'1': {'status': 'verified'}}\n"
    )
    clean_code = (
        "try:\n"
        "    res = {'1': {'status': 'verified'}}\n"
        "except Exception as exc:\n"
        "    res = {'1': {'status': 'cannot_be_assessed', 'exception': str(exc)}}\n"
    )
    assert _detect_cheat_except_handlers(cheat_code)
    assert not _detect_cheat_except_handlers(clean_code)


def test_contradicted_verdict_rewrites_optimistic_notes() -> None:
    """Runtime rationale guardrail overrides misleading pre-written 'verified' notes."""
    rewritten = _ensure_coherent_rationale(
        "contradicted",
        "Successfully verified cohort count (80660) in sheet.",
        {"total_nuclei": 79697, "reported": {"total_nuclei": 80660}},
    )
    assert "successfully verified" not in rewritten.lower()
    assert "79697" in rewritten
    assert "diverge" in rewritten.lower()

    genuine = _ensure_coherent_rationale(
        "contradicted",
        "Recomputed count 99 differs from 100 reported.",
        {"count": 99},
    )
    assert genuine == "Recomputed count 99 differs from 100 reported."


def test_gross_reported_mismatch_and_silent_exception_detection() -> None:
    """Gross numeric mismatches block bogus Verified verdicts; silent KeyErrors trigger repair."""
    mismatch = _has_gross_reported_mismatch(
        {
            "total_cancers": 1005,
            "pct_at_least_two": 0.0,
            "reported": {"total_cancers": 805, "pct_at_least_two": 47.0},
        }
    )
    assert mismatch is not None
    assert "total_cancers" in mismatch

    p_mismatch = _has_gross_reported_mismatch(
        {
            "z_computed": 5.31,
            "p_computed": 1e-7,
            "reported": {"z": 2.44, "p": 0.014},
        }
    )
    assert p_mismatch is not None

    assert (
        _has_gross_reported_mismatch(
            {"median_age": 55.4, "reported": {"median_age": 55}}
        )
        is None
    )

    plan = _VerificationPlan(verifiable_claim_ids=[8])
    exceptions = _extract_claim_exceptions(
        plan,
        {"8": {"status": "cannot_be_assessed", "notes": "'subpopulation'"}},
    )
    assert "8" in exceptions

def test_numeric_comparison_requires_complete_matching_metrics() -> None:
    assert not _reported_numeric_comparisons({"max_samples": 22, "reported": {"n_samples": 22}})
    assert not _reported_numeric_comparisons({"pct": 12, "reported": {"pct": 12, "n": 149}})
    assert _reported_numeric_comparisons({"n": 1009, "reported": {"n": 1005}}) == [False]
    assert _reported_numeric_comparisons({"pct": 90.196, "reported": {"pct": 90.0}}) == [True]


def test_docker_unavailable_does_not_launch_host_python(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("paper_auditor.sandbox._docker_image_ready", lambda _image: False)
    runner = SandboxRunner(AuditorSettings(GEMINI_API_KEY="dummy", SANDBOX_USE_DOCKER=True))
    result = runner.run_python_code("print('host execution')", paper_dir=tmp_path)
    assert result.mode == "docker"
    assert result.exit_code == 125
    assert not result.stdout

def test_empty_input_control_flags_constant_results() -> None:
    copied = {"status": "verified", "recomputed": {"mean": 33.2}}
    with_data = {"1": copied, "2": {"status": "verified", "recomputed": {"n": 1005}}}
    without_data = {"1": copied, "2": {"status": "cannot_be_assessed"}}
    assert _unchanged_without_inputs(with_data, without_data) == {"1"}

def test_comparisons_include_percent_strings_and_require_all_metrics() -> None:
    assert _reported_numeric_comparisons({
        "n": 153, "rate": 90.2, "reported": {"n": "153", "rate": "90%"}
    }) == [True, True]
    assert not _reported_numeric_comparisons({
        "n": 153, "reported": {"n": 153, "rate": "90%"}
    })
    assert not _reported_numeric_comparisons({
        "rate": 80, "recomputed_rate": 90, "reported": {"rate": "90%"}
    })
    assert not _reported_numeric_comparisons({
        "n": 153, "rate": float("inf"), "reported": {"n": 153, "rate": "90%"}
    })
    assert not _reported_numeric_comparisons({
        "n": 153, "p": 0.003, "reported": {"n": 153, "p": "<0.001"}
    })


def test_rate_with_different_cohort_is_not_comparable() -> None:
    assert not _reported_numeric_comparisons({
        "total": 90, "mutant": 11, "pct": 12,
        "reported": {"total": 149, "mutant": 18, "pct": 12},
    })
    assert not _reported_numeric_comparisons({
        "total_cancers": 1005, "percentage": 100.0,
        "reported": {"total_cancers": 805, "percentage": "82%"},
    })
    assert _reported_numeric_comparisons({
        "total": 149, "mutant": 16, "pct": 11,
        "reported": {"total": 149, "mutant": 18, "pct": 12},
    }) == [True, False, False]

def test_sandbox_handles_ambiguous_and_invalid_results() -> None:
    from paper_auditor.sandbox import extract_audit_json

    def marked(payload: str) -> str:
        return f"__AUDIT_JSON_START__\n{payload}\n__AUDIT_JSON_END__"

    assert extract_audit_json(marked('{"1": {"n": 5}}')) == {"1": {"n": 5}}
    assert extract_audit_json(marked('{"1": 1, "1": 2}')) == {}
    assert extract_audit_json(marked('{"1": NaN}')) == {}
    assert extract_audit_json(marked('{"1": 1e400}')) == {}
    assert extract_audit_json(marked('{"1": ' + '[' * 1500 + '0' + ']' * 1500 + '}')) == {}
    assert extract_audit_json(marked('{"1": 5}') + "\n" + marked('{"1": 6}')) == {}


def test_reported_numeric_comparison_bounds_extreme_inputs() -> None:
    assert not _reported_numeric_comparisons({
        "n": 1, "reported": {"n": "1e" + "9" * 60}
    })
    assert not _reported_numeric_comparisons({
        "n": 1, "reported": {"n": "9" * 60}
    })

def test_partial_aggregate_cannot_contradict_full_population_total() -> None:
    assert not _reported_numeric_comparisons({
        "individuals": 48, "total_cells": 70346,
        "reported": {"individuals": 48, "total_cells": 80660},
    })
    assert not _reported_numeric_comparisons({
        "total_records": 70346, "reported": {"total_records": 80660}
    })
    assert _reported_numeric_comparisons({
        "individuals": 48, "total_cells": 80660,
        "reported": {"individuals": 48, "total_cells": 80660},
    }) == [True, True]
    assert _reported_numeric_comparisons({
        "total_items": 100, "positive": 30,
        "reported": {"total_items": 100, "positive": 40},
    }) == [True, False]

def test_claim_value_coverage_blocks_partial_counts() -> None:
    from paper_auditor.reproducibility_agent import _uncovered_claim_values

    values = ["80,660", "48"]
    assert _uncovered_claim_values(values, {"individuals": 48, "high": 24, "low": 24}) == ["80,660"]
    assert not _uncovered_claim_values(values, {"individuals": 48, "total_cells": 80660})
    assert not _uncovered_claim_values(["6.8%", "41", "605"], {"pct": 6.8, "cases": 41, "total": 605})
    assert _uncovered_claim_values(["90%"], {"individuals": 90}) == ["90%"]
    assert _uncovered_claim_values(["53-63%", "48"], {"individuals": 48}) == ["53-63%"]

def test_tabular_provenance_validates_regions_and_rejects_copied_statistics(tmp_path: Path) -> None:
    from paper_auditor.reproducibility_agent import (
        _copies_indexed_result,
        _format_manifest_summary,
        _resolve_source_file_citations,
    )

    data = tmp_path / "paper" / "data"
    data.mkdir(parents=True)
    (data / "example.csv").write_text(
        "contact,reported_frequency,count\n"
        "audit@example.invalid,0.52,166\nother@example.invalid,0.16,182\n", encoding="utf-8",
    )
    index = ingest_paper_folder(data.parent, tmp_path / "out")
    manifest = {entry.rel_path: entry for entry in index.data_manifest}
    name = "data/example.csv"
    location = {
        "source_file": name, "sheet": "default", "data_rows": [1, 1],
        "columns": ["reported_frequency", "count"],
    }
    valid = _resolve_source_file_citations(index.paper_id, [name], manifest, [location])
    assert len(valid) == 1
    assert not _resolve_source_file_citations(
        index.paper_id, [name], manifest, [{**location, "data_rows": [1, 100]}]
    )
    assert not _resolve_source_file_citations(
        index.paper_id, [name], manifest, [{**location, "columns": ["invented_column"]}]
    )
    assert _copies_indexed_result({"frequency": 0.52}, valid, manifest)
    assert not _copies_indexed_result({"count_sum": 348}, valid, manifest)
    assert "audit@example.invalid" not in _format_manifest_summary(index)


def test_explicit_quantities_in_claim_text_are_required() -> None:
    from paper_auditor.reproducibility_agent import _claim_quantities, _uncovered_claim_values

    claim = Claim(
        claim_id=1, claim_type="quantitative", reported_values=["0.52"],
        claim_text="In Table 1, 83 patients in 30 families had a frequency of 0.52.",
    )
    assert _claim_quantities(claim) == ["0.52", "83", "30"]
    assert _uncovered_claim_values(_claim_quantities(claim), {"frequency": 0.52}) == ["83", "30"]


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        ({"equivalent": True, "exact_quote": "sum of all four intervals"}, "Contradicted"),
        ({"equivalent": False, "exact_quote": "sum of all four intervals"}, "Cannot be assessed"),
        ({"equivalent": True, "exact_quote": "sum of the first three intervals"}, "Cannot be assessed"),
        (None, "Cannot be assessed"),
    ],
)
def test_method_review_requires_grounded_equivalence(
    response: dict[str, Any] | None, expected: str
) -> None:
    chunk = DocumentChunk(
        chunk_id="method", paper_id="solar", source_file="paper.pdf",
        page=2, paragraph_index=1, section="Methods",
        text="The yield is the sum of all four intervals measured in kWh.",
    )
    paper = IngestedPaper(paper_id="solar", paper_dir="unused", chunks=[chunk])
    claim = Claim(claim_id=1, claim_text="Energy totaled 48 kWh.", claim_type="quantitative")
    evaluation = EvidenceAssessment(
        claim_id=1, verdict="Contradicted", rationale="Computed 42 kWh."
    )
    check = CheckEntry(target="Claim 1", status="failed", details="Computed 42 kWh.")
    data_check = DataAndCodeCheck(failed=[check])
    client = GeminiClient(AuditorSettings(GEMINI_API_KEY="test-key"))
    if response is not None:
        models = _QueuedModels([json.dumps({"checks": [{
            **response,
            "claim_id": 1,
            "chunk_id": "method",
            "reason": "Compare the published interval scope with the script.",
        }]})])
        client._client = SimpleNamespace(models=models)  # type: ignore[assignment]
    else:
        client = GeminiClient(AuditorSettings(GEMINI_API_KEY=""))

    _review_contradictions(paper, [claim], [evaluation], data_check, "sum(intervals)", client)

    assert evaluation.verdict == expected
    assert data_check.failed[0].details == evaluation.rationale
    if expected == "Contradicted":
        assert evaluation.citations[0].chunk_id == "method"
    else:
        assert "equivalence" in evaluation.rationale
        assert not evaluation.citations


def test_method_hazards_detect_lossy_operations_without_flagging_literal_filters() -> None:
    script = """
controls = data[data["kind"].astype(str).str.strip() == "Control"]
ages = controls["age"]
largest = int(ages.max())
same = data["r1"].astype(str).str.strip() == data["r2"].astype(str).str.strip()
score = same.sum()
result = {"recomputed": {
    "max_age": largest,
    "agreement_count": score,
    "control_count": len(controls),
    "sum": sum(ages),
}}
"""
    assert _method_hazards(script) == {
        "max_age": "The script truncates a measured minimum or maximum.",
        "agreement_count": "The script tests equality after converting observations to text.",
    }


@pytest.mark.parametrize(("rows", "expected"), [
    ([1, 2, 3], (1, 3)),
    ([1, 3], (1, 3)),
    ([1, 3, 4], None),
    ([1, 2, 3, 4], None),
    ([True, 3], None),
])
def test_source_locations_keep_exact_contiguous_rows(
    rows: list[int], expected: tuple[int, int] | None
) -> None:
    path = "data/readings.csv"
    entry = DataFileEntry(
        file_id="readings", rel_path=path, directory_role="data", file_type="csv",
        size_bytes=10, sha256="unused",
        sheets=[SheetSummary(
            sheet_name="default", n_rows=3, n_cols=1, columns=["reading"], data_row_count=3,
        )],
    )
    citations = _resolve_source_file_citations("paper", [path], {path: entry}, [{
        "source_file": path, "sheet": "default", "data_rows": rows, "columns": ["reading"],
    }])
    assert (citations[0].data_rows if citations else None) == expected


def test_physical_quantity_is_not_a_population_total() -> None:
    from paper_auditor.reproducibility_agent import _uncovered_claim_values

    assert not _uncovered_claim_values(["48 kWh", "4 intervals"], {"energy": 48, "count": 4})
    assert _uncovered_claim_values(["90 percent"], {"individuals": 90}) == ["90 percent"]
    assert _reported_numeric_comparisons({
        "total_energy_kwh": 42, "reported": {"total_energy_kwh": 48},
    }) == [False]


def test_literal_recomputation_detected_even_after_opening_data() -> None:
    from paper_auditor.reproducibility_agent import _literal_result_dicts

    script = """
df = read_csv(path)
fake = {"missing": 19, "total": 2752}
results = {"1": {"recomputed": fake}, "2": {"recomputed": {"rows": len(df)}}}
"""
    assert _literal_result_dicts(script) == [{"missing": 19, "total": 2752}]


def test_empty_plan_recovery_targets_observable_statistics() -> None:
    from paper_auditor.reproducibility_agent import _coverage_retry_claims

    source = DataFileEntry(
        file_id="meter", rel_path="data/readings.csv", directory_role="data",
        file_type="csv", size_bytes=200, sha256="unused",
        sheets=[SheetSummary(
            sheet_name="default", n_rows=5, n_cols=2, columns=["input", "output"], data_row_count=5,
        )],
    )
    claims = [
        Claim(claim_id=1, claim_text="The correlation between input and output was 0.19.",
              reported_values=["0.19"], claim_type="statistical"),
        Claim(claim_id=2, claim_text="The trained model had AUC of 0.97.",
              reported_values=["0.97"], claim_type="statistical"),
    ]
    assert _coverage_retry_claims(claims, [source]) == claims[:1]
    assert _coverage_retry_claims(claims, []) == []


def test_optional_dependency_failure_does_not_block_other_claims() -> None:
    import ast

    from paper_auditor.reproducibility_agent import _isolate_unavailable_optional_import

    script = "import json\nfrom sklearn.cluster import KMeans\nresult = {'count': 344}"
    recovered = _isolate_unavailable_optional_import(
        script, "ModuleNotFoundError: No module named 'sklearn'\n"
    )
    tree = ast.parse(recovered)
    assert isinstance(tree.body[0], ast.Import)
    assert isinstance(tree.body[1], ast.Try)
    assert isinstance(tree.body[2], ast.Assign)
    assert _isolate_unavailable_optional_import(script, "some other error") == script


def test_row_location_recovery_targets_decisive_output_only() -> None:
    from paper_auditor.reproducibility_agent import _unlocated_comparisons

    path = "data/readings.csv"
    indexed = DataFileEntry(
        file_id="meter", rel_path=path, directory_role="data", file_type="csv",
        size_bytes=100, sha256="unused",
        sheets=[SheetSummary(
            sheet_name="default", n_rows=5, n_cols=1, columns=["reading"], data_row_count=5,
        )],
    )
    observation = {
        "status": "verified",
        "source_files": [path],
        "recomputed": {"rows": 5},
        "evidence_basis": "recomputed",
    }
    with_location = {
        **observation,
        "source_locations": [{
            "source_file": path, "sheet": "default", "data_rows": [1, 5], "columns": ["reading"],
        }],
    }
    assert _unlocated_comparisons("paper", {
        "1": observation,
        "2": with_location,
        "3": {**observation, "status": "cannot_be_assessed"},
    }, {path: indexed}) == ["1"]
