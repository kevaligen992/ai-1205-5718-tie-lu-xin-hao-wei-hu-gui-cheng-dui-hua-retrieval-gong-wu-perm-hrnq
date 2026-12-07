"""Public facade for personal credential downgrade with idempotent timeout-retry."""

from __future__ import annotations

from pathlib import Path
from typing import Sequence

from ..core.signal_db import resolve_writable_state_dir
from ..depot_acl_pruner.contracts import DepotCredential
from .contracts import (
    CredentialDowngradeRequest,
    CredentialState,
    DowngradeAttempt,
    DowngradeDeliveryReport,
    DowngradeOutcome,
    DeliveryTransportResult,
)
from .credential_store import (
    apply_downgrade as _apply_downgrade,
    count_downgrade_events,
    init_credential_schema,
    list_credential_rows,
    load_credential_row,
    row_to_credential,
    seed_credentials_if_empty,
    utc_now,
)
from ..core.signal_db import open_wal_sqlite


class CredentialDowngradeService:
    """Owns mutable personal credential state and exactly-once downgrade delivery."""

    def __init__(
        self,
        state_dir: str | Path | None = None,
        seed_credentials: Sequence[DepotCredential] = (),
    ) -> None:
        self.state_dir = resolve_writable_state_dir(state_dir)
        self.db_path = self.state_dir / "credential_downgrade.sqlite3"
        conn = open_wal_sqlite(self.db_path)
        try:
            init_credential_schema(conn)
            seed_credentials_if_empty(conn, tuple(seed_credentials))
        finally:
            conn.close()

    def get_credential(self, operator_id: str) -> DepotCredential | None:
        """Return the current (possibly downgraded) credential, or ``None`` if unknown."""
        row = load_credential_row(self.db_path, operator_id)
        return row_to_credential(row) if row is not None else None

    def get_state(self, operator_id: str) -> CredentialState | None:
        """Return credential plus its monotonic version and last downgrade key."""
        row = load_credential_row(self.db_path, operator_id)
        if row is None:
            return None
        return CredentialState(
            credential=row_to_credential(row),
            clearance=row["clearance"],
            credential_version=int(row["credential_version"]),
            last_downgrade_id=row["last_downgrade_id"],
            updated_at_utc=row["updated_at_utc"],
        )

    def list_states(self) -> tuple[CredentialState, ...]:
        states: list[CredentialState] = []
        for row in list_credential_rows(self.db_path):
            states.append(
                CredentialState(
                    credential=row_to_credential(row),
                    clearance=row["clearance"],
                    credential_version=int(row["credential_version"]),
                    last_downgrade_id=row["last_downgrade_id"],
                    updated_at_utc=row["updated_at_utc"],
                )
            )
        return tuple(states)

    def apply_downgrade(self, request: CredentialDowngradeRequest) -> DowngradeOutcome:
        """Apply one downgrade command; retries with the same key are idempotent replays."""
        return _apply_downgrade(self.db_path, request)

    def event_count_for_key(self, downgrade_id: str) -> int:
        """Number of credential events committed for one downgrade key (must stay 1)."""
        return count_downgrade_events(self.db_path, downgrade_id)

    def deliver_with_timeout_retry(
        self,
        request: CredentialDowngradeRequest,
        *,
        simulate_first_timeout: bool = True,
    ) -> DowngradeDeliveryReport:
        """Model a client delivery where the first attempt times out after server commit.

        The server commits the downgrade on attempt one; the (simulated) lost response
        triggers a retry carrying the same ``downgrade_id``. The retry must replay the
        original verdict instead of applying a second downgrade.
        """
        first = self.apply_downgrade(request)
        attempts = [
            DowngradeAttempt(
                attempt=1,
                transport_result=(
                    DeliveryTransportResult.TIMEOUT_AFTER_SERVER_COMMIT.value
                    if simulate_first_timeout
                    else DeliveryTransportResult.DELIVERED.value
                ),
                outcome=first,
            )
        ]
        replay_count = 0
        final = first
        if simulate_first_timeout:
            second = self.apply_downgrade(request)
            attempts.append(
                DowngradeAttempt(
                    attempt=2,
                    transport_result=DeliveryTransportResult.IDEMPOTENT_RETRY.value,
                    outcome=second,
                )
            )
            final = second
            replay_count = 1 if second.replayed else 0

        applied_attempts = sum(1 for a in attempts if a.outcome.applied)
        applied_once = applied_attempts == 1 and self.event_count_for_key(request.downgrade_id) == 1
        return DowngradeDeliveryReport(
            downgrade_id=request.downgrade_id,
            credential_id=request.credential_id,
            attempts=tuple(attempts),
            applied_once=applied_once,
            replay_count=replay_count,
            final_outcome=final,
        )

    @staticmethod
    def utc_now() -> str:
        return utc_now()
