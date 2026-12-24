"""Regression tests for 4 P2 findings from the 2026-12-24 benchmark wave (FCD-02, FCC-05, FCB-01, FCB-04)."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from paper2project import execution, mcp
from paper2project.core import App

LINUX = os.name == "posix"


class Wave2P2AuditTests(unittest.TestCase):
    def test_fcd02_serve_rejects_empty_and_whitespace_allow_roots(self):
        class DummyApp:
            allowed_roots = []

        for bad in ([""], ["   "], ["/valid", ""], [None]):
            with self.subTest(allow_roots=bad):
                dummy = DummyApp()
                with self.assertRaisesRegex(ValueError, "non-empty"):
                    mcp.serve(dummy, allow_roots=bad)

    @unittest.skipUnless(LINUX, "requires Unix filesystem locking")
    def test_fcc05_export_validates_destination_before_recording_decisions_or_mkdir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            research = root / "paper.md"
            research.write_text("# Research\nClaims bounded speedup.\n", encoding="utf-8")
            project_dir = root / "proj"
            project_dir.mkdir()
            (project_dir / "README.md").write_text("# Project\nVALUE = 1\n", encoding="utf-8")
            app = App(root / "ws")
            app.allowed_roots = [root.resolve()]
            res = app.import_research(research)
            proj = app.import_projects(project_dir, layout="single")
            job = app.create_job(res["id"], [proj[0]["id"]])

            existing = root / "existing.zip"
            existing.write_bytes(b"already-here")
            with self.assertRaisesRegex(ValueError, "already exists"):
                app.export(job["id"], existing)
            self.assertEqual(app.decisions(job["id"]), [])

            target_dir = root / "new_parent" / "sub"
            link = root / "link.zip"
            link.symlink_to(existing)
            with self.assertRaisesRegex(ValueError, "symlink"):
                app.export(job["id"], link)
            self.assertEqual(app.decisions(job["id"]), [])
            self.assertFalse(target_dir.exists())

            with patch("paper2project.core.export_redactor", return_value=lambda _v: (_ for _ in ()).throw(ValueError("redactor boom"))):
                with self.assertRaisesRegex(ValueError, "redactor boom"):
                    app.export(job["id"], target_dir / "out.zip")
            self.assertEqual(app.decisions(job["id"]), [])
            self.assertFalse((root / "new_parent").exists())

    @unittest.skipUnless(LINUX, "requires POSIX os.fwalk and hardlinks")
    def test_fcb01_collect_hashes_hardlinked_inode_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            out.mkdir()
            first = out / "f0.bin"
            first.write_bytes(b"hello-world" * 100)
            for idx in range(1, 5):
                os.link(first, out / f"f{idx}.bin")
            (out / "result.json").write_text('{"metric": 1}', encoding="utf-8")
            stdout = Path(tmp) / "stdout.txt"
            stderr = Path(tmp) / "stderr.txt"
            stdout.write_bytes(b"")
            stderr.write_bytes(b"")

            record = {"exit_code": 0, "error": None, "output_files": {}}
            opened = []
            real_open = os.open

            def spy_open(path, flags, *args, **kwargs):
                if isinstance(path, str) and path.startswith("f") and path.endswith(".bin"):
                    opened.append(path)
                return real_open(path, flags, *args, **kwargs)

            with patch("paper2project.execution.os.open", side_effect=spy_open):
                execution.collect(record, out, stdout, stderr)

            self.assertIsNone(record["error"])
            self.assertEqual(len(opened), 1, f"expected 1 inode open, got {opened}")
            digests = {record["output_files"][f"f{i}.bin"] for i in range(5)}
            self.assertEqual(len(digests), 1)
            self.assertEqual(len(next(iter(digests))), 64)

    @unittest.skipUnless(LINUX, "requires Unix filesystem locking")
    def test_fcb04_interrupt_after_seal_preserves_sealed_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            research = root / "paper.md"
            research.write_text("# Research\nClaims deterministic output.\n", encoding="utf-8")
            src = root / "src"
            src.mkdir()
            (src / "README.md").write_text("# Src\nDeterministic run.\n", encoding="utf-8")
            (src / "run.py").write_text("print(1)\n", encoding="utf-8")
            app = App(root / "ws")
            app.allowed_roots = [root.resolve()]
            res = app.import_research(research)
            proj = app.import_projects(src, layout="single")
            job = app.create_job(res["id"], [proj[0]["id"]])
            job_id = job["id"]
            pid = proj[0]["id"]
            app.submit_analysis(job_id, {"summary": "fixture", "assessments": [{
                "project_id": pid, "relevance": "candidate", "rationale": "fixture",
                "citations": [
                    {"document_id": f"project:{pid}:README.md", "start": 2, "end": 2, "quote": "Deterministic run."},
                    {"document_id": f"research:{res['id']}:paper.md", "start": 2, "end": 2, "quote": "Claims deterministic output."},
                ]}]})
            inputs = root / "inputs"
            inputs.mkdir()
            (inputs / "data.txt").write_text("fixture input\n", encoding="utf-8")
            exp = app.add_experiment(job_id, {
                "kind": "reproduction", "project_id": pid, "image": "local/fixture",
                "source": {"path": str(src), "revision": "a" * 40, "license": "MIT"},
                "input": {"path": str(inputs)},
                "arms": {"baseline": ["fixture", "baseline"], "candidate": ["fixture", "candidate"]},
                "metrics": [{"name": "metric", "path": "metric", "expected": {"baseline": 1, "candidate": 2}}]})

            def fake_arm(_app, _plan, _image, _exp, _run_dir, arm):
                return {
                    "arm": arm, "exit_code": 0, "timed_out": False, "error": None, "stdout": "", "stderr": "",
                    "stdout_sha256": "e" * 64, "stderr_sha256": "f" * 64,
                    "result": {"metric": 1 if arm == "baseline" else 2}, "result_sha256": "b" * 64,
                    "output_files": {"result.json": "c" * 64},
                }

            with patch("paper2project.execution.image_id", return_value="sha256:" + ("d" * 64)), \
                 patch("paper2project.execution.run_arm", side_effect=fake_arm), \
                 patch("paper2project.execution.evaluate", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    execution.run_experiment(app, job_id, exp["id"])

            runs = app.store.list("run")
            self.assertEqual(len(runs), 1)
            self.assertIn("sealed", runs[0])
            self.assertNotEqual(runs[0]["status"], "INTERRUPTED")
            self.assertEqual(set(runs[0]["arms"]), {"baseline", "candidate"})


if __name__ == "__main__":
    unittest.main()
