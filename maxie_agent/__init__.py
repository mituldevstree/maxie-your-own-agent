"""Maxie: a local, permission-gated coding agent built on pydantic-ai + Ollama."""

import os

# pydantic-ai prints an observability banner on first use; silence it before it is imported.
os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")

__version__ = "0.1.0"
