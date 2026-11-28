//! The synthetic session the request benches share: about 1,200
//! entries with about 2.4 MB of text, grown from a seeded LCG so it
//! is identical on every run and machine.

use serde_json::json;

use super::super::messages_of;
use super::call;
use crate::agent::session::{Entry, Message, Role, ToolCall, Usage};

/// About this many entries in the synthetic session.
const TARGET_ENTRIES: usize = 1_200;
/// The most one tool result holds: a `read` page.
const PAGE_BYTES: usize = 24 * 1024;

/// A numerical-recipes LCG: the same sequence on every platform, so the
/// synthetic session is identical wherever the benches run.
struct Lcg(u64);

impl Lcg {
    /// A number in `lo..=hi`.
    fn between(&mut self, lo: usize, hi: usize) -> usize {
        self.0 = self
            .0
            .wrapping_mul(6_364_136_223_846_793_005)
            .wrapping_add(1_442_695_040_888_963_407);
        lo + ((self.0 >> 33) as usize) % (hi - lo + 1)
    }
}

/// Code-like words, quotes and braces included, so the text costs JSON
/// escaping what real tool output does.
const WORDS: [&str; 16] = [
    "fn",
    "let",
    "mut",
    "entries",
    "message",
    "\"role\":",
    "//",
    "pub",
    "async",
    "await",
    "self",
    "return",
    "if",
    "{",
    "}",
    "->",
];

/// Up to `len` bytes of code-like lines, about twelve words each.
fn lines(rng: &mut Lcg, len: usize) -> String {
    let mut text = String::with_capacity(len);
    while text.len() < len {
        let mut line = String::new();
        for word in 0..12 {
            if word > 0 {
                line.push(' ');
            }
            line.push_str(WORDS[rng.between(0, WORDS.len() - 1)]);
        }
        line.push('\n');
        if !text.is_empty() && text.len() + line.len() > len {
            break;
        }
        text.push_str(&line);
    }
    text
}

/// The calls the synthetic assistant makes, with arguments the size real
/// ones have.
const CALLS: [(&str, &str); 5] = [
    (
        "read",
        r#"{"path":"src/agent/loop_.rs","offset":120,"limit":80}"#,
    ),
    (
        "grep",
        r#"{"pattern":"fn parse","path":"src/agent","glob":"*.rs"}"#,
    ),
    ("find", r#"{"pattern":"*.rs","path":"src/agent/tools"}"#),
    (
        "edit",
        r#"{"path":"src/agent/session.rs","old_string":"fn to_wire"}"#,
    ),
    (
        "bash",
        r#"{"command":"cargo test --quiet 2>&1 | tail -20"}"#,
    ),
];

/// A message with no calls, usage or reasoning: what a user turn is. Read
/// through serde, as a session file is, so a field `Message` gains with a
/// default needs no change here.
fn message(role: Role, content: Option<String>) -> Message {
    serde_json::from_value(json!({"role": role, "content": content})).unwrap()
}

/// The text a message carries: content, reasoning, and the arguments of
/// its calls.
fn text_len(message: &Message) -> usize {
    message.content.as_deref().map_or(0, |c| c.len())
        + message.reasoning.as_deref().map_or(0, |r| r.len())
        + message
            .tool_calls
            .iter()
            .map(|c| c.args.to_string().len())
            .sum::<usize>()
}

/// The text a session carries, counted as [`text_len`] does.
pub(super) fn text_bytes(entries: &[Entry]) -> usize {
    entries
        .iter()
        .filter_map(|entry| match entry {
            Entry::Message { message, .. } => Some(text_len(message)),
            Entry::Compaction { .. } | Entry::Error { .. } => None,
        })
        .sum()
}

/// Appends to a session: entries chain to their predecessor, and the
/// text total grows with each message so usage can follow the context.
struct SessionBuilder<'a> {
    entries: &'a mut Vec<Entry>,
    rng: Lcg,
    text: usize,
    calls: usize,
}

