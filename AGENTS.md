# ganggang (`gg`): a small agentic harness in Rust

## Before every commit

Gate: `.githooks/pre-commit` (runs `scripts/pre-commit-check.sh`: format, clippy, tests). Enable per clone: `git config core.hooksPath .githooks`; never `--no-verify`.

Pitfall: `cargo publish`, `git rebase --exec` and `scripts/improve-loop.sh` outlive the bash ceiling (`bash_timeout_secs`, 300 s): run them with `background: true` and collect with `wait_for`, or raise the ceiling in `~/.gg/config.toml` for build and release work.

Style: standard OSS Rust, `//!`/`///` docs, no `unwrap` outside tests, modules ≲300 lines. `scripts/module-sizes.py` prints each module's size in lines before its tests, with the counts over 300, 400 and 500.
