import io

import pytest
from pydantic_ai import Agent
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel
from rich.console import Console

from maxie_agent.activity import call_title, diff_lines, diff_stats, result_lines
from maxie_agent.config import Settings
from maxie_agent.permissions import Category, PermissionGate
from maxie_agent.tools import TOOLS, MaxieDeps, _diff
from maxie_agent.ui import UI


# ---------------------------------------------------------------- call titles

@pytest.mark.parametrize("tool, args, expected", [
    ("read_file", {"path": "src/app.py"}, ("Read", "src/app.py")),
    ("read_file", {"path": "a.py", "start_line": 10, "max_lines": 5}, ("Read", "a.py, lines 10-14")),
    ("read_file", {"path": "a.py", "start_line": "40"}, ("Read", "a.py, from line 40")),
    ("list_dir", {}, ("List", ".")),
    ("find_files", {"pattern": "*.py", "path": "."}, ("Find", 'pattern: "*.py"')),
    ("search_code", {"pattern": "def ", "path": "src", "file_glob": "*.py", "ignore_case": True},
     ("Search", 'pattern: "def ", path: "src", glob: "*.py", ignore case')),
    ("edit_file", {"path": "a.py", "old_text": "x", "new_text": "y"}, ("Update", "a.py")),
    ("write_file", {"path": "a.py", "content": "x"}, ("Write", "a.py")),
    ("run_command", {"command": "npm test\nnpm run lint"}, ("Shell", "npm test …")),
    ("mystery", {"a": 1}, ("mystery", "a: 1")),
])
def test_call_title(tool, args, expected):
    assert call_title(tool, args) == expected


def test_long_arguments_are_clipped():
    verb, inner = call_title("run_command", {"command": "x" * 200})
    assert len(inner) == 80 and inner.endswith("…")


# ---------------------------------------------------------------- results

def texts(lines):
    return [t for t, _ in lines]


@pytest.mark.parametrize("tool, content, expected", [
    ("read_file", "a.py (lines 1-12 of 12)\n    1\tx", "Read 12 lines"),
    ("read_file", "a.py (lines 1-1 of 1)\n    1\tx", "Read 1 line"),
    ("read_file", "a.py (lines 10-19 of 50)\n...", "Read lines 10-19 of 50"),
    ("read_file", "'a.png' is a binary file (9 bytes); not shown.", "'a.png' is a binary file (9 bytes); not shown."),
    ("list_dir", "src:\na/\nb.py  (3 bytes)", "Listed 2 entries"),
    ("list_dir", "src:\n(empty)", "Empty folder"),
    ("list_dir", "src:\na\nb\n... and 5 more", "Listed 7 entries"),
    ("find_files", "a.py\nb/c.py", "Found 2 files"),
    ("find_files", "No files match '*.rs'.", "No files found"),
    ("search_code", "a.py:1: def x\na.py:9: def y\nb.py:2: def z", "Found 3 matches in 2 files"),
    ("search_code", "No matches for /zzz/.", "No matches"),
    ("write_file", "Created web/index.html (12 lines).", "Wrote 12 lines to web/index.html"),
])
def test_result_summaries(tool, content, expected):
    args = {"path": "web/index.html"}
    assert texts(result_lines(tool, args, content)) == [expected]


def test_errors_and_denials_are_red():
    assert result_lines("read_file", {}, "File 'x' does not exist.", outcome="retried") == [
        ("Error: File 'x' does not exist.", "red")]
    msg = "DENIED: the user did not allow read: read_file a. User says: use b instead"
    assert result_lines("read_file", {}, msg) == [("Denied. You said: use b instead", "red")]
    assert result_lines("read_file", {}, "DENIED: the user did not allow x. Do not retry.") == [("Denied", "red")]


def test_edit_result_counts_the_diff():
    diff = _diff("a\nb\nc\n", "a\nB\nB2\nc\n", "f.py")
    assert diff_stats(diff) == (2, 1)
    assert texts(result_lines("edit_file", {"path": "f.py"}, "Edited f.py (1 replacement).", diff=diff)) == [
        "Updated f.py with 2 additions and 1 removal"]


