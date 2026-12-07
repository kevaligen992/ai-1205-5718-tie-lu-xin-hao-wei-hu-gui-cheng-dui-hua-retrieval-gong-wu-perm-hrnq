"""Standalone unit tests for signal_rag_journal."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from railway_signal_rag.signal_rag_journal import SignalRagJournalService


class TestSignalRagJournal(unittest.TestCase):
    """Verify SQLite WAL journal persistence, atomic manifest export, and reconciliation."""

    def test_log_voucher_and_invalidation_persists_to_sqlite(self) -> None:
        """Voucher and invalidation records persist cleanly and reload across service instances."""
        with tempfile.TemporaryDirectory() as tmpdir:
            svc = SignalRagJournalService(state_dir=tmpdir)
            v = svc.log_voucher(
                session_id="S-1",
                operator_id="OP-BJN-101",
                policy_epoch_hash="pol-h1",
                revision_epoch_hash="rev-h1",
                pruned_acl_count=3,
                abolished_filtered_count=2,
                ood_abstained=False,
                calibration_ece=0.04,
                cited_rule_ids=("TG-ZPW2000A-2024-R2",),
                status="VERIFIED",
            )
            i = svc.log_invalidation(
                event_id="PROP-001",
                target_kind="TECH_RULE",
                rule_id="TG-OLD",
                new_version=2,
                new_policy_epoch_hash="pol-h1",
                new_revision_epoch_hash="rev-h2",
                invalidated_modules=("techrule_ttl_filter", "signal_hybrid_ranker"),
                reason="Abolished obsolete clause",
            )
            svc2 = SignalRagJournalService(state_dir=tmpdir)
            vouchers, invalidations = svc2.list_entries()
            self.assertEqual(len(vouchers), 1)
            self.assertEqual(vouchers[0].voucher_id, v.voucher_id)
            self.assertEqual(len(invalidations), 1)
            self.assertEqual(invalidations[0].event_id, i.event_id)

    def test_reconcile_passes_when_current_epoch_has_zero_abolished_citations(self) -> None:
        """Reconciliation passes when no current-epoch voucher cites any abolished rule."""
        with tempfile.TemporaryDirectory() as tmpdir:
            svc = SignalRagJournalService(state_dir=tmpdir)
            svc.log_voucher("S-1", "OP-1", "pol-1", "rev-2", 2, 1, False, 0.05, ("TG-ACTIVE",), "VERIFIED")
            rec = svc.reconcile({"TG-ABOLISHED"}, "rev-2")
            self.assertTrue(rec.consistent)
            self.assertEqual(rec.violations, ())

    def test_reconcile_detects_abolished_citation_at_current_epoch(self) -> None:
        """Reconciliation catches stale-cache leakage if current-epoch voucher cites an abolished rule."""
        with tempfile.TemporaryDirectory() as tmpdir:
            svc = SignalRagJournalService(state_dir=tmpdir)
            svc.log_voucher("S-LEAK", "OP-1", "pol-1", "rev-cur", 0, 0, False, 0.1, ("TG-ABOLISHED",), "VERIFIED")
            rec = svc.reconcile({"TG-ABOLISHED"}, "rev-cur")
            self.assertFalse(rec.consistent)
            self.assertEqual(len(rec.violations), 1)

    def test_reconcile_flags_contradictory_ood_voucher_with_citations(self) -> None:
        """OOD-abstained voucher must never carry cited rules."""
        with tempfile.TemporaryDirectory() as tmpdir:
            svc = SignalRagJournalService(state_dir=tmpdir)
            svc.log_voucher("S-BAD", "OP-1", "pol-1", "rev-1", 0, 0, True, 0.0, ("TG-1",), "ABSTAINED_OOD")
            rec = svc.reconcile(set(), "rev-1")
            self.assertFalse(rec.consistent)

    def test_atomic_json_manifest_export_contains_complete_entries(self) -> None:
        """Manifest export writes valid atomic JSON with SHA-256 checksum."""
        with tempfile.TemporaryDirectory() as tmpdir:
            svc = SignalRagJournalService(state_dir=tmpdir)
            svc.log_voucher("S-EXP", "OP-1", "p", "r", 1, 1, False, 0.02, ("TG-1",), "VERIFIED")
            summary = svc.export_json_manifest()
            data = json.loads(Path(summary.export_path).read_text(encoding="utf-8"))
            self.assertEqual(summary.voucher_count, 1)
            self.assertEqual(len(data["vouchers"]), 1)
            self.assertEqual(len(summary.manifest_sha256), 24)

    def test_empty_journal_reconciles_cleanly(self) -> None:
        """Fresh empty journal reconciles consistently with zero violations."""
        with tempfile.TemporaryDirectory() as tmpdir:
            svc = SignalRagJournalService(state_dir=tmpdir)
            rec = svc.reconcile({"TG-X"}, "rev-0")
            self.assertTrue(rec.consistent)
            self.assertEqual(rec.total_vouchers, 0)


if __name__ == "__main__":
    unittest.main()
