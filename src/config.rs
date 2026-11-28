//! Configuration: defaults < user file < project file < environment
//! (spec §16). CLI flags sit above everything and are applied via
//! [`Config::apply_cli`] after [`load`]. `~/.gg/keys.toml` stands with the
//! user file: each of its keys fills a provider the files left without one.
//!
//! An invalid value is an error wherever it comes from — a typo'd
//! `GG_MAX_TURNS` or a string-typed `max_tokens` must fail loudly,
//! never silently fall back to a default that hides the mistake.

mod debug;
pub mod providers;

use std::collections::{BTreeMap, BTreeSet};

use anyhow::Context;

use crate::agent::session::ReplayReasoning;
use crate::llm::{ApiKind, AuthStyle};
pub use providers::{Endpoint, ProviderConfig};

/// `GG_BASE_URL` and `GG_API_KEY`: the environment's endpoint keys, for a
/// provider switched to later. `Debug` prints the key as set or not.
#[derive(Default, Clone, PartialEq, Eq)]
struct EnvOverrides {
    base_url: Option<String>,
    /// `Some(None)` clears the key.
    api_key: Option<Option<String>>,
}

impl EnvOverrides {
    fn apply(&self, ep: &mut Endpoint) {
        if let Some(v) = &self.base_url {
            ep.base_url = v.clone();
        }
        if let Some(v) = &self.api_key {
            ep.api_key = v.clone();
        }
    }
}

/// The flat provider-level keys of the config files, as merged, and the
/// one provider they belong to. [`merge`] applies them to that provider's
/// endpoint, and a later bare model switch that lands on that provider
/// applies them again, so `-m x` and `GG_MODEL=x` resolve alike. They never
/// reach another provider, whoever is active later.
#[derive(Clone, PartialEq, Eq)]
struct FlatKeys {
    /// The provider these keys were set for.
    owner: String,
    base_url: Option<String>,
    api: Option<ApiKind>,
    auth: Option<AuthStyle>,
    max_tokens: Option<u32>,
    /// An empty string clears the key.
    api_key: Option<String>,
    context_window: Option<u32>,
    replay_reasoning: Option<ReplayReasoning>,
    reasoning_effort: Option<String>,
    reasoning_budget_tokens: Option<u32>,
    compact_threshold_tokens: Option<u32>,
}

impl FlatKeys {
    /// No flat key is set, so there is nothing to carry.
    fn is_empty(&self) -> bool {
        self.base_url.is_none()
            && self.api.is_none()
            && self.auth.is_none()
            && self.max_tokens.is_none()
            && self.api_key.is_none()
            && self.context_window.is_none()
            && self.replay_reasoning.is_none()
            && self.reasoning_effort.is_none()
            && self.reasoning_budget_tokens.is_none()
            && self.compact_threshold_tokens.is_none()
    }

    /// Only an endpoint of the provider these keys belong to.
    fn apply(&self, ep: &mut Endpoint) {
        if ep.provider != self.owner {
            return;
        }
        if let Some(v) = &self.base_url {
            ep.base_url = v.clone();
        }
        if let Some(v) = self.api {
            ep.api = v;
        }
        if let Some(v) = self.auth {
            ep.auth = v;
        }
        if let Some(v) = self.max_tokens {
            ep.max_tokens = v;
        }
        if let Some(v) = &self.api_key {
            ep.api_key = (!v.is_empty()).then_some(v.clone());
        }
        if let Some(v) = self.context_window {
            ep.context_window = v;
            ep.context_window_explicit = true;
        }
        if let Some(v) = self.replay_reasoning {
            ep.replay_reasoning = v;
        }
        if let Some(v) = &self.reasoning_effort {
            ep.reasoning_effort = (!v.is_empty()).then_some(v.clone());
        }
        if let Some(v) = self.reasoning_budget_tokens {
            ep.reasoning_budget_tokens = (v > 0).then_some(v);
        }
        if let Some(v) = self.compact_threshold_tokens {
            ep.compact_threshold_tokens = (v > 0).then_some(v);
            ep.compact_threshold_explicit = true;
        }
    }
}

