//! Secret hygiene: the secrets a run can see around it, and the two ways it
//! keeps them out of the model's context and the session file.
//!
//! Tier 1 is the provider keys: the key `gg` authenticates with, from
//! config, `~/.gg/keys.toml`, `GG_API_KEY` or a provider's `api_key_env`.
//! Tier 2 is the ambient secrets a shell inherits: secret-shaped variables
//! in the environment, the password of a credential URL, the project's
//! `.env` and `.env.local`, and `~/.aws/credentials`. [`harvest`] collects
//! both as values; [`Redactor`] replaces every occurrence in a tool result,
//! a prompt or a recorded error with `[redacted:LABEL]`; and [`EnvFilter`]
//! ([`env`]) decides what a `bash` or hook child process inherits.
//!
//! Redaction is exact-match on values known when the agent is built. It is
//! not a detector of secrets nobody harvested; the guide's security page
//! says what that leaves uncovered.

mod env;
mod harvest;
pub mod keys;
#[cfg(test)]
mod tests;

use std::borrow::Cow;
use std::collections::BTreeSet;
use std::fmt;
use std::path::Path;
use std::sync::{Arc, Mutex};

use crate::config::Config;

pub use env::{EnvFilter, EnvPolicy, is_credential_url_var_name, is_secret_var_name};

/// What a PEM private key block is replaced with.
pub(crate) const PRIVATE_KEY_PLACEHOLDER: &str = "[redacted:PRIVATE_KEY]";
/// How every PEM private key header and footer ends. A certificate or a
/// public key header does not contain it.
const PRIVATE_KEY_MARKER: &str = "PRIVATE KEY-----";
const BEGIN_MARKER: &str = "-----BEGIN ";
const END_MARKER: &str = "-----END ";

/// One known secret and the placeholder that replaces it.
#[derive(Clone)]
struct SecretEntry {
    value: String,
    placeholder: String,
}

/// Replaces known secrets in text with `[redacted:LABEL]` placeholders. The
/// registry passes every tool result through it, the agent every prompt and
/// recorded error, and `write` and `edit` ask it whether a placeholder has
/// been produced before they put one in a file.
#[derive(Clone)]
pub struct Redactor {
    /// Longest value first, so a secret that contains another is replaced
    /// whole; one entry per distinct value.
    entries: Vec<SecretEntry>,
    /// The placeholders `redact` has produced in this session: what `write`
    /// and `edit` refuse to put in a file.
    emitted: Arc<Mutex<BTreeSet<String>>>,
}

impl Default for Redactor {
    fn default() -> Self {
        Self::empty()
    }
}

impl fmt::Debug for Redactor {
    /// The entry count and the labels. A value never prints.
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let labels: Vec<&str> = self
            .entries
            .iter()
            .map(|entry| entry.placeholder.as_str())
            .collect();
        f.debug_struct("Redactor")
            .field("entries", &self.entries.len())
            .field("labels", &labels)
            .field("emitted", &self.emitted_set().len())
            .finish()
    }
}

impl Redactor {
    /// The redactor that changes nothing: tests, and `redact_secrets = false`.
    pub fn empty() -> Self {
        Self {
            entries: Vec::new(),
            emitted: Arc::new(Mutex::new(BTreeSet::new())),
        }
    }

    /// Every secret the run can see around it, or empty when the user
    /// switched redaction off. `cwd` locates the project's dotenv files and
    /// `home` the AWS credentials file; `env` is the process environment.
    pub fn from_config(
        cfg: &Config,
        cwd: &Path,
        env: &[(String, String)],
        home: Option<&Path>,
    ) -> Self {
        if !cfg.redact_secrets {
            return Self::empty();
        }
        Self::from_harvested(harvest::collect(cfg, cwd, env, home))
    }

    /// Entries from harvested secrets: the first label given for a value is
    /// the one kept, and the longest value is replaced first.
    fn from_harvested(harvested: Vec<harvest::Harvested>) -> Self {
        let mut entries: Vec<SecretEntry> = Vec::new();
        for item in harvested {
            if entries.iter().any(|entry| entry.value == item.value) {
                continue;
            }
            entries.push(SecretEntry {
                value: item.value,
                placeholder: format!("[redacted:{}]", item.label),
            });
        }
        entries.sort_by_key(|entry| std::cmp::Reverse(entry.value.len()));
        Self {
            entries,
            emitted: Arc::new(Mutex::new(BTreeSet::new())),
        }
    }

