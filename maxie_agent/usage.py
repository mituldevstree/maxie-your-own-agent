"""Token accounting for the session, and the number formats the UI shows them in."""

from __future__ import annotations

from dataclasses import dataclass

from pydantic_ai import ModelMessage, ModelResponse
from pydantic_ai.usage import RunUsage


@dataclass
class SessionUsage:
    """Totals across every turn of this Maxie session, including interrupted ones."""

    turns: int = 0
    requests: int = 0
    tool_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    context_tokens: int = 0  # prompt size of the most recent model request

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def add(self, run: RunUsage | None, context_tokens: int | None = None) -> None:
        self.turns += 1
        if run is not None:
            self.requests += run.requests
            self.tool_calls += run.tool_calls
            self.input_tokens += run.input_tokens
            self.output_tokens += run.output_tokens
        if context_tokens:
            self.context_tokens = context_tokens


def last_request_tokens(messages: list[ModelMessage]) -> int | None:
    """Prompt tokens of the last model request: how full the context window was."""
    for msg in reversed(messages):
        if isinstance(msg, ModelResponse):
            return msg.usage.input_tokens or None
    return None


def fmt_tokens(n: int) -> str:
    """412 -> '412', 8240 -> '8.2k', 128000 -> '128k'."""
    if n < 1000:
        return str(n)
    if n < 100_000:
        return f"{n / 1000:.1f}k".replace(".0k", "k")
    return f"{round(n / 1000)}k"


def fmt_duration(seconds: float) -> str:
    """7 -> '7s', 72 -> '1m 12s', 3720 -> '1h 2m'."""
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m {s % 60}s"
    return f"{s // 3600}h {s % 3600 // 60}m"
