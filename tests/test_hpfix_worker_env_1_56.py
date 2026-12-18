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

    @unittest.skipIf(os.name == "nt", "a carriage return is not legal in a Windows file name")
    def test_a_carriage_return_in_a_name_stays(self):
        with tempfile.TemporaryDirectory() as tmp:
            _git(tmp, "init", "-q")
            (Path(tmp) / "a\rb.txt").write_text("x\n")
            names = git_untracked_files(Path(tmp))
            self.assertEqual(names, ["a\rb.txt"])
            self.assertTrue((Path(tmp) / names[0]).is_file())


class DispatchReceiptTests(unittest.TestCase):
    def test_a_lone_surrogate_in_stdin_still_gives_a_valid_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = Task(id="t", job_id="j", role="r", instruction="i", payload={})
            path = _write_dispatch_receipt(Path(tmp), task=task, sidecar_name="s", command=["x"],
                                           cwd=tmp, env={}, stdin_data="a\ud800b", pid=os.getpid())
            self.assertIsNotNone(path)
            body = json.loads(Path(path).read_text(encoding="utf-8"))
            self.assertEqual(body["stdin"]["chars"], 3)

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

    def test_only_a_finished_item_gives_text(self):
        self.assertEqual(self.run_mode("started").messages, ["hi"])

    def test_a_failed_turn_is_reported_as_failed(self):
        self.assertEqual(self.run_mode("failed").status, "failed")

    def test_an_error_the_server_retries_does_not_end_the_turn(self):
        self.assertEqual(self.run_mode("retry").status, "completed")

    def test_the_decline_of_a_server_request_keeps_its_id(self):
        proto = Path(self.tmp.name) / "proto.log"
        result = self.run_mode("approval", protocol_log_path=proto)
        self.assertEqual(result.status, "failed")
        sent = [json.loads(line[2:]) for line in proto.read_text().splitlines() if line.startswith("> ")]
        self.assertIn({"jsonrpc": "2.0", "id": 99, "result": {"decision": "decline"}}, sent)
        initialized = [m for m in sent if m.get("method") == "initialized"]
        self.assertEqual(initialized, [{"jsonrpc": "2.0", "method": "initialized", "params": {}}])

    def test_a_thread_start_error_is_the_run_error(self):
        result = self.run_mode("start_error")
        self.assertEqual(result.status, "failed")
        self.assertIn("no such model", result.error)
        self.assertEqual(result.rejected_steering, [])

    def test_the_approval_policy_reaches_the_thread(self):
        self.run_mode("ok", approval_policy="on-request")
        self.assertEqual(json.loads(self.log.read_text())["approvalPolicy"], "on-request")

    def test_the_app_server_path_passes_the_task_approval_policy(self):
        import inspect

        source = inspect.getsource(codex_adapter.CodexAdapter._invoke_app_server)
        self.assertIn('approval_policy=str(prepared.extras.get("approval_policy")', source)


