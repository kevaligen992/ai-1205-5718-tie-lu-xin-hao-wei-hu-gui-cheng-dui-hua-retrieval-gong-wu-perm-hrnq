"""Public facade service for troubleshooting voucher logging and reconciliation."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from pathlib import Path

from ..core.signal_db import resolve_writable_state_dir
from .contracts import (
    BasisSheetAuditRecord,
    InvalidationAuditRecord,
    JournalExportSummary,
    ReconciliationResult,
)
from .rag_journal import (
    export_manifest,
    insert_invalidation_record,
    insert_voucher_record,
    query_journal_records,
    reconcile_against_abolished,
)


class SignalRagJournalService:
    """Records troubleshooting vouchers and policy/revision cache invalidation events."""

    def __init__(self, state_dir: str | Path | None = None) -> None:
        self.state_dir = resolve_writable_state_dir(state_dir)
        self.db_path = self.state_dir / "signal_rag_journal.sqlite3"
        self.manifest_path = self.state_dir / "signal_rag_journal_manifest.json"

    @staticmethod
    def _utc_now() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def log_voucher(
        self,
        session_id: str,
        operator_id: str,
        policy_epoch_hash: str,
        revision_epoch_hash: str,
        pruned_acl_count: int,
        abolished_filtered_count: int,
        ood_abstained: bool,
        calibration_ece: float,
        cited_rule_ids: tuple[str, ...],
        status: str,
    ) -> BasisSheetAuditRecord:
        """Persist a new troubleshooting basis sheet audit record."""
        record = BasisSheetAuditRecord(
            voucher_id=f"VCH-{uuid.uuid4().hex[:12]}",
            session_id=session_id,
            operator_id=operator_id,
            recorded_at_utc=self._utc_now(),
            policy_epoch_hash=policy_epoch_hash,
            revision_epoch_hash=revision_epoch_hash,
            pruned_acl_count=pruned_acl_count,
            abolished_filtered_count=abolished_filtered_count,
            ood_abstained=ood_abstained,
            calibration_ece=calibration_ece,
            cited_rule_ids=cited_rule_ids,
            status=status,
        )
        insert_voucher_record(self.db_path, record)
        return record

    def log_invalidation(
        self,
        event_id: str,
        target_kind: str,
        rule_id: str,
        new_version: int,
        new_policy_epoch_hash: str,
        new_revision_epoch_hash: str,
        invalidated_modules: tuple[str, ...],
        reason: str,
    ) -> InvalidationAuditRecord:
        """Persist a downstream cache invalidation audit event."""
        record = InvalidationAuditRecord(
            event_id=event_id,
            recorded_at_utc=self._utc_now(),
            target_kind=target_kind,
            rule_id=rule_id,
            new_version=new_version,
            new_policy_epoch_hash=new_policy_epoch_hash,
            new_revision_epoch_hash=new_revision_epoch_hash,
            invalidated_modules=invalidated_modules,
            reason=reason,
        )
        insert_invalidation_record(self.db_path, record)
        return record

    def list_entries(self) -> tuple[list[BasisSheetAuditRecord], list[InvalidationAuditRecord]]:
        """Read all persisted voucher and invalidation audit records."""
        return query_journal_records(self.db_path)

    def reconcile(
        self,
        currently_abolished_rule_ids: set[str],
        current_revision_epoch_hash: str,
    ) -> ReconciliationResult:
        """Verify current-epoch vouchers never cite abolished clauses or contradict OOD status."""
        vouchers, invalidations = query_journal_records(self.db_path)
        return reconcile_against_abolished(
            vouchers,
            invalidations,
            currently_abolished_rule_ids,
            current_revision_epoch_hash,
        )

    def export_json_manifest(self, output_path: str | Path | None = None) -> JournalExportSummary:
        """Export atomic JSON manifest of all journaled vouchers and invalidation events."""
        vouchers, invalidations = query_journal_records(self.db_path)
        target = Path(output_path) if output_path is not None else self.manifest_path
        return export_manifest(target, vouchers, invalidations)
