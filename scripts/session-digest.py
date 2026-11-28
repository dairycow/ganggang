#!/usr/bin/env python3
"""Digest gg session files into friction metrics.

Reads append-only JSONL session files under ``~/.gg/sessions/<slug>/`` (the
same layout ``gg`` writes, see ``src/agent/session/io.rs``) and reports per
session: turn counts, tool calls, tool errors, aborts, compactions, repeated
reads, bash workarounds, correction candidates, token usage, a time
breakdown, and a friction score. Corrupt or torn trailing lines are counted
and skipped, never fatal.

Stdlib only. See ``scripts/test-session-digest.py``.

The time breakdown (``time`` on each session) says where a session's
wall-clock time went. ``request_s`` and ``tool_s`` are read from the entry
timestamps, ``sleep_poll`` counts bash calls that waited, and
``prefill_s``, ``decode_s`` and ``cache_pct`` are summed from the
``timings`` a server reports (absent when none does).
"""

from __future__ import annotations

import argparse
import calendar
import json
import math
import os
import re
import sys
from datetime import datetime
from pathlib import Path

# Commands that duplicate a native tool when run through bash. Same set as
# scripts/eval.sh.
WORKAROUND_COMMANDS = {
    "sed",
    "cat",
    "head",
    "tail",
    "grep",
    "rg",
    "find",
    "ls",
    "perl",
    "python",
    "python3",
}

# Lower-cased cues that mark a user message as steering the agent.
CORRECTION_CUES = (
    "no,",
    "don't",
    "do not",
    "instead",
    "wrong",
    "actually",
    "not that",
    "revert",
    "undo",
    "missed",
    "stop ",
)

# Secret scrubbers, applied in order. Each match is replaced with [REDACTED].
# This is best-effort: free-form user text and unfamiliar token shapes still
# reach the digest and whichever model reads it. Prefer a local endpoint for
# sensitive sessions.
SECRET_PATTERNS = [
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
            re.DOTALL,
        ),
        "[REDACTED]",
    ),
    (re.compile(r"sk-[A-Za-z0-9_-]{8,}"), "[REDACTED]"),
    (re.compile(r"github_pat_[A-Za-z0-9_]{20,}"), "[REDACTED]"),
    (re.compile(r"glpat-[A-Za-z0-9_-]{16,}"), "[REDACTED]"),
    (re.compile(r"ghp_[A-Za-z0-9]{10,}"), "[REDACTED]"),
    (re.compile(r"xox[baprs]-[A-Za-z0-9-]+"), "[REDACTED]"),
    (re.compile(r"AIza[A-Za-z0-9_-]{10,}"), "[REDACTED]"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "[REDACTED]"),
    (
        re.compile(
            r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
        ),
        "[REDACTED]",
    ),
    (re.compile(r"Bearer\s+\S+"), "Bearer [REDACTED]"),
    (
        re.compile(
            r"(api[_-]?key|token|secret|password)\s*[:=]\s*['\"]?[^\s'\"]+",
            re.IGNORECASE,
        ),
        "[REDACTED]",
    ),
]

# Split a shell command into segments the same way scripts/eval.sh does.
SEGMENT_SPLIT = re.compile(r"\s*(?:&&|\|\||[;\n])\s*")

# A gap between two entries longer than this is a paused session (a resume
# hours later, or results synthesised on resume), not time the run spent
# waiting. Such gaps are left out of every figure below.
MAX_GAP_S = 3600.0

# A ``sleep N`` in a bash command, N in seconds.
SLEEP_RE = re.compile(r"(?<![\w.-])sleep\s+(\d+(?:\.\d+)?)")

# A bash call is a sleep-poll when its command sleeps at least this long,
# or when it ran at least this long whatever it ran.
SLEEP_POLL_COMMAND_S = 5.0
SLEEP_POLL_DURATION_S = 10.0

# An RFC 3339 timestamp as gg writes it: up to nine fractional digits,
# then ``Z`` or a numeric offset (a stamp without one names no instant
# and reads as absent). Parsed by hand because the precision a
# ``datetime`` accepts differs between Python versions.
RFC3339_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[Tt ](\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,9}))?"
    r"(?:[Zz]|([+-])(\d{2}):?(\d{2}))$"
)


