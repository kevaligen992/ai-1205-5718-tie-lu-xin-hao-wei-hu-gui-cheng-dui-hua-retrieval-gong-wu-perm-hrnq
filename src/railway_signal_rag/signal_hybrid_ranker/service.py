"""Public facade service for hybrid retrieval, IPS debiasing, calibration, and cache invalidation."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, replace
from typing import Sequence

from .contracts import (
    CalibrationAudit,
    HybridRankResponse,
    RankCandidate,
    RankingConfig,
    SignalCorpusDoc,
)
from .hybrid_ranker import (
    compute_bm25_scores,
    compute_ece,
    compute_ips_weight,
    cosine_similarity,
    evaluate_ood_gate,
    feature_hash_embed,
    rank_fusion_scores,
    stable_softmax,
    tokenize_signal_text,
)


class SignalHybridRankerService:
    """Hybrid BM25 + dense semantic ranker with policy-hash cache invalidation."""

    def __init__(self, config: RankingConfig | None = None) -> None:
        self.config = config or RankingConfig()
        self._cache: dict[tuple[str, str, str, str], HybridRankResponse] = {}
        self.invalidation_count: int = 0
        self._last_policy_epoch_hash: str = ""

    def compute_config_hash(self) -> str:
        raw = json.dumps(asdict(self.config), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def compute_corpus_hash(docs: Sequence[SignalCorpusDoc]) -> str:
        items = sorted(
            (f"{d.rule_id}:{d.logged_rank}:{d.logged_clicks}:{hashlib.sha256(d.raw_text.encode('utf-8')).hexdigest()[:12]}" for d in docs)
        )
        return hashlib.sha256("|".join(items).encode("utf-8")).hexdigest()[:16]

    def update_config(self, new_config: RankingConfig) -> str:
        """Replace ranking configuration and clear stale cached retrieval scores."""
        old_hash = self.compute_config_hash()
        self.config = new_config
        new_hash = self.compute_config_hash()
        if new_hash != old_hash:
            self._cache.clear()
            self.invalidation_count += 1
        return new_hash

    def invalidate_cache(self, new_policy_epoch_hash: str | None = None) -> int:
        """Invalidate retrieval cache when ACL or regulation revisions mutate."""
        cleared = len(self._cache)
        self._cache.clear()
        if new_policy_epoch_hash is not None:
            self._last_policy_epoch_hash = new_policy_epoch_hash
        self.invalidation_count += 1
        return cleared

    def rank(
        self,
        query_text: str,
        docs: Sequence[SignalCorpusDoc],
        policy_epoch_hash: str = "default",
        bm25_override: Sequence[float] | None = None,
    ) -> HybridRankResponse:
        """Rank authorized, active clauses and enforce calibrated OOD rejection."""
        if self._last_policy_epoch_hash and policy_epoch_hash != self._last_policy_epoch_hash:
            self._cache.clear()
            self.invalidation_count += 1
        self._last_policy_epoch_hash = policy_epoch_hash

        config_hash = self.compute_config_hash()
        corpus_hash = self.compute_corpus_hash(docs)
        q_hash = hashlib.sha256(query_text.encode("utf-8")).hexdigest()[:16]
        cache_key = (config_hash, policy_epoch_hash, corpus_hash, q_hash)

        if bm25_override is None and cache_key in self._cache:
            return replace(self._cache[cache_key], cache_hit=True)

        q_tokens = tokenize_signal_text(query_text)
        if not docs:
            empty_cal = CalibrationAudit(
                temperature=self.config.temperature,
                ece=0.0,
                free_energy=0.0,
                max_dense_cosine=0.0,
                max_lexical_overlap=0.0,
                ood_rejected=True,
                reason_code="ERR_NO_AUTHORIZED_ACTIVE_CLAUSES",
            )
            return HybridRankResponse(
                config_hash=config_hash,
                policy_epoch_hash=policy_epoch_hash,
                corpus_hash=corpus_hash,
                ood_abstained=True,
                rejection_reason="ERR_NO_AUTHORIZED_ACTIVE_CLAUSES",
                candidates=(),
                calibration=empty_cal,
                cache_hit=False,
                reason_codes=("ERR_NO_AUTHORIZED_ACTIVE_CLAUSES",),
            )

        bm25_scores = (
            list(bm25_override)
            if bm25_override is not None
            else compute_bm25_scores(q_tokens, docs, self.config.bm25_k1, self.config.bm25_b)
        )
        q_vec = feature_hash_embed(query_text, self.config.dense_dim)
        dense_scores = [
            cosine_similarity(q_vec, feature_hash_embed(f"{d.title} {d.subsystem} {d.raw_text}", self.config.dense_dim))
            for d in docs
        ]
        fused_scores = rank_fusion_scores(bm25_scores, dense_scores, docs, self.config)
        probs = stable_softmax(fused_scores, self.config.temperature)

        ood_rejected, max_cos, max_lex, free_energy, ood_reason = evaluate_ood_gate(
            q_tokens, docs, bm25_scores, dense_scores, self.config
        )

        q_set = set(q_tokens)
        overlaps = [
            len(q_set & set(tokenize_signal_text(f"{d.title} {d.subsystem} {d.raw_text}"))) / max(1, len(q_set))
            for d in docs
        ]
        # Synthetic calibration check: compare top predicted confidence vs lexical+semantic relevance indicator
        pseudo_labels = [1 if (overlaps[i] >= 0.20 or dense_scores[i] >= 0.28) else 0 for i in range(len(docs))]
        ece = compute_ece(probs, pseudo_labels)

        calibration = CalibrationAudit(
            temperature=self.config.temperature,
            ece=ece,
            free_energy=round(free_energy, 6),
            max_dense_cosine=round(max_cos, 6),
            max_lexical_overlap=round(max_lex, 6),
            ood_rejected=ood_rejected,
            reason_code=ood_reason,
        )

        if ood_rejected:
            resp = HybridRankResponse(
                config_hash=config_hash,
                policy_epoch_hash=policy_epoch_hash,
                corpus_hash=corpus_hash,
                ood_abstained=True,
                rejection_reason=ood_reason,
                candidates=(),
                calibration=calibration,
                cache_hit=False,
                reason_codes=(ood_reason,),
            )
            if bm25_override is None:
                self._cache[cache_key] = resp
            return resp

        indexed = sorted(
            range(len(docs)),
            key=lambda i: (-fused_scores[i], docs[i].rule_id),
        )[: max(1, self.config.top_k)]

        candidates: list[RankCandidate] = []
        for pos, idx in enumerate(indexed, start=1):
            doc = docs[idx]
            ips_w = compute_ips_weight(doc.logged_rank, self.config.ips_eta, self.config.ips_min_propensity)
            ctr_est = (doc.logged_clicks / max(1, doc.logged_impressions)) * ips_w
            candidates.append(
                RankCandidate(
                    rule_id=doc.rule_id,
                    title=doc.title,
                    subsystem=doc.subsystem,
                    bm25_raw=round(bm25_scores[idx], 6),
                    dense_cosine=round(dense_scores[idx], 6),
                    ips_weight=round(ips_w, 6),
                    ips_ctr_estimate=round(ctr_est, 6),
                    fused_score=round(fused_scores[idx], 6),
                    calibrated_prob=round(probs[idx], 6),
                    lexical_overlap=round(overlaps[idx], 6),
                    rank_position=pos,
                )
            )

        resp = HybridRankResponse(
            config_hash=config_hash,
            policy_epoch_hash=policy_epoch_hash,
            corpus_hash=corpus_hash,
            ood_abstained=False,
            rejection_reason=None,
            candidates=tuple(candidates),
            calibration=calibration,
            cache_hit=False,
            reason_codes=("OK_RANKED",),
        )
        if bm25_override is None:
            self._cache[cache_key] = resp
        return resp
