"""Scoped durable cooperative cancellation, with legacy standalone flags.

Execution-scoped workers consult their owning store and immutable lease binding.
Unscoped string flags remain only for callers running adapters outside a store.
A cooperative stop never proves that a remote provider or domain effect stopped.
"""
from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar

_context = ContextVar("cancellation_scope", default=None)


@contextmanager
def cancellation_scope(store, task):
    from puppetmaster.store_contracts import task_binding
    # Execution is a supervisor operation. Use its normal store session, which
    # can read committed WAL while another worker holds a write reservation.
    ref = store.session_job_ref(task.job_id)
    binding = task_binding(task)
    key = (ref, binding)
    with _lock:
        _active[key] = _active.get(key, 0) + 1
    token = _context.set((store, ref, binding))
    stopped = False
    try:
        yield
    except JobCancelled:
        stopped = True
        raise
    finally:
        try:
            _observe_stop(store, ref, binding)
        except sqlite3.OperationalError:
            # A store that stays busy must not turn a Stop into another error:
            # the worker writes its stop receipt for a ``JobCancelled`` only.
            if not stopped:
                raise
        finally:
            _context.reset(token)
            with _lock:
                _active[key] -= 1
                if not _active[key]:
                    del _active[key]
                    _scoped_cancelled.discard(key)


def _observe_stop(store, ref, binding) -> None:
    """Record that the local work of a stopped task ended; a busy store gets three tries."""
    for left in (2, 1, 0):
        try:
            if store.cancellation_pending(ref, binding):
                store.observe_cancellation(ref, binding, cleanup="unknown")
            return
        except sqlite3.OperationalError:
            if not left:
                raise
            time.sleep(0.2)


_lock = threading.Lock()
_cancelled: set = set()
_active: dict = {}
_scoped_cancelled: set = set()


class JobCancelled(Exception):
    """Raised inside a worker's stream to abort the in-flight provider call."""

    def __init__(self, job_id: str) -> None:
        super().__init__(f"job {job_id} cancelled")
        self.job_id = job_id
        # What the stopped attempt left: attempt id, dispatch receipt, live
        # log, elapsed seconds and the single observed session id. The stream
        # layer fills it so the stop receipt keeps the attempt's linkage.
        self.partial: dict = {}
        # Results that the worker had before the stop. The runtime saves them.
        self.artifacts: list = []


def request_cancel(job_id: str) -> None:
    jid = (job_id or "").strip()
    if not jid:
        return
    with _lock:
        scoped = _context.get()
        if scoped is not None and scoped[1].job_id == jid:
            _scoped_cancelled.update(key for key in _active if key[0] == scoped[1])
        else:
            matches = [key for key in _active if key[0].job_id == jid]
            # An unqualified legacy ID cannot select between different stores.
            if len({key[0].state_id for key in matches}) == 1:
                _scoped_cancelled.update(matches)
            elif not matches:
                _cancelled.add(jid)


def is_cancelled(job_id: str) -> bool:
    scoped = _context.get()
    if scoped is not None:
        store, ref, binding = scoped
        with _lock:
            legacy = (ref, binding) in _scoped_cancelled
        return job_id == ref.job_id and (legacy or store.cancellation_pending(ref, binding))
    jid = (job_id or "").strip()
    if not jid:
        return False
    with _lock:
        return jid in _cancelled


def clear_cancel(job_id: str) -> None:
    with _lock:
        jid = (job_id or "").strip()
        _cancelled.discard(jid)
        _scoped_cancelled.difference_update([key for key in _scoped_cancelled if key[0].job_id == jid])


def current_scope():
    """``(store, job ref, task binding)`` of the task that this context runs, else None."""
    return _context.get()


def note_stops(waiting) -> list:
    """The ``(job ref, binding)`` keys of ``waiting`` that a Stop asks to end.

    ``waiting`` is a list of ``(store, job ref, binding)``. One read for each
    job, for all its workers in this process. A key that this returns counts
    as cancelled from now on, with no more read of the store.
    """
    jobs: dict = {}
    for store, ref, binding in waiting:
        jobs.setdefault((id(store.root), ref), (store, []))[1].append(binding)
    stopped = []
    for (_root, ref), (store, bindings) in jobs.items():
        try:
            asked = store.cancellations_pending(ref, bindings)
        except Exception:
            asked = set()  # A busy store: the next look asks again.
        with _lock:
            for binding in bindings:
                key = (ref, binding)
                if binding in asked and key in _active:
                    _scoped_cancelled.add(key)
                if key in _scoped_cancelled:
                    stopped.append(key)
    return stopped


def check_seen() -> None:
    """``check_cancellation`` for a Stop that this process already saw; it reads no store."""
    scoped = _context.get()
    if scoped is not None:
        with _lock:
            seen = (scoped[1], scoped[2]) in _scoped_cancelled
        if seen:
            raise JobCancelled(scoped[1].job_id)


def scoped_job_dir():
    """The folder of the job whose task this context runs; None outside a worker."""
    scoped = _context.get()
    return scoped[0].job_dir(scoped[1].job_id) if scoped is not None else None


def check_cancellation():
    scoped = _context.get()
    if scoped is not None and is_cancelled(scoped[1].job_id):
        raise JobCancelled(scoped[1].job_id)


def sleep_or_cancel(seconds: float) -> None:
    """Sleep, and end with ``JobCancelled`` within a second of a cancel request."""
    left = float(seconds)
    while left > 0:
        check_cancellation()
        step = min(1.0, left)
        time.sleep(step)
        left -= step
    check_cancellation()
