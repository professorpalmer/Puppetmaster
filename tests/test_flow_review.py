"""The page for the person who signs a flow run.

The page is built from the run record, the checkout and git. These tests use
a real git repository and fake workers that edit files in it.
"""
from __future__ import annotations

import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation

import json
import shutil
import subprocess
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from puppetmaster import collapse, decision_record, flow, flow_review
from puppetmaster.cli.commands_flow import flow_action
from puppetmaster.flow import JobNodeExecutor, NodeOutcome

HAS_GIT = shutil.which("git") is not None
CALLERS = ("a", "b", "c", "d", "e")


def git(cwd, *args):
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
           "GIT_CONFIG_NOSYSTEM": "1"}
    done = subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                           "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args],
                          capture_output=True, text=True, encoding="utf-8", env=env)
    if done.returncode != 0:
        raise AssertionError(done.stderr)
    return done.stdout


ITEM_GRAPH = {"entry": "build",
              "nodes": [{"id": "build", "kind": "agent", "task": "Rename in {{item.id}}.", "files": "{{item.files}}"},
                        {"id": "look", "kind": "judge", "task": "Review {{item.id}}.", "files": "{{item.files}}"},
                        {"id": "done", "kind": "end", "status": "pass"}],
              "edges": [{"from": "build", "to": "look", "when": "ok"}, {"from": "look", "to": "done", "when": "PASS"}]}


def graph(check=True):
    items = [{"id": "left", "files": ["units/a.py", "units/b.py", "units/c.py", "units/fresh.py"]},
             {"id": "right", "files": ["units/d.py", "units/e.py"]}]
    nodes = [{"id": "units", "kind": "map", "items": items, "concurrency": 2, "graph": ITEM_GRAPH}]
    edges = []
    if check:
        nodes.append({"id": "check", "kind": "shell", "command": "python -m unittest"})
        edges += [{"from": "units", "to": "check", "when": "ok"}, {"from": "check", "to": "done", "when": "ok"}]
    else:
        edges.append({"from": "units", "to": "done", "when": "ok"})
    nodes.append({"id": "done", "kind": "end", "status": "pass"})
    item_graph = dict(ITEM_GRAPH)
    if not check:
        item_graph = {**ITEM_GRAPH, "nodes": [ITEM_GRAPH["nodes"][0], ITEM_GRAPH["nodes"][2]],
                      "edges": [{"from": "build", "to": "done", "when": "ok"}]}
        nodes[0]["graph"] = item_graph
    return {"id": "rename-flow", "entry": "units", "defaults": {"adapter": "codex", "decisions": True},
            "nodes": nodes, "edges": edges}


