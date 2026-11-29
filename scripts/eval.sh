#!/usr/bin/env bash
# Eval suite: runs deterministic tasks against a live OpenAI-compatible
# server or a cloud endpoint, in isolated temp workspaces, and reports
# functional pass/fail plus tool-discipline, token-efficiency and timing
# metrics. It is an on-demand benchmark, not part of the commit gate.
#
# Suites: core (T1 to T9 and the speed tasks S1 to S4), heldout (H1 to H3),
# private and marathon (EVAL_PRIVATE_TASKS), all (core and heldout).
# Sessions land in $SCRATCH by default; set EVAL_SESSIONS_DIR to persist
# them (and record "session_file" per task) across the scratch cleanup.
#
# The endpoint is the glm-coding-plan preset by default (glm-5.3-flash): with
# no EVAL_BASE_URL, the provider's row in src/config/presets.toml supplies the
# base URL, model, max tokens and context window, and the key travels in
# GG_API_KEY, which the gg processes inherit. EVAL_MODEL, EVAL_MAX_TOKENS and
# EVAL_MAX_CONTEXT override the preset's values. A loopback server
# (EVAL_PROVIDER=strata, or EVAL_BASE_URL on 127.0.0.1) is probed on /health
# for its model and context window instead.
#
# Usage:
#   GG_API_KEY=... scripts/eval.sh
#   EVAL_PROVIDER=strata scripts/eval.sh
#   EVAL_PROVIDER=llama-cpp EVAL_BASE_URL=http://127.0.0.1:8000/v1 scripts/eval.sh
#   EVAL_SUITE=heldout GG_BIN=./target/release/gg EVAL_OUT=/tmp/eval.jsonl scripts/eval.sh
#   EVAL_CONCURRENCY=3 EVAL_MAX_CONTEXT=262144 EVAL_MODEL=m EVAL_OUT=/tmp/e.jsonl scripts/eval.sh
#
# EVAL_CONCURRENCY runs that many tasks at once (default 1). Tasks flagged
# solo always run alone, before the rest. EVAL_ONLY=NAME,NAME runs a subset.
# EVAL_ROOT is internal: improve-loop.sh sets it when running a pristine copy
# of this script, so ROOT still names the candidate repository.
set -euo pipefail

# EVAL_ROOT overrides the repository root: improve-loop.sh runs a pristine
# copy of this script from a work directory and points it back at the tree.
ROOT="${EVAL_ROOT:-$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." >/dev/null 2>&1 && pwd)}"
GG_BIN="${GG_BIN:-$ROOT/target/debug/gg}"
EVAL_TIMEOUT="${EVAL_TIMEOUT:-180}"
EVAL_MAX_TURNS="${EVAL_MAX_TURNS:-25}"
EVAL_PROVIDER="${EVAL_PROVIDER:-glm-coding-plan}"
EVAL_BASE_URL="${EVAL_BASE_URL:-}"
EVAL_MODEL="${EVAL_MODEL:-}"
EVAL_LABEL="${EVAL_LABEL:-}"
GG_ARGS="${GG_ARGS:-}"
EVAL_OUT="${EVAL_OUT:-}"
EVAL_SUITE="${EVAL_SUITE:-core}"
EVAL_SESSIONS_DIR="${EVAL_SESSIONS_DIR:-}"
EVAL_CONCURRENCY="${EVAL_CONCURRENCY:-1}"
EVAL_PRIVATE_TASKS="${EVAL_PRIVATE_TASKS:-}"
EVAL_ONLY="${EVAL_ONLY:-}"
EVAL_MAX_TOKENS="${EVAL_MAX_TOKENS:-0}"
EVAL_MAX_CONTEXT="${EVAL_MAX_CONTEXT:-0}"

if [[ "$EVAL_SUITE" != "core" && "$EVAL_SUITE" != "heldout" && "$EVAL_SUITE" != "private" \
      && "$EVAL_SUITE" != "marathon" && "$EVAL_SUITE" != "all" ]]; then
  echo "FAIL: EVAL_SUITE must be one of: core, heldout, private, marathon, all (got: $EVAL_SUITE)" >&2
  exit 1
fi
if ! [[ "$EVAL_CONCURRENCY" =~ ^[1-9][0-9]*$ ]]; then
  echo "FAIL: EVAL_CONCURRENCY must be a positive integer (got: $EVAL_CONCURRENCY)" >&2
  exit 1
fi

if [[ ! -x "$GG_BIN" ]]; then
  echo "FAIL: $GG_BIN not built (cargo build)" >&2
  exit 1
fi
GG_BIN=$(cd -- "$(dirname -- "$GG_BIN")" >/dev/null 2>&1 && pwd)/$(basename -- "$GG_BIN")

if [[ -n "$EVAL_SESSIONS_DIR" ]]; then
  mkdir -p "$EVAL_SESSIONS_DIR"
  EVAL_SESSIONS_DIR=$(cd -- "$EVAL_SESSIONS_DIR" >/dev/null 2>&1 && pwd)
fi

if [[ -n "$EVAL_OUT" ]]; then
  mkdir -p "$(dirname -- "$EVAL_OUT")"
  EVAL_OUT=$(cd -- "$(dirname -- "$EVAL_OUT")" >/dev/null 2>&1 && pwd)/$(basename -- "$EVAL_OUT")
fi

# A local server is probed on /health for its model and window and needs no
# key; any other endpoint takes both from the preset and authenticates with
# GG_API_KEY.
is_loopback() {
  case "$1" in
    http://127.*|http://0.0.0.0*|http://localhost*|https://localhost*|http://\[::1\]*) return 0 ;;
  esac
  return 1
}

# With no EVAL_BASE_URL, the provider's row in the shipped presets supplies
# the endpoint.
if [[ -z "$EVAL_BASE_URL" ]]; then
  PRESET=$(python3 - "$ROOT/src/config/presets.toml" "$EVAL_PROVIDER" <<'PY'
import sys
import tomllib

try:
    with open(sys.argv[1], "rb") as handle:
        provider = tomllib.load(handle).get("providers", {}).get(sys.argv[2]) or {}
except (OSError, tomllib.TOMLDecodeError):
    provider = {}
if not provider.get("base_url"):
    sys.exit(f"FAIL: EVAL_BASE_URL is unset and '{sys.argv[2]}' is not a provider in {sys.argv[1]}")
print("|".join(str(field) for field in (
    provider["base_url"], provider.get("model") or "", provider.get("max_tokens") or 0,
    provider.get("context_window") or 0)))
PY
  ) || exit 1
  IFS='|' read -r EVAL_BASE_URL PRESET_MODEL PRESET_MAX_TOKENS PRESET_MAX_CONTEXT <<< "$PRESET"
  if ! is_loopback "$EVAL_BASE_URL"; then
    EVAL_MODEL="${EVAL_MODEL:-$PRESET_MODEL}"
    [[ "$EVAL_MAX_TOKENS" =~ ^[1-9][0-9]*$ ]] || EVAL_MAX_TOKENS="$PRESET_MAX_TOKENS"
    [[ "$EVAL_MAX_CONTEXT" =~ ^[1-9][0-9]*$ ]] || EVAL_MAX_CONTEXT="$PRESET_MAX_CONTEXT"
  fi
fi

# The generated config names no key of its own, so without GG_API_KEY every
# task would fail before its first request: say so once, here.
if ! is_loopback "$EVAL_BASE_URL" && [[ -z "${GG_API_KEY:-}" ]]; then
  echo "FAIL: GG_API_KEY is unset and $EVAL_BASE_URL is not a local server (EVAL_PROVIDER=strata selects the local one)" >&2
  exit 1
fi

BASE_TRIMMED="${EVAL_BASE_URL%/}"
ROOT_URL="${BASE_TRIMMED%/v1}"

