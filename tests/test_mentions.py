import pytest
from prompt_toolkit.completion import CompleteEvent
from prompt_toolkit.document import Document

from maxie_agent.config import Settings
from maxie_agent.mentions import (
    ATTACH_HEADER,
    FileIndex,
    MentionCompleter,
    expand_mentions,
    find_mentions,
    rank,
)


def settings(tmp_path, **kw):
    return Settings(workspace=tmp_path, **kw)


# ---------------------------------------------------------------- parsing

def test_find_mentions():
    text = '@a.py, see @src/b.ts and @"my notes.md" (mail me@example.com)'
    assert find_mentions(text) == ["a.py,", "src/b.ts", "my notes.md"]


def test_no_mentions_leaves_prompt_untouched(tmp_path):
    out = expand_mentions("just a question", settings(tmp_path))
    assert out.prompt == "just a question" and not out.attached and not out.problems


# ---------------------------------------------------------------- expansion

def test_attaches_file_numbered_like_read_file(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("print(1)\nprint(2)\n")
    out = expand_mentions("explain @src/app.py.", settings(tmp_path))
    assert out.prompt.startswith("explain @src/app.py.\n\n" + ATTACH_HEADER)
    assert '<file path="src/app.py">' in out.prompt
    assert "    1\tprint(1)" in out.prompt and "    2\tprint(2)" in out.prompt
    assert [(a.path, a.note) for a in out.attached] == [("src/app.py", "2 lines")]
    assert out.problems == []


def test_quoted_path_with_spaces_and_duplicates(tmp_path):
    (tmp_path / "my notes.md").write_text("hello")
    out = expand_mentions('@"my notes.md" and again @"my notes.md"', settings(tmp_path))
    assert [a.path for a in out.attached] == ["my notes.md"]
    assert out.prompt.count("<file ") == 1


def test_folder_attaches_listing(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "x.py").write_text("x")
    out = expand_mentions("what is in @pkg/", settings(tmp_path))
    assert '<folder path="pkg">' in out.prompt and "x.py  (1 bytes)" in out.prompt


def test_long_file_attaches_first_lines_only(tmp_path):
    (tmp_path / "big.txt").write_text("\n".join(f"l{i}" for i in range(1, 11)))
    out = expand_mentions("@big.txt", settings(tmp_path, read_file_max_lines=3))
    assert "l3" in out.prompt and "l4" not in out.prompt
    assert "start_line=4" in out.prompt
    assert out.attached[0].note == "first 3 of 10 lines"


@pytest.mark.parametrize("raw, why", [("../x.txt", "outside"), ("nope.py", "not found")])
def test_bad_mentions_are_reported_not_attached(tmp_path, raw, why):
    out = expand_mentions(f"look at @{raw}", settings(tmp_path))
    assert out.prompt == f"look at @{raw}"
    assert len(out.problems) == 1 and why in out.problems[0]


def test_binary_file_is_not_attached(tmp_path):
    (tmp_path / "img.png").write_bytes(b"\x89PNG\0\0data")
    out = expand_mentions("@img.png", settings(tmp_path))
    assert not out.attached and "binary" in out.problems[0]


def test_attachment_budget(tmp_path):
    (tmp_path / "a.txt").write_text("a" * 300)
    (tmp_path / "b.txt").write_text("b" * 300)
    out = expand_mentions("@a.txt @b.txt", settings(tmp_path, mention_max_chars=500))
    assert [a.path for a in out.attached] == ["a.txt"]
    assert "b.txt not attached" in out.problems[0]
    assert "b" * 300 not in out.prompt


# ---------------------------------------------------------------- completion

def test_index_skips_ignored_dirs(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.py").write_text("")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "dep.js").write_text("")
    assert FileIndex(tmp_path).paths() == ["src/", "src/main.py"]


def test_rank_prefers_prefix_then_name_then_fuzzy():
    paths = ["docs/", "docs/cli_notes.md", "maxie/cli.py", "cli.py", "maxie/client_api.py", "c/l/i.txt"]
    assert rank(paths, "cli") == [
        "cli.py",               # path prefix
        "maxie/cli.py",         # name prefix, then shorter
        "docs/cli_notes.md",
        "maxie/client_api.py",
        "c/l/i.txt",            # letters in order
    ]
    assert rank(paths, "")[:2] == ["docs/", "cli.py"]  # top level first


def complete(completer, text):
    return [(c.text, c.start_position) for c in completer.get_completions(Document(text), CompleteEvent())]


def test_completer(tmp_path):
    (tmp_path / "app.py").write_text("")
    (tmp_path / "my dir").mkdir()
    (tmp_path / "my dir" / "a b.txt").write_text("")
    c = MentionCompleter(FileIndex(tmp_path))
    assert complete(c, "fix @ap") == [("app.py", -2)]
    assert complete(c, "open @my") == [('"my dir/', -2), ('"my dir/a b.txt"', -2)]
    assert complete(c, 'open @"my dir/a') == [('"my dir/a b.txt"', -9)]
    assert complete(c, "mail me@ap") == []
    assert complete(c, "no mention") == []
