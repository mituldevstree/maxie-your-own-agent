"""Maxie's tools. Every tool confines paths to the workspace and asks the permission gate first.

Tools are `async def` so the blocking permission prompt runs on the main thread (clean Ctrl+C,
no interleaved prompts). Denials are returned as text so the model can adapt; bad arguments
raise ModelRetry so the model fixes them.
"""

from __future__ import annotations

import difflib
import fnmatch
import os
import re
import signal
import subprocess
from dataclasses import dataclass
from pathlib import Path

from pydantic_ai import ModelRetry, RunContext, Tool

from maxie_agent.config import Settings
from maxie_agent.permissions import Category, PermissionGate

IGNORE_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", "env",
    ".next", ".nuxt", ".svelte-kit", ".turbo", ".cache", "dist", "build", "target",
    "coverage", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".idea",
}
MAX_SEARCH_FILE_BYTES = 1_000_000
MAX_LIST_ENTRIES = 300
MAX_FIND_RESULTS = 200
MAX_SEARCH_MATCHES = 100
MAX_COMMAND_TIMEOUT = 600


@dataclass
class MaxieDeps:
    settings: Settings
    gate: PermissionGate

    @property
    def root(self) -> Path:
        return self.settings.workspace


# ---------------------------------------------------------------- helpers

def ws_path(deps: MaxieDeps, path: str | None) -> Path:
    """Resolve `path` against the workspace; refuse anything that escapes it."""
    raw = (path or ".").strip().strip("\"'") or "."
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = deps.root / p
    p = p.resolve()
    if p != deps.root and not p.is_relative_to(deps.root):
        raise ModelRetry(
            f"'{path}' is outside the workspace ({deps.root}). Use a path inside the workspace."
        )
    return p


def rel(deps: MaxieDeps, p: Path) -> str:
    return "." if p == deps.root else p.relative_to(deps.root).as_posix()


def truncate(text: str, limit: int) -> str:
    """Keep head and tail of long output so errors at the end survive."""
    if len(text) <= limit:
        return text
    head = limit * 2 // 3
    tail = limit - head
    cut = len(text) - head - tail
    return f"{text[:head]}\n\n... [{cut} characters truncated] ...\n\n{text[-tail:]}"


def _permit(ctx: RunContext[MaxieDeps], category: Category, summary: str, detail: str | None = None) -> str | None:
    """Ask the gate. Returns a denial message for the model, or None if allowed."""
    decision = ctx.deps.gate.request(category, summary, detail)
    return None if decision.allowed else decision.denial_message(f"{category.value}: {summary}")


def _is_binary(p: Path) -> bool:
    try:
        with p.open("rb") as f:
            return b"\0" in f.read(2048)
    except OSError:
        return True


def _walk_files(start: Path):
    if start.is_file():
        yield start
        return
    for dirpath, dirnames, filenames in os.walk(start):
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORE_DIRS)
        for name in sorted(filenames):
            yield Path(dirpath) / name


def _glob_match(rel_path: str, pattern: str) -> bool:
    pattern = pattern.replace("\\", "/")
    if "/" not in pattern:
        return fnmatch.fnmatch(rel_path.rsplit("/", 1)[-1], pattern)
    if fnmatch.fnmatch(rel_path, pattern):
        return True
    # "**/x" should also match "x" at the top level.
    return pattern.startswith("**/") and fnmatch.fnmatch(rel_path, pattern[3:])


def _read_text(p: Path) -> tuple[str, str]:
    """Return (text with \\n newlines, newline style to write back)."""
    data = p.read_bytes()
    newline = "\r\n" if b"\r\n" in data else "\n"
    text = data.decode("utf-8", errors="replace").replace("\r\n", "\n")
    return text, newline


