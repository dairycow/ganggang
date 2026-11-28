//! What a session records about time: the server's timings on an
//! assistant entry, and how long a tool ran on its result. Both keys are
//! optional, so these scripts pin what stays out as well: a provider that
//! reports no timings, a call that never ran, and files written before
//! either key existed.

use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::time::Duration;

use serde_json::{Value, json};

use super::super::fake::{FakeServer, text_response, tool_call_response};
use super::super::{
    Registry, SetFlagThenEcho, drive, drive_hooks, drive_streaming, drive_with_abort,
    drive_with_store, messages_of,
};
use crate::agent::hooks::{Hook, HookEvent, Hooks};
use crate::agent::session::io::{SessionStore, load};
use crate::agent::session::{Entry, Role};
use crate::agent::tools::{BoxFuture, Cancel, Tool, ToolResult, parse_args};
use crate::events::AgentEvent;
use crate::llm::types::Timings;

// ------------------------------------------------------------ test tools

/// Sleeps for its `ms` argument, then says so: a tool whose run time the
/// script chooses. `read_only` picks the dispatch path: a run of two or
/// more read-only calls goes to the concurrent path, anything else is
/// dispatched one call at a time. `peak` counts how many calls were in
/// flight at once, which is how a script knows which path it took.
struct Nap {
    read_only: bool,
    in_flight: Arc<AtomicUsize>,
    peak: Arc<AtomicUsize>,
}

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

    fn is_read_only(&self) -> bool {
        self.read_only
    }

    fn execute<'a>(&'a self, args: &'a Value, _cancel: &'a Cancel) -> BoxFuture<'a, ToolResult> {
        let in_flight = self.in_flight.clone();
        let peak = self.peak.clone();
        Box::pin(async move {
            let Ok(NapArgs { ms }) = parse_args::<NapArgs>(args) else {
                return ToolResult::err("invalid arguments".into());
            };
            let now = in_flight.fetch_add(1, Ordering::SeqCst) + 1;
            peak.fetch_max(now, Ordering::SeqCst);
            tokio::time::sleep(Duration::from_millis(ms)).await;
            in_flight.fetch_sub(1, Ordering::SeqCst);
            ToolResult::ok(format!("slept {ms}"))
        })
    }
}

/// A registry holding one [`Nap`], with the counter it updates.
struct Napped {
    registry: Registry,
    peak: Arc<AtomicUsize>,
}

fn nap_registry(read_only: bool) -> Napped {
    let in_flight = Arc::new(AtomicUsize::new(0));
    let peak = Arc::new(AtomicUsize::new(0));
    let mut registry = Registry::new();
    registry.register(Box::new(Nap {
        read_only,
        in_flight,
        peak: peak.clone(),
    }));
    Napped { registry, peak }
}

/// The `timings` object a Strata server reports: the nine keys the wire
/// type reads, plus two it does not.
fn wire_timings() -> Value {
    json!({
        "cache_n": 300,
        "prompt_n": 5,
        "prompt_ms": 218.2,
        "prompt_per_token_ms": 43.64,
        "prompt_per_second": 22.9,
        "predicted_n": 81,
        "predicted_ms": 1217.2,
        "predicted_per_token_ms": 15.027,
        "predicted_per_second": 66.5,
        "draft_n": 88,
        "draft_n_accepted": 51,
    })
}

/// How the wire `Timings` type serialises [`wire_timings`].
fn timings_as_serialised() -> Value {
    let wire: Timings = serde_json::from_value(wire_timings()).unwrap();
    serde_json::to_value(wire).unwrap()
}

