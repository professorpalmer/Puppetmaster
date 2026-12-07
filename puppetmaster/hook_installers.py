"""Install deterministic auto-invocation hooks into Cursor and Claude Code.

Where :mod:`puppetmaster.rules` writes *soft* prompt text (which the model may
ignore), this writes *hard* hooks: lifecycle commands the host runs
deterministically. Each hook shells back into
``<python> -m puppetmaster invocation-gate`` (see :mod:`puppetmaster.hook_runner`),
which reads the host payload on stdin and prints a host-specific verdict.

Targets:

* ``.cursor/hooks.json`` — Cursor hooks. We register ``beforeSubmitPrompt``
  (inject a delegate directive) plus ``beforeShellExecution`` /
  ``beforeReadFile`` (deny-redirect genuinely recursive shell searches + Task
  fan-out; read-only inspection passes through).
* ``.claude/settings.json`` — Claude Code hooks: ``UserPromptSubmit`` (inject)
  and ``PreToolUse`` matched on ``Grep|Glob|Task`` (deny-redirect).

Every target also gets the pilot claim hook (``<python> -m
puppetmaster.claim_hook``, see :mod:`puppetmaster.claim_hook`) after each file
edit. While a flow walks, it claims the file that the pilot wrote, so the
write_scope gate does not charge that file to a worker.

Each target has two **scopes**, differing only in the base directory the same
subpath hangs off:

* ``project`` (default) — ``<cwd>/.cursor/hooks.json`` and
  ``<cwd>/.claude/settings.json``. Covers this repo only; can be checked in.
* ``global`` — ``~/.cursor/hooks.json`` and ``~/.claude/settings.json``. Covers
  every repo the user opens, so they don't re-run setup per project. Our hook
  command names an absolute interpreter and starts the module through
  :func:`puppetmaster.child_python.host_module_args`, which removes the cwd
  from ``sys.path``. So it resolves identically regardless of the host's cwd.

Both writers are **idempotent and non-destructive**: they merge our entries in,
identified by the ``puppetmaster invocation-gate`` command string, and leave any
user-authored hooks untouched. Re-running replaces only our entries. The user
disables them by deleting our entries (or setting
``PUPPETMASTER_AUTO_INVOKE_DISABLED=1`` to neuter them at runtime).
"""
from __future__ import annotations

import json
import os
import re
import shlex
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Mapping, Optional, Sequence

from puppetmaster.child_python import host_module_args, is_legacy_host_args

_GATE_MARKER = "puppetmaster invocation-gate"
# A path of only these characters needs no quotes in a POSIX shell, cmd.exe or PowerShell.
_SHELL_PLAIN = re.compile(r"[A-Za-z0-9_@%+:,./~-]+\Z")
_QUOTED_WORD = re.compile(r'"((?:[^"\\]|\\.)*)"')
_CLAIM_MARKER = "puppetmaster.claim_hook"
_OWNED_MARKERS = (_GATE_MARKER, _CLAIM_MARKER)

VALID_HOOK_TARGETS = {"cursor", "claude", "codex"}
VALID_HOOK_SCOPES = {"project", "global"}


@dataclass
class HookOutcome:
    target: str
    path: str
    status: str  # installed | unchanged | would_install | skipped | error
    reason: str = ""


@dataclass
class HooksInstallResult:
    outcomes: list[HookOutcome] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)

    @property
    def overall_status(self) -> str:
        statuses = [o.status for o in self.outcomes]
        if any(s == "error" for s in statuses):
            return "error"
        if statuses and all(s == "unchanged" for s in statuses):
            return "unchanged"
        if any(s == "would_install" for s in statuses):
            return "would_install"
        if any(s == "would_remove" for s in statuses):
            return "would_remove"
        if any(s == "removed" for s in statuses):
            return "removed"
        if statuses and all(s == "skipped" for s in statuses):
            return "skipped"
        return "installed"


