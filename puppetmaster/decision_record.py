"""Decisions that a build worker made and that its task did not specify.

A worker that builds makes choices on behalf of the person who signs the
change: an interface, a data shape, a default. The person must review those
choices, not each line. A flow that sets ``decisions: true`` asks each build
worker for a typed list of them in a ``DECISIONS:`` block. This module reads
the block, checks each entry against the files the worker changed, and merges
the lists of a run into one list with the widest scope first.

The worker gives the scope. The runtime does not measure it.
"""
from __future__ import annotations

import json
import re
import posixpath
from dataclasses import dataclass
from typing import Any, Iterable, Optional

# Widest first: this is the order a person reads them in.
SCOPES = ("external", "unclassified", "interface", "local")
MAX_DECISIONS = 12
_TEXT_CHARS = 300
_LIST_ITEMS = 8
_PATH_CHARS = 1024
_SUMMARY_ITEMS = 8
_LINE_BREAK = re.compile(r"\r\n|\r|\n")
_MARKER_LINE = re.compile(r"[`*]*DECISIONS[`*]*:(.*)\Z", re.DOTALL)
_FENCE_CLOSE = re.compile(r"\s*`{3,}\Z")
_FENCE_OPEN = re.compile(r"^(?:`{3,}[\w+-]*|`+)\s*")

INSTRUCTION = (
    "Before the VERDICT line, report the decisions you made that the task did not specify: "
    "an interface, a data shape, a dependency, a default, a trade-off. Do not list routine code. "
    "Write `DECISIONS:` and then one JSON array of at most 12 entries, each "
    '`{"choice": "<what you chose>", "alternatives": ["<what you did not choose>"], '
    '"reason": "<why>", "revert": "<how to undo it>", "scope": "local|interface|external", '
    '"files": ["<a path you changed for it>"]}`. '
    "`local` stays inside your own files. `interface` changes something that other code or a "
    "user reads or calls. `external` adds a dependency, changes stored data, or is not undone "
    "by a revert of your files. On a revision, list each decision that still stands, not only "
    "the new ones. Keep each field to one sentence. Write `DECISIONS: []` when the task "
    "specified everything."
)


@dataclass(frozen=True)
class Decision:
    choice: str
    reason: str
    scope: str
    alternatives: tuple[str, ...] = ()
    revert: str = ""
    files: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {"choice": self.choice, "alternatives": list(self.alternatives), "reason": self.reason,
                "revert": self.revert, "scope": self.scope, "files": list(self.files)}


@dataclass(frozen=True)
class Report:
    """One worker's block. ``dropped`` counts the entries that were not kept (not readable, or past the limit)."""

    decisions: tuple[Decision, ...]
    dropped: int = 0


def parse(text: object) -> Optional[Report]:
    """Read the last ``DECISIONS:`` block of a worker reply; None when there is none.

    The block ends at the ``VERDICT:`` line or at the end of the text (an
    adapter can remove the verdict line before the text gets here).
    """
    if not isinstance(text, str):
        return None
    # Only a newline or a carriage return ends a line. splitlines() also cuts at
    # U+2028 and other separators that a JSON string can hold.
    lines = _LINE_BREAK.split(text)
    found = next(((index, match) for index in range(len(lines) - 1, -1, -1)
                  for match in [_MARKER_LINE.match(lines[index].strip())] if match), None)
    if found is None:
        return None
    start, marker = found
    # The marker can be bold or code (`**DECISIONS:**`, `**DECISIONS**:`), and
    # the list can be inline code or a fence that opens on the marker line.
    body = [_unfence(marker.group(1).strip(" \t*")).strip(" \t`")]
    for line in lines[start + 1:]:
        if line.strip().startswith("VERDICT:"):
            break
        body.append(_unfence(line.strip()) if line.strip().startswith("```") else line)
    payload = "\n".join(body).strip()
    try:
        entries = json.JSONDecoder().raw_decode(payload)[0] if payload else None
    except (ValueError, RecursionError):  # a very deep list is an unreadable block
        return Report((), dropped=1)
    if not isinstance(entries, list):
        return Report((), dropped=1)
    decisions = [decision for decision in map(_decision, entries) if decision is not None]
    kept = decisions[:MAX_DECISIONS]
    return Report(tuple(kept), dropped=len(entries) - len(kept))


def _decision(entry: Any) -> Optional[Decision]:
    if not isinstance(entry, dict):
        return None
    choice, reason = _line(entry.get("choice")), _line(entry.get("reason"))
    if not choice:
        return None
    scope = entry.get("scope")
    return Decision(
        choice=choice,
        reason=reason,
        # An unknown scope is not dropped and not read as narrow: the person sees it early.
        scope=scope if scope in ("external", "interface", "local") else "unclassified",
        alternatives=_lines(entry.get("alternatives")),
        revert=_line(entry.get("revert")),
        files=_paths(entry.get("files")),
    )


def _unfence(text: str) -> str:
    """The text of a line without a fence that opens or closes on it: ```json [...]``` gives [...]."""
    return _FENCE_CLOSE.sub("", _FENCE_OPEN.sub("", text, count=1))


def _line(value: Any) -> str:
    return " ".join(value.split())[:_TEXT_CHARS].rstrip() if isinstance(value, str) else ""


