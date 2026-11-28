#!/usr/bin/env bash
# AAE speed session for gg: an unattended Agentic Algorithm Engineering loop.
#
# A supervisor (this script) owns git, the gates, the benchmark, the ledger and
# the report. Each experiment a fresh headless gg (the editor) reads the AAE
# program and the current state, writes one falsifiable hypothesis, and leaves
# one minimal change uncommitted in the worktree. The supervisor checks it,
# commits it through the repository's own gate, builds it, measures it, and
# keeps it only if it wins: a commit on the session branch and a numbered
# patch. A discarded change is reset away.
#
# Speed is scored in model-seconds estimated from counts (scripts/aae/decide.py)
# because counts carry far less run-to-run noise than latency. The pass rate
# has to hold first. Behavioural changes are judged on a live model,
# deterministic ones on benches, design cleanups on non-regression.
#
# Usage:
#   scripts/aae-loop.sh --budget 10h --endpoint chutes --email-to you@example.com
#   scripts/aae-loop.sh --setup-only --budget 10h     # baseline, noise band, benches
#   scripts/aae-loop.sh --resume ~/.gg/aae/speed-YYYYMMDD
#   scripts/aae-loop.sh --dry-run                     # the plan and the first prompt
set -euo pipefail

HERE=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd)
AAE="$HERE/aae"
# No bytecode beside the modules: intake treats anything under scripts/ as the
# benchmark, and a stray __pycache__ would read as a touched protected path.
export PYTHONDONTWRITEBYTECODE=1
PY() { python3 "$AAE/$1.py" "${@:2}"; }

BUDGET="8h"; TAG=""; SESSION_DIR=""; ROOT=""; ALLOW_MAIN=0; RESUME=0; DRY_RUN=0; SETUP_ONLY=0; RESTART_CLOCK=0
EDITOR_PROVIDER="glm-coding-plan"; EDITOR_MODEL="glm-5.4"; EDITOR_GG="gg"
EDITOR_TIMEOUT=1800; MAX_TURNS=60; EDITOR_BASH_TIMEOUT=1200; REVIEW_TIMEOUT=1500
# A run that is cut off continues on its own session, with shrinking caps.
CONT_TIMEOUTS=(1200 900)
ENDPOINT="chutes"; ENDPOINT_MODEL=""; LATENCY=""
COMPARES=(); COMPARE_LATENCY=()
REPS=5; BASELINE_REPS=6; CONCURRENCY=3; MAX_TOKENS=60000000; CLOSE_RESERVE="75m"; PAIRS=3
RECANDIDATE=""
TOPUP=0; BENCH_RUNS=3; EVAL_RETRIES=6
# Hard caps on the steps that run cargo, so a wedged build cannot stall the night.
BUILD_TIMEOUT=2400; GATE_TIMEOUT=2400; BENCH_TIMEOUT=2400; DOCS_TIMEOUT=1500
MAX_RATIO=0.88; MIN_WINS=0.75; DISCARD_RATIO=1.05; DISCARD_WINS=0.0
DISCARD_FLOOR=0.98; MIN_DECISIVE=3; STRONG_RATIO=0.65; THRESHOLDS_GIVEN=0
EMAIL_TO=""; ITERATIONS=0; SKIP_CLOSEOUT=0; NO_EMAIL=0
EVAL_SCRIPT="$HERE/eval.sh"; BENCH_SCRIPT="$HERE/bench.sh"; BUILD_CMD="cargo build --release"
BUILT_GG=""; DOCS_CMD="scripts/sync-docs.sh"; GATE_CMD=""; PRIVATE_TASKS=""
CANARY="T1_regex_grep,T4_edit_and_test,T8_replace_all_refactor"
PASS_ONLY="--max-ratio 0 --min-wins 0 --discard-ratio 99 --discard-wins -1 --discard-floor 99"

usage() {
  cat <<'EOF'
Usage: scripts/aae-loop.sh [OPTIONS]

Runs an unattended AAE (Agentic Algorithm Engineering) session on gg in this
worktree: one hypothesis, one minimal change and one keep-or-discard decision
per experiment, with a numbered patch per kept change and a final report.

Options:
  --budget DUR           Wall-clock budget for the whole session (default: 8h)
  --tag NAME             Session tag (default: speed-YYYYMMDD)
  --session-dir DIR      Where the session lives (default: ~/.gg/aae/<tag>)
  --endpoint NAME        Benchmark provider, from ~/.gg/config.toml or gg's
                         presets (default: chutes)
  --endpoint-model MODEL Model id for the benchmark provider (default: its own)
  --latency SPEC         a,b,c: seconds per request, per generated token and per
                         1k prompt tokens; or a preset name
  --compare SPEC         Comparison endpoint for the report, repeatable:
                         NAME|BASE_URL|MODEL|CONTEXT|KEY_ENV (KEY_ENV is - for
                         none; an empty MODEL or CONTEXT probes /health)
  --compare-latency NAME=SPEC
                         Latency preset per comparison endpoint (repeatable)
  --reps N               Candidate core passes per experiment (default: 5)
  --baseline-reps N      Baseline core passes at setup (default: 6)
  --concurrency N        Eval tasks in flight at once (default: 3)
  --pairs N              Interleaved pairs in the final confirmation (default: 3)
  --max-tokens N         Stop evaluating after this many prompt+generated tokens
                         (default: 60000000)
  --topup N              After a behavioural keep, run N extra best core passes
                         to thicken the kept baseline (default: 0)
  --close-reserve DUR    Time held back for confirmation and the report
                         (default: 75m)
  --max-ratio R          Keep when the path score improves to xR or better and is
                         cheaper on --min-wins of the decisive tasks (default: 0.88)
  --min-wins W           Share of decisive tasks that must be cheaper (default:
                         0.75; 0 turns the call into a non-regression check)
  --strong-ratio R       ...or when the median score improves to xR (default: 0.65)
  --min-decisive N       Decisive tasks a path-score keep needs (default: 3)
  --discard-ratio R --discard-floor R
                         Discard when both scores are at or above these (defaults:
                         1.05 and 0.98)
  --editor-provider P --editor-model M --editor-gg PATH
                         The headless gg that edits (default: gg on PATH,
                         glm-coding-plan, glm-5.4)
  --editor-timeout SECS  Hard stop for the editor's first run (default: 1800); a run
                         that is cut off continues on its own session, twice
  --max-turns N          Turn cap for one editor run (default: 60)
  --email-to ADDR        Send the final report there, from the personal gmail
  --no-email             Never send
  --private-tasks FILE   Private heldout tasks (default: ~/.gg/aae/private_tasks.py)
  --iterations N         Stop after N experiments (default: unlimited)
  --setup-only           Capture the baseline, the noise band and the benches, then exit
  --skip-closeout        Skip confirmation, comparison, marathon and review
  --resume               Continue the session in --session-dir
  --fresh-clock          With --resume: start the budget from now
  --recandidate LIST     With --resume: re-measure these commits first, as the
                         next experiments, without an editor; LIST is
                         COMMIT:EXP[,COMMIT:EXP] with EXP the earlier run
  --dry-run              Print the plan and the first editor prompt; no git
                         mutations, no editor, no eval
  --allow-main           Allow a session on main or master
  Testing hooks: --root DIR --eval-script PATH --bench-script PATH
    --build-cmd CMD --built-gg PATH --docs-cmd CMD --gate-cmd CMD
  -h, --help             Print this help and exit
EOF
}

