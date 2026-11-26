#!/usr/bin/env python3
"""Scoring and keep/discard decisions for scripts/aae-loop.sh. Stdlib only.

One pass of ``scripts/eval.sh`` appends one JSON record to its output file.
Each record carries per-task results with ``turns`` (model requests made),
``gen_tok`` (tokens generated) and ``sum_prompt`` (prompt tokens), plus the
pass flag. This module turns those counts into a speed score and a verdict.

Model-seconds. A task's score is what its requests cost the benchmark model,
estimated from counts rather than measured, because counts carry far less
run-to-run noise than latency:

    M(task) = turns * a + gen_tok * b + (sum_prompt / 1000) * c

``a`` is the fixed cost of one request, ``b`` the cost of one generated token
and ``c`` the cost of a thousand prompt tokens, all in seconds. ``PRESETS``
holds constants fitted on real gg sessions per provider; ``--latency``
overrides them with ``a,b,c``.

Verdict. Candidate passes are compared with baseline passes task by task,
each side reduced to its per-task median. ``ratio`` is the summed candidate
score over the summed baseline score and ``win_rate`` the share of tasks
where the candidate is cheaper. The pass rate has to hold first; then the
verdict is ``keep``, ``discard`` or ``inconclusive``.

Subcommands: ``score``, ``decide``, ``aa``, ``canary``, ``health``. See
``scripts/test-aae-loop.py``.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path

# (fixed seconds per request, seconds per generated token, seconds per 1k
# prompt tokens), least squares on request latency over real sessions.
PRESETS = {
    "chutes": (1.89, 0.0067, 0.010),
    "glm": (3.27, 0.0089, 0.010),
    "deepseek": (1.15, 0.0032, 0.020),
    # The local server's own reported rates: 93 tok/s decode, 1222 tok/s
    # prefill; the fixed term is a placeholder for queueing and connection.
    "strata": (0.30, 0.0107, 0.82),
}
DEFAULT_PRESET = "chutes"
COUNT_KEYS = ("turns", "gen_tok", "sum_prompt")


def parse_latency(spec: str) -> tuple[float, float, float]:
    """``a,b,c`` in seconds, or the name of a preset."""
    if spec in PRESETS:
        return PRESETS[spec]
    try:
        parts = [float(part) for part in spec.split(",")]
    except ValueError as exc:
        raise SystemExit(f"FAIL: --latency must be a,b,c or a preset name (got: {spec})") from exc
    if len(parts) != 3 or any(part < 0 for part in parts):
        raise SystemExit(f"FAIL: --latency needs three non-negative numbers (got: {spec})")
    return tuple(parts)


def preset_name(label: str) -> str:
    """The preset whose key appears in ``label``, else the default."""
    lowered = (label or "").lower()
    for key in PRESETS:
        if key in lowered:
            return key
    return DEFAULT_PRESET


def load_records(paths: list[str]) -> list[dict]:
    """Every parseable JSONL record from ``paths``, blank and torn lines skipped."""
    records: list[dict] = []
    for path in paths:
        try:
            lines = Path(path).read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise SystemExit(f"FAIL: cannot read {path}: {exc}") from exc
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except ValueError:
                continue
    return records


def task_score(result: dict, latency: tuple[float, float, float]) -> float:
    a, b, c = latency
    return (
        int(result.get("turns") or 0) * a
        + int(result.get("gen_tok") or 0) * b
        + int(result.get("sum_prompt") or 0) / 1000.0 * c
    )


def per_task_medians(records: list[dict], latency: tuple[float, float, float]) -> dict[str, dict]:
    """Per task, the median over passes of each count, of the score and of the pass flag."""
    samples: dict[str, dict[str, list[float]]] = {}
    for record in records:
        for result in record.get("results") or []:
            name = result.get("task")
            if not name:
                continue
            entry = samples.setdefault(
                name, {key: [] for key in (*COUNT_KEYS, "M", "pass")}
            )
            for key in COUNT_KEYS:
                entry[key].append(int(result.get(key) or 0))
            entry["M"].append(task_score(result, latency))
            entry["pass"].append(1.0 if result.get("pass") else 0.0)
    medians: dict[str, dict] = {}
    for name, entry in samples.items():
        medians[name] = {key: statistics.median(values) for key, values in entry.items()}
        medians[name]["runs"] = len(entry["M"])
    return medians


def mean_passed(records: list[dict]) -> float:
    """Mean number of passed tasks per pass."""
    passed = [int(record.get("passed") or 0) for record in records]
    return statistics.fmean(passed) if passed else 0.0


def pass_rate_ok(
    base_records: list[dict], cand_records: list[dict], tolerance: float
) -> tuple[bool, float, float]:
    """(ok, baseline mean passed, candidate mean passed); ``tolerance`` is in tasks."""
    base = mean_passed(base_records)
    cand = mean_passed(cand_records)
    return cand >= base - tolerance - 1e-9, base, cand


def compare(
    base_records: list[dict],
    cand_records: list[dict],
    latency: tuple[float, float, float],
    tolerance: float,
) -> dict:
    """Per-task comparison of candidate passes against baseline passes."""
    base = per_task_medians(base_records, latency)
    cand = per_task_medians(cand_records, latency)
    names = sorted(set(base) & set(cand))
    ok, base_passed, cand_passed = pass_rate_ok(base_records, cand_records, tolerance)
    base_total = sum(base[name]["M"] for name in names)
    cand_total = sum(cand[name]["M"] for name in names)
    eps = 1e-9
    rows = []
    for name in names:
        row = {"task": name}
        for key in ("turns", "gen_tok", "sum_prompt", "M", "pass"):
            row[f"base_{key}"] = base[name][key]
            row[f"cand_{key}"] = cand[name][key]
        row["ratio"] = (cand[name]["M"] / base[name]["M"]) if base[name]["M"] > eps else None
        rows.append(row)
    wins = sum(1 for row in rows if row["ratio"] is not None and row["ratio"] < 1.0 - 1e-9)
    return {
        "tasks": len(names),
        "wins": wins,
        "win_rate": (wins / len(names)) if names else 0.0,
        "ratio": (cand_total / base_total) if base_total > eps else None,
        "base_m": base_total,
        "cand_m": cand_total,
        "pass_ok": ok,
        "base_passed": base_passed,
        "cand_passed": cand_passed,
        "base_runs": len(base_records),
        "cand_runs": len(cand_records),
        "detail": rows,
    }


def verdict_of(result: dict, max_ratio: float, min_wins: float,
               discard_ratio: float, discard_wins: float) -> dict:
    """The keep/discard call for one comparison, with the reason."""
    if not result["pass_ok"]:
        result["verdict"] = "discard"
        result["reason"] = (
            f"pass rate dropped: {result['cand_passed']:.2f} < "
            f"{result['base_passed']:.2f} passed per pass"
        )
    elif not result["tasks"]:
        result["verdict"] = "discard"
        result["reason"] = "no task in common between the passes"
    elif result["ratio"] is None:
        result["verdict"] = "discard"
        result["reason"] = "baseline score is zero"
    elif result["ratio"] <= max_ratio and result["win_rate"] >= min_wins:
        result["verdict"] = "keep"
        result["reason"] = (
            f"model-seconds x{result['ratio']:.3f}, cheaper on "
            f"{result['wins']}/{result['tasks']} tasks"
        )
    elif result["ratio"] >= discard_ratio or result["win_rate"] <= discard_wins:
        result["verdict"] = "discard"
        result["reason"] = (
            f"model-seconds x{result['ratio']:.3f}, cheaper on "
            f"{result['wins']}/{result['tasks']} tasks"
        )
    else:
        result["verdict"] = "inconclusive"
        result["reason"] = (
            f"inside the noise band: model-seconds x{result['ratio']:.3f}, "
            f"cheaper on {result['wins']}/{result['tasks']} tasks"
        )
    # A clear loss on the score alone, whatever the pass rate says: enough to
    # stop a candidate after its first pass.
    result["clear_loss"] = result["ratio"] is not None and result["ratio"] >= discard_ratio
    return result


def emit(result: dict) -> None:
    json.dump(result, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")


def render_score(records: list[dict], latency: tuple[float, float, float]) -> tuple[list[str], dict]:
    """(Markdown lines, numbers): the per-task table and where the suite's time goes."""
    medians = per_task_medians(records, latency)
    a, b, c = latency
    turns = sum(m["turns"] for m in medians.values())
    gen = sum(m["gen_tok"] for m in medians.values())
    prompt = sum(m["sum_prompt"] for m in medians.values())
    total = sum(m["M"] for m in medians.values())
    share = lambda part: (100.0 * part / total) if total else 0.0  # noqa: E731
    numbers = {
        "total_m": total,
        "tasks": len(medians),
        "passes": len(records),
        "fixed_pct": share(turns * a),
        "decode_pct": share(gen * b),
        "prefill_pct": share(prompt / 1000.0 * c),
        "mean_passed": mean_passed(records),
    }
    lines = ["| Task | Pass | Turns | Gen tok | Prompt tok | Model-s |", "|---|---|---|---|---|---|"]
    for name in sorted(medians, key=lambda n: -medians[n]["M"]):
        m = medians[name]
        lines.append(
            f"| {name} | {m['pass'] * 100:.0f}% | {m['turns']:.0f} | "
            f"{m['gen_tok']:.0f} | {m['sum_prompt']:.0f} | {m['M']:.2f} |"
        )
    return lines, numbers


