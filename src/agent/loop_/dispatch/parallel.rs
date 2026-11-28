//! The concurrent half of tool-batch execution: a contiguous run of two
//! or more read-only calls. The batch is prepared in call order (each call
//! emits `ToolCallStarted` and gets its `pre_tool` verdict first), the
//! runnable calls are dispatched together, and every result is then
//! recorded in call order with the time its tool ran. A stop request at
//! any point ends the run with the abort shape, as on the sequential path.

use std::sync::atomic::Ordering;

use tokio::sync::mpsc::Sender;

use crate::agent::Agent;
use crate::agent::hooks::PreOutcome;
use crate::agent::session::ToolCall;
use crate::agent::tools::{Cancel, TimedResult, ToolResult};
use crate::events::AgentEvent;

use super::super::wait_for_abort;

enum PreparedCall {
    Runnable,
    Immediate { result: ToolResult, executed: bool },
}

impl Agent {
    async fn finalize_aborted_prepared(
        &mut self,
        started: &[ToolCall],
        prepared: Vec<PreparedCall>,
        events: &mut Sender<AgentEvent>,
    ) -> anyhow::Result<()> {
        for (call, prep) in started.iter().zip(prepared) {
            let result = match prep {
                PreparedCall::Runnable => ToolResult::err("aborted before execution".into()),
                PreparedCall::Immediate { result, .. } => result,
            };
            self.push_tool_result(&call.id, &result)?;
            events
                .send(AgentEvent::ToolCallFinished {
                    name: call.name.clone(),
                    id: call.id.clone(),
                    output: result.output,
                    is_error: result.is_error,
                })
                .await?;
        }
        Ok(())
    }

    /// The results of a dispatched batch arrive in the order the runnable
    /// calls were made, which is also the order `prepared` holds them, so
    /// the two iterators advance together: each result is recorded against
    /// its own call, with that call's duration.
    pub(super) async fn execute_parallel_run(
        &mut self,
        all_calls: &[ToolCall],
        start: usize,
        end: usize,
        session_id: Option<&str>,
        cancel: &Cancel,
        events: &mut Sender<AgentEvent>,
    ) -> anyhow::Result<bool> {
        if self.abort.load(Ordering::Acquire) {
            self.abort_remaining(&all_calls[start..], events).await?;
            return Ok(true);
        }

        let slice = &all_calls[start..end];
        let mut prepared = Vec::with_capacity(slice.len());
        let mut runnable_calls = Vec::new();
        for (offset, call) in slice.iter().enumerate() {
            if self.abort.load(Ordering::Acquire) {
                self.finalize_aborted_prepared(&slice[..offset], prepared, events)
                    .await?;
                self.abort_remaining(&all_calls[start + offset..], events)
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
            match pre {
                PreOutcome::Allow { warnings } => {
                    for warning in warnings {
                        events.send(AgentEvent::Warned { message: warning }).await?;
                    }
                    if call.args_error.is_none() {
                        prepared.push(PreparedCall::Runnable);
                        runnable_calls.push(call.clone());
                    } else {
                        prepared.push(PreparedCall::Immediate {
                            result: self.tools.dispatch(call, cancel).await,
                            executed: false,
                        });
                    }
                }
                PreOutcome::Deny { reason, warnings } => {
                    for warning in warnings {
                        events.send(AgentEvent::Warned { message: warning }).await?;
                    }
                    prepared.push(PreparedCall::Immediate {
                        result: ToolResult::err(format!("denied by pre_tool hook: {reason}")),
                        executed: false,
                    });
                }
                PreOutcome::Interrupted => {
                    prepared.push(PreparedCall::Immediate {
                        result: ToolResult::err("aborted before execution".into()),
                        executed: false,
                    });
                    self.finalize_aborted_prepared(&slice[..=offset], prepared, events)
                        .await?;
                    self.abort_remaining(&all_calls[start + offset + 1..], events)
                        .await?;
                    return Ok(true);
                }
            }
        }

        if self.abort.load(Ordering::Acquire) {
            self.finalize_aborted_prepared(slice, prepared, events)
                .await?;
            self.abort_remaining(&all_calls[end..], events).await?;
            return Ok(true);
        }

        let parallel_vec = if runnable_calls.is_empty() {
            Vec::new()
        } else {
            let fut = self.tools.dispatch_parallel_timed(&runnable_calls, cancel);
            tokio::select! {
                biased;
                _ = wait_for_abort(&self.abort) => {
                    self.finalize_aborted_prepared(slice, prepared, events).await?;
                    self.abort_remaining(&all_calls[end..], events).await?;
                    return Ok(true);
                }
                res = fut => res,
            }
        };
        let mut parallel_results = parallel_vec.into_iter();
        for (call, prep) in slice.iter().zip(prepared) {
            let (result, executed, duration_ms) = match prep {
                PreparedCall::Runnable => {
                    let missing = || TimedResult::err("missing parallel tool result".into());
                    let (result, duration_ms) =
                        parallel_results.next().unwrap_or_else(missing).into_parts();
                    (result, true, duration_ms)
                }
                PreparedCall::Immediate { result, executed } => (result, executed, None),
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
