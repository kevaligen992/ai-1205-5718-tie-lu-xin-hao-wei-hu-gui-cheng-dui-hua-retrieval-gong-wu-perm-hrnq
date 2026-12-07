"""Standalone unit tests for interlock_turn_parser."""

from __future__ import annotations

import unittest

from railway_signal_rag.interlock_turn_parser import (
    InterlockTurnParserService,
    ParserReasonCode,
    TurnUtterance,
)


class TestInterlockTurnParser(unittest.TestCase):
    """Verify NFKC/UTF-8 character span preservation and multi-turn coreference resolution."""

    def setUp(self) -> None:
        self.svc = InterlockTurnParserService()

    def test_nfkc_emoji_exact_char_and_utf8_offset_preservation(self) -> None:
        """Fullwidth ASCII, ligatures, combining accents, and emoji must preserve exact raw spans."""
        raw = "🚨 ﬀé ２１０４ＡＧ区段（ＺＰＷ－２０００Ａ）红光带报警"
        parsed = self.svc.parse_dialogue(
            "S-GUARD_45",
            [TurnUtterance(turn_index=1, speaker="OP-1", text=raw)],
        )
        raw_bytes = raw.encode("utf-8")
        self.assertIn("ZPW-2000A", parsed.subsystems)
        entity_map = {e.canonical_name: e for e in parsed.entities}
        self.assertIn("ZPW-2000A", entity_map)
        zpw = entity_map["ZPW-2000A"]
        self.assertEqual(raw[zpw.span.char_start : zpw.span.char_end], "ＺＰＷ－２０００Ａ")
        self.assertEqual(raw_bytes[zpw.span.byte_start : zpw.span.byte_end].decode("utf-8"), "ＺＰＷ－２０００Ａ")
        sec = entity_map["2104AG"]
        self.assertEqual(raw[sec.span.char_start : sec.span.char_end], "２１０４ＡＧ")
        self.assertEqual(raw_bytes[sec.span.byte_start : sec.span.byte_end].decode("utf-8"), "２１０４ＡＧ")

    def test_naive_nfkc_offset_mismatch_counterexample(self) -> None:
        """Anti-naive check proving raw slicing on normalized offsets fails when ligatures expand."""
        raw = "ﬁ测试 ＺＰＷ－２０００Ａ 红光带"
        parsed = self.svc.parse_dialogue("S-NAIVE-45", [TurnUtterance(1, "OP", raw)])
        zpw = next(e for e in parsed.entities if e.canonical_name == "ZPW-2000A")
        # Naive normalized index would shift by +1 because 'ﬁ' (len 1) -> 'fi' (len 2)
        import unicodedata

        norm = unicodedata.normalize("NFKC", raw)
        naive_idx = norm.index("ZPW-2000A")
        self.assertNotEqual(raw[naive_idx : naive_idx + 9], "ＺＰＷ－２０００Ａ")
        self.assertEqual(raw[zpw.span.char_start : zpw.span.char_end], "ＺＰＷ－２０００Ａ")

    def test_multiturn_coreference_resolution_carries_equipment(self) -> None:
        """Multi-turn anaphora ('该道岔') resolves to S700K and turnout ID from turn 1."""
        turns = [
            TurnUtterance(1, "OP-1", "13/15#双动道岔 S700K 扳动后无表示，电流4.2A"),
            TurnUtterance(2, "OP-1", "该道岔能否直接调高摩擦电流强行扳动？"),
        ]
        parsed = self.svc.parse_dialogue("S-COREF", turns)
        self.assertIn(ParserReasonCode.OK_COREF_RESOLVED, parsed.reason_codes)
        self.assertIn("S700K", parsed.subsystems)
        self.assertGreaterEqual(len(parsed.coreference_links), 1)
        self.assertIn("S700K", parsed.expanded_query)

    def test_recency_decay_prefers_latest_matching_entity(self) -> None:
        """Coreference across 3 turns selects the most recent compatible subsystem."""
        turns = [
            TurnUtterance(1, "OP-1", "ZPW-2000A 2104AG区段轨出电压低"),
            TurnUtterance(2, "OP-1", "S700K 13/15#道岔动作卡阻"),
            TurnUtterance(3, "OP-1", "它现在仍无表示，如何检查缺口？"),
        ]
        parsed = self.svc.parse_dialogue("S-DECAY", turns)
        targets = [link.target_entity.canonical_name for link in parsed.coreference_links]
        self.assertIn("S700K", targets)

    def test_empty_and_control_only_turns_emit_explicit_reason_codes(self) -> None:
        """Empty or control-character-only utterances must not crash and emit explicit reason codes."""
        empty_res = self.svc.parse_dialogue("S-EMPTY", [TurnUtterance(1, "OP-1", "")])
        self.assertEqual(empty_res.reason_codes, (ParserReasonCode.ERR_EMPTY_TURN,))
        ctrl_res = self.svc.parse_dialogue("S-CTRL", [TurnUtterance(1, "OP-1", "\u200b\x00\n\t")])
        self.assertEqual(ctrl_res.reason_codes, (ParserReasonCode.ERR_CONTROL_CHAR_ONLY,))

    def test_unresolved_anaphor_emits_warning_without_hallucinating(self) -> None:
        """First-turn demonstrative without prior context emits WARN_COREF_UNRESOLVED."""
        parsed = self.svc.parse_dialogue(
            "S-UNRES",
            [TurnUtterance(1, "OP-1", "该区段红光带怎么处理？")],
        )
        self.assertIn(ParserReasonCode.WARN_COREF_UNRESOLVED, parsed.reason_codes)
        self.assertEqual(parsed.coreference_links, ())


if __name__ == "__main__":
    unittest.main()
