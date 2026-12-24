"""Optional CodeGraph integration.

CodeGraph (https://github.com/colbymchenry/codegraph) builds a local SQLite
index of a repository's symbols, references, and routes. When it's installed
and the target workspace has a `.codegraph/` directory, Puppetmaster workers
can query it to seed prompts with shared code intelligence instead of having
each worker rediscover the repo with grep/read passes.

This module is fully optional. Every helper returns gracefully when the
`codegraph` CLI is missing, the workspace is not initialized, or the query
times out, so adapters can call it without conditional plumbing.
"""

from __future__ import annotations

import datetime
import hashlib
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional, Union

from puppetmaster.child_python import module_argv
from puppetmaster.fs_permissions import mkdir_private, open_private
from puppetmaster.owned_command import guarded_kill, start_tied
from puppetmaster.worker_fence import stamp_worker_env


CODEGRAPH_COMMAND = "codegraph"
CODEGRAPH_PACKAGE = "@colbymchenry/codegraph"
MAX_CONTEXT_CHARS = 4000
DEFAULT_CONTEXT_TIMEOUT_SECONDS = 30
DEFAULT_STATUS_TIMEOUT_SECONDS = 10
DEFAULT_QUERY_TIMEOUT_SECONDS = 15
DEFAULT_AFFECTED_TIMEOUT_SECONDS = 30
DEFAULT_FILES_TIMEOUT_SECONDS = 15
# Synchronous init (without --index) is the only path that should ever block
# the caller. The CodeGraph `init` step is fast (creates `.codegraph/` and a
# minimal scaffold); indexing is what takes minutes-to-hours. Indexing now
# dispatches through `puppetmaster_codegraph_index` as a background
# subprocess, so this timeout only bounds the small init step.
DEFAULT_INIT_TIMEOUT_SECONDS = 60


CODEGRAPH_MISSING_HINT = (
    "CodeGraph is unavailable because Node.js is not installed on this machine. "
    "Puppetmaster auto-provisions the CodeGraph CLI via `npx @colbymchenry/codegraph` "
    "whenever Node is present (no manual install needed), but it cannot run a Node CLI "
    "without a Node runtime. Install Node.js 18+ (https://nodejs.org) and retry; "
    "or, if you keep a global install, `npm install -g @colbymchenry/codegraph`. "
    "Set PUPPETMASTER_CODEGRAPH_NO_NPX=1 to disable the npx fallback."
)
CODEGRAPH_NOT_INITIALIZED_HINT = (
    "workspace is not initialized for CodeGraph. Run `puppetmaster_codegraph_init` "
    "or `codegraph init` in the target repository first."
)
CODEGRAPH_NATIVE_SQLITE_HINT = (
    "CodeGraph's native SQLite (better-sqlite3) is broken on this machine — almost "
    "always a Node ABI mismatch. The common trap: the Node that built "
    "better-sqlite3 differs from the Node your harness runs CodeGraph under, so "
    "the native module fails to load and Puppetmaster's MCP keeps falling back "
    "to slow WASM SQLite (you'll see `database is locked` errors). One concrete "
    "example is Cursor (terminal Homebrew Node v23/ABI 131 vs Cursor's bundled "
    "Node v22/ABI 127), but the same mismatch hits any harness. "
    "Easiest fix: run `python -m puppetmaster repair-codegraph` — it rebuilds better-sqlite3 "
    "against the Node your harness actually uses and verifies Backend: native. "
    "Manual equivalent: `cd \"$(npm root -g)/@colbymchenry/codegraph\" && "
    "npm rebuild better-sqlite3` with the right Node first on PATH. "
    "Restart the Puppetmaster MCP server in your harness afterwards."
)


def _kill_process_tree(process: "subprocess.Popen") -> None:
    """End a CodeGraph command and each process that it started."""
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        guarded_kill(os.killpg, process.pid)
    try:
        process.kill()
    except OSError:
        pass


def _reap(process: "subprocess.Popen") -> None:
    """Wait for an ended CodeGraph command and close its pipes, as ``subprocess.run`` does."""
    try:
        process.wait(timeout=10)
    except (subprocess.SubprocessError, OSError):
        # The command is not ended. A close can block on a pipe that a reader holds.
        return
    for pipe in (process.stdin, process.stdout, process.stderr):
        if pipe is not None:
            try:
                pipe.close()
            except OSError:
                pass


def _run_cli(command: list, *, timeout: Optional[float] = None, check: bool = False,
             capture_output: bool = False, **kwargs: Any) -> "subprocess.CompletedProcess":
    """``subprocess.run`` for a CodeGraph command, with one difference at a timeout.

    The npm shim starts the real Node binary as a child. ``subprocess.run`` ends
    only the shim at a timeout, so the real process stayed alive with no reader
    and could grow to gigabytes. This call starts the command in its own process
    group and ends the whole group. The group also ends when this process is
    killed before the timeout.
    """
    if capture_output:
        kwargs["stdout"] = subprocess.PIPE
        kwargs["stderr"] = subprocess.PIPE
    process = start_tied(command, **kwargs)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        _kill_process_tree(process)
        try:
            stdout, stderr = process.communicate(timeout=10)
        except (subprocess.SubprocessError, OSError, ValueError):
            stdout, stderr = exc.output, exc.stderr
        raise subprocess.TimeoutExpired(command, timeout, output=stdout, stderr=stderr)
    except BaseException:
        _kill_process_tree(process)
        _reap(process)
        raise
    completed = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
    if check:
        completed.check_returncode()
    return completed


def _npx_disabled() -> bool:
    raw = os.environ.get("PUPPETMASTER_CODEGRAPH_NO_NPX")
    if raw is None:
        return False
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _windows_spawn_safe(argv: list[str]) -> list[str]:
    """Make ``argv`` launchable via ``subprocess`` on Windows.

    ``CreateProcess`` (``shell=False``) cannot run ``.cmd`` / ``.bat`` shims —
    that is the classic WinError 2 for bare ``codegraph`` / ``npx`` on PATH.
    Route those through ``COMSPEC /c``, matching ``diagnostics._resolve_probe_command``.

    Non-shim names are left unchanged (``.exe`` still resolves via PATHEXT;
    tests that assert bare ``codegraph`` keep working).
    """
    if os.name != "nt" or not argv:
        return list(argv)
    exe = str(argv[0] or "")
    if not exe:
        return list(argv)
    # Avoid pathlib.Path here: tests patch os.name to "nt" on POSIX CI, and
    # Path() then tries to construct WindowsPath (NotImplementedError).
    base = exe.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if base in ("cmd.exe", "cmd"):
        return list(argv)
    resolved = exe
    if not (os.path.isfile(exe) or ("/" in exe) or ("\\" in exe)):
        found = shutil.which(exe)
        if found:
            resolved = found
    if resolved.lower().endswith((".cmd", ".bat")):
        comspec = os.environ.get("COMSPEC") or "cmd.exe"
        return [comspec, "/c", resolved, *[str(a) for a in argv[1:]]]
    return list(argv)


def _codegraph_js_entry(install: Path) -> Optional[Path]:
    """Return the JS entrypoint inside an installed ``@colbymchenry/codegraph`` tree.

    Package layout evolved: older installs used ``dist/bin/codegraph.js``;
    current npm packages expose ``npm-shim.js`` as the ``bin`` and ship the
    real CLI under an optional platform package. Accept all known shapes.
    """
    candidates = (
        install / "dist" / "bin" / "codegraph.js",
        install / "bin" / "codegraph.js",
        install / "npm-shim.js",
    )
    for path in candidates:
        if path.is_file():
            return path
    try:
        nm = install / "node_modules" / "@colbymchenry"
        if nm.is_dir():
            for child in nm.iterdir():
                if not child.is_dir() or not child.name.startswith("codegraph-"):
                    continue
                nested = child / "lib" / "dist" / "bin" / "codegraph.js"
                if nested.is_file():
                    return nested
    except OSError:
        pass
    return None


def _npx_codegraph_invocation() -> Optional[list[str]]:
    """Return ``[npx, -y, @colbymchenry/codegraph]`` when npx is available.

    This is the universal fallback that makes CodeGraph "always available" on
    any machine with Node, with zero manual setup: ``npx`` fetches the package
    into its cache on first use and reuses it thereafter. Because the package's
    native ``better-sqlite3`` is built and run under the *same* (system) Node,
    the ABI matches — so unlike a cross-runtime shim, this never falls back to
    slow WASM SQLite. Opt out with ``PUPPETMASTER_CODEGRAPH_NO_NPX=1``.
    """
    if _npx_disabled():
        return None
    npx = shutil.which("npx")
    if not npx:
        return None
    return _windows_spawn_safe([npx, "-y", CODEGRAPH_PACKAGE])


