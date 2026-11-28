//! Unit tests for secret hygiene: harvesting, redaction (PEM blocks,
//! ordering, the `Debug` scrub, emitted placeholders), the environment
//! filter, and `~/.gg/keys.toml`.

use std::collections::BTreeMap;
use std::path::Path;

use super::harvest::{Harvested, is_redactable_value};
use super::keys::{apply_keys, load_user_keys, parse_keys, permission_warning};
use super::{
    EnvFilter, EnvPolicy, PRIVATE_KEY_PLACEHOLDER, Redactor, is_credential_url_var_name,
    is_secret_var_name,
};
use crate::config::{Config, providers};

const SECRET: &str = "ghp_abcdefghijklmnop";
const OTHER: &str = "sk-live-qrstuvwxyz0123";

fn env(pairs: &[(&str, &str)]) -> Vec<(String, String)> {
    pairs
        .iter()
        .map(|(n, v)| (n.to_string(), v.to_string()))
        .collect()
}

/// A redactor over `(label, value)` pairs.
fn over(pairs: &[(&str, &str)]) -> Redactor {
    Redactor::from_harvested(
        pairs
            .iter()
            .map(|(label, value)| Harvested {
                value: value.to_string(),
                label: label.to_string(),
            })
            .collect(),
    )
}

fn strip_config() -> Config {
    let mut cfg = Config::default();
    cfg.env_policy = EnvPolicy::Strip;
    cfg
}

// ------------------------------------------------------------ name rules

#[test]
fn secret_names_match_suffixes_and_the_aws_exacts() {
    for name in [
        "GITHUB_TOKEN",
        "MY_API_KEY",
        "NPM_TOKEN",
        "DB_PASSWORD",
        "ADMIN_PASSWD",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "NETRC_AUTH",
        "AZURE_PAT",
        "OPENAI_APIKEY",
        "github_token",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
    ] {
        assert!(is_secret_var_name(name), "{name}");
    }
    for name in [
        "SSH_KEY_PATH",
        "GOOGLE_APPLICATION_CREDENTIALS_FILE",
        "XDG_RUNTIME_DIR",
        "SSH_AUTH_SOCK",
        "CARGO_HOME",
        "DATABASE_HOST",
        "SERVER_PORT",
        "AWS_REGION",
        "AWS_PROFILE",
        "VIRTUAL_ENV",
        "PRINTER_NAME",
        "LOGNAME_USER",
        "SESSION_ID",
        "PATH",
        "HOME",
        "DATABASE_URL",
        "GG_JOB_LOG",
        "GG_PARENT_SESSION",
    ] {
        assert!(!is_secret_var_name(name), "{name}");
    }
    for name in [
        "DATABASE_URL",
        "REDIS_URI",
        "CLICKHOUSE_DSN",
        "AZURE_CONNECTION_STRING",
    ] {
        assert!(is_credential_url_var_name(name), "{name}");
    }
    assert!(!is_credential_url_var_name("HOME_URL_PATH"));
}

#[test]
fn redactable_values_skip_placeholders_paths_and_words() {
    for value in [
        SECRET,
        OTHER,
        "AKIAIOSFODNN7EXAMPLE",
        "aB3dEf7h",
        "12-characters-long",
    ] {
        assert!(is_redactable_value(value), "{value}");
    }
    for value in [
        "",
        "   ",
        "\n\n",
        "[redacted:GITHUB_TOKEN]",
        "/home/u/.gcp/service-account.json",
        "~/secrets/token.txt",
        "changeme",
        "CHANGE-ME-placeholder",
        "your-key-here",
        "XXXXXXXX",
        "short",
        "12345678",
        "abcdefgh",
        "AAAAAAAAAAAAA",
    ] {
        assert!(!is_redactable_value(value), "{value:?}");
    }
    // Surrounding newlines are not part of the value.
    assert!(is_redactable_value(&format!("\n{SECRET}\n")));
}

// ------------------------------------------------------------- harvesting

