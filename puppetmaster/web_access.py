"""Web search and web page reading for workers that have no browser.

Two functions, both with the standard library only and with no key:

- :func:`web_search` asks a search page and gives titles, addresses and
  snippets. All workers of this machine share one queue for it, because a
  search site refuses a burst. When it asks for a check that only a person can
  do, a wait does not help and nothing here goes around it: for some time all
  searches then use the search of Wikipedia, which is open to programs.
  With a name from :data:`SOURCES` it asks an open index of another kind.
- :func:`web_fetch` reads one page and gives its text. It connects only to
  public addresses. The address that passed the check is the address that it
  connects to, and each redirect is checked again.

``PUPPETMASTER_WEB_SEARCH_URL`` names another search page, for example an own
SearXNG server: ``http://127.0.0.1:8888/search?format=json&q={query}``. The
person who sets it trusts it, so it can be on this machine, and it gets each
search at once. ``PUPPETMASTER_WEB_SEARCH_AUTH_TOKEN`` is a header line for it
when it needs a key, for example ``X-Subscription-Token: ...``.
"""
from __future__ import annotations

import codecs
import contextlib
import html
import html.parser
import http.client
import io
import ipaddress
import json
import os
import random
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Iterator, Optional

from puppetmaster import http_pool, stoppable_net
from puppetmaster.cancellation import check_cancellation, sleep_or_cancel

SEARCH_URL_ENV = "PUPPETMASTER_WEB_SEARCH_URL"
SEARCH_TOKEN_ENV = "PUPPETMASTER_WEB_SEARCH_AUTH_TOKEN"
DEFAULT_SEARCH_URL = "https://html.duckduckgo.com/html/?q={query}"
WIKIPEDIA_SEARCH_URL = (
    "https://en.wikipedia.org/w/api.php?action=query&list=search&format=json"
    "&srprop=snippet&srlimit=8&srsearch={query}"
)
# Open indexes that a general search does not show well. Each one answers programs with no key.
SOURCES = {
    "papers": ("https://api.crossref.org/works?rows=8&select=title,URL,abstract,published"
               "&query.bibliographic={query}"),
    "forum": "https://hn.algolia.com/api/v1/search?hitsPerPage=8&attributesToHighlight=&query={query}",
    "code": "https://api.github.com/search/repositories?per_page=8&q={query}",
    "archive": ("https://archive.org/advancedsearch.php?output=json&rows=8&fl%5B%5D=identifier&fl%5B%5D=title"
                "&fl%5B%5D=description&fl%5B%5D=date&q=mediatype%3Atexts%20AND%20({query})"),
}
_SNIPPET_CHARS = 400
# Seconds between the starts of two searches on the default site.
SEARCH_INTERVAL_SECONDS = 1.0
# How long one search waits for its turn, or for a server that has no room.
SEARCH_WAIT_SECONDS = 300.0
SEARCH_RESULTS = 8
# How long the default site gets no search after a refusal; it doubles up to the maximum.
SITE_PAUSE_SECONDS = 600.0
SITE_PAUSE_MAX_SECONDS = 3600.0
_RETRY_MAX_SECONDS = 20.0
_CONNECTION_RETRIES = 3
_SEARCH_CACHE_SECONDS = 600.0
_SEARCH_CACHE_MAX = 256
# DuckDuckGo answers a refused search with 202 and a check for a person.
_REFUSED_STATUSES = frozenset({202, 403, 429, 503})

FETCH_CHAR_LIMIT = 16_000
FETCH_MAX_BYTES = 8 * 1024 * 1024
CONNECT_TIMEOUT_SECONDS = 12.0
# For the whole answer: a server that sends one byte at a time also ends.
READ_LIMIT_SECONDS = 45.0

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; puppetmaster-agentic)",
    "Accept": "text/html,application/xhtml+xml,text/plain,application/json;q=0.9,*/*;q=0.5",
    "Accept-Language": "en;q=0.9,*;q=0.5",
}


class UnsafeAddress(ValueError):
    """The address is not one that a worker can read."""


class SearchRefused(RuntimeError):
    """The search site does not answer this machine now."""


# -- addresses -----------------------------------------------------------------

