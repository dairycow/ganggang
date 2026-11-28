#!/usr/bin/env python3
"""Tests for scripts/session-digest.py.

Run with ``python3 scripts/test-session-digest.py``.
"""

from __future__ import annotations

import contextlib
import calendar
import importlib
import io
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
session_digest = importlib.import_module("session-digest")


def run_main(args):
    """Run main(args), capturing stdout and returning (exit_code, text)."""
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = session_digest.main(args)
    return code, buffer.getvalue()


def write_session(directory, stamp, session_id, entries, raw_tail=None):
    """Write a session file and return its path."""
    header = {
        "type": "session",
        "id": session_id,
        "timestamp": f"2026-11-25T{stamp[8:]}:00Z" if len(stamp) == 15 else stamp,
        "model": "test-model",
        "cwd": "/home/hf/Projects/ganggang",
    }
    lines = [json.dumps(header)]
    lines.extend(json.dumps(entry) for entry in entries)
    if raw_tail is not None:
        lines.append(raw_tail)
    path = directory / f"{stamp}-abcdef01.jsonl"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def simple_session(directory, stamp, session_id):
    """A minimal session with no friction."""
    entries = [
        {"type": "message", "id": "u1", "message": {"role": "user", "content": "hi"}},
        {"type": "message", "id": "a1", "message": {"role": "assistant", "content": "hello"}},
    ]
    return write_session(directory, stamp, session_id, entries)


