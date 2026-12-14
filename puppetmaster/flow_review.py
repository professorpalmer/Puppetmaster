"""One page for the person who signs a flow run.

A run that passes its checks still gives the person a diff to read and
choices to accept. The page puts the work in the order a person needs it:
what the runtime did not verify, the files to read first, the decisions the
workers made, each hunk outside a pattern, the patterns, and the evidence
that can be run again.

Each line comes from the run record, the checkout and git. No model writes
the page, and no line is a model's opinion of the code.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, Optional

from puppetmaster import collapse, decision_record, flow
from puppetmaster.conflicts import path_in_scope
from puppetmaster.models import now_iso

_WORK_KINDS = ("agent", "judge", "shell", "map")
_CHECK_KINDS = ("judge", "shell")
_REQUEST_CHARS = 1200
_LISTED = 20
_CHAIN_RUNS = 20
_SCOPE_RANK = {scope: rank for rank, scope in enumerate(decision_record.SCOPES)}
SIGN_VERDICTS = ("approve", "reject")


def build(state_dir: Path, run: Any) -> dict:
    """The review of one top run as data. Reads the checkout; changes nothing."""
    cwd = run.graph["cwd"]
    steps = list(_steps(Path(state_dir), run, "", False))
    decisions = decision_record.report(run.results)
    changes, digest, diff_problem = _changes(cwd, run.base)
    files = _files(Path(state_dir), run, steps, changes, decisions)
    report = {
        "run_id": run.run_id,
        "graph": run.graph.get("id"),
        "status": run.status,
        "reason": run.reason,
        "request": (run.input or "")[:_REQUEST_CHARS],
        "base": run.base,
        "cwd": cwd,
        "digest": digest,
        "signoff": _signoff_state(Path(state_dir), run, digest),
        "evidence": steps,
        "decisions": decisions,
        "changes": changes,
        "files": files,
        "read_first": _read_first(files),
    }
    report["not_verified"] = _not_verified(run, steps, decisions, changes, files, diff_problem)
    report["counts"] = {
        "files": len(files),
        "hunks": changes["hunks"] if changes else 0,
        "decisions": decisions["total"],
        "deviations": len(changes["deviations"]) if changes else 0,
        "patterns": len(changes["patterns"]) if changes else 0,
        "not_verified": len(report["not_verified"]),
    }
    counts = report["counts"]
    counts["review_units"] = counts["decisions"] + counts["deviations"] + counts["patterns"]
    return report


def _steps(state_dir: Path, run: Any, prefix: str, checked_outside: bool) -> Iterator[dict]:
    """The latest result of each work node, map items included, in graph order.

    ``checked_outside`` is true for an item run whose map has a shell or judge
    node after it: that check also covers the builders of the item.
    """
    for node in run.graph.get("nodes") or []:
        kind = node.get("kind")
        if kind not in _WORK_KINDS:
            continue
        where = prefix + node["id"]
        result = run.results.get(node["id"])
        if result is None:
            yield {"where": where, "kind": kind, "ran": False}
            continue
        step: dict[str, Any] = {"where": where, "kind": kind, "ran": True, "ok": bool(result.get("ok")),
                                "verdict": result.get("verdict")}
        for key in ("reason", "error", "inherited_from"):
            if result.get(key):
                step[key] = str(result[key])[:300]
        if kind == "shell":
            step["command"] = node.get("command")
        elif kind == "judge":
            reviewed = result.get("reviewed") or {}
            if reviewed.get("scope"):
                step["scope"] = list(reviewed["scope"])
                step["files"] = reviewed.get("count")
                step["current"] = (flow._source_state(run.graph["cwd"], reviewed["scope"])["digest"]
                                   == reviewed.get("digest"))
        elif kind == "agent":
            step["role"] = node.get("role", "code")
            step["files"] = list(result.get("files") or [])
            step["checked"] = checked_outside or _has_check_after(run.graph, node["id"])
        yield step
        if kind == "map":
            for key, item in (result.get("items") or {}).items():
                child = _load(state_dir, (item or {}).get("run_id"))
                if child is None:
                    yield {"where": f"{where}/{key}", "kind": "item", "ran": True,
                           "ok": bool((item or {}).get("ok")), "verdict": (item or {}).get("verdict"),
                           "files": list((item or {}).get("files") or []), "record": "missing"}
                    continue
                yield from _steps(state_dir, child, f"{prefix}{key}/",
                                  checked_outside or _has_check_after(run.graph, node["id"]))


def _load(state_dir: Path, run_id: Any) -> Optional[Any]:
    try:
        return flow.load_run(state_dir, str(run_id))
    except (flow.FlowError, OSError, ValueError, TypeError):
        return None


def _has_check_after(graph: dict, node_id: str) -> bool:
    """True when the path after the node's success reaches a shell or judge node.

    The edges of a parallel branch leave its parallel node. A ``fail``,
    ``FAIL`` or ``PARTIAL`` edge of the node is not its success path.
    """
    nodes = graph.get("nodes") or []
    kinds = {node["id"]: node.get("kind") for node in nodes}
    starts = [node_id] + [node["id"] for node in nodes
                          if node.get("kind") == "parallel" and node_id in (node.get("branches") or [])]
    seen, todo = set(starts), list(starts)
    while todo:
        current = todo.pop()
        for edge in graph.get("edges") or []:
            target = edge.get("to")
            if edge.get("from") != current or target in seen:
                continue
            if current in starts and edge.get("when") in ("fail", "FAIL", "PARTIAL"):
                continue
            if kinds.get(target) in _CHECK_KINDS:
                return True
            seen.add(target)
            todo.append(target)
    return False


def _diff(cwd: str, base: Optional[dict]) -> tuple[str, str]:
    """The top folder of the checkout and its diff against the base of the run."""
    if not base or not base.get("commit"):
        raise collapse.GitError("the run has no base commit (not a git checkout, or a run from an older version)")
    top = collapse._git(cwd, ["rev-parse", "--show-toplevel"]).strip()
    return top, collapse.git_diff(top, base["commit"])


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _changes(cwd: str, base: Optional[dict]) -> tuple[Optional[dict], Optional[str], Optional[str]]:
    """The collapse report of the run's diff, the digest of that diff, and why there is none."""
    try:
        top, text = _diff(cwd, base)
    except collapse.GitError as exc:
        return None, None, f"no diff: {exc}"
    hunks = collapse.parse_diff(text)
    report = collapse.add_leftovers(collapse.collapse(hunks), top)
    # A pattern lists a limited number of its locations. The file rows need each hunk.
    counts = Counter(hunk.path for hunk in hunks)
    try:
        # A changed file with no text hunk (empty, binary, mode only) is a changed file.
        paths = set(collapse.changed_paths(top, base["commit"])) | set(counts)
    except collapse.GitError:
        paths = set(counts)
    report["hunks_by_file"] = {path: counts.get(path, 0) for path in sorted(paths)}
    return report, _digest(text), None


