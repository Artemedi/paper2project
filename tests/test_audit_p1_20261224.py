"""Regression tests for the 6 verified P1 findings from docs/AUDIT-BACKLOG-2026-12-24.md."""
from __future__ import annotations

import http.client
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from paper2project import execution, findings, ingest, model
from paper2project.core import App


def _two_exp_findings_fixture(root: Path):
    app = App(root / "workspace")
    project_md = root / "project.md"
    project_md.write_text("# Project\n\nWe serve requests with an LRU prefix cache.\n", encoding="utf-8")
    paper_md = root / "paper.md"
    paper_md.write_text("# Paper\n\nA fast cache index improves prefix hit rate.\n", encoding="utf-8")

    asset1 = root / "asset1.txt"
    asset1.write_text("Primary observation of cache eviction behavior.\n", encoding="utf-8")
    asset2 = root / "asset2.txt"
    asset2.write_text("Second independent observation of hit ratio.\n", encoding="utf-8")
    asset3 = root / "asset3.txt"
    asset3.write_text("Third independent observation of tail latency.\n", encoding="utf-8")

    source = root / "source"
    source.mkdir()
    (source / "code.py").write_text("# fixture\n", encoding="utf-8")
    inputs = root / "inputs"
    inputs.mkdir()
    (inputs / "trace.csv").write_text("req,hit\n1,1\n", encoding="utf-8")

    (p,) = app.import_projects(project_md)
    p = app.attach_asset(p["id"], asset1, name="asset1.txt")
    p = app.attach_asset(p["id"], asset2, name="asset2.txt")
    p = app.attach_asset(p["id"], asset3, name="asset3.txt")
    assets = app.store.json(p["snapshot"])["assets"]
    r = app.import_research(paper_md)
    job = app.create_job(r["id"], [p["id"]])
    analysis = {
        "summary": "Scoped findings.",
        "assessments": [{
            "project_id": p["id"],
            "finding_schema": 1,
            "rationale": "Prefix cache path applies.",
            "citations": [
                {"document_id": f"project:{p['id']}:project.md", "start": 3, "end": 3,
                 "quote": "We serve requests with an LRU prefix cache."},
                {"document_id": f"research:{r['id']}:paper.md", "start": 3, "end": 3,
                 "quote": "A fast cache index improves prefix hit rate."},
            ],
            "findings": [{
                "id": "f1",
                "target": "prefix cache",
                "claim": "index speeds up lookups",
                "premise": "project uses LRU cache",
                "falsifier": "hit rate does not improve",
                "proposed": "candidate",
                "research_citations": [
                    {"document_id": f"research:{r['id']}:paper.md", "start": 3, "end": 3,
                     "quote": "A fast cache index improves prefix hit rate."},
                ],
                "project_artifacts": [{
                    "name": "asset1.txt",
                    "sha256": assets["asset1.txt"]["sha256"],
                    "start": 1,
                    "end": 1,
                    "quote": "Primary observation of cache eviction behavior.",
                }],
            }],
        }],
    }
    app.submit_analysis(job["id"], analysis, author="analyst-alice")

    def make_plan(tag):
        return {
            "kind": "reproduction",
            "project_id": p["id"],
            "image": "local/fixture",
            "finding_id": "f1",
            "provenance": {
                "oracle": {
                    "name": "asset1.txt",
                    "sha256": assets["asset1.txt"]["sha256"],
                    "start": 1,
                    "end": 1,
                    "quote": "Primary observation of cache eviction behavior.",
                },
                "data": tag,
                "comparison": "baseline vs candidate",
            },
            "source": {"path": str(source), "revision": "a" * 40, "license": "MIT"},
            "input": {"path": str(inputs)},
            "arms": {"baseline": ["base", tag], "candidate": ["cand", tag]},
            "metrics": [{"name": "m", "path": "m", "expected": {"candidate": 1}}],
        }

    exp1 = app.add_experiment(job["id"], make_plan("one"))
    exp2 = app.add_experiment(job["id"], make_plan("two"))
    obs2 = {"name": "asset2.txt", "sha256": assets["asset2.txt"]["sha256"],
            "start": 1, "end": 1, "quote": "Second independent observation of hit ratio."}
    obs3 = {"name": "asset3.txt", "sha256": assets["asset3.txt"]["sha256"],
            "start": 1, "end": 1, "quote": "Third independent observation of tail latency."}
    return app, p, job, exp1, exp2, obs2, obs3


