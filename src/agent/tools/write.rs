//! `write`: create or overwrite a file, inside the working directory.
//!
//! The cwd restriction is a guardrail, not a sandbox (spec §10: the bash
//! tool is the documented trust boundary) — `force` overrides it for the
//! occasional legitimate write elsewhere. A redaction placeholder in the
//! content is refused: the file would hold `[redacted:NAME]` where the
//! secret belongs.

use std::path::{Component, Path, PathBuf};
use std::sync::Arc;

use serde::Deserialize;
use serde_json::Value;

use super::{BoxFuture, Cancel, Tool, ToolResult, display_relative, parse_args};
use crate::secrets::Redactor;

pub struct WriteTool {
    cwd: PathBuf,
    /// Knows which placeholders this session has produced, so a content
    /// holding one is refused before anything is written.
    redactor: Arc<Redactor>,
}

impl WriteTool {
    pub fn new(cwd: PathBuf) -> Self {
        Self {
            cwd,
            redactor: Arc::new(Redactor::empty()),
        }
    }

    /// Refuse a content holding a placeholder `redactor` has produced.
    pub fn with_redactor(mut self, redactor: Arc<Redactor>) -> Self {
        self.redactor = redactor;
        self
    }
}

#[derive(Deserialize)]
struct WriteArgs {
    path: String,
    content: String,
    force: Option<bool>,
}

/// Lexically resolve `.`/`..` components against `cwd`. `std::path::absolute`
/// keeps `..` verbatim, which would let `sub/../escape` slip past a
/// component-wise `starts_with` containment check.
fn resolve_lexically(cwd: &Path, path: &str) -> PathBuf {
    let joined = super::resolve_path(cwd, path);
    let mut resolved = PathBuf::new();
    for component in joined.components() {
        match component {
            Component::CurDir => {}
            Component::ParentDir => {
                resolved.pop();
            }
            other => resolved.push(other),
        }
    }
    resolved
}

fn write(cwd: &PathBuf, path: &str, content: &str, force: bool, redactor: &Redactor) -> ToolResult {
    // Lexical containment; symlinks can still escape it, which is accepted
    // (no sandbox — see the module doc).
    let target = resolve_lexically(cwd, path);
    if !force && !target.starts_with(cwd) {
        return ToolResult::err(format!(
            "refusing to write outside the working directory: {} \
(pass force: true to override)",
            display_relative(cwd, &target)
        ));
    }
    // Before a directory is made or a byte written: a placeholder in the
    // content means the model is copying redacted text, not the secret.
    if let Some(placeholder) = redactor.emitted_placeholder_in(content) {
        return ToolResult::err(super::placeholder_refusal(
            "write",
            &display_relative(cwd, &target),
            "its content",
            &placeholder,
        ));
    }

    if let Some(parent) = target.parent()
        && !parent.exists()
        && let Err(e) = std::fs::create_dir_all(parent)
    {
        return ToolResult::err(format!(
            "cannot create {}: {e}",
            display_relative(cwd, parent)
        ));
    }

    match std::fs::write(&target, content) {
        Ok(()) => ToolResult::ok(format!(
            "wrote {} bytes to {}",
            content.len(),
            display_relative(cwd, &target)
        )),
        Err(e) => ToolResult::err(format!(
            "cannot write {}: {e}",
            display_relative(cwd, &target)
        )),
    }
}

