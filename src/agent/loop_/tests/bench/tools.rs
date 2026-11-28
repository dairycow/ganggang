//! The tool-latency bench's inputs and timing: the default tool set
//! anchored at this repository, what each tool is asked, and one tool
//! called the way the loop calls it.

use std::path::PathBuf;
use std::time::{Duration, Instant};

use serde_json::{Value, json};

use super::{WARM_UP, p95, sorted_median};
use crate::agent::session::ToolCall;
use crate::agent::tools::{self, Registry};

/// Calls per tool in the latency bench.
pub(super) const TOOL_CALLS: usize = 30;

/// The default tool set, anchored at this repository.
pub(super) fn default_tools() -> Registry {
    tools::default_registry(
        PathBuf::from(env!("CARGO_MANIFEST_DIR")),
        30,
        crate::nested::ParentEnv::default().shared(),
    )
}

/// What each tool is asked for, against this repository's own tree.
pub(super) fn cases() -> [(&'static str, Value); 5] {
    [
        ("read", json!({"path": "src/agent/loop_.rs"})),
        ("grep", json!({"pattern": "fn ", "path": "src/agent"})),
        ("find", json!({"pattern": "*.rs", "path": "src"})),
        ("ls", json!({"path": "src/agent"})),
        ("outline", json!({"path": "src/main.rs"})),
    ]
}

/// Call one tool [`TOOL_CALLS`] times after the warm-up, the way the
/// loop calls it: through the registry, which adds the argument check
/// and the blocking-pool hop. Returns the median, the nearest-rank p95
/// and the size of the answer.
pub(super) async fn latency(
    registry: &Registry,
    invocation: &ToolCall,
) -> (Duration, Duration, usize) {
    let mut times = Vec::with_capacity(TOOL_CALLS);
    let mut output = 0;
    for iteration in 0..WARM_UP + TOOL_CALLS {
        let start = Instant::now();
        let result = registry.dispatch(invocation, &tools::Cancel::none()).await;
        let elapsed = start.elapsed();
        assert!(!result.is_error, "{}: {}", invocation.name, result.output);
        output = result.output.len();
        if iteration >= WARM_UP {
            times.push(elapsed);
        }
    }
    let median = sorted_median(&mut times);
    (median, p95(&times), output)
}
