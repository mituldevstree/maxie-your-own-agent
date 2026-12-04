"""Permission gate: every read, write and shell action must be approved by the user."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable


class Category(str, Enum):
    READ = "read"
    WRITE = "write"
    SHELL = "shell"


class Answer(str, Enum):
    YES = "yes"
    ALWAYS = "always"  # read/write: all reads and writes. shell: the programs this command runs.
    ALWAYS_ALL = "always_all"  # shell: every command
    NO = "no"


@dataclass
class Decision:
    allowed: bool
    feedback: str | None = None  # free text the user typed instead of y/a/n

    def denial_message(self, action: str) -> str:
        msg = f"DENIED: the user did not allow {action}."
        if self.feedback:
            msg += f" User says: {self.feedback}"
        else:
            msg += " Do not retry the same action; change approach or ask the user."
        return msg


# ask(category, summary, detail) -> (Answer, feedback text or None)
AskFn = Callable[[Category, str, "str | None"], "tuple[Answer, str | None]"]
# on_auto(category, summary, detail): told about actions approved without asking.
NotifyFn = Callable[[Category, str, "str | None"], None]


def parse_answer(raw: str) -> tuple[Answer, str | None]:
    """Map what the user typed at the prompt to an answer. Unknown text = deny with feedback."""
    text = raw.strip()
    low = text.lower()
    if low in ("y", "yes"):
        return Answer.YES, None
    if low in ("a", "always"):
        return Answer.ALWAYS, None
    if low == "all":
        return Answer.ALWAYS_ALL, None
    if low in ("", "n", "no"):
        return Answer.NO, None
    return Answer.NO, text


# ---------------------------------------------------------------- shell commands

# Commands matching this are asked about every time, whatever was approved before.
DESTRUCTIVE = re.compile(
    r"\brm\s+-\w*[rf]|\brmdir\s+/s|\bdel\s+/[sq]|\bformat\s+[a-z]:|\bgit\s+(reset\s+--hard|clean\s+-\w*f|push\s+.*--force)"
    r"|\bdrop\s+(table|database)\b|\bmkfs\b|\bshutdown\b|Remove-Item\b.*-Recurse",
    re.IGNORECASE,
)
# Command substitution, process substitution, ANSI-C quotes and heredocs hide what runs.
_COMPLEX = re.compile(r"`|\$\(|\$'|<\(|>\(|<<")
# Programs that run another command: approving one by name would approve anything.
_WRAPPERS = frozenset({
    ".", "bash", "call", "cmd", "doas", "env", "eval", "exec", "for", "if", "nice", "nohup",
    "powershell", "pwsh", "runas", "sh", "source", "start", "su", "sudo", "time", "timeout",
    "watch", "wsl", "xargs", "zsh",
})
# What may precede the program: redirections (`>log del x`, both shells) and, in sh only,
# variable assignments (`FOO=1 npm test`).
_REDIRECT = r"""\d*[<>]+&?\s*(?:"[^"]*"|'[^']*'|\S+)"""
_PREFIX = {
    True: re.compile(rf"^(?:{_REDIRECT}\s+)+"),
    False: re.compile(rf"^(?:(?:{_REDIRECT}|[A-Za-z_]\w*=\S*)\s+)+"),
}
_IS_WINDOWS = os.name == "nt"  # run_shell uses cmd.exe there, /bin/sh elsewhere


def looks_destructive(command: str) -> bool:
    return bool(DESTRUCTIVE.search(command))


def _split_segments(command: str, windows: bool) -> list[str] | None:
    """Split a command line at ; & | && || and newlines outside quotes. None if a quote is left
    open. Splitting too often is harmless (more programs to approve); too rarely is not."""
    quotes, escape = ('"', "^") if windows else ("\"'", "\\")
    segments: list[str] = []
    buf: list[str] = []
    quote = None
    i, n = 0, len(command)
    while i < n:
        c = command[i]
        if quote:
            if c == quote:
                quote = None
            elif c == "\\" and quote == '"' and not windows and i + 1 < n:
                buf.append(c)
                i += 1
                c = command[i]
            buf.append(c)
        elif c == escape and i + 1 < n:
            buf.append(command[i : i + 2])
            i += 2
            continue
        elif c in quotes:
            quote = c
            buf.append(c)
        elif c in ";&|\r\n" and not _is_redirect(command, i, windows):
            segments.append("".join(buf))
            buf = []
        else:
            buf.append(c)
        i += 1
    if quote:
        return None
    segments.append("".join(buf))
    return segments


def _is_redirect(command: str, i: int, windows: bool) -> bool:
    """`2>&1`, `>&2` (both shells) and `&>file` (sh only) use & without separating commands."""
    if command[i] != "&":
        return False
    if i > 0 and command[i - 1] in "<>":
        return True
    return not windows and command[i + 1 : i + 2] == ">"


def _program(segment: str, windows: bool) -> str | None:
    seg = _PREFIX[windows].sub("", segment.strip().lstrip("(@").strip())
    if not seg:
        return None
    if seg[0] in "\"'":
        end = seg.find(seg[0], 1)
        prog = seg[1:end] if end > 0 else seg[1:]
    else:
        prog = seg.split()[0]
    prog = prog.rstrip(")")
    if windows:
        prog = prog.lower()
        for ext in (".exe", ".cmd", ".bat", ".com"):
            prog = prog.removesuffix(ext)
    return prog or None


