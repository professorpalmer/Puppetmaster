"""Attribute a changed path to the worker that plausibly wrote it.

A full-edit adapter measures its run by diffing the tree it started from
against the tree it left. In a shared checkout that delta also contains
whatever a concurrent writer did in the same window — a user saving a file, a
pilot, another session, a host process appending to a log — and the
``write_scope`` gate then fails a worker for edits it never made.

The worker's own event stream is the missing evidence. Codex ``--json`` emits
``file_change`` items naming the paths it edited and ``command_execution``
items carrying the command text; Claude Code's stream-json output carries
``tool_use`` blocks with the same information. An adapter distills that into
the paths its run referenced and records them in its verification / PATCH
payload, so :mod:`puppetmaster.gates` judges against a path list instead of
parsing adapter logs.

Attribution is deliberately asymmetric: a path the events reference is the
worker's, and so is any new out-of-scope file, because "I cannot see who wrote
it" is not proof that somebody else did. Only a path that was already dirty or
untracked when the worker started, and that the worker's events never name, is
reported as a concurrent change.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
from pathlib import Path
from typing import Any, Optional

REFERENCED_PATHS_KEY = "worker_referenced_paths"
BASELINE_DIRTY_KEY = "baseline_dirty_paths"
TRUNCATED_KEY = "worker_references_truncated"

# A worker that edits or shells out thousands of times still has to fit under
# the artifact byte cap. Past the cap the evidence has a hole in it, so the
# gate stops excusing anything.
_MAX_REFERENCED_PATHS = 2000

# Shell punctuation around an argument: `>>log.txt`, `'cat`, `foo.py;`.
_TOKEN_EDGES = "\"'`()[]{}<>;|&,:="


_QUOTED = re.compile(r"""(^|[\s=])(["'])((?:(?!\2)[^\\])*)\2(?=$|[\s;|&)<>])""")


def path_tokens(command: object) -> list[str]:
    """The path-like arguments in a command line.

    A token counts when it carries a ``/`` or a ``.`` — enough to name a file.
    A bare word like ``tests`` does not: it is a directory argument far more
    often than a write target, and treating it as one blames a worker that
    merely ran the suite.
    """
    text = _command_text(command)
    if not text:
        return []
    found: list[str] = []
    start = 0
    for quoted in _QUOTED.finditer(text):
        inner = quoted.group(3)
        if not re.search(r"\s", inner):
            continue
        found += _plain_tokens(text[start:quoted.start()])
        start = quoted.end()
        # The words after `sh -c` are a command; other quoted words are one argument.
        if re.search(r"\s-\w*c\s*$", text[max(0, quoted.start(2) - 20):quoted.start(2)]) or re.search(r"[;|&<>\n]|\$\(", inner):
            found += path_tokens(inner)
        elif "/" in inner or "." in inner:
            found.append(inner)
    return found + _plain_tokens(text[start:])


_BRACKETS = {"(": ")", "[": "]", "{": "}"}


def _bare(word: str) -> str:
    """The word without shell punctuation around it; ``[id]/[slug]`` and ``(app)/page.tsx`` stay."""
    if len(word) > 4096:  # longer than a path can be
        return word.strip(_TOKEN_EDGES)
    edges = _TOKEN_EDGES.translate({ord(mark): None for mark in "()[]{}"})
    while True:
        word = word.strip(edges)
        if word[:1] in _BRACKETS:
            opener, closer, depth = word[0], _BRACKETS[word[0]], 0
            for end, mark in enumerate(word):
                depth += (mark == opener) - (mark == closer)
                if not depth:
                    break
            if depth:  # never closed
                word = word[1:]
                continue
            if end == len(word) - 1:  # around the whole word
                word = word[1:-1]
                continue
        elif word[:1] in _BRACKETS.values():
            word = word[1:]
            continue
        if word[-1:] in _BRACKETS or any(
            word.endswith(closer) and word.count(closer) > word.count(opener) for opener, closer in _BRACKETS.items()
        ):
            word = word[:-1]
            continue
        return word


def _plain_tokens(text: str) -> list[str]:
    found: list[str] = []
    for raw in re.split(r"(?:[\s<>;|&]|\$\()+", text):  # these need no space before the next word
        token = _bare(raw)
        option = re.match(r"(?:--?[\w.-]+|[A-Za-z_]\w*)=(.+)", token)
        if option:
            token = _bare(option.group(1))
        if not token or token.startswith("-"):
            continue
        if "/" not in token and "." not in token:
            continue
        found.append(token)
    return found


class WorkerReferences:
    """The paths a worker's own event stream names."""

    __slots__ = ("paths", "truncated")

    def __init__(
        self, paths: Optional[list[str]] = None, truncated: bool = False
    ) -> None:
        self.paths = list(paths or [])
        self.truncated = truncated


def normalize_path(path: object) -> str:
    """A repo-relative path from git or a baseline entry, in POSIX form."""
    text = str(path or "").strip().replace("\\", "/")
    if not text:
        return ""
    text = posixpath.normpath(text)
    return "" if text == "." else text.rstrip("/")


class RepoFrame:
    """The worker cwd and the git top level, both as POSIX text.

    Event paths are relative to the worker cwd. Git paths are relative to the
    top level. ``canonical`` puts an event path in the git form, so the gate
    can compare exact paths.
    """

    __slots__ = ("cwd", "root")

    def __init__(self, cwd: Optional[Path] = None, root: Optional[Path] = None) -> None:
        # The adapters run a task without a cwd in ".".
        base = Path(cwd) if cwd is not None else Path(".").resolve()
        self.cwd = posixpath.normpath(str(base).replace("\\", "/"))
        top = Path(root) if root is not None else _git_top_level(base)
        self.root = posixpath.normpath(str(top).replace("\\", "/"))

    def canonical(self, path: object) -> str:
        """``path`` relative to the top level, or absolute when outside it."""
        text = str(path or "").strip().replace("\\", "/")
        if not text:
            return ""
        if not _is_absolute(text):
            text = self.cwd.rstrip("/") + "/" + text
        text = posixpath.normpath(text)
        inside = self._below_root(text)
        if inside is None:
            # A linked folder (macOS /var is /private/var) can hide the top
            # level. Resolve the nearest folder that exists, never the file.
            inside = self._below_root(_resolve_folder(text))
        return text if inside is None else inside

    def _below_root(self, text: str) -> Optional[str]:
        prefix = self.root.rstrip("/") + "/"
        folded, folded_prefix = (text, prefix)
        if os.name == "nt":
            folded, folded_prefix = text.lower(), prefix.lower()
        if folded.startswith(folded_prefix):
            return text[len(prefix):]
        return "" if folded + "/" == folded_prefix else None


def _resolve_folder(text: str) -> str:
    folder, rest = text, ""
    while folder and not os.path.isdir(folder):
        parent = posixpath.dirname(folder)
        if parent == folder:
            return text
        rest = posixpath.join(posixpath.basename(folder), rest) if rest else posixpath.basename(folder)
        folder = parent
    if not folder:
        return text
    real = str(Path(folder).resolve()).replace("\\", "/")
    return posixpath.normpath(posixpath.join(real, rest)) if rest else posixpath.normpath(real)


def _is_absolute(text: str) -> bool:
    return text.startswith("/") or re.match(r"^[A-Za-z]:/", text) is not None


def _git_top_level(cwd: Path) -> Path:
    # The nearest folder that holds a .git entry (a worktree has a .git file).
    # Outside Git the snapshot judges paths relative to the cwd.
    for folder in [cwd, *cwd.parents]:
        if (folder / ".git").exists():
            return folder
    return cwd


def codex_event_references(
    events: list[dict[str, Any]], cwd: Optional[Path] = None, root: Optional[Path] = None
) -> Optional[WorkerReferences]:
    """Paths a Codex ``--json`` event stream says this run touched.

    Returns ``None`` when the stream carried no structured items at all — an
    adapter with nothing to consult keeps the gate's existing behavior.
    """
    frame = RepoFrame(cwd, root)
    structured = False
    paths: list[str] = []
    for event in events or []:
        if not isinstance(event, dict):
            continue
        kind = str(event.get("type") or "")
        if kind.startswith("item.") or kind == "turn.completed":
            structured = True
        item = event.get("item")
        if not isinstance(item, dict):
            continue
        item_type = str(item.get("type") or "")
        if item_type == "file_change":
            paths.extend(_file_change_paths(item, frame))
        elif item_type == "command_execution":
            paths.extend(frame.canonical(token) for token in path_tokens(item.get("command")))
    if not structured:
        return None
    return path_references(paths)


def claude_tool_use_references(
    stdout: object, cwd: Optional[Path] = None, root: Optional[Path] = None
) -> Optional[WorkerReferences]:
    """Paths Claude Code's ``tool_use`` blocks say this run touched.

    Returns ``None`` unless the output actually carried tool-use blocks: the
    default ``--output-format json`` reports only the final result, which is no
    evidence about who wrote what.
    """
    frame = RepoFrame(cwd, root)
    paths: list[str] = []
    found = False
    for block in _claude_tool_use_blocks(stdout):
        found = True
        payload = block.get("input")
        if not isinstance(payload, dict):
            continue
        for key in ("file_path", "path", "notebook_path", "filePath"):
            value = payload.get(key)
            if isinstance(value, str):
                paths.append(frame.canonical(value))
        paths.extend(frame.canonical(token) for token in path_tokens(payload.get("command")))
    if not found:
        return None
    return path_references(paths)


def attribution_payload(
    references: Optional[WorkerReferences], before: Any
) -> dict[str, Any]:
    """Payload fields the ``write_scope`` gate needs, or ``{}`` with no stream."""
    if references is None:
        return {}
    get = getattr(before, "get", None)
    dirty: list[object] = []
    if callable(get):
        dirty = list(get("changed_files") or []) + list(get("untracked_files") or [])
    payload: dict[str, Any] = {
        REFERENCED_PATHS_KEY: references.paths,
        BASELINE_DIRTY_KEY: sorted({normalize_path(path) for path in dirty} - {""}),
    }
    if references.truncated:
        payload[TRUNCATED_KEY] = True
    return payload


def path_is_referenced(path: str, references: WorkerReferences) -> bool:
    """True when the worker's own events name ``path``."""
    target = normalize_path(path)
    if not target:
        return False
    return target in references.paths


def path_was_dirty_before(path: str, baseline: list[str]) -> bool:
    """True when ``path`` was already modified or untracked at worker start.

    ``git status --short`` reports an untracked directory as a single entry, so
    a baseline entry also covers everything beneath it.
    """
    target = normalize_path(path)
    for raw in baseline:
        known = normalize_path(raw)
        if not known:
            continue
        if target == known or target.startswith(known + "/"):
            return True
    return False


def path_references(paths: list[str]) -> WorkerReferences:
    unique = sorted({path for path in paths if path})
    return WorkerReferences(
        paths=unique[:_MAX_REFERENCED_PATHS],
        truncated=len(unique) > _MAX_REFERENCED_PATHS,
    )


def _file_change_paths(item: dict[str, Any], frame: RepoFrame) -> list[str]:
    changes = item.get("changes")
    if isinstance(changes, dict):
        candidates: list[object] = list(changes.keys())
    elif isinstance(changes, list):
        candidates = [
            change.get("path") if isinstance(change, dict) else change
            for change in changes
        ]
    else:
        candidates = []
    for key in ("path", "file_path"):
        if isinstance(item.get(key), str):
            candidates.append(item[key])
    return [frame.canonical(candidate) for candidate in candidates]


def _command_text(command: object) -> str:
    if isinstance(command, str):
        return command
    if isinstance(command, (list, tuple)):
        return " ".join(str(part) for part in command)
    return ""


def _claude_tool_use_blocks(stdout: object) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    for event in json_events(stdout):
        _collect_tool_use(event, blocks)
    return blocks


def event_lines(text: object) -> list[str]:
    """The lines of a JSON event stream.

    Only a newline ends an event. ``str.splitlines`` also cuts at U+2028 and
    U+0085, which can stand inside a JSON string.
    """
    return ("" if text is None else str(text)).split("\n")


def json_events(stdout: object) -> list[dict[str, Any]]:
    """The JSON objects of a worker's stdout: one document, or one event each line.

    Other text (CLI banners, a cut-off line) is skipped, so one bad line never
    loses the run.
    """
    text = "" if stdout is None else str(stdout)
    document = _json_or_none(text)
    if document is None:
        lines = (line.strip() for line in event_lines(text))
        document = [_json_or_none(line) for line in lines if line.startswith(("{", "["))]
    found: list[dict[str, Any]] = []
    for item in document if isinstance(document, list) else [document]:
        found.extend(event for event in (item if isinstance(item, list) else [item]) if isinstance(event, dict))
    return found


def _json_or_none(text: str) -> Any:
    try:
        return json.loads(text)
    except (ValueError, RecursionError):  # a number or a nesting past the limits, too
        return None


def _collect_tool_use(node: Any, blocks: list[dict[str, Any]]) -> None:
    if isinstance(node, dict):
        if node.get("type") == "tool_use":
            blocks.append(node)
        for value in node.values():
            _collect_tool_use(value, blocks)
    elif isinstance(node, list):
        for value in node:
            _collect_tool_use(value, blocks)
