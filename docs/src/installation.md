# Installation

## From crates.io

```sh
cargo install ganggang    # installs the `gg` binary
```

## From the latest `main`

The published crate can lag behind `main`. For the newest features:

```sh
cargo install --git https://github.com/dairycow/ganggang
```

## From source

```sh
git clone https://github.com/dairycow/ganggang
cd ganggang
cargo build --release
./target/release/gg
```

`gg` targets Unix-like systems: it uses `bash`, process groups, and `kill`.

## Choose a provider

`gg` has no required backend. It ships presets and accepts any endpoint that speaks OpenAI Chat Completions or Anthropic Messages. Pick one with `-P`, `GG_PROVIDER`, or a `provider` key in `~/.gg/config.toml`.

### Shipped default: glm-coding-plan

With `ZHIPU_API_KEY` set, `gg` starts on the `glm-coding-plan` preset with the `glm-5.3-flash` model. Export the key and go:

```sh
export ZHIPU_API_KEY=...         # Z.ai coding plan
gg --list-models                 # what is available, and which keys are set
```

Other cloud providers: export the key and select the provider.

```sh
export DEEPSEEK_API_KEY=...      # deepseek
export OPENCODE_API_KEY=...      # opencode-go
export OPENROUTER_API_KEY=...    # openrouter

gg -P deepseek
```

`gg --list-models` marks the active model with `*` and shows `ok`, `no key`, or `keyless` for each row. The full table is in [Providers & Models](reference/providers-and-models.md).

### A local or self-hosted server

Point `gg` at any OpenAI-compatible server under `[providers.<name>]`:

```toml
# ~/.gg/config.toml
provider = "local"

[providers.local]
base_url = "http://127.0.0.1:8080/v1"
model = "my-model"
```

On a loopback endpoint, `gg` reads `context_window` and the loaded model from `/health` when it has one, falling back to `/v1/models`, unless `-m`, `GG_MODEL` or the config names them explicitly. `gg --list-models` also shows the models a loopback OpenAI-compatible server reports, with their status, and the TUI's `/model` list refreshes from the same probe in the background.

The shipped `strata` preset points at `http://127.0.0.1:8080/v1`. It is opt-in: select it with `gg -P strata`. See [Configuration](guide/configuration.md).
