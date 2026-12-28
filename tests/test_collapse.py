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


if __name__ == "__main__":
    unittest.main()
