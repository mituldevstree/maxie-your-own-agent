# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

Maxie is a local coding agent for the terminal, built on **pydantic-ai 2.77** with a **local Ollama** model (default `qwen3.8:latest`). The user must approve every read, write and shell action. `README.md` covers usage, and `docs/ARCHITECTURE.md` covers the design and the steps for adding a tool.

## Commands

```
python maxie.py -w <project-dir>              # run (or: python -m maxie_agent, or `maxie` after pip install -e .)
python -m pytest -q                           # all tests (no model or Ollama needed)
python -m pytest tests/test_tools.py::test_edit_errors -q   # single test
pip install -r requirements.txt
```

## Environment

- Python 3.13 (Microsoft Store install). The dependencies are in the user site-packages and there is no venv. Don't run with `python -I`: isolated mode hides the user site-packages, so the imports fail.
- Ollama runs at `localhost:11434` and serves `qwen3.8` (27B, Q4_K_M, 17 GB) with a 32k context on CPU only. Expect a single agent turn to take well over the 60–90 s the old 6.6 GB `mimo-v2.6` needed. Use a long timeout for any end-to-end run against the real model.

## Architecture: the non-obvious parts

- Most of the design lives in `maxie_agent/tools.py`, `permissions.py` and `ui.py`. Tools are `async def` with `sequential=True` on purpose: the permission prompt calls blocking `input()` and must run on the main thread, without other prompts interleaving. Don't convert them to sync functions.
- Every tool resolves its paths through `ws_path()`, which confines them to the workspace, and only then calls `_permit()`. It validates arguments first, raising `ModelRetry` so the model fixes them; a user denial is *returned* as a `DENIED: …` string, not raised.
- The gate's "always" answer on a read or a write allows both reads and writes. For shell it allows the *programs* the command runs (`permissions.shell_programs`); commands it can't parse safely are approved only as the exact string, `all` allows every command, and anything matching `DESTRUCTIVE` always asks. "Always" answers are saved per workspace in `~/.maxie/permissions.json` (`MAXIE_APPROVALS_FILE`, empty = off), outside the workspace so a repo can't pre-approve itself.
- `@path` in a user prompt is expanded by `mentions.expand_mentions` before the run: tagged files and folders are appended to the prompt text, workspace-confined but *not* gated, since the user typed them. The `@` menu comes from `mentions.mention_prompt_session`: it highlights a match by setting `complete_state.complete_index` directly (not `go_to_completion`, which would write it into the input), overrides Enter/Tab/Up/Down/Esc while the menu is open, and re-runs completion from `on_text_changed` because prompt_toolkit only completes after inserts.
- The base prompt (`maxie_agent/prompts/SYSTEM_PROMPT.md`) is passed as `instructions=`, together with dynamic environment info and the workspace's `MAXIE.md`. It is never stored in history. `cli.History` removes thinking parts and drops whole turns once it passes `history_char_budget`.
- `ui.UI.handle_events` is the pydantic-ai `event_stream_handler`. It streams text and prints the Claude Code-style activity log (`● Read(path)` / `⎿  Read 12 lines`); the wording per tool lives in `activity.py`. If a tool's return text changes, update its summary there.
- Tool-call headers are queued: pydantic-ai emits every `FunctionToolCallEvent` of a batch before any result, so the UI prints a header only when that call starts (after the previous result).
- The status line is a Rich `Live` (`ui._Status`). It must be stopped before any partial-line write (streamed text, shown thinking) and before `input()` (the permission prompt); full-line `console.print` while it runs is fine. `cli.run_turn` stops it in `finally` so the cursor comes back on any exception.
- `ctx.usage` in the event handler is the run's live `RunUsage`; it only gains tokens when a response finishes, so the status line adds a chars/4 estimate for the response still streaming. `result.usage` is a property in 2.77, not a method.

## pydantic-ai gotchas

- The model name goes on `OllamaModel(model_name, provider=...)`. `OllamaProvider` accepts only `base_url`, `api_key`, `openai_client` and `http_client`.
- `maxie_agent/__init__.py` sets `PYDANTIC_AI_NO_BANNER=1` before pydantic-ai is imported. Otherwise every run prints an ASCII banner.
- In 2.77 a tool's `ModelRetry` arrives as a `ToolReturnPart` with `outcome='retried'`, not a `RetryPromptPart`. Check `outcome` to spot tool errors.
- pydantic-ai changes quickly. Check signatures against the installed version (`inspect.signature`) rather than from memory.