/// The merged configuration. `Debug` ([`debug`]) never prints a key.
#[derive(Clone, PartialEq, Eq)]
pub struct Config {
    pub provider: String,
    pub base_url: String,
    pub api: ApiKind,
    pub auth: AuthStyle,
    pub model: String,
    pub model_explicit: bool,
    pub max_tokens: u32,
    pub api_key: Option<String>,
    pub context_window: u32,
    pub context_window_explicit: bool,
    pub replay_reasoning: ReplayReasoning,
    pub reasoning_effort: Option<String>,
    pub reasoning_budget_tokens: Option<u32>,
    pub thinking_off: Option<String>,
    pub forced_thinking: bool,
    pub compact_threshold_tokens: Option<u32>,
    pub compact_threshold_explicit: bool,
    pub max_turns: Option<u32>,
    /// Optional wall-clock budget per run in seconds (`--max-seconds` /
    /// `GG_MAX_SECONDS`), `None` or `0` for no limit.
    pub max_seconds: Option<u64>,
    pub bash_timeout_secs: u64,
    /// The `bash` ceiling a nested run boots with
    /// (`nested_bash_timeout_secs` / `GG_NESTED_BASH_TIMEOUT`). Nobody
    /// watches a nested run, so its commands get ten minutes where the
    /// person-sized `bash_timeout_secs` would still kill a long compile.
    pub nested_bash_timeout_secs: u64,
    /// Extra attempts a transient LLM transport failure earns (0 turns
    /// retrying off). The policy itself lives in `llm::retry`.
    pub max_retries: u32,
    /// The whole-response timeout for one LLM request — response head AND
    /// body, so it bounds a stream too. Long generations are the reason it
    /// is a setting (GAP 2); connecting stays a fixed 10 s.
    pub request_timeout_secs: u64,
    pub tools: Vec<String>,
    pub providers: BTreeMap<String, ProviderConfig>,
    /// Presets (or earlier layers' providers) removed with
    /// `disabled = true`. Kept so a later `-P`/`-m` naming one says why it
    /// is gone instead of blaming a typo.
    pub disabled_providers: BTreeSet<String>,
    /// Directories whose project hooks files (`.gg/hooks.toml`, in the
    /// directory or under it) may load. `trusted_projects` in
    /// `~/.gg/config.toml` alone: trust is the user's to give, so a project
    /// file's listing is ignored.
    pub trusted_projects: Vec<std::path::PathBuf>,
    /// What `bash` and hook child processes inherit of the environment
    /// (`env_policy`). Read from `~/.gg/config.toml` alone, like
    /// `trusted_projects`: a project file cannot loosen or tighten it.
    pub env_policy: crate::secrets::EnvPolicy,
    /// Variable names `env_policy = "strip"` keeps in child processes
    /// besides `gg`'s own provider keys. Read from the user file alone.
    pub env_passthrough: Vec<String>,
    /// Whether known secrets are replaced in what the model sees and the
    /// session records (`redact_secrets`, default `true`). User file alone.
    pub redact_secrets: bool,
    /// Startup notices the config earned, for stderr: a `keys.toml` group
    /// or others can read.
    pub config_warnings: Vec<String>,
    /// The ranked defaults passed over to reach the active one, each with
    /// its reason, as `name (no VARIABLE)` or `name (base_url is set and no
    /// provider is named)`. Empty when the first choice stands. Read it
    /// through [`Config::fallback_note`]; a flag that names a provider
    /// clears it.
    pub fallback_skipped: Vec<String>,
    /// Set when a `base_url` override has no provider to belong to and a
    /// default's own key would be sent there. [`Config::require_provider_for_base_url`]
    /// raises it once flags have been applied; one that names a provider
    /// clears it.
    pub base_url_without_provider: bool,
    env_overrides: EnvOverrides,
    /// The flat keys of the config files and the provider they belong to,
    /// for a model switched on that provider. `None` when the file's keys
    /// did not apply.
    flat: Option<FlatKeys>,
}

impl Default for Config {
    fn default() -> Self {
        let providers = providers::builtin_providers();
        let ep = providers
            .get(&providers::default_provider())
            .expect("default_provider names a preset")
            .resolve(None);
        Self {
            provider: ep.provider,
            base_url: ep.base_url,
            api: ep.api,
            auth: ep.auth,
            model: ep.model,
            model_explicit: false,
            max_tokens: ep.max_tokens,
            api_key: ep.api_key,
            context_window: ep.context_window,
            context_window_explicit: ep.context_window_explicit,
            replay_reasoning: ep.replay_reasoning,
            reasoning_effort: ep.reasoning_effort,
            reasoning_budget_tokens: ep.reasoning_budget_tokens,
            thinking_off: ep.thinking_off,
            forced_thinking: ep.forced_thinking,
            compact_threshold_tokens: ep.compact_threshold_tokens,
            compact_threshold_explicit: ep.compact_threshold_explicit,
            max_turns: None,
            max_seconds: None,
            bash_timeout_secs: 300,
            nested_bash_timeout_secs: 600,
            max_retries: 5,
            request_timeout_secs: 600,
            tools: crate::agent::tools::NAMES
                .iter()
                .map(|s| s.to_string())
                .collect(),
            providers,
            disabled_providers: BTreeSet::new(),
            trusted_projects: Vec::new(),
            env_policy: crate::secrets::EnvPolicy::default(),
            env_passthrough: Vec::new(),
            redact_secrets: true,
            config_warnings: Vec::new(),
            fallback_skipped: Vec::new(),
            base_url_without_provider: false,
            flat: None,
            env_overrides: EnvOverrides::default(),
        }
    }
}

