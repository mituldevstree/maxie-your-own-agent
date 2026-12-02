import io

from pydantic_ai import ModelRequest, ModelResponse, TextPart, UserPromptPart
from pydantic_ai.usage import RequestUsage, RunUsage
from rich.console import Console

from maxie_agent.config import Settings
from maxie_agent.ui import UI
from maxie_agent.usage import SessionUsage, fmt_duration, fmt_tokens, last_request_tokens


def test_fmt_tokens():
    assert fmt_tokens(0) == "0"
    assert fmt_tokens(412) == "412"
    assert fmt_tokens(1000) == "1k"
    assert fmt_tokens(8240) == "8.2k"
    assert fmt_tokens(32_768) == "32.8k"
    assert fmt_tokens(128_000) == "128k"


def test_fmt_duration():
    assert fmt_duration(7.9) == "7s"
    assert fmt_duration(72) == "1m 12s"
    assert fmt_duration(3720) == "1h 2m"


def test_session_usage_adds_runs_and_keeps_last_context():
    s = SessionUsage()
    s.add(RunUsage(input_tokens=1000, output_tokens=50, requests=2, tool_calls=1), context_tokens=600)
    s.add(None)  # interrupted before any request finished
    s.add(RunUsage(input_tokens=2000, output_tokens=70, requests=1))
    assert (s.turns, s.requests, s.tool_calls) == (3, 3, 1)
    assert (s.input_tokens, s.output_tokens, s.total_tokens) == (3000, 120, 3120)
    assert s.context_tokens == 600


def test_last_request_tokens_uses_final_response():
    msgs = [
        ModelRequest(parts=[UserPromptPart("hi")]),
        ModelResponse(parts=[TextPart("a")], usage=RequestUsage(input_tokens=100, output_tokens=5)),
        ModelRequest(parts=[UserPromptPart("more")]),
        ModelResponse(parts=[TextPart("b")], usage=RequestUsage(input_tokens=250, output_tokens=7)),
    ]
    assert last_request_tokens(msgs) == 250
    assert last_request_tokens([]) is None


def _ui(**console_kw):
    buf = io.StringIO()
    console = Console(file=buf, width=120, color_system=None, legacy_windows=False, **console_kw)
    return UI(Settings(context_window=10_000), console), buf


def test_turn_summary_shows_tokens_requests_and_context():
    ui, _ = _ui()
    line = ui.turn_summary(RunUsage(input_tokens=8240, output_tokens=412, requests=3), 8_500).plain
    assert "↑ 8.2k ↓ 412 tokens" in line
    assert "3 requests" in line
    assert "context 8.5k/10k (85%)" in line


def test_live_tokens_estimate_then_exact():
    ui, _ = _ui()
    ui.start_turn()
    ui.run_usage = RunUsage()
    ui._count("x" * 400)  # ~100 tokens streamed, request not finished
    assert ui.live_output_tokens() == 100
    ui.run_usage.output_tokens = 120  # request finished: exact count replaces the estimate
    assert ui.live_output_tokens() == 120


def test_no_spinner_without_terminal():
    ui, buf = _ui()
    ui.start_turn()
    assert ui._live is None
    ui.end_turn("answer", RunUsage(input_tokens=10, output_tokens=2, requests=1))
    out = buf.getvalue()
    assert "answer" in out and "↑ 10 ↓ 2 tokens" in out


def test_banner_lists_every_command():
    ui, buf = _ui()
    ui.banner()
    out = buf.getvalue()
    for cmd in ("/help", "/usage", "/clear", "/perms", "/reset-perms", "/think", "/exit"):
        assert cmd in out
