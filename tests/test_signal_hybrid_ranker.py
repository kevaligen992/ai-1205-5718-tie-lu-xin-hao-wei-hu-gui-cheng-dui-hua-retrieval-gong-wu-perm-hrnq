"""Standalone unit tests for signal_hybrid_ranker."""

from __future__ import annotations

import decimal
import math
import unittest

from railway_signal_rag.signal_hybrid_ranker import (
    FusionMode,
    RankingConfig,
    SignalCorpusDoc,
    SignalHybridRankerService,
)
from railway_signal_rag.signal_hybrid_ranker.hybrid_ranker import (
    compute_ece,
    stable_logsumexp,
    stable_softmax,
)


class TestSignalHybridRanker(unittest.TestCase):
    """Verify numerical stability, scale-invariant fusion, IPS debiasing, OOD gating, and cache invalidation."""

    def setUp(self) -> None:
        self.docs = [
            SignalCorpusDoc(
                "R-ZPW-MAIN",
                "ZPW-2000A 轨道电路红光带衰耗盘轨出电压排障",
                "ZPW-2000A",
                "ZPW-2000A 轨道区段红光带时核对轨出1电压≥240mV，测试小轨入及补偿电容。",
                logged_rank=8,
                logged_clicks=70,
                logged_impressions=100,
            ),
            SignalCorpusDoc(
                "R-S700K-CUR",
                "S700K 电动转辙机三相动作电流与表示缺口规范",
                "S700K",
                "S700K 提速道岔无表示动作卡阻时检查三相动作电流2.0-2.5A及表示缺口1.5mm。",
                logged_rank=1,
                logged_clicks=120,
                logged_impressions=500,
            ),
            SignalCorpusDoc(
                "R-CTCS3-RBC",
                "CTCS-3 无线闭塞中心RBC降级OS模式应急处理",
                "CTCS-3",
                "CTCS-3 车载设备由FS降级OS模式时检查RBC无线通信与LEU应答器报文。",
                logged_rank=3,
                logged_clicks=40,
                logged_impressions=200,
            ),
        ]

    def test_extreme_logits_logsumexp_and_softmax_match_decimal_oracle(self) -> None:
        """Logits at +-800 must not overflow/NaN and must match Decimal high-precision oracle < 1e-6."""
        logits = [800.0, 798.5, -800.0, 795.0]
        # Anti-naive check: naive math.exp(800.0) raises OverflowError
        with self.assertRaises(OverflowError):
            _ = [math.exp(x) for x in logits]

        lse = stable_logsumexp(logits)
        probs = stable_softmax(logits, temperature=1.0)
        self.assertTrue(math.isfinite(lse))
        self.assertAlmostEqual(sum(probs), 1.0, places=9)

        with decimal.localcontext() as ctx:
            ctx.prec = 80
            d_exps = [decimal.Decimal(str(x)).exp() for x in logits]
            d_sum = sum(d_exps)
            d_lse = float(d_sum.ln())
            d_probs = [float(e / d_sum) for e in d_exps]

        self.assertLess(abs(lse - d_lse), 1e-6)
        for p, dp in zip(probs, d_probs):
            self.assertLess(abs(p - dp), 1e-6)

    def test_rrf_and_zscore_fusion_scale_invariance(self) -> None:
        """Scaling raw BM25 scores by 100x must not alter RRF or Z-score fused ranking order."""
        query = "ZPW-2000A 红光带 轨出电压"
        base_bm25 = [6.2, 1.4, 2.1]
        scaled_bm25 = [v * 100.0 for v in base_bm25]

        for mode in (FusionMode.RRF, FusionMode.ZSCORE):
            svc = SignalHybridRankerService(RankingConfig(fusion_mode=mode))
            res_base = svc.rank(query, self.docs, policy_epoch_hash="ep1", bm25_override=base_bm25)
            res_scaled = svc.rank(query, self.docs, policy_epoch_hash="ep1", bm25_override=scaled_bm25)
            self.assertEqual(
                [c.rule_id for c in res_base.candidates],
                [c.rule_id for c in res_scaled.candidates],
            )

    def test_ips_debiasing_lifts_buried_high_ctr_clause(self) -> None:
        """IPS debiasing promotes a high-relevance clause buried at logged_rank=12 over rank=1 clickbait."""
        tail_doc = SignalCorpusDoc(
            "R-TAIL-QUALITY",
            "ZPW-2000A 补偿电容故障排查与衰耗盘测试",
            "ZPW-2000A",
            "ZPW-2000A 衰耗盘轨出电压异常排查补偿电容。",
            logged_rank=12,
            logged_clicks=80,
            logged_impressions=100,
        )
        head_doc = SignalCorpusDoc(
            "R-HEAD-EXPOSED",
            "ZPW-2000A 补偿电容故障排查与衰耗盘测试",
            "ZPW-2000A",
            "ZPW-2000A 衰耗盘轨出电压异常排查补偿电容。",
            logged_rank=1,
            logged_clicks=120,
            logged_impressions=400,
        )
        svc = SignalHybridRankerService(RankingConfig(ips_boost_alpha=0.8))
        res = svc.rank("ZPW-2000A 衰耗盘 补偿电容", [head_doc, tail_doc], policy_epoch_hash="ep-ips")
        self.assertEqual(res.candidates[0].rule_id, "R-TAIL-QUALITY")
        self.assertGreater(res.candidates[0].ips_weight, res.candidates[1].ips_weight)

    def test_ood_non_signal_query_triggers_explicit_abstention(self) -> None:
        """Unrelated OOD query must trigger ood_abstained=True instead of false high-confidence match."""
        svc = SignalHybridRankerService()
        res = svc.rank("量子衍生品期权蒙特卡洛定价与食堂红烧肉菜谱", self.docs, policy_epoch_hash="ep1")
        self.assertTrue(res.ood_abstained)
        self.assertEqual(res.rejection_reason, "ERR_OOD_NON_SIGNAL_QUERY")
        self.assertEqual(res.candidates, ())

    def test_temperature_scaling_reduces_ece_on_overconfident_logits(self) -> None:
        """Temperature scaling (T > 1) reduces ECE on overconfident uncalibrated logits."""
        logits = [5.0, 0.2, 0.1, 0.0]
        labels = [0, 1, 0, 0]
        raw_probs = stable_softmax(logits, temperature=1.0)
        cal_probs = stable_softmax(logits, temperature=3.0)
        self.assertLess(compute_ece(cal_probs, labels), compute_ece(raw_probs, labels))

    def test_empty_corpus_returns_explicit_abstention(self) -> None:
        """When ACL/TTL pruning leaves zero documents, ranker abstains cleanly without ZeroDivisionError."""
        svc = SignalHybridRankerService()
        res = svc.rank("ZPW-2000A 红光带", [], policy_epoch_hash="ep-empty")
        self.assertTrue(res.ood_abstained)
        self.assertEqual(res.rejection_reason, "ERR_NO_AUTHORIZED_ACTIVE_CLAUSES")

    def test_policy_epoch_or_config_change_invalidates_ranker_cache(self) -> None:
        """Changing policy_epoch_hash or RankingConfig invalidates cached retrieval responses."""
        svc = SignalHybridRankerService()
        r1 = svc.rank("ZPW-2000A 红光带", self.docs, policy_epoch_hash="epoch-1")
        r2 = svc.rank("ZPW-2000A 红光带", self.docs, policy_epoch_hash="epoch-1")
        self.assertFalse(r1.cache_hit)
        self.assertTrue(r2.cache_hit)

        r3 = svc.rank("ZPW-2000A 红光带", self.docs, policy_epoch_hash="epoch-2")
        self.assertFalse(r3.cache_hit)
        self.assertGreaterEqual(svc.invalidation_count, 1)

        svc.update_config(RankingConfig(temperature=2.2))
        r4 = svc.rank("ZPW-2000A 红光带", self.docs, policy_epoch_hash="epoch-2")
        self.assertFalse(r4.cache_hit)

    def test_explicit_invalidate_cache_clears_stored_queries(self) -> None:
        """Manual invalidate_cache clears all cached entries and updates epoch tracker."""
        svc = SignalHybridRankerService()
        svc.rank("S700K 道岔无表示", self.docs, policy_epoch_hash="ep-a")
        cleared = svc.invalidate_cache("ep-b")
        self.assertEqual(cleared, 1)
        res = svc.rank("S700K 道岔无表示", self.docs, policy_epoch_hash="ep-b")
        self.assertFalse(res.cache_hit)


if __name__ == "__main__":
    unittest.main()
