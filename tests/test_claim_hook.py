"""Pilot claim hook: a pilot edit during a flow walk becomes a pilot claim."""
from __future__ import annotations

import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation

import io
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from puppetmaster import claim_hook, flow
from puppetmaster.flow import NodeOutcome
from puppetmaster.state import walking_runs_dir

GRAPH = {"id": "regions", "entry": "build", "defaults": {"adapter": "codex"},
         "nodes": [{"id": "build", "kind": "agent", "task": "build"}, {"id": "z", "kind": "end"}],
         "edges": [{"from": "build", "to": "z"}]}


def claude_write(path: Path, cwd: Path) -> dict:
    return {"hook_event_name": "PostToolUse", "tool_name": "Write", "cwd": str(cwd),
            "tool_input": {"file_path": str(path), "content": "x"}}


def codex_patch(cwd: Path, *names: str) -> dict:
    body = "\n".join(f"*** Add File: {name}\n+x" for name in names)
    return {"hook_event_name": "PostToolUse", "tool_name": "apply_patch", "cwd": str(cwd),
            "tool_input": {"command": f"*** Begin Patch\n{body}\n*** End Patch"}}


def hook(payload: dict, env=None) -> None:
    claim_hook.run(stdin=io.StringIO(json.dumps(payload)), env=env if env is not None else {})



class ClaimHookTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "state"
        self.repo = (Path(tmp.name) / "repo").resolve()
        (self.repo / ".git").mkdir(parents=True)
        self.outside = Path(tmp.name) / "elsewhere.py"

    def walk_with(self, during):
        """Walk one agent node; ``during`` runs while the node works (a pilot edit)."""
        run = flow.new_run(self.state, GRAPH, "goal", cwd=str(self.repo))

        def execute(node, current, prev):
            during(current)
            return NodeOutcome(ok=True, output="built")

        done = flow.walk(self.state, run.run_id, execute=execute)
        self.assertEqual(done.status, "done")
        return run.run_id

    def test_a_pilot_write_during_a_walk_is_claimed_and_the_index_is_cleared(self):
        def during(run):
            self.assertTrue((walking_runs_dir() / f"{run.run_id}.json").is_file())
            hook(claude_write(self.repo / "preview_world.py", self.repo))
            hook(codex_patch(self.repo, "preliminary-validation.json", "renders/integrated/top.png"))
            hook(claude_write(self.outside, self.repo))

        run_id = self.walk_with(during)
        self.assertEqual(flow.pilot_claims(self.state, run_id),
                         ["preliminary-validation.json", "preview_world.py", "renders/integrated/top.png"])
        self.assertFalse((walking_runs_dir() / f"{run_id}.json").exists())

    def test_a_worker_edit_is_never_claimed(self):
        def during(run):
            hook(claude_write(self.repo / "preview_world.py", self.repo), env={"PUPPETMASTER_WORKER": "1"})
            with patch.dict(os.environ, {"PUPPETMASTER_WORKER": "1"}):
                claim_hook.run(stdin=io.StringIO(json.dumps(claude_write(self.repo / "b.py", self.repo))))

        self.assertEqual(flow.pilot_claims(self.state, self.walk_with(during)), [])

    def test_bad_input_never_fails_the_host(self):
        self.assertEqual(claim_hook.run(stdin=io.StringIO("not json"), env={}), 0)
        self.assertEqual(claim_hook.run(stdin=io.StringIO("[]"), env={}), 0)


if __name__ == "__main__":
    unittest.main()
