#!/usr/bin/env bash
# Model-free benches for the harness mechanics: wire building, request
# serialisation, the compaction cut, tool dispatch and tool latency.
#
# Runs the `bench_*` tests (src/agent/loop_/tests/bench.rs) in the release
# test build N times and prints one line per bench, in first-seen order:
#
#   name<TAB>median<TAB>min<TAB>max<TAB>unit
#
# Usage:
#   scripts/bench.sh [--runs N] [--json OUT]
#
# --runs N     runs of the cargo command (default 3)
# --json OUT   also write {"runs": N, "benches": {name: {unit, median,
#              min, max}}} there; a relative path is from the caller's
#              directory, and missing directories are created
#
# The first run compiles; later runs reuse the build. Only the result
# lines go to stdout. When cargo fails, its stderr and then its stdout
# (where the test harness reports failures) are printed and the script
# exits 1.
set -euo pipefail

usage() {
  echo "usage: scripts/bench.sh [--runs N] [--json OUT]" >&2
  exit 1
}

RUNS=3
JSON_OUT=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --runs) [[ $# -ge 2 ]] || usage; RUNS="$2"; shift 2 ;;
    --json) [[ $# -ge 2 ]] || usage; JSON_OUT="$2"; shift 2 ;;
    *) usage ;;
  esac
done
[[ "$RUNS" =~ ^[1-9][0-9]*$ ]] || {
  echo "bench.sh: --runs needs a positive integer, got '$RUNS'" >&2
  usage
}
[[ -z "$JSON_OUT" || "$JSON_OUT" == /* ]] || JSON_OUT="$PWD/$JSON_OUT"
[[ -z "$JSON_OUT" ]] || mkdir -p -- "$(dirname -- "$JSON_OUT")"

cd "$(dirname -- "${BASH_SOURCE[0]}")/.." >/dev/null 2>&1   # CDPATH makes a bare cd print
WORK=$(mktemp -d "${TMPDIR:-/tmp}/gg-bench.XXXXXX")
trap 'rm -rf "$WORK"' EXIT

for ((run = 1; run <= RUNS; run++)); do
  echo "bench: run $run of $RUNS" >&2
  status=0
  cargo test --release bench_ -- --ignored --nocapture --test-threads=1 \
    >"$WORK/stdout.$run" 2>"$WORK/stderr.$run" || status=$?
  if [[ "$status" -ne 0 ]]; then
    cat "$WORK/stderr.$run" "$WORK/stdout.$run" >&2
    exit 1
  fi
done

python3 - "$WORK" "$RUNS" "$JSON_OUT" <<'PY'
import json, re, statistics, sys
from pathlib import Path

work, runs, json_out = Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3]

# Bench name -> {"unit": str, "values": [float]}, in first-seen order. The
# test harness prefixes a test's first output line with `test <name> ...`,
# so the marker is searched for anywhere in a line.
benches = {}
for run in range(1, runs + 1):
    for stream in ("stdout", "stderr"):
        log = work / f"{stream}.{run}"
        for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
            found = re.search(r'BENCH (\{"bench":.*\})\s*$', line)
            if not found:
                continue
            record = json.loads(found.group(1))
            bench = benches.setdefault(record["bench"], {"unit": record["unit"], "values": []})
            bench["values"].append(float(record["value"]))
if not benches:
    sys.exit("bench.sh: no BENCH lines in cargo's output")

report = {}
for name, bench in benches.items():
    values = bench["values"]
    stats = {
        "unit": bench["unit"],
        "median": round(statistics.median(values), 3),
        "min": round(min(values), 3),
        "max": round(max(values), 3),
    }
    report[name] = stats
    print(f"{name}\t{stats['median']}\t{stats['min']}\t{stats['max']}\t{stats['unit']}")

if json_out:
    Path(json_out).write_text(json.dumps({"runs": runs, "benches": report}) + "\n", encoding="utf-8")
PY
