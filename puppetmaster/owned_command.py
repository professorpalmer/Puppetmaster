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
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import weakref
from pathlib import Path
from typing import Any, Mapping, Optional, Union

from puppetmaster.cancellation import scoped_job_dir
from puppetmaster.proc_identity import own_identity, process_identity

_FOLDER = "running_commands"


# "$1" is the read end of a pipe that only the owner can write to, so the read
# ends when the owner is gone. $$ leads the group and the reader is in it, so
# this group id can be of no other process at that moment. The script has no
# variables: a name that the environment has too would change it for the command.
_TIED = """
if ( : <"/dev/fd/$1" ) 2>/dev/null; then
  ( read -r _; [ "$$" -gt 1 ] && kill -9 -$$ ) <"/dev/fd/$1" >/dev/null 2>&1 &
  shift
  # A shell writes a line on its own stderr when a signal ends the command. Only
  # the command gets the real stderr. The reader above has its own copy of the
  # pipe, so 3 can be the number of the pipe. With no stderr, 3>&2 would fail.
  ( : >&2 ) || exec 2>/dev/null
  exec 3>&2 2>/dev/null
  ( exec 2>&3 3>&-; exec "$@" )
  set -- $?
  kill -9 $!; wait $!
  # 129 to 143 is the end by signal 1 to 15: end the same way, as without the tie.
  [ $1 -gt 128 ] && [ $1 -le 143 ] && kill -$(($1 - 128)) $$
  exit $1
fi
shift
exec "$@"
"""


def start_tied(command: list, **kwargs: Any) -> "subprocess.Popen":
    """Start a command that ends when this process ends, also when it is killed.

    The command and what it starts get their own process group. Windows has no
    such tie here: there the job object of the worker ends its commands.
    """
    if os.name == "nt":
        return subprocess.Popen(command, **kwargs)
    program = str(command[0])
    if os.sep in program:
        program = os.path.join(kwargs.get("cwd") or "", program)
    if shutil.which(program, path=(kwargs.get("env") or os.environ).get("PATH")) is None:
        raise FileNotFoundError(2, "No such file or directory", program)
    kwargs["start_new_session"] = True
    read_end, write_end = os.pipe()
    try:
        process = subprocess.Popen(
            ["/bin/sh", "-c", _TIED, "sh", str(read_end), *command], pass_fds=(read_end,), **kwargs
        )
    except BaseException:
        os.close(write_end)
        raise
    finally:
        os.close(read_end)
    weakref.finalize(process, os.close, write_end)
    return process


class CommandRecord:
    """The record of one command, in the folder of the current job.

    Make it before the start of the command and ``write`` directly after it. A
    worker that is killed between the two leaves a command that nobody knows,
    so all the slow work is done first.
    """

    def __init__(self) -> None:
        self._path: Optional[Path] = None
        self._folder: Optional[Path] = None
        job_dir = scoped_job_dir()
        if os.name == "nt" or job_dir is None:
            return
        self._worker = {"worker_pid": os.getpid(), "worker_identity": own_identity(), "machine": machine()}
        try:
            (job_dir / _FOLDER).mkdir(mode=0o700, exist_ok=True)
        except OSError:
            return
        self._folder = job_dir / _FOLDER

    def write(self, process: Any) -> None:
        if self._folder is None or not isinstance(process.pid, int):
            return
        record = {"pid": process.pid, "identity": process_identity(process.pid), **self._worker}
        self._path = self._folder / f"{process.pid}.json"
        try:
            self._path.write_text(json.dumps(record), encoding="utf-8")
        except OSError:
            pass

    def remove(self) -> None:
        if self._path is not None:
            try:
                self._path.unlink()
            except OSError:
                pass


def machine() -> str:
    """This boot of this machine. A pid and its start identity mean nothing outside it."""
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        boot = ""  # macOS: the start identity is a wall clock time, so it differs after a boot.
    return f"{socket.gethostname()} {boot}"


