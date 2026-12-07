"""Standalone unit tests for relay_span_verifier."""

from __future__ import annotations

import unittest

from railway_signal_rag.relay_span_verifier import (
    CitationClaim,
    GroundableClause,
    RelaySpanVerifierService,
)
from railway_signal_rag.relay_span_verifier.span_grounder import (
    compute_span_sha256,
    utf8_byte_range,
)


class TestRelaySpanVerifier(unittest.TestCase):
    """Verify exact char/UTF-8 citation span grounding and rejection of abolished/tampered claims."""

    def setUp(self) -> None:
        self.svc = RelaySpanVerifierService(min_grounding_ratio=0.05, max_claims=4)
        self.clause = GroundableClause(
            rule_id="TG-ZPW2000A-2024-R2",
            clause_family_id="FAM-ZPW",
            revision_number=2,
            status="ACTIVE",
            title="ZPW-2000A 红光带规程",
            subsystem="ZPW-2000A",
            raw_text="⚠️ 衰耗盘轨出1电压正常≥240mV。严禁盲目甩开调谐单元。",
            calibrated_prob=0.82,
        )

    def test_exact_char_and_utf8_byte_slice_verified_with_multibyte_prefix(self) -> None:
        """Multi-byte emoji/CJK prefix keeps exact char and UTF-8 byte offsets aligned."""
        sheet = self.svc.build_verified_sheet(
            session_id="S-VER-1",
            query_terms=("ZPW-2000A", "轨出1电压", "调谐单元"),
            clauses=[self.clause],
            policy_epoch_hash="pol-1",
            revision_epoch_hash="rev-1",
        )
        self.assertFalse(sheet.abstained)
        self.assertGreaterEqual(len(sheet.citations), 1)
        raw = self.clause.raw_text
        raw_bytes = raw.encode("utf-8")
        for cit in sheet.citations:
            self.assertEqual(raw[cit.char_start : cit.char_end], cit.claim_text)
            self.assertEqual(raw_bytes[cit.byte_start : cit.byte_end].decode("utf-8"), cit.claim_text)
            self.assertEqual(compute_span_sha256(cit.claim_text), cit.span_sha256)

    def test_tampered_span_hash_rejected(self) -> None:
        """Tampered claim text or hash triggers ERR_SPAN_HASH_MISMATCH."""
        raw = self.clause.raw_text
        cs = raw.index("衰耗盘")
        ce = cs + 10
        bs, be = utf8_byte_range(raw, cs, ce)
        tampered = CitationClaim(
            rule_id=self.clause.rule_id,
            claim_text="篡改后的电压数值",
            char_start=cs,
            char_end=ce,
            byte_start=bs,
            byte_end=be,
            span_sha256=compute_span_sha256(raw[cs:ce]),
        )
        sheet = self.svc.verify_explicit_claims(
            "S-TAMPER",
            [(tampered, 0.5)],
            {self.clause.rule_id: self.clause},
            "pol-1",
            "rev-1",
        )
        self.assertTrue(sheet.abstained)
        self.assertEqual(sheet.diagnostics[0].reason_code, "ERR_SPAN_HASH_MISMATCH")

    def test_corrupted_utf8_byte_offset_rejected(self) -> None:
        """Mismatched UTF-8 byte range triggers ERR_UTF8_OFFSET_MISMATCH."""
        raw = self.clause.raw_text
        cs = raw.index("衰耗盘")
        ce = cs + 8
        bad_claim = CitationClaim(
            rule_id=self.clause.rule_id,
            claim_text=raw[cs:ce],
            char_start=cs,
            char_end=ce,
            byte_start=cs,  # wrong: treated char offset as byte offset!
            byte_end=ce,
            span_sha256=compute_span_sha256(raw[cs:ce]),
        )
        sheet = self.svc.verify_explicit_claims(
            "S-UTF8-ERR",
            [(bad_claim, 0.5)],
            {self.clause.rule_id: self.clause},
            "pol-1",
            "rev-1",
        )
        self.assertTrue(sheet.abstained)
        self.assertEqual(sheet.diagnostics[0].reason_code, "ERR_UTF8_OFFSET_MISMATCH")

    def test_abolished_clause_claim_rejected(self) -> None:
        """Attempting to verify a claim from an ABOLISHED clause triggers ERR_ABOLISHED_CLAUSE_CITED."""
        abolished = GroundableClause(
            rule_id="TG-OLD",
            clause_family_id="FAM-ZPW",
            revision_number=1,
            status="ABOLISHED",
            title="旧规",
            subsystem="ZPW-2000A",
            raw_text="旧版允许甩开调谐单元。",
            calibrated_prob=0.5,
        )
        claim = CitationClaim("TG-OLD", "旧版允许甩开调谐单元。", 0, len(abolished.raw_text), 0, len(abolished.raw_text.encode("utf-8")), compute_span_sha256(abolished.raw_text))
        sheet = self.svc.verify_explicit_claims("S-ABO", [(claim, 0.5)], {"TG-OLD": abolished}, "p", "r")
        self.assertTrue(sheet.abstained)
        self.assertEqual(sheet.diagnostics[0].reason_code, "ERR_ABOLISHED_CLAUSE_CITED")

    def test_ood_abstention_produces_empty_citations(self) -> None:
        """OOD-abstained upstream response emits ABSTAINED_OOD sheet with zero citations."""
        sheet = self.svc.build_verified_sheet(
            "S-OOD",
            ("食堂", "菜谱"),
            [self.clause],
            "pol-1",
            "rev-1",
            ood_abstained=True,
            ood_reason="ERR_OOD_NON_SIGNAL_QUERY",
        )
        self.assertTrue(sheet.abstained)
        self.assertEqual(sheet.status, "ABSTAINED_OOD")
        self.assertEqual(sheet.citations, ())

    def test_low_grounding_overlap_filtered_out(self) -> None:
        """Claims with overlap below min_grounding_ratio trigger ERR_LOW_GROUNDING_OVERLAP."""
        strict_svc = RelaySpanVerifierService(min_grounding_ratio=0.9)
        sheet = strict_svc.build_verified_sheet(
            "S-LOW",
            ("毫无关联词A", "毫无关联词B"),
            [self.clause],
            "pol-1",
            "rev-1",
        )
        self.assertTrue(sheet.abstained)
        self.assertEqual(sheet.diagnostics[0].reason_code, "ERR_LOW_GROUNDING_OVERLAP")


if __name__ == "__main__":
    unittest.main()
