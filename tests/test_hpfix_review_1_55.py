"""Fixes from the audit of the 1.55.0 changes. Each test fails on the code before its fix."""
from __future__ import annotations

import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation

import contextlib
import io
import shutil
import subprocess
import types
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from puppetmaster import collapse, decision_record, flow, flow_review
from puppetmaster.models import ArtifactType, JobStatus, TaskStatus

HAS_GIT = shutil.which("git") is not None


def git(cwd, *args):
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    done = subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                           "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args],
                          capture_output=True, text=True, encoding="utf-8", env=env)
    if done.returncode != 0:
        raise AssertionError(done.stderr)
    return done.stdout


def hunk(removed, added, path="a.py", line=1):
    return collapse.Hunk(path, line, tuple(removed), tuple(added))


class CollapseTests(unittest.TestCase):
    def test_a_number_does_not_take_the_name_after_its_dot(self):
        first = collapse.signature(hunk(["x = self.0.name"], ["x = self.0.label"]))
        second = collapse.signature(hunk(["y = self.1.name"], ["y = self.1.label"]))
        self.assertEqual(first, (("name", "label"),))
        self.assertEqual(first, second)
        self.assertEqual(collapse._tokens(("v = 1.5e3 + 0x1F",))[1:], ["v", "=", "1.5e3", "+", "0x1F"])

    def test_a_space_at_the_end_of_a_file_name_stays(self):
        self.assertEqual(collapse._header_path("a/name \t"), "name ")
        self.assertEqual(collapse._header_path("b/plain.py"), "plain.py")

    def test_a_hunk_that_moves_only_some_of_its_lines_is_not_in_the_pattern_of_a_full_move(self):
        full = [hunk(["    a = old(1)", "    b = old(2)"], ["a = new(1)", "b = new(2)"], line=n) for n in (1, 9, 17)]
        partial = hunk(["    a = old(1)", "    b = old(2)"], ["a = new(1)", "    b = new(2)"], "moved.py")
        self.assertIn(collapse.PARTIAL_INDENT, collapse.signature(partial))
        self.assertNotIn(collapse.PARTIAL_INDENT, collapse.signature(full[0]))
        report = collapse.collapse([*full, partial])
        self.assertEqual([entry["path"] for entry in report["deviations"]], ["moved.py"])
        self.assertEqual(report["patterns"][0]["instances"], 3)

    def test_the_old_name_of_a_pattern_is_not_the_cut_display_text(self):
        long_name = "n" * (collapse.DISPLAY_LIMIT + 50)
        hunks = [hunk([f"x = {long_name}"], ["x = short"], line=n) for n in (1, 2, 3)]
        pattern = collapse.collapse(hunks)["patterns"][0]
        self.assertEqual(pattern["old_name"], long_name)
        self.assertTrue(pattern["signature"][0]["old"].endswith(" ..."))
        two = collapse.collapse([hunk(["a . b"], ["c"], line=n) for n in (1, 2, 3)])["patterns"][0]
        self.assertIsNone(two["old_name"])

    @unittest.skipUnless(HAS_GIT, "git is not installed")
    def test_the_search_for_the_old_name_is_of_the_whole_repository(self):
        with TemporaryDirectory() as tmp:
            work = Path(tmp).resolve()
            (work / "sub").mkdir()
            for name in ("a", "b", "c"):
                (work / "sub" / f"{name}.py").write_text("v = old_name(1)\n", encoding="utf-8")
            (work / "top.py").write_text("w = old_name(2)\n", encoding="utf-8")
            git(work, "init", "-q", ".")
            git(work, "add", "-A")
            git(work, "commit", "-q", "-m", "base")
            for name in ("a", "b", "c"):
                (work / "sub" / f"{name}.py").write_text("v = new_name(1)\n", encoding="utf-8")
            sub = str(work / "sub")
            report = collapse.add_leftovers(collapse.collapse(collapse.parse_diff(collapse.git_diff(sub))), sub)
            self.assertEqual([(place["path"], place["line"]) for place in report["patterns"][0]["leftovers"]],
                             [("top.py", 1)])


    def test_a_pattern_that_only_removes_a_name_has_no_old_name(self):
        removed = [hunk(["x = 1", "foo"], ["x = 1"], line=n) for n in (1, 2, 3)]
        self.assertIsNone(collapse.collapse(removed)["patterns"][0]["old_name"])

    def test_a_line_that_is_only_removed_or_only_added_did_not_move(self):
        removed = collapse.signature(hunk(["x = 1", "y = 2"], ["x = 1"]))
        added = collapse.signature(hunk(["x = 1"], ["x = 1", "y = 2"]))
        self.assertNotIn(collapse.PARTIAL_INDENT, removed)
        self.assertNotIn(collapse.PARTIAL_INDENT, added)

    @unittest.skipUnless(HAS_GIT, "git is not installed")
    def test_a_form_feed_in_a_line_does_not_cut_the_text_of_a_place(self):
        with TemporaryDirectory() as tmp:
            work = Path(tmp).resolve()
            for name in ("a", "b", "c"):
                (work / f"{name}.py").write_text("v = old_name(1)\n", encoding="utf-8")
            (work / "left.py").write_text("x = 1\x0c old_name(2)\n", encoding="utf-8")
            git(work, "init", "-q", ".")
            git(work, "add", "-A")
            git(work, "commit", "-q", "-m", "base")
            for name in ("a", "b", "c"):
                (work / f"{name}.py").write_text("v = new_name(1)\n", encoding="utf-8")
            report = collapse.add_leftovers(collapse.collapse(collapse.parse_diff(collapse.git_diff(str(work)))),
                                            str(work))
            self.assertEqual(report["patterns"][0]["leftovers"],
                             [{"path": "left.py", "line": 1, "text": "x = 1\x0c old_name(2)"}])

    @unittest.skipUnless(HAS_GIT, "git is not installed")
    def test_a_carriage_return_in_a_line_does_not_cut_the_text_of_a_place(self):
        with TemporaryDirectory() as tmp:
            work = Path(tmp).resolve()
            for name in ("a", "c", "d"):
                (work / f"{name}.py").write_text("v = old_name(1)\n", encoding="utf-8")
            (work / "b.py").write_bytes(b"# note\r old_name(2)\n")
            git(work, "init", "-q", ".")
            git(work, "add", "-A")
            git(work, "commit", "-q", "-m", "base")
            for name in ("a", "c", "d"):
                (work / f"{name}.py").write_text("v = new_name(1)\n", encoding="utf-8")
            report = collapse.add_leftovers(collapse.collapse(collapse.parse_diff(collapse.git_diff(str(work)))),
                                            str(work))
            self.assertEqual(report["patterns"][0]["leftovers"],
                             [{"path": "b.py", "line": 1, "text": "# note\r old_name(2)"}])
            self.assertIn("- b.py:1: `# note\\r old_name(2)`\n", collapse.render_markdown(report))

    @unittest.skipUnless(HAS_GIT, "git is not installed")
    def test_a_staged_rename_lists_the_old_path_and_the_new_path(self):
        with TemporaryDirectory() as tmp:
            work = Path(tmp).resolve()
            (work / "old.txt").write_text("text\n" * 20, encoding="utf-8")
            git(work, "init", "-q", ".")
            git(work, "add", "-A")
            git(work, "commit", "-q", "-m", "base")
            git(work, "mv", "old.txt", "new.txt")
            self.assertEqual(collapse.changed_paths(str(work)), ["new.txt", "old.txt"])
            paths = sorted({entry.path for entry in collapse.parse_diff(collapse.git_diff(str(work)))})
            self.assertEqual(paths, ["new.txt", "old.txt"])

    @unittest.skipUnless(HAS_GIT, "git is not installed")
    def test_git_output_keeps_each_carriage_return(self):
        with TemporaryDirectory() as tmp:
            work = Path(tmp).resolve()
            (work / "crlf.txt").write_bytes(b"a\r\n")
            (work / "mid.txt").write_bytes(b"a\rb\n")
            git(work, "init", "-q", ".")
            git(work, "add", "-A")
            git(work, "commit", "-q", "-m", "base")
            (work / "crlf.txt").write_bytes(b"a\n")
            (work / "mid.txt").write_bytes(b"a\rc\n")
            text = collapse.git_diff(str(work))
            self.assertIn("\n-a\r\n+a\n", text)
            self.assertIn("\n-a\rb\n+a\rc\n", text)
            hunks = {entry.path: entry for entry in collapse.parse_diff(text)}
            self.assertEqual((hunks["mid.txt"].removed, hunks["mid.txt"].added), (("a\rb",), ("a\rc",)))
            if sys.platform != "win32":
                (work / "a\rb.txt").write_text("x\n", encoding="utf-8")
                self.assertIn("a\rb.txt", collapse.changed_paths(str(work)))

    @unittest.skipUnless(HAS_GIT, "git is not installed")
    def test_a_longer_unicode_name_does_not_still_have_the_old_name(self):
        with TemporaryDirectory() as tmp:
            work = Path(tmp).resolve()
            for name in ("a", "b", "c"):
                (work / f"{name}.py").write_text("v = café(1)\n", encoding="utf-8")
            (work / "other.py").write_text("w = caféé(2)\nz = café(3)\n", encoding="utf-8")
            git(work, "init", "-q", ".")
            git(work, "add", "-A")
            git(work, "commit", "-q", "-m", "base")
            for name in ("a", "b", "c"):
                (work / f"{name}.py").write_text("v = coffee(1)\n", encoding="utf-8")
            report = collapse.add_leftovers(collapse.collapse(collapse.parse_diff(collapse.git_diff(str(work)))),
                                            str(work))
            self.assertEqual([(place["path"], place["line"]) for place in report["patterns"][0]["leftovers"]],
                             [("other.py", 2)])

    @unittest.skipUnless(HAS_GIT and sys.platform != "win32", "needs git and a newline in a file name")
    def test_a_file_name_with_a_newline_is_the_path_of_its_place(self):
        with TemporaryDirectory() as tmp:
            work = Path(tmp).resolve()
            for name in ("a", "b", "c"):
                (work / f"m{name}.py").write_text("v = old_name(1)\n", encoding="utf-8")
            (work / "a\nb.py").write_text("y = old_name(2)\nz = 3\nw = old_name(4)\n", encoding="utf-8")
            (work / "z.py").write_text("q = old_name(5)\n", encoding="utf-8")
            git(work, "init", "-q", ".")
            git(work, "add", "-A")
            git(work, "commit", "-q", "-m", "base")
            for name in ("a", "b", "c"):
                (work / f"m{name}.py").write_text("v = new_name(1)\n", encoding="utf-8")
            report = collapse.add_leftovers(collapse.collapse(collapse.parse_diff(collapse.git_diff(str(work)))),
                                            str(work))
            self.assertEqual([(place["path"], place["line"], place["text"]) for place in report["patterns"][0]["leftovers"]],
                             [("a\nb.py", 1, "y = old_name(2)"), ("a\nb.py", 3, "w = old_name(4)"),
                              ("z.py", 1, "q = old_name(5)")])

    @unittest.skipUnless(HAS_GIT, "git is not installed")
    def test_a_changed_file_with_no_hunk_is_a_changed_path(self):
        with TemporaryDirectory() as tmp:
            work = Path(tmp).resolve()
            (work / "kept.py").write_text("a = 1\n", encoding="utf-8")
            (work / "gone.txt").write_text("", encoding="utf-8")
            git(work, "init", "-q", ".")
            git(work, "add", "-A")
            git(work, "commit", "-q", "-m", "base")
            (work / "sub").mkdir()
            (work / "sub" / "empty.txt").write_text("", encoding="utf-8")
            (work / "kept.py").write_text("a = 2\n", encoding="utf-8")
            (work / "gone.txt").unlink()
            self.assertEqual(collapse.changed_paths(str(work / "sub")), ["gone.txt", "kept.py", "sub/empty.txt"])


