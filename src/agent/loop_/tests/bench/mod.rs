//! Model-free benches for the harness mechanics: building the wire
//! messages, serialising the request, the compaction cut, dispatching a
//! tool batch, and the latency of the real tools.
//!
//! `ganggang` is a binary crate with no library target, so a `[[bench]]`
//! could not import its modules. The benches live under the loop's
//! `tests` module instead, where they reach its private helpers, and the
//! release test build gives release-speed numbers. Each is `#[ignore]`,
//! so the normal gate never runs it. `scripts/bench.sh` runs them all and
//! aggregates the lines; by hand:
//!
//! ```sh
//! cargo test --release bench_ -- --ignored --nocapture --test-threads=1
//! ```
//!
//! Each result is one line, `BENCH {...}`: compact JSON with `bench`,
//! `unit` (`ms` or `us`), `value` and a short `note`. Fixtures come from
//! a seeded LCG, so the inputs are identical on every run and machine.
//! The async benches run on the multi-thread runtime, as `gg` does, with
//! four worker threads so the scheduler is the same on every machine.
//! [`session`] builds the synthetic session the request benches share,
//! [`dispatch`] holds the sleeping tools behind the makespan benches,
//! and [`tools`] what the latency bench calls.

mod dispatch;
mod session;
mod tools;

use std::collections::HashMap;
use std::hint::black_box;
use std::time::{Duration, Instant};

use serde_json::Value;

use crate::agent::compaction;
use crate::agent::session::{Entry, ReplayReasoning, ToolCall, to_wire_with_notices};
use crate::llm::types::{ChatMessage, ChatRequest};
use dispatch::{EDIT, GREP, READ, makespan};
use session::{synthetic_session, text_bytes};

// --------------------------------------------------------------- sampling

/// A bench samples until its measured iterations add up to this, so the
/// median rests on many samples however quick one iteration is.
const MIN_TOTAL: Duration = Duration::from_millis(300);
/// The fewest measured iterations of a quick bench.
const MIN_ITERS: usize = 10;
/// The most, in case a change ever makes an iteration trivially cheap.
const MAX_ITERS: usize = 100_000;
/// Unmeasured iterations first, so warm caches, the allocator and the
/// blocking pool grow outside the samples.
const WARM_UP: usize = 3;
/// The request's completion room in every bench request.
const MAX_TOKENS: u32 = 8_192;
/// The context window the benches assume: the loop tests' default.
const CONTEXT_WINDOW: u32 = 131_072;

/// The measured iterations of one bench, with their running total.
#[derive(Default)]
struct Samples {
    times: Vec<Duration>,
    total: Duration,
}

impl Samples {
    fn push(&mut self, time: Duration) {
        self.total += time;
        self.times.push(time);
    }

    /// Enough once the [`MIN_TOTAL`] budget is spent and `min_iters`
    /// taken, or [`MAX_ITERS`] reached.
    fn is_done(&self, min_iters: usize) -> bool {
        let count = self.times.len();
        count >= MAX_ITERS || (count >= min_iters && self.total >= MIN_TOTAL)
    }
}

/// Sort `times` in place and return their median.
fn sorted_median(times: &mut [Duration]) -> Duration {
    times.sort_unstable();
    let mid = times.len() / 2;
    match times.len() % 2 {
        1 => times[mid],
        // An even count: the mean of the two middle times.
        _ => (times[mid - 1] + times[mid]) / 2,
    }
}

/// The nearest-rank 95th percentile of sorted times.
fn p95(sorted: &[Duration]) -> Duration {
    sorted[(sorted.len() * 95).div_ceil(100) - 1]
}

/// Times of `step`, one per iteration after the unmeasured warm-up.
/// `step` returns a size, which is kept observable so the work cannot be
/// optimised away.
fn sample(mut step: impl FnMut() -> usize) -> Samples {
    for _ in 0..WARM_UP {
        black_box(step());
    }
    let mut samples = Samples::default();
    while !samples.is_done(MIN_ITERS) {
        let start = Instant::now();
        black_box(step());
        samples.push(start.elapsed());
    }
    samples
}

// ------------------------------------------------------------------ output

/// One bench result as a single line. The field order is the line's key
/// order; `scripts/bench.sh` collects every `BENCH ` line.
#[derive(serde::Serialize)]
struct Line<'a> {
    bench: &'a str,
    unit: &'a str,
    value: f64,
    note: &'a str,
}

fn emit(bench: &str, unit: &str, value: f64, note: &str) {
    let line = serde_json::to_string(&Line {
        bench,
        unit,
        // Three decimals: a microsecond at `ms`, a nanosecond at `us`.
        value: (value * 1_000.0).round() / 1_000.0,
        note,
    })
    .unwrap_or_default();
    println!("BENCH {line}");
}

