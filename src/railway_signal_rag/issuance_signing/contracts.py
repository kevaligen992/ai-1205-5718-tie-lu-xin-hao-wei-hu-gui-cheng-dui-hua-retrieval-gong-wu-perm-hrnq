"""Contracts for per-query issuance verdicts: which answer content can still be signed."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class SignStatus(str, Enum):
    """Signability verdict for one answer segment / conclusion under the current credential."""

    SIGNED = "SIGNED"
    UNSIGNABLE_BASIS_WITHDRAWN = "UNSIGNABLE_BASIS_WITHDRAWN"
    UNSIGNABLE_NOT_GROUNDED = "UNSIGNABLE_NOT_GROUNDED"


class ScopeClass(str, Enum):
    """Scope class of a regulation clause."""

    GENERAL_UNIVERSAL = "GENERAL_UNIVERSAL"
    SECTION_SPECIFIC = "SECTION_SPECIFIC"
    OTHER = "OTHER"


class IssuanceStatus(str, Enum):
    """Overall issuance status of the same question under one credential epoch."""

    FULLY_SIGNED = "FULLY_SIGNED"
    PARTIALLY_SIGNED = "PARTIALLY_SIGNED"
    NO_SIGNABLE_BASIS = "NO_SIGNABLE_BASIS"


@dataclass(frozen=True)
class WithheldClauseRef:
    """Metadata-only reference to a clause withheld by the current credential.

    Deliberately carries no title/body/claim text so the issuance document can never
    itself become a channel for over-privileged clause content.
    """

    rule_id: str
    scope_class: str
    clearance_level: str
    acl_reason_code: str
    deciding_rule_id: str | None = None


@dataclass(frozen=True)
class SegmentVerdict:
    """One answer facet (general-universal or section-specific) and its signability."""

    segment_id: str
    facet_key: str
    label: str
    scope_class: str
    sign_status: str
    basis_rule_ids: tuple[str, ...]
    signed_rule_ids: tuple[str, ...]
    lost_basis_rule_ids: tuple[str, ...] = ()
    reason_code: str | None = None
    citation_refs: tuple[dict, ...] = ()


@dataclass(frozen=True)
class ConclusionSigning:
    """A troubleshooting conclusion and whether its original basis is still signable."""

    conclusion_id: str
    facet_key: str
    topic: str
    sign_status: str
    basis_rule_ids: tuple[str, ...]
    signed_rule_ids: tuple[str, ...]
    lost_basis_rule_ids: tuple[str, ...] = ()
    reason_code: str | None = None


@dataclass(frozen=True)
class LeakageCheck:
    """Result of scanning every evidence-bearing output field for withheld clause text."""

    passed: bool
    scanned_field_count: int
    scanned_string_count: int
    violations: tuple[dict, ...] = ()
    canary_rule_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class IssuanceVerdict:
    """The signed/withheld adjudication for one execution of a stable query identity."""

    query_id: str | None
    session_id: str
    issuance_id: str | None
    seq: int | None
    recorded_at_utc: str
    operator_id: str
    credential_clearance: str
    credential_version: int
    downgrade_id: str | None
    issuance_status: str
    sheet_status: str
    query_text: str
    segments: tuple[SegmentVerdict, ...]
    conclusions: tuple[ConclusionSigning, ...]
    signed_rule_ids: tuple[str, ...]
    signed_citations: tuple[dict, ...]
    withheld: tuple[WithheldClauseRef, ...]
    leakage_check: LeakageCheck
    prior_issuance_id: str | None = None
    note: str = ""

    def to_dict(self) -> dict:
        """JSON-serializable representation for API/CLI output."""
        return {
            "query_id": self.query_id,
            "session_id": self.session_id,
            "issuance_id": self.issuance_id,
            "seq": self.seq,
            "recorded_at_utc": self.recorded_at_utc,
            "operator_id": self.operator_id,
            "credential_clearance": self.credential_clearance,
            "credential_version": self.credential_version,
            "downgrade_id": self.downgrade_id,
            "issuance_status": self.issuance_status,
            "sheet_status": self.sheet_status,
            "query_text": self.query_text,
            "segments": [
                {
                    "segment_id": s.segment_id,
                    "facet_key": s.facet_key,
                    "label": s.label,
                    "scope_class": s.scope_class,
                    "sign_status": s.sign_status,
                    "basis_rule_ids": list(s.basis_rule_ids),
                    "signed_rule_ids": list(s.signed_rule_ids),
                    "lost_basis_rule_ids": list(s.lost_basis_rule_ids),
                    "reason_code": s.reason_code,
                    "citation_refs": list(s.citation_refs),
                }
                for s in self.segments
            ],
            "conclusions": [
                {
                    "conclusion_id": c.conclusion_id,
                    "facet_key": c.facet_key,
                    "topic": c.topic,
                    "sign_status": c.sign_status,
                    "basis_rule_ids": list(c.basis_rule_ids),
                    "signed_rule_ids": list(c.signed_rule_ids),
                    "lost_basis_rule_ids": list(c.lost_basis_rule_ids),
                    "reason_code": c.reason_code,
                }
                for c in self.conclusions
            ],
            "signed_rule_ids": list(self.signed_rule_ids),
            "signed_citations": list(self.signed_citations),
            "withheld": [
                {
                    "rule_id": w.rule_id,
                    "scope_class": w.scope_class,
                    "clearance_level": w.clearance_level,
                    "acl_reason_code": w.acl_reason_code,
                    "deciding_rule_id": w.deciding_rule_id,
                }
                for w in self.withheld
            ],
            "leakage_check": {
                "passed": self.leakage_check.passed,
                "scanned_field_count": self.leakage_check.scanned_field_count,
                "scanned_string_count": self.leakage_check.scanned_string_count,
                "violations": list(self.leakage_check.violations),
                "canary_rule_ids": list(self.leakage_check.canary_rule_ids),
            },
            "prior_issuance_id": self.prior_issuance_id,
            "note": self.note,
        }