die() { echo "FAIL: $*" >&2; exit 1; }
require_value() { [[ $# -ge 2 && -n "$2" ]] || die "$1 requires a value"; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --budget) require_value "$@"; BUDGET="$2"; shift 2 ;;
    --tag) require_value "$@"; TAG="$2"; shift 2 ;;
    --session-dir) require_value "$@"; SESSION_DIR="$2"; shift 2 ;;
    --root) require_value "$@"; ROOT="$2"; shift 2 ;;
    --endpoint) require_value "$@"; ENDPOINT="$2"; shift 2 ;;
    --endpoint-model) require_value "$@"; ENDPOINT_MODEL="$2"; shift 2 ;;
    --latency) require_value "$@"; LATENCY="$2"; shift 2 ;;
    --compare) require_value "$@"; COMPARES+=("$2"); shift 2 ;;
    --compare-latency) require_value "$@"; COMPARE_LATENCY+=("$2"); shift 2 ;;
    --reps) require_value "$@"; REPS="$2"; shift 2 ;;
    --baseline-reps) require_value "$@"; BASELINE_REPS="$2"; shift 2 ;;
    --concurrency) require_value "$@"; CONCURRENCY="$2"; shift 2 ;;
    --pairs) require_value "$@"; PAIRS="$2"; shift 2 ;;
    --max-tokens) require_value "$@"; MAX_TOKENS="$2"; shift 2 ;;
    --topup) require_value "$@"; TOPUP="$2"; shift 2 ;;
    --close-reserve) require_value "$@"; CLOSE_RESERVE="$2"; shift 2 ;;
    --max-ratio) require_value "$@"; MAX_RATIO="$2"; THRESHOLDS_GIVEN=1; shift 2 ;;
    --min-wins) require_value "$@"; MIN_WINS="$2"; THRESHOLDS_GIVEN=1; shift 2 ;;
    --discard-ratio) require_value "$@"; DISCARD_RATIO="$2"; THRESHOLDS_GIVEN=1; shift 2 ;;
    --discard-wins) require_value "$@"; DISCARD_WINS="$2"; THRESHOLDS_GIVEN=1; shift 2 ;;
    --discard-floor) require_value "$@"; DISCARD_FLOOR="$2"; THRESHOLDS_GIVEN=1; shift 2 ;;
    --min-decisive) require_value "$@"; MIN_DECISIVE="$2"; THRESHOLDS_GIVEN=1; shift 2 ;;
    --strong-ratio) require_value "$@"; STRONG_RATIO="$2"; THRESHOLDS_GIVEN=1; shift 2 ;;
    --editor-provider) require_value "$@"; EDITOR_PROVIDER="$2"; shift 2 ;;
    --editor-model) require_value "$@"; EDITOR_MODEL="$2"; shift 2 ;;
    --editor-gg) require_value "$@"; EDITOR_GG="$2"; shift 2 ;;
    --editor-timeout) require_value "$@"; EDITOR_TIMEOUT="$2"; shift 2 ;;
    --max-turns) require_value "$@"; MAX_TURNS="$2"; shift 2 ;;
    --email-to) require_value "$@"; EMAIL_TO="$2"; shift 2 ;;
    --no-email) NO_EMAIL=1; shift ;;
    --private-tasks) require_value "$@"; PRIVATE_TASKS="$2"; shift 2 ;;
    --iterations) require_value "$@"; ITERATIONS="$2"; shift 2 ;;
    --setup-only) SETUP_ONLY=1; shift ;;
    --skip-closeout) SKIP_CLOSEOUT=1; shift ;;
    --resume) RESUME=1; shift ;;
    --fresh-clock) RESTART_CLOCK=1; shift ;;
    --recandidate) require_value "$@"; RECANDIDATE="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    --allow-main) ALLOW_MAIN=1; shift ;;
    --eval-script) require_value "$@"; EVAL_SCRIPT="$2"; shift 2 ;;
    --bench-script) require_value "$@"; BENCH_SCRIPT="$2"; shift 2 ;;
    --build-cmd) require_value "$@"; BUILD_CMD="$2"; shift 2 ;;
    --built-gg) require_value "$@"; BUILT_GG="$2"; shift 2 ;;
    --docs-cmd) require_value "$@"; DOCS_CMD="$2"; shift 2 ;;
    --gate-cmd) require_value "$@"; GATE_CMD="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; die "unknown flag: $1" ;;
  esac
done

to_seconds() {
  local n="${1//[a-z]/}" unit="${1//[0-9]/}"
  case "$unit" in
    ""|s) echo "$n" ;;
    m) echo $((n * 60)) ;;
    h) echo $((n * 3600)) ;;
    *) return 1 ;;
  esac
}
fmt_dur() { printf '%dh%02dm' $(("$1" / 3600)) $((("$1" % 3600) / 60)); }

BUDGET_S=$(to_seconds "$BUDGET") || die "--budget must look like 90, 90s, 45m or 10h (got: $BUDGET)"
CLOSE_RESERVE_S=$(to_seconds "$CLOSE_RESERVE") || die "--close-reserve must look like 45m (got: $CLOSE_RESERVE)"
for number in "$REPS" "$BASELINE_REPS" "$CONCURRENCY" "$PAIRS" "$MAX_TOKENS" "$EDITOR_TIMEOUT" "$MAX_TURNS"; do
  [[ "$number" =~ ^[1-9][0-9]*$ ]] || die "numeric options must be positive integers (got: $number)"
done
[[ "$TOPUP" =~ ^[0-9]+$ ]] || die "--topup must be a non-negative integer (got: $TOPUP)"

ROOT=${ROOT:-$(cd -- "$HERE/.." >/dev/null 2>&1 && pwd)}
ROOT=$(cd -- "$ROOT" >/dev/null 2>&1 && pwd)
TAG=${TAG:-speed-$(date +%Y%m%d)}
SESSION_DIR=${SESSION_DIR:-"$HOME/.gg/aae/$TAG"}
mkdir -p "$(dirname -- "$SESSION_DIR")"
SESSION_DIR="$(cd -- "$(dirname -- "$SESSION_DIR")" >/dev/null 2>&1 && pwd)/$(basename -- "$SESSION_DIR")" \
  || die "cannot reach the session dir"
