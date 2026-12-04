"""Runtime settings. Precedence: CLI flag > environment variable > default."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _approvals_file() -> Path | None:
    """Where "always" answers are saved. MAXIE_APPROVALS_FILE= (empty) keeps them per session."""
    raw = os.environ.get("MAXIE_APPROVALS_FILE")
    if raw is None:
        return Path.home() / ".maxie" / "permissions.json"
    return Path(raw).expanduser() if raw.strip() else None


@dataclass
class Settings:
    workspace: Path = field(default_factory=Path.cwd)
    model: str = field(default_factory=lambda: os.environ.get("MAXIE_MODEL", "qwen3.8:latest"))
    base_url: str = field(
        default_factory=lambda: os.environ.get("MAXIE_OLLAMA_URL", "http://localhost:11434/v1")
    )
    command_timeout: int = field(default_factory=lambda: _env_int("MAXIE_CMD_TIMEOUT", 120))
    max_steps: int = field(default_factory=lambda: _env_int("MAXIE_MAX_STEPS", 60))
    # Only used to show how full the context is; Ollama's own setting decides the real size.
    context_window: int = field(default_factory=lambda: _env_int("MAXIE_CONTEXT_WINDOW", 32_768))
    allow_read: bool = False
    approvals_file: Path | None = field(default_factory=_approvals_file)
    show_thinking: bool = False

    # Limits sized for local models with ~32k-token context windows.
    max_tool_output_chars: int = 12_000
    read_file_max_lines: int = 400
    history_char_budget: int = 60_000
    mention_max_chars: int = 24_000  # all @-attached files in one prompt, together

    def __post_init__(self) -> None:
        self.workspace = Path(self.workspace).expanduser().resolve()
