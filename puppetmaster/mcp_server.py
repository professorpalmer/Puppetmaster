from __future__ import annotations

import concurrent.futures
import json
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from puppetmaster.budget import budget_cli_flags, budget_policy_from_inputs, budget_schema_properties
from puppetmaster.child_python import module_argv
from puppetmaster.codegraph import (
    CODEGRAPH_MISSING_HINT,
    CODEGRAPH_NATIVE_SQLITE_HINT,
    CODEGRAPH_NOT_INITIALIZED_HINT,
    CodegraphLockBusy,
    acquire_codegraph_lock,
    codegraph_affected,
    codegraph_available,
    codegraph_context_command,
    codegraph_files_listing,
    codegraph_freshness,
    codegraph_init_command,
    codegraph_lock_path,
    codegraph_native_sqlite_broken,
    codegraph_query,
    codegraph_status_command,
    foreign_index_root,
    maybe_autosync_codegraph,
)
from puppetmaster.codegraph_repair import repair_codegraph_sqlite
from puppetmaster.fs_permissions import write_private_text
from puppetmaster.mcp_registry import (
    HeartbeatThread,
    deregister as registry_deregister,
    installed_puppetmaster_version,
    kill_stale as registry_kill_stale,
    kill_selected as registry_kill_selected,
    list_entries as registry_list_entries,
    prune_dead as registry_prune_dead,
    record_activity as registry_record_activity,
    register as registry_register,
    summarize as registry_summarize,
)
from puppetmaster.run_id import reserve_run_logs
from puppetmaster.state import resolve_state_dir, state_identity
from puppetmaster.workspace_scope import (
    bind_workspace_scope,
    classify_scope_kind,
)
from puppetmaster.state_health import diagnose_state_dir, short_warning
from puppetmaster.store_factory import create_store
from puppetmaster.swarm_launch import (
    EARLY_JOB_ID_TIMEOUT_SECONDS,
    SWARM_ANALYSIS_ADAPTERS,
    wait_for_job_id,
)
from puppetmaster.update_check import pypi_update_note, version_is_newer
from puppetmaster.worker_fence import nested_start_blocked
from puppetmaster.cli.commands_jobs import AWAIT_SUMMARY_MODES, await_summary_mode
from puppetmaster.cli.helpers import (
    allowed_model_ids_from_mapping,
    allowed_model_ids_list_from_mapping,
    append_allowed_models_cli_flags,
)

# Snapshot the version this server process loaded at startup. A long-lived stdio
# MCP server keeps these modules in memory; an in-place `pip install -U` changes
# what's on disk but cannot reload us, so this constant stays the running value
# while `installed_puppetmaster_version()` reflects the disk. Comparing them is
# how we turn silent staleness into a visible per-call nudge.
from puppetmaster import __version__ as _SERVER_RUNNING_VERSION


JsonObject = dict[str, Any]

# Detached job/index launchers spawned with ``start_new_session=True``. The
# request path returns the moment a launcher reports its job id, so nothing
# inline ever waits on these children. Without an out-of-band reaper, each one
# becomes a ``<defunct>`` zombie parented to this server the instant it exits —
# an unbounded leak that, over a long Cursor session, can exhaust the PID table.
# ``_ASYNC_PROCESSES_LOCK`` guards the list because tool handlers append from
# pool threads while the reaper thread sweeps it.
ASYNC_PROCESSES: list[subprocess.Popen] = []
_ASYNC_PROCESSES_LOCK = threading.Lock()
_DEFAULT_REAP_INTERVAL_SECONDS = 15.0

# The JSON-RPC frame stream. ``main()`` calls ``_isolate_protocol_stdout`` to
# dup the real stdout fd into ``_PROTOCOL_STREAM`` and repoint fd 1 at stderr.
# From then on, only frame writes reach the MCP client; a stray ``print()``
# anywhere in this process (or in a child that inherits fd 1) lands in stderr
# instead. That distinction is load-bearing for OpenAI Codex: its rmcp client
# treats the first non-JSON-RPC byte on the pipe as a fatal transport error
# and never reconnects, while Cursor's client just skips unparseable lines.
# Outside ``main()`` (unit tests calling handlers directly) the stream stays
# None and frame writes fall back to ``sys.stdout``.
_PROTOCOL_STREAM: Optional[Any] = None


def _protocol_stream() -> Any:
    return _PROTOCOL_STREAM if _PROTOCOL_STREAM is not None else sys.stdout


def _isolate_protocol_stdout() -> None:
    """Reserve the real stdout for JSON-RPC frames; divert fd 1 to stderr.

    Best-effort: if the dup dance fails (exotic hosts, closed fds), keep
    serving on ``sys.stdout`` exactly as before rather than refusing to start.
    """
    global _PROTOCOL_STREAM
    if _PROTOCOL_STREAM is not None:
        return
    try:
        protocol_fd = os.dup(sys.stdout.fileno())
        stream = os.fdopen(protocol_fd, "w", encoding="utf-8", newline="\n")
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    except (OSError, ValueError) as exc:
        print(
            f"puppetmaster-mcp: stdout isolation unavailable ({exc}); "
            "stray prints may corrupt the protocol stream under Codex.",
            file=sys.stderr,
        )
        return
    _PROTOCOL_STREAM = stream


# Concurrency primitives for the stdio loop.
#
# The original implementation ran tools synchronously on the same thread
# that read stdin, so any long-running handler (most painfully
# `puppetmaster_codegraph_init(index=true)` with its 600-second timeout)
# blocked every subsequent JSON-RPC message. Cursor's agent would treat
# that frozen stdio pipe as a dead transport and surface
# "Tool execution error. Not connected" even though the server process
# was alive and the underlying swarm/index job was still making progress.
#
# We now dispatch every incoming message to a worker thread. Each thread
# writes its response under a shared stdout lock so JSON-RPC frames stay
# whole. JSON-RPC over stdio does not require responses to be returned
# in request order — every response carries the original `id` — so
# concurrent handling is correct as long as we don't interleave bytes.
_STDOUT_LOCK = threading.Lock()
_DEFAULT_WORKER_COUNT = 8

# Tool-call keepalive defaults. The v0.5.0 thread pool fix kept the stdin
# loop responsive, but Cursor's MCP client appears to treat a stdio pipe
# with no bytes flowing during a single long-running tool call as a dead
# transport — at which point it closes the pipe and surfaces
# "Tool execution error. Not connected" even though the server is alive.
# We defeat that heuristic by emitting a JSON-RPC ``notifications/message``
# every N seconds while a tool is still running. The notification is a
# debug-level log that clients are free to ignore; the point is that any
# bytes flowing through stdio keep the transport alive.
_DEFAULT_KEEPALIVE_AFTER_SECONDS = 5.0
_DEFAULT_KEEPALIVE_INTERVAL_SECONDS = 10.0

# Input-staleness self-termination defaults. Cursor's MCP "lease" lifecycle
# can re-create a logical client without killing the previous Python
# server process, so we accumulate orphan servers across lease cycles.
# Each orphan still holds open SQLite handles and competes for the
# CodeGraph indexer lock. We close that loop by self-terminating any
# server that has not received an inbound JSON-RPC message in
# ``_DEFAULT_INPUT_STALE_SECONDS`` AND currently has zero in-flight tool
# calls. Active sessions are unaffected; only true orphans reap.
#
# Idle reaping is HOST-GATED: it only solves a Cursor problem, and only
# Cursor transparently respawns a reaped server on the next call. Claude
# Code and Codex mark the connection failed and stay dead until the user
# restarts their session (field reports: Codex "Transport closed", Claude
# Code "Connection status failed for some reason" after an idle gap). On
# those hosts — and on unknown hosts — a leaked-but-alive server is far
# cheaper than a dead transport, so idle reaping stays off. True orphans
# on every host are still caught by the parent-death check, which fires
# when this process is reparented to init because the spawning host died.
_DEFAULT_INPUT_STALE_SECONDS = 600.0  # 10 minutes
_DEFAULT_INPUT_STALE_CHECK_SECONDS = 30.0

# Idle MCP-pipe keepalive defaults. The v0.5.3 tool-call keepalive
# keeps bytes flowing during long handler executions, but the stdio
# pipe still goes silent between tool calls. Some Cursor builds appear
# to close MCP transports they consider "inactive", manifesting to the
# agent as a sudden `Tool execution error. Not connected` on a
# previously healthy session. v0.5.5 adds a server-wide idle ping that
# emits a small `notifications/message` every ~25s when no traffic has
# moved either direction for a while. Cost: ~150 bytes per ping; total
# bandwidth per hour ≈ 22 KB. Disabled with PUPPETMASTER_MCP_IDLE_KEEPALIVE_DISABLED.
_DEFAULT_IDLE_KEEPALIVE_INTERVAL_SECONDS = 25.0

# Maximum seconds any single tool handler may *block* the MCP turn.
#
# Cursor's MCP client tolerates arbitrarily long tool calls as long as
# bytes keep flowing (the keepalive above). OpenAI Codex does NOT: its
# MCP client enforces a hard per-tool `tool_timeout_sec` (default 60s)
# that cancels the request regardless of progress/log notifications. A
# long-poll handler (`live_artifacts_follow`, `await_job`) that the
# caller asked to block for, say, 300s therefore reads as a dead tool on
# Codex even though the swarm is healthy — the exact "can't keep
# puppetmaster alive" symptom.
#
# We make long-poll handlers Codex-safe by capping their effective block
# to this budget, which sits comfortably under Codex's 60s default with
# margin for import/serialization overhead. The follow/await tools are
# *designed* to be re-called (they return `next_cursor` / `timed_out`),
# so capping just turns one 300s block into a sequence of short polls —
# the push-feeling stream still works, and it now works everywhere. The
# response is stamped `capped: true` whenever the requested block was
# shortened so callers (and tests) can see it happened. Tune or disable
# with PUPPETMASTER_MCP_MAX_BLOCK_SECONDS (0 = no cap).
_DEFAULT_MAX_BLOCK_SECONDS = 45.0

# Module-level state for stdin-liveness tracking. Initialized at startup
# by ``main()`` and mutated by the stdin reader + tool-call dispatcher.
_INPUT_STATE_LOCK = threading.Lock()
_LAST_INBOUND_MESSAGE_AT = time.time()
_ACTIVE_TOOL_CALLS = 0
_REGISTRY_ACTIVITY_PATH: Optional[Path] = None
_SHUTDOWN_REQUESTED = threading.Event()

# Client identity from the MCP `initialize` handshake (params.clientInfo).
# Codex sends ``{"name": "codex-mcp-client", "title": "Codex", ...}``; Cursor
# and Claude Code send their own names. This is the reliable, in-protocol way
# to know which host is driving us — Codex scrubs ``CODEX_*`` env vars from the
# MCP server it spawns, so env sniffing alone misses it.
_CLIENT_INFO: dict = {}


def _reap_async_processes_locked() -> int:
    """Poll every tracked launcher and drop the ones that have exited.

    ``Popen.poll()`` waitpid-reaps an exited child, clearing its zombie slot.
    The caller must hold ``_ASYNC_PROCESSES_LOCK``. Returns the count reaped.
    """
    survivors: list[subprocess.Popen] = []
    reaped = 0
    for process in ASYNC_PROCESSES:
        try:
            exited = process.poll() is not None
        except Exception:
            # A process we can no longer query is not worth tracking; treat it
            # as gone rather than holding a reference that never clears.
            exited = True
        if exited:
            reaped += 1
        else:
            survivors.append(process)
    ASYNC_PROCESSES[:] = survivors
    return reaped


def _reap_async_processes() -> int:
    with _ASYNC_PROCESSES_LOCK:
        return _reap_async_processes_locked()


def _track_async_process(process: subprocess.Popen) -> None:
    """Register a detached launcher for reaping.

    Sweeps already-exited launchers in the same critical section so a burst of
    short jobs can't pile up zombies between reaper ticks.
    """
    with _ASYNC_PROCESSES_LOCK:
        ASYNC_PROCESSES.append(process)
        _reap_async_processes_locked()


def _resolve_reap_interval() -> float:
    raw = os.environ.get("PUPPETMASTER_MCP_REAP_INTERVAL_SECONDS")
    if not raw:
        return _DEFAULT_REAP_INTERVAL_SECONDS
    try:
        return max(1.0, float(raw))
    except ValueError:
        return _DEFAULT_REAP_INTERVAL_SECONDS


class _AsyncProcessReaper(threading.Thread):
    """Daemon thread that waitpid-reaps detached job/index launchers.

    Each async job and codegraph index is spawned as a detached child and the
    request path returns immediately, so nothing inline waits on them. On exit
    they become ``<defunct>`` zombies parented to this server. This thread
    sweeps the tracked set on a fixed interval (and once more on shutdown) so
    exited launchers are reaped instead of accumulating.
    """

    def __init__(self, interval_seconds: float = _DEFAULT_REAP_INTERVAL_SECONDS) -> None:
        super().__init__(daemon=True, name="puppetmaster-mcp-process-reaper")
        self._interval = max(1.0, interval_seconds)
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()
        # A final sweep so a launcher that finished during shutdown doesn't
        # outlive us as a zombie handed back to init.
        try:
            _reap_async_processes()
        except (OSError, ChildProcessError):
            pass

    def run(self) -> None:  # pragma: no cover - timing covered via direct tests
        while not self._stop.wait(self._interval):
            try:
                _reap_async_processes()
            except (OSError, ChildProcessError):
                pass


def _resolve_worker_count() -> int:
    raw = os.environ.get("PUPPETMASTER_MCP_WORKERS")
    if not raw:
        return _DEFAULT_WORKER_COUNT
    try:
        value = int(raw)
    except ValueError:
        return _DEFAULT_WORKER_COUNT
    return max(1, min(value, 64))


def _resolve_keepalive_seconds(env_key: str, default: float) -> float:
    raw = os.environ.get(env_key)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return max(0.5, value)


def _keepalive_disabled() -> bool:
    raw = os.environ.get("PUPPETMASTER_MCP_KEEPALIVE_DISABLED")
    if raw is None:
        return False
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _extract_progress_token(params: Any) -> Any:
    """Pull ``params._meta.progressToken`` from a ``tools/call`` request.

    Per the MCP spec a client opts into progress notifications by sending a
    ``progressToken`` (string or integer) inside ``params._meta``. When the
    client omits it we return ``None`` and the keepalive sends no progress
    frames — only clients that asked for progress receive it.
    """
    if not isinstance(params, dict):
        return None
    meta = params.get("_meta")
    if not isinstance(meta, dict):
        return None
    return meta.get("progressToken")


def _write_protocol_message(message: JsonObject) -> bool:
    """Serialize and atomically write one JSON-RPC frame to the client.

    Returns False when the pipe is gone (BrokenPipeError or general OSError),
    allowing worker and keepalive threads to finish without leaking an
    unobserved exception through their Future. All protocol frames use this
    function so the shared lock prevents byte interleaving.
    """
    serialized = json.dumps(message) + "\n"
    try:
        with _STDOUT_LOCK:
            stream = _protocol_stream()
            stream.write(serialized)
            stream.flush()
    except (BrokenPipeError, OSError):
        _SHUTDOWN_REQUESTED.set()
        return False
    return True


def _emit_notification(notification: JsonObject) -> bool:
    """Write a JSON-RPC notification through the shared protocol writer."""
    return _write_protocol_message(notification)


class _ToolCallKeepalive:
    """Emit periodic JSON-RPC log notifications while a tool call is in flight.

    Lifecycle: caller constructs, calls :meth:`start`, runs the handler,
    then calls :meth:`stop` (or relies on the daemon thread reaping with
    the process). The background thread waits ``start_after_seconds``
    before emitting anything — short calls never produce keepalive
    traffic — then emits one notification per ``interval_seconds`` until
    stop is signalled or the pipe is closed.

    Two complementary signals are emitted each tick:

    * ``notifications/message`` (debug level) — a transport-liveness ping
      that Cursor's client treats as "the pipe is alive". Always sent.
    * ``notifications/progress`` — the MCP-spec mechanism for telling a
      client a specific in-flight request is still making progress. Only
      sent when the originating ``tools/call`` supplied a
      ``params._meta.progressToken``. Spec-compliant clients (OpenAI
      Codex/rmcp among them) use this to keep a long call from tripping
      their hard per-tool timeout — the gap that made Codex read healthy
      swarms as a dead tool. Cursor ignores it; Codex needs it.

    Both intentionally carry no ``id`` field so clients don't try to match
    them against an outstanding request.
    """

    def __init__(
        self,
        *,
        tool_name: str,
        request_id: Any,
        progress_token: Any = None,
        interval_seconds: Optional[float] = None,
        start_after_seconds: Optional[float] = None,
        emitter: Callable[[JsonObject], bool] = _emit_notification,
    ) -> None:
        self._tool_name = tool_name or "unknown"
        self._request_id = request_id
        self._progress_token = progress_token
        self._interval = (
            interval_seconds
            if interval_seconds is not None
            else _resolve_keepalive_seconds(
                "PUPPETMASTER_MCP_KEEPALIVE_INTERVAL_SECONDS",
                _DEFAULT_KEEPALIVE_INTERVAL_SECONDS,
            )
        )
        self._start_after = (
            start_after_seconds
            if start_after_seconds is not None
            else _resolve_keepalive_seconds(
                "PUPPETMASTER_MCP_KEEPALIVE_AFTER_SECONDS",
                _DEFAULT_KEEPALIVE_AFTER_SECONDS,
            )
        )
        self._emit = emitter
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run,
            daemon=True,
            name=f"pm-mcp-keepalive-{self._tool_name}",
        )
        self._emitted = 0

    @property
    def emitted_count(self) -> int:
        """How many keepalive notifications have actually been written."""
        return self._emitted

    def start(self) -> None:
        self._thread.start()

    def stop(self, *, wait: bool = False) -> None:
        self._stop.set()
        if wait:
            self._thread.join(timeout=2.0)

    def _run(self) -> None:
        if self._stop.wait(self._start_after):
            return
        elapsed = self._start_after
        while True:
            if not self._safe_emit(elapsed):
                return
            if self._stop.wait(self._interval):
                return
            elapsed += self._interval

    def _safe_emit(self, elapsed: float) -> bool:
        if self._stop.is_set():
            return False
        message = {
            "jsonrpc": "2.0",
            "method": "notifications/message",
            "params": {
                "level": "debug",
                "logger": "puppetmaster",
                "data": {
                    "kind": "tool_call_progress",
                    "tool": self._tool_name,
                    "request_id": self._request_id,
                    "elapsed_seconds": round(elapsed, 1),
                    "message": (
                        f"Puppetmaster tool '{self._tool_name}' still running "
                        f"({elapsed:.0f}s elapsed)"
                    ),
                },
            },
        }
        ok = self._emit(message)
        if not ok:
            return False
        self._emitted += 1
        # Spec-compliant progress for clients (Codex) that reset their
        # per-tool timeout on it. `progress` must strictly increase; we use
        # elapsed seconds and omit `total` because the duration is unknown.
        if self._progress_token is not None and not self._stop.is_set():
            progress = {
                "jsonrpc": "2.0",
                "method": "notifications/progress",
                "params": {
                    "progressToken": self._progress_token,
                    # MCP requires `progress` to strictly increase per token.
                    # `elapsed` grows by `interval` each tick; round only enough
                    # to drop float noise while preserving monotonicity.
                    "progress": round(elapsed, 3),
                    "message": (
                        f"Puppetmaster '{self._tool_name}' running "
                        f"({elapsed:.0f}s)"
                    ),
                },
            }
            self._emit(progress)
        return True


def _input_staleness_disabled() -> bool:
    raw = os.environ.get("PUPPETMASTER_MCP_INPUT_STALE_DISABLED")
    if raw is None:
        return False
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _input_staleness_forced() -> bool:
    """``PUPPETMASTER_MCP_INPUT_STALE_FORCED=1`` re-enables idle reaping on
    hosts that don't transparently respawn (for users who'd rather restart
    their session than carry an idle server)."""
    raw = os.environ.get("PUPPETMASTER_MCP_INPUT_STALE_FORCED")
    if raw is None:
        return False
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _host_transparently_respawns(env: Optional[dict] = None) -> bool:
    """True when the spawning host respawns a reaped MCP server on demand.

    Only Cursor does — its lease lifecycle both creates the orphan-server
    problem the idle reaper exists for and transparently respawns the server
    on the next tool call. Claude Code (``CLAUDECODE`` /
    ``CLAUDE_CODE_ENTRYPOINT``) and Codex mark the connection failed and stay
    dead, so an idle reap turns into a user-visible outage on those hosts.
    Detection is deliberately biased toward "no": any Claude/Codex marker
    wins over Cursor markers, and an unrecognized host never idle-reaps.
    """
    environ = env if env is not None else dict(os.environ)
    if environ.get("CLAUDECODE") or environ.get("CLAUDE_CODE_ENTRYPOINT"):
        return False
    if any(key.startswith("CODEX_") for key in environ):
        return False
    return any(key.startswith("CURSOR_") for key in environ)


def _client_is_codex(client_info: Optional[dict] = None) -> bool:
    """True when the MCP `initialize` handshake identifies the client as Codex.

    Codex's rmcp client sends ``clientInfo = {"name": "codex-mcp-client",
    "title": "Codex", ...}``. This is the reliable signal because Codex spawns
    the MCP server with a scrubbed environment (no ``CODEX_*`` vars), so env
    sniffing on the server side misses it.
    """
    info = client_info if client_info is not None else _CLIENT_INFO
    if not isinstance(info, dict):
        return False
    name = str(info.get("name") or "").lower()
    title = str(info.get("title") or "").lower()
    return "codex" in name or title == "codex"


def _host_enforces_tool_timeout(env: Optional[dict] = None) -> bool:
    """True when the spawning host hard-cancels a tool call after a fixed budget.

    OpenAI Codex (rmcp client) enforces a per-tool ``tool_timeout_sec`` (default
    60s, often 300s) and — unlike Cursor — does NOT reset it on our progress/log
    keepalives, because Codex never sends a ``progressToken`` for us to address
    progress to. A synchronous worker verb (cursor/claude/codex/openai
    review/plan/implement) routinely runs for minutes, so under Codex it gets
    cancelled mid-run and a healthy job reads as a failed tool.

    Primary signal is the ``initialize`` clientInfo (Codex identifies itself as
    ``codex-mcp-client``); the ``CODEX_*`` env markers are a fallback used only
    when the handshake identity hasn't been captured yet, so a known non-Codex
    client (Cursor/Claude Code) is never misread from stray env vars. Cursor and
    Claude Code don't impose this hard cap, so they keep inline-result behavior.
    """
    if _CLIENT_INFO:
        return _client_is_codex()
    environ = env if env is not None else dict(os.environ)
    return any(key.startswith("CODEX_") for key in environ)


def _sync_autodetach_disabled(env: Optional[dict] = None) -> bool:
    """``PUPPETMASTER_MCP_SYNC_AUTODETACH=0`` keeps synchronous worker verbs
    blocking inline even on a hard-timeout host — for users who raised their
    Codex ``tool_timeout_sec`` high enough to wait out a full worker run."""
    environ = env if env is not None else os.environ
    raw = environ.get("PUPPETMASTER_MCP_SYNC_AUTODETACH")
    if raw is None:
        return False
    return raw.strip().lower() in {"0", "false", "no", "off"}


def _should_autodetach_worker(args: JsonObject) -> bool:
    """Whether a synchronous worker verb should run async (return a job_id to
    poll) instead of blocking the MCP turn until the host kills the transport.

    Only fires on a host with a hard per-tool timeout (Codex), and only when the
    operator hasn't opted out. A per-call ``autodetach`` arg overrides both."""
    override = args.get("autodetach")
    if isinstance(override, bool):
        return override
    if _sync_autodetach_disabled():
        return False
    return _host_enforces_tool_timeout()


def _resolve_input_stale_seconds(env_key: str, default: float) -> float:
    raw = os.environ.get(env_key)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return max(10.0, value)


def _mark_inbound_message() -> None:
    """Record that a JSON-RPC message arrived on stdin.

    Called from the stdin reader for every parsed line so the
    staleness watcher can tell a live conversation apart from an
    orphan whose Cursor parent has stopped talking to it.
    """
    global _LAST_INBOUND_MESSAGE_AT
    now = time.time()
    with _INPUT_STATE_LOCK:
        _LAST_INBOUND_MESSAGE_AT = now
        registration_path = _REGISTRY_ACTIVITY_PATH
    if registration_path is not None:
        try:
            registry_record_activity(registration_path, inbound_at=now)
        except OSError:
            pass


def _tool_call_started() -> None:
    global _ACTIVE_TOOL_CALLS
    with _INPUT_STATE_LOCK:
        _ACTIVE_TOOL_CALLS += 1
        active_tool_calls = _ACTIVE_TOOL_CALLS
        registration_path = _REGISTRY_ACTIVITY_PATH
    if registration_path is not None:
        try:
            registry_record_activity(registration_path, active_tool_calls=active_tool_calls)
        except OSError:
            pass


def _tool_call_finished() -> None:
    global _ACTIVE_TOOL_CALLS
    with _INPUT_STATE_LOCK:
        _ACTIVE_TOOL_CALLS = max(0, _ACTIVE_TOOL_CALLS - 1)
        active_tool_calls = _ACTIVE_TOOL_CALLS
        registration_path = _REGISTRY_ACTIVITY_PATH
    if registration_path is not None:
        try:
            registry_record_activity(registration_path, active_tool_calls=active_tool_calls)
        except OSError:
            pass


def _input_state_snapshot() -> tuple[float, int]:
    with _INPUT_STATE_LOCK:
        return _LAST_INBOUND_MESSAGE_AT, _ACTIVE_TOOL_CALLS


class _InputStalenessWatcher(threading.Thread):
    """Self-terminate the MCP server when it looks like an orphan.

    Cursor's MCP "lease" lifecycle re-creates a logical client without
    killing the previous Python server process. The old process keeps
    running, holds SQLite handles, and competes for the CodeGraph
    indexer lock. Heartbeat thread can't detect this — heartbeat
    measures Python process liveness, not stdin liveness — so we
    measure inbound JSON-RPC traffic directly.

    All self-reaping is **host-gated** by ``reap_enabled`` (see ``main()``):
    on only — Cursor (or an explicit ``PUPPETMASTER_MCP_INPUT_STALE_FORCED``
    override). The reason is that the only authoritative owner-death signal
    for a stdio server is **stdin EOF**: the host holds the write end of our
    stdin, so when the host dies the pipe closes and the ``for line in
    sys.stdin`` loop in ``main()`` exits cleanly on its own — on every host,
    with no watcher involved. The watcher exists purely to clean up Cursor's
    *lease-cycle orphan*: a server Cursor abandons without closing stdin and
    then transparently respawns on the next call. A false reap there is
    invisible. On Claude Code / Codex a reaped server instead presents as a
    dead transport (Codex "Transport closed") until the user restarts, so on
    those hosts a leaked-but-alive server is far cheaper than a wrong reap —
    the watcher stays out of the way and stdin EOF does the cleanup.

    When reaping is enabled, two signals fire it:

    * **Parent death**: ``getppid() == 1`` — we were reparented to init.
    * **Idle staleness**: no stdin message in ``stale_after_seconds`` and
      zero in-flight tool calls.

    Neither is authoritative on its own. ``getppid() == 1`` in particular is
    a false positive when the host spawns us through an intermediate launcher
    that exits: the launcher's death reparents us to init while the real
    owner is alive and still holding the pipe. That is exactly why the signal
    is gated to respawn-hosts where a wrong reap costs nothing.

    On detection we close stdin, which causes the ``for line in sys.stdin``
    loop in ``main()`` to terminate with EOF. The existing finally
    block then runs cleanly: deregister from the registry, shut down
    the executor, exit. No ``os._exit``, no leaked SQLite handles.
    """

    def __init__(
        self,
        *,
        stale_after_seconds: float,
        check_interval_seconds: float,
        on_shutdown: Callable[[], None],
        reap_enabled: bool = True,
    ) -> None:
        super().__init__(daemon=True, name="puppetmaster-mcp-input-stale-watcher")
        self._stale_after = stale_after_seconds
        self._interval = check_interval_seconds
        self._on_shutdown = on_shutdown
        self._reap_enabled = reap_enabled
        self._stop = threading.Event()
        self._triggered = False

    @property
    def triggered(self) -> bool:
        return self._triggered

    def stop(self) -> None:
        self._stop.set()

    @staticmethod
    def _parent_is_dead() -> bool:
        if os.name != "posix":
            return False  # no reparenting signal on Windows; idle path only
        try:
            return os.getppid() == 1
        except OSError:
            return False

    def _should_reap(self) -> bool:
        # Host-gated: on hosts that surface a reaped server as a dead
        # transport (Codex "Transport closed", Claude Code), never self-reap.
        # Their authoritative owner-death signal is stdin EOF, handled by the
        # main loop — so a server reparented to init by an exiting launcher
        # while the owner is alive must NOT kill itself.
        if not self._reap_enabled:
            return False
        # Live handshake override: ``reap_enabled`` is frozen at startup from
        # env, but Codex scrubs CODEX_* from our env, so a Codex session
        # launched from a Cursor terminal leaks CURSOR_* and is misread as a
        # respawn host. Once the ``initialize`` handshake reveals a Codex
        # client, never self-reap regardless of the startup env guess.
        if _client_is_codex():
            return False
        if self._parent_is_dead():
            return True
        last_msg, active = _input_state_snapshot()
        return (time.time() - last_msg) >= self._stale_after and active == 0

    def run(self) -> None:  # pragma: no cover - exercised via integration tests
        while not self._stop.wait(self._interval):
            if not self._should_reap():
                continue
            self._triggered = True
            _SHUTDOWN_REQUESTED.set()
            try:
                self._on_shutdown()
            except (OSError, RuntimeError):
                pass
            return