def cmd_score(args: argparse.Namespace) -> int:
    latency = parse_latency(args.latency)
    records = load_records(args.records)
    lines, numbers = render_score(records, latency)
    print("\n".join(lines))
    print(
        f"\nSuite model-seconds per pass (per-task medians): {numbers['total_m']:.2f} over "
        f"{numbers['tasks']} tasks, {numbers['passes']} pass(es). Fixed request cost "
        f"{numbers['fixed_pct']:.0f}%, decode {numbers['decode_pct']:.0f}%, prefill "
        f"{numbers['prefill_pct']:.0f}%. Mean passed {numbers['mean_passed']:.2f}."
    )
    if args.json:
        emit({"total_m": numbers["total_m"], "medians": per_task_medians(records, latency),
              "latency": list(latency)})
    return 0


def cmd_decide(args: argparse.Namespace) -> int:
    latency = parse_latency(args.latency)
    base = load_records(args.base)
    cand = load_records(args.cand)
    if not base or not cand:
        emit({"verdict": "discard", "reason": "missing baseline or candidate passes"})
        return 0
    result = compare(base, cand, latency, args.tolerance)
    verdict_of(result, args.max_ratio, args.min_wins, args.discard_ratio, args.discard_wins)
    emit(result)
    return 0


def cmd_aa(args: argparse.Namespace) -> int:
    """Baseline against itself: the false-positive the rule has to survive."""
    latency = parse_latency(args.latency)
    records = load_records(args.records)
    if len(records) < 2:
        raise SystemExit("FAIL: --aa needs at least two passes")
    half = len(records) // 2
    result = compare(records[:half], records[half:], latency, args.tolerance)
    verdict_of(result, args.max_ratio, args.min_wins, args.discard_ratio, args.discard_wins)
    result["would_keep"] = result["verdict"] == "keep"
    # Tighter rule for a session whose own noise would pass the default one.
    result["tight_ratio"] = round(max(0.5, (result["ratio"] or 1.0) - 0.01), 3)
    result["tight_wins"] = round(min(0.9, result["win_rate"] + 0.05), 3)
    emit(result)
    return 0


