"""End-to-end regression checks using temporary workspaces and offline transports."""
import http.client
import io
import json
import os
import sqlite3
import tempfile
import unittest
import urllib.response
import zipfile
from email.message import Message
from pathlib import Path
from unittest.mock import Mock, patch

from paper2project import cli, execution, ingest, model, store
from paper2project.core import App


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.app = App(self.root / "workspace")

    def job(self):
        project, paper = self.root / "project.md", self.root / "paper.md"
        project.write_text("Project needs a cache.\n", encoding="utf-8")
        paper.write_text("A cache reduces latency.\n", encoding="utf-8")
        self.app.import_projects(project)
        self.app.import_research(paper)
        self.analysis = {"summary": "Cache analysis", "assessments": [{
            "project_id": "project", "relevance": "candidate", "rationale": "Test this cache",
            "citations": [
                {"document_id": "project:project:project.md", "start": 1, "end": 1,
                 "quote": "Project needs a cache."},
                {"document_id": "research:paper:paper.md", "start": 1, "end": 1,
                 "quote": "A cache reduces latency."},
            ]}]}
        return self.app.create_job("paper", ["project"])["id"]

    def request_revision(self, job):
        self.app.submit_analysis(job, self.analysis, "Alice")
        packet = self.app.review_packet(job)
        self.app.review_analysis(job, "revise", "Need more data.", "Bob", packet["analysis"],
                                 evidence=packet["evidence"])

    def plan(self):
        source, inputs = self.root / "source", self.root / "inputs"
        source.mkdir()
        inputs.mkdir()
        (source / "run.py").write_text("# fixture\n", encoding="utf-8")
        for name in ("speed", "cost"):
            (inputs / name).write_bytes(b"fixture")
        return {"kind": "project_benefit", "project_id": "project", "image": "local/test",
                "source": {"path": str(source), "revision": "a" * 40, "license": "MIT"},
                "input": {"path": str(inputs)}, "arms": {"baseline": ["before"], "candidate": ["after"]},
                "metrics": [{"name": "speed", "path": "rate", "expected": {"baseline": 10, "candidate": 20}},
                            {"name": "cost", "path": "price", "expected": {"baseline": 2, "candidate": 1}}],
                "benefit": {"metric": "speed", "direction": "increase", "min_delta": 10,
                            "guards": [{"metric": "cost", "op": "le", "value": 2}]}}

    @staticmethod
    def arm(app, plan, image, experiment, run_dir, arm):
        result = {m["path"]: m["expected"][arm] for m in plan["metrics"] if arm in m["expected"]}
        return {"result": result, "result_sha256": app.store.put_json(result),
                "exit_code": 0, "error": None, "timed_out": False}

    def test_misdirected_analysis_is_rejected_against_frozen_sources(self):
        first = self.job()
        old = self.app.submit_analysis(first, self.analysis)["analysis"]
        paper = self.root / "paper.md"
        paper.write_text("A new study of disk usage.\n")
        self.app.import_research(paper)
        second = self.app.create_job("paper", ["project"])["id"]
        self.analysis["assessments"][0]["citations"][1]["quote"] = "new study of disk usage"
        self.app.submit_analysis(second, self.analysis)
        self.assertEqual(self.app.status(first)["state"], "STALE")
        current = self.app.store.get("job", second)
        self.app.store.save("job", second, dict(current, analysis=old))
        target = self.root / "report.zip"
        for read in (self.app.status, self.app.report, self.app.review_packet,
                     lambda job: self.app.export(job, target), self.app.record_decisions,
                     lambda job: self.app.add_experiment(job, self.plan())):
            with self.assertRaises(ValueError):
                read(second)
        self.assertFalse(target.exists())
        self.assertFalse(self.app.store.list("experiment"))
        self.assertEqual(self.app.decisions(second), [])
        self.app.store.save("job", second, current)
        self.assertEqual(self.app.status(second)["state"], "ANALYZED")

    def test_identical_analysis_does_not_remove_revision_request(self):
        job = self.job()
        self.request_revision(job)
        saved = self.app.store.get("job", job)
        for author in ("Alice", None, " alice "):
            self.app.submit_analysis(job, self.analysis, author)
            self.assertEqual(self.app.store.get("job", job), saved)
            self.assertEqual(self.app.report(job)["json"]["projects"][0]["decision"],
                             "ANALYSIS_REVIEW_REQUIRED")
        self.app.submit_analysis(job, dict(self.analysis, summary="Revised"), "Alice")
        self.assertFalse(self.app.status(job)["reviews"])

    def test_corrupt_attachment_prevents_writes(self):
        self.job()
        asset = self.root / "attachment"
        asset.write_bytes(b"evidence")
        self.app.attach_asset("project", asset)
        job = self.app.create_job("paper", ["project"])["id"]
        self.request_revision(job)
        original = self.app.store.list("job")
        (self.app.store.root / "objects" / store.digest(asset.read_bytes())).write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "integrity"):
            self.app.create_job("paper", ["project"])
        with self.assertRaisesRegex(ValueError, "integrity"):
            self.app.submit_analysis(job, dict(self.analysis, summary="Revised"), "Alice")
        self.assertEqual(self.app.store.list("job"), original)

    def test_corrupted_ancestor_prevents_appending_and_export(self):
        job = self.job()
        first, = self.app.record_decisions(job)
        self.app.submit_analysis(job, self.analysis, "Alice")
        second, = self.app.record_decisions(job)
        self.assertEqual(second["previous"], first["object"])
        self.assertEqual(self.app.record_decisions(job), [second])
        self.app.submit_analysis(job, dict(self.analysis, summary="Revised"), "Alice")
        (self.app.store.root / "objects" / first["object"]).write_bytes(b"changed")
        dest = self.root / "bundle.zip"
        with self.assertRaisesRegex(ValueError, "integrity"):
            self.app.export(job, dest)
        self.assertFalse(dest.exists())
        self.assertEqual(len(self.app.store.list("decision")), 2)

    def test_duplicate_decision_index_does_not_hide_a_broken_chain(self):
        job = self.job()
        first, = self.app.record_decisions(job)
        self.app.submit_analysis(job, self.analysis)
        second, = self.app.record_decisions(job)
        row = self.app.store.get("decision", "d-" + first["object"][:40])
        self.app.store.save("decision", "d-" + second["object"][:40], row)
        with self.assertRaises(ValueError):
            self.app.record_decisions(job)
        with self.assertRaises(ValueError):
            self.app.decisions(job)

    def test_export_omits_citation_text_without_changing_decision_labels(self):
        self.job()
        for name in ("project", "ANALYSIS_ONLY"):
            self.app.attach_asset("project", self.root / "paper.md", name=name)
        job = self.app.create_job("paper", ["project"])["id"]
        self.app.submit_analysis(job, self.analysis)
        citations = self.analysis["assessments"][0]["citations"]
        local = self.app.report(job)["markdown"]
        for include in (False, True):
            dest = self.root / f"{include}.zip"
            self.app.export(job, dest, include)
            with zipfile.ZipFile(dest) as archive:
                markdown = archive.read("report.md").decode()
                report = json.loads(archive.read("report.json"))
                portable = report["analysis"]["assessments"][0]["citations"]
                self.assertIn("## project\n", markdown)
                self.assertIn("Decision: **ANALYSIS_ONLY**", markdown)
                self.assertEqual(len(portable), 2)
                for source, displayed in zip(citations, portable):
                    quote = source["quote"]
                    self.assertIn(quote, local)
                    self.assertEqual(quote in markdown, include)
                    self.assertEqual(quote in json.dumps(report), include)
                    alias = "artifact:document:" + store.digest(source["document_id"].encode())[:16]
                    self.assertEqual(displayed["document_id"], alias)
                    self.assertIn(alias, markdown)
                    if not include:
                        self.assertEqual(displayed["quote_sha256"], store.digest(quote.encode()))
                        self.assertNotIn("quote", displayed)

    def test_unusable_export_destination_does_not_record_decisions(self):
        job = self.job()
        parent = self.root / "file"
        parent.write_bytes(b"untouched")
        with self.assertRaises(OSError):
            self.app.export(job, parent / "report.zip")
        self.assertEqual(self.app.decisions(job), [])
        with patch.object(tempfile, "NamedTemporaryFile", side_effect=PermissionError("read-only")), \
                self.assertRaises(PermissionError):
            self.app.export(job, self.root / "report.zip")
        self.assertEqual(self.app.decisions(job), [])
        self.assertEqual(parent.read_bytes(), b"untouched")

    def test_empty_source_metadata_and_empty_files_are_not_code(self):
        job = self.job()
        self.app.submit_analysis(job, self.analysis)
        plan = self.plan()
        root = Path(plan["source"]["path"])
        (root / "run.py").write_bytes(b"")
        (root / ".git").mkdir()
        (root / ".git" / "HEAD").write_text(plan["source"]["revision"] + "\n")
        with self.assertRaisesRegex(ValueError, "non-empty"):
            self.app.add_experiment(job, plan)
        self.assertFalse(self.app.store.list("experiment"))
        (root / "run.py").write_bytes(b"# fixture\n")
        self.assertTrue(self.app.add_experiment(job, plan)["head_matches"])

    def test_failed_registration_cleans_only_uncommitted_snapshots(self):
        job = self.job()
        self.app.submit_analysis(job, self.analysis)
        plan = self.plan()
        snapshots = self.app.store.root / "snapshots"
        with patch.object(self.app.store, "save", side_effect=OSError("write failed")), \
                self.assertRaisesRegex(OSError, "write failed"):
            self.app.add_experiment(job, plan)
        self.assertEqual(list(snapshots.iterdir()), [])
        with self.assertRaises(ValueError):
            self.app.add_experiment(job, dict(plan, notes=float("nan")))
        self.assertEqual(list(snapshots.iterdir()), [])
        save = self.app.store.save

        def interrupted_after_commit(*args):
            save(*args)
            raise KeyboardInterrupt

        with patch.object(self.app.store, "save", side_effect=interrupted_after_commit), \
                self.assertRaises(KeyboardInterrupt):
            self.app.add_experiment(job, plan)
        saved, = self.app.store.list("experiment")
        self.assertEqual(list(snapshots.iterdir()), [snapshots / saved["id"]])
        for role in ("source", "input"):
            self.assertEqual(execution.tree_hash(Path(saved[role + "_path"])), saved[role + "_tree"])

    def test_registration_cleanup_ignores_damaged_unrelated_rows(self):
        job = self.job()
        self.app.submit_analysis(job, self.analysis)
        plan = self.plan()
        previous = self.app.add_experiment(job, plan)
        self.app.store.save("experiment", previous["id"], dict(previous, id="damaged"))
        with self.app.store.db() as db:
            db.execute("""CREATE TRIGGER reject_experiment BEFORE INSERT ON records
                          WHEN NEW.kind = 'experiment' BEGIN SELECT RAISE(ABORT, 'rejected'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "rejected"):
            self.app.add_experiment(job, plan)
        snapshots = self.app.store.root / "snapshots"
        self.assertEqual(list(snapshots.iterdir()), [snapshots / previous["id"]])
        self.assertEqual(execution.tree_hash(Path(previous["source_path"])), previous["source_tree"])

    def test_redacted_metric_names_match_guards_and_checks(self):
        job = self.job()
        self.app.submit_analysis(job, self.analysis)
        plan = self.plan()
        for metric, method in zip(plan["metrics"], ("exact", "abs")):
            (self.root / "inputs" / method).write_bytes(b"fixture")
            metric.update(comparison=method, tolerance=0)
        exp = self.app.add_experiment(job, plan)
        with patch.object(execution, "image_id", return_value="img"), patch.object(
                execution, "run_arm", side_effect=self.arm):
            self.assertEqual(self.app.run_experiment(job, exp["id"])["status"], "PASS")
            dest = self.root / "bundle.zip"
            self.app.export(job, dest)
        with zipfile.ZipFile(dest) as z:
            exported = json.loads(z.read(f"experiments/{exp['id']}.json"))
        plan, run = exported["plan"], exported["runs"][0]
        names = [m["name"] for m in plan["metrics"]]
        self.assertEqual([m["comparison"] for m in plan["metrics"]], ["exact", "abs"])
        self.assertEqual(len(set(names)), 2)
        self.assertTrue(set(names).isdisjoint({"speed", "cost"}))
        for benefit in (plan["benefit"], run["benefit"]):
            self.assertEqual([benefit["metric"], benefit["guards"][0]["metric"]], names)
        self.assertEqual({c["metric"] for c in run["checks"]}, set(names))

    def test_last_write_failure_preserves_sealed_results(self):
        job = self.job()
        self.app.submit_analysis(job, self.analysis)
        exp = self.app.add_experiment(job, self.plan())
        save = self.app.store.save

        def fail_final_write(kind, key, value):
            if kind == "run" and value.get("status") == "PASS":
                raise OSError("final write")
            return save(kind, key, value)

        with patch.object(execution, "image_id", return_value="img"), patch.object(
                execution, "run_arm", side_effect=self.arm), patch.object(
                self.app.store, "save", side_effect=fail_final_write), self.assertRaisesRegex(OSError, "final write"):
            self.app.run_experiment(job, exp["id"])
        saved, = self.app.store.list("run")
        self.assertTrue(saved["sealed"])
        self.assertEqual(execution.runs(self.app, exp["id"])[0]["status"], "PASS")

    def test_sealed_runs_remain_readable_for_nested_json_and_missing_indexes(self):
        job = self.job()
        self.app.submit_analysis(job, self.analysis)
        plan = self.plan()
        plan["kind"] = "reproduction"
        del plan["benefit"]
        nested = store.loads("[" * 550 + "0" + "]" * 550)
        plan["metrics"] = [
            {"name": "nested", "path": "v", "expected": {"candidate": nested}},
            {"name": "missing", "path": "v." + "1" * 4301, "expected": {"candidate": 0}},
        ]
        exp = self.app.add_experiment(job, plan)

        def arm(app, *_):
            result = {"v": nested}
            return {"result": result, "result_sha256": app.store.put_json(result),
                    "exit_code": 0, "error": None, "timed_out": False}

        with patch.object(execution, "image_id", return_value="img"), patch.object(
                execution, "run_arm", side_effect=arm):
            run = self.app.run_experiment(job, exp["id"])
            self.assertTrue(run["sealed"])
            self.assertTrue(run["checks"][0]["passed"])
            self.assertFalse(run["checks"][1]["passed"])
            self.assertEqual(self.app.experiments(job)[0]["runs"][0]["status"], "FAIL")
            self.assertEqual(self.app.report(job)["json"]["projects"][0]["decision"], "EXPERIMENT_FAILED")
            self.app.export(job, self.root / "nested.zip")

    def test_prelaunch_failure_does_not_require_container_recovery(self):
        self.app = App(self.root / "work,space")
        job = self.job()
        self.app.submit_analysis(job, self.analysis)
        exp = self.app.add_experiment(job, self.plan())
        with patch.object(execution, "image_id", return_value="img"), \
                patch.object(execution, "podman_command", return_value=["fixture"]), \
                patch.object(execution.subprocess, "Popen") as start, \
                patch.object(execution, "remove_container") as cleanup:
            run = self.app.run_experiment(job, exp["id"])
            self.assertEqual(run["status"], "FAIL")
            self.assertIn("mount", run["reason"])
            self.app.record_decisions(job)
            start.assert_not_called()
            cleanup.assert_not_called()

    def test_post_launch_storage_failure_keeps_first_arm_and_cause(self):
        job = self.job()
        self.app.submit_analysis(job, self.analysis)
        exp = self.app.add_experiment(job, self.plan())
        put = self.app.store.put_json

        def finish(app, plan, image, experiment, run_dir, arm):
            current = app.store.get("run", run_dir.name)
            app.store.save("run", run_dir.name, {**current, "active_container": f"p2p-{run_dir.name}-{arm}"})
            return {"result": {"arm": arm}}

        def failing_put(value):
            if value == {"arm": "candidate"}:
                raise OSError("fixture disk full")
            return put(value)

        with patch.object(execution, "image_id", return_value="img"), \
                patch.object(execution, "run_arm", side_effect=finish), \
                patch.object(self.app.store, "put_json", side_effect=failing_put), \
                patch.object(execution, "remove_container") as cleanup:
            run = self.app.run_experiment(job, exp["id"])
            self.assertEqual(run["status"], "FAIL")
            self.assertIn("fixture disk full", run["reason"])
            self.assertEqual(list(run["arms"]), ["baseline"])
            self.assertNotIn("active_container", run)
            self.app.record_decisions(job)
            cleanup.assert_not_called()

    def test_aborted_client_state_write_preserves_failure_without_cleanup(self):
        job = self.job()
        self.app.submit_analysis(job, self.analysis)
        exp = self.app.add_experiment(job, self.plan())
        with self.app.store.db() as db:
            db.execute("""
                CREATE TRIGGER reject_update BEFORE UPDATE ON records
                WHEN OLD.kind='run'
                    AND json_extract(OLD.body,'$.active_container') LIKE '%-candidate'
                    AND json_extract(NEW.body,'$.active_container') IS NULL
                    AND json_extract(NEW.body,'$.status')='RUNNING'
                BEGIN SELECT RAISE(ABORT,'fixture interrupted write'); END
            """)
        proc = Mock(returncode=0)
        proc.wait.return_value = 0
        with patch.object(execution, "image_id", return_value="img"), \
                patch.object(execution, "podman_command", return_value=["fixture"]), \
                patch.object(execution.subprocess, "Popen", return_value=proc), \
                patch.object(execution, "remove_container") as cleanup:
            run = self.app.run_experiment(job, exp["id"])
            self.assertEqual(run["status"], "FAIL")
            self.assertIn("fixture interrupted write", run["reason"])
            self.assertNotIn("active_container", run)
            self.assertEqual(list(run["arms"]), ["baseline"])
            self.app.record_decisions(job)
            cleanup.assert_not_called()

    def test_interrupt_in_final_output_scan_needs_no_cleanup(self):
        job = self.job()
        self.app.submit_analysis(job, self.analysis)
        exp = self.app.add_experiment(job, self.plan())
        for stage in ("output_breach", "collect"):
            for exit_code in (0, 125):
                proc = Mock(returncode=exit_code)
                proc.wait.return_value = exit_code
                with patch.object(execution, "image_id", return_value="img"), \
                        patch.object(execution, "podman_command", return_value=["fixture"]), \
                        patch.object(execution.subprocess, "Popen", return_value=proc), \
                        patch.object(execution, "remove_container") as cleanup, \
                        patch.object(execution, stage, side_effect=KeyboardInterrupt):
                    with self.assertRaises(KeyboardInterrupt):
                        self.app.run_experiment(job, exp["id"])
                    run = self.app.store.list("run", insertion_order=True)[-1]
                    self.assertEqual(run["status"], "INTERRUPTED")
                    self.assertNotIn("active_container", run)
                    self.app.record_decisions(job)
                    self.assertEqual(cleanup.call_count, int(exit_code != 0))

    def referenced_experiment(self, *, duplicate=False):
        self.job()
        plan = self.plan()
        source, inputs = Path(plan["source"]["path"]), Path(plan["input"]["path"])
        (source / ".git").mkdir()
        (source / ".git" / "HEAD").write_text(plan["source"]["revision"] + "\n")
        receipt = {"schema": 1, "method": "Independent synthetic comparison",
                   "source_tree": execution.tree_hash(source)["sha256"],
                   "input_tree": execution.tree_hash(inputs)["sha256"],
                   "expected": {m["name"]: m["expected"] for m in plan["metrics"]}}
        path = self.root / "receipt.json"
        raw = json.dumps(receipt)
        if duplicate:
            raw = raw.replace('"candidate": 20', '"candidate": 0, "candidate": 20')
        path.write_text(raw)
        self.app.attach_asset("project", path)
        job = self.app.create_job("paper", ["project"])["id"]
        self.app.submit_analysis(job, self.analysis, "Alice")
        exp = self.app.add_experiment(job, dict(plan, reference=path.name))
        return job, exp

    def test_old_ambiguous_reference_cannot_authorize_another_run_or_verdict(self):
        with patch.object(execution, "image_id", return_value="original"), \
                patch.object(execution, "run_arm", side_effect=self.arm) as launch:
            with patch.object(store, "unique_object", dict):
                job, exp = self.referenced_experiment(duplicate=True)
                self.app.run_experiment(job, exp["id"])
                packet = self.app.review_packet(job)
                self.app.review_analysis(job, "pass", "Checked", "Bob", packet["analysis"],
                                         evidence=packet["evidence"], verified_experiments=[exp["id"]])
                self.assertEqual(self.app.report(job)["json"]["projects"][0]["decision"], "BENEFIT_DEMONSTRATED")
            self.assertEqual(self.app.record_decisions(job)[0]["decision"], "STALE_EVIDENCE")
            with self.assertRaisesRegex(ValueError, "Duplicate"):
                self.app.review_packet(job)
            self.assertEqual(self.app.run_experiment(job, exp["id"])["status"], "BLOCKED")
            self.assertEqual(launch.call_count, 2)

    def test_old_results_require_unambiguous_original_bytes_matching_the_seal(self):
        job, exp = self.referenced_experiment()
        with patch.object(execution, "image_id", return_value="original"), \
                patch.object(execution, "run_arm", side_effect=self.arm):
            run = self.app.run_experiment(job, exp["id"])
            seal = self.app.store.json(run["sealed"])
            self.assertEqual(seal["schema"], 3)
            seal["schema"] = 2
            out = self.app.store.root / "runs" / run["id"] / "candidate" / "output"
            out.mkdir()
            path = out / "result.json"
            for raw, expected in ((b'{ "price": 1, "rate": 20 }', "PASS"),
                                  (b'{"price":1, "rate":0, "rate":20}', "STALE"),
                                  (b'{"price":1, "rate":11}', "STALE")):
                path.write_bytes(raw)
                seal["arms"]["candidate"]["result_sha256"] = store.digest(raw)
                old = dict(run, sealed=self.app.store.put_json(seal))
                self.assertEqual(execution.evaluate(self.app, old)["status"], expected)
                path.unlink()
                self.assertEqual(execution.evaluate(self.app, old)["status"], "STALE")
                self.app.store.save("run", run["id"], dict(old, status="FAIL", score_status="FAIL"))
                history, = self.app.experiments(job)[0]["runs"]
                self.assertEqual((history["score_status"], history["status"]), ("PASS", "STALE"))
                self.assertFalse(history["reproduced"])
                self.assertIsNone(history["benefit"])
            self.assertEqual(execution.evaluate(self.app, run)["status"], "PASS")

    def test_old_unscored_baseline_still_checks_the_digest_of_json_null(self):
        job = self.job()
        self.app.submit_analysis(job, self.analysis)
        plan = self.plan()
        plan["kind"] = "reproduction"
        del plan["benefit"]
        for metric in plan["metrics"]:
            del metric["expected"]["baseline"]
        exp = self.app.add_experiment(job, plan)
        with patch.object(execution, "image_id", return_value="original"), \
                patch.object(execution, "run_arm", side_effect=self.arm):
            run = self.app.run_experiment(job, exp["id"])
            seal = self.app.store.json(run["sealed"])
            seal["schema"] = 2
            facts = seal["arms"]["baseline"]
            out = self.app.store.root / "runs" / run["id"] / "baseline" / "output"
            out.mkdir()
            for raw, missing_status in ((b"null", "PASS"), (b" null ", "STALE")):
                facts.update(result=None, result_sha256=store.digest(raw))
                old = dict(run, sealed=self.app.store.put_json(seal))
                self.assertEqual(execution.evaluate(self.app, old)["status"], missing_status)
                (out / "result.json").write_bytes(raw)
                self.assertEqual(execution.evaluate(self.app, old)["status"], "PASS")
                (out / "result.json").unlink()

    def test_unavailable_image_cannot_restore_an_attested_verdict(self):
        job, exp = self.referenced_experiment()
        with patch.object(execution, "image_id", return_value="original") as image, \
                patch.object(execution, "run_arm", side_effect=self.arm):
            self.app.run_experiment(job, exp["id"])
            packet = self.app.review_packet(job)
            attestation = dict(evidence=packet["evidence"], verified_experiments=[exp["id"]])
            self.app.review_analysis(job, "pass", "Checked", "Bob", packet["analysis"], **attestation)
            self.assertEqual(self.app.record_decisions(job)[0]["decision"], "BENEFIT_DEMONSTRATED")
            image.return_value = "replacement"
            self.assertEqual(self.app.record_decisions(job)[0]["decision"], "STALE_EVIDENCE")
            image.side_effect = ValueError("unavailable")
            self.assertEqual(self.app.record_decisions(job)[0]["decision"], "STALE_EVIDENCE")
            current = self.app.review_packet(job)
            run, = current["experiments"][0]["runs"]
            self.assertEqual((run["score_status"], run["status"]), ("PASS", "STALE"))
            self.assertTrue(run["image_unverified"])
            for token in (packet["evidence"], current["evidence"]):
                with self.assertRaises(ValueError):
                    self.app.review_analysis(job, "pass", "Checked", "Bob", packet["analysis"],
                                             evidence=token, verified_experiments=[exp["id"]])
            image.side_effect = None
            image.return_value = "original"
            self.assertEqual(self.app.record_decisions(job)[0]["decision"], "BENEFIT_DEMONSTRATED")

    def test_interruption_before_removal_keeps_active_container(self):
        job = self.job()
        self.app.submit_analysis(job, self.analysis)
        exp = self.app.add_experiment(job, self.plan())

        def interrupted(app, plan, image, experiment, run_dir, arm):
            current = app.store.get("run", run_dir.name)
            name = f"p2p-{run_dir.name}-{arm}"
            app.store.save("run", run_dir.name, {**current, "active_container": name})
            raise KeyboardInterrupt

        with patch.object(execution, "image_id", return_value="img"), patch.object(
                execution, "run_arm", side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
            self.app.run_experiment(job, exp["id"])
        pending, = self.app.store.list("run")
        self.assertEqual(pending["status"], "RUNNING")
        self.assertEqual(pending["active_container"], "p2p-" + pending["id"] + "-baseline")

    def test_interrupted_removal_after_launcher_failure_can_be_retried(self):
        job = self.job()
        self.app.submit_analysis(job, self.analysis)
        exp = self.app.add_experiment(job, self.plan())
        proc = Mock(returncode=125)
        proc.wait.return_value = 125
        with patch.object(execution, "image_id", return_value="img"), patch.object(
                execution, "podman_command", return_value=["fixture"]), patch.object(
                execution.subprocess, "Popen", return_value=proc), patch.object(
                execution, "remove_container", side_effect=KeyboardInterrupt), \
                self.assertRaises((ValueError, KeyboardInterrupt)):
            self.app.run_experiment(job, exp["id"])
        pending, = self.app.store.list("run")
        self.assertEqual(pending["status"], "RUNNING")
        with self.app.store.writer(), patch.object(execution, "remove_container") as retry:
            execution.recover_attempts(self.app, job)
        retry.assert_called_once_with(pending["active_container"])
        self.assertEqual(self.app.store.get("run", pending["id"])["status"], "INTERRUPTED")

    def test_interrupted_control_pipe_close_is_retried_before_waiting(self):
        job = self.job()
        self.app.submit_analysis(job, self.analysis)
        exp = self.app.add_experiment(job, self.plan())

        class InterruptOnce(io.BytesIO):
            interrupted = False

            def close(self):
                if not self.interrupted:
                    self.interrupted = True
                    raise KeyboardInterrupt
                super().close()

        proc = Mock(stdin=InterruptOnce(), returncode=1)

        def wait(timeout):
            if timeout == execution.POLL_SECONDS:
                raise execution.subprocess.TimeoutExpired("fixture", timeout)
            self.assertTrue(proc.stdin.closed)
            return 1

        proc.wait.side_effect = wait
        with patch.object(execution, "image_id", return_value="img"), \
                patch.object(execution, "podman_command", return_value=["fixture"]), \
                patch.object(execution.subprocess, "Popen", return_value=proc), \
                patch.object(execution, "container_root_pid", return_value=None), \
                patch.object(execution, "output_breach", return_value="fixture limit"), \
                patch.object(execution, "remove_container") as remove, self.assertRaises(KeyboardInterrupt):
            self.app.run_experiment(job, exp["id"])
        self.assertTrue(proc.stdin.closed)
        self.assertEqual(proc.wait.call_count, 2)
        pending, = self.app.store.list("run")
        remove.assert_called_once_with(pending["active_container"])
        self.assertEqual(pending["status"], "RUNNING")

    def test_directory_listing_error_aborts_every_inventory(self):
        root = self.root / "tree"
        hidden = root / "nested"
        hidden.mkdir(parents=True)
        (hidden / "b.md").write_bytes(b"Data needed.")
        (root / "a.md").write_bytes(b"Visible text.")
        scandir = os.scandir

        def denied(path):
            if not isinstance(path, int) and Path(path) == hidden:
                raise PermissionError("cannot list nested directory")
            return scandir(path)

        with patch.object(os, "scandir", side_effect=denied):
            for fn in (execution.tree_hash, lambda p: self.app.import_projects(p, layout="single"),
                       self.app.import_research,
                       lambda p: ingest.validate_package_inventory(p, {"a.md": store.digest(b"Visible text.")})):
                with self.subTest(operation=fn), self.assertRaises(PermissionError):
                    fn(root)
        self.assertEqual(self.app.store.list("project"), [])
        self.assertEqual(self.app.store.list("research"), [])

    def test_doubled_metric_keys_never_reach_the_comparator(self):
        for values in ('"rate":10,"rate":20', '"rate":20,"rate":10', '"rate":20,"rate":20',
                       r'"rate":10,"r\u0061te":20'):
            with self.assertRaisesRegex(ValueError, "Duplicate"):
                store.loads('{"nested":[{' + values + '}]}', exact_numbers=True)
        self.assertEqual(store.loads('{"f":1.5}', exact_numbers=True), {"f": 1.5})

    def test_metrics_refuse_precision_loss_and_compare_decimal_guards(self):
        for number in ("19.9999999999999999", "1e-400", "9007199254740993.0"):
            with self.subTest(number=number), self.assertRaises(ValueError):
                store.loads(number, exact_numbers=True)
        self.assertEqual(store.loads("[2.00, 1.0e-3, 5e-324]", exact_numbers=True), [2.0, .001, 5e-324])
        plan = self.plan()
        plan["benefit"]["guards"] = [{"metric": "cost", "op": "ge", "value": 1e23}]
        plan["metrics"][1]["expected"]["candidate"] = 10**23 - 1
        plan = execution.validate_plan(plan, {"project"})
        arms = {name: self.arm(self.app, plan, None, None, None, name) for name in execution.ARMS}
        _, reproduced, benefit = execution.score(plan, arms)
        self.assertTrue(reproduced)
        self.assertFalse(benefit["guards"][0]["passed"])
        self.assertFalse(benefit["met"])

    def test_reflected_credential_is_neither_persisted_nor_retried(self):
        job = self.job()
        key = "test-marker-only-734"
        endpoint = model.Endpoint("https://example.invalid", "fixture", "TEST_ONLY_KEY")
        valid = json.dumps(dict(self.analysis, summary="Included " + key))
        escaped_key = "".join("\\u%04x" % ord(c) for c in key)
        escaped = valid.replace(key, escaped_key)
        for reply in (valid, "```json\n" + escaped + "\n```",
                      "Broken response: " + key, escaped[:-1], '["' + escaped_key + '"]'):
            response = io.BytesIO(json.dumps({"choices": [{"message": {"content": reply}}]}).encode())
            opener = Mock(open=Mock(return_value=response))
            with patch.dict(os.environ, {"TEST_ONLY_KEY": key}), \
                    patch.object(model.urllib.request, "build_opener", return_value=opener), \
                    self.assertRaises(ValueError) as raised:
                model.analyze(self.app, job, endpoint)
            self.assertNotIn(key, str(raised.exception))
            opener.open.assert_called_once()
            self.assertIsNone(self.app.status(job)["analysis"])
            self.assertFalse(any(key.encode() in p.read_bytes() for p in self.app.store.root.rglob("*")
                                 if p.is_file()))

    def test_sensitive_cli_options_require_full_names(self):
        parser = cli.parser()
        review = ["review", "job", "--decision", "pass", "--notes", "Checked", "--reviewer", "Bob", "--analysis", "hash"]
        for argv in (["analyze", "job", "--y"], ["export", "job", "bundle.zip", "--incl"],
                     ["serve", "--allow-e"], ["serve", "--allow-n"], ["serve", "--allow-re"],
                     [*review, "--verify", "experiment"]):
            with self.subTest(argv=argv), patch("sys.stderr", new_callable=io.StringIO), \
                    self.assertRaises(SystemExit) as failure:
                parser.parse_args(argv)
            self.assertEqual(failure.exception.code, 2)
        self.assertTrue(parser.parse_args(["analyze", "job", "--yes-send"]).yes_send)
        self.assertTrue(parser.parse_args(["export", "job", "bundle.zip", "--include-memory"]).include_memory)
        self.assertEqual(parser.parse_args([*review, "--verify-experiment", "experiment"]).verify_experiment, ["experiment"])

    def test_structured_output_is_opt_in_and_does_not_bypass_citation_checks(self):
        job = self.job()
        args = ["--workspace", str(self.app.store.root), "analyze", job, "--model", "fixture",
                "--base-url", "https://example.invalid", "--key-env", "UNSET_TEST_KEY"]
        row = self.analysis["assessments"][0]
        row["missing_evidence"] = ["No target measurements"]
        for citation in row["citations"]:
            citation["claim"] = "The text discusses caching."
        valid = json.dumps(self.analysis)
        invalid = valid.replace("Project needs a cache.", "An invented quote.")

        def reply(content):
            return io.BytesIO(json.dumps({"choices": [{"finish_reason": "stop",
                                                        "message": {"content": content}}]}).encode())

        opener = Mock()
        opener.open.side_effect = [reply(invalid), reply(valid), reply(valid)]
        with patch.object(model.urllib.request, "build_opener", return_value=opener), \
                patch("sys.stderr", new_callable=io.StringIO):
            with self.assertRaisesRegex(ValueError, "yes-send"):
                cli.run(cli.parser().parse_args([*args, "--structured-output"]))
            opener.open.assert_not_called()
            result = cli.run(cli.parser().parse_args([*args, "--structured-output", "--yes-send"]))
            self.assertEqual(result["state"], "ANALYZED")
            self.assertEqual(opener.open.call_count, 2)
            cli.run(cli.parser().parse_args([*args, "--yes-send"]))
        first, retry, default = [json.loads(call.args[0].data) for call in opener.open.call_args_list]
        self.assertIn("exact quote", retry["messages"][-1]["content"])
        self.assertEqual(default["response_format"], {"type": "json_object"})
        self.assertEqual(first["response_format"], retry["response_format"])
        self.assertEqual(first["response_format"]["type"], "json_schema")
        spec = first["response_format"]["json_schema"]
        self.assertIs(spec["strict"], True)
        analysis = spec["schema"]
        assessment = analysis["properties"]["assessments"]["items"]
        citation = assessment["properties"]["citations"]["items"]
        prompt = first["messages"][0]["content"]
        example = json.JSONDecoder().raw_decode(prompt[prompt.index("{"):])[0]
        for ref in example["assessments"][0]["citations"]:
            self.assertEqual(set(ref), set(citation["required"]))
        for schema, example in ((analysis, self.analysis), (assessment, row), (citation, row["citations"][0])):
            self.assertEqual(set(schema["required"]), set(example))
            self.assertEqual(set(schema["properties"]), set(example))
            self.assertIs(schema["additionalProperties"], False)

    def test_incomplete_finish_reason_cannot_publish_parseable_analysis(self):
        job = self.job()
        endpoint = model.Endpoint("https://example.invalid", "fixture", "UNSET_TEST_KEY")
        for reason in ("length", "content_filter", "tool_calls"):
            choice = {"message": {"content": json.dumps(self.analysis)}, "finish_reason": reason}
            response = io.BytesIO(json.dumps({"choices": [choice]}).encode())
            opener = Mock(open=Mock(return_value=response))
            with patch.object(model.urllib.request, "build_opener", return_value=opener), \
                    self.assertRaisesRegex(ValueError, "finish"):
                model.analyze(self.app, job, endpoint)
            self.assertIsNone(self.app.status(job)["analysis"])

    def test_model_metadata_does_not_use_experiment_precision_rules(self):
        response = io.BytesIO(b'{"usage":{"cost":0.001234567890123456789},'
                              b'"choices":[{"message":{"content":"{}"}}]}')
        endpoint = model.Endpoint("https://example.invalid", "fixture")
        with patch.object(model.urllib.request, "build_opener", return_value=Mock(open=Mock(return_value=response))):
            self.assertEqual(endpoint.complete([]), "{}")

    def test_short_model_transport_is_rejected_even_with_complete_json(self):
        body = b'{"choices":[{"message":{"content":"{}"}}]}'
        endpoint = model.Endpoint("https://example.invalid", "fixture")
        for missing in (0, 7):
            header = f"HTTP/1.1 200 OK\r\nContent-Length: {len(body) + missing}\r\n\r\n".encode()
            response = http.client.HTTPResponse(Mock(makefile=Mock(return_value=io.BytesIO(header + body))))
            response.begin()
            opener = Mock(open=Mock(return_value=response))
            with patch.object(model.urllib.request, "build_opener", return_value=opener):
                if missing:
                    with self.assertRaisesRegex(ValueError, "Incomplete"):
                        endpoint.complete([])
                else:
                    self.assertEqual(endpoint.complete([]), "{}")

    def test_combined_lengths_and_partial_responses_are_checked_on_both_transports(self):
        body = b'{"choices":[{"message":{"content":"{}"}}]}'
        endpoint = model.Endpoint("https://example.invalid", "fixture")
        for channel in ("research", "model"):
            for status, header, valid in (
                    (200, "Content-Length: 42, 42", True), (200, "Content-Length: 50, 50", False),
                    (200, "Content-Length: 42\r\nContent-Length: 50", False),
                    (206, "Content-Length: 42", False), (200, "Content-Range: bytes 0-41/90", False)):
                raw = f"HTTP/1.1 {status} Fixture\r\n{header}\r\n\r\n".encode() + body
                response = http.client.HTTPResponse(Mock(makefile=Mock(return_value=io.BytesIO(raw))))
                response.begin()
                response.url = "https://example.invalid/article"
                opener = Mock(open=Mock(return_value=response))
                with self.subTest(channel=channel, header=header, status=status), \
                        patch.object(ingest, "public_url"), patch.object(ingest.urllib.request, "build_opener", return_value=opener):
                    call, value = ((endpoint.complete, []) if channel == "model" else
                                   (self.app.import_research, response.url))
                    if valid:
                        self.assertTrue(call(value))
                    else:
                        with self.assertRaises(ValueError):
                            call(value)

    def test_utf8_signature_is_not_evidence_or_html_markup(self):
        path = self.root / "article.html"
        path.write_bytes(b"\xef\xbb\xbf<html></html>")
        with self.assertRaises(ValueError):
            self.app.import_research(path)
        payload = b"\xef\xbb\xbf<html><p>Visible text.</p></html>"
        path.write_bytes(payload)
        row = self.app.import_research(path)
        doc, = self.app.store.json(row["snapshot"])["documents"]
        self.assertEqual(self.app.store.blob(doc["text"]).strip(), b"Visible text.")
        self.assertEqual(self.app.store.blob(doc["sha256"]), payload)

    def test_explicit_html_byte_order_does_not_add_a_citable_character(self):
        url = "https://example.invalid/article"
        for codec in ("utf-16le", "utf-16be", "utf-32le", "utf-32be"):
            for content in ("", "       x", "Visible text."):
                raw = ("\ufeff<html>" + content + "</html>").encode(codec)
                headers = Message()
                headers["Content-Type"] = "text/html; charset=" + codec
                response = urllib.response.addinfourl(io.BytesIO(raw), headers, url, 200)
                opener = Mock(open=Mock(return_value=response))
                with self.subTest(codec=codec, content=content), patch.object(ingest, "public_url"), \
                        patch.object(ingest.urllib.request, "build_opener", return_value=opener):
                    if not content:
                        with self.assertRaises(ValueError):
                            self.app.import_research(url)
                        continue
                    row = self.app.import_research(url)
                    doc, = self.app.store.json(row["snapshot"])["documents"]
                    self.assertEqual(self.app.store.blob(doc["text"]), content.encode())
                    self.assertEqual(self.app.store.blob(doc["sha256"]), raw)

    def test_invalid_imports_never_publish_earlier_documents(self):
        directory = self.root / "catalog"
        directory.mkdir()
        (directory / "a.md").write_bytes(b"First document.")
        (directory / "b.md").write_bytes(b"Binary\x00data")
        objects = self.app.store.root / "objects"
        shared = self.app.store.put(b"Existing evidence.")
        for operation in (self.app.import_research, self.app.import_projects):
            with self.subTest(operation=operation), self.assertRaisesRegex(ValueError, "Binary"):
                operation(directory)
            self.assertEqual(list(objects.iterdir()), [objects / shared])
        self.assertEqual(self.app.store.list("project"), [])
        self.assertEqual(self.app.store.list("research"), [])
        self.assertEqual(self.app.store.blob(shared), b"Existing evidence.")

    def test_implicit_name_collisions_leave_no_new_objects(self):
        source = self.root / "Paper.md"
        other = self.root / "paper.md"
        source.write_bytes(b"Original material.")
        other.write_bytes(b"Rejected material.")
        objects = self.app.store.root / "objects"
        for operation in (self.app.import_research, self.app.import_projects):
            operation(source)
            before = set(objects.iterdir())
            with self.assertRaisesRegex(ValueError, "already belongs"):
                operation(other)
            self.assertEqual(set(objects.iterdir()), before)

    def test_empty_and_partial_http_sources_are_not_imported(self):
        url = "https://example.invalid/article"
        for status, body, partial in ((204, b"", False), (205, b"", False), (206, b"partial article", False),
                                      (200, b"partial article", True), (200, b" \n", False),
                                      (200, b"<html><script>hidden</script></html>", False)):
            headers = Message()
            headers["Content-Type"] = "text/plain"
            if partial:
                headers["Content-Range"] = "bytes 0-14/99"
            response = urllib.response.addinfourl(io.BytesIO(body), headers, url, status)
            opener = Mock(open=Mock(return_value=response))
            with self.subTest(status=status, body=body), patch.object(ingest, "public_url"), \
                    patch.object(ingest.urllib.request, "build_opener", return_value=opener), \
                    self.assertRaises(ValueError):
                self.app.import_research(url)
        self.assertEqual(self.app.store.list("research"), [])
        self.assertEqual(list((self.app.store.root / "objects").iterdir()), [])

    def test_analysis_needs_citable_text_for_each_owner_before_sending(self):
        self.job()
        short = self.root / "short.md"
        short.write_text("abc", encoding="utf-8")
        self.app.import_projects(short)
        self.app.import_research(short)
        for paper, projects in (("paper", ["project", "short"]), ("short", ["project"])):
            job = self.app.create_job(paper, projects)["id"]
            endpoint = Mock(host="example.invalid", model="fixture")
            on_send = Mock()
            with self.subTest(paper=paper), self.assertRaisesRegex(ValueError, "citable"):
                model.analyze(self.app, job, endpoint, on_send=on_send)
            on_send.assert_not_called()
            endpoint.complete.assert_not_called()
        short.write_text("four\nfive", encoding="utf-8")
        self.app.import_research(short)
        job = self.app.create_job("short", ["project"])["id"]
        self.analysis["assessments"][0]["citations"][1].update(
            document_id="research:short:short.md", end=2, quote="four\nfive")
        endpoint.complete.return_value = json.dumps(self.analysis)
        self.assertEqual(model.analyze(self.app, job, endpoint)["state"], "ANALYZED")

    def test_invalid_identifier_types_can_be_corrected_by_model(self):
        job = self.job()
        for field in ("document_id", "project_id"):
            invalid = json.loads(json.dumps(self.analysis))
            assessment = invalid["assessments"][0]
            if field == "document_id":
                assessment["citations"][0][field] = {}
            else:
                assessment[field] = []
            endpoint = Mock(host="example.invalid", model="fixture")
            endpoint.complete.side_effect = [json.dumps(invalid), json.dumps(self.analysis)]
            result = model.analyze(self.app, job, endpoint)
            self.assertEqual(result["state"], "ANALYZED")
            self.assertEqual(endpoint.complete.call_count, 2)

    def test_html_blocks_separate_numbers_and_flush_tail(self):
        source = self.root / "article.html"
        for tag in ("h2", "title", "summary", "form", "address", "legend", "caption"):
            with self.subTest(tag=tag):
                source.write_text(f"<html><{tag}>Study 2</{tag}>18 subjects <b>completed</b> R&D",
                                  encoding="utf-8")
                paper = self.app.import_research(source)
                doc, = self.app.store.json(paper["snapshot"])["documents"]
                text = self.app.store.blob(doc["text"]).decode()
                self.assertEqual(text.strip(), "Study 2\n18 subjects completed R&D")

    def test_redirect_target_is_part_of_provenance_without_query_or_fragment(self):
        url = "https://example.invalid/start?private=123#local"
        headers = Message()
        headers["Content-Type"] = "text/plain"

        def acquire(mirror, filename="source.txt", title="Paper", source=url):
            final = f"https://{mirror}.invalid/{filename}?private=456#fragment"
            body = io.BytesIO(b"Study results are available.")
            response = urllib.response.addinfourl(body, headers, final, 200)
            self.addCleanup(response.close)
            with patch.object(ingest, "public_url"), patch.object(
                    ingest.urllib.request, "build_opener", return_value=Mock(open=Mock(return_value=response))):
                return self.app.import_research(source, title=title, origin=source)

        first = acquire("first")
        document = self.app.store.json(first["snapshot"])
        self.assertEqual(document["origin"], "https://example.invalid/start")
        self.assertEqual(document["resolved_url"], "https://first.invalid/source.txt")
        self.assertNotIn("private=", json.dumps(document))
        self.assertNotIn("#fragment", json.dumps(document))
        self.assertEqual(self.app.research()[0]["resolved_url"], document["resolved_url"])
        self.assertNotEqual(acquire("second")["snapshot"], first["snapshot"])
        latest = acquire("first", "study-v1.md", None)
        legacy = self.app.store.json(latest["snapshot"])
        legacy["origin"] = url
        self.app.store.save("research", latest["id"], dict(latest, snapshot=self.app.store.put_json(legacy)))
        newer = acquire("second", "study-v2.md", None)
        self.assertEqual(latest["id"], newer["id"])
        self.assertNotEqual(latest["snapshot"], newer["snapshot"])
        with self.assertRaisesRegex(ValueError, "already belongs"):
            acquire("another", "different.md", None, "https://other.invalid/start")
        with self.assertRaisesRegex(ValueError, "credentials"):
            acquire("another", source="https://user:pass@other.invalid/start")

    def test_local_pdf_disguised_as_text_requires_a_valid_header(self):
        path = self.root / "study.PDF"
        for data in (b"<html>Access denied</html>", b"Please sign in"):
            path.write_bytes(data)
            with self.assertRaisesRegex(ValueError, "non-PDF"):
                self.app.import_research(path)
        self.assertFalse(self.app.research())

    def test_redirect_closes_intermediate_body_without_consuming_it(self):
        first, last = "https://example.invalid/start", "https://example.invalid/end"
        initial = io.BytesIO(b"large intermediate body")
        initial.read = Mock(wraps=initial.read)
        initial.read1 = Mock(wraps=initial.read1)

        def response(handler, request):
            headers = Message()
            headers["Content-Type"] = "text/plain"
            if request.full_url == first:
                headers["Location"] = last
                result = urllib.response.addinfourl(initial, headers, first, 302)
            else:
                self.assertEqual(request.full_url, last)
                result = urllib.response.addinfourl(io.BytesIO(b"Final study."), headers, last, 200)
            result.msg = "Fixture"
            return result

        with patch.object(ingest, "public_url"), patch.object(ingest.PinnedHTTPS, "https_open", response):
            paper = self.app.import_research(first)
        self.assertEqual(paper["documents"], 1)
        self.assertTrue(initial.closed)
        initial.read.assert_not_called()
        initial.read1.assert_not_called()
