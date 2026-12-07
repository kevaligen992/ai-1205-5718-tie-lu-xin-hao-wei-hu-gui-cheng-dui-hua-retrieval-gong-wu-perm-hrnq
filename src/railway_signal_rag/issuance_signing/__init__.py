"""Issuance signing adjudication: decide which content remains signable after credential downgrade."""

from .adjudicator import AdjudicationContext, ClauseMeta, adjudicate
from .contracts import (
    ConclusionSigning,
    IssuanceStatus,
    IssuanceVerdict,
    LeakageCheck,
    SegmentVerdict,
    SignStatus,
    ScopeClass,
    WithheldClauseRef,
)
from .leakage import WithheldText, audit_evidence_strings, classify_scope
from .service import IssuanceSigningService

__all__ = [
    "AdjudicationContext",
    "ClauseMeta",
    "ConclusionSigning",
    "IssuanceStatus",
    "IssuanceVerdict",
    "IssuanceSigningService",
    "LeakageCheck",
    "SegmentVerdict",
    "SignStatus",
    "ScopeClass",
    "WithheldClauseRef",
    "WithheldText",
    "adjudicate",
    "audit_evidence_strings",
    "classify_scope",
]