class DecisionRecordTests(unittest.TestCase):
    def block(self, **fields):
        import json

        return decision_record.parse("DECISIONS:\n" + json.dumps([{"choice": "c", **fields}]))

    def test_a_file_name_keeps_its_spaces_and_its_length(self):
        names = ["my  file.py", "tab\tname.py", "d/" + "n" * 400 + ".py"]
        report = self.block(files=names)
        self.assertEqual(list(report.decisions[0].files), names)
        self.assertNotIn("unchanged_files", decision_record.record(report, names)["items"][0])

    def test_a_cut_text_has_no_space_at_its_end(self):
        text = "a" * 299 + " " + "b" * 50
        self.assertEqual(self.block(reason=text).decisions[0].reason, "a" * 299)

    def test_a_bold_marker_with_the_list_on_its_line_is_read(self):
        report = decision_record.parse('**DECISIONS:** [{"choice": "a", "scope": "local"}]\nVERDICT: PASS - ok')
        self.assertEqual((len(report.decisions), report.dropped), (1, 0))

    def test_the_item_limit_counts_the_items_that_are_kept(self):
        report = self.block(alternatives=["", "  ", 3, "a", "b", "c", "d", "e", "f", "g", "h", "i"])
        self.assertEqual(report.decisions[0].alternatives, tuple("abcdefgh"))


    def test_two_forms_of_one_file_name_are_one_file(self):
        report = self.block(files=["./a.py", "a.py", "a//b.py", "a/b.py"])
        self.assertEqual(report.decisions[0].files, ("a.py", "a/b.py"))

    def test_a_list_in_inline_code_on_the_marker_line_is_read(self):
        for text in ('DECISIONS: `[{"choice": "a"}]`', '**DECISIONS:** `[{"choice": "a"}]`'):
            report = decision_record.parse(text)
            self.assertEqual((len(report.decisions), report.dropped), (1, 0), text)


    def test_a_fence_that_opens_on_the_marker_line_is_read(self):
        for text in ('DECISIONS: ```json\n[{"choice": "a"}]\n```', '**DECISIONS:** ```\n[{"choice": "a"}]\n```'):
            report = decision_record.parse(text)
            self.assertEqual((len(report.decisions), report.dropped), (1, 0), text)


    def test_a_line_separator_inside_a_json_string_is_kept(self):
        report = decision_record.parse('DECISIONS: [{"choice": "a\u2028b"}]\nVERDICT: PASS - ok')
        self.assertEqual((report.decisions[0].choice, report.dropped), ("a b", 0))


    def test_each_marker_form_and_a_one_line_fence_are_read(self):
        for text in ('**DECISIONS**: [{"choice": "a"}]', '`DECISIONS`: [{"choice": "a"}]',
                     'DECISIONS:\n```json [{"choice": "a"}]```', 'DECISIONS:\n```json\n[{"choice": "a"}]\n```',
                     '**DECISIONS:**\n[{"choice": "a"}]\nVERDICT: PASS - ok'):
            report = decision_record.parse(text)
            self.assertEqual((len(report.decisions), report.dropped), (1, 0), text)
        self.assertIsNone(decision_record.parse("NO DECISIONS: [1]"))


    def test_a_very_deep_list_is_an_unreadable_block(self):
        report = decision_record.parse("DECISIONS: " + "[" * 200000 + "]" * 200000)
        self.assertEqual((report.decisions, report.dropped), ((), 1))


