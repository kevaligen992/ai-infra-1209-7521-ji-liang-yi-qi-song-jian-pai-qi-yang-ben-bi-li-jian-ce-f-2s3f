"""HTTP endpoint tests for batch uplift, whole-batch breaker, fencing, and release adjudication."""

from __future__ import annotations

import json
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from lab_calib_ab.pipeline import CalibrationPipeline
from lab_calib_ab.server import start_background_server


def _http_call(url: str, method: str = "GET", payload: dict[str, object] | None = None) -> tuple[int, dict[str, object]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class TestNewEndpoints(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="newapi_")
        tmp = Path(self._tmp.name)
        self.pipe = CalibrationPipeline(db_path=tmp / "api.sqlite3", export_dir=tmp / "exports")
        self.httpd, self.thread = start_background_server("127.0.0.1", 0, pipeline=self.pipe)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)
        self._tmp.cleanup()

    def test_batch_uplift_partition_invariance_over_http(self) -> None:
        rec = lambda i: {"order_id": f"O-{i}", "on_time": 1, "retest_failed": 0, "predicted_prob": 0.9, "turnaround_hours": 18.0}
        ctrl = lambda i: {"order_id": f"C-{i}", "on_time": 0, "retest_failed": 0, "predicted_prob": 0.5, "turnaround_hours": 25.0}
        t = [rec(i) for i in range(30)]
        c = [ctrl(i) for i in range(30)]
        flat_code, flat = _http_call(f"{self.base}/api/v1/uplift/batch", "POST",
                                     {"cohort_name": "HTTP_BATCH", "treatment_chunks": t, "control_chunks": c})
        self.assertEqual(flat_code, 200)

        # Same data, arbitrarily chunked.
        chunks_code, chunked = _http_call(f"{self.base}/api/v1/uplift/batch", "POST",
                                          {"cohort_name": "HTTP_BATCH",
                                           "treatment_chunks": [t[i:i + 7] for i in range(0, len(t), 7)],
                                           "control_chunks": [c[i:i + 4] for i in range(0, len(c), 4)]})
        self.assertEqual(chunks_code, 200)
        for key in ("status_code", "decision", "on_time_uplift", "welch_z_score", "treatment_count"):
            self.assertEqual(flat[key], chunked[key])

    def test_breaker_batch_trips_on_whole_batch_rate(self) -> None:
        code, res = _http_call(f"{self.base}/api/v1/breaker/batch", "POST",
                               {"failed": 1200, "total": 10000, "exp_code": "EXP_THERM_PRIORITY_V2",
                                "candidate_arm": "ranker_iso_therm_v2", "logits": [3.4, 0.2, -1.1]})
        self.assertEqual(code, 200)
        self.assertTrue(res["tripped"])
        self.assertEqual(res["active_arm"], "control_baseline")
        self.assertAlmostEqual(res["observed_retest_rate"], 0.12)

    def test_stale_conclusion_and_ticket_revalidation(self) -> None:
        code, cur = _http_call(f"{self.base}/api/v1/registry/state", "POST", {})
        # state route is GET; fetch via GET instead
        code, cur = _http_call(f"{self.base}/api/v1/registry/state")
        self.assertEqual(code, 200)
        gen = cur["meta_version"]

        code, stale = _http_call(f"{self.base}/api/v1/ticket/revalidate", "POST",
                                 {"ticket_id": "T-1", "order_id": "ORD-1", "exp_code": "EXP_THERM_PRIORITY_V2",
                                  "generation": gen, "config_hash": cur["config_hash"], "assigned_arm": "ranker_iso_therm_v2"})
        self.assertEqual(code, 200)
        self.assertTrue(stale["still_valid"])

        code, stale_concl = _http_call(f"{self.base}/api/v1/registry/conclusion", "POST",
                                       {"batch_id": "OLD", "exp_code": "EXP_THERM_PRIORITY_V2",
                                        "generation": gen - 1, "config_hash": "old", "decision": "PROMOTE"})
        self.assertEqual(code, 200)
        self.assertFalse(stale_concl["accepted"])

    def test_release_adjudicate_endpoint_partial_withdrawal(self) -> None:
        code, res = _http_call(f"{self.base}/api/v1/release/adjudicate", "POST", {
            "credentials": [
                {"credential_id": "CRED-A", "lab_id": "A", "control_ref": "C", "status": "WITHDRAWN"},
                {"credential_id": "CRED-B", "lab_id": "B", "control_ref": "C", "status": "ACTIVE"},
            ],
            "releases": [
                {"release_id": "R1", "order_id": "O1", "lab_id": "A", "control_ref": "C",
                 "granted_arm": "ranker_v2", "credential_ids": ["CRED-A"]},
                {"release_id": "R2", "order_id": "O2", "lab_id": "B", "control_ref": "C",
                 "granted_arm": "ranker_v2", "credential_ids": ["CRED-A", "CRED-B"]},
            ],
            "withdrawn_ids": ["CRED-A"],
        })
        self.assertEqual(code, 200)
        by_id = {a["release_id"]: a for a in res["adjudications"]}
        self.assertFalse(by_id["R1"]["valid"])
        self.assertEqual(by_id["R1"]["effective_arm"], "control_baseline")
        self.assertTrue(by_id["R2"]["valid"])
        self.assertEqual(res["ledger_reconciliation"]["orphaned_release_ids"], ["R1"])

    def test_bad_batch_breaker_body_returns_400(self) -> None:
        code, err = _http_call(f"{self.base}/api/v1/breaker/batch", "POST", {"failed": 5, "total": 3})
        self.assertEqual(code, 400)
        self.assertIn("error", err)


if __name__ == "__main__":
    unittest.main()
