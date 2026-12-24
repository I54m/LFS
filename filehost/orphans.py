"""
Pure decision logic for orphan cleanup: no Django, NAS or filesystem access, so it is easy to test.
"""
import posixpath

# The guard always trips when no file at all matches a known slug. Otherwise it trips when there are more than this many orphans AND they are more than this share of all files
MAX_ORPHANS_BEFORE_RATIO_CHECK = 10
MAX_ORPHAN_RATIO = 0.10


def slug_from_path(path: str) -> str:
    return posixpath.basename(path).split('.')[0]


def find_orphans(candidates, known_slugs) -> list:
    """Returns the paths in candidates that no known slug accounts for"""
    return [path for path in candidates if slug_from_path(path) not in known_slugs]


def refusal_reason(orphan_count: int, candidate_count: int, known_count: int):
    """Returns why it is not safe to delete, or None if it is"""
    if orphan_count == 0:
        return None
    if known_count == 0:
        return "the database returned no slugs at all"
    if orphan_count == candidate_count:
        return f"none of the {candidate_count} files match a known slug"
    ratio = orphan_count / candidate_count
    if orphan_count > MAX_ORPHANS_BEFORE_RATIO_CHECK and ratio > MAX_ORPHAN_RATIO:
        return f"{orphan_count} of {candidate_count} files ({ratio:.0%}) look orphaned"
    return None