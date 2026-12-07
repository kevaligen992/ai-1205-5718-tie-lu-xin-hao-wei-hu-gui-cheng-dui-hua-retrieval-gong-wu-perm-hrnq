"""Order-invariant ACL rule matching and deny-overrides-allow priority arbitration."""

from __future__ import annotations

import hashlib
import json
from typing import Sequence

from .contracts import (
    CLEARANCE_RANK,
    AclConflictRecord,
    AclEffect,
    AclPolicyRule,
    DepotCredential,
    PruneDecision,
    RuleClauseAccess,
)


def compute_policy_hash(rules: Sequence[AclPolicyRule]) -> str:
    """Compute order-independent canonical SHA-256 over the active ACL rule set."""
    normalized = sorted(
        (
            {
                "rule_id": r.rule_id,
                "effect": r.effect.value,
                "priority": r.priority,
                "bureau": r.bureau,
                "depot": r.depot,
                "line_code": r.line_code,
                "max_clearance": r.max_clearance,
                "roles": sorted(r.roles),
                "row_version": r.row_version,
            }
            for r in rules
        ),
        key=lambda item: item["rule_id"],
    )
    payload = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _scope_matches(rule_scope: str, target_scope: str) -> bool:
    return rule_scope == "ALL" or target_scope == "ALL" or rule_scope == target_scope


def _rule_specificity(rule: AclPolicyRule) -> int:
    score = 0
    if rule.bureau != "ALL":
        score += 1
    if rule.depot != "ALL":
        score += 2
    if rule.line_code != "ALL":
        score += 2
    score += len(rule.roles)
    return score


def _matches_credential_and_clause(
    rule: AclPolicyRule,
    credential: DepotCredential,
    clause: RuleClauseAccess,
) -> bool:
    if credential.role not in rule.roles:
        return False
    if not _scope_matches(rule.bureau, credential.bureau) or not _scope_matches(rule.bureau, clause.bureau):
        return False
    if not _scope_matches(rule.depot, credential.depot) or not _scope_matches(rule.depot, clause.depot):
        return False
    if not _scope_matches(rule.line_code, credential.line_code) or not _scope_matches(rule.line_code, clause.line_code):
        return False
    clause_rank = CLEARANCE_RANK.get(clause.clearance_level, 99)
    cred_rank = CLEARANCE_RANK.get(credential.clearance, -1)
    rule_max_rank = CLEARANCE_RANK.get(rule.max_clearance, -1)
    if rule.effect == AclEffect.ALLOW:
        return clause_rank <= cred_rank and clause_rank <= rule_max_rank
    # For DENY rules, matching the restricted tier (or higher) triggers denial
    return clause_rank >= rule_max_rank or clause_rank > cred_rank


def _credential_covers_clause_scope(
    credential: DepotCredential,
    clause: RuleClauseAccess,
) -> bool:
    """Ensure cross-depot / cross-bureau / higher-clearance clauses cannot leak via wildcard ALLOW."""
    if clause.bureau != "ALL" and clause.bureau != credential.bureau:
        return False
    if clause.depot != "ALL" and clause.depot != credential.depot:
        return False
    if clause.line_code != "ALL" and clause.line_code != credential.line_code:
        return False
    clause_rank = CLEARANCE_RANK.get(clause.clearance_level, 99)
    cred_rank = CLEARANCE_RANK.get(credential.clearance, -1)
    return clause_rank <= cred_rank


def arbitrate_clause_access(
    credential: DepotCredential,
    clause: RuleClauseAccess,
    rules: Sequence[AclPolicyRule],
) -> tuple[PruneDecision, AclConflictRecord | None]:
    """Deterministically arbitrate ALLOW/DENY policies independent of rule list order."""
    if not _credential_covers_clause_scope(credential, clause):
        # Still evaluate matching DENY rules to record explicit denial attribution if any
        deny_hits = [
            r for r in rules
            if r.effect == AclEffect.DENY and _matches_credential_and_clause(r, credential, clause)
        ]
        deny_hits.sort(key=lambda r: (-r.priority, -_rule_specificity(r), r.rule_id))
        if deny_hits:
            return (
                PruneDecision(
                    clause_rule_id=clause.rule_id,
                    allowed=False,
                    deciding_rule_id=deny_hits[0].rule_id,
                    reason_code="ACL_DENY_EXPLICIT",
                ),
                None,
            )
        return (
            PruneDecision(
                clause_rule_id=clause.rule_id,
                allowed=False,
                deciding_rule_id="BOUNDARY_ISOLATION",
                reason_code="ACL_DEPOT_OR_CLEARANCE_MISMATCH",
            ),
            None,
        )

    matched_allow: list[AclPolicyRule] = []
    matched_deny: list[AclPolicyRule] = []
    for rule in rules:
        if _matches_credential_and_clause(rule, credential, clause):
            if rule.effect == AclEffect.DENY:
                matched_deny.append(rule)
            else:
                matched_allow.append(rule)

    matched_allow.sort(key=lambda r: (-r.priority, -_rule_specificity(r), r.rule_id))
    matched_deny.sort(key=lambda r: (-r.priority, -_rule_specificity(r), r.rule_id))

    if matched_deny and matched_allow:
        top_deny = matched_deny[0]
        top_allow = matched_allow[0]
        # Deterministic deny-overrides-allow unless allow has strictly higher explicit priority tier
        if top_deny.priority >= top_allow.priority:
            conflict = AclConflictRecord(
                clause_rule_id=clause.rule_id,
                allow_rule_ids=tuple(r.rule_id for r in matched_allow),
                deny_rule_ids=tuple(r.rule_id for r in matched_deny),
                winning_rule_id=top_deny.rule_id,
                winning_effect=AclEffect.DENY,
                arbitration_reason="DENY_OVERRIDES_ALLOW_AT_PRIORITY_TIE_OR_HIGHER",
            )
            return (
                PruneDecision(
                    clause_rule_id=clause.rule_id,
                    allowed=False,
                    deciding_rule_id=top_deny.rule_id,
                    reason_code="ACL_DENY_CONFLICT_OVERRIDE",
                ),
                conflict,
            )
        conflict = AclConflictRecord(
            clause_rule_id=clause.rule_id,
            allow_rule_ids=tuple(r.rule_id for r in matched_allow),
            deny_rule_ids=tuple(r.rule_id for r in matched_deny),
            winning_rule_id=top_allow.rule_id,
            winning_effect=AclEffect.ALLOW,
            arbitration_reason="ALLOW_STRICTLY_HIGHER_PRIORITY_TIER",
        )
        return (
            PruneDecision(
                clause_rule_id=clause.rule_id,
                allowed=True,
                deciding_rule_id=top_allow.rule_id,
                reason_code="ACL_ALLOW_PRIORITY_OVERRIDE",
            ),
            conflict,
        )

    if matched_deny:
        top_deny = matched_deny[0]
        return (
            PruneDecision(
                clause_rule_id=clause.rule_id,
                allowed=False,
                deciding_rule_id=top_deny.rule_id,
                reason_code="ACL_DENY_MATCHED",
            ),
            None,
        )

    if matched_allow:
        top_allow = matched_allow[0]
        return (
            PruneDecision(
                clause_rule_id=clause.rule_id,
                allowed=True,
                deciding_rule_id=top_allow.rule_id,
                reason_code="ACL_ALLOW_MATCHED",
            ),
            None,
        )

    return (
        PruneDecision(
            clause_rule_id=clause.rule_id,
            allowed=False,
            deciding_rule_id="DEFAULT_DENY",
            reason_code="ACL_DEFAULT_DENY",
        ),
        None,
    )
