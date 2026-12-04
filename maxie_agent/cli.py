"""Maxie terminal REPL."""

from __future__ import annotations

import argparse
import dataclasses
import sys
from pathlib import Path

import httpx
from pydantic_ai import (
    ModelAPIError,
    ModelMessage,
    ModelResponse,
    ThinkingPart,
    UnexpectedModelBehavior,
    UsageLimitExceeded,
    UsageLimits,
)
from rich.markup import escape

from maxie_agent import __version__
from maxie_agent.agent import build_agent
from maxie_agent.config import Settings
from maxie_agent.mentions import expand_mentions, mention_prompt_session
from maxie_agent.permissions import ApprovalStore, Category, PermissionGate
from maxie_agent.tools import MaxieDeps
from maxie_agent.ui import UI
from maxie_agent.usage import SessionUsage, last_request_tokens


# ---------------------------------------------------------------- history

class History:
    """Conversation memory, trimmed by whole turns so tool call/return pairs stay intact."""

    def __init__(self, char_budget: int):
        self.char_budget = char_budget
        self.turns: list[list[ModelMessage]] = []
        self.dropped = 0

    def messages(self) -> list[ModelMessage]:
        return [m for turn in self.turns for m in turn]

    def add(self, new_messages: list[ModelMessage]) -> int:
        """Store a finished turn. Returns how many old turns were dropped to fit the budget."""
        self.turns.append([_strip_thinking(m) for m in new_messages])
        dropped = 0
        while len(self.turns) > 1 and sum(map(_turn_size, self.turns)) > self.char_budget:
            self.turns.pop(0)
            dropped += 1
        self.dropped += dropped
        return dropped

    def clear(self) -> None:
        self.turns.clear()
        self.dropped = 0


def _strip_thinking(msg: ModelMessage) -> ModelMessage:
    """Reasoning text is not needed in later turns and eats the small local context window."""
    if isinstance(msg, ModelResponse):
        parts = [p for p in msg.parts if not isinstance(p, ThinkingPart)]
        if parts and len(parts) != len(msg.parts):
            return dataclasses.replace(msg, parts=parts)
    return msg


def _turn_size(turn: list[ModelMessage]) -> int:
    size = 0
    for msg in turn:
        for part in msg.parts:
            size += len(str(getattr(part, "content", "") or ""))
            size += len(str(getattr(part, "args", "") or ""))
    return size


# ---------------------------------------------------------------- setup

def parse_args(argv: list[str] | None) -> Settings:
    defaults = Settings()
    ap = argparse.ArgumentParser(prog="maxie", description="Maxie - local, permission-gated coding agent (Ollama).")
    ap.add_argument("-w", "--workspace", type=Path, default=Path.cwd(), help="folder Maxie may work in (default: current folder)")
    ap.add_argument("-m", "--model", default=defaults.model, help=f"Ollama model (default: {defaults.model})")
    ap.add_argument("--base-url", default=defaults.base_url, help=f"Ollama OpenAI-compatible URL (default: {defaults.base_url})")
    ap.add_argument("--allow-read", action="store_true", help="auto-approve all reads; still ask for writes and commands")
    ap.add_argument("--timeout", type=int, default=defaults.command_timeout, help="shell command timeout in seconds")
    ap.add_argument("--max-steps", type=int, default=defaults.max_steps, help="max model requests per reply")
    ap.add_argument("--show-thinking", action="store_true", help="print model reasoning")
    ap.add_argument("--version", action="version", version=f"maxie {__version__}")
    a = ap.parse_args(argv)
    return Settings(
        workspace=a.workspace,
        model=a.model,
        base_url=a.base_url,
        command_timeout=a.timeout,
        max_steps=a.max_steps,
        allow_read=a.allow_read,
        show_thinking=a.show_thinking,
    )


def check_ollama(settings: Settings) -> str | None:
    """Return a warning if Ollama is unreachable or the model is not pulled."""
    root = settings.base_url.rstrip("/").removesuffix("/v1")
    try:
        resp = httpx.get(f"{root}/api/tags", timeout=3)
        resp.raise_for_status()
    except httpx.HTTPError:
        return f"Cannot reach Ollama at {root}. Start it with `ollama serve` (or open the Ollama app)."
    names = {m.get("name") for m in resp.json().get("models", [])}
    wanted = settings.model if ":" in settings.model else f"{settings.model}:latest"
    if wanted not in names:
        return f"Model '{settings.model}' is not pulled. Run: ollama pull {settings.model}"
    return None