def _idle_keepalive_disabled() -> bool:
    raw = os.environ.get("PUPPETMASTER_MCP_IDLE_KEEPALIVE_DISABLED")
    if raw is None:
        return False
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _resolve_idle_keepalive_interval() -> float:
    raw = os.environ.get("PUPPETMASTER_MCP_IDLE_KEEPALIVE_INTERVAL_SECONDS")
    if not raw:
        return _DEFAULT_IDLE_KEEPALIVE_INTERVAL_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return _DEFAULT_IDLE_KEEPALIVE_INTERVAL_SECONDS
    # Refuse intervals shorter than 5s to avoid log spam.
    return max(5.0, value)


def _resolve_max_block_seconds() -> float:
    """The hard ceiling on how long a tool handler may block the MCP turn.

    Returns 0.0 when the cap is disabled (``PUPPETMASTER_MCP_MAX_BLOCK_SECONDS=0``),
    in which case :func:`_capped_block_seconds` is a passthrough. A malformed
    value falls back to the default rather than removing the protection.
    """
    raw = os.environ.get("PUPPETMASTER_MCP_MAX_BLOCK_SECONDS")
    if raw is None:
        return _DEFAULT_MAX_BLOCK_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return _DEFAULT_MAX_BLOCK_SECONDS
    if value <= 0:
        return 0.0  # explicitly disabled
    return value


def _capped_block_seconds(requested: float) -> tuple[float, bool]:
    """Clamp a requested block duration to the Codex-safe ceiling.

    Returns ``(effective_seconds, was_capped)``. ``was_capped`` is True only
    when the cap is active *and* strictly shortened the requested value, so a
    caller asking for less than the ceiling never gets flagged.
    """
    cap = _resolve_max_block_seconds()
    if cap <= 0 or requested <= cap:
        return requested, False
    return cap, True


class _IdleKeepalive(threading.Thread):
    """Emit a small notification every N seconds to keep the stdio pipe live.

    Complement to :class:`_ToolCallKeepalive`: that one keeps bytes
    flowing while a specific handler runs. This one keeps bytes flowing
    when *nothing* is running, which is when Cursor's "transport looks
    idle" heuristic can otherwise close the pipe and surface
    ``Tool execution error. Not connected`` on the agent's very next
    call.

    The keepalive is suppressed while a tool call is in flight because
    the per-call keepalive already covers that window. It also
    suppresses if the server is shutting down, so we don't fight the
    finally block.
    """

    def __init__(
        self,
        *,
        interval_seconds: float,
        emitter: Callable[[JsonObject], bool] = _emit_notification,
    ) -> None:
        super().__init__(daemon=True, name="puppetmaster-mcp-idle-keepalive")
        self._interval = interval_seconds
        self._emit = emitter
        self._stop = threading.Event()
        self._emitted = 0

    @property
    def emitted_count(self) -> int:
        return self._emitted

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:  # pragma: no cover - timing covered via direct tests
        while not self._stop.wait(self._interval):
            if _SHUTDOWN_REQUESTED.is_set():
                return
            _, active = _input_state_snapshot()
            if active > 0:
                continue
            ok = self._emit(self._build_notification())
            if not ok:
                return
            self._emitted += 1

    def _build_notification(self) -> JsonObject:
        return {
            "jsonrpc": "2.0",
            "method": "notifications/message",
            "params": {
                "level": "debug",
                "logger": "puppetmaster",
                "data": {
                    "kind": "idle_keepalive",
                    "message": "puppetmaster mcp server idle, pipe live",
                    "interval_seconds": self._interval,
                },
            },
        }


def _request_clean_shutdown() -> None:
    """Interrupt the main stdio loop so it exits through the finally block.

    We deliberately do NOT call ``os._exit`` — sending SIGINT to ourselves
    raises ``KeyboardInterrupt`` in the main thread, which propagates out
    of ``for line in sys.stdin`` and lets the existing ``finally`` block
    in :func:`main` deregister from the MCP registry, stop the
    heartbeat/watcher threads, and shut down the executor. A hard exit
    would skip all that and leave a stale tracking file.

    Closing fd 0 (the obvious approach) does not reliably unblock
    CPython's buffered stdin reader on macOS — once the underlying
    ``read(2)`` is in flight, closing the fd from another thread may
    return EBADF on the next syscall but does not interrupt the
    currently blocked read.
    """
    try:
        import signal as _signal
        os.kill(os.getpid(), _signal.SIGINT)
    except (OSError, ValueError):
        # ValueError if SIGINT isn't a valid signal (unlikely);
        # OSError if the process is in some weird signal state.
        # Fall back to closing stdin — better than leaving the
        # orphan running indefinitely.
        try:
            os.close(0)
        except OSError:
            pass


@dataclass(frozen=True)
class McpTool:
    name: str
    description: str
    input_schema: JsonObject
    handler: Callable[[JsonObject], JsonObject]


def main() -> int:
    # Freeze primary local scope once for this MCP engine process. Per-tool
    # mcp_state_dir may attach other project dirs for job lookup; that must
    # not rebind the frozen engine root (create_store ensure asserts).
    try:
        from puppetmaster.state import resolve_state_dir
        import os as _os
        _explicit = bool(_os.environ.get("PUPPETMASTER_STATE_DIR"))
        bind_workspace_scope(
            resolve_state_dir(),
            kind=classify_scope_kind(explicit_state_dir=_explicit),
            label="mcp",
        )
    except Exception:
        pass
    # Hide Windows console windows for every child we spawn (workers,
    # git, codegraph) before any subprocess machinery runs.
    from puppetmaster.win_console import hide_child_consoles

    hide_child_consoles()

    # Claim fd 1 for JSON-RPC frames before anything else runs, so no
    # stray print — ours, a library's, or an fd-inheriting child's — can
    # corrupt the protocol stream (fatal and unrecoverable under Codex).
    _isolate_protocol_stdout()

    # Sweep dead tracking files from prior server runs before we
    # advertise ourselves. This is how Cursor users escape the
    # "Restart MCP, see 3 orphan PIDs in `ps`" trap without typing
    # any pkill commands.
    try:
        registry_prune_dead()
    except Exception:
        pass

    registration_path = None
    heartbeat_thread: Optional[HeartbeatThread] = None
    try:
        registration_path = registry_register(
            workspace=str(Path.cwd()),
            version=_server_version(),
        )
        heartbeat_thread = HeartbeatThread(registration_path)
        heartbeat_thread.start()
    except Exception:
        # The registry is a diagnostic affordance; never refuse to
        # serve MCP traffic just because we can't write to it.
        registration_path = None
        heartbeat_thread = None

    # Reset the staleness counter at startup so a slow Cursor handshake
    # doesn't immediately look orphaned to the watcher.
    global _LAST_INBOUND_MESSAGE_AT, _ACTIVE_TOOL_CALLS, _REGISTRY_ACTIVITY_PATH
    with _INPUT_STATE_LOCK:
        _LAST_INBOUND_MESSAGE_AT = time.time()
        _ACTIVE_TOOL_CALLS = 0
        _REGISTRY_ACTIVITY_PATH = registration_path
    _SHUTDOWN_REQUESTED.clear()

    input_watcher: Optional[_InputStalenessWatcher] = None
    if not _input_staleness_disabled():
        input_watcher = _InputStalenessWatcher(
            stale_after_seconds=_resolve_input_stale_seconds(
                "PUPPETMASTER_MCP_INPUT_STALE_SECONDS",
                _DEFAULT_INPUT_STALE_SECONDS,
            ),
            check_interval_seconds=_resolve_input_stale_seconds(
                "PUPPETMASTER_MCP_INPUT_STALE_CHECK_SECONDS",
                _DEFAULT_INPUT_STALE_CHECK_SECONDS,
            ),
            on_shutdown=_request_clean_shutdown,
            reap_enabled=_input_staleness_forced() or _host_transparently_respawns(),
        )
        input_watcher.start()

    idle_keepalive: Optional[_IdleKeepalive] = None
    if not _idle_keepalive_disabled():
        idle_keepalive = _IdleKeepalive(
            interval_seconds=_resolve_idle_keepalive_interval(),
        )
        idle_keepalive.start()

    reaper = _AsyncProcessReaper(interval_seconds=_resolve_reap_interval())
    reaper.start()

    executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=_resolve_worker_count(),
        thread_name_prefix="pm-mcp",
    )
    diag = os.environ.get("PUPPETMASTER_MCP_DIAG_EXIT") == "1"
    exit_reason = "stdin_eof"
    try:
        try:
            for line in sys.stdin:
                if not line.strip():
                    continue
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    continue
                _mark_inbound_message()
                is_tool_call = message.get("method") == "tools/call"
                if is_tool_call:
                    # Persist this before the work reaches the executor. A
                    # selected cleanup in another process must not be able to
                    # kill a request merely because it is queued briefly.
                    _tool_call_started()
                try:
                    executor.submit(
                        _process_message_safely,
                        message,
                        tool_call_counted=is_tool_call,
                    )
                except RuntimeError as exc:
                    if is_tool_call:
                        _tool_call_finished()
                    exit_reason = f"executor_submit_failed: {exc}"
                    raise
        except KeyboardInterrupt:
            exit_reason = "sigint_clean_shutdown"
            # InputStalenessWatcher (or an actual Ctrl-C) signalled
            # SIGINT to trigger a clean shutdown. Fall through to the
            # finally block instead of letting Python print a traceback.
            pass
        except BaseException as exc:  # pragma: no cover - smoke-only
            exit_reason = f"main_loop_exception: {type(exc).__name__}: {exc}"
            if diag:
                import traceback
                traceback.print_exc(file=sys.stderr)
            raise
    finally:
        if diag:
            sys.stderr.write(f"[pm-mcp] main exiting; reason={exit_reason}\n")
            sys.stderr.flush()
        executor.shutdown(wait=False)
        reaper.stop()
        if input_watcher is not None:
            input_watcher.stop()
        if idle_keepalive is not None:
            idle_keepalive.stop()
        if heartbeat_thread is not None:
            heartbeat_thread.stop()
        if registration_path is not None:
            try:
                registry_deregister(registration_path)
            except OSError:
                pass
        with _INPUT_STATE_LOCK:
            _REGISTRY_ACTIVITY_PATH = None
    return 0


def _server_version() -> Optional[str]:
    """Best-effort lookup of the installed puppetmaster version.

    The distribution is published as ``puppetmaster-ai`` (the bare
    ``puppetmaster`` name is held on PyPI), so try that first and fall back to
    the legacy name for local/editable installs registered either way.
    """
    try:
        from importlib.metadata import PackageNotFoundError, version as _version

        for dist_name in ("puppetmaster-ai", "puppetmaster"):
            try:
                return _version(dist_name)
            except PackageNotFoundError:
                continue
        return None
    except Exception:
        return None


def _process_message_safely(message: JsonObject, *, tool_call_counted: bool = False) -> None:
    """Run handle_message on a worker thread and write any response.

    Wraps every ``tools/call`` in a :class:`_ToolCallKeepalive` so a long
    handler doesn't starve the stdio pipe. The keepalive is torn down in
    ``finally`` so a slow handler that raises still gets cleaned up.
    """
    is_tool_call = message.get("method") == "tools/call"
    keepalive: Optional[_ToolCallKeepalive] = None
    if is_tool_call and not _keepalive_disabled():
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        tool_name = params.get("name")
        keepalive = _ToolCallKeepalive(
            tool_name=str(tool_name or ""),
            request_id=message.get("id"),
            progress_token=_extract_progress_token(params),
        )
        keepalive.start()
    if is_tool_call and not tool_call_counted:
        _tool_call_started()
    try:
        response = handle_message(message)
    except Exception as exc:
        response = error_response(
            message.get("id"), -32000, _error_message_with_update_nudges(str(exc))
        )
    finally:
        if keepalive is not None:
            keepalive.stop()
        if is_tool_call:
            _tool_call_finished()
    if response is None:
        return
    _write_protocol_message(response)


def handle_message(message: JsonObject) -> Optional[JsonObject]:
    method = message.get("method")
    request_id = message.get("id")

    if method == "notifications/initialized":
        return None

    try:
        if method == "initialize":
            params = message.get("params") or {}
            client_info = params.get("clientInfo")
            if isinstance(client_info, dict):
                global _CLIENT_INFO
                _CLIENT_INFO = client_info
            result = {
                "protocolVersion": "2024-11-05",
                # `logging` advertises that we emit `notifications/message`
                # (the keepalive + idle pings); declaring it keeps those
                # frames spec-legal for strict clients like Codex.
                "capabilities": {"tools": {}, "logging": {}},
                "serverInfo": {
                    "name": "puppetmaster",
                    "version": _server_version() or "0.2.0-beta.1",
                },
            }
        elif method == "tools/list":
            result = {"tools": [tool_to_json(tool) for tool in listed_tools()]}
        elif method == "tools/call":
            params = message.get("params") or {}
            result = call_tool(str(params.get("name", "")), params.get("arguments") or {})
        else:
            return error_response(request_id, -32601, f"Unknown MCP method: {method}")
    except Exception as exc:
        return error_response(request_id, -32000, _error_message_with_update_nudges(str(exc)))

    return {"jsonrpc": "2.0", "id": request_id, "result": result}


_SERVER_UPDATE_CHECK_TTL_SECONDS = 30.0
_server_update_cache: dict[str, Any] = {"checked_at": 0.0, "note": None}
_server_update_lock = threading.Lock()


def reset_server_update_cache() -> None:
    """Drop the cached staleness verdict (used by tests; harmless in prod)."""
    with _server_update_lock:
        _server_update_cache["checked_at"] = 0.0
        _server_update_cache["note"] = None


def _error_message_with_update_nudges(message: str) -> str:
    """Append opt-in PyPI update awareness to MCP error messages."""
    pypi_note = pypi_update_note()
    if pypi_note:
        return f"{message}\n\n{pypi_note}"
    return message


def server_update_note(*, now: Optional[float] = None) -> Optional[str]:
    """One-line nudge when newer puppetmaster-ai code is on disk than this
    long-lived server loaded at startup.

    The stdio server can't hot-reload (the client owns the pipe), so silent
    staleness cost a manual kill/toggle/reconnect round-trip every upgrade.
    Surfacing it in every tool response makes it a visible nudge. Cached with a
    short TTL so the hot path doesn't re-scan package metadata on every call.
    """
    moment = time.time() if now is None else now
    with _server_update_lock:
        age = moment - _server_update_cache["checked_at"]
        if age < _SERVER_UPDATE_CHECK_TTL_SECONDS and _server_update_cache["checked_at"]:
            return _server_update_cache["note"]
    running = _SERVER_RUNNING_VERSION
    on_disk = installed_puppetmaster_version()
    note: Optional[str] = None
    if running and on_disk and on_disk != running and version_is_newer(on_disk, running):
        note = (
            f"Puppetmaster MCP server is running {running} but {on_disk} is "
            "installed on disk. Restart it — toggle the MCP server in your client, "
            "or run `puppetmaster mcp cleanup --kill-stale` — to load the new code."
        )
    with _server_update_lock:
        _server_update_cache["checked_at"] = moment
        _server_update_cache["note"] = note
    return note


def _note_in_content(result: dict, note: str) -> None:
    """Repeat the stale-server note inside the JSON body clients actually read.

    Some MCP clients (Codex) surface only ``content``, so a top-level field
    alone let a pre-upgrade server answer with an old response contract
    silently.
    """
    content = result.get("content")
    if not isinstance(content, list) or not content or not isinstance(content[0], dict):
        return
    try:
        body = json.loads(content[0].get("text") or "")
    except (TypeError, ValueError):
        return
    if isinstance(body, dict) and "server_update_available" not in body:
        body["server_update_available"] = note
        content[0] = {**content[0], "text": json.dumps(body, indent=2)}


def _attach_update_nudges(result: dict) -> None:
    """Push-style update awareness on tool responses (informational only)."""
    note = server_update_note()
    if note:
        result.setdefault("server_update_available", note)
        _note_in_content(result, note)
    if result.get("isError"):
        pypi_note = pypi_update_note()
        if pypi_note:
            result.setdefault("pypi_update_available", pypi_note)


# Marionette Cursor-CLI / host pilots set MARIONETTE_TRACKABLE_SWARMS=1 so Agent
# MCP grandchildren cannot create jobs that skip the Swarm Tracker. Soft kernel
# prompt bans are not enough — Agent calls these tools directly.
_TRACKABLE_SWARM_BLOCKED_TOOLS = frozenset(
    {
        "puppetmaster_start_cursor_swarm",
        "puppetmaster_start_swarm",
        "puppetmaster_start_implement",
        "puppetmaster_start_cursor_implement",
        "puppetmaster_start_claude_implement",
        "puppetmaster_start_codex",
        "puppetmaster_start_agentic",
        "puppetmaster_start_browser_swarm",
        "puppetmaster_review",
        "puppetmaster_start_review",
        "puppetmaster_start_openai",
        "puppetmaster_start_prewalk",
        "puppetmaster_flow",
        # Sync wait verbs also write jobs outside Marionette swarm_pending.
        "puppetmaster_cursor_implement",
        "puppetmaster_claude_implement",
        "puppetmaster_codex",
        "puppetmaster_agentic",
        "puppetmaster_openai",
        "puppetmaster_cursor_swarm",
    }
)


def _truthy_env(name: str) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def trackable_swarm_mcp_blocked(tool_name: str) -> Optional[JsonObject]:
    """Refuse job-creating MCP verbs when Marionette requires tracker-visible swarms."""
    if not _truthy_env("MARIONETTE_TRACKABLE_SWARMS"):
        return None
    name = (tool_name or "").strip()
    if name not in _TRACKABLE_SWARM_BLOCKED_TOOLS:
        return None
    return tool_error(
        "Untracked swarm/implement: Marionette requires tracker-visible jobs. "
        "Do not call Puppetmaster MCP start_*/implement verbs from Cursor Agent. "
        'Use shell: python -m puppetmaster swarm "<goal>" --cwd "<workspace>" '
        "(or run_swarm / run_implement on host pilots). "
        "CodeGraph and wiki MCP tools remain allowed.",
        {
            "code": "marionette_trackable_swarm",
            "tool": name,
            "fix": 'python -m puppetmaster swarm "<goal>" --cwd "<workspace>"',
        },
    )


def call_tool(name: str, arguments: JsonObject) -> JsonObject:
    tool = _tool_registry().get(name)
    if tool is None:
        raise ValueError(f"Unknown Puppetmaster tool: {name}")
    blocked = trackable_swarm_mcp_blocked(name)
    if blocked is not None:
        return blocked
    result = tool.handler(arguments)
    # Push-style staleness nudge: every tool response carries a one-line warning
    # when a newer puppetmaster-ai is installed than this server is running, so a
    # daily-driver user doesn't have to run `mcp status` to discover it.
    if isinstance(result, dict):
        _attach_update_nudges(result)
    return result


# The tool list and name->tool map are static for the life of the process, but
# `tools/list` and every `tools/call` used to rebuild them (allocating the full
# list plus a fresh dict and all the lambdas) on each hot-path MCP request.
# Build once and cache.
_TOOLS_CACHE: Optional[list[McpTool]] = None
_TOOL_REGISTRY_CACHE: Optional[dict[str, McpTool]] = None


def tools() -> list[McpTool]:
    global _TOOLS_CACHE
    if _TOOLS_CACHE is None:
        _TOOLS_CACHE = _build_tools()
    return _TOOLS_CACHE


# tools/list sends every listed tool's schema in the client's first request,
# so each extra tool costs every pilot turn input tokens. The core set covers
# all work: the generic verbs take any adapter. A hidden tool stays callable.
CORE_TOOLS = frozenset({
    "puppetmaster_flow",
    "puppetmaster_start_implement",
    "puppetmaster_edit",
    "puppetmaster_start_swarm",
    "puppetmaster_start_review",
    "puppetmaster_await_job",
    "puppetmaster_live_artifacts_follow",
    "puppetmaster_status",
    "puppetmaster_logs",
    "puppetmaster_show",
    "puppetmaster_artifacts",
    "puppetmaster_steer",
    "puppetmaster_cut_task",
    "puppetmaster_last_job",
    "puppetmaster_list_job_summaries",
    "puppetmaster_doctor",
    "puppetmaster_route_task",
    "puppetmaster_dashboard",
    "puppetmaster_codegraph_search",
    "puppetmaster_codegraph_context",
    "puppetmaster_codegraph_affected",
    "puppetmaster_codegraph_files",
    "puppetmaster_codegraph_status",
    "puppetmaster_codegraph_init",
})


def listed_tools() -> list[McpTool]:
    """The tools ``tools/list`` shows, from ``PUPPETMASTER_MCP_TOOLS``.

    Unset or ``core``: the core set. ``all``: every tool. Otherwise a comma
    list of tool names (with or without the ``puppetmaster_`` prefix) added
    to the core set. An unknown name is an error, not a silent no-op.
    """
    raw = os.environ.get("PUPPETMASTER_MCP_TOOLS", "").strip()
    if raw.lower() == "all":
        return tools()
    wanted = set(CORE_TOOLS)
    if raw and raw.lower() != "core":
        names = {
            name if name.startswith("puppetmaster_") else f"puppetmaster_{name}"
            for name in (part.strip() for part in raw.split(","))
            if name and name.lower() != "core"
        }
        unknown = sorted(names - set(_tool_registry()))
        if unknown:
            raise ValueError(
                f"PUPPETMASTER_MCP_TOOLS names unknown tools: {', '.join(unknown)}"
            )
        wanted |= names
    return [tool for tool in tools() if tool.name in wanted]


def _tool_registry() -> dict[str, McpTool]:
    global _TOOL_REGISTRY_CACHE
    if _TOOL_REGISTRY_CACHE is None:
        _TOOL_REGISTRY_CACHE = {tool.name: tool for tool in tools()}
    return _TOOL_REGISTRY_CACHE


