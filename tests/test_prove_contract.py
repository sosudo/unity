import copy
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from unity import blueprint, candidate_review
from unity.prove import prove_contract, prove_state


class ProveDiscoveryTests(unittest.TestCase):
    def test_continuation_keeps_the_original_goal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dag = root / 'dag.json'
            for value in ['original', 'edited']:
                dag.write_text(json.dumps({'chunks': [{
                    'lean_decl': 'target', 'type_contract': {'sha256': value},
                }]}))
                state = prove_state.initialize_from_dag(root, dag, value)
                self.assertEqual(state['declarations']['target']['type_contract'], {'sha256': 'original'})
            fresh = prove_state.initialize_from_dag(root, dag, 'edited', reset=True)
            self.assertEqual(fresh['declarations']['target']['type_contract'], {'sha256': 'edited'})

    def test_failed_build_does_not_inspect_stale_oleans(self):
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(blueprint.subprocess, 'run', return_value=SimpleNamespace(returncode=1)), \
             patch.object(prove_contract, 'inspect') as inspect:
            with self.assertRaisesRegex(ValueError, 'build failed'):
                blueprint.build_prove_dag(Path(tmp), Path(tmp) / '.unity')
            inspect.assert_not_called()


class ProveContractIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temp.name)
        (cls.root / 'lean-toolchain').write_text('leanprover/lean4:v4.28.0\n')
        (cls.root / 'lakefile.toml').write_text('name = "Fixture"\ndefaultTargets = ["Fixture"]\n[[lean_lib]]\nname = "Fixture"\n')
        (cls.root / 'Fixture.lean').write_text('''universe u
namespace Fixture
theorem target (α : Type u) (x : α) : x = x := by sorry
def program : Nat := by sorry
end Fixture
''')
        cls.unity = cls.root / '.unity'
        cls.unity.mkdir()
        cls.dag = blueprint.build_prove_dag(cls.root, cls.unity)
        cls.contracts = {c['lean_decl']: c['type_contract'] for c in cls.dag['chunks']}
        state = prove_state.initialize_from_dag(cls.unity / 'forum', cls.unity / 'dag.json', 'fixture', reset=True)
        assert state['declarations']['Fixture.target']['type_contract'] == cls.contracts['Fixture.target']
        (cls.root / 'Fixture.lean').write_text('''universe v
namespace Fixture
abbrev Alias (α : Type v) := α
theorem target (β : Type v) (y : Alias β) : y = y := by rfl
def program : Nat := 7
end Fixture
''')
        cls.build()

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    @classmethod
    def build(cls):
        subprocess.run(['lake', 'build'], cwd=cls.root, check=True, stdout=subprocess.DEVNULL,
                       stderr=subprocess.PIPE, text=True)

    def test_universe_binder_and_definitional_instance_changes_pass(self):
        kernel, check = prove_contract.inspect(self.root, decl='Fixture.target',
                                                contract=self.contracts['Fixture.target'])
        initial = next(c for c in self.dag['chunks'] if c['lean_decl'] == 'Fixture.target')
        self.assertNotEqual(initial['kernel_type_repr'], kernel['Fixture.target']['type_repr'])
        self.assertIs(check['passed'], True)
        self.assertTrue(prove_contract.check_signature(self.root, 'Fixture.program', self.contracts['Fixture.program'])['passed'])

    def test_missing_wrong_decl_and_tampered_digest_fail_closed(self):
        with self.assertRaises(ValueError):
            prove_contract.check_signature(self.root, 'Fixture.target', None)
        with self.assertRaises(ValueError):
            prove_contract.check_signature(self.root, 'Fixture.program', self.contracts['Fixture.target'])
        edited = copy.deepcopy(self.contracts['Fixture.target'])
        edited['type'] = ['sort', ['zero']]
        with self.assertRaises(ValueError):
            prove_contract.check_signature(self.root, 'Fixture.target', edited)
        declaration = {'decl': 'Fixture.target', 'title': 'target', 'file': 'Fixture.lean',
                       'statement': 'theorem target (β : Type v) (y : Alias β) : y = y',
                       'kernel_type_repr': 'same-looking source'}
        review = candidate_review.review_candidate(self.root, {'candidate_id': 'test'}, declaration,
                                                    base_main_sha='fixture', candidate_diff='')
        self.assertEqual(review['status'], 'failed')
        self.assertEqual(review['mode'], 'kernel_unavailable')
        self.assertFalse(review['signature_unchanged'])

    def test_malformed_and_metavariable_contracts_rejected_by_lean(self):
        for typ in (['mvar', ['anonymous']], ['fvar', ['anonymous']], ['bvar', 0], ['unknown']):
            payload = {'decl': 'Fixture.target', 'level_params': self.contracts['Fixture.target']['level_params'], 'type': typ}
            contract = prove_contract.freeze_contract(payload, 'Fixture.target')
            self.assertFalse(prove_contract.check_signature(self.root, 'Fixture.target', contract)['passed'])

    def test_changed_type_and_universe_arity_rejected(self):
        original = (self.root / 'Fixture.lean').read_text()
        try:
            (self.root / 'Fixture.lean').write_text('''universe v
namespace Fixture
theorem target (β : Type v) (y : β) : y = y ∧ True := by exact ⟨rfl, trivial⟩
def program : Nat := 7
end Fixture
''')
            self.build()
            self.assertFalse(prove_contract.check_signature(self.root, 'Fixture.target', self.contracts['Fixture.target'])['passed'])
            (self.root / 'Fixture.lean').write_text('''namespace Fixture
theorem target (n : Nat) : n = n := by rfl
def program : Nat := 7
end Fixture
''')
            self.build()
            self.assertFalse(prove_contract.check_signature(self.root, 'Fixture.target', self.contracts['Fixture.target'])['passed'])
        finally:
            (self.root / 'Fixture.lean').write_text(original)
            self.build()


