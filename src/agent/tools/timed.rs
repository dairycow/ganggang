//! Dispatch that reports, next to each result, how long the tool itself
//! ran. The agent loop records that time on the tool result, so a session
//! file says where a run's wall-clock time went.
//!
//! Only `Tool::execute` is timed. A call the registry answers without
//! running the tool (arguments that were not JSON, an unknown name, a
//! stop request already in effect, a rejected parameter) reports no
//! duration, which is how the loop tells a call that ran from one that
//! never started; so does a call whose tool task panicked, which comes
//! back as an error result saying so. A call waiting for a slot in a
//! parallel batch is timed from when it starts, so the wait is never
//! charged to the tool.

use std::sync::Arc;
use std::time::{Duration, Instant};

use super::{Cancel, Registry, ToolCall, ToolResult, unknown_args};

/// A tool result with the time its execution took.
#[derive(Debug, Clone)]
pub struct TimedResult {
    pub result: ToolResult,
    /// Wall-clock time spent in `Tool::execute`; `None` when the registry
    /// answered without running the tool, or the tool's task panicked.
    pub elapsed: Option<Duration>,
}

impl TimedResult {
    /// An error carrying no duration: either the registry produced it
    /// itself, so the tool never ran, or the tool's task panicked
    /// mid-run and the batch joins the error in its place.
    pub fn err(output: String) -> Self {
        Self {
            result: ToolResult::err(output),
            elapsed: None,
        }
    }

    /// The result and its execution time in whole milliseconds (the unit
    /// the session file records), for a caller that consumes both.
    pub fn into_parts(self) -> (ToolResult, Option<u64>) {
        let Self { result, elapsed } = self;
        (result, elapsed.map(millis))
    }
}

fn millis(ran: Duration) -> u64 {
    u64::try_from(ran.as_millis()).unwrap_or(u64::MAX)
}

impl Registry {
    /// [`Registry::dispatch`], with the time the tool's execution took.
    pub async fn dispatch_timed(&self, call: &ToolCall, cancel: &Cancel) -> TimedResult {
        if let Some(detail) = &call.args_error {
            return TimedResult::err(format!("arguments were not valid JSON: {detail}"));
        }
        let Some(tool) = self.tools.iter().find(|t| t.name() == call.name) else {
            return TimedResult::err(format!("unknown tool: {}", call.name));
        };
        if cancel.is_cancelled() {
            // Before the tool, not inside it: an Esc must not pay for one
            // more command's startup.
            return TimedResult::err("aborted by user".into());
        }
        if let Some(rejection) = unknown_args(tool.as_ref(), call) {
            return TimedResult {
                result: rejection,
                elapsed: None,
            };
        }
        let started = Instant::now();
        let result = self.redacted(tool.execute(&call.args, cancel).await);
        TimedResult {
            result,
            elapsed: Some(started.elapsed()),
        }
    }

    /// A tool result with every known secret in its output replaced by its
    /// placeholder. Error results are redacted too: the model reads them.
    fn redacted(&self, result: ToolResult) -> ToolResult {
        ToolResult {
            output: self.redactor.redact(&result.output),
            is_error: result.is_error,
        }
    }

    /// Execute a slice of calls concurrently (bounded at 8 in-flight),
    /// returning results in the exact original call order, each with the
    /// time its own call took. Every call gets the user's stop request:
    /// one that has not started when it lands is answered without
    /// running, and one already running sees it through the same
    /// [`Cancel`] a sequential call would.
    pub async fn dispatch_parallel_timed(
        &self,
        calls: &[ToolCall],
        cancel: &Cancel,
    ) -> Vec<TimedResult> {
        let sem = Arc::new(tokio::sync::Semaphore::new(8));
        let mut set = tokio::task::JoinSet::new();
        for (idx, call) in calls.iter().enumerate() {
            if let Some(detail) = &call.args_error {
                let msg = format!("arguments were not valid JSON: {detail}");
                set.spawn(async move { (idx, TimedResult::err(msg)) });
                continue;
            }
            let Some(tool) = self.tools.iter().find(|t| t.name() == call.name).cloned() else {
                let msg = format!("unknown tool: {}", call.name);
                set.spawn(async move { (idx, TimedResult::err(msg)) });
                continue;
            };
            let args = call.args.clone();
            let sem = sem.clone();
            let cancel = cancel.clone();
            let rejection = unknown_args(tool.as_ref(), call);
            let redactor = Arc::clone(&self.redactor);
            set.spawn(async move {
                let _permit = sem.acquire_owned().await;
                if cancel.is_cancelled() {
                    return (idx, TimedResult::err("aborted before execution".into()));
                }
                if let Some(rejection) = rejection {
                    return (
                        idx,
                        TimedResult {
                            result: rejection,
                            elapsed: None,
                        },
                    );
                }
                let started = Instant::now();
                let res = tool.execute(&args, &cancel).await;
                let output = redactor.redact(&res.output);
                (
                    idx,
                    TimedResult {
                        result: ToolResult {
                            output,
                            is_error: res.is_error,
                        },
                        elapsed: Some(started.elapsed()),
                    },
                )
            });
        }
        let mut out: Vec<Option<TimedResult>> = vec![None; calls.len()];
        while let Some(joined) = set.join_next().await {
            if let Ok((idx, res)) = joined
                && let Some(slot) = out.get_mut(idx)
            {
                *slot = Some(res);
            }
        }
        out.into_iter()
            .map(|r| r.unwrap_or_else(|| TimedResult::err("tool task panicked".into())))
            .collect()
    }
}

#[cfg(test)]
mod tests;
