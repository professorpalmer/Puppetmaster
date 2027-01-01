"""The small browser of the agents: install, choice of browser, typed commands."""
from __future__ import annotations

import hashlib
import io
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401,E402

from puppetmaster import browser_cdp, small_browser as s

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"


class SmallBrowserTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        env = {k: v for k, v in os.environ.items() if not k.startswith("PM_BROWSER")}
        for patch in (mock.patch.dict(os.environ, env, clear=True),
                      mock.patch.object(s.Path, "home", return_value=self.home),
                      mock.patch.object(s, "_platform", return_value="linux64"),
                      mock.patch.object(s, "_retry_at", 0.0)):
            patch.start()
            self.addCleanup(patch.stop)

    def _serve(self, script: str, sha256: str = "") -> None:
        packed = io.BytesIO()
        with zipfile.ZipFile(packed, "w") as z:
            item = zipfile.ZipInfo("chrome-headless-shell-linux64/chrome-headless-shell")
            item.external_attr = 0o755 << 16
            z.writestr(item, script)
        data = packed.getvalue()
        sums = {"linux64": sha256 or hashlib.sha256(data).hexdigest()}
        for patch in (mock.patch.object(s, "_SHA256", sums),
                      mock.patch.object(s.urllib.request, "urlopen", side_effect=lambda *a, **k: io.BytesIO(data))):
            patch.start()
            self.addCleanup(patch.stop)

    def _files(self) -> list:
        return sorted(p.name for p in (self.home / ".puppetmaster" / "browser").iterdir() if not p.name.endswith(".lock"))

    @unittest.skipIf(os.name == "nt", "the fake program is a shell script")
    def test_the_first_use_installs_it_one_time(self):
        self._serve("#!/bin/sh\necho ok\n")
        found = s.ready()
        self.assertEqual(found, s.program())
        self.assertTrue(os.access(str(found), os.X_OK))
        self.assertEqual(s.ready(), found)
        self.assertEqual(s.urllib.request.urlopen.call_count, 1)
        self.assertEqual(self._files(), [s.VERSION])

    def test_a_wrong_checksum_installs_nothing_and_waits_before_the_next_try(self):
        self._serve("#!/bin/sh\n", sha256="0" * 64)
        self.assertIsNone(s.ready())
        self.assertIsNone(s.ready())
        self.assertEqual(s.urllib.request.urlopen.call_count, 1)
        self.assertEqual(self._files(), [])

    @unittest.skipIf(os.name == "nt", "the fake program is a shell script")
    def test_a_program_that_does_not_run_here_is_not_loaded_again(self):
        self._serve("#!/bin/sh\necho no libnss3\nexit 127\n")
        self.assertIsNone(s.ready())
        self.assertIsNone(s.program())
        self.assertEqual(self._files(), [s.VERSION + ".unusable"])

    def test_chrome_opens_windows_and_reads_named_profiles(self):
        with mock.patch.object(s, "ready", return_value="/small"):
            self.assertEqual(browser_cdp._small_browser(False), "/small")
            self.assertIsNone(browser_cdp._small_browser(True))
            os.environ["PM_BROWSER_USER_DATA_DIR"] = "/profile"
            self.assertIsNone(browser_cdp._small_browser(False))
            os.environ["PM_BROWSER_SMALL"] = "1"
            self.assertEqual(browser_cdp._small_browser(False), "/small")
            os.environ["PM_BROWSER_CHROME"] = "/mine"
            self.assertIsNone(browser_cdp._small_browser(False))

    def test_a_worker_ends_the_browser_that_only_it_uses(self):
        class Socket:
            def close(self):
                pass

        def run(**env):
            session = browser_cdp._Session()
            os.environ.pop("PM_BROWSER_CDP_PORT", None)
            with mock.patch.dict(os.environ, env), \
                    mock.patch.object(s, "ready", return_value="/small"), \
                    mock.patch.object(browser_cdp, "_find_chrome", return_value="/chrome"), \
                    mock.patch.object(browser_cdp, "_wait_for_page_ws", side_effect=lambda port, sec: "ws" if sec == 20 else None), \
                    mock.patch.object(browser_cdp, "_WS", return_value=Socket()), \
                    mock.patch.object(session, "_cmd"), \
                    mock.patch.object(browser_cdp.subprocess, "Popen"), \
                    mock.patch("puppetmaster.win_process.popen_owned"), \
                    mock.patch.object(browser_cdp, "_stop_chrome_proc", return_value=True) as stop:
                self.assertIsNone(session.ensure())
                session.shutdown()
                return stop.called

        self.assertTrue(run())
        self.assertTrue(run(PM_BROWSER_ISOLATE_KEY="job:task"))
        self.assertFalse(run(PM_BROWSER_CDP_PORT="9"))
        self.assertFalse(run(PM_BROWSER_HEADED="1", PM_BROWSER_USER_DATA_DIR=str(self.home / "mine")))

    def test_a_browser_that_gives_no_page_ends(self):
        session = browser_cdp._Session()
        with mock.patch.object(s, "ready", return_value="/small"), \
                mock.patch.object(tempfile, "tempdir", str(self.home)), \
                mock.patch.object(browser_cdp, "_wait_for_page_ws", return_value=None), \
                mock.patch("puppetmaster.win_process.popen_owned"), \
                mock.patch.object(browser_cdp, "_stop_chrome_proc", return_value=True) as stop:
            self.assertIn("no DevTools page", session.ensure())
            self.assertEqual(stop.call_count, 1)
            self.assertEqual(list(self.home.glob("pm-cdp-*")), [])
            with mock.patch("puppetmaster.win_process.popen_owned", side_effect=OSError("gone")):
                self.assertIn("gone", session.ensure())
            self.assertEqual(list(self.home.glob("pm-cdp-*")), [])
            self.assertEqual(stop.call_count, 2)
            # "Attach only" never starts a browser, also with no port.
            os.environ["PM_BROWSER_ATTACH_ONLY"] = "1"
            self.assertIn("PM_BROWSER_CDP_PORT", session.ensure())
            self.assertEqual(stop.call_count, 2)

    @unittest.skipIf(os.name == "nt", "a Mac path has no backslash")
    def test_a_typed_chrome_command_uses_it_on_a_mac(self):
        small = "/home/me/.puppetmaster/browser/%s/chrome" % s.VERSION
        found = "/home/me/.puppetmaster/browser/%s/%s" % (s.VERSION, s._inside("mac-arm64").as_posix())
        with mock.patch.object(s.sys, "platform", "darwin"), mock.patch.object(s, "ready", return_value=found):
            for command, expected in (
                ('"%s" --headless=new --screenshot=a.png x' % CHROME, small + " --headless=new --screenshot=a.png x"),
                (CHROME.replace(" ", "\\ ") + " --headless x", small + " --headless x"),
                ('C="%s"; "$C" --headless x' % CHROME, 'C=%s; "$C" --headless x' % small),
                # Only the start with no window changes.
                ('"%s" https://a.example; "%s" --headless $((1<<2))' % (CHROME, CHROME),
                 '"%s" https://a.example; %s --headless $((1<<2))' % (CHROME, small)),
                ("google-chrome 'http://a/?x=1&y=2;z' 2>&1 --headless", small + " 'http://a/?x=1&y=2;z' 2>&1 --headless"),
                ("google-chrome $(google-chrome --headless x)", "google-chrome $(%s --headless x)" % small),
                ("for i in 1 2; do google-chrome --headless x; done", "for i in 1 2; do %s --headless x; done" % small),
            ):
                changed, note = s.for_command(command)
                self.assertEqual(changed, expected)
                self.assertIn(small, note)
            for command in (
                '"%s" https://example.com' % CHROME,
                '"%s" --headless --user-data-dir="$HOME/Library/Application Support/Google/Chrome"' % CHROME,
                '"$HOME%s" --headless x' % CHROME,
                '"%s Helper" --headless x' % CHROME,
                'C="%s"; "$C" --headless x; "$C" https://a.example' % CHROME,
                "google-chrome x  # not --headless",
                'google-chrome "--headless x"',
                "ls /tmp/google-chrome --headless",
                "my-tool --profile=google-chrome --headless",
            ):
                self.assertEqual(s.for_command(command), (command, ""))
            # The text of a file stays as it is. The note names the path.
            command = "cat > a.py <<'E'\nrun(['%s', '--headless'])\nE" % CHROME
            changed, note = s.for_command(command)
            self.assertEqual(changed, command)
            self.assertIn(small, note)


if __name__ == "__main__":
    unittest.main()
