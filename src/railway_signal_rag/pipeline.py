"""End-to-end railway signal RAG pipeline orchestrator across all 7 domain subpackages."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from .core.signal_db import read_json_file, resolve_writable_state_dir
from .depot_acl_pruner import (
    AclEffect,
    AclPolicyRule,
    DepotAclPrunerService,
    DepotCredential,
    RuleClauseAccess,
)
from .interlock_turn_parser import (
    InterlockTurnParserService,
    TurnUtterance,
)
from .rail_rule_versioner import (
    MutationOutcome,
    RailRuleVersionerService,
    RuleMutationRequest,
    VersionedAclState,
    VersionedRuleState,
)
from .relay_span_verifier import (
    GroundableClause,
    RelaySpanVerifierService,
)
from .signal_hybrid_ranker import (
    FusionMode,
    RankingConfig,
    SignalCorpusDoc,
    SignalHybridRankerService,
)
from .signal_rag_journal import SignalRagJournalService
from .techrule_ttl_filter import (
    RevisionChainStatus,
    RuleRevisionRecord,
    TechRuleTtlFilterService,
)


def _default_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


class SignalRagEngine:
    """Coordinates turn parsing, ACL pruning, TTL filtering, hybrid ranking, verification, and journaling."""

    def __init__(
        self,
        project_root: str | Path | None = None,
        state_dir: str | Path | None = None,
    ) -> None:
        self.project_root = Path(project_root) if project_root is not None else _default_project_root()
        self.state_dir = resolve_writable_state_dir(state_dir)

        cfg_path = self.project_root / "configs" / "signal_rag_defaults.json"
        self.config: dict[str, Any] = read_json_file(cfg_path) if cfg_path.is_file() else {}

        corpus_path = self.project_root / "sample_data" / "signal_techrules_corpus.json"
        acl_path = self.project_root / "sample_data" / "depot_acl_policies.json"
        turns_path = self.project_root / "sample_data" / "interlock_fault_turns.json"

        raw_corpus = read_json_file(corpus_path) if corpus_path.is_file() else {"rules": []}
        raw_acl = read_json_file(acl_path) if acl_path.is_file() else {"rules": [], "credentials": []}
        raw_turns = read_json_file(turns_path) if turns_path.is_file() else {"dialogues": []}

        self.sample_dialogues: list[dict[str, Any]] = list(raw_turns.get("dialogues", []))
        self.credentials_by_id: dict[str, DepotCredential] = {
            c["operator_id"]: DepotCredential(
                operator_id=c["operator_id"],
                operator_name=c["operator_name"],
                bureau=c["bureau"],
                depot=c["depot"],
                workshop=c["workshop"],
                work_area=c["work_area"],
                line_code=c["line_code"],
                role=c["role"],
                clearance=c["clearance"],
            )
            for c in raw_acl.get("credentials", [])
        }

        seed_rules = [
            VersionedRuleState(
                rule_id=r["rule_id"],
                clause_family_id=r["clause_family_id"],
                revision_number=int(r["revision_number"]),
                status=r["status"],
                effective_from=r["effective_from"],
                effective_to=r["effective_to"],
                bureau=r["bureau"],
                depot=r["depot"],
                line_code=r["line_code"],
                clearance_level=r["clearance_level"],
                title=r["title"],
                subsystem=r["subsystem"],
                raw_text=r["raw_text"],
                logged_rank=int(r.get("logged_rank", 1)),
                logged_clicks=int(r.get("logged_clicks", 0)),
                logged_impressions=int(r.get("logged_impressions", 1)),
                row_version=int(r.get("row_version", 1)),
            )
            for r in raw_corpus.get("rules", [])
        ]
        seed_acls = [
            VersionedAclState(
                rule_id=a["rule_id"],
                effect=a["effect"],
                priority=int(a["priority"]),
                bureau=a["bureau"],
                depot=a["depot"],
                line_code=a["line_code"],
                max_clearance=a["max_clearance"],
                roles=tuple(a["roles"]),
                row_version=int(a.get("row_version", 1)),
            )
            for a in raw_acl.get("rules", [])
        ]

        parser_cfg = self.config.get("parser", {})
        ttl_cfg = self.config.get("ttl_filter", {})
        rank_cfg = self.config.get("ranker", {})
        ver_cfg = self.config.get("verifier", {})

        self.versioner = RailRuleVersionerService(
            state_dir=self.state_dir,
            initial_rules=seed_rules,
            initial_acls=seed_acls,
        )
        self.turn_parser = InterlockTurnParserService(
            max_coref_lookback_turns=int(parser_cfg.get("max_coref_lookback_turns", 4)),
            recency_decay=float(parser_cfg.get("recency_decay", 0.72)),
        )
        self.acl_pruner = DepotAclPrunerService()
        self.ttl_filter = TechRuleTtlFilterService(
            quarantine_overlapping=bool(ttl_cfg.get("quarantine_overlapping", True)),
        )
        self.hybrid_ranker = SignalHybridRankerService(
            RankingConfig(
                bm25_k1=float(rank_cfg.get("bm25_k1", 1.4)),
                bm25_b=float(rank_cfg.get("bm25_b", 0.75)),
                dense_dim=int(rank_cfg.get("dense_dim", 64)),
                fusion_mode=FusionMode(rank_cfg.get("fusion_mode", "rrf")),
                rrf_k=int(rank_cfg.get("rrf_k", 60)),
                zscore_clip=float(rank_cfg.get("zscore_clip", 4.0)),
                bm25_weight=float(rank_cfg.get("bm25_weight", 0.55)),
                dense_weight=float(rank_cfg.get("dense_weight", 0.45)),
                ips_eta=float(rank_cfg.get("ips_eta", 0.65)),
                ips_min_propensity=float(rank_cfg.get("ips_min_propensity", 0.08)),
                ips_boost_alpha=float(rank_cfg.get("ips_boost_alpha", 0.35)),
                temperature=float(rank_cfg.get("temperature", 1.65)),
                ood_min_cosine=float(rank_cfg.get("ood_min_cosine", 0.14)),
                ood_min_lex_overlap=float(rank_cfg.get("ood_min_lex_overlap", 0.08)),
                ood_energy_threshold=float(rank_cfg.get("ood_energy_threshold", 0.45)),
                top_k=int(rank_cfg.get("top_k", 5)),
            )
        )
        self.span_verifier = RelaySpanVerifierService(
            min_grounding_ratio=float(ver_cfg.get("min_grounding_ratio", 0.05)),
            max_claims=int(ver_cfg.get("max_claims", 6)),
        )
        self.journal = SignalRagJournalService(state_dir=self.state_dir)
        self._sync_downstream_catalogs()

    def _sync_downstream_catalogs(self) -> tuple[list[VersionedRuleState], list[VersionedAclState], Any]:
        rules, acls, snapshot = self.versioner.get_snapshot()
        acl_rules = [
            AclPolicyRule(
                rule_id=a.rule_id,
                effect=AclEffect(a.effect),
                priority=a.priority,
                bureau=a.bureau,
                depot=a.depot,
                line_code=a.line_code,
                max_clearance=a.max_clearance,
                roles=a.roles,
                row_version=a.row_version,
            )
            for a in acls
        ]
        rev_records = [
            RuleRevisionRecord(
                rule_id=r.rule_id,
                clause_family_id=r.clause_family_id,
                revision_number=r.revision_number,
                status=RevisionChainStatus(r.status),
                effective_from=r.effective_from,
                effective_to=r.effective_to,
                row_version=r.row_version,
            )
            for r in rules
        ]
        self.acl_pruner.update_policies(acl_rules)
        self.ttl_filter.update_revisions(rev_records)
        return rules, acls, snapshot

    def resolve_credential(self, credential_or_id: DepotCredential | str) -> DepotCredential:
        if isinstance(credential_or_id, DepotCredential):
            return credential_or_id
        if credential_or_id in self.credentials_by_id:
            return self.credentials_by_id[credential_or_id]
        raise KeyError(f"Unknown credential_id: {credential_or_id}")

    def query_troubleshooting(
        self,
        session_id: str,
        turns: Sequence[TurnUtterance],
        credential: DepotCredential | str,
        as_of_utc: str | None = None,
    ) -> dict[str, Any]:
        """Run full multi-turn RAG pipeline: parse -> ACL prune -> TTL filter -> rank -> verify -> journal."""
        cred = self.resolve_credential(credential)
        eval_ts = as_of_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        rules, _, snapshot = self._sync_downstream_catalogs()
        rules_by_id = {r.rule_id: r for r in rules}

        parsed = self.turn_parser.parse_dialogue(session_id=session_id, turns=turns)

        clause_access_list = [
            RuleClauseAccess(
                rule_id=r.rule_id,
                bureau=r.bureau,
                depot=r.depot,
                line_code=r.line_code,
                clearance_level=r.clearance_level,
            )
            for r in rules
        ]
        prune_report = self.acl_pruner.prune_clauses(cred, clause_access_list)
        allowed_set = set(prune_report.allowed_rule_ids)

        ttl_result = self.ttl_filter.filter_active_revisions(eval_ts)
        valid_set = set(ttl_result.valid_rule_ids)

        eligible_ids = sorted(allowed_set & valid_set)
        corpus_docs = [
            SignalCorpusDoc(
                rule_id=rid,
                title=rules_by_id[rid].title,
                subsystem=rules_by_id[rid].subsystem,
                raw_text=rules_by_id[rid].raw_text,
                logged_rank=rules_by_id[rid].logged_rank,
                logged_clicks=rules_by_id[rid].logged_clicks,
                logged_impressions=rules_by_id[rid].logged_impressions,
            )
            for rid in eligible_ids
        ]

        rank_resp = self.hybrid_ranker.rank(
            query_text=parsed.expanded_query or parsed.raw_text,
            docs=corpus_docs,
            policy_epoch_hash=snapshot.combined_epoch_hash,
        )

        groundable_clauses = [
            GroundableClause(
                rule_id=c.rule_id,
                clause_family_id=rules_by_id[c.rule_id].clause_family_id,
                revision_number=rules_by_id[c.rule_id].revision_number,
                status=rules_by_id[c.rule_id].status,
                title=c.title,
                subsystem=c.subsystem,
                raw_text=rules_by_id[c.rule_id].raw_text,
                calibrated_prob=c.calibrated_prob,
            )
            for c in rank_resp.candidates
        ]

        sheet = self.span_verifier.build_verified_sheet(
            session_id=session_id,
            query_terms=parsed.query_terms,
            clauses=groundable_clauses,
            policy_epoch_hash=snapshot.policy_epoch_hash,
            revision_epoch_hash=snapshot.revision_epoch_hash,
            ood_abstained=rank_resp.ood_abstained,
            ood_reason=rank_resp.rejection_reason,
        )

        cited_ids = tuple(dict.fromkeys(c.rule_id for c in sheet.citations))
        voucher = self.journal.log_voucher(
            session_id=session_id,
            operator_id=cred.operator_id,
            policy_epoch_hash=snapshot.policy_epoch_hash,
            revision_epoch_hash=snapshot.revision_epoch_hash,
            pruned_acl_count=len(prune_report.pruned_rule_ids),
            abolished_filtered_count=ttl_result.abolished_filtered_count,
            ood_abstained=rank_resp.ood_abstained,
            calibration_ece=rank_resp.calibration.ece,
            cited_rule_ids=cited_ids,
            status=sheet.status,
        )

        return {
            "voucher_id": voucher.voucher_id,
            "session_id": session_id,
            "operator_id": cred.operator_id,
            "as_of_utc": ttl_result.as_of_utc,
            "epoch_snapshot": asdict(snapshot),
            "parsed_query": {
                "raw_text": parsed.raw_text,
                "normalized_text": parsed.normalized_text,
                "expanded_query": parsed.expanded_query,
                "subsystems": list(parsed.subsystems),
                "coreference_count": len(parsed.coreference_links),
                "reason_codes": [rc.value for rc in parsed.reason_codes],
                "entities": [
                    {
                        "type": e.entity_type,
                        "canonical": e.canonical_name,
                        "char_start": e.span.char_start,
                        "char_end": e.span.char_end,
                        "byte_start": e.span.byte_start,
                        "byte_end": e.span.byte_end,
                        "raw_slice": e.span.raw_slice,
                    }
                    for e in parsed.entities
                ],
            },
            "acl_pruning": {
                "allowed_count": len(prune_report.allowed_rule_ids),
                "pruned_count": len(prune_report.pruned_rule_ids),
                "pruned_rule_ids": list(prune_report.pruned_rule_ids),
                "conflict_count": len(prune_report.conflicts),
                "cache_hit": prune_report.cache_hit,
            },
            "ttl_filtering": {
                "valid_count": len(ttl_result.valid_rule_ids),
                "abolished_filtered_count": ttl_result.abolished_filtered_count,
                "overlap_conflict_count": len(ttl_result.overlap_conflicts),
                "cache_hit": ttl_result.cache_hit,
            },
            "ranking": {
                "ood_abstained": rank_resp.ood_abstained,
                "rejection_reason": rank_resp.rejection_reason,
                "calibration": asdict(rank_resp.calibration),
                "candidates": [asdict(c) for c in rank_resp.candidates],
                "cache_hit": rank_resp.cache_hit,
            },
            "troubleshooting_sheet": {
                "status": sheet.status,
                "abstained": sheet.abstained,
                "cited_rule_ids": list(cited_ids),
                "summary_steps": list(sheet.summary_steps),
                "citations": [asdict(c) for c in sheet.citations],
                "diagnostics": [asdict(d) for d in sheet.diagnostics],
            },
        }

    def mutate_and_propagate(self, request: RuleMutationRequest) -> dict[str, Any]:
        """Apply optimistic-locked rule/ACL mutation and propagate cache invalidations downstream."""
        outcome: MutationOutcome = self.versioner.mutate(request)
        if outcome.accepted and outcome.propagation is not None:
            self._sync_downstream_catalogs()
            self.hybrid_ranker.invalidate_cache(outcome.snapshot.combined_epoch_hash)
            if request.target_kind == "ACL_RULE":
                self.acl_pruner.invalidate_cache(outcome.snapshot.policy_epoch_hash)
            elif request.target_kind == "TECH_RULE":
                self.ttl_filter.invalidate_cache(outcome.snapshot.revision_epoch_hash)

            self.journal.log_invalidation(
                event_id=outcome.propagation.event_id,
                target_kind=outcome.propagation.target_kind,
                rule_id=outcome.propagation.rule_id,
                new_version=outcome.propagation.new_version,
                new_policy_epoch_hash=outcome.propagation.new_policy_epoch_hash,
                new_revision_epoch_hash=outcome.propagation.new_revision_epoch_hash,
                invalidated_modules=outcome.propagation.invalidate_targets,
                reason=outcome.propagation.reason,
            )

        return {
            "accepted": outcome.accepted,
            "reason_code": outcome.reason_code,
            "rule_id": outcome.rule_id,
            "current_version": outcome.current_version,
            "detail": outcome.detail,
            "invalidated_modules": list(outcome.invalidated_modules),
            "epoch_snapshot": asdict(outcome.snapshot),
            "propagation": asdict(outcome.propagation) if outcome.propagation else None,
        }

    def run_demo_suite(self) -> dict[str, Any]:
        """Run end-to-end sample dialogues and return verified troubleshooting sheets plus reconciliation."""
        outputs: list[dict[str, Any]] = []
        for dlg in self.sample_dialogues[:2]:
            turns = [
                TurnUtterance(turn_index=int(t["turn_index"]), speaker=t["speaker"], text=t["text"])
                for t in dlg["turns"]
            ]
            res = self.query_troubleshooting(
                session_id=dlg["session_id"],
                turns=turns,
                credential=dlg["credential_id"],
                as_of_utc=dlg.get("as_of_utc"),
            )
            outputs.append(res)

        rules, _, snapshot = self.versioner.get_snapshot()
        abolished_ids = {r.rule_id for r in rules if r.status in {"ABOLISHED", "REVOKED", "SUPERSEDED"}}
        reconcile = self.journal.reconcile(abolished_ids, snapshot.revision_epoch_hash)
        manifest = self.journal.export_json_manifest()
        return {
            "mode": "demo",
            "dialogue_results": outputs,
            "reconciliation": asdict(reconcile),
            "manifest": asdict(manifest),
        }

    def run_degraded_suite(self) -> dict[str, Any]:
        """Demonstrate OOD rejection, stale-version optimistic lock rejection, and revocation propagation."""
        ood_dlg = next((d for d in self.sample_dialogues if "OOD" in d["session_id"]), None)
        if ood_dlg is None:
            ood_turns = [TurnUtterance(turn_index=1, speaker="OP-BJN-101", text="今天食堂午饭红烧肉菜谱")]
            ood_cred = "OP-BJN-101"
            ood_sid = "DLG-OOD-FALLBACK"
            ood_ts = "2026-06-15T11:00:00Z"
        else:
            ood_turns = [
                TurnUtterance(turn_index=int(t["turn_index"]), speaker=t["speaker"], text=t["text"])
                for t in ood_dlg["turns"]
            ]
            ood_cred = ood_dlg["credential_id"]
            ood_sid = ood_dlg["session_id"]
            ood_ts = ood_dlg.get("as_of_utc", "2026-06-15T11:00:00Z")

        ood_result = self.query_troubleshooting(
            session_id=ood_sid,
            turns=ood_turns,
            credential=ood_cred,
            as_of_utc=ood_ts,
        )

        # Warm cache with an active ZPW-2000A query, then abolish TG-ZPW2000A-OVERLAP-R4 and test stale write
        warm_turns = [
            TurnUtterance(turn_index=1, speaker="OP-BJN-101", text="ZPW-2000A 2600Hz 载频红光带闪现如何检查SVA")
        ]
        warm_first = self.query_troubleshooting(
            session_id="DLG-CACHE-WARM",
            turns=warm_turns,
            credential="OP-BJN-101",
            as_of_utc="2026-06-15T12:00:00Z",
        )
        warm_cached = self.query_troubleshooting(
            session_id="DLG-CACHE-WARM",
            turns=warm_turns,
            credential="OP-BJN-101",
            as_of_utc="2026-06-15T12:00:00Z",
        )

        # Optimistic lock: read current version, submit valid revocation, then submit stale version
        rules, _, _ = self.versioner.get_snapshot()
        target_rule = next(r for r in rules if r.rule_id == "TG-ZPW2000A-OVERLAP-R4")
        revocation = self.mutate_and_propagate(
            RuleMutationRequest(
                target_kind="TECH_RULE",
                rule_id=target_rule.rule_id,
                expected_version=target_rule.row_version,
                new_status="ABOLISHED",
                new_effective_to="2026-06-15T11:30:00Z",
                reason="Simulated emergency abolition in degraded mode",
            )
        )
        stale_attempt = self.mutate_and_propagate(
            RuleMutationRequest(
                target_kind="TECH_RULE",
                rule_id=target_rule.rule_id,
                expected_version=target_rule.row_version,  # stale version!
                new_status="ACTIVE",
                reason="Stale client rollback attempt",
            )
        )
        post_revocation = self.query_troubleshooting(
            session_id="DLG-POST-REVOCATION",
            turns=warm_turns,
            credential="OP-BJN-101",
            as_of_utc="2026-06-15T12:00:00Z",
        )

        return {
            "mode": "degraded",
            "ood_rejection": ood_result,
            "cache_hit_before_mutation": warm_cached["ranking"]["cache_hit"],
            "revocation_propagation": revocation,
            "stale_version_rejected": stale_attempt,
            "post_revocation_cache_hit": post_revocation["ranking"]["cache_hit"],
            "post_revocation_cited_rules": post_revocation["troubleshooting_sheet"]["cited_rule_ids"],
            "warm_first_cited_rules": warm_first["troubleshooting_sheet"]["cited_rule_ids"],
        }


def serialize_json(payload: Any) -> str:
    """Serialize response dictionaries cleanly to UTF-8 JSON."""
    return json.dumps(payload, ensure_ascii=False, indent=2)