def _files(state_dir: Path, run: Any, steps: list[dict], changes: Optional[dict], decisions: dict) -> list[dict]:
    """One row for each changed file: who changed it, and what makes it a file to read."""
    if changes is None:
        return []
    workers: dict[str, list[str]] = {}
    for step in [*steps, *_earlier_steps(state_dir, run)]:
        if step["kind"] in ("agent", "item"):
            for path in step.get("files") or []:
                workers.setdefault(path, []).append(step["where"])
    reviews = [step for step in steps if step["kind"] == "judge" and step.get("scope")
               and step.get("verdict") == "PASS" and step.get("current")]
    claims = flow.pilot_claims(state_dir, run.run_id)
    dirty = set((run.base or {}).get("dirty") or [])
    rows: dict[str, dict] = {}

    def row(path: str) -> dict:
        return rows.setdefault(path, {"path": path, "hunks": 0, "deviations": 0, "deviation_lines": 0})

    for path, count in changes["hunks_by_file"].items():
        row(path)["hunks"] = count
    for hunk in changes["deviations"]:
        entry = row(hunk["path"])
        entry["deviations"] += 1
        entry["deviation_lines"] += len(hunk["removed"]) + len(hunk["added"])
    for entry in rows.values():
        path = entry["path"]
        entry["workers"] = sorted(set(workers.get(path) or []))
        entry["claimed_by_pilot"] = any(path_in_scope(path, [claim]) for claim in claims)
        entry["changed_before_run"] = path in dirty
        entry["reviewed_by"] = sorted(step["where"] for step in reviews if path_in_scope(path, step["scope"]))
        named = [item for item in decisions["items"] if path in (item.get("files") or [])]
        entry["decisions"] = [{"scope": item.get("scope"), "choice": item.get("choice")} for item in named]
    return sorted(rows.values(), key=lambda entry: entry["path"])


