"""Sentence span grounding, UTF-8 byte alignment, and claim verification logic."""

from __future__ import annotations

import hashlib
import re
import unicodedata

from .contracts import (
    CitationClaim,
    GroundableClause,
    SpanMismatchDiagnostic,
    VerifiedCitation,
)

SENTENCE_SPLIT_RE = re.compile(r"[^。；;！!?\n]+[。；;！!?]?")
ALLOWED_ACTIVE_STATUS = "ACTIVE"


def compute_span_sha256(text_slice: str) -> str:
    """Compute SHA-256 digest of exact UTF-8 encoded evidence substring."""
    return hashlib.sha256(text_slice.encode("utf-8")).hexdigest()[:24]


def utf8_byte_range(raw_text: str, char_start: int, char_end: int) -> tuple[int, int]:
    """Compute exact UTF-8 byte range [byte_start, byte_end) for raw_text[char_start:char_end]."""
    prefix_bytes = len(raw_text[:char_start].encode("utf-8"))
    slice_bytes = len(raw_text[char_start:char_end].encode("utf-8"))
    return prefix_bytes, prefix_bytes + slice_bytes


def extract_sentence_claims(
    clause: GroundableClause,
    query_terms: tuple[str, ...],
    max_claims: int = 2,
) -> list[tuple[CitationClaim, float]]:
    """Extract highest-relevance sentence spans from a clause with exact char & byte offsets."""
    raw = clause.raw_text
    if not raw:
        return []
    q_norm = {unicodedata.normalize("NFKC", t).upper() for t in query_terms if t.strip()}
    scored: list[tuple[float, int, CitationClaim]] = []

    for match in SENTENCE_SPLIT_RE.finditer(raw):
        seg = match.group(0)
        if not seg.strip():
            continue
        cs, ce = match.span()
        # Trim leading/trailing whitespace while preserving exact raw index
        while cs < ce and raw[cs].isspace():
            cs += 1
        while ce > cs and raw[ce - 1].isspace():
            ce -= 1
        if cs >= ce:
            continue
        exact_slice = raw[cs:ce]
        norm_slice = unicodedata.normalize("NFKC", exact_slice).upper()
        hits = sum(1 for term in q_norm if term in norm_slice)
        overlap = hits / max(1, len(q_norm))
        # Bonus for concrete electrical/mechanical measurement thresholds
        has_metric = 1.0 if re.search(r"\d+(?:\.\d+)?(?:mV|V|A|MPa|mm|Ω|Hz|ms)", exact_slice, re.I) else 0.0
        score = overlap + 0.15 * has_metric
        bs, be = utf8_byte_range(raw, cs, ce)
        claim = CitationClaim(
            rule_id=clause.rule_id,
            claim_text=exact_slice,
            char_start=cs,
            char_end=ce,
            byte_start=bs,
            byte_end=be,
            span_sha256=compute_span_sha256(exact_slice),
        )
        scored.append((score, cs, claim))

    scored.sort(key=lambda item: (-item[0], item[1]))
    return [(claim, round(score, 4)) for score, _, claim in scored[:max_claims]]


def verify_claim_against_clause(
    claim: CitationClaim,
    clause: GroundableClause,
    grounding_overlap: float,
    min_grounding_ratio: float = 0.05,
) -> tuple[VerifiedCitation | None, SpanMismatchDiagnostic | None]:
    """Verify that a claim cites an ACTIVE clause and matches exact char/UTF-8 offsets & SHA-256."""
    if clause.status != ALLOWED_ACTIVE_STATUS:
        return (
            None,
            SpanMismatchDiagnostic(
                rule_id=clause.rule_id,
                reason_code="ERR_ABOLISHED_CLAUSE_CITED",
                detail=f"Clause status is {clause.status}, cannot cite non-ACTIVE regulation.",
            ),
        )

    raw = clause.raw_text
    if claim.char_start < 0 or claim.char_end > len(raw) or claim.char_start >= claim.char_end:
        return (
            None,
            SpanMismatchDiagnostic(
                rule_id=clause.rule_id,
                reason_code="ERR_SPAN_OUT_OF_BOUNDS",
                detail=f"Span [{claim.char_start}, {claim.char_end}) out of bounds for len={len(raw)}.",
            ),
        )

    actual_slice = raw[claim.char_start : claim.char_end]
    expected_bs, expected_be = utf8_byte_range(raw, claim.char_start, claim.char_end)
    if claim.byte_start != expected_bs or claim.byte_end != expected_be:
        return (
            None,
            SpanMismatchDiagnostic(
                rule_id=clause.rule_id,
                reason_code="ERR_UTF8_OFFSET_MISMATCH",
                detail=(
                    f"UTF-8 byte span [{claim.byte_start}, {claim.byte_end}) "
                    f"differs from expected [{expected_bs}, {expected_be})."
                ),
            ),
        )

    actual_hash = compute_span_sha256(actual_slice)
    if actual_hash != claim.span_sha256 or actual_slice != claim.claim_text:
        return (
            None,
            SpanMismatchDiagnostic(
                rule_id=clause.rule_id,
                reason_code="ERR_SPAN_HASH_MISMATCH",
                detail="Claim text or SHA-256 digest does not match authoritative source slice.",
            ),
        )

    if grounding_overlap < min_grounding_ratio:
        return (
            None,
            SpanMismatchDiagnostic(
                rule_id=clause.rule_id,
                reason_code="ERR_LOW_GROUNDING_OVERLAP",
                detail=f"Grounding overlap {grounding_overlap:.4f} < {min_grounding_ratio:.4f}.",
            ),
        )

    return (
        VerifiedCitation(
            rule_id=clause.rule_id,
            clause_family_id=clause.clause_family_id,
            revision_number=clause.revision_number,
            title=clause.title,
            calibrated_prob=clause.calibrated_prob,
            claim_text=actual_slice,
            char_start=claim.char_start,
            char_end=claim.char_end,
            byte_start=claim.byte_start,
            byte_end=claim.byte_end,
            span_sha256=actual_hash,
            grounding_overlap=grounding_overlap,
        ),
        None,
    )
