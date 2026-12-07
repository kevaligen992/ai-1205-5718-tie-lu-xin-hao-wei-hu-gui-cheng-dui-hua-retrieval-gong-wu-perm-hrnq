"""Standalone unit tests for techrule_ttl_filter."""

from __future__ import annotations

import unittest

from railway_signal_rag.techrule_ttl_filter import (
    RevisionChainStatus,
    RuleRevisionRecord,
    TechRuleTtlFilterService,
)


class TestTechRuleTtlFilter(unittest.TestCase):
    """Verify half-open [effective_from, effective_to) evaluation and overlap quarantine."""

    def test_half_open_boundary_no_double_active_at_switchover(self) -> None:
        """At exact switchover timestamp t == v1.effective_to == v2.effective_from, only v2 is active."""
        v1 = RuleRevisionRecord("R-V1", "FAM-1", 1, RevisionChainStatus.ACTIVE, "2023-01-01T00:00:00Z", "2025-01-01T00:00:00Z")
        v2 = RuleRevisionRecord("R-V2", "FAM-1", 2, RevisionChainStatus.ACTIVE, "2025-01-01T00:00:00Z", None)
        svc = TechRuleTtlFilterService([v1, v2])

        before = svc.filter_active_revisions("2024-12-31T23:59:59Z")
        self.assertEqual(before.valid_rule_ids, ("R-V1",))

        at_edge = svc.filter_active_revisions("2025-01-01T00:00:00Z")
        self.assertEqual(at_edge.valid_rule_ids, ("R-V2",))
        self.assertEqual(len(at_edge.overlap_conflicts), 0)

    def test_utc_offset_equivalence_at_boundary(self) -> None:
        """+08:00 timestamp representing same instant as UTC switchover evaluates identically."""
        v1 = RuleRevisionRecord("R-V1", "FAM-1", 1, RevisionChainStatus.ACTIVE, "2023-01-01T00:00:00Z", "2025-01-01T00:00:00Z")
        v2 = RuleRevisionRecord("R-V2", "FAM-1", 2, RevisionChainStatus.ACTIVE, "2025-01-01T00:00:00Z", None)
        svc = TechRuleTtlFilterService([v1, v2])
        res = svc.filter_active_revisions("2025-01-01T08:00:00+08:00")
        self.assertEqual(res.valid_rule_ids, ("R-V2",))

    def test_overlapping_active_revisions_detected_and_quarantined(self) -> None:
        """Overlapping active windows emit ERR_REVISION_OVERLAP and keep only highest revision."""
        r1 = RuleRevisionRecord("R-OLD", "FAM-CARRIER", 1, RevisionChainStatus.ACTIVE, "2024-01-01T00:00:00Z", "2027-01-01T00:00:00Z")
        r2 = RuleRevisionRecord("R-NEW", "FAM-CARRIER", 2, RevisionChainStatus.ACTIVE, "2025-06-01T00:00:00Z", None)
        svc = TechRuleTtlFilterService([r1, r2], quarantine_overlapping=True)
        res = svc.filter_active_revisions("2026-01-01T00:00:00Z")
        self.assertEqual(len(res.overlap_conflicts), 1)
        self.assertEqual(res.overlap_conflicts[0].reason_code, "ERR_REVISION_OVERLAP")
        self.assertEqual(res.overlap_conflicts[0].resolution_winner_id, "R-NEW")
        self.assertEqual(res.valid_rule_ids, ("R-NEW",))

    def test_abolished_superseded_and_draft_clauses_strictly_excluded(self) -> None:
        """Zero abolished, revoked, superseded, or draft clauses may pass TTL filtering."""
        records = [
            RuleRevisionRecord("R-ABO", "F1", 1, RevisionChainStatus.ABOLISHED, "2020-01-01T00:00:00Z", None),
            RuleRevisionRecord("R-SUP", "F2", 1, RevisionChainStatus.SUPERSEDED, "2020-01-01T00:00:00Z", None),
            RuleRevisionRecord("R-DRF", "F3", 1, RevisionChainStatus.DRAFT, "2020-01-01T00:00:00Z", None),
            RuleRevisionRecord("R-ACT", "F4", 1, RevisionChainStatus.ACTIVE, "2020-01-01T00:00:00Z", None),
        ]
        res = TechRuleTtlFilterService(records).filter_active_revisions("2026-06-01T00:00:00Z")
        self.assertEqual(res.valid_rule_ids, ("R-ACT",))
        self.assertEqual(res.abolished_filtered_count, 2)

    def test_malformed_inverted_interval_rejected(self) -> None:
        """Interval with effective_to <= effective_from is flagged ERR_MALFORMED_INTERVAL."""
        bad = RuleRevisionRecord("R-BAD", "F1", 1, RevisionChainStatus.ACTIVE, "2026-01-01T00:00:00Z", "2025-01-01T00:00:00Z")
        res = TechRuleTtlFilterService([bad]).filter_active_revisions("2025-06-01T00:00:00Z")
        self.assertEqual(res.valid_rule_ids, ())
        self.assertEqual(res.decisions[0].reason_code, "ERR_MALFORMED_INTERVAL")

    def test_revision_update_invalidates_ttl_cache(self) -> None:
        """Abolishing a clause updates revision_epoch_hash and invalidates cached TTL outputs."""
        active = RuleRevisionRecord("R-1", "F1", 1, RevisionChainStatus.ACTIVE, "2024-01-01T00:00:00Z", None)
        svc = TechRuleTtlFilterService([active])
        first = svc.filter_active_revisions("2026-06-01T00:00:00Z")
        cached = svc.filter_active_revisions("2026-06-01T00:00:00Z")
        self.assertFalse(first.cache_hit)
        self.assertTrue(cached.cache_hit)

        abolished = RuleRevisionRecord("R-1", "F1", 1, RevisionChainStatus.ABOLISHED, "2024-01-01T00:00:00Z", "2026-05-01T00:00:00Z", row_version=2)
        svc.update_revisions([abolished])
        after = svc.filter_active_revisions("2026-06-01T00:00:00Z")
        self.assertFalse(after.cache_hit)
        self.assertEqual(after.valid_rule_ids, ())


if __name__ == "__main__":
    unittest.main()
