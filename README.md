# Scientific Paper Reproducibility Auditor

Autonomous multi-stage reproducibility auditing pipeline built for the **AI Robotix Hackathon**. Instead of summarizing papers, the system indexes papers, data tables, supplements, and code with exact coordinates, extracts verifiable claims, executes Python checks inside an isolated sandbox, cross-checks figures and tables multimodally, and generates structured 7-section dossiers plus a cross-paper collection summary.

## Architecture

1. **Module 1 — `ingestor`** (`src/paper_auditor/ingestor.py`): Deterministic extraction of `paper.pdf` and supplementary PDFs with `(source_file, page, section, paragraph_index, bbox)` coordinates, table parsing (`pymupdf` + `pdfplumber` fallback), figure/vector-page rendering, and a SHA-256 manifest across `data/` and `supplements/` (`.csv`, `.tsv`, `.xlsx`, `.xls`, `.rda`, `.Rd`, `.py`, `.R`).
2. **Module 2 — `claim_extractor`** (`src/paper_auditor/claim_extractor.py`): Extracts numbered quantitative/statistical/methodological claims anchored deterministically to verified `chunk_id` / `table_id` / `figure_id` coordinates.
3. **Module 3 — `reproducibility_agent` & `sandbox`** (`src/paper_auditor/reproducibility_agent.py`, `src/paper_auditor/sandbox.py`): Generates and runs Python verification scripts inside an isolated no-network, read-only Docker container (`docker/Dockerfile.sandbox`) and logs real `stdout`/`stderr`, and assigns `Cannot be assessed` when raw inputs are absent.
4. **Module 4 — `figure_table_auditor`** (`src/paper_auditor/figure_table_auditor.py`): Inspects extracted figure images multimodally and cross-checks text claims against PDF tables, and captions to surface internal contradictions even without raw data.
5. **Module 5 — `dossier_writer`** (`src/paper_auditor/dossier_writer.py`): Assembles the mandatory 7-section `dossier.md` / `dossier.json` and runs `validate_dossier`, a deterministic Python gate that blocks output if `Summary > 150` words, any mandatory section is missing, or any `Verified`/`Contradicted` verdict lacks a valid index citation.
6. **Module 6 — `collection_synthesizer`** (`src/paper_auditor/collection_synthesizer.py`): Consumes only structured `dossier.json` and manifest SHA-256 digests to synthesize `collection_summary.md` / `collection_summary.json` across all audited papers.

## Setup & Installation

Requires Python `3.12`, `uv` (or `pip`), and Docker with a Linux engine for isolated execution.

```powershell
uv venv --python 3.12 .venv
uv pip install --python .venv\Scripts\python.exe -r requirements.txt
uv pip install --python .venv\Scripts\python.exe -e . --no-deps
docker build -t paper-auditor-sandbox:latest -f docker/Dockerfile.sandbox docker
```

