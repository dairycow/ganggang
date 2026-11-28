#!/usr/bin/env python3
"""The AAE session report: report.md, trajectory.svg and the email body.

Reads the session directory scripts/aae-loop.sh writes (session.json,
ledger.jsonl, results.tsv, report/experiments/NNN/meta.json and the optional
confirmation, comparison and marathon files). Every input is optional: the
report is rebuilt after every experiment, so it renders whatever exists at
that moment and a missing file is never a failure.

The trajectory plots each behavioural experiment's suite model-seconds against
the original baseline. Kept behavioural experiments compound (each is measured
against the previous best), discarded ones are drawn relative to the best at
the time. Deterministic and design keeps carry no suite ratio, so they never
move the compound. Lower is better. Stdlib only; see scripts/test-aae-loop.py.
"""

from __future__ import annotations

import argparse
import html
import json
import sys
from pathlib import Path

STATUS_LABEL = {
    "keep": "keep",
    "discard": "discard",
    "inconclusive": "inconclusive",
    "gate_failed": "gate failed",
    "no_change": "no change",
    "editor_escaped": "editor moved git",
    "no_hypothesis": "no hypothesis file",
    "crash": "crash",
}


def read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def read_jsonl(path: Path) -> list[dict]:
    entries: list[dict] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return entries
    for line in lines:
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            entries.append(value)
    return entries


def read_text(path: Path, limit: int | None = None) -> str:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    return text if limit is None else text[:limit]


def fmt(value: object, digits: int = 3) -> str:
    if value is None:
        return "n/a"
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return str(value)


def load(session_dir: Path) -> dict:
    experiments = session_dir / "report" / "experiments"
    metas = []
    if experiments.is_dir():
        for meta_path in experiments.glob("*/meta.json"):
            meta = read_json(meta_path)
            if isinstance(meta, dict):
                metas.append(meta)
    metas.sort(key=lambda meta: (meta.get("exp") or 0, str(meta.get("title"))))
    return {
        "session": read_json(session_dir / "session.json") or {},
        "ledger": read_jsonl(session_dir / "ledger.jsonl"),
        "metas": metas,
        "aa": read_json(session_dir / "report" / "aa.json"),
        "confirmation": read_json(session_dir / "report" / "confirmation.json"),
        "comparison": read_json(session_dir / "report" / "comparison.json") or [],
        "marathon": read_json(session_dir / "report" / "marathon.json") or [],
        "bench": read_jsonl(session_dir / "report" / "bench.jsonl"),
        "review": read_text(session_dir / "report" / "design-review.md", 4000),
    }


def trajectory_points(metas: list[dict]) -> tuple[list[tuple[int, float, str]], float]:
    """((exp, value, status) in order, compounded ratio of the kept changes)."""
    points: list[tuple[int, float, str]] = []
    cumulative = 1.0
    for meta in metas:
        ratio = meta.get("ratio")
        if not isinstance(ratio, (int, float)):
            continue
        exp = int(meta.get("exp") or 0)
        if meta.get("status") == "keep":
            cumulative *= float(ratio)
            points.append((exp, cumulative, "keep"))
        else:
            points.append((exp, cumulative * float(ratio), str(meta.get("status"))))
    return points, cumulative


def nice_step(span: float) -> float:
    for step in (0.01, 0.02, 0.05, 0.1, 0.25, 0.5):
        if span / step <= 9:
            return step
    return 1.0