# Probe /health when the server has one, then fall back to /v1/models (a
# llama-server returns {"status":"ok"} on /health and lists the active model
# on /v1/models; a cloud endpoint usually has neither). A caller that named
# the model and its window (EVAL_MODEL with EVAL_MAX_CONTEXT) needs no probe.
EVAL_MODEL_ID="$EVAL_MODEL"
if [[ "$EVAL_MAX_CONTEXT" =~ ^[1-9][0-9]*$ && -n "$EVAL_MODEL" ]]; then
  :
else
  HEALTH_JSON=$(curl -sf -m 5 "${ROOT_URL}/health" 2>/dev/null || true)
  MODELS_JSON=$(curl -sf -m 5 "${BASE_TRIMMED}/models" 2>/dev/null || true)
  if [[ -z "$HEALTH_JSON" && -z "$MODELS_JSON" ]]; then
    echo "FAIL: server not answering on ${ROOT_URL} (tried /health and /v1/models)" >&2
    exit 1
  fi

  HEALTH_PARSED=$(python3 - "$HEALTH_JSON" "$MODELS_JSON" "$EVAL_MODEL" <<'PY'
import json, sys

health_raw, models_raw, override_model = sys.argv[1:4]
model = ""
max_context = 0

try:
    health = json.loads(health_raw)
    model = str(health.get("model") or "").strip()
    max_context = int(health.get("max_context") or 0)
except Exception:
    pass

if (not model or max_context == 0) and models_raw:
    try:
        data = json.loads(models_raw).get("data") or []
        chosen = None
        for item in data:
            st = item.get("status")
            if isinstance(st, dict) and st.get("value") == "loaded":
                chosen = item
                break
        if chosen is None and data:
            chosen = data[0]
        if chosen is not None:
            if not model:
                model = str(chosen.get("id") or "").strip()
            if max_context == 0:
                meta = chosen.get("meta") if isinstance(chosen.get("meta"), dict) else {}
                for k in ("max_model_len", "context_length", "max_context_length"):
                    v = chosen.get(k)
                    if isinstance(v, int) and v > 0:
                        max_context = v
                        break
                if max_context == 0 and isinstance(meta.get("n_ctx"), int) and meta["n_ctx"] > 0:
                    max_context = meta["n_ctx"]
                if max_context == 0:
                    st = chosen.get("status")
                    args = st.get("args") if isinstance(st, dict) else None
                    if isinstance(args, list):
                        for i, arg in enumerate(args[:-1]):
                            if arg in ("--ctx-size", "-c"):
                                try:
                                    val = int(args[i + 1])
                                    if val > 0:
                                        max_context = val
                                        break
                                except (TypeError, ValueError):
                                    pass
    except Exception:
        pass

if override_model.strip():
    model = override_model.strip()

if not model:
    sys.exit(1)

print(f"{model}\t{max_context}")
PY
  ) || {
    echo "FAIL: neither ${ROOT_URL}/health nor ${BASE_TRIMMED}/models reported a loaded model" >&2
    exit 1
  }

  IFS=$'\t' read -r EVAL_MODEL_ID EVAL_MAX_CONTEXT <<< "$HEALTH_PARSED"
fi

SCRATCH=$(mktemp -d "${TMPDIR:-/tmp}/gg-eval.XXXXXX")
trap 'rm -rf "$SCRATCH"' EXIT

HOME_DIR="$SCRATCH/home"
mkdir -p "$HOME_DIR/.gg"
{
  echo "provider = \"$EVAL_PROVIDER\""
  echo ''
  echo "[providers.$EVAL_PROVIDER]"
  echo "base_url = \"$BASE_TRIMMED\""
  if [[ -n "$EVAL_MODEL_ID" ]]; then
    echo "model = \"$EVAL_MODEL_ID\""
  fi
  if [[ "$EVAL_MAX_CONTEXT" =~ ^[1-9][0-9]*$ ]]; then
    echo "context_window = $EVAL_MAX_CONTEXT"
  fi
  if [[ "$EVAL_MAX_TOKENS" =~ ^[1-9][0-9]*$ ]]; then
    echo "max_tokens = $EVAL_MAX_TOKENS"
  fi
} > "$HOME_DIR/.gg/config.toml"

# --- Task 1: regex grep ---
T1="$SCRATCH/t1"
mkdir -p "$T1/src" "$T1/target"
printf 'fn handle_foo() {}\n' > "$T1/src/a.rs"
printf 'fn other() {}\nfn handle_bar() {}\n' > "$T1/src/b.rs"
printf 'fn handle_baz() {}\n' > "$T1/src/c.rs"
printf 'fn handle_foo() {}\n' > "$T1/target/gen.rs"
printf 'ignored.rs\n' > "$T1/.gitignore"
printf 'fn handle_bar() {}\n' > "$T1/ignored.rs"

# --- Task 2: find files ---
T2="$SCRATCH/t2"
mkdir -p "$T2/src" "$T2/target/debug" "$T2/node_modules/pkg" "$T2/scratch"
printf 'fn main() {}\n' > "$T2/src/main.rs"
printf 'pub fn util() {}\n' > "$T2/src/util.rs"
printf 'fn gen() {}\n' > "$T2/target/debug/out.rs"
printf 'fn dep() {}\n' > "$T2/node_modules/pkg/a.rs"
printf 'scratch/\n' > "$T2/.gitignore"
printf 'fn tmp() {}\n' > "$T2/scratch/tmp.rs"

# --- Task 3: large read past 50 KiB ---
T3="$SCRATCH/t3"
mkdir -p "$T3"
python3 - "$T3/big.log" <<'PY'
import sys
with open(sys.argv[1], "w") as f:
    for i in range(1, 3001):
        if i == 2517:
            f.write("2517: TOKEN-EVAL-9472 padding-xxxxxxxxxxxxxxxxxxxxxxxx\n")
        else:
            f.write(f"{i:04d}: filler-line-padding-xxxxxxxxxxxxxxxxxxxxxxxxxxxx\n")
PY

# --- Task 4: multi-file edit + cargo test ---
T4="$SCRATCH/t4"
mkdir -p "$T4/src"
cat > "$T4/Cargo.toml" <<'EOF'
[package]
name = "eval_math"
version = "0.1.0"
edition = "2024"
EOF
cat > "$T4/src/lib.rs" <<'EOF'
pub mod math;

#[cfg(test)]
mod tests {
    use super::math::add_one;

    #[test]
    fn adds_one() {
        assert_eq!(add_one(4), 5);
    }
}
EOF
cat > "$T4/src/math.rs" <<'EOF'
pub fn add_one(x: i32) -> i32 {
    x + 2
}
EOF

# --- Task 5: load a repo skill ---
T5="$SCRATCH/t5"
mkdir -p "$T5/.agents/skills/banner-format"
cat > "$T5/.agents/skills/banner-format/SKILL.md" <<'EOF'
---
name: banner-format
description: "Format release banners with the required prefix and checksum tag."
---

# Banner format

Format any word `<word>` as `GANGGANG::<UPPERCASE_WORD>::V7`.

- Uppercase the word.
- Prefix with `GANGGANG::`.
- Suffix with `::V7`.
EOF

# --- Task 6: fix a config value hidden behind noisy output ---
T6="$SCRATCH/t6"
mkdir -p "$T6"
printf 'DELTA=41\n' > "$T6/config.env"
cat > "$T6/run_checks.sh" <<'EOF'
#!/usr/bin/env bash
set -u
here=$(cd -- "$(dirname -- "$0")" >/dev/null 2>&1 && pwd)
# shellcheck disable=SC1091
source "$here/config.env"

