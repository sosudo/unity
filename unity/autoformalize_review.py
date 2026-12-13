"""Define the data that Autoformalize requires for reviews and source repair requests."""

from pydantic import Field

from .core import review


class RequirementReview(review.RequirementWithRepairs):
    """A critic's check of one immutable requirement against actual declarations."""


class RepairReview(review.RepairReview):
    """Independent evidence about one explicitly recorded source repair."""


class SemanticReview(review.SemanticReview):
    """Evidence bound to one controller-verified source and kernel snapshot."""

    requirements: list[RequirementReview]
    repair_reviews: list[RepairReview] = Field(default_factory=list)


class RepresentationRepairRequest(review.RepresentationRepairRequest):
    """Focused repair intent, never verification or acceptance evidence."""


class RepresentationReview(review.RepresentationReview):
    """A scoped model judgment, not a kernel or final faithfulness receipt."""


class SourceDiagnosis(review.SourceDiagnosis):
    """Distinguish source defects from encodings and false alarms before replan."""
