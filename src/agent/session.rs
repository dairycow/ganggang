//! Session entries: the persisted, replayable history the agent owns.
//!
//! The wire types in [`crate::llm::types`] mirror an external protocol and
//! stay loose. These domain types are the internal source of truth and stay
//! strict: roles are an enum, tool arguments are parsed JSON. All conversion
//! happens in [`to_wire`] / [`from_response`] (M2.3) so provider-shape
//! knowledge never spreads past this module. The one deliberate exception
//! is [`Message::timings`], which keeps the wire `Timings` as the server
//! sent them, for the session file alone.

use std::collections::HashMap;

use anyhow::Context;
use serde::{Deserialize, Serialize};
use serde_json::Value;

pub mod io;

use crate::llm::types::{ChatMessage, ChatResponse, Timings, ToolCall as WireToolCall};

/// One entry in a session file. `parentId` chains entries linearly today;
/// the field exists from day one so tree navigation can be added later
/// without a format migration.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum Entry {
    Message {
        id: String,
        #[serde(rename = "parentId")]
        parent_id: Option<String>,
        timestamp: String,
        message: Message,
    },
    /// Appended by compaction (M6). The file keeps every raw entry; replay
    /// starts at `firstKeptId` with `summary` in front.
    Compaction {
        id: String,
        #[serde(rename = "parentId")]
        parent_id: Option<String>,
        timestamp: String,
        summary: String,
        #[serde(rename = "firstKeptId")]
        first_kept_id: String,
    },
    /// The error that ended a run, appended so the file says why the
    /// history stops where it does. A diagnostic for the human: it is never
    /// sent to the model and counts for no context.
    Error {
        id: String,
        #[serde(rename = "parentId")]
        parent_id: Option<String>,
        timestamp: String,
        error: String,
    },
}

/// Domain message: strict where the wire is loose.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Message {
    pub role: Role,
    pub content: Option<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub tool_calls: Vec<ToolCall>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tool_call_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub usage: Option<Usage>,
    #[serde(default, skip_serializing_if = "is_false")]
    pub is_error: bool,
    /// Thinking the model did before this message (`reasoning_content`,
    /// M7.3). Persisted when non-empty and replayed according to
    /// [`ReplayReasoning`].
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reasoning: Option<String>,
    /// Inference timings the server reported for this assistant turn
    /// (`timings` on the response), kept as the wire type so the session
    /// line carries the server's numbers as it sent them. A local Strata
    /// server reports them; a provider that reports none leaves the key
    /// absent. Never sent back to the server: [`to_wire`] does not read it.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub timings: Option<Timings>,
    /// Wall-clock milliseconds of the tool call this result answers. Set
    /// whenever the tool ran, including a run the user's stop request cut
    /// short. A call answered without running (denied by a `pre_tool`
    /// hook, aborted before execution, an unknown tool, invalid arguments)
    /// leaves it absent.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub duration_ms: Option<u64>,
}

/// Domain role. The file format keeps `tool_result` distinct from the
/// provider's `"tool"` role; the mapping lives in `to_wire`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Role {
    User,
    Assistant,
    ToolResult,
}

/// A tool call the assistant made, with arguments already parsed.
///
/// `args_error` is set when the provider's argument string was not valid
/// JSON: `args` is then an empty object and dispatch refuses the call.
/// Persisted so a replayed session explains itself.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ToolCall {
    pub id: String,
    pub name: String,
    pub args: Value,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub args_error: Option<String>,
}

/// How assistant thinking (`reasoning_content`) is replayed on subsequent
/// requests.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub enum ReplayReasoning {
    /// Never replay `reasoning_content` (default for non-reasoning models).
    #[default]
    Never,
    /// Replay `reasoning_content` only for assistant turns since the last
    /// `Role::User` message (keeps KV prefix append-only within a tool-use
    /// turn, drops older thinking at user/compaction boundaries).
    Turn,
    /// Replay `reasoning_content` for all assistant turns in the active window.
    All,
}

impl ReplayReasoning {
    #[cfg_attr(not(test), allow(dead_code))]
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Never => "no",
            Self::Turn => "turn",
            Self::All => "yes",
        }
    }
}

