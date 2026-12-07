"""Public facade service for technical regulation revision TTL filtering and cache invalidation."""

from __future__ import annotations

from dataclasses import replace
from typing import Sequence

from .contracts import RuleRevisionRecord, TtlFilterResult
from .revision_filter import (
    compute_revision_epoch_hash,
    evaluate_revisions_at,
    format_utc_timestamp,
    parse_utc_timestamp,
)


class TechRuleTtlFilterService:
    """Evaluates half-open regulation validity windows and invalidates caches on revision changes."""

    def __init__(
        self,
        initial_records: Sequence[RuleRevisionRecord] = (),
        quarantine_overlapping: bool = True,
    ) -> None:
        self._records: tuple[RuleRevisionRecord, ...] = tuple(sorted(initial_records, key=lambda r: r.rule_id))
        self.quarantine_overlapping = bool(quarantine_overlapping)
        self._revision_epoch_hash: str = compute_revision_epoch_hash(self._records)
        self._cache: dict[tuple[str, str, bool], TtlFilterResult] = {}
        self.invalidation_count: int = 0

    @property
    def revision_epoch_hash(self) -> str:
        return self._revision_epoch_hash

    @property
    def records(self) -> tuple[RuleRevisionRecord, ...]:
        return self._records

    def update_revisions(self, new_records: Sequence[RuleRevisionRecord]) -> str:
        """Update revision catalog and invalidate cached TTL decisions if hash changed."""
        sorted_records = tuple(sorted(new_records, key=lambda r: r.rule_id))
        new_hash = compute_revision_epoch_hash(sorted_records)
        if new_hash != self._revision_epoch_hash:
            self._records = sorted_records
            self._revision_epoch_hash = new_hash
            self._cache.clear()
            self.invalidation_count += 1
        return self._revision_epoch_hash

    def invalidate_cache(self, new_epoch_hash: str | None = None) -> int:
        """Clear cached TTL filter results after upstream revocation/mutation."""
        cleared = len(self._cache)
        self._cache.clear()
        if new_epoch_hash:
            self._revision_epoch_hash = new_epoch_hash
        self.invalidation_count += 1
        return cleared

    def filter_active_revisions(
        self,
        as_of_utc: str,
        subset_records: Sequence[RuleRevisionRecord] | None = None,
    ) -> TtlFilterResult:
        """Return only active, non-abolished, non-superseded revisions valid at as_of_utc."""
        canonical_ts = format_utc_timestamp(parse_utc_timestamp(as_of_utc))
        if subset_records is None:
            cache_key = (self._revision_epoch_hash, canonical_ts, self.quarantine_overlapping)
            cached = self._cache.get(cache_key)
            if cached is not None:
                return replace(cached, cache_hit=True)
            target_records = self._records
            epoch_hash = self._revision_epoch_hash
        else:
            target_records = tuple(sorted(subset_records, key=lambda r: r.rule_id))
            epoch_hash = compute_revision_epoch_hash(target_records)

        decisions, conflicts, abolished_count = evaluate_revisions_at(
            target_records,
            canonical_ts,
            quarantine_overlapping=self.quarantine_overlapping,
        )
        valid_ids = tuple(d.rule_id for d in decisions if d.is_valid)
        filtered_ids = tuple(d.rule_id for d in decisions if not d.is_valid)

        result = TtlFilterResult(
            revision_epoch_hash=epoch_hash,
            as_of_utc=canonical_ts,
            valid_rule_ids=valid_ids,
            filtered_rule_ids=filtered_ids,
            abolished_filtered_count=abolished_count,
            decisions=tuple(decisions),
            overlap_conflicts=tuple(conflicts),
            cache_hit=False,
        )
        if subset_records is None:
            self._cache[(self._revision_epoch_hash, canonical_ts, self.quarantine_overlapping)] = result
        return result