def _shell_safe_executable(exe: str) -> str:
    """Make a Python path safe to embed in a hook command string.

    Hosts execute hook commands through a POSIX-style shell — on Windows
    that's Git Bash, where unquoted backslashes are escape characters, so
    ``C:\\Users\\me\\python.exe`` arrives as ``C:Usersmepython.exe`` (field
    report: Claude Code on Windows). Forward slashes are valid Windows path
    separators everywhere this command runs. Double quotes protect a space
    (``Program Files``-style paths) and each other character that a shell
    reads (``&``, ``(``, ``;``, a tab). The three characters that a POSIX
    shell reads inside double quotes get a backslash. A ``=`` gets quotes: a
    shell reads a first word ``NAME=value`` as an assignment. A path with no
    such character stays bare, and a shell expands a ``~`` at its start.
    """
    safe = exe.replace("\\", "/")
    if _SHELL_PLAIN.match(safe):
        return safe
    return '"' + re.sub(r'(["$`])', r"\\\1", safe) + '"'


def _host_command(python: Optional[str], module: str, *args: str) -> str:
    """Shell string that starts ``module`` without the host cwd on the path."""
    flag, code, *rest = host_module_args(module, *args)
    exe = _shell_safe_executable(python or sys.executable or "python3")
    return " ".join([exe, flag, f'"{code}"', *rest])


def _gate_command(host: str, event: str, python: Optional[str] = None) -> str:
    return _host_command(python, "puppetmaster", "invocation-gate", "--host", host, "--event", event)


def _claim_command(python: Optional[str] = None) -> str:
    return _host_command(python, _CLAIM_MARKER)


def is_legacy_hook_command(command: str) -> bool:
    """True for an owned hook command in the ``python -m`` form of releases up to 1.53.1."""
    try:
        parts = shlex.split(command, posix=True)
    except ValueError:
        return False
    return is_legacy_host_args(parts[1:])


def owned_legacy_hook_files(root: Path, home: Optional[Path] = None) -> list[str]:
    """Labels of the hook files that hold an owned command in the old ``-m`` form."""
    home_dir = home if home is not None else Path.home()
    files: Sequence[tuple[str, Path]] = (
        (".cursor/hooks.json", root / ".cursor" / "hooks.json"),
        (".claude/settings.json", root / ".claude" / "settings.json"),
        ("~/.cursor/hooks.json", home_dir / ".cursor" / "hooks.json"),
        ("~/.claude/settings.json", home_dir / ".claude" / "settings.json"),
        (str(codex_hooks_path(home)), codex_hooks_path(home)),
    )
    return [
        label
        for label, path in files
        if any(is_legacy_hook_command(c) for c in _collect_owned_commands(_read_json(path).get("hooks")))
    ]


def _owned_command(node: object) -> bool:
    command = node.get("command") if isinstance(node, dict) else None
    return isinstance(command, str) and any(marker in command for marker in _OWNED_MARKERS)


def _entry_list(value: object) -> list:
    """The hook entries of one event. A value that is not a list is one entry."""
    return value if isinstance(value, list) else [] if value is None else [value]


def _user_entries(entries: object) -> list:
    """The hook entries of one event without the commands that we wrote.

    An entry is a command (Cursor, Hermes) or a group with a ``hooks`` list of
    commands (Claude Code, Codex). A group keeps the commands of the user.
    """
    kept = []
    for entry in _entry_list(entries):
        if _owned_command(entry):
            continue
        inner = entry.get("hooks") if isinstance(entry, dict) else None
        if isinstance(inner, list) and any(_owned_command(hook) for hook in inner):
            inner = [hook for hook in inner if not _owned_command(hook)]
            if not inner and "command" not in entry:
                continue
            entry = {**entry, "hooks": inner}
        kept.append(entry)
    return kept


def _collect_owned_commands(node: object) -> list[str]:
    found: list[str] = []
    if isinstance(node, dict):
        command = node.get("command")
        if isinstance(command, str) and any(marker in command for marker in _OWNED_MARKERS):
            found.append(command)
        for value in node.values():
            found.extend(_collect_owned_commands(value))
    elif isinstance(node, list):
        for item in node:
            found.extend(_collect_owned_commands(item))
    return found