def codegraph_available() -> bool:
    """Return True when CodeGraph is *already* invocable with no network work.

    A cheap, side-effect-free readiness probe meant for hot paths — the
    ``doctor`` health check and per-worker context injection both gate on it.
    It counts only what resolves instantly: the ``codegraph`` shim on PATH or
    Cursor's bundled Node + the installed package.

    It deliberately does **not** count the ``npx`` fallback. npx "availability"
    means *Node exists*, not that CodeGraph is ready — the first npx run pays a
    cold download + native build. Treating that as "available" made ``doctor``
    (and every adapter) synchronously trigger a global install on any plain
    Node host, blocking the MCP server. The universal npx provisioning is
    reached only by an *explicit* CodeGraph command via :func:`run_codegraph_cli`
    / :func:`ensure_codegraph_provisioned`, where paying that cost is expected.
    """
    if shutil.which(CODEGRAPH_COMMAND) is not None:
        return True
    return _cursor_codegraph_invocation() is not None


def resolve_codegraph_invocation() -> list[str]:
    """Return the argv prefix used to invoke CodeGraph.

    Prefers running ``codegraph.js`` under Cursor's bundled Node binary
    so the runtime ABI matches whatever ``better-sqlite3`` was built
    against (see ``puppetmaster repair-codegraph``). This is the
    deterministic fix for the 18-hour runaway scenario where a stray
    ``codegraph`` invoked from a Homebrew-Node shim falls back to the
    slow WASM SQLite driver because better-sqlite3 was built for
    Cursor's Node ABI.

    Order of preference, falling through to the next on miss:

    1. ``PUPPETMASTER_CODEGRAPH_NODE`` + ``PUPPETMASTER_CODEGRAPH_JS``
       envs (escape hatch for non-standard installs).
    2. Cursor's bundled Node + the global ``@colbymchenry/codegraph``
       JS entrypoint resolved via ``npm root -g``.
    3. The bare ``codegraph`` shim on PATH (a global install — fast, no
       per-call resolution).
    4. The universal ``npx @colbymchenry/codegraph`` fallback, so any host
       with Node can run CodeGraph with zero manual setup.

    Only when none of the above resolve (no Node at all) do we return the bare
    ``codegraph`` command, whose "not found" failure surfaces the install hint.

    On Windows every returned argv is passed through :func:`_windows_spawn_safe`
    so ``.cmd`` shims never hit CreateProcess WinError 2.
    """
    env_node = os.environ.get("PUPPETMASTER_CODEGRAPH_NODE")
    env_js = os.environ.get("PUPPETMASTER_CODEGRAPH_JS")
    if env_node and env_js and Path(env_node).is_file() and Path(env_js).is_file():
        return _windows_spawn_safe([env_node, env_js])

    cursor_invocation = _cursor_codegraph_invocation()
    if cursor_invocation is not None:
        return _windows_spawn_safe(cursor_invocation)

    which_cg = shutil.which(CODEGRAPH_COMMAND)
    if which_cg is not None:
        # Prefer node + JS entry over the .cmd shim when the install is
        # discoverable — avoids WinError 2 and ABI surprises.
        try:
            from puppetmaster.codegraph_repair import (
                find_codegraph_install,
                find_runtime_node,
            )

            install = find_codegraph_install()
            js = _codegraph_js_entry(install) if install is not None else None
            node = find_runtime_node()
            if node is not None and js is not None:
                return _windows_spawn_safe([str(node), str(js)])
        except Exception:
            pass
        return _windows_spawn_safe([CODEGRAPH_COMMAND])

    npx_invocation = _npx_codegraph_invocation()
    if npx_invocation is not None:
        return npx_invocation

    return _windows_spawn_safe([CODEGRAPH_COMMAND])


# Resolving the Cursor-Node invocation shells out (`npm root -g`, filesystem
# probes) and is hit on every codegraph_available() check. The install location
# is stable for the life of the process, so memoize it. _UNSET distinguishes
# "not computed yet" from a cached negative (None) result.
_UNSET = object()
_CURSOR_INVOCATION_CACHE: Any = _UNSET


def reset_cursor_codegraph_invocation_cache() -> None:
    """Clear the memoized Cursor-Node invocation (used by tests)."""
    global _CURSOR_INVOCATION_CACHE
    _CURSOR_INVOCATION_CACHE = _UNSET


def _cursor_codegraph_invocation() -> Optional[list[str]]:
    """Return ``[cursor_node, codegraph.js]`` when both are discoverable (memoized)."""
    global _CURSOR_INVOCATION_CACHE
    if _CURSOR_INVOCATION_CACHE is not _UNSET:
        return _CURSOR_INVOCATION_CACHE
    result = _compute_cursor_codegraph_invocation()
    _CURSOR_INVOCATION_CACHE = result
    return result


def _compute_cursor_codegraph_invocation() -> Optional[list[str]]:
    """Return ``[runtime_node, codegraph_js]`` when both are discoverable."""
    # Imports deferred to avoid module-import-time cost in code paths
    # that never actually invoke codegraph (e.g. pure Puppetmaster swarm runs).
    try:
        from puppetmaster.codegraph_repair import (
            find_codegraph_install,
            find_runtime_node,
        )
    except Exception:
        return None
    node = find_runtime_node()
    if node is None:
        return None
    install = find_codegraph_install()
    if install is None:
        return None
    js = _codegraph_js_entry(install)
    if js is None:
        return None
    return [str(node), str(js)]


# One-time, best-effort provisioning so CodeGraph is genuinely "always there"
# on any Node host — not just resolvable, but warm enough that the first timed
# call doesn't lose a race against a cold npx download / native build.
_PROVISION_LOCK = threading.Lock()
_PROVISION_DONE = False


def reset_codegraph_provisioning_state() -> None:
    """Clear the once-guard (used by tests)."""
    global _PROVISION_DONE
    _PROVISION_DONE = False


def _global_install_disabled() -> bool:
    raw = os.environ.get("PUPPETMASTER_CODEGRAPH_NO_GLOBAL_INSTALL")
    if raw is None:
        return False
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _provision_timeout_seconds() -> int:
    raw = os.environ.get("PUPPETMASTER_CODEGRAPH_PROVISION_TIMEOUT_SECONDS")
    if raw:
        try:
            return max(30, int(float(raw)))
        except (ValueError, OverflowError):
            # "inf" or "1e999" parse as float but cannot become an int.
            pass
    return 300


