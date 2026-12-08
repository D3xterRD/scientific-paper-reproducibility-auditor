"""Runtime settings, environment loading, and model pricing metadata."""

from __future__ import annotations

from pathlib import Path

from dotenv import load_dotenv
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# Approximate public USD prices per 1M tokens (input, output) for cost estimation.
# Entries are matched by prefix so dated/versioned aliases resolve cleanly.
DEFAULT_MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "gemini-3.5-flash-lite": (0.10, 0.40),
    "gemini-3.1-flash-lite": (0.10, 0.40),
    "gemini-3.5-flash": (0.30, 2.50),
    "gemini-3.6-flash": (0.30, 2.50),
    "gemini-3.7-flash": (0.30, 2.50),
    "gemini-3.8-flash": (0.30, 2.50),
    "gemini-4-hydrogen": (1.25, 10.00),
    "gemini-4-neon": (1.25, 10.00),
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-2.5-pro": (1.25, 10.00),
}


class AuditorSettings(BaseSettings):
    """Configuration loaded strictly from environment variables / local .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    gemini_api_key: str | None = Field(default=None, alias="GEMINI_API_KEY")
    gemini_fast_model: str = Field(default="gemini-3.5-flash-lite", alias="GEMINI_FAST_MODEL")
    gemini_reasoning_model: str = Field(
        default="gemini-3.5-flash-lite", alias="GEMINI_REASONING_MODEL"
    )
    gemini_vision_model: str = Field(default="gemini-3.5-flash-lite", alias="GEMINI_VISION_MODEL")
    gemini_fallback_models: str = Field(
        default="gemini-3.1-flash-lite,gemini-3.5-flash,gemini-3.8-flash",
        alias="GEMINI_FALLBACK_MODELS",
    )
    gemini_timeout_ms: int = Field(default=60_000, alias="GEMINI_TIMEOUT_MS")

    sandbox_timeout_seconds: int = Field(default=30, alias="SANDBOX_TIMEOUT_SECONDS")
    sandbox_use_docker: bool = Field(default=True, alias="SANDBOX_USE_DOCKER")
    sandbox_docker_image: str = Field(
        default="paper-auditor-sandbox:latest", alias="SANDBOX_DOCKER_IMAGE"
    )

    output_dir: Path = Field(default=Path("outputs"), alias="AUDITOR_OUTPUT_DIR")

    def fallback_model_list(self) -> list[str]:
        """Return ordered fallback model names stripped of whitespace."""
        return [m.strip() for m in self.gemini_fallback_models.split(",") if m.strip()]


def load_settings(env_path: Path | None = None) -> AuditorSettings:
    """Load settings from environment variables and optional .env without failing if absent."""
    if env_path is not None and env_path.exists():
        load_dotenv(dotenv_path=env_path, override=False)
    else:
        load_dotenv(override=False)
    return AuditorSettings()


def estimate_cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    """Estimate USD cost for a single LLM call from token counts."""
    normalized = model.removeprefix("models/")
    rates = (0.30, 2.50)
    for prefix, pair in DEFAULT_MODEL_PRICING_PER_1M.items():
        if normalized.startswith(prefix):
            rates = pair
            break
    in_cost = (max(0, input_tokens) / 1_000_000.0) * rates[0]
    out_cost = (max(0, output_tokens) / 1_000_000.0) * rates[1]
    return round(in_cost + out_cost, 6)
