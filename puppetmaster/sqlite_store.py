from __future__ import annotations

import json
import os
import re
import random
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional, Union

from puppetmaster.budget import BudgetPolicy
from puppetmaster.models import (
    AgentRun,
    Artifact,
    GraphEdge,
    GraphEdgeType,
    GraphNodeKind,
    Job,
    JobStatus,
    MemoryRecord,
    Task,
    TaskStatus,
    artifact_from_dict,
    assert_legal_task_transition,
    graph_edge_from_dict,
    task_is_terminal,
    is_cost_final_job_status,
    job_from_dict,
    make_graph_edge,
    now_iso,
    task_from_dict,
    to_jsonable,
)
from puppetmaster.attempts import (
    ExecutionAttempt, UsageObservation, LedgerConflictError, canonical_record,
)
from puppetmaster.cost import maybe_stamp_terminal_cost_receipt
from puppetmaster.fs_permissions import chmod_private_file, mkdir_private
from puppetmaster.owned_command import stop_orphans
from puppetmaster.session_lease import forget_claim
from puppetmaster.store import (
    ActiveTaskLeaseError,
    ResetSubgraphResult,
    SwarmStore,
    _MEMORY_CAP,
    _coerce_confidence,
    _memory_created_at_sort_key,
    _memory_is_older_than_days,
    _memory_query_terms,
    _memory_retrieval_score,
    _memory_within_max_age,
    _normalize_memory_statement,
    LaunchConflictError,
)

_SQLITE_IN_CHUNK = 900

# Per-connection durability policy. journal_mode persists on the DB file once
# set; busy_timeout / foreign_keys / synchronous are connection-local and must
# be reapplied on every fresh connect().
_SQLITE_BUSY_TIMEOUT_MS = 5000
_SQLITE_SYNCHRONOUS = "NORMAL"

# Safety net after busy_timeout expires or a first-open lock races. Not a
# substitute for supervisor-only schema ensure. Short backoff so a locked
# connect() does not multiply the 5s client timeout into a long stall.
_SQLITE_LOCK_RETRY_ATTEMPTS = 5
_SQLITE_LOCK_RETRY_BASE_DELAY_SECONDS = 0.01

# Bounded diagnostic / backup surface (reliability Slice 10). quick_check is the
# default integrity probe — faster than full integrity_check and safe to run
# from doctor. Cap how much failure text we surface.
_QUICK_CHECK_ROW_LIMIT = 8
_QUICK_CHECK_DETAIL_CHARS = 500


class SqliteBackupError(ValueError):
    """Raised when an opt-in SQLite backup is refused for safety."""


class SqliteSchemaError(RuntimeError):
    """Raised when attach() finds no usable schema (fail closed)."""


def _is_sqlite_lock_error(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return isinstance(code, int) and (code & 0xff) in (5, 6)
    # Python 3.9 and 3.10 give no code. "no such table: blocked_jobs" is no lock.
    return re.search(r"\bis (locked|busy)\b", str(exc).lower()) is not None


def _chunked(values: Iterable[str], size: int = _SQLITE_IN_CHUNK) -> list[list[str]]:
    unique = list(dict.fromkeys(values))
    return [unique[index : index + size] for index in range(0, len(unique), size)]


# SQLite lets one writer in at a time, and the others look again after a sleep.
# With 50 worker threads that costs most of the time and some of them never get
# their turn. Threads of one process wait here instead and are woken in turn.
# After the time they go on to the wait of SQLite, which stays the real lock.
_WRITER_TURN_SECONDS = 30.0
_HEARTBEAT_TURN_SECONDS = 2.0
_writer_turns: dict[str, threading.Lock] = {}
_writer_turns_guard = threading.Lock()


def _forget_writer_turns() -> None:
    """A forked child has none of the threads that hold a turn."""
    global _writer_turns_guard
    _writer_turns_guard = threading.Lock()
    _writer_turns.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_forget_writer_turns)


@contextmanager
def _writer_turn(db_path: Path, seconds: float, *, required: bool = False) -> "Iterator[None]":
    with _writer_turns_guard:
        turn = _writer_turns.setdefault(os.path.realpath(db_path), threading.Lock())
    held = turn.acquire(timeout=seconds)
    if required and not held:
        raise sqlite3.OperationalError("database is locked")
    try:
        yield
    finally:
        if held:
            turn.release()


