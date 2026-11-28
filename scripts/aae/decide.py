#!/usr/bin/env python3
"""Scoring and keep/discard decisions for scripts/aae-loop.sh. Stdlib only.

One pass of ``scripts/eval.sh`` appends one JSON record to its output file.
Each record carries per-task results with ``turns`` (model requests made),
``gen_tok`` (tokens generated) and ``sum_prompt`` (prompt tokens), plus the
pass flag. This module turns those counts into speed scores and a verdict.

Model-seconds. A task result costs what its requests cost the benchmark
model, estimated from counts rather than measured, because counts carry far
less noise than latency:

    M = turns * a + gen_tok * b + (sum_prompt / 1000) * c

``a`` is the fixed cost of one request, ``b`` the cost of one generated token
and ``c`` the cost of a thousand prompt tokens, all in seconds. ``PRESETS``
holds constants fitted on real gg sessions per provider; ``--latency``
overrides them with ``a,b,c``.

Two scores per task. A model sometimes wanders on a task (re-reads, re-runs,
loops), so the score per pass is lopsided: the same binary and task can take
twice the model-seconds on one pass as on the next. Repeats average that too
slowly to separate candidates. Each task therefore has

- a path score, its LOWEST M over the passes: the work done when the model
  does not wander, which is stable from pass to pass;
- a median score, the median of M over the passes.

The suite score is the sum over tasks of either. ``ratio`` is the candidate's
median score over the baseline's and ``floor_ratio`` the same for path scores.
A task is decisive when its path score moved by 5% or more; tasks that did
not move are not counted as losses.

Verdict. The pass rate has to hold first. With ``--min-wins`` above zero a
candidate is kept when its path score improves by the stated margin on enough
decisive tasks, or when its median score improves by ``--strong-ratio``, a
margin wide enough to be seen through the wandering. With ``--min-wins 0``
the call is a non-regression check: keep only when neither score grows past
``--max-ratio``.

Subcommands: ``score``, ``decide``, ``aa``, ``canary``, ``health``. See
``scripts/test-aae-loop.py``.
"""

from __future__ import annotations

import argparse
import itertools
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
DECISIVE = 0.05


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
    """Per task: the median over the passes of each count, of the score and of
    the pass flag; the lowest score (``minM``); and the number of passes."""
    samples: dict[str, dict[str, list[float]]] = {}
    for record in records:
        for result in record.get("results") or []:
            name = result.get("task")
            if not name:
                continue
            entry = samples.setdefault(name, {key: [] for key in (*COUNT_KEYS, "M", "pass")})
            for key in COUNT_KEYS:
                entry[key].append(int(result.get(key) or 0))
            entry["M"].append(task_score(result, latency))
            entry["pass"].append(1.0 if result.get("pass") else 0.0)
    medians: dict[str, dict] = {}
    for name, entry in samples.items():
        medians[name] = {key: statistics.median(values) for key, values in entry.items()}
        medians[name]["minM"] = min(entry["M"])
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
    """Candidate passes against baseline passes, task by task."""
    base = per_task_medians(base_records, latency)
    cand = per_task_medians(cand_records, latency)
    names = sorted(set(base) & set(cand))
    ok, base_passed, cand_passed = pass_rate_ok(base_records, cand_records, tolerance)
    eps = 1e-9
    rows = []
    decisive = wins = median_decisive = median_wins = 0
    for name in names:
        row = {"task": name}
        for key in ("turns", "gen_tok", "sum_prompt", "M", "minM", "pass"):
            row[f"base_{key}"] = base[name][key]
            row[f"cand_{key}"] = cand[name][key]
        row["ratio"] = (cand[name]["M"] / base[name]["M"]) if base[name]["M"] > eps else None
        row["floor_ratio"] = (cand[name]["minM"] / base[name]["minM"]) if base[name]["minM"] > eps else None
        if row["floor_ratio"] is not None and abs(row["floor_ratio"] - 1.0) >= DECISIVE:
            decisive += 1
            wins += row["floor_ratio"] < 1.0
        if row["ratio"] is not None and abs(row["ratio"] - 1.0) >= DECISIVE:
            median_decisive += 1
            median_wins += row["ratio"] < 1.0
        rows.append(row)
    base_total = sum(base[name]["M"] for name in names)
    cand_total = sum(cand[name]["M"] for name in names)
    base_floor = sum(base[name]["minM"] for name in names)
    cand_floor = sum(cand[name]["minM"] for name in names)
    return {
        "tasks": len(names),
        "ratio": (cand_total / base_total) if base_total > eps else None,
        "floor_ratio": (cand_floor / base_floor) if base_floor > eps else None,
        "base_m": base_total,
        "cand_m": cand_total,
        "decisive": decisive,
        "wins": wins,
        "win_rate": (wins / decisive) if decisive else 0.5,
        "median_decisive": median_decisive,
        "median_wins": median_wins,
        "median_win_rate": (median_wins / median_decisive) if median_decisive else 0.5,
        "pass_ok": ok,
        "base_passed": base_passed,
        "cand_passed": cand_passed,
        "base_runs": len(base_records),
        "cand_runs": len(cand_records),
        "detail": rows,
    }


