//! `Debug` for the config types, with every API key printed as
//! `Some("[redacted]")`: a config in a panic message, a failing test or a
//! log must not carry a key. Nothing else is held back.

use std::fmt;

use super::{Config, EnvOverrides, FlatKeys};
use crate::config::providers::{Endpoint, ProviderConfig};

/// How a key prints: set or not, never the value.
fn key(api_key: &Option<String>) -> Option<&str> {
    api_key.as_deref().map(|_| "[redacted]")
}

impl fmt::Debug for Config {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Config")
            .field("provider", &self.provider)
            .field("base_url", &self.base_url)
            .field("api", &self.api)
            .field("auth", &self.auth)
            .field("model", &self.model)
            .field("model_explicit", &self.model_explicit)
            .field("max_tokens", &self.max_tokens)
            .field("api_key", &key(&self.api_key))
            .field("context_window", &self.context_window)
            .field("context_window_explicit", &self.context_window_explicit)
            .field("replay_reasoning", &self.replay_reasoning)
            .field("reasoning_effort", &self.reasoning_effort)
            .field("reasoning_budget_tokens", &self.reasoning_budget_tokens)
            .field("thinking_off", &self.thinking_off)
            .field("forced_thinking", &self.forced_thinking)
            .field("compact_threshold_tokens", &self.compact_threshold_tokens)
            .field(
                "compact_threshold_explicit",
                &self.compact_threshold_explicit,
            )
            .field("max_turns", &self.max_turns)
            .field("max_seconds", &self.max_seconds)
            .field("bash_timeout_secs", &self.bash_timeout_secs)
            .field("nested_bash_timeout_secs", &self.nested_bash_timeout_secs)
            .field("max_retries", &self.max_retries)
            .field("request_timeout_secs", &self.request_timeout_secs)
            .field("tools", &self.tools)
            .field("providers", &self.providers)
            .field("disabled_providers", &self.disabled_providers)
            .field("trusted_projects", &self.trusted_projects)
            .field("env_policy", &self.env_policy)
            .field("env_passthrough", &self.env_passthrough)
            .field("redact_secrets", &self.redact_secrets)
            .field("config_warnings", &self.config_warnings)
            .field("fallback_skipped", &self.fallback_skipped)
            .field("base_url_without_provider", &self.base_url_without_provider)
            .field("env_overrides", &self.env_overrides)
            .field("flat", &self.flat)
            .finish()
    }
}

impl fmt::Debug for EnvOverrides {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("EnvOverrides")
            .field("base_url", &self.base_url)
            .field("api_key", &self.api_key.as_ref().map(|k| key(k)))
            .finish()
    }
}

impl fmt::Debug for FlatKeys {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("FlatKeys")
            .field("owner", &self.owner)
            .field("base_url", &self.base_url)
            .field("api", &self.api)
            .field("auth", &self.auth)
            .field("max_tokens", &self.max_tokens)
            .field("api_key", &key(&self.api_key))
            .field("context_window", &self.context_window)
            .field("replay_reasoning", &self.replay_reasoning)
            .field("reasoning_effort", &self.reasoning_effort)
            .field("reasoning_budget_tokens", &self.reasoning_budget_tokens)
            .field("compact_threshold_tokens", &self.compact_threshold_tokens)
            .finish()
    }
}

impl fmt::Debug for ProviderConfig {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("ProviderConfig")
            .field("name", &self.name)
            .field("base_url", &self.base_url)
            .field("api", &self.api)
            .field("auth", &self.auth)
            .field("api_key", &key(&self.api_key))
            .field("api_key_env", &self.api_key_env)
            .field("default_model", &self.default_model)
            .field("max_tokens", &self.max_tokens)
            .field("context_window", &self.context_window)
            .field("context_window_explicit", &self.context_window_explicit)
            .field("replay_reasoning", &self.replay_reasoning)
            .field("reasoning_effort", &self.reasoning_effort)
            .field("reasoning_budget_tokens", &self.reasoning_budget_tokens)
            .field("thinking_off", &self.thinking_off)
            .field("forced_thinking", &self.forced_thinking)
            .field("compact_threshold_tokens", &self.compact_threshold_tokens)
            .field(
                "compact_threshold_explicit",
                &self.compact_threshold_explicit,
            )
            .field("models", &self.models)
            .finish()
    }
}

impl fmt::Debug for Endpoint {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Endpoint")
            .field("provider", &self.provider)
            .field("model", &self.model)
            .field("model_explicit", &self.model_explicit)
            .field("base_url", &self.base_url)
            .field("api", &self.api)
            .field("auth", &self.auth)
            .field("api_key", &key(&self.api_key))
            .field("api_key_env", &self.api_key_env)
            .field("max_tokens", &self.max_tokens)
            .field("context_window", &self.context_window)
            .field("context_window_explicit", &self.context_window_explicit)
            .field("replay_reasoning", &self.replay_reasoning)
            .field("reasoning_effort", &self.reasoning_effort)
            .field("reasoning_budget_tokens", &self.reasoning_budget_tokens)
            .field("thinking_off", &self.thinking_off)
            .field("forced_thinking", &self.forced_thinking)
            .field("compact_threshold_tokens", &self.compact_threshold_tokens)
            .field(
                "compact_threshold_explicit",
                &self.compact_threshold_explicit,
            )
            .finish()
    }
}