def cmd_canary(args: argparse.Namespace) -> int:
    """Drift check: one fresh baseline pass against the stored baseline medians."""
    latency = parse_latency(args.latency)
    base = load_records(args.base)
    cand = load_records(args.cand)
    if not base or not cand:
        emit({"drift": True, "reason": "missing passes"})
        return 0
    bm = per_task_medians(base, latency)
    cm = per_task_medians(cand, latency)
    drifted = []
    for name in sorted(set(bm) & set(cm)):
        turn_gap = abs(cm[name]["turns"] - bm[name]["turns"])
        gen = bm[name]["gen_tok"]
        gen_gap = abs(cm[name]["gen_tok"] - gen) / gen if gen > 0 else 0.0
        if turn_gap > args.turn_slack or gen_gap > args.gen_slack:
            drifted.append(
                {"task": name, "turns": [bm[name]["turns"], cm[name]["turns"]],
                 "gen_tok": [bm[name]["gen_tok"], cm[name]["gen_tok"]]}
            )
    ok, base_passed, cand_passed = pass_rate_ok(base, cand, args.tolerance)
    emit(
        {
            "drift": len(drifted) >= args.drift_tasks or not ok,
            "drifted": drifted,
            "pass_ok": ok,
            "base_passed": base_passed,
            "cand_passed": cand_passed,
        }
    )
    return 0