def trajectory_svg(points: list[tuple[int, float, str]], band: tuple[float, float] | None) -> str:
    """An SVG step chart of the compounded ratio; every label is escaped."""
    width, height, left, right, top, bottom = 820, 320, 56, 18, 20, 46
    values = [1.0] + [point[1] for point in points]
    max_x = max([point[0] for point in points] + [1])
    low = min(min(values) - 0.04, 0.92)
    high = max(max(values) + 0.05, 1.05)
    low, high = round(low, 3), round(high, 3)

    def x_of(x: float) -> float:
        return left + (width - left - right) * (x / max_x)

    def y_of(y: float) -> float:
        return top + (height - top - bottom) * (1 - (y - low) / (high - low))

    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" font-family="ui-monospace,Menlo,monospace" font-size="11">',
        f'<rect width="{width}" height="{height}" fill="#fff"/>',
        '<text x="56" y="13" fill="#333">suite model-seconds of the behavioural keeps against the original baseline (lower is better)</text>',
    ]
    if band:
        top_y, bottom_y = y_of(band[1]), y_of(band[0])
        out.append(
            f'<rect x="{left}" y="{top_y:.1f}" width="{width - left - right}" '
            f'height="{max(bottom_y - top_y, 1.0):.1f}" fill="#888" opacity="0.13"/>'
            f'<text x="{width - right - 4}" y="{top_y - 3:.1f}" text-anchor="end" fill="#666">inconclusive zone</text>'
        )
    step = nice_step(high - low)
    tick = low
    while tick <= high + 1e-9:
        y = y_of(tick)
        dashed = ' stroke-dasharray="4 3" stroke="#333"' if abs(tick - 1.0) < 1e-9 else ' stroke="#e2e2e2"'
        out.append(f'<line x1="{left}" y1="{y:.1f}" x2="{width - right}" y2="{y:.1f}"{dashed}/>')
        out.append(f'<text x="{left - 6}" y="{y + 4:.1f}" text-anchor="end" fill="#444">x{tick:.2f}</text>')
        tick += step
    path = [f"M {x_of(0):.1f} {y_of(1.0):.1f}"]
    previous_x, previous_y = x_of(0), y_of(1.0)
    for exp, value, status in points:
        x, y = x_of(exp), y_of(value)
        if status == "keep":
            path.append(f"L {x:.1f} {previous_y:.1f} L {x:.1f} {y:.1f}")
            previous_x, previous_y = x, y
    out.append(f'<path d="{" ".join(path)}" fill="none" stroke="#0b7285" stroke-width="2"/>')
    out.append(f'<circle cx="{x_of(0):.1f}" cy="{y_of(1.0):.1f}" r="4" fill="#0b7285"/>')
    for exp, value, status in points:
        x, y = x_of(exp), y_of(value)
        if status == "keep":
            out.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4" fill="#0b7285"/>')
        elif status in ("discard", "inconclusive"):
            colour, fill = ("#c92a2a", "none") if status == "discard" else ("#e67700", "none")
            out.append(
                f'<path d="M {x - 4:.1f} {y - 4:.1f} L {x + 4:.1f} {y + 4:.1f} '
                f'M {x - 4:.1f} {y + 4:.1f} L {x + 4:.1f} {y - 4:.1f}" '
                f'stroke="{colour}" stroke-width="2" fill="{fill}"/>'
            )
        else:
            out.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4" fill="#868e96"/>')
        out.append(
            f'<text x="{x:.1f}" y="{height - bottom + 14:.1f}" text-anchor="middle" '
            f'fill="#444">{html.escape(str(exp))}</text>'
        )
    out.append(
        f'<text x="{x_of(0):.1f}" y="{height - bottom + 14:.1f}" text-anchor="middle" fill="#444">base</text>'
    )
    out.append(f'<text x="{width - right}" y="{height - 6}" text-anchor="end" fill="#666">experiment number</text>')
    out.append("</svg>")
    return "\n".join(out) + "\n"


def task_table(detail: list[dict], limit: int = 14) -> list[str]:
    rows = [
        "| Task | Baseline turns/gen | Candidate turns/gen | Baseline M | Candidate M | Ratio |",
        "|---|---|---|---|---|---|",
    ]
    for row in sorted(detail, key=lambda item: abs((item.get("ratio") or 1.0) - 1.0), reverse=True)[:limit]:
        rows.append(
            f"| {html.escape(str(row.get('task')))} | "
            f"{fmt(row.get('base_turns'), 0)}/{fmt(row.get('base_gen_tok'), 0)} | "
            f"{fmt(row.get('cand_turns'), 0)}/{fmt(row.get('cand_gen_tok'), 0)} | "
            f"{fmt(row.get('base_M'), 2)} | {fmt(row.get('cand_M'), 2)} | "
            f"x{fmt(row.get('ratio'))} |"
        )
    return rows