@unittest.skipUnless(HAS_GIT, "git is not installed")
class ReviewTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name).resolve()
        self.state, self.work = root / "state", root / "work"
        self.state.mkdir()
        (self.work / "units").mkdir(parents=True)
        for name in CALLERS:
            self.put(f"units/{name}.py", "from core import old_name\n\n\ndef run():\n    return old_name(1)\n")
        self.put("units/missed.py", "from core import old_name\nold_name_count = 2\n")
        self.put("notes.txt", "v1\n")
        self.put("stray.py", "x = 1\n")
        self.put(".gitignore", "*.log\n")
        git(self.work, "init", "-q", ".")
        git(self.work, "add", "-A")
        git(self.work, "commit", "-q", "-m", "base")
        self.put("notes.txt", "v2\n")

    def put(self, rel, text):
        path = self.work / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def rename(self, rel):
        self.put(rel, (self.work / rel).read_text(encoding="utf-8").replace("old_name", "new_name"))

    def execute(self, node, run, prev):
        key = run.state.get("key")
        if node["kind"] == "shell":
            return NodeOutcome(ok=True, output="OK")
        files = run.state["item"]["files"]
        if node["kind"] == "judge":
            scope = flow.render_files(node.get("files"), run, prev)
            outcome = NodeOutcome(ok=True, verdict="PASS", output="looks right")
            outcome.reviewed = {**flow._source_state(run.graph["cwd"], scope), "scope": scope}
            return outcome
        if key == "left":
            for name in ("a", "b", "c"):
                self.rename(f"units/{name}.py")
            self.put("units/fresh.py", "def helper():\n    return 3\n")
            self.put("build.log", "ignored\n")
            block = [{"choice": "fresh.py is a public module", "reason": "Two callers need it.",
                      "scope": "interface", "files": ["units/fresh.py"]}]
        else:
            self.rename("units/d.py")
            self.put("units/e.py", "from core import new_name\n\n\ndef run():\n    return new_name(1) + 1\n")
            self.put("stray.py", "x = 2\n")
            block = [{"choice": "e adds one to the result", "reason": "The caller wants it.",
                      "scope": "local", "files": ["units/e.py"]}]
        text = "DECISIONS:\n" + json.dumps(block) + "\nVERDICT: PASS - ok"
        return NodeOutcome(ok=True, verdict="PASS", output="built", files=files,
                           decisions=decision_record.record(decision_record.parse(text), files))

    def walk(self, check=True):
        def spawn(state_dir, run_id):
            thread = threading.Thread(target=flow.walk, args=(state_dir, run_id), kwargs={"execute": self.execute})
            thread.start()
            self.addCleanup(thread.join, 10)

        executor = JobNodeExecutor(self.state, spawn=spawn, poll_seconds=0.02)

        def route(node, run, prev):
            return executor(node, run, prev) if node["kind"] == "map" else self.execute(node, run, prev)

        run = flow.new_run(self.state, graph(check), "Rename old_name to new_name.", cwd=str(self.work))
        run = flow.walk(self.state, run.run_id, execute=route)
        self.assertEqual(run.status, "done", run.reason)
        return run

    def kinds(self, report):
        return [gap["kind"] for gap in report["not_verified"]]

    def test_a_top_run_records_its_base_and_an_item_run_does_not(self):
        run = self.walk()
        self.assertEqual(run.base["commit"], git(self.work, "rev-parse", "HEAD").strip())
        self.assertEqual((run.base["dirty"], run.base["dirty_omitted"]), (["notes.txt"], 0))
        child = flow.load_run(self.state, run.results["units"]["items"]["left"]["run_id"])
        self.assertIsNone(child.base)

    def test_the_diff_is_one_pattern_and_the_hunks_outside_it(self):
        report = flow_review.build(self.state, self.walk())
        changes = report["changes"]
        self.assertEqual(changes["patterns"][0]["signature"], [{"old": "old_name", "new": "new_name"}])
        self.assertEqual(changes["patterns"][0]["instances"], 9)
        outside = sorted({hunk["path"] for hunk in changes["deviations"]})
        self.assertEqual(outside, ["notes.txt", "stray.py", "units/e.py", "units/fresh.py"])
        self.assertNotIn("build.log", [row["path"] for row in report["files"]])
        self.assertEqual(report["counts"]["review_units"],
                         report["counts"]["decisions"] + len(changes["deviations"]) + 1)

    def test_the_page_names_each_place_that_still_has_the_old_name(self):
        report = flow_review.build(self.state, self.walk())
        places = report["changes"]["patterns"][0]["leftovers"]
        self.assertEqual([(place["path"], place["line"]) for place in places], [("units/missed.py", 1)])
        detail = next(gap["detail"] for gap in report["not_verified"] if gap["kind"] == "old_name_remains")
        self.assertEqual(detail, "pattern p1 replaces `old_name`, and 1 place still have it: `units/missed.py:1`")

    def test_the_gaps_name_a_stray_change_and_a_file_that_was_changed_before(self):
        report = flow_review.build(self.state, self.walk())
        details = {gap["kind"]: gap["detail"] for gap in report["not_verified"]}
        self.assertEqual(details["change_without_worker"], "no worker reported a change to: `stray.py`")
        self.assertIn("`notes.txt`", details["changed_before_run"])
        self.assertNotIn("no_check_after_build", details)
        self.assertNotIn("stale_review", details)

    def test_a_builder_with_no_check_after_it_is_a_gap(self):
        report = flow_review.build(self.state, self.walk(check=False))
        gaps = [gap["detail"] for gap in report["not_verified"] if gap["kind"] == "no_check_after_build"]
        self.assertEqual(gaps, ["agent `left/build` has no shell or judge node after it",
                                "agent `right/build` has no shell or judge node after it"])

    def test_a_file_that_changed_after_its_review_is_a_gap(self):
        run = self.walk()
        self.put("units/e.py", (self.work / "units/e.py").read_text(encoding="utf-8") + "# late\n")
        report = flow_review.build(self.state, run)
        self.assertIn({"kind": "stale_review", "detail": "judge `right/look`: files changed after its PASS"},
                      report["not_verified"])

    def test_the_read_order_is_wide_decision_then_stray_change_then_size(self):
        report = flow_review.build(self.state, self.walk())
        order = [entry["path"] for entry in report["read_first"]]
        self.assertEqual(order, ["units/fresh.py", "stray.py", "units/e.py", "notes.txt"])
        self.assertIn("it had changes before the run started", report["read_first"][3]["reasons"])
        self.assertEqual(report["read_first"][0]["reasons"][0], "decision [interface]: fresh.py is a public module")
        self.assertIn("no worker reported a change to this file", report["read_first"][1]["reasons"])
        for path in ("units/a.py", "units/d.py"):
            self.assertNotIn(path, order)

    def test_the_command_writes_the_page_and_returns_the_compact_view(self):
        run = self.walk()
        body, code = flow_action(self.state, "review", {"run_id": run.run_id})
        self.assertEqual(code, 0)
        page = Path(body["page"]).read_text(encoding="utf-8")
        marks = ["## Not verified", "## Read first", "## Decisions to review: 2", "## Deviations",
                 "## Patterns", "Still has the old name (1 places):", "## Evidence",
                 "- shell `check`: ok. Run again: `python -m unittest`"]
        positions = [page.index(mark) for mark in marks]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(json.loads(Path(body["report"]).read_text(encoding="utf-8"))["counts"], body["counts"])
        self.assertEqual(body["read_first"][0]["path"], "units/fresh.py")
        self.assertTrue(all(isinstance(gap, str) for gap in body["not_verified"]))

    def page(self, run):
        return flow_action(self.state, "review", {"run_id": run.run_id})[0]

    def test_a_verdict_is_for_the_content_of_the_page(self):
        run = self.walk()
        with self.assertRaisesRegex(ValueError, "no review page"):
            flow_action(self.state, "signoff", {"run_id": run.run_id, "verdict": "approve"})
        first = self.page(run)
        self.assertEqual(first["signoff"], {"state": "none"})
        body, _ = flow_action(self.state, "signoff", {"run_id": run.run_id, "verdict": "approve", "note": "read it"})
        record = body["signoff"]
        self.assertEqual((record["state"], record["verdict"], record["note"]), ("current", "approve", "read it"))
        self.assertTrue(record["by"].startswith("cli:"))
        self.assertEqual(record["review_units"], first["counts"]["review_units"])
        self.assertGreaterEqual(record["seconds_since_page"], 0)
        self.assertEqual(self.page(run)["signoff"]["state"], "current")
        self.assertIn("Sign-off: **approve by cli:", Path(first["page"]).read_text(encoding="utf-8"))

    def test_a_change_after_the_page_refuses_the_verdict_and_makes_an_old_verdict_stale(self):
        run = self.walk()
        self.page(run)
        flow_action(self.state, "signoff", {"run_id": run.run_id, "verdict": "approve"})
        self.put("units/a.py", (self.work / "units/a.py").read_text(encoding="utf-8") + "# after the page\n")
        with self.assertRaisesRegex(ValueError, "changed after the page was written"):
            flow_action(self.state, "signoff", {"run_id": run.run_id, "verdict": "approve"})
        again = self.page(run)
        self.assertEqual(again["signoff"]["state"], "stale")
        self.assertIn("Sign-off: **not current**", Path(again["page"]).read_text(encoding="utf-8"))
        body, _ = flow_action(self.state, "signoff", {"run_id": run.run_id, "verdict": "reject"})
        self.assertEqual(body["signoff"]["verdict"], "reject")
        history = json.loads((Path(again["page"]).parent / "signoff.json").read_text(encoding="utf-8"))
        self.assertEqual([entry["verdict"] for entry in history], ["approve", "reject"])

    def test_a_new_file_after_the_page_also_refuses_the_verdict(self):
        run = self.walk()
        self.page(run)
        self.put("units/later.py", "x = 1\n")
        with self.assertRaisesRegex(ValueError, "changed after the page was written"):
            flow_action(self.state, "signoff", {"run_id": run.run_id, "verdict": "approve"})

    def test_an_agent_and_a_worker_cannot_sign(self):
        run = self.walk()
        self.page(run)
        with self.assertRaisesRegex(ValueError, "the person's own"):
            flow_action(self.state, "signoff", {"run_id": run.run_id, "verdict": "approve", "answered_via": "mcp"})
        os.environ["PUPPETMASTER_WORKER"] = "1"
        self.addCleanup(os.environ.pop, "PUPPETMASTER_WORKER", None)
        with self.assertRaisesRegex(ValueError, "worker cannot sign"):
            flow_action(self.state, "signoff", {"run_id": run.run_id, "verdict": "approve"})
        os.environ.pop("PUPPETMASTER_WORKER", None)
        with self.assertRaisesRegex(ValueError, "verdict must be"):
            flow_action(self.state, "signoff", {"run_id": run.run_id, "verdict": "maybe"})

    def test_a_follow_up_run_reads_its_diff_from_the_base_of_the_first_run(self):
        first = self.walk()
        self.put("pilot.py", "y = 1\n")
        again = flow.new_run(self.state, graph(), "One more change.", cwd=str(self.work), continue_from=first.run_id)
        self.assertEqual(again.base, first.base)
        again.status = "done"
        for item in again.results["units"]["items"].values():
            item["files"] = []
        flow.save_run(self.state, again)
        report = flow_review.build(self.state, again)
        earlier = [gap["detail"] for gap in report["not_verified"] if gap["kind"] == "result_from_earlier_run"]
        self.assertEqual(earlier, [
            f"map `units` did not run in this run; its result (PASS) is from {first.run_id}",
            f"shell `check` did not run in this run; its result (ok) is from {first.run_id}"])
        self.assertIn(f"- shell `check`: ok in {first.run_id}, did not run in this run. Run again: "
                      "`python -m unittest`", flow_review.render_markdown(report))
        stray = [gap["detail"] for gap in report["not_verified"] if gap["kind"] == "change_without_worker"]
        self.assertEqual(stray, ["no worker reported a change to: `pilot.py`, `stray.py`"])
        row = next(entry for entry in report["files"] if entry["path"] == "units/a.py")
        self.assertIn(f"left/build ({first.run_id})", row["workers"])

    def test_a_follow_up_run_after_a_commit_has_its_own_base(self):
        first = self.walk()
        git(self.work, "add", "-A")
        git(self.work, "commit", "-q", "-m", "first run")
        again = flow.new_run(self.state, graph(), "One more change.", cwd=str(self.work), continue_from=first.run_id)
        self.assertNotEqual(again.base["commit"], first.base["commit"])
        self.assertEqual(again.base["dirty"], [])

    def test_a_map_item_run_is_refused(self):
        run = self.walk()
        child = run.results["units"]["items"]["left"]["run_id"]
        with self.assertRaisesRegex(ValueError, "map item run"):
            flow_action(self.state, "review", {"run_id": child})

    def test_a_run_with_no_base_says_that_it_has_no_diff(self):
        run = self.walk()
        run.base = None
        flow.save_run(self.state, run)
        report = flow_review.build(self.state, flow.load_run(self.state, run.run_id))
        self.page(run)
        with self.assertRaisesRegex(ValueError, "no content to sign"):
            flow_action(self.state, "signoff", {"run_id": run.run_id, "verdict": "approve"})
        self.assertIsNone(report["changes"])
        self.assertIn("no_diff", self.kinds(report))
        self.assertIn("No diff is available", flow_review.render_markdown(report))