impl<'de> serde::Deserialize<'de> for ReplayReasoning {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: serde::Deserializer<'de>,
    {
        struct Visitor;
        impl<'de> serde::de::Visitor<'de> for Visitor {
            type Value = ReplayReasoning;
            fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
                f.write_str("a boolean or one of \"never\", \"turn\", \"all\"")
            }
            fn visit_bool<E>(self, v: bool) -> Result<Self::Value, E> {
                Ok(if v {
                    ReplayReasoning::All
                } else {
                    ReplayReasoning::Never
                })
            }
            fn visit_str<E: serde::de::Error>(self, v: &str) -> Result<Self::Value, E> {
                match v.trim().to_ascii_lowercase().as_str() {
                    "never" | "none" | "off" => Ok(ReplayReasoning::Never),
                    "turn" => Ok(ReplayReasoning::Turn),
                    "all" | "always" => Ok(ReplayReasoning::All),
                    other => Err(E::custom(format!(
                        "invalid replay_reasoning {other:?}; expected boolean or \"never\", \"turn\", \"all\""
                    ))),
                }
            }
        }
        deserializer.deserialize_any(Visitor)
    }
}

/// Token usage recorded on assistant entries; the TUI footer totals these.
#[derive(Debug, Clone, Copy, Default, Serialize, Deserialize, PartialEq, Eq)]
pub struct Usage {
    #[serde(default)]
    pub prompt_tokens: u32,
    #[serde(default)]
    pub completion_tokens: u32,
    #[serde(default)]
    pub total_tokens: u32,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reasoning_tokens: Option<u32>,
    /// Cache-read tokens (prefix-cache hits), already folded into
    /// `prompt_tokens`; the footer's `CH NN%` cache hit rate divides this
    /// by the prompt tokens of the same entry.
    #[serde(default)]
    pub cache_read_tokens: u32,
}

/// Percentage of output tokens spent on thinking, if known from usage or
/// character ratio.
pub fn thinking_pct(message: &Message) -> Option<u8> {
    if let Some(u) = &message.usage
        && let Some(r) = u.reasoning_tokens.filter(|&r| r > 0)
        && u.completion_tokens > 0
    {
        return Some(((r as u64 * 100) / u.completion_tokens as u64).min(100) as u8);
    }
    let reason = message.reasoning.as_deref().filter(|r| !r.is_empty())?;
    let reason_chars = reason.chars().count();
    let out_chars = message.content.as_deref().map_or(0, |c| c.chars().count())
        + message
            .tool_calls
            .iter()
            .map(|c| c.args.to_string().chars().count())
            .sum::<usize>();
    let total = reason_chars + out_chars;
    if total == 0 {
        return None;
    }
    Some(((reason_chars * 100) / total).min(100) as u8)
}

fn is_false(b: &bool) -> bool {
    !*b
}

/// Entry ids are the first 8 hex chars of a uuid v4: short enough to read,
/// unique enough to never collide in a human-scale session.
pub fn new_entry_id() -> String {
    // `simple()` always renders the full 32 hex digits, so the slice is safe.
    uuid::Uuid::new_v4().simple().to_string()[..8].to_string()
}

/// ISO-8601 timestamp for session entries. Formatting a `now_utc` value
/// cannot fail (the error type only exists for out-of-range constructed
/// datetimes); the empty string is the never-taken fallback.
pub fn now_iso() -> String {
    use time::format_description::well_known::Rfc3339;
    time::OffsetDateTime::now_utc()
        .format(&Rfc3339)
        .unwrap_or_default()
}

/// The id of an entry, whatever variant it is — the parent of whatever
/// comes next in the linear chain.
pub(crate) fn last_entry_id(entry: &Entry) -> String {
    let (Entry::Message { id, .. } | Entry::Compaction { id, .. } | Entry::Error { id, .. }) =
        entry;
    id.clone()
}

/// Replay view of a session: entries → wire messages for the next request.
///
/// The LAST compaction governs (§14): its summary leads as a user note,
/// then the entries from `firstKeptId` onward replay in full. Raw entries
/// before the boundary stay in the file — only the replay view shrinks.
/// `firstKeptId` in gg-written files names a user message (or an assistant
/// boundary in single-prompt multi-turn runs); if a hand-edited file points
/// mid-span instead, replay snaps forward to the next user or assistant
/// message rather than orphaning a tool result from its call.
#[cfg_attr(not(test), allow(dead_code))]
pub fn to_wire(entries: &[Entry]) -> Vec<ChatMessage> {
    to_wire_with(entries, ReplayReasoning::Never)
}

