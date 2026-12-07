"""Data contracts for SQLite WAL optimistic version locking and propagation events."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class VersionedRuleState:
    """Persisted state of a railway technical regulation clause in SQLite WAL."""

    rule_id: str
    clause_family_id: str
    revision_number: int
    status: str
    effective_from: str
    effective_to: str | None
    bureau: str
    depot: str
    line_code: str
    clearance_level: str
    title: str
    subsystem: str
    raw_text: str
    logged_rank: int
    logged_clicks: int
    logged_impressions: int
    row_version: int


@dataclass(frozen=True)
class VersionedAclState:
    """Persisted state of a depot/line/clearance ACL policy rule."""

    rule_id: str
    effect: str
    priority: int
    bureau: str
    depot: str
    line_code: str
    max_clearance: str
    roles: tuple[str, ...]
    row_version: int


@dataclass(frozen=True)
class RuleMutationRequest:
    """Optimistic-locked mutation request to abolish, supersede, or tighten a rule."""

    target_kind: str  # "TECH_RULE" or "ACL_RULE"
    rule_id: str
    expected_version: int
    new_status: str | None = None
    new_effective_to: str | None = None
    new_effect: str | None = None
    new_priority: int | None = None
    new_max_clearance: str | None = None
    reason: str = ""
    actor_id: str = "SYSTEM_ADMIN"


@dataclass(frozen=True)
class PolicyEpochSnapshot:
    """Unified deterministic policy + revision epoch fingerprint."""

    epoch_seq: int
    policy_epoch_hash: str
    revision_epoch_hash: str
    combined_epoch_hash: str


@dataclass(frozen=True)
class PropagationEvent:
    """Downstream cache invalidation directive emitted after a committed state mutation."""

    event_id: str
    target_kind: str
    rule_id: str
    old_version: int
    new_version: int
    new_policy_epoch_hash: str
    new_revision_epoch_hash: str
    invalidate_targets: tuple[str, ...]
    reason: str


@dataclass(frozen=True)
class MutationOutcome:
    """Result of applying an optimistic-locked rule or ACL mutation."""

    accepted: bool
    reason_code: str
    rule_id: str
    current_version: int
    snapshot: PolicyEpochSnapshot
    propagation: PropagationEvent | None = None
    detail: str = ""
    invalidated_modules: tuple[str, ...] = field(default_factory=tuple)