def _earlier_steps(state_dir: Path, run: Any) -> Iterator[dict]:
    """The steps of the runs that this run continues, while they have the same base.

    A follow-up run reads its diff from the base of the first run. A file that
    a worker of an earlier run changed is that worker's, not a stray change.
    """
    seen = {run.run_id}
    current = run
    while current.continued_from and current.continued_from not in seen and len(seen) < _CHAIN_RUNS:
        earlier = _load(state_dir, current.continued_from)
        if earlier is None or earlier.base != run.base:
            return
        seen.add(earlier.run_id)
        for step in _steps(state_dir, earlier, "", False):
            yield {**step, "where": f"{step['where']} ({earlier.run_id})"}
        current = earlier


def _unowned(entry: dict) -> bool:
    return not (entry["workers"] or entry["claimed_by_pilot"] or entry["changed_before_run"])


def _read_first(files: list[dict]) -> list[dict]:
    """Files in the order to read them, each with the facts that put it there.

    Order: the widest decision scope that names the file, then a file that no
    worker reported, then a file with no current review, then the most lines
    outside a pattern. A file that only had changes before the run is last:
    its hunks are in the diff, and the run did not make them. A file whose
    hunks are all inside patterns and that has no other fact is not in the
    list: the pattern covers it.
    """
    ranked = []
    for entry in files:
        wide = [item for item in entry["decisions"] if item["scope"] != "local"]
        if not (wide or entry["deviations"] or _unowned(entry)):
            continue
        reasons = [f"decision [{item['scope']}]: {item['choice']}" for item in wide]
        if _unowned(entry):
            reasons.append("no worker reported a change to this file")
        if entry["deviations"]:
            reasons.append(f"{_count(entry['deviations'], 'hunk')} outside each pattern "
                           f"({_count(entry['deviation_lines'], 'line')})")
        if not entry["reviewed_by"]:
            reasons.append("no current review covers it")
        earlier = entry["changed_before_run"] and not entry["workers"]
        if earlier:
            reasons.append("it had changes before the run started")
        scope = min((_SCOPE_RANK.get(item["scope"], 1) for item in wide), default=len(_SCOPE_RANK))
        ranked.append(((scope, earlier, not _unowned(entry), bool(entry["reviewed_by"]),
                        -entry["deviation_lines"], entry["path"]),
                       {"path": entry["path"], "reasons": reasons}))
    return [item for _, item in sorted(ranked, key=lambda pair: pair[0])]


def _not_verified(run: Any, steps: list[dict], decisions: dict, changes: Optional[dict],
                  files: list[dict], diff_problem: Optional[str]) -> list[dict]:
    """Each gap the runtime can see. An empty list is not a proof that the change is correct."""
    gaps: list[dict] = []

    def gap(kind: str, detail: str) -> None:
        gaps.append({"kind": kind, "detail": detail})

    if run.status != "done":
        gap("run_not_done", f"the run is {run.status}" + (f": {run.reason}" if run.reason else ""))
    for step in steps:
        where, kind = step["where"], step["kind"]
        if not step["ran"]:
            if kind in _CHECK_KINDS:
                gap("check_did_not_run", f"{kind} `{where}` did not run")
            continue
        if step.get("inherited_from"):
            # The result says nothing about the files as they are now.
            gap("result_from_earlier_run", f"{kind} `{where}` did not run in this run; its result "
                                           f"({_result(step)}) is from {step['inherited_from']}")
            continue
        if not step.get("ok") or step.get("verdict") in ("FAIL", "PARTIAL"):
            cause = step.get("error") or step.get("reason") or step.get("verdict") or "failed"
            gap("failed", f"{kind} `{where}`: {cause}")
        if kind == "judge" and step.get("verdict") == "PASS" and step.get("current") is False:
            gap("stale_review", f"judge `{where}`: files changed after its PASS")
        if kind == "agent" and step.get("role") == "code" and not step.get("checked"):
            gap("no_check_after_build", f"agent `{where}` has no shell or judge node after it")
    for where in decisions["missing"]:
        gap("decisions_not_reported", f"agent `{where}` was asked for its decisions and gave no block")
    if decisions["dropped"]:
        gap("decisions_not_kept", f"{decisions['dropped']} decision entries were not readable or were past the limit")
    for item in decisions["items"]:
        if item.get("unchanged_files"):
            gap("decision_without_change", f"decision \"{item.get('choice')}\" names files its worker did "
                                           f"not change: {', '.join(item['unchanged_files'])}")
    if diff_problem:
        gap("no_diff", diff_problem)
    stray = [entry["path"] for entry in files if _unowned(entry)]
    if stray:
        gap("change_without_worker", "no worker reported a change to: " + _listed(stray))
    before = [entry["path"] for entry in files if entry["changed_before_run"]]
    if before:
        gap("changed_before_run", "these files had changes before the run started, and the diff "
                                  "includes those changes: " + _listed(before))
    for pattern in (changes or {}).get("patterns") or []:
        total = len(pattern.get("leftovers") or []) + int(pattern.get("leftovers_omitted") or 0)
        if total:
            places = [f"`{place['path']}:{place['line']}`" for place in pattern["leftovers"][:5]]
            gap("old_name_remains", f"pattern {pattern['id']} replaces `{pattern['signature'][0]['old']}`, "
                                    f"and {_count(total, 'place')} still have it: " + ", ".join(places)
                                    + (f" (+{total - len(places)} more)" if total > len(places) else ""))
    return gaps


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _listed(paths: list[str]) -> str:
    more = f" (+{len(paths) - _LISTED} more)" if len(paths) > _LISTED else ""
    return ", ".join(f"`{path}`" for path in paths[:_LISTED]) + more


