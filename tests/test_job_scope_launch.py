"""Scope transport through public launch boundaries and actual local jobs."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
import hermetic_env  # noqa: F401

from puppetmaster.cli import build_parser
from puppetmaster.swarm_launch import detach_analysis_swarm


from puppetmaster.identity import make_ref

_CLI_TIMEOUT = 90 if sys.platform == "win32" else 30



def _test_reference(root, job_id, *, expected_incarnation=None, launch_binding=False):
    assert launch_binding is True
    return make_ref(root, job_id, "00000000-0000-4000-8000-000000000001")


class JobScopeLaunchTests(unittest.TestCase):

    @patch("puppetmaster.identity.reference_at", new=_test_reference)
    def test_detached_cli_transports_scope_in_parseable_command(self):
        fields = dict(origin="host", project_id="p", session_id="s")
        with TemporaryDirectory() as tmp:
            process = MagicMock(pid=1234)
            process.poll.return_value = 0
            with patch("puppetmaster.swarm_launch.subprocess.Popen", return_value=process) as popen, \
                 patch("puppetmaster.swarm_launch.wait_for_job_id", return_value="job_test"):
                detach_analysis_swarm(goal="audit", roles=["explore"], adapter="codex",
                    state_dir=Path(tmp), cwd=tmp, **fields)
            command = popen.call_args.args[0]
            parsed = build_parser().parse_args(command[command.index("puppetmaster") + 1:])
            for name, value in fields.items():
                self.assertEqual(getattr(parsed, name), value)
