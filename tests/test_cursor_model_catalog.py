"""Cursor SDK workers share one cached model catalog instead of each calling get_models."""
from __future__ import annotations

import json
import os
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hermetic_env  # noqa: F401,E402

from puppetmaster import cursor_discovery  # noqa: E402
from puppetmaster.cursor_discovery import (  # noqa: E402
    CursorDiscoveryError,
    local_model_catalog_json,
)

ENV = {"CURSOR_API_KEY": "key-a"}
CATALOG = [{"id": "composer-2.5", "displayName": "Composer", "parameters": [{"id": "fast"}]},
           {"id": "grok-4.6", "aliases": ["grok-4-6"]}]


class CatalogCacheTests(unittest.TestCase):
    def setUp(self):
        import tempfile

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = patch.dict(os.environ, {"PUPPETMASTER_HOME": tmp.name})
        home.start()
        self.addCleanup(home.stop)
        self.calls = 0
        self.clock = 1000.0

    def fetch(self):
        self.calls += 1
        return CATALOG

    def catalog(self, model, env=ENV):
        return local_model_catalog_json(model, env=env, fetch=self.fetch, now=lambda: self.clock)

    def test_parallel_starts_fetch_once_and_get_id_and_aliases_only(self):
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.catalog("composer-2.5")))
                   for _ in range(16)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(self.calls, 1)
        self.assertEqual({json.dumps(json.loads(r)) for r in results},
                         {json.dumps([{"id": "composer-2.5"}, {"id": "grok-4.6", "aliases": ["grok-4-6"]}])})

    def test_a_failed_refresh_backs_off_and_lets_the_sdk_fetch(self):
        def failing():
            self.calls += 1
            raise CursorDiscoveryError("rate limited")

        for _ in range(5):
            self.assertIsNone(local_model_catalog_json("composer-2.5", env=ENV, fetch=failing,
                                                       now=lambda: self.clock))
        self.assertEqual(self.calls, 1)
        self.clock += 61
        self.assertIsNotNone(self.catalog("composer-2.5"))

    def test_cache_never_holds_the_key(self):
        self.catalog("composer-2.5")
        path = cursor_discovery._catalog_cache_path("key-a")
        self.assertNotIn("key-a", path.read_text() + str(path))


if __name__ == "__main__":
    unittest.main()