def executable_from_hook_command(command: str) -> Optional[str]:
    """Leading interpreter from a gate command we wrote."""
    quoted = _QUOTED_WORD.match(command.lstrip())
    if quoted:
        # shlex keeps the backslash before $ and `, a shell does not.
        return re.sub(r'\\(["$`\\])', r"\1", quoted.group(1)) or None
    try:
        parts = shlex.split(command, posix=True)
    except ValueError:
        return None
    if not parts:
        return None
    exe = str(parts[0]).strip()
    return exe or None


def owned_hook_interpreters(
    root: Path,
    home: Optional[Path] = None,
) -> list[tuple[str, str]]:
    """``(file_label, interpreter)`` for Puppetmaster-owned host hooks.

    Reads the Cursor and Claude files ``install-hooks`` writes. Missing or
    unreadable files contribute nothing. Duplicate commands in one file
    collapse to one interpreter row.
    """
    home_dir = home if home is not None else Path.home()
    files: Sequence[tuple[str, Path]] = (
        (".cursor/hooks.json", root / ".cursor" / "hooks.json"),
        (".claude/settings.json", root / ".claude" / "settings.json"),
        ("~/.cursor/hooks.json", home_dir / ".cursor" / "hooks.json"),
        ("~/.claude/settings.json", home_dir / ".claude" / "settings.json"),
    )
    rows: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for label, path in files:
        data = _read_json(path)
        for command in _collect_owned_commands(data.get("hooks")):
            exe = executable_from_hook_command(command)
            if not exe:
                continue
            key = (label, exe)
            if key in seen:
                continue
            seen.add(key)
            rows.append(key)
    return rows


def render_cursor_hooks(python: Optional[str] = None) -> dict:
    """The Cursor hook entries Puppetmaster owns."""
    return {
        "beforeSubmitPrompt": [{"command": _gate_command("cursor", "user-prompt", python)}],
        "beforeShellExecution": [{"command": _gate_command("cursor", "pre-tool", python)}],
        "beforeReadFile": [{"command": _gate_command("cursor", "pre-tool", python)}],
        "afterFileEdit": [{"command": _claim_command(python)}],
    }


def render_claude_hooks(python: Optional[str] = None) -> dict:
    """The Claude Code hook entries Puppetmaster owns."""
    return {
        "UserPromptSubmit": [
            {"hooks": [{"type": "command", "command": _gate_command("claude", "user-prompt", python)}]}
        ],
        "PreToolUse": [
            {
                "matcher": "Grep|Glob|Task",
                "hooks": [{"type": "command", "command": _gate_command("claude", "pre-tool", python)}],
            }
        ],
        "PostToolUse": [
            {
                "matcher": "TodoWrite",
                "hooks": [{"type": "command", "command": _gate_command("claude", "post-tool", python)}],
            },
            {
                "matcher": "Write|Edit|MultiEdit|NotebookEdit",
                "hooks": [{"type": "command", "command": _claim_command(python)}],
            },
        ],
    }


def render_codex_hooks(python: Optional[str] = None) -> dict:
    """The Codex hook entries Puppetmaster owns ($CODEX_HOME/hooks.json)."""
    return {
        "UserPromptSubmit": [
            {"hooks": [{"type": "command", "command": _gate_command("codex", "user-prompt", python)}]}
        ],
        "PostToolUse": [
            {
                "matcher": "update_plan",
                "hooks": [{"type": "command", "command": _gate_command("codex", "post-tool", python)}],
            },
            {
                "matcher": "apply_patch",
                "hooks": [{"type": "command", "command": _claim_command(python)}],
            },
        ],
    }


def codex_hooks_path(home: Optional[Path] = None) -> Path:
    explicit = os.environ.get("CODEX_HOME")
    if explicit and home is None:
        return Path(explicit).expanduser() / "hooks.json"
    return (home or Path.home()) / ".codex" / "hooks.json"


def merge_hook_maps(existing: dict, ours: dict) -> tuple[dict, bool]:
    """Merge our per-event hook lists into ``existing['hooks']`` idempotently.

    Returns ``(merged, changed)``. For each event we drop any prior
    Puppetmaster entries, keep the user's, and append ours. ``changed`` is False
    when the result is byte-identical to the input (so callers can report
    ``unchanged``).
    """
    merged = dict(existing) if isinstance(existing, dict) else {}
    hooks = dict(merged.get("hooks") or {})
    for event, our_entries in ours.items():
        hooks[event] = _user_entries(hooks.get(event)) + list(our_entries)
    merged["hooks"] = hooks
    changed = json.dumps(existing or {}, sort_keys=True) != json.dumps(merged, sort_keys=True)
    return merged, changed


