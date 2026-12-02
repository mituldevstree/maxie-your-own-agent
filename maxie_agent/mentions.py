"""@-mentions: tag workspace files or folders in a prompt with `@path` to attach them.

At the prompt, typing `@` opens a menu of workspace paths that works like Claude Code's: the first
match is highlighted, Up/Down move the highlight, Enter or Tab inserts it (a folder keeps the menu
open on its contents), Esc closes it, and every edit inside the mention re-filters the list.
When the line is sent, each
`@path` that names something inside the workspace is read and appended to the prompt in the same
form read_file / list_dir would return it, so the model needs no tool call for it. The user typed
the path, so these reads are the user's own and do not go through the permission gate.
"""

from __future__ import annotations

import math
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from prompt_toolkit import PromptSession
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.completion import CompleteEvent, Completer, Completion, ThreadedCompleter
from prompt_toolkit.document import Document
from prompt_toolkit.filters import has_completions
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent

from maxie_agent.config import Settings
from maxie_agent.tools import IGNORE_DIRS, _is_binary, _read_text, dir_view, numbered_view

# `@` at the start or after a non-word character (so `me@example.com` is not a mention), then a
# quoted path (for names with spaces) or a run of non-space characters.
MENTION = re.compile(r'(?<![\w@])@(?:"([^"]+)"|([^\s"]+))')
# The mention being typed, up to the cursor: `@src/ap` or `@"my fi`.
_TYPING = re.compile(r'(?<![\w@])@("[^"]*|[^\s"]*)$')
# Prose punctuation after a mention: "look at @app.py, then ...".
TRAILING_PUNCT = ".,;:!?)]}'"

ATTACH_HEADER = (
    "The user attached the following with @. They are already read for you (line numbers are not "
    "part of the files), so use them instead of calling read_file or list_dir for them again."
)


@dataclass
class Attachment:
    path: str  # workspace-relative, posix
    note: str  # "120 lines", "folder listing", ...


@dataclass
class Expanded:
    prompt: str  # what the model gets: the user's text, then the attachments
    attached: list[Attachment] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def find_mentions(text: str) -> list[str]:
    """The raw path of every @-mention in `text`, in order."""
    return [m.group(1) or m.group(2) for m in MENTION.finditer(text)]


def _resolve(root: Path, raw: str) -> tuple[Path | None, str]:
    """(path, "") for an existing path inside the workspace, else (None, why not)."""
    stripped = raw.rstrip(TRAILING_PUNCT)
    for candidate in dict.fromkeys(c for c in (stripped, raw) if c):
        p = Path(candidate).expanduser()
        if not p.is_absolute():
            p = root / p
        try:
            p = p.resolve()
        except OSError:
            continue
        if p != root and not p.is_relative_to(root):
            return None, "is outside the workspace"
        if p.exists():
            return p, ""
    return None, "was not found in the workspace"


def expand_mentions(text: str, settings: Settings) -> Expanded:
    """Attach every @-mentioned file (numbered, as read_file shows it) or folder (as list_dir
    shows it). Missing, outside, binary or over-budget mentions stay plain text and are reported."""
    root = settings.workspace
    out = Expanded(text)
    blocks: list[str] = []
    seen: set[Path] = set()
    used = 0
    for raw in find_mentions(text):
        p, why = _resolve(root, raw)
        if p is None:
            out.problems.append(f"@{raw} {why}; left as plain text.")
            continue
        if p in seen:
            continue
        seen.add(p)
        name = "." if p == root else p.relative_to(root).as_posix()
        try:
            if p.is_dir():
                kind, body, note = "folder", dir_view(p, name), "folder listing"
            elif _is_binary(p):
                out.problems.append(f"@{name} is a binary file; not attached.")
                continue
            else:
                content = _read_text(p)[0]
                lines = content.split("\n")
                limit = settings.read_file_max_lines
                body = numbered_view(lines, name, 1, limit, settings.max_tool_output_chars)
                kind = "file"
                n = len(content.splitlines())
                note = f"{n} lines" if len(lines) <= limit else f"first {limit} of {n} lines"
        except OSError as e:
            out.problems.append(f"@{name} could not be read ({e.strerror or e}); not attached.")
            continue
        if used + len(body) > settings.mention_max_chars:
            out.problems.append(
                f"@{name} not attached: attachments are limited to {settings.mention_max_chars:,} "
                "characters per message. Ask Maxie to read it instead."
            )
            continue
        used += len(body)
        blocks.append(f'<{kind} path="{name}">\n{body}\n</{kind}>')
        out.attached.append(Attachment(name, note))
    if blocks:
        out.prompt = f"{text}\n\n{ATTACH_HEADER}\n\n" + "\n\n".join(blocks)
    return out


# ---------------------------------------------------------------- completion

