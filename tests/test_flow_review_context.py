"""Builders see their gates; judges see what changed and which unit reviews hold.

Codex R138: every cold repair visit followed a review FAIL on a criterion the
builder could have checked itself, each re-review read every view again, and
the world review read all 144 regional views after 16 current unit reviews.
"""
from __future__ import annotations

import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation

from puppetmaster import flow
from puppetmaster.flow import JobNodeExecutor

from tests.test_flow_runtime import Base, agent, graph, judge



class ReviewDeltaTests(Base):
    def test_a_re_review_names_changed_and_unchanged_files(self):
        (self.work / "src").mkdir()
        for name in ("a.py", "b.py", "c.py"):
            (self.work / "src" / name).write_text("v1\n", encoding="utf-8")
        g = graph([agent("build", files=["src/*.py"]), judge("review")], [{"from": "build", "to": "review"}])
        run = flow.new_run(self.state, g, cwd=str(self.work))
        state = flow._source_state(str(self.work), ["src/*.py"])
        state["scope"] = ["src/*.py"]
        run.results["review"] = {"verdict": "FAIL", "reviewed": state}
        (self.work / "src" / "b.py").write_text("v2\n", encoding="utf-8")
        (self.work / "src" / "d.py").write_text("new\n", encoding="utf-8")
        node = run.graph["nodes"][1]
        text = JobNodeExecutor._delta(node, run, "", 2, "judge it", session={"run_id": "other"})
        self.assertIn("Changed since your last review: src/b.py, src/d.py.", text)
        self.assertIn("Unchanged since your last review: src/a.py, src/c.py.", text)
        self.assertTrue(text.endswith("judge it"))


class UnitEvidenceTests(Base):
    def world_run(self):
        (self.work / "regions").mkdir()
        (self.work / "regions" / "r0.py").write_text("v1\n", encoding="utf-8")
        (self.work / "regions" / "r1.py").write_text("v1\n", encoding="utf-8")
        g = graph([{"id": "groups", "kind": "map", "items": [{"id": "g0"}, {"id": "g1"}],
                    "graph": graph([agent("build", files=["regions/r{{index}}.py"])])},
                   judge("world", files=["regions/*.py"])], [{"from": "groups", "to": "world", "when": "ok"}])
        run = flow.new_run(self.state, g, cwd=str(self.work))
        items = {}
        for index in (0, 1):
            scope = [f"regions/r{index}.py"]
            state = flow._source_state(str(self.work), scope)
            items[f"g{index}"] = {"ok": True, "verdict": "PASS", "reviews": [
                {"node": "review", "verdict": "PASS",
                 "reviewed": {"digest": state["digest"], "count": state["count"], "scope": scope}}]}
        run.results["groups"] = {"items": items}
        return run

    def test_the_world_judge_sees_current_and_stale_unit_reviews(self):
        run = self.world_run()
        (self.work / "regions" / "r1.py").write_text("v2\n", encoding="utf-8")
        world = run.graph["nodes"][1]
        task = JobNodeExecutor(self.state)._spec("world", world, run, "", 1).instruction
        self.assertIn("- g0: review PASS on 1 files (regions/r0.py); current: no file changed since", task)
        self.assertIn("- g1: review PASS on 1 files (regions/r1.py); NOT current: files changed since", task)
        self.assertIn("how the units fit together", task)


if __name__ == "__main__":
    import unittest
    unittest.main()