def verdict_of(
    result: dict,
    max_ratio: float,
    min_wins: float,
    discard_ratio: float,
    discard_wins: float,
    discard_floor: float = 0.98,
    min_decisive: int = 3,
    strong_ratio: float = 0.65,
) -> dict:
    """The keep/discard call for one comparison, with the reason and what
    justified a keep (``kept_by``: the path scores, the medians, or nothing)."""
    floor = result.get("floor_ratio")
    ratio = result.get("ratio")
    wins = result.get("wins", 0)
    decisive = result.get("decisive", 0)
    result["kept_by"] = None
    result["clear_loss"] = (
        floor is not None and ratio is not None and floor >= discard_floor and ratio >= discard_ratio
    )
    if not result["pass_ok"]:
        result["verdict"] = "discard"
        result["reason"] = (
            f"pass rate dropped: {result['cand_passed']:.2f} < "
            f"{result['base_passed']:.2f} passed per pass"
        )
    elif not result["tasks"]:
        result["verdict"] = "discard"
        result["reason"] = "no task in common between the passes"
    elif floor is None or ratio is None:
        result["verdict"] = "discard"
        result["reason"] = "baseline score is zero"
    else:
        scores = f"paths x{floor:.3f}, medians x{ratio:.3f}"
        if min_wins <= 0:
            if floor <= max_ratio and ratio <= max_ratio:
                result.update(verdict="keep", kept_by="floor", reason=f"no regression: {scores}")
            elif result["clear_loss"]:
                result.update(verdict="discard", reason=f"regressed: {scores}")
            else:
                result.update(verdict="inconclusive", reason=f"mixed: {scores}")
        elif floor <= max_ratio and result["win_rate"] >= min_wins and decisive >= min_decisive:
            result.update(
                verdict="keep", kept_by="floor",
                reason=f"{scores}, cheaper on {wins}/{decisive} decisive tasks",
            )
        elif ratio <= strong_ratio and result.get("median_win_rate", 0.0) >= 0.6:
            result.update(
                verdict="keep", kept_by="median",
                reason=(
                    f"{scores}, cheaper on {result['median_wins']}/"
                    f"{result['median_decisive']} decisive tasks"
                ),
            )
        elif result["clear_loss"]:
            result.update(verdict="discard", reason=f"not better: {scores}")
        else:
            result.update(
                verdict="inconclusive",
                reason=f"inside the noise band: {scores}, cheaper on {wins}/{decisive} decisive tasks",
            )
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


def rule_from(args: argparse.Namespace) -> dict:
    """The keep rule's numbers, as the flags give them."""
    return {
        "max_ratio": args.max_ratio, "min_wins": args.min_wins, "discard_ratio": args.discard_ratio,
        "discard_wins": args.discard_wins, "discard_floor": args.discard_floor,
        "min_decisive": args.min_decisive, "strong_ratio": args.strong_ratio,
    }


