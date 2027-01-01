"""The small browser of the agents: ``chrome-headless-shell``, a Chromium with no window.

On a Mac, a full Chrome with no window is still an app: each start puts a
jumping icon in the Dock. This build of Google is a plain program. It loads one
time, on first use, into ``~/.puppetmaster/browser/<version>``.

``PM_BROWSER_SMALL=0`` turns it off, and ``PM_BROWSER_CHROME`` names another
browser. Nothing here raises: with no small browser the caller uses Chrome.
"""
from __future__ import annotations

import hashlib
import logging
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Optional

from puppetmaster.interprocess_lock import InterProcessFileLock

_LOG = logging.getLogger(__name__)

VERSION = "159.0.8154.112"
_URL = "https://storage.googleapis.com/chrome-for-testing-public/%s/%s/chrome-headless-shell-%s.zip"
# The SHA-256 of the file for each platform. A new VERSION needs new sums.
_SHA256 = {
    "linux-arm64": "c9133d3f2ab193c266b6b5611e65d30813c8168896e15d00440df4030757bd00",
    "linux64": "698e182d4e1144476a76e1453057a7cd8b4a5532270ff8813942df620b02a802",
    "mac-arm64": "8f64b835cbc04ab0a6f6cf014fcf5b1acd97bc386045e96d5e3d8fddc9714a54",
    "mac-x64": "07deeee4d25bd2e561f7c5c215dd777e0d691f2088956f73d473323a8d3075a8",
    "win64": "7ad3b156ffc0c19e6cb6ecb2767c00b4d97496425d1792688e1a98bed58e8ccd",
}
_DOWNLOAD_SECONDS = 180.0
_RETRY_SECONDS = 600.0
_retry_at = 0.0


def _platform() -> Optional[str]:
    machine = platform.machine().lower()
    arm = machine in ("arm64", "aarch64")
    if not arm and machine not in ("x86_64", "amd64"):
        return None
    if sys.platform == "darwin":
        return "mac-arm64" if arm else "mac-x64"
    if sys.platform.startswith("linux"):
        return "linux-arm64" if arm else "linux64"
    return "win64" if os.name == "nt" else None


def _root() -> Path:
    return Path.home() / ".puppetmaster" / "browser"


def _unusable() -> Path:
    """This file says that the program does not run on this computer."""
    return _root() / (VERSION + ".unusable")


def program() -> Optional[str]:
    """Where the program is, or will be. None when this computer cannot have it."""
    name = _platform()
    if name is None or os.environ.get("PM_BROWSER_SMALL", "").strip() == "0" or _unusable().exists():
        return None
    return str(_root() / VERSION / _inside(name))


def _inside(name: str) -> Path:
    return Path("chrome-headless-shell-" + name) / ("chrome-headless-shell" + (".exe" if name == "win64" else ""))


def path() -> Optional[str]:
    """The installed program, or None."""
    found = program()
    return found if found and os.path.isfile(found) else None


def ready() -> Optional[str]:
    """The installed program. The first call downloads it (about 110 MB)."""
    global _retry_at
    found = path()
    if found or program() is None or time.monotonic() < _retry_at:
        return found
    try:
        _root().mkdir(parents=True, exist_ok=True)
        with InterProcessFileLock.for_target(_root() / VERSION, timeout=_DOWNLOAD_SECONDS + 60):
            if path() is None and program() is not None:
                _install(str(_platform()))
    except Exception as exc:  # no network, a full disk, a lock that does not open
        _LOG.warning("the small browser was not installed: %s", exc)
        _retry_at = time.monotonic() + _RETRY_SECONDS
    return path()


