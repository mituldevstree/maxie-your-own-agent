"""How tool calls and their results read in the terminal, in the style of Claude Code:

    ● Read(src/app.py)
      ⎿  Read 120 lines

    ● Update(src/app.py)
      ⎿  Updated src/app.py with 2 additions and 1 removal
            12   def main():
            13 -     run()
            13 +     run(debug=True)

These are pure functions from a tool's name, arguments and returned text to display lines, so
ui.py only decides where they go. Each line is (text, rich style).
"""

from __future__ import annotations

import re

# Claude Code-style names for Maxie's tools.
VERBS = {
    "list_dir": "List",
    "find_files": "Find",
    "search_code": "Search",
    "read_file": "Read",
    "write_file": "Write",
    "edit_file": "Update",
    "run_command": "Shell",
}
MAX_ARG_CHARS = 80
MAX_OUTPUT_LINES = 4  # last lines of shell output shown under the call
MAX_DIFF_LINES = 20

Line = tuple[str, str]  # (text, rich style)
OK, ERROR, MUTED, ADDED, REMOVED = "dim", "red", "dim", "green", "red"

_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_READ_RANGE = re.compile(r"\(lines (\d+)-(\d+) of (\d+)\)")
_MATCH = re.compile(r"^(.+?):\d+: ")
_COUNT = re.compile(r"\((\d+) lines?\)")


def _plural(n: int, word: str, plural: str | None = None) -> str:
    return f"{n} {word if n == 1 else (plural or word + 's')}"


def _short(value: object, limit: int = MAX_ARG_CHARS, strip: bool = True) -> str:
    """One line, at most `limit` characters."""
    text = str(value).strip() if strip else str(value)
    lines = text.splitlines() or [""]
    text = lines[0] + (" …" if len(lines) > 1 else "")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _int(value: object, default: int) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _given(value: object) -> bool:
    return value not in (None, "", ".", "./")


# ---------------------------------------------------------------- the call

def call_title(tool: str, args: dict) -> tuple[str, str]:
    """(verb, argument text): `("Read", "src/app.py")` is shown as `Read(src/app.py)`."""
    a = args
    if tool in ("read_file", "write_file", "edit_file"):
        inner = _short(a.get("path", ""))
        if tool == "read_file":
            start, count = _int(a.get("start_line"), 1), _int(a.get("max_lines"), 0)
            if count > 0:
                inner += f", lines {max(start, 1)}-{max(start, 1) + count - 1}"
            elif start > 1:
                inner += f", from line {start}"
    elif tool == "list_dir":
        inner = _short(a.get("path") or ".")
    elif tool == "run_command":
        inner = _short(a.get("command", ""))
    elif tool in ("find_files", "search_code"):
        parts = [f'pattern: "{_short(a.get("pattern", ""), 60, strip=False)}"']  # spaces matter
        if _given(a.get("path")):
            parts.append(f'path: "{_short(a["path"], 60)}"')
        if a.get("file_glob"):
            parts.append(f'glob: "{_short(a["file_glob"], 40)}"')
        if a.get("ignore_case") in (True, "true"):
            parts.append("ignore case")
        inner = ", ".join(parts)
    else:
        inner = ", ".join(f"{k}: {_short(v, 40)}" for k, v in a.items())
    return VERBS.get(tool, tool), inner


# ---------------------------------------------------------------- the result

def result_lines(tool: str, args: dict, content: object, outcome: str = "success",
                 diff: str | None = None) -> list[Line]:
    """The lines under `⎿` for one finished tool call. `diff` is the change a write tool made
    (for the "with N additions" count)."""
    text = content if isinstance(content, str) else str(content)
    if outcome in ("retried", "failed"):
        return [(f"Error: {_short(text, 200)}", ERROR)]
    if outcome == "interrupted":
        return [("Interrupted", ERROR)]
    if text.startswith("DENIED"):
        said = text.split(" User says: ", 1)
        return [(f"Denied. You said: {_short(said[1], 200)}" if len(said) == 2 else "Denied", ERROR)]
    summarize = _SUMMARIES.get(tool)
    return summarize(text, args, diff) if summarize else [(_short(text, 200), OK)]


def _read(text: str, args: dict, diff: str | None) -> list[Line]:
    m = _READ_RANGE.search(text.split("\n", 1)[0])
    if not m:
        return [(_short(text, 200), OK)]  # binary file
    start, end, total = map(int, m.groups())
    if end < start:
        return [(f"No lines there: the file has {_plural(total, 'line')}", ERROR)]
    if start == 1 and end == total:
        return [(f"Read {_plural(total, 'line')}", OK)]
    return [(f"Read lines {start}-{end} of {total}", OK)]


