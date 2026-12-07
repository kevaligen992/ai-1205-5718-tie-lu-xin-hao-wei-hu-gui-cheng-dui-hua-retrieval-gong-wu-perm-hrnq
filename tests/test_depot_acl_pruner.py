"""Standalone unit tests for depot_acl_pruner."""

from __future__ import annotations

import random
import unittest

from railway_signal_rag.depot_acl_pruner import (
    AclEffect,
    AclPolicyRule,
    DepotAclPrunerService,
    DepotCredential,
    RuleClauseAccess,
)


class TestDepotAclPruner(unittest.TestCase):
    """Verify deterministic deny-overrides-allow arbitration and policy-hash cache invalidation."""

    def setUp(self) -> None:
        self.duty_cred = DepotCredential(
            operator_id="OP-BJN-101",
            operator_name="北京南值班员",
            bureau="北京局",
            depot="北京电务段",
            workshop="高铁信号车间",
            work_area="北京南工区",
            line_code="京沪高铁",
            role="SIGNAL_DUTY",
            clearance="HIGH_SPEED_RESTRICTED",
        )
        self.rules = [
            AclPolicyRule("R-ALLOW-HS", AclEffect.ALLOW, 100, "北京局", "北京电务段", "京沪高铁", "HIGH_SPEED_RESTRICTED", ("SIGNAL_DUTY",)),
            AclPolicyRule("R-ALLOW-CORE", AclEffect.ALLOW, 120, "北京局", "北京电务段", "京沪高铁", "INTERLOCK_CORE", ("SIGNAL_DUTY", "TECH_ENGINEER")),
            AclPolicyRule("R-DENY-DUTY-CORE", AclEffect.DENY, 120, "北京局", "北京电务段", "京沪高铁", "INTERLOCK_CORE", ("SIGNAL_DUTY",)),
        ]
        self.clauses = [
            RuleClauseAccess("C-HS", "北京局", "北京电务段", "京沪高铁", "HIGH_SPEED_RESTRICTED"),
            RuleClauseAccess("C-CORE", "北京局", "北京电务段", "京沪高铁", "INTERLOCK_CORE"),
            RuleClauseAccess("C-SH-OTHER", "上海局", "南京电务段", "沪宁城际", "DEPOT_INTERNAL"),
        ]

    def test_deny_overrides_allow_order_invariance(self) -> None:
        """Shuffling ACL rule order must yield identical decisions and conflict traces."""
        conflicting_rules = list(self.rules) + [
            AclPolicyRule("R-DENY-HS-TEMP", AclEffect.DENY, 120, "北京局", "北京电务段", "京沪高铁", "HIGH_SPEED_RESTRICTED", ("SIGNAL_DUTY",)),
        ]
        baseline = DepotAclPrunerService(conflicting_rules).prune_clauses(self.duty_cred, self.clauses)
        self.assertEqual(baseline.allowed_rule_ids, ())
        self.assertEqual(set(baseline.pruned_rule_ids), {"C-HS", "C-CORE", "C-SH-OTHER"})
        self.assertEqual(len(baseline.conflicts), 1)
        self.assertEqual(baseline.conflicts[0].winning_effect, AclEffect.DENY)

        rng = random.Random(2026)
        for _ in range(8):
            shuffled = list(conflicting_rules)
            rng.shuffle(shuffled)
            res = DepotAclPrunerService(shuffled).prune_clauses(self.duty_cred, self.clauses)
            self.assertEqual(res.allowed_rule_ids, baseline.allowed_rule_ids)
            self.assertEqual(res.pruned_rule_ids, baseline.pruned_rule_ids)
            self.assertEqual(res.policy_epoch_hash, baseline.policy_epoch_hash)

    def test_cross_depot_clause_isolation_prevents_wildcard_leak(self) -> None:
        """Wildcard ALLOW rules must never grant access to another bureau or depot's clause."""
        wildcard_allow = [
            AclPolicyRule("R-PUB", AclEffect.ALLOW, 10, "ALL", "ALL", "ALL", "HIGH_SPEED_RESTRICTED", ("SIGNAL_DUTY",))
        ]
        svc = DepotAclPrunerService(wildcard_allow)
        report = svc.prune_clauses(self.duty_cred, self.clauses)
        self.assertIn("C-HS", report.allowed_rule_ids)
        self.assertNotIn("C-SH-OTHER", report.allowed_rule_ids)

    def test_strictly_higher_priority_allow_overrides_lower_deny(self) -> None:
        """Explicitly higher priority ALLOW tier overrides lower-priority DENY and logs conflict."""
        rules = [
            AclPolicyRule("R-DENY-LOW", AclEffect.DENY, 50, "北京局", "北京电务段", "京沪高铁", "HIGH_SPEED_RESTRICTED", ("SIGNAL_DUTY",)),
            AclPolicyRule("R-ALLOW-EMERG", AclEffect.ALLOW, 200, "北京局", "北京电务段", "京沪高铁", "HIGH_SPEED_RESTRICTED", ("SIGNAL_DUTY",)),
        ]
        report = DepotAclPrunerService(rules).prune_clauses(self.duty_cred, [self.clauses[0]])
        self.assertEqual(report.allowed_rule_ids, ("C-HS",))
        self.assertEqual(report.conflicts[0].winning_rule_id, "R-ALLOW-EMERG")

    def test_default_deny_when_no_rule_matches_role(self) -> None:
        """Unknown duty role falls back to DEFAULT_DENY."""
        unknown_cred = DepotCredential(
            "OP-X", "访客", "北京局", "北京电务段", "车间", "工区", "京沪高铁", "GUEST_ROLE", "PUBLIC"
        )
        report = DepotAclPrunerService(self.rules).prune_clauses(unknown_cred, self.clauses)
        self.assertEqual(report.allowed_rule_ids, ())
        self.assertTrue(all(d.reason_code == "ACL_DEFAULT_DENY" or not d.allowed for d in report.decisions))

    def test_policy_update_invalidates_cache_by_hash(self) -> None:
        """Tightening ACL policy immediately changes policy_epoch_hash and clears stale cache."""
        svc = DepotAclPrunerService(self.rules)
        first = svc.prune_clauses(self.duty_cred, self.clauses)
        second = svc.prune_clauses(self.duty_cred, self.clauses)
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)

        tightened = list(self.rules) + [
            AclPolicyRule("R-DENY-HS", AclEffect.DENY, 300, "北京局", "北京电务段", "京沪高铁", "HIGH_SPEED_RESTRICTED", ("SIGNAL_DUTY",))
        ]
        old_hash = svc.policy_epoch_hash
        new_hash = svc.update_policies(tightened)
        self.assertNotEqual(old_hash, new_hash)
        after = svc.prune_clauses(self.duty_cred, self.clauses)
        self.assertFalse(after.cache_hit)
        self.assertEqual(after.allowed_rule_ids, ())

    def test_explicit_invalidate_cache_increments_counter(self) -> None:
        """Explicit invalidate_cache clears entries and increments invalidation counter."""
        svc = DepotAclPrunerService(self.rules)
        svc.prune_clauses(self.duty_cred, self.clauses)
        cleared = svc.invalidate_cache()
        self.assertEqual(cleared, 1)
        self.assertEqual(svc.invalidation_count, 1)


if __name__ == "__main__":
    unittest.main()
