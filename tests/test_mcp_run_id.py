"""Regression: concurrent MCP/swarm launches must not share run_id / log paths."""

from __future__ import annotations

import concurrent.futures
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from puppetmaster.mcp_server import start_cli
from puppetmaster.run_id import write_exclusive_run_text
from tests.run_id_mp_worker import FROZEN_MS, FROZEN_PID


def _assert_prefixed_run_id(test: unittest.TestCase, run_id: str, prefix: str) -> None:
    legacy = f"{prefix}_{FROZEN_MS}_{FROZEN_PID}"
    test.assertNotEqual(run_id, legacy)
    test.assertTrue(run_id.startswith(f"{legacy}_"))
    # Trailing fields are seq (hex) + entropy (8 hex chars).
    suffix = run_id[len(legacy) + 1 :]
    seq, entropy = suffix.rsplit("_", 1)
    test.assertTrue(seq)
    test.assertRegex(seq, r"^[0-9a-f]+$")
    test.assertEqual(len(entropy), 8)
    test.assertRegex(entropy, r"^[0-9a-f]{8}$")


from puppetmaster.identity import make_ref


def _test_reference(root, job_id, *, expected_incarnation=None, launch_binding=False):
    assert launch_binding is True
    return make_ref(root, job_id, "00000000-0000-4000-8000-000000000001")


class NewRunIdConcurrencyTests(unittest.TestCase):

    def test_write_exclusive_run_text_fails_closed_and_cleans_partial(self) -> None:
        with TemporaryDirectory() as tmp:
            config_dir = Path(tmp)
            occupied_id = "swarm_config_1_1_0_ffffffff"
            (config_dir / f"{occupied_id}.json").write_text("occupied", encoding="utf-8")
            with patch("puppetmaster.run_id.new_run_id", return_value=occupied_id):
                with self.assertRaises(FileExistsError) as ctx:
                    write_exclusive_run_text(
                        config_dir,
                        "swarm_config",
                        '{"never": true}',
                        suffix=".json",
                        max_attempts=3,
                    )
            self.assertIn("could not reserve exclusive", str(ctx.exception))
            self.assertEqual(
                (config_dir / f"{occupied_id}.json").read_text(encoding="utf-8"),
                "occupied",
            )

            # Write failure after exclusive create must unlink the partial file.
            partial_id = "swarm_config_1_1_1_11111111"
            real_open = Path.open

            def open_then_fail_write(self, mode="r", *args, **kwargs):
                handle = real_open(self, mode, *args, **kwargs)
                if "x" in mode:

                    def boom(_data: str) -> int:
                        raise OSError("disk full")

                    handle.write = boom  # type: ignore[method-assign]
                return handle

            with patch(
                "puppetmaster.run_id.new_run_id", return_value=partial_id
            ), patch.object(Path, "open", open_then_fail_write):
                with self.assertRaises(OSError):
                    write_exclusive_run_text(
                        config_dir,
                        "swarm_config",
                        '{"partial": true}',
                        suffix=".json",
                    )
            self.assertFalse((config_dir / f"{partial_id}.json").exists())


class StartCliLogIsolationTests(unittest.TestCase):
    @patch("puppetmaster.identity.reference_at", new=_test_reference)
    def test_start_cli_concurrent_launches_do_not_share_log_paths(self) -> None:
        def fake_popen(*_args, **_kwargs):
            process = MagicMock()
            process.pid = 4242
            process.poll.return_value = None
            process.wait.return_value = 0
            return process

        job_counter = iter(range(1, 100))

        def fake_wait_for_job_id(stdout_path, stderr_path, process, timeout_seconds=None):
            digest = Path(stdout_path).name
            return f"job_{digest.split('.')[0][-12:]}_{next(job_counter)}"

        with TemporaryDirectory() as tmp:
            args = {"cwd": tmp, "state_dir": ".pm-test"}
            with patch(
                "puppetmaster.run_id.time.time", return_value=FROZEN_MS / 1000.0
            ), patch(
                "puppetmaster.run_id.os.getpid", return_value=FROZEN_PID
            ), patch(
                "puppetmaster.mcp_server.subprocess.Popen", side_effect=fake_popen
            ), patch(
                "puppetmaster.mcp_server.wait_for_job_id", side_effect=fake_wait_for_job_id
            ), patch(
                "puppetmaster.mcp_server._track_async_process"
            ):
                with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                    futures = [
                        pool.submit(start_cli, ["cursor", "review", "goal"], args)
                        for _ in range(16)
                    ]
                    results = [future.result(timeout=30) for future in futures]

            bodies = [json.loads(result["content"][0]["text"]) for result in results]
            run_ids = [body["run_id"] for body in bodies]
            job_ids = [body["job_id"] for body in bodies]
            stdout_paths = [body["stdout_path"] for body in bodies]
            stderr_paths = [body["stderr_path"] for body in bodies]

            self.assertEqual(len(run_ids), len(set(run_ids)))
            self.assertEqual(len(job_ids), len(set(job_ids)))
            self.assertEqual(len(stdout_paths), len(set(stdout_paths)))
            self.assertEqual(len(stderr_paths), len(set(stderr_paths)))

            run_dir = Path(tmp) / ".pm-test" / "mcp-runs"
            for path in stdout_paths + stderr_paths:
                self.assertTrue(Path(path).is_file())
                self.assertEqual(Path(path).parent, run_dir)

            for run_id in run_ids:
                _assert_prefixed_run_id(self, run_id, "mcp")



if __name__ == "__main__":
    unittest.main()