_BLOCKED_HOSTS = frozenset({"localhost", "ip6-localhost", "ip6-loopback", "metadata", "metadata.google.internal"})
# RFC 6598 carrier-grade NAT, with the metadata service of Alibaba Cloud in it.
# Python does not call it private.
_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_LAST_32_BITS = (
    ipaddress.ip_network("::/96"),  # IPv4-compatible
    ipaddress.ip_network("::ffff:0:0:0/96"),  # SIIT, RFC 2765
)
_NAT64_LOCAL_USE = ipaddress.ip_network("64:ff9b:1::/48")


def _with_embedded(ip) -> list:
    """*ip* and each IPv4 address that an IPv6 form carries: a gateway delivers to that one."""
    found = [ip]
    if not isinstance(ip, ipaddress.IPv6Address):
        return found
    if ip.ipv4_mapped is not None:
        return [ip.ipv4_mapped]
    if ip in _NAT64:
        # An IPv6-only network gives this form for each IPv4 host. It is
        # reserved, so only the inner address counts.
        return [ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)]
    if ip.sixtofour is not None:
        found.append(ip.sixtofour)
    if ip.teredo is not None:
        found.extend(ip.teredo)
    if any(ip in network for network in _LAST_32_BITS):
        found.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    if ip in _NAT64_LOCAL_USE:
        # RFC 6052: the position depends on the prefix, and byte 8 is no part of it.
        b = ip.packed
        found.extend(ipaddress.IPv4Address(span) for span in
                     (b[6:8] + b[9:11], b[7:8] + b[9:12], b[9:13], b[12:16]))
    return found


def is_public_address(text: str) -> bool:
    """True for an address of the public internet."""
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return False
    return not any(
        address.is_private or address.is_loopback or address.is_link_local or address.is_reserved
        or address.is_multicast or address.is_unspecified or getattr(address, "is_site_local", False)
        or (address.version == 4 and address in _CGNAT)
        for address in _with_embedded(ip)
    )