class SessionDigestTest(unittest.TestCase):
    def test_full_synthetic_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            cwd = "/home/hf/Projects/ganggang"
            entries = [
                {"type": "message", "id": "e1", "message": {"role": "user", "content": "read the file"}},
                {
                    "type": "message",
                    "id": "e2",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {"id": "call_1", "name": "read", "args": {"path": "/a"}},
                            {"id": "call_2", "name": "read", "args": {"path": "/a"}},
                            {"id": "call_3", "name": "bash", "args": {"command": "cat /a"}},
                        ],
                        "usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110},
                    },
                },
                {"type": "message", "id": "e3", "message": {"role": "tool_result", "tool_call_id": "call_1", "content": "No such file", "is_error": True}},
                {"type": "message", "id": "e4", "message": {"role": "tool_result", "tool_call_id": "call_2", "content": "file contents", "is_error": False}},
                {"type": "message", "id": "e5", "message": {"role": "tool_result", "tool_call_id": "call_3", "content": "output", "is_error": False}},
                {"type": "message", "id": "e6", "message": {"role": "assistant", "content": "done", "usage": {"prompt_tokens": 200, "completion_tokens": 20, "total_tokens": 220}}},
                {"type": "message", "id": "e7", "message": {"role": "user", "content": "[aborted by user]"}},
                {"type": "message", "id": "e8", "message": {"role": "assistant", "content": None, "tool_calls": [{"id": "call_4", "name": "bash", "args": {"command": "cargo test"}}]}},
                {"type": "message", "id": "e9", "message": {"role": "tool_result", "tool_call_id": "call_4", "content": "aborted before execution", "is_error": True}},
                {"type": "message", "id": "e10", "message": {"role": "user", "content": "no, that's wrong, actually use the other file"}},
                {"type": "compaction", "id": "e11", "first_kept_id": "e6", "summary": "summary"},
            ]
            path = write_session(tmp, "20261125-120000", "aaaaaaaa-bbbb-cccc-dddd-eeeeffff0000", entries)
            code, out = run_main(["--sessions-dir", str(tmp), "--json"])
            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertEqual(len(payload["sessions"]), 1)
            session = payload["sessions"][0]
            self.assertEqual(session["session_id"], "aaaaaaaa-bbbb-cccc-dddd-eeeeffff0000")
            self.assertEqual(session["model"], "test-model")
            self.assertEqual(session["cwd"], cwd)
            self.assertEqual(session["entry_count"], 11)
            self.assertEqual(session["skipped_lines"], 0)
            self.assertEqual(session["user_turns"], 3)
            self.assertEqual(session["assistant_turns"], 3)
            self.assertEqual(session["tool_calls"]["total"], 4)
            self.assertEqual(session["tool_calls"]["by_name"], {"read": 2, "bash": 2})
            self.assertEqual(session["tool_errors"]["total"], 2)
            groups = {(g["tool"], g["first_line"]): g["count"] for g in session["tool_errors"]["by_tool_and_first_line"]}
            self.assertEqual(groups, {("read", "No such file"): 1, ("bash", "aborted before execution"): 1})
            self.assertEqual(session["aborts"], 2)
            self.assertEqual(session["compactions"], 1)
            self.assertEqual(session["repeated_reads"], {"/a": 2})
            self.assertEqual(session["bash_workarounds"], 1)
            self.assertEqual(len(session["correction_candidates"]), 1)
            self.assertEqual(session["correction_candidates"][0], "no, that's wrong, actually use the other file")
            self.assertEqual(session["tokens"], {"peak_prompt": 200, "sum_prompt": 300, "sum_completion": 30})
            self.assertEqual(session["friction_score"], 22)
            # aggregate
            self.assertEqual(payload["aggregate"]["sessions"], 1)
            self.assertEqual(payload["aggregate"]["total_friction"], 22)
            self.assertEqual(payload["aggregate"]["total_tool_errors"], 2)
            self.assertEqual(payload["aggregate"]["total_aborts"], 2)
            self.assertEqual(payload["aggregate"]["sum_prompt"], 300)
            self.assertEqual(payload["aggregate"]["sum_completion"], 30)
            self.assertEqual(payload["aggregate"]["peak_prompt"], 200)

    def test_corrupt_trailing_line_tolerance(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            entries = [
                {"type": "message", "id": "e1", "message": {"role": "user", "content": "hi"}},
                {"type": "message", "id": "e2", "message": {"role": "assistant", "content": "hello"}},
            ]
            torn = '{"type": "message", "id": "e3", "message": {"role": "user", "content": "trunc'
            path = write_session(tmp, "20261125-120000", "bbbbbbbb-0000-1111-2222-333344445555", entries, raw_tail=torn)
            code, out = run_main(["--sessions-dir", str(tmp), "--json"])
            self.assertEqual(code, 0)
            payload = json.loads(out)
            session = payload["sessions"][0]
            self.assertEqual(session["skipped_lines"], 1)
            self.assertEqual(session["entry_count"], 2)
            self.assertEqual(session["user_turns"], 1)
            self.assertEqual(session["assistant_turns"], 1)

    def test_secret_redaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            entries = [
                {"type": "message", "id": "e1", "message": {"role": "assistant", "content": "ok", "tool_calls": [{"id": "c1", "name": "bash", "args": {"command": "echo hi"}}]}},
                {"type": "message", "id": "e2", "message": {"role": "tool_result", "tool_call_id": "c1", "content": "Authorization: Bearer abc123xyz failed", "is_error": True}},
                {"type": "message", "id": "e3", "message": {"role": "user", "content": "no, use sk-abc1234567890abcdef instead"}},
                {"type": "message", "id": "e4", "message": {"role": "user", "content": "no, token github_pat_abcdefghijklmnopqrstuvwx and glpat-abcdefghijklmnop and eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"}},
                {"type": "message", "id": "e5", "message": {"role": "user", "content": "no, -----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----"}},
            ]
            write_session(tmp, "20261125-120000", "cccccccc-0000-1111-2222-333344445555", entries)
            # JSON mode
            code, out = run_main(["--sessions-dir", str(tmp), "--json"])
            self.assertEqual(code, 0)
            self.assertNotIn("abc123xyz", out)
            self.assertNotIn("abc1234567890abcdef", out)
            self.assertNotIn("github_pat_abcdefghijklmnopqrstuvwx", out)
            self.assertNotIn("glpat-abcdefghijklmnop", out)
            self.assertNotIn("eyJhbGciOiJIUzI1NiJ9", out)
            self.assertNotIn("MIIEowIBAAKCAQEA", out)
            self.assertIn("[REDACTED]", out)
            # Text mode
            code, out = run_main(["--sessions-dir", str(tmp)])
            self.assertEqual(code, 0)
            self.assertNotIn("abc123xyz", out)
            self.assertNotIn("abc1234567890abcdef", out)
            self.assertNotIn("github_pat_abcdefghijklmnopqrstuvwx", out)
            self.assertNotIn("glpat-abcdefghijklmnop", out)
            self.assertNotIn("eyJhbGciOiJIUzI1NiJ9", out)
            self.assertNotIn("MIIEowIBAAKCAQEA", out)
            self.assertIn("[REDACTED]", out)

    def test_key_value_secret_redaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            entries = [
                {
                    "type": "message",
                    "id": "e1",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {"id": "c1", "name": "bash", "args": {"command": "echo hi"}},
                            {"id": "c2", "name": "bash", "args": {"command": "echo hi"}},
                        ],
                    },
                },
                {
                    "type": "message",
                    "id": "e2",
                    "message": {
                        "role": "tool_result",
                        "tool_call_id": "c1",
                        "content": "API_KEY=super_secret_12345 trailing_word",
                        "is_error": True,
                    },
                },
                {
                    "type": "message",
                    "id": "e3",
                    "message": {
                        "role": "tool_result",
                        "tool_call_id": "c2",
                        "content": "password: hunter2 next_word",
                        "is_error": True,
                    },
                },
            ]
            write_session(tmp, "20261125-120000", "dddddddd-0000-1111-2222-333344445555", entries)
            code, out = run_main(["--sessions-dir", str(tmp), "--json"])
            self.assertEqual(code, 0)
            self.assertNotIn("super_secret_12345", out)
            self.assertNotIn("hunter2", out)
            self.assertIn("[REDACTED]", out)
            self.assertIn("trailing_word", out)
            self.assertIn("next_word", out)

    def test_user_message_none_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            entries = [
                {"type": "message", "id": "e1", "message": {"role": "assistant", "content": "hello"}},
                {"type": "message", "id": "e2", "message": {"role": "user", "content": None}},
                {"type": "message", "id": "e3", "message": {"role": "assistant", "content": "ok"}},
            ]
            write_session(tmp, "20261125-120000", "eeeeeeee-0000-1111-2222-333344445555", entries)
            code, out = run_main(["--sessions-dir", str(tmp), "--json"])
            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertEqual(payload["sessions"][0]["user_turns"], 1)

    def test_markdown_tool_error_first_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            entries = [
                {
                    "type": "message",
                    "id": "e1",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [{"id": "c1", "name": "edit", "args": {"path": "/a"}}],
                    },
                },
                {
                    "type": "message",
                    "id": "e2",
                    "message": {
                        "role": "tool_result",
                        "tool_call_id": "c1",
                        "content": "edit 1 failed: old_text not found: API_KEY=super_secret_12345\nsecond line",
                        "is_error": True,
                    },
                },
            ]
            write_session(tmp, "20261125-120000", "ffffffff-0000-1111-2222-333344445555", entries)
            code, out = run_main(["--sessions-dir", str(tmp)])
            self.assertEqual(code, 0)
            self.assertIn("- Tool errors: 1", out)
            self.assertIn(
                "  - `edit` (x1): edit 1 failed: old_text not found: [REDACTED]",
                out,
            )
            self.assertNotIn("super_secret_12345", out)

    def test_last_n_ordering(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            simple_session(tmp, "20261125-100000", "11111111-0000-0000-0000-000000000001")
            simple_session(tmp, "20261125-110000", "22222222-0000-0000-0000-000000000002")
            simple_session(tmp, "20261125-120000", "33333333-0000-0000-0000-000000000003")
            code, out = run_main(["--sessions-dir", str(tmp), "--last", "2", "--json"])
            self.assertEqual(code, 0)
            payload = json.loads(out)
            ids = [s["session_id"] for s in payload["sessions"]]
            self.assertEqual(len(ids), 2)
            # Newest two, newest first (friction is 0 for all, so timestamp desc).
            self.assertEqual(ids[0], "33333333-0000-0000-0000-000000000003")
            self.assertEqual(ids[1], "22222222-0000-0000-0000-000000000002")
            self.assertNotIn("11111111-0000-0000-0000-000000000001", ids)

    def test_missing_directory(self):
        code, out = run_main(["--sessions-dir", "/nonexistent/path/xyz", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["sessions"], [])
        self.assertEqual(payload["aggregate"]["sessions"], 0)
        # Text mode
        code, out = run_main(["--sessions-dir", "/nonexistent/path/xyz"])
        self.assertEqual(code, 0)
        self.assertIn("No session directory", out)


# ------------------------------------------------------------ time fixtures

BASE = datetime(2026, 11, 26, 10, 0, 0, tzinfo=timezone.utc)


def at(seconds):
    """An entry timestamp: ``seconds`` after BASE, in gg's RFC 3339 form."""
    moment = BASE + timedelta(seconds=seconds)
    return moment.isoformat().replace("+00:00", "Z")


def user(seconds, text="go"):
    return {
        "type": "message",
        "id": "u",
        "timestamp": at(seconds),
        "message": {"role": "user", "content": text},
    }


def call(call_id, name, args=None):
    return {"id": call_id, "name": name, "args": args or {}}


def assistant(seconds, calls=(), timings=None, content=None):
    message = {"role": "assistant", "content": content, "tool_calls": list(calls)}
    if timings is not None:
        message["timings"] = timings
    return {
        "type": "message",
        "id": "a",
        "timestamp": at(seconds),
        "message": message,
    }


def tool_result(seconds, call_id, duration_ms=None, content="out"):
    message = {"role": "tool_result", "tool_call_id": call_id, "content": content}
    if duration_ms is not None:
        message["duration_ms"] = duration_ms
    return {
        "type": "message",
        "id": "t",
        "timestamp": at(seconds),
        "message": message,
    }


NO_TIME = {"request_s": 0.0, "tool_s": 0.0, "sleep_poll": {"count": 0, "seconds": 0.0}}


class TimeBreakdownTest(unittest.TestCase):
    """The per-session ``time`` block, its aggregate, and its Markdown."""

    def digest(self, entries):
        """(session, aggregate, markdown) for one session file."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            write_session(tmp, "20261126-120000", "aaaaaaaa-0000-1111-2222-333344445555", entries)
            code, out = run_main(["--sessions-dir", str(tmp), "--json"])
            self.assertEqual(code, 0)
            payload = json.loads(out)
            code, markdown = run_main(["--sessions-dir", str(tmp)])
            self.assertEqual(code, 0)
            self.assertEqual(len(payload["sessions"]), 1)
            return payload["sessions"][0], payload["aggregate"], markdown

    def test_time_sums_requests_tools_sleep_polls_and_server_timings(self):
        session, aggregate, markdown = self.digest(
            [
                user(0),
                assistant(
                    2.5,
                    [call("c1", "read", {"path": "/a"}), call("c2", "bash", {"command": "sleep 30"})],
                    timings={"prompt_ms": 1500.0, "predicted_ms": 1000.0, "cache_n": 900, "prompt_n": 100},
                ),
                tool_result(3.0, "c1", duration_ms=400),
                tool_result(33.0, "c2", duration_ms=30000),
                assistant(
                    35.0,
                    timings={"prompt_ms": 500, "predicted_ms": 500, "cache_n": 0, "prompt_n": 100},
                    content="done",
                ),
            ]
        )
        # Requests: 0 -> 2.5 and 33 -> 35. The batch: 2.5 -> its last
        # result at 33. The bash call sleeps for 30 s and is timed by
        # duration_ms. Cache: 900 of (900 + 100) processed prompt tokens.
        self.assertEqual(
            session["time"],
            {
                "request_s": 4.5,
                "tool_s": 30.5,
                "sleep_poll": {"count": 1, "seconds": 30.0},
                "prefill_s": 2.0,
                "decode_s": 1.5,
                "cache_pct": 81.8,
            },
        )
        self.assertEqual(aggregate["total_request_s"], 4.5)
        self.assertEqual(aggregate["total_tool_s"], 30.5)
        self.assertEqual(aggregate["total_sleep_poll"], {"count": 1, "seconds": 30.0})
        self.assertEqual(aggregate["total_prefill_s"], 2.0)
        self.assertEqual(aggregate["total_decode_s"], 1.5)
        self.assertEqual(aggregate["cache_pct"], 81.8)
        self.assertIn(
            "- Time: request 4.5s, tools 30.5s, sleep-poll 1 calls 30s, "
            "prefill 2.0s, decode 1.5s, cache 81.8%",
            markdown,
        )

    def test_a_gap_over_an_hour_is_a_resumed_session_not_a_wait(self):
        session, _, _ = self.digest(
            [
                user(0),
                assistant(2.0, [call("c1", "bash", {"command": "sleep 30"})]),
                tool_result(32.0, "c1"),
                # Two hours later: a resumed session, not a slow request.
                assistant(7202.0, [call("c2", "bash", {"command": "echo hi"})]),
                # Two hours after it was asked for: a repaired result.
                tool_result(14402.0, "c2"),
            ]
        )
        self.assertEqual(
            session["time"],
            {"request_s": 2.0, "tool_s": 30.0, "sleep_poll": {"count": 1, "seconds": 30.0}},
        )

    def test_sleep_poll_uses_duration_ms_and_falls_back_to_the_gap(self):
        session, _, markdown = self.digest(
            [
                user(0),
                assistant(
                    1.0,
                    [
                        call("c1", "bash", {"command": "sleep 5"}),  # by its command
                        call("c2", "bash", {"command": "sleep 1"}),  # short, and quick
                        call("c3", "bash", {"command": "echo hi"}),  # 12 s by the gap
                        call("c4", "bash", {"command": "echo hi"}),  # 10.5 s by duration_ms
                        call("c5", "bash", {"command": "echo hi"}),  # 1.5 s by duration_ms
                        call("c6", "read", {"path": "/a"}),  # slow, but not bash
                        call("c7", "bash", {"command": "usleep 500"}),  # not `sleep N`
                    ],
                ),
                tool_result(6.0, "c1"),
                tool_result(4.0, "c2"),
                tool_result(13.0, "c3"),
                tool_result(2.0, "c4", duration_ms=10500),
                tool_result(12.0, "c5", duration_ms=1500),
                tool_result(40.0, "c6"),
                tool_result(2.0, "c7"),
            ]
        )
        self.assertEqual(session["time"]["sleep_poll"], {"count": 3, "seconds": 27.5})
        self.assertIn("sleep-poll 3 calls 27.5s", markdown)

    def test_a_request_is_measured_from_a_user_tool_or_compaction_entry(self):
        session, _, _ = self.digest(
            [
                user(0),
                assistant(1.0, [call("c1", "read", {"path": "/a"})]),
                tool_result(2.0, "c1"),
                {
                    "type": "compaction",
                    "id": "c",
                    "timestamp": at(5.0),
                    "summary": "s",
                    "firstKeptId": "a",
                },
                assistant(6.5, content="summarised"),
                # Two assistant entries in a row: no request to time.
                assistant(8.0, content="again"),
            ]
        )
        # 0 -> 1, then 5 -> 6.5. The batch ran 1 -> 2.
        self.assertEqual(session["time"]["request_s"], 2.5)
        self.assertEqual(session["time"]["tool_s"], 1.0)

    def test_server_figures_need_timings_and_the_aggregate_weights_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            cached = {"prompt_ms": 1000.0, "predicted_ms": 250.0, "cache_n": 900, "prompt_n": 100}
            cold = {"prompt_ms": 3000.0, "predicted_ms": 750.0, "cache_n": 0, "prompt_n": 300}
            write_session(tmp, "20261126-120000", "aaaaaaaa-0000-1111-2222-333344445555",
                          [user(0), assistant(1.0, timings=cached, content="a")])
            write_session(tmp, "20261126-120001", "bbbbbbbb-0000-1111-2222-333344445555",
                          [user(0), assistant(1.0, timings=cold, content="b")])
            write_session(tmp, "20261126-120002", "cccccccc-0000-1111-2222-333344445555",
                          [user(0), assistant(1.0, content="c")])
            code, out = run_main(["--sessions-dir", str(tmp), "--json"])
            self.assertEqual(code, 0)
            payload = json.loads(out)
            by_id = {s["session_id"][:8]: s["time"] for s in payload["sessions"]}
            # A provider that reports no timings leaves the three keys out.
            self.assertEqual(
                set(by_id["cccccccc"]), {"request_s", "tool_s", "sleep_poll"}
            )
            # A session whose prompt was not cached: a zero share.
            self.assertEqual(by_id["bbbbbbbb"]["cache_pct"], 0.0)
            aggregate = payload["aggregate"]
            self.assertEqual(aggregate["total_prefill_s"], 4.0)
            self.assertEqual(aggregate["total_decode_s"], 1.0)
            # 900 cached of (900 + 100) + (0 + 300) processed: not the
            # mean of the two sessions' shares.
            self.assertEqual(aggregate["cache_pct"], 69.2)

    def test_timings_without_prompt_tokens_give_a_zero_cache_share(self):
        session, aggregate, _ = self.digest(
            [user(0), assistant(1.0, timings={"predicted_ms": 10.0}, content="a")]
        )
        self.assertEqual(session["time"]["prefill_s"], 0.0)
        self.assertEqual(session["time"]["decode_s"], 0.01)
        self.assertEqual(session["time"]["cache_pct"], 0.0)
        self.assertEqual(aggregate["cache_pct"], 0.0)

    def test_entries_without_timestamps_add_no_time_and_no_bullet(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            simple_session(tmp, "20261126-120000", "dddddddd-0000-1111-2222-333344445555")
            code, out = run_main(["--sessions-dir", str(tmp), "--json"])
            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertEqual(payload["sessions"][0]["time"], NO_TIME)
            self.assertEqual(payload["aggregate"]["total_request_s"], 0.0)
            self.assertEqual(payload["aggregate"]["total_sleep_poll"], {"count": 0, "seconds": 0.0})
            self.assertNotIn("total_prefill_s", payload["aggregate"])
            code, markdown = run_main(["--sessions-dir", str(tmp)])
            self.assertEqual(code, 0)
            self.assertNotIn("Time:", markdown)

    def test_timestamps_parse_to_nanoseconds(self):
        epoch = calendar.timegm((2026, 11, 26, 10, 0, 0)) * 10**9
        parse = session_digest.parse_timestamp_ns
        self.assertEqual(parse("2026-11-26T10:00:00Z"), epoch)
        # gg trims trailing zeros, so the fraction has 0 to 9 digits.
        self.assertEqual(parse("2026-11-26T10:00:00.123456789Z"), epoch + 123456789)
        self.assertEqual(parse("2026-11-26T10:00:00.12345678Z"), epoch + 123456780)
        self.assertEqual(parse("2026-11-26T10:00:00.5Z"), epoch + 500000000)
        self.assertEqual(parse("2026-11-26T21:00:00+11:00"), epoch)
        self.assertEqual(parse("2026-11-26 09:00:00-01:00"), epoch)
        for bad in (None, 17, "", "yesterday", "2026-02-30T10:00:00Z", "2026-11-26T10:00:00"):
            self.assertIsNone(parse(bad), bad)

    def test_markdown_time_bullet_leaves_out_what_is_absent(self):
        _, _, markdown = self.digest([user(0), assistant(1.3, content="done")])
        self.assertIn("- Time: request 1.3s, tools 0.0s", markdown)
        self.assertNotIn("sleep-poll", markdown)
        self.assertNotIn("prefill", markdown)

    def test_timings_without_timestamps_print_no_zero_clock_figures(self):
        """Server figures alone make the bullet; the clock figures wait for timestamps."""
        no_clock = {
            "type": "message",
            "id": "a",
            "timestamp": None,
            "message": {
                "role": "assistant",
                "content": "done",
                "timings": {"prompt_ms": 1000.0, "predicted_ms": 500.0, "cache_n": 500, "prompt_n": 500},
            },
        }
        session, _, markdown = self.digest([no_clock])
        self.assertEqual(
            session["time"],
            {
                "request_s": 0.0,
                "tool_s": 0.0,
                "sleep_poll": {"count": 0, "seconds": 0.0},
                "prefill_s": 1.0,
                "decode_s": 0.5,
                "cache_pct": 50.0,
            },
        )
        self.assertIn("- Time: prefill 1.0s, decode 0.5s, cache 50.0%", markdown)
        self.assertNotIn("request 0.0s", markdown)
        self.assertNotIn("tools 0.0s", markdown)

    def test_numbers_that_are_not_finite_read_as_absent(self):
        # Python's parser accepts NaN and Infinity; neither may reach a sum.
        self.assertFalse(session_digest.is_number(float("nan")))
        self.assertFalse(session_digest.is_number(float("inf")))
        self.assertFalse(session_digest.is_number(True))
        time = session_digest.TimeBreakdown()
        time.add_timings(json.loads('{"prompt_ms": NaN, "predicted_ms": Infinity, "cache_n": 300}'))
        self.assertEqual(
            time.as_dict(),
            {
                "request_s": 0.0,
                "tool_s": 0.0,
                "sleep_poll": {"count": 0, "seconds": 0.0},
                "prefill_s": 0.0,
                "decode_s": 0.0,
                "cache_pct": 100.0,
            },
        )
        # A duration that is not a number falls back to the gap.
        asked = {"name": "bash", "args": {"command": "echo hi"}, "asked_at_ns": 0}
        time.add_tool_result(asked, json.loads('{"duration_ms": NaN}'), 12_000_000_000)
        self.assertEqual(time.as_dict()["sleep_poll"], {"count": 1, "seconds": 12.0})


if __name__ == "__main__":
    unittest.main()
