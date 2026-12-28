"""Nested job start is refused when PUPPETMASTER_WORKER=1."""
from __future__ import annotations

import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401

import io
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from puppetmaster.worker_fence import (
    WORKER_ENV,
    WORKER_VALUE,
    is_worker_process,
)


class WorkerFenceTests(unittest.TestCase):

    def test_cli_swarm_exits_2_inside_worker(self) -> None:
        from puppetmaster.cli import main

        with patch.dict(os.environ, {WORKER_ENV: WORKER_VALUE}, clear=False):
            self.assertTrue(is_worker_process())
            buf = io.StringIO()
            with redirect_stderr(buf):
                code = main(["swarm", "should not launch"])
        self.assertEqual(code, 2)
        self.assertIn("nested job start refused", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
