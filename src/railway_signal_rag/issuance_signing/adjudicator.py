"""Deterministic issuance adjudication: scope grouping + cross-epoch basis reconciliation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from ..relay_span_verifier.contracts import TroubleshootingBasisSheet
from .contracts import (
    ConclusionSigning,
    IssuanceStatus,
    IssuanceVerdict,
    LeakageCheck,
    ScopeClass,
    SegmentVerdict,
    SignStatus,
    WithheldClauseRef,
)
from .leakage import WithheldText, audit_evidence_strings, classify_scope


@dataclass(frozen=True)
class ClauseMeta:
    """Scope/metadata needed by the adjudicator for one authoritative catalog clause."""

    rule_id: str
    clause_family_id: str
    subsystem: str
    clearance_level: str
    bureau: str
    depot: str
    line_code: str
    title: str
    raw_text: str


@dataclass(frozen=True)
class AdjudicationContext:
    """All inputs required to judge signability for one query execution."""

    query_id: str | None
    session_id: str
    query_text: str
    operator_id: str
    credential_clearance: str
    credential_version: int
    downgrade_id: str | None
    recorded_at_utc: str
    sheet: TroubleshootingBasisSheet
    clause_meta: Mapping[str, ClauseMeta]
    acl_decisions: Mapping[str, Any]
    candidate_titles: Sequence[tuple[str, str]]
    prior_issuance: Mapping[str, Any] | None = None
    note: str = ""


GENERAL_LABEL = "全路通用规程"
SECTION_LABEL = "本段专用作业规程"
OTHER_LABEL = "其他规程"


def _scope_label(scope_class: str, subsystem: str) -> str:
    if scope_class == "GENERAL_UNIVERSAL":
        return f"{GENERAL_LABEL}·{subsystem}（全路通用）"
    if scope_class == "SECTION_SPECIFIC":
        return f"{SECTION_LABEL}·{subsystem}（本站段/线别专用）"
    return f"{OTHER_LABEL}·{subsystem}"


def _facet_key(scope_class: str, family_id: str) -> str:
    return f"{scope_class}:{family_id}"


def _compact_citation(cit: Any) -> dict[str, Any]:
    return {
        "rule_id": cit.rule_id,
        "clause_family_id": cit.clause_family_id,
        "revision_number": cit.revision_number,
        "title": cit.title,
        "claim_text": cit.claim_text,
        "char_start": cit.char_start,
        "char_end": cit.char_end,
        "byte_start": cit.byte_start,
        "byte_end": cit.byte_end,
        "span_sha256": cit.span_sha256,
        "grounding_overlap": cit.grounding_overlap,
    }


def _acl_reason_for(rule_id: str, decisions: Mapping[str, Any]) -> tuple[str, str | None]:
    decision = decisions.get(rule_id)
    if decision is None:
        return "ACL_DEFAULT_DENY", None
    return getattr(decision, "reason_code", "ACL_DEFAULT_DENY"), getattr(
        decision, "deciding_rule_id", None
    )


def _build_current_groups(
    ctx: AdjudicationContext,
    signed_ids: Sequence[str],
) -> dict[str, dict[str, Any]]:
    """Group current verified citations by (scope class, clause family) facet."""
    groups: dict[str, dict[str, Any]] = {}
    citations_by_id = {c.rule_id: c for c in ctx.sheet.citations}
    for rule_id in signed_ids:
        meta = ctx.clause_meta.get(rule_id)
        if meta is None:
            continue
        scope_class = classify_scope(meta.bureau, meta.depot, meta.line_code)
        facet_key = _facet_key(scope_class, meta.clause_family_id)
        group = groups.setdefault(
            facet_key,
            {
                "facet_key": facet_key,
                "scope_class": scope_class,
                "family_id": meta.clause_family_id,
                "subsystem": meta.subsystem,
                "rule_ids": [],
                "citation_refs": [],
            },
        )
        if rule_id not in group["rule_ids"]:
            group["rule_ids"].append(rule_id)
        cit = citations_by_id.get(rule_id)
        if cit is not None:
            group["citation_refs"].append(_compact_citation(cit))
    return groups


def _build_withheld(ctx: AdjudicationContext) -> tuple[WithheldClauseRef, ...]:
    withheld: list[WithheldClauseRef] = []
    for rule_id in sorted(ctx.clause_meta.keys()):
        decision = ctx.acl_decisions.get(rule_id)
        if decision is None or getattr(decision, "allowed", True):
            continue
        meta = ctx.clause_meta[rule_id]
        reason_code, deciding = _acl_reason_for(rule_id, ctx.acl_decisions)
        withheld.append(
            WithheldClauseRef(
                rule_id=rule_id,
                scope_class=classify_scope(meta.bureau, meta.depot, meta.line_code),
                clearance_level=meta.clearance_level,
                acl_reason_code=reason_code,
                deciding_rule_id=deciding,
            )
        )
    return tuple(withheld)


def _run_leakage_audit(ctx: AdjudicationContext, withheld: Sequence[WithheldClauseRef]) -> LeakageCheck:
    evidence_fields: list[tuple[str, str]] = []
    for cit in ctx.sheet.citations:
        evidence_fields.append(("troubleshooting_sheet.citations.claim_text", cit.claim_text))
        evidence_fields.append(("troubleshooting_sheet.citations.title", cit.title))
    for step in ctx.sheet.summary_steps:
        evidence_fields.append(("troubleshooting_sheet.summary_steps", step))
    for rule_id, title in ctx.candidate_titles:
        evidence_fields.append((f"ranking.candidates[{rule_id}].title", title))

    withheld_texts = [
        WithheldText(rule_id=w.rule_id, raw_text=ctx.clause_meta[w.rule_id].raw_text)
        for w in withheld
        if w.rule_id in ctx.clause_meta
    ]
    return audit_evidence_strings(evidence_fields, withheld_texts)


def adjudicate(ctx: AdjudicationContext) -> IssuanceVerdict:
    """Produce the issuance verdict for one query execution.

    When a prior verdict exists for the same ``query_id``, each prior conclusion is
    reconciled against the currently signed citations: a conclusion whose basis clauses
    are no longer authorized/grounded is marked ``UNSIGNABLE_BASIS_WITHDRAWN`` and its
    original clause text is never carried into the new verdict.
    """
    signed_ids = tuple(dict.fromkeys(c.rule_id for c in ctx.sheet.citations))
    signed_set = set(signed_ids)
    current_groups = _build_current_groups(ctx, signed_ids)
    withheld = _build_withheld(ctx)
    leakage = _run_leakage_audit(ctx, withheld)

    segments: list[SegmentVerdict] = []
    conclusions: list[ConclusionSigning] = []

    prior_conclusions = (ctx.prior_issuance or {}).get("conclusions", []) if ctx.prior_issuance else []
    prior_segment_by_facet = {
        s.get("facet_key"): s for s in (ctx.prior_issuance or {}).get("segments", [])
    } if ctx.prior_issuance else {}

    reconciled_facets: set[str] = set()

    # Reconcile every conclusion of the same question's previous signing.
    for idx, prior_conc in enumerate(prior_conclusions, start=1):
        facet_key = str(prior_conc.get("facet_key", f"FACET-{idx}"))
        reconciled_facets.add(facet_key)
        basis_ids = tuple(prior_conc.get("basis_rule_ids", ()))
        lost_ids = tuple(bid for bid in basis_ids if bid not in signed_set)
        topic = str(prior_conc.get("topic") or "排障结论")
        group = current_groups.get(facet_key)

        if not lost_ids and group is not None:
            seg = SegmentVerdict(
                segment_id=f"SEG-{len(segments) + 1:02d}",
                facet_key=facet_key,
                label=_scope_label(group["scope_class"], group["subsystem"]),
                scope_class=group["scope_class"],
                sign_status=SignStatus.SIGNED.value,
                basis_rule_ids=tuple(group["rule_ids"]),
                signed_rule_ids=tuple(group["rule_ids"]),
                citation_refs=tuple(group["citation_refs"]),
            )
            conc = ConclusionSigning(
                conclusion_id=str(prior_conc.get("conclusion_id", f"CONC-{idx:02d}")),
                facet_key=facet_key,
                topic=topic,
                sign_status=SignStatus.SIGNED.value,
                basis_rule_ids=basis_ids,
                signed_rule_ids=tuple(group["rule_ids"]),
            )
        else:
            reason_code = None
            for bid in lost_ids:
                reason_code, _ = _acl_reason_for(bid, ctx.acl_decisions)
                if reason_code and reason_code != "ACL_DEFAULT_DENY":
                    break
            if reason_code is None:
                reason_code = "ACL_DEPOT_OR_CLEARANCE_MISMATCH"
            prior_seg = prior_segment_by_facet.get(facet_key, {})
            scope_class = prior_seg.get("scope_class", ScopeClass.SECTION_SPECIFIC.value)
            meta = ctx.clause_meta.get(lost_ids[0]) if lost_ids else None
            subsystem = meta.subsystem if meta is not None else ""
            seg = SegmentVerdict(
                segment_id=f"SEG-{len(segments) + 1:02d}",
                facet_key=facet_key,
                label=_scope_label(scope_class, subsystem) if subsystem else topic,
                scope_class=scope_class,
                sign_status=SignStatus.UNSIGNABLE_BASIS_WITHDRAWN.value,
                basis_rule_ids=basis_ids,
                signed_rule_ids=(),
                lost_basis_rule_ids=lost_ids,
                reason_code=reason_code,
            )
            conc = ConclusionSigning(
                conclusion_id=str(prior_conc.get("conclusion_id", f"CONC-{idx:02d}")),
                facet_key=facet_key,
                topic=topic,
                sign_status=SignStatus.UNSIGNABLE_BASIS_WITHDRAWN.value,
                basis_rule_ids=basis_ids,
                signed_rule_ids=(),
                lost_basis_rule_ids=lost_ids,
                reason_code=reason_code,
            )
        segments.append(seg)
        conclusions.append(conc)

    # Add current evidence facets that had no prior conclusion (first signing or new evidence).
    for facet_key, group in current_groups.items():
        if facet_key in reconciled_facets:
            continue
        seg = SegmentVerdict(
            segment_id=f"SEG-{len(segments) + 1:02d}",
            facet_key=facet_key,
            label=_scope_label(group["scope_class"], group["subsystem"]),
            scope_class=group["scope_class"],
            sign_status=SignStatus.SIGNED.value,
            basis_rule_ids=tuple(group["rule_ids"]),
            signed_rule_ids=tuple(group["rule_ids"]),
            citation_refs=tuple(group["citation_refs"]),
        )
        segments.append(seg)
        conclusions.append(
            ConclusionSigning(
                conclusion_id=f"CONC-{len(conclusions) + 1:02d}",
                facet_key=facet_key,
                topic=seg.label,
                sign_status=SignStatus.SIGNED.value,
                basis_rule_ids=tuple(group["rule_ids"]),
                signed_rule_ids=tuple(group["rule_ids"]),
            )
        )

    signed_conclusions = [c for c in conclusions if c.sign_status == SignStatus.SIGNED.value]
    withdrawn_conclusions = [
        c for c in conclusions if c.sign_status == SignStatus.UNSIGNABLE_BASIS_WITHDRAWN.value
    ]
    if conclusions and not signed_conclusions:
        overall = IssuanceStatus.NO_SIGNABLE_BASIS.value
    elif withdrawn_conclusions and signed_conclusions:
        overall = IssuanceStatus.PARTIALLY_SIGNED.value
    elif signed_conclusions:
        overall = IssuanceStatus.FULLY_SIGNED.value
    else:
        overall = IssuanceStatus.NO_SIGNABLE_BASIS.value

    note = ctx.note
    if not note:
        if overall == IssuanceStatus.FULLY_SIGNED.value:
            note = "当前凭证下全部问答依据均通过溯源核验，整单签发。"
        elif overall == IssuanceStatus.PARTIALLY_SIGNED.value:
            lost = sorted({bid for c in withdrawn_conclusions for bid in c.lost_basis_rule_ids})
            note = (
                "凭证降密已生效：全路通用规程部分仍可单独签发；本段专用依据 "
                f"{lost} 已超出当前凭证授权范围，依赖该条文的原排障结论失去依据，不予签发。"
            )
        else:
            note = "当前凭证下没有可签发的已核验依据，依据单按拒识/空候选流程照常出具。"

    signed_citations = tuple(_compact_citation(c) for c in ctx.sheet.citations)
    return IssuanceVerdict(
        query_id=ctx.query_id,
        session_id=ctx.session_id,
        issuance_id=None,
        seq=None,
        recorded_at_utc=ctx.recorded_at_utc,
        operator_id=ctx.operator_id,
        credential_clearance=ctx.credential_clearance,
        credential_version=ctx.credential_version,
        downgrade_id=ctx.downgrade_id,
        issuance_status=overall,
        sheet_status=ctx.sheet.status,
        query_text=ctx.query_text,
        segments=tuple(segments),
        conclusions=tuple(conclusions),
        signed_rule_ids=signed_ids,
        signed_citations=signed_citations,
        withheld=withheld,
        leakage_check=leakage,
        prior_issuance_id=(ctx.prior_issuance or {}).get("issuance_id") if ctx.prior_issuance else None,
        note=note,
    )
