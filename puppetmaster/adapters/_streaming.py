from __future__ import annotations

import re

import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from puppetmaster.fs_permissions import mkdir_private, open_private, write_private_text
from puppetmaster.invocation import current_attempt
from puppetmaster.models import Task, new_id
from puppetmaster.redaction import redact_secrets
from puppetmaster.state import state_dir_from_env
from puppetmaster.worker_fence import stamp_worker_env

_STDOUT_HEAD_CHARS = 1000


_STDOUT_TAIL_CHARS = 8000
# What max_output_bytes counts. A blocked receipt names it, because callers
# read the cap as an answer-size limit and set it far too small.
OUTPUT_LIMIT_COUNTED_STREAM = "worker CLI stdout+stderr: JSON events, tool calls, and tool output"


def _coerce_text(value: object) -> str:
    """Normalize subprocess output to ``str``. ``TimeoutExpired.stdout`` may be
    bytes (or None) depending on how the child was captured, while a normal
    ``CompletedProcess`` yields str under ``text=True``."""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _redacted_tail(value: object, limit: int) -> str:
    """Redact secrets, then keep the last ``limit`` chars for an inline excerpt."""
    text = redact_secrets(_coerce_text(value)) or ""
    return text[-limit:]


def _resolve_sidecar_state_dir() -> Optional[Path]:
    """Locate the active Puppetmaster state directory for sidecar spooling.

    Returns ``None`` if no state dir is in scope (e.g. direct adapter unit
    tests). Falling back to the default state dir would write logs into a
    workspace-hashed path that may not own the job, so we only honor an
    explicit state dir: the one an inline run bound, or the
    ``PUPPETMASTER_STATE_DIR`` env var (which ``worker_runtime`` exports after
    resolving its --state-dir flag).
    """
    raw = state_dir_from_env()
    if not raw:
        return None
    try:
        return Path(raw)
    except (TypeError, ValueError):
        return None


def capture_subprocess_stdout(
    *,
    text: str,
    task: Task,
    sidecar_name: str,
    head_chars: int = _STDOUT_HEAD_CHARS,
    tail_chars: int = _STDOUT_TAIL_CHARS,
) -> dict[str, Any]:
    """Build the stdout-capture metadata dict for an adapter artifact payload.

    Returns a dict with explicit truncation markers and (when the content
    exceeds head+tail and a state dir is available) a sidecar log file that
    preserves the full subprocess output. The dict is meant to be merged
    into the artifact payload alongside the legacy ``stdout`` (tail) and
    ``stdout_excerpt`` (head) fields so older callers keep working.

    Keys returned:

    - ``stdout_total_chars`` (int): total length of ``text``.
    - ``stdout_truncated`` (bool): True when head+tail can't fit the full text.
    - ``stdout_head_excerpt`` (str): first N chars when truncated, else full text.
    - ``stdout_tail_excerpt`` (str): last N chars when truncated, else "".
    - ``stdout_sidecar_path`` (str | None): absolute path to the spooled
      sidecar file when truncated and the spool succeeded, else None.
    - ``stdout_sidecar_error`` (str, optional): only set when spooling was
      attempted but failed (filesystem error).

    The text is secret-redacted before any excerpt or sidecar is produced, so
    an agent transcript that echoes an API key never lands in persisted state.
    """
    text = redact_secrets(text) or ""
    total = len(text)
    truncated = total > (head_chars + tail_chars)
    result: dict[str, Any] = {
        "stdout_total_chars": total,
        "stdout_truncated": truncated,
        "stdout_head_excerpt": text[:head_chars] if truncated else text,
        "stdout_tail_excerpt": text[-tail_chars:] if truncated else "",
    }
    if not truncated:
        return result

    state_dir = _resolve_sidecar_state_dir()
    if state_dir is None:
        result["stdout_sidecar_path"] = None
        return result
    try:
        sidecar_dir = capture_dir(state_dir, task)
        mkdir_private(sidecar_dir)
        sidecar_path = sidecar_dir / f"{sidecar_name}.log"
        write_private_text(sidecar_path, text)
        result["stdout_sidecar_path"] = str(sidecar_path)
    except OSError as exc:
        result["stdout_sidecar_path"] = None
        result["stdout_sidecar_error"] = repr(exc)
    return result


