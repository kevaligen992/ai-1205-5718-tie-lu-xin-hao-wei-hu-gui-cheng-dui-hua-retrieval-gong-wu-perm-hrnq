"""Hybrid BM25 + dense semantic ranker with RRF/Z-score, IPS debiasing, and OOD gating."""

from .contracts import (
    CalibrationAudit,
    FusionMode,
    HybridRankResponse,
    RankCandidate,
    RankingConfig,
    SignalCorpusDoc,
)
from .service import SignalHybridRankerService

__all__ = [
    "CalibrationAudit",
    "FusionMode",
    "HybridRankResponse",
    "RankCandidate",
    "RankingConfig",
    "SignalCorpusDoc",
    "SignalHybridRankerService",
]