def cwd_slug(cwd):
    """Filesystem-safe cwd slug: ``/`` to ``-`` (matches io.rs ``slug``)."""
    return str(Path(cwd).resolve()).replace("/", "-")


def resolve_session_dir(args):
    """The session directory to read from."""
    if args.sessions_dir:
        return Path(args.sessions_dir)
    return Path.home() / ".gg" / "sessions" / cwd_slug(args.cwd)


def has_entries(path):
    """True when the file has at least one non-empty line after the header."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False
    return any(line.strip() for line in lines[1:])


def session_sort_key(path):
    """Newest first: filename stamp descending, then mtime descending."""
    stem = path.stem
    stamp = stem.rsplit("-", 1)[0] if "-" in stem else stem
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = 0.0
    return (stamp, mtime)


def list_session_files(directory):
    """All ``.jsonl`` files under ``directory``, newest first."""
    if not directory.is_dir():
        return []
    files = [p for p in directory.iterdir() if p.is_file() and p.suffix == ".jsonl"]
    files.sort(key=session_sort_key, reverse=True)
    return files


def read_header_id(path):
    """The header uuid for a session file, or None when unreadable."""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            first = handle.readline()
        header = json.loads(first)
    except (OSError, ValueError):
        return None
    if isinstance(header, dict):
        return header.get("id")
    return None


def resolve_by_prefix(directory, prefix):
    """Session files whose header id or 8-hex stem id starts with ``prefix``."""
    matches = []
    if not directory.is_dir():
        return matches
    for path in list_session_files(directory):
        stem = path.stem
        stem_id = stem.rsplit("-", 1)[-1] if "-" in stem else stem
        header_id = read_header_id(path)
        if (stem_id and stem_id.startswith(prefix)) or (
            header_id and header_id.startswith(prefix)
        ):
            matches.append(path)
    return matches


def resolve_targets(session_dir, session_specs, last_n):
    """(paths, warnings) for the sessions to analyse."""
    if session_specs:
        paths = []
        warnings = []
        for spec in session_specs:
            direct = Path(spec)
            if direct.is_file() and direct.suffix == ".jsonl":
                paths.append(direct)
                continue
            matches = resolve_by_prefix(session_dir, spec)
            if not matches:
                warnings.append(f"no session matches {spec!r}")
            else:
                paths.extend(matches)
        return paths, warnings
    files = [f for f in list_session_files(session_dir) if has_entries(f)]
    return files[:last_n], []


def redact_secrets(text):
    """Scrub known secret shapes from ``text``."""
    if not isinstance(text, str) or not text:
        return text
    for pattern, replacement in SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def truncate(text, max_snippet):
    """Cap a snippet to ``max_snippet`` chars, trimming the tail cleanly."""
    text = text.strip()
    if len(text) <= max_snippet:
        return text
    return text[:max_snippet].rstrip() + "\u2026"


def redact(text, max_snippet):
    """Redact secrets then cap the snippet."""
    return truncate(redact_secrets(text), max_snippet)


def bash_is_workaround(command, cwd):
    """True when a bash command duplicates a native tool or cds to the cwd."""
    if not command:
        return False
    if cwd and ("cd " + cwd) in command:
        return True
    for segment in SEGMENT_SPLIT.split(command):
        tokens = segment.strip().split()
        while tokens and "=" in tokens[0] and not tokens[0].startswith("="):
            tokens.pop(0)
        if not tokens or tokens[0] == "cd":
            continue
        base = os.path.basename(tokens[0])
        if base in WORKAROUND_COMMANDS:
            return True
    return False


def first_line(content):
    if not isinstance(content, str):
        return ""
    return content.split("\n", 1)[0].strip()


def is_number(value):
    """True for a finite int or float from JSON (``bool`` is an int in
    Python but never a count or a duration, and the parser lets ``NaN``
    and ``Infinity`` through)."""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def number_or(value, default=0.0):
    """``value`` when it is a number from JSON, else ``default``."""
    return value if is_number(value) else default


def parse_timestamp_ns(value):
    """An entry timestamp as nanoseconds since the epoch, or None when it
    is absent or not an RFC 3339 timestamp."""
    if not isinstance(value, str):
        return None
    match = RFC3339_RE.match(value)
    if not match:
        return None
    year, month, day, hour, minute, second, frac, sign, off_h, off_m = match.groups()
    try:
        moment = datetime(
            int(year), int(month), int(day), int(hour), int(minute), int(second)
        )
    except ValueError:
        return None
    seconds = calendar.timegm(moment.timetuple())
    if sign:
        offset = int(off_h) * 3600 + int(off_m) * 60
        seconds -= offset if sign == "+" else -offset
    return seconds * 10**9 + int((frac or "").ljust(9, "0")[:9])


def counted_gap_s(start_ns, end_ns):
    """Seconds from one entry timestamp to the next, when both are known
    and the gap is a wait rather than a paused session; 0 otherwise."""
    if start_ns is None or end_ns is None:
        return 0.0
    seconds = (end_ns - start_ns) / 1e9
    return seconds if 0.0 <= seconds <= MAX_GAP_S else 0.0


def longest_sleep(command):
    """The longest ``sleep N`` in a shell command, in seconds, or None."""
    if not isinstance(command, str):
        return None
    return max((float(n) for n in SLEEP_RE.findall(command)), default=None)


class TimeBreakdown:
    """Where one session's time went (or several: see ``merge``).

    ``request_s`` is the waiting before each assistant entry, measured from
    the user, tool_result or compaction entry before it. ``tool_s`` is each
    tool batch's span, from its assistant entry to its last result.
    ``sleep_poll`` counts bash calls that slept for the server or simply
    ran long. The prefill and decode figures are the server's own, from the
    ``timings`` it reports on assistant entries.
    """

    def __init__(self):
        self.request_s = 0.0
        self.tool_s = 0.0
        self.sleep_poll_count = 0
        self.sleep_poll_seconds = 0.0
        self.prefill_ms = 0.0
        self.decode_ms = 0.0
        self.cache_n = 0
        self.prompt_n = 0
        # Whether any entry had a readable timestamp, and whether any
        # assistant entry carried ``timings``.
        self.has_clock = False
        self.has_timings = False

    def add_request(self, from_ns, to_ns):
        self.request_s += counted_gap_s(from_ns, to_ns)

    def add_tool_batch(self, asked_ns, last_result_ns):
        self.tool_s += counted_gap_s(asked_ns, last_result_ns)

    def add_timings(self, timings):
        """Fold one assistant entry's ``timings`` object in."""
        self.has_timings = True
        self.prefill_ms += number_or(timings.get("prompt_ms"))
        self.decode_ms += number_or(timings.get("predicted_ms"))
        self.cache_n += int(number_or(timings.get("cache_n")))
        self.prompt_n += int(number_or(timings.get("prompt_n")))

    def add_tool_result(self, call, message, at_ns):
        """Account for one tool result. A bash call whose command sleeps
        for the server, or which ran long whatever it ran, is a
        sleep-poll. Its time is ``duration_ms`` when the session recorded
        one, else the gap from the assistant entry that asked for it."""
        if not call or call.get("name") != "bash":
            return
        duration_ms = message.get("duration_ms")
        if is_number(duration_ms):
            duration_s = max(0.0, duration_ms / 1000.0)
        else:
            duration_s = counted_gap_s(call.get("asked_at_ns"), at_ns)
        command = call.get("args", {}).get("command")
        sleeps = longest_sleep(command)
        if (
            sleeps is not None and sleeps >= SLEEP_POLL_COMMAND_S
        ) or duration_s >= SLEEP_POLL_DURATION_S:
            self.sleep_poll_count += 1
            self.sleep_poll_seconds += duration_s

    def merge(self, other):
        """Add ``other``'s time to this one."""
        self.request_s += other.request_s
        self.tool_s += other.tool_s
        self.sleep_poll_count += other.sleep_poll_count
        self.sleep_poll_seconds += other.sleep_poll_seconds
        self.prefill_ms += other.prefill_ms
        self.decode_ms += other.decode_ms
        self.cache_n += other.cache_n
        self.prompt_n += other.prompt_n
        self.has_clock = self.has_clock or other.has_clock
        self.has_timings = self.has_timings or other.has_timings

    def prefill_s(self):
        return self.prefill_ms / 1000.0

    def decode_s(self):
        return self.decode_ms / 1000.0

    def cache_pct(self):
        """The cached share, in percent, of the prompt the server
        processed: 0 when it reports no prompt tokens."""
        prompted = self.cache_n + self.prompt_n
        return 100.0 * self.cache_n / prompted if prompted else 0.0

    def server_time(self):
        """The server's own figures as JSON data: ``prefill_s``,
        ``decode_s`` and ``cache_pct``. Empty when no assistant entry
        reported ``timings``."""
        if not self.has_timings:
            return {}
        return {
            "prefill_s": round(self.prefill_s(), 3),
            "decode_s": round(self.decode_s(), 3),
            "cache_pct": round(self.cache_pct(), 1),
        }

    def as_dict(self):
        """The breakdown as JSON data, for one session."""
        out = {
            "request_s": round(self.request_s, 3),
            "tool_s": round(self.tool_s, 3),
            "sleep_poll": {
                "count": self.sleep_poll_count,
                "seconds": round(self.sleep_poll_seconds, 3),
            },
        }
        out.update(self.server_time())
        return out

    def as_aggregate(self):
        """The same totals for the aggregate block, which names them as
        totals (``cache_pct`` is a share, so it keeps its name)."""
        out = {
            "total_request_s": round(self.request_s, 3),
            "total_tool_s": round(self.tool_s, 3),
            "total_sleep_poll": {
                "count": self.sleep_poll_count,
                "seconds": round(self.sleep_poll_seconds, 3),
            },
        }
        server = self.server_time()
        if server:
            out["total_prefill_s"] = server["prefill_s"]
            out["total_decode_s"] = server["decode_s"]
            out["cache_pct"] = server["cache_pct"]
        return out


