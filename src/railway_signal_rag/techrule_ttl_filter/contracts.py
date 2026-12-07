"""Data contracts for half-open revision window filtering and overlap auditing."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class RevisionChainStatus(str, Enum):
    """Lifecycle status of a railway technical regulation revision."""

    ACTIVE = "ACTIVE"
    SUPERSEDED = "SUPERSEDED"
    ABOLISHED = "ABOLISHED"
    REVOKED = "REVOKED"
    DRAFT = "DRAFT"
    SUSPENDED = "SUSPENDED"


INACTIVE_STATUSES = {
    RevisionChainStatus.SUPERSEDED,
    RevisionChainStatus.ABOLISHED,
    RevisionChainStatus.REVOKED,
    RevisionChainStatus.DRAFT,
    RevisionChainStatus.SUSPENDED,
}


@dataclass(frozen=True)
class RuleRevisionRecord:
    """Versioned technical regulation clause with half-open [effective_from, effective_to) window."""

    rule_id: str
    clause_family_id: str
    revision_number: int
    status: RevisionChainStatus
    effective_from: str
    effective_to: str | None
    row_version: int = 1


@dataclass(frozen=True)
class RevisionOverlapConflict:
    """Detected overlap or invalid boundary between two revisions of the same clause family."""

    clause_family_id: str
    rule_id_a: str
    rule_id_b: str
    overlap_start_utc: str
    overlap_end_utc: str | None
    resolution_winner_id: str
    reason_code: str


@dataclass(frozen=True)
class TtlDecision:
    """Per-revision validity evaluation at query evaluation timestamp as_of_utc."""

    rule_id: str
    clause_family_id: str
    is_valid: bool
    reason_code: str


@dataclass(frozen=True)
class TtlFilterResult:
    """Aggregate revision filter result with conflict audit and cache lineage."""

    revision_epoch_hash: str
    as_of_utc: str
    valid_rule_ids: tuple[str, ...]
    filtered_rule_ids: tuple[str, ...]
    abolished_filtered_count: int
    decisions: tuple[TtlDecision, ...]
    overlap_conflicts: tuple[RevisionOverlapConflict, ...] = field(default_factory=tuple)
    cache_hit: bool = False
