"""Blind A/B bake-off: judge the output of two arms with a fixed rule.

Idea from DeadInternetStudios/100x-engineer-skill (MIT). Code is ours.

Layout of a bake-off folder::

    <dir>/arms/<arm>/<brief>/...   output of each arm for each brief (two arms)
    <dir>/briefs/<brief>.md        optional task text, copied into ask.md
    <dir>/rubric.md                optional rubric, copied into each ask.md
    <dir>/controls/good/ + bad/    optional planted control (else made here)

``pairs`` writes ``<dir>/judge/<id>/`` folders with neutral names. Each pair
is written two times, with A and B swapped. It adds control folders, writes
the folder-to-arm map to ``key.json`` and its SHA-256 to ``seal.txt``.

``score`` reads ``<dir>/judge/<id>/verdict.json``, applies the both-order
rule and an exact two-sided sign test, and writes ``report.json`` and
``report.md``. The word is "ahead" or "behind" only when the rule passes.
Else the word is "not shown", with each reason.

This module never starts a judge. It does not compare flow shapes: that is
``flow_compare``.
"""
from __future__ import annotations

import hashlib
import codecs
import json
import math
import random
import re
import shutil
from fractions import Fraction
from pathlib import Path
from typing import Any, Optional

MIN_DECISIVE = 6
ALPHA = 0.05
SEAL_CHARS = 12
NO_OUTPUT_FILE = "NO_OUTPUT.txt"
NO_OUTPUT_TEXT = "This side produced no output.\n"


class BakeoffError(ValueError):
    """A refusal: the bake-off folder is not in a state that the step accepts."""


# --- Statistics ---------------------------------------------------------------


def sign_test(wins: int, decisive: int) -> float:
    """Exact two-sided sign test p for ``wins`` of ``decisive`` (null p = 1/2)."""
    if decisive < 0 or wins < 0 or wins > decisive:
        raise ValueError("need 0 <= wins <= decisive")
    if decisive == 0:
        return 1.0
    tail = min(wins, decisive - wins)
    mass = sum(math.comb(decisive, i) for i in range(tail + 1))
    p = Fraction(2 * mass, 2 ** decisive)
    return float(min(p, Fraction(1)))


# --- Leak scan ----------------------------------------------------------------


def _name_pattern(names: list[str]) -> "re.Pattern[str]":
    parts = sorted({re.escape(n) for n in names if n}, key=len, reverse=True)
    if not parts:
        return re.compile(r"(?!)")  # no arm name: nothing can leak
    return re.compile(r"(?<![A-Za-z0-9])(?:" + "|".join(parts) + r")(?![A-Za-z0-9])", re.IGNORECASE)


def names_arm(text: str, arms: list[str]) -> bool:
    """True when ``text`` holds an arm name as a whole token (case ignored)."""
    return bool(_name_pattern(arms).search(text or ""))


