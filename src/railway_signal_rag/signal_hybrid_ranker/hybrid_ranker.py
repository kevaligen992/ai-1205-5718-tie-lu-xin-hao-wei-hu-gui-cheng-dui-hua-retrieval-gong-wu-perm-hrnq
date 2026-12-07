"""BM25, dense feature-hashing cosine, RRF/Z-score fusion, IPS debiasing, and LogSumExp calibration."""

from __future__ import annotations

import hashlib
import math
import re
import unicodedata
from collections import Counter
from typing import Sequence

from .contracts import (
    CalibrationAudit,
    FusionMode,
    RankCandidate,
    RankingConfig,
    SignalCorpusDoc,
)

TERM_RE = re.compile(r"[A-Za-z0-9]+(?:[-/.][A-Za-z0-9]+)*|[\u4e00-\u9fff]")

SIGNAL_DOMAIN_SYNONYMS: dict[str, tuple[str, ...]] = {
    "ZPW-2000A": ("轨道电路", "衰耗盘", "轨出", "补偿电容", "调谐单元", "空芯线圈", "红光带"),
    "S700K": ("电动转辙机", "提速道岔", "表示缺口", "动作电流", "锁闭杆", "无表示"),
    "ZYJ7": ("电液转辙机", "外锁闭", "油压", "溢流压力", "空吊", "锁闭框"),
    "CTCS-3": ("无线闭塞", "RBC", "降级", "OS模式", "应答器", "TCC"),
    "CTCS-2": ("地面应答器", "BTM", "LEU", "报文丢失"),
    "DS6-K5B": ("计算机联锁", "三点检查", "区故解", "JYJXC", "锁闭"),
    "25Hz相敏轨道电路": ("二元二位继电器", "JRJC", "相位角", "防护盒"),
}


def tokenize_signal_text(text: str) -> list[str]:
    """Tokenize Chinese bigrams, unigrams, and normalized ASCII equipment codes."""
    norm = unicodedata.normalize("NFKC", text)
    tokens: list[str] = []
    cjk_buffer: list[str] = []

    def flush_cjk() -> None:
        if not cjk_buffer:
            return
        for ch in cjk_buffer:
            tokens.append(ch)
        for i in range(len(cjk_buffer) - 1):
            tokens.append(cjk_buffer[i] + cjk_buffer[i + 1])
        cjk_buffer.clear()

    for match in TERM_RE.finditer(norm):
        piece = match.group(0)
        if re.fullmatch(r"[\u4e00-\u9fff]", piece):
            cjk_buffer.append(piece)
        else:
            flush_cjk()
            upper = piece.upper()
            tokens.append(upper)
            for sub in re.split(r"[-/.]", upper):
                if sub and sub != upper:
                    tokens.append(sub)
    flush_cjk()
    return tokens


def feature_hash_embed(text: str, dim: int = 64) -> list[float]:
    """Project signal text and domain term anchors into an L2-normalized dense vector."""
    vec = [0.0] * dim
    raw_tokens = tokenize_signal_text(text)
    tokens = [t for t in raw_tokens if len(t) >= 2] or raw_tokens
    if not tokens:
        return vec
    norm_upper = unicodedata.normalize("NFKC", text).upper()
    expanded_weights: list[tuple[str, float]] = [(tok, 1.0) for tok in tokens]
    for anchor, related in SIGNAL_DOMAIN_SYNONYMS.items():
        if anchor.upper() in norm_upper:
            expanded_weights.append((anchor.upper(), 1.8))
            for rel in related:
                if rel in text:
                    expanded_weights.append((rel, 1.3))

    for feat, weight in expanded_weights:
        digest = hashlib.sha256(feat.encode("utf-8")).digest()
        bucket = int.from_bytes(digest[:4], "big") % dim
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[bucket] += sign * weight

    norm_sq = sum(v * v for v in vec)
    if norm_sq <= 1e-18:
        return vec
    inv_norm = 1.0 / math.sqrt(norm_sq)
    return [v * inv_norm for v in vec]


def cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    """Compute exact cosine similarity between two pre-normalized dense vectors."""
    if not vec_a or not vec_b:
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    na = math.sqrt(sum(a * a for a in vec_a))
    nb = math.sqrt(sum(b * b for b in vec_b))
    if na <= 1e-12 or nb <= 1e-12:
        return 0.0
    return max(-1.0, min(1.0, dot / (na * nb)))