/// The labels a config harvests, read off its `Debug` output.
fn harvested_labels(cfg: &Config, cwd: &Path, env: &[(String, String)]) -> Vec<String> {
    let debug = format!("{:?}", Redactor::from_config(cfg, cwd, env, None));
    debug
        .match_indices("[redacted:")
        .filter_map(|(at, _)| {
            debug[at..]
                .split_once(']')
                .map(|(label, _)| format!("{label}]"))
        })
        .collect()
}

#[test]
fn provider_keys_are_harvested_from_config_and_environment() {
    let mut cfg = Config::default();
    let head = providers::default_provider();
    let head_label = cfg.providers[&head]
        .api_key_env
        .clone()
        .unwrap_or_else(|| "GG_API_KEY".into());
    cfg.api_key = Some("active-provider-key-0001".into());
    // A provider without `api_key_env` gets a label from its name.
    cfg.providers
        .get_mut("strata")
        .expect("the local preset")
        .api_key = Some(OTHER.into());
    let env = env(&[
        ("GG_API_KEY", "gg-generic-key-123456"),
        ("DEEPSEEK_API_KEY", "deepseek-key-from-env"),
    ]);

    let redactor = Redactor::from_config(&cfg, Path::new("/nonexistent"), &env, None);
    for (value, label) in [
        ("active-provider-key-0001", head_label.as_str()),
        (OTHER, "STRATA_API_KEY"),
        ("gg-generic-key-123456", "GG_API_KEY"),
        ("deepseek-key-from-env", "DEEPSEEK_API_KEY"),
    ] {
        assert_eq!(
            redactor.redact(value),
            format!("[redacted:{label}]"),
            "{value}"
        );
    }
    let mut labels = harvested_labels(&cfg, Path::new("/nonexistent"), &env);
    labels.sort();
    let mut expected = vec![
        format!("[redacted:{head_label}]"),
        "[redacted:STRATA_API_KEY]".to_string(),
        "[redacted:GG_API_KEY]".to_string(),
        "[redacted:DEEPSEEK_API_KEY]".to_string(),
    ];
    expected.sort();
    assert_eq!(labels, expected);
}

#[test]
fn a_short_provider_key_is_not_a_secret() {
    let mut cfg = Config::default();
    cfg.api_key = Some("tiny".into());
    let labels = harvested_labels(&cfg, Path::new("/nonexistent"), &[]);
    assert!(labels.is_empty(), "{labels:?}");
}

#[test]
fn redaction_off_harvests_nothing() {
    let mut cfg = Config::default();
    cfg.redact_secrets = false;
    cfg.api_key = Some(OTHER.into());
    let redactor = Redactor::from_config(
        &cfg,
        Path::new("/nonexistent"),
        &env(&[("GG_API_KEY", SECRET)]),
        None,
    );
    assert_eq!(redactor.redact(OTHER), OTHER);
    assert_eq!(redactor.redact(SECRET), SECRET);
}

#[test]
fn ambient_environment_secrets_and_url_passwords_are_harvested() {
    let cfg = Config::default();
    let env = env(&[
        ("GITHUB_TOKEN", SECRET),
        ("github_token", "lowercase-token-value"), // same name, uppercased label
        (
            "DATABASE_URL",
            "postgres://app:p%40ssw0rd-word@db.example.com/prod",
        ),
        ("REDIS_URL", "redis://cache.internal:6379/0"),
        ("SSH_KEY_PATH", "/home/u/.ssh/id_ed25519"),
        ("API_KEY", "short"),
        ("NOTE", "just a note"),
    ]);
    let redactor = Redactor::from_config(&cfg, Path::new("/nonexistent"), &env, None);
    assert_eq!(redactor.redact(SECRET), "[redacted:GITHUB_TOKEN]");
    assert_eq!(
        redactor.redact("lowercase-token-value"),
        "[redacted:GITHUB_TOKEN]"
    );
    assert_eq!(
        redactor.redact("postgres://app:p%40ssw0rd-word@db.example.com/prod"),
        "postgres://app:[redacted:DATABASE_URL]@db.example.com/prod"
    );
    for untouched in [
        "/home/u/.ssh/id_ed25519",
        "short",
        "just a note",
        "redis://cache.internal:6379/0",
    ] {
        assert_eq!(redactor.redact(untouched), untouched);
    }
}