def _build_tools() -> list[McpTool]:
    return [
        McpTool(
            name="puppetmaster_doctor",
            description=(
                "Check Puppetmaster runtime, SQLite state, and provider adapter setup. "
                "Replies with counts and only the checks that need attention; pass "
                "compact=false for every check."
            ),
            input_schema=compact_schema(base_schema()),
            handler=run_doctor_tool,
        ),
        McpTool(
            name="puppetmaster_route_task",
            description=(
                "Show which model the Puppetmaster router would pick for a task, "
                "including estimated cost in USD and a list of rejected alternatives "
                "with the reason each was rejected. Pure decision tool — does not "
                "run the model. Use this to estimate spend before kicking off a swarm, "
                "to debug 'why did this go to model X?' artifacts, or as a cheap "
                "delegate/inline gate: if a task scores as non-trivial here, prefer a "
                "Puppetmaster swarm over grinding through it inline."
            ),
            input_schema=compact_schema(route_task_schema()),
            handler=run_route_task,
        ),
        McpTool(
            name="puppetmaster_list_models",
            description=(
                "Print the user-owned LLM model registry (~/.puppetmaster/models.json "
                "by default). Shows model ids, adapters, capability scores, and per-token "
                "prices that the router uses."
            ),
            input_schema=list_models_schema(),
            handler=run_list_models,
        ),
        McpTool(name="puppetmaster_list_job_summaries",
                description="Read one bounded summary page; no automatic continuation.",
                input_schema=bounded_metadata_schema(), handler=run_job_summaries),
        McpTool(name="puppetmaster_read_job_summary_changes",
                description="Read one bounded summary change page, including membership removals.",
                input_schema=bounded_metadata_schema(changes=True), handler=run_job_summary_changes),
        McpTool(name="puppetmaster_selected_economics",
                description="Frozen selected-result economics for a v2 JobRef; separate from attempted spend.",
                input_schema=bounded_metadata_schema(economics=True), handler=run_selected_economics),
        McpTool(
            name="puppetmaster_job_cost",
            description=(
                "Report a job's selected-model usage cost on two bases: the "
                "mixed-basis ledger (plan-billed tasks are $0 marginal, else "
                "positive artifact real_cost_usd, else tokens × registry "
                "price; unpriced tasks stay unknown rather than $0) plus a "
                "counterfactual ('what this volume would cost on the "
                "flagship'), and the PRE-FLIGHT routing estimate when the "
                "job auto-routed. Returns per-model breakdowns + totals. Use to "
                "answer 'how much did this swarm cost?' or 'which model ate the "
                "most tokens?'. The aggregate is not a provider billing total "
                "— Puppetmaster does not call a billing API."
            ),
            input_schema=job_schema(required=True),
            handler=run_job_cost,
        ),
        McpTool(
            name="puppetmaster_job_receipt",
            description=(
                "Objective run-efficiency receipt for a job: degraded tasks, "
                "typed artifacts (finding/risk/decision/patch), empty/unstructured "
                "and stdout-salvage signals, token totals, and tokens per typed "
                "artifact. Use when asking 'was this run useful or mostly "
                "transport/degrade tax?' — complements puppetmaster_job_cost "
                "(dollars) with structural yield. No prose synthesis."
            ),
            input_schema=job_schema(required=True),
            handler=lambda args: run_cli(
                ["receipt", require_job_id(args), "--json"], args
            ),
        ),
        McpTool(
            name="puppetmaster_observe_scm",
            description=(
                "One-shot host SCM observe for a job: record CI/review/conflict "
                "facts from gh, enqueue same-job follow-ups. waiting_user/HOLD/"
                "VETO suppress enqueue (retry later). Not a live TUI paste. "
                "Receipt attention is derived, never stored."
            ),
            input_schema=observe_scm_schema(),
            handler=run_observe_scm,
        ),
        McpTool(
            name="puppetmaster_cursor_review",
            description="Run a Cursor SDK review worker through Puppetmaster and wait for completion.",
            input_schema=goal_schema(
                "Review this repo and identify risks, findings, and verification gaps."
            ),
            handler=lambda args: run_cursor(args, review=True),
        ),
        McpTool(
            name="puppetmaster_start_cursor_review",
            description="Start a Cursor SDK review worker asynchronously and return job_id immediately.",
            input_schema=goal_schema(
                "Review this repo and identify risks, findings, and verification gaps."
            ),
            handler=lambda args: start_cursor(args, review=True),
        ),
        McpTool(
            name="puppetmaster_review",
            description=(
                "Platform-agnostic review: run one read-only review worker on the explicitly "
                "selected platform or the user's configured default reviewer. Generic review "
                "dispatch resolves: explicit adapter selection, then configured default "
                "reviewer, then fails closed with actionable guidance. Returns structured "
                "FINDING artifacts. WAIT for completion (synchronous). Use start_review for "
                "async. Requires a configured default reviewer or explicit adapter selection."
            ),
            input_schema=review_schema(),
            handler=run_review,
        ),
        McpTool(
            name="puppetmaster_start_review",
            description=(
                "Platform-agnostic review: start one read-only review worker asynchronously on "
                "the explicitly selected platform or the user's configured default reviewer. "
                "Generic review dispatch resolves: explicit adapter selection, then configured "
                "default reviewer, then fails closed with actionable guidance. Returns job_id "
                "immediately. Requires a configured default reviewer or explicit adapter selection. "
                "Configure with: puppetmaster platform reviewer <platform>."
            ),
            input_schema=review_schema(),
            handler=start_review,
        ),
        McpTool(
            name="puppetmaster_cursor_plan",
            description="Run a Cursor SDK planning worker through Puppetmaster and wait for completion.",
            input_schema=goal_schema("Plan the next safe implementation slice for this repo."),
            handler=lambda args: run_cursor(args, plan=True),
        ),
        McpTool(
            name="puppetmaster_start_cursor_plan",
            description="Start a Cursor SDK planning worker asynchronously and return job_id immediately.",
            input_schema=goal_schema("Plan the next safe implementation slice for this repo."),
            handler=lambda args: start_cursor(args, plan=True),
        ),
        McpTool(
            name="puppetmaster_claude_implement",
            description="Run Claude Code as a full-edit Puppetmaster worker and wait for completion.",
            input_schema=claude_schema(),
            handler=run_claude,
        ),
        McpTool(
            name="puppetmaster_start_claude_implement",
            description="Start Claude Code as a full-edit worker asynchronously and return job_id immediately.",
            input_schema=claude_schema(),
            handler=start_claude,
        ),
        McpTool(
            name="puppetmaster_codex",
            description="Run a full-featured Codex CLI worker through Puppetmaster and wait for completion.",
            input_schema=codex_schema(),
            handler=run_codex,
        ),
        McpTool(
            name="puppetmaster_start_codex",
            description="Start a Codex CLI worker asynchronously and return job_id immediately.",
            input_schema=codex_schema(),
            handler=start_codex,
        ),
        McpTool(
            name="puppetmaster_agentic",
            description=(
                "Run a standalone provider-agnostic worker through Puppetmaster and wait "
                "for completion. Uses your provider API key directly (no external agent CLI); "
                "supports analyze (read-only) and implement (full-edit) modes."
            ),
            input_schema=agentic_schema(),
            handler=run_agentic,
        ),
        McpTool(
            name="puppetmaster_start_agentic",
            description=(
                "Start a standalone provider-agnostic worker asynchronously and return "
                "job_id immediately. Keys-only: calls the provider HTTP API directly."
            ),
            input_schema=agentic_schema(),
            handler=start_agentic,
        ),
        McpTool(
            name="puppetmaster_cursor_implement",
            description="Run Cursor as a full-edit Puppetmaster worker (edits files, captures a PATCH) and wait for completion.",
            input_schema=cursor_implement_schema(),
            handler=lambda args: run_cursor(args, implement=True),
        ),
        McpTool(
            name="puppetmaster_start_cursor_implement",
            description="Start Cursor as a full-edit worker asynchronously (edits files, captures a PATCH) and return job_id immediately.",
            input_schema=cursor_implement_schema(),
            handler=lambda args: start_cursor(args, implement=True),
        ),
        McpTool(
            name="puppetmaster_start_implement",
            description=(
                "PREFER over the built-in Task tool or an inline multi-file edit loop for "
                "any cross-cutting change. Start a full-edit implement worker on whichever "
                "platform you're locked to (cursor, claude-code, codex, hermes, antigravity, or agentic), "
                "so implement isn't Claude-Code-only. Edits cwd in place (it must be a clean git "
                "checkout) and captures a PATCH artifact; pass isolate=true to run in its own "
                "worktree and branch instead (use it for parallel jobs). Returns job_id immediately. Pass adapter to force one; "
                "otherwise the enabled platform is used."
            ),
            input_schema=implement_schema(),
            handler=start_implement,
        ),
        McpTool(
            name="puppetmaster_edit",
            description=(
                "PREFER over an inline single-file edit when the change benefits from "
                "CodeGraph to locate the site or from cheap-model routing to save frontier "
                "tokens. Lightweight SINGLE in-place edit: picks the cheapest sufficient "
                "model, uses CodeGraph, edits the working tree directly, and returns the "
                "diff synchronously (no job_id). Captures a reviewable PATCH artifact. "
                "Use start_implement instead for multi-file/coupled features (isolate=true for "
                "its own worktree). Keep truly trivial edits (typo/rename/comment) inline."
            ),
            input_schema=edit_schema(),
            handler=run_edit,
        ),
        McpTool(
            name="puppetmaster_start_browser_swarm",
            description=(
                "Start a browser-QA swarm: N parallel workers, each driving a REAL "
                "browser against a LIVE site to capture real network payloads (the QA "
                "that mock-backend tests and read-only repo analysis cannot reach). "
                "Hermes is preferred (agent-browser CLI); pass adapter=agentic for the "
                "stdlib CDP / OpenRouter path. Bakes in three guardrails: "
                "React-controlled-input native-event entry, network-truth (a 200 can "
                "hide an error body), and a strong-model capability floor (cheap models "
                "fail browser grounding and lie about it). ACTING AGENT — workers have "
                "external side effects (logins, form fills), so treat with "
                "implement-style approval. Returns job_id immediately."
            ),
            input_schema=browser_swarm_schema(),
            handler=start_browser_swarm,
        ),
        McpTool(
            name="puppetmaster_start_prewalk",
            description=(
                "OMP-style plan-then-cheap implement-then-verify: a quality-routed "
                "read-only plan worker emits decision/plan artifacts, a cheap "
                "edit-capable implement worker (depends_on the plan) applies that "
                "plan, then a read-only verify worker (depends_on implement) checks "
                "the result via provenance edges. Prefer when you want a strong plan "
                "+ cheaper implementation + verify stage with honest ROUTING "
                "artifacts. Returns job_id immediately."
            ),
            input_schema=prewalk_schema(),
            handler=start_prewalk,
        ),
        McpTool(
            name="puppetmaster_openai",
            description=(
                "Run an OpenAI Chat Completions worker through Puppetmaster and wait for "
                "completion. Uses OPENAI_API_KEY; returns structured artifacts."
            ),
            input_schema=openai_schema(),
            handler=run_openai,
        ),
        McpTool(
            name="puppetmaster_start_openai",
            description="Start an OpenAI worker asynchronously and return job_id immediately.",
            input_schema=openai_schema(),
            handler=start_openai,
        ),
        McpTool(
            name="puppetmaster_start_swarm",
            description=(
                "PREFER over the built-in Task tool or your own grep/read exploration "
                "loop for broad investigation. Start a local Puppetmaster swarm "
                "asynchronously and return job_id immediately."
            ),
            input_schema=swarm_schema(),
            handler=start_swarm,
        ),
        McpTool(
            name="puppetmaster_start_cursor_swarm",
            description=(
                "PREFER over the built-in Task tool or an inline grep/read loop for any "
                "multi-file audit, review, or 'find all X' investigation. Start a "
                "multi-role Cursor SDK analysis swarm asynchronously and return job_id "
                "immediately."
            ),
            input_schema=cursor_swarm_schema(),
            handler=start_cursor_swarm,
        ),
        McpTool(
            name="puppetmaster_last_job",
            description=(
                "Return the most recent job IN THIS STATE DIR as a bind object "
                "(job_id, status, state_dir, goal_preview, role_count, "
                "finding_count). Not a global last job — Marionette app swarms "
                "often live in a different store."
            ),
            input_schema=base_schema(),
            handler=lambda args: run_cli(["last", "--json"], args),
        ),
        McpTool(
            name="puppetmaster_status",
            description="Return task, artifact, and stale lease state for a Puppetmaster job.",
            input_schema=status_schema(),
            handler=run_status,
        ),
        McpTool(
            name="puppetmaster_logs",
            description="Return readable Puppetmaster event logs for a job, defaulting to latest.",
            input_schema=job_schema(),
            handler=lambda args: run_cli(["logs"] + optional_job(args), args),
        ),
        McpTool(
            name="puppetmaster_live_artifacts",
            description="Return the live artifact feed for a job without waiting for final stitching.",
            input_schema=feed_schema(),
            handler=lambda args: run_feed(args),
        ),
        McpTool(
            name="puppetmaster_live_artifacts_follow",
            description=(
                "Long-poll for new artifacts since a cursor. Returns immediately when new "
                "artifacts arrive or the job reaches a terminal state; otherwise returns "
                "after timeout_seconds with an empty items array. Includes status, terminal, "
                "completed_at, and next_cursor so callers can stop cleanly or continue."
            ),
            input_schema=follow_schema(),
            handler=run_feed_follow,
        ),
        McpTool(
            name="puppetmaster_partial_summary",
            description="Return a live summary from current artifacts without waiting for final stitching.",
            input_schema=job_schema(required=True),
            handler=lambda args: run_cli(["show", require_job_id(args), "--partial"], args),
        ),
        McpTool(
            name="puppetmaster_flow",
            description=(
                "Run a flow graph: write ONE graph of nodes (agent, judge, parallel, map, shell, "
                "gate, set, end) and edges (when: ok|fail|PASS|FAIL|PARTIAL|answer=X|out~=X|"
                "state.k>=v; per-edge max loop budget), start it with action=run, then end your "
                "turn or call action=wait. The run wakes you only when it is done, failed, stuck, "
                "interrupted or waiting at a gate; every agent/judge node is a durable "
                "Puppetmaster job. Nodes re-entered by a back-edge, and nodes of a run started "
                "with continue_from, resume their own provider session with only the delta. "
                "A map node fans out per-item child flows that all run at once, unless concurrency sets a limit; with fork: "
                "{\"from\": <agent node>} each item builder starts from a fork of that node's "
                "session (judges stay fresh). Actions: "
                "validate, save, run, status, wait, resume (answer a gate, or restart=true), "
                "stop, cut, list. Stop and cut are cooperative: their reply has settled=false "
                "and open_work while workers can still write; call wait, which returns when "
                "that work settles."
            ),
            input_schema=flow_schema(),
            handler=run_flow_tool,
        ),
        McpTool(
            name="puppetmaster_await_job",
            description=(
                "Await sugar over the long-poll: block up to timeout_seconds for a job to "
                "reach a terminal state (complete/failed), then return its status and a "
                "compact completion digest (counts, deduped headlines, failed/degraded "
                "tasks, summary_ref). For the full stitched text pass summary=\"full\", "
                "or use puppetmaster_show / `puppetmaster show <job>`. If it "
                "times out first, returns timed_out=true with the current status so you "
                "can immediately call again to keep awaiting (the MCP turn can't block "
                "forever). Prefer this over polling status in a loop."
            ),
            input_schema=await_schema(),
            handler=run_await_job,
        ),
        McpTool(
            name="puppetmaster_artifacts",
            description=(
                "Return structured JSON artifacts for a Puppetmaster job. "
                "Pass refs=true for compact artifact refs (id/type/sha256/"
                "confidence/claim|check|decision/evidence summary/validation) "
                "without large payload bodies. Default is full artifacts."
            ),
            input_schema=artifacts_schema(),
            handler=run_artifacts,
        ),
        McpTool(
            name="puppetmaster_job_graph",
            description=(
                "Return the read-only execution/provenance graph for a job as JSON "
                "(task/artifact nodes plus depends_on/produces/consumes edges). "
                "Does not mutate job state."
            ),
            input_schema=job_schema(required=True),
            handler=lambda args: run_cli(["graph", require_job_id(args)], args),
        ),
        McpTool(
            name="puppetmaster_reset_subgraph",
            description=(
                "Lease-safe selective rerun: reset the named task_ids (and their "
                "consumer closure by default) to QUEUED/BLOCKED while retaining "
                "upstream completed work and all artifacts. Prior produced outputs "
                "are labeled superseded (not deleted). Refuses with isError when "
                "any selected task still holds an active lease "
                "(ActiveTaskLeaseError)."
            ),
            input_schema=reset_subgraph_schema(),
            handler=run_reset_subgraph,
        ),
        McpTool(
            name="puppetmaster_cut_task",
            description=(
                "Cooperatively cut one lease-bound task generation. Running tasks "
                "remain pending until local stop or stale recovery is observed."
            ),
            input_schema=cut_task_schema(),
            handler=run_cut_task,
        ),
        McpTool(
            name="puppetmaster_restore_task",
            description="Restore a cut task and its transitive consumer closure.",
            input_schema=restore_task_schema(),
            handler=run_restore_task,
        ),
        McpTool(
            name="puppetmaster_steer",
            description=(
                "Queue a follow-up instruction for a running job or one task. "
                "Adapters without a mid-turn channel apply it at the next "
                "execution boundary or spawn a successor."
            ),
            input_schema=steer_schema(),
            handler=run_steer,
        ),
        McpTool(
            name="puppetmaster_broadcast",
            description="Queue the same steer for every live task in a job.",
            input_schema=broadcast_schema(),
            handler=run_broadcast,
        ),
        McpTool(
            name="puppetmaster_show",
            description="Return the stitched summary for a Puppetmaster job.",
            input_schema=job_schema(required=True),
            handler=lambda args: run_cli(["show", require_job_id(args)], args),
        ),
        McpTool(
            name="puppetmaster_dashboard",
            description=(
                "Open the live Puppetmaster web dashboard. Starts the "
                "zero-dependency local server (loopback by default) if this "
                "project does not already have one, or reuses this project's "
                "own running dashboard (identity via /api/meta, not bare "
                "liveness on the port) and returns the URL to open — pass "
                "job_id to deep-link straight to one job. Use whenever the "
                "user asks to see/open/show the job dashboard, then open the "
                "returned URL in a browser tab for them. Pass mobile=true to "
                "serve a phone-reachable Tailscale/LAN address and get a QR to "
                "hand off (embed qr_image_path inline); stop=true tears the "
                "background server down. The server runs detached — no terminal "
                "to keep open."
            ),
            input_schema=dashboard_schema(),
            handler=run_dashboard,
        ),
        McpTool(
            name="puppetmaster_codegraph_search",
            description=(
                "Find symbols by name using the local CodeGraph index. "
                "Bundles `codegraph query` so Cursor Agent only needs the Puppetmaster MCP."
            ),
            input_schema=codegraph_search_schema(),
            handler=run_codegraph_search,
        ),
        McpTool(
            name="puppetmaster_codegraph_context",
            description=(
                "Build task-relevant CodeGraph context (entry points, related symbols) "
                "without spawning a worker. Use for quick repo intel before editing."
            ),
            input_schema=codegraph_context_schema(),
            handler=run_codegraph_context,
        ),
        McpTool(
            name="puppetmaster_codegraph_affected",
            description=(
                "Resolve which test files are impacted by changed source files using "
                "CodeGraph's import graph. Great for targeted CI/test selection."
            ),
            input_schema=codegraph_affected_schema(),
            handler=run_codegraph_affected,
        ),
        McpTool(
            name="puppetmaster_codegraph_files",
            description="Return the indexed file structure from CodeGraph (faster than fs scans).",
            input_schema=codegraph_files_schema(),
            handler=run_codegraph_files,
        ),
        McpTool(
            name="puppetmaster_codegraph_status",
            description="Return CodeGraph index health and statistics for the target workspace.",
            input_schema=base_schema(),
            handler=run_codegraph_status,
        ),
        McpTool(
            name="puppetmaster_codegraph_init",
            description=(
                "Initialize CodeGraph in the target workspace (creates .codegraph/). "
                "Pass index=true to also build the full index in the background — the "
                "tool returns immediately with a run_id and log paths instead of "
                "blocking the MCP transport for minutes."
            ),
            input_schema=codegraph_init_schema(),
            handler=run_codegraph_init,
        ),
        McpTool(
            name="puppetmaster_codegraph_index",
            description=(
                "Kick off `codegraph index` in the background for the target workspace. "
                "Returns immediately with a run_id, pid, and stdout/stderr log paths. "
                "Poll progress with puppetmaster_codegraph_status. Only one indexer is "
                "allowed at a time per machine — concurrent calls fail fast with a clear "
                "lock-busy error so SQLite never gets clobbered."
            ),
            input_schema=base_schema(),
            handler=run_codegraph_index,
        ),
        McpTool(
            name="puppetmaster_repair_codegraph",
            description=(
                "Rebuild CodeGraph's better-sqlite3 native module for Cursor's bundled "
                "Node so the MCP server stops falling back to slow WASM SQLite. Run this "
                "whenever puppetmaster_codegraph_status or puppetmaster_doctor reports "
                "the native-SQLite-broken hint. Returns the rebuild stdout/stderr plus a "
                "verification of Backend: native."
            ),
            input_schema=repair_codegraph_schema(),
            handler=run_repair_codegraph,
        ),
        McpTool(
            name="puppetmaster_mcp_status",
            description=(
                "List every Puppetmaster MCP server tracked on this machine, with PID, "
                "workspace, age, last heartbeat, and alive/stale flags. Use this right "
                "after a `Tool execution error. Not connected` to see whether the swarm "
                "is still alive in a sibling server before tearing things down."
            ),
            input_schema={"type": "object", "properties": {}},
            handler=run_mcp_status,
        ),
        McpTool(
            name="puppetmaster_mcp_cleanup",
            description=(
                "Prune dead tracking files for MCP servers that exited without cleanup, "
                "and (with kill_stale=true) SIGTERM/SIGKILL stale-but-alive Puppetmaster "
                "MCP servers whose parent client appears to be gone. Explicit pids, workspace, "
                "and idle_after_seconds selectors can terminate only matching inactive siblings. "
                "Never signals the current process. Returns the before/after registry snapshot."
            ),
            input_schema=mcp_cleanup_schema(),
            handler=run_mcp_cleanup,
        ),
        McpTool(
            name="puppetmaster_gc",
            description=(
                "Reap durable state for old terminal jobs (complete/failed/stalled) so "
                "per-project / per-worktree state dirs stop piling up. Dry-run by default "
                "— pass force=true to actually delete. Use all_projects=true to sweep "
                "every Puppetmaster state dir on the machine. Platform-agnostic: works "
                "across cursor, claude-code, codex, and openai jobs alike."
            ),
            input_schema=gc_schema(),
            handler=run_gc,
        ),
        McpTool(
            name="puppetmaster_rollup",
            description=(
                "Aggregate jobs/artifacts/cost/tokens across many worktree state dirs for "
                "one logical effort. Tag jobs via PUPPETMASTER_EFFORT_ID or `run --effort`, "
                "then roll them up here to get one ledger for an effort that spanned many "
                "worktrees. Pass effort_id to filter; all_projects=true is the usual case."
            ),
            input_schema=rollup_schema(),
            handler=run_rollup,
        ),
        McpTool(
            name="puppetmaster_effort_index",
            description=(
                "Queryable effort-level artifact memory: compact refs (id/type/sha256/"
                "claim|check|decision/confidence/job_id/task_id/created_at) across jobs "
                "and worktrees. Omit effort_id to use the most recently tagged effort. "
                "Filter with type and query (substring on claim/check/decision). Never "
                "returns worker transcripts; expand=true is required for full payloads. "
                "rollup remains the jobs/cost/tokens ledger — this is the artifact index."
            ),
            input_schema=effort_index_schema(),
            handler=run_effort_index,
        ),
        McpTool(
            name="puppetmaster_gate",
            description=(
                "Replay the non-bypassable completion gates against a working tree, outside "
                "a worker run — the same engine the runtime enforces at task completion: "
                "require_diff / command oracle / monotonic ratchet (baseline only shrinks) / "
                "committed. Lets a parent agent or CI enforce drift/parity/commit "
                "post-conditions on demand. isError=true when any gate fails. Universal "
                "across every adapter."
            ),
            input_schema=gate_schema(),
            handler=run_gate,
        ),
    ]


def _attach_codegraph_freshness(payload: JsonObject, args: JsonObject) -> JsonObject:
    """Annotate a codegraph tool payload with index-freshness + self-heal.

    Surfaces a structured ``index_freshness`` block so the agent can *see*
    when the graph is behind the code (the otherwise-silent failure that makes
    a query "miss" code that exists), folds a loud warning into ``hint`` when
    stale, and kicks a deduped background re-sync. Best-effort: any probe error
    leaves the payload untouched."""
    try:
        target = cwd(args)
        freshness = codegraph_freshness(target)
    except Exception:
        return payload
    if freshness.state == "uninitialized":
        return payload
    annotated = dict(payload)
    annotated["index_freshness"] = freshness.to_payload()
    if freshness.is_stale:
        annotated["index_stale"] = True
        warning = freshness.warning_text()
        if warning:
            existing = annotated.get("hint") or ""
            annotated["hint"] = (existing + "\n\n" + warning).strip() if existing else warning
        maybe_autosync_codegraph(target, freshness)
    return annotated


def run_codegraph_search(args: JsonObject) -> JsonObject:
    payload = codegraph_query(
        require_string(args, "query"),
        cwd(args),
        kind=args.get("kind") if isinstance(args.get("kind"), str) else None,
        limit=int(args["limit"]) if args.get("limit") is not None else None,
        json_output=bool(args.get("json", True)),
    )
    return codegraph_response(_attach_codegraph_freshness(payload, args))


def run_codegraph_context(args: JsonObject) -> JsonObject:
    payload = codegraph_context_command(
        require_string(args, "task"),
        cwd(args),
        max_nodes=int(args.get("max_nodes") or 15),
        fmt=str(args.get("format") or "markdown"),
    )
    return codegraph_response(_attach_codegraph_freshness(payload, args))


def run_codegraph_affected(args: JsonObject) -> JsonObject:
    files = args.get("files")
    if not isinstance(files, list) or not files:
        return tool_error("files must be a non-empty array of changed source paths.")
    payload = codegraph_affected(
        [str(item) for item in files if str(item).strip()],
        cwd(args),
        depth=int(args["depth"]) if args.get("depth") is not None else None,
        filter_pattern=str(args["filter"]) if args.get("filter") else None,
        json_output=bool(args.get("json", True)),
    )
    return codegraph_response(payload)


def run_codegraph_files(args: JsonObject) -> JsonObject:
    payload = codegraph_files_listing(
        cwd(args),
        path=str(args["path"]) if args.get("path") else None,
        fmt=str(args["format"]) if args.get("format") else None,
        filter_pattern=str(args["filter"]) if args.get("filter") else None,
        max_depth=int(args["max_depth"]) if args.get("max_depth") is not None else None,
        json_output=bool(args.get("json", True)),
    )
    return codegraph_response(payload)


def run_codegraph_status(args: JsonObject) -> JsonObject:
    payload = codegraph_status_command(cwd(args))
    if codegraph_native_sqlite_broken(payload.get("stdout", "") or payload.get("stderr", "")):
        payload = dict(payload)
        payload["native_sqlite_broken"] = True
        existing_hint = payload.get("hint") or ""
        payload["hint"] = (existing_hint + "\n\n" + CODEGRAPH_NATIVE_SQLITE_HINT).strip()
    return codegraph_response(_attach_codegraph_freshness(payload, args))


def run_codegraph_init(args: JsonObject) -> JsonObject:
    """Initialize CodeGraph; when index=true, dispatch indexing in the background.

    Synchronous `codegraph init` is fast (creates `.codegraph/` and writes a
    small scaffold) and stays inline. When the caller asks for `index=true`
    we run init synchronously, then fork `codegraph index` as a detached
    subprocess so the MCP transport returns immediately. The agent polls
    `puppetmaster_codegraph_status` to watch indexing progress.
    """
    target_cwd = cwd(args)
    init_payload = codegraph_init_command(target_cwd, index=False)
    if not init_payload.get("ok", False):
        return codegraph_response(init_payload)
    if not args.get("index", False):
        return codegraph_response(init_payload)
    index_payload = _spawn_codegraph_indexer(args, target_cwd)
    init_payload = dict(init_payload)
    init_payload["index_run"] = index_payload
    return codegraph_response(init_payload)


def run_codegraph_index(args: JsonObject) -> JsonObject:
    """Dispatch `codegraph index` in the background; never block stdio."""
    target_cwd = cwd(args)
    if not codegraph_available():
        return codegraph_response(
            {
                "ok": False,
                "command": "codegraph index",
                "cwd": target_cwd,
                "error": CODEGRAPH_MISSING_HINT,
            }
        )
    if foreign_index_root(target_cwd) is not None:  # `codegraph index` would index that folder.
        return codegraph_response(
            {
                "ok": False,
                "command": "codegraph index",
                "cwd": target_cwd,
                "error": CODEGRAPH_NOT_INITIALIZED_HINT,
            }
        )
    payload = _spawn_codegraph_indexer(args, target_cwd)
    return codegraph_response(payload)


def run_repair_codegraph(args: JsonObject) -> JsonObject:
    """Rebuild better-sqlite3 against Cursor's bundled Node.

    Designed for agent self-healing: when puppetmaster_codegraph_status
    surfaces the native-SQLite-broken hint, the agent can call this tool
    directly with no arguments and get a structured success/failure
    payload back. We delegate to ``codegraph_repair.repair_codegraph_sqlite``
    so the CLI command and the MCP tool share identical behaviour.
    """
    verify_cwd = args.get("verify_cwd")
    if not verify_cwd:
        verify_cwd = cwd(args)
    cursor_node = args.get("cursor_node")
    codegraph_install = args.get("codegraph_install")
    npm_command = args.get("npm_command") or "npm"
    rebuild_timeout = args.get("rebuild_timeout_seconds") or 180
    verify = bool(args.get("verify", True))
    result = repair_codegraph_sqlite(
        cursor_node=cursor_node if isinstance(cursor_node, str) and cursor_node else None,
        codegraph_install=(
            codegraph_install
            if isinstance(codegraph_install, str) and codegraph_install
            else None
        ),
        npm_command=str(npm_command),
        rebuild_timeout_seconds=int(rebuild_timeout),
        verify=verify,
        verify_cwd=str(verify_cwd) if verify_cwd else None,
    )
    payload = result.to_payload()
    payload.setdefault("command", "npm rebuild better-sqlite3")
    return codegraph_response(payload)


def run_mcp_status(args: JsonObject) -> JsonObject:
    """Report every tracked Puppetmaster MCP server on this machine.

    The payload mirrors the CLI output so an agent can render it
    directly. We always prune dead tracking files first so the answer
    is fresh — there's no point reporting servers we already know are
    gone.
    """
    try:
        cleaned = registry_prune_dead()
    except Exception:
        cleaned = []
    snapshot = registry_summarize(registry_list_entries())
    snapshot["self_pid"] = os.getpid()
    snapshot["pruned_dead"] = [entry.to_payload() for entry in cleaned]
    if snapshot.get("code_stale"):
        snapshot["hint"] = (
            f"{snapshot['code_stale']} MCP server(s) are running pre-upgrade code "
            f"(installed {snapshot.get('installed_version')}). Restart them — toggle "
            "the MCP server in your client, or run `puppetmaster mcp cleanup "
            "--kill-stale` — so the new code takes effect."
        )
    snapshot["ok"] = True
    return _mcp_diagnostic_response(snapshot)