def strip_hook_maps(existing: dict) -> tuple[dict, bool]:
    """Remove Puppetmaster hook entries from ``existing['hooks']``.

    Returns ``(stripped, changed)``. User-authored hooks are preserved, and so
    is an event that holds no entry of ours (an empty list, a value of the user
    that is not a list).
    """
    merged = dict(existing) if isinstance(existing, dict) else {}
    hooks = dict(merged["hooks"]) if isinstance(merged.get("hooks"), dict) else {}
    changed = False
    for event, entries in list(hooks.items()):
        prior = _user_entries(entries)
        if prior == _entry_list(entries):
            continue
        changed = True
        if prior:
            hooks[event] = prior
        else:
            del hooks[event]
    if not changed:
        return merged, False
    if hooks:
        merged["hooks"] = hooks
    else:
        del merged["hooks"]
    return merged, True


def _hooks_file_is_empty(data: dict) -> bool:
    """True when a hooks/settings file has no meaningful content left."""
    if not data:
        return True
    hooks = data.get("hooks") or {}
    if hooks:
        return False
    other_keys = set(data.keys()) - {"version", "hooks"}
    return len(other_keys) == 0


def _read_json(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError, ValueError):
        return {}


def _load_hook_file(path: Path) -> dict:
    """The JSON object in a hook file that an installer writes again.

    A missing file is an empty object. A file that holds other text, or hooks
    in another form, raises ``ValueError``: a write would lose the content of
    the user.
    """
    if not path.is_file():
        return {}
    try:
        text = path.read_text(encoding="utf-8-sig")
        data = json.loads(text) if text.strip(" \t\r\n") else {}
    except (OSError, ValueError) as exc:
        raise ValueError(f"it is not valid JSON ({exc})") from exc
    if not isinstance(data, dict):
        raise ValueError("it does not hold a JSON object")
    hooks = data.get("hooks")
    if hooks is not None and not (
        isinstance(hooks, dict) and all(value is None or isinstance(value, list) for value in hooks.values())
    ):
        raise ValueError("its hooks are not an object of lists")
    return data


def _write_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(path)


def _scoped_label(scope: str, relpath: str) -> str:
    """Human label for a hook file, e.g. ``~/.cursor/hooks.json`` (global)."""
    return f"~/{relpath}" if scope == "global" else relpath


def _install_cursor(base_dir: Path, *, scope: str, dry_run: bool, force: bool, python: Optional[str]) -> HookOutcome:
    path = base_dir / ".cursor" / "hooks.json"
    label = _scoped_label(scope, ".cursor/hooks.json")
    try:
        existing = _load_hook_file(path)
    except ValueError as exc:
        return HookOutcome("cursor", str(path), "error", f"{label} is not changed: {exc}")
    if "version" not in existing:
        existing = {"version": 1, **existing}
    merged, changed = merge_hook_maps(existing, render_cursor_hooks(python))
    if not changed and not force:
        return HookOutcome("cursor", str(path), "unchanged", f"{label} already current")
    if dry_run:
        return HookOutcome("cursor", str(path), "would_install", f"would register Cursor {scope} beforeSubmitPrompt + deny-redirect hooks")
    _write_atomic(path, json.dumps(merged, indent=2) + "\n")
    return HookOutcome("cursor", str(path), "installed", f"wrote Cursor {scope} prompt-inject + native-tool deny-redirect hooks")


def _install_claude(base_dir: Path, *, scope: str, dry_run: bool, force: bool, python: Optional[str]) -> HookOutcome:
    path = base_dir / ".claude" / "settings.json"
    label = _scoped_label(scope, ".claude/settings.json")
    try:
        existing = _load_hook_file(path)
    except ValueError as exc:
        return HookOutcome("claude", str(path), "error", f"{label} is not changed: {exc}")
    merged, changed = merge_hook_maps(existing, render_claude_hooks(python))
    if not changed and not force:
        return HookOutcome("claude", str(path), "unchanged", f"{label} already current")
    if dry_run:
        return HookOutcome("claude", str(path), "would_install", f"would register Claude {scope} UserPromptSubmit + PreToolUse deny-redirect hooks")
    _write_atomic(path, json.dumps(merged, indent=2) + "\n")
    return HookOutcome("claude", str(path), "installed", f"wrote Claude {scope} UserPromptSubmit + PreToolUse(Grep|Glob|Task) + PostToolUse(TodoWrite, file edits) hooks")


