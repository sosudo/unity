"""Check input coverage, invalidation, recovery and fresh study decisions in Lean."""

import re
import subprocess
import tempfile
import unittest
from pathlib import Path

import unity


MODEL = (Path(unity.__file__).resolve().parents[1] / "docs/Reuse.lean").read_text()
COMPILERS = sorted((Path.home() / ".elan/toolchains").glob("leanprover--lean4---v4.*/bin/lean"))
THEOREMS = (
    "declarationSufficient", "incompleteGraph", "projectedReach", "projectedWarnings",
    "proofSufficient", "recovered", "invalidated", "recoveredResult", "agreement", "disagreement", "studyDecision",
)

EXAMPLES = """
open Unity.Reuse

-- A cycle returns to the root. The check must still find the unsafe dependency.
def first : Node := ⟨"T", "M", "theorem", false, ["D"]⟩
def second : Node := ⟨"D", "M", "axiom", false, ["T"]⟩
def cyclic : Graph := fun x => if x = "T" then some first else some second

example : warning (project cyclic "T") "T" "D" (some second) := by
  rw [projectedWarnings]
  have path : Reach cyclic "T" "D" :=
    .step (node := first) .start rfl (by decide)
  exact ⟨by decide, path, rfl, Or.inr rfl⟩

-- Both results have the same identifier. The fresh check fails.
example : compareFresh id (fun _ : Bool => 0) (some 0) false = (false, some false) := by
  rfl
"""


@unittest.skipUnless(COMPILERS, "Requires a local Lean compiler")
class InstalledModelTests(unittest.TestCase):
    def compile(self, lean, source):
        """Use the installed compiler. Do not select or download a toolchain."""
        with tempfile.TemporaryDirectory() as folder:
            return subprocess.run([lean, "-DwarningAsError=true", "--stdin"], input=source, cwd=folder,
                                  text=True, capture_output=True, timeout=90)

    def test_proofs_and_examples_on_each_installed_compiler(self):
        commands = "".join(f"\n#print axioms Unity.Reuse.{name}" for name in THEOREMS)
        for lean in COMPILERS:
            with self.subTest(lean=lean):
                result = self.compile(lean, MODEL + EXAMPLES + commands)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                for name in THEOREMS:
                    self.assertIn(f"Unity.Reuse.{name}'", result.stdout)
                for dependencies in re.findall(r"depends on axioms: \[([^]]*)\]", result.stdout):
                    self.assertFalse(set(dependencies.split(", ")) - {"propext", "Classical.choice", "Quot.sound"})

    def test_weakened_checks_do_not_prove_the_same_statements(self):
        changes = (
            ("d.expected, d.semantic) else", 'd.expected, "") else'),
            ("if Reach g root x then", "if x = root then"),
            ("→ g x ≠ none then", "→ g x = none then"),
            ("entry.published = true", "entry.published = false"),
            ("entry.projectionMatches = true", "entry.projectionMatches = false"),
            ("entry.scope = scope", "entry.scope ≠ scope"),
            ("passed entry.value = true", "passed entry.value = false"),
            ("entry.key = some k", "entry.key ≠ some k"),
            ("passed fresh && decide", "!passed fresh && decide"),
        )
        for original, changed in changes:
            with self.subTest(guard=original):
                self.assertIn(original, MODEL)
                result = self.compile(COMPILERS[-1], MODEL.replace(original, changed, 1))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("error:", result.stdout)
                self.assertNotIn("unexpected token", result.stdout)
