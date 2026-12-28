"""All processes that a command started, on macOS.

A child that leads its own session leaves the process group of the command, and
when its parent ends it gets a new parent. On Linux the owner mark in its
environment still names it. macOS hides the environment of its own programs,
such as ``/bin/sleep`` and ``/bin/sh``, so a second link is necessary there.

The kernel gives each process a number that it never uses again, and it keeps
the number of the process that started it, also after that parent ended. So a
process belongs to the command when its chain of such numbers leads to the
command. A parent that ended is no longer listed, so a thread notes the
processes of the command while they live: the kernel wakes it at each fork.
A process that starts another one and ends before the thread can look (much
less than a millisecond, usually) stays unknown, and then so does its child.
"""
from __future__ import annotations

import os
import select
import sys
import threading
import time
from typing import Any, Optional

# From <sys/proc_info.h>: the flavor and the size of its answer.
_UNIQUE_IDS = 17
_ANSWER_BYTES = 56
# A look without a wake, for a fork that the watch missed.
_LOOK_SECONDS = 0.5
_LIB: Any = None


def _lib() -> Any:
    global _LIB
    if _LIB is None:
        import ctypes

        lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
        for name in ("proc_listchildpids", "proc_listallpids"):
            getattr(lib, name).argtypes = (
                [ctypes.c_int, ctypes.c_void_p, ctypes.c_int] if name == "proc_listchildpids"
                else [ctypes.c_void_p, ctypes.c_int])
        _LIB = lib
    return _LIB


def unique_ids(pid: int) -> Optional[tuple[int, int]]:
    """The number of this process and that of the process that started it; None when it ended."""
    import ctypes

    answer = (ctypes.c_uint64 * (_ANSWER_BYTES // 8))()
    if _lib().proc_pidinfo(pid, _UNIQUE_IDS, 0, answer, _ANSWER_BYTES) != _ANSWER_BYTES:
        return None
    return answer[2], answer[3]


def _pids(call: Any) -> list[int]:
    """The answer of a list call, with a buffer that is larger than the answer."""
    import ctypes

    size = 4096
    while True:
        pids = (ctypes.c_int * size)()
        count = call(pids, ctypes.sizeof(pids))
        if count < size:
            return [pid for pid in pids[: max(0, count)] if pid > 1]
        size *= 2


class DarwinTree:
    """The processes below one command. Make it directly after the start."""

    def __init__(self, pid: int) -> None:
        root = unique_ids(pid)
        if root is None:
            raise ProcessLookupError(pid)
        self._guard = threading.Lock()
        self._known = {root[0]}
        self._live = {pid}
        self._closed = threading.Event()
        self._events = select.kqueue()
        self._watch(pid)
        threading.Thread(target=self._run, name=f"process-tree-{pid}", daemon=True).start()

    def close(self) -> None:
        """End the watch; the thread closes its own files."""
        self._closed.set()

    def _watch(self, pid: int) -> None:
        try:
            self._events.control([select.kevent(
                pid, select.KQ_FILTER_PROC, select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                select.KQ_NOTE_FORK | select.KQ_NOTE_EXIT)], 0)
        except OSError:
            pass  # It ended. The looks without a wake cover a watch that failed.

    def _run(self) -> None:
        try:
            self._look(list(self._live))
            while self._live and not self._closed.is_set():
                events = self._events.control(None, 64, _LOOK_SECONDS)
                self._look([event.ident for event in events] or list(self._live))
                for event in events:
                    if event.fflags & select.KQ_NOTE_EXIT:
                        self._live.discard(event.ident)
        except OSError:
            pass
        finally:
            self._events.close()

    def _look(self, parents: list[int]) -> None:
        """Note the children of *parents*, and their children."""
        stack = list(parents)
        while stack:
            parent = stack.pop()
            for pid in _pids(lambda buffer, size: _lib().proc_listchildpids(parent, buffer, size)):
                ids = unique_ids(pid)
                if ids is None or pid in self._live:
                    continue
                with self._guard:
                    if ids[1] not in self._known:
                        continue  # The parent ended and its pid is that of another process now.
                    self._known.add(ids[0])
                self._live.add(pid)
                self._watch(pid)
                stack.append(pid)

    def members(self) -> dict[int, int]:
        """Each live process of the command with its unique number."""
        found = {pid: ids for pid in _pids(_lib().proc_listallpids) if (ids := unique_ids(pid)) is not None}
        with self._guard:
            size = -1
            while size != len(self._known):
                size = len(self._known)
                self._known.update(own for own, parent in found.values() if parent in self._known)
            return {pid: own for pid, (own, _parent) in found.items() if own in self._known}

    def kill(self, deadline: float) -> None:
        """Kill each live process of the command, and those that start in the meantime."""
        from puppetmaster.owned_command import guarded_kill

        while time.monotonic() < deadline:
            members = self.members()
            if os.getpid() in members:
                return
            # A killed process stays in the list for a moment, and a zombie until its parent looks.
            hit = [guarded_kill(os.kill, pid) for pid, own in members.items() if (unique_ids(pid) or (None,))[0] == own]
            if not any(hit):
                return
            time.sleep(0.01)


def watch_tree(pid: int) -> Optional[DarwinTree]:
    """The tree of a command that just started; None on another system, or when it cannot be read."""
    if sys.platform != "darwin":
        return None
    try:
        return DarwinTree(pid)
    except (OSError, AttributeError):
        return None
