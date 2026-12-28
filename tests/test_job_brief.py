"""Job-level shared CodeGraph / repo brief (cross-worker identical prefix)."""
from __future__ import annotations

import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from puppetmaster.adapters._prompts import (
    TASK_INSTRUCTION_HEADER,
    build_implement_prompt,
    with_job_brief,
)
from puppetmaster.job_brief import (
    JOB_BRIEF_SECTION_HEADER,
    read_job_brief,
    write_job_brief,
)
from puppetmaster.models import Task


class JobBriefInjectionTests(unittest.TestCase):
    def test_sibling_tasks_receive_identical_brief_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "lib.py").write_text("def f(): pass\n", encoding="utf-8")
            job_dir = root / "jobs" / "shared-job"
            with mock.patch(
                "puppetmaster.codegraph.codegraph_context",
                return_value="lib.py:1 -> f()",
            ):
                written = write_job_brief(job_dir, "map the library", root)
            self.assertIsNotNone(written)
            brief_bytes = read_job_brief(job_dir)
            self.assertTrue(brief_bytes)
            self.assertIn(JOB_BRIEF_SECTION_HEADER, brief_bytes)

            def assemble(instruction: str) -> str:
                task = Task(
                    job_id="shared-job",
                    role="implement",
                    instruction=instruction,
                    payload={"job_brief": brief_bytes, "cwd": str(root)},
                )
                return with_job_brief(build_implement_prompt(instruction), task)

            prompt_a = assemble("Implement feature A")
            prompt_b = assemble("Implement feature B")

        self.assertIn(brief_bytes.strip(), prompt_a)
        self.assertIn(brief_bytes.strip(), prompt_b)
        # Identical brief segment appears before each task's divergent instruction.
        idx_a = prompt_a.index(JOB_BRIEF_SECTION_HEADER)
        idx_b = prompt_b.index(JOB_BRIEF_SECTION_HEADER)
        end_a = prompt_a.index(TASK_INSTRUCTION_HEADER)
        end_b = prompt_b.index(TASK_INSTRUCTION_HEADER)
        self.assertEqual(prompt_a[idx_a:end_a], prompt_b[idx_b:end_b])


if __name__ == "__main__":
    unittest.main()