def parse_session(path, max_snippet):
    """Metrics for one session file, or None when it cannot be read.

    The ``time`` value is a ``TimeBreakdown``, not JSON data: ``as_json``
    renders a session for output.
    """
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None

    session_id = None
    timestamp = None
    model = None
    cwd = None
    skipped_lines = 0
    entry_count = 0
    user_turns = 0
    assistant_turns = 0
    tool_calls_total = 0
    tool_calls_by_name = {}
    tool_errors_total = 0
    tool_error_groups = {}
    abort_user = 0
    abort_tool = 0
    compactions = 0
    read_counts = {}
    bash_workarounds = 0
    correction_candidates = []
    peak_prompt = 0
    sum_prompt = 0
    sum_completion = 0
    seen_assistant = False
    # call id -> the call's name, its arguments, and when it was asked.
    tool_call_by_id = {}
    time = TimeBreakdown()
    # The previous entry: its timestamp, and whether a request's wait can
    # be measured from it (a user message, a tool result or a compaction).
    prev_ns = None
    prev_is_anchor = False
    # The tool batch being answered: when its assistant entry was written,
    # and when its latest result was.
    batch_asked_ns = None
    batch_last_result_ns = None

    for index, line in enumerate(raw.splitlines()):
        if index == 0:
            if not line.strip():
                skipped_lines += 1
                continue
            try:
                header = json.loads(line)
            except ValueError:
                skipped_lines += 1
                continue
            if not isinstance(header, dict) or header.get("type") != "session":
                skipped_lines += 1
                continue
            session_id = header.get("id")
            timestamp = header.get("timestamp")
            model = header.get("model")
            cwd = header.get("cwd")
            continue

        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            skipped_lines += 1
            continue
        if not isinstance(entry, dict):
            skipped_lines += 1
            continue

        entry_count += 1
        entry_type = entry.get("type")
        at_ns = parse_timestamp_ns(entry.get("timestamp"))
        time.has_clock = time.has_clock or at_ns is not None

        if entry_type == "compaction":
            compactions += 1
            time.add_tool_batch(batch_asked_ns, batch_last_result_ns)
            batch_asked_ns, batch_last_result_ns = None, None
            prev_ns, prev_is_anchor = at_ns, True
            continue

        if entry_type != "message":
            continue

        message = entry.get("message")
        if not isinstance(message, dict):
            continue

        role = message.get("role")
        content = message.get("content")

        if role != "tool_result":
            # A batch ends at the first entry after its results.
            time.add_tool_batch(batch_asked_ns, batch_last_result_ns)
            batch_asked_ns, batch_last_result_ns = None, None
        if role == "assistant":
            time.add_request(prev_ns if prev_is_anchor else None, at_ns)
        prev_ns, prev_is_anchor = at_ns, role in ("user", "tool_result")
        if role == "user":
            user_turns += 1
            if content == "[aborted by user]":
                abort_user += 1
                continue
            if (
                isinstance(content, str)
                and seen_assistant
                and not content.startswith("[continue exactly where you stopped")
            ):
                lowered = content.lower()
                if any(cue in lowered for cue in CORRECTION_CUES):
                    correction_candidates.append(redact(content, max_snippet))
        elif role == "assistant":
            assistant_turns += 1
            seen_assistant = True
            for call in message.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                tool_calls_total += 1
                name = call.get("name") or "unknown"
                tool_calls_by_name[name] = tool_calls_by_name.get(name, 0) + 1
                call_id = call.get("id")
                args = call.get("args")
                if call_id:
                    tool_call_by_id[call_id] = {
                        "name": name,
                        "args": args if isinstance(args, dict) else {},
                        "asked_at_ns": at_ns,
                    }
                if name in ("read", "grep") and isinstance(args, dict):
                    target = args.get("path")
                    if target:
                        read_counts[target] = read_counts.get(target, 0) + 1
                if name == "bash" and isinstance(args, dict):
                    if bash_is_workaround(args.get("command") or "", cwd):
                        bash_workarounds += 1
            if message.get("tool_calls") and at_ns is not None:
                batch_asked_ns = at_ns
            timings = message.get("timings")
            if isinstance(timings, dict):
                time.add_timings(timings)
            usage = message.get("usage")
            if isinstance(usage, dict):
                prompt = usage.get("prompt_tokens") or 0
                completion = usage.get("completion_tokens") or 0
                peak_prompt = max(peak_prompt, prompt)
                sum_prompt += prompt
                sum_completion += completion
        elif role == "tool_result":
            call = tool_call_by_id.get(message.get("tool_call_id"))
            time.add_tool_result(call, message, at_ns)
            if batch_asked_ns is not None and at_ns is not None:
                batch_last_result_ns = at_ns
            if message.get("is_error"):
                tool_errors_total += 1
                if isinstance(content, str) and content.strip() == "aborted before execution":
                    abort_tool += 1
                tool_name = (call or {}).get("name")
                if tool_name is None:
                    tool_name = "unknown"
                line_preview = redact(first_line(content), max_snippet)
                key = (tool_name, line_preview)
                tool_error_groups[key] = tool_error_groups.get(key, 0) + 1

    repeated_reads = {k: v for k, v in read_counts.items() if v >= 2}
    error_groups = [
        {"tool": tool, "first_line": line, "count": count}
        for (tool, line), count in sorted(
            tool_error_groups.items(), key=lambda item: (-item[1], item[0][0], item[0][1])
        )
    ]
    aborts = abort_user + abort_tool
    friction = (
        aborts * 5
        + tool_errors_total * 2
        + bash_workarounds * 2
        + len(correction_candidates) * 3
        + compactions * 2
        + sum(count - 1 for count in repeated_reads.values())
    )

    return {
        "session_id": session_id,
        "path": str(path),
        "timestamp": timestamp,
        "model": model,
        "cwd": cwd,
        "entry_count": entry_count,
        "skipped_lines": skipped_lines,
        "user_turns": user_turns,
        "assistant_turns": assistant_turns,
        "tool_calls": {"total": tool_calls_total, "by_name": tool_calls_by_name},
        "tool_errors": {
            "total": tool_errors_total,
            "by_tool_and_first_line": error_groups,
        },
        "aborts": aborts,
        "compactions": compactions,
        "repeated_reads": repeated_reads,
        "bash_workarounds": bash_workarounds,
        "correction_candidates": correction_candidates,
        "tokens": {
            "peak_prompt": peak_prompt,
            "sum_prompt": sum_prompt,
            "sum_completion": sum_completion,
        },
        "time": time,
        "friction_score": friction,
    }