def cmd_health(args: argparse.Namespace) -> int:
    """Whether the newest pass of a file did real work: something passed and tokens were counted."""
    records = load_records(args.records)
    newest = records[-1] if records else {}
    passed = int(newest.get("passed") or 0)
    total = int(newest.get("total") or 0)
    tokens = int(newest.get("total_gen_tok") or 0) + int(newest.get("total_sum_prompt") or 0)
    if not records:
        reason = "no record was written"
    elif passed == 0 or tokens == 0:
        reason = f"{passed}/{total} passed, {tokens} tokens"
    else:
        reason = f"{passed}/{total} passed, {tokens} tokens"
    emit({"ok": bool(records) and passed > 0 and tokens > 0, "passed": passed, "total": total, "tokens": tokens, "reason": reason})
    return 0


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name: str, help_text: str) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=help_text)
        sub.add_argument("--latency", default=DEFAULT_PRESET, help="a,b,c in seconds, or a preset name")
        sub.add_argument("--tolerance", type=float, default=0.5, help="Passed tasks the candidate may lose")
        return sub

    score = add("score", "Per-task medians and the suite score of some passes")
    score.add_argument("records", nargs="+")
    score.add_argument("--json", action="store_true")

    for name, help_text in (("decide", "Candidate against baseline"), ("canary", "Drift check")):
        sub = add(name, help_text)
        sub.add_argument("--base", nargs="+", required=True)
        sub.add_argument("--cand", nargs="+", required=True)

    for sub in (commands.choices["decide"],):
        sub.add_argument("--max-ratio", type=float, default=0.92)
        sub.add_argument("--min-wins", type=float, default=0.65)
        sub.add_argument("--discard-ratio", type=float, default=1.05)
        sub.add_argument("--discard-wins", type=float, default=0.40)

    canary = commands.choices["canary"]
    canary.add_argument("--turn-slack", type=float, default=2.0)
    canary.add_argument("--gen-slack", type=float, default=0.5)
    canary.add_argument("--drift-tasks", type=int, default=2)

    health = add("health", "Whether the newest pass did real work")
    health.add_argument("records", nargs="+")

    aa = add("aa", "Baseline against itself: the noise band")
    aa.add_argument("records", nargs="+")
    aa.add_argument("--max-ratio", type=float, default=0.92)
    aa.add_argument("--min-wins", type=float, default=0.65)
    aa.add_argument("--discard-ratio", type=float, default=1.05)
    aa.add_argument("--discard-wins", type=float, default=0.40)
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    handlers = {"score": cmd_score, "decide": cmd_decide, "aa": cmd_aa, "canary": cmd_canary, "health": cmd_health}
    return handlers[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