class NoGitTests(unittest.TestCase):
    def test_a_checkout_that_is_not_a_repository_has_no_base(self):
        with TemporaryDirectory() as tmp:
            self.assertIsNone(flow._checkout_base(tmp))


@unittest.skipUnless(HAS_GIT, "git is not installed")
class WorkTreeDiffTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.work = Path(self._tmp.name).resolve()
        (self.work / "pkg").mkdir()
        for name in ("a", "b", "c"):
            (self.work / "pkg" / f"{name}.py").write_text("value = get_price(2)\n", encoding="utf-8")
        (self.work / "pkg" / "keep.py").write_text("get_price_now = get_price(1)\n", encoding="utf-8")
        (self.work / ".gitignore").write_text("*.log\n", encoding="utf-8")
        git(self.work, "init", "-q", ".")
        git(self.work, "add", "-A")
        git(self.work, "commit", "-q", "-m", "base")
        for name in ("a", "b", "c"):
            (self.work / "pkg" / f"{name}.py").write_text("value = price_of(2)\n", encoding="utf-8")
        (self.work / "pkg" / "new file.py").write_text("extra = get_price(3)\n", encoding="utf-8")
        (self.work / "run.log").write_text("noise\n", encoding="utf-8")

    def test_a_new_file_is_in_the_diff_and_an_ignored_file_is_not(self):
        paths = {hunk.path for hunk in collapse.parse_diff(collapse.git_diff(str(self.work)))}
        self.assertEqual(paths, {"pkg/a.py", "pkg/b.py", "pkg/c.py", "pkg/new file.py"})

    def test_paths_are_from_the_repository_root_when_the_command_runs_in_a_folder(self):
        paths = {hunk.path for hunk in collapse.parse_diff(collapse.git_diff(str(self.work / "pkg")))}
        self.assertEqual(paths, {"pkg/a.py", "pkg/b.py", "pkg/c.py", "pkg/new file.py"})

    def test_the_search_is_for_the_whole_word_and_reads_new_files(self):
        report = collapse.collapse(collapse.parse_diff(collapse.git_diff(str(self.work))))
        collapse.add_leftovers(report, str(self.work))
        places = report["patterns"][0]["leftovers"]
        self.assertEqual([(place["path"], place["line"]) for place in places],
                         [("pkg/keep.py", 1), ("pkg/new file.py", 1)])
        self.assertEqual(report["patterns"][0]["leftovers_omitted"], 0)

    def test_a_pattern_that_is_not_one_name_has_no_search(self):
        report = {"patterns": [{"signature": [{"old": "a . b", "new": "c"}]},
                               {"signature": [{"old": "x", "new": "y"}, {"old": "p", "new": "q"}]},
                               {"signature": [{"old": "gone", "new": ""}]}]}
        collapse.add_leftovers(report, str(self.work))
        self.assertTrue(all("leftovers" not in pattern for pattern in report["patterns"]))

    def test_the_limit_counts_the_places_that_are_not_shown(self):
        report = collapse.collapse(collapse.parse_diff(collapse.git_diff(str(self.work))))
        collapse.add_leftovers(report, str(self.work), limit=1)
        self.assertEqual((len(report["patterns"][0]["leftovers"]), report["patterns"][0]["leftovers_omitted"]), (1, 1))


if __name__ == "__main__":
    unittest.main()
