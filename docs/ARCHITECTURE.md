# Maxie architecture

## Modules

```
maxie.py                  entry shim → maxie_agent.cli.main()
maxie_agent/
  __init__.py             sets PYDANTIC_AI_NO_BANNER before pydantic_ai is imported
  __main__.py             `python -m maxie_agent`
  config.py               Settings dataclass (defaults ← env vars ← CLI flags)
  permissions.py          PermissionGate: read / write / shell approval, "always" grants (per program
                          for shell), saved per workspace by ApprovalStore
  tools.py                MaxieDeps + the 7 tools + workspace path sandbox
  agent.py                build_agent(): OllamaModel + instructions + tools
  mentions.py             @path mentions: attach tagged files to the prompt, @-completion menu
  ui.py                   rich console output, welcome screen, live status line, streaming,
                          permission prompt rendering
  activity.py             Claude Code-style activity log text: `● Read(path)` / `⎿  Read 12 lines`,
                          result summaries per tool, numbered diffs (pure functions)
  usage.py                session token totals (SessionUsage) and token/duration formatting
  cli.py                  arg parsing, Ollama health check, REPL, history trimming
  prompts/SYSTEM_PROMPT.md  Maxie's base instructions (loaded at runtime)
tests/                    pytest; no model needed
```

## One turn

```
user input ──► cli.run_turn()
                 mentions.expand_mentions(): append each @file / @folder to the prompt
                 agent.run_sync(prompt, deps, message_history, event_stream_handler)
                   │
                   ├─► model (Ollama, OpenAI-compatible, streaming)
                   │     events ──► ui.UI.handle_events (status line / text / tool-call lines)
                   │
                   ├─► tool call ──► tools.<fn>(ctx)
                   │                   ├─ ws_path(): resolve and confine to workspace
                   │                   ├─ deps.gate.request(category, summary, detail)
                   │                   │     └─ ui.ask_permission()  (y / a / n / feedback)
                   │                   └─ do the work, return a truncated string
                   │
                   └─► repeat until the model returns plain text
                 history.add(result.new_messages()), then trim to the char budget
```

## Key decisions

- **Tools are `async def` and `sequential=True`.** The permission prompt calls blocking `input()`. Because the tools are async, the prompt runs on the event-loop thread (the main thread), so `Ctrl+C` reaches it cleanly and two prompts can never interleave. The blocking file I/O is acceptable because this is a single-user CLI.
- **A denial is a return value, not an exception.** The tool returns a plain-language `DENIED: …` string, so the model can adapt. Path escapes and bad arguments raise `ModelRetry`, so the model corrects its arguments.
- **The base prompt goes in `instructions=`, not `system_prompt=`.** It is re-sent on every run and is never stored in the message history, so trimming history cannot drop it. Dynamic environment info (OS, shell, workspace, date) and `MAXIE.md` are appended as extra instruction functions.
- **History is trimmed by whole turns.** Each turn's `new_messages()` is kept as one unit, and the oldest units are dropped once the total exceeds `history_char_budget`. That keeps tool-call/tool-return pairs intact.
- **Shell:** `cmd.exe` on Windows and `/bin/sh` elsewhere (via `shell=True`), with `stdin=DEVNULL` so interactive commands fail fast instead of hanging. On timeout the whole process tree is killed (`taskkill /T` or `killpg`), because killing only the shell would leave its children holding the output pipes open.
- **`@` mentions skip the permission gate.** The user typed the path, so the read is theirs, not the model's. They are still confined to the workspace, rendered with the same `numbered_view` / `dir_view` helpers as `read_file` / `list_dir`, and capped by `mention_max_chars`. The attached text becomes part of the user prompt, so it is stored in history and trimmed with its turn.
- **The activity log prints a tool's header when the tool starts.** pydantic-ai emits a `FunctionToolCallEvent` for every call in a batch before running any of them, so `ui.UI` queues the calls and prints the next header only when the previous result arrives. Each header therefore sits directly above its own permission prompt and result. A write's diff reaches the UI from `ask_permission`, or from `PermissionGate.on_auto` when the write was auto-approved; the diff is shown under the result only in the second case.
- **Shell "always" is per program.** `shell_programs()` splits a command at `;`, `&`, `|`, `&&`, `||` and newlines outside quotes, with the quoting and escape rules of the shell `run_shell` uses (cmd.exe: `"` and `^`; sh: `"`, `'` and `\`), and takes each segment's program after any leading redirections and (sh) variable assignments. When in doubt it splits more, which only means more prompts. It returns `None`, and the command can then only be approved exactly, for anything it cannot see through: `$(...)`, backticks, heredocs, an open quote, or a program that runs other commands (`sh`, `cmd`, `xargs`, `sudo`, ...). Commands matching `DESTRUCTIVE` are never auto-approved.
- **Saved approvals live outside the workspace.** `ApprovalStore` keeps one entry per workspace (keyed by its normalized absolute path) in `~/.maxie/permissions.json`, so a repository cannot pre-approve itself. `--allow-read` goes into `PermissionGate.preapproved`, which is never saved and survives `/reset-perms`.
- **Truncation:** every tool output is capped (`max_tool_output_chars`, head + tail), because local models run with small context windows.

## Adding a tool

1. Write an `async def my_tool(ctx: RunContext[MaxieDeps], ...) -> str` in `tools.py`. Its docstring is the description the model sees, and its parameter docs become the schema.
2. Validate arguments first (raise `ModelRetry`), then gate the action with `if denied := _permit(ctx, Category.X, summary, detail): return denied` before any side effect.
3. Add it to `TOOLS` at the bottom of `tools.py`.
4. Mention it in `prompts/SYSTEM_PROMPT.md` if the model needs guidance on when to use it.
