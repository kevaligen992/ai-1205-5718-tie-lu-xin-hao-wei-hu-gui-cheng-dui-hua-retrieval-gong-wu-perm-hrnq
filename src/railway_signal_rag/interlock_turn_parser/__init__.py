"""Interlocking multi-turn query parser with exact character and UTF-8 offset mapping."""

from .contracts import (
    EquipmentEntity,
    LexicalToken,
    ParserReasonCode,
    ResolvedFaultQuery,
    TextSpan,
    TurnUtterance,
)
from .service import InterlockTurnParserService

__all__ = [
    "EquipmentEntity",
    "InterlockTurnParserService",
    "LexicalToken",
    "ParserReasonCode",
    "ResolvedFaultQuery",
    "TextSpan",
    "TurnUtterance",
]
