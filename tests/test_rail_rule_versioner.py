"""Standalone unit tests for rail_rule_versioner."""

from __future__ import annotations

import tempfile
import unittest

from railway_signal_rag.rail_rule_versioner import (
    RailRuleVersionerService,
    RuleMutationRequest,
    VersionedAclState,
    VersionedRuleState,
)


class TestRailRuleVersioner(unittest.TestCase):
    """Verify SQLite WAL optimistic version locking and propagation event generation."""

    def _make_service(self, tmpdir: str) -> RailRuleVersionerService:
        rules = [
            VersionedRuleState(
                rule_id="TG-1",
                clause_family_id="FAM-1",
                revision_number=1,
                status="ACTIVE",
                effective_from="2024-01-01T00:00:00Z",
                effective_to=None,
                bureau="北京局",
                depot="北京电务段",
                line_code="京沪高铁",
                clearance_level="DEPOT_INTERNAL",
                title="ZPW-2000A 测试规程",
                subsystem="ZPW-2000A",
                raw_text="测试条文内容。",
                logged_rank=1,
                logged_clicks=10,
                logged_impressions=20,
                row_version=1,
            )
        ]
        acls = [
            VersionedAclState(
                rule_id="ACL-1",
                effect="ALLOW",
                priority=100,
                bureau="北京局",
                depot="北京电务段",
                line_code="京沪高铁",
                max_clearance="HIGH_SPEED_RESTRICTED",
                roles=("SIGNAL_DUTY",),
                row_version=1,
            )
        ]
        return RailRuleVersionerService(state_dir=tmpdir, initial_rules=rules, initial_acls=acls)

    def test_optimistic_lock_rejects_stale_version_submission(self) -> None:
        """Stale client submitting expected_version=1 after commit must fail with ERR_STALE_VERSION."""
        with tempfile.TemporaryDirectory() as tmpdir:
            svc = self._make_service(tmpdir)
            first = svc.abolish_rule("TG-1", expected_version=1, effective_to="2026-06-01T00:00:00Z")
            self.assertTrue(first.accepted)
            self.assertEqual(first.current_version, 2)

            stale = svc.mutate(
                RuleMutationRequest(
                    target_kind="TECH_RULE",
                    rule_id="TG-1",
                    expected_version=1,
                    new_status="ACTIVE",
                    reason="Stale overwrite attempt",
                )
            )
            self.assertFalse(stale.accepted)
            self.assertEqual(stale.reason_code, "ERR_STALE_VERSION")
            self.assertEqual(stale.current_version, 2)

            rules, _, _ = svc.get_snapshot()
            self.assertEqual(rules[0].status, "ABOLISHED")

    def test_rule_abolition_emits_downstream_invalidation_targets(self) -> None:
        """Abolishing a tech rule updates revision_epoch_hash and targets ttl_filter + ranker."""
        with tempfile.TemporaryDirectory() as tmpdir:
            svc = self._make_service(tmpdir)
            _, _, before_snap = svc.get_snapshot()
            outcome = svc.abolish_rule("TG-1", expected_version=1)
            self.assertTrue(outcome.accepted)
            self.assertIsNotNone(outcome.propagation)
            self.assertIn("techrule_ttl_filter", outcome.invalidated_modules)
            self.assertIn("signal_hybrid_ranker", outcome.invalidated_modules)
            self.assertNotEqual(before_snap.revision_epoch_hash, outcome.snapshot.revision_epoch_hash)

    def test_acl_tightening_emits_acl_pruner_and_ranker_invalidation(self) -> None:
        """Tightening ACL rule updates policy_epoch_hash and targets depot_acl_pruner + ranker."""
        with tempfile.TemporaryDirectory() as tmpdir:
            svc = self._make_service(tmpdir)
            _, _, before_snap = svc.get_snapshot()
            outcome = svc.tighten_acl_rule("ACL-1", expected_version=1, new_effect="DENY", new_priority=200)
            self.assertTrue(outcome.accepted)
            self.assertIn("depot_acl_pruner", outcome.invalidated_modules)
            self.assertIn("signal_hybrid_ranker", outcome.invalidated_modules)
            self.assertNotEqual(before_snap.policy_epoch_hash, outcome.snapshot.policy_epoch_hash)

    def test_inverted_half_open_window_rejected_before_commit(self) -> None:
        """Setting effective_to <= effective_from is rejected cleanly with ERR_INVALID_HALF_OPEN_WINDOW."""
        with tempfile.TemporaryDirectory() as tmpdir:
            svc = self._make_service(tmpdir)
            res = svc.abolish_rule("TG-1", expected_version=1, effective_to="2023-01-01T00:00:00Z")
            self.assertFalse(res.accepted)
            self.assertEqual(res.reason_code, "ERR_INVALID_HALF_OPEN_WINDOW")

    def test_missing_rule_returns_not_found(self) -> None:
        """Mutating nonexistent rule returns ERR_RULE_NOT_FOUND or ERR_ACL_NOT_FOUND."""
        with tempfile.TemporaryDirectory() as tmpdir:
            svc = self._make_service(tmpdir)
            r_res = svc.abolish_rule("MISSING-RULE", expected_version=1)
            a_res = svc.tighten_acl_rule("MISSING-ACL", expected_version=1)
            self.assertEqual(r_res.reason_code, "ERR_RULE_NOT_FOUND")
            self.assertEqual(a_res.reason_code, "ERR_ACL_NOT_FOUND")

    def test_wal_persistence_survives_service_reopen(self) -> None:
        """Committed WAL changes persist across fresh RailRuleVersionerService instantiation."""
        with tempfile.TemporaryDirectory() as tmpdir:
            svc1 = self._make_service(tmpdir)
            svc1.abolish_rule("TG-1", expected_version=1)

            svc2 = RailRuleVersionerService(state_dir=tmpdir)
            rules, _, snap = svc2.get_snapshot()
            self.assertEqual(rules[0].status, "ABOLISHED")
            self.assertEqual(rules[0].row_version, 2)
            self.assertGreaterEqual(snap.epoch_seq, 2)


if __name__ == "__main__":
    unittest.main()
