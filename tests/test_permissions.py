from maxie_agent.permissions import Answer, Category, PermissionGate, parse_answer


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
    assert parse_answer("") == (Answer.NO, None)
    assert parse_answer("n") == (Answer.NO, None)
    assert parse_answer("use pnpm instead") == (Answer.NO, "use pnpm instead")


def test_yes_asks_every_time():
    ask, calls = scripted((Answer.YES, None), (Answer.YES, None))
    gate = PermissionGate(ask=ask)
    assert gate.request(Category.READ, "read_file a").allowed
    assert gate.request(Category.READ, "read_file b").allowed
    assert len(calls) == 2


def test_always_covers_whole_category_for_read_and_write():
    ask, calls = scripted((Answer.ALWAYS, None))
    gate = PermissionGate(ask=ask)
    assert gate.request(Category.WRITE, "edit a").allowed
    assert gate.request(Category.WRITE, "create b").allowed
    assert len(calls) == 1


def test_always_for_shell_is_exact_command_only():
    ask, calls = scripted((Answer.ALWAYS, None), (Answer.NO, None))
    gate = PermissionGate(ask=ask)
    assert gate.request(Category.SHELL, "npm test").allowed
    assert gate.request(Category.SHELL, "npm test").allowed
    assert not gate.request(Category.SHELL, "rm -rf /").allowed
    assert [s for _, s in calls] == ["npm test", "rm -rf /"]


def test_denial_carries_feedback():
    ask, _ = scripted((Answer.NO, "use yarn"))
    d = PermissionGate(ask=ask).request(Category.SHELL, "npm i")
    assert not d.allowed
    assert "use yarn" in d.denial_message("shell: npm i")


def test_auto_and_reset():
    ask, calls = scripted((Answer.YES, None))
    gate = PermissionGate(ask=ask, auto={Category.READ})
    assert gate.request(Category.READ, "x").allowed
    assert calls == []
    gate.reset()
    assert gate.request(Category.READ, "x").allowed
    assert len(calls) == 1
