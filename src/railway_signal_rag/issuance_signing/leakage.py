"""Defense-in-depth leakage guard for post-downgrade basis sheets and retrieval results.

The retrieval pipeline never builds candidates or citations from ACL/TTL-excluded
clauses; this module additionally scans every evidence-bearing output string against
verbatim sentence fragments of withheld clauses so a regression cannot surface an
over-privileged provision through any output channel.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Sequence

from .contracts import LeakageCheck, ScopeClass

SENTENCE_SPLIT_RE = re.compile(r"[^。；;！!?\n]+[。；;！!?]?")
MIN_FRAGMENT_LEN = 8


def classify_scope(bureau: str, depot: str, line_code: str) -> str:
    """Classify a clause as whole-railway general or depot/section-specific.

    A clause is 全路通用 when its depot and line scopes are both wildcards
    (``depot=ALL, line_code=ALL``); the issuing ``bureau`` may still be concrete
    (e.g. 北京局发布的全路通用载频防护规程). Any concrete depot/line binding makes
    the clause a 本段/本线专用 provision.
    """
    if depot == "ALL" and line_code == "ALL":
        return ScopeClass.GENERAL_UNIVERSAL.value
    return ScopeClass.SECTION_SPECIFIC.value


def extract_verbatim_fragments(raw_text: str) -> tuple[str, ...]:
    """Return long verbatim sentence fragments of a clause usable as leak canaries."""
    fragments: list[str] = []
    for match in SENTENCE_SPLIT_RE.finditer(raw_text or ""):
        seg = match.group(0).strip()
        if len(seg) >= MIN_FRAGMENT_LEN:
            fragments.append(seg)
    return tuple(fragments)


@dataclass(frozen=True)
class WithheldText:
    """A withheld clause whose body must never appear in evidence output."""

    rule_id: str
    raw_text: str


def find_fragment_hits(text: str, fragments_by_rule: dict[str, Sequence[str]]) -> list[dict]:
    """Return every (rule_id, fragment prefix) hit of withheld fragments inside ``text``."""
    hits: list[dict] = []
    for rule_id, fragments in fragments_by_rule.items():
        for fragment in fragments:
            if fragment and fragment in text:
                hits.append(
                    {
                        "rule_id": rule_id,
                        "matched_fragment": fragment[:48],
                        "match_length": len(fragment),
                    }
                )
                break  # one violation per withheld rule per scanned string is enough
    return hits


def audit_evidence_strings(
    evidence_fields: Sequence[tuple[str, str]],
    withheld_texts: Sequence[WithheldText],
) -> LeakageCheck:
    """Scan named evidence strings and produce a structured leakage audit."""
    fragments_by_rule: dict[str, tuple[str, ...]] = {
        w.rule_id: extract_verbatim_fragments(w.raw_text) for w in withheld_texts
    }
    canary_rule_ids = tuple(fragments_by_rule.keys())
    violations: list[dict] = []
    scanned_string_count = 0
    field_names: set[str] = set()

    for field_name, text in evidence_fields:
        if text is None:
            continue
        field_names.add(field_name)
        for line in _iter_strings(text):
            if not line.strip():
                continue
            scanned_string_count += 1
            for hit in find_fragment_hits(line, fragments_by_rule):
                violations.append(
                    {
                        "field": field_name,
                        "rule_id": hit["rule_id"],
                        "matched_fragment": hit["matched_fragment"],
                    }
                )

    return LeakageCheck(
        passed=not violations,
        scanned_field_count=len(field_names),
        scanned_string_count=scanned_string_count,
        violations=tuple(violations),
        canary_rule_ids=canary_rule_ids,
    )


def _iter_strings(value: object) -> Iterable[str]:
    """Yield string leaves from nested dict/list evidence structures."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _iter_strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _iter_strings(item)
