"""Group the hunks of a unified diff by their exact substitution.

A large refactor is one transformation with many instances. The reviewer
reads the rule once, a few samples, and each deviation, not every hunk.
Two hunks share a pattern only when their signatures are exactly equal.
"""

from __future__ import annotations

import argparse
import difflib
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

Signature = Tuple[Tuple[str, str], ...]

WHITESPACE_SIGNATURE: Signature = (("", ""),)
DISPLAY_LIMIT = 400

# A number keeps a dot only when a digit follows it: `1.5` is one token, and
# `self.0.name` ends its number at `0`.
_TOKEN = re.compile(r"[^\W\d]\w*|\d\w*(?:\.\d\w*)*|\S")
_IDENTIFIER = re.compile(r"[^\W\d]\w*")
_INDENT_TOKEN = re.compile(r"<indent (?:'[^']*'|\"[^\"]*\")>")
PARTIAL_INDENT = ("<indent>", "<only some lines>")
_HUNK_HEADER = re.compile(r"^@@+ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_ESCAPES = {
    "a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13,
    '"': 34, "\\": 92,
}


@dataclass(frozen=True)
class Hunk:
    """One maximal run of changed lines inside a diff hunk."""

    path: str
    line: int
    removed: Tuple[str, ...]
    added: Tuple[str, ...]


def _unquote(text: str) -> str:
    """Decode a git C-style quoted path. Octal escapes are UTF-8 bytes."""
    body = text[1:-1]
    out = bytearray()
    i = 0
    while i < len(body):
        ch = body[i]
        if ch != "\\" or i + 1 >= len(body):
            out.extend(ch.encode("utf-8"))
            i += 1
            continue
        nxt = body[i + 1]
        if nxt in "01234567":
            digits = body[i + 1:i + 4]
            j = 0
            while j < len(digits) and digits[j] in "01234567":
                j += 1
            out.append(int(digits[:j], 8) & 0xFF)
            i += 1 + j
        else:
            out.append(_ESCAPES.get(nxt, ord(nxt) if ord(nxt) < 128 else 63))
            i += 2
    return out.decode("utf-8", errors="replace")


def _header_path(rest: str) -> Optional[str]:
    """Return the path of a ---/+++ line, or None for /dev/null."""
    rest = rest.strip("\r")
    if rest.startswith('"'):
        end = 1
        while end < len(rest):
            if rest[end] == "\\":
                end += 2
                continue
            if rest[end] == '"':
                break
            end += 1
        path = _unquote(rest[:end + 1])
    else:
        # A plain diff can put a timestamp after a tab.
        path = rest.split("\t", 1)[0]
    if path == "/dev/null":
        return None
    if path.startswith("a/") or path.startswith("b/"):
        path = path[2:]
    return path


def parse_diff(text: str) -> List[Hunk]:
    """Read unified diff text and return its hunks in diff order."""
    hunks: List[Hunk] = []
    old_path: Optional[str] = None
    new_path: Optional[str] = None
    old_left = 0
    new_left = 0
    new_line = 0
    removed: List[str] = []
    added: List[str] = []
    run_line = 0

    def flush() -> None:
        if removed or added:
            path = new_path if new_path is not None else old_path
            hunks.append(Hunk(path or "", run_line, tuple(removed), tuple(added)))
        del removed[:]
        del added[:]

    for raw in text.split("\n"):
        line = raw[:-1] if raw.endswith("\r") else raw
        if old_left > 0 or new_left > 0:
            tag = line[:1]
            if tag == "\\":
                continue
            if tag == "-" and old_left > 0:
                if not removed and not added:
                    run_line = new_line
                removed.append(line[1:])
                old_left -= 1
                continue
            if tag == "+" and new_left > 0:
                if not removed and not added:
                    run_line = new_line
                added.append(line[1:])
                new_left -= 1
                new_line += 1
                continue
            if tag == " " or line == "":
                # Some tools strip the space of an empty context line.
                flush()
                old_left -= 1
                new_left -= 1
                new_line += 1
                continue
            flush()
            old_left = new_left = 0
        if line.startswith("\\"):
            continue
        flush()
        if line.startswith("diff --git "):
            old_path = new_path = None
        elif line.startswith("--- "):
            old_path = _header_path(line[4:])
            new_path = None
        elif line.startswith("+++ "):
            new_path = _header_path(line[4:])
        else:
            match = _HUNK_HEADER.match(line)
            if match:
                old_left = int(match.group(2)) if match.group(2) is not None else 1
                new_start = int(match.group(3))
                new_left = int(match.group(4)) if match.group(4) is not None else 1
                # A zero count names the line before the change.
                new_line = new_start + 1 if new_left == 0 else new_start
    flush()
    return hunks