def _install_codex(home: Optional[Path], *, scope: str, dry_run: bool, force: bool,
                   python: Optional[str]) -> HookOutcome:
    if scope != "global":
        return HookOutcome("codex", "", "skipped", "Codex reads hooks from $CODEX_HOME only; use --global")
    path = codex_hooks_path(home)
    try:
        existing = _load_hook_file(path)
    except ValueError as exc:
        return HookOutcome("codex", str(path), "error", f"{path} is not changed: {exc}")
    merged, changed = merge_hook_maps(existing, render_codex_hooks(python))
    if not changed and not force:
        return HookOutcome("codex", str(path), "unchanged", f"{path} already current")
    if dry_run:
        return HookOutcome("codex", str(path), "would_install", "would register Codex UserPromptSubmit + PostToolUse(update_plan, apply_patch) hooks")
    _write_atomic(path, json.dumps(merged, indent=2) + "\n")
    return HookOutcome("codex", str(path), "installed", "wrote Codex UserPromptSubmit + PostToolUse(update_plan, apply_patch) hooks; Codex runs a new hook only after you review it once")


_HOOK_TARGET_ADAPTERS = {"cursor": "cursor", "claude": "claude-code", "codex": "codex"}


# ---------------------------------------------------------------------------
# Hermes hooks (YAML config.yaml, not a JSON sidecar)
# ---------------------------------------------------------------------------
#
# Hermes drives auto-invocation through its native shell-hook system
# (agent/shell_hooks.py): a ``hooks:`` block in ``~/.hermes/config.yaml`` maps
# each event to a list of ``{command: ...}`` entries. Hermes runs the command,
# pipes the hook payload as JSON on stdin, and reads the command's stdout:
#
#   * ``pre_llm_call``  → honors ``{"context": "<str>"}`` (injected into the
#                         user message; the per-turn delegate directive).
#   * ``pre_tool_call`` → honors ``{"action": "block", "message": ...}`` (the
#                         broad-native-search deny-redirect).
#
# Both events shell into the same ``python -m puppetmaster invocation-gate
# --host hermes`` brain the Cursor/Claude hooks use, so there is exactly one
# policy across every host. We register both entries, identified (for
# idempotent re-install / clean uninstall) by the gate-command marker.

#: Hermes events we own and the canonical gate event each maps to.
_HERMES_HOOK_EVENTS = {
    "pre_llm_call": "user-prompt",
    "pre_tool_call": "pre-tool",
}


def render_hermes_hooks(python: Optional[str] = None) -> dict:
    """The Hermes ``hooks:`` entries Puppetmaster owns, keyed by event."""
    return {
        event: [{"command": _gate_command("hermes", gate_event, python)}]
        for event, gate_event in _HERMES_HOOK_EVENTS.items()
    }


def merge_hermes_hooks(existing_hooks: object, ours: dict) -> tuple[dict, bool]:
    """Merge our Hermes hook entries into an existing ``hooks:`` mapping.

    Returns ``(merged, changed)``. For each event we drop any prior Puppetmaster
    entries (matched by the gate-command marker), keep the user's, and append
    ours. ``changed`` is False when the result is byte-identical to the input so
    callers can report ``unchanged``. ``existing_hooks`` may be ``{}`` (Hermes'
    default), ``None``, or a populated mapping.
    """
    merged = dict(existing_hooks) if isinstance(existing_hooks, dict) else {}
    for event, our_entries in ours.items():
        merged[event] = _user_entries(merged.get(event)) + list(our_entries)
    changed = json.dumps(existing_hooks if isinstance(existing_hooks, dict) else {}, sort_keys=True) != json.dumps(merged, sort_keys=True)
    return merged, changed


