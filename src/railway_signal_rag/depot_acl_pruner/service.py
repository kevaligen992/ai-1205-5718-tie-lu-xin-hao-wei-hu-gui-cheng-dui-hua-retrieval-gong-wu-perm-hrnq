"""Public facade service for pre-retrieval depot ACL pruning with policy-hash cache invalidation."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from typing import Sequence

from .acl_pruner import arbitrate_clause_access, compute_policy_hash
from .contracts import (
    AclConflictRecord,
    AclPolicyRule,
    DepotCredential,
    PruneDecision,
    PruneReport,
    RuleClauseAccess,
)


class DepotAclPrunerService:
    """Prunes unauthorized regulation clauses prior to retrieval and tracks policy epochs."""

    def __init__(self, initial_rules: Sequence[AclPolicyRule] = ()) -> None:
        self._rules: tuple[AclPolicyRule, ...] = tuple(sorted(initial_rules, key=lambda r: r.rule_id))
        self._policy_epoch_hash: str = compute_policy_hash(self._rules)
        self._cache: dict[tuple[str, str, str], PruneReport] = {}
        self.invalidation_count: int = 0

    @property
    def policy_epoch_hash(self) -> str:
        return self._policy_epoch_hash

    @property
    def rules(self) -> tuple[AclPolicyRule, ...]:
        return self._rules

    def update_policies(self, new_rules: Sequence[AclPolicyRule]) -> str:
        """Replace active ACL rules and invalidate cached prune reports if policy hash changed."""
        sorted_rules = tuple(sorted(new_rules, key=lambda r: r.rule_id))
        new_hash = compute_policy_hash(sorted_rules)
        if new_hash != self._policy_epoch_hash:
            self._rules = sorted_rules
            self._policy_epoch_hash = new_hash
            self._cache.clear()
            self.invalidation_count += 1
        return self._policy_epoch_hash

    def invalidate_cache(self, expected_policy_hash: str | None = None) -> int:
        """Explicitly invalidate cached decisions when upstream policy version changes."""
        cleared = len(self._cache)
        self._cache.clear()
        if expected_policy_hash:
            self._policy_epoch_hash = expected_policy_hash
        self.invalidation_count += 1
        return cleared

    @staticmethod
    def _catalog_digest(credential: DepotCredential, clauses: Sequence[RuleClauseAccess]) -> str:
        raw = "|".join(
            [
                credential.operator_id,
                credential.bureau,
                credential.depot,
                credential.line_code,
                credential.role,
                credential.clearance,
            ]
            + [
                f"{c.rule_id}:{c.bureau}:{c.depot}:{c.line_code}:{c.clearance_level}"
                for c in sorted(clauses, key=lambda x: x.rule_id)
            ]
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    def prune_clauses(
        self,
        credential: DepotCredential,
        clauses: Sequence[RuleClauseAccess],
    ) -> PruneReport:
        """Evaluate every clause against the operator credential and current ACL policy epoch."""
        catalog_sig = self._catalog_digest(credential, clauses)
        cache_key = (self._policy_epoch_hash, credential.operator_id, catalog_sig)
        cached = self._cache.get(cache_key)
        if cached is not None:
            return replace(cached, cache_hit=True)

        decisions: list[PruneDecision] = []
        allowed_ids: list[str] = []
        pruned_ids: list[str] = []
        conflicts: list[AclConflictRecord] = []

        for clause in sorted(clauses, key=lambda c: c.rule_id):
            decision, conflict = arbitrate_clause_access(credential, clause, self._rules)
            decisions.append(decision)
            if decision.allowed:
                allowed_ids.append(clause.rule_id)
            else:
                pruned_ids.append(clause.rule_id)
            if conflict is not None:
                conflicts.append(conflict)

        report = PruneReport(
            policy_epoch_hash=self._policy_epoch_hash,
            operator_id=credential.operator_id,
            total_clauses=len(clauses),
            allowed_rule_ids=tuple(allowed_ids),
            pruned_rule_ids=tuple(pruned_ids),
            decisions=tuple(decisions),
            conflicts=tuple(conflicts),
            cache_hit=False,
        )
        self._cache[cache_key] = report
        return report