impl Config {
    pub fn active_endpoint(&self) -> Endpoint {
        let api_key_env = self
            .providers
            .get(&self.provider)
            .and_then(|p| p.api_key_env.clone());
        Endpoint {
            provider: self.provider.clone(),
            model: self.model.clone(),
            model_explicit: self.model_explicit,
            base_url: self.base_url.clone(),
            api: self.api,
            auth: self.auth,
            api_key: self.api_key.clone(),
            api_key_env,
            max_tokens: self.max_tokens,
            context_window: self.context_window,
            context_window_explicit: self.context_window_explicit,
            replay_reasoning: self.replay_reasoning,
            reasoning_effort: self.reasoning_effort.clone(),
            reasoning_budget_tokens: self.reasoning_budget_tokens,
            thinking_off: self.thinking_off.clone(),
            forced_thinking: self.forced_thinking,
            compact_threshold_tokens: self.compact_threshold_tokens,
            compact_threshold_explicit: self.compact_threshold_explicit,
        }
    }

    /// The startup notice for a fallback: what was passed over, and the
    /// provider and model in use as `endpoint` resolved them, since a local
    /// server's `/health` can replace the model. `None` when the first
    /// choice stands.
    pub fn fallback_note(&self, endpoint: &Endpoint) -> Option<String> {
        (!self.fallback_skipped.is_empty()).then(|| {
            format!(
                "passed over {}: using {}",
                self.fallback_skipped.join(", "),
                endpoint.label()
            )
        })
    }

    /// The error for a `base_url` override that no provider owns while a
    /// default's own key would be sent to that address. Called once the
    /// flags are applied, since they can name the provider.
    pub fn require_provider_for_base_url(&self) -> anyhow::Result<()> {
        if self.base_url_without_provider {
            anyhow::bail!(
                "base_url is set and no provider is named, and a default provider's own key would be sent there: name one with `provider` in the config file, or with -P beside GG_BASE_URL"
            );
        }
        Ok(())
    }

    pub fn apply_cli(&mut self, provider: Option<&str>, model: Option<&str>) -> anyhow::Result<()> {
        if provider.is_none() && model.is_none() {
            return Ok(());
        }
        let (model_provider, model_id) = match model {
            Some(m) => match providers::split_provider_model(m, &self.providers) {
                Some((p, id)) => (Some(p.to_string()), Some(id)),
                None => {
                    if let Some(p) =
                        providers::disabled_provider_prefix(m, &self.disabled_providers)
                    {
                        anyhow::bail!(
                            "provider {p:?} is disabled by `[providers.{p}] disabled = true`"
                        );
                    }
                    (None, Some(m))
                }
            },
            None => (None, None),
        };
        let cli_provider = provider.map(|p| providers::canonical_provider_name(p).to_string());
        if let (Some(cp), Some(mp)) = (&cli_provider, &model_provider)
            && cp != mp
        {
            anyhow::bail!("--provider {cp:?} conflicts with --model provider prefix {mp:?}");
        }
        // A flag that names a provider ends any fallback. A bare model id
        // lands on the provider the ranking picked, so the notice stays and
        // names the model now in use.
        let names_provider = cli_provider.is_some() || model_provider.is_some();
        if names_provider {
            self.fallback_skipped.clear();
            self.base_url_without_provider = false;
        }
        let target_provider = cli_provider
            .or(model_provider)
            .unwrap_or_else(|| self.provider.clone());
        anyhow::ensure!(
            !self.disabled_providers.contains(&target_provider),
            "provider {target_provider:?} is disabled by `[providers.{target_provider}] disabled = true`"
        );
        let pcfg = lookup_provider(&self.providers, &target_provider)?;
        let mut ep = pcfg.resolve(model_id);
        ep.model_explicit = model_id.is_some();
        // A bare model id stays on the active provider, so the file's flat
        // keys still apply when it is the provider they were set for, as
        // they do to `GG_MODEL`. Rebuilt from the provider table alone, the
        // endpoint would carry that provider's own key to an address the
        // user supplied, or pair the user's address with the preset's wire
        // API.
        if !names_provider && let Some(flat) = &self.flat {
            flat.apply(&mut ep);
        }
        self.env_overrides.apply(&mut ep);
        self.apply_endpoint(&ep);
        validate(self)
    }

    pub fn apply_reasoning_cli(&mut self, effort: Option<&str>, budget: Option<u32>) {
        if let Some(v) = effort {
            let trimmed = v.trim();
            self.reasoning_effort = (!trimmed.is_empty()).then(|| trimmed.to_string());
        }
        if let Some(b) = budget {
            self.reasoning_budget_tokens = (b > 0).then_some(b);
        }
    }

    pub fn apply_max_turns_cli(&mut self, max_turns: Option<u32>) {
        if let Some(n) = max_turns {
            self.max_turns = (n > 0).then_some(n);
        }
    }

    /// Apply `--max-seconds`; `0` disables the budget.
    pub fn apply_max_seconds_cli(&mut self, max_seconds: Option<u64>) {
        if let Some(n) = max_seconds {
            self.max_seconds = (n > 0).then_some(n);
        }
    }

    #[cfg(test)]
    pub fn resolve_switch(&self, spec: &str) -> anyhow::Result<Endpoint> {
        self.resolve_switch_with_discovered(spec, &[])
    }