def strip_hermes_hooks(existing_hooks: object) -> tuple[dict, bool]:
    """Remove Puppetmaster entries from a Hermes ``hooks:`` mapping.

    Returns ``(stripped, changed)``. User-authored hook entries are preserved;
    an event whose only entries were ours is dropped entirely.
    """
    merged = dict(existing_hooks) if isinstance(existing_hooks, dict) else {}
    changed = False
    for event, entries in list(merged.items()):
        prior = _user_entries(entries)
        if prior == _entry_list(entries):
            continue
        changed = True
        if prior:
            merged[event] = prior
        else:
            del merged[event]
    return merged, changed


def install_hermes_hooks(
    *,
    target_path: Optional[Path] = None,
    dry_run: bool = False,
    force: bool = False,
    python: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> HookOutcome:
    """Register Puppetmaster auto-invocation hooks in Hermes' ``config.yaml``.

    Edits only the ``hooks:`` block; every other server/section is preserved
    verbatim. Idempotent and non-destructive. Requires PyYAML (ships with the
    ``puppetmaster-ai[hermes]`` extra and with Hermes itself).
    """
    from puppetmaster.installers import hermes_config_path

    target = target_path or hermes_config_path(env)
    label = str(target)
    try:
        import yaml  # type: ignore
    except Exception:
        return HookOutcome(
            "hermes", label, "error",
            "PyYAML is required to edit Hermes' config.yaml but is not "
            "importable. Install it (pip install pyyaml) and re-run.",
        )

    if target.exists():
        try:
            loaded = yaml.safe_load(target.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            return HookOutcome("hermes", label, "error", f"{target} is not valid YAML: {exc!r}")
        config = loaded if isinstance(loaded, dict) else {}
        if loaded is not None and not isinstance(loaded, dict):
            return HookOutcome("hermes", label, "error", f"top-level of {target} is not a mapping; cannot merge")
    else:
        config = {}

    existing_hooks = config.get("hooks")
    if existing_hooks is not None and not isinstance(existing_hooks, dict):
        return HookOutcome("hermes", label, "error", f"'hooks' in {target} is not a mapping; cannot merge")

    merged_hooks, changed = merge_hermes_hooks(existing_hooks, render_hermes_hooks(python))
    if not changed and not force:
        return HookOutcome("hermes", label, "unchanged", f"{label} already current")
    if dry_run:
        return HookOutcome("hermes", label, "would_install", f"would register Hermes pre_llm_call + pre_tool_call hooks in {label}")

    config["hooks"] = merged_hooks
    target.parent.mkdir(parents=True, exist_ok=True)
    rendered = yaml.safe_dump(config, sort_keys=False, allow_unicode=True, default_flow_style=False, width=4096)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(rendered, encoding="utf-8")
    tmp.replace(target)
    return HookOutcome(
        "hermes", label, "installed",
        f"wrote Hermes pre_llm_call (prompt-inject) + pre_tool_call (deny-redirect) hooks to {label}",
    )


def uninstall_hermes_hooks(
    *,
    target_path: Optional[Path] = None,
    dry_run: bool = False,
    env: Optional[Mapping[str, str]] = None,
) -> HookOutcome:
    """Remove Puppetmaster auto-invocation hooks from Hermes' ``config.yaml``."""
    from puppetmaster.installers import hermes_config_path

    target = target_path or hermes_config_path(env)
    label = str(target)
    if not target.is_file():
        return HookOutcome("hermes", label, "unchanged", f"no {label}")
    try:
        import yaml  # type: ignore
    except Exception:
        return HookOutcome("hermes", label, "error", "PyYAML required to edit Hermes config.yaml; not importable")
    try:
        loaded = yaml.safe_load(target.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        return HookOutcome("hermes", label, "error", f"{target} is not valid YAML: {exc!r}")
    config = loaded if isinstance(loaded, dict) else {}
    existing_hooks = config.get("hooks")
    if not isinstance(existing_hooks, dict):
        return HookOutcome("hermes", label, "unchanged", f"{label} has no Puppetmaster hooks")

    stripped, changed = strip_hermes_hooks(existing_hooks)
    if not changed:
        return HookOutcome("hermes", label, "unchanged", f"{label} has no Puppetmaster hooks")
    if dry_run:
        return HookOutcome("hermes", label, "would_remove", f"would remove Puppetmaster hooks from {label}")

    # Preserve Hermes' default empty ``hooks: {}`` so the key shape is unchanged.
    config["hooks"] = stripped
    rendered = yaml.safe_dump(config, sort_keys=False, allow_unicode=True, default_flow_style=False, width=4096)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(rendered, encoding="utf-8")
    tmp.replace(target)
    return HookOutcome("hermes", label, "removed", f"removed Puppetmaster hooks from {label}")


def _uninstall_codex(home: Optional[Path], *, scope: str, dry_run: bool) -> HookOutcome:
    if scope != "global":
        return HookOutcome("codex", "", "unchanged", "Codex hooks are global only")
    path = codex_hooks_path(home)
    if not path.is_file():
        return HookOutcome("codex", str(path), "unchanged", f"no {path}")
    stripped, changed = strip_hook_maps(_read_json(path))
    if not changed:
        return HookOutcome("codex", str(path), "unchanged", f"{path} has no Puppetmaster hooks")
    if dry_run:
        return HookOutcome("codex", str(path), "would_remove", f"would remove Puppetmaster hooks from {path}")
    _write_atomic(path, json.dumps(stripped, indent=2) + "\n")
    return HookOutcome("codex", str(path), "removed", f"removed Puppetmaster hooks from {path}")


def install_hooks(
    *,
    cwd: Optional[Path] = None,
    targets: Optional[Iterable[str]] = None,
    dry_run: bool = False,
    force: bool = False,
    python: Optional[str] = None,
    scope: str = "project",
    home: Optional[Path] = None,
    enabled_adapters: Optional[set[str]] = None,
) -> HooksInstallResult:
    """Install Puppetmaster auto-invocation hooks for ``targets``.

    ``scope`` selects where the hooks land:

    * ``"project"`` (default) — workspace-local under ``cwd``; covers this repo
      only and can be checked in.
    * ``"global"`` — user-level under ``home`` (``~`` by default); covers every
      repo the user opens without re-running setup per project.

    Only the base directory differs between scopes — the ``.cursor`` / ``.claude``
    subpaths are identical. Defaults to both Cursor and Claude Code; pass
    ``targets`` to restrict. ``home`` is an injectable override of ``~`` for tests.

    ``enabled_adapters`` (when provided) filters the *default* target set to the
    platforms the user actually routes to — e.g. a Cursor-only user shouldn't get
    a ``.claude/settings.json`` hook written. ``None`` (the default) means "don't
    filter", preserving standalone ``install-hooks`` behavior. Ignored when
    ``targets`` is given (explicit intent always wins).
    """
    result = HooksInstallResult()
    if scope not in VALID_HOOK_SCOPES:
        result.outcomes.append(HookOutcome("", "", "error", f"unknown hook scope: {scope!r}"))
        return result
    base = (home or Path.home()) if scope == "global" else (cwd or Path.cwd())
    if targets:
        selected = list(targets)
    else:
        selected = [
            target
            for target in ("cursor", "claude", "codex")
            if (target != "codex" or scope == "global")
            and (enabled_adapters is None
            or _HOOK_TARGET_ADAPTERS[target] in enabled_adapters)
        ]
        if not selected:
            result.outcomes.append(
                HookOutcome(
                    "",
                    "",
                    "unchanged",
                    "no enabled platform needs host hooks (cursor + claude-code both "
                    "disabled by the platform lock)",
                )
            )
            return result
    for target in selected:
        if target == "cursor":
            result.outcomes.append(_install_cursor(base, scope=scope, dry_run=dry_run, force=force, python=python))
        elif target == "claude":
            result.outcomes.append(_install_claude(base, scope=scope, dry_run=dry_run, force=force, python=python))
        elif target == "codex":
            result.outcomes.append(_install_codex(home, scope=scope, dry_run=dry_run, force=force, python=python))
        else:
            result.outcomes.append(HookOutcome(target, "", "error", f"unknown hook target: {target!r}"))
    return result


def _uninstall_cursor(
    base_dir: Path,
    *,
    scope: str,
    dry_run: bool,
    python: Optional[str],
) -> HookOutcome:
    path = base_dir / ".cursor" / "hooks.json"
    label = _scoped_label(scope, ".cursor/hooks.json")
    if not path.is_file():
        return HookOutcome("cursor", str(path), "unchanged", f"no {label}")
    existing = _read_json(path)
    stripped, changed = strip_hook_maps(existing)
    if not changed:
        return HookOutcome("cursor", str(path), "unchanged", f"{label} has no Puppetmaster hooks")
    if dry_run:
        if _hooks_file_is_empty(stripped):
            return HookOutcome(
                "cursor",
                str(path),
                "would_remove",
                f"would remove Puppetmaster hooks and delete {label}",
            )
        return HookOutcome(
            "cursor",
            str(path),
            "would_remove",
            f"would remove Puppetmaster hooks from {label}",
        )
    if _hooks_file_is_empty(stripped):
        path.unlink(missing_ok=True)
        return HookOutcome("cursor", str(path), "removed", f"removed Puppetmaster hooks and deleted {label}")
    _write_atomic(path, json.dumps(stripped, indent=2) + "\n")
    return HookOutcome("cursor", str(path), "removed", f"removed Puppetmaster hooks from {label}")


def _uninstall_claude(
    base_dir: Path,
    *,
    scope: str,
    dry_run: bool,
    python: Optional[str],
) -> HookOutcome:
    path = base_dir / ".claude" / "settings.json"
    label = _scoped_label(scope, ".claude/settings.json")
    if not path.is_file():
        return HookOutcome("claude", str(path), "unchanged", f"no {label}")
    existing = _read_json(path)
    stripped, changed = strip_hook_maps(existing)
    if not changed:
        return HookOutcome("claude", str(path), "unchanged", f"{label} has no Puppetmaster hooks")
    if dry_run:
        if _hooks_file_is_empty(stripped):
            return HookOutcome(
                "claude",
                str(path),
                "would_remove",
                f"would remove Puppetmaster hooks and delete {label}",
            )
        return HookOutcome(
            "claude",
            str(path),
            "would_remove",
            f"would remove Puppetmaster hooks from {label}",
        )
    if _hooks_file_is_empty(stripped):
        path.unlink(missing_ok=True)
        return HookOutcome("claude", str(path), "removed", f"removed Puppetmaster hooks and deleted {label}")
    _write_atomic(path, json.dumps(stripped, indent=2) + "\n")
    return HookOutcome("claude", str(path), "removed", f"removed Puppetmaster hooks from {label}")


def uninstall_hooks(
    *,
    cwd: Optional[Path] = None,
    targets: Optional[Iterable[str]] = None,
    dry_run: bool = False,
    python: Optional[str] = None,
    scopes: Optional[Iterable[str]] = None,
    home: Optional[Path] = None,
) -> HooksInstallResult:
    """Remove Puppetmaster auto-invocation hooks for ``targets``.

    By default removes hooks at both ``project`` and ``global`` scopes so
    a prior ``setup`` or ``install-hooks --global`` is fully reversed.
    """
    result = HooksInstallResult()
    selected_scopes = list(scopes) if scopes is not None else ["project", "global"]
    selected = list(targets) if targets else ["cursor", "claude", "codex"]
    for scope in selected_scopes:
        if scope not in VALID_HOOK_SCOPES:
            result.outcomes.append(HookOutcome("", "", "error", f"unknown hook scope: {scope!r}"))
            continue
        base = (home or Path.home()) if scope == "global" else (cwd or Path.cwd())
        for target in selected:
            if target == "cursor":
                result.outcomes.append(
                    _uninstall_cursor(base, scope=scope, dry_run=dry_run, python=python)
                )
            elif target == "claude":
                result.outcomes.append(
                    _uninstall_claude(base, scope=scope, dry_run=dry_run, python=python)
                )
            elif target == "codex":
                result.outcomes.append(_uninstall_codex(home, scope=scope, dry_run=dry_run))
            else:
                result.outcomes.append(
                    HookOutcome(target, "", "error", f"unknown hook target: {target!r}")
                )
    return result