def _make_reader(settings: Settings):
    """prompt_toolkit gives line editing, history and @-file completion; fall back to input()
    when not a TTY."""
    if sys.stdin.isatty():
        try:
            from prompt_toolkit.formatted_text import HTML

            session = mention_prompt_session(settings.workspace)
            return lambda: session.prompt(HTML("<ansicyan><b>maxie&gt;</b></ansicyan> "))
        except Exception:  # noqa: BLE001 - any terminal incompatibility -> plain input
            pass
    return lambda: input("maxie> ")


# ---------------------------------------------------------------- REPL

def handle_command(
    cmd: str, ui: UI, settings: Settings, gate: PermissionGate, history: History, usage: SessionUsage
) -> bool:
    """Run a /command (listed in ui.COMMANDS). Returns False when Maxie should exit."""
    name = cmd.split()[0].lower()
    if name in ("/exit", "/quit", "/q"):
        return False
    if name == "/help":
        ui.show_help()
    elif name in ("/usage", "/tokens"):
        ui.show_usage(usage)
    elif name == "/clear":
        history.clear()
        usage.context_tokens = 0
        ui.info("[green]Conversation cleared.[/]")
    elif name == "/perms":
        ui.info(escape(gate.describe()))
    elif name == "/reset-perms":
        gate.reset()
        ui.info('[green]All "always" approvals revoked, saved ones too.[/]')
    elif name == "/think":
        settings.show_thinking = not settings.show_thinking
        ui.info(f"Model reasoning {'shown' if settings.show_thinking else 'hidden'}.")
    else:
        ui.warn(f"Unknown command {name}. Type /help.")
    return True


def run_turn(text: str, agent, deps: MaxieDeps, history: History, ui: UI, usage: SessionUsage) -> None:
    expanded = expand_mentions(text, deps.settings)
    ui.show_attachments(expanded)
    ui.start_turn()
    result = None
    try:
        result = agent.run_sync(
            expanded.prompt,
            deps=deps,
            message_history=history.messages(),
            event_stream_handler=ui.handle_events,
            usage_limits=UsageLimits(request_limit=deps.settings.max_steps),
        )
    except KeyboardInterrupt:
        ui.warn("Interrupted. This reply was discarded; the conversation before it is kept.")
    except UsageLimitExceeded:
        ui.error(
            f"Stopped after {deps.settings.max_steps} steps. Ask for a smaller piece of the task, "
            "or raise --max-steps."
        )
    except ModelAPIError as e:
        ui.error(f"Model error: {e}. Is Ollama running and the model pulled?")
    except UnexpectedModelBehavior as e:
        ui.error(f"The model misbehaved: {e}. Try rephrasing, or /clear and start again.")
    finally:
        ui.stop_spinner()  # restore the terminal even on an unexpected exception

    if result is None:
        # A failed or interrupted reply still spent tokens: count what pydantic-ai recorded.
        ui.end_turn(None, ui.run_usage)
        usage.add(ui.run_usage)
        return

    run_usage = result.usage
    context = last_request_tokens(result.new_messages())
    usage.add(run_usage, context)
    ui.end_turn(result.output, run_usage, context)
    if dropped := history.add(result.new_messages()):
        ui.warn(f"Context is full: forgot the oldest {dropped} turn(s). Use /clear between unrelated tasks.")


def main(argv: list[str] | None = None) -> int:
    settings = parse_args(argv)
    ui = UI(settings)
    if not settings.workspace.is_dir():
        ui.error(f"Workspace {settings.workspace} is not a folder.")
        return 2

    gate = PermissionGate(
        ask=ui.ask_permission,
        on_auto=ui.note_auto_approved,
        preapproved={Category.READ} if settings.allow_read else set(),
        store=ApprovalStore(settings.approvals_file, settings.workspace) if settings.approvals_file else None,
        on_warning=ui.warn,
    )
    deps = MaxieDeps(settings=settings, gate=gate)
    agent = build_agent(settings)
    history = History(settings.history_char_budget)
    usage = SessionUsage()

    ui.banner()
    if warning := check_ollama(settings):
        ui.warn(warning)
    if gate.has_approvals:
        ui.info("[dim]Remembered approvals for this folder (/reset-perms forgets them):[/]\n" + escape(gate.describe()))

    read_line = _make_reader(settings)
    while True:
        try:
            text = read_line().strip()
        except EOFError:
            break
        except KeyboardInterrupt:
            continue
        if not text:
            continue
        if text.startswith("/"):
            if not handle_command(text, ui, settings, gate, history, usage):
                break
            continue
        run_turn(text, agent, deps, history, ui, usage)

    ui.info("[dim]bye[/]")
    return 0
