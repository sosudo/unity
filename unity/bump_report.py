"""Report Bump results. Show the machine checks and the decision of the critic separately."""

from __future__ import annotations

import sys
from copy import deepcopy
import fcntl
import hashlib
import json

from . import artifacts, bump_contract, bump_scope, bump_state
from .bump_input import require_source_matches
from .bump_review import SemanticReview
from .core import report as _report_core
from .core.report import (_merge_lock)

_hooks = sys.modules[__name__]


def _project_verification(state: dict, snapshot: dict, *, accepted: bool = False) -> dict:
    """State the frozen boundary without turning byte preservation into proof."""
    baseline = ((state.get("formalization", {}).get("contract") or {}).get("project_baseline")
                or state.get("project_baseline") or {})
    mode = bump_scope.mode(baseline)
    if baseline.get("policy") == "migration-v1":
        from . import bump_migration
        if accepted:
            bump_migration.validate_native_snapshot(state, snapshot)
        return {**bump_migration.coverage(baseline),
            "current_snapshot_coverage": snapshot.get("project_verification"),
            "native_review": snapshot.get("migration_review"),
            "qualification": (
                "All selected original declaration occurrences are checked against the immutable original "
                "Lean project, with explicit refinement correspondences and per-declaration no-new-trust. "
                "Compatible upgraded imports are assumed, not recursively proven equivalent. Excluded "
                "original files are byte-preserved, not claimed compiled or migrated. Individual compiler "
                "repairs are provisional; final native evidence and independent semantic review are separate."
            )}
    if mode == "changes":
        current = snapshot.get("project_verification")
        if accepted and (
                not isinstance(current, dict) or current.get("mode") != "changes"
                or current.get("policy") != "changes-v1"
                or current.get("inspection_policy") != 2
                or current.get("baseline_sha256") != baseline.get("sha256")
                or current.get("normal_default_build") is not True):
            raise ValueError("accepted change-focused report requires matching current preservation coverage")
        return {
            "mode": mode, "policy": "changes-v1", "baseline_sha256": baseline.get("sha256"),
            "original_files": sorted(baseline.get("files", {})),
            "current_snapshot_coverage": current,
            "qualification": (
                "Change-focused preservation, not whole-project kernel verification. Original files, "
                "configuration and dependencies are frozen; submitted outputs and affected existing "
                "modules in the normal build or submitted import closure are inspected in their actual "
                "import contexts. Original declaration evidence "
                "is captured on demand from the immutable baseline. Untouched unrelated modules are "
                "preserved byte-for-byte, not claimed semantically audited. The normal project build "
                "and exact merged changes are checked separately from the critic's faithfulness judgment."
            ),
        }
    policy = baseline.get("verification_scope") or {}
    original = policy.get("original_modules", baseline.get("layout", {}).get("modules", {}))
    verified = policy.get("verification_modules", original)
    editable = policy.get("editable_modules", verified)
    readonly_verified = {path: module for path, module in verified.items() if path not in editable}
    byte_only = {path: module for path, module in original.items() if path not in verified}
    byte_only_files = sorted(path for path in baseline.get("files", {})
                             if path.endswith(".lean") and path not in verified)
    current = snapshot.get("project_verification")
    if accepted and mode == "libraries" and (
            not isinstance(current, dict) or current.get("mode") != mode
            or current.get("scope_sha256") != policy.get("sha256")
            or current.get("selected_libraries") != policy.get("selected_libraries")):
        raise ValueError("accepted library report requires matching current project verification coverage")
    return {
        "mode": mode,
        "policy_sha256": policy.get("sha256"),
        "selected_libraries": policy.get("selected_libraries", []),
        "original_verification_modules": verified,
        "original_editable_modules": editable,
        "original_readonly_verified_modules": readonly_verified,
        "original_byte_only_auxiliary_modules": byte_only,
        "original_byte_only_auxiliary_files": byte_only_files,
        "current_snapshot_coverage": current,
        "qualification": (
            "Library-scoped verification, not whole-project verification. Machine-check coverage "
            "is limited to the selected libraries and their recorded project import closure; imported auxiliary "
            "modules remain read-only. Excluded auxiliary sources are preserved byte-for-byte, "
            "not claimed compiled or kernel-verified. New modules must remain inside the selected "
            "libraries; imports cannot expand the frozen original verification boundary. The "
            "recorded machine review separately states the checked revision and outcome."
            if mode == "libraries" else
            "All-project verification scope. Original modules are listed here; the exact current "
            "revision and verification outcome are recorded separately in machine_review."
        ),
    }


def completion_report(state: dict, *, accepted: bool = True) -> dict:
    """Describe exact recorded coverage; accepted reports require valid gate evidence."""
    return _report_core.completion_report(
        _hooks, bump_contract, bump_state, 'bump', 'Bump', state, accepted=accepted,
    )


def persist_report(paths, *, accepted: bool = True) -> dict:
    """Publish an idempotent immutable report without recompiling or changing acceptance.

    Incomplete reports describe observed recorded state, not a currently verified
    or accepted source revision. Accepted reports are rechecked against current
    inputs under the same merge lock used by candidate integration.
    """
    return _report_core.persist_report(_hooks, bump_contract, bump_state, 'bump', paths, accepted=accepted)