    pub fn resolve_switch_with_discovered(
        &self,
        spec: &str,
        discovered: &[(String, String)],
    ) -> anyhow::Result<Endpoint> {
        let spec = spec.trim();
        anyhow::ensure!(!spec.is_empty(), "model specification must not be empty");
        anyhow::ensure!(
            !self
                .disabled_providers
                .contains(providers::canonical_provider_name(spec)),
            "provider {spec:?} is disabled by `[providers.{spec}] disabled = true`"
        );
        if let Some(p) = providers::disabled_provider_prefix(spec, &self.disabled_providers) {
            anyhow::bail!("provider {p:?} is disabled by `[providers.{p}] disabled = true`");
        }
        let canon = providers::canonical_provider_name(spec);
        let mut bare = false;
        let mut ep = if let Some(pcfg) = self.providers.get(canon) {
            let mut ep = pcfg.resolve(None);
            ep.model_explicit = false;
            ep
        } else if let Some((p, m)) = providers::split_provider_model(spec, &self.providers) {
            let pcfg = lookup_provider(&self.providers, p)?;
            let mut ep = pcfg.resolve(Some(m));
            ep.model_explicit = true;
            ep
        } else if let Some(cur) = self.providers.get(&self.provider)
            && cur.models.iter().any(|m| m.id == spec)
        {
            let mut ep = cur.resolve(Some(spec));
            bare = true;
            ep.model_explicit = true;
            ep
        } else {
            let mut matches: std::collections::BTreeSet<&str> = self
                .providers
                .values()
                .filter(|p| p.models.iter().any(|m| m.id == spec))
                .map(|p| p.name.as_str())
                .collect();
            for (p, m) in discovered {
                if m == spec
                    && let Some(pcfg) = self.providers.get(p)
                {
                    matches.insert(pcfg.name.as_str());
                }
            }
            let mut ep = match matches.iter().copied().collect::<Vec<_>>().as_slice() {
                [one] => lookup_provider(&self.providers, one)?.resolve(Some(spec)),
                [] => lookup_provider(&self.providers, &self.provider)?.resolve(Some(spec)),
                many => {
                    let choices: Vec<String> = many.iter().map(|p| format!("{p}/{spec}")).collect();
                    anyhow::bail!(
                        "model {spec:?} exists on multiple providers; specify one of: {}",
                        choices.join(", ")
                    );
                }
            };
            bare = true;
            ep.model_explicit = true;
            ep
        };
        // A bare model id keeps the file's flat keys when it lands on the
        // provider they were set for, as a bare `-m` does.
        if bare && let Some(flat) = &self.flat {
            flat.apply(&mut ep);
        }
        if ep.api_key.is_none()
            && ep.api_key_env.is_some()
            && let Some(Some(key)) = &self.env_overrides.api_key
        {
            ep.api_key = Some(key.clone());
        }
        Ok(ep)
    }

    fn apply_endpoint(&mut self, ep: &Endpoint) {
        self.provider = ep.provider.clone();
        self.model = ep.model.clone();
        self.model_explicit = ep.model_explicit;
        self.base_url = ep.base_url.clone();
        self.api = ep.api;
        self.auth = ep.auth;
        self.api_key = ep.api_key.clone();
        self.max_tokens = ep.max_tokens;
        self.context_window = ep.context_window;
        self.context_window_explicit = ep.context_window_explicit;
        self.replay_reasoning = ep.replay_reasoning;
        self.reasoning_effort = ep.reasoning_effort.clone();
        self.reasoning_budget_tokens = ep.reasoning_budget_tokens;
        self.thinking_off = ep.thinking_off.clone();
        self.forced_thinking = ep.forced_thinking;
        self.compact_threshold_tokens = ep.compact_threshold_tokens;
        self.compact_threshold_explicit = ep.compact_threshold_explicit;
    }
}

/// What a config file may set. Unknown keys are ignored, the same
/// forward-compatibility rule the wire types follow.
#[derive(Default, serde::Deserialize)]
struct FileConfig {
    provider: Option<String>,
    base_url: Option<String>,
    api: Option<ApiKind>,
    auth: Option<AuthStyle>,
    model: Option<String>,
    max_tokens: Option<u32>,
    api_key: Option<String>,
    context_window: Option<u32>,
    replay_reasoning: Option<ReplayReasoning>,
    reasoning_effort: Option<String>,
    reasoning_budget_tokens: Option<u32>,
    compact_threshold_tokens: Option<u32>,
    max_turns: Option<u32>,
    max_seconds: Option<u64>,
    bash_timeout_secs: Option<u64>,
    nested_bash_timeout_secs: Option<u64>,
    max_retries: Option<u32>,
    request_timeout_secs: Option<u64>,
    tools: Option<Vec<String>>,
    #[serde(default)]
    providers: BTreeMap<String, providers::FileProviderConfig>,
    /// Read from the user file only; see [`Config::trusted_projects`].
    trusted_projects: Option<Vec<String>>,
    /// Read from the user file only, all three; see [`Config::env_policy`].
    env_policy: Option<crate::secrets::EnvPolicy>,
    env_passthrough: Option<Vec<String>>,
    redact_secrets: Option<bool>,
}

