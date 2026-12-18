"""Check the inspection retries and the verification records of each pipeline."""

from hashlib import sha256
from importlib import import_module
from io import BytesIO
import json
from pathlib import Path
from subprocess import CompletedProcess
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


PIPELINES = ("solve", "autoformalize", "formalize", "bump")
PROJECTS = ("formalize", "bump")


class SharedCoreTests(unittest.TestCase):
    def test_inspection_retries_keep_the_pipeline_and_imports(self):
        """Repeat the inspection when the cache cannot record the compiled inputs."""
        for pipeline in PIPELINES:
            with self.subTest(pipeline=pipeline), TemporaryDirectory() as directory:
                self.check_retry(pipeline, Path(directory), unavailable=True)

    def test_inspection_retries_keep_the_selected_module(self):
        """Repeat a project inspection when the cache refers to another import context."""
        for pipeline in PROJECTS:
            with self.subTest(pipeline=pipeline), TemporaryDirectory() as directory:
                self.check_retry(pipeline, Path(directory), unavailable=False)

    def check_retry(self, pipeline, root, *, unavailable):
        """Simulate two native inspections. Check the command and the second receipt."""
        module = import_module(f"unity.{pipeline}")
        contract = getattr(module, f"{pipeline}_contract")
        workspace = getattr(module, f"{pipeline}_workspace")
        (root / ".git").mkdir()
        helper = root / "inspector"
        helper.touch()
        layout = {"modules": {"A.lean": "A", "B.lean": "B"}}
        source = {"source_sha256": "a" * 64, "environment": {}}
        compiled = {"files": ["/A.olean"]}
        data = {
            "targets": {"proof": {}}, "compiled_modules": compiled["files"],
            "project_axioms": [], "project_sorries": [], "project_used_axioms": [],
        }
        result = CompletedProcess([], 0, json.dumps(data), "")
        first = workspace.CacheUnavailable(compiled) if unavailable else None
        options = {"module_context": ["A"]} if pipeline in PROJECTS else {}
        timings = {}
        with (
            patch.object(workspace, "executable", return_value=helper),
            patch.object(workspace, "run", return_value=result) as run,
            patch.object(contract, "source_identity", return_value=source),
            patch.object(workspace, "lookup", return_value=(None, None)),
            patch.object(workspace, "publish", side_effect=[first, compiled]) as publish,
            patch.object(workspace, "compiled_identity", return_value=compiled),
            patch.object(workspace, "compiled_receipt", side_effect=lambda root, value: value),
        ):
            output = contract.inspect_environment(
                root, [{"lean_decl": "proof"}], layout=layout, timings=timings, **options,
            )
        self.assertEqual(run.call_count, 2)
        self.assertEqual(*run.call_args_list)
        self.assertEqual(publish.call_args.args[-1], compiled)
        self.assertEqual(output["compiled_receipt"], compiled)
        self.assertEqual(timings.get("cache_unavailable_reinspection", False), unavailable)

    def test_original_context_reads_the_archive_before_it_reuses_a_receipt(self):
        """Read the original Lean file from Git. Use the saved result on the next call."""
        data = b"theorem target : True := by trivial\n"
        archive = BytesIO()
        with tarfile.open(fileobj=archive, mode="w") as stream:
            item = tarfile.TarInfo("Main.lean")
            item.size = len(data)
            stream.addfile(item, BytesIO(data))
        baseline = {
            "head": "a" * 40, "files": {"Main.lean": sha256(data).hexdigest()},
            "layout": {"modules": {"Main.lean": "Main"}}, "original_contexts": {},
            "environment": {"dependencies": {}},
        }
        for pipeline in PROJECTS:
            module = import_module(f"unity.{pipeline}")
            delta = getattr(module, f"{pipeline}_delta")
            contract = getattr(module, f"{pipeline}_contract")
            result = CompletedProcess([], 0, archive.getvalue(), b"")
            inventory = {
                "project_records": {}, "project_declarations": [], "project_axioms": [],
                "project_sorries": [], "project_used_axioms": [],
            }
            with (
                self.subTest(pipeline=pipeline), TemporaryDirectory() as directory,
                patch.object(delta.subprocess, "run", return_value=result) as run,
                patch.object(contract, "_dependencies", return_value={}),
                patch.object(contract, "build_sources", return_value={"returncode": 0}),
                patch.object(contract, "inspect_environment", return_value=inventory) as inspect,
            ):
                root = Path(directory)
                (root / "Main.lean").write_text("changed")
                first = delta.original_context(root, baseline, "Main")
                self.assertEqual(first, delta.original_context(root, baseline, "Main"))
                self.assertEqual((root / "Main.lean").read_text(), "changed")
                run.assert_called_once()
                inspect.assert_called_once()
                self.assertEqual(inspect.call_args.kwargs["module_context"], ["Main"])

    def test_policy_hashes_cover_shared_checks(self):
        """Change one file in memory. Check that its verification hash changes."""
        common = "contract spec runtime state workspace".split()
        project = "project delta".split()
        for pipeline in PIPELINES:
            module = import_module(f"unity.{pipeline}")
            contract = getattr(module, f"{pipeline}_contract")
            review = getattr(module, f"{pipeline}_representation")
            modules = common + project if pipeline in PROJECTS else common
            self.check_hash(pipeline, contract.policy_hash, modules)
            self.check_hash(pipeline, review._policy_hash, ["representation", "spec"])

    def check_hash(self, pipeline, policy, modules):
        """Test each input separately. Clear cached results after each test."""
        read = Path.read_bytes
        clear = getattr(policy, "cache_clear", lambda: None)
        clear()
        original = policy()
        for name in [*modules, pipeline]:
            def changed(path):
                data = read(path)
                folder = "unity" if name == pipeline else "core"
                return data + b"\n" if path.parts[-2:] == (folder, name + ".py") else data

            with self.subTest(pipeline=pipeline, module=name), patch.object(Path, "read_bytes", changed):
                clear()
                try:
                    self.assertNotEqual(policy(), original)
                finally:
                    clear()
