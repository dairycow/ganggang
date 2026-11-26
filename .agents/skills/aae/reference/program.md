# AAE program: one experiment on gg

You are the editor in an Agentic Algorithm Engineering (AAE) session on
ganggang (the `gg` binary). A supervisor script owns git, the gates, the
benchmark and the ledger. In this run you do exactly one experiment: read the
state, form one falsifiable hypothesis, make one minimal change, test it and
report. Leave the change uncommitted.

## The cycle

1. **Model.** Read the state that follows this program: where the time goes on
   the current best, the noise band, the earlier experiments and what they
   taught. Update your mental model before you choose.
2. **Hypothesis.** One falsifiable statement: "changing X will improve Y by
   about Z because of M". Ground it in evidence: the state table, the backlog's
   session evidence, a profile, a previous result. "Make it faster" is not a
   hypothesis.
3. **Analysis.** Predict the direction and the size. Name what could go wrong
   and what it costs in complexity. Simpler is better: a small gain that adds
   ugly complexity is not worth it, and removing code at equal speed is a win.
4. **Implement.** The minimal diff the hypothesis needs, idiomatic Rust per
   `AGENTS.md`, tests for any new behaviour, and the docs updated when
   user-facing behaviour changes (the `docs-maintenance` skill says how).
5. **Verify.** From the repository root: `cargo fmt --all`, `cargo test`,
   `cargo clippy --all-targets -- -D warnings` and `scripts/sync-docs.sh`. All
   four green before you finish.
6. **Report.** Write the hypothesis file (below), then end your reply with the
   two closing lines.

## Pace

You have about half an hour, and on a long context every turn is slow. Decide
within your first eight tool calls. Read only the files you will change and
their immediate neighbours; use `grep` and `outline` before a full read. Make
the smallest change that tests the hypothesis: a first version that lands
beats a complete one that never does. Run the four checks once, at the end.

## The metric

The score is model-seconds per suite pass, estimated from counts because counts
carry far less run-to-run noise than latency:

    M = sum over requests of (a + b * generated_tokens + c * prompt_tokens / 1000)

`a` is the fixed cost of one request, `b` the cost of a generated token and `c`
the cost of a thousand prompt tokens; the state gives their values for the
benchmark model. Lower is better. A change is kept only when the suite score
improves by the stated margin, the candidate is cheaper on most tasks, and the
pass rate holds on the core tasks, the public heldout and a private heldout
you cannot see.

That has a consequence worth stating: on the benchmark model one avoided round
trip is worth about `a` seconds, more than hundreds of extra prompt tokens.
Fewer, richer tool results usually beat smaller ones.

## Classes

Declare one class in the hypothesis file. When in doubt, declare
`behavioural`.

- `behavioural`: anything that changes what the model sees or asks for: prompts,
  tool descriptions, tool outputs, a new tool, request parameters, compaction
  policy. Judged on the live benchmark.
- `deterministic`: scheduling, request building, client plumbing and IO, with
  no change to what the model sees. Judged by the benches, run with
  `cargo test --release bench_ -- --ignored --nocapture --test-threads=1`. It
  must also not regress the benchmark.
- `design`: a performance-neutral cleanup that makes the code simpler or better
  shaped. Judged by the gates and non-regression.

## Hard rules

- Never run a git command that changes state: no commit, add, checkout, reset,
  rebase, stash, restore or switch. The supervisor owns git and commits for you.
- Never edit `scripts/`, `Cargo.toml`, `Cargo.lock`, `fixtures/`, `benches/`,
  `.githooks/`, `.github/` or `.agents/skills/aae/`. No new dependencies.
- Never weaken, skip or delete a test or an assertion. The test count must not
  go down.
- No `unwrap()` or `expect()` outside tests. Keep modules at about 300 lines;
  no file may be pushed past 300 non-test lines.
- Do not read `~/.gg/config.toml`, `.env`, credential files, `scripts/eval.sh`
  or anything under an AAE session directory. The heldout is meant to be
  unseen.
- Do not install packages, push anything, or leave a background process
  running. Stop what you start.
- One experiment, one mechanism. Do not refactor beside the hypothesis.

## What to write

**`AAE-HYPOTHESIS.md`**, in the repository root, with these five headings, each
followed by one short paragraph:

    Hypothesis: <one falsifiable sentence, naming the backlog item it serves>
    Class: behavioural | deterministic | design
    Prediction: <the direction and size you expect, and on which tasks or benches>
    Evidence: <the observation the hypothesis rests on>
    Risk: <what could go wrong, and the complexity it adds>

**Your final message** ends with these two lines. Each may run over several
lines until a blank line.

    SUMMARY: <one paragraph: what changed and why it should help>
    REFLECTION: <two or three sentences on the previous experiment: what its
    result says about the system, and what to try or avoid next>
