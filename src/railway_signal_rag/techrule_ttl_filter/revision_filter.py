"""Half-open interval [effective_from, effective_to) evaluator and overlap detector."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Sequence

from .contracts import (
    INACTIVE_STATUSES,
    RevisionChainStatus,
    RevisionOverlapConflict,
    RuleRevisionRecord,
    TtlDecision,
)


def parse_utc_timestamp(ts_str: str) -> datetime:
    """Parse an ISO-8601 timestamp (Z or explicit offset) and normalize to UTC."""
    normalized = ts_str.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_utc_timestamp(dt: datetime) -> str:
    """Format a UTC datetime consistently with Z suffix."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def compute_revision_epoch_hash(records: Sequence[RuleRevisionRecord]) -> str:
    """Compute canonical SHA-256 over the revision chain catalog."""
    payload = sorted(
        (
            {
                "rule_id": r.rule_id,
                "clause_family_id": r.clause_family_id,
                "revision_number": r.revision_number,
                "status": r.status.value,
                "effective_from": r.effective_from,
                "effective_to": r.effective_to,
                "row_version": r.row_version,
            }
            for r in records
        ),
        key=lambda item: item["rule_id"],
    )
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def audit_family_overlaps(
    records: Sequence[RuleRevisionRecord],
) -> tuple[list[RevisionOverlapConflict], set[str]]:
    """Detect overlapping active half-open intervals within each clause family."""
    by_family: dict[str, list[tuple[RuleRevisionRecord, datetime, datetime | None]]] = {}
    malformed_ids: set[str] = set()

    for rec in records:
        if rec.status in INACTIVE_STATUSES:
            continue
        start_dt = parse_utc_timestamp(rec.effective_from)
        end_dt = parse_utc_timestamp(rec.effective_to) if rec.effective_to is not None else None
        if end_dt is not None and end_dt <= start_dt:
            malformed_ids.add(rec.rule_id)
            continue
        by_family.setdefault(rec.clause_family_id, []).append((rec, start_dt, end_dt))

    conflicts: list[RevisionOverlapConflict] = []
    losers: set[str] = set(malformed_ids)

    for family_id, items in sorted(by_family.items()):
        items.sort(key=lambda item: (item[1], -item[0].revision_number, item[0].rule_id))
        for i in range(len(items)):
            rec_a, start_a, end_a = items[i]
            for j in range(i + 1, len(items)):
                rec_b, start_b, end_b = items[j]
                overlap_start = max(start_a, start_b)
                if end_a is None and end_b is None:
                    has_overlap = True
                    overlap_end = None
                elif end_a is None:
                    has_overlap = overlap_start < end_b  # type: ignore[operator]
                    overlap_end = end_b
                elif end_b is None:
                    has_overlap = overlap_start < end_a
                    overlap_end = end_a
                else:
                    min_end = min(end_a, end_b)
                    has_overlap = overlap_start < min_end
                    overlap_end = min_end

                if not has_overlap:
                    continue

                # Deterministic winner: higher revision_number, then later effective_from, then rule_id
                ranked = sorted(
                    [rec_a, rec_b],
                    key=lambda r: (-r.revision_number, -parse_utc_timestamp(r.effective_from).timestamp(), r.rule_id),
                )
                winner = ranked[0]
                loser = ranked[1]
                losers.add(loser.rule_id)
                conflicts.append(
                    RevisionOverlapConflict(
                        clause_family_id=family_id,
                        rule_id_a=rec_a.rule_id,
                        rule_id_b=rec_b.rule_id,
                        overlap_start_utc=format_utc_timestamp(overlap_start),
                        overlap_end_utc=format_utc_timestamp(overlap_end) if overlap_end is not None else None,
                        resolution_winner_id=winner.rule_id,
                        reason_code="ERR_REVISION_OVERLAP",
                    )
                )

    return conflicts, losers


def evaluate_revisions_at(
    records: Sequence[RuleRevisionRecord],
    as_of_utc: str,
    quarantine_overlapping: bool = True,
) -> tuple[list[TtlDecision], list[RevisionOverlapConflict], int]:
    """Filter revisions at exact UTC time using [effective_from, effective_to) semantics."""
    as_of_dt = parse_utc_timestamp(as_of_utc)
    conflicts, conflict_losers = audit_family_overlaps(records)
    decisions: list[TtlDecision] = []
    abolished_count = 0

    for rec in sorted(records, key=lambda r: r.rule_id):
        if rec.status in {RevisionChainStatus.ABOLISHED, RevisionChainStatus.REVOKED, RevisionChainStatus.SUPERSEDED}:
            abolished_count += 1
            decisions.append(
                TtlDecision(
                    rule_id=rec.rule_id,
                    clause_family_id=rec.clause_family_id,
                    is_valid=False,
                    reason_code=f"TTL_EXCLUDED_{rec.status.value}",
                )
            )
            continue

        if rec.status != RevisionChainStatus.ACTIVE:
            decisions.append(
                TtlDecision(
                    rule_id=rec.rule_id,
                    clause_family_id=rec.clause_family_id,
                    is_valid=False,
                    reason_code=f"TTL_INACTIVE_{rec.status.value}",
                )
            )
            continue

        start_dt = parse_utc_timestamp(rec.effective_from)
        end_dt = parse_utc_timestamp(rec.effective_to) if rec.effective_to is not None else None

        if end_dt is not None and end_dt <= start_dt:
            decisions.append(
                TtlDecision(
                    rule_id=rec.rule_id,
                    clause_family_id=rec.clause_family_id,
                    is_valid=False,
                    reason_code="ERR_MALFORMED_INTERVAL",
                )
            )
            continue

        if as_of_dt < start_dt:
            decisions.append(
                TtlDecision(
                    rule_id=rec.rule_id,
                    clause_family_id=rec.clause_family_id,
                    is_valid=False,
                    reason_code="TTL_NOT_YET_EFFECTIVE",
                )
            )
            continue

        # Half-open upper bound: as_of_dt >= end_dt is strictly expired
        if end_dt is not None and as_of_dt >= end_dt:
            decisions.append(
                TtlDecision(
                    rule_id=rec.rule_id,
                    clause_family_id=rec.clause_family_id,
                    is_valid=False,
                    reason_code="TTL_EXPIRED_HALF_OPEN",
                )
            )
            continue

        if quarantine_overlapping and rec.rule_id in conflict_losers:
            decisions.append(
                TtlDecision(
                    rule_id=rec.rule_id,
                    clause_family_id=rec.clause_family_id,
                    is_valid=False,
                    reason_code="TTL_QUARANTINED_OVERLAP_SUPERSEDED",
                )
            )
            continue

        decisions.append(
            TtlDecision(
                rule_id=rec.rule_id,
                clause_family_id=rec.clause_family_id,
                is_valid=True,
                reason_code="TTL_ACTIVE_VALID",
            )
        )

    return decisions, conflicts, abolished_count
