from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from puppetmaster import bakeoff

ARMS = ("solo", "swarm")


def build(root: Path, briefs: int = 8, failed: tuple = ()) -> None:
    for arm in ARMS:
        for index in range(briefs):
            brief = f"brief{index}"
            out = root / "arms" / arm / brief
            out.mkdir(parents=True)
            if (arm, brief) in failed:
                continue
            body = "\n".join(f"line {n} of output {index} variant {len(arm)}" for n in range(10))
            (out / "answer.txt").write_text(body + "\n", encoding="utf-8")
    (root / "briefs").mkdir()
    for index in range(briefs):
        (root / "briefs" / f"brief{index}.md").write_text(f"Write output {index}.\n", encoding="utf-8")


def judge(root: Path, pick, *, controls_ok: bool = True, why: str = "A is more complete.") -> None:
    """A scripted judge. ``pick(brief, order)`` returns an arm name or "tie"."""
    key = json.loads((root / "key.json").read_text(encoding="utf-8"))
    sealed = (root / "seal.txt").read_text(encoding="utf-8").strip()[:12]
    orders: dict = {}
    for folder_id, entry in sorted(key["folders"].items()):
        if entry["kind"] == "control-tie":
            winner = "tie" if controls_ok else "A"
        elif entry["kind"] == "control-bad":
            winner = entry["good"] if controls_ok else ("B" if entry["good"] == "A" else "A")
        else:
            order = orders.setdefault(entry["brief"], 0)
            orders[entry["brief"]] += 1
            arm = pick(entry["brief"], order)
            winner = "tie" if arm == "tie" else ("A" if entry["A"] == arm else "B")
        verdict = {"winner": winner, "why": why, "sealed": sealed}
        (root / "judge" / folder_id / "verdict.json").write_text(json.dumps(verdict), encoding="utf-8")



class BakeoffTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "b"
        self.root.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def test_report_table_keeps_a_pipe_in_a_brief_name_in_one_cell(self):
        report = {
            "subject": "s", "baseline": "b", "word": "not shown", "statement": "x", "briefs": 1,
            "decisive": 0, "wins": 0, "losses": 0, "ties": 1, "flips": 0, "splits": 0, "void": 0,
            "missing": 0, "failed_runs": [], "p_two_sided": 1.0, "controls": [], "seal": "h",
            "rule": {"min_decisive": 6, "alpha": 0.05}, "reasons": [],
            "pairs": [{"brief": "x|y\\", "outcome": "tie", "failed_runs": ["a|b"]}],
        }
        row = [line for line in bakeoff.report_markdown(report).splitlines() if line.startswith("| x")][0]
        self.assertEqual(row, "| x\\|y\\\\ | tie | a\\|b |")

    def test_key_tamper_is_refused(self):
        build(self.root)
        bakeoff.make_pairs(self.root, seed=1)
        judge(self.root, lambda brief, order: "swarm")
        key_path = self.root / "key.json"
        key = json.loads(key_path.read_text(encoding="utf-8"))
        first = next(f for f, e in sorted(key["folders"].items()) if e["kind"] == "pair")
        key["folders"][first]["A"], key["folders"][first]["B"] = key["folders"][first]["B"], key["folders"][first]["A"]
        key_path.write_text(json.dumps(key, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        with self.assertRaises(bakeoff.BakeoffError) as caught:
            bakeoff.score(self.root)
        self.assertIn("key hash changed", str(caught.exception))

    def test_ahead_case(self):
        build(self.root)
        bakeoff.make_pairs(self.root, seed=2)
        judge(self.root, lambda brief, order: "swarm" if brief != "brief7" else "tie")
        report = bakeoff.score(self.root, subject="swarm")
        self.assertEqual(report["word"], "ahead")
        self.assertEqual((report["wins"], report["decisive"], report["ties"]), (7, 7, 1))
        self.assertAlmostEqual(report["p_two_sided"], 0.015625)
        self.assertEqual(report["reasons"], [])
        behind = bakeoff.score(self.root, subject="solo")
        self.assertEqual(behind["word"], "behind")

    def test_both_order_rule_and_not_shown(self):
        build(self.root)
        bakeoff.make_pairs(self.root, seed=3)
        # Position bias: the judge always picks the arm in A. Every pair flips.
        key = json.loads((self.root / "key.json").read_text(encoding="utf-8"))

        def pick(brief, order):
            entries = sorted((f, e) for f, e in key["folders"].items()
                             if e["kind"] == "pair" and e["brief"] == brief)
            return entries[order][1]["A"]

        judge(self.root, pick)
        report = bakeoff.score(self.root)
        self.assertEqual(report["word"], "not shown")
        self.assertEqual(report["flips"], 8)
        self.assertEqual(report["decisive"], 0)
        self.assertEqual(report["briefs"], 8)
        self.assertTrue(any("decisive pairs" in r for r in report["reasons"]))

    def test_control_failure_withholds(self):
        build(self.root)
        bakeoff.make_pairs(self.root, seed=5)
        judge(self.root, lambda brief, order: "swarm", controls_ok=False)
        report = bakeoff.score(self.root, subject="swarm")
        self.assertEqual(report["word"], "not shown")
        self.assertIn("withheld", report["reasons"][0])
        self.assertTrue(any("control failed" in r for r in report["reasons"]))

    def test_void_verdicts(self):
        build(self.root)
        bakeoff.make_pairs(self.root, seed=7)
        judge(self.root, lambda brief, order: "swarm", why="The swarm output is better.")
        report = bakeoff.score(self.root, subject="swarm")
        self.assertEqual(report["word"], "not shown")
        self.assertTrue(any("why names an arm" in r for r in report["reasons"]))
        judge(self.root, lambda brief, order: "swarm")
        path = next((self.root / "judge").glob("*/verdict.json"))
        body = json.loads(path.read_text())
        body["sealed"] = "000000000000"
        path.write_text(json.dumps(body))
        report = bakeoff.score(self.root, subject="swarm")
        self.assertTrue(any("sealed value does not match" in r for r in report["reasons"]))


if __name__ == "__main__":
    unittest.main()
