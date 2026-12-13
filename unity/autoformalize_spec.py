"""Check source references and requirement coverage for Autoformalize. The critic must check the
argument.
"""

from .core import spec
from .core.spec import (
    _known, _rows, _task_map, _text, digest, informal_interpretation_hash,
    library_declarations, prerequisite_declarations, task_spec_hash,
)


class PlanValidationError(spec.PlanValidationError):
    """Report an error in the autoformalize plan."""


_validator = spec.SpecValidator("autoformalize", PlanValidationError)
_refs = _validator._refs
_object = _validator._object
normalize_requirements = _validator.normalize_requirements
normalize_spec = _validator.normalize_spec
normalize_outputs = _validator.normalize_outputs
normalize_informal_nodes = _validator.normalize_informal_nodes
