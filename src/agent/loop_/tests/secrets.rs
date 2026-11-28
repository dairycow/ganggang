//! Scripted-model tests for secret hygiene in the loop: the prompt and a
//! recorded error go into the session redacted, the request carries the
//! redacted prompt, and a tool result is redacted before it is recorded.

use std::sync::Arc;
use std::sync::atomic::AtomicBool;

use serde_json::json;

use super::fake::{FakeServer, text_response, tool_call_response};
use super::{Echo, messages_of};
use crate::agent::Agent;
use crate::agent::session::Role;
use crate::agent::tools::Registry;
use crate::llm::client::LlmClient;
use crate::secrets::{Redactor, test_redactor};

const SECRET: &str = "ghp_abcdefghijklmnop";

fn redactor() -> Redactor {
    test_redactor(&std::env::temp_dir(), &[("GITHUB_TOKEN", SECRET)])
}

fn agent(base_url: &str, registry: Registry, redactor: Redactor) -> Agent {
    Agent::new(
        LlmClient::new(base_url).unwrap(),
        registry,
        "fake-model".into(),
        512,
        Arc::new(AtomicBool::new(false)),
        std::env::temp_dir(),
        None,
        false,
        131_072,
        Default::default(),
    )
    .with_redactor(Arc::new(redactor))
}

/// Run `agent` on `input` to the end, draining its events as the loop
/// emits them, and hand the agent back.
async fn run(mut agent: Agent, input: &str) -> (anyhow::Result<()>, Agent) {
    let input = input.to_string();
    let (mut tx, mut rx) = tokio::sync::mpsc::channel(128);
    let handle = tokio::spawn(async move {
        let result = agent.run(input.to_string(), &mut tx).await;
        (result, agent)
    });
    while rx.recv().await.is_some() {}
    handle.await.unwrap()
}

/// A prompt carrying a harvested secret is recorded and sent redacted: the
/// session file and the provider both see the placeholder.
#[tokio::test]
async fn the_prompt_is_recorded_and_sent_redacted() {
    let server = FakeServer::spawn(vec![text_response("done")]);
    let (result, agent) = run(
        agent(&server.base_url, Registry::new(), redactor()),
        &format!("my token is {SECRET}, why 401?"),
    )
    .await;

    assert!(result.is_ok());
    let entries = agent.entries();
    assert_eq!(
        messages_of(&entries[0]).content.as_deref(),
        Some("my token is [redacted:GITHUB_TOKEN], why 401?")
    );
    assert_eq!(messages_of(&entries[1]).content.as_deref(), Some("done"));
    let requests = server.requests.lock().unwrap();
    assert_eq!(
        requests[0]["messages"][1]["content"],
        json!("my token is [redacted:GITHUB_TOKEN], why 401?")
    );
}

/// Without the run's redactor, as before, the prompt is recorded as given.
#[tokio::test]
async fn an_agent_without_a_redactor_records_the_prompt_as_given() {
    let server = FakeServer::spawn(vec![text_response("done")]);
    let (result, agent) = run(
        agent(&server.base_url, Registry::new(), Redactor::empty()),
        &format!("my token is {SECRET}"),
    )
    .await;

    assert!(result.is_ok());
    assert_eq!(
        messages_of(&agent.entries()[0]).content.as_deref(),
        Some(format!("my token is {SECRET}").as_str())
    );
}

/// A tool result is redacted before the loop records it, and the next
/// request carries the redacted text.
#[tokio::test]
async fn a_tool_result_is_recorded_redacted() {
    let server = FakeServer::spawn(vec![
        tool_call_response(&[("call_1", "echo", &format!(r#"{{"text":"token {SECRET}"}}"#))]),
        text_response("done"),
    ]);
    let mut registry = Registry::new().with_redactor(Arc::new(redactor()));
    registry.register(Box::new(Echo));
    let (result, agent) = run(agent(&server.base_url, registry, Redactor::empty()), "hi").await;

    assert!(result.is_ok());
    let result = messages_of(&agent.entries()[2]);
    assert_eq!(result.role, Role::ToolResult);
    assert_eq!(
        result.content.as_deref(),
        Some("token [redacted:GITHUB_TOKEN]")
    );
    let requests = server.requests.lock().unwrap();
    assert_eq!(
        requests[1]["messages"][3]["content"],
        json!("token [redacted:GITHUB_TOKEN]")
    );
}

/// The error that ends a run is recorded redacted too.
#[tokio::test]
async fn a_recorded_error_is_redacted() {
    let server = FakeServer::spawn(vec![text_response("done")]);
    let mut agent = agent(&server.base_url, Registry::new(), redactor());

    agent
        .push_error(&format!("request failed with token {SECRET}"))
        .unwrap();

    match agent.entries().last() {
        Some(crate::agent::session::Entry::Error { error, .. }) => {
            assert_eq!(error, "request failed with token [redacted:GITHUB_TOKEN]");
        }
        other => panic!("an error entry, got {other:?}"),
    }
}
