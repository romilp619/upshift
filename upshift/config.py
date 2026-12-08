"""Configuration loaded from .env / environment."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path = ROOT / ".env") -> None:
    """Minimal .env loader so we don't add a dependency for a handful of keys."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv()

XAI_API_URL = "https://api.x.ai/v1"
DEFAULT_ANTHROPIC_MODEL = "claude-sonnet-5-5"
DEFAULT_GROK_MODEL = "grok-4.7"


def _default_model() -> str:
    """Explicit UPSHIFT_MODEL wins. Otherwise Grok when it is the only key."""
    chosen = os.environ.get("UPSHIFT_MODEL", "").strip()
    if chosen:
        return chosen
    xai = os.environ.get("XAI_API_KEY", "").strip()
    anthropic_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if xai and not anthropic_key:
        return DEFAULT_GROK_MODEL
    return DEFAULT_ANTHROPIC_MODEL


def resolve_provider(model: str, override: str = "") -> str:
    """``xai`` for first-party Grok, ``anthropic`` for Claude and gateways.

    ``tokenharbor/grok-4.7`` stays on the Anthropic client: Token Harbor speaks
    ``/v1/messages``. A bare ``grok*`` id goes to the xAI API.
    """
    override = (override or "").strip().lower()
    if override in {"xai", "grok"}:
        return "xai"
    if override in {"anthropic", "claude"}:
        return "anthropic"
    if override:
        raise ValueError(
            f"UPSHIFT_PROVIDER must be 'xai' or 'anthropic', got {override!r}"
        )
    name = model.strip().lower()
    if name.startswith("tokenharbor/"):
        return "anthropic"
    if name.startswith("grok"):
        return "xai"
    return "anthropic"


def _xai_base_url() -> str:
    return os.environ.get("XAI_BASE_URL", XAI_API_URL).strip().rstrip("/") or XAI_API_URL


@dataclass
class Config:
    neatlogs_api_key: str = field(default_factory=lambda: os.environ.get("NEATLOGS_API_KEY", ""))
    anthropic_api_key: str = field(default_factory=lambda: os.environ.get("ANTHROPIC_API_KEY", ""))
    xai_api_key: str = field(default_factory=lambda: os.environ.get("XAI_API_KEY", ""))
    model: str = field(default_factory=_default_model)
    # "" means "infer from the model id". "xai" or "anthropic" forces it.
    provider_override: str = field(
        default_factory=lambda: os.environ.get("UPSHIFT_PROVIDER", "").strip().lower()
    )
    neatlogs_endpoint: str = field(
        default_factory=lambda: os.environ.get("NEATLOGS_ENDPOINT", "https://ingest.neatlogs.com")
    )
    # Optional gateway. Token Harbor speaks Anthropic's /v1/messages, so pointing
    # base_url at it keeps the Anthropic SDK and only changes the model string.
    # This is not the xAI base URL; Grok uses xai_base_url.
    base_url: str = field(default_factory=lambda: os.environ.get("UPSHIFT_BASE_URL", ""))
    xai_base_url: str = field(default_factory=_xai_base_url)

    # agent limits
    max_attempts_per_file: int = 3
    full_suite_every: int = 10

    @property
    def provider(self) -> str:
        return resolve_provider(self.model, self.provider_override)

    def missing(self) -> list[str]:
        out = []
        if not self.neatlogs_api_key:
            out.append("NEATLOGS_API_KEY")
        if self.provider == "xai":
            if not self.xai_api_key:
                out.append("XAI_API_KEY")
        elif not self.anthropic_api_key:
            out.append("ANTHROPIC_API_KEY")
        return out

    @property
    def is_claude(self) -> bool:
        """Claude-only request features (adaptive thinking, effort, prompt
        caching) must be omitted for gateway models that do not implement them."""
        return "claude" in self.model.lower()


CONFIG = Config()