impl Tool for WriteTool {
    fn name(&self) -> &'static str {
        "write"
    }

    fn description(&self) -> &'static str {
        "Create or overwrite a file. Refuses paths outside the working directory unless \
force is true; reports bytes written."
    }

    fn schema(&self) -> Value {
        serde_json::json!({
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File to create or overwrite, relative to the cwd, absolute, or starting with ~"},
                "content": {"type": "string", "description": "Full file content"},
                "force": {"type": "boolean", "description": "Allow writing outside the working directory"}
            },
            "required": ["path", "content"]
        })
    }

    fn execute<'a>(&'a self, args: &'a Value, cancel: &'a Cancel) -> BoxFuture<'a, ToolResult> {
        Box::pin(async move {
            // Bounded work: one file written in one call. Refusing to
            // start is the whole cancellation story; a part-written file
            // would be worse than a refused write.
            if cancel.is_cancelled() {
                return ToolResult::err("aborted by user".into());
            }
            let args: WriteArgs = match parse_args(args) {
                Ok(a) => a,
                Err(e) => return ToolResult::err(e),
            };
            write(
                &self.cwd,
                &args.path,
                &args.content,
                args.force.unwrap_or(false),
                &self.redactor,
            )
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    async fn write_file(dir: &std::path::Path, args: Value) -> ToolResult {
        WriteTool::new(dir.to_path_buf())
            .execute(&args, &Cancel::none())
            .await
    }

    /// A placeholder the run has produced stands for a secret, not the
    /// value: `write` refuses it before a directory is made or a byte
    /// written, and points at bash. The same text goes through a tool
    /// without the redactor, or before the placeholder was produced.
    #[tokio::test]
    async fn refuses_a_redaction_placeholder_the_run_produced() {
        let dir = tempfile::tempdir().unwrap();
        let secret = "ghp_abcdefghijklmnop";
        let env = [("GITHUB_TOKEN", secret)];
        let redactor = Arc::new(crate::secrets::test_redactor(dir.path(), &env));
        let placeholder = redactor.redact(secret);
        assert_eq!(placeholder, "[redacted:GITHUB_TOKEN]");
        let content = format!("token = {placeholder}\n");

        let fresh = Arc::new(crate::secrets::test_redactor(dir.path(), &env));
        let tool = WriteTool::new(dir.path().to_path_buf()).with_redactor(Arc::clone(&redactor));
        let r = tool
            .execute(
                &serde_json::json!({"path": "a/new.txt", "content": content}),
                &Cancel::none(),
            )
            .await;
        assert!(r.is_error);
        assert!(
            r.output.starts_with(
                "refusing to write a/new.txt: its content holds \
                              the redaction placeholder [redacted:GITHUB_TOKEN]"
            ),
            "{}",
            r.output
        );
        assert!(r.output.contains("Use bash"), "{}", r.output);
        assert!(!dir.path().join("a").exists(), "nothing is created");

        // Before the placeholder was produced, the text is the model's own.
        let r = WriteTool::new(dir.path().to_path_buf())
            .with_redactor(fresh)
            .execute(
                &serde_json::json!({"path": "fresh.txt", "content": content}),
                &Cancel::none(),
            )
            .await;
        assert!(!r.is_error, "{}", r.output);
        // And a tool built without the run's redactor knows no placeholder.
        let r = write_file(
            dir.path(),
            serde_json::json!({"path": "plain.txt", "content": content}),
        )
        .await;
        assert!(!r.is_error, "{}", r.output);
    }

    #[tokio::test]
    async fn creates_and_overwrites_with_byte_count() {
        let dir = tempfile::tempdir().unwrap();
        let f = dir.path().join("new.txt");

        let r = write_file(
            dir.path(),
            serde_json::json!({"path": "new.txt", "content": "hello"}),
        )
        .await;
        assert!(!r.is_error);
        assert!(r.output.contains("wrote 5 bytes"));
        assert_eq!(std::fs::read_to_string(&f).unwrap(), "hello");

        let r = write_file(
            dir.path(),
            serde_json::json!({"path": "new.txt", "content": "goodbye!"}),
        )
        .await;
        assert!(!r.is_error);
        assert_eq!(std::fs::read_to_string(&f).unwrap(), "goodbye!");
    }

    #[tokio::test]
    async fn refuses_paths_outside_cwd_unless_forced() {
        let dir = tempfile::tempdir().unwrap();
        let outside = tempfile::tempdir().unwrap();
        let target = outside.path().join("escape.txt");
        let rel = target.to_string_lossy().to_string();

        let r = write_file(dir.path(), serde_json::json!({"path": rel, "content": "x"})).await;
        assert!(r.is_error);
        assert!(r.output.contains("outside the working directory"));
        assert!(!target.exists());

        let r = write_file(
            dir.path(),
            serde_json::json!({"path": rel, "content": "x", "force": true}),
        )
        .await;
        assert!(!r.is_error);
        assert_eq!(std::fs::read_to_string(&target).unwrap(), "x");
    }

    #[tokio::test]
    async fn refuses_dotdot_traversal_that_lexically_escapes_cwd() {
        let dir = tempfile::tempdir().unwrap();
        let target = dir.path().join("../escaped.txt");

        let r = write_file(
            dir.path(),
            serde_json::json!({"path": "../escaped.txt", "content": "x"}),
        )
        .await;
        assert!(r.is_error, "must refuse, got: {}", r.output);
        assert!(r.output.contains("outside the working directory"));
        assert!(!target.exists());

        // Inside-cwd `..` that resolves back inside must NOT be blocked.
        let r = write_file(
            dir.path(),
            serde_json::json!({"path": "sub/../inside.txt", "content": "x"}),
        )
        .await;
        assert!(!r.is_error);
        assert!(dir.path().join("inside.txt").exists());
    }

    #[tokio::test]
    async fn creates_missing_parent_directories() {
        let dir = tempfile::tempdir().unwrap();
        let r = write_file(
            dir.path(),
            serde_json::json!({"path": "a/b/c.txt", "content": "deep"}),
        )
        .await;
        assert!(!r.is_error);
        assert_eq!(
            std::fs::read_to_string(dir.path().join("a/b/c.txt")).unwrap(),
            "deep"
        );
    }
}
