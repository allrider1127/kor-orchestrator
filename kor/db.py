"""
KOR-Orchestrator — Module 1: SQLite Job Queue (WAL mode, user-space)

Schema
------
jobs(
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT    NOT NULL,
    command     TEXT    NOT NULL,
    workdir     TEXT    NOT NULL DEFAULT '.',
    mode        TEXT    NOT NULL DEFAULT 'alert',   -- 'shutdown' | 'alert'
    status      TEXT    NOT NULL DEFAULT 'pending', -- pending | running | done | failed | killed
    pgid        INTEGER,                             -- process group id when running
    exit_code   INTEGER,
    added_at    REAL    NOT NULL,                    -- Unix epoch float
    started_at  REAL,
    finished_at REAL,
    log_path    TEXT
)
"""
import sqlite3
import time
from pathlib import Path
from typing import Optional

from .constants import DB_PATH, LOG_DIR, KOR_HOME

# ─── Ensure user-space directories exist ──────────────────────────────────
KOR_HOME.mkdir(parents=True, exist_ok=True)
LOG_DIR.mkdir(parents=True, exist_ok=True)


# ──────────────────────────────────────────────────────────────────────────
# Low-level connection factory
# ──────────────────────────────────────────────────────────────────────────

def _connect() -> sqlite3.Connection:
    """Return a WAL-mode connection with row_factory."""
    conn = sqlite3.connect(str(DB_PATH), timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    """Create tables if they don't exist. Safe to call at startup."""
    with _connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS jobs (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                name        TEXT    NOT NULL,
                command     TEXT    NOT NULL,
                workdir     TEXT    NOT NULL DEFAULT '.',
                mode        TEXT    NOT NULL DEFAULT 'alert',
                status      TEXT    NOT NULL DEFAULT 'pending',
                pgid        INTEGER,
                exit_code   INTEGER,
                added_at    REAL    NOT NULL,
                started_at  REAL,
                finished_at REAL,
                log_path    TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS telemetry_events (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id      INTEGER REFERENCES jobs(id),
                ts          REAL    NOT NULL,
                event_type  TEXT    NOT NULL,  -- 'thermal_stop' | 'thermal_resume' | 'fatal_token' | 'info'
                detail      TEXT
            )
        """)
        conn.commit()


# ──────────────────────────────────────────────────────────────────────────
# Job CRUD
# ──────────────────────────────────────────────────────────────────────────

def enqueue_job(name: str, command: str, workdir: str = ".", mode: str = "alert") -> int:
    """Insert a new pending job. Returns the new job id."""
    with _connect() as conn:
        cur = conn.execute(
            "INSERT INTO jobs (name, command, workdir, mode, added_at) VALUES (?,?,?,?,?)",
            (name, command, workdir, mode, time.time()),
        )
        conn.commit()
        return cur.lastrowid


def get_next_pending() -> Optional[sqlite3.Row]:
    """Fetch the oldest pending job (FIFO). Returns None if queue is empty."""
    with _connect() as conn:
        return conn.execute(
            "SELECT * FROM jobs WHERE status='pending' ORDER BY id ASC LIMIT 1"
        ).fetchone()


def get_job(job_id: int) -> Optional[sqlite3.Row]:
    with _connect() as conn:
        return conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()


def list_jobs(status: Optional[str] = None) -> list:
    with _connect() as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE status=? ORDER BY id DESC", (status,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM jobs ORDER BY id DESC").fetchall()
        return [dict(r) for r in rows]


def mark_running(job_id: int, pgid: int, log_path: str) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE jobs SET status='running', pgid=?, log_path=?, started_at=? WHERE id=?",
            (pgid, log_path, time.time(), job_id),
        )
        conn.commit()


def mark_done(job_id: int, exit_code: int) -> None:
    _set_terminal(job_id, "done", exit_code)


def mark_failed(job_id: int, exit_code: int) -> None:
    _set_terminal(job_id, "failed", exit_code)


def mark_killed(job_id: int) -> None:
    _set_terminal(job_id, "killed", -9)


def _set_terminal(job_id: int, status: str, exit_code: int) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE jobs SET status=?, exit_code=?, finished_at=? WHERE id=?",
            (status, exit_code, time.time(), job_id),
        )
        conn.commit()


def delete_job(job_id: int) -> bool:
    with _connect() as conn:
        cur = conn.execute("DELETE FROM jobs WHERE id=? AND status='pending'", (job_id,))
        conn.commit()
        return cur.rowcount > 0


def log_telemetry(job_id: Optional[int], event_type: str, detail: str) -> None:
    with _connect() as conn:
        conn.execute(
            "INSERT INTO telemetry_events (job_id, ts, event_type, detail) VALUES (?,?,?,?)",
            (job_id, time.time(), event_type, detail),
        )
        conn.commit()