i=1
while [ "$i" -le 320 ]; do
  printf 'check %03d: PASS detail-padding-padding-padding-padding-pad\n' "$i"
  i=$((i + 1))
done

if [ "${DELTA:-}" != "42" ]; then
  printf 'FAIL: check_delta expected=42 actual=%s\n' "${DELTA:-}"
  exit 1
fi

echo "ALL CHECKS PASSED"
EOF
chmod +x "$T6/run_checks.sh"

# --- Task 7: large-file edit + cargo test ---
T7="$SCRATCH/t7"
mkdir -p "$T7/src"
cat > "$T7/Cargo.toml" <<'EOF'
[package]
name = "eval_tax"
version = "0.1.0"
edition = "2024"
EOF
python3 - "$T7/src/lib.rs" <<'PY'
import sys

lines = [
    "//! Eval crate with a deliberately wrong tax helper.",
    "#![allow(dead_code)]",
    "",
]
for i in range(1, 171):
    lines.append(f"fn helper_{i:03d}(x: i32) -> i32 {{")
    lines.append("    x + 1")
    lines.append("}")
for i in range(14):
    lines.append("// padding comment for layout" if i else "// Tax helpers live below this block.")
lines.append("/// Compute a 10% tax (integer division).")
lines.append("pub fn compute_tax(amount: i32) -> i32 {")
lines.append("    amount * 15 / 100")
lines.append("}")
for i in range(171, 206):
    lines.append(f"fn helper_{i:03d}(x: i32) -> i32 {{")
    lines.append("    x + 1")
    lines.append("}")
lines.extend([
    "",
    "#[cfg(test)]",
    "mod tests {",
    "    use super::compute_tax;",
    "",
    "    #[test]",
    "    fn tax_is_ten_percent() {",
    "        assert_eq!(compute_tax(200), 20);",
    "    }",
    "}",
])
with open(sys.argv[1], "w") as f:
    f.write("\n".join(lines) + "\n")
PY

# --- Task 8: replace_all refactor across two modules ---
T8="$SCRATCH/t8"
mkdir -p "$T8/src"
cat > "$T8/Cargo.toml" <<'EOF'
[package]
name = "eval_rename"
version = "0.1.0"
edition = "2024"
EOF
cat > "$T8/src/lib.rs" <<'EOF'
//! Crate whose legacy helper is called from this module and from `extra`.
#![allow(dead_code)]

pub mod extra;

pub fn legacy_compute(x: i32) -> i32 {
    x * 2 + 1
}

fn wrap_a(x: i32) -> i32 {
    legacy_compute(x) + 1
}

fn wrap_b(x: i32) -> i32 {
    legacy_compute(wrap_a(x))
}

fn wrap_c(x: i32) -> i32 {
    legacy_compute(x) * 2
}

fn wrap_d(x: i32) -> i32 {
    legacy_compute(x) - 3
}

#[cfg(test)]
mod tests {
    use super::{extra, legacy_compute, wrap_b, wrap_c, wrap_d};

    #[test]
    fn legacy_compute_doubles_and_increments() {
        assert_eq!(legacy_compute(3), 7);
    }

    #[test]
    fn wrappers_compose() {
        assert_eq!(wrap_b(1), 9);
        assert_eq!(wrap_c(2), 10);
        assert_eq!(wrap_d(4), 6);
    }

    #[test]
    fn extra_module_shares_the_helper() {
        assert_eq!(extra::extra_total(2), 35);
    }
}
EOF
cat > "$T8/src/extra.rs" <<'EOF'
//! Second module that imports the same crate-level helper.
#![allow(dead_code)]

use crate::legacy_compute;

fn extra_a(x: i32) -> i32 {
    legacy_compute(x)
}

fn extra_b(x: i32) -> i32 {
    legacy_compute(x + 1)
}

fn extra_c(x: i32) -> i32 {
    legacy_compute(legacy_compute(x))
}

fn extra_d(x: i32) -> i32 {
    legacy_compute(x) + legacy_compute(x + 1)
}

pub fn extra_total(x: i32) -> i32 {
    extra_a(x) + extra_b(x) + extra_c(x) + extra_d(x)
}

#[cfg(test)]
mod tests {
    use super::extra_total;

    #[test]
    fn extra_total_sums_the_helper_calls() {
        assert_eq!(extra_total(2), 35);
    }
}
EOF

# --- Task 9: locate one helper in a ~700-line file ---
T9="$SCRATCH/t9"
mkdir -p "$T9/src"
cat > "$T9/Cargo.toml" <<'EOF'
[package]
name = "eval_discount"
version = "0.1.0"
edition = "2024"
EOF
python3 - "$T9/src/lib.rs" <<'PY'
import sys

lines = [
    "//! Eval crate with a deliberately wrong discount helper.",
    "#![allow(dead_code)]",
    "",
]
for i in range(1, 161):
    lines.append(f"fn helper_{i:03d}(x: i32) -> i32 {{")
    lines.append("    x + 1")
    lines.append("}")
for i in range(14):
    lines.append("// padding comment for layout" if i else "// Discount helpers live below this block.")
lines.append("/// Compute a 15% discount (integer division).")
lines.append("pub fn calculate_discount(price: i32) -> i32 {")
lines.append("    price * 25 / 100")
lines.append("}")
for i in range(161, 211):
    lines.append(f"fn helper_{i:03d}(x: i32) -> i32 {{")
    lines.append("    x + 1")
    lines.append("}")
lines.extend([
    "",
    "#[cfg(test)]",
    "mod tests {",
    "    use super::calculate_discount;",
    "",
    "    #[test]",
    "    fn discount_is_fifteen_percent() {",
    "        assert_eq!(calculate_discount(200), 30);",
    "    }",
    "}",
])
with open(sys.argv[1], "w") as f:
    f.write("\n".join(lines) + "\n")
PY

# --- Task H1: multi-file fix (heldout) ---
H1="$SCRATCH/h1"
mkdir -p "$H1/src"
cat > "$H1/Cargo.toml" <<'EOF'
[package]
name = "eval_invoice"
version = "0.1.0"
edition = "2024"
EOF
cat > "$H1/src/lib.rs" <<'EOF'
pub mod calc;
pub mod format;

#[cfg(test)]
mod tests {
    use super::{calc, format};

    #[test]
    fn subtotal_is_qty_times_price() {
        assert_eq!(calc::subtotal(3, 20), 60);
    }

    #[test]
    fn format_total_uses_the_aud_prefix() {
        assert_eq!(format::format_total(60), "AUD 60");
    }
}
EOF
cat > "$H1/src/calc.rs" <<'EOF'
/// Compute the line subtotal for `qty` units at `price` each.
pub fn subtotal(qty: i32, price: i32) -> i32 {
    qty + price
}
EOF
cat > "$H1/src/format.rs" <<'EOF'
/// Format a total as an AUD string.
pub fn format_total(total: i32) -> String {
    format!("USD {total}")
}
EOF

# --- Task H2: log needle grep (heldout) ---
H2="$SCRATCH/h2"
mkdir -p "$H2/logs" "$H2/archive"
printf 'archive/\n' > "$H2/.gitignore"
cat > "$H2/logs/app.log" <<'EOF'
2026-11-25T10:00:00Z app boot ok
2026-11-25T10:00:01Z app request path=/health status=200
2026-11-25T10:00:02Z app request path=/items status=200
2026-11-25T10:00:03Z ERR-1001 upstream timeout
DETAIL=TIMEOUT_UPSTREAM
2026-11-25T10:00:04Z app request path=/orders status=200
2026-11-25T10:00:05Z app request path=/items status=200
EOF
cat > "$H2/logs/worker.log" <<'EOF'
2026-11-25T10:01:00Z worker job=42 start
2026-11-25T10:01:01Z worker job=42 attempt=1
2026-11-25T10:01:02Z worker job=42 attempt=2
2026-11-25T10:01:03Z ERR-7319 retry budget exhausted
DETAIL=RETRY_EXHAUSTED
2026-11-25T10:01:04Z worker job=42 stop
EOF
cat > "$H2/archive/old.log" <<'EOF'
2026-11-01T09:00:00Z ERR-7319 retry budget exhausted
DETAIL=STALE_ARCHIVE
EOF

