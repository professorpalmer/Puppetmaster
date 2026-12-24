"""Commands that a worker runs, with a record that outlives the worker.

A worker enforces the timeout of its command. When the worker itself is killed,
the command gets a new parent, and on macOS the environment of a system program
is hidden, so nothing connects the two any more. The record in the job folder
does: it names the command and the worker, each with its start identity.
Windows needs no record: the job object of the worker ends its commands.
"""
from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping, Optional, Union

from puppetmaster.proc_identity import own_identity, process_identity
from puppetmaster.state import state_dir_from_env

_FOLDER = "running_commands"


@contextmanager
def on_record(process: Any, job_id: str, *, leads_group: bool) -> Iterator[None]:
    """Keep a record of ``process`` until the block ends."""
    path = _write_record(process, job_id, leads_group)
    try:
        yield
    finally:
        if path is not None:
            try:
                path.unlink()
            except OSError:
                pass


def _write_record(process: Any, job_id: str, leads_group: bool) -> Optional[Path]:
    root = state_dir_from_env()
    if os.name == "nt" or not root or not job_id or not isinstance(process.pid, int):
        return None
    job_dir = Path(root) / "jobs" / job_id
    if not job_dir.is_dir():
        return None
    path = job_dir / _FOLDER / f"{process.pid}.json"
    try:
        path.parent.mkdir(mode=0o700, exist_ok=True)
        path.write_text(json.dumps({
            "pid": process.pid, "identity": process_identity(process.pid), "leads_group": leads_group,
            "worker_pid": os.getpid(), "worker_identity": own_identity(), "host": socket.gethostname(),
        }), encoding="utf-8")
    except OSError:
        return None
    return path


def stop_orphans(job_dir: Path, *, ended_worker: Optional[int] = None) -> int:
    """Stop each recorded command whose worker is gone; the number of them.

    ``ended_worker`` is the pid of a worker that just ended. Only for that one
    can the rest of a process group be stopped after its leader ended: later,
    the group number can belong to another program.
    """
    folder = job_dir / _FOLDER
    if os.name == "nt" or not folder.is_dir():
        return 0
    stopped = 0
    for path in folder.glob("*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            pid, worker = int(record["pid"]), int(record["worker_pid"])
            identity, worker_identity = record["identity"], record["worker_identity"]
        except (OSError, ValueError, KeyError, TypeError):
            continue  # A record that its worker writes at this moment, or removed.
        if record.get("host") != socket.gethostname() or pid <= 1:
            continue
        if worker != ended_worker and (not worker_identity or process_identity(worker) == worker_identity):
            continue
        current = process_identity(pid)
        if current is not None and current == identity:
            stop_tree(pid, group=bool(record.get("leads_group")))
            stopped += 1
        elif current is None and record.get("leads_group") and worker == ended_worker:
            stopped += _kill(os.killpg, pid)
        try:
            path.unlink()
        except OSError:
            pass
    return stopped


def _kill(kill: Any, pid: int) -> bool:
    try:
        kill(pid, signal.SIGKILL)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def descendants(pid: int) -> list[int]:
    """The live processes below ``pid`` in the process tree, from one ``ps`` call."""
    if pid <= 1:
        return []  # Each process of the machine is below 0 and 1.
    try:
        listing = subprocess.run(
            ["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, timeout=5, check=False
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    children: dict[int, list[int]] = {}
    for line in listing.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            children.setdefault(int(parts[1]), []).append(int(parts[0]))
    found: list[int] = []
    stack = [pid]
    while stack:
        for child in children.get(stack.pop(), []):
            found.append(child)
            stack.append(child)
    return found


def stop_tree(pid: int, *, group: bool) -> None:
    """Kill ``pid`` and all below it. Its children can lead sessions of their own."""
    # Read the tree before the kill: after it, the children have a new parent.
    below = descendants(pid)
    if group:
        _kill(os.killpg, pid)
    for target in (pid, *below):
        _kill(os.kill, target)


def run_owned_command(
    command: Union[str, list[str]], *, cwd: Optional[str], env: Mapping[str, str], owner: str,
    timeout: float, job_id: str = "", shell: bool = False,
) -> "tuple[Optional[int], str, str, Optional[str]]":
    """Run ``command`` as an owned process tree: ``(returncode, stdout, stderr, interrupted)``.

    ``interrupted`` is ``"timeout"`` or ``"cancelled"``, and then the whole tree
    is killed. Output goes to files, not pipes, so a grandchild that keeps a
    pipe open cannot block the read (the Windows ``communicate()`` hang).
    """
    from puppetmaster.cancellation import JobCancelled, check_cancellation
    from puppetmaster.win_process import cleanup_owned_process, close_owned_process, popen_owned

    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        process = popen_owned(
            command, shell=shell, cwd=cwd, env={**env, "PUPPETMASTER_PROCESS_OWNER": owner},
            stdin=subprocess.DEVNULL, stdout=out, stderr=err, start_new_session=os.name != "nt",
        )
        deadline = time.monotonic() + timeout
        interrupted: Optional[str] = None
        try:
            with on_record(process, job_id, leads_group=True):
                while True:
                    try:
                        process.wait(timeout=0.25)
                        break
                    except subprocess.TimeoutExpired:
                        pass
                    if time.monotonic() >= deadline:
                        interrupted = "timeout"
                        break
                    try:
                        check_cancellation()
                    except JobCancelled:
                        interrupted = "cancelled"
                        break
        finally:
            if interrupted is not None or process.poll() is None:
                cleanup_owned_process(process, owner, time.monotonic() + 5)
            close_owned_process(process)
        out.seek(0)
        err.seek(0)
        stdout = out.read().decode("utf-8", errors="replace")
        stderr = err.read().decode("utf-8", errors="replace")
    return process.returncode, stdout, stderr, interrupted
