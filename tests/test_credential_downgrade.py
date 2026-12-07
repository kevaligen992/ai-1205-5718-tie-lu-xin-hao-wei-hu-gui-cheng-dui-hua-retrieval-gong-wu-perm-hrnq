"""Tests for personal credential downgrade, idempotent timeout-retry, and same-query issuance read-back."""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import contextlib
from pathlib import Path

from railway_signal_rag.cli import main as cli_main
from railway_signal_rag.credential_downgrade import (
    CredentialDowngradeRequest,
    CredentialDowngradeService,
)
from railway_signal_rag.interlock_turn_parser import TurnUtterance
from railway_signal_rag.pipeline import SignalRagEngine
from railway_signal_rag.server import create_server

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CASE_PATH = PROJECT_ROOT / "sample_data" / "credential_downgrade_case.json"


def load_case() -> dict:
    return json.loads(CASE_PATH.read_text(encoding="utf-8"))


def case_turns(case: dict) -> list[TurnUtterance]:
    return [
        TurnUtterance(
            turn_index=int(t["turn_index"]),
            speaker=str(t.get("speaker", case["credential_id"])),
            text=str(t["text"]),
        )
        for t in case["turns"]
    ]


class TestCredentialDowngradeIdempotency(unittest.TestCase):
    """The same downgrade key delivered via timeout-retry must take effect exactly once."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dg-unit-")
        self.tmp = self._tmp.name
        self.engine = SignalRagEngine(project_root=PROJECT_ROOT, state_dir=self.tmp)
        self.svc: CredentialDowngradeService = self.engine.credential_downgrade

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_same_downgrade_id_retry_replays_and_applies_once(self) -> None:
        req = CredentialDowngradeRequest(
            credential_id="OP-BJN-DG-07",
            new_clearance="PUBLIC",
            downgrade_id="DGD-UNIT-001",
            reason="unit test downgrade",
        )
        first = self.svc.apply_downgrade(req)
        self.assertTrue(first.applied)
        self.assertFalse(first.replayed)
        self.assertEqual(first.reason_code, "OK_DOWNGRADE_APPLIED")
        self.assertEqual(first.from_clearance, "DEPOT_INTERNAL")
        self.assertEqual(first.to_clearance, "PUBLIC")
        self.assertEqual(first.credential_version_before, 1)
        self.assertEqual(first.credential_version_after, 2)
        self.assertIsNotNone(first.event_id)

        # Timeout-driven retry with the identical idempotency key.
        retry = self.svc.apply_downgrade(req)
        self.assertFalse(retry.applied)
        self.assertTrue(retry.replayed)
        self.assertEqual(retry.reason_code, "OK_DOWNGRADE_IDEMPOTENT_REPLAY")
        self.assertEqual(retry.event_id, first.event_id)
        self.assertEqual(retry.credential_version_after, 2)
        self.assertEqual(retry.retry_count, 1)

        # Exactly one credential event and one committed request for this key.
        self.assertEqual(self.svc.event_count_for_key("DGD-UNIT-001"), 1)
        state = self.svc.get_state("OP-BJN-DG-07")
        assert state is not None
        self.assertEqual(state.clearance, "PUBLIC")
        self.assertEqual(state.credential_version, 2)

        # A third retry keeps accumulating retry accounting without new effects.
        third = self.svc.apply_downgrade(req)
        self.assertTrue(third.replayed)
        self.assertEqual(third.retry_count, 2)
        self.assertEqual(self.svc.event_count_for_key("DGD-UNIT-001"), 1)

    def test_timeout_retry_delivery_report_applies_once_for_another_credential(self) -> None:
        req = CredentialDowngradeRequest(
            credential_id="OP-BJN-101",
            new_clearance="DEPOT_INTERNAL",
            downgrade_id="DGD-UNIT-002",
            reason="timeout then retry",
        )
        report = self.svc.deliver_with_timeout_retry(req, simulate_first_timeout=True)
        self.assertTrue(report.applied_once)
        self.assertEqual(report.replay_count, 1)
        self.assertEqual(len(report.attempts), 2)
        self.assertEqual(report.attempts[0].transport_result, "TIMEOUT_AFTER_SERVER_COMMIT")
        self.assertEqual(report.attempts[1].transport_result, "IDEMPOTENT_RETRY")
        self.assertTrue(report.attempts[0].outcome.applied)
        self.assertTrue(report.attempts[1].outcome.replayed)
        self.assertEqual(self.svc.event_count_for_key("DGD-UNIT-002"), 1)
        state = self.svc.get_state("OP-BJN-101")
        assert state is not None
        self.assertEqual(state.clearance, "DEPOT_INTERNAL")
        self.assertEqual(state.credential_version, 2)

    def test_downgrade_rejects_same_or_higher_clearance_and_unknown_credential(self) -> None:
        # OP-BJN-DG-07 starts at DEPOT_INTERNAL; targeting the same level is not a downgrade.
        same = self.svc.apply_downgrade(
            CredentialDowngradeRequest("OP-BJN-DG-07", "DEPOT_INTERNAL", "DGD-UNIT-BAD-1")
        )
        self.assertEqual(same.reason_code, "ERR_DOWNGRADE_TARGET_NOT_LOWER")
        self.assertFalse(same.applied)
        self.assertEqual(self.svc.get_state("OP-BJN-DG-07").credential_version, 1)  # type: ignore[union-attr]

        higher = self.svc.apply_downgrade(
            CredentialDowngradeRequest("OP-BJN-DG-07", "INTERLOCK_CORE", "DGD-UNIT-BAD-2")
        )
        self.assertEqual(higher.reason_code, "ERR_DOWNGRADE_TARGET_NOT_LOWER")

        bad_level = self.svc.apply_downgrade(
            CredentialDowngradeRequest("OP-BJN-DG-07", "TOP_SECRET", "DGD-UNIT-BAD-3")
        )
        self.assertEqual(bad_level.reason_code, "ERR_INVALID_CLEARANCE")

        unknown = self.svc.apply_downgrade(
            CredentialDowngradeRequest("OP-NOPE-999", "PUBLIC", "DGD-UNIT-BAD-4")
        )
        self.assertEqual(unknown.reason_code, "ERR_UNKNOWN_CREDENTIAL")


class TestSameQueryIssuanceBeforeAfter(unittest.TestCase):
    """End-to-end scenario: mixed general+section question read back before/after downgrade."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dg-e2e-")
        self.tmp = self._tmp.name
        self.engine = SignalRagEngine(project_root=PROJECT_ROOT, state_dir=self.tmp)
        self.case = load_case()
        self.turns = case_turns(self.case)
        self.qid = self.case["query_id"]
        self.sid = self.case["session_id"]
        self.cred = self.case["credential_id"]
        self.ts = self.case["as_of_utc"]
        self.section_ids = self.case["scope_expectations"]["section_specific_rule_ids"]
        self.general_ids = self.case["scope_expectations"]["general_universal_rule_ids"]
        self.canaries = self.case["forbidden_canaries_after_downgrade"]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _scan(self, payload: dict) -> list[bool]:
        blob = json.dumps(payload, ensure_ascii=False)
        return [canary in blob for canary in self.canaries]

    def test_before_after_readback_judges_signable_content_and_never_leaks(self) -> None:
        # ---- Before downgrade: the same question is fully signed ----
        before = self.engine.query_troubleshooting(
            self.sid, self.turns, self.cred, as_of_utc=self.ts, query_id=self.qid
        )
        self.assertEqual(before["troubleshooting_sheet"]["status"], "VERIFIED")
        self.assertEqual(before["credential_state"]["clearance"], "DEPOT_INTERNAL")
        self.assertEqual(before["credential_state"]["credential_version"], 1)
        before_cited = before["troubleshooting_sheet"]["cited_rule_ids"]
        for rid in [*self.general_ids, *self.section_ids]:
            self.assertIn(rid, before_cited)
        before_iss = before["issuance"]
        self.assertEqual(before_iss["issuance_status"], "FULLY_SIGNED")
        self.assertTrue(before_iss["leakage_check"]["passed"])
        # The pre-downgrade signed sheet legitimately grounds the section clause text.
        self.assertTrue(any(canary in json.dumps(before, ensure_ascii=False) for canary in self.canaries))

        # ---- Downgrade with timeout + same-key retry: exactly one effect ----
        dg = self.case["downgrade"]
        request = CredentialDowngradeRequest(
            credential_id=self.cred,
            new_clearance=dg["new_clearance"],
            downgrade_id=dg["downgrade_id"],
            reason=dg["reason"],
            actor_id=dg["actor_id"],
        )
        delivery = self.engine.deliver_credential_downgrade_with_timeout_retry(request)
        self.assertTrue(delivery["applied_once"])
        self.assertEqual(delivery["credential_event_count"], 1)

        # A later plain retry of the same key is still a replay.
        retry = self.engine.apply_credential_downgrade(request)
        self.assertTrue(retry["outcome"]["replayed"])
        self.assertEqual(
            self.engine.credential_downgrade.event_count_for_key(dg["downgrade_id"]), 1
        )

        # ---- After downgrade: the SAME question is re-run and read back ----
        after = self.engine.query_troubleshooting(
            self.sid, self.turns, self.cred, as_of_utc=self.ts, query_id=self.qid
        )
        self.assertEqual(after["credential_state"]["clearance"], "PUBLIC")
        self.assertEqual(after["credential_state"]["credential_version"], 2)
        self.assertEqual(after["credential_state"]["last_downgrade_id"], dg["downgrade_id"])

        # The basis sheet is still issued (general rules answer part of the question).
        self.assertEqual(after["troubleshooting_sheet"]["status"], "VERIFIED")
        after_cited = after["troubleshooting_sheet"]["cited_rule_ids"]
        for rid in self.general_ids:
            self.assertIn(rid, after_cited)
        for rid in self.section_ids:
            self.assertNotIn(rid, after_cited)

        after_iss = after["issuance"]
        self.assertEqual(after_iss["issuance_status"], "PARTIALLY_SIGNED")
        facet_by_key = {s["facet_key"]: s for s in after_iss["segments"]}
        general_seg = next(s for s in after_iss["segments"] if s["scope_class"] == "GENERAL_UNIVERSAL")
        self.assertEqual(general_seg["sign_status"], "SIGNED")
        self.assertEqual(tuple(general_seg["signed_rule_ids"]), tuple(self.general_ids))
        section_seg = next(s for s in after_iss["segments"] if s["scope_class"] == "SECTION_SPECIFIC" and s["lost_basis_rule_ids"])
        self.assertEqual(section_seg["sign_status"], "UNSIGNABLE_BASIS_WITHDRAWN")
        self.assertEqual(tuple(section_seg["lost_basis_rule_ids"]), tuple(self.section_ids))
        # The verdict carries metadata-only withholding refs, never clause body text.
        withheld_ids = {w["rule_id"] for w in after_iss["withheld"]}
        self.assertIn(self.section_ids[0], withheld_ids)
        self.assertTrue(after_iss["leakage_check"]["passed"])
        self.assertEqual(after_iss["leakage_check"]["violations"], [])

        # Whole-response canary scan: no verbatim section provision text in sheet/results/verdict.
        self.assertFalse(any(self._scan(after)))
        # And the serialized issuance document itself contains no canary text.
        self.assertFalse(
            any(canary in json.dumps(after_iss, ensure_ascii=False) for canary in self.canaries)
        )

        # ---- Read back the same question's signing history ----
        # Only the two query runs (before/after) create issuances; downgrade retries do not.
        history = self.engine.read_issuance_history(self.qid)
        self.assertEqual(len(history), 2)
        self.assertEqual([h["seq"] for h in history], [1, 2])
        self.assertEqual(history[0]["issuance_status"], "FULLY_SIGNED")
        self.assertEqual(history[0]["credential_clearance"], "DEPOT_INTERNAL")
        self.assertEqual(history[1]["issuance_status"], "PARTIALLY_SIGNED")
        self.assertEqual(history[1]["credential_clearance"], "PUBLIC")
        seq1 = self.engine.read_issuance(self.qid, seq=1)
        seq2 = self.engine.read_issuance(self.qid, seq=2)
        self.assertIsNotNone(seq1)
        self.assertIsNotNone(seq2)
        self.assertEqual(seq1["issuance_id"], history[0]["issuance_id"])
        self.assertEqual(seq2["issuance_id"], history[1]["issuance_id"])
        self.assertIsNone(self.engine.read_issuance(self.qid, seq=99))

    def test_drill_report_all_checks_pass(self) -> None:
        report = self.engine.run_credential_downgrade_drill()
        failed = [name for name, ok in report["checks"].items() if not ok]
        self.assertEqual(failed, [], msg=f"Failed drill checks: {failed}")
        self.assertTrue(report["all_checks_passed"])
        self.assertTrue(Path(report["report_path"]).is_file())
        self.assertEqual(report["readback_same_query"]["issuance_count"], 2)
        self.assertTrue(report["mid_query"]["leakage_passed"])
        self.assertTrue(report["mid_query"]["applied_once"])