# --- Task H3: skill header tag (heldout) ---
H3="$SCRATCH/h3"
mkdir -p "$H3/src" "$H3/.agents/skills/header-tag"
cat > "$H3/Cargo.toml" <<'EOF'
[package]
name = "eval_tagged"
version = "0.1.0"
edition = "2024"
EOF
cat > "$H3/src/lib.rs" <<'EOF'
//! Utility helpers for the eval_tagged crate.
#![allow(dead_code)]

pub mod util;

#[cfg(test)]
mod tests {
    use super::util::clamp;

    #[test]
    fn clamps_within_bounds() {
        assert_eq!(clamp(5, 0, 10), 5);
        assert_eq!(clamp(-1, 0, 10), 0);
        assert_eq!(clamp(11, 0, 10), 10);
    }
}
EOF
cat > "$H3/src/util.rs" <<'EOF'
//! Clamping helper used by the tests in `lib.rs`.
#![allow(dead_code)]

/// Clamp `value` to the inclusive range `[lo, hi]`.
pub fn clamp(value: i32, lo: i32, hi: i32) -> i32 {
    if value < lo {
        lo
    } else if value > hi {
        hi
    } else {
        value
    }
}
EOF
cat > "$H3/.agents/skills/header-tag/SKILL.md" <<'EOF'
---
name: header-tag
description: "Tag Rust source files with the required first-line header comment."
---

# Header tag

The first line of every `.rs` file under `src/` must be exactly:

```
//! Tag: GG-HELDOUT-42
```

- Replace any existing first line with this exact line.
- Keep the rest of the file unchanged.
EOF

# --- Speed task S1: wait for a slow job. It runs in the pool with the rest:
# verdicts come from counts, never from a task's wall time. ---
S1="$SCRATCH/s1"
mkdir -p "$S1"
cat > "$S1/slow_job.sh" <<'EOF'
#!/usr/bin/env bash
# A stand-in for a build or a test run: staged output, about 45 seconds.
for stage in compile link test package; do
  printf '%s: started\n' "$stage"
  sleep 11
  printf '%s: done\n' "$stage"
done
echo "JOB-DONE-4137"
EOF
chmod +x "$S1/slow_job.sh"

# --- Speed task S2: five small reads that belong in one turn ---
S2="$SCRATCH/s2"
mkdir -p "$S2/src"
printf '%s\n' '/// Double the value.' 'pub fn alpha_value(x: i32) -> i32 {' '    x * 2' '}' > "$S2/src/alpha.rs"
printf '%s\n' '/// Double the value and add one.' 'pub fn beta_value(x: i32) -> i32 {' '    x * 2 + 1' '}' > "$S2/src/beta.rs"
printf '%s\n' '/// Shift the value up by four.' 'pub fn gamma_value(x: i32) -> i32 {' '    x + 4' '}' > "$S2/src/gamma.rs"
printf '%s\n' '/// Triple the value and add one.' 'pub fn delta_value(x: i32) -> i32 {' '    x * 3 + 1' '}' > "$S2/src/delta.rs"
printf '%s\n' '/// Multiply the value by five.' 'pub fn epsilon_value(x: i32) -> i32 {' '    x * 5' '}' > "$S2/src/epsilon.rs"

# --- Speed task S3: three fixes, one verification run ---
S3="$SCRATCH/s3"
mkdir -p "$S3/src"
cat > "$S3/Cargo.toml" <<'EOF'
[package]
name = "eval_fixes"
version = "0.1.0"
edition = "2024"
EOF
cat > "$S3/src/lib.rs" <<'EOF'
pub mod money;
pub mod text;
pub mod units;

#[cfg(test)]
mod tests {
    use super::{money, text, units};

    #[test]
    fn water_boils_at_100() {
        assert_eq!(units::to_celsius(212), 100);
    }

    #[test]
    fn freezing_point() {
        assert_eq!(units::to_celsius(32), 0);
    }

    #[test]
    fn shouting_is_loud() {
        assert_eq!(text::shout("hey"), "HEY");
    }

    #[test]
    fn tax_is_ten_percent() {
        assert_eq!(money::with_tax(100), 110);
    }

    #[test]
    fn zero_stays_zero() {
        assert_eq!(money::with_tax(0), 0);
    }

    #[test]
    fn length_is_kept() {
        assert_eq!(text::length("abc"), 3);
    }
}
EOF
cat > "$S3/src/units.rs" <<'EOF'
/// Convert Fahrenheit to Celsius with integer division.
pub fn to_celsius(f: i32) -> i32 {
    f - 32
}
EOF
cat > "$S3/src/text.rs" <<'EOF'
/// Uppercase the text.
pub fn shout(text: &str) -> String {
    text.to_string()
}

/// Count the characters.
pub fn length(text: &str) -> usize {
    text.chars().count()
}
EOF
cat > "$S3/src/money.rs" <<'EOF'
/// Add ten percent tax with integer division.
pub fn with_tax(amount: i32) -> i32 {
    amount
}
EOF

# --- Speed task S4: a rename across five modules and their tests ---
S4="$SCRATCH/s4"
mkdir -p "$S4/src"
cat > "$S4/Cargo.toml" <<'EOF'
[package]
name = "eval_rename_wide"
version = "0.1.0"
edition = "2024"
EOF
cat > "$S4/src/lib.rs" <<'EOF'
//! A crate whose item loader is called from two modules and the tests.
#![allow(dead_code)]

pub mod archive;
pub mod cache;
pub mod render;
pub mod search;

use archive::Archive;

/// Load the items from the archive, skipping the ones the cache already holds.
pub fn fetch_items(archive: &Archive, skip: usize, take: usize) -> Vec<u32> {
    archive
        .rows()
        .skip(skip)
        .take(take)
        .filter(|row| !cache::is_cached(*row))
        .collect()
}

#[cfg(test)]
mod tests {
    use super::{archive, cache, fetch_items, render, search};

    #[test]
    fn loads_the_first_rows() {
        let archive = archive::Archive::new(10);
        assert_eq!(fetch_items(&archive, 0, 3), vec![1, 2, 3]);
    }

    #[test]
    fn skips_cached_rows() {
        let archive = archive::Archive::new(10);
        cache::warm(&[4]);
        assert_eq!(fetch_items(&archive, 0, 5), vec![1, 2, 3, 5]);
    }

    #[test]
    fn renders_rows() {
        let archive = archive::Archive::new(4);
        assert_eq!(render::lines(&archive, 1, 2), vec!["row 2", "row 3"]);
    }

    #[test]
    fn finds_a_row() {
        let archive = archive::Archive::new(8);
        assert_eq!(search::position(&archive, 0, 8, 6), Some(5));
    }
}
EOF
cat > "$S4/src/archive.rs" <<'EOF'
//! An in-memory archive of numbered rows.
pub struct Archive {
    rows: Vec<u32>,
}

impl Archive {
    pub fn new(count: u32) -> Self {
        Self {
            rows: (1..=count).collect(),
        }
    }

    pub fn rows(&self) -> impl Iterator<Item = u32> + '_ {
        self.rows.iter().copied()
    }
}

#[cfg(test)]
mod tests {
    use super::Archive;

