"""Explicit data contracts for multi-turn interlocking fault query parsing."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class ParserReasonCode(str, Enum):
    """Deterministic diagnostic codes emitted by turn parsing."""

    OK_TURN_PARSED = "OK_TURN_PARSED"
    OK_COREF_RESOLVED = "OK_COREF_RESOLVED"
    WARN_COREF_UNRESOLVED = "WARN_COREF_UNRESOLVED"
    ERR_EMPTY_TURN = "ERR_EMPTY_TURN"
    ERR_CONTROL_CHAR_ONLY = "ERR_CONTROL_CHAR_ONLY"


@dataclass(frozen=True)
class TurnUtterance:
    """Single user utterance in an interlocking fault troubleshooting session."""

    turn_index: int
    speaker: str
    text: str


@dataclass(frozen=True)
class TextSpan:
    """Exact character and UTF-8 byte offsets within the unnormalized source text."""

    char_start: int
    char_end: int
    byte_start: int
    byte_end: int
    raw_slice: str
    normalized_text: str


@dataclass(frozen=True)
class LexicalToken:
    """Normalized lexical token aligned back to its raw character/byte span."""

    token: str
    norm_start: int
    norm_end: int
    span: TextSpan


@dataclass(frozen=True)
class EquipmentEntity:
    """Extracted railway signal equipment, section, turnout, or symptom entity."""

    entity_type: str
    canonical_name: str
    turn_index: int
    span: TextSpan
    confidence: float


@dataclass(frozen=True)
class CoreferenceLink:
    """Resolved anaphora linking a demonstrative phrase to a prior turn entity."""

    anaphor_text: str
    anaphor_span: TextSpan
    target_entity: EquipmentEntity
    resolution_score: float


@dataclass(frozen=True)
class ResolvedFaultQuery:
    """Complete parsed multi-turn query with offset-preserved entities and expanded terms."""

    session_id: str
    active_turn_index: int
    raw_text: str
    normalized_text: str
    query_terms: tuple[str, ...]
    expanded_query: str
    subsystems: tuple[str, ...]
    entities: tuple[EquipmentEntity, ...]
    tokens: tuple[LexicalToken, ...]
    coreference_links: tuple[CoreferenceLink, ...]
    reason_codes: tuple[ParserReasonCode, ...] = field(default_factory=tuple)
    query_fingerprint: str = ""