class FlowTests(unittest.TestCase):
    @unittest.skipUnless(HAS_GIT, "git is not installed")
    def test_the_old_path_of_a_work_tree_rename_is_not_a_changed_file(self):
        with TemporaryDirectory() as tmp:
            work = Path(tmp).resolve()
            (work / "oldname.txt").write_text("text\n" * 20, encoding="utf-8")
            git(work, "init", "-q", ".")
            git(work, "add", "-A")
            git(work, "commit", "-q", "-m", "base")
            (work / "oldname.txt").rename(work / "newname.txt")
            git(work, "add", "-N", "newname.txt")
            self.assertEqual(flow._checkout_base(str(work))["dirty"], ["newname.txt"])

    def test_a_finish_value_that_is_a_list_is_a_validation_problem(self):
        for value in (["improve"], {"a": 1}, 3):
            self.assertEqual(flow._effort_problems({"finish": value}, "defaults"),
                             ["defaults finish must be one of improve, criteria"])
        self.assertEqual(flow._effort_problems({"finish": "criteria"}, "defaults"), [])

    def test_the_receipt_that_was_stored_last_wins_a_full_tie(self):
        stamp = "2026-01-01T00:00:00+00:00"
        artifacts = [types.SimpleNamespace(id=name, task_id="t1", type=ArtifactType.VERIFICATION, created_at=stamp,
                                           payload={"adapter": "x", "result": result, "last_message": name})
                     for name, result in (("first", "failed"), ("second", "degraded"))]
        task = types.SimpleNamespace(id="t1", role="build", status=TaskStatus.COMPLETE, payload={})
        store = types.SimpleNamespace(list_tasks=lambda job: [task], list_artifacts=lambda job: artifacts)
        self.assertEqual(flow.task_outcome(store, "j", "build").output, "second")
        artifacts[0].payload["result"], artifacts[1].payload["result"] = "passed", "failed"
        self.assertEqual(flow.task_outcome(store, "j", "build").output, "first")

    def test_a_branch_that_an_earlier_attempt_settled_adds_no_usage_to_the_retry(self):
        with TemporaryDirectory() as tmp:
            executor = flow.JobNodeExecutor(Path(tmp))
            executor._spec = lambda key, node, run, prev, visit: types.SimpleNamespace(
                instruction="x", role=key, adapter="a", payload={})
            executor._launch = lambda run, specs, key, goal: ("job1", None, None)
            calls = []

            def outcome(store, job_id, role):
                calls.append(role)
                if role == "b" and calls.count("b") == 1:
                    return flow.NodeOutcome(ok=False, error="transport")
                return flow.NodeOutcome(ok=True, verdict="PASS", usage={"tokens_in": 100})

            members = [(key, {"id": key, "kind": "agent", "task": "t"}) for key in ("a", "b")]
            run = flow.FlowRun(run_id="flow_000000000000", graph={"cwd": tmp, "nodes": []}, current="p")
            run.inflight = {"visit": 1, "attempt": 0, "job_ids": []}
            with mock.patch.object(flow, "task_outcome", outcome), mock.patch.object(flow, "save_run"):
                first = executor._run_members(run, members, "", combine=True)
                run.inflight["attempt"] = 1
                second = executor._run_members(run, members, "", combine=True)
            self.assertEqual((first.usage, second.usage, calls), ({"tokens_in": 100}, {"tokens_in": 100}, ["a", "b", "b"]))

    def test_feedback_that_names_a_longer_file_name_does_not_select_a_branch(self):
        prior = {"left": {"ok": True, "verdict": "PASS", "files": ["a.py"]},
                 "right": {"ok": True, "verdict": "PASS", "files": ["data.py"]}}
        self.assertEqual(flow.select_targets(["left", "right"], prior, "data.py has the bug"), {"right"})
        self.assertEqual(flow.select_targets(["left", "right"], prior, "a.pyc is stale, and a.py.bak"), {"left", "right"})
        for text in ("fix a.py.", "see `a.py`", "pkg/a.py:12 is wrong", "(a.py)"):
            self.assertEqual(flow.select_targets(["left", "right"], prior, text), {"left"}, text)

    def test_finalize_does_not_complete_a_cancelled_job(self):
        from puppetmaster.cli._dispatch import _main
        from puppetmaster.store_factory import create_store

        for status, after in ((JobStatus.CANCELLED, JobStatus.CANCELLED), (JobStatus.RUNNING, JobStatus.COMPLETE)):
            with TemporaryDirectory() as tmp:
                store = create_store("file", Path(tmp))
                store.init()
                job = store.create_job("g")
                store.update_job_status(job.id, status)
                with contextlib.redirect_stdout(io.StringIO()):
                    _main(["--state-dir", tmp, "--backend", "file", "finalize", job.id])
                self.assertEqual(store.get_job(job.id).status, after)

    def test_watch_stops_at_each_terminal_status(self):
        from puppetmaster.cli._dispatch import _main
        from puppetmaster.store_factory import create_store

        for status in (JobStatus.CANCELLED, JobStatus.STALLED):
            with TemporaryDirectory() as tmp:
                store = create_store("file", Path(tmp))
                store.init()
                job = store.create_job("g")
                store.update_job_status(job.id, status)
                sleeps = []
                with mock.patch("time.sleep", sleeps.append), contextlib.redirect_stdout(io.StringIO()):
                    _main(["--state-dir", tmp, "--backend", "file", "watch", job.id, "--ticks", "5", "--interval", "1"])
                self.assertEqual(sleeps, [], status)