class TomlStringTests(unittest.TestCase):
    def test_a_newline_after_the_opening_quotes_is_trimmed(self):
        text = '[model_providers.acme]\nenv_key = """\nACME_KEY"""\n'
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "config.toml").write_text(text)
            self.assertEqual(codex_home.provider_env_keys({"CODEX_HOME": tmp}), {"ACME_KEY"})

    def test_a_line_ending_backslash_joins_the_lines(self):
        text = '[model_providers.acme]\nenv_key = """ACME_\\\n    KEY"""\n'
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "config.toml").write_text(text)
            self.assertEqual(codex_home.provider_env_keys({"CODEX_HOME": tmp}), {"ACME_KEY"})

    def test_an_escaped_backslash_before_a_newline_stays(self):
        self.assertEqual(codex_home._toml_string('"""A\\\\\nB"""'), "A\\\nB")

    def test_a_name_outside_the_bmp_is_valid_toml_in_the_exclude(self):
        with mock.patch.object(codex_adapter, "shell_exclude", return_value=["A\U0001F600_TOKEN"]):
            args = codex_adapter.shell_exclude_args()
        self.assertNotIn("\\ud83d", args[1])
        self.assertIn("\U0001F600", args[1])

    def test_a_del_character_is_escaped_in_the_exclude(self):
        with mock.patch.object(codex_adapter, "shell_exclude", return_value=["A\x7fB"]):
            args = codex_adapter.shell_exclude_args()
        self.assertNotIn("\x7f", args[1])
        self.assertIn("\\u007f", args[1])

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

    @unittest.skipUnless(ZSH, "zsh")
    def test_each_export_form_is_seen_and_a_set_only_name_is_not(self):
        cases = {
            "export A=1 GH_TOKEN=x\n": ["GH_TOKEN"],
            "export A=1; export GH_TOKEN=x\n": ["GH_TOKEN"],
            "[ -d / ] && export GH_TOKEN=x\n": ["GH_TOKEN"],
            "[ -f /no/such/file ] && export GH_TOKEN=x\n": [],
            "GH_TOKEN=x\nexport GH_TOKEN\n": ["GH_TOKEN"],
            "typeset -x GH_TOKEN=x\n": ["GH_TOKEN"],
            "set -o allexport\nGH_TOKEN=x\n": ["GH_TOKEN"],
            "export A=1 \\\n  GH_TOKEN=x\n": ["GH_TOKEN"],
            "export A='x;y' B_TOKEN=z\n": ["B_TOKEN"],
            "export A=\"$GH_TOKEN\"\n# export NPM_TOKEN=1\n": [],
            "# a note \\\nexport GH_TOKEN=x\n": ["GH_TOKEN"],
            "GH_TOKEN=x\n": [],
            "setopt no_allexport\nGH_TOKEN=x\n": [],
        }
        for text, names in cases.items():
            with self.subTest(text=text):
                found = self.probe({".zshenv": text}, ZSH)
                self.assertEqual((found["every"], found["errors"]), (names, {}))

    @unittest.skipUnless(ZSH, "zsh")
    def test_a_login_file_is_reported_apart_from_every_shell(self):
        found = self.probe({".zshenv": "export GH_TOKEN=x\n", ".zshrc": "export NPM_TOKEN=y GH_TOKEN=z\n"}, ZSH)
        self.assertEqual((found["every"], found["login"]), (["GH_TOKEN"], ["NPM_TOKEN"]))

    @unittest.skipUnless(BASH, "bash")
    def test_bash_reads_its_login_file_only_in_a_login_shell(self):
        found = self.probe({".bash_profile": "export NPM_TOKEN=y\nOTHER_TOKEN=z\n"}, BASH)
        self.assertEqual((found["every"], found["login"], found["errors"]), ([], ["NPM_TOKEN"], {}))

    @unittest.skipUnless(BASH, "bash")
    def test_a_shell_that_does_not_answer_is_an_error_not_a_hang(self):
        found = self.probe({".bash_profile": "sleep 30\n"}, BASH, timeout=1.0)
        self.assertEqual(found["errors"], {"login": "the shell did not answer"})

    @unittest.skipUnless(BASH, "bash")
    def test_text_that_a_startup_file_prints_is_not_a_name(self):
        found = self.probe({".bash_profile": "echo FAKE_SECRET_TOKEN\nprintf 'X_TOKEN\\n'\n"}, BASH)
        self.assertEqual((found["every"], found["login"], found["errors"]), ([], [], {}))

    def test_a_shell_that_fails_gives_an_error_not_an_empty_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "fakesh"
            fake.write_text("#!/bin/sh\nexit 3\n")
            fake.chmod(0o755)
            found = worker_env.shell_exported_secrets(Path(tmp), str(fake))
        self.assertEqual(found["errors"], {"every": "the shell exited 3 with no name list",
                                           "login": "the shell exited 3 with no name list"})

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

    def test_antigravity_keeps_the_adc_file_only_in_adc_mode(self):
        env = {"GEMINI_API_KEY": "g", "GOOGLE_APPLICATION_CREDENTIALS": "/f"}
        self.assertEqual(sorted(worker_env.worker_env(env, "antigravity")[0]), ["GEMINI_API_KEY"])  # no switch
        env["AGY_ADC_AUTH"] = "true"
        self.assertEqual(sorted(worker_env.worker_env(env, "antigravity")[0]),
                         ["AGY_ADC_AUTH", "GEMINI_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS"])

    def test_fx_keeps_only_its_gateway_sign_in_as_the_docs_say(self):
        env = {"AI_GATEWAY_API_KEY": "a", "OPENAI_API_KEY": "o"}
        self.assertEqual(sorted(worker_env.worker_env(env, "fx")[0]), ["AI_GATEWAY_API_KEY"])
        security = (Path(__file__).resolve().parents[1] / "docs" / "SECURITY.md").read_text()
        self.assertNotIn("Hermes and fx keep each model provider key", security)
        self.assertNotIn("fx,", worker_env.sign_in_names.__doc__ or "")

    def test_a_caller_env_file_that_is_the_target_is_not_sourced_by_itself(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "s.sh"
            env = {"CLAUDE_ENV_FILE": str(target)}
            worker_env.write_claude_shell_file(env, ["A_KEY"], target)
            self.assertNotIn(". ", target.read_text().split("\n", 1)[1])

    def test_the_same_file_spelled_another_way_is_not_sourced(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "d").mkdir()
            target = Path(tmp) / "s.sh"
            env = {"CLAUDE_ENV_FILE": str(Path(tmp) / "d" / ".." / "s.sh")}
            worker_env.write_claude_shell_file(env, ["A_KEY"], target)
            self.assertNotIn(". ", target.read_text().split("\n", 1)[1])

    def test_a_name_that_is_not_an_identifier_is_not_written_as_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "s.sh"
            worker_env.write_claude_shell_file({}, ["BAD;touch x_KEY", "GOOD_KEY"], target)
            self.assertEqual(target.read_text().splitlines()[-1], "unset GOOD_KEY")


class HookProbeTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "symlink needs admin rights; ~ is USERPROFILE")
    def test_a_tilde_interpreter_is_expanded(self):
        from puppetmaster.diagnostics import _probe_hook_interpreter

        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"HOME": home}):
            exe = Path(home) / "py"
            exe.symlink_to(sys.executable)
            ok, reason = _probe_hook_interpreter("~/py")
            self.assertNotEqual(reason, "missing")

    @unittest.skipIf(os.name == "nt", "symlink needs admin rights on Windows")
    def test_a_bare_interpreter_name_is_found_on_path(self):
        from puppetmaster.diagnostics import _probe_hook_interpreter

        with tempfile.TemporaryDirectory() as bindir:
            (Path(bindir) / "pyx").symlink_to(sys.executable)
            with mock.patch.dict(os.environ, {"PATH": bindir + os.pathsep + os.environ.get("PATH", "")}):
                self.assertNotEqual(_probe_hook_interpreter("pyx")[1], "missing")

    def test_a_bare_name_not_on_path_is_missing_even_in_the_cwd(self):
        from puppetmaster.diagnostics import _probe_hook_interpreter

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"PATH": tmp}):
            self.assertEqual(_probe_hook_interpreter("no-such-interpreter-xyz"), (False, "missing"))


if __name__ == "__main__":
    unittest.main()
