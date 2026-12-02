"""Terminal rendering: welcome screen, live status spinner, streamed model output,
tool-call lines, token usage, and the permission prompt."""

from __future__ import annotations

import json
import random
import re
import time
from collections.abc import AsyncIterable
from dataclasses import dataclass

from pydantic_ai import (
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    PartDeltaEvent,
    PartStartEvent,
    RetryPromptPart,
    TextPart,
    TextPartDelta,
    ThinkingPart,
    ThinkingPartDelta,
    ToolCallPart,
    ToolCallPartDelta,
)
from pydantic_ai.usage import RunUsage
from rich.console import Console, Group
from rich.live import Live
from rich.markup import escape
from rich.padding import Padding
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

from maxie_agent import __version__
from maxie_agent.activity import VERBS, call_title, diff_lines, result_lines
from maxie_agent.config import Settings
from maxie_agent.mentions import Expanded
from maxie_agent.permissions import Answer, Category, parse_answer
from maxie_agent.usage import SessionUsage, fmt_duration, fmt_tokens

MAX_DETAIL_LINES = 150
CATEGORY_STYLE = {Category.READ: "cyan", Category.WRITE: "yellow", Category.SHELL: "magenta"}
ALWAYS_SCOPE = {
    Category.READ: "all reads this session",
    Category.WRITE: "all writes this session",
    Category.SHELL: "this exact command this session",
}
DESTRUCTIVE = re.compile(
    r"\brm\s+-\w*[rf]|\brmdir\s+/s|\bdel\s+/[sq]|\bformat\s+[a-z]:|\bgit\s+(reset\s+--hard|clean\s+-\w*f|push\s+.*--force)"
    r"|\bdrop\s+(table|database)\b|\bmkfs\b|\bshutdown\b|Remove-Item\b.*-Recurse",
    re.IGNORECASE,
)

# (command, what it does). cli.handle_command implements them; keep the two in step.
COMMANDS = (
    ("/help", "show this help"),
    ("/usage", "token usage for this session  (also /tokens)"),
    ("/clear", "forget the conversation and start fresh"),
    ("/perms", "show what is approved this session"),
    ("/reset-perms", 'revoke all "always" approvals'),
    ("/think", "show / hide model reasoning"),
    ("/exit", "quit  (also /quit, Ctrl+D)"),
)
USAGE_TIPS = (
    ("Ask in plain words", "maxie> add input validation to the signup form"),
    ("", "maxie> why does `npm test` fail? fix it"),
    ("Attach files", "maxie> explain @src/app.py   (type @ to pick a file or folder)"),
    ("Approve each action", "y yes   a always   n no   or type what to do instead"),
    ("Interrupt / quit", "Ctrl+C stops the current reply   Ctrl+D or /exit quits"),
    ("Project rules", "put standing instructions in MAXIE.md at the workspace root"),
)

# Status-line verbs, picked at random each turn, in the spirit of Claude Code's spinner.
SPINNER_VERBS = (
    "Accomplishing", "Baking", "Brewing", "Calculating", "Cerebrating", "Churning", "Coalescing",
    "Cogitating", "Computing", "Conjuring", "Considering", "Cooking", "Crafting", "Crunching",
    "Deliberating", "Divining", "Forging", "Generating", "Hatching", "Ideating", "Inferring",
    "Manifesting", "Marinating", "Mulling", "Musing", "Noodling", "Percolating", "Pondering",
    "Processing", "Puzzling", "Reticulating", "Ruminating", "Simmering", "Spinning", "Stewing",
    "Synthesizing", "Thinking", "Tinkering", "Transmuting", "Vibing", "Whirring", "Working",
)
DONE_VERBS = ("Baked", "Brewed", "Churned", "Cooked", "Crunched", "Forged", "Simmered", "Worked")


@dataclass(frozen=True)
class Glyphs:
    frames: tuple[str, ...]
    mark: str
    ellipsis: str
    up: str
    down: str
    sep: str
    dot: str  # bullet of a message or tool call
    elbow: str  # in front of a tool's result


UNICODE_GLYPHS = Glyphs(("·", "✢", "✳", "✶", "✻", "✽", "✻", "✶", "✳", "✢"), "✻", "…", "↑", "↓", " · ", "●", "⎿")
ASCII_GLYPHS = Glyphs(("-", "\\", "|", "/"), "*", "...", "in", "out", " | ", "*", "`-")