/// Read every layer and merge. The pure merging logic lives in
/// [`merge_with_keys`]; this function only gathers real files, the keys
/// file's permission warning, and environment.
pub fn load() -> anyhow::Result<Config> {
    let home = crate::home::dir();
    let user = read_if_exists(&user_path())?;
    let project = read_if_exists(&Some(std::path::PathBuf::from(".gg/config.toml")))?;
    let (keys, warning) = crate::secrets::keys::load_user_keys(home.as_deref())?;
    let env: Vec<(String, String)> = std::env::vars().collect();
    let mut cfg = merge_with_keys(
        Config::default(),
        user.as_deref(),
        keys.as_deref(),
        project.as_deref(),
        &env,
    )?;
    cfg.config_warnings.extend(warning);
    Ok(cfg)
}

/// `~/.gg/config.toml` — absent when HOME is unset (no home, no user file).
fn user_path() -> Option<std::path::PathBuf> {
    crate::home::dir().map(|home| home.join(".gg").join("config.toml"))
}

/// None = no file. A file that exists but cannot be read (permissions,
/// encoding) is an error: silently dropping a layer would hide it.
fn read_if_exists(path: &Option<std::path::PathBuf>) -> anyhow::Result<Option<String>> {
    let Some(path) = path else {
        return Ok(None);
    };
    match std::fs::read_to_string(path) {
        Ok(text) => Ok(Some(text)),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(e).with_context(|| format!("reading {}", path.display())),
    }
}

/// Merge precedence, lowest to highest: `defaults` < `user_toml` <
/// `project_toml` < `env`. Shallow: a layer that sets a key wins whole,
/// no deep merging. Pure — tests feed strings, never the real HOME. No
/// `keys.toml`; [`merge_with_keys`] takes one, and is what [`load`] calls.
#[cfg(test)]
pub fn merge(
    defaults: Config,
    user_toml: Option<&str>,
    project_toml: Option<&str>,
    env: &[(String, String)],
) -> anyhow::Result<Config> {
    merge_with_keys(defaults, user_toml, None, project_toml, env)
}

/// [`merge`] with `~/.gg/keys.toml`, read after both config files and
/// before the environment: a key fills a provider the files left without
/// one, so a config file's key wins and a provider's own variable has
/// nothing left to add. `GG_API_KEY` still overrides the active endpoint.
pub fn merge_with_keys(
    defaults: Config,
    user_toml: Option<&str>,
    keys_toml: Option<&str>,
    project_toml: Option<&str>,
    env: &[(String, String)],
) -> anyhow::Result<Config> {
    merge_ranked(
        defaults,
        user_toml,
        keys_toml,
        project_toml,
        env,
        &providers::default_provider_order(),
    )
}

