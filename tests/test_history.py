from pydantic_ai import ModelRequest, ModelResponse, TextPart, ThinkingPart, UserPromptPart

from maxie_agent.cli import History


def turn(prompt: str, answer: str, thinking: str = "") -> list:
    parts = ([ThinkingPart(content=thinking)] if thinking else []) + [TextPart(content=answer)]
    return [ModelRequest(parts=[UserPromptPart(content=prompt)]), ModelResponse(parts=parts)]


def test_strips_thinking():
    h = History(char_budget=10_000)
    h.add(turn("q", "a", thinking="long reasoning"))
    response = h.messages()[1]
    assert [type(p) for p in response.parts] == [TextPart]


def test_drops_oldest_whole_turns_but_keeps_latest():
    h = History(char_budget=250)
    assert h.add(turn("first", "x" * 100)) == 0
    assert h.add(turn("second", "y" * 100)) == 0
    assert h.add(turn("third", "z" * 100)) == 1
    prompts = [m.parts[0].content for m in h.messages() if isinstance(m, ModelRequest)]
    assert prompts == ["second", "third"]
    # A single oversized turn is never dropped.
    h.add(turn("huge", "w" * 1000))
    assert [m.parts[0].content for m in h.messages() if isinstance(m, ModelRequest)] == ["huge"]
