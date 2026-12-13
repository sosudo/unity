"""Report Autoformalize results. Show the machine checks and the decision of the critic separately."""

from __future__ import annotations

import sys
from copy import deepcopy
import fcntl
import hashlib
import json

from . import artifacts, autoformalize_contract, autoformalize_state
from .autoformalize_input import require_source_matches
from .autoformalize_review import SemanticReview
from .core import report as _report_core
from .core.report import (_merge_lock)

_hooks = sys.modules[__name__]


def completion_report(state: dict, *, accepted: bool = True) -> dict:
    """Describe exact recorded coverage; accepted reports require valid gate evidence."""
    formal, snapshot, verdict, spec, coverage, repairs = _report_core.report_data(
        _hooks, autoformalize_state, state, accepted=accepted,
    )
    return deepcopy({
        "schema_version": 1, "pipeline": "autoformalize", "run_id": state.get("run_id"),
        "status": "accepted" if accepted else "incomplete", "phase": state.get("phase"),
        "original_source": state.get("input_source"),
        "scope_sha256": state.get("problem_sha256"),
        "formalization_revision": formal.get("revision"), "main_sha": formal.get("main_sha"),
        "contract_sha256": (formal.get("contract") or {}).get("sha256"),
        "scope": spec.get("scope", {}), "source_anchors": spec.get("anchors", []),
        "prerequisites": spec.get("prerequisites", []),
        "source_issues": list(state.get("source_issues", {}).values()),
        "source_repairs": repairs, "source_repairs_sha256": autoformalize_state.repair_digest(state),
        "machine_review": snapshot, "critic_verdict": verdict,
        "machine_review_scope": "accepted exact revision" if accepted else "historical recorded evidence only",
        "coverage": coverage,
        "qualification": (
            "Machine checks validate the recorded Lean revision. Faithfulness and source-repair "
            "justification are the recorded critic's semantic judgments, not mechanically proven "
            "equivalence to natural language. The original documents are identified by the "
            "immutable input snapshot; repairs are explicit proposals or argument amendments."
        ),
    })


def persist_report(paths, *, accepted: bool = True) -> dict:
    """Publish an idempotent immutable report without recompiling or changing acceptance.

    Incomplete reports describe observed recorded state, not a currently verified
    or accepted source revision. Accepted reports are rechecked against current
    inputs under the same merge lock used by candidate integration.
    """
    return _report_core.persist_report(
        _hooks, autoformalize_contract, autoformalize_state, 'autoformalize', paths, accepted=accepted,
    )
