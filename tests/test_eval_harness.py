"""Hermetic tests for the seeded-bug eval harness.

These exercise the harness plumbing -- materialize, apply, score, aggregate --
with fake ``apply_fn`` callables, so no model or network is involved. The
verification commands use ``sys.executable`` rather than a bare ``python`` so
they run regardless of how the CI host names its interpreter.
"""
import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from puppetmaster.eval_harness import (
    EvalCase,
    format_report,
    materialize_case,
    run_eval,
    score_case,
)

def _case() -> EvalCase:
    verify = (
        f'"{sys.executable}" -c "import calc; assert calc.add(2, 3) == 5; '
        'assert calc.add(-1, 1) == 0"'
    )
    return EvalCase(
        name="off_by_one_add",
        files={"calc.py": "def add(a, b):\n    return a - b\n"},
        task="Fix add to return the sum.",
        verify=verify,
        intended_files=["calc.py"],
    )

_FIXED = "def add(a, b):\n    return a + b\n"

class EvalHarnessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.work = Path(tempfile.mkdtemp(prefix="pmeval_test_"))
        self.addCleanup(lambda: shutil.rmtree(self.work, ignore_errors=True))

    def test_extra_file_marks_not_scoped(self) -> None:
        case = _case()
        repo = materialize_case(case, self.work)
        (repo / "calc.py").write_text(_FIXED, encoding="utf-8")
        (repo / "scratch.txt").write_text("stray\n", encoding="utf-8")
        result = score_case(case, repo)
        self.assertTrue(result.passed)
        self.assertFalse(result.touched_only_intended)

    def test_run_eval_mixed_pass_rate(self) -> None:
        cases = [_case(), _case()]
        cases[1].name = "second"

        def apply(repo: Path, case: EvalCase) -> None:
            # Fix only the first case; leave the second buggy.
            if case.name == "off_by_one_add":
                (repo / "calc.py").write_text(_FIXED, encoding="utf-8")

        report = run_eval(cases, apply, adapter="fake", model=None, workdir=self.work)
        self.assertEqual(report.total, 2)
        self.assertEqual(report.passed, 1)
        self.assertAlmostEqual(report.pass_rate, 0.5)
        rendered = format_report(report)
        self.assertIn("Pass rate: 1/2", rendered)


if __name__ == "__main__":
    unittest.main()
