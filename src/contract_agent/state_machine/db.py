"""SQLite (WAL) connection pool and ACID transaction primitives."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

_SCHEMA_PATH = Path(__file__).with_name("schema.sql")


class SQLiteDatabase:
    """Thread-safe SQLite database wrapper configured for WAL + ACID durability.

    Each thread lazily opens its own ``sqlite3.Connection`` with ``isolation_level=None``
    (explicit transaction control) and executes write transactions using
    ``BEGIN IMMEDIATE`` so concurrent writers queue cleanly via ``busy_timeout``
    instead of hitting SQLite read-to-write upgrade deadlocks.
    """

    def __init__(
        self,
        db_path: str | Path,
        *,
        busy_timeout_ms: int = 5000,
        synchronous: str = "FULL",
    ) -> None:
        if synchronous not in {"FULL", "NORMAL", "EXTRA"}:
            raise ValueError(f"Unsupported SQLite synchronous mode: {synchronous}")
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.busy_timeout_ms = busy_timeout_ms
        self.synchronous = synchronous
        self._local = threading.local()
        self._connections_lock = threading.Lock()
        self._connections: set[sqlite3.Connection] = set()
        self._initialized = False
        self._init_lock = threading.Lock()
        self.initialize()

    def _open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=self.busy_timeout_ms / 1000.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {int(self.busy_timeout_ms)}")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(f"PRAGMA synchronous = {self.synchronous}")
        with self._connections_lock:
            self._connections.add(conn)
        return conn

    def get_connection(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._open_connection()
            self._local.conn = conn
        return conn

    def initialize(self) -> None:
        """Enable WAL mode and apply DDL schema idempotently."""
        with self._init_lock:
            if self._initialized:
                return
            conn = self.get_connection()
            journal_mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
            if str(journal_mode).lower() != "wal":
                raise RuntimeError(
                    f"Failed to enable SQLite WAL mode (got '{journal_mode}')"
                )
            schema_sql = _SCHEMA_PATH.read_text(encoding="utf-8")
            conn.executescript(schema_sql)
            # executescript resets implicit state; re-assert connection PRAGMAs.
            conn.execute(f"PRAGMA busy_timeout = {int(self.busy_timeout_ms)}")
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute(f"PRAGMA synchronous = {self.synchronous}")
            self._initialized = True

    def get_pragmas(self) -> dict[str, str | int]:
        """Inspect active SQLite PRAGMA settings for diagnostics and tests."""
        conn = self.get_connection()
        return {
            "journal_mode": str(conn.execute("PRAGMA journal_mode").fetchone()[0]),
            "synchronous": int(conn.execute("PRAGMA synchronous").fetchone()[0]),
            "foreign_keys": int(conn.execute("PRAGMA foreign_keys").fetchone()[0]),
            "busy_timeout": int(conn.execute("PRAGMA busy_timeout").fetchone()[0]),
        }

    @contextmanager
    def immediate_transaction(self) -> Iterator[sqlite3.Connection]:
        """Run a serializable write transaction using ``BEGIN IMMEDIATE``.

        If the caller explicitly commits inside the block (for example, to persist
        a ``STALE_WRITE_REJECTED`` audit event before raising ``StaleEpochError``),
        the context manager respects ``conn.in_transaction`` and does not roll back
        the already-committed audit row.
        """
        conn = self.get_connection()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        else:
            if conn.in_transaction:
                conn.execute("COMMIT")

    @contextmanager
    def read_snapshot(self) -> Iterator[sqlite3.Connection]:
        """Run a consistent read-only snapshot under WAL without blocking writers."""
        conn = self.get_connection()
        conn.execute("BEGIN DEFERRED")
        try:
            yield conn
        finally:
            if conn.in_transaction:
                conn.execute("ROLLBACK")

    def close(self) -> None:
        """Close all thread-local connections held by this database instance."""
        with self._connections_lock:
            conns = list(self._connections)
            self._connections.clear()
        for conn in conns:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        if hasattr(self._local, "conn"):
            delattr(self._local, "conn")

    def __enter__(self) -> SQLiteDatabase:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()
