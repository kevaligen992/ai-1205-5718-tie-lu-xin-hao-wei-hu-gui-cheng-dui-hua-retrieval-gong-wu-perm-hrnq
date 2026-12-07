"""Public facade service for troubleshooting citation span verification."""

from __future__ import annotations

from typing import Sequence

from .contracts import (
    CitationClaim,
    GroundableClause,
    SpanMismatchDiagnostic,
    TroubleshootingBasisSheet,
    VerifiedCitation,
)
from .span_grounder import (
    extract_sentence_claims,
    verify_claim_against_clause,
)


class RelaySpanVerifierService:
    """Builds and verifies traceable railway signal troubleshooting basis sheets."""

    def __init__(self, min_grounding_ratio: float = 0.05, max_claims: int = 6) -> None:
        self.min_grounding_ratio = float(min_grounding_ratio)
        self.max_claims = max(1, int(max_claims))

    def verify_explicit_claims(
        self,
        session_id: str,
        claims: Sequence[tuple[CitationClaim, float]],
        clauses_by_id: dict[str, GroundableClause],
        policy_epoch_hash: str,
        revision_epoch_hash: str,
    ) -> TroubleshootingBasisSheet:
        """Verify externally supplied citation claims against authoritative clauses."""
        verified: list[VerifiedCitation] = []
        diagnostics: list[SpanMismatchDiagnostic] = []

        for claim, overlap in claims:
            clause = clauses_by_id.get(claim.rule_id)
            if clause is None:
                diagnostics.append(
                    SpanMismatchDiagnostic(
                        rule_id=claim.rule_id,
                        reason_code="ERR_UNKNOWN_CLAUSE_ID",
                        detail=f"Clause {claim.rule_id} not present in authorized active set.",
                    )
                )
                continue
            cit, diag = verify_claim_against_clause(
                claim, clause, overlap, min_grounding_ratio=self.min_grounding_ratio
            )
            if cit is not None:
                verified.append(cit)
            if diag is not None:
                diagnostics.append(diag)

        abstained = len(verified) == 0
        steps = tuple(f"[{c.rule_id} r{c.revision_number}] {c.claim_text}" for c in verified)
        return TroubleshootingBasisSheet(
            session_id=session_id,
            status="VERIFIED" if not abstained else "ABSTAINED_UNGROUNDED",
            abstained=abstained,
            policy_epoch_hash=policy_epoch_hash,
            revision_epoch_hash=revision_epoch_hash,
            citations=tuple(verified),
            diagnostics=tuple(diagnostics),
            summary_steps=steps,
        )

    def build_verified_sheet(
        self,
        session_id: str,
        query_terms: Sequence[str],
        clauses: Sequence[GroundableClause],
        policy_epoch_hash: str,
        revision_epoch_hash: str,
        ood_abstained: bool = False,
        ood_reason: str | None = None,
    ) -> TroubleshootingBasisSheet:
        """Extract sentence spans from ranked clauses and verify every citation verbatim."""
        if ood_abstained or not clauses:
            diag = SpanMismatchDiagnostic(
                rule_id="NONE",
                reason_code=ood_reason or "ERR_NO_ELIGIBLE_CLAUSES",
                detail="Abstained from generating troubleshooting basis due to OOD or empty candidate set.",
            )
            return TroubleshootingBasisSheet(
                session_id=session_id,
                status="ABSTAINED_OOD" if ood_abstained else "ABSTAINED_EMPTY",
                abstained=True,
                policy_epoch_hash=policy_epoch_hash,
                revision_epoch_hash=revision_epoch_hash,
                citations=(),
                diagnostics=(diag,),
                summary_steps=(),
            )

        q_tuple = tuple(query_terms)
        verified: list[VerifiedCitation] = []
        diagnostics: list[SpanMismatchDiagnostic] = []

        for clause in clauses:
            if len(verified) >= self.max_claims:
                break
            candidates = extract_sentence_claims(clause, q_tuple, max_claims=2)
            for claim, overlap in candidates:
                if len(verified) >= self.max_claims:
                    break
                cit, diag = verify_claim_against_clause(
                    claim,
                    clause,
                    overlap,
                    min_grounding_ratio=self.min_grounding_ratio,
                )
                if cit is not None:
                    verified.append(cit)
                if diag is not None:
                    diagnostics.append(diag)

        abstained = len(verified) == 0
        steps = tuple(f"[{c.rule_id} r{c.revision_number}] {c.claim_text}" for c in verified)
        return TroubleshootingBasisSheet(
            session_id=session_id,
            status="VERIFIED" if not abstained else "ABSTAINED_UNGROUNDED",
            abstained=abstained,
            policy_epoch_hash=policy_epoch_hash,
            revision_epoch_hash=revision_epoch_hash,
            citations=tuple(verified),
            diagnostics=tuple(diagnostics),
            summary_steps=steps,
        )