fn millis(duration: Duration) -> f64 {
    duration.as_secs_f64() * 1_000.0
}

fn micros(duration: Duration) -> f64 {
    duration.as_secs_f64() * 1_000_000.0
}

// -------------------------------------------------------------- one call

/// A well-formed call: its arguments are valid JSON, so dispatch runs it.
fn call(id: impl Into<String>, name: &str, args: Value) -> ToolCall {
    ToolCall {
        id: id.into(),
        name: name.into(),
        args,
        args_error: None,
    }
}

// ---------------------------------------------------------- wire and JSON

/// The replay view the loop builds for `entries` under the default
/// settings: no reasoning replay, no notices.
fn wire_of(entries: &[Entry]) -> Vec<ChatMessage> {
    to_wire_with_notices(entries, ReplayReasoning::Never, &HashMap::new())
}

#[test]
#[ignore]
fn bench_wire_build() {
    let entries = synthetic_session();
    let mut samples = sample(|| wire_of(&entries).len());
    let note = format!(
        "to_wire_with_notices over {} entries holding {:.2} MB of text",
        entries.len(),
        text_bytes(&entries) as f64 / 1_000_000.0
    );
    let value = millis(sorted_median(&mut samples.times));
    emit("wire_build", "ms", value, &note);
}

#[test]
#[ignore]
fn bench_request_serialize() {
    let entries = synthetic_session();
    let messages = wire_of(&entries);
    let declarations = tools::default_tools().declarations();
    let request = ChatRequest {
        model: "bench-model",
        messages: &messages,
        max_tokens: MAX_TOKENS,
        tools: &declarations,
        stream: None,
        stream_options: None,
        reasoning_effort: None,
        reasoning_budget_tokens: None,
        thinking: None,
    };
    let mut samples = sample(|| {
        serde_json::to_string(&request)
            .map(|body| body.len())
            .unwrap()
    });
    let note = format!(
        "ChatRequest over {} wire messages and {} tool declarations",
        messages.len(),
        declarations.len()
    );
    let value = millis(sorted_median(&mut samples.times));
    emit("request_serialize", "ms", value, &note);
}

// -------------------------------------------------------------- compaction

#[test]
#[ignore]
fn bench_compaction_cut() {
    let entries = synthetic_session();
    let keep = compaction::effective_keep_recent(CONTEXT_WINDOW, None, MAX_TOKENS);
    let mut samples = sample(|| {
        black_box(compaction::cut_point_with_budget(
            &entries,
            ReplayReasoning::Never,
            keep,
        ));
        compaction::context_tokens_of(&entries).unwrap_or_default() as usize
    });
    let note = format!(
        "cut_point_with_budget at a {keep}-token budget plus context_tokens_of, {} entries",
        entries.len()
    );
    let value = micros(sorted_median(&mut samples.times));
    emit("compaction_cut", "us", value, &note);
}

// ----------------------------------------------------------------- dispatch

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore]
async fn bench_dispatch_8ro() {
    let value = makespan(&[READ; 8]).await;
    let note = "wall time of a batch of 8 read-only calls, 40 ms each";
    emit("dispatch_8ro", "ms", value, note);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore]
async fn bench_dispatch_2ro() {
    let value = makespan(&[READ; 2]).await;
    let note = "wall time of a batch of 2 read-only calls, 40 ms each";
    emit("dispatch_2ro", "ms", value, note);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore]
async fn bench_dispatch_mixed() {
    let pattern = [READ, READ, EDIT, READ, GREP];
    let value = makespan(&pattern).await;
    let note = "wall time of read, read, mutating, read, read-like: five calls of 40 ms";
    emit("dispatch_mixed", "ms", value, note);
}

// ------------------------------------------------------------- tool latency

/// Each real tool against this repository's own tree. Of
/// [`tools::TOOL_CALLS`] calls the p95 is the second-slowest, a coarse
/// tail estimate; the median is the stable one.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore]
async fn bench_tool_latency() {
    let registry = tools::default_tools();
    for (name, args) in tools::cases() {
        let invocation = call("call_bench", name, args);
        let (median, tail, output) = tools::latency(&registry, &invocation).await;
        let what = format!(
            "{name} {} from the repository root: {} calls, {output} B returned",
            invocation.args,
            tools::TOOL_CALLS
        );
        emit(
            &format!("tool_{name}_p50"),
            "us",
            micros(median),
            &format!("{what}, median"),
        );
        emit(
            &format!("tool_{name}_p95"),
            "us",
            micros(tail),
            &format!("{what}, p95"),
        );
    }
}
