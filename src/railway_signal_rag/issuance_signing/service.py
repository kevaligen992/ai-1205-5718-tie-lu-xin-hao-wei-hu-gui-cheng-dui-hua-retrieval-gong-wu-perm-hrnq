"""Public facade for issuance adjudication and same-query signed-result read-back."""

from __future__ import annotations

import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any

from ..core.signal_db import resolve_writable_state_dir
from .adjudicator import AdjudicationContext, adjudicate
from .contracts import IssuanceVerdict
from . import registry


class IssuanceSigningService:
    """Adjudicates signability and persists/read-back issuance documents per query_id."""

    def __init__(self, state_dir: str | Path | None = None) -> None:
        self.state_dir = resolve_writable_state_dir(state_dir)
        self.db_path = self.state_dir / "issuance_signing.sqlite3"

    def adjudicate(self, ctx: AdjudicationContext) -> IssuanceVerdict:
        """Run the deterministic scope + basis-reconciliation adjudication."""
        return adjudicate(ctx)

    def record(self, verdict: IssuanceVerdict) -> IssuanceVerdict:
        """Assign issuance id/sequence and atomically persist when ``query_id`` is set."""
        if not verdict.query_id:
            return verdict
        seq = registry.next_seq(self.db_path, verdict.query_id)
        issuance_id = f"ISS-{uuid.uuid4().hex[:12]}"
        persisted = replace(verdict, issuance_id=issuance_id, seq=seq)
        registry.insert_issuance(self.db_path, persisted.to_dict())
        return persisted

    def read_issuance(self, query_id: str, seq: int | None = None) -> dict[str, Any] | None:
        """Read back one signed issuance (specific seq or the latest) for a query."""
        if seq is not None:
            return registry.get_issuance_by_seq(self.db_path, query_id, seq)
        return registry.get_latest_issuance(self.db_path, query_id)

    def read_history(self, query_id: str) -> list[dict[str, Any]]:
        """Read back every signing of the same question in ascending sequence."""
        return registry.list_issuance_history(self.db_path, query_id)

    def count(self, query_id: str | None = None) -> int:
        return registry.count_issuances(self.db_path, query_id)