def _tokens(lines: Tuple[str, ...]) -> List[str]:
    """Tokens of the lines, with one token for the indentation of each line.

    Indentation is syntax in Python. Without its token, a hunk that also moves
    a line into or out of a block has the signature of the plain substitution,
    and the pattern hides the move from the reviewer. Other whitespace is
    dropped.
    """
    tokens: List[str] = []
    for line in lines:
        body = line.lstrip(" \t")
        if not body.strip():
            continue
        tokens.append("<indent %r>" % line[:len(line) - len(body)])
        tokens.extend(_TOKEN.findall(body))
    return tokens


def signature(hunk: Hunk) -> Signature:
    """Return the sorted set of token-run substitutions of a hunk."""
    old = _tokens(hunk.removed)
    new = _tokens(hunk.added)
    pairs = set()
    moved = kept = 0
    matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        indents = sum(1 for token in old[i1:i2] if token.startswith("<indent "))
        if tag == "equal":
            kept += indents
            continue
        # A line that is only removed or only added did not move.
        if indents and any(token.startswith("<indent ") for token in new[j1:j2]):
            moved += indents
        pairs.add((" ".join(old[i1:i2]), " ".join(new[j1:j2])))
    if moved and kept:
        # A set has no counts. Without this pair, a hunk that moves one of
        # its lines has the signature of a hunk that moves each line.
        pairs.add(PARTIAL_INDENT)
    return tuple(sorted(pairs))


def _cut(text: str) -> str:
    if len(text) > DISPLAY_LIMIT:
        return text[:DISPLAY_LIMIT] + " ..."
    return text


def _sig_view(sig: Signature) -> List[Dict[str, str]]:
    return [{"old": _cut(old), "new": _cut(new)} for old, new in sig]


def _old_name(sig: Signature) -> Optional[str]:
    """The replaced identifier of a pattern that replaces one name, else None."""
    if len(sig) == 1 and _IDENTIFIER.fullmatch(sig[0][0]) and _INDENT_TOKEN.sub("", sig[0][1]).strip():
        return sig[0][0]
    return None


def _hunk_key(hunk: Hunk) -> Tuple[str, int, Tuple[str, ...], Tuple[str, ...]]:
    return (hunk.path, hunk.line, hunk.removed, hunk.added)


def _hunk_view(hunk: Hunk) -> Dict[str, object]:
    return {
        "path": hunk.path,
        "line": hunk.line,
        "removed": list(hunk.removed),
        "added": list(hunk.added),
    }


def collapse(
    hunks: List[Hunk],
    *,
    min_instances: int = 3,
    samples: int = 3,
    max_locations: int = 200,
) -> Dict[str, object]:
    """Group hunks by exact signature into patterns and deviations."""
    groups: Dict[Signature, List[Hunk]] = {}
    for hunk in hunks:
        sig = signature(hunk) or WHITESPACE_SIGNATURE
        groups.setdefault(sig, []).append(hunk)

    patterns: List[Dict[str, object]] = []
    deviations: List[Tuple[Signature, Hunk]] = []
    ordered = sorted(groups.items(), key=lambda item: (-len(item[1]), item[0]))
    for sig, members in ordered:
        members = sorted(members, key=_hunk_key)
        if len(members) < min_instances:
            deviations.extend((sig, hunk) for hunk in members)
            continue
        shown = members[:max_locations]
        patterns.append({
            "id": "p%d" % (len(patterns) + 1),
            "instances": len(members),
            "files": len({hunk.path for hunk in members}),
            "signature": _sig_view(sig),
            "old_name": _old_name(sig),
            "samples": [_hunk_view(hunk) for hunk in members[:samples]],
            "locations": [{"path": h.path, "line": h.line} for h in shown],
            "locations_omitted": len(members) - len(shown),
            "whitespace_only": sig == WHITESPACE_SIGNATURE,
        })

    deviations.sort(key=lambda item: (_hunk_key(item[1]), item[0]))
    deviation_views = []
    for sig, hunk in deviations:
        view = _hunk_view(hunk)
        view["signature"] = _sig_view(sig)
        deviation_views.append(view)

    return {
        "hunks": len(hunks),
        "files": len({hunk.path for hunk in hunks}),
        "patterns": patterns,
        "deviations": deviation_views,
        "collapsed_hunks": sum(int(p["instances"]) for p in patterns),
        "review_units": len(patterns) + len(deviation_views),
    }