def capture_dir(state_dir: Path, task: Task) -> Path:
    """Where a task's captures go: under the attempt they belong to.

    Two invocations of one run (a retry, a fresh fallback after an unavailable
    resume) must not overwrite each other's captures, including the final ones
    an adapter writes after its call returns.
    """
    base = state_dir / "jobs" / task.job_id / "tasks" / task.id
    attempt = current_attempt(task)
    if attempt is None:
        return base
    return base / "invocations" / attempt.rsplit(":", 1)[-1]


# Non-secret references a dispatch receipt may record: the homes and config
# roots that decide what the child loaded, and Puppetmaster's own identities.
_RECEIPT_ENV_KEYS = (
    "CODEX_HOME", "CLAUDE_CONFIG_DIR", "HERMES_HOME", "XDG_CONFIG_HOME", "HOME",
    "PUPPETMASTER_HOME", "PUPPETMASTER_STATE_DIR", "PUPPETMASTER_PROCESS_OWNER",
    "PUPPETMASTER_WORKER", "PUPPETMASTER_JOB_ID", "PUPPETMASTER_TASK_ID",
)


def _write_dispatch_receipt(directory: Optional[Path], *, task: Task, sidecar_name: str,
                            command: list[str], cwd: Optional[str], env: dict,
                            stdin_data: Optional[str], pid: int,
                            env_withheld: Optional[list] = None) -> Optional[str]:
    """Record what was actually launched, once, beside the attempt's captures.

    The receipt is claimed exclusively before anything else is written, so a
    repeated or racing call for the same attempt and sidecar changes nothing:
    neither the receipt nor the stdin copy it links is ever rewritten. It holds
    the final argv and stdin (both secret-redacted; stdin also by SHA-256 of
    the exact bytes), allowlisted home/config references, and the child's and
    this process's pid with kernel start identity (null when unknown). Best
    effort: a failure never blocks the run.
    """
    if directory is None:
        return None
    import hashlib
    import json

    from puppetmaster.models import now_iso
    from puppetmaster.proc_identity import process_identity

    receipt = directory / f"{sidecar_name}.dispatch.json"
    try:
        # Everything that can fail on the input is built before the claim, so a
        # failure leaves no empty receipt that blocks the attempt's next one.
        stdin_meta = None
        stdin_copy = None
        if stdin_data is not None:
            # surrogatepass: a lone surrogate (JSON-escaped task text) still hashes.
            stdin_meta = {"sha256": hashlib.sha256(stdin_data.encode("utf-8", "surrogatepass")).hexdigest(),
                          "chars": len(stdin_data), "redacted_copy": None}
            stdin_copy = redact_secrets(stdin_data) or ""
        body = {
            "attempt_id": current_attempt(task), "job_id": task.job_id, "task_id": task.id,
            "launched_at": now_iso(), "argv": [redact_secrets(str(arg)) or "" for arg in command],
            "cwd": str(cwd) if cwd is not None else None, "stdin": stdin_meta,
            "env": {key: env[key] for key in _RECEIPT_ENV_KEYS if env.get(key)},
            "env_withheld": list(env_withheld or []),
            "pid": pid, "process": process_identity(pid),
            "parent_pid": os.getpid(), "parent_process": process_identity(os.getpid()),
        }
    except Exception:
        return None
    try:
        fd = open_private(receipt, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    except OSError:
        return None
    try:
        with open(fd, "w", encoding="utf-8", errors="backslashreplace") as handle:
            if stdin_copy is not None:
                stdin_path = directory / f"{sidecar_name}.stdin.txt"
                try:
                    copy_fd = open_private(stdin_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
                except OSError:
                    pass  # A leftover copy is not this launch's; never overwrite it.
                else:
                    with open(copy_fd, "w", encoding="utf-8", errors="backslashreplace") as copy:
                        copy.write(stdin_copy)
                    stdin_meta["redacted_copy"] = str(stdin_path)
            handle.write(json.dumps(body, indent=2))
        return str(receipt)
    except Exception:
        try:
            receipt.unlink()
        except OSError:
            pass
        return None


@dataclass
class StreamedProcess:
    """Result of a streamed subprocess run (mirrors the subset of
    ``CompletedProcess`` the adapters use, plus liveness metadata)."""

    returncode: Optional[int]
    stdout: str
    stderr: str
    timed_out: bool = False
    live_log_path: Optional[str] = None
    elapsed_seconds: float = 0.0
    # Set when the process could not be spawned at all (missing executable,
    # bad cwd, ...). Callers treat a non-None value as a hard adapter failure
    # rather than an empty-but-successful run.
    spawn_error: Optional[str] = None
    output_limit_hit: bool = False
    # The invocation ledger row this process belongs to (see invocation.py).
    attempt_id: Optional[str] = None
    # What was actually launched (see _write_dispatch_receipt).
    dispatch_receipt: Optional[str] = None
    # This attempt's own token usage when the adapter can separate it from a
    # session-cumulative counter (see adapters/codex_rollout.py).
    attempt_usage: Optional[dict] = None
    # The process reported a session-to-date cost, not this attempt's (a
    # resumed Claude Code run's ``total_cost_usd``); its token counts are its own.
    session_cumulative_cost: bool = False
    # Secret-named variables kept out of the child's env (names only).
    env_withheld: list = field(default_factory=list)


_SESSION_KEY_RE = re.compile(r'"(?:session_id|sessionId|thread_id|threadId)"\s*:\s*"([^"\s]{6,200})"')


def single_observed_session_id(stdout: str) -> Optional[str]:
    """The one session or thread id a CLI stream named, else None.

    Two different ids mean the stream is ambiguous, so none is recorded.
    """
    seen = set(_SESSION_KEY_RE.findall(stdout or ""))
    return seen.pop() if len(seen) == 1 else None


def run_streamed_subprocess(
    *,
    command: list[str],
    env: Optional[dict],
    task: Task,
    sidecar_name: str,
    timeout_seconds: int,
    cwd: Optional[str] = None,
    heartbeat_seconds: float = 30.0,
    start_new_session: bool = False,
    stdin_data: Optional[str] = None,
    max_output_bytes: Optional[int] = None,
) -> StreamedProcess:
    """Run ``command`` while teeing its output to a live sidecar log.

    A long agent run (e.g. ``cursor --implement``) used to produce a 0-byte log
    for minutes and then flush everything at exit, making "working" and "hung"
    indistinguishable without external ``pgrep``/``find -mmin`` heuristics. This
    streams stdout/stderr line-by-line to ``<task>/<sidecar_name>_live.log`` as
    they arrive and writes a ``still working`` heartbeat every
    ``heartbeat_seconds`` of the run, so the log visibly grows. Returns separate
    stdout/stderr buffers so existing artifact payloads are unchanged.

    ``stdin_data`` feeds text to the child on stdin instead of closing it. Agent
    CLIs take their prompt either as an argv positional or on stdin, and on
    Windows argv is not an option for a large prompt: ``CreateProcess`` caps the
    whole command line at 32767 characters, so an enriched prompt fails the spawn
    outright with ``[WinError 206] The filename or extension is too long``. The
    payload is written from a daemon thread (never the caller's) so the
    ``process.wait(timeout=...)`` below keeps governing a child that does not
    drain stdin, and stdin is always closed afterwards to preserve the "an agent
    CLI must never block forever on terminal input" invariant.
    """
    import threading
    import time as _time

    state_dir = _resolve_sidecar_state_dir()
    live_handle = None
    live_path: Optional[Path] = None
    if state_dir is not None:
        try:
            sidecar_dir = capture_dir(state_dir, task)
            mkdir_private(sidecar_dir)
            live_path = sidecar_dir / f"{sidecar_name}_live.log"
            live_handle = open(
                open_private(live_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC),
                "w",
                encoding="utf-8",
                errors="replace",
                closefd=True,
            )
        except OSError:
            live_handle = None

    write_lock = threading.Lock()

    def _write_live(line: str) -> None:
        if live_handle is None:
            return
        try:
            redacted = redact_secrets(line) or line
            with write_lock:
                live_handle.write(redacted)
                live_handle.flush()
        except OSError:
            pass

    # Workers run console-less; any git the agent CLI spawns down the chain
    # must never launch an interactive pager or credential prompt. On Windows
    # a console-less grandchild git + less allocates a visible terminal window
    # per invocation ("Press RETURN to continue" flood).
    from puppetmaster.worker_env import shell_secret_names, worker_env, write_claude_shell_file

    # The agent runs model-written commands: a secret its CLI does not sign in
    # with stays out of its env (see worker_env).
    source_env = env if env is not None else os.environ
    env, env_withheld = worker_env(source_env, task.adapter)
    shell_names = shell_secret_names(source_env) if task.adapter == "claude-code" else []
    if shell_names and live_path is not None:
        write_claude_shell_file(env, shell_names, live_path.parent / f"{sidecar_name}.shell_env.sh")
    env.setdefault("PAGER", "cat")
    env["GIT_PAGER"] = "cat"
    process_owner = new_id("process")
    env["PUPPETMASTER_PROCESS_OWNER"] = process_owner
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    stamp_worker_env(
        env,
        job_id=task.job_id,
        task_id=task.id,
        role=task.role,
    )

    popen_kwargs: dict[str, Any] = {}
    if start_new_session:
        # Hermes tears down its own process group on exit and has been observed
        # signal-killing a parent shell loop. Launching in a fresh session keeps
        # that teardown confined to the child and away from Puppetmaster.
        popen_kwargs["start_new_session"] = True

    from puppetmaster.invocation import check_external_dispatch
    try:
        check_external_dispatch()
    except Exception:
        if live_handle is not None:
            live_handle.close()
        raise

    from puppetmaster.owned_command import CommandRecord
    record = CommandRecord()
    try:
        from puppetmaster.win_process import popen_owned
        process = popen_owned(
            command,
            cwd=cwd,
            env=env,
            # Close stdin: an agent CLI launched in a non-interactive worker must
            # never block forever waiting on terminal input (a silent "stall").
            # Callers that previously passed input="" rely on this EOF behavior.
            # When stdin_data is supplied the pipe is opened instead, written by
            # the daemon writer below, and then closed — same EOF guarantee.
            stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            # Never decode Cursor/agent SDK output with the Windows ANSI code
            # page (cp1252). UTF-8 with replace keeps reader threads alive when
            # a line contains bytes that are not valid in the locale encoding.
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            **popen_kwargs,
        )
        record.write(process)
    except OSError as exc:
        # Popen failed before any reader thread started (missing executable,
        # bad cwd, ...). Close the live-log handle we already opened so it can't
        # leak, and surface a structured failure instead of letting the OSError
        # escape the adapter.
        message = redact_secrets(f"{type(exc).__name__}: {exc}") or "spawn_error"
        if getattr(exc, "winerror", None) == 206:
            # WinError 206 reads like a bad path ("filename or extension is too
            # long") but is really the 32767-char CreateProcess command-line cap.
            # Name the real cause so this is not misdiagnosed as a missing CLI.
            message = (
                f"{message} (command line is "
                f"{len(subprocess.list2cmdline(command))} characters; Windows "
                "CreateProcess caps it at 32767 - send large input via "
                "stdin_data instead of argv)"
            )
        if live_handle is not None:
            try:
                live_handle.write(f"[puppetmaster] spawn failed: {message}\n")
            except Exception:
                pass
            try:
                live_handle.close()
            except Exception:
                pass
        return StreamedProcess(
            returncode=None,
            stdout="",
            stderr=message,
            timed_out=False,
            live_log_path=str(live_path) if live_path is not None else None,
            attempt_id=current_attempt(task),
            spawn_error=message,
            env_withheld=env_withheld,
        )

    dispatch_receipt = _write_dispatch_receipt(
        live_path.parent if live_path is not None else None, task=task,
        sidecar_name=sidecar_name, command=command, cwd=cwd, env=env,
        stdin_data=stdin_data, pid=process.pid, env_withheld=env_withheld)

    from puppetmaster.win_process import cleanup_owned_process

    def cleanup():
        return cleanup_owned_process(process, process_owner, _time.monotonic() + 3)

    stdout_lines: list[str] = []
    stderr_lines: list[str] = []
    output_limit_hit = threading.Event()
    output_bytes = {"value": 0}
    output_lock = threading.Lock()

    def _reader(stream, buffer: list[str], tag: str) -> None:
        try:
            for line in iter(stream.readline, ""):
                with output_lock:
                    output_bytes["value"] += len(line.encode("utf-8", errors="replace"))
                    over_limit = bool(max_output_bytes and output_bytes["value"] > max_output_bytes)
                if over_limit:
                    output_limit_hit.set()
                    cleanup()
                    break
                buffer.append(line)
                _write_live(line if line.endswith("\n") else line + "\n")
        finally:
            try:
                stream.close()
            except Exception:
                pass

    threads = [
        threading.Thread(target=_reader, args=(process.stdout, stdout_lines, "out"), daemon=True),
        threading.Thread(target=_reader, args=(process.stderr, stderr_lines, "err"), daemon=True),
    ]
    for thread in threads:
        thread.start()

    if stdin_data is not None and getattr(process, "stdin", None) is not None:
        # Daemon, and started only after the readers are draining: a large
        # payload can exceed the pipe buffer, so writing from this function
        # would block before process.wait() below could time the child out.
        def _writer() -> None:
            try:
                process.stdin.write(stdin_data)
            except (BrokenPipeError, OSError, ValueError):
                # Child exited or closed stdin early; its returncode and stderr
                # are the real signal, so never let this thread raise.
                pass
            finally:
                try:
                    process.stdin.close()  # EOF, so the child never waits on us
                except Exception:
                    pass

        threading.Thread(target=_writer, daemon=True).start()

    stop_heartbeat = threading.Event()
    started = _time.monotonic()

    def _heartbeat() -> None:
        while not stop_heartbeat.wait(heartbeat_seconds):
            elapsed = int(_time.monotonic() - started)
            _write_live(
                f"[puppetmaster] still working: {elapsed}s elapsed, "
                f"{len(stdout_lines)} stdout / {len(stderr_lines)} stderr lines so far\n"
            )

    heartbeat_thread = threading.Thread(target=_heartbeat, daemon=True)
    heartbeat_thread.start()

    from puppetmaster.cancellation import check_cancellation, JobCancelled
    timed_out = False
    cancelled: Optional[JobCancelled] = None
    try:
        deadline = _time.monotonic() + timeout_seconds
        while True:
            check_cancellation()
            remaining = deadline - _time.monotonic()
            if remaining <= 0:
                # After a pause of this process, the child can have ended since the wait.
                if process.poll() is not None:
                    break
                raise subprocess.TimeoutExpired(command, timeout_seconds)
            try:
                process.wait(timeout=min(remaining, 0.25))
                break
            except subprocess.TimeoutExpired:
                continue
    except JobCancelled as exc:
        cleanup()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        cancelled = exc
    except subprocess.TimeoutExpired:
        timed_out = True
        # Kill the whole process group when we launched a new session, so
        # grandchildren (e.g. Hermes' own spawned tree) don't survive the
        # timeout as orphans; otherwise kill just the direct child.
        cleanup()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    finally:
        if output_limit_hit.is_set():
            timed_out = True
        stop_heartbeat.set()
        from puppetmaster.win_process import close_owned_process
        close_owned_process(process)
        record.remove()
        for thread in threads:
            thread.join(timeout=2)
        elapsed = _time.monotonic() - started
        if live_handle is not None:
            _write_live(
                f"[puppetmaster] process exited rc={process.returncode} "
                f"timed_out={timed_out} after {int(elapsed)}s\n"
            )
            try:
                live_handle.close()
            except Exception:
                pass

    if cancelled is not None:
        # A stop is not a completed turn, but the attempt it cut keeps its
        # linkage: the stop receipt names the same dispatch and capture.
        cancelled.partial = {
            "attempt_id": current_attempt(task),
            "dispatch_receipt": dispatch_receipt,
            "live_log_path": str(live_path) if live_path is not None else None,
            "elapsed_seconds": round(_time.monotonic() - started, 3),
            "returncode": process.returncode,
            "session_id": single_observed_session_id("".join(stdout_lines)),
            "stderr_tail": _redacted_tail("".join(stderr_lines), _STDOUT_TAIL_CHARS),
        }
        raise cancelled

    return StreamedProcess(
        returncode=process.returncode,
        stdout="".join(stdout_lines),
        stderr=(
            "".join(stderr_lines)
            + ("\n[puppetmaster] blocked: max_output_bytes exceeded" if output_limit_hit.is_set() else "")
        ),
        timed_out=timed_out,
        live_log_path=str(live_path) if live_path is not None else None,
        attempt_id=current_attempt(task),
        dispatch_receipt=dispatch_receipt,
        elapsed_seconds=_time.monotonic() - started,
        output_limit_hit=output_limit_hit.is_set(),
        env_withheld=env_withheld,
    )