def _install(name: str) -> None:
    fresh = Path(tempfile.mkdtemp(prefix=".new-", dir=str(_root())))
    try:
        archive = fresh / "download.zip"
        _download(_URL % (VERSION, name, name), archive, _SHA256[name])
        with zipfile.ZipFile(archive) as packed:
            for item in packed.infolist():
                target = packed.extract(item, fresh)
                if os.name != "nt" and not item.is_dir():
                    os.chmod(target, (item.external_attr >> 16) & 0o755 or 0o644)
        archive.unlink()
        works = subprocess.run(
            [str(fresh / _inside(name)), "--version"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60,
        )
        if works.returncode != 0:  # for example a Linux with no libnss3
            _LOG.warning("the small browser does not run here: %s", works.stdout[-300:])
            _unusable().write_bytes(works.stdout[-2000:])
            return
        if os.name != "nt":
            # Commands of an agent start this one. With no flag the browser can ask for the keychain.
            start = fresh / "chrome"
            start.write_text('#!/bin/sh\nexec "${0%%/*}/%s" --use-mock-keychain "$@"\n' % _inside(name))
            start.chmod(0o755)
        os.replace(fresh, _root() / VERSION)
    finally:
        shutil.rmtree(fresh, ignore_errors=True)


def _download(url: str, target: Path, sha256: str) -> None:
    end = time.monotonic() + _DOWNLOAD_SECONDS
    digest = hashlib.sha256()
    with urllib.request.urlopen(url, timeout=30) as reply, open(target, "wb") as out:
        while True:
            part = reply.read(1 << 20)
            if not part:
                break
            if time.monotonic() > end:
                raise TimeoutError("the download took more than %d s" % _DOWNLOAD_SECONDS)
            digest.update(part)
            out.write(part)
    if digest.hexdigest() != sha256:
        raise ValueError("the download has a wrong checksum")


# A full Chrome as a program of a command line: in quotes, with an escaped space, or by its name on PATH.
_APP = r"/Applications/(?:Google{0}Chrome|Chromium)\.app/Contents/MacOS/(?:Google{0}Chrome|Chromium)"
_MAC_CHROME = re.compile(
    r"(?:^|(?<=[\s;|&(`]))(?P<name>[A-Za-z_]\w*=)?"
    r"(?:\"%s\"|'%s'|%s|(?P<q>[\"']?)google-chrome(?:-stable)?(?P=q))(?=[\s;|&)`]|$)"
    % (_APP.format(" "), _APP.format(" "), _APP.format(r"\\ ")))
# The profile of the user has sign-ins that only Chrome reads, and the small browser has no extensions.
_NEEDS_CHROME = re.compile(r"Support/Google/Chrome|Support/Chromium|--load-extension")
_HEREDOC = re.compile(r"<<-?\s*[\"'\\]?[A-Za-z_]")


# Text that the shell reads as one piece: quotes, an escaped character, and another command in $( ) or ` `.
_PIECE = r"""(?:"(?:[^"\\]|\\.)*"|'[^']*'|\\.|\$?\((?:[^()]|\([^()]*\))*\)|`[^`]*`)"""
# The rest of one command, with redirections such as 2>&1, up to a comment.
_ARGUMENTS = re.compile(r"""(?:[^\n;|&"'\\<>()`#]|(?<!\s)#|%s|[<>]&?\|?|&>)*""" % _PIECE, re.DOTALL)
_HEADLESS = re.compile(r"(?:^|\s)--headless(?:=\w+)?(?=[\s<>&]|$)")


def _no_window(command: str, at: int) -> bool:
    """Does the program that stands before ``at`` get ``--headless``?"""
    def plain(piece: "re.Match[str]") -> str:
        text = piece[0]
        return text[1:-1] if re.fullmatch(r"--headless(?:=\w+)?", text[1:-1]) else "" if text == "\\\n" else "_"

    return bool(_HEADLESS.search(re.sub(_PIECE, plain, _ARGUMENTS.match(command, at)[0], flags=re.DOTALL)))


def _has_no_window(command: str, found: "re.Match[str]") -> bool:
    if not found["name"]:
        return _no_window(command, found.end())
    uses = re.finditer(r"\$(?:%(n)s\b|\{%(n)s\})\"?" % {"n": found["name"][:-1]}, command)
    ends = [use.end() for use in uses]
    return bool(ends) and all(_no_window(command, at) for at in ends)


def for_command(command: str, *, wait: bool = True) -> "tuple[str, str]":
    """A shell command on a Mac that starts Chrome with no window: the same command
    with the small browser, and a note for the agent. Other commands come back as they are.

    With ``wait=False`` a download runs beside the command, which then uses Chrome one more time.
    """
    if sys.platform != "darwin" or "--headless" not in command or _NEEDS_CHROME.search(command):
        return command, ""
    text = _HEREDOC.search(command) and re.search(_APP.format(" ") + "|google-chrome", command)
    if not text and not any(_has_no_window(command, hit) for hit in _MAC_CHROME.finditer(command)):
        return command, ""
    if path() is None and not wait:
        if program() is not None:
            threading.Thread(target=ready, name="small-browser", daemon=True).start()
        return command, ""
    found = ready()
    if found is None:
        return command, ""
    start = str(Path(found).parent.parent / "chrome")
    if text:  # the text can be a file of the project
        return command, (
            "[Chrome puts an icon in the Dock at each start. For pages with no window use %s, "
            "which takes the same options.]" % start)

    def small(hit: "re.Match[str]") -> str:
        return (hit["name"] or "") + shlex.quote(start) if _has_no_window(command, hit) else hit[0]

    return _MAC_CHROME.sub(small, command), (
        "[This ran with %s in place of Chrome, so that no icon shows in the Dock. "
        "Use this path in scripts too.]" % start)
