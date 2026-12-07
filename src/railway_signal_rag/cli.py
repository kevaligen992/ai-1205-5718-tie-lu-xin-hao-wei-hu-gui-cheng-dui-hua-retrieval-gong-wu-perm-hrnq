"""Structured CLI entrypoint for railway_signal_rag."""

from __future__ import annotations

import argparse
import sys
import tempfile
from typing import Sequence

from .credential_downgrade import CredentialDowngradeRequest
from .interlock_turn_parser import TurnUtterance
from .pipeline import SignalRagEngine, serialize_json
from .rail_rule_versioner import RuleMutationRequest


def build_parser() -> argparse.ArgumentParser:
    """Build argument parser with subcommands for demo, degraded, query, revoke, audit, downgrade, and serve."""
    parser = argparse.ArgumentParser(
        prog="railway-signal-rag",
        description="Railway signal maintenance regulation conversational RAG CLI",
    )
    parser.add_argument("--project-root", default=None, help="Optional project root directory")
    parser.add_argument("--state-dir", default=None, help="Optional writable SQLite WAL state directory")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run normal multi-turn railway signal troubleshooting demo")
    sub.add_parser("degraded", help="Run degraded suite (OOD, stale WAL version, abolition propagation)")

    q_cmd = sub.add_parser("query", help="Run a single troubleshooting query")
    q_cmd.add_argument("--session-id", default="CLI-SESSION-1")
    q_cmd.add_argument("--credential-id", default="OP-BJN-101")
    q_cmd.add_argument("--query-id", default=None, help="Stable question identity for issuance read-back")
    q_cmd.add_argument("--as-of", default="2026-06-15T09:30:00Z")
    q_cmd.add_argument("--turn", action="append", required=True, help="Turn text (repeatable)")

    r_cmd = sub.add_parser("revoke", help="Abolish a regulation rule with optimistic version check")
    r_cmd.add_argument("--rule-id", required=True)
    r_cmd.add_argument("--expected-version", type=int, required=True)
    r_cmd.add_argument("--effective-to", default=None)
    r_cmd.add_argument("--reason", default="CLI rule revocation")

    d_cmd = sub.add_parser(
        "downgrade",
        help="Apply an idempotent personal credential clearance downgrade (same --downgrade-id retries once)",
    )
    d_cmd.add_argument("--credential-id", required=True)
    d_cmd.add_argument("--new-clearance", required=True, choices=["PUBLIC", "DEPOT_INTERNAL", "HIGH_SPEED_RESTRICTED", "INTERLOCK_CORE"])
    d_cmd.add_argument("--downgrade-id", required=True, help="Idempotency key; reuse the same key for timeout retries")
    d_cmd.add_argument("--reason", default="CLI personal credential downgrade")
    d_cmd.add_argument("--actor-id", default="CREDENTIAL_AUTHORITY")
    d_cmd.add_argument("--timeout-retry", action="store_true", help="Simulate timeout then same-key retry delivery")

    sub.add_parser(
        "downgrade-drill",
        help="Run the mixed general+section sample and read back the same query's issuance before/after downgrade",
    )

    sub.add_parser("audit", help="Reconcile journal vouchers against current abolished rules and export manifest")

    s_cmd = sub.add_parser("serve", help="Launch stdlib HTTP JSON API server")
    s_cmd.add_argument("--host", default="0.0.0.0")
    s_cmd.add_argument("--port", type=int, default=8000)
    return parser