def as_json(session):
    """A session's metrics as JSON data, its time breakdown rendered."""
    return {**session, "time": session["time"].as_dict()}


def build_aggregate(sessions):
    """Totals across the analysed sessions."""
    time = TimeBreakdown()
    for session in sessions:
        time.merge(session["time"])
    aggregate = {
        "sessions": len(sessions),
        "total_friction": sum(s["friction_score"] for s in sessions),
        "total_user_turns": sum(s["user_turns"] for s in sessions),
        "total_assistant_turns": sum(s["assistant_turns"] for s in sessions),
        "total_tool_calls": sum(s["tool_calls"]["total"] for s in sessions),
        "total_tool_errors": sum(s["tool_errors"]["total"] for s in sessions),
        "total_aborts": sum(s["aborts"] for s in sessions),
        "total_compactions": sum(s["compactions"] for s in sessions),
        "total_bash_workarounds": sum(s["bash_workarounds"] for s in sessions),
        "total_correction_candidates": sum(
            len(s["correction_candidates"]) for s in sessions
        ),
        "sum_prompt": sum(s["tokens"]["sum_prompt"] for s in sessions),
        "sum_completion": sum(s["tokens"]["sum_completion"] for s in sessions),
        "peak_prompt": max((s["tokens"]["peak_prompt"] for s in sessions), default=0),
    }
    aggregate.update(time.as_aggregate())
    return aggregate


