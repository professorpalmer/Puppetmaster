"""Regression tests for two bind_dashboard_server bugs.

a33abbb6-1: an IPv6 loopback host failed with gaierror on an AF_INET socket.
a33abbb6-2: the exhausted-range error named ports above 65535.
"""
from __future__ import annotations

import errno
import unittest
from unittest import mock

from puppetmaster import dashboard
from puppetmaster.dashboard import bind_dashboard_server, make_handler


def _handler():
    return make_handler(lambda: None)



class _AlwaysTaken:
    """Stands in for a server class whose every port is in use."""

    tried = []

    def __init__(self, address, handler):
        _AlwaysTaken.tried.append(address[1])
        raise OSError(errno.EADDRINUSE, "in use")



class ExhaustedRangeMessageTests(unittest.TestCase):
    def _exhaust(self, port: int, max_attempts: int) -> str:
        _AlwaysTaken.tried = []
        with mock.patch.object(
            dashboard, "_dashboard_server_class", lambda host="": _AlwaysTaken
        ):
            with self.assertRaises(OSError) as ctx:
                bind_dashboard_server(
                    "127.0.0.1", port, _handler(), max_attempts=max_attempts
                )
        return str(ctx.exception)

    def test_range_at_ceiling_names_only_tried_ports(self) -> None:
        message = self._exhaust(65534, 5)
        self.assertEqual(_AlwaysTaken.tried, [65534, 65535])
        self.assertIn("in 65534-65535 on 127.0.0.1", message)
        self.assertNotIn("65536", message)
        self.assertNotIn("65538", message)


if __name__ == "__main__":
    unittest.main()