def _list(text: str, args: dict, diff: str | None) -> list[Line]:
    body = text.split("\n")[1:]
    if body == ["(empty)"]:
        return [("Empty folder", OK)]
    count = sum(1 for line in body if not line.startswith("... and "))
    more = re.search(r"\.\.\. and (\d+) more", text)
    total = count + int(more.group(1)) if more else count
    return [(f"Listed {_plural(total, 'entry', 'entries')}", OK)]


def _find(text: str, args: dict, diff: str | None) -> list[Line]:
    if text.startswith("No files match"):
        return [("No files found", OK)]
    hits = [line for line in text.split("\n") if not line.startswith("... stopped")]
    capped = len(hits) != len(text.split("\n"))
    return [(f"Found {_plural(len(hits), 'file')}" + (" (stopped there; more exist)" if capped else ""), OK)]


def _search(text: str, args: dict, diff: str | None) -> list[Line]:
    if text.startswith("No matches"):
        return [("No matches", OK)]
    files = [m.group(1) for line in text.split("\n") if (m := _MATCH.match(line))]
    capped = "... stopped at" in text
    line = f"Found {_plural(len(files), 'match', 'matches')} in {_plural(len(set(files)), 'file')}"
    return [(line + (" (stopped there; more exist)" if capped else ""), OK)]


def _write(text: str, args: dict, diff: str | None) -> list[Line]:
    path = str(args.get("path", ""))
    if text.startswith("Created"):
        m = _COUNT.search(text)
        return [(f"Wrote {_plural(int(m.group(1)), 'line')} to {path}" if m else _short(text, 200), OK)]
    if text.startswith(("Overwrote", "Edited")) and diff:
        added, removed = diff_stats(diff)
        return [(f"Updated {path} with {_plural(added, 'addition')} and {_plural(removed, 'removal')}", OK)]
    return [(_short(text, 200), OK)]


def _shell(text: str, args: dict, diff: str | None) -> list[Line]:
    status, *rest = text.split("\n")
    output = [line for line in rest if line not in ("--- stdout ---", "--- stderr ---", "(no output)")]
    while output and not output[-1].strip():
        output.pop()
    failed = status != "exit code: 0"
    lines: list[Line] = [(f"Error: {status}", ERROR)] if failed else []
    if len(output) > MAX_OUTPUT_LINES:
        lines.append((f"… +{len(output) - MAX_OUTPUT_LINES} earlier lines", MUTED))
        output = output[-MAX_OUTPUT_LINES:]
    lines.extend((line, MUTED) for line in output)
    return lines or [("(no output)", MUTED)]


_SUMMARIES = {
    "read_file": _read,
    "list_dir": _list,
    "find_files": _find,
    "search_code": _search,
    "write_file": _write,
    "edit_file": _write,
    "run_command": _shell,
}


# ---------------------------------------------------------------- diffs

def diff_stats(diff: str) -> tuple[int, int]:
    """(lines added, lines removed) in a unified diff."""
    added = removed = 0
    in_hunk = False
    for line in diff.splitlines():
        if _HUNK.match(line):
            in_hunk = True
        elif in_hunk and line.startswith("+"):
            added += 1
        elif in_hunk and line.startswith("-"):
            removed += 1
    return added, removed


def diff_lines(diff: str, limit: int = MAX_DIFF_LINES) -> list[Line]:
    """A unified diff as numbered lines: `  12 + new`, `  12 - old`, `  13   context`."""
    out: list[Line] = []
    old = new = 0
    in_hunk = False
    for line in diff.splitlines():
        if m := _HUNK.match(line):
            if in_hunk:
                out.append(("   …", MUTED))  # gap between hunks
            old, new, in_hunk = int(m.group(1)), int(m.group(2)), True
        elif not in_hunk or line.startswith("\\"):  # file headers, "\ No newline at end of file"
            continue
        elif line.startswith("+"):
            out.append((f"{new:>5} + {line[1:]}", ADDED))
            new += 1
        elif line.startswith("-"):
            out.append((f"{old:>5} - {line[1:]}", REMOVED))
            old += 1
        else:
            out.append((f"{new:>5}   {line[1:]}", MUTED))
            old += 1
            new += 1
    if len(out) > limit:
        out = out[:limit] + [(f"… +{len(out) - limit} lines", MUTED)]
    return out
