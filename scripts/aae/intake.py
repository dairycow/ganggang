#!/usr/bin/env python3
"""Intake checks for one experiment in scripts/aae-loop.sh. Stdlib only.

The editor leaves its change uncommitted in the worktree. Before anything is
committed or measured, this module checks the diff against the last kept
commit:

- protected paths are untouched (the benchmark, the build files, the loop);
- no test or assertion line was removed;
- no ``unwrap()``/``expect()`` was added outside test code;
- no file is pushed past 400 non-test lines (past 300 is a warning, as AGENTS.md
  asks for about 300);
- the hypothesis file names the hypothesis, class, prediction, evidence and risk.

On success it prints one JSON object with the hypothesis fields. Otherwise it
prints ``FAIL: ...`` and exits 1. See scripts/test-aae-loop.py.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

PROTECTED = (
    "scripts/", "Cargo.toml", "Cargo.lock", "fixtures/", "benches/",
    ".githooks/", ".github/", ".agents/skills/aae/",
)
TEST_LINE = re.compile(r"#\[(tokio::)?test\]|#\[cfg\(test\)\]|assert(_eq|_ne)?!|debug_assert")
UNWRAP = re.compile(r"\.(unwrap|expect)\(")
TEST_PATH = re.compile(r"(^|/)(tests|benches)(/|$)|(^|/)tests\.rs$|_test\.rs$")
HEADING = re.compile(r"^\W*(hypothesis|class|prediction|evidence|risk)\W*:(.*)$", re.IGNORECASE)
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
CFG_TEST = re.compile(r"^\s*#\[cfg\(test\)\]")
CLASSES = {
    "behavioural": "behavioural", "behavioral": "behavioural", "b": "behavioural",
    "deterministic": "deterministic", "d": "deterministic",
    "design": "design", "p": "design", "cleanup": "design",
}
REQUIRED = ("hypothesis", "class", "prediction", "evidence", "risk")
MAX_LINES = 300   # AGENTS.md asks for about this many: past it, a warning
HARD_LINES = 400  # past this, rejected


def fail(message: str) -> None:
    print(f"FAIL: {message}")
    raise SystemExit(1)


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=False).stdout


def changed_paths(root: Path) -> set[str]:
    """Every added, modified, renamed or deleted path in the worktree."""
    paths: set[str] = set()
    for line in git(root, "status", "--porcelain", "--untracked-files=all").splitlines():
        path = line[3:].strip()
        if " -> " in path:
            path = path.split(" -> ")[-1]
        path = path.strip('"')
        # Python's own bytecode cache beside the supervisor's modules.
        if "__pycache__/" not in path and not path.endswith(".pyc"):
            paths.add(path)
    return paths


def added_lines_by_file(root: Path, ref: str) -> dict[str, list[tuple[int, str]]]:
    """(new line number, text) of every added line: the tracked diff plus untracked files."""
    out: dict[str, list[tuple[int, str]]] = defaultdict(list)
    current: str | None = None
    number = 0
    for line in git(root, "diff", "--unified=0", ref, "--").splitlines():
        if line.startswith("+++ "):
            name = line[4:].strip()
            current = name[2:] if name.startswith("b/") else None
        elif line.startswith("@@"):
            match = HUNK.match(line)
            number = int(match.group(1)) if match else 0
        elif line.startswith("+") and not line.startswith("+++"):
            if current is not None:
                out[current].append((number, line[1:]))
            number += 1
    for name in git(root, "ls-files", "--others", "--exclude-standard").splitlines():
        try:
            text = (root / name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        out[name] = list(enumerate(text.splitlines(), 1))
    return out


def first_test_line(lines: list[str]) -> int:
    """1-based line of the first `#[cfg(test)]`, or past the end when there is none."""
    for number, line in enumerate(lines, 1):
        if CFG_TEST.match(line):
            return number
    return len(lines) + 1


def non_test_lines(lines: list[str]) -> int:
    return min(first_test_line(lines) - 1, len(lines))


def parse_hypothesis(text: str) -> dict[str, str]:
    """The five labelled paragraphs; a label holds until a blank line."""
    fields: dict[str, str] = {}
    current: str | None = None
    for line in text.splitlines():
        match = HEADING.match(line.strip())
        if match:
            current = match.group(1).lower()
            fields[current] = match.group(2).strip()
        elif current and line.strip() and not line.lstrip().startswith(("#", "- ", "* ")):
            fields[current] = f"{fields[current]} {line.strip()}".strip()
        elif current and not line.strip():
            current = None
    return fields


def slugify(title: str, limit: int = 48) -> str:
    """Lower-case words joined by dashes, cut at a word boundary to fit ``limit``."""
    words = re.sub(r"[^a-z0-9 ]+", " ", title.lower()).split()
    out = ""
    for word in words:
        candidate = f"{out}-{word}" if out else word
        if len(candidate) > limit:
            break
        out = candidate
    return out


def run(root: Path, ref: str, hypothesis: Path) -> dict:
    changed = changed_paths(root)
    bad = sorted(path for path in changed if path.startswith(PROTECTED))
    if bad:
        fail(f"protected path(s) touched: {', '.join(bad)}")
    source_changed = [path for path in changed if path != hypothesis.name]
    if not source_changed:
        fail("no source change")

    removed = [
        line[1:].strip()
        for line in git(root, "diff", "--unified=0", ref, "--", "*.rs").splitlines()
        if line.startswith("-") and not line.startswith("---") and TEST_LINE.search(line)
    ]
    if removed:
        fail(f"removed test or assertion lines: {' | '.join(part[:60] for part in removed[:2])}")

    offenders: list[str] = []
    for name, lines in added_lines_by_file(root, ref).items():
        if not name.endswith(".rs") or TEST_PATH.search(name):
            continue
        start = first_test_line((root / name).read_text(encoding="utf-8", errors="replace").splitlines()) if (root / name).is_file() else 10**9
        for number, text in lines:
            if number < start and UNWRAP.search(text) and not text.strip().startswith("//"):
                offenders.append(f"{name}:{number}")
    if offenders:
        fail(f"unwrap()/expect() outside tests at {', '.join(offenders[:4])}")

    warnings: list[str] = []
    for name in sorted(path for path in source_changed if path.endswith(".rs") and not TEST_PATH.search(path)):
        now = non_test_lines((root / name).read_text(encoding="utf-8", errors="replace").splitlines()) if (root / name).is_file() else 0
        shown = subprocess.run(["git", "-C", str(root), "show", f"{ref}:{name}"], capture_output=True, text=True, check=False).stdout
        before = non_test_lines(shown.splitlines()) if shown else 0
        if now > HARD_LINES and before <= HARD_LINES:
            fail(f"{name} is pushed to {now} non-test lines (AGENTS.md asks for about 300)")
        if now > MAX_LINES and now > before:
            warnings.append(f"{name} grew to {now} non-test lines (was {before})")

    try:
        text = hypothesis.read_text(encoding="utf-8", errors="replace")
    except OSError:
        fail(f"no hypothesis file at {hypothesis}")
    fields = parse_hypothesis(text)
    missing = [key for key in REQUIRED if not fields.get(key)]
    if missing:
        fail(f"hypothesis file is missing: {', '.join(missing)}")
    word = re.split(r"[\s:.,]+", fields["class"].strip().lower())[0] if fields["class"].strip() else ""
    title = re.split(r"(?<=[.!?])\s|\n", fields["hypothesis"].strip(), maxsplit=1)[0][:96]
    slug = slugify(title)
    return {
        "class": CLASSES.get(word, "behavioural"),
        "title": title,
        "slug": slug or "experiment",
        "hypothesis": " ".join(fields["hypothesis"].split()),
        "prediction": " ".join(fields["prediction"].split()),
        "evidence": " ".join(fields["evidence"].split()),
        "risk": " ".join(fields["risk"].split()),
        "warnings": warnings,
        "files": sorted(source_changed),
    }


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", required=True, type=Path, help="The worktree")
    parser.add_argument("--ref", required=True, help="The commit the diff is taken against")
    parser.add_argument("--hypothesis", required=True, type=Path, help="The editor's hypothesis file")
    parser.add_argument("--meta", type=Path, help="Also merge the fields into this experiment record")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    info = run(args.root, args.ref, args.hypothesis)
    if args.meta:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import state  # noqa: E402

        state.upsert(args.meta, info)
    print(json.dumps(info, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
