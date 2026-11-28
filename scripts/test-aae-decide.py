#!/usr/bin/env python3
"""Tests for the AAE decision code: endpoint-key resolution, the tty guard on
the key, the report headline, and the evidence a confirmation needs. Run with
``python3 scripts/test-aae-decide.py``."""

from __future__ import annotations

import json
import os
import pty
import shutil
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
AAE = SCRIPTS / "aae"
PRESETS = SCRIPTS.parent / "src" / "config" / "presets.toml"
LATENCY = "1,0.01,0.001"
LOOSE = ("--max-ratio", "1.03", "--min-wins", "0", "--discard-ratio", "1.03", "--discard-floor", "1.03")


def module(name: str, *args: object) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["python3", str(AAE / f"{name}.py"), *(str(arg) for arg in args)],
        capture_output=True, text=True, check=False,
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


class EndpointKeyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.config = self.tmp / "config.toml"
        self.config.write_text("", encoding="utf-8")

    def test_endpoint_key_resolves_the_shipped_presets(self):
        self.assertTrue(PRESETS.exists(), PRESETS)
        url = module("state", "endpoint", "--name", "deepseek", "--config", self.config).stdout
        self.assertEqual(url.split("\t")[0], "https://api.deepseek.com")
        env = dict(os.environ, DEEPSEEK_API_KEY="preset-env-secret")
        proc = subprocess.run(
            ["python3", str(AAE / "state.py"), "endpoint-key", "--name", "deepseek", "--config", str(self.config)],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual((proc.returncode, proc.stdout), (0, "preset-env-secret"))

    def test_endpoint_key_fails_clearly_for_an_unknown_provider(self):
        proc = module("state", "endpoint-key", "--name", "nowhere", "--config", self.config)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("is in neither", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual(proc.stdout, "")

    def test_endpoint_key_refuses_a_terminal_stdout(self):
        config = self.tmp / "secret.toml"
        config.write_text(
            '[providers.secretive]\nbase_url = "https://s.test"\nmodel = "m"\napi_key = "tty-secret"\n',
            encoding="utf-8",
        )
        master, slave = pty.openpty()
        try:
            proc = subprocess.run(
                ["python3", str(AAE / "state.py"), "endpoint-key", "--name", "secretive", "--config", str(config)],
                stdin=subprocess.DEVNULL, stdout=slave, stderr=subprocess.PIPE, text=True,
            )
        finally:
            os.close(master)
            os.close(slave)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("stdout is a terminal", proc.stderr)
        self.assertIn("capture", proc.stderr)


class ConfirmEvidenceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def confirm(self, *extra: str) -> dict:
        base = write_records(self.tmp / "base.jsonl", [record()])
        cand = write_records(self.tmp / "cand.jsonl", [record(turns=(3, 5, 9))])
        out = self.tmp / "confirmation.json"
        proc = module("compare", "confirm", "--out", out, "--latency", LATENCY,
                      "--base-core", base, "--cand-core", cand, *LOOSE, *extra)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(out.read_text())

    def test_missing_heldout_evidence_is_not_confirmed(self):
        result = self.confirm()
        self.assertFalse(result["confirmed"])
        self.assertEqual(result["verdict"], "refuted")
        self.assertEqual(result["missing_evidence"], ["heldout", "private"])
        self.assertIn("no heldout evidence", result["reason"])
        self.assertIn("not confirmed", result["reason"])

    def test_empty_heldout_files_are_not_evidence(self):
        held = self.tmp / "held.jsonl"
        held.write_text("", encoding="utf-8")
        private = self.tmp / "private.jsonl"
        private.write_text("\n", encoding="utf-8")
        result = self.confirm("--base-held", held, "--cand-held", held,
                              "--base-private", private, "--cand-private", private)
        self.assertFalse(result["confirmed"])
        self.assertEqual(result["missing_evidence"], ["heldout", "private"])

    def test_heldout_and_private_evidence_on_both_sides_confirms(self):
        held_base = write_records(self.tmp / "held-base.jsonl", [record(names=("H1", "H2"), turns=(5, 7))])
        held_cand = write_records(self.tmp / "held-cand.jsonl", [record(names=("H1", "H2"), turns=(4, 6))])
        priv_base = write_records(self.tmp / "priv-base.jsonl", [record(names=("P1", "P2"), turns=(5, 7))])
        priv_cand = write_records(self.tmp / "priv-cand.jsonl", [record(names=("P1", "P2"), turns=(4, 6))])
        result = self.confirm("--base-held", held_base, "--cand-held", held_cand,
                              "--base-private", priv_base, "--cand-private", priv_cand)
        self.assertEqual(result["verdict"], "keep")
        self.assertTrue(result["confirmed"])
        self.assertEqual((result["heldout_pass_ok"], result["private_pass_ok"]), (True, True))
        self.assertNotIn("missing_evidence", result)

    def test_a_dropped_heldout_pass_rate_refutes(self):
        held_base = write_records(self.tmp / "held-base.jsonl", [record(names=("H1", "H2"))])
        held_fail = write_records(self.tmp / "held-fail.jsonl", [record(names=("H1", "H2"), fails=("H2",))])
        priv_base = write_records(self.tmp / "priv-base.jsonl", [record(names=("P1", "P2"))])
        priv_cand = write_records(self.tmp / "priv-cand.jsonl", [record(names=("P1", "P2"))])
        result = self.confirm("--base-held", held_base, "--cand-held", held_fail,
                              "--base-private", priv_base, "--cand-private", priv_cand)
        self.assertFalse(result["confirmed"])
        self.assertEqual(result["verdict"], "refuted")
        self.assertIn("the heldout pass rate dropped", result["reason"])


class ReportHeadlineTest(unittest.TestCase):
    def test_headline_names_the_behavioural_compound(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "report" / "experiments" / "001").mkdir(parents=True)
        (tmp / "report" / "experiments" / "002").mkdir(parents=True)
        (tmp / "session.json").write_text(json.dumps({
            "tag": "t", "root": "/r", "branch": "aae/t", "baseline_commit": "b", "best_commit": "k",
            "kept": 2, "exp_last": 2, "endpoint": {"label": "chutes", "model": "m", "latency": [1.89, 0.0067, 0.01]},
            "thresholds": {"max_ratio": 0.88, "min_wins": 0.75},
            "session_dir": str(tmp),
        }), encoding="utf-8")
        behavioural = {"exp": 1, "title": "B1 jobs", "class": "behavioural", "status": "keep", "ratio": 0.9,
                       "wins": 9, "tasks": 13, "reason": "cheaper"}
        design = {"exp": 2, "title": "B2 shape", "class": "design", "status": "keep", "reason": "gates green"}
        (tmp / "report" / "experiments" / "001" / "meta.json").write_text(json.dumps(behavioural), encoding="utf-8")
        (tmp / "report" / "experiments" / "002" / "meta.json").write_text(json.dumps(design), encoding="utf-8")
        proc = module("report", tmp)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = (tmp / "report" / "report.md").read_text()
        self.assertIn(
            "Behavioural keeps compound to **x0.900** suite model-seconds against the original baseline", text)
        self.assertIn("deterministic and design keeps do not move this number", text)
        self.assertNotIn("Suite model-seconds against the original baseline: **", text)
        svg = ET.parse(tmp / "report" / "trajectory.svg").getroot()
        texts = [node.text or "" for node in svg.iter() if node.tag.endswith("text")]
        self.assertTrue(texts and texts[0].startswith("suite model-seconds of the behavioural keeps"), texts[:1])
        email = module("report", tmp, "--email").stdout
        self.assertIn("Behavioural keeps compound to x0.900 suite model-seconds against the baseline", email)


if __name__ == "__main__":
    unittest.main()
