"""Data contracts for troubleshooting voucher journaling and epoch consistency audits."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class BasisSheetAuditRecord:
    """Audit record emitted for each troubleshooting retrieval & span verification run."""

    voucher_id: str
    session_id: str
    operator_id: str
    recorded_at_utc: str
    policy_epoch_hash: str
    revision_epoch_hash: str
    pruned_acl_count: int
    abolished_filtered_count: int
    ood_abstained: bool
    calibration_ece: float
    cited_rule_ids: tuple[str, ...]
    status: str


@dataclass(frozen=True)
class InvalidationAuditRecord:
    """Audit record emitted whenever rule revocation or ACL tightening invalidates caches."""

    event_id: str
    recorded_at_utc: str
    target_kind: str
    rule_id: str
    new_version: int
    new_policy_epoch_hash: str
    new_revision_epoch_hash: str
    invalidated_modules: tuple[str, ...]
    reason: str


@dataclass(frozen=True)
class ReconciliationResult:
    """Consistency reconciliation verifying zero abolished citations and valid epoch lineage."""

    total_vouchers: int
    total_invalidations: int
    violations: tuple[str, ...] = field(default_factory=tuple)
    consistent: bool = True


@dataclass(frozen=True)
class JournalExportSummary:
    """Manifest export metadata written atomically to disk."""

    export_path: str
    voucher_count: int
    invalidation_count: int
    manifest_sha256: str