def run_mcp_cleanup(args: JsonObject) -> JsonObject:
    """Prune dead tracking files and optionally kill stale-but-alive MCP servers.

    Defensive defaults: ``kill_stale`` is opt-in, the current PID is
    never signalled, and we surface the before/after snapshots so the
    caller can see exactly what changed.
    """
    before = registry_summarize(registry_list_entries())
    try:
        pruned = registry_prune_dead()
    except Exception as exc:
        return _mcp_diagnostic_response(
            {
                "ok": False,
                "error": f"prune_dead failed: {exc}",
                "before": before,
            }
        )
    killed: list = []
    selected_killed: list = []
    refused: list = []
    pids = args.get("pids")
    workspace = args.get("workspace")
    idle_after = args.get("idle_after_seconds")
    has_selector = bool(pids) or workspace is not None or idle_after is not None
    if has_selector:
        try:
            selected = registry_kill_selected(
                pids=pids,
                workspace=workspace,
                idle_after_seconds=float(idle_after) if idle_after is not None else None,
                self_pid=os.getpid(),
            )
        except Exception as exc:
            return _mcp_diagnostic_response(
                {
                    "ok": False,
                    "error": f"selected cleanup failed: {exc}",
                    "before": before,
                    "pruned": [entry.to_payload() for entry in pruned],
                }
            )
        selected_killed = [entry.to_payload() for entry in selected.killed]
        refused = selected.refused
    if bool(args.get("kill_stale", False)):
        stale_after = float(args.get("stale_after_seconds") or 300)
        try:
            killed_entries = registry_kill_stale(
                stale_after_seconds=stale_after,
                self_pid=os.getpid(),
            )
        except Exception as exc:
            return _mcp_diagnostic_response(
                {
                    "ok": False,
                    "error": f"kill_stale failed: {exc}",
                    "before": before,
                    "pruned": [entry.to_payload() for entry in pruned],
                }
            )
        killed = [entry.to_payload() for entry in killed_entries]
    after = registry_summarize(registry_list_entries())
    return _mcp_diagnostic_response(
        {
            "ok": True,
            "before": before,
            "after": after,
            "pruned": [entry.to_payload() for entry in pruned],
            "killed": killed,
            "selected_killed": selected_killed,
            "refused": refused,
            "self_pid": os.getpid(),
        }
    )


def _mcp_diagnostic_response(payload: JsonObject) -> JsonObject:
    """Wrap an MCP registry payload in the standard tool-result envelope."""
    return {
        "content": [{"type": "text", "text": json.dumps(payload, indent=2)}],
        "isError": not payload.get("ok", False),
    }


def _spawn_codegraph_indexer(args: JsonObject, target_cwd: str) -> JsonObject:
    """Launch `codegraph index` as a detached background process.

    Returns a JSON payload with the run metadata. Acquires the
    per-repo indexer lock first — if another indexer is already
    running against the **same repo's** SQLite DB, we fail fast
    instead of stacking work onto a broken SQLite. Different repos
    (post-v0.5.5) run in parallel because they have separate DBs.
    The lock is released by an atexit hook in the launched process;
    a stale lock left by a killed indexer is auto-cleared on the
    next acquire by the staleness check.
    """
    lock_path = codegraph_lock_path(target_cwd)
    try:
        lock = acquire_codegraph_lock(lock_path=lock_path)
    except CodegraphLockBusy as exc:
        return {
            "ok": False,
            "command": "codegraph index",
            "cwd": target_cwd,
            "error": str(exc),
            "lock_path": str(exc.lock_path),
            "holder_pid": exc.holder_pid,
        }
    # We acquired the lock just to validate availability; the background
    # process will re-acquire and hold it for its lifetime. Release the
    # parent's handle now so the child can take ownership cleanly.
    lock.release()

    state_dir = str(mcp_state_dir(args))
    run_dir = Path(state_dir) / "mcp-runs"
    run_id, stdout_path, stderr_path, stdout_handle, stderr_handle = reserve_run_logs(
        run_dir, "codegraph_index"
    )
    launcher = module_argv("puppetmaster.codegraph_index_runner", target_cwd, str(lock_path))
    try:
        process = subprocess.Popen(
            launcher,
            cwd=target_cwd,
            env=launcher_environment(args),
            stdin=subprocess.DEVNULL,
            stdout=stdout_handle,
            stderr=stderr_handle,
            text=True,
            start_new_session=True,
        )
    except OSError:
        # Popen failed (e.g. bad executable); don't leak the open log handles.
        stdout_handle.close()
        stderr_handle.close()
        raise
    _track_async_process(process)
    stdout_handle.close()
    stderr_handle.close()
    return {
        "ok": True,
        "command": "codegraph index",
        "cwd": target_cwd,
        "run_id": run_id,
        "pid": process.pid,
        "stdout_path": str(stdout_path),
        "stderr_path": str(stderr_path),
        "lock_path": str(lock_path),
        "next_steps": [
            "Call puppetmaster_codegraph_status to watch index progress.",
            f"Tail {stdout_path} for raw indexer output if status looks stuck.",
        ],
    }


def codegraph_response(payload: JsonObject) -> JsonObject:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, indent=2)}],
        "isError": not payload.get("ok", False),
    }


def _platform_lock_preflight(adapter: str) -> Optional[JsonObject]:
    """Fail a platform-specific verb fast when its platform is lock-disabled.

    The orchestrator's task-creation gate is the hard guarantee; this check
    exists so the caller learns the remediation in the same turn instead of
    spawning a launcher that fails a moment later.
    """
    from puppetmaster import platform_lock

    if platform_lock.is_adapter_enabled(adapter):
        return None
    return tool_error(
        f"the {adapter!r} platform is disabled by the platform lock.",
        {
            "enabled": sorted(platform_lock.enabled_adapters()),
            "fix": f"puppetmaster platform enable {adapter}",
            "alternative": (
                "use puppetmaster_start_swarm / puppetmaster_start_implement, "
                "which pick an enabled platform automatically"
            ),
        },
    )


def _prepare_playbook(args: JsonObject) -> Optional[JsonObject]:
    """Resolve/validate a universal playbook on MCP args. None means proceed."""
    from puppetmaster.playbooks import PLAYBOOK_IDS, apply_playbook_to_mapping

    try:
        apply_playbook_to_mapping(args)
    except ValueError as exc:
        return tool_error(str(exc), {"valid_playbooks": list(PLAYBOOK_IDS)})
    return None


def run_cursor(
    args: JsonObject, review: bool = False, plan: bool = False, implement: bool = False
) -> JsonObject:
    locked = _platform_lock_preflight("cursor")
    if locked is not None:
        return locked
    blocked_playbook = _prepare_playbook(args)
    if blocked_playbook is not None:
        return blocked_playbook
    if implement:
        blocked = _full_edit_workspace(args)
        if blocked is not None:
            return blocked
    return run_worker_cli(cursor_command(args, review=review, plan=plan, implement=implement), args)


def start_cursor(
    args: JsonObject, review: bool = False, plan: bool = False, implement: bool = False
) -> JsonObject:
    locked = _platform_lock_preflight("cursor")
    if locked is not None:
        return locked
    blocked_playbook = _prepare_playbook(args)
    if blocked_playbook is not None:
        return blocked_playbook
    if implement:
        blocked = _full_edit_workspace(args)
        if blocked is not None:
            return blocked
    return start_cli(cursor_command(args, review=review, plan=plan, implement=implement), args)


def cursor_command(
    args: JsonObject, review: bool = False, plan: bool = False, implement: bool = False
) -> list[str]:
    goal = require_string(args, "goal")
    command = ["cursor", goal, "--cwd", cwd(args)]
    if implement:
        # Full-edit run: no --dry-run, let the agent modify the tree and capture
        # the diff as a PATCH artifact.
        command.append("--implement")
        if args.get("allow_dirty"):
            command.append("--allow-dirty")
        if args.get("allow_non_worktree"):
            command.append("--allow-non-worktree")
    else:
        command.append("--dry-run")
        if review:
            command.append("--review")
        if plan:
            command.append("--plan")
    model = args.get("model")
    if model:
        command.extend(["--model", str(model)])
    timeout_seconds = args.get("timeout_seconds")
    if timeout_seconds:
        command.extend(["--timeout-seconds", str(timeout_seconds)])
    disable_memory = args.get("disable_memory")
    if disable_memory is True or (disable_memory is None and (review or plan)):
        command.append("--disable-memory")
    _append_routing_cli_flags(command, args)
    _append_quality_cli_flags(command, args)
    _append_budget_cli_flags(command, args)
    return command


def _full_edit_workspace(args: JsonObject) -> Optional[JsonObject]:
    """Prepare the checkout a full-edit verb runs in; None means proceed.

    With ``isolate``, the job gets its own worktree and branch first (see
    :mod:`puppetmaster.isolated_worktree`) and ``args["cwd"]`` points there;
    the start/run result reports it under ``isolated_worktree``.

    Then fail fast when cwd is not inside a git work tree.

    The worker-level guard (:func:`puppetmaster.adapters.worktree_guard`)
    already blocks these runs, but only *after* a worker has spawned — the
    caller experiences a failed job it then has to investigate (field
    report: "use puppetmaster to..." in a non-git experiment dir). Checking
    at the verb means the agent learns the remediation in the same turn and
    no worker is wasted. Indeterminate results (no git binary, timeout)
    return ``None`` and defer to the worker-level guard rather than blocking
    a run the guard might allow.
    """
    if args.get("isolate"):
        from puppetmaster.isolated_worktree import create_isolated_worktree

        try:
            made = create_isolated_worktree(cwd(args), mcp_state_dir(args))
        except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
            return tool_error(
                f"Could not create an isolated worktree: {exc}. isolate needs cwd inside a "
                "git repository with at least one commit.",
                {"failure": "isolation_failed", "cwd": cwd(args)},
            )
        args["cwd"] = made["cwd"]
        args["_isolation"] = made
        return None
    if args.get("allow_non_worktree"):
        return None
    directory = cwd(args)
    try:
        completed = subprocess.run(
            ["git", "-C", directory, "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if completed.returncode == 0 and completed.stdout.strip() == "true":
        return None
    return tool_error(
        "cwd is not inside a git work tree, and full-edit runs need one for "
        "clean-tree gating and diff attribution. Fix: run `git init` in the "
        "directory (restores diff capture), point cwd at an existing repo, or "
        "pass allow_non_worktree=true to run with a file manifest instead of a git diff.",
        {"failure": "not_a_worktree", "cwd": directory},
    )


# Adapters that can run a full-edit "implement" worker, in the order the generic
# `puppetmaster_start_implement` verb prefers when several are enabled. Codex is
# last (cursor/claude are the daily drivers) but is a full-edit, PATCH-producing
# adapter, so a codex-only platform lock can still use the generic verb.
# Canonical order lives in puppetmaster.workers (single source of truth); aliased
# here for the local helpers that still reference the name.
from puppetmaster.workers import IMPLEMENT_ADAPTER_PRIORITY as _IMPLEMENT_ADAPTER_PRIORITY


def _implement_command(args: JsonObject, adapter: str) -> list[str]:
    if adapter == "cursor":
        return cursor_command(args, implement=True)
    if adapter == "claude-code":
        return claude_command(args)
    if adapter == "codex":
        return codex_command(args)
    if adapter == "hermes":
        return hermes_command(args, implement=True)
    if adapter == "antigravity":
        return antigravity_command(args, implement=True)
    if adapter == "agentic":
        return agentic_command(args, implement=True)
    raise ValueError(f"adapter {adapter!r} has no implement command")


def codex_command(args: JsonObject) -> list[str]:
    goal = require_string(args, "goal")
    command = ["codex", goal, "--cwd", cwd(args)]
    if args.get("model"):
        command.extend(["--model", str(args["model"])])
    if args.get("sandbox"):
        command.extend(["--sandbox", str(args["sandbox"])])
    if args.get("approval_policy"):
        command.extend(["--approval-policy", str(args["approval_policy"])])
    if args.get("timeout_seconds"):
        command.extend(["--timeout-seconds", str(args["timeout_seconds"])])
    if args.get("allow_dirty"):
        command.append("--allow-dirty")
    if args.get("allow_non_worktree"):
        command.append("--allow-non-worktree")
    if args.get("executable"):
        command.extend(["--executable", str(args["executable"])])
    if args.get("dangerously_bypass_approvals_and_sandbox"):
        command.append("--dangerously-bypass-approvals-and-sandbox")
    if args.get("disable_codegraph"):
        command.append("--disable-codegraph")
    if args.get("disable_memory"):
        command.append("--disable-memory")
    _append_routing_cli_flags(command, args)
    _append_quality_cli_flags(command, args)
    _append_budget_cli_flags(command, args)
    return command


def hermes_command(args: JsonObject, implement: bool = True) -> list[str]:
    prompt = require_string(args, "goal")
    command = ["hermes", prompt, "--cwd", cwd(args)]
    command.extend(["--mode", "implement" if implement else "analyze"])
    if args.get("model"):
        command.extend(["--model", str(args["model"])])
    if args.get("provider"):
        command.extend(["--provider", str(args["provider"])])
    if args.get("max_turns") is not None:
        command.extend(["--max-turns", str(args["max_turns"])])
    if args.get("toolsets"):
        command.extend(["--toolsets", str(args["toolsets"])])
    if args.get("timeout_seconds"):
        command.extend(["--timeout-seconds", str(args["timeout_seconds"])])
    if args.get("executable"):
        command.extend(["--executable", str(args["executable"])])
    if args.get("allow_dirty"):
        command.append("--allow-dirty")
    if args.get("allow_non_worktree"):
        command.append("--allow-non-worktree")
    if args.get("use_hermes_rules"):
        command.append("--use-hermes-rules")
    if args.get("disable_codegraph"):
        command.append("--disable-codegraph")
    _append_routing_cli_flags(command, args)
    _append_quality_cli_flags(command, args)
    _append_budget_cli_flags(command, args)
    return command


def antigravity_command(args: JsonObject, implement: bool = True) -> list[str]:
    prompt = require_string(args, "goal")
    command = ["antigravity", prompt, "--cwd", cwd(args)]
    command.extend(["--mode", "implement" if implement else "analyze"])
    if args.get("model"):
        command.extend(["--model", str(args["model"])])
    if args.get("effort"):
        command.extend(["--effort", str(args["effort"])])
    if args.get("timeout_seconds"):
        command.extend(["--timeout-seconds", str(args["timeout_seconds"])])
    if args.get("executable"):
        command.extend(["--executable", str(args["executable"])])
    if args.get("allow_dirty"):
        command.append("--allow-dirty")
    if args.get("allow_non_worktree"):
        command.append("--allow-non-worktree")
    if args.get("disable_codegraph"):
        command.append("--disable-codegraph")
    _append_routing_cli_flags(command, args)
    _append_quality_cli_flags(command, args)
    _append_budget_cli_flags(command, args)
    return command


def _no_implement_tool_error(exc: "NoImplementAdapterError") -> JsonObject:
    details: JsonObject = {"enabled": sorted(exc.enabled)}
    if exc.requested is not None:
        details["requested"] = exc.requested
        details["fix"] = exc.fix or ("puppetmaster platform enable " + exc.requested)
    elif exc.fix:
        details["fix"] = exc.fix
    return tool_error(str(exc), details)


def start_implement(args: JsonObject) -> JsonObject:

    """Platform-agnostic implement: pick the full-edit adapter for whichever
    platform the user is locked to, so `implement` works no matter which single
    platform is enabled (not Claude-Code-only)."""
    from puppetmaster import platform_lock
    from puppetmaster.workers import NoImplementAdapterError, pick_implement_adapter

    blocked_playbook = _prepare_playbook(args)
    if blocked_playbook is not None:
        return blocked_playbook
    enabled = platform_lock.enabled_adapters()
    try:
        adapter = pick_implement_adapter(enabled, args.get("adapter"))
    except NoImplementAdapterError as exc:
        return _no_implement_tool_error(exc)
    blocked = _full_edit_workspace(args)
    if blocked is not None:
        return blocked
    result = start_cli(_implement_command(args, adapter), args)
    if isinstance(result, dict):
        result.setdefault("implement_adapter", adapter)
    return result


def _review_command(args: JsonObject, adapter: str) -> list[str]:
    """Build one read-only review assignment through the analysis runtime.

    Platform CLIs do not share Cursor's ``--review``/``--dry-run`` flags. The
    analysis-swarm builder already knows how to express read-only work for every
    supported adapter, so generic review uses that common contract with exactly
    one structured ``review`` role.
    """
    goal = require_string(args, "goal")
    roles: list[object] = [{"role": "review", "instruction": goal}]
    config_path = write_generated_swarm_config(args, roles, adapter)
    command = ["run", goal, "--config", str(config_path)]
    worker_mode = args.get("worker_mode")
    if worker_mode:
        command.extend(["--worker-mode", str(worker_mode)])
    _append_swarm_timeout_flags(command, args)
    _append_swarm_memory_flags(command, args)
    _append_label_flag(command, args)
    _append_budget_cli_flags(command, args)
    return command


def _resolve_review_adapter(args: JsonObject) -> tuple[Optional[str], Optional[JsonObject]]:
    """Resolve explicit/configured review policy once for sync and async verbs."""
    from puppetmaster import platform_lock
    from puppetmaster.workers import NoReviewAdapterError, REVIEW_ADAPTERS, pick_review_adapter

    explicit_adapter = args.get("adapter")
    explicit_platform = args.get("platform")
    if (
        explicit_adapter
        and explicit_platform
        and str(explicit_adapter) != str(explicit_platform)
    ):
        return None, tool_error(
            "pass only one of adapter or platform for generic review dispatch."
        )

    enabled = platform_lock.enabled_adapters()
    configured_default = platform_lock.get_default_reviewer()
    requested = explicit_adapter or explicit_platform
    try:
        adapter = pick_review_adapter(enabled, requested, configured_default)
    except NoReviewAdapterError as exc:
        valid_enabled = [name for name in REVIEW_ADAPTERS if name in exc.enabled]
        details: JsonObject = {
            "enabled_review_platforms": valid_enabled,
            "configure": "puppetmaster platform reviewer <platform>",
        }
        if exc.requested is not None:
            details["requested"] = exc.requested
        if exc.configured_default is not None:
            details["configured_default"] = exc.configured_default
        return None, tool_error(str(exc), details)
    return adapter, None


def start_review(args: JsonObject) -> JsonObject:
    """Platform-agnostic review: resolve the reviewer adapter from explicit request,
    configured default, or fail closed with actionable guidance. Generic review
    dispatch works no matter which platform is enabled and configured."""
    blocked_playbook = _prepare_playbook(args)
    if blocked_playbook is not None:
        return blocked_playbook
    adapter, blocked = _resolve_review_adapter(args)
    if blocked is not None:
        return blocked
    assert adapter is not None
    try:
        command = _review_command(args, adapter)
    except Exception as exc:
        ambiguous = _ambiguous_model_pin_tool_error(exc, args.get("model"))
        if ambiguous is not None:
            return ambiguous
        raise
    result = start_cli(command, args)
    if isinstance(result, dict):
        result.setdefault("review_adapter", adapter)
    return result


def run_review(args: JsonObject) -> JsonObject:
    """Synchronous platform-agnostic review: resolve the adapter and wait for completion."""
    blocked_playbook = _prepare_playbook(args)
    if blocked_playbook is not None:
        return blocked_playbook
    adapter, blocked = _resolve_review_adapter(args)
    if blocked is not None:
        return blocked
    assert adapter is not None
    try:
        command = _review_command(args, adapter)
    except Exception as exc:
        ambiguous = _ambiguous_model_pin_tool_error(exc, args.get("model"))
        if ambiguous is not None:
            return ambiguous
        raise
    return run_worker_cli(command, args)


def edit_command(args: JsonObject) -> list[str]:
    """Build the ``puppetmaster edit`` CLI invocation from MCP args."""
    instruction = require_string(args, "instruction")
    command = ["edit", instruction, "--cwd", cwd(args)]
    if args.get("adapter"):
        command.extend(["--adapter", str(args["adapter"])])
    if args.get("model"):
        command.extend(["--model", str(args["model"])])
    if args.get("provider"):
        command.extend(["--provider", str(args["provider"])])
    if args.get("timeout_seconds"):
        command.extend(["--timeout-seconds", str(args["timeout_seconds"])])
    if args.get("routing_policy"):
        command.extend(["--routing-policy", str(args["routing_policy"])])
    if args.get("auto_route") is False:
        command.append("--no-auto-route")
    elif args.get("auto_route") is True:
        command.append("--auto-route")
    if args.get("disable_codegraph"):
        command.append("--disable-codegraph")
    if args.get("executable"):
        command.extend(["--executable", str(args["executable"])])
    append_allowed_models_cli_flags(
        command, allowed_model_ids_list_from_mapping(args)
    )
    _append_quality_cli_flags(command, args)
    _append_budget_cli_flags(command, args)
    return command


def run_edit(args: JsonObject) -> JsonObject:
    """Lightweight single in-place edit — runs SYNCHRONOUSLY and returns the diff.

    Unlike ``start_implement`` (async, frontier-capable, optionally isolated), this
    is the snappy verb for one focused change: cheapest sufficient model, CodeGraph
    to locate the site, edits the working tree in place, and blocks until the diff
    is ready so the caller sees the result immediately. A PATCH artifact is still
    captured for review/revert. Validate the adapter up front so a disabled/invalid
    platform fails with the same precise guidance as the implement verbs.
    """
    from puppetmaster import platform_lock
    from puppetmaster.workers import NoImplementAdapterError, pick_implement_adapter

    enabled = platform_lock.enabled_adapters()
    try:
        pick_implement_adapter(enabled, args.get("adapter"))
    except NoImplementAdapterError as exc:
        return _no_implement_tool_error(exc)
    return run_cli(edit_command(args), args)


def browser_swarm_command(args: JsonObject) -> list[str]:
    """Build the ``puppetmaster browser`` CLI invocation from MCP args.

    ``tasks`` is required and may be a single string or a list of strings; each
    becomes one parallel browser worker.
    """
    raw_tasks = args.get("tasks")
    if isinstance(raw_tasks, str):
        tasks = [raw_tasks]
    elif isinstance(raw_tasks, (list, tuple)):
        tasks = [str(t) for t in raw_tasks if str(t).strip()]
    else:
        tasks = []
    if not tasks:
        raise ValueError("browser: 'tasks' must be a non-empty string or list of strings")
    command = ["browser", *tasks, "--cwd", cwd(args)]
    if args.get("adapter"):
        command.extend(["--adapter", str(args["adapter"])])
    if args.get("model"):
        command.extend(["--model", str(args["model"])])
    if args.get("provider"):
        command.extend(["--provider", str(args["provider"])])
    if args.get("toolsets"):
        command.extend(["--toolsets", str(args["toolsets"])])
    if args.get("min_capability") is not None:
        command.extend(["--min-capability", str(args["min_capability"])])
    if args.get("timeout_seconds"):
        command.extend(["--timeout-seconds", str(args["timeout_seconds"])])
    if args.get("routing_policy"):
        command.extend(["--routing-policy", str(args["routing_policy"])])
    if args.get("worker_mode"):
        command.extend(["--worker-mode", str(args["worker_mode"])])
    if args.get("executable"):
        command.extend(["--executable", str(args["executable"])])
    _append_budget_cli_flags(command, args)
    return command


def start_browser_swarm(args: JsonObject) -> JsonObject:
    """Start a browser-QA swarm asynchronously and return job_id immediately.

    Hermes is preferred; agentic/OpenRouter is the CDP fallback. Validates
    that a browser-capable adapter is enabled before dispatching, so a
    platform-locked host gets a precise error instead of workers that
    silently cannot carry the toolset.
    """
    from puppetmaster.browser import BrowserAdapterUnavailable, resolve_browser_adapter

    try:
        resolve_browser_adapter(args.get("adapter") if args.get("adapter") else None)
    except BrowserAdapterUnavailable as exc:
        details: JsonObject = {"enabled": sorted(exc.enabled)}
        if exc.requested is not None:
            details["requested"] = exc.requested
        if exc.fix:
            details["fix"] = exc.fix
        return tool_error(str(exc), details)
    try:
        command = browser_swarm_command(args)
    except ValueError as exc:
        return tool_error(str(exc))
    return start_cli(command, args)


def prewalk_command(args: JsonObject) -> list[str]:
    """Build the ``puppetmaster prewalk`` CLI invocation from MCP args."""
    goal = require_string(args, "goal")
    command = ["prewalk", goal, "--cwd", cwd(args)]
    if args.get("adapter"):
        command.extend(["--adapter", str(args["adapter"])])
    if args.get("plan_adapter"):
        command.extend(["--plan-adapter", str(args["plan_adapter"])])
    if args.get("verify_adapter"):
        command.extend(["--verify-adapter", str(args["verify_adapter"])])
    if args.get("model"):
        command.extend(["--model", str(args["model"])])
    if args.get("plan_model"):
        command.extend(["--plan-model", str(args["plan_model"])])
    if args.get("verify_model"):
        command.extend(["--verify-model", str(args["verify_model"])])
    if args.get("timeout_seconds"):
        command.extend(["--timeout-seconds", str(args["timeout_seconds"])])
    if args.get("verify_timeout_seconds"):
        command.extend(
            ["--verify-timeout-seconds", str(args["verify_timeout_seconds"])]
        )
    if args.get("auto_route") is False:
        command.append("--no-auto-route")
    append_allowed_models_cli_flags(
        command, allowed_model_ids_list_from_mapping(args)
    )
    if args.get("allow_dirty"):
        command.append("--allow-dirty")
    if args.get("allow_non_worktree"):
        command.append("--allow-non-worktree")
    if args.get("disable_codegraph"):
        command.append("--disable-codegraph")
    if args.get("disable_memory"):
        command.append("--disable-memory")
    if args.get("worker_mode"):
        command.extend(["--worker-mode", str(args["worker_mode"])])
    _append_budget_cli_flags(command, args)
    return command


def start_prewalk(args: JsonObject) -> JsonObject:
    """Start a plan→implement→verify prewalk asynchronously.

    Validates that an implement-capable adapter is available (same gate as
    ``start_implement`` / ``edit``), optionally enforces the clean-tree
    worktree preflight for the implement stage, then returns ``job_id``.
    """
    from puppetmaster import platform_lock
    from puppetmaster.workers import NoImplementAdapterError, pick_implement_adapter

    enabled = platform_lock.enabled_adapters()
    try:
        pick_implement_adapter(enabled, args.get("adapter"))
    except NoImplementAdapterError as exc:
        return _no_implement_tool_error(exc)
    if args.get("isolate") or (not args.get("allow_dirty") and not args.get("allow_non_worktree")):
        blocked = _full_edit_workspace(args)
        if blocked is not None:
            return blocked
    return start_cli(prewalk_command(args), args)


def run_claude(args: JsonObject) -> JsonObject:
    locked = _platform_lock_preflight("claude-code")
    if locked is not None:
        return locked
    blocked = _full_edit_workspace(args)
    if blocked is not None:
        return blocked
    return run_worker_cli(claude_command(args), args)


def start_claude(args: JsonObject) -> JsonObject:
    locked = _platform_lock_preflight("claude-code")
    if locked is not None:
        return locked
    blocked = _full_edit_workspace(args)
    if blocked is not None:
        return blocked
    return start_cli(claude_command(args), args)


def _codex_is_write_capable(args: JsonObject) -> bool:
    # Mirrors the adapter: a read-only sandbox can't mutate the tree, so the
    # worktree requirement doesn't apply (unless the sandbox is bypassed).
    sandbox = str(args.get("sandbox") or "workspace-write")
    return sandbox != "read-only" or bool(
        args.get("dangerously_bypass_approvals_and_sandbox")
    )


def run_codex(args: JsonObject) -> JsonObject:
    locked = _platform_lock_preflight("codex")
    if locked is not None:
        return locked
    if _codex_is_write_capable(args):
        blocked = _full_edit_workspace(args)
        if blocked is not None:
            return blocked
    return run_worker_cli(codex_command(args), args)


def start_codex(args: JsonObject) -> JsonObject:
    locked = _platform_lock_preflight("codex")
    if locked is not None:
        return locked
    if _codex_is_write_capable(args):
        blocked = _full_edit_workspace(args)
        if blocked is not None:
            return blocked
    return start_cli(codex_command(args), args)


def _agentic_is_write_capable(args: JsonObject) -> bool:
    mode = str(args.get("mode") or "implement").strip().lower()
    return mode == "implement" or bool(args.get("implement"))


def run_agentic(args: JsonObject) -> JsonObject:
    locked = _platform_lock_preflight("agentic")
    if locked is not None:
        return locked
    if _agentic_is_write_capable(args):
        blocked = _full_edit_workspace(args)
        if blocked is not None:
            return blocked
    return run_worker_cli(agentic_command(args), args)


def start_agentic(args: JsonObject) -> JsonObject:
    locked = _platform_lock_preflight("agentic")
    if locked is not None:
        return locked
    if _agentic_is_write_capable(args):
        blocked = _full_edit_workspace(args)
        if blocked is not None:
            return blocked
    return start_cli(agentic_command(args), args)


def agentic_command(args: JsonObject, implement: Optional[bool] = None) -> list[str]:
    goal = require_string(args, "goal")
    command = ["agentic", goal, "--cwd", cwd(args)]
    if implement is not None:
        command.extend(["--mode", "implement" if implement else "analyze"])
    elif args.get("mode"):
        command.extend(["--mode", str(args["mode"])])
    if args.get("provider"):
        command.extend(["--provider", str(args["provider"])])
    if args.get("model"):
        command.extend(["--model", str(args["model"])])
    if args.get("max_turns") is not None:
        command.extend(["--max-turns", str(int(args["max_turns"]))])
    if args.get("timeout_seconds"):
        command.extend(["--timeout-seconds", str(args["timeout_seconds"])])
    if args.get("temperature") is not None:
        command.extend(["--temperature", str(float(args["temperature"]))])
    if args.get("reasoning_effort"):
        command.extend(["--reasoning-effort", str(args["reasoning_effort"])])
    if args.get("allow_dirty"):
        command.append("--allow-dirty")
    if args.get("allow_non_worktree"):
        command.append("--allow-non-worktree")
    if args.get("disable_codegraph"):
        command.append("--disable-codegraph")
    if args.get("disable_memory"):
        command.append("--disable-memory")
    _append_routing_cli_flags(command, args)
    _append_quality_cli_flags(command, args)
    _append_budget_cli_flags(command, args)
    return command


def _quality_schema_properties() -> JsonObject:
    return {
        "review_loop": {
            "type": "boolean",
            "description": (
                "Re-run the same adapter/model on a dirty tree when review "
                "rejects the diff. Bounded; does not multiply with model-tier "
                "auto-escalation."
            ),
        },
        "review_loop_limit": {
            "type": "integer",
            "description": "Max same-adapter review repairs (default 3, cap 10).",
        },
        "cleanup": {
            "type": "boolean",
            "description": "Best-effort lint --fix on edited paths after the worker returns.",
        },
        "cleanup_max_usd": {
            "type": "number",
            "description": "Optional USD cap for a cheap-model cleanup pass.",
        },
        "native_steer": {
            "type": "boolean",
            "description": "Codex only: use app-server so queued steers can reach the active turn.",
        },
    }


def _append_quality_cli_flags(command: list[str], args: JsonObject) -> None:
    if args.get("review_loop"):
        command.append("--review-loop")
    if args.get("review_loop_limit") is not None:
        command.extend(["--review-loop-limit", str(args["review_loop_limit"])])
    if args.get("cleanup"):
        command.append("--cleanup")
    if args.get("cleanup_max_usd") is not None:
        command.extend(["--cleanup-max-usd", str(args["cleanup_max_usd"])])
    if args.get("native_steer"):
        command.append("--native-steer")


def _append_routing_cli_flags(command: list[str], args: JsonObject) -> None:
    if args.get("auto_route"):
        command.append("--auto-route")
    if args.get("routing_policy"):
        command.extend(["--routing-policy", str(args["routing_policy"])])
    if args.get("max_cost_usd") is not None:
        command.extend(["--max-cost-usd", str(args["max_cost_usd"])])
    if args.get("min_capability") is not None:
        command.extend(["--min-capability", str(args["min_capability"])])
    if args.get("playbook"):
        command.extend(["--playbook", str(args["playbook"])])
    if args.get("ratchet_command"):
        command.extend(["--ratchet-command", str(args["ratchet_command"])])
    if args.get("metric"):
        command.extend(["--metric", str(args["metric"])])
    append_allowed_models_cli_flags(
        command, allowed_model_ids_list_from_mapping(args)
    )


def claude_command(args: JsonObject) -> list[str]:
    goal = require_string(args, "goal")
    command = [
        "claude",
        goal,
        "--cwd",
        cwd(args),
        "--permission-mode",
        str(args.get("permission_mode") or "acceptEdits"),
    ]
    if args.get("model"):
        command.extend(["--model", str(args["model"])])
    if args.get("timeout_seconds"):
        command.extend(["--timeout-seconds", str(args["timeout_seconds"])])
    if args.get("allow_dirty"):
        command.append("--allow-dirty")
    if args.get("allow_non_worktree"):
        command.append("--allow-non-worktree")
    if args.get("disable_memory"):
        command.append("--disable-memory")
    _append_routing_cli_flags(command, args)
    _append_quality_cli_flags(command, args)
    _append_budget_cli_flags(command, args)
    return command


def run_openai(args: JsonObject) -> JsonObject:
    locked = _platform_lock_preflight("openai")
    if locked is not None:
        return locked
    return run_worker_cli(openai_command(args), args)


def start_openai(args: JsonObject) -> JsonObject:
    locked = _platform_lock_preflight("openai")
    if locked is not None:
        return locked
    return start_cli(openai_command(args), args)


def openai_command(args: JsonObject) -> list[str]:
    goal = require_string(args, "goal")
    command = ["openai", goal, "--cwd", cwd(args)]
    if args.get("model"):
        command.extend(["--model", str(args["model"])])
    if args.get("timeout_seconds"):
        command.extend(["--timeout-seconds", str(args["timeout_seconds"])])
    if args.get("openai_base_url"):
        command.extend(["--base-url", str(args["openai_base_url"])])
    if args.get("openai_organization"):
        command.extend(["--organization", str(args["openai_organization"])])
    if args.get("max_output_tokens") is not None:
        command.extend(["--max-output-tokens", str(int(args["max_output_tokens"]))])
    if args.get("legacy_max_tokens"):
        command.append("--legacy-max-tokens")
    if args.get("temperature") is not None:
        command.extend(["--temperature", str(float(args["temperature"]))])
    if args.get("reasoning_effort"):
        command.extend(["--reasoning-effort", str(args["reasoning_effort"])])
    if args.get("disable_codegraph"):
        command.append("--disable-codegraph")
    if args.get("disable_memory"):
        command.append("--disable-memory")
    _append_quality_cli_flags(command, args)
    _append_budget_cli_flags(command, args)
    return command


def _append_budget_cli_flags(command: list[str], args: JsonObject) -> None:
    flags = budget_cli_flags(budget_policy_from_inputs(args))
    for index in range(0, len(flags), 2):
        if flags[index] not in command:
            command.extend(flags[index:index + 2])


def _append_label_flag(command: list[str], args: JsonObject) -> None:
    label = args.get("label")
    if label:
        command.extend(["--label", str(label)])


def _enabled_swarm_adapters() -> list[str]:
    """Analysis-capable adapters the user has enabled, in priority order.

    Used to give platform-neutral guidance (and a runnable shortlist) instead of
    hard-coding Cursor when a generic swarm needs an adapter.
    """
    from puppetmaster import platform_lock

    enabled = platform_lock.enabled_adapters()
    return [a for a in SWARM_ANALYSIS_ADAPTERS if a in enabled or a == "local"]


def _maybe_reuse_analysis_swarm(args: JsonObject, goal: str) -> Optional[JsonObject]:
    """Return an MCP start receipt for an already-answered analysis, or None."""
    try:
        from puppetmaster.swarm_launch import reuse_analysis_if_answered

        store = create_store(
            str(args.get("backend") or "sqlite"), mcp_state_dir(args)
        )
        store.init()
        body = reuse_analysis_if_answered(store, goal, cwd(args))
    except Exception:
        return None
    if body is None:
        return None
    return {
        "content": [{"type": "text", "text": json.dumps(body, indent=2)}],
        "isError": False,
    }


def start_swarm(args: JsonObject) -> JsonObject:
    from puppetmaster.workers import normalize_role_specs

    goal = require_string(args, "goal")
    blocked_playbook = _prepare_playbook(args)
    if blocked_playbook is not None:
        return blocked_playbook
    reused = _maybe_reuse_analysis_swarm(args, goal)
    if reused is not None:
        return reused
    command = ["run", goal]
    role_inputs = normalized_role_specs(args)
    adapter = args.get("adapter")
    if args.get("config"):
        command.extend(["--config", str(args["config"])])
    elif adapter:
        if str(adapter) not in SWARM_ANALYSIS_ADAPTERS:
            return tool_error(
                f"adapter {str(adapter)!r} cannot run an analysis swarm.",
                {
                    "adapter": str(adapter),
                    "supported_adapters": list(SWARM_ANALYSIS_ADAPTERS),
                    "fix": (
                        "Pass adapter=<one of the supported analysis adapters> "
                        "or use the matching platform-specific start verb."
                    ),
                },
            )
        locked = _platform_lock_preflight(str(adapter))
        if locked is not None:
            return locked
        try:
            config_path = write_generated_swarm_config(
                args, role_inputs, str(adapter)
            )
        except Exception as exc:
            blocked = _ambiguous_model_pin_tool_error(exc, args.get("model"))
            if blocked is not None:
                return blocked
            raise
        command.extend(["--config", str(config_path)])
    else:
        enabled = _enabled_swarm_adapters()
        if role_inputs and not args.get("allow_local_demo"):
            _normalized, duplicated = normalize_role_specs(role_inputs, goal)
            details: JsonObject = {
                "roles": role_inputs,
                "enabled_adapters": enabled,
                "fix": (
                    "Pass adapter=<your platform>, pass a workflow config, or "
                    "set allow_local_demo=true for deterministic tests."
                ),
            }
            if duplicated:
                details["warnings"] = [
                    {
                        "kind": "duplicate_legacy_roles",
                        "fan_out_multiplier": len(_normalized),
                        "message": (
                            "Multiple bare role names would receive the same goal; "
                            "use structured role instructions for decomposition."
                        ),
                    }
                ]
            return tool_error(
                "Custom-role MCP swarms require a workflow config or explicit adapter; "
                "otherwise Puppetmaster would use the demo local adapter.",
                details,
            )
        from puppetmaster.workers import NoImplementAdapterError, pick_swarm_adapter

        try:
            selected = pick_swarm_adapter(
                set(enabled),
                allow_local_demo=bool(args.get("allow_local_demo")),
            )
        except NoImplementAdapterError as exc:
            details: JsonObject = {
                "roles": role_inputs,
                "enabled_adapters": enabled,
                "enabled": sorted(exc.enabled),
            }
            if exc.fix:
                details["fix"] = exc.fix
            else:
                details["fix"] = (
                    "Enable an analysis adapter, pass adapter/config explicitly, "
                    "or set allow_local_demo=true for deterministic tests."
                )
            return tool_error(str(exc), details)
        locked = _platform_lock_preflight(selected)
        if locked is not None:
            return locked
        try:
            config_path = write_generated_swarm_config(args, role_inputs, selected)
        except Exception as exc:
            blocked = _ambiguous_model_pin_tool_error(exc, args.get("model"))
            if blocked is not None:
                return blocked
            raise
        command.extend(["--config", str(config_path)])
    worker_mode = args.get("worker_mode")
    if worker_mode:
        command.extend(["--worker-mode", str(worker_mode)])
    # Keep explicit timeouts authoritative even for caller-supplied configs.
    _append_swarm_timeout_flags(command, args)
    _append_swarm_memory_flags(command, args)
    _append_label_flag(command, args)
    _append_budget_cli_flags(command, args)
    result = start_cli(command, args)
    _normalized, duplicated = normalize_role_specs(role_inputs, goal)
    if duplicated and not result.get("isError"):
        content = result.get("content") or []
        if content and content[0].get("type") == "text":
            try:
                body = json.loads(content[0]["text"])
                body.setdefault("warnings", []).append(
                    {
                        "kind": "duplicate_legacy_roles",
                        "fan_out_multiplier": len(role_inputs),
                        "message": (
                            "Multiple bare role names received the same goal; "
                            "use structured role instructions for real decomposition."
                        ),
                    }
                )
                content[0]["text"] = json.dumps(body, indent=2)
            except (TypeError, ValueError, json.JSONDecodeError):
                pass
    return result


def _append_swarm_timeout_flags(command: list[str], args: JsonObject) -> None:
    """Forward the advertised worker timeouts to the ``run`` verb.

    Forwarded on every branch, including ``--config``. The generated-config
    branch already stamps the same value into each worker payload, so the flag
    is redundant there but never contradictory -- both come from this same
    argument. A **caller-supplied** config stamps nothing, so skipping it there
    would drop the advertised value exactly as the bare ``run`` branch did; the
    CLI applies the flag on top of whatever the config declares, which is the
    precedence an explicit argument should have.

    No-op when the caller passed nothing.
    """
    for key, flag in (
        ("timeout_seconds", "--timeout-seconds"),
        ("max_timeout_seconds", "--max-timeout-seconds"),
    ):
        seconds = _positive_int_arg(args.get(key))
        if seconds is None:
            continue
        command.extend([flag, str(seconds)])


def _positive_int_arg(value: Any) -> Optional[int]:
    """Coerce an MCP argument to a positive int, or None when unusable.

    Tolerates the numeric strings JSON-RPC clients sometimes send, and rejects
    bools (which are ints in Python) so ``timeout_seconds: true`` can never
    become ``--timeout-seconds 1``.
    """
    if isinstance(value, bool) or value is None:
        return None
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return None
    return seconds if seconds > 0 else None


def start_cursor_swarm(args: JsonObject) -> JsonObject:
    locked = _platform_lock_preflight("cursor")
    if locked is not None:
        return locked
    blocked_playbook = _prepare_playbook(args)
    if blocked_playbook is not None:
        return blocked_playbook
    reused = _maybe_reuse_analysis_swarm(args, require_string(args, "goal"))
    if reused is not None:
        return reused
    roles = normalized_role_specs(args)
    try:
        config_path = write_generated_swarm_config(args, roles, "cursor")
    except Exception as exc:
        blocked = _ambiguous_model_pin_tool_error(exc, args.get("model"))
        if blocked is not None:
            return blocked
        raise
    command = ["run", require_string(args, "goal"), "--config", str(config_path)]
    worker_mode = args.get("worker_mode")
    if worker_mode:
        command.extend(["--worker-mode", str(worker_mode)])
    _append_swarm_timeout_flags(command, args)
    _append_label_flag(command, args)
    _append_budget_cli_flags(command, args)
    return start_cli(command, args)


def _append_swarm_memory_flags(command: list[str], args: JsonObject) -> None:
    if args.get("disable_memory") is False:
        command.append("--enable-memory")
    elif args.get("disable_memory", True):
        command.append("--disable-memory")


def normalized_roles(args: JsonObject) -> list[str]:
    roles = args.get("roles")
    if not isinstance(roles, list):
        return []
    return [str(role) for role in roles if str(role).strip()]


def normalized_role_specs(args: JsonObject) -> list[object]:
    roles = args.get("roles")
    if not isinstance(roles, list):
        return []
    return [role for role in roles if isinstance(role, dict) or str(role).strip()]


def _ambiguous_model_pin_tool_error(
    exc: BaseException, model: Any
) -> Optional[JsonObject]:
    """Map AmbiguousModelPinError to the structured preflight/blocked contract."""
    from puppetmaster.model_registry import AmbiguousModelPinError

    if not isinstance(exc, AmbiguousModelPinError):
        return None
    model_text = str(model) if model is not None else None
    return tool_error(
        f"ambiguous model pin: {exc}",
        {
            "ok": False,
            "adapter": "cursor",
            "model": model_text,
            "billing": "unknown",
            "reason": f"ambiguous model pin: {exc}",
            "evidence": ["adapter:cursor", "preflight:ambiguous_model_pin"],
            "failure": "preflight_blocked",
            "result": "blocked",
        },
    )


def write_generated_swarm_config(args: JsonObject, roles: list[object], adapter: str) -> Path:
    """MCP entry: persist the same analysis-swarm config the CLI ``swarm`` verb uses."""
    from puppetmaster.swarm_launch import write_analysis_swarm_config

    goal = require_string(args, "goal")
    auto_route_arg = args.get("auto_route")
    auto_route: Optional[bool]
    if auto_route_arg is not None:
        auto_route = bool(auto_route_arg)
    else:
        auto_route = None
    required_tags = args.get("required_tags")
    tags_list = (
        [str(tag) for tag in required_tags if str(tag).strip()]
        if isinstance(required_tags, list)
        else None
    )
    max_cost = args.get("max_cost_usd")
    min_cap = args.get("min_capability")
    playbook = args.get("playbook")
    playbook_id = (
        str(playbook).strip().lower()
        if isinstance(playbook, str) and playbook.strip()
        else None
    )
    return write_analysis_swarm_config(
        goal=goal,
        roles=roles,
        adapter=adapter,
        state_dir=mcp_state_dir(args),
        cwd=cwd(args),
        # Same guard as the flag path: a bare int() would turn
        # `timeout_seconds: true` into 1 and stamp a 1-second timeout onto every
        # generated worker payload, and would pass a negative straight through
        # to subprocess.wait().
        timeout_seconds=_positive_int_arg(args.get("timeout_seconds")) or 900,
        max_timeout_seconds=_positive_int_arg(args.get("max_timeout_seconds")),
        model=str(args["model"]) if args.get("model") else None,
        auto_route=auto_route,
        routing_policy=str(args["routing_policy"])
        if isinstance(args.get("routing_policy"), str)
        else None,
        max_cost_usd=float(max_cost) if isinstance(max_cost, (int, float)) else None,
        min_capability=int(min_cap) if isinstance(min_cap, int) else None,
        required_tags=tags_list,
        allowed_model_ids=allowed_model_ids_list_from_mapping(args),
        disable_memory=args.get("disable_memory") is not False,
        playbook=playbook_id,
    )


def route_task_schema() -> JsonObject:
    schema = base_schema()
    schema["properties"].update(
        {
            "instruction": {
                "type": "string",
                "description": "Task instruction text. Drives the capability classifier.",
            },
            "role": {
                "type": "string",
                "description": (
                    "Task role (e.g. explore, architect, implement, audit). "
                    "Drives the base capability score. Defaults to 'explore'."
                ),
                "default": "explore",
            },
            "policy": {
                "type": "string",
                "enum": [
                    "balanced",
                    "cheap",
                    "absolute-cheapest",
                    "quality",
                    "escalating",
                ],
                "default": "balanced",
                "description": (
                    "Routing policy. balanced=cost-aware cheapest sufficient; "
                    "cheap=cheapest sufficient by nominal usage cost; "
                    "absolute-cheapest=explicitly allow the lowest-cost model "
                    "even when insufficient; quality=highest capability; "
                    "escalating=ordered chain for retries."
                ),
            },
            "min_capability": {
                "type": "integer",
                "description": "Force classifier output to this value (0..100).",
            },
            "max_capability": {
                "type": "integer",
                "description": "Ceiling on classifier output (0..100); cheaper tasks still classify lower.",
            },
            "max_cost_usd": {
                "type": "number",
                "description": "Hard cap on estimated per-call USD cost.",
            },
            "required_tags": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Only consider models whose tags include ALL of these.",
            },
            "allowed_model_ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Explicit allowlist of model identities (registry ids or "
                    "adapter model names such as grok-4.5 / composer-2.5)."
                ),
            },
            "registry_path": {
                "type": "string",
                "description": (
                    "Optional override for the models registry path. Defaults to "
                    "$PUPPETMASTER_MODELS_PATH or ~/.puppetmaster/models.json."
                ),
            },
        }
    )
    schema["required"] = ["instruction"]
    return schema


