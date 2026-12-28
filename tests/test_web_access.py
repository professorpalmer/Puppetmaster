"""Web search and page reading for agentic workers, with no real site."""

import http.client
import io
import json
import os
import socket
import sys
import threading
import time
import types
import unittest
import urllib.error
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from puppetmaster import web_access
from puppetmaster.cancellation import JobCancelled

_PAGE = """<html><head><title>T</title><script>var hidden = 1;</script><body>
<h1>Caf&eacute;</h1><p>First<br>second</p><style>p{}</style><p>Last</p></body></html>"""
_RESULTS = """<div class="result results_links"><h2><a class="result__a"
 href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.org%2Fa%3Fb%3D1&amp;rut=x">A <b>title</b></a></h2>
 <a class="result__snippet" href="#">Some <b>text</b></a></div>
<div class="result result--ad"><a class="result__a" href="https://ads.example/">Ad</a></div>"""


class _Site(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        self.server.seen.append(self.path)
        status, headers, body = self.server.answer(self.path)
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class WebTestCase(unittest.TestCase):
    def setUp(self):
        web_access._cache.clear()
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for patcher in (
            patch("puppetmaster.state.app_state_root", return_value=Path(folder.name)),
            patch.dict(os.environ, {web_access.SEARCH_URL_ENV: "", web_access.SEARCH_TOKEN_ENV: ""}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        for name in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
            os.environ.pop(name, None)

    def site(self, answer):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Site)
        server.answer, server.seen, server.daemon_threads = answer, [], True
        server.socket.listen(128)  # Windows refuses what the queue cannot hold.
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def public(self, server):
        """Let the names of the test lead to *server*, as if it had a public address."""
        real = socket.create_connection

        def connect(address, *args, **kwargs):
            return real(server.server_address if address[0] == "93.184.216.34" else address, *args, **kwargs)

        names = {"site.example": "93.184.216.34", "inside.example": "10.0.0.7", "html.duckduckgo.com": "93.184.216.34",
                 "en.wikipedia.org": "93.184.216.34"}

        def look_up(host, port, *_args, **_kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (names.get(host, host), port))]

        for patcher in (patch("puppetmaster.web_access.socket.create_connection", connect),
                        patch("puppetmaster.web_access.socket.getaddrinfo", look_up)):
            patcher.start()
            self.addCleanup(patcher.stop)


class AddressTests(WebTestCase):
    def test_only_public_addresses(self):
        for address in ("127.0.0.1", "10.1.2.3", "192.168.0.1", "172.16.0.1", "169.254.169.254", "100.100.100.200",
                        "0.0.0.0", "224.0.0.1", "::1", "fe80::1%en0", "fd00::1", "::ffff:127.0.0.1",
                        "64:ff9b::a9fe:a9fe", "2002:7f00:1::", "::7f00:1", "::ffff:0:a9fe:a9fe", "nonsense"):
            with self.subTest(address=address):
                self.assertFalse(web_access.is_public_address(address))
        for address in ("93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946", "::ffff:93.184.216.34"):
            with self.subTest(address=address):
                self.assertTrue(web_access.is_public_address(address))

    def test_refused_addresses(self):
        for url in ("file:///etc/passwd", "ftp://example.org/", "http://localhost:1/", "http://127.0.0.1/", "http://2130706433/",
                    "http://0x7f.1/", "http://[::1]/", "http://metadata.google.internal/", "http://localhost./",
                    "http://10.0.0.1\\@example.org/", "http://example.org\n/", "http://", "http://a:99999/", ""):
            with self.subTest(url=url):
                self.assertTrue(web_access.web_fetch(url).startswith("error: "), url)

    def test_one_private_address_of_a_name_is_enough(self):
        found = [(2, 1, 6, "", ("93.184.216.34", 80)), (2, 1, 6, "", ("127.0.0.1", 80))]
        with patch("puppetmaster.web_access.socket.getaddrinfo", return_value=found):
            with self.assertRaises(web_access.UnsafeAddress):
                web_access.check_address("http://two.example/")

    def test_the_password_of_an_address_is_not_in_the_answer(self):
        self.assertNotIn("secret", web_access.web_fetch("http://user:secret@127.0.0.1/"))


class FetchTests(WebTestCase):
    def test_page_text(self):
        server = self.site(lambda path: (200, {"Content-Type": "text/html; charset=utf-8"}, _PAGE.encode()))
        self.public(server)
        self.assertEqual(web_access.web_fetch("http://site.example/a b?q=é"), "Café\nFirst\nsecond\nLast")
        self.assertEqual(server.seen, ["/a%20b?q=%C3%A9"])

    def test_a_redirect_is_checked_again(self):
        def answer(path):
            targets = {"/ok": "http://site.example/end", "/name": "http://inside.example/", "/ip": "http://127.0.0.1:1/",
                       "/meta": "http://169.254.169.254/latest/", "/file": "file:///etc/passwd"}
            if path in targets:
                return 302, {"Location": targets[path]}, b""
            return 200, {"Content-Type": "text/plain"}, b"the end"

        server = self.site(answer)
        self.public(server)
        self.assertEqual(web_access.web_fetch("http://site.example/ok"), "the end")
        for path in ("/name", "/ip", "/meta", "/file"):
            with self.subTest(path=path):
                self.assertTrue(web_access.web_fetch("http://site.example" + path).startswith("error: "))
        self.assertEqual(server.seen, ["/ok", "/end", "/name", "/ip", "/meta", "/file"])

    def test_size_limit_binary_and_errors(self):
        def answer(path):
            if path == "/long":
                return 200, {"Content-Type": "text/plain"}, b"x" * 50_000
            if path == "/image":
                return 200, {"Content-Type": "image/png"}, b"\x89PNG\x00"
            return 404, {}, b"no"

        self.public(self.site(answer))
        text = web_access.web_fetch("http://site.example/long")
        self.assertLess(len(text), web_access.FETCH_CHAR_LIMIT + 200)
        self.assertIn("cut at 16000 characters", text)
        self.assertEqual(web_access.web_fetch("http://site.example/image"), "error: this address is not text (image/png)")
        self.assertTrue(web_access.web_fetch("http://site.example/none").startswith("error: HTTP 404"))

    def test_a_page_that_never_ends_has_a_limit(self):
        class Slow:
            def read1(self, _size):
                clock[0] += 10
                return b"x"

        clock = [0.0]
        with patch("puppetmaster.web_access.time.monotonic", lambda: clock[0]):
            with self.assertRaises(TimeoutError):
                web_access._read(Slow(), 1000)

    def test_a_file_page_of_github_is_read_raw(self):
        raw = "https://raw.githubusercontent.com/o/r"
        for url, first in (("https://github.com/o/r", f"{raw}/HEAD/README.md"),
                           ("https://github.com/o/r/blob/main/a/b.py", f"{raw}/main/a/b.py"),
                           ("https://github.com/o/r/issues/1", "https://github.com/o/r/issues/1")):
            with self.subTest(url=url):
                candidates = web_access._raw_candidates(url)
                self.assertEqual(candidates[0], first)
                self.assertEqual(candidates[-1], url)


class SearchTests(WebTestCase):
    def test_results_of_the_default_site(self):
        self.assertEqual(web_access._parse_results(_RESULTS), [
            {"title": "A title", "url": "https://example.org/a?b=1", "snippet": "Some text"}])

    def test_own_search_server(self):
        body = b'{"results": [{"title": "One", "url": "https://one.example/", "content": "about one"}, {"url": "ftp://x"}]}'
        server = self.site(lambda path: (200, {"Content-Type": "application/json"}, body))
        os.environ[web_access.SEARCH_URL_ENV] = f"http://127.0.0.1:{server.server_port}/s?format=json&q={{query}}"
        self.assertEqual(web_access.web_search("a  b&c"), "1. One\n   https://one.example/\n   about one")
        self.assertEqual(web_access.web_search("a b&c"), "1. One\n   https://one.example/\n   about one")
        self.assertEqual(server.seen, ["/s?format=json&q=a%20b%26c"])
        self.assertEqual(web_access.web_search("  "), "error: the query is empty")

    def test_the_query_goes_into_each_form_of_an_address(self):
        for template, expected in {
            "http://s/?q={query}&f=json": "http://s/?q=a%20b&f=json",
            "http://s/search": "http://s/search?q=a%20b",
            "http://s/search?f=json#top": "http://s/search?f=json&q=a%20b",
            "http://s/search?f=json&q=": "http://s/search?f=json&q=a%20b",
        }.items():
            self.assertEqual(web_access._with_query(template, "a b"), expected)

    def test_links_and_line_breaks_of_results(self):
        page = """<div class="result"><a class="result__a" href="HTTPS://a.example/?uddg=1">One<br>two</a>
            <a class="result__snippet">first<br>second</a></div>"""
        self.assertEqual(web_access._parse_results(page), [
            {"title": "One two", "url": "HTTPS://a.example/?uddg=1", "snippet": "first second"}])

    def test_a_closed_connection_is_tried_again(self):
        os.environ[web_access.SEARCH_URL_ENV] = "http://127.0.0.1:1/"
        for failures, expected in ((3, "No results. Try other words."), (4, "error: the search failed: closed")):
            answers = [urllib.error.URLError(ConnectionResetError("closed"))] * failures + [(200, "")]
            with patch.object(web_access, "_ask", side_effect=answers), patch.object(web_access, "sleep_or_cancel"):
                self.assertEqual(web_access.web_search(f"q{failures}"), expected)

    def test_articles_and_marked_titles(self):
        answer = {"query": {"search": [{"title": ""}, {"title": " A  b "}]}}
        self.assertEqual([row["url"] for row in web_access._parse_results(json.dumps(answer))],
                         ["https://en.wikipedia.org/wiki/A_b"])
        answer = {"web": {"results": [{"title": "<strong>A</strong> &amp; b", "url": "https://x.example/"}]}}
        self.assertEqual(web_access._parse_results(json.dumps(answer))[0]["title"], "A & b")

    def test_own_server_with_a_key(self):
        body = b'{"web": {"results": [{"title": "B", "url": "https://b.example/", "description": "a <strong>b</strong>"}]}}'
        headers = []
        server = self.site(lambda path: (302, {"Location": "/other"}, b"") if path.startswith("/moved") else (200, {}, body))
        real = _Site.do_GET
        with patch.object(_Site, "do_GET", lambda handler: (headers.append(handler.headers.get("X-Key")), real(handler))):
            os.environ[web_access.SEARCH_TOKEN_ENV] = "X-Key: k:1"
            os.environ[web_access.SEARCH_URL_ENV] = f"http://127.0.0.1:{server.server_port}/search"
            self.assertEqual(web_access.web_search("a"), "1. B\n   https://b.example/\n   a b")
            os.environ[web_access.SEARCH_URL_ENV] = f"http://127.0.0.1:{server.server_port}/moved"
            self.assertEqual(web_access.web_search("a"), "error: the search failed: HTTP 302 Found")
        self.assertEqual(headers, ["k:1", "k:1"])

    def test_fifty_searches_pass_an_own_server_with_no_room(self):
        lock, busy, refused = threading.Lock(), [0], []

        def answer(path):
            with lock:
                if busy[0] >= 5:
                    refused.append(path)
                    return 429, {}, b""
                busy[0] += 1
            time.sleep(0.05)
            with lock:
                busy[0] -= 1
            return 200, {}, ('{"results": [{"title": "T", "url": "https://%s.example/"}]}' % path[-3:]).encode()

        server = self.site(answer)
        os.environ[web_access.SEARCH_URL_ENV] = f"http://127.0.0.1:{server.server_port}/s"
        self.assertEqual(self._fifty(), {n: f"1. T\n   https://n{n}.example/" for n in range(10, 60)})
        self.assertGreater(len(refused), 0)

    def _fifty(self):
        found = {}
        threads = [threading.Thread(target=lambda n=n: found.update({n: web_access.web_search(f"n{n}")}))
                   for n in range(10, 60)]
        [thread.start() for thread in threads]
        [thread.join(60) for thread in threads]
        return found

    def test_a_refusal_does_not_wait_behind_the_queue(self):
        """A slow disk (a CI machine with Windows) let 36 searches through before the note was written."""
        from puppetmaster import fs_permissions
        write = fs_permissions.write_private_text

        def slow(*args, **kwargs):
            time.sleep(0.15)
            write(*args, **kwargs)

        with patch.object(fs_permissions, "write_private_text", slow):
            self._one_refusal()

    @unittest.skipIf(os.name == "nt", "POSIX modes")
    def test_each_new_folder_of_a_private_file_is_private(self):
        from puppetmaster.fs_permissions import write_private_text
        with TemporaryDirectory() as tmp:
            write_private_text(Path(tmp) / "a" / "b" / ("n" * 240), "x")
            self.assertEqual([oct((Path(tmp) / name).stat().st_mode & 0o777) for name in ("a", "a/b")], ["0o700"] * 2)

    def test_windows_waits_for_a_reader_of_the_file(self):
        from puppetmaster import fs_permissions
        calls, replace = [], os.replace

        def busy(*args):
            calls.append(args)
            if len(calls) < 4:
                raise PermissionError(13, "in use")
            replace(*args)

        with TemporaryDirectory() as tmp, patch.object(fs_permissions.os, "replace", busy):
            with self.assertRaises(PermissionError), patch.object(fs_permissions, "_WINDOWS", False):
                fs_permissions.write_private_text(Path(tmp) / "a", "x", lock=False)
            with patch.object(fs_permissions, "_WINDOWS", True):
                fs_permissions.write_private_text(Path(tmp) / "a", "x", lock=False)
            self.assertEqual((Path(tmp) / "a").read_text(), "x")

    def test_one_refusal_sends_all_fifty_to_wikipedia(self):
        self.assertLess(self._one_refusal(), 15)

    def _one_refusal(self) -> float:
        """The general site takes 3 searches and then asks for a person."""
        lock, asked = threading.Lock(), []

        def answer(path):
            if path.startswith("/w/"):
                return 200, {}, b'{"query": {"search": [{"title": "An article", "snippet": "a <span>b</span>"}]}}'
            with lock:
                asked.append(path)
                if len(asked) > 3:
                    return 202, {}, b"select the ducks"
            return 200, {}, _RESULTS.encode()

        self.public(self.site(answer))
        with patch.object(web_access, "DEFAULT_SEARCH_URL", "http://html.duckduckgo.com/html/?q={query}"), \
                patch.object(web_access, "WIKIPEDIA_SEARCH_URL", "http://en.wikipedia.org/w/api.php?q={query}"), \
                patch.object(web_access, "SEARCH_INTERVAL_SECONDS", 0.2):
            started = time.monotonic()
            found = self._fifty()
            took = time.monotonic() - started
        wikipedia = [text for text in found.values() if "from Wikipedia only" in text]
        self.assertEqual(len(found), 50)
        self.assertEqual(len(wikipedia), 47)
        self.assertIn("1. An article\n   https://en.wikipedia.org/wiki/An_article\n   a b", wikipedia[0])
        self.assertLessEqual(len(asked), 8, "the site gets no search during its pause")
        return took

    def test_the_pause_of_the_site_grows_and_ends(self):
        clock = [1_000_000.0]
        with patch("puppetmaster.web_access.time.time", lambda: clock[0]):
            for expected in (600, 1200, 2400, 3600, 3600):
                self.assertTrue(web_access._site_turn())
                web_access._site_answered(True)
                web_access._site_answered(True)
                self.assertFalse(web_access._site_turn())
                clock[0] += expected - 1
                self.assertFalse(web_access._site_turn())
                clock[0] += 2
            web_access._site_answered(False)
            web_access._site_answered(True)
            clock[0] += 601
            self.assertTrue(web_access._site_turn())

    def test_a_server_that_always_refuses_ends_with_a_message(self):
        waited = []
        os.environ[web_access.SEARCH_URL_ENV] = "http://127.0.0.1:1/"
        with patch.object(web_access, "_ask", return_value=(429, "")), \
                patch.object(web_access, "sleep_or_cancel", waited.append):
            text = web_access.web_search("x")
        self.assertTrue(text.startswith("error: the search server refuses more searches (HTTP 429)"), text)
        self.assertLessEqual(sum(waited), web_access.SEARCH_WAIT_SECONDS)

    def test_a_damaged_or_far_queue_file_is_not_followed(self):
        path = Path(web_access.__file__)  # Any path: the content comes from the patch.
        for text in ("no json", "[1]", '{"next_at": "x"}', '{"next_at": 1e12, "paused_until": 1e12}', '{"next_at": NaN}'):
            with self.subTest(text=text), patch.object(Path, "read_text", return_value=text):
                state = web_access._queue_state(path)
                self.assertEqual((state["next_at"], state["paused_until"]), (0.0, 0.0))

    def test_a_cancel_ends_the_wait(self):
        with patch.object(web_access, "_ask", return_value=(429, "")), \
                patch("puppetmaster.cancellation.check_cancellation", side_effect=JobCancelled("x")):
            with self.assertRaises(JobCancelled):
                web_access.web_search("x")

    def test_an_error_of_the_site_is_a_message(self):
        error = urllib.error.HTTPError("http://x/", 500, "Down", Message(), io.BytesIO())
        with patch.object(web_access, "_open", side_effect=error):
            self.assertEqual(web_access.web_search("x"), "error: the search failed: HTTP 500 Down")


class PageFormTests(unittest.TestCase):
    def test_blocks_titles_and_heads(self):
        for markup, expected in {
            "<header>Site</header><nav>Home</nav><main>Body</main><blockquote>Q</blockquote>x": "Site\nHome\nBody\nQ\nx",
            "<title>Name</title><p>Body": "Body",
            "<head><noscript><link></head><body><p>Body": "Body",
        }.items():
            self.assertEqual(web_access.page_text(markup), expected, markup)

    def test_encodings(self):
        def headers(charset=None):
            message = http.client.HTTPMessage()
            message["Content-Type"] = "text/html" + (f"; charset={charset}" if charset else "")
            return message

        meta = "<meta charset='%s'>\\u0041 \u00e9"
        for data, charset, expected in (
            ("\ufeffhi".encode("utf-8"), None, "hi"),
            ("hi".encode("utf-16"), None, "hi"),
            ("hi".encode("utf-16-le"), "utf-16le", "hi"),
            ("\u00e9".encode("latin-1"), "latin-1", "\u00e9"),
            ("\u00e9".encode("utf-8"), "no-such", "\u00e9"),
            *(((meta % name).encode("utf-8"), None, meta % name) for name in ("unicode_escape", "utf-16", "idna", "hex")),
            (b"<meta charset = 'latin-1'>\xe9", None, "<meta charset = 'latin-1'>\u00e9"),
        ):
            self.assertEqual(web_access._decode(data, headers(charset)), expected, (data, charset))

    def test_a_damaged_pdf(self):
        fake = types.SimpleNamespace(PdfReader=Mock(side_effect=RuntimeError("no end mark")))
        with patch.dict(sys.modules, {"pypdf": fake}):
            self.assertEqual(web_access._pdf_text(b"%PDF-"), "error: this PDF cannot be read: no end mark")
            fake.PdfReader.side_effect = RuntimeError
            self.assertEqual(web_access._pdf_text(b"%PDF-"), "error: this PDF cannot be read: RuntimeError")

    def test_more_addresses(self):
        self.assertTrue(web_access.is_public_address("64:ff9b::808:808"))
        self.assertFalse(web_access.is_public_address("64:ff9b::a00:1"))
        self.assertFalse(web_access.is_public_address("8.8.8.8%eth0"))
        self.assertFalse(web_access.is_public_address("fe80::1%en0"))
        self.assertEqual(web_access.web_fetch("http://user:pw@8.8.8.8/x"),
                         "error: an address with a user name or password cannot be read")

    def test_an_error_text_hides_the_password_only(self):
        self.assertEqual(web_access._plain_error(OSError("no https://x.com/@a/page")), "no https://x.com/@a/page")
        self.assertEqual(web_access._plain_error(OSError("no https://u:p@x.com/a")), "no https://x.com/a")
        self.assertEqual(web_access._plain_error(OSError("no https://x.com?a=b@c")), "no https://x.com?a=b@c")


if __name__ == "__main__":
    unittest.main()