/// [`merge_with_keys`] over an explicit ranked default order. The shipped order is data
/// (`default_provider` in `presets.toml`); tests pass an order of their own so
/// ranking is not coupled to which presets happen to ship.
fn merge_ranked(
    defaults: Config,
    user_toml: Option<&str>,
    keys_toml: Option<&str>,
    project_toml: Option<&str>,
    env: &[(String, String)],
    ranked_order: &[String],
) -> anyhow::Result<Config> {
    let user = parse_layer(user_toml, "user config (~/.gg/config.toml)")?;
    let project = parse_layer(project_toml, "project config (.gg/config.toml)")?;
    let trusted_projects = trusted_projects(&user.trusted_projects, env)?;
    let keys = match keys_toml {
        Some(raw) => crate::secrets::keys::parse_keys(raw)?,
        None => BTreeMap::new(),
    };

    let mut providers = defaults.providers.clone();
    let mut removed: BTreeSet<String> = BTreeSet::new();
    providers::apply_provider_layer(&mut providers, user.providers, &mut removed)?;
    providers::apply_provider_layer(&mut providers, project.providers, &mut removed)?;
    crate::secrets::keys::apply_keys(&mut providers, &keys);
    providers::resolve_provider_keys(&mut providers, env);

    let pick = |u: &Option<String>, p: &Option<String>| p.clone().or_else(|| u.clone());
    let pick_list =
        |u: &Option<Vec<String>>, p: &Option<Vec<String>>| p.clone().or_else(|| u.clone());

    // A key given for whichever provider is active, `GG_API_KEY` or the flat
    // `api_key` key, stands for every key the ranking could ask for.
    let generic_key = env_value(env, "GG_API_KEY").is_some_and(|k| !k.trim().is_empty())
        || pick(&user.api_key, &project.api_key).is_some_and(|k| !k.trim().is_empty());
    // A `base_url` override is for a server of the user's own. With no
    // provider named, no provider's stored key may follow it.
    let own_server = pick(&user.base_url, &project.base_url).is_some()
        || env_value(env, "GG_BASE_URL").is_some_and(|u| !u.trim().is_empty());
    let named = pick(&user.provider, &project.provider)
        .map(|p| providers::canonical_provider_name(&p).to_string());
    let ranked = ranked_default(&providers, ranked_order, generic_key, own_server);
    // The file names no provider: the first ranked default you can use, and
    // the file's flat keys then apply to it.
    let file_provider = named.clone().unwrap_or_else(|| ranked.provider.clone());

    let env_provider = env_value(env, "GG_PROVIDER")
        .filter(|s| !s.trim().is_empty())
        .map(|p| providers::canonical_provider_name(&p).to_string());
    let env_model_raw = env_value(env, "GG_MODEL");
    let (env_model_provider, env_model_id) = match env_model_raw.as_deref() {
        Some(m) => match providers::split_provider_model(m, &providers) {
            Some((p, id)) => (Some(p.to_string()), Some(id.to_string())),
            None => (None, Some(m.to_string())),
        },
        None => (None, None),
    };
    if let (Some(ep), Some(mp)) = (&env_provider, &env_model_provider)
        && ep != mp
    {
        anyhow::bail!("GG_PROVIDER={ep:?} conflicts with GG_MODEL provider prefix {mp:?}");
    }

    // Only a config that names no provider, in a file or in the
    // environment, leaves the ranked pick active, notice included: either
    // can name the very provider the ranking picked, and then the user
    // asked for it.
    let env_names_provider = env_provider.is_some() || env_model_provider.is_some();
    let ranked_applies = named.is_none() && !env_names_provider;
    let base_url_without_provider = ranked_applies && ranked.refused;
    let active_provider = env_provider
        .or(env_model_provider)
        .unwrap_or_else(|| file_provider.clone());
    let fallback_skipped = if ranked_applies {
        ranked.passed_over
    } else {
        Vec::new()
    };
    anyhow::ensure!(
        !removed.contains(&active_provider),
        "provider {active_provider:?} is disabled by `[providers.{active_provider}] disabled = true`"
    );
    let pcfg = lookup_provider(&providers, &active_provider)?;
    let apply_file_flat = active_provider == file_provider;

    let file_model = if apply_file_flat {
        pick(&user.model, &project.model)
    } else {
        None
    };
    let chosen_model = env_model_id.as_deref().or(file_model.as_deref());
    let mut ep = pcfg.resolve(chosen_model);
    ep.model_explicit = env_model_id.is_some();

    // The file's flat keys belong to the active provider only. They apply
    // after the provider table and before the environment, as always, and
    // are kept for a model switched on that provider later.
    let flat = apply_file_flat
        .then(|| FlatKeys {
            owner: file_provider.clone(),
            base_url: pick(&user.base_url, &project.base_url),
            api: project.api.or(user.api),
            auth: project.auth.or(user.auth),
            max_tokens: project.max_tokens.or(user.max_tokens),
            api_key: pick(&user.api_key, &project.api_key),
            context_window: project.context_window.or(user.context_window),
            replay_reasoning: project.replay_reasoning.or(user.replay_reasoning),
            reasoning_effort: pick(&user.reasoning_effort, &project.reasoning_effort),
            reasoning_budget_tokens: project
                .reasoning_budget_tokens
                .or(user.reasoning_budget_tokens),
            compact_threshold_tokens: project
                .compact_threshold_tokens
                .or(user.compact_threshold_tokens),
        })
        .filter(|flat| !flat.is_empty());
    if let Some(flat) = &flat {
        flat.apply(&mut ep);
    }

    let mut env_overrides = EnvOverrides::default();
    if let Some(v) = env_value(env, "GG_BASE_URL") {
        env_overrides.base_url = Some(v);
    }
    if let Some(v) = env_value(env, "GG_API_KEY") {
        env_overrides.api_key = Some((!v.trim().is_empty()).then_some(v));
    }
    env_overrides.apply(&mut ep);
    let file_max_turns = project
        .max_turns
        .or(user.max_turns)
        .and_then(|n| (n > 0).then_some(n));
    let max_turns = match env_value(env, "GG_MAX_TURNS") {
        Some(raw) => {
            let parsed: u32 = parse_env(Some(raw), "GG_MAX_TURNS", 0)?;
            (parsed > 0).then_some(parsed)
        }
        None => file_max_turns,
    };
    let file_max_seconds = project
        .max_seconds
        .or(user.max_seconds)
        .and_then(|n| (n > 0).then_some(n));
    let max_seconds = match env_value(env, "GG_MAX_SECONDS") {
        Some(raw) => {
            let parsed: u64 = parse_env(Some(raw), "GG_MAX_SECONDS", 0)?;
            (parsed > 0).then_some(parsed)
        }
        None => file_max_seconds,
    };

    let cfg = Config {
        provider: ep.provider,
        base_url: ep.base_url,
        api: ep.api,
        auth: ep.auth,
        model: ep.model,
        model_explicit: ep.model_explicit,
        max_tokens: ep.max_tokens,
        api_key: ep.api_key,
        context_window: ep.context_window,
        context_window_explicit: ep.context_window_explicit,
        replay_reasoning: ep.replay_reasoning,
        reasoning_effort: ep.reasoning_effort,
        reasoning_budget_tokens: ep.reasoning_budget_tokens,
        thinking_off: ep.thinking_off,
        forced_thinking: ep.forced_thinking,
        compact_threshold_tokens: ep.compact_threshold_tokens,
        compact_threshold_explicit: ep.compact_threshold_explicit,
        max_turns,
        max_seconds,
        bash_timeout_secs: parse_env(
            env_value(env, "GG_BASH_TIMEOUT"),
            "GG_BASH_TIMEOUT",
            pick_num(
                &user.bash_timeout_secs,
                &project.bash_timeout_secs,
                defaults.bash_timeout_secs,
            ),
        )?,
        nested_bash_timeout_secs: parse_env(
            env_value(env, "GG_NESTED_BASH_TIMEOUT"),
            "GG_NESTED_BASH_TIMEOUT",
            pick_num(
                &user.nested_bash_timeout_secs,
                &project.nested_bash_timeout_secs,
                defaults.nested_bash_timeout_secs,
            ),
        )?,
        max_retries: parse_env(
            env_value(env, "GG_MAX_RETRIES"),
            "GG_MAX_RETRIES",
            pick_num(
                &user.max_retries,
                &project.max_retries,
                defaults.max_retries,
            ),
        )?,
        request_timeout_secs: parse_env(
            env_value(env, "GG_REQUEST_TIMEOUT"),
            "GG_REQUEST_TIMEOUT",
            pick_num(
                &user.request_timeout_secs,
                &project.request_timeout_secs,
                defaults.request_timeout_secs,
            ),
        )?,
        tools: pick_list(&user.tools, &project.tools).unwrap_or(defaults.tools),
        providers,
        disabled_providers: removed,
        trusted_projects,
        // The user's alone: a project file's value is read by nothing.
        env_policy: user.env_policy.unwrap_or(defaults.env_policy),
        env_passthrough: user.env_passthrough.unwrap_or(defaults.env_passthrough),
        redact_secrets: user.redact_secrets.unwrap_or(defaults.redact_secrets),
        config_warnings: Vec::new(),
        fallback_skipped,
        base_url_without_provider,
        env_overrides,
        flat,
    };
    validate(&cfg)?;
    Ok(cfg)
}

