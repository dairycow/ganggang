//! Harvesting: every secret a run can see around it, as a value and the
//! label its placeholder names.
//!
//! Pure functions over the environment, the project directory and the home
//! directory they are given; nothing here reads the process environment or
//! the real home, so tests pass their own. File reads are best-effort: a
//! missing or unreadable file contributes nothing.

use std::path::Path;

use crate::config::Config;

use super::{is_credential_url_var_name, is_secret_var_name};

/// A provider key counts from this many bytes; shorter is noise, not a key.
const PROVIDER_KEY_MIN_LEN: usize = 8;
/// The dotenv files of a project, in the order a shell reads them.
const DOTENV_FILES: [&str; 2] = [".env", ".env.local"];
/// The keys of `~/.aws/credentials` that hold a secret.
const AWS_KEYS: [&str; 3] = [
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
];
/// Placeholders a value is left alone for: a template's, not a secret's.
const PLACEHOLDERS: [&str; 4] = ["changeme", "placeholder", "your-key-here", "xxxxxxxx"];

/// One harvested secret: the value to redact, and the label its
/// `[redacted:LABEL]` placeholder names.
pub(super) struct Harvested {
    pub(super) value: String,
    pub(super) label: String,
}

/// Every secret the run can see: the provider keys first (Tier 1), then
/// the ambient ones (Tier 2).
pub(super) fn collect(
    cfg: &Config,
    cwd: &Path,
    env: &[(String, String)],
    home: Option<&Path>,
) -> Vec<Harvested> {
    let mut out = provider_keys(cfg, env);
    for (name, value) in env {
        harvest_named(&mut out, name, value);
    }
    out.extend(dotenv_files(cwd));
    out.extend(aws_credentials(home));
    out
}

/// The provider keys (Tier 1): the active endpoint's key, every provider's
/// stored key, every provider key variable set in the environment, and
/// `GG_API_KEY`. Each from [`PROVIDER_KEY_MIN_LEN`] bytes up.
fn provider_keys(cfg: &Config, env: &[(String, String)]) -> Vec<Harvested> {
    let mut out = Vec::new();
    let active_label = cfg
        .providers
        .get(&cfg.provider)
        .and_then(|p| p.api_key_env.as_deref())
        .unwrap_or("GG_API_KEY");
    if let Some(key) = &cfg.api_key {
        push_key(&mut out, key, active_label);
    }
    for (name, provider) in &cfg.providers {
        if let Some(key) = &provider.api_key {
            let label = provider
                .api_key_env
                .clone()
                .unwrap_or_else(|| format!("{}_API_KEY", name.to_uppercase().replace('-', "_")));
            push_key(&mut out, key, &label);
        }
        if let Some(var) = &provider.api_key_env
            && let Some((_, value)) = env.iter().find(|(n, _)| n == var)
        {
            push_key(&mut out, value, var);
        }
    }
    if let Some((_, value)) = env.iter().find(|(n, _)| n == "GG_API_KEY") {
        push_key(&mut out, value, "GG_API_KEY");
    }
    out
}

/// A provider key, whatever it looks like: `gg` sends it, so it is a secret.
fn push_key(out: &mut Vec<Harvested>, value: &str, label: &str) {
    if value.len() >= PROVIDER_KEY_MIN_LEN && !value.trim().is_empty() {
        out.push(Harvested {
            value: value.to_string(),
            label: label.to_string(),
        });
    }
}

/// The ambient rule for one named variable, wherever it was found: a
/// secret-shaped name gives its value, a connection string its password.
fn harvest_named(out: &mut Vec<Harvested>, name: &str, value: &str) {
    let label = name.to_ascii_uppercase();
    if is_secret_var_name(name) {
        push_value(out, value, &label);
    } else if is_credential_url_var_name(name)
        && let Some(password) = url_password(value)
    {
        push_value(out, password, &label);
    }
}

/// An ambient value, when it looks like a secret at all.
fn push_value(out: &mut Vec<Harvested>, value: &str, label: &str) {
    if is_redactable_value(value) {
        out.push(Harvested {
            value: value.to_string(),
            label: label.to_string(),
        });
    }
}

/// Whether an ambient value is worth redacting: not empty, not a
/// placeholder this run produced or a template ships with, not a path, and
/// long enough, or shorter but mixed, that it is not a word.
pub fn is_redactable_value(val: &str) -> bool {
    let val = val.trim_matches(['\r', '\n']);
    if val.trim().is_empty()
        || val.starts_with("[redacted:")
        || val.starts_with('/')
        || val.starts_with("~/")
    {
        return false;
    }
    let mixed_enough = val.len() >= 16 || (val.len() >= 8 && char_classes(val) >= 2);
    mixed_enough && !is_placeholder(val)
}

