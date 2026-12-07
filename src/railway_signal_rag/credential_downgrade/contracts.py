"""Contracts for personal credential classification downgrade with idempotent retry."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from ..depot_acl_pruner.contracts import CLEARANCE_RANK, DepotCredential


class DowngradeReasonCode(str, Enum):
    """Deterministic verdict codes for a personal credential downgrade delivery."""

    OK_DOWNGRADE_APPLIED = "OK_DOWNGRADE_APPLIED"
    OK_DOWNGRADE_IDEMPOTENT_REPLAY = "OK_DOWNGRADE_IDEMPOTENT_REPLAY"
    ERR_UNKNOWN_CREDENTIAL = "ERR_UNKNOWN_CREDENTIAL"
    ERR_INVALID_CLEARANCE = "ERR_INVALID_CLEARANCE"
    ERR_DOWNGRADE_TARGET_NOT_LOWER = "ERR_DOWNGRADE_TARGET_NOT_LOWER"


class DeliveryTransportResult(str, Enum):
    """Transport-level outcome of one downgrade delivery attempt."""

    DELIVERED = "DELIVERED"
    TIMEOUT_AFTER_SERVER_COMMIT = "TIMEOUT_AFTER_SERVER_COMMIT"
    IDEMPOTENT_RETRY = "IDEMPOTENT_RETRY"


@dataclass(frozen=True)
class CredentialDowngradeRequest:
    """A personal-credential downgrade command carrying a client idempotency key.

    The same ``downgrade_id`` delivered repeatedly (e.g. after a transport timeout)
    must mutate the credential at most once.
    """

    credential_id: str
    new_clearance: str
    downgrade_id: str
    reason: str = ""
    actor_id: str = "CREDENTIAL_AUTHORITY"
    requested_at_utc: str | None = None


@dataclass(frozen=True)
class CredentialState:
    """Current mutable state of a personal credential."""

    credential: DepotCredential
    clearance: str
    credential_version: int
    last_downgrade_id: str | None
    updated_at_utc: str


@dataclass(frozen=True)
class DowngradeOutcome:
    """Result of one idempotent downgrade application attempt."""

    downgrade_id: str
    credential_id: str
    applied: bool
    replayed: bool
    reason_code: str
    from_clearance: str | None
    to_clearance: str | None
    credential_version_before: int | None
    credential_version_after: int | None
    event_id: str | None
    retry_count: int
    recorded_at_utc: str
    detail: str = ""

    def to_dict(self) -> dict[str, object]:
        """JSON-serializable view (enums already string-valued)."""
        return {
            "downgrade_id": self.downgrade_id,
            "credential_id": self.credential_id,
            "applied": self.applied,
            "replayed": self.replayed,
            "reason_code": self.reason_code,
            "from_clearance": self.from_clearance,
            "to_clearance": self.to_clearance,
            "credential_version_before": self.credential_version_before,
            "credential_version_after": self.credential_version_after,
            "event_id": self.event_id,
            "retry_count": self.retry_count,
            "recorded_at_utc": self.recorded_at_utc,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class DowngradeAttempt:
    """One transport attempt of the same downgrade command."""

    attempt: int
    transport_result: str
    outcome: DowngradeOutcome


@dataclass(frozen=True)
class DowngradeDeliveryReport:
    """Result of a timeout-then-retry delivery sequence for one downgrade key."""

    downgrade_id: str
    credential_id: str
    attempts: tuple[DowngradeAttempt, ...]
    applied_once: bool
    replay_count: int
    final_outcome: DowngradeOutcome


def clearance_rank(level: str) -> int:
    """Return the ordered rank of a clearance label (unknown levels rank high)."""
    return CLEARANCE_RANK.get(level, 99)