def list_models_schema() -> JsonObject:
    schema = base_schema()
    schema["properties"]["registry_path"] = {
        "type": "string",
        "description": (
            "Optional override for the models registry path. Defaults to "
            "$PUPPETMASTER_MODELS_PATH or ~/.puppetmaster/models.json."
        ),
    }
    return schema


_ROUTE_COMPACT_KEYS = ("model_id", "adapter", "adapter_model_name", "billing", "policy",
                       "capability_needed", "capability_score", "estimated_cost_usd",
                       "nominal_cost_usd", "reason", "role")


def compact_schema(schema: JsonObject) -> JsonObject:
    schema = dict(schema)
    schema["properties"] = {**schema.get("properties", {}), "compact": {
        "type": "boolean", "default": True,
        "description": "Default true: the short answer. false returns the full detail.",
    }}
    return schema


def run_doctor_tool(args: JsonObject) -> JsonObject:
    if not args.get("compact", True):
        return run_cli(["doctor"], args)
    result = run_cli(["doctor", "--json"], args)
    try:
        body = json.loads(result["content"][0]["text"])
        checks = json.loads(body.get("stdout") or "[]")
    except (KeyError, IndexError, TypeError, ValueError):
        return result
    if not isinstance(checks, list):
        return result
    counts: dict[str, int] = {}
    for check in checks:
        status = str((check or {}).get("status") or "unknown")
        counts[status] = counts.get(status, 0) + 1
    attention = [{"name": check.get("name"), "status": check.get("status"),
                  "detail": str(check.get("detail") or "")[:300]}
                 for check in checks if isinstance(check, dict)
                 and check.get("status") not in ("ok", "optional")]
    # Same envelope hosts already parse; stdout carries the compact report.
    body["stdout"] = json.dumps({"counts": counts, "attention": attention}, indent=2) + "\n"
    return {**result, "content": [{"type": "text", "text": json.dumps(body, indent=2)}]}


def run_route_task(args: JsonObject) -> JsonObject:
    """Run the router and return the decision as a JSON content block."""
    from puppetmaster.model_registry import default_registry_path, load_registry
    from puppetmaster.router import NoEligibleModelError, TaskSignals, route_task

    instruction = require_string(args, "instruction")
    role = (args.get("role") or "explore").strip() or "explore"
    policy = (args.get("policy") or "balanced").strip() or "balanced"
    registry_path_arg = args.get("registry_path")
    registry_path = (
        Path(str(registry_path_arg)).expanduser()
        if registry_path_arg
        else default_registry_path()
    )

    try:
        specs = load_registry(registry_path)
    except RuntimeError as exc:
        return {
            "content": [{"type": "text", "text": f"registry error: {exc}"}],
            "isError": True,
        }
    if not specs:
        msg = (
            f"No models registered at {registry_path}. "
            "Run `puppetmaster models init` to write a starter registry, "
            "then edit capability scores + prices to match your subscriptions."
        )
        return {"content": [{"type": "text", "text": msg}], "isError": True}

    from puppetmaster.platform_lock import active_allowlist

    raw_allowed_models = args.get("allowed_model_ids")
    if raw_allowed_models is None:
        raw_allowed_models = args.get("allowed_models")
    allowed_model_ids = allowed_model_ids_from_mapping(args)

    signals = TaskSignals(
        instruction=instruction,
        role=role,
        explicit_min_capability=(
            int(args["min_capability"]) if "min_capability" in args and args["min_capability"] is not None else None
        ),
        explicit_max_capability=(
            int(args["max_capability"]) if "max_capability" in args and args["max_capability"] is not None else None
        ),
        explicit_max_cost_usd=(
            float(args["max_cost_usd"]) if "max_cost_usd" in args and args["max_cost_usd"] is not None else None
        ),
        required_tags=list(args.get("required_tags") or []),
        allowed_adapters=active_allowlist(),
        allowed_model_ids=allowed_model_ids,
    )

    try:
        decision = route_task(signals, specs, policy=policy)
    except NoEligibleModelError as exc:
        return {"content": [{"type": "text", "text": str(exc)}], "isError": True}
    except ValueError as exc:
        return {"content": [{"type": "text", "text": str(exc)}], "isError": True}

    payload = decision.to_artifact_payload()
    payload["registry_path"] = str(registry_path)
    if args.get("compact", True):
        # A pilot reads every byte: the pick, its price and why. The rejected
        # list ran to several KB and is one compact=false away.
        payload = {key: payload.get(key) for key in _ROUTE_COMPACT_KEYS if key in payload}
        payload["rejected_count"] = len(decision.to_artifact_payload().get("rejected") or [])
    return {
        "content": [{"type": "text", "text": json.dumps(payload, indent=2)}],
        "isError": False,
    }


def run_job_cost(args: JsonObject) -> JsonObject:
    """Return the structured cost report via ``build_cost_report``.

    Envelope matches the previous CLI-subprocess tool so hosts that parse
    ``stdout`` still see ``puppetmaster cost <job_id> --json``.
    """
    from puppetmaster.cost import build_cost_report
    from puppetmaster.model_registry import default_registry_path, load_registry

    job_id = require_job_id(args)
    backend = str(args.get("backend") or "sqlite")
    state_dir = mcp_state_dir(args)
    store = create_store(backend, state_dir)
    if args.get("job_ref") is not None:
        store.bind_job_ref(args["job_ref"], legacy_read=True)
    registry_path_arg = args.get("registry_path")
    try:
        registry_path = (
            Path(str(registry_path_arg)).expanduser()
            if registry_path_arg
            else default_registry_path()
        )
        registry = load_registry(registry_path)
    except Exception:
        registry = []
    report = build_cost_report(store, job_id, registry=registry)
    body = {
        "command": f"python -m puppetmaster cost {job_id} --json",
        "cwd": cwd(args),
        "returncode": 0,
        "stdout": json.dumps(report, indent=2) + "\n",
        "stderr": "",
    }
    return {
        "content": [{"type": "text", "text": json.dumps(body, indent=2)}],
        "isError": False,
    }


def run_status(args: JsonObject) -> JsonObject:
    command = ["status", require_job_id(args)]
    # Pilots pay for every byte they read: compact unless asked otherwise.
    if args.get("compact", True):
        command.append("--compact")
    return run_cli(command, args)


def run_artifacts(args: JsonObject) -> JsonObject:
    command = ["artifacts", require_job_id(args)]
    if args.get("refs", True):
        command.append("--refs")
    return run_cli(command, args)


def run_reset_subgraph(args: JsonObject) -> JsonObject:
    """Lease-safe subgraph reset with honest ActiveTaskLeaseError mapping."""
    from puppetmaster.store import ActiveTaskLeaseError
    from puppetmaster.store_factory import create_store

    job_id = require_job_id(args)
    raw_task_ids = args.get("task_ids")
    if raw_task_ids is None and args.get("task_id") is not None:
        raw_task_ids = [args.get("task_id")]
    if not isinstance(raw_task_ids, list) or not raw_task_ids:
        return {
            "content": [
                {
                    "type": "text",
                    "text": "task_ids is required (non-empty list of task ids)",
                }
            ],
            "isError": True,
        }
    task_ids = [str(item) for item in raw_task_ids if item]
    if not task_ids:
        return {
            "content": [
                {"type": "text", "text": "task_ids must contain at least one task id"}
            ],
            "isError": True,
        }
    include_descendants = True
    if "include_descendants" in args and args.get("include_descendants") is not None:
        include_descendants = bool(args.get("include_descendants"))
    backend = str(args.get("backend") or "sqlite")
    state_dir = mcp_state_dir(args)
    store = create_store(backend, state_dir)
    if args.get("job_ref") is not None:
        store.bind_job_ref(args["job_ref"])
    try:
        reset = store.reset_subgraph(
            job_id, task_ids, include_descendants=include_descendants
        )
    except ActiveTaskLeaseError as exc:
        body = {
            "error": "ActiveTaskLeaseError",
            "message": str(exc),
            "task_ids": list(exc.task_ids),
            "job_id": job_id,
        }
        return {
            "content": [{"type": "text", "text": json.dumps(body, indent=2)}],
            "isError": True,
        }
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        return {
            "content": [{"type": "text", "text": str(exc)}],
            "isError": True,
        }
    body = {
        "job_id": job_id,
        "reset_count": len(reset),
        "tasks": [
            {
                "id": task.id,
                "role": task.role,
                "status": str(task.status),
                "attempts": task.attempts,
            }
            for task in reset
        ],
        "superseded_artifact_ids": list(
            getattr(reset, "superseded_artifact_ids", []) or []
        ),
    }
    return {
        "content": [{"type": "text", "text": json.dumps(body, indent=2, default=str)}],
        "isError": False,
    }


