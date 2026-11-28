//! What a child process inherits of the environment: the `env_policy`
//! setting, the filter that applies it, and the name rules both the filter
//! and the harvester share.
//!
//! The filter holds variable names only. It never reads a value, and a
//! child's environment changes only through `Command::env_remove`, so the
//! process environment `gg` itself runs with is never touched.

use std::collections::BTreeSet;

use serde::Deserialize;

use crate::config::Config;

/// What a child process started by `bash` or a hook inherits of the
/// environment (`env_policy` in `~/.gg/config.toml`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum EnvPolicy {
    /// Child processes inherit the environment unchanged; what they print
    /// is redacted (the default).
    #[default]
    Redact,
    /// Secret-shaped variables are removed from every `bash` and hook child
    /// process, apart from `gg`'s own provider key variables and the names
    /// in `env_passthrough`.
    Strip,
}

/// Which environment variables a child process may inherit, as
/// [`EnvPolicy`] decides. `Redact` keeps everything; `Strip` removes every
/// variable [`is_secret_var_name`] matches unless it is one of `gg`'s own
/// provider key variables (`GG_API_KEY` and every provider's `api_key_env`)
/// or is listed in `env_passthrough`.
#[derive(Debug, Clone, Default)]
pub struct EnvFilter {
    policy: EnvPolicy,
    /// The variable names `Strip` keeps: `gg`'s provider key variables,
    /// then `env_passthrough`. Names only; no value lives here.
    passthrough: BTreeSet<String>,
}

impl EnvFilter {
    /// The filter that removes nothing: the `redact` policy, and the TUI's
    /// `!` shell, which is the user's own command.
    pub fn none() -> Self {
        Self::default()
    }

    /// The filter a config asks for.
    pub fn from_config(cfg: &Config) -> Self {
        let mut passthrough = BTreeSet::new();
        passthrough.insert("GG_API_KEY".to_string());
        passthrough.extend(cfg.providers.values().filter_map(|p| p.api_key_env.clone()));
        passthrough.extend(
            cfg.env_passthrough
                .iter()
                .map(|name| name.trim().to_string())
                .filter(|name| !name.is_empty()),
        );
        Self {
            policy: cfg.env_policy,
            passthrough,
        }
    }

    /// Remove from `cmd`'s environment every variable [`Self::should_strip`]
    /// rejects. Nothing is removed unless the policy is `strip`.
    pub fn apply(&self, cmd: &mut tokio::process::Command) {
        if self.policy != EnvPolicy::Strip {
            return;
        }
        for (name, _) in std::env::vars_os() {
            if let Some(name) = name.to_str()
                && self.should_strip(name)
            {
                cmd.env_remove(name);
            }
        }
    }

    /// Whether `strip` removes `name`: secret-shaped, and neither one of
    /// `gg`'s provider key variables nor listed in `env_passthrough`. False
    /// for every name under `redact`.
    pub fn should_strip(&self, name: &str) -> bool {
        self.policy == EnvPolicy::Strip
            && is_secret_var_name(name)
            && !self.passthrough.contains(name)
    }
}

/// Names matched exactly, before any suffix rule: `AWS_ACCESS_KEY_ID` ends
/// like a non-secret (`_ID`) and is one.
const SECRET_EXACT: &[&str] = &[
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
];
/// A name ending like this is not a secret, whatever else it ends with:
/// `SSH_KEY_PATH` and `GOOGLE_APPLICATION_CREDENTIALS_FILE` name a file.
const NOT_SECRET_SUFFIXES: &[&str] = &[
    "_FILE", "_PATH", "_DIR", "_SOCK", "_HOME", "_ADDR", "_HOST", "_PORT", "_REGION", "_PROFILE",
    "_ENV", "_NAME", "_USER", "_ID",
];
/// A name ending like this holds a secret.
const SECRET_SUFFIXES: &[&str] = &[
    "_KEY",
    "_SECRET",
    "_TOKEN",
    "_PASSWORD",
    "_PASSWD",
    "_CREDENTIAL",
    "_CREDENTIALS",
    "_AUTH",
    "_PAT",
    "_APIKEY",
];
/// A name ending like this holds a connection string, whose
/// `scheme://user:password@host` password is a secret.
const URL_SUFFIXES: &[&str] = &["_URL", "_URI", "_DSN", "_CONNECTION_STRING"];

/// Whether an environment variable's name marks it as a secret. The name is
/// compared uppercased. One of [`SECRET_EXACT`] matches outright; then a
/// name ending in a non-secret suffix is not one, and a name ending in a
/// secret suffix is.
pub fn is_secret_var_name(name: &str) -> bool {
    let upper = name.to_ascii_uppercase();
    if SECRET_EXACT.contains(&upper.as_str()) {
        return true;
    }
    !NOT_SECRET_SUFFIXES
        .iter()
        .any(|suffix| upper.ends_with(suffix))
        && SECRET_SUFFIXES.iter().any(|suffix| upper.ends_with(suffix))
}

/// Whether an environment variable's name marks it as a connection string,
/// whose password the harvester extracts.
pub fn is_credential_url_var_name(name: &str) -> bool {
    let upper = name.to_ascii_uppercase();
    URL_SUFFIXES.iter().any(|suffix| upper.ends_with(suffix))
}
