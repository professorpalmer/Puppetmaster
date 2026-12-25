"""Leases that the operating system holds: provider sessions and claimed tasks.

``codex exec resume`` continues a thread in place, so two workers resuming the
same thread interleave turns into one conversation. The per-job guard in
:func:`puppetmaster.worker_resume.claim_resumed_session` cannot see other jobs,
which may run in other processes with other state directories. This lease is
an OS file lock beside the provider's own session store: it is shared by every
job using that store and released by the kernel if the holder dies.

A worker holds the same kind of lock for each task that it runs. The time in
the task lease says only that the worker was silent. A paused worker is silent
too, so nobody may take its task before the kernel says that the worker is gone.
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Optional

_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")


def codex_thread_lock_path(session_id: str) -> Path:
    root = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    return root / "puppetmaster-thread-locks" / f"{session_id}.lock"


class SessionLease:
    """A held, non-blocking exclusive lock; call :meth:`release` when the run ends."""

    def __init__(self, fd: int) -> None:
        self._fd: Optional[int] = fd

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            _unlock(fd)
        finally:
            os.close(fd)


def acquire_codex_thread(session_id: str) -> Optional[SessionLease]:
    """Lease the codex thread, or None when another live worker holds it.

    Raises ``OSError`` only when the lock file cannot be created at all.
    """
    if not _SAFE_ID.match(session_id):
        raise OSError(f"unsafe codex thread id {session_id!r}")
    return _acquire(codex_thread_lock_path(session_id))


def _acquire(path: Path) -> Optional[SessionLease]:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if _try_lock(fd):
            return SessionLease(fd)
    except BaseException:
        os.close(fd)
        raise
    os.close(fd)
    return None


# A check takes the lock for an instant, so both sides try again before they
# believe a refusal.
_CHECK_RETRY_SECONDS = 0.01


def _claim_path(job_dir: Path, lease_id: Optional[str]) -> Optional[Path]:
    if not lease_id or not _SAFE_ID.match(lease_id):
        return None
    return job_dir / "held_claims" / f"{lease_id}.lock"


def hold_claim(job_dir: Path, lease_id: Optional[str]) -> Optional[SessionLease]:
    """Hold the claim ``lease_id`` until ``release`` or the end of this process.

    None when this file system has no locks. The time of the lease then decides
    alone, as it does for a worker that does not call this.
    """
    path = _claim_path(job_dir, lease_id)
    if path is None:
        return None
    try:
        for _ in range(100):
            lease = _acquire(path)
            if lease is not None:
                return lease
            time.sleep(_CHECK_RETRY_SECONDS)
    except OSError:
        pass
    return None


def claim_is_held(job_dir: Path, lease_id: Optional[str]) -> bool:
    """True while a live process holds the claim, also when it is paused."""
    path = _claim_path(job_dir, lease_id)
    if path is None:
        return False
    try:
        fd = os.open(str(path), os.O_RDWR)
    except OSError:
        return False
    try:
        for attempt in range(4):
            if attempt:
                time.sleep(_CHECK_RETRY_SECONDS)
            if _try_lock(fd):
                _unlock(fd)
                return False
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def forget_claim(job_dir: Path, lease_id: Optional[str]) -> None:
    """Remove the lock file of a claim that is over."""
    path = _claim_path(job_dir, lease_id)
    if path is not None:
        try:
            path.unlink()
        except OSError:
            pass


if os.name == "nt":  # pragma: no cover - exercised on Windows CI
    import msvcrt

    def _try_lock(fd: int) -> bool:
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import errno
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                return False
            raise

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)
