"""Isolated execution sandbox (rootless no-network Docker or stripped subprocess)."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from paper_auditor.config import AuditorSettings
from paper_auditor.schemas import SandboxExecutionResult

_LOGGER = logging.getLogger(__name__)
_JSON_MARKER_RE = re.compile(
    r"__AUDIT_JSON_START__\s*(.*?)\s*__AUDIT_JSON_END__",
    re.DOTALL,
)


def extract_audit_json(stdout: str) -> dict[str, Any]:
    """Parse structured __AUDIT_JSON_START__ ... __AUDIT_JSON_END__ payload from stdout."""
    match = _JSON_MARKER_RE.search(stdout)
    if not match:
        return {}
    raw = match.group(1).strip()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        _LOGGER.warning("Malformed sandbox audit JSON output: %s", exc)
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _docker_image_ready(image_name: str) -> bool:
    """Return True if Docker CLI is responsive and the sandbox image exists locally."""
    try:
        res = subprocess.run(
            ["docker", "image", "inspect", image_name],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


class SandboxRunner:
    """Executes verification Python code in an isolated, time-bounded environment."""

    def __init__(self, settings: AuditorSettings) -> None:
        self.settings = settings

    def _run_docker(
        self,
        *,
        script_path: Path,
        paper_dir: Path,
        work_dir: Path,
        timeout_seconds: int,
        target_in_container: str,
    ) -> SandboxExecutionResult:
        container_name = f"paper_auditor_sb_{uuid.uuid4().hex[:10]}"
        cmd = [
            "docker",
            "run",
            "--rm",
            "--name",
            container_name,
            "--network",
            "none",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,size=128m",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--cpus=1",
            "--memory=1g",
            "--pids-limit=64",
            "-e",
            "PAPER_DIR=/paper",
            "-e",
            "MPLCONFIGDIR=/tmp",
            "-v",
            f"{paper_dir.resolve()}:/paper:ro",
            "-v",
            f"{work_dir.resolve()}:/work:ro",
            self.settings.sandbox_docker_image,
            "python",
            target_in_container,
        ]
        start = time.perf_counter()
        timed_out = False
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_seconds,
                check=False,
            )
            exit_code = proc.returncode
            stdout = proc.stdout
            stderr = proc.stderr
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            exit_code = 124
            stdout = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
            stderr = f"Sandbox execution timed out after {timeout_seconds}s."
            subprocess.run(
                ["docker", "rm", "-f", container_name],
                capture_output=True,
                timeout=5,
                check=False,
            )

        elapsed = round(time.perf_counter() - start, 4)
        return SandboxExecutionResult(
            mode="docker",
            exit_code=exit_code,
            timed_out=timed_out,
            duration_seconds=elapsed,
            stdout=stdout,
            stderr=stderr,
            parsed_results=extract_audit_json(stdout),
        )

    def _run_subprocess(
        self,
        *,
        script_path: Path,
        paper_dir: Path,
        work_dir: Path,
        timeout_seconds: int,
    ) -> SandboxExecutionResult:
        # Strip host secrets (e.g. GEMINI_API_KEY) before executing untrusted/generated scripts.
        safe_env: dict[str, str] = {
            "PAPER_DIR": str(paper_dir.resolve()),
            "PYTHONNOUSERSITE": "1",
            "PYTHONIOENCODING": "utf-8",
        }
        for var in ("PATH", "SYSTEMROOT", "TEMP", "TMP"):
            val = os.environ.get(var)
            if val:
                safe_env[var] = val

        start = time.perf_counter()
        timed_out = False
        try:
            proc = subprocess.run(
                [sys.executable, str(script_path)],
                cwd=str(work_dir),
                env=safe_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_seconds,
                check=False,
            )
            exit_code = proc.returncode
            stdout = proc.stdout
            stderr = proc.stderr
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            exit_code = 124
            stdout = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
            stderr = f"Subprocess sandbox timed out after {timeout_seconds}s."

        elapsed = round(time.perf_counter() - start, 4)
        return SandboxExecutionResult(
            mode="subprocess",
            exit_code=exit_code,
            timed_out=timed_out,
            duration_seconds=elapsed,
            stdout=stdout,
            stderr=stderr,
            parsed_results=extract_audit_json(stdout),
        )

    def run_python_code(
        self,
        code: str,
        *,
        paper_dir: Path,
        timeout_seconds: int | None = None,
    ) -> SandboxExecutionResult:
        """Execute generated Python code with read-only paper_dir mounted at PAPER_DIR."""
        timeout = timeout_seconds or self.settings.sandbox_timeout_seconds
        with tempfile.TemporaryDirectory(prefix="paper_auditor_sb_") as tmp:
            work_dir = Path(tmp)
            script_path = work_dir / "verify.py"
            script_path.write_text(code, encoding="utf-8")

            if self.settings.sandbox_use_docker:
                if not _docker_image_ready(self.settings.sandbox_docker_image):
                    return SandboxExecutionResult(
                        mode="docker",
                        exit_code=125,
                        stderr="Docker or the sandbox image is unavailable; no code was executed.",
                    )
                return self._run_docker(
                    script_path=script_path,
                    paper_dir=paper_dir,
                    work_dir=work_dir,
                    timeout_seconds=timeout,
                    target_in_container="/work/verify.py",
                )
            return self._run_subprocess(
                script_path=script_path,
                paper_dir=paper_dir,
                work_dir=work_dir,
                timeout_seconds=timeout,
            )

    def run_existing_python_file(
        self,
        rel_script_path: str,
        *,
        paper_dir: Path,
        timeout_seconds: int | None = None,
    ) -> SandboxExecutionResult:
        """Execute an existing .py file inside paper_dir in isolation."""
        timeout = timeout_seconds or self.settings.sandbox_timeout_seconds
        resolved_paper = paper_dir.resolve()
        target = (resolved_paper / rel_script_path).resolve()
        if not target.is_file() or not target.is_relative_to(resolved_paper):
            return SandboxExecutionResult(
                mode="subprocess",
                exit_code=2,
                stderr=f"Invalid or missing script path: {rel_script_path}",
            )

        with tempfile.TemporaryDirectory(prefix="paper_auditor_script_") as tmp:
            work_dir = Path(tmp)
            if self.settings.sandbox_use_docker:
                if not _docker_image_ready(self.settings.sandbox_docker_image):
                    return SandboxExecutionResult(
                        mode="docker",
                        exit_code=125,
                        stderr="Docker or the sandbox image is unavailable; no code was executed.",
                    )
                posix_rel = Path(rel_script_path).as_posix().lstrip("/")
                return self._run_docker(
                    script_path=target,
                    paper_dir=resolved_paper,
                    work_dir=work_dir,
                    timeout_seconds=timeout,
                    target_in_container=f"/paper/{posix_rel}",
                )
            return self._run_subprocess(
                script_path=target,
                paper_dir=resolved_paper,
                work_dir=work_dir,
                timeout_seconds=timeout,
            )