class ReviewPageTests(unittest.TestCase):
    def test_a_step_that_did_not_complete_is_not_shown_as_pass(self):
        self.assertEqual(flow_review._result({"ok": False, "verdict": "PASS"}), "failed")
        self.assertEqual(flow_review._result({"ok": True, "verdict": "FAIL"}), "FAIL")
        self.assertEqual(flow_review._result({"ok": True}), "ok")

    def test_the_evidence_line_counts_one_file_and_keeps_a_command_as_it_is(self):
        judge = {"where": "j", "kind": "judge", "ran": True, "ok": True, "verdict": "PASS", "scope": ["a"],
                 "files": 1, "current": True}
        self.assertEqual(flow_review._evidence_line(judge), "- judge `j`: PASS on 1 file (no file changed since)")
        shell = {"where": "s", "kind": "shell", "ran": True, "ok": True}
        self.assertEqual(flow_review._evidence_line({**shell, "command": "echo `date`"}),
                         "- shell `s`: ok. Run again: `` echo `date` ``")
        self.assertEqual(flow_review._evidence_line({**shell, "command": "echo a\nls"}),
                         "- shell `s`: ok. Run again:\n\n  ```\n  echo a\n  ls\n  ```")

    def test_a_command_keeps_the_space_at_each_end_and_a_carriage_return_is_a_line_break(self):
        self.assertEqual(flow_review._code(" make test "), " `  make test  `")
        self.assertEqual(flow_review._code("   "), " `   `")
        self.assertEqual(flow_review._code("echo a\rls"), "\n\n  ```\n  echo a\n  ls\n  ```")

    def test_a_command_that_ends_with_a_line_break_is_a_fenced_block(self):
        self.assertEqual(flow_review._code("make test\n"), "\n\n  ```\n  make test\n  ```")

    def test_a_fenced_command_keeps_other_separator_characters(self):
        self.assertEqual(flow_review._code("a\x0cb\nc\u2028d"), "\n\n  ```\n  a\x0cb\n  c\u2028d\n  ```")
        self.assertEqual(flow_review._code("make test\r\n"), "\n\n  ```\n  make test\n  ```")

    def test_a_line_break_in_a_reason_does_not_start_a_page_line(self):
        report = {"run_id": "r", "status": "failed", "reason": "first line\n## Evidence\nsecond", "changes": None,
                  "not_verified": [{"kind": "run_failed", "detail": "the run is failed: first line\n## Evidence\nsecond"}],
                  "read_first": [{"path": "a.py", "reasons": ["one\n## Evidence"]}], "evidence": [],
                  "signoff": {"state": "none"}, "counts": {"decisions": 0},
                  "decisions": {"total": 0, "items": [], "missing": [], "dropped": 0, "by_scope": {}}}
        page = flow_review.render_markdown(report)
        self.assertEqual(page.count("\n## Evidence\n"), 1)
        self.assertIn("Run status: **failed** (first line ## Evidence second)", page)

    def test_a_check_on_a_verdict_fail_edge_is_not_a_check_of_the_success_path(self):
        nodes = [{"id": "build", "kind": "agent"}, {"id": "triage", "kind": "judge"}, {"id": "done", "kind": "end"}]
        for when in ("FAIL", "PARTIAL"):
            graph = {"nodes": nodes, "edges": [{"from": "build", "to": "triage", "when": when},
                                               {"from": "build", "to": "done", "when": "PASS"}]}
            self.assertFalse(flow_review._has_check_after(graph, "build"), when)
        graph = {"nodes": nodes, "edges": [{"from": "build", "to": "triage", "when": "PASS"}]}
        self.assertTrue(flow_review._has_check_after(graph, "build"))

    @unittest.skipUnless(HAS_GIT, "git is not installed")
    def test_a_new_empty_file_has_a_row(self):
        with TemporaryDirectory() as tmp:
            work, state = Path(tmp).resolve() / "work", Path(tmp).resolve() / "state"
            work.mkdir()
            state.mkdir()
            (work / "a.py").write_text("a = 1\n", encoding="utf-8")
            git(work, "init", "-q", ".")
            git(work, "add", "-A")
            git(work, "commit", "-q", "-m", "base")
            graph = {"id": "g", "entry": "done", "nodes": [{"id": "done", "kind": "end", "status": "pass"}], "edges": []}
            run = flow.new_run(state, graph, "", cwd=str(work))
            (work / "new_empty.py").write_text("", encoding="utf-8")
            report = flow_review.build(state, run)
            self.assertEqual([(row["path"], row["hunks"]) for row in report["files"]], [("new_empty.py", 0)])
            self.assertEqual(report["counts"]["files"], 1)
            self.assertTrue(any(gap["kind"] == "change_without_worker" for gap in report["not_verified"]))

    def test_one_decision_with_no_diff_is_one_decision(self):
        report = {"run_id": "r", "status": "done", "reason": "", "changes": None, "not_verified": [],
                  "read_first": [], "evidence": [], "signoff": {"state": "none"},
                  "decisions": {"total": 1, "items": [], "missing": [], "dropped": 0, "by_scope": {}},
                  "counts": {"decisions": 1}}
        self.assertIn("No diff is available. To read: 1 decision.", flow_review.render_markdown(report))

    def test_a_parallel_branch_has_the_check_that_follows_its_parallel_node(self):
        graph = {"nodes": [{"id": "both", "kind": "parallel", "branches": ["left", "right"]},
                           {"id": "left", "kind": "agent"}, {"id": "right", "kind": "agent"},
                           {"id": "check", "kind": "shell"}],
                 "edges": [{"from": "both", "to": "check", "when": "ok"}]}
        self.assertTrue(flow_review._has_check_after(graph, "left"))

    def test_a_check_on_the_fail_edge_of_a_builder_is_not_a_check_of_its_success(self):
        nodes = [{"id": "build", "kind": "agent"}, {"id": "triage", "kind": "judge"}, {"id": "done", "kind": "end"},
                 {"id": "check", "kind": "shell"}]
        only_fail = {"nodes": nodes, "edges": [{"from": "build", "to": "triage", "when": "fail"},
                                               {"from": "build", "to": "done", "when": "ok"}]}
        self.assertFalse(flow_review._has_check_after(only_fail, "build"))
        repair = {"nodes": nodes, "edges": [{"from": "build", "to": "check", "when": "ok"},
                                            {"from": "check", "to": "build", "when": "fail"}]}
        self.assertTrue(flow_review._has_check_after(repair, "build"))

    def test_a_record_that_is_not_a_run_is_a_missing_record(self):
        with TemporaryDirectory() as tmp:
            path = flow.run_path(Path(tmp), "flow_000000000000")
            path.parent.mkdir(parents=True)
            path.write_text("[1, 2]", encoding="utf-8")
            self.assertIsNone(flow_review._load(Path(tmp), "flow_000000000000"))

    @unittest.skipUnless(HAS_GIT, "git is not installed")
    def test_each_changed_file_has_a_row_when_one_pattern_has_more_places_than_it_lists(self):
        with TemporaryDirectory() as tmp:
            work, state = Path(tmp).resolve() / "work", Path(tmp).resolve() / "state"
            work.mkdir()
            state.mkdir()
            count = 205
            for index in range(count):
                (work / f"m{index:03}.py").write_text("v = old_name(1)\n", encoding="utf-8")
            git(work, "init", "-q", ".")
            git(work, "add", "-A")
            git(work, "commit", "-q", "-m", "base")
            graph = {"id": "g", "entry": "done", "nodes": [{"id": "done", "kind": "end", "status": "pass"}], "edges": []}
            run = flow.new_run(state, graph, "", cwd=str(work))
            for index in range(count):
                (work / f"m{index:03}.py").write_text("v = new_name(1)\n", encoding="utf-8")
            report = flow_review.build(state, run)
            self.assertEqual(report["changes"]["patterns"][0]["locations_omitted"], 5)
            self.assertEqual((report["counts"]["files"], len(report["files"])), (count, count))
            stray = next(gap["detail"] for gap in report["not_verified"] if gap["kind"] == "change_without_worker")
            self.assertIn("(+185 more)", stray)


if __name__ == "__main__":
    unittest.main()