pub fn to_wire_with(entries: &[Entry], replay_reasoning: ReplayReasoning) -> Vec<ChatMessage> {
    to_wire_with_notices(entries, replay_reasoning, &HashMap::new())
}

/// Replay view with per-entry notices folded in: a notice keyed by an entry
/// id rides the message that entry projects to, so a wrap-up nudge can be
/// replayed byte-identically on every later request (the KV prefix cache
/// stays append-only) while the session file never sees it.
pub fn to_wire_with_notices(
    entries: &[Entry],
    replay_reasoning: ReplayReasoning,
    notices: &HashMap<String, String>,
) -> Vec<ChatMessage> {
    wire_view(entries, replay_reasoning)
        .into_iter()
        .map(|(id, mut message)| {
            if let Some(notice) = notices.get(&id) {
                let existing = message.content.take().unwrap_or_default();
                message.content = Some(if existing.is_empty() {
                    notice.clone()
                } else {
                    format!("{existing}\n\n{notice}")
                });
            }
            message
        })
        .collect()
}

/// The id of the entry backing the last wire-projected message, when that
/// message is one a notice can ride (`"tool"` or `"user"`). `None` when the
/// last message is an assistant turn — the caller then adds its own.
pub fn last_noticeable_entry_id(entries: &[Entry]) -> Option<String> {
    let (id, role) = wire_view(entries, ReplayReasoning::Never)
        .last()
        .map(|(id, message)| (id.clone(), message.role.clone()))?;
    (role == "tool" || role == "user").then_some(id)
}

/// The replay view with each message tagged by the entry that produced it:
/// a compaction note is tagged with its compaction entry's id.
fn wire_view(entries: &[Entry], replay_reasoning: ReplayReasoning) -> Vec<(String, ChatMessage)> {
    let plain = |slice: &[Entry]| {
        let last_user_idx = slice.iter().rposition(
            |e| matches!(e, Entry::Message { message, .. } if message.role == Role::User),
        );
        slice
            .iter()
            .enumerate()
            .filter_map(|(i, entry)| match entry {
                Entry::Message { id, message, .. } => {
                    let include_reasoning = match replay_reasoning {
                        ReplayReasoning::Never => false,
                        ReplayReasoning::All => true,
                        ReplayReasoning::Turn => last_user_idx.is_none_or(|u| i > u),
                    };
                    Some((
                        id.clone(),
                        message_to_wire(message, replay_reasoning, include_reasoning),
                    ))
                }
                // Neither is a message: the compaction's note is built
                // around the kept span below, and an error entry is for the
                // human reading the file.
                Entry::Compaction { .. } | Entry::Error { .. } => None,
            })
            .collect::<Vec<_>>()
    };
    let Some(idx) = entries
        .iter()
        .rposition(|e| matches!(e, Entry::Compaction { .. }))
    else {
        return plain(entries);
    };
    let Entry::Compaction {
        id,
        summary,
        first_kept_id,
        ..
    } = &entries[idx]
    else {
        return plain(entries);
    };
    let Some(start) = entries
        .iter()
        .position(|e| last_entry_id(e) == *first_kept_id)
    else {
        // The boundary no longer resolves (hand-edited file): replay
        // everything rather than silently losing the tail.
        return plain(entries);
    };
    let kept = entries[start..]
        .iter()
        .position(|e| {
            matches!(
                e,
                Entry::Message { message, .. } if matches!(message.role, Role::User | Role::Assistant)
            )
        })
        .map(|offset| start + offset);
    let note_content = match kept {
        Some(offset)
            if matches!(
                &entries[offset],
                Entry::Message { message, .. } if message.role == Role::Assistant
            ) =>
        {
            let pinned = entries[..offset].iter().rev().find_map(|e| match e {
                Entry::Message { message, .. }
                    if message.role == Role::User
                        && message
                            .content
                            .as_deref()
                            .is_some_and(|c| !c.is_empty() && c != "[aborted by user]") =>
                {
                    message.content.as_deref()
                }
                _ => None,
            });
            match pinned {
                Some(req) => {
                    let req_capped = if req.chars().count() > 16_384 {
                        let cut: String = req.chars().take(16_384).collect();
                        format!("{cut}\n[truncated]")
                    } else {
                        req.to_string()
                    };
                    format!(
                        "[original user request]\n{req_capped}\n\n[conversation before this point was compacted]\n{summary}"
                    )
                }
                None => format!("[conversation before this point was compacted]\n{summary}"),
            }
        }
        _ => format!("[conversation before this point was compacted]\n{summary}"),
    };
    let note = ChatMessage {
        role: "user".to_string(),
        content: Some(note_content),
        ..ChatMessage::default()
    };
    match kept {
        Some(offset) => {
            let mut out = Vec::with_capacity(entries.len() - offset + 1);
            out.push((id.clone(), note));
            out.extend(plain(&entries[offset..]));
            out
        }
        // No user or assistant message at or after the boundary: the note
        // alone carries the context forward.
        None => vec![(id.clone(), note)],
    }
}