class ProveNewKernelApiTests(unittest.TestCase):
    def test_checked_assignment_on_lean_434(self):
        toolchain = Path.home() / '.elan/toolchains/leanprover--lean4---v4.34.1/bin'
        if not (toolchain / 'lake').is_file():
            self.skipTest('Lean 4.34.1 toolchain is not installed')
        with tempfile.TemporaryDirectory(prefix='unity-prove-new-kernel-') as tmp, \
             patch.dict(os.environ, {'PATH': str(toolchain) + os.pathsep + os.environ.get('PATH', '')}):
            root = Path(tmp)
            (root / 'lean-toolchain').write_text('leanprover/lean4:v4.34.1\n')
            (root / 'lakefile.toml').write_text(
                'name = "NewKernelFixture"\ndefaultTargets = ["NewKernelFixture"]\n'
                '[[lean_lib]]\nname = "NewKernelFixture"\n'
            )
            source = root / 'NewKernelFixture.lean'
            def write_goal(number, statement, proof):
                source.write_text(f'def bound : Nat := {number}\ndef wrap := bound\n'
                                  f'theorem target (n : Nat) : {statement} := by {proof}\n')

            goal = 'n + wrap = n + wrap'
            write_goal(2, goal, 'sorry')
            dag = blueprint.build_prove_dag(root, root / '.unity')
            contract = dag['chunks'][0]['type_contract']
            declarations = {'target': {'file': source.name, 'type_contract': contract}}
            for number, statement, proof, expected in [
                (2, goal, 'rfl', True),
                (2, goal + ' ∧ True', 'exact ⟨rfl, trivial⟩', False),
                (1, goal, 'rfl', False),
            ]:
                with self.subTest(statement=statement, number=number):
                    write_goal(number, statement, proof)
                    if expected:
                        prove_contract.verify_final(root, declarations)
                    else:
                        with self.assertRaisesRegex(ValueError, 'target: .*changed'):
                            prove_contract.verify_final(root, declarations)


if __name__ == '__main__':
    unittest.main()
