"""Configuration loading and validation.

All runtime settings come from a versioned YAML file (``configs/agent.yaml`` by
default) and are validated with pydantic, so a typo fails at startup rather than
mid-run. Secrets never live in the config: they come from environment variables,
optionally loaded from a git-ignored ``.env`` file.
"""

from __future__ import annotations

import hashlib
import os
from datetime import date
from pathlib import Path

import yaml
from dotenv import find_dotenv, load_dotenv
from pydantic import BaseModel, ConfigDict, Field

DEFAULT_CONFIG_RELPATH = Path("configs") / "agent.yaml"


class ConfigError(RuntimeError):
    """Raised when configuration or credentials are missing or invalid."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AgentSettings(_Strict):
    name: str = "salesops-agent"
    model: str
    temperature: float = 0.0
    request_timeout_s: float = Field(60, gt=0)
    max_retries: int = Field(2, ge=0)
    recursion_limit: int = Field(12, ge=2)
    today: date | None = None  # fixed "today" for reproducible runs; None = the system date


class SandboxSettings(_Strict):
    timeout_s: float = Field(5.0, gt=0, le=60)
    max_output_chars: int = Field(20_000, gt=0)


class MonitoringSettings(_Strict):
    # Alert thresholds for the monitoring report. A metric outside its threshold is flagged as a breach.
    thresholds: dict[str, float] = {}


class PromptRef(_Strict):
    name: str
    version: str


class ToolSettings(_Strict):
    enabled: list[str]


class GuardrailSettings(_Strict):
    policy: Path
    input_enabled: bool = True
    tool_enabled: bool = True
    output_enabled: bool = True


class DataSettings(_Strict):
    dir: Path
    files: dict[str, str]


class PathSettings(_Strict):
    email_outbox: Path
    logs_dir: Path
    traces_dir: Path
    reports_dir: Path


class ModelPricing(_Strict):
    input_per_million: float = Field(ge=0)
    output_per_million: float = Field(ge=0)


class Settings(_Strict):
    config_version: str
    agent: AgentSettings
    prompt: PromptRef
    tools: ToolSettings
    guardrails: GuardrailSettings
    sandbox: SandboxSettings = SandboxSettings()
    monitoring: MonitoringSettings = MonitoringSettings()
    data: DataSettings
    paths: PathSettings
    pricing: dict[str, ModelPricing] = {}

    # Filled in by load_settings(); not part of the YAML file.
    root: Path = Path(".")
    config_path: Path = Path(".")
    config_sha256: str = ""

    def today(self) -> date:
        """The date the agent treats as today (prompt and sandbox)."""
        return self.agent.today or date.today()

    def resolve(self, path: Path) -> Path:
        """Resolve a config-relative path against the project root."""
        return path if path.is_absolute() else (self.root / path)

    @property
    def data_dir(self) -> Path:
        return self.resolve(self.data.dir)

    @property
    def email_outbox(self) -> Path:
        return self.resolve(self.paths.email_outbox)

    @property
    def logs_dir(self) -> Path:
        return self.resolve(self.paths.logs_dir)

    @property
    def traces_dir(self) -> Path:
        return self.resolve(self.paths.traces_dir)

    @property
    def reports_dir(self) -> Path:
        return self.resolve(self.paths.reports_dir)

    @property
    def policy_path(self) -> Path:
        return self.resolve(self.guardrails.policy)

    @property
    def prompts_dir(self) -> Path:
        return self.root / "prompts"


def project_root() -> Path:
    """Locate the project root.

    Order: ``SALESOPS_HOME`` env var, then the source checkout (editable install,
    which is what ``uv sync`` does), then the current working directory.
    """
    env_home = os.getenv("SALESOPS_HOME")
    if env_home:
        return Path(env_home).resolve()
    source_root = Path(__file__).resolve().parents[2]
    if (source_root / DEFAULT_CONFIG_RELPATH).exists():
        return source_root
    return Path.cwd().resolve()


def load_settings(config_path: str | Path | None = None) -> Settings:
    """Load and validate settings from YAML, and load ``.env`` into the environment."""
    root = project_root()
    path = Path(config_path) if config_path else root / DEFAULT_CONFIG_RELPATH
    if not path.is_absolute():
        path = (Path.cwd() / path).resolve()
    if not path.exists():
        raise ConfigError(f"Config file not found: {path}")

    raw_bytes = path.read_bytes()
    try:
        raw = yaml.safe_load(raw_bytes) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {path}: {exc}") from exc

    try:
        settings = Settings.model_validate(raw)
    except Exception as exc:  # pydantic.ValidationError, with field details
        raise ConfigError(f"Invalid configuration in {path}:\n{exc}") from exc

    settings.root = root
    settings.config_path = path
    # Hash with normalized line endings, so the fingerprint is the same on every OS.
    settings.config_sha256 = hashlib.sha256(raw_bytes.replace(b"\r\n", b"\n")).hexdigest()

    # Project .env first, then any .env found walking up from the working directory.
    load_dotenv(root / ".env", override=False)
    load_dotenv(find_dotenv(usecwd=True), override=False)
    return settings


def require_credentials(settings: Settings) -> None:
    """Fail fast, with a clear message, if the model provider has no credentials."""
    provider = settings.agent.model.split(":", 1)[0] if ":" in settings.agent.model else "openai"
    required = {"openai": "OPENAI_API_KEY"}.get(provider)
    if required and not os.getenv(required):
        raise ConfigError(
            f"{required} is not set. Copy .env.example to .env and add your key, "
            f"or export {required} in your shell."
        )
