"""Cache kernel inspection data for Solve. Use a cached result only if the compiled inputs still
match.
"""

from __future__ import annotations

from pathlib import Path

from .core import cache
from .core.cache import (
    _directory, _read, _write, compiled_identity, compiled_receipt_current, lookup,
)


class CacheUnavailable(cache.CacheUnavailable):
    """Report a failure to store the solve import data."""


def publish(root: Path, key: str, report: dict, before: dict | None) -> dict | None:
    """Save the solve report if the input hashes agree."""
    return cache.publish("solve", CacheUnavailable, root, key, report, before)


def compiled_receipt(root: Path, identity: dict | None) -> dict | None:
    """Store the list of compiled inputs for solve."""
    return cache.compiled_receipt("solve", root, identity)