def session_label(session):
    """A short human label for a session row."""
    session_id = session.get("session_id") or "unknown"
    return session_id[:8]


def format_seconds(seconds):
    """One decimal, without a trailing ``.0``: ``45.6``, ``310``."""
    text = f"{seconds:.1f}"
    return text[:-2] if text.endswith(".0") else text


def format_time(time):
    """The figures of one session's ``Time`` bullet."""
    parts = []
    if time.has_clock:
        parts = [
            f"request {time.request_s:.1f}s",
            f"tools {time.tool_s:.1f}s",
        ]
    if time.sleep_poll_count:
        parts.append(
            "sleep-poll {} calls {}s".format(
                time.sleep_poll_count, format_seconds(time.sleep_poll_seconds)
            )
        )
    if time.has_timings:
        parts.append(f"prefill {time.prefill_s():.1f}s")
        parts.append(f"decode {time.decode_s():.1f}s")
        parts.append(f"cache {time.cache_pct():.1f}%")
    return ", ".join(parts)


def render_markdown(sessions, aggregate):
    """A concise Markdown report, sessions ordered by friction descending."""
    lines = []
    lines.append("# gg session digest")
    lines.append("")
    lines.append(f"Sessions analysed: {aggregate['sessions']}")
    lines.append(f"Total friction: {aggregate['total_friction']}")
    lines.append("")
    lines.append(
        "| Session | Friction | User/Asst | Tool calls | Errors | "
        "Aborts | Compactions | Workarounds | Corrections | Peak prompt |"
    )
    lines.append("|---|---|---|---|---|---|---|---|---|---|")
    for session in sessions:
        tokens = session["tokens"]
        lines.append(
            "| {label} | {friction} | {user}/{asst} | {calls} | {errors} | "
            "{aborts} | {compactions} | {workarounds} | {corrections} | {peak} |".format(
                label=session_label(session),
                friction=session["friction_score"],
                user=session["user_turns"],
                asst=session["assistant_turns"],
                calls=session["tool_calls"]["total"],
                errors=session["tool_errors"]["total"],
                aborts=session["aborts"],
                compactions=session["compactions"],
                workarounds=session["bash_workarounds"],
                corrections=len(session["correction_candidates"]),
                peak=tokens["peak_prompt"],
            )
        )
    lines.append("")
    for session in sessions:
        lines.append(f"## {session_label(session)}")
        lines.append("")
        lines.append(f"- Friction score: {session['friction_score']}")
        lines.append(
            "- Turns: {} user, {} assistant, {} entries".format(
                session["user_turns"], session["assistant_turns"], session["entry_count"]
            )
        )
        by_name = session["tool_calls"]["by_name"]
        if by_name:
            detail = ", ".join(f"{name} x{count}" for name, count in sorted(by_name.items()))
            lines.append(f"- Tool calls: {session['tool_calls']['total']} ({detail})")
        groups = session["tool_errors"]["by_tool_and_first_line"]
        if groups:
            lines.append(f"- Tool errors: {session['tool_errors']['total']}")
            for group in groups[:5]:
                lines.append(
                    f"  - `{group['tool']}` (x{group['count']}): {group['first_line']}"
                )
            if len(groups) > 5:
                lines.append(f"  - (+{len(groups) - 5} more error groups)")
        if session["aborts"]:
            lines.append(f"- Aborts: {session['aborts']}")
        if session["compactions"]:
            lines.append(f"- Compactions: {session['compactions']}")
        if session["repeated_reads"]:
            detail = ", ".join(
                f"{path} x{count}" for path, count in sorted(session["repeated_reads"].items())
            )
            lines.append(f"- Repeated reads: {detail}")
        if session["bash_workarounds"]:
            lines.append(f"- Bash workarounds: {session['bash_workarounds']}")
        for candidate in session["correction_candidates"]:
            lines.append(f"- Correction: {candidate}")
        tokens = session["tokens"]
        lines.append(
            "- Tokens: peak prompt {}, sum prompt {}, sum completion {}".format(
                tokens["peak_prompt"], tokens["sum_prompt"], tokens["sum_completion"]
            )
        )
        time = session["time"]
        if time.has_clock or time.has_timings:
            lines.append(f"- Time: {format_time(time)}")
        if session["skipped_lines"]:
            lines.append(f"- Skipped lines: {session['skipped_lines']}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Digest gg session files into friction metrics."
    )
    parser.add_argument(
        "--cwd",
        default=".",
        help="Working directory whose sessions to read (default: current dir).",
    )
    parser.add_argument(
        "--sessions-dir",
        help="Override the session directory directly.",
    )
    parser.add_argument(
        "--last",
        type=int,
        default=5,
        help="Newest N non-empty sessions to analyse (default: 5).",
    )
    parser.add_argument(
        "--session",
        action="append",
        default=[],
        help="Analyse a specific .jsonl path or id/8-hex prefix (repeatable).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON.",
    )
    parser.add_argument(
        "--max-snippet",
        type=int,
        default=160,
        help="Cap user and error snippets to this many characters (default: 160).",
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    session_dir = resolve_session_dir(args)
    dir_exists = session_dir.is_dir()
    paths, warnings = resolve_targets(session_dir, args.session, args.last)
    for warning in warnings:
        print(f"session-digest: {warning}", file=sys.stderr)

    sessions = []
    for path in paths:
        metrics = parse_session(path, args.max_snippet)
        if metrics is not None:
            sessions.append(metrics)
    sessions.sort(
        key=lambda s: (s["friction_score"], s["timestamp"] or ""), reverse=True
    )
    aggregate = build_aggregate(sessions)

    if args.json:
        report = {"sessions": [as_json(s) for s in sessions], "aggregate": aggregate}
        print(json.dumps(report, indent=2))
    elif not sessions and not dir_exists:
        print(f"No session directory at {session_dir}.")
    elif not sessions:
        print(f"No sessions found under {session_dir}.")
    else:
        sys.stdout.write(render_markdown(sessions, aggregate))
    return 0


if __name__ == "__main__":
    sys.exit(main())