def compute_bm25_scores(
    query_tokens: Sequence[str],
    docs: Sequence[SignalCorpusDoc],
    k1: float = 1.4,
    b: float = 0.75,
) -> list[float]:
    """Compute Okapi BM25 scores across authorized documents using informative bigrams/codes."""
    if not docs or not query_tokens:
        return [0.0] * len(docs)
    informative_q = [t for t in query_tokens if len(t) >= 2] or list(query_tokens)
    doc_token_lists = []
    for d in docs:
        toks = tokenize_signal_text(f"{d.title} {d.subsystem} {d.raw_text}")
        doc_token_lists.append([t for t in toks if len(t) >= 2] or toks)
    doc_freqs: Counter[str] = Counter()
    for toks in doc_token_lists:
        for t in set(toks):
            doc_freqs[t] += 1

    n_docs = len(docs)
    avgdl = sum(len(toks) for toks in doc_token_lists) / max(1, n_docs)
    q_terms = list(dict.fromkeys(informative_q))
    scores: list[float] = []

    for toks in doc_token_lists:
        dl = len(toks)
        tf_map = Counter(toks)
        score = 0.0
        for term in q_terms:
            tf = tf_map.get(term, 0)
            if tf == 0:
                continue
            df = doc_freqs.get(term, 0)
            idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
            denom = tf + k1 * (1.0 - b + b * (dl / max(1e-9, avgdl)))
            score += idf * ((tf * (k1 + 1.0)) / max(1e-9, denom))
        scores.append(score)
    return scores


def stable_logsumexp(logits: Sequence[float]) -> float:
    """Numerically stable LogSumExp subtracting max(logits) to prevent overflow/underflow."""
    if not logits:
        return float("-inf")
    m = max(logits)
    if math.isinf(m) and m < 0:
        return float("-inf")
    shifted_sum = sum(math.exp(x - m) for x in logits)
    return m + math.log(shifted_sum)


def stable_softmax(logits: Sequence[float], temperature: float = 1.0) -> list[float]:
    """Numerically stable temperature-scaled softmax."""
    if not logits:
        return []
    temp = max(1e-6, float(temperature))
    scaled = [float(x) / temp for x in logits]
    lse = stable_logsumexp(scaled)
    probs = [math.exp(x - lse) for x in scaled]
    total = sum(probs)
    if total <= 0.0:
        return [1.0 / len(logits)] * len(logits)
    return [p / total for p in probs]


def compute_ece(probs: Sequence[float], labels: Sequence[int], num_bins: int = 5) -> float:
    """Compute Expected Calibration Error (ECE) over probability confidence bins."""
    if not probs or len(probs) != len(labels):
        return 0.0
    n = len(probs)
    ece = 0.0
    for b in range(num_bins):
        low = b / num_bins
        high = (b + 1) / num_bins
        indices = [
            i for i, p in enumerate(probs)
            if (p >= low and p < high) or (b == num_bins - 1 and p == high)
        ]
        if not indices:
            continue
        avg_conf = sum(probs[i] for i in indices) / len(indices)
        avg_acc = sum(labels[i] for i in indices) / len(indices)
        ece += (len(indices) / n) * abs(avg_conf - avg_acc)
    return round(ece, 6)


def compute_ips_weight(logged_rank: int, eta: float = 0.65, min_propensity: float = 0.08) -> float:
    """Compute clipped Inverse Propensity Scoring (IPS) weight correcting top-rank exposure bias."""
    rank = max(1, int(logged_rank))
    propensity = max(min_propensity, 1.0 / (rank ** eta))
    return 1.0 / propensity


def zscore_normalize(values: Sequence[float], clip: float = 4.0) -> list[float]:
    """Scale-invariant Z-score standardization insensitive to positive linear rescaling."""
    if not values:
        return []
    n = len(values)
    mean = sum(values) / n
    var = sum((v - mean) ** 2 for v in values) / n
    std = math.sqrt(var)
    if std <= 1e-12:
        return [0.0] * n
    return [max(-clip, min(clip, (v - mean) / std)) for v in values]


