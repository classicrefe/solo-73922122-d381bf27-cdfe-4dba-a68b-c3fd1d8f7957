"""SQLite access layer: schema, connections, transactions, revision bumps."""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from typing import Iterator

DB_PATH = os.environ.get(
    "KILN_DB_PATH",
    os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "kiln.db"),
)

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pieces (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    seq             INTEGER NOT NULL UNIQUE,
    name            TEXT    NOT NULL,
    kiln_slots      INTEGER NOT NULL,
    weight_g        INTEGER NOT NULL,
    curve           TEXT    NOT NULL,
    glaze_group     TEXT    NOT NULL,
    due_date        TEXT    NOT NULL,
    locked          INTEGER NOT NULL DEFAULT 0,
    locked_plan_id  INTEGER,
    created_at      TEXT    NOT NULL DEFAULT (datetime('now')),
    updated_at      TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS firings (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    seq             INTEGER NOT NULL UNIQUE,
    unload_date     TEXT    NOT NULL,
    lower_slots     INTEGER NOT NULL,
    lower_load_g    INTEGER NOT NULL,
    upper_slots     INTEGER NOT NULL,
    upper_load_g    INTEGER NOT NULL,
    locked          INTEGER NOT NULL DEFAULT 0,
    locked_plan_id  INTEGER,
    created_at      TEXT    NOT NULL DEFAULT (datetime('now')),
    updated_at      TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS plans (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    source_revision  INTEGER NOT NULL,
    status           TEXT    NOT NULL
                     CHECK (status IN ('draft', 'stale', 'superseded', 'confirmed')),
    payload          TEXT    NOT NULL,
    created_at       TEXT    NOT NULL DEFAULT (datetime('now')),
    confirmed_at     TEXT
);
"""


def connect(path: str | None = None) -> sqlite3.Connection:
    path = path or DB_PATH
    if path != ":memory:":
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    # FastAPI runs sync dependencies and endpoints on the threadpool, possibly
    # on different threads. Each request owns its connection and never uses it
    # concurrently, so cross-thread use is safe when writes are serialized by
    # the IMMEDIATE transactions below.
    conn = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    if path != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db(path: str | None = None) -> None:
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
        conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('revision', '0')")
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', '1')"
        )
    finally:
        conn.close()


@contextmanager
def write_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """BEGIN IMMEDIATE serializes all writers at the SQLite level.

    Any exception rolls the whole unit back, so a failed edit/plan/confirm can
    never leave a partially written schedule or a half-applied lock.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


@contextmanager
def read_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN")
    try:
        yield conn
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def get_revision(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM meta WHERE key = 'revision'").fetchone()
    return int(row["value"]) if row else 0


def bump_revision(conn: sqlite3.Connection) -> int:
    conn.execute("UPDATE meta SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT) WHERE key = 'revision'")
    return get_revision(conn)


def invalidate_open_plans(conn: sqlite3.Connection) -> None:
    """An edit to any piece/firing invalidates every still-open draft."""
    conn.execute("UPDATE plans SET status = 'stale' WHERE status = 'draft'")
