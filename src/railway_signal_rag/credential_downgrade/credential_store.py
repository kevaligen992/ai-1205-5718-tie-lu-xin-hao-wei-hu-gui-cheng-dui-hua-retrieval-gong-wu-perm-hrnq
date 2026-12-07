"""SQLite WAL persistence for mutable personal credentials and idempotent downgrades.

Exactly-once downgrade effect is guaranteed by a ``downgrade_id`` primary key plus
``BEGIN IMMEDIATE`` serialization: a retried key finds the committed request row and
returns the original outcome without touching the credential version or event log.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from ..core.signal_db import open_wal_sqlite
from ..depot_acl_pruner.contracts import DepotCredential
from .contracts import (
    DowngradeOutcome,
    DowngradeReasonCode,
    CredentialDowngradeRequest,
    clearance_rank,
)


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def init_credential_schema(conn: sqlite3.Connection) -> None:
    """Create personal credential, downgrade request, and credential event tables."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS personal_credentials (
            operator_id TEXT PRIMARY KEY,
            operator_name TEXT NOT NULL,
            bureau TEXT NOT NULL,
            depot TEXT NOT NULL,
            workshop TEXT NOT NULL,
            work_area TEXT NOT NULL,
            line_code TEXT NOT NULL,
            role TEXT NOT NULL,
            clearance TEXT NOT NULL,
            credential_version INTEGER NOT NULL DEFAULT 1,
            last_downgrade_id TEXT,
            updated_at_utc TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS downgrade_requests (
            downgrade_id TEXT PRIMARY KEY,
            operator_id TEXT NOT NULL,
            from_clearance TEXT NOT NULL,
            to_clearance TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            actor_id TEXT NOT NULL DEFAULT '',
            requested_at_utc TEXT NOT NULL,
            applied_at_utc TEXT NOT NULL,
            credential_version_after INTEGER NOT NULL,
            event_id TEXT NOT NULL,
            retry_count INTEGER NOT NULL DEFAULT 0,
            last_seen_at_utc TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS credential_events (
            event_id TEXT PRIMARY KEY,
            downgrade_id TEXT NOT NULL,
            operator_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            from_clearance TEXT,
            to_clearance TEXT,
            credential_version INTEGER NOT NULL,
            recorded_at_utc TEXT NOT NULL,
            detail_json TEXT NOT NULL DEFAULT '{}'
        );
        """
    )


def seed_credentials_if_empty(
    conn: sqlite3.Connection,
    credentials: Sequence[DepotCredential],
    now: str | None = None,
) -> None:
    """Seed personal credential rows from the ACL policy snapshot on a fresh store."""
    stamp = now or utc_now()
    count = conn.execute("SELECT COUNT(*) FROM personal_credentials").fetchone()[0]
    if count:
        return
    conn.execute("BEGIN IMMEDIATE;")
    try:
        for cred in credentials:
            conn.execute(
                """
                INSERT INTO personal_credentials (
                    operator_id, operator_name, bureau, depot, workshop, work_area,
                    line_code, role, clearance, credential_version,
                    last_downgrade_id, updated_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?)
                """,
                (
                    cred.operator_id,
                    cred.operator_name,
                    cred.bureau,
                    cred.depot,
                    cred.workshop,
                    cred.work_area,
                    cred.line_code,
                    cred.role,
                    cred.clearance,
                    stamp,
                ),
            )
        conn.execute("COMMIT;")
    except Exception:
        conn.execute("ROLLBACK;")
        raise


def row_to_credential(row: sqlite3.Row) -> DepotCredential:
    """Reconstruct the immutable credential contract from a persisted row."""
    return DepotCredential(
        operator_id=row["operator_id"],
        operator_name=row["operator_name"],
        bureau=row["bureau"],
        depot=row["depot"],
        workshop=row["workshop"],
        work_area=row["work_area"],
        line_code=row["line_code"],
        role=row["role"],
        clearance=row["clearance"],
    )


def load_credential_row(db_path: Path, operator_id: str) -> sqlite3.Row | None:
    conn = open_wal_sqlite(db_path)
    try:
        init_credential_schema(conn)
        return conn.execute(
            "SELECT * FROM personal_credentials WHERE operator_id = ?", (operator_id,)
        ).fetchone()
    finally:
        conn.close()


def list_credential_rows(db_path: Path) -> list[sqlite3.Row]:
    conn = open_wal_sqlite(db_path)
    try:
        init_credential_schema(conn)
        return list(
            conn.execute(
                "SELECT * FROM personal_credentials ORDER BY operator_id ASC"
            ).fetchall()
        )
    finally:
        conn.close()


def count_downgrade_events(db_path: Path, downgrade_id: str) -> int:
    conn = open_wal_sqlite(db_path)
    try:
        init_credential_schema(conn)
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM credential_events WHERE downgrade_id = ?",
                (downgrade_id,),
            ).fetchone()[0]
        )
    finally:
        conn.close()


def apply_downgrade(
    db_path: Path,
    request: CredentialDowngradeRequest,
    *,
    now: str | None = None,
) -> DowngradeOutcome:
    """Apply a downgrade exactly once per idempotency key; retries replay the verdict."""
    stamp = now or utc_now()
    conn = open_wal_sqlite(db_path)
    try:
        init_credential_schema(conn)
        conn.execute("BEGIN IMMEDIATE;")

        prior = conn.execute(
            "SELECT * FROM downgrade_requests WHERE downgrade_id = ?",
            (request.downgrade_id,),
        ).fetchone()
        if prior is not None:
            retry_count = int(prior["retry_count"]) + 1
            conn.execute(
                "UPDATE downgrade_requests SET retry_count = ?, last_seen_at_utc = ? WHERE downgrade_id = ?",
                (retry_count, stamp, request.downgrade_id),
            )
            conn.execute("COMMIT;")
            return DowngradeOutcome(
                downgrade_id=request.downgrade_id,
                credential_id=prior["operator_id"],
                applied=False,
                replayed=True,
                reason_code=DowngradeReasonCode.OK_DOWNGRADE_IDEMPOTENT_REPLAY.value,
                from_clearance=prior["from_clearance"],
                to_clearance=prior["to_clearance"],
                credential_version_before=int(prior["credential_version_after"]) - 1,
                credential_version_after=int(prior["credential_version_after"]),
                event_id=prior["event_id"],
                retry_count=retry_count,
                recorded_at_utc=stamp,
                detail=(
                    "Same downgrade_id retried after timeout; original commit replayed "
                    "and credential effect applied exactly once."
                ),
            )

        cred_row = conn.execute(
            "SELECT * FROM personal_credentials WHERE operator_id = ?",
            (request.credential_id,),
        ).fetchone()
        if cred_row is None:
            conn.execute("ROLLBACK;")
            return DowngradeOutcome(
                downgrade_id=request.downgrade_id,
                credential_id=request.credential_id,
                applied=False,
                replayed=False,
                reason_code=DowngradeReasonCode.ERR_UNKNOWN_CREDENTIAL.value,
                from_clearance=None,
                to_clearance=request.new_clearance,
                credential_version_before=None,
                credential_version_after=None,
                event_id=None,
                retry_count=0,
                recorded_at_utc=stamp,
                detail=f"Unknown credential_id: {request.credential_id}",
            )

        current_clearance = cred_row["clearance"]
        current_version = int(cred_row["credential_version"])
        if request.new_clearance not in {"PUBLIC", "DEPOT_INTERNAL", "HIGH_SPEED_RESTRICTED", "INTERLOCK_CORE"}:
            conn.execute("ROLLBACK;")
            return DowngradeOutcome(
                downgrade_id=request.downgrade_id,
                credential_id=request.credential_id,
                applied=False,
                replayed=False,
                reason_code=DowngradeReasonCode.ERR_INVALID_CLEARANCE.value,
                from_clearance=current_clearance,
                to_clearance=request.new_clearance,
                credential_version_before=current_version,
                credential_version_after=current_version,
                event_id=None,
                retry_count=0,
                recorded_at_utc=stamp,
                detail=f"Unknown clearance level: {request.new_clearance}",
            )

        if clearance_rank(request.new_clearance) >= clearance_rank(current_clearance):
            conn.execute("ROLLBACK;")
            return DowngradeOutcome(
                downgrade_id=request.downgrade_id,
                credential_id=request.credential_id,
                applied=False,
                replayed=False,
                reason_code=DowngradeReasonCode.ERR_DOWNGRADE_TARGET_NOT_LOWER.value,
                from_clearance=current_clearance,
                to_clearance=request.new_clearance,
                credential_version_before=current_version,
                credential_version_after=current_version,
                event_id=None,
                retry_count=0,
                recorded_at_utc=stamp,
                detail=(
                    f"Downgrade target {request.new_clearance} is not below current "
                    f"clearance {current_clearance}."
                ),
            )

        new_version = current_version + 1
        event_id = f"CRED-EVT-{uuid.uuid4().hex[:12]}"
        requested_at = request.requested_at_utc or stamp

        conn.execute(
            """
            UPDATE personal_credentials
            SET clearance = ?, credential_version = ?, last_downgrade_id = ?, updated_at_utc = ?
            WHERE operator_id = ?
            """,
            (request.new_clearance, new_version, request.downgrade_id, stamp, request.credential_id),
        )
        conn.execute(
            """
            INSERT INTO credential_events (
                event_id, downgrade_id, operator_id, event_type,
                from_clearance, to_clearance, credential_version,
                recorded_at_utc, detail_json
            ) VALUES (?, ?, ?, 'CREDENTIAL_DOWNGRADED', ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                request.downgrade_id,
                request.credential_id,
                current_clearance,
                request.new_clearance,
                new_version,
                stamp,
                json.dumps(
                    {"reason": request.reason, "actor_id": request.actor_id, "requested_at_utc": requested_at},
                    ensure_ascii=False,
                ),
            ),
        )
        outcome = DowngradeOutcome(
            downgrade_id=request.downgrade_id,
            credential_id=request.credential_id,
            applied=True,
            replayed=False,
            reason_code=DowngradeReasonCode.OK_DOWNGRADE_APPLIED.value,
            from_clearance=current_clearance,
            to_clearance=request.new_clearance,
            credential_version_before=current_version,
            credential_version_after=new_version,
            event_id=event_id,
            retry_count=0,
            recorded_at_utc=stamp,
            detail="Credential clearance downgraded and committed exactly once.",
        )
        conn.execute(
            """
            INSERT INTO downgrade_requests (
                downgrade_id, operator_id, from_clearance, to_clearance, reason, actor_id,
                requested_at_utc, applied_at_utc, credential_version_after, event_id,
                retry_count, last_seen_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (
                request.downgrade_id,
                request.credential_id,
                current_clearance,
                request.new_clearance,
                request.reason,
                request.actor_id,
                requested_at,
                stamp,
                new_version,
                event_id,
                stamp,
            ),
        )
        conn.execute("COMMIT;")
        return outcome
    except Exception:
        try:
            conn.execute("ROLLBACK;")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()
