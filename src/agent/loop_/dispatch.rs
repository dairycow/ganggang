//! Tool-batch execution for the agent loop: sequential by default, with
//! concurrent dispatch for contiguous runs of 2+ read-only calls
//! ([`parallel`]). Either way every call is handed the run's stop request,
//! and a stop mid-batch ends the run with the abort shape (the remaining
//! calls get synthesized error results, `RunAborted` is emitted).
//!
//! Both paths record a result together with the time its tool ran
//! (`push_tool_result_timed`), so a session can be profiled from its file.
//! A call that never ran is recorded without a duration.

mod parallel;

use std::sync::atomic::Ordering;

use tokio::sync::mpsc::Sender;

use crate::events::AgentEvent;

use super::super::Agent;
use super::super::hooks::PreOutcome;
use super::super::session::ToolCall;
use super::super::tools::{Cancel, ToolResult};

impl Agent {
    /// Execute one assistant turn's `tool_calls`, returning `Ok(true)` if
    /// the run was aborted (all remaining calls get synthesized error
    /// results and `RunAborted` is emitted).
    pub(super) async fn execute_tool_batch(
        &mut self,
        tool_calls: &[ToolCall],
        session_id: Option<&str>,
        cancel: &Cancel,
        events: &mut Sender<AgentEvent>,
    ) -> anyhow::Result<bool> {
        let mut cursor = 0usize;
        while cursor < tool_calls.len() {
            let run_ro = self.tools.is_read_only(&tool_calls[cursor].name);
            let mut end = cursor + 1;
            if run_ro {
                while end < tool_calls.len() && self.tools.is_read_only(&tool_calls[end].name) {
                    end += 1;
                }
            }
            if run_ro && end - cursor >= 2 {
                if self
                    .execute_parallel_run(tool_calls, cursor, end, session_id, cancel, events)
                    .await?
                {
                    return Ok(true);
                }
            } else if self
                .execute_sequential_run(tool_calls, cursor, end, session_id, cancel, events)
                .await?
            {
                return Ok(true);
            }
            cursor = end;
        }
        Ok(false)
    }

    /// Answer every remaining call with the same error: none of them ran,
    /// so none of them gets a duration.
    async fn abort_remaining(
        &mut self,
        remaining: &[ToolCall],
        events: &mut Sender<AgentEvent>,
    ) -> anyhow::Result<()> {
        for unanswered in remaining {
            self.push_tool_result(
                &unanswered.id,
                &ToolResult {
                    output: "aborted before execution".into(),
                    is_error: true,
                },
            )?;
        }
        self.emit_abort(events).await
    }

    async fn execute_sequential_run(
        &mut self,
        all_calls: &[ToolCall],
        start: usize,
        end: usize,
        session_id: Option<&str>,
        cancel: &Cancel,
        events: &mut Sender<AgentEvent>,
    ) -> anyhow::Result<bool> {
        for (offset, call) in all_calls[start..end].iter().enumerate() {
            let global_idx = start + offset;
            if self.abort.load(Ordering::Acquire) {
                self.abort_remaining(&all_calls[global_idx..], events)
                    .await?;
                return Ok(true);
            }
            events
                .send(AgentEvent::ToolCallStarted {
                    name: call.name.clone(),
                    id: call.id.clone(),
                    args: call.args.clone(),
                })
                .await?;
            let pre = if call.args_error.is_none() {
                self.hooks
                    .pre_tool(call, session_id, &self.cwd, &self.abort)
                    .await
            } else {
                PreOutcome::Allow {
                    warnings: Vec::new(),
                }
            };
            // `duration_ms` is Some whenever the tool's own `execute` ran.
            // It outlives `executed` on purpose: a call the user's stop
            // request cut short did run, for as long as it ran, while
            // `post_tool` must not observe it.
            let (result, executed, duration_ms) = match pre {
                PreOutcome::Allow { warnings } => {
                    for warning in warnings {
                        events.send(AgentEvent::Warned { message: warning }).await?;
                    }
                    // A call the user stopped while it ran is not an
                    // execution a `post_tool` hook should observe — the
                    // same rule as a call that never executed.
                    let (result, duration_ms) =
                        self.tools.dispatch_timed(call, cancel).await.into_parts();
                    let executed = call.args_error.is_none() && !self.abort.load(Ordering::Acquire);
                    (result, executed, duration_ms)
                }
                PreOutcome::Deny { reason, warnings } => {
                    for warning in warnings {
                        events.send(AgentEvent::Warned { message: warning }).await?;
                    }
                    (
                        ToolResult::err(format!("denied by pre_tool hook: {reason}")),
                        false,
                        None,
                    )
                }
                PreOutcome::Interrupted => {
                    let result = ToolResult::err("aborted before execution".into());
                    self.push_tool_result(&call.id, &result)?;
                    events
                        .send(AgentEvent::ToolCallFinished {
                            name: call.name.clone(),
                            id: call.id.clone(),
                            output: result.output,
                            is_error: result.is_error,
                        })
                        .await?;
                    self.abort_remaining(&all_calls[global_idx + 1..], events)
                        .await?;
                    return Ok(true);
                }
            };
            self.push_tool_result_timed(&call.id, &result, duration_ms)?;
            events
                .send(AgentEvent::ToolCallFinished {
                    name: call.name.clone(),
                    id: call.id.clone(),
                    output: result.output.clone(),
                    is_error: result.is_error,
                })
                .await?;
            if executed && !self.abort.load(Ordering::Acquire) {
                for warning in self
                    .hooks
                    .post_tool(call, &result, session_id, &self.cwd, &self.abort)
                    .await
                {
                    events.send(AgentEvent::Warned { message: warning }).await?;
                }
            }
        }
        Ok(false)
    }
}
