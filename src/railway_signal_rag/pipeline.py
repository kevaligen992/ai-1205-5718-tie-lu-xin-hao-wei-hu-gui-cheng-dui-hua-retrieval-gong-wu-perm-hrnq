"""End-to-end railway signal RAG pipeline orchestrator across all 7 domain subpackages."""

from __future__ import annotations

import json
import tempfile
import uuid
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from .core.signal_db import atomic_write_json, read_json_file, resolve_writable_state_dir
from .credential_downgrade import (
    CredentialDowngradeRequest,
    CredentialDowngradeService,
)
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
from .issuance_signing import (
    AdjudicationContext,
    ClauseMeta,
    IssuanceSigningService,
    IssuanceStatus,
)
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
        # Mutable personal credentials (downgrade state) and per-query issuance registry.
        self.credential_downgrade = CredentialDowngradeService(
            state_dir=self.state_dir,
            seed_credentials=tuple(self.credentials_by_id.values()),
        )
        self.issuance_signing = IssuanceSigningService(state_dir=self.state_dir)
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
            # An explicit credential object is a caller-pinned snapshot.
            return credential_or_id
        current = self.credential_downgrade.get_credential(credential_or_id)
        if current is not None:
            # Always authorize against the latest committed personal clearance,
            # including a downgrade that landed mid-query.
            return current
        if credential_or_id in self.credentials_by_id:
            return self.credentials_by_id[credential_or_id]
        raise KeyError(f"Unknown credential_id: {credential_or_id}")

    def query_troubleshooting(
        self,
        session_id: str,
        turns: Sequence[TurnUtterance],
        credential: DepotCredential | str,
        as_of_utc: str | None = None,
        query_id: str | None = None,
        authorization_hook: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Run full multi-turn RAG pipeline: parse -> ACL prune -> TTL filter -> rank -> verify -> adjudicate -> journal."""
        eval_ts = as_of_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        rules, _, snapshot = self._sync_downstream_catalogs()
        rules_by_id = {r.rule_id: r for r in rules}

        parsed = self.turn_parser.parse_dialogue(session_id=session_id, turns=turns)

        # Authorization boundary barrier: a downgrade committed inside this hook (or by a
        # concurrent actor while the query is paused here) is observed by the credential
        # resolution and ACL pruning that follow, so the mid-query downgrade governs.
        if authorization_hook is not None:
            authorization_hook()

        cred = self.resolve_credential(credential)
        cred_state = self.credential_downgrade.get_state(cred.operator_id)
        credential_version = cred_state.credential_version if cred_state is not None else 1
        active_downgrade_id = cred_state.last_downgrade_id if cred_state is not None else None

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

        # ---- Issuance adjudication: decide which content can still be signed ----
        clause_meta = {
            r.rule_id: ClauseMeta(
                rule_id=r.rule_id,
                clause_family_id=r.clause_family_id,
                subsystem=r.subsystem,
                clearance_level=r.clearance_level,
                bureau=r.bureau,
                depot=r.depot,
                line_code=r.line_code,
                title=r.title,
                raw_text=r.raw_text,
            )
            for r in rules
        }
        acl_decisions = {d.clause_rule_id: d for d in prune_report.decisions}
        prior_issuance = self.issuance_signing.read_issuance(query_id) if query_id else None
        verdict_ctx = AdjudicationContext(
            query_id=query_id,
            session_id=session_id,
            query_text=parsed.expanded_query or parsed.raw_text,
            operator_id=cred.operator_id,
            credential_clearance=cred.clearance,
            credential_version=credential_version,
            downgrade_id=active_downgrade_id,
            recorded_at_utc=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            sheet=sheet,
            clause_meta=clause_meta,
            acl_decisions=acl_decisions,
            candidate_titles=[(c.rule_id, c.title) for c in rank_resp.candidates],
            prior_issuance=prior_issuance,
        )
        verdict = self.issuance_signing.adjudicate(verdict_ctx)
        if query_id is not None:
            verdict = self.issuance_signing.record(verdict)

        return {
            "voucher_id": voucher.voucher_id,
            "query_id": query_id,
            "session_id": session_id,
            "operator_id": cred.operator_id,
            "credential_state": {
                "operator_id": cred.operator_id,
                "clearance": cred.clearance,
                "credential_version": credential_version,
                "last_downgrade_id": active_downgrade_id,
            },
            "as_of_utc": ttl_result.as_of_utc,
            "epoch_snapshot": asdict(snapshot),
            "issuance": verdict.to_dict(),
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

    # ------------------------------------------------------------------
    # Personal credential downgrade + same-query issuance read-back
    # ------------------------------------------------------------------

    def apply_credential_downgrade(
        self, request: CredentialDowngradeRequest
    ) -> dict[str, Any]:
        """Apply an idempotent personal-credential downgrade and propagate cache/audit effects."""
        outcome = self.credential_downgrade.apply_downgrade(request)
        journal_event_id: str | None = None
        if outcome.applied:
            _, _, snapshot = self.versioner.get_snapshot()
            # Personal clearance is part of the ACL cache digest and ranker corpus;
            # clear defensively so no stale pre-downgrade decision can be reused.
            self.acl_pruner.invalidate_cache()
            self.hybrid_ranker.invalidate_cache(snapshot.combined_epoch_hash)
            invalidation = self.journal.log_invalidation(
                event_id=outcome.event_id or f"CRED-EVT-{uuid.uuid4().hex[:12]}",
                target_kind="PERSONAL_CREDENTIAL",
                rule_id=request.credential_id,
                new_version=outcome.credential_version_after or 0,
                new_policy_epoch_hash=snapshot.policy_epoch_hash,
                new_revision_epoch_hash=snapshot.revision_epoch_hash,
                invalidated_modules=("depot_acl_pruner", "signal_hybrid_ranker"),
                reason=(
                    f"Personal credential downgrade {outcome.from_clearance}->"
                    f"{outcome.to_clearance} key={request.downgrade_id}: {request.reason}"
                ),
            )
            journal_event_id = invalidation.event_id
        return {"outcome": outcome.to_dict(), "journal_event_id": journal_event_id}

    def deliver_credential_downgrade_with_timeout_retry(
        self, request: CredentialDowngradeRequest
    ) -> dict[str, Any]:
        """Deliver one downgrade with a simulated first-attempt timeout and same-key retry.

        The first attempt commits server-side but its response is lost (timeout); the
        retry carries the same ``downgrade_id`` and must be an idempotent replay, so the
        credential clearance/version and event log change exactly once.
        """
        first = self.apply_credential_downgrade(request)
        first_outcome = first["outcome"]
        second = self.apply_credential_downgrade(request)
        second_outcome = second["outcome"]
        event_count = self.credential_downgrade.event_count_for_key(request.downgrade_id)
        applied_once = (
            bool(first_outcome["applied"])
            and bool(second_outcome["replayed"])
            and not bool(second_outcome["applied"])
            and event_count == 1
            and first_outcome["credential_version_after"]
            == second_outcome["credential_version_after"]
        )
        return {
            "downgrade_id": request.downgrade_id,
            "credential_id": request.credential_id,
            "transport": "timeout_then_idempotent_retry",
            "attempts": [
                {
                    "attempt": 1,
                    "transport_result": "TIMEOUT_AFTER_SERVER_COMMIT",
                    "delivery_timeout": True,
                    "result": first,
                },
                {
                    "attempt": 2,
                    "transport_result": "IDEMPOTENT_RETRY",
                    "delivery_timeout": False,
                    "result": second,
                },
            ],
            "applied_once": applied_once,
            "credential_event_count": event_count,
            "replay_count": 1 if second_outcome["replayed"] else 0,
            "final_outcome": second_outcome,
        }

    def read_issuance(self, query_id: str, seq: int | None = None) -> dict[str, Any] | None:
        """Read back one signed issuance document for a stable query identity."""
        return self.issuance_signing.read_issuance(query_id, seq)

    def read_issuance_history(self, query_id: str) -> list[dict[str, Any]]:
        """Read back every signing of the same question in sequence order."""
        return self.issuance_signing.read_history(query_id)

    def run_credential_downgrade_drill(self, case_path: str | Path | None = None) -> dict[str, Any]:
        """Run the canonical mixed general+section sample through before/after downgrade read-back.

        Timeline: (1) sign the same mixed question under the original credential;
        (2) deliver the downgrade with a timeout-retry of the same idempotency key;
        (3) re-run/read-back the same question under the downgraded credential;
        (4) exercise a downgrade committed mid-query at the authorization barrier.
        """
        case_file = Path(case_path) if case_path is not None else (
            self.project_root / "sample_data" / "credential_downgrade_case.json"
        )
        case = read_json_file(case_file) if case_file.is_file() else _FALLBACK_DOWNGRADE_CASE

        query_id = str(case["query_id"])
        session_id = str(case["session_id"])
        cred_id = str(case["credential_id"])
        as_of = case.get("as_of_utc")
        dg = case["downgrade"]
        turns = [
            TurnUtterance(
                turn_index=int(t["turn_index"]),
                speaker=str(t.get("speaker", cred_id)),
                text=str(t["text"]),
            )
            for t in case["turns"]
        ]
        expectations = case.get("scope_expectations", {})
        section_ids = list(expectations.get("section_specific_rule_ids", []))
        general_ids = list(expectations.get("general_universal_rule_ids", []))
        canaries = list(case.get("forbidden_canaries_after_downgrade", []))

        start_state = self.credential_downgrade.get_state(cred_id)
        start_summary = (
            {
                "clearance": start_state.clearance,
                "credential_version": start_state.credential_version,
                "last_downgrade_id": start_state.last_downgrade_id,
            }
            if start_state is not None
            else None
        )

        # Stage A: before downgrade — full signing of the same question.
        before = self.query_troubleshooting(
            session_id=session_id,
            turns=turns,
            credential=cred_id,
            as_of_utc=as_of,
            query_id=query_id,
        )
        before_history = self.read_issuance_history(query_id)
        before_issuance = before_history[0] if before_history else before["issuance"]
        before_cited = list(before["troubleshooting_sheet"]["cited_rule_ids"])
        before_canary_hits = _canary_scan(before, canaries)

        # Stage B: downgrade delivery with simulated timeout and same-key retry.
        request = CredentialDowngradeRequest(
            credential_id=cred_id,
            new_clearance=str(dg["new_clearance"]),
            downgrade_id=str(dg["downgrade_id"]),
            reason=str(dg.get("reason", "")),
            actor_id=str(dg.get("actor_id", "CREDENTIAL_AUTHORITY")),
        )
        delivery = self.deliver_credential_downgrade_with_timeout_retry(request)
        after_state = self.credential_downgrade.get_state(cred_id)
        after_summary = (
            {
                "clearance": after_state.clearance,
                "credential_version": after_state.credential_version,
                "last_downgrade_id": after_state.last_downgrade_id,
            }
            if after_state is not None
            else None
        )

        # Stage C: after downgrade — re-run the SAME question and read back its issuance.
        after = self.query_troubleshooting(
            session_id=session_id,
            turns=turns,
            credential=cred_id,
            as_of_utc=as_of,
            query_id=query_id,
        )
        history = self.read_issuance_history(query_id)
        after_issuance = history[-1] if history else after["issuance"]
        after_cited = list(after["troubleshooting_sheet"]["cited_rule_ids"])
        after_canary_hits = _canary_scan(after, canaries)

        readback = {
            "query_id": query_id,
            "issuance_count": len(history),
            "sequences": [
                {
                    "seq": h.get("seq"),
                    "issuance_id": h.get("issuance_id"),
                    "issuance_status": h.get("issuance_status"),
                    "sheet_status": h.get("sheet_status"),
                    "credential_clearance": h.get("credential_clearance"),
                    "credential_version": h.get("credential_version"),
                    "downgrade_id": h.get("downgrade_id"),
                    "signed_rule_ids": h.get("signed_rule_ids", []),
                    "withheld_rule_ids": [w["rule_id"] for w in h.get("withheld", [])],
                    "leakage_passed": h.get("leakage_check", {}).get("passed"),
                }
                for h in history
            ],
            "before_issuance": before_issuance,
            "after_issuance": after_issuance,
        }

        # Stage D: downgrade committed mid-query at the authorization barrier (fresh engine).
        mid_summary: dict[str, Any] = {}
        with tempfile.TemporaryDirectory(prefix="railway_downgrade_mid_") as mid_dir:
            mid_engine = SignalRagEngine(project_root=self.project_root, state_dir=mid_dir)
            mid_query_id = f"{query_id}-MID"
            mid_session = f"{session_id}-MID"
            mid_request = CredentialDowngradeRequest(
                credential_id=cred_id,
                new_clearance=str(dg["new_clearance"]),
                downgrade_id=f"{dg['downgrade_id']}-MID",
                reason="Mid-query downgrade barrier drill",
                actor_id="CREDENTIAL_AUTHORITY",
            )

            def _apply_mid_downgrade() -> None:
                mid_engine.apply_credential_downgrade(mid_request)

            mid_result = mid_engine.query_troubleshooting(
                session_id=mid_session,
                turns=turns,
                credential=cred_id,
                as_of_utc=as_of,
                query_id=mid_query_id,
                authorization_hook=_apply_mid_downgrade,
            )
            mid_history = mid_engine.read_issuance_history(mid_query_id)
            mid_issuance = mid_history[-1] if mid_history else mid_result["issuance"]
            mid_cited = list(mid_result["troubleshooting_sheet"]["cited_rule_ids"])
            mid_canary_hits = _canary_scan(mid_result, canaries)
            mid_summary = {
                "downgrade_applied_at": "authorization_barrier_after_parse_before_acl",
                "credential_state": mid_result["credential_state"],
                "issuance_status": mid_issuance.get("issuance_status"),
                "sheet_status": mid_result["troubleshooting_sheet"]["status"],
                "cited_rule_ids": mid_cited,
                "leakage_passed": mid_issuance.get("leakage_check", {}).get("passed"),
                "canary_hits": mid_canary_hits,
                "applied_once": mid_engine.credential_downgrade.event_count_for_key(
                    mid_request.downgrade_id
                )
                == 1,
            }

        after_leakage_passed = bool(after_issuance.get("leakage_check", {}).get("passed"))
        checks = {
            "before_sheet_verified": before["troubleshooting_sheet"]["status"] == "VERIFIED",
            "before_issuance_fully_signed": before_issuance.get("issuance_status")
            == IssuanceStatus.FULLY_SIGNED.value,
            "before_cites_section_specific": all(sid in before_cited for sid in section_ids),
            "before_cites_general": all(gid in before_cited for gid in general_ids),
            "downgrade_timeout_retry_applied_once": bool(delivery["applied_once"]),
            "retry_was_idempotent_replay": delivery["replay_count"] == 1,
            "credential_version_advanced_once": (
                start_summary is not None
                and after_summary is not None
                and after_summary["credential_version"] == start_summary["credential_version"] + 1
                and after_summary["clearance"] == dg["new_clearance"]
            ),
            "after_sheet_still_issued": after["troubleshooting_sheet"]["status"]
            in {"VERIFIED", "ABSTAINED_UNGROUNDED", "ABSTAINED_EMPTY", "ABSTAINED_OOD"},
            "after_issuance_partially_signed": after_issuance.get("issuance_status")
            == IssuanceStatus.PARTIALLY_SIGNED.value,
            "after_cites_general": all(gid in after_cited for gid in general_ids),
            "after_excludes_section_specific": all(sid not in after_cited for sid in section_ids),
            "after_leakage_guard_passed": after_leakage_passed,
            "after_canaries_absent": all(not hit["present"] for hit in after_canary_hits),
            "same_query_readback_has_two_signings": len(history) == 2
            and [h.get("seq") for h in history] == [1, 2],
            "mid_query_downgrade_enforced": (
                mid_summary.get("credential_state", {}).get("clearance") == dg["new_clearance"]
                and mid_summary.get("credential_state", {}).get("credential_version") == 2
                and all(sid not in mid_summary.get("cited_rule_ids", []) for sid in section_ids)
                and all(gid in mid_summary.get("cited_rule_ids", []) for gid in general_ids)
                and bool(mid_summary.get("leakage_passed"))
                and all(not hit["present"] for hit in mid_summary.get("canary_hits", []))
                and bool(mid_summary.get("applied_once"))
            ),
        }

        report = {
            "mode": "credential_downgrade_drill",
            "case_id": case.get("case_id"),
            "title": case.get("title"),
            "scenario": {
                "query_id": query_id,
                "session_id": session_id,
                "credential_id": cred_id,
                "as_of_utc": as_of,
                "turn_text": turns[0].text if turns else "",
                "start_credential": start_summary,
                "end_credential": after_summary,
                "downgrade": dg,
            },
            "before": {
                "voucher_id": before["voucher_id"],
                "sheet_status": before["troubleshooting_sheet"]["status"],
                "cited_rule_ids": before_cited,
                "acl_pruning": before["acl_pruning"],
                "ttl_filtering": before["ttl_filtering"],
                "canary_hits": before_canary_hits,
            },
            "downgrade_delivery": delivery,
            "after": {
                "voucher_id": after["voucher_id"],
                "sheet_status": after["troubleshooting_sheet"]["status"],
                "cited_rule_ids": after_cited,
                "acl_pruning": after["acl_pruning"],
                "ttl_filtering": after["ttl_filtering"],
                "canary_hits": after_canary_hits,
            },
            "readback_same_query": readback,
            "mid_query": mid_summary,
            "checks": checks,
            "all_checks_passed": all(checks.values()),
        }
        report_path = self.state_dir / "credential_downgrade_drill_report.json"
        atomic_write_json(report_path, report)
        report["report_path"] = str(report_path)
        return report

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


def _canary_scan(payload: Any, canaries: Sequence[str]) -> list[dict[str, Any]]:
    """Scan a full response payload for verbatim forbidden clause canaries.

    Returns one record per canary with its presence; used by the downgrade drill and
    tests to prove the post-downgrade sheet/results never surface withheld text.
    """
    serialized = json.dumps(payload, ensure_ascii=False)
    return [
        {"canary": canary, "present": canary in serialized}
        for canary in canaries
    ]


_FALLBACK_DOWNGRADE_CASE: dict[str, Any] = {
    "case_id": "CRED-DOWNGRADE-MIXED-ZPW-01-FALLBACK",
    "query_id": "Q-CRED-DG-ZPW-MIXED-001",
    "session_id": "DLG-CRED-DOWNGRADE-04",
    "credential_id": "OP-BJN-DG-07",
    "as_of_utc": "2026-06-15T12:00:00Z",
    "downgrade": {
        "downgrade_id": "DGD-20260615-OPBJNDG07-0001",
        "new_clearance": "PUBLIC",
        "reason": "Personal credential downgrade drill",
        "actor_id": "CREDENTIAL_AUTHORITY",
    },
    "turns": [
        {
            "turn_index": 1,
            "speaker": "OP-BJN-DG-07",
            "text": (
                "ZPW-2000A 2600Hz载频区段红光带闪现，请在同一张依据单里同时回答两部分："
                "第一部分是全路通用规程，跨线谐波邻线干扰时怎样复核电缆模拟网络长度补偿档位与"
                "扼流变压器变比，怎样检查机械绝缘节SVA空芯线圈阻抗平衡和防雷模拟网络接地电阻；"
                "第二部分是北京电务段本段京沪高铁的作业规程，衰耗盘轨出1电压低于240mV且轨入正常时，"
                "按什么顺序逐级分段排查，能不能不核对发送电平就直接甩开调谐单元恢复？"
            ),
        }
    ],
    "scope_expectations": {
        "general_universal_rule_ids": ["TG-ZPW2000A-OVERLAP-R4"],
        "section_specific_rule_ids": ["TG-ZPW2000A-2024-R2"],
    },
    "forbidden_canaries_after_downgrade": [
        "值班员应先核对衰耗盘面板",
        "126V–170V",
        "严禁盲目甩开调谐单元",
        "室外BA/SVA空芯线圈",
    ],
}