def test_shell_shows_tail_of_output_and_failures():
    ok = "exit code: 0\n--- stdout ---\n" + "\n".join(f"line{i}" for i in range(1, 8))
    assert texts(result_lines("run_command", {}, ok)) == ["… +3 earlier lines", "line4", "line5", "line6", "line7"]
    bad = "exit code: 1\n--- stderr ---\nboom"
    assert result_lines("run_command", {}, bad) == [("Error: exit code: 1", "red"), ("boom", "dim")]
    assert texts(result_lines("run_command", {}, "exit code: 0\n(no output)")) == ["(no output)"]


def test_diff_lines_are_numbered_and_capped():
    diff = _diff("a\nb\nc\n", "a\nB\nc\n", "f.py")
    assert diff_lines(diff) == [
        ("    1   a", "dim"), ("    2 - b", "red"), ("    2 + B", "green"), ("    3   c", "dim")]
    assert diff_lines(diff, limit=2)[-1] == ("… +2 lines", "dim")


# ---------------------------------------------------------------- the whole log, from a scripted model

def run_scripted(tmp_path, steps, auto=(Category.READ, Category.WRITE, Category.SHELL), answer="y"):
    """Run the real agent loop, tools and UI against a model that replays `steps`. Each step is a
    list of text chunks and (tool, json args) calls. Returns the rendered terminal output."""
    steps = list(steps)

    async def stream(messages, info: AgentInfo):
        calls = 0
        for item in steps.pop(0):
            if isinstance(item, str):
                yield item
            else:
                yield {calls: DeltaToolCall(name=item[0], json_args=item[1], tool_call_id=f"{len(steps)}-{calls}")}
                calls += 1

    buf = io.StringIO()
    settings = Settings(workspace=tmp_path)
    ui = UI(settings, Console(file=buf, width=100, force_terminal=False, legacy_windows=False))
    ui.console.input = lambda prompt="": answer  # the permission prompt's answer
    gate = PermissionGate(ask=ui.ask_permission, on_auto=ui.note_auto_approved, auto=set(auto))
    agent = Agent(FunctionModel(stream_function=stream), deps_type=MaxieDeps, tools=TOOLS)
    ui.start_turn()
    result = agent.run_sync("go", deps=MaxieDeps(settings, gate), event_stream_handler=ui.handle_events)
    ui.end_turn(result.output, result.usage)
    return buf.getvalue()


def test_each_call_header_sits_right_above_its_result(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    out = run_scripted(tmp_path, [
        ["Let me look.", ("read_file", '{"path": "a.py"}'), ("read_file", '{"path": "nope.py"}'),
         ("list_dir", '{}')],
        ["All good.\nBye."],
    ])
    expected = (
        "● Let me look.\n\n"
        "● Read(a.py)\n  ⎿  Read 1 line\n\n"
        "● Read(nope.py)\n  ⎿  Error: File 'nope.py' does not exist."
    )
    assert expected in out
    assert "● List(.)\n  ⎿  Listed 1 entry\n\n● All good.\n  Bye.\n" in out


def test_auto_approved_edit_shows_its_diff(tmp_path):
    (tmp_path / "a.py").write_text("def f():\n    return 1\n")
    out = run_scripted(tmp_path, [
        [("edit_file", '{"path": "a.py", "old_text": "return 1", "new_text": "return 2"}')],
        ["Done."],
    ])
    assert ("● Update(a.py)\n  ⎿  Updated a.py with 1 addition and 1 removal\n"
            "         1   def f():\n         2 -     return 1\n         2 +     return 2\n") in out


def test_prompted_edit_shows_diff_once_in_the_prompt(tmp_path):
    (tmp_path / "a.py").write_text("v = 1\n")
    out = run_scripted(tmp_path, [
        [("edit_file", '{"path": "a.py", "old_text": "v = 1", "new_text": "v = 2"}')],
        ["Done."],
    ], auto=())
    header, prompt, result = out.index("● Update(a.py)"), out.index("Maxie wants to"), out.index("⎿  Updated")
    assert header < prompt < result  # header, then the permission prompt, then the outcome
    assert out.count("+v = 2") == 1  # the diff is not repeated under the result


def test_denied_call_is_marked(tmp_path):
    out = run_scripted(tmp_path, [[("run_command", '{"command": "rm -rf build"}')], ["Ok."]],
                       auto=(), answer="no, keep it")
    assert "● Shell(rm -rf build)" in out
    assert "⎿  Denied. You said: no, keep it" in out