/// One assistant text answer carrying `timings`.
fn timed_text_response(text: &str, timings: Value) -> String {
    json!({
        "choices": [{
            "message": {"role": "assistant", "content": text},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        "timings": timings,
    })
    .to_string()
}

/// One assistant tool call carrying `timings`.
fn timed_tool_call_response(id: &str, name: &str, args: &str, timings: Value) -> String {
    json!({
        "choices": [{
            "message": {
                "role": "assistant",
                "content": null,
                "tool_calls": [
                    {"id": id, "type": "function", "function": {"name": name, "arguments": args}}
                ],
            },
            "finish_reason": "tool_calls",
        }],
        "usage": {"prompt_tokens": 20, "completion_tokens": 8, "total_tokens": 28},
        "timings": timings,
    })
    .to_string()
}

/// A streamed text answer (Strata's shape: role echo, text, finish, then
/// a chunk carrying `usage` and, when given, `timings`).
fn sse_text_stream(timings: Option<Value>) -> String {
    let mut out = String::from(": keep-alive\n\n");
    for event in [
        json!({"choices":[{"index":0,"delta":{"role":"assistant","content":""},"finish_reason":null}]}),
        json!({"choices":[{"index":0,"delta":{"content":"hello"},"finish_reason":null}]}),
        json!({"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}),
    ] {
        out.push_str(&format!("data: {event}\n\n"));
    }
    let mut last =
        json!({"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15}});
    if let Some(timings) = timings {
        last["timings"] = timings;
    }
    out.push_str(&format!("data: {last}\n\ndata: [DONE]\n\n"));
    out
}

fn deny_hook() -> Hooks {
    Hooks::new(vec![Hook {
        event: HookEvent::PreTool,
        tools: None,
        command: r#"printf '{"decision":"deny","reason":"nope"}'"#.to_string(),
        timeout_secs: 10,
        fail_closed: false,
    }])
}

fn entry_json(entry: &Entry) -> Value {
    serde_json::to_value(entry).expect("an entry serialises")
}

/// The assistant entries. A file may hold a compaction entry too, which
/// is no message: it is skipped, as it is by the helpers below.
fn assistant_entries(entries: &[Entry]) -> Vec<&Entry> {
    entries
        .iter()
        .filter(
            |entry| matches!(entry, Entry::Message { message, .. } if message.role == Role::Assistant),
        )
        .collect()
}

/// The session lines of the tool results, in the order the loop wrote
/// them.
fn result_lines(entries: &[Entry]) -> Vec<Value> {
    entries
        .iter()
        .filter_map(|entry| match entry {
            Entry::Message { message, .. } if message.role == Role::ToolResult => {
                Some(entry_json(entry))
            }
            _ => None,
        })
        .collect()
}

fn call_ids(lines: &[Value]) -> Vec<&str> {
    lines
        .iter()
        .map(|line| {
            line["message"]["tool_call_id"]
                .as_str()
                .expect("a tool result")
        })
        .collect()
}

/// `duration_ms` of a tool result line, checked to read as milliseconds:
/// at least `floor`, and below `ceiling` — pass `10_000` where only the
/// sub-second sanity bound is wanted.
fn duration_ms(line: &Value, floor: u64, ceiling: u64) -> u64 {
    let ms = line["message"]["duration_ms"]
        .as_u64()
        .unwrap_or_else(|| panic!("no duration_ms on {line}"));
    assert!(
        (floor..ceiling).contains(&ms),
        "expected {floor}..{ceiling} ms, recorded as {ms} ms"
    );
    ms
}

fn assert_never_ran(line: &Value, error: &str) {
    assert_eq!(line["message"]["is_error"], true, "{line}");
    let content = line["message"]["content"].as_str().expect("a result");
    assert!(content.contains(error), "expected {error:?} in {content:?}");
    assert!(
        line["message"].get("duration_ms").is_none(),
        "a call that never ran records no duration: {line}"
    );
}

// ----------------------------------------------------------------- scripts

/// The server's timings are the assistant entry's, with the same numbers,
/// exactly as the wire type serialises them.
#[tokio::test]
async fn server_timings_land_on_the_assistant_entry() {
    let server = FakeServer::spawn(vec![timed_text_response("hello", wire_timings())]);

    let (result, entries, _) = drive(&server.base_url, Registry::new(), "hi").await;

    assert!(result.is_ok(), "{result:?}");
    let line = entry_json(assistant_entries(&entries)[0]);
    assert_eq!(line["message"]["timings"], timings_as_serialised());
    // The numbers themselves, not only the shape.
    assert_eq!(line["message"]["timings"]["cache_n"], 300);
    assert_eq!(line["message"]["timings"]["prompt_ms"], 218.2);
    assert_eq!(line["message"]["timings"]["predicted_ms"], 1217.2);
    assert_eq!(line["message"]["timings"]["draft_n_accepted"], 51);
    // Keys the wire type does not read are not carried into the session.
    assert!(
        line["message"]["timings"]
            .get("prompt_per_token_ms")
            .is_none()
    );
    assert_eq!(
        messages_of(assistant_entries(&entries)[0]).timings,
        Some(serde_json::from_value(wire_timings()).unwrap())
    );
}

/// Real use streams, so the streamed path records the timings too.
#[tokio::test]
async fn streamed_timings_land_on_the_assistant_entry_too() {
    let server = FakeServer::spawn_sse(vec![sse_text_stream(Some(wire_timings()))]);

    let (result, entries, _) = drive_streaming(&server.base_url, Registry::new(), "hi", true).await;

    assert!(result.is_ok(), "{result:?}");
    let line = entry_json(assistant_entries(&entries)[0]);
    assert_eq!(line["message"]["timings"], timings_as_serialised());
}

/// A provider that reports no timings (a cloud one) leaves the key out,
/// on either path.
#[tokio::test]
async fn a_response_without_timings_leaves_the_key_out() {
    let plain = FakeServer::spawn(vec![text_response("hello")]);
    let streamed = FakeServer::spawn_sse(vec![sse_text_stream(None)]);

    let (result, entries, _) = drive(&plain.base_url, Registry::new(), "hi").await;
    assert!(result.is_ok(), "{result:?}");
    let line = entry_json(assistant_entries(&entries)[0]);
    assert!(line["message"].get("timings").is_none(), "{line}");
    assert_eq!(messages_of(assistant_entries(&entries)[0]).timings, None);

    let (result, entries, _) =
        drive_streaming(&streamed.base_url, Registry::new(), "hi", true).await;
    assert!(result.is_ok(), "{result:?}");
    let line = entry_json(assistant_entries(&entries)[0]);
    assert!(line["message"].get("timings").is_none(), "{line}");
}

/// Two calls to a tool that is not read-only run one after the other.
/// Each result records how long its own call took.
#[tokio::test]
async fn a_tool_records_its_duration_on_the_sequential_path() {
    let server = FakeServer::spawn(vec![
        tool_call_response(&[
            ("call_1", "nap", r#"{"ms":60}"#),
            ("call_2", "nap", r#"{"ms":60}"#),
        ]),
        text_response("done"),
    ]);
    let napped = nap_registry(false);

    let (result, entries, _) = drive(&server.base_url, napped.registry, "wait").await;

    assert!(result.is_ok(), "{result:?}");
    assert_eq!(
        napped.peak.load(Ordering::SeqCst),
        1,
        "the calls ran one at a time"
    );
    let lines = result_lines(&entries);
    assert_eq!(
        call_ids(&lines),
        ["call_1", "call_2"],
        "results in call order"
    );
    assert_eq!(lines[0]["message"]["content"], "slept 60");
    assert_eq!(lines[1]["message"]["content"], "slept 60");
    duration_ms(&lines[0], 40, 10_000);
    duration_ms(&lines[1], 40, 10_000);
}

/// Two read-only calls run together. The results still come back in call
/// order, and each carries its own call's time: the short call does not
/// borrow the long one's.
#[tokio::test]
async fn a_tool_records_its_duration_on_the_concurrent_path() {
    let server = FakeServer::spawn(vec![
        tool_call_response(&[
            ("call_1", "nap", r#"{"ms":60}"#),
            ("call_2", "nap", r#"{"ms":300}"#),
        ]),
        text_response("done"),
    ]);
    let napped = nap_registry(true);

    let (result, entries, _) = drive(&server.base_url, napped.registry, "wait").await;

    assert!(result.is_ok(), "{result:?}");
    assert_eq!(
        napped.peak.load(Ordering::SeqCst),
        2,
        "the calls ran together"
    );
    let lines = result_lines(&entries);
    assert_eq!(
        call_ids(&lines),
        ["call_1", "call_2"],
        "results in call order"
    );
    assert_eq!(lines[0]["message"]["content"], "slept 60");
    assert_eq!(lines[1]["message"]["content"], "slept 300");
    // The short call is bounded above, under the long one's floor: a
    // regression charging the batch's total to each call fails here.
    duration_ms(&lines[0], 40, 180);
    duration_ms(&lines[1], 200, 10_000);
}

/// An unknown tool, arguments that were not JSON, and a rejected
/// parameter are all answered without running anything, so none of the
/// results has a duration.
#[tokio::test]
async fn a_call_that_never_ran_records_no_duration() {
    let server = FakeServer::spawn(vec![
        tool_call_response(&[
            ("call_1", "ghost", r#"{}"#),
            ("call_2", "nap", "{not json"),
            ("call_3", "nap", r#"{"ms":60,"extra":1}"#),
        ]),
        text_response("done"),
    ]);
    let napped = nap_registry(false);

    let (result, entries, _) = drive(&server.base_url, napped.registry, "try things").await;

    assert!(result.is_ok(), "{result:?}");
    assert_eq!(napped.peak.load(Ordering::SeqCst), 0, "nothing ran");
    let lines = result_lines(&entries);
    assert_eq!(call_ids(&lines), ["call_1", "call_2", "call_3"]);
    assert_never_ran(&lines[0], "unknown tool: ghost");
    assert_never_ran(&lines[1], "not valid JSON");
    assert_never_ran(&lines[2], "unknown parameter");
    // Nor does the assistant entry that asked for them report timings.
    let asking = entry_json(assistant_entries(&entries)[0]);
    assert!(asking["message"].get("timings").is_none(), "{asking}");
}

/// A `pre_tool` deny answers the call before it runs, on the concurrent
/// path as on the sequential one: no duration.
#[tokio::test]
async fn a_call_denied_by_a_pre_tool_hook_records_no_duration() {
    let server = FakeServer::spawn(vec![
        tool_call_response(&[
            ("call_1", "nap", r#"{"ms":60}"#),
            ("call_2", "nap", r#"{"ms":60}"#),
        ]),
        text_response("done"),
    ]);
    let napped = nap_registry(true);

    let (result, entries, _) =
        drive_hooks(&server.base_url, napped.registry, "wait", deny_hook()).await;

    assert!(result.is_ok(), "{result:?}");
    assert_eq!(
        napped.peak.load(Ordering::SeqCst),
        0,
        "a denied call never runs"
    );
    let lines = result_lines(&entries);
    assert_eq!(call_ids(&lines), ["call_1", "call_2"]);
    assert_never_ran(&lines[0], "denied by pre_tool hook: nope");
    assert_never_ran(&lines[1], "denied by pre_tool hook: nope");
}

/// The boundary of the rule. A stop request that lands while a call is
/// running leaves that call timed (it did run, for as long as it ran);
/// the calls after it never started, so they are not.
#[tokio::test]
async fn a_call_aborted_before_it_ran_records_no_duration() {
    let server = FakeServer::spawn(vec![tool_call_response(&[
        ("call_1", "echo", r#"{"text":"first"}"#),
        ("call_2", "echo", r#"{"text":"second"}"#),
    ])]);
    let mut registry = Registry::new();
    let abort = Arc::new(AtomicBool::new(false));
    registry.register(Box::new(SetFlagThenEcho(abort.clone())));

    let (result, entries, events) =
        drive_with_abort(&server.base_url, registry, "two things", abort).await;

    assert!(result.is_ok(), "{result:?}");
    assert!(
        events.iter().any(|e| matches!(e, AgentEvent::RunAborted)),
        "the run ended with the abort shape"
    );
    let lines = result_lines(&entries);
    assert_eq!(call_ids(&lines), ["call_1", "call_2"]);
    assert_eq!(lines[0]["message"]["content"], "first");
    assert!(
        lines[0]["message"]["duration_ms"].is_u64(),
        "the call that ran is timed: {lines:?}"
    );
    assert_never_ran(&lines[1], "aborted before execution");
}

/// A file from before either key existed loads with both fields `None`,
/// and writing it back adds neither. A line that carries them keeps them.
#[test]
fn a_session_written_before_timings_loads_with_both_fields_absent() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("golden.jsonl");
    std::fs::write(
        &path,
        include_str!("../../../../../fixtures/session_golden.jsonl"),
    )
    .unwrap();

    let (_, entries, warnings) = load(&path).unwrap();
    assert!(warnings.is_empty(), "{warnings:?}");
    // The header is not an entry: seven entries follow it.
    assert_eq!(entries.len(), 7);
    for entry in &entries {
        if let Entry::Message { message, .. } = entry {
            assert_eq!(message.timings, None, "{entry:?}");
            assert_eq!(message.duration_ms, None, "{entry:?}");
        }
        assert!(
            !serde_json::to_string(entry)
                .unwrap()
                .contains("duration_ms"),
            "a re-written line gains no key"
        );
    }
    assert_eq!(assistant_entries(&entries).len(), 3);
    assert_eq!(result_lines(&entries).len(), 2);

    // An older shape still: no `usage`, no `is_error`.
    let old: Entry = serde_json::from_str(
        r#"{"type":"message","id":"t1","parentId":"a1","timestamp":"2026-11-22T08:14:06Z",
            "message":{"role":"tool_result","content":"96 lines","tool_call_id":"call_1"}}"#,
    )
    .unwrap();
    let Entry::Message { message, .. } = &old else {
        panic!("a message entry");
    };
    assert_eq!(message.duration_ms, None);
    assert_eq!(message.timings, None);

    // A line that carries both keys reads them back.
    let timed: Entry = serde_json::from_str(
        r#"{"type":"message","id":"a2","timestamp":"2026-11-22T08:14:09Z",
            "message":{"role":"assistant","content":"fixed",
                       "timings":{"cache_n":300,"prompt_n":5,"prompt_ms":218.2}}}"#,
    )
    .unwrap();
    let Entry::Message { message, .. } = &timed else {
        panic!("a message entry");
    };
    assert_eq!(message.timings.as_ref().and_then(|t| t.cache_n), Some(300));
    let slow: Entry = serde_json::from_str(
        r#"{"type":"message","id":"t2","timestamp":"2026-11-22T08:14:10Z",
            "message":{"role":"tool_result","content":"out","tool_call_id":"call_2",
                       "duration_ms":1234}}"#,
    )
    .unwrap();
    let Entry::Message { message, .. } = &slow else {
        panic!("a message entry");
    };
    assert_eq!(message.duration_ms, Some(1234));
    assert_eq!(entry_json(&slow)["message"]["duration_ms"], 1234);
}

/// End to end, on disk: the session file carries both keys, and replay
/// sends neither back to the server.
#[tokio::test]
async fn the_session_file_carries_both_keys_and_replay_carries_neither() {
    let server = FakeServer::spawn(vec![
        timed_tool_call_response("call_1", "nap", r#"{"ms":60}"#, wire_timings()),
        text_response("done"),
    ]);
    let napped = nap_registry(false);
    let root = tempfile::tempdir().unwrap();
    let cwd = tempfile::tempdir().unwrap();
    let store = SessionStore::create_under(root.path(), cwd.path(), "fake-model").unwrap();
    let path = store.path().to_path_buf();

    let (result, _, _) = drive_with_store(
        &server.base_url,
        napped.registry,
        "wait",
        Arc::new(AtomicBool::new(false)),
        Some(store),
    )
    .await;

    assert!(result.is_ok(), "{result:?}");
    let lines: Vec<Value> = std::fs::read_to_string(&path)
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).expect("the file holds JSON lines"))
        .collect();
    // header, user, assistant, tool_result, assistant
    assert_eq!(lines.len(), 5);
    assert_eq!(lines[1]["message"].get("timings"), None);
    assert_eq!(lines[2]["message"]["timings"], timings_as_serialised());
    duration_ms(&lines[3], 40, 10_000);
    assert!(
        lines[4]["message"].get("timings").is_none(),
        "the second response reported none"
    );

    let requests = server.requests.lock().unwrap().clone();
    assert_eq!(requests.len(), 2);
    let replayed = requests[1]["messages"].to_string();
    assert!(
        !replayed.contains("duration_ms") && !replayed.contains("\"timings\""),
        "replay sends the server neither key: {replayed}"
    );
}