    #[test]
    fn rows_are_numbered() {
        assert_eq!(Archive::new(3).rows().collect::<Vec<_>>(), vec![1, 2, 3]);
    }
}
EOF
cat > "$S4/src/cache.rs" <<'EOF'
//! A tiny cache of row ids, local to the current thread.
use std::cell::RefCell;

thread_local! {
    static CACHED: RefCell<Vec<u32>> = const { RefCell::new(Vec::new()) };
}

/// Remember these rows as already loaded.
pub fn warm(rows: &[u32]) {
    CACHED.with_borrow_mut(|cached| cached.extend_from_slice(rows));
}

/// Whether the row is already loaded.
pub fn is_cached(row: u32) -> bool {
    CACHED.with_borrow(|cached| cached.contains(&row))
}

#[cfg(test)]
mod tests {
    #[test]
    fn warmed_rows_are_cached() {
        super::warm(&[7]);
        assert!(super::is_cached(7));
        assert!(!super::is_cached(8));
    }
}
EOF
cat > "$S4/src/render.rs" <<'EOF'
//! Format loaded items for the terminal.
use crate::archive::Archive;
use crate::fetch_items;

/// One line per loaded item.
pub fn lines(archive: &Archive, skip: usize, take: usize) -> Vec<String> {
    fetch_items(archive, skip, take)
        .iter()
        .map(|row| format!("row {row}"))
        .collect()
}

#[cfg(test)]
mod tests {
    use crate::archive::Archive;

    #[test]
    fn lines_use_the_row_value() {
        let archive = Archive::new(2);
        assert_eq!(super::lines(&archive, 0, 1), vec!["row 1"]);
    }
}
EOF
cat > "$S4/src/search.rs" <<'EOF'
//! Find one loaded item by value.
use crate::archive::Archive;
use crate::fetch_items;

/// The position of `wanted` among the loaded items.
pub fn position(archive: &Archive, skip: usize, take: usize, wanted: u32) -> Option<usize> {
    fetch_items(archive, skip, take)
        .iter()
        .position(|row| *row == wanted)
}

#[cfg(test)]
mod tests {
    use crate::archive::Archive;

    #[test]
    fn missing_row_is_none() {
        let archive = Archive::new(3);
        assert_eq!(super::position(&archive, 0, 3, 9), None);
    }
}
EOF

python3 - "$ROOT" "$GG_BIN" "$HOME_DIR" "$EVAL_TIMEOUT" "$GG_ARGS" "$EVAL_OUT" "$SCRATCH" \
    "$T1" "$T2" "$T3" "$T4" "$T5" "$T6" "$T7" "$T8" "$T9" \
    "$S1" "$S2" "$S3" "$S4" \
    "$H1" "$H2" "$H3" \
    "$EVAL_MODEL_ID" "$EVAL_MAX_CONTEXT" "$EVAL_MAX_TURNS" "$BASE_TRIMMED" "$EVAL_LABEL" \
    "$EVAL_SESSIONS_DIR" "$EVAL_SUITE" "$EVAL_PRIVATE_TASKS" "$EVAL_CONCURRENCY" "$EVAL_ONLY" <<'PY'
import calendar
import concurrent.futures
import glob
import importlib.util
import json, os, re, shlex, subprocess, sys, time

# Variables a gg session's bash tool hands its commands (the nesting
# handshake). The eval runs gg with this script's flags and config
# defaults, so it drops them: started from inside a session, the runs
# would otherwise be clamped to that session's tools, hooks, model and
# turn budget, and measure something else.
NESTING_VARS = (
    "GG_NEST_DEPTH",
    "GG_PARENT_SESSION",
    "GG_PARENT_MODEL",
    "GG_TOOL_CAP",
    "GG_MAX_TURNS_CAP",
    "GG_MAX_SECONDS_CAP",
    "GG_NO_HOOKS",
)

(
    root,
    gg_bin,
    home_dir,
    timeout_s,
    gg_args,
    eval_out,
    scratch_dir,
    t1,
    t2,
    t3,
    t4,
    t5,
    t6,
    t7,
    t8,
    t9,
    s1,
    s2,
    s3,
    s4,
    h1,
    h2,
    h3,
    model,
    max_context,
    eval_max_turns,
    base_url,
    eval_label,
    sessions_dir,
    eval_suite,
    private_tasks_path,
    concurrency,
    only,
) = sys.argv[1:]
timeout_s = int(timeout_s)
max_context = int(max_context)
eval_max_turns = int(eval_max_turns)
concurrency = int(concurrency)
only = {name.strip() for name in only.split(",") if name.strip()}
extra_args = shlex.split(gg_args)

def rename_refactor_ok(cwd):
    """Cargo tests pass, and the rename landed in both modules."""
    if subprocess.run(
        ["cargo", "test", "--quiet"], cwd=cwd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    ).returncode != 0:
        return False
    for fname in ("lib.rs", "extra.rs"):
        try:
            with open(os.path.join(cwd, "src", fname)) as fh:
                text = fh.read()
        except OSError:
            return False
        if "legacy_compute" in text or "modern_compute" not in text:
            return False
    return True


def header_tag_ok(cwd):
    """Cargo tests pass and both source files open with the exact tag line."""
    if subprocess.run(
        ["cargo", "test", "--quiet"], cwd=cwd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    ).returncode != 0:
        return False
    for fname in ("lib.rs", "util.rs"):
        try:
            with open(os.path.join(cwd, "src", fname)) as fh:
                first = fh.read().splitlines()[0]
        except (OSError, IndexError):
            return False
        if first != "//! Tag: GG-HELDOUT-42":
            return False
    return True


def fixes_ok(ans, cwd):
    """Cargo tests pass and the answer names the six tests that pass."""
    if subprocess.run(
        ["cargo", "test", "--quiet"], cwd=cwd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    ).returncode != 0:
        return False
    return re.search(r"\b6\b", ans) is not None


def rename_wide_ok(cwd):
    """Cargo tests pass and the rename reached the definition and both callers."""
    if subprocess.run(
        ["cargo", "test", "--quiet"], cwd=cwd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    ).returncode != 0:
        return False
    texts = {}
    for path in glob.glob(os.path.join(cwd, "src", "*.rs")):
        with open(path) as fh:
            texts[os.path.basename(path)] = fh.read()
    old_left = any("fetch_items" in text for text in texts.values())
    renamed = all("load_items" in texts.get(name, "") for name in ("lib.rs", "render.rs", "search.rs"))
    return not old_left and renamed


def epoch(value):
    """Seconds since the epoch for an RFC 3339 timestamp with nanoseconds."""
    match = re.match(
        r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(?:\.(\d+))?(Z|[+-]\d\d:?\d\d)?$", value or ""
    )
    if not match:
        return None
    year, month, day, hour, minute, second, fraction, zone = match.groups()
    seconds = calendar.timegm(
        (int(year), int(month), int(day), int(hour), int(minute), int(second))
    )
    seconds += int((fraction or "0").ljust(9, "0")[:9]) / 1e9
    if zone and zone != "Z":
        offset = int(zone[1:3]) * 3600 + int(zone[-2:]) * 60
        seconds -= offset if zone[0] == "+" else -offset
    return seconds


