"""Fixes from the audit of the 1.56.0 changes. Each test fails on the code before its fix."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import shutil
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from puppetmaster import codex_home, worker_env
from puppetmaster.adapters import codex as codex_adapter
from puppetmaster.adapters._git import git_untracked_files
from puppetmaster.adapters._streaming import _write_dispatch_receipt
from puppetmaster.adapters.codex_session import run_codex_session
from puppetmaster.models import Task


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


class UntrackedFilesTests(unittest.TestCase):
    def test_a_file_in_a_new_folder_and_a_name_with_a_space_are_listed_by_their_own_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            _git(tmp, "init", "-q")
            (Path(tmp) / "newdir").mkdir()
            (Path(tmp) / "newdir" / "f.py").write_text("x\n")
            (Path(tmp) / "sp ace.txt").write_text("y\n")
            self.assertEqual(sorted(git_untracked_files(Path(tmp))), ["newdir/f.py", "sp ace.txt"])


class DispatchReceiptTests(unittest.TestCase):

    def test_a_failure_after_the_claim_leaves_no_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = Task(id="t", job_id="j", role="r", instruction="i", payload={})
            with mock.patch("json.dumps", side_effect=ValueError("boom")):
                path = _write_dispatch_receipt(Path(tmp), task=task, sidecar_name="s", command=["x"],
                                               cwd=tmp, env={}, stdin_data=None, pid=os.getpid())
            self.assertIsNone(path)
            self.assertFalse((Path(tmp) / "s.dispatch.json").exists())


class CodexLeaseTests(unittest.TestCase):
    def test_a_prepare_failure_after_the_thread_lease_releases_it(self):
        from puppetmaster.session_lease import acquire_codex_thread

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"CODEX_HOME": tmp}):
            record = {"status": "resolved", "adapter": "codex", "session_id": "abc123"}
            task = Task(id="t", job_id="j", role="r", instruction="do",
                        payload={"resume": record, "extra_args": 5})
            with self.assertRaises(Exception):
                codex_adapter.CodexAdapter()._prepare_cli_invocation(task, "g", "w", Path(tmp), "/usr/bin/codex")
            again = acquire_codex_thread("abc123")
            self.assertIsNotNone(again)
            again.release()


_FAKE = r'''
import json, os, sys
mode = os.environ["FAKE_MODE"]
def send(x): print(json.dumps(x), flush=True)
while True:
    raw = sys.stdin.readline()
    if not raw:
        break
    x = json.loads(raw); m = x.get("method"); i = x.get("id")
    if m == "initialize": send({"jsonrpc": "2.0", "id": i, "result": {}})
    elif m == "turn/start" and mode == "approval":
        send({"jsonrpc": "2.0", "id": i, "result": {"turn": {"id": "one"}}})
        send({"jsonrpc": "2.0", "id": 99, "method": "item/commandExecution/requestApproval", "params": {}})
        sys.stdin.readline()
    elif m == "thread/start" and mode == "start_error":
        send({"jsonrpc": "2.0", "id": i, "error": {"code": -1, "message": "no such model"}})
    elif m == "thread/start":
        open(os.environ["FAKE_LOG"], "w").write(json.dumps(x["params"]))
        send({"jsonrpc": "2.0", "id": i, "result": {"thread": {"id": "th"}}})
    elif m == "turn/start":
        send({"jsonrpc": "2.0", "id": i, "result": {"turn": {"id": "one"}}})
        if mode == "retry":
            send({"jsonrpc": "2.0", "method": "error", "params": {"willRetry": True}})
        if mode == "started":
            send({"jsonrpc": "2.0", "method": "item/started", "params": {"item": {"type": "agentMessage", "text": ""}}})
            send({"jsonrpc": "2.0", "method": "item/completed", "params": {"item": {"type": "agentMessage", "text": "hi"}}})
        status = "failed" if mode == "failed" else "completed"
        send({"jsonrpc": "2.0", "method": "turn/completed",
              "params": {"turn": {"id": "one", "status": status, "error": {"message": "x"} if status == "failed" else None}}})
'''


class CodexSessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.script = Path(self.tmp.name) / "fake.py"
        self.script.write_text(textwrap.dedent(_FAKE))
        self.log = Path(self.tmp.name) / "start.json"

    def tearDown(self):
        self.tmp.cleanup()

    def run_mode(self, mode, **kwargs):
        env = {"FAKE_MODE": mode, "FAKE_LOG": str(self.log)}
        return run_codex_session([sys.executable, str(self.script)], self.tmp.name, "hi",
                                 model="m", sandbox="read-only", env=env, timeout=20, **kwargs)

    def test_the_decline_of_a_server_request_keeps_its_id(self):
        proto = Path(self.tmp.name) / "proto.log"
        result = self.run_mode("approval", protocol_log_path=proto)
        self.assertEqual(result.status, "failed")
        sent = [json.loads(line[2:]) for line in proto.read_text().splitlines() if line.startswith("> ")]
        self.assertIn({"jsonrpc": "2.0", "id": 99, "result": {"decision": "decline"}}, sent)
        initialized = [m for m in sent if m.get("method") == "initialized"]
        self.assertEqual(initialized, [{"jsonrpc": "2.0", "method": "initialized", "params": {}}])


class TomlStringTests(unittest.TestCase):

    def test_an_escaped_backslash_before_a_newline_stays(self):
        self.assertEqual(codex_home._toml_string('"""A\\\\\nB"""'), "A\\\nB")

    def test_a_surrogate_escape_stays_as_written(self):
        self.assertEqual(codex_home._toml_string('"\\ud800"'), "\\ud800")


ZSH = shutil.which("zsh")
BASH = shutil.which("bash")


@unittest.skipIf(os.name == "nt", "a POSIX shell")
class StartupFileTests(unittest.TestCase):
    """The shell itself says what it exports: a set-only name is not reported."""

    def probe(self, files, shell, timeout=None):
        with tempfile.TemporaryDirectory() as tmp:
            for name, text in files.items():
                (Path(tmp) / name).write_text(text)
            return worker_env.shell_exported_secrets(Path(tmp), shell, timeout)

    @unittest.skipUnless(BASH, "bash")
    def test_text_that_a_startup_file_prints_is_not_a_name(self):
        found = self.probe({".bash_profile": "echo FAKE_SECRET_TOKEN\nprintf 'X_TOKEN\\n'\n"}, BASH)
        self.assertEqual((found["every"], found["login"], found["errors"]), ([], [], {}))

    @unittest.skipUnless(ZSH, "zsh")
    def test_an_unchecked_mode_warns_and_names_what_it_saw(self):
        from puppetmaster.diagnostics import _shell_startup_secrets_check

        answer = {"shell": ZSH, "every": [], "login": ["GH_TOKEN"], "errors": {"every": "the shell did not answer"}}
        with mock.patch.object(worker_env, "shell_exported_secrets", return_value=answer):
            check = _shell_startup_secrets_check(Path("/"), ZSH)
        self.assertEqual(check.status, "warn")
        self.assertIn("every: the shell did not answer", check.detail)
        self.assertIn("GH_TOKEN", check.detail)

    def test_no_value_leaves_the_shell(self):
        found = self.probe({".profile": "export GH_TOKEN=valuevalue\n"}, BASH or "/bin/sh")
        self.assertNotIn("valuevalue", repr(found))

    def test_a_missing_shell_is_reported(self):
        found = self.probe({}, "/no/such/shell")
        self.assertEqual(found["errors"]["every"], "no POSIX shell")

    @unittest.skipUnless(ZSH, "zsh")
    def test_the_doctor_warns_only_for_every_shell(self):
        from puppetmaster.diagnostics import _shell_startup_secrets_check

        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(_shell_startup_secrets_check(Path(tmp), ZSH).status, "ok")
            (Path(tmp) / ".zshrc").write_text("export GH_TOKEN=fake\n")
            check = _shell_startup_secrets_check(Path(tmp), ZSH)
            self.assertEqual((check.status, check.evidence), ("ok", ["login:GH_TOKEN"]))
            (Path(tmp) / ".zshenv").write_text("export A=1; export OPENAI_API_KEY=fake\nPLAIN_TOKEN=x\n")
            check = _shell_startup_secrets_check(Path(tmp), ZSH)
            self.assertEqual(check.status, "warn")
            self.assertEqual(check.evidence, ["every:OPENAI_API_KEY", "login:GH_TOKEN"])
            self.assertNotIn("fake", check.detail)


class SignInTests(unittest.TestCase):
    def test_a_bedrock_bearer_token_is_secret_and_a_token_budget_is_not(self):
        self.assertTrue(worker_env.is_secret_name("AWS_BEARER_TOKEN_BEDROCK"))
        self.assertTrue(worker_env.is_secret_name("GH_TOKEN_PROD"))
        self.assertTrue(worker_env.is_secret_name("GH_TOKEN_PROD_2"))
        for name in ("PUPPETMASTER_SKILL_TOKEN_BUDGET", "MAX_TOKENS", "TOKEN_LIMIT", "TOKENIZERS_PARALLELISM",
                     "PM_BROWSER_ISOLATE_KEY"):
            self.assertFalse(worker_env.is_secret_name(name), name)

    def test_a_name_that_is_not_an_identifier_is_not_written_as_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "s.sh"
            worker_env.write_claude_shell_file({}, ["BAD;touch x_KEY", "GOOD_KEY"], target)
            self.assertEqual(target.read_text().splitlines()[-1], "unset GOOD_KEY")

    def test_antigravity_keeps_the_adc_file_only_in_adc_mode(self):
        env = {"GEMINI_API_KEY": "g", "GOOGLE_APPLICATION_CREDENTIALS": "/f"}
        self.assertEqual(sorted(worker_env.worker_env(env, "antigravity")[0]), ["GEMINI_API_KEY"])  # no switch
        env["AGY_ADC_AUTH"] = "true"
        self.assertEqual(sorted(worker_env.worker_env(env, "antigravity")[0]),
                         ["AGY_ADC_AUTH", "GEMINI_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS"])


class HookProbeTests(unittest.TestCase):

    def test_a_bare_name_not_on_path_is_missing_even_in_the_cwd(self):
        from puppetmaster.diagnostics import _probe_hook_interpreter

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"PATH": tmp}):
            self.assertEqual(_probe_hook_interpreter("no-such-interpreter-xyz"), (False, "missing"))


if __name__ == "__main__":
    unittest.main()
