"""Define the common fields for strict review records."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Review(BaseModel):
    """Reject extra fields and values of the wrong type."""

    model_config = ConfigDict(extra="forbid", strict=True)


class RequirementReview(Review):
    """Record the evidence for one requirement."""

    requirement_id: str = Field(min_length=1)
    status: Literal["pass", "fail", "not_checked"]
    declarations: list[str]
    checked_anchor_ids: list[str]
    checked_prerequisite_ids: list[str] = Field(default_factory=list)
    rationale: str = Field(min_length=1)
    argument_rationale: str = Field(min_length=1)


class RequirementWithRepairs(RequirementReview):
    """Keep the repair steps optional for saved reviews."""

    # submit_critic_verdict checks the steps on new submissions.
    repair_steps: list[str] = Field(default_factory=list, description=(
        "For a new failed requirement review, provide 1-8 concrete repair steps, each nonblank "
        "and at most 1000 characters. Pass/not_checked reviews must leave this empty."
    ))


class RepairReview(Review):
    """Record the result of a source repair check."""

    repair_id: str = Field(min_length=1)
    status: Literal["pass", "fail", "not_checked"]
    rationale: str = Field(min_length=1)


class SemanticReview(Review):
    """Identify the snapshot and the scope of the review."""

    snapshot_id: str = Field(min_length=1)
    scope_rationale: str = Field(min_length=1)


class RepresentationRepairRequest(Review):
    """Identify the task and the reason for a repair."""

    task_id: str = Field(min_length=1)
    kind: Literal["output_manifest", "representation"]
    reason: str = Field(min_length=1, max_length=4000)


class RepresentationReview(Review):
    """Record the result of a check of the representation."""

    input_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    verdict: Literal["aligned", "encoding_error", "source_issue", "uncertain"]
    checked_anchor_ids: list[str]
    rationale: str = Field(min_length=1, max_length=4000)
    evidence: str = Field(min_length=1, max_length=16000)


class SourceDiagnosis(Review):
    """Record the result of a check of the source."""

    input_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    verdict: Literal["false_alarm", "encoding_error", "source_defect", "uncertain"]
    evidence: str = Field(min_length=1, max_length=16000)
