//! `~/.gg/keys.toml`: provider keys in a file of their own, so
//! `~/.gg/config.toml` can be shared or committed without them.
//!
//! A flat table, one key per provider, each a string:
//!
//! ```toml
//! # ~/.gg/keys.toml
//! glm-coding-plan = "sk-..."
//! deepseek = "sk-..."
//! ```
//!
//! A key fills a provider that `config.toml` left without one, whatever the
//! environment holds for it ([`apply_keys`] runs before
//! `resolve_provider_keys`, which fills only a provider still keyless);
//! `GG_API_KEY` still overrides the active endpoint's key. The file should
//! be mode `0600`: one that group or others can read is still used, with a
//! warning.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

use anyhow::Context;

use crate::config::providers::{ProviderConfig, canonical_provider_name};

/// Read the user's keys file: its text (`None` when there is no file or no
/// home) and the warning its permissions earn (`None` when there is nothing
/// to warn about). A file that exists but cannot be read is an error.
pub fn load_user_keys(home: Option<&Path>) -> anyhow::Result<(Option<String>, Option<String>)> {
    let Some(path) = home.map(keys_path) else {
        return Ok((None, None));
    };
    let raw = match std::fs::read_to_string(&path) {
        Ok(text) => text,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok((None, None)),
        Err(e) => return Err(e).with_context(|| format!("reading {}", path.display())),
    };
    Ok((Some(raw), permission_warning(&path)))
}

fn keys_path(home: &Path) -> PathBuf {
    home.join(".gg").join("keys.toml")
}

/// The warning for a keys file that group or others can read, or `None`
/// when only its owner can, when it cannot be inspected, or on a platform
/// without Unix modes.
pub fn permission_warning(path: &Path) -> Option<String> {
    let mode = mode_of(path)?;
    (mode & 0o077 != 0).then(|| {
        format!(
            "{} is mode {:03o}, so group or others can read it; run: chmod 600 ~/.gg/keys.toml",
            path.display(),
            mode & 0o777
        )
    })
}

#[cfg(unix)]
fn mode_of(path: &Path) -> Option<u32> {
    use std::os::unix::fs::PermissionsExt;
    let metadata = std::fs::metadata(path).ok()?;
    Some(metadata.permissions().mode())
}

#[cfg(not(unix))]
fn mode_of(_path: &Path) -> Option<u32> {
    None
}

/// The keys file as `provider-name` to key. Invalid TOML is an error naming
/// the file, and so is a value that is not a string.
pub fn parse_keys(raw: &str) -> anyhow::Result<BTreeMap<String, String>> {
    let table: toml::Table = toml::from_str(raw).context("parsing ~/.gg/keys.toml")?;
    table
        .into_iter()
        .map(|(name, value)| match value {
            toml::Value::String(key) => Ok((name, key)),
            other => Err(anyhow::anyhow!(
                "~/.gg/keys.toml: `{name}` must be a string, not {}",
                other.type_str()
            )),
        })
        .collect()
}

/// Fill each named provider's key from `keys` where the config left it
/// without one. Names are canonicalised as the config's are (`zai-coding-plan`
/// is `glm-coding-plan`); a name no provider has is ignored, as is a blank key.
pub fn apply_keys(
    providers: &mut BTreeMap<String, ProviderConfig>,
    keys: &BTreeMap<String, String>,
) {
    for (name, key) in keys {
        let Some(provider) = providers.get_mut(canonical_provider_name(name)) else {
            continue;
        };
        if provider.api_key.is_none() && !key.trim().is_empty() {
            provider.api_key = Some(key.clone());
        }
    }
}