#[test]
fn url_password_takes_the_last_at_and_the_first_colon() {
    use super::harvest::url_password;
    assert_eq!(
        url_password("mysql://root:s3cret@localhost/db"),
        Some("s3cret")
    );
    assert_eq!(
        url_password("https://user:p@ss:word@host/path"),
        Some("p@ss:word")
    );
    assert_eq!(
        url_password("https://:only-password@host"),
        Some("only-password")
    );
    assert_eq!(url_password("postgres://host/db"), None);
    assert_eq!(url_password("postgres://user@host/db"), None);
    assert_eq!(url_password("postgres://user:@host/db"), None);
    assert_eq!(url_password("not a url"), None);
    assert_eq!(url_password("://user:pw@host"), None);
    assert_eq!(url_password("a b://user:pw@host"), None);
}

#[test]
fn dotenv_files_are_harvested_with_export_quotes_and_comments_handled() {
    let dir = tempfile::tempdir().unwrap();
    std::fs::write(
        dir.path().join(".env"),
        "# comment\n\
         \n\
         DB_PASSWORD=\"quoted-passw0rd-value\"\n\
         export STRIPE_KEY='single-quoted-key-value'\n\
         PLAIN_TOKEN=plain-token-value-01 # trailing comment\n\
         SHORT_TOKEN=abc\n\
         DATABASE_URL=mysql://app:dotenv-p4ss@db/local\n\
         HOST_NAME=not-a-secret\n\
         no_equals_here\n",
    )
    .unwrap();
    std::fs::write(
        dir.path().join(".env.local"),
        "DB_PASSWORD=local-override-passw0rd\n",
    )
    .unwrap();

    let redactor = Redactor::from_config(&Config::default(), dir.path(), &[], None);
    let out = redactor.redact(
        "quoted-passw0rd-value single-quoted-key-value plain-token-value-01 dotenv-p4ss \
         local-override-passw0rd",
    );
    assert_eq!(
        out,
        "[redacted:DB_PASSWORD] [redacted:STRIPE_KEY] [redacted:PLAIN_TOKEN] \
         [redacted:DATABASE_URL] [redacted:DB_PASSWORD]"
    );
    assert_eq!(redactor.redact("abc"), "abc");
    assert_eq!(redactor.redact("not-a-secret"), "not-a-secret");
}

#[test]
fn dotenv_parsing_rules() {
    use super::harvest::parse_dotenv;
    let pairs: BTreeMap<String, String> = parse_dotenv(
        "A=1\nexport B = \"two\"\n  C='three'  \nD=four # five\nE=\"unbalanced\nF=six#seven\n",
    )
    .into_iter()
    .collect();
    assert_eq!(pairs["A"], "1");
    assert_eq!(pairs["B"], "two");
    assert_eq!(pairs["C"], "three");
    assert_eq!(pairs["D"], "four");
    assert_eq!(pairs["E"], "\"unbalanced");
    assert_eq!(pairs["F"], "six#seven");
}

#[test]
fn aws_credentials_are_harvested_case_insensitively_across_profiles() {
    let dir = tempfile::tempdir().unwrap();
    let aws = dir.path().join(".aws");
    std::fs::create_dir_all(&aws).unwrap();
    std::fs::write(
        aws.join("credentials"),
        "[default]\n\
         aws_access_key_id = AKIAIOSFODNN7EXAMPLE\n\
         aws_secret_access_key = wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY\n\
         # a comment\n\
         [prod]\n\
         AWS_SESSION_TOKEN = \"IQoJb3JpZ2luX2VjEL//////////\"\n\
         region = us-east-1\n",
    )
    .unwrap();

    let redactor = Redactor::from_config(&Config::default(), dir.path(), &[], Some(dir.path()));
    assert_eq!(
        redactor.redact("AKIAIOSFODNN7EXAMPLE"),
        "[redacted:AWS_ACCESS_KEY_ID]"
    );
    assert_eq!(
        redactor.redact("wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"),
        "[redacted:AWS_SECRET_ACCESS_KEY]"
    );
    assert_eq!(
        redactor.redact("IQoJb3JpZ2luX2VjEL//////////"),
        "[redacted:AWS_SESSION_TOKEN]"
    );
    assert_eq!(redactor.redact("us-east-1"), "us-east-1");
    // No home, or no file: nothing to read, and no failure.
    let none = Redactor::from_config(&Config::default(), dir.path(), &[], None);
    assert_eq!(none.redact("AKIAIOSFODNN7EXAMPLE"), "AKIAIOSFODNN7EXAMPLE");
}

