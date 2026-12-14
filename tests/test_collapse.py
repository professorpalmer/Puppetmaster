"""A large refactor is read as one rule, a few samples, and each deviation."""
from __future__ import annotations

import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation

import io
import json
import random
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

from puppetmaster import collapse as c

HAS_GIT = shutil.which("git") is not None


def file_diff(path, body, old=None):
    old = old or path
    return (
        "diff --git a/%s b/%s\nindex 111..222 100644\n--- a/%s\n+++ b/%s\n%s"
        % (old, path, old, path, body)
    )


def rename_diff(path, line=10, old="get_user", new="fetch_user"):
    return file_diff(
        path,
        "@@ -%d +%d @@\n-    x = %s(uid)\n+    x = %s(uid)\n" % (line, line, old, new),
    )


def git(cwd, *args):
    env = dict(os.environ)
    env.update({
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    })
    proc = subprocess.run(
        ["git", "-C", cwd, "-c", "user.name=t", "-c", "user.email=t@t",
         "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false"] + list(args),
        capture_output=True, text=True, encoding="utf-8", env=env,
    )
    if proc.returncode != 0:
        raise AssertionError(proc.stderr)
    return proc.stdout


class CollapseTests(unittest.TestCase):
    def test_same_rename_in_five_files_is_one_pattern(self):
        text = "".join(rename_diff("f%d.py" % i) for i in range(5))
        report = c.collapse(c.parse_diff(text))
        self.assertEqual(len(report["patterns"]), 1)
        pat = report["patterns"][0]
        self.assertEqual(pat["instances"], 5)
        self.assertEqual(pat["files"], 5)
        self.assertEqual(pat["signature"], [{"old": "get_user", "new": "fetch_user"}])
        self.assertEqual(report["deviations"], [])
        self.assertEqual(report["collapsed_hunks"], 5)
        self.assertEqual(report["review_units"], 1)

    def test_odd_hunk_is_the_single_deviation(self):
        text = "".join(rename_diff("f%d.py" % i) for i in range(5))
        text += rename_diff("odd.py", new="load_user")
        report = c.collapse(c.parse_diff(text))
        self.assertEqual(len(report["patterns"]), 1)
        self.assertEqual(len(report["deviations"]), 1)
        dev = report["deviations"][0]
        self.assertEqual(dev["path"], "odd.py")
        self.assertEqual(dev["signature"], [{"old": "get_user", "new": "load_user"}])
        paths = {loc["path"] for loc in report["patterns"][0]["locations"]}
        self.assertNotIn("odd.py", paths)

    def test_safety_no_identifier_generalization(self):
        text = rename_diff("a.py") + rename_diff("b.py", old="get_order", new="fetch_order")
        hunks = c.parse_diff(text)
        self.assertNotEqual(c.signature(hunks[0]), c.signature(hunks[1]))
        report = c.collapse(hunks, min_instances=2)
        self.assertEqual(report["patterns"], [])
        self.assertEqual(len(report["deviations"]), 2)
        many = "".join(rename_diff("u%d.py" % i) for i in range(3))
        many += "".join(rename_diff("o%d.py" % i, old="get_order", new="fetch_order")
                        for i in range(3))
        report = c.collapse(c.parse_diff(many), min_instances=2)
        self.assertEqual(len(report["patterns"]), 2)
        for pat in report["patterns"]:
            self.assertEqual(pat["instances"], 3)

    def test_safety_property_exact_equality(self):
        rng = random.Random(7)
        names = ["get_user", "fetch_user", "get_order", "fetch_order", "x", "1", "2"]
        hunks = []
        for i in range(60):
            a, b = rng.choice(names), rng.choice(names)
            hunks.append(c.Hunk("p%d.py" % (i % 7), i, ("v = %s(1)" % a,), ("v = %s(1)" % b,)))
        report = c.collapse(hunks, min_instances=2, max_locations=1000)
        for pat in report["patterns"]:
            sigs = set()
            for loc in pat["locations"]:
                hunk = next(h for h in hunks if h.path == loc["path"] and h.line == loc["line"])
                sigs.add(c.signature(hunk) or c.WHITESPACE_SIGNATURE)
            self.assertEqual(len(sigs), 1)

    def test_signature_ignores_repeat_count_and_order(self):
        once = c.Hunk("a.py", 1, ("a = get_user(1)",), ("a = fetch_user(1)",))
        twice = c.Hunk("b.py", 1, ("a = get_user(1) + get_user(2)",),
                       ("a = fetch_user(1) + fetch_user(2)",))
        self.assertEqual(c.signature(once), c.signature(twice))
        self.assertEqual(c.signature(once), (("get_user", "fetch_user"),))
        two = c.Hunk("c.py", 1, ("f(a, b)",), ("g(a, c)",))
        swapped = c.Hunk("d.py", 1, ("g(x, b)", "f(y, b)"), ("g(x, c)", "g(y, b)"))
        self.assertEqual(c.signature(two), (("b", "c"), ("f", "g")))
        self.assertEqual(c.signature(swapped), (("b", "c"), ("f", "g")))

    @unittest.skipUnless(HAS_GIT, "git not installed")
    def test_u0_and_u3_parse_to_equal_hunks(self):
        with tempfile.TemporaryDirectory() as tmp:
            git(tmp, "init", "-q")
            old = ["line %d" % i for i in range(1, 41)]
            with open(os.path.join(tmp, "m.py"), "w", encoding="utf-8", newline="") as fh:
                fh.write("\n".join(old) + "\n")
            with open(os.path.join(tmp, "gone.py"), "w", encoding="utf-8", newline="") as fh:
                fh.write("a\nb\n")
            git(tmp, "add", "-A")
            git(tmp, "commit", "-q", "-m", "base")
            new = list(old)
            new[2] = "line three"
            new[4] = "line five"
            del new[10:12]
            new.insert(20, "inserted")
            new[30] = "changed"
            new.append("tail")
            with open(os.path.join(tmp, "m.py"), "w", encoding="utf-8", newline="") as fh:
                fh.write("\n".join(new) + "\n")
            os.remove(os.path.join(tmp, "gone.py"))
            with open(os.path.join(tmp, "new.py"), "w", encoding="utf-8", newline="") as fh:
                fh.write("x = 1\n")
            git(tmp, "add", "-A")
            u0 = c.parse_diff(git(tmp, "diff", "--cached", "-U0"))
            u3 = c.parse_diff(git(tmp, "diff", "--cached", "-U3"))
            self.assertEqual(u0, u3)
            self.assertGreaterEqual(len(u0), 7)
            deletion = [h for h in u0 if h.path == "m.py" and not h.added]
            self.assertEqual(len(deletion), 1)
            self.assertEqual(deletion[0].removed, ("line 11", "line 12"))
            self.assertEqual(deletion[0].line, 11)
            self.assertIn(c.Hunk("gone.py", 1, ("a", "b"), ()), u0)
            self.assertIn(c.Hunk("new.py", 1, (), ("x = 1",)), u0)

    def test_a_change_of_indentation_is_not_hidden_in_a_pattern(self):
        # The fourth hunk applies the rename and also moves the line out of its block.
        plain = "".join(rename_diff("f%d.py" % i) for i in range(3))
        moved = file_diff("moved.py", "@@ -10 +10 @@\n-    x = get_user(uid)\n+x = fetch_user(uid)\n")
        report = c.collapse(c.parse_diff(plain + moved))
        self.assertEqual(report["patterns"][0]["instances"], 3)
        self.assertEqual([dev["path"] for dev in report["deviations"]], ["moved.py"])
        deeper = file_diff("deep.py", "@@ -4 +4 @@\n-        x = get_user(uid)\n+        x = fetch_user(uid)\n")
        report = c.collapse(c.parse_diff(plain + deeper))
        self.assertEqual((report["patterns"][0]["instances"], report["deviations"]), (4, []))

    def test_a_reindent_alone_is_not_whitespace_only(self):
        moves = "".join(file_diff("m%d.py" % i, "@@ -2 +2 @@\n-    run()\n+run()\n") for i in range(3))
        report = c.collapse(c.parse_diff(moves))
        self.assertFalse(report["patterns"][0]["whitespace_only"])
        self.assertEqual(report["patterns"][0]["signature"], [{"old": "<indent '    '>", "new": "<indent ''>"}])

    def test_pure_addition_pattern_and_whitespace_group(self):
        add = "".join(file_diff("f%d.py" % i, "@@ -3,0 +4,2 @@\n+import os\n+import sys\n")
                      for i in range(3))
        report = c.collapse(c.parse_diff(add))
        self.assertEqual(len(report["patterns"]), 1)
        self.assertEqual(report["patterns"][0]["instances"], 3)
        self.assertFalse(report["patterns"][0]["whitespace_only"])
        self.assertEqual(report["patterns"][0]["locations"][0]["line"], 4)

        ws = "".join(file_diff("w%d.py" % i, "@@ -1 +1 @@\n-x=1\n+x = %s\n" % ("1" + " " * i))
                     for i in range(3))
        report = c.collapse(c.parse_diff(ws))
        self.assertEqual(len(report["patterns"]), 1)
        pat = report["patterns"][0]
        self.assertTrue(pat["whitespace_only"])
        self.assertEqual(pat["signature"], [{"old": "", "new": ""}])
        self.assertEqual(pat["instances"], 3)

    def test_skips_and_edge_formats(self):
        text = (
            "diff --git a/img.png b/img.png\nindex 1..2 100644\n"
            "Binary files a/img.png and b/img.png differ\n"
            "diff --git a/run.sh b/run.sh\nold mode 100644\nnew mode 100755\n"
            "diff --git a/old.py b/moved.py\nsimilarity index 100%\n"
            "rename from old.py\nrename to moved.py\n"
            "diff --git a/added.py b/added.py\nnew file mode 100644\nindex 0..1\n"
            "--- /dev/null\n+++ b/added.py\n@@ -0,0 +1,2 @@\n+a\n+b\n"
            "\\ No newline at end of file\n"
            "diff --git a/dead.py b/dead.py\ndeleted file mode 100644\nindex 1..0\n"
            "--- a/dead.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-gone\n"
            "diff --git a/crlf.py b/crlf.py\r\n--- a/crlf.py\r\n+++ b/crlf.py\r\n"
            "@@ -2 +2 @@\r\n-old\r\n+new\r\n"
            'diff --git "a/na\\303\\257ve.py" "b/na\\303\\257ve.py"\n'
            '--- "a/na\\303\\257ve.py"\n+++ "b/na\\303\\257ve.py"\n'
            "@@ -1 +1 @@\n-p\n\\ No newline at end of file\n+q\n"
            "\\ No newline at end of file\n"
            "--- plain_old.txt\t2026-01-01 00:00:00\n+++ plain_new.txt\t2026-01-02\n"
            "@@ -5,2 +5,2 @@\n-u\n+v\n w\n"
        )
        hunks = c.parse_diff(text)
        self.assertEqual(hunks, [
            c.Hunk("added.py", 1, (), ("a", "b")),
            c.Hunk("dead.py", 1, ("gone",), ()),
            c.Hunk("crlf.py", 2, ("old",), ("new",)),
            c.Hunk("naïve.py", 1, ("p",), ("q",)),
            c.Hunk("plain_new.txt", 5, ("u",), ("v",)),
        ])

    def test_context_lines_split_runs(self):
        text = file_diff("a.py", "@@ -1,4 +1,4 @@\n-a\n+A\n keep\n-b\n+B\n keep2\n")
        hunks = c.parse_diff(text)
        self.assertEqual(hunks, [c.Hunk("a.py", 1, ("a",), ("A",)),
                                 c.Hunk("a.py", 3, ("b",), ("B",))])

    def test_deterministic_order_and_limits(self):
        hunks = [c.Hunk("f%02d.py" % (i % 9), i, ("get_user()",), ("fetch_user()",))
                 for i in range(12)]
        hunks += [c.Hunk("z.py", 1, ("a",), ("b",)), c.Hunk("y.py", 3, ("c",), ("d",))]
        hunks += [c.Hunk("q%d.py" % i, 1, ("k",), ("K",)) for i in range(4)]
        base = c.collapse(hunks, max_locations=5)
        for seed in range(5):
            shuffled = list(hunks)
            random.Random(seed).shuffle(shuffled)
            self.assertEqual(c.collapse(shuffled, max_locations=5), base)
        self.assertEqual([p["id"] for p in base["patterns"]], ["p1", "p2"])
        self.assertEqual(base["patterns"][0]["instances"], 12)
        self.assertEqual(len(base["patterns"][0]["locations"]), 5)
        self.assertEqual(base["patterns"][0]["locations_omitted"], 7)
        self.assertEqual(len(base["patterns"][0]["samples"]), 3)
        self.assertEqual([(d["path"], d["line"]) for d in base["deviations"]],
                         [("y.py", 3), ("z.py", 1)])
        json.dumps(base)

        long_old = "a" * 500
        report = c.collapse([c.Hunk("l.py", 1, (long_old,), ("b",))])
        shown = report["deviations"][0]["signature"][0]["old"]
        self.assertEqual(shown, "a" * 400 + " ...")

    def test_render_markdown_order_and_fences(self):
        hunks = [c.Hunk("f%d.py" % i, 1, ("get_user()",), ("fetch_user()",)) for i in range(3)]
        hunks.append(c.Hunk("doc.md", 7, ("```python",), ("````python",)))
        md = c.render_markdown(c.collapse(hunks))
        self.assertTrue(md.startswith("4 hunks in 4 files: 1 patterns cover 3 hunks, "
                                      "1 deviations to read"))
        self.assertLess(md.index("## Deviations"), md.index("## Patterns"))
        self.assertIn("doc.md:7", md)
        self.assertIn("`````diff\n-```python\n+````python\n`````", md)
        self.assertIn("- get_user\n+ fetch_user", md)


