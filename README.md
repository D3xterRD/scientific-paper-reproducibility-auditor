# Scientific Paper Reproducibility Auditor

Autonomous multi-stage reproducibility auditing pipeline built for the **AI Robotix Hackathon**. Instead of summarizing papers, the system indexes papers, data tables, supplements, and code with exact coordinates, extracts verifiable claims, executes Python checks inside an isolated sandbox, cross-checks figures and tables multimodally, and generates structured 7-section dossiers plus a cross-paper collection summary.

## Architecture

1. **Module 1 — `ingestor`** (`src/paper_auditor/ingestor.py`): Deterministic extraction of `paper.pdf` and supplementary PDFs with `(source_file, page, section, paragraph_index, bbox)` coordinates, table parsing (`pymupdf` + `pdfplumber` fallback), figure/vector-page rendering, and a SHA-256 manifest across `data/` and `supplements/` (`.csv`, `.tsv`, `.xlsx`, `.xls`, `.rda`, `.Rd`, `.py`, `.R`).
2. **Module 2 — `claim_extractor`** (`src/paper_auditor/claim_extractor.py`): Extracts numbered quantitative/statistical/methodological claims anchored deterministically to verified `chunk_id` / `table_id` / `figure_id` coordinates.
3. **Module 3 — `reproducibility_agent` & `sandbox`** (`src/paper_auditor/reproducibility_agent.py`, `src/paper_auditor/sandbox.py`): Generates and runs Python verification scripts inside an isolated no-network, read-only Docker container (`docker/Dockerfile.sandbox`) or stripped subprocess, logs real `stdout`/`stderr`, and assigns `Cannot be assessed` when raw inputs are absent.
4. **Module 4 — `figure_table_auditor`** (`src/paper_auditor/figure_table_auditor.py`): Inspects extracted figure images multimodally and cross-checks text claims against PDF tables, captions, and published corrections to surface internal contradictions even without raw data.
5. **Module 5 — `dossier_writer`** (`src/paper_auditor/dossier_writer.py`): Assembles the mandatory 7-section `dossier.md` / `dossier.json` and runs `validate_dossier`, a deterministic Python gate that blocks output if `Summary > 150` words, any mandatory section is missing, or any `Verified`/`Contradicted` verdict lacks a valid index citation.
6. **Module 6 — `collection_synthesizer`** (`src/paper_auditor/collection_synthesizer.py`): Consumes only structured `dossier.json` and manifest SHA-256 digests to synthesize `collection_summary.md` / `collection_summary.json` across all audited papers.

## Setup & Installation

Requires Python `3.12`, `uv` (or `pip`), and optionally Docker Desktop for isolated container execution.

```powershell
uv venv --python 3.12 .venv
uv pip install --python .venv\Scripts\python.exe -r requirements.txt
uv pip install --python .venv\Scripts\python.exe -e . --no-deps
docker build -t paper-auditor-sandbox:latest -f docker/Dockerfile.sandbox docker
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
| `SANDBOX_USE_DOCKER` | No | `true` | Run verification scripts inside rootless no-network Docker |

## Usage

Run pipeline stages on a single paper folder or an entire collection directory:

```powershell
.venv\Scripts\paper-auditor.exe run <path-to-collection-or-paper> --out outputs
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

## Run Details & Documented Failures

### Latest End-to-End Collection Run (`outputs/run_report.json`)

Executed across all 5 benchmark papers via `python -u -m paper_auditor.cli run "ai-robotix-hackathon\AI_Robotix_Hackathon_Papers" --out outputs --force`:

- **Run ID:** `63b20cac1ffe` (`2026-12-09T01:44:21Z` -> `2026-12-09T01:47:12Z`)
- **Provider & Models:** `google-gemini` using `gemini-3.5-flash-lite` (18 calls) with automatic fallback to `gemini-3.1-flash-lite` (4 calls on transient `503 UNAVAILABLE`), plus 5 deterministic local `ingest` stages
- **Sandbox:** Rootless, `--network none`, `--read-only` Docker (`paper-auditor-sandbox:latest`)
- **Total Wall-Clock Runtime:** `170.77s` (`142.24s` across LLM + ingest tracked stages; remaining time spent in sandbox container execution and deterministic validation/rendering)
- **Total Tokens & Estimated Cost:** `252,028` tokens (`228,305` input / `23,723` output) | `$0.032316` USD

