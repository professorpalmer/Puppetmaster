from __future__ import annotations

import argparse
import unittest

from puppetmaster.cli.helpers import (
    append_allowed_models_cli_flags,
    routing_payload_from_args,
)



class AppendAllowedModelsFlagTests(unittest.TestCase):

    def test_forwarded_empty_flag_round_trips_to_empty_allowlist(self) -> None:
        command: list[str] = []
        append_allowed_models_cli_flags(command, [])
        args = argparse.Namespace(auto_route=True, allowed_models=command[1::2])
        payload = routing_payload_from_args(args, adapter="cursor")
        self.assertEqual(payload.get("allowed_model_ids"), [])


if __name__ == "__main__":
    unittest.main()
