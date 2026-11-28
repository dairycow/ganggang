#!/usr/bin/env python3
"""Tests for scripts/aae-loop.sh and the modules under scripts/aae/.

Run with ``python3 scripts/test-aae-loop.py``. The end-to-end test drives the
supervisor through a stub editor, a stub eval, a stub bench, a stub cargo and
a stub gate, so one keep and one discard take seconds instead of an hour.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
LOOP = SCRIPTS / "aae-loop.sh"
AAE = SCRIPTS / "aae"
LATENCY = "1,0.01,0.001"
LOOSE = ("--max-ratio", "1.03", "--min-wins", "0", "--discard-ratio", "1.03", "--discard-floor", "1.03")
PASS_ONLY = ("--max-ratio", "0", "--min-wins", "0", "--discard-ratio", "99", "--discard-floor", "99")


def module(name: str, *args: object) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["python3", str(AAE / f"{name}.py"), *(str(arg) for arg in args)],
        capture_output=True, text=True, check=False,
    )


def loop(*args: object, env: dict | None = None, cwd: Path | None = None) -> subprocess.CompletedProcess:
    full = dict(os.environ)
    full.update(env or {})
    return subprocess.run(
        ["bash", str(LOOP), *(str(arg) for arg in args)], capture_output=True, text=True, env=full, cwd=cwd
    )


def record(turns=(4, 6, 10), fails=(), gen=(100, 200, 400), prompt=(1000, 2000, 3000), names=("T1", "T2", "T3")):
    """One eval pass: per-task counts plus the pass record's totals."""
    results = [
        {"task": name, "pass": name not in fails, "turns": t, "gen_tok": g, "sum_prompt": p}
        for name, t, g, p in zip(names, turns, gen, prompt)
    ]
    return {
        "passed": sum(1 for r in results if r["pass"]), "total": len(results), "results": results,
        "total_sum_prompt": sum(prompt), "total_gen_tok": sum(gen),
    }


def write_records(path: Path, records: list[dict]) -> str:
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return str(path)


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True).stdout


class DecideTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def decide(self, base: list[dict], cand: list[dict], *extra: str) -> dict:
        proc = module("decide", "decide", "--latency", LATENCY, *extra,
                      "--base", write_records(self.tmp / "b.jsonl", base),
                      "--cand", write_records(self.tmp / "c.jsonl", cand))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_score_table_and_shares(self):
        proc = module("decide", "score", "--latency", LATENCY, write_records(self.tmp / "b.jsonl", [record()]))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("| T3 | 100% | 10 | 400 | 3000 | 14.00 |", proc.stdout)
        self.assertIn("Fixed request cost 74%, decode 26%", proc.stdout)
        self.assertIn("Mean passed 3.00", proc.stdout)

    def test_keep_when_cheaper_on_every_task(self):
        out = self.decide([record()], [record(turns=(3, 5, 8))])
        self.assertEqual(out["verdict"], "keep")
        self.assertEqual(out["kept_by"], "floor")
        self.assertAlmostEqual(out["ratio"], 23.006 / 27.006, places=4)
        self.assertEqual((out["wins"], out["decisive"]), (3, 3))
        self.assertAlmostEqual(out["floor_ratio"], 23.006 / 27.006, places=4)

    def test_paths_are_the_lowest_score_and_undecided_tasks_are_not_losses(self):
        good, bad = record(turns=(3, 5, 8)), record(turns=(30, 50, 80))
        base = [record(), record()]
        out = self.decide(base, [bad, good])
        self.assertEqual(out["verdict"], "keep")
        self.assertAlmostEqual(out["floor_ratio"], 23.006 / 27.006, places=4)
        self.assertGreater(out["ratio"], 1.5)
        mixed = self.decide(base, [record(turns=(3, 5, 10)), record(turns=(3, 5, 10))], "--max-ratio", "0.95", "--min-decisive", "2")
        self.assertEqual((mixed["decisive"], mixed["wins"], mixed["win_rate"]), (2, 2, 1.0))
        self.assertAlmostEqual(mixed["floor_ratio"], 25.006 / 27.006, places=4)
        self.assertEqual(mixed["verdict"], "keep")

    def test_non_regression_rule(self):
        base = [record()]
        self.assertEqual(self.decide(base, [record(turns=(4, 6, 10), gen=(105, 200, 400))], *LOOSE)["verdict"], "keep")
        self.assertEqual(self.decide(base, [record(turns=(5, 6, 10))], *LOOSE)["verdict"], "discard")
        self.assertEqual(self.decide(base, [record(turns=(4, 6, 10), fails=("T3",))], *PASS_ONLY)["verdict"], "discard")
        self.assertEqual(self.decide(base, [record(turns=(9, 9, 9))], *PASS_ONLY)["verdict"], "inconclusive")

    def test_discard_when_the_pass_rate_drops(self):
        out = self.decide([record()], [record(turns=(3, 5, 9), fails=("T3",))])
        self.assertEqual(out["verdict"], "discard")
        self.assertIn("pass rate dropped", out["reason"])

    def test_inconclusive_inside_the_band(self):
        out = self.decide([record()], [record(turns=(3, 5, 10))])
        self.assertEqual(out["verdict"], "inconclusive")
        self.assertEqual((out["wins"], out["decisive"]), (2, 2))

    def test_discard_when_slower(self):
        out = self.decide([record()], [record(turns=(5, 7, 11))])
        self.assertEqual(out["verdict"], "discard")
        self.assertGreater(out["ratio"], 1.05)

    def test_medians_over_several_passes(self):
        base = [record(turns=(4, 6, 10)), record(turns=(8, 6, 10))]
        out = self.decide(base, [record(turns=(5, 5, 9))])
        self.assertEqual(out["base_runs"], 2)
        self.assertEqual(out["detail"][0]["base_turns"], 6)
        self.assertEqual(out["detail"][0]["cand_turns"], 5)

    def test_baseline_against_itself_is_not_kept(self):
        path = write_records(self.tmp / "b.jsonl", [record(), record(), record(), record()])
        proc = module("decide", "aa", "--latency", LATENCY, path)
        out = json.loads(proc.stdout)
        self.assertFalse(out["would_keep"])
        self.assertAlmostEqual(out["ratio"], 1.0, places=6)

    def test_canary_needs_two_drifting_tasks(self):
        base = [record()]
        one = module("decide", "canary", "--latency", LATENCY, "--base", write_records(self.tmp / "b.jsonl", base),
                     "--cand", write_records(self.tmp / "c.jsonl", [record(turns=(9, 6, 10))]))
        self.assertFalse(json.loads(one.stdout)["drift"])
        two = module("decide", "canary", "--latency", LATENCY, "--base", write_records(self.tmp / "b.jsonl", base),
                     "--cand", write_records(self.tmp / "c.jsonl", [record(turns=(9, 12, 10))]))
        self.assertTrue(json.loads(two.stdout)["drift"])
        # A canary that passes its own tasks is not drift, whatever the baseline's size.
        subset = write_records(self.tmp / "sub.jsonl", [record(names=("T1",), turns=(4,))])
        full = write_records(self.tmp / "full.jsonl", [record(), record(fails=("T3",)), record()])
        clean = json.loads(module("decide", "canary", "--latency", LATENCY, "--base", full, "--cand", subset).stdout)
        self.assertEqual((clean["drift"], clean["pass_ok"], clean["failed"]), (False, True, []))
        broken = write_records(self.tmp / "broken.jsonl", [record(names=("T1",), turns=(4,), fails=("T1",))])
        self.assertEqual(json.loads(module("decide", "canary", "--latency", LATENCY, "--base", full, "--cand", broken).stdout)["failed"], ["T1"])

    def test_health_flags_a_pass_that_did_no_work(self):
        dead = write_records(self.tmp / "dead.jsonl", [{**record(), "passed": 0, "total_gen_tok": 0, "total_sum_prompt": 0}])
        out = json.loads(module("decide", "health", dead).stdout)
        self.assertEqual((out["ok"], out["reason"]), (False, "0/3 passed, 0 tokens"))
        alive = write_records(self.tmp / "alive.jsonl", [record()])
        self.assertTrue(json.loads(module("decide", "health", alive).stdout)["ok"])
        self.assertFalse(json.loads(module("decide", "health", write_records(self.tmp / "empty.jsonl", [])).stdout)["ok"])

    def test_latency_spec_is_validated(self):
        proc = module("decide", "score", "--latency", "1,2", write_records(self.tmp / "b.jsonl", [record()]))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("FAIL: --latency", proc.stderr)
        preset = module("decide", "score", "--latency", "deepseek", write_records(self.tmp / "b.jsonl", [record()]))
        self.assertEqual(preset.returncode, 0, preset.stderr)


class IntakeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        git(self.tmp, "init", "-q", "-b", "aae/test")
        git(self.tmp, "config", "user.name", "Test")
        git(self.tmp, "config", "user.email", "test@example.com")
        (self.tmp / "src").mkdir()
        (self.tmp / "src" / "lib.rs").write_text("pub fn a() -> u32 {\n    1\n}\n", encoding="utf-8")
        git(self.tmp, "add", "-A")
        git(self.tmp, "commit", "-q", "-m", "initial")
        self.ref = git(self.tmp, "rev-parse", "HEAD").strip()
        self.hyp = self.tmp / "AAE-HYPOTHESIS.md"

    def hypothesis(self, klass: str = "behavioural") -> None:
        self.hyp.write_text(
            "Hypothesis: B9 Returning context from the edit tool cuts turns because the model skips a read.\n"
            f"Class: {klass}\nPrediction: Suite model-seconds x0.90.\nEvidence: 48% of reads follow a read.\n"
            "Risk: Larger results.\n", encoding="utf-8",
        )

    def intake(self, *extra: str):
        return module("intake", "--root", self.tmp, "--ref", self.ref, "--hypothesis", self.hyp, *extra)

    def test_accepts_a_change_with_a_hypothesis(self):
        (self.tmp / "src" / "lib.rs").write_text("pub fn a() -> u32 {\n    2\n}\n", encoding="utf-8")
        self.hypothesis("deterministic")
        proc = self.intake()
        self.assertEqual(proc.returncode, 0, proc.stdout)
        out = json.loads(proc.stdout)
        self.assertEqual(out["class"], "deterministic")
        self.assertTrue(out["title"].startswith("B9 Returning context"))
        self.assertEqual(out["slug"], "b9-returning-context-from-the-edit-tool-cuts")
        self.assertEqual(out["files"], ["src/lib.rs"])

    def test_rejects_a_protected_path(self):
        (self.tmp / "scripts").mkdir()
        (self.tmp / "scripts" / "x.sh").write_text("echo hi\n", encoding="utf-8")
        self.hypothesis()
        proc = self.intake()
        self.assertEqual(proc.returncode, 1)
        self.assertIn("protected path(s) touched: scripts/x.sh", proc.stdout)

    def test_rejects_a_removed_assertion(self):
        (self.tmp / "src" / "lib.rs").write_text(
            "#[cfg(test)]\nmod tests {\n    #[test]\n    fn t() {\n        assert_eq!(1, 1);\n    }\n}\n",
            encoding="utf-8",
        )
        git(self.tmp, "add", "-A")
        git(self.tmp, "commit", "-q", "-m", "a test")
        self.ref = git(self.tmp, "rev-parse", "HEAD").strip()
        (self.tmp / "src" / "lib.rs").write_text(
            "#[cfg(test)]\nmod tests {\n    #[test]\n    fn t() {}\n}\n", encoding="utf-8"
        )
        self.hypothesis()
        proc = self.intake()
        self.assertEqual(proc.returncode, 1)
        self.assertIn("removed test or assertion lines", proc.stdout)

    def test_rejects_unwrap_outside_tests_only(self):
        (self.tmp / "src" / "lib.rs").write_text(
            "pub fn a() -> u32 {\n    \"1\".parse().unwrap()\n}\n\n#[cfg(test)]\nmod tests {\n"
            "    #[test]\n    fn t() {\n        assert_eq!(\"1\".parse::<u32>().unwrap(), 1);\n    }\n}\n",
            encoding="utf-8",
        )
        self.hypothesis()
        proc = self.intake()
        self.assertEqual(proc.returncode, 1)
        self.assertIn("unwrap()/expect() outside tests at src/lib.rs:2", proc.stdout)
        (self.tmp / "src" / "lib.rs").write_text(
            "pub fn a() -> u32 {\n    1\n}\n\n#[cfg(test)]\nmod tests {\n    #[test]\n"
            "    fn t() {\n        assert_eq!(\"1\".parse::<u32>().unwrap(), 1);\n    }\n}\n", encoding="utf-8",
        )
        self.assertEqual(self.intake().returncode, 0)

    def test_rejects_an_incomplete_hypothesis(self):
        (self.tmp / "src" / "lib.rs").write_text("pub fn a() -> u32 {\n    2\n}\n", encoding="utf-8")
        self.hyp.write_text("Hypothesis: Something.\nClass: behavioural\n", encoding="utf-8")
        proc = self.intake()
        self.assertEqual(proc.returncode, 1)
        self.assertIn("hypothesis file is missing: prediction, evidence, risk", proc.stdout)

    def test_no_source_change_is_rejected(self):
        self.hypothesis()
        proc = self.intake()
        self.assertEqual(proc.returncode, 1)
        self.assertIn("no source change", proc.stdout)

    def test_file_pushed_past_300_lines_fails_and_an_oversize_file_only_warns(self):
        body = "pub fn a() -> u32 {\n    1\n}\n"
        padded = body + "\n" + "\n".join(f"// line {n}" for n in range(320)) + "\n"
        (self.tmp / "src" / "lib.rs").write_text(padded, encoding="utf-8")
        self.hypothesis()
        proc = self.intake()
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertTrue(any("src/lib.rs grew to" in w and "non-test lines" in w for w in json.loads(proc.stdout)["warnings"]))
        (self.tmp / "src" / "lib.rs").write_text(body + "\n" + "\n".join(f"// line {n}" for n in range(400)) + "\n", encoding="utf-8")
        proc = self.intake()
        self.assertEqual(proc.returncode, 1)
        self.assertRegex(proc.stdout, r"pushed to 4[0-9][0-9] non-test lines")
        (self.tmp / "src" / "big.rs").write_text(body + "\n" + "\n".join(f"// line {n}" for n in range(310)) + "\n", encoding="utf-8")
        git(self.tmp, "add", "-A")
        git(self.tmp, "commit", "-q", "-m", "big")
        self.ref = git(self.tmp, "rev-parse", "HEAD").strip()
        (self.tmp / "src" / "big.rs").write_text((self.tmp / "src" / "big.rs").read_text() + "// more\n", encoding="utf-8")
        proc = self.intake()
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertTrue(json.loads(proc.stdout)["warnings"])

    def test_meta_receives_the_fields(self):
        (self.tmp / "src" / "lib.rs").write_text("pub fn a() -> u32 {\n    2\n}\n", encoding="utf-8")
        self.hypothesis()
        meta = self.tmp / "meta.json"
        proc = self.intake("--meta", meta)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        saved = json.loads(meta.read_text())
        self.assertEqual(saved["class"], "behavioural")
        self.assertEqual(saved["prediction"], "Suite model-seconds x0.90.")


class StateAndCompareTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.session = self.tmp / "session"
        (self.session / "eval").mkdir(parents=True)

    def test_endpoint_from_config_and_key_from_its_env(self):
        config = self.tmp / "config.toml"
        config.write_text(
            '[providers.chutes]\nbase_url = "https://example.test/v1"\nmodel = "m/one"\n'
            'context_window = 262144\nmax_tokens = 16384\napi_key_env = "EXAMPLE_KEY"\n[providers.deepseek]\n'
            'base_url = "https://d.test"\nmodel = "deepseek-flash"\napi_key = "inline-secret"\n', encoding="utf-8",
        )
        out = module("state", "endpoint", "--name", "chutes", "--config", config).stdout
        self.assertEqual(out, "https://example.test/v1\tm/one\t262144\t16384\n")
        self.assertEqual(module("state", "endpoint", "--name", "chutes", "--config", config, "--model", "m/two").stdout.split("\t")[1], "m/two")
        env = dict(os.environ, EXAMPLE_KEY="from-env")
        self.assertEqual(subprocess.run(
            ["python3", str(AAE / "state.py"), "endpoint-key", "--name", "chutes", "--config", str(config)],
            capture_output=True, text=True, env=env).stdout, "from-env")
        self.assertEqual(module("state", "endpoint-key", "--name", "deepseek", "--config", config).stdout, "inline-secret")

    def test_endpoint_falls_back_to_the_presets_and_fails_without_either(self):
        presets = self.tmp / "presets.toml"
        presets.write_text(
            '[providers.openrouter]\nbase_url = "https://router.test/v1"\nmodel = "up/solar"\n'
            'models = [{ id = "up/solar", context_window = 524288 }]\n', encoding="utf-8",
        )
        config = self.tmp / "config.toml"
        config.write_text("", encoding="utf-8")
        out = module("state", "endpoint", "--name", "openrouter", "--config", config, "--presets", presets)
        self.assertEqual(out.stdout, "https://router.test/v1\tup/solar\t524288\t0\n")
        self.assertNotEqual(module("state", "endpoint", "--name", "nowhere", "--config", config, "--presets", presets).returncode, 0)

    def test_extract_reads_the_closing_lines(self):
        session = self.tmp / "editor.jsonl"
        lines = [
            {"type": "session", "id": "s"},
            {"type": "message", "message": {"role": "assistant", "content": "working on it"}},
            {"type": "message", "message": {"role": "assistant", "content": (
                "All checks green.\n\nSUMMARY: The edit tool now returns context.\n"
                "It should save a read.\n\nREFLECTION: The last change was inside the band.\n"
                "Bundling it with B4 is the next step.\n")}},
        ]
        session.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
        out = json.loads(module("state", "extract", "--session-file", session).stdout)
        self.assertEqual(out["summary"], "The edit tool now returns context. It should save a read.")
        self.assertEqual(out["reflection"], "The last change was inside the band. Bundling it with B4 is the next step.")
        self.assertEqual(json.loads(module("state", "extract", "--session-file", self.tmp / "missing").stdout), {"summary": "", "reflection": ""})

    def test_session_records(self):
        write_records(self.session / "eval" / "001-core.jsonl", [record()])
        write_records(self.session / "eval" / "best-core.jsonl", [record()])
        args = ("--session-dir", self.session)
        self.assertEqual(module("state", "tokens", *args).stdout.strip(), "13400")
        self.assertEqual(module("state", "tokens", *args, "--prefix", "001-").stdout.strip(), "6700")
        module("state", "meta", *args, "--exp", "3", "--set", "ratio=0.9", "--set-string", "title=A B", "reason=two words")
        saved = json.loads((self.session / "report" / "experiments" / "003" / "meta.json").read_text())
        self.assertEqual((saved["exp"], saved["ratio"], saved["title"]), (3, 0.9, "A B"))
        module("state", "ledger", *args, "--entry", '{"outcome": "keep"}', "--set-string", "title=A B")
        self.assertEqual(json.loads((self.session / "ledger.jsonl").read_text().splitlines()[0])["title"], "A B")
        log = self.tmp / "gate.log"
        log.write_text("test result: ok. 3 passed; 0 failed\n\x1b[32mtest result: ok. 4 passed; 0 failed\n", encoding="utf-8")
        self.assertEqual(module("state", "test-count", "--log", log).stdout.strip(), "7")
        backlog = self.tmp / "backlog.md"
        backlog.write_text("- [x] **B1 Background jobs.** Evidence\n- [ ] **B2 Richer results.** Evidence\n- [ ] **B10 Wider.** Evidence\n", encoding="utf-8")
        module("state", "backlog-done", "--backlog", backlog, "--ids", "B2,B10")
        self.assertEqual(
            backlog.read_text(),
            "- [x] **B1 Background jobs.** Evidence\n- [x] **B2 Richer results.** Evidence\n- [x] **B10 Wider.** Evidence\n",
        )
        backlog.write_text("- [ ] **B1 jobs**\n", encoding="utf-8")
        module("state", "backlog-done", "--backlog", backlog, "--ids", "B1")
        self.assertEqual(backlog.read_text(), "- [x] **B1 jobs**\n")

    def test_bench_compare(self):
        base = self.tmp / "base.json"
        cand = self.tmp / "cand.json"
        base.write_text(json.dumps({"benches": {
            "wire_build": {"unit": "ms", "median": 10.0, "min": 9.8, "max": 10.4},
            "dispatch_mixed": {"unit": "ms", "median": 200.0, "min": 190.0, "max": 210.0},
        }}), encoding="utf-8")
        cand.write_text(json.dumps({"benches": {
            "wire_build": {"unit": "ms", "median": 9.95, "min": 9.9, "max": 10.0},
            "dispatch_mixed": {"unit": "ms", "median": 150.0, "min": 149.0, "max": 151.0},
        }}), encoding="utf-8")
        rows = self.tmp / "bench.jsonl"
        out = json.loads(module("compare", "bench-compare", "--baseline", base, "--cand", cand, "--exp", "2", "--append", rows).stdout)
        self.assertEqual((out["verdict"], out["improved"], out["regressed"]), ("improved", ["dispatch_mixed"], []))
        self.assertEqual(len(rows.read_text().splitlines()), 2)
        slow = self.tmp / "slow.json"
        slow.write_text(json.dumps({"benches": {
            "wire_build": {"unit": "ms", "median": 10.1, "min": 10.0, "max": 10.2},
            "dispatch_mixed": {"unit": "ms", "median": 260.0, "min": 259.0, "max": 261.0},
        }}), encoding="utf-8")
        self.assertEqual(json.loads(module("compare", "bench-compare", "--baseline", base, "--cand", slow).stdout)["verdict"], "regressed")
        quiet = self.tmp / "quiet.json"
        quiet.write_text(json.dumps({"benches": {
            "wire_build": {"unit": "ms", "median": 10.1, "min": 10.0, "max": 10.2},
            "dispatch_mixed": {"unit": "ms", "median": 202.0, "min": 200.0, "max": 204.0},
        }}), encoding="utf-8")
        self.assertEqual(json.loads(module("compare", "bench-compare", "--baseline", base, "--cand", quiet).stdout)["verdict"], "flat")

    def test_summary_and_confirm(self):
        base = write_records(self.tmp / "base.jsonl", [record()])
        cand = write_records(self.tmp / "cand.jsonl", [record(turns=(3, 5, 9))])
        out = self.tmp / "comparison.json"
        proc = module("compare", "summary", "--out", out, "--label", "local", "--model", "m", "--latency", LATENCY, "--base", base, "--cand", cand)
        entry = json.loads(proc.stdout)
        self.assertAlmostEqual(entry["ratio"], 24.005 / 27.006, places=4)
        self.assertEqual(json.loads(out.read_text())[0]["label"], "local")
        confirm = self.tmp / "confirmation.json"
        module("compare", "confirm", "--out", confirm, "--latency", LATENCY, "--base-core", base, "--cand-core", cand, *LOOSE)
        # Core evidence alone is not a confirmation: both sides must report a
        # held pass rate, or the verdict is refuted and says what was missing.
        self.assertFalse(json.loads(confirm.read_text())["confirmed"])
        self.assertEqual(json.loads(confirm.read_text())["verdict"], "refuted")
        self.assertIn("no heldout evidence", json.loads(confirm.read_text())["reason"])
        small = write_records(self.tmp / "small.jsonl", [record(names=("H1", "H2"), turns=(3, 5))])
        failing = write_records(self.tmp / "failing.jsonl", [record(names=("H1", "H2"), turns=(3, 5), fails=("H2",))])
        module("compare", "confirm", "--out", confirm, "--latency", LATENCY, "--base-core", base, "--cand-core", cand,
               "--base-held", small, "--cand-held", failing, *LOOSE)
        self.assertFalse(json.loads(confirm.read_text())["confirmed"])
        self.assertEqual(json.loads(confirm.read_text())["verdict"], "refuted")