impl SessionBuilder<'_> {
    fn push(&mut self, message: Message) {
        let index = self.entries.len();
        self.text += text_len(&message);
        self.entries.push(Entry::Message {
            id: format!("{index:08x}"),
            parent_id: (index > 0).then(|| format!("{:08x}", index - 1)),
            timestamp: format!(
                "2026-11-26T{:02}:{:02}:{:02}Z",
                index / 3600,
                index / 60 % 60,
                index % 60
            ),
            message,
        });
    }

    /// `lo..=hi` bytes of filler.
    fn filler(&mut self, lo: usize, hi: usize) -> String {
        let len = self.rng.between(lo, hi);
        lines(&mut self.rng, len)
    }

    /// A result per call, sized like real ones: mostly small, some a few
    /// KB, a few a whole `read` page.
    fn results(&mut self, calls: &[ToolCall]) {
        for call in calls {
            let len = match self.rng.between(0, 99) {
                0..=71 => self.rng.between(60, 900),
                72..=91 => self.rng.between(2_000, 6_000),
                _ => self.rng.between(16_000, PAGE_BYTES),
            };
            let content = Some(lines(&mut self.rng, len));
            self.push(Message {
                tool_call_id: Some(call.id.clone()),
                ..message(Role::ToolResult, content)
            });
        }
    }
}

/// The synthetic session: about 1,200 entries with about 2.4 MB of text,
/// the shape a long agentic run leaves behind. A round is a short user
/// turn, then two to six assistant turns that each make one to four tool
/// calls, with a result per call. Assistant entries carry usage that
/// grows with the context, and the session ends on a tool batch: the
/// state in which the loop checks whether to compact.
pub(super) fn synthetic_session() -> Vec<Entry> {
    let mut entries = Vec::with_capacity(TARGET_ENTRIES + 16);
    let mut session = SessionBuilder {
        entries: &mut entries,
        rng: Lcg(0x5eed_1234_5678),
        text: 0,
        calls: 0,
    };
    while session.entries.len() < TARGET_ENTRIES {
        let prompt = Some(session.filler(60, 400));
        session.push(message(Role::User, prompt));
        for _ in 0..session.rng.between(2, 6) {
            let calls: Vec<ToolCall> = (0..session.rng.between(1, 4))
                .map(|_| {
                    let (name, args) = CALLS[session.rng.between(0, CALLS.len() - 1)];
                    session.calls += 1;
                    call(
                        format!("call_{}", session.calls),
                        name,
                        serde_json::from_str(args).unwrap(),
                    )
                })
                .collect();
            let reasoning = (session.rng.between(0, 99) < 60).then(|| session.filler(200, 2_000));
            let prompt_tokens = (session.text / 4) as u32;
            let args_bytes: usize = calls.iter().map(|c| c.args.to_string().len()).sum();
            let completion_tokens = 8 + (args_bytes / 4) as u32;
            session.push(Message {
                tool_calls: calls.clone(),
                usage: Some(Usage {
                    prompt_tokens,
                    completion_tokens,
                    total_tokens: prompt_tokens + completion_tokens,
                    reasoning_tokens: None,
                    cache_read_tokens: 0,
                }),
                reasoning,
                ..message(Role::Assistant, None)
            });
            session.results(&calls);
            if session.entries.len() >= TARGET_ENTRIES {
                break;
            }
        }
    }
    entries
}

/// The fixture is what the benches say it is, the same every time, and

#[test]
fn synthetic_session_matches_its_description() {
    let entries = synthetic_session();
    let messages: Vec<&Message> = entries.iter().map(messages_of).collect();
    let results: Vec<&Message> = messages
        .iter()
        .filter(|m| m.role == Role::ToolResult)
        .copied()
        .collect();
    let bytes = text_bytes(&entries);
    let largest = results
        .iter()
        .filter_map(|m| m.content.as_deref())
        .map(str::len)
        .max()
        .unwrap_or_default();
    let asked: Vec<&str> = messages
        .iter()
        .flat_map(|m| m.tool_calls.iter().map(|c| c.id.as_str()))
        .collect();
    let answered: Vec<&str> = results
        .iter()
        .filter_map(|m| m.tool_call_id.as_deref())
        .collect();

    assert_eq!(text_bytes(&synthetic_session()), bytes, "not deterministic");
    assert!((TARGET_ENTRIES..TARGET_ENTRIES + 16).contains(&messages.len()));
    assert!((2_300_000..=2_500_000).contains(&bytes), "{bytes} bytes");
    assert!((16_000..=PAGE_BYTES).contains(&largest), "{largest} B");
    assert_eq!(asked, answered, "every call has its result, in order");
}
