"""Test the optional Prove validator with local Git and Lean fixtures."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


CHECKER = Path(__file__).resolve().parents[1] / "docs/check-lean.py"
TOOLCHAINS = Path(os.environ.get("ELAN_HOME", Path.home() / ".elan")) / "toolchains"
LEAN = next(iter(sorted(TOOLCHAINS.glob("leanprover--lean4---v4.*/bin/lean"))), None)


@unittest.skipUnless(LEAN, "This test needs a local Lean 4 toolchain")
class LeanValidatorTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "project"
        self.root.mkdir()
        self.git("init", "--quiet")
        version = LEAN.parents[1].name.split("---")[1]
        (self.root / "lean-toolchain").write_text(f"leanprover/lean4:{version}\n")
        self.source = self.root / "Example.lean"
        initial = self.commit("theorem Example.target (n : Nat) : n = n := by sorry")
        self.ref = {"revision": initial, "selection": {"targets": "All"}, "targets": [
            {"module": "Example", "name": "Example.target", "type": "∀ n : Nat, n = n"},
        ]}
        self.request = dict(command="prove", run_id="run", invocation_id="one", outcome="completed",
                            selection={"targets": "All"}, initial={"revision": initial}, final={"revision": initial})

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, text=True).strip()

    def commit(self, source):
        self.source.write_text(source + "\n")
        self.git("add", "Example.lean", "lean-toolchain")
        self.git("-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                 "commit", "--quiet", "--no-gpg-sign", "-m", "Fixture")
        return self.git("rev-parse", "HEAD")

    def check(self, status, source=None):
        if source:
            self.request["final"]["revision"] = self.commit(source)
        data = json.dumps(self.request, indent=2).encode()
        path = self.root.parent / "reference.json"
        path.write_text(json.dumps(self.ref))
        reply = json.loads(subprocess.check_output([sys.executable, CHECKER, path], cwd=self.root, input=data))
        self.assertEqual(set(reply), {"request_sha256", "status", "scope"})
        self.assertEqual(reply["request_sha256"], hashlib.sha256(data).hexdigest())
        self.assertIn(hashlib.sha256(path.read_bytes()).hexdigest(), reply["scope"])
        self.assertLessEqual(len(reply["scope"]), 160)
        self.assertEqual(reply["status"], status)

    def test_kernel_equality_and_stale_files(self):
        self.check("pass", "abbrev N := Nat\ntheorem Example.target (x : N) : x = x := rfl")
        self.source.write_text("theorem Example.target : True := trivial\n")
        self.check("unknown")
        self.git("restore", "Example.lean")
        cache = self.root / ".lake/build/lib/lean"
        cache.mkdir(parents=True)
        subprocess.run([LEAN, "-o", cache / "Example.olean", "Example.lean"], cwd=self.root, check=True)
        self.check("fail", "theorem Example.target : True := trivial")

    def test_missing_name_and_transitive_axioms(self):
        self.check("fail", "theorem Example.other (n : Nat) : n = n := rfl")
        self.check("fail", "axiom unsupported : False\n"
                           "theorem Example.target (n : Nat) : n = n := unsupported.elim")
        self.check("fail", "theorem helper : False := by sorry\n"
                           "theorem Example.target (n : Nat) : n = n := helper.elim")

    def test_all_listed_targets_are_required(self):
        self.ref["targets"].append({"module": "Example", "name": "Example.second", "type": "True"})
        self.check("fail", "theorem Example.target (n : Nat) : n = n := rfl")
        self.ref["targets"][1]["module"] = "Absent"
        self.check("fail")

    def test_unknown_reference_or_unavailable_build(self):
        self.request["selection"]["targets"] = "Another"
        self.check("unknown")
        self.request["selection"]["targets"] = "All"
        self.request["initial"]["revision"] = "0" * 40
        self.check("unknown")
        self.request["initial"]["revision"] = self.ref["revision"]
        self.ref["targets"][0]["type"] = "CandidateType"
        self.check("unknown", "def CandidateType := True\ntheorem Example.target : CandidateType := trivial")
        self.ref["targets"][0]["type"] = "True"
        self.check("unknown", "import MissingDependency")
        self.ref["targets"] = []
        self.check("unknown")