/// How many character classes (lowercase, uppercase, digit, other) `val`
/// draws on.
fn char_classes(val: &str) -> u32 {
    u32::from(val.chars().any(|c| c.is_ascii_lowercase()))
        + u32::from(val.chars().any(|c| c.is_ascii_uppercase()))
        + u32::from(val.chars().any(|c| c.is_ascii_digit()))
        + u32::from(val.chars().any(|c| !c.is_ascii_alphanumeric()))
}

fn is_placeholder(val: &str) -> bool {
    let lower = val.to_ascii_lowercase();
    PLACEHOLDERS.iter().any(|known| lower.contains(known))
}

/// The password of a `scheme://user:password@host` URL, when it has one.
/// The last `@` ends the user info and the first `:` after the user starts
/// the password, so a password may hold both.
pub(super) fn url_password(value: &str) -> Option<&str> {
    let (scheme, rest) = value.split_once("://")?;
    let scheme_chars = |c: char| c.is_ascii_alphanumeric() || matches!(c, '+' | '-' | '.');
    if scheme.is_empty() || !scheme.chars().all(scheme_chars) {
        return None;
    }
    let authority = rest.split(['/', '?', '#']).next()?;
    let user_info = &authority[..authority.rfind('@')?];
    let password = user_info.split_once(':')?.1;
    (!password.is_empty()).then_some(password)
}

/// The dotenv files in `cwd`, each read best-effort and harvested under
/// the same rules as the environment.
fn dotenv_files(cwd: &Path) -> Vec<Harvested> {
    let mut out = Vec::new();
    for file in DOTENV_FILES {
        let Some(text) = read_lossy(&cwd.join(file)) else {
            continue;
        };
        for (name, value) in parse_dotenv(&text) {
            harvest_named(&mut out, &name, &value);
        }
    }
    out
}

/// The `NAME=VALUE` lines of a dotenv file: blank lines and `#` comments
/// skipped, an `export ` prefix and matching quotes stripped, and an
/// unquoted value cut at a trailing ` # comment`.
pub(super) fn parse_dotenv(text: &str) -> Vec<(String, String)> {
    text.lines()
        .map(str::trim)
        .filter(|line| !line.is_empty() && !line.starts_with('#'))
        .filter_map(|line| {
            let line = line.strip_prefix("export ").unwrap_or(line);
            let (name, value) = line.split_once('=')?;
            let name = name.trim();
            (!name.is_empty()).then(|| (name.to_string(), unquote(value.trim())))
        })
        .collect()
}

/// A file value without the quotes around it, when they match; an unquoted
/// dotenv value ends at a trailing comment, which is whitespace then `#`.
fn unquote(value: &str) -> String {
    let bytes = value.as_bytes();
    if bytes.len() >= 2 && matches!(bytes[0], b'"' | b'\'') && bytes[bytes.len() - 1] == bytes[0] {
        return value[1..value.len() - 1].to_string();
    }
    match value.find(" #") {
        Some(at) => value[..at].trim_end().to_string(),
        None => value.to_string(),
    }
}

/// The keys of `~/.aws/credentials`, when there is a home and a file: every
/// profile's, read best-effort.
fn aws_credentials(home: Option<&Path>) -> Vec<Harvested> {
    let Some(text) = home.and_then(|home| read_lossy(&home.join(".aws").join("credentials")))
    else {
        return Vec::new();
    };
    parse_aws_credentials(&text)
}

/// The secrets of an AWS credentials file: an INI file whose `key = value`
/// lines under any profile are harvested when the key names one of
/// [`AWS_KEYS`], whatever its case.
pub(super) fn parse_aws_credentials(text: &str) -> Vec<Harvested> {
    let mut out = Vec::new();
    for line in text.lines().map(str::trim) {
        if line.is_empty() || line.starts_with(['[', '#', ';']) {
            continue;
        }
        let Some((key, value)) = line.split_once('=') else {
            continue;
        };
        let key = key.trim().to_ascii_uppercase();
        if AWS_KEYS.contains(&key.as_str()) {
            push_value(&mut out, &unquote(value.trim()), &key);
        }
    }
    out
}

/// A file's text, invalid UTF-8 replaced, or `None` when it cannot be read.
fn read_lossy(path: &Path) -> Option<String> {
    let bytes = std::fs::read(path).ok()?;
    Some(String::from_utf8_lossy(&bytes).into_owned())
}