def render_markdown(report: dict) -> str:
    counts = report["counts"]
    lines = [f"# Flow review: {report.get('graph') or 'flow'} ({report['run_id']})", "",
             f"Run status: **{report['status']}**" + (f" ({_one_line(report['reason'])})" if report.get("reason") else ""),
             "", _signoff_line(report.get("signoff") or {"state": "none"}), ""]
    if report["changes"] is None:
        lines += [f"No diff is available. To read: {_count(counts['decisions'], 'decision')}.", ""]
    else:
        lines += [f"{_count(counts['files'], 'file')} changed in {_count(counts['hunks'], 'hunk')}. To read: "
                  f"{_count(counts['decisions'], 'decision')}, {_count(counts['deviations'], 'hunk')} "
                  f"outside each pattern, {_count(counts['patterns'], 'pattern')} "
                  f"({_count(counts['review_units'], 'unit')}).", ""]
    if report.get("request"):
        lines += ["Request:", "", *("> " + text for text in report["request"].splitlines()), ""]
    lines += ["## Not verified", ""]
    if report["not_verified"]:
        lines += [f"- {_one_line(gap['detail'])}" for gap in report["not_verified"]]
    else:
        lines.append("The runtime found no gap. That is not a proof that the change is correct.")
    lines += ["", "## Read first", ""]
    if report["read_first"]:
        for index, entry in enumerate(report["read_first"], 1):
            lines.append(f"{index}. `{entry['path']}`")
            lines += [f"   - {_one_line(reason)}" for reason in entry["reasons"]]
    elif report["changes"] is None:
        lines.append("No diff is available, so there is no file order.")
    else:
        lines.append("No file has a decision of wide scope, a hunk outside a pattern, or a change "
                     "that no worker reported.")
    lines += ["", decision_record.render_markdown(report["decisions"], heading="##").rstrip(), ""]
    if report["changes"] is not None:
        body = collapse.render_markdown(report["changes"]).split("\n", 2)
        lines.append(body[2].rstrip() if len(body) == 3 else "")
        lines.append("")
    lines += ["## Evidence", ""]
    for step in report["evidence"]:
        lines.append(_evidence_line(step))
    return "\n".join(lines).rstrip() + "\n"


def _result(step: dict) -> str:
    if not step.get("ok"):
        return "failed"
    return step.get("verdict") or "ok"


# Markdown ends a line only at a newline or a carriage return.
_LINE_BREAK = re.compile(r"\r\n|\r|\n")


def _one_line(value: Any) -> str:
    """Text from a worker or a graph, as one line: a line break in it must not start a new page line."""
    return " ".join(str(value).split())


