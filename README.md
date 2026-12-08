# Scientific Paper Reproducibility Auditor

Autonomous multi-stage reproducibility auditing pipeline built for the **AI Robotix Hackathon**. Instead of summarizing papers, the system indexes papers, data tables, supplements, and code with exact coordinates, extracts verifiable claims, executes Python checks inside an isolated sandbox, cross-checks figures and tables multimodally, and generates structured 7-section dossiers plus a cross-paper collection summary.

## Architecture

1. **Module 1 — `ingestor`** (`src/paper_auditor/ingestor.py`): Deterministic extraction of `paper.pdf` and supplementary PDFs with `(source_file, page, section, paragraph_index, bbox)` coordinates, table parsing (`pymupdf` + `pdfplumber` fallback), figure/vector-page rendering, and a SHA-256 manifest across `data/` and `supplements/` (`.csv`, `.tsv`, `.xlsx`, `.xls`, `.rda`, `.Rd`, `.py`, `.R`).
2. **Module 2 — `claim_extractor`** (`src/paper_auditor/claim_extractor.py`): Extracts numbered quantitative/statistical/methodological claims anchored deterministically to verified `chunk_id` / `table_id` / `figure_id` coordinates.
3. **Module 3 — `reproducibility_agent` & `sandbox`** (`src/paper_auditor/reproducibility_agent.py`, `src/paper_auditor/sandbox.py`): Generates and runs Python verification scripts inside an isolated no-network, read-only Docker container (`docker/Dockerfile.sandbox`) or stripped subprocess, logs real `stdout`/`stderr`, and assigns `Cannot be assessed` when raw inputs are absent.
4. **Module 4 — `figure_table_auditor`** *(planned)*: Cross-checks text numbers against extracted tables and multimodal figure images.
5. **Module 5 — `dossier_writer`** *(planned)*: Generates the 7-section Markdown/JSON dossier with a deterministic validator enforcing the 150-word `Summary` cap, citation existence, and `run_report.json` telemetry.
6. **Module 6 — `collection_synthesizer`** *(planned)*: Produces `collection_summary.md` across all audited papers.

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
.venv\Scripts\paper-auditor.exe ingest <path-to-collection-or-paper> --out outputs
.venv\Scripts\paper-auditor.exe extract-claims <path-to-collection-or-paper> --out outputs
.venv\Scripts\paper-auditor.exe audit-repro <path-to-collection-or-paper> --out outputs
```

Run tests and static checks:

```powershell
.venv\Scripts\pytest.exe -v
.venv\Scripts\ruff.exe check src tests
.venv\Scripts\mypy.exe src
```

## Run Details & Documented Failure

*(To be populated automatically from `outputs/run_report.json` after completing the full end-to-end collection audit.)*
