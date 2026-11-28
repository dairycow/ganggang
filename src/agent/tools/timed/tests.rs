//! Tests for timed dispatch: only a call whose `execute` ran reports a
//! duration, and a parallel batch pairs each result with its own call's
//! time, in call order.

use std::sync::Arc;
use std::sync::atomic::AtomicBool;
use std::time::Duration;

use serde_json::{Value, json};

use super::super::{BoxFuture, Cancel, Registry, Tool, ToolResult, parse_args};
use crate::agent::session::ToolCall;
use crate::agent::tools::TimedResult;

/// Sleeps for `ms`, then says so: a tool with a known run time.
struct Nap;

#[derive(serde::Deserialize)]
struct NapArgs {
    ms: u64,
}

impl Tool for Nap {
    fn name(&self) -> &'static str {
        "nap"
    }

    fn description(&self) -> &'static str {
        "sleep for the given milliseconds"
    }

    fn schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {"ms": {"type": "integer"}},
            "required": ["ms"],
        })
    }

    fn execute<'a>(&'a self, args: &'a Value, _cancel: &'a Cancel) -> BoxFuture<'a, ToolResult> {
        Box::pin(async move {
            let Ok(NapArgs { ms }) = parse_args::<NapArgs>(args) else {
                return ToolResult::err("invalid arguments".into());
            };
            tokio::time::sleep(Duration::from_millis(ms)).await;
            ToolResult::ok(format!("slept {ms}"))
        })
    }
}

fn call(id: &str, name: &str, args: Value) -> ToolCall {
    ToolCall {
        id: id.into(),
        name: name.into(),
        args,
        args_error: None,
    }
}

fn nap_registry() -> Registry {
    let mut registry = Registry::new();
    registry.register(Box::new(Nap));
    registry
}

#[tokio::test]
async fn a_call_that_ran_reports_how_long_it_took() {
    let (result, duration_ms) = nap_registry()
        .dispatch_timed(&call("c1", "nap", json!({"ms": 60})), &Cancel::none())
        .await
        .into_parts();

    assert!(!result.is_error);
    assert_eq!(result.output, "slept 60");
    let ms = duration_ms.expect("a call that ran is timed");
    assert!(
        (40..10_000).contains(&ms),
        "60 ms of sleep records as milliseconds, got {ms}"
    );
}

/// Every answer the registry gives without running the tool carries no
/// duration: that absence is what tells the loop the call never started.
#[tokio::test]
async fn a_call_answered_without_running_reports_no_duration() {
    let registry = nap_registry();
    let unparseable = ToolCall {
        id: "c_bad".into(),
        name: "nap".into(),
        args: json!({}),
        args_error: Some("expected value at line 1 column 1".into()),
    };
    let stopped = Cancel::new(Arc::new(AtomicBool::new(true)));
    let answered = [
        registry.dispatch_timed(&unparseable, &Cancel::none()).await,
        registry
            .dispatch_timed(&call("c1", "ghost", json!({})), &Cancel::none())
            .await,
        registry
            .dispatch_timed(&call("c2", "nap", json!({"ms": 60})), &stopped)
            .await,
        registry
            .dispatch_timed(
                &call("c3", "nap", json!({"ms": 60, "extra": 1})),
                &Cancel::none(),
            )
            .await,
    ];

    for TimedResult { result, elapsed } in &answered {
        assert!(result.is_error, "{}", result.output);
        assert_eq!(*elapsed, None, "{}", result.output);
    }
    assert!(
        answered[0]
            .result
            .output
            .starts_with("arguments were not valid JSON")
    );
    assert_eq!(answered[1].result.output, "unknown tool: ghost");
    assert_eq!(answered[2].result.output, "aborted by user");
    assert!(answered[3].result.output.contains("unknown parameter"));
}

/// The results come back in call order and each carries its own call's
/// time, so the short call stays short next to the long one whatever
/// order they finish in. A call that never ran sits among them, untimed.
#[tokio::test]
async fn a_parallel_batch_pairs_each_result_with_its_own_duration() {
    let calls = [
        call("c1", "nap", json!({"ms": 60})),
        call("c2", "ghost", json!({})),
        call("c3", "nap", json!({"ms": 240})),
    ];

    let mut parts = nap_registry()
        .dispatch_parallel_timed(&calls, &Cancel::none())
        .await
        .into_iter()
        .map(TimedResult::into_parts);
    let (first, first_ms) = parts.next().expect("three calls, three results");
    let (unknown, unknown_ms) = parts.next().expect("three calls, three results");
    let (last, last_ms) = parts.next().expect("three calls, three results");
    assert!(parts.next().is_none(), "one result per call");

    assert_eq!(first.output, "slept 60");
    let first_ms = first_ms.expect("the first call ran");
    assert!(
        (40..180).contains(&first_ms),
        "the 60 ms call records its own time, not the batch's: {first_ms}"
    );
    assert!(unknown.is_error);
    assert_eq!(unknown.output, "unknown tool: ghost");
    assert_eq!(unknown_ms, None, "an unknown tool never ran");
    assert_eq!(last.output, "slept 240");
    assert!(
        last_ms.expect("the third call ran") >= 200,
        "the 240 ms call"
    );
}

/// A stop request already in effect answers the whole batch without
/// running any of it, so none of the results is timed.
#[tokio::test]
async fn a_stopped_parallel_batch_reports_no_durations() {
    let calls = [
        call("c1", "nap", json!({"ms": 60})),
        call("c2", "nap", json!({"ms": 60})),
    ];
    let stopped = Cancel::new(Arc::new(AtomicBool::new(true)));

    let batch = nap_registry()
        .dispatch_parallel_timed(&calls, &stopped)
        .await;

    assert_eq!(batch.len(), 2);
    for timed in batch {
        let (result, duration_ms) = timed.into_parts();
        assert_eq!(result.output, "aborted before execution");
        assert_eq!(duration_ms, None);
    }
}

/// The untimed path is the same run without the timing: same result.
/// (`dispatch` next to `dispatch_timed`; the batch has only the timed
/// path.)
#[tokio::test]
async fn the_untimed_path_returns_the_result_of_the_timed_one() {
    let registry = nap_registry();

    let single = registry
        .dispatch(&call("c1", "nap", json!({"ms": 1})), &Cancel::none())
        .await;
    let (timed, _) = registry
        .dispatch_timed(&call("c1", "nap", json!({"ms": 1})), &Cancel::none())
        .await
        .into_parts();

    assert_eq!(single.output, "slept 1");
    assert_eq!(timed.output, "slept 1");
}
