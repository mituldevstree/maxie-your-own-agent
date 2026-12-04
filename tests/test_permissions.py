import json

import pytest

from maxie_agent.permissions import (
    Answer,
    ApprovalStore,
    Category,
    PermissionGate,
    parse_answer,
    shell_programs,
)


def scripted(*answers):
    """ask() stub that replays answers and records every prompt."""
    calls = []
    queue = list(answers)

    def ask(category, summary, detail):
        calls.append((category, summary))
        return queue.pop(0)

    return ask, calls


def test_parse_answer():
    assert parse_answer("y") == (Answer.YES, None)
    assert parse_answer(" YES ") == (Answer.YES, None)
    assert parse_answer("a") == (Answer.ALWAYS, None)
    assert parse_answer("ALL") == (Answer.ALWAYS_ALL, None)
    assert parse_answer("") == (Answer.NO, None)
    assert parse_answer("n") == (Answer.NO, None)
    assert parse_answer("use pnpm instead") == (Answer.NO, "use pnpm instead")


def test_yes_asks_every_time():
    ask, calls = scripted((Answer.YES, None), (Answer.YES, None))
    gate = PermissionGate(ask=ask)
    assert gate.request(Category.READ, "read_file a").allowed
    assert gate.request(Category.READ, "read_file b").allowed
    assert len(calls) == 2


@pytest.mark.parametrize("first", [Category.READ, Category.WRITE])
def test_always_covers_reads_and_writes_together(first):
    ask, calls = scripted((Answer.ALWAYS, None))
    gate = PermissionGate(ask=ask)
    assert gate.request(first, "x").allowed
    assert gate.request(Category.WRITE, "edit a").allowed
    assert gate.request(Category.READ, "read_file b").allowed
    assert len(calls) == 1


def test_always_for_shell_covers_the_programs_of_the_command():
    ask, calls = scripted((Answer.ALWAYS, None), (Answer.NO, None), (Answer.ALWAYS, None))
    gate = PermissionGate(ask=ask)
    assert gate.request(Category.SHELL, "git status").allowed
    assert gate.request(Category.SHELL, "git diff --stat").allowed
    assert not gate.request(Category.SHELL, "npm test").allowed  # other program: asked
    assert gate.request(Category.SHELL, "cd app && npm test").allowed  # approves cd and npm
    assert gate.request(Category.SHELL, "npm test 2>&1 | git apply").allowed
    assert [s for _, s in calls] == ["git status", "npm test", "cd app && npm test"]


def test_destructive_commands_always_ask():
    ask, calls = scripted((Answer.ALWAYS, None), (Answer.YES, None), (Answer.ALWAYS_ALL, None), (Answer.YES, None))
    gate = PermissionGate(ask=ask)
    assert gate.request(Category.SHELL, "git status").allowed
    assert gate.request(Category.SHELL, "git push origin main --force").allowed
    assert gate.request(Category.SHELL, "rm -rf build").allowed  # "all" on a destructive one
    assert gate.request(Category.SHELL, "curl example.com").allowed  # covered by "all"
    assert gate.request(Category.SHELL, "rm -rf build").allowed  # still asked
    assert len(calls) == 4


def test_complex_command_is_approved_exactly():
    ask, calls = scripted((Answer.ALWAYS, None), (Answer.YES, None))
    gate = PermissionGate(ask=ask)
    assert gate.request(Category.SHELL, 'sh -c "make test"').allowed
    assert gate.request(Category.SHELL, 'sh -c "make test"').allowed
    assert gate.request(Category.SHELL, 'sh -c "make clean"').allowed
    assert gate.programs == set()
    assert [s for _, s in calls] == ['sh -c "make test"', 'sh -c "make clean"']


def test_denial_carries_feedback():
    ask, _ = scripted((Answer.NO, "use yarn"))
    d = PermissionGate(ask=ask).request(Category.SHELL, "npm i")
    assert not d.allowed
    assert "use yarn" in d.denial_message("shell: npm i")


def test_preapproved_survives_reset():
    ask, calls = scripted((Answer.ALWAYS, None), (Answer.YES, None))
    gate = PermissionGate(ask=ask, preapproved={Category.READ})
    assert gate.request(Category.READ, "x").allowed  # not asked
    assert gate.request(Category.WRITE, "y").allowed  # asked: always
    gate.reset()
    assert gate.request(Category.READ, "x").allowed  # --allow-read still applies
    assert gate.request(Category.WRITE, "y").allowed  # asked again
    assert [c for c, _ in calls] == [Category.WRITE, Category.WRITE]


# ---------------------------------------------------------------- shell_programs

@pytest.mark.parametrize("command, programs", [
    ("npm test", {"npm"}),
    ("cd app && npm test", {"cd", "npm"}),
    ("python -m pytest -q 2>&1 | tail -5", {"python", "tail"}),
    ('git commit -m "fix: a && b; c | d"', {"git"}),
    ("git log --format='%h | %s'", {"git"}),
    ("FOO=1 BAR=x npm run build", {"npm"}),
    ("(cd app; make)", {"cd", "make"}),
    ("echo a\\; rm x", {"echo"}),  # escaped ; is an argument
    ("npm test &> log.txt", {"npm"}),
    ("echo ok; rm x", {"echo", "rm"}),
    (">out.txt python x.py", {"python"}),  # leading redirect is not the program
    ("2>/dev/null > 'a b.log' FOO=1 make", {"make"}),
])
def test_shell_programs_posix(command, programs):
    assert shell_programs(command, windows=False) == programs


