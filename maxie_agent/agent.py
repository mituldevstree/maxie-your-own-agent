"""Builds the Maxie agent: local Ollama model + instructions + permission-gated tools."""

from __future__ import annotations

import os
import platform
from datetime import date
from pathlib import Path

from pydantic_ai import Agent, RunContext
from pydantic_ai.models.ollama import OllamaModel
from pydantic_ai.providers.ollama import OllamaProvider

from maxie_agent.config import Settings
from maxie_agent.tools import TOOLS, MaxieDeps

PROMPT_PATH = Path(__file__).parent / "prompts" / "SYSTEM_PROMPT.md"
PROJECT_FILE = "MAXIE.md"
MAX_PROJECT_FILE_CHARS = 8_000

_WINDOWS_SHELL_NOTE = (
    "cmd.exe. Use cmd syntax: `dir`, `type`, `copy`, `move`, `del`, `mkdir a\\b`, chain with `&&`, "
    "set variables with `set X=1`. Bash-only syntax (`ls -la`, `cat`, `rm -rf`, `export`, `$VAR`) will fail."
)
_POSIX_SHELL_NOTE = "/bin/sh (POSIX shell)."


def environment_instructions(ctx: RunContext[MaxieDeps]) -> str:
    shell = _WINDOWS_SHELL_NOTE if os.name == "nt" else _POSIX_SHELL_NOTE
    return (
        "# Environment\n"
        f"- Workspace root: {ctx.deps.root}\n"
        f"- OS: {platform.system()} {platform.release()}\n"
        f"- Shell used by run_command: {shell}\n"
        f"- Today: {date.today().isoformat()}"
    )


def project_instructions(ctx: RunContext[MaxieDeps]) -> str | None:
    """Standing instructions from <workspace>/MAXIE.md, re-read every turn so edits apply at once."""
    path = ctx.deps.root / PROJECT_FILE
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8", errors="replace")[:MAX_PROJECT_FILE_CHARS]
    return f"# Project instructions (from {PROJECT_FILE}, written by the user; follow them)\n{text}"


def build_agent(settings: Settings) -> Agent[MaxieDeps, str]:
    model = OllamaModel(settings.model, provider=OllamaProvider(base_url=settings.base_url))
    base_prompt = PROMPT_PATH.read_text(encoding="utf-8")
    return Agent(
        model,
        name="maxie",
        deps_type=MaxieDeps,
        output_type=str,
        instructions=[base_prompt, environment_instructions, project_instructions],
        tools=TOOLS,
        retries=3,
    )
