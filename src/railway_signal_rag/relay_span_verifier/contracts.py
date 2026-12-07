"""Data contracts for traceable citation span verification and troubleshooting sheets."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class GroundableClause:
    """Authorized, active technical regulation clause passed into span grounding."""

    rule_id: str
    clause_family_id: str
    revision_number: int
    status: str
    title: str
    subsystem: str
    raw_text: str
    calibrated_prob: float


@dataclass(frozen=True)
class CitationClaim:
    """Candidate sentence-level troubleshooting action linked to an explicit text span."""

    rule_id: str
    claim_text: str
    char_start: int
    char_end: int
    byte_start: int
    byte_end: int
    span_sha256: str


@dataclass(frozen=True)
class SpanMismatchDiagnostic:
    """Diagnostic generated when a proposed citation fails span, hash, or status checks."""

    rule_id: str
    reason_code: str
    detail: str


@dataclass(frozen=True)
class VerifiedCitation:
    """Audited citation whose exact char/UTF-8 offsets and SHA-256 match authoritative source text."""

    rule_id: str
    clause_family_id: str
    revision_number: int
    title: str
    calibrated_prob: float
    claim_text: str
    char_start: int
    char_end: int
    byte_start: int
    byte_end: int
    span_sha256: str
    grounding_overlap: float


@dataclass(frozen=True)
class TroubleshootingBasisSheet:
    """Final traceable railway signal troubleshooting basis sheet."""

    session_id: str
    status: str
    abstained: bool
    policy_epoch_hash: str
    revision_epoch_hash: str
    citations: tuple[VerifiedCitation, ...]
    diagnostics: tuple[SpanMismatchDiagnostic, ...] = field(default_factory=tuple)
    summary_steps: tuple[str, ...] = field(default_factory=tuple)