def run_cut_task(args: JsonObject) -> JsonObject:
    from puppetmaster.store_factory import create_store

    job_id = require_job_id(args)
    task_id = str(args.get("task_id") or "").strip()
    if not task_id:
        return {"content": [{"type": "text", "text": "task_id is required"}], "isError": True}
    try:
        store = create_store(str(args.get("backend") or "sqlite"), mcp_state_dir(args))
        if args.get("job_ref") is not None:
            store.bind_job_ref(args["job_ref"])
        body = store.cut_task(job_id, task_id, request_id=args.get("request_id"))
        return {"content": [{"type": "text", "text": json.dumps(body, indent=2)}], "isError": False}
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        return {"content": [{"type": "text", "text": str(exc)}], "isError": True}


def run_restore_task(args: JsonObject) -> JsonObject:
    from puppetmaster.store_factory import create_store

    job_id = require_job_id(args)
    task_id = str(args.get("task_id") or "").strip()
    if not task_id:
        return {"content": [{"type": "text", "text": "task_id is required"}], "isError": True}
    try:
        store = create_store(str(args.get("backend") or "sqlite"), mcp_state_dir(args))
        if args.get("job_ref") is not None:
            store.bind_job_ref(args["job_ref"])
        reset = store.restore_task(job_id, task_id)
        body = {"job_id": job_id, "reset_count": len(reset),
                "tasks": [{"id": t.id, "status": str(t.status)} for t in reset],
                "superseded_artifact_ids": list(reset.superseded_artifact_ids)}
        return {"content": [{"type": "text", "text": json.dumps(body, indent=2)}], "isError": False}
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        return {"content": [{"type": "text", "text": str(exc)}], "isError": True}


def run_steer(args: JsonObject) -> JsonObject:
    from puppetmaster.store_factory import create_store
    from puppetmaster.steering import enqueue_steer

    job_id = require_job_id(args)
    message = str(args.get("message") or "").strip()
    if not message:
        return {"content": [{"type": "text", "text": "message is required"}], "isError": True}
    try:
        store = create_store(str(args.get("backend") or "sqlite"), mcp_state_dir(args))
        if args.get("job_ref") is not None:
            store.bind_job_ref(args["job_ref"])
        task_id = str(args.get("task_id") or "").strip() or None
        body = enqueue_steer(store, job_id, message, task_id=task_id)
        return {"content": [{"type": "text", "text": json.dumps(body, indent=2)}], "isError": False}
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        return {"content": [{"type": "text", "text": str(exc)}], "isError": True}


def run_broadcast(args: JsonObject) -> JsonObject:
    from puppetmaster.store_factory import create_store
    from puppetmaster.steering import broadcast_steer

    job_id = require_job_id(args)
    message = str(args.get("message") or "").strip()
    if not message:
        return {"content": [{"type": "text", "text": "message is required"}], "isError": True}
    try:
        store = create_store(str(args.get("backend") or "sqlite"), mcp_state_dir(args))
        if args.get("job_ref") is not None:
            store.bind_job_ref(args["job_ref"])
        body = broadcast_steer(store, job_id, message)
        return {"content": [{"type": "text", "text": json.dumps(body, indent=2)}], "isError": False}
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        return {"content": [{"type": "text", "text": str(exc)}], "isError": True}


def run_list_models(args: JsonObject) -> JsonObject:
    """Return the registry as JSON. Mirrors `puppetmaster models list --json`."""
    from dataclasses import asdict

    from puppetmaster.model_registry import default_registry_path, load_registry

    registry_path_arg = args.get("registry_path")
    registry_path = (
        Path(str(registry_path_arg)).expanduser()
        if registry_path_arg
        else default_registry_path()
    )
    try:
        specs = load_registry(registry_path)
    except RuntimeError as exc:
        return {
            "content": [{"type": "text", "text": f"registry error: {exc}"}],
            "isError": True,
        }
    payload = {
        "registry_path": str(registry_path),
        "models": [asdict(s) for s in specs],
    }
    return {
        "content": [{"type": "text", "text": json.dumps(payload, indent=2)}],
        "isError": False,
    }


# Secret redaction lives in puppetmaster.redaction so adapters and the MCP
# server share one implementation. Re-exported here under the original name
# for backward compatibility with any caller importing it from mcp_server.
from puppetmaster.redaction import register_secret_values, redact_secrets  # noqa: E402


def _coerce_subprocess_text(value: object) -> str:
    """Normalize subprocess stdout/stderr to str. ``TimeoutExpired`` may carry
    bytes (or None) depending on how the child was captured."""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _terminate_launcher_tree(process: subprocess.Popen) -> None:
    """Stop the exact detached launcher tree after early identity failure."""
    from puppetmaster.swarm_launch import terminate_launcher_tree
    terminate_launcher_tree(process)


def run_worker_cli(command: list[str], args: JsonObject) -> JsonObject:
    """Run a long worker verb, auto-detaching on hard-timeout hosts.

    Synchronous worker verbs (cursor/claude/codex/openai review/plan/implement)
    block the MCP turn for the whole worker run — up to 30 minutes. That's fine
    on Cursor, which tolerates long calls as bytes flow, but Codex hard-cancels
    any tool past its ``tool_timeout_sec`` and won't honor our keepalive (no
    ``progressToken``), so a healthy multi-minute job reads as a failed tool.

    On such a host we transparently switch to the async path: start the same
    worker detached and return its ``job_id`` immediately, with guidance to poll
    (``puppetmaster_await_job`` / ``status`` / ``show``). The work is identical
    and its artifacts persist — only the delivery changes from inline-blocking to
    poll-for-result, which is the only delivery Codex can actually complete.
    """
    if not _should_autodetach_worker(args):
        result = run_cli(command, args)
        if args.get("_isolation") and isinstance(result, dict) and isinstance(result.get("content"), list):
            result["content"].append(
                {"type": "text", "text": json.dumps({"isolated_worktree": args["_isolation"]}, indent=2)}
            )
        return result
    result = start_cli(command, args)
    if isinstance(result, dict) and not result.get("isError"):
        content = result.get("content")
        if isinstance(content, list) and content and isinstance(content[0], dict):
            try:
                body = json.loads(content[0].get("text") or "{}")
            except (ValueError, TypeError):
                body = None
            if isinstance(body, dict):
                job_id = body.get("job_id")
                body["autodetached"] = True
                body["autodetach_reason"] = (
                    "This host (Codex) enforces a hard per-tool timeout and does "
                    "not honor MCP progress keepalives, so a synchronous worker "
                    "run would be cancelled mid-flight. Ran it asynchronously "
                    "instead; the job is live."
                )
                body["next_steps"] = [
                    f"Call puppetmaster_await_job with job_id={job_id} to block for the result",
                    f"Or puppetmaster_status / puppetmaster_show with job_id={job_id}",
                ]
                content[0]["text"] = json.dumps(body, indent=2)
    return result


def run_cli(command: list[str], args: JsonObject) -> JsonObject:
    _append_budget_cli_flags(command, args)
    state_dir = str(mcp_state_dir(args))
    timeout_seconds = int(args.get("runner_timeout_seconds") or 1800)
    reference_flags = ["--job-ref", json.dumps(args["job_ref"])] if args.get("job_ref") is not None else []
    try:
        process = subprocess.run(
            module_argv("puppetmaster", "--state-dir", state_dir,
                        "--backend", str(args.get("backend") or "sqlite"), *reference_flags, *command),
            cwd=cwd(args),
            env=launcher_environment(args),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired as exc:
        # Surface a structured, redacted error instead of letting the
        # TimeoutExpired bubble up as an unstructured tool crash. Synchronous
        # implement/review calls can legitimately exceed the runner budget.
        body = {
            "command": "python -m puppetmaster " + " ".join(command),
            "cwd": cwd(args),
            "returncode": None,
            "failure": "timeout",
            "timeout_seconds": timeout_seconds,
            "stdout": redact_secrets(_coerce_subprocess_text(exc.stdout)),
            "stderr": redact_secrets(_coerce_subprocess_text(exc.stderr)),
        }
        return {
            "content": [{"type": "text", "text": json.dumps(body, indent=2)}],
            "isError": True,
        }
    body = {
        "command": "python -m puppetmaster " + " ".join(command),
        "cwd": cwd(args),
        "returncode": process.returncode,
        "stdout": redact_secrets(process.stdout),
        "stderr": redact_secrets(process.stderr),
    }
    return {
        "content": [{"type": "text", "text": json.dumps(body, indent=2)}],
        "isError": process.returncode != 0,
    }


def _spawn_dashboard_server(
    command: list[str], args: JsonObject, state_dir: str
) -> subprocess.Popen:
    """Launch the dashboard CLI detached from this MCP process."""
    from puppetmaster.dashboard import dashboard_runfile

    # Same as CLI --background: keep the child's stderr in a file (not a
    # pipe — this process is meant to outlive the MCP call) so a bind
    # failure can be quoted instead of a generic "failed to start".
    child_log = dashboard_runfile(state_dir).with_name("dashboard.err.log")
    try:
        err_handle: Any = open(child_log, "w", encoding="utf-8")
    except OSError:
        err_handle = subprocess.DEVNULL
    try:
        return subprocess.Popen(
            command,
            cwd=cwd(args),
            env=launcher_environment(args),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=err_handle,
            start_new_session=True,
        )
    finally:
        if err_handle is not subprocess.DEVNULL:
            err_handle.close()


# How to get *out* of a wrong-state-dir situation, appended to the dashboard
# note whenever the diagnosis is suspect. Basenames only by construction —
# there is no path in here at all, so this can never leak the caller's home
# directory into an agent transcript.
_STATE_DIR_REMEDY = (
    "The state dir is derived from the git root of whatever cwd you sent, so a "
    "cwd above the checkout gets its own separate store: pass the repo root as "
    "cwd, or an explicit state_dir, or all_projects=true to serve every "
    "project at once. `python -m puppetmaster projects` lists every project."
)


def _attach_state_dir_warning(body: JsonObject, args: JsonObject, state_dir: str) -> None:
    """Fold a wrong-state-dir advisory into an *already successful* dashboard body.

    The reported defect was silence: ``dashboard_serves`` only proves "the
    server on this port serves the state dir I computed", never "that state dir
    is where this workspace's jobs go", so ``run_dashboard`` reported
    ``started=true`` with a cheerful note while serving an empty store.

    Advisory, never fatal — the dashboard *did* start, so this sets no
    ``isError`` and the whole probe sits inside one swallow-all guard: a
    diagnostic that can fail a dashboard start is worse than no diagnostic.
    The note is appended to rather than replaced (same shape as
    ``_attach_codegraph_freshness`` folding a warning into an existing hint),
    so the caller still learns whether the server was reused or freshly
    started.
    """
    try:
        diagnosis = diagnose_state_dir(cwd=cwd(args), state_dir=state_dir)
        if not diagnosis.suspect:
            return
        message = short_warning(diagnosis)
        candidate = diagnosis.candidates[0] if diagnosis.candidates else None
    except Exception:
        return
    body.setdefault("warnings", []).append(
        {
            "kind": "state_dir_may_be_wrong",
            "verdict": diagnosis.verdict,
            # Basenames and counts only — `short_warning` guarantees the same
            # for `message`. An absolute state dir path carries the username
            # and the on-disk layout, and this body is quoted verbatim into
            # agent transcripts.
            "state_dir_name": Path(diagnosis.state_dir).name,
            "active_jobs": diagnosis.active.job_count,
            "candidate": None if candidate is None else candidate.state_dir.name,
            "candidate_jobs": 0 if candidate is None else candidate.job_count,
            "message": message
            or "This state dir may not be where this workspace's jobs go.",
        }
    )
    existing = body.get("note") or ""
    warning_note = " ".join(part for part in (message, _STATE_DIR_REMEDY) if part)
    body["note"] = (existing + " " + warning_note).strip() if existing else warning_note


def run_dashboard(args: JsonObject) -> JsonObject:
    """Ensure a dashboard server is running and return its URL (and QR for phones).

    Idempotent: an already-listening dashboard for *this project's* state dir
    is reused rather than spawning a duplicate — checked by identity
    (``/api/meta``), not bare liveness, so a different project's dashboard
    (or a mismatched --all-projects scope) answering on the same host:port is
    never mistaken for "ours". A busy port bumps to the next free one unless
    an explicit ``port`` was given, in which case the child fails the same
    way the CLI's strict ``--port`` does. Defaults to loopback; ``mobile=true``
    binds a phone-reachable Tailscale/LAN address (still unauthenticated +
    read-only) and returns a scannable QR so the pilot can hand off a link
    with zero setup. ``stop=true`` shuts down the detached background server.
    """
    from puppetmaster.dashboard import (
        dashboard_identity,
        dashboard_runfile,
        dashboard_serves,
        normalize_dashboard_host,
        pid_alive,
        qr_ascii,
        read_child_stderr_tail,
        read_dashboard_runfile,
        resolve_mobile_host,
        stop_background_dashboard,
        stop_dashboard_pid,
        tracked_dashboard_pid,
        write_dashboard_runfile,
        write_qr_png,
    )

    state_dir = str(mcp_state_dir(args))
    explicit_port = args.get("port") is not None
    port = int(args["port"]) if explicit_port else 8787
    auto_port = not explicit_port
    job_id = args.get("job_id")
    job = job_id.strip() if isinstance(job_id, str) and job_id.strip() else None
    all_projects = bool(args.get("all_projects"))
    mobile = bool(args.get("mobile"))
    want_qr = bool(args.get("qr")) or mobile

    if bool(args.get("stop")):
        result = stop_background_dashboard(state_dir)
        result["state_dir"] = state_dir
        return {"content": [{"type": "text", "text": json.dumps(result, indent=2)}]}

    host = "127.0.0.1"
    source = "loopback"
    if mobile:
        ip, source = resolve_mobile_host()
        if ip is None:
            body = {
                "error": "no phone-reachable address",
                "hint": (
                    "Bring Tailscale up (or join a LAN) so this host has a 100.x / "
                    "LAN IP, then retry. The user also installs Tailscale on the "
                    "phone and signs in to the same tailnet."
                ),
            }
            return {
                "content": [{"type": "text", "text": json.dumps(body, indent=2)}],
                "isError": True,
            }
        host = ip

    pid: Optional[int] = None
    bound_port = port

    # This project's own dashboard may already be running at whatever port
    # it actually bound to, which can be past `port` if an earlier call
    # bumped — check the tracked runfile first so a repeat call doesn't
    # spawn a redundant second server for the same project. Host-gated: a
    # loopback dashboard tracked from an earlier non-mobile call must not be
    # "reused" for a mobile=true request that needs an externally-reachable
    # bind — falling through to the literal-port probe below on a host
    # mismatch correctly fails and a new, properly-bound server gets spawned.
    tracked = read_dashboard_runfile(state_dir)
    already_running = False
    previous_pid = tracked_dashboard_pid(tracked) or None
    if (
        tracked
        and normalize_dashboard_host(tracked.get("host", host)) == normalize_dashboard_host(host)
        and previous_pid
    ):
        tracked_port = int(tracked.get("port") or port)
        # Port-gated (§F1): an explicit port is a promise this call may
        # depend on -- reusing a tracked dashboard on a *different* port
        # would silently hand back a URL for a port the caller never asked
        # for, with no error. Only skip this gate when the caller didn't
        # pin a port (auto_port) or the tracked port already matches.
        if (auto_port or tracked_port == port) and dashboard_serves(
            host, tracked_port, state_dir, all_projects=all_projects
        ):
            already_running = True
            bound_port = tracked_port
            pid = tracked.get("pid")
    if not already_running:
        # Literal requested port: only reuse when /api/meta identifies this
        # project *and* we have a pid to persist. CLI `_reuse` writes a
        # runfile here so later --stop works; without that write, MCP
        # stop=true reports nothing tracked while this project's server is
        # still up. A raced-away identity (serves True, identity None) must
        # not persist a null-pid runfile — fall through and spawn.
        if dashboard_serves(host, port, state_dir, all_projects=all_projects):
            identity = dashboard_identity(host, port)
            identity_pid = None if identity is None else identity.get("pid")
            if identity_pid is not None:
                already_running = True
                bound_port = port
                pid = identity_pid
                write_dashboard_runfile(
                    state_dir,
                    {
                        "pid": pid,
                        "host": host,
                        "port": bound_port,
                        "url": f"http://{host}:{bound_port}/"
                        + (f"?job={job}" if job else ""),
                        "all_projects": all_projects,
                    },
                )

    if not already_running:
        command = module_argv(
            "puppetmaster",
            "--state-dir",
            state_dir,
            "dashboard",
            "--port",
            str(port),
            "--no-open",
            "--write-runfile",
        )
        if auto_port:
            command.append("--port-search")
        if host != "127.0.0.1":
            command += ["--host", host, "--allow-external"]
        if all_projects:
            command.append("--all-projects")
        if job:
            command.append(job)
        process = _spawn_dashboard_server(command, args, state_dir)
        # Poll the child's own runfile (written post-bind, --write-runfile)
        # rather than re-probing host:port — the child may have bumped past
        # `port`, so a probe pinned to the requested port can miss it, or
        # worse, see a *different* project's dashboard there and declare
        # success (the identity-blind bug this whole change fixes).
        deadline = time.time() + 10
        child_info = None
        while time.time() < deadline:
            candidate = read_dashboard_runfile(state_dir)
            if candidate and candidate.get("pid") == process.pid:
                child_info = candidate
                break
            if process.poll() is not None:
                break
            time.sleep(0.2)
        if child_info is None or not dashboard_serves(
            child_info.get("host", host),
            int(child_info.get("port") or port),
            state_dir,
            all_projects=all_projects,
        ):
            child_log = dashboard_runfile(state_dir).with_name("dashboard.err.log")
            stderr_tail = read_child_stderr_tail(child_log)
            body = {
                "error": "dashboard failed to start",
                "host": host,
                "port": port,
                "state_dir": state_dir,
                "returncode": process.poll(),
                "hint": f"Try `python -m puppetmaster dashboard --port {port}` for the full error.",
            }
            if stderr_tail:
                body["stderr"] = stderr_tail
            return {
                "content": [{"type": "text", "text": json.dumps(body, indent=2)}],
                "isError": True,
            }
        pid = process.pid
        host = child_info.get("host", host)
        bound_port = int(child_info.get("port") or port)
        if previous_pid and previous_pid != process.pid:
            stop_dashboard_pid(previous_pid, (tracked or {}).get("identity"))
    elif mobile and pid is None:
        # The pre-check above already set pid when it found the match; this
        # only covers reuse discovered via the literal-port probe instead
        # (tracked runfile absent/host-mismatched but something still
        # identifies as ours on host:port). Compared via dashboard_serves
        # (state_dir_id), not the bare host+port equality this used to do,
        # which a foreign dashboard sharing the same host:port would satisfy
        # by accident.
        refreshed = read_dashboard_runfile(state_dir)
        if refreshed and dashboard_serves(
            refreshed.get("host", host),
            int(refreshed.get("port") or port),
            state_dir,
            all_projects=all_projects,
        ):
            pid = refreshed.get("pid")

    url = f"http://{host}:{bound_port}/" + (f"?job={job}" if job else "")

    body: JsonObject = {
        "url": url,
        "host": host,
        "port": bound_port,
        "source": source,
        "state_dir": state_dir,
        "all_projects": all_projects,
        "already_running": already_running,
        "started": not already_running,
        "pid": pid,
    }

    if want_qr:
        qr_path = str(Path(state_dir) / "dashboard-qr.png")
        if write_qr_png(url, qr_path):
            body["qr_image_path"] = qr_path
            body["qr_hint"] = (
                "Embed this image inline so the user can scan it: "
                f"![Scan to open the dashboard]({qr_path})"
            )
        else:
            ascii_art = qr_ascii(url)
            if ascii_art:
                body["qr_ascii"] = ascii_art
            else:
                body["qr_hint"] = (
                    "Install the QR extra for a scannable image: "
                    "pip install 'puppetmaster-ai[mobile]' — the URL above still works."
                )

    if mobile:
        body["note"] = (
            f"Phone-reachable over {source}. Unauthenticated + read-only — keep it "
            "to Tailscale or a trusted LAN. Hand the user the URL/QR; stop later "
            "with stop=true."
        )
    else:
        body["note"] = (
            "Reused this project's own dashboard, already running."
            if already_running
            else (
                "Started a new dashboard for this project."
                + (
                    f" Port {port} was busy (another project's dashboard?), so "
                    f"it's serving on {bound_port} instead."
                    if bound_port != port
                    else ""
                )
            )
        )

    # Last, so the advisory lands on a body that is otherwise complete and
    # already carries its note. Skipped for all_projects=true: that board
    # serves every project's store, so "you may be pointed at the wrong one"
    # is not a thing that can be true of it. The three early returns above
    # (stop=true, no phone-reachable address, failed to start) never reach
    # here on purpose — none of them is this problem.
    if not all_projects:
        _attach_state_dir_warning(body, args, state_dir)
    return {"content": [{"type": "text", "text": json.dumps(body, indent=2)}]}


def run_gc(args: JsonObject) -> JsonObject:
    command = ["gc", "--json"]
    if args.get("older_than_days") is not None:
        command.extend(["--older-than-days", str(args["older_than_days"])])
    if args.get("all_projects"):
        command.append("--all-projects")
    if args.get("force"):
        command.append("--force")
    return run_cli(command, args)


def run_rollup(args: JsonObject) -> JsonObject:
    command = ["rollup", "--json"]
    if isinstance(args.get("effort_id"), str) and args["effort_id"].strip():
        command.extend(["--effort", args["effort_id"]])
    if args.get("all_projects"):
        command.append("--all-projects")
    return run_cli(command, args)


def run_effort_index(args: JsonObject) -> JsonObject:
    command = ["effort-index", "--json"]
    if isinstance(args.get("effort_id"), str) and args["effort_id"].strip():
        command.extend(["--effort", args["effort_id"]])
    type_value = args.get("type") or args.get("artifact_type")
    if isinstance(type_value, str) and type_value.strip():
        command.extend(["--type", type_value.strip()])
    if isinstance(args.get("query"), str) and args["query"].strip():
        command.extend(["--query", args["query"].strip()])
    if args.get("expand"):
        command.append("--expand")
    if args.get("all_projects"):
        command.append("--all-projects")
    return run_cli(command, args)


def run_gate(args: JsonObject) -> JsonObject:
    command = ["gate", "--json"]
    if isinstance(args.get("gate_cwd"), str) and args["gate_cwd"].strip():
        command.extend(["--cwd", args["gate_cwd"]])
    if args.get("require_diff"):
        command.append("--require-diff")
    if isinstance(args.get("command"), str) and args["command"].strip():
        command.extend(["--command", args["command"]])
    if isinstance(args.get("ratchet_command"), str) and args["ratchet_command"].strip():
        command.extend(["--ratchet-command", args["ratchet_command"]])
    if isinstance(args.get("metric"), str) and args["metric"].strip():
        command.extend(["--metric", args["metric"]])
    if args.get("committed"):
        command.append("--committed")
    gates = args.get("gates")
    if gates is not None:
        command.extend(["--gates-json", json.dumps(gates)])
    return run_cli(command, args)


def run_feed(args: JsonObject) -> JsonObject:
    command = ["feed", require_job_id(args), "--json"]
    if args.get("limit"):
        command.extend(["--limit", str(args["limit"])])
    return run_cli(command, args)


def run_feed_follow(args: JsonObject) -> JsonObject:
    from puppetmaster.cli import artifact_feed_since, read_job_state

    job_id = require_job_id(args)
    since = int(args.get("since_cursor") or args.get("since") or 0)
    requested_timeout = float(args.get("timeout_seconds") or 10.0)
    timeout_seconds, was_capped = _capped_block_seconds(requested_timeout)
    poll_interval = float(args.get("poll_interval_seconds") or 0.1)
    limit_value = args.get("limit")
    limit = int(limit_value) if limit_value is not None else None
    refs = bool(args.get("refs"))
    include_types = args.get("include_types") if isinstance(args.get("include_types"), list) else None
    exclude_types = args.get("exclude_types") if isinstance(args.get("exclude_types"), list) else None
    max_bytes = int(args["max_bytes"]) if isinstance(args.get("max_bytes"), (int, float)) else None
    backend = str(args.get("backend") or "sqlite")

    state_dir = mcp_state_dir(args)
    store = create_store(backend, state_dir)
    if args.get("job_ref") is not None:
        store.bind_job_ref(args["job_ref"], legacy_read=True)

    items, cursor = artifact_feed_since(
        store, job_id, since=since, limit=limit, refs=refs,
        include_types=include_types, exclude_types=exclude_types, max_bytes=max_bytes,
    )
    state = read_job_state(store, job_id)
    if not items and not state["terminal"]:
        store.wait_for_events(
            job_id,
            since=cursor,
            timeout_seconds=timeout_seconds,
            poll_interval=poll_interval,
        )
        items, cursor = artifact_feed_since(
            store, job_id, since=since, limit=limit, refs=refs,
            include_types=include_types, exclude_types=exclude_types, max_bytes=max_bytes,
        )
        state = read_job_state(store, job_id)

    body = {
        **state,
        "since_cursor": since,
        "next_cursor": cursor,
        "item_count": len(items),
        "items": items,
        "timed_out": len(items) == 0 and not state["terminal"],
    }
    if was_capped and not state["terminal"]:
        # Tell the caller the block was shortened so it knows to re-poll
        # rather than assuming the job produced nothing for `requested_timeout`.
        body["capped"] = True
        body["requested_timeout_seconds"] = requested_timeout
        body["effective_timeout_seconds"] = timeout_seconds
    return {"content": [{"type": "text", "text": json.dumps(body, indent=2, default=str)}], "isError": False}


def _await_summary_mode(args: JsonObject) -> str:
    return await_summary_mode(args.get("summary"))


def run_await_job(args: JsonObject) -> JsonObject:
    from puppetmaster.cli import await_job_state, await_summary_body

    job_id = require_job_id(args)
    try:
        mode = _await_summary_mode(args)
    except ValueError as exc:
        return tool_error(str(exc))
    requested_timeout = float(args.get("timeout_seconds") or 25.0)
    timeout_seconds, was_capped = _capped_block_seconds(requested_timeout)
    poll_interval = float(args.get("poll_interval_seconds") or 0.25)
    backend = str(args.get("backend") or "sqlite")

    state_dir = mcp_state_dir(args)
    store = create_store(backend, state_dir)
    if args.get("job_ref") is not None:
        store.bind_job_ref(args["job_ref"], legacy_read=True)

    state = await_job_state(
        store,
        job_id,
        timeout_seconds=timeout_seconds,
        poll_interval_seconds=poll_interval,
    )
    body: JsonObject = await_summary_body(store, job_id, state, mode)
    if was_capped and not state["terminal"]:
        # Block shortened to stay under the client tool-timeout. The job is
        # still running; the caller should immediately await again.
        body["capped"] = True
        body["requested_timeout_seconds"] = requested_timeout
        body["effective_timeout_seconds"] = timeout_seconds
    return {
        "content": [{"type": "text", "text": json.dumps(body, indent=2, default=str)}],
        "isError": bool(
            state["terminal"]
            and not (state.get("delivery") or {}).get("successful", False)
        ),
    }


def start_cli(command: list[str], args: JsonObject) -> JsonObject:
    _append_budget_cli_flags(command, args)
    if command:
        nested_msg = nested_start_blocked(command[0])
        if nested_msg:
            return tool_error(nested_msg)
    if command and command[0] != "run":
        _append_label_flag(command, args)
    state_dir = str(mcp_state_dir(args))
    backend = str(args.get("backend") or "sqlite")
    from puppetmaster.identity import prepare_launch
    incarnation = prepare_launch(Path(state_dir), backend, args.get("job_ref"))
    run_dir = Path(state_dir) / "mcp-runs"
    run_id, stdout_path, stderr_path, stdout_handle, stderr_handle = reserve_run_logs(
        run_dir, "mcp"
    )
    launch_key = args.get("launch_key")
    goal_file: Optional[Path] = None
    if command and command[0] == "run" and len(command) > 1 and isinstance(command[1], str):
        # Keep internal launcher goals out of Windows argv.  The public CLI
        # positional form remains intact; only detached MCP transport uses a
        # private prompt file.
        goal_file = run_dir / f"{run_id}.goal"
        write_private_text(goal_file, command[1])
        command = [command[0], *command[2:], "--goal-file", str(goal_file)]
    if launch_key and command and command[0] == "run":
        command.extend(["--launch-key", str(launch_key)])
    full_command = module_argv(
        "puppetmaster",
        "--state-dir",
        state_dir,
        "--backend",
        backend,
        "--store-incarnation",
        incarnation,
        "--emit-job-id-early",
        unbuffered=True,
    )
    if launch_key and not (command and command[0] == "run"):
        full_command.extend(["--launch-key", str(launch_key)])
    full_command.extend(command)
    try:
        process = subprocess.Popen(
            full_command,
            cwd=cwd(args),
            env=launcher_environment(args),
            stdin=subprocess.DEVNULL,
            stdout=stdout_handle,
            stderr=stderr_handle,
            text=True,
            start_new_session=True,
        )
    except OSError:
        # Popen failed before owning the fds; don't leak the open log handles.
        stdout_handle.close()
        stderr_handle.close()
        raise
    process._puppetmaster_session = True
    _track_async_process(process)
    stdout_handle.close()
    stderr_handle.close()
    try:
        job_id = wait_for_job_id(
            stdout_path,
            stderr_path,
            process,
            timeout_seconds=EARLY_JOB_ID_TIMEOUT_SECONDS,
        )
        from puppetmaster.identity import make_ref
        # The child attached the supervisor's incarnation and reports its job
        # after creation. Bind that launch receipt, without reopening an
        # actively written store through the source-stable observation reader.
        # A replacement remains fenced by this original incarnation on use.
        job_ref = make_ref(Path(state_dir), job_id, incarnation).as_dict()
    except BaseException:
        # The child was spawned but never reported a job id (startup crash or
        # parse timeout). Don't leave a detached full-edit agent running.
        _terminate_launcher_tree(process)
        raise
    body = {
        "run_id": run_id,
        "job_id": job_id,
        "job_ref": job_ref,
        # `launcher_pid` is the detached launcher/orchestrator process, NOT the
        # durable worker doing the edits — that worker is a downstream child with
        # its own (shorter) lifetime and pid. Don't monitor progress by this pid;
        # use `job_id` with status/logs/feed.
        "orchestrator_pid": process.pid,
        "launcher_pid": process.pid,
        "pid_note": (
            "launcher_pid is the orchestrator launcher, not the worker; "
            "track progress via job_id (status/logs/feed), not this pid"
        ),
        "monitor_with": {
            "tool": "puppetmaster_live_artifacts_follow",
            "job_id": job_id,
            "backend": backend,
            "state_id": state_identity(state_dir),
            "job_ref": job_ref,
            "initial_cursor": 0,
            "since_cursor": 0,
            "arguments": {
                "job_ref": job_ref,
                "backend": backend,
                "since_cursor": 0,
                "timeout_seconds": 10,
            },
        },
        "command": "python -m puppetmaster " + " ".join(command),
        "cwd": cwd(args),
        "stdout_path": str(stdout_path),
        "stderr_path": str(stderr_path),
        "next_steps": [
            f"Call puppetmaster_status with job_id={job_id}",
            f"Call puppetmaster_logs with job_id={job_id}",
            f"Call puppetmaster_show with job_id={job_id} after completion",
        ],
    }
    if args.get("_isolation"):
        body["isolated_worktree"] = args["_isolation"]
    return {"content": [{"type": "text", "text": json.dumps(body, indent=2)}], "isError": False}


def launcher_environment(args: JsonObject) -> dict[str, str]:
    env = environment(args)
    # Detached launchers must flush the early ``job_id:`` line promptly so
    # wait_for_job_id cannot time out on a healthy but slow Windows import.
    env["PYTHONUNBUFFERED"] = "1"
    for name in ("origin", "project_id", "session_id"):
        if args.get(name) is not None:
            value = args[name]
            if not isinstance(value, str) or not value or len(value) > 256:
                raise ValueError(f"invalid {name}")
            env["PUPPETMASTER_JOB_" + name.upper()] = value
    if args.get("launch_key"):
        env["PUPPETMASTER_LAUNCH_KEY"] = str(args["launch_key"])
    if args.get("max_output_bytes"):
        env["PUPPETMASTER_MAX_OUTPUT_BYTES"] = str(args["max_output_bytes"])
    source_root = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = (
        f"{source_root}{os.pathsep}{env['PYTHONPATH']}"
        if env.get("PYTHONPATH")
        else source_root
    )
    return env


def environment(args: JsonObject) -> dict[str, str]:
    env = os.environ.copy()
    argument_secrets: list[str] = []
    if args.get("cursor_api_key"):
        value = str(args["cursor_api_key"])
        env["CURSOR_API_KEY"] = value
        argument_secrets.append(value)
    if args.get("anthropic_api_key"):
        value = str(args["anthropic_api_key"])
        env["ANTHROPIC_API_KEY"] = value
        argument_secrets.append(value)
    if args.get("claude_code_command"):
        env["CLAUDE_CODE_COMMAND"] = str(args["claude_code_command"])
    if args.get("openai_api_key"):
        value = str(args["openai_api_key"])
        env["OPENAI_API_KEY"] = value
        argument_secrets.append(value)
    if args.get("openai_base_url"):
        env["OPENAI_BASE_URL"] = str(args["openai_base_url"])
    if args.get("openai_organization"):
        env["OPENAI_ORG_ID"] = str(args["openai_organization"])
    if args.get("codex_command"):
        env["CODEX_COMMAND"] = str(args["codex_command"])
    register_secret_values(argument_secrets)
    return env


def cwd(args: JsonObject) -> str:
    return str(args.get("cwd") or os.getcwd())




def mcp_state_dir(args: JsonObject) -> Path:
    from puppetmaster.state import resolve_job_state
    return resolve_job_state(job_id=args.get("job_id"), job_ref=args.get("job_ref"),
                             state_dir=args.get("state_dir"), cwd=Path(cwd(args)))


def require_string(args: JsonObject, name: str) -> str:
    value = args.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} is required")
    return value


