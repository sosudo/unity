"""Check saved trial selections through the command parser. Do not start workers."""

import os
import unittest
from contextlib import chdir
from unittest.mock import patch

from asyncclick.testing import CliRunner

import test_stage13_benchmark as refs
import test_stage13_study as study
from unity import cli, measure, publish
from unity.core import trial


class SelectionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        """Use one initialized Git project and the installed command options."""
        self.case = study.StudyTests()
        self.case.enterContext = self.enterContext
        self.case.setUp()
        self.enterContext(chdir(self.case.root))
        self.observed = []

    async def check(self, command, items, selection, start, resume, changes):
        """Reject explicit changes before dispatch. Restore only omitted options."""
        case = self.case
        case.spec.update(command=command)
        case.ref.update(command=command, selection=selection, items=items)
        plan = case.prepare()

        async def record(**kwargs):
            self.observed.append({k: kwargs[k] for k in selection})

        async def verify(pipeline, continue_, targets):
            self.assertEqual(pipeline, "verify")
            await record(targets=targets)

        cmd = cli.cli.commands[command]
        if command == "verify":
            self.enterContext(patch.object(cli, "_run", verify))
        else:
            self.enterContext(patch.object(cmd, "callback", cli.budgeted_command(command, record)))

        async def invoke(args, *, valid=True):
            result = await CliRunner().invoke(cli.cli, [command, *args])
            if valid:
                self.assertEqual(result.exit_code, 0, (result.output, result.exception))
            else:
                self.assertNotEqual(result.exit_code, 0)
                self.assertIn("Cannot match", result.output)

        await invoke(start)
        for args in changes:
            await invoke([*args, "--continue"], valid=False)
        self.assertEqual(self.observed, [selection])
        await invoke([*resume, "--continue"])
        await invoke([*start, "--continue"])
        self.assertEqual(self.observed, [selection] * 3)
        rows = measure.report(case.root, command)["invocations"]
        self.assertEqual([row["selection"] for row in rows], [rows[0]["selection"]] * 3)
        self.assertEqual(publish.capture(case.root, command, plan=plan)["controls"]["issues"], ["unknown_budget"])

    async def test_prove_restores_the_selected_target_and_rejects_explicit_all(self):
        await self.check("prove", [refs.target()], dict(targets="Goal.x"),
                         ["--targets", "Goal.x"], [], [["--targets", "All"]])

    async def test_verify_passes_the_original_target_to_the_controller(self):
        await self.check("verify", [refs.target("property"), dict(id="c", kind="correspondence")],
                         dict(targets="main"), ["--targets", "main"], [], [["--targets", "All"]])

    async def test_optimize_restores_targets_but_requires_the_original_metric(self):
        await self.check("optimize", [refs.PROTECTED, refs.SCORE], dict(targets="Goal", metric="size"),
                         ["size", "--targets", "Goal"], ["size"], [["other"], ["size", "--targets", "Universe"]])

    async def test_bump_restores_module_order_version_and_scope(self):
        await self.check("bump", [dict(id="m", kind="module", module="Goal"), dict(id="d", kind="downstream")],
                         dict(version="4.34.1", project_scope="all", modules=("Base", "Goal")),
                         ["4.34.1", "--project-scope", "all", "--module", "Base", "--module", "Goal"],
                         [], [["4.28.0"], ["--project-scope", "build"], ["--module", "Goal", "--module", "Base"]])

    async def test_formalize_restores_the_original_scope_and_targets(self):
        await self.check("formalize", [refs.target(), refs.PROTECTED], dict(project_scope="all", targets="Goal"),
                         ["--project-scope", "all", "--targets", "Goal"], ["--targets", "Goal"],
                         [["--project-scope", "changes"], ["--targets", "Other"]])

    async def test_ordinary_and_unprepared_commands_keep_parser_defaults(self):
        async def record(**options):
            self.observed.append(options["targets"])

        cmd = cli.cli.commands["prove"]
        self.enterContext(patch.object(cmd, "callback", cli.budgeted_command("prove", record)))
        for legacy in (False, True):
            if legacy:
                path = study.save(self.case.base / "legacy.json", dict(
                    study="test", condition="C", repository="lib", task="goal", trial=1))
                os.environ["UNITY_TRIAL"] = str(path)
            for args in (["--targets", "Goal"], ["--continue"]):
                result = await CliRunner().invoke(cli.cli, ["prove", *args])
                self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(self.observed, ["Goal", "All"] * 2)
        self.assertFalse(trial.planned())
