"""Data contracts for scale-invariant hybrid retrieval, IPS debiasing, and calibration."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class FusionMode(str, Enum):
    """Score fusion strategy across heterogeneous sparse and dense retrievers."""

    RRF = "rrf"
    ZSCORE = "zscore"


@dataclass(frozen=True)
class SignalCorpusDoc:
    """Authorized, TTL-active technical regulation document ready for retrieval."""

    rule_id: str
    title: str
    subsystem: str
    raw_text: str
    logged_rank: int = 1
    logged_clicks: int = 0
    logged_impressions: int = 1


@dataclass(frozen=True)
class RankingConfig:
    """Hyperparameters controlling hybrid scoring, IPS debiasing, calibration, and OOD gating."""

    bm25_k1: float = 1.4
    bm25_b: float = 0.75
    dense_dim: int = 64
    fusion_mode: FusionMode = FusionMode.RRF
    rrf_k: int = 60
    zscore_clip: float = 4.0
    bm25_weight: float = 0.55
    dense_weight: float = 0.45
    ips_eta: float = 0.65
    ips_min_propensity: float = 0.08
    ips_boost_alpha: float = 0.35
    temperature: float = 1.65
    ood_min_cosine: float = 0.14
    ood_min_lex_overlap: float = 0.08
    ood_energy_threshold: float = 0.45
    top_k: int = 5


@dataclass(frozen=True)
class RankCandidate:
    """Scored candidate with transparent sparse, dense, IPS, and calibrated probability fields."""

    rule_id: str
    title: str
    subsystem: str
    bm25_raw: float
    dense_cosine: float
    ips_weight: float
    ips_ctr_estimate: float
    fused_score: float
    calibrated_prob: float
    lexical_overlap: float
    rank_position: int


@dataclass(frozen=True)
class CalibrationAudit:
    """Expected Calibration Error (ECE) and OOD energy summary."""

    temperature: float
    ece: float
    free_energy: float
    max_dense_cosine: float
    max_lexical_overlap: float
    ood_rejected: bool
    reason_code: str


@dataclass(frozen=True)
class HybridRankResponse:
    """Ranked hybrid retrieval result with policy/config lineage and OOD abstention flag."""

    config_hash: str
    policy_epoch_hash: str
    corpus_hash: str
    ood_abstained: bool
    rejection_reason: str | None
    candidates: tuple[RankCandidate, ...]
    calibration: CalibrationAudit
    cache_hit: bool = False
    reason_codes: tuple[str, ...] = field(default_factory=tuple)