def build_report(data: dict) -> str:
    session = data["session"]
    metas = data["metas"]
    points, cumulative = trajectory_points(metas)
    kept = [meta for meta in metas if meta.get("status") == "keep"]
    evaluated = [meta for meta in metas if meta.get("status") in ("keep", "discard", "inconclusive")]
    unproductive = [
        entry for entry in data["ledger"]
        if entry.get("outcome") in ("gate_failed", "no_change", "editor_escaped", "no_hypothesis", "crash")
    ]
    endpoint = session.get("endpoint") or {}
    thresholds = session.get("thresholds") or {}
    latency = endpoint.get("latency") or [None, None, None]
    confirmation = data["confirmation"] if isinstance(data["confirmation"], dict) else None
    aa = data["aa"] if isinstance(data["aa"], dict) else None

    lines = ["# AAE session: gg speed", ""]
    lines.append(
        f"**{len(kept)} kept** of {len(evaluated)} evaluated experiments"
        f"{f', {len(unproductive)} failed before measuring' if unproductive else ''}. "
        f"Behavioural keeps compound to **x{fmt(cumulative)}** suite model-seconds against "
        f"the original baseline (lower is better); deterministic and design keeps do "
        f"not move this number."
    )
    if confirmation:
        lines.append(
            f"Final confirmation, champion against the original baseline: "
            f"**{html.escape(str(confirmation.get('reason')))}**."
        )
    lines += ["", "## Setup", ""]
    lines.append(f"- Tag `{session.get('tag')}`, branch `{session.get('branch')}` in `{session.get('root')}`.")
    lines.append(f"- Baseline commit `{session.get('baseline_commit')}`, best commit `{session.get('best_commit')}`.")
    lines.append(
        f"- Benchmark model `{endpoint.get('label')}`: "
        f"{fmt(latency[0], 2)} s per request, {fmt((latency[1] or 0) * 1000, 1)} ms per generated token, "
        f"{fmt(latency[2], 2)} s per 1k prompt tokens."
    )
    lines.append(
        f"- Keep when model-seconds x{fmt(thresholds.get('max_ratio'))} or better and cheaper on "
        f"{fmt((thresholds.get('min_wins') or 0) * 100, 0)}% of tasks, pass rate not worse."
    )
    if aa:
        lines.append(
            f"- Noise band (baseline against itself): x{fmt(aa.get('ratio'))}, cheaper on "
            f"{fmt((aa.get('win_rate') or 0) * 100, 0)}% of tasks"
            f"{'; the rule would have kept the baseline itself, so treat keeps with care' if aa.get('would_keep') else ''}."
        )
    if session.get("started_at") and session.get("finished_at"):
        lines.append(f"- Ran {session.get('started_at')} to {session.get('finished_at')}.")
    lines += ["", "## Trajectory", "", "![Trajectory of suite model-seconds](trajectory.svg)", ""]
    lines += ["Filled dots are kept experiments, crosses discards, rings inconclusive ones.", ""]

    lines += ["## Experiments", "", "| Exp | Class | Status | Title | Model-s | Tasks cheaper | Patch |", "|---|---|---|---|---|---|---|"]
    for meta in metas:
        wins = (
            f"{meta.get('wins')}/{meta.get('tasks')}"
            if isinstance(meta.get("wins"), int) else ""
        )
        lines.append(
            f"| {meta.get('exp')} | {html.escape(str(meta.get('class') or ''))} | "
            f"{html.escape(STATUS_LABEL.get(meta.get('status'), str(meta.get('status'))))} | "
            f"{html.escape(str(meta.get('title') or ''))} | "
            f"{('x' + fmt(meta.get('ratio'))) if isinstance(meta.get('ratio'), (int, float)) else ''} | "
            f"{wins} | {html.escape(str(meta.get('patch') or ''))} |"
        )
    lines.append("")
    for meta in metas:
        lines += [
            f"### {meta.get('exp')}: {html.escape(str(meta.get('title') or ''))}", "",
            f"- Status: {html.escape(STATUS_LABEL.get(meta.get('status'), str(meta.get('status'))))}, "
            f"class {html.escape(str(meta.get('class') or ''))}, commit `{meta.get('commit')}`.",
            f"- **Hypothesis.** {html.escape(str(meta.get('hypothesis') or ''))}",
            f"- **Prediction.** {html.escape(str(meta.get('prediction') or ''))}",
            f"- **Evidence.** {html.escape(str(meta.get('evidence') or ''))}",
            f"- **Risk.** {html.escape(str(meta.get('risk') or ''))}",
            f"- **Measured.** {html.escape(str(meta.get('reason') or meta.get('detail') or ''))}",
            f"- **Reflection.** {html.escape(str(meta.get('reflection') or '(none)'))}",
            "",
        ]

    if data["bench"]:
        lines += ["## Benches", "", "| Exp | Bench | Before | After | Change |", "|---|---|---|---|---|"]
        for row in data["bench"]:
            before, after = row.get("before"), row.get("after")
            change = (
                f"{100.0 * (float(after) - float(before)) / float(before):+.1f}%"
                if isinstance(before, (int, float)) and isinstance(after, (int, float)) and before
                else ""
            )
            lines.append(
                f"| {row.get('exp')} | {html.escape(str(row.get('bench')))} | {fmt(before, 3)} | "
                f"{fmt(after, 3)} | {change} |"
            )
        lines.append("")
    if confirmation:
        lines += ["## Confirmation", "", html.escape(str(confirmation.get("reason"))) + ".", ""]
        lines += task_table(confirmation.get("detail") or [])
        lines.append("")
    if data["comparison"]:
        lines += ["## Comparison models", "", "Champion against the baseline, one pass each; indicative only.", "",
                  "| Model | Baseline M | Champion M | Ratio | Baseline passed | Champion passed |", "|---|---|---|---|---|---|"]
        for row in data["comparison"]:
            base, cand = row.get("base") or {}, row.get("cand") or {}
            lines.append(
                f"| {html.escape(str(row.get('label')))} | {fmt(base.get('total_m'), 2)} | "
                f"{fmt(cand.get('total_m'), 2)} | x{fmt(row.get('ratio'))} | "
                f"{fmt(base.get('passed'), 1)} | {fmt(cand.get('passed'), 1)} |"
            )
        lines.append("")
    if data["marathon"]:
        lines += ["## Marathon tasks", "", "| Task | Baseline | Champion |", "|---|---|---|"]
        for row in data["marathon"]:
            def cell(side: object) -> str:
                side = side or {}
                passed = "pass" if side.get("passed") else "fail"
                return f"{passed}, {fmt(side.get('turns'), 0)} turns, {fmt(side.get('M'), 1)} model-s"
            lines.append(
                f"| {html.escape(str(row.get('task')))} | {cell(row.get('base'))} | {cell(row.get('cand'))} |"
            )
        lines.append("")
    if data["review"]:
        lines += ["## Design review", "", "The full review is in `design-review.md`. It opens:", "",
                  "    " + data["review"].strip().splitlines()[0][:300] if data["review"].strip() else "", ""]
    lessons = [meta for meta in metas if meta.get("reflection") and meta.get("status") in ("keep", "discard", "inconclusive")]
    if lessons:
        lines += ["## Lessons", ""]
        lines += [f"- {meta.get('exp')} ({meta.get('status')}): {html.escape(str(meta.get('reflection')))}" for meta in lessons]
        lines.append("")
    lines += [
        "## Merging", "",
        "Nothing is merged or pushed. The branch holds one commit per kept experiment after the",
        "harness commits; `patches/` holds the same changes as numbered patches that apply to the",
        "baseline commit in order:", "",
        "```sh", f"git checkout {session.get('baseline_commit')} && git am patches/*.patch", "```", "",
    ]
    return "\n".join(lines) + "\n"