class SQLiteSwarmStore(SwarmStore):
    """SQLite-backed coordination store for multi-process worker coordination."""

    backend_name = "sqlite"
    schema_version = 7
    busy_timeout_ms = _SQLITE_BUSY_TIMEOUT_MS
    synchronous_policy = _SQLITE_SYNCHRONOUS

    def __init__(self, root: Optional[Union[Path, str]] = None) -> None:
        super().__init__(root)
        self.db_path = self.root / "state.sqlite3"
        # Schema DDL is supervisor-only (ensure_schema / init). Workers attach
        # and never CREATE/INSERT metadata. Both flags are per-process.
        self._incarnation = None
        self._initialized = False
        self._attached = False
        self._open_mode = "deferred"
        self.lock_error_count = 0
        self._completion_connection = threading.local()
        self._kept_guard = threading.Lock()
        self._keepers = 0
        self._kept: list[tuple[tuple, sqlite3.Connection]] = []

    def init(self) -> None:
        """Supervisor ensure: directories, DDL, schema_version, migrate."""
        self.ensure_schema()

    def ensure_schema(self) -> None:
        if self._initialized:
            return
        for directory in [
            self.root,
            self.jobs_dir,
            self.memory_dir,
            self.stream_dir,
            self.locks_dir,
        ]:
            mkdir_private(directory)
        with self._reserved_writer_scope() as connection:
            self._execute_schema_script(connection,
                """
                CREATE TABLE IF NOT EXISTS jobs (
                  id TEXT PRIMARY KEY,
                  data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS tasks (
                  id TEXT PRIMARY KEY,
                  job_id TEXT NOT NULL,
                  role TEXT NOT NULL,
                  status TEXT NOT NULL,
                  data TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_tasks_job_status
                  ON tasks(job_id, status);
                CREATE INDEX IF NOT EXISTS idx_tasks_job_id
                  ON tasks(job_id, id);
                CREATE TABLE IF NOT EXISTS runs (
                  id TEXT PRIMARY KEY,
                  job_id TEXT NOT NULL,
                  task_id TEXT NOT NULL,
                  data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS completions (
                  id TEXT PRIMARY KEY,
                  job_id TEXT NOT NULL,
                  data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS artifacts (
                  id TEXT PRIMARY KEY,
                  job_id TEXT NOT NULL,
                  task_id TEXT NOT NULL,
                  type TEXT NOT NULL,
                  data TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_artifacts_job
                  ON artifacts(job_id, id);
                CREATE INDEX IF NOT EXISTS idx_artifacts_type
                  ON artifacts(type, job_id);
                CREATE TABLE IF NOT EXISTS memory (
                  id TEXT PRIMARY KEY,
                  data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  job_id TEXT NOT NULL,
                  at TEXT NOT NULL,
                  event TEXT NOT NULL,
                  payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_events_job
                  ON events(job_id, id);
                CREATE TABLE IF NOT EXISTS metadata (
                  key TEXT PRIMARY KEY,
                  value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS graph_edges (
                  id TEXT PRIMARY KEY,
                  job_id TEXT NOT NULL,
                  type TEXT NOT NULL,
                  from_kind TEXT NOT NULL,
                  from_id TEXT NOT NULL,
                  to_kind TEXT NOT NULL,
                  to_id TEXT NOT NULL,
                  created_at TEXT NOT NULL,
                  data TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_graph_edges_job
                  ON graph_edges(job_id, type);
                CREATE INDEX IF NOT EXISTS idx_graph_edges_from
                  ON graph_edges(job_id, from_id, type);
                CREATE INDEX IF NOT EXISTS idx_graph_edges_to
                  ON graph_edges(job_id, to_id, type);
                """
            )
            # Fresh DBs start at v2 and use the same v3/v4 migrations as existing
            # databases. Existing versions are preserved for graph backfill.
            connection.execute(
                """
                INSERT INTO metadata(key, value)
                VALUES('schema_version', ?)
                ON CONFLICT(key) DO NOTHING
                """,
                ("2",),
            )
            self._migrate_schema(connection)
        chmod_private_file(self.db_path)
        self._initialized = True
        from puppetmaster.readonly import selection
        self._read_selection = selection(self)
        self._attached = True
        from puppetmaster.host_lifecycle import record_host_start

        record_host_start(self)

    def attach(self) -> None:
        """Worker-safe open: PRAGMAs only. Never CREATE TABLE or migrate."""
        self._open_mode = "attach"
        self._ensure_attached()

    def _ensure_attached(self) -> None:
        if self._attached:
            return
        if not self.db_path.exists():
            raise SqliteSchemaError(
                f"SQLite store has no schema at {self.db_path}; "
                "the supervisor must call ensure_schema() before workers attach"
            )
        if self._open_mode != "attach":
            # Supervisor / CLI: migrate an older on-disk schema. Workers stay
            # on attach() and fail closed instead of racing DDL.
            self.ensure_schema()
            return
        # All helper attempts and lock backoffs share this availability budget.
        timeout = self.busy_timeout_ms / 1000.0
        attach_deadline = time.monotonic() + timeout * _SQLITE_LOCK_RETRY_ATTEMPTS if timeout > 0 else None
        # The readonly open needs a quiet, checkpointed database, and the
        # helper spends the whole attach budget waiting for one. A live writer
        # cohort may never give it one (32 attachers starved). With both
        # sidecars on disk, joining the WAL as the writer this worker is about
        # to be creates no file.
        join_live = self._live_wal_sidecars()
        for attempt in range(_SQLITE_LOCK_RETRY_ATTEMPTS):
            connection = None
            try:
                connection = (self._connect_attach() if join_live else
                              self._connect_readonly(attach_binding=True, attach_deadline=attach_deadline))
                version = self._assert_schema(connection)
                from puppetmaster.identity import read_identity, StoreIdentityError
                self._legacy_schema = str(version) != str(self.schema_version)
                incarnation = read_identity(connection, "sqlite") if str(version) != "5" else None
                if self._incarnation is not None and self._incarnation != incarnation:
                    raise StoreIdentityError("store replaced since reference binding")
                self._incarnation = incarnation
                break
            except sqlite3.OperationalError as exc:
                from puppetmaster.readonly import ReadTimeout, ReadUnavailable, _locked as readonly_locked
                locked = _is_sqlite_lock_error(exc)
                # A silent helper has used its response budget, not reported a
                # SQLite lock. Do not multiply its startup allowance here.
                if isinstance(exc, ReadTimeout):
                    raise
                # The helper already exhausted any proven write retry. A fresh
                # binding must not erase an unproven source-change rejection.
                if (isinstance(exc, ReadUnavailable)
                        and "source changed" in str(exc)
                        and not getattr(exc, "source_open_contention", False)):
                    raise
                if not locked and not isinstance(exc, ReadUnavailable):
                    raise
                if locked:
                    self._record_lock_error()
                if locked or readonly_locked(exc):
                    if not join_live and attempt + 1 < _SQLITE_LOCK_RETRY_ATTEMPTS and self._live_wal_sidecars():
                        join_live = True
                        continue
                if attempt + 1 == _SQLITE_LOCK_RETRY_ATTEMPTS:
                    raise
                if attach_deadline is None:
                    self._sleep_lock_backoff(attempt)
                else:
                    if time.monotonic() >= attach_deadline:
                        raise
                    self._sleep_lock_backoff(attempt, deadline=attach_deadline)
                    if time.monotonic() >= attach_deadline:
                        raise
            finally:
                if connection is not None:
                    connection.close()
        self._attached = True

    def _assert_schema(self, connection: sqlite3.Connection) -> str:
        from puppetmaster.readonly import ReadTimeout
        # Batch the fixed schema checks into one snapshot to avoid serializing
        # eight IPC round trips per worker when many processes attach at once.
        try:
            row = connection.execute(
                "SELECT CASE WHEN typeof(value)='text' AND length(CAST(value AS BLOB))<=20 THEN value END AS value, "
                "EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='completions'), "
                "EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='execution_attempts'), "
                "EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='usage_observations'), "
                "EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='budget_reservations') "
                "FROM metadata WHERE key = 'schema_version'"
            ).fetchone()
        except sqlite3.OperationalError as exc:
            if isinstance(exc, ReadTimeout) or _is_sqlite_lock_error(exc):
                raise
            raise SqliteSchemaError(
                f"SQLite store schema is missing at {self.db_path}: {exc}"
            ) from exc
        if row is None:
            raise SqliteSchemaError(
                f"SQLite store has no schema_version at {self.db_path}; "
                "the supervisor must call ensure_schema() before workers attach"
            )
        if not row[1]:
            raise SqliteSchemaError(
                "SQLite completion journal is missing; the supervisor must call ensure_schema()"
            )
        raw = row["value"] if isinstance(row, sqlite3.Row) else row[0]
        try:
            current = int(raw)
        except (TypeError, ValueError) as exc:
            raise SqliteSchemaError(
                f"SQLite store schema_version is invalid at {self.db_path}: {raw!r}"
            ) from exc
        for index, table in enumerate(("execution_attempts", "usage_observations", "budget_reservations"), 2):
            if not row[index]:
                raise SqliteSchemaError(f"SQLite {table} missing; supervisor must migrate")
        if current not in (5, 6, self.schema_version):
            raise SqliteSchemaError(
                f"SQLite store schema_version {current} does not match "
                f"{self.schema_version} at {self.db_path}"
            )
        return raw

    @staticmethod
    def _execute_schema_script(connection: sqlite3.Connection, script: str) -> None:
        # executescript implicitly commits, which would drop the reservation.
        statement = ""
        for line in script.splitlines(keepends=True):
            statement += line
            if sqlite3.complete_statement(statement):
                connection.execute(statement)
                statement = ""
        if statement.strip():
            raise ValueError("incomplete schema statement")

    def _migrate_schema(self, connection: sqlite3.Connection) -> None:
        """Upgrade older state.sqlite3 files to the current schema_version."""
        self._reserve_writer(connection)
        row = connection.execute(
            "SELECT CASE WHEN typeof(value)='text' AND length(CAST(value AS BLOB))<=20 THEN value END AS value FROM metadata WHERE key = 'schema_version'"
        ).fetchone()
        try:
            current = int(row["value"]) if row is not None else 0
        except (TypeError, ValueError):
            current = 0
        if current < 2:
            self._execute_schema_script(connection,
                """
                CREATE TABLE IF NOT EXISTS graph_edges (
                  id TEXT PRIMARY KEY,
                  job_id TEXT NOT NULL,
                  type TEXT NOT NULL,
                  from_kind TEXT NOT NULL,
                  from_id TEXT NOT NULL,
                  to_kind TEXT NOT NULL,
                  to_id TEXT NOT NULL,
                  created_at TEXT NOT NULL,
                  data TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_graph_edges_job
                  ON graph_edges(job_id, type);
                CREATE INDEX IF NOT EXISTS idx_graph_edges_from
                  ON graph_edges(job_id, from_id, type);
                CREATE INDEX IF NOT EXISTS idx_graph_edges_to
                  ON graph_edges(job_id, to_id, type);
                """
            )
            self._backfill_graph_edges(connection)
        if current < 3:
            # No backfill: selected artifacts/runs cannot establish historical
            # invocation consumption. DDL and version update commit together.
            connection.execute("""
                CREATE TABLE IF NOT EXISTS execution_attempts (
                  job_id TEXT NOT NULL,
                  attempt_id TEXT NOT NULL,
                  task_id TEXT NOT NULL,
                  data TEXT NOT NULL,
                  PRIMARY KEY(job_id, attempt_id)
                )
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS usage_observations (
                  job_id TEXT NOT NULL,
                  attempt_id TEXT NOT NULL,
                  observation_id TEXT NOT NULL,
                  data TEXT NOT NULL,
                  PRIMARY KEY(job_id, attempt_id, observation_id),
                  FOREIGN KEY(job_id, attempt_id)
                    REFERENCES execution_attempts(job_id, attempt_id)
                )
            """)
        if current < 4:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS budget_reservations (
                  job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                  attempt_id TEXT NOT NULL,
                  state TEXT NOT NULL CHECK(state IN
                    ('reserved','dispatching','settled','pending_reconciliation','released')),
                  data TEXT NOT NULL,
                  PRIMARY KEY(job_id, attempt_id)
                )
            """)
            connection.execute("CREATE INDEX IF NOT EXISTS idx_budget_job_state "
                               "ON budget_reservations(job_id, state)")
            connection.execute(
                "UPDATE metadata SET value = ? WHERE key = 'schema_version'",
                (str(self.schema_version),),
            )

        from puppetmaster.identity import bootstrap
        self._incarnation = bootstrap(connection, "sqlite", legacy=current < 6)
        # Generated SQL can be stale even when the table shape/version is current.
        from puppetmaster.projections import install_source_triggers
        install_source_triggers(connection)
        from puppetmaster.history_metadata import install_source_triggers as install_history
        install_history(connection)
        if current < 7:
            connection.execute("UPDATE metadata SET value=? WHERE key='schema_version'",
                               (str(self.schema_version),))

    def _backfill_graph_edges(self, connection: sqlite3.Connection) -> None:
        """Materialize depends_on / produces edges from existing v1 rows."""
        existing = {
            row["id"]
            for row in connection.execute("SELECT id FROM graph_edges").fetchall()
        }
        for row in connection.execute("SELECT data FROM tasks").fetchall():
            task = task_from_dict(json.loads(row["data"]))
            for dependency_id in task.depends_on:
                if not dependency_id:
                    continue
                edge = make_graph_edge(
                    job_id=task.job_id,
                    type=GraphEdgeType.DEPENDS_ON,
                    from_kind=GraphNodeKind.TASK,
                    from_id=task.id,
                    to_kind=GraphNodeKind.TASK,
                    to_id=dependency_id,
                )
                if edge.id in existing:
                    continue
                self._insert_edge_row(connection, edge, emit_event=False)
                existing.add(edge.id)
        for row in connection.execute("SELECT data FROM artifacts").fetchall():
            artifact = artifact_from_dict(json.loads(row["data"]))
            edge = make_graph_edge(
                job_id=artifact.job_id,
                type=GraphEdgeType.PRODUCES,
                from_kind=GraphNodeKind.TASK,
                from_id=artifact.task_id,
                to_kind=GraphNodeKind.ARTIFACT,
                to_id=artifact.id,
            )
            if edge.id in existing:
                continue
            self._insert_edge_row(connection, edge, emit_event=False)
            existing.add(edge.id)

    def _insert_edge_row(
        self,
        connection: sqlite3.Connection,
        edge: GraphEdge,
        *,
        emit_event: bool,
    ) -> GraphEdge:
        return self._upsert_edge_connection(
            connection, edge, emit_event=emit_event
        )

    def _upsert_edge_connection(
        self,
        connection: sqlite3.Connection,
        edge: GraphEdge,
        *,
        emit_event: bool = True,
    ) -> GraphEdge:
        if not edge.id:
            edge = make_graph_edge(
                job_id=edge.job_id,
                type=edge.type,
                from_kind=edge.from_kind,
                from_id=edge.from_id,
                to_kind=edge.to_kind,
                to_id=edge.to_id,
                created_at=edge.created_at,
                meta=edge.meta,
            )
        row = connection.execute(
            "SELECT data FROM graph_edges WHERE id = ?", (edge.id,)
        ).fetchone()
        if row is not None:
            existing = graph_edge_from_dict(json.loads(row["data"]))
            merged_meta = {**existing.meta, **(edge.meta or {})}
            if merged_meta == existing.meta:
                return existing
            edge = GraphEdge(
                id=existing.id,
                job_id=existing.job_id,
                type=existing.type,
                from_kind=existing.from_kind,
                from_id=existing.from_id,
                to_kind=existing.to_kind,
                to_id=existing.to_id,
                created_at=existing.created_at,
                meta=merged_meta,
            )
        connection.execute(
            """
            INSERT INTO graph_edges(
              id, job_id, type, from_kind, from_id, to_kind, to_id, created_at, data
            )
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
              job_id = excluded.job_id,
              type = excluded.type,
              from_kind = excluded.from_kind,
              from_id = excluded.from_id,
              to_kind = excluded.to_kind,
              to_id = excluded.to_id,
              data = excluded.data
            """,
            (
                edge.id,
                edge.job_id,
                str(edge.type),
                str(edge.from_kind),
                edge.from_id,
                str(edge.to_kind),
                edge.to_id,
                edge.created_at,
                self._dumps(edge),
            ),
        )
        if emit_event:
            self._emit(
                connection,
                edge.job_id,
                "edge.upserted",
                {
                    "edge_id": edge.id,
                    "type": str(edge.type),
                    "from_id": edge.from_id,
                    "to_id": edge.to_id,
                },
            )
        return edge

    @contextmanager
    def keep_connections(self) -> "Iterator[None]":
        """Use connections again in this block, for many worker threads at once.

        To open one costs far more than a usual read, and with 50 threads the
        opens take most of the processor time of a job. Each thread still has a
        connection of its own while it uses it. At the end all are closed, so
        no open file stays behind (Windows cannot delete an open file).
        """
        with self._kept_guard:
            self._keepers += 1
        try:
            yield
        finally:
            idle: list = []
            with self._kept_guard:
                self._keepers -= 1
                if not self._keepers:
                    idle, self._kept = self._kept, []
            for _file, connection in idle:
                connection.close()

    def _file_identity(self) -> Optional[tuple]:
        """This process and this database file; a kept connection is good for both only."""
        try:
            found = os.stat(self.db_path)
        except OSError:
            return None
        return os.getpid(), found.st_dev, found.st_ino

    def _take_kept(self, identity: Optional[tuple]) -> Optional[sqlite3.Connection]:
        while True:
            with self._kept_guard:
                if not self._kept:
                    return None
                kept_identity, connection = self._kept.pop()
            if identity is not None and kept_identity == identity:
                return connection
            connection.close()

    def _give_back(self, identity: Optional[tuple], connection: sqlite3.Connection) -> bool:
        """Keep *connection*; *identity* is that of the file before it was opened."""
        if identity is None or connection.in_transaction:
            return False
        with self._kept_guard:
            if not self._keepers:
                return False
            self._kept.append((identity, connection))
            return True

    def connect(self) -> sqlite3.Connection:
        # timeout= seconds for the Python sqlite3 client; busy_timeout= ms for
        # SQLite's own lock wait — keep them aligned at 5s.
        connection = sqlite3.connect(
            self.db_path, timeout=self.busy_timeout_ms / 1000.0,
            # One thread at a time uses it; keep_connections() hands it on.
            check_same_thread=False,
        )
        try:
            connection.row_factory = sqlite3.Row
            self._apply_connection_pragmas(connection)
        except Exception:
            connection.close()
            raise
        chmod_private_file(self.db_path)
        return connection

    def _apply_connection_pragmas(self, connection: sqlite3.Connection) -> None:
        """Apply the durable connection policy to a freshly opened handle."""
        # Install the lock wait before journal_mode: concurrent first-openers
        # can otherwise fail immediately while another process initializes WAL.
        connection.execute(f"PRAGMA busy_timeout = {int(self.busy_timeout_ms)}")
        # journal_mode persists on the file. Re-assigning WAL on every worker
        # connect remaps the Windows -shm under a live cohort.
        journal = connection.execute("PRAGMA journal_mode").fetchone()
        mode = str(journal[0]).lower() if journal else ""
        if mode != "wal":
            connection.execute("PRAGMA journal_mode = WAL").fetchone()
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(f"PRAGMA synchronous = {self.synchronous_policy}")

    def _record_lock_error(self) -> None:
        self.lock_error_count += 1

    def _sleep_lock_backoff(self, attempt: int, *, deadline=None) -> None:
        delay = _SQLITE_LOCK_RETRY_BASE_DELAY_SECONDS * (2 ** attempt)
        delay += random.uniform(0, delay)
        if deadline is not None:
            delay = min(delay, max(0, deadline - time.monotonic()))
        time.sleep(delay)

    def _connect_with_lock_retry(self) -> sqlite3.Connection:
        last_error: Optional[sqlite3.OperationalError] = None
        for attempt in range(_SQLITE_LOCK_RETRY_ATTEMPTS):
            try:
                return self.connect()
            except sqlite3.OperationalError as exc:
                last_error = exc
                if not _is_sqlite_lock_error(exc):
                    raise
                self._record_lock_error()
                if attempt + 1 >= _SQLITE_LOCK_RETRY_ATTEMPTS:
                    raise
                self._sleep_lock_backoff(attempt)
        if last_error is not None:
            raise last_error
        raise sqlite3.OperationalError("database is locked")

    @contextmanager
    def _session(self) -> "Iterator[sqlite3.Connection]":
        """Open a connection, run a transaction, and ALWAYS close it.

        ``with sqlite3.connect(...) as conn`` is a *transaction* context manager —
        it commits/rolls back but leaves the connection (and its OS file handle)
        open. On POSIX a lingering handle is harmless, but Windows holds a
        mandatory lock on the open database file, so a later unlink / temp-dir
        cleanup fails with ``WinError 32``. Closing the handle here keeps the
        store correct and leak-free on every platform.

        SQLITE_BUSY / SQLITE_LOCKED on connect is retried with exponential
        backoff and jitter. This is a safety net after busy_timeout, not a
        replacement for supervisor-only schema init.
        """
        active = getattr(self._completion_connection, "connection", None)
        if active is not None:
            yield active
            return
        legacy = getattr(self, "_legacy_schema", False)
        identity = self._file_identity() if self._keepers and not legacy else None
        connection = self._take_kept(identity) if identity is not None else None
        if connection is None:
            connection = self._connect_readonly() if legacy else self._connect_with_lock_retry()
        kept = False
        try:
            with connection:
                if self._incarnation is not None:
                    from puppetmaster.identity import read_identity, StoreIdentityError
                    if read_identity(connection, "sqlite") != self._incarnation:
                        raise StoreIdentityError("store replaced since attach; explicitly reopen and rebind")
                yield connection
            kept = self._give_back(identity, connection)
        except sqlite3.OperationalError as exc:
            if _is_sqlite_lock_error(exc):
                self._record_lock_error()
            raise
        finally:
            if not kept:
                connection.close()

    @staticmethod
    def _emit(connection: sqlite3.Connection, job_id: str, event: str, payload: dict[str, Any]) -> None:
        connection.execute(
            "INSERT INTO events(job_id, at, event, payload) VALUES(?, ?, ?, ?)",
            (job_id, now_iso(), event, json.dumps(payload, sort_keys=True)),
        )

    def create_job(
        self,
        goal: str,
        *,
        label: Optional[str] = None,
        budget_policy: Optional[BudgetPolicy] = None,
        origin: Optional[str] = None,
        project_id: Optional[str] = None,
        session_id: Optional[str] = None,
        launch_key: Optional[str] = None,
        launch_fingerprint: Optional[str] = None,
    ) -> Job:
        return self.create_or_get_job(
            goal,
            label=label,
            origin=origin,
            project_id=project_id,
            session_id=session_id,
            budget_policy=budget_policy,
            launch_key=launch_key,
            launch_fingerprint=launch_fingerprint,
        )[0]

    def create_or_get_job(
        self,
        goal: str,
        *,
        label: Optional[str] = None,
        budget_policy: Optional[BudgetPolicy] = None,
        origin: Optional[str] = None,
        project_id: Optional[str] = None,
        session_id: Optional[str] = None,
        launch_key: Optional[str] = None,
        launch_fingerprint: Optional[str] = None,
    ) -> tuple[Job, bool]:
        self.ensure_schema()
        fingerprint = launch_fingerprint or self.launch_fingerprint(goal, label)
        job = Job(
            goal=goal,
            label=label,
            origin=origin,
            project_id=project_id,
            session_id=session_id,
            budget_policy=budget_policy,
            launch_key=launch_key,
            launch_fingerprint=fingerprint if launch_key else None,
        )
        with self._writer_scope() as connection:
            if launch_key:
                rows = connection.execute("SELECT data FROM jobs").fetchall()
                for row in rows:
                    existing = job_from_dict(json.loads(row["data"]))
                    if existing.launch_key != launch_key:
                        continue
                    if (existing.launch_fingerprint != fingerprint or
                            existing.budget_policy != budget_policy or
                            existing.origin != origin or
                            existing.project_id != project_id or
                            existing.session_id != session_id):
                        raise LaunchConflictError(
                            "launch_key already belongs to a different request"
                        )
                    return existing, False
            connection.execute(
                "INSERT INTO jobs(id, data) VALUES(?, ?)",
                (job.id, self._dumps(job)),
            )
        self._ensure_job_dirs(job.id)
        payload: dict[str, Any] = {"goal": goal}
        if label is not None:
            payload["label"] = label
        if launch_key:
            payload["launch_key"] = launch_key
        self.emit(job.id, "job.created", payload)
        return job, True

    def save_job(self, job: Job) -> None:
        self._ensure_attached()
        with self._writer_scope() as connection:
            connection.execute(
                "UPDATE jobs SET data = ? WHERE id = ?",
                (self._dumps(job), job.id),
            )

    def update_job_status(
        self,
        job_id: str,
        status: JobStatus,
        *,
        actor: Optional[str] = None,
    ) -> Job:
        job = self.get_job(job_id)
        refused = self._refuse_worker_job_completion(job, status, actor)
        if refused is not None:
            return refused
        updated = self._job_with_status(job, status)
        if is_cost_final_job_status(status):
            updated = maybe_stamp_terminal_cost_receipt(self, updated)
        payload = {"status": str(status), "actor": actor or "coordinator"}
        with self._writer_scope() as connection:
            connection.execute(
                "UPDATE jobs SET data = ? WHERE id = ?",
                (self._dumps(updated), job_id),
            )
            self._emit(connection, job_id, "job.status", payload)
        return updated

    def latest_liveness_at(self, job_id: str) -> Optional[str]:
        self._ensure_attached()
        with self._session() as connection:
            row = connection.execute(
                "SELECT MAX(at) AS latest FROM events "
                "WHERE job_id = ? AND event IN ('run.heartbeat', 'task.lease_renewed')",
                (job_id,),
            ).fetchone()
        return str(row["latest"]) if row and row["latest"] else None

    def save_task(self, task: Task) -> None:
        self._ensure_attached()
        # Persist the task row and its task.saved event in a single
        # transaction. Splitting them across two connections left a window
        # where a crash after the task write but before the event write would
        # produce state with no corresponding event (a torn write that breaks
        # event-cursor consumers).
        payload = self._task_saved_payload(task)
        desired_ids = {
            dependency_id for dependency_id in task.depends_on if dependency_id
        }
        depends_edges = [
            make_graph_edge(
                job_id=task.job_id,
                type=GraphEdgeType.DEPENDS_ON,
                from_kind=GraphNodeKind.TASK,
                from_id=task.id,
                to_kind=GraphNodeKind.TASK,
                to_id=dependency_id,
            )
            for dependency_id in task.depends_on
            if dependency_id
        ]
        with self._writer_scope() as connection:
            connection.execute(
                """
                INSERT INTO tasks(id, job_id, role, status, data)
                VALUES(?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                  job_id = excluded.job_id,
                  role = excluded.role,
                  status = excluded.status,
                  data = excluded.data
                """,
                (task.id, task.job_id, task.role, str(task.status), self._dumps(task)),
            )
            self._emit(connection, task.job_id, "task.saved", payload)
            self._reconcile_depends_on_edges_connection(
                connection, task, desired_ids, depends_edges
            )

    def save_tasks(self, tasks: Iterable[Task]) -> None:
        task_list = list(tasks)
        if not task_list:
            return
        self._ensure_attached()
        rows: list[tuple[Any, ...]] = []
        event_rows: list[tuple[Any, ...]] = []
        reconcile_rows: list[tuple[Task, set[str], list[GraphEdge]]] = []
        for task in task_list:
            payload = self._task_saved_payload(task)
            rows.append(
                (task.id, task.job_id, task.role, str(task.status), self._dumps(task))
            )
            event_rows.append((task.job_id, payload))
            desired_ids = {
                dependency_id for dependency_id in task.depends_on if dependency_id
            }
            depends_edges = [
                make_graph_edge(
                    job_id=task.job_id,
                    type=GraphEdgeType.DEPENDS_ON,
                    from_kind=GraphNodeKind.TASK,
                    from_id=task.id,
                    to_kind=GraphNodeKind.TASK,
                    to_id=dependency_id,
                )
                for dependency_id in task.depends_on
                if dependency_id
            ]
            reconcile_rows.append((task, desired_ids, depends_edges))
        with self._writer_scope() as connection:
            connection.executemany(
                """
                INSERT INTO tasks(id, job_id, role, status, data)
                VALUES(?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                  job_id = excluded.job_id,
                  role = excluded.role,
                  status = excluded.status,
                  data = excluded.data
                """,
                rows,
            )
            for job_id, payload in event_rows:
                self._emit(connection, job_id, "task.saved", payload)
            for task, desired_ids, depends_edges in reconcile_rows:
                self._reconcile_depends_on_edges_connection(
                    connection, task, desired_ids, depends_edges
                )

    def update_task_status(
        self,
        task: Task,
        status: TaskStatus,
        worker_id: Optional[str] = None,
        lease_id: Optional[str] = None,
    ) -> Task:
        stored = self.get_task_by_id(task.id)
        assert_legal_task_transition(stored.status, status)
        expected_lease = lease_id if lease_id is not None else task.lease_id
        updated = self._build_status_update(stored, status)
        terminal = task_is_terminal(status)
        if terminal and worker_id is not None and not self._lease_matches(
            stored, worker_id, expected_lease
        ):
            return stored
        return self._atomic_status_update(
            task.id,
            updated,
            terminal=terminal,
            worker_id=worker_id,
            expected_lease=expected_lease,
        )

    def _atomic_status_update(
        self,
        task_id: str,
        updated: Task,
        *,
        terminal: bool,
        worker_id: Optional[str],
        expected_lease: Optional[str],
    ) -> Task:
        payload = self._task_saved_payload(updated)
        with self._writer_scope() as connection:
            if terminal and worker_id is not None:
                # The CAS must re-check the lease in SQL (not just the Python
                # read above) so a concurrent reclaim that lands between the
                # read and the write still loses. We match the owner always and
                # the token whenever one is expected.
                if expected_lease is not None:
                    cursor = connection.execute(
                        """
                        UPDATE tasks SET status = ?, data = ?
                        WHERE id = ?
                          AND json_extract(data, '$.lease_owner') = ?
                          AND json_extract(data, '$.lease_id') = ?
                        """,
                        (
                            str(updated.status),
                            self._dumps(updated),
                            task_id,
                            worker_id,
                            expected_lease,
                        ),
                    )
                else:
                    cursor = connection.execute(
                        """
                        UPDATE tasks SET status = ?, data = ?
                        WHERE id = ? AND json_extract(data, '$.lease_owner') = ?
                        """,
                        (str(updated.status), self._dumps(updated), task_id, worker_id),
                    )
                if cursor.rowcount != 1:
                    return self.get_task_by_id(task_id)
            else:
                connection.execute(
                    """
                    INSERT INTO tasks(id, job_id, role, status, data)
                    VALUES(?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                      job_id = excluded.job_id,
                      role = excluded.role,
                      status = excluded.status,
                      data = excluded.data
                    """,
                    (
                        updated.id,
                        updated.job_id,
                        updated.role,
                        str(updated.status),
                        self._dumps(updated),
                    ),
                )
            connection.execute(
                "INSERT INTO events(job_id, at, event, payload) VALUES(?, ?, ?, ?)",
                (updated.job_id, now_iso(), "task.saved", json.dumps(payload, sort_keys=True)),
            )
        return updated

    def renew_task_lease(
        self,
        task_id: str,
        worker_id: str,
        lease_seconds: int = 60,
        lease_id: Optional[str] = None,
    ) -> Optional[Task]:
        task = self.get_task_by_id(task_id)
        if task.status != TaskStatus.RUNNING or not self._lease_matches(
            task, worker_id, lease_id
        ):
            return None
        renewed = self._build_renewed_task(task, lease_seconds)
        return self._atomic_renew_lease(task_id, task, renewed, worker_id, lease_id)

    def _atomic_renew_lease(
        self,
        task_id: str,
        task: Task,
        renewed: Task,
        worker_id: str,
        lease_id: Optional[str],
    ) -> Optional[Task]:
        # Single CAS UPDATE fenced on (RUNNING, lease_owner, and the lease token
        # when present) so a stale owner can never extend a lease it no longer holds.
        self._ensure_attached()
        with self._writer_scope() as connection:
            return self._renew_lease_on_connection(
                connection, task_id, task, renewed, worker_id, lease_id
            )

    def _renew_lease_on_connection(
        self,
        connection: sqlite3.Connection,
        task_id: str,
        task: Task,
        renewed: Task,
        worker_id: str,
        lease_id: Optional[str],
    ) -> Optional[Task]:
        if lease_id is not None and task.lease_id is not None:
            cursor = connection.execute(
                """
                UPDATE tasks SET data = ?
                WHERE id = ?
                  AND status = ?
                  AND json_extract(data, '$.lease_owner') = ?
                  AND json_extract(data, '$.lease_id') = ?
                """,
                (
                    self._dumps(renewed),
                    task_id,
                    str(TaskStatus.RUNNING),
                    worker_id,
                    task.lease_id,
                ),
            )
        else:
            cursor = connection.execute(
                """
                UPDATE tasks SET data = ?
                WHERE id = ?
                  AND status = ?
                  AND json_extract(data, '$.lease_owner') = ?
                """,
                (
                    self._dumps(renewed),
                    task_id,
                    str(TaskStatus.RUNNING),
                    worker_id,
                ),
            )
        if cursor.rowcount != 1:
            return None
        connection.execute(
            "INSERT INTO events(job_id, at, event, payload) VALUES(?, ?, ?, ?)",
            (
                task.job_id,
                now_iso(),
                "task.lease_renewed",
                json.dumps(
                    {
                        "task_id": task.id,
                        "worker_id": worker_id,
                        "lease_expires_at": renewed.lease_expires_at,
                    },
                    sort_keys=True,
                ),
            ),
        )
        return renewed

    def heartbeat_run_and_renew_lease(
        self,
        run: AgentRun,
        task_id: str,
        worker_id: str,
        lease_seconds: int = 60,
        lease_id: Optional[str] = None,
    ) -> tuple[AgentRun, Optional[Task]]:
        """Persist a run heartbeat and renew the task lease in one transaction."""
        self._ensure_attached()
        updated = replace(run, heartbeat_at=now_iso())
        with self._writer_scope() as connection:
            renewed = self._heartbeat_run_and_renew_lease_on_connection(
                connection, updated, task_id, worker_id, lease_seconds, lease_id
            )
        return updated, renewed

    def heartbeat_run_and_renew_lease_opportunistic(
        self,
        run: AgentRun,
        task_id: str,
        worker_id: str,
        lease_seconds: int = 60,
        lease_id: Optional[str] = None,
    ) -> tuple[AgentRun, Optional[Task]]:
        """Persist a background heartbeat only when the writer is available."""
        self._ensure_attached()
        updated = replace(run, heartbeat_at=now_iso())
        with self._opportunistic_writer_scope() as connection:
            renewed = self._heartbeat_run_and_renew_lease_on_connection(
                connection, updated, task_id, worker_id, lease_seconds, lease_id
            )
        return updated, renewed

    def _heartbeat_run_and_renew_lease_on_connection(
        self,
        connection: sqlite3.Connection,
        updated: AgentRun,
        task_id: str,
        worker_id: str,
        lease_seconds: int,
        lease_id: Optional[str],
    ) -> Optional[Task]:
        heartbeat_payload = {
            "run_id": updated.id,
            "worker_id": updated.worker_id,
            "task_id": updated.task_id,
        }
        saved_payload = {"run_id": updated.id, "role": updated.role}
        row = connection.execute(
            "SELECT data FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        renewed: Optional[Task] = None
        if row is not None:
            task = task_from_dict(json.loads(row["data"]))
            if task.status == TaskStatus.RUNNING and self._lease_matches(
                task, worker_id, lease_id
            ):
                renewed = self._renew_lease_on_connection(
                    connection,
                    task_id,
                    task,
                    self._build_renewed_task(task, lease_seconds),
                    worker_id,
                    lease_id,
                )
        self._upsert_run_connection(connection, updated)
        self._emit(connection, updated.job_id, "run.saved", saved_payload)
        self._emit(connection, updated.job_id, "run.heartbeat", heartbeat_payload)
        return renewed

    def _upsert_run_connection(
        self, connection: sqlite3.Connection, run: AgentRun
    ) -> None:
        connection.execute(
            """
            INSERT INTO runs(id, job_id, task_id, data)
            VALUES(?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
              job_id = excluded.job_id,
              task_id = excluded.task_id,
              data = excluded.data
            """,
            (run.id, run.job_id, run.task_id, self._dumps(run)),
        )

    def claim_task(
        self,
        task_id: str,
        worker_id: str,
        lease_seconds: int = 60,
        task_map: Optional[dict[str, Task]] = None,
    ) -> Optional[Task]:
        self._ensure_attached()
        return self._perform_claim(
            task_id, worker_id, lease_seconds=lease_seconds, task_map=task_map
        )

    def _perform_claim(
        self,
        task_id: str,
        worker_id: str,
        lease_seconds: int = 60,
        task_map: Optional[dict[str, Task]] = None,
    ) -> Optional[Task]:
        # Precheck can fail or block a task, invalidating its completion lease.
        # Serialize from the authoritative task read through every mutation
        # with intent publication, not just the final claim CAS.
        with self._writer_scope():
            task = self.get_task_by_id(task_id)
            if self._claim_precheck(task, task_map=task_map, worker_id=worker_id):
                return None
            claimed = self._build_claimed_task(task, worker_id, lease_seconds)
            if not self._atomic_claim(task_id, task, claimed, worker_id=worker_id):
                return None
            return claimed

    def _atomic_claim(
        self,
        task_id: str,
        task: Task,
        claimed: Task,
        worker_id: Optional[str] = None,
    ) -> bool:
        from puppetmaster.contracts import immutable_digest
        from puppetmaster.store_contracts import task_binding

        owner = worker_id if worker_id is not None else (claimed.lease_owner or "")
        now = now_iso()
        claim_payload = self._task_claim_payload(task_id, owner, claimed)
        with self._writer_scope() as connection:
            # We only reach here once ``dependencies_complete`` has passed, so a
            # task persisted as BLOCKED is now runnable: include it in the CAS
            # WHERE clause alongside QUEUED and stale-RUNNING. Without this a
            # BLOCKED task whose deps later completed could never be claimed on
            # SQLite, diverging from the file-backed SwarmStore contract.
            cursor = connection.execute(
                """
                UPDATE tasks SET status = ?, data = ?
                WHERE id = ? AND (
                  status = ?
                  OR status = ?
                  OR (status = ? AND json_extract(data, '$.lease_expires_at') <= ?)
                )
                AND NOT EXISTS (
                    SELECT 1 FROM completions
                    WHERE completions.job_id = tasks.job_id
                      AND json_extract(completions.data, '$.done') = 0
                      AND json_extract(completions.data, '$.task.id') = tasks.id
                      AND json_extract(completions.data, '$.task.lease_id')
                          IS json_extract(tasks.data, '$.lease_id')
                      AND json_extract(completions.data, '$.run.worker_id')
                          = json_extract(tasks.data, '$.lease_owner')
                )
                -- The task did not change after the precheck of this claim.
                AND status = ?
                AND json_extract(data, '$.generation') IS ?
                AND json_extract(data, '$.attempts') IS ?
                AND json_extract(data, '$.updated_at') IS ?
                -- A Stop that came after the precheck.
                AND NOT EXISTS (
                    SELECT 1 FROM cancellation_targets AS stopped
                    WHERE stopped.job_id = tasks.job_id
                      AND stopped.task_id = tasks.id
                      AND stopped.binding_digest = ?
                )
                """,
                (
                    str(TaskStatus.RUNNING),
                    self._dumps(claimed),
                    task_id,
                    str(TaskStatus.QUEUED),
                    str(TaskStatus.BLOCKED),
                    str(TaskStatus.RUNNING),
                    now,
                    str(task.status),
                    task.generation,
                    task.attempts,
                    task.updated_at,
                    immutable_digest(task_binding(task)),
                ),
            )
            if cursor.rowcount != 1:
                return False
            connection.execute(
                "INSERT INTO events(job_id, at, event, payload) VALUES(?, ?, ?, ?)",
                (
                    task.job_id,
                    now,
                    "task.claimed",
                    json.dumps(claim_payload, sort_keys=True),
                ),
            )
        return True

    def recover_stale_tasks(self, job_id: str) -> list[Task]:
        self.reconcile_completions(job_id)
        stop_orphans(self.job_dir(job_id))
        self._ensure_attached()
        stale = [task for task in self.list_tasks(job_id) if self.is_task_abandoned(task)]
        recovered: list[Task] = []
        for task in stale:
            queued = self._build_recovered_task(task)
            if self._atomic_recover_stale(task, queued):
                forget_claim(self.job_dir(job_id), task.lease_id)
                recovered.append(queued)
        for task in recovered:
            self.release_lock(f"task:{task.id}")
        return recovered

    def _atomic_recover_stale(self, task: Task, queued: Task) -> bool:
        # Leave the scan/decision window unlocked so completion intents can
        # commit; recheck their fence under the reservation for this CAS.
        with self._writer_scope() as connection:
            stamp = now_iso()
            cursor = connection.execute(
                """
                UPDATE tasks SET status = ?, data = ?
                WHERE id = ? AND status = ? AND json_extract(data, '$.lease_expires_at') <= ?
                AND json_extract(data, '$.lease_id') IS ?
                AND json_extract(data, '$.generation') IS ?
                AND json_extract(data, '$.lease_owner') IS ?
                AND COALESCE(json_extract(data, '$.attempts'), 0) = ?
                AND NOT EXISTS (
                    SELECT 1 FROM completions
                    WHERE completions.job_id = tasks.job_id
                      AND json_extract(completions.data, '$.done') = 0
                      AND json_extract(completions.data, '$.task.id') = tasks.id
                      AND json_extract(completions.data, '$.task.lease_id')
                          IS json_extract(tasks.data, '$.lease_id')
                      AND json_extract(completions.data, '$.run.worker_id')
                          = json_extract(tasks.data, '$.lease_owner')
                )
                """,
                (
                    str(TaskStatus.QUEUED),
                    self._dumps(queued),
                    task.id,
                    str(TaskStatus.RUNNING),
                    stamp,
                    task.lease_id,
                    task.generation,
                    task.lease_owner,
                    task.attempts,
                ),
            )
            if cursor.rowcount != 1:
                return False
            self._emit(
                connection,
                task.job_id,
                "task.recovered",
                {"task_id": task.id, "previous_owner": task.lease_owner},
            )
            return True

    @contextmanager
    def _writer_scope(self):
        """Reserve before mutation; retry lock acquisition, never the body.

        Bare sessions only retry connection setup. A contended first DML there
        can fail a task or kill its heartbeat even when opening succeeded.
        Nested writers share this connection and its commit/rollback boundary.
        """
        self._ensure_attached()
        with self._reserved_writer_scope() as connection:
            yield connection

    @contextmanager
    def _reserved_writer_scope(self):
        """Share reservation logic with supervisor schema setup before attach."""
        active = getattr(self._completion_connection, "connection", None)
        if active is not None:
            yield active
            return
        with _writer_turn(self.db_path, _WRITER_TURN_SECONDS), self._session() as connection:
            self._reserve_writer(connection)
            self._completion_connection.connection = connection
            try:
                yield connection
            finally:
                self._completion_connection.connection = None

    @contextmanager
    def _opportunistic_writer_scope(self):
        """Reserve once without SQLite's busy wait for background heartbeats.

        Another thread of this process that writes is a short wait and no try.
        """
        active = getattr(self._completion_connection, "connection", None)
        if active is not None:
            yield active
            return
        with _writer_turn(self.db_path, _HEARTBEAT_TURN_SECONDS, required=True), self._session() as connection:
            connection.execute("PRAGMA busy_timeout = 0")
            connection.execute("BEGIN IMMEDIATE")
            self._completion_connection.connection = connection
            try:
                yield connection
            finally:
                self._completion_connection.connection = None
                connection.execute(f"PRAGMA busy_timeout = {int(self.busy_timeout_ms)}")

    def _reserve_writer(self, connection: sqlite3.Connection) -> None:
        if connection.in_transaction:
            return
        # Retry only reservation: no reads or writes have run yet. Replaying
        # the yielded body could duplicate external completion side effects.
        for attempt in range(_SQLITE_LOCK_RETRY_ATTEMPTS):
            try:
                connection.execute("BEGIN IMMEDIATE")
                break
            except sqlite3.OperationalError as exc:
                if not _is_sqlite_lock_error(exc):
                    raise
                if attempt + 1 >= _SQLITE_LOCK_RETRY_ATTEMPTS:
                    raise  # _session records the final failure.
                self._record_lock_error()
                self._sleep_lock_backoff(attempt)

    def _completion_scope(self, job_id: str):
        return self._writer_scope()

    def _completion_intent_scope(self, job_id: str):
        return self._completion_scope(job_id)

    def _save_completion(self, job_id: str, record: dict[str, Any]) -> None:
        from puppetmaster.contracts import ContractConflict
        with self._writer_scope() as connection:
            cursor = connection.execute(
                "INSERT INTO completions(id, job_id, data) VALUES (?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET data = excluded.data "
                "WHERE completions.job_id = excluded.job_id",
                (record["run"]["id"], job_id, json.dumps(record, sort_keys=True)),
            )
            if not cursor.rowcount:
                raise ContractConflict("completion run id belongs to another job")

    def _get_completion(self, job_id: str, run_id: str):
        rows = self._all("SELECT data FROM completions WHERE job_id = ? AND id = ?",
                         (job_id, run_id))
        return json.loads(rows[0]["data"]) if rows else None

    def _completion_records(self, job_id: str) -> list[dict[str, Any]]:
        return [json.loads(row["data"]) for row in self._all(
            "SELECT data FROM completions WHERE job_id = ? ORDER BY id", (job_id,)
        )]

    def _pending_completion_records(self, job_id: str) -> list[dict[str, Any]]:
        return [json.loads(row["data"]) for row in self._all(
            "SELECT data FROM completions WHERE job_id = ? "
            "AND json_extract(data, '$.done') = 0 ORDER BY id", (job_id,)
        )]

    def _record_ledger_sql(self, record: Union[ExecutionAttempt, UsageObservation]) -> bool:
        self._ensure_attached()
        self._assert_safe_job_dir(record.job_id)
        data = canonical_record(record)
        with self._budget_scope(record.job_id):
            self._check_ledger_reservation(record)
            with self._writer_scope() as connection:
                if isinstance(record, ExecutionAttempt):
                    table = "execution_attempts"
                    where = "job_id = ? AND attempt_id = ?"
                    key = (record.job_id, record.attempt_id)
                    statement = ("INSERT INTO execution_attempts(job_id, attempt_id, task_id, data) "
                                 "VALUES (?, ?, ?, ?)")
                    values = (*key, record.task_id, data)
                else:
                    if connection.execute(
                        "SELECT 1 FROM execution_attempts WHERE job_id = ? AND attempt_id = ?",
                        (record.job_id, record.attempt_id),
                    ).fetchone() is None:
                        raise ValueError("usage observation requires a recorded attempt")
                    table = "usage_observations"
                    where = "job_id = ? AND attempt_id = ? AND observation_id = ?"
                    key = (record.job_id, record.attempt_id, record.observation_id)
                    statement = ("INSERT INTO usage_observations(job_id, attempt_id, observation_id, data) "
                                 "VALUES (?, ?, ?, ?)")
                    values = (*key, data)
                row = connection.execute(f"SELECT data FROM {table} WHERE {where}", key).fetchone()
                if row is not None:
                    if canonical_record(type(record)(**json.loads(row["data"]))) != data:
                        raise LedgerConflictError("ledger key already has different content")
                    return False
                connection.execute(statement, values)
                return True

    @contextmanager
    def _budget_scope(self, job_id: str):
        self._ensure_attached()
        self._assert_safe_job_dir(job_id)
        # Reuse an enclosing completion writer transaction, including its rollback.
        if getattr(self._completion_connection, "connection", None) is not None:
            yield
        else:
            with self._writer_scope():
                yield

    def _budget_records(self, job_id: str) -> list[dict[str, Any]]:
        with self._session() as connection:
            return [json.loads(row["data"]) for row in connection.execute(
                "SELECT data FROM budget_reservations WHERE job_id = ? ORDER BY attempt_id",
                (job_id,)).fetchall()]

    def _save_budget_record(self, record: dict[str, Any]) -> None:
        with self._writer_scope() as connection:
            connection.execute(
                "INSERT INTO budget_reservations(job_id, attempt_id, state, data) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(job_id, attempt_id) DO UPDATE SET "
                "state = excluded.state, data = excluded.data",
                (record["attempt"]["job_id"], record["attempt"]["attempt_id"],
                 record["state"], json.dumps(record, sort_keys=True, allow_nan=False)))

    def record_attempt(self, attempt: ExecutionAttempt) -> bool:
        return self._record_ledger_sql(attempt)

    def record_usage_observation(self, observation: UsageObservation) -> bool:
        return self._record_ledger_sql(observation)

    def list_attempts(self, job_id: str, *, task_id: Optional[str] = None) -> list[ExecutionAttempt]:
        rows = self._all("SELECT data FROM execution_attempts WHERE job_id = ?" +
                         (" AND task_id = ?" if task_id is not None else ""),
                         (job_id, task_id) if task_id is not None else (job_id,))
        return sorted((ExecutionAttempt(**json.loads(r["data"])) for r in rows),
                      key=lambda r: (r.started_at, r.attempt_id))

    def list_usage_observations(self, job_id: str, *, attempt_id: Optional[str] = None) -> list[UsageObservation]:
        rows = self._all("SELECT data FROM usage_observations WHERE job_id = ?" +
                         (" AND attempt_id = ?" if attempt_id is not None else ""),
                         (job_id, attempt_id) if attempt_id is not None else (job_id,))
        return sorted((UsageObservation(**json.loads(r["data"])) for r in rows),
                      key=lambda r: (r.attempt_id, r.observation_id))

    def save_run(self, run: AgentRun) -> None:
        self._ensure_attached()
        payload = {"run_id": run.id, "role": run.role}
        with self._writer_scope() as connection:
            self._upsert_run_connection(connection, run)
            self._emit(connection, run.job_id, "run.saved", payload)

    def save_artifact(self, artifact: Artifact) -> None:
        artifact = self._prepare_artifact_for_save(artifact)
        self._ensure_attached()
        event_payload = {
            "artifact_id": artifact.id,
            "task_id": artifact.task_id,
            "type": str(artifact.type),
            "confidence": artifact.confidence,
            "sha256": artifact.sha256,
        }
        produces = make_graph_edge(
            job_id=artifact.job_id,
            type=GraphEdgeType.PRODUCES,
            from_kind=GraphNodeKind.TASK,
            from_id=artifact.task_id,
            to_kind=GraphNodeKind.ARTIFACT,
            to_id=artifact.id,
        )
        with self._writer_scope() as connection:
            connection.execute(
                """
                INSERT INTO artifacts(id, job_id, task_id, type, data)
                VALUES(?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                  job_id = excluded.job_id,
                  task_id = excluded.task_id,
                  type = excluded.type,
                  data = excluded.data
                """,
                (
                    artifact.id,
                    artifact.job_id,
                    artifact.task_id,
                    str(artifact.type),
                    self._dumps(artifact),
                ),
            )
            connection.execute(
                "INSERT INTO events(job_id, at, event, payload) VALUES(?, ?, ?, ?)",
                (
                    artifact.job_id,
                    now_iso(),
                    "artifact.saved",
                    json.dumps(event_payload, sort_keys=True),
                ),
            )
            self._upsert_edge_connection(connection, produces)

    def save_artifacts(self, artifacts: Iterable[Artifact]) -> None:
        artifact_list = list(artifacts)
        if not artifact_list:
            return
        prepared: list[Artifact] = []
        for artifact in artifact_list:
            prepared.append(self._prepare_artifact_for_save(artifact))
        self._ensure_attached()
        rows: list[tuple[Any, ...]] = []
        event_rows: list[tuple[Any, ...]] = []
        for artifact in prepared:
            rows.append(
                (
                    artifact.id,
                    artifact.job_id,
                    artifact.task_id,
                    str(artifact.type),
                    self._dumps(artifact),
                )
            )
            event_rows.append(
                (
                    artifact.job_id,
                    now_iso(),
                    "artifact.saved",
                    json.dumps(
                        {
                            "artifact_id": artifact.id,
                            "task_id": artifact.task_id,
                            "type": str(artifact.type),
                            "confidence": artifact.confidence,
                            "sha256": artifact.sha256,
                        },
                        sort_keys=True,
                    ),
                )
            )
        produces_edges = [
            make_graph_edge(
                job_id=artifact.job_id,
                type=GraphEdgeType.PRODUCES,
                from_kind=GraphNodeKind.TASK,
                from_id=artifact.task_id,
                to_kind=GraphNodeKind.ARTIFACT,
                to_id=artifact.id,
            )
            for artifact in prepared
        ]
        with self._writer_scope() as connection:
            connection.executemany(
                """
                INSERT INTO artifacts(id, job_id, task_id, type, data)
                VALUES(?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                  job_id = excluded.job_id,
                  task_id = excluded.task_id,
                  type = excluded.type,
                  data = excluded.data
                """,
                rows,
            )
            connection.executemany(
                "INSERT INTO events(job_id, at, event, payload) VALUES(?, ?, ?, ?)",
                event_rows,
            )
            for edge in produces_edges:
                self._upsert_edge_connection(connection, edge)

    def upsert_edge(self, edge: GraphEdge) -> GraphEdge:
        self._ensure_attached()
        with self._writer_scope() as connection:
            return self._upsert_edge_connection(connection, edge)

    def upsert_edges(self, edges: Iterable[GraphEdge]) -> list[GraphEdge]:
        """Batch-upsert edges in a single SQLite transaction."""
        edge_list = list(edges)
        if not edge_list:
            return []
        self._ensure_attached()
        with self._writer_scope() as connection:
            return [
                self._upsert_edge_connection(connection, edge) for edge in edge_list
            ]

    def record_consumes(
        self,
        job_id: str,
        task_id: str,
        artifact_ids: Iterable[str],
        *,
        meta: Optional[dict[str, Any]] = None,
    ) -> list[GraphEdge]:
        """Record consumes edges in one SQLite transaction (no file journal)."""
        edges = [
            make_graph_edge(
                job_id=job_id,
                type=GraphEdgeType.CONSUMES,
                from_kind=GraphNodeKind.TASK,
                from_id=task_id,
                to_kind=GraphNodeKind.ARTIFACT,
                to_id=artifact_id,
                meta=meta,
            )
            for artifact_id in dict.fromkeys(artifact_ids)
            if artifact_id
        ]
        return self.upsert_edges(edges)

    def reset_subgraph(
        self,
        job_id: str,
        task_ids: Iterable[str],
        *,
        include_descendants: bool = True,
        clear_failure_state: bool = False,
    ) -> ResetSubgraphResult:
        """Idempotent subgraph reset in a single SQLite transaction/batch.

        Unlike the file backend (per-task writes), all selected task clears,
        QUEUED/BLOCKED re-derivation, superseded artifact labeling, coordinator
        job reopen (RUNNING, cleared ``completed_at`` / ``cost_receipt``), and
        the canonical ``subgraph.reset`` event (including
        ``superseded_artifact_ids``) commit together so a busy/crash mid-reset
        cannot leave a partial subgraph.
        """
        self._ensure_attached()
        with self._writer_scope() as connection:
            return self._reset_subgraph_locked(
                connection, job_id, task_ids, include_descendants=include_descendants,
                clear_failure_state=clear_failure_state,
            )

    def _reset_subgraph_locked(
        self,
        connection: sqlite3.Connection,
        job_id: str,
        task_ids: Iterable[str],
        *,
        include_descendants: bool,
        clear_failure_state: bool = False,
    ) -> ResetSubgraphResult:
        selected = (
            self.consumer_closure(job_id, task_ids)
            if include_descendants
            else {task_id for task_id in task_ids if task_id}
        )
        if not selected:
            return ResetSubgraphResult([], [])
        tasks = self.list_tasks(job_id)
        task_map = {task.id: task for task in tasks}
        active = [
            task.id
            for task in tasks
            if task.id in selected and self.has_active_lease(task)
        ]
        if active:
            raise ActiveTaskLeaseError(active)

        cleared: list[Task] = []
        for task in tasks:
            if task.id not in selected:
                continue
            cleared_task = replace(
                task,
                status=TaskStatus.BLOCKED,
                attempts=0,
                generation=(task.generation or 0) + 1,
                lease_owner=None,
                lease_expires_at=None,
                lease_id=None,
                completed_at=None,
                updated_at=now_iso(),
                payload=(
                    __import__("puppetmaster.failure_policy", fromlist=["clear_failure_edge_state"])
                    .clear_failure_edge_state(task.payload)
                    if clear_failure_state else task.payload
                ),
            )
            task_map[task.id] = cleared_task
            cleared.append(cleared_task)

        finalized: list[Task] = []
        for task in cleared:
            current = task_map[task.id]
            if self.dependencies_complete(current, task_map=task_map):
                queued = replace(
                    current, status=TaskStatus.QUEUED, updated_at=now_iso()
                )
                task_map[task.id] = queued
                finalized.append(queued)
            else:
                finalized.append(current)

        # Prepare all copies before mutation while the writer lock is held.
        superseded_artifacts = [
            self._prepare_artifact_for_save(artifact)
            for artifact in self.prepare_superseded_artifacts(job_id, selected)
        ]
        superseded_ids = [artifact.id for artifact in superseded_artifacts]

        rows: list[tuple[Any, ...]] = []
        event_rows: list[tuple[Any, ...]] = []
        reconcile_rows: list[tuple[Task, set[str], list[GraphEdge]]] = []
        for task in finalized:
            payload = self._task_saved_payload(task)
            rows.append(
                (task.id, task.job_id, task.role, str(task.status), self._dumps(task))
            )
            event_rows.append((task.job_id, payload))
            desired_ids = {
                dependency_id for dependency_id in task.depends_on if dependency_id
            }
            depends_edges = [
                make_graph_edge(
                    job_id=task.job_id,
                    type=GraphEdgeType.DEPENDS_ON,
                    from_kind=GraphNodeKind.TASK,
                    from_id=task.id,
                    to_kind=GraphNodeKind.TASK,
                    to_id=dependency_id,
                )
                for dependency_id in task.depends_on
                if dependency_id
            ]
            reconcile_rows.append((task, desired_ids, depends_edges))

        artifact_rows: list[tuple[Any, ...]] = []
        artifact_event_rows: list[tuple[Any, ...]] = []
        for artifact in superseded_artifacts:
            artifact_rows.append(
                (
                    artifact.id,
                    artifact.job_id,
                    artifact.task_id,
                    str(artifact.type),
                    self._dumps(artifact),
                )
            )
            artifact_event_rows.append(
                (
                    artifact.job_id,
                    {
                        "artifact_id": artifact.id,
                        "task_id": artifact.task_id,
                        "type": str(artifact.type),
                        "confidence": artifact.confidence,
                        "sha256": artifact.sha256,
                    },
                )
            )

        connection.executemany(
            """
            INSERT INTO tasks(id, job_id, role, status, data)
            VALUES(?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
              job_id = excluded.job_id,
              role = excluded.role,
              status = excluded.status,
              data = excluded.data
            """,
            rows,
        )
        for event_job_id, payload in event_rows:
            self._emit(connection, event_job_id, "task.saved", payload)
        for task, desired_ids, depends_edges in reconcile_rows:
            self._reconcile_depends_on_edges_connection(
                connection, task, desired_ids, depends_edges
            )
        if artifact_rows:
            connection.executemany(
                """
                INSERT INTO artifacts(id, job_id, task_id, type, data)
                VALUES(?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                  job_id = excluded.job_id,
                  task_id = excluded.task_id,
                  type = excluded.type,
                  data = excluded.data
                """,
                artifact_rows,
            )
            for event_job_id, payload in artifact_event_rows:
                self._emit(connection, event_job_id, "artifact.saved", payload)
        self._emit(
            connection,
            job_id,
            "subgraph.reset",
            {
                "task_ids": sorted(selected),
                "reset_count": len(finalized),
                "superseded_artifact_ids": superseded_ids,
            },
        )
        row = connection.execute(
            "SELECT data FROM jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
        if row is not None:
            job = job_from_dict(json.loads(row["data"]))
            connection.execute(
                "UPDATE jobs SET data = ? WHERE id = ?",
                (self._dumps(self._reopened_job_after_reset(job)), job_id),
            )
        return ResetSubgraphResult(finalized, superseded_ids)

    def delete_edge(self, job_id: str, edge_id: str) -> bool:
        self._ensure_attached()
        with self._writer_scope() as connection:
            row = connection.execute(
                "SELECT id FROM graph_edges WHERE id = ? AND job_id = ?",
                (edge_id, job_id),
            ).fetchone()
            if row is None:
                return False
            connection.execute(
                "DELETE FROM graph_edges WHERE id = ? AND job_id = ?",
                (edge_id, job_id),
            )
            self._emit(
                connection,
                job_id,
                "edge.deleted",
                {"edge_id": edge_id},
            )
            return True

    def _reconcile_depends_on_edges_connection(
        self,
        connection: sqlite3.Connection,
        task: Task,
        desired_ids: set[str],
        depends_edges: list[GraphEdge],
    ) -> None:
        rows = connection.execute(
            """
            SELECT id, to_id FROM graph_edges
            WHERE job_id = ?
              AND type = ?
              AND from_id = ?
              AND from_kind = ?
              AND to_kind = ?
            """,
            (
                task.job_id,
                str(GraphEdgeType.DEPENDS_ON),
                task.id,
                str(GraphNodeKind.TASK),
                str(GraphNodeKind.TASK),
            ),
        ).fetchall()
        for row in rows:
            if row["to_id"] not in desired_ids:
                connection.execute(
                    "DELETE FROM graph_edges WHERE id = ?", (row["id"],)
                )
                self._emit(
                    connection,
                    task.job_id,
                    "edge.deleted",
                    {"edge_id": row["id"]},
                )
        for edge in depends_edges:
            self._upsert_edge_connection(connection, edge)

    def get_edge(self, job_id: str, edge_id: str) -> Optional[GraphEdge]:
        self._ensure_attached()
        row = self._one(
            "SELECT data FROM graph_edges WHERE id = ? AND job_id = ?",
            (edge_id, job_id),
        )
        if row is None:
            return None
        return graph_edge_from_dict(json.loads(row["data"]))

    def list_edges(
        self,
        job_id: str,
        *,
        edge_type: Optional[Union[GraphEdgeType, str]] = None,
        from_id: Optional[str] = None,
        to_id: Optional[str] = None,
        from_kind: Optional[Union[GraphNodeKind, str]] = None,
        to_kind: Optional[Union[GraphNodeKind, str]] = None,
    ) -> list[GraphEdge]:
        self._ensure_attached()
        clauses = ["job_id = ?"]
        params: list[Any] = [job_id]
        if edge_type is not None:
            clauses.append("type = ?")
            params.append(str(edge_type))
        if from_id is not None:
            clauses.append("from_id = ?")
            params.append(from_id)
        if to_id is not None:
            clauses.append("to_id = ?")
            params.append(to_id)
        if from_kind is not None:
            clauses.append("from_kind = ?")
            params.append(str(from_kind))
        if to_kind is not None:
            clauses.append("to_kind = ?")
            params.append(str(to_kind))
        where = " AND ".join(clauses)
        rows = self._all(
            f"SELECT data FROM graph_edges WHERE {where} ORDER BY id",
            tuple(params),
        )
        return [graph_edge_from_dict(json.loads(row["data"])) for row in rows]

    def ensure_graph_edges(self, job_id: str) -> None:
        """SQLite edges are migrated eagerly; no file-store lazy backfill."""
        return None

    def promote_memory(self, memory: MemoryRecord) -> None:
        normalized = _normalize_memory_statement(memory.statement)
        for existing in self.list_memory():
            if existing.get("scope") != memory.scope:
                continue
            if _normalize_memory_statement(str(existing.get("statement") or "")) == normalized:
                return
        self._ensure_attached()
        with self._writer_scope() as connection:
            connection.execute(
                """
                INSERT INTO memory(id, data)
                VALUES(?, ?)
                ON CONFLICT(id) DO UPDATE SET data = excluded.data
                """,
                (memory.id, self._dumps(memory)),
            )
        self._enforce_memory_cap(_MEMORY_CAP)

    def _delete_memory_record(self, memory_id: str) -> None:
        self._ensure_attached()
        with self._writer_scope() as connection:
            connection.execute("DELETE FROM memory WHERE id = ?", (memory_id,))

    def _enforce_memory_cap(self, cap: int) -> None:
        records = self.list_memory()
        if len(records) <= cap:
            return
        sorted_records = sorted(records, key=_memory_created_at_sort_key)
        for memory in sorted_records[: len(records) - cap]:
            memory_id = memory.get("id")
            if memory_id:
                self._delete_memory_record(str(memory_id))

    def prune_memory(
        self,
        *,
        scope: Optional[str] = None,
        older_than_days: Optional[int] = None,
    ) -> int:
        deleted = 0
        for memory in list(self.list_memory()):
            if scope is not None and memory.get("scope") != scope:
                continue
            if older_than_days is not None and not _memory_is_older_than_days(
                memory, older_than_days
            ):
                continue
            memory_id = memory.get("id")
            if not memory_id:
                continue
            self._delete_memory_record(str(memory_id))
            deleted += 1
        return deleted

    def promote_memories(self, records: Iterable[MemoryRecord]) -> None:
        memory_list = list(records)
        if not memory_list:
            return
        self._ensure_attached()
        rows = [(memory.id, self._dumps(memory)) for memory in memory_list]
        with self._writer_scope() as connection:
            connection.executemany(
                """
                INSERT INTO memory(id, data)
                VALUES(?, ?)
                ON CONFLICT(id) DO UPDATE SET data = excluded.data
                """,
                rows,
            )

    def get_job(self, job_id: str) -> Job:
        self._ensure_attached()
        row = self._one("SELECT data FROM jobs WHERE id = ?", (job_id,))
        if row is None:
            raise FileNotFoundError(f"job not found: {job_id}")
        return job_from_dict(json.loads(row["data"]))

    def get_task_by_id(self, task_id: str) -> Task:
        self._ensure_attached()
        row = self._one("SELECT data FROM tasks WHERE id = ?", (task_id,))
        if row is None:
            raise FileNotFoundError(f"task not found: {task_id}")
        return task_from_dict(json.loads(row["data"]))

    def list_jobs(self) -> list[Job]:
        if not self.db_path.exists():
            return []
        self._ensure_attached()
        return [
            job_from_dict(json.loads(row["data"]))
            for row in self._all("SELECT data FROM jobs ORDER BY id")
        ]

    def recent_jobs(self, limit: int) -> list[Job]:
        # The dashboard index shows 50; decode only those, not every job ever run.
        if not self.db_path.exists():
            return []
        self._ensure_attached()
        return [
            job_from_dict(json.loads(row["data"]))
            for row in self._all(
                "SELECT data FROM jobs "
                "ORDER BY json_extract(data, '$.created_at') DESC, id DESC LIMIT ?",
                (max(0, int(limit)),),
            )
        ]

    def latest_job(self) -> Optional[Job]:
        self._ensure_attached()
        # Sort by the embedded created_at on the SQLite side and only
        # deserialize the single newest row, instead of loading and decoding
        # every job just to take a max().
        row = self._one(
            "SELECT data FROM jobs "
            "ORDER BY json_extract(data, '$.created_at') DESC, id DESC "
            "LIMIT 1"
        )
        if row is None:
            return None
        return job_from_dict(json.loads(row["data"]))

    def list_tasks(self, job_id: str) -> list[Task]:
        self._ensure_attached()
        return [
            task_from_dict(json.loads(row["data"]))
            for row in self._all(
                "SELECT data FROM tasks WHERE job_id = ? ORDER BY id",
                (job_id,),
            )
        ]

    def list_tasks_for_jobs(self, job_ids: Iterable[str]) -> list[Task]:
        ids = list(dict.fromkeys(job_ids))
        if not ids:
            return []
        self._ensure_attached()
        tasks: list[Task] = []
        for chunk in _chunked(ids):
            placeholders = ",".join("?" for _ in chunk)
            rows = self._all(
                f"SELECT data FROM tasks WHERE job_id IN ({placeholders}) ORDER BY job_id, id",
                tuple(chunk),
            )
            tasks.extend(task_from_dict(json.loads(row["data"])) for row in rows)
        return tasks

    def list_artifacts(self, job_id: str) -> list[Artifact]:
        self._ensure_attached()
        # The row order is the order of the first save: an update keeps its row.
        return [
            artifact_from_dict(json.loads(row["data"]))
            for row in self._all(
                "SELECT data FROM artifacts WHERE job_id = ? ORDER BY rowid",
                (job_id,),
            )
        ]

    def list_artifacts_for_jobs(self, job_ids: Iterable[str]) -> list[Artifact]:
        ids = list(dict.fromkeys(job_ids))
        if not ids:
            return []
        self._ensure_attached()
        artifacts: list[Artifact] = []
        for chunk in _chunked(ids):
            placeholders = ",".join("?" for _ in chunk)
            rows = self._all(
                f"SELECT data FROM artifacts WHERE job_id IN ({placeholders}) ORDER BY job_id, rowid",
                tuple(chunk),
            )
            artifacts.extend(artifact_from_dict(json.loads(row["data"])) for row in rows)
        return artifacts

    def get_artifact_job_id(self, artifact_id: str) -> Optional[str]:
        self._ensure_attached()
        row = self._one("SELECT job_id FROM artifacts WHERE id = ?", (artifact_id,))
        if row is None:
            return None
        return str(row["job_id"])

    def count_artifacts(self, job_id: str) -> int:
        self._ensure_attached()
        row = self._one(
            "SELECT COUNT(*) AS n FROM artifacts WHERE job_id = ?",
            (job_id,),
        )
        return int(row["n"]) if row is not None else 0

    def get_artifacts_by_ids(
        self, job_id: str, artifact_ids: "Iterable[str]"
    ) -> dict[str, Artifact]:
        unique_ids = [aid for aid in dict.fromkeys(artifact_ids) if aid]
        if not unique_ids:
            return {}
        self._ensure_attached()
        out: dict[str, Artifact] = {}
        for chunk in _chunked(unique_ids):
            placeholders = ",".join("?" for _ in chunk)
            rows = self._all(
                f"SELECT data FROM artifacts WHERE job_id = ? AND id IN ({placeholders})",
                (job_id, *chunk),
            )
            for row in rows:
                artifact = artifact_from_dict(json.loads(row["data"]))
                out[artifact.id] = artifact
        return out

    def list_artifacts_by_type(
        self, artifact_type: str, job_ids: Optional[Iterable[str]] = None
    ) -> list[Artifact]:
        self._ensure_attached()
        if job_ids is not None:
            ids = list(dict.fromkeys(job_ids))
            if not ids:
                return []
            artifacts: list[Artifact] = []
            for chunk in _chunked(ids):
                placeholders = ",".join("?" for _ in chunk)
                rows = self._all(
                    f"SELECT data FROM artifacts WHERE type = ? AND job_id IN ({placeholders}) ORDER BY rowid",
                    (artifact_type, *chunk),
                )
                artifacts.extend(
                    artifact_from_dict(json.loads(row["data"])) for row in rows
                )
            return artifacts
        else:
            rows = self._all(
                "SELECT data FROM artifacts WHERE type = ? ORDER BY rowid",
                (artifact_type,),
            )
        return [artifact_from_dict(json.loads(row["data"])) for row in rows]

    def list_memory(self) -> list[dict[str, Any]]:
        self._ensure_attached()
        return [
            json.loads(row["data"])
            for row in self._all("SELECT data FROM memory ORDER BY id")
        ]

    def retrieve_memory(
        self,
        query: str,
        limit: int = 5,
        scope: Optional[str] = None,
        adapter: Optional[str] = None,
        role: Optional[str] = None,
        topic: Optional[str] = None,
        max_age_days: Optional[int] = None,
        min_overlap: float = 0.0,
    ) -> list[dict[str, Any]]:
        self._ensure_attached()
        terms = _memory_query_terms(query)
        filter_clauses: list[str] = []
        term_clauses: list[str] = []
        params: list[Any] = []
        for column, value in (
            ("scope", scope),
            ("adapter", adapter),
            ("role", role),
            ("topic", topic),
        ):
            if value is not None:
                filter_clauses.append(f"json_extract(data, '$.{column}') = ?")
                params.append(value)
        if terms:
            # One EXISTS over a JSON array of the terms, not one OR clause per
            # term: SQLite caps expression depth at 1000, so a long goal made
            # the whole job launch fail.
            term_clauses.append(
                "EXISTS (SELECT 1 FROM json_each(?) AS term "
                "WHERE instr(lower(memory.data), term.value) > 0)"
            )
            params.append(json.dumps(sorted(terms)))
        clauses = list(filter_clauses) + term_clauses
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self._all(
            f"SELECT data FROM memory{where} ORDER BY id", tuple(params)
        )
        scored = []
        for row in rows:
            memory = json.loads(row["data"])
            if not _memory_within_max_age(memory, max_age_days):
                continue
            score, confidence, created_at_key, overlap = _memory_retrieval_score(memory, terms)
            if terms and min_overlap > 0 and overlap < min_overlap:
                continue
            scored.append((score, confidence, created_at_key, memory))
        from puppetmaster.mmr import finalize_memory_retrieval

        return finalize_memory_retrieval(scored, terms, limit)

    def delete_job(self, job_id: str) -> None:
        self._ensure_attached()
        # Validate the path BEFORE touching SQL so an unsafe id (blank/relative/
        # absolute) can neither wipe rows nor rglob-unlink outside the jobs tree.
        job_dir = self._assert_safe_job_dir(job_id)
        with self._writer_scope() as connection:
            for table in ["budget_reservations", "completions", "usage_observations", "execution_attempts", "events", "artifacts", "runs", "tasks", "graph_edges"]:
                connection.execute(f"DELETE FROM {table} WHERE job_id = ?", (job_id,))
            connection.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
        if job_dir.exists():
            for path in sorted(job_dir.rglob("*"), reverse=True):
                if path.is_file():
                    path.unlink()
                elif path.is_dir():
                    path.rmdir()
            job_dir.rmdir()

    def schema_status(self) -> dict[str, str]:
        from contextlib import closing
        with closing(self._connect_readonly()) as connection:
            row = connection.execute(
                "SELECT CASE WHEN typeof(value)='text' AND length(CAST(value AS BLOB))<=20 THEN value END AS value FROM metadata WHERE key = 'schema_version'"
            ).fetchone()
            journal = (connection.source_journal_mode,)
            busy_timeout = connection.execute("PRAGMA busy_timeout").fetchone()
            foreign_keys = connection.execute("PRAGMA foreign_keys").fetchone()
            synchronous = connection.execute("PRAGMA synchronous").fetchone()
        status = {
            "schema_version": row["value"] if row else "unknown",
            "expected_schema_version": str(self.schema_version),
            "journal_mode": str(journal[0]) if journal else "unknown",
            "busy_timeout": str(busy_timeout[0]) if busy_timeout else "unknown",
            "foreign_keys": str(foreign_keys[0]) if foreign_keys else "unknown",
            "synchronous": str(synchronous[0]) if synchronous else "unknown",
            "expected_busy_timeout": str(self.busy_timeout_ms),
            "expected_foreign_keys": "1",
            "expected_synchronous": str(self._synchronous_pragma_value()),
        }
        # Integrity is a separate read-only probe so a locked/corrupt store still
        # reports through doctor/schema_status without raising.
        status.update(self.integrity_status())
        return status

    def integrity_status(self) -> dict[str, str]:
        """Bounded read-only ``PRAGMA quick_check``; never creates or migrates.

        Returns ``integrity_status`` of ``ok`` / ``warn`` / ``unavailable`` plus
        the raw ``quick_check`` text. Locked, missing, and corrupt stores yield
        a dict — they do not raise.
        """
        if not self.db_path.exists():
            return {
                "integrity_status": "unavailable",
                "quick_check": "missing",
                "check_kind": "quick_check",
            }
        connection: Optional[sqlite3.Connection] = None
        try:
            connection = self._connect_readonly()
            rows = connection.execute("PRAGMA quick_check").fetchmany(
                _QUICK_CHECK_ROW_LIMIT
            )
        except sqlite3.OperationalError as exc:
            message = str(exc).strip() or type(exc).__name__
            lowered = message.lower()
            if "locked" in lowered or "busy" in lowered:
                detail = f"locked: {message}"
            else:
                detail = message
            return {
                "integrity_status": "unavailable",
                "quick_check": detail[:_QUICK_CHECK_DETAIL_CHARS],
                "check_kind": "quick_check",
            }
        except (sqlite3.Error, OSError) as exc:
            message = str(exc).strip() or type(exc).__name__
            return {
                "integrity_status": "warn",
                "quick_check": message[:_QUICK_CHECK_DETAIL_CHARS],
                "check_kind": "quick_check",
            }
        finally:
            if connection is not None:
                connection.close()

        if not rows:
            return {
                "integrity_status": "warn",
                "quick_check": "empty",
                "check_kind": "quick_check",
            }
        parts = [str(row[0]) for row in rows if row and row[0] is not None]
        detail = "; ".join(parts) if parts else "unknown"
        if len(detail) > _QUICK_CHECK_DETAIL_CHARS:
            detail = detail[: _QUICK_CHECK_DETAIL_CHARS - 3] + "..."
        healthy = len(parts) == 1 and parts[0].lower() == "ok"
        return {
            "integrity_status": "ok" if healthy else "warn",
            "quick_check": detail,
            "check_kind": "quick_check",
        }

    def _live_wal_sidecars(self) -> bool:
        return all(Path(f"{self.db_path}{suffix}").is_file() for suffix in ("-wal", "-shm"))

    def _connect_attach(self) -> sqlite3.Connection:
        """Open the existing DB read-write without creating it or setting
        journal_mode; the supervisor owns both."""
        connection = sqlite3.connect(
            f"{self.db_path.resolve().as_uri()}?mode=rw",
            uri=True,
            timeout=self.busy_timeout_ms / 1000.0,
        )
        try:
            connection.row_factory = sqlite3.Row
            connection.execute(f"PRAGMA busy_timeout = {int(self.busy_timeout_ms)}")
        except Exception:
            connection.close()
            raise
        return connection

    def _connect_readonly(self, *, attach_binding=False, attach_deadline=None) -> sqlite3.Connection:
        """Open the DB read-only without applying write-side durability PRAGMAs."""
        from puppetmaster.readonly import connect
        timeout = self.busy_timeout_ms / 1000.0
        # Spend attach's write-contention budget in one fenced helper. A proven
        # write can outlast one busy timeout; rebinding here would lose history.
        connection = connect(self, timeout=timeout, attach_binding=attach_binding,
                             attach_deadline=attach_deadline)
        try:
            connection.execute(f"PRAGMA busy_timeout = {int(self.busy_timeout_ms)}")
        except Exception:
            connection.close()
            raise
        return connection

    def backup_to(
        self,
        destination: "Union[Path, str]",
        *,
        confine_under: "Optional[Union[Path, str]]" = None,
    ) -> Path:
        """Opt-in consistent local backup of ``state.sqlite3`` (WAL-aware).

        Uses the sqlite3 online backup API so WAL frames are included. Never
        overwrites an existing destination. Paths must resolve under
        ``confine_under`` (default: ``{state_root}/backups``). Relative
        destinations are resolved inside that confine root.
        """
        confine_root = Path(confine_under) if confine_under is not None else (
            self.root / "backups"
        )
        try:
            confine_resolved = confine_root.expanduser().resolve()
        except OSError as exc:
            raise SqliteBackupError(
                f"refusing backup: unresolvable confine root {confine_root!s}: {exc}"
            ) from exc

        dest = Path(destination).expanduser()
        if not dest.is_absolute():
            dest = confine_resolved / dest
        try:
            dest_resolved = dest.resolve()
        except OSError as exc:
            raise SqliteBackupError(
                f"refusing backup: unresolvable destination {dest!s}: {exc}"
            ) from exc

        if not self._path_is_under(dest_resolved, confine_resolved):
            raise SqliteBackupError(
                f"refusing backup: destination escapes confine root "
                f"{confine_resolved}: {dest_resolved}"
            )
        if dest_resolved.exists():
            raise SqliteBackupError(
                f"refusing backup: destination already exists: {dest_resolved}"
            )
        if not self.db_path.exists():
            raise SqliteBackupError(
                f"refusing backup: source database missing: {self.db_path}"
            )
        try:
            source_resolved = self.db_path.resolve()
        except OSError as exc:
            raise SqliteBackupError(
                f"refusing backup: unresolvable source {self.db_path!s}: {exc}"
            ) from exc
        if dest_resolved == source_resolved:
            raise SqliteBackupError(
                f"refusing backup: destination is the live database: {dest_resolved}"
            )

        mkdir_private(dest_resolved.parent)
        source: Optional[sqlite3.Connection] = None
        target: Optional[sqlite3.Connection] = None
        try:
            source = sqlite3.connect(
                source_resolved, timeout=self.busy_timeout_ms / 1000.0
            )
            target = sqlite3.connect(dest_resolved)
            source.backup(target)
        except (sqlite3.Error, OSError) as exc:
            if dest_resolved.exists():
                try:
                    dest_resolved.unlink()
                except OSError:
                    pass
            raise SqliteBackupError(f"backup failed: {exc}") from exc
        finally:
            if target is not None:
                target.close()
            if source is not None:
                source.close()
        chmod_private_file(dest_resolved)
        return dest_resolved

    @staticmethod
    def _path_is_under(path: Path, root: Path) -> bool:
        """True when ``path`` is ``root`` or a descendant (Python 3.9-safe)."""
        if path == root:
            return True
        return root in path.parents

    def _synchronous_pragma_value(self) -> int:
        """Map the named synchronous policy to SQLite's integer PRAGMA value."""
        mapping = {"OFF": 0, "NORMAL": 1, "FULL": 2, "EXTRA": 3}
        return mapping[self.synchronous_policy.upper()]

    def emit(self, job_id: str, event: str, payload: dict[str, Any]) -> None:
        self._ensure_attached()
        with self._writer_scope() as connection:
            connection.execute(
                "INSERT INTO events(job_id, at, event, payload) VALUES(?, ?, ?, ?)",
                (job_id, now_iso(), event, json.dumps(payload, sort_keys=True)),
            )

    def read_events(self, job_id: str) -> list[dict[str, Any]]:
        return self.read_events_since(job_id, since=0)

    def read_events_since(
        self, job_id: str, since: int = 0
    ) -> list[dict[str, Any]]:
        self._ensure_attached()
        return [
            {
                "id": int(row["id"]),
                "at": row["at"],
                "event": row["event"],
                "payload": json.loads(row["payload"]),
            }
            for row in self._all(
                "SELECT id, at, event, payload FROM events "
                "WHERE job_id = ? AND id > ? ORDER BY id",
                (job_id, int(since)),
            )
        ]

    def event_cursor(self, job_id: str) -> int:
        self._ensure_attached()
        row = self._one(
            "SELECT COALESCE(MAX(id), 0) AS cursor FROM events WHERE job_id = ?",
            (job_id,),
        )
        return int(row["cursor"]) if row is not None else 0

    def _one(self, query: str, params: tuple[Any, ...] = ()) -> Optional[sqlite3.Row]:
        with self._session() as connection:
            return connection.execute(query, params).fetchone()

    def _all(self, query: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self._session() as connection:
            return list(connection.execute(query, params).fetchall())

    def _ensure_job_dirs(self, job_id: str) -> None:
        for directory in [
            self.job_dir(job_id),
            self.job_dir(job_id) / "summaries",
        ]:
            mkdir_private(directory)

    @staticmethod
    def _dumps(value: Any) -> str:
        from puppetmaster.store import _prepare_for_persistence

        return json.dumps(to_jsonable(_prepare_for_persistence(value)), indent=2, sort_keys=True)