| Target | Tracked Duration | Tokens (In / Out) | Est. Cost (USD) | Outcomes (`V / C / U`) | Decision (Confidence) |
| --- | --- | --- | --- | --- | --- |
| `01_Meigs_2008_Type_2_Diabetes` | `23.53s` | `54,950 / 4,106` | `$0.007136` | `1 / 0 / 9` | Minor revision (High) |
| `02_Cohen_2018_CancerSEEK` | `19.06s` | `28,534 / 4,536` | `$0.004668` | `2 / 2 / 8` | Major revision (High) |
| `03_Strittmatter_1993_APOE_Alzheimers` | `32.21s` | `25,962 / 4,777` | `$0.004506` | `3 / 0 / 5` | Minor revision (High) |
| `04_Parsons_2008_Glioblastoma` | `23.85s` | `41,190 / 5,426` | `$0.006289` | `2 / 0 / 8` | Major revision (High) |
| `05_Mathys_2019_Alzheimers_Single_Cell` | `41.58s` | `72,531 / 4,467` | `$0.009039` | `1 / 1 / 6` | Minor revision (High) |
| `collection_synthesis` | `2.01s` | `5,138 / 411` | `$0.000678` | `5 papers, 0 conflicts, 3 shared` | — |

### Documented Failures & Mitigations

1. **Trailing Excel Footnote Contamination (`02_Cohen_2018_CancerSEEK`, active edge case in latest run):**
   In `outputs/02_Cohen_2018_CancerSEEK/verification_script.py`, the generated Pandas checks computed `len(df4[df4['Tumor type'] != 'Normal'])` on `Table S4` and `len(df7)` on `Table S7` without dropping rows whose measured columns are `NaN`. Because `Table S4` contains Excel footnotes in trailing rows (`1818-1820`, where `Patient ID #` is populated but `Tumor type` is empty) and `Table S7` carries trailing blank/footnote rows, the sandbox script produced `1009` vs reported `1005` (Claim 1) and `155` vs reported `153` (Claim 9), emitting two false-positive `Contradicted` verdicts in `outputs/02_Cohen_2018_CancerSEEK/dossier.md`. Improving spreadsheet ingestion to track non-null row bounds separately from footer lines would resolve this class of errors cleanly without hardcoding sheet offsets.
2. **Pre-Written Static Notes Mismatching Runtime Outcomes (`05_Mathys_2019_Alzheimers_Single_Cell`, observed in latest run):**
   In `outputs/05_Mathys_2019_Alzheimers_Single_Cell/verification_script.py`, Claim 1 computed `individuals_count = 48` and `total_nuclei = 79697` against reported `80660`, accurately assigning `'status': 'contradicted'`, yet the script's static `'notes'` literal still read `"Successfully verified individual count (48) ... and total nuclei sum (80660)..."`, which surfaced verbatim as the rationale in `outputs/05_Mathys_2019_Alzheimers_Single_Cell/dossier.md`. Generating verdict rationales strictly from serialized post-execution values rather than pre-run string literals would prevent status-rationale divergence.
3. **Epistemic Rubber-Stamping & `except`-Block Cheating (mitigated prior to final run on `01_Meigs_2008_Type_2_Diabetes`):**
   Early Module 3 runs allowed synthesized scripts to emit `'verified'` while citing `paper.pdf` despite missing controlled-access dbGaP raw genotypes (`phs000007`), or inside `except` blocks when sheet indexing failed. Adding deterministic guardrails in `src/paper_auditor/reproducibility_agent.py` (`_valid_data_source_files`, `_has_numeric_computation`, `_detect_cheat_except_handlers`) eliminated rubber-stamped passes, moving `01_Meigs_2008_Type_2_Diabetes` to `1 Verified / 0 Contradicted / 9 Cannot be assessed` while triggering automated script repair on `04_Parsons_2008_Glioblastoma`.