def _lines(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return ()
    return tuple([text for text in map(_line, value) if text][:_LIST_ITEMS])


def _paths(value: Any) -> tuple[str, ...]:
    """File names as the worker gave them. A run of spaces in a name is part of the name."""
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return ()
    names = [name.strip("\r\n") for name in value if isinstance(name, str)]
    kept = [_path(name) for name in names if name.strip() and len(name) <= _PATH_CHARS]
    return tuple(list(dict.fromkeys(kept))[:_LIST_ITEMS])


def _path(path: str) -> str:
    return posixpath.normpath(path.replace("\\", "/"))


def record(report: Optional[Report], changed: Iterable[str], earlier: Optional[dict] = None) -> dict:
    """The stored form of one node's block, each entry checked against the changed files.

    ``unchanged_files`` names the files of a decision that the worker did not
    change: the decision does not point at its own diff. ``earlier`` is the
    result that this node had before this turn. On a revision a decision that
    still stands points at a file that the node changed in an earlier turn.
    """
    if report is None:
        return {"reported": False, "items": [], "dropped": 0}
    touched = {_path(str(path)) for path in changed}
    if isinstance(earlier, dict):
        touched.update(_path(str(path)) for path in earlier.get("files") or [])
        for item in (earlier.get("decisions") or {}).get("items") or []:
            touched.update(set(item.get("files") or []) - set(item.get("unchanged_files") or []))
    items = []
    for decision in report.decisions:
        item = decision.to_dict()
        missing = [path for path in decision.files if path not in touched]
        if missing:
            item["unchanged_files"] = missing
        items.append(item)
    return {"reported": True, "items": items, "dropped": report.dropped}


def collect(results: dict, *, item: str = "") -> dict:
    """Merge the records in a run's results (map items included) into one unsorted set."""
    merged: dict[str, Any] = {"items": [], "missing": [], "dropped": 0}
    for node_id, result in (results or {}).items():
        if not isinstance(result, dict):
            continue
        own = result.get("decisions")
        where = f"{item}/{node_id}" if item else str(node_id)
        if isinstance(own, dict):
            if not own.get("reported"):
                merged["missing"].append(where)
            merged["dropped"] += int(own.get("dropped") or 0)
            for entry in own.get("items") or []:
                tagged = {"node": str(node_id), **entry}
                if item:
                    tagged["item"] = item
                if result.get("inherited_from"):
                    tagged["inherited_from"] = result["inherited_from"]
                merged["items"].append(tagged)
        for key, child in (result.get("items") or {}).items():
            nested = (child or {}).get("decisions") if isinstance(child, dict) else None
            if not isinstance(nested, dict):
                continue
            prefix = f"{item}/{key}" if item else str(key)
            for entry in nested.get("items") or []:
                inner = entry.get("item")
                merged["items"].append({**entry, "item": f"{prefix}/{inner}" if inner else prefix})
            merged["missing"].extend(f"{prefix}/{path}" for path in nested.get("missing") or [])
            merged["dropped"] += int(nested.get("dropped") or 0)
    return merged


def report(results: dict) -> dict:
    """The list a person reviews: widest scope first, then the entries that name the most files."""
    merged = collect(results)
    items = sorted(merged["items"], key=_rank)
    by_scope = {scope: sum(1 for entry in items if entry.get("scope") == scope) for scope in SCOPES}
    return {"total": len(items), "by_scope": {scope: count for scope, count in by_scope.items() if count},
            "items": items, "missing": sorted(merged["missing"]), "dropped": merged["dropped"]}


def _rank(entry: dict) -> tuple:
    scope = entry.get("scope")
    return (SCOPES.index(scope) if scope in SCOPES else SCOPES.index("unclassified"),
            not entry.get("unchanged_files"), -len(entry.get("files") or []),
            str(entry.get("item") or ""), str(entry.get("node") or ""), str(entry.get("choice") or ""))


def requested(results: dict) -> bool:
    """True when a node of the run (or of a map item) was asked for decisions."""
    for result in (results or {}).values():
        if not isinstance(result, dict):
            continue
        if isinstance(result.get("decisions"), dict):
            return True
        if any(isinstance(child, dict) and isinstance(child.get("decisions"), dict)
               for child in (result.get("items") or {}).values()):
            return True
    return False


def summary(results: dict) -> dict:
    """The compact form for a pilot's wake summary."""
    full = report(results)
    top = [{key: entry[key] for key in ("scope", "choice", "node", "item", "files", "unchanged_files")
            if entry.get(key)} for entry in full["items"][:_SUMMARY_ITEMS]]
    compact = {"total": full["total"], "by_scope": full["by_scope"], "top": top}
    for key in ("missing", "dropped"):
        if full[key]:
            compact[key] = full[key]
    return compact


def render_markdown(full: dict, *, heading: str = "#") -> str:
    lines = [f"{heading} Decisions to review: {full['total']}", ""]
    if full.get("missing"):
        lines += ["Not reported by: " + ", ".join(f"`{where}`" for where in full["missing"]), ""]
    if full.get("dropped"):
        lines += [f"Entries that were not kept (not readable, or past the limit): {full['dropped']}", ""]
    for index, entry in enumerate(full["items"], 1):
        where = "/".join(part for part in (entry.get("item"), entry.get("node")) if part)
        lines.append(f"{heading}# {index}. [{entry.get('scope')}] {entry.get('choice')}")
        lines.append(f"- From: `{where}`")
        if entry.get("reason"):
            lines.append(f"- Reason: {entry['reason']}")
        if entry.get("alternatives"):
            lines.append("- Not chosen: " + "; ".join(entry["alternatives"]))
        if entry.get("revert"):
            lines.append(f"- Revert: {entry['revert']}")
        if entry.get("files"):
            lines.append("- Files: " + ", ".join(f"`{path}`" for path in entry["files"]))
        if entry.get("unchanged_files"):
            lines.append("- Named but not changed by this worker: "
                         + ", ".join(f"`{path}`" for path in entry["unchanged_files"]))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"
