"""Explicit contracts for pre-retrieval depot, line, and clearance ACL pruning."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class AclEffect(str, Enum):
    """Policy rule verdict."""

    ALLOW = "ALLOW"
    DENY = "DENY"


class ClearanceLevel(str, Enum):
    """Ordered railway signaling documentation clearance levels."""

    PUBLIC = "PUBLIC"
    DEPOT_INTERNAL = "DEPOT_INTERNAL"
    HIGH_SPEED_RESTRICTED = "HIGH_SPEED_RESTRICTED"
    INTERLOCK_CORE = "INTERLOCK_CORE"


CLEARANCE_RANK: dict[str, int] = {
    "PUBLIC": 0,
    "DEPOT_INTERNAL": 1,
    "HIGH_SPEED_RESTRICTED": 2,
    "INTERLOCK_CORE": 3,
}


@dataclass(frozen=True)
class DepotCredential:
    """Authenticated railway signal operator credential."""

    operator_id: str
    operator_name: str
    bureau: str
    depot: str
    workshop: str
    work_area: str
    line_code: str
    role: str
    clearance: str


@dataclass(frozen=True)
class AclPolicyRule:
    """Single depot/line/clearance ACL policy rule with explicit precedence."""

    rule_id: str
    effect: AclEffect
    priority: int
    bureau: str
    depot: str
    line_code: str
    max_clearance: str
    roles: tuple[str, ...]
    row_version: int = 1


@dataclass(frozen=True)
class RuleClauseAccess:
    """Access scope metadata attached to a technical regulation clause."""

    rule_id: str
    bureau: str
    depot: str
    line_code: str
    clearance_level: str


@dataclass(frozen=True)
class AclConflictRecord:
    """Recorded collision where both ALLOW and DENY policies match the same clause."""

    clause_rule_id: str
    allow_rule_ids: tuple[str, ...]
    deny_rule_ids: tuple[str, ...]
    winning_rule_id: str
    winning_effect: AclEffect
    arbitration_reason: str


@dataclass(frozen=True)
class PruneDecision:
    """Per-clause pre-retrieval authorization outcome."""

    clause_rule_id: str
    allowed: bool
    deciding_rule_id: str
    reason_code: str


@dataclass(frozen=True)
class PruneReport:
    """Aggregate pre-retrieval ACL pruning result with conflict trace and cache key."""

    policy_epoch_hash: str
    operator_id: str
    total_clauses: int
    allowed_rule_ids: tuple[str, ...]
    pruned_rule_ids: tuple[str, ...]
    decisions: tuple[PruneDecision, ...]
    conflicts: tuple[AclConflictRecord, ...] = field(default_factory=tuple)
    cache_hit: bool = False