def _fenced(body_lines: List[str], info: str = "diff") -> List[str]:
    longest = 0
    for text in body_lines:
        for run in re.findall(r"`+", text):
            longest = max(longest, len(run))
    fence = "`" * max(3, longest + 1)
    return [fence + info] + body_lines + [fence]


def _diff_lines(removed: List[str], added: List[str]) -> List[str]:
    return ["-" + text for text in removed] + ["+" + text for text in added]


def render_markdown(report: Dict[str, object]) -> str:
    """Render a collapse report as plain Markdown, deviations first."""
    patterns = report["patterns"]
    deviations = report["deviations"]
    out = [
        "%d hunks in %d files: %d patterns cover %d hunks, %d deviations to read"
        % (report["hunks"], report["files"], len(patterns),
           report["collapsed_hunks"], len(deviations)),
        "",
        "## Deviations",
        "",
    ]
    if not deviations:
        out += ["None.", ""]
    for dev in deviations:
        out.append("### %s:%d" % (dev["path"], dev["line"]))
        out.append("")
        out += _fenced(_diff_lines(dev["removed"], dev["added"]))
        out.append("")
    out += ["## Patterns", ""]
    if not patterns:
        out += ["None.", ""]
    for pat in patterns:
        title = "### %s: %d instances in %d files" % (
            pat["id"], pat["instances"], pat["files"])
        if pat["whitespace_only"]:
            title += " (whitespace only)"
        out += [title, "", "Substitution:", ""]
        subst: List[str] = []
        for pair in pat["signature"]:
            subst += ["- " + pair["old"], "+ " + pair["new"]]
        out += _fenced(subst)
        out.append("")
        for sample in pat["samples"]:
            out += ["Sample %s:%d:" % (sample["path"], sample["line"]), ""]
            out += _fenced(_diff_lines(sample["removed"], sample["added"]))
            out.append("")
        by_path: Dict[str, List[str]] = {}
        for loc in pat["locations"]:
            by_path.setdefault(loc["path"], []).append(str(loc["line"]))
        out.append("Locations:")
        out.append("")
        for path, lines in by_path.items():
            out.append("- %s: %s" % (path, ", ".join(lines)))
        if pat["locations_omitted"]:
            out.append("- and %d more" % pat["locations_omitted"])
        out.append("")
        if pat.get("leftovers"):
            out += ["Still has the old name (%d places):" % (
                len(pat["leftovers"]) + pat.get("leftovers_omitted", 0)), ""]
            for place in pat["leftovers"]:
                # The data keeps a carriage return in the line. The page shows it as \r.
                text = str(place["text"]).replace("`", "'").replace("\r", "\\r")
                out.append("- %s:%d: `%s`" % (place["path"], place["line"], text))
            if pat.get("leftovers_omitted"):
                out.append("- and %d more" % pat["leftovers_omitted"])
            out.append("")
    return "\n".join(out).rstrip("\n") + "\n"


class GitError(RuntimeError):
    """Git could not give the diff."""


_GIT_SECONDS = 60


def _git(cwd: str, args: List[str], *, ok: Tuple[int, ...] = (0,)) -> str:
    """The output of a git command, with each carriage return as git wrote it.

    A carriage return can be in a file name, in a line, or be a change of
    line ending. The callers split at newlines or at NUL characters.
    """
    # A diff or grep must not start a program that the repository names.
    cmd = ["git", "-C", cwd, "-c", "core.fsmonitor=false", "-c", "core.quotepath=true"] + args
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=_GIT_SECONDS, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitError(str(exc))
    out = proc.stdout.decode("utf-8", errors="replace")
    if proc.returncode not in ok:
        error = proc.stderr.decode("utf-8", errors="replace").strip()
        raise GitError(error or "git exit %d" % proc.returncode)
    return out


def git_diff(cwd: str, base: str = "HEAD", paths: Optional[List[str]] = None) -> str:
    """The diff of the work tree against ``base``, new files included.

    ``git diff`` does not list a file that git does not track. Each such file
    (ignored files excluded) is added as a diff against the empty file.
    """
    scope = ["--"] + list(paths or [])
    top = _git(cwd, ["rev-parse", "--show-toplevel"]).strip()
    # A rename is a removed file and a new file, so both paths are in the diff.
    text = _git(cwd, ["diff", "--no-ext-diff", "--no-textconv", "--no-renames", "-U0", base] + scope)
    # With no path the diff is of the whole repository, so list its new files from the top.
    new_files = _git(cwd if paths else top,
                     ["ls-files", "--others", "--exclude-standard", "--full-name", "-z"] + scope)
    for path in [name for name in new_files.split("\0") if name]:
        # Exit 1 means "the files differ", which is each new file.
        text += _git(top, ["diff", "--no-index", "--no-ext-diff", "--no-textconv", "-U0",
                           "--", "/dev/null", path], ok=(0, 1))
    return text