def shell_programs(command: str, windows: bool = _IS_WINDOWS) -> frozenset[str] | None:
    """The programs a command line runs, e.g. `cd app && npm test` -> {cd, npm}.

    None when that cannot be told safely (subshells, heredocs, an open quote, or a program
    that runs other commands, such as `sh -c` or `xargs`): such a command can only be
    approved exactly as written.
    """
    if _COMPLEX.search(command):
        return None
    segments = _split_segments(command, windows)
    if segments is None:
        return None
    progs = {p for s in segments if (p := _program(s, windows))}
    if not progs or {p.lower() for p in progs} & _WRAPPERS:
        return None
    return frozenset(progs)


# ---------------------------------------------------------------- saved approvals

class ApprovalStore:
    """Saves "always" answers per workspace, in a file outside every workspace, so that a
    cloned repository cannot ship approvals for itself."""

    def __init__(self, path: Path, workspace: Path):
        self.path = Path(path)
        self.key = os.path.normcase(str(Path(workspace).resolve()))

    def _read_all(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}  # missing or corrupt: start with nothing approved
        return data if isinstance(data, dict) else {}

    def load(self) -> dict:
        entry = self._read_all().get(self.key)
        return entry if isinstance(entry, dict) else {}

    def save(self, entry: dict | None) -> None:
        """Store this workspace's approvals; None forgets them. Raises OSError."""
        data = self._read_all()
        if entry:
            data[self.key] = entry
        else:
            data.pop(self.key, None)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(self.path)


def _strings(value) -> set[str]:
    return {v for v in value if isinstance(v, str)} if isinstance(value, list) else set()


# ---------------------------------------------------------------- gate

@dataclass
class PermissionGate:
    ask: AskFn
    # Approved up front (--allow-read): never saved, and kept by reset().
    preapproved: set[Category] = field(default_factory=set)
    # So the UI can still show what an auto-approved write changes.
    on_auto: NotifyFn | None = None
    # Saves "always" answers for the workspace. None: they last for this session only.
    store: ApprovalStore | None = None
    on_warning: Callable[[str], None] | None = None
    # "always" answers. Read and write are granted together; shell per program, per exact
    # command (when the programs cannot be told), or all at once.
    auto: set[Category] = field(default_factory=set)
    programs: set[str] = field(default_factory=set)
    allowed_commands: set[str] = field(default_factory=set)
    all_shell: bool = False

    def __post_init__(self) -> None:
        if self.store:
            entry = self.store.load()
            self.auto |= {c for c in (Category.READ, Category.WRITE) if c.value in _strings(entry.get("categories"))}
            self.programs |= _strings(entry.get("programs"))
            self.allowed_commands |= _strings(entry.get("commands"))
            self.all_shell = self.all_shell or entry.get("all_shell") is True

    @property
    def has_approvals(self) -> bool:
        return bool(self.auto or self.programs or self.allowed_commands or self.all_shell)

    def allows(self, category: Category, summary: str) -> bool:
        """True if the action is already approved and needs no prompt."""
        if category is not Category.SHELL:
            return category in self.auto or category in self.preapproved
        if looks_destructive(summary):
            return False
        if self.all_shell or summary in self.allowed_commands:
            return True
        progs = shell_programs(summary)
        return progs is not None and progs <= self.programs

    def request(self, category: Category, summary: str, detail: str | None = None) -> Decision:
        if self.allows(category, summary):
            if self.on_auto:
                self.on_auto(category, summary, detail)
            return Decision(True)

        answer, feedback = self.ask(category, summary, detail)
        if answer is Answer.NO:
            return Decision(False, feedback)
        if answer is not Answer.YES:
            self._remember(category, summary, answer)
        return Decision(True)

    def _remember(self, category: Category, command: str, answer: Answer) -> None:
        if category is not Category.SHELL:
            self.auto |= {Category.READ, Category.WRITE}
        elif answer is Answer.ALWAYS_ALL:
            self.all_shell = True
        elif (progs := shell_programs(command)) is not None:
            self.programs |= progs
        else:
            self.allowed_commands.add(command)
        self._save()

    def _save(self) -> None:
        if not self.store:
            return
        entry = {
            "categories": sorted(c.value for c in self.auto),
            "programs": sorted(self.programs),
            "commands": sorted(self.allowed_commands),
            "all_shell": self.all_shell,
        }
        try:
            self.store.save(entry if self.has_approvals else None)
        except OSError as e:
            if self.on_warning:
                self.on_warning(f"Could not save approvals to {self.store.path}: {e}")

    def reset(self) -> None:
        """Forget every "always" answer, saved ones included."""
        self.auto.clear()
        self.programs.clear()
        self.allowed_commands.clear()
        self.all_shell = False
        self._save()

    def describe(self) -> str:
        lines = []
        for cat in (Category.READ, Category.WRITE):
            if cat in self.auto:
                state = "always allowed"
            elif cat in self.preapproved:
                state = "always allowed (--allow-read)"
            else:
                state = "ask every time"
            lines.append(f"{cat.value:<6} {state}")
        if self.all_shell:
            lines.append("shell  always allowed, except commands that look destructive")
        elif self.programs or self.allowed_commands:
            lines.append("shell  ask, except:")
            if self.programs:
                lines.append("         any command run with: " + ", ".join(sorted(self.programs)))
            lines.extend(f"         exactly: {c}" for c in sorted(self.allowed_commands))
        else:
            lines.append("shell  ask every time")
        if self.store:
            lines.append(f'"always" answers are saved for this folder in {self.store.path}')
        return "\n".join(lines)
