//! The makespan benches' shared plumbing: fake tools that only sleep,
//! an agent with no session that dispatches them, and the timed batch.

use std::sync::Arc;
use std::sync::atomic::AtomicBool;
use std::time::{Duration, Instant};

use serde_json::{Value, json};

use super::super::messages_of;
use super::{CONTEXT_WINDOW, MAX_TOKENS, Samples, WARM_UP, call, millis, sorted_median};
use crate::agent::Agent;
use crate::agent::session::{Role, ToolCall};
use crate::agent::tools::{self, Registry, Tool, ToolResult, parse_args};
use crate::llm::client::LlmClient;

/// Batches per makespan bench: at 40 ms a batch, well past the sampling
/// budget.
const MIN_BATCHES: usize = 15;

/// One scripted call lasts this long; a batch's makespan is what the
/// scheduler makes of several.
const CALL_MS: u64 = 40;
/// The sleeping tools, named for what each stands in for. All are
/// read-only but `EDIT`; the registry tells the lanes apart by name.
pub(super) const READ: &str = "bench_read";
pub(super) const GREP: &str = "bench_grep";
pub(super) const EDIT: &str = "bench_edit";

/// A tool that only sleeps for its `ms` argument, so a batch measures the
/// scheduler and nothing else. `read_only` selects the dispatch lane.
struct Sleep {
    name: &'static str,
    read_only: bool,
}

#[derive(serde::Deserialize)]
struct SleepArgs {
    ms: u64,
}

impl Tool for Sleep {
    fn name(&self) -> &'static str {
        self.name
    }

    fn description(&self) -> &'static str {
        "sleep for the given number of milliseconds"
    }

    fn schema(&self) -> Value {
        json!({"type": "object", "properties": {"ms": {"type": "integer"}}, "required": ["ms"]})
    }

    fn is_read_only(&self) -> bool {
        self.read_only
    }

    fn execute<'a>(
        &'a self,
        args: &'a Value,
        _cancel: &'a tools::Cancel,
    ) -> tools::BoxFuture<'a, ToolResult> {
        Box::pin(async move {
            match parse_args::<SleepArgs>(args) {
                Ok(a) => {
                    tokio::time::sleep(Duration::from_millis(a.ms)).await;
                    ToolResult::ok(format!("slept {} ms", a.ms))
                }
                Err(e) => ToolResult::err(e),
            }
        })
    }
}

/// An agent with the sleeping tools and no session, as under
/// `--no-session`. The endpoint is never contacted: a batch sends nothing.
fn sleeping_agent() -> Agent {
    let mut registry = Registry::new();
    for (name, read_only) in [(READ, true), (GREP, true), (EDIT, false)] {
        registry.register(Box::new(Sleep { name, read_only }));
    }
    Agent::new(
        LlmClient::new("http://127.0.0.1:9/v1").unwrap(),
        registry,
        "bench-model".into(),
        MAX_TOKENS,
        Arc::new(AtomicBool::new(false)),
        std::env::temp_dir(),
        None,
        false,
        CONTEXT_WINDOW,
        Default::default(),
    )
}

/// The median wall time of one `execute_tool_batch` over `names`, in ms.
pub(super) async fn makespan(names: &[&str]) -> f64 {
    let mut agent = sleeping_agent();
    let calls: Vec<ToolCall> = names
        .iter()
        .enumerate()
        .map(|(index, name)| call(format!("call_{}", index + 1), name, json!({"ms": CALL_MS})))
        .collect();
    let cancel = tools::Cancel::new(agent.abort.clone());
    // A batch sends two events per call, fewer than the channel holds, so
    // the reader can lag as a slow interface would.
    let (mut tx, mut rx) = tokio::sync::mpsc::channel(128);
    let mut samples = Samples::default();
    let mut batches = 0;
    while batches < WARM_UP || !samples.is_done(MIN_BATCHES) {
        let start = Instant::now();
        let aborted = agent
            .execute_tool_batch(&calls, None, &cancel, &mut tx)
            .await
            .unwrap();
        let elapsed = start.elapsed();
        while rx.try_recv().is_ok() {}
        assert!(!aborted, "the batch aborted");
        batches += 1;
        if batches > WARM_UP {
            samples.push(elapsed);
        }
    }
    drop(tx);
    let results = agent
        .entries()
        .iter()
        .map(messages_of)
        .filter(|m| m.role == Role::ToolResult)
        .count();
    assert_eq!(results, batches * calls.len(), "every call has its result");
    millis(sorted_median(&mut samples.times))
}