class AuditP1Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_d01_api_key_rejects_control_chars_without_leak(self):
        secret = "sk-FAKE-SECRET-123"
        for bad in (f"{secret}\nX-Evil: 1", f"{secret}\r\nX-Evil: 1", f"{secret}\x7f"):
            with patch.dict(os.environ, {"P2P_TEST_KEY": bad}):
                ep = model.Endpoint("https://example.com/v1", "test-model", key_env="P2P_TEST_KEY")
                with self.assertRaises(ValueError) as ctx:
                    ep.complete([{"role": "user", "content": "hi"}])
                self.assertEqual(str(ctx.exception), "Invalid API key format")
                self.assertNotIn(secret, str(ctx.exception))
        # POSIX os.environ rejects NUL bytes directly; cover NUL via environ.get
        with patch.object(model.os.environ, "get", return_value=f"{secret}\x00"):
            ep = model.Endpoint("https://example.com/v1", "test-model", key_env="P2P_TEST_KEY")
            with self.assertRaises(ValueError) as ctx:
                ep.complete([{"role": "user", "content": "hi"}])
            self.assertEqual(str(ctx.exception), "Invalid API key format")
            self.assertNotIn(secret, str(ctx.exception))

    def test_a01_check_address_blocks_multicast_nat64_6to4_and_192_88_99(self):
        for bad_ip in (
            "224.0.0.1",
            "239.255.255.255",
            "ff02::1",
            "64:ff9b:1::127.0.0.1",
            "2002:a9fe:a9fe::",
            "192.88.99.1",
        ):
            with self.subTest(ip=bad_ip):
                with self.assertRaisesRegex(ValueError, "Private research network"):
                    ingest.check_address(bad_ip, "arxiv.org")

    def test_a02_read_http_limited_rejects_truncated_content_length(self):
        class TruncatedResponse:
            def __init__(self):
                self.length = 95
                self._sent = False

            def read1(self, n):
                if not self._sent:
                    self._sent = True
                    return b"hello"
                return b""

        with self.assertRaises(http.client.IncompleteRead) as ctx:
            ingest.read_http_limited(TruncatedResponse(), 1024, 9999999999.0)
        self.assertEqual(ctx.exception.partial, b"hello")
        self.assertEqual(ctx.exception.expected, 95)

        class CompleteResponse:
            def __init__(self):
                self.length = 0
                self._sent = False

            def read1(self, n):
                if not self._sent:
                    self._sent = True
                    return b"hello"
                return b""

        self.assertEqual(ingest.read_http_limited(CompleteResponse(), 1024, 9999999999.0), b"hello")

    def test_b03_process_tree_survives_vanished_task_and_checks_permission_error(self):
        orig_listdir = os.listdir
        orig_open = open

        def fake_listdir(p):
            if p == "/proc/42/task":
                return ["42", "43"]
            if p == "/proc/99/task":
                return []
            return orig_listdir(p)

        def fake_open(p, *args, **kwargs):
            if p == "/proc/42/task/42/children":
                raise FileNotFoundError(p)
            if p == "/proc/42/task/43/children":
                return io.StringIO("99\n")
            return orig_open(p, *args, **kwargs)

        with patch("os.listdir", side_effect=fake_listdir), \
             patch("builtins.open", side_effect=fake_open):
            tree = execution.process_tree(42)
        self.assertIn(99, tree)

        def perm_listdir(p):
            if p == "/proc/55/task":
                raise PermissionError(p)
            return orig_listdir(p)

        with patch("os.listdir", side_effect=perm_listdir), \
             patch.object(execution, "process_exited", return_value=True):
            self.assertEqual(execution.process_tree(55), [55])

        with patch("os.listdir", side_effect=perm_listdir), \
             patch.object(execution, "process_exited", return_value=False):
            with self.assertRaises(PermissionError):
                execution.process_tree(55)

    def test_c01_no_cross_review_stitching_and_prior_support_preserved(self):
        app, p, job, exp1, exp2, obs2, obs3 = _two_exp_findings_fixture(self.root)
        pkt = app.review_packet(job["id"], p["id"], blind=True)
        ev = pkt["finding_evidence"]["f1"]

        # 1. bob: premise unknown, exp1 relevant + obs2
        r1 = app.review_finding(job["id"], p["id"], {
            "finding_id": "f1", "evidence": ev, "reviewer": "bob",
            "premise": "unknown", "test_link": "relevant",
            "experiment_id": exp1["id"], "second_observation": obs2,
            "independence_basis": "separate log file", "notes": "n1",
        })
        self.assertEqual(r1["status"], "PENDING_SEMANTIC_REVIEW")

        # 2. carol: premise supported, link unknown + obs3 (must NOT stitch onto exp1!)
        r2 = app.review_finding(job["id"], p["id"], {
            "finding_id": "f1", "evidence": ev, "reviewer": "carol",
            "premise": "supported", "test_link": "unknown",
            "second_observation": obs3,
            "independence_basis": "separate benchmark", "notes": "n2",
        })
        self.assertEqual(r2["status"], "REVIEWED_PREMISE_SUPPORTED")

        # 3. dave: premise supported, exp1 relevant, NO second_observation (must NOT stitch!)
        r3 = app.review_finding(job["id"], p["id"], {
            "finding_id": "f1", "evidence": ev, "reviewer": "dave",
            "premise": "supported", "test_link": "relevant",
            "experiment_id": exp1["id"], "second_observation": None, "notes": "n3",
        })
        self.assertEqual(r3["status"], "PENDING_SEMANTIC_REVIEW")

        # 4. Now bob confirms exp1 completely with obs2; then eve adds exp2 without obs2 -> exp1 stays supported!
        r4 = app.review_finding(job["id"], p["id"], {
            "finding_id": "f1", "evidence": ev, "reviewer": "bob",
            "premise": "supported", "test_link": "relevant",
            "experiment_id": exp1["id"], "second_observation": obs2,
            "independence_basis": "separate log file", "notes": "n4",
        })
        self.assertEqual(r4["status"], "REVIEWED_APPLICABILITY_SUPPORTED")

        r5 = app.review_finding(job["id"], p["id"], {
            "finding_id": "f1", "evidence": ev, "reviewer": "eve",
            "premise": "unknown", "test_link": "relevant",
            "experiment_id": exp2["id"], "second_observation": None, "notes": "n5",
        })
        self.assertEqual(r5["status"], "REVIEWED_APPLICABILITY_SUPPORTED")
        stored = app.store.json(r5["review_hash"])
        row = {"project_artifacts": [1]}
        self.assertEqual(findings.supported_tests(row, stored), {exp1["id"]})
        dest = self.root / "findings.zip"
        app.export(job["id"], dest)
        with zipfile.ZipFile(dest) as archive:
            exported = json.loads(archive.read("finding-reviews.json"))[r5["review_hash"]]
        self.assertEqual(exported["test_reviews"][exp1["id"]]["premise"], "supported")
        self.assertEqual(exported["test_reviews"][exp2["id"]]["premise"], "unknown")
        self.assertEqual(findings.supported_tests(row, exported), {exp1["id"]})
        self.assertNotIn("reviewer", exported["test_reviews"][exp1["id"]])

    def test_review_packet_shows_only_current_finding_reviews(self):
        app, p, job, exp, *_ = _two_exp_findings_fixture(self.root)
        jid, pid = job["id"], p["id"]
        token = app.review_packet(jid, blind=True)["finding_evidence"]["f1"]
        review = {"finding_id": "f1", "evidence": token, "reviewer": "bob", "notes": "Trace reviewed",
                  "premise": "unknown", "test_link": "unknown"}
        saved = app.review_finding(jid, pid, review)
        self.assertEqual(app.review_packet(jid)["finding_reviews"]["f1"]["evidence"], token)
        app.add_experiment(jid, app.store.json(exp["plan"]))
        self.assertEqual(app.review_packet(jid)["finding_reviews"], {})
        self.assertIsNone(app.report(jid)["json"]["projects"][0]["findings"][0]["review_hash"])
        self.assertEqual(app.store.get("job", jid)["finding_reviews"][pid]["f1"], saved["review_hash"])
        current = app.review_packet(jid, blind=True)["finding_evidence"]["f1"]
        app.review_finding(jid, pid, dict(review, evidence=current))
        self.assertEqual(app.review_packet(jid)["finding_reviews"]["f1"]["evidence"], current)

    def test_another_test_cannot_clear_a_current_contradiction(self):
        app, p, job, a, b, obs_a, obs_b = _two_exp_findings_fixture(self.root)
        token = app.review_packet(job["id"], p["id"], blind=True)["finding_evidence"]["f1"]
        common = {"finding_id": "f1", "evidence": token, "reviewer": "bob", "notes": "Trace reviewed",
                  "independence_basis": "Separate trace", "test_link": "relevant"}
        first = dict(common, experiment_id=a["id"], premise="supported", second_observation=obs_a)
        other = dict(common, experiment_id=b["id"], premise="contradicted", second_observation=obs_b)
        app.review_finding(job["id"], p["id"], first)
        app.review_finding(job["id"], p["id"], other)
        neutral_b = dict(common, experiment_id=b["id"], premise="unknown")
        for later in (dict(common, premise="unknown", test_link="unknown"), first, neutral_b, first):
            change = app.review_finding(job["id"], p["id"], later)
            self.assertEqual(change["status"], "REVIEWED_PREMISE_CONTRADICTED")
            stored = app.store.json(change["review_hash"])
            self.assertEqual(findings.supported_tests({"project_artifacts": [1]}, stored), set())
        dest = self.root / "unresolved.zip"
        app.export(job["id"], dest)
        with zipfile.ZipFile(dest) as archive:
            reviews = json.loads(archive.read("finding-reviews.json"))
        conflict = reviews[change["review_hash"]]["test_reviews"][b["id"]]["unresolved_contradiction"]
        self.assertEqual(reviews[conflict]["test_reviews"][b["id"]]["premise"], "contradicted")
        self.assertNotIn("Trace reviewed", json.dumps(reviews))
        resolved = app.review_finding(job["id"], p["id"], dict(other, premise="supported"))
        self.assertEqual(resolved["status"], "REVIEWED_APPLICABILITY_SUPPORTED")

    def test_legacy_link_needs_its_own_premise_review(self):
        app, p, job, exp, other, obs, _ = _two_exp_findings_fixture(self.root)
        token = app.review_packet(job["id"], p["id"], blind=True)["finding_evidence"]["f1"]
        review = {"finding_id": "f1", "evidence": token, "reviewer": "bob", "notes": "Trace reviewed",
                  "premise": "unknown", "test_link": "relevant", "experiment_id": exp["id"],
                  "second_observation": obs, "independence_basis": "Separate trace"}
        first = app.review_finding(job["id"], p["id"], review)
        legacy = app.store.json(first["review_hash"])
        del legacy["test_reviews"][exp["id"]]["premise"]
        saved = app.store.get("job", job["id"])
        saved["finding_reviews"][p["id"]]["f1"] = app.store.put_json(legacy)
        app.store.save("job", job["id"], saved)
        result = app.review_finding(job["id"], p["id"], {
            "finding_id": "f1", "evidence": token, "reviewer": "carol", "notes": "Premise only",
            "premise": "supported", "test_link": "unknown",
        })
        self.assertEqual(result["status"], "PENDING_SEMANTIC_REVIEW")
        self.assertIn(exp["id"], app.store.json(result["review_hash"])["test_reviews"])
        # Older records kept the last test id and its judgment together only at the top level.
        legacy["premise"] = "contradicted"
        saved["finding_reviews"][p["id"]]["f1"] = app.store.put_json(legacy)
        app.store.save("job", job["id"], saved)
        another = app.review_finding(job["id"], p["id"], dict(review, experiment_id=other["id"], premise="supported"))
        self.assertEqual(another["status"], "REVIEWED_PREMISE_CONTRADICTED")
        current = app.review_finding(job["id"], p["id"], dict(review, premise="supported"))
        self.assertEqual(current["status"], "REVIEWED_APPLICABILITY_SUPPORTED")

    def test_c02_no_premature_test_link_rejected_on_partial_reviews(self):
        app, p, job, exp1, exp2, obs2, obs3 = _two_exp_findings_fixture(self.root)
        pkt = app.review_packet(job["id"], p["id"], blind=True)
        ev = pkt["finding_evidence"]["f1"]

        # exp1 irrelevant + obs2, exp2 relevant + None -> must NOT reject whole finding!
        app.review_finding(job["id"], p["id"], {
            "finding_id": "f1", "evidence": ev, "reviewer": "bob",
            "premise": "unknown", "test_link": "irrelevant",
            "experiment_id": exp1["id"], "second_observation": obs2,
            "independence_basis": "separate log file", "notes": "irrelevant 1",
        })
        r2 = app.review_finding(job["id"], p["id"], {
            "finding_id": "f1", "evidence": ev, "reviewer": "carol",
            "premise": "unknown", "test_link": "relevant",
            "experiment_id": exp2["id"], "second_observation": None, "notes": "pending 2",
        })
        self.assertEqual(r2["status"], "PENDING_SEMANTIC_REVIEW")

        # Only when ALL expected experiments are irrelevant with second_observation -> rejected
        r3 = app.review_finding(job["id"], p["id"], {
            "finding_id": "f1", "evidence": ev, "reviewer": "dave",
            "premise": "unknown", "test_link": "irrelevant",
            "experiment_id": exp2["id"], "second_observation": obs3,
            "independence_basis": "separate benchmark", "notes": "irrelevant 2",
        })
        self.assertEqual(r3["status"], "REVIEWED_TEST_LINK_REJECTED")