/// The outcome of ranking when nothing names a provider.
struct Ranked {
    /// The provider nothing else names.
    provider: String,
    /// The ranked defaults passed over to reach it, each with its reason.
    passed_over: Vec<String>,
    /// A `base_url` override is in play, no choice is free of a key of its
    /// own, and one holds a key, so the caller refuses rather than guess.
    refused: bool,
}

/// The provider nothing else names: the first of `ranked` that config left in
/// place and you can use, with the providers passed over to reach it.
fn ranked_default(
    providers: &BTreeMap<String, ProviderConfig>,
    ranked: &[String],
    generic_key: bool,
    own_server: bool,
) -> Ranked {
    let present: Vec<&ProviderConfig> = ranked
        .iter()
        .filter_map(|name| providers.get(name))
        .collect();
    let Some(&first) = present.first() else {
        // Config disabled every choice: the head of the list names the
        // removal in the caller's error.
        return Ranked {
            provider: ranked[0].clone(),
            passed_over: Vec::new(),
            refused: false,
        };
    };
    let Some((chosen, skipped)) = pick_ranked(&present, |p| usable(p, generic_key, own_server))
    else {
        // Nothing usable. The first stands, and the auth check names its
        // missing key. Under an override that is safe only while no key of
        // a provider's own would be sent.
        let refused = own_server && present.iter().any(|p| p.api_key.is_some());
        return Ranked {
            provider: first.name.clone(),
            passed_over: Vec::new(),
            refused,
        };
    };
    Ranked {
        provider: chosen.name.clone(),
        passed_over: skipped.iter().map(|p| passed_over(p, own_server)).collect(),
        refused: false,
    }
}

/// Whether a provider can be the one nothing else names. It must need no
/// key or hold one, and `generic_key` would serve any provider. With a
/// `base_url` override in play (`own_server`) only a provider that holds no
/// key of its own will do, whatever key was given for the endpoint: none
/// may be sent to an address the user supplied.
fn usable(p: &ProviderConfig, generic_key: bool, own_server: bool) -> bool {
    match &p.api_key_env {
        // Needs no key, unless the config attached one.
        None => !own_server || p.api_key.is_none(),
        Some(_) => !own_server && (generic_key || p.api_key.is_some()),
    }
}

/// A provider the ranking passed over, with the reason: no key is held for
/// it, or a `base_url` override leaves it out.
fn passed_over(p: &ProviderConfig, own_server: bool) -> String {
    match &p.api_key_env {
        Some(var) if !own_server => format!("{} (no {var})", p.name),
        // A provider that needs no key is passed over only by an override.
        _ => format!("{} (base_url is set and no provider is named)", p.name),
    }
}

/// The first usable of `present`, in ranked order, with the providers passed
/// over to reach it. `None` when nothing is usable. `present` is not empty.
fn pick_ranked<'a>(
    present: &[&'a ProviderConfig],
    usable: impl Fn(&ProviderConfig) -> bool,
) -> Option<(&'a ProviderConfig, Vec<&'a ProviderConfig>)> {
    let at = present.iter().position(|p| usable(p))?;
    Some((present[at], present[..at].to_vec()))
}

