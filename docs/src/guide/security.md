# Security model

> **No permission gating.** Like pi, `gg` does not ask before tool calls. Run `gg` in a container or VM when working with untrusted code.

## The trust boundary

- The `bash` tool runs with **your user permissions**, in the session's working directory. There is no sandbox and no approval prompt, by design.
- [Hooks](hooks.md) run with the same permissions and are equally unsandboxed.
- Anything the model reads (files, `@file` attachments, command output, skills) can influence what it does next. Do not point `gg` at a repository or prompt you do not trust on a sensitive host.
- Your messages and tool output are sent to whichever provider you configured. The shipped default is the cloud-based `glm-coding-plan` preset while you hold a key for it; local and self-hosted endpoints keep them on your machine. A `base_url` you set without naming a provider never receives a provider's own key. `gg` itself has no telemetry.

## Guardrails (not sandboxes)

These reduce accidents:

- **`write` stays in the working directory** unless the call passes `force: true`. `bash` can still write anywhere, and symlinks can escape the check.
- **Project hooks need your trust.** A `.gg/hooks.toml` loads only when its directory is in `trusted_projects` (`~/.gg/config.toml`) or under one that is, so a cloned repository cannot add executable behaviour. Any other project file is left unloaded with a warning.
- **`HOME` must be absolute.** A relative or empty `HOME` is ignored for `~/.gg` and `~/.agents`, so user-level config, hooks and skills cannot silently become paths inside the current directory.
- **Prompt history is plain text.** `~/.gg/history.jsonl` keeps what you submit in the TUI (the newest 500 lines, mode `0600`), secrets pasted into a prompt included. `--no-session` does not turn it off; running without `HOME` keeps the history in memory only.
- **Resource limits.** Tool output, attachments, hook output and timeouts all have visible caps; runaway commands are killed with their whole process group.
- **A `pre_tool` hook can deny** calls you want blocked: useful workflow policy, but not a security boundary.
- **Known secrets are redacted** from what the model sees and the session records, and `write` and `edit` refuse to file a redaction placeholder in place of a value. See [Secret hygiene](#secret-hygiene).

## Secret hygiene

`gg` replaces the secrets it knows about wherever they would reach the model or the session file, and can keep them out of what child processes inherit. It is exact-match replacement of values harvested when a session starts, so it reduces accidents and is not a detector: the [limits](#honest-limits) below say what it leaves uncovered, and nothing here moves the trust boundary.

### What is redacted

With `redact_secrets = true` (the default) a session collects:

- **Your provider keys:** the active endpoint's key, every `[providers.<name>].api_key`, every key in `~/.gg/keys.toml`, every provider key variable that is set (`ZHIPU_API_KEY`, `OPENCODE_API_KEY`, `DEEPSEEK_API_KEY`, `OPENROUTER_API_KEY`) and `GG_API_KEY`, from 8 characters.
- **The ambient secrets a shell inherits:** environment variables whose uppercased name ends in `_KEY`, `_SECRET`, `_TOKEN`, `_PASSWORD`, `_PASSWD`, `_CREDENTIAL`, `_CREDENTIALS`, `_AUTH`, `_PAT` or `_APIKEY`, plus `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` and `AWS_SESSION_TOKEN` by exact name. A name ending in `_FILE`, `_PATH`, `_DIR`, `_SOCK`, `_HOME`, `_ADDR`, `_HOST`, `_PORT`, `_REGION`, `_PROFILE`, `_ENV`, `_NAME`, `_USER` or `_ID` is left alone, so `SSH_KEY_PATH` and `CARGO_HOME` stay. The password of a `scheme://user:password@host` value under a name ending in `_URL`, `_URI`, `_DSN` or `_CONNECTION_STRING` is taken on its own. The same rules run over `.env` and `.env.local` in the working directory, and the three AWS keys are read from `~/.aws/credentials`.
- **PEM private key blocks**, wherever tool output holds one: the whole block from `-----BEGIN ... PRIVATE KEY-----` to `-----END ... PRIVATE KEY-----`, whatever file or command printed it. Certificates and public keys are not touched.

An ambient value is taken only when it looks like a secret: at least 16 characters, or 8 to 15 with two kinds of character in it, and not a path (`/...` or `~/...`), a template placeholder (`changeme`, `placeholder`, `your-key-here`, `xxxxxxxx`) or a `[redacted:...]` text.

Each occurrence is replaced in every tool result, in the prompt you submit and in the error that ends a run by `[redacted:LABEL]`, where the label names the variable or provider the value came from:

```text
GITHUB_TOKEN=[redacted:GITHUB_TOKEN]
DATABASE_URL=postgres://app:[redacted:DATABASE_URL]@db.example.com/prod
-----BEGIN RSA PRIVATE KEY-----   becomes   [redacted:PRIVATE_KEY]
```

The redacted text is what the model reads, what the session file stores and what an export shows. The `Debug` output of the config types prints a key as `Some("[redacted]")` as well, so a panic message or a failing assertion cannot show one.

### The `write` and `edit` guard

A placeholder stands for a secret and is not the value. Once a session has produced one, `write` refuses content holding it and `edit` refuses any `new_text` holding it. The file is left untouched and the error tells the model to use `bash`, which reads the secret from where it is kept. A model that read `cat .env` as `DB_PASSWORD=[redacted:DB_PASSWORD]` cannot copy that line into a new file as though it were the password.

### Keeping secrets out of child processes

`env_policy` in `~/.gg/config.toml` decides what a `bash` command or a hook inherits:

- `"redact"` (default): child processes inherit the environment unchanged, and their output is redacted as above.
- `"strip"`: secret-shaped variables are removed from every `bash` command, background job and hook, so `env`, `printenv GITHUB_TOKEN` and any tool the command runs find nothing to print. `gg`'s own provider key variables (`GG_API_KEY` and every provider's `api_key_env`) stay, so a nested `gg -p` still authenticates, as does anything listed in `env_passthrough`.

`strip` is the stronger setting and the blunter one: a tool that needs a variable its name marks as a secret fails until you list the variable in `env_passthrough` (`GOOGLE_APPLICATION_CREDENTIALS` names a file and is the common case). The TUI's `!` shell is your own command and keeps the full environment under either policy.

The three settings are read from `~/.gg/config.toml` alone. A project `.gg/config.toml` cannot switch redaction off, loosen `strip` or widen `env_passthrough`.

### Keys in their own file

`~/.gg/keys.toml` holds provider keys apart from `config.toml`, so that file can be shared or committed; see [Provider keys file](configuration.md#provider-keys-file). Make it mode `0600`: one that group or others can read is used with a warning on stderr.

### Honest limits

- Only harvested values are redacted. A secret in a file no rule knows about (a JSON credentials file, a shell history, a key pasted into a source file) reaches the model as written when it `read`s the file. Treat the agent as able to read what you can.
- Redaction is exact text. A secret printed encoded, hashed, truncated, split across lines or re-assembled by a command is not matched.
- `bash` runs with your permissions under either policy. A command can copy or move a secret from where it is kept to where the model asks without printing it, and redaction cannot see that.
- A value is harvested when a session starts. A variable exported later, or a `.env` file written during the session, is not redacted until the next session.
- Prompt history (`~/.gg/history.jsonl`) is not redacted: what you submit is kept as you typed it.

## Practical advice

- Use a container or VM for untrusted repositories.
- Offer fewer tools: `gg --tools read,grep,find,ls` gives a read-only session. (omitting `bash` prevents arbitrary command execution).
- Keep API keys in environment variables or in `~/.gg/keys.toml` (mode `0600`) rather than in committed config files.
