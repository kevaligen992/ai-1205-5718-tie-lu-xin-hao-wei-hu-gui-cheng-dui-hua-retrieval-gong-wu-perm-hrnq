"""Public facade service for multi-turn interlocking fault dialogue parsing."""

from __future__ import annotations

import hashlib
import unicodedata
from typing import Sequence

from .contracts import (
    EquipmentEntity,
    ParserReasonCode,
    ResolvedFaultQuery,
    TurnUtterance,
)
from .turn_lexer import (
    build_nfkc_offset_map,
    extract_entities,
    resolve_anaphora,
    tokenize_with_offsets,
)


class InterlockTurnParserService:
    """Parses multi-turn signal duty dialogues with exact NFKC/UTF-8 span tracking."""

    def __init__(self, max_coref_lookback_turns: int = 4, recency_decay: float = 0.72) -> None:
        self.max_coref_lookback_turns = max(1, int(max_coref_lookback_turns))
        self.recency_decay = float(recency_decay)

    @staticmethod
    def _is_control_only(text: str) -> bool:
        return all(unicodedata.category(ch).startswith("C") or ch.isspace() for ch in text)

    def parse_dialogue(
        self,
        session_id: str,
        turns: Sequence[TurnUtterance],
    ) -> ResolvedFaultQuery:
        """Parse an ordered sequence of dialogue turns and return the resolved active query."""
        if not turns:
            return ResolvedFaultQuery(
                session_id=session_id,
                active_turn_index=0,
                raw_text="",
                normalized_text="",
                query_terms=(),
                expanded_query="",
                subsystems=(),
                entities=(),
                tokens=(),
                coreference_links=(),
                reason_codes=(ParserReasonCode.ERR_EMPTY_TURN,),
                query_fingerprint=hashlib.sha256(b"empty").hexdigest()[:16],
            )

        ordered_turns = sorted(turns, key=lambda item: item.turn_index)
        active_turn = ordered_turns[-1]
        if not active_turn.text:
            return ResolvedFaultQuery(
                session_id=session_id,
                active_turn_index=active_turn.turn_index,
                raw_text="",
                normalized_text="",
                query_terms=(),
                expanded_query="",
                subsystems=(),
                entities=(),
                tokens=(),
                coreference_links=(),
                reason_codes=(ParserReasonCode.ERR_EMPTY_TURN,),
                query_fingerprint=hashlib.sha256(f"{session_id}:empty".encode("utf-8")).hexdigest()[:16],
            )

        if self._is_control_only(active_turn.text):
            return ResolvedFaultQuery(
                session_id=session_id,
                active_turn_index=active_turn.turn_index,
                raw_text=active_turn.text,
                normalized_text="",
                query_terms=(),
                expanded_query="",
                subsystems=(),
                entities=(),
                tokens=(),
                coreference_links=(),
                reason_codes=(ParserReasonCode.ERR_CONTROL_CHAR_ONLY,),
                query_fingerprint=hashlib.sha256(f"{session_id}:ctrl".encode("utf-8")).hexdigest()[:16],
            )

        prior_entities: list[EquipmentEntity] = []
        for turn in ordered_turns[:-1]:
            if not turn.text or self._is_control_only(turn.text):
                continue
            omap = build_nfkc_offset_map(turn.text)
            prior_entities.extend(extract_entities(omap, turn.turn_index))

        active_map = build_nfkc_offset_map(active_turn.text)
        active_tokens = tokenize_with_offsets(active_map)
        active_entities = extract_entities(active_map, active_turn.turn_index)
        coref_links, unresolved = resolve_anaphora(
            active_map,
            active_turn.turn_index,
            prior_entities,
            recency_decay=self.recency_decay,
            max_lookback_turns=self.max_coref_lookback_turns,
        )

        # Carry forward unambiguous subsystem/symptom anchors from immediate prior turns when active turn uses anaphora
        carried_terms: list[str] = []
        subsystems: list[str] = []
        for ent in active_entities:
            if ent.entity_type == "SUBSYSTEM" and ent.canonical_name not in subsystems:
                subsystems.append(ent.canonical_name)
        for link in coref_links:
            if link.target_entity.canonical_name not in carried_terms:
                carried_terms.append(link.target_entity.canonical_name)
            if link.target_entity.entity_type == "SUBSYSTEM" and link.target_entity.canonical_name not in subsystems:
                subsystems.append(link.target_entity.canonical_name)
        if coref_links:
            for ent in prior_entities:
                if active_turn.turn_index - ent.turn_index <= self.max_coref_lookback_turns:
                    if ent.entity_type in {"SUBSYSTEM", "SYMPTOM"} and ent.canonical_name not in carried_terms:
                        carried_terms.append(ent.canonical_name)
                    if ent.entity_type == "SUBSYSTEM" and ent.canonical_name not in subsystems:
                        subsystems.append(ent.canonical_name)

        query_terms: list[str] = []
        for tok in active_tokens:
            if tok.token not in query_terms:
                query_terms.append(tok.token)
        for term in carried_terms:
            if term not in query_terms:
                query_terms.append(term)

        expanded_query = " ".join([active_map.normalized_text] + [t for t in carried_terms if t not in active_map.normalized_text]).strip()
        reasons: list[ParserReasonCode] = [ParserReasonCode.OK_TURN_PARSED]
        if coref_links:
            reasons.append(ParserReasonCode.OK_COREF_RESOLVED)
        elif unresolved:
            reasons.append(ParserReasonCode.WARN_COREF_UNRESOLVED)

        fingerprint = hashlib.sha256(
            f"{session_id}|{active_turn.turn_index}|{expanded_query}".encode("utf-8")
        ).hexdigest()[:16]

        return ResolvedFaultQuery(
            session_id=session_id,
            active_turn_index=active_turn.turn_index,
            raw_text=active_turn.text,
            normalized_text=active_map.normalized_text,
            query_terms=tuple(query_terms),
            expanded_query=expanded_query,
            subsystems=tuple(subsystems),
            entities=active_entities,
            tokens=active_tokens,
            coreference_links=tuple(coref_links),
            reason_codes=tuple(reasons),
            query_fingerprint=fingerprint,
        )
