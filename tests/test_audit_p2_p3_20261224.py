"""Regression tests for the 5 remaining P2/P3 findings from docs/AUDIT-BACKLOG-2026-12-24.md."""
from __future__ import annotations

import socket
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from paper2project import execution, findings, ingest, model
from paper2project.core import App
from paper2project.store import WorkspaceBusy


def _base_plan():
    return {
        "kind": "reproduction",
        "project_id": "p1",
        "image": "local/fixture",
        "provenance": {"oracle": "asset", "data": "trace", "comparison": "base vs cand"},
        "source": {"path": "/tmp/src", "revision": "a" * 40, "license": "MIT"},
        "input": {"path": "/tmp/in"},
        "arms": {"baseline": ["base"], "candidate": ["cand"]},
        "metrics": [{"name": "m", "path": "m", "expected": {"candidate": 1}}],
    }


class AuditP2P3Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_d10_analyze_does_not_retry_on_workspace_busy(self):
        app = Mock()
        app.context.return_value = {
            "job": {"stale": [], "projects": [{"id": "p1"}]},
            "truncated": False,
            "omitted_chunks": 0,
            "research_source": {"coverage": "FULL", "limitations": []},
            "documents": [],
            "chunks": [],
        }
        app.submit_analysis.side_effect = WorkspaceBusy("workspace is busy")
        endpoint = Mock(host="example.com", model="m")
        endpoint.complete.return_value = '{"summary":"s","assessments":[]}'

        with self.assertRaises(WorkspaceBusy):
            model.analyze(app, "job-1", endpoint)
        self.assertEqual(endpoint.complete.call_count, 1)

    def test_a09_deadline_propagated_to_redirect_and_connect(self):
        expired = time.monotonic() - 1.0
        redirect = ingest.Redirect(deadline=expired)
        with patch.object(ingest, "public_url"):
            with self.assertRaisesRegex(TimeoutError, "total time limit"):
                redirect.redirect_request(None, None, 302, "Found", {}, "https://example.org/next")

        conn = ingest.PinnedHTTPSConnection("example.org", 443, timeout=30, deadline=expired)
        fake_infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        with patch.object(ingest.socket, "getaddrinfo", return_value=fake_infos), \
             patch.object(ingest, "check_address"), \
             patch.object(ingest.socket, "create_connection") as mock_connect:
            with self.assertRaisesRegex(TimeoutError, "total time limit"):
                conn.connect()
            mock_connect.assert_not_called()

        # Live deadline clamps socket timeout below 30s
        short_deadline = time.monotonic() + 2.0
        conn2 = ingest.PinnedHTTPSConnection("example.org", 443, timeout=30, deadline=short_deadline)
        captured_timeouts = []

        def fake_create(addr, timeout, source_address):
            captured_timeouts.append(timeout)
            raise OSError("connect refused")

        with patch.object(ingest.socket, "getaddrinfo", return_value=fake_infos), \
             patch.object(ingest, "check_address"), \
             patch.object(ingest.socket, "create_connection", side_effect=fake_create):
            with self.assertRaises(OSError):
                conn2.connect()
        self.assertEqual(len(captured_timeouts), 1)
        self.assertLessEqual(captured_timeouts[0], 2.1)
        self.assertGreater(captured_timeouts[0], 0)

    def test_b07_validate_plan_requires_integer_podman_limits(self):
        for field, value in (("timeout", 10.5), ("memory_mb", 256.5), ("pids", 16.5), ("timeout", 120.0)):
            plan = _base_plan()
            plan["limits"] = {"timeout": 120, "memory_mb": 512, "cpus": 1.5, "pids": 64}
            plan["limits"][field] = value
            with self.subTest(field=field, value=value):
                with self.assertRaisesRegex(ValueError, "limits out of range"):
                    execution.validate_plan(plan, {"p1"})

        ok = _base_plan()
        ok["limits"] = {"timeout": 120, "memory_mb": 512, "cpus": 1.5, "pids": 64}
        self.assertEqual(execution.validate_plan(ok, {"p1"})["limits"]["cpus"], 1.5)

    def test_c10_quote_matches_rejects_boundary_newlines_and_excess_padding(self):
        lines = ["alpha line", "beta line"]
        self.assertFalse(findings.quote_matches(lines, 1, 2, "\nbeta line"))
        self.assertFalse(findings.quote_matches(lines, 1, 2, "alpha line\n"))
        padded_lines = [" " * 2500 + "abcdefghi"]
        self.assertFalse(findings.quote_matches(padded_lines, 1, 1, padded_lines[0]))
        self.assertTrue(findings.quote_matches(lines, 1, 2, "alpha line\nbeta line"))

    def test_b06_exact_fraction_survives_float_overflow(self):
        abs_guard = {"unit": "absolute", "direction": "higher_is_better", "min_gain": 1}
        res = execution.paired_guard(abs_guard, -1e308, 1e308)
        self.assertTrue(res["passed"])
        self.assertIsNone(res["change"])
        self.assertIn("change_exact", res)

        speedup_guard = {"unit": "speedup_ratio", "direction": "lower_is_better", "min_ratio": 2}
        res2 = execution.paired_guard(speedup_guard, 1e308, 1e-308)
        self.assertTrue(res2["passed"])
        self.assertIsNone(res2["ratio"])
        self.assertIn("ratio_exact", res2)

        plan = {
            "kind": "project_benefit",
            "metrics": [{"name": "gain", "path": "gain", "expected": {"baseline": -1e308, "candidate": 1e308}}],
            "benefit": {"metric": "gain", "direction": "increase", "min_delta": 1, "guards": []},
        }
        arms = {
            "baseline": {"result": {"gain": -1e308}, "exit_code": 0, "error": None, "timed_out": False},
            "candidate": {"result": {"gain": 1e308}, "exit_code": 0, "error": None, "timed_out": False},
        }
        _, reproduced, benefit = execution.score(plan, arms)
        self.assertTrue(reproduced)
        self.assertTrue(benefit["met"])
        self.assertIsNone(benefit["delta"])
        self.assertIsNotNone(benefit["delta_exact"])