def stop_orphans(job_dir: Path) -> int:
    """Stop each recorded command whose worker is gone; the number of them.

    Both start identities must be known. A process that cannot be told apart
    from another one is left alone.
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
            if record["machine"] != machine() or not worker_identity:
                continue
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            continue  # A record that its worker writes at this moment, or removed.
        if process_identity(worker) == worker_identity:
            continue
        if identity and process_identity(pid) == identity:
            if not stop_tree(pid, identity):
                continue
            stopped += 1
        try:
            path.unlink()
        except OSError:
            pass
    return stopped


def guarded_kill(kill: Any, pid: int) -> bool:
    """Send SIGKILL with ``os.kill`` or ``os.killpg``; False when nothing got it.

    To these two calls, 0, 1 and a negative number name the own process group,
    the first process or each process of the user. They are refused, and so is
    this process.
    """
    if pid <= 1 or pid == os.getpid() or (kill is os.killpg and pid == os.getpgrp()):
        return False
    try:
        kill(pid, signal.SIGKILL)
        return True
    except (ProcessLookupError, PermissionError, OverflowError):
        return False


def holds_this_process(pid: int, below: Mapping[int, Optional[str]]) -> bool:
    """True when the tree of ``pid`` contains this process, so no part of it can be stopped."""
    # The parent is named too: ``below`` is empty when the process list cannot be read.
    return pid <= 1 or pid in (os.getpid(), os.getppid()) or os.getpid() in below


def _parents() -> list[tuple[int, int]]:
    """Each process of the machine with its parent."""
    if sys.platform.startswith("linux"):
        from puppetmaster.win_process import proc_files

        # The parent is the second field after the name, which can contain ")".
        return [(pid, int(text.rsplit(b")", 1)[1].split()[1])) for pid, text in proc_files("stat", 5) if text]
    listing = subprocess.run(
        ["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, timeout=5, check=False
    ).stdout
    rows = (line.split() for line in listing.splitlines())
    return [(int(row[0]), int(row[1])) for row in rows if len(row) == 2 and row[0].isdigit() and row[1].isdigit()]


def descendants(pid: int) -> dict[int, Optional[str]]:
    """The live processes below ``pid`` in the process tree, each with its start identity.

    None is an identity that cannot be read. Such a process is never killed, but
    the caller must see it: it can be this process.
    """
    if pid <= 1:
        return {}  # Each process of the machine is below 0 and 1.
    try:
        parents = _parents()
    except (OSError, subprocess.SubprocessError):
        return {}
    children: dict[int, list[int]] = {}
    for child, parent in parents:
        children.setdefault(parent, []).append(child)
    seen = {pid}
    stack = [pid]
    while stack:
        for child in children.get(stack.pop(), []):
            if child not in seen:
                seen.add(child)
                stack.append(child)
    return {child: process_identity(child) for child in seen - {pid}}


def kill_each(processes: Mapping[int, Optional[str]]) -> None:
    """Kill the processes that still have the start identity they were found with."""
    for pid, identity in processes.items():
        if identity and process_identity(pid) == identity:
            guarded_kill(os.kill, pid)


def stop_tree(pid: int, identity: str) -> bool:
    """Kill the process that ``identity`` names and all below it; False when it did not.

    A tree that contains this process is left alone.
    """
    # Read the tree before the kill: after it, the children have a new parent.
    # They can lead sessions of their own, so the group kill does not reach them.
    below = descendants(pid)
    if holds_this_process(pid, below):
        return False
    try:
        leads_group = os.getpgid(pid) == pid
    except OSError:
        leads_group = False
    if process_identity(pid) != identity:
        return False
    killed = guarded_kill(os.killpg if leads_group else os.kill, pid)
    kill_each(below)
    return killed


def run_owned_command(
    command: Union[str, list[str]], *, cwd: Optional[str], env: Mapping[str, str], owner: str,
    timeout: float, shell: bool = False,
) -> "tuple[Optional[int], str, str, Optional[str]]":
    """Run ``command`` as an owned process tree: ``(returncode, stdout, stderr, interrupted)``.

    ``interrupted`` is ``"timeout"`` or ``"cancelled"``, and then the whole tree
    is killed. Output goes to files, not pipes, so a grandchild that keeps a
    pipe open cannot block the read (the Windows ``communicate()`` hang).
    """
    from puppetmaster.cancellation import JobCancelled, check_cancellation
    from puppetmaster.win_process import cleanup_owned_process, close_owned_process, popen_owned

    record = CommandRecord()
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        process = popen_owned(
            command, shell=shell, cwd=cwd, env={**env, "PUPPETMASTER_PROCESS_OWNER": owner},
            stdin=subprocess.DEVNULL, stdout=out, stderr=err, start_new_session=os.name != "nt",
        )
        record.write(process)
        deadline = time.monotonic() + timeout
        interrupted: Optional[str] = None
        try:
            while True:
                try:
                    process.wait(timeout=0.25)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if time.monotonic() >= deadline:
                    # After a pause of this process, the command can have ended since the wait.
                    if process.poll() is None:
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
            record.remove()
        out.seek(0)
        err.seek(0)
        stdout = out.read().decode("utf-8", errors="replace")
        stderr = err.read().decode("utf-8", errors="replace")
    return process.returncode, stdout, stderr, interrupted