class TestMidQueryDowngradeBarrier(unittest.TestCase):
    """A downgrade committed while the query is in flight must govern authorization."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dg-mid-")
        self.tmp = self._tmp.name
        self.engine = SignalRagEngine(project_root=PROJECT_ROOT, state_dir=self.tmp)
        self.case = load_case()
        self.turns = case_turns(self.case)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_hook_applies_downgrade_at_authorization_barrier(self) -> None:
        req = CredentialDowngradeRequest(
            credential_id=self.case["credential_id"],
            new_clearance="PUBLIC",
            downgrade_id="DGD-MID-HOOK-001",
            reason="mid-query barrier",
        )

        def barrier() -> None:
            self.engine.apply_credential_downgrade(req)

        result = self.engine.query_troubleshooting(
            "DLG-MID-HOOK",
            self.turns,
            self.case["credential_id"],
            as_of_utc=self.case["as_of_utc"],
            query_id="Q-MID-HOOK",
            authorization_hook=barrier,
        )
        self.assertEqual(result["credential_state"]["clearance"], "PUBLIC")
        self.assertEqual(result["credential_state"]["credential_version"], 2)
        cited = result["troubleshooting_sheet"]["cited_rule_ids"]
        self.assertIn("TG-ZPW2000A-OVERLAP-R4", cited)
        self.assertNotIn("TG-ZPW2000A-2024-R2", cited)
        self.assertTrue(result["issuance"]["leakage_check"]["passed"])
        blob = json.dumps(result, ensure_ascii=False)
        for canary in self.case["forbidden_canaries_after_downgrade"]:
            self.assertNotIn(canary, blob)

    def test_concurrent_external_downgrade_lands_before_acl_decision(self) -> None:
        req = CredentialDowngradeRequest(
            credential_id=self.case["credential_id"],
            new_clearance="PUBLIC",
            downgrade_id="DGD-MID-THREAD-001",
            reason="concurrent credential authority delivery",
        )
        entered = threading.Event()
        release = threading.Event()

        def barrier() -> None:
            entered.set()
            self.assertTrue(release.wait(timeout=10))

        holder: dict = {}

        def worker() -> None:
            holder["result"] = self.engine.query_troubleshooting(
                "DLG-MID-THREAD",
                self.turns,
                self.case["credential_id"],
                as_of_utc=self.case["as_of_utc"],
                query_id="Q-MID-THREAD",
                authorization_hook=barrier,
            )

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        try:
            self.assertTrue(entered.wait(timeout=10))
            # The credential authority commits the downgrade while the query is paused.
            outcome = self.engine.apply_credential_downgrade(req)
            self.assertTrue(outcome["outcome"]["applied"])
            release.set()
            thread.join(timeout=15)
            self.assertFalse(thread.is_alive())
        finally:
            release.set()
            thread.join(timeout=5)

        result = holder["result"]
        self.assertEqual(result["credential_state"]["clearance"], "PUBLIC")
        self.assertEqual(result["credential_state"]["credential_version"], 2)
        cited = result["troubleshooting_sheet"]["cited_rule_ids"]
        self.assertNotIn("TG-ZPW2000A-2024-R2", cited)
        self.assertIn("TG-ZPW2000A-OVERLAP-R4", cited)
        self.assertTrue(result["issuance"]["leakage_check"]["passed"])


class TestDowngradeHttpAndCli(unittest.TestCase):
    """HTTP/CLI surface for idempotent downgrade and issuance read-back."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dg-http-")
        self.tmp = self._tmp.name
        self.server = create_server(host="127.0.0.1", port=0, project_root=PROJECT_ROOT, state_dir=self.tmp)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"
        self.case = load_case()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()

    def _post(self, path: str, payload: dict) -> tuple[int, dict]:
        req = urllib.request.Request(
            f"{self.base}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:  # type: ignore[attr-defined]
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def _get(self, path: str) -> tuple[int, dict]:
        try:
            with urllib.request.urlopen(f"{self.base}{path}", timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:  # type: ignore[attr-defined]
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_http_downgrade_retry_idempotent_and_issuance_readback(self) -> None:
        qid = "Q-HTTP-DG-001"
        turns = [{"turn_index": 1, "text": self.case["turns"][0]["text"]}]
        status, before = self._post(
            "/api/v1/signal/query",
            {"session_id": "DLG-HTTP-DG", "credential_id": self.case["credential_id"],
             "as_of_utc": self.case["as_of_utc"], "query_id": qid, "turns": turns},
        )
        self.assertEqual(status, 200)
        self.assertEqual(before["issuance"]["issuance_status"], "FULLY_SIGNED")
        self.assertIn("TG-ZPW2000A-2024-R2", before["troubleshooting_sheet"]["cited_rule_ids"])

        # Timeout-retry delivery over HTTP (same key twice server-side).
        status, delivery = self._post(
            "/api/v1/signal/credentials/downgrade",
            {"credential_id": self.case["credential_id"], "new_clearance": "PUBLIC",
             "downgrade_id": "DGD-HTTP-001", "timeout_retry": True},
        )
        self.assertEqual(status, 200)
        self.assertTrue(delivery["applied_once"])

        # Independent HTTP retry with the same key is a replay.
        status, retry = self._post(
            "/api/v1/signal/credentials/downgrade",
            {"credential_id": self.case["credential_id"], "new_clearance": "PUBLIC",
             "idempotency_key": "DGD-HTTP-001"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(retry["outcome"]["replayed"])

        status, after = self._post(
            "/api/v1/signal/query",
            {"session_id": "DLG-HTTP-DG", "credential_id": self.case["credential_id"],
             "as_of_utc": self.case["as_of_utc"], "query_id": qid, "turns": turns},
        )
        self.assertEqual(status, 200)
        self.assertEqual(after["issuance"]["issuance_status"], "PARTIALLY_SIGNED")
        self.assertNotIn("TG-ZPW2000A-2024-R2", after["troubleshooting_sheet"]["cited_rule_ids"])
        blob = json.dumps(after, ensure_ascii=False)
        for canary in self.case["forbidden_canaries_after_downgrade"]:
            self.assertNotIn(canary, blob)

        status, history = self._get(f"/api/v1/signal/issuance?query_id={qid}")
        self.assertEqual(status, 200)
        self.assertEqual(history["issuance_count"], 2)
        self.assertEqual([i["seq"] for i in history["issuances"]], [1, 2])

        status, seq1 = self._get(f"/api/v1/signal/issuance?query_id={qid}&seq=1")
        self.assertEqual(status, 200)
        self.assertEqual(seq1["issuance"]["issuance_status"], "FULLY_SIGNED")
        status, seq2 = self._get(f"/api/v1/signal/issuance?query_id={qid}&seq=2")
        self.assertEqual(status, 200)
        self.assertEqual(seq2["issuance"]["issuance_status"], "PARTIALLY_SIGNED")

        status, missing = self._get("/api/v1/signal/issuance")
        self.assertEqual(status, 400)
        self.assertEqual(missing["error"], "ERR_QUERY_ID_REQUIRED")
        status, notfound = self._get(f"/api/v1/signal/issuance?query_id={qid}&seq=99")
        self.assertEqual(status, 404)
        self.assertEqual(notfound["error"], "ERR_ISSUANCE_NOT_FOUND")

        status, routes = self._get("/routes")
        self.assertEqual(status, 200)
        paths = {r["path"] for r in routes["routes"]}
        self.assertIn("/api/v1/signal/credentials/downgrade", paths)
        self.assertIn("/api/v1/signal/issuance", paths)

    def test_http_downgrade_rejects_non_lower_clearance(self) -> None:
        status, payload = self._post(
            "/api/v1/signal/credentials/downgrade",
            {"credential_id": "OP-BJN-DG-07", "new_clearance": "INTERLOCK_CORE",
             "downgrade_id": "DGD-HTTP-BAD-001"},
        )
        self.assertEqual(status, 409)
        self.assertEqual(payload["outcome"]["reason_code"], "ERR_DOWNGRADE_TARGET_NOT_LOWER")


class TestCliDowngradeDrill(unittest.TestCase):
    def test_cli_downgrade_drill_json_exits_zero_and_passes(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["--json", "downgrade-drill"])
        self.assertEqual(rc, 0)
        report = json.loads(buf.getvalue())
        self.assertTrue(report["all_checks_passed"])
        self.assertEqual(report["mode"], "credential_downgrade_drill")


if __name__ == "__main__":
    unittest.main()