def changed_paths(cwd: str, base: str = "HEAD") -> List[str]:
    """Each path that differs from ``base`` in the work tree, also one with no text hunk.

    An empty new file, a binary file and a change of mode have no hunk.
    """
    top = _git(cwd, ["rev-parse", "--show-toplevel"]).strip()
    names = _git(top, ["diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", base, "--"])
    names += _git(top, ["ls-files", "--others", "--exclude-standard", "--full-name", "-z"])
    return sorted({name for name in names.split("\0") if name})


def add_leftovers(report: Dict[str, object], cwd: str, *, limit: int = 50) -> Dict[str, object]:
    """Add to each one-name pattern the places that still have the old name.

    A pattern shows that each of its hunks applies the substitution. It does
    not show a place that was missed. For a pattern that replaces one
    identifier, a whole-word search of the work tree finds those places.
    """
    try:
        # The diff is of the whole repository, so the search is too.
        top = _git(cwd, ["rev-parse", "--show-toplevel"]).strip()
    except GitError:
        return report
    for pattern in report["patterns"]:
        old_name = pattern.get("old_name")
        if not old_name:
            continue
        try:
            found = _git(top, ["grep", "-n", "-w", "-F", "-I", "--untracked", "--no-color", "--full-name", "-z",
                               "-e", old_name], ok=(0, 1))
        except GitError:
            continue
        places = []
        # Each record ends at a newline. splitlines() also cuts at a form feed inside a line.
        # `git grep -w` reads only ASCII letters as word characters: `café` matches in `caféé`.
        whole = re.compile(r"(?<!\w)" + re.escape(old_name) + r"(?!\w)")
        # Each record is `path NUL line NUL text NEWLINE`. A path can hold a
        # newline, so the records are read by their NUL fields.
        fields = found.split("\0")
        path = fields[0]
        for index in range(1, len(fields) - 1, 2):
            text, _, following = fields[index + 1].partition("\n")
            if fields[index].isdigit() and whole.search(text):
                places.append({"path": path, "line": int(fields[index]), "text": _cut(text.strip())})
            path = following
        places.sort(key=lambda place: (place["path"], place["line"]))
        pattern["leftovers"] = places[:limit]
        pattern["leftovers_omitted"] = max(0, len(places) - limit)
    return report


def _min_instances(value: str) -> int:
    number = int(value)
    if number < 2:
        raise argparse.ArgumentTypeError("must be >= 2")
    return number


_HELP = ("Group the hunks of a diff by exact substitution: read the rule once, "
         "a few samples, and each deviation.")


def _arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--base", default="HEAD",
                        help="Git ref to compare the working tree with (default HEAD). "
                             "New files that git does not ignore are included.")
    parser.add_argument("--cwd", default=".", help="Repository directory.")
    parser.add_argument("--diff", help="Read a diff from FILE ('-' for stdin) and run no git.")
    parser.add_argument("--min-instances", type=_min_instances, default=3,
                        help="Hunks with one substitution that make a pattern (default 3).")
    parser.add_argument("--json", action="store_true", help="Print the JSON report.")
    parser.add_argument("paths", nargs="*", help="Limit the diff to these paths.")


def add_parser(subcommands) -> None:
    _arguments(subcommands.add_parser("collapse", help=_HELP, description=_HELP))


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="puppetmaster collapse", description=_HELP)
    _arguments(parser)
    return run_command(parser.parse_args(argv))


def run_command(args: argparse.Namespace) -> int:
    if args.diff is not None:
        if args.diff == "-":
            stream = getattr(sys.stdin, "buffer", None)
            if stream is not None:
                text = stream.read().decode("utf-8", errors="replace")
            else:
                text = sys.stdin.read()
        else:
            with open(args.diff, encoding="utf-8", errors="replace", newline="") as handle:
                text = handle.read()
    else:
        try:
            text = git_diff(args.cwd, args.base, list(args.paths))
        except GitError as exc:
            print("error: %s" % exc, file=sys.stderr)
            return 2

    report = collapse(parse_diff(text), min_instances=args.min_instances)
    if args.diff is None:
        add_leftovers(report, args.cwd)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        sys.stdout.write(render_markdown(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
