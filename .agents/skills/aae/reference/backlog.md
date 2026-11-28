# Backlog: gg speed

Seeded from the gg sessions on this machine at the start of the session (167
sessions, 4,973 tool turns) and from the eval baseline. Each item states the
evidence and a prediction to beat. Take an item, adapt it, or propose a better
one. You may not edit this file: the supervisor keeps the session's copy and
ticks off what a kept experiment closes.

## Behavioural

- [ ] **B1 Background jobs.** Evidence: 578 bash calls were the model starting
  a job itself and then sleeping 25 to 30 seconds against the bash timeout to
  poll it: about 260 minutes, 78% of all bash time. Prediction: a way to start
  a job, wait for it and read its output removes the polling turns. Task S1
  goes from three or more turns to one or two, and its wall time drops by
  about half. Smallest first, in one experiment: an optional parameter on
  `bash` that starts the command detached and answers with a job id and its
  output file, and one that waits for a job id and answers with its output.
  Anything more is a later experiment.
- [ ] **B2 Richer tool results that pre-empt the next call.** Evidence: 48% of
  reads are followed by another read and 42% of reads re-read a path already
  seen; one request has a fixed cost of about `a` seconds on the benchmark
  model. Prediction: an edit result that shows the edited lines in context, or
  a grep that returns a little context by default, cuts turns by 10 to 20% on
  the multi-step tasks (S3, S4, T7, T9).
- [ ] **B3 Batching pressure.** Evidence: 77% of tool turns carry a single call
  and only 8.7% contain a run the dispatcher can run concurrently, although
  the prompt already asks for batching. Prediction: a short, cache-preserving
  notice when several single-read turns go by (like the wrap-up notice) raises
  calls per turn on S2 and the read-heavy tasks. Likely below the noise band
  alone: bundle it with B4.
- [ ] **B4 No narration between tool calls.** Evidence: 17% of tool turns
  carry visible text beside the calls, about 161 characters each, all decoded
  tokens. Prediction: asking for silence between calls saves about 40 tokens on
  those turns. Small alone, so bundle it.
- [ ] **B5 Adaptive reasoning effort.** Evidence: 16% of decoded tokens on the
  benchmark model are thinking (46 to 59% on other providers in these
  sessions), and routine tool turns think as much as hard ones. Prediction: a
  lower reasoning effort on routine continuation turns, with the full effort
  on the first turn, after an error and on the final answer, cuts generated
  tokens per tool turn by 20 to 30% without losing a pass.
- [ ] **B6 Fewer redundant reads.** Evidence: 42% of reads repeat a path.
  Prediction: when a read would return lines already in the request, unchanged
  since they were last sent, the result says so instead of sending them again.
- [ ] **B7 Tool errors that fix themselves.** Evidence: edit failures ("old_text
  not found", "found 2 times") cost a full round trip each in the sessions.
  Prediction: an edit that fails on whitespace or uniqueness returns the
  nearest matches, so the retry lands in one turn.

- [ ] **B8 A turn that spent its whole budget on thinking must not end the
  run.** Evidence: in four of six unattended editor runs tonight one response
  hit `max_tokens` with nothing but reasoning, and gg stopped the run
  ("stopping instead of continuing"), losing the work in progress. Prediction:
  asking again until an answer arrives, or continuing with a short
  instruction, turns those dead ends into finished runs; a scripted stream
  pins it in unit tests.

## Deterministic

- [ ] **D1 Parallel dispatch beyond contiguous runs.** Evidence: read-only
  calls separated by a mutating call run one after another today; 1.4% of tool
  turns have that shape. Prediction: running the read-only prefix of a batch
  concurrently lowers the `dispatch_mixed` bench, with no behavioural change.
- [ ] **D2 Early dispatch on streamed arguments.** Evidence: a tool call's
  arguments are complete before the stream ends, yet dispatch waits for the
  whole response. Prediction: starting a read-only call when its arguments are
  complete overlaps its run with the remaining generation. It needs a bench
  with a scripted stream; it does not show on model-seconds.
- [ ] **D3 Request building at long context.** Evidence: the wire messages are
  rebuilt and serialised every turn; a 600k-token session is about 2.4 MB of
  text per request, and harness overhead is at most about 2% of request time.
  Prediction: small but exact. `wire_build` and `request_serialize` are the
  benches.
- [ ] **D4 Tool latency.** Evidence: the `tool_*` benches give p50 and p95 for
  read, grep, find, ls and outline on this repository. Prediction: whatever the
  profile shows, within the output contracts.
- [ ] **D5 Why the walks are slower in a worktree.** Evidence: the
  `tool_grep_p50` and `tool_find_p50` benches measured about twice the latency
  inside a linked git worktree as in a plain copy of the tree (196 against 98
  microseconds for grep, 270 against 160 for find). The cause is not known;
  the walks already set `require_git(false)`. Prediction: instrumenting what
  the walk visits (which directories, which ignore sources apply) finds
  work that a plain tree does not do, and removing it brings the two within
  10% with identical results.

## Design

- [ ] **P1 Files over 300 non-test lines** among those the session touches:
  split along an existing seam, performance-neutral.
- [ ] **P2 Dead code and `#[allow(dead_code)]` shims** left behind by earlier
  work.
- [ ] **P3 Naming and module fit** of whatever the kept experiments added,
  judged by the design review.