class FileIndex:
    """Workspace paths for @-completion: files, and folders ending in '/', skipping IGNORE_DIRS.
    Rescanned when older than `ttl` seconds, so new files show up."""

    def __init__(self, root: Path, ttl: float = 10.0, max_entries: int = 20_000):
        self.root = root
        self.ttl = ttl
        self.max_entries = max_entries
        self._paths: list[str] = []
        self._built = -math.inf

    def paths(self) -> list[str]:
        if time.monotonic() - self._built > self.ttl:
            self._paths = self._scan()
            self._built = time.monotonic()
        return self._paths

    def _scan(self) -> list[str]:
        out: list[str] = []
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = sorted(d for d in dirnames if d not in IGNORE_DIRS)
            base = Path(dirpath).relative_to(self.root).as_posix()
            prefix = "" if base == "." else f"{base}/"
            out.extend(f"{prefix}{d}/" for d in dirnames)
            out.extend(f"{prefix}{f}" for f in sorted(filenames))
            if len(out) >= self.max_entries:
                break
        return out[: self.max_entries]


def _in_order(query: str, text: str) -> bool:
    it = iter(text)
    return all(c in it for c in query)


def rank(paths: list[str], query: str, limit: int = 50) -> list[str]:
    """Best matches first: path prefix, name prefix, name substring, path substring, then the
    query's letters in order. Shallower, then shorter, paths win ties."""
    q = query.replace("\\", "/").lower()
    scored = []
    for p in paths:
        low = p.lower()
        name = low.rstrip("/").rsplit("/", 1)[-1]
        if low.startswith(q):
            score = 0
        elif name.startswith(q):
            score = 1
        elif q in name:
            score = 2
        elif q in low:
            score = 3
        elif _in_order(q, low):
            score = 4
        else:
            continue
        scored.append((score, p.rstrip("/").count("/"), len(p), p))
    scored.sort()
    return [s[-1] for s in scored[:limit]]


class MentionCompleter(Completer):
    """Completes the `@path` under the cursor from a FileIndex."""

    def __init__(self, index: FileIndex, limit: int = 50):
        self.index = index
        self.limit = limit

    def get_completions(self, document: Document, complete_event: CompleteEvent):
        m = _TYPING.search(document.text_before_cursor)
        if not m:
            return
        typed = m.group(1)
        # A file ends the mention with a space (closing the menu) unless one already follows.
        space = "" if document.text_after_cursor[:1].isspace() else " "
        for path in rank(self.index.paths(), typed.lstrip('"'), self.limit):
            is_dir = path.endswith("/")
            quoted = " " in path
            if is_dir:
                # No space and, if quoted, no closing quote: the mention goes on into the folder.
                text = f'"{path}' if quoted else path
            else:
                text = (f'"{path}"' if quoted else path) + space
            if text == typed:
                continue  # inserting it would change nothing
            yield Completion(text, start_position=-len(typed), display=path,
                             display_meta="folder" if is_dir else "")


# ---------------------------------------------------------------- prompt

def _mention_keys() -> KeyBindings:
    """Keys while the @ menu is open. Up/Down move the highlight without changing the typed text;
    Enter or Tab inserts the highlighted path; Esc closes the menu. With no menu open these keys
    keep their usual meaning, so Enter sends the message."""
    kb = KeyBindings()

    @kb.add("enter", filter=has_completions)
    @kb.add("tab", filter=has_completions)
    def _accept(event: KeyPressEvent) -> None:
        buf = event.current_buffer
        state = buf.complete_state
        i = state.complete_index if state.complete_index is not None else 0
        # Inserting fires completion again: a folder reopens the menu on its contents.
        buf.apply_completion(state.completions[min(i, len(state.completions) - 1)])

    @kb.add("down", filter=has_completions)
    def _down(event: KeyPressEvent) -> None:
        _move(event.current_buffer, 1)

    @kb.add("up", filter=has_completions)
    def _up(event: KeyPressEvent) -> None:
        _move(event.current_buffer, -1)

    @kb.add("escape", filter=has_completions, eager=True)
    def _close(event: KeyPressEvent) -> None:
        event.current_buffer.complete_state = None

    return kb


def _move(buf: Buffer, step: int) -> None:
    """Move the highlight, wrapping around. Unlike prompt_toolkit's own complete_next, this does
    not write the highlighted path into the input, so typing keeps filtering."""
    state = buf.complete_state
    n = len(state.completions)
    if state.complete_index is None:
        state.complete_index = 0 if step > 0 else n - 1
    else:
        state.complete_index = (state.complete_index + step) % n


def _highlight_first(buf: Buffer) -> None:
    """Highlight the first match as soon as matches arrive. Setting the index directly (rather than
    go_to_completion) highlights it without inserting it."""
    state = buf.complete_state
    if state is not None and state.completions and state.complete_index is None:
        state.complete_index = 0


def _refilter(buf: Buffer) -> None:
    """prompt_toolkit only completes after an insert. Re-run it after any edit inside an @mention
    too (Backspace, Delete, Ctrl+W, paste), so removing a character re-filters the list."""
    if buf.complete_state is None and _TYPING.search(buf.document.text_before_cursor):
        buf.start_completion()


def mention_prompt_session(root: Path, **kwargs) -> PromptSession:
    """A PromptSession with the @ file menu for workspace `root`. Extra kwargs go to PromptSession."""
    session = PromptSession(
        # Threaded so scanning a big workspace never stalls typing.
        completer=ThreadedCompleter(MentionCompleter(FileIndex(root))),
        complete_while_typing=True,
        key_bindings=_mention_keys(),
        **kwargs,
    )
    session.default_buffer.on_completions_changed += _highlight_first
    session.default_buffer.on_text_changed += _refilter
    return session
