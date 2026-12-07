"""Public facade service for SQLite WAL rule/ACL version management."""

from __future__ import annotations

from pathlib import Path
from typing import Sequence

from ..core.signal_db import open_wal_sqlite, resolve_writable_state_dir
from .contracts import (
    MutationOutcome,
    PolicyEpochSnapshot,
    RuleMutationRequest,
    VersionedAclState,
    VersionedRuleState,
)
from .rule_wal import (
    build_epoch_snapshot,
    execute_optimistic_mutation,
    init_versioner_schema,
    load_rules_and_acls,
    seed_catalog_if_empty,
)


class RailRuleVersionerService:
    """Manages versioned regulation revisions and depot ACL policies with WAL optimistic locking."""

    def __init__(
        self,
        state_dir: str | Path | None = None,
        initial_rules: Sequence[VersionedRuleState] = (),
        initial_acls: Sequence[VersionedAclState] = (),
    ) -> None:
        self.state_dir = resolve_writable_state_dir(state_dir)
        self.db_path = self.state_dir / "rail_rule_versioner.sqlite3"
        conn = open_wal_sqlite(self.db_path)
        try:
            init_versioner_schema(conn)
            seed_catalog_if_empty(conn, initial_rules, initial_acls)
        finally:
            conn.close()

    def get_snapshot(self) -> tuple[list[VersionedRuleState], list[VersionedAclState], PolicyEpochSnapshot]:
        """Return current rules, ACLs, and canonical epoch hashes."""
        conn = open_wal_sqlite(self.db_path)
        try:
            rules, acls, seq = load_rules_and_acls(conn)
            return rules, acls, build_epoch_snapshot(rules, acls, seq)
        finally:
            conn.close()

    def mutate(self, request: RuleMutationRequest) -> MutationOutcome:
        """Apply an optimistic-locked mutation to a tech rule or ACL policy."""
        return execute_optimistic_mutation(self.db_path, request)

    def abolish_rule(
        self,
        rule_id: str,
        expected_version: int,
        effective_to: str | None = None,
        reason: str = "Abolished by railway bureau technical notice",
    ) -> MutationOutcome:
        """Abolish an obsolete regulation revision under optimistic version control."""
        return self.mutate(
            RuleMutationRequest(
                target_kind="TECH_RULE",
                rule_id=rule_id,
                expected_version=expected_version,
                new_status="ABOLISHED",
                new_effective_to=effective_to,
                reason=reason,
            )
        )

    def tighten_acl_rule(
        self,
        rule_id: str,
        expected_version: int,
        new_effect: str = "DENY",
        new_priority: int | None = None,
        new_max_clearance: str | None = None,
        reason: str = "Tightened depot clearance boundary",
    ) -> MutationOutcome:
        """Tighten an ACL policy rule under optimistic version control."""
        return self.mutate(
            RuleMutationRequest(
                target_kind="ACL_RULE",
                rule_id=rule_id,
                expected_version=expected_version,
                new_effect=new_effect,
                new_priority=new_priority,
                new_max_clearance=new_max_clearance,
                reason=reason,
            )
        )