def cmd_decide(args: argparse.Namespace) -> int:
    latency = parse_latency(args.latency)
    base = load_records(args.base)
    cand = load_records(args.cand)
    if not base or not cand:
        emit({"verdict": "discard", "reason": "missing baseline or candidate passes"})
        return 0
    result = compare(base, cand, latency, args.tolerance)
    verdict_of(result, **rule_from(args))
    emit(result)
    return 0


def cmd_aa(args: argparse.Namespace) -> int:
    """Baseline against itself: how often the rule would keep a change that is none."""
    latency = parse_latency(args.latency)
    records = load_records(args.records)
    if len(records) < 2:
        raise SystemExit("FAIL: --aa needs at least two passes")
    half = len(records) // 2
    result = compare(records[:half], records[half:], latency, args.tolerance)
    verdict_of(result, **rule_from(args))
    result["would_keep"] = result["verdict"] == "keep"
    kept = splits = 0
    # A split holding more than half the passes is the complement of a smaller
    # one, already judged, so it is skipped. At exactly half, which only an
    # even record count reaches, both directions of the partition are judged.
    for size in range(1, len(records)):
        for chosen in itertools.combinations(range(len(records)), size):
            if size > len(records) // 2:
                continue
            side = set(chosen)
            split = compare(
                [r for i, r in enumerate(records) if i not in side],
                [r for i, r in enumerate(records) if i in side], latency, args.tolerance,
            )
            verdict_of(split, **rule_from(args))
            kept += split["verdict"] == "keep"
            splits += 1
    result["splits"] = splits
    result["false_keep_rate"] = (kept / splits) if splits else 0.0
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
    # The pass check is per task: a canary pass holds three tasks and the
    # stored baseline thirteen, so their pass counts are not comparable.
    failed = sorted(
        name for name in set(bm) & set(cm)
        if cm[name]["pass"] < 0.5 and bm[name]["pass"] >= 0.5
    )
    emit({"drift": len(drifted) >= args.drift_tasks or bool(failed), "drifted": drifted,
          "failed": failed, "pass_ok": not failed})
    return 0


def cmd_health(args: argparse.Namespace) -> int:
    """Whether the newest pass of a file did real work: something passed and tokens were counted."""
    records = load_records(args.records)
    newest = records[-1] if records else {}
    passed = int(newest.get("passed") or 0)
    total = int(newest.get("total") or 0)
    tokens = int(newest.get("total_gen_tok") or 0) + int(newest.get("total_sum_prompt") or 0)
    reason = "no record was written" if not records else f"{passed}/{total} passed, {tokens} tokens"
    emit({"ok": bool(records) and passed > 0 and tokens > 0, "passed": passed, "total": total,
          "tokens": tokens, "reason": reason})
    return 0


def add_rule(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--max-ratio", type=float, default=0.88)
    sub.add_argument("--min-wins", type=float, default=0.75)
    sub.add_argument("--discard-ratio", type=float, default=1.05)
    sub.add_argument("--discard-wins", type=float, default=0.0)
    sub.add_argument("--discard-floor", type=float, default=0.98)
    sub.add_argument("--min-decisive", type=int, default=3)
    sub.add_argument("--strong-ratio", type=float, default=0.65)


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
    add_rule(commands.choices["decide"])

    canary = commands.choices["canary"]
    canary.add_argument("--turn-slack", type=float, default=2.0)
    canary.add_argument("--gen-slack", type=float, default=0.5)
    canary.add_argument("--drift-tasks", type=int, default=2)

    health = add("health", "Whether the newest pass did real work")
    health.add_argument("records", nargs="+")

    aa = add("aa", "Baseline against itself: the noise band")
    aa.add_argument("records", nargs="+")
    add_rule(aa)
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    handlers = {"score": cmd_score, "decide": cmd_decide, "aa": cmd_aa, "canary": cmd_canary, "health": cmd_health}
    return handlers[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
