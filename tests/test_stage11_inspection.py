"""Check Prove module evidence and Bump diagnostics without a compiler or workers."""

import asyncio
import json
import subprocess
import tempfile
import unittest
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from unity import bump
from unity.prove import prove_contract


class ModuleInspectionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.modules = ["A", "B"]
        self.reports = {}
        for owner, name, deps in (("A", "helper", {}), ("B", "goal", {"helper": "A"})):
            (self.root / f"{owner}.lean").touch()
            item = dict(module=owner, name=name)
            self.reports[owner] = {
                "declarations": [dict(item, deps=list(deps), dependency_modules=deps)],
                "owned_names": [item],
                "project_imports": {owner: [owner, *deps.values()]},
                "signature_checks": {"goal": ({"passed": True, "module": "B"} if owner == "B"
                                               else {"passed": False, "error": "missing"})},
            }
        self.payloads = [dict(decl="goal", module="B", origins=[], level_params=[], type=["sort", ["zero"]])]
        self.calls = []

    def inspect(self, reports, *, contract=True):
        def run(args, *, cwd, **options):
            self.assertEqual(cwd, self.root)
            self.calls.append(args)
            if args[:2] == ["lake", "build"]:
                return subprocess.CompletedProcess(args, 0, "", "")
            owner = args[args.index("--module") + 1]
            if contract:
                self.assertEqual(json.loads(Path(args[-1]).read_bytes()), self.payloads)
            return subprocess.CompletedProcess(args, 0, json.dumps(reports[owner]), "")

        with patch("unity.prove.subprocess.run", side_effect=run):
            contracts = {p["decl"]: prove_contract.freeze_contract(p, p["decl"]) for p in self.payloads}
            return prove_contract._inspect(self.root, contracts if contract else {})

    def test_one_build_and_one_process_per_owner_keep_the_full_inventory(self):
        self.payloads.append(dict(self.payloads[0], decl="helper", module="A"))
        self.reports["A"]["signature_checks"]["helper"] = {"passed": True, "module": "A"}
        self.reports["B"]["signature_checks"]["helper"] = {"passed": False, "error": "missing"}
        for contract in (False, True):
            self.calls.clear()
            reports = deepcopy(self.reports)
            if not contract:
                for report in reports.values():
                    del report["signature_checks"]
            kernel, checks = self.inspect(reports, contract=contract)
            self.assertEqual(self.calls[0], ["lake", "build", "+A:olean", "+B:olean"])
            self.assertEqual(len(self.calls), 3)
            for owner, args in zip(self.modules, self.calls[1:], strict=True):
                self.assertEqual(args[:4], ["lake", "env", "lean", "--run"])
                self.assertEqual(Path(args[4]).name, "prove_contract.lean")
                self.assertEqual(args[5:10], [*self.modules, "--", "--module", owner])
                self.assertEqual(len(args), 10 + int(contract))
            self.assertEqual(kernel["goal"]["deps"], ["helper"])
            self.assertEqual(kernel["goal"]["project_imports"], ["B", "A"])
            self.assertEqual(kernel["helper"]["project_imports"], ["A"])
            expected = {"goal": {"passed": True, "module": "B"}, "helper": {"passed": True, "module": "A"}}
            self.assertEqual(checks, expected if contract else {})

    def test_invalid_or_cross_owner_inventory_cannot_supply_evidence(self):
        for field, value in (
            ("project_imports", {}), ("project_imports", {"A": [], "B": ["B"]}),
            ("project_imports", {"B": ["A"]}), ("project_imports", {"B": ["B", "B"]}),
            ("project_imports", {"B": ["B", "Unknown"]}), ("project_imports", {"B": ["B", 2]}),
            ("declarations", self.reports["A"]["declarations"]),
            ("owned_names", self.reports["A"]["owned_names"]), ("owned_names", []),
            ("signature_checks", {}), ("signature_checks", {"goal": {"passed": True}}),
            ("signature_checks", {"goal": {"passed": 1, "module": "B"}}),
            ("signature_checks", {"goal": {"passed": True, "module": "A"}}),
        ):
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                reports = deepcopy(self.reports)
                reports["B"][field] = value
                self.inspect(reports)

    def test_missing_and_negative_owner_checks_cannot_pass(self):
        for failure in ({"passed": False, "error": "missing"},
                        {"passed": False, "module": "B", "error": "changed type"}):
            self.reports["B"]["signature_checks"]["goal"] = failure
            _, checks = self.inspect(self.reports)
            self.assertIs(checks["goal"]["passed"], False)
            self.assertTrue(checks["goal"]["error"])

    def test_another_owner_cannot_pass_the_target(self):
        self.reports["A"]["signature_checks"]["goal"] = {"passed": True, "module": "A"}
        self.reports["B"]["signature_checks"]["goal"] = {"passed": False, "error": "missing"}
        with self.assertRaisesRegex(ValueError, "owning module"):
            self.inspect(self.reports)

    def test_a_dependency_owner_must_be_in_the_import_scope(self):
        # The inventory contains A.helper. The module B must also import A.
        self.reports["B"]["project_imports"] = {"B": ["B"]}
        with self.assertRaises(ValueError):
            self.inspect(self.reports)


class StreamingDiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "A.lean").touch()
        self.stream = bump._BuildDiagnostics(self.root)
        self.queue = asyncio.Queue()
        self.line = "\033[31mA.lean:2:5: error: unknown term\033[0m\n"
        self.missing = ("error: no such file or directory (error code: 2)\n"
                        f"  file: {self.root}/Lib/Entry.lean\n")
        self.bad_import = "error: A.lean: bad import 'Lib.Entry'\n"

    def full(self, text):
        return [row for row in bump.bump_verification._parse_diagnostics(text, self.root) if row["path"]]

    def feed(self, text, channel="stdout"):
        self.queue.put_nowait((channel, text))
        return self.stream.drain(self.queue)

    def test_each_complete_prefix_matches_the_full_parser_in_both_orders(self):
        for first, last in ((self.missing, self.bad_import), (self.bad_import, self.missing)):
            self.stream = bump._BuildDiagnostics(self.root)
            text = "error: no toolchain\n" + first + self.line + last + self.bad_import + self.missing
            published = []
            for end, char in enumerate(text, 1):
                rows = self.feed(char)
                if char == "\n":
                    if rows is not None:
                        published = rows
                    self.assertEqual(published, self.full(text[:end]))
                else:
                    self.assertIsNone(rows)
            self.assertEqual(published[0 if first == self.bad_import else 1]["related_missing_files"],
                             [str(self.root / "Lib/Entry.lean")])

    def test_partial_lines_stay_on_their_channel(self):
        self.assertIsNone(self.feed(self.line[:3]))
        self.assertEqual(self.feed(self.bad_import, "stderr"), self.full(self.bad_import))
        self.assertEqual(self.feed(self.line[3:]), self.full(self.bad_import + self.line))
        self.assertIsNone(self.feed(self.missing.splitlines(True)[0], "stderr"))
        self.assertIsNone(self.feed(self.missing.splitlines(True)[1]))
        self.assertEqual(self.feed(self.missing.splitlines(True)[1], "stderr"),
                         self.full(self.bad_import + self.line + self.missing))

    def test_idle_polls_and_partial_lines_never_reparse_completed_lines(self):
        parser = bump.bump_verification._parse_diagnostics
        with patch.object(bump.bump_verification, "_parse_diagnostics", wraps=parser) as parse:
            self.feed(self.line)
            self.assertIsNone(self.stream.drain(self.queue))
            self.assertIsNone(self.feed("error: un"))
            self.assertIsNone(self.stream.drain(self.queue))
            self.assertIsNone(self.feed("mapped\n"))
            self.assertEqual([call.args[0] for call in parse.call_args_list], [self.line, "error: unmapped\n"])

    async def test_controller_retains_the_full_build_as_the_final_result(self):
        paths = bump.bump_workflow.paths_for(self.root)
        controller = bump.Controller(paths, SimpleNamespace(agents=[]))
        final = {"diagnostics": bump.bump_verification._parse_diagnostics("error: missing dependency", self.root)}
        state = {"main_sha": "base", "config": {"revision": 1}}
        controller.diagnostics_queue.put_nowait(("stdout", self.line + "error: incomplete"))
        with patch.multiple(controller, recover_setup=Mock(), recover_integration=Mock(), prepare=AsyncMock(),
                            state=Mock(return_value=state), inventory=Mock(return_value={}), launch_ready=Mock(),
                            build=AsyncMock(return_value=final), refresh=Mock(), reap_workers=AsyncMock(),
                            drain=AsyncMock()), patch.object(bump.bump_tasks, "refresh") as provisional, \
                patch.multiple(bump.bump_workflow, git=Mock(return_value="base"), phase=Mock(),
                               merge_lock=Mock(return_value=nullcontext()),
                               stopped=lambda paths: controller.refresh.called):
            self.assertFalse(await controller.run())
            controller.build.assert_awaited_once_with(stream=True)
            provisional.assert_called_once_with(paths.forum, {}, self.full(self.line), main_sha="base",
                                                config_revision=1, complete=False)
            controller.refresh.assert_called_once_with(final, authoritative_full_build=True)