def _file_text(data: bytes) -> str:
    """Text of a file as a judge can read it: UTF-32 and UTF-16 by byte order mark, else UTF-8.

    NUL bytes are dropped, so UTF-16 text with no byte order mark also shows its letters.
    """
    for bom, codec in ((codecs.BOM_UTF32_LE, "utf-32"), (codecs.BOM_UTF32_BE, "utf-32"),
                       (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16")):
        if data.startswith(bom):
            return data.decode(codec, errors="replace").replace("\x00", "")
    return data.decode("utf-8-sig", errors="replace").replace("\x00", "")


def scan(folder: Path, arms: list[str]) -> list[dict]:
    """Find each arm name in the file names and text of one judge folder.

    Returns one entry for each hit: ``{"file", "line", "text"}``. Line 0 is a
    hit in the path itself.
    """
    pattern = _name_pattern(arms)
    folder = Path(folder)
    leaks: list[dict] = []
    for path in sorted(folder.rglob("*")):
        rel = path.relative_to(folder).as_posix()
        if pattern.search(rel):
            leaks.append({"file": str(path), "line": 0, "text": rel})
        # Only the judge's own verdict in the folder root is skipped.
        # A verdict.json inside A/ or B/ is arm output and gets the scan.
        if not path.is_file() or path == folder / "verdict.json":
            continue
        text = _file_text(path.read_bytes())
        # Lines end at "\n" only: splitlines() also breaks at form feed,
        # U+2028 and others, so its line numbers do not match an editor.
        for number, line in enumerate(text.split("\n"), start=1):
            if pattern.search(line):
                leaks.append({"file": str(path), "line": number, "text": line.strip()[:200]})
    return leaks


# --- pairs --------------------------------------------------------------------


def _arms(root: Path) -> list[str]:
    arms_dir = root / "arms"
    if not arms_dir.is_dir():
        raise BakeoffError(f"no arms folder: {arms_dir}")
    arms = sorted(p.name for p in arms_dir.iterdir() if p.is_dir() and not p.name.startswith("."))
    if len(arms) != 2:
        raise BakeoffError(f"need exactly two arms in {arms_dir}, found {len(arms)}: {arms}")
    return arms


def _has_output(path: Path) -> bool:
    return path.is_dir() and any(p.is_file() for p in path.rglob("*"))


def _put_side(source: Optional[Path], target: Path) -> None:
    if source is not None and _has_output(source):
        shutil.copytree(source, target)
    else:
        target.mkdir(parents=True)
        (target / NO_OUTPUT_FILE).write_text(NO_OUTPUT_TEXT, encoding="utf-8")


def _plant_bad(good: Path, target: Path) -> None:
    """Write a worse copy of ``good``: each text file keeps one fifth of its lines."""
    shutil.copytree(good, target)
    changed = False
    for path in sorted(p for p in target.rglob("*") if p.is_file()):
        raw = path.read_bytes()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            path.unlink()
            changed = True
            continue
        lines = text.splitlines(keepends=True)
        kept = "".join(lines[: len(lines) // 5])
        if kept != text:
            path.write_text(kept, encoding="utf-8")
            changed = True
    if not changed or not any(p.is_file() for p in target.rglob("*")):
        shutil.rmtree(target)
        _put_side(None, target)


def _ask_text(root: Path, brief: Optional[str], seal: str) -> str:
    parts = [
        "# Blind comparison",
        "",
        "Two outputs for one task are in the folders `A/` and `B/` next to this file.",
        "Read both. Decide which output does the task better.",
        "Say `tie` only when you cannot find a difference in quality.",
        "Do not read any file outside this folder.",
        "",
    ]
    if brief:
        brief_file = root / "briefs" / f"{brief}.md"
        if brief_file.is_file():
            parts += ["## Task", "", brief_file.read_text(encoding="utf-8").rstrip(), ""]
    rubric = root / "rubric.md"
    if rubric.is_file():
        parts += ["## Rubric", "", rubric.read_text(encoding="utf-8").rstrip(), ""]
    parts += [
        "## Answer",
        "",
        "Write `verdict.json` in this folder with exactly this shape:",
        "",
        "```json",
        '{"winner": "A", "why": "<one or two sentences>", "sealed": "%s"}' % seal[:SEAL_CHARS],
        "```",
        "",
        '`winner` is "A", "B" or "tie". `sealed` is the value above, unchanged.',
        "In `why`, refer to the outputs only as A and B.",
        "",
    ]
    return "\n".join(parts)


def _new_id(rng: random.Random, used: set) -> str:
    while True:
        folder_id = "j%08x" % rng.getrandbits(32)
        if folder_id not in used:
            used.add(folder_id)
            return folder_id


def seal_of(key_path: Path) -> str:
    return hashlib.sha256(Path(key_path).read_bytes()).hexdigest()


def make_pairs(root: Path, *, seed: Optional[int] = None, force: bool = False) -> dict:
    """Write the judge folders, ``key.json`` and ``seal.txt``. Returns a summary."""
    root = Path(root)
    arms = _arms(root)
    judge = root / "judge"
    key_path, seal_path = root / "key.json", root / "seal.txt"
    if judge.exists() or key_path.exists():
        if not force:
            raise BakeoffError(f"{judge} or {key_path} exists; use --force to write them again")
        shutil.rmtree(judge, ignore_errors=True)
        for stale in (key_path, seal_path, root / "report.json", root / "report.md"):
            if stale.exists():
                stale.unlink()
    briefs = sorted({p.name for arm in arms for p in (root / "arms" / arm).iterdir() if p.is_dir()})
    if not briefs:
        raise BakeoffError("no brief folders under the arms")
    rng = random.Random(seed) if seed is not None else random.SystemRandom()
    used: set = set()
    folders: dict[str, dict] = {}
    plan: list[tuple[str, Optional[Path], Optional[Path], Optional[str]]] = []
    failed: dict[str, list[str]] = {}
    for brief in briefs:
        sources = [root / "arms" / arm / brief for arm in arms]
        failed_arms = [arm for arm, src in zip(arms, sources) if not _has_output(src)]
        if failed_arms:
            failed[brief] = failed_arms
        for first in (0, 1):
            folder_id = _new_id(rng, used)
            a_index, b_index = first, 1 - first
            folders[folder_id] = {"kind": "pair", "brief": brief, "A": arms[a_index], "B": arms[b_index]}
            plan.append((folder_id, sources[a_index], sources[b_index], brief))

    # Controls: one identical pair, and a planted bad side in each position.
    full = [b for b in briefs if b not in failed]
    custom_good, custom_bad = root / "controls" / "good", root / "controls" / "bad"
    custom = _has_output(custom_good) and _has_output(custom_bad)
    if not full and not custom:
        raise BakeoffError("controls need one brief with output from both arms, or controls/good + controls/bad")
    base_brief = rng.choice(full) if full else None
    tie_source = root / "arms" / arms[0] / base_brief if base_brief else custom_good
    good_source = custom_good if custom else root / "arms" / arms[1] / base_brief
    tie_id = _new_id(rng, used)
    folders[tie_id] = {"kind": "control-tie", "brief": base_brief, "A": "control", "B": "control"}
    plan.append((tie_id, tie_source, tie_source, base_brief))
    bad_ids = []
    for good_side in ("A", "B"):
        folder_id = _new_id(rng, used)
        folders[folder_id] = {"kind": "control-bad", "brief": base_brief, "A": "control",
                              "B": "control", "good": good_side}
        bad_ids.append(folder_id)
        plan.append((folder_id, None, None, base_brief))

    key = {
        "version": 1,
        "arms": arms,
        "nonce": "%032x" % rng.getrandbits(128),
        "failed_runs": failed,
        "folders": dict(sorted(folders.items())),
    }
    key_bytes = (json.dumps(key, indent=2, sort_keys=True) + "\n").encode("utf-8")
    seal = hashlib.sha256(key_bytes).hexdigest()

    judge.mkdir(parents=True)
    for folder_id, a_src, b_src, brief in plan:
        target = judge / folder_id
        entry = folders[folder_id]
        if entry["kind"] == "control-bad":
            good_dir, bad_dir = target / entry["good"], target / ("B" if entry["good"] == "A" else "A")
            _put_side(good_source, good_dir)
            if custom:
                shutil.copytree(custom_bad, bad_dir)
            else:
                _plant_bad(good_dir, bad_dir)
        else:
            _put_side(a_src, target / "A")
            _put_side(b_src, target / "B")
        (target / "ask.md").write_text(_ask_text(root, brief, seal), encoding="utf-8")

    leaks = []
    for folder_id in sorted(folders):
        leaks += scan(judge / folder_id, arms)
    if leaks:
        shutil.rmtree(judge)
        raise BakeoffError("leak scan refused the judge folders:\n" + "\n".join(
            f"  {leak['file']}:{leak['line']}: {leak['text']}" for leak in leaks))

    key_path.write_bytes(key_bytes)
    seal_path.write_text(seal + "\n", encoding="utf-8")
    return {
        "seal": seal,
        "sealed": seal[:SEAL_CHARS],
        "arms": arms,
        "briefs": len(briefs),
        "pair_folders": 2 * len(briefs),
        "control_folders": 1 + len(bad_ids),
        "failed_runs": failed,
        "judge_dir": str(judge),
        "key": str(key_path),
    }


# --- score --------------------------------------------------------------------


def _read_verdict(path: Path, arms: list[str], sealed: str) -> tuple[str, Optional[str], str]:
    """Returns ``(state, winner, note)``. State is ok, missing or void."""
    if not path.is_file():
        return "missing", None, "no verdict.json"
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        return "void", None, f"unreadable verdict.json ({exc.__class__.__name__})"
    if not isinstance(body, dict):
        return "void", None, "verdict.json is not an object"
    winner = body.get("winner")
    if winner not in ("A", "B", "tie"):
        return "void", None, f"winner is {winner!r}, not A, B or tie"
    if str(body.get("sealed") or "") != sealed:
        return "void", None, "sealed value does not match the key"
    if names_arm(str(body.get("why") or ""), arms):
        return "void", None, "why names an arm"
    return "ok", winner, ""


def score(root: Path, *, seal: Optional[str] = None, subject: Optional[str] = None) -> dict:
    """Score the verdicts. Raises BakeoffError when the key is not the sealed key."""
    root = Path(root)
    key_path, seal_path = root / "key.json", root / "seal.txt"
    if not key_path.is_file():
        raise BakeoffError(f"no key: {key_path}")
    expected = (seal or (seal_path.read_text(encoding="utf-8").strip() if seal_path.is_file() else "")).lower()
    if not expected:
        raise BakeoffError(f"no seal: give --seal or keep {seal_path}")
    actual = seal_of(key_path)
    if actual != expected:
        raise BakeoffError(f"key hash changed: sealed {expected}, key.json is now {actual}")
    key = json.loads(key_path.read_text(encoding="utf-8"))
    arms = list(key["arms"])
    subject = subject or arms[0]
    if subject not in arms:
        raise BakeoffError(f"subject {subject!r} is not an arm: {arms}")
    other = arms[1] if subject == arms[0] else arms[0]
    sealed = actual[:SEAL_CHARS]

    reasons: list[str] = []
    verdicts: dict[str, dict] = {}
    for folder_id, entry in key["folders"].items():
        state, winner, note = _read_verdict(root / "judge" / folder_id / "verdict.json", arms, sealed)
        picked = None
        if state == "ok" and winner != "tie":
            picked = entry[winner]
        verdicts[folder_id] = {"state": state, "winner": winner, "picked": picked, "note": note}
        if state == "missing":
            reasons.append(f"verdict missing in judge/{folder_id}")
        elif state == "void":
            reasons.append(f"verdict void in judge/{folder_id}: {note}")

    controls = []
    for folder_id, entry in sorted(key["folders"].items()):
        if not entry["kind"].startswith("control"):
            continue
        v = verdicts[folder_id]
        want = "tie" if entry["kind"] == "control-tie" else entry["good"]
        passed = v["state"] == "ok" and v["winner"] == want
        controls.append({"folder": folder_id, "kind": entry["kind"], "want": want,
                         "got": v["winner"], "state": v["state"], "passed": passed})
        if not passed:
            reasons.append(f"control failed in judge/{folder_id}: want {want}, got {v['winner'] or v['state']}")

    by_brief: dict[str, list[str]] = {}
    for folder_id, entry in key["folders"].items():
        if entry["kind"] == "pair":
            by_brief.setdefault(entry["brief"], []).append(folder_id)
    pairs = []
    counts = {"wins": 0, "losses": 0, "ties": 0, "flips": 0, "splits": 0, "void": 0, "missing": 0}
    for brief in sorted(by_brief):
        both = [verdicts[f] for f in sorted(by_brief[brief])]
        states = {v["state"] for v in both}
        if "missing" in states:
            outcome = "missing"
        elif "void" in states:
            outcome = "void"
        else:
            picks = [v["picked"] for v in both]
            if picks[0] is None and picks[1] is None:
                outcome = "tie"
            elif picks[0] is None or picks[1] is None:
                outcome = "split"
            elif picks[0] != picks[1]:
                outcome = "flip"
            else:
                outcome = "win" if picks[0] == subject else "loss"
        counts[{"win": "wins", "loss": "losses", "tie": "ties", "flip": "flips",
                "split": "splits", "void": "void", "missing": "missing"}[outcome]] += 1
        pairs.append({"brief": brief, "outcome": outcome, "folders": sorted(by_brief[brief]),
                      "failed_runs": key.get("failed_runs", {}).get(brief, [])})

    decisive = counts["wins"] + counts["losses"]
    p = sign_test(counts["wins"], decisive)
    withheld = any(not c["passed"] for c in controls) or any(v["state"] == "missing" for v in verdicts.values())
    if withheld:
        reasons.insert(0, "result withheld: a control failed or a verdict is missing")
    if decisive < MIN_DECISIVE:
        reasons.append(f"only {decisive} decisive pairs; the rule needs at least {MIN_DECISIVE}")
    if p >= ALPHA:
        reasons.append(f"sign test p = {p:.4g}; the rule needs p < {ALPHA}")
    if counts["wins"] == counts["losses"] and decisive >= MIN_DECISIVE:
        reasons.append("wins and losses are equal")
    word = "not shown"
    if not reasons:
        word = "ahead" if counts["wins"] > counts["losses"] else "behind"
    return {
        "subject": subject,
        "baseline": other,
        "word": word,
        "statement": f"{subject} is {word} of {other}" if word != "not shown" else
                     f"{subject} against {other}: not shown",
        "reasons": reasons,
        "briefs": len(pairs),
        "decisive": decisive,
        **counts,
        "failed_runs": key.get("failed_runs", {}),
        "p_two_sided": p,
        "rule": {"min_decisive": MIN_DECISIVE, "alpha": ALPHA, "test": "exact two-sided sign test",
                 "decisive": "both orders pick the same arm"},
        "seal": actual,
        "controls": controls,
        "pairs": pairs,
    }


def _cell(text: str) -> str:
    """*text* as one Markdown table cell: a pipe or a line break in a folder name does not add a cell."""
    text = str(text).replace("\\", "\\\\").replace("|", "\\|")
    return " ".join(text.splitlines())


def report_markdown(report: dict) -> str:
    lines = [
        f"# Bake-off: {report['subject']} against {report['baseline']}",
        "",
        f"**Word: {report['word']}.** {report['statement']}.",
        "",
        f"- Briefs: {report['briefs']} (failed runs, ties and flips stay in the count)",
        f"- Decisive pairs: {report['decisive']} "
        f"({report['wins']} for {report['subject']}, {report['losses']} for {report['baseline']})",
        f"- Ties: {report['ties']}, flips: {report['flips']}, splits: {report['splits']}, "
        f"void: {report['void']}, missing: {report['missing']}",
        f"- Briefs with a failed run: {len(report['failed_runs'])}",
        f"- Exact two-sided sign test: p = {report['p_two_sided']:.4g}",
        f"- Controls passed: {sum(c['passed'] for c in report['controls'])} of {len(report['controls'])}",
        f"- Seal: `{report['seal']}`",
        "",
        f"Rule: the word is ahead or behind only with at least {report['rule']['min_decisive']} "
        f"decisive pairs and p < {report['rule']['alpha']}, all controls passed and no verdict missing or void.",
        "",
    ]
    if report["reasons"]:
        lines += ["## Why not shown", ""] + [f"- {r}" for r in report["reasons"]] + [""]
    lines += ["## Pairs", "", "| Brief | Outcome | Failed runs |", "| --- | --- | --- |"]
    for pair in report["pairs"]:
        failed = ", ".join(pair["failed_runs"]) or "-"
        lines.append(f"| {_cell(pair['brief'])} | {_cell(pair['outcome'])} | {_cell(failed)} |")
    return "\n".join(lines) + "\n"


def write_report(root: Path, report: dict) -> None:
    root = Path(root)
    (root / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    (root / "report.md").write_text(report_markdown(report), encoding="utf-8")


# --- CLI ----------------------------------------------------------------------


def add_parser(subcommands: Any) -> None:
    bake = subcommands.add_parser(
        "bakeoff",
        help="Blind A/B bake-off of two arms: write judge folders, then score the verdicts.",
    )
    actions = bake.add_subparsers(dest="bakeoff_action", required=True)
    pairs = actions.add_parser("pairs", help="Write blind judge folders, key.json and seal.txt.")
    pairs.add_argument("dir")
    pairs.add_argument("--seed", type=int, help="Fixed random seed (tests and demos only).")
    pairs.add_argument("--force", action="store_true", help="Write the judge folders and key again.")
    scan_cmd = actions.add_parser("scan", help="Run the leak scan on the judge folders again.")
    scan_cmd.add_argument("dir")
    sc = actions.add_parser("score", help="Score verdict.json files; exit 2 when the word is not shown.")
    sc.add_argument("dir")
    sc.add_argument("--seal", help="The SHA-256 that pairs printed (default: seal.txt).")
    sc.add_argument("--subject", help="The arm that the word is about (default: the first arm).")


def run_command(args: Any) -> int:
    import sys

    root = Path(args.dir)
    try:
        if args.bakeoff_action == "pairs":
            summary = make_pairs(root, seed=args.seed, force=args.force)
            print(f"seal: {summary['seal']}", file=sys.stderr)
            print(json.dumps(summary, indent=2))
            return 0
        if args.bakeoff_action == "scan":
            arms = _arms(root)
            leaks = []
            for folder in sorted(p for p in (root / "judge").iterdir() if p.is_dir()):
                leaks += scan(folder, arms)
            for leak in leaks:
                print(f"{leak['file']}:{leak['line']}: {leak['text']}", file=sys.stderr)
            print(json.dumps({"leaks": len(leaks)}))
            return 2 if leaks else 0
        report = score(root, seal=args.seal, subject=args.subject)
    except (BakeoffError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    write_report(root, report)
    print(report_markdown(report))
    return 0 if report["word"] in ("ahead", "behind") else 2