fn message_to_wire(
    m: &Message,
    replay_reasoning: ReplayReasoning,
    include_reasoning: bool,
) -> ChatMessage {
    let role = match m.role {
        Role::User => "user",
        Role::Assistant => "assistant",
        Role::ToolResult => "tool",
    };
    let reasoning_content = if include_reasoning && m.role == Role::Assistant {
        match replay_reasoning {
            ReplayReasoning::Never => None,
            ReplayReasoning::Turn => m.reasoning.clone().filter(|r| !r.is_empty()),
            ReplayReasoning::All => Some(m.reasoning.clone().unwrap_or_default()),
        }
    } else {
        None
    };
    ChatMessage {
        role: role.to_string(),
        content: m.content.clone(),
        tool_calls: m.tool_calls.iter().map(tool_call_to_wire).collect(),
        tool_call_id: m.tool_call_id.clone(),
        reasoning_content,
        reasoning: None,
        is_error: m.is_error,
    }
}

fn tool_call_to_wire(c: &ToolCall) -> WireToolCall {
    WireToolCall::function(
        c.id.clone(),
        c.name.clone(),
        // Serializing a `Value` that came from `serde_json` cannot fail;
        // the empty string is the never-taken fallback.
        serde_json::to_string(&c.args).unwrap_or_default(),
    )
}

/// Record a provider response as a domain message.
///
/// Returns the message plus warnings for anything degraded but survivable
/// (unparseable tool arguments). An `Err` means the response was unusable
/// and the run cannot continue.
pub fn from_response(resp: ChatResponse) -> anyhow::Result<(Message, Vec<String>)> {
    let choice = resp
        .choices
        .into_iter()
        .next()
        .context("provider returned no choices")?;
    let wire = choice.message;

    let mut warnings = Vec::new();
    let tool_calls = wire
        .tool_calls
        .iter()
        .map(|c| {
            let (args, args_error) = parse_arguments(&c.function.arguments);
            if let Some(detail) = &args_error {
                warnings.push(format!("tool arguments were not valid JSON: {detail}"));
            }
            ToolCall {
                id: c.id.clone(),
                name: c.function.name.clone(),
                args,
                args_error,
            }
        })
        .collect();

    let message = Message {
        role: Role::Assistant,
        content: wire.content,
        tool_calls,
        tool_call_id: None,
        usage: resp.usage.map(|u| {
            let reasoning_tokens = u.effective_reasoning_tokens();
            Usage {
                prompt_tokens: u.prompt_tokens,
                completion_tokens: u.completion_tokens,
                total_tokens: u.total_tokens,
                reasoning_tokens,
                cache_read_tokens: u.effective_cache_read_tokens(resp.timings.as_ref()),
            }
        }),
        is_error: false,
        reasoning: wire
            .reasoning_content
            .or(wire.reasoning)
            .filter(|r| !r.is_empty()),
        timings: resp.timings,
        duration_ms: None,
    };
    Ok((message, warnings))
}

/// Parse the JSON-in-a-string tool arguments once, at the boundary.
/// An empty string is the provider's way of saying "no arguments". Malformed
/// JSON yields empty args plus the parse detail; dispatch turns that into a
/// retryable error result for the model instead of a dead run.
fn parse_arguments(raw: &str) -> (Value, Option<String>) {
    if raw.trim().is_empty() {
        return (Value::Object(serde_json::Map::new()), None);
    }
    match serde_json::from_str(raw) {
        Ok(v) => (v, None),
        Err(e) => {
            // The excerpt is echoed into events and the transcript; cap it.
            let excerpt: String = raw.chars().take(200).collect();
            (
                Value::Object(serde_json::Map::new()),
                Some(format!("{e}: `{excerpt}`")),
            )
        }
    }
}

#[cfg(test)]
mod tests;
