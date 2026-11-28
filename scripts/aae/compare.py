#!/usr/bin/env python3
"""Bench comparisons and the closing summaries for scripts/aae-loop.sh. Stdlib only.

- ``bench-compare``: a candidate's bench medians against the baseline's, bench
  by bench, with the baseline's own run-to-run spread as the noise floor.
- ``summary``: the champion against the baseline on one endpoint (the
  comparison models), as one entry of a JSON list.
- ``marathon``: the champion against the baseline on the marathon tasks.
- ``confirm``: the champion's interleaved passes against the original
  baseline: the core keep rule plus the pass checks on the heldout suites.

See scripts/test-aae-loop.py.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import decide  # noqa: E402


def load_json(path: Path, default: object) -> object:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def bench_compare(base: dict, cand: dict, min_gain: float = 0.03, max_regression: float = 0.05) -> dict:
    """Per bench: the change and the baseline's spread; a verdict over all of them."""
    rows: list[dict] = []
    improved: list[str] = []
    regressed: list[str] = []
    for name, after_bench in sorted(cand.items()):
        before_bench = base.get(name) or {}
        before, after = before_bench.get("median"), after_bench.get("median")
        if not before or after is None:
            continue
        before, after = float(before), float(after)
        spread = (float(before_bench.get("max", before)) - float(before_bench.get("min", before))) / before
        change = (after - before) / before
        rows.append(
            {"bench": name, "unit": after_bench.get("unit") or before_bench.get("unit"),
             "before": before, "after": after, "change": round(change, 4), "noise": round(spread, 4)}
        )
        if change <= -max(min_gain, spread):
            improved.append(name)
        elif change >= max(max_regression, spread):
            regressed.append(name)
    if regressed:
        verdict = "regressed"
        reason = f"slower on {', '.join(regressed)}"
    elif improved:
        verdict = "improved"
        reason = f"faster on {', '.join(improved)} beyond the baseline's own spread"
    else:
        verdict = "flat"
        reason = "no bench moved beyond the baseline's own spread"
    return {"verdict": verdict, "improved": improved, "regressed": regressed, "rows": rows, "reason": reason}


def cmd_bench_compare(args: argparse.Namespace) -> int:
    result = bench_compare(
        (load_json(args.baseline, {}) or {}).get("benches") or {},
        (load_json(args.cand, {}) or {}).get("benches") or {},
        args.min_gain, args.max_regression,
    )
    if args.append:
        with args.append.open("a", encoding="utf-8") as handle:
            for row in result["rows"]:
                handle.write(json.dumps({"exp": args.exp, **row}, sort_keys=True) + "\n")
    decide.emit(result)
    return 0


def side(records: list[dict], latency: tuple[float, float, float]) -> dict:
    medians = decide.per_task_medians(records, latency)
    return {
        "total_m": sum(m["M"] for m in medians.values()),
        "passed": decide.mean_passed(records),
        "turns": sum(m["turns"] for m in medians.values()),
        "gen_tok": sum(m["gen_tok"] for m in medians.values()),
        "runs": len(records),
    }


def ratio_of(base: dict, cand: dict) -> float | None:
    return (cand["total_m"] / base["total_m"]) if base.get("total_m") else None


def cmd_summary(args: argparse.Namespace) -> int:
    latency = decide.parse_latency(args.latency)
    base = side(decide.load_records(args.base), latency)
    cand = side(decide.load_records(args.cand), latency)
    entry = {"label": args.label, "model": args.model, "base": base, "cand": cand, "ratio": ratio_of(base, cand)}
    entries = [item for item in (load_json(args.out, []) or []) if item.get("label") != args.label]
    entries.append(entry)
    write_json(args.out, entries)
    decide.emit(entry)
    return 0


