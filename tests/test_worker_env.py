"""A worker agent gets only the secrets its own CLI signs in with (puppetmaster/worker_env.py)."""
from __future__ import annotations

import ast
import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hermetic_env  # noqa: F401

from puppetmaster import codex_home, worker_env
from puppetmaster.models import Artifact, ArtifactType, Task

ROOT = Path(__file__).resolve().parents[1]

# Made-up values: a test must never print a real secret.
SECRETS = {
    "PYPI_API_TOKEN": "pypi-fake",
    "WIKI_OWNER_TOKEN": "wiki-fake",
    "GH_TOKEN": "gh-fake",
    "NPM_CONFIG__AUTH": "npm-fake",
    "AWS_SECRET_ACCESS_KEY": "aws-fake",
    "PGPASSWORD": "pg-fake",
    "OPENAI_API_KEY": "openai-fake",
    "OPENROUTER_API_KEY_2": "or2-fake",
    "ANTHROPIC_API_KEY": "anthropic-fake",
}
PLAIN = {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    "HOME": "/home/u",
    "SSH_AUTH_SOCK": "/tmp/agent.sock",
    "TOKENIZERS_PARALLELISM": "false",
    "HARNESS_MAX_TOKENS": "4096",
    "PUPPETMASTER_SKILL_TOKEN_BUDGET": "800",
    "MONKEY": "1",
}


class NameRuleTests(unittest.TestCase):
    def test_secret_names_are_withheld_and_plain_names_pass(self):
        env, withheld = worker_env.withhold_secrets({**SECRETS, **PLAIN})
        self.assertEqual(withheld, sorted(SECRETS))
        self.assertEqual(env, PLAIN)

    def test_a_kept_name_and_the_pass_list_pass(self):
        env, withheld = worker_env.withhold_secrets(
            {**SECRETS, worker_env.PASS_ENV: "GH_TOKEN, NPM_*"}, keep=["OPENAI_API_KEY"])
        self.assertEqual(env["GH_TOKEN"], "gh-fake")
        self.assertEqual(env["NPM_CONFIG__AUTH"], "npm-fake")
        self.assertEqual(env["OPENAI_API_KEY"], "openai-fake")
        self.assertNotIn("PYPI_API_TOKEN", env)
        self.assertNotIn("GH_TOKEN", withheld)

    def test_a_star_passes_every_variable(self):
        source = {**SECRETS, worker_env.PASS_ENV: "*"}
        env, withheld = worker_env.withhold_secrets(source)
        self.assertEqual(env, source)
        self.assertEqual(withheld, [])


