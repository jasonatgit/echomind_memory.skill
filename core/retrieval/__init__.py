"""Near-duplicate retrieval package (v1.3.2 / Phase 0)."""

from .near_dup import (
    collapse_near_duplicates,
    hamming_distance,
    simhash64,
)

__all__ = ["collapse_near_duplicates", "hamming_distance", "simhash64"]