// -------------------------------------------------------------- redaction

const PRIVATE_KEY: &str =
    "-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY-----\n";
const CERTIFICATE: &str = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n";
const PUBLIC_KEY: &str = "-----BEGIN PUBLIC KEY-----\nMIIBIjAN\n-----END PUBLIC KEY-----\n";

#[test]
fn pem_private_keys_are_masked_and_certificates_are_not() {
    let redactor = Redactor::empty();
    assert_eq!(
        redactor.redact(PRIVATE_KEY),
        format!("{PRIVATE_KEY_PLACEHOLDER}\n")
    );
    assert_eq!(redactor.redact(CERTIFICATE), CERTIFICATE);
    assert_eq!(redactor.redact(PUBLIC_KEY), PUBLIC_KEY);
    assert_eq!(
        redactor.redact(&format!("{CERTIFICATE}{PRIVATE_KEY}{PUBLIC_KEY}")),
        format!("{CERTIFICATE}{PRIVATE_KEY_PLACEHOLDER}\n{PUBLIC_KEY}")
    );
    // A header with no footer runs to the end of the text.
    assert_eq!(
        redactor.redact("key:\n-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1r"),
        format!("key:\n{PRIVATE_KEY_PLACEHOLDER}")
    );
    // The first footer of another kind does not end the block.
    assert_eq!(
        redactor.redact(&format!(
            "-----BEGIN EC PRIVATE KEY-----\nbody\n{CERTIFICATE}-----END EC PRIVATE KEY-----\n"
        )),
        format!("{PRIVATE_KEY_PLACEHOLDER}\n")
    );
    // Blocks after text, and one after another: each is masked in place.
    assert_eq!(
        redactor.redact(&format!("lead-in\n{PRIVATE_KEY}between\n{PRIVATE_KEY}tail")),
        format!("lead-in\n{PRIVATE_KEY_PLACEHOLDER}\nbetween\n{PRIVATE_KEY_PLACEHOLDER}\ntail")
    );
    // Entries and a PEM block in one text.
    let both = over(&[("GITHUB_TOKEN", SECRET)]);
    assert_eq!(
        both.redact(&format!("token {SECRET}\n{PRIVATE_KEY}")),
        format!("token [redacted:GITHUB_TOKEN]\n{PRIVATE_KEY_PLACEHOLDER}\n")
    );
}

#[test]
fn longest_value_is_replaced_first() {
    let redactor = over(&[("SHORT", "abcdef123456"), ("LONG", "abcdef1234567890")]);
    assert_eq!(redactor.redact("abcdef1234567890"), "[redacted:LONG]");
    assert_eq!(redactor.redact("abcdef123456"), "[redacted:SHORT]");
    // Every occurrence, and a value given twice keeps its first label.
    let twice = over(&[("FIRST", "sk-first-000000"), ("SECOND", "sk-first-000000")]);
    assert_eq!(
        twice.redact("sk-first-000000 and sk-first-000000"),
        "[redacted:FIRST] and [redacted:FIRST]"
    );
    assert_eq!(
        format!("{twice:?}").matches("[redacted:").count(),
        1,
        "one entry per value"
    );
}

