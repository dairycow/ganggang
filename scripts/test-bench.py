#!/usr/bin/env python3
"""Tests for scripts/bench.sh.

Run with ``python3 scripts/test-bench.py``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "bench.sh"

# What the script must ask cargo for, once per run.
CARGO_ARGS = "test --release bench_ -- --ignored --nocapture --test-threads=1"

# A cargo that logs its arguments and answers each call with two BENCH
# lines, one per stream, under the prefix the test harness gives a test's
# first output line. The values grow with the call count, so every run
# reports different numbers. @counter@, @arguments@ and @fail@ are filled
# in by write_stub_cargo.
STUB = """#!/usr/bin/env bash
set -euo pipefail
n=0
if [[ -f "@counter@" ]]; then
  n=$(cat "@counter@")
fi
n=$((n + 1))
echo "$n" > "@counter@"
echo "$*" >> "@arguments@"
if [[ "@fail@" == "yes" ]]; then
  echo "stub cargo failed on purpose" >&2
  exit 1
fi
echo "   Compiling ganggang v0.3.8" >&2
a=$((n * 2))
b=$((n * 10 + 5))
printf 'test agent::loop_::tests::bench::bench_a ... BENCH {"bench":"bench_a","unit":"ms","value":%d.0,"note":"stub a"}\\n' "$a"
printf 'test agent::loop_::tests::bench::bench_b ... BENCH {"bench":"bench_b","unit":"us","value":%d.0,"note":"stub b"}\\n' "$b" >&2
"""


class BenchScriptTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        scripts = self.root / "scripts"
        scripts.mkdir()
        shutil.copy(SCRIPT, scripts / "bench.sh")
        self.script = scripts / "bench.sh"
        self.stub_bin = self.root / "bin"
        self.stub_bin.mkdir()
        self.counter = self.root / "cargo_calls"
        self.arguments = self.root / "cargo_arguments"
        self.env = os.environ.copy()

    def write_stub_cargo(self, fail="no"):
        """Put the cargo stub first on the PATH the script will see."""
        stub = self.stub_bin / "cargo"
        text = STUB.replace("@counter@", str(self.counter))
        text = text.replace("@arguments@", str(self.arguments)).replace("@fail@", fail)
        stub.write_text(text, encoding="utf-8")
        stub.chmod(0o755)
        self.env["PATH"] = f"{self.stub_bin}:{self.env.get('PATH', '')}"

    def run_bench(self, *args, cwd=None):
        """Invoke bench.sh; return the completed process."""
        return subprocess.run(
            ["bash", str(self.script), *args],
            cwd=cwd or self.root,
            env=self.env,
            capture_output=True,
            text=True,
        )

    def cargo_calls(self):
        """How many times the stub cargo ran."""
        if not self.counter.exists():
            return 0
        return int(self.counter.read_text(encoding="utf-8"))

    def test_two_runs_report_medians_and_write_json(self):
        self.write_stub_cargo()
        out = self.root / "out.json"

        proc = self.run_bench("--runs", "2", "--json", "out.json")

        self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
        self.assertEqual(
            proc.stdout.splitlines(),
            ["bench_a\t3.0\t2.0\t4.0\tms", "bench_b\t20.0\t15.0\t25.0\tus"],
        )
        self.assertEqual(
            json.loads(out.read_text(encoding="utf-8")),
            {
                "runs": 2,
                "benches": {
                    "bench_a": {"unit": "ms", "median": 3.0, "min": 2.0, "max": 4.0},
                    "bench_b": {"unit": "us", "median": 20.0, "min": 15.0, "max": 25.0},
                },
            },
        )
        self.assertEqual(self.cargo_calls(), 2)
        self.assertEqual(
            self.arguments.read_text(encoding="utf-8").splitlines(),
            [CARGO_ARGS, CARGO_ARGS],
        )
        # Cargo's own chatter and the harness's lines stay out of the table.
        self.assertNotIn("Compiling", proc.stdout)
        self.assertNotIn("test agent", proc.stdout)

    def test_three_runs_by_default_with_the_middle_value_of_an_odd_count(self):
        self.write_stub_cargo()

        proc = self.run_bench()

        self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
        self.assertEqual(
            proc.stdout.splitlines(),
            ["bench_a\t4.0\t2.0\t6.0\tms", "bench_b\t25.0\t15.0\t35.0\tus"],
        )
        self.assertEqual(self.cargo_calls(), 3)
        self.assertEqual(list(self.root.glob("*.json")), [])

    def test_a_relative_json_path_is_from_the_callers_directory(self):
        self.write_stub_cargo()
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()

        # The script changes to the repository root; the path must not
        # follow it there, and a directory that is missing gets created.
        proc = self.run_bench("--runs", "1", "--json", "report/out.json", cwd=elsewhere)

        self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
        self.assertFalse((self.root / "report").exists())
        self.assertEqual(
            json.loads((elsewhere / "report" / "out.json").read_text(encoding="utf-8")),
            {
                "runs": 1,
                "benches": {
                    "bench_a": {"unit": "ms", "median": 2.0, "min": 2.0, "max": 2.0},
                    "bench_b": {"unit": "us", "median": 15.0, "min": 15.0, "max": 15.0},
                },
            },
        )

    def test_a_failing_cargo_exits_one_and_prints_its_stderr(self):
        self.write_stub_cargo(fail="yes")

        proc = self.run_bench("--runs", "3", "--json", "out.json")

        self.assertEqual(proc.returncode, 1)
        self.assertIn("stub cargo failed on purpose", proc.stderr)
        self.assertEqual(proc.stdout, "")
        # The first failed run is the last.
        self.assertEqual(self.cargo_calls(), 1)
        self.assertEqual(list(self.root.glob("*.json")), [])

    def test_bad_arguments_exit_one_before_cargo_runs(self):
        self.write_stub_cargo()
        for args in (["--runs", "0"], ["--runs", "x"], ["--runs"], ["--json"], ["--nope"]):
            with self.subTest(args=args):
                proc = self.run_bench(*args)
                self.assertEqual(proc.returncode, 1)
                self.assertIn("usage: scripts/bench.sh", proc.stderr)
                self.assertEqual(proc.stdout, "")
        self.assertEqual(self.cargo_calls(), 0)


if __name__ == "__main__":
    unittest.main()
