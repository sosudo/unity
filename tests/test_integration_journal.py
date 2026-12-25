"""Test the shared journal with real Git commits and an isolated project."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from unity import artifacts
from unity.core import integration


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = self.root / ".unity/forum/prove-integration.json"
        self.source = self.root / "Main.lean"
        self.source.write_text("original\n")
        self.git("init", "-q", "-b", "main")
        self.git("add", "Main.lean")
        self.git("commit", "-qm", "base")
        self.before = self.git("rev-parse", "HEAD")
        self.candidate = {"candidate_id": "candidate", "commit_sha": self.before, "task_id": "target"}
        self.op = integration.prepare(self.root, self.path, "prove", self.before, self.candidate, binding="run")

    def git(self, *args):
        return subprocess.check_output(["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
                                        "-c", "user.name=test", "-c", "user.email=t@example.org", *args],
                                       cwd=self.root, text=True).strip()

    def stage(self, *, delete=False):
        if delete:
            self.source.unlink()
        else:
            self.source.write_text("candidate\n")
        self.git("add", "Main.lean")
        integration.advance(self.path, self.op, "applied", tree=self.git("write-tree"))

    def test_pending_record_cannot_be_replaced_or_used_for_a_different_candidate(self):
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            integration.prepare(self.root, self.path, "prove", self.before, self.candidate)
        for command, candidate, binding in (("bump", self.candidate, "run"),
                                            ("prove", self.candidate, "other"),
                                            ("prove", dict(self.candidate, commit_sha="a"*40), "run")):
            with self.assertRaises(ValueError):
                integration.require(self.op, command, candidate, binding)
        self.assertEqual(self.path.read_bytes(), before)
        with patch.object(integration, "implementation_sha256", return_value="0" * 64):
            with self.assertRaises(ValueError):
                integration.require(self.op, "prove", self.candidate, "run")
        self.path.write_text(json.dumps({**self.op, "before": "a"*40}))
        with self.assertRaises(ValueError):
            integration.load(self.path)

    def test_failed_write_keeps_the_old_operation_and_refuses_stale_writers(self):
        old = dict(self.op)
        with patch.object(integration, "_atomic_write", side_effect=OSError("full")):
            with self.assertRaises(OSError):
                self.stage()
        self.assertEqual(self.op, old)
        self.assertEqual(integration.load(self.path), old)
        self.stage()
        with self.assertRaises(ValueError):
            integration.advance(self.path, old, "restored")
        self.assertEqual(integration.load(self.path), self.op)

    def test_restore_preserves_other_files_and_refuses_a_changed_branch_or_hidden_edits(self):
        self.stage()
        note = self.root / "note"
        note.write_text("keep")
        self.git("switch", "-qc", "other")
        with self.assertRaises(ValueError):
            integration.restore(self.root, self.op)
        self.git("switch", "-q", "main")
        self.git("update-index", "--assume-unchanged", "Main.lean")
        self.source.write_text("external")
        with self.assertRaises(ValueError):
            integration.restore(self.root, self.op)
        self.assertEqual(self.source.read_text(), "external")
        self.source.write_text("candidate\n")
        self.git("update-index", "--no-assume-unchanged", "Main.lean")
        integration.restore(self.root, self.op)
        self.assertEqual(note.read_text(), "keep")
        self.assertEqual(self.source.read_text(), "original\n")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.before)

    def test_restore_must_not_overwrite_a_recreated_ignored_file(self):
        self.stage(delete=True)
        (self.root / ".gitignore").write_text("Main.lean\n")
        self.source.write_text("new work")
        with self.assertRaises(ValueError):
            integration.restore(self.root, self.op)
        self.assertEqual(self.source.read_text(), "new work")

    def test_restore_refuses_another_git_operation(self):
        self.stage()
        marker = self.root / ".git/MERGE_HEAD"
        marker.write_text(self.before)
        with self.assertRaises(ValueError):
            integration.restore(self.root, self.op)
        self.assertEqual(marker.read_text(), self.before)
        self.assertEqual(self.source.read_text(), "candidate\n")

    def test_mismatched_commit_or_replaced_verification_prevents_replay(self):
        self.stage()
        directory = self.root / ".unity/artifacts"
        record = artifacts.store_text(directory, "check", kind="verification", producer="Unity")
        integration.advance(self.path, self.op, "verified", message="checked",
                            verification={"artifact_id": record["artifact_id"]})
        integration.verify_artifacts(self.root, self.op)
        self.git("commit", "-qm", "different")
        with self.assertRaises(ValueError):
            integration.position(self.root, self.op)
        self.git("commit", "--amend", "-qm", "checked")
        self.assertEqual(integration.position(self.root, self.op), "after")
        path = directory / "records" / (record["artifact_id"] + ".json")
        path.write_text(json.dumps(dict(record, producer="changed")))
        with self.assertRaises(ValueError):
            integration.verify_artifacts(self.root, self.op)
        path.write_text(json.dumps(record))
        (directory / "blobs" / record["sha256"]).write_text("changed")
        with self.assertRaises(ValueError):
            integration.verify_artifacts(self.root, self.op)

    def test_recording_requires_verification_before_publication(self):
        self.stage()
        with self.assertRaises(ValueError):
            integration.advance(self.path, self.op, "recorded")