    /// `text` with every PEM private key block masked and every known secret
    /// replaced by its placeholder. Text with neither comes back unchanged.
    pub fn redact(&self, text: &str) -> String {
        if self.entries.is_empty() && !text.contains(PRIVATE_KEY_MARKER) {
            return text.to_string();
        }
        let mut out = Cow::Borrowed(text);
        if let Some(masked) = mask_private_keys(text) {
            self.record(PRIVATE_KEY_PLACEHOLDER);
            out = Cow::Owned(masked);
        }
        for entry in &self.entries {
            if out.contains(entry.value.as_str()) {
                out = Cow::Owned(out.replace(&entry.value, &entry.placeholder));
                self.record(&entry.placeholder);
            }
        }
        out.into_owned()
    }

    /// A placeholder `redact` has produced in this session that `text`
    /// holds, if any.
    pub fn emitted_placeholder_in(&self, text: &str) -> Option<String> {
        self.emitted_set()
            .iter()
            .find(|placeholder| text.contains(placeholder.as_str()))
            .cloned()
    }

    fn record(&self, placeholder: &str) {
        self.emitted_set().insert(placeholder.to_string());
    }

    /// The emitted set. A lock a panicked thread left behind is used rather
    /// than obeyed: losing track of a placeholder is the worse failure.
    fn emitted_set(&self) -> std::sync::MutexGuard<'_, BTreeSet<String>> {
        match self.emitted.lock() {
            Ok(set) => set,
            Err(poisoned) => poisoned.into_inner(),
        }
    }
}

/// The process environment as string pairs, for [`Redactor::from_config`].
/// A variable whose name or value is not UTF-8 is left out.
pub fn process_env() -> Vec<(String, String)> {
    std::env::vars_os()
        .filter_map(|(name, value)| Some((name.into_string().ok()?, value.into_string().ok()?)))
        .collect()
}

/// A redactor over `(name, value)` environment pairs, with no dotenv files
/// in `cwd`: how other modules' tests build one.
#[cfg(test)]
pub(crate) fn test_redactor(cwd: &Path, env: &[(&str, &str)]) -> Redactor {
    let env: Vec<(String, String)> = env
        .iter()
        .map(|(name, value)| (name.to_string(), value.to_string()))
        .collect();
    Redactor::from_config(&Config::default(), cwd, &env, None)
}

/// `text` with every PEM private key block (header, body and footer)
/// replaced by [`PRIVATE_KEY_PLACEHOLDER`]; `None` when it holds no such
/// block. The scan is over the literal markers: a block runs from a
/// `-----BEGIN ... PRIVATE KEY-----` header to the next `-----END ...
/// PRIVATE KEY-----` footer, or to the end of the text.
fn mask_private_keys(text: &str) -> Option<String> {
    let mut out = String::with_capacity(text.len());
    let mut rest = text;
    let mut masked = false;
    while let Some(at) = rest.find(BEGIN_MARKER) {
        let Some(header_len) = marker_end(&rest[at..], BEGIN_MARKER) else {
            // A certificate or public key header: keep it and scan on.
            out.push_str(&rest[..at + BEGIN_MARKER.len()]);
            rest = &rest[at + BEGIN_MARKER.len()..];
            continue;
        };
        let footer_end = footer_end(rest, at + header_len).unwrap_or(rest.len());
        out.push_str(&rest[..at]);
        out.push_str(PRIVATE_KEY_PLACEHOLDER);
        rest = &rest[footer_end..];
        masked = true;
    }
    out.push_str(rest);
    masked.then_some(out)
}

/// Where a PEM marker that opens or closes a private key block ends
/// (`-----BEGIN RSA PRIVATE KEY-----`), as an offset into `marker`, or
/// `None` for any other kind (`-----BEGIN CERTIFICATE-----`).
fn marker_end(marker: &str, prefix: &str) -> Option<usize> {
    let kind = marker.get(prefix.len()..)?;
    let len = kind.find(PRIVATE_KEY_MARKER)?;
    // The kind is a few words (`RSA`, `OPENSSH`, `ENCRYPTED`). A dash in it
    // means the marker found belongs to a later block.
    if kind[..len].contains('-') {
        return None;
    }
    Some(prefix.len() + len + PRIVATE_KEY_MARKER.len())
}

/// Where the private key footer closing the block whose header ends at
/// `header_end` ends, past `-----END ... PRIVATE KEY-----`; `None` when the
/// text has none.
fn footer_end(text: &str, header_end: usize) -> Option<usize> {
    let mut rest = &text[header_end..];
    let mut offset = header_end;
    while let Some(at) = rest.find(END_MARKER) {
        if let Some(end) = marker_end(&rest[at..], END_MARKER) {
            return Some(offset + at + end);
        }
        rest = &rest[at + END_MARKER.len()..];
        offset += at + END_MARKER.len();
    }
    None
}
