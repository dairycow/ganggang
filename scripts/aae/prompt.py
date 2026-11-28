#!/usr/bin/env python3
"""The editor prompt for one experiment of scripts/aae-loop.sh. Stdlib only.

The prompt is the AAE program (``.agents/skills/aae/reference/program.md``)
followed by the state the editor needs to choose a hypothesis: where the time
goes on the current best, the noise band, the benches, the earlier
experiments and their reflections, the open backlog, and a hypothesis the
supervisor assigns when the editor has been unproductive.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import decide  # noqa: E402
import state  # noqa: E402

EARLIER = 12


def earlier_lines(session_dir: Path) -> list[str]:
    """The measured experiments so far, newest first, with what they taught."""
    lines: list[str] = []
    metas = [
        state.load_json(path)
        for path in sorted((session_dir / "report" / "experiments").glob("*/meta.json"))
    ]
    metas = sorted((meta for meta in metas if meta.get("status")), key=lambda meta: -int(meta.get("exp") or 0))
    if not metas:
        return ["- (none yet)"]
    for meta in metas[:EARLIER]:
        line = (
            f"- {int(meta.get('exp') or 0):03d} [{meta.get('class')}] {meta.get('status')}: "
            f"{meta.get('title') or ''}"
        )
        if meta.get("reason"):
            line += f" | measured: {meta['reason']}"
        if meta.get("reflection"):
            line += f" | reflection: {meta['reflection']}"
        lines.append(line)
    return lines


def backlog_lines(path: Path) -> list[str]:
    """The open backlog items, with a count of the closed ones."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ["- (no backlog)"]
    done = [line for line in lines if line.startswith("- [x] ")]
    open_items = [line for line in lines if line.startswith("- [ ] ")]
    head = [f"{len(done)} of {len(done) + len(open_items)} backlog items closed."]
    return head + (open_items or ["- (every item is closed: derive the next hypothesis from the evidence above)"])


def bench_lines(session_dir: Path) -> list[str]:
    data = state.load_json(session_dir / "report" / "bench-baseline.json").get("benches") or {}
    lines = []
    for name, bench in sorted(data.items()):
        median, low, high = bench.get("median"), bench.get("min"), bench.get("max")
        if not median:
            continue
        line = f"- {name}: {median} {bench.get('unit', '')}"
        if low and high is not None:
            line += f" (run-to-run spread x{high / low:.2f})"
        lines.append(line)
    return lines or ["- (no bench baseline)"]


def build(args: argparse.Namespace) -> str:
    session_dir = args.session_dir
    session = state.load_json(session_dir / "session.json")
    endpoint = session.get("endpoint")
    thresholds = session.get("thresholds")
    # A hand-edited or older session file may hold something else here.
    endpoint = endpoint if isinstance(endpoint, dict) else {}
    thresholds = thresholds if isinstance(thresholds, dict) else {}
    latency = decide.parse_latency(args.latency)

    core = state.eval_records(session_dir, "best-core") or state.eval_records(session_dir, "baseline-core")
    table, numbers = decide.render_score(core, latency) if core else (
        ["(the baseline is not captured yet)"], {}
    )
    share = (lambda key: f"{numbers.get(key, 0.0):.0f}%" if numbers else "n/a")
    noise = state.load_json(session_dir / "report" / "aa.json")

    out = [args.program.read_text(encoding="utf-8").rstrip(), "", "## State", ""]
    out += [
        f"- Experiment number: {args.exp}. Write the hypothesis file to `AAE-HYPOTHESIS.md` in the repository root.",
        f"- Repository: `{args.root}` on branch `{args.branch}`; the last kept commit is `{args.best[:12]}`.",
        f"- Benchmark model: `{endpoint.get('label', '')}` `{endpoint.get('model', '')}`. Latency constants: "
        f"a = {latency[0]} s per request, b = {latency[1]} s per generated token, "
        f"c = {latency[2]} s per 1k prompt tokens.",
        f"- Keep rule: suite model-seconds x{thresholds.get('max_ratio', 0.92)} or better AND cheaper on at least "
        f"{float(thresholds.get('min_wins', 0.65)) * 100:.0f}% of tasks AND the pass rate holds on core, the "
        f"public heldout and the private heldout.",
        f"- Time left in the session: {args.remaining}. One experiment should take well under 25 minutes.",
        "",
        f"### Where the time goes on the current best (per-task medians of {numbers.get('passes', 0)} core passes)",
        "",
    ]
    out += table
    if numbers:
        out += [
            "",
            f"Suite model-seconds per pass: {numbers['total_m']:.1f}: fixed request cost {share('fixed_pct')}, "
            f"decode {share('decode_pct')}, prefill {share('prefill_pct')}. "
            f"Mean passed {numbers['mean_passed']:.2f} per pass.",
        ]
    out += ["", "### Benches on the current best (deterministic, lower is better)", ""]
    out += bench_lines(session_dir)
    if noise:
        out += [
            "",
            f"### Noise band (the baseline against itself)",
            "",
            f"Model-seconds x{noise.get('ratio', 1.0):.3f}, cheaper on "
            f"{float(noise.get('win_rate', 0.5)) * 100:.0f}% of tasks. A change inside this band is not a result.",
        ]
    out += ["", "### Earlier experiments (newest first)", ""]
    out += earlier_lines(session_dir)
    out += ["", "### Backlog", ""]
    out += backlog_lines(args.backlog)
    if args.assigned:
        out += ["", "### Assigned hypothesis", "",
                "The last editors produced nothing measurable. This iteration, implement this item:", "",
                args.assigned, ""]
    return "\n".join(out) + "\n"


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--session-dir", required=True, type=Path)
    parser.add_argument("--root", required=True)
    parser.add_argument("--branch", required=True)
    parser.add_argument("--best", required=True, help="The last kept commit")
    parser.add_argument("--exp", required=True, type=int)
    parser.add_argument("--program", required=True, type=Path)
    parser.add_argument("--backlog", required=True, type=Path)
    parser.add_argument("--remaining", default="unknown")
    parser.add_argument("--latency", default=decide.DEFAULT_PRESET)
    parser.add_argument("--assigned", default="")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    sys.stdout.write(build(args))
    return 0


if __name__ == "__main__":
    sys.exit(main())