#[test]
fn debug_prints_labels_and_counts_never_values() {
    let redactor = over(&[("GITHUB_TOKEN", SECRET), ("OTHER", OTHER)]);
    let debug = format!("{redactor:?}");
    assert!(!debug.contains(SECRET), "{debug}");
    assert!(!debug.contains(OTHER), "{debug}");
    assert!(debug.contains("entries: 2"), "{debug}");
    assert!(debug.contains("[redacted:GITHUB_TOKEN]"), "{debug}");
    assert!(debug.contains("[redacted:OTHER]"), "{debug}");
}

#[test]
fn emitted_placeholders_are_tracked_for_the_session() {
    let redactor = over(&[("GITHUB_TOKEN", SECRET)]);
    assert_eq!(redactor.emitted_placeholder_in(SECRET), None);
    assert_eq!(
        redactor.emitted_placeholder_in("[redacted:GITHUB_TOKEN]"),
        None,
        "a placeholder nobody has emitted yet is not refused"
    );
    let out = redactor.redact(&format!("use {SECRET} here"));
    assert_eq!(out, "use [redacted:GITHUB_TOKEN] here");
    assert_eq!(
        redactor.emitted_placeholder_in(&out),
        Some("[redacted:GITHUB_TOKEN]".into())
    );
    assert_eq!(redactor.emitted_placeholder_in("nothing here"), None);
    // A clone shares the set, so the registry and a tool see the same.
    let clone = redactor.clone();
    assert_eq!(
        clone.emitted_placeholder_in(&out),
        Some("[redacted:GITHUB_TOKEN]".into())
    );
}

// ---------------------------------------------------------- environment

#[test]
fn should_strip_follows_the_policy_the_preserved_names_and_the_name_rules() {
    let keep = EnvFilter::from_config(&Config::default());
    assert!(!keep.should_strip("GITHUB_TOKEN"));

    let mut cfg = strip_config();
    cfg.env_passthrough = vec!["KEEP_ME_TOKEN".into(), "  ".into()];
    let strip = EnvFilter::from_config(&cfg);
    assert!(strip.should_strip("GITHUB_TOKEN"));
    assert!(strip.should_strip("github_token"));
    assert!(strip.should_strip("AWS_ACCESS_KEY_ID"));
    assert!(!strip.should_strip("KEEP_ME_TOKEN"));
    assert!(!strip.should_strip("GG_API_KEY"));
    for provider in cfg.providers.values() {
        if let Some(var) = &provider.api_key_env {
            assert!(!strip.should_strip(var), "{var} is gg's own provider key");
        }
    }
    for name in [
        "SSH_KEY_PATH",
        "PATH",
        "HOME",
        "GG_JOB_LOG",
        "GG_NEST_DEPTH",
    ] {
        assert!(!strip.should_strip(name), "{name}");
    }
    assert!(!EnvFilter::none().should_strip("GITHUB_TOKEN"));
}

/// `apply` removes exactly what `should_strip` says, whatever the process
/// environment holds: a `Strip` filter leaves no secret-shaped variable in
/// a child, a `Redact` one leaves the environment as it was.
#[tokio::test]
async fn apply_removes_what_should_strip_says_and_nothing_else() {
    async fn child_env(filter: &EnvFilter) -> BTreeMap<String, String> {
        let mut cmd = tokio::process::Command::new("env");
        filter.apply(&mut cmd);
        let out = cmd.output().await.expect("env runs");
        String::from_utf8_lossy(&out.stdout)
            .lines()
            .filter_map(|line| {
                line.split_once('=')
                    .map(|(k, v)| (k.to_string(), v.to_string()))
            })
            .collect()
    }
    let mut cfg = strip_config();
    cfg.env_passthrough = vec!["PATH".into()];
    let strip = EnvFilter::from_config(&cfg);
    let before: BTreeMap<String, String> = std::env::vars().collect();
    let after = child_env(&strip).await;
    for (name, value) in &before {
        if strip.should_strip(name) {
            assert!(!after.contains_key(name), "{name} should be stripped");
        } else {
            assert_eq!(after.get(name), Some(value), "{name} should be kept");
        }
    }
    let redact = EnvFilter::from_config(&Config::default());
    assert_eq!(child_env(&redact).await, before);
}