def rank_fusion_scores(
    bm25_scores: Sequence[float],
    dense_scores: Sequence[float],
    docs: Sequence[SignalCorpusDoc],
    config: RankingConfig,
) -> list[float]:
    """Fuse heterogeneous sparse and dense scores via RRF or Z-score + IPS debiasing."""
    n = len(docs)
    if n == 0:
        return []

    ips_adjustments: list[float] = []
    for i, doc in enumerate(docs):
        ips_w = compute_ips_weight(doc.logged_rank, config.ips_eta, config.ips_min_propensity)
        raw_ctr = doc.logged_clicks / max(1, doc.logged_impressions)
        # Gate IPS debiasing lift by topical relevance so high-CTR unrelated clauses never jump ahead
        relevance_gate = max(0.0, dense_scores[i]) + (0.25 if bm25_scores[i] > 0.0 else 0.0)
        debiased_lift = relevance_gate * math.log1p(raw_ctr * ips_w)
        ips_adjustments.append(debiased_lift)

    if config.fusion_mode == FusionMode.ZSCORE:
        z_bm25 = zscore_normalize(bm25_scores, config.zscore_clip)
        z_dense = zscore_normalize(dense_scores, config.zscore_clip)
        z_ips = zscore_normalize(ips_adjustments, config.zscore_clip)
        return [
            config.bm25_weight * zb + config.dense_weight * zd + config.ips_boost_alpha * zi
            for zb, zd, zi in zip(z_bm25, z_dense, z_ips)
        ]

    # RRF: pure rank-based fusion, strictly invariant under any monotonic positive scaling of BM25/dense
    bm25_order = sorted(range(n), key=lambda i: (-bm25_scores[i], docs[i].rule_id))
    dense_order = sorted(range(n), key=lambda i: (-dense_scores[i], docs[i].rule_id))
    bm25_ranks = [0] * n
    dense_ranks = [0] * n
    for pos, idx in enumerate(bm25_order, start=1):
        bm25_ranks[idx] = pos
    for pos, idx in enumerate(dense_order, start=1):
        dense_ranks[idx] = pos

    fused: list[float] = []
    k = max(1, config.rrf_k)
    max_ips = max(ips_adjustments) if ips_adjustments else 1.0
    for i in range(n):
        rrf_val = (
            config.bm25_weight * (1.0 / (k + bm25_ranks[i]))
            + config.dense_weight * (1.0 / (k + dense_ranks[i]))
        )
        ips_norm = (ips_adjustments[i] / max(1e-9, max_ips)) * (0.25 / (k + 1))
        fused.append((rrf_val + config.ips_boost_alpha * ips_norm) * 100.0)
    return fused


def evaluate_ood_gate(
    query_tokens: Sequence[str],
    docs: Sequence[SignalCorpusDoc],
    bm25_scores: Sequence[float],
    dense_scores: Sequence[float],
    config: RankingConfig,
) -> tuple[bool, float, float, float, str]:
    """Check semantic, lexical, and free-energy OOD criteria to reject non-signaling queries."""
    if not docs or not query_tokens:
        return True, 0.0, 0.0, float("inf"), "ERR_OOD_EMPTY_CORPUS_OR_QUERY"

    # Focus OOD lexical check on informative multi-char terms/bigrams to avoid single-CJK stopword collisions
    informative_q = {t for t in query_tokens if len(t) >= 2} or set(query_tokens)
    overlaps: list[float] = []
    for doc in docs:
        d_set = set(tokenize_signal_text(f"{doc.title} {doc.subsystem} {doc.raw_text}"))
        overlap = len(informative_q & d_set) / max(1, len(informative_q))
        overlaps.append(overlap)

    max_cos = max(dense_scores) if dense_scores else 0.0
    max_lex = max(overlaps) if overlaps else 0.0
    max_bm25 = max(bm25_scores) if bm25_scores else 0.0
    temp = max(1e-6, config.temperature)
    signal_logits = [
        (0.25 * bm25_scores[i] + 3.0 * max(0.0, dense_scores[i])) / temp
        for i in range(len(docs))
    ]
    free_energy = -temp * stable_logsumexp(signal_logits)

    if max_lex < config.ood_min_lex_overlap and (max_cos < config.ood_min_cosine or max_bm25 < 0.5):
        return True, max_cos, max_lex, free_energy, "ERR_OOD_NON_SIGNAL_QUERY"
    if max_lex < 0.04 and free_energy > config.ood_energy_threshold:
        return True, max_cos, max_lex, free_energy, "ERR_OOD_ENERGY_THRESHOLD"
    return False, max_cos, max_lex, free_energy, "OK_IN_DOMAIN"