class ReportTest(unittest.TestCase):
    def test_report_trajectory_and_email(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "report" / "experiments" / "001").mkdir(parents=True)
        (tmp / "report" / "experiments" / "002").mkdir(parents=True)
        (tmp / "session.json").write_text(json.dumps({
            "tag": "t", "root": "/r", "branch": "aae/t", "baseline_commit": "b", "best_commit": "k",
            "kept": 1, "exp_last": 2, "endpoint": {"label": "chutes", "model": "m", "latency": [1.89, 0.0067, 0.01]},
            "thresholds": {"max_ratio": 0.92, "min_wins": 0.65, "discard_ratio": 1.05, "discard_wins": 0.4},
            "session_dir": str(tmp),
        }), encoding="utf-8")
        first = {"exp": 1, "title": "B1 jobs", "class": "behavioural", "status": "keep", "ratio": 0.9, "wins": 9,
                 "tasks": 13, "commit": "k", "patch": "0001-b1-jobs.patch", "hypothesis": "h", "prediction": "p",
                 "evidence": "e", "risk": "r", "reason": "cheaper", "reflection": "worked"}
        second = {"exp": 2, "title": "B2 context", "class": "behavioural", "status": "discard", "ratio": 1.1,
                  "wins": 3, "tasks": 13, "reason": "slower"}
        (tmp / "report" / "experiments" / "001" / "meta.json").write_text(json.dumps(first), encoding="utf-8")
        (tmp / "report" / "experiments" / "002" / "meta.json").write_text(json.dumps(second), encoding="utf-8")
        proc = module("report", tmp)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = (tmp / "report" / "report.md").read_text()
        self.assertIn("**1 kept** of 2 evaluated experiments", text)
        self.assertIn("x0.9", text)
        self.assertIn("| 1 | behavioural | keep | B1 jobs | x0.900 | 9/13 | 0001-b1-jobs.patch |", text)
        svg = ET.parse(tmp / "report" / "trajectory.svg").getroot()
        circles = [node for node in svg.iter() if node.tag.endswith("circle")]
        self.assertEqual(len(circles), 2)
        email = module("report", tmp, "--email").stdout
        self.assertIn("1 kept of 2 experiments", email)
        self.assertIn("0001-b1-jobs.patch: B1 jobs (x0.900)", email)
        self.assertIn("Harry", email)

    def test_report_copes_with_an_empty_session(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        proc = module("report", tmp)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((tmp / "report" / "report.md").exists())
        self.assertTrue((tmp / "report" / "trajectory.svg").exists())


class LoopArgumentTest(unittest.TestCase):
    def test_help_and_rejections(self):
        self.assertEqual(loop("--help").returncode, 0)
        bad = loop("--nope")
        self.assertEqual(bad.returncode, 1)
        self.assertIn("unknown flag: --nope", bad.stderr)
        self.assertIn("FAIL: --budget must look like", loop("--budget", "soon").stderr)
        self.assertIn("FAIL: numeric options", loop("--reps", "0").stderr)

    def test_refuses_a_dirty_tree_and_a_session_dir_inside_the_repo(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        shutil.copytree(SCRIPTS, tmp / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(SCRIPTS.parent / ".agents" / "skills" / "aae", tmp / ".agents" / "skills" / "aae")
        git(tmp, "init", "-q", "-b", "aae/test")
        copied = tmp / "scripts" / "aae-loop.sh"
        outside = tmp.parent / f"aae-session-{tmp.name}"
        self.addCleanup(shutil.rmtree, outside, True)

        def run(script: Path, session_dir: Path) -> subprocess.CompletedProcess:
            return subprocess.run(
                ["bash", str(script), "--session-dir", str(session_dir), "--budget", "1h"],
                capture_output=True, text=True,
            )

        dirty = run(copied, outside)
        self.assertEqual(dirty.returncode, 1)
        self.assertIn("working tree is dirty", dirty.stderr)
        git(tmp, "add", "-A")
        git(tmp, "config", "user.name", "T")
        git(tmp, "config", "user.email", "t@e.test")
        git(tmp, "commit", "-q", "-m", "initial")
        inside = run(copied, tmp / "s")
        self.assertEqual(inside.returncode, 1)
        self.assertIn("must be outside the repository", inside.stderr)
        self.assertFalse((tmp / "s").exists(), "the inside check must come before anything is written")
        bare = tmp / "bare"
        shutil.copytree(tmp / "scripts", bare / "scripts")
        shutil.copy(tmp / ".gitignore", bare / ".gitignore") if (tmp / ".gitignore").exists() else None
        missing = run(bare / "scripts" / "aae-loop.sh", outside)
        self.assertEqual(missing.returncode, 1)
        self.assertIn("missing", missing.stderr)


STUB_EDITOR = """#!/usr/bin/env bash
cat > /dev/null
n=$(cat "$STUB_DIR/calls" 2>/dev/null || echo 0)
n=$((n + 1))
echo "$n" > "$STUB_DIR/calls"
if [[ "$n" -eq 1 ]]; then
  printf 'feature\\n' >> src/lib.txt
  printf 'Hypothesis: B2 Adding a line to lib.txt lowers turns because the model reads less.\\nClass: behavioural\\nPrediction: Suite model-seconds x0.90.\\nEvidence: None yet.\\nRisk: Larger results.\\n' > AAE-HYPOTHESIS.md
  echo win > "$STUB_DIR/mode"
else
  printf 'second\\n' >> src/lib.txt
  printf 'Hypothesis: A second line helps too.\\nClass: design\\nPrediction: x0.95.\\nEvidence: None yet.\\nRisk: None.\\n' > AAE-HYPOTHESIS.md
  echo loss > "$STUB_DIR/mode"
fi
python3 -c 'import json, sys; print(json.dumps({"type": "message", "message": {"role": "assistant", "content": "SUMMARY: change %s applied.\\n\\nREFLECTION: The previous result says the band is real.\\n" % sys.argv[1]}}))' "$n" >> "$AAE_SESS"
printf 'SUMMARY: change %s applied.\\n\\nREFLECTION: The previous result says the band is real.\\n' "$n"
"""

STUB_EVAL = """#!/usr/bin/env bash
set -euo pipefail
side=$(basename "$(dirname "$GG_BIN")")
mode=$(cat "$STUB_DIR/mode" 2>/dev/null || echo win)
python3 - "$EVAL_OUT" "$side" "$mode" "$EVAL_SUITE" <<'PY'
import json, sys
out, side, mode, suite = sys.argv[1:5]
names = ["H1", "H2"] if suite in ("heldout", "private") else ["T1", "T2", "T3"]
turns = [4, 6, 10] if len(names) == 3 else [3, 5]
if side == "candidate" and mode == "win":
    turns = [t - 1 for t in turns]
if side == "candidate" and mode == "loss":
    turns = [t + 1 for t in turns]
results = [
    {"task": n, "pass": not (side == "candidate" and mode == "loss" and n == names[-1]),
     "turns": t, "gen_tok": 100, "sum_prompt": 1000}
    for n, t in zip(names, turns)
]
rec = {"passed": sum(r["pass"] for r in results), "total": len(results), "results": results,
       "total_sum_prompt": 1000 * len(results), "total_gen_tok": 100 * len(results)}
with open(out, "a") as fh:
    fh.write(json.dumps(rec) + "\\n")
PY
"""

# The recapture passes (side best, no EVAL_ONLY) crash; the canary pass, also
# side best, drifts far from the stored baseline so the loop reaches recapture.
STUB_EVAL_RECAPTURE = """#!/usr/bin/env bash
set -euo pipefail
side=$(basename "$(dirname "$GG_BIN")")
mode=$(cat "$STUB_DIR/mode" 2>/dev/null || echo win)
python3 - "$EVAL_OUT" "$side" "$mode" "$EVAL_SUITE" <<'PY'
import json, sys
out, side, mode, suite = sys.argv[1:5]
if side == "best" and "canary" not in out:
    sys.exit(3)
if side == "best":
    names, turns = ["T1", "T2", "T3"], [30, 50, 90]
else:
    names = ["H1", "H2"] if suite in ("heldout", "private") else ["T1", "T2", "T3"]
    turns = [3, 5] if len(names) == 2 else [4, 6, 10]
    if side == "candidate" and mode == "win":
        turns = [t - 1 for t in turns]
    if side == "candidate" and mode == "loss":
        turns = [t + 1 for t in turns]
results = [
    {"task": n, "pass": not (side == "candidate" and mode == "loss" and n == names[-1]),
     "turns": t, "gen_tok": 100, "sum_prompt": 1000}
    for n, t in zip(names, turns)
]
rec = {"passed": sum(r["pass"] for r in results), "total": len(results), "results": results,
       "total_sum_prompt": 1000 * len(results), "total_gen_tok": 100 * len(results)}
with open(out, "a") as fh:
    fh.write(json.dumps(rec) + "\\n")
PY
"""

# Like STUB_EDITOR, but the second hypothesis is behavioural, so the second
# experiment runs the behavioural measure and its recapture.
STUB_EDITOR_BEHAVIOURAL_LOSS = """#!/usr/bin/env bash
cat > /dev/null
n=$(cat "$STUB_DIR/calls" 2>/dev/null || echo 0)
n=$((n + 1))
echo "$n" > "$STUB_DIR/calls"
if [[ "$n" -eq 1 ]]; then
  printf 'feature\\n' >> src/lib.txt
  printf 'Hypothesis: B2 Adding a line to lib.txt lowers turns because the model reads less.\\nClass: behavioural\\nPrediction: Suite model-seconds x0.90.\\nEvidence: None yet.\\nRisk: Larger results.\\n' > AAE-HYPOTHESIS.md
  echo win > "$STUB_DIR/mode"
else
  printf 'second\\n' >> src/lib.txt
  printf 'Hypothesis: A second line helps too.\\nClass: behavioural\\nPrediction: x0.95.\\nEvidence: None yet.\\nRisk: None.\\n' > AAE-HYPOTHESIS.md
  echo loss > "$STUB_DIR/mode"
fi
python3 -c 'import json, sys; print(json.dumps({"type": "message", "message": {"role": "assistant", "content": "SUMMARY: change %s applied.\\n\\nREFLECTION: The previous result says the band is real.\\n" % sys.argv[1]}}))' "$n" >> "$AAE_SESS"
printf 'SUMMARY: change %s applied.\\n\\nREFLECTION: The previous result says the band is real.\\n' "$n"
"""


class LoopEndToEndTest(unittest.TestCase):
    def rig(self, branch="aae/test"):
        """A repository with the supervisor, stubs for everything it drives, and the env."""
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        repo, session, stub_bin, stub_dir = tmp / "repo", tmp / "session", tmp / "bin", tmp / "stub"
        repo.mkdir()
        git(repo, "init", "-q", "-b", branch)
        git(repo, "config", "user.name", "Test")
        git(repo, "config", "user.email", "test@example.com")
        (repo / "src").mkdir()
        (repo / "src" / "lib.txt").write_text("initial\n", encoding="utf-8")
        (repo / "scripts").mkdir()
        shutil.copy(LOOP, repo / "scripts" / "aae-loop.sh")
        shutil.copytree(AAE, repo / "scripts" / "aae", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(SCRIPTS.parent / ".agents" / "skills" / "aae", repo / ".agents" / "skills" / "aae")
        # state.py endpoint falls back to the shipped presets two levels above
        # its own file: give the rig repo that file so the fallback resolves
        # without the developer's ~/.gg/config.toml.
        (repo / "src" / "config").mkdir(parents=True)
        shutil.copy(SCRIPTS.parent / "src" / "config" / "presets.toml", repo / "src" / "config" / "presets.toml")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "initial")

        stub_dir.mkdir()
        stub_bin.mkdir()
        private = tmp / "private_tasks.py"
        private.write_text("TASKS = []\n", encoding="utf-8")
        for name, body in (("editor", STUB_EDITOR), ("eval.sh", STUB_EVAL)):
            path = stub_dir / name
            path.write_text(body, encoding="utf-8")
            path.chmod(0o755)
        (stub_dir / "gate.sh").write_text('#!/usr/bin/env bash\necho "test result: ok. 4 passed; 0 failed"\n', encoding="utf-8")
        (stub_dir / "gate.sh").chmod(0o755)
        (stub_dir / "bench.sh").write_text(
            '#!/usr/bin/env bash\nwhile [[ $# -gt 0 ]]; do [[ "$1" == "--json" ]] && echo \'{"runs": 1, "benches": {}}\' > "$2"; shift; done\n',
            encoding="utf-8",
        )
        (stub_dir / "bench.sh").chmod(0o755)
        cargo = stub_bin / "cargo"
        cargo.write_text('#!/usr/bin/env bash\nif [[ "${1:-}" == "test" ]]; then echo "test result: ok. 3 passed; 0 failed"; fi\nexit 0\n', encoding="utf-8")
        cargo.chmod(0o755)
        home = tmp / "home"
        home.mkdir()
        args = [
            "--session-dir", session, "--budget", "1h", "--close-reserve", "5m", "--reps", "1", "--baseline-reps", "2",
            "--max-ratio", "0.92",
            "--endpoint", "deepseek", "--latency", LATENCY, "--private-tasks", private, "--editor-gg", stub_dir / "editor",
            "--eval-script", stub_dir / "eval.sh", "--bench-script", stub_dir / "bench.sh", "--build-cmd", "cargo build --release",
            "--built-gg", stub_dir / "editor", "--docs-cmd", "true", "--gate-cmd", stub_dir / "gate.sh", "--skip-closeout", "--no-email",
        ]
        env = {
            "HOME": str(home), "PATH": f"{stub_bin}:{os.environ.get('PATH', '')}",
            "STUB_DIR": str(stub_dir), "EDITOR_POLL": "0.2",
        }
        return repo, session, args, env

    def run_phase(self, repo, args, env, *extra):
        proc = subprocess.run(
            ["bash", str(repo / "scripts" / "aae-loop.sh"), *(str(arg) for arg in (*args, *extra))],
            capture_output=True, text=True, env={**os.environ, **env},
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        return proc

    def assert_keep_then_discard(self, proc, repo, session):
        self.assertEqual(
            [entry["outcome"] for entry in (json.loads(line) for line in (session / "ledger.jsonl").read_text().splitlines())],
            ["keep", "discard"], msg=proc.stdout + proc.stderr,
        )
        self.assertEqual(git(repo, "rev-list", "--count", "HEAD").strip(), "2")
        self.assertEqual((repo / "src" / "lib.txt").read_text(), "initial\nfeature\n")
        self.assertEqual(os.listdir(session / "patches"), ["0001-b2-adding-a-line-to-lib-txt-lowers-turns-because.patch"])
        saved = json.loads((session / "session.json").read_text())
        self.assertEqual((saved["kept"], saved["exp_last"]), (1, 2))
        self.assertEqual(saved["best_commit"], git(repo, "rev-parse", "HEAD").strip())
        self.assertEqual(git(repo, "status", "--porcelain"), "")
        report = (session / "report" / "report.md").read_text()
        self.assertIn("**1 kept** of 2 evaluated experiments", report)
        self.assertIn("The previous result says the band is real", (session / "report" / "experiments" / "001" / "meta.json").read_text())
        self.assertIn("- [x] **B2 Richer tool results", (session / "backlog.md").read_text())
        meta = json.loads((session / "report" / "experiments" / "001" / "meta.json").read_text())
        self.assertEqual((meta["tasks"], meta["wins"], meta["pass_ok"]), (3, 3, True))
        self.assertTrue(meta["ratio"] < 0.92)
        rows = (session / "results.tsv").read_text().splitlines()
        self.assertEqual(len(rows), 3, msg="\n".join(rows))
        self.assertEqual(rows[2].split("\t")[4], "discard")

    def test_one_run_keep_then_discard(self):
        repo, session, args, env = self.rig()
        proc = self.run_phase(repo, args, env, "--iterations", "2")
        self.assert_keep_then_discard(proc, repo, session)

    def test_setup_then_resume_keep_then_discard(self):
        """The launch path: the baseline first, the experiments from a later process."""
        repo, session, args, env = self.rig()
        setup = self.run_phase(repo, args, env, "--setup-only")
        self.assertIn("setup complete", setup.stdout)
        self.assertEqual(json.loads((session / "session.json").read_text())["exp_last"], 0)
        self.assertEqual(len((session / "eval" / "baseline-core.jsonl").read_text().splitlines()), 2)
        proc = self.run_phase(repo, args, env, "--resume", "--iterations", "2", "--fresh-clock")
        self.assertIn("resuming speed-", proc.stdout)
        self.assert_keep_then_discard(proc, repo, session)

    def test_a_detached_head_saves_an_empty_branch_and_resumes(self):
        """A session opened on a detached HEAD records branch="" and resumes detached."""
        repo, session, args, env = self.rig()
        git(repo, "checkout", "-q", "--detach")
        self.run_phase(repo, args, env, "--setup-only")
        self.assertEqual(json.loads((session / "session.json").read_text())["branch"], "")
        proc = self.run_phase(repo, args, env, "--resume", "--iterations", "2", "--fresh-clock")
        self.assert_keep_then_discard(proc, repo, session)

    def test_resume_clears_a_stale_cherry_pick(self):
        """A kill during the re-measure pick leaves a pick in progress; the resume clears it."""
        repo, session, args, env = self.rig()
        self.run_phase(repo, args, env, "--setup-only", "--tag", "stale")
        # The leftovers of a kill during a re-measure pick: a commit that
        # conflicts with the current tree is half-applied. The candidate ref
        # the loop keeps marks the touched path as the loop's own dirt.
        git(repo, "checkout", "-qb", "stray")
        (repo / "src" / "lib.txt").write_text("diverge\n", encoding="utf-8")
        git(repo, "commit", "-qam", "diverge")
        candidate = git(repo, "rev-parse", "HEAD").strip()
        (repo / "src" / "lib.txt").write_text("stray\n", encoding="utf-8")
        git(repo, "commit", "-qam", "stray")
        stray = git(repo, "rev-parse", "HEAD").strip()
        git(repo, "checkout", "-q", "aae/test")
        git(repo, "update-ref", "refs/aae/stale/candidate", candidate)
        pick = subprocess.run(["git", "-C", str(repo), "cherry-pick", stray], capture_output=True, text=True)
        self.assertNotEqual(pick.returncode, 0, pick.stderr)
        self.assertEqual(subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "-q", "--verify", "CHERRY_PICK_HEAD"],
            capture_output=True).returncode, 0)
        proc = self.run_phase(repo, args, env, "--tag", "stale", "--resume", "--iterations", "2")
        self.assertEqual(subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "-q", "--verify", "CHERRY_PICK_HEAD"],
            capture_output=True).returncode, 1)
        self.assert_keep_then_discard(proc, repo, session)

    def test_setup_refuses_a_baseline_that_passes_nothing(self):
        """A benchmark that cannot authenticate must stop the night, not feed it a void."""
        repo, session, args, env = self.rig()
        dead = Path(env["STUB_DIR"]) / "dead.sh"
        dead.write_text(
            "#!/usr/bin/env bash\n"
            'python3 - "$EVAL_OUT" <<\'PY2\'\n'
            "import json, sys\n"
            'with open(sys.argv[1], "a") as fh:\n'
            '    fh.write(json.dumps({"passed": 0, "total": 3, "total_gen_tok": 0, "total_sum_prompt": 0, "results": []}) + "\\n")\n'
            "PY2\n",
            encoding="utf-8",
        )
        dead.chmod(0o755)
        args = [arg for arg in args]
        args[args.index("--eval-script") + 1] = dead
        proc = subprocess.run(
            ["bash", str(repo / "scripts" / "aae-loop.sh"), *(str(arg) for arg in (*args, "--setup-only"))],
            capture_output=True, text=True, env={**os.environ, **env},
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("did no useful work on the first baseline pass (0/3 passed, 0 tokens)", proc.stderr)
        self.assertFalse((session / "report" / "aa.json").exists())

    def test_recandidate_remeasures_a_commit_without_an_editor(self):
        repo, session, args, env = self.rig()
        self.run_phase(repo, args, env, "--iterations", "2")
        discarded = json.loads((session / "report" / "experiments" / "002" / "meta.json").read_text())["commit"]
        calls = (Path(env["STUB_DIR"]) / "calls").read_text()
        proc = self.run_phase(repo, args, env, "--resume", "--iterations", "1", "--recandidate", f"{discarded}:2")
        self.assertIn("re-measuring", proc.stdout)
        self.assertNotIn("editor (", proc.stdout)
        self.assertNotIn("Traceback", proc.stderr, msg=proc.stderr)
        self.assertEqual((Path(env["STUB_DIR"]) / "calls").read_text(), calls)
        closing = json.loads((session / "report" / "experiments" / "003" / "closing.json").read_text())
        self.assertEqual(closing["summary"], "change 2 applied.")
        rows = [json.loads(line) for line in (session / "ledger.jsonl").read_text().splitlines()]
        self.assertEqual([row["outcome"] for row in rows], ["keep", "discard", "discard"])
        self.assertEqual(rows[2]["summary"], "change 2 applied.", msg=proc.stderr)
        self.assertEqual(json.loads((session / "report" / "experiments" / "003" / "meta.json").read_text())["title"],
                         "A second line helps too.")
        self.assertEqual(git(repo, "rev-list", "--count", "HEAD").strip(), "2")

    def resume_attempt(self, repo, args, env, *extra):
        """A loop run whose failure may be the point: the exit status is the caller's."""
        return subprocess.run(
            ["bash", str(repo / "scripts" / "aae-loop.sh"), *(str(arg) for arg in (*args, *extra))],
            capture_output=True, text=True, env={**os.environ, **env},
        )

    def test_setup_refuses_a_baseline_side_that_produced_nothing(self):
        """A dead heldout or private baseline would void every later pass-rate verdict."""
        repo, session, args, env = self.rig()
        stub_dir = Path(env["STUB_DIR"])
        body = STUB_EVAL.split("set -euo pipefail\n", 1)[1]
        for guard, expected in (
            ('if [[ "$EVAL_SUITE" == heldout ]]; then exit 3; fi\n', "the baseline heldout pass crashed"),
            ('if [[ "$EVAL_SUITE" == heldout ]]; then exit 0; fi\n', "the baseline heldout pass produced no record"),
        ):
            stub = stub_dir / "half.sh"
            stub.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + guard + body, encoding="utf-8")
            stub.chmod(0o755)
            run = [*args]
            run[run.index("--eval-script") + 1] = stub
            proc = self.resume_attempt(repo, run, env, "--setup-only")
            self.assertEqual(proc.returncode, 1, msg=proc.stdout + proc.stderr)
            self.assertIn(expected, proc.stderr)
            self.assertIn("eval-baseline-heldout", proc.stderr)
            self.assertFalse((session / "report" / "aa.json").exists())

    def test_recapture_failure_keeps_the_old_baseline(self):
        """A crashed recapture must not truncate the baseline it was refreshing."""
        repo, session, args, env = self.rig()
        stub_dir = Path(env["STUB_DIR"])
        for name, body in (("editor", STUB_EDITOR_BEHAVIOURAL_LOSS), ("eval.sh", STUB_EVAL_RECAPTURE)):
            path = stub_dir / name
            path.write_text(body, encoding="utf-8")
            path.chmod(0o755)
        proc = self.run_phase(repo, args, env, "--iterations", "2")
        self.assertIn("WARN: the core recapture produced no pass; the old best-core.jsonl stays", proc.stdout)
        first = (session / "eval" / "001-core.jsonl").read_text()
        self.assertTrue(first.strip())
        self.assertEqual((session / "eval" / "best-core.jsonl").read_text(), first)
        self.assertTrue((session / "eval" / "best-heldout.jsonl").read_text().strip())
        rows = [json.loads(line) for line in (session / "ledger.jsonl").read_text().splitlines()]
        self.assertEqual([row["outcome"] for row in rows], ["keep", "discard"], msg=proc.stdout + proc.stderr)

    def test_relaunch_moves_the_previous_records_aside(self):
        """A fresh start must not let run_pass append to the last session's records."""
        repo, session, args, env = self.rig()
        self.run_phase(repo, args, env, "--iterations", "1")
        old = (session / "eval" / "baseline-core.jsonl").read_text()
        self.assertTrue(old.strip())
        self.run_phase(repo, args, env, "--setup-only")
        self.assertTrue((session / "session.previous.json").exists())
        self.assertEqual((session / "eval" / "previous" / "baseline-core.jsonl").read_text(), old)
        self.assertTrue((session / "eval" / "previous" / "001-core.jsonl").exists())
        self.assertFalse((session / "eval" / "001-core.jsonl").exists())

    def test_fresh_clock_survives_the_resume(self):
        """--fresh-clock writes its new start at once, so a later plain resume keeps it."""
        repo, session, args, env = self.rig()
        self.run_phase(repo, args, env, "--setup-only")
        saved = json.loads((session / "session.json").read_text())
        aged = saved["started_at"] - 1000
        saved["started_at"] = aged
        (session / "session.json").write_text(json.dumps(saved), encoding="utf-8")
        self.run_phase(repo, args, env, "--resume", "--fresh-clock", "--close-reserve", "55m", "--skip-closeout")
        restarted = json.loads((session / "session.json").read_text())["started_at"]
        self.assertGreater(restarted, aged + 500, "the restarted clock replaced the old start")
        self.run_phase(repo, args, env, "--resume", "--close-reserve", "55m", "--skip-closeout")
        self.assertEqual(json.loads((session / "session.json").read_text())["started_at"], restarted,
                         "a plain resume keeps the restarted clock")

    def test_topup_thickens_the_kept_baseline(self):
        repo, session, args, env = self.rig()
        proc = self.run_phase(repo, args, env, "--topup", "1", "--iterations", "1")
        rows = [json.loads(line) for line in (session / "ledger.jsonl").read_text().splitlines()]
        self.assertEqual([row["outcome"] for row in rows], ["keep"])
        lines = (session / "eval" / "best-core.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 2, "the keep plus one top-up pass")

    def test_resume_refuses_a_missing_session(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        private = tmp / "private_tasks.py"
        private.write_text("TASKS = []\n", encoding="utf-8")
        proc = loop("--resume", "--session-dir", tmp / "none", "--private-tasks", private)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("nothing to resume", proc.stderr)

    def test_resume_refuses_a_foreign_branch(self):
        """The reset must land on the branch the session ran, not on whatever is checked out."""
        repo, session, args, env = self.rig()
        self.run_phase(repo, args, env, "--setup-only")
        git(repo, "checkout", "-b", "other")
        proc = self.resume_attempt(repo, args, env, "--resume")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("the session ran on branch 'aae/test'", proc.stderr)
        self.assertIn("'other' is checked out", proc.stderr)
        self.assertEqual(git(repo, "rev-parse", "HEAD").strip(), git(repo, "rev-parse", "aae/test").strip())

    def test_resume_refuses_main_without_allow_main(self):
        """A session that ran on main needs --allow-main again on resume."""
        repo, session, args, env = self.rig("main")
        self.run_phase(repo, args, env, "--allow-main", "--setup-only")
        proc = self.resume_attempt(repo, args, env, "--resume")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("refusing to run on 'main'; use --allow-main", proc.stderr)
        proc = self.resume_attempt(
            repo, args, env, "--resume", "--allow-main", "--fresh-clock", "--close-reserve", "55m", "--skip-closeout"
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertIn("resuming speed-", proc.stdout)
        self.assertEqual(git(repo, "branch", "--show-current").strip(), "main")

    def test_resume_refuses_dirt_the_loop_did_not_write(self):
        """The loop's own leftovers are reset away; anything else stops the resume."""
        repo, session, args, env = self.rig()
        self.run_phase(repo, args, env, "--setup-only")
        (repo / "notes.txt").write_text("mine\n", encoding="utf-8")
        (repo / "AAE-HYPOTHESIS.md").write_text("left over\n", encoding="utf-8")
        proc = self.resume_attempt(repo, args, env, "--resume")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("notes.txt", proc.stderr)
        self.assertIn("commit or stash", proc.stderr)
        self.assertNotIn("AAE-HYPOTHESIS.md", proc.stderr)
        (repo / "notes.txt").unlink()
        proc = self.resume_attempt(
            repo, args, env, "--resume", "--fresh-clock", "--close-reserve", "55m", "--skip-closeout"
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertIn("AAE-HYPOTHESIS.md", proc.stdout, "the reset must log what it discards")
        self.assertEqual(git(repo, "status", "--porcelain"), "")


if __name__ == "__main__":
    unittest.main()