fn lookup_provider<'a>(
    providers: &'a BTreeMap<String, ProviderConfig>,
    name: &str,
) -> anyhow::Result<&'a ProviderConfig> {
    providers.get(name).ok_or_else(|| {
        let known: Vec<&str> = providers.keys().map(String::as_str).collect();
        anyhow::anyhow!("unknown provider {name:?} (known: {})", known.join(", "))
    })
}

fn parse_layer(raw: Option<&str>, what: &str) -> anyhow::Result<FileConfig> {
    let Some(raw) = raw else {
        return Ok(FileConfig::default());
    };
    toml::from_str(raw).with_context(|| format!("parsing {what}"))
}

fn env_value(env: &[(String, String)], name: &str) -> Option<String> {
    env.iter().find(|(n, _)| n == name).map(|(_, v)| v.clone())
}

/// The user's `trusted_projects`, as paths. A leading `~/` expands against
/// an absolute `HOME`; anything else has to be absolute, since a relative
/// entry would trust whatever directory `gg` runs in.
fn trusted_projects(
    raw: &Option<Vec<String>>,
    env: &[(String, String)],
) -> anyhow::Result<Vec<std::path::PathBuf>> {
    use std::path::PathBuf;
    let home = env_value(env, "HOME")
        .map(PathBuf::from)
        .filter(|home| home.is_absolute());
    raw.iter().flatten().try_fold(Vec::new(), |mut out, entry| {
        let path = home
            .as_deref()
            .and_then(|home| entry.strip_prefix("~/").map(|rest| home.join(rest)))
            .unwrap_or_else(|| PathBuf::from(entry));
        anyhow::ensure!(
            path.is_absolute(),
            "trusted_projects entries must be absolute paths or start with ~/: {entry:?}"
        );
        out.push(path);
        Ok(out)
    })
}

fn pick_num<T: Clone>(user: &Option<T>, project: &Option<T>, default: T) -> T {
    project.clone().or_else(|| user.clone()).unwrap_or(default)
}

/// Validate cross-field rules after merging. Each message names the
/// setting so the user knows exactly what to fix.
fn validate(cfg: &Config) -> anyhow::Result<()> {
    if cfg.base_url.trim().is_empty() {
        anyhow::bail!("base_url must not be empty");
    }
    if cfg.model.trim().is_empty() {
        anyhow::bail!("model must not be empty");
    }
    if cfg.max_tokens == 0 {
        anyhow::bail!("max_tokens must be positive");
    }
    if cfg.context_window == 0 {
        anyhow::bail!("context_window must be positive");
    }
    if cfg.bash_timeout_secs == 0 {
        anyhow::bail!("bash_timeout_secs must be positive");
    }
    if cfg.nested_bash_timeout_secs == 0 {
        anyhow::bail!("nested_bash_timeout_secs must be positive");
    }
    if cfg.request_timeout_secs == 0 {
        anyhow::bail!("request_timeout_secs must be positive");
    }
    for tool in &cfg.tools {
        if tool.trim().is_empty() {
            anyhow::bail!("tools list contains an empty name");
        }
        if !crate::agent::tools::NAMES.contains(&tool.as_str()) {
            anyhow::bail!("unknown tool in tools allowlist: {tool}");
        }
    }
    for p in cfg.providers.values() {
        if p.base_url.trim().is_empty() {
            anyhow::bail!("provider '{}' base_url must not be empty", p.name);
        }
        if p.default_model.trim().is_empty() {
            anyhow::bail!("provider '{}' model must not be empty", p.name);
        }
        if p.max_tokens == 0 {
            anyhow::bail!("provider '{}' max_tokens must be positive", p.name);
        }
        if p.context_window == 0 {
            anyhow::bail!("provider '{}' context_window must be positive", p.name);
        }
    }
    Ok(())
}

/// Parse one env var's string into a typed value, erroring with the var
/// name on garbage. Kept as a free function so tests never mutate
/// process-global environment state.
fn parse_env<T>(raw: Option<String>, name: &str, default: T) -> anyhow::Result<T>
where
    T: std::str::FromStr,
    T::Err: std::error::Error + Send + Sync + 'static,
{
    let Some(raw) = raw else {
        return Ok(default);
    };
    raw.parse()
        .with_context(|| format!("{name}={raw:?} is not a valid number"))
}

/// Resolve the effective tool allowlist: CLI flag > config setting,
/// validated against the names the registry actually offers (the caller
/// knows the registry; config does not — layering).
pub fn resolve_tools(
    cli: Option<Vec<String>>,
    config: Vec<String>,
    registry_names: &[&str],
) -> anyhow::Result<Vec<String>> {
    let chosen = cli.unwrap_or(config);
    for name in &chosen {
        if !registry_names.contains(&name.as_str()) {
            anyhow::bail!("unknown tool in allowlist: {name}");
        }
    }
    Ok(chosen)
}

#[cfg(test)]
mod tests;
