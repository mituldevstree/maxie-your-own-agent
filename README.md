# Maxie

Maxie is a local AI coding agent that runs in your terminal. It works on your web app or code in any language using a model on your own machine through [Ollama](https://ollama.com), with no cloud API. Before Maxie reads files, writes files or runs commands, it asks your permission.

Built with [pydantic-ai](https://ai.pydantic.dev).

## Requirements

- Python 3.11+
- Ollama running locally, with a model that supports **tool calling**. The default is `qwen3.8:latest`:
  ```
  ollama pull qwen3.8:latest
  ```

## Install

From this folder:

```
pip install -r requirements.txt
```

To get a global `maxie` command you can run from any project folder, use this optional editable install:

```
pip install -e .
```

The `maxie` command only works if Python's user `Scripts` folder is on your `PATH`. If you get "command not found", use `python D:\path\to\Maxie-MyAgent\maxie.py` instead.

## Usage

Open a terminal in the project you want Maxie to work on, then run:

```
maxie                              # workspace = current folder
maxie -w D:\Projects\my-web-app    # or point it at a folder
python maxie.py -w D:\Projects\my-web-app
```

Then ask for what you want in plain language:

```
maxie> add a contact form page to this Express app with server-side validation
maxie> why does `npm test` fail? fix it
maxie> write a Python script that renames all .jpeg files in ./photos to .jpg
```

### Options

| Flag | Env var | Default | Meaning |
|---|---|---|---|
| `-w, --workspace DIR` | | current folder | The folder Maxie may touch. Paths outside it are refused. |
| `-m, --model NAME` | `MAXIE_MODEL` | `qwen3.8:latest` | Ollama model |
| `--base-url URL` | `MAXIE_OLLAMA_URL` | `http://localhost:11434/v1` | Ollama's OpenAI-compatible endpoint |
| `--allow-read` | | off | Approve all reads up front, and ask only for writes and commands |
| `--timeout SEC` | `MAXIE_CMD_TIMEOUT` | `120` | Time limit for each shell command |
| `--max-steps N` | `MAXIE_MAX_STEPS` | `60` | Most model requests allowed in one reply |
| | `MAXIE_APPROVALS_FILE` | `~/.maxie/permissions.json` | Where "always" answers are saved. Set it empty to keep them for the session only |
| | `MAXIE_CONTEXT_WINDOW` | `32768` | Context size used to show how full the context is (display only; Ollama sets the real size) |

### Commands inside Maxie

| Command | Action |
|---|---|
| `/help` | Show commands and usage tips (also shown at startup) |
| `/usage` | Token usage for the session: input, output, requests, tool calls, context fill (`/tokens` works too) |
| `/clear` | Forget the conversation and start fresh |
| `/perms` | Show what is approved |
| `/reset-perms` | Revoke every "always" approval, saved ones too |
| `/think` | Show or hide the model's reasoning |
| `/exit` | Quit (`Ctrl+D` works too) |

Press `Ctrl+C` while Maxie is working to interrupt the current reply.

### Attaching files with `@`

Type `@` followed by a path to send a file's contents along with your message:

```
maxie> explain @src/app.py
maxie> the tests in @tests/ fail since @"src/my utils.js" changed, fix it
```

As you type after `@`, a menu lists matching workspace files and folders, with the best match highlighted. Prefix, file-name and fuzzy matches are all offered; `node_modules`, `.git` and other ignored folders are skipped. Every character you add or delete re-filters the list.

| Key (menu open) | Action |
|---|---|
| `↑` / `↓` | Move the highlight |
| `Enter` or `Tab` | Insert the highlighted path. A folder opens: its contents are listed next. A file ends the mention with a space and closes the menu. |
| `Esc` | Close the menu |

While the menu is open, `Enter` picks a path instead of sending; press `Enter` again once the menu is closed to send. Quote paths that contain spaces (the menu does it for you).

When you send the message, each tagged file is attached as `read_file` would show it (the first 400 lines, numbered), and a tagged folder as its `list_dir` listing. Maxie prints a `@ path (N lines)` line for each. You typed the path yourself, so tagged files are read without a permission prompt. Paths outside the workspace, missing paths and binary files are not attached, and Maxie warns you. Attachments are capped at 24,000 characters per message, to protect the local model's small context window.

### What Maxie is doing

Maxie logs each step as it works, like Claude Code does. Each message and tool call gets its own bullet, and each tool call shows its result under `⎿`:

```
● I'll look at the project first.

● Find(pattern: "*.py")
  ⎿  Found 3 files

● Read(src/app.py)
  ⎿  Read 6 lines

● Search(pattern: "def ", path: "src")
  ⎿  Found 3 matches in 2 files

● Update(src/app.py)
  ⎿  Updated src/app.py with 1 addition and 1 removal
         1   def main():
         2 -     run()
         2 +     run(debug=True)

● Shell(python -m pytest -q)
  ⎿  … +3 earlier lines
     52 passed in 10.63s

● Done. `main()` now calls `run(debug=True)` and the tests pass.
```

| Tool | Shown as | Result line |
|---|---|---|
| `list_dir` | `List(path)` | number of entries |
| `find_files` | `Find(pattern: …)` | number of files found |
| `search_code` | `Search(pattern: …, path: …)` | matches and files |
| `read_file` | `Read(path)` | lines read |
| `edit_file` / `write_file` | `Update(path)` / `Write(path)` | lines added and removed |
| `run_command` | `Shell(command)` | the last 4 lines of output; a non-zero exit code in red |

Errors (such as a file that does not exist) and actions you denied show in red. A call that needs your approval shows its header first, then the permission prompt, then its result. For writes you have already approved with `a`, the diff is shown under the result, because no prompt showed it.

### Status line and token usage

While Maxie works, a live status line shows what it is doing, how long it has taken and roughly how many tokens it has generated:

```
✻ Pondering… (42s · ↓ 310 tokens · running read_file · ctrl+c to interrupt)
```

After each reply, a summary line shows the tokens the reply used and how full the context window is (yellow from 80%):

```
✻ Brewed for 1m 12s · ↑ 8.2k ↓ 412 tokens · 3 requests · context 9.1k/32.8k (28%)
```

`↑` counts prompt tokens sent to the model, summed over every request in the reply (each request re-sends the conversation). `↓` counts tokens the model generated. Interrupted or failed replies are counted too. The status line appears only in a real terminal.

## Permissions

Each tool falls into one of three categories, and each use is approved separately:

| Category | Tools | What you see before approving |
|---|---|---|
| **read** | `list_dir`, `find_files`, `search_code`, `read_file` | The path or pattern |
| **write** | `write_file`, `edit_file` | A diff of the change |
| **shell** | `run_command` | The exact command |

At a prompt, answer:

- `y` to allow it once.
- `a` to always allow it. For a read or a write, this allows all reads and writes. For a shell command, it allows any later command run with the same programs: `a` on `cd app && npm test` also allows `npm run build` and `cd src`. A command whose programs Maxie cannot tell for sure (`$(...)`, backticks, heredocs, or a program that runs other commands, such as `sh -c`, `cmd /c`, `xargs` or `sudo`) is allowed only exactly as written.
- `all` (shell only) to allow every command.
- `n` to deny it. Maxie is told you said no and won't retry the same action.
- **any other text** to deny it and pass your text to Maxie as an instruction, for example `use pnpm, not npm`.

Commands that look destructive (`rm -rf`, `del /s`, `git reset --hard`, `git push --force` and the like) are asked about every time, whatever you answered before.

"Always" answers are saved per workspace folder in `~/.maxie/permissions.json`, so the next run in that folder starts with them; Maxie lists them at startup. The file lives outside the workspace on purpose: a cloned repository cannot ship approvals for itself. `/reset-perms` forgets them, and `MAXIE_APPROVALS_FILE=` (empty) turns saving off.

Maxie can never access paths outside the workspace, even if you approve them.

## Project instructions: `MAXIE.md`

If the workspace root contains a `MAXIE.md`, Maxie loads it at startup as standing instructions for that project. Apart from files you tag with `@`, this is the one file it reads without asking. Use it for things like:

```markdown
# MAXIE.md
- Stack: Next.js 15 + TypeScript + Tailwind, pnpm.
- Run tests with `pnpm test`, lint with `pnpm lint`.
- Never edit files under `src/generated/`.
```

## Tips for local models

- Local models are much slower than cloud models, especially on CPU only. Give focused tasks: "add X to file Y" works better than "build me a whole app".
- **Context window:** Ollama loads `qwen3.8` with a 32k-token context by default. To raise it, set `OLLAMA_CONTEXT_LENGTH` (for example to `65536`) before starting Ollama. That uses more RAM. When the conversation gets long, Maxie drops the oldest turns; use `/clear` between unrelated tasks.
- Maxie won't start servers that run until you stop them, such as `npm run dev`. Run those in another terminal yourself.
- If tool calls misbehave, try a stronger tool-calling model, for example `maxie -m qwen3:14b`.

## Development

```
python -m pytest -q      # tests; no model or Ollama needed
```

For the module layout, the design decisions and how to add a tool, see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).
