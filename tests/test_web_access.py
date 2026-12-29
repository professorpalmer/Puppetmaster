"""Web search and page reading for agentic workers, with no real site."""

import http.client
import os
import socket
import sys
import threading
import time
import types
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from puppetmaster import web_access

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


class FetchTests(WebTestCase):
    def test_page_text(self):
        server = self.site(lambda path: (200, {"Content-Type": "text/html; charset=utf-8"}, _PAGE.encode()))
        self.public(server)
        self.assertEqual(web_access.web_fetch("http://site.example/a b?q=é"), "Café\nFirst\nsecond\nLast")
        self.assertEqual(server.seen, ["/a%20b?q=%C3%A9"])

    def test_a_long_page_is_read_in_parts(self):
        text = "a" * web_access.FETCH_CHAR_LIMIT + "the rest"
        self.public(self.site(lambda path: (200, {"Content-Type": "text/plain"}, text.encode())))
        self.assertIn("start=16000 to read on", web_access.web_fetch("http://site.example/"))
        self.assertEqual(web_access.web_fetch("http://site.example/", "16000"), "the rest")
        self.assertEqual(web_access.web_fetch("http://site.example/", 99999), "error: the text ends at character 16008")
        self.assertEqual(web_access.web_fetch("http://site.example/", "x"), "error: start must be a whole number")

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
        body = b'{"results": [{"title": "One", "url": " https://one.\\nexample/", "content": "about one"}, {"url": "ftp://x"}]}'
        server = self.site(lambda path: (200, {"Content-Type": "application/json"}, body))
        os.environ[web_access.SEARCH_URL_ENV] = f"http://127.0.0.1:{server.server_port}/s?format=json&q={{query}}"
        self.assertEqual(web_access.web_search("a  b&c"), "1. One\n   https://one.example/\n   about one")
        self.assertEqual(web_access.web_search("a b&c"), "1. One\n   https://one.example/\n   about one")
        self.assertEqual(server.seen, ["/s?format=json&q=a%20b%26c"])
        self.assertEqual(web_access.web_search("  "), "error: the query is empty")

    def test_each_open_index(self):
        answers = {
            "papers": ('{"message": {"items": [{"title": ["Old <jats:italic>ants</jats:italic>"], "URL": "https://doi.org/1",'
                       ' "published": {"date-parts": [[1987, 2]]}, "abstract": "<jats:title>Aim</jats:title><jats:p>H<jats:sub>2</jats:sub>O<jats:break/>&lt;walk&gt;.</jats:p>"}]}}',
                       "1. Old ants\n   https://doi.org/1\n   1987 Aim H2O <walk>."),
            "forum": ('{"hits": [{"story_title": "Ants", "comment_text": "It<p>failed", "objectID": "7"}]}',
                      "1. Ants\n   https://news.ycombinator.com/item?id=7\n   It failed"),
            "code": ('{"items": [{"full_name": "o/r", "html_url": "https://github.com/o/r", "description": "List<String>"}, 5]}',
                     "1. o/r\n   https://github.com/o/r\n   List<String>"),
            "archive": ('{"response": {"docs": [{"identifier": "a b", "title": "Ants", "date": "1911-01-01",'
                        ' "description": ["Big", "x"]}]}}',
                        "1. Ants\n   https://archive.org/details/a%20b\n   1911 Big"),
        }
        self.assertEqual(set(answers), set(web_access.SOURCES))
        for source, (body, expected) in answers.items():
            with self.subTest(source=source), patch.object(web_access, "_ask", return_value=(200, body)) as ask:
                self.assertEqual(web_access.web_search('ant: "x" NOT', source), expected)
                self.assertNotIn("{query}", ask.call_args.args[0])
        self.assertTrue(ask.call_args.args[0].endswith("(ant%20x%20not)"))
        self.assertEqual(web_access.web_search("(?", "archive"), "No results. Try other words.")
        self.assertIn("no source 'x'", web_access.web_search("ants", "x"))

    def test_a_closed_connection_is_tried_again(self):
        os.environ[web_access.SEARCH_URL_ENV] = "http://127.0.0.1:1/"
        for failures, expected in ((3, "No results. Try other words."), (4, "error: the search failed: closed")):
            answers = [urllib.error.URLError(ConnectionResetError("closed"))] * failures + [(200, "")]
            with patch.object(web_access, "_ask", side_effect=answers), patch.object(web_access, "sleep_or_cancel"):
                self.assertEqual(web_access.web_search(f"q{failures}"), expected)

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

    def _fifty(self):
        found = {}
        threads = [threading.Thread(target=lambda n=n: found.update({n: web_access.web_search(f"n{n}")}))
                   for n in range(10, 60)]
        [thread.start() for thread in threads]
        [thread.join(60) for thread in threads]
        return found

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


class PageFormTests(unittest.TestCase):
    def test_blocks_titles_and_heads(self):
        for markup, expected in {
            "<header>Site</header><nav>Home</nav><main>Body</main><blockquote>Q</blockquote>x": "Site\nHome\nBody\nQ\nx",
            "<title>Name</title><p>Body": "Body",
            "a<center>b</center>c<menu>d</menu>": "a\nb\nc\nd",
            "<p>one line\nof <b>text</b>\n</p><pre>a\nb</pre>c\nd": "one line of text\na\nb\nc d",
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


if __name__ == "__main__":
    unittest.main()