def _write_text(p: Path, text: str, newline: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", encoding="utf-8", newline=newline) as f:
        f.write(text)


def dir_view(p: Path, name: str) -> str:
    """list_dir's output: one line per entry, folders first."""
    entries = sorted(p.iterdir(), key=lambda e: (not e.is_dir(), e.name.lower()))
    lines = []
    for e in entries[:MAX_LIST_ENTRIES]:
        if e.is_dir():
            note = "  (ignored by search)" if e.name in IGNORE_DIRS else ""
            lines.append(f"{e.name}/{note}")
        else:
            try:
                size = e.stat().st_size
            except OSError:
                size = 0
            lines.append(f"{e.name}  ({size} bytes)")
    if len(entries) > MAX_LIST_ENTRIES:
        lines.append(f"... and {len(entries) - MAX_LIST_ENTRIES} more")
    return f"{name}:\n" + ("\n".join(lines) if lines else "(empty)")


def numbered_view(lines: list[str], name: str, start: int, limit: int, max_chars: int) -> str:
    """read_file's output: a header, numbered lines, and where to continue."""
    if len(lines) > 1 and lines[-1] == "":
        lines = lines[:-1]  # a final newline ends the last line; it does not start another
    total = len(lines)
    start = max(1, start)
    chunk = lines[start - 1 : start - 1 + limit]
    body = "\n".join(f"{n:>5}\t{line}" for n, line in enumerate(chunk, start))
    end = start + len(chunk) - 1
    header = f"{name} (lines {start}-{end} of {total})"
    footer = f"\n... more below; call read_file with start_line={end + 1}" if end < total else ""
    return truncate(f"{header}\n{body}{footer}", max_chars)


def _diff_lines(text: str) -> list[str]:
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"  # otherwise difflib glues the last -/+ lines together
    return lines


def _diff(old: str, new: str, name: str) -> str:
    return "".join(
        difflib.unified_diff(
            _diff_lines(old),
            _diff_lines(new),
            fromfile=f"a/{name}" if old else "/dev/null",
            tofile=f"b/{name}",
        )
    )


# ---------------------------------------------------------------- read tools

async def list_dir(ctx: RunContext[MaxieDeps], path: str = ".") -> str:
    """List the files and folders directly inside a folder of the workspace.

    Args:
        path: Folder relative to the workspace root. Default is the root itself.
    """
    p = ws_path(ctx.deps, path)
    if not p.is_dir():
        raise ModelRetry(f"'{path}' is not a folder. Use read_file for files.")
    if denied := _permit(ctx, Category.READ, f"list_dir {rel(ctx.deps, p)}"):
        return denied
    return dir_view(p, rel(ctx.deps, p))


async def find_files(ctx: RunContext[MaxieDeps], pattern: str, path: str = ".") -> str:
    """Find files by glob pattern, searching recursively. Skips node_modules, .git, build output, etc.

    Args:
        pattern: Glob such as '*.py', '**/*.tsx' or 'src/**/index.*'. A pattern without '/' matches file names anywhere.
        path: Folder to search in, relative to the workspace root.
    """
    p = ws_path(ctx.deps, path)
    if not p.exists():
        raise ModelRetry(f"'{path}' does not exist.")
    if denied := _permit(ctx, Category.READ, f"find_files '{pattern}' in {rel(ctx.deps, p)}"):
        return denied

    hits = []
    for f in _walk_files(p):
        r = rel(ctx.deps, f)
        if _glob_match(r, pattern):
            hits.append(r)
            if len(hits) >= MAX_FIND_RESULTS:
                hits.append(f"... stopped at {MAX_FIND_RESULTS} results; use a narrower pattern")
                break
    return "\n".join(hits) if hits else f"No files match '{pattern}'."


async def search_code(
    ctx: RunContext[MaxieDeps],
    pattern: str,
    path: str = ".",
    file_glob: str | None = None,
    ignore_case: bool = False,
) -> str:
    """Search file contents with a regular expression. Returns 'path:line: text' matches.

    Args:
        pattern: Python regular expression, e.g. 'def login' or 'useState\\('.
        path: File or folder to search, relative to the workspace root.
        file_glob: Only search files matching this glob, e.g. '*.js'.
        ignore_case: Case-insensitive match.
    """
    try:
        rx = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
    except re.error as e:
        raise ModelRetry(f"Invalid regex: {e}") from e
    p = ws_path(ctx.deps, path)
    if not p.exists():
        raise ModelRetry(f"'{path}' does not exist.")
    where = rel(ctx.deps, p) + (f" ({file_glob})" if file_glob else "")
    if denied := _permit(ctx, Category.READ, f"search_code /{pattern}/ in {where}"):
        return denied

    out: list[str] = []
    for f in _walk_files(p):
        r = rel(ctx.deps, f)
        if file_glob and not _glob_match(r, file_glob):
            continue
        try:
            if f.stat().st_size > MAX_SEARCH_FILE_BYTES or _is_binary(f):
                continue
            text, _ = _read_text(f)
        except OSError:
            continue
        for n, line in enumerate(text.split("\n"), 1):
            if rx.search(line):
                out.append(f"{r}:{n}: {line.strip()[:200]}")
                if len(out) >= MAX_SEARCH_MATCHES:
                    out.append(f"... stopped at {MAX_SEARCH_MATCHES} matches; narrow the search")
                    return "\n".join(out)
    return "\n".join(out) if out else f"No matches for /{pattern}/."


async def read_file(ctx: RunContext[MaxieDeps], path: str, start_line: int = 1, max_lines: int | None = None) -> str:
    """Read a text file. Lines are returned numbered ('  12\\tcode'); the numbers are NOT part of the file.

    Args:
        path: File path relative to the workspace root.
        start_line: First line to return (1-based).
        max_lines: How many lines to return. Defaults to a few hundred.
    """
    p = ws_path(ctx.deps, path)
    if not p.exists():
        raise ModelRetry(f"File '{path}' does not exist. Use find_files or list_dir to locate it.")
    if p.is_dir():
        raise ModelRetry(f"'{path}' is a folder. Use list_dir.")
    if denied := _permit(ctx, Category.READ, f"read_file {rel(ctx.deps, p)}"):
        return denied
    if _is_binary(p):
        return f"'{rel(ctx.deps, p)}' is a binary file ({p.stat().st_size} bytes); not shown."

    s = ctx.deps.settings
    limit = min(max_lines or s.read_file_max_lines, s.read_file_max_lines)
    lines = _read_text(p)[0].split("\n")
    return numbered_view(lines, rel(ctx.deps, p), start_line, limit, s.max_tool_output_chars)


# ---------------------------------------------------------------- write tools

async def write_file(ctx: RunContext[MaxieDeps], path: str, content: str) -> str:
    """Create a new file, or completely overwrite an existing one, with `content`. Creates parent folders.

    For small changes to existing files prefer edit_file.

    Args:
        path: File path relative to the workspace root.
        content: The full, final file content.
    """
    p = ws_path(ctx.deps, path)
    if p.is_dir():
        raise ModelRetry(f"'{path}' is a folder.")
    r = rel(ctx.deps, p)
    exists = p.exists()
    old, newline = _read_text(p) if exists else ("", "\n")
    if exists and old == content:
        return f"{r} already has exactly this content; nothing written."

    action = "overwrite" if exists else "create"
    if denied := _permit(ctx, Category.WRITE, f"{action} {r}", _diff(old, content, r)):
        return denied
    _write_text(p, content, newline)
    n = content.count("\n") + (0 if content.endswith("\n") else 1)
    return f"{'Overwrote' if exists else 'Created'} {r} ({n} lines)."


async def edit_file(
    ctx: RunContext[MaxieDeps],
    path: str,
    old_text: str,
    new_text: str,
    replace_all: bool = False,
) -> str:
    """Replace an exact piece of text in an existing file.

    `old_text` must match the file exactly (whitespace included, line numbers excluded) and be
    unique unless replace_all is true. Include a few surrounding lines to make it unique.

    Args:
        path: File path relative to the workspace root.
        old_text: Exact text currently in the file.
        new_text: Text to put in its place.
        replace_all: Replace every occurrence instead of requiring exactly one.
    """
    p = ws_path(ctx.deps, path)
    if not p.is_file():
        raise ModelRetry(f"File '{path}' does not exist. Use write_file to create it.")
    if not old_text:
        raise ModelRetry("old_text is empty. Use write_file to create or overwrite a file.")
    if old_text == new_text:
        raise ModelRetry("old_text and new_text are identical; nothing to change.")

    text, newline = _read_text(p)
    old_text = old_text.replace("\r\n", "\n")
    new_text = new_text.replace("\r\n", "\n")
    count = text.count(old_text)
    if count == 0:
        hint = ""
        if re.search(r"^\s*\d+\t", old_text, re.M):
            hint = " It looks like you included line numbers from read_file; remove them."
        raise ModelRetry(
            f"old_text was not found in {path}.{hint} Call read_file again and copy the text exactly."
        )
    if count > 1 and not replace_all:
        raise ModelRetry(
            f"old_text appears {count} times in {path}. Add surrounding lines to make it unique, "
            "or set replace_all=true."
        )

    updated = text.replace(old_text, new_text) if replace_all else text.replace(old_text, new_text, 1)
    r = rel(ctx.deps, p)
    if denied := _permit(ctx, Category.WRITE, f"edit {r}", _diff(text, updated, r)):
        return denied
    _write_text(p, updated, newline)
    return f"Edited {r} ({count if replace_all else 1} replacement{'s' if replace_all and count > 1 else ''})."


# ---------------------------------------------------------------- shell

def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        pass
    try:
        proc.kill()
    except OSError:
        pass


def run_shell(command: str, cwd: Path, timeout: int) -> tuple[int | None, str, str, bool]:
    """Run `command` through the OS shell. Returns (exit code, stdout, stderr, timed_out)."""
    kwargs: dict = dict(
        cwd=cwd, shell=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True

    proc = subprocess.Popen(command, **kwargs)
    timed_out = False
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(proc)
        try:
            out, err = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            out, err = b"", b""
    except KeyboardInterrupt:
        _kill_tree(proc)
        raise
    decode = lambda b: (b or b"").decode("utf-8", errors="replace").replace("\r\n", "\n")
    return proc.returncode, decode(out), decode(err), timed_out


async def run_command(ctx: RunContext[MaxieDeps], command: str, timeout_seconds: int | None = None) -> str:
    """Run a shell command in the workspace root and return its exit code and output.

    Uses cmd.exe on Windows and /bin/sh elsewhere. Commands cannot read input, so use
    non-interactive flags. Do not start servers or watchers that never exit.

    Args:
        command: The command line to run, e.g. 'npm install express' or 'python -m pytest -q'.
        timeout_seconds: Kill the command after this many seconds (default from settings, max 600).
    """
    if not command.strip():
        raise ModelRetry("command is empty.")
    s = ctx.deps.settings
    timeout = max(1, min(timeout_seconds or s.command_timeout, MAX_COMMAND_TIMEOUT))
    if denied := _permit(ctx, Category.SHELL, command, f"cwd: {ctx.deps.root}   timeout: {timeout}s"):
        return denied

    code, out, err, timed_out = run_shell(command, ctx.deps.root, timeout)
    half = s.max_tool_output_chars // 2
    status = f"TIMED OUT after {timeout}s; process killed" if timed_out else f"exit code: {code}"
    parts = [status]
    if out.strip():
        parts.append("--- stdout ---\n" + truncate(out.rstrip(), half))
    if err.strip():
        parts.append("--- stderr ---\n" + truncate(err.rstrip(), half))
    if len(parts) == 1:
        parts.append("(no output)")
    return "\n".join(parts)


TOOLS = [
    Tool(fn, sequential=True, max_retries=3)
    for fn in (list_dir, find_files, search_code, read_file, write_file, edit_file, run_command)
]
