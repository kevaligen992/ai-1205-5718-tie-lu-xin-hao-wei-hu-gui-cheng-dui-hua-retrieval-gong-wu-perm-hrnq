"""SQLite WAL registry for signed issuance documents keyed by stable query identity."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from ..core.signal_db import open_wal_sqlite


def init_issuance_schema(conn: sqlite3.Connection) -> None:
    """Create the issuance record table (one row per signing of a query_id)."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS issuance_records (
            issuance_id TEXT PRIMARY KEY,
            query_id TEXT NOT NULL,
            seq INTEGER NOT NULL,
            session_id TEXT NOT NULL,
            operator_id TEXT NOT NULL,
            recorded_at_utc TEXT NOT NULL,
            issuance_status TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            UNIQUE(query_id, seq)
        );

        CREATE INDEX IF NOT EXISTS idx_issuance_query_seq
            ON issuance_records(query_id, seq ASC);
        """
    )


def insert_issuance(db_path: Path, payload: dict[str, Any]) -> None:
    """Atomically persist one issuance verdict document."""
    conn = open_wal_sqlite(db_path)
    try:
        init_issuance_schema(conn)
        conn.execute("BEGIN IMMEDIATE;")
        conn.execute(
            """
            INSERT INTO issuance_records (
                issuance_id, query_id, seq, session_id, operator_id,
                recorded_at_utc, issuance_status, payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload["issuance_id"],
                payload["query_id"],
                int(payload["seq"]),
                payload["session_id"],
                payload["operator_id"],
                payload["recorded_at_utc"],
                payload["issuance_status"],
                json.dumps(payload, ensure_ascii=False),
            ),
        )
        conn.execute("COMMIT;")
    except Exception:
        conn.execute("ROLLBACK;")
        raise
    finally:
        conn.close()


def next_seq(db_path: Path, query_id: str) -> int:
    """Return the next issuance sequence number for a query identity."""
    conn = open_wal_sqlite(db_path)
    try:
        init_issuance_schema(conn)
        row = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS m FROM issuance_records WHERE query_id = ?",
            (query_id,),
        ).fetchone()
        return int(row["m"]) + 1
    finally:
        conn.close()


def _row_to_payload(row: sqlite3.Row) -> dict[str, Any]:
    return json.loads(row["payload_json"])


def get_issuance_by_seq(db_path: Path, query_id: str, seq: int) -> dict[str, Any] | None:
    conn = open_wal_sqlite(db_path)
    try:
        init_issuance_schema(conn)
        row = conn.execute(
            "SELECT * FROM issuance_records WHERE query_id = ? AND seq = ?",
            (query_id, seq),
        ).fetchone()
        return _row_to_payload(row) if row else None
    finally:
        conn.close()


def get_latest_issuance(db_path: Path, query_id: str) -> dict[str, Any] | None:
    conn = open_wal_sqlite(db_path)
    try:
        init_issuance_schema(conn)
        row = conn.execute(
            "SELECT * FROM issuance_records WHERE query_id = ? ORDER BY seq DESC LIMIT 1",
            (query_id,),
        ).fetchone()
        return _row_to_payload(row) if row else None
    finally:
        conn.close()


def list_issuance_history(db_path: Path, query_id: str) -> list[dict[str, Any]]:
    conn = open_wal_sqlite(db_path)
    try:
        init_issuance_schema(conn)
        rows = conn.execute(
            "SELECT * FROM issuance_records WHERE query_id = ? ORDER BY seq ASC",
            (query_id,),
        ).fetchall()
        return [_row_to_payload(r) for r in rows]
    finally:
        conn.close()


def count_issuances(db_path: Path, query_id: str | None = None) -> int:
    conn = open_wal_sqlite(db_path)
    try:
        init_issuance_schema(conn)
        if query_id is None:
            return int(conn.execute("SELECT COUNT(*) FROM issuance_records").fetchone()[0])
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM issuance_records WHERE query_id = ?", (query_id,)
            ).fetchone()[0]
        )
    finally:
        conn.close()