class SignInTests(unittest.TestCase):
    def test_each_cli_keeps_only_its_own_sign_in(self):
        env, _ = worker_env.worker_env(SECRETS, "claude-code")
        self.assertEqual(sorted(env), ["ANTHROPIC_API_KEY"])
        with mock.patch.object(codex_home, "provider_env_keys", return_value=set()):
            env, _ = worker_env.worker_env(SECRETS, "codex")
        self.assertEqual(sorted(env), ["OPENAI_API_KEY"])
        env, _ = worker_env.worker_env({**SECRETS, "CURSOR_API_KEY": "c"}, "cursor")
        self.assertEqual(sorted(env), ["CURSOR_API_KEY"])
        env, _ = worker_env.worker_env({**SECRETS, "GEMINI_API_KEY": "g", "GOOGLE_API_KEY": "k"}, "antigravity")
        self.assertEqual(sorted(env), ["GEMINI_API_KEY"])

    def test_a_cli_with_any_provider_keeps_each_model_key_and_no_other_secret(self):
        env, withheld = worker_env.worker_env(SECRETS, "hermes")
        self.assertEqual(sorted(env), ["ANTHROPIC_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY_2"])
        self.assertIn("PYPI_API_TOKEN", withheld)

    def test_no_cli_keeps_no_secret(self):
        env, withheld = worker_env.worker_env(SECRETS, None)
        self.assertEqual(env, {})
        self.assertEqual(withheld, sorted(SECRETS))

    def test_claude_code_keeps_cloud_keys_only_while_its_cloud_switch_is_on(self):
        source = {"AWS_ACCESS_KEY_ID": "a", "AWS_SECRET_ACCESS_KEY": "b"}
        env, _ = worker_env.worker_env(source, "claude-code")
        self.assertEqual(env, {})
        env, _ = worker_env.worker_env({**source, "CLAUDE_CODE_USE_BEDROCK": "1"}, "claude-code")
        self.assertEqual(sorted(env), ["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "CLAUDE_CODE_USE_BEDROCK"])

    def test_codex_keeps_the_key_of_a_custom_provider_in_each_toml_form(self):
        forms = {
            "header": '[model_providers.acme]\nname = "Acme"\nenv_key = "ACME_KEY"\n',
            "dotted": 'model_providers.acme.env_key = "ACME_KEY"\n',
            "inline": "model_providers = { acme = { env_key = 'ACME_KEY' } }\n",
        }
        for form, text in forms.items():
            with self.subTest(form=form), TemporaryDirectory() as tmp:
                (Path(tmp) / "config.toml").write_text(text)
                env = {"CODEX_HOME": tmp, "ACME_KEY": "k", "GH_TOKEN": "g"}
                self.assertEqual(codex_home.provider_env_keys(env), {"ACME_KEY"})
                child, withheld = worker_env.worker_env(env, "codex")
                self.assertEqual(child.get("ACME_KEY"), "k")
                self.assertEqual(withheld, ["GH_TOKEN"])


class SpawnTests(unittest.TestCase):
    """The real spawn points give the child the filtered env."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        patcher = mock.patch.dict(os.environ, {**SECRETS, "PUPPETMASTER_STATE_DIR": str(self.root / "state")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_streamed_worker_sees_only_its_sign_in_and_the_receipt_names_the_rest(self):
        from puppetmaster.adapters._streaming import run_streamed_subprocess

        task = Task(job_id="job_env", role="explore", instruction="env", adapter="claude-code")
        script = "import os; print(sorted(k for k in os.environ if k in %r))" % (sorted(SECRETS),)
        completed = run_streamed_subprocess(
            command=[sys.executable, "-c", script], env=None, task=task,
            sidecar_name="envcheck", timeout_seconds=30)
        self.assertEqual(completed.stdout.strip(), "['ANTHROPIC_API_KEY']")
        withheld = sorted(set(SECRETS) - {"ANTHROPIC_API_KEY"})
        self.assertEqual(completed.env_withheld, withheld)
        receipt = Path(completed.dispatch_receipt).read_text()
        self.assertEqual(json.loads(receipt)["env_withheld"], withheld)
        for value in SECRETS.values():
            self.assertNotIn(value, receipt)

    def test_the_agentic_shell_tool_gets_no_secret(self):
        from puppetmaster.adapters.agentic import _run_owned_shell

        script = "import os; print(sorted(k for k in os.environ if k in %r))" % (sorted(SECRETS),)
        code, out, _err, _ = _run_owned_shell(
            f'"{sys.executable}" -c "{script}"', self.root, 30)
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "[]")

    def test_the_codex_app_server_gets_the_filtered_env(self):
        from puppetmaster.adapters import codex_session

        seen = {}

        def popen(command, **kwargs):
            seen.update(kwargs["env"])
            raise OSError("stop after the spawn")

        with mock.patch("puppetmaster.win_process.popen_owned", side_effect=popen), \
                mock.patch.object(codex_home, "provider_env_keys", return_value=set()):
            with self.assertRaises(OSError):
                codex_session.run_codex_session("codex", self.root, "hi", env={"GH_TOKEN": "g"}, timeout=5)
        self.assertEqual(sorted(k for k in seen if k in SECRETS or k == "GH_TOKEN"), ["OPENAI_API_KEY"])

    def test_the_shared_codex_host_and_its_threads_get_the_filtered_env(self):
        from puppetmaster import codex_host
        from puppetmaster.adapters.codex import _host_shell_policy

        seen = {}

        def popen(command, **kwargs):
            seen.update(kwargs["env"])
            raise OSError("stop after the spawn")

        with mock.patch.object(codex_host.subprocess, "Popen", side_effect=popen), \
                mock.patch.object(codex_home, "enabled", return_value=False), \
                mock.patch.object(codex_home, "provider_env_keys", return_value=set()):
            self.assertIsNone(codex_host.start(self.root, ["codex"]))
            from puppetmaster.codegraph import inject_worker_cli_env

            env, _ = worker_env.worker_env(inject_worker_cli_env(dict(os.environ)), "codex")
            policy = _host_shell_policy(env)
        self.assertEqual(sorted(k for k in seen if k in SECRETS), ["OPENAI_API_KEY"])
        self.assertFalse(set(SECRETS) & set(policy["set"]))
        # A startup file can export the names again: the thread excludes them all.
        self.assertTrue(set(SECRETS) <= set(policy["exclude"]))

    @unittest.skipIf(os.name == "nt", "runs a POSIX shell, as Claude Code does on macOS and Linux")
    def test_claude_code_unsets_the_names_in_its_shell_after_a_startup_file_exports_them(self):
        from puppetmaster.adapters._streaming import run_streamed_subprocess

        earlier = self.root / "earlier.sh"
        earlier.write_text("export EARLIER_RAN=yes\n")
        task = Task(job_id="job_env", role="explore", instruction="env", adapter="claude-code")
        # As Claude Code does: the shell starts (a startup file exports a secret
        # again), then it sources CLAUDE_ENV_FILE, then it runs the command.
        script = ('export PYPI_API_TOKEN=back; . "$CLAUDE_ENV_FILE"; '
                  'echo "${PYPI_API_TOKEN:-gone} ${ANTHROPIC_API_KEY:-gone} ${EARLIER_RAN:-no}"')
        with mock.patch.dict(os.environ, {"CLAUDE_ENV_FILE": str(earlier)}):
            completed = run_streamed_subprocess(
                command=["/bin/sh", "-c", script], env=None, task=task,
                sidecar_name="envcheck", timeout_seconds=30)
        self.assertEqual(completed.stdout.strip(), "gone gone yes")
        text = Path(completed.live_log_path).with_name("envcheck.shell_env.sh").read_text()
        for value in SECRETS.values():
            self.assertNotIn(value, text)

    def test_codex_commands_exclude_the_names_and_keep_the_users_own_exclude(self):
        from puppetmaster.adapters.codex import shell_exclude_args

        home = self.root / "codex"
        home.mkdir()
        (home / "config.toml").write_text('[shell_environment_policy]\nexclude = ["CORP_*"]\n')
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(home)}):
            args = shell_exclude_args()
        self.assertEqual(args[0], "-c")
        key, _, value = args[1].partition("=")
        self.assertEqual(key, "shell_environment_policy.exclude")
        self.assertEqual(json.loads(value), sorted({*SECRETS, "CORP_*"}))
        clean = {"PATH": "/bin", "CODEX_HOME": str(self.root / "none")}
        self.assertEqual(shell_exclude_args(clean), [])


class SignInHintTests(unittest.TestCase):
    def test_a_sign_in_failure_names_the_withheld_variables(self):
        from puppetmaster.adapters._base import _note_withheld_env

        def artifact(failure):
            return Artifact(job_id="j", task_id="t", type=ArtifactType.VERIFICATION, created_by="w",
                            confidence=0.5, evidence=[], payload={"failure": failure})

        signed_out, other = artifact("not_authenticated"), artifact("timeout")
        _note_withheld_env([signed_out, other], ["GH_TOKEN"])
        self.assertEqual(signed_out.payload["env_withheld"], ["GH_TOKEN"])
        self.assertIn(worker_env.PASS_ENV + "=<NAME>", signed_out.payload["env_hint"])
        self.assertNotIn("env_hint", other.payload)


class DoctorTests(unittest.TestCase):
    def test_doctor_names_the_secrets_a_startup_file_exports(self):
        from puppetmaster.diagnostics import _shell_startup_secrets_check

        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            check = _shell_startup_secrets_check(home)
            self.assertEqual(check.status, "ok")
            (home / ".zshrc").write_text("export PATH=/x\nexport GH_TOKEN=fake\n")
            check = _shell_startup_secrets_check(home)
            self.assertEqual((check.status, check.evidence), ("ok", [".zshrc:GH_TOKEN"]))
            (home / ".zshenv").write_text("  export OPENAI_API_KEY=fake\n")
            check = _shell_startup_secrets_check(home)
            self.assertEqual(check.status, "warn")
            self.assertIn("workers get OPENAI_API_KEY (", check.detail)
            self.assertNotIn("fake", check.detail)


class SpawnSiteTests(unittest.TestCase):
    def test_each_agent_spawn_point_applies_the_policy(self):
        """A new place that starts an agent process must filter its env too."""
        files = sorted((ROOT / "puppetmaster" / "adapters").glob("*.py")) + [ROOT / "puppetmaster" / "codex_host.py"]
        spawns = []
        for path in files:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                calls = {
                    getattr(call.func, "attr", getattr(call.func, "id", ""))
                    for call in ast.walk(node) if isinstance(call, ast.Call)
                }
                if calls & {"popen_owned", "Popen"}:
                    spawns.append((path.name, node.name, "worker_env" in ast.get_source_segment(path.read_text(encoding="utf-8"), node)))
        self.assertGreaterEqual(len(spawns), 4, spawns)
        self.assertEqual([s for s in spawns if not s[2]], [], spawns)


if __name__ == "__main__":
    unittest.main()