class SyntaxFloorTests(unittest.TestCase):
    def test_module_parses_on_python_39(self):
        import ast
        with open(c.__file__, encoding="utf-8") as fh:
            ast.parse(fh.read(), feature_version=(3, 9))


class MainTests(unittest.TestCase):
    def run_main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = c.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_diff_file_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "x.diff")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("".join(rename_diff("f%d.py" % i) for i in range(3)))
            code, out, _ = self.run_main(["--diff", path, "--json"])
            self.assertEqual(code, 0)
            report = json.loads(out)
            self.assertEqual(report["patterns"][0]["instances"], 3)
            code, out, _ = self.run_main(["--diff", path])
            self.assertEqual(code, 0)
            self.assertIn("## Patterns", out)

    @unittest.skipUnless(HAS_GIT, "git not installed")
    def test_git_working_tree_and_bad_base(self):
        with tempfile.TemporaryDirectory() as tmp:
            git(tmp, "init", "-q")
            for i in range(3):
                with open(os.path.join(tmp, "f%d.py" % i), "w", encoding="utf-8") as fh:
                    fh.write("a = 1\nx = get_user(1)\nb = 2\n")
            git(tmp, "add", "-A")
            git(tmp, "commit", "-q", "-m", "base")
            for i in range(3):
                with open(os.path.join(tmp, "f%d.py" % i), "w", encoding="utf-8") as fh:
                    fh.write("a = 1\nx = fetch_user(1)\nb = 2\n")
            code, out, _ = self.run_main(["--cwd", tmp, "--json"])
            self.assertEqual(code, 0)
            report = json.loads(out)
            self.assertEqual(report["patterns"][0]["instances"], 3)
            self.assertEqual(report["patterns"][0]["locations"][0], {"path": "f0.py", "line": 2})
            code, out, _ = self.run_main(["--cwd", tmp, "--json", "f1.py"])
            self.assertEqual(json.loads(out)["hunks"], 1)
            code, _, err = self.run_main(["--cwd", tmp, "--base", "no-such-ref-xyz"])
            self.assertEqual(code, 2)
            self.assertTrue(err.startswith("error: "))

    def test_the_puppetmaster_command_runs_the_same_report(self):
        from puppetmaster.cli import main as cli_main

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "change.diff")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("".join(rename_diff("f%d.py" % i) for i in range(4)))
            out = io.StringIO()
            with redirect_stdout(out):
                code = cli_main(["collapse", "--diff", path, "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["patterns"][0]["instances"], 4)

    def test_min_instances_one_is_refused(self):
        with self.assertRaises(SystemExit) as ctx:
            self.run_main(["--diff", "-", "--min-instances", "1"])
        self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