def build_email(data: dict) -> str:
    session = data["session"]
    _, cumulative = trajectory_points(data["metas"])
    kept = [meta for meta in data["metas"] if meta.get("status") == "keep"]
    confirmation = data["confirmation"] if isinstance(data["confirmation"], dict) else None
    lines = [
        f"gg AAE speed session {session.get('tag')}: {len(kept)} kept of "
        f"{len(data['metas'])} experiments. Behavioural keeps compound to "
        f"x{fmt(cumulative)} suite model-seconds against the baseline.",
        "",
    ]
    if confirmation:
        lines += [f"Confirmation, champion against the original baseline: {confirmation.get('reason')}.", ""]
    if kept:
        lines.append("Kept:")
        lines += [f"  - {meta.get('patch')}: {meta.get('title')} (x{fmt(meta.get('ratio'))})" for meta in kept]
        lines.append("")
    if data["comparison"]:
        lines.append("Comparison models, champion against baseline:")
        lines += [f"  - {row.get('label')}: x{fmt(row.get('ratio'))}" for row in data["comparison"]]
        lines.append("")
    lines += [
        f"Branch {session.get('branch')} in {session.get('root')}. Nothing is merged or pushed.",
        f"Report: {session.get('session_dir')}/report/report.md",
        "",
        "Harry", "",
    ]
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("session_dir", help="The session directory scripts/aae-loop.sh writes")
    parser.add_argument("--email", action="store_true", help="Print the email body instead of writing the report")
    args = parser.parse_args(argv)
    session_dir = Path(args.session_dir)
    data = load(session_dir)
    if args.email:
        sys.stdout.write(build_email(data))
        return 0
    report_dir = session_dir / "report"
    report_dir.mkdir(parents=True, exist_ok=True)
    session = data["session"]
    thresholds = session.get("thresholds") or {}
    band = None
    if thresholds.get("max_ratio") and thresholds.get("discard_ratio"):
        band = (float(thresholds["max_ratio"]), float(thresholds["discard_ratio"]))
    points, _ = trajectory_points(data["metas"])
    (report_dir / "trajectory.svg").write_text(trajectory_svg(points, band), encoding="utf-8")
    (report_dir / "report.md").write_text(build_report(data), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
