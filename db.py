"""Embedded SQLite (WAL) telemetry, session history, and settings store."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_DB_PATH = SCRIPT_DIR / "telemetry.db"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class TelemetryDB:
    """Thread-safe SQLite wrapper for local-first OCI retry telemetry."""

    def __init__(self, db_path: Path = DEFAULT_DB_PATH) -> None:
        self.db_path = db_path
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at TEXT NOT NULL,
                    ended_at TEXT,
                    mode TEXT NOT NULL,
                    region TEXT NOT NULL,
                    shape TEXT NOT NULL,
                    ocpus REAL NOT NULL,
                    memory_gb REAL NOT NULL,
                    interval_seconds INTEGER NOT NULL,
                    status TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS attempts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id INTEGER NOT NULL,
                    attempt_num INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    availability_domain TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    http_status INTEGER,
                    latency_ms REAL NOT NULL,
                    message TEXT NOT NULL,
                    FOREIGN KEY(session_id) REFERENCES sessions(id)
                );

                CREATE INDEX IF NOT EXISTS idx_attempts_created_at
                    ON attempts(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_attempts_outcome
                    ON attempts(outcome);

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )

    def start_session(
        self,
        mode: str,
        region: str,
        shape: str,
        ocpus: float,
        memory_gb: float,
        interval_seconds: int,
    ) -> int:
        """Create a new retry session row and return its ID."""
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO sessions
                    (started_at, mode, region, shape, ocpus, memory_gb, interval_seconds, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'running')
                """,
                (_utc_now_iso(), mode, region, shape, ocpus, memory_gb, interval_seconds),
            )
            return int(cur.lastrowid or 0)

    def end_session(self, session_id: int, status: str) -> None:
        """Mark a session as completed/stopped/allotted."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE sessions SET ended_at = ?, status = ? WHERE id = ?",
                (_utc_now_iso(), status, session_id),
            )

    def record_attempt(
        self,
        session_id: int,
        attempt_num: int,
        availability_domain: str,
        outcome: str,
        http_status: int | None,
        latency_ms: float,
        message: str,
    ) -> None:
        """Persist a single launch attempt with latency and outcome."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO attempts
                    (session_id, attempt_num, created_at, availability_domain, outcome,
                     http_status, latency_ms, message)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    attempt_num,
                    _utc_now_iso(),
                    availability_domain,
                    outcome,
                    http_status,
                    round(latency_ms, 2),
                    message[:500],
                ),
            )

    def get_analytics(self, recent_limit: int = 30) -> dict[str, Any]:
        """Return lifetime aggregates, outcome breakdown, and recent latency series."""
        with self._connect() as conn:
            totals = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_attempts,
                    COALESCE(AVG(latency_ms), 0.0) AS avg_latency_ms,
                    COALESCE(MIN(latency_ms), 0.0) AS min_latency_ms,
                    COALESCE(MAX(latency_ms), 0.0) AS max_latency_ms
                FROM attempts
                """
            ).fetchone()

            outcome_rows = conn.execute(
                "SELECT outcome, COUNT(*) AS cnt FROM attempts GROUP BY outcome"
            ).fetchall()
            outcomes = {str(r["outcome"]): int(r["cnt"]) for r in outcome_rows}

            recent_rows = conn.execute(
                """
                SELECT attempt_num, created_at, outcome, http_status, latency_ms
                FROM attempts
                ORDER BY id DESC
                LIMIT ?
                """,
                (recent_limit,),
            ).fetchall()

            session_count_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM sessions"
            ).fetchone()

        recent = [
            {
                "attempt_num": int(r["attempt_num"]),
                "created_at": str(r["created_at"]),
                "outcome": str(r["outcome"]),
                "http_status": r["http_status"],
                "latency_ms": float(r["latency_ms"]),
            }
            for r in reversed(recent_rows)
        ]

        total_attempts = int(totals["total_attempts"]) if totals else 0
        rate_limited = outcomes.get("rate_limited", 0)
        rate_limit_pct = (
            round((rate_limited / total_attempts) * 100.0, 1)
            if total_attempts > 0
            else 0.0
        )

        return {
            "total_attempts": total_attempts,
            "total_sessions": int(session_count_row["cnt"]) if session_count_row else 0,
            "avg_latency_ms": round(float(totals["avg_latency_ms"]), 1) if totals else 0.0,
            "min_latency_ms": round(float(totals["min_latency_ms"]), 1) if totals else 0.0,
            "max_latency_ms": round(float(totals["max_latency_ms"]), 1) if totals else 0.0,
            "rate_limit_pct": rate_limit_pct,
            "outcomes": outcomes,
            "recent_latencies": recent,
        }

    def get_settings(self) -> dict[str, Any]:
        """Return persisted runtime settings merged with defaults."""
        defaults: dict[str, Any] = {
            "interval_seconds": 120,
            "shape": "VM.Standard.A1.Flex",
            "os_version": "latest",
            "ocpus": 2.0,
            "memory_gb": 12.0,
            "boot_gb": 50,
        }
        with self._connect() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
        for row in rows:
            key = str(row["key"])
            val = str(row["value"])
            if key in {"interval_seconds", "boot_gb"}:
                try:
                    defaults[key] = int(float(val))
                except ValueError:
                    pass
            elif key in {"ocpus", "memory_gb"}:
                try:
                    defaults[key] = float(val)
                except ValueError:
                    pass
            elif key in {"shape", "os_version"}:
                defaults[key] = val
        return defaults

    def save_settings(self, updates: dict[str, Any]) -> dict[str, Any]:
        """Persist validated settings key/value pairs."""
        now = _utc_now_iso()
        with self._connect() as conn:
            for key, val in updates.items():
                conn.execute(
                    """
                    INSERT INTO settings (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = excluded.updated_at
                    """,
                    (key, str(val), now),
                )
        return self.get_settings()
