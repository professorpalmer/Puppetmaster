from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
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


class SignTestTests(unittest.TestCase):
    def test_known_table_values(self):
        # Exact binomial two-sided values (p = 1/2).
        self.assertAlmostEqual(bakeoff.sign_test(6, 6), 0.03125)
        self.assertAlmostEqual(bakeoff.sign_test(0, 6), 0.03125)
        self.assertAlmostEqual(bakeoff.sign_test(5, 6), 0.21875)
        self.assertAlmostEqual(bakeoff.sign_test(9, 10), 0.021484375)
        self.assertAlmostEqual(bakeoff.sign_test(8, 10), 0.109375)
        self.assertAlmostEqual(bakeoff.sign_test(15, 20), 0.04138946533203125)
        self.assertAlmostEqual(bakeoff.sign_test(5, 10), 1.0)
        self.assertEqual(bakeoff.sign_test(0, 0), 1.0)
        self.assertGreater(bakeoff.sign_test(5, 5), 0.05)  # 0.0625

    def test_bad_input(self):
        with self.assertRaises(ValueError):
            bakeoff.sign_test(4, 3)


class BakeoffTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "b"
        self.root.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def test_pairs_layout_and_seal(self):
        build(self.root)
        summary = bakeoff.make_pairs(self.root, seed=1)
        key = json.loads((self.root / "key.json").read_text(encoding="utf-8"))
        kinds = [e["kind"] for e in key["folders"].values()]
        self.assertEqual(kinds.count("pair"), 16)
        self.assertEqual(kinds.count("control-tie"), 1)
        self.assertEqual(kinds.count("control-bad"), 2)
        self.assertEqual(summary["seal"], bakeoff.seal_of(self.root / "key.json"))
        self.assertEqual((self.root / "seal.txt").read_text().strip(), summary["seal"])
        for folder_id, entry in key["folders"].items():
            folder = self.root / "judge" / folder_id
            self.assertTrue((folder / "A").is_dir() and (folder / "B").is_dir())
            ask = (folder / "ask.md").read_text(encoding="utf-8")
            self.assertIn(summary["seal"][:12], ask)
            for arm in ARMS:
                self.assertNotIn(arm, folder_id)
                self.assertNotIn(arm, ask)
        for brief in {e["brief"] for e in key["folders"].values() if e["kind"] == "pair"}:
            orders = [(e["A"], e["B"]) for e in key["folders"].values()
                      if e["kind"] == "pair" and e["brief"] == brief]
            self.assertEqual(sorted(orders), [ARMS, ARMS[::-1]])
        tie = next(f for f, e in key["folders"].items() if e["kind"] == "control-tie")
        self.assertEqual((self.root / "judge" / tie / "A" / "answer.txt").read_text(),
                         (self.root / "judge" / tie / "B" / "answer.txt").read_text())
        for folder_id, entry in key["folders"].items():
            if entry["kind"] == "control-bad":
                bad = "B" if entry["good"] == "A" else "A"
                good_text = (self.root / "judge" / folder_id / entry["good"] / "answer.txt").read_text()
                bad_text = (self.root / "judge" / folder_id / bad / "answer.txt").read_text()
                self.assertLess(len(bad_text), len(good_text))

    def test_scan_reads_a_verdict_file_below_the_folder_root(self):
        folder = Path(self._tmp.name) / "g"
        (folder / "A" / "sub").mkdir(parents=True)
        (folder / "A" / "sub" / "verdict.json").write_text('{"by": "solo"}\n', encoding="utf-8")
        (folder / "verdict.json").write_text('{"why": "solo"}\n', encoding="utf-8")
        leaks = bakeoff.scan(folder, list(ARMS))
        files = [Path(leak["file"]).relative_to(folder).as_posix() for leak in leaks]
        self.assertEqual(files, ["A/sub/verdict.json"])

    def test_no_arm_names_match_nothing(self):
        self.assertFalse(bakeoff.names_arm("", []))
        self.assertFalse(bakeoff.names_arm("a b.", ["", ""]))

    def test_scan_reads_utf16_text(self):
        folder = Path(self._tmp.name) / "g"
        (folder / "A").mkdir(parents=True)
        (folder / "A" / "bom.txt").write_bytes("by the solo run\n".encode("utf-16"))
        (folder / "A" / "plain.txt").write_bytes("by the swarm run\n".encode("utf-16-be"))
        leaks = bakeoff.scan(folder, list(ARMS))
        self.assertEqual(sorted(Path(leak["file"]).name for leak in leaks), ["bom.txt", "plain.txt"])

    def test_scan_counts_lines_at_newlines_only(self):
        folder = Path(self._tmp.name) / "g"
        (folder / "A").mkdir(parents=True)
        (folder / "A" / "answer.txt").write_text("one\fpage\u2028two\nthe solo run\n", encoding="utf-8")
        leaks = bakeoff.scan(folder, list(ARMS))
        self.assertEqual([leak["line"] for leak in leaks], [2])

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

    def test_leak_scan_names_file_and_line(self):
        build(self.root)
        leaky = self.root / "arms" / "swarm" / "brief3" / "answer.txt"
        leaky.write_text("first\nmade by the SWARM arm\n", encoding="utf-8")
        with self.assertRaises(bakeoff.BakeoffError) as caught:
            bakeoff.make_pairs(self.root, seed=1)
        message = str(caught.exception)
        self.assertIn("answer.txt:2:", message)
        self.assertFalse((self.root / "judge").exists())
        self.assertFalse((self.root / "key.json").exists())
        folder = Path(self._tmp.name) / "f"
        (folder / "A").mkdir(parents=True)
        (folder / "A" / "x.md").write_text("ok\nsolo wrote this\n", encoding="utf-8")
        (folder / "solo_notes.txt").write_text("", encoding="utf-8")
        leaks = bakeoff.scan(folder, list(ARMS))
        self.assertIn(2, [leak["line"] for leak in leaks])
        self.assertIn(0, [leak["line"] for leak in leaks])
        # A longer word that holds the arm name is not a leak.
        (folder / "A" / "x.md").write_text("consolidate the soloist\n", encoding="utf-8")
        (folder / "solo_notes.txt").unlink()
        self.assertEqual(bakeoff.scan(folder, list(ARMS)), [])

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

    def test_five_of_five_is_not_shown(self):
        build(self.root)
        bakeoff.make_pairs(self.root, seed=4)
        judge(self.root, lambda brief, order: "swarm" if brief < "brief5" else "tie")
        report = bakeoff.score(self.root, subject="swarm")
        self.assertEqual(report["word"], "not shown")
        self.assertEqual(report["decisive"], 5)

    def test_control_failure_withholds(self):
        build(self.root)
        bakeoff.make_pairs(self.root, seed=5)
        judge(self.root, lambda brief, order: "swarm", controls_ok=False)
        report = bakeoff.score(self.root, subject="swarm")
        self.assertEqual(report["word"], "not shown")
        self.assertIn("withheld", report["reasons"][0])
        self.assertTrue(any("control failed" in r for r in report["reasons"]))

    def test_missing_verdict_withholds(self):
        build(self.root)
        bakeoff.make_pairs(self.root, seed=6)
        judge(self.root, lambda brief, order: "swarm")
        next((self.root / "judge").glob("*/verdict.json")).unlink()
        report = bakeoff.score(self.root, subject="swarm")
        self.assertEqual(report["word"], "not shown")
        self.assertIn("withheld", report["reasons"][0])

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

    def test_failed_runs_stay_in_count(self):
        build(self.root, failed=(("solo", "brief0"), ("solo", "brief1")))
        summary = bakeoff.make_pairs(self.root, seed=8)
        self.assertEqual(sorted(summary["failed_runs"]), ["brief0", "brief1"])
        key = json.loads((self.root / "key.json").read_text(encoding="utf-8"))
        folder = next(f for f, e in key["folders"].items() if e["brief"] == "brief0" and e["kind"] == "pair")
        side = "A" if key["folders"][folder]["A"] == "solo" else "B"
        self.assertTrue((self.root / "judge" / folder / side / bakeoff.NO_OUTPUT_FILE).is_file())
        judge(self.root, lambda brief, order: "swarm")
        report = bakeoff.score(self.root, subject="swarm")
        self.assertEqual(report["briefs"], 8)
        self.assertEqual(report["wins"], 8)

    def test_cli_exit_codes_and_report_files(self):
        from puppetmaster.cli import main

        build(self.root)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(["bakeoff", "pairs", str(self.root), "--seed", "9"]), 0)
        self.assertIn("seal: ", err.getvalue())
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(main(["bakeoff", "pairs", str(self.root)]), 2)  # exists
            self.assertEqual(main(["bakeoff", "scan", str(self.root)]), 0)
        judge(self.root, lambda brief, order: "tie")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(["bakeoff", "score", str(self.root)]), 2)
        self.assertTrue((self.root / "report.json").is_file())
        self.assertIn("not shown", (self.root / "report.md").read_text(encoding="utf-8"))
        judge(self.root, lambda brief, order: "solo")
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["bakeoff", "score", str(self.root), "--subject", "solo"]), 0)
        self.assertIn("ahead", out.getvalue())
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(main(["bakeoff", "score", str(self.root), "--seal", "ab" * 32]), 2)


if __name__ == "__main__":
    unittest.main()