def check_address(url: str) -> "tuple[str, tuple[str, ...]]":
    """Return the address to request and the public IP addresses of its host.

    Raises :class:`UnsafeAddress`. Each address of the host must be public. The
    caller must connect to one of the returned addresses: a second look at the
    name can give another one.
    """
    url = (url or "").strip()
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in url):
        raise UnsafeAddress("the address has a control character")
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        raise UnsafeAddress("the address is not valid") from None
    if parts.scheme.lower() not in ("http", "https"):
        raise UnsafeAddress("only http and https addresses can be read")
    # A browser ends the host at a backslash and Python does not, so
    # http://10.0.0.1\@example.com/ names two hosts.
    if "\\" in parts.netloc:
        raise UnsafeAddress("the host has a backslash")
    if "@" in parts.netloc:
        raise UnsafeAddress("an address with a user name or password cannot be read")
    host = (parts.hostname or "").rstrip(".")
    if not host:
        raise UnsafeAddress("the address has no host")
    if host.lower() in _BLOCKED_HOSTS:
        raise UnsafeAddress(f"{host} is not a public host")
    try:
        ascii_host = host if ":" in host else host.encode("idna").decode("ascii")
        found = socket.getaddrinfo(ascii_host, port or (443 if parts.scheme.lower() == "https" else 80),
                                   type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise UnsafeAddress(f"the host {host} was not found: {exc}") from None
    addresses = tuple(dict.fromkeys(str(info[4][0]) for info in found))
    if not addresses:
        raise UnsafeAddress(f"the host {host} has no address")
    for address in addresses:
        if not is_public_address(address):
            raise UnsafeAddress(f"{host} is at {address}, which is not a public address")
    netloc = f"[{ascii_host}]" if ":" in ascii_host else ascii_host
    if port is not None:
        netloc += f":{port}"
    return urllib.parse.urlunsplit((
        parts.scheme.lower(), netloc,
        urllib.parse.quote(parts.path, safe="/%:@!$&'()*+,;=~-._"),
        urllib.parse.quote(parts.query, safe="=&%:@!$'()*+,;/?~-._"), "",
    )), addresses


# -- requests ------------------------------------------------------------------


class _Route:
    """The checked addresses for the next connection; a redirect replaces them."""

    def __init__(self, addresses: "tuple[str, ...]"):
        self.addresses = addresses

    def dial(self, port: int, timeout) -> socket.socket:
        failure: Optional[OSError] = None
        for address in self.addresses:
            try:
                return stoppable_net.open_connection((address, port), timeout)
            except OSError as exc:
                failure = exc
        raise failure or OSError("no address")


class _HTTPConnection(http.client.HTTPConnection):
    route: Optional[_Route] = None

    def connect(self) -> None:
        self.sock = self.route.dial(self.port, self.timeout)


class _HTTPSConnection(http.client.HTTPSConnection):
    route: Optional[_Route] = None

    def connect(self) -> None:
        raw = self.route.dial(self.port, self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
            stoppable_net.watch(self.sock)
        except BaseException:
            raw.close()
            raise


class _HTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, route: _Route):
        super().__init__()
        self.route = route

    def http_open(self, req):
        if req.has_proxy():  # The connection goes to the proxy of this machine.
            return super().http_open(req)

        def make(host, **kwargs):
            connection = _HTTPConnection(host, **kwargs)
            connection.route = self.route
            return connection

        return self.do_open(make, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, route: _Route):
        super().__init__(context=http_pool._context())
        self.route = route

    def https_open(self, req):
        if req.has_proxy() or getattr(req, "_tunnel_host", None):
            return super().https_open(req)

        def make(host, **kwargs):
            connection = _HTTPSConnection(host, context=http_pool._context(), **kwargs)
            connection.route = self.route
            return connection

        return self.do_open(make, req)


class _CheckedRedirects(urllib.request.HTTPRedirectHandler):
    def __init__(self, route: _Route):
        self.route = route

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target, self.route.addresses = check_address(newurl)
        return super().redirect_request(req, fp, code, msg, headers, target)


@contextlib.contextmanager
def _open(url: str) -> Iterator:
    target, addresses = check_address(url)
    route = _Route(addresses)
    opener = urllib.request.build_opener(_HTTPHandler(route), _HTTPSHandler(route), _CheckedRedirects(route))
    with opener.open(urllib.request.Request(target, headers=_HEADERS), timeout=CONNECT_TIMEOUT_SECONDS) as response:
        yield response


def _read(response, limit: int) -> "tuple[bytes, bool]":
    """At most *limit* bytes of the answer, and True when it has more."""
    parts: list[bytes] = []
    size = 0
    started = time.monotonic()
    while size <= limit:
        check_cancellation()
        if time.monotonic() - started > READ_LIMIT_SECONDS:
            raise TimeoutError(f"the page was not complete after {READ_LIMIT_SECONDS:.0f} s")
        part = response.read1(65_536)
        if not part:
            break
        parts.append(part)
        size += len(part)
    data = b"".join(parts)
    return data[:limit], size > limit


_BYTE_ORDER_MARKS = (
    (codecs.BOM_UTF8, "utf-8-sig"), (codecs.BOM_UTF32_LE, "utf-32"), (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16"),
)
_WIDE_CHARSETS = ("utf-16", "utf-32")
# Python calls these text encodings, but they rewrite the text of a page.
_NOT_PAGE_CHARSETS = frozenset({"unicode-escape", "raw-unicode-escape", "utf-7", "idna", "punycode", "undefined"})


def _charset(data: bytes, headers) -> str:
    """The Python name of the encoding of a page: its byte order mark, its header, its meta tag, or UTF-8."""
    for mark, name in _BYTE_ORDER_MARKS:
        if data.startswith(mark):
            return name
    meta = re.search(rb"<meta[^>]{0,200}charset\s*=\s*[\"']?([A-Za-z0-9_-]{2,40})", data[:4096], re.IGNORECASE)
    for named, wide in ((headers.get_content_charset(), True), (meta and meta.group(1).decode("ascii"), False)):
        try:
            name = codecs.lookup(named).name.replace("_", "-") if named else ""
            "".encode(name or "undefined")  # Raises for a codec that is not for text.
        except (LookupError, UnicodeError, ValueError):
            continue
        # A meta tag that can be read as ASCII is not in a wide encoding.
        if name not in _NOT_PAGE_CHARSETS and (wide or not name.startswith(_WIDE_CHARSETS)):
            return name
    return "utf-8"


def _decode(data: bytes, headers) -> str:
    return data.decode(_charset(data, headers), errors="replace")


# -- page text -----------------------------------------------------------------

# The block elements of the HTML standard ("Rendering"), and <br>.
_LINE_TAGS = frozenset({
    "center", "dialog", "dir", "hgroup", "html", "listing", "menu", "plaintext", "xmp",
    "p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "li", "dt", "dd", "caption", "option", "section", "article",
    "address", "aside", "blockquote", "body", "br", "details", "dl", "fieldset", "figcaption", "figure", "footer", "form",
    "header", "hr", "legend", "main", "nav", "ol", "optgroup", "pre", "search", "select", "summary", "table", "tbody",
    "tfoot", "thead", "ul",
})
_KEPT_LINES = frozenset({"pre", "listing", "xmp"})
_HIDDEN_TAGS = frozenset({"script", "style", "head", "title", "noscript", "iframe", "template"})
_HEAD_TAGS = frozenset({"title", "base", "link", "meta", "script", "style", "noscript", "template"})


class _PageText(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.hidden: list[str] = []
        self.pre = 0

    def _end_open_head(self, tag: Optional[str]) -> None:
        """A page can leave out </head>; then a tag of the body, or text, ends the head."""
        if self.hidden == ["head"] and tag not in _HEAD_TAGS:
            self.hidden.pop()

    def handle_starttag(self, tag, attrs):
        self._end_open_head(tag)
        if tag in _HIDDEN_TAGS:
            self.hidden.append(tag)
        elif self.hidden:
            return
        elif tag in _LINE_TAGS:
            self.pre += tag in _KEPT_LINES
            self.parts.append("\n")
        elif tag in ("td", "th"):
            self.parts.append(" ")

    def handle_data(self, data):
        if data.strip():
            self._end_open_head(None)
        if not self.hidden:
            # The source of a page can break a line in a sentence. Only <pre> means it.
            self.parts.append(data if self.pre else re.sub(r"\s+", " ", data))

    def handle_endtag(self, tag):
        if tag in self.hidden:
            # The end of a hidden part also ends the parts in it that have no end.
            while self.hidden.pop() != tag:
                pass
            return
        self._end_open_head(tag)
        if tag in _LINE_TAGS and not self.hidden:
            self.pre = max(0, self.pre - (tag in _KEPT_LINES))
            self.parts.append("\n")


def page_text(markup: str) -> str:
    """The readable text of an HTML page, one line for each block."""
    parser = _PageText()
    parser.feed(markup)
    parser.close()
    lines = (" ".join(line.split()) for line in "".join(parser.parts).splitlines())
    return "\n".join(line for line in lines if line)


def _pdf_text(data: bytes, enough: int = FETCH_CHAR_LIMIT) -> str:
    try:
        import pypdf
    except ImportError:
        return "error: this address is a PDF, and this machine has no pypdf to read it (pip install pypdf). Look for an HTML version."
    pages: list[str] = []
    size = 0
    try:
        for page in pypdf.PdfReader(io.BytesIO(data)).pages:
            pages.append(page.extract_text() or "")
            size += len(pages[-1])
            if size > enough:
                break
    except Exception as exc:  # noqa: BLE001 - a damaged file can raise nearly each type
        if not "".join(pages).strip():
            return f"error: this PDF cannot be read: {str(exc) or type(exc).__name__}"
        pages.append("... (the rest of this PDF is damaged and cannot be read)")
    if not "".join(pages).strip():
        return "error: this PDF has no text. Its pages are probably pictures."
    return "\n".join(pages)


def _raw_candidates(url: str) -> list[str]:
    """The raw file for a page of github.com: that page is almost all navigation."""
    match = re.match(r"https?://(?:www\.)?github\.com/([^/?#]+)/([^/?#]+)(/[^?#]*)?(?:[?#].*)?$", url, re.IGNORECASE)
    if not match:
        return [url]
    owner, repo, rest = match.group(1), re.sub(r"\.git$", "", match.group(2)), (match.group(3) or "").rstrip("/")
    raw = f"https://raw.githubusercontent.com/{owner}/{repo}"
    file_page = re.match(r"/(?:blob|raw)/([^/]+)/(.+)$", rest)
    if file_page:
        return [f"{raw}/{file_page.group(1)}/{file_page.group(2)}", url]
    if rest:
        return [url]
    return [f"{raw}/HEAD/README.md", url]


def _fetch_one(url: str, start: int = 0) -> str:
    with _open(url) as response:
        kind = response.headers.get_content_type()
        data, more = _read(response, FETCH_MAX_BYTES)
        headers = response.headers
    if kind == "application/pdf" or data[:5] == b"%PDF-":
        if more:
            return f"error: the PDF is larger than {FETCH_MAX_BYTES // 1024 // 1024} MiB"
        text = _pdf_text(data, start + FETCH_CHAR_LIMIT)
        if text.startswith("error: "):
            return text
    elif kind.split("/")[0] in ("image", "audio", "video", "font") or (
            b"\x00" in data[:2048] and not _charset(data, headers).startswith(_WIDE_CHARSETS)):
        return f"error: this address is not text ({kind})"
    else:
        text = _decode(data, headers)
        if "html" in kind or "xml" in kind:
            text = page_text(text)
    if start and start >= len(text):
        return f"error: the text ends at character {len(text)}"
    end = start + FETCH_CHAR_LIMIT
    if len(text) > end:
        return f"{text[start:end]}\n\n... (cut at character {end}; fetch this address with start={end} to read on)"
    return text[start:]


def _plain_error(exc: BaseException) -> str:
    """The text of an error with the user and password of an address hidden."""
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code} {exc.reason}"
    if isinstance(exc, urllib.error.URLError):
        exc = exc.reason if isinstance(exc.reason, BaseException) else exc
    text = str(exc) or type(exc).__name__
    return re.sub(r"(:/+)[^/?#\s]*@", r"\1", text)


def web_fetch(url: str, start: object = 0) -> str:
    """The text of the page at *url* from character *start*, or a line that starts with ``error:``."""
    try:
        first = max(0, int(start or 0))
    except (TypeError, ValueError, OverflowError):
        return "error: start must be a whole number"
    failure = "the page has no text"
    for candidate in _raw_candidates(str(url or "").strip()):
        try:
            text = _fetch_one(candidate, first)
        except (OSError, ValueError, http.client.HTTPException) as exc:
            failure = _plain_error(exc)
            continue
        if text.strip():
            return text
    return f"error: {failure}"


# -- search --------------------------------------------------------------------


class _ResultPage(html.parser.HTMLParser):
    """The results of html.duckduckgo.com."""

    def __init__(self) -> None:
        super().__init__()
        self.results: list[dict] = []
        self.stack: list[tuple[str, frozenset]] = []

    def handle_starttag(self, tag, attrs):
        values = {name: value or "" for name, value in attrs}
        classes = frozenset(values.get("class", "").split())
        if tag == "br":
            self.handle_data(" ")
        self.stack.append((tag, classes))
        if tag == "div" and "result" in classes:
            self.results.append({"title": "", "url": "", "snippet": "", "ad": "result--ad" in classes})
        elif tag == "a" and "result__a" in classes and self.results:
            href = values.get("href", "")
            link = re.match(r"(?:https?:)?(?://(?:[\w-]+\.)*duckduckgo\.com)?/l/\?(.*)", href, re.IGNORECASE)
            if link:  # The site counts the click and sends the browser on.
                href = urllib.parse.parse_qs(link.group(1)).get("uddg", [href])[0]
            self.results[-1]["url"] = href

    def handle_data(self, data):
        if not self.results:
            return
        for tag, classes in reversed(self.stack):
            if tag == "a" and "result__a" in classes:
                self.results[-1]["title"] += data
                return
            if "result__snippet" in classes:
                self.results[-1]["snippet"] += data
                return

    def handle_endtag(self, tag):
        # A tag such as <br> has no end tag: it goes with its parent.
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                del self.stack[index:]
                return


def _parse_results(text: str) -> list[dict]:
    """The rows of a page of the default site, or of a JSON answer (SearXNG, Brave, Wikipedia)."""
    if text.lstrip()[:1] == "{":
        answer = json.loads(text)
        articles = _dict(answer.get("query")).get("search")
        found = articles or answer.get("results") or _dict(answer.get("web")).get("results")
        rows = [
            {
                "title": _plain(item.get("title")),
                "url": _article_url(str(item.get("title") or "")) if articles else item.get("url"),
                "snippet": _plain(item.get("content") or item.get("description") or item.get("snippet")),
            }
            for item in (found if isinstance(found, list) else []) if isinstance(item, dict)
        ]
    else:
        parser = _ResultPage()
        parser.feed(text)
        parser.close()
        rows = [row for row in parser.results if not row["ad"]]
    return _clean_rows(rows)


def _clean_rows(rows: list[dict]) -> list[dict]:
    clean = [{
        **{key: " ".join(str(row.get(key) or "").split()) for key in ("title", "snippet")},
        # A browser also drops a line end in an address.
        "url": re.sub(r"[\t\r\n]", "", str(row.get("url") or "")).strip(),
    } for row in rows]
    return [row for row in clean if row["url"].lower().startswith(("http://", "https://"))][:SEARCH_RESULTS]


def _first(value) -> str:
    """A field that an index gives as a text or as a list of texts."""
    value = value[0] if isinstance(value, list) and value else value
    return value if isinstance(value, str) else ""


# The tags that stand inside a sentence, from the content of <p> in JATS 1.4. Each other one starts a line.
_JATS_INLINE = frozenset("""
    abbrev alternatives award-desc award-id award-name bold chem-struct citation-alternatives element-citation email ext-link
    fixed-case fn funding-source index-term index-term-range-end inline-formula inline-graphic inline-media
    inline-supplementary-material italic milestone-end milestone-start mixed-citation monospace named-content nlm-citation
    open-access overline overline-end overline-start private-char rb related-article related-object roman rp rt ruby sans-serif sc
    strike styled-content sub sup support-source target tex-math underline underline-end underline-start uri x xref
""".split())
_JATS = re.compile(r"<(/?)jats:([\w-]+)")


def _jats_tag(tag: "re.Match[str]") -> str:
    """The HTML tag for a tag of a scientific abstract."""
    return f"<{tag[1]}{'span' if tag[2] in _JATS_INLINE else 'p'}"


def _source_rows(source: str, text: str) -> list[dict]:
    """The rows of a JSON answer of one of :data:`SOURCES`."""
    answer = _dict(json.loads(text))
    rows = []
    if source == "papers":
        for item in _dicts(_dict(answer.get("message")).get("items")):
            dates = _dict(item.get("published")).get("date-parts")
            year = str(dates[0][0] or "") if isinstance(dates, list) and dates and dates[0] else ""
            rows.append((_first(item.get("title")), item.get("URL"), year, item.get("abstract")))
    elif source == "forum":
        for item in _dicts(answer.get("hits")):
            thread = f"https://news.ycombinator.com/item?id={item.get('objectID')}"
            page = item.get("url")
            rows.append((item.get("title") or item.get("story_title"), page or thread,
                         f"Thread: {thread}" if page else "", item.get("comment_text") or item.get("story_text")))
    elif source == "code":
        for item in _dicts(answer.get("items")):
            rows.append((item.get("full_name"), item.get("html_url"), "", item.get("description")))
    else:
        for item in _dicts(_dict(answer.get("response")).get("docs")):
            name = urllib.parse.quote(str(item.get("identifier") or ""))
            rows.append((_first(item.get("title")), name and f"https://archive.org/details/{name}",
                         str(item.get("date") or "")[:4], _first(item.get("description"))))
    clean = []
    for title, url, fact, about in rows:
        title, about = str(title or ""), str(about or "")
        if source == "papers":  # XML of its own kind, also in the title.
            title, about = (_JATS.sub(_jats_tag, text) for text in (title, about))
            title = page_text(title)
        if source != "code":  # A description on GitHub is plain text, and so is each other title.
            about = page_text(about)
        clean.append({"title": title, "url": url, "snippet": f"{fact} {about[:_SNIPPET_CHARS]}"})
    return _clean_rows(clean)


_BREAK = re.compile(r"</?(?:(?i:br)|p)(?:\s[^<>]*)?/?>")
_MARKUP = re.compile(r"</?(?:b|i|(?i:em|strong|mark|span|code))(?:\s[^<>]*)?/?>")
# The innermost pair of capital marks. A lone <B> can be a type name, as in List<B>.
_CAPITAL_PAIR = re.compile(r"<([BIP])(?:\s[^<>]*)?>((?:(?!<\1[\s>]).)*?)</\1>", re.DOTALL)
_CLOSED = re.compile(r"</[BIP]>")


def _plain(value) -> str:
    """The text of a JSON field without the marks of a search engine; ``List<String>`` stays."""
    text = _MARKUP.sub("", _BREAK.sub(" ", "" if value is None else str(value)))
    for _depth in range(8):
        text, found = _CAPITAL_PAIR.subn(lambda pair: f" {pair[2]} " if pair[1] == "P" else pair[2], text)
        if not found:
            break
    return html.unescape(_CLOSED.sub("", text))


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _dicts(value) -> list[dict]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _article_url(title: str) -> str:
    name = "_".join(title.split())
    return "https://en.wikipedia.org/wiki/" + urllib.parse.quote(name) if name else ""


def _with_query(template: str, query: str) -> str:
    if "{query}" not in template:
        template = template.partition("#")[0]
        if not template.endswith(("?q=", "&q=")):
            template += ("&" if "?" in template else "?") + "q="
        template += "{query}"
    return template.replace("{query}", urllib.parse.quote(query, safe=""))


_QUEUE_FILE = "web-search-queue.json"
_queue_lock = threading.Lock()
# Set while a refusal waits for the queue: many searches can stand before it.
_refused_now = threading.Event()


@contextlib.contextmanager
def _queue() -> Iterator[dict]:
    """The queue for the default site, shared by this machine: ``next_at``, ``paused_until``, ``refusals``."""
    from puppetmaster.fs_permissions import mkdir_private, write_private_text
    from puppetmaster.interprocess_lock import InterProcessFileLock
    from puppetmaster.state import app_state_root

    path = app_state_root() / _QUEUE_FILE
    with _queue_lock:
        mkdir_private(path.parent)
        with InterProcessFileLock.for_target(path):
            state = _queue_state(path)
            before = dict(state)
            yield state
            if state != before:
                write_private_text(path, json.dumps(state), lock=False)


def _queue_state(path) -> dict:
    state = {"next_at": 0.0, "paused_until": 0.0, "refusals": 0.0}
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
        state.update({key: float(stored[key]) for key in state if key in stored})
        # A clock that was set back must not stop each search for hours.
        if all(0 <= value <= time.time() + SITE_PAUSE_MAX_SECONDS for value in state.values()):
            return state
    except (OSError, ValueError, TypeError, OverflowError):
        pass
    return dict.fromkeys(state, 0.0)


def _site_turn() -> bool:
    """Wait for the turn of one search on the default site; False when the site gets none now."""
    from puppetmaster.state import app_state_root

    with _queue() as state:
        now = time.time()
        start = max(now, state["next_at"])
        if state["paused_until"] > now or start - now > SEARCH_WAIT_SECONDS:
            return False
        state["next_at"] = start + SEARCH_INTERVAL_SECONDS
    path = app_state_root() / _QUEUE_FILE
    left = start - now
    while left > 0:
        # The search of another worker can be refused in the meantime.
        sleep_or_cancel(min(1.0, left))
        left -= 1.0
        if _refused_now.is_set() or _queue_state(path)["paused_until"] > time.time():
            return False
    return not _refused_now.is_set()


def _site_answered(refused: bool) -> None:
    """Note the answer of the default site for all workers of this machine."""
    if refused:
        _refused_now.set()
    try:
        with _queue() as state:
            now = time.time()
            if not refused:
                state["refusals"] = 0.0
            elif state["paused_until"] <= now:
                # Searches that were refused together count once.
                pause = min(SITE_PAUSE_MAX_SECONDS, SITE_PAUSE_SECONDS * 2 ** min(state["refusals"], 8))
                state.update(refusals=state["refusals"] + 1, paused_until=now + pause, next_at=0.0)
    finally:
        if refused:
            _refused_now.clear()


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _ask(url: str, *, own: bool = False) -> "tuple[int, str]":
    """The status and the text of one search; a refusal has no text."""
    token = os.environ.get(SEARCH_TOKEN_ENV, "").strip() if own else ""
    name, _colon, value = token.partition(":")
    headers = {**_HEADERS, **({name.strip(): value.strip()} if value.strip() else {})}
    try:
        if own:
            # A redirect would carry the key to another host.
            opener = urllib.request.build_opener(*([_NoRedirects()] if token else []))
            opened = opener.open(urllib.request.Request(url, headers=headers), timeout=CONNECT_TIMEOUT_SECONDS)
        else:
            opened = _open(url)
        with opened as response:
            if response.status in _REFUSED_STATUSES:
                return response.status, ""
            return response.status, _decode(_read(response, FETCH_MAX_BYTES)[0], response.headers)
    except urllib.error.HTTPError as exc:
        exc.close()
        if exc.code in _REFUSED_STATUSES:
            return exc.code, ""
        raise


def _ask_until_served(url: str, *, own: bool = False) -> str:
    """Ask a server that is open to programs; when it has no room, wait and ask again."""
    left, longest = SEARCH_WAIT_SECONDS, 2.0
    failures = 0
    while True:
        try:
            status, text = _ask(url, own=own)
        except urllib.error.HTTPError:
            raise
        except (OSError, http.client.HTTPException):
            # A small server also closes connections when many come at once.
            failures += 1
            if failures > _CONNECTION_RETRIES:
                raise
            status = 0
        if status and status not in _REFUSED_STATUSES:
            return text
        pause = random.uniform(0.5, longest)
        left, longest = left - pause, min(_RETRY_MAX_SECONDS, longest * 2)
        if left < 0:
            raise SearchRefused(f"the search server refuses more searches (HTTP {status})")
        sleep_or_cancel(pause)


_cache: "dict[str, tuple[float, str]]" = {}


def _search(query: str, source: str = "") -> str:
    own = os.environ.get(SEARCH_URL_ENV, "").strip()
    if source == "archive":
        # Its query language gives a meaning to marks and to words such as NOT.
        query = " ".join(re.sub(r"[^\w\s]", " ", query).split()).lower()
        if not query:
            return "No results. Try other words."
    url = _with_query(SOURCES.get(source) or own or DEFAULT_SEARCH_URL, query)
    with _queue_lock:
        kept = _cache.get(url)
    if kept is not None and time.monotonic() - kept[0] < _SEARCH_CACHE_SECONDS:
        return kept[1]
    note, text = "", None
    if source:
        text = _ask_until_served(url)
    elif own:
        text = _ask_until_served(url, own=True)
    elif _site_turn():
        status, text = _ask(url)
        refused = status in _REFUSED_STATUSES
        _site_answered(refused)
        text = None if refused else text
    if text is None:
        note = ("The general search site does not answer this machine now. "
                "These results are from Wikipedia only.\n\n")
        text = _ask_until_served(_with_query(WIKIPEDIA_SEARCH_URL, query))
    rows = _source_rows(source, text) if source else _parse_results(text)
    if not rows:
        return note + "No results. Try other words."
    answer = note + "\n\n".join(
        f"{number}. {row['title'] or row['url']}\n   {row['url']}" + (f"\n   {row['snippet']}" if row["snippet"] else "")
        for number, row in enumerate(rows, 1)
    )
    with _queue_lock:
        while len(_cache) >= _SEARCH_CACHE_MAX:
            _cache.pop(next(iter(_cache)))
        _cache[url] = (time.monotonic(), answer)
    return answer


def web_search(query: str, source: str = "") -> str:
    """Titles, addresses and snippets for *query*, or a line that starts with ``error:``.

    *source* is a name from :data:`SOURCES`; nothing or ``general`` is the general web.
    """
    source = source.strip().lower()
    if source == "general":
        source = ""
    if source and source not in SOURCES:
        return f"error: no source {source!r}; use general, {', '.join(SOURCES)}"
    query = " ".join(str(query or "").split())
    if not query:
        return "error: the query is empty"
    try:
        return _search(query, source)
    except SearchRefused as exc:
        return f"error: {exc}. Read a page that you know with web_fetch, or search again later."
    except (OSError, ValueError, http.client.HTTPException) as exc:
        return f"error: the search failed: {_plain_error(exc)}"