def ensure_codegraph_provisioned() -> bool:
    """Make CodeGraph invocable on this host, persistently, on first use.

    Idempotent (once per process) and fully best-effort — every failure mode
    falls through to "use whatever's resolvable" rather than raising. Strategy:

    * If a fast path already resolves (global ``codegraph`` shim, Cursor's
      bundled Node, or the ``PUPPETMASTER_CODEGRAPH_*`` env override) there is
      nothing to do.
    * Otherwise, when ``npm`` is present, do a one-time global install
      (``npm install -g @colbymchenry/codegraph``) so future calls hit a real
      shim with no per-call ``npx`` overhead, this session and every session
      after. Opt out with ``PUPPETMASTER_CODEGRAPH_NO_GLOBAL_INSTALL=1``.
    * If the global install can't run or doesn't land on PATH, warm the ``npx``
      cache once (the native build happens here, off the timed call path) so the
      universal fallback is fast.

    Returns True when CodeGraph is invocable afterward. False means that no
    path is left: a host with no Node at all, or a host where the global
    install did not land and ``npx`` is absent or off
    (``PUPPETMASTER_CODEGRAPH_NO_NPX=1`` turns off only the ``npx`` fallback).
    """
    global _PROVISION_DONE
    if (
        shutil.which(CODEGRAPH_COMMAND) is not None
        or _cursor_codegraph_invocation() is not None
    ):
        return True
    env_node = os.environ.get("PUPPETMASTER_CODEGRAPH_NODE")
    env_js = os.environ.get("PUPPETMASTER_CODEGRAPH_JS")
    if env_node and env_js and Path(env_node).is_file() and Path(env_js).is_file():
        return True

    npx_invocation = _npx_codegraph_invocation()
    npm = None if _global_install_disabled() else shutil.which("npm")
    if npx_invocation is None and npm is None:
        return False  # no Node, or each way to get CodeGraph is off

    if _PROVISION_DONE and npx_invocation is not None:
        return True
    with _PROVISION_LOCK:
        if _PROVISION_DONE:
            # A caller with no npx waited here for the install of another
            # caller. Only the shim can run CodeGraph for it.
            return (
                npx_invocation is not None
                or shutil.which(CODEGRAPH_COMMAND) is not None
            )
        _PROVISION_DONE = True

        if npm is not None:
            try:
                completed = _run_cli(
                    [npm, "install", "-g", CODEGRAPH_PACKAGE],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=_provision_timeout_seconds(),
                    check=False,
                )
                if (
                    completed.returncode == 0
                    and shutil.which(CODEGRAPH_COMMAND) is not None
                ):
                    return True
            except (OSError, subprocess.SubprocessError):
                pass  # fall through to npx warm

        if npx_invocation is None:
            return False  # the global install did not land, and npx is off or absent

        # Warm the npx cache so the first real (timed) call doesn't pay the
        # cold download + native build. Exit code is irrelevant — the point is
        # the fetch+build side effect.
        try:
            _run_cli(
                npx_invocation + ["--help"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=_provision_timeout_seconds(),
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    return True


def codegraph_initialized(cwd: Union[Path, str, None]) -> bool:
    """Return True when the target workspace has a .codegraph/ directory.

    The directory can be in git with no index in it. CodeGraph then takes the
    nearest index above, which must be one of this repository.
    """
    if not cwd or not (Path(cwd) / ".codegraph").exists():
        return False
    return foreign_index_root(cwd) is None


def foreign_index_root(cwd: Union[Path, str]) -> Optional[Path]:
    """The folder whose index CodeGraph would use for ``cwd``, when that index
    is above the git root and so describes something else. Otherwise None.

    A folder that is not in git has no root to stop at, so no index above it is foreign.
    """
    try:
        start = Path(cwd).resolve()
        repo: Optional[Path] = None
        for folder in (start, *start.parents):
            if (folder / ".codegraph" / CODEGRAPH_INDEX_DB_NAME).is_file():
                return None if repo is None or folder == _main_checkout(repo) else folder
            if repo is None and (folder / ".git").exists():
                repo = folder
    except OSError:
        pass
    return None


def _main_checkout(repo: Path) -> Optional[Path]:
    """The main checkout of a linked git worktree; None for each other repository."""
    try:
        name, _, target = (repo / ".git").read_text(encoding="utf-8").strip().partition(": ")
        entry = repo / target
        common = (entry / (entry / "commondir").read_text(encoding="utf-8").strip()).resolve()
    except (OSError, ValueError):
        return None
    return common.parent if name == "gitdir" and common.name == ".git" else None


def codegraph_ready(cwd: Union[Path, str, None]) -> bool:
    return codegraph_available() and codegraph_initialized(cwd)


def _index_root(cwd_key: str) -> Optional[Path]:
    """Nearest directory at or above ``cwd_key`` holding an initialized index."""
    current = Path(cwd_key) if cwd_key else Path.cwd()
    for candidate in (current, *current.parents):
        if (candidate / ".codegraph" / "codegraph.db").is_file():
            return candidate
    return None


@lru_cache(maxsize=32)
def _codegraph_context_cached(
    task: str,
    cwd_key: str,
    max_nodes: int,
    timeout_seconds: int,
    index_signature: tuple = (),
) -> Optional[str]:
    """Memoized CodeGraph context lookup.

    Keyed on the index signature as well, so a re-index is never answered from
    an older graph. ``explore`` runs through a warm per-workspace helper when
    the install allows it (same ToolHandler call, identical output); the CLI
    is the fallback for everything else.
    """
    started = time.monotonic()
    context_args = _modernize_cli_args(
        ["context", task, "--max-nodes", str(max_nodes), "--format", "markdown"]
    )
    invocation = resolve_codegraph_invocation()
    output = None
    if context_args[0] == "explore":
        from puppetmaster import codegraph_warm

        max_files = int(context_args[context_args.index("--max-files") + 1]) if "--max-files" in context_args else 0
        try:
            output = codegraph_warm.explore(invocation, cwd_key, context_args[1], max_files,
                                            float(timeout_seconds)).strip()
        except codegraph_warm.Unavailable:
            output = None
    if output is None:
        try:
            completed = _run_cli(
                invocation + context_args,
                cwd=cwd_key or None,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_seconds,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if completed.returncode != 0:
            return None
        output = (completed.stdout or "").strip()
    if not output:
        return None
    output = output[:MAX_CONTEXT_CHARS]
    _record_codegraph_usage(
        cli_args=["context", task],
        cwd=cwd_key,
        stdout=output,
        latency_ms=(time.monotonic() - started) * 1000.0,
        ok=True,
        caller="swarm",
    )
    return output


def codegraph_context(
    task: str,
    cwd: Union[Path, str, None],
    *,
    max_nodes: int = 15,
    timeout_seconds: int = DEFAULT_CONTEXT_TIMEOUT_SECONDS,
) -> Optional[str]:
    """Return task-relevant CodeGraph context for the workspace, or None.

    Results are memoized per-process on ``(resolved cwd, task, max_nodes)`` so a
    swarm dispatching several workers with the same job goal does not re-run the
    CodeGraph CLI for each one. Readiness is checked before the cache lookup so
    a missing index is never cached as a permanent miss.
    """
    if not codegraph_ready(cwd):
        return None
    try:
        cwd_key = str(Path(cwd).resolve()) if cwd is not None else ""
    except Exception:
        cwd_key = str(cwd or "")
    root = _index_root(cwd_key)
    from puppetmaster.codegraph_warm import index_signature

    signature = index_signature(root) if root is not None else ()
    return _codegraph_context_cached(task, cwd_key, int(max_nodes), int(timeout_seconds), signature)


def prewarm_codegraph_context(cwd: Union[Path, str, None]) -> bool:
    """Start the warm explore helper for ``cwd`` so the first turn does not pay it."""
    if not codegraph_ready(cwd):
        return False
    try:
        from puppetmaster import codegraph_warm

        cwd_key = str(Path(cwd).resolve()) if cwd is not None else ""
        return codegraph_warm.prewarm(resolve_codegraph_invocation(), cwd_key)
    except Exception:
        return False


def puppetmaster_source_root() -> str:
    """Absolute path to the directory containing the ``puppetmaster`` package."""
    return str(Path(__file__).resolve().parents[1])


def inject_worker_cli_env(env: dict[str, str]) -> dict[str, str]:
    """Ensure a worker subprocess can self-serve the CodeGraph CLI (#4).

    A spawned agent that runs ``python -m puppetmaster codegraph ...`` may pick
    up a *stale pip install* that predates the codegraph subcommand and fail
    with "unknown command". Prepending this install's source root to PYTHONPATH
    makes the current tree shadow any older one, so the worker's CLI matches the
    parent's. Also stamps ``PUPPETMASTER_WORKER=1`` so nested job starts
    fail closed. Mutates and returns ``env``."""
    source_root = puppetmaster_source_root()
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = (
        f"{source_root}{os.pathsep}{existing}" if existing else source_root
    )
    return stamp_worker_env(env)


# Python env vars that select an interpreter's import roots. They are correct
# for ``python -m puppetmaster ...`` children (same interpreter as the parent),
# but poison for a worker that spawns a *foreign* Python.
_FOREIGN_PYTHON_ENV_VARS = ("PYTHONPATH", "PYTHONHOME")


def scrub_foreign_interpreter_env(env: dict[str, str]) -> dict[str, str]:
    """Strip Python import-root vars before handing ``env`` to a foreign Python.

    Puppetmaster's parent process runs under its own interpreter (e.g. a pyenv
    3.9 install) with ``PYTHONPATH`` pointed at this source tree — correct for
    its own ``python -m puppetmaster`` children. But an adapter that spawns a
    *different* Python CLI (e.g. the Hermes 3.11 binary) inherits the same env
    and imports the parent's site-packages first, which is a cross-interpreter
    version clash (observed: ``load_dotenv() got an unexpected keyword argument
    'override'`` from a stale python-dotenv). Node-based adapters (Cursor /
    Claude / Codex) ignore ``PYTHONPATH``, so a Python-CLI adapter is the first
    to hit this; any future one wants the same scrub. Mutates and returns
    ``env``."""
    for var in _FOREIGN_PYTHON_ENV_VARS:
        env.pop(var, None)
    return env


def codegraph_prompt_section(context: str) -> str:
    """Format a CodeGraph context string for prompt injection."""
    return "\n".join(
        [
            "",
            "Shared CodeGraph context for this task:",
            "```",
            context.strip(),
            "```",
            "Use these symbols and files as authoritative starting points. "
            "Confirm with the live repo before relying on them, but do not "
            "re-scan the whole codebase if CodeGraph already located the "
            "relevant area.",
            "",
            "This snapshot is a one-time view captured before you started. To "
            "refresh or expand it on demand -- e.g. to trace callers, reverse "
            "dependencies, or the blast radius of a change -- run the ABI-safe "
            "CodeGraph CLI from the repo root instead of falling back to a "
            "whole-repo grep:",
            "  python -m puppetmaster codegraph search '<symbol or keyword>'",
            "  python -m puppetmaster codegraph context '<task>' --max-nodes 15",
            "  python -m puppetmaster codegraph affected <path>",
            "If that command is unavailable in this environment it will simply "
            "error; fall back to ripgrep/git as usual.",
            "",
        ]
    )


def enrich_prompt_with_codegraph(
    prompt: str,
    *,
    task_description: str,
    cwd: Union[Path, str, None],
    disabled: bool = False,
    max_nodes: int = 15,
) -> tuple[str, bool]:
    """Inject CodeGraph context before the per-task instruction when available.

    The CodeGraph section is per-task (derived from ``task_description``), so it
    lands after job-stable sections but before ``Your task:``. When no instruction
    marker is present, falls back to appending (legacy prompts).

    Returns the (possibly enriched) prompt and a flag indicating whether
    CodeGraph context was actually injected.
    """
    if disabled:
        return prompt, False
    try:
        context = codegraph_context(task_description, cwd, max_nodes=max_nodes)
    except Exception:
        return prompt, False
    if not context:
        return prompt, False
    section = codegraph_prompt_section(context).strip("\n")
    # Staleness guard: a snapshot that no longer matches the tree is the worst
    # CodeGraph failure (the worker "can't find" code that exists). Tell the
    # worker the view may be behind, and kick a background refresh so the next
    # worker gets a current index — both best-effort, neither fails the run.
    try:
        freshness = codegraph_freshness(cwd)
    except Exception:
        freshness = None
    if freshness is not None and freshness.is_stale:
        warning = freshness.warning_text()
        if warning:
            section = section + "\n\nNote: " + warning
        try:
            maybe_autosync_codegraph(cwd, freshness)
        except Exception:
            pass
    # Lazy import avoids a circular dependency with adapters._prompts
    # (which imports repo_file_census from this module).
    try:
        from puppetmaster.adapters._prompts import insert_before_task

        enriched = insert_before_task(prompt, section)
    except Exception:
        enriched = prompt + "\n\n" + section
    return enriched, True


def _modernize_cli_args(cli_args: list[str]) -> list[str]:
    """Map legacy subcommand spellings onto the current CodeGraph CLI.

    Newer CodeGraph releases renamed ``search`` to ``query`` and replaced
    ``context`` with ``explore`` (whose flags differ: ``--max-files`` instead
    of ``--max-nodes``, and no ``--format``). Puppetmaster docs and older
    agents still use the legacy spellings, so translate rather than fail
    with "unknown command".
    """
    if not cli_args:
        return cli_args
    head = cli_args[0]
    if head == "search":
        return ["query"] + cli_args[1:]
    if head != "context":
        return cli_args
    translated: list[str] = ["explore"]
    index = 1
    while index < len(cli_args):
        token = cli_args[index]
        if token in ("--max-nodes", "--max-files"):
            if index + 1 < len(cli_args):
                translated.extend(["--max-files", cli_args[index + 1]])
                index += 2
                continue
            index += 1
            continue
        if token.startswith("--max-nodes=") or token.startswith("--max-files="):
            translated.append("--max-files=" + token.split("=", 1)[1])
            index += 1
            continue
        if token == "--format":
            index += 2
            continue
        if token.startswith("--format="):
            index += 1
            continue
        translated.append(token)
        index += 1
    return translated


def run_codegraph_cli(
    cli_args: list[str],
    cwd: Union[Path, str, None],
    *,
    require_initialized: bool = True,
    timeout_seconds: Optional[int] = DEFAULT_CONTEXT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Run a codegraph CLI subcommand and return a JSON-serializable result.

    The result always contains ``ok`` (bool), ``command`` (str), and ``cwd`` (str).
    When the CLI cannot be invoked, ``error`` describes the issue. When it
    runs, ``returncode``, ``stdout``, and ``stderr`` are included.
    """
    original_args = list(cli_args)
    cli_args = _modernize_cli_args(original_args)
    rendered_command = "codegraph " + " ".join(cli_args)
    cwd_str = str(cwd) if cwd else ""

    # Provision on first use (global install or npx warm) so the timed call
    # below isn't racing a cold download/build. This is also the real
    # invocability gate: it returns False only on a host with no Node at all
    # (the one floor a Node CLI can't cross), and True when the shim, Cursor's
    # Node, an env override, or the npx fallback can run CodeGraph. Unlike the
    # cheap codegraph_available() probe (used on hot paths like doctor), it
    # accounts for npx — so explicit `codegraph` commands work on any Node host.
    if not ensure_codegraph_provisioned():
        return {
            "ok": False,
            "command": rendered_command,
            "cwd": cwd_str,
            "error": CODEGRAPH_MISSING_HINT,
        }
    # `status` needs no index, but it must not read the one of another repository.
    foreign = cli_args[:1] == ["status"] and foreign_index_root(cwd or os.getcwd()) is not None
    if foreign or (require_initialized and not codegraph_initialized(cwd)):
        return {
            "ok": False,
            "command": rendered_command,
            "cwd": cwd_str,
            "error": CODEGRAPH_NOT_INITIALIZED_HINT,
        }

    result = _run_codegraph_once(
        cli_args, cwd_str, rendered_command, timeout_seconds
    )

    # Older CodeGraph installs predate the query/explore rename; if the
    # modernized spelling is unknown there, retry with the caller's original
    # legacy arguments.
    if (
        not result.get("ok")
        and cli_args != original_args
        and "unknown command" in ((result.get("stderr") or "") + (result.get("error") or ""))
    ):
        cli_args = original_args
        rendered_command = "codegraph " + " ".join(cli_args)
        result = _run_codegraph_once(
            cli_args, cwd_str, rendered_command, timeout_seconds
        )

    # Auto-heal: a non-zero exit whose output matches the better-sqlite3 Node
    # ABI failure means the native binding was built for a different Node than
    # the one invoking it. Rebuild it against Cursor's Node once, then retry —
    # but only if the rebuild actually succeeded (a failed rebuild means a
    # blind retry would just reproduce the same ABI error).
    if _codegraph_should_autoheal(result):
        repair = _attempt_codegraph_autoheal()
        if repair is not None:
            if repair.get("ok"):
                result = _run_codegraph_once(
                    cli_args, cwd_str, rendered_command, timeout_seconds
                )
            result["autoheal"] = repair
    return result


def _nonpaging_env() -> dict[str, str]:
    """Environment for child CLIs that disables interactive pagers when our own
    stdout isn't a TTY (or the user set ``PUPPETMASTER_NO_PAGER``).

    A pager (git/codegraph spawning ``less``) blocks forever in a
    non-interactive shell waiting for a keypress that never comes. Forcing
    ``PAGER``/``GIT_PAGER`` to ``cat`` keeps output flowing. A TTY caller is left
    alone so interactive use still pages.

    Also pins UTF-8 I/O for child Python processes so CodeGraph markdown with
    non-cp1252 glyphs survives Windows consoles that still default to legacy
    code pages."""
    env = dict(os.environ)
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    forced = os.environ.get("PUPPETMASTER_NO_PAGER", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    if forced or not sys.stdout.isatty():
        env.setdefault("PAGER", "cat")
        env["GIT_PAGER"] = "cat"
        env["PAGER"] = "cat"
    return env


def _run_codegraph_once(
    cli_args: list[str],
    cwd_str: str,
    rendered_command: str,
    timeout_seconds: Optional[int],
) -> dict[str, Any]:
    """Invoke codegraph once via the resolved (Cursor-Node) invocation."""
    started = time.monotonic()
    try:
        completed = _run_cli(
            resolve_codegraph_invocation() + cli_args,
            cwd=cwd_str or None,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
            check=False,
            env=_nonpaging_env(),
        )
    except subprocess.TimeoutExpired as exc:
        stdout = _decode_stream(exc.stdout)
        stderr = _decode_stream(exc.stderr)
        return {
            "ok": False,
            "command": rendered_command,
            "cwd": cwd_str,
            "error": f"codegraph command timed out after {timeout_seconds}s",
            "stdout": stdout,
            "stderr": stderr,
        }
    except OSError as exc:
        return {
            "ok": False,
            "command": rendered_command,
            "cwd": cwd_str,
            "error": f"failed to invoke codegraph: {exc}",
        }

    _record_codegraph_usage(
        cli_args=cli_args,
        cwd=cwd_str,
        stdout=completed.stdout or "",
        latency_ms=(time.monotonic() - started) * 1000.0,
        ok=completed.returncode == 0,
        caller="mcp",
    )
    return {
        "ok": completed.returncode == 0,
        "command": rendered_command,
        "cwd": cwd_str,
        "returncode": completed.returncode,
        "stdout": completed.stdout or "",
        "stderr": completed.stderr or "",
    }


# Auto-heal coordination. A rebuild is expensive (npm) and concurrent callers
# (the MCP server runs codegraph queries on worker threads) must not each spawn
# their own `npm rebuild`. The lock makes the decision-to-rebuild atomic; the
# cooldown keeps a *failed* rebuild from wedging the process forever while still
# preventing a tight retry storm. A *successful* rebuild latches `succeeded` so
# we never rebuild again for the life of the process.
_AUTOHEAL_LOCK = threading.Lock()
_AUTOHEAL_COOLDOWN_SECONDS = 300.0
_AUTOHEAL_STATE: dict[str, Any] = {
    "succeeded": False,
    "in_progress": False,
    "last_attempt_at": 0.0,
}


def reset_codegraph_autoheal_state() -> None:
    """Reset auto-heal bookkeeping (used by tests and after a manual repair)."""
    with _AUTOHEAL_LOCK:
        _AUTOHEAL_STATE["succeeded"] = False
        _AUTOHEAL_STATE["in_progress"] = False
        _AUTOHEAL_STATE["last_attempt_at"] = 0.0


def codegraph_autoheal_enabled() -> bool:
    """Auto-heal is on by default; opt out with PUPPETMASTER_CODEGRAPH_AUTOHEAL=0."""
    return os.environ.get("PUPPETMASTER_CODEGRAPH_AUTOHEAL", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def _codegraph_env_install_pinned() -> bool:
    """True when the user pinned a custom Node+JS install via env overrides.

    In that case ``repair_codegraph_sqlite`` (which rebuilds the *global* npm
    install) can't safely target their install, so we must not auto-heal.
    """
    node = os.environ.get("PUPPETMASTER_CODEGRAPH_NODE")
    js = os.environ.get("PUPPETMASTER_CODEGRAPH_JS")
    return bool(node and js and Path(node).is_file() and Path(js).is_file())


# Unambiguous strings emitted only by a better-sqlite3 native ABI load failure.
# Kept deliberately strict (vs. the broader `codegraph_native_sqlite_broken`
# backend detector) so a transient/unrelated non-zero exit never triggers an
# expensive npm rebuild.
_ABI_LOAD_FAILURE_PHRASES = (
    "node_module_version",
    "was compiled against a different node",
    "different node.js version",
)


def _codegraph_abi_load_failure(text: str) -> bool:
    """True only for the hard better-sqlite3 Node ABI native-load signature."""
    if not text:
        return False
    lowered = text.lower()
    return any(phrase in lowered for phrase in _ABI_LOAD_FAILURE_PHRASES)


def _codegraph_should_autoheal(result: dict[str, Any]) -> bool:
    """True when a result looks like a better-sqlite3 Node ABI failure we can fix."""
    if result.get("ok"):
        return False
    if not codegraph_autoheal_enabled():
        return False
    if _codegraph_env_install_pinned():
        return False
    combined = (result.get("stderr") or "") + "\n" + (result.get("stdout") or "")
    return _codegraph_abi_load_failure(combined)


def _claim_codegraph_autoheal() -> bool:
    """Atomically decide whether *this* caller should run the rebuild.

    Returns True for exactly one caller at a time, never after a success, and
    never within the cooldown window of a prior (failed) attempt.
    """
    with _AUTOHEAL_LOCK:
        if _AUTOHEAL_STATE["succeeded"] or _AUTOHEAL_STATE["in_progress"]:
            return False
        now = time.monotonic()
        last = _AUTOHEAL_STATE["last_attempt_at"]
        if last and now - last < _AUTOHEAL_COOLDOWN_SECONDS:
            return False
        _AUTOHEAL_STATE["in_progress"] = True
        _AUTOHEAL_STATE["last_attempt_at"] = now
        return True


def _attempt_codegraph_autoheal() -> Optional[dict[str, Any]]:
    """Rebuild better-sqlite3 against Cursor's Node. Returns a summary dict, or
    None when another thread already owns the (one-at-a-time) attempt or the
    cooldown/success latch forbids a new one."""
    if not _claim_codegraph_autoheal():
        return None
    summary: dict[str, Any] = {"ok": False, "message": "auto-heal failed: unknown"}
    try:
        from puppetmaster.codegraph_repair import repair_codegraph_sqlite

        result = repair_codegraph_sqlite(verify=False)
        summary = {"ok": bool(result.ok), "message": result.message}
    except Exception as exc:  # pragma: no cover - defensive
        summary = {"ok": False, "message": f"auto-heal failed: {exc}"}
    finally:
        with _AUTOHEAL_LOCK:
            _AUTOHEAL_STATE["in_progress"] = False
            if summary.get("ok"):
                _AUTOHEAL_STATE["succeeded"] = True
    return summary


def _record_codegraph_usage(
    *,
    cli_args: list[str],
    cwd: str,
    stdout: str,
    latency_ms: float,
    ok: bool,
    caller: str,
) -> None:
    """Best-effort: log this query to the global codegraph usage log. The
    command is the first CLI arg (``context``/``search``/``affected``/``files``);
    the query argument's length is recorded as a size signal, never its text."""
    try:
        from puppetmaster import codegraph_usage

        command = cli_args[0] if cli_args else ""
        query_chars = len(cli_args[1]) if len(cli_args) > 1 else 0
        codegraph_usage.record_query(
            command=command,
            cwd=cwd,
            result_chars=len(stdout or ""),
            latency_ms=latency_ms,
            ok=ok,
            caller=caller,
            query_chars=query_chars,
        )
    except Exception:
        pass


def codegraph_query(
    search: str,
    cwd: Union[Path, str, None],
    *,
    kind: Optional[str] = None,
    limit: Optional[int] = None,
    json_output: bool = True,
    timeout_seconds: int = DEFAULT_QUERY_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Run `codegraph query` to find symbols by name."""
    if not search or not search.strip():
        return {
            "ok": False,
            "command": "codegraph query",
            "cwd": str(cwd or ""),
            "error": "search term is required",
        }
    args = ["query", search]
    if kind:
        args.extend(["--kind", str(kind)])
    if limit is not None:
        args.extend(["--limit", str(int(limit))])
    if json_output:
        args.append("--json")
    return run_codegraph_cli(args, cwd, timeout_seconds=timeout_seconds)


def codegraph_files_listing(
    cwd: Union[Path, str, None],
    *,
    path: Optional[str] = None,
    fmt: Optional[str] = None,
    filter_pattern: Optional[str] = None,
    max_depth: Optional[int] = None,
    json_output: bool = True,
    timeout_seconds: int = DEFAULT_FILES_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Run `codegraph files` to inspect the indexed file structure."""
    args = ["files"]
    if path:
        args.append(str(path))
    if fmt:
        args.extend(["--format", str(fmt)])
    if filter_pattern:
        args.extend(["--filter", str(filter_pattern)])
    if max_depth is not None:
        args.extend(["--max-depth", str(int(max_depth))])
    if json_output:
        args.append("--json")
    return run_codegraph_cli(args, cwd, timeout_seconds=timeout_seconds)


def codegraph_affected(
    files: list[str],
    cwd: Union[Path, str, None],
    *,
    depth: Optional[int] = None,
    filter_pattern: Optional[str] = None,
    json_output: bool = True,
    timeout_seconds: int = DEFAULT_AFFECTED_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Run `codegraph affected` to find tests impacted by changed files."""
    if not files:
        return {
            "ok": False,
            "command": "codegraph affected",
            "cwd": str(cwd or ""),
            "error": "at least one changed file path is required",
        }
    args = ["affected"]
    args.extend(str(item) for item in files)
    if depth is not None:
        args.extend(["--depth", str(int(depth))])
    if filter_pattern:
        args.extend(["--filter", str(filter_pattern)])
    if json_output:
        args.append("--json")
    return run_codegraph_cli(args, cwd, timeout_seconds=timeout_seconds)


def codegraph_context_command(
    task: str,
    cwd: Union[Path, str, None],
    *,
    max_nodes: int = 15,
    fmt: str = "markdown",
    timeout_seconds: int = DEFAULT_CONTEXT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Run `codegraph context` and return the raw CLI payload."""
    if not task or not task.strip():
        return {
            "ok": False,
            "command": "codegraph context",
            "cwd": str(cwd or ""),
            "error": "task description is required",
        }
    args = [
        "context",
        task,
        "--max-nodes",
        str(int(max_nodes)),
        "--format",
        str(fmt),
    ]
    return run_codegraph_cli(args, cwd, timeout_seconds=timeout_seconds)


def codegraph_status_command(
    cwd: Union[Path, str, None],
    *,
    timeout_seconds: int = DEFAULT_STATUS_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Run `codegraph status` to inspect index health."""
    return run_codegraph_cli(
        ["status"],
        cwd,
        require_initialized=False,
        timeout_seconds=timeout_seconds,
    )


def codegraph_init_command(
    cwd: Union[Path, str, None],
    *,
    index: bool = False,
    timeout_seconds: int = DEFAULT_INIT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Run `codegraph init` (optionally indexing immediately)."""
    args = ["init"]
    if index:
        args.append("--index")
    return run_codegraph_cli(
        args,
        cwd,
        require_initialized=False,
        timeout_seconds=timeout_seconds,
    )


def _decode_stream(stream: Any) -> str:
    if stream is None:
        return ""
    if isinstance(stream, bytes):
        return stream.decode("utf-8", errors="replace")
    return str(stream)


# --- Per-repo indexer lock --------------------------------------------------
#
# Each repo's CodeGraph index lives in its own SQLite database at
# ``<repo>/.codegraph/codegraph.db``, so two indexers on two **different**
# repos can never trash each other's data. The original implementation
# took out one machine-wide lock to defend against a much narrower
# concern: two indexers on the **same** repo (or two against the same
# DB file). That over-served the requirement and serialized unrelated
# repos for no real reason — users with 3 repos open in 3 chats kept
# hitting "Another CodeGraph indexer is already running" even when the
# repos had nothing to do with each other.
#
# v0.5.5 keys the lock by the resolved repo root path hash, so two
# repos run in parallel and the lock only blocks legitimate overlap on
# the same SQLite DB. Stale-PID auto-clear handles the case where a
# previous indexer died ungracefully and left an advisory ``flock``
# orphan (rare, but observable when ``codegraph init --index`` is
# killed via ``kill -9``).


def codegraph_lock_path(repo_root: Union[Path, str]) -> Path:
    """Return the per-repo lock file used to serialize CodeGraph indexers.

    Keyed on the target repo's root path so different repos can index in
    parallel.
    """
    base = os.environ.get("PUPPETMASTER_CODEGRAPH_LOCK_DIR")
    if base:
        directory = Path(base)
    else:
        directory = _default_cache_root() / "puppetmaster"
    mkdir_private(directory)
    resolved = Path(repo_root).expanduser().resolve()
    digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:12]
    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "-", resolved.name).strip("-") or "repo"
    return directory / f"codegraph-indexer-{safe_name}-{digest}.lock"


def _default_cache_root() -> Path:
    """Resolve the per-user cache root, respecting XDG_CACHE_HOME."""
    xdg = os.environ.get("XDG_CACHE_HOME")
    if xdg:
        return Path(xdg)
    import sys

    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches"
    return Path.home() / ".cache"


class CodegraphLockBusy(RuntimeError):
    """Raised when another indexer already holds the per-repo lock.

    Pre-v0.5.5 the lock was machine-wide, so this also fired for
    unrelated repos. Now it only fires when a legitimately overlapping
    indexer is already running against the *same* SQLite DB.
    """

    def __init__(self, holder_pid: Optional[int], lock_path: Path):
        self.holder_pid = holder_pid
        self.lock_path = lock_path
        message = (
            "Another CodeGraph indexer is already running for this repo"
            + (f" (pid {holder_pid})" if holder_pid else "")
            + ". Wait for it to finish, or kill it with "
            + f"`pkill -f 'codegraph init --index'` if it is stuck. Lock file: {lock_path}."
        )
        super().__init__(message)


def acquire_codegraph_lock(
    *,
    lock_path: Optional[Path] = None,
    repo_root: Optional[Union[Path, str]] = None,
) -> "CodegraphLock":
    """Acquire the CodeGraph indexer lock for ``repo_root``.

    Returns a ``CodegraphLock`` that should be ``release()``-d (or used
    as a context manager) once the indexer terminates. Raises
    :class:`CodegraphLockBusy` immediately if another holder is active —
    we never block, because that would defeat the purpose of the
    multi-threaded MCP server.

    Either pass an explicit ``lock_path`` (legacy callers) or pass the
    target ``repo_root`` and let the helper derive the per-repo path
    via :func:`codegraph_lock_path`.
    """
    if lock_path is None:
        lock_path = codegraph_lock_path(repo_root)
    return CodegraphLock(lock_path).acquire()


class CodegraphLock:
    """File-based advisory lock for CodeGraph indexer operations."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fd: Optional[int] = None

    def acquire(self) -> "CodegraphLock":
        # POSIX uses a non-blocking flock; Windows (no fcntl) uses msvcrt's
        # mandatory byte-range lock. Either way the second acquirer fails fast.
        fcntl = _import_fcntl()
        msvcrt = _import_msvcrt() if fcntl is None else None
        flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_CLOEXEC", 0)
        self._fd = open_private(self.path, flags)
        if fcntl is not None or msvcrt is not None:
            if not self._try_lock(fcntl, msvcrt):
                # Stale-PID auto-clear: if the lock file records a PID that
                # isn't alive anymore, the previous indexer died ungracefully
                # and its kernel-level lock has been released — what we
                # observed is a different holder (or macOS keeping the flag a
                # moment longer). Re-check the PID; if dead, truncate and retry
                # once. If alive, surface busy so the caller can decide to wait.
                holder_pid = _read_holder_pid(self.path)
                if holder_pid is not None and not _pid_is_alive(holder_pid):
                    os.ftruncate(self._fd, 0)
                    if not self._try_lock(fcntl, msvcrt):
                        os.close(self._fd)
                        self._fd = None
                        raise CodegraphLockBusy(
                            _read_holder_pid(self.path), self.path
                        )
                else:
                    os.close(self._fd)
                    self._fd = None
                    raise CodegraphLockBusy(holder_pid, self.path)
        os.ftruncate(self._fd, 0)
        os.write(self._fd, f"{os.getpid()}\n".encode("utf-8"))
        return self

    def _try_lock(self, fcntl, msvcrt) -> bool:
        """Attempt a non-blocking exclusive lock. True on success."""
        try:
            if fcntl is not None:
                fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                # Windows msvcrt locks are *mandatory*: a locked byte range
                # can't even be read by other handles. We must keep the PID
                # text readable for the busy-check, so lock a single sentinel
                # byte far past any content rather than byte 0. Locking beyond
                # EOF is allowed on Windows.
                os.lseek(self._fd, _WIN_LOCK_OFFSET, os.SEEK_SET)
                msvcrt.locking(self._fd, msvcrt.LK_NBLCK, 1)
                os.lseek(self._fd, 0, os.SEEK_SET)
            return True
        except (OSError, BlockingIOError):
            return False

    def release(self) -> None:
        if self._fd is None:
            return
        fcntl = _import_fcntl()
        msvcrt = _import_msvcrt() if fcntl is None else None
        try:
            if fcntl is not None:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            elif msvcrt is not None:
                os.lseek(self._fd, _WIN_LOCK_OFFSET, os.SEEK_SET)
                msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
                os.lseek(self._fd, 0, os.SEEK_SET)
        except OSError:
            pass
        try:
            os.close(self._fd)
        finally:
            self._fd = None

    def __enter__(self) -> "CodegraphLock":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


def _read_holder_pid(path: Path) -> Optional[int]:
    try:
        contents = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not contents.isdigit():
        return None
    return int(contents)


# A sentinel byte offset (1 GiB) used only on Windows for the msvcrt advisory
# lock. It sits far past the tiny PID text so the mandatory lock never blocks
# readers of the holder PID, while still serializing acquirers on one byte.
_WIN_LOCK_OFFSET = 1 << 30


def _import_fcntl():
    try:
        import fcntl  # type: ignore[import-not-found]

        return fcntl
    except ImportError:  # Windows
        return None


def _import_msvcrt():
    try:
        import msvcrt  # type: ignore[import-not-found]

        return msvcrt
    except ImportError:  # non-Windows
        return None


def _pid_is_alive(pid: int) -> bool:
    """Return True if a process with ``pid`` exists for this user.

    POSIX: ``os.kill(pid, 0)`` sends no signal but errors out when the pid
    doesn't exist or we lack permission. We treat "no such process" (ESRCH)
    as dead and "permission denied" (EPERM) as alive — if a different user
    owns the pid, we shouldn't blow away their lock.

    Windows: ``os.kill(pid, 0)`` does NOT raise for a missing pid (it maps to
    ``TerminateProcess`` and surfaces a generic ``OSError``), so the POSIX path
    would wrongly report every dead pid as alive — leaving a stale lock held by
    a long-gone process unbreakable. Query the OS directly via ``OpenProcess``
    and distinguish "missing pid" from "access denied" by the Win32 error code.
    """
    if pid <= 0:
        return False
    if sys.platform == "win32":
        from puppetmaster.win_process import pid_alive_windows
        return pid_alive_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


# --- Native SQLite health check ---------------------------------------------


def codegraph_native_sqlite_broken(status_output: str) -> bool:
    """Return True when `codegraph status` output suggests the native SQLite
    driver (better-sqlite3) failed to load and the WASM fallback is active.

    We pattern-match on the known surface symptoms because CodeGraph itself
    emits these strings when the native module can't be required.
    """
    if not status_output:
        return False
    lowered = status_output.lower()
    fallback_markers = (
        "wasm",
        "wasm fallback",
        "different node abi",
        "node abi",
        "better-sqlite3",
        "backend: fallback",
        "backend: wasm",
        # Hard native-load failure surface (command exits non-zero before it
        # can fall back to WASM). This is the exact error a shell-Node
        # invocation throws when better-sqlite3 was built for a different ABI.
        "node_module_version",
        "better_sqlite3",
        "was compiled against a different node",
        "different node.js version",
    )
    return any(marker in lowered for marker in fallback_markers)


# --- Index freshness (staleness) detection ----------------------------------
#
# CodeGraph's index is a point-in-time snapshot: nothing re-reads the repo
# after `codegraph index` finishes. When the working tree moves on — an agent
# edits files, a `git pull` lands new commits — the index silently goes stale
# and queries return a view that no longer matches the code. That "silently
# wrong" mode (an agent that "can't find" code which plainly exists) is worse
# than a slow one: it derails the whole task. These helpers detect drift
# cheaply so callers can warn loudly and self-heal in the background, instead
# of relying on the user knowing to run `repair-codegraph` / `codegraph sync`.

CODEGRAPH_INDEX_DB_NAME = "codegraph.db"

# A source file must be newer than the index by more than this margin to count
# as a change. Indexing writes the DB *after* reading sources, so a just-indexed
# file can carry an mtime a hair under the DB's; the tolerance plus coarse
# filesystem mtime granularity (some filesystems round to 1-2s) prevents a
# freshly-built index from being reported stale against its own inputs.
_FRESHNESS_TOLERANCE_SECONDS = 2.0

# Bounds for the non-git filesystem fallback so a huge unindexed monorepo can
# never turn a freshness probe into a multi-second tree crawl. Exceeding either
# bound *without having found drift yet* yields "unknown" (never a false alarm).
_FRESHNESS_MAX_FILES = 20000
_FRESHNESS_TIME_BUDGET_SECONDS = 2.0
_FRESHNESS_SAMPLE_CAP = 8
_FRESHNESS_COUNT_CAP = 50

# Directories the filesystem fallback never descends into: VCS internals, the
# index itself, dependency/build/cache trees. Keeps the scan to actual sources
# and matches what a sane .gitignore would exclude (the git path gets this for
# free via `git status`).
_FRESHNESS_SKIP_DIRS = frozenset(
    {
        ".git",
        ".codegraph",
        ".hg",
        ".svn",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        "dist",
        "build",
        ".next",
        ".nuxt",
        "target",
        ".gradle",
        ".idea",
        ".cache",
        "coverage",
        "vendor",
    }
)


@dataclass
class CodegraphFreshness:
    """Verdict on whether a repo's CodeGraph index matches its current code.

    ``state`` is one of:

    * ``"fresh"``         — index is at or ahead of every source file/commit.
    * ``"stale"``         — at least one source file or commit post-dates it.
    * ``"unknown"``       — couldn't determine cheaply (huge tree, probe error).
    * ``"no_index"``      — ``.codegraph/`` exists but holds no index DB yet.
    * ``"uninitialized"`` — the repo has no ``.codegraph/`` at all.

    Only ``"stale"`` should ever drive a user-facing nudge or a self-heal:
    ``"unknown"`` deliberately stays quiet so a probe that *can't tell* never
    cries wolf.
    """

    state: str
    reason: str = ""
    changed_count: int = 0
    changed_count_capped: bool = False
    changed_sample: list[str] = field(default_factory=list)
    commits_since_index: Optional[int] = None
    index_mtime: Optional[float] = None

    @property
    def is_stale(self) -> bool:
        return self.state == "stale"

    def _file_phrase(self) -> str:
        suffix = "+" if self.changed_count_capped else ""
        unit = "file" if (self.changed_count == 1 and not self.changed_count_capped) else "files"
        return f"{self.changed_count}{suffix} {unit}"

    def warning_text(self) -> Optional[str]:
        """One-line, actionable staleness banner — or None when not stale."""
        if self.state != "stale":
            return None
        drivers: list[str] = []
        if self.changed_count:
            drivers.append(f"{self._file_phrase()} changed in the working tree")
        if self.commits_since_index:
            plural = "s" if self.commits_since_index != 1 else ""
            drivers.append(f"{self.commits_since_index} commit{plural} since index")
        if not drivers:
            drivers.append("the working tree moved since the index was built")
        text = (
            "CodeGraph index is STALE — "
            + "; ".join(drivers)
            + ". Results may miss recent code. Refresh with "
            "`python -m puppetmaster codegraph sync` "
            "(Puppetmaster auto-syncs in the background when enabled)."
        )
        if self.changed_sample:
            text += " Recently changed: " + ", ".join(self.changed_sample[:5]) + "."
        return text

    def to_payload(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "stale": self.is_stale,
            "reason": self.reason,
            "changed_count": self.changed_count,
            "changed_count_capped": self.changed_count_capped,
            "changed_sample": list(self.changed_sample),
            "commits_since_index": self.commits_since_index,
        }


def codegraph_index_mtime(cwd: Union[Path, str, None]) -> Optional[float]:
    """Return the modification time of the repo's CodeGraph index, or None.

    Prefers the canonical ``.codegraph/codegraph.db``; if a future CodeGraph
    renames it, falls back to the newest mtime among index artifacts so the
    "cut line" still tracks the last build. Returns None when no index file
    can be found (caller maps that to ``no_index``)."""
    if not cwd:
        return None
    root = Path(cwd) / ".codegraph"
    db = root / CODEGRAPH_INDEX_DB_NAME
    try:
        if db.is_file():
            return db.stat().st_mtime
    except OSError:
        pass
    newest: Optional[float] = None
    try:
        for entry in root.rglob("*"):
            name = entry.name
            if name.endswith(".lock") or name.endswith(".tmp"):
                continue
            try:
                if entry.is_file():
                    mtime = entry.stat().st_mtime
                    if newest is None or mtime > newest:
                        newest = mtime
            except OSError:
                continue
    except OSError:
        return None
    return newest


def _run_git(
    cwd: Union[Path, str], git_args: list[str], *, timeout: float = 5.0
) -> Optional[str]:
    """Run a git subcommand in ``cwd``; return stdout or None on any failure."""
    git = shutil.which("git")
    if not git:
        return None
    try:
        completed = _run_cli(
            [git, "-C", str(cwd), *git_args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout


_CENSUS_FILE_LIMIT = 100
_CENSUS_WALK_CAP = 2000


def repo_file_census(
    cwd: Union[Path, str, None],
    *,
    limit: int = _CENSUS_FILE_LIMIT,
) -> tuple[list[str], int]:
    """Bounded, ground-truth listing of files in a worker's working directory.

    Returns ``(sample, total)`` — a sorted sample of at most ``limit``
    repo-relative paths and the full file count. Never raises: an
    unreadable/missing directory yields ``([], 0)``.

    This is the anti-hallucination ground truth behind the analyze-prompt
    census — the cheapest, earliest analyze worker was asserting "the repository
    is empty" at full confidence when files plainly existed.

    Uses a bounded ``os.walk`` (never spawns a subprocess) that skips the same
    VCS/build/cache directories CodeGraph freshness ignores, plus every hidden
    directory, so the listing is real source rather than tooling noise.
    """
    if not cwd:
        return [], 0
    root = Path(cwd)
    if not root.is_dir():
        return [], 0
    files = _census_walk_files(root)
    files.sort()
    return files[:limit], len(files)


def _census_walk_files(root: Path) -> list[str]:
    """Bounded filesystem walk skipping VCS/build/cache dirs. Never raises."""
    found: list[str] = []
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            # Hidden directories hold tool state (.pm-jobs, .puppetmaster, ...);
            # sorted first, they crowded real source out of the sample.
            dirnames[:] = [d for d in dirnames if d not in _FRESHNESS_SKIP_DIRS and not d.startswith(".")]
            for name in filenames:
                found.append(os.path.relpath(os.path.join(dirpath, name), root))
                if len(found) >= _CENSUS_WALK_CAP:
                    return found
    except OSError:
        return found
    return found


_GIT_QUOTE_ESCAPES = {
    "a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92,
}


def _git_unquote(text: str) -> tuple[str, int]:
    """Decode a git C-quoted path at the start of ``text``.

    Returns the decoded path and the index just past the closing quote.
    Git emits non-ASCII bytes as octal escapes, so they are gathered as bytes
    and decoded as UTF-8 together.
    """
    out = bytearray()
    i = 1
    while i < len(text):
        ch = text[i]
        if ch == '"':
            return out.decode("utf-8", "surrogateescape"), i + 1
        if ch == "\\" and i + 1 < len(text):
            nxt = text[i + 1]
            octal = text[i + 1:i + 4]
            if len(octal) == 3 and all(c in "01234567" for c in octal):
                out.append(int(octal, 8) & 0xFF)
                i += 4
                continue
            if nxt in _GIT_QUOTE_ESCAPES:
                out.append(_GIT_QUOTE_ESCAPES[nxt])
                i += 2
                continue
        out.extend(ch.encode("utf-8", "surrogateescape"))
        i += 1
    return out.decode("utf-8", "surrogateescape"), len(text)


def _porcelain_path(line: str) -> Optional[str]:
    """Extract the path from a `git status --porcelain` line (dest on rename)."""
    if len(line) < 4:
        return None
    rest = line[3:]
    if rest.startswith('"'):
        # A quoted source may itself contain " -> ", so skip past its closing
        # quote before looking for the rename arrow.
        src, end = _git_unquote(rest)
        if not rest[end:].startswith(" -> "):
            return src or None
        rest = rest[end + 4:]
    elif " -> " in rest:
        rest = rest.split(" -> ", 1)[1]
    # No strip: the path starts at a fixed column, and git does not quote a
    # name that only has a space at its start or its end.
    if len(rest) >= 2 and rest[0] == '"' and rest[-1] == '"':
        rest = _git_unquote(rest)[0]
    return rest or None


def _git_changes_since(
    cwd: Union[Path, str], index_mtime: float, tolerance: float
) -> Optional[tuple[list[str], int, bool, Optional[int]]]:
    """Find working-tree + commit drift past ``index_mtime`` using git.

    Returns ``(sample, count, capped, commits_since)`` or None when ``cwd`` is
    not a usable git work tree (caller then falls back to a filesystem scan).
    Cheap by construction: `git status` only enumerates *changed* files, and a
    single `git log` settles the commit side."""
    top = _run_git(cwd, ["rev-parse", "--show-toplevel"])
    if not top or not top.strip():
        return None

    cutoff = index_mtime + tolerance
    sample: list[str] = []
    count = 0
    capped = False

    porcelain = _run_git(cwd, ["status", "--porcelain", "--untracked-files=all", "--", "."])
    if porcelain:
        for line in porcelain.splitlines():
            if not line.strip():
                continue
            rel = _porcelain_path(line)
            if not rel or ".codegraph" in rel.split("/"):
                continue
            try:
                # The paths start at the top of the work tree, not at ``cwd``.
                mtime = (Path(top.rstrip("\n")) / rel).stat().st_mtime
            except OSError:
                # Deleted/renamed-away path the index hasn't seen is still drift,
                # but we can't mtime-confirm it — count it as changed.
                mtime = cutoff + 1
            if mtime > cutoff:
                count += 1
                if len(sample) < _FRESHNESS_SAMPLE_CAP:
                    sample.append(rel)
                if count >= _FRESHNESS_COUNT_CAP:
                    capped = True
                    break

    commits_since: Optional[int] = None
    head_ct = _run_git(cwd, ["log", "-1", "--format=%ct"])
    if head_ct and head_ct.strip().isdigit() and float(head_ct.strip()) > cutoff:
        commits_since = 1  # HEAD itself post-dates the index; at least one.
        since_iso = datetime.datetime.fromtimestamp(cutoff).strftime(
            "%Y-%m-%dT%H:%M:%S"
        )
        rev = _run_git(cwd, ["rev-list", "--count", f"--since={since_iso}", "HEAD"])
        if rev and rev.strip().isdigit():
            counted = int(rev.strip())
            if counted > 0:
                commits_since = counted

    return sample, count, capped, commits_since


def _walk_changes_since(
    cwd: Union[Path, str], index_mtime: float, tolerance: float
) -> tuple[str, list[str], int, bool]:
    """Bounded filesystem mtime scan for non-git workspaces.

    Returns ``(state, sample, count, capped)`` where state is fresh/stale/
    unknown. Honors a file-count and wall-clock budget: if it runs out before
    finishing *and has found no drift*, it returns ``unknown`` rather than a
    false ``fresh``."""
    cutoff = index_mtime + tolerance
    root = Path(cwd)
    sample: list[str] = []
    count = 0
    scanned = 0
    deadline = time.monotonic() + _FRESHNESS_TIME_BUDGET_SECONDS

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _FRESHNESS_SKIP_DIRS]
        for filename in filenames:
            scanned += 1
            if scanned > _FRESHNESS_MAX_FILES or time.monotonic() > deadline:
                if count > 0:
                    return "stale", sample, count, True
                return "unknown", sample, count, False
            file_path = Path(dirpath) / filename
            try:
                mtime = file_path.stat().st_mtime
            except OSError:
                continue
            if mtime > cutoff:
                count += 1
                if len(sample) < _FRESHNESS_SAMPLE_CAP:
                    try:
                        sample.append(str(file_path.relative_to(root)))
                    except ValueError:
                        sample.append(filename)
                if count >= _FRESHNESS_COUNT_CAP:
                    return "stale", sample, count, True

    return ("stale" if count > 0 else "fresh"), sample, count, False


def codegraph_freshness(
    cwd: Union[Path, str, None],
    *,
    tolerance_seconds: float = _FRESHNESS_TOLERANCE_SECONDS,
) -> CodegraphFreshness:
    """Decide whether the repo's CodeGraph index reflects its current code.

    Never raises — every failure mode degrades to ``unknown``/``uninitialized``
    so callers can probe on hot paths without guarding. Git-aware (precise and
    cheap) with a bounded filesystem fallback for non-git trees."""
    if not cwd or not codegraph_initialized(cwd):
        return CodegraphFreshness(
            state="uninitialized", reason="no CodeGraph index of this workspace"
        )
    index_mtime = codegraph_index_mtime(cwd)
    if index_mtime is None:
        return CodegraphFreshness(
            state="no_index",
            reason=".codegraph/ exists but has no index database yet",
        )

    try:
        git_result = _git_changes_since(cwd, index_mtime, tolerance_seconds)
    except Exception:
        git_result = None

    if git_result is not None:
        sample, count, capped, commits_since = git_result
        if count > 0 or commits_since:
            return CodegraphFreshness(
                state="stale",
                reason="working tree or commits changed since the last index (git)",
                changed_count=count,
                changed_count_capped=capped,
                changed_sample=sample,
                commits_since_index=commits_since,
                index_mtime=index_mtime,
            )
        return CodegraphFreshness(
            state="fresh",
            reason="index at or ahead of HEAD and the working tree (git)",
            index_mtime=index_mtime,
        )

    try:
        state, sample, count, capped = _walk_changes_since(
            cwd, index_mtime, tolerance_seconds
        )
    except Exception:
        return CodegraphFreshness(
            state="unknown",
            reason="freshness probe failed",
            index_mtime=index_mtime,
        )
    reason = {
        "stale": "files modified since the last index (filesystem scan)",
        "fresh": "no files newer than the index (filesystem scan)",
        "unknown": "workspace too large to scan within budget",
    }.get(state, "")
    return CodegraphFreshness(
        state=state,
        reason=reason,
        changed_count=count,
        changed_count_capped=capped,
        changed_sample=sample,
        index_mtime=index_mtime,
    )


# --- Background self-heal (auto-sync) ---------------------------------------
#
# When a query/worker path observes a stale index, we kick a re-index in the
# background so the *next* call gets fresh data — without blocking this one and
# without the user having to know `codegraph sync` exists. Deduped per repo
# with a cooldown so a burst of stale queries can't spawn a herd of indexers,
# and it cleanly no-ops when an indexer is already holding the per-repo lock.

_AUTOSYNC_LOCK = threading.Lock()
_AUTOSYNC_COOLDOWN_SECONDS = 120.0
_AUTOSYNC_STATE: dict[str, float] = {}


def reset_codegraph_autosync_state() -> None:
    """Clear the per-repo autosync dedup bookkeeping (used by tests)."""
    with _AUTOSYNC_LOCK:
        _AUTOSYNC_STATE.clear()


def codegraph_autosync_enabled() -> bool:
    """Auto-sync is on by default; opt out with PUPPETMASTER_CODEGRAPH_AUTOSYNC=0."""
    return os.environ.get(
        "PUPPETMASTER_CODEGRAPH_AUTOSYNC", "1"
    ).strip().lower() not in ("0", "false", "no", "off")


def _claim_autosync(repo_key: str) -> bool:
    """True for the first caller per repo per cooldown window; False otherwise."""
    with _AUTOSYNC_LOCK:
        now = time.monotonic()
        last = _AUTOSYNC_STATE.get(repo_key, 0.0)
        if last and now - last < _AUTOSYNC_COOLDOWN_SECONDS:
            return False
        _AUTOSYNC_STATE[repo_key] = now
        return True


def maybe_autosync_codegraph(
    cwd: Union[Path, str, None],
    freshness: Optional[CodegraphFreshness] = None,
) -> Optional[dict[str, Any]]:
    """Best-effort background re-index when the index is stale.

    Never raises, never blocks. Returns a small dict describing the action
    (spawned/skipped/error) for observability, or None when disabled or not
    applicable."""
    if not codegraph_autosync_enabled():
        return None
    if not cwd or not codegraph_initialized(cwd):
        return None
    if freshness is None:
        try:
            freshness = codegraph_freshness(cwd)
        except Exception:
            return None
    if not freshness.is_stale:
        return None
    try:
        repo_key = str(Path(cwd).expanduser().resolve())
    except OSError:
        repo_key = str(cwd)
    if not _claim_autosync(repo_key):
        return {"ok": True, "action": "skipped", "reason": "within autosync cooldown"}
    return _spawn_codegraph_autosync(cwd)


def _spawn_codegraph_autosync(cwd: Union[Path, str]) -> dict[str, Any]:
    """Launch a detached `codegraph index` re-sync, guarded by the repo lock."""
    # The runner resolves its target from its own cwd, so a relative path
    # would name <cwd>/<cwd>. The lock key is the resolved path too.
    cwd = Path(cwd).expanduser().resolve()
    if not codegraph_available():
        return {"ok": False, "action": "skipped", "reason": "codegraph unavailable"}
    try:
        # codegraph_lock_path makes the lock directory, which can fail.
        lock_path = codegraph_lock_path(cwd)
        lock = acquire_codegraph_lock(lock_path=lock_path)
    except CodegraphLockBusy:
        # An indexer is already running for this repo — the self-heal we'd
        # trigger is effectively already underway.
        return {"ok": True, "action": "skipped", "reason": "indexer already running"}
    except Exception as exc:
        return {"ok": False, "action": "error", "reason": f"lock error: {exc}"}
    # We only acquired the lock to validate availability; the launched process
    # re-acquires and holds it for its lifetime.
    lock.release()

    launcher = module_argv("puppetmaster.codegraph_index_runner", str(cwd), str(lock_path))
    try:
        subprocess.Popen(
            launcher,
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except (OSError, ValueError) as exc:
        return {"ok": False, "action": "error", "reason": str(exc)}
    return {"ok": True, "action": "spawned", "lock_path": str(lock_path)}