def require_job_id(args: JsonObject) -> str:
    value = args.get("job_id")
    if isinstance(value, str) and not value.strip():
        value = None
    ref = args.get("job_ref")
    if isinstance(ref, dict) and value and value != ref.get("job_id"):
        raise ValueError("job_id conflicts with job_ref.job_id")
    if not value and isinstance(args.get("job_ref"), dict):
        value = args["job_ref"].get("job_id")
    if not isinstance(value, str) or not value.strip():
        raise ValueError("job_id or job_ref.job_id is required")
    return value


def optional_job(args: JsonObject) -> list[str]:
    return [require_job_id(args)] if args.get("job_id") or args.get("job_ref") else []


def base_schema() -> JsonObject:
    return {
        "type": "object",
        "properties": {
            "cwd": {"type": "string", "description": "Workspace/repository path."},
            "state_dir": {
                "type": "string",
                "description": (
                    "Optional Puppetmaster state directory, relative to cwd unless absolute. "
                    "Defaults to per-workspace app state outside the repository."
                ),
            },
            "runner_timeout_seconds": {
                "type": "integer",
                "description": "Maximum time to wait for the local Puppetmaster process.",
            },
        },
    }


def job_schema(required: bool = False) -> JsonObject:
    schema = base_schema()
    schema["properties"]["job_id"] = {"type": "string", "description": "Puppetmaster job id."}
    # models.JobRef parses the fields at the boundary. A strict schema here
    # repeated that parse in every job tool's listing.
    schema["properties"]["job_ref"] = {
        "type": "object",
        "description": "The job_ref an asynchronous start returned. Pass it back unchanged.",
        "required": ["job_id", "state_id"],
    }
    if required:
        schema["anyOf"] = [{"required": ["job_id"]}, {"required": ["job_ref"]}]
    return schema


def observe_scm_schema() -> JsonObject:
    schema = job_schema(required=True)
    schema["properties"]["enqueue"] = {
        "type": "boolean",
        "default": True,
        "description": (
            "When false, record host observations only and do not enqueue "
            "same-job follow-ups."
        ),
    }
    return schema


def run_observe_scm(args: JsonObject) -> JsonObject:
    command = ["observe-scm", require_job_id(args), "--json"]
    if args.get("enqueue") is False:
        command.append("--no-enqueue")
    cwd_arg = args.get("cwd")
    if cwd_arg:
        command.extend(["--cwd", str(cwd_arg)])
    return run_cli(command, args)


def status_schema() -> JsonObject:
    schema = job_schema(required=True)
    schema["properties"]["compact"] = {
        "type": "boolean",
        "description": (
            "Default true. Replaces prompt bodies with char-count/SHA-256 refs, "
            "the cost receipt with token and cost totals, and drops registry "
            "bookkeeping from task payloads. false returns the full snapshot."
        ),
        "default": True,
    }
    return schema


def artifacts_schema() -> JsonObject:
    schema = job_schema(required=True)
    schema["properties"]["refs"] = {
        "type": "boolean",
        "description": (
            "Default true: compact artifact refs instead of full payloads "
            "(id/type/task_id/sha256/confidence/created_at, concise "
            "claim/check/decision, evidence summary, validation metadata). "
            "false returns full artifact bodies; prefer show for the stitched "
            "summary."
        ),
        "default": True,
    }
    return schema


def reset_subgraph_schema() -> JsonObject:
    schema = job_schema(required=True)
    schema["properties"]["task_ids"] = {
        "type": "array",
        "items": {"type": "string"},
        "description": (
            "Task ids to reset. Downstream consumer closure is included unless "
            "include_descendants=false."
        ),
    }
    schema["properties"]["task_id"] = {
        "type": "string",
        "description": "Single task id convenience alias for task_ids=[task_id].",
    }
    schema["properties"]["include_descendants"] = {
        "type": "boolean",
        "default": True,
        "description": (
            "When true (default), also reset the consumer closure of the named tasks."
        ),
    }
    schema["required"] = ["job_id"]
    return schema


def cut_task_schema() -> JsonObject:
    schema = job_schema(required=True)
    schema["properties"]["task_id"] = {"type": "string"}
    schema["properties"]["request_id"] = {"type": "string"}
    schema["required"] = ["job_id", "task_id"]
    return schema


def restore_task_schema() -> JsonObject:
    schema = job_schema(required=True)
    schema["properties"]["task_id"] = {"type": "string"}
    schema["required"] = ["job_id", "task_id"]
    return schema


def flow_schema() -> JsonObject:
    return {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["validate", "save", "run", "status", "wait", "resume", "stop", "cut", "list",
                         "claim", "decisions", "review"],
                "description": (
                    "review (with run_id): write the page for the person who signs the run and "
                    "return its path: what is not verified, the files to read first, the decisions, "
                    "each hunk outside a pattern. Give the user that page, not the raw diff. "
                    "decisions (with run_id): the decisions that the build workers reported "
                    "(graph defaults or agent node `decisions: true`), widest scope first. "
                    "claim (with run_id and paths): claim a shared file that you write in the checkout "
                    "of a running flow (a preview, a combined scene). With the Puppetmaster hooks "
                    "installed, your file edits are claimed for you; claim what your own commands "
                    "write. A "
                    "worker's write_scope gate then does not charge it for that file unless the "
                    "worker named the file itself. An unclaimed new file fails the gate of each "
                    "worker that saw it."
                ),
            },
            "graph": {
                "description": (
                    "Graph object, a path to a graph JSON file, or a saved graph id. Shape: "
                    "{id, entry, defaults: {adapter (required: codex|claude-code|cursor|agentic), model?, "
                    "effort?, lanes?, timeout_seconds?}, "
                    "nodes: [...], edges: [{from, to, when?, max?}]}. Node fields by kind: "
                    "agent {id, role: code|explore, task, files?, decisions?}; judge {id, task} (ends in "
                    "VERDICT: PASS|FAIL|PARTIAL); shell {id, command} (a list or prose value is refused; "
                    "read it from $PM_FLOW_CONTEXT JSON, item fields at [\"state\"][\"item\"]); map {id, items, "
                    "concurrency?, reuse?: {inputs, names?} (a follow-up keeps unchanged items), "
                    "graph: <item graph using {{item}}>}; gate {id, question, "
                    "options}; set {id, values}; end {id, status?: pass|fail}. Map items may be "
                    "objects: group many small units per item ({{item.units}}, {{item.files}}) "
                    "so a few workers each own several. All items run at once; concurrency sets a limit. "
                    "A unit's files are everything it writes, including what its own checks generate "
                    "(its render or report dir as a glob, e.g. renders/{{item}}/*); gitignored outputs "
                    "are not judged, and shared assembly outputs belong to one integrate agent after the map. "
                    "Templates: "
                    "{{input}} {{item}} {{out.<node>}} {{state.<k>}}. Example fan-out: "
                    '{"id": "mods", "entry": "all", "defaults": {"adapter": "codex"}, "nodes": [{"id": "all", "kind": "map", '
                    '"items": ["a", "b"], "graph": {"entry": "build", '
                    '"nodes": [{"id": "build", "kind": "agent", "files": ["mods/{{item}}.py"], '
                    '"task": "Implement tasks/{{item}}.md"}, {"id": "check", "kind": "shell", '
                    '"command": "python3 tests/check_{{item}}.py"}, {"id": "done", "kind": "end"}], '
                    '"edges": [{"from": "build", "to": "check"}, {"from": "check", "to": "build", '
                    '"when": "fail", "max": 2}, {"from": "check", "to": "done", "when": "ok"}]}}], '
                    '"edges": []}. Full reference: docs/FLOWS.md.'
                ),
                "anyOf": [{"type": "object"}, {"type": "string"}],
            },
            "input": {"type": "string", "description": "The run's {{input}}."},
            "continue_from": {
                "type": "string",
                "description": (
                    "Prior run id: its nodes resume their own sessions with this input. "
                    "A node whose task changed also gets the updated task."
                ),
            },
            "run_id": {"type": "string"},
            "answer": {"type": "string", "description": "Answer for the gate a run waits at."},
            "restart": {"type": "boolean", "description": "Reopen a failed, stuck or stopped run."},
            "reset_loops": {"type": "boolean"},
            "extra_steps": {"type": "integer", "minimum": 0},
            "wait": {"type": "boolean", "description": "With action=run: block until the run wakes you."},
            "since": {"type": "integer", "minimum": 0, "description": "Only steps after this index."},
            "timeout_seconds": {"type": "number", "minimum": 0},
            "reason": {"type": "string", "description": "With action=cut."},
            "paths": {"type": "array", "items": {"type": "string"},
                      "description": "With action=claim: paths or globs relative to the checkout."},
            "limit": {"type": "integer", "minimum": 1},
            "cwd": {"type": "string", "description": "Workspace the graph runs in and whose state holds the run."},
            "state_dir": {"type": "string"},
            "backend": {"type": "string", "enum": ["sqlite", "file"]},
        },
        "required": ["action"],
    }


def run_flow_tool(args: JsonObject) -> JsonObject:
    from puppetmaster.cli.commands_flow import flow_action

    params = dict(args)
    params.setdefault("cwd", cwd(args))
    params["timeout"] = params.get("timeout_seconds")
    action = str(params.get("action") or "")
    params["answered_via"] = "mcp"
    # The MCP turn cannot block on a whole walk: walks always run detached.
    params["background"] = True
    params["foreground"] = False
    try:
        body, _ = flow_action(
            mcp_state_dir(args), action, params,
            backend=str(args.get("backend") or "sqlite"),
            max_block_seconds=_resolve_max_block_seconds(),
        )
    except ValueError as exc:
        return tool_error(str(exc))
    return {"content": [{"type": "text", "text": json.dumps(body, indent=2, default=str)}]}


def steer_schema() -> JsonObject:
    schema = job_schema(required=True)
    schema["properties"]["message"] = {
        "type": "string",
        "description": "Follow-up instruction for the running worker.",
    }
    schema["properties"]["task_id"] = {
        "type": "string",
        "description": "Limit the steer to one task. Omit to target the job.",
    }
    schema["required"] = ["job_id", "message"]
    return schema


def broadcast_schema() -> JsonObject:
    schema = job_schema(required=True)
    schema["properties"]["message"] = {
        "type": "string",
        "description": "Follow-up instruction fanned out to every live task.",
    }
    schema["required"] = ["job_id", "message"]
    return schema


def dashboard_schema() -> JsonObject:
    schema = job_schema()
    schema["properties"]["job_id"]["description"] = (
        "Optional job to deep-link; omit to land on the jobs index."
    )
    schema["properties"]["port"] = {
        "type": "integer",
        "description": (
            "Dashboard port. Omit to auto-pick the next free port starting "
            "at 8787 (a busy port — e.g. another project's dashboard — is "
            "never silently shared). An explicit port is strict: starting "
            "the dashboard fails if it's busy."
        ),
    }
    schema["properties"]["all_projects"] = {
        "type": "boolean",
        "description": (
            "Aggregate jobs from every Puppetmaster project state dir on this "
            "machine instead of just the current project."
        ),
    }
    schema["properties"]["mobile"] = {
        "type": "boolean",
        "description": (
            "Serve on a phone-reachable Tailscale/LAN address (implies external "
            "bind) and return a scannable QR. Still unauthenticated + read-only — "
            "use only over Tailscale or a trusted LAN."
        ),
    }
    schema["properties"]["qr"] = {
        "type": "boolean",
        "description": (
            "Return a QR of the URL (a PNG path to embed inline, or ASCII "
            "fallback). Implied by mobile."
        ),
    }
    schema["properties"]["stop"] = {
        "type": "boolean",
        "description": "Stop the detached background dashboard tracked for this state dir.",
    }
    return schema


def gc_schema() -> JsonObject:
    schema = base_schema()
    schema["properties"].update(
        {
            "older_than_days": {
                "type": "number",
                "default": 7.0,
                "description": "Only reap terminal jobs finished more than N days ago.",
            },
            "all_projects": {
                "type": "boolean",
                "description": "Sweep every Puppetmaster project state dir on this machine.",
            },
            "force": {
                "type": "boolean",
                "description": "Actually delete. Omit for a dry-run that only reports.",
            },
        }
    )
    return schema


def rollup_schema() -> JsonObject:
    schema = base_schema()
    schema["properties"].update(
        {
            "effort_id": {
                "type": "string",
                "description": "Only include jobs tagged with this effort id. Omit for all.",
            },
            "all_projects": {
                "type": "boolean",
                "description": "Aggregate across every project state dir (usual for an effort).",
            },
        }
    )
    return schema


def effort_index_schema() -> JsonObject:
    schema = base_schema()
    schema["properties"].update(
        {
            "effort_id": {
                "type": "string",
                "description": (
                    "Effort id to index. Omit to use the most recently tagged effort "
                    "(sidecar tagged_at / efforts_seen)."
                ),
            },
            "type": {
                "type": "string",
                "description": "Only include artifacts of this type (finding, decision, ...).",
            },
            "query": {
                "type": "string",
                "description": "Substring filter on claim, check, or decision.",
            },
            "expand": {
                "type": "boolean",
                "description": "Include full payload bodies. Default is compact refs only.",
            },
            "all_projects": {
                "type": "boolean",
                "description": "Index every project state dir (usual for a multi-worktree effort).",
            },
        }
    )
    return schema


def gate_schema() -> JsonObject:
    schema = base_schema()
    schema["properties"].update(
        {
            "gate_cwd": {
                "type": "string",
                "description": "Working tree to evaluate gates against. Defaults to cwd.",
            },
            "require_diff": {
                "type": "boolean",
                "description": "Fail unless the tree has a non-empty diff (an edit happened).",
            },
            "command": {
                "type": "string",
                "description": "Oracle command; must exit 0 (e.g. the test/parity suite).",
            },
            "ratchet_command": {
                "type": "string",
                "description": "Command printing JSON metrics on stdout for the ratchet gate.",
            },
            "metric": {
                "type": "string",
                "description": "Metric key the ratchet enforces (monotonic; may only shrink).",
            },
            "committed": {
                "type": "boolean",
                "description": "Fail if the tree has uncommitted changes after the run.",
            },
            "gates": {
                "type": "array",
                "items": {"type": "object"},
                "description": "Full gate specs ([{kind,...}]) for gates the flags don't cover.",
            },
        }
    )
    return schema


def feed_schema() -> JsonObject:
    schema = job_schema(required=True)
    schema["properties"]["limit"] = {
        "type": "integer",
        "description": "Limit feed to the most recent N artifacts.",
    }
    return schema


def follow_schema() -> JsonObject:
    schema = job_schema(required=True)
    schema["properties"].update(
        {
            "since_cursor": {
                "type": "integer",
                "default": 0,
                "description": "Resume from this event cursor (use the previous next_cursor).",
            },
            "timeout_seconds": {
                "type": "number",
                "default": 10,
                "description": "Maximum seconds to block waiting for new artifacts.",
            },
            "poll_interval_seconds": {
                "type": "number",
                "default": 0.1,
                "description": "Internal poll interval; lower = lower latency, higher = lighter on storage.",
            },
            "limit": {
                "type": "integer",
                "description": "Optional cap on the number of artifacts returned in one batch.",
            },
            "refs": {
                "type": "boolean",
                "description": "Return compact artifact refs without full payload bodies.",
            },
            "include_types": {
                "type": "array", "items": {"type": "string"},
                "description": "Only return these artifact types; the event cursor still advances over all events.",
            },
            "exclude_types": {
                "type": "array", "items": {"type": "string"},
                "description": "Omit these artifact types while advancing the durable cursor.",
            },
            "max_bytes": {
                "type": "integer",
                "description": "Bound the serialized item response size.",
            },
            "backend": {
                "type": "string",
                "enum": ["file", "sqlite"],
                "default": "sqlite",
                "description": "Coordination backend to open. Match the one used by your jobs.",
            },
        }
    )
    return schema


def await_schema() -> JsonObject:
    schema = job_schema(required=True)
    schema["properties"].update(
        {
            "timeout_seconds": {
                "type": "number",
                "default": 25,
                "description": (
                    "Maximum seconds to block waiting for the job to finish. Bounded so "
                    "the MCP turn returns; if it times out, call again to keep awaiting."
                ),
            },
            "poll_interval_seconds": {
                "type": "number",
                "default": 0.25,
                "description": "Internal poll interval while blocked.",
            },
            "backend": {
                "type": "string",
                "enum": ["file", "sqlite"],
                "default": "sqlite",
                "description": "Coordination backend to open. Match the one used by your jobs.",
            },
            "summary": {
                "type": "string",
                "enum": list(AWAIT_SUMMARY_MODES),
                "default": "compact",
                "description": (
                    "Completion payload shape. compact (default): counts, deduped "
                    "headlines, exceptions, and a summary_ref to the full stitched "
                    "text. full: the full stitched markdown under `summary`. none: "
                    "status only. PUPPETMASTER_AWAIT_SUMMARY sets the default when "
                    "omitted."
                ),
            },
        }
    )
    return schema


def _allowed_model_ids_schema_property() -> JsonObject:
    return {
        "type": "array",
        "items": {"type": "string"},
        "description": (
            "Explicit allowlist of model identities for auto-routing "
            "(registry ids like cursor/grok-4-5 or adapter names like "
            "grok-4.5 / composer-2.5). An empty array fails closed; omit "
            "to allow unrestricted routing."
        ),
    }


def _auto_route_schema_properties(*, include_required_tags: bool = True) -> JsonObject:
    props: JsonObject = {
        "auto_route": {
            "type": "boolean",
            "description": (
                "Enable per-task model routing. Defaults to true when no `model` "
                "is pinned, false otherwise."
            ),
        },
        "routing_policy": {
            "type": "string",
            "enum": ["balanced", "cheap", "absolute-cheapest", "quality", "escalating"],
            "description": "Routing policy for auto-routed workers.",
        },
        "max_cost_usd": {
            "type": "number",
            "description": "Hard cap on estimated per-call USD cost for auto-routed workers.",
        },
        "min_capability": {
            "type": "integer",
            "description": "Force classifier output to this value (0..100) for auto-routed workers.",
        },
        "allowed_model_ids": _allowed_model_ids_schema_property(),
    }
    if include_required_tags:
        props["required_tags"] = {
            "type": "array",
            "items": {"type": "string"},
            "description": "Only consider models whose tags include ALL of these for auto-routed workers.",
        }
    return props


def job_scope_schema_properties() -> JsonObject:
    return {name: {"type": "string", "minLength": 1, "maxLength": 256,
                   "description": "Explicit job scope metadata; omitted means unknown."}
            for name in ("origin", "project_id", "session_id")}


def goal_schema(default_goal: str) -> JsonObject:
    from puppetmaster.playbooks import PLAYBOOK_IDS

    schema = base_schema()
    schema["properties"].update(budget_schema_properties())
    schema["properties"].update(job_scope_schema_properties())
    schema["properties"].update(
        {
            "goal": {
                "type": "string",
                "description": "Goal/prompt to send to the worker.",
                "default": default_goal,
            },
            "label": {
                "type": "string",
                "description": (
                    "Short human-readable label (3-6 words) shown as the job's "
                    "headline on the dashboard and in `puppetmaster_jobs`. Set one "
                    "by default so runs stay scannable; when omitted, a title is "
                    "derived from the goal."
                ),
            },
            "launch_key": {
                "type": "string",
                "description": "Optional caller-generated key; retries with the same request resume one durable job.",
            },
            "playbook": {
                "type": "string",
                "enum": list(PLAYBOOK_IDS),
                "description": (
                    "Optional universal recipe (investigation, bug-fix, feature, "
                    "interrogate, hillclimb). Adapter-agnostic; stamps verb, "
                    "roles, and gates. Not a Cursor plugin."
                ),
            },
            "ratchet_command": {
                "type": "string",
                "description": "Hillclimb only: command that prints the metric. Ignored unless metric is also set.",
            },
            "metric": {
                "type": "string",
                "description": "Hillclimb only: metric name to ratchet. Ignored unless ratchet_command is also set.",
            },
            "model": {"type": "string", "description": "Optional provider model name."},
            "timeout_seconds": {
                "type": "integer",
                "description": "Worker timeout passed to the adapter.",
            },
            "max_output_bytes": {
                "type": "integer",
                "description": (
                    "Optional hard limit, in bytes, for the whole worker CLI "
                    "output stream (stdout plus stderr). The count includes "
                    "structured JSON events, tool calls, and tool output, not "
                    "only the final answer. A run that goes above it stops at "
                    "once and is blocked. A normal coding worker can write "
                    "megabytes, so small caps stop most runs early. Leave it "
                    "unset unless it guards against a runaway worker."
                ),
            },
            "cursor_api_key": {
                "type": "string",
                "description": "Optional Cursor API key. Prefer MCP env config instead.",
            },
            "disable_memory": {
                "type": "boolean",
                "description": (
                    "Skip promoted shared-memory injection for a fresh perspective. "
                    "Evaluative worker roles skip memory by default."
                ),
            },
        }
    )
    schema["required"] = ["goal"]
    return schema


RESUME_FROM_SCHEMA: JsonObject = {
    "type": "object",
    "required": ["job_id"],
    "properties": {
        "job_id": {"type": "string"},
        "task_id": {"type": "string"},
        "role": {"type": "string"},
    },
    "description": (
        "Resume the provider session of a prior codex / claude-code worker in this "
        "state store (by task_id, else role). The worker still runs as a new task "
        "with its own receipts; when the session is unavailable it runs fresh and "
        "records why."
    ),
}


