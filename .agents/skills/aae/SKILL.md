---
name: aae
description: "Run an unattended Agentic Algorithm Engineering session on gg: one falsifiable hypothesis per experiment, a live benchmark and deterministic benches, numbered patches and a report (scripts/aae-loop.sh)."
disable-model-invocation: true
---

# AAE

`scripts/aae-loop.sh` runs an unattended Agentic Algorithm Engineering (AAE)
session on gg. A supervisor owns git, the gates, the benchmark, the ledger and
the report. A fresh headless gg edits one experiment at a time under the
program in `reference/program.md`, starting from the hypotheses in
`reference/backlog.md`. Nothing is merged or pushed.

This is an on-demand procedure. gg never starts it after a session. Invoke it
explicitly.

## Steps

1. Work in a dedicated worktree, on a branch that is not `main`, with a clean
   tree.
2. Write the private heldout and marathon tasks outside the repository
   (`~/.gg/aae/private_tasks.py`): dicts with `name`, `setup(root)`, `prompt`,
   `check(answer, cwd)` and `marathon`. Never commit them.
3. Capture the baseline once:
   `scripts/aae-loop.sh --setup-only --budget 10h --endpoint chutes`. It builds
   the baseline binary, runs the suites, measures the noise band (the baseline
   against itself) and the benches, and writes `~/.gg/aae/<tag>/session.json`.
4. Run the experiments under something that outlives the terminal:
   `systemd-run --user --unit gg-aae scripts/aae-loop.sh --resume ~/.gg/aae/<tag> --email-to you`.
5. Read `~/.gg/aae/<tag>/report/report.md`.

## What decides a keep

- Behavioural: the pass rate held on the core tasks, the public heldout and
  the private heldout, and one of:
  - suite model-seconds on the path scores x0.88 or better and cheaper on 75%
    of the decisive tasks, with three or more decisive tasks; or
  - suite model-seconds on the medians x0.65 or better and cheaper on 60% of
    the decisive tasks.

  A task is decisive when its path score moved 5% or more.
- Deterministic: faster on a bench beyond max(3%, that bench's own run-to-run
  spread), no bench slower by max(5%, its spread) or more, no regression on
  the benchmark.
- Design: gates green, no regression.

## Files

- `scripts/aae/decide.py`: the score and the verdicts (`score`, `decide`, `aa`,
  `canary`).
- `scripts/aae/intake.py`: the checks on an editor's change.
- `scripts/aae/state.py`: the session file, the ledger and the experiment
  records.
- `scripts/aae/prompt.py`: the editor's prompt.
- `scripts/aae/compare.py`: the bench comparison and the closing summaries.
- `scripts/aae/report.py`: `report.md`, `trajectory.svg` and the email body.
- `scripts/test-aae-loop.py`: the tests.