def _format_drill_human(report: dict) -> str:
    """Render the before/after downgrade read-back drill as a concise Chinese report."""
    lines: list[str] = []
    scen = report["scenario"]
    lines.append(f"== 凭证降密签发回读演练 · {report.get('case_id', '')} ==")
    lines.append(
        f"同一问 query_id={scen['query_id']} session={scen['session_id']} "
        f"credential={scen['credential_id']}"
    )
    start = scen.get("start_credential") or {}
    end = scen.get("end_credential") or {}
    lines.append(
        f"凭证密级：降密前 {start.get('clearance')} v{start.get('credential_version')} "
        f"→ 降密后 {end.get('clearance')} v{end.get('credential_version')} "
        f"(downgrade_id={scen['downgrade']['downgrade_id']})"
    )

    before = report["before"]
    lines.append(
        f"[降密前 签发] sheet={before['sheet_status']} "
        f"status={report['readback_same_query']['sequences'][0]['issuance_status']} "
        f"cited={before['cited_rule_ids']}"
    )
    delivery = report["downgrade_delivery"]
    for attempt in delivery["attempts"]:
        out = attempt["result"]["outcome"]
        lines.append(
            f"  投递第{attempt['attempt']}次 {attempt['transport_result']}: "
            f"applied={out['applied']} replayed={out['replayed']} "
            f"code={out['reason_code']} version={out['credential_version_after']} "
            f"event={out['event_id']}"
        )
    lines.append(
        f"  同一笔降密生效次数={delivery['credential_event_count']} "
        f"applied_once={delivery['applied_once']}"
    )

    after = report["after"]
    seq2 = report["readback_same_query"]["sequences"][-1]
    lines.append(
        f"[降密后 回读] sheet={after['sheet_status']} "
        f"status={seq2['issuance_status']} cited={after['cited_rule_ids']}"
    )
    for seg in report["readback_same_query"]["after_issuance"]["segments"]:
        extra = f" lost={seg['lost_basis_rule_ids']} reason={seg['reason_code']}" if seg["lost_basis_rule_ids"] else ""
        lines.append(f"  - {seg['scope_class']} {seg['label']} => {seg['sign_status']}{extra}")
    leak = report["readback_same_query"]["after_issuance"]["leakage_check"]
    lines.append(f"  越权条文泄漏守卫 passed={leak['passed']} violations={len(leak['violations'])}")
    lines.append(
        "  越权可引文扫描: "
        + ", ".join(f"{c['canary'][:14]}={'命中' if c['present'] else '未透出'}" for c in after["canary_hits"])
    )

    mid = report.get("mid_query", {})
    lines.append(
        f"[查询中途降密] 屏障点={mid.get('downgrade_applied_at')} "
        f"cred={mid.get('credential_state', {}).get('clearance')} v"
        f"{mid.get('credential_state', {}).get('credential_version')} "
        f"status={mid.get('issuance_status')} cited={mid.get('cited_rule_ids')} "
        f"leak_passed={mid.get('leakage_passed')}"
    )

    lines.append("检查项：")
    for name, ok in report["checks"].items():
        lines.append(f"  [{'PASS' if ok else 'FAIL'}] {name}")
    lines.append(f"总体结果：{'ALL CHECKS PASSED' if report['all_checks_passed'] else 'CHECKS FAILED'}")
    lines.append(f"JSON 报告已落盘：{report.get('report_path')}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """Execute CLI subcommand and return process exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "serve":
        from .server import run_server

        run_server(host=args.host, port=args.port, project_root=args.project_root, state_dir=args.state_dir)
        return 0

    # The before/after drill must start from the seeded credential state every run.
    if args.command == "downgrade-drill" and not args.state_dir:
        args.state_dir = tempfile.mkdtemp(prefix="railway_downgrade_drill_")

    engine = SignalRagEngine(project_root=args.project_root, state_dir=args.state_dir)

    if args.command == "demo":
        result = engine.run_demo_suite()
        if args.json:
            print(serialize_json(result))
        else:
            for item in result["dialogue_results"]:
                print(
                    f"[{item['session_id']}] status={item['troubleshooting_sheet']['status']} "
                    f"pruned_acl={item['acl_pruning']['pruned_count']} "
                    f"abolished_filtered={item['ttl_filtering']['abolished_filtered_count']} "
                    f"cited={item['troubleshooting_sheet']['cited_rule_ids']}"
                )
            print(f"Reconciliation consistent={result['reconciliation']['consistent']}")
        return 0

    if args.command == "degraded":
        result = engine.run_degraded_suite()
        if args.json:
            print(serialize_json(result))
        else:
            print(
                f"OOD abstained={result['ood_rejection']['ranking']['ood_abstained']} "
                f"reason={result['ood_rejection']['ranking']['rejection_reason']}"
            )
            print(
                f"Revocation accepted={result['revocation_propagation']['accepted']} "
                f"stale_rejected={not result['stale_version_rejected']['accepted']} "
                f"stale_code={result['stale_version_rejected']['reason_code']}"
            )
        return 0

    if args.command == "query":
        turns = [
            TurnUtterance(turn_index=idx, speaker=args.credential_id, text=text)
            for idx, text in enumerate(args.turn, start=1)
        ]
        result = engine.query_troubleshooting(
            session_id=args.session_id,
            turns=turns,
            credential=args.credential_id,
            as_of_utc=args.as_of,
            query_id=args.query_id,
        )
        print(serialize_json(result))
        return 0

    if args.command == "downgrade":
        request = CredentialDowngradeRequest(
            credential_id=args.credential_id,
            new_clearance=args.new_clearance,
            downgrade_id=args.downgrade_id,
            reason=args.reason,
            actor_id=args.actor_id,
        )
        if args.timeout_retry:
            payload = engine.deliver_credential_downgrade_with_timeout_retry(request)
            print(serialize_json(payload))
            return 0 if payload["applied_once"] else 2
        payload = engine.apply_credential_downgrade(request)
        print(serialize_json(payload))
        code = payload["outcome"]["reason_code"]
        return 0 if code in {"OK_DOWNGRADE_APPLIED", "OK_DOWNGRADE_IDEMPOTENT_REPLAY"} else 2

    if args.command == "downgrade-drill":
        report = engine.run_credential_downgrade_drill()
        if args.json:
            print(serialize_json(report))
        else:
            print(_format_drill_human(report))
        return 0 if report["all_checks_passed"] else 2

    if args.command == "revoke":
        result = engine.mutate_and_propagate(
            RuleMutationRequest(
                target_kind="TECH_RULE",
                rule_id=args.rule_id,
                expected_version=args.expected_version,
                new_status="ABOLISHED",
                new_effective_to=args.effective_to,
                reason=args.reason,
            )
        )
        print(serialize_json(result))
        return 0 if result["accepted"] else 2

    if args.command == "audit":
        rules, _, snapshot = engine.versioner.get_snapshot()
        abolished_ids = {r.rule_id for r in rules if r.status in {"ABOLISHED", "REVOKED", "SUPERSEDED"}}
        rec = engine.journal.reconcile(abolished_ids, snapshot.revision_epoch_hash)
        manifest = engine.journal.export_json_manifest()
        payload = {
            "consistent": rec.consistent,
            "total_vouchers": rec.total_vouchers,
            "total_invalidations": rec.total_invalidations,
            "violations": list(rec.violations),
            "export_path": manifest.export_path,
            "manifest_sha256": manifest.manifest_sha256,
        }
        print(serialize_json(payload))
        return 0 if rec.consistent else 2

    return 1


if __name__ == "__main__":
    sys.exit(main())
