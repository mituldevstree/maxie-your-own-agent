import asyncio
import sys
from types import SimpleNamespace

import pytest
from pydantic_ai import ModelRetry

from maxie_agent import tools
from maxie_agent.config import Settings
from maxie_agent.permissions import Answer, PermissionGate


def make_ctx(tmp_path, answer=Answer.YES, feedback=None):
    prompts = []

    def ask(category, summary, detail):
        prompts.append((category, summary, detail))
        return answer, feedback

    deps = tools.MaxieDeps(settings=Settings(workspace=tmp_path), gate=PermissionGate(ask=ask))
    return SimpleNamespace(deps=deps), prompts


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- sandbox

@pytest.mark.parametrize("bad", ["..", "../x.txt", "a/../../x", "/etc/passwd"])
def test_paths_outside_workspace_are_refused(tmp_path, bad):
    ctx, prompts = make_ctx(tmp_path)
    with pytest.raises(ModelRetry):
        run(tools.read_file(ctx, bad))
    assert prompts == []  # never even asks


def test_absolute_path_inside_workspace_ok(tmp_path):
    (tmp_path / "a.txt").write_text("hi\n")
    ctx, _ = make_ctx(tmp_path)
    assert "hi" in run(tools.read_file(ctx, str(tmp_path / "a.txt")))


# ---------------------------------------------------------------- read

def test_read_file_numbers_lines_and_pages(tmp_path):
    (tmp_path / "f.py").write_text("\n".join(f"line{i}" for i in range(1, 11)))
    ctx, prompts = make_ctx(tmp_path)
    out = run(tools.read_file(ctx, "f.py", start_line=3, max_lines=2))
    assert "    3\tline3" in out and "    4\tline4" in out and "line5" not in out
    assert "start_line=5" in out
    assert prompts[0][1] == "read_file f.py"


def test_read_denied_returns_message(tmp_path):
    (tmp_path / "f.txt").write_text("secret")
    ctx, _ = make_ctx(tmp_path, answer=Answer.NO)
    out = run(tools.read_file(ctx, "f.txt"))
    assert out.startswith("DENIED") and "secret" not in out


def test_find_and_search_skip_ignored_dirs(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.js").write_text("const login = () => {}\n")
    (tmp_path / "node_modules" / "lib").mkdir(parents=True)
    (tmp_path / "node_modules" / "lib" / "x.js").write_text("const login = 1\n")
    ctx, _ = make_ctx(tmp_path)
    assert run(tools.find_files(ctx, "*.js")) == "src/app.js"
    assert run(tools.find_files(ctx, "**/*.js")) == "src/app.js"
    assert run(tools.search_code(ctx, r"login\s*=")) == "src/app.js:1: const login = () => {}"


def test_search_bad_regex_retries(tmp_path):
    ctx, _ = make_ctx(tmp_path)
    with pytest.raises(ModelRetry):
        run(tools.search_code(ctx, "("))


# ---------------------------------------------------------------- write / edit

def test_write_creates_with_diff_and_parents(tmp_path):
    ctx, prompts = make_ctx(tmp_path)
    out = run(tools.write_file(ctx, "web/index.html", "<h1>Hi</h1>\n"))
    assert out == "Created web/index.html (1 lines)."
    assert (tmp_path / "web" / "index.html").read_text() == "<h1>Hi</h1>\n"
    _, summary, detail = prompts[0]
    assert summary == "create web/index.html" and "+<h1>Hi</h1>" in detail


def test_write_denied_leaves_disk_untouched(tmp_path):
    ctx, _ = make_ctx(tmp_path, answer=Answer.NO, feedback="put it in public/")
    out = run(tools.write_file(ctx, "index.html", "x"))
    assert "put it in public/" in out
    assert not (tmp_path / "index.html").exists()


def test_edit_replaces_unique_text_and_keeps_crlf(tmp_path):
    f = tmp_path / "a.js"
    f.write_bytes(b"let a = 1;\r\nlet b = 2;\r\n")
    ctx, prompts = make_ctx(tmp_path)
    assert run(tools.edit_file(ctx, "a.js", "let b = 2;", "let b = 3;")).startswith("Edited a.js")
    assert f.read_bytes() == b"let a = 1;\r\nlet b = 3;\r\n"
    assert "-let b = 2;" in prompts[0][2] and "+let b = 3;" in prompts[0][2]


def test_edit_errors(tmp_path):
    (tmp_path / "a.txt").write_text("x\nx\n")
    ctx, _ = make_ctx(tmp_path)
    with pytest.raises(ModelRetry, match="appears 2 times"):
        run(tools.edit_file(ctx, "a.txt", "x", "y"))
    with pytest.raises(ModelRetry, match="not found"):
        run(tools.edit_file(ctx, "a.txt", "zzz", "y"))
    with pytest.raises(ModelRetry, match="line numbers"):
        run(tools.edit_file(ctx, "a.txt", "    1\tx", "y"))
    assert run(tools.edit_file(ctx, "a.txt", "x", "y", replace_all=True)) == "Edited a.txt (2 replacements)."
    assert (tmp_path / "a.txt").read_text() == "y\ny\n"


# ---------------------------------------------------------------- shell

def test_run_command_captures_output_and_exit_code(tmp_path):
    ctx, prompts = make_ctx(tmp_path)
    out = run(tools.run_command(ctx, f'"{sys.executable}" -c "import sys; print(42); sys.exit(3)"'))
    assert "exit code: 3" in out and "42" in out
    assert prompts[0][0].value == "shell"


def test_run_command_timeout_kills(tmp_path):
    ctx, _ = make_ctx(tmp_path)
    out = run(tools.run_command(ctx, f'"{sys.executable}" -c "import time; time.sleep(30)"', timeout_seconds=1))
    assert "TIMED OUT" in out


def test_run_command_denied_does_not_run(tmp_path):
    ctx, _ = make_ctx(tmp_path, answer=Answer.NO)
    out = run(tools.run_command(ctx, f'"{sys.executable}" -c "open(\'made.txt\',\'w\')"'))
    assert out.startswith("DENIED")
    assert not (tmp_path / "made.txt").exists()


def test_truncate_keeps_head_and_tail():
    text = "A" * 100 + "B" * 100
    out = tools.truncate(text, 60)
    assert out.startswith("A") and out.endswith("B") and "truncated" in out