def swarm_schema() -> JsonObject:
    schema = goal_schema("Review this repo and produce structured artifacts.")
    schema["properties"].update(
        {
            "roles": {
                "type": "array",
                "items": {
                    "anyOf": [
                        {"type": "string"},
                        {
                            "type": "object",
                            "required": ["name", "instruction"],
                            "properties": {
                                "name": {"type": "string"},
                                "instruction": {"type": "string"},
                                "source_scope": {"type": "array", "items": {"type": "string"}},
                                "negative_scope": {"type": "array", "items": {"type": "string"}},
                                "resume_from": RESUME_FROM_SCHEMA,
                            },
                        },
                    ]
                },
                "description": "Optional structured assignments. Omit for one analysis worker; bare multi-role names are accepted with a duplication warning.",
            },
            "config": {"type": "string", "description": "Optional workflow config path."},
            "max_timeout_seconds": {
                "type": "integer",
                "description": (
                    "Absolute ceiling a worker may reach while still showing "
                    "progress, and the value a worker is actually killed at. "
                    "Used as given, floored at the base timeout. Defaults to 3x "
                    "the base timeout, where base = timeout_seconds + 30s grace "
                    "(so timeout_seconds=600 defaults to a 1890s ceiling)."
                ),
            },
            "adapter": {
                "type": "string",
                "enum": list(SWARM_ANALYSIS_ADAPTERS),
                "description": "Adapter to use for generated role configs. Required for custom roles unless config or allow_local_demo is set.",
            },
            "allow_local_demo": {
                "type": "boolean",
                "default": False,
                "description": "Allow custom roles to use the deterministic local demo adapter.",
            },
            "worker_mode": {
                "type": "string",
                "enum": ["subprocess", "inline", "daemon"],
                "default": "subprocess",
                "description": "Worker execution mode.",
            },
            "auto_route": {
                "type": "boolean",
                "description": (
                    "Enable per-task model routing. Defaults to true when no `model` is pinned, "
                    "false otherwise. Pass true to force-route even with a pinned model, or false to disable."
                ),
            },
            "routing_policy": {
                "type": "string",
                "enum": ["balanced", "cheap", "absolute-cheapest", "quality", "escalating"],
                "description": "Routing policy for auto-routed workers. Defaults to 'balanced'.",
            },
            "max_cost_usd": {
                "type": "number",
                "description": "Routing constraint on estimated per-call USD cost; not a total-run circuit breaker.",
            },
            "min_capability": {
                "type": "integer",
                "description": "Force classifier output to this value (0..100) for auto-routed workers.",
            },
            "required_tags": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Only consider models whose tags include ALL of these for auto-routed workers.",
            },
            "allowed_model_ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Explicit allowlist of model identities for auto-routing "
                    "(registry ids like cursor/grok-4-5 or adapter names like "
                    "grok-4.5 / composer-2.5). When set, no other model may be "
                    "selected or used for reroute."
                ),
            },
        }
    )
    return schema


def review_schema() -> JsonObject:
    """Schema for generic review dispatch.

    Keep this separate from platform-specific review schemas so the absence of
    ``adapter`` is visible to MCP clients as an intentional fail-closed choice,
    not a hidden Cursor default.
    """
    schema = swarm_schema()
    for name in ("roles", "config", "allow_local_demo"):
        schema["properties"].pop(name, None)
    schema["properties"]["adapter"] = {
        "type": "string",
        "enum": [name for name in SWARM_ANALYSIS_ADAPTERS if name != "local"],
        "description": (
            "Explicit reviewer platform. Overrides the persisted default reviewer."
        ),
    }
    schema["properties"]["platform"] = {
        "type": "string",
        "enum": [name for name in SWARM_ANALYSIS_ADAPTERS if name != "local"],
        "description": "Alias for adapter; pass only one of adapter or platform.",
    }
    schema["description"] = (
        "Generic review: explicit adapter/platform, then configured default "
        "reviewer; no built-in default."
    )
    return schema


def cursor_swarm_schema() -> JsonObject:
    schema = swarm_schema()
    schema["properties"].pop("adapter", None)
    schema["properties"].pop("allow_local_demo", None)
    schema["properties"]["worker_mode"]["default"] = "subprocess"
    return schema


def codegraph_search_schema() -> JsonObject:
    schema = base_schema()
    schema["properties"].update(
        {
            "query": {
                "type": "string",
                "description": "Symbol name or substring to search the local CodeGraph index for.",
            },
            "kind": {
                "type": "string",
                "description": "Optional symbol kind filter (e.g. function, class, method, route).",
            },
            "limit": {
                "type": "integer",
                "description": "Maximum number of matches to return.",
            },
            "json": {
                "type": "boolean",
                "default": True,
                "description": "Return CodeGraph output as JSON. Set false for human-readable text.",
            },
        }
    )
    schema["required"] = ["query"]
    return schema


def codegraph_context_schema() -> JsonObject:
    schema = base_schema()
    schema["properties"].update(
        {
            "task": {
                "type": "string",
                "description": "Natural-language task description; CodeGraph returns relevant entry points and symbols.",
            },
            "max_nodes": {
                "type": "integer",
                "default": 15,
                "description": "Upper bound on graph nodes returned in the context bundle.",
            },
            "format": {
                "type": "string",
                "enum": ["markdown", "json", "text"],
                "default": "markdown",
                "description": "Output format for the context bundle.",
            },
        }
    )
    schema["required"] = ["task"]
    return schema


def codegraph_affected_schema() -> JsonObject:
    schema = base_schema()
    schema["properties"].update(
        {
            "files": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Changed source file paths (relative to cwd) whose tests should be discovered.",
            },
            "depth": {
                "type": "integer",
                "description": "Max dependency traversal depth (CodeGraph default: 5).",
            },
            "filter": {
                "type": "string",
                "description": "Custom glob used to identify test files (e.g. 'tests/**/*.py').",
            },
            "json": {
                "type": "boolean",
                "default": True,
                "description": "Return CodeGraph output as JSON. Set false for human-readable text.",
            },
        }
    )
    schema["required"] = ["files"]
    return schema


def codegraph_files_schema() -> JsonObject:
    schema = base_schema()
    schema["properties"].update(
        {
            "path": {
                "type": "string",
                "description": "Optional sub-path to scope the file listing.",
            },
            "format": {
                "type": "string",
                "description": "CodeGraph format option for the listing (e.g. tree, list).",
            },
            "filter": {
                "type": "string",
                "description": "Glob filter applied to the listing.",
            },
            "max_depth": {
                "type": "integer",
                "description": "Maximum directory depth to display.",
            },
            "json": {
                "type": "boolean",
                "default": True,
                "description": "Return CodeGraph output as JSON. Set false for human-readable text.",
            },
        }
    )
    return schema


def codegraph_init_schema() -> JsonObject:
    schema = base_schema()
    schema["properties"]["index"] = {
        "type": "boolean",
        "default": False,
        "description": "If true, run a full index immediately after initialization.",
    }
    return schema


def mcp_cleanup_schema() -> JsonObject:
    return {
        "type": "object",
        "properties": {
            "kill_stale": {
                "type": "boolean",
                "default": False,
                "description": (
                    "If true, SIGTERM/SIGKILL Puppetmaster MCP servers whose "
                    "heartbeat is older than stale_after_seconds. The current "
                    "process is never signalled."
                ),
            },
            "pids": {
                "type": "array",
                "items": {"type": "integer"},
                "description": "Explicit MCP server PIDs to terminate. Intersects other selectors.",
            },
            "workspace": {
                "type": "string",
                "description": "Explicit workspace selector; normalized before matching.",
            },
            "idle_after_seconds": {
                "type": "number",
                "minimum": 0,
                "description": "Terminate only servers with no inbound MCP message for this many seconds.",
            },
            "stale_after_seconds": {
                "type": "integer",
                "default": 300,
                "description": "Heartbeat age in seconds beyond which a server is considered stale.",
            },
        },
    }


def repair_codegraph_schema() -> JsonObject:
    schema = base_schema()
    schema["properties"].update(
        {
            "cursor_node": {
                "type": "string",
                "description": (
                    "Path to Cursor's bundled Node binary. Auto-detected from common "
                    "macOS/Linux/Windows install locations when omitted."
                ),
            },
            "codegraph_install": {
                "type": "string",
                "description": (
                    "Path to the global @colbymchenry/codegraph install directory. "
                    "Resolved from `npm root -g` when omitted."
                ),
            },
            "npm_command": {
                "type": "string",
                "default": "npm",
                "description": "npm binary to invoke (default: npm).",
            },
            "rebuild_timeout_seconds": {
                "type": "integer",
                "default": 180,
                "description": "Hard timeout for the npm rebuild step.",
            },
            "verify": {
                "type": "boolean",
                "default": True,
                "description": "Run `codegraph status` under Cursor's Node after the rebuild.",
            },
            "verify_cwd": {
                "type": "string",
                "description": (
                    "Workspace to run the verification `codegraph status` in. "
                    "Defaults to the cwd argument or process cwd."
                ),
            },
        }
    )
    return schema


def codex_schema() -> JsonObject:
    schema = goal_schema("Implement the requested change and run focused tests.")
    schema["properties"].update(
        {
            "model": {
                "type": "string",
                "description": (
                    "Optional Codex model name. Omitted: the model in your Codex config."
                ),
            },
            "sandbox": {
                "type": "string",
                "enum": ["read-only", "workspace-write", "danger-full-access"],
                "description": "Codex sandbox mode. Defaults to workspace-write.",
            },
            "approval_policy": {
                "type": "string",
                "default": "never",
                "description": "Codex approval policy for non-interactive automation.",
            },
            "allow_dirty": {
                "type": "boolean",
                "default": False,
                "description": "Allow Codex to run in a dirty working tree.",
            },
            "isolate": {
                "type": "boolean",
                "default": False,
                "description": (
                    "Run this job in its own git worktree on a new pm/implement-* branch cut "
                    "from HEAD (under the Puppetmaster state dir), with node_modules/.venv "
                    "linked in. Parallel jobs on one repo then never collide and never touch "
                    "your checkout; the worker's commits land on that branch for you to merge. "
                    "Uncommitted changes in your checkout are not carried over."
                ),
            },
            "allow_non_worktree": {
                "type": "boolean",
                "default": False,
                "description": (
                    "Allow a write-capable run outside a git work tree "
                    "(no diff attribution; `git init` is usually better)."
                ),
            },
            "executable": {
                "type": "string",
                "description": "Optional Codex CLI executable or command override.",
            },
            "dangerously_bypass_approvals_and_sandbox": {
                "type": "boolean",
                "default": False,
                "description": (
                    "Disable Codex sandbox and approval prompts. Only when externally sandboxed."
                ),
            },
            "disable_codegraph": {
                "type": "boolean",
                "default": False,
                "description": "Skip CodeGraph context injection.",
            },
            "codex_command": {
                "type": "string",
                "description": "Optional Codex CLI command override (e.g. path to codex binary).",
            },
            **_auto_route_schema_properties(include_required_tags=False),
            **_quality_schema_properties(),
        }
    )
    return schema


def claude_schema() -> JsonObject:
    schema = goal_schema("Implement the requested change and run focused tests.")
    schema["properties"].update(
        {
            "model": {
                "type": "string",
                "description": (
                    "Optional Claude model name. Defaults to claude-opus-5-5 "
                    "(the everyday frontier flagship) when omitted and no "
                    "router model is stamped."
                ),
            },
            "permission_mode": {
                "type": "string",
                "default": "acceptEdits",
                "description": "Claude Code permission mode.",
            },
            "allow_dirty": {
                "type": "boolean",
                "default": False,
                "description": "Allow Claude Code to run in a dirty working tree.",
            },
            "isolate": {
                "type": "boolean",
                "default": False,
                "description": (
                    "Run this job in its own git worktree on a new pm/implement-* branch cut "
                    "from HEAD (under the Puppetmaster state dir), with node_modules/.venv "
                    "linked in. Parallel jobs on one repo then never collide and never touch "
                    "your checkout; the worker's commits land on that branch for you to merge. "
                    "Uncommitted changes in your checkout are not carried over."
                ),
            },
            "allow_non_worktree": {
                "type": "boolean",
                "default": False,
                "description": (
                    "Allow the run outside a git work tree "
                    "(no diff attribution; `git init` is usually better)."
                ),
            },
            "anthropic_api_key": {
                "type": "string",
                "description": "Optional Anthropic API key. Prefer MCP env config instead.",
            },
            "claude_code_command": {
                "type": "string",
                "description": "Optional Claude Code command, such as npx -y @anthropic-ai/claude-code.",
            },
            **_auto_route_schema_properties(include_required_tags=False),
            **_quality_schema_properties(),
        }
    )
    return schema


def cursor_implement_schema() -> JsonObject:
    schema = goal_schema("Implement the requested change end to end and leave the diff in the tree.")
    schema["properties"].update(
        {
            "allow_dirty": {
                "type": "boolean",
                "default": False,
                "description": "Allow the implement run to start in a dirty working tree.",
            },
            "isolate": {
                "type": "boolean",
                "default": False,
                "description": (
                    "Run this job in its own git worktree on a new pm/implement-* branch cut "
                    "from HEAD (under the Puppetmaster state dir), with node_modules/.venv "
                    "linked in. Parallel jobs on one repo then never collide and never touch "
                    "your checkout; the worker's commits land on that branch for you to merge. "
                    "Uncommitted changes in your checkout are not carried over."
                ),
            },
            "allow_non_worktree": {
                "type": "boolean",
                "default": False,
                "description": (
                    "Allow the implement run outside a git work tree "
                    "(no diff attribution; `git init` is usually better)."
                ),
            },
            **_auto_route_schema_properties(include_required_tags=False),
            **_quality_schema_properties(),
        }
    )
    return schema


def implement_schema() -> JsonObject:
    schema = cursor_implement_schema()
    schema["properties"].update(
        {
            "adapter": {
                "type": "string",
                "enum": ["cursor", "claude-code", "codex", "hermes", "antigravity", "agentic"],
                "description": (
                    "Force a specific implement-capable platform. Omit to use whichever "
                    "platform the lock has enabled (cursor preferred, then claude-code, "
                    "then codex, then hermes, then antigravity, then agentic)."
                ),
            },
            "sandbox": {
                "type": "string",
                "description": "Codex sandbox mode (only used when the codex adapter runs).",
            },
            "permission_mode": {
                "type": "string",
                "default": "acceptEdits",
                "description": "Claude Code permission mode (only used when the claude-code adapter runs).",
            },
        }
    )
    return schema


def edit_schema() -> JsonObject:
    """Schema for the lightweight, synchronous in-place ``edit`` verb."""
    return {
        "type": "object",
        "properties": {
            **budget_schema_properties(),
            "instruction": {
                "type": "string",
                "description": "What to change, in plain language (one focused edit).",
            },
            "cwd": {
                "type": "string",
                "description": "Workspace/repo to edit in. Defaults to the server's cwd.",
            },
            "adapter": {
                "type": "string",
                "enum": ["cursor", "claude-code", "codex", "hermes", "antigravity", "agentic"],
                "description": (
                    "Force a full-edit adapter. Omit to use the highest-priority "
                    "adapter the platform lock enables."
                ),
            },
            "model": {
                "type": "string",
                "description": "Pin the model (overrides cheap auto-routing).",
            },
            "provider": {
                "type": "string",
                "description": "Inference provider (Hermes or agentic adapter).",
            },
            "routing_policy": {
                "type": "string",
                "enum": ["cheap", "absolute-cheapest", "balanced", "quality", "escalating"],
                "default": "cheap",
                "description": "Router policy when not pinning a model (default: cheap).",
            },
            "auto_route": {
                "type": "boolean",
                "default": True,
                "description": "Let the router pick the cheapest sufficient model. Set false to use the adapter default.",
            },
            "timeout_seconds": {
                "type": "integer",
                "description": "Adapter timeout (default 300).",
            },
            "disable_codegraph": {
                "type": "boolean",
                "description": "Skip CodeGraph context injection (e.g. non-repo edits).",
            },
            "executable": {
                "type": "string",
                "description": "Override the adapter executable / command.",
            },
            "allowed_model_ids": _allowed_model_ids_schema_property(),
            **_quality_schema_properties(),
        },
        "required": ["instruction"],
    }


def browser_swarm_schema() -> JsonObject:
    """Schema for the async browser-QA swarm verb."""
    return {
        "type": "object",
        "properties": {
            **budget_schema_properties(),
            **job_scope_schema_properties(),
            "tasks": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
                "description": (
                    "One or more QA missions. Each runs as its own parallel "
                    "browser worker against the live site."
                ),
            },
            "cwd": {
                "type": "string",
                "description": "Workspace/repo for context. Defaults to the server's cwd.",
            },
            "adapter": {
                "type": "string",
                "enum": ["hermes", "agentic"],
                "description": (
                    "Browser adapter. Hermes is preferred (agent-browser CLI). "
                    "agentic uses the stdlib CDP engine (OpenRouter / standalone keys). "
                    "Omit to prefer Hermes, falling back to agentic if Hermes is locked out."
                ),
            },
            "model": {
                "type": "string",
                "description": "Pin the model (overrides the strong-model routing floor).",
            },
            "provider": {
                "type": "string",
                "description": (
                    "Provider slug (Hermes: anthropic/…; agentic: openrouter/openai/…)."
                ),
            },
            "toolsets": {
                "type": "string",
                "description": "Override toolsets (default: file,web,vision,browser).",
            },
            "min_capability": {
                "type": "integer",
                "description": "Override the strong-model capability floor (default 80, 0..100).",
            },
            "timeout_seconds": {
                "type": "integer",
                "description": "Per-worker timeout (default 1200; live browser flows are slow).",
            },
            "routing_policy": {
                "type": "string",
                "enum": ["cheap", "absolute-cheapest", "balanced", "quality", "escalating"],
                "default": "balanced",
                "description": "Router policy above the capability floor (default: balanced).",
            },
            "worker_mode": {
                "type": "string",
                "enum": ["subprocess", "inline", "daemon"],
                "default": "subprocess",
                "description": "subprocess (default) runs workers in parallel; inline serializes them.",
            },
            "executable": {
                "type": "string",
                "description": "Override the hermes executable / command.",
            },
        },
        "required": ["tasks"],
    }


def prewalk_schema() -> JsonObject:
    """Schema for the async plan→implement→verify ``prewalk`` verb."""
    return {
        "type": "object",
        "properties": {
            **budget_schema_properties(),
            **job_scope_schema_properties(),
            "goal": {
                "type": "string",
                "description": (
                    "What to plan (quality), implement (cheap), and verify "
                    "(balanced)."
                ),
            },
            "cwd": {
                "type": "string",
                "description": "Workspace/repo to work in. Defaults to the server's cwd.",
            },
            "adapter": {
                "type": "string",
                "enum": ["cursor", "claude-code", "codex", "hermes", "antigravity", "agentic"],
                "description": (
                    "Force the implement adapter. Omit to use the highest-priority "
                    "adapter the platform lock enables."
                ),
            },
            "plan_adapter": {
                "type": "string",
                "description": (
                    "Force the plan adapter. Default: local + auto_route so the "
                    "router picks a quality model."
                ),
            },
            "verify_adapter": {
                "type": "string",
                "description": (
                    "Force the verify adapter (read-only). Default: same as "
                    "plan_adapter (or local)."
                ),
            },
            "model": {
                "type": "string",
                "description": "Pin the implement model (overrides cheap auto-routing).",
            },
            "plan_model": {
                "type": "string",
                "description": "Pin the plan model (overrides quality auto-routing).",
            },
            "verify_model": {
                "type": "string",
                "description": (
                    "Pin the verify model (overrides balanced auto-routing)."
                ),
            },
            "auto_route": {
                "type": "boolean",
                "default": True,
                "description": (
                    "Let the router pick models (quality for plan, cheap for "
                    "implement, balanced for verify). Set false to use each "
                    "adapter's default."
                ),
            },
            "timeout_seconds": {
                "type": "integer",
                "description": "Plan/implement worker timeout (default 900).",
            },
            "verify_timeout_seconds": {
                "type": "integer",
                "description": (
                    "Verify-stage timeout (default: timeout_seconds or 600)."
                ),
            },
            "allow_dirty": {
                "type": "boolean",
                "description": "Allow the implement worker in a dirty working tree.",
            },
            "isolate": {
                "type": "boolean",
                "default": False,
                "description": (
                    "Run this job in its own git worktree on a new pm/implement-* branch cut "
                    "from HEAD (under the Puppetmaster state dir), with node_modules/.venv "
                    "linked in. Parallel jobs on one repo then never collide and never touch "
                    "your checkout; the worker's commits land on that branch for you to merge. "
                    "Uncommitted changes in your checkout are not carried over."
                ),
            },
            "allow_non_worktree": {
                "type": "boolean",
                "description": "Allow implement outside a git work tree.",
            },
            "disable_codegraph": {
                "type": "boolean",
                "description": "Skip CodeGraph context injection.",
            },
            "disable_memory": {
                "type": "boolean",
                "description": "Skip promoted shared-memory injection.",
            },
            "worker_mode": {
                "type": "string",
                "enum": ["subprocess", "inline", "daemon"],
                "default": "subprocess",
                "description": (
                    "Orchestration mode (default subprocess: plan, implement, "
                    "then verify)."
                ),
            },
            "allowed_model_ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Explicit allowlist of model identities for auto-routing "
                    "(registry ids or adapter names such as grok-4.5 / composer-2.5)."
                ),
            },
        },
        "required": ["goal"],
    }


def agentic_schema() -> JsonObject:
    schema = goal_schema("Implement the requested change and run focused tests.")
    schema["properties"].update(
        {
            "mode": {
                "type": "string",
                "enum": ["analyze", "implement"],
                "default": "implement",
                "description": (
                    "analyze = read-only structured findings; implement = full-edit "
                    "with git-diff PATCH attribution."
                ),
            },
            "provider": {
                "type": "string",
                "description": (
                    "Provider slug (openai, anthropic, gemini, openrouter, ...). "
                    "Routes credentials and wire protocol."
                ),
            },
            "model": {
                "type": "string",
                "description": "Optional provider model name.",
            },
            "max_turns": {
                "type": "integer",
                "description": "Cap on tool-use iterations (default 12).",
            },
            "temperature": {
                "type": "number",
                "description": "Sampling temperature override (only sent if provided).",
            },
            "reasoning_effort": {
                "type": "string",
                "enum": ["none", "low", "medium", "high", "xhigh", "max"],
                "description": "Reasoning effort level for OpenAI-style models.",
            },
            "allow_dirty": {
                "type": "boolean",
                "default": False,
                "description": "Allow the run in a dirty working tree.",
            },
            "isolate": {
                "type": "boolean",
                "default": False,
                "description": (
                    "Run this job in its own git worktree on a new pm/implement-* branch cut "
                    "from HEAD (under the Puppetmaster state dir), with node_modules/.venv "
                    "linked in. Parallel jobs on one repo then never collide and never touch "
                    "your checkout; the worker's commits land on that branch for you to merge. "
                    "Uncommitted changes in your checkout are not carried over."
                ),
            },
            "allow_non_worktree": {
                "type": "boolean",
                "default": False,
                "description": (
                    "Allow a write-capable run outside a git work tree "
                    "(no diff attribution; `git init` is usually better)."
                ),
            },
            "disable_codegraph": {
                "type": "boolean",
                "default": False,
                "description": "Skip CodeGraph context injection.",
            },
            **_auto_route_schema_properties(),
            **_quality_schema_properties(),
        }
    )
    return schema


def openai_schema() -> JsonObject:
    schema = goal_schema("Produce structured findings/risks/decisions for the requested task.")
    schema["properties"].update(
        {
            "openai_api_key": {
                "type": "string",
                "description": "Optional OpenAI API key. Prefer MCP env config instead.",
            },
            "openai_base_url": {
                "type": "string",
                "description": "Override the OpenAI base URL (e.g. for OpenAI-compatible providers).",
            },
            "openai_organization": {
                "type": "string",
                "description": "Optional OpenAI organization id.",
            },
            "max_output_tokens": {
                "type": "integer",
                "description": "Cap on completion tokens. Off by default to let the model finish.",
            },
            "legacy_max_tokens": {
                "type": "boolean",
                "default": False,
                "description": (
                    "Send the deprecated `max_tokens` field instead of "
                    "`max_completion_tokens`. Use for OpenAI-compatible providers."
                ),
            },
            "temperature": {
                "type": "number",
                "description": "Sampling temperature override (only sent if provided).",
            },
            "reasoning_effort": {
                "type": "string",
                "enum": ["none", "low", "medium", "high", "xhigh", "max"],
                "description": "Reasoning effort level for GPT-5+ models.",
            },
            "disable_codegraph": {
                "type": "boolean",
                "default": False,
                "description": "Skip CodeGraph context injection (e.g. for non-repo prompts).",
            },
            **_quality_schema_properties(),
        }
    )
    return schema


def tool_to_json(tool: McpTool) -> JsonObject:
    return {
        "name": tool.name,
        "description": tool.description,
        "inputSchema": tool.input_schema,
    }


def tool_error(message: str, payload: Optional[JsonObject] = None) -> JsonObject:
    body: JsonObject = {"error": message}
    if payload:
        body.update(payload)
    return {"content": [{"type": "text", "text": json.dumps(body, indent=2)}], "isError": True}


def error_response(request_id: Any, code: int, message: str) -> JsonObject:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def bounded_metadata_schema(*, changes=False, economics=False):
    schema = job_schema(required=False)
    props = schema['properties']
    props['backend'] = {'type': 'string', 'enum': ['file', 'sqlite']}
    if economics:
        schema['required'] = ['job_ref']
        props['job_ref']['required'] = ['job_id', 'state_id', 'version', 'incarnation']
        props['expected_summary_revision'] = {'type': 'integer', 'minimum': 0, 'maximum': 9007199254740991}
    else:
        props.update(job_scope_schema_properties())
        props.update({'cursor': {'type': 'string'}, 'status': {'type': 'string', 'maxLength': 64},
                      'limit': {'type': 'integer', 'minimum': 1, 'maximum': 200},
                      'max_scan': {'type': 'integer', 'minimum': 1, 'maximum': 1000},
                      'max_bytes': {'type': 'integer', 'minimum': 1024, 'maximum': 262144}})
        if changes:
            props['after_revision'] = {'type': 'integer', 'minimum': 0, 'maximum': 9007199254740991}
    return schema


def _run_bounded_metadata(args, command):
    from puppetmaster.models import JobRef, to_jsonable
    from puppetmaster.state import resolve_metadata_state
    ref = JobRef(**args['job_ref']) if args.get('job_ref') is not None else None
    root = resolve_metadata_state(job_ref=ref, job_id=args.get('job_id'),
                                  state_dir=args.get('state_dir'), cwd=Path(cwd(args)))
    store = create_store(str(args.get('backend') or 'sqlite'), root)
    if command == 'selected-economics':
        result = store.get_selected_economics(ref, expected_summary_revision=args.get('expected_summary_revision'))
    else:
        kwargs = {name: args[name] for name in ('cursor', 'limit', 'max_scan', 'max_bytes',
                  'status', 'origin', 'project_id', 'session_id') if name in args}
        kwargs['job_ref'] = ref
        result = (store.read_job_summary_changes(after_revision=args.get('after_revision', 0), **kwargs)
                  if command == 'job-summary-changes' else store.list_job_summaries(**kwargs))
    return {'content': [{'type': 'text', 'text': json.dumps(to_jsonable(result), ensure_ascii=True, separators=(',', ':'))}], 'isError': False}


def run_job_summaries(args):
    return _run_bounded_metadata(args, 'job-summaries')


def run_job_summary_changes(args):
    return _run_bounded_metadata(args, 'job-summary-changes')


def run_selected_economics(args):
    return _run_bounded_metadata(args, 'selected-economics')


if __name__ == "__main__":
    raise SystemExit(main())
