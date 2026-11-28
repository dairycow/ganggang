//! The tool surface: one trait, a registry, and dispatch.
//!
//! Tools are plain values in and out. A failed tool is a *value* (`is_error`)
//! fed back to the model — only transport and session IO may abort a run.
//! The dispatch the agent loop uses is in [`timed`]: the same two paths,
//! reporting how long each tool ran.

use std::future::Future;
use std::path::PathBuf;
use std::pin::Pin;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};

use serde::de::DeserializeOwned;
use serde_json::Value;

use super::session::ToolCall;
use crate::nested::SharedParentEnv;
use crate::secrets::{EnvFilter, Redactor};

// bash is pub(crate): the TUI's `!` shell shares its bounded runner.
pub(crate) mod bash;
mod edit;
mod find;
mod grep;
mod ls;
mod outline;
mod path;
mod read;
mod timed;
mod write;

pub(crate) use path::{display, display_relative, resolve_path, resolve_walk_root};
pub use timed::TimedResult;

/// What a tool produced. `is_error` results go back to the model verbatim;
/// they never propagate as Rust errors.
#[derive(Debug, Clone)]
pub struct ToolResult {
    pub output: String,
    pub is_error: bool,
}

impl ToolResult {
    pub fn ok(output: String) -> Self {
        Self {
            output,
            is_error: false,
        }
    }

    pub fn err(output: String) -> Self {
        Self {
            output,
            is_error: true,
        }
    }
}

/// Boxed future for `dyn` tool execution. `async fn` in traits is stable but
/// not dyn-compatible, and this alias costs less than an `async-trait`
/// dependency.
pub type BoxFuture<'a, T> = Pin<Box<dyn Future<Output = T> + Send + 'a>>;

/// The user's stop request, handed to every tool call.
///
/// An `Arc<AtomicBool>` wrapper over the loop's abort flag: a tool whose
/// action can run a long time (a shell command, a directory walk) polls it
/// and stops, so Esc is not dead until the next call boundary. The check is
/// one acquire load — it pairs with the loop's release store, so a tool on
/// another thread sees a stop request as soon as it is made — and it is
/// cheap enough to repeat inside a walk.
#[derive(Clone)]
pub struct Cancel(Arc<AtomicBool>);

impl Cancel {
    pub fn new(flag: Arc<AtomicBool>) -> Self {
        Self(flag)
    }

    pub fn is_cancelled(&self) -> bool {
        self.0.load(Ordering::Acquire)
    }

    /// A flag nothing ever sets, for a caller that must supply a [`Cancel`]
    /// but has no cancellation path of its own (the TUI's `!` shell).
    pub fn none() -> Self {
        Self(Arc::new(AtomicBool::new(false)))
    }
}

pub trait Tool: Send + Sync {
    fn name(&self) -> &'static str;

    fn description(&self) -> &'static str;

    /// JSON Schema for the `parameters` object of the function declaration.
    fn schema(&self) -> Value;

    /// Whether this tool is read-only and safe to run concurrently with other
    /// read-only tools in the same batch.
    fn is_read_only(&self) -> bool {
        false
    }

    /// Run one call. `cancel` is the user's stop request: a tool with an
    /// unbounded or long-running action checks it and stops promptly,
    /// answering with an error result that says it was aborted. It lives as
    /// long as the call's future, so a tool may hold it across an await.
    fn execute<'a>(&'a self, args: &'a Value, cancel: &'a Cancel) -> BoxFuture<'a, ToolResult>;

    /// What `/jobs` shows for this tool: one line per job it holds, `None`
    /// when it holds none. The registry joins the reports in advertisement
    /// order; the agent exposes the result the way `/context` shows the
    /// system prompt.
    fn jobs_report(&self) -> Option<String> {
        None
    }
}

/// Ordered tool set, with the redactor every result passes through. Order
/// of registration is the order of advertisement.
#[derive(Default)]
pub struct Registry {
    tools: Vec<Arc<dyn Tool>>,
    /// Replaces known secrets in every tool result before the loop records
    /// it. The empty redactor unless a boot installs the run's.
    redactor: Arc<Redactor>,
}

impl Registry {
    pub fn new() -> Self {
        Self::default()
    }

    /// Redact tool results with `redactor`.
    pub fn with_redactor(mut self, redactor: Arc<Redactor>) -> Self {
        self.redactor = redactor;
        self
    }

    pub fn register(&mut self, tool: Box<dyn Tool>) {
        self.tools.push(Arc::from(tool));
    }

    /// Drop tools the allowlist does not name. The caller (CLI/config,
    /// spec §10) validates names beforehand — unknown names never reach
    /// this quietly shrinking the registry.
    pub fn retain(&mut self, mut keep: impl FnMut(&Arc<dyn Tool>) -> bool) {
        self.tools.retain(|t| keep(t));
    }

    pub fn tools(&self) -> &[Arc<dyn Tool>] {
        &self.tools
    }

    pub fn is_read_only(&self, name: &str) -> bool {
        self.tools
            .iter()
            .find(|t| t.name() == name)
            .is_some_and(|t| t.is_read_only())
    }

    /// `/jobs`: every tool's report, joined in advertisement order; `None`
    /// when no tool holds a job.
    pub fn jobs_report(&self) -> Option<String> {
        self.tools
            .iter()
            .filter_map(|t| t.jobs_report())
            .reduce(|joined, report| format!("{joined}\n{report}"))
    }

