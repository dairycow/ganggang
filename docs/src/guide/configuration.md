# Configuration and providers

## Precedence

Highest wins:

1. CLI flags: `-P`/`--provider`, `-m`/`--model`, `--tools`, `--reasoning-effort`, `--thinking-budget`, `--max-turns`, `--max-seconds`, `--session-file`
2. Environment variables
3. `.gg/config.toml` (project, relative to the directory you run `gg` in)
4. `~/.gg/config.toml` (user)
5. Built-in defaults

Merging is shallow: a higher-precedence key replaces the lower value completely. Invalid values from any source cause a startup error. Unknown keys in config files are ignored.

Three settings are read from `~/.gg/config.toml` alone and ignored in a project file: `trusted_projects`, because trust is yours to give, and `redact_secrets`, `env_policy` and `env_passthrough`, because a cloned repository must not be able to switch off or loosen secret hygiene. See [Security model](security.md#secret-hygiene).

## Config file

```toml
# ~/.gg/config.toml
# provider = "glm-coding-plan"    # names it outright: no ranking, and its key is required
max_tokens = 16384
# context_window = 131072   # auto-probed on a local /health when unset
# reasoning_effort = "high"         # empty string clears it
# reasoning_budget_tokens = 8192    # 0 disables
bash_timeout_secs = 300
nested_bash_timeout_secs = 600
max_retries = 5
request_timeout_secs = 600
tools = ["read", "bash", "edit", "write", "grep", "find", "ls", "outline"]

[providers.deepseek]
model = "deepseek-flash"
# api_key = "…"  # or export DEEPSEEK_API_KEY
```

Top-level keys: `provider`, `model`, `base_url`, `api`, `auth`, `max_tokens`, `api_key`, `context_window`, `replay_reasoning`, `reasoning_effort`, `reasoning_budget_tokens`, `compact_threshold_tokens`, `max_turns`, `max_seconds`, `bash_timeout_secs`, `nested_bash_timeout_secs`, `max_retries`, `request_timeout_secs`, `tools`, `redact_secrets`, `env_policy`, `env_passthrough`. The flat provider-level keys only apply when they belong to the active provider; `max_retries` and `request_timeout_secs` are top-level only.

- `api` is `"open-ai-completions"` (default) or `"anthropic-messages"` (note the spelling: the `openai-completions` shown by `--list-models` is display text, not the config value).
- `auth` is `"auto"` (Bearer for OpenAI, `x-api-key` for Anthropic), `"bearer"`, or `"x-api-key"`.
- `replay_reasoning` controls whether earlier thinking is sent back to the model: `"never"` (`false`), `"turn"` (only assistant turns since the last user message), or `"all"` (`true`).
- `compact_threshold_tokens` caps when auto-compaction triggers (for example `65536` on a local server with a fixed KV cache; `0` disables).
- `max_turns` caps turns per run (`0` disables); `gg` nudges the model to wrap up at 80% of the budget.
- `max_seconds` caps the wall-clock time of one run, in seconds (`0` disables). At 80% of the budget `gg` nudges the model to wrap up. Once the budget is spent, the next request tells the model to answer without tools and the run ends with that answer. A budget of under 5 s has no nudge. See [Run budgets](modes.md#run-budgets).
- `bash_timeout_secs` is the ceiling for one `bash` call, in seconds (minimum `1`); a `timeout_secs` larger than it is refused with the reason, and the command does not run. A [nested run](delegation.md) started from `bash` lives inside that call, so the call's `timeout_secs` still bounds the nested run as a whole; `background: true` keeps the run as a [background job](tools.md#bash) past the ceiling.
- `nested_bash_timeout_secs` is the ceiling for one `bash` call inside a [nested run](delegation.md), in seconds (minimum `1`). Nobody watches a nested run, so its own commands get this ceiling (default `600`) instead of `bash_timeout_secs`.
- `max_retries` sets the number of extra attempts for transient LLM failures (HTTP 408, 429, 5xx, timeouts, and dropped connections). Backoff starts at 1000 ms with jitter and doubles with each retry, up to 30 s; a `Retry-After` header overrides the backoff (also capped at 30 s). A stream that fails before its first output, such as a connection that drops or a body that ends empty, is retried on the same budget. Once any text has streamed, a cut answer is [continued](modes.md#truncated-responses) rather than retried, so nothing is shown twice. Set to `0` to disable retries. Other 4xx responses fail immediately. When every attempt fails, the run ends and the error is [recorded in the session](sessions-compaction.md#failed-runs).
- `request_timeout_secs` sets the total timeout in seconds for a complete LLM request and response stream (minimum `1`). Responses exceeding this limit are cut off and partial text is kept (see [Output modes and export](modes.md#print-mode)).
- `tools` is the allowlist of tools offered to the model (also `--tools read,grep`). Unknown names are an error. See [Tools](tools.md).
- `trusted_projects` lists the directories whose project hooks files (`.gg/hooks.toml`) may load; read from `~/.gg/config.toml` only, each entry an absolute path or starting with `~/`. See [Project hooks](hooks.md#project-hooks).
- `redact_secrets` (default `true`) replaces the secrets `gg` knows about in every tool result, in the prompt and in the error that ends a run: your provider keys, secret-shaped environment variables, the password of a connection-string URL, the project's `.env` and `.env.local`, `~/.aws/credentials`, and PEM private key blocks. Read from `~/.gg/config.toml` only. See [Secret hygiene](security.md#secret-hygiene).
- `env_policy` is `"redact"` (default: `bash` commands and hooks inherit the environment unchanged, and their output is redacted) or `"strip"` (secret-shaped variables are removed from every `bash` command, background job and hook, apart from `gg`'s own provider key variables and `env_passthrough`). Read from `~/.gg/config.toml` only.
- `env_passthrough` lists variable names `env_policy = "strip"` keeps in child processes, for a tool that needs one its name marks as a secret (`GOOGLE_APPLICATION_CREDENTIALS` names a file). Read from `~/.gg/config.toml` only.
- `context_window` should match the server's real window: compaction and the footer's context percentage use it. When unset on a loopback URL, `gg` probes `/health` at startup for `max_context` (and `kv_resident` when `compact_threshold_tokens` is unset), adopting the model the server reports, and falls back to `/v1/models` when needed. `-m`, `GG_MODEL` and an explicit config model override the adopted one. See [Sessions and compaction](sessions-compaction.md).

## Provider keys file

`~/.gg/keys.toml` keeps provider keys out of `config.toml`, so that file can be shared or committed without them. A flat table, one string per provider:

```toml
# ~/.gg/keys.toml
glm-coding-plan = "sk-..."
deepseek = "sk-..."
```

Names are provider names, canonicalised as everywhere else (`zai-coding-plan` is `glm-coding-plan`). A key fills a provider neither `config.toml` file gave one: a key in `config.toml` wins over it, and once it has filled a provider, that provider's own variable (`DEEPSEEK_API_KEY`) has nothing left to add. `GG_API_KEY` still overrides the active endpoint's key. A key for an unknown provider is ignored. A value that is not a string, or invalid TOML, is a startup error naming the file.

Create the file as mode `0600` (`install -m 600 /dev/null ~/.gg/keys.toml`). One that group or others can read is still used, with a warning on stderr asking you to run `chmod 600 ~/.gg/keys.toml`.

## Providers

When nothing names a provider (no `provider` key, `-P`, `GG_PROVIDER`, or a `provider/model` prefix in `-m` or `GG_MODEL`), `gg` takes the first ranked default you hold a key for. The shipped order is `glm-coding-plan` alone, with `glm-5.3-flash` while you hold `ZHIPU_API_KEY`, `GG_API_KEY`, or an `api_key` in this file (at the top or under `[providers.glm-coding-plan]`). The shipped local preset is not a ranked default: name it with `-P`, `GG_PROVIDER`, or a `provider` key. A bare `model` key, a bare `-m` id or a bare `GG_MODEL` names no provider: it applies to whichever provider is active, with the flat keys set for it. If the ranked provider has no key, `gg` reports the variable to set; `gg --list-models` shows the alternatives:

```text
gg: provider 'glm-coding-plan' requires an API key (set [providers.glm-coding-plan].api_key in ~/.gg/config.toml, or export ZHIPU_API_KEY / GG_API_KEY); name another provider with -P, or see gg --list-models
```

Naming the provider (`provider = "glm-coding-plan"` or `-P glm-coding-plan`) turns the ranking off: `gg` uses what you named, and reports the missing key if there is none.

A `base_url` key, or `GG_BASE_URL`, is for a server of your own. With no provider named, no key of a provider's own is sent to that address: `gg` takes the first ranked default that neither needs nor holds a key, sends whatever key you gave outright (`GG_API_KEY` or a top-level `api_key`), and the notice says so when that passes one over. To send a provider's own key there, name the provider in the same file, or set the address with `GG_BASE_URL` and use `-P`. If no default can run without a key of its own, `gg` refuses to start.

The ranked list is generated into [Providers and models](../reference/providers-and-models.md).

Built-in providers: `glm-coding-plan` (alias `zai-coding-plan`), `strata` (local, opt-in), `opencode-go` (routes OpenAI Completions and Anthropic Messages per model), `deepseek`, and `openrouter` (OpenAI Completions). Their models, endpoints and limits are in [Providers and models](../reference/providers-and-models.md); `gg --list-models` probes `GET /v1/models` on any loopback OpenAI-compatible provider (such as `llama-server --models-preset`) to show live models, `loaded`/`unloaded` status, and context windows alongside cloud providers and key status; the TUI's `/model` list is refreshed by the same probe in the background.

Patch a built-in or define your own under `[providers.<name>]`. A custom provider must set `base_url` and `model`:

```toml
# ~/.gg/config.toml
provider = "local-vllm"

[providers.local-vllm]
base_url = "http://localhost:8000/v1"
model = "my-model"
api = "open-ai-completions"
api_key_env = "VLLM_API_KEY"
max_tokens = 8192
context_window = 65536
models = ["my-model", { id = "my-long-model", context_window = 262144 }]

[providers.opencode-go]
# override only what you need on a built-in
model = "deepseek-v4-pro"
```

Provider keys: `base_url`, `api`, `auth`, `api_key`, `api_key_env`, `model`, `max_tokens`, `context_window`, `replay_reasoning`, `reasoning_effort`, `reasoning_budget_tokens`, `thinking_off`, `forced_thinking`, `compact_threshold_tokens`, `models`, and `disabled`. Each `models` entry is a bare id or a table with `id` plus optional `api`, `base_url`, `max_tokens`, `context_window`, `replay_reasoning`, `reasoning_effort`, `reasoning_budget_tokens`, `thinking_off`, `forced_thinking`, `compact_threshold_tokens`. A provider with `api_key_env` and no key set refuses to start, naming the variable to export.

- `thinking_off` is the `thinking.type` value sent with a request that asks for no reasoning, beside `reasoning_effort: "none"` (for example `"disabled"`). Set it on a provider that reads this switch. No shipped preset sets it: z.ai's Coding Plan endpoint accepts the object for `glm-5.4` and keeps reasoning. See [Truncated responses](modes.md#truncated-responses).
- `forced_thinking` marks a model that cannot switch its thinking off (z.ai documents this for `glm-5.3` and `glm-5.3-flash`): when a turn spends the whole `max_tokens` on reasoning, `gg` stops the run at once instead of retrying, because the retry can only repeat the cut. No shipped preset sets it, so the no-reasoning retry runs by default, and the key is there for a model that needs it. See [Truncated responses](modes.md#truncated-responses).

### Removing a built-in provider

Built-in providers are defined as data using the fields above. Override individual fields or disable a preset with `disabled = true`:

```toml
# ~/.gg/config.toml
[providers.opencode-go]
disabled = true
```

A disabled provider is removed from `/model`, `--list-models`, `-P`, and `-m`. Selecting it with `-P` or `provider/model` returns an error. Disabling is final across config layers: a project `.gg/config.toml` cannot re-enable or patch a disabled provider. Disabling an unknown provider name is ignored, and disabling the currently selected provider causes a startup error.

Choose at the command line with `-P deepseek`, `-m deepseek-flash`, or `-m opencode-go/claude-haiku-5-5` (`provider/model`). Naming conflicting providers in `-P` and `-m` is an error.

Only the first segment names the provider. An OpenRouter model id has a vendor prefix of its own, so its spec has two slashes: `-m openrouter/upstage/solar-mini-4-5` selects `upstage/solar-mini-4-5`. Any other OpenRouter model can be named the same way. A vendor that is also a provider name (`deepseek`) needs the full spec: `-P openrouter -m deepseek/deepseek-v4.1-flash` reads `deepseek` as the provider and reports a conflict. A model the preset does not list takes the provider's `context_window` (131072), so give it a `models` entry with its real window. The `openrouter` provider sends OpenRouter its attribution headers on every call (the site `https://ganggang.io` and the name `ganggang`), so the app shows up in OpenRouter's app page and rankings. Both can be overridden for a private deployment with `GG_OPENROUTER_REFERER` and `GG_OPENROUTER_TITLE`; see [Environment variables](#environment-variables).

```toml
# ~/.gg/config.toml
[providers.openrouter]
models = [
  { id = "upstage/solar-mini-4-5", context_window = 524288 },
  { id = "anthropic/claude-haiku-4.5", context_window = 200000 },
]
```

## Environment variables

| Variable | Effect |
|---|---|
| `GG_PROVIDER` | Active provider |
| `GG_MODEL` | Model id or `provider/model` |
| `GG_BASE_URL` | Override the endpoint base URL |
| `GG_API_KEY` | API key, overriding every other key source |
| `GG_BASH_TIMEOUT` | Maximum seconds for one bash call |
| `GG_NESTED_BASH_TIMEOUT` | Maximum seconds for one bash call inside a nested run |
| `GG_MAX_TURNS` | Maximum turns per run (`0` disables) |
| `GG_MAX_SECONDS` | Maximum wall-clock seconds per run (`0` disables) |
| `GG_MAX_RETRIES` | Extra attempts per transient LLM failure (`0` disables) |
| `GG_REQUEST_TIMEOUT` | Whole-request timeout in seconds, stream included |
| `GG_DEBUG_PROMPT` | Set to `1` to dump the assembled system prompt to stderr |
| `GG_JOB_LOG` | Path of the job log the `bash` tool hands every command, where the command registers a detached job for `wait_job`. Set on every command; not one of the nest variables below |
| `GG_NEST_DEPTH` | Marks a nested run: how many runs sit above it. A headless boot that finds it clamps to its parent; any value other than `1` is an error |
| `GG_PARENT_SESSION` | The parent run's session id, recorded in the nested run's session header |
| `GG_PARENT_MODEL` | The parent run's current model, the nested run's default |
| `GG_TOOL_CAP` | The parent run's tool allowlist, the most a nested run may have |
| `GG_MAX_TURNS_CAP` | The parent run's `max_turns`, the most a nested run may take |
| `GG_MAX_SECONDS_CAP` | The parent run's `max_seconds`, the most a nested run may take |
| `GG_NO_HOOKS` | `1` when the parent run's hooks are off, so the nested run's are too |
| `ZHIPU_API_KEY` | Key for `glm-coding-plan` |
| `OPENCODE_API_KEY` | Key for `opencode-go` |
| `DEEPSEEK_API_KEY` | Key for `deepseek` |
| `OPENROUTER_API_KEY` | Key for `openrouter` |
| `GG_OPENROUTER_REFERER` | Site name the `openrouter` provider sends as its OpenRouter attribution header; defaults to `https://ganggang.io` |
| `GG_OPENROUTER_TITLE` | App name the `openrouter` provider sends as its OpenRouter attribution header; defaults to `ganggang` |
| `HOME` | Locates `~/.gg` and `~/.agents`; must be an absolute path |
| `VISUAL`, `EDITOR` | External editor for `Ctrl+G` (`nano` otherwise) |

Model-scoped settings (`max_tokens`, `context_window`, `replay_reasoning`, `reasoning_effort`, `reasoning_budget_tokens`, `thinking_off`, `forced_thinking`, `compact_threshold_tokens`) are configured per provider or per model in `config.toml`. Use `--reasoning-effort`, `--thinking-budget`, and `/think` for one-off overrides.

The `bash` tool sets `GG_NEST_DEPTH` and the five variables after it in every command it runs. They describe the run for a `gg -p` the command starts: see [What a nested run inherits](delegation.md#what-a-nested-run-inherits).

`gg` also reads `TMUX` to ask the terminal for extended keys.

## Files `gg` reads

| Path | Purpose |
|---|---|
| `~/.gg/config.toml`, `.gg/config.toml` | Configuration |
| `~/.gg/keys.toml` | [Provider keys file](#provider-keys-file); mode `0600` recommended |
| `~/.gg/hooks.toml`, `.gg/hooks.toml` | [Hooks](hooks.md); a project file loads only in a trusted project |
| `~/.gg/AGENTS.md`, `AGENTS.md` | [Context files](context-and-skills.md#agentsmd) |
| `~/.agents/skills/`, `.agents/skills/` | [Skills](context-and-skills.md#skills) |
| `~/.gg/sessions/` | [Sessions](sessions-compaction.md), mode `0600` |
| `~/.gg/history.jsonl` | [Prompt history](tui.md#prompt-history); written by the TUI, mode `0600` |