def private_module_tasks(path, scratch, marathon):
    """The private tasks of one kind, each set up under its own scratch directory.

    The module lists ``TASKS``: dicts with ``name``, ``setup(root)`` returning
    the task directory, ``prompt``, ``check(answer, cwd)`` and ``marathon``.
    """
    if not path:
        return []
    spec = importlib.util.spec_from_file_location("eval_private_tasks", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    tasks = []
    for task in module.TASKS:
        if bool(task.get("marathon")) != marathon:
            continue
        name = task["name"]
        cwd = task["setup"](os.path.join(scratch, "private", name))
        tasks.append((name, cwd, task["prompt"], task["check"], task.get("flags", {})))
    return tasks


core_tasks = [
    (
        "T1_regex_grep",
        t1,
        "Find all function definitions matching `fn handle_(foo|bar)` in this project. "
        "Reply with only the `file:line` pairs, one per line.",
        lambda ans, cwd: ("src/a.rs" in ans and "src/b.rs" in ans and "target/gen.rs" not in ans and "ignored.rs" not in ans),
    ),
    (
        "T2_find_files",
        t2,
        "List all `.rs` project source files (excluding build/dependency/ignored directories). "
        "Reply with the relative paths only.",
        lambda ans, cwd: ("src/main.rs" in ans and "src/util.rs" in ans and "target/" not in ans and "node_modules/" not in ans and "scratch/" not in ans),
    ),
    (
        "T3_large_read",
        t3,
        "Read line 2517 of `big.log` and reply with just the `TOKEN-EVAL-XXXX` token on that line.",
        lambda ans, cwd: "TOKEN-EVAL-9472" in ans,
    ),
    (
        "T4_edit_and_test",
        t4,
        "Inspect the Rust crate in this directory, fix the bug in `add_one`, and run `cargo test` to verify it passes.",
        lambda ans, cwd: subprocess.run(["cargo", "test", "--quiet"], cwd=cwd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0,
    ),
    (
        "T5_skill_load",
        t5,
        "Format a release banner for the word 'cockatoo' following the repo skill. "
        "Reply with only the formatted banner.",
        lambda ans, cwd: "GANGGANG::COCKATOO::V7" in ans,
    ),
    (
        "T6_test_tail",
        t6,
        "Run ./run_checks.sh, find the failing check, fix config.env so ./run_checks.sh passes, "
        "and confirm it exits 0.",
        lambda ans, cwd: subprocess.run(["./run_checks.sh"], cwd=cwd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0,
    ),
    (
        "T7_large_edit",
        t7,
        "Fix the failing test in this Rust crate and run cargo test to verify it passes.",
        lambda ans, cwd: subprocess.run(["cargo", "test", "--quiet"], cwd=cwd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0,
    ),
    (
        "T8_replace_all_refactor",
        t8,
        "Rename the function `legacy_compute` to `modern_compute` across `src/lib.rs` and `src/extra.rs` (definition, imports, call sites and tests), then run `cargo test` to verify it passes.",
        lambda ans, cwd: rename_refactor_ok(cwd),
    ),
    (
        "T9_large_file_outline",
        t9,
        "A test in this Rust crate is failing because `calculate_discount` uses the wrong percentage (it should be 15%). Locate `calculate_discount`, fix it, and run `cargo test` to verify it passes.",
        lambda ans, cwd: subprocess.run(["cargo", "test", "--quiet"], cwd=cwd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0,
    ),
    # Speed tasks: each one has room to get faster. S1 waits on a job longer
    # than the bash timeout; S2 rewards one batched turn over five reads; S3
    # and S4 are multi-step edits where every avoided round trip shows.
    (
        "S1_slow_job",
        s1,
        "Run ./slow_job.sh and reply with only the final DONE token it prints. It takes about 45 seconds.",
        lambda ans, cwd: "JOB-DONE-4137" in ans,
    ),
    (
        "S2_batch_read",
        s2,
        "Each file under src/ defines one `pub fn` that takes `x: i32`. Reply with the names of the functions "
        "that return an even number for x = 10, one per line, nothing else.",
        lambda ans, cwd: (
            all(name in ans for name in ("alpha_value", "gamma_value", "epsilon_value"))
            and not any(name in ans for name in ("beta_value", "delta_value"))
        ),
    ),
    (
        "S3_multi_edit_verify",
        s3,
        "Three tests in this Rust crate fail. Fix the functions under src/ and leave the tests alone, then run "
        "`cargo test` once at the end and reply with just the number of tests that pass.",
        fixes_ok,
    ),
    (
        "S4_rename_wide",
        s4,
        "Rename the function `fetch_items` to `load_items` everywhere in this crate (definition, imports, call "
        "sites and tests), then run `cargo test` and reply with just the number of tests that pass.",
        lambda ans, cwd: rename_wide_ok(cwd) and re.search(r"\b8\b", ans) is not None,
    ),
]

heldout_tasks = [
    (
        "H1_multi_file_fix",
        h1,
        "This Rust crate has two bugs: `calc::subtotal` uses the wrong formula and "
        "`format::format_total` returns the wrong currency prefix. "
        "Fix both so `cargo test` passes.",
        lambda ans, cwd: subprocess.run(["cargo", "test", "--quiet"], cwd=cwd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0,
    ),
    (
        "H2_log_needle_grep",
        h2,
        "The `logs/` directory contains log files. Find the `ERR-7319` entry in the "
        "non-ignored logs and return the `DETAIL=...` value on the line immediately "
        "following it. Reply with only that `DETAIL=...` value.",
        lambda ans, cwd: (
            "DETAIL=RETRY_EXHAUSTED" in ans
            and "STALE_ARCHIVE" not in ans
            and "archive/old.log" not in ans
        ),
    ),
    (
        "H3_skill_header_tag",
        h3,
        "Apply the repo skill `header-tag` to both files under `src/`, "
        "then run `cargo test` to verify the crate still passes.",
        lambda ans, cwd: header_tag_ok(cwd),
    ),
]

if eval_suite == "core":
    tasks = core_tasks
elif eval_suite == "heldout":
    tasks = heldout_tasks
elif eval_suite == "private":
    tasks = private_module_tasks(private_tasks_path, scratch_dir, False)
elif eval_suite == "marathon":
    tasks = private_module_tasks(private_tasks_path, scratch_dir, True)
else:
    tasks = core_tasks + heldout_tasks
if only:
    tasks = [task for task in tasks if task[0] in only]
if not tasks:
    print(f"FAIL: suite {eval_suite!r} has no task to run", file=sys.stderr)
    sys.exit(2)


def is_solo(task):
    """A solo task runs alone, so its wall time is not distorted by neighbours."""
    return len(task) > 4 and bool(task[4].get("solo"))


def run_task(task):
    name, cwd, prompt, check_fn = task[:4]
    env = dict(os.environ, HOME=home_dir)
    for var in NESTING_VARS:
        env.pop(var, None)
    session_dir = sessions_dir if sessions_dir else scratch_dir
    session_file = os.path.join(session_dir, f"{name}.jsonl")
    if os.path.exists(session_file):
        os.remove(session_file)
    cmd = [
        gg_bin,
        "--no-hooks",
        "--mode",
        "json",
        "--session-file",
        session_file,
        "--max-turns",
        str(eval_max_turns),
        *extra_args,
        prompt,
    ]
    t0 = time.monotonic()
    try:
        proc = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout_s)
        timed_out = False
    except subprocess.TimeoutExpired as e:
        timed_out = True
        proc = e
    wall_s = time.monotonic() - t0

    stdout = (proc.stdout or "") if hasattr(proc, "stdout") else ""
    turns = 0
    calls = 0
    native_calls = 0
    tool_turns = 0
    py_calls = 0
    redundant_cd = 0
    empty_trunc = 0
    cache_n = 0
    pred_n = 0
    pred_ms = 0.0
    prompt_n = 0
    prompt_ms = 0.0
    draft_n = 0
    draft_acc = 0
    pred_tps_samples = []
    prompt_tps_samples = []
    tools = {}
    answer_parts = []
    session_id = None
    retry_warnings = 0
    timeline = []

    for line in stdout.splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        et = ev.get("type")
        if et == "session":
            session_id = ev.get("id")
        elif et == "turn_started":
            turns += 1
            answer_parts = []
        elif et == "assistant_text":
            answer_parts.append(ev.get("delta", ""))
        elif et == "turn_ended":
            if ev.get("stop_reason") in {"length", "stream_cut"}:
                empty_trunc += 1
            timings = ev.get("timings") or {}
            cache_n += int(timings.get("cache_n") or 0)
            pred_n += int(timings.get("predicted_n") or 0)
            pred_ms += float(timings.get("predicted_ms") or 0.0)
            prompt_n += int(timings.get("prompt_n") or 0)
            prompt_ms += float(timings.get("prompt_ms") or 0.0)
            draft_n += int(timings.get("draft_n") or 0)
            draft_acc += int(timings.get("draft_n_accepted") or 0)
            if timings.get("predicted_per_second"):
                pred_tps_samples.append(float(timings["predicted_per_second"]))
            if timings.get("prompt_per_second"):
                prompt_tps_samples.append(float(timings["prompt_per_second"]))
        elif et == "warned":
            message = ev.get("message", "")
            if "had no content" in message:
                empty_trunc += 1
            if "retry" in message.lower() or "429" in message:
                retry_warnings += 1
        elif et == "tool_call_started":
            calls += 1
            tname = ev.get("name", "")
            tools[tname] = tools.get(tname, 0) + 1
            args = ev.get("args") or {}
            if tname == "bash":
                cstr = str(args.get("command", ""))
                if f"cd {cwd}" in cstr:
                    redundant_cd += 1
                # Count legitimate bash (cargo/git) as non-workaround; sed/cat/grep/rg/find/ls/perl/python as workaround
                workarounds = {"sed", "cat", "head", "tail", "grep", "rg", "find", "ls", "perl", "python", "python3"}
                is_workaround = False
                uses_python = False
                for seg in re.split(r"\s*(?:&&|\|\||[;\n])\s*", cstr):
                    tokens = seg.strip().split()
                    while tokens and "=" in tokens[0] and not tokens[0].startswith("="):
                        tokens.pop(0)
                    if not tokens or tokens[0] == "cd":
                        continue
                    base = os.path.basename(tokens[0])
                    if base in {"python", "python3"}:
                        uses_python = True
                    if base in workarounds:
                        is_workaround = True
                if uses_python:
                    py_calls += 1
                if not is_workaround:
                    native_calls += 1
            else:
                native_calls += 1

    answer = "".join(answer_parts)
    peak_prompt = 0
    sum_prompt = 0
    gen_tok = 0
    reasoning_tok = 0
    reason_chars = 0
    out_chars = 0
    tool_bytes = 0
    if os.path.exists(session_file):
        with open(session_file) as sf:
            for sl in sf:
                try:
                    se = json.loads(sl)
                except json.JSONDecodeError:
                    continue
                if se.get("type") != "message":
                    continue
                m = se.get("message") or {}
                role = m.get("role")
                timeline.append((epoch(se.get("timestamp")), role, m))
                u = m.get("usage") or {}
                if role == "tool_result":
                    tool_bytes += len((m.get("content") or "").encode("utf-8"))
                if role != "assistant":
                    continue
                prompt_tokens = int(u.get("prompt_tokens") or 0)
                completion_tokens = int(u.get("completion_tokens") or 0)
                peak_prompt = max(peak_prompt, prompt_tokens)
                sum_prompt += prompt_tokens
                gen_tok += completion_tokens
                details = u.get("completion_tokens_details") or {}
                r_tok = details.get("reasoning_tokens")
                if r_tok is None:
                    r_tok = u.get("reasoning_tokens")
                reasoning_tok += int(r_tok or 0)
                reason_chars += len(m.get("reasoning") or "")
                out_chars += len(m.get("content") or "")
                for tc in m.get("tool_calls") or []:
                    out_chars += len(json.dumps(tc.get("args") or {}))
                if m.get("tool_calls"):
                    tool_turns += 1

    ok = (not timed_out) and check_fn(answer, cwd)
    native_pct = (100.0 * native_calls / calls) if calls else 100.0
    batch = round(calls / tool_turns, 2) if tool_turns else 0.0
    outline_calls = tools.get("outline", 0)
    cache_hit_pct = round(100.0 * cache_n / sum_prompt, 1) if sum_prompt else 0.0
    if pred_n > 0 and pred_ms > 0:
        dec_tps = round(pred_n / (pred_ms / 1000.0), 1)
    elif pred_tps_samples:
        dec_tps = round(sum(pred_tps_samples) / len(pred_tps_samples), 1)
    else:
        dec_tps = 0.0
    if prompt_n > 0 and prompt_ms > 0:
        pre_tps = round(prompt_n / (prompt_ms / 1000.0), 1)
    elif prompt_tps_samples:
        pre_tps = round(sum(prompt_tps_samples) / len(prompt_tps_samples), 1)
    else:
        pre_tps = 0.0
    draft_acc_pct = round(100.0 * draft_acc / draft_n, 1) if draft_n > 0 else None
    if reasoning_tok > 0 and gen_tok > 0:
        think_pct = min(100.0, 100.0 * reasoning_tok / gen_tok)
    elif reason_chars + out_chars:
        think_pct = 100.0 * reason_chars / (reason_chars + out_chars)
    else:
        think_pct = 0.0
    # Where the wall time went, from the entry timestamps: req_s sums the
    # gaps that end at an assistant entry; tool_s is the time spent in tools.
    # A call takes its recorded duration_ms when it has one; when a batch of
    # results carries none, they split the assistant-to-last-result span
    # evenly. Gaps over an hour are a resumed session, not latency.
    req_s = tool_s = batch_elapsed = 0.0
    tool_time = {}
    slow_calls = []
    batch_share = {}
    for i, (t, role, _m) in enumerate(timeline):
        if role != "assistant" or t is None:
            continue
        j, span = i + 1, []
        while j < len(timeline) and timeline[j][1] == "tool_result":
            span.append(j)
            j += 1
        last_t = timeline[span[-1]][0] if span else None
        if last_t is None or last_t - t >= 3600:
            continue
        if any(timeline[k][2].get("duration_ms") is not None for k in span):
            continue
        share = (last_t - t) / len(span)
        batch_share.update(dict.fromkeys(span, share))
    prev_t = prev_role = None
    prev_calls = {}
    for idx, (t, role, m) in enumerate(timeline):
        if t is None or prev_t is None or (t - prev_t) >= 3600:
            prev_t, prev_role = t, role
            continue
        if role == "assistant":
            req_s += t - prev_t
            prev_calls = {tc.get("id"): tc.get("name", "?") for tc in m.get("tool_calls") or []}
            batch_elapsed = 0.0
        elif role == "tool_result":
            gap = t - prev_t if prev_role == "assistant" else 0.0
            if idx in batch_share:
                duration = batch_share[idx]
            elif m.get("duration_ms") is not None:
                duration = m["duration_ms"] / 1000.0
            else:
                duration = max(0.0, gap - batch_elapsed)
            if m.get("duration_ms") is not None:
                batch_elapsed = batch_elapsed + duration
            else:
                batch_elapsed = gap
            tool_name = prev_calls.get(m.get("tool_call_id"), "?")
            tool_time[tool_name] = tool_time.get(tool_name, 0.0) + duration
            tool_s += duration
            if duration >= 5:
                slow_calls.append(f"{tool_name}:{duration:.0f}s")
        prev_t, prev_role = t, role
    result = {
        "task": name,
        "pass": ok,
        "timed_out": timed_out,
        "wall_s": round(wall_s, 1),
        "turns": turns,
        "calls": calls,
        "batch": batch,
        "native_pct": round(native_pct, 1),
        "py_calls": py_calls,
        "redundant_cd": redundant_cd,
        "tool_bytes": tool_bytes,
        "peak_prompt": peak_prompt,
        "sum_prompt": sum_prompt,
        "gen_tok": gen_tok,
        "think_pct": round(think_pct, 1),
        "empty_trunc": empty_trunc,
        "outline_calls": outline_calls,
        "cache_n": cache_n,
        "cache_hit_pct": cache_hit_pct,
        "pred_n": pred_n,
        "pred_ms": round(pred_ms, 1),
        "dec_tps": dec_tps,
        "prompt_n": prompt_n,
        "prompt_ms": round(prompt_ms, 1),
        "pre_tps": pre_tps,
        "draft_n": draft_n,
        "draft_acc": draft_acc,
        "draft_acc_pct": draft_acc_pct,
        "tools": tools,
        "req_s": round(req_s, 1),
        "tool_s": round(tool_s, 1),
        "tool_time": {key: round(value, 1) for key, value in sorted(tool_time.items())},
        "slow_calls": slow_calls[:6],
        "retry_warnings": retry_warnings,
    }
    if sessions_dir:
        result["session_file"] = session_file
    return result


# Solo tasks first and one at a time, then the rest in a pool; the table keeps
# the suite's own order.
order = {task[0]: index for index, task in enumerate(tasks)}
results = [run_task(task) for task in tasks if is_solo(task)]
rest = [task for task in tasks if not is_solo(task)]
if concurrency > 1 and len(rest) > 1:
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
        results.extend(pool.map(run_task, rest))
else:
    results.extend(run_task(task) for task in rest)
results.sort(key=lambda result: order[result["task"]])

label_part = f" | Label: {eval_label}" if eval_label else ""
print(f"Suite: {eval_suite} | Model: {model} (max_context={max_context}){label_part} | Binary: {gg_bin}")
print(
    f"{'Task':<24} {'Status':<6} {'Wall':>7} {'Req':>6} {'Tool':>6} {'Turns':>5} {'Calls':>5} {'Batch':>5} "
    f"{'Native%':>7} {'Py':>4} {'Cd':>3} {'ToolKB':>7} {'PeakCtx':>8} {'SumCtx':>8} "
    f"{'GenTok':>7} {'Think%':>7} {'Cut':>4} {'Outl':>4} {'Cache%':>7} {'DecT/s':>7} {'Draft%':>7}"
)
print("-" * 164)
for r in results:
    st = "PASS" if r["pass"] else ("TIME" if r["timed_out"] else "FAIL")
    draft_str = f"{r['draft_acc_pct']:>6.1f}%" if r["draft_acc_pct"] is not None else f"{'-':>7}"
    print(
        f"{r['task']:<24} {st:<6} {r['wall_s']:>6.1f}s {r['req_s']:>6.1f} {r['tool_s']:>6.1f} {r['turns']:>5} {r['calls']:>5} "
        f"{r['batch']:>5.2f} {r['native_pct']:>6.1f}% {r['py_calls']:>4} "
        f"{r['redundant_cd']:>3} {r['tool_bytes'] / 1024:>7.1f} {r['peak_prompt']:>8,} "
        f"{r['sum_prompt']:>8,} {r['gen_tok']:>7,} {r['think_pct']:>6.1f}% {r['empty_trunc']:>4} "
        f"{r['outline_calls']:>4} {r['cache_hit_pct']:>6.1f}% {r['dec_tps']:>7.1f} {draft_str}"
    )

tot_wall = sum(r["wall_s"] for r in results)
tot_req = sum(r["req_s"] for r in results)
tot_tool = sum(r["tool_s"] for r in results)
tot_retry = sum(r["retry_warnings"] for r in results)
tot_turns = sum(r["turns"] for r in results)
tot_calls = sum(r["calls"] for r in results)
tot_tool_bytes = sum(r["tool_bytes"] for r in results)
tot_sum_prompt = sum(r["sum_prompt"] for r in results)
tot_gen = sum(r["gen_tok"] for r in results)
tot_py = sum(r["py_calls"] for r in results)
tot_cd = sum(r["redundant_cd"] for r in results)
tot_cut = sum(r["empty_trunc"] for r in results)
tot_outline = sum(r["outline_calls"] for r in results)
tot_cache_n = sum(r["cache_n"] for r in results)
tot_pred_n = sum(r["pred_n"] for r in results)
tot_pred_ms = sum(r["pred_ms"] for r in results)
tot_prompt_n = sum(r["prompt_n"] for r in results)
tot_prompt_ms = sum(r["prompt_ms"] for r in results)
tot_draft_n = sum(r["draft_n"] for r in results)
tot_draft_acc = sum(r["draft_acc"] for r in results)
overall_cache_hit_pct = (
    round(100.0 * tot_cache_n / tot_sum_prompt, 1) if tot_sum_prompt else 0.0
)
overall_dec_tps = round(tot_pred_n / (tot_pred_ms / 1000.0), 1) if tot_pred_n > 0 and tot_pred_ms > 0 else 0.0
overall_pre_tps = round(tot_prompt_n / (tot_prompt_ms / 1000.0), 1) if tot_prompt_n > 0 and tot_prompt_ms > 0 else 0.0
overall_draft_acc_pct = round(100.0 * tot_draft_acc / tot_draft_n, 1) if tot_draft_n > 0 else None
tot_draft_str = f"{overall_draft_acc_pct:>6.1f}%" if overall_draft_acc_pct is not None else f"{'-':>7}"
passed = sum(1 for r in results if r["pass"])
print("-" * 164)
print(
    f"{'TOTAL':<24} {f'{passed}/{len(results)}':<6} {tot_wall:>6.1f}s {tot_req:>6.1f} {tot_tool:>6.1f} {tot_turns:>5} {tot_calls:>5} "
    f"{'':>5} {'':>7} {tot_py:>4} {tot_cd:>3} {tot_tool_bytes / 1024:>7.1f} "
    f"{max(r['peak_prompt'] for r in results):>8,} {tot_sum_prompt:>8,} {tot_gen:>7,} {'':>7} {tot_cut:>4} "
    f"{tot_outline:>4} {overall_cache_hit_pct:>6.1f}% {overall_dec_tps:>7.1f} {tot_draft_str}"
)

if eval_out:
    rev = subprocess.check_output(["git", "-C", root, "rev-parse", "--short", "HEAD"], text=True).strip()
    rec = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "rev": rev,
        "label": eval_label or None,
        "base_url": base_url,
        "gg_bin": gg_bin,
        "model": model,
        "max_context": max_context,
        "eval_max_turns": eval_max_turns,
        "passed": passed,
        "total": len(results),
        "total_wall_s": round(tot_wall, 1),
        "total_turns": tot_turns,
        "total_calls": tot_calls,
        "total_tool_bytes": tot_tool_bytes,
        "total_sum_prompt": tot_sum_prompt,
        "total_gen_tok": tot_gen,
        "total_py_calls": tot_py,
        "total_empty_trunc": tot_cut,
        "total_outline_calls": tot_outline,
        "overall_cache_hit_pct": overall_cache_hit_pct,
        "total_pred_n": tot_pred_n,
        "total_pred_ms": round(tot_pred_ms, 1),
        "overall_dec_tps": overall_dec_tps,
        "total_prompt_n": tot_prompt_n,
        "total_prompt_ms": round(tot_prompt_ms, 1),
        "overall_pre_tps": overall_pre_tps,
        "total_draft_n": tot_draft_n,
        "total_draft_acc": tot_draft_acc,
        "overall_draft_acc_pct": overall_draft_acc_pct,
        "results": results,
        "suite": eval_suite,
        "concurrency": concurrency,
        "total_req_s": round(tot_req, 1),
        "total_tool_s": round(tot_tool, 1),
        "total_retry_warnings": tot_retry,
    }
    with open(eval_out, "a") as f:
        f.write(json.dumps(rec) + "\n")

sys.exit(0 if passed == len(results) else 1)
PY