    /// The request `tools` array: OpenAI function declarations.
    pub fn declarations(&self) -> Vec<Value> {
        self.tools
            .iter()
            .map(|t| {
                serde_json::json!({
                    "type": "function",
                    "function": {
                        "name": t.name(),
                        "description": t.description(),
                        "parameters": t.schema(),
                    }
                })
            })
            .collect()
    }

    /// Execute one call. A stop request already in effect answers without
    /// touching the tool; unparseable arguments (checked first), unknown
    /// names, and field-level argument problems are error *results* — the
    /// model can read them and retry.
    ///
    /// The result alone; [`dispatch_timed`](Self::dispatch_timed) is the
    /// same run with the time the tool took.
    pub async fn dispatch(&self, call: &ToolCall, cancel: &Cancel) -> ToolResult {
        self.dispatch_timed(call, cancel).await.result
    }
}

/// Reject arguments naming parameters the tool's schema does not declare.
/// A silently dropped key is the worse failure: `grep` called with `-i`
/// would simply run case-sensitively. The answer names what was unknown
/// and what is valid, so the model can retry in one go. Arguments that are
/// not an object, and schemas without `properties`, fall through to the
/// tool's own parse error.
fn unknown_args(tool: &dyn Tool, call: &ToolCall) -> Option<ToolResult> {
    let Value::Object(args) = &call.args else {
        return None;
    };
    let schema = tool.schema();
    let props = schema.get("properties")?.as_object()?;
    let mut unknown: Vec<&String> = args
        .keys()
        .filter(|key| !props.contains_key(key.as_str()))
        .collect();
    if unknown.is_empty() {
        return None;
    }
    unknown.sort();
    let mut valid: Vec<&str> = props.keys().map(String::as_str).collect();
    valid.sort();
    let unknown = unknown
        .iter()
        .map(|key| format!("{key:?}"))
        .collect::<Vec<_>>()
        .join(", ");
    Some(ToolResult::err(format!(
        "invalid arguments for {}: unknown parameter(s) {unknown} (valid: {})",
        tool.name(),
        valid.join(", ")
    )))
}

/// Deserialize a tool's arguments into its own args struct,
/// reporting field problems as an error result string.
pub(crate) fn parse_args<T: DeserializeOwned>(args: &Value) -> Result<T, String> {
    serde_json::from_value(args.clone()).map_err(|e| format!("invalid arguments: {e}"))
}

pub(crate) const PRUNED_DIRS: &[&str] = &[".git", "target", "node_modules"];

/// Names of the default registry's tools, in advertisement order. The
/// config allowlist and hook matchers validate against this canonical
/// list; registration and this constant move together (pinned by test).
pub(crate) const NAMES: &[&str] = &[
    "read", "bash", "edit", "write", "grep", "find", "ls", "outline",
];

/// What `write` and `edit` say about a redaction placeholder in text they
/// were asked to put in a file: it stands in for a secret, and is not the
/// value. `where_` names the text, as `its content` or `edit 2's new_text`.
pub(crate) fn placeholder_refusal(
    verb: &str,
    target: &str,
    where_: &str,
    placeholder: &str,
) -> String {
    format!(
        "refusing to {verb} {target}: {where_} holds the redaction placeholder {placeholder}, which \
         stands in for a secret and is not the value itself. Use bash, which reads the secret from \
         where it is kept"
    )
}

/// The default tool set, anchored at the session cwd. The `--tools` flag and
/// config allowlist filter this registry (M2.11). The `bash` tool carries
/// `nest`, the lineage of a nested run it may start, into every command.
/// Without secret hygiene, so tests and the generated reference build
/// from it; a boot installs that with [`default_registry_with_secrets`].
#[cfg(test)]
pub fn default_registry(cwd: PathBuf, bash_timeout_secs: u64, nest: SharedParentEnv) -> Registry {
    default_registry_with_secrets(
        cwd,
        bash_timeout_secs,
        nest,
        Arc::new(Redactor::empty()),
        EnvFilter::none(),
    )
}

/// [`default_registry`] with the run's secret hygiene wired in: every
/// result passes through `redactor`; `write` and `edit` refuse a
/// placeholder it has produced; and `bash` spawns each command through
/// `env_filter`.
pub fn default_registry_with_secrets(
    cwd: PathBuf,
    bash_timeout_secs: u64,
    nest: SharedParentEnv,
    redactor: Arc<Redactor>,
    env_filter: EnvFilter,
) -> Registry {
    let mut registry = Registry::new().with_redactor(Arc::clone(&redactor));
    registry.register(Box::new(read::ReadTool::new(cwd.clone())));
    registry.register(Box::new(
        bash::BashTool::new(cwd.clone(), bash_timeout_secs, nest).with_env_filter(env_filter),
    ));
    registry.register(Box::new(
        edit::EditTool::new(cwd.clone()).with_redactor(Arc::clone(&redactor)),
    ));
    registry.register(Box::new(
        write::WriteTool::new(cwd.clone()).with_redactor(Arc::clone(&redactor)),
    ));
    registry.register(Box::new(grep::GrepTool::new(cwd.clone())));
    registry.register(Box::new(find::FindTool::new(cwd.clone())));
    registry.register(Box::new(ls::LsTool::new(cwd.clone())));
    registry.register(Box::new(outline::OutlineTool::new(cwd)));
    registry
}

#[cfg(test)]
mod tests;