class _Status:
    """The live line under the output while Maxie works: `✻ Pondering… (12s · ↓ 340 tokens · …)`."""

    def __init__(self, ui: UI):
        self.ui = ui

    def __rich__(self) -> Text:
        ui, g = self.ui, self.ui.glyphs
        elapsed = time.monotonic() - ui.turn_start
        parts = [fmt_duration(elapsed)]
        if tokens := ui.live_output_tokens():
            parts.append(f"{g.down} {fmt_tokens(tokens)} tokens")
        if ui.activity:
            parts.append(ui.activity)
        parts.append("ctrl+c to interrupt")
        line = Text()
        line.append(f"{g.frames[int(elapsed * 8) % len(g.frames)]} {ui.verb}{g.ellipsis} ", style="bold cyan")
        line.append(f"({g.sep.join(parts)})", style="dim")
        return line


class UI:
    def __init__(self, settings: Settings, console: Console | None = None):
        self.settings = settings
        self.console = console or Console(highlight=False)
        ascii_only = self.console.legacy_windows or not (self.console.encoding or "").lower().startswith("utf")
        self.glyphs = ASCII_GLYPHS if ascii_only else UNICODE_GLYPHS
        self._at_line_start = True
        self._mode: str | None = None  # "text" | "thinking" | "tool"
        self._streamed_text = False
        self._indent_next = False  # streamed text: indent the next line under its bullet
        # tool calls: announced but not started, the one running, and a write's diff
        self._queue: list[ToolCallPart] = []
        self._running: ToolCallPart | None = None
        self._write_diff: str | None = None
        self._diff_shown = False  # the permission prompt already showed _write_diff
        # live status line
        self._live: Live | None = None
        self.turn_start = time.monotonic()
        self.verb = SPINNER_VERBS[0]
        self.activity: str | None = None  # "thinking", "Read(src/app.py)", ...
        self.run_usage: RunUsage | None = None  # the running agent's usage, updated by pydantic-ai
        self._live_chars = 0  # chars streamed by the in-flight response, not yet in run_usage
        self._counted_out = 0

    # ------------------------------------------------------------ basics

    def banner(self) -> None:
        s, g = self.settings, self.glyphs
        reads = "[green]auto-approved[/]" if s.allow_read else "ask"
        body = Table.grid(padding=(0, 2))
        body.add_column(style="dim")
        body.add_column()
        body.add_row("model", f"[cyan]{escape(s.model)}[/]")
        body.add_row("workspace", f"[cyan]{escape(str(s.workspace))}[/]")
        body.add_row("context", f"{fmt_tokens(s.context_window)} tokens")
        body.add_row("approvals", f"reads {reads}{g.sep}writes ask{g.sep}shell ask")
        title = Text.from_markup(f"[bold cyan]{g.mark}[/] Welcome to [bold]Maxie[/] [dim]v{__version__}[/]")
        subtitle = Text("local coding agent on Ollama", style="dim")
        self.console.print(Panel.fit(Group(title, subtitle, Text(), body), border_style="cyan", padding=(0, 2)))
        self.show_help()

    def show_help(self) -> None:
        cmds = Table.grid(padding=(0, 3))
        cmds.add_column(style="bold cyan", no_wrap=True)
        cmds.add_column()
        for name, what in COMMANDS:
            cmds.add_row(name, what)
        tips = Table.grid(padding=(0, 3))
        tips.add_column(style="bold", no_wrap=True)
        tips.add_column(style="dim")
        for label, example in USAGE_TIPS:
            tips.add_row(label, escape(example))
        self.console.print()
        self.console.print(" [bold]Commands[/]")
        self.console.print(Padding(cmds, (0, 0, 1, 3)))
        self.console.print(" [bold]Usage[/]")
        self.console.print(Padding(tips, (0, 0, 1, 3)))

    def show_usage(self, usage: SessionUsage) -> None:
        window = self.settings.context_window
        t = Table.grid(padding=(0, 2))
        t.add_column(style="bold")
        t.add_column(justify="right")
        t.add_column(style="dim")
        t.add_row("input", f"{usage.input_tokens:,}", "prompt tokens sent (each request re-sends the conversation)")
        t.add_row("output", f"{usage.output_tokens:,}", "tokens the model generated")
        t.add_row("total", f"{usage.total_tokens:,}", "")
        t.add_row("requests", f"{usage.requests:,}", f"over {usage.turns} turn(s), {usage.tool_calls} tool call(s)")
        if usage.context_tokens:
            pct = 100 * usage.context_tokens / window
            t.add_row("context", f"{usage.context_tokens:,}",
                      f"{pct:.0f}% of the {fmt_tokens(window)} window at the last request")
        else:
            t.add_row("context", "-", f"window {fmt_tokens(window)} tokens")
        self.console.print(Panel.fit(t, title="Session usage", title_align="left", border_style="cyan"))

    def show_attachments(self, expanded: Expanded) -> None:
        """The @-mentioned files sent with the prompt, and any that could not be."""
        for a in expanded.attached:
            self.console.print(f"  [cyan]@[/] {escape(a.path)} [dim]({escape(a.note)})[/]")
        for problem in expanded.problems:
            self.warn(escape(problem))

    def info(self, msg: str) -> None:
        self.console.print(msg)

    def warn(self, msg: str) -> None:
        self.stop_spinner()
        self.ensure_newline()
        self.console.print(f"[yellow]! {msg}[/]")

    def error(self, msg: str) -> None:
        self.stop_spinner()
        self.ensure_newline()
        self.console.print(f"[bold red]x {msg}[/]")

    def ensure_newline(self) -> None:
        if not self._at_line_start:
            self.console.print()
            self._at_line_start = True

    def _write(self, s: str, style: str | None = None) -> None:
        if not s:
            return
        self.console.print(s, end="", style=style, markup=False, highlight=False, soft_wrap=True)
        self._at_line_start = s.endswith("\n")

    # ------------------------------------------------------------ status spinner

    def _start_spinner(self) -> None:
        """Show the live status line. Only on a real terminal, and never mid-line: Live redraws
        whole lines, so partial streamed text and input() prompts need it stopped."""
        if self._live is not None or not self.console.is_terminal:
            return
        self.ensure_newline()
        self._live = Live(_Status(self), console=self.console, refresh_per_second=10, transient=True)
        self._live.start()

    def stop_spinner(self) -> None:
        if self._live is not None:
            live, self._live = self._live, None
            live.stop()

    def live_output_tokens(self) -> int:
        """Output tokens so far this turn: exact for finished requests, ~4 chars/token for the one streaming."""
        done = self.run_usage.output_tokens if self.run_usage else 0
        if done != self._counted_out:  # a response finished; its tokens are now in run_usage
            self._counted_out = done
            self._live_chars = 0
        return done + self._live_chars // 4

    def _count(self, chunk: object) -> None:
        if isinstance(chunk, str):
            self._live_chars += len(chunk)
        elif chunk:
            self._live_chars += len(json.dumps(chunk, default=str))

    # ------------------------------------------------------------ streaming

    def start_turn(self) -> None:
        self._mode = None
        self._streamed_text = False
        self._at_line_start = True
        self._indent_next = False
        self._queue.clear()
        self._running = None
        self._write_diff, self._diff_shown = None, False
        self.turn_start = time.monotonic()
        self.verb = random.choice(SPINNER_VERBS)
        self.activity = None
        self.run_usage = None
        self._live_chars = 0
        self._counted_out = 0
        self._start_spinner()

    def end_turn(self, output: str | None, usage: RunUsage | None = None, context_tokens: int | None = None) -> None:
        self.stop_spinner()
        if output and not self._streamed_text:
            self._text(output)
        self.ensure_newline()
        self.console.print()
        self.console.print(self.turn_summary(usage, context_tokens))
        self.console.print()

    def turn_summary(self, usage: RunUsage | None, context_tokens: int | None) -> Text:
        """`✻ Brewed for 1m 12s · ↑ 8.2k ↓ 412 tokens · 3 requests · context 9.1k/32.8k (28%)`"""
        g = self.glyphs
        parts = [f"{random.choice(DONE_VERBS)} for {fmt_duration(time.monotonic() - self.turn_start)}"]
        if usage is not None and (usage.input_tokens or usage.output_tokens):
            parts.append(f"{g.up} {fmt_tokens(usage.input_tokens)} {g.down} {fmt_tokens(usage.output_tokens)} tokens")
        if usage is not None and usage.requests > 1:
            parts.append(f"{usage.requests} requests")
        line = Text(f"{g.mark} ", style="cyan")
        line.append(g.sep.join(parts), style="dim")
        if context_tokens:
            window = self.settings.context_window
            pct = 100 * context_tokens / window
            line.append(g.sep, style="dim")
            line.append(f"context {fmt_tokens(context_tokens)}/{fmt_tokens(window)} ({pct:.0f}%)",
                        style="yellow" if pct >= 80 else "dim")
        return line

    # Each message, thought and tool call is its own block with a bullet, like Claude Code:
    #   ● Read(src/app.py)
    #     ⎿  Read 120 lines
    #
    #   ● The bug is in ...

    def _begin_item(self) -> None:
        """Start a new block: a blank line after whatever came before."""
        self.stop_spinner()
        self.ensure_newline()
        self.console.print()

    def _write_indented(self, s: str, style: str | None = None) -> None:
        """Write streamed text with its continuation lines indented under the block's bullet."""
        out = []
        for piece in re.split(r"(\n)", s):
            if piece == "\n":
                out.append("\n")
                self._indent_next = True
            elif piece:
                if self._indent_next:
                    out.append("  ")
                    self._indent_next = False
                out.append(piece)
        self._write("".join(out), style)

    def _text(self, s: str) -> None:
        self._count(s)
        if self._mode != "text":
            s = s.lstrip()
            if not s:
                return  # leading whitespace: open the block at the first real text
            self._begin_item()
            self._mode = "text"
            self._indent_next = False
            self._write(f"{self.glyphs.dot} ", style="bold")
        else:
            self.stop_spinner()
        self.activity = None
        self._streamed_text = True
        self._write_indented(s)

    def _thinking(self, s: str) -> None:
        self._count(s)
        g = self.glyphs
        if not self.settings.show_thinking and self.console.is_terminal:
            # The status line stands in for the reasoning text.
            self.activity = "thinking"
            if self._mode == "text":
                self._mode = "thinking"  # text after this opens a new block
            self._start_spinner()
            return
        if self._mode != "thinking":
            if self.settings.show_thinking:
                s = s.lstrip()
                if not s:
                    return
            self._begin_item()
            self._mode = "thinking"
            self._write(f"{g.mark} Thinking{g.ellipsis}\n", style="dim italic")
            self._indent_next = True
        else:
            self.stop_spinner()
        if self.settings.show_thinking:
            self._write_indented(s, style="dim italic")

    def _tool_args(self, chunk: object, tool_name: str | None = None) -> None:
        """The model is writing a tool call (can take minutes for a big file on CPU)."""
        self._count(chunk)
        if self._mode in ("text", "thinking"):
            self._mode = "tool"
        if tool_name:
            self.activity = f"preparing {VERBS.get(tool_name, tool_name)}"
        self._start_spinner()

    def _queue_call(self, part: ToolCallPart) -> None:
        """pydantic-ai announces every call of a batch before running any of them, then runs
        Maxie's sequential tools in order. So a call's header is printed when it starts, right
        before its permission prompt and its result."""
        self._queue.append(part)
        if self._running is None:
            self._start_next_call()

    def _start_next_call(self) -> None:
        if not self._queue:
            self._running = None
            self.activity = None  # back to waiting on the model
            self._start_spinner()
            return
        part = self._running = self._queue.pop(0)
        self._write_diff, self._diff_shown = None, False
        verb, inner = call_title(part.tool_name, _call_args(part))
        self._begin_item()
        self._mode = "tool"
        line = Text(f"{self.glyphs.dot} ", style="green")
        line.append(verb, style="bold")
        line.append(f"({inner})")
        self.console.print(line, no_wrap=True, overflow="ellipsis")
        title = f"{verb}({inner})"
        self.activity = title if len(title) <= 50 else title[:49] + self.glyphs.ellipsis
        self._start_spinner()

    def _tool_result(self, event: FunctionToolResultEvent) -> None:
        part = event.part
        if self._running is None or self._running.tool_call_id != part.tool_call_id:
            # Not the call shown as running: show this one's header first.
            call = next((c for c in self._queue if c.tool_call_id == part.tool_call_id), None)
            if call is not None:
                self._queue.remove(call)
            self._queue.insert(0, call or ToolCallPart(part.tool_name, {}, part.tool_call_id))
            self._start_next_call()
        if isinstance(part, RetryPromptPart):
            content = part.content if isinstance(part.content, str) else "invalid arguments"
            outcome = "retried"
        else:
            content, outcome = part.content, getattr(part, "outcome", "success")
        lines = result_lines(part.tool_name, _call_args(self._running), content, outcome, self._write_diff)
        if self._write_diff and not self._diff_shown:
            lines += diff_lines(self._write_diff)  # auto-approved: no prompt showed this change
        self._print_result(lines)
        self._running = None
        self._start_next_call()

    def _print_result(self, lines: list[tuple[str, str]]) -> None:
        for i, (text, style) in enumerate(lines):
            line = Text(f"  {self.glyphs.elbow}  " if i == 0 else "     ", style="dim")
            line.append(_clean(text), style=style)
            self.console.print(line, no_wrap=True, overflow="ellipsis")

    def note_auto_approved(self, category: Category, summary: str, detail: str | None) -> None:
        """PermissionGate.on_auto: keep an auto-approved write's diff to show under its result."""
        if category is Category.WRITE:
            self._write_diff, self._diff_shown = detail, False

    async def handle_events(self, ctx, events: AsyncIterable) -> None:
        """pydantic-ai event_stream_handler."""
        self.run_usage = ctx.usage
        async for event in events:
            if isinstance(event, PartStartEvent):
                if isinstance(event.part, TextPart):
                    self._text(event.part.content)
                elif isinstance(event.part, ThinkingPart):
                    self._thinking(event.part.content)
                elif isinstance(event.part, ToolCallPart):
                    self._tool_args(event.part.args, event.part.tool_name)
            elif isinstance(event, PartDeltaEvent):
                if isinstance(event.delta, TextPartDelta):
                    self._text(event.delta.content_delta)
                elif isinstance(event.delta, ThinkingPartDelta) and event.delta.content_delta:
                    self._thinking(event.delta.content_delta)
                elif isinstance(event.delta, ToolCallPartDelta):
                    self._tool_args(event.delta.args_delta)
            elif isinstance(event, FunctionToolCallEvent):
                self._queue_call(event.part)
            elif isinstance(event, FunctionToolResultEvent):
                self._tool_result(event)

    # ------------------------------------------------------------ permission prompt

    def ask_permission(self, category: Category, summary: str, detail: str | None) -> tuple[Answer, str | None]:
        self.stop_spinner()  # input() below cannot share the terminal with a live line
        self.ensure_newline()
        if category is Category.WRITE:
            self._write_diff, self._diff_shown = detail, True
        color = CATEGORY_STYLE[category]
        self.console.print(
            Panel(Text(summary), title=f"Maxie wants to [bold]{category.value.upper()}[/]",
                  title_align="left", border_style=color, expand=False),
        )
        if detail:
            self._print_detail(category, detail)
        if category is Category.SHELL and DESTRUCTIVE.search(summary):
            self.console.print("[bold red]  warning: this command looks destructive[/]")
        self.console.print(
            f"  [bold]y[/] yes   [bold]a[/] always ({ALWAYS_SCOPE[category]})   [bold]n[/] no   "
            "[dim]or type what to do instead[/]"
        )
        try:
            raw = self.console.input(f"[{color}]allow?[/] ")
        except EOFError:
            raw = "n"
        self._at_line_start = True
        answer, feedback = parse_answer(raw)
        label = {Answer.YES: "[green]allowed[/]", Answer.ALWAYS: "[green]allowed (always)[/]"}.get(
            answer, "[red]denied[/]"
        )
        self.console.print(f"  {label}")
        self._mode = "tool"
        self._start_spinner()
        return answer, feedback

    def _print_detail(self, category: Category, detail: str) -> None:
        lines = detail.splitlines()
        extra = len(lines) - MAX_DETAIL_LINES
        body = "\n".join(lines[:MAX_DETAIL_LINES])
        if category is Category.WRITE:
            self.console.print(Syntax(body, "diff", theme="ansi_dark", word_wrap=True, background_color="default"))
        else:
            self.console.print(f"  [dim]{escape(body)}[/]")
        if extra > 0:
            self.console.print(f"  [yellow]... {extra} more diff lines not shown[/]")


_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|[\x00-\x08\x0b-\x1f\x7f]")


def _clean(text: str) -> str:
    """Tool output shown in the terminal: last carriage-return segment, no escape codes."""
    return _ANSI.sub("", text.rsplit("\r", 1)[-1])


def _call_args(part: ToolCallPart | None) -> dict:
    if part is None:
        return {}
    try:
        args = part.args_as_dict()
    except (ValueError, json.JSONDecodeError):
        return {"args": str(part.args)}
    return args if isinstance(args, dict) else {"args": str(args)}
