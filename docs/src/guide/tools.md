# Tools

`gg` provides eight built-in tools: `read`, `bash`, `edit`, `write`, `grep`, `find`, `ls`, `outline`. Parameters and descriptions are in the generated [Built-in tools](../reference/tools.md) reference; this page covers behaviour and limits.

## Principles

- Mutating tools (`bash`, `edit`, `write`) run **one at a time**, in the order the model called them. Contiguous runs of 2+ read-only tools (`read`, `grep`, `find`, `ls`, `outline`) execute **in parallel** (up to 8 in flight) while preserving call order in events and session history.
- Tool failures are returned to the model as tool results so it can recover. Only transport and session I/O errors abort a run.
- Truncated outputs include an explicit truncation marker.
- Every tool `path` resolves the same way: relative to the working directory, absolute, or starting with `~` (expanded against `$HOME`; `~user` stays literal).

## Stopping a run

`Esc` or `Ctrl+C` (or `SIGTERM`) aborts an active run immediately:

- A `bash` command has its whole process group killed; the model is told `command aborted by user and killed`, followed by any output received before the kill. A kept [background job](#bash) keeps running; an abort only ends a `wait_for` on it.
- A `grep` or `find` walk stops and returns what it found so far, as an error saying the results are partial. A call that had not started does not start. An `outline` scan stops and reports `aborted by user`.
- Aborted tool calls do not trigger `post_tool` [hooks](hooks.md).

## Choosing which tools are offered

```sh
gg --tools read,outline,grep,find,ls -p "review src/ for panics"   # read-only
```

or `tools = [...]` in [config](configuration.md). The flag overrides the config.

## `read`

Reads a text file with 1-based line numbers (`N| text`). The default page is 400 lines or 24 KiB, whichever comes first, with a `[truncated: ...]` note. `offset` (1-based line) and `limit` stream sequentially so you can page cleanly past 50 KiB; `limit` caps at 2000 lines. A line longer than 500 characters is cut with `…` so a minified file cannot fill the page. A negative `offset` (for example `offset: -30`) reads the last 30 lines and keeps their real line numbers. Non-UTF-8 files are refused.

## `outline`

Returns a file's structure as one line per symbol or heading: `12-48: impl Point`, indented by nesting, so you can jump straight to `read(offset, limit)` instead of reading the whole file. The first line is `<path> (<n> lines)`. Scanners cover Rust, Python, JS/TS, Go, C/C++/Java/C#, shell, Markdown and TOML, with a keyword fallback for other text; Rust comments and string bodies are skipped, so braces inside them do not count. Files over 1 MiB, binary files and non-UTF-8 files are refused. Up to 200 entries by default (`max_entries`, capped at 500) and at most 12 KiB of output, each with a visible `[truncated: ...]` notice. Signatures longer than 140 characters are cut with `…`. A file with no recognised symbols says so and points at `read`.

## `bash`

Runs `bash -c` in the session directory with your permissions. stdout and stderr are merged in arrival order. Output over 10 KiB keeps the first quarter and the last three quarters, with a `[... N bytes omitted ...]` marker between; the command runs to completion so its exit code is accurate. A non-zero exit is reported as an error result. A `timeout_secs` larger than `bash_timeout_secs` (default 300) is refused with the reason, and the command does not run. On timeout the **whole process group** is killed, and output received before the kill is returned after `[partial output]`.

A command that may outlive the deadline takes `background: true`. The call still ends at the deadline; a command still running is kept as a numbered background job instead of killed, and the result names it. `wait_for: <id>` waits for a job: a job that exits returns its output and exit code, and one still running is reported with its output so far, so a long job takes several calls. A wait is not capped by the ceiling: its budget is `timeout_secs` when given, clamped to 3600 s, and the ceiling otherwise. `stop: <id>` kills the job with its whole process group. A job runs until it exits, it is stopped, or the session ends, when `gg` kills the jobs still running. A job is killed through its process group, and only while its shell is alive: a process the command left behind after its shell exited, such as a daemon that starts its own session, is left alone. The same kill runs when `gg` itself is ended by a `SIGTERM` or a second `Ctrl-C`: kept jobs go down with the process. A `gg` killed outright (`SIGKILL`) or restarted by `--watch` can leave a job running. Esc does not stop a kept job: use `stop`. A command that re-implements a native tool (`cat`, `head`, `sed`, `grep`, `find`, `ls`, inline python touching files, or inline `perl -i` rewriting a file) gets a `[hint: ...]` line after its output pointing at the native tool; pipelines such as `cargo test | tail -20` are untouched. A `gg -p` started from `bash` is a nested run that keeps this run's tools, hooks, model and limits; see [Delegation](delegation.md).

Every `bash` command also receives `GG_JOB_LOG`, the path of the run's job log. A command that starts a detached job, such as one run with `setsid`, registers it there: a `start` record (name, pid, directory) when it starts and a `done` record (name, exit, note) when it ends, one per line, tab separated. `wait_job: <name>` waits for such a job by name: until the `done` record lands, or the pid is gone, which counts as finished with the note `exited without a done record`. A finished job reports its exit and note, then the paths of its answer, progress and session files; a non-zero or unknown exit is an error result with the last 2 KiB of the job's `NAME.err` attached. A job still running when the budget passes is reported with its progress so far, and a later `wait_job` keeps waiting. `wait_job` waits 600 s by default and up to 3600 s, so one call can wait for a job for minutes instead of polling in a loop.

Known secrets are replaced by `[redacted:NAME]` in every command's output, and `env_policy = "strip"` in the [user config](configuration.md) additionally removes secret-shaped variables from every command's environment. See [Secret hygiene](security.md#secret-hygiene).

## `edit`

Exact-match replacement. Each `old_text` must occur **exactly once**; any miss or ambiguity writes nothing, and the error tells the model which edit failed (including line-numbered nearest-match context on a miss, or match line numbers on ambiguity). An edit can set `replace_all: true` to rewrite every non-overlapping occurrence instead of requiring a unique match, and its hunk preview names the occurrence count. On a miss the error also names the first differing line, quoting the expected and actual text and flagging an indentation-only difference. All edits are applied in memory first, then written once with a compact hunk preview. Files over 512 KiB are refused. A `new_text` holding a `[redacted:NAME]` placeholder the run has produced is refused and the file is left untouched: the placeholder stands for a secret, not the value, and the error says to use `bash` for it.

## `write`

Creates or overwrites a file, creating parent directories. Paths that resolve (lexically, after `..`) outside the working directory are refused unless the call passes `force: true`. `~` is expanded before that check, so a home path such as `~/notes.md` needs `force: true` unless home sits inside the working directory. This guardrail prevents accidental writes outside the workspace but is not a sandbox (`bash` can write anywhere). Content holding a `[redacted:NAME]` placeholder the run has produced is refused before anything is written, for the same reason as `edit`.

## `grep`

Searches file contents using a regular expression (or literal text with `fixed_strings: true`). Respects `.gitignore` and skips `.git`, `target`, `node_modules`, and binary files. Results are grouped by file: `<path>:` followed by `  <line>: <text>` for matches, `  <line>- <text>` for context lines, and `  --` between separated hunks. Supports `glob` filtering, `case_insensitive`, `context` lines (up to 10), `files_only`, and optional `path` (default `.`). `files_only: true` reports `<path> (<count>)` for each matching file. Output is capped at 16 KiB with a visible notice; each matching line is cut at 250 characters; only the first 1 MiB of each file is searched; symlinks are not followed. The default result cap is 50 matching lines.

## `find`

Matches entry names (or relative paths when `pattern` contains `/`) against a `globset` glob (e.g. `*.rs`, `**/*.md`). Respects `.gitignore` and skips `.git`, `target`, and `node_modules` by default (`include_ignored: true` includes them). The walk is sorted and deterministic and includes dotfiles. Defaults to 50 results with a visible note when it stops.

## `ls`

One directory level: directories first (`name/`), then files with byte sizes, alphabetical, hidden entries included. Not recursive; use `find` to go deeper.