case "$SESSION_DIR/" in
  "$ROOT"/*) die "the session dir must be outside the repository" ;;
esac
mkdir -p "$SESSION_DIR"
[[ "$SESSION_DIR" =~ [[:space:]] ]] && die "the session dir path must not contain whitespace"
mkdir -p "$SESSION_DIR"/{bin/baseline,bin/best,bin/candidate,eval,sessions,logs,editor,patches,report/experiments}
LOG="$SESSION_DIR/logs/loop.log"
BUILT_GG=${BUILT_GG:-$ROOT/target/release/gg}
PRIVATE_TASKS=${PRIVATE_TASKS:-"$HOME/.gg/aae/private_tasks.py"}
PROGRAM="$ROOT/.agents/skills/aae/reference/program.md"
BACKLOG_SRC="$ROOT/.agents/skills/aae/reference/backlog.md"
[[ "$RESUME" -eq 1 || -f "$PROGRAM" && -f "$BACKLOG_SRC" ]] || die "missing $PROGRAM or $BACKLOG_SRC"
[[ -f "$PRIVATE_TASKS" ]] || die "no private heldout tasks at $PRIVATE_TASKS"

log() { printf '[%s] %s\n' "$(date +%H:%M:%S)" "$*" | tee -a "$LOG"; }
heartbeat() { date +%s > "$SESSION_DIR/heartbeat"; }
field() { PY state field --file "$1" "$2"; }
remaining() { echo $((END - $(date +%s))); }
tokens_used() { PY state tokens --session-dir "$SESSION_DIR"; }
over_budget() { [[ "$(tokens_used)" -ge "$MAX_TOKENS" ]]; }
note() {  # outcome [class title summary detail]: one line in the ledger and in the log
  PY state ledger --session-dir "$SESSION_DIR" --entry '{}' --set-string "outcome=$1" "class=${2:-}" \
    "title=${3:-}" "summary=${4:-}" "detail=${5:-}" "exp=${EXP:-0}" >/dev/null
  log "$1${3:+: $3}${5:+ ($5)}"
}
refresh() {
  PY state tsv --session-dir "$SESSION_DIR"
  PY report "$SESSION_DIR"
}
checkpoint() {
  PY state save --session-dir "$SESSION_DIR" "best_commit=$BEST_COMMIT" "exp_last=$LAST_EXP" \
    "kept=$KEPT" "started_at=$START" "max_ratio=$MAX_RATIO" "min_wins=$MIN_WINS" "discard_ratio=$DISCARD_RATIO" \
    "discard_wins=$DISCARD_WINS" "discard_floor=$DISCARD_FLOOR" "min_decisive=$MIN_DECISIVE" "strong_ratio=$STRONG_RATIO" \
    "thresholds={\"max_ratio\": $MAX_RATIO, \"min_wins\": $MIN_WINS, \"discard_ratio\": $DISCARD_RATIO, \"discard_wins\": $DISCARD_WINS, \"discard_floor\": $DISCARD_FLOOR}" >/dev/null
  heartbeat
}

# --- the benchmark endpoint ---------------------------------------------------
EP_URL=""; EP_MODEL=""; EP_CTX="0"; EP_KEY=""; EP_MAXTOK="0"; EP_LABEL=""; EP_KEYENV="-"; EP_CONCURRENCY=""
PRESETS_TOML="$ROOT/src/config/presets.toml"
resolve_endpoint() {
  local line
  # --presets is spelled out because state.py applies its presets default to
  # `endpoint` only: a provider that lives only in gg's shipped presets would
  # crash the key lookup with presets unset.
  line=$(PY state endpoint --name "$ENDPOINT" --presets "$PRESETS_TOML" ${ENDPOINT_MODEL:+--model "$ENDPOINT_MODEL"}) || exit 1
  IFS=$'\t' read -r EP_URL EP_MODEL EP_CTX EP_MAXTOK <<< "$line"
  # The key goes into the environment of the eval's gg processes only: never
  # into a file, a log or the editor's prompt.
  EP_KEY=$(PY state endpoint-key --name "$ENDPOINT" --presets "$PRESETS_TOML") || EP_KEY=""
  EP_LABEL="$ENDPOINT"
  if [[ -z "$LATENCY" ]]; then
  LATENCY=$(python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import decide; print(",".join(map(str, decide.PRESETS[decide.preset_name(sys.argv[2])])))' "$AAE" "$ENDPOINT")
fi
}
use_compare() {  # NAME|BASE_URL|MODEL|CONTEXT|KEY_ENV
  local spec="$1"
  IFS='|' read -r EP_LABEL EP_URL EP_MODEL EP_CTX EP_KEYENV <<< "$spec"
  # One task at a time on a comparison endpoint: a small local server may
  # serve a single request at once, and these passes are few.
  EP_KEY=""; EP_MAXTOK="0"; EP_CONCURRENCY=1
  if [[ "$EP_KEYENV" != "-" && -n "$EP_KEYENV" ]]; then
    [[ -n "${!EP_KEYENV:-}" ]] || { log "compare '$EP_LABEL': $EP_KEYENV is not set, skipped"; return 1; }
    EP_KEY="${!EP_KEYENV}"
  fi
}
use_primary() {  # back to the benchmark endpoint after a comparison endpoint
  EP_LABEL="$ENDPOINT"; EP_URL="$PRI_URL"; EP_MODEL="$PRI_MODEL"; EP_CTX="$PRI_CTX"
  EP_KEY="$PRI_KEY"; EP_MAXTOK="$PRI_MAXTOK"; EP_CONCURRENCY=""
}
latency_for() {  # label
  local pair
  for pair in "${COMPARE_LATENCY[@]}"; do
    [[ "$pair" == "$1="* ]] && { echo "${pair#*=}"; return 0; }
  done
  echo "$LATENCY"
}

run_pass() {  # side suite out-file (reads EP_*, EVAL_ONLY, EVAL_TIMEOUT, EVAL_MAX_TURNS)
  local side="$1" suite="$2" out="$3" rc stamp name
  name=$(basename "$out" .jsonl)
  stamp=$(date +%H%M%S)
  mkdir -p "$(dirname "$out")" "$SESSION_DIR/sessions/$name-$stamp"
  rc=0
  (
    cd /
    EVAL_BASE_URL="$EP_URL" EVAL_MODEL="${EP_MODEL:-}" EVAL_MAX_CONTEXT="${EP_CTX:-0}" \
      EVAL_MAX_TOKENS="${EP_MAXTOK:-0}" \
      EVAL_LABEL="${EP_LABEL:-}" EVAL_CONCURRENCY="${EP_CONCURRENCY:-$CONCURRENCY}" EVAL_SUITE="$suite" \
      EVAL_PRIVATE_TASKS="$PRIVATE_TASKS" EVAL_SESSIONS_DIR="$SESSION_DIR/sessions/$name-$stamp" \
      EVAL_OUT="$out" EVAL_ONLY="${EVAL_ONLY:-}" EVAL_TIMEOUT="${EVAL_TIMEOUT:-}" \
      EVAL_MAX_TURNS="${EVAL_MAX_TURNS:-}" GG_BIN="$SESSION_DIR/bin/$side/gg" \
      GG_API_KEY="${EP_KEY:-}" GG_MAX_RETRIES="$EVAL_RETRIES" "$EVAL_SCRIPT"
  ) > "$SESSION_DIR/logs/eval-$name-$stamp.log" 2>&1 || rc=$?
  [[ $rc -le 1 ]] || { log "eval $name ($side, $suite) crashed with exit $rc; see logs/eval-$name-$stamp.log"; return 1; }
  return 0
}

# --- the editor ---------------------------------------------------------------
run_editor() {  # prompt session-file timeout-secs stdout stderr rc-file
  local prompt="$1" esess="$2" limit="$3" out="$4" err="$5" rcfile="$6"
  local pidfile="$4.pid" deadline pid
  rm -f "$rcfile" "$pidfile"
  (
    cd "$ROOT"
    env -u GG_NEST_DEPTH -u GG_PARENT_SESSION -u GG_PARENT_MODEL -u GG_TOOL_CAP -u GG_MAX_TURNS_CAP -u GG_NO_HOOKS \
      GG_BASH_TIMEOUT="$EDITOR_BASH_TIMEOUT" AAE_PROMPT="$prompt" AAE_SESS="$esess" AAE_OUT="$out" \
      AAE_ERR="$err" AAE_RC="$rcfile" AAE_PID="$pidfile" \
      setsid bash -c 'echo $$ > "$AAE_PID"; "$1" --no-hooks -P "$2" -m "$3" --session-file "$AAE_SESS" --max-turns "$4" -p - < "$AAE_PROMPT" > "$AAE_OUT" 2> "$AAE_ERR"; echo $? > "$AAE_RC"' \
      _ "$EDITOR_GG" "$EDITOR_PROVIDER" "$EDITOR_MODEL" "$MAX_TURNS" > /dev/null 2>&1 &
  )
  for _ in $(seq 1 50); do
    [[ -s "$pidfile" ]] && break
    sleep 0.2
  done
  [[ -s "$pidfile" ]] || { log "the editor did not start; see $err"; return 1; }
  pid=$(cat "$pidfile")
  deadline=$(( $(date +%s) + limit ))
  while kill -0 "$pid" 2>/dev/null && [[ $(date +%s) -lt $deadline ]]; do sleep "${EDITOR_POLL:-3}"; done
  if kill -0 "$pid" 2>/dev/null; then
    log "the editor ran past ${limit}s; stopping its process group"
    kill -TERM -- "-$pid" 2>/dev/null || true
    sleep 10
    kill -KILL -- "-$pid" 2>/dev/null || true
    return 124
  fi
  [[ -s "$rcfile" ]] || { log "the editor left no exit status; see $err"; return 1; }
  return "$(cat "$rcfile")"
}

# --- git ---------------------------------------------------------------------
restore_best() {
  git -C "$ROOT" reset --hard -q "$BEST_COMMIT"
  git -C "$ROOT" clean -fdq
  rm -f "$ROOT/AAE-HYPOTHESIS.md" "$ROOT/AAE-DESIGN-REVIEW.md"
}
build_binary() {  # directory that receives gg
  (cd "$ROOT" && timeout -k 60 "$BUILD_TIMEOUT" $BUILD_CMD) > "$SESSION_DIR/logs/build-$(basename "$1")-$(date +%H%M%S).log" 2>&1 \
    || die "the build failed or timed out; see $SESSION_DIR/logs"
  [[ -x "$BUILT_GG" ]] || die "$BUILT_GG was not built"
  cp "$BUILT_GG" "$1/gg"
}
commit_through_gate() {  # message, log file
  local hooks
  hooks=$(git -C "$ROOT" config core.hooksPath || true)
  if [[ -n "$hooks" && -x "$ROOT/${hooks#/}/pre-commit" ]]; then
    timeout -k 60 "$GATE_TIMEOUT" git -C "$ROOT" commit -q -m "$1" >> "$2" 2>&1   # the hook is the gate
  else
    (cd "$ROOT" && timeout -k 60 "$GATE_TIMEOUT" ${GATE_CMD:-scripts/pre-commit-check.sh}) >> "$2" 2>&1
    git -C "$ROOT" commit -q -m "$1" >> "$2" 2>&1
  fi
}

refuse_foreign_dirt() {
  # What a resume is about to reset away must be the loop's own: the AAE files
  # it writes in the root, or a path that differs between the best commit and
  # the candidate ref a crashed experiment left behind. Anything else is the
  # developer's work, and reset --hard would destroy it.
  local dirty line path allowed="" foreign="" candidate ahead
  dirty=$(git -C "$ROOT" status --porcelain)
  if [[ -n "$dirty" ]]; then
    candidate=$(git -C "$ROOT" rev-parse -q --verify "refs/aae/$TAG/candidate" 2>/dev/null || true)
    if [[ -n "$candidate" ]]; then allowed=$(git -C "$ROOT" diff --name-only "$BEST_COMMIT" "$candidate"); fi
    while IFS= read -r line; do
      [[ -n "$line" ]] || continue
      path=${line:3}
      if [[ "$path" == *" -> "* ]]; then path=${path##* -> }; fi
      path=${path#\"}; path=${path%\"}
      case "$path" in
        AAE-HYPOTHESIS.md|AAE-DESIGN-REVIEW.md) continue ;;
      esac
      if [[ -n "$allowed" ]] && printf '%s\n' "$allowed" | grep -qxF -- "$path"; then continue; fi
      foreign+="$path"$'\n'
    done <<< "$dirty"
  fi
  if [[ -n "$foreign" ]]; then
    log "refusing to resume: the worktree holds changes the loop did not write:"
    printf '%s' "$foreign" | while IFS= read -r path; do
      if [[ -n "$path" ]]; then log "  $path"; fi
    done
    die "worktree changes the loop did not write ($(printf '%s' "$foreign" | paste -sd, -)); inspect them, then commit or stash before resuming"
  fi
  ahead=$(git -C "$ROOT" rev-list --count "$BEST_COMMIT..HEAD" 2>/dev/null || echo 0)
  if [[ -z "$dirty" && "$ahead" -eq 0 ]]; then return 0; fi
  log "resetting to $BEST_COMMIT discards:"
  printf '%s\n' "$dirty" | while IFS= read -r line; do
    if [[ -n "$line" ]]; then log "  ${line:3}"; fi
  done
  if [[ "$ahead" -gt 0 ]]; then
    git -C "$ROOT" log --reverse --format='%h %s' "$BEST_COMMIT..HEAD" | while IFS= read -r line; do log "  commit $line"; done
  fi
  return 0
}

# --- session state ------------------------------------------------------------
BRANCH=$(git -C "$ROOT" branch --show-current 2>/dev/null || echo "")
START=$(date +%s); END=$((START + BUDGET_S))
BEST_COMMIT=""; BASELINE_COMMIT=""; LAST_EXP=0; KEPT=0; BASELINE_TESTS=0; DRIFT=0; IDLE=0
EXP=0; DEC="$SESSION_DIR/eval/.decide.json"; DEC_SIDE="$SESSION_DIR/eval/.decide-side.json"

if [[ "$RESUME" -eq 1 ]]; then
  [[ -f "$SESSION_DIR/session.json" ]] || die "nothing to resume in $SESSION_DIR"
  saved() { PY state get --session-dir "$SESSION_DIR" "$1"; }
  BEST_COMMIT=$(saved best_commit); BASELINE_COMMIT=$(saved baseline_commit)
  LAST_EXP=$(saved exp_last); KEPT=$(saved kept)
  if [[ "$THRESHOLDS_GIVEN" -eq 0 ]]; then
    # Flags win; otherwise the session keeps the rule it started with.
    saved_rule() { local v; v=$(PY state get --session-dir "$SESSION_DIR" "$1"); [[ -n "$v" && "$v" != null ]] && echo "$v" || echo "$2"; }
    MAX_RATIO=$(saved_rule max_ratio "$MAX_RATIO"); MIN_WINS=$(saved_rule min_wins "$MIN_WINS")
    DISCARD_RATIO=$(saved_rule discard_ratio "$DISCARD_RATIO"); DISCARD_WINS=$(saved_rule discard_wins "$DISCARD_WINS")
    DISCARD_FLOOR=$(saved_rule discard_floor "$DISCARD_FLOOR"); MIN_DECISIVE=$(saved_rule min_decisive "$MIN_DECISIVE")
    STRONG_RATIO=$(saved_rule strong_ratio "$STRONG_RATIO")
  fi
  if [[ "$RESTART_CLOCK" -eq 1 ]]; then
    START=$(date +%s)
  else
    START=$(saved started_at)
  fi
  END=$((START + BUDGET_S)); BUDGET_S=$((END - START))
  # A restarted clock persists here: a resume that runs no experiment never
  # reaches checkpoint, and the next plain resume must not revive the old clock.
  PY state save --session-dir "$SESSION_DIR" "started_at=$START" >/dev/null
  [[ "$(saved root)" == "$ROOT" ]] || die "the session in $SESSION_DIR belongs to $(saved root), not $ROOT"
  git -C "$ROOT" cat-file -e "$BEST_COMMIT^{commit}" || die "best commit $BEST_COMMIT is gone"
  # The start refusals apply again: a resume that finds another branch checked
  # out must not reset it, and the tree must hold only the loop's own work.
  saved_branch=$(saved branch)
  if [[ "$saved_branch" == null ]]; then saved_branch=""; fi
  [[ "$BRANCH" == "$saved_branch" ]] \
    || die "the session ran on branch '${saved_branch:-detached HEAD}' but '${BRANCH:-detached HEAD}' is checked out; check out the session's branch before resuming"
  [[ ( "$BRANCH" != main && "$BRANCH" != master ) || "$ALLOW_MAIN" -eq 1 ]] || die "refusing to run on '$BRANCH'; use --allow-main"
  refuse_foreign_dirt
  restore_best
  log "resuming $TAG at $BEST_COMMIT after $LAST_EXP experiment(s), $(fmt_dur "$((END - $(date +%s)))") left"
else
  if [[ "$DRY_RUN" -eq 0 ]]; then
    [[ -z "$(git -C "$ROOT" status --porcelain)" ]] || die "working tree is dirty; commit or stash first"
    [[ ( "$BRANCH" != main && "$BRANCH" != master ) || "$ALLOW_MAIN" -eq 1 ]] || die "refusing to run on '$BRANCH'; use --allow-main"
    if [[ -f "$SESSION_DIR/session.json" ]]; then
      mv "$SESSION_DIR/session.json" "$SESSION_DIR/session.previous.json"
      # The previous session's eval records go with it: run_pass appends, so
      # records left behind would blend two code states into one noise band.
      moved_records=""
      mkdir -p "$SESSION_DIR/eval/previous"
      for old in "$SESSION_DIR"/eval/*.jsonl; do
        [[ -e "$old" ]] || continue
        mv -f "$old" "$SESSION_DIR/eval/previous/"
        moved_records=1
      done
      if [[ -n "$moved_records" ]]; then
        log "moved the old session.json and its eval records aside"
      else
        log "moved the old session.json aside"
      fi
    fi
  fi
  BEST_COMMIT=$(git -C "$ROOT" rev-parse HEAD); BASELINE_COMMIT=$BEST_COMMIT
  if [[ "$DRY_RUN" -eq 0 ]]; then
    # A stale best ref from an earlier launch must never outlive its session.
    git -C "$ROOT" update-ref "refs/aae/$TAG/best" "$BEST_COMMIT"
    git -C "$ROOT" update-ref -d "refs/aae/$TAG/candidate" 2>/dev/null || true
  fi
fi
RULE="--max-ratio $MAX_RATIO --min-wins $MIN_WINS --discard-ratio $DISCARD_RATIO --discard-wins $DISCARD_WINS --discard-floor $DISCARD_FLOOR --min-decisive $MIN_DECISIVE --strong-ratio $STRONG_RATIO"

resolve_endpoint
log "aae-loop: tag=$TAG root=$ROOT branch=${BRANCH:-detached} endpoint=$EP_LABEL model=${EP_MODEL:-probed} latency=$LATENCY budget=$(fmt_dur "$BUDGET_S")"

save_session() {
  PY state save --session-dir "$SESSION_DIR" "tag=$TAG" "session_dir=$SESSION_DIR" "root=$ROOT" \
    "branch=$BRANCH" "baseline_commit=$BASELINE_COMMIT" "started_at=$START" "budget_s=$BUDGET_S" \
    "editor={\"provider\": \"$EDITOR_PROVIDER\", \"model\": \"$EDITOR_MODEL\"}" \
    "endpoint={\"label\": \"$EP_LABEL\", \"model\": \"${EP_MODEL:-probed}\", \"latency\": [$LATENCY]}" >/dev/null
}

# --- setup --------------------------------------------------------------------
write_continuation_prompt() {
  local path="$SESSION_DIR/editor/continue.md"
  [[ -s "$path" ]] && return 0
  cat > "$path" <<'EOF'
Your previous run ended before the experiment was finished: it ran out of
time, or a response was cut off. Do not start over. This session already
holds everything you read and decided.

Finish now, in at most 15 tool calls:

1. If you have not settled on a change, settle on the smallest useful one now.
2. Complete that change. Keep it minimal and refactor nothing else.
3. Write `AAE-HYPOTHESIS.md` in the repository root with the five headings
   (Hypothesis, Class, Prediction, Evidence, Risk).
4. From the repository root run `cargo fmt --all`, `cargo test`,
   `cargo clippy --all-targets -- -D warnings` and `scripts/sync-docs.sh`, and
   fix what they report.
5. End with the SUMMARY and REFLECTION lines.

Leave the change uncommitted and run no git command that changes state.
EOF
}

setup() {
  local i
  log "setup: building the baseline binary"
  build_binary "$SESSION_DIR/bin/baseline"
  cp "$SESSION_DIR/bin/baseline/gg" "$SESSION_DIR/bin/best/gg"
  (cd "$ROOT" && timeout -k 60 "$GATE_TIMEOUT" cargo test --quiet) > "$SESSION_DIR/logs/baseline-tests.log" 2>&1 \
    || die "baseline cargo test failed or timed out; see logs/baseline-tests.log"
  BASELINE_TESTS=$(PY state test-count --log "$SESSION_DIR/logs/baseline-tests.log")
  for ((i = 1; i <= BASELINE_REPS; i++)); do
    over_budget && { log "token cap reached during the baseline"; break; }
    log "baseline core pass $i/$BASELINE_REPS"
    run_pass baseline core "$SESSION_DIR/eval/baseline-core.jsonl" || die "baseline pass $i crashed"
    if [[ $i -eq 1 ]]; then refuse_dead_benchmark "$SESSION_DIR/eval/baseline-core.jsonl"; fi
  done
  for suite in heldout private; do
    out="$SESSION_DIR/eval/baseline-$suite.jsonl"
    run_pass baseline "$suite" "$out" \
      || die "the baseline $suite pass crashed; see $SESSION_DIR/logs/eval-baseline-$suite-*.log"
    [[ -s "$out" ]] \
      || die "the baseline $suite pass produced no record; see $SESSION_DIR/logs/eval-baseline-$suite-*.log"
  done
  local suite spec
  for suite in core heldout private; do
    if [[ -f "$SESSION_DIR/eval/baseline-$suite.jsonl" ]]; then
      cp "$SESSION_DIR/eval/baseline-$suite.jsonl" "$SESSION_DIR/eval/best-$suite.jsonl"
    fi
  done
  PY decide aa --latency "$LATENCY" "$SESSION_DIR/eval/baseline-core.jsonl" $RULE > "$SESSION_DIR/report/aa.json"
  log "noise band (baseline split against itself): paths x$(field "$SESSION_DIR/report/aa.json" floor_ratio), medians x$(field "$SESSION_DIR/report/aa.json" ratio); the keep rule fires on $(python3 -c 'import sys; print(f"{100 * float(sys.argv[1]):.0f}%")' "$(field "$SESSION_DIR/report/aa.json" false_keep_rate)") of its own splits"
  if [[ "$(field "$SESSION_DIR/report/aa.json" would_keep)" == true ]]; then
    log "WARN: the rule would have kept the baseline against itself on the first split; treat keeps with care"
  fi
  PY decide score --latency "$LATENCY" "$SESSION_DIR/eval/baseline-core.jsonl" | tee -a "$LOG"
  timeout -k 60 "$BENCH_TIMEOUT" "$BENCH_SCRIPT" --runs "$BENCH_RUNS" --json "$SESSION_DIR/report/bench-baseline.json" \
    > "$SESSION_DIR/logs/bench-baseline.txt" 2>&1 \
    || log "WARN: the bench baseline failed or timed out; deterministic changes will be judged by non-regression only"
  cp "$BACKLOG_SRC" "$SESSION_DIR/backlog.md"
  EVAL_MAX_TURNS=120 EVAL_TIMEOUT=2400 run_pass baseline marathon "$SESSION_DIR/eval/marathon-baseline.jsonl" \
    || log "WARN: the baseline marathon pass failed"
  for spec in "${COMPARES[@]}"; do
    use_compare "$spec" || continue
    for suite in core heldout private; do
      run_pass baseline "$suite" "$SESSION_DIR/eval/compare-$EP_LABEL-baseline-$suite.jsonl" \
        || log "WARN: comparison $EP_LABEL baseline $suite failed"
    done
  done
  use_primary
}

refuse_dead_benchmark() {  # eval file
  # A baseline in which nothing passes measures nothing: every later verdict
  # would be a comparison with a void. Stop here, before the night is spent.
  local health
  health=$(PY decide health "$1")
  if [[ "$(printf '%s' "$health" | PY state field --file - ok)" != true ]]; then
    die "the benchmark endpoint did no useful work on the first baseline pass ($(printf '%s' "$health" | PY state field --file - reason)); check its key and URL, then see $SESSION_DIR/logs/eval-baseline-core-*.log"
  fi
}

# --- one experiment -----------------------------------------------------------
set_from_dec() {
  verdict=$(field "$DEC" verdict); reason=$(field "$DEC" reason)
  ratio=$(field "$DEC" ratio); wins=$(field "$DEC" wins); tasks=$(field "$DEC" tasks)
}
decide_core() {  # cand-core-file extra thresholds ("" for the keep rule)
  PY decide decide --latency "$LATENCY" --base "$SESSION_DIR/eval/best-core.jsonl" --cand "$1" $RULE ${2:-} > "$DEC"
}
recapture_baseline() {
  # The passes append, so each suite goes to a fresh file that replaces its
  # baseline only once the recapture produced something: a crashed or
  # over-budget pass must leave the old baseline standing.
  local i suite tmp
  for suite in core heldout private; do
    tmp="$SESSION_DIR/eval/.recapture-$suite.jsonl"
    rm -f "$tmp"
    if [[ "$suite" == core ]]; then
      for ((i = 1; i <= REPS + 1; i++)); do
        over_budget && break
        run_pass best core "$tmp" || break
      done
    else
      run_pass best "$suite" "$tmp" || true
    fi
    if [[ -s "$tmp" ]]; then
      mv "$tmp" "$SESSION_DIR/eval/best-$suite.jsonl"
    else
      rm -f "$tmp"
      log "WARN: the $suite recapture produced no pass; the old best-$suite.jsonl stays"
    fi
  done
}
side_holds() {  # suite: 0 when the pass rate holds, 1 when it dropped, 2 when the eval crashed
  # One pass cannot convict a candidate: a suspected drop is confirmed with
  # two more passes before it counts, and one failure in three is tolerated.
  local suite="$1" out="$SESSION_DIR/eval/$NNN-$1.jsonl" i
  run_pass candidate "$suite" "$out" || return 2
  PY decide decide --latency "$LATENCY" --base "$SESSION_DIR/eval/best-$suite.jsonl" \
    --cand "$out" $PASS_ONLY > "$DEC_SIDE"
  if [[ "$(field "$DEC_SIDE" verdict)" == discard ]]; then
    log "the $suite pass rate dropped on the first pass ($(field "$DEC_SIDE" reason)); confirming with two more"
    for i in 1 2; do
      run_pass candidate "$suite" "$out" || return 2
    done
    PY decide decide --latency "$LATENCY" --base "$SESSION_DIR/eval/best-$suite.jsonl" \
      --cand "$out" $PASS_ONLY > "$DEC_SIDE"
  fi
  [[ "$(field "$DEC_SIDE" verdict)" == discard ]] && return 1
  return 0
}

measure_behavioural() {
  local core="$SESSION_DIR/eval/$NNN-core.jsonl" i suite rc
  if [[ -x "$SESSION_DIR/bin/best/gg" ]]; then
    if EVAL_ONLY="$CANARY" run_pass best core "$SESSION_DIR/eval/$NNN-canary.jsonl"; then
      # Loose on purpose: this model wanders from pass to pass, so only a
      # change on every canary task at once reads as the model itself moving.
      if [[ "$(PY decide canary --turn-slack 8 --gen-slack 3 --drift-tasks 3 --latency "$LATENCY" --base "$SESSION_DIR/eval/best-core.jsonl" --cand "$SESSION_DIR/eval/$NNN-canary.jsonl" | PY state field --file - drift)" == true ]]; then
        DRIFT=$((DRIFT + 1))
        log "WARN: the canary drifts from the stored baseline ($DRIFT in a row)"
      else
        DRIFT=0
      fi
    fi
    if (( DRIFT >= 2 )); then
      log "recapturing the baseline for the current best"
      recapture_baseline
      DRIFT=0
    fi
  fi
  run_pass candidate core "$core" || { verdict=crash; reason="the core eval crashed"; return 0; }
  for ((i = 2; i <= REPS; i++)); do
    run_pass candidate core "$core" || { verdict=crash; reason="core pass $i crashed"; return 0; }
  done
  decide_core "$core" ""
  set_from_dec
  if [[ "$verdict" != discard ]]; then
    for suite in heldout private; do
      side_holds "$suite"
      rc=$?
      if [[ $rc -eq 2 ]]; then verdict=crash; reason="the $suite eval crashed"; return 0; fi
      if [[ $rc -eq 1 ]]; then verdict=discard; reason="$reason; $suite: $(field "$DEC_SIDE" reason)"; return 0; fi
    done
  fi
  return 0
}

# Deterministic and design changes claim not to move what the model sees, and
# a pass is never repeated exactly, so model-seconds say nothing about them
# here. They are judged by the benches (deterministic) and by the pass rate
# holding on every suite; the final confirmation and the design review see
# the whole branch.
measure_deterministic() {
  local bench_reason suite rc
  if [[ ! -f "$SESSION_DIR/report/bench-baseline.json" ]]; then
    bench_reason="no bench baseline, so the pass rate alone"
  else
    timeout -k 60 "$BENCH_TIMEOUT" "$BENCH_SCRIPT" --runs "$BENCH_RUNS" --json "$SESSION_DIR/report/bench-$NNN.json" \
      > "$SESSION_DIR/logs/bench-$NNN.txt" 2>&1 || { verdict=crash; reason="the benches failed to run or timed out"; return 0; }
    PY compare bench-compare --baseline "$SESSION_DIR/report/bench-baseline.json" \
      --cand "$SESSION_DIR/report/bench-$NNN.json" --exp "$EXP" --append "$SESSION_DIR/report/bench.jsonl" > "$DEC"
    if [[ "$(field "$DEC" verdict)" != improved ]]; then
      verdict=discard; reason="benches: $(field "$DEC" reason)"; return 0
    fi
    bench_reason="benches: $(field "$DEC" reason)"
  fi
  for suite in core heldout private; do
    side_holds "$suite"
    rc=$?
    if [[ $rc -eq 2 ]]; then verdict=crash; reason="the $suite eval crashed"; return 0; fi
    if [[ $rc -eq 1 ]]; then verdict=discard; reason="$suite: $(field "$DEC_SIDE" reason)"; return 0; fi
  done
  verdict=keep; reason="$bench_reason; the pass rate holds on core, heldout and private"
  return 0
}

run_experiment() {
  local prompt="$SESSION_DIR/editor/$NNN.prompt.txt" esess="$SESSION_DIR/editor/$NNN.jsonl"
  local hyp="$ROOT/AAE-HYPOTHESIS.md" expdir="$SESSION_DIR/report/experiments/$NNN"
  local assigned="" budget etime info summary reflection head cand tests ids
  local verdict="" reason="" ratio="" wins="" tasks="" patch="" class="" title="" slug="" gate
  gate="$SESSION_DIR/logs/$NNN-gate.log"
  budget=$(( $(remaining) - CLOSE_RESERVE_S - 600 ))
  (( budget < 300 )) && budget=300
  (( etime = EDITOR_TIMEOUT < budget ? EDITOR_TIMEOUT : budget ))
  summary="(re-measured)"
  reflection=""
  local again=""
  # --recandidate COMMIT:EXP[,COMMIT:EXP]: the first experiments of this run
  # re-measure commits an earlier run discarded, without an editor.
  if [[ -n "$RECANDIDATE" ]]; then
    again=$(printf '%s' "$RECANDIDATE" | cut -d, -f$((EXP - EXP_BASE)))
    if [[ $((EXP - EXP_BASE)) -gt 1 && "$RECANDIDATE" != *,* ]]; then again=""; fi
  fi
  mkdir -p "$expdir"
  if [[ -n "$again" ]]; then
    log "experiment $NNN: re-measuring ${again%%:*} (first measured as experiment ${again#*:}), no editor"
    # Only the commit's own change: overlaying its whole tree would also
    # undo every harness fix made since, which intake rightly rejects.
    if ! git -C "$ROOT" cherry-pick -n "${again%%:*}" > "$SESSION_DIR/logs/$NNN-apply.log" 2>&1; then
      git -C "$ROOT" cherry-pick --abort >/dev/null 2>&1 || true
      restore_best
      record_early gate_failed "the commit no longer applies cleanly on the current tree"
      note gate_failed "" "re-measurement did not apply" "" "${again%%:*} conflicts with the current tree"
      return 0
    fi
    git -C "$ROOT" update-ref -d CHERRY_PICK_HEAD >/dev/null 2>&1 || true
    cp "$SESSION_DIR/report/experiments/$(printf '%03d' "$((10#${again#*:}))")/hypothesis.md" "$hyp"
    # No editor ran, so no closing lines were extracted: reuse the original
    # experiment's closing when it survives, else an empty one.
    orig="$SESSION_DIR/report/experiments/$(printf '%03d' "$((10#${again#*:}))")/closing.json"
    if [[ -f "$orig" ]]; then cp "$orig" "$expdir/closing.json"; else echo '{"summary": "", "reflection": ""}' > "$expdir/closing.json"; fi
  else
    if [[ "$IDLE" -ge 3 ]]; then
      assigned=$(grep -m1 '^- \[ \] ' "$SESSION_DIR/backlog.md" | sed 's/^- \[ \] //' || true)
    fi
    PY prompt --session-dir "$SESSION_DIR" --root "$ROOT" --branch "$BRANCH" --best "$BEST_COMMIT" \
      --exp "$EXP" --program "$PROGRAM" --backlog "$SESSION_DIR/backlog.md" \
      --remaining "$(fmt_dur "$(remaining)")" --latency "$LATENCY" ${assigned:+--assigned "$assigned"} > "$prompt"
    log "experiment $NNN: editor ($etime s cap)${assigned:+, assigned}"
    local rc=0 cap pass
    run_editor "$prompt" "$esess" "$etime" "$SESSION_DIR/editor/$NNN.out" "$SESSION_DIR/editor/$NNN.err" "$SESSION_DIR/editor/$NNN.rc" \
      || rc=$?
    # An editor that was cut off, or that stopped without a hypothesis, keeps
    # its session and what it learned: it is asked to finish, not to start over.
    pass=0
    for cap in "${CONT_TIMEOUTS[@]}"; do
      if [[ -s "$hyp" && $rc -ne 124 ]]; then break; fi
      pass=$((pass + 1))
      log "experiment $NNN: editor run $((pass + 1)) on the same session ($cap s cap)"
      rc=0
      run_editor "$SESSION_DIR/editor/continue.md" "$esess" "$cap" "$SESSION_DIR/editor/$NNN.out.$pass" \
        "$SESSION_DIR/editor/$NNN.err.$pass" "$SESSION_DIR/editor/$NNN.rc.$pass" || rc=$?
    done
    mkdir -p "$expdir"
    PY state extract --session-file "$esess" > "$expdir/closing.json" 2>/dev/null || echo '{"summary": "", "reflection": ""}' > "$expdir/closing.json"
  fi
  summary=$(field "$expdir/closing.json" summary)
  reflection=$(field "$expdir/closing.json" reflection)
  if [[ -n "$reflection" && "$EXP" -gt 1 ]]; then
    PY state meta --session-dir "$SESSION_DIR" --exp $((EXP - 1)) --set-string "reflection=$reflection" >/dev/null
  fi

  # 1. the editor may not move git, and must leave a hypothesis and a change
  head=$(git -C "$ROOT" rev-parse HEAD)
  if [[ "$head" != "$BEST_COMMIT" ]]; then
    restore_best
    note editor_escaped "" "editor moved HEAD" "" "$BEST_COMMIT -> $head"
    record_early editor_escaped "HEAD moved from $BEST_COMMIT to $head"
    IDLE=$((IDLE + 1))
    return 0
  fi
  if ! info=$(PY intake --root "$ROOT" --ref "$BEST_COMMIT" --hypothesis "$hyp" --meta "$expdir/meta.json" 2>&1); then
    restore_best
    note gate_failed "" "intake rejected the change" "" "$(printf '%s' "$info" | tail -1 | cut -c1-300)"
    record_early gate_failed "$(printf '%s' "$info" | tail -1)"
    IDLE=$((IDLE + 1))
    return 0
  fi
  class=$(field "$expdir/meta.json" class); title=$(field "$expdir/meta.json" title); slug=$(field "$expdir/meta.json" slug)
  PY state meta --session-dir "$SESSION_DIR" --exp "$EXP" --set "status=running" "started=$(date +%s)" >/dev/null
  mv "$hyp" "$expdir/hypothesis.md"

  # 2. format, docs, then the commit through the repository's own gate
  (cd "$ROOT" && cargo fmt --all) >> "$gate" 2>&1 || true
  if ! (cd "$ROOT" && timeout -k 60 "$DOCS_TIMEOUT" $DOCS_CMD) > "$SESSION_DIR/logs/$NNN-docs.log" 2>&1; then
    restore_best
    note gate_failed "$class" "$title" "$summary" "docs out of sync ($DOCS_CMD)"
    record_early gate_failed "docs out of sync ($DOCS_CMD)"
    IDLE=$((IDLE + 1))
    return 0
  fi
  git -C "$ROOT" add -A
  if ! commit_through_gate "exp($NNN): $title" "$gate"; then
    restore_best
    note gate_failed "$class" "$title" "$summary" "$(grep -E 'FAILED|error' "$gate" | tail -1 | cut -c1-200)"
    record_early gate_failed "$(grep -E 'FAILED|error' "$gate" | tail -1)"
    IDLE=$((IDLE + 1))
    return 0
  fi
  cand=$(git -C "$ROOT" rev-parse HEAD)
  tests=$(PY state test-count --log "$gate")
  if [[ "$tests" -gt 0 && "$BASELINE_TESTS" -gt 0 && "$tests" -lt "$BASELINE_TESTS" ]]; then
    restore_best
    note gate_failed "$class" "$title" "$summary" "test count dropped: $BASELINE_TESTS -> $tests"
    record_early gate_failed "test count dropped: $BASELINE_TESTS -> $tests"
    IDLE=$((IDLE + 1))
    return 0
  fi
  PY state meta --session-dir "$SESSION_DIR" --exp "$EXP" --set "commit=$cand" >/dev/null
  log "committed $(git -C "$ROOT" rev-parse --short "$cand") [$class] $title"

  # 3. build the candidate, then measure from a clean tree at the last kept commit
  if ! (cd "$ROOT" && timeout -k 60 "$BUILD_TIMEOUT" $BUILD_CMD) > "$SESSION_DIR/logs/$NNN-build.log" 2>&1 || [[ ! -x "$BUILT_GG" ]]; then
    restore_best
    note crash "$class" "$title" "$summary" "the candidate did not build"
    record_early crash "the candidate did not build"
    return 0
  fi
  cp "$BUILT_GG" "$SESSION_DIR/bin/candidate/gg"
  git -C "$ROOT" update-ref "refs/aae/$TAG/candidate" "$cand"
  git -C "$ROOT" reset --hard -q "$BEST_COMMIT"
  git -C "$ROOT" clean -fdq
  case "$class" in
    deterministic) measure_deterministic ;;
    design) measure_plain ;;
    *) measure_behavioural ;;
  esac
  log "verdict: $verdict ($reason)"

  # 4. keep or discard
  if [[ "$verdict" == keep ]]; then
    git -C "$ROOT" reset --hard -q "$cand"
    BEST_COMMIT=$cand
    git -C "$ROOT" update-ref "refs/aae/$TAG/best" "$BEST_COMMIT"
    cp "$SESSION_DIR/bin/candidate/gg" "$SESSION_DIR/bin/best/gg"
    KEPT=$((KEPT + 1))
    patch=$(printf '%04d-%s.patch' "$KEPT" "$slug")
    git -C "$ROOT" format-patch -1 "$cand" --stdout > "$SESSION_DIR/patches/$patch"
    if [[ "$class" == behavioural ]]; then
      local suite i
      for suite in core heldout private; do
        if [[ -f "$SESSION_DIR/eval/$NNN-$suite.jsonl" ]]; then
          cp "$SESSION_DIR/eval/$NNN-$suite.jsonl" "$SESSION_DIR/eval/best-$suite.jsonl"
        fi
      done
      for ((i = 1; i <= TOPUP; i++)); do
        if (( $(remaining) <= CLOSE_RESERVE_S + 1500 )); then break; fi
        run_pass best core "$SESSION_DIR/eval/best-core.jsonl" || true
      done
    else
      cat "$SESSION_DIR/eval/$NNN-core.jsonl" >> "$SESSION_DIR/eval/best-core.jsonl"
      if [[ "$class" == deterministic ]]; then
        cp "$SESSION_DIR/report/bench-$NNN.json" "$SESSION_DIR/report/bench-baseline.json"
      fi
    fi
    ids=$(printf '%s\n%s\n' "$title" "$(field "$expdir/meta.json" hypothesis)" | grep -oE '\b[B-DP][0-9]{1,2}\b' | sort -u | paste -sd, - || true)
    if [[ -n "$ids" ]]; then
      PY state backlog-done --backlog "$SESSION_DIR/backlog.md" --ids "$ids"
    fi
  else
    git -C "$ROOT" update-ref -d "refs/aae/$TAG/candidate"
  fi
  IDLE=0
  PY state meta --session-dir "$SESSION_DIR" --exp "$EXP" --set "status=$verdict" --set-string "reason=$reason" "summary=$summary" "patch=$patch"
  if [[ "$verdict" == keep || "$verdict" == discard || "$verdict" == inconclusive ]] && [[ "$class" == behavioural ]]; then
    # The trajectory plots the score that carried the verdict: paths for a
    # path-score keep or for anything not kept, medians for a strong-median keep.
    local headline="floor_ratio"
    [[ "$(field "$DEC" kept_by)" == median ]] && headline="ratio"
    PY state meta --session-dir "$SESSION_DIR" --exp "$EXP" --set "ratio=$(field "$DEC" "$headline")" \
      "floor_ratio=$(field "$DEC" floor_ratio)" "median_ratio=$(field "$DEC" ratio)" "wins=$(field "$DEC" wins)" \
      "decisive=$(field "$DEC" decisive)" "tasks=$(field "$DEC" tasks)" "pass_ok=$(field "$DEC" pass_ok)" \
      --set-string "kept_by=$(field "$DEC" kept_by)" >/dev/null
  fi
  note "$verdict" "$class" "$title" "$summary" "$reason"
  return 0
}
record_early() {  # status reason: the record of an attempt that never got measured
  PY state meta --session-dir "$SESSION_DIR" --exp "$EXP" --set "status=$1" --set-string "reason=$2" >/dev/null
}
measure_plain() {
  local suite rc
  for suite in core heldout private; do
    side_holds "$suite"
    rc=$?
    if [[ $rc -eq 2 ]]; then verdict=crash; reason="the $suite eval crashed"; return 0; fi
    if [[ $rc -eq 1 ]]; then verdict=discard; reason="$suite: $(field "$DEC_SIDE" reason)"; return 0; fi
  done
  verdict=keep; reason="gates green and the pass rate holds on core, heldout and private"
  return 0
}

# --- close-out ----------------------------------------------------------------
confirm_champion() {
  local p side suite order
  for ((p = 1; p <= PAIRS; p++)); do
    if (( p % 2 )); then order="best baseline"; else order="baseline best"; fi
    for side in $order; do
      for suite in core heldout private; do
        [[ -f "$SESSION_DIR/eval/confirm-p$p-$side-$suite.jsonl" ]] && continue
        run_pass "$side" "$suite" "$SESSION_DIR/eval/confirm-p$p-$side-$suite.jsonl" \
          || log "WARN: confirmation pass $p ($side, $suite) crashed"
      done
    done
    over_budget && { log "token cap reached; the confirmation stops after $p pair(s)"; break; }
  done
  PY compare confirm --out "$SESSION_DIR/report/confirmation.json" --latency "$LATENCY" \
    --base-core $(ls "$SESSION_DIR"/eval/confirm-p*-baseline-core.jsonl 2>/dev/null || true) \
    --cand-core $(ls "$SESSION_DIR"/eval/confirm-p*-best-core.jsonl 2>/dev/null || true) \
    --base-held $(ls "$SESSION_DIR"/eval/confirm-p*-baseline-heldout.jsonl 2>/dev/null || true) \
    --cand-held $(ls "$SESSION_DIR"/eval/confirm-p*-best-heldout.jsonl 2>/dev/null || true) \
    --base-private $(ls "$SESSION_DIR"/eval/confirm-p*-baseline-private.jsonl 2>/dev/null || true) \
    --cand-private $(ls "$SESSION_DIR"/eval/confirm-p*-best-private.jsonl 2>/dev/null || true) \
    $RULE > "$DEC" 2>/dev/null || { log "WARN: no confirmation could be computed"; return 0; }
  log "confirmation: $(field "$DEC" verdict): $(field "$DEC" reason)"
}
compare_models() {
  local spec suite side lat
  for spec in "${COMPARES[@]}"; do
    use_compare "$spec" || continue
    lat=$(latency_for "$EP_LABEL")
    for side in baseline best; do
      for suite in core heldout private; do
        [[ -f "$SESSION_DIR/eval/compare-$EP_LABEL-$side-$suite.jsonl" ]] && continue
        run_pass "$side" "$suite" "$SESSION_DIR/eval/compare-$EP_LABEL-$side-$suite.jsonl" \
          || log "WARN: comparison $EP_LABEL ($side, $suite) failed"
      done
    done
    PY compare summary --out "$SESSION_DIR/report/comparison.json" --label "$EP_LABEL" --model "${EP_MODEL:-local}" \
      --latency "$lat" --base $(ls "$SESSION_DIR"/eval/compare-"$EP_LABEL"-baseline-core.jsonl 2>/dev/null || true) \
      --cand $(ls "$SESSION_DIR"/eval/compare-"$EP_LABEL"-best-core.jsonl 2>/dev/null || true) > "$DEC" 2>/dev/null \
      && log "comparison $EP_LABEL: x$(field "$DEC" ratio)" || log "WARN: comparison $EP_LABEL not summarised"
  done
  use_primary
}
run_marathon() {
  [[ -f "$SESSION_DIR/eval/marathon-baseline.jsonl" ]] || return 0
  EVAL_MAX_TURNS=120 EVAL_TIMEOUT=2400 run_pass best marathon "$SESSION_DIR/eval/marathon-best.jsonl" \
    || { log "WARN: the champion marathon pass failed"; return 0; }
  PY compare marathon --out "$SESSION_DIR/report/marathon.json" --latency "$LATENCY" \
    --base "$SESSION_DIR/eval/marathon-baseline.jsonl" --cand "$SESSION_DIR/eval/marathon-best.jsonl" > /dev/null \
    && log "marathon recorded" || true
}
design_review() {
  local prompt="$SESSION_DIR/editor/review.prompt.txt" budget
  budget=$(( $(remaining) - 240 ))
  (( budget < 300 )) && budget=300
  (( budget = REVIEW_TIMEOUT < budget ? REVIEW_TIMEOUT : budget ))
  cat > "$prompt" <<EOF
You are an independent senior Rust reviewer. Review the whole diff of this
worktree from commit $BASELINE_COMMIT to $BEST_COMMIT (\`git diff
$BASELINE_COMMIT $BEST_COMMIT\`) for design quality only: fit with the module
structure, naming, dead code, over-engineering, missing docs and tests, and
anything that breaks this repository's AGENTS.md conventions.

Do NOT edit any file in the repository and do NOT run any git command that
changes state (no commit, checkout, reset, stash, add or switch). Read only.

Write your review to \`AAE-DESIGN-REVIEW.md\` in the repository root: a
verdict line first, then the findings ordered by severity, each with a
file:line reference and the fix you recommend. Keep it under 700 words.
EOF
  log "design review: editor ($budget s cap)"
  run_editor "$prompt" "$SESSION_DIR/editor/review.jsonl" "$budget" "$SESSION_DIR/editor/review.out" \
    "$SESSION_DIR/editor/review.err" "$SESSION_DIR/editor/review.rc" || log "the reviewer exited with status $?"
  if [[ -s "$ROOT/AAE-DESIGN-REVIEW.md" ]]; then
    mv "$ROOT/AAE-DESIGN-REVIEW.md" "$SESSION_DIR/report/design-review.md"
    log "design review written"
  else
    log "WARN: no design review was written"
  fi
  restore_best
}
send_email() {
  local body="$SESSION_DIR/report/email.txt" sender="$HOME/.claude/skills/gmail/send.py"
  local creds="$HOME/.config/gmail-skill/creds-personal" subject
  PY report "$SESSION_DIR" --email > "$body"
  if [[ "$NO_EMAIL" -eq 1 || -z "$EMAIL_TO" || "$DRY_RUN" -eq 1 ]]; then
    log "email not sent; the body is in $body"
    return 0
  fi
  if [[ ! -f "$sender" || ! -f "$creds" ]]; then
    log "email not sent: $sender or the personal gmail creds are missing"
    return 0
  fi
  subject=$(python3 -c 'import json, sys; s = json.load(open(sys.argv[1])); print("gg AAE speed session " + str(s.get("tag", "")) + ": " + str(s.get("kept", 0)) + " kept after " + str(s.get("exp_last", 0)) + " experiments")' \
    "$SESSION_DIR/session.json" 2>/dev/null || echo "gg AAE speed session $TAG")
  if GMAIL_SKILL_CREDS="$creds" python3 "$sender" "$EMAIL_TO" --subject "$subject" --body-file "$body" \
      --attach "$SESSION_DIR/report/report.md" > "$SESSION_DIR/logs/email.log" 2>&1; then
    log "report emailed to $EMAIL_TO"
  else
    log "WARN: the email did not go out; see logs/email.log"
  fi
}
closeout() {
  log "close-out with $(fmt_dur "$(( $(date +%s) < END ? END - $(date +%s) : 0 ))") left"
  if [[ "$SKIP_CLOSEOUT" -eq 0 ]]; then
    confirm_champion
    compare_models
    run_marathon
    if (( $(remaining) > 900 )); then design_review; fi
  fi
  PY state save --session-dir "$SESSION_DIR" "finished_at=$(date +%s)" "best_commit=$BEST_COMMIT" "exp_last=$LAST_EXP" "kept=$KEPT" >/dev/null
  refresh
  send_email
  log "done: $KEPT kept of $LAST_EXP experiment(s); report in $SESSION_DIR/report/report.md"
}

# --- main ---------------------------------------------------------------------
experiment_guarded() {
  # An unexpected failure ends this experiment, not the night: inside the
  # subshell an ERR trap fires for any command that fails outside a guarded
  # branch. The experiment's counters come back through a small state file.
  local status=0
  rm -f "$SESSION_DIR/eval/.state"
  (
    set -E
    trap 'printf "[%s] unexpected failure in experiment %s: %s\n" "$(date +%H:%M:%S)" "$NNN" "$BASH_COMMAND" >&2; exit 70' ERR
    guarded_body
  ) || status=$?
  if [[ "$status" -eq 0 && -s "$SESSION_DIR/eval/.state" ]]; then
    { read -r BEST_COMMIT; read -r KEPT; read -r IDLE; read -r DRIFT; } < "$SESSION_DIR/eval/.state"
  elif [[ "$status" -ne 0 ]]; then
    log "experiment $NNN failed unexpectedly (status $status); restoring the last kept commit"
    if git -C "$ROOT" rev-parse -q --verify "refs/aae/$TAG/best" > /dev/null; then
      BEST_COMMIT=$(git -C "$ROOT" rev-parse "refs/aae/$TAG/best")
      KEPT=$(ls "$SESSION_DIR/patches" | wc -l)
    fi
    git -C "$ROOT" update-ref -d "refs/aae/$TAG/candidate" 2>/dev/null || true
    restore_best
    note crash "" "unexpected failure" "" "see $LOG"
    record_early crash "unexpected failure (status $status)"
    IDLE=$((IDLE + 1))
  fi
  rm -f "$SESSION_DIR/eval/.state"
  return 0
}
guarded_body() {
  trap 'printf "%s\n" "$BEST_COMMIT" "$KEPT" "$IDLE" "$DRIFT" > "$SESSION_DIR/eval/.state"' RETURN
  run_experiment
}

write_continuation_prompt
resolve_endpoint
PRI_URL="$EP_URL"; PRI_MODEL="$EP_MODEL"; PRI_CTX="$EP_CTX"; PRI_KEY="$EP_KEY"; PRI_MAXTOK="$EP_MAXTOK"
if [[ "$DRY_RUN" -eq 1 ]]; then
  save_session
  PY prompt --session-dir "$SESSION_DIR" --root "$ROOT" --branch "$BRANCH" --best "$BEST_COMMIT" --exp 1 \
    --program "$PROGRAM" --backlog "$BACKLOG_SRC" --remaining "$(fmt_dur "$BUDGET_S")" --latency "$LATENCY"
  exit 0
fi
if [[ "$RESUME" -eq 0 ]]; then
  setup
  checkpoint
  save_session
fi
if [[ "$SETUP_ONLY" -eq 1 ]]; then
  log "setup complete; start the experiments with --resume"
  exit 0
fi

EXP_BASE=$LAST_EXP
while :; do
  if [[ "$ITERATIONS" -gt 0 && $((EXP_BASE + ITERATIONS)) -le "$LAST_EXP" ]]; then break; fi
  if (( $(remaining) <= CLOSE_RESERVE_S + 900 )); then log "no time left for another experiment"; break; fi
  if over_budget; then log "token cap reached; no more experiments"; break; fi
  LAST_EXP=$((LAST_EXP + 1))
  NNN=$(printf '%03d' "$LAST_EXP")
  EXP=$LAST_EXP
  heartbeat
  log "=== experiment $NNN ==="
  experiment_guarded
  LAST_EXP=$EXP
  checkpoint
  refresh
done
EXP=0
closeout