On Linux or macOS with a Linux Docker engine:

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt
uv pip install --python .venv/bin/python -e . --no-deps
docker build -t paper-auditor-sandbox:latest -f docker/Dockerfile.sandbox docker
.venv/bin/python -m paper_auditor.cli run "/path/to/paper-or-collection" --out outputs
```

If an editable installation fails in a managed environment, install the requirements and run the source directly. On PowerShell:

```powershell
$env:PYTHONPATH=(Resolve-Path src).Path
.venv\Scripts\python.exe -m paper_auditor.cli run "C:\path\to\paper" --out outputs
```

### Environment Variables

Set your API key via environment variables (or copy `.env.example` to `.env`, which is ignored by Git):

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `GEMINI_API_KEY` | Yes (LLM stages) | — | Gemini API key provided by the user/judge |
| `GEMINI_FAST_MODEL` | No | `gemini-3.5-flash-lite` | Fast structured extraction model |
| `GEMINI_REASONING_MODEL` | No | `gemini-3.5-flash-lite` | Code/evidence audit model |
| `GEMINI_VISION_MODEL` | No | `gemini-3.5-flash-lite` | Multimodal figure/table model |
| `GEMINI_FALLBACK_MODELS` | No | `gemini-3.1-flash-lite,gemini-3.5-flash,gemini-3.8-flash` | Comma-separated fallback models on rate limit/error |
| `SANDBOX_TIMEOUT_SECONDS` | No | `30` | Timeout per sandboxed verification script |
| `SANDBOX_USE_DOCKER` | No | `true` | Keep enabled for collection runs. Set to false only for trusted local test fixtures. |

## Usage

Run pipeline stages on a single paper folder or an entire collection directory:

```powershell
.venv\Scripts\paper-auditor.exe run <path-to-collection-or-paper> --out outputs --force
```

Or execute individual stages (`ingest`, `extract-claims`, `audit-repro`, `audit-figures`):

```powershell
.venv\Scripts\paper-auditor.exe ingest <path-to-collection-or-paper> --out outputs
.venv\Scripts\paper-auditor.exe extract-claims <path-to-collection-or-paper> --out outputs
.venv\Scripts\paper-auditor.exe audit-repro <path-to-collection-or-paper> --out outputs
.venv\Scripts\paper-auditor.exe audit-figures <path-to-collection-or-paper> --out outputs
```

Run tests and static checks:

```powershell
.venv\Scripts\pytest.exe -v
.venv\Scripts\ruff.exe check src tests
.venv\Scripts\mypy.exe src
```

Each CLI invocation reads the current inputs and recomputes its stages. The compatibility flag
`--force` remains accepted. Use a dedicated output directory outside the paper folders to keep
input evidence and generated artifacts apart, and use separate output directories for concurrent
invocations.

## Evidence and failure handling

A decisive numerical result requires coverage of the reported quantities and explicit numerals
in the claim, as well as a source location validated against the manifest. Tabular locations use
a sheet, one-based data rows after the header, and columns. R data uses the object name and
columns. The auditor distinguishes an independent recomputation from a consistency check on
precomputed values. A visual disagreement with a successful recomputation remains unresolved
until corroborated. Quotes are checked against the cited text, caption, or extracted table.

When ingestion, the provider, or a later stage fails, the CLI saves a partial seven-section
dossier and records the error. Other papers continue. A nonzero return code identifies an
incomplete run, even if partial files exist. If collection synthesis cannot complete, a
deterministic summary records the available dossier outcomes.

The planning stage sends tabular schema metadata without cell samples or category previews. The
repair prompt omits raw sandbox stdout and stderr. The PDF text, figures, README context, and
structured audit results still pass through the model provider. Reported costs estimate API usage.

## Historical run details

The stored benchmark report records an earlier run of all five papers. Its verdicts predate the current validation rules and should not be used as final submission results. To regenerate the dossiers and collection summary, build the sandbox image and use a new output directory with the command above. The repository excludes competition inputs and generated artifacts.

- Run ID **c275f749db52**. Finished at **2026-12-09 02:50:15 UTC**.
- End-to-end wall time **171.07 s**. Estimated Gemini API cost **USD 0.039204**.
- Google Gemini models used were **gemini-3.5-flash-lite** (21 recorded calls) and **gemini-3.1-flash-lite** (2). Five ingestion stages ran locally. The recorded verification runs used Docker.
- Per-paper times below sum the recorded model and ingestion stages. The end-to-end measurement also includes sandbox execution and other local work.

| Paper | Tracked time | Input / output tokens | Estimated USD |
| --- | ---: | ---: | ---: |
| Meigs | 21.73 s | 55,294 / 5,226 | 0.007620 |
| Cohen | 30.80 s | 41,236 / 12,589 | 0.009159 |
| Strittmatter | 24.96 s | 26,683 / 4,891 | 0.004625 |
| Parsons | 30.46 s | 34,518 / 7,599 | 0.006491 |
| Mathys | 38.99 s | 86,758 / 5,085 | 0.010709 |
| Collection synthesis | 1.88 s | 4,759 / 311 | 0.000600 |

## Documented failures and validation

- **Cohen and Excel footnotes.** Earlier checks counted notes and blank rows as observations, producing 1,009 instead of 1,005 in Table S4 and 155 instead of 153 in Table S7. Ingestion now reports the header and data-row bounds. A local check using populated tumor types in S4 and the recorded mutation statuses in S7 counted 1,005 patients and 138 tissue matches out of 153 cases. Other claims require their own cohort checks.
- **Parsons and copied numbers.** The historical script embedded means of 33.2 and 53.3 directly and cited a survival table. Another check used 11/90 from a survival subset to support 18/149 for the larger cohort. The planner now requires the same cohort and units, an actual computation from the cited data, and numeric pairs for every compared metric. The deterministic comparison rejects missing pairs and inconsistent verdicts. An empty-input Docker control also disqualifies results that are unchanged when the paper files are withheld. Matched values alone cannot establish that the script used the cited rows, so generated scripts remain part of the audit record. The editorial gate downgrades acceptance when claims or gaps remain unresolved.
- **Evidence and sandbox scope.** Ingestion excludes files named as post-publication notices. Treat any outside evaluations mentioned in the provided inputs as out of scope. If Docker or its image is unavailable, verification code is left unexecuted. R scripts are listed as pending because the sandbox image contains Python only.

Per-paper wall-clock measurements for new full runs are recorded in run_report.json alongside the per-stage model costs. To check a local installation, run the pytest suite, Ruff and mypy. The Docker integration check validates network isolation when the image is available and validates refusal to run code on the host otherwise.

## Docker benchmark and post-run validation

Docker run **35dcfea27f47** produced five dossiers and a collection summary in **185.08 s** at an estimated **USD 0.036257**. Google Gemini recorded 21 calls to gemini-3.5-flash-lite and 3 to gemini-3.1-flash-lite. All five dossiers passed structural and citation validation, and all five empty-input controls completed in Docker. The preceding run, 6f8169eeb1be, took 236.00 s at an estimated USD 0.033949.

| Paper | Wall time | Estimated USD |
| --- | ---: | ---: |
| Meigs | 29.39 s | 0.006689 |
| Cohen | 35.32 s | 0.005880 |
| Strittmatter | 34.81 s | 0.004929 |
| Parsons | 38.09 s | 0.007338 |
| Mathys | 45.42 s | 0.010783 |

The run reported 7 Verified, 1 Contradicted, and 39 Cannot be assessed. Cohen and Parsons no longer reported contradictions from the mismatched cohorts. In Mathys, the generated script summed six entries in a supplementary summary to 70,346 and compared them with the paper's total of 80,660 without establishing complete coverage.

The current comparator treats a mismatch in a scope total as insufficient evidence for contradiction, even if a companion metric matches. Replaying the saved Mathys sandbox output through the current verdict code returned Cannot be assessed. The next Docker run, **dd08236d3725**, completed the collection in **191.91 s** at an estimated **USD 0.032401**. Google Gemini recorded 19 calls to gemini-3.5-flash-lite and 2 to gemini-3.1-flash-lite. It emitted 9 Verified, 0 Contradicted, and 43 Cannot be assessed. Four papers ran verification code and an empty-input control. The Parsons plan supplied no executable verification script. The Mathys claim of 80,660 transcriptomes from 48 people received Verified after checking only the participant count.

| Paper | Wall time | Estimated USD |
| --- | ---: | ---: |
| Meigs | 40.70 s | 0.006900 |
| Cohen | 40.49 s | 0.004948 |
| Strittmatter | 27.85 s | 0.004695 |
| Parsons | 27.64 s | 0.005071 |
| Mathys | 51.82 s | 0.010173 |

The follow-up requires every extracted numerical quantity in a claim to be covered by the comparison. Replay of both original Mathys sandbox outputs under this revision returned Cannot be assessed for the compound claim. Replays evaluate the verdict logic with saved outputs. A fresh full collection run evaluates the prompts, models, Docker code execution, and verdict logic together.

The revision passed 36 tests, Ruff and mypy. The synthetic stress script uses no API key, competition dataset or Docker. Run it after installing the package with `python scripts/stress_audit.py`. See the [technical audit](docs/audit-report.md) for the workload and remaining limits.

## Final Docker run on the revised code

Run **390e9c62dfba** completed the five-paper collection in **290.95 s** at an estimated **USD 0.034943**. Google Gemini recorded 18 calls to gemini-3.5-flash-lite and 4 to gemini-3.1-flash-lite. All five dossiers passed structure and citation validation, and Docker completed all five verification runs and empty-input controls.

| Paper | Wall time | Estimated USD | Verified / Contradicted / Cannot be assessed |
| --- | ---: | ---: | --- |
| Meigs | 36.07 s | 0.006925 | 1 / 0 / 9 |
| Cohen | 75.57 s | 0.006878 | 1 / 0 / 11 |
| Strittmatter | 55.66 s | 0.004284 | 2 / 0 / 8 |
| Parsons | 53.35 s | 0.006378 | 0 / 0 / 13 |
| Mathys | 51.76 s | 0.009855 | 0 / 0 / 11 |

The compound Mathys claim covering 80,660 transcriptomes and 48 participants was Cannot be assessed. Earlier runs had produced a false contradiction from a subtotal and a premature verification of the entire claim from the participant count. The revised pipeline rejects both cases. The Cohen 805-case comparison and Parsons 18-of-149 claim also remained unassessed. All generated outputs are preserved locally, along with the historical runs.

### Provider outage during the Docker benchmark

Run `6f8869a3630f` produced five dossiers and a collection summary in 315.63 s
(estimated USD 0.029210). Four papers completed. Cohen's data/code stage
was interrupted by Gemini HTTP 503/504 responses, so its dossier is partial
and the command returned nonzero. Across the five dossiers, all 54 claims
were marked Cannot be assessed.

The client now gives the first model that returns HTTP 502, 503, or 504
one additional attempt after exhausting the fallback chain, with a two-second
delay. The regression tests cover both recovery and persistent errors.

The isolated Cohen recovery `a9eb81766795` completed in Docker in 37.06 s
(estimated USD 0.006645), with no provider errors. The dossier passed
structural validation. The two automated contradictions require manual
review. The age comparison used a different calculation than the reported
median, and the concordance check did not establish equivalence with the
paper's matching procedure. The rerun is separate from the collection benchmark.

### Confirming the method before reporting a contradiction

Numeric discrepancies are screened for method equivalence before publication.
The auditor inspects generated code for integer truncation of measured extrema
and text-converted equality in mismatching metrics. Remaining candidates need
a separate method review and an exact quote in an indexed paper excerpt.
An unresolved method comparison is reported as Cannot be assessed.

A replay of the archived Cohen sandbox output downgraded both disputed
contradictions without making a model call. The original sandbox output was
preserved. This replay validates the new verdict gate on the old computations.

Docker run `7426f8f18fb9` completed all five papers and passed output
validation in 239.28 s (estimated USD 0.041837). This run used the first
method-review gate. The later deterministic safeguards were validated
separately using the archived Cohen output and targeted tests.

The synthetic holdout covers a verified wetland survey count, a deliberately
incorrect solar-energy total, and an unassessable soil-retention claim with
the raw data withheld. The validation results and distinct replay results
are in [the audit report](docs/audit-report.md).

The latest full collection run, `7eba0383377f`, completed five dossiers in
141.53 s (estimated USD 0.033952). Fifty-four claims remained Cannot be
assessed. The synthetic holdout `f629ef110021` completed three dossiers in
30.52 s (estimated USD 0.004111) and recovered the expected verified,
contradicted and unassessable cases. The subsequent protocol guard was
validated by replay. See the [audit report](docs/audit-report.md) for the
observed distinction between numerical and methodological evidence.

### External benchmark and recovery of direct calculations

The extractor requests independently testable claims when published values
need different evidence. The planner makes one targeted recovery attempt
if its first response contains no script despite tabular inputs and a
claim about a directly calculable statistic. In a compound claim, matching
computations can be shown at exact data coordinates while the full claim
remains unassessed. A literal script result cannot be accepted as a
recomputation. An indexed PDF page also requires supporting text before
the auditor will accept a quotation attributed to it.

See [the real-paper benchmark](docs/real-paper-validation.md) for the
three public datasets, independent computations and recorded run details.
