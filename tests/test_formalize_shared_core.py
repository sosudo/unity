"""Check the inspection retries and the verification records of each pipeline."""

from importlib import import_module
import json
from pathlib import Path
from subprocess import CompletedProcess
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
        contract = import_module(f"unity.{pipeline}_contract")
        cache = import_module(f"unity.{pipeline}_cache")
        native = import_module(f"unity.{pipeline}_native")
        jobs = import_module(f"unity.{pipeline}_jobs")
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
        first = cache.CacheUnavailable(compiled) if unavailable else None
        options = {"module_context": ["A"]} if pipeline in PROJECTS else {}
        timings = {}
        with (
            patch.object(native, "executable", return_value=helper),
            patch.object(jobs, "run", return_value=result) as run,
            patch.object(contract, "source_identity", return_value=source),
            patch.object(cache, "lookup", return_value=(None, None)),
            patch.object(cache, "publish", side_effect=[first, compiled]) as publish,
            patch.object(cache, "compiled_identity", return_value=compiled),
            patch.object(cache, "compiled_receipt", side_effect=lambda root, value: value),
        ):
            output = contract.inspect_environment(
                root, [{"lean_decl": "proof"}], layout=layout, timings=timings, **options,
            )
        self.assertEqual(run.call_count, 2)
        self.assertEqual(*run.call_args_list)
        self.assertEqual(publish.call_args.args[-1], compiled)
        self.assertEqual(output["compiled_receipt"], compiled)
        self.assertEqual(timings.get("cache_unavailable_reinspection", False), unavailable)

    def test_policy_hashes_cover_shared_checks(self):
        """Change one file in memory. Check that its verification hash changes."""
        common = "contract spec runtime workers state workspace native jobs cache".split()
        project = "project scope delta files input".split()
        for pipeline in PIPELINES:
            contract = import_module(f"unity.{pipeline}_contract")
            review = import_module(f"unity.{pipeline}_representation")
            modules = common + project if pipeline in PROJECTS else common
            self.check_hash(pipeline, contract.policy_hash, modules)
            self.check_hash(pipeline, review._policy_hash, ["representation", "review"])

    def check_hash(self, pipeline, policy, modules):
        """Test each input separately. Clear cached results after each test."""
        read = Path.read_bytes
        clear = getattr(policy, "cache_clear", lambda: None)
        clear()
        original = policy()
        for name in modules:
            def changed(path):
                data = read(path)
                return data + b"\n" if path.parts[-2:] == ("core", name + ".py") else data

            with self.subTest(pipeline=pipeline, module=name), patch.object(Path, "read_bytes", changed):
                clear()
                try:
                    self.assertNotEqual(policy(), original)
                finally:
                    clear()