def _code(text: str) -> str:
    """Inline code that keeps each character of ``text``; a fenced block for more than one line."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    if "\n" in text or "\r" in text:
        fence = "`" * max(3, longest + 1)
        lines = _LINE_BREAK.split(re.sub(r"(?:\r\n|\r|\n)\Z", "", text))
        return "\n\n" + "\n".join("  " + line for line in [fence, *lines, fence])
    mark = "`" * (longest + 1)
    # Markdown removes one space from each end of a span that has a space at both ends.
    spaced = text.startswith(" ") and text.endswith(" ") and bool(text.strip())
    pad = " " if text.startswith("`") or text.endswith("`") or spaced else ""
    return f" {mark}{pad}{text}{pad}{mark}"


def _evidence_line(step: dict) -> str:
    where, kind = step["where"], step["kind"]
    if not step["ran"]:
        return f"- {kind} `{where}`: did not run"
    result = _result(step)
    line = f"- {kind} `{where}`: {result}"
    if step.get("inherited_from"):
        line += f" in {step['inherited_from']}, did not run in this run"
    if kind == "judge" and step.get("scope"):
        state = "no file changed since" if step.get("current") else "files changed since"
        line += f" on {_count(int(step.get('files') or 0), 'file')} ({state})"
    if kind in ("agent", "item") and step.get("files"):
        line += f", {_count(len(step['files']), 'file')}"
    if step.get("error") or (step.get("reason") and result != "PASS"):
        line += f" ({_one_line(step.get('error') or step.get('reason'))})"
    if kind == "shell" and step.get("command"):
        line += f". Run again:{_code(str(step['command']))}"
    return line


def _signoffs(state_dir: Path, run_id: str) -> list[dict]:
    try:
        found = json.loads((flow.run_path(state_dir, run_id).parent / "signoff.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [entry for entry in found if isinstance(entry, dict)] if isinstance(found, list) else []


def _signoff_state(state_dir: Path, run: Any, digest: Optional[str]) -> dict:
    """The newest sign-off, and whether the checkout still has the content that was signed."""
    history = _signoffs(state_dir, run.run_id)
    if not history:
        return {"state": "none"}
    last = history[-1]
    state = "current" if digest and last.get("digest") == digest else "stale"
    return {"state": state, **{key: last.get(key) for key in ("verdict", "by", "at", "note")}}


def _signoff_line(signoff: dict) -> str:
    if signoff["state"] == "none":
        return "Sign-off: none."
    who = f"{signoff.get('verdict')} by {signoff.get('by')} at {signoff.get('at')}"
    if signoff["state"] == "stale":
        return f"Sign-off: **not current**. The checkout changed after this sign-off: {who}."
    return f"Sign-off: **{who}**."


def sign(state_dir: Path, run: Any, verdict: str, *, by: str, note: str = "") -> dict:
    """Record the person's verdict on the content of the page they read.

    The record holds the digest of the diff. The verdict is refused when the
    checkout does not have the content that the page shows, so an approval
    is never for a change that the person did not see.
    """
    from puppetmaster.fs_permissions import write_private_text

    if verdict not in SIGN_VERDICTS:
        raise ValueError(f"verdict must be one of {', '.join(SIGN_VERDICTS)}")
    if os.environ.get("PUPPETMASTER_WORKER") == "1":
        raise ValueError("a worker cannot sign a run")
    directory = flow.run_path(Path(state_dir), run.run_id).parent
    try:
        page = json.loads((directory / "review.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ValueError(f"no review page for {run.run_id}: run `puppetmaster flow review {run.run_id}` and read it")
    if not page.get("digest"):
        raise ValueError("the review page has no diff, so there is no content to sign")
    try:
        now = _digest(_diff(run.graph["cwd"], run.base)[1])
    except collapse.GitError as exc:
        raise ValueError(f"no diff: {exc}")
    if now != page["digest"]:
        raise ValueError("the checkout changed after the page was written: "
                         f"run `puppetmaster flow review {run.run_id}` again and read the new page")
    at = now_iso()
    record = {"verdict": verdict, "by": by, "at": at, "digest": now, "note": note[:1000],
              "page_written_at": page.get("written_at"),
              # From the write of the page to the verdict: the most time the person had to read it.
              "seconds_since_page": _seconds_between(page.get("written_at"), at),
              "review_units": (page.get("counts") or {}).get("review_units"),
              "not_verified": (page.get("counts") or {}).get("not_verified")}
    write_private_text(directory / "signoff.json",
                       json.dumps([*_signoffs(Path(state_dir), run.run_id), record], indent=2))
    return {"run_id": run.run_id, "signoff": {"state": "current", **record}}


def _seconds_between(start: Any, end: str) -> Optional[float]:
    try:
        return round((datetime.fromisoformat(end) - datetime.fromisoformat(str(start))).total_seconds(), 1)
    except (TypeError, ValueError):
        return None


def write(state_dir: Path, run: Any) -> dict:
    """Write ``review.json`` and ``review.md`` beside the run record; return the compact view."""
    from puppetmaster.fs_permissions import write_private_text

    report = build(Path(state_dir), run)
    report["written_at"] = now_iso()
    directory = flow.run_path(Path(state_dir), run.run_id).parent
    page, data = directory / "review.md", directory / "review.json"
    write_private_text(page, render_markdown(report))
    write_private_text(data, json.dumps(report, indent=2, default=str))
    return {"run_id": run.run_id, "status": run.status, "page": str(page), "report": str(data),
            "counts": report["counts"], "signoff": report["signoff"], "not_verified": [gap["detail"] for gap in report["not_verified"]],
            "read_first": report["read_first"][:8]}