def cmd_marathon(args: argparse.Namespace) -> int:
    latency = decide.parse_latency(args.latency)
    base = decide.per_task_medians(decide.load_records(args.base), latency)
    cand = decide.per_task_medians(decide.load_records(args.cand), latency)

    def cell(medians: dict, name: str) -> dict:
        m = medians[name]
        return {"passed": m["pass"] >= 0.5, "turns": m["turns"], "gen_tok": m["gen_tok"], "M": m["M"]}

    rows = [
        {"task": name, "base": cell(base, name), "cand": cell(cand, name)}
        for name in sorted(set(base) & set(cand))
    ]
    write_json(args.out, rows)
    decide.emit(rows)
    return 0


def cmd_confirm(args: argparse.Namespace) -> int:
    latency = decide.parse_latency(args.latency)
    base = decide.load_records(args.base_core)
    cand = decide.load_records(args.cand_core)
    if not base or not cand:
        result = {"verdict": "refuted", "confirmed": False, "reason": "missing confirmation passes"}
        write_json(args.out, result)
        decide.emit(result)
        return 0
    core = decide.compare(base, cand, latency, args.tolerance)
    decide.verdict_of(core, **decide.rule_from(args))
    for key, base_paths, cand_paths in (
        ("heldout", args.base_held, args.cand_held), ("private", args.base_private, args.cand_private)
    ):
        checked = None
        if base_paths and cand_paths:
            base_side = decide.load_records(base_paths)
            cand_side = decide.load_records(cand_paths)
            if base_side and cand_side:
                side_result = decide.compare(base_side, cand_side, latency, 0.5)
                checked = side_result["pass_ok"]
                core[f"{key}_passed"] = [side_result["base_passed"], side_result["cand_passed"]]
        core[f"{key}_pass_ok"] = checked
    dropped = [key for key in ("heldout", "private") if core[f"{key}_pass_ok"] is False]
    missing = [key for key in ("heldout", "private") if core[f"{key}_pass_ok"] is None]
    confirmed = core["verdict"] == "keep" and not dropped and not missing
    if dropped or missing:
        verdict = "refuted"
        notes = [f"the {key} pass rate dropped" for key in dropped]
        notes += [f"no {key} evidence, so that check is not confirmed" for key in missing]
        core["reason"] += "; " + "; ".join(notes)
    else:
        verdict = core["verdict"]
    result = {**core, "verdict": verdict, "confirmed": confirmed}
    if missing:
        result["missing_evidence"] = missing
    write_json(args.out, result)
    decide.emit(result)
    return 0


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)

    bench = commands.add_parser("bench-compare", help="Candidate benches against the baseline's")
    bench.add_argument("--baseline", required=True, type=Path)
    bench.add_argument("--cand", required=True, type=Path)
    bench.add_argument("--exp", default=0)
    bench.add_argument("--append", type=Path, help="Also append one row per bench to this JSONL file")
    bench.add_argument("--min-gain", type=float, default=0.03)
    bench.add_argument("--max-regression", type=float, default=0.05)

    def scored(name: str, help_text: str) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=help_text)
        sub.add_argument("--base", nargs="+", required=True)
        sub.add_argument("--cand", nargs="+", required=True)
        sub.add_argument("--out", required=True, type=Path)
        sub.add_argument("--latency", default=decide.DEFAULT_PRESET)
        return sub

    summary = scored("summary", "Champion against baseline on one endpoint")
    summary.add_argument("--label", required=True)
    summary.add_argument("--model", default="")
    scored("marathon", "Champion against baseline on the marathon tasks")

    confirm = commands.add_parser("confirm", help="The champion against the original baseline")
    confirm.add_argument("--out", required=True, type=Path)
    confirm.add_argument("--latency", default=decide.DEFAULT_PRESET)
    confirm.add_argument("--base-core", nargs="+", required=True)
    confirm.add_argument("--cand-core", nargs="+", required=True)
    confirm.add_argument("--base-held", nargs="*")
    confirm.add_argument("--cand-held", nargs="*")
    confirm.add_argument("--base-private", nargs="*")
    confirm.add_argument("--cand-private", nargs="*")
    confirm.add_argument("--tolerance", type=float, default=1.0)
    decide.add_rule(confirm)
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    return {"bench-compare": cmd_bench_compare, "summary": cmd_summary, "marathon": cmd_marathon,
            "confirm": cmd_confirm}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
