"""NFKC character/UTF-8 offset mapper, domain tokenizer, and multi-turn coreference resolver."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from .contracts import (
    CoreferenceLink,
    EquipmentEntity,
    LexicalToken,
    TextSpan,
)

SUBSYSTEM_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ZPW-2000A", re.compile(r"ZPW[-\s]?2000A?", re.IGNORECASE)),
    ("CTCS-3", re.compile(r"CTCS[-\s]?3", re.IGNORECASE)),
    ("CTCS-2", re.compile(r"CTCS[-\s]?2", re.IGNORECASE)),
    ("S700K", re.compile(r"S700K", re.IGNORECASE)),
    ("ZYJ7", re.compile(r"ZYJ7", re.IGNORECASE)),
    ("DS6-K5B", re.compile(r"DS6[-\s]?K5B", re.IGNORECASE)),
    ("TYJL-ADX", re.compile(r"TYJL[-\s]?ADX", re.IGNORECASE)),
    ("25Hz相敏轨道电路", re.compile(r"25Hz相敏轨道电路|JRJC1[-\s]?70/240", re.IGNORECASE)),
    ("JYJXC-160/260", re.compile(r"JYJXC[-\s]?160/260", re.IGNORECASE)),
)

TRACK_SECTION_RE = re.compile(
    r"(?<![A-Za-z0-9])\d{2,4}(?:AG|BG|DG|G)(?![A-Za-z0-9])|(?<![A-Za-z0-9])(?:DG\d+|X\d+LA|S[IV]+)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
TURNOUT_RE = re.compile(r"(?:\d+(?:/\d+)?#|双动道岔\d+#?)")
SYMPTOM_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("红光带", re.compile(r"红光带")),
    ("无表示", re.compile(r"无表示|失表|表示缺口")),
    ("动作卡阻", re.compile(r"动作卡阻|卡阻|4\.\dA|不解锁")),
    ("轨出电压异常", re.compile(r"轨出1?电压|轨入电压|功出电压|小轨入")),
    ("空吊", re.compile(r"空吊|油压不足")),
    ("降级OS", re.compile(r"降级|OS模式|FS->(?:OS|C2)|RBC切换超时")),
    ("应答器丢报文", re.compile(r"应答器|BTM|LEU|报文丢失")),
)

ANAPHOR_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("该区段", ("TRACK_SECTION", "SUBSYSTEM")),
    ("这个区段", ("TRACK_SECTION", "SUBSYSTEM")),
    ("该道岔", ("TURNOUT", "SUBSYSTEM")),
    ("这个道岔", ("TURNOUT", "SUBSYSTEM")),
    ("该转辙机", ("SUBSYSTEM", "TURNOUT")),
    ("该设备", ("SUBSYSTEM", "TRACK_SECTION", "TURNOUT")),
    ("上述继电器", ("SUBSYSTEM",)),
    ("刚才提到的设备", ("SUBSYSTEM", "TRACK_SECTION", "TURNOUT")),
    ("它", ("SUBSYSTEM", "TRACK_SECTION", "TURNOUT")),
)

TOKEN_RE = re.compile(r"[A-Za-z0-9]+(?:[-/.][A-Za-z0-9]+)*|[\u4e00-\u9fff]+")


@dataclass(frozen=True)
class OffsetMap:
    """Bijective-range character & UTF-8 byte map between raw and NFKC-normalized text."""

    raw_text: str
    normalized_text: str
    norm_to_raw_char: tuple[tuple[int, int], ...]
    char_to_utf8_byte: tuple[int, ...]


def build_nfkc_offset_map(raw_text: str) -> OffsetMap:
    """Build exact per-character and UTF-8 byte offset alignment across NFKC normalization."""
    char_to_byte: list[int] = [0]
    byte_cursor = 0
    norm_pieces: list[str] = []
    norm_to_raw: list[tuple[int, int]] = []

    for idx, ch in enumerate(raw_text):
        byte_len = len(ch.encode("utf-8"))
        byte_cursor += byte_len
        char_to_byte.append(byte_cursor)

        nfkc_ch = unicodedata.normalize("NFKC", ch)
        if not nfkc_ch:
            continue
        for sub_ch in nfkc_ch:
            norm_pieces.append(sub_ch)
            norm_to_raw.append((idx, idx + 1))

    return OffsetMap(
        raw_text=raw_text,
        normalized_text="".join(norm_pieces),
        norm_to_raw_char=tuple(norm_to_raw),
        char_to_utf8_byte=tuple(char_to_byte),
    )


def map_norm_span(offset_map: OffsetMap, norm_start: int, norm_end: int) -> TextSpan:
    """Project a normalized slice [norm_start, norm_end) back to raw char and UTF-8 byte offsets."""
    if norm_start >= norm_end or not offset_map.norm_to_raw_char:
        return TextSpan(
            char_start=0,
            char_end=0,
            byte_start=0,
            byte_end=0,
            raw_slice="",
            normalized_text=offset_map.normalized_text[norm_start:norm_end],
        )
    clamped_start = max(0, min(norm_start, len(offset_map.norm_to_raw_char) - 1))
    clamped_end = max(clamped_start + 1, min(norm_end, len(offset_map.norm_to_raw_char)))
    raw_start = offset_map.norm_to_raw_char[clamped_start][0]
    raw_end = max(raw_start + 1, offset_map.norm_to_raw_char[clamped_end - 1][1])
    byte_start = offset_map.char_to_utf8_byte[raw_start]
    byte_end = offset_map.char_to_utf8_byte[raw_end]
    return TextSpan(
        char_start=raw_start,
        char_end=raw_end,
        byte_start=byte_start,
        byte_end=byte_end,
        raw_slice=offset_map.raw_text[raw_start:raw_end],
        normalized_text=offset_map.normalized_text[norm_start:norm_end],
    )


def tokenize_with_offsets(offset_map: OffsetMap) -> tuple[LexicalToken, ...]:
    """Tokenize normalized text while preserving exact raw character and UTF-8 byte spans."""
    tokens: list[LexicalToken] = []
    norm_text = offset_map.normalized_text
    for match in TOKEN_RE.finditer(norm_text):
        ns, ne = match.span()
        piece = match.group(0)
        span = map_norm_span(offset_map, ns, ne)
        if re.fullmatch(r"[\u4e00-\u9fff]+", piece) and len(piece) > 2:
            tokens.append(LexicalToken(token=piece, norm_start=ns, norm_end=ne, span=span))
            for i in range(len(piece) - 1):
                bg_start = ns + i
                bg_end = bg_start + 2
                tokens.append(
                    LexicalToken(
                        token=piece[i : i + 2],
                        norm_start=bg_start,
                        norm_end=bg_end,
                        span=map_norm_span(offset_map, bg_start, bg_end),
                    )
                )
        else:
            tokens.append(LexicalToken(token=piece.upper() if piece.isascii() else piece, norm_start=ns, norm_end=ne, span=span))
    return tuple(tokens)


def extract_entities(offset_map: OffsetMap, turn_index: int) -> tuple[EquipmentEntity, ...]:
    """Extract interlocking subsystems, track sections, turnouts, and symptoms with exact spans."""
    norm = offset_map.normalized_text
    found: list[EquipmentEntity] = []
    seen_keys: set[tuple[str, str, int]] = set()

    for canonical, pattern in SUBSYSTEM_PATTERNS:
        for match in pattern.finditer(norm):
            span = map_norm_span(offset_map, match.start(), match.end())
            key = ("SUBSYSTEM", canonical, span.char_start)
            if key not in seen_keys:
                seen_keys.add(key)
                found.append(
                    EquipmentEntity(
                        entity_type="SUBSYSTEM",
                        canonical_name=canonical,
                        turn_index=turn_index,
                        span=span,
                        confidence=0.98,
                    )
                )

    for match in TRACK_SECTION_RE.finditer(norm):
        span = map_norm_span(offset_map, match.start(), match.end())
        canonical = match.group(0).upper()
        key = ("TRACK_SECTION", canonical, span.char_start)
        if key not in seen_keys:
            seen_keys.add(key)
            found.append(
                EquipmentEntity(
                    entity_type="TRACK_SECTION",
                    canonical_name=canonical,
                    turn_index=turn_index,
                    span=span,
                    confidence=0.92,
                )
            )

    for match in TURNOUT_RE.finditer(norm):
        span = map_norm_span(offset_map, match.start(), match.end())
        canonical = match.group(0)
        key = ("TURNOUT", canonical, span.char_start)
        if key not in seen_keys:
            seen_keys.add(key)
            found.append(
                EquipmentEntity(
                    entity_type="TURNOUT",
                    canonical_name=canonical,
                    turn_index=turn_index,
                    span=span,
                    confidence=0.90,
                )
            )

    for canonical, pattern in SYMPTOM_PATTERNS:
        for match in pattern.finditer(norm):
            span = map_norm_span(offset_map, match.start(), match.end())
            key = ("SYMPTOM", canonical, span.char_start)
            if key not in seen_keys:
                seen_keys.add(key)
                found.append(
                    EquipmentEntity(
                        entity_type="SYMPTOM",
                        canonical_name=canonical,
                        turn_index=turn_index,
                        span=span,
                        confidence=0.94,
                    )
                )

    found.sort(key=lambda item: (item.span.char_start, item.entity_type))
    return tuple(found)


def resolve_anaphora(
    current_map: OffsetMap,
    current_turn_index: int,
    prior_entities: list[EquipmentEntity],
    recency_decay: float = 0.72,
    max_lookback_turns: int = 4,
) -> tuple[list[CoreferenceLink], bool]:
    """Resolve Chinese demonstrative/pronoun references against prior turn entities."""
    norm = current_map.normalized_text
    links: list[CoreferenceLink] = []
    unresolved_detected = False

    for phrase, preferred_types in ANAPHOR_RULES:
        start = norm.find(phrase)
        while start != -1:
            end = start + len(phrase)
            anaphor_span = map_norm_span(current_map, start, end)
            best_entity: EquipmentEntity | None = None
            best_score = -1.0
            for candidate in prior_entities:
                turn_gap = current_turn_index - candidate.turn_index
                if turn_gap <= 0 or turn_gap > max_lookback_turns:
                    continue
                if candidate.entity_type not in preferred_types:
                    continue
                type_rank_bonus = 1.0 - 0.15 * preferred_types.index(candidate.entity_type)
                score = candidate.confidence * (recency_decay ** (turn_gap - 1)) * type_rank_bonus
                if score > best_score:
                    best_score = score
                    best_entity = candidate
            if best_entity is not None:
                links.append(
                    CoreferenceLink(
                        anaphor_text=phrase,
                        anaphor_span=anaphor_span,
                        target_entity=best_entity,
                        resolution_score=round(best_score, 4),
                    )
                )
            else:
                unresolved_detected = True
            start = norm.find(phrase, end)

    return links, unresolved_detected