// ------------------------------------------------------------- keys.toml

#[test]
fn keys_toml_parses_a_flat_table_of_strings() {
    let keys =
        parse_keys("# a comment\nglm-coding-plan = \"sk-one\"\n\"my-provider\" = 'sk-two'\n")
            .unwrap();
    assert_eq!(
        keys,
        BTreeMap::from([
            ("glm-coding-plan".to_string(), "sk-one".to_string()),
            ("my-provider".to_string(), "sk-two".to_string()),
        ])
    );
    let err = parse_keys("deepseek = ").unwrap_err();
    assert!(format!("{err:#}").contains("keys.toml"), "{err:#}");
    let err = parse_keys("deepseek = 1234567890").unwrap_err();
    assert!(
        format!("{err:#}").contains("`deepseek` must be a string"),
        "{err:#}"
    );
    let err = parse_keys("[deepseek]\napi_key = \"x\"\n").unwrap_err();
    assert!(
        format!("{err:#}").contains("`deepseek` must be a string"),
        "{err:#}"
    );
}

#[test]
fn keys_fill_a_provider_left_keyless_under_its_canonical_name() {
    let mut providers = providers::builtin_providers();
    let head = providers::default_provider();
    let head_key = format!("sk-for-{head}-0000000");
    if let Some(p) = providers.get_mut("deepseek") {
        p.api_key = Some("from-config-file".into());
    }
    apply_keys(
        &mut providers,
        &BTreeMap::from([
            (head.clone(), head_key.clone()),
            ("zai-coding-plan".into(), "alias-key-000000".into()),
            ("deepseek".into(), "from-keys-file".into()),
            ("strata".into(), "   ".into()),
            ("nobody".into(), "orphan-key-000000".into()),
        ]),
    );
    assert_eq!(providers[&head].api_key.as_deref(), Some(head_key.as_str()));
    assert_eq!(
        providers["deepseek"].api_key.as_deref(),
        Some("from-config-file")
    );
    assert_eq!(providers["strata"].api_key, None);
}

#[cfg(unix)]
#[test]
fn user_keys_are_read_with_a_warning_when_group_or_others_can_read_them() {
    use std::os::unix::fs::PermissionsExt;

    let home = tempfile::tempdir().unwrap();
    assert_eq!(load_user_keys(Some(home.path())).unwrap(), (None, None));
    assert_eq!(load_user_keys(None).unwrap(), (None, None));

    let gg = home.path().join(".gg");
    std::fs::create_dir_all(&gg).unwrap();
    let path = gg.join("keys.toml");
    std::fs::write(&path, "deepseek = \"from-keys-file\"\n").unwrap();

    std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o644)).unwrap();
    let (raw, warning) = load_user_keys(Some(home.path())).unwrap();
    assert_eq!(raw.as_deref(), Some("deepseek = \"from-keys-file\"\n"));
    let warning = warning.expect("a world-readable keys file warns");
    assert!(warning.contains("chmod 600 ~/.gg/keys.toml"), "{warning}");
    assert!(warning.contains("644"), "{warning}");
    assert_eq!(permission_warning(&path), Some(warning));

    std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600)).unwrap();
    assert_eq!(permission_warning(&path), None);
    std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o640)).unwrap();
    assert!(permission_warning(&path).is_some());
    std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o400)).unwrap();
    assert_eq!(permission_warning(&path), None);
    assert_eq!(permission_warning(&gg.join("absent.toml")), None);
}

#[cfg(not(unix))]
#[test]
fn user_keys_are_read_without_a_permission_warning() {
    let home = tempfile::tempdir().unwrap();
    let gg = home.path().join(".gg");
    std::fs::create_dir_all(&gg).unwrap();
    std::fs::write(gg.join("keys.toml"), "deepseek = \"k\"\n").unwrap();
    let (raw, warning) = load_user_keys(Some(home.path())).unwrap();
    assert_eq!(raw.as_deref(), Some("deepseek = \"k\"\n"));
    assert_eq!(warning, None);
}
