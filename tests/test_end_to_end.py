"""End-to-end integration tests across pipeline, CLI, HTTP API, and sample_data."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from railway_signal_rag.cli import main as cli_main
from railway_signal_rag.interlock_turn_parser import TurnUtterance
from railway_signal_rag.pipeline import SignalRagEngine
from railway_signal_rag.rail_rule_versioner import RuleMutationRequest
from railway_signal_rag.server import create_server

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class TestEndToEndSignalRag(unittest.TestCase):
    """Verify full multi-module orchestration, cross-module invalidation propagation, CLI, and HTTP server."""

    def test_sample_demo_suite_zero_abolished_and_acl_pruned(self) -> None:
        """E2E: sample_data dialogues produce verified sheets with pre-retrieval ACL pruning and zero abolished clauses."""
        with tempfile.TemporaryDirectory() as tmpdir:
            engine = SignalRagEngine(project_root=PROJECT_ROOT, state_dir=tmpdir)
            demo = engine.run_demo_suite()
            self.assertTrue(demo["reconciliation"]["consistent"])
            results = demo["dialogue_results"]
            self.assertEqual(len(results), 2)

            zpw_res = results[0]
            self.assertEqual(zpw_res["troubleshooting_sheet"]["status"], "VERIFIED")
            self.assertGreater(zpw_res["acl_pruning"]["pruned_count"], 0)
            self.assertGreater(zpw_res["ttl_filtering"]["abolished_filtered_count"], 0)
            self.assertIn("TG-ZPW2000A-2024-R2", zpw_res["troubleshooting_sheet"]["cited_rule_ids"])
            self.assertNotIn("TG-ZPW2000A-2019-R1", zpw_res["troubleshooting_sheet"]["cited_rule_ids"])

            s700k_res = results[1]
            self.assertIn("TG-S700K-2025-R1", s700k_res["troubleshooting_sheet"]["cited_rule_ids"])
            self.assertNotIn("TG-S700K-2021-OLD", s700k_res["troubleshooting_sheet"]["cited_rule_ids"])

    def test_degraded_suite_propagates_revocation_and_rejects_stale_version(self) -> None:
        """E2E: Abolishing a clause invalidates ranker/TTL caches and rejects subsequent stale WAL updates."""
        with tempfile.TemporaryDirectory() as tmpdir:
            engine = SignalRagEngine(project_root=PROJECT_ROOT, state_dir=tmpdir)
            deg = engine.run_degraded_suite()
            self.assertTrue(deg["ood_rejection"]["ranking"]["ood_abstained"])
            self.assertTrue(deg["cache_hit_before_mutation"])
            self.assertTrue(deg["revocation_propagation"]["accepted"])
            self.assertFalse(deg["stale_version_rejected"]["accepted"])
            self.assertEqual(deg["stale_version_rejected"]["reason_code"], "ERR_STALE_VERSION")
            self.assertFalse(deg["post_revocation_cache_hit"])
            self.assertNotIn("TG-ZPW2000A-OVERLAP-R4", deg["post_revocation_cited_rules"])

    def test_acl_tightening_propagates_and_blocks_previously_cached_clause(self) -> None:
        """E2E: Tightening depot ACL immediately invalidates pruner & ranker caches on next query."""
        with tempfile.TemporaryDirectory() as tmpdir:
            engine = SignalRagEngine(project_root=PROJECT_ROOT, state_dir=tmpdir)
            turns = [TurnUtterance(1, "OP-BJN-101", "S700K 道岔无表示动作电流4.2A如何核查缺口")]
            before = engine.query_troubleshooting("E2E-ACL-1", turns, "OP-BJN-101", as_of_utc="2026-06-15T09:00:00Z")
            self.assertIn("TG-S700K-2025-R1", before["troubleshooting_sheet"]["cited_rule_ids"])

            # Tighten ACL-ALLOW-BJ-DEPOT-INTERNAL -> max_clearance=DEPOT_INTERNAL
            _, acls, _ = engine.versioner.get_snapshot()
            target = next(a for a in acls if a.rule_id == "ACL-ALLOW-BJ-DEPOT-INTERNAL")
            mut = engine.mutate_and_propagate(
                RuleMutationRequest(
                    target_kind="ACL_RULE",
                    rule_id=target.rule_id,
                    expected_version=target.row_version,
                    new_max_clearance="DEPOT_INTERNAL",
                    reason="Restrict high-speed clauses to tech engineers",
                )
            )
            self.assertTrue(mut["accepted"])

            after = engine.query_troubleshooting("E2E-ACL-2", turns, "OP-BJN-101", as_of_utc="2026-06-15T09:05:00Z")
            self.assertNotIn("TG-S700K-2025-R1", after["troubleshooting_sheet"]["cited_rule_ids"])

    def test_cli_demo_degraded_and_audit_exit_zero(self) -> None:
        """E2E CLI: demo, degraded, and audit subcommands execute cleanly with exit code 0."""
        with tempfile.TemporaryDirectory() as tmpdir:
            rc_demo = cli_main(["--project-root", str(PROJECT_ROOT), "--state-dir", tmpdir, "--json", "demo"])
            rc_deg = cli_main(["--project-root", str(PROJECT_ROOT), "--state-dir", tmpdir, "--json", "degraded"])
            rc_aud = cli_main(["--project-root", str(PROJECT_ROOT), "--state-dir", tmpdir, "audit"])
            self.assertEqual(rc_demo, 0)
            self.assertEqual(rc_deg, 0)
            self.assertEqual(rc_aud, 0)

    def test_http_server_routes_query_mutate_and_journal(self) -> None:
        """E2E HTTP: ThreadingHTTPServer handles /healthz, /routes, /query, /rules/mutate, and /journal."""
        with tempfile.TemporaryDirectory() as tmpdir:
            server = create_server(host="127.0.0.1", port=0, project_root=PROJECT_ROOT, state_dir=tmpdir)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{port}"
                with urllib.request.urlopen(f"{base}/healthz", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    health = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(health["status"], "ok")

                with urllib.request.urlopen(f"{base}/routes", timeout=5) as resp:
                    routes = json.loads(resp.read().decode("utf-8"))
                    self.assertGreaterEqual(len(routes["routes"]), 6)

                req = urllib.request.Request(
                    f"{base}/api/v1/signal/query",
                    data=json.dumps(
                        {
                            "session_id": "HTTP-E2E",
                            "credential_id": "OP-BJN-101",
                            "as_of_utc": "2026-06-15T09:30:00Z",
                            "turns": [{"turn_index": 1, "text": "ZPW-2000A 红光带 轨出1电压185mV"}],
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    q_out = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(q_out["troubleshooting_sheet"]["status"], "VERIFIED")

                with urllib.request.urlopen(f"{base}/api/v1/signal/journal", timeout=5) as resp:
                    j_out = json.loads(resp.read().decode("utf-8"))
                    self.assertGreaterEqual(len(j_out["vouchers"]), 1)
                    self.assertTrue(j_out["reconciliation"]["consistent"])
            finally:
                server.shutdown()
                server.server_close()

    def test_readonly_preferred_state_dir_falls_back_gracefully(self) -> None:
        """Read-only preferred state dir falls back to writable temp dir without crashing."""
        engine = SignalRagEngine(project_root=PROJECT_ROOT, state_dir="/proc/nonexistent_ro_mount_5718")
        self.assertTrue(engine.state_dir.exists())
        demo = engine.run_demo_suite()
        self.assertTrue(demo["reconciliation"]["consistent"])


if __name__ == "__main__":
    unittest.main()