@pytest.mark.parametrize("command, programs", [
    ("dir & del x.txt", {"dir", "del"}),
    ("Python.EXE -m pytest", {"python"}),
    ('"C:\\Program Files\\nodejs\\node.exe" app.js', {"c:\\program files\\nodejs\\node"}),
    ("echo 'a & del x'", {"echo", "del"}),  # cmd.exe does not quote with '
    ("echo a ^& b", {"echo"}),  # ^& is a literal &
    ('echo ^"& del x', {"echo", "del"}),  # ^" does not open a quote
    ("@echo off", {"echo"}),
    ("npm test 2>&1", {"npm"}),
    ("echo a &>x del", {"echo", "del"}),  # &> is not a redirect in cmd.exe
    ('> "log file.txt" python x.py', {"python"}),
])
def test_shell_programs_windows(command, programs):
    assert shell_programs(command, windows=True) == programs


@pytest.mark.parametrize("command", [
    "echo $(rm -rf x)",
    "echo `whoami`",
    "diff <(ls a) <(ls b)",
    "cat <<EOF\nhi\nEOF",
    "echo $'a'",
    "echo \"unclosed",
    'echo \\"; rm x; echo \\"x"',  # posix: escaped quotes leave one open
    "sh -c 'rm -rf /'",
    "find . -name '*.pyc' | xargs rm",
    "sudo apt install x",
    "env FOO=1 npm test",
    "",
])
def test_shell_programs_refuses_what_it_cannot_tell(command):
    assert shell_programs(command, windows=False) is None


@pytest.mark.parametrize("command", ["cmd /c del x", "powershell -c ls", "start notepad", 'for /f %i in (\'dir\') do echo %i'])
def test_shell_programs_refuses_windows_wrappers(command):
    assert shell_programs(command, windows=True) is None


# ---------------------------------------------------------------- saved approvals

def test_always_answers_are_saved_per_workspace(tmp_path):
    path = tmp_path / "home" / "permissions.json"
    ws_a, ws_b = tmp_path / "a", tmp_path / "b"
    ws_a.mkdir()
    ws_b.mkdir()
    ask, calls = scripted((Answer.ALWAYS, None), (Answer.ALWAYS, None), (Answer.ALWAYS, None))

    gate = PermissionGate(ask=ask, store=ApprovalStore(path, ws_a))
    gate.request(Category.READ, "read_file x")
    gate.request(Category.SHELL, "git status")
    gate.request(Category.SHELL, "sh -c 'make'")
    assert len(calls) == 3

    again = PermissionGate(ask=ask, store=ApprovalStore(path, ws_a))  # a new maxie run
    assert again.allows(Category.WRITE, "edit y")
    assert again.allows(Category.SHELL, "git diff")
    assert again.allows(Category.SHELL, "sh -c 'make'")
    assert not again.allows(Category.SHELL, "npm test")
    assert again.has_approvals

    other = PermissionGate(ask=ask, store=ApprovalStore(path, ws_b))
    assert not other.has_approvals

    again.reset()
    assert not PermissionGate(ask=ask, store=ApprovalStore(path, ws_a)).has_approvals
    assert json.loads(path.read_text(encoding="utf-8")) == {}


def test_all_shell_is_saved_and_preapproved_is_not(tmp_path):
    path = tmp_path / "permissions.json"
    ask, _ = scripted((Answer.ALWAYS_ALL, None))
    gate = PermissionGate(ask=ask, preapproved={Category.READ}, store=ApprovalStore(path, tmp_path))
    gate.request(Category.SHELL, "npm test")
    entry = ApprovalStore(path, tmp_path).load()
    assert entry["all_shell"] is True
    assert entry["categories"] == []
    assert PermissionGate(ask=ask, store=ApprovalStore(path, tmp_path)).allows(Category.SHELL, "curl x")


@pytest.mark.parametrize("content", ["not json", "[1, 2]", '{"x": 1}'])
def test_bad_saved_file_means_nothing_approved(tmp_path, content):
    path = tmp_path / "permissions.json"
    path.write_text(content, encoding="utf-8")
    gate = PermissionGate(ask=scripted()[0], store=ApprovalStore(path, tmp_path))
    assert not gate.has_approvals


def test_bad_saved_values_are_ignored(tmp_path):
    path = tmp_path / "permissions.json"
    store = ApprovalStore(path, tmp_path)
    bad = {"categories": "read", "programs": [1, "git"], "commands": None, "all_shell": "yes"}
    path.write_text(json.dumps({store.key: bad}), encoding="utf-8")
    gate = PermissionGate(ask=scripted()[0], store=store)
    assert gate.auto == set() and gate.allowed_commands == set() and not gate.all_shell
    assert gate.programs == {"git"}


def test_save_failure_warns_and_keeps_session_approval(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    warnings = []
    ask, _ = scripted((Answer.ALWAYS, None))
    gate = PermissionGate(ask=ask, store=ApprovalStore(blocker / "permissions.json", tmp_path), on_warning=warnings.append)
    assert gate.request(Category.WRITE, "edit a").allowed
    assert gate.allows(Category.WRITE, "edit b")
    assert len(warnings) == 1 and "Could not save approvals" in warnings[0]
